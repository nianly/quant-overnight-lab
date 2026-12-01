#!/usr/bin/env python3
"""Fetch dual-track historical data for the 12 paper-desk majors.

Tracks
  A. Hyperliquid public /info (mainnet https://api.hyperliquid.xyz/info)
     - candleSnapshot: native 15m (API keeps only the most recent 5000 bars,
       ~52 days), plus 1h and 4h for 180 days.
     - fundingHistory: hourly rates, paginated (500/page), target 180 days.
  B. Binance USDT-M public endpoints
     - /fapi/v1/klines: 180 days of 15m / 1h / 4h
     - /futures/data/openInterestHist: all three periods, as far as the
       official endpoint allows (empirically ~30 days; startTime older than
       that returns -1130).
     - /futures/data/takerlongshortRatio: same window, used to build CVD.

Writes parquet files under /workspace/quant_overnight_lab/data/ plus
manifest.json and COVERAGE.md. Re-runnable; existing complete files are
skipped unless --force is set.

No exchange write endpoints are called.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import requests

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
TZ_SH = timezone(timedelta(hours=8), name="Asia/Shanghai")
UTC = timezone.utc

# Exact 12-majors list from Mac mini spider-auto-paper:
# spider_trading/connectors/hyperliquid.py DEFAULT_MAJORS
HL_COINS = ["BTC", "ETH", "SOL", "HYPE", "BNB", "XRP", "DOGE", "ADA", "LINK", "AVAX", "AAVE", "ZEC"]
# Implicit mapping used by majors_desk_bridge._fetch_binance_perp_prices:
# Binance USDT-M symbol = HL coin + "USDT"
BN_SYMBOLS = {c: f"{c}USDT" for c in HL_COINS}

HL_INFO = "https://api.hyperliquid.xyz/info"
BN_KLINES = "https://fapi.binance.com/fapi/v1/klines"
BN_OI = "https://fapi.binance.com/futures/data/openInterestHist"
BN_TAKER = "https://fapi.binance.com/futures/data/takerlongshortRatio"

INTERVAL_MS = {"15m": 15 * 60 * 1000, "1h": 60 * 60 * 1000, "4h": 4 * 60 * 60 * 1000}
HL_CANDLE_CAP = 5000
DAYS_180 = 180
# Binance futures/data endpoints reject startTime older than ~30 days.
BN_DATA_MAX_DAYS = 30

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "quant-overnight-lab/1.0 (research; read-only)", "Accept": "application/json"})


def now_ms() -> int:
    return int(time.time() * 1000)


def ms_to_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def ms_to_sh(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=TZ_SH).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def sleep_backoff(attempt: int, base: float = 0.8) -> None:
    time.sleep(min(30.0, base * (2 ** attempt)))


def http_json(method: str, url: str, *, json_body=None, params=None, timeout=40, max_retries=7) -> Any:
    last_err: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            if method == "POST":
                resp = SESSION.post(url, json=json_body, timeout=timeout)
            else:
                resp = SESSION.get(url, params=params, timeout=timeout)
            if resp.status_code == 429:
                sleep_backoff(attempt, base=1.5)
                last_err = RuntimeError(f"429 {url}")
                continue
            if resp.status_code >= 500:
                sleep_backoff(attempt)
                last_err = RuntimeError(f"{resp.status_code} {url} {resp.text[:200]}")
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code} {url} params={params} body={resp.text[:400]}")
            return resp.json()
        except (requests.RequestException, ValueError) as exc:
            last_err = exc
            sleep_backoff(attempt)
    raise RuntimeError(f"request failed after {max_retries} retries: {method} {url} last={last_err}")


def write_parquet(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    table = pa.Table.from_pandas(df, preserve_index=False)
    pq.write_table(table, tmp, compression="zstd")
    tmp.replace(path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def detect_gaps(times_ms: List[int], step_ms: int, tol_ms: Optional[int] = None) -> List[Dict[str, Any]]:
    """Count only real missing bars. A small tolerance absorbs official timestamp
    jitter (Hyperliquid fundingHistory stamps wander by a few hundred ms around
    the UTC hour). missing_bars == 0 is not recorded as a gap.
    """
    if len(times_ms) < 2:
        return []
    if tol_ms is None:
        tol_ms = min(5000, max(1000, step_ms // 12))
    gaps = []
    for a, b in zip(times_ms, times_ms[1:]):
        if b - a <= step_ms + tol_ms:
            continue
        missing = int(round((b - a) / step_ms)) - 1
        if missing < 1:
            continue
        gaps.append({
            "from_exclusive_utc": ms_to_utc(a),
            "to_exclusive_utc": ms_to_utc(b),
            "from_exclusive_shanghai": ms_to_sh(a),
            "to_exclusive_shanghai": ms_to_sh(b),
            "missing_bars": missing,
            "gap_ms": int(b - a),
        })
    return gaps


def coverage_row(path: Path, df: pd.DataFrame, time_col: str, step_ms: Optional[int],
                 source: str, symbol: str, interval: Optional[str], extra: Optional[Dict] = None) -> Dict[str, Any]:
    times = df[time_col].astype("int64").tolist()
    start, end = int(times[0]), int(times[-1])
    gaps = detect_gaps(times, step_ms) if step_ms else []
    expected = int((end - start) / step_ms) + 1 if step_ms and end >= start else len(times)
    row = {
        "path": str(path.relative_to(ROOT)),
        "source": source,
        "symbol": symbol,
        "interval": interval,
        "rows": int(len(df)),
        "expected_rows_if_regular": expected if step_ms else None,
        "start_utc": ms_to_utc(start),
        "end_utc": ms_to_utc(end),
        "start_shanghai": ms_to_sh(start),
        "end_shanghai": ms_to_sh(end),
        "span_days": round((end - start) / 86400000, 4),
        "gap_count": len(gaps),
        "missing_bars": int(sum(g["missing_bars"] for g in gaps)),
        "gaps": gaps,
        "sha256": sha256_file(path) if path.exists() else None,
        "bytes": path.stat().st_size if path.exists() else 0,
    }
    if extra:
        row.update(extra)
    return row


def drop_incomplete(df: pd.DataFrame, close_col: str, now: int) -> pd.DataFrame:
    return df[df[close_col].astype("int64") < now].copy()


# ---------- Hyperliquid ----------

def fetch_hl_candles(coin: str, interval: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    payload = http_json("POST", HL_INFO, json_body={
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": int(start_ms), "endTime": int(end_ms)},
    })
    if not isinstance(payload, list):
        raise RuntimeError(f"unexpected HL candle payload for {coin} {interval}: {type(payload)}")
    rows = []
    for c in payload:
        rows.append({
            "time_open_ms": int(c["t"]),
            "time_close_ms": int(c["T"]),
            "open": float(c["o"]),
            "high": float(c["h"]),
            "low": float(c["l"]),
            "close": float(c["c"]),
            "volume": float(c["v"]),
            "trades": int(c.get("n") or 0),
            "coin": coin,
            "interval": interval,
            "source": "hyperliquid.info.candleSnapshot",
            "network": "mainnet",
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.drop_duplicates(subset=["time_open_ms"]).sort_values("time_open_ms").reset_index(drop=True)
    return drop_incomplete(df, "time_close_ms", now_ms())


def fetch_hl_funding(coin: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    """Paginate fundingHistory (max 500 rows/call) from start_ms through end_ms."""
    cursor = int(start_ms)
    all_rows: Dict[int, Dict[str, Any]] = {}
    pages = 0
    # Safety cap: 180d * 24h = 4320, 500/page => ~9 pages; allow 20.
    while cursor < end_ms and pages < 30:
        payload = http_json("POST", HL_INFO, json_body={
            "type": "fundingHistory",
            "coin": coin,
            "startTime": cursor,
            "endTime": int(end_ms),
        })
        pages += 1
        time.sleep(0.15)
        if not payload:
            break
        if not isinstance(payload, list):
            raise RuntimeError(f"unexpected funding payload for {coin}: {type(payload)}")
        max_t = cursor
        new = 0
        for item in payload:
            t = int(item["time"])
            if t < start_ms or t > end_ms:
                continue
            if t not in all_rows:
                new += 1
            all_rows[t] = {
                "time_ms": t,
                "coin": coin,
                "funding_rate": float(item["fundingRate"]),  # hourly decimal, e.g. 0.0000125
                "premium": float(item.get("premium") or 0.0),
                "source": "hyperliquid.info.fundingHistory",
                "network": "mainnet",
            }
            if t > max_t:
                max_t = t
        if new == 0:
            break
        # Next page starts at last timestamp; overlap is de-duplicated by time_ms.
        next_cursor = max_t
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if len(payload) < 500:
            # Might still continue if the API returns <500 but more remains; try one more
            # only if we have not reached end_ms. If the page is short and max_t is near end, stop.
            if max_t >= end_ms - 3600_000:
                break
    df = pd.DataFrame(list(all_rows.values()))
    if df.empty:
        return df
    return df.sort_values("time_ms").reset_index(drop=True)


# ---------- Binance ----------

def fetch_bn_klines(symbol: str, interval: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    step = INTERVAL_MS[interval]
    cursor = int(start_ms)
    rows: List[Dict[str, Any]] = []
    while cursor < end_ms:
        batch = http_json("GET", BN_KLINES, params={
            "symbol": symbol,
            "interval": interval,
            "startTime": cursor,
            "endTime": int(end_ms),
            "limit": 1500,
        })
        time.sleep(0.08)
        if not batch:
            break
        for k in batch:
            rows.append({
                "time_open_ms": int(k[0]),
                "time_close_ms": int(k[6]),
                "open": float(k[1]),
                "high": float(k[2]),
                "low": float(k[3]),
                "close": float(k[4]),
                "volume": float(k[5]),
                "quote_volume": float(k[7]),
                "trades": int(k[8]),
                "taker_buy_base": float(k[9]),
                "taker_buy_quote": float(k[10]),
                "symbol": symbol,
                "interval": interval,
                "source": "binance.fapi.v1.klines",
            })
        last_open = int(batch[-1][0])
        if last_open <= cursor:
            break
        cursor = last_open + step
        if len(batch) < 1500:
            break
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.drop_duplicates(subset=["time_open_ms"]).sort_values("time_open_ms").reset_index(drop=True)
    return drop_incomplete(df, "time_close_ms", now_ms())


def _bn_data_earliest_ms(now: int) -> int:
    # 30 calendar days; subtract 2 minutes of slack so startTime stays accepted.
    return now - BN_DATA_MAX_DAYS * 86400_000 + 120_000


def fetch_bn_data_series(url: str, symbol: str, period: str, start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
    """Paginate Binance futures/data endpoints (limit 500, ~30d history).

    Each request covers an inclusive window of at most 500 period slots.
    A 501-slot window plus limit=500 can drop the first bar of a page on
    endpoints that return the newest 500 rows in the window. The batch is
    sorted by timestamp before advancing the cursor, and a short last page
    does not stop pagination while cursor has not reached end_ms.
    """
    step = INTERVAL_MS[period]
    # Align the first cursor up to the period grid so the window contains
    # a full 500 slots rather than 499.
    cursor = int(start_ms)
    if cursor % step != 0:
        cursor = cursor + (step - cursor % step)
    out: List[Dict[str, Any]] = []
    empty_streak = 0
    seen: set = set()
    while cursor < end_ms:
        window_end = min(int(end_ms), cursor + 499 * step)
        if window_end < cursor:
            break
        try:
            batch = http_json("GET", url, params={
                "symbol": symbol,
                "period": period,
                "startTime": cursor,
                "endTime": window_end,
                "limit": 500,
            })
        except RuntimeError as exc:
            msg = str(exc)
            if "-1130" in msg or "startTime" in msg:
                cursor = cursor + 86400_000
                empty_streak += 1
                if empty_streak > 5:
                    break
                continue
            raise
        time.sleep(0.12)
        if not batch:
            empty_streak += 1
            cursor = window_end + step
            if empty_streak > 3:
                break
            continue
        empty_streak = 0
        batch = sorted(batch, key=lambda it: int(it["timestamp"]))
        new_items = 0
        for it in batch:
            ts = int(it["timestamp"])
            if ts in seen:
                continue
            seen.add(ts)
            out.append(it)
            new_items += 1
        last_ts = int(batch[-1]["timestamp"])
        next_cursor = last_ts + step
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if new_items == 0:
            break
    return out


def fetch_bn_oi(symbol: str, period: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    raw = fetch_bn_data_series(BN_OI, symbol, period, start_ms, end_ms)
    rows = []
    for it in raw:
        rows.append({
            "time_ms": int(it["timestamp"]),
            "symbol": symbol,
            "interval": period,
            "sum_open_interest": float(it["sumOpenInterest"]),
            "sum_open_interest_value": float(it["sumOpenInterestValue"]),
            "cmc_circulating_supply": float(it["CMCCirculatingSupply"]) if it.get("CMCCirculatingSupply") not in (None, "") else None,
            "source": "binance.futures.data.openInterestHist",
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    return df.drop_duplicates(subset=["time_ms"]).sort_values("time_ms").reset_index(drop=True)


def fetch_bn_taker(symbol: str, period: str, start_ms: int, end_ms: int) -> Tuple[pd.DataFrame, pd.DataFrame]:
    raw = fetch_bn_data_series(BN_TAKER, symbol, period, start_ms, end_ms)
    rows = []
    for it in raw:
        buy = float(it["buyVol"])
        sell = float(it["sellVol"])
        rows.append({
            "time_ms": int(it["timestamp"]),
            "symbol": symbol,
            "interval": period,
            "buy_vol": buy,
            "sell_vol": sell,
            "buy_sell_ratio": float(it["buySellRatio"]),
            "delta_vol": buy - sell,
            "source": "binance.futures.data.takerlongshortRatio",
        })
    taker = pd.DataFrame(rows)
    if taker.empty:
        return taker, taker
    taker = taker.drop_duplicates(subset=["time_ms"]).sort_values("time_ms").reset_index(drop=True)
    cvd = taker.copy()
    cvd["cvd"] = cvd["delta_vol"].cumsum()
    cvd["source"] = "derived.from.takerlongshortRatio.cumsum(buyVol-sellVol)"
    cvd["cvd_note"] = "CVD resets to 0 at the first available bar of this download; not an all-time venue CVD."
    return taker, cvd[["time_ms", "symbol", "interval", "delta_vol", "cvd", "source", "cvd_note"]]


# ---------- Orchestration ----------

def collect_all(force: bool = False, coins: Optional[List[str]] = None) -> Dict[str, Any]:
    end = now_ms()
    start_180 = end - DAYS_180 * 86400_000
    bn_data_start = _bn_data_earliest_ms(end)
    wanted = coins or HL_COINS
    coverage: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    fetched_at_utc = ms_to_utc(end)
    fetched_at_shanghai = ms_to_sh(end)

    def maybe_skip(path: Path) -> bool:
        return path.exists() and not force and path.stat().st_size > 0

    # A. Hyperliquid candles
    for coin in wanted:
        for interval in ("15m", "1h", "4h"):
            path = DATA / "hyperliquid" / "candles" / interval / f"{coin}.parquet"
            try:
                if interval == "15m":
                    # API retains only the most recent 5000 bars (~52.08 days).
                    start = end - HL_CANDLE_CAP * INTERVAL_MS[interval]
                else:
                    start = start_180
                print(f"[HL candles] {coin} {interval} ...", flush=True)
                if maybe_skip(path):
                    df = pd.read_parquet(path)
                    print(f"  skip existing {path} rows={len(df)}", flush=True)
                else:
                    df = fetch_hl_candles(coin, interval, start, end)
                    if df.empty:
                        raise RuntimeError("empty candle frame")
                    write_parquet(path, df)
                    time.sleep(0.2)
                coverage.append(coverage_row(
                    path, df, "time_open_ms", INTERVAL_MS[interval],
                    "hyperliquid.info.candleSnapshot", coin, interval,
                    extra={"api_max_bars": HL_CANDLE_CAP if interval == "15m" else None,
                           "requested_start_utc": ms_to_utc(start)},
                ))
            except Exception as exc:
                errors.append({"task": f"hl_candles:{coin}:{interval}", "error": str(exc)})
                print(f"  ERROR {exc}", flush=True)

        # funding
        path = DATA / "hyperliquid" / "funding" / f"{coin}.parquet"
        try:
            print(f"[HL funding] {coin} ...", flush=True)
            if maybe_skip(path):
                df = pd.read_parquet(path)
                print(f"  skip existing {path} rows={len(df)}", flush=True)
            else:
                df = fetch_hl_funding(coin, start_180, end)
                if df.empty:
                    raise RuntimeError("empty funding frame")
                write_parquet(path, df)
            coverage.append(coverage_row(
                path, df, "time_ms", 3600_000,
                "hyperliquid.info.fundingHistory", coin, "1h",
                extra={"requested_start_utc": ms_to_utc(start_180)},
            ))
        except Exception as exc:
            errors.append({"task": f"hl_funding:{coin}", "error": str(exc)})
            print(f"  ERROR {exc}", flush=True)

    # B. Binance klines + OI + taker/CVD
    for coin in wanted:
        symbol = BN_SYMBOLS[coin]
        for interval in ("15m", "1h", "4h"):
            path = DATA / "binance" / "klines" / interval / f"{symbol}.parquet"
            try:
                print(f"[BN klines] {symbol} {interval} ...", flush=True)
                if maybe_skip(path):
                    df = pd.read_parquet(path)
                    print(f"  skip existing {path} rows={len(df)}", flush=True)
                else:
                    df = fetch_bn_klines(symbol, interval, start_180, end)
                    if df.empty:
                        raise RuntimeError("empty klines frame")
                    write_parquet(path, df)
                coverage.append(coverage_row(
                    path, df, "time_open_ms", INTERVAL_MS[interval],
                    "binance.fapi.v1.klines", symbol, interval,
                    extra={"requested_start_utc": ms_to_utc(start_180)},
                ))
            except Exception as exc:
                errors.append({"task": f"bn_klines:{symbol}:{interval}", "error": str(exc)})
                print(f"  ERROR {exc}", flush=True)

            # OI
            path = DATA / "binance" / "open_interest" / interval / f"{symbol}.parquet"
            try:
                print(f"[BN OI] {symbol} {interval} ...", flush=True)
                if maybe_skip(path):
                    df = pd.read_parquet(path)
                    print(f"  skip existing {path} rows={len(df)}", flush=True)
                else:
                    df = fetch_bn_oi(symbol, interval, bn_data_start, end)
                    if df.empty:
                        raise RuntimeError("empty OI frame (endpoint may have rejected the window)")
                    write_parquet(path, df)
                coverage.append(coverage_row(
                    path, df, "time_ms", INTERVAL_MS[interval],
                    "binance.futures.data.openInterestHist", symbol, interval,
                    extra={"requested_start_utc": ms_to_utc(bn_data_start),
                           "api_history_note": "official futures/data openInterestHist rejects startTime older than ~30 days (HTTP -1130)"},
                ))
            except Exception as exc:
                errors.append({"task": f"bn_oi:{symbol}:{interval}", "error": str(exc)})
                print(f"  ERROR {exc}", flush=True)

            # taker + CVD
            path_t = DATA / "binance" / "taker_ls" / interval / f"{symbol}.parquet"
            path_c = DATA / "binance" / "cvd" / interval / f"{symbol}.parquet"
            try:
                print(f"[BN taker/CVD] {symbol} {interval} ...", flush=True)
                if maybe_skip(path_t) and maybe_skip(path_c):
                    taker = pd.read_parquet(path_t)
                    cvd = pd.read_parquet(path_c)
                    print(f"  skip existing {path_t} rows={len(taker)}", flush=True)
                else:
                    taker, cvd = fetch_bn_taker(symbol, interval, bn_data_start, end)
                    if taker.empty:
                        raise RuntimeError("empty taker frame (endpoint may have rejected the window)")
                    write_parquet(path_t, taker)
                    write_parquet(path_c, cvd)
                coverage.append(coverage_row(
                    path_t, taker, "time_ms", INTERVAL_MS[interval],
                    "binance.futures.data.takerlongshortRatio", symbol, interval,
                    extra={"requested_start_utc": ms_to_utc(bn_data_start),
                           "api_history_note": "official futures/data takerlongshortRatio rejects startTime older than ~30 days (HTTP -1130)"},
                ))
                coverage.append(coverage_row(
                    path_c, cvd, "time_ms", INTERVAL_MS[interval],
                    "derived.from.takerlongshortRatio.cumsum(buyVol-sellVol)", symbol, interval,
                    extra={"cvd_reset": "first bar of this download = 0"},
                ))
            except Exception as exc:
                errors.append({"task": f"bn_taker:{symbol}:{interval}", "error": str(exc)})
                print(f"  ERROR {exc}", flush=True)

    manifest = {
        "generated_at_utc": fetched_at_utc,
        "generated_at_shanghai": fetched_at_shanghai,
        "hl_coins": wanted,
        "binance_map": {c: BN_SYMBOLS[c] for c in wanted},
        "sources": {
            "hyperliquid_info": HL_INFO,
            "binance_klines": BN_KLINES,
            "binance_open_interest": BN_OI,
            "binance_taker_ls": BN_TAKER,
        },
        "requests": {
            "hl_15m": "native max 5000 bars (~52 days)",
            "hl_1h_4h": "180 days",
            "hl_funding": "180 days hourly, paginated 500/page",
            "bn_klines": "180 days 15m/1h/4h",
            "bn_oi_taker": "requested 180 days; official futures/data window is ~30 days",
        },
        "files": coverage,
        "errors": errors,
    }
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    write_coverage_md(manifest)
    print(f"Wrote {DATA / 'manifest.json'} and COVERAGE.md; errors={len(errors)} files={len(coverage)}", flush=True)
    return manifest


def write_coverage_md(manifest: Dict[str, Any]) -> None:
    lines = [
        "# Dual-track data coverage",
        "",
        f"- Generated at (UTC): `{manifest['generated_at_utc']}`",
        f"- Generated at (Asia/Shanghai, UTC+8): `{manifest['generated_at_shanghai']}`",
        f"- Hyperliquid coins: `{', '.join(manifest['hl_coins'])}`",
        "- Binance USDT-M map: " + ", ".join(f"{k}→{v}" for k, v in manifest["binance_map"].items()),
        "",
        "## Requested vs available",
        "",
        "| Track | Requested | Notes |",
        "| --- | --- | --- |",
        "| HL candleSnapshot 15m | longest native 15m (~50d / 5000-bar cap) | API keeps only the most recent 5000 bars per market/interval |",
        "| HL candleSnapshot 1h / 4h | 180 days | under the 5000-bar cap |",
        "| HL fundingHistory | 180 days (hourly) | paginated, 500 rows/call |",
        "| Binance klines 15m / 1h / 4h | 180 days | `/fapi/v1/klines`, paginated 1500/call |",
        "| Binance openInterestHist | 180 days | official endpoint rejects `startTime` older than ~30 days (`code=-1130`) |",
        "| Binance takerlongshortRatio + CVD | 180 days | same ~30-day official window; CVD = cumsum(buyVol-sellVol), resets at first available bar |",
        "",
        "## File inventory",
        "",
        "| File | Source | Symbol | Interval | Start (UTC) | End (UTC) | Start (Asia/Shanghai) | End (Asia/Shanghai) | Rows | Missing bars | Gaps | Span days |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for f in manifest["files"]:
        lines.append(
            f"| `{f['path']}` | {f['source']} | {f['symbol']} | {f['interval']} | "
            f"{f['start_utc']} | {f['end_utc']} | {f['start_shanghai']} | {f['end_shanghai']} | "
            f"{f['rows']} | {f['missing_bars']} | {f['gap_count']} | {f['span_days']} |"
        )
    lines += ["", "## Gaps and anomalies", ""]
    any_gap = False
    for f in manifest["files"]:
        if f["gaps"]:
            any_gap = True
            lines.append(f"### `{f['path']}` ({f['symbol']} {f['interval']}, {f['gap_count']} gaps, {f['missing_bars']} missing)")
            for g in f["gaps"][:20]:
                lines.append(
                    f"- missing {g['missing_bars']} bars between {g['from_exclusive_utc']} and {g['to_exclusive_utc']} "
                    f"(Shanghai {g['from_exclusive_shanghai']} → {g['to_exclusive_shanghai']})"
                )
            if len(f["gaps"]) > 20:
                lines.append(f"- ... {len(f['gaps']) - 20} more gaps omitted")
            lines.append("")
    if not any_gap:
        lines.append("No intra-series gaps detected on a regular grid for the files that were written.")
        lines.append("")
    lines += ["## Fetch errors", ""]
    if manifest["errors"]:
        for e in manifest["errors"]:
            lines.append(f"- `{e['task']}`: {e['error']}")
    else:
        lines.append("None.")
    lines += [
        "",
        "## Provenance",
        "",
        "- 12-coin list: Mac mini `/Users/niana/LocalProjects/spider-auto-paper/spider_trading/connectors/hyperliquid.py` `DEFAULT_MAJORS`.",
        "- Binance symbol map: `majors_desk_bridge._fetch_binance_perp_prices` treats USDT-M `SYMBOL` as `{coin}USDT`.",
        "- Incomplete (still-open) candles are dropped (`time_close_ms < fetch time`).",
        "- No gaps were filled; missing hours in funding or bars in klines remain gaps.",
        "- Re-run: `/workspace/quant_overnight_lab/.venv/bin/python /workspace/quant_overnight_lab/fetch_dual_track_data.py`",
        "",
    ]
    (DATA / "COVERAGE.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="re-download even if parquet files exist")
    parser.add_argument("--coins", nargs="*", help="optional subset of HL coins")
    args = parser.parse_args()
    coins = [c.upper() for c in args.coins] if args.coins else None
    if coins:
        unknown = [c for c in coins if c not in HL_COINS]
        if unknown:
            print(f"unknown coins: {unknown}; allowed={HL_COINS}", file=sys.stderr)
            return 2
    manifest = collect_all(force=args.force, coins=coins)
    return 1 if manifest["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
