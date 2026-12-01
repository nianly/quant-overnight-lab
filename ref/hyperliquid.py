"""Hyperliquid 公开只读接口连接器（metaAndAssetCtxs / l2Book / candleSnapshot）.

零私钥依赖；所有数值附带真实采集 UTC 时间与接口来源。
"""
from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional

import httpx

from ..config import now_shanghai_iso, now_utc_iso

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
DEFAULT_MAJORS = ["BTC", "ETH", "SOL", "HYPE", "BNB", "XRP", "DOGE", "ADA", "LINK", "AVAX", "AAVE", "ZEC"]

INTERVAL_MS = {
    "5m": 5 * 60 * 1000,
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}


def fetch_majors_snapshot(
    symbols: Optional[List[str]] = None,
    timeout: float = 12.0,
) -> Dict[str, Any]:
    wanted = [s.upper() for s in (symbols or DEFAULT_MAJORS)]
    observed_utc = now_utc_iso()
    observed_cst = now_shanghai_iso()

    with httpx.Client(timeout=timeout) as client:
        resp = client.post(HL_INFO_URL, json={"type": "metaAndAssetCtxs"})
        resp.raise_for_status()
        payload = resp.json()

    if not isinstance(payload, list) or len(payload) < 2:
        raise ValueError("Hyperliquid metaAndAssetCtxs 返回结构异常")

    universe = payload[0].get("universe", [])
    ctxs = payload[1]
    by_name: Dict[str, Dict[str, Any]] = {}

    for meta, ctx in zip(universe, ctxs):
        name = str(meta.get("name", "")).upper()
        if not name or meta.get("isDelisted"):
            continue
        mark_px = float(ctx.get("markPx") or 0.0)
        mid_px = float(ctx.get("midPx") or mark_px or 0.0)
        oracle_px = float(ctx.get("oraclePx") or mark_px or 0.0)
        prev_px = float(ctx.get("prevDayPx") or mark_px or 0.0)
        chg_pct = ((mark_px - prev_px) / prev_px * 100.0) if prev_px > 0 else 0.0
        funding_hr = float(ctx.get("funding") or 0.0)
        oi_coins = float(ctx.get("openInterest") or 0.0)
        oi_usd = oi_coins * mark_px
        vol_24h = float(ctx.get("dayNtlVlm") or 0.0)
        premium = float(ctx.get("premium") or 0.0)

        by_name[name] = {
            "symbol": name,
            "mark_px": mark_px,
            "mid_px": mid_px,
            "oracle_px": oracle_px,
            "prev_day_px": prev_px,
            "change_24h_pct": round(chg_pct, 2),
            "funding_hourly_pct": round(funding_hr * 100.0, 6),
            "funding_annualized_pct": round(funding_hr * 24.0 * 365.0 * 100.0, 2),
            "open_interest_coins": round(oi_coins, 4),
            "open_interest_usd": round(oi_usd, 2),
            "volume_24h_usd": round(vol_24h, 2),
            "premium_pct": round(premium * 100.0, 4),
            "sz_decimals": int(meta["szDecimals"]) if meta.get("szDecimals") is not None else 4,
            "max_leverage": int(meta.get("maxLeverage") or 20),
            "observed_at_utc": observed_utc,
        }

    markets = [by_name[s] for s in wanted if s in by_name]
    return {
        "source": f"{HL_INFO_URL} (metaAndAssetCtxs)",
        "network": "mainnet",
        "observed_at_utc": observed_utc,
        "observed_at_cst": observed_cst,
        "markets": markets,
    }


def fetch_orderbook_depth(
    symbol: str,
    target_notional_usd: float = 2000.0,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    coin = symbol.upper().strip()
    observed_utc = now_utc_iso()
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(HL_INFO_URL, json={"type": "l2Book", "coin": coin})
        resp.raise_for_status()
        book = resp.json()

    levels = book.get("levels") or [[], []]
    bids = [{"px": float(x["px"]), "sz": float(x["sz"])} for x in (levels[0] if len(levels) > 0 else [])]
    asks = [{"px": float(x["px"]), "sz": float(x["sz"])} for x in (levels[1] if len(levels) > 1 else [])]
    if not bids or not asks:
        raise ValueError(f"{coin} l2Book 盘口为空")

    best_bid = bids[0]["px"]
    best_ask = asks[0]["px"]
    mid = (best_bid + best_ask) / 2.0
    spread_bps = (best_ask - best_bid) / mid * 10000.0 if mid > 0 else 0.0

    furthest_bid_bps = (mid - bids[-1]["px"]) / mid * 10000.0
    furthest_ask_bps = (asks[-1]["px"] - mid) / mid * 10000.0

    bands = {}
    for bps in (5, 10, 25):
        bid_sz = sum(lv["sz"] for lv in bids if (mid - lv["px"]) / mid * 10000.0 <= bps)
        ask_sz = sum(lv["sz"] for lv in asks if (lv["px"] - mid) / mid * 10000.0 <= bps)
        bands[f"{bps}bps"] = {
            "bid_coins": round(bid_sz, 4),
            "bid_usd": round(bid_sz * mid, 2),
            "bid_is_floor": bps > furthest_bid_bps,
            "ask_coins": round(ask_sz, 4),
            "ask_usd": round(ask_sz * mid, 2),
            "ask_is_floor": bps > furthest_ask_bps,
        }

    # 模拟吃单 VWAP 滑点估算
    def calc_vwap_slip(side_levels: List[Dict[str, float]], is_buy: bool) -> Optional[float]:
        rem_usd = target_notional_usd
        cost = 0.0
        coins = 0.0
        for lv in side_levels:
            lvl_usd = lv["px"] * lv["sz"]
            take_usd = min(rem_usd, lvl_usd)
            take_sz = take_usd / lv["px"]
            cost += take_usd
            coins += take_sz
            rem_usd -= take_usd
            if rem_usd <= 1e-6:
                break
        if rem_usd > 1e-6 or coins <= 0:
            return None
        vwap = cost / coins
        return round(((vwap - mid) / mid if is_buy else (mid - vwap) / mid) * 10000.0, 2)

    return {
        "symbol": coin,
        "source": f"{HL_INFO_URL} (l2Book)",
        "observed_at_utc": observed_utc,
        "mid_px": round(mid, 6),
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread_bps": round(spread_bps, 2),
        "furthest_bid_bps": round(furthest_bid_bps, 2),
        "furthest_ask_bps": round(furthest_ask_bps, 2),
        "bands": bands,
        "target_notional_usd": target_notional_usd,
        "buy_slippage_bps": calc_vwap_slip(asks, True),
        "sell_slippage_bps": calc_vwap_slip(bids, False),
    }


def fetch_candles_and_levels(
    symbol: str,
    interval: str = "1h",
    bars: int = 60,
    timeout: float = 12.0,
) -> Dict[str, Any]:
    coin = symbol.upper().strip()
    iv = interval if interval in INTERVAL_MS else "1h"
    bars = max(20, min(200, int(bars)))
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - bars * INTERVAL_MS[iv]
    observed_utc = now_utc_iso()

    with httpx.Client(timeout=timeout) as client:
        resp = client.post(
            HL_INFO_URL,
            json={
                "type": "candleSnapshot",
                "req": {"coin": coin, "interval": iv, "startTime": start_ms, "endTime": end_ms},
            },
        )
        resp.raise_for_status()
        raw = resp.json()

    candles = []
    for item in raw if isinstance(raw, list) else []:
        candles.append(
            {
                "t": int(item["t"]),
                "o": float(item["o"]),
                "h": float(item["h"]),
                "l": float(item["l"]),
                "c": float(item["c"]),
                "v": float(item["v"]),
            }
        )

    if not candles:
        raise ValueError(f"{coin} 未返回 K 线数据")

    closes = [c["c"] for c in candles]
    highs = [c["h"] for c in candles]
    lows = [c["l"] for c in candles]

    # 计算 EMA20、区间高低关键位与实现波动率（供控制室 K 线直接叠加绘制）
    ema20: List[float] = []
    k = 2.0 / (20.0 + 1.0)
    for idx, c_px in enumerate(closes):
        if idx == 0:
            ema20.append(c_px)
        else:
            ema20.append(c_px * k + ema20[-1] * (1.0 - k))

    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0 and closes[i] > 0]
    mean_r = sum(rets) / len(rets) if rets else 0.0
    stdev_pct = (
        math.sqrt(sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)) * 100.0
        if len(rets) > 1
        else 0.0
    )

    recent_window = candles[-min(48, len(candles)) :]
    resistance = max(c["h"] for c in recent_window)
    support = min(c["l"] for c in recent_window)
    last_close = closes[-1]

    return {
        "symbol": coin,
        "interval": iv,
        "source": f"{HL_INFO_URL} (candleSnapshot)",
        "observed_at_utc": observed_utc,
        "last_close": last_close,
        "key_levels": {
            "resistance_high": resistance,
            "support_low": support,
            "ema20_last": round(ema20[-1], 6),
            "realized_vol_bar_pct": round(stdev_pct, 3),
        },
        "ema20": [round(x, 6) for x in ema20],
        "candles": candles,
    }
