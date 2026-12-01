#!/usr/bin/env python3
"""Zero-lookahead, portfolio-level backtester aligned 1:1 with the paper desk
execution, cost, risk and event-order rules extracted from Mac mini
spider-auto-paper (read-only copies under ./ref/).

This module does NOT invent strategy entry rules. A later strategy spec is
accepted as Signal objects; the engine only decides *whether / when / at what
price* they fill, how they are sized, how they are stopped or taken profit,
how fees, slippage and funding are charged, and how the 12-coin book is
capped.

Zero-cheat guarantees (enforced in code + unit tests)
----------------------------------------------------
1. Higher-timeframe bars are visible only when time_close_ms <= as-of close.
2. A signal confirmed at bar t close may fill only from bar t+1 open onward.
3. On the same 15m bar, if both stop and take-profit are touched, the stop
   always fills first (matches paper_desk.mark_positions: protective stop is
   checked before TP).
4. Every fill is charged Hyperliquid taker 0.045% plus 2.5 bps slippage
   (round-trip ~0.14%), and open positions accrue official hourly funding.

Paper-desk sources (see RULES.md / uncertainties.md for line-level cites)
---------------------------------------------------------------------
- Fees / slippage: paper_desk.paper_entry_price, execute fill fee_rate=0.00045,
  close fill slip 2.5 bps, quote_mode hl_perp_2.5bps_est
- Funding: paper_desk mark path, whole UTC hours, longs pay a positive rate
- Risk: automatic_paper._limits (100U/trade, 300U book) + risk_engine sizing
- Same-side USD hard cap: config currently 0.0 (disabled). The overnight brief
  asked the engine to simulate 200U; that is an explicit engine parameter
  defaulting to 200, documented as a divergence. Set it to 0 to match live
  paper config.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence, Tuple

import pandas as pd

# ----- Universe (hyperliquid.py::DEFAULT_MAJORS) -----
DEFAULT_MAJORS = ["BTC", "ETH", "SOL", "HYPE", "BNB", "XRP", "DOGE", "ADA", "LINK", "AVAX", "AAVE", "ZEC"]
BINANCE_USDTM = {c: f"{c}USDT" for c in DEFAULT_MAJORS}

# risk_engine.CORRELATED_MAJORS (SUI is in this set but not in the 12)
CORRELATED_MAJORS = frozenset({"BTC", "ETH", "SOL", "HYPE", "SUI", "XRP", "DOGE", "LINK", "AAVE"})

# ----- Cost & risk constants from paper code / config -----
TAKER_FEE_RATE = 0.00045          # risk_limits.json taker_fee_bps=4.5; paper_desk fee_rate
EXEC_SLIPPAGE = 0.00025           # 2.5 bps; paper_entry_price + close slip
STOP_STRESS_SLIPPAGE = 0.0010     # default_stop_slippage_bps=10, sizing only
ROUNDTRIP_COST = 2.0 * (TAKER_FEE_RATE + EXEC_SLIPPAGE)  # 0.0014 == 0.14%

MAX_RISK_PER_TRADE_USD = 100.0
STYLE_RISK_DEFAULT = {"left_trial": 40.0, "eve": 100.0, "macro": 60.0}
STYLE_RISK_MAX = {"left_trial": 40.0, "eve": 100.0, "macro": 100.0}
STYLE_RISK_MIN = {"left_trial": 0.0, "eve": 0.0, "macro": 60.0}

MAX_PORTFOLIO_OPEN_RISK_USD = 300.0   # automatic_paper._limits non-tag port_cap
# Brief-requested engine default. Live paper risk_limits.json has 0.0 (disabled).
MAX_SAME_SIDE_RISK_USD_BRIEF = 200.0
MAX_SAME_SIDE_RISK_USD_PAPER_CONFIG = 0.0

MAX_CORRELATED_SAME_SIDE = 2
SAME_LOGIC_STOP_BUCKET_PCT = 0.02
RADAR_MIN_NET_RR = 2.0
MIN_ORDER_NOTIONAL_USD = 10.0
DEFAULT_EQUITY_USD = 50000.0      # strategy_accounts.radar.initial_equity_usd
DEFAULT_LEVERAGE = 1
MAX_LEVERAGE = 10
SIGNAL_TTL_MS = 24 * 3600 * 1000  # paper action expiry must be within 24h
INTERVAL_15M_MS = 15 * 60 * 1000
HOUR_MS = 3600 * 1000


Side = Literal["long", "short"]


def floor_to_decimals(value: float, decimals: int) -> float:
    if decimals <= 0:
        return float(math.floor(value))
    factor = 10 ** decimals
    return math.floor(value * factor + 1e-12) / factor


def apply_exec_slip(price: float, side: Side, is_open: bool) -> float:
    """Adverse 2.5 bps: buy higher / sell lower whether opening or closing."""
    buying = (side == "long" and is_open) or (side == "short" and not is_open)
    return price * (1.0 + EXEC_SLIPPAGE) if buying else price * (1.0 - EXEC_SLIPPAGE)


def taker_fee(notional: float) -> float:
    return round(abs(notional) * TAKER_FEE_RATE, 8)


# ----------------------------------------------------------------------
# Higher-timeframe access (zero lookahead)
# ----------------------------------------------------------------------

def last_closed_bars(df: pd.DataFrame, asof_close_ms: int, close_col: str = "time_close_ms") -> pd.DataFrame:
    """Rows whose *close* is already known at asof_close_ms (inclusive)."""
    if df is None or df.empty:
        return df
    return df[df[close_col].astype("int64") <= int(asof_close_ms)].copy()


def last_closed_bar(df: pd.DataFrame, asof_close_ms: int, close_col: str = "time_close_ms") -> Optional[pd.Series]:
    closed = last_closed_bars(df, asof_close_ms, close_col)
    if closed is None or closed.empty:
        return None
    return closed.iloc[-1]


# ----------------------------------------------------------------------
# Signals & positions
# ----------------------------------------------------------------------

@dataclass
class Signal:
    """Strategy-supplied intent. The engine does not generate these."""
    signal_id: str
    symbol: str
    side: Side
    confirm_time_ms: int          # close time of the bar that confirms the signal
    entry_min: float
    entry_max: float
    stop_price: float
    tp1_price: float
    tp2_price: Optional[float] = None
    risk_usd: Optional[float] = None
    entry_style: Optional[str] = None   # left_trial / eve / macro (paper radar styles)
    expires_at_ms: Optional[int] = None
    tp_mode: str = "single_tp"          # or "multi_tp"
    leverage: int = DEFAULT_LEVERAGE
    sz_decimals: int = 6

    def __post_init__(self) -> None:
        self.symbol = str(self.symbol).upper()
        if self.entry_min > self.entry_max:
            raise ValueError(f"{self.signal_id}: entry_min > entry_max")
        if self.expires_at_ms is None:
            self.expires_at_ms = int(self.confirm_time_ms) + SIGNAL_TTL_MS
        if self.side == "long":
            if not (self.stop_price < self.entry_min <= self.entry_max < self.tp1_price):
                raise ValueError(f"{self.signal_id}: long stop/entry/tp1 order invalid")
            if self.tp2_price is not None and self.tp2_price <= self.tp1_price:
                raise ValueError(f"{self.signal_id}: long tp2 must be above tp1")
        else:
            if not (self.stop_price > self.entry_max >= self.entry_min > self.tp1_price):
                raise ValueError(f"{self.signal_id}: short stop/entry/tp1 order invalid")
            if self.tp2_price is not None and self.tp2_price >= self.tp1_price:
                raise ValueError(f"{self.signal_id}: short tp2 must be below tp1")


@dataclass
class Position:
    position_id: str
    signal_id: str
    symbol: str
    side: Side
    entry_time_ms: int
    entry_price: float            # slipped fill
    size_units: float
    remaining_size_units: float
    stop_price: float
    tp1_price: float
    tp2_price: Optional[float]
    tp_mode: str
    tp1_done: bool = False
    be_moved: bool = False
    risk_budget_usd: float = 0.0
    entry_fee_usd: float = 0.0
    fees_paid_usd: float = 0.0
    realized_pnl_usd: float = 0.0
    cumulative_funding_usd: float = 0.0
    last_funding_hour_ms: Optional[int] = None
    leverage: int = 1
    margin_used_usd: float = 0.0
    entry_style: Optional[str] = None


@dataclass
class TradeEvent:
    time_ms: int
    symbol: str
    event: str
    position_id: Optional[str]
    signal_id: Optional[str]
    price: Optional[float] = None
    size_units: Optional[float] = None
    fee_usd: Optional[float] = None
    pnl_usd: Optional[float] = None
    funding_usd: Optional[float] = None
    note: str = ""


@dataclass
class RejectedSignal:
    signal_id: str
    symbol: str
    time_ms: int
    reason: str


@dataclass
class EngineConfig:
    initial_equity_usd: float = DEFAULT_EQUITY_USD
    max_risk_per_trade_usd: float = MAX_RISK_PER_TRADE_USD
    max_portfolio_open_risk_usd: float = MAX_PORTFOLIO_OPEN_RISK_USD
    # 200.0 = overnight brief; 0.0 = live paper risk_limits.json
    max_same_side_risk_usd: float = MAX_SAME_SIDE_RISK_USD_BRIEF
    max_correlated_same_side: int = MAX_CORRELATED_SAME_SIDE
    radar_min_net_rr: float = RADAR_MIN_NET_RR
    enforce_radar_min_net_rr: bool = True
    min_order_notional_usd: float = MIN_ORDER_NOTIONAL_USD
    taker_fee_rate: float = TAKER_FEE_RATE
    exec_slippage: float = EXEC_SLIPPAGE
    stop_stress_slippage: float = STOP_STRESS_SLIPPAGE
    same_logic_stop_bucket_pct: float = SAME_LOGIC_STOP_BUCKET_PCT
    default_leverage: int = DEFAULT_LEVERAGE


@dataclass
class BacktestResult:
    events: List[TradeEvent]
    positions_closed: List[Dict[str, Any]]
    open_positions: List[Dict[str, Any]]
    rejected: List[RejectedSignal]
    equity_start: float
    equity_end: float
    cash_end: float
    realized_pnl_usd: float
    fees_usd: float
    funding_usd: float
    open_risk_usd: float
    notes: List[str] = field(default_factory=list)

    def summary(self) -> Dict[str, Any]:
        return {
            "equity_start": self.equity_start,
            "equity_end": self.equity_end,
            "cash_end": self.cash_end,
            "realized_pnl_usd": self.realized_pnl_usd,
            "fees_usd": self.fees_usd,
            "funding_usd": self.funding_usd,
            "open_risk_usd": self.open_risk_usd,
            "n_events": len(self.events),
            "n_closed": len(self.positions_closed),
            "n_open": len(self.open_positions),
            "n_rejected": len(self.rejected),
            "notes": self.notes,
        }


# ----------------------------------------------------------------------
# Sizing (copy of risk_engine stressed-stop formula, perp path only)
# ----------------------------------------------------------------------

def cap_requested_risk(signal: Signal) -> float:
    style = (signal.entry_style or "eve").lower()
    if signal.risk_usd is None:
        base = STYLE_RISK_DEFAULT.get(style, MAX_RISK_PER_TRADE_USD)
    else:
        base = float(signal.risk_usd)
        if style in STYLE_RISK_MAX and base > STYLE_RISK_MAX[style] + 1e-12:
            raise ValueError(f"{signal.signal_id}: risk_usd {base} exceeds style cap {STYLE_RISK_MAX[style]}")
        if style == "macro" and base + 1e-12 < STYLE_RISK_MIN["macro"]:
            raise ValueError(f"{signal.signal_id}: macro risk_usd {base} below 60")
    return min(base, MAX_RISK_PER_TRADE_USD, STYLE_RISK_MAX.get(style, MAX_RISK_PER_TRADE_USD))


def stressed_stop_fill(entry: float, stop: float, side: Side, stress_slip: float) -> float:
    stop_slip = entry * stress_slip
    fill = (stop - stop_slip) if side == "long" else (stop + stop_slip)
    return max(1e-12, fill)


def stressed_distance(entry: float, stop: float, side: Side, fee_rate: float, stress_slip: float) -> Tuple[float, float, float]:
    ss = stressed_stop_fill(entry, stop, side, stress_slip)
    fees_per_unit = (entry + ss) * fee_rate
    dist = abs(entry - ss) + fees_per_unit
    return dist, ss, fees_per_unit


def radar_net_rr(entry: float, stop: float, tp1: float, side: Side, fee_rate: float, stress_slip: float) -> float:
    dist, _, _ = stressed_distance(entry, stop, side, fee_rate, stress_slip)
    # risk_engine: entry_slip uses min(slip_bps, 20)/10000 = 10 bps when default is 10
    entry_slip = entry * min(stress_slip, 0.0020)
    raw_reward = (tp1 - entry) if side == "long" else (entry - tp1)
    tp_fees = (entry + tp1) * fee_rate + entry_slip
    return round((raw_reward - tp_fees) / dist, 2) if dist > 0 else 0.0


def size_position(entry: float, stop: float, side: Side, risk_budget: float, cfg: EngineConfig,
                  leverage: int, sz_decimals: int) -> Dict[str, float]:
    dist, ss, fees_pu = stressed_distance(entry, stop, side, cfg.taker_fee_rate, cfg.stop_stress_slippage)
    raw_size = (risk_budget / dist) if dist > 0 else 0.0
    size = floor_to_decimals(max(0.0, raw_size), sz_decimals)
    notional = round(size * entry, 4)
    actual_risk = round(size * dist, 4)
    return {
        "size_units": size,
        "notional_usd": notional,
        "actual_risk_usd": actual_risk,
        "stressed_stop_fill": ss,
        "stressed_distance": dist,
        "fees_per_unit": fees_pu,
        "margin_usd": round(notional / max(1, leverage), 4),
    }


# ----------------------------------------------------------------------
# Intrabar path helpers
# ----------------------------------------------------------------------

def first_touch_entry(o: float, h: float, l: float, entry_min: float, entry_max: float) -> Optional[float]:
    if entry_min <= o <= entry_max:
        return o
    if o < entry_min and h >= entry_min:
        return entry_min
    if o > entry_max and l <= entry_max:
        return entry_max
    return None


def range_touches(level: float, h: float, l: float) -> bool:
    return l <= level <= h


def stop_raw_exit(side: Side, stop: float, o: float) -> float:
    """If the bar opens through the stop, use the open; else the stop itself."""
    if side == "long":
        return o if o <= stop else stop
    return o if o >= stop else stop


def tp_raw_exit(side: Side, tp: float, o: float) -> float:
    if side == "long":
        return o if o >= tp else tp
    return o if o <= tp else tp


# ----------------------------------------------------------------------
# Engine
# ----------------------------------------------------------------------

class StrictBacktester:
    def __init__(self, cfg: Optional[EngineConfig] = None):
        self.cfg = cfg or EngineConfig()

    def run(
        self,
        candles_15m: Dict[str, pd.DataFrame],
        signals: Sequence[Signal],
        funding: Optional[Dict[str, pd.DataFrame]] = None,
        candles_1h: Optional[Dict[str, pd.DataFrame]] = None,
        candles_4h: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> BacktestResult:
        cfg = self.cfg
        notes: List[str] = []
        if cfg.max_same_side_risk_usd == MAX_SAME_SIDE_RISK_USD_BRIEF:
            notes.append(
                "same_side_risk_hard_cap=200 USD is the overnight-brief engine default; "
                "live paper config/risk_limits.json has max_same_side_risk_usd_hard_cap=0.0 (disabled). "
                "Pass EngineConfig(max_same_side_risk_usd=0) for paper-config parity."
            )

        # Normalize 15m frames and build the global time axis.
        frames: Dict[str, pd.DataFrame] = {}
        for sym, df in candles_15m.items():
            if df is None or df.empty:
                continue
            out = df.copy()
            out = out.sort_values("time_open_ms").drop_duplicates("time_open_ms")
            frames[sym.upper()] = out.reset_index(drop=True)
        if not frames:
            raise ValueError("no 15m candles")

        axis = sorted({int(t) for df in frames.values() for t in df["time_open_ms"].astype("int64")})
        by_sym_time = {sym: {int(r.time_open_ms): r for r in df.itertuples(index=False)} for sym, df in frames.items()}

        fund_map: Dict[str, Dict[int, float]] = {}
        if funding:
            for sym, df in funding.items():
                if df is None or df.empty:
                    continue
                col_t = "time_ms" if "time_ms" in df.columns else "time_open_ms"
                col_r = "funding_rate" if "funding_rate" in df.columns else "fundingRate"
                fund_map[sym.upper()] = {int(t): float(r) for t, r in zip(df[col_t], df[col_r])}

        # Index 1h/4h for optional lookahead audits (strategy code should use last_closed_bar).
        _ = candles_1h, candles_4h

        pending: List[Signal] = sorted(signals, key=lambda s: (s.confirm_time_ms, s.signal_id))
        waiting: List[Signal] = []
        positions: Dict[str, Position] = {}
        events: List[TradeEvent] = []
        closed_recs: List[Dict[str, Any]] = []
        rejected: List[RejectedSignal] = []
        missing_funding_hours = 0

        cash = cfg.initial_equity_usd
        realized = 0.0
        fees_total = 0.0
        funding_total = 0.0
        pos_seq = 0

        def open_risk() -> float:
            return round(sum(p.risk_budget_usd for p in positions.values()), 6)

        def same_side_risk(side: Side) -> float:
            return round(sum(p.risk_budget_usd for p in positions.values() if p.side == side), 6)

        def correlated_same_side(symbol: str, side: Side) -> int:
            return sum(
                1 for p in positions.values()
                if p.side == side and p.symbol != symbol
                and p.symbol in CORRELATED_MAJORS and symbol in CORRELATED_MAJORS
            )

        def reject(sig: Signal, time_ms: int, reason: str) -> None:
            rejected.append(RejectedSignal(sig.signal_id, sig.symbol, time_ms, reason))
            events.append(TradeEvent(time_ms, sig.symbol, "rejected", None, sig.signal_id, note=reason))

        def close_leg(pos: Position, time_ms: int, raw_px: float, fraction: float, reason: str) -> float:
            nonlocal cash, realized, fees_total
            frac = min(1.0, max(0.0, fraction))
            qty = pos.remaining_size_units if frac >= 0.9999 else round(pos.remaining_size_units * frac, 8)
            if qty <= 0:
                return 0.0
            fill = apply_exec_slip(raw_px, pos.side, is_open=False)
            notional = qty * fill
            fee = taker_fee(notional)
            direction = 1.0 if pos.side == "long" else -1.0
            gross = (fill - pos.entry_price) * qty * direction
            net = gross - fee
            pos.remaining_size_units = max(0.0, round(pos.remaining_size_units - qty, 8))
            pos.fees_paid_usd = round(pos.fees_paid_usd + fee, 8)
            pos.realized_pnl_usd = round(pos.realized_pnl_usd + net, 8)
            released = pos.margin_used_usd if pos.remaining_size_units <= 1e-12 else round(pos.margin_used_usd * (qty / max(qty + pos.remaining_size_units, 1e-12)), 8)
            if pos.remaining_size_units <= 1e-12:
                released = pos.margin_used_usd
                pos.margin_used_usd = 0.0
                pos.risk_budget_usd = 0.0
            else:
                pos.margin_used_usd = max(0.0, round(pos.margin_used_usd - released, 8))
                # Remaining risk scales with remaining size unless already at BE.
                if pos.be_moved or (
                    (pos.side == "long" and pos.stop_price >= pos.entry_price)
                    or (pos.side == "short" and pos.stop_price <= pos.entry_price)
                ):
                    pos.risk_budget_usd = 0.0
                else:
                    pos.risk_budget_usd = round(pos.risk_budget_usd * (pos.remaining_size_units / (pos.remaining_size_units + qty)), 4)
            cash = round(cash + released + gross - fee, 8)
            realized = round(realized + net, 8)
            fees_total = round(fees_total + fee, 8)
            events.append(TradeEvent(time_ms, pos.symbol, reason, pos.position_id, pos.signal_id,
                                     price=fill, size_units=qty, fee_usd=fee, pnl_usd=net))
            return net

        def finalize_if_flat(pos: Position, time_ms: int) -> None:
            if pos.remaining_size_units > 1e-12:
                return
            rec = asdict(pos)
            rec["closed_at_ms"] = time_ms
            closed_recs.append(rec)
            positions.pop(pos.position_id, None)

        def manage_be(pos: Position) -> None:
            pos.stop_price = pos.entry_price
            pos.be_moved = True
            pos.risk_budget_usd = 0.0

        def check_exits(pos: Position, bar, time_open_ms: int) -> None:
            o, h, l = float(bar.open), float(bar.high), float(bar.low)
            # 1. Protective stop FIRST (paper_desk comment: 最先检查保护止损)
            hit_stop = (pos.side == "long" and l <= pos.stop_price) or (pos.side == "short" and h >= pos.stop_price)
            if hit_stop:
                raw = stop_raw_exit(pos.side, pos.stop_price, o)
                close_leg(pos, time_open_ms, raw, 1.0, "protective_stop_triggered")
                finalize_if_flat(pos, time_open_ms)
                return
            # 2. Then TP (multi_tp: TP2 full, else TP1 50% + BE; single_tp: full at tp1)
            if pos.tp_mode == "multi_tp":
                if pos.tp2_price is not None:
                    hit_tp2 = (pos.side == "long" and h >= pos.tp2_price) or (pos.side == "short" and l <= pos.tp2_price)
                    if hit_tp2:
                        raw = tp_raw_exit(pos.side, pos.tp2_price, o)
                        close_leg(pos, time_open_ms, raw, 1.0, "tp2_full_take_profit")
                        finalize_if_flat(pos, time_open_ms)
                        return
                if not pos.tp1_done:
                    hit_tp1 = (pos.side == "long" and h >= pos.tp1_price) or (pos.side == "short" and l <= pos.tp1_price)
                    if hit_tp1:
                        raw = tp_raw_exit(pos.side, pos.tp1_price, o)
                        close_leg(pos, time_open_ms, raw, 0.5, "tp1_partial_50pct")
                        pos.tp1_done = True
                        if pos.remaining_size_units > 1e-12:
                            manage_be(pos)
                        finalize_if_flat(pos, time_open_ms)
                        return
            else:
                hit_tp = (pos.side == "long" and h >= pos.tp1_price) or (pos.side == "short" and l <= pos.tp1_price)
                if hit_tp:
                    raw = tp_raw_exit(pos.side, pos.tp1_price, o)
                    close_leg(pos, time_open_ms, raw, 1.0, "single_tp_triggered")
                    finalize_if_flat(pos, time_open_ms)

        def try_open(sig: Signal, bar, time_open_ms: int) -> str:
            """Return 'filled', 'wait', or a reject reason."""
            nonlocal cash, realized, fees_total, pos_seq
            o, h, l = float(bar.open), float(bar.high), float(bar.low)
            raw_entry = first_touch_entry(o, h, l, sig.entry_min, sig.entry_max)
            if raw_entry is None:
                return "wait"
            fill = apply_exec_slip(raw_entry, sig.side, is_open=True)
            # Cancel if the slipped fill is already through the stop (paper desk).
            if sig.side == "long" and fill <= sig.stop_price:
                return "fill_through_stop"
            if sig.side == "short" and fill >= sig.stop_price:
                return "fill_through_stop"
            try:
                risk_req = cap_requested_risk(sig)
            except ValueError as exc:
                return str(exc)
            sized = size_position(fill, sig.stop_price, sig.side, risk_req, cfg, sig.leverage, sig.sz_decimals)
            if sized["notional_usd"] < cfg.min_order_notional_usd:
                return f"min_order_notional: ${sized['notional_usd']:.2f} < {cfg.min_order_notional_usd}"
            if cfg.enforce_radar_min_net_rr:
                rr = radar_net_rr(fill, sig.stop_price, sig.tp1_price, sig.side, cfg.taker_fee_rate, cfg.stop_stress_slippage)
                if rr < cfg.radar_min_net_rr:
                    return f"radar_min_net_rr: {rr:.2f} < {cfg.radar_min_net_rr:.1f}"
            if sig.symbol in CORRELATED_MAJORS:
                n_corr = correlated_same_side(sig.symbol, sig.side)
                if n_corr >= cfg.max_correlated_same_side:
                    return f"correlated_exposure: {n_corr} existing same-side correlated majors (cap {cfg.max_correlated_same_side})"
            actual_risk = sized["actual_risk_usd"]
            if open_risk() + actual_risk > cfg.max_portfolio_open_risk_usd + 1e-6:
                return (f"max_total_open_risk: {open_risk() + actual_risk:.2f} > "
                        f"{cfg.max_portfolio_open_risk_usd:.2f}")
            if cfg.max_same_side_risk_usd > 0:
                ss = same_side_risk(sig.side)
                if ss + actual_risk > cfg.max_same_side_risk_usd + 1e-6:
                    return (f"same_side_risk_hard_cap: {ss + actual_risk:.2f} > "
                            f"{cfg.max_same_side_risk_usd:.2f}")
            # same-logic 2% stop bucket
            same_logic = 0.0
            for p in positions.values():
                if p.symbol == sig.symbol and p.side == sig.side and p.stop_price > 0:
                    if abs(p.stop_price - sig.stop_price) / max(p.stop_price, sig.stop_price) <= cfg.same_logic_stop_bucket_pct:
                        same_logic += p.risk_budget_usd
            if same_logic > 0 and same_logic + actual_risk > cfg.max_risk_per_trade_usd + 1e-6:
                return (f"same_logic_risk_cap: {same_logic + actual_risk:.2f} > "
                        f"{cfg.max_risk_per_trade_usd:.0f}")
            # premature liq check
            lev = max(1, min(MAX_LEVERAGE, int(sig.leverage or 1)))
            if lev > 1 and fill > 0 and sized["stressed_distance"] / fill >= 0.90 / lev:
                return "premature_liquidation_risk"
            fee = taker_fee(sized["size_units"] * fill)
            margin = sized["margin_usd"]
            if cash < margin + fee:
                return f"insufficient_cash: need {margin + fee:.2f}, have {cash:.2f}"
            pos_seq += 1
            pid = f"BT-{pos_seq:06d}"
            pos = Position(
                position_id=pid,
                signal_id=sig.signal_id,
                symbol=sig.symbol,
                side=sig.side,
                entry_time_ms=time_open_ms,
                entry_price=fill,
                size_units=sized["size_units"],
                remaining_size_units=sized["size_units"],
                stop_price=sig.stop_price,
                tp1_price=sig.tp1_price,
                tp2_price=sig.tp2_price,
                tp_mode=sig.tp_mode,
                risk_budget_usd=actual_risk,
                entry_fee_usd=fee,
                fees_paid_usd=fee,
                last_funding_hour_ms=time_open_ms - (time_open_ms % HOUR_MS),
                leverage=lev,
                margin_used_usd=margin,
                entry_style=sig.entry_style,
            )
            cash = round(cash - margin - fee, 8)
            realized = round(realized - fee, 8)
            fees_total = round(fees_total + fee, 8)
            positions[pid] = pos
            events.append(TradeEvent(time_open_ms, sig.symbol, "filled", pid, sig.signal_id,
                                     price=fill, size_units=pos.size_units, fee_usd=fee,
                                     note=f"raw={raw_entry}"))
            # Same-bar residual path: after a fill, still honor SL-first if the bar also tags SL/TP.
            # Conservative: use the full bar range (zero-cheat, may be slightly pessimistic
            # when the fill was a mid-bar first touch).
            check_exits(pos, bar, time_open_ms)
            return "filled"

        def accrue_funding(time_open_ms: int) -> None:
            nonlocal cash, realized, funding_total, missing_funding_hours
            if time_open_ms % HOUR_MS != 0:
                return
            for pos in list(positions.values()):
                # Mark proxy: previous 15m close, which equals this bar's open on a continuous series.
                bar = by_sym_time.get(pos.symbol, {}).get(time_open_ms)
                if bar is None:
                    continue
                mark = float(bar.open)
                rates = fund_map.get(pos.symbol, {})
                rate = rates.get(time_open_ms)
                if rate is None:
                    missing_funding_hours += 1
                    events.append(TradeEvent(time_open_ms, pos.symbol, "funding_gap", pos.position_id,
                                             pos.signal_id, note="no official rate for this UTC hour; not imputed"))
                    continue
                notional = pos.remaining_size_units * mark
                # Longs pay a positive rate (paper_desk: (-1 if long else +1) * notional * rate).
                delta = round((-1.0 if pos.side == "long" else 1.0) * notional * float(rate), 8)
                pos.cumulative_funding_usd = round(pos.cumulative_funding_usd + delta, 8)
                pos.realized_pnl_usd = round(pos.realized_pnl_usd + delta, 8)
                pos.last_funding_hour_ms = time_open_ms
                cash = round(cash + delta, 8)
                realized = round(realized + delta, 8)
                funding_total = round(funding_total + delta, 8)
                events.append(TradeEvent(time_open_ms, pos.symbol, "funding", pos.position_id, pos.signal_id,
                                         funding_usd=delta, note=f"rate={rate}"))

        # Main loop over the shared 15m axis.
        for i, t_open in enumerate(axis):
            t_close = t_open + INTERVAL_15M_MS - 1
            # Signals confirmed on the previous bar become eligible at this open (t+1).
            still_future = []
            for sig in pending:
                if sig.confirm_time_ms < t_open:
                    waiting.append(sig)
                else:
                    still_future.append(sig)
            pending = still_future

            accrue_funding(t_open)

            # Exits on existing positions before new entries (manage priority, paper queued order).
            for pid in list(positions.keys()):
                pos = positions.get(pid)
                if pos is None:
                    continue
                bar = by_sym_time.get(pos.symbol, {}).get(t_open)
                if bar is None:
                    continue
                check_exits(pos, bar, t_open)

            # Entries, FIFO by confirm time / signal_id (already sorted when appended).
            still_wait: List[Signal] = []
            waiting.sort(key=lambda s: (s.confirm_time_ms, s.signal_id))
            for sig in waiting:
                if sig.expires_at_ms is not None and t_open >= sig.expires_at_ms:
                    reject(sig, t_open, "expired")
                    continue
                bar = by_sym_time.get(sig.symbol, {}).get(t_open)
                if bar is None:
                    still_wait.append(sig)
                    continue
                outcome = try_open(sig, bar, t_open)
                if outcome == "wait":
                    still_wait.append(sig)
                elif outcome == "filled":
                    continue
                else:
                    reject(sig, t_open, outcome)
            waiting = still_wait

        if missing_funding_hours:
            notes.append(f"funding_gaps_skipped={missing_funding_hours} (rate not imputed as 0)")

        open_recs = [asdict(p) for p in positions.values()]
        # Mark-to-market equity at last close of each open position if a last bar exists.
        unreal = 0.0
        last_open = axis[-1] if axis else 0
        for p in positions.values():
            bar = by_sym_time.get(p.symbol, {}).get(last_open)
            if bar is None:
                continue
            mark = float(bar.close)
            direction = 1.0 if p.side == "long" else -1.0
            unreal += (mark - p.entry_price) * p.remaining_size_units * direction
        equity_end = round(cash + sum(p.margin_used_usd for p in positions.values()) + unreal, 8)

        return BacktestResult(
            events=events,
            positions_closed=closed_recs,
            open_positions=open_recs,
            rejected=rejected,
            equity_start=cfg.initial_equity_usd,
            equity_end=equity_end,
            cash_end=cash,
            realized_pnl_usd=realized,
            fees_usd=fees_total,
            funding_usd=funding_total,
            open_risk_usd=open_risk(),
            notes=notes,
        )


# ----------------------------------------------------------------------
# Data loaders
# ----------------------------------------------------------------------

def default_data_dir() -> Path:
    return Path(__file__).resolve().parent / "data"


def load_hl_candles(interval: str, coins: Optional[Sequence[str]] = None,
                    data_dir: Optional[Path] = None) -> Dict[str, pd.DataFrame]:
    root = (data_dir or default_data_dir()) / "hyperliquid" / "candles" / interval
    out: Dict[str, pd.DataFrame] = {}
    for coin in (coins or DEFAULT_MAJORS):
        path = root / f"{coin}.parquet"
        if path.exists():
            out[coin] = pd.read_parquet(path)
    return out


def load_hl_funding(coins: Optional[Sequence[str]] = None,
                    data_dir: Optional[Path] = None) -> Dict[str, pd.DataFrame]:
    root = (data_dir or default_data_dir()) / "hyperliquid" / "funding"
    out: Dict[str, pd.DataFrame] = {}
    for coin in (coins or DEFAULT_MAJORS):
        path = root / f"{coin}.parquet"
        if path.exists():
            out[coin] = pd.read_parquet(path)
    return out


def load_bn_klines(interval: str, coins: Optional[Sequence[str]] = None,
                   data_dir: Optional[Path] = None) -> Dict[str, pd.DataFrame]:
    root = (data_dir or default_data_dir()) / "binance" / "klines" / interval
    out: Dict[str, pd.DataFrame] = {}
    for coin in (coins or DEFAULT_MAJORS):
        path = root / f"{BINANCE_USDTM[coin]}.parquet"
        if path.exists():
            out[coin] = pd.read_parquet(path)
    return out


def synthetic_15m(symbol: str, start_ms: int, n: int, ohlc: Sequence[Tuple[float, float, float, float]]) -> pd.DataFrame:
    """Helper for unit tests: list of (o,h,l,c) starting at start_ms."""
    rows = []
    for i, (o, h, l, c) in enumerate(ohlc):
        t0 = start_ms + i * INTERVAL_15M_MS
        rows.append({
            "time_open_ms": t0,
            "time_close_ms": t0 + INTERVAL_15M_MS - 1,
            "open": o, "high": h, "low": l, "close": c,
            "volume": 1.0, "trades": 1, "coin": symbol, "interval": "15m",
        })
    if n and len(rows) < n:
        raise ValueError("ohlc shorter than n")
    return pd.DataFrame(rows)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Strict paper-aligned backtester (no built-in strategy).")
    parser.add_argument("--self-check", action="store_true", help="load dual-track 15m coverage and print counts")
    args = parser.parse_args()
    if args.self_check:
        hl = load_hl_candles("15m")
        bn = load_bn_klines("15m")
        fund = load_hl_funding()
        print(json.dumps({
            "hl_15m_rows": {k: int(len(v)) for k, v in hl.items()},
            "bn_15m_rows": {k: int(len(v)) for k, v in bn.items()},
            "hl_funding_rows": {k: int(len(v)) for k, v in fund.items()},
        }, indent=2))
    else:
        parser.print_help()
        print("\nThis engine does not invent signals. Pass Signal objects from a strategy spec;")
        print("see README.md and tests/test_strict_backtester.py for the call pattern.")
