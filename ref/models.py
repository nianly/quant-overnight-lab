"""Pydantic 请求与领域数据结构."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Union
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class ProposalRequest(BaseModel):
    venue: Literal["hyperliquid_perp", "onchain_meme"] = "hyperliquid_perp"
    symbol: str = Field(..., min_length=1, max_length=32)
    chain: str = "hyperliquid"
    address: str = ""
    side: Literal["long", "short"] = "long"
    entry_price: float = Field(..., gt=0)
    stop_price: float = Field(..., gt=0)
    take_profit_price: Optional[float] = Field(default=None, gt=0)
    requested_leverage: int = Field(default=3, ge=1, le=20)
    requested_notional_usd: Optional[float] = Field(default=None, gt=0)
    thesis_one_liner: str = Field(default="", max_length=500)
    source_tag: str = Field(default="manual", max_length=64)
    tg_verified_completion: bool = False
    signal_wave: Optional[Literal["首波", "二波"]] = None
    ely_tier: Optional[str] = None
    requested_risk_usd: Optional[float] = Field(default=None, gt=0, le=500, allow_inf_nan=False)
    smart_money_avg_price: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    emitted_ts: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    candidate_id: Optional[str] = None
    sz_decimals: int = Field(default=4, ge=0, le=8)
    market_max_leverage: int = Field(default=20, ge=1, le=100)
    strategy_leg: Literal["radar", "tg", "spider_onchain", "manual"] = "manual"
    tp_mode: Literal["single_tp", "multi_tp", "open_manual"] = "single_tp"
    tp1_price: Optional[float] = Field(default=None, gt=0)
    tp2_price: Optional[float] = Field(default=None, gt=0)
    scores: Optional[Dict[str, str]] = None
    trade_horizon: str = Field(default="", max_length=32)
    system_tags: List[str] = Field(default_factory=list)
    upstream_qsim: Optional[Dict[str, Any]] = None


class TicketApproveRequest(BaseModel):
    approval_phrase: str = Field(..., min_length=3, max_length=120)
    current_mid_price: Optional[float] = Field(default=None, gt=0)


class PositionCloseRequest(BaseModel):
    exit_price: Optional[float] = Field(default=None, gt=0)
    close_fraction: float = Field(default=1.0, gt=0.0, le=1.0)
    reason: str = Field(default="manual_close", max_length=200)


class PositionManageRequest(BaseModel):
    action: Literal["move_be", "tighten_stop", "reduce", "close_all"]
    stop_price: Optional[float] = Field(default=None, gt=0)
    pct: float = Field(default=50.0, gt=0.0, le=100.0)
    move_be: bool = False
    exit_price: Optional[float] = Field(default=None, gt=0)
    reason: str = Field(default="manual_manage", max_length=200)


class RadarPassRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=32)
    side: Literal["long", "short"] = "long"
    stage: str = Field(default="P1", max_length=24)
    ref_price: float = Field(..., gt=0)
    hypothetical_stop: Optional[float] = Field(default=None, gt=0)
    reason: str = Field(..., min_length=2, max_length=400)
    would_open_if: str = Field(default="", max_length=400)


class DaemonControlRequest(BaseModel):
    action: Literal["pause", "resume", "run_once", "enable_stop_file", "clear_stop_file"]
    job: str = Field(default="all", max_length=32)


class SecretsUpdateRequest(BaseModel):
    values: Dict[str, str] = Field(default_factory=dict)


class TelegramIngestItem(BaseModel):
    group_name: str = Field(default="Zack群", max_length=100)
    sender_peer_id: Optional[str] = Field(default=None, pattern=r"^-?[1-9]\d{0,20}$")
    sender: str = Field(default="unknown", max_length=100)
    message_id: Optional[str] = None
    chat_id: Optional[str] = None
    text: str = Field(..., min_length=1, max_length=4000)
    timestamp_utc: Optional[str] = None
    reference_price_usd: Optional[float] = Field(default=None, gt=0)
    event_type: Optional[str] = None
    mode: Optional[str] = None
    reply_to_msg_id: Optional[str] = None
    root_message_id: Optional[str] = None
    has_media: bool = False
    parsed_signal: Optional[Dict[str, Any]] = None
    raw_event: Optional[Dict[str, Any]] = None


class TelegramBatchIngestRequest(BaseModel):
    items: List[TelegramIngestItem] = Field(default_factory=list)
    jsonl_path: Optional[str] = None
    events_jsonl_path: Optional[str] = None
    export_url: Optional[str] = None
    auto_create_tickets: bool = True
    btc_regime: Optional[Dict[str, Any]] = None


class TgReviewResolveRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    action: Literal["approve_plan", "ignore", "mark_manage", "missed"] = "approve_plan"
    symbol: Optional[str] = Field(default=None, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    side: Optional[Literal["long", "short"]] = None
    entry_price: Optional[float] = Field(default=None, gt=0)
    stop_price: Optional[float] = Field(default=None, gt=0)
    tp1_price: Optional[float] = Field(default=None, gt=0)
    tp2_price: Optional[float] = Field(default=None, gt=0)
    note: str = Field(default="", max_length=400)


class QuorumBridgeSyncRequest(BaseModel):
    radar_url: Optional[str] = None
    include_local_fixtures: bool = True


class JevEvaluateRequest(BaseModel):
    candidate_id: Optional[str] = None
    snapshot: Optional[Dict[str, Any]] = None
    force_local: bool = False


class LiveTelegramMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: str = Field(pattern=r"^-?\d{1,22}$")
    message_id: str = Field(pattern=r"^\d{1,22}$")
    group_name: str = Field(min_length=1, max_length=100)
    sender_peer_id: Optional[str] = Field(default=None, pattern=r"^-?[1-9]\d{0,20}$")
    sender: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=4000)
    timestamp_utc: AwareDatetime
    reply_to_msg_id: Optional[str] = Field(default=None, pattern=r"^\d{1,22}$")
    root_message_id: Optional[str] = Field(default=None, pattern=r"^\d{1,22}$")
    has_media: bool = False


class LiveTelegramBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: List[LiveTelegramMessage] = Field(min_length=1, max_length=100)


class MacroRiskOn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,120}$")
    observed_at: AwareDatetime


class PaperBotActionBase(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,120}$")
    expires_at: AwareDatetime
    reason: str = Field(min_length=2, max_length=1200)


class PaperBotObserve(PaperBotActionBase):
    kind: Literal["observe"]
    symbol: str = Field(min_length=1, max_length=32)
    evidence: List[str] = Field(default_factory=list, max_length=12)
    market_summary: Optional[Dict[str, Any]] = None


class PaperBotOpen(PaperBotActionBase):
    entry_style: Literal["left_trial", "eve", "macro"] = "eve"
    risk_usd: Optional[float] = Field(default=None, gt=0, le=100)
    kind: Literal["open"]
    symbol: str = Field(min_length=1, max_length=32)
    side: Literal["long", "short"]
    entry_min: float = Field(gt=0)
    entry_max: float = Field(gt=0)
    stop_price: float = Field(gt=0)
    tp1_price: float = Field(gt=0)
    tp2_price: Optional[float] = Field(default=None, gt=0)
    leverage: int = Field(default=1, ge=1, le=10)
    evidence: List[str] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def check_prices(self):
        maximum = 40 if self.entry_style == "left_trial" else 100
        if self.risk_usd is not None and (self.risk_usd > maximum or self.entry_style == "macro" and self.risk_usd < 60):
            raise ValueError("左侧试仓风险最多 40 USD，宏观风险限 60–100 USD")
        if self.entry_min > self.entry_max:
            raise ValueError("允许成交区间上下限有误")
        if self.side == "long":
            valid = self.stop_price < self.entry_min <= self.entry_max < self.tp1_price
            valid = valid and (self.tp2_price is None or self.tp2_price > self.tp1_price)
        else:
            valid = self.stop_price > self.entry_max >= self.entry_min > self.tp1_price
            valid = valid and (self.tp2_price is None or self.tp2_price < self.tp1_price)
        if not valid:
            raise ValueError("止损或止盈与交易方向及成交区间不匹配")
        return self


class PaperBotManage(PaperBotActionBase):
    kind: Literal["manage"]
    position_id: str = Field(min_length=1, max_length=64)
    action: Literal["move_be", "tighten_stop", "replace_stop", "reduce", "close_all"]
    stop_price: Optional[float] = Field(default=None, gt=0)
    tp1_price: Optional[float] = Field(default=None, gt=0)
    tp2_price: Optional[float] = Field(default=None, gt=0)
    pct: float = Field(default=50, gt=0, le=100)
    move_be: bool = False
    review_id: Optional[str] = Field(default=None, max_length=80)
    handoff_id: Optional[str] = Field(default=None, max_length=120)


class PaperBotCancel(PaperBotActionBase):
    kind: Literal["cancel"]
    target_action_id: str = Field(min_length=1, max_length=160)
    handoff_id: Optional[str] = Field(default=None, max_length=120)


class PaperBotTelegramReview(PaperBotActionBase):
    kind: Literal["telegram_review"]
    review_id: str = Field(min_length=1, max_length=80)
    decision: TgReviewResolveRequest


class PaperBotTelegramHandoff(PaperBotActionBase):
    kind: Literal["tg_handoff_reply"]
    handoff_id: str = Field(min_length=1, max_length=120)
    outcome: Literal["open_plan", "missed", "ignored", "manage_handled"]
    symbol: Optional[str] = Field(default=None, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    side: Optional[Literal["long", "short"]] = None
    entry_price: Optional[float] = Field(default=None, gt=0)
    entry_min: Optional[float] = Field(default=None, gt=0)
    entry_max: Optional[float] = Field(default=None, gt=0)
    stop_price: Optional[float] = Field(default=None, gt=0)
    tp1_price: Optional[float] = Field(default=None, gt=0)
    tp2_price: Optional[float] = Field(default=None, gt=0)
    tp3_price: Optional[float] = Field(default=None, gt=0)
    risk_usd: Optional[float] = Field(default=None, gt=0, le=250)
    note: str = Field(default="", max_length=1200)
    manage_action: Optional[
        Literal["move_be", "tighten_stop", "replace_stop", "reduce", "close_all", "cancel_pending", "none"]
    ] = None
    position_id: Optional[str] = Field(default=None, max_length=64)
    target_action_id: Optional[str] = Field(default=None, max_length=160)
    pct: Optional[float] = Field(default=None, gt=0, le=100)
    move_be: Optional[bool] = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_handoff_reply(cls, raw: Any) -> Any:
        if not isinstance(raw, dict):
            return raw
        data = dict(raw)
        # Map well-known trading aliases before strict extra="forbid" validation
        alias_map = (
            ("stop_loss", "stop_price"),
            ("sl", "stop_price"),
            ("tp1", "tp1_price"),
            ("tp2", "tp2_price"),
            ("tp3", "tp3_price"),
            ("take_profit", "tp1_price"),
            ("take_profit_price", "tp1_price"),
            ("entry", "entry_price"),
        )
        for alias_k, canon_k in alias_map:
            if alias_k in data:
                val = data.pop(alias_k)
                if data.get(canon_k) in (None, "") and val not in (None, ""):
                    data[canon_k] = val

        # Convert empty strings on optional fields to None so legitimate partial replies never 422
        for opt_k in (
            "symbol",
            "side",
            "entry_price",
            "entry_min",
            "entry_max",
            "stop_price",
            "tp1_price",
            "tp2_price",
            "tp3_price",
            "risk_usd",
            "manage_action",
            "position_id",
            "target_action_id",
            "pct",
            "move_be",
        ):
            if opt_k in data and isinstance(data[opt_k], str) and not data[opt_k].strip():
                data[opt_k] = None

        if isinstance(data.get("outcome"), str):
            data["outcome"] = data["outcome"].strip().lower()
        if isinstance(data.get("manage_action"), str):
            data["manage_action"] = data["manage_action"].strip().lower()
        if isinstance(data.get("note"), str):
            data["note"] = data["note"].strip()[:1200]
        elif data.get("note") is None:
            data["note"] = ""
        if isinstance(data.get("reason"), str):
            data["reason"] = data["reason"].strip()[:1200]
        if isinstance(data.get("symbol"), str):
            sym = data["symbol"].strip().lstrip("$#").upper()
            for suf in ("/USDT", "_USDT", "-USDT", "-PERP"):
                if sym.endswith(suf) and len(sym) > len(suf):
                    sym = sym[: -len(suf)]
                    break
            data["symbol"] = sym or None
        if isinstance(data.get("side"), str):
            s_low = data["side"].strip().lower()
            side_alias = {
                "long": "long",
                "buy": "long",
                "多": "long",
                "做多": "long",
                "short": "short",
                "sell": "short",
                "空": "short",
                "做空": "short",
            }
            data["side"] = side_alias.get(s_low, s_low)
        if isinstance(data.get("expires_at"), str):
            exp_s = data["expires_at"].strip()
            if exp_s and "T" in exp_s and not (
                exp_s.endswith("Z") or exp_s.endswith("z") or "+" in exp_s[10:] or "-" in exp_s[10:]
            ):
                exp_s = exp_s + "Z"
            data["expires_at"] = exp_s
        return data


PaperBotAction = Union[
    PaperBotObserve,
    PaperBotOpen,
    PaperBotManage,
    PaperBotCancel,
    PaperBotTelegramReview,
    PaperBotTelegramHandoff,
]
