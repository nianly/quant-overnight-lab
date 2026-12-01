"""系统配置、路径管理与双时区时间工具."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

TZ_UTC = timezone.utc
TZ_SHANGHAI = timezone(timedelta(hours=8))

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
DATA_DIR = ROOT_DIR / "data"
JOURNAL_DIR = DATA_DIR / "journal"
STATIC_DIR = ROOT_DIR / "static"
STOP_FILE = DATA_DIR / "STOP"
ALERTS_OUTBOX_FILE = DATA_DIR / "alerts_outbox.jsonl"

ALLOWED_ENV_KEYS = {
    "OPENROUTER_API_KEY",
    "TYPESAFE_API_KEY",
    "JEV_MODEL",
    "JEV_ENDPOINT",
    "QUORUM_RADAR_URLS",
    "QUORUM_API_BASE",
    "QUORUM_BSC_URL",
    "TG_SIGNALS_JSONL",
    "TG_EVENTS_JSONL",
    "TG_EXPORT_URL",
    "TG_WATCH_CHAT_IDS",
    "MAJORS_DESK_RUNTIME_ROOT",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "SPIDER_TG_AGENT_WEBHOOK_URL",
    "SPIDER_TG_AGENT_WEBHOOK_TOKEN",
    "SPIDER_TG_AGENT_WEBHOOK_SECRET",
    "SPIDER_TG_DESK_BOT_TOKEN",
    "SPIDER_TG_DESK_CHAT_ID",
    "ALERT_WEBHOOK_URL",
    "ENABLE_MACOS_NOTIFY",
    "OBSIDIAN_VAULT_ROOT",
}


def assert_paper_trading_only() -> None:
    """纸面模式硬红线自检：严禁在 LIVE_TRADING 为真时启动任何进程."""
    raw = os.environ.get("LIVE_TRADING", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        raise RuntimeError("安全红线拦截：Spider Trading 严格锁定 PAPER ONLY，禁止设置 LIVE_TRADING=true")


def load_dotenv_file(env_path: Path | None = None) -> None:
    """轻量读取项目根 .env，不覆盖进程已有环境变量."""
    target = env_path or (ROOT_DIR / ".env")
    if not target.exists():
        return
    for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


load_dotenv_file()


def now_utc_iso() -> str:
    return datetime.now(TZ_UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def now_shanghai_iso() -> str:
    return datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds")


def shanghai_date_str(dt: datetime | None = None) -> str:
    target = (dt or datetime.now(TZ_UTC)).astimezone(TZ_SHANGHAI)
    return target.strftime("%Y-%m-%d")


def shanghai_compact_date(dt: datetime | None = None) -> str:
    target = (dt or datetime.now(TZ_UTC)).astimezone(TZ_SHANGHAI)
    return target.strftime("%Y%m%d")


def load_risk_limits(custom_path: Path | None = None) -> Dict[str, Any]:
    path = custom_path or (CONFIG_DIR / "risk_limits.json")
    return json.loads(path.read_text(encoding="utf-8"))


DEFAULT_STRATEGY_ACCOUNTS: Dict[str, Dict[str, Any]] = {
    "radar": {"initial_equity_usd": 50000.0, "label": "老盘主流币合约 (Radar)"},
    "tg": {"initial_equity_usd": 30000.0, "label": "电报跟单合约 (TG)"},
    "onchain_meme": {"initial_equity_usd": 10000.0, "label": "全链上 Meme 共用仓"},
}

DEFAULT_ONCHAIN_MCAP_TIERS: List[Dict[str, Any]] = [
    {"max_mcap_usd": 50000.0, "notional_usd": 100.0, "label": "<5万市值"},
    {"max_mcap_usd": 150000.0, "notional_usd": 200.0, "label": "5-15万市值"},
    {"max_mcap_usd": 500000.0, "notional_usd": 300.0, "label": "15-50万市值"},
]


def get_strategy_accounts_config(limits_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """返回三大分腿独立现金子账户配置（radar / tg / onchain_meme）."""
    cfg = limits_cfg if limits_cfg is not None else load_risk_limits()
    raw = cfg.get("strategy_accounts") if isinstance(cfg, dict) else None
    if isinstance(raw, dict) and raw:
        out: Dict[str, Dict[str, Any]] = {}
        for k, v in raw.items():
            if not isinstance(v, dict):
                continue
            aid = str(k or "").strip().lower()
            if not aid:
                continue
            base = DEFAULT_STRATEGY_ACCOUNTS.get(aid, {"initial_equity_usd": 10000.0, "label": aid})
            out[aid] = {
                "initial_equity_usd": float(v.get("initial_equity_usd") or base["initial_equity_usd"]),
                "label": str(v.get("label") or base["label"]),
            }
        if out:
            return out
    return {
        k: {"initial_equity_usd": float(v["initial_equity_usd"]), "label": str(v["label"])}
        for k, v in DEFAULT_STRATEGY_ACCOUNTS.items()
    }


def select_onchain_mcap_tier(
    mcap_usd: float, limits_cfg: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, Any]]:
    """按市值分档返回链上目标名义仓位；关闭开关或市值 <= 0 时返回 None."""
    if mcap_usd is None or float(mcap_usd) <= 0:
        return None
    cfg = limits_cfg if limits_cfg is not None else load_risk_limits()
    perp_cfg = (cfg.get("perp_desk_limits") or {}) if isinstance(cfg, dict) else {}
    enabled = (
        perp_cfg.get("onchain_mcap_sizing_enabled")
        if "onchain_mcap_sizing_enabled" in perp_cfg
        else cfg.get("onchain_mcap_sizing_enabled", True)
    )
    if not bool(enabled):
        return None
    raw_tiers = (
        perp_cfg.get("onchain_mcap_tiers")
        or cfg.get("onchain_mcap_tiers")
        or DEFAULT_ONCHAIN_MCAP_TIERS
    )
    tiers = sorted(
        [
            {
                "max_mcap_usd": float(t["max_mcap_usd"]),
                "notional_usd": float(t["notional_usd"]),
                "label": str(t.get("label") or f"<= {t['max_mcap_usd']}"),
            }
            for t in raw_tiers
            if isinstance(t, dict) and t.get("max_mcap_usd") is not None and t.get("notional_usd") is not None
        ],
        key=lambda x: x["max_mcap_usd"],
    )
    if not tiers:
        return None
    val = float(mcap_usd)
    for tier in tiers:
        if val <= tier["max_mcap_usd"]:
            return dict(tier)
    last = dict(tiers[-1])
    last["notional_usd"] = max(300.0, float(last["notional_usd"])) if last["notional_usd"] <= 300.0 else float(last["notional_usd"])
    return last


def is_paper_tag_not_block(limits_cfg: Optional[Dict[str, Any]] = None) -> bool:
    """模拟盘放行打标模式开关；开启 LIVE_TRADING=true 时强制关闭，永不绕过真金风控."""
    raw_live = os.environ.get("LIVE_TRADING", "false").strip().lower()
    if raw_live in ("1", "true", "yes", "on"):
        return False
    env_override = os.environ.get("SPIDER_PAPER_TAG_NOT_BLOCK", "").strip().lower()
    if env_override in ("0", "false", "no", "off"):
        return False
    if env_override in ("1", "true", "yes", "on"):
        return True
    cfg = limits_cfg if limits_cfg is not None else load_risk_limits()
    perp_cfg = cfg.get("perp_desk_limits") or {}
    return bool(perp_cfg.get("paper_tag_not_block", False))


def effective_perp_limits(limits_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """在模拟放行打标模式下合入扩容预算，LIVE_TRADING 或严格模式下维持原始硬顶."""
    cfg = limits_cfg if limits_cfg is not None else load_risk_limits()
    perp_cfg = dict(cfg.get("perp_desk_limits") or {})
    if is_paper_tag_not_block(cfg):
        overrides = perp_cfg.get("paper_tag_mode_overrides") or {}
        if isinstance(overrides, dict):
            perp_cfg.update(overrides)
    return perp_cfg


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def save_risk_limits(data: Dict[str, Any], custom_path: Path | None = None) -> Dict[str, Any]:
    path = custom_path or (CONFIG_DIR / "risk_limits.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_risk_limits(path) if path.exists() else {}
    merged = _deep_merge(existing, data)
    merged["version"] = int(existing.get("version", 1)) + 1
    merged["updated_at"] = now_shanghai_iso()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return merged


def load_thresholds(custom_path: Path | None = None) -> Dict[str, Any]:
    path = custom_path or (CONFIG_DIR / "thresholds.json")
    return json.loads(path.read_text(encoding="utf-8"))


def save_thresholds(data: Dict[str, Any], custom_path: Path | None = None) -> Dict[str, Any]:
    path = custom_path or (CONFIG_DIR / "thresholds.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_thresholds(path) if path.exists() else {}
    merged = _deep_merge(existing, data)
    merged["version"] = int(existing.get("version", 1)) + 1
    merged["updated_at"] = now_shanghai_iso()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return merged


DEFAULT_CHAIN_ROUTING: Dict[str, str] = {
    "robinhood": "paper",
    "solana": "paper",
    "bsc": "paper",
    "elysium": "paper",
    "hyperevm": "paper",
}


def get_quorum_urls() -> List[str]:
    raw = os.environ.get("QUORUM_RADAR_URLS", "").strip()
    if not raw:
        raw = os.environ.get("QUORUM_API_BASE", "").strip()
    if not raw:
        raw = "http://192.168.31.21:8770"
    return [u.strip().rstrip("/") for u in raw.split(",") if u.strip()]


def get_bsc_direct_url() -> str:
    raw = os.environ.get("QUORUM_BSC_URL", "").strip()
    return (raw or "http://127.0.0.1:18774").rstrip("/")


def get_chain_routing(thresholds: Dict[str, Any] | None = None) -> Dict[str, str]:
    routing = dict(DEFAULT_CHAIN_ROUTING)
    try:
        cfg = thresholds if thresholds is not None else load_thresholds()
    except Exception:
        cfg = {}
    custom = cfg.get("chain_routing") if isinstance(cfg, dict) else None
    if isinstance(custom, dict):
        for k, v in custom.items():
            ck = str(k or "").strip().lower()
            cv = str(v or "").strip().lower()
            if ck and cv in ("paper", "shadow_only", "disabled"):
                routing[ck] = cv
    return routing


def get_local_radar_repo() -> Path:
    default_repo = ROOT_DIR.parent / "meme-smart-money-radar"
    raw = os.environ.get("LOCAL_RADAR_REPO", "").strip()
    return Path(raw) if raw else default_repo


def get_majors_desk_repo() -> Path:
    default_repo = ROOT_DIR.parent / "majors-paper-desk" / "majors-paper-desk"
    raw = os.environ.get("MAJORS_DESK_REPO", "").strip()
    return Path(raw) if raw else default_repo


def update_local_env_vars(updates: Dict[str, str], env_path: Path | None = None) -> List[str]:
    """安全更新本机 .env 与进程环境变量（仅白名单字段，绝不回传明文秘钥）."""
    target = env_path or (ROOT_DIR / ".env")
    clean_updates: Dict[str, str] = {}
    for k, v in updates.items():
        key = str(k).strip()
        if key not in ALLOWED_ENV_KEYS:
            continue
        val = str(v).strip().replace("\r", "").replace("\n", "")
        clean_updates[key] = val

    if not clean_updates:
        return []

    existing_lines = (
        target.read_text(encoding="utf-8", errors="replace").splitlines()
        if target.exists()
        else ["# Spider Trading 运行环境配置（由控制室安全写入，切勿提交到 Git）"]
    )
    remaining = dict(clean_updates)
    new_lines: List[str] = []
    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            ek = stripped.split("=", 1)[0].strip()
            if ek in remaining:
                val = remaining.pop(ek)
                if val != "":
                    new_lines.append(f"{ek}={val}")
                    os.environ[ek] = val
                else:
                    os.environ.pop(ek, None)
                continue
        new_lines.append(raw_line)

    for ek, val in remaining.items():
        if val != "":
            new_lines.append(f"{ek}={val}")
            os.environ[ek] = val
        else:
            os.environ.pop(ek, None)

    target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return sorted(clean_updates.keys())


def get_integrations_mask() -> Dict[str, bool]:
    """只返回各外部凭证是否已配置布尔值，绝不返回明文."""
    return {
        "openrouter_configured": bool(os.environ.get("OPENROUTER_API_KEY", "").strip()),
        "typesafe_configured": bool(os.environ.get("TYPESAFE_API_KEY", "").strip()),
        "telegram_bot_configured": bool(
            os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() and os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        ),
        "webhook_configured": bool(os.environ.get("ALERT_WEBHOOK_URL", "").strip()),
        "tg_jsonl_configured": bool(os.environ.get("TG_SIGNALS_JSONL", "").strip()),
        "tg_events_configured": bool(os.environ.get("TG_EVENTS_JSONL", "").strip()),
        "tg_export_url_configured": bool(os.environ.get("TG_EXPORT_URL", "").strip()),
        "majors_runtime_configured": bool(os.environ.get("MAJORS_DESK_RUNTIME_ROOT", "").strip()),
    }
