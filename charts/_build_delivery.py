#!/usr/bin/env python3
"""交付图表生成：只写 charts/，不改现网。"""
from __future__ import annotations

import json
import math
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
import numpy as np
import pandas as pd
from matplotlib.patches import Rectangle

warnings.filterwarnings("ignore", category=UserWarning)

ROOT = Path("/workspace/quant_overnight_lab")
AO = ROOT / "audit_outputs"
CHARTS = ROOT / "charts"
DATA = ROOT / "data"
META = CHARTS / "_build_meta"
SH = timezone(timedelta(hours=8))
DPI = 220

FONT_PATH = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
fm.fontManager.addfont(FONT_PATH)
plt.rcParams["font.family"] = "Noto Sans CJK SC"
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["figure.facecolor"] = "white"
plt.rcParams["axes.facecolor"] = "#fafafa"
plt.rcParams["axes.grid"] = True
plt.rcParams["grid.alpha"] = 0.25

CN_NAME = {
    "mr_t_snr_reclaim": "Mr.T SnR收回",
    "kyle_williams_climax_short": "Kyle高潮空",
    "patrick_till_pbd": "Patrick价值区方框",
    "bnf_25d_bias_mean_reversion": "BNF 25日乖离",
    "laoemo_midtrend_pyramid": "老恶魔中线滚仓",
    "umar_ashraf_session_reversal_short": "Umar时段反转空",
}


def load_json(p: Path):
    return json.loads(p.read_text())


def ms_to_sh(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, SH)


def coin_usdt(sym: str) -> str:
    return f"{sym.upper()}USDT"


def load_klines(tf: str, sym: str, venue: str = "binance") -> pd.DataFrame:
    if venue == "hl":
        # HL 目录用 1h/4h/15m，与币安一致
        tf_dir = {"1H": "1h", "4H": "4h"}.get(tf, tf)
        p = DATA / "hyperliquid" / "candles" / tf_dir / f"{sym.upper()}.parquet"
    else:
        p = DATA / "binance" / "klines" / tf / f"{coin_usdt(sym)}.parquet"
    if not p.exists():
        raise FileNotFoundError(str(p))
    df = pd.read_parquet(p)
    df = df.sort_values("time_open_ms").reset_index(drop=True)
    df["dt"] = pd.to_datetime(df["time_open_ms"], unit="ms", utc=True).dt.tz_convert(SH)
    return df


def load_oi(tf: str, sym: str) -> pd.DataFrame | None:
    p = DATA / "binance" / "open_interest" / tf / f"{coin_usdt(sym)}.parquet"
    if not p.exists():
        return None
    df = pd.read_parquet(p)
    df = df.sort_values("time_ms").reset_index(drop=True)
    df["dt"] = pd.to_datetime(df["time_ms"], unit="ms", utc=True).dt.tz_convert(SH)
    return df


def ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def map_4h_ema_to_tf(df_tf: pd.DataFrame, df_4h: pd.DataFrame, span: int = 20) -> pd.Series:
    h = df_4h.copy()
    h["ema"] = ema(h["close"], span)
    # only map already-closed 4H bars (time_close_ms <= current bar open) to avoid lookahead
    base = h[["time_close_ms", "ema"]].rename(columns={"time_close_ms": "t", "ema": "ema4h"})
    left = df_tf[["time_open_ms"]].rename(columns={"time_open_ms": "t"})
    merged = pd.merge_asof(left.sort_values("t"), base.sort_values("t"), on="t", direction="backward")
    return merged["ema4h"]


def reconstruct_initial_stop(tr: dict) -> tuple[float, str]:
    """Return (initial_hard_stop, note). Never invent BE path beyond what records allow."""
    entry = float(tr["entry_price"])
    stop = float(tr["stop_price"])
    tp1 = float(tr["tp1_price"])
    side = tr["side"]
    be_like = (side == "long" and stop >= entry - 1e-12) or (side == "short" and stop <= entry + 1e-12)
    if not be_like:
        return stop, "平仓记录中的 stop_price 仍为结构硬止损（未见移至开仓价）"
    # Constitution TP1 = 1.5R; trade tp1_price is that 1.5R target for these strategies
    risk = abs(tp1 - entry) / 1.5
    if risk <= 0 or not math.isfinite(risk):
        return stop, "已保本，但无法从 tp1 反推初始硬止损（risk=0）"
    init = entry - risk if side == "long" else entry + risk
    return init, (
        "平仓快照 stop_price 已等于开仓价（保本后）；"
        "红色虚线为按宪法 TP1=1.5R 从 tp1_price 反推的初始硬止损，非成交明细另存字段"
    )


def find_1h_ambush(df_1h: pd.DataFrame, tr: dict, init_stop: float) -> tuple[float, float, datetime] | None:
    """Approx 伏击圈: last opposite-color 1H close before entry that did not violate init stop."""
    entry_ms = int(tr["entry_time_ms"])
    side = tr["side"]
    sub = df_1h[df_1h["time_open_ms"] < entry_ms].tail(48)
    if sub.empty:
        return None
    for _, row in sub.iloc[::-1].iterrows():
        bull = row["close"] > row["open"]
        bear = row["close"] < row["open"]
        if side == "long" and not bear:
            continue
        if side == "short" and not bull:
            continue
        if side == "long" and row["low"] <= init_stop:
            continue
        if side == "short" and row["high"] >= init_stop:
            continue
        return float(row["low"]), float(row["high"]), row["dt"].to_pydatetime()
    return None


def previous_week_va(df_15m: pd.DataFrame, entry_ms: int) -> tuple[float, float] | None:
    """Compute previous completed UTC week VA (70%) from 15m bars."""
    entry_utc = datetime.fromtimestamp(entry_ms / 1000.0, timezone.utc)
    # Monday 00:00 UTC of current week
    weekday = entry_utc.weekday()  # Mon=0
    this_monday = datetime(entry_utc.year, entry_utc.month, entry_utc.day, tzinfo=timezone.utc) - timedelta(days=weekday)
    this_monday = this_monday.replace(hour=0, minute=0, second=0, microsecond=0)
    prev_monday = this_monday - timedelta(days=7)
    start_ms = int(prev_monday.timestamp() * 1000)
    end_ms = int(this_monday.timestamp() * 1000)
    w = df_15m[(df_15m["time_open_ms"] >= start_ms) & (df_15m["time_open_ms"] < end_ms)]
    if len(w) < 10:
        return None
    lo = float(w["low"].min())
    hi = float(w["high"].max())
    if hi <= lo:
        return None
    n_bins = 100
    edges = np.linspace(lo, hi, n_bins + 1)
    vol = np.zeros(n_bins)
    for _, r in w.iterrows():
        # distribute volume across covered bins
        i0 = int(np.searchsorted(edges, r["low"], side="right") - 1)
        i1 = int(np.searchsorted(edges, r["high"], side="right") - 1)
        i0 = max(0, min(n_bins - 1, i0))
        i1 = max(0, min(n_bins - 1, i1))
        if i1 < i0:
            i0, i1 = i1, i0
        bins = i1 - i0 + 1
        vol[i0 : i1 + 1] += float(r["volume"]) / bins
    total = vol.sum()
    if total <= 0:
        return None
    poc = int(vol.argmax())
    covered = {poc}
    cum = vol[poc]
    up, down = poc + 1, poc - 1
    while cum < 0.7 * total and (up < n_bins or down >= 0):
        up_v = vol[up] if up < n_bins else -1
        down_v = vol[down] if down >= 0 else -1
        if up_v >= down_v and up < n_bins:
            covered.add(up)
            cum += up_v
            up += 1
        elif down >= 0:
            covered.add(down)
            cum += down_v
            down -= 1
        else:
            covered.add(up)
            cum += up_v
            up += 1
    vmin = edges[min(covered)]
    vmax = edges[max(covered) + 1]
    return float(vmin), float(vmax)


def equity_from_trades(trades: list[dict]) -> pd.DataFrame:
    rows = sorted(trades, key=lambda t: (t["closed_at_ms"], t["signal_id"]))
    cum_r = 0.0
    cum_u = 0.0
    peak_r = 0.0
    peak_u = 0.0
    out = []
    for t in rows:
        cum_r += float(t["R"])
        cum_u += float(t["pnl_usd"])
        peak_r = max(peak_r, cum_r)
        peak_u = max(peak_u, cum_u)
        out.append(
            {
                "closed_at_ms": t["closed_at_ms"],
                "dt": ms_to_sh(t["closed_at_ms"]),
                "cum_R": cum_r,
                "cum_U": cum_u,
                "dd_R": cum_r - peak_r,
                "dd_U": cum_u - peak_u,
                "R": t["R"],
                "pnl_usd": t["pnl_usd"],
                "signal_id": t["signal_id"],
            }
        )
    return pd.DataFrame(out)


def plot_leaderboard(metrics: dict, curves: dict[str, pd.DataFrame], split_ms: int) -> list[str]:
    paths = []
    split_dt = ms_to_sh(split_ms)
    # colors
    colors = {
        "laoemo_midtrend_pyramid": "#d62728",
        "patrick_till_pbd": "#1f77b4",
        "mr_t_snr_reclaim": "#2ca02c",
        "umar_ashraf_session_reversal_short": "#ff7f0e",
        "kyle_williams_climax_short": "#9467bd",
        "bnf_25d_bias_mean_reversion": "#8c564b",
    }

    def draw(metric_key: str, dd_key: str, ylab1: str, ylab2: str, title: str, fname: str):
        fig, axes = plt.subplots(2, 1, figsize=(16, 10), sharex=True, gridspec_kw={"height_ratios": [2.2, 1]})
        ax, ax2 = axes
        for sid, df in curves.items():
            if df.empty:
                continue
            ax.plot(df["dt"], df[metric_key], label=f"{CN_NAME[sid]} ({sid})", color=colors.get(sid), lw=1.8)
            ax2.fill_between(df["dt"], df[dd_key], 0, color=colors.get(sid), alpha=0.18, label=CN_NAME[sid])
            ax2.plot(df["dt"], df[dd_key], color=colors.get(sid), lw=1.0, alpha=0.9)
        for a in (ax, ax2):
            a.axvline(split_dt, color="red", lw=2.2, ls="-", alpha=0.9)
        ax.annotate(
            "训练/盲测分界\n第120天\n2026-10-01 22:45 上海时间",
            xy=(split_dt, ax.get_ylim()[1] if ax.get_ylim()[1] != 0 else 1),
            xytext=(10, -30),
            textcoords="offset points",
            color="red",
            fontsize=10,
            fontweight="bold",
            bbox=dict(boxstyle="round,pad=0.3", fc="white", ec="red", alpha=0.9),
        )
        ax.set_title(title, fontsize=15, fontweight="bold")
        ax.set_ylabel(ylab1)
        ax.legend(loc="best", fontsize=9, ncol=2)
        ax2.set_ylabel(ylab2)
        ax2.set_xlabel("平仓时间（Asia/Shanghai）")
        ax2.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d", tz=SH))
        fig.autofmt_xdate()
        note = (
            "累计净值按平仓时间顺序累加已实现盈亏；红竖线=IS 120天结束/OOS 60天开始。"
            "六套均未过盲测红线，本图仅供审计对比，不可当作可上纸盘证据。"
        )
        fig.text(0.01, 0.005, note, fontsize=8, color="#444")
        out = CHARTS / fname
        fig.tight_layout(rect=[0, 0.03, 1, 1])
        fig.savefig(out, dpi=DPI)
        plt.close(fig)
        paths.append(str(out))

    draw(
        "cum_R",
        "dd_R",
        "累计净值（R）",
        "水下回撤（R，相对峰值）",
        "六套策略累计净值对比（R）与水下回撤 — 红线=训练/盲测分界",
        "00_leaderboard_cumR_underwater.png",
    )
    draw(
        "cum_U",
        "dd_U",
        "累计净值（U / USD）",
        "水下回撤（U）",
        "六套策略累计净值对比（U）与水下回撤 — 红线=训练/盲测分界",
        "00_leaderboard_cumU_underwater.png",
    )

    # also a compact 2x2 panel overview
    fig, axes = plt.subplots(2, 2, figsize=(16, 11))
    ax_r, ax_u = axes[0]
    ax_ddr, ax_ddu = axes[1]
    for sid, df in curves.items():
        if df.empty:
            continue
        c = colors.get(sid)
        lab = CN_NAME[sid]
        ax_r.plot(df["dt"], df["cum_R"], label=lab, color=c, lw=1.6)
        ax_u.plot(df["dt"], df["cum_U"], label=lab, color=c, lw=1.6)
        ax_ddr.plot(df["dt"], df["dd_R"], color=c, lw=1.2, label=lab)
        ax_ddu.plot(df["dt"], df["dd_U"], color=c, lw=1.2, label=lab)
    for ax in (ax_r, ax_u, ax_ddr, ax_ddu):
        ax.axvline(split_dt, color="red", lw=2.0)
    ax_r.set_title("累计净值 R"); ax_r.set_ylabel("R"); ax_r.legend(fontsize=8, ncol=2)
    ax_u.set_title("累计净值 U"); ax_u.set_ylabel("U")
    ax_ddr.set_title("水下回撤 R"); ax_ddr.set_ylabel("R")
    ax_ddu.set_title("水下回撤 U"); ax_ddu.set_ylabel("U")
    fig.suptitle("六套总榜四面板（红竖线=2026-10-01 22:45 上海时间 训练/盲测分界）", fontsize=14, fontweight="bold")
    fig.tight_layout(rect=[0, 0.02, 1, 0.96])
    out = CHARTS / "00_leaderboard_four_panel.png"
    fig.savefig(out, dpi=DPI)
    plt.close(fig)
    paths.append(str(out))
    return paths


def draw_candles(ax, df: pd.DataFrame, width_days: float):
    # width in days for matplotlib date axis
    w = width_days * 0.7
    for _, r in df.iterrows():
        x = mdates.date2num(r["dt"].to_pydatetime())
        up = r["close"] >= r["open"]
        color = "#26a69a" if up else "#ef5350"
        ax.plot([x, x], [r["low"], r["high"]], color=color, lw=0.8)
        bottom = min(r["open"], r["close"])
        height = abs(r["close"] - r["open"])
        if height == 0:
            height = (r["high"] - r["low"]) * 0.01 + 1e-12
        ax.add_patch(Rectangle((x - w / 2, bottom), w, height, facecolor=color, edgecolor=color, lw=0.4))


def plot_trade_scene(tr: dict, sample: str, strategy: str, outcome: str, tf: str) -> dict:
    """Draw one trade scene chart. Returns meta dict."""
    sym = tr["symbol"]
    sid = tr["signal_id"]
    short_id = sid.split("-")[-1]
    entry_ms = int(tr["entry_time_ms"])
    close_ms = int(tr["closed_at_ms"])
    entry = float(tr["entry_price"])
    tp1 = float(tr["tp1_price"])
    tp2 = float(tr["tp2_price"]) if tr.get("tp2_price") is not None else None
    side = tr["side"]
    init_stop, stop_note = reconstruct_initial_stop(tr)
    final_stop = float(tr["stop_price"])
    be_moved = (side == "long" and final_stop >= entry - 1e-12) or (side == "short" and final_stop <= entry + 1e-12)

    venue = "hl" if sample == "HL" else "binance"
    kline_src = "Hyperliquid 原生K线" if venue == "hl" else "币安 USDT-M K线"
    # load data
    missing = []
    try:
        df = load_klines(tf, sym, venue)
    except FileNotFoundError as e:
        missing.append(str(e))
        df = None
    try:
        df4 = load_klines("4h", sym, venue)
    except FileNotFoundError as e:
        missing.append(str(e))
        df4 = None
    try:
        df1h = load_klines("1h", sym, venue)
    except FileNotFoundError:
        df1h = None

    fname = f"{strategy}_{outcome}_{tf}_{sym}_{short_id}_{sample}.png"
    out_path = CHARTS / fname

    if df is None:
        fig, ax = plt.subplots(figsize=(12, 6))
        ax.text(0.5, 0.5, f"缺少 K 线数据，无法画图\n{missing}", ha="center", va="center", fontsize=14)
        ax.set_axis_off()
        fig.savefig(out_path, dpi=DPI)
        plt.close(fig)
        return {
            "path": str(out_path),
            "signal_id": sid,
            "sample": sample,
            "outcome": outcome,
            "tf": tf,
            "symbol": sym,
            "R": tr["R"],
            "entry_time_shanghai": ms_to_sh(entry_ms).isoformat(),
            "close_time_shanghai": ms_to_sh(close_ms).isoformat(),
            "missing_kline": missing,
            "be_moved": be_moved,
            "stop_note": stop_note,
            "oi_status": "未画（无K线）",
        }

    # window
    hold_ms = max(close_ms - entry_ms, 15 * 60 * 1000)
    pad_before = max(hold_ms * 0.35, (6 * 3600 * 1000 if tf == "15m" else 24 * 3600 * 1000))
    pad_after = max(hold_ms * 0.15, (2 * 3600 * 1000 if tf == "15m" else 6 * 3600 * 1000))
    # for very long holds on 15m, cap display around entry and exit with mid skip note, else full if manageable
    n_est = hold_ms / (15 * 60 * 1000 if tf == "15m" else 3600 * 1000)
    if tf == "15m" and n_est > 800:
        # show entry neighborhood + exit neighborhood
        w1 = df[(df["time_open_ms"] >= entry_ms - 48 * 3600 * 1000) & (df["time_open_ms"] <= entry_ms + 36 * 3600 * 1000)]
        w2 = df[(df["time_open_ms"] >= close_ms - 36 * 3600 * 1000) & (df["time_open_ms"] <= close_ms + 12 * 3600 * 1000)]
        view = pd.concat([w1, w2]).drop_duplicates("time_open_ms").sort_values("time_open_ms")
        long_hold_note = f"持仓过长（约 {n_est:.0f} 根15m），图为开仓邻域+平仓邻域拼接，中间省略"
    else:
        view = df[(df["time_open_ms"] >= entry_ms - pad_before) & (df["time_open_ms"] <= close_ms + pad_after)]
        long_hold_note = ""

    if view.empty:
        view = df.iloc[0:0]

    oi = None if venue == "hl" else load_oi(tf, sym)
    oi_note = ""
    oi_view = None
    if venue == "hl":
        oi_note = "HL 样本：沙盒无 Hyperliquid OI 文件，副图不画 OI（不借用币安 OI 冒充）"
    elif oi is None or oi.empty:
        oi_note = f"OI 文件缺失：binance/open_interest/{tf}/{coin_usdt(sym)}.parquet"
    else:
        if not view.empty:
            t0, t1 = int(view["time_open_ms"].iloc[0]), int(view["time_open_ms"].iloc[-1])
            oi_view = oi[(oi["time_ms"] >= t0) & (oi["time_ms"] <= t1)]
            if oi_view.empty:
                oi_note = (
                    f"本窗口无 OI 样本（币安 OI 官方约仅近 30 天；"
                    f"OI 数据起止 {ms_to_sh(int(oi['time_ms'].iloc[0]))} ~ {ms_to_sh(int(oi['time_ms'].iloc[-1]))}）"
                )
            else:
                oi_note = "副图已画 sum_open_interest（币安）"
        else:
            oi_note = "窗口为空，未画 OI"

    fig = plt.figure(figsize=(15, 10))
    gs = fig.add_gridspec(3, 1, height_ratios=[3.2, 1.0, 1.0], hspace=0.08)
    ax = fig.add_subplot(gs[0])
    axv = fig.add_subplot(gs[1], sharex=ax)
    axo = fig.add_subplot(gs[2], sharex=ax)

    if view.empty:
        ax.text(0.5, 0.5, "所选时间窗内无K线", ha="center", va="center")
    else:
        # candle width
        if len(view) >= 2:
            dt0 = view["dt"].iloc[0].to_pydatetime()
            dt1 = view["dt"].iloc[1].to_pydatetime()
            width_days = max((dt1 - dt0).total_seconds() / 86400.0, 1e-4)
        else:
            width_days = 0.01 if tf == "15m" else 0.04
        draw_candles(ax, view, width_days)

        # volume
        axv.bar(
            [mdates.date2num(x.to_pydatetime()) for x in view["dt"]],
            view["volume"],
            width=width_days * 0.8,
            color=["#26a69a" if c >= o else "#ef5350" for c, o in zip(view["close"], view["open"])],
            alpha=0.7,
        )
        axv.set_ylabel("成交量")

        # OI
        if oi_view is not None and not oi_view.empty:
            axo.plot(oi_view["dt"], oi_view["sum_open_interest"], color="#6a1b9a", lw=1.4)
            axo.set_ylabel("OI")
        else:
            axo.text(0.5, 0.5, oi_note or "OI 缺失", transform=axo.transAxes, ha="center", va="center", fontsize=9, color="#666")
            axo.set_ylabel("OI")

        # 4H EMA overlay
        if df4 is not None and not df4.empty:
            ema_mapped = map_4h_ema_to_tf(view, df4, 20)
            ax.plot(view["dt"], ema_mapped, color="#1565c0", lw=1.6, label="4H EMA20 映射（审计可视化；规格本体用枢轴方向）")

        # ambush / VA
        ambush_note = ""
        if strategy == "laoemo_midtrend_pyramid" and df1h is not None:
            amb = find_1h_ambush(df1h, tr, init_stop)
            if amb:
                lo, hi, adt = amb
                ax.axhspan(lo, hi, color="#fff59d", alpha=0.35, label=f"1H 伏击区（回撤K近似 {adt.strftime('%m-%d %H:%M')}）")
                ambush_note = f"1H伏击区用入场前最近一根未打掉初始止损的反向1H实体高低估算"
            else:
                ambush_note = "未能在入场前48根1H内定位符合条件的伏击回撤K，未画伏击区"
        elif strategy == "patrick_till_pbd":
            # need full 15m for VA week
            df15 = load_klines("15m", sym, venue)
            va = previous_week_va(df15, entry_ms)
            if va:
                val, vah = va
                ax.axhspan(val, vah, color="#bbdefb", alpha=0.28, label=f"上一UTC周价值区 VAL-VAH")
                ax.axhline(vah, color="#1976d2", ls="--", lw=1.0, alpha=0.8)
                ax.axhline(val, color="#1976d2", ls="--", lw=1.0, alpha=0.8)
                ambush_note = "成交明细未保存方框坐标；图上价值区按规格 previous_completed_utc_week + 70% VP 复算。方框/回踩边未画，避免编造"
            else:
                ambush_note = "无法复算上一UTC周价值区（窗口K线不足）"

        # levels
        ax.axhline(entry, color="#212121", lw=1.3, label=f"开仓 {entry:.6g}")
        ax.axhline(init_stop, color="#c62828", lw=1.5, ls="--" if be_moved else "-", label=f"硬止损 {init_stop:.6g}")
        if be_moved:
            ax.axhline(final_stop, color="#ef6c00", lw=1.4, ls="-", label=f"保本后止损(=开仓价) {final_stop:.6g}")
            # simple move path annotation
            x0 = mdates.date2num(ms_to_sh(entry_ms))
            x1 = mdates.date2num(ms_to_sh(close_ms))
            ax.annotate(
                "",
                xy=(x1, final_stop),
                xytext=(x0, init_stop),
                arrowprops=dict(arrowstyle="->", color="#ef6c00", lw=1.2),
            )
        ax.axhline(tp1, color="#2e7d32", lw=1.4, label=f"TP1 {tp1:.6g}")
        if tp2 is not None:
            ax.axhline(tp2, color="#66bb6a", lw=1.2, ls=":", label=f"TP2 {tp2:.6g}")

        # entry / exit markers
        entry_dt = ms_to_sh(entry_ms)
        close_dt = ms_to_sh(close_ms)
        marker = "^" if side == "long" else "v"
        ax.scatter([entry_dt], [entry], marker=marker, s=120, color="#000", zorder=5, label=f"开仓点 {side}")
        ax.scatter([close_dt], [view.iloc[(view["time_open_ms"] - close_ms).abs().argmin()]["close"] if len(view) else entry],
                   marker="x", s=80, color="#000", zorder=5, label="平仓时刻")

        ax.legend(loc="best", fontsize=8, ncol=2)

    title = (
        f"{CN_NAME.get(strategy, strategy)} | {outcome} | {tf} | {sym} {side} | "
        f"R={tr['R']:+.4f} U={tr['pnl_usd']:+.2f} | 样本={sample} | K线={kline_src}\n"
        f"signal_id={sid}"
    )
    ax.set_title(title, fontsize=11, fontweight="bold")
    ax.set_ylabel("价格")
    note = (
        f"{stop_note}。{ambush_note}。{oi_note}。"
        + (long_hold_note + "。" if long_hold_note else "")
        + "禁止把本图当作可上纸盘证据；六套均已淘汰。"
    )
    fig.text(0.01, 0.005, note, fontsize=7.5, color="#333", wrap=True)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d %H:%M", tz=SH))
    fig.autofmt_xdate()
    fig.savefig(out_path, dpi=DPI, bbox_inches="tight")
    plt.close(fig)

    return {
        "path": str(out_path),
        "signal_id": sid,
        "sample": sample,
        "outcome": outcome,
        "tf": tf,
        "symbol": sym,
        "side": side,
        "R": tr["R"],
        "pnl_usd": tr["pnl_usd"],
        "entry_time_shanghai": ms_to_sh(entry_ms).isoformat(),
        "close_time_shanghai": ms_to_sh(close_ms).isoformat(),
        "entry_price": entry,
        "final_stop": final_stop,
        "initial_stop_used": init_stop,
        "tp1": tp1,
        "tp2": tp2,
        "be_moved": be_moved,
        "stop_note": stop_note,
        "oi_status": oi_note,
        "missing_kline": missing,
        "long_hold_note": long_hold_note,
    }


def near_dup(a: dict, b: dict) -> bool:
    return (
        a["symbol"] == b["symbol"]
        and a["side"] == b["side"]
        and abs(a["entry_time_ms"] - b["entry_time_ms"]) <= 60_000
        and abs(a["closed_at_ms"] - b["closed_at_ms"]) <= 60_000
        and abs(float(a["R"]) - float(b["R"])) < 0.05
    )


def select_trades(strategy: str) -> tuple[list[tuple[dict, str]], list[tuple[dict, str]], dict]:
    """Return (wins, losses, info) each item (trade, sample)."""
    is_src = None
    metrics = load_json(ROOT / "04_audit_metrics.json")
    is_src_rel = metrics["strategies"][strategy]["is_source_file"]
    is_trades = load_json(ROOT / is_src_rel.replace(".json", "_trades.json") if not is_src_rel.endswith("_trades.json") else ROOT / is_src_rel)
    # path like audit_outputs/is2_xxx.json
    is_path = ROOT / is_src_rel
    is_trades = load_json(Path(str(is_path).replace(".json", "_trades.json")))
    oos = load_json(AO / f"oos_{strategy}_trades.json")
    hl_path = AO / f"hl_{strategy}_trades.json"
    hl = load_json(hl_path) if hl_path.exists() else []

    pool = []
    for t in oos:
        pool.append((t, "OOS"))
    for t in is_trades:
        pool.append((t, "IS"))
    for t in hl:
        pool.append((t, "HL"))

    # Prefer OOS over HL/IS when near-duplicate; keep first by priority
    priority = {"OOS": 0, "IS": 1, "HL": 2}
    pool_sorted = sorted(pool, key=lambda x: (priority[x[1]], -x[0]["closed_at_ms"]))
    uniq = []
    for t, samp in pool_sorted:
        if any(near_dup(t, u[0]) for u in uniq):
            continue
        uniq.append((t, samp))

    # Now select most recent wins/losses by close time
    wins_all = sorted([(t, s) for t, s in uniq if float(t["R"]) > 0], key=lambda x: x[0]["closed_at_ms"], reverse=True)
    losses_all = sorted([(t, s) for t, s in uniq if float(t["R"]) < 0], key=lambda x: x[0]["closed_at_ms"], reverse=True)

    # For patrick with plenty OOS, prefer OOS-only recent
    if strategy == "patrick_till_pbd":
        wins = [(t, s) for t, s in wins_all if s == "OOS"][:5]
        losses = [(t, s) for t, s in losses_all if s == "OOS"][:5]
    else:
        wins = wins_all[:5]
        losses = losses_all[:5]

    info = {
        "strategy": strategy,
        "is_source_trades": str(Path(str(is_path).replace(".json", "_trades.json"))),
        "oos_n": len(oos),
        "is_n": len(is_trades),
        "hl_n": len(hl),
        "wins_available_unique": len(wins_all),
        "losses_available_unique": len(losses_all),
        "wins_selected": len(wins),
        "losses_selected": len(losses),
        "wins_shortfall": max(0, 5 - len(wins)),
        "losses_shortfall": max(0, 5 - len(losses)),
    }
    return wins, losses, info


def main():
    META.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    metrics = load_json(ROOT / "04_audit_metrics.json")
    split_ms = int(metrics["split"]["is_end_open_ms"])

    curves = {}
    for sid, s in metrics["strategies"].items():
        is_path = ROOT / s["is_source_file"]
        is_trades = load_json(Path(str(is_path).replace(".json", "_trades.json")))
        oos = load_json(AO / f"oos_{sid}_trades.json")
        # tag for safety; equity uses both in close-time order
        all_tr = list(is_trades) + list(oos)
        curves[sid] = equity_from_trades(all_tr)
        # sanity vs metrics sum
        assert abs(curves[sid]["cum_R"].iloc[-1] - (s["IS"]["metrics"]["sum_R"] + s["OOS"]["metrics"]["sum_R"])) < 1e-6

    leaderboard_paths = plot_leaderboard(metrics, curves, split_ms)

    scene_meta = {"leaderboard": leaderboard_paths, "selections": {}, "scenes": []}
    for strategy in ["laoemo_midtrend_pyramid", "patrick_till_pbd"]:
        wins, losses, info = select_trades(strategy)
        scene_meta["selections"][strategy] = {
            "info": info,
            "wins": [
                {
                    "signal_id": t["signal_id"],
                    "sample": s,
                    "R": t["R"],
                    "symbol": t["symbol"],
                    "entry_time_shanghai": ms_to_sh(t["entry_time_ms"]).isoformat(),
                    "close_time_shanghai": ms_to_sh(t["closed_at_ms"]).isoformat(),
                }
                for t, s in wins
            ],
            "losses": [
                {
                    "signal_id": t["signal_id"],
                    "sample": s,
                    "R": t["R"],
                    "symbol": t["symbol"],
                    "entry_time_shanghai": ms_to_sh(t["entry_time_ms"]).isoformat(),
                    "close_time_shanghai": ms_to_sh(t["closed_at_ms"]).isoformat(),
                }
                for t, s in losses
            ],
        }
        for outcome, pairs in [("win", wins), ("loss", losses)]:
            for tr, sample in pairs:
                for tf in ["15m", "1h"]:
                    meta = plot_trade_scene(tr, sample, strategy, outcome, tf)
                    scene_meta["scenes"].append(meta)
                    print("wrote", meta["path"])

    (META / "scene_index.json").write_text(json.dumps(scene_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print("DONE leaderboard", len(leaderboard_paths), "scenes", len(scene_meta["scenes"]))


if __name__ == "__main__":
    main()
