#!/usr/bin/env python3
"""One-shot OOS + HL-native + 1.5x friction after locked IS specs. No retuning."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

LAB = Path("/workspace/quant_overnight_lab")
sys.path.insert(0, str(LAB))

from audit.common import (
    FlowFilter,
    LAB as LAB_PATH,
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
from audit.generators import GENERATORS, PivotCache, candidates_to_signals
from audit.run_audit import generate_for_spec, metrics_lite, log, dump_json, OUT


def run_pack(spec, track, cache, start_open_ms, label, fee_mult=1.0, slip_mult=1.0):
    flow = FlowFilter(track, fail_open=False)
    pack = generate_for_spec(spec, track, cache, flow, start_open_ms=start_open_ms)
    t0 = time.time()
    result = run_engine(track, pack["signals"], fee_mult=fee_mult, slip_mult=slip_mult)
    eng_s = time.time() - t0
    mets = trade_metrics(result, label)
    return pack, mets, result, eng_s


def slim_metrics(m):
    d = metrics_lite(m)
    # keep a short trade list id for audit but not thousands of rows in the main file
    return d


def main():
    specs = load_specs(LAB / "02_strategy_specs_locked.json")
    log("Loading tracks...")
    bn_full, hl_full, split = load_full_tracks()
    log(
        f"SPLIT IS_end={ms_to_utc(split['is_end_open_ms'])} "
        f"OOS_first={ms_to_utc(split['oos_first_open_ms'])} "
        f"HL_first={ms_to_utc(hl_full.first_open_ms)} HL_last={ms_to_utc(hl_full.last_open_ms)}"
    )

    # Full BN track (history + OOS) for causal OOS signal gen; signals start at OOS open.
    log("Building full-BN and HL pivot caches...")
    t0 = time.time()
    bn_cache = PivotCache(bn_full, close_L=2, hl_L=2)
    hl_cache = PivotCache(hl_full, close_L=2, hl_L=2)
    log(f"caches in {time.time()-t0:.1f}s")

    # IS metrics already computed under locked-equivalent prefixes
    is_source = {
        "mr_t_snr_reclaim": "is2",
        "kyle_williams_climax_short": "is2",
        "patrick_till_pbd": "is2",
        "bnf_25d_bias_mean_reversion": "is2",
        "laoemo_midtrend_pyramid": "is2",
        "umar_ashraf_session_reversal_short": "is3",
    }

    audit = {
        "generated_at_shanghai": str(ms_to_shanghai(int(time.time() * 1000))),
        "locked_specs": str(LAB / "02_strategy_specs_locked.json"),
        "split": {
            **{k: int(v) for k, v in split.items()},
            "is_end_open_utc": str(ms_to_utc(split["is_end_open_ms"])),
            "is_end_open_shanghai": str(ms_to_shanghai(split["is_end_open_ms"])),
            "oos_first_utc": str(ms_to_utc(split["oos_first_open_ms"])),
            "oos_first_shanghai": str(ms_to_shanghai(split["oos_first_open_ms"])),
            "series_first_utc": str(ms_to_utc(split["series_first_open_ms"])),
            "series_last_utc": str(ms_to_utc(split["series_last_open_ms"])),
            "hl_native_first_utc": str(ms_to_utc(hl_full.first_open_ms)),
            "hl_native_last_utc": str(ms_to_utc(hl_full.last_open_ms)),
            "hl_native_first_shanghai": str(ms_to_shanghai(hl_full.first_open_ms)),
            "note": "IS=first 120d of Binance 15m series; OOS=remainder ~60d. HL native 15m is a separate ~52d cross-check (starts 2026-10-09, inside OOS).",
        },
        "red_line_mapping": {
            "total_trades": "IS closed + OOS closed (engine positions_closed, net of fees and funding)",
            "oos_trades": "OOS closed only",
            "oos_expectancy_R": "mean(realized_pnl_usd/100) on OOS closed trades",
            "profit_factor": "OOS primary gate: gross_win/gross_loss on OOS; also reported for IS, HL, 1.5x",
            "max_drawdown": "OOS primary gate: max peak-to-trough of cumulative R in close-time order; also USD = R*100",
            "pos_coin_frac": "OOS: share of coins with sum PnL>0 among coins that had at least one closed trade",
            "insufficient_sample": "if a metric is None (0 OOS trades, PF undefined), the gate fails",
        },
        "strategies": {},
    }

    oos_start = split["oos_first_open_ms"]
    # For OOS execution, only need candles from OOS onward (signals confirm in OOS).
    # Passing full BN 15m is also fine (no IS signals). Use full so mid-path funding exists if we had carry — we don't.

    for spec in specs["strategies"]:
        sid = spec["spec_id"]
        log(f"======== FINAL {sid} ========")
        rec = {
            "spec_id": sid,
            "title": spec.get("title"),
            "hypers_locked": hypers_of(spec),
            "is_source_file": f"audit_outputs/{is_source[sid]}_{sid}.json",
        }
        # load IS
        is_path = OUT / f"{is_source[sid]}_{sid}.json"
        is_doc = json.loads(is_path.read_text())
        rec["IS"] = {
            "n_signals": is_doc["n_signals"],
            "n_degraded_signals": is_doc.get("n_degraded_signals"),
            "missing_counts": is_doc.get("missing_counts"),
            "flow_stats": is_doc.get("flow_stats"),
            "diag": is_doc.get("diag"),
            "metrics": is_doc["metrics"],
        }

        # OOS 1.0x
        log(f"  OOS generate+run {sid}")
        pack, mets, result, eng_s = run_pack(spec, bn_full, bn_cache, oos_start, f"OOS:{sid}")
        log(
            f"  OOS signals={pack['n_signals']} closed={mets['n_closed']} expR={mets['expectancy_R']} "
            f"PF={mets['profit_factor']} ddR={mets['max_dd_R']} pnl={mets['sum_pnl_usd']} "
            f"gen={pack['elapsed_s']}s eng={eng_s:.1f}s"
        )
        rec["OOS"] = {
            "n_candidates": pack["n_candidates"],
            "n_signals": pack["n_signals"],
            "n_degraded_signals": pack["n_degraded_signals"],
            "missing_counts": pack["missing_counts"],
            "flow_stats": pack["flow_stats"],
            "diag": pack["diag"],
            "metrics": slim_metrics(mets),
        }
        dump_json(OUT / f"oos_{sid}_trades.json", mets["trades"])

        # OOS 1.5x friction — same signals, no regeneration / no retune
        log(f"  OOS 1.5x {sid}")
        res15 = run_engine(bn_full, pack["signals"], fee_mult=1.5, slip_mult=1.5)
        m15 = trade_metrics(res15, f"OOS_1.5x:{sid}")
        rec["OOS_1_5x"] = {"metrics": slim_metrics(m15)}
        log(f"  OOS1.5x closed={m15['n_closed']} expR={m15['expectancy_R']} PF={m15['profit_factor']} ddR={m15['max_dd_R']}")

        # HL native 1.0x — entire native window as cross-check
        log(f"  HL native {sid}")
        hpack, hmets, hres, heng = run_pack(spec, hl_full, hl_cache, hl_full.first_open_ms, f"HL:{sid}")
        log(
            f"  HL signals={hpack['n_signals']} closed={hmets['n_closed']} expR={hmets['expectancy_R']} "
            f"PF={hmets['profit_factor']} ddR={hmets['max_dd_R']} pnl={hmets['sum_pnl_usd']} gen={hpack['elapsed_s']}s"
        )
        rec["HL_native"] = {
            "n_candidates": hpack["n_candidates"],
            "n_signals": hpack["n_signals"],
            "n_degraded_signals": hpack["n_degraded_signals"],
            "missing_counts": hpack["missing_counts"],
            "flow_stats": hpack["flow_stats"],
            "diag": hpack["diag"],
            "metrics": slim_metrics(hmets),
        }
        dump_json(OUT / f"hl_{sid}_trades.json", hmets["trades"])

        log(f"  HL 1.5x {sid}")
        h15 = run_engine(hl_full, hpack["signals"], fee_mult=1.5, slip_mult=1.5)
        hm15 = trade_metrics(h15, f"HL_1.5x:{sid}")
        rec["HL_1_5x"] = {"metrics": slim_metrics(hm15)}
        log(f"  HL1.5x closed={hm15['n_closed']} expR={hm15['expectancy_R']} PF={hm15['profit_factor']} ddR={hm15['max_dd_R']}")

        is_n = rec["IS"]["metrics"]["n_closed"]
        oos_n = rec["OOS"]["metrics"]["n_closed"]
        rec["gates"] = promotion_gates(is_n + oos_n, rec["OOS"]["metrics"])
        rec["promoted"] = bool(rec["gates"]["all_pass"])
        log(f"  PROMOTED={rec['promoted']} total_n={is_n+oos_n} gates={ {k:v['pass'] for k,v in rec['gates']['checks'].items()} }")
        audit["strategies"][sid] = rec
        dump_json(OUT / f"final_{sid}.json", rec)

    promoted = [sid for sid, r in audit["strategies"].items() if r["promoted"]]
    killed = [sid for sid, r in audit["strategies"].items() if not r["promoted"]]
    audit["promoted_ids"] = promoted
    audit["killed_ids"] = killed
    dump_json(LAB / "04_audit_metrics.json", audit)
    dump_json(LAB / "04_promoted.json", {
        "promoted": promoted,
        "killed": killed,
        "source": str(LAB / "04_audit_metrics.json"),
        "locked_specs": str(LAB / "02_strategy_specs_locked.json"),
    })
    # also copy under audit_outputs
    dump_json(OUT / "04_audit_metrics.json", audit)
    dump_json(OUT / "04_promoted.json", {"promoted": promoted, "killed": killed})
    log(f"DONE promoted={promoted} killed={killed}")


if __name__ == "__main__":
    main()
