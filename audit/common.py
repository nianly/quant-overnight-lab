"""Shared data, features, flow-filter, metrics for the overnight audit.

Causal indicators only. Callers must slice data at the IS cut before
generating IS signals so OOS bars never enter IS decisions.
"""
from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

LAB = Path("/workspace/quant_overnight_lab")
if str(LAB) not in sys.path:
    sys.path.insert(0, str(LAB))

from strict_backtester import (  # noqa: E402
    DEFAULT_MAJORS,
    DEFAULT_EQUITY_USD,
    EXEC_SLIPPAGE,
    TAKER_FEE_RATE,
    STOP_STRESS_SLIPPAGE,
    INTERVAL_15M_MS,
    HOUR_MS,
    EngineConfig,
    Signal,
    StrictBacktester,
    load_hl_candles,
    load_hl_funding,
    load_bn_klines,
    stressed_distance,
    radar_net_rr,
    cap_requested_risk,
    size_position,
)

COINS = list(DEFAULT_MAJORS)
R_USD = 100.0
EQUITY = DEFAULT_EQUITY_USD
MIN_STOP_PCT = 0.008
MIN_NET_RR = 2.0
DAY_MS = 24 * HOUR_MS
BARS_PER_DAY_15M = 96

# Calendar split: first 120 days of the 180d Binance 15m series = IS.
# Exact timestamps are computed from the loaded data, not hard-coded.


def floor_hour_ms(t: int) -> int:
    return int(t) // HOUR_MS * HOUR_MS


def ms_to_utc(ms: int) -> pd.Timestamp:
    return pd.Timestamp(int(ms), unit="ms", tz="UTC")


def ms_to_shanghai(ms: int) -> pd.Timestamp:
    return ms_to_utc(ms).tz_convert("Asia/Shanghai")


def wilder_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(close)
    atr = np.full(n, np.nan, dtype=np.float64)
    if n == 0:
        return atr
    prev_c = np.empty(n, dtype=np.float64)
    prev_c[0] = close[0]
    prev_c[1:] = close[:-1]
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev_c), np.abs(low - prev_c)))
    if n <= period:
        return atr
    atr[period - 1] = np.mean(tr[:period])
    alpha = 1.0 / period
    for i in range(period, n):
        atr[i] = atr[i - 1] + alpha * (tr[i] - atr[i - 1])
    return atr


def sma(arr: np.ndarray, period: int) -> np.ndarray:
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if len(arr) < period or period <= 0:
        return out
    c = np.cumsum(np.insert(arr.astype(np.float64), 0, 0.0))
    out[period - 1 :] = (c[period:] - c[:-period]) / period
    return out


def confirmed_close_pivots(close: np.ndarray, L: int) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    """Return (pivot_highs, pivot_lows) as (center_index, price).

    A pivot at i is only known after bar i+L has closed. Callers must
    only use pivots with center+L <= asof_index.
    """
    highs: List[Tuple[int, float]] = []
    lows: List[Tuple[int, float]] = []
    n = len(close)
    if n < 2 * L + 1 or L < 1:
        return highs, lows
    for i in range(L, n - L):
        c = close[i]
        window = close[i - L : i + L + 1]
        if np.all(c > np.concatenate([window[:L], window[L + 1 :]])):
            highs.append((i, float(c)))
        if np.all(c < np.concatenate([window[:L], window[L + 1 :]])):
            lows.append((i, float(c)))
    return highs, lows


def confirmed_hl_pivots(
    high: np.ndarray, low: np.ndarray, L: int
) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    """Pivots using high/low (not close). Confirmed at i+L."""
    highs: List[Tuple[int, float]] = []
    lows: List[Tuple[int, float]] = []
    n = len(high)
    if n < 2 * L + 1 or L < 1:
        return highs, lows
    for i in range(L, n - L):
        h = high[i]
        l = low[i]
        wh = high[i - L : i + L + 1]
        wl = low[i - L : i + L + 1]
        if np.all(h > np.concatenate([wh[:L], wh[L + 1 :]])):
            highs.append((i, float(h)))
        if np.all(l < np.concatenate([wl[:L], wl[L + 1 :]])):
            lows.append((i, float(l)))
    return highs, lows


def last_confirmed_pivots(pivots: List[Tuple[int, float]], asof_index: int, L: int, n: int = 2) -> List[Tuple[int, float]]:
    vis = [p for p in pivots if p[0] + L <= asof_index]
    return vis[-n:]


def structure_dir_from_pivots(
    highs: List[Tuple[int, float]], lows: List[Tuple[int, float]], asof_index: int, L: int
) -> int:
    hs = last_confirmed_pivots(highs, asof_index, L, 2)
    ls = last_confirmed_pivots(lows, asof_index, L, 2)
    if len(hs) < 2 or len(ls) < 2:
        return 0
    up = hs[-1][1] > hs[-2][1] and ls[-1][1] > ls[-2][1]
    down = hs[-1][1] < hs[-2][1] and ls[-1][1] < ls[-2][1]
    if up:
        return 1
    if down:
        return -1
    return 0


def is_bullish_engulf(o, h, l, c, po, ph, pl, pc) -> bool:
    range_engulf = h >= ph and l <= pl
    return bool(range_engulf and c > o and c > pc)


def is_bearish_engulf(o, h, l, c, po, ph, pl, pc) -> bool:
    range_engulf = h >= ph and l <= pl
    return bool(range_engulf and c < o and c < pc)


def resample_daily_from_hours(df: pd.DataFrame) -> pd.DataFrame:
    """UTC daily bars from 1h (or 15m) OHLC. Incomplete first/last days dropped if < 20 hours covered."""
    if df is None or df.empty:
        return pd.DataFrame()
    x = df.copy()
    x["utc"] = pd.to_datetime(x["time_open_ms"], unit="ms", utc=True)
    x["day"] = x["utc"].dt.floor("D")
    g = x.groupby("day", sort=True)
    out = g.agg(
        time_open_ms=("time_open_ms", "min"),
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        n_bars=("time_open_ms", "count"),
    ).reset_index()
    # A complete UTC day from 1h has 24 bars; from 15m has 96. Drop obviously incomplete edges.
    # Keep days with at least 20 hours equivalent.
    # Infer interval from median bar count of middle days.
    mid = out.iloc[1:-1] if len(out) > 2 else out
    typical = int(mid["n_bars"].median()) if len(mid) else int(out["n_bars"].max())
    min_bars = max(1, int(math.floor(typical * 20 / 24)))
    out = out[out["n_bars"] >= min_bars].copy()
    # day is midnight UTC; close of that day is next midnight - 1ms.
    # pandas datetime64[ns, UTC] -> epoch ns; must use 1e6 to get ms (//1e12 would look like 1970).
    # pandas 3 stores tz-aware datetimes as datetime64[us]; do not assume ns.
    day_utc = pd.to_datetime(out["day"], utc=True)
    open_ms = np.array([int(ts.timestamp() * 1000) for ts in day_utc], dtype=np.int64)
    out["time_open_ms"] = open_ms
    out["time_close_ms"] = out["time_open_ms"] + DAY_MS - 1
    return out.reset_index(drop=True)


def volume_profile_va(highs, lows, vols, n_bins: int = 100, frac: float = 0.70) -> Optional[Dict[str, float]]:
    if len(highs) == 0 or np.nansum(vols) <= 0:
        return None
    lo = float(np.nanmin(lows))
    hi = float(np.nanmax(highs))
    if not np.isfinite(lo) or not np.isfinite(hi) or hi <= lo:
        return None
    edges = np.linspace(lo, hi, n_bins + 1)
    bin_vol = np.zeros(n_bins, dtype=np.float64)
    for h, l, v in zip(highs, lows, vols):
        if not np.isfinite(h) or not np.isfinite(l) or not np.isfinite(v) or v <= 0 or h < l:
            continue
        # overlap of [l,h] with bins, split volume uniformly across covered bins
        i0 = int(np.searchsorted(edges, l, side="right") - 1)
        i1 = int(np.searchsorted(edges, h, side="left") - 1)
        i0 = max(0, min(n_bins - 1, i0))
        i1 = max(0, min(n_bins - 1, i1))
        if i1 < i0:
            i0, i1 = i1, i0
        n = i1 - i0 + 1
        bin_vol[i0 : i1 + 1] += v / n
    total = bin_vol.sum()
    if total <= 0:
        return None
    poc = int(np.argmax(bin_vol))
    included = {poc}
    acc = bin_vol[poc]
    up, down = poc + 1, poc - 1
    while acc < frac * total and (up < n_bins or down >= 0):
        up_v = bin_vol[up] if up < n_bins else -1
        down_v = bin_vol[down] if down >= 0 else -1
        if up_v >= down_v:
            included.add(up)
            acc += max(up_v, 0)
            up += 1
        else:
            included.add(down)
            acc += max(down_v, 0)
            down -= 1
    lo_i, hi_i = min(included), max(included)
    return {
        "poc": float((edges[poc] + edges[poc + 1]) / 2),
        "val": float(edges[lo_i]),
        "vah": float(edges[hi_i + 1]),
        "bin_width": float(edges[1] - edges[0]),
        "total_volume": float(total),
    }


@dataclass
class Frame:
    """Numpy-backed OHLC frame, sorted by time_open_ms."""
    coin: str
    interval: str
    time_open_ms: np.ndarray
    time_close_ms: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    taker_buy_base: Optional[np.ndarray] = None

    def __len__(self) -> int:
        return int(len(self.time_open_ms))

    def asof_index(self, asof_close_ms: int) -> int:
        """Last index whose close is visible at asof_close_ms, or -1."""
        # time_close_ms is typically open+interval-1, may be float-ms like .999
        idx = int(np.searchsorted(self.time_close_ms, int(asof_close_ms), side="right") - 1)
        return idx

    def index_at_open(self, open_ms: int) -> int:
        idx = int(np.searchsorted(self.time_open_ms, int(open_ms), side="left"))
        if idx < len(self) and int(self.time_open_ms[idx]) == int(open_ms):
            return idx
        return -1


def df_to_frame(coin: str, interval: str, df: pd.DataFrame) -> Frame:
    d = df.sort_values("time_open_ms").drop_duplicates("time_open_ms").reset_index(drop=True)
    tb = d["taker_buy_base"].to_numpy(dtype=np.float64) if "taker_buy_base" in d.columns else None
    return Frame(
        coin=coin,
        interval=interval,
        time_open_ms=d["time_open_ms"].to_numpy(dtype=np.int64),
        time_close_ms=d["time_close_ms"].to_numpy(dtype=np.int64),
        open=d["open"].to_numpy(dtype=np.float64),
        high=d["high"].to_numpy(dtype=np.float64),
        low=d["low"].to_numpy(dtype=np.float64),
        close=d["close"].to_numpy(dtype=np.float64),
        volume=d["volume"].to_numpy(dtype=np.float64),
        taker_buy_base=tb,
    )


def slice_frame(fr: Frame, end_close_ms: Optional[int] = None, start_open_ms: Optional[int] = None) -> Frame:
    m = np.ones(len(fr), dtype=bool)
    if start_open_ms is not None:
        m &= fr.time_open_ms >= int(start_open_ms)
    if end_close_ms is not None:
        m &= fr.time_close_ms <= int(end_close_ms)
    tb = fr.taker_buy_base[m] if fr.taker_buy_base is not None else None
    return Frame(
        coin=fr.coin,
        interval=fr.interval,
        time_open_ms=fr.time_open_ms[m],
        time_close_ms=fr.time_close_ms[m],
        open=fr.open[m],
        high=fr.high[m],
        low=fr.low[m],
        close=fr.close[m],
        volume=fr.volume[m],
        taker_buy_base=tb,
    )


def slice_df(df: pd.DataFrame, close_col: str, end_close_ms: Optional[int] = None) -> pd.DataFrame:
    if df is None or df.empty or end_close_ms is None:
        return df
    return df[df[close_col].astype("int64") <= int(end_close_ms)].copy()


@dataclass
class Track:
    """One data track (binance_15m_180d or hl_native_15m) plus shared HTF/funding."""
    name: str
    c15: Dict[str, Frame]
    c1h: Dict[str, Frame]
    c4h: Dict[str, Frame]
    daily: Dict[str, Frame]
    funding: Dict[str, pd.DataFrame]  # columns: time_ms (hour-floored), funding_rate
    oi_15m: Dict[str, pd.DataFrame]  # time_ms, sum_open_interest
    cvd_bar_15m: Dict[str, np.ndarray]  # aligned to c15 index; nan if missing
    oi_arr: Dict[str, np.ndarray]  # aligned to c15; nan if missing
    atr15: Dict[str, np.ndarray]
    first_open_ms: int = 0
    last_open_ms: int = 0
    last_close_ms: int = 0


def _floor_funding(df: pd.DataFrame) -> pd.DataFrame:
    x = df.copy()
    x["time_ms"] = x["time_ms"].astype("int64").map(floor_hour_ms)
    x = x.drop_duplicates("time_ms", keep="last").sort_values("time_ms")
    return x.reset_index(drop=True)


def compute_split(bn15_btc: Frame) -> Dict[str, int]:
    first = int(bn15_btc.time_open_ms[0])
    last = int(bn15_btc.time_open_ms[-1])
    last_close = int(bn15_btc.time_close_ms[-1])
    is_end_open = first + 120 * DAY_MS  # first open of OOS / first instant after 120d
    return {
        "series_first_open_ms": first,
        "series_last_open_ms": last,
        "series_last_close_ms": last_close,
        "is_end_open_ms": is_end_open,
        "is_last_close_ms": is_end_open - 1,
        "oos_first_open_ms": is_end_open,
    }


def load_full_tracks() -> Tuple[Track, Track, Dict[str, int]]:
    """Load both tracks. Caller must slice before IS work."""
    bn15d = load_bn_klines("15m")
    hl15d = load_hl_candles("15m")
    hl1h = load_hl_candles("1h")
    hl4h = load_hl_candles("4h")
    fund_raw = load_hl_funding()

    data = LAB / "data"
    oi: Dict[str, pd.DataFrame] = {}
    for c in COINS:
        p = data / "binance" / "open_interest" / "15m" / f"{c}USDT.parquet"
        if p.exists():
            d = pd.read_parquet(p)
            oi[c] = d.sort_values("time_ms").drop_duplicates("time_ms").reset_index(drop=True)

    fund = {c: _floor_funding(fund_raw[c]) for c in COINS if c in fund_raw}

    def build_track(name: str, src15: Dict[str, pd.DataFrame]) -> Track:
        c15 = {c: df_to_frame(c, "15m", src15[c]) for c in COINS if c in src15}
        c1h = {c: df_to_frame(c, "1h", hl1h[c]) for c in COINS if c in hl1h}
        c4h = {c: df_to_frame(c, "4h", hl4h[c]) for c in COINS if c in hl4h}
        daily = {}
        for c in COINS:
            if c in hl1h:
                ddf = resample_daily_from_hours(hl1h[c])
                if not ddf.empty:
                    daily[c] = df_to_frame(c, "1d", ddf)
        atr15 = {c: wilder_atr(fr.high, fr.low, fr.close, 14) for c, fr in c15.items()}
        cvd = {}
        oi_arr = {}
        for c, fr in c15.items():
            # Preferred CVD per spec: cvd_bar = 2*taker_buy_base - volume, from klines when present.
            if fr.taker_buy_base is not None:
                cvd[c] = 2.0 * fr.taker_buy_base - fr.volume
            else:
                # Join Binance 15m klines CVD by open time (HL native track has no taker_buy).
                cvd[c] = np.full(len(fr), np.nan, dtype=np.float64)
                if c in bn15d:
                    b = bn15d[c]
                    bmap = {int(t): (2.0 * float(tb) - float(v) if pd.notna(tb) else np.nan)
                            for t, tb, v in zip(b["time_open_ms"], b["taker_buy_base"], b["volume"])}
                    cvd[c] = np.array([bmap.get(int(t), np.nan) for t in fr.time_open_ms], dtype=np.float64)
            oi_arr[c] = np.full(len(fr), np.nan, dtype=np.float64)
            if c in oi:
                omap = {int(t): float(v) for t, v in zip(oi[c]["time_ms"], oi[c]["sum_open_interest"])}
                oi_arr[c] = np.array([omap.get(int(t), np.nan) for t in fr.time_open_ms], dtype=np.float64)
        first = min(int(fr.time_open_ms[0]) for fr in c15.values())
        last = max(int(fr.time_open_ms[-1]) for fr in c15.values())
        last_c = max(int(fr.time_close_ms[-1]) for fr in c15.values())
        return Track(
            name=name,
            c15=c15, c1h=c1h, c4h=c4h, daily=daily,
            funding=fund, oi_15m=oi, cvd_bar_15m=cvd, oi_arr=oi_arr, atr15=atr15,
            first_open_ms=first, last_open_ms=last, last_close_ms=last_c,
        )

    bn_track = build_track("binance_15m_180d", bn15d)
    hl_track = build_track("hl_native_15m", hl15d)
    split = compute_split(bn_track.c15["BTC"])
    return bn_track, hl_track, split


def slice_track(track: Track, end_close_ms: Optional[int] = None, start_open_ms: Optional[int] = None) -> Track:
    """Causal slice. For IS, pass end_close_ms=is_last_close_ms so OOS bars are absent."""
    def sl(fr: Frame) -> Frame:
        return slice_frame(fr, end_close_ms=end_close_ms, start_open_ms=None if end_close_ms else start_open_ms)

    # When slicing for IS, keep all bars up to end_close (history from series start).
    c15 = {c: sl(fr) for c, fr in track.c15.items()}
    c1h = {c: sl(fr) for c, fr in track.c1h.items()}
    c4h = {c: sl(fr) for c, fr in track.c4h.items()}
    daily = {c: sl(fr) for c, fr in track.daily.items()}
    fund = {}
    for c, df in track.funding.items():
        x = df
        if end_close_ms is not None:
            x = x[x["time_ms"] <= int(end_close_ms)]
        fund[c] = x
    oi = {}
    for c, df in track.oi_15m.items():
        x = df
        if end_close_ms is not None:
            x = x[x["time_ms"] <= int(end_close_ms)]
        oi[c] = x
    atr15 = {c: wilder_atr(fr.high, fr.low, fr.close, 14) for c, fr in c15.items()}
    cvd = {}
    oi_arr = {}
    for c, fr in c15.items():
        # Recompute alignment on sliced frame
        # Use parent arrays by time join
        parent_cvd_map = {int(t): float(v) for t, v in zip(track.c15[c].time_open_ms, track.cvd_bar_15m[c])} if c in track.c15 else {}
        parent_oi_map = {int(t): float(v) for t, v in zip(track.c15[c].time_open_ms, track.oi_arr[c])} if c in track.c15 else {}
        cvd[c] = np.array([parent_cvd_map.get(int(t), np.nan) for t in fr.time_open_ms], dtype=np.float64)
        oi_arr[c] = np.array([parent_oi_map.get(int(t), np.nan) for t in fr.time_open_ms], dtype=np.float64)
    first = min(int(fr.time_open_ms[0]) for fr in c15.values() if len(fr)) if c15 else 0
    last = max(int(fr.time_open_ms[-1]) for fr in c15.values() if len(fr)) if c15 else 0
    last_c = max(int(fr.time_close_ms[-1]) for fr in c15.values() if len(fr)) if c15 else 0
    return Track(
        name=track.name + ("_sliced" if end_close_ms or start_open_ms else ""),
        c15=c15, c1h=c1h, c4h=c4h, daily=daily,
        funding=fund, oi_15m=oi, cvd_bar_15m=cvd, oi_arr=oi_arr, atr15=atr15,
        first_open_ms=first, last_open_ms=last, last_close_ms=last_c,
    )


@dataclass
class FlowDecision:
    allow: bool
    reason: str
    oi_present: bool
    cvd_present: bool
    funding_present: bool
    degraded: bool
    missing: List[str]


class FlowFilter:
    """Shared tactical flow filter. Never imputes missing OI/CVD/funding as 0."""

    def __init__(self, track: Track, fail_open: bool = False):
        self.track = track
        self.fail_open = fail_open
        # Preindex funding rates per coin as sorted arrays
        self.fund_t: Dict[str, np.ndarray] = {}
        self.fund_r: Dict[str, np.ndarray] = {}
        for c, df in track.funding.items():
            if df is None or df.empty:
                continue
            self.fund_t[c] = df["time_ms"].to_numpy(dtype=np.int64)
            self.fund_r[c] = df["funding_rate"].to_numpy(dtype=np.float64)
        self.stats = {
            "calls": 0,
            "allow": 0,
            "reject": 0,
            "degraded_oi": 0,
            "degraded_cvd": 0,
            "degraded_funding": 0,
            "all_missing_inconclusive": 0,
            "reject_crowding": 0,
            "reject_oi_cvd_combo": 0,
        }

    def funding_asof(self, coin: str, asof_ms: int) -> Optional[Tuple[int, float]]:
        t = self.fund_t.get(coin)
        if t is None or len(t) == 0:
            return None
        i = int(np.searchsorted(t, int(asof_ms), side="right") - 1)
        if i < 0:
            return None
        return int(t[i]), float(self.fund_r[coin][i])

    def funding_percentile(self, coin: str, asof_ms: int, window_days: int = 30) -> Optional[Tuple[float, float, float]]:
        """Return (current_rate, p10, p90) over official prints in (asof-30d, asof]."""
        t = self.fund_t.get(coin)
        if t is None or len(t) == 0:
            return None
        end = int(asof_ms)
        start = end - window_days * DAY_MS
        lo = int(np.searchsorted(t, start, side="right"))
        hi = int(np.searchsorted(t, end, side="right"))
        if hi <= lo:
            return None
        rates = self.fund_r[coin][lo:hi]
        if len(rates) < 24:  # need at least a day's prints to form percentiles
            return None
        cur = float(rates[-1])
        p10 = float(np.percentile(rates, 10))
        p90 = float(np.percentile(rates, 90))
        return cur, p10, p90

    def decide(self, coin: str, side: str, idx15: int, asof_close_ms: int) -> FlowDecision:
        self.stats["calls"] += 1
        fr = self.track.c15[coin]
        oi = self.track.oi_arr[coin]
        cvd = self.track.cvd_bar_15m[coin]
        oi_ok = idx15 >= 1 and np.isfinite(oi[idx15]) and np.isfinite(oi[idx15 - 1])
        cvd_ok = np.isfinite(cvd[idx15])
        fund = self.funding_percentile(coin, asof_close_ms)
        fund_ok = fund is not None
        missing = []
        if not oi_ok:
            missing.append("OI")
            self.stats["degraded_oi"] += 1
        if not cvd_ok:
            missing.append("CVD")
            self.stats["degraded_cvd"] += 1
        if not fund_ok:
            missing.append("funding")
            self.stats["degraded_funding"] += 1
        degraded = len(missing) > 0
        if not oi_ok and not cvd_ok and not fund_ok:
            self.stats["all_missing_inconclusive"] += 1
            allow = bool(self.fail_open)
            reason = "all_flow_data_missing_inconclusive_" + ("fail_open" if allow else "fail_closed")
            if not allow:
                self.stats["reject"] += 1
            else:
                self.stats["allow"] += 1
            return FlowDecision(allow, reason, False, False, False, True, missing)

        # Funding crowding (only if funding present)
        if fund_ok:
            cur, p10, p90 = fund
            if side == "long" and cur > p90:
                self.stats["reject"] += 1
                self.stats["reject_crowding"] += 1
                return FlowDecision(False, "long_crowded_funding_gt_p90", oi_ok, cvd_ok, True, degraded, missing)
            if side == "short" and cur < p10:
                self.stats["reject"] += 1
                self.stats["reject_crowding"] += 1
                return FlowDecision(False, "short_crowded_funding_lt_p10", oi_ok, cvd_ok, True, degraded, missing)

        # OI quadrants + CVD combo. Skip clauses when that data is missing (explicit degrade).
        if oi_ok:
            dP = np.sign(fr.close[idx15] - fr.close[idx15 - 1])
            dOI = np.sign(oi[idx15] - oi[idx15 - 1])
            q1 = dP > 0 and dOI > 0  # new longs
            q3 = dP < 0 and dOI > 0  # new shorts
            if side == "long" and q3 and cvd_ok:
                long_ok = cvd[idx15] >= 0
                if not long_ok:
                    self.stats["reject"] += 1
                    self.stats["reject_oi_cvd_combo"] += 1
                    return FlowDecision(False, "reject_long_Q3_and_cvd_not_ok", True, True, fund_ok, degraded, missing)
            if side == "short" and q1 and cvd_ok:
                short_ok = cvd[idx15] <= 0
                if not short_ok:
                    self.stats["reject"] += 1
                    self.stats["reject_oi_cvd_combo"] += 1
                    return FlowDecision(False, "reject_short_Q1_and_cvd_not_ok", True, True, fund_ok, degraded, missing)
            # If CVD missing, OI-quadrant+CVD clause is skipped (do not invent CVD).

        self.stats["allow"] += 1
        reason = "pass" + (f"_degraded_skip:{','.join(missing)}" if missing else "")
        return FlowDecision(True, reason, oi_ok, cvd_ok, fund_ok, degraded, missing)


def planned_dist(entry: float, stop: float, side: str) -> Tuple[float, float, float]:
    return stressed_distance(entry, stop, side, TAKER_FEE_RATE, STOP_STRESS_SLIPPAGE)


def net_rr(entry: float, stop: float, tp: float, side: str) -> float:
    return radar_net_rr(entry, stop, tp, side, TAKER_FEE_RATE, STOP_STRESS_SLIPPAGE)


def constitution_ok(entry: float, stop: float, tp_for_rr: float, side: str) -> Tuple[bool, str, Dict[str, float]]:
    if entry <= 0 or stop <= 0:
        return False, "invalid_price", {}
    raw_d = abs(entry - stop) / entry
    if raw_d < MIN_STOP_PCT:
        return False, f"raw_d<{MIN_STOP_PCT}", {"raw_d": raw_d}
    if (side == "long" and not (stop < entry < tp_for_rr)) or (side == "short" and not (stop > entry > tp_for_rr)):
        return False, "stop_entry_tp_order", {"raw_d": raw_d}
    dist, ss, fees = planned_dist(entry, stop, side)
    rr = net_rr(entry, stop, tp_for_rr, side)
    if rr < MIN_NET_RR:
        return False, f"net_rr={rr:.2f}<{MIN_NET_RR}", {"raw_d": raw_d, "dist": dist, "net_rr": rr}
    # leverage vs equity
    # q ≈ R / dist, N = q * entry, lev = N / equity
    lev = (R_USD * entry / dist) / EQUITY if dist > 0 else 999
    if lev > 10:
        return False, f"lev={lev:.2f}>10", {"raw_d": raw_d, "dist": dist, "net_rr": rr, "lev": lev}
    return True, "ok", {"raw_d": raw_d, "dist": dist, "net_rr": rr, "lev": lev, "stressed_stop": ss, "fees_pu": fees}


def r_price(entry: float, dist: float, side: str, k: float) -> float:
    return entry + k * dist if side == "long" else entry - k * dist


def market_band(entry: float, stop: float, tp1: float, side: str, width: float = 0.012) -> Tuple[float, float]:
    """Wide enough for next-open market fill, still satisfying stop < min <= max < tp."""
    lo = entry * (1.0 - width)
    hi = entry * (1.0 + width)
    if side == "long":
        lo = max(lo, stop * 1.0000001, 1e-12)
        hi = min(hi, tp1 * 0.9999999)
        if lo > hi:
            mid = (stop + tp1) / 2.0
            lo = min(entry, mid)
            hi = max(entry, mid)
            lo = max(lo, stop * 1.0000001)
            hi = min(hi, tp1 * 0.9999999)
    else:
        lo = max(lo, tp1 * 1.0000001, 1e-12)
        hi = min(hi, stop * 0.9999999)
        if lo > hi:
            mid = (stop + tp1) / 2.0
            lo = min(entry, mid)
            hi = max(entry, mid)
            lo = max(lo, tp1 * 1.0000001)
            hi = min(hi, stop * 0.9999999)
    if lo > hi:
        # fallback: pin to entry if still valid
        lo = hi = entry
    return float(lo), float(hi)


def make_signal(
    signal_id: str,
    symbol: str,
    side: str,
    confirm_time_ms: int,
    entry: float,
    stop: float,
    tp1: float,
    tp2: Optional[float] = None,
    risk_usd: float = 100.0,
    entry_style: str = "eve",
    expires_bars: int = 1,
    tp_mode: str = "multi_tp",
) -> Optional[Signal]:
    try:
        lo, hi = market_band(entry, stop, tp1, side)
        exp = int(confirm_time_ms) + expires_bars * INTERVAL_15M_MS + 1
        # left_trial cap is 40; clip risk
        if entry_style == "left_trial":
            risk_usd = min(float(risk_usd), 40.0)
        return Signal(
            signal_id=signal_id,
            symbol=symbol,
            side=side,  # type: ignore
            confirm_time_ms=int(confirm_time_ms),
            entry_min=lo,
            entry_max=hi,
            stop_price=float(stop),
            tp1_price=float(tp1),
            tp2_price=None if tp2 is None else float(tp2),
            risk_usd=float(risk_usd),
            entry_style=entry_style,
            expires_at_ms=exp,
            tp_mode=tp_mode if tp2 is not None else "single_tp",
        )
    except Exception:
        return None


def ret_24h(fr: Frame, idx: int) -> Optional[float]:
    # 96 bars earlier
    j = idx - BARS_PER_DAY_15M
    if j < 0 or not np.isfinite(fr.close[idx]) or not np.isfinite(fr.close[j]) or fr.close[j] == 0:
        return None
    return float(fr.close[idx] / fr.close[j] - 1.0)


def rs_vs_btc(track: Track, coin: str, idx_coin: int) -> Optional[float]:
    fr = track.c15[coin]
    r = ret_24h(fr, idx_coin)
    if r is None:
        return None
    if coin == "BTC":
        return 0.0
    btc = track.c15["BTC"]
    # align by this bar's close time
    asof = int(fr.time_close_ms[idx_coin])
    ib = btc.asof_index(asof)
    if ib < 0:
        return None
    rb = ret_24h(btc, ib)
    if rb is None:
        return None
    return r - rb


def select_same_bar_best(cands: List[dict], track: Track) -> List[dict]:
    """Among candidates with the same confirm_time and side, keep best 24h RS (long=max, short=min)."""
    from collections import defaultdict
    groups = defaultdict(list)
    passthrough = []
    for c in cands:
        key = (c["confirm_time_ms"], c["side"])
        groups[key].append(c)
    kept = []
    for key, items in groups.items():
        if len(items) == 1:
            kept.extend(items)
            continue
        side = key[1]
        scored = []
        for it in items:
            fr = track.c15[it["symbol"]]
            idx = fr.asof_index(it["confirm_time_ms"])
            rs = rs_vs_btc(track, it["symbol"], idx) if idx >= 0 else None
            scored.append((rs, it))
        valid = [s for s in scored if s[0] is not None]
        if not valid:
            kept.extend(items)
            continue
        if side == "long":
            best = max(valid, key=lambda x: x[0])
        else:
            best = min(valid, key=lambda x: x[0])
        kept.append(best[1])
    return kept


def candles_dict(track: Track) -> Dict[str, pd.DataFrame]:
    out = {}
    for c, fr in track.c15.items():
        out[c] = pd.DataFrame({
            "time_open_ms": fr.time_open_ms,
            "time_close_ms": fr.time_close_ms,
            "open": fr.open,
            "high": fr.high,
            "low": fr.low,
            "close": fr.close,
            "volume": fr.volume,
        })
    return out


def funding_dict(track: Track) -> Dict[str, pd.DataFrame]:
    return {c: df.copy() for c, df in track.funding.items()}


def run_engine(track: Track, signals: Sequence[Signal], fee_mult: float = 1.0, slip_mult: float = 1.0) -> Any:
    cfg = EngineConfig(
        max_same_side_risk_usd=200.0,
        max_portfolio_open_risk_usd=300.0,
        # Engine would reject all 1.5R first targets (net RR≈1.3). We pre-filter
        # with constitution net_RR>=2.0 against the structure/remainder target.
        enforce_radar_min_net_rr=False,
        taker_fee_rate=TAKER_FEE_RATE * fee_mult,
        exec_slippage=EXEC_SLIPPAGE * slip_mult,
    )
    return StrictBacktester(cfg).run(candles_dict(track), list(signals), funding=funding_dict(track))


def trade_metrics(result, label: str) -> Dict[str, Any]:
    closed = list(result.positions_closed)
    rows = []
    for p in closed:
        pnl = float(p.get("realized_pnl_usd") or 0.0)
        # funding already folded into realized_pnl_usd
        r = pnl / R_USD
        rows.append({
            "symbol": p["symbol"],
            "side": p["side"],
            "signal_id": p.get("signal_id"),
            "entry_time_ms": int(p["entry_time_ms"]),
            "closed_at_ms": int(p.get("closed_at_ms") or 0),
            "pnl_usd": pnl,
            "R": r,
            "entry_price": p.get("entry_price"),
            "stop_price": p.get("stop_price"),
            "tp1_price": p.get("tp1_price"),
            "tp2_price": p.get("tp2_price"),
        })
    rows.sort(key=lambda x: x["closed_at_ms"])
    n = len(rows)
    pnls = [x["pnl_usd"] for x in rows]
    rs = [x["R"] for x in rows]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x < 0]
    flats = [x for x in pnls if x == 0]
    gross_win = float(sum(wins))
    gross_loss = float(abs(sum(losses)))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (math.inf if gross_win > 0 else None)
    exp_r = float(np.mean(rs)) if n else None
    # max DD on cumulative R in close order
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    equity_curve = []
    for x in rows:
        cum += x["R"]
        peak = max(peak, cum)
        dd = peak - cum
        max_dd = max(max_dd, dd)
        equity_curve.append(cum)
    by_coin: Dict[str, float] = {}
    for x in rows:
        by_coin[x["symbol"]] = by_coin.get(x["symbol"], 0.0) + x["pnl_usd"]
    traded = sorted(by_coin)
    pos_coins = [c for c, v in by_coin.items() if v > 0]
    pos_frac = (len(pos_coins) / len(traded)) if traded else None
    rej = result.rejected
    rej_reasons: Dict[str, int] = {}
    for r in rej:
        key = r.reason.split(":")[0][:80]
        rej_reasons[key] = rej_reasons.get(key, 0) + 1
    return {
        "label": label,
        "n_closed": n,
        "n_open_end": len(result.open_positions),
        "n_rejected": len(rej),
        "n_signals_filled_events": sum(1 for e in result.events if e.event == "filled"),
        "expectancy_R": exp_r,
        "profit_factor": pf if pf is None or not math.isinf(pf) else "inf",
        "profit_factor_numeric": (None if pf is None else (1e9 if math.isinf(pf) else pf)),
        "max_dd_R": float(max_dd) if n else None,
        "max_dd_usd": float(max_dd * R_USD) if n else None,
        "sum_pnl_usd": float(sum(pnls)) if n else 0.0,
        "sum_R": float(sum(rs)) if n else 0.0,
        "n_wins": len(wins),
        "n_losses": len(losses),
        "n_flats": len(flats),
        "win_rate": (len(wins) / n) if n else None,
        "avg_win_R": (float(np.mean([x / R_USD for x in wins])) if wins else None),
        "avg_loss_R": (float(np.mean([x / R_USD for x in losses])) if losses else None),
        "fees_usd": float(result.fees_usd),
        "funding_usd": float(result.funding_usd),
        "realized_pnl_usd_engine": float(result.realized_pnl_usd),
        "equity_end": float(result.equity_end),
        "coins_traded": traded,
        "n_coins_traded": len(traded),
        "n_coins_positive": len(pos_coins),
        "pos_coin_fraction": pos_frac,
        "pnl_by_coin": {c: round(v, 4) for c, v in sorted(by_coin.items())},
        "reject_reasons_top": dict(sorted(rej_reasons.items(), key=lambda kv: -kv[1])[:15]),
        "engine_notes": list(result.notes),
        "trades": rows,
    }


def promotion_gates(total_n: int, oos: Dict[str, Any]) -> Dict[str, Any]:
    """All must pass. PF and max DD judged primarily on OOS; total_n is IS+OOS closed."""
    oos_n = oos.get("n_closed") or 0
    exp = oos.get("expectancy_R")
    pf = oos.get("profit_factor_numeric")
    dd = oos.get("max_dd_R")
    frac = oos.get("pos_coin_fraction")
    checks = {
        "total_trades_ge_50": {"value": total_n, "threshold": 50, "pass": total_n >= 50},
        "oos_trades_ge_18": {"value": oos_n, "threshold": 18, "pass": oos_n >= 18},
        "oos_expectancy_gt_0.15R": {
            "value": exp,
            "threshold": 0.15,
            "pass": (exp is not None and exp > 0.15),
        },
        "oos_profit_factor_ge_1.35": {
            "value": pf,
            "threshold": 1.35,
            "pass": (pf is not None and pf >= 1.35),
        },
        "oos_max_dd_le_8R": {
            "value": dd,
            "threshold": 8.0,
            "pass": (dd is not None and dd <= 8.0),
        },
        "oos_pos_coin_frac_ge_0.5": {
            "value": frac,
            "threshold": 0.5,
            "pass": (frac is not None and frac >= 0.5),
        },
    }
    # Sample-size insufficiency: if a metric cannot be judged, treat as fail
    for k, v in checks.items():
        if v["value"] is None:
            v["pass"] = False
            v["reason"] = "insufficient_sample_or_undefined"
    all_pass = all(v["pass"] for v in checks.values())
    return {"all_pass": all_pass, "checks": checks}


def load_specs(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def hypers_of(spec: dict) -> Dict[str, Any]:
    return {h["name"]: h["value"] for h in spec["hyperparameters"]}
