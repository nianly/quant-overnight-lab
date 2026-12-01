"""Scope bot actions and execute them against the paper ledger on fresh quotes."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hmac
import json
import math
import os
import sqlite3
from typing import Any, Callable

from .config import TZ_UTC, effective_perp_limits, get_chain_routing, is_paper_tag_not_block, load_risk_limits, now_utc_iso
from .connectors.hyperliquid import DEFAULT_MAJORS, fetch_candles_and_levels
from .connectors.majors_desk_bridge import fetch_alt_perp_prices
from .connectors.quorum_bridge import (
    elysium_paper_quote_issue,
    elysium_quote_cost_issue,
    extract_reusable_upstream_qsim,
    fetch_quorum_quote_sim,
    is_whitelisted_router_restricted,
)
from .connectors.telegram_ingest import LIVE_TELEGRAM_MODE, get_active_btc_regime, ingest_telegram_items, resolve_tg_review_item
from .connectors.telegram_whitelist import explicit_tg_manage_intent, evaluate_tg_whitelist_signal, get_whitelist_chat_ids, parse_tg_trade_plan
from .db import SpiderLedgerDB
from .intel.confluence import get_unified_regime
from .models import (
    LiveTelegramMessage,
    PaperBotAction,
    PaperBotCancel,
    PaperBotManage,
    PaperBotObserve,
    PaperBotOpen,
    PaperBotTelegramHandoff,
    PaperBotTelegramReview,
    PositionManageRequest,
    ProposalRequest,
    TelegramIngestItem,
)
from .paper_desk import PaperTradingDesk, elysium_stop_multiplier, instrument_key, onchain_extract_multiple, paper_entry_price
from .tg_handoff import (
    TgDeskEventHub,
    build_ingest_handoff_spec,
    build_open_blocker_handoff_spec,
    dispatch_tg_desk_handoff,
)


SIGNAL_TTL = timedelta(minutes=5)
QUOTE_TTL = timedelta(seconds=45)
TOKEN_ENV = {
    "radar": "SPIDER_LAOPAN_TOKEN",
    "tg": "SPIDER_TG_AGENT_TOKEN",
    "spider_onchain": "SPIDER_COCO_TOKEN",
    "telegram_ingest": "SPIDER_TG_INGEST_TOKEN",
    "operator": "SPIDER_PAPER_OPERATOR_TOKEN",
}


def _elysium_consensus_order(proposal: ProposalRequest) -> bool:
    return (proposal.venue == "onchain_meme" and proposal.side == "long"
            and str(proposal.chain or "").strip().lower() == "elysium"
            and proposal.source_tag == "auto_quorum_radar")


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("时间必须包含时区")
    return parsed.astimezone(TZ_UTC)


def utc_text(value: datetime) -> str:
    return value.astimezone(TZ_UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class PaperQuote:
    price: float
    observed_at: datetime
    source: str
    size_decimals: int = 4
    max_leverage: int = 10

    def is_current(self, now: datetime) -> bool:
        return math.isfinite(self.price) and self.price > 0 and timedelta(0) <= now - self.observed_at <= QUOTE_TTL


class ActionConflict(ValueError):
    pass


from .risk_engine import classify_budget_bucket, tg_completion_band
from .connectors.telegram_identity import bind_live_message


def compute_tg_fallback_stop(
    symbol: str,
    side: str,
    entry_price: float,
    limits_cfg: dict[str, Any] | None = None,
    candles_fn: Callable[..., dict[str, Any]] | None = None,
) -> tuple[float, float, str]:
    """计算 TG 缺止损信号交易台兜底止损：2×ATR14 钳制于 [tg_min_stop_pct, tg_fallback_sl_max_pct]."""
    cfg = limits_cfg or load_risk_limits()
    perp_cfg = cfg.get("perp_desk_limits", {})
    max_sl_pct = float(perp_cfg.get("tg_fallback_sl_max_pct", 4.0)) / 100.0
    min_sl_pct = float(perp_cfg.get("tg_min_stop_pct", 0.4)) / 100.0
    dist = entry_price * max_sl_pct
    basis = f"{max_sl_pct * 100:.1f}%兜底"
    loader = candles_fn or (lambda s: fetch_candles_and_levels(s, interval="1h", bars=24, timeout=4.0))
    try:
        cdata = loader(symbol)
        bars = cdata.get("candles") or []
        if len(bars) >= 15:
            trs = [
                max(
                    float(bars[i]["h"]) - float(bars[i]["l"]),
                    abs(float(bars[i]["h"]) - float(bars[i - 1]["c"])),
                    abs(float(bars[i]["l"]) - float(bars[i - 1]["c"])),
                )
                for i in range(1, len(bars))
            ]
            atr = sum(trs[-14:]) / min(14, len(trs))
            dist = max(entry_price * min_sl_pct, min(entry_price * max_sl_pct, 2.0 * atr))
            basis = f"2xATR14钳制[{min_sl_pct * 100:.1f}%,{max_sl_pct * 100:.1f}%]"
    except Exception:
        dist = entry_price * max_sl_pct
        basis = f"{max_sl_pct * 100:.1f}%兜底"
    fb_stop = round(entry_price - dist, 12) if side == "long" else round(entry_price + dist, 12)
    return fb_stop, dist, basis


class AutomaticPaper:
    def __init__(self, db: SpiderLedgerDB, desk: PaperTradingDesk) -> None:
        self.db = db
        self.desk = desk
        self.tg_hub = TgDeskEventHub()
        self._latest_quotes: dict[str, PaperQuote] = {}
        self._enqueue_skip_reasons: dict[str, str] = {}
        self._last_fallback_taken_keys: set[tuple[str, str]] = set()
        self.on_tg_handoff: Callable[[dict[str, Any]], Any] | None = None
        self._wake_mark_fn: Callable[[], None] | None = None
        cutoff = self.db.db_path.parent / "auto_source_cutover_utc"
        self.cutover = parse_time(cutoff.read_text().strip()) if cutoff.is_file() else None
        self.enabled = os.environ.get("SPIDER_AUTO_PAPER", "").strip().lower() == "true"
        self._tokens = {
            scope: token.encode("utf-8")
            for scope, name in TOKEN_ENV.items()
            if (token := os.environ.get(name, "").strip())
        }
        if self.enabled and len(set(self._tokens.values())) != len(self._tokens):
            raise ValueError("自动模拟的机器人、监听和操作员需使用各自独立的访问令牌")

    def authenticate(self, authorization: str) -> str | None:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() != "bearer" or not value:
            return None
        supplied = value.encode("utf-8")
        for scope, token in self._tokens.items():
            if hmac.compare_digest(token, supplied):
                return scope
        return None

    def set_wake_mark_fn(self, fn: Callable[[], None] | None) -> None:
        self._wake_mark_fn = fn

    def update_quote_cache(self, quotes: dict[str, PaperQuote]) -> None:
        if quotes:
            self._latest_quotes.update(quotes)

    def consume_enqueue_skip_reason(self, candidate_id: str) -> str | None:
        return self._enqueue_skip_reasons.pop(candidate_id, None)

    def _quote_info_for_symbol(
        self,
        symbol: str,
        *,
        live_prices: dict[str, float] | None = None,
        item: Any = None,
        call_row: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        sym = str(symbol or "").upper().strip()
        if sym and sym != "GENERAL":
            cached = self._latest_quotes.get(f"perp:{sym}")
            if cached is not None and math.isfinite(cached.price) and cached.price > 0:
                return {
                    "price": float(cached.price),
                    "source": cached.source,
                    "observed_at_utc": utc_text(cached.observed_at),
                }
            if live_prices and sym in live_prices and float(live_prices[sym] or 0) > 0:
                return {"price": float(live_prices[sym]), "source": "live_price_cache"}
        ref_item = getattr(item, "reference_price_usd", None) if item is not None else None
        if ref_item and float(ref_item) > 0:
            return {"price": float(ref_item), "source": "telegram_reference"}
        if call_row:
            for fld in ("latest_price_usd", "ref_price_usd"):
                val = call_row.get(fld)
                if val and float(val) > 0:
                    return {"price": float(val), "source": f"tg_call_{fld}"}
        return None

    def _fetch_tg_context_messages(
        self,
        *,
        chat_id: str,
        root_message_id: str,
        message_id: str,
        sender: str = "",
        signal_time_utc: str = "",
        include_recent_sender: bool = False,
        extra_rows: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        cid = str(chat_id or "").strip()
        rid = str(root_message_id or "").strip()
        mid = str(message_id or "").strip()
        seen_keys: set[str] = set()
        raw_rows: list[dict[str, Any]] = []
        with self.db._lock, self.db._connect() as conn:
            if rid or mid:
                q_rid = rid or mid
                q_mid = mid or rid
                raw_rows.extend(
                    dict(r)
                    for r in conn.execute(
                        """SELECT call_id, chat_id, message_id, root_message_id, group_name, sender,
                                  symbol, direction, raw_text, created_at_utc
                           FROM telegram_calls
                           WHERE (? = '' OR chat_id = ?)
                             AND (message_id = ? OR root_message_id = ? OR message_id = ?)
                           ORDER BY created_at_utc ASC, rowid ASC""",
                        (cid, cid, q_rid, q_rid, q_mid),
                    ).fetchall()
                )
            if include_recent_sender and cid and sender:
                try:
                    win_min = float(
                        os.environ.get("TG_DETAILS_WINDOW_MINUTES")
                        or load_risk_limits().get("perp_desk_limits", {}).get("tg_details_window_minutes", 30)
                    )
                except Exception:
                    win_min = 30.0
                try:
                    sig_dt = parse_time(signal_time_utc) if signal_time_utc else datetime.now(TZ_UTC)
                except Exception:
                    sig_dt = datetime.now(TZ_UTC)
                min_utc = utc_text(sig_dt - timedelta(minutes=max(win_min, 5.0)))
                max_utc = utc_text(sig_dt)
                raw_rows.extend(
                    dict(r)
                    for r in conn.execute(
                        """SELECT call_id, chat_id, message_id, root_message_id, group_name, sender,
                                  symbol, direction, raw_text, created_at_utc
                           FROM telegram_calls
                           WHERE chat_id = ? AND sender = ?
                             AND created_at_utc >= ? AND created_at_utc <= ?
                           ORDER BY created_at_utc DESC, rowid DESC LIMIT 5""",
                        (cid, sender, min_utc, max_utc),
                    ).fetchall()
                )
        for ex in extra_rows or []:
            if isinstance(ex, dict):
                raw_rows.append(dict(ex))

        out: list[dict[str, Any]] = []
        for d in raw_rows:
            key = str(d.get("call_id") or f"{d.get('chat_id')}:{d.get('message_id')}")
            if key in seen_keys:
                continue
            seen_keys.add(key)
            r_mid = str(d.get("message_id") or "").strip()
            r_txt = str(d.get("raw_text") or "").strip()
            if not r_txt:
                continue
            out.append(
                {
                    "call_id": str(d.get("call_id") or ""),
                    "message_id": r_mid,
                    "root_message_id": str(d.get("root_message_id") or ""),
                    "sender": str(d.get("sender") or ""),
                    "group_name": str(d.get("group_name") or ""),
                    "symbol": str(d.get("symbol") or "GENERAL"),
                    "direction": str(d.get("direction") or ""),
                    "timestamp_utc": str(d.get("created_at_utc") or ""),
                    "text": r_txt,
                    "is_current": bool(mid and r_mid == mid),
                }
            )
        out.sort(key=lambda m: (str(m.get("timestamp_utc") or ""), str(m.get("message_id") or "")))
        return out

    def _dispatch_ingest_blocked_event(self, ev: dict[str, Any]) -> dict[str, Any]:
        item = ev["item"]
        call_row = ev["call_row"]
        plan = ev["plan"]
        sym = str(plan.get("symbol") or call_row.get("symbol") or "GENERAL").upper()
        quote_info = self._quote_info_for_symbol(
            sym,
            live_prices=ev.get("live_prices"),
            item=item,
            call_row=call_row,
        )
        eval_reason = str(ev.get("eval_reason") or "")
        chat_id = str(getattr(item, "chat_id", None) or call_row.get("chat_id") or "").strip()
        message_id = str(getattr(item, "message_id", None) or call_row.get("message_id") or "").strip()
        root_mid = str(
            getattr(item, "root_message_id", None)
            or getattr(item, "reply_to_msg_id", None)
            or call_row.get("root_message_id")
            or message_id
        ).strip()
        sender = str(getattr(item, "sender", None) or call_row.get("sender") or "").strip()
        sig_utc = str(getattr(item, "timestamp_utc", None) or call_row.get("created_at_utc") or "")
        parent_row = ev.get("parent_call_row")
        ctx_msgs = self._fetch_tg_context_messages(
            chat_id=chat_id,
            root_message_id=root_mid,
            message_id=message_id,
            sender=sender,
            signal_time_utc=sig_utc,
            include_recent_sender=(eval_reason == "unlinked_followup_details" or sym == "GENERAL"),
            extra_rows=[parent_row] if isinstance(parent_row, dict) else None,
        )
        spec = build_ingest_handoff_spec(
            item=item,
            call_row=call_row,
            plan=plan,
            verdict=str(ev.get("verdict") or ""),
            eval_reason=eval_reason,
            review_id=ev.get("review_id"),
            market_quote=quote_info,
            blocker_override=ev.get("blocker_override"),
            context_messages=ctx_msgs,
            review_category=ev.get("review_category"),
        )
        return dispatch_tg_desk_handoff(
            self.db,
            spec,
            hub=self.tg_hub,
            isolated=getattr(self.desk, "isolated", False),
            on_notify=self.on_tg_handoff,
        )

    def notify_ingest_blocked(self, ev: dict[str, Any]) -> dict[str, Any]:
        """供同步入站路径（如 /api/telegram/ingest）立即向电报信息席发送交接通知."""
        return self._dispatch_ingest_blocked_event(ev)

    def _lookup_tg_source(self, action_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        embedded = payload.get("tg_source")
        if isinstance(embedded, dict) and embedded.get("raw_text"):
            return dict(embedded)
        proposal = dict(payload.get("proposal") or {})
        chat_id = ""
        root_mid = ""
        if action_id.startswith("tg:"):
            parts = action_id.split(":", 2)
            if len(parts) == 3:
                chat_id, root_mid = parts[1], parts[2]
        elif str(proposal.get("candidate_id") or "").startswith("tg:"):
            parts = str(proposal["candidate_id"]).split(":", 2)
            if len(parts) == 3:
                chat_id, root_mid = parts[1], parts[2]
        if chat_id and root_mid:
            with self.db._lock, self.db._connect() as conn:
                rows = conn.execute(
                    """SELECT call_id, chat_id, message_id, root_message_id, group_name, sender,
                              symbol, direction, raw_text, created_at_utc
                       FROM telegram_calls
                       WHERE chat_id = ? AND (message_id = ? OR root_message_id = ?)
                       ORDER BY created_at_utc ASC""",
                    (chat_id, root_mid, root_mid),
                ).fetchall()
            if rows:
                first = dict(rows[0])
                texts = [str(r["raw_text"]).strip() for r in rows if str(r["raw_text"] or "").strip()]
                combined = " || ".join(dict.fromkeys(texts))
                return {
                    "call_id": first["call_id"],
                    "chat_id": first["chat_id"],
                    "message_id": str(rows[-1]["message_id"] or first["message_id"] or root_mid),
                    "root_message_id": root_mid,
                    "group_name": first["group_name"],
                    "sender": first["sender"],
                    "symbol": first["symbol"],
                    "side": first["direction"],
                    "signal_time_utc": first["created_at_utc"],
                    "raw_text": combined[:4000],
                }
        return {
            "chat_id": chat_id,
            "message_id": root_mid,
            "root_message_id": root_mid,
            "group_name": "电报白名单群",
            "sender": "unknown",
            "symbol": str(proposal.get("symbol") or "GENERAL"),
            "side": str(proposal.get("side") or ""),
            "signal_time_utc": str(payload.get("observed_at") or now_utc_iso()),
            "raw_text": str(proposal.get("thesis_one_liner") or ""),
        }

    def _dispatch_open_handoff(
        self,
        action_id: str,
        state: str,
        result: dict[str, Any],
        payload: dict[str, Any],
        quote: PaperQuote | None,
    ) -> dict[str, Any]:
        if state == "expired":
            with self.db._lock, self.db._connect() as conn:
                existing = conn.execute(
                    "SELECT 1 FROM tg_desk_handoffs WHERE action_id = ? LIMIT 1",
                    (action_id,),
                ).fetchone()
            if existing is not None:
                return {"handoff": None, "notified": False, "skipped": "already_handed_off"}
        tg_source = self._lookup_tg_source(action_id, payload)
        quote_info = None
        if quote is not None:
            quote_info = {
                "price": float(quote.price),
                "source": quote.source,
                "observed_at_utc": utc_text(quote.observed_at),
            }
        elif result.get("quote_price") is not None:
            quote_info = {
                "price": float(result["quote_price"]),
                "source": str(result.get("quote_source") or ""),
                "observed_at_utc": str(result.get("quote_at") or result.get("last_quote_at") or ""),
            }
        ctx_msgs = self._fetch_tg_context_messages(
            chat_id=str(tg_source.get("chat_id") or ""),
            root_message_id=str(tg_source.get("root_message_id") or tg_source.get("message_id") or ""),
            message_id=str(tg_source.get("message_id") or ""),
            sender=str(tg_source.get("sender") or ""),
            signal_time_utc=str(tg_source.get("signal_time_utc") or ""),
        )
        spec = build_open_blocker_handoff_spec(
            action_id=action_id,
            state=state,
            result=result,
            plan=payload,
            tg_source=tg_source,
            quote_info=quote_info,
            context_messages=ctx_msgs,
        )
        return dispatch_tg_desk_handoff(
            self.db,
            spec,
            hub=self.tg_hub,
            isolated=getattr(self.desk, "isolated", False),
            on_notify=self.on_tg_handoff,
        )

    def ingest_telegram(self, messages: list[LiveTelegramMessage]) -> dict[str, Any]:
        now = datetime.now(TZ_UTC)
        allowlist = get_whitelist_chat_ids()
        items = [TelegramIngestItem(
            **message.model_dump(exclude={"timestamp_utc", "root_message_id"}),
            root_message_id=message.reply_to_msg_id or message.message_id,
            timestamp_utc=utc_text(message.timestamp_utc),
            mode=LIVE_TELEGRAM_MODE if (now - message.timestamp_utc < SIGNAL_TTL and
                                       (self.cutover is None or message.timestamp_utc >= self.cutover)) else "catch_up",
        ) for message in messages
            if message.chat_id in allowlist and message.timestamp_utc <= now + timedelta(seconds=5)]
        stats: dict[str, Any] = {}
        blocked_events: list[dict[str, Any]] = []
        with self.db.transaction() as conn:
            for item in sorted(items, key=lambda msg: (msg.timestamp_utc, int(msg.message_id))):
                if not bind_live_message(conn, item, parse_time(item.timestamp_utc)):
                    stats["exact_duplicates"] = stats.get("exact_duplicates", 0) + 1
                    continue
                result = ingest_telegram_items(
                    self.db,
                    [item],
                    desk=self.desk,
                    enqueue=self.enqueue_signal,
                    enqueue_followup=self.handle_telegram_followup,
                    enqueue_fallback_update=self.handle_fallback_stop_update,
                    on_tg_blocked=blocked_events.append,
                )
                for key, value in result.items():
                    if isinstance(value, int):
                        stats[key] = stats.get(key, 0) + value
        cfg_now = load_risk_limits()
        perp_now = cfg_now.get("perp_desk_limits", {})
        if (
            self.enabled
            and bool(perp_now.get("tg_auto_fallback_sl_enabled", True))
            and float(perp_now.get("tg_fallback_sl_delay_minutes", 0.0)) <= 0.0
        ):
            fb_taken = self.process_tg_fallback_stop_drafts(now=now)
            if fb_taken > 0:
                stats["auto_actions_queued"] = stats.get("auto_actions_queued", 0) + fb_taken
                stats["fallback_sl_opened"] = stats.get("fallback_sl_opened", 0) + fb_taken
                taken_keys = set(self._last_fallback_taken_keys)
                if taken_keys:
                    blocked_events = [
                        ev
                        for ev in blocked_events
                        if (
                            str(getattr(ev.get("item"), "chat_id", None) or (ev.get("call_row") or {}).get("chat_id") or "").strip(),
                            str(getattr(ev.get("item"), "message_id", None) or (ev.get("call_row") or {}).get("message_id") or "").strip(),
                        )
                        not in taken_keys
                    ]
        handoffs_notified = 0
        for ev in blocked_events:
            res = self._dispatch_ingest_blocked_event(ev)
            if res.get("notified"):
                handoffs_notified += 1
        if (stats.get("auto_actions_queued", 0) > 0 or stats.get("followup_applied", 0) > 0) and self._wake_mark_fn is not None:
            self._wake_mark_fn()
        return {"inserted": 0, "auto_actions_queued": 0, "exact_duplicates": 0,
                "handoffs_notified": handoffs_notified,
                **stats, "ignored_items": len(messages) - len(items)}

    @staticmethod
    def _view(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result.pop("payload_json")
        result["result"] = json.loads(result.pop("result_json"))
        return result

    def _insert(
        self, conn: sqlite3.Connection, leg: str, action_id: str, kind: str,
        payload: dict[str, Any], expires_at: datetime, *, state: str = "queued",
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = now_utc_iso()
        if kind == "open" and state == "queued":
            result = {"signal_at": payload.get("observed_at"), "enqueued_at": now,
                      "deadline": utc_text(expires_at), "quote_at": None}
        conn.execute(
            """INSERT INTO paper_actions
                (strategy_leg, action_id, kind, payload_json, state, result_json,
                 created_at_utc, expires_at_utc, updated_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (leg, action_id, kind, json.dumps(payload, ensure_ascii=False), state,
             json.dumps(result or {}, ensure_ascii=False), now, utc_text(expires_at), now),
        )
        return self._view(conn.execute(
            "SELECT * FROM paper_actions WHERE strategy_leg = ? AND action_id = ?", (leg, action_id)
        ).fetchone())

    def _set_result(
        self, conn: sqlite3.Connection, leg: str, action_id: str, state: str, result: dict[str, Any],
    ) -> None:
        conn.execute(
            """UPDATE paper_actions SET state = ?, result_json = ?, updated_at_utc = ?
               WHERE strategy_leg = ? AND action_id = ? AND state = 'queued'""",
            (state, json.dumps(result, ensure_ascii=False), now_utc_iso(), leg, action_id),
        )

    def enqueue_signal(
        self,
        proposal: ProposalRequest,
        signal_time: str,
        *,
        allow_shadow_routing: bool = False,
    ) -> dict[str, Any] | None:
        """Queue only fresh source events from allowed 'paper' chains; shadow_only chains stay isolated."""
        if not self.enabled:
            return None
        if not getattr(self.desk, "isolated", False) and (
            "second_wave" in str(proposal.source_tag or "").lower()
            or str((proposal.scores or {}).get("mode") or "").strip() == "shadow_eval"
            or str((proposal.scores or {}).get("recommended_auto_trade") or "").strip().lower() == "false"
        ):
            return None
        if proposal.venue == "onchain_meme" and not allow_shadow_routing and not getattr(self.desk, "isolated", False):
            raw_ch = (proposal.chain or "").strip().lower()
            norm_ch = "bsc" if raw_ch in {"bsc", "bnb", "binance-smart-chain"} else raw_ch
            routing = get_chain_routing()
            if routing.get(norm_ch, "shadow_only") != "paper":
                return None
        try:
            observed_at = parse_time(signal_time)
        except ValueError:
            return None
        now = datetime.now(TZ_UTC)
        if self.cutover and observed_at < self.cutover:
            return None
        tag_mode = is_paper_tag_not_block()
        prop_chain_lc = str(proposal.chain or "").strip().lower()
        if prop_chain_lc == "elysium" and proposal.venue == "onchain_meme":
            ttl = timedelta(minutes=30)
        else:
            ttl = timedelta(minutes=15) if tag_mode else SIGNAL_TTL
        expires_at = observed_at + ttl
        if not proposal.candidate_id or observed_at > now + timedelta(seconds=5):
            return None
        if expires_at <= now:
            if proposal.strategy_leg == "tg":
                self._enqueue_skip_reasons[proposal.candidate_id] = "signal_expired"
            return None
        with self.db.transaction() as conn:
            exists = conn.execute(
                "SELECT 1 FROM paper_actions WHERE strategy_leg = ? AND action_id = ?",
                (proposal.strategy_leg, proposal.candidate_id),
            ).fetchone()
            if exists or self.db.has_ticket_for_candidate(proposal.candidate_id):
                return None
            emitted_ts_val: float | None = None
            raw_emitted = proposal.emitted_ts
            if raw_emitted is None and isinstance(proposal.scores, dict):
                raw_s = proposal.scores.get("emitted_ts")
                if raw_s is not None:
                    try:
                        raw_emitted = float(raw_s)
                    except (TypeError, ValueError):
                        raw_emitted = None
            if raw_emitted is not None and math.isfinite(float(raw_emitted)) and float(raw_emitted) > 0:
                emitted_ts_val = float(raw_emitted)
                ref_dt = datetime.fromtimestamp(emitted_ts_val, tz=TZ_UTC)
            else:
                ref_dt = observed_at
            ely_tier_val = str(
                getattr(proposal, "ely_tier", None)
                or (proposal.scores or {}).get("ely_tier")
                or ""
            ).strip().lower()
            is_rh_wave1 = (
                (prop_chain_lc == "robinhood" and proposal.signal_wave == "首波")
                or (prop_chain_lc == "elysium" and (proposal.signal_wave == "首波" or ely_tier_val in ("early", "main")))
            )
            if is_rh_wave1:
                age_s = (now - ref_dt).total_seconds()
                up_tol = 0.30 if 0.0 <= age_s <= 180.0 else 0.15
                low = proposal.entry_price * 0.75
                high = proposal.entry_price * (1.0 + up_tol)
            else:
                tolerance = (0.15 if proposal.venue == "onchain_meme" else 0.05) if tag_mode else (
                    0.02 if proposal.venue == "onchain_meme" else 0.006
                )
                low, high = proposal.entry_price * (1-tolerance), proposal.entry_price * (1+tolerance)
            if proposal.strategy_leg == "tg" and proposal.tg_verified_completion:
                c_low, c_high = tg_completion_band(proposal.entry_price, proposal.stop_price, proposal.tp1_price,
                                                   proposal.side, self._limits())
                if c_low <= c_high:
                    low, high = c_low, c_high
                elif tag_mode:
                    tags = list(dict.fromkeys([*(proposal.system_tags or []), "偏离补单区间试跑"]))
                    proposal = proposal.model_copy(update={"system_tags": tags})
                else:
                    self._enqueue_skip_reasons[proposal.candidate_id] = "completion_band_empty"
                    return None
            action_payload: dict[str, Any] = {
                "proposal": proposal.model_dump(mode="json"),
                "entry_min": low,
                "entry_max": high,
                "observed_at": utc_text(observed_at),
            }
            if emitted_ts_val is not None:
                action_payload["emitted_ts"] = emitted_ts_val
            if proposal.strategy_leg == "tg":
                action_payload["tg_source"] = self._lookup_tg_source(proposal.candidate_id, action_payload)
            return self._insert(conn, proposal.strategy_leg, proposal.candidate_id, "open", action_payload, expires_at)

    def _position(self, conn: sqlite3.Connection, leg: str, position_id: str) -> dict[str, Any]:
        p = conn.execute(
            "SELECT * FROM positions WHERE position_id = ? AND strategy_leg = ?",
            (position_id, leg),
        ).fetchone()
        if p is None or p["status"] != "open":
            raise ValueError("该策略没有可管理的对应持仓")
        return dict(p)

    def _tg_review(self, conn: sqlite3.Connection, review_id: str) -> dict[str, Any]:
        row = conn.execute(
            """SELECT r.*, c.mode, c.root_message_id FROM tg_signal_reviews r
               JOIN telegram_calls c ON c.call_id = r.call_id
               WHERE r.review_id = ? AND r.status = 'pending' AND c.mode = ?""",
            (review_id, LIVE_TELEGRAM_MODE),
        ).fetchone()
        if row is None or parse_time(row["created_at_utc"]) + SIGNAL_TTL <= datetime.now(TZ_UTC):
            raise ValueError("待复核消息不存在、已办结或已过期")
        return dict(row)

    def submit(self, leg: str, command: PaperBotAction) -> dict[str, Any]:
        body = command.model_dump(mode="json")
        with self.db.transaction() as conn:
            prior = conn.execute(
                "SELECT * FROM paper_actions WHERE strategy_leg = ? AND action_id = ?",
                (leg, command.action_id),
            ).fetchone()
            if prior:
                prior_body = json.loads(prior["payload_json"]).get("request")
                if isinstance(command, PaperBotOpen) and isinstance(prior_body, dict):
                    prior_body = PaperBotOpen.model_validate(prior_body).model_dump(mode="json")
                elif isinstance(command, PaperBotTelegramHandoff) and isinstance(prior_body, dict):
                    prior_body = PaperBotTelegramHandoff.model_validate(prior_body).model_dump(mode="json")
                if prior_body != body:
                    raise ActionConflict("该动作编号已用于不同内容")
                return self._view(prior)

            now = datetime.now(TZ_UTC)
            deadline = command.expires_at.astimezone(TZ_UTC)
            if not now < deadline <= now + timedelta(hours=24):
                raise ValueError("动作有效期必须在接下来 24 小时内")
            payload: dict[str, Any] = {"request": body}
            state, result = "queued", {}
            need_wake_mark = False
            if isinstance(command, PaperBotObserve):
                state, result = "recorded", {"symbol": command.symbol.upper(), "reason": command.reason}
            elif isinstance(command, PaperBotOpen):
                if leg != "radar" or command.symbol.upper() not in DEFAULT_MAJORS:
                    raise ValueError("只有主流币策略可在 12 币范围内直接提交开仓计划")
                uni = get_unified_regime(self.db.db_path)
                u_mult = float(uni.get("regime_multiplier") if uni.get("regime_multiplier") is not None else 0.6)
                open_tags: list[str] = []
                if u_mult <= 0.0:
                    if is_paper_tag_not_block():
                        u_mult = 0.2
                        open_tags.append("极端环境0.0x·微仓试单")
                    else:
                        raise ValueError("统一环境系数 0.0x（极端核弹熔断），暂停老盘新开仓")
                base_risk = command.risk_usd or {"left_trial": 40, "eve": 100, "macro": 60}[command.entry_style]
                if command.risk_usd is None:
                    base_risk = round(max(10.0, float(base_risk) * u_mult), 2)
                proposal = ProposalRequest(
                    symbol=command.symbol.upper(), side=command.side, strategy_leg=leg,
                    entry_price=command.entry_min, stop_price=command.stop_price,
                    tp1_price=command.tp1_price, tp2_price=command.tp2_price,
                    requested_leverage=command.leverage, thesis_one_liner=command.reason,
                    requested_risk_usd=base_risk,
                    source_tag="laopan", candidate_id=f"laopan:{command.action_id}",
                    system_tags=open_tags,
                )
                payload.update(proposal=proposal.model_dump(mode="json"),
                               entry_min=command.entry_min, entry_max=command.entry_max)
                need_wake_mark = True
            elif isinstance(command, PaperBotManage):
                pos = self._position(conn, leg, command.position_id)
                if command.review_id is not None:
                    if leg != "tg":
                        raise ValueError("只有电报策略可以处理电报复核")
                    review = self._tg_review(conn, command.review_id)
                    if not pos["signal_root_id"].startswith(f"tg:{review['chat_id']}:"):
                        raise ValueError("群消息与持仓来源不一致")
                    root_id = review["root_message_id"]
                    if root_id and root_id != review["message_id"]:
                        if pos["signal_root_id"] != f"tg:{review['chat_id']}:{root_id}":
                            raise ValueError("回复消息没有指向这个持仓的原单")
                    elif review["symbol"].upper() != pos["symbol"].upper():
                        raise ValueError("消息未提供可对应的标的或原单")
                    root_mid = pos["signal_root_id"].rsplit(":", 1)[-1]
                    identity = conn.execute(
                        """SELECT 1 FROM tg_live_origins m JOIN tg_live_origins r
                             ON r.chat_id=m.chat_id AND r.peer=m.peer
                           WHERE m.chat_id=? AND m.message_id=? AND r.message_id=?""",
                        (review["chat_id"], review["message_id"], root_mid)).fetchone()
                    if not identity:
                        raise ValueError("缺少与原单一致的 Telegram 身份")
                    reserved = conn.execute(
                        """SELECT 1 FROM paper_actions
                           WHERE strategy_leg = 'tg' AND state = 'queued'
                             AND json_extract(payload_json, '$.request.review_id') = ?""",
                        (command.review_id,),
                    ).fetchone()
                    if reserved:
                        raise ActionConflict("该电报复核已有待执行动作")
                    deadline = min(deadline, parse_time(review["created_at_utc"]) + SIGNAL_TTL)
                payload["position_id"] = command.position_id
                if command.action == "replace_stop":
                    if command.stop_price is None:
                        raise ValueError("replace_stop 必须提供目标 stop_price")
                    rep_res = self.desk.replace_fallback_stop(
                        pos["position_id"],
                        float(command.stop_price),
                        tp1_price=command.tp1_price,
                        tp2_price=command.tp2_price,
                        reason=command.reason,
                    )
                    if command.review_id:
                        self.db.resolve_tg_review(command.review_id, "resolved_manage", command.reason[:400])
                        self.db.resolve_tg_handoffs_by_ref(
                            review_id=command.review_id,
                            status="manage_handled",
                            resolution_action="replace_stop",
                            resolution_reason=command.reason[:400],
                            resolved_by_action_id=command.action_id,
                        )
                    if command.handoff_id:
                        self.db.resolve_tg_handoff(
                            command.handoff_id,
                            "manage_handled",
                            "replace_stop",
                            command.reason[:400],
                            resolved_by_action_id=command.action_id,
                        )
                    state, result = "executed", rep_res
                elif command.action == "close_all" and command.review_id is None:
                    cached_q = self._latest_quotes.get(instrument_key(pos))
                    if cached_q is not None and cached_q.is_current(now):
                        state, result = self._manage(
                            conn,
                            leg,
                            pos,
                            {"position_id": pos["position_id"], "request": body},
                            cached_q,
                        )
                    else:
                        need_wake_mark = True
                else:
                    need_wake_mark = True
            elif isinstance(command, PaperBotCancel):
                state, result = self._cancel(conn, leg, command.target_action_id, command.reason)
                if state != "executed" and leg == "tg":
                    tk_row = conn.execute(
                        """SELECT ticket_id FROM tickets
                           WHERE strategy_leg = 'tg' AND lifecycle_stage = 'AWAITING_USER_APPROVAL'
                             AND (ticket_id = ? OR candidate_id = ?)
                           ORDER BY created_at_utc DESC LIMIT 1""",
                        (command.target_action_id, command.target_action_id),
                    ).fetchone()
                    if tk_row is not None:
                        self.db.cancel_pending_ticket(tk_row["ticket_id"], command.reason[:200])
                        state = "executed"
                        result = {
                            "target_action_id": command.target_action_id,
                            "cancelled_ticket_id": tk_row["ticket_id"],
                            "reason": command.reason,
                        }
                if leg == "tg" and state == "executed":
                    self.db.resolve_tg_handoffs_by_ref(
                        action_id=command.target_action_id,
                        status="missed",
                        resolution_action="cancel",
                        resolution_reason=command.reason,
                        resolved_by_action_id=command.action_id,
                    )
                    if command.handoff_id:
                        self.db.resolve_tg_handoff(
                            command.handoff_id,
                            "missed",
                            "cancel",
                            command.reason[:400],
                            resolved_by_action_id=command.action_id,
                        )
            elif isinstance(command, PaperBotTelegramReview):
                if leg != "tg":
                    raise ValueError("只有电报策略可以处理电报复核")
                review = self._tg_review(conn, command.review_id)
                if not is_paper_tag_not_block() and command.decision.action == "approve_plan" and json.loads(review["extracted_json"]).get("order_type") == "limit":
                    raise ValueError("当前电报规则不执行限价单")
                resolved = resolve_tg_review_item(
                    self.db, self.desk, command.review_id, command.decision, enqueue=self.enqueue_signal,
                )
                order_aid = (resolved.get("ticket") or {}).get("action_id")
                h_status_map = {
                    "approve_plan": "opened",
                    "missed": "missed",
                    "ignore": "ignored",
                    "mark_manage": "manage_handled",
                }
                self.db.resolve_tg_handoffs_by_ref(
                    review_id=command.review_id,
                    call_id=review.get("call_id"),
                    status=h_status_map.get(command.decision.action, "resolved"),
                    resolution_action=command.decision.action,
                    resolution_reason=command.decision.note or command.reason,
                    resolved_by_action_id=command.action_id,
                )
                state, result = "recorded", {
                    "review_id": command.review_id, "review_status": resolved["review"]["status"],
                    "order_action_id": order_aid,
                }
            elif isinstance(command, PaperBotTelegramHandoff):
                if leg != "tg":
                    raise ValueError("只有电报信息席可以回复电报交接通知")
                handoff = self.db.get_tg_handoff(command.handoff_id)
                if handoff is None:
                    raise ValueError("电报交接通知不存在")
                order_aid = None
                manage_pos_id = None
                manage_action_val = command.manage_action
                manage_action_id = None
                manage_state = None
                exec_res = None
                updated_h = handoff
                if handoff.get("status") != "pending":
                    if command.outcome == "open_plan":
                        raise ValueError("电报交接通知已办结，禁止重复开仓")
                    manage_state = "already_resolved"
                    exec_res = {
                        "executed": False,
                        "already_resolved": True,
                        "prior_status": handoff.get("status"),
                        "prior_resolution_action": handoff.get("resolution_action"),
                        "detail": "交接已被原群补单/自动成交或历史回复办结，记录本次语义结论且未重复下单",
                    }
                    self.db.log_event(
                        "TG_DESK",
                        "TG_DESK_HANDOFF_ALREADY_RESOLVED",
                        f"电报信息席延迟回传已办结交接 {handoff['handoff_id']} ({handoff['symbol']}, 原状态={handoff.get('status')}) -> {command.outcome}，已记录未重开",
                        {"handoff_id": handoff["handoff_id"], "prior_status": handoff.get("status"), "outcome": command.outcome},
                    )
                    state, result = "recorded", {
                        "handoff_id": handoff["handoff_id"],
                        "handoff_status": handoff.get("status"),
                        "already_resolved": True,
                        "outcome": command.outcome,
                        "order_action_id": None,
                        "position_id": None,
                        "manage_action": manage_action_val,
                        "manage_action_id": None,
                        "manage_state": manage_state,
                        "execution_result": exec_res,
                        "reason": command.note or command.reason,
                    }
                    receipt = self._insert(conn, leg, command.action_id, command.kind, payload, deadline,
                                           state=state, result=result)
                    self.db.log_event("BOT", "PAPER_BOT_ACTION",
                                      f"{leg} 提交 {command.kind} · {command.reason}",
                                      {"action_id": command.action_id, "state": state})
                    return receipt
                if command.outcome == "open_plan":
                    extracted_plan = (handoff.get("extracted") or {}).get("plan") or (handoff.get("extracted") or {}).get("proposal") or {}
                    sym = str(command.symbol or handoff.get("symbol") or extracted_plan.get("symbol") or "").upper().strip()
                    side = command.side or (handoff.get("side") if handoff.get("side") in ("long", "short") else None) or extracted_plan.get("side")
                    e_min_req = command.entry_min
                    e_max_req = command.entry_max
                    if e_min_req is not None and e_max_req is not None and e_min_req > e_max_req:
                        raise ValueError("允许成交区间上下限有误")
                    entry_px = command.entry_price
                    if entry_px is None:
                        if e_min_req is not None and e_max_req is not None:
                            entry_px = round((e_min_req + e_max_req) / 2.0, 12)
                        elif e_min_req is not None or e_max_req is not None:
                            entry_px = float(e_min_req or e_max_req)
                        else:
                            entry_px = extracted_plan.get("entry_price")
                    if entry_px is None and sym and sym != "GENERAL":
                        mq_px = (handoff.get("market_quote") or {}).get("price")
                        if mq_px and float(mq_px) > 0:
                            entry_px = float(mq_px)
                        else:
                            cached_open_q = self._latest_quotes.get(f"perp:{sym}")
                            if cached_open_q is not None and cached_open_q.price > 0:
                                entry_px = float(cached_open_q.price)
                    stop_px = command.stop_price if command.stop_price is not None else (
                        extracted_plan.get("stop_loss") or extracted_plan.get("stop_price")
                    )
                    tp1_px = command.tp1_price if command.tp1_price is not None else extracted_plan.get("tp1_price")
                    tp2_px = command.tp2_price if command.tp2_price is not None else extracted_plan.get("tp2_price")
                    tp3_px = command.tp3_price if command.tp3_price is not None else extracted_plan.get("tp3_price")
                    if not sym or sym == "GENERAL" or side not in ("long", "short") or not entry_px or float(entry_px) <= 0 or not stop_px or float(stop_px) <= 0:
                        raise ValueError("补计划开仓缺少必填字段：symbol / side / entry_price / stop_price")
                    entry_f = float(entry_px)
                    stop_f = float(stop_px)
                    if (side == "long" and stop_f >= entry_f) or (side == "short" and stop_f <= entry_f):
                        raise ValueError("止损价与开仓方向不匹配")
                    if tp1_px is not None:
                        tp1_f = float(tp1_px)
                        if (side == "long" and tp1_f <= entry_f) or (side == "short" and tp1_f >= entry_f):
                            raise ValueError("止盈 TP1 与开仓方向不匹配")
                    else:
                        dist = abs(entry_f - stop_f)
                        tp1_f = round(entry_f + dist * 1.5, 12) if side == "long" else round(entry_f - dist * 1.5, 12)
                    if handoff.get("action_id"):
                        self._cancel(conn, "tg", str(handoff["action_id"]), f"电报信息席复核改单 ({command.action_id})")
                    tag_mode = is_paper_tag_not_block()
                    tol = 0.05 if tag_mode else 0.006
                    low = float(e_min_req) if e_min_req is not None else entry_f * (1.0 - tol)
                    high = float(e_max_req) if e_max_req is not None else entry_f * (1.0 + tol)
                    if low > high:
                        raise ValueError("允许成交区间上下限有误")
                    order_aid = f"tg_handoff:{handoff['handoff_id']}:{command.action_id}"
                    prop_scores: dict[str, str] = {}
                    if tp3_px is not None and float(tp3_px) > 0:
                        prop_scores["tp3_price"] = str(float(tp3_px))
                    proposal = ProposalRequest(
                        venue="hyperliquid_perp",
                        strategy_leg="tg",
                        chain="hyperliquid",
                        symbol=sym,
                        address="",
                        side=side,
                        entry_price=entry_f,
                        stop_price=stop_f,
                        tp1_price=tp1_f,
                        tp2_price=float(tp2_px) if tp2_px is not None else None,
                        take_profit_price=float(tp2_px) if tp2_px is not None else tp1_f,
                        tp_mode="multi_tp" if tp2_px is not None else "single_tp",
                        requested_leverage=3,
                        requested_risk_usd=command.risk_usd,
                        thesis_one_liner=f"[电报信息席即时复核] {command.reason}"[:480],
                        source_tag="tg_desk_handoff",
                        candidate_id=order_aid,
                        scores=prop_scores or None,
                        trade_horizon="tg_copy",
                        system_tags=["电报信息席即时复核"],
                    )
                    open_deadline = min(deadline, now + (timedelta(minutes=15) if tag_mode else SIGNAL_TTL))
                    self._insert(
                        conn,
                        "tg",
                        order_aid,
                        "open",
                        {
                            "proposal": proposal.model_dump(mode="json"),
                            "entry_min": low,
                            "entry_max": high,
                            "observed_at": utc_text(now),
                            "tg_source": {
                                "call_id": handoff.get("call_id"),
                                "review_id": handoff.get("review_id"),
                                "chat_id": handoff.get("chat_id") or "",
                                "message_id": handoff.get("message_id") or "",
                                "root_message_id": handoff.get("root_message_id") or "",
                                "group_name": handoff.get("group_name") or "",
                                "sender": handoff.get("sender") or "",
                                "symbol": sym,
                                "side": side,
                                "signal_time_utc": handoff.get("signal_time_utc") or utc_text(now),
                                "raw_text": handoff.get("raw_text") or "",
                            },
                        },
                        open_deadline,
                    )
                    if handoff.get("review_id"):
                        self.db.resolve_tg_review(
                            str(handoff["review_id"]),
                            "resolved_queued",
                            command.note or command.reason,
                        )
                    updated_h = self.db.resolve_tg_handoff(
                        handoff["handoff_id"],
                        "opened",
                        "open_plan",
                        command.note or command.reason,
                        resolved_by_action_id=command.action_id,
                    )
                    if handoff.get("chat_id") and handoff.get("root_message_id"):
                        self.db.resolve_tg_handoffs_by_ref(
                            chat_id=str(handoff["chat_id"]),
                            root_message_id=str(handoff["root_message_id"]),
                            status="opened",
                            resolution_action="open_plan",
                            resolution_reason=command.note or command.reason,
                            resolved_by_action_id=command.action_id,
                        )
                    need_wake_mark = True
                    manage_pos_id = None
                    manage_action_val = None
                    manage_action_id = None
                    manage_state = None
                    exec_res = {"tp3_price": float(tp3_px)} if tp3_px is not None else None
                else:
                    manage_pos_id = None
                    manage_action_val = command.manage_action
                    manage_action_id = None
                    manage_state = None
                    exec_res = None
                    resolution_action_label = command.outcome
                    resolution_note_text = command.note or command.reason
                    if command.outcome == "manage_handled" and manage_action_val not in (None, "none"):
                        h_sym = str(command.symbol or handoff.get("symbol") or "").upper().strip()
                        h_chat = str(handoff.get("chat_id") or "")
                        h_root = str(handoff.get("root_message_id") or "")
                        if manage_action_val == "cancel_pending":
                            target_aid = str(command.target_action_id or handoff.get("action_id") or "").strip()
                            if not target_aid and h_sym and h_sym != "GENERAL":
                                qrow = conn.execute(
                                    """SELECT action_id FROM paper_actions
                                       WHERE strategy_leg = 'tg' AND kind = 'open' AND state = 'queued'
                                         AND upper(json_extract(payload_json, '$.proposal.symbol')) = ?
                                       ORDER BY created_at_utc DESC LIMIT 1""",
                                    (h_sym,),
                                ).fetchone()
                                if qrow:
                                    target_aid = str(qrow["action_id"])
                            c_state, c_res = (
                                self._cancel(conn, "tg", target_aid, command.note or command.reason)
                                if target_aid
                                else ("rejected", {"reason": "missing_target_action_id"})
                            )
                            cancelled_tk = None
                            pending_tk = self.db.find_pending_tg_ticket(h_sym, root_message_id=h_root, chat_id=h_chat)
                            if pending_tk:
                                self.db.cancel_pending_ticket(pending_tk["ticket_id"], (command.note or command.reason)[:200])
                                cancelled_tk = pending_tk["ticket_id"]
                            if c_state != "executed" and not cancelled_tk:
                                manage_state = "skipped_no_pending"
                                resolution_action_label = "cancel_pending:no_pending"
                                resolution_note_text = f"未找到可撤销的待执行 TG 计划或待批工单（已记录原因未假成交）：{command.note or command.reason}"
                                exec_res = {
                                    "executed": False,
                                    "skipped_reason": "no_pending_order",
                                    "symbol": h_sym,
                                    "target_action_id": target_aid or None,
                                    "detail": "纸盘当前无对应待执行排队单或待批工单，已记录原因未执行撤单",
                                }
                                self.db.record_processed_tg_event(
                                    {
                                        "event_key": f"tgh_nopend:{handoff['handoff_id']}:{command.action_id}",
                                        "chat_id": h_chat,
                                        "message_id": str(handoff.get("message_id") or ""),
                                        "root_message_id": h_root,
                                        "symbol": h_sym,
                                        "event_type": "handoff_manage:cancel_pending",
                                        "action_taken": "skipped_no_pending_order",
                                        "position_id": None,
                                    }
                                )
                                self.db.log_event(
                                    "TG_DESK",
                                    "TG_MANAGE_NO_PENDING",
                                    f"语义席撤单未执行 ({h_sym or 'GENERAL'})：无对应待执行排队单或待批工单，已记录原因",
                                    {"handoff_id": handoff["handoff_id"], "action_id": command.action_id, "target_action_id": target_aid},
                                )
                            else:
                                manage_state = "executed"
                                resolution_action_label = "cancel_pending"
                                exec_res = {**c_res, "cancelled_ticket_id": cancelled_tk}
                        else:
                            pos = None
                            if command.position_id:
                                p_row = conn.execute(
                                    "SELECT * FROM positions WHERE position_id = ? AND strategy_leg = 'tg' AND status = 'open'",
                                    (command.position_id,),
                                ).fetchone()
                                pos = dict(p_row) if p_row is not None else None
                            else:
                                pos = self.db.find_open_tg_position(h_sym, root_message_id=h_root, chat_id=h_chat)
                            if pos is None:
                                manage_state = "skipped_no_position"
                                resolution_action_label = f"{manage_action_val}:no_position"
                                resolution_note_text = f"纸盘当前无对应在途 {h_sym or 'TG'} 持仓，已记录原因未假成交：{command.note or command.reason}"
                                exec_res = {
                                    "executed": False,
                                    "skipped_reason": "no_open_position",
                                    "symbol": h_sym,
                                    "requested_position_id": command.position_id,
                                    "manage_action": manage_action_val,
                                    "detail": "纸盘当前无对应在途持仓，已记录原因未执行成交",
                                }
                                self.db.record_processed_tg_event(
                                    {
                                        "event_key": f"tgh_nopos:{handoff['handoff_id']}:{command.action_id}",
                                        "chat_id": h_chat,
                                        "message_id": str(handoff.get("message_id") or ""),
                                        "root_message_id": h_root,
                                        "symbol": h_sym,
                                        "event_type": f"handoff_manage:{manage_action_val}",
                                        "action_taken": f"skipped_no_open_position:{manage_action_val}",
                                        "position_id": None,
                                    }
                                )
                                self.db.log_event(
                                    "TG_DESK",
                                    "TG_MANAGE_NO_POSITION",
                                    f"电报管理动作 {manage_action_val} ({h_sym or 'TG'}) 未成交：纸盘无对应在途持仓，已记录原因",
                                    {
                                        "handoff_id": handoff["handoff_id"],
                                        "action_id": command.action_id,
                                        "symbol": h_sym,
                                        "manage_action": manage_action_val,
                                        "requested_position_id": command.position_id,
                                    },
                                )
                            else:
                                manage_pos_id = pos["position_id"]
                                resolution_action_label = manage_action_val
                                if manage_action_val == "replace_stop":
                                    if command.stop_price is None:
                                        raise ValueError("replace_stop 必须提供目标 stop_price")
                                    exec_res = self.desk.replace_fallback_stop(
                                        manage_pos_id,
                                        float(command.stop_price),
                                        tp1_price=command.tp1_price,
                                        tp2_price=command.tp2_price,
                                        reason=(command.note or command.reason)[:200],
                                    )
                                    manage_state = "executed"
                                else:
                                    m_pct = float(command.pct) if command.pct is not None else 50.0
                                    m_be = bool(command.move_be) if command.move_be is not None else False
                                    m_req = {
                                        "action": manage_action_val,
                                        "stop_price": command.stop_price,
                                        "pct": m_pct,
                                        "move_be": m_be,
                                        "reason": (command.note or command.reason)[:200],
                                        "review_id": None,
                                    }
                                    cached_q = self._latest_quotes.get(instrument_key(pos))
                                    exec_quote: PaperQuote | None = None
                                    if cached_q is not None and cached_q.is_current(now):
                                        exec_quote = cached_q
                                    elif manage_action_val in ("move_be", "tighten_stop") and float(pos.get("mark_price") or 0) > 0:
                                        exec_quote = PaperQuote(float(pos["mark_price"]), now, "position_mark")
                                    if exec_quote is not None:
                                        manage_state, exec_res = self._manage(
                                            conn,
                                            "tg",
                                            pos,
                                            {"position_id": manage_pos_id, "request": m_req},
                                            exec_quote,
                                        )
                                    else:
                                        manage_action_id = f"{command.action_id}:manage"
                                        self._insert(
                                            conn,
                                            "tg",
                                            manage_action_id,
                                            "manage",
                                            {"position_id": manage_pos_id, "request": {**m_req, "handoff_id": command.handoff_id}},
                                            deadline,
                                        )
                                        manage_state = "queued"
                                        exec_res = {"queued_manage_action_id": manage_action_id, "position_id": manage_pos_id}
                                        need_wake_mark = True
                                self.db.append_position_journal(
                                    manage_pos_id,
                                    {
                                        "event": "SEMANTIC_DESK_CONCLUSION",
                                        "handoff_id": command.handoff_id,
                                        "action_id": command.action_id,
                                        "manage_action": manage_action_val,
                                        "manage_state": manage_state,
                                        "reason": command.reason,
                                        "note": command.note,
                                    },
                                    conn=conn,
                                )
                    elif command.outcome == "manage_handled":
                        pos_match = None
                        if command.position_id:
                            pos_match = conn.execute(
                                "SELECT position_id FROM positions WHERE position_id = ? AND strategy_leg = 'tg'",
                                (command.position_id,),
                            ).fetchone()
                        if pos_match is None:
                            pos_match = self.db.find_open_tg_position(
                                str(command.symbol or handoff.get("symbol") or ""),
                                root_message_id=str(handoff.get("root_message_id") or ""),
                                chat_id=str(handoff.get("chat_id") or ""),
                            )
                        if pos_match is not None:
                            manage_pos_id = pos_match["position_id"]
                            manage_state = "recorded"
                            self.db.append_position_journal(
                                manage_pos_id,
                                {
                                    "event": "SEMANTIC_DESK_CONCLUSION",
                                    "handoff_id": command.handoff_id,
                                    "action_id": command.action_id,
                                    "manage_action": "none",
                                    "manage_state": "recorded",
                                    "reason": command.reason,
                                    "note": command.note,
                                },
                                conn=conn,
                            )
                        else:
                            manage_state = "recorded_no_position"
                    if command.outcome in ("missed", "ignored") and handoff.get("action_id"):
                        self._cancel(conn, "tg", str(handoff["action_id"]), command.note or command.reason)
                    if handoff.get("review_id"):
                        rev_status = {"missed": "missed", "ignored": "ignored", "manage_handled": "resolved_manage"}[command.outcome]
                        self.db.resolve_tg_review(
                            str(handoff["review_id"]),
                            rev_status,
                            resolution_note_text,
                        )
                    updated_h = self.db.resolve_tg_handoff(
                        handoff["handoff_id"],
                        command.outcome,
                        resolution_action_label,
                        resolution_note_text,
                        resolved_by_action_id=command.action_id,
                    )
                    if handoff.get("chat_id") and handoff.get("root_message_id"):
                        self.db.resolve_tg_handoffs_by_ref(
                            chat_id=str(handoff["chat_id"]),
                            root_message_id=str(handoff["root_message_id"]),
                            status=command.outcome,
                            resolution_action=resolution_action_label,
                            resolution_reason=resolution_note_text,
                            resolved_by_action_id=command.action_id,
                        )
                self.db.log_event(
                    "TG_DESK",
                    "TG_DESK_HANDOFF_RESOLVED",
                    f"电报信息席已回传 {handoff['handoff_id']} ({handoff['symbol']}) -> {command.outcome}：{command.note or command.reason}",
                    {"handoff_id": handoff["handoff_id"], "outcome": command.outcome, "order_action_id": order_aid, "manage_action": manage_action_val, "position_id": manage_pos_id, "manage_state": manage_state},
                )
                state, result = "recorded", {
                    "handoff_id": handoff["handoff_id"],
                    "handoff_status": (updated_h or {}).get("status", command.outcome),
                    "outcome": command.outcome,
                    "order_action_id": order_aid,
                    "position_id": manage_pos_id,
                    "manage_action": manage_action_val,
                    "manage_action_id": manage_action_id,
                    "manage_state": manage_state,
                    "execution_result": exec_res,
                    "reason": command.note or command.reason,
                }
            receipt = self._insert(conn, leg, command.action_id, command.kind, payload, deadline,
                                   state=state, result=result)
            self.db.log_event("BOT", "PAPER_BOT_ACTION",
                              f"{leg} 提交 {command.kind} · {command.reason}",
                              {"action_id": command.action_id, "state": state})
        if self._wake_mark_fn is not None and (
            need_wake_mark
            or (isinstance(command, PaperBotTelegramReview) and command.decision.action == "approve_plan")
        ):
            self._wake_mark_fn()
        return receipt

    def _cancel(
        self, conn: sqlite3.Connection, leg: str, target_id: str, reason: str,
    ) -> tuple[str, dict[str, Any]]:
        target = conn.execute(
            """SELECT state FROM paper_actions
               WHERE strategy_leg = ? AND action_id = ? AND kind = 'open'""",
            (leg, target_id),
        ).fetchone()
        result = {"target_action_id": target_id, "reason": reason}
        if target is None or target["state"] != "queued":
            return "rejected", {**result, "reason": "对应开仓计划已执行、已撤销或不存在"}
        self._set_result(conn, leg, target_id, "cancelled", result)
        return "executed", result

    def handle_telegram_followup(self, item: Any, row: dict[str, Any], plan: dict[str, Any]) -> bool:
        """Execute explicit instructions attached to the original sender's trade."""
        intent = explicit_tg_manage_intent(item.text)
        if intent is None:
            return False
        action, pct, move_be = intent
        chat_id = str(item.chat_id or "").strip()
        root_id = str(item.root_message_id or item.reply_to_msg_id or "").strip()
        sym_hint = str(plan.get("symbol") or row.get("symbol") or "").upper().strip()
        if not item.sender_peer_id or not chat_id:
            return False
        action_id = f"tg:{chat_id}:{item.message_id}:followup"
        deadline = parse_time(item.timestamp_utc) + SIGNAL_TTL
        with self.db.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM paper_actions WHERE strategy_leg = 'tg' AND action_id = ?", (action_id,)
            ).fetchone():
                return True

            position: dict[str, Any] | None = None
            target_id = ""
            matched_root_id = ""
            pending_tk_id: str | None = None

            if root_id and root_id != item.message_id:
                original = conn.execute(
                    "SELECT o.peer, c.symbol FROM telegram_calls c JOIN tg_live_origins o USING(chat_id,message_id) WHERE c.chat_id=? AND c.message_id=?",
                    (chat_id, root_id),
                ).fetchone()
                if original is None or original["peer"] != item.sender_peer_id:
                    return False
                if sym_hint and sym_hint not in ("GENERAL", str(original["symbol"] or "").upper()):
                    return False
                matched_root_id = root_id
                target_id = f"tg:{chat_id}:{root_id}"
                pos_row = conn.execute(
                    """SELECT * FROM positions WHERE strategy_leg = 'tg'
                       AND status = 'open' AND signal_root_id = ?""",
                    (target_id,),
                ).fetchone()
                if pos_row is not None:
                    position = dict(pos_row)
            else:
                if not sym_hint or sym_hint == "GENERAL":
                    return False
                for p_row in conn.execute(
                    """SELECT * FROM positions
                       WHERE strategy_leg = 'tg' AND status = 'open' AND UPPER(symbol) = ?
                       ORDER BY opened_at_utc DESC""",
                    (sym_hint,),
                ).fetchall():
                    s_root = str(p_row["signal_root_id"] or "")
                    if not s_root.startswith(f"tg:{chat_id}:"):
                        continue
                    r_mid = s_root.rsplit(":", 1)[-1]
                    orig = conn.execute(
                        "SELECT peer FROM tg_live_origins WHERE chat_id=? AND message_id=?",
                        (chat_id, r_mid),
                    ).fetchone()
                    if orig is not None and orig["peer"] == item.sender_peer_id:
                        position = dict(p_row)
                        target_id = s_root
                        matched_root_id = r_mid
                        break

                if position is None:
                    for q_row in conn.execute(
                        """SELECT action_id, payload_json FROM paper_actions
                           WHERE strategy_leg = 'tg' AND kind = 'open' AND state = 'queued'
                             AND upper(json_extract(payload_json, '$.proposal.symbol')) = ?
                           ORDER BY created_at_utc DESC""",
                        (sym_hint,),
                    ).fetchall():
                        q_payload = json.loads(q_row["payload_json"] or "{}")
                        tg_src = q_payload.get("tg_source") or {}
                        q_chat = str(tg_src.get("chat_id") or "")
                        q_root = str(tg_src.get("root_message_id") or tg_src.get("message_id") or "")
                        q_aid = str(q_row["action_id"])
                        if not q_chat and q_aid.startswith("tg:"):
                            parts = q_aid.split(":", 2)
                            if len(parts) == 3:
                                q_chat, q_root = parts[1], parts[2]
                        if q_chat != chat_id or not q_root:
                            continue
                        orig = conn.execute(
                            "SELECT peer FROM tg_live_origins WHERE chat_id=? AND message_id=?",
                            (chat_id, q_root),
                        ).fetchone()
                        if orig is not None and orig["peer"] == item.sender_peer_id:
                            target_id = q_aid
                            matched_root_id = q_root
                            break

            if position is None and action in ("cancel", "close_all"):
                tk_cand = self.db.find_pending_tg_ticket(sym_hint, root_message_id=matched_root_id, chat_id=chat_id)
                if tk_cand is not None:
                    tk_cid = str(tk_cand.get("candidate_id") or tk_cand.get("source_tag") or "")
                    tk_root = tk_cid.rsplit(":", 1)[-1] if tk_cid.startswith(f"tg:{chat_id}:") else matched_root_id
                    if tk_root:
                        orig = conn.execute(
                            "SELECT peer FROM tg_live_origins WHERE chat_id=? AND message_id=?",
                            (chat_id, tk_root),
                        ).fetchone()
                        if orig is not None and orig["peer"] == item.sender_peer_id:
                            pending_tk_id = str(tk_cand["ticket_id"])
                            if not matched_root_id:
                                matched_root_id = tk_root
                            if not target_id:
                                target_id = tk_cid or pending_tk_id

            if position is not None and action != "cancel":
                position_id = position["position_id"]
                m_payload = {
                    "position_id": position_id,
                    "request": {
                        "action": action,
                        "reason": "电报原发人回复管理原单",
                        "review_id": None,
                        "stop_price": None,
                        "pct": pct,
                        "move_be": move_be,
                    },
                }
                if action == "close_all":
                    cached_q = self._latest_quotes.get(instrument_key(position))
                    if cached_q is not None and cached_q.is_current(datetime.now(TZ_UTC)):
                        m_state, m_res = self._manage(conn, "tg", position, m_payload, cached_q)
                        self._insert(conn, "tg", action_id, "manage", m_payload, deadline, state=m_state, result=m_res)
                        return True
                self._insert(conn, "tg", action_id, "manage", m_payload, deadline)
                return True

            if action not in ("cancel", "close_all"):
                return False

            state, result = (
                self._cancel(conn, "tg", target_id, "电报群回复撤单或提前退出")
                if target_id
                else ("rejected", {"target_action_id": target_id, "reason": "未找到排队单"})
            )
            if pending_tk_id:
                self.db.cancel_pending_ticket(pending_tk_id, "电报群回复撤单或提前退出")
                state = "executed"
                result = {**result, "cancelled_ticket_id": pending_tk_id, "reason": "电报群回复撤单或提前退出"}
            if state == "executed":
                self._insert(conn, "tg", action_id, "cancel", {}, deadline, state=state, result=result)
                self.db.resolve_tg_handoffs_by_ref(
                    action_id=target_id or None,
                    chat_id=chat_id,
                    root_message_id=matched_root_id or None,
                    status="missed",
                    resolution_action="cancel",
                    resolution_reason="电报群原发人明确撤单",
                    resolved_by_action_id=action_id,
                )
                return True
            return False

    def handle_fallback_stop_update(self, item: Any, row: dict[str, Any], plan: dict[str, Any]) -> bool:
        """群主后补正式止损价时，自动热更新替换已由兜底止损接管的在途仓位或排队工单."""
        new_stop = plan.get("stop_loss")
        if new_stop is None or float(new_stop) <= 0:
            return False
        chat_id = str(getattr(item, "chat_id", None) or "").strip()
        root_id = str(getattr(item, "root_message_id", None) or getattr(item, "reply_to_msg_id", None) or "").strip()
        if not chat_id or not root_id:
            return False
        target_cid = f"tg:{chat_id}:{root_id}"

        with self.db._lock, self.db._connect() as conn:
            orig = conn.execute(
                "SELECT peer FROM tg_live_origins WHERE chat_id=? AND message_id=?",
                (chat_id, root_id),
            ).fetchone()
            if orig is None or not getattr(item, "sender_peer_id", None) or orig["peer"] != item.sender_peer_id:
                return False
            pos = conn.execute(
                """SELECT position_id FROM positions
                   WHERE strategy_leg = 'tg' AND status = 'open' AND signal_root_id = ?""",
                (target_cid,),
            ).fetchone()
            queued_act = conn.execute(
                """SELECT payload_json FROM paper_actions
                   WHERE strategy_leg = 'tg' AND action_id = ? AND kind = 'open' AND state = 'queued'""",
                (target_cid,),
            ).fetchone()

        if pos is not None:
            self.desk.replace_fallback_stop(
                pos["position_id"],
                float(new_stop),
                tp1_price=plan.get("tp1_price"),
                tp2_price=plan.get("tp2_price"),
                reason=f"tg_leader_msg_{getattr(item, 'message_id', '')}",
            )
            return True

        if queued_act is not None:
            payload = json.loads(queued_act["payload_json"])
            prop = dict(payload.get("proposal") or {})
            side = str(prop.get("side") or "").lower()
            entry_px = float(prop.get("entry_price") or 0.0)
            old_sl = float(prop.get("stop_price") or 0.0)
            new_sl = float(new_stop)
            is_wider = old_sl > 0 and (
                (side == "long" and new_sl < old_sl - 1e-12)
                or (side == "short" and new_sl > old_sl + 1e-12)
            )
            if plan.get("tp1_price") is not None and float(plan["tp1_price"]) > 0:
                tp1_f = float(plan["tp1_price"])
                if entry_px <= 0 or (side == "long" and tp1_f > entry_px) or (side == "short" and tp1_f < entry_px):
                    prop["tp1_price"] = tp1_f
                    if not prop.get("tp2_price"):
                        prop["take_profit_price"] = tp1_f
            if plan.get("tp2_price") is not None and float(plan["tp2_price"]) > 0:
                tp2_f = float(plan["tp2_price"])
                if entry_px <= 0 or (side == "long" and tp2_f > entry_px) or (side == "short" and tp2_f < entry_px):
                    prop["tp2_price"] = tp2_f
                    prop["take_profit_price"] = tp2_f

            sym = str(prop.get("symbol") or plan.get("symbol") or "")
            reason_tag = f"tg_leader_msg_{getattr(item, 'message_id', '')}"
            if is_wider:
                notes = list(payload.get("fallback_sl_notes") or [])
                notes.append({
                    "event": "OFFICIAL_SL_NOT_WIDENED",
                    "action": "replace_stop",
                    "old_stop": old_sl,
                    "official_stop": new_sl,
                    "active_stop": old_sl,
                    "kept_tighter_stop": True,
                    "reason": reason_tag,
                    "ts_utc": now_utc_iso(),
                })
                payload["fallback_sl_notes"] = notes
                payload["proposal"] = prop
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE paper_actions SET payload_json = ?, updated_at_utc = ? WHERE strategy_leg = 'tg' AND action_id = ? AND state = 'queued'",
                        (json.dumps(payload, ensure_ascii=False), now_utc_iso(), target_cid),
                    )
                msg = f"{sym} 排队单群主正式止损 {new_sl:.6g} 宽于兜底止损 {old_sl:.6g}，按只收紧不放宽原则保留 {old_sl:.6g}"
                self.db.log_event("RISK", "TG_FALLBACK_SL_KEPT_TIGHTER", msg, {"candidate_id": target_cid, "old_stop": old_sl, "official_stop": new_sl})
                return True

            prop["stop_price"] = new_sl
            notes = list(payload.get("fallback_sl_notes") or [])
            notes.append({
                "event": "OFFICIAL_SL_APPLIED",
                "action": "replace_stop",
                "old_stop": old_sl,
                "new_stop": new_sl,
                "official_stop": new_sl,
                "kept_tighter_stop": False,
                "reason": reason_tag,
                "ts_utc": now_utc_iso(),
            })
            payload["fallback_sl_notes"] = notes
            payload["proposal"] = prop
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE paper_actions SET payload_json = ?, updated_at_utc = ? WHERE strategy_leg = 'tg' AND action_id = ? AND state = 'queued'",
                    (json.dumps(payload, ensure_ascii=False), now_utc_iso(), target_cid),
                )
            from .notifier import emit_alert

            msg = f"{sym} 排队单已用群主正式止损 {new_sl:.6g} 替换兜底止损 {old_sl:.6g}"
            self.db.log_event("RISK", "TG_FALLBACK_SL_REPLACED", msg, {"candidate_id": target_cid, "old_stop": old_sl, "new_stop": new_sl})
            if not getattr(self.desk, "isolated", False):
                emit_alert("TG_FALLBACK_SL_UPDATED", f"TG 兜底止损已正式更新 · {sym}", msg, dedup_key=f"tg_fb_upd:{target_cid}:{new_sl}", severity="ACTION")
            return True
        return False

    def process_tg_fallback_stop_drafts(
        self,
        now: Optional[datetime] = None,
        candles_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> int:
        """扫描超时或立即开仓的缺止损白名单草稿单，自动挂 2×ATR/-4% 兜底止损建仓并等待官方止损热替换."""
        self._last_fallback_taken_keys = set()
        if not self.enabled:
            return 0
        now_dt = now or datetime.now(TZ_UTC)
        cfg = load_risk_limits()
        perp_cfg = cfg.get("perp_desk_limits", {})
        if not bool(perp_cfg.get("tg_auto_fallback_sl_enabled", True)):
            return 0
        delay_sec = max(0.0, float(perp_cfg.get("tg_fallback_sl_delay_minutes", 0.0)) * 60.0)
        max_age_sec = float(perp_cfg.get("tg_fallback_sl_max_age_minutes", 45.0)) * 60.0
        tp1_r_mult = float(perp_cfg.get("tg_fallback_tp1_r_multiple", 1.5))

        with self.db._lock, self.db._connect() as conn:
            drafts = conn.execute(
                """SELECT o.chat_id, o.message_id, o.peer, o.symbol, o.message_at,
                          c.call_id, c.group_name, c.sender, c.direction, c.raw_text, c.ref_price_usd, c.created_at_utc, c.plan_json,
                          r.review_id
                   FROM tg_live_origins o
                   JOIN telegram_calls c USING(chat_id, message_id)
                   JOIN tg_signal_reviews r ON r.call_id = c.call_id
                   WHERE o.draft = 1 AND o.completed_by IS NULL
                     AND r.status = 'pending' AND r.reason IN ('pending_details_missing_stop_loss', 'ambiguous_or_incomplete_plan')
                     AND c.mode = ? AND c.is_duplicate_narrative = 0""",
                (LIVE_TELEGRAM_MODE,),
            ).fetchall()

        taken = 0
        btc_reg = get_active_btc_regime()
        uni_reg = get_unified_regime(self.db.db_path, btc_regime=btc_reg)
        loader = candles_fn or (lambda s: fetch_candles_and_levels(s, interval="1h", bars=24, timeout=4.0))

        for row in drafts:
            d = dict(row)
            try:
                created_dt = parse_time(str(d["created_at_utc"]))
            except Exception:
                continue
            age_s = (now_dt - created_dt).total_seconds()
            if age_s < -5.0 or age_s < delay_sec - 1e-6 or age_s > max_age_sec:
                continue
            plan = json.loads(d.get("plan_json") or "{}")
            sym = str(plan.get("symbol") or d.get("symbol") or "").upper().strip()
            side = str(plan.get("side") or d.get("direction") or "").lower().strip()
            entry = float(plan.get("entry_price") or d.get("ref_price_usd") or 0.0)
            missing_entry_filled = False
            if entry <= 0 and sym not in ("", "GENERAL") and side in ("long", "short"):
                cached_q = self._latest_quotes.get(f"perp:{sym}")
                if cached_q is not None and math.isfinite(cached_q.price) and cached_q.price > 0:
                    entry = float(cached_q.price)
                    missing_entry_filled = True
                if entry <= 0:
                    try:
                        alt_px = fetch_alt_perp_prices([sym], timeout=2.5)
                        if sym in alt_px and float(alt_px[sym][0]) > 0:
                            entry = float(alt_px[sym][0])
                            missing_entry_filled = True
                    except Exception:
                        pass
                if entry <= 0:
                    try:
                        c_fb = loader(sym)
                        c_bars = c_fb.get("candles") or []
                        if c_bars and float(c_bars[-1].get("c") or 0) > 0:
                            entry = float(c_bars[-1]["c"])
                            missing_entry_filled = True
                    except Exception:
                        pass
            if sym in ("", "GENERAL") or side not in ("long", "short") or entry <= 0:
                continue

            fb_stop, dist, basis = compute_tg_fallback_stop(sym, side, entry, cfg, candles_fn=loader)
            tp1_px = plan.get("tp1_price")
            if tp1_px is None:
                tp1_px = round(entry + dist * tp1_r_mult, 12) if side == "long" else round(entry - dist * tp1_r_mult, 12)

            fb_plan = {
                **plan,
                "symbol": sym,
                "side": side,
                "entry_price": entry,
                "stop_loss": fb_stop,
                "tp1_price": float(tp1_px),
                "take_profits": plan.get("take_profits") or [float(tp1_px)],
                "order_type": "market",
                "is_pending_details": False,
                "has_complete_plan": True,
                "missing_entry_filled": missing_entry_filled,
                "original_at": d["created_at_utc"],
            }
            item = TelegramIngestItem(
                group_name=str(d["group_name"]),
                sender=str(d["sender"]),
                message_id=str(d["message_id"]),
                chat_id=str(d["chat_id"]),
                text=str(d["raw_text"]),
                timestamp_utc=utc_text(now_dt),
                root_message_id=str(d["message_id"]),
                mode=LIVE_TELEGRAM_MODE,
            )
            ev_res = evaluate_tg_whitelist_signal(
                item,
                {"call_id": d["call_id"], "symbol": sym, "direction": side, "is_duplicate_narrative": 0},
                fb_plan,
                limits_cfg=cfg,
                btc_regime=btc_reg,
                verified_completion=True,
                fallback_stop=True,
                unified_regime=uni_reg,
            )
            if not ev_res.get("auto_ticket"):
                continue

            tk = self.desk.ensure_auto_ticket_for_tg_signal(
                item,
                {"call_id": d["call_id"], "chat_id": d["chat_id"], "root_message_id": d["message_id"], "sender": d["sender"]},
                fb_plan,
                ev_res,
                enqueue=self.enqueue_signal,
            )
            if tk is None:
                continue

            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE tg_live_origins SET completed_by = 'AUTO_FALLBACK' WHERE chat_id = ? AND message_id = ? AND completed_by IS NULL",
                    (d["chat_id"], d["message_id"]),
                )
            self.db.update_tg_call_meta(
                d["call_id"],
                verdict=ev_res["verdict"],
                reason=ev_res["reason"],
                tp_mode=ev_res.get("tp_mode", ""),
                ticket_id=tk.get("ticket_id"),
                plan=fb_plan,
            )
            resolve_note = (
                f"缺止损已按交易台硬止损 {fb_stop:.6g} ({basis}) 立即开仓，等待官方止损热替换"
                if delay_sec <= 0.0
                else f"超过{int(delay_sec//60)}分钟未补止损，已按兜底止损 {fb_stop:.6g} 自动建仓接管"
            )
            self.db.resolve_tg_review(
                d["review_id"],
                "resolved_fallback_sl",
                resolve_note,
                ticket_id=tk.get("ticket_id"),
            )
            self.db.resolve_tg_handoffs_by_ref(
                review_id=d["review_id"],
                call_id=d["call_id"],
                status="resolved_fallback_sl",
                resolution_action="fallback_sl",
                resolution_reason=resolve_note,
            )
            msg = (
                f"{sym} ({side.upper()}) 缺止损立即按交易台硬止损 {fb_stop:.6g} (-{dist/entry*100:.2f}%, {basis}) 建模拟仓接管，等待官方止损热替换"
                if delay_sec <= 0.0
                else f"{sym} ({side.upper()}) 原单超时 {int(age_s//60)}m 未补止损，系统已自动挂兜底止损 {fb_stop:.6g} (-{dist/entry*100:.2f}%) 建模拟仓接管"
            )
            self.db.log_event("RISK", "TG_FALLBACK_SL_TAKEOVER", msg, {"call_id": d["call_id"], "stop_price": fb_stop, "basis": basis})
            if not getattr(self.desk, "isolated", False):
                from .notifier import emit_alert

                emit_alert(
                    "TG_FALLBACK_SL_TAKEOVER",
                    f"TG 自动兜底止损接管 · {sym} ({side})",
                    msg,
                    dedup_key=f"tg_fb_take:{d['chat_id']}:{d['message_id']}",
                    payload={"call_id": d["call_id"], "stop_price": fb_stop},
                    severity="ACTION",
                )
            self._last_fallback_taken_keys.add((str(d["chat_id"]), str(d["message_id"])))
            taken += 1
        return taken

    def _pending(self, conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            """SELECT * FROM paper_actions WHERE state = 'queued'
               ORDER BY CASE WHEN kind = 'manage' THEN 0 ELSE 1 END, created_at_utc, rowid LIMIT 100"""
        ).fetchall()

    def instruments(self) -> list[dict[str, Any]]:
        with self.db._lock, self.db._connect() as conn:
            instruments = []
            for row in self._pending(conn):
                payload = json.loads(row["payload_json"])
                if row["kind"] == "open":
                    instruments.append(payload["proposal"])
                else:
                    pos = conn.execute("SELECT * FROM positions WHERE position_id = ? AND status = 'open'",
                                       (payload["position_id"],)).fetchone()
                    if pos:
                        instruments.append(dict(pos))
        return instruments

    @staticmethod
    def _limits() -> dict[str, Any]:
        cfg = load_risk_limits()
        tag_mode = is_paper_tag_not_block(cfg)
        limits = effective_perp_limits(cfg) if tag_mode else dict(cfg["perp_desk_limits"])
        cfg["perp_desk_limits"] = limits
        limits["max_risk_per_trade_usd_cap"] = min(100.0, float(limits["max_risk_per_trade_usd_cap"]))
        port_cap = 600.0 if tag_mode else 300.0
        limits["max_portfolio_open_risk_usd"] = min(port_cap, float(limits["max_portfolio_open_risk_usd"]))
        limits["tg_max_risk_per_trade_usd_cap"] = min(
            limits["max_risk_per_trade_usd_cap"], float(limits["tg_max_risk_per_trade_usd_cap"])
        )
        limits["tg_enforce_usd_cap"] = True
        return cfg

    def _open(
        self, plan: dict[str, Any], quote: PaperQuote,
    ) -> tuple[str, dict[str, Any]] | None:
        proposal = ProposalRequest.model_validate(plan["proposal"])
        limits_cfg = self._limits()
        tag_mode = is_paper_tag_not_block(limits_cfg)
        runtime_tags: list[str] = []
        qmode = "fallback_0.15pct_est" if proposal.venue == "onchain_meme" else "hl_perp_2.5bps_est"
        rt_loss: float | None = None
        ely_order = _elysium_consensus_order(proposal)
        prop_chain_lc = str(proposal.chain or "").strip().lower()
        ely_tier_val = str(
            getattr(proposal, "ely_tier", None)
            or (proposal.scores or {}).get("ely_tier")
            or ("early" if "早期档" in (proposal.system_tags or []) else "main")
        ).strip().lower()
        if prop_chain_lc == "elysium" and proposal.venue == "onchain_meme" and not getattr(self.desk, "isolated", False):
            ely_limit_err = self.desk.check_elysium_entry_limits(proposal.address, cfg=limits_cfg)
            if ely_limit_err:
                return "rejected", {"blocker": "elysium_entry_limit", "reason": ely_limit_err}
        if ely_order and not proposal.address:
            return "rejected", {"blocker": "quote_sim_unverified", "reason": "缺少 Elysium 代币地址，无法试买试卖"}
        is_rh_or_main = not getattr(self.desk, "isolated", False) or prop_chain_lc in ("robinhood", "elysium")
        if proposal.venue == "onchain_meme" and proposal.address and is_rh_or_main:
            sim_amt = float(proposal.requested_notional_usd or (float(proposal.requested_risk_usd or 100.0) * 2.0))
            sim = extract_reusable_upstream_qsim(proposal.upstream_qsim, max_age_s=15.0)
            if sim is None or (ely_order and elysium_paper_quote_issue(sim, sim_amt)):
                sim = fetch_quorum_quote_sim(
                    proposal.chain,
                    proposal.address,
                    amount_usd=sim_amt,
                    side="buy",
                    fresh=ely_order,
                )
            if not sim.get("ok"):
                return "queued", {
                    "reason": f"eth_call /api/quote_sim 超时或失败，留队下轮重试 ({sim.get('reason') or 'timeout'})",
                    "blocker": "quote_sim_timeout",
                    "quote_mode": "quote_sim_timeout",
                    "tradable": False,
                    "quote_at": utc_text(quote.observed_at),
                    "quote_source": quote.source,
                }
            if ely_order:
                issue = elysium_paper_quote_issue(sim, sim_amt)
                if issue:
                    return ("queued" if issue == "quote_sim_unverified" else "rejected"), {
                        "reason": "Elysium 公开通道买卖或税费校验未通过", "blocker": issue,
                        "roundtrip_loss_pct": sim.get("roundtrip_loss_pct"), "quote_at": utc_text(quote.observed_at),
                    }
            if prop_chain_lc == "elysium":
                cost_issue = elysium_quote_cost_issue(sim, ely_tier_val, limits_cfg)
                if cost_issue:
                    return "rejected", {
                        "reason": cost_issue[1],
                        "blocker": cost_issue[0],
                        "quote_mode": str(sim.get("quote_mode") or "eth_call_quote_sim"),
                        "tradable": sim.get("tradable"),
                        "roundtrip_loss_pct": sim.get("roundtrip_loss_pct"),
                        "buy_slippage_pct": sim.get("buy_slippage_pct"),
                        "sell_slippage_pct": sim.get("sell_slippage_pct"),
                        "buy_tax_pct": sim.get("buy_tax_pct"),
                        "sell_tax_pct": sim.get("sell_tax_pct"),
                        "quote_at": utc_text(quote.observed_at),
                        "quote_source": quote.source,
                    }
            rt_val = sim.get("roundtrip_loss_pct")
            btax = sim.get("buy_tax_pct")
            stax = sim.get("sell_tax_pct")
            whitelisted_only = bool(sim.get("whitelisted_router_only")) or is_whitelisted_router_restricted(sim.get("router_used"))
            if whitelisted_only:
                return "rejected", {
                    "reason": (
                        f"eth_call /api/quote_sim 拦截：Hook 白名单限售路由盘 "
                        f"(router_used={sim.get('router_used')})，无许可路由无法卖出（定向貔貅）"
                    ),
                    "blocker": "quote_sim_whitelisted_router_only",
                    "quote_mode": str(sim.get("quote_mode") or "eth_call_quote_sim"),
                    "tradable": False,
                    "router_used": sim.get("router_used"),
                    "roundtrip_loss_pct": rt_val,
                    "buy_slippage_pct": sim.get("buy_slippage_pct"),
                    "sell_slippage_pct": sim.get("sell_slippage_pct"),
                    "buy_tax_pct": btax,
                    "sell_tax_pct": stax,
                    "quote_at": utc_text(quote.observed_at),
                    "quote_source": quote.source,
                }
            high_tax = (btax is not None and float(btax) > 15.0) or (stax is not None and float(stax) > 15.0)
            high_loss = rt_val is not None and float(rt_val) > 20.0
            if not sim.get("tradable", False) or high_tax or high_loss:
                blocker = (
                    "quote_sim_untradable"
                    if not sim.get("tradable", False)
                    else ("quote_sim_high_tax" if high_tax else "quote_sim_high_loss")
                )
                return "rejected", {
                    "reason": (
                        f"eth_call /api/quote_sim 拦截 "
                        f"(tradable={sim.get('tradable')}, loss={rt_val}%, buy_tax={btax}%, sell_tax={stax}%)"
                    ),
                    "blocker": blocker,
                    "quote_mode": str(sim.get("quote_mode") or "eth_call_quote_sim"),
                    "tradable": sim.get("tradable"),
                    "roundtrip_loss_pct": rt_val,
                    "buy_slippage_pct": sim.get("buy_slippage_pct"),
                    "sell_slippage_pct": sim.get("sell_slippage_pct"),
                    "buy_tax_pct": btax,
                    "sell_tax_pct": stax,
                    "quote_at": utc_text(quote.observed_at),
                    "quote_source": quote.source,
                }
            if sim.get("buy_price"):
                fill = float(sim["buy_price"])
            elif sim.get("buy_slippage_pct") is not None:
                buy_slip = max(0.0, float(sim["buy_slippage_pct"]))
                fill = quote.price * (1.0 + buy_slip / 100.0) if proposal.side == "long" else quote.price * max(0.01, 1.0 - buy_slip / 100.0)
            else:
                fill = paper_entry_price(proposal.venue, proposal.side, quote.price)
            qmode = str(sim.get("quote_mode") or "eth_call_quote_sim")
            rt_loss = float(rt_val) if rt_val is not None else None
        elif proposal.venue == "onchain_meme" and getattr(self.desk, "isolated", False):
            fill = paper_entry_price(proposal.venue, proposal.side, quote.price)
            qmode = "shadow_dex_est"
        else:
            fill = paper_entry_price(proposal.venue, proposal.side, quote.price)
        is_rh_wave1 = (
            (prop_chain_lc == "robinhood" and proposal.signal_wave == "首波")
            or (prop_chain_lc == "elysium" and (proposal.signal_wave == "首波" or ely_tier_val in ("early", "main")))
        )
        is_fresh_rh_wave1 = False
        if is_rh_wave1:
            raw_emitted = plan.get("emitted_ts")
            if raw_emitted is None:
                raw_emitted = proposal.emitted_ts
            if raw_emitted is None and isinstance(proposal.scores, dict):
                raw_emitted = proposal.scores.get("emitted_ts")
            ref_dt: datetime | None = None
            if raw_emitted is not None:
                try:
                    ev = float(raw_emitted)
                    if math.isfinite(ev) and ev > 0:
                        ref_dt = datetime.fromtimestamp(ev, tz=TZ_UTC)
                except (TypeError, ValueError):
                    ref_dt = None
            if ref_dt is None and plan.get("observed_at"):
                try:
                    ref_dt = parse_time(str(plan["observed_at"]))
                except ValueError:
                    ref_dt = None
            if ref_dt is not None:
                age_s = (datetime.now(TZ_UTC) - ref_dt).total_seconds()
                is_fresh_rh_wave1 = 0.0 <= age_s <= 180.0

        if proposal.smart_money_avg_price and proposal.source_tag == "auto_quorum_radar":
            sm_mult = 2.5 if is_fresh_rh_wave1 else 2.0
            cap = proposal.smart_money_avg_price * sm_mult
            if fill > cap:
                return "queued", {"reason": f"含滑点成交价超过聪明钱均价 {sm_mult:.1f} 倍（保命锁禁追高）", "blocker": "smart_money_cap",
                                  "fill_price": fill, "smart_money_cap": cap}

        is_verified_comp = proposal.strategy_leg == "tg" and bool(proposal.tg_verified_completion)
        rh_extract_mult = onchain_extract_multiple(proposal.chain, limits_cfg)
        stop_mult = elysium_stop_multiplier(limits_cfg) if prop_chain_lc == "elysium" else 0.55
        if is_verified_comp:
            need_band = not (plan["entry_min"] <= fill <= plan["entry_max"])
        elif is_rh_wave1 and proposal.side == "long":
            if fill <= proposal.entry_price:
                if fill <= proposal.stop_price:
                    return "queued", {
                        "reason": "实时价格已跌破计划止损位", "blocker": "below_stop_loss",
                        "fill_price": fill, "stop_price": proposal.stop_price,
                    }
                if fill >= proposal.entry_price * 0.75:
                    need_band = False
                    if fill < proposal.entry_price:
                        proposal = proposal.model_copy(update={
                            "stop_price": round(fill * stop_mult, 12),
                            "take_profit_price": round(fill * rh_extract_mult, 12),
                        })
                        runtime_tags.append("低价优价成交")
                else:
                    need_band = True
            else:
                drift_pct_up = ((fill - proposal.entry_price) / proposal.entry_price * 100.0) if proposal.entry_price > 0 else 0.0
                allow_shadow_band = (
                    (getattr(self.desk, "isolated", False) or bool(plan.get("shadow_band_bypass")))
                    and plan.get("entry_max") is not None
                    and fill <= float(plan.get("entry_max") or 0.0)
                    and drift_pct_up <= 35.0 + 1e-9
                )
                max_up_pct = 30.0 if is_fresh_rh_wave1 else 15.0
                if allow_shadow_band:
                    need_band = False
                    runtime_tags.append(f"影子边际追单({drift_pct_up:+.1f}%)")
                elif drift_pct_up <= max_up_pct + 1e-9:
                    if is_fresh_rh_wave1:
                        need_band = False
                        runtime_tags.append(f"新鲜首波追单({drift_pct_up:+.1f}%)")
                    else:
                        need_band = plan.get("entry_max") is not None and fill > plan["entry_max"]
                    if not need_band and prop_chain_lc == "elysium":
                        proposal = proposal.model_copy(update={
                            "stop_price": round(fill * stop_mult, 12),
                            "take_profit_price": round(fill * rh_extract_mult, 12),
                        })
                else:
                    return "queued", {
                        "reason": f"含滑点价格向上追高 {drift_pct_up:+.1f}% > 上限 +{max_up_pct:.0f}%",
                        "blocker": "outside_band",
                        "fill_price": fill,
                        "entry_min": plan["entry_min"],
                        "entry_max": plan["entry_max"],
                    }
        elif proposal.side == "long":
            if fill < plan["entry_min"]:
                if fill <= proposal.stop_price:
                    return "queued", {
                        "reason": "实时价格已跌破计划止损位", "blocker": "below_stop_loss",
                        "fill_price": fill, "stop_price": proposal.stop_price,
                    }
                need_band = False
                if proposal.venue == "onchain_meme":
                    proposal = proposal.model_copy(update={
                        "stop_price": round(fill * stop_mult, 12),
                        "take_profit_price": round(fill * rh_extract_mult, 12),
                    })
                runtime_tags.append("低价优价成交")
            else:
                need_band = plan.get("entry_max") is not None and fill > plan["entry_max"]
        else:
            if fill > plan["entry_max"]:
                if fill >= proposal.stop_price:
                    return "queued", {
                        "reason": "实时价格已突破空单止损位", "blocker": "above_stop_loss",
                        "fill_price": fill, "stop_price": proposal.stop_price,
                    }
                need_band = False
                runtime_tags.append("高价空单优价成交")
            else:
                need_band = fill < plan["entry_min"]
        need_comp = False
        comp_low = comp_high = 0.0
        if is_verified_comp:
            comp_low, comp_high = tg_completion_band(
                proposal.entry_price, proposal.stop_price, proposal.tp1_price,
                proposal.side, limits_cfg,
            )
            need_comp = not (max(comp_low, plan["entry_min"]) <= fill <= min(comp_high, plan["entry_max"]))
        if need_comp or need_band:
            drift_pct = ((fill - proposal.entry_price) / proposal.entry_price * 100.0) if proposal.entry_price > 0 else 0.0
            if not tag_mode or abs(drift_pct) > 25.0:
                if need_comp:
                    return "queued", {
                        "reason": "含滑点报价超市价区间或含费用 TP1 收益风险比不足",
                        "blocker": "completion_net_rr", "fill_price": fill,
                        "entry_min": max(comp_low, plan["entry_min"]),
                        "entry_max": min(comp_high, plan["entry_max"]),
                    }
                return "queued", {
                    "reason": "含滑点价格超区间", "blocker": "outside_band", "fill_price": fill,
                    "entry_min": plan["entry_min"], "entry_max": plan["entry_max"],
                }
            runtime_tags.append(f"偏离报单价追单({drift_pct:+.1f}%)")
            new_stop = proposal.stop_price
            new_tp1 = proposal.tp1_price
            new_tp = proposal.take_profit_price
            stop_invalid = (proposal.side == "long" and new_stop >= fill) or (proposal.side == "short" and new_stop <= fill)
            if stop_invalid:
                new_stop = round(fill * 0.96, 12) if proposal.side == "long" else round(fill * 1.04, 12)
                runtime_tags.append("追单重算保护止损(-4%)")
                stop_d = abs(fill - new_stop)
                if new_tp1 is not None:
                    inv_tp1 = (proposal.side == "long" and new_tp1 <= fill) or (proposal.side == "short" and new_tp1 >= fill)
                    if inv_tp1:
                        new_tp1 = round(fill + stop_d * 1.5, 12) if proposal.side == "long" else round(fill - stop_d * 1.5, 12)
                if new_tp is not None:
                    inv_tp = (proposal.side == "long" and new_tp <= fill) or (proposal.side == "short" and new_tp >= fill)
                    if inv_tp:
                        new_tp = new_tp1 or (round(fill + stop_d * 1.5, 12) if proposal.side == "long" else round(fill - stop_d * 1.5, 12))
                proposal = proposal.model_copy(update={
                    "stop_price": new_stop, "tp1_price": new_tp1, "take_profit_price": new_tp,
                })

        if proposal.strategy_leg == "tg":
            market = get_active_btc_regime()
            if market["source"] == "offline_default":
                if tag_mode:
                    runtime_tags.append("大盘缓存缺省·按震荡试跑")
                    market = {**market, "regime": market.get("regime") or "Chop"}
                else:
                    return "queued", {"reason": "缺少实时 BTC 市况", "blocker": "regime_unavailable"}
            uni = get_unified_regime(self.db.db_path, btc_regime=market)
            u_mult = float(uni.get("regime_multiplier") if uni.get("regime_multiplier") is not None else 0.6)
            if u_mult <= 0.0:
                if tag_mode:
                    runtime_tags.append("极端环境0.0x·微仓试单")
                    proposal = proposal.model_copy(update={"requested_risk_usd": 20.0})
                else:
                    raise ValueError("统一环境系数 0.0x（极端核弹熔断），电报信号暂停开仓")
            elif proposal.side == "long" and market["regime"] == "Dump" and proposal.requested_risk_usd is None:
                light_mult = round(max(0.3, min(0.5, u_mult if u_mult <= 0.6 else 0.35)), 2)
                proposal = proposal.model_copy(update={"requested_risk_usd": round(max(10.0, 100.0 * light_mult), 2)})
        account = self.db.get_account_summary()
        req_bucket = classify_budget_bucket(proposal.venue, proposal.strategy_leg)
        if any(
            instrument_key(p) == instrument_key(plan["proposal"])
            and classify_budget_bucket(str(p.get("venue") or ""), str(p.get("strategy_leg") or "")) == req_bucket
            for p in account["open_positions"]
        ):
            raise ValueError("同一策略桶内已有该标的模拟持仓，合并计算风险并阻止重复开仓")
        merged_prop_tags = list(dict.fromkeys([t for t in list(proposal.system_tags or []) + runtime_tags if t]))
        if len(merged_prop_tags) > 1 and "标准顺势单" in merged_prop_tags:
            merged_prop_tags.remove("标准顺势单")
        merged_scores = dict(proposal.scores or {})
        if proposal.strategy_leg == "tg":
            tg_src = plan.get("tg_source") if isinstance(plan.get("tg_source"), dict) else {}
            s_cid = str(tg_src.get("chat_id") or "").strip()
            s_rid = str(tg_src.get("root_message_id") or tg_src.get("message_id") or "").strip()
            if s_cid and s_rid and not merged_scores.get("signal_root_id"):
                merged_scores["signal_root_id"] = f"tg:{s_cid}:{s_rid}"
        if plan.get("fallback_sl_notes"):
            merged_scores["fallback_sl_notes"] = json.dumps(plan["fallback_sl_notes"], ensure_ascii=False)
        proposal = proposal.model_copy(update={
            "entry_price": fill,
            "sz_decimals": quote.size_decimals,
            "market_max_leverage": quote.max_leverage,
            "scores": merged_scores or None,
            "system_tags": merged_prop_tags or ["标准顺势单"],
        })
        ticket = self.desk.create_proposal_ticket(proposal, limits_cfg, automatic=True)
        ticket_id = ticket["ticket_id"]
        if ticket["risk_status"] != "PASS":
            return "rejected", {"reason": "风控拒绝", "ticket_id": ticket_id, "failed_gates": ticket["failed_gates"]}
        receipt = self.desk.execute_automatic_ticket(
            ticket_id,
            quote.price,
            quote.source,
            fill_price_override=fill,
            quote_mode=qmode,
            roundtrip_loss_pct=rt_loss,
        )
        return "executed", {
            "ticket_id": ticket_id, "position_id": receipt["position_id"], "fill_id": receipt["fill_id"],
            "fill_price": fill, "size_units": ticket["size_units"], "risk_budget_usd": ticket["risk_budget_usd"],
            "quote_at": utc_text(quote.observed_at), "quote_source": quote.source,
            "quote_mode": qmode, "roundtrip_loss_pct": rt_loss,
        }

    def _manage(
        self, conn: sqlite3.Connection, leg: str, pos: dict[str, Any],
        payload: dict[str, Any], quote: PaperQuote,
    ) -> tuple[str, dict[str, Any]]:
        req = payload["request"]
        review_id = req.get("review_id")
        if review_id:
            self._tg_review(conn, review_id)
        action = req["action"]
        target_stop = float(pos["entry_price"]) if action == "move_be" else req["stop_price"]
        if action in ("move_be", "tighten_stop") and target_stop is not None:
            if (pos["side"] == "long" and target_stop >= quote.price) or (pos["side"] == "short" and target_stop <= quote.price):
                raise ValueError("新保护价已越过最新报价")
        size_before = float(pos["remaining_size_units"])
        move_be = req["move_be"] and (quote.price > pos["entry_price"] if pos["side"] == "long" else quote.price < pos["entry_price"])
        result = self.desk.manage_position(pos["position_id"], PositionManageRequest(
            action=action, stop_price=req["stop_price"], pct=req["pct"], move_be=move_be,
            exit_price=quote.price, reason=req["reason"][:200],
        ))
        result.pop("account", None)
        result.update({"quote_price": quote.price, "quote_at": utc_text(quote.observed_at), "quote_source": quote.source})
        if action == "reduce" and req["move_be"] and not move_be and result.get("status") == "open":
            result["be_moved"] = False
        result["size_before"] = size_before
        if review_id:
            self.db.resolve_tg_review(review_id, "resolved_manage", req["reason"][:400])
            self.db.resolve_tg_handoffs_by_ref(
                review_id=review_id,
                status="manage_handled",
                resolution_action="manage",
                resolution_reason=req["reason"][:400],
            )
        if req.get("handoff_id"):
            self.db.resolve_tg_handoff(
                str(req["handoff_id"]),
                "manage_handled",
                action,
                req["reason"][:400],
            )
        return "executed", result

    def run_pending(self, quotes: dict[str, PaperQuote], *, allow_open: Callable[[], bool],
                    attempted: set[str] | None = None) -> int:
        if not self.enabled:
            return 0
        self.update_quote_cache(quotes)
        with self.db._lock, self.db._connect() as conn:
            keys = [(r["strategy_leg"], r["action_id"]) for r in self._pending(conn)]
        finished = 0
        for leg, action_id in keys:
            handoff_event: tuple[str, dict[str, Any], dict[str, Any], PaperQuote | None] | None = None
            resolved_executed_action: str | None = None
            with self.db.transaction() as conn:
                row = conn.execute(
                    """SELECT * FROM paper_actions WHERE strategy_leg = ? AND action_id = ?
                       AND state = 'queued'""", (leg, action_id),
                ).fetchone()
                if row is None:
                    continue
                now = datetime.now(TZ_UTC)
                payload = json.loads(row["payload_json"])
                timing = {"signal_at": payload.get("observed_at"), "enqueued_at": row["created_at_utc"],
                          "deadline": row["expires_at_utc"]}
                prior = json.loads(row["result_json"])
                if prior.get("last_quote_at") or prior.get("quote_at"):
                    timing["last_quote_at"] = prior.get("last_quote_at") or prior["quote_at"]
                if parse_time(row["expires_at_utc"]) <= now:
                    last_check = prior if prior.get("checked_at") else {
                        "reason": "截止前没有执行检查记录", "blocker": "unchecked", "quote_at": None,
                    }
                    merged_expired = {**last_check, **timing}
                    self._set_result(conn, leg, action_id, "expired", merged_expired)
                    if leg == "tg" and row["kind"] == "open":
                        handoff_event = ("expired", merged_expired, payload, None)
                    finished += 1
                else:
                    timing.update(checked_at=utc_text(now), quote_at=None)
                    if row["kind"] == "open" and not allow_open():
                        paused_res = {**timing, "blocker": "paused", "reason": "已暂停新开仓"}
                        self._set_result(conn, leg, action_id, "queued", paused_res)
                        if leg == "tg":
                            handoff_event = ("queued", paused_res, payload, None)
                    else:
                        conn.execute("SAVEPOINT paper_action")
                        quote: PaperQuote | None = None
                        outcome: tuple[str, dict[str, Any]] | None = None
                        skip_action = False
                        try:
                            instrument = payload["proposal"] if row["kind"] == "open" else self._position(conn, leg, payload["position_id"])
                            key = instrument_key(instrument)
                            if attempted is not None and key not in attempted and key not in quotes:
                                skip_action = True
                            else:
                                quote = quotes.get(key)
                                if quote is not None:
                                    timing.update(last_quote_at=utc_text(quote.observed_at), quote_at=utc_text(quote.observed_at), quote_source=quote.source, quote_price=quote.price)
                                if quote is None:
                                    outcome = "queued", {"blocker": "no_quote", "reason": "本轮无匹配报价"}
                                elif not quote.is_current(now):
                                    code = "stale_quote" if now - quote.observed_at > QUOTE_TTL else "invalid_quote"
                                    outcome = "queued", {"blocker": code, "reason": "报价过旧" if code == "stale_quote" else "报价无效"}
                                elif row["kind"] == "open":
                                    outcome = self._open(payload, quote)
                                else:
                                    outcome = self._manage(conn, leg, instrument, payload, quote)
                        except ValueError as exc:
                            conn.execute("ROLLBACK TO paper_action")
                            outcome = "rejected", {"reason": str(exc)}
                        finally:
                            conn.execute("RELEASE paper_action")
                        if not skip_action and outcome is not None:
                            state, result = outcome
                            merged_res = {**timing, **result}
                            self._set_result(conn, leg, action_id, state, merged_res)
                            if state == "queued":
                                if leg == "tg" and row["kind"] == "open":
                                    handoff_event = (state, merged_res, payload, quote)
                            else:
                                if payload.get("proposal", {}).get("strategy_leg") == "tg" and result.get("ticket_id"):
                                    conn.execute(
                                        """UPDATE telegram_calls SET ticket_id = ?
                                           WHERE 'tg:' || chat_id || ':' || root_message_id = ? AND ticket_id IS NULL""",
                                        (result["ticket_id"], action_id),
                                    )
                                if leg == "tg" and row["kind"] == "open":
                                    if state == "executed":
                                        resolved_executed_action = action_id
                                    else:
                                        handoff_event = (state, merged_res, payload, quote)
                                finished += 1
            if resolved_executed_action is not None:
                self.db.resolve_tg_handoffs_by_ref(
                    action_id=resolved_executed_action,
                    status="auto_executed",
                    resolution_action="auto_executed",
                    resolution_reason="纸盘守卫已在后续有效报价自动开仓成交",
                )
            elif handoff_event is not None:
                h_state, h_res, h_payload, h_quote = handoff_event
                self._dispatch_open_handoff(action_id, h_state, h_res, h_payload, h_quote)
        return finished

    def work(self, leg: str, symbol: str | None = None) -> dict[str, Any]:
        with self.db._lock, self.db._connect() as conn:
            coin=symbol.strip().upper() if symbol else None
            actions = [self._view(r) for r in conn.execute(
                """SELECT * FROM paper_actions WHERE strategy_leg=? AND
                   (? IS NULL OR upper(coalesce(json_extract(payload_json,'$.proposal.symbol'),
                   json_extract(payload_json,'$.request.symbol'),json_extract(result_json,'$.symbol'))) = ?)
                   ORDER BY updated_at_utc DESC, rowid DESC LIMIT 30""",(leg,coin,coin),
            )]
            positions = [dict(r) for r in conn.execute(
                "SELECT * FROM positions WHERE strategy_leg = ? AND status = 'open'", (leg,),
            )]
            for p in positions:
                p["trade_journal"] = self.db._parse_trade_journal(p.get("trade_journal_json"))
            closed_tg_positions: list[dict[str, Any]] = []
            if leg == "tg":
                closed_tg_positions = [
                    dict(r)
                    for r in conn.execute(
                        """SELECT * FROM positions
                           WHERE strategy_leg = 'tg' AND status = 'closed'
                             AND (? IS NULL OR upper(symbol) = ?)
                           ORDER BY closed_at_utc DESC, rowid DESC LIMIT 20""",
                        (coin, coin),
                    ).fetchall()
                ]
                for cp in closed_tg_positions:
                    cp["trade_journal"] = self.db._parse_trade_journal(cp.get("trade_journal_json"))
            reviews = []
            if leg == "tg":
                cutoff = utc_text(datetime.now(TZ_UTC) - SIGNAL_TTL)
                reviews = [dict(r) for r in conn.execute(
                    """SELECT r.review_id, r.chat_id, r.message_id, r.symbol, r.reason, r.raw_text,
                              r.created_at_utc, c.root_message_id
                       FROM tg_signal_reviews r JOIN telegram_calls c ON c.call_id = r.call_id
                       WHERE r.status = 'pending' AND c.mode = ? AND r.created_at_utc > ?
                       ORDER BY r.created_at_utc LIMIT 30""", (LIVE_TELEGRAM_MODE, cutoff),
                )]
        acc_summary = self.db.get_account_summary()
        sub_accounts = acc_summary.get("sub_accounts") or {}
        extra: Dict[str, Any] = {
            "budget_buckets": acc_summary["budget_buckets"],
            "open_risk_by_bucket": acc_summary["open_risk_by_bucket"],
            "sub_accounts": sub_accounts,
            "sub_account": sub_accounts.get("onchain_meme" if leg == "spider_onchain" else leg),
        }
        if leg == "tg":
            pending_handoffs = self.db.list_tg_handoffs(status="pending", limit=40, symbol=coin)
            recent_handoffs = self.db.list_tg_handoffs(status=None, limit=20, symbol=coin)
            extra["handoffs"] = pending_handoffs
            extra["recent_handoffs"] = recent_handoffs
            extra["pending_handoffs_count"] = len(pending_handoffs)
            extra["recent_closed_positions"] = closed_tg_positions
        if leg == "radar":
            from .prompt_registry import prompt_version_map
            from .track_board import reader, track_file

            extra["prompt_versions"] = prompt_version_map()
            macro_events: list[dict[str, Any]] = []
            sp = track_file(self.db.db_path)
            if sp.is_file():
                try:
                    with reader(sp) as tc:
                        if tc.execute("SELECT 1 FROM sqlite_schema WHERE name='macro_events'").fetchone():
                            cutoff_ts = int(datetime.now(TZ_UTC).timestamp()) - 300
                            macro_events = [
                                dict(r)
                                for r in tc.execute(
                                    "SELECT event_id, observed FROM macro_events WHERE observed >= ? ORDER BY observed DESC",
                                    (cutoff_ts,),
                                ).fetchall()
                            ]
                except Exception:
                    macro_events = []
            extra["macro_state"] = {"risk_on": bool(macro_events), "active_events": macro_events}

            water_summary = None
            ip = sp.parent / "intel.sqlite3"
            if ip.is_file():
                try:
                    with reader(ip) as ic:
                        if ic.execute("SELECT 1 FROM sqlite_schema WHERE name='intel_confluence'").fetchone():
                            crow = ic.execute("SELECT * FROM intel_confluence WHERE id=1").fetchone()
                            if crow:
                                water_summary = json.loads(crow["payload_json"])
                except Exception:
                    water_summary = None
            extra["water_summary"] = water_summary

            three_file = self.db.db_path.parent / "three_style_candidates.json"
            candidates: list[dict[str, Any]] = []
            if three_file.is_file():
                try:
                    candidates = json.loads(three_file.read_text(encoding="utf-8"))
                except Exception:
                    candidates = []
            if not candidates:
                candidates = [
                    {
                        "symbol": r["symbol"],
                        "entry_style": "eve",
                        "risk_usd": 100.0,
                        "side": r.get("suggested_side", "long"),
                        "entry_min": round(float(r["suggested_entry"]) * 0.994, 6),
                        "entry_max": round(float(r["suggested_entry"]) * 1.006, 6),
                        "stop_price": r["suggested_stop"],
                        "tp1_price": r["suggested_tp1"],
                        "tp2_price": r.get("suggested_tp2"),
                        "net_rr": r.get("estimated_net_rr"),
                        "trigger_summary": r.get("summary", ""),
                        "scanned_at_utc": r.get("scanned_at_utc"),
                    }
                    for r in self.db.list_majors_eve_scans()
                    if r.get("suggested_stage") == "P2_启动前夜" and r.get("suggested_entry")
                ]
            extra["three_style_candidates"] = [
                c for c in candidates if not coin or str(c.get("symbol") or "").upper() == coin
            ]

        return {
            "mode": "PAPER_ONLY", "strategy_leg": leg, "actions": actions, "positions": [p for p in positions if not coin or p["symbol"].upper()==coin],
            "reviews": [r for r in reviews if not coin or r["symbol"].upper()==coin],
            "majors": [r for r in self.db.list_majors_eve_scans() if not coin or r["symbol"].upper()==coin] if leg=="radar" else [],
            "risk_usd": {"left_trial":40,"eve":100,"macro":[60,100]} if leg=="radar" else {},
            **extra,
        }

    def status(self) -> dict[str, Any]:
        if not self.enabled:
            return {"enabled": False}
        with self.db._lock, self.db._connect() as conn:
            counts = {r["state"]: r["total"] for r in conn.execute(
                "SELECT state, COUNT(*) AS total FROM paper_actions GROUP BY state"
            )}
            recent = [self._view(r) for r in conn.execute(
                "SELECT * FROM paper_actions ORDER BY updated_at_utc DESC, rowid DESC LIMIT 12"
            )]
            pending_tg_handoffs = int(conn.execute(
                "SELECT COUNT(*) FROM tg_desk_handoffs WHERE status = 'pending'"
            ).fetchone()[0])
        return {"enabled": True, "bot_scopes_configured": sorted(self._tokens.keys() & {"radar", "tg", "spider_onchain"}),
                "telegram_ingest_configured": "telegram_ingest" in self._tokens,
                "operator_configured": "operator" in self._tokens,
                "pending_tg_handoffs": pending_tg_handoffs,
                "tg_stream_subscribers": self.tg_hub.subscriber_count(),
                "counts": counts, "recent": recent, "max_trade_risk_usd": 100, "max_open_risk_usd": 300}
