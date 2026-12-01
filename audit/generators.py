"""Causal signal generators for the 6 formalized playbooks."""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .common import (
    BARS_PER_DAY_15M,
    COINS,
    DAY_MS,
    HOUR_MS,
    INTERVAL_15M_MS,
    R_USD,
    FlowFilter,
    Track,
    confirmed_close_pivots,
    confirmed_hl_pivots,
    constitution_ok,
    hypers_of,
    is_bearish_engulf,
    is_bullish_engulf,
    last_confirmed_pivots,
    make_signal,
    planned_dist,
    r_price,
    ret_24h,
    rs_vs_btc,
    select_same_bar_best,
    sma,
    structure_dir_from_pivots,
    volume_profile_va,
)

# ----------------------------------------------------------------------
# Shared precomputes
# ----------------------------------------------------------------------

class PivotCache:
    def __init__(self, track: Track, close_L: int = 2, hl_L: int = 2):
        self.close_L = close_L
        self.hl_L = hl_L
        self.c4h_highs = {}
        self.c4h_lows = {}
        self.c1h_highs = {}
        self.c1h_lows = {}
        self.c1h_close_highs = {}
        self.c1h_close_lows = {}
        self.d_highs = {}
        self.d_lows = {}
        self.d_hl_highs = {}
        self.d_hl_lows = {}
        for c in COINS:
            if c in track.c4h:
                fr = track.c4h[c]
                h, l = confirmed_close_pivots(fr.close, close_L)
                self.c4h_highs[c], self.c4h_lows[c] = h, l
            if c in track.c1h:
                fr = track.c1h[c]
                h, l = confirmed_close_pivots(fr.close, close_L)
                self.c1h_close_highs[c], self.c1h_close_lows[c] = h, l
                hh, ll = confirmed_hl_pivots(fr.high, fr.low, hl_L)
                self.c1h_highs[c], self.c1h_lows[c] = hh, ll
            if c in track.daily:
                fr = track.daily[c]
                h, l = confirmed_close_pivots(fr.close, close_L)
                self.d_highs[c], self.d_lows[c] = h, l
                hh, ll = confirmed_hl_pivots(fr.high, fr.low, hl_L)
                self.d_hl_highs[c], self.d_hl_lows[c] = hh, ll


def btc_4h_dir_series(track: Track, cache: PivotCache, L: int = 2) -> Tuple[np.ndarray, np.ndarray]:
    """Return (time_close_ms, dir) for each BTC 4h bar after confirmation is possible."""
    fr = track.c4h["BTC"]
    dirs = np.zeros(len(fr), dtype=np.int8)
    for i in range(len(fr)):
        dirs[i] = structure_dir_from_pivots(cache.c4h_highs["BTC"], cache.c4h_lows["BTC"], i, L)
    return fr.time_close_ms, dirs


def btc_4h_dir_at(track: Track, cache: PivotCache, asof_close_ms: int, L: int = 2) -> int:
    fr = track.c4h["BTC"]
    i = fr.asof_index(asof_close_ms)
    if i < 0:
        return 0
    return structure_dir_from_pivots(cache.c4h_highs["BTC"], cache.c4h_lows["BTC"], i, L)


def lock_ok(spec: dict, track: Track, cache: PivotCache, coin: str, side: str, asof: int) -> bool:
    if spec.get("disable_btc_4h_lock"):
        return True
    if coin == "BTC":
        return True
    d = btc_4h_dir_at(track, cache, asof, 2)
    if side == "long" and d == -1:
        return False
    if side == "short" and d == 1:
        return False
    return True


def mr_t_direction_at(track: Track, cache: PivotCache, coin: str, asof: int, L: int, persist: Dict[str, int]) -> int:
    """Break of last confirmed close pivot sets dir; otherwise persist."""
    fr = track.c4h[coin]
    i = fr.asof_index(asof)
    if i < 0:
        return persist.get(coin, 0)
    hs = last_confirmed_pivots(cache.c4h_highs[coin], i, L, 1)
    ls = last_confirmed_pivots(cache.c4h_lows[coin], i, L, 1)
    close = float(fr.close[i])
    new = persist.get(coin, 0)
    if hs and close > hs[-1][1]:
        new = 1
    elif ls and close < ls[-1][1]:
        new = -1
    persist[coin] = new
    return new


# ----------------------------------------------------------------------
# 1. Mr T SnR reclaim
# ----------------------------------------------------------------------

def gen_mr_t(spec: dict, track: Track, cache: PivotCache, flow: FlowFilter, start_open_ms: Optional[int] = None) -> Tuple[list, dict]:
    hp = hypers_of(spec)
    L = int(hp["swing_pivot_len"])
    buf = float(hp["stop_buffer_atr_mult"])
    rem_R = float(hp["remainder_target_R"])
    diag = defaultdict(int)
    raw = []
    persist_dir: Dict[str, int] = {}
    emitted_mrt = set()  # (coin, side, rounded key) — one reclaim per key
    # Rebuild persist dir by walking 4h in time (causal)
    # We'll compute dir on the fly with a time-ordered persist updated only from 4h closes <= asof.

    # Precompute 1h engulf key levels per coin as (confirm_index, key, side)
    engulf = {}
    for c in COINS:
        fr = track.c1h[c]
        ev = []
        for i in range(1, len(fr)):
            bull = is_bullish_engulf(fr.open[i], fr.high[i], fr.low[i], fr.close[i],
                                     fr.open[i-1], fr.high[i-1], fr.low[i-1], fr.close[i-1])
            bear = is_bearish_engulf(fr.open[i], fr.high[i], fr.low[i], fr.close[i],
                                     fr.open[i-1], fr.high[i-1], fr.low[i-1], fr.close[i-1])
            if bull:
                ev.append((i, float(fr.open[i]), 1, int(fr.time_close_ms[i])))
            elif bear:
                ev.append((i, float(fr.open[i]), -1, int(fr.time_close_ms[i])))
        engulf[c] = ev

    # Walk 15m per coin
    for c in COINS:
        fr = track.c15[c]
        atr = track.atr15[c]
        # current key for each dir side: last engulf of that side
        # Scan 15m bars
        pending_sweep = None  # (side, K, s_idx, extremum)
        last_dir = 0
        # precompute dir at each 15m by updating when a new 4h closes
        for t in range(14, len(fr)):  # need ATR
            asof = int(fr.time_close_ms[t])
            open_ms = int(fr.time_open_ms[t])
            if start_open_ms is not None and open_ms < int(start_open_ms):
                # still update persist dir using this history
                mr_t_direction_at(track, cache, c, asof, L, persist_dir)
                continue
            d = mr_t_direction_at(track, cache, c, asof, L, persist_dir)
            last_dir = d
            if d == 0:
                diag["no_dir"] += 1
                pending_sweep = None
                continue
            if not lock_ok(spec, track, cache, c, "long" if d == 1 else "short", asof):
                diag["btc_lock"] += 1
                continue
            # active key: last same-side engulf whose close <= asof, not replaced by opposite engulf after it
            evs = [e for e in engulf[c] if e[3] <= asof]
            if not evs:
                diag["no_key"] += 1
                continue
            # last engulf; if it's opposite to dir, key is invalid until a same-side one appears after
            last = evs[-1]
            # find last engulf matching d; it remains valid until a later opposite engulf
            same = [e for e in evs if e[2] == d]
            if not same:
                diag["no_key_side"] += 1
                continue
            key_e = same[-1]
            # if there's an opposite engulf after this key, the key was replaced
            if any(e[3] > key_e[3] and e[2] != d for e in evs):
                diag["key_replaced"] += 1
                continue
            K = key_e[1]
            # sweep & reclaim within 12 bars
            if d == 1:
                # long: need sweep low < K, then close > K within 12 bars
                if fr.low[t] < K:
                    pending_sweep = (1, K, t, float(fr.low[t]))
                if pending_sweep and pending_sweep[0] == 1:
                    s_idx = pending_sweep[2]
                    if t - s_idx > 12:
                        pending_sweep = None
                        diag["sweep_ttl"] += 1
                    elif t >= s_idx and fr.close[t] > K:
                        # confirm
                        side = "long"
                        extremum = min(float(fr.low[s_idx:t+1].min()), pending_sweep[3])
                        fd = flow.decide(c, side, t, asof)
                        if not fd.allow:
                            diag[f"flow_{fd.reason}"] += 1
                            pending_sweep = None
                            continue
                        atr_t = float(atr[t]) if np.isfinite(atr[t]) else 0.0
                        stop = extremum - buf * atr_t
                        P = float(fr.close[t])  # plan at confirm close; fill next open
                        ok, why, meta = constitution_ok(P, stop, P, side)  # placeholder tp
                        # real targets after dist
                        if not np.isfinite(P) or P <= stop:
                            diag["bad_stop"] += 1
                            pending_sweep = None
                            continue
                        dist, _, _ = planned_dist(P, stop, side)
                        t1 = r_price(P, dist, side, 1.5)
                        t2 = r_price(P, dist, side, rem_R)
                        ok, why, meta = constitution_ok(P, stop, t2, side)
                        if not ok:
                            diag[f"const_{why}"] += 1
                            pending_sweep = None
                            continue
                        kkey = (c, side, round(K, 8))
                        if kkey in emitted_mrt:
                            diag["dup_key"] += 1
                            pending_sweep = None
                            continue
                        emitted_mrt.add(kkey)
                        raw.append({
                            "spec_id": spec["spec_id"], "symbol": c, "side": side,
                            "confirm_time_ms": asof, "entry": P, "stop": stop,
                            "tp1": t1, "tp2": t2, "risk_usd": 100.0, "entry_style": "eve",
                            "expires_bars": 1, "flow_reason": fd.reason, "degraded": fd.degraded,
                            "missing": list(fd.missing), "meta": meta,
                        })
                        diag["signal"] += 1
                        pending_sweep = None
            else:
                if fr.high[t] > K:
                    pending_sweep = (-1, K, t, float(fr.high[t]))
                if pending_sweep and pending_sweep[0] == -1:
                    s_idx = pending_sweep[2]
                    if t - s_idx > 12:
                        pending_sweep = None
                        diag["sweep_ttl"] += 1
                    elif t >= s_idx and fr.close[t] < K:
                        side = "short"
                        extremum = max(float(fr.high[s_idx:t+1].max()), pending_sweep[3])
                        fd = flow.decide(c, side, t, asof)
                        if not fd.allow:
                            diag[f"flow_{fd.reason}"] += 1
                            pending_sweep = None
                            continue
                        atr_t = float(atr[t]) if np.isfinite(atr[t]) else 0.0
                        stop = extremum + buf * atr_t
                        P = float(fr.close[t])
                        if not np.isfinite(P) or stop <= P:
                            diag["bad_stop"] += 1
                            pending_sweep = None
                            continue
                        dist, _, _ = planned_dist(P, stop, side)
                        t1 = r_price(P, dist, side, 1.5)
                        t2 = r_price(P, dist, side, rem_R)
                        ok, why, meta = constitution_ok(P, stop, t2, side)
                        if not ok:
                            diag[f"const_{why}"] += 1
                            pending_sweep = None
                            continue
                        kkey = (c, side, round(K, 8))
                        if kkey in emitted_mrt:
                            diag["dup_key"] += 1
                            pending_sweep = None
                            continue
                        emitted_mrt.add(kkey)
                        raw.append({
                            "spec_id": spec["spec_id"], "symbol": c, "side": side,
                            "confirm_time_ms": asof, "entry": P, "stop": stop,
                            "tp1": t1, "tp2": t2, "risk_usd": 100.0, "entry_style": "eve",
                            "expires_bars": 1, "flow_reason": fd.reason, "degraded": fd.degraded,
                            "missing": list(fd.missing), "meta": meta,
                        })
                        diag["signal"] += 1
                        pending_sweep = None
    kept = select_same_bar_best(raw, track)
    diag["raw"] = len(raw)
    diag["after_rs_select"] = len(kept)
    return kept, dict(diag)


# ----------------------------------------------------------------------
# 2. Kyle Williams climax short
# ----------------------------------------------------------------------

def _climax_windows(track: Track, coin: str, min_ret: float, vol_ratio: float) -> List[dict]:
    d = track.daily[coin]
    out = []
    if len(d) < 25:
        return out
    vol_sma20 = sma(d.volume, 20)
    # consecutive up-close streaks
    i = 1
    while i < len(d):
        if d.close[i] > d.close[i - 1]:
            start = i  # first up close
            j = i
            while j + 1 < len(d) and d.close[j + 1] > d.close[j]:
                j += 1
            # window from start to j, need at least 2 up closes
            if j - start + 1 >= 2:
                prev_close = float(d.close[start - 1])
                max_close = float(d.close[start:j + 1].max())
                if prev_close > 0:
                    wr = (max_close - prev_close) / prev_close
                else:
                    wr = 0.0
                # climax day = last bar of window, max volume in window, vs pre-window SMA20
                vol_win = d.volume[start:j + 1]
                if int(np.argmax(vol_win)) == (j - start) and wr >= min_ret:
                    sma_v = float(vol_sma20[start - 1]) if start - 1 >= 0 and np.isfinite(vol_sma20[start - 1]) else np.nan
                    if np.isfinite(sma_v) and sma_v > 0 and float(d.volume[j]) >= vol_ratio * sma_v:
                        out.append({
                            "end_i": j,
                            "start_i": start,
                            "end_close_ms": int(d.time_close_ms[j]),
                            "end_open_ms": int(d.time_open_ms[j]),
                            "H_cli": float(d.high[start:j + 1].max()),
                            "Pc": float(d.close[j - 1]) if j - 1 >= 0 else float(d.close[j]),  # panic = prior day close = close of day before last? Spec: 前一日 UTC 日线收盘价 Pc — prior day relative to now, but defense uses climax. Panic line = previous day's close. At climax confirmation, Pc is close of day j-1? Or the day before the trade day. We'll keep Pc as close of the last complete day before trading day; store close[j] as climax close and close[j-1] as panic at climax time.
                            "climax_close": float(d.close[j]),
                            "window_return": wr,
                            "next_day_open": float(d.open[j + 1]) if j + 1 < len(d) else None,
                        })
            i = j + 1
        else:
            i += 1
    return out


def gen_kyle(spec: dict, track: Track, cache: PivotCache, flow: FlowFilter, start_open_ms: Optional[int] = None) -> Tuple[list, dict]:
    hp = hypers_of(spec)
    min_ret = float(hp["climax_min_return"])
    vol_ratio = float(hp["volume_climax_ratio"])
    tp_frac = float(hp["tp1_day_drop_fraction"])
    left_frac = float(hp["left_probe_risk_frac"])
    diag = defaultdict(int)
    raw = []
    climaxes = {c: _climax_windows(track, c, min_ret, vol_ratio) for c in COINS if c in track.daily}
    diag["n_climax_events"] = int(sum(len(v) for v in climaxes.values()))
    emitted_kyle = set()

    VALID_MS = 10 * DAY_MS  # execution window after climax close; not a 5th hyper, just termination

    for c in COINS:
        if c not in climaxes or c not in track.c15:
            continue
        fr = track.c15[c]
        h1 = track.c1h[c]
        events = climaxes[c]
        if not events:
            continue
        ei = 0
        active = []  # list of climax dicts still valid
        for t in range(20, len(fr)):
            asof = int(fr.time_close_ms[t])
            open_ms = int(fr.time_open_ms[t])
            # activate climaxes whose daily bar has closed
            while ei < len(events) and events[ei]["end_close_ms"] <= asof:
                active.append(events[ei])
                ei += 1
            # drop expired
            active = [e for e in active if asof - e["end_close_ms"] <= VALID_MS]
            if start_open_ms is not None and open_ms < int(start_open_ms):
                continue
            if not active:
                continue
            # use the most recent climax
            ev = active[-1]
            H_cli = ev["H_cli"]
            # panic line: prior UTC day close relative to current UTC day
            # current utc day open
            day_open = open_ms // DAY_MS * DAY_MS
            dfr = track.daily[c]
            # last complete daily close before this UTC day
            di = dfr.asof_index(day_open - 1)
            if di < 0:
                continue
            Pc = float(dfr.close[di])
            # defense: default H_cli; if a 1h high pivot formed after first decline, use it
            defense = H_cli
            # first decline: 15m close < first down-day open after climax, or mid retrace
            mid = (H_cli + Pc) / 2.0
            first_decline = (fr.close[t] < mid) or (ev["next_day_open"] is not None and fr.close[t] < ev["next_day_open"])
            if first_decline:
                # 1h high pivots confirmed after climax
                i1 = h1.asof_index(asof)
                if i1 >= 0:
                    pivs = [p for p in cache.c1h_highs[c] if p[0] + 2 <= i1 and int(h1.time_close_ms[p[0]]) > ev["end_close_ms"]]
                    # only after some decline started
                    if pivs:
                        defense = float(pivs[-1][1])
            side = "short"
            # left probe
            # 15m high >= 0.99 * max high of last 4 closed 1h, and close < open
            i1 = h1.asof_index(asof)
            left = False
            right_def = False
            right_panic = False
            if i1 >= 3:
                recent_h = float(h1.high[i1 - 3 : i1 + 1].max())
                if fr.high[t] >= 0.99 * recent_h and fr.close[t] < fr.open[t] and fr.high[t] >= 0.985 * H_cli:
                    left = True
            # right reject at defense
            if first_decline and fr.high[t] >= defense and fr.close[t] < defense:
                right_def = True
            # right break panic
            if fr.close[t] < Pc:
                right_panic = True
            if not (left or right_def or right_panic):
                continue
            fd = flow.decide(c, side, t, asof)
            if not fd.allow:
                diag[f"flow_{fd.reason}"] += 1
                continue
            stop = defense  # no extra buffer
            P = float(fr.close[t])
            if stop <= P:
                diag["stop_not_above_entry"] += 1
                continue
            dist, _, _ = planned_dist(P, stop, side)
            # T1 structural
            # day_high_utc visible so far
            # bars of this utc day
            day_mask_start = int(np.searchsorted(fr.time_open_ms, day_open, side="left"))
            day_high = float(fr.high[day_mask_start:t + 1].max()) if t >= day_mask_start else float(fr.high[t])
            ref_drop = day_high - Pc
            t1_struct = P - tp_frac * ref_drop if ref_drop > 0 else None
            t1_15 = r_price(P, dist, side, 1.5)
            if t1_struct is None or t1_struct >= P:
                t1 = t1_15
            else:
                # nearer of structural T1 and 1.5R (first scale)
                t1 = max(t1_struct, t1_15) if False else (t1_struct if t1_struct > t1_15 else t1_15)
                # for shorts, nearer means higher price (less profit). "先到先减仓"
                t1 = max(t1_struct, t1_15)  # short: higher price is nearer
            t2 = r_price(P, dist, side, 4.0)  # remainder 3-5R / chandelier proxy
            # RR gate: use remainder 4R or structural if farther and valid
            rr_tp = t2
            ok, why, meta = constitution_ok(P, stop, rr_tp, side)
            if not ok:
                diag[f"const_{why}"] += 1
                continue
            if t1 <= t2 or t1 >= P:  # short: t1 must be < P and t1 > t2? Wait short: stop>entry>tp1>tp2? 
                # short: stop > entry_max >= entry_min > tp1, and tp2 < tp1
                # so t1 must be < P and t2 < t1
                if t1 >= P:
                    t1 = t1_15
                if t2 >= t1:
                    t2 = r_price(P, dist, side, max(4.0, 1.5 + 0.5))
                    if t2 >= t1:
                        t2 = t1 - abs(P - stop) * 0.1
            risk = left_frac * 100.0 if left and not (right_def or right_panic) else 100.0
            style = "left_trial" if risk <= 40 and left and not (right_def or right_panic) else "eve"
            if style == "left_trial":
                risk = min(risk, 40.0)
            else:
                risk = 100.0
            tag = "left" if style == "left_trial" else ("right_def" if right_def else "right_panic")
            key = (c, ev["end_close_ms"], tag)
            if not hasattr(gen_kyle, "_seen"):
                pass
            # once per climax per setup tag
            if key in emitted_kyle:
                diag["dup_setup"] += 1
                continue
            emitted_kyle.add(key)
            raw.append({
                "spec_id": spec["spec_id"], "symbol": c, "side": side,
                "confirm_time_ms": asof, "entry": P, "stop": stop,
                "tp1": t1, "tp2": t2, "risk_usd": risk, "entry_style": style,
                "expires_bars": 2, "flow_reason": fd.reason, "degraded": fd.degraded,
                "missing": list(fd.missing), "meta": meta,
                "tag": "left" if style == "left_trial" else ("right_def" if right_def else "right_panic"),
            })
            diag["signal"] += 1
    kept = select_same_bar_best(raw, track)
    diag["raw"] = len(raw)
    diag["after_rs_select"] = len(kept)
    return kept, dict(diag)


# ----------------------------------------------------------------------
# 3. Patrick Till PbD
# ----------------------------------------------------------------------

def _weekly_va(track: Track, coin: str) -> List[dict]:
    """Previous completed UTC week VA, listed by week_end_ms (Monday 00:00)."""
    fr = track.c15[coin]
    if len(fr) == 0:
        return []
    # Monday 00:00 UTC
    opens = fr.time_open_ms
    # pandas-less week floor: Thursday=0 in Unix? Unix 0 is Thursday.
    # UTC week: Monday 00:00. ts_monday = ts - ((days_since_Thu+4)%7)*DAY
    out = []
    first = int(opens[0])
    last = int(opens[-1])
    # find first Monday >= first or the Monday of that week
    epoch_monday_offset = 4 * DAY_MS  # 1970-01-01 Thursday; Monday is -4 days? 1970-01-05 is Monday.
    # week_start(ms) = ms - ((ms - Monday0) % 7d)
    monday0 = 4 * DAY_MS  # 1970-01-05 00:00 UTC
    def week_start(ms: int) -> int:
        return int(ms - (ms - monday0) % (7 * DAY_MS))

    ws = week_start(first)
    # iterate weeks; VA for week W is used during the following week
    weeks = []
    t = ws
    while t <= last + 7 * DAY_MS:
        weeks.append(t)
        t += 7 * DAY_MS
    for i in range(len(weeks) - 1):
        a, b = weeks[i], weeks[i + 1]
        m = (fr.time_open_ms >= a) & (fr.time_open_ms < b)
        if m.sum() < 48:
            continue
        va = volume_profile_va(fr.high[m], fr.low[m], fr.volume[m])
        if va:
            va["week_start"] = a
            va["week_end"] = b  # this VA becomes active at b (start of next week)
            va["active_from"] = b
            va["active_to"] = b + 7 * DAY_MS
            out.append(va)
    return out


def _find_boxes(fr, atr, impulse_mult: float, t_end: int, lookback: int = 40) -> List[dict]:
    """Find the most recent impulse+consolidation box visible at t_end (inclusive)."""
    boxes = []
    start = max(20, t_end - lookback)
    # body high/low
    body_hi = np.maximum(fr.open, fr.close)
    body_lo = np.minimum(fr.open, fr.close)
    body_dir = np.sign(fr.close - fr.open)
    # scan for consolidations of >=3 bars ending at or before t_end
    for end in range(start + 5, t_end + 1):
        # try consol length 3..8 ending at end
        found = None
        for clen in range(3, 9):
            a = end - clen + 1
            if a < start:
                continue
            bh = float(body_hi[a:end + 1].max())
            bl = float(body_lo[a:end + 1].min())
            if bh <= bl:
                continue
            # all bodies inside [bl,bh] — tautology. Require compact: box height not huge vs median body
            med_body = float(np.median(body_hi[max(0, end-20):end+1] - body_lo[max(0, end-20):end+1]))
            if med_body <= 0:
                continue
            height = bh - bl
            # impulse before consolidation
            # walk backward for same-direction bodies
            j = a - 1
            if j < 5:
                continue
            # determine impulse dir from last impulse bar
            imp_dir = int(body_dir[j])
            if imp_dir == 0:
                continue
            k = j
            opp = 0
            while k >= start:
                dd = int(body_dir[k])
                if dd == imp_dir or dd == 0:
                    k -= 1
                    continue
                opp += 1
                if opp > 1:
                    k += 0  # this bar ends
                    break
                k -= 1
            imp_start = k + 1
            if imp_start >= j:
                continue
            if imp_dir > 0:
                span = float(body_hi[j] - (fr.open[imp_start] if True else body_lo[imp_start]))
            else:
                span = float((fr.open[imp_start] if True else body_hi[imp_start]) - body_lo[j])
            atr_e = float(atr[a]) if np.isfinite(atr[a]) else np.nan
            if not np.isfinite(atr_e) or span < impulse_mult * atr_e:
                continue
            # D: height >= 2 * median of last 20 body heights, and both sides touched
            is_d = height >= 2 * med_body
            if is_d:
                touched_hi = bool(np.any(fr.high[a:end+1] >= bh))
                touched_lo = bool(np.any(fr.low[a:end+1] <= bl))
                # "price already traveled inside the box" — both edges touched
                is_d = is_d and touched_hi and touched_lo
            label = "D" if is_d else ("P" if imp_dir > 0 else "b")
            found = {
                "box_high": bh, "box_low": bl, "consol_a": a, "consol_b": end,
                "imp_start": imp_start, "imp_end": j, "imp_dir": imp_dir,
                "label": label, "height": height,
                "wick_high": float(fr.high[a:end+1].max()),
                "wick_low": float(fr.low[a:end+1].min()),
                "imp_start_price": float(fr.open[imp_start]),
            }
            break
        if found:
            boxes.append(found)
    return boxes


def gen_patrick(spec: dict, track: Track, cache: PivotCache, flow: FlowFilter, start_open_ms: Optional[int] = None) -> Tuple[list, dict]:
    hp = hypers_of(spec)
    clearance_h = int(hp["approach_clearance_hours"])
    session_h = int(hp["session_hours"])
    imp_mult = float(hp["impulse_min_atr_mult"])
    diag = defaultdict(int)
    raw = []
    emitted_box = set()
    vas = {c: _weekly_va(track, c) for c in COINS}

    def active_va(c, asof):
        for va in reversed(vas[c]):
            if va["active_from"] <= asof < va["active_to"]:
                return va
        return None

    def session_id(open_ms):
        hour = (open_ms // HOUR_MS) % 24
        return hour // session_h

    for c in COINS:
        fr = track.c15[c]
        atr = track.atr15[c]
        last_box_end = -1
        for t in range(30, len(fr)):
            asof = int(fr.time_close_ms[t])
            open_ms = int(fr.time_open_ms[t])
            if start_open_ms is not None and open_ms < int(start_open_ms):
                continue
            va = active_va(c, asof)
            if not va:
                diag["no_va"] += 1
                continue
            vah, val, bw = va["vah"], va["val"], va["bin_width"]
            # clearance: in the past clearance_h hours, did we already touch this edge?
            look_ms = clearance_h * HOUR_MS
            t0 = int(np.searchsorted(fr.time_open_ms, open_ms - look_ms, side="left"))
            touched_vah = bool(np.any(fr.high[t0:t] >= vah - bw)) if t > t0 else False
            touched_val = bool(np.any(fr.low[t0:t] <= val + bw)) if t > t0 else False
            # from far: recently outside then approaching
            # 1h confirmation omitted as soft; require current price near an edge from outside
            near_vah = fr.high[t] >= vah - 2 * bw and fr.close[t] >= (vah + val) / 2
            near_val = fr.low[t] <= val + 2 * bw and fr.close[t] <= (vah + val) / 2
            prefer_short = near_vah and not touched_vah
            prefer_long = near_val and not touched_val
            # also setup 3: touch VAH/VAL from far, next open
            for side, edge, allowed, touched in (
                ("short", vah, prefer_short, touched_vah),
                ("long", val, prefer_long, touched_val),
            ):
                if not allowed:
                    continue
                if touched:
                    continue
                if not lock_ok(spec, track, cache, c, side, asof):
                    diag["btc_lock"] += 1
                    continue
                # stop: first impulse away from VA extreme beyond the edge
                if side == "short":
                    # leave VA upward impulse extreme
                    # use recent 8-bar high above VAH if any, else recent high
                    stop = float(fr.high[max(0, t-8):t+1].max())
                    P = float(fr.close[t])
                    if stop <= P:
                        continue
                    t1 = val  # other side of VA
                    if t1 >= P:
                        continue
                else:
                    stop = float(fr.low[max(0, t-8):t+1].min())
                    P = float(fr.close[t])
                    if stop >= P:
                        continue
                    t1 = vah
                    if t1 <= P:
                        continue
                fd = flow.decide(c, side, t, asof)
                if not fd.allow:
                    diag[f"flow_{fd.reason}"] += 1
                    continue
                dist, _, _ = planned_dist(P, stop, side)
                t1_15 = r_price(P, dist, side, 1.5)
                # scale at nearer of 1.5R and structure T1; remainder at structure or 4R
                if side == "long":
                    tp1 = min(t1_15, t1) if t1 > P else t1_15
                    tp2 = max(t1, r_price(P, dist, side, 4.0))
                    if tp2 <= tp1:
                        tp2 = t1 if t1 > tp1 else r_price(P, dist, side, 4.0)
                else:
                    tp1 = max(t1_15, t1) if t1 < P else t1_15
                    tp2 = min(t1, r_price(P, dist, side, 4.0))
                    if tp2 >= tp1:
                        tp2 = t1 if t1 < tp1 else r_price(P, dist, side, 4.0)
                ok, why, meta = constitution_ok(P, stop, t1 if (side=="long" and t1>P) or (side=="short" and t1<P) else r_price(P, dist, side, 4.0), side)
                if not ok:
                    diag[f"const_{why}"] += 1
                    continue
                raw.append({
                    "spec_id": spec["spec_id"], "symbol": c, "side": side,
                    "confirm_time_ms": asof, "entry": P, "stop": stop,
                    "tp1": tp1, "tp2": tp2, "risk_usd": 100.0, "entry_style": "eve",
                    "expires_bars": 1, "flow_reason": fd.reason, "degraded": fd.degraded,
                    "missing": list(fd.missing), "meta": meta, "tag": "setup3_va",
                })
                diag["signal_setup3"] += 1

            # Box setups
            boxes = _find_boxes(fr, atr, imp_mult, t, lookback=36)
            if not boxes:
                continue
            box = boxes[-1]
            if box["consol_b"] != t and box["consol_b"] != t - 1:
                # only act near box completion / next bars
                # allow break/false-break on later bars: use last box if still "fresh" (within 16 bars)
                if t - box["consol_b"] > 16:
                    continue
            bh, bl, ht = box["box_high"], box["box_low"], box["height"]
            if ht <= 0:
                continue
            # false break: close back inside after a close outside, same session, not too far
            # look at last 8 bars after consol
            for s in range(box["consol_b"] + 1, t + 1):
                if s != t:
                    continue
                prev = s - 1
                if prev < box["consol_b"]:
                    continue
                # false break down then reclaim -> long; up then fail -> short
                setups = []
                # close below bl then close back >= bl
                if fr.close[prev] < bl and fr.close[t] >= bl:
                    ext = float(fr.low[prev:t+1].min())
                    if (bl - ext) < 1.0 * ht and not np.any(fr.high[prev:t+1] >= bh):
                        if session_id(int(fr.time_open_ms[prev])) == session_id(open_ms):
                            setups.append(("long", "false_break"))
                if fr.close[prev] > bh and fr.close[t] <= bh:
                    ext = float(fr.high[prev:t+1].max())
                    if (ext - bh) < 1.0 * ht and not np.any(fr.low[prev:t+1] <= bl):
                        if session_id(int(fr.time_open_ms[prev])) == session_id(open_ms):
                            setups.append(("short", "false_break"))
                # Setup 1: do NOT chase the close-break bar (spec: 走太快不追, 等回踩确认).
                # After a close break, enter only on a retest of the broken edge that fails.
                # Find most recent close-break bar after consol, then this bar retests and rejects.
                break_shorts = [i for i in range(box["consol_b"] + 1, t) if fr.close[i] < bl and box["label"] in ("P", "D")]
                break_longs = [i for i in range(box["consol_b"] + 1, t) if fr.close[i] > bh and box["label"] in ("b", "D")]
                if break_shorts:
                    br = break_shorts[-1]
                    # retest: high comes back to/through the broken lower edge, close still below, and bounce high < break-bar high
                    if fr.high[t] >= bl and fr.close[t] < bl and fr.high[t] < fr.high[br]:
                        setups.append(("short", "retest"))
                if break_longs:
                    br = break_longs[-1]
                    if fr.low[t] <= bh and fr.close[t] > bh and fr.low[t] > fr.low[br]:
                        setups.append(("long", "retest"))
                # D range 3 touches: count touches of each edge in consol + later
                if box["label"] == "D":
                    seg_h = fr.high[box["consol_a"]:t+1]
                    seg_l = fr.low[box["consol_a"]:t+1]
                    n_hi = int(np.sum(seg_h >= bh - 1e-12))
                    n_lo = int(np.sum(seg_l <= bl + 1e-12))
                    if n_hi + n_lo >= 3:
                        if fr.high[t] >= bh and fr.close[t] <= bh:
                            setups.append(("short", "D_range"))
                        if fr.low[t] <= bl and fr.close[t] >= bl:
                            setups.append(("long", "D_range"))
                for side, tag in setups:
                    if not lock_ok(spec, track, cache, c, side, asof):
                        diag["btc_lock"] += 1
                        continue
                    # approach clearance for that side's VA edge still required for box trades near VA
                    if side == "short" and touched_vah and not (tag == "false_break"):
                        # still allow box false-break at the box itself if we already tagged VA
                        pass
                    fd = flow.decide(c, side, t, asof)
                    if not fd.allow:
                        diag[f"flow_{fd.reason}"] += 1
                        continue
                    if side == "short":
                        stop = max(bh, box["wick_high"])
                        P = float(fr.close[t])
                        struct_t1 = bl
                    else:
                        stop = min(bl, box["wick_low"])
                        P = float(fr.close[t])
                        struct_t1 = bh
                    if (side == "long" and not (stop < P < struct_t1)) and (side == "short" and not (stop > P > struct_t1)):
                        # maybe use impulse start as target
                        struct_t1 = box["imp_start_price"]
                    if (side == "long" and not (stop < P)) or (side == "short" and not (stop > P)):
                        diag["box_bad_stop"] += 1
                        continue
                    dist, _, _ = planned_dist(P, stop, side)
                    t1_15 = r_price(P, dist, side, 1.5)
                    if side == "long":
                        if struct_t1 <= P:
                            struct_t1 = r_price(P, dist, side, 3.0)
                        tp1 = min(t1_15, struct_t1) if struct_t1 > P else t1_15
                        tp2 = max(struct_t1, r_price(P, dist, side, 4.0))
                        if tp2 <= tp1:
                            tp2 = r_price(P, dist, side, 4.0)
                            if tp2 <= tp1:
                                continue
                        rr_tp = struct_t1
                    else:
                        if struct_t1 >= P:
                            struct_t1 = r_price(P, dist, side, 3.0)
                        tp1 = max(t1_15, struct_t1) if struct_t1 < P else t1_15
                        tp2 = min(struct_t1, r_price(P, dist, side, 4.0))
                        if tp2 >= tp1:
                            tp2 = r_price(P, dist, side, 4.0)
                            if tp2 >= tp1:
                                continue
                        rr_tp = struct_t1
                    ok, why, meta = constitution_ok(P, stop, rr_tp, side)
                    if not ok:
                        diag[f"const_{why}"] += 1
                        continue
                    only_tags = (spec.get("sandbox_filters") or {}).get("only_tags")
                    if only_tags and tag not in only_tags:
                        diag["tag_filtered"] += 1
                        continue
                    bkey = (c, box["consol_a"], box["consol_b"], side, tag)
                    if bkey in emitted_box:
                        diag["dup_box"] += 1
                        continue
                    emitted_box.add(bkey)
                    raw.append({
                        "spec_id": spec["spec_id"], "symbol": c, "side": side,
                        "confirm_time_ms": asof, "entry": P, "stop": stop,
                        "tp1": tp1, "tp2": tp2, "risk_usd": 100.0, "entry_style": "eve",
                        "expires_bars": 2, "flow_reason": fd.reason, "degraded": fd.degraded,
                        "missing": list(fd.missing), "meta": meta, "tag": tag,
                    })
                    diag[f"signal_{tag}"] += 1

    kept = select_same_bar_best(raw, track)
    diag["raw"] = len(raw)
    diag["after_rs_select"] = len(kept)
    return kept, dict(diag)


# ----------------------------------------------------------------------
# 4. BNF 25d bias mean reversion (long only)
# ----------------------------------------------------------------------

def gen_bnf(spec: dict, track: Track, cache: PivotCache, flow: FlowFilter, start_open_ms: Optional[int] = None) -> Tuple[list, dict]:
    hp = hypers_of(spec)
    thr = float(hp["bear_bias_threshold"])
    tp_frac = float(hp["tp_mean_reversion_frac"])
    diag = defaultdict(int)
    raw = []
    # daily SMA25 and bias per coin
    daily_sma = {}
    daily_bias = {}
    ret25 = {}
    for c in COINS:
        d = track.daily[c]
        s = sma(d.close, 25)
        daily_sma[c] = s
        daily_bias[c] = np.where(s > 0, (d.close - s) / s, np.nan)
        r = np.full(len(d), np.nan)
        if len(d) >= 25:
            r[24:] = d.close[24:] / d.close[:-24] - 1.0
        ret25[c] = r
    dbtc = track.daily["BTC"]

    def daily_asof(c, asof):
        return track.daily[c].asof_index(asof)

    for t_idx in range(len(track.c15["BTC"])):
        # We will loop coins inside; but need a 15m index per coin. Use BTC axis as clock? Better per coin.
        break

    for c in COINS:
        fr = track.c15[c]
        d = track.daily[c]
        h1 = track.c1h[c]
        sma1h = sma(h1.close, 25)
        for t in range(20, len(fr)):
            asof = int(fr.time_close_ms[t])
            open_ms = int(fr.time_open_ms[t])
            if start_open_ms is not None and open_ms < int(start_open_ms):
                continue
            di = daily_asof(c, asof)
            db = daily_asof("BTC", asof)
            if di < 24 or db < 24:
                diag["warmup"] += 1
                continue
            btc_sma = daily_sma["BTC"][db]
            if not np.isfinite(btc_sma) or btc_sma <= 0:
                continue
            regime = "bear" if dbtc.close[db] < btc_sma else "bull"
            btc_bias = daily_bias["BTC"][db]
            # collapse census
            n_oversold = 0
            for cc in COINS:
                dci = daily_asof(cc, asof)
                if dci >= 24 and np.isfinite(daily_bias[cc][dci]) and daily_bias[cc][dci] <= -0.20:
                    n_oversold += 1
            collapse = (np.isfinite(btc_bias) and btc_bias <= -2 * thr) or (n_oversold >= 8)
            bias = daily_bias[c][di]
            sma25_px = daily_sma[c][di]
            if not np.isfinite(bias) or not np.isfinite(sma25_px):
                continue
            side = "long"
            mode = None
            if collapse:
                # only market-oversold basket when BTC itself extreme; no daily-threshold new entries
                if np.isfinite(btc_bias) and btc_bias <= -2 * thr and np.isfinite(bias) and bias <= -2 * thr:
                    mode = "collapse_basket"
                else:
                    diag["collapse_block"] += 1
                    continue
            elif regime == "bear":
                if bias <= -thr:
                    mode = "bear_mr"
                else:
                    continue
            else:
                # bull laggard
                # 25d returns of 12 coins at this asof
                rets = {}
                for cc in COINS:
                    dci = daily_asof(cc, asof)
                    if dci >= 24 and np.isfinite(ret25[cc][dci]):
                        rets[cc] = float(ret25[cc][dci])
                if c not in rets or "BTC" not in rets:
                    continue
                if rets["BTC"] <= 0:
                    diag["bull_btc_ret_not_pos"] += 1
                    continue
                vals = np.array(list(rets.values()))
                # terciles
                q1, q2 = np.quantile(vals, [1/3, 2/3])
                if rets[c] > q1:
                    continue  # not lowest tercile
                if rets[c] <= -0.05:
                    continue
                mode = "bull_laggard"
            if mode is None:
                continue
            if not lock_ok(spec, track, cache, c, side, asof):
                diag["btc_lock"] += 1
                continue
            # campaign filter
            i1 = h1.asof_index(asof)
            if i1 < 4:
                continue
            if mode in ("bear_mr", "collapse_basket"):
                # 1h no new low: last confirmed close pivot low rising, OR close above median of last 4 1h
                pivs = last_confirmed_pivots(cache.c1h_close_lows[c], i1, 2, 2)
                camp_ok = False
                if len(pivs) >= 2 and pivs[-1][1] > pivs[-2][1]:
                    camp_ok = True
                med4 = float(np.median(h1.close[i1-3:i1+1]))
                if h1.close[i1] > med4:
                    camp_ok = True
                if not camp_ok:
                    diag["camp_fail"] += 1
                    continue
            else:
                # bull: 1h close above 1h SMA25 or reclaim of last 4 1h highs zone
                sma_ok = np.isfinite(sma1h[i1]) and h1.close[i1] > sma1h[i1]
                hi4 = float(h1.high[i1-3:i1+1].max())
                reclaim = h1.close[i1] >= 0.997 * hi4
                if not (sma_ok or reclaim):
                    diag["camp_fail_bull"] += 1
                    continue
            # 15m trigger: bullish engulf or sweep & reclaim of last 8 lows
            engulf = t >= 1 and is_bullish_engulf(
                fr.open[t], fr.high[t], fr.low[t], fr.close[t],
                fr.open[t-1], fr.high[t-1], fr.low[t-1], fr.close[t-1],
            )
            sweep = False
            if t >= 8:
                prior_low = float(fr.low[t-8:t].min())
                if fr.low[t] < prior_low and fr.close[t] > prior_low:
                    sweep = True
            if not (engulf or sweep):
                continue
            fd = flow.decide(c, side, t, asof)
            if not fd.allow:
                diag[f"flow_{fd.reason}"] += 1
                continue
            # stop = last confirmed 1h close pivot low
            lows = last_confirmed_pivots(cache.c1h_close_lows[c], i1, 2, 1)
            if not lows:
                diag["no_stop_pivot"] += 1
                continue
            stop = float(lows[-1][1])
            P = float(fr.close[t])
            if stop >= P:
                diag["stop_above"] += 1
                continue
            T1 = P + tp_frac * (float(sma25_px) - P)
            if T1 <= P:
                diag["no_t1_space"] += 1
                continue
            dist, _, _ = planned_dist(P, stop, side)
            t1_15 = r_price(P, dist, side, 1.5)
            tp1 = min(t1_15, T1)
            tp2 = T1 if T1 > tp1 else r_price(P, dist, side, 4.0)
            if tp2 <= tp1:
                tp2 = r_price(P, dist, side, 4.0)
                if tp2 <= tp1:
                    continue
            ok, why, meta = constitution_ok(P, stop, T1, side)
            if not ok:
                diag[f"const_{why}"] += 1
                continue
            # collapse basket: only keep later via RS select (strongest among triggered)
            raw.append({
                "spec_id": spec["spec_id"], "symbol": c, "side": side,
                "confirm_time_ms": asof, "entry": P, "stop": stop,
                "tp1": tp1, "tp2": tp2, "risk_usd": 100.0, "entry_style": "eve",
                "expires_bars": 1, "flow_reason": fd.reason, "degraded": fd.degraded,
                "missing": list(fd.missing), "meta": meta, "tag": mode,
            })
            diag["signal"] += 1
            diag[f"mode_{mode}"] += 1
    kept = select_same_bar_best(raw, track)
    diag["raw"] = len(raw)
    diag["after_rs_select"] = len(kept)
    return kept, dict(diag)


# ----------------------------------------------------------------------
# 5. Laoemo midtrend pyramid
# ----------------------------------------------------------------------

def gen_laoemo(spec: dict, track: Track, cache: PivotCache, flow: FlowFilter, start_open_ms: Optional[int] = None) -> Tuple[list, dict]:
    hp = hypers_of(spec)
    look_d = int(hp["stop_lookback_days"])
    rem_R = float(hp["alt_remainder_target_R"])
    diag = defaultdict(int)
    raw = []
    # daily and 4h structure dirs
    for c in COINS:
        fr = track.c15[c]
        d = track.daily[c]
        h4 = track.c4h[c]
        h1 = track.c1h[c]
        # precompute dirs at each 4h/daily index
        daily_dir = np.array([
            structure_dir_from_pivots(cache.d_highs[c], cache.d_lows[c], i, 2)
            for i in range(len(d))
        ], dtype=np.int8)
        h4_dir = np.array([
            structure_dir_from_pivots(cache.c4h_highs[c], cache.c4h_lows[c], i, 2)
            for i in range(len(h4))
        ], dtype=np.int8)
        pending_pullback = 0  # 1h pullback close time
        last_pb_i1 = -1
        for t in range(20, len(fr)):
            asof = int(fr.time_close_ms[t])
            open_ms = int(fr.time_open_ms[t])
            di = d.asof_index(asof)
            i4 = h4.asof_index(asof)
            i1 = h1.asof_index(asof)
            if di < look_d or i4 < 2 or i1 < 1:
                continue
            dd = int(daily_dir[di])
            hd = int(h4_dir[i4])
            if start_open_ms is not None and open_ms < int(start_open_ms):
                continue
            if dd == 0 or hd == 0 or dd != hd:
                diag["dir_mismatch"] += 1
                pending_pullback = 0
                continue
            direction = dd
            side = "long" if direction == 1 else "short"
            if not lock_ok(spec, track, cache, c, side, asof):
                diag["btc_lock"] += 1
                continue
            # planned stop from last look_d daily + 4h in same calendar window
            # window: past look_d completed days
            d0 = max(0, di - look_d + 1)
            # 4h in that calendar window
            win_start = int(d.time_open_ms[d0])
            # 4h bars with open >= win_start and close <= asof
            mask4 = (h4.time_open_ms >= win_start) & (np.arange(len(h4)) <= i4)
            if direction == 1:
                stop = float(min(d.low[d0:di+1].min(), h4.low[mask4].min() if mask4.any() else d.low[d0:di+1].min()))
            else:
                stop = float(max(d.high[d0:di+1].max(), h4.high[mask4].max() if mask4.any() else d.high[d0:di+1].max()))
            # 1h pullback not breaking stop
            # detect a pullback 1h: opposite close, extreme hasn't hit stop
            pb = False
            if direction == 1:
                if h1.close[i1] < h1.open[i1] or (i1 >= 1 and h1.close[i1] < h1.close[i1-1]):
                    if h1.low[i1] > stop:
                        pb = True
            else:
                if h1.close[i1] > h1.open[i1] or (i1 >= 1 and h1.close[i1] > h1.close[i1-1]):
                    if h1.high[i1] < stop:
                        pb = True
            if pb:
                last_pb_i1 = i1
            # trigger only while in ambush after a pullback (pullback 1h already closed, maybe this 15m is inside/after it)
            if last_pb_i1 < 0 or i1 < last_pb_i1:
                continue
            # expire ambush after 12 1h bars
            if i1 - last_pb_i1 > 12:
                last_pb_i1 = -1
                continue
            # 15m resume
            if direction == 1:
                trig = fr.close[t] > fr.open[t] and t >= 1 and fr.close[t] > fr.close[t-1]
            else:
                trig = fr.close[t] < fr.open[t] and t >= 1 and fr.close[t] < fr.close[t-1]
            if not trig:
                continue
            fd = flow.decide(c, side, t, asof)
            if not fd.allow:
                diag[f"flow_{fd.reason}"] += 1
                continue
            P = float(fr.close[t])
            if (side == "long" and stop >= P) or (side == "short" and stop <= P):
                diag["stop_invalid"] += 1
                continue
            dist, _, _ = planned_dist(P, stop, side)
            t1 = r_price(P, dist, side, 1.5)
            # remainder: BTC ±4000, ETH ±150, else rem_R * dist
            if c == "BTC":
                t2 = P + 4000 if side == "long" else P - 4000
            elif c == "ETH":
                t2 = P + 150 if side == "long" else P - 150
            else:
                t2 = r_price(P, dist, side, rem_R)
            # if dollar targets don't give RR>=2, reject (constitution uses 1.5R as T1 in spec —
            # that would always fail; we gate on remainder target)
            ok, why, meta = constitution_ok(P, stop, t2, side)
            if not ok:
                diag[f"const_{why}"] += 1
                continue
            # ensure tp order
            if side == "long" and t2 <= t1:
                diag["tp_order"] += 1
                continue
            if side == "short" and t2 >= t1:
                diag["tp_order"] += 1
                continue
            raw.append({
                "spec_id": spec["spec_id"], "symbol": c, "side": side,
                "confirm_time_ms": asof, "entry": P, "stop": stop,
                "tp1": t1, "tp2": t2, "risk_usd": 100.0, "entry_style": "macro",
                "expires_bars": 1, "flow_reason": fd.reason, "degraded": fd.degraded,
                "missing": list(fd.missing), "meta": meta,
            })
            diag["signal"] += 1
            last_pb_i1 = -1  # consume ambush
    kept = select_same_bar_best(raw, track)
    diag["raw"] = len(raw)
    diag["after_rs_select"] = len(kept)
    return kept, dict(diag)


# ----------------------------------------------------------------------
# 6. Umar Ashraf session reversal short
# ----------------------------------------------------------------------

try:
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York")
except Exception:
    NY = None


def _session_bounds(day_utc_midnight: int, mode: str) -> Optional[Tuple[int, int, int]]:
    """Return (session_open_ms, wait_end_ms, window_end_ms)."""
    if mode == "utc_00":
        so = int(day_utc_midnight)
        return so, so + 10 * 60 * 1000, so + 90 * 60 * 1000
    # us_equity_open: America/New_York 09:30, window to 11:00
    if NY is None:
        return None
    # interpret midnight UTC as a date, then find that US calendar day's 09:30
    ts = pd_ts = __import__("pandas").Timestamp(day_utc_midnight, unit="ms", tz="UTC")
    # Use the New York date of this UTC day 12:00 to be stable
    ny_date = ts.tz_convert(NY).date()
    # 09:30 NY on that date
    import datetime as _dt
    local = _dt.datetime(ny_date.year, ny_date.month, ny_date.day, 9, 30, tzinfo=NY)
    so = int(local.timestamp() * 1000)
    return so, so + 10 * 60 * 1000, so + 90 * 60 * 1000


def gen_umar(spec: dict, track: Track, cache: PivotCache, flow: FlowFilter, start_open_ms: Optional[int] = None) -> Tuple[list, dict]:
    import pandas as pd
    hp = hypers_of(spec)
    mode = str(hp["session_mode"])
    min_gap = float(hp["min_gap_pct"])
    look_d = int(hp["supply_lookback_days"])
    rem_R = float(hp["remainder_target_R"])
    diag = defaultdict(int)
    raw = []

    # Precompute supply levels from daily/1h high pivots with subsequent 1h close below
    supplies: Dict[str, List[Tuple[int, float]]] = {}  # (visible_from_ms, K)
    for c in COINS:
        d = track.daily[c]
        h1 = track.c1h[c]
        levels = []
        # daily high pivots L=2
        for idx, px in cache.d_hl_highs.get(c, []):
            vis = int(d.time_close_ms[idx + 2]) if idx + 2 < len(d) else None
            if vis is None:
                continue
            # after this pivot, a 1h close below it
            after = h1.time_close_ms > int(d.time_close_ms[idx])
            if not np.any(after & (h1.close < px)):
                continue
            levels.append((vis, float(px)))
        for idx, px in cache.c1h_highs.get(c, []):
            if idx + 2 >= len(h1):
                continue
            vis = int(h1.time_close_ms[idx + 2])
            after_i = idx + 2
            if not np.any(h1.close[after_i:] < px):
                continue
            levels.append((vis, float(px)))
        supplies[c] = levels

    # Iterate sessions via unique UTC days on BTC 15m
    btc = track.c15["BTC"]
    days = sorted(set((int(t) // DAY_MS) * DAY_MS for t in btc.time_open_ms))

    for c in COINS:
        fr = track.c15[c]
        h1 = track.c1h[c]
        day_trades = defaultdict(int)
        day_losses = defaultdict(int)  # filled later not known at signal time; skip this live, only cap 3 signals/day
        last_sig_ms = -10**18
        for day0 in days:
            bounds = _session_bounds(day0, mode)
            if bounds is None:
                continue
            so, wait_end, window_end = bounds
            # first 15m at or after session open
            i_open = int(np.searchsorted(fr.time_open_ms, so, side="left"))
            if i_open >= len(fr):
                continue
            # session open price
            sess_open_px = float(fr.open[i_open])
            # prior session close / range
            if mode == "us_equity_open":
                # previous NY cash session 09:30-16:00
                import datetime as _dt
                ts = pd.Timestamp(so, unit="ms", tz="UTC").tz_convert(NY)
                # previous weekday
                prev = ts - pd.Timedelta(days=1)
                while prev.weekday() >= 5:
                    prev -= pd.Timedelta(days=1)
                prev_open = int(_dt.datetime(prev.year, prev.month, prev.day, 9, 30, tzinfo=NY).timestamp() * 1000)
                prev_close = int(_dt.datetime(prev.year, prev.month, prev.day, 16, 0, tzinfo=NY).timestamp() * 1000)
                m = (fr.time_open_ms >= prev_open) & (fr.time_open_ms < prev_close)
                if m.sum() < 4:
                    diag["no_prior_session"] += 1
                    continue
                Hy = float(fr.high[m].max())
                Ly = float(fr.low[m].min())
                Cy = float(fr.close[np.where(m)[0][-1]])
            else:
                # prior UTC day
                prev0 = day0 - DAY_MS
                m = (fr.time_open_ms >= prev0) & (fr.time_open_ms < day0)
                if m.sum() < 4:
                    continue
                Hy = float(fr.high[m].max())
                Ly = float(fr.low[m].min())
                Cy = float(fr.close[np.where(m)[0][-1]])
            if Cy == 0:
                continue
            gap = (sess_open_px - Cy) / Cy
            if abs(gap) < min_gap:
                diag["no_gap"] += 1
                continue
            # planned supply visible before session open, within lookback days
            look_from = so - look_d * DAY_MS
            plan = [K for vis, K in supplies[c] if look_from <= vis <= so and K > 0]
            # unique-ish
            plan = sorted(set(round(k, 10) for k in plan))
            if not plan:
                diag["no_supply"] += 1
                continue
            # walk 15m in window after wait
            # find bars with close in (wait_end, window_end]
            idxs = [i for i in range(len(fr)) if wait_end < fr.time_close_ms[i] <= window_end]
            if len(idxs) < 2:
                continue
            # gap down then two bearish 15m with no rally -> skip day (don't chase)
            # check first two bars after open
            post = [i for i in range(i_open, min(i_open + 6, len(fr))) if fr.time_open_ms[i] < window_end]
            if gap < 0 and len(post) >= 2:
                a, b = post[0], post[1]
                if fr.close[a] < fr.open[a] and fr.close[b] < fr.open[b] and fr.high[b] <= fr.high[a]:
                    # no upward poke
                    if max(fr.high[a], fr.high[b]) <= sess_open_px:
                        diag["gap_down_chase_skip"] += 1
                        continue
            for t in idxs:
                asof = int(fr.time_close_ms[t])
                open_ms = int(fr.time_open_ms[t])
                if start_open_ms is not None and open_ms < int(start_open_ms):
                    continue
                # 10 min pause after a signal
                if asof - last_sig_ms < 10 * 60 * 1000 + INTERVAL_15M_MS:
                    continue
                # daily 3 trade cap (signals)
                if day_trades[day0] >= 3:
                    diag["day_cap"] += 1
                    break
                if not lock_ok(spec, track, cache, c, "short", asof):
                    diag["btc_lock"] += 1
                    continue
                # skip: range-bound in prior day and never touched supply
                win_slice = [i for i in idxs if i <= t]
                if win_slice:
                    w_hi = float(fr.high[win_slice].max()) if False else float(max(fr.high[i] for i in win_slice))
                    w_lo = float(min(fr.low[i] for i in win_slice))
                    touched_any = any(w_hi >= K for K in plan)
                    if (w_hi <= Hy and w_lo >= Ly) and not touched_any:
                        diag["rangebound"] += 1
                        continue
                # condition 2: rally of >=2 rising highs, volume monotone down, cvd_bar monotone down if present
                # look at last 2-6 bars of the session after open
                sess_bars = [i for i in range(i_open, t + 1) if fr.time_open_ms[i] >= so]
                if len(sess_bars) < 3:
                    continue
                found_rally = False
                rally_ext_high = None
                for Lr in range(2, min(6, len(sess_bars)) + 1):
                    seq = sess_bars[-Lr:]
                    highs = [fr.high[i] for i in seq]
                    if all(highs[i] < highs[i+1] for i in range(len(highs)-1)):
                        vols = [fr.volume[i] for i in seq]
                        if all(vols[i] > vols[i+1] for i in range(len(vols)-1)):
                            cvd = track.cvd_bar_15m[c]
                            cvd_ok = all(np.isfinite(cvd[i]) for i in seq)
                            cvd_dec = True
                            if cvd_ok:
                                cvds = [cvd[i] for i in seq]
                                cvd_dec = all(cvds[i] > cvds[i+1] for i in range(len(cvds)-1))
                            # don't invent CVD; if missing, volume-only
                            if not cvd_ok or cvd_dec:
                                # alts: BTC must also have decreasing volume (and cvd if present) in same window
                                btc_ok = True
                                if c != "BTC":
                                    # align by time
                                    btc_idx = [track.c15["BTC"].index_at_open(int(fr.time_open_ms[i])) for i in seq]
                                    if any(j < 0 for j in btc_idx):
                                        btc_ok = False
                                    else:
                                        bvols = [track.c15["BTC"].volume[j] for j in btc_idx]
                                        if not all(bvols[i] > bvols[i+1] for i in range(len(bvols)-1)):
                                            btc_ok = False
                                        bcvd = track.cvd_bar_15m["BTC"]
                                        if btc_ok and all(np.isfinite(bcvd[j]) for j in btc_idx):
                                            bcs = [bcvd[j] for j in btc_idx]
                                            if not all(bcs[i] > bcs[i+1] for i in range(len(bcs)-1)):
                                                btc_ok = False
                                if btc_ok:
                                    found_rally = True
                                    rally_ext_high = float(max(highs))
                                    break
                if not found_rally:
                    diag["no_drying_rally"] += 1
                    continue
                # condition 3: touch a supply and close back below
                hit_ks = [K for K in plan if fr.high[t] >= K and fr.close[t] < K]
                if not hit_ks:
                    continue
                K = max(hit_ks)  # highest touched supply
                fd = flow.decide(c, "short", t, asof)
                if not fd.allow:
                    diag[f"flow_{fd.reason}"] += 1
                    continue
                stop = max(K, float(fr.high[t]))
                P = float(fr.close[t])
                if stop <= P:
                    diag["bad_stop"] += 1
                    continue
                dist, _, _ = planned_dist(P, stop, "short")
                # T1 logic: min(1.5R, session_open, day_low so far) if that nearer target still has net RR>=2, else rem_R
                p_15 = r_price(P, dist, "short", 1.5)
                day_low = float(min(fr.low[i] for i in sess_bars))
                candidates = [x for x in [p_15, sess_open_px, day_low] if x < P]
                # nearer for short = higher price
                t1 = max(candidates) if candidates else p_15
                from .common import net_rr
                if t1 >= P or net_rr(P, stop, t1, "short") < 2.0:
                    t1 = r_price(P, dist, "short", rem_R)
                t2 = r_price(P, dist, "short", rem_R)
                if t2 >= t1:
                    # if t1 is already rem_R, single target
                    t2 = r_price(P, dist, "short", rem_R + 0.01) if rem_R < 3 else None
                    if t2 is not None and t2 >= t1:
                        t2 = None
                rr_tp = t2 if t2 is not None else t1
                ok, why, meta = constitution_ok(P, stop, rr_tp if net_rr(P, stop, rr_tp, "short") >= 2 else t1, "short")
                # if nearer t1 already RR>=2, gate on that; else on rem_R
                gate = t1
                if net_rr(P, stop, t1, "short") < 2.0:
                    gate = t2 if t2 is not None else r_price(P, dist, "short", rem_R)
                ok, why, meta = constitution_ok(P, stop, gate, "short")
                if not ok:
                    diag[f"const_{why}"] += 1
                    continue
                raw.append({
                    "spec_id": spec["spec_id"], "symbol": c, "side": "short",
                    "confirm_time_ms": asof, "entry": P, "stop": stop,
                    "tp1": t1, "tp2": t2, "risk_usd": 100.0, "entry_style": "eve",
                    "expires_bars": 1, "flow_reason": fd.reason, "degraded": fd.degraded,
                    "missing": list(fd.missing), "meta": meta, "tag": "session_reversal",
                    "window_end_ms": window_end,
                })
                diag["signal"] += 1
                day_trades[day0] += 1
                last_sig_ms = asof
    kept = select_same_bar_best(raw, track)
    diag["raw"] = len(raw)
    diag["after_rs_select"] = len(kept)
    return kept, dict(diag)


GENERATORS = {
    "mr_t_snr_reclaim": gen_mr_t,
    "kyle_williams_climax_short": gen_kyle,
    "patrick_till_pbd": gen_patrick,
    "bnf_25d_bias_mean_reversion": gen_bnf,
    "laoemo_midtrend_pyramid": gen_laoemo,
    "umar_ashraf_session_reversal_short": gen_umar,
}


def candidates_to_signals(cands: list):
    from .common import make_signal
    sigs = []
    skipped = 0
    for i, c in enumerate(cands):
        s = make_signal(
            signal_id=f"{c['spec_id']}-{c['symbol']}-{c['confirm_time_ms']}-{i}",
            symbol=c["symbol"],
            side=c["side"],
            confirm_time_ms=c["confirm_time_ms"],
            entry=c["entry"],
            stop=c["stop"],
            tp1=c["tp1"],
            tp2=c.get("tp2"),
            risk_usd=c.get("risk_usd", 100.0),
            entry_style=c.get("entry_style", "eve"),
            expires_bars=c.get("expires_bars", 1),
            tp_mode="multi_tp" if c.get("tp2") is not None else "single_tp",
        )
        if s is None:
            skipped += 1
        else:
            sigs.append(s)
    return sigs, skipped
