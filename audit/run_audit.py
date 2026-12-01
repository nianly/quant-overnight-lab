#!/usr/bin/env python3
"""IS tuning (max 3 rounds) then one-shot OOS / HL-native / 1.5x friction audit.

Never peeks at OOS bars while generating or scoring IS decisions.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import copy
from collections import defaultdict
from pathlib import Path

LAB = Path("/workspace/quant_overnight_lab")
sys.path.insert(0, str(LAB))

from audit.common import (  # noqa: E402
    COINS,
    FlowFilter,
    LAB as LAB_PATH,
    candles_dict,
    compute_split,
    funding_dict,
    hypers_of,
    load_full_tracks,
    load_specs,
    ms_to_shanghai,
    ms_to_utc,
    promotion_gates,
    run_engine,
    slice_track,
    trade_metrics,
)
from audit.generators import GENERATORS, PivotCache, candidates_to_signals  # noqa: E402


OUT = LAB / "audit_outputs"
OUT.mkdir(exist_ok=True)


def log(msg: str) -> None:
    print(msg, flush=True)


def dump_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def generate_for_spec(spec, track, cache, flow, start_open_ms=None):
    fn = GENERATORS[spec["spec_id"]]
    t0 = time.time()
    cands, diag = fn(spec, track, cache, flow, start_open_ms=start_open_ms)
    sigs, skipped = candidates_to_signals(cands)
    elapsed = time.time() - t0
    deg_n = sum(1 for c in cands if c.get("degraded"))
    missing_counts = defaultdict(int)
    for c in cands:
        for m in c.get("missing") or []:
            missing_counts[m] += 1
        if c.get("flow_reason", "").startswith("pass_degraded") or c.get("degraded"):
            missing_counts["degraded_signals"] += 1
    return {
        "spec_id": spec["spec_id"],
        "candidates": cands,
        "signals": sigs,
        "n_candidates": len(cands),
        "n_signals": len(sigs),
        "n_make_signal_skipped": skipped,
        "diag": diag,
        "elapsed_s": round(elapsed, 2),
        "n_degraded_signals": deg_n,
        "missing_counts": dict(missing_counts),
        "flow_stats": dict(flow.stats),
    }


def metrics_lite(m: dict) -> dict:
    skip = {"trades"}
    return {k: v for k, v in m.items() if k not in skip}


def run_one(spec, track, cache, start_open_ms, label, fee_mult=1.0, slip_mult=1.0):
    flow = FlowFilter(track, fail_open=False)
    pack = generate_for_spec(spec, track, cache, flow, start_open_ms=start_open_ms)
    result = run_engine(track, pack["signals"], fee_mult=fee_mult, slip_mult=slip_mult)
    mets = trade_metrics(result, label)
    pack["metrics"] = mets
    pack["result"] = result
    return pack


def write_iter_specs(base: dict, overrides: dict, path: Path) -> dict:
    """overrides: {spec_id: {hyper_name: value}} — does not touch the original file."""
    doc = copy.deepcopy(base)
    for s in doc["strategies"]:
        sid = s["spec_id"]
        if sid not in overrides:
            continue
        for h in s["hyperparameters"]:
            if h["name"] in overrides[sid]:
                h["previous_value"] = h["value"]
                h["value"] = overrides[sid][h["name"]]
                h["tuned_in"] = path.name
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return doc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", default="is0", choices=["is0", "is", "oos", "all"])
    ap.add_argument("--specs", default=str(LAB / "02_strategy_specs.json"))
    ap.add_argument("--only", default="", help="comma-separated spec_ids")
    ap.add_argument("--out-prefix", default="is0")
    args = ap.parse_args()

    log("Loading tracks...")
    t0 = time.time()
    bn_full, hl_full, split = load_full_tracks()
    log(f"Loaded in {time.time()-t0:.1f}s")
    log(
        "SPLIT "
        f"series_first={ms_to_utc(split['series_first_open_ms'])} "
        f"IS_end_open={ms_to_utc(split['is_end_open_ms'])} "
        f"IS_end_SH={ms_to_shanghai(split['is_end_open_ms'])} "
        f"OOS_first={ms_to_utc(split['oos_first_open_ms'])} "
        f"series_last={ms_to_utc(split['series_last_open_ms'])}"
    )
    dump_json(OUT / "split.json", {
        **{k: int(v) for k, v in split.items()},
        "series_first_utc": str(ms_to_utc(split["series_first_open_ms"])),
        "series_first_shanghai": str(ms_to_shanghai(split["series_first_open_ms"])),
        "is_end_open_utc": str(ms_to_utc(split["is_end_open_ms"])),
        "is_end_open_shanghai": str(ms_to_shanghai(split["is_end_open_ms"])),
        "oos_first_utc": str(ms_to_utc(split["oos_first_open_ms"])),
        "series_last_utc": str(ms_to_utc(split["series_last_open_ms"])),
        "series_last_shanghai": str(ms_to_shanghai(split["series_last_open_ms"])),
        "hl_native_first_utc": str(ms_to_utc(hl_full.first_open_ms)),
        "hl_native_last_utc": str(ms_to_utc(hl_full.last_open_ms)),
        "note": "IS = first 120*24h from first Binance 15m open; OOS = remainder (~60d). "
                "HL native 15m is a separate ~52d cross-check track.",
    })

    specs_doc = load_specs(Path(args.specs))
    strategies = specs_doc["strategies"]
    if args.only:
        want = set(args.only.split(","))
        strategies = [s for s in strategies if s["spec_id"] in want]

    # ---- IS slice: no OOS bars present ----
    is_track = slice_track(bn_full, end_close_ms=split["is_last_close_ms"])
    log(f"IS track BTC 15m bars={len(is_track.c15['BTC'])} first={ms_to_utc(is_track.first_open_ms)} last_open={ms_to_utc(is_track.last_open_ms)}")
    # signal start: after a modest warmup but still inside IS (history from series start is present)
    # We allow signals from the first IS bar; generators will skip until their own warmup is met.
    is_signal_start = is_track.first_open_ms

    log("Building IS pivot cache...")
    t1 = time.time()
    is_cache = PivotCache(is_track, close_L=2, hl_L=2)
    log(f"Pivot cache in {time.time()-t1:.1f}s")

    is_results = {}
    for s in strategies:
        sid = s["spec_id"]
        log(f"==== IS generate+run {sid} ====")
        try:
            pack = run_one(s, is_track, is_cache, is_signal_start, f"IS:{sid}")
        except Exception as e:
            log(f"FAILED {sid}: {e!r}")
            import traceback
            traceback.print_exc()
            is_results[sid] = {"error": repr(e)}
            continue
        lite = {
            "spec_id": sid,
            "title": s.get("title"),
            "hypers": hypers_of(s),
            "n_candidates": pack["n_candidates"],
            "n_signals": pack["n_signals"],
            "n_make_signal_skipped": pack["n_make_signal_skipped"],
            "diag": pack["diag"],
            "elapsed_s": pack["elapsed_s"],
            "n_degraded_signals": pack["n_degraded_signals"],
            "missing_counts": pack["missing_counts"],
            "flow_stats": pack["flow_stats"],
            "metrics": metrics_lite(pack["metrics"]),
        }
        is_results[sid] = lite
        dump_json(OUT / f"{args.out_prefix}_{sid}.json", lite)
        # also dump trades separately
        dump_json(OUT / f"{args.out_prefix}_{sid}_trades.json", pack["metrics"]["trades"][:2000])
        m = pack["metrics"]
        log(
            f"  signals={pack['n_signals']} closed={m['n_closed']} open={m['n_open_end']} "
            f"expR={m['expectancy_R']} PF={m['profit_factor']} ddR={m['max_dd_R']} "
            f"pnl={m['sum_pnl_usd']} coins={m['pnl_by_coin']} elapsed={pack['elapsed_s']}s"
        )
        log(f"  diag={pack['diag']}")

    dump_json(OUT / f"{args.out_prefix}_summary.json", is_results)
    log("IS0 done.")


if __name__ == "__main__":
    main()
