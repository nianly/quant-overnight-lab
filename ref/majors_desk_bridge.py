"""12 主流币『启动前夜 (4H 波动率压缩 / 低点抬高)』客观扫描器与外部 majors-paper-desk 只读桥接器."""
from __future__ import annotations

import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from ..config import get_majors_desk_repo, now_shanghai_iso, now_utc_iso
from .hyperliquid import DEFAULT_MAJORS, fetch_candles_and_levels, fetch_majors_snapshot

# 历史 238 条 ChatGPT 主流币实测信号对标 Binance 1H K 线：
# 低位多头反转 7d 胜率 67.5%、72h 顺逆比 2.23:1；逆势摸顶空单 38%（强信号 P2+ 0%）
TIER1_MAJORS = ("SOL", "ADA", "LINK", "AVAX", "AAVE", "BTC", "HYPE", "ETH", "XRP")
DEMOTED_MAJORS = frozenset({"DOGE", "ZEC"})
BINANCE_FUTURES_TICKER_URL = "https://fapi.binance.com/fapi/v1/ticker/price"
BITGET_MIX_TICKERS_URL = "https://api.bitget.com/api/v2/mix/market/tickers"


def _fetch_binance_perp_prices(timeout: float = 3.5) -> Dict[str, float]:
    """只读拉取 Binance 永续最新价用于双所交叉偏差校验（离线失败优雅降级为空字典）."""
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(BINANCE_FUTURES_TICKER_URL)
            if resp.status_code != 200:
                return {}
            items = resp.json()
        out: Dict[str, float] = {}
        if isinstance(items, list):
            for it in items:
                sym = str(it.get("symbol") or "")
                if sym.endswith("USDT") and it.get("price"):
                    coin = sym[:-4].upper()
                    out[coin] = float(it["price"])
        return out
    except Exception:
        return {}


def fetch_alt_perp_prices(
    symbols: Optional[List[str]] = None,
    timeout: float = 3.5,
) -> Dict[str, tuple[float, str]]:
    """拉取 Binance + Bitget 永续合约实时最新价，补齐 Hyperliquid 未覆盖的 TG 山寨合约标的."""
    want = {str(s or "").upper().strip() for s in (symbols or []) if str(s or "").strip()}
    out: Dict[str, tuple[float, str]] = {}
    bn = _fetch_binance_perp_prices(timeout=timeout)
    for coin, px in bn.items():
        if px > 0 and (not want or coin in want):
            out[coin] = (float(px), "binance_futures")

    missing = want - set(out.keys()) if want else set()
    if missing or not want:
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.get(BITGET_MIX_TICKERS_URL, params={"productType": "USDT-FUTURES"})
                if resp.status_code == 200:
                    payload = resp.json()
                    for it in payload.get("data") or []:
                        sym = str(it.get("symbol") or "").upper()
                        if sym.endswith("USDT") and it.get("lastPr"):
                            coin = sym[:-4]
                            if (not want or coin in want) and coin not in out:
                                val = float(it["lastPr"])
                                if val > 0:
                                    out[coin] = (val, "bitget_futures")
        except Exception:
            pass
    return out


def _compute_bbw_series(closes: List[float], period: int = 20) -> List[float]:
    if len(closes) < period:
        return []
    bbw: List[float] = []
    for i in range(period - 1, len(closes)):
        win = closes[i - period + 1 : i + 1]
        mean = sum(win) / period
        if mean <= 0:
            continue
        var = sum((x - mean) ** 2 for x in win) / period
        std = math.sqrt(var)
        bbw.append((4.0 * std) / mean)
    return bbw


def _count_higher_lows(candles: List[Dict[str, float]], window_bars: int = 18) -> int:
    import time as _time

    bars = list(candles)
    if len(bars) > 2 and isinstance(bars[-1].get("t"), (int, float)) and float(bars[-1]["t"]) > 1e12:
        if float(bars[-1]["t"]) + 14_400_000 > _time.time() * 1000.0:
            bars = bars[:-1]
    sub = bars[-window_bars:] if len(bars) >= window_bars else bars
    if len(sub) < 6:
        return 0
    chunk = max(2, len(sub) // 4)
    lows = []
    for i in range(0, len(sub), chunk):
        seg = sub[i : i + chunk]
        if seg:
            lows.append(min(float(c["l"]) for c in seg))
    if len(lows) < 2 or lows[-1] <= lows[-2] or lows[-1] <= min(lows[:-1]):
        return 0
    # 仅统计末段连续抬高且未破前低的严格 Higher Lows（出现任意 Lower Low 即中断重算）
    streak = 0
    for i in range(len(lows) - 1, 0, -1):
        if lows[i] > lows[i - 1]:
            streak += 1
        else:
            break
    return streak


def scan_majors_eve_structure(symbols: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """拉取 12 主流币 Hyperliquid 快照与 4H K 线，仅扫低位吸收后多头启动前夜（严禁逆势空单，降权 DOGE/ZEC）."""
    default_order = list(TIER1_MAJORS) + [s for s in DEFAULT_MAJORS if s not in TIER1_MAJORS]
    target_syms = [s.upper() for s in (symbols or default_order)]
    snap = fetch_majors_snapshot(symbols=target_syms)
    by_sym = {m["symbol"]: m for m in snap.get("markets", [])}
    bn_prices = _fetch_binance_perp_prices()

    utc_now = now_utc_iso()
    cst_now = now_shanghai_iso()
    results: List[Dict[str, Any]] = []

    for sym in target_syms:
        mkt = by_sym.get(sym)
        if not mkt:
            continue
        try:
            k4 = fetch_candles_and_levels(sym, interval="4h", bars=60, timeout=10.0)
        except Exception:
            continue

        candles = k4["candles"]
        closes = [c["c"] for c in candles]
        bbw_list = _compute_bbw_series(closes, period=20)
        if bbw_list:
            cur_bbw = bbw_list[-1]
            rank = sum(1 for x in bbw_list if x <= cur_bbw) / len(bbw_list) * 100.0
            bbw_pctile = round(rank, 1)
        else:
            bbw_pctile = 50.0

        hl_count = _count_higher_lows(candles)
        last_px = float(mkt["mark_px"])
        res_high = float(k4["key_levels"]["resistance_high"])
        sup_low = float(k4["key_levels"]["support_low"])
        range_high = max(c["h"] for c in candles) if candles else res_high
        range_low = min(c["l"] for c in candles) if candles else sup_low
        range_pos = (last_px - range_low) / max(1e-9, range_high - range_low)

        dist_res_pct = round((res_high - last_px) / last_px * 100.0, 2) if last_px > 0 else 0.0
        dist_sup_pct = round((last_px - sup_low) / last_px * 100.0, 2) if last_px > 0 else 0.0
        funding_hr = float(mkt.get("funding_hourly_pct") or 0.0)
        bn_px = bn_prices.get(sym)
        venue_diff_pct = (
            round(abs(last_px - bn_px) / bn_px * 100.0, 3)
            if (bn_px and bn_px > 0)
            else None
        )

        # 仅生成低位多头结构参考位（历史实测逆势空单负期望，绝不生成空单提案）
        entry_px = round(last_px, 6)
        stop_px = round(max(sup_low * 0.992, last_px * 0.965), 6)
        if stop_px >= entry_px * 0.995:
            stop_px = round(entry_px * 0.975, 6)
        risk_unit = max(entry_px * 0.005, entry_px - stop_px)
        tp1_px = round(max(res_high, entry_px + risk_unit * 2.45), 6)
        tp2_px = round(max(entry_px + risk_unit * 3.6, tp1_px + risk_unit * 1.0), 6)

        stressed_dist = (entry_px - stop_px) + entry_px * 0.00195
        tp_fees_slip = entry_px * 0.00145 + tp1_px * 0.00045
        net_rr = round(max(0.0, (tp1_px - entry_px - tp_fees_slip) / max(1e-9, stressed_dist)), 2)

        tier_pool = "DEMOTED" if sym in DEMOTED_MAJORS else ("TIER1" if sym in TIER1_MAJORS else "WATCH")

        if tier_pool == "DEMOTED":
            stage = "WATCH_降权观察"
            summary = f"[降权观察·历史极差] 不弹高优提醒 · 4H压缩 {bbw_pctile:.0f}% · 区间位 {range_pos*100:.0f}%"
        elif venue_diff_pct is not None and venue_diff_pct > 0.5:
            stage = "WATCH"
            summary = f"双所(HL/Binance)价差 {venue_diff_pct:.2f}% > 0.5%，暂观望"
        elif range_pos > 0.78:
            stage = "WATCH"
            summary = f"当前位于4H高位区({range_pos*100:.0f}%)，只做低位反转等回踩，净R:R {net_rr}"
        elif bbw_pctile <= 35.0 and hl_count >= 2 and abs(funding_hr) <= 0.005 and net_rr >= 2.0:
            stage = "P2_启动前夜"
            summary = f"[一等池] 4H压缩前 {bbw_pctile:.0f}% + 低点抬高{hl_count}次 + 低吸区({range_pos*100:.0f}%) + 净R:R {net_rr}"
        elif (bbw_pctile <= 50.0 or hl_count >= 2) and range_pos <= 0.72:
            stage = "P1_潜伏观察"
            summary = f"4H波动分位 {bbw_pctile:.0f}% · 区间位 {range_pos*100:.0f}% · 预估净R:R {net_rr}"
        else:
            stage = "WATCH"
            summary = f"波动正常 ({bbw_pctile:.0f}%) · 距支撑 -{dist_sup_pct:.1f}%"

        results.append(
            {
                "symbol": sym,
                "mark_px": entry_px,
                "funding_hourly_pct": funding_hr,
                "open_interest_usd": float(mkt.get("open_interest_usd") or 0.0),
                "bbw_4h_pctile": bbw_pctile,
                "higher_lows_count": hl_count,
                "dist_to_res_pct": dist_res_pct,
                "dist_to_sup_pct": dist_sup_pct,
                "suggested_stage": stage,
                "suggested_side": "long",
                "suggested_entry": entry_px,
                "suggested_stop": stop_px,
                "suggested_tp1": tp1_px,
                "suggested_tp2": tp2_px,
                "estimated_net_rr": net_rr,
                "tier_pool": tier_pool,
                "venue_diff_pct": venue_diff_pct,
                "summary": summary,
                "scanned_at_utc": utc_now,
                "scanned_at_cst": cst_now,
            }
        )

    stage_rank = {"P2_启动前夜": 0, "P1_潜伏观察": 1, "WATCH": 2, "WATCH_降权观察": 3}
    pool_rank = {"TIER1": 0, "WATCH": 1, "DEMOTED": 2}
    results.sort(key=lambda r: (pool_rank.get(r["tier_pool"], 9), stage_rank.get(r["suggested_stage"], 9), r["bbw_4h_pctile"]))
    return results


def _calc_net_rr_side(entry_px: float, stop_px: float, tp1_px: float, side: str = "long") -> float:
    if entry_px <= 0:
        return 0.0
    if side == "short":
        if stop_px <= entry_px or tp1_px >= entry_px:
            return 0.0
        stressed_dist = (stop_px - entry_px) + entry_px * 0.00195
        tp_fees_slip = entry_px * 0.00145 + tp1_px * 0.00045
        return round(max(0.0, (entry_px - tp1_px - tp_fees_slip) / max(1e-9, stressed_dist)), 2)
    if stop_px >= entry_px or tp1_px <= entry_px:
        return 0.0
    stressed_dist = (entry_px - stop_px) + entry_px * 0.00195
    tp_fees_slip = entry_px * 0.00145 + tp1_px * 0.00045
    return round(max(0.0, (tp1_px - entry_px - tp_fees_slip) / max(1e-9, stressed_dist)), 2)


def _calc_net_rr(entry_px: float, stop_px: float, tp1_px: float) -> float:
    return _calc_net_rr_side(entry_px, stop_px, tp1_px, "long")


def scan_majors_three_styles(
    symbols: Optional[List[str]] = None,
    *,
    macro_risk_on: bool = False,
    water_score: int = 0,
    btc_regime: str = "Chop",
    timeout: float = 10.0,
) -> List[Dict[str, Any]]:
    """为主流币雷达提供中线波段（eve/midterm_p1_swing/macro）与日内小关键位试单（left_trial/intraday_key_support_long/intraday_key_resistance_short）."""
    import statistics

    def _build_tags(style_tag: str, cand_side: str) -> List[str]:
        tags: List[str] = [style_tag]
        if cand_side == "short":
            tags.append("经系统分析为逆势试空单")
            if btc_regime == "Bull":
                tags.append("经系统分析为逆势单(BTC_Bull做空)")
        elif btc_regime == "Dump":
            tags.append("经系统分析为逆势单(BTC_Dump做多)")
        return list(dict.fromkeys(tags))

    default_order = list(TIER1_MAJORS) + [s for s in DEFAULT_MAJORS if s not in TIER1_MAJORS]
    target_syms = [s.upper() for s in (symbols or default_order)]
    snap = fetch_majors_snapshot(symbols=target_syms, timeout=timeout)
    by_sym = {m["symbol"]: m for m in snap.get("markets", [])}
    bn_prices = _fetch_binance_perp_prices()
    utc_now = now_utc_iso()
    candidates: List[Dict[str, Any]] = []

    for sym in target_syms:
        if sym in DEMOTED_MAJORS:
            continue
        mkt = by_sym.get(sym)
        if not mkt:
            continue
        last_px = float(mkt["mark_px"])
        bn_px = bn_prices.get(sym)
        venue_diff_pct = round(abs(last_px - bn_px) / bn_px * 100.0, 3) if (bn_px and bn_px > 0) else None
        if venue_diff_pct is not None and venue_diff_pct > 0.5:
            continue

        try:
            k4 = fetch_candles_and_levels(sym, interval="4h", bars=60, timeout=timeout)
            k1 = fetch_candles_and_levels(sym, interval="1h", bars=48, timeout=timeout)
        except Exception:
            continue

        c4 = k4["candles"]
        c1 = k1["candles"]
        if len(c4) < 22 or len(c1) < 26:
            continue

        # 1) eve: 4H BBW <= 35% + higher_lows >= 2 + net_rr >= 1.8 (midterm_swing)
        closes4 = [c["c"] for c in c4]
        bbw_list = _compute_bbw_series(closes4, period=20)
        bbw_pctile = round(sum(1 for x in bbw_list if x <= bbw_list[-1]) / len(bbw_list) * 100.0, 1) if bbw_list else 50.0
        hl_count = _count_higher_lows(c4)
        sup_low = float(k4["key_levels"]["support_low"])
        res_high = float(k4["key_levels"]["resistance_high"])
        funding_hr = float(mkt.get("funding_hourly_pct") or 0.0)
        range_high = max(c["h"] for c in c4)
        range_low = min(c["l"] for c in c4)
        range_pos = (last_px - range_low) / max(1e-9, range_high - range_low)

        eve_stop = round(max(sup_low * 0.992, last_px * 0.965), 6)
        if eve_stop >= last_px * 0.995:
            eve_stop = round(last_px * 0.975, 6)
        eve_risk = max(last_px * 0.005, last_px - eve_stop)
        eve_tp1 = round(max(res_high, last_px + eve_risk * 2.25), 6)
        eve_rr = _calc_net_rr_side(last_px, eve_stop, eve_tp1, "long")
        eve_fired = False
        if bbw_pctile <= 35.0 and hl_count >= 2 and abs(funding_hr) <= 0.005 and range_pos <= 0.78 and eve_rr >= 1.8:
            eve_fired = True
            candidates.append(
                {
                    "symbol": sym,
                    "entry_style": "eve",
                    "trade_horizon": "midterm_swing",
                    "system_tags": _build_tags("主流币前夜突破", "long"),
                    "risk_usd": 100.0,
                    "side": "long",
                    "entry_min": round(last_px * 0.994, 6),
                    "entry_max": round(last_px * 1.006, 6),
                    "stop_price": eve_stop,
                    "tp1_price": eve_tp1,
                    "tp2_price": round(max(last_px + eve_risk * 3.4, eve_tp1 + eve_risk * 1.0), 6),
                    "net_rr": eve_rr,
                    "trigger_summary": f"4H压缩{bbw_pctile:.0f}% + 低点抬高{hl_count}次",
                    "scanned_at_utc": utc_now,
                }
            )

        # 1b) midterm_p1_swing: 温和中线波段潜伏（eve 未触发时兜底）
        if not eve_fired and bbw_pctile <= 55.0 and hl_count >= 1 and abs(funding_hr) <= 0.005 and range_pos <= 0.75:
            p1_stop = round(max(sup_low * 0.99, last_px * 0.96), 6)
            if p1_stop >= last_px * 0.995:
                p1_stop = round(last_px * 0.972, 6)
            p1_risk = max(last_px * 0.006, last_px - p1_stop)
            p1_tp1 = round(max(res_high, last_px + p1_risk * 1.9), 6)
            p1_rr = _calc_net_rr_side(last_px, p1_stop, p1_tp1, "long")
            if p1_rr >= 1.5:
                candidates.append(
                    {
                        "symbol": sym,
                        "entry_style": "midterm_p1_swing",
                        "trade_horizon": "midterm_swing",
                        "system_tags": _build_tags("主流币中线波段", "long"),
                        "risk_usd": 60.0,
                        "side": "long",
                        "entry_min": round(last_px * 0.994, 6),
                        "entry_max": round(last_px * 1.006, 6),
                        "stop_price": p1_stop,
                        "tp1_price": p1_tp1,
                        "tp2_price": round(last_px + p1_risk * 2.8, 6),
                        "net_rr": p1_rr,
                        "trigger_summary": f"4H中线潜伏·波动百分位{bbw_pctile:.0f}%·低点抬高{hl_count}次",
                        "scanned_at_utc": utc_now,
                    }
                )

        # 2) left_trial: 1H 恐慌扫低后放量收回 (intraday_trial, 0.4R = 40U)
        intraday_emitted = False
        last1 = c1[-2]  # 最新已闭合 1H K 线
        prior1 = c1[-26:-2]
        prior_low = min(c["l"] for c in prior1)
        prior_high = max(c["h"] for c in prior1)
        med_vol1 = statistics.median(c["v"] for c in prior1) or 0.0
        swept_and_reclaimed = (
            last1["l"] < prior_low
            and last1["c"] > prior_low
            and last1["c"] > last1["o"]
            and med_vol1 > 0
            and last1["v"] >= med_vol1 * 1.2
        )
        if swept_and_reclaimed:
            lt_stop = round(min(last1["l"] * 0.994, last_px * 0.968), 6)
            lt_risk = max(last_px * 0.006, last_px - lt_stop)
            lt_tp1 = round(last_px + lt_risk * 2.0, 6)
            lt_rr = _calc_net_rr_side(last_px, lt_stop, lt_tp1, "long")
            if lt_rr >= 1.6:
                intraday_emitted = True
                candidates.append(
                    {
                        "symbol": sym,
                        "entry_style": "left_trial",
                        "trade_horizon": "intraday_trial",
                        "system_tags": _build_tags("主流币日内小关键位", "long"),
                        "risk_usd": 40.0,
                        "side": "long",
                        "entry_min": round(last_px * 0.994, 6),
                        "entry_max": round(last_px * 1.006, 6),
                        "stop_price": lt_stop,
                        "tp1_price": lt_tp1,
                        "tp2_price": round(last_px + lt_risk * 3.0, 6),
                        "net_rr": lt_rr,
                        "trigger_summary": f"1H扫破{prior_low:.4g}后放量收回({last1['v']/med_vol1:.1f}x)",
                        "scanned_at_utc": utc_now,
                    }
                )

        # 2b) 日内关键支撑多单 / 日内关键阻力空单试单（每币最多发 1 条日内试单）
        if not intraday_emitted and prior_low > 0 and prior_high > prior_low:
            near_sup = (
                last_px >= prior_low * 0.996
                and (last1["l"] <= prior_low * 1.012 or last_px <= prior_low * 1.015)
                and last1["c"] >= last1["o"] * 0.999
            )
            near_res = (
                last_px <= prior_high * 1.004
                and (last1["h"] >= prior_high * 0.988 or last_px >= prior_high * 0.985)
                and last1["c"] <= last1["o"] * 1.001
            )
            if near_sup:
                ks_stop = round(min(prior_low * 0.992, last_px * 0.978), 6)
                if ks_stop >= last_px * 0.995:
                    ks_stop = round(last_px * 0.985, 6)
                ks_risk = max(last_px * 0.005, last_px - ks_stop)
                ks_tp1 = round(max(last_px + ks_risk * 1.8, prior_high * 0.995), 6)
                ks_rr = _calc_net_rr_side(last_px, ks_stop, ks_tp1, "long")
                if ks_rr >= 1.3:
                    intraday_emitted = True
                    candidates.append(
                        {
                            "symbol": sym,
                            "entry_style": "intraday_key_support_long",
                            "trade_horizon": "intraday_trial",
                            "system_tags": _build_tags("主流币日内小关键位", "long"),
                            "risk_usd": 35.0,
                            "side": "long",
                            "entry_min": round(last_px * 0.994, 6),
                            "entry_max": round(last_px * 1.006, 6),
                            "stop_price": ks_stop,
                            "tp1_price": ks_tp1,
                            "tp2_price": round(last_px + ks_risk * 2.6, 6),
                            "net_rr": ks_rr,
                            "trigger_summary": f"1H关键支撑({prior_low:.4g})企稳试多",
                            "scanned_at_utc": utc_now,
                        }
                    )
            if not intraday_emitted and near_res:
                kr_stop = round(max(prior_high * 1.008, last_px * 1.022), 6)
                if kr_stop <= last_px * 1.005:
                    kr_stop = round(last_px * 1.015, 6)
                kr_risk = max(last_px * 0.005, kr_stop - last_px)
                kr_tp1 = round(max(last_px * 0.5, min(last_px - kr_risk * 1.8, prior_low * 1.005)), 6)
                kr_rr = _calc_net_rr_side(last_px, kr_stop, kr_tp1, "short")
                if kr_rr >= 1.3:
                    intraday_emitted = True
                    candidates.append(
                        {
                            "symbol": sym,
                            "entry_style": "intraday_key_resistance_short",
                            "trade_horizon": "intraday_trial",
                            "system_tags": _build_tags("主流币日内小关键位", "short"),
                            "risk_usd": 30.0,
                            "side": "short",
                            "entry_min": round(last_px * 0.994, 6),
                            "entry_max": round(last_px * 1.006, 6),
                            "stop_price": kr_stop,
                            "tp1_price": kr_tp1,
                            "tp2_price": round(max(last_px * 0.4, last_px - kr_risk * 2.6), 6),
                            "net_rr": kr_rr,
                            "trigger_summary": f"1H关键阻力({prior_high:.4g})受阻试空",
                            "scanned_at_utc": utc_now,
                        }
                    )

        # 3) macro: macro_risk_on 或 water_score >= 3 叠加 4H 放量站上 20 根高点 (midterm_swing)
        if macro_risk_on or water_score >= 3:
            last4 = c4[-2]
            prior4 = c4[-22:-2]
            high20 = max(c["h"] for c in prior4)
            med_vol4 = statistics.median(c["v"] for c in prior4) or 0.0
            if last4["c"] > high20 and last_px >= high20 * 0.995 and med_vol4 > 0 and last4["v"] >= med_vol4 * 1.3:
                m_stop = round(max(last4["l"] * 0.992, last_px * 0.962), 6)
                m_risk = max(last_px * 0.006, last_px - m_stop)
                m_tp1 = round(last_px + m_risk * 2.1, 6)
                m_rr = _calc_net_rr_side(last_px, m_stop, m_tp1, "long")
                if m_rr >= 1.6:
                    candidates.append(
                        {
                            "symbol": sym,
                            "entry_style": "macro",
                            "trade_horizon": "midterm_swing",
                            "system_tags": _build_tags("宏观趋势突破", "long"),
                            "risk_usd": 80.0 if (macro_risk_on and water_score >= 3) else 60.0,
                            "side": "long",
                            "entry_min": round(last_px * 0.992, 6),
                            "entry_max": round(last_px * 1.008, 6),
                            "stop_price": m_stop,
                            "tp1_price": m_tp1,
                            "tp2_price": round(last_px + m_risk * 3.2, 6),
                            "net_rr": m_rr,
                            "trigger_summary": f"宏观/水源共振({water_score}绿)+4H放量突破{high20:.4g}",
                            "scanned_at_utc": utc_now,
                        }
                    )

    return candidates


def _read_external_radar_queue_signals(root: Path) -> List[Dict[str, Any]]:
    """从 MAJORS_DESK_RUNTIME_ROOT 只读读取双所核验过的多头雷达队列与 JSON 信号（过滤空单）."""
    signals: List[Dict[str, Any]] = []
    db_candidates = [root / "majors-data" / "forward-judge.db", root / "forward-judge.db"]
    for db_file in db_candidates:
        if not db_file.exists():
            continue
        try:
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT item_id, coin, stage, status, created_ms, payload FROM desk_radar_queue ORDER BY created_ms DESC LIMIT 20"
            ).fetchall()
            conn.close()
            for r in rows:
                payload = json.loads(r["payload"] or "{}")
                coin = str(r["coin"] or "").upper()
                side = str((payload.get("snapshot") or {}).get("side") or payload.get("side") or "long").lower()
                if side == "short":
                    continue  # 历史复盘严禁逆势摸顶空单
                signals.append(
                    {
                        "source": "forward_judge_db",
                        "item_id": r["item_id"],
                        "coin": coin,
                        "stage": r["stage"],
                        "side": "long",
                        "tier_pool": "DEMOTED" if coin in DEMOTED_MAJORS else "TIER1",
                        "status": r["status"],
                        "snapshot": payload.get("snapshot") or {},
                    }
                )
            break
        except Exception:
            continue

    for jpath in (root / "dual-venue-signals.json", root / "data" / "dual-venue-signals.json"):
        if not jpath.exists():
            continue
        try:
            raw = json.loads(jpath.read_text(encoding="utf-8"))
            items = raw.get("signals", raw) if isinstance(raw, dict) else raw
            for it in items if isinstance(items, list) else []:
                if not isinstance(it, dict):
                    continue
                coin = str(it.get("coin") or it.get("symbol") or "").upper()
                if str(it.get("side") or "long").lower() == "short":
                    continue
                signals.append(
                    {
                        "source": jpath.name,
                        "coin": coin,
                        "stage": it.get("stage") or "P2",
                        "side": "long",
                        "tier_pool": "DEMOTED" if coin in DEMOTED_MAJORS else "TIER1",
                        "verified": bool(it.get("dual_venue_verified", True)),
                        "snapshot": it,
                    }
                )
        except Exception:
            pass
    return signals


def read_external_majors_desk_status() -> Dict[str, Any]:
    """只读探查本地/配置的 MAJORS_DESK_RUNTIME_ROOT：优先读 desk-facts-forward-live.json、健康快照与双所信号."""
    env_root = os.environ.get("MAJORS_DESK_RUNTIME_ROOT", "").strip()
    candidates: List[Path] = []
    if env_root:
        candidates.append(Path(env_root))

    repo = get_majors_desk_repo()
    if repo.exists():
        reh = repo / "evidence" / "deploy-rehearsal"
        if reh.exists():
            sub = sorted(reh.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
            candidates.extend(sub[:2])

    for root in candidates:
        facts_file = next(
            (p for p in (root / "data" / "desk-facts-forward-live.json", root / "desk-facts-forward-live.json") if p.exists()),
            None,
        )
        health_file = next(
            (p for p in (root / "outbox" / "health" / "health-latest.json", root / "health-latest.json") if p.exists()),
            None,
        )
        if health_file is None and root.exists():
            found_h = list(root.rglob("health-latest.json"))
            health_file = found_h[0] if found_h else None

        dual_signals = _read_external_radar_queue_signals(root) if root.exists() else []
        if facts_file is not None or health_file is not None or dual_signals:
            try:
                facts = json.loads(facts_file.read_text(encoding="utf-8")) if facts_file else {}
                health = json.loads(health_file.read_text(encoding="utf-8")) if health_file else {}
                report_dir = (health_file.parent if health_file else root / "outbox" / "reports" / "forward-live")
                report_file = report_dir / "forward-report-latest.md"
                report_head = (
                    "\n".join(report_file.read_text(encoding="utf-8").splitlines()[:18])
                    if report_file.exists()
                    else ""
                )
                return {
                    "available": True,
                    "source_path": str(facts_file or health_file or root),
                    "facts_path": str(facts_file) if facts_file else None,
                    "is_rehearsal_evidence": "deploy-rehearsal" in str(facts_file or health_file or root),
                    "status": health.get("status") or ("OK" if facts.get("quick_check") == "ok" else "LIVE_FACTS"),
                    "kind": facts.get("kind") or health.get("kind") or "forward-live",
                    "quick_check": facts.get("quick_check"),
                    "active_reserved_risk_usdt": facts.get("active_reserved_risk_usdt"),
                    "remaining_portfolio_capacity_usdt": facts.get("remaining_portfolio_capacity_usdt"),
                    "pending_radar_items": facts.get("pending_radar_items", 0),
                    "pending_tg_reviews": facts.get("pending_tg_reviews", 0),
                    "counts": facts.get("counts") or {},
                    "checks_ok": sum(1 for c in health.get("checks", []) if c.get("level") == "OK"),
                    "checks_total": len(health.get("checks", [])),
                    "dual_venue_signals": dual_signals,
                    "report_preview": report_head,
                }
            except Exception as exc:
                return {"available": False, "error": str(exc)}

    return {
        "available": False,
        "is_rehearsal_evidence": False,
        "status": "NOT_CONFIGURED",
        "dual_venue_signals": [],
        "note": "未配置 MAJORS_DESK_RUNTIME_ROOT（外部 box 运行态未挂载，当前由 Spider 台内置一等主流池 4H 扫描接管）",
    }
