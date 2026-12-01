"""模拟交易台执行与生命周期管理（Ticket -> Approval -> Fill -> Mark-to-Market -> Close -> Review）."""
from __future__ import annotations

import json
import math
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from .config import (
    TZ_UTC,
    is_paper_tag_not_block,
    load_risk_limits,
    now_shanghai_iso,
    now_utc_iso,
    select_onchain_mcap_tier,
)
from .connectors.quorum_bridge import (
    _true_origin_exit_ratio,
    elysium_paper_quote_issue,
    elysium_quote_cost_issue,
    extract_reusable_upstream_qsim,
    fetch_quorum_quote_sim,
    is_clean_public_qsim,
    is_confirmed_hook_whitelist_block,
    is_second_wave_shadow_locked,
    is_whitelisted_router_restricted,
)
from .db import SpiderLedgerDB
from .models import PositionCloseRequest, PositionManageRequest, ProposalRequest, TicketApproveRequest
from .notifier import emit_alert
from .reviewer import create_post_trade_review
from .risk_engine import classify_account_id, evaluate_proposal_risk


def paper_entry_price(venue: str, side: str, mid_price: float) -> float:
    slippage = 0.0015 if venue == "onchain_meme" else 0.00025
    return mid_price * (1.0 + slippage if side == "long" else 1.0 - slippage)


def instrument_key(instrument: Dict[str, Any]) -> str:
    if instrument["venue"] == "onchain_meme":
        address = str(instrument.get("address") or "")
        address = address.lower() if address.lower().startswith("0x") else address
        return f"chain:{instrument['chain'].lower()}:{address}"
    return f"perp:{instrument['symbol'].upper()}"


def onchain_extract_multiple(chain: Optional[str], limits_cfg: Optional[Dict[str, Any]] = None) -> float:
    """Robinhood / Elysium 链读取各自 extract_principal_multiple（Robinhood 2.08x，Elysium 2.0x），其他链保持 2.0x."""
    norm_ch = str(chain or "").strip().lower()
    if norm_ch in ("robinhood", "elysium"):
        cfg = limits_cfg if limits_cfg is not None else load_risk_limits()
        perp_cfg = cfg.get("perp_desk_limits") or {}
        key = "elysium_extract_principal_multiple" if norm_ch == "elysium" else "robinhood_extract_principal_multiple"
        default_mult = 2.0 if norm_ch == "elysium" else 2.08
        return float(perp_cfg.get(key, default_mult))
    return 2.0


def elysium_stop_multiplier(limits_cfg: Optional[Dict[str, Any]] = None) -> float:
    cfg = limits_cfg if limits_cfg is not None else load_risk_limits()
    perp_cfg = cfg.get("perp_desk_limits") or {}
    stop_pct = float(perp_cfg.get("elysium_stop_loss_pct", 40.0))
    return max(0.01, 1.0 - stop_pct / 100.0)


def _is_sim_whitelisted_router_restricted(sim: Any) -> bool:
    """判断 quote_sim / pricing 回执是否命中第三方白名单限售路由或 hook_limited."""
    if not isinstance(sim, dict):
        return is_whitelisted_router_restricted(sim)
    if bool(sim.get("whitelisted_router_only")) or sim.get("hook_limited") is True:
        return True
    for key in ("router_used", "router_mount", "quoter_mount"):
        if is_whitelisted_router_restricted(sim.get(key)):
            return True
    return False


class PaperTradingDesk:
    def __init__(self, db: SpiderLedgerDB, *, isolated: bool = False) -> None:
        self.db = db
        self.isolated = isolated
        self.emit_alert = (lambda *args, **kwargs: None) if isolated else emit_alert

    def check_elysium_entry_limits(
        self,
        address: str,
        *,
        now_utc: Optional[datetime] = None,
        cfg: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Enforce Elysium optional max open positions (<= 0 disables cap) and 24h per-token reentry cooldown (no averaging down)."""
        if self.isolated:
            return None
        limits_cfg = cfg if cfg is not None else load_risk_limits()
        perp_cfg = limits_cfg.get("perp_desk_limits") or {}
        max_open = int(perp_cfg.get("elysium_max_open_positions", 0))
        cooldown_hours = float(perp_cfg.get("elysium_reentry_cooldown_hours", 24.0))
        ref_now = now_utc or datetime.now(TZ_UTC)
        addr_lc = str(address or "").strip().lower()
        with self.db._lock, self.db._connect() as conn:
            open_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM positions WHERE status = 'open' AND venue = 'onchain_meme' AND lower(chain) = 'elysium'"
                ).fetchone()[0]
            )
            if max_open > 0 and open_cnt >= max_open:
                return f"Elysium 已有 {open_cnt} 个在途持仓，达到上限 {max_open}"
            if addr_lc:
                rows = conn.execute(
                    """
                    SELECT status, opened_at_utc FROM positions
                    WHERE venue = 'onchain_meme' AND lower(chain) = 'elysium' AND lower(address) = ?
                    ORDER BY opened_at_utc DESC
                    """,
                    (addr_lc,),
                ).fetchall()
                for row in rows:
                    if str(row["status"]) == "open":
                        return "Elysium 同一代币已有在途持仓（不加仓、不补仓）"
                    try:
                        opened_dt = datetime.fromisoformat(str(row["opened_at_utc"]).replace("Z", "+00:00"))
                        if opened_dt.tzinfo is None:
                            opened_dt = opened_dt.replace(tzinfo=TZ_UTC)
                        if (ref_now - opened_dt).total_seconds() < cooldown_hours * 3600.0:
                            return f"Elysium {cooldown_hours:g} 小时内已经进过这个币（不加仓、不补仓）"
                    except Exception:
                        continue
        return None

    def create_proposal_ticket(
        self,
        req: ProposalRequest,
        limits_cfg: Optional[Dict[str, Any]] = None,
        *,
        automatic: bool = False,
    ) -> Dict[str, Any]:
        if not self.isolated and (
            "second_wave" in str(req.source_tag or "").lower()
            or str((req.scores or {}).get("mode") or "").strip() == "shadow_eval"
            or str((req.scores or {}).get("recommended_auto_trade") or "").strip().lower() == "false"
        ):
            raise ValueError("红线拦截：second_waves 影子评估信号禁止进入主模拟盘")
        with self.db.transaction():
            return self._create_proposal_ticket(req, limits_cfg, automatic)

    def _create_proposal_ticket(
        self, req: ProposalRequest, limits_cfg: Optional[Dict[str, Any]], automatic: bool
    ) -> Dict[str, Any]:
        cfg = limits_cfg or load_risk_limits()
        account = self.db.get_account_summary()
        sizing = evaluate_proposal_risk(req, account, cfg)
        ticket_id = self.db.next_ticket_id()

        expiry_mins = int(cfg.get("perp_desk_limits", {}).get("ticket_expiry_minutes", 30))
        now_dt = datetime.now(TZ_UTC)
        expires_utc = (now_dt + timedelta(minutes=expiry_mins)).isoformat(timespec="seconds").replace("+00:00", "Z")
        created_utc = now_utc_iso()
        created_cst = now_shanghai_iso()

        lifecycle = "AUTO_READY" if automatic else "AWAITING_USER_APPROVAL"
        if sizing["status"] != "PASS":
            lifecycle = "RISK_REJECTED"
        symbol = req.symbol.upper().strip()

        tp1 = req.tp1_price
        tp2 = req.tp2_price
        # 若为链上 Meme 且未显式设止盈，默认标注 2x 翻倍出本参考位（个人规则#3）
        tp = req.take_profit_price
        if tp is None:
            if tp2 is not None:
                tp = tp2
            elif tp1 is not None:
                tp = tp1
            elif req.venue == "onchain_meme" and req.side == "long":
                tp = round(req.entry_price * onchain_extract_multiple(req.chain, cfg), 12)

        raw_tp_mode = (req.tp_mode or "auto").strip()
        if raw_tp_mode in ("", "auto"):
            if tp1 is not None and tp2 is not None:
                tp_mode = "multi_tp"
            elif tp is not None:
                tp_mode = "single_tp"
            else:
                tp_mode = "open_manual"
        elif raw_tp_mode == "single_tp" and req.strategy_leg != "tg" and tp1 is not None and tp2 is not None:
            tp_mode = "multi_tp"
        else:
            tp_mode = raw_tp_mode

        strategy_leg = req.strategy_leg or ("spider_onchain" if req.venue == "onchain_meme" else "manual")
        scores_json = json.dumps(req.scores or {}, ensure_ascii=False)
        net_rr = sizing.get("net_rr")
        merged_tags: List[str] = []
        for t in list(req.system_tags or []) + list(sizing.get("warning_tags") or []):
            ts = str(t or "").strip()
            if ts and ts not in merged_tags:
                merged_tags.append(ts)
        if len(merged_tags) > 1 and "标准顺势单" in merged_tags:
            merged_tags.remove("标准顺势单")
        system_tags_json = json.dumps(merged_tags, ensure_ascii=False)
        trade_horizon = str(req.trade_horizon or "").strip()

        sizing_store = dict(sizing)
        if isinstance(req.upstream_qsim, dict):
            sizing_store["upstream_qsim"] = req.upstream_qsim

        with self.db._lock, self.db._connect() as conn:
            conn.execute(
                """
                INSERT INTO tickets (
                    ticket_id, venue, chain, symbol, address, side,
                    entry_price, stop_price, take_profit_price, requested_leverage,
                    size_units, notional_usd, risk_budget_usd, stressed_stop_fill,
                    estimated_fees_usd, margin_required_usd, thesis_one_liner,
                    source_tag, candidate_id, risk_status, failed_gates_json,
                    sizing_detail_json, lifecycle_stage, expires_at_utc,
                    created_at_utc, created_at_cst,
                    strategy_leg, tp_mode, tp1_price, tp2_price, net_rr, scores_json,
                    trade_horizon, system_tags_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket_id,
                    req.venue,
                    req.chain,
                    symbol,
                    req.address,
                    req.side,
                    req.entry_price,
                    req.stop_price,
                    tp,
                    sizing["effective_leverage"],
                    sizing["size_units"],
                    sizing["notional_usd"],
                    sizing["risk_budget_usd"],
                    sizing["stressed_stop_fill"],
                    sizing["estimated_fees_usd"],
                    sizing["margin_required_usd"],
                    req.thesis_one_liner.strip(),
                    req.source_tag,
                    req.candidate_id,
                    sizing["status"],
                    json.dumps(sizing["failed_gates"], ensure_ascii=False),
                    json.dumps(sizing_store, ensure_ascii=False),
                    lifecycle,
                    expires_utc,
                    created_utc,
                    created_cst,
                    strategy_leg,
                    tp_mode,
                    tp1,
                    tp2,
                    net_rr,
                    scores_json,
                    trade_horizon,
                    system_tags_json,
                ),
            )

        role = "RISK" if sizing["status"] == "REJECT" else "CHIEF"
        next_step = "进入自动模拟执行" if automatic else "等待按票号批准"
        summary = (
            f"票据 {ticket_id} ({symbol} {req.side.upper()}) 风控通过：仓位 {sizing['size_units']} (${sizing['notional_usd']:.2f})，{next_step}"
            if sizing["status"] == "PASS"
            else f"票据 {ticket_id} ({symbol}) 被风控一票否决：{'; '.join(sizing['failed_gates'])}"
        )
        self.db.log_event(role, f"TICKET_{sizing['status']}", summary, {"ticket_id": ticket_id, "sizing": sizing})
        return self.db.get_ticket(ticket_id)  # type: ignore[return-value]

    def approve_and_execute_ticket(
        self,
        ticket_id: str,
        approve_req: TicketApproveRequest,
    ) -> Dict[str, Any]:
        return self._execute_ticket(
            ticket_id, approve_req.current_mid_price, approval_phrase=approve_req.approval_phrase.strip()
        )

    def execute_automatic_ticket(
        self,
        ticket_id: str,
        mid_price: float,
        quote_source: str,
        *,
        fill_price_override: Optional[float] = None,
        quote_mode: Optional[str] = None,
        roundtrip_loss_pct: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not math.isfinite(mid_price) or mid_price <= 0:
            raise ValueError("自动模拟执行需要有效的实时行情")
        return self._execute_ticket(
            ticket_id,
            mid_price,
            quote_source=quote_source,
            fill_price_override=fill_price_override,
            quote_mode=quote_mode,
            roundtrip_loss_pct=roundtrip_loss_pct,
        )

    def _execute_ticket(
        self,
        ticket_id: str,
        mid_price: Optional[float],
        *,
        approval_phrase: Optional[str] = None,
        quote_source: str = "paper_desk_reconciled",
        fill_price_override: Optional[float] = None,
        quote_mode: Optional[str] = None,
        roundtrip_loss_pct: Optional[float] = None,
    ) -> Dict[str, Any]:
        automatic = approval_phrase is None
        ready_stage = "AUTO_READY" if automatic else "AWAITING_USER_APPROVAL"
        ticket = self.db.get_ticket(ticket_id)
        if not ticket:
            raise ValueError(f"未找到票据: {ticket_id}")
        if ticket["risk_status"] != "PASS":
            raise ValueError(f"票据 {ticket_id} 风控状态为 {ticket['risk_status']}，严禁执行")
        if ticket["lifecycle_stage"] == "EXECUTED":
            raise ValueError(f"票据 {ticket_id} 已执行，禁止重复发送")
        if ticket["lifecycle_stage"] != ready_stage:
            raise ValueError(f"票据 {ticket_id} 当前状态不允许执行：{ticket['lifecycle_stage']}")
        if approval_phrase is not None and ticket_id.upper() not in approval_phrase.upper():
            raise ValueError(f"执行前核验阻断：批准口令必须包含精确票据编号 {ticket_id}（例如：approve {ticket_id}）")

        exp_dt = datetime.fromisoformat(ticket["expires_at_utc"].replace("Z", "+00:00"))
        if datetime.now(TZ_UTC) > exp_dt:
            with self.db._lock, self.db._connect() as conn:
                conn.execute("UPDATE tickets SET lifecycle_stage = 'EXPIRED' WHERE ticket_id = ?", (ticket_id,))
            raise ValueError(f"票据 {ticket_id} 已过期，请重新向风控发起新票据")

        planned_px = float(ticket["entry_price"])
        stop_px = float(ticket["stop_price"])
        actual_stop_px = stop_px
        actual_tp_px = ticket.get("take_profit_price")
        mid_px = float(mid_price or planned_px)
        side = str(ticket["side"])

        is_ely_meme = ticket["venue"] == "onchain_meme" and str(ticket.get("chain") or "").strip().lower() == "elysium"
        ely_consensus = (is_ely_meme and side == "long" and ticket.get("source_tag") == "auto_quorum_radar")
        if is_ely_meme and not self.isolated:
            ely_limit_err = self.check_elysium_entry_limits(str(ticket.get("address") or ""))
            if ely_limit_err:
                raise ValueError(ely_limit_err)
        ticket_scores_pre = ticket.get("scores") if isinstance(ticket.get("scores"), dict) else {}
        ticket_tags_pre = ticket.get("system_tags") if isinstance(ticket.get("system_tags"), list) else []
        ticket_ely_tier = str(
            ticket_scores_pre.get("ely_tier")
            or ("early" if "早期档" in ticket_tags_pre else "main")
        ).strip().lower()
        size = float(ticket["size_units"])
        # 先执行链上 eth_call /api/quote_sim 真实买卖试算与安全阀校验，再做分方向价格漂移核验
        eff_qmode = quote_mode or ("fallback_0.15pct_est" if ticket["venue"] == "onchain_meme" else "hl_perp_2.5bps_est")
        eff_rt_loss = roundtrip_loss_pct
        is_rh_or_main = not self.isolated or str(ticket.get("chain") or "").strip().lower() in ("robinhood", "elysium")
        if fill_price_override is not None and float(fill_price_override) > 0:
            fill_px = float(fill_price_override)
        elif ticket["venue"] == "onchain_meme" and ticket.get("address") and is_rh_or_main:
            raw_upstream_qsim = (
                ticket.get("upstream_qsim")
                if isinstance(ticket.get("upstream_qsim"), dict)
                else (
                    (ticket.get("sizing_detail") or {}).get("upstream_qsim")
                    if isinstance(ticket.get("sizing_detail"), dict)
                    else None
                )
            )
            sim = extract_reusable_upstream_qsim(raw_upstream_qsim, max_age_s=15.0)
            amount_usd = float(ticket.get("notional_usd") or 200.0)
            if sim is None or (ely_consensus and elysium_paper_quote_issue(sim, amount_usd)):
                sim = fetch_quorum_quote_sim(
                    ticket["chain"],
                    str(ticket["address"]),
                    amount_usd=amount_usd,
                    side="buy",
                    fresh=ely_consensus,
                )
            if not sim.get("ok"):
                raise ValueError(
                    f"quote_sim_timeout: 链上 /api/quote_sim 超时或不可用，拒绝盲买 ({sim.get('reason') or 'timeout'})"
                )
            if ely_consensus:
                issue = elysium_paper_quote_issue(sim, amount_usd)
                if issue:
                    raise ValueError(f"{issue}：Elysium 公开通道买卖或税费校验未通过")
            if is_ely_meme:
                cost_issue = elysium_quote_cost_issue(sim, ticket_ely_tier)
                if cost_issue:
                    raise ValueError(f"{cost_issue[0]}：{cost_issue[1]}")
            if bool(sim.get("whitelisted_router_only")) or is_whitelisted_router_restricted(sim.get("router_used")):
                raise ValueError(
                    f"quote_sim_whitelisted_router_only: Hook 白名单限售路由盘 "
                    f"({ticket['symbol']}, router_used={sim.get('router_used')})，无许可路由无法卖出"
                )
            if not sim.get("tradable", False):
                raise ValueError(f"eth_call /api/quote_sim 拦截：代币不可买卖 ({ticket['symbol']})")
            btax = sim.get("buy_tax_pct")
            stax = sim.get("sell_tax_pct")
            if (btax is not None and float(btax) > 15.0) or (stax is not None and float(stax) > 15.0):
                raise ValueError(
                    f"eth_call /api/quote_sim 拦截：高税/高价偏移 buy_tax={btax}% sell_tax={stax}% > 15%"
                )
            rt_val = sim.get("roundtrip_loss_pct")
            if rt_val is not None and float(rt_val) > 20.0:
                raise ValueError(f"eth_call /api/quote_sim 拦截：往返滑点 {float(rt_val):.1f}% > 20%")
            if sim.get("buy_price"):
                fill_px = float(sim["buy_price"])
            elif sim.get("buy_slippage_pct") is not None:
                buy_slip = max(0.0, float(sim["buy_slippage_pct"]))
                fill_px = mid_px * (1.0 + buy_slip / 100.0) if side == "long" else mid_px * max(0.01, 1.0 - buy_slip / 100.0)
            else:
                fill_px = paper_entry_price(ticket["venue"], side, mid_px)
            eff_qmode = str(sim.get("quote_mode") or "eth_call_quote_sim")
            eff_rt_loss = float(rt_val) if rt_val is not None else None
        elif ticket["venue"] == "onchain_meme" and self.isolated:
            fill_px = paper_entry_price(ticket["venue"], side, mid_px)
            eff_qmode = quote_mode or "shadow_dex_est"
        else:
            fill_px = paper_entry_price(ticket["venue"], side, mid_px)

        # 分方向漂移校验：做多仅拦截「向上追高超阈值」，实时价低于计划价（捡便宜）只要未破止损即放行并重算止损与 2x 目标
        if fill_price_override is not None or is_paper_tag_not_block():
            max_drift_bps = 1500.0 if ticket["venue"] == "onchain_meme" else 500.0
        else:
            max_drift_bps = 200.0 if ticket["venue"] == "onchain_meme" else 60.0
        check_px = fill_px if (ticket["venue"] == "onchain_meme" and fill_price_override is None and eff_qmode.endswith("quote_sim")) else mid_px
        if side == "long":
            if check_px > planned_px:
                up_drift_bps = (check_px - planned_px) / planned_px * 10000.0
                if up_drift_bps > max_drift_bps + 1e-6:
                    raise ValueError(
                        f"做多价格向上追高偏移过大：{up_drift_bps:.1f} bps > 允许阈值 {max_drift_bps:.0f} bps，请重新测算新票据"
                    )
            elif check_px < planned_px:
                if check_px <= stop_px or fill_px <= stop_px:
                    raise ValueError(
                        f"实时价格 {check_px} 已跌破计划止损位 {stop_px}，取消成交"
                    )
                if ticket["venue"] == "onchain_meme":
                    stop_mult = elysium_stop_multiplier() if is_ely_meme else 0.55
                    actual_stop_px = round(fill_px * stop_mult, 12)
                    actual_tp_px = round(fill_px * onchain_extract_multiple(ticket.get("chain")), 12)
        else:
            if check_px < planned_px:
                down_drift_bps = (planned_px - check_px) / planned_px * 10000.0
                if down_drift_bps > max_drift_bps + 1e-6:
                    raise ValueError(
                        f"做空价格向下追空偏移过大：{down_drift_bps:.1f} bps > 允许阈值 {max_drift_bps:.0f} bps，请重新测算新票据"
                    )
            elif check_px > planned_px and (check_px >= stop_px or fill_px >= stop_px):
                raise ValueError(
                    f"实时价格 {check_px} 已突破空单止损位 {stop_px}，取消成交"
                )

        if eff_qmode == "eth_call_quote_sim":
            fee_rate = 0.0
        else:
            fee_rate = 0.003 if ticket["venue"] == "onchain_meme" else 0.00045
        entry_fee = round(size * fill_px * fee_rate, 4)
        lev = max(1, int(ticket.get("requested_leverage") or 1))
        margin_used = (
            min(float(ticket["margin_required_usd"]), round(size * fill_px / lev, 4))
            if (ticket["venue"] == "onchain_meme" and fill_px < planned_px)
            else float(ticket["margin_required_usd"])
        )

        pos_id = f"POS-{uuid.uuid4().hex[:10].upper()}"
        fill_id = f"FILL-{uuid.uuid4().hex[:10].upper()}"
        utc_now = now_utc_iso()
        strategy_leg_val = str(
            ticket.get("strategy_leg") or ("spider_onchain" if ticket["venue"] == "onchain_meme" else "manual")
        )
        acct_id = classify_account_id(str(ticket["venue"]), strategy_leg_val, str(ticket.get("chain") or ""))

        with self.db.transaction() as conn:
            current = conn.execute(
                "SELECT lifecycle_stage, risk_status FROM tickets WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
            if not current or current["lifecycle_stage"] != ready_stage or current["risk_status"] != "PASS":
                raise ValueError(f"票据 {ticket_id} 状态已变化，停止执行")
            acc = dict(conn.execute("SELECT * FROM account_state WHERE id = 1").fetchone())
            cash = float(acc["cash_balance_usd"])
            b_acc = self.db.ensure_bucket_account(acct_id, conn=conn)
            b_cash = float(b_acc["cash_balance_usd"])
            meme_open_margin = float(
                conn.execute(
                    "SELECT coalesce(sum(margin_used_usd), 0.0) FROM positions WHERE venue = 'onchain_meme' AND status = 'open'"
                ).fetchone()[0]
            )
            cst_today = now_shanghai_iso()[:10]
            daily_pnl = float(acc["daily_realized_pnl_usd"]) if acc["daily_pnl_date"] == cst_today else 0.0
            b_daily = float(b_acc["daily_realized_pnl_usd"]) if b_acc["daily_pnl_date"] == cst_today else 0.0

            if ticket["venue"] == "onchain_meme":
                meme_budget_cap = float(
                    load_risk_limits().get("personal_nine_rules", {}).get("rule_5_monthly_onchain_budget_usd", 3400.0)
                )
                if b_cash < margin_used + entry_fee:
                    raise ValueError(f"{acct_id} 子账户可用现金不足以支付保证金与手续费")
                if (meme_budget_cap - meme_open_margin) < margin_used + entry_fee:
                    raise ValueError("链上独立模拟预算不足以支付保证金与手续费")
                new_daily_pnl = round(daily_pnl, 4)
            else:
                if b_cash < margin_used + entry_fee:
                    raise ValueError(f"{acct_id} 子账户可用现金不足以支付保证金与手续费")
                new_daily_pnl = round(daily_pnl - entry_fee, 4)

            conn.execute(
                """
                UPDATE account_state
                SET cash_balance_usd = ?, realized_pnl_usd = ?, daily_realized_pnl_usd = ?,
                    daily_pnl_date = ?, updated_at_utc = ?
                WHERE id = 1
                """,
                (
                    round(cash - margin_used - entry_fee, 4),
                    round(float(acc["realized_pnl_usd"]) - entry_fee, 4),
                    new_daily_pnl,
                    cst_today,
                    utc_now,
                ),
            )
            conn.execute(
                """
                UPDATE bucket_accounts
                SET cash_balance_usd = ?, realized_pnl_usd = ?, daily_realized_pnl_usd = ?,
                    daily_pnl_date = ?, updated_at_utc = ?
                WHERE account_id = ?
                """,
                (
                    round(b_cash - margin_used - entry_fee, 4),
                    round(float(b_acc["realized_pnl_usd"]) - entry_fee, 4),
                    round(b_daily - entry_fee, 4),
                    cst_today,
                    utc_now,
                    acct_id,
                ),
            )
            ticket_scores = ticket.get("scores") if isinstance(ticket.get("scores"), dict) else {}
            ticket_sizing = ticket.get("sizing_detail") if isinstance(ticket.get("sizing_detail"), dict) else {}
            raw_cand_id = str(ticket.get("candidate_id") or "")
            sig_root_id = str(ticket_scores.get("signal_root_id") or "").strip()
            if not sig_root_id:
                if raw_cand_id.startswith("tg:"):
                    sig_root_id = raw_cand_id
                else:
                    sig_root_id = str(raw_cand_id or ticket.get("source_tag") or "")
            raw_fb_notes = ticket_sizing.get("fallback_sl_notes") or ticket_scores.get("fallback_sl_notes")
            parsed_fb_notes = None
            if isinstance(raw_fb_notes, str) and raw_fb_notes.strip():
                try:
                    parsed_fb_notes = json.loads(raw_fb_notes)
                except Exception:
                    parsed_fb_notes = raw_fb_notes
            elif isinstance(raw_fb_notes, list):
                parsed_fb_notes = raw_fb_notes
            open_journal_entry: Dict[str, Any] = {
                "event": "OPEN",
                "action": "OPEN",
                "ticket_id": ticket_id,
                "fill_id": fill_id,
                "entry_price": round(fill_px, 12),
                "stop_price": actual_stop_px,
                "tp1_price": ticket.get("tp1_price"),
                "tp2_price": ticket.get("tp2_price"),
                "risk_budget_usd": float(ticket["risk_budget_usd"]),
                "source_tag": str(ticket.get("source_tag") or ""),
                "signal_root_id": sig_root_id,
                "fallback_stop": str(ticket_scores.get("fallback_stop") or "").lower() == "true",
                "ts_utc": utc_now,
            }
            if parsed_fb_notes:
                open_journal_entry["fallback_sl_notes"] = parsed_fb_notes
            init_journal = [open_journal_entry]
            if isinstance(parsed_fb_notes, list):
                for note_item in parsed_fb_notes:
                    if isinstance(note_item, dict):
                        init_journal.append(note_item)

            conn.execute(
                """
                INSERT INTO positions (
                    position_id, ticket_id, venue, chain, symbol, address, side, status,
                    initial_size_units, remaining_size_units, entry_price, first_entry_price,
                    mark_price, peak_price, stop_price, take_profit_price, leverage, margin_used_usd,
                    risk_budget_usd, fees_paid_usd, realized_pnl_usd, principal_extracted,
                    thesis_one_liner, opened_at_utc,
                    strategy_leg, tp_mode, tp1_price, tp2_price, tp1_done, signal_root_id,
                    trade_horizon, system_tags_json, trade_journal_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    pos_id,
                    ticket_id,
                    ticket["venue"],
                    ticket["chain"],
                    ticket["symbol"],
                    ticket["address"],
                    ticket["side"],
                    size,
                    size,
                    round(fill_px, 12),
                    round(fill_px, 12),
                    round(fill_px, 12),
                    round(fill_px, 12),
                    actual_stop_px,
                    actual_tp_px,
                    ticket["requested_leverage"],
                    margin_used,
                    ticket["risk_budget_usd"],
                    entry_fee,
                    round(-entry_fee, 4),
                    ticket["thesis_one_liner"],
                    utc_now,
                    ticket.get("strategy_leg") or ("spider_onchain" if ticket["venue"] == "onchain_meme" else "manual"),
                    ticket.get("tp_mode") or "single_tp",
                    ticket.get("tp1_price"),
                    ticket.get("tp2_price"),
                    sig_root_id,
                    str(ticket.get("trade_horizon") or ""),
                    json.dumps(ticket.get("system_tags") or [], ensure_ascii=False),
                    json.dumps(init_journal, ensure_ascii=False),
                ),
            )
            quote_reference = mid_px if automatic else planned_px
            actual_slip_bps = round((fill_px - quote_reference) / quote_reference * 10000.0 * (1 if ticket["side"] == "long" else -1), 2)
            conn.execute(
                """
                INSERT INTO fills (
                    fill_id, position_id, ticket_id, action, symbol, side, size_units,
                    planned_price, fill_price, slippage_bps, fee_usd, pnl_delta_usd,
                    quote_source, quote_mode, roundtrip_loss_pct, created_at_utc
                ) VALUES (?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fill_id,
                    pos_id,
                    ticket_id,
                    ticket["symbol"],
                    ticket["side"],
                    size,
                    quote_reference,
                    round(fill_px, 12),
                    actual_slip_bps,
                    entry_fee,
                    round(-entry_fee, 4),
                    quote_source,
                    eff_qmode,
                    eff_rt_loss,
                    utc_now,
                ),
            )
            conn.execute(
                """
                UPDATE tickets
                SET lifecycle_stage = 'EXECUTED', approval_phrase = ?, approved_at_utc = ?, executed_position_id = ?
                WHERE ticket_id = ?
                """,
                (approval_phrase or "", utc_now if not automatic else None, pos_id, ticket_id),
            )

        self.db.record_equity_snapshot(f"开仓 {ticket['symbol']} ({ticket_id})")
        self.db.record_bucket_equity_snapshot(acct_id, f"开仓 {ticket['symbol']} ({ticket_id})")
        self.db.log_event(
            "FILLS",
            "ORDER_FILLED_AND_RECONCILED",
            f"执行席完成模拟开仓与对账：{ticket_id} -> {pos_id} ({ticket['symbol']} {size} @ {fill_px:.6g}，手续费 ${entry_fee:.2f}，报价模式={eff_qmode})",
            {
                "ticket_id": ticket_id,
                "position_id": pos_id,
                "fill_id": fill_id,
                "automatic": automatic,
                "quote_mode": eff_qmode,
                "roundtrip_loss_pct": eff_rt_loss,
            },
        )
        self.emit_alert(
            "PAPER_OPEN_FILLED",
            f"模拟成交开仓 · {ticket['symbol']} ({ticket['side'].upper()})",
            f"{ticket.get('strategy_leg') or 'desk'} @ {fill_px:.6g} · 止损 {float(ticket['stop_price']):.6g} · 在险 ${float(ticket['risk_budget_usd']):.2f} · {eff_qmode}",
            dedup_key=f"open:{pos_id}",
            payload={"ticket_id": ticket_id, "position_id": pos_id, "symbol": ticket["symbol"], "quote_mode": eff_qmode},
            severity="ACTION",
        )
        return {
            "ticket": self.db.get_ticket(ticket_id),
            "account": self.db.get_account_summary(),
            "position_id": pos_id,
            "fill_id": fill_id,
            "quote_mode": eff_qmode,
            "roundtrip_loss_pct": eff_rt_loss,
        }

    def manage_position(self, position_id: str, req: PositionManageRequest) -> Dict[str, Any]:
        """在途持仓精细管理：move_be / tighten_stop（只收紧不放宽）/ reduce / close_all."""
        if req.action == "close_all":
            return self.close_position(
                position_id,
                PositionCloseRequest(
                    exit_price=req.exit_price,
                    close_fraction=1.0,
                    reason=req.reason or "manual_close_all",
                ),
            )

        if req.action == "reduce":
            frac = max(0.01, min(1.0, float(req.pct) / 100.0))
            res = self.close_position(
                position_id,
                PositionCloseRequest(
                    exit_price=req.exit_price,
                    close_fraction=frac,
                    reason=req.reason or f"manual_reduce_{req.pct:.0f}pct",
                ),
            )
            if req.move_be and res["status"] == "open":
                try:
                    be_res = self.manage_position(
                        position_id,
                        PositionManageRequest(action="move_be", reason=f"{req.reason}_after_reduce_be"),
                    )
                    res["stop_price"] = be_res["stop_price"]
                    res["be_moved"] = True
                except ValueError:
                    res["be_moved"] = False
            return res

        with self.db._lock, self.db._connect() as conn:
            row = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
            if not row:
                raise ValueError(f"未找到持仓 {position_id}")
            pos = dict(row)
            if pos["status"] != "open":
                raise ValueError(f"持仓 {position_id} 已平仓")

            entry_px = float(pos["entry_price"])
            old_stop = float(pos["stop_price"])
            is_long = pos["side"] == "long"

            if req.action == "move_be":
                target_stop = round(entry_px, 12)
                if (is_long and target_stop < old_stop) or (not is_long and target_stop > old_stop):
                    raise ValueError("当前止损已优于保本位，严格执行只收紧不放宽原则")
            else:  # tighten_stop
                if req.stop_price is None:
                    raise ValueError("tighten_stop 必须提供目标 stop_price")
                target_stop = round(float(req.stop_price), 12)
                if is_long and target_stop <= old_stop:
                    raise ValueError(f"做多止损只允许上调收紧（当前 {old_stop:.6g}，拒绝设为 {target_stop:.6g}）")
                if not is_long and target_stop >= old_stop:
                    raise ValueError(f"做空止损只允许下调收紧（当前 {old_stop:.6g}，拒绝设为 {target_stop:.6g}）")

            rem_units = float(pos["remaining_size_units"])
            old_risk = float(pos["risk_budget_usd"])
            if (is_long and target_stop >= entry_px) or (not is_long and target_stop <= entry_px):
                new_risk = 0.0
            else:
                new_risk = min(old_risk, round(abs(entry_px - target_stop) * rem_units, 4))

            be_flag = 1 if (req.action == "move_be" or (is_long and target_stop >= entry_px) or (not is_long and target_stop <= entry_px)) else int(pos.get("be_moved") or 0)
            conn.execute(
                "UPDATE positions SET stop_price = ?, risk_budget_usd = ?, be_moved = ? WHERE position_id = ?",
                (target_stop, new_risk, be_flag, position_id),
            )
            self.db.append_position_journal(
                position_id,
                {
                    "event": "AUTO_BE" if "auto" in req.reason and "be" in req.reason else f"MANAGE_{req.action.upper()}",
                    "action": req.action,
                    "old_stop": old_stop,
                    "new_stop": target_stop,
                    "exit_price": None,
                    "close_fraction": None,
                    "realized_pnl_usd": None,
                    "remaining_units": rem_units,
                    "reason": req.reason,
                },
                conn=conn,
            )

        self.db.log_event(
            "RISK",
            f"POSITION_{req.action.upper()}",
            f"{pos['symbol']} 止损由 {old_stop:.6g} 收紧至 {target_stop:.6g}（在途敞口 ${old_risk:.2f} -> ${new_risk:.2f}，{req.reason}）",
            {
                "position_id": position_id,
                "action": req.action,
                "old_stop": old_stop,
                "stop_price": target_stop,
                "risk_budget_usd": new_risk,
            },
        )
        return {
            "position_id": position_id,
            "symbol": pos["symbol"],
            "action": req.action,
            "old_stop": old_stop,
            "stop_price": target_stop,
            "risk_budget_usd": new_risk,
            "account": self.db.get_account_summary(),
        }

    def replace_fallback_stop(
        self,
        position_id: str,
        new_stop_price: float,
        *,
        tp1_price: Optional[float] = None,
        tp2_price: Optional[float] = None,
        reason: str = "tg_leader_official_stop",
    ) -> Dict[str, Any]:
        """当群主补发正式止损价时，热更新替换掉自动兜底止损（严格只收紧/持平，绝不放宽）."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
            if not row:
                raise ValueError(f"未找到持仓: {position_id}")
            pos = dict(row)
            if pos["status"] != "open" or pos.get("strategy_leg") != "tg":
                raise ValueError("仅支持对在途 TG 仓位替换兜底止损")
            entry_px = float(pos["entry_price"])
            mark_px = float(pos["mark_price"])
            side = pos["side"]
            new_sl = round(float(new_stop_price), 12)
            if not math.isfinite(new_sl) or new_sl <= 0:
                raise ValueError("正式止损价无效")
            if side == "long" and new_sl >= mark_px:
                raise ValueError("多单正式止损必须低于当前标记价")
            if side == "short" and new_sl <= mark_px:
                raise ValueError("空单正式止损必须高于当前标记价")

            old_stop = float(pos["stop_price"])
            is_wider = (side == "long" and new_sl < old_stop - 1e-12) or (
                side == "short" and new_sl > old_stop + 1e-12
            )

            upd_tp1 = pos.get("tp1_price")
            upd_tp2 = pos.get("tp2_price")
            upd_tp = pos.get("take_profit_price")
            if tp1_price is not None and float(tp1_price) > 0:
                cand_tp1 = float(tp1_price)
                if (side == "long" and cand_tp1 > entry_px) or (side == "short" and cand_tp1 < entry_px):
                    upd_tp1 = cand_tp1
                    upd_tp = cand_tp1 if (pos.get("tp_mode") == "single_tp" or not upd_tp2) else upd_tp
            if tp2_price is not None and float(tp2_price) > 0:
                cand_tp2 = float(tp2_price)
                if (side == "long" and cand_tp2 > entry_px) or (side == "short" and cand_tp2 < entry_px):
                    upd_tp2 = cand_tp2
                    upd_tp = cand_tp2

            if is_wider:
                conn.execute(
                    """UPDATE positions
                       SET tp1_price = ?, tp2_price = ?, take_profit_price = ?
                       WHERE position_id = ?""",
                    (upd_tp1, upd_tp2, upd_tp, position_id),
                )
                self.db.append_position_journal(
                    position_id,
                    {
                        "event": "OFFICIAL_SL_NOT_WIDENED",
                        "action": "replace_stop",
                        "old_stop": old_stop,
                        "official_stop": new_sl,
                        "active_stop": old_stop,
                        "kept_tighter_stop": True,
                        "tp1_price": upd_tp1,
                        "tp2_price": upd_tp2,
                        "reason": reason,
                    },
                    conn=conn,
                )
            else:
                on_loss_side = (side == "long" and new_sl < entry_px) or (side == "short" and new_sl > entry_px)
                if on_loss_side:
                    stop_pct = abs(entry_px - new_sl) / entry_px * 100.0
                    perp_cfg = load_risk_limits().get("perp_desk_limits", {})
                    min_pct = float(perp_cfg.get("tg_min_stop_pct", 0.4))
                    if stop_pct < min_pct - 1e-9:
                        raise ValueError(f"正式止损距离 {stop_pct:.2f}% 过窄 (< {min_pct}%)")
                    new_risk = min(
                        float(pos["risk_budget_usd"] or 0.0),
                        round(float(pos["remaining_size_units"]) * abs(entry_px - new_sl), 4),
                    )
                    be_flag = int(pos.get("be_moved") or 0)
                else:
                    new_risk = 0.0
                    be_flag = 1

                conn.execute(
                    """UPDATE positions
                       SET stop_price = ?, risk_budget_usd = ?, be_moved = ?,
                           tp1_price = ?, tp2_price = ?, take_profit_price = ?
                       WHERE position_id = ?""",
                    (new_sl, new_risk, be_flag, upd_tp1, upd_tp2, upd_tp, position_id),
                )
                self.db.append_position_journal(
                    position_id,
                    {
                        "event": "OFFICIAL_SL_APPLIED",
                        "action": "replace_stop",
                        "old_stop": old_stop,
                        "new_stop": new_sl,
                        "official_stop": new_sl,
                        "kept_tighter_stop": False,
                        "tp1_price": upd_tp1,
                        "tp2_price": upd_tp2,
                        "risk_budget_usd": new_risk,
                        "reason": reason,
                    },
                    conn=conn,
                )

        if is_wider:
            msg = f"{pos['symbol']} 群主正式止损 {new_sl:.6g} 比现行硬止损 {old_stop:.6g} 更宽，严格按只收紧不放宽原则保留 {old_stop:.6g}（原因：{reason}）"
            self.db.log_event(
                "RISK",
                "TG_FALLBACK_SL_KEPT_TIGHTER",
                msg,
                {"position_id": position_id, "old_stop": old_stop, "official_stop": new_sl},
            )
            return {
                "position_id": position_id,
                "symbol": pos["symbol"],
                "old_stop": old_stop,
                "stop_price": old_stop,
                "official_stop": new_sl,
                "replaced": False,
                "kept_tighter_stop": True,
                "tp1_price": upd_tp1,
                "risk_budget_usd": float(pos["risk_budget_usd"]),
            }

        msg = f"{pos['symbol']} 已用群主正式止损 {new_sl:.6g} 替换原兜底止损 {old_stop:.6g}（原因：{reason}）"
        self.db.log_event("RISK", "TG_FALLBACK_SL_REPLACED", msg, {"position_id": position_id, "old_stop": old_stop, "new_stop": new_sl})
        self.emit_alert(
            "TG_FALLBACK_SL_UPDATED",
            f"TG 兜底止损已正式更新 · {pos['symbol']}",
            msg,
            dedup_key=f"tg_fb_upd:{position_id}:{new_sl:.8g}",
            payload={"position_id": position_id, "old_stop": old_stop, "new_stop": new_sl},
            severity="ACTION",
        )
        return {
            "position_id": position_id,
            "symbol": pos["symbol"],
            "old_stop": old_stop,
            "stop_price": new_sl,
            "official_stop": new_sl,
            "replaced": True,
            "kept_tighter_stop": False,
            "tp1_price": upd_tp1,
            "risk_budget_usd": new_risk,
        }

    def ensure_auto_ticket_for_candidate(
        self,
        cand: Dict[str, Any],
        *,
        enqueue: Optional[Callable[[ProposalRequest, str], Optional[Dict[str, Any]]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """对五关漏斗真实 PASS 候选自动生成一张带风控仓位与止损/2x位的待批工单（同 candidate_id 严格幂等）."""
        if is_second_wave_shadow_locked(cand):
            return None
        raw_p = cand.get("raw_payload") if isinstance(cand.get("raw_payload"), dict) else {}
        rv_obj = cand.get("risk_verdict") if isinstance(cand.get("risk_verdict"), dict) else (raw_p.get("risk_verdict") if isinstance(raw_p.get("risk_verdict"), dict) else None)
        px_obj = cand.get("pricing") if isinstance(cand.get("pricing"), dict) else (raw_p.get("pricing") if isinstance(raw_p.get("pricing"), dict) else None)
        if rv_obj and str(rv_obj.get("verdict") or "").strip().lower() == "block":
            return None
        hook_blocked, hook_tag = is_confirmed_hook_whitelist_block(px_obj, raw_p)
        if hook_blocked:
            return None
        if (
            px_obj
            and not is_clean_public_qsim(raw_p)
            and (
                px_obj.get("tradable") is False
                or str(px_obj.get("price_status") or "").strip() in ("dead_zero", "no_depth_dead", "no_price")
            )
        ):
            return None
        if cand.get("funnel_verdict") != "PASS":
            return None
        cid = str(cand.get("candidate_id") or "").strip()
        if not cid or cid.startswith(("fixture:", "radar-fixture:")):
            return None
        data_tier = str(cand.get("data_tier") or "").upper()
        if data_tier in ("DEMO", "DEMO_FIXTURE", "FIXTURE"):
            return None
        # 1. 废除旧版 `LIVE_QUORUM` 门槛外：Shadow 独立影子舱允许接入 `LIVE_DEX`（Solana/BSC DEX 新发现）与 `LIVE_QUORUM`
        allowed_tiers = ("LIVE_QUORUM", "LIVE_DEX") if self.isolated else ("LIVE_QUORUM",)
        if enqueue is not None and (data_tier not in allowed_tiers or not cand.get("address")):
            return None

        px = float(cand.get("price_usd") or 0.0)
        if px <= 0:
            return None
        if self.db.has_ticket_for_candidate(cid):
            return None

        sym = str(cand.get("symbol") or "UNKNOWN").upper().strip()
        chain = str(cand.get("chain") or "solana").strip()
        src = str(cand.get("source_type") or "quorum_radar")
        serious = cand.get("serious") if cand.get("serious") is not None else cand.get("independent_entities")
        raw_kind = str(cand.get("kind") or "").strip()
        kind_tag = raw_kind or ("DEX新币" if src == "spider_crawler" else "雷达信号")
        tier_tag = str(cand.get("tier") or "").strip().replace("-", "–")

        cfg = load_risk_limits()
        perp_cfg = cfg.get("perp_desk_limits", {})
        tag_mode = is_paper_tag_not_block(cfg)
        onchain_tags: List[str] = list(dict.fromkeys(str(t).strip() for t in (cand.get("funnel_warning_tags") or []) if str(t or "").strip()))
        if hook_tag and hook_tag not in onchain_tags:
            onchain_tags.append(hook_tag)
        raw_mcap = cand.get("mcap_usd")
        raw_ely_tier = cand.get("ely_tier") if cand.get("ely_tier") is not None else raw_p.get("ely_tier")
        ely_tier_norm = str(raw_ely_tier).strip().lower() if raw_ely_tier is not None else None
        if src == "quorum_radar":
            if chain.lower() == "elysium":
                rec_only = cand.get("record_only") if "record_only" in cand else raw_p.get("record_only")
                chk_risk = cand.get("check_risk") if cand.get("check_risk") is not None else raw_p.get("check_risk")
                if bool(rec_only) or str(chk_risk or "").strip().lower() == "fail" or cand.get("late") is True:
                    return None
                if raw_kind == "老币":
                    return None
                allow_early = bool(perp_cfg.get("elysium_allow_early_tier", True))
                allowed_ely_tiers = ("early", "main") if allow_early else ("main",)
                if ely_tier_norm is not None and ely_tier_norm not in allowed_ely_tiers:
                    if self.isolated and tag_mode:
                        if "Elysium观察档" not in onchain_tags:
                            onchain_tags.append("Elysium观察档")
                    else:
                        return None
                if not self.isolated and raw_mcap is not None and float(raw_mcap) > 500_000.0:
                    return None
                raw_top10 = cand.get("top10_holder_pct")
                if raw_top10 is not None:
                    norm_top10 = float(raw_top10) / 100.0 if float(raw_top10) > 1.0 else float(raw_top10)
                    if norm_top10 >= float(perp_cfg.get("elysium_max_top10_holder_pct", 0.50)):
                        return None
                if not self.isolated and self.check_elysium_entry_limits(str(cand.get("address") or ""), cfg=cfg) is not None:
                    return None
                if ely_tier_norm == "early" and "早期档" not in onchain_tags:
                    onchain_tags.append("早期档")
                elif ely_tier_norm == "main" and "主力档" not in onchain_tags:
                    onchain_tags.append("主力档")
            else:
                if raw_kind == "早期":
                    return None
                if chain.lower() == "robinhood" and not self.isolated and raw_kind and raw_kind != "首波":
                    if tag_mode and raw_kind == "二波":
                        if "二波观察试跑" not in onchain_tags:
                            onchain_tags.append("二波观察试跑")
                    else:
                        return None
                if not self.isolated:
                    if tier_tag in ("<5万", "<8万", ">50万", "市值未知", "unknown") or tier_tag.startswith((">", "<")):
                        return None
                    if tier_tag and tier_tag != "5–50万":
                        return None
                    if raw_mcap is not None and float(raw_mcap) > 500_000.0 and tier_tag != "5–50万":
                        return None
            if self.isolated:
                if "影子无市值限制" not in onchain_tags:
                    onchain_tags.append("影子无市值限制")
                if tier_tag in ("<5万", "<8万") or (raw_mcap is not None and 0.0 < float(raw_mcap) < 50_000.0):
                    if "<5万首波" not in onchain_tags:
                        onchain_tags.append("<5万首波")
                elif tier_tag == ">50万" or tier_tag.startswith(">") or (raw_mcap is not None and float(raw_mcap) > 500_000.0):
                    if ">50万首波" not in onchain_tags:
                        onchain_tags.append(">50万首波")

        from .intel.confluence import get_unified_regime

        readonly_regime = bool(perp_cfg.get("onchain_regime_readonly", True))

        uni = get_unified_regime(self.db.db_path)
        raw_mult = float(uni.get("regime_multiplier") if uni.get("regime_multiplier") is not None else 0.6)
        regime_tier = str(uni.get("regime_tier") or "CHOP")
        tp_el = float(uni.get("tp_elasticity") if uni.get("tp_elasticity") is not None else 1.0)
        mult = raw_mult
        if readonly_regime:
            onchain_tags.append(f"大盘参考({regime_tier}·{raw_mult:.2f}x)")
        else:
            if mult <= 0.0:
                if tag_mode:
                    mult = 0.25
                    onchain_tags.append("极端行情观察试单")
                else:
                    return None
            elif mult <= 0.35:
                onchain_tags.append(f"经系统分析为逆势单({regime_tier})")
            if "单伙认真大户试跑" in onchain_tags:
                mult = round(max(0.25, mult * 0.5), 2)
        if not onchain_tags:
            onchain_tags = ["标准顺势单"]

        is_ely_chain = chain.lower() == "elysium"
        stop_px = round(px * (elysium_stop_multiplier(cfg) if is_ely_chain else 0.55), 12)
        tp_mult = onchain_extract_multiple(chain, cfg)
        tp_px = round(px * tp_mult, 12)
        req_notional: Optional[float] = None
        mcap_usd = float(cand.get("mcap_usd") or 0.0)
        mcap_tier = None if is_ely_chain else select_onchain_mcap_tier(mcap_usd, cfg)
        mcap_tier_label: Optional[str] = None
        if is_ely_chain:
            if ely_tier_norm == "early":
                target_notional = float(perp_cfg.get("elysium_early_notional_usd", 100.0))
                if "早期档" not in onchain_tags:
                    onchain_tags.append("早期档")
            elif ely_tier_norm == "main":
                target_notional = float(perp_cfg.get("elysium_main_notional_usd", 200.0))
                if "主力档" not in onchain_tags:
                    onchain_tags.append("主力档")
            else:
                raw_cand_liq = cand.get("liquidity_usd")
                liq = float(raw_cand_liq) if raw_cand_liq is not None else 0.0
                deep_thresh = float(perp_cfg.get("elysium_deep_pool_threshold_usd", 30000.0))
                base_notional = float(perp_cfg.get("elysium_base_notional_usd", 100.0))
                deep_notional = float(perp_cfg.get("elysium_deep_pool_notional_usd", 200.0))
                target_notional = deep_notional if (raw_cand_liq is not None and liq >= deep_thresh) else base_notional
            if "单伙认真大户试跑" in onchain_tags:
                target_notional = round(target_notional * 0.5, 2)
            req_notional = target_notional
            scaled_risk_usd = round(target_notional * 0.45, 2)
        elif mcap_tier is not None:
            target_notional = float(mcap_tier["notional_usd"])
            mcap_tier_label = str(mcap_tier["label"])
            if "单伙认真大户试跑" in onchain_tags:
                target_notional = round(target_notional * 0.5, 2)
            req_notional = target_notional
            scaled_risk_usd = round(target_notional * 0.55, 2)
        elif chain.lower() == "robinhood" and bool(perp_cfg.get("robinhood_dynamic_sizing_enabled", True)):
            liq = float(cand.get("liquidity_usd") or 0.0)
            deep_thresh = float(perp_cfg.get("robinhood_deep_pool_threshold_usd", 60000.0))
            target_notional = (
                float(perp_cfg.get("robinhood_deep_pool_notional_usd", 300.0))
                if liq >= deep_thresh
                else float(perp_cfg.get("robinhood_base_notional_usd", 200.0))
            )
            if "单伙认真大户试跑" in onchain_tags:
                target_notional = round(target_notional * 0.5, 2)
            req_notional = target_notional
            scaled_risk_usd = round(target_notional * 0.55, 2)
        elif readonly_regime:
            scaled_risk_usd = 50.0 if "单伙认真大户试跑" in onchain_tags else 100.0
        else:
            scaled_risk_usd = round(max(10.0, 100.0 * mult), 2)

        raw_emitted = cand.get("emitted_ts")
        if raw_emitted is None and isinstance(raw_p, dict):
            raw_emitted = raw_p.get("emitted_ts")
        emitted_ts_val: Optional[float] = None
        if raw_emitted is not None and not isinstance(raw_emitted, bool):
            try:
                ef = float(raw_emitted)
                if math.isfinite(ef) and ef > 0:
                    emitted_ts_val = ef
            except (TypeError, ValueError):
                emitted_ts_val = None

        regime_note = f"大盘参考={raw_mult:.2f}x({regime_tier})" if readonly_regime else f"环境系数={mult:.1f}x({regime_tier})"
        mcap_note = f" · 市值定仓={mcap_tier_label}(${req_notional:g})" if mcap_tier_label and req_notional else ""
        exit_note = (
            f"Quorum Elysium 出场({tp_mult:g}x出本 {tp_px:.6g} / -40%止损 / +50%后35%回撤 / 24h-72h)"
            if is_ely_chain
            else f"R5固定出场({tp_mult:g}x出本 {tp_px:.6g} / -45%止损 / 48h)"
        )
        thesis = (
            f"R5 黄金过线({chain}/{kind_tag}{'·' + tier_tag if tier_tag else ''})："
            f"认真伙数={serious if serious is not None else '-'} · {regime_note}{mcap_note}，"
            f"{exit_note}"
        )
        req_scores: Dict[str, str] = {
            "regime_multiplier": f"{raw_mult:.2f}",
            "tp_elasticity": f"{tp_el:.2f}",
            "regime_tier": regime_tier,
        }
        if mcap_tier_label:
            req_scores["mcap_sizing_tier"] = mcap_tier_label
        if readonly_regime:
            req_scores["regime_readonly"] = "true"
        if emitted_ts_val is not None:
            req_scores["emitted_ts"] = f"{emitted_ts_val:.3f}"
        if ely_tier_norm is not None:
            req_scores["ely_tier"] = ely_tier_norm
        upstream_qsim_val = (
            cand.get("qsim")
            if isinstance(cand.get("qsim"), dict)
            else (
                raw_p.get("qsim")
                if isinstance(raw_p.get("qsim"), dict)
                else (
                    (raw_p.get("quality") or {}).get("qsim")
                    if isinstance(raw_p.get("quality"), dict) and isinstance((raw_p.get("quality") or {}).get("qsim"), dict)
                    else None
                )
            )
        )
        req = ProposalRequest(
            venue="onchain_meme",
            strategy_leg="spider_onchain",
            chain=chain,
            symbol=sym,
            address=str(cand.get("address") or ""),
            side="long",
            entry_price=px,
            stop_price=stop_px,
            take_profit_price=tp_px,
            tp_mode="single_tp",
            requested_leverage=1,
            requested_notional_usd=req_notional,
            requested_risk_usd=scaled_risk_usd,
            thesis_one_liner=thesis[:480],
            source_tag=f"auto_{src}"[:60],
            signal_wave=cand.get("kind") if cand.get("kind") in ("首波","二波") else None,
            ely_tier=ely_tier_norm,
            smart_money_avg_price=cand.get("smart_money_avg_price") if src=="quorum_radar" and (cand.get("quorum_golden_applicable") or chain.lower() == "elysium") else None,
            emitted_ts=emitted_ts_val,
            scores=req_scores,
            candidate_id=cid,
            trade_horizon="onchain_wave",
            system_tags=onchain_tags,
            upstream_qsim=upstream_qsim_val,
        )
        if enqueue is not None:
            return enqueue(req, str(cand.get("source_as_of_utc") or ""))
        ticket = self.create_proposal_ticket(req)
        if ticket.get("lifecycle_stage") == "AWAITING_USER_APPROVAL":
            msg = (
                f"黄金过线自动备好待批工单 {ticket['ticket_id']}：{sym} ({chain}) "
                f"入场 {px:.6g} / 止损 {stop_px:.6g}(-50%) / 2x出本 {tp_px:.6g} · "
                f"建议仓位 ${ticket['notional_usd']:.2f}（在险 ${ticket['risk_budget_usd']:.2f}）"
            )
            self.db.log_event("CHIEF", "AUTO_TICKET_CREATED", msg, {"ticket_id": ticket["ticket_id"], "candidate_id": cid})
            self.emit_alert(
                "AUTO_TICKET_READY",
                f"待批工单就绪 · {sym}",
                msg,
                dedup_key=f"auto_tk:{cid}",
                payload={"ticket_id": ticket["ticket_id"], "candidate_id": cid},
            )
        return ticket

    def ensure_auto_ticket_for_tg_signal(
        self,
        item: Any,
        call_row: Dict[str, Any],
        plan: Dict[str, Any],
        eval_res: Dict[str, Any],
        *,
        enqueue: Optional[Callable[[ProposalRequest, str], Optional[Dict[str, Any]]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """对通过半年 1m 终版白名单漏斗的电报市价信号自动生成幂等待批工单（Bull+TP2 走 multi_tp / 其余走 single_tp）."""
        if not eval_res.get("auto_ticket"):
            return None

        chat_id = str(getattr(item, "chat_id", None) or call_row.get("chat_id") or "").strip()
        root_id = str(
            getattr(item, "root_message_id", None)
            or getattr(item, "message_id", None)
            or call_row.get("root_message_id")
            or call_row.get("call_id")
            or ""
        ).strip()
        cid = f"tg:{chat_id}:{root_id}" if (chat_id and root_id) else f"tg_call:{call_row['call_id']}"
        if self.db.has_ticket_for_candidate(cid):
            return None

        sym = str(plan.get("symbol") or call_row.get("symbol") or "").upper().strip()
        side = str(plan.get("side") or call_row.get("direction") or "long")
        entry_px = float(eval_res.get("entry_price") or plan.get("entry_price") or 0.0)
        stop_px = float(eval_res.get("stop_price") or plan.get("stop_loss") or 0.0)
        tp1_px = eval_res.get("tp1_price")
        tp2_px = eval_res.get("tp2_price")
        tp_px = eval_res.get("take_profit_price") or tp2_px or tp1_px
        tp_mode = str(eval_res.get("tp_mode") or "single_tp")
        if not sym or sym == "GENERAL" or entry_px <= 0 or stop_px <= 0:
            return None

        stop_pct = abs(entry_px - stop_px) / entry_px * 100.0
        perp_cfg = load_risk_limits().get("perp_desk_limits", {})
        max_lev_cap = int(perp_cfg.get("max_leverage_per_market", 10))
        safe_lev = max(1, int(math.floor(0.80 / max(0.005, stop_pct / 100.0))))
        raw_lev = int(plan.get("leverage") or 5)
        req_lev = max(1, min(max_lev_cap, safe_lev, raw_lev))

        reg_name = str(((eval_res.get("btc_regime") or {}).get("regime")) or "Chop")
        pool_label = f"{reg_name}·multi_tp" if tp_mode == "multi_tp" else f"{reg_name}·single_tp"
        sender = str(getattr(item, "sender", None) or call_row.get("sender") or "TG")
        rr_txt = f"TP1 R:R={eval_res['tp1_rr']:.2f}" if eval_res.get("tp1_rr") else ""
        risk_mult = eval_res.get("risk_multiplier")
        req_risk_usd: Optional[float] = None
        if risk_mult is not None and float(risk_mult) < 0.999:
            base_cap = min(100.0, float(perp_cfg.get("tg_max_risk_per_trade_usd_cap", 100.0)))
            req_risk_usd = round(max(10.0, base_cap * float(risk_mult)), 2)
        fb_flag = bool(eval_res.get("fallback_stop"))
        thesis = (
            f"电报市价[{pool_label}{'|兜底SL' if fb_flag else ''}] {sym} {side.upper()} ({sender})："
            f"{eval_res.get('reason') or rr_txt} · {req_lev}x防强平 · 72h僵尸超时自动兜底"
        )
        req = ProposalRequest(
            venue="hyperliquid_perp",
            strategy_leg="tg",
            chain="hyperliquid",
            symbol=sym,
            address="",
            side=side,
            entry_price=entry_px,
            stop_price=stop_px,
            take_profit_price=tp_px,
            tp_mode=tp_mode,
            tp1_price=tp1_px,
            tp2_price=tp2_px,
            requested_leverage=req_lev,
            requested_risk_usd=req_risk_usd,
            thesis_one_liner=thesis[:480],
            tg_verified_completion=bool(eval_res.get("conditional_completion")),
            scores={
                "risk_multiplier": f"{float(risk_mult) if risk_mult is not None else 1.0:.2f}",
                "fallback_stop": str(fb_flag).lower(),
                "dump_light_trial": str(bool(eval_res.get("dump_light_trial"))).lower(),
                "tp_mode": str(tp_mode),
            },
            source_tag=cid[:60],
            candidate_id=cid,
            trade_horizon=str(eval_res.get("trade_horizon") or "tg_copy"),
            system_tags=list(eval_res.get("system_tags") or ["标准顺势单"]),
        )
        if enqueue is not None:
            return enqueue(req, str(getattr(item, "timestamp_utc", None) or ""))
        ticket = self.create_proposal_ticket(req)
        if ticket.get("lifecycle_stage") == "AWAITING_USER_APPROVAL":
            msg = (
                f"电报正期望白名单自动建票 {ticket['ticket_id']}：{sym} {side.upper()} [{tp_mode}/{req_lev}x] "
                f"入场 {entry_px:.6g} / 止损 {stop_px:.6g} / TP1 {tp1_px} "
                f"（名义 ${ticket['notional_usd']:.2f}，在险 ${ticket['risk_budget_usd']:.2f}）"
            )
            self.db.log_event("CHIEF", "TG_AUTO_TICKET_CREATED", msg, {"ticket_id": ticket["ticket_id"], "candidate_id": cid})
            self.emit_alert(
                "TG_AUTO_TICKET_READY",
                f"电报跟单待批 · {sym} ({side})",
                msg,
                dedup_key=f"tg_auto_tk:{cid}",
                payload={"ticket_id": ticket["ticket_id"], "candidate_id": cid, "tp_mode": tp_mode},
            )
        return ticket

    def apply_tg_followup_event(
        self,
        item: Any,
        call_row: Dict[str, Any],
        plan: Dict[str, Any],
    ) -> Dict[str, Any]:
        """幂等执行电报后续事件：盘中仅响应明确破位/浮亏提前止损 early_cut_loss（与撤单 cancelled），忽略普通浮盈/震荡/TP播报."""
        chat_id = str(getattr(item, "chat_id", None) or call_row.get("chat_id") or "").strip()
        msg_id = str(getattr(item, "message_id", None) or call_row.get("message_id") or call_row.get("call_id") or "").strip()
        root_id = str(
            getattr(item, "root_message_id", None)
            or getattr(item, "reply_to_msg_id", None)
            or call_row.get("root_message_id")
            or ""
        ).strip()
        sym = str(plan.get("symbol") or call_row.get("symbol") or "").upper().strip()
        actions = list(plan.get("mgmt_actions") or ([plan["mgmt_type"]] if plan.get("mgmt_type") else []))
        if not actions:
            return {"skipped": "no_mgmt_action"}

        event_key = f"tgevt:{chat_id or call_row.get('group_name')}:{msg_id}:{'+'.join(actions)}"
        if self.db.has_processed_tg_event(event_key):
            return {"skipped": "duplicate_event", "event_key": event_key}

        pos = self.db.find_open_tg_position(sym, root_message_id=root_id, chat_id=chat_id)
        pending_tk = self.db.find_pending_tg_ticket(sym, root_message_id=root_id, chat_id=chat_id)
        taken: List[str] = []

        if "cancelled" in actions and pending_tk:
            self.db.cancel_pending_ticket(pending_tk["ticket_id"], "tg_event_cancelled")
            taken.append(f"cancelled_ticket:{pending_tk['ticket_id']}")

        if "early_cut_loss" in actions:
            if pos:
                exit_px = float(getattr(item, "reference_price_usd", None) or pos["mark_price"] or pos["entry_price"])
                close_res = self.close_position(
                    pos["position_id"],
                    PositionCloseRequest(exit_price=exit_px, close_fraction=1.0, reason="tg_early_cut_loss"),
                    notify=False,
                )
                taken.append(f"early_cut_loss_closed:{pos['position_id']}")
                self.emit_alert(
                    "TG_EARLY_CUT_LOSS",
                    f"电报破位提前止损 · {pos['symbol']}",
                    f"{pos['symbol']} 收到群主明确破位/浮亏提前离场指令，已市价全平（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）",
                    dedup_key=event_key,
                )
            elif pending_tk:
                self.db.cancel_pending_ticket(pending_tk["ticket_id"], "tg_early_cut_loss_before_fill")
                taken.append(f"cancelled_ticket:{pending_tk['ticket_id']}")

        action_str = ";".join(taken) if taken else "ignored_non_cutloss_chatter"
        self.db.record_processed_tg_event(
            {
                "event_key": event_key,
                "chat_id": chat_id,
                "message_id": msg_id,
                "root_message_id": root_id,
                "symbol": sym,
                "event_type": "+".join(actions),
                "action_taken": action_str,
                "position_id": pos["position_id"] if pos else None,
            }
        )
        self.db.log_event(
            "RISK",
            "TG_FOLLOWUP_APPLIED",
            f"电报后续事件 [{','.join(actions)}] ({sym or 'GENERAL'}) -> {action_str}",
            {"event_key": event_key, "actions": actions, "taken": taken},
        )
        return {
            "ok": True,
            "event_key": event_key,
            "taken": taken,
            "ignored": len(taken) == 0,
            "action_taken": action_str,
        }

    def expire_stale_tickets(self) -> int:
        """将已超过 expires_at_utc 的待批工单标为 EXPIRED，防止僵尸排队."""
        now_iso = now_utc_iso()
        with self.db._lock, self.db._connect() as conn:
            rows = conn.execute(
                """
                SELECT ticket_id, symbol FROM tickets
                WHERE lifecycle_stage = 'AWAITING_USER_APPROVAL' AND expires_at_utc <= ?
                """,
                (now_iso,),
            ).fetchall()
            if not rows:
                return 0
            conn.execute(
                """
                UPDATE tickets
                SET lifecycle_stage = 'EXPIRED'
                WHERE lifecycle_stage = 'AWAITING_USER_APPROVAL' AND expires_at_utc <= ?
                """,
                (now_iso,),
            )
        expired_ids = [r["ticket_id"] for r in rows]
        self.db.log_event(
            "CHIEF",
            "TICKET_EXPIRED",
            f"清理 {len(expired_ids)} 张超时未批票据：{', '.join(expired_ids[:5])}",
            {"ticket_ids": expired_ids},
        )
        return len(expired_ids)

    def expire_stale_tg_reviews(self, max_age_hours: float = 24.0) -> int:
        """自动过期超过 24h 的陈旧 TG 待复核单，并归档非可执行的 GENERAL 推广/播报水消息."""
        now_dt = datetime.now(TZ_UTC)
        now_iso = now_dt.isoformat(timespec="seconds").replace("+00:00", "Z")
        cutoff_iso = (now_dt - timedelta(hours=float(max_age_hours))).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self.db._lock, self.db._connect() as conn:
            cur1 = conn.execute(
                """
                UPDATE tg_signal_reviews
                SET status = 'expired',
                    resolved_note = 'auto_expired_24h',
                    resolved_at_utc = ?
                WHERE status = 'pending' AND julianday(created_at_utc) <= julianday(?)
                """,
                (now_iso, cutoff_iso),
            )
            cur2 = conn.execute(
                """
                UPDATE tg_signal_reviews
                SET status = 'ignored_chatter',
                    resolved_note = 'auto_filtered_non_actionable',
                    resolved_at_utc = ?
                WHERE status = 'pending'
                  AND upper(symbol) = 'GENERAL'
                  AND (
                      reason LIKE 'management_action:%'
                      OR raw_text LIKE '%进群%'
                      OR raw_text LIKE '%進群%'
                      OR raw_text LIKE '%内部群%'
                      OR raw_text LIKE '%小助理%'
                      OR raw_text LIKE '%助理老师%'
                      OR raw_text LIKE '%吃肉%'
                  )
                """,
                (now_iso,),
            )
            changed = int((cur1.rowcount or 0) + (cur2.rowcount or 0))
        if changed > 0:
            self.db.log_event(
                "CHIEF",
                "TG_REVIEWS_PRUNED",
                f"自动清理 {changed} 条过期或无效推广/GENERAL 播报类 TG 待复核条目",
                {"expired": int(cur1.rowcount or 0), "ignored_chatter": int(cur2.rowcount or 0)},
            )
        return changed

    def update_mark_prices(
        self,
        price_map: Dict[str, float],
        onchain_signals: Optional[Dict[str, Dict[str, Any]]] = None,
        now_utc: Optional[datetime] = None,
        *,
        require_fresh_quotes: bool = False,
        funding_rates: Optional[Dict[str, float]] = None,
    ) -> List[Dict[str, Any]]:
        """更新持仓最新标记价，处理永续小时资金费、保护止损、multi_tp TP1/TP2 自动推保本、规则#3 2x自动出本+BE、R3赢家卖出/24h退出与 PASS 踏空跟踪."""
        alerts: List[Dict[str, Any]] = []
        raw_map: Dict[str, float] = {}
        upper_map: Dict[str, float] = {}
        for k, v in (price_map or {}).items():
            if v and float(v) > 0:
                fv = float(v)
                raw_map[str(k).upper()] = fv
                raw_map[str(k).lower()] = fv
                upper_map[str(k).upper()] = fv

        ref_now = now_utc or datetime.now(TZ_UTC)
        open_positions = self.db.list_positions(status="open")
        for pos in open_positions:
            sym = pos["symbol"].upper()
            addr = str(pos.get("address") or "").lower()
            pos_id = pos["position_id"]

            if require_fresh_quotes:
                new_px = price_map.get(instrument_key(pos))
                if new_px is None or not math.isfinite(new_px) or new_px <= 0:
                    continue
            elif addr and addr in raw_map:
                new_px = raw_map[addr]
            elif sym in raw_map:
                new_px = raw_map[sym]
            else:
                new_px = None

            if new_px is not None and new_px > 0 and (
                pos.get("mark_price") is None or abs(float(pos["mark_price"]) - float(new_px)) > 1e-12
            ):
                with self.db._lock, self.db._connect() as conn:
                    conn.execute("UPDATE positions SET mark_price = ? WHERE position_id = ?", (new_px, pos_id))

            cur_px = float(new_px) if (new_px is not None and new_px > 0) else float(pos["mark_price"])
            entry_px = float(pos["entry_price"])
            is_long = pos["side"] == "long"
            stop_px = float(pos["stop_price"])
            is_meme = pos["venue"] == "onchain_meme"
            chain_lc = str(pos.get("chain") or "").strip().lower()
            prev_peak = float(pos.get("peak_price") or entry_px)
            peak_px = max(prev_peak, cur_px) if (new_px is not None and new_px > 0) else max(prev_peak, entry_px)
            if new_px is not None and new_px > 0 and (
                pos.get("peak_price") is None or peak_px > float(pos["peak_price"]) + 1e-18
            ):
                with self.db._lock, self.db._connect() as conn:
                    conn.execute("UPDATE positions SET peak_price = ? WHERE position_id = ?", (peak_px, pos_id))
                pos["peak_price"] = peak_px

            # 0. 永续持仓按整小时幂等结算资金费率（多头支付正费率，空头收取正费率）
            if not is_meme and funding_rates and sym in funding_rates:
                hr_pct = funding_rates.get(sym)
                if hr_pct is not None and math.isfinite(float(hr_pct)) and cur_px > 0:
                    funding_bucket_acct_id: Optional[str] = None
                    funding_delta_applied = 0.0
                    with self.db._lock, self.db._connect() as conn:
                        fstate = conn.execute(
                            "SELECT last_accrued_utc, cumulative_funding_usd FROM position_funding_state WHERE position_id = ?",
                            (pos_id,),
                        ).fetchone()
                        last_str = fstate["last_accrued_utc"] if fstate else str(pos["opened_at_utc"])
                        prev_cum = float(fstate["cumulative_funding_usd"]) if fstate else 0.0
                        try:
                            last_dt = datetime.fromisoformat(last_str.replace("Z", "+00:00")).astimezone(TZ_UTC)
                        except ValueError:
                            last_dt = ref_now
                        elapsed_hours = int((ref_now - last_dt).total_seconds() // 3600)
                        if fstate is None:
                            elapsed_hours = min(elapsed_hours, 24)
                        if elapsed_hours >= 1:
                            notional_now = float(pos["remaining_size_units"]) * cur_px
                            rate = float(hr_pct) / 100.0
                            funding_delta = round((-1.0 if is_long else 1.0) * notional_now * rate * elapsed_hours, 4)
                            next_dt = (last_dt + timedelta(hours=elapsed_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO position_funding_state
                                    (position_id, last_accrued_utc, cumulative_funding_usd)
                                VALUES (?, ?, ?)
                                """,
                                (pos_id, next_dt, round(prev_cum + funding_delta, 4)),
                            )
                            if abs(funding_delta) > 0:
                                cst_today = now_shanghai_iso()[:10]
                                utc_now_str = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")
                                conn.execute(
                                    "UPDATE positions SET realized_pnl_usd = round(realized_pnl_usd + ?, 4) WHERE position_id = ?",
                                    (funding_delta, pos_id),
                                )
                                acc = conn.execute("SELECT * FROM account_state WHERE id = 1").fetchone()
                                daily_pnl = float(acc["daily_realized_pnl_usd"]) if acc["daily_pnl_date"] == cst_today else 0.0
                                conn.execute(
                                    """
                                    UPDATE account_state
                                    SET cash_balance_usd = round(cash_balance_usd + ?, 4),
                                        realized_pnl_usd = round(realized_pnl_usd + ?, 4),
                                        daily_realized_pnl_usd = ?,
                                        daily_pnl_date = ?,
                                        updated_at_utc = ?
                                    WHERE id = 1
                                    """,
                                    (funding_delta, funding_delta, round(daily_pnl + funding_delta, 4), cst_today, utc_now_str),
                                )
                                f_acct_id = classify_account_id(
                                    str(pos.get("venue") or ""),
                                    str(pos.get("strategy_leg") or "manual"),
                                    str(pos.get("chain") or ""),
                                )
                                b_acc = self.db.ensure_bucket_account(f_acct_id, conn=conn)
                                b_daily = float(b_acc["daily_realized_pnl_usd"]) if b_acc["daily_pnl_date"] == cst_today else 0.0
                                conn.execute(
                                    """
                                    UPDATE bucket_accounts
                                    SET cash_balance_usd = round(cash_balance_usd + ?, 4),
                                        realized_pnl_usd = round(realized_pnl_usd + ?, 4),
                                        daily_realized_pnl_usd = ?,
                                        daily_pnl_date = ?,
                                        updated_at_utc = ?
                                    WHERE account_id = ?
                                    """,
                                    (funding_delta, funding_delta, round(b_daily + funding_delta, 4), cst_today, utc_now_str, f_acct_id),
                                )
                                funding_bucket_acct_id = f_acct_id
                                funding_delta_applied = funding_delta
                    if funding_bucket_acct_id:
                        self.db.record_bucket_equity_snapshot(
                            funding_bucket_acct_id, f"资金费率 {sym} ({funding_delta_applied:+.4f})"
                        )

            # 0b. Hook 白名单限售路由兜底：若信号/pricing 已暴露 hook_limited 或第三方限售路由，立即按归零记损平仓，严禁再触发翻倍出本
            if is_meme and onchain_signals:
                sig_pre = (
                    onchain_signals.get(instrument_key(pos))
                    if require_fresh_quotes
                    else onchain_signals.get(addr) or onchain_signals.get(sym)
                )
                pricing_pre = sig_pre.get("pricing") if isinstance(sig_pre, dict) else None
                if sig_pre and (
                    (isinstance(pricing_pre, dict) and pricing_pre.get("hook_limited") is True)
                    or _is_sim_whitelisted_router_restricted(pricing_pre)
                    or _is_sim_whitelisted_router_restricted(sig_pre)
                ):
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(
                            exit_price=cur_px if cur_px > 0 else None,
                            close_fraction=1.0,
                            reason="hook_whitelisted_router_loss",
                        ),
                        notify=False,
                    )
                    msg = f"{sym} 命中 Hook 白名单限售路由 (hook_limited / whitelisted_router)，无法无许可卖出，已按归零全平记损（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                    self.emit_alert("HOOK_WHITELISTED_LOSS", f"白名单路由归零止损 · {sym}", msg, dedup_key=f"hookloss:{pos_id}")
                    alerts.append({"type": "HOOK_WHITELISTED_LOSS", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue

            # 0c. Elysium Quorum paper_trader 对齐出场优先级:
            # hook/LP 红线 -> 即时跟卖(>=50%, 0m延迟) -> -40%止损 -> 2.0x抽本(principal_extracted=1)
            # -> +50%后/抽本后 35%移动回撤 -> 24h未达+50%滞涨清仓 -> 72h最长持仓
            if is_meme and chain_lc == "elysium":
                ely_signals = onchain_signals or {}
                sig_info = ely_signals.get(instrument_key(pos)) if require_fresh_quotes else ely_signals.get(addr) or ely_signals.get(sym)
                if sig_info and bool(sig_info.get("lp_pulled")):
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="r5_lp_pulled_exit"),
                        notify=False,
                    )
                    msg = f"{sym} 检测到撤池异常 (lp_pulled=True)，已立即全平撤离（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                    self.emit_alert("R5_LP_PULLED_EXIT", f"撤池紧急平仓 · {sym}", msg, dedup_key=f"r5lppull:{pos_id}")
                    alerts.append({"type": "R5_LP_PULLED_EXIT", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue

                cfg_ely = load_risk_limits()
                ely_limits = cfg_ely.get("perp_desk_limits", {})
                opened_dt: Optional[datetime] = None
                try:
                    opened_dt = datetime.fromisoformat(str(pos["opened_at_utc"]).replace("Z", "+00:00"))
                    if opened_dt.tzinfo is None:
                        opened_dt = opened_dt.replace(tzinfo=TZ_UTC)
                except Exception:
                    opened_dt = None
                age_minutes = ((ref_now - opened_dt).total_seconds() / 60.0) if opened_dt is not None else 0.0
                age_hours = age_minutes / 60.0

                follow_enabled = bool(ely_limits.get("elysium_enable_follow_sell", True))
                min_hold_min = float(ely_limits.get("elysium_follow_sell_min_hold_minutes", 0.0))
                if follow_enabled and sig_info:
                    exit_ratio = _true_origin_exit_ratio(sig_info.get("sell_intel"))
                    if exit_ratio is not None and exit_ratio >= 0.50 and age_minutes >= min_hold_min:
                        close_res = self.close_position(
                            pos_id,
                            PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="ely_follow_sell_exit"),
                            notify=False,
                        )
                        msg = (
                            f"{sym} 持仓 {age_minutes:.1f}m，原触发团伙真清仓比例达 {exit_ratio * 100:.1f}% (>=50%)，"
                            f"触发 Elysium 立即跟卖全平（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                        )
                        self.emit_alert("ELY_FOLLOW_SELL_EXIT", f"Elysium 聪明钱跟卖 · {sym}", msg, dedup_key=f"elyfollow:{pos_id}")
                        alerts.append({"type": "ELY_FOLLOW_SELL_EXIT", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                        continue

                if new_px is not None and new_px > 0 and is_long:
                    hard_40 = round(entry_px * elysium_stop_multiplier(cfg_ely), 12)
                    eff_stop = max(stop_px, hard_40)
                    if cur_px <= eff_stop:
                        hit_hard_40 = cur_px <= hard_40 + 1e-12
                        reason = "ely_hard_stop_40pct" if hit_hard_40 else "protective_stop_triggered"
                        close_res = self.close_position(
                            pos_id,
                            PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason=reason),
                            notify=False,
                        )
                        msg = f"{sym} 触及{'-40%硬止损' if hit_hard_40 else '保护止损'} {eff_stop:.6g}（标记 {cur_px:.6g}），已模拟全平（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                        self.emit_alert("STOP_TRIGGERED", f"止损触发 · {sym}", msg, dedup_key=f"stop:{pos_id}")
                        alerts.append({"type": "STOP_TRIGGERED", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                        continue

                    extract_mult = onchain_extract_multiple("elysium", cfg_ely)
                    if not pos["principal_extracted"] and cur_px >= entry_px * extract_mult * (1.0 - 1e-9):
                        close_res = self.close_position(
                            pos_id,
                            PositionCloseRequest(exit_price=cur_px, close_fraction=0.5, reason="r5_2x_principal_extract"),
                        )
                        with self.db._lock, self.db._connect() as conn:
                            conn.execute("UPDATE positions SET principal_extracted = 1 WHERE position_id = ?", (pos_id,))
                        msg = f"{sym} 已达成本 {cur_px / entry_px:.2f} 倍（触发 2x 卖一半抽回本金，剩余半仓由 35% 移动回撤保护）"
                        self.emit_alert("RULE_3_DOUBLE_EXTRACT_PRINCIPAL", f"规则#3 自动翻倍出本 · {sym}", msg, dedup_key=f"rule3:{pos_id}")
                        alerts.append(
                            {
                                "type": "RULE_3_DOUBLE_EXTRACT_PRINCIPAL",
                                "position_id": pos_id,
                                "symbol": sym,
                                "entry_price": entry_px,
                                "mark_price": cur_px,
                                "message": msg,
                                "detail": close_res,
                            }
                        )
                        continue

                    trail_arm_mult = 1.0 + float(ely_limits.get("elysium_trail_arm_pct", 50.0)) / 100.0
                    trail_dd_mult = 1.0 - float(ely_limits.get("elysium_trail_drawdown_pct", 35.0)) / 100.0
                    if (bool(pos["principal_extracted"]) or peak_px >= entry_px * trail_arm_mult * (1.0 - 1e-12)) and cur_px <= peak_px * trail_dd_mult * (1.0 + 1e-12):
                        close_res = self.close_position(
                            pos_id,
                            PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="ely_trail_drawdown_35pct"),
                            notify=False,
                        )
                        msg = f"{sym} 最高价 {peak_px:.6g} 后回撤超 35%（现价 {cur_px:.6g}），触发移动止盈全平（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                        self.emit_alert("ELY_TRAIL_DRAWDOWN_35PCT", f"Elysium 35%移动回撤 · {sym}", msg, dedup_key=f"elytrail:{pos_id}")
                        alerts.append({"type": "ELY_TRAIL_DRAWDOWN_35PCT", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                        continue

                trail_arm_mult = 1.0 + float(ely_limits.get("elysium_trail_arm_pct", 50.0)) / 100.0
                stale_hours = float(ely_limits.get("elysium_stale_hours", 24.0))
                max_hold_hours = float(ely_limits.get("elysium_max_hold_hours", 72.0))
                if opened_dt is not None and age_hours >= stale_hours and peak_px < entry_px * trail_arm_mult * (1.0 - 1e-12):
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="ely_24h_stale_exit"),
                        notify=False,
                    )
                    msg = f"{sym} 持仓满 {stale_hours:g} 小时且最高未达 +50%（峰值 {peak_px:.6g}），触发滞涨清仓（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                    self.emit_alert("ELY_24H_STALE_EXIT", f"Elysium 24h滞涨清仓 · {sym}", msg, dedup_key=f"elystale:{pos_id}")
                    alerts.append({"type": "ELY_24H_STALE_EXIT", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue

                if opened_dt is not None and age_hours >= max_hold_hours:
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="ely_72h_max_hold"),
                        notify=False,
                    )
                    msg = f"{sym} 持仓满 {max_hold_hours:g} 小时上限，触发最长持仓平仓（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                    self.emit_alert("ELY_72H_MAX_HOLD", f"Elysium 72h最长持仓 · {sym}", msg, dedup_key=f"elymaxhold:{pos_id}")
                    alerts.append({"type": "ELY_72H_MAX_HOLD", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue
                continue

            # 1. 最先检查保护止损（R5：链上未出本前叠加 -45% 硬止损底线）
            if new_px is not None and new_px > 0:
                eff_stop = stop_px
                hard_45 = round(entry_px * 0.55, 12)
                if is_meme and is_long and not pos["principal_extracted"] and hard_45 > eff_stop:
                    eff_stop = hard_45
                hit_stop = (is_long and cur_px <= eff_stop) or (not is_long and cur_px >= eff_stop)
                if hit_stop:
                    hit_hard_45 = is_meme and is_long and not pos["principal_extracted"] and cur_px <= hard_45 + 1e-12
                    reason = "r5_hard_stop_45pct" if hit_hard_45 else "protective_stop_triggered"
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason=reason),
                        notify=False,
                    )
                    msg = f"{sym} 触及{'-45%硬止损 (R5)' if hit_hard_45 else '保护止损'} {eff_stop:.6g}（标记 {cur_px:.6g}），已模拟全平（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                    self.emit_alert("STOP_TRIGGERED", f"止损触发 · {sym}", msg, dedup_key=f"stop:{pos_id}")
                    alerts.append({"type": "STOP_TRIGGERED", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue

            # 2. 检查 multi_tp（TP1 自动减半推保本 / TP2 全平）或永续 single_tp
            tp_mode = pos.get("tp_mode") or "single_tp"
            tp1_px = float(pos["tp1_price"]) if pos.get("tp1_price") is not None else None
            tp2_px = float(pos["tp2_price"]) if pos.get("tp2_price") is not None else None
            tp1_done = int(pos.get("tp1_done") or 0)

            if new_px is not None and new_px > 0 and tp_mode == "multi_tp":
                if tp2_px is not None and ((is_long and cur_px >= tp2_px) or (not is_long and cur_px <= tp2_px)):
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="tp2_full_take_profit"),
                        notify=False,
                    )
                    msg = f"{sym} 命中 TP2 ({tp2_px:.6g}) 全平止盈（本腿净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                    self.emit_alert("TP2_TRIGGERED", f"TP2 止盈 · {sym}", msg, dedup_key=f"tp2:{pos_id}")
                    alerts.append({"type": "TP2_TRIGGERED", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue

                if not tp1_done and tp1_px is not None and ((is_long and cur_px >= tp1_px) or (not is_long and cur_px <= tp1_px)):
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(exit_price=cur_px, close_fraction=0.5, reason="tp1_partial_50pct"),
                        notify=False,
                    )
                    with self.db._lock, self.db._connect() as conn:
                        conn.execute("UPDATE positions SET tp1_done = 1 WHERE position_id = ?", (pos_id,))
                    if close_res["status"] == "open":
                        try:
                            if pos.get("strategy_leg") == "tg":
                                cfg_perp = load_risk_limits().get("perp_desk_limits", {})
                                fee_buf = float(cfg_perp.get("tg_be_fee_buffer_pct", 0.12)) / 100.0
                                fee_be_stop = round(
                                    entry_px * (1.0 + fee_buf) if is_long else entry_px * (1.0 - fee_buf),
                                    12,
                                )
                                self.manage_position(
                                    pos_id,
                                    PositionManageRequest(
                                        action="tighten_stop",
                                        stop_price=fee_be_stop,
                                        reason="tg_tp1_auto_fee_be",
                                    ),
                                )
                            else:
                                self.manage_position(
                                    pos_id,
                                    PositionManageRequest(action="move_be", reason="auto_be_after_tp1"),
                                )
                        except ValueError:
                            pass
                    msg = f"{sym} 命中 TP1 ({tp1_px:.6g}) 已自动减半 50% 并推保本止损"
                    self.emit_alert("TP1_PARTIAL_BE", f"TP1 减半推保本 · {sym}", msg, dedup_key=f"tp1:{pos_id}")
                    alerts.append({"type": "TP1_PARTIAL_BE", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue

            elif new_px is not None and new_px > 0 and tp_mode == "single_tp" and not is_meme and pos.get("take_profit_price") is not None:
                tp_single = float(pos["take_profit_price"])
                if (is_long and cur_px >= tp_single) or (not is_long and cur_px <= tp_single):
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="single_tp_triggered"),
                    )
                    msg = f"{sym} 命中单目标止盈 {tp_single:.6g} 全平（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                    self.emit_alert("TP_TRIGGERED", f"止盈触发 · {sym}", msg, dedup_key=f"tp:{pos_id}")
                    alerts.append({"type": "TP_TRIGGERED", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue

            # 3. 个人规则#3：涨至入场成本指定倍数（Robinhood 默认 2.08x，其他链 2.0x）自动卖出一半收回本金，并将剩余半仓设为保本保护
            extract_mult = onchain_extract_multiple(pos.get("chain"))
            if new_px is not None and new_px > 0 and is_long and not pos["principal_extracted"] and cur_px >= entry_px * extract_mult * (1.0 - 1e-9):
                close_res = self.close_position(
                    pos_id,
                    PositionCloseRequest(exit_price=cur_px, close_fraction=0.5, reason="rule3_auto_2x_extract_principal"),
                )
                with self.db._lock, self.db._connect() as conn:
                    conn.execute("UPDATE positions SET principal_extracted = 1 WHERE position_id = ?", (pos_id,))
                if close_res["status"] == "open":
                    try:
                        self.manage_position(
                            pos_id,
                            PositionManageRequest(action="move_be", reason="rule3_auto_be_after_2x"),
                        )
                    except ValueError:
                        pass
                msg = f"{sym} 已达成本 {cur_px / entry_px:.2f} 倍（触发个人规则#3：已自动卖出 50% 收回本金并将剩余仓位推至保本）"
                self.emit_alert("RULE_3_DOUBLE_EXTRACT_PRINCIPAL", f"规则#3 自动翻倍出本 · {sym}", msg, dedup_key=f"rule3:{pos_id}")
                alerts.append(
                    {
                        "type": "RULE_3_DOUBLE_EXTRACT_PRINCIPAL",
                        "position_id": pos_id,
                        "symbol": sym,
                        "entry_price": entry_px,
                        "mark_price": cur_px,
                        "message": msg,
                        "detail": close_res,
                    }
                )
                continue

            # 4. 链上出场：废除 sellers_exited>=2 绝对人数误平；撤池立即保护退出；
            # 默认启用基于 QUORUM sell_intel 的跟卖：仅当原触发团伙真清仓/止损退出比例 origin_exited_ratio >= 0.50
            # （剔除 double_extract 翻倍出本 / profit_trim 赚钱减仓）且持仓满 5 分钟才触发全平（可在 risk_limits 关闭改跑 R5 固定回测）
            if is_meme:
                signals = onchain_signals or {}
                sig_info = signals.get(instrument_key(pos)) if require_fresh_quotes else signals.get(addr) or signals.get(sym)
                opened_dt: Optional[datetime] = None
                try:
                    opened_dt = datetime.fromisoformat(str(pos["opened_at_utc"]).replace("Z", "+00:00"))
                except Exception:
                    opened_dt = None
                age_minutes = ((ref_now - opened_dt).total_seconds() / 60.0) if opened_dt is not None else 0.0

                if sig_info and bool(sig_info.get("lp_pulled")):
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="r5_lp_pulled_exit"),
                        notify=False,
                    )
                    msg = f"{sym} 检测到撤池异常 (lp_pulled=True)，已立即全平撤离（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                    self.emit_alert("R5_LP_PULLED_EXIT", f"撤池紧急平仓 · {sym}", msg, dedup_key=f"r5lppull:{pos_id}")
                    alerts.append({"type": "R5_LP_PULLED_EXIT", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue

                if sig_info:
                    chain_lc = str(pos.get("chain") or "").strip().lower()
                    perp_limits = load_risk_limits().get("perp_desk_limits", {})
                    if chain_lc == "robinhood":
                        follow_enabled = bool(perp_limits.get("robinhood_enable_follow_sell", True))
                    elif chain_lc == "elysium":
                        follow_enabled = bool(perp_limits.get("elysium_enable_follow_sell", True))
                    else:
                        follow_enabled = True
                    if follow_enabled:
                        exit_ratio = _true_origin_exit_ratio(sig_info.get("sell_intel"))
                        if exit_ratio is not None and exit_ratio >= 0.50 and age_minutes >= 5.0:
                            close_res = self.close_position(
                                pos_id,
                                PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="sell_intel_origin_exit"),
                                notify=False,
                            )
                            msg = (
                                f"{sym} 持仓已满 {age_minutes:.1f}m 且原触发团伙真清仓比例达 {exit_ratio * 100:.1f}% (>=50%)，"
                                f"触发 sell_intel 跟卖全平并入复盘（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                            )
                            self.emit_alert("SELL_INTEL_ORIGIN_EXIT", f"原团伙半数清仓离场 · {sym}", msg, dedup_key=f"sellintel:{pos_id}")
                            alerts.append({"type": "SELL_INTEL_ORIGIN_EXIT", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                            continue

                if opened_dt is not None and (ref_now - opened_dt) >= timedelta(hours=48):
                    close_res = self.close_position(
                        pos_id,
                        PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="r5_48h_time_stop"),
                        notify=False,
                    )
                    msg = f"{sym} 持仓已满 48 小时，触发 R5 时间止损自动平仓并写入复盘（净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）"
                    self.emit_alert("R5_TIME_STOP", f"R5 48h 时间止损 · {sym}", msg, dedup_key=f"r5time:{pos_id}")
                    alerts.append({"type": "R5_TIME_STOP", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                    continue

            # 4b. 电报黄金推保本触发器（single_tp +2.8% / Bull multi_tp +5.0% -> 移至含费保本位：多*1.0012 / 空*0.9988）
            if pos.get("strategy_leg") == "tg" and new_px is not None and new_px > 0 and not int(pos.get("be_moved") or 0):
                cfg_perp = load_risk_limits().get("perp_desk_limits", {})
                fav_pct = (
                    ((cur_px - entry_px) / entry_px * 100.0)
                    if is_long
                    else ((entry_px - cur_px) / entry_px * 100.0)
                )
                be_trigger_pct = (
                    float(cfg_perp.get("tg_bull_multi_tp_be_move_pct", 5.0))
                    if tp_mode == "multi_tp"
                    else float(cfg_perp.get("tg_auto_be_move_pct", 2.8))
                )
                if fav_pct >= be_trigger_pct - 1e-9:
                    fee_buf = float(cfg_perp.get("tg_be_fee_buffer_pct", 0.12)) / 100.0
                    fee_be_stop = round(
                        entry_px * (1.0 + fee_buf) if is_long else entry_px * (1.0 - fee_buf),
                        12,
                    )
                    try:
                        self.manage_position(
                            pos_id,
                            PositionManageRequest(
                                action="tighten_stop",
                                stop_price=fee_be_stop,
                                reason=f"tg_auto_fee_be_{fav_pct:.2f}pct",
                            ),
                        )
                        msg = (
                            f"{sym} 电报跟单顺向浮盈 {fav_pct:+.2f}% 达到 {be_trigger_pct:.1f}% 甜点区，"
                            f"已自动将止损推至含费保本位 {fee_be_stop:.6g}"
                        )
                        self.emit_alert("TG_AUTO_BE_MOVED", f"电报黄金推保本 · {sym}", msg, dedup_key=f"tgbe:{pos_id}")
                        alerts.append(
                            {
                                "type": "TG_AUTO_BE_MOVED",
                                "position_id": pos_id,
                                "symbol": sym,
                                "stop_price": fee_be_stop,
                                "message": msg,
                            }
                        )
                    except ValueError:
                        pass

            # 5. 电报跟单 72h 僵尸单超时自动平仓与强提醒兜底（防止群主装死导致长期挂成 open）
            if pos.get("strategy_leg") == "tg":
                max_tg_hours = float(load_risk_limits().get("perp_desk_limits", {}).get("tg_max_holding_hours", 72.0))
                try:
                    opened_dt = datetime.fromisoformat(str(pos["opened_at_utc"]).replace("Z", "+00:00"))
                    if (ref_now - opened_dt) >= timedelta(hours=max_tg_hours):
                        close_res = self.close_position(
                            pos_id,
                            PositionCloseRequest(exit_price=cur_px, close_fraction=1.0, reason="tg_72h_zombie_timeout"),
                            notify=False,
                        )
                        msg = (
                            f"{sym} 电报跟单持仓已达 {max_tg_hours:.0f} 小时上限，触发僵尸单超时强平"
                            f"（标记 {cur_px:.6g}，净盈亏 ${close_res['leg_net_pnl_usd']:+.2f}）并写入复盘"
                        )
                        self.emit_alert("TG_ZOMBIE_TIMEOUT", f"电报 72h 僵尸单超时平仓 · {sym}", msg, dedup_key=f"tgzombie:{pos_id}")
                        alerts.append({"type": "TG_ZOMBIE_TIMEOUT", "position_id": pos_id, "symbol": sym, "message": msg, "detail": close_res})
                        continue
                except Exception:
                    pass

        if upper_map:
            self.db.update_radar_passes_prices(upper_map)
        return alerts

    def close_position(self, position_id: str, req: PositionCloseRequest, *, notify: bool = True) -> Dict[str, Any]:
        with self.db._lock, self.db._connect() as conn:
            row = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
            if not row:
                raise ValueError(f"未找到持仓: {position_id}")
            pos_snap = dict(row)
            if pos_snap["status"] != "open":
                raise ValueError(f"持仓 {position_id} 已平仓")

        planned_exit_pre = float(req.exit_price if req.exit_price is not None else pos_snap["mark_price"])
        sim_sell: Optional[Dict[str, Any]] = None
        if pos_snap["venue"] == "onchain_meme" and pos_snap.get("address"):
            sim_sell = fetch_quorum_quote_sim(
                pos_snap["chain"],
                str(pos_snap["address"]),
                amount_usd=max(10.0, float(pos_snap["remaining_size_units"]) * float(req.close_fraction) * planned_exit_pre),
                side="sell",
            )

        with self.db._lock, self.db._connect() as conn:
            row = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
            if not row:
                raise ValueError(f"未找到持仓: {position_id}")
            pos = dict(row)
            if pos["status"] != "open":
                raise ValueError(f"持仓 {position_id} 已平仓")

            planned_exit = float(req.exit_price if req.exit_price is not None else pos["mark_price"])
            entry_px_pos = float(pos["entry_price"])
            is_meme_addr = pos["venue"] == "onchain_meme" and bool(pos.get("address"))
            sim_rt_loss = (
                float(sim_sell["roundtrip_loss_pct"])
                if (sim_sell and sim_sell.get("roundtrip_loss_pct") is not None)
                else None
            )
            sim_router_restricted = _is_sim_whitelisted_router_restricted(sim_sell)
            is_whitelisted_honeypot_close = is_meme_addr and (
                req.reason == "hook_whitelisted_router_loss"
                or sim_router_restricted
                or bool(sim_sell and sim_sell.get("hook_limited") is True)
            )
            effective_reason = "hook_whitelisted_router_loss" if is_whitelisted_honeypot_close else req.reason
            is_explicit_untradable = is_meme_addr and (
                is_whitelisted_honeypot_close
                or bool(sim_sell and sim_sell.get("ok") and sim_sell.get("tradable") is False)
            )
            is_lp_pulled_no_quote = is_meme_addr and req.reason == "r5_lp_pulled_exit" and (
                not sim_sell
                or not sim_sell.get("ok")
                or not sim_sell.get("tradable")
                or sim_router_restricted
                or bool(sim_sell.get("hook_limited") is True)
                or not sim_sell.get("sell_price")
                or float(sim_sell.get("sell_price") or 0.0) <= 0
                or (sim_rt_loss is not None and sim_rt_loss >= 80.0)
                or (planned_exit >= entry_px_pos if pos["side"] == "long" else planned_exit <= entry_px_pos)
            )
            if is_lp_pulled_no_quote or is_explicit_untradable:
                fill_exit = 0.0
                slip_bps = 10000.0
                eff_qmode = "untradable_zero_residual"
                eff_rt_loss = 100.0
            elif sim_sell and sim_sell.get("ok") and sim_sell.get("sell_price") and float(sim_sell["sell_price"]) > 0:
                fill_exit = float(sim_sell["sell_price"])
                slip_bps = round(max(0.0, (planned_exit - fill_exit) / max(1e-12, planned_exit) * 10000.0), 2) if pos["side"] == "long" else 15.0
                eff_qmode = str(sim_sell.get("quote_mode") or "eth_call_quote_sim")
                eff_rt_loss = sim_rt_loss
            elif sim_sell and sim_sell.get("ok") and sim_sell.get("sell_slippage_pct") is not None:
                sell_slip = max(0.0, float(sim_sell["sell_slippage_pct"]))
                slip_bps = round(sell_slip * 100.0, 2)
                fill_exit = (
                    planned_exit * max(0.01, 1.0 - sell_slip / 100.0)
                    if pos["side"] == "long"
                    else planned_exit * (1.0 + sell_slip / 100.0)
                )
                eff_qmode = str(sim_sell.get("quote_mode") or "eth_call_quote_sim")
                eff_rt_loss = sim_rt_loss
            else:
                slip_bps = 15.0 if pos["venue"] == "onchain_meme" else 2.5
                fill_exit = (
                    planned_exit * (1.0 - slip_bps / 10000.0)
                    if pos["side"] == "long"
                    else planned_exit * (1.0 + slip_bps / 10000.0)
                )
                eff_qmode = "fallback_0.15pct_est" if pos["venue"] == "onchain_meme" else "hl_perp_2.5bps_est"
                eff_rt_loss = None

            if (
                is_meme_addr
                and req.reason == "r5_lp_pulled_exit"
                and eff_qmode != "untradable_zero_residual"
                and (fill_exit >= entry_px_pos if pos["side"] == "long" else fill_exit <= entry_px_pos)
            ):
                fill_exit = 0.0
                slip_bps = 10000.0
                eff_qmode = "untradable_zero_residual"
                eff_rt_loss = 100.0
            close_units = (
                float(pos["remaining_size_units"])
                if is_whitelisted_honeypot_close
                else round(float(pos["remaining_size_units"]) * float(req.close_fraction), 8)
            )
            rem_units = 0.0 if is_whitelisted_honeypot_close else max(0.0, round(float(pos["remaining_size_units"]) - close_units, 8))
            is_full_close = is_whitelisted_honeypot_close or rem_units <= 1e-9 or req.close_fraction >= 0.9999

            if eff_qmode in ("eth_call_quote_sim", "untradable_zero_residual"):
                fee_rate = 0.0
                exit_fee = 0.0 if eff_qmode == "untradable_zero_residual" else round(close_units * fill_exit * fee_rate, 4)
            else:
                fee_rate = 0.003 if pos["venue"] == "onchain_meme" else 0.00045
                exit_fee = round(close_units * fill_exit * fee_rate, 4)
            direction = 1.0 if pos["side"] == "long" else -1.0
            gross_pnl = (fill_exit - float(pos["entry_price"])) * close_units * direction
            net_leg_pnl = round(gross_pnl - exit_fee, 4)

            released_margin = (
                float(pos["margin_used_usd"])
                if is_full_close
                else round(float(pos["margin_used_usd"]) * float(req.close_fraction), 4)
            )
            new_margin = max(0.0, round(float(pos["margin_used_usd"]) - released_margin, 4))
            new_risk = 0.0 if is_full_close else round(float(pos["risk_budget_usd"]) * (1.0 - float(req.close_fraction)), 4)
            total_realized_pos = round(float(pos["realized_pnl_usd"]) + net_leg_pnl, 4)
            total_fees_pos = round(float(pos["fees_paid_usd"]) + exit_fee, 4)

            principal_flag = int(pos["principal_extracted"])
            if not is_whitelisted_honeypot_close and not is_full_close and fill_exit >= float(pos["entry_price"]) * 1.95 and req.close_fraction >= 0.45:
                principal_flag = 1

            utc_now = now_utc_iso()
            close_ts_utc = str(pos["opened_at_utc"] or utc_now) if is_whitelisted_honeypot_close else utc_now
            cst_today = now_shanghai_iso()[:10]
            new_status = "closed" if is_full_close else "open"

            conn.execute(
                """
                UPDATE positions
                SET status = ?, remaining_size_units = ?, mark_price = ?, margin_used_usd = ?,
                    risk_budget_usd = ?, fees_paid_usd = ?, realized_pnl_usd = ?,
                    principal_extracted = ?, closed_at_utc = ?
                WHERE position_id = ?
                """,
                (
                    new_status,
                    0.0 if is_full_close else rem_units,
                    round(fill_exit, 12),
                    new_margin,
                    new_risk,
                    total_fees_pos,
                    total_realized_pos,
                    principal_flag,
                    close_ts_utc if is_full_close else None,
                    position_id,
                ),
            )

            fill_id = f"FILL-{uuid.uuid4().hex[:10].upper()}"
            conn.execute(
                """
                INSERT INTO fills (
                    fill_id, position_id, ticket_id, action, symbol, side, size_units,
                    planned_price, fill_price, slippage_bps, fee_usd, pnl_delta_usd,
                    quote_source, quote_mode, roundtrip_loss_pct, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fill_id,
                    position_id,
                    pos["ticket_id"],
                    "CLOSE" if is_full_close else "PARTIAL_CLOSE",
                    pos["symbol"],
                    "sell" if pos["side"] == "long" else "buy",
                    close_units,
                    planned_exit,
                    round(fill_exit, 12),
                    slip_bps,
                    exit_fee,
                    net_leg_pnl,
                    effective_reason,
                    eff_qmode,
                    eff_rt_loss,
                    close_ts_utc,
                ),
            )

            acc = dict(conn.execute("SELECT * FROM account_state WHERE id = 1").fetchone())
            daily_pnl = float(acc["daily_realized_pnl_usd"]) if acc["daily_pnl_date"] == cst_today else 0.0
            acct_pnl_increment = net_leg_pnl
            new_cash = round(float(acc["cash_balance_usd"]) + released_margin + gross_pnl - exit_fee, 4)
            new_total_realized = round(float(acc["realized_pnl_usd"]) + acct_pnl_increment, 4)
            new_daily_realized = (
                round(daily_pnl, 4)
                if pos["venue"] == "onchain_meme"
                else round(daily_pnl + acct_pnl_increment, 4)
            )

            conn.execute(
                """
                UPDATE account_state
                SET cash_balance_usd = ?, realized_pnl_usd = ?, daily_realized_pnl_usd = ?,
                    daily_pnl_date = ?, updated_at_utc = ?
                WHERE id = 1
                """,
                (new_cash, new_total_realized, new_daily_realized, cst_today, utc_now),
            )
            close_acct_id = classify_account_id(
                str(pos.get("venue") or ""),
                str(pos.get("strategy_leg") or ("spider_onchain" if pos.get("venue") == "onchain_meme" else "manual")),
                str(pos.get("chain") or ""),
            )
            b_acc = self.db.ensure_bucket_account(close_acct_id, conn=conn)
            b_daily = float(b_acc["daily_realized_pnl_usd"]) if b_acc["daily_pnl_date"] == cst_today else 0.0
            new_b_cash = round(float(b_acc["cash_balance_usd"]) + released_margin + gross_pnl - exit_fee, 4)
            new_b_realized = round(float(b_acc["realized_pnl_usd"]) + acct_pnl_increment, 4)
            new_b_daily = round(b_daily + acct_pnl_increment, 4)
            conn.execute(
                """
                UPDATE bucket_accounts
                SET cash_balance_usd = ?, realized_pnl_usd = ?, daily_realized_pnl_usd = ?,
                    daily_pnl_date = ?, updated_at_utc = ?
                WHERE account_id = ?
                """,
                (new_b_cash, new_b_realized, new_b_daily, cst_today, utc_now, close_acct_id),
            )
            j_event = (
                "TP1_PARTIAL"
                if effective_reason == "tp1_partial_50pct"
                else (
                    "STOP_CLOSE"
                    if "stop" in effective_reason
                    else ("CLOSE_ALL" if is_full_close else "REDUCE")
                )
            )
            self.db.append_position_journal(
                position_id,
                {
                    "event": j_event,
                    "action": "close_all" if is_full_close else "reduce",
                    "old_stop": float(pos["stop_price"]),
                    "new_stop": float(pos["stop_price"]),
                    "exit_price": round(fill_exit, 12),
                    "close_fraction": 1.0 if is_whitelisted_honeypot_close else float(req.close_fraction),
                    "realized_pnl_usd": net_leg_pnl,
                    "remaining_units": 0.0 if is_full_close else rem_units,
                    "reason": effective_reason,
                    "ts_utc": close_ts_utc,
                },
                conn=conn,
            )

        self.db.record_equity_snapshot(
            f"{'平仓' if is_full_close else '减仓出本'} {pos['symbol']} ({effective_reason})"
        )
        self.db.record_bucket_equity_snapshot(
            close_acct_id,
            f"{'平仓' if is_full_close else '减仓出本'} {pos['symbol']} ({effective_reason})",
        )
        review = None
        if is_full_close:
            review = create_post_trade_review(self.db, position_id, write_journal=not self.isolated)

        self.db.log_event(
            "FILLS",
            "POSITION_CLOSED" if is_full_close else "POSITION_REDUCED",
            f"{'平仓' if is_full_close else '分批减仓'} {pos['symbol']} {close_units} @ {fill_exit:.6g}（原因：{effective_reason}，本腿净盈亏 ${net_leg_pnl:+.2f}，报价模式={eff_qmode}）",
            {"position_id": position_id, "review": review, "quote_mode": eff_qmode, "roundtrip_loss_pct": eff_rt_loss, "reason": effective_reason},
        )
        if notify:
            self.emit_alert(
                "PAPER_CLOSE_SETTLED",
                f"模拟{'平仓' if is_full_close else '减仓'} · {pos['symbol']}",
                f"策略={pos.get('strategy_leg') or 'desk'} · {close_units} @ {fill_exit:.6g} · {eff_qmode} · 原因={effective_reason} · 净盈亏 ${net_leg_pnl:+.2f}",
                dedup_key=f"close:{position_id}:{fill_id}",
                payload={"position_id": position_id, "fill_id": fill_id, "net_pnl": net_leg_pnl, "quote_mode": eff_qmode, "reason": effective_reason},
                severity="ACTION",
            )
        return {
            "position_id": position_id,
            "status": new_status,
            "fill_price": round(fill_exit, 8),
            "leg_net_pnl_usd": net_leg_pnl,
            "quote_mode": eff_qmode,
            "roundtrip_loss_pct": eff_rt_loss,
            "review": review,
            "account": self.db.get_account_summary(),
        }
