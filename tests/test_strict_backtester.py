"""Unit tests for the zero-cheat portfolio backtester.

Synthetic OHLC only — these tests do not hit the network or the paper desk.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from strict_backtester import (
    DEFAULT_MAJORS,
    EXEC_SLIPPAGE,
    HOUR_MS,
    INTERVAL_15M_MS,
    TAKER_FEE_RATE,
    EngineConfig,
    Signal,
    StrictBacktester,
    last_closed_bar,
    radar_net_rr,
    size_position,
    stressed_distance,
    synthetic_15m,
    taker_fee,
)

# A fixed UTC hour-aligned origin: 2026-01-01 00:00:00Z
T0 = 1767225600000


def bars(symbol: str, ohlc):
    return synthetic_15m(symbol, T0, 0, ohlc)


def flat(symbol: str, n: int, px: float = 100.0):
    return bars(symbol, [(px, px + 0.1, px - 0.1, px)] * n)


def long_signal(**kw):
    defaults = dict(
        signal_id="s1",
        symbol="BTC",
        side="long",
        confirm_time_ms=T0 + INTERVAL_15M_MS - 1,  # confirmed at close of bar 0
        entry_min=99.0,
        entry_max=101.0,
        stop_price=90.0,
        tp1_price=130.0,
        risk_usd=100.0,
        entry_style="eve",
    )
    defaults.update(kw)
    return Signal(**defaults)


def test_universe_is_the_twelve_paper_majors():
    assert DEFAULT_MAJORS == ["BTC", "ETH", "SOL", "HYPE", "BNB", "XRP", "DOGE", "ADA", "LINK", "AVAX", "AAVE", "ZEC"]
    assert len(DEFAULT_MAJORS) == 12
    assert len(set(DEFAULT_MAJORS)) == 12


def test_same_bar_hits_stop_and_tp_always_stops_first():
    """Bar 1 opens in the entry band, then trades down through the stop AND up through TP."""
    c = {
        "BTC": bars("BTC", [
            (100, 100.2, 99.8, 100),          # bar 0: confirm
            (100, 140, 80, 120),              # bar 1: fill at open 100, range tags both SL and TP
        ])
    }
    sig = long_signal()
    res = StrictBacktester().run(c, [sig])
    fill_ev = [e for e in res.events if e.event == "filled"]
    stop_ev = [e for e in res.events if e.event == "protective_stop_triggered"]
    tp_ev = [e for e in res.events if "tp" in e.event]
    assert len(fill_ev) == 1
    assert len(stop_ev) == 1
    assert tp_ev == []
    assert stop_ev[0].time_ms == fill_ev[0].time_ms
    # Stop fill is at the stop (90) with adverse 2.5 bps, not at TP.
    assert stop_ev[0].price == pytest.approx(90.0 * (1 - EXEC_SLIPPAGE))
    assert res.realized_pnl_usd < 0


def test_signal_cannot_fill_on_the_confirmation_bar():
    """Even if bar 0 already trades in the entry band, fill is deferred to t+1 open."""
    c = {
        "BTC": bars("BTC", [
            (100, 100.5, 99.5, 100),          # confirm bar, in-band, must NOT fill
            (100, 100.5, 99.5, 100),          # t+1, fill
            (100, 100.5, 99.5, 100),
        ])
    }
    sig = long_signal()
    res = StrictBacktester().run(c, [sig])
    fills = [e for e in res.events if e.event == "filled"]
    assert len(fills) == 1
    assert fills[0].time_ms == T0 + INTERVAL_15M_MS  # open of bar 1, not bar 0


def test_htf_helper_hides_unclosed_higher_tf_bar():
    """A 4h bar that is still open at the 15m as-of close is not visible."""
    # 4h bar opening at T0 closes at T0+4h-1.
    rows = []
    for i in range(3):
        t0 = T0 + i * 4 * HOUR_MS
        rows.append({
            "time_open_ms": t0,
            "time_close_ms": t0 + 4 * HOUR_MS - 1,
            "open": 100 + i, "high": 101 + i, "low": 99 + i, "close": 100.5 + i,
        })
    htf = pd.DataFrame(rows)
    # Midway through the second 4h bar (i=1), as-of = T0+5h close of a 15m.
    asof = T0 + 5 * HOUR_MS
    last = last_closed_bar(htf, asof)
    assert last is not None
    assert int(last["time_open_ms"]) == T0  # only the first 4h bar is closed
    # Exactly at the close of the second 4h bar it becomes visible.
    last2 = last_closed_bar(htf, T0 + 8 * HOUR_MS - 1)
    assert int(last2["time_open_ms"]) == T0 + 4 * HOUR_MS


def test_fees_and_slippage_match_paper_formula():
    c = {
        "BTC": bars("BTC", [
            (100, 100.2, 99.8, 100),
            (100, 100.2, 99.8, 100),   # fill at 100 * 1.00025
            (130, 130.2, 129.8, 130),  # TP at 130 (open already through), slip down 2.5bps
        ])
    }
    # Widen stop so bar 2 open 130 does not hit a stop; tp1 = 130.
    sig = long_signal(stop_price=80.0, tp1_price=130.0, entry_min=99, entry_max=101)
    # Disable RR gate so the wide stop / tight-ish tp still sizes; use a high tp vs stop
    cfg = EngineConfig(enforce_radar_min_net_rr=False)
    res = StrictBacktester(cfg).run(c, [sig])
    fills = [e for e in res.events if e.event == "filled"]
    tps = [e for e in res.events if e.event == "single_tp_triggered"]
    assert len(fills) == 1 and len(tps) == 1
    entry = 100.0 * (1 + EXEC_SLIPPAGE)
    assert fills[0].price == pytest.approx(entry)
    # Bar 2 opens at 130, already at/through TP, raw exit is the open, then sell slip.
    exit_px = 130.0 * (1 - EXEC_SLIPPAGE)
    assert tps[0].price == pytest.approx(exit_px)
    qty = fills[0].size_units
    fee_in = taker_fee(qty * entry)
    fee_out = taker_fee(qty * exit_px)
    assert fills[0].fee_usd == pytest.approx(fee_in)
    assert tps[0].fee_usd == pytest.approx(fee_out)
    expected_gross = (exit_px - entry) * qty
    expected_net = expected_gross - fee_out
    # realized also includes the entry fee charged at open (paper desk deducts it immediately)
    assert res.fees_usd == pytest.approx(fee_in + fee_out)
    assert tps[0].pnl_usd == pytest.approx(expected_net)
    assert res.realized_pnl_usd == pytest.approx(-fee_in + expected_net)


def test_funding_is_accrued_on_hour_and_not_imputed_when_missing():
    # Need at least 4 bars so a UTC hour boundary occurs after the fill.
    ohlc = [(100, 100.2, 99.8, 100)] * 12  # 3 hours of 15m so 02:00 exists without a rate
    c = {"BTC": bars("BTC", ohlc)}
    # Funding rate at T0+1h (the first hour boundary after fill at T0+15m).
    fund_hour = T0 + HOUR_MS
    funding = {
        "BTC": pd.DataFrame([
            {"time_ms": fund_hour, "funding_rate": 0.0001},  # +0.01%/h, longs pay
        ])
    }
    cfg = EngineConfig(enforce_radar_min_net_rr=False)
    sig = long_signal(stop_price=80.0, tp1_price=200.0)
    res = StrictBacktester(cfg).run(c, [sig], funding=funding)
    fund_ev = [e for e in res.events if e.event == "funding"]
    gap_ev = [e for e in res.events if e.event == "funding_gap"]
    assert len(fund_ev) == 1
    # There is also a 2nd hour at T0+2h with no rate — must be a gap, not a 0 fill-in.
    assert len(gap_ev) >= 1
    fill = [e for e in res.events if e.event == "filled"][0]
    # Mark proxy is the hour-bar open (=100). delta = -size * 100 * 0.0001
    expected = -fill.size_units * 100.0 * 0.0001
    assert fund_ev[0].funding_usd == pytest.approx(expected)
    assert res.funding_usd == pytest.approx(expected)


def test_portfolio_300u_lock_blocks_the_next_trade():
    """Three 100U eve longs fill; a fourth symbol is rejected by the 300U book cap."""
    def path(sym):
        return bars(sym, [
            (100, 100.2, 99.8, 100),
            (100, 100.2, 99.8, 100),
            (100, 100.2, 99.8, 100),
        ])
    # Use uncorrelated names so the correlated-count cap is not the blocker:
    # ADA, AVAX, BNB, ZEC are in the 12 but not in CORRELATED_MAJORS.
    coins = ["ADA", "AVAX", "BNB", "ZEC"]
    candles = {s: path(s) for s in coins}
    sigs = [
        long_signal(signal_id=f"s-{s}", symbol=s, stop_price=80.0, tp1_price=200.0, risk_usd=100.0)
        for s in coins
    ]
    cfg = EngineConfig(enforce_radar_min_net_rr=False, max_same_side_risk_usd=0.0)
    res = StrictBacktester(cfg).run(candles, sigs)
    filled = [e for e in res.events if e.event == "filled"]
    rejected = [r for r in res.rejected if "max_total_open_risk" in r.reason]
    assert len(filled) == 3
    assert len(rejected) == 1
    assert rejected[0].symbol == "ZEC"
    assert res.open_risk_usd == pytest.approx(sum(p["risk_budget_usd"] for p in res.open_positions), abs=0.05)
    assert res.open_risk_usd <= 300.0 + 1e-6


def test_same_side_200u_lock_blocks_third_100u_long():
    coins = ["ADA", "AVAX", "BNB"]
    candles = {
        s: bars(s, [
            (100, 100.2, 99.8, 100),
            (100, 100.2, 99.8, 100),
            (100, 100.2, 99.8, 100),
        ])
        for s in coins
    }
    sigs = [
        long_signal(signal_id=f"s-{s}", symbol=s, stop_price=80.0, tp1_price=200.0, risk_usd=100.0)
        for s in coins
    ]
    cfg = EngineConfig(enforce_radar_min_net_rr=False, max_same_side_risk_usd=200.0)
    res = StrictBacktester(cfg).run(candles, sigs)
    filled = [e for e in res.events if e.event == "filled"]
    rejected = [r for r in res.rejected if "same_side_risk_hard_cap" in r.reason]
    assert len(filled) == 2
    assert len(rejected) == 1
    assert rejected[0].symbol == "BNB"


def test_same_side_cap_disabled_matches_paper_config_zero():
    coins = ["ADA", "AVAX", "BNB"]
    candles = {
        s: bars(s, [
            (100, 100.2, 99.8, 100),
            (100, 100.2, 99.8, 100),
        ])
        for s in coins
    }
    sigs = [
        long_signal(signal_id=f"s-{s}", symbol=s, stop_price=80.0, tp1_price=200.0, risk_usd=100.0)
        for s in coins
    ]
    cfg = EngineConfig(enforce_radar_min_net_rr=False, max_same_side_risk_usd=0.0)
    res = StrictBacktester(cfg).run(candles, sigs)
    assert len([e for e in res.events if e.event == "filled"]) == 3
    assert not any("same_side_risk_hard_cap" in r.reason for r in res.rejected)


def test_stressed_sizing_matches_risk_engine_formula():
    entry, stop, side = 100.0, 90.0, "long"
    dist, ss, fees_pu = stressed_distance(entry, stop, side, TAKER_FEE_RATE, 0.0010)
    # stressed stop = 90 - 100*0.001 = 89.9
    assert ss == pytest.approx(89.9)
    assert fees_pu == pytest.approx((100 + 89.9) * TAKER_FEE_RATE)
    assert dist == pytest.approx(abs(100 - 89.9) + fees_pu)
    sized = size_position(entry, stop, side, 100.0, EngineConfig(), 1, 6)
    assert sized["actual_risk_usd"] <= 100.0 + 1e-6
    assert sized["size_units"] * dist == pytest.approx(sized["actual_risk_usd"], abs=1e-3)


def test_gap_through_stop_uses_open_then_slip():
    c = {
        "BTC": bars("BTC", [
            (100, 100.2, 99.8, 100),
            (100, 100.2, 99.8, 100),   # fill
            (70, 75, 60, 72),          # gaps through 90 stop; raw exit = open 70
        ])
    }
    sig = long_signal(stop_price=90.0, tp1_price=200.0)
    cfg = EngineConfig(enforce_radar_min_net_rr=False)
    res = StrictBacktester(cfg).run(c, [sig])
    stop_ev = [e for e in res.events if e.event == "protective_stop_triggered"]
    assert len(stop_ev) == 1
    assert stop_ev[0].price == pytest.approx(70.0 * (1 - EXEC_SLIPPAGE))
