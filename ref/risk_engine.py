"""独立风控经理引擎：HyperGrok 压力止损仓位算式 + 子晗 9 条个人交易红线 + 跨策略同向暴露否决.

任何 AI / JEV 评分都不能绕过本模块的一票否决权。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from .config import effective_perp_limits, is_paper_tag_not_block, load_risk_limits, now_utc_iso
from .models import ProposalRequest

CORRELATED_MAJORS = {"BTC", "ETH", "SOL", "HYPE", "SUI", "XRP", "DOGE", "LINK", "AAVE"}


def classify_budget_bucket(venue: str, strategy_leg: str) -> str:
    """将交易归类到三大独立预算池：onchain_meme / tg / radar."""
    v = str(venue or "").strip().lower()
    leg = str(strategy_leg or "").strip().lower()
    if v == "onchain_meme" or leg == "spider_onchain":
        return "onchain_meme"
    if leg == "tg":
        return "tg"
    return "radar"


def classify_account_id(venue: str, strategy_leg: str, chain: str = "") -> str:
    """将交易归类到三大独立现金子账户：onchain_meme / tg / radar（全链上共用同一 onchain_meme 池）."""
    return classify_budget_bucket(venue, strategy_leg)


def floor_to_decimals(value: float, decimals: int) -> float:
    if decimals <= 0:
        return float(math.floor(value))
    factor = 10 ** decimals
    return math.floor(value * factor + 1e-12) / factor


def evaluate_proposal_risk(
    req: ProposalRequest,
    account: Dict[str, Any],
    limits_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = limits_cfg or load_risk_limits()
    perp_cfg = effective_perp_limits(cfg)
    nine_cfg = cfg.get("personal_nine_rules", {})

    tag_mode = is_paper_tag_not_block(cfg)
    failed_gates: List[str] = []
    warning_tags: List[str] = []
    symbol = req.symbol.upper().strip()
    raw_eq = account.get("current_equity_usd")
    equity = float(raw_eq if raw_eq is not None else (account.get("equity_usd") or 0.0))
    free_margin = float(account.get("free_margin_usd") or 0.0)
    daily_pnl = float(account.get("daily_realized_pnl_usd") or 0.0)
    open_risk = float(account.get("open_risk_usd") or 0.0)
    open_positions: List[Dict[str, Any]] = account.get("open_positions") or []
    req_bucket = classify_budget_bucket(req.venue, req.strategy_leg)
    req_account_id = classify_account_id(req.venue, req.strategy_leg, req.chain)
    sub_accounts = account.get("sub_accounts")
    sub_acct = sub_accounts.get(req_account_id) if isinstance(sub_accounts, dict) else None
    has_sub_acct = isinstance(sub_acct, dict)
    sub_free_margin = free_margin
    sub_risk_locked = False
    sub_risk_lock_reason = ""
    if has_sub_acct:
        if sub_acct.get("equity_usd") is not None:
            equity = float(sub_acct["equity_usd"])
        if sub_acct.get("free_margin_usd") is not None:
            sub_free_margin = float(sub_acct["free_margin_usd"])
        if sub_acct.get("daily_realized_pnl_usd") is not None:
            daily_pnl = float(sub_acct["daily_realized_pnl_usd"])
        sub_risk_locked = bool(sub_acct.get("risk_locked"))
        sub_risk_lock_reason = str(sub_acct.get("risk_lock_reason") or "")
    bucket_positions = [
        p
        for p in open_positions
        if classify_budget_bucket(str(p.get("venue") or ""), str(p.get("strategy_leg") or "")) == req_bucket
    ]
    if open_positions:
        bucket_open_risk = sum(float(p.get("risk_budget_usd") or 0.0) for p in bucket_positions)
    elif isinstance(account.get("open_risk_by_bucket"), dict) and req_bucket in account["open_risk_by_bucket"]:
        bucket_open_risk = float(account["open_risk_by_bucket"][req_bucket] or 0.0)
    else:
        bucket_open_risk = open_risk
    net_worth = float(cfg.get("reference_total_net_worth_usd") or max(equity, 10000.0))

    # Gate 0: 账户风险锁与日内停损（2% 日停损仅约束永续合约腿；链上 Meme 使用独立预算不受合约日损连坐）
    if account.get("risk_locked"):
        failed_gates.append(f"risk_lock: 风险锁已激活 ({account.get('risk_lock_reason') or '人工锁定'})")
    elif has_sub_acct and sub_risk_locked:
        failed_gates.append(f"risk_lock: {req_account_id} 子账户风险锁已激活 ({sub_risk_lock_reason or '人工锁定'})")

    if req_bucket != "onchain_meme":
        daily_stop_pct = float(perp_cfg.get("daily_loss_stop_pct", 0.02))
        daily_stop_usd = -abs(equity * daily_stop_pct)
        if daily_pnl <= daily_stop_usd and equity > 0:
            failed_gates.append(
                f"daily_loss_stop: 当日已实现盈亏 ${daily_pnl:.2f} 触及日停损线 ${daily_stop_usd:.2f} ({daily_stop_pct*100:.1f}%)"
            )

    # Gate 1: 个人交易规则第 6 条 — 强制一句话买入理由与明确认错止损位
    if nine_cfg.get("rule_6_require_one_line_reason_and_invalidation", True):
        if len(req.thesis_one_liner.strip()) < 4:
            failed_gates.append("rule_6_thesis_missing: 违反个人规则#6（每笔买入必须写明一句话理由与失效条件）")

    # Gate 2: 止损方向合法性核验
    if req.side == "long" and req.stop_price >= req.entry_price:
        failed_gates.append(f"invalid_stop: 多单止损价 ({req.stop_price}) 必须严格低于入场价 ({req.entry_price})")
    elif req.side == "short" and req.stop_price <= req.entry_price:
        failed_gates.append(f"invalid_stop: 空单止损价 ({req.stop_price}) 必须严格高于入场价 ({req.entry_price})")

    # Gate 3: 市场白名单与杠杆上限（注：strategy_leg == "tg" 允许全币种跟单，不锁主流币白名单）
    if req.venue == "hyperliquid_perp" and req.strategy_leg != "tg":
        allowed = {m.upper() for m in perp_cfg.get("allowed_markets", [])}
        if allowed and symbol not in allowed:
            failed_gates.append(f"market_not_allowed: {symbol} 不在允许交易标的清单 {sorted(allowed)} 中")
    desk_max_lev = int(perp_cfg.get("max_leverage_per_market", 10))
    effective_max_lev = min(desk_max_lev, int(req.market_max_leverage))
    if req.requested_leverage > effective_max_lev:
        failed_gates.append(
            f"max_leverage: 请求杠杆 {req.requested_leverage}x 超过允许上限 {effective_max_lev}x"
        )
    if req.venue == "onchain_meme" and req.side == "short":
        failed_gates.append("meme_no_short: 链上 Meme 现货/模拟仅支持做多，不支持裸空")
    if req.strategy_leg == "radar" and req.side == "short":
        if tag_mode:
            warning_tags.append("经系统分析为逆势试空单")
        else:
            failed_gates.append(
                "radar_no_countertrend_short: 历史复盘摸顶做空为负期望（胜率38%/强信号0%），radar 腿严禁生成做空单"
            )

    # Gate 4: 同桶持仓笔数与同桶相关性检查 + 个人规则第 4 条（不追高加仓、亏超50%不补仓）
    req_addr_lc = str(req.address or "").strip().lower()
    existing_same = [
        p
        for p in bucket_positions
        if p["symbol"].upper() == symbol
        or (
            req.venue == "onchain_meme"
            and req_addr_lc
            and str(p.get("address") or "").strip().lower() == req_addr_lc
        )
    ]
    if req_bucket != "onchain_meme" and not existing_same and len(bucket_positions) >= int(perp_cfg.get("max_open_positions", 3)):
        failed_gates.append(
            f"max_open_positions: 当前 {req_bucket} 持仓 {len(bucket_positions)} 笔已达上限 {int(perp_cfg.get('max_open_positions', 3))} 笔"
        )

    for pos in existing_same:
        first_px = float(pos.get("first_entry_price") or pos["entry_price"])
        chase_mult = float(nine_cfg.get("rule_4_no_chase_above_first_entry_multiple", 2.0))
        dd_floor = float(nine_cfg.get("rule_4_no_average_down_below_drawdown_pct", -0.50))
        if pos["side"] == "long" and first_px > 0:
            ratio = req.entry_price / first_px
            drawdown = (req.entry_price - first_px) / first_px
            if ratio >= chase_mult:
                failed_gates.append(
                    f"rule_4_no_chase: 违反个人规则#4（现价已达首买价 {first_px} 的 {ratio:.2f} 倍 >= {chase_mult:.1f} 倍，禁止追高加仓）"
                )
            if drawdown <= dd_floor:
                failed_gates.append(
                    f"rule_4_no_avg_down: 违反个人规则#4（相对首买价回撤 {drawdown*100:.1f}% <= {dd_floor*100:.0f}%，禁止亏损补仓）"
                )

    if symbol in CORRELATED_MAJORS:
        same_side_majors = [
            p for p in bucket_positions if p["symbol"].upper() in CORRELATED_MAJORS and p["side"] == req.side and p["symbol"].upper() != symbol
        ]
        max_corr = int(perp_cfg.get("max_correlated_same_side", 2))
        if len(same_side_majors) >= max_corr:
            names = ",".join(p["symbol"] for p in same_side_majors)
            failed_gates.append(
                f"correlated_exposure: 同向主流币 ({req.side}) 已有 {len(same_side_majors)} 笔 [{names}]，达到相关性上限 {max_corr}"
            )
        elif tag_mode and len(same_side_majors) >= 2:
            warning_tags.append(f"同向主流币集中({len(same_side_majors)+1}笔)")

    # HyperGrok 压力止损仓位算式（支持按净值固定百分比以损定仓 + 可选固定美元封顶开关）
    max_risk_pct = float(perp_cfg.get("max_risk_per_trade_pct", 0.01))
    max_risk_cap = float(perp_cfg.get("max_risk_per_trade_usd_cap", 100.0))
    req_chain_lc = str(req.chain or "").strip().lower()
    is_rh_meme = req.venue == "onchain_meme" and req_chain_lc == "robinhood"
    is_ely_meme = req.venue == "onchain_meme" and req_chain_lc == "elysium"
    tg_enforce_cap = bool(perp_cfg.get("tg_enforce_usd_cap", False))
    mcap_sizing_on = bool(
        perp_cfg.get("onchain_mcap_sizing_enabled")
        if "onchain_mcap_sizing_enabled" in perp_cfg
        else cfg.get("onchain_mcap_sizing_enabled", True)
    )
    mcap_max_notional = 0.0
    if mcap_sizing_on:
        raw_tiers = perp_cfg.get("onchain_mcap_tiers") or cfg.get("onchain_mcap_tiers") or []
        if isinstance(raw_tiers, list) and raw_tiers:
            mcap_max_notional = max(float(t.get("notional_usd") or 0.0) for t in raw_tiers if isinstance(t, dict))
        mcap_max_notional = max(mcap_max_notional, 300.0)
    if req.strategy_leg == "tg":
        tg_risk_pct = float(perp_cfg.get("tg_risk_per_trade_pct", 0.025))
        tg_usd_cap = float(perp_cfg.get("tg_max_risk_per_trade_usd_cap", 250.0))
        risk_budget_usd = equity * tg_risk_pct
        if tg_enforce_cap:
            risk_budget_usd = min(risk_budget_usd, tg_usd_cap)
        single_logic_cap = tg_usd_cap if tg_enforce_cap else max(max_risk_cap, risk_budget_usd)
    elif is_rh_meme and (mcap_sizing_on or bool(perp_cfg.get("robinhood_dynamic_sizing_enabled", True))):
        rh_deep_notional = max(float(perp_cfg.get("robinhood_deep_pool_notional_usd", 300.0)), mcap_max_notional)
        rh_cap = max(max_risk_cap, round(rh_deep_notional * 0.60, 2))
        risk_budget_usd = rh_cap
        single_logic_cap = rh_cap
    elif is_ely_meme and (mcap_sizing_on or bool(perp_cfg.get("elysium_dynamic_sizing_enabled", True))):
        ely_deep_notional = max(float(perp_cfg.get("elysium_deep_pool_notional_usd", 200.0)), mcap_max_notional)
        ely_cap = max(max_risk_cap, round(ely_deep_notional * 0.60, 2))
        risk_budget_usd = ely_cap
        single_logic_cap = ely_cap
    else:
        risk_budget_usd = min(equity * max_risk_pct, max_risk_cap)
        single_logic_cap = max_risk_cap

    if req.requested_risk_usd is not None:
        risk_budget_usd = min(risk_budget_usd, req.requested_risk_usd)
    slip_bps = float(perp_cfg.get("default_stop_slippage_bps", 10.0))
    if req.venue == "onchain_meme":
        slip_bps = max(slip_bps, 150.0)
    fee_rate = float(perp_cfg.get("taker_fee_bps", 4.5)) / 10000.0
    if req.venue == "onchain_meme":
        fee_rate = max(fee_rate, 0.003)

    stop_slip = req.entry_price * (slip_bps / 10000.0)
    stressed_stop_fill = (req.stop_price - stop_slip) if req.side == "long" else (req.stop_price + stop_slip)
    stressed_stop_fill = max(1e-12, stressed_stop_fill)

    fees_per_unit = (req.entry_price + stressed_stop_fill) * fee_rate
    stressed_distance = abs(req.entry_price - stressed_stop_fill) + fees_per_unit

    lev = 1 if req.venue == "onchain_meme" else max(1, req.requested_leverage)
    # 逐仓防提前强平校验：防止高杠杆下止损未触及即提前爆仓
    if req.venue == "hyperliquid_perp" and lev > 1 and req.entry_price > 0:
        stressed_pct = stressed_distance / req.entry_price
        liq_threshold = 0.90 / lev
        if stressed_pct >= liq_threshold:
            failed_gates.append(
                f"premature_liquidation_risk: 止损距离含滑点费用 {stressed_pct*100:.2f}% >= {lev}x 逐仓提前强平警戒线 {liq_threshold*100:.2f}%"
            )

    raw_size = (risk_budget_usd / stressed_distance) if stressed_distance > 0 else 0.0
    if req.requested_notional_usd is not None and req.entry_price > 0:
        capped_by_req = req.requested_notional_usd / req.entry_price
        raw_size = min(raw_size, capped_by_req)

    # 链上 Meme 额外受个人规则 #1 (总 Meme <= 10%) 和 #2 (单币 <= 2%，首买 <= 1%) 约束
    min_notional = float(perp_cfg.get("min_order_notional_usd", 10.0))
    if req.venue == "onchain_meme":
        single_cap_pct = (
            float(nine_cfg.get("rule_2_single_meme_max_pct_of_net_worth", 0.02))
            if existing_same
            else float(nine_cfg.get("rule_2_single_meme_initial_max_pct_of_net_worth", 0.01))
        )
        single_max_usd = net_worth * single_cap_pct
        existing_coin_usd = sum(p["mark_price"] * p["remaining_size_units"] for p in existing_same)
        rem_coin_budget = max(0.0, single_max_usd - existing_coin_usd)
        if rem_coin_budget <= 1e-6 or (req.requested_notional_usd and req.requested_notional_usd > rem_coin_budget + 1e-6):
            req_amt_str = f"请求金额 ${req.requested_notional_usd:.2f}" if req.requested_notional_usd else "新增仓位"
            failed_gates.append(
                f"rule_2_meme_single_cap: 违反个人规则#2（{req_amt_str} 超过该 Meme 允许上限剩余额度 ${rem_coin_budget:.2f}）"
            )
        raw_size = min(raw_size, rem_coin_budget / req.entry_price)

        meme_total_cap = net_worth * float(nine_cfg.get("rule_1_meme_total_cap_pct_of_net_worth", 0.10))
        curr_meme_total = float(account.get("meme_open_notional_usd") or 0.0)
        rem_total_meme = max(0.0, meme_total_cap - curr_meme_total)
        if rem_total_meme <= 1e-6 or rem_total_meme < min_notional:
            failed_gates.append(
                f"rule_1_meme_total_cap: 违反个人规则#1（当前链上 Meme 总敞口 ${curr_meme_total:.2f} 已达总资产10%上限 ${meme_total_cap:.2f}）"
            )
        raw_size = min(raw_size, rem_total_meme / req.entry_price)

    size_units = floor_to_decimals(max(0.0, raw_size), req.sz_decimals)
    notional_usd = round(size_units * req.entry_price, 4)
    actual_risk_usd = round(size_units * stressed_distance, 4)
    estimated_fees_usd = round(size_units * fees_per_unit, 4)
    margin_required_usd = round(notional_usd / lev, 4)

    if notional_usd < min_notional:
        failed_gates.append(
            f"min_order_notional: 计算后名义仓位 ${notional_usd:.2f} 低于最小下单门槛 ${min_notional:.2f}"
        )

    # 总敞口风险上限（按策略预算池独立核算；链上 Meme 仅受个人规则 #1/#2 约束）
    max_total_pct = float(perp_cfg.get("max_total_open_risk_pct", 0.062))
    max_portfolio_usd = float(perp_cfg.get("max_portfolio_open_risk_usd", 620.0))
    if req.strategy_leg == "tg" and not tg_enforce_cap:
        max_total_risk_usd = equity * max_total_pct
    else:
        max_total_risk_usd = min(equity * max_total_pct, max_portfolio_usd)
    if req_bucket != "onchain_meme" and bucket_open_risk + actual_risk_usd > max_total_risk_usd + 1e-6:
        failed_gates.append(
            f"max_total_open_risk: 新增后 {req_bucket} 组合在险资金 ${bucket_open_risk + actual_risk_usd:.2f} 超过上限 ${max_total_risk_usd:.2f}"
        )

    # 同向非 Meme 在险资金硬顶（仅当配置 > 0 时按同桶仓位核验）
    max_same_side_hard = float(perp_cfg.get("max_same_side_risk_usd_hard_cap", 0.0) or 0.0)
    if max_same_side_hard > 0 and req_bucket != "onchain_meme":
        eff_same_side_cap = (
            max(max_same_side_hard, max_total_risk_usd)
            if (req.strategy_leg == "tg" and not tg_enforce_cap)
            else max_same_side_hard
        )
        same_side_risk = sum(
            float(p.get("risk_budget_usd") or 0.0)
            for p in bucket_positions
            if str(p.get("side") or "").lower() == req.side and str(p.get("venue") or "") != "onchain_meme"
        )
        if same_side_risk + actual_risk_usd > eff_same_side_cap + 1e-6:
            failed_gates.append(
                f"same_side_risk_hard_cap: 同向 ({req.side}) 在险资金 ${same_side_risk + actual_risk_usd:.2f} 超过硬顶 ${eff_same_side_cap:.2f}"
            )

    # 同币种同方向 2% 邻近止损桶归并检查（单逻辑合计严禁超过单笔上限）
    bucket_pct = float(perp_cfg.get("same_logic_stop_bucket_pct", 0.02))
    same_logic_risk = 0.0
    for pos in existing_same:
        if pos["side"] == req.side and float(pos.get("stop_price") or 0) > 0:
            p_stop = float(pos["stop_price"])
            if abs(p_stop - req.stop_price) / max(p_stop, req.stop_price) <= bucket_pct:
                same_logic_risk += float(pos.get("risk_budget_usd") or 0.0)
    if same_logic_risk > 0 and same_logic_risk + actual_risk_usd > single_logic_cap + 1e-6:
        failed_gates.append(
            f"same_logic_risk_cap: 同币同向 2% 邻近止损逻辑合计在险 ${same_logic_risk + actual_risk_usd:.2f} 超过单逻辑上限 ${single_logic_cap:.0f}"
        )

    # 双腿差异化净 R:R 核算（radar 严格要求扣费后净 R:R >= 2.0；tg 免 2:1 门槛但若设目标必须正期望）
    tp_ref = req.tp1_price or req.take_profit_price
    net_rr: Optional[float] = None
    if tp_ref is not None and tp_ref > 0 and stressed_distance > 0:
        entry_slip = req.entry_price * (min(slip_bps, 20.0) / 10000.0 if req.venue != "onchain_meme" else 0.003)
        raw_reward = (tp_ref - req.entry_price) if req.side == "long" else (req.entry_price - tp_ref)
        tp_fees = (req.entry_price + tp_ref) * fee_rate + entry_slip
        net_reward = raw_reward - tp_fees
        net_rr = round(net_reward / stressed_distance, 2)
        if req.strategy_leg == "radar":
            min_rr = float(perp_cfg.get("radar_min_net_rr", 2.0))
            if net_rr < min_rr:
                if tag_mode and net_reward > 0:
                    warning_tags.append(f"盈亏比偏低({net_rr:.2f}倍)")
                else:
                    failed_gates.append(
                        f"radar_min_net_rr: 主流币启动前夜(radar)扣费滑点后净 R:R={net_rr:.2f} < 门槛 {min_rr:.1f}"
                    )
        elif req.strategy_leg == "tg" and net_reward <= 0:
            failed_gates.append(f"tg_negative_net_reward: 电报跟单目标 {tp_ref} 扣费滑点后净预期为负 ({net_rr:.2f}R)")
    elif req.strategy_leg == "radar":
        failed_gates.append("radar_missing_tp: 主流币启动前夜(radar)必须提供 TP1 目标位以核验 >= 2.0 净 R:R")

    # 保证金与独立预算校验（优先使用分腿独立现金子账户；无 sub_accounts 时平滑回退到旧扁平账本）
    if req_bucket == "onchain_meme":
        meme_budget_cap = float(
            nine_cfg.get("rule_5_monthly_onchain_budget_usd")
            or (net_worth * float(nine_cfg.get("rule_1_meme_total_cap_pct_of_net_worth", 0.10)))
        )
        meme_open_margin = float(
            ((account.get("budget_buckets") or {}).get("onchain_meme") or {}).get("margin_used_usd")
            or account.get("meme_open_notional_usd")
            or 0.0
        )
        meme_free_budget = max(0.0, meme_budget_cap - meme_open_margin)
        eff_onchain_free = min(meme_free_budget, max(0.0, sub_free_margin)) if has_sub_acct else meme_free_budget
        if margin_required_usd > eff_onchain_free:
            failed_gates.append(
                f"insufficient_free_margin: 链上独立预算所需 ${margin_required_usd:.2f} 超过可用独立额度 ${eff_onchain_free:.2f} (上限 ${meme_budget_cap:.0f})"
            )
    else:
        if has_sub_acct:
            eff_free_margin = max(0.0, sub_free_margin)
        else:
            eff_free_margin = (
                float(account["perp_free_margin_usd"])
                if account.get("perp_free_margin_usd") is not None
                else free_margin
            )
        if margin_required_usd > eff_free_margin * 0.90:
            failed_gates.append(
                f"insufficient_free_margin: 所需保证金 ${margin_required_usd:.2f} 超过可用安全保证金 ${eff_free_margin * 0.90:.2f}"
            )

    status = "PASS" if not failed_gates else "REJECT"
    return {
        "status": status,
        "budget_bucket": req_bucket,
        "account_id": req_account_id,
        "evaluated_at_utc": now_utc_iso(),
        "failed_gates": failed_gates,
        "warning_tags": warning_tags,
        "size_units": size_units,
        "notional_usd": round(notional_usd, 2),
        "risk_budget_usd": round(actual_risk_usd, 2),
        "max_allowed_risk_usd": round(risk_budget_usd, 2),
        "stressed_stop_fill": round(stressed_stop_fill, 6),
        "stressed_distance": round(stressed_distance, 6),
        "estimated_fees_usd": estimated_fees_usd,
        "margin_required_usd": round(margin_required_usd, 2),
        "effective_leverage": lev,
        "net_rr": net_rr,
        "formula_trace": (
            f"risk_budget=${risk_budget_usd:.2f} | stop_fill={stressed_stop_fill:.6g} "
            f"(slip {slip_bps:.0f}bps) | fees/u={fees_per_unit:.6g} | "
            f"stressed_dist={stressed_distance:.6g} -> size={size_units} ({symbol})"
        ),
    }


def tg_completion_band(entry, stop, target, side, limits):
    """Intersect the original ±0.6% market band with the net TP1 reward/risk bound.

    The input interval is expressed in slipped fill prices. Charge taker fees on
    both legs, 2.5 bps on the TP exit, and stress the stop by the configured
    fraction of the entry, matching the ticket sizing calculation.
    """
    cfg = limits["perp_desk_limits"]
    ratio = float(cfg.get("tg_min_tp1_rr", 0.85))
    fee = max(0.00045, float(cfg.get("taker_fee_bps", 4.5)) / 10000)
    stress = max(0.00025, float(cfg.get("default_stop_slippage_bps", 10)) / 10000)
    low, high = entry * 0.994, entry * 1.006
    if side == "long":
        tp_fill = target * (1 - 0.00025)
        cap = (tp_fill + ratio * stop) * (1-fee) / ((1+ratio)*(1+fee) + ratio*stress*(1-fee))
        high = min(high, cap)
    else:
        tp_fill = target * (1 + 0.00025)
        floor = (tp_fill + ratio * stop) * (1+fee) / ((1+ratio)*(1-fee) - ratio*stress*(1+fee))
        low = max(low, floor)
    return low, high
