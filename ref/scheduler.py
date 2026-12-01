"""Spider Trading 7x24 服务端后台守护调度器.

三条独立心跳循环（全部先完成外网/文件 I/O，再短事务落 SQLite 账本）：
1. Mark/Stop/TP 守卫（默认 20s）：同步 Hyperliquid 实时标记价、保护止损、multi_tp TP1/TP2 自动推保本、规则#3、PASS 踏空追踪
2. 四链 Quorum + TG JSONL + DEX/VET 爬虫巡检（默认 180s）：落盘五关漏斗，真过线才写 alerts_outbox
3. 12 主流币 4H 启动前夜客观扫描（默认 900s）：BBW 压缩与低点抬高扫描，仅 P2_启动前夜 发主动提醒

支持 data/STOP 文件物理刹车、内存暂停/恢复与单次手动触发 run_once。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .automatic_paper import AutomaticPaper, PaperQuote, SIGNAL_TTL, parse_time
from .config import STOP_FILE, TZ_SHANGHAI, TZ_UTC, get_chain_routing, is_paper_tag_not_block, load_thresholds, now_shanghai_iso, now_utc_iso
from .connectors.crawler_dex import fetch_dexscreener_prices_fallback, fetch_exact_chain_prices, scan_dexscreener_candidates
from .connectors.hyperliquid import DEFAULT_MAJORS, fetch_majors_snapshot
from .connectors.majors_desk_bridge import _fetch_binance_perp_prices, fetch_alt_perp_prices, scan_majors_eve_structure
from .connectors.quorum_bridge import (
    _opt_float,
    _true_origin_exit_ratio,
    evaluate_quorum_golden_gate,
    fetch_live_quorum_signals,
    fetch_quorum_quote_sim,
    fetch_quorum_token_monitors,
    is_clean_public_qsim,
    is_confirmed_hook_whitelist_block,
    parse_local_radar_fixtures,
)
from .tier_cross import (
    FIRST_WAVE_POOL_WINDOW_S,
    build_tier_cross_candidate,
    extract_pool_created_ts,
    in_first_wave_window,
    is_below_floor_first_wave,
    mcap_band,
)
from .connectors.telegram_ingest import (
    fetch_btc_market_regime,
    ingest_telegram_items,
    load_jsonl_file_to_items,
    sync_telegram_whitelist_sources,
    update_telegram_returns_and_leaderboard,
)
from .db import SpiderLedgerDB
from .funnel import run_five_stage_funnel
from .notifier import emit_alert
from .paper_desk import PaperTradingDesk, instrument_key


def _fallback_persist_candidate(
    db: SpiderLedgerDB,
    raw_cand: Dict[str, Any],
    force_local_jev: bool = False,
) -> Dict[str, Any]:
    """内置五关漏斗 + VET + JEV 落库管线（不依赖 FastAPI 层，供守护线程独立测试与运行）."""
    import json

    evaluated = run_five_stage_funnel(raw_cand, force_local_jev=force_local_jev)
    record = {
        "candidate_id": evaluated.get("candidate_id") or raw_cand.get("candidate_id") or f"cand:{raw_cand.get('symbol', 'UNK')}",
        "source_type": evaluated.get("source_type") or raw_cand.get("source_type") or "spider_crawler",
        "chain": evaluated.get("chain") or raw_cand.get("chain") or "solana",
        "symbol": str(evaluated.get("symbol") or raw_cand.get("symbol") or "UNKNOWN").upper(),
        "address": evaluated.get("address") or raw_cand.get("address") or "",
        "price_usd": float(evaluated.get("price_usd") or raw_cand.get("price_usd") or 0.0),
        "liquidity_usd": float(evaluated.get("liquidity_usd") or raw_cand.get("liquidity_usd") or 0.0),
        "volume_24h_usd": float(evaluated.get("volume_24h_usd") or raw_cand.get("volume_24h_usd") or 0.0),
        "mcap_usd": float(evaluated.get("mcap_usd") or raw_cand.get("mcap_usd") or 0.0),
        "age_minutes": evaluated.get("age_minutes") if evaluated.get("age_minutes") is not None else raw_cand.get("age_minutes"),
        "trades_24h": evaluated.get("trades_24h") if evaluated.get("trades_24h") is not None else raw_cand.get("trades_24h"),
        "independent_entities": evaluated.get("independent_entities") if evaluated.get("independent_entities") is not None else raw_cand.get("independent_entities"),
        "roundtrip_slippage_bps": evaluated.get("roundtrip_slippage_bps") if evaluated.get("roundtrip_slippage_bps") is not None else raw_cand.get("roundtrip_slippage_bps"),
        "funnel_stage": evaluated["funnel_stage"],
        "funnel_verdict": evaluated["funnel_verdict"],
        "kill_reason": str(evaluated.get("kill_reason") or ""),
        "jev_mode": str(evaluated.get("jev_mode") or "none"),
        "jev_worth": evaluated.get("jev_worth"),
        "jev_confidence": evaluated.get("jev_confidence"),
        "jev_payload_json": json.dumps(evaluated.get("jev_payload") or {}, ensure_ascii=False),
        "raw_payload_json": json.dumps(evaluated.get("raw_payload") or raw_cand.get("raw_payload") or {}, ensure_ascii=False),
        "vet_status": str(evaluated.get("vet_status") or raw_cand.get("vet_status") or "unverified"),
        "lp_locked_pct": evaluated.get("lp_locked_pct") if evaluated.get("lp_locked_pct") is not None else raw_cand.get("lp_locked_pct"),
        "mint_freeze_safe": evaluated.get("mint_freeze_safe") if evaluated.get("mint_freeze_safe") is not None else raw_cand.get("mint_freeze_safe"),
        "honeypot_safe": evaluated.get("honeypot_safe") if evaluated.get("honeypot_safe") is not None else raw_cand.get("honeypot_safe"),
        "sell_tax_pct": evaluated.get("sell_tax_pct") if evaluated.get("sell_tax_pct") is not None else raw_cand.get("sell_tax_pct"),
        "vet_summary": str(evaluated.get("vet_summary") or raw_cand.get("vet_summary") or ""),
        "source_as_of_utc": evaluated.get("source_as_of_utc") or raw_cand.get("source_as_of_utc") or now_utc_iso(),
        "observed_at_utc": evaluated.get("observed_at_utc") or raw_cand.get("observed_at_utc") or now_utc_iso(),
    }
    db.upsert_candidate(record)
    return {**evaluated, **record}


class SpiderDaemonScheduler:
    """7x24 后台定时巡检与持仓守卫调度器."""

    def __init__(
        self,
        db: SpiderLedgerDB,
        desk: PaperTradingDesk,
        persist_candidate_fn: Optional[Callable[[Dict[str, Any], bool], Dict[str, Any]]] = None,
        automatic: AutomaticPaper | None = None,
    ) -> None:
        self.db = db
        self.desk = desk
        self.automatic = automatic if automatic is not None and automatic.enabled else None
        self.tracks = None
        self._persist_fn = persist_candidate_fn
        self._stop_event = threading.Event()
        self._mark_wake = threading.Event()
        self._state_lock = threading.Lock()
        self._job_lock = threading.Lock()
        self._mark_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._mark_thread: Optional[threading.Thread] = None
        self._fresh_thread = None
        self._eqn_poller = None
        self._fresh_seen = {}
        self._quorum_last_written: Dict[str, tuple[Any, ...]] = {}
        self._quorum_last_write_ts: float = 0.0
        self._last_tg_leaderboard_ts: float = 0.0
        self._last_review_prune_ts: float = 0.0
        self._last_housekeeping_ts: float = 0.0
        self._last_fallback_sl_ts: float = 0.0
        self._last_backfill_ts: float = 0.0
        self._last_daily_summary_day: str = ""
        self._paused = False
        self._running_jobs: set[str] = set()
        self._errors: Dict[str, str] = {}
        self._stats: Dict[str, Any] = {
            "started_at_utc": None,
            "started_at_cst": None,
            "last_heartbeat_utc": None,
            "last_heartbeat_cst": None,
            "last_mark_run_utc": None,
            "last_patrol_run_utc": None,
            "last_majors_scan_utc": None,
            "mark_runs": 0,
            "patrol_runs": 0,
            "majors_runs": 0,
            "chains_online": {"robinhood": False, "elysium": False, "hyperevm": False, "solana": False, "bsc": False},
            "chain_heat": {},
            "last_signals_ingested": 0,
            "last_p2_eve_count": 0,
        }

    def _persist_candidate(self, raw_cand: Dict[str, Any], force_local_jev: bool = False) -> Dict[str, Any]:
        if self._persist_fn is not None:
            return self._persist_fn(raw_cand, force_local_jev)
        return _fallback_persist_candidate(self.db, raw_cand, force_local_jev=force_local_jev)

    def start(self) -> None:
        with self._state_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            now_u = now_utc_iso()
            now_c = now_shanghai_iso()
            self._stats["started_at_utc"] = now_u
            self._stats["started_at_cst"] = now_c
            self._stats["last_heartbeat_utc"] = now_u
            self._stats["last_heartbeat_cst"] = now_c
            self._thread = threading.Thread(
                target=self._run_loop,
                name="spider-daemon-scheduler",
                daemon=True,
            )
            self._thread.start()
            if self.automatic is not None:
                self._mark_thread = threading.Thread(
                    target=self._run_paper_marks,
                    name="spider-daemon-paper-marks",
                    daemon=True,
                )
                self._mark_thread.start()
                self._fresh_thread = threading.Thread(target=self._run_fresh_loop, name="quorum-fresh", daemon=True)
                self._fresh_thread.start()
                if self.tracks is not None and self._eqn_poller is None:
                    from .intel.equation_news import EquationNewsPoller

                    self._eqn_poller = EquationNewsPoller(
                        self.tracks.intel,
                        on_macro_risk_on=self.tracks.macro,
                    )
                    self._eqn_poller.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._mark_wake.set()
        if self._eqn_poller is not None:
            self._eqn_poller.stop(timeout=timeout)
        thr = self._thread
        if thr and thr.is_alive():
            thr.join(timeout=timeout)
        guardian = self._mark_thread
        if guardian and guardian.is_alive():
            guardian.join(timeout=timeout)
        if self._fresh_thread:
            self._fresh_thread.join(timeout=timeout)

    def pause(self) -> Dict[str, Any]:
        with self._state_lock:
            self._paused = True
        self.db.log_event("DAEMON", "DAEMON_PAUSED", "后台自动巡检已手动暂停（不影响止损文件状态）", {})
        return self.get_status()

    def resume(self) -> Dict[str, Any]:
        with self._state_lock:
            self._paused = False
        self.db.log_event("DAEMON", "DAEMON_RESUMED", "后台自动巡检已恢复运行", {})
        return self.get_status()

    def enable_stop_file(self) -> Dict[str, Any]:
        STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
        STOP_FILE.write_text(f"STOPPED AT {now_utc_iso()}\n", encoding="utf-8")
        self.db.log_event("DAEMON", "STOP_FILE_ENABLED", f"已触发物理急刹锁 {STOP_FILE.name}", {})
        outcome = "已暂停新开仓，已有仓位仍受保护" if self.automatic else "后台自动巡检已停止"
        emit_alert("STOP_BRAKE_ENABLED", "物理急刹已锁定", f"已创建刹车文件 {STOP_FILE}，{outcome}。", dedup_key="stop_file:on")
        return self.get_status()

    def clear_stop_file(self) -> Dict[str, Any]:
        if STOP_FILE.exists():
            STOP_FILE.unlink()
        self.db.log_event("DAEMON", "STOP_FILE_CLEARED", f"已解除物理急刹锁 {STOP_FILE.name}", {})
        return self.get_status()

    def get_status(self) -> Dict[str, Any]:
        cfg = load_thresholds().get("daemon", {})
        running = bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set())
        stop_active = STOP_FILE.exists()
        with self._state_lock:
            paused = self._paused
            jobs = sorted(self._running_jobs)
            last_error = next(reversed(self._errors.values()), None)
            stats = dict(self._stats)
            stats["chains_online"] = dict(self._stats["chains_online"])

        if stop_active:
            mode = "STOP_FILE"
        elif paused:
            mode = "PAUSED"
        elif running:
            mode = "ACTIVE"
        else:
            mode = "IDLE"

        return {
            "running": running,
            "paused": paused,
            "stop_file_active": stop_active,
            "active_mode": mode,
            "running_job": ", ".join(jobs) or None,
            "mark_worker_running": bool(self._mark_thread and self._mark_thread.is_alive()),
            "last_error": last_error,
            "intervals": {
                "mark_guardian_sec": int(cfg.get("mark_guardian_sec", 20)),
                "crawler_patrol_sec": int(cfg.get("crawler_patrol_sec", 180)),
                "majors_eve_scan_sec": int(cfg.get("majors_eve_scan_sec", 900)),
            },
            **stats,
        }

    def run_once(self, job: str = "all") -> Dict[str, Any]:
        key = (job or "all").strip().lower()
        if STOP_FILE.exists() and (self.automatic is None or key not in ("mark", "guardian")):
            return {"skipped": True, "reason": "stop_file_active", "status": self.get_status()}

        results: Dict[str, Any] = {"skipped": False, "job": key}
        with self._job_lock:
            if key in ("all", "mark", "guardian"):
                with self._mark_lock:
                    results["mark"] = self._safe_exec("mark", self._run_mark_guardian)
            if key in ("all", "majors", "eve"):
                results["majors"] = self._safe_exec("majors", self._run_majors_eve_scan)
            if key in ("all", "patrol", "crawler", "quorum"):
                results["patrol"] = self._safe_exec("patrol", self._run_crawler_patrol)
        results["status"] = self.get_status()
        return results

    def _safe_exec(self, name: str, fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        with self._state_lock:
            self._running_jobs.add(name)
        try:
            started = time.monotonic()
            out = fn()
            with self._state_lock:
                self._errors.pop(name, None)
                self._stats[f"{name}_duration_s"] = round(time.monotonic() - started, 3)
            return out
        except Exception as exc:
            err = f"{name}: {type(exc).__name__}: {exc}"
            with self._state_lock:
                self._errors[name] = err
            emit_alert("DAEMON_ERROR", f"后台任务异常 · {name}", err, dedup_key=f"err:{name}")
            return {"ok": False, "error": err}
        finally:
            with self._state_lock:
                self._running_jobs.discard(name)

    def wake_mark_guardian(self) -> None:
        """立刻唤醒纸盘盯价/开仓守卫线程，避免新电报信号空等例行轮询."""
        if self._mark_thread and self._mark_thread.is_alive() and not self._stop_event.is_set():
            self._mark_wake.set()

    def _can_open(self) -> bool:
        with self._state_lock:
            return not self._paused and not STOP_FILE.exists() and not self._stop_event.is_set()

    def _run_mark_guardian(self) -> Dict[str, Any]:
        # 先进行纯网络 I/O（不占 SQLite 锁）：Hyperliquid 12 主流币 + Mac mini :8770 链上持仓盯价/R3 + DEX 回退
        price_map: Dict[str, float] = {}
        funding_rates: Dict[str, float] = {}
        quotes: Dict[str, PaperQuote] = {}
        open_positions = self.db.list_positions(status="open")
        targets = self.automatic.instruments() if self.automatic is not None else []
        if self.tracks is not None:
            targets += self.tracks.engine.instruments()
            targets += self.tracks.db.list_positions(status="open")
            targets += self.tracks.horizon_targets()
        try:
            if self.automatic is not None:
                symbols = {p["symbol"] for p in open_positions + targets if p["venue"] != "onchain_meme"}
                snap = fetch_majors_snapshot(symbols=sorted(symbols | set(DEFAULT_MAJORS)))
            else:
                snap = fetch_majors_snapshot()
            for m in snap.get("markets", []):
                px = float(m.get("mark_px") or 0)
                sym_u = str(m["symbol"]).upper()
                if px > 0:
                    price_map[sym_u] = px
                if m.get("funding_hourly_pct") is not None:
                    funding_rates[sym_u] = float(m["funding_hourly_pct"])
                if self.automatic is not None and m.get("mid_px") and snap.get("observed_at_utc"):
                    quotes[instrument_key({"venue": "hyperliquid_perp", "symbol": m["symbol"]})] = PaperQuote(
                        float(m["mid_px"]), parse_time(snap["observed_at_utc"]), "hyperliquid_snapshot",
                        int(m["sz_decimals"]), int(m["max_leverage"]),
                    )
        except Exception:
            pass

        try:
            fetch_btc_market_regime()
        except Exception:
            pass

        non_meme_missing_syms = sorted({
            str(p.get("symbol") or "").upper()
            for p in (open_positions + targets)
            if p.get("venue") != "onchain_meme"
            and str(p.get("symbol") or "").upper() not in price_map
            and str(p.get("symbol") or "").upper() not in ("", "GENERAL")
        })
        if non_meme_missing_syms:
            try:
                alt_prices = fetch_alt_perp_prices(non_meme_missing_syms, timeout=3.5)
                if not alt_prices:
                    bn_prices = _fetch_binance_perp_prices(timeout=3.0)
                    alt_prices = {s: (float(px), "binance_futures") for s, px in bn_prices.items() if float(px) > 0}
                now_q = datetime.now(TZ_UTC)
                for p in (open_positions + targets):
                    if p.get("venue") == "onchain_meme":
                        continue
                    sym = str(p.get("symbol") or "").upper()
                    if sym in alt_prices:
                        px, src = alt_prices[sym]
                        if sym not in price_map:
                            price_map[sym] = float(px)
                        if self.automatic is not None:
                            q_key = instrument_key({"venue": str(p.get("venue") or "hyperliquid_perp"), "symbol": sym})
                            quotes[q_key] = PaperQuote(float(px), now_q, src, 4, 10)
            except Exception:
                pass

        meme_open = [p for p in open_positions if p.get("venue") == "onchain_meme"]
        chain_targets = [p for p in meme_open + targets if p.get("venue") == "onchain_meme"]
        monitors: Dict[str, Dict[str, Any]] = {}
        if chain_targets:
            try:
                monitors = fetch_quorum_token_monitors(chain_targets)
            except Exception:
                monitors = {}

        if self.automatic is not None:
            exact_monitors = {}
            missing = []
            for target in chain_targets:
                addr = str(target.get("address") or "")
                match = monitors.get(addr.lower()) or {}
                key = instrument_key(target)
                stale_or_dead = bool(match.get("pricing_stale")) or str(match.get("price_status") or "") in (
                    "not_refreshed", "stale_no_trade", "dead_zero", "no_depth_dead", "no_price",
                )
                if match.get("contract") and not stale_or_dead and match.get("quote_price_usd") is not None and key == instrument_key({
                    "venue": "onchain_meme", "chain": match["chain"], "address": match["contract"],
                }):
                    try:
                        quote = PaperQuote(
                            float(match["quote_price_usd"]),
                            datetime.fromtimestamp(float(match["quote_timestamp"]), tz=TZ_UTC),
                            "quorum_market_now", 8, 1,
                        )
                        quotes[key] = quote
                        if quote.is_current(datetime.now(TZ_UTC)):
                            exact_monitors[key] = match
                    except (KeyError, TypeError, ValueError, OverflowError, OSError):
                        pass
                elif match.get("contract") and key == instrument_key({
                    "venue": "onchain_meme", "chain": match["chain"], "address": match["contract"],
                }):
                    exact_monitors[key] = match
                if addr and (key not in quotes or not quotes[key].is_current(datetime.now(TZ_UTC))):
                    missing.append(target)
            if missing:
                observed_at = datetime.now(TZ_UTC)
                dex_missing: List[Dict[str, Any]] = []
                rh_sim_cache: Dict[str, Optional[PaperQuote]] = {}
                for target in missing:
                    ch = str(target.get("chain") or "").strip().lower()
                    addr = str(target.get("address") or "").strip()
                    is_valid_evm_addr = (
                        len(addr) == 42
                        and addr.lower().startswith("0x")
                        and all(c in "0123456789abcdefABCDEF" for c in addr[2:])
                    )
                    if ch in ("robinhood", "elysium") and is_valid_evm_addr:
                        cache_key = (ch, addr.lower())
                        if cache_key not in rh_sim_cache:
                            sim = fetch_quorum_quote_sim(
                                ch,
                                addr,
                                amount_usd=100.0 if ch == "elysium" else 200.0,
                                side="buy",
                                fresh=True,
                            )
                            live_px = (
                                float(sim.get("mid_price_usd") or sim.get("buy_price") or 0.0)
                                if (sim.get("ok") and sim.get("tradable"))
                                else 0.0
                            )
                            rh_sim_cache[cache_key] = (
                                PaperQuote(live_px, datetime.now(TZ_UTC), "quorum_quote_sim_live", 8, 1)
                                if live_px > 0
                                else None
                            )
                        sim_q = rh_sim_cache[cache_key]
                        if sim_q is not None:
                            quotes[instrument_key(target)] = sim_q
                            continue
                    dex_missing.append(target)
                if dex_missing:
                    for (chain, address), price in fetch_exact_chain_prices(dex_missing).items():
                        quotes[f"chain:{chain}:{address}"] = PaperQuote(price, observed_at, "dexscreener_base_token", 8, 1)
            monitors = exact_monitors
            observed_now = datetime.now(TZ_UTC)
            price_map.update({key: quote.price for key, quote in quotes.items() if quote.is_current(observed_now)})
        elif meme_open:
            missing_memes: List[Dict[str, Any]] = []
            for p in meme_open:
                addr = str(p.get("address") or "").lower()
                sym = str(p.get("symbol") or "").upper()
                mon = (monitors.get(addr) if addr else None) or monitors.get(sym)
                px = float((mon or {}).get("price_usd") or 0.0)
                if px > 0:
                    if sym:
                        price_map[sym] = px
                    if addr:
                        price_map[addr] = px
                else:
                    missing_memes.append(p)

            if missing_memes:
                try:
                    fb_prices = fetch_dexscreener_prices_fallback(missing_memes)
                    price_map.update(fb_prices)
                except Exception:
                    pass

        alerts = (
            self.desk.update_mark_prices(
                price_map,
                onchain_signals=monitors,
                require_fresh_quotes=self.automatic is not None,
                funding_rates=funding_rates,
            )
            if (price_map or open_positions or monitors)
            else []
        )
        expired_cnt = 0
        if hasattr(self.desk, "expire_stale_tickets"):
            expired_cnt = int(self.desk.expire_stale_tickets() or 0)
        now_m = time.monotonic()
        if price_map and (now_m - self._last_tg_leaderboard_ts) >= 120.0:
            update_telegram_returns_and_leaderboard(self.db, price_map)
            self._last_tg_leaderboard_ts = now_m

        completed = 0
        if self.automatic is not None:
            self.automatic.update_quote_cache(quotes)
            completed = self.automatic.run_pending(quotes, allow_open=self._can_open,
                                                  attempted={instrument_key(p) for p in targets + open_positions})

        if self.tracks is not None:
            self._safe_exec("shadow_marks", lambda: self.tracks.on_marks(quotes, monitors, self._can_open) or {})
        with self._state_lock:
            self._stats["last_mark_run_utc"] = now_utc_iso()
            self._stats["mark_runs"] += 1

        return {
            "ok": True,
            "prices_synced": len(price_map),
            "meme_monitors_synced": len(monitors),
            "alerts_triggered": len(alerts),
            "expired_tickets": expired_cnt,
            "paper_actions_finished": completed,
        }

    def _record_quorum(self, live, *, polled_chains: Optional[set[str]] = None):
        heat_map = live.get("chain_heat") or {}
        chains_map = live.get("chains_online") or {}
        if heat_map or chains_map:
            with self._state_lock:
                if heat_map:
                    if polled_chains is not None:
                        merged_heat = dict(self._stats.get("chain_heat") or {})
                        merged_heat.update(heat_map)
                        self._stats["chain_heat"] = merged_heat
                    else:
                        self._stats["chain_heat"] = dict(heat_map)
                if chains_map:
                    if polled_chains is not None:
                        merged_chains = dict(self._stats.get("chains_online") or {})
                        for ch_k, ch_v in chains_map.items():
                            if ch_k in polled_chains:
                                merged_chains[ch_k] = ch_v
                        self._stats["chains_online"] = merged_chains
                    else:
                        self._stats["chains_online"] = dict(chains_map)
        raw_obs_map = live.get("observations") or {}
        obs_map = (
            {k: v for k, v in raw_obs_map.items() if k in polled_chains}
            if polled_chains is not None
            else raw_obs_map
        )
        now_m = time.monotonic()
        if obs_map and (now_m - self._quorum_last_write_ts) < 120.0:
            needs_write = False
            for chain, item in obs_map.items():
                prev = self._quorum_last_written.get(chain)
                if prev is None:
                    needs_write = True
                    break
                p_reach, p_cur, p_status, p_sig = prev
                if p_status == "advancing" or (int(item["reachable"]), item["cursor"], item["signal_at"]) != (p_reach, p_cur, p_sig):
                    needs_write = True
                    break
            if not needs_write:
                return

        now = now_utc_iso()
        new_sig: Dict[str, tuple[Any, ...]] = {}
        with self.db.transaction() as conn:
            for chain, item in obs_map.items():
                prior = conn.execute("SELECT * FROM quorum_observations WHERE chain=?", (chain,)).fetchone()
                block = item["cursor"]
                previous = prior["cursor"] if prior else None
                status = "unknown"
                advanced = prior["advanced_at"] if prior else None
                if previous is not None and block is not None:
                    status = "advancing" if block > previous else "unchanged" if block == previous else "regressed"
                    if status == "advancing":
                        advanced = now
                latest = max(filter(None, (item["signal_at"], prior["signal_at"] if prior else None)), default=None)
                eff_block = block if block is not None else previous
                conn.execute("INSERT OR REPLACE INTO quorum_observations VALUES (?,?,?,?,?,?,?)",
                             (chain, int(item["reachable"]), eff_block,
                              status, advanced, latest, now))
                new_sig[chain] = (int(item["reachable"]), item["cursor"], status, item["signal_at"])
            rows = [dict(row) for row in conn.execute("SELECT * FROM quorum_observations")]
        self._quorum_last_written.update(new_sig)
        self._quorum_last_write_ts = now_m
        with self._state_lock:
            self._stats["quorum_observations"] = rows

    def _callout(self, raw, res, sym):
        stamp = raw.get("source_as_of_utc")
        try:
            age = time.time() - parse_time(stamp).timestamp()
        except (ValueError, AttributeError, TypeError):
            return
        if not 0 <= age < SIGNAL_TTL.total_seconds() or not res.get("candidate_id"):
            return
        with self.db.transaction() as conn:
            first = conn.execute("INSERT OR IGNORE INTO callout_alerts VALUES (?,?)",
                                 (res["candidate_id"], stamp)).rowcount
            if not first:
                return
        emit_alert(
            "DESK_CALLOUT",
            f"五关+JEV 过线 · {sym}",
            f"来源={res.get('source_type')} · 链={res.get('chain')} · 信号时间 {stamp}",
            dedup_key=f"callout:{res['candidate_id']}",
            payload={"candidate_id": res["candidate_id"], "symbol": sym, "signal_at": stamp},
            severity="INFO",
            cooldown_hours=6.0,
        )

    def _run_crawler_patrol(self) -> Dict[str, Any]:
        # 1. 外网与本地只读数据源拉取（全程不锁数据库）
        started = time.monotonic()
        live_res = fetch_live_quorum_signals()
        self._record_quorum(live_res)
        fetched = time.monotonic()
        fixtures = parse_local_radar_fixtures()
        dex_cands: List[Dict[str, Any]] = []
        try:
            dex_raw = scan_dexscreener_candidates(max_tokens_per_chain=8)
            dex_cands = (
                dex_raw.get("candidates", [])
                if isinstance(dex_raw, dict)
                else (list(dex_raw) if isinstance(dex_raw, list) else [])
            )
        except Exception as exc:
            self.db.log_event("CRAWLER", "DEX_SCAN_WARN", f"DEX 巡检告警: {type(exc).__name__}: {exc}", {})
            dex_cands = []

        tg_added = 0
        try:
            try:
                fetch_btc_market_regime()
            except Exception:
                pass
            if self.automatic is None:
                tg_res = sync_telegram_whitelist_sources(
                    self.db,
                    desk=self.desk,
                    live_prices=None,
                    include_export_url=True,
                    auto_create_tickets=True,
                )
                tg_added = int(tg_res.get("inserted", 0))
        except Exception as exc:
            self.db.log_event("CRAWLER", "TG_SYNC_WARN", f"电报白名单桥同步告警: {type(exc).__name__}: {exc}", {})

        # 2. 按 candidate_id 去重（在线数据优先覆盖同名 fixture）
        merged: Dict[str, Dict[str, Any]] = {}
        for item in fixtures + dex_cands + live_res.get("signals", []):
            cid = item.get("candidate_id") or f"cand:{item.get('symbol', 'UNK')}"
            merged[cid] = item

        persisted = 0
        passed_real = 0
        auto_tickets_created = 0
        shadow_tickets_created = 0
        processing_started = time.monotonic()
        routing = get_chain_routing()
        for raw in merged.values():
            res = self._persist_candidate(raw, force_local_jev=False)
            persisted += 1
            tier = str(raw.get("data_tier") or res.get("data_tier") or "")
            cid = str(res.get("candidate_id") or raw.get("candidate_id") or "")
            is_real = tier not in ("DEMO", "DEMO_FIXTURE", "FIXTURE") and not cid.startswith(("fixture:", "radar-fixture:"))
            if not is_real:
                continue
            raw_ch = str(res.get("chain") or raw.get("chain") or "").strip().lower()
            norm_ch = "bsc" if raw_ch in {"bsc", "bnb", "binance-smart-chain"} else raw_ch
            sym = str(res.get("symbol") or raw.get("symbol") or "?")
            if res.get("funnel_verdict") == "PASS":
                passed_real += 1
                self._callout(raw, res, sym)
                try:
                    if routing.get(norm_ch, "shadow_only") == "paper" or self.automatic is None:
                        tk = self.desk.ensure_auto_ticket_for_candidate(
                            {**raw, **res, "source_as_of_utc": raw.get("source_as_of_utc")},
                            enqueue=self.automatic.enqueue_signal if self.automatic else None,
                        )
                        if tk is not None:
                            auto_tickets_created += 1
                    elif self.tracks is not None:
                        if tier.upper() == "LIVE_QUORUM":
                            sh_tk = self.tracks.enqueue_shadow_no_mcap_signal(raw, res)
                        else:
                            sh_tk = self.tracks.enqueue_shadow_chain_signal(raw, res)
                        if sh_tk is not None:
                            shadow_tickets_created += 1
                except Exception as exc:
                    self.db.log_event("CHIEF", "AUTO_TICKET_WARN", f"自动生成待批工单异常 ({sym}): {exc}", {"candidate_id": cid})
            else:
                if routing.get(norm_ch, "shadow_only") == "paper":
                    self.record_or_evaluate_tier_cross(raw)
                if self.tracks is not None and tier.upper() == "LIVE_QUORUM":
                    try:
                        sh_tk = self.tracks.enqueue_shadow_no_mcap_signal(raw, res)
                        if sh_tk is not None:
                            shadow_tickets_created += 1
                    except Exception:
                        pass

        tc_res = self.poll_deferred_tier_cross(live_signals=live_res.get("signals", []))
        if tc_res.get("triggered"):
            auto_tickets_created += int(tc_res["triggered"])

        with self._state_lock:
            self._stats["patrol_timings"] = dict(
                quorum_s=round(fetched-started, 3), other_sources_s=round(processing_started-fetched, 3),
                candidates_s=round(time.monotonic()-processing_started, 3), candidates=persisted)
            self._stats["last_patrol_run_utc"] = now_utc_iso()
            self._stats["patrol_runs"] += 1
            self._stats["chains_online"] = dict(live_res.get("chains_online") or self._stats["chains_online"])
            self._stats["last_signals_ingested"] = persisted

        return {
            "ok": True,
            "connected": live_res.get("connected", False),
            "chains_online": live_res.get("chains_online", {}),
            "persisted_candidates": persisted,
            "dex_candidates": len(dex_cands),
            "passed_real": passed_real,
            "auto_tickets_created": auto_tickets_created,
            "tg_inserted": tg_added,
        }

    def _run_majors_eve_scan(self) -> Dict[str, Any]:
        # 外网获取 Hyperliquid 12 主流币 4H K 线并计算前夜指标 + 三档候选喂料
        rows = scan_majors_eve_structure()
        if rows:
            self.db.upsert_majors_eve_scan(rows)

        enqueued_cnt = 0
        try:
            import json
            from .connectors.majors_desk_bridge import scan_majors_three_styles
            from .connectors.telegram_whitelist import get_active_btc_regime
            from .track_board import reader, track_file

            macro_on = False
            water_score = 0
            sp = track_file(self.db.db_path)
            if sp.is_file():
                with reader(sp) as tc:
                    if tc.execute("SELECT 1 FROM sqlite_schema WHERE name='macro_events'").fetchone():
                        cutoff_ts = int(time.time()) - 300
                        macro_on = bool(tc.execute("SELECT 1 FROM macro_events WHERE observed >= ? LIMIT 1", (cutoff_ts,)).fetchone())
            ip = sp.parent / "intel.sqlite3"
            if ip.is_file():
                with reader(ip) as ic:
                    if ic.execute("SELECT 1 FROM sqlite_schema WHERE name='intel_confluence'").fetchone():
                        crow = ic.execute("SELECT payload_json FROM intel_confluence WHERE id=1").fetchone()
                        if crow:
                            water_score = int(json.loads(crow["payload_json"]).get("green_count") or 0)
            btc_reg = str(get_active_btc_regime().get("regime") or "Chop")
            three = scan_majors_three_styles(macro_risk_on=macro_on, water_score=water_score, btc_regime=btc_reg)
            three_path = self.db.db_path.parent / "three_style_candidates.json"
            tmp = three_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(three, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(three_path)

            if self.automatic is not None and self._can_open() and is_paper_tag_not_block() and three:
                from .models import ProposalRequest

                open_all = self.db.list_positions(status="open")
                open_radar = [p for p in open_all if p.get("strategy_leg") == "radar"]
                open_syms = {
                    str(p.get("symbol") or "").upper()
                    for p in open_all
                    if p.get("venue") != "onchain_meme"
                }
                queued_syms = {
                    str(p.get("symbol") or "").upper()
                    for p in self.automatic.instruments()
                    if p.get("strategy_leg") == "radar"
                }
                active_radar = len(open_radar) + len(queued_syms)
                slots_left = max(0, min(2, 3 - active_radar))
                hour_slot = datetime.now(TZ_UTC).strftime("%Y%m%d%H")
                horizon_prio = {"intraday_trial": 0, "midterm_swing": 1}
                sorted_three = sorted(
                    three,
                    key=lambda c: (horizon_prio.get(str(c.get("trade_horizon") or ""), 2), -float(c.get("net_rr") or 0.0)),
                )
                for cand in sorted_three:
                    if enqueued_cnt >= slots_left:
                        break
                    sym = str(cand.get("symbol") or "").upper()
                    if not sym or sym in open_syms or sym in queued_syms:
                        continue
                    e_min = float(cand.get("entry_min") or 0.0)
                    e_max = float(cand.get("entry_max") or 0.0)
                    mid_entry = round((e_min + e_max) / 2.0, 6) if (e_min > 0 and e_max > 0) else max(e_min, e_max)
                    stop_px = float(cand.get("stop_price") or 0.0)
                    tp1_px = float(cand.get("tp1_price") or 0.0)
                    tp2_px = cand.get("tp2_price")
                    if mid_entry <= 0 or stop_px <= 0 or tp1_px <= 0:
                        continue
                    style = str(cand.get("entry_style") or "midterm_p1_swing")
                    cid = f"majors:{sym}:{style}:{hour_slot}"
                    if self.db.has_ticket_for_candidate(cid):
                        continue
                    cand_side = str(cand.get("side") or "long")
                    is_countertrend_dump_long = (btc_reg == "Dump" and cand_side == "long")
                    req = ProposalRequest(
                        venue="hyperliquid_perp",
                        strategy_leg="radar",
                        chain="hyperliquid",
                        symbol=sym,
                        address="",
                        side=cand_side,
                        entry_price=mid_entry,
                        stop_price=stop_px,
                        tp1_price=tp1_px,
                        tp2_price=float(tp2_px) if tp2_px else None,
                        take_profit_price=float(tp2_px) if tp2_px else tp1_px,
                        tp_mode="multi_tp" if tp2_px else "single_tp",
                        requested_leverage=3,
                        requested_risk_usd=float(cand.get("risk_usd") or 40.0),
                        thesis_one_liner=f"[{style}] {cand.get('trigger_summary') or sym}"[:480],
                        source_tag=f"auto_majors_{style}"[:60],
                        candidate_id=cid,
                        trade_horizon=str(cand.get("trade_horizon") or "intraday_trial"),
                        system_tags=list(cand.get("system_tags") or ["标准顺势单"]),
                    )
                    if is_countertrend_dump_long:
                        if self.tracks is not None:
                            iso_tags = list(dict.fromkeys([*(req.system_tags or []), "BTC_Dump做多", "逆势隔离影子实验"]))
                            iso_req = req.model_copy(update={"system_tags": iso_tags})
                            self.tracks.engine.enqueue_signal(iso_req, str(cand.get("scanned_at_utc") or now_utc_iso()))
                        continue
                    act = self.automatic.enqueue_signal(req, str(cand.get("scanned_at_utc") or now_utc_iso()))
                    if isinstance(act, dict) and act.get("state") == "queued":
                        enqueued_cnt += 1
                        queued_syms.add(sym)
                if enqueued_cnt > 0 and not self._stop_event.is_set():
                    with self._mark_lock:
                        self._safe_exec("fast_match", self._run_mark_guardian)
        except Exception:
            pass

        p2_rows = [
            r
            for r in rows
            if r.get("suggested_stage") == "P2_启动前夜" and r.get("tier_pool") != "DEMOTED"
        ]
        for r in p2_rows:
            emit_alert(
                "P2_启动前夜",
                f"12主流币前夜 · {r['symbol']}",
                f"{r['summary']} · 参考入场 {r['suggested_entry']} / 止损 {r['suggested_stop']} / TP1 {r['suggested_tp1']}",
                dedup_key=f"eve_p2:{r['symbol']}",
                payload={"symbol": r["symbol"], "net_rr": r.get("estimated_net_rr")},
                cooldown_hours=6.0,
            )

        if p2_rows:
            syms = ", ".join(r["symbol"] for r in p2_rows)
            self.db.log_event("MAJORS_EVE", "P2_EVE_DETECTED", f"12主流币 4H 扫描发现启动前夜：{syms}", {"count": len(p2_rows)})

        with self._state_lock:
            self._stats["last_majors_scan_utc"] = now_utc_iso()
            self._stats["majors_runs"] += 1
            self._stats["last_p2_eve_count"] = len(p2_rows)

        return {
            "ok": True,
            "scanned": len(rows),
            "p2_count": len(p2_rows),
            "p2_symbols": [r["symbol"] for r in p2_rows],
            "auto_enqueued": enqueued_cnt,
        }

    def _run_housekeeping(self) -> Dict[str, Any]:
        """自动清理 7 天以上小时级取证目录并轮转超过上限的审计与日志文件."""
        data_dir = self.db.db_path.parent
        cutoff = time.time() - 7 * 86400
        ev_removed = 0
        ev_root = data_dir / "hourly_run_evidence"
        if ev_root.is_dir():
            for child in list(ev_root.iterdir()):
                if child.is_dir():
                    try:
                        if child.stat().st_mtime < cutoff:
                            shutil.rmtree(child, ignore_errors=True)
                            ev_removed += 1
                    except Exception:
                        pass

        def _trim_lines(path: Path, max_lines: int, keep_lines: int) -> bool:
            if not path.is_file():
                return False
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                if len(lines) <= max_lines:
                    return False
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text("\n".join(lines[-keep_lines:]) + "\n", encoding="utf-8")
                tmp.replace(path)
                return True
            except Exception:
                return False

        trimmed: List[str] = []
        if _trim_lines(data_dir / "jev-audit.jsonl", 2000, 1500):
            trimmed.append("jev-audit.jsonl")
        if _trim_lines(data_dir / "alerts_outbox.jsonl", 1500, 1000):
            trimmed.append("alerts_outbox.jsonl")
        for log_name in ("daemon.log", "daemon.err.log", "readonly-stderr.log"):
            lp = data_dir / log_name
            try:
                if lp.is_file() and lp.stat().st_size > 5 * 1024 * 1024:
                    lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
                    tmp = lp.with_name(lp.name + ".tmp")
                    tmp.write_text("\n".join(lines[-2000:]) + "\n", encoding="utf-8")
                    tmp.replace(lp)
                    trimmed.append(log_name)
            except Exception:
                pass
        return {"ok": True, "evidence_removed": ev_removed, "trimmed": trimmed}

    def _run_loop(self) -> None:
        # 启动后留出 2s 给 Uvicorn 完成端口绑定
        if self._stop_event.wait(2.0):
            return

        started_mono = time.monotonic()
        last_mark = 0.0
        last_spot = 0.0
        last_intel = 0.0
        last_patrol = 0.0
        last_majors = 0.0

        while not self._stop_event.is_set():
            with self._state_lock:
                self._stats["last_heartbeat_utc"] = now_utc_iso()
                self._stats["last_heartbeat_cst"] = now_shanghai_iso()
                paused = self._paused

            active = not paused and not STOP_FILE.exists()
            if active or self.automatic is not None:
                cfg = load_thresholds().get("daemon", {})
                mark_sec = max(5, int(cfg.get("mark_guardian_sec", 20)))
                patrol_sec = max(30, int(cfg.get("crawler_patrol_sec", 180)))
                majors_sec = max(60, int(cfg.get("majors_eve_scan_sec", 900)))
                now = time.monotonic()

                if hasattr(self.desk, "expire_stale_tg_reviews") and (self._last_review_prune_ts == 0.0 or (now - self._last_review_prune_ts) >= 600.0):
                    self._safe_exec("tg_review_prune", lambda: {"pruned": self.desk.expire_stale_tg_reviews()})
                    self._last_review_prune_ts = time.monotonic()

                if ((self._last_housekeeping_ts == 0.0 and (now - started_mono) >= 60.0) or (self._last_housekeeping_ts > 0.0 and (now - self._last_housekeeping_ts) >= 21600.0)):
                    self._safe_exec("housekeeping", self._run_housekeeping)
                    self._last_housekeeping_ts = time.monotonic()

                if self.automatic is not None and (self._last_fallback_sl_ts == 0.0 or (now - self._last_fallback_sl_ts) >= 60.0):
                    from .config import load_risk_limits

                    if bool(load_risk_limits().get("perp_desk_limits", {}).get("tg_auto_fallback_sl_enabled", False)):
                        self._safe_exec("tg_fallback_sl", lambda: {"taken": self.automatic.process_tg_fallback_stop_drafts()})
                    self._last_fallback_sl_ts = time.monotonic()

                if self.tracks is not None and (now - self._last_backfill_ts) >= 1800.0 and (now - started_mono) >= 15.0:
                    self._safe_exec("expired_backfill", lambda: self.tracks.backfill_expired_case_horizons())
                    self._last_backfill_ts = time.monotonic()

                if (now - started_mono) >= 30.0:
                    cst_now = datetime.now(TZ_SHANGHAI)
                    cst_day = cst_now.date().isoformat()
                    if self._last_daily_summary_day != cst_day and (cst_now.hour > 9 or (cst_now.hour == 9 and cst_now.minute >= 35)):
                        self._safe_exec("daily_summary", lambda: self._emit_daily_system_summary(cst_day))
                        self._last_daily_summary_day = cst_day

                if self.tracks is not None and now-last_spot >= 60:
                    self._safe_exec("spot_swing", lambda: self.tracks.swings(self._can_open))
                    last_spot = time.monotonic()
                if self.tracks is not None and (last_intel == 0.0 or now - last_intel >= 300):
                    self._safe_exec("intel_water", self._run_intel_water)
                    last_intel = time.monotonic()
                if self.automatic is None and (last_mark == 0.0 or (now - last_mark) >= mark_sec):
                    with self._job_lock:
                        self._safe_exec("mark", self._run_mark_guardian)
                    last_mark = time.monotonic()

                if active and not self._stop_event.is_set() and (last_majors == 0.0 or (now - last_majors) >= majors_sec):
                    with self._job_lock:
                        self._safe_exec("majors", self._run_majors_eve_scan)
                    last_majors = time.monotonic()

                if active and not self._stop_event.is_set() and (last_patrol == 0.0 or (now - last_patrol) >= patrol_sec):
                    with self._job_lock:
                        self._safe_exec("patrol", self._run_crawler_patrol)
                    last_patrol = time.monotonic()

            self._stop_event.wait(1.0)

    def _emit_daily_system_summary(self, cst_day: str) -> Dict[str, Any]:
        """每日一次推送全系统总盈亏、24h 漏斗转化率与 TG/风控摘要."""
        from .intel.confluence import get_unified_regime
        from .notifier import list_recent_alerts

        if any(a.get("kind") == "DAILY_SYSTEM_SUMMARY" and (a.get("dedup_key") or "").endswith(cst_day) for a in list_recent_alerts(limit=40)):
            return {"ok": True, "skipped": "already_sent"}
        acct = self.db.get_account_summary()
        fs = self.db.get_funnel_stats() or {}
        uni = get_unified_regime(self.db.db_path)
        net_pnl = float(acct.get("realized_pnl_usd") or 0.0) + float(acct.get("unrealized_pnl_usd") or 0.0)
        eq = float(acct.get("equity_usd") or acct.get("total_equity_usd") or 0.0)
        open_cnt = len(acct.get("open_positions") or [])
        stages = fs.get("by_stage") or {}
        pass_cnt = int(stages.get("pick", 0) or 0)
        drop_cnt = int(stages.get("drop", 0) or 0)
        pend_cnt = int(stages.get("data_pending", 0) or 0)
        with self.db._connect() as c:
            tg_fb = c.execute(
                "SELECT count(*) FROM desk_events WHERE event_type='TG_FALLBACK_SL_TAKEOVER' AND created_at_utc >= datetime('now', '-24 hours')"
            ).fetchone()[0]
            tg_comp = c.execute(
                "SELECT count(*) FROM desk_events WHERE event_type='TG_DETAILS_COMPLETED' AND created_at_utc >= datetime('now', '-24 hours')"
            ).fetchone()[0]
        msg = (
            f"主账权益 ${eq:,.2f} (净盈亏 ${net_pnl:+.2f} · 持仓 {open_cnt}) | "
            f"环境系数 {uni.get('regime_multiplier', 0.6)}x({uni.get('regime_tier', 'CHOP')}) | "
            f"漏斗 PASS={pass_cnt}/待补={pend_cnt}/DROP={drop_cnt} | "
            f"24h TG补全={tg_comp}/兜底={tg_fb}"
        )
        emit_alert(
            "DAILY_SYSTEM_SUMMARY",
            f"蜘蛛交易台每日战报 · {cst_day}",
            msg,
            dedup_key=f"daily_sum:{cst_day}",
            payload={"equity": eq, "net_pnl": net_pnl, "regime": uni},
            severity="ACTION",
            cooldown_hours=20,
        )
        return {"ok": True, "day": cst_day}

    def _has_queued_actions(self) -> bool:
        try:
            with self.db._connect() as c:
                if c.execute("SELECT 1 FROM paper_actions WHERE state='queued' LIMIT 1").fetchone():
                    return True
            if self.tracks is not None:
                with self.tracks.db._connect() as tc:
                    if tc.execute("SELECT 1 FROM paper_actions WHERE state='queued' LIMIT 1").fetchone():
                        return True
        except Exception:
            pass
        return False

    def record_or_evaluate_tier_cross(self, raw_sig: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """将符合条件但暂处 <5万 的 Robinhood 首波信号挂起为最长 1 小时的达标观察单."""
        if not is_below_floor_first_wave(raw_sig):
            return None
        chain = str(raw_sig.get("chain") or "").strip().lower()
        token = str(raw_sig.get("address") or raw_sig.get("token") or "").strip()
        if not token:
            return None
        if token.lower().startswith("0x"):
            token = token.lower()

        origin_ts = _opt_float(raw_sig.get("emitted_ts"))
        if origin_ts is None or origin_ts <= 0:
            as_of = str(raw_sig.get("source_as_of_utc") or "").strip()
            if as_of:
                try:
                    origin_ts = parse_time(as_of).timestamp()
                except Exception:
                    origin_ts = None
        if origin_ts is None or origin_ts <= 0:
            origin_ts = time.time()

        pool_created_ts = extract_pool_created_ts(raw_sig)
        ref_ts = pool_created_ts if (pool_created_ts is not None and pool_created_ts > 0) else origin_ts
        expires_ts = float(ref_ts) + FIRST_WAVE_POOL_WINDOW_S
        if time.time() > expires_ts:
            return None

        origin_price = _opt_float(raw_sig.get("price_usd") if raw_sig.get("price_usd") is not None else raw_sig.get("price"))
        origin_mcap = _opt_float(raw_sig.get("mcap_usd") if raw_sig.get("mcap_usd") is not None else raw_sig.get("fdv"))
        if origin_price is None or origin_price <= 0 or origin_mcap is None or origin_mcap <= 0:
            return None

        origin_liq = _opt_float(
            raw_sig.get("liquidity_usd") if raw_sig.get("liquidity_usd") is not None else raw_sig.get("liquidity")
        )
        raw_p = raw_sig.get("raw_payload") if isinstance(raw_sig.get("raw_payload"), dict) else {}
        ent_audit = raw_p.get("entity_audit") if isinstance(raw_p.get("entity_audit"), dict) else {}
        ent = max(
            (
                int(v)
                for v in (raw_sig.get("independent_entities"), raw_sig.get("entities"), ent_audit.get("raw_entities"))
                if v is not None and not isinstance(v, bool) and isinstance(v, (int, float))
            ),
            default=2,
        )
        raw_ser = raw_sig.get("serious")
        serious = int(raw_ser) if (raw_ser is not None and not isinstance(raw_ser, bool) and isinstance(raw_ser, (int, float))) else None
        watch_rec = {
            "watch_id": f"dtcw:{chain}:{token}",
            "chain": chain,
            "token": token,
            "symbol": str(raw_sig.get("symbol") or "UNKNOWN").upper().strip(),
            "origin_ts": float(origin_ts),
            "pool_created_ts": pool_created_ts,
            "expires_ts": expires_ts,
            "origin_price": float(origin_price),
            "origin_mcap_usd": float(origin_mcap),
            "origin_liq_usd": float(origin_liq) if origin_liq is not None else None,
            "entities": ent,
            "serious": serious,
            "raw_payload": raw_p,
        }
        self.db.upsert_deferred_tier_cross_watch(watch_rec)
        return watch_rec

    def poll_deferred_tier_cross(
        self,
        live_signals: Optional[List[Dict[str, Any]]] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """复核挂起的 `<5万 -> 5–50万` 观察单；突破入围则一次性按现价建单，超时或破红线即刻结案."""
        ref_now = float(now_ts if now_ts is not None else time.time())
        now_utc = datetime.fromtimestamp(ref_now, tz=TZ_UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        watches = self.db.list_watching_tier_cross()
        if not watches:
            return {"watching": 0, "triggered": 0, "skipped": 0, "expired": 0, "queued": False}

        live_map: Dict[tuple[str, str], Dict[str, Any]] = {}
        if live_signals is not None:
            for sig in live_signals:
                if not isinstance(sig, dict):
                    continue
                ch = str(sig.get("chain") or "robinhood").strip().lower()
                addr = str(sig.get("address") or sig.get("token") or "").strip()
                if not addr:
                    continue
                norm_a = addr.lower() if addr.lower().startswith("0x") else addr
                live_map[(ch, norm_a)] = sig
        else:
            targets = [{"chain": w["chain"], "address": w["token"], "symbol": w["symbol"]} for w in watches]
            try:
                mons = fetch_quorum_token_monitors(targets)
                for w in watches:
                    tok = str(w["token"])
                    m = mons.get(tok.lower()) or mons.get(str(w["symbol"]).upper())
                    if isinstance(m, dict):
                        live_map[(str(w["chain"]).lower(), tok.lower() if tok.lower().startswith("0x") else tok)] = {
                            "chain": w["chain"],
                            "address": tok,
                            "symbol": w["symbol"],
                            "price_usd": m.get("price_usd") or m.get("quote_price_usd"),
                            "pricing": m.get("pricing"),
                            "risk_verdict": m.get("risk_verdict"),
                            "sell_intel": m.get("sell_intel"),
                            "sellers_after": m.get("sellers_after"),
                            "sellers_exited": m.get("sellers_exited"),
                            "r3_status": m.get("r3_status"),
                        }
            except Exception:
                pass
            missing_price = [
                {"chain": w["chain"], "address": w["token"]}
                for w in watches
                if (str(w["chain"]).lower(), w["token"].lower() if str(w["token"]).lower().startswith("0x") else str(w["token"])) not in live_map
            ]
            if missing_price:
                try:
                    for (ch_k, addr_k), px in fetch_exact_chain_prices(missing_price).items():
                        live_map[(ch_k.lower(), addr_k.lower() if addr_k.lower().startswith("0x") else addr_k)] = {
                            "chain": ch_k.lower(),
                            "address": addr_k,
                            "price_usd": float(px),
                        }
                except Exception:
                    pass

        thresholds = load_thresholds()
        hard_cfg = thresholds.get("hard", {})
        min_liq = float(hard_cfg.get("min_liquidity_usd", 12000.0))
        triggered = 0
        skipped = 0
        expired = 0
        queued = False

        for w in watches:
            if ref_now > float(w["expires_ts"]) or not in_first_wave_window(
                w.get("pool_created_ts"), float(w["origin_ts"]), ref_now
            ):
                if self.db.close_deferred_tier_cross_watch(
                    w["watch_id"], status="expired", skip_reason="window_expired_1h"
                ):
                    expired += 1
                continue

            tok = str(w["token"])
            norm_tok = tok.lower() if tok.lower().startswith("0x") else tok
            live_sig = live_map.get((str(w["chain"]).lower(), norm_tok))
            if live_sig is None:
                continue

            live_raw_p = live_sig.get("raw_payload") if isinstance(live_sig.get("raw_payload"), dict) else {}
            rv = (
                live_sig.get("risk_verdict")
                if isinstance(live_sig.get("risk_verdict"), dict)
                else (live_raw_p.get("risk_verdict") if isinstance(live_raw_p.get("risk_verdict"), dict) else None)
            )
            if rv and str(rv.get("verdict") or "").strip().lower() == "block":
                if self.db.close_deferred_tier_cross_watch(
                    w["watch_id"], status="skipped", skip_reason="risk_verdict_block"
                ):
                    skipped += 1
                continue

            px_obj = (
                live_sig.get("pricing")
                if isinstance(live_sig.get("pricing"), dict)
                else (live_raw_p.get("pricing") if isinstance(live_raw_p.get("pricing"), dict) else None)
            )
            hook_blocked, _ = is_confirmed_hook_whitelist_block(px_obj, live_raw_p)
            if hook_blocked:
                if self.db.close_deferred_tier_cross_watch(
                    w["watch_id"], status="skipped", skip_reason="confirmed_hook_whitelist_block"
                ):
                    skipped += 1
                continue
            if px_obj and not is_clean_public_qsim(live_raw_p) and (
                px_obj.get("tradable") is False
                or str(px_obj.get("price_status") or "").strip() in ("dead_zero", "no_depth_dead", "no_price")
            ):
                if self.db.close_deferred_tier_cross_watch(
                    w["watch_id"], status="skipped", skip_reason="pricing_untradable"
                ):
                    skipped += 1
                continue

            sell_intel = live_sig.get("sell_intel") if live_sig.get("sell_intel") is not None else live_raw_p.get("sell_intel")
            si_ratio = _true_origin_exit_ratio(sell_intel)
            if si_ratio is not None and si_ratio >= 0.50:
                if self.db.close_deferred_tier_cross_watch(
                    w["watch_id"], status="skipped", skip_reason="sell_intel_origin_exit_ge_50pct"
                ):
                    skipped += 1
                continue

            mkt_now = (
                live_sig.get("market_now")
                if isinstance(live_sig.get("market_now"), dict)
                else (live_raw_p.get("market_now") if isinstance(live_raw_p.get("market_now"), dict) else {})
            )
            live_price = _opt_float(
                live_sig.get("price_usd")
                if live_sig.get("price_usd") is not None
                else (
                    live_sig.get("price")
                    if live_sig.get("price") is not None
                    else ((px_obj or {}).get("effective_price_usd") or mkt_now.get("price"))
                )
            )
            live_mcap = _opt_float(
                live_sig.get("mcap_usd")
                if live_sig.get("mcap_usd") is not None
                else (
                    live_sig.get("fdv")
                    if live_sig.get("fdv") is not None
                    else ((px_obj or {}).get("fdv_usd") or mkt_now.get("fdv"))
                )
            )
            if (live_mcap is None or live_mcap <= 0) and live_price is not None and live_price > 0:
                if float(w["origin_price"]) > 0 and float(w["origin_mcap_usd"]) > 0:
                    live_mcap = float(w["origin_mcap_usd"]) * float(live_price) / float(w["origin_price"])

            if live_price is None or live_price <= 0 or live_mcap is None or live_mcap <= 0:
                continue

            band = mcap_band(live_mcap)
            if band == "above_50w":
                if self.db.close_deferred_tier_cross_watch(
                    w["watch_id"], status="skipped", skip_reason="above_50w"
                ):
                    skipped += 1
                continue
            if band != "in_5_50w":
                continue

            live_liq = _opt_float(
                live_sig.get("liquidity_usd")
                if live_sig.get("liquidity_usd") is not None
                else (
                    live_sig.get("liquidity")
                    if live_sig.get("liquidity") is not None
                    else ((px_obj or {}).get("liquidity_usd") or mkt_now.get("liquidity"))
                )
            )
            eff_liq = live_liq if (live_liq is not None and live_liq > 0) else _opt_float(w.get("origin_liq_usd"))
            if eff_liq is None or eff_liq < min_liq:
                continue

            tc_cand = build_tier_cross_candidate(w, live_sig, float(live_mcap), float(live_price), now_utc, ref_now)
            golden_warn: List[str] = list(tc_cand.get("funnel_warning_tags") or [])
            golden_kill = evaluate_quorum_golden_gate(tc_cand, hard_cfg, warning_tags=golden_warn)
            if golden_kill:
                if self.db.close_deferred_tier_cross_watch(
                    w["watch_id"], status="skipped", skip_reason=golden_kill[:160]
                ):
                    skipped += 1
                continue

            tc_cand["funnel_warning_tags"] = list(dict.fromkeys(golden_warn))
            tc_cand["funnel_stage"] = "pick"
            tc_cand["funnel_verdict"] = "PASS"
            tc_cand["kill_reason"] = ""
            if not self.db.close_deferred_tier_cross_watch(
                w["watch_id"],
                status="triggered",
                trigger_candidate_id=tc_cand["candidate_id"],
                triggered_ts=ref_now,
            ):
                continue

            self.db.upsert_candidate(
                {
                    "candidate_id": tc_cand["candidate_id"],
                    "source_type": tc_cand["source_type"],
                    "chain": tc_cand["chain"],
                    "symbol": tc_cand["symbol"],
                    "address": tc_cand["address"],
                    "price_usd": float(tc_cand["price_usd"]),
                    "liquidity_usd": float(tc_cand["liquidity_usd"]),
                    "volume_24h_usd": float(tc_cand["volume_24h_usd"]),
                    "mcap_usd": float(tc_cand["mcap_usd"]),
                    "age_minutes": tc_cand.get("age_minutes"),
                    "trades_24h": tc_cand.get("trades_24h"),
                    "independent_entities": tc_cand.get("independent_entities"),
                    "roundtrip_slippage_bps": tc_cand.get("roundtrip_slippage_bps"),
                    "funnel_stage": "pick",
                    "funnel_verdict": "PASS",
                    "kill_reason": "",
                    "jev_mode": "tier_cross_gate",
                    "jev_worth": None,
                    "jev_confidence": None,
                    "jev_payload_json": "{}",
                    "raw_payload_json": json.dumps(tc_cand.get("raw_payload") or {}, ensure_ascii=False),
                    "vet_status": str(tc_cand.get("vet_status") or "radar_native"),
                    "honeypot_safe": tc_cand.get("honeypot_safe"),
                    "sell_tax_pct": tc_cand.get("sell_tax_pct"),
                    "vet_summary": str(tc_cand.get("vet_summary") or ""),
                    "source_as_of_utc": tc_cand["source_as_of_utc"],
                    "observed_at_utc": tc_cand["observed_at_utc"],
                }
            )
            tk = self.desk.ensure_auto_ticket_for_candidate(
                tc_cand,
                enqueue=self.automatic.enqueue_signal if self.automatic else None,
            )
            triggered += 1
            if isinstance(tk, dict) and tk.get("state") == "queued":
                queued = True

        if queued:
            self.wake_mark_guardian()
        return {
            "watching": len(self.db.list_watching_tier_cross()),
            "triggered": triggered,
            "skipped": skipped,
            "expired": expired,
            "queued": queued,
        }

    def _poll_fresh_quorum(self) -> Dict[str, Any]:
        cutoff = time.time() - SIGNAL_TTL.total_seconds()
        self._fresh_seen = {key: ts for key, ts in self._fresh_seen.items() if ts >= cutoff}
        routing = get_chain_routing()
        now_m = time.monotonic()
        last_other = getattr(self, "_last_other_fresh_ts", 0.0)
        all_chains = ("robinhood", "elysium", "solana", "bsc", "hyperevm")
        paper_chains = tuple(
            c for c in all_chains if routing.get(c, "shadow_only") == "paper"
        ) or ("robinhood",)
        shadow_chains = tuple(
            c for c in all_chains
            if routing.get(c, "shadow_only") != "paper" and self.tracks is not None
        )
        if shadow_chains and (now_m - last_other) >= 15.0:
            latest = fetch_live_quorum_signals(fresh_since=cutoff, enrich_liquidity=False)
            self._last_other_fresh_ts = now_m
            polled_chains = None
        else:
            latest = fetch_live_quorum_signals(
                fresh_since=cutoff,
                enrich_liquidity=False,
                chains_filter=paper_chains,
            )
            polled_chains = set(paper_chains)
        self._record_quorum(latest, polled_chains=polled_chains)
        signals = latest["signals"]
        paper_enqueued = False
        shadow_enqueued = False
        for raw in signals:
            if not self._can_open():
                break
            key = (raw["candidate_id"], raw["source_as_of_utc"], str(raw.get("ely_tier") or ""))
            if key in self._fresh_seen:
                continue
            evaluated = self._persist_candidate(raw, force_local_jev=False)
            raw_ch = str(evaluated.get("chain") or raw.get("chain") or "").strip().lower()
            norm_ch = "bsc" if raw_ch in {"bsc", "bnb", "binance-smart-chain"} else raw_ch
            merged_sig = {**raw, **evaluated}
            data_tier = str(raw.get("data_tier") or evaluated.get("data_tier") or "").upper()
            if routing.get(norm_ch, "shadow_only") == "paper":
                if evaluated.get("funnel_verdict") == "PASS":
                    tk = self.desk.ensure_auto_ticket_for_candidate(merged_sig, enqueue=self.automatic.enqueue_signal)
                    if isinstance(tk, dict) and tk.get("state") == "queued":
                        paper_enqueued = True
                else:
                    self.record_or_evaluate_tier_cross(raw)
                    if self.tracks is not None and data_tier == "LIVE_QUORUM":
                        sh_tk = self.tracks.enqueue_shadow_no_mcap_signal(raw, evaluated)
                        if isinstance(sh_tk, dict) and sh_tk.get("state") == "queued":
                            shadow_enqueued = True
            elif self.tracks is not None:
                if data_tier == "LIVE_QUORUM":
                    sh_tk = self.tracks.enqueue_shadow_no_mcap_signal(raw, evaluated)
                else:
                    sh_tk = self.tracks.enqueue_shadow_chain_signal(raw, evaluated)
                if isinstance(sh_tk, dict) and sh_tk.get("state") == "queued":
                    shadow_enqueued = True
            self._fresh_seen[key] = parse_time(key[1]).timestamp()
        if self.db.list_watching_tier_cross():
            tc_res = self.poll_deferred_tier_cross(live_signals=signals if signals else None)
            if not tc_res.get("queued") and (now_m - getattr(self, "_last_tier_cross_poll_ts", 0.0)) >= 15.0:
                self._last_tier_cross_poll_ts = now_m
                if self.db.list_watching_tier_cross():
                    tc_res2 = self.poll_deferred_tier_cross(live_signals=None)
                    if tc_res2.get("queued"):
                        paper_enqueued = True
            elif tc_res.get("queued"):
                paper_enqueued = True
        if (paper_enqueued or shadow_enqueued) and not self._stop_event.is_set():
            with self._mark_lock:
                self._safe_exec("fast_match", self._run_mark_guardian)
        return {"observed": len(signals), "paper_enqueued": paper_enqueued, "shadow_enqueued": shadow_enqueued}

    def _run_fresh_loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = load_thresholds().get("daemon", {})
            poll_sec = max(1, int(cfg.get("quorum_fast_poll_sec", 3)))
            if self._stop_event.wait(poll_sec):
                break
            if self._can_open():
                self._safe_exec("fresh_quorum", self._poll_fresh_quorum)

    def _run_intel_water(self) -> Dict[str, Any]:
        if self.tracks is None:
            return {"ok": False}
        from .connectors.telegram_whitelist import get_active_btc_regime
        from .intel.confluence import evaluate_and_persist_confluence
        from .intel.macro_water import refresh_macro_water

        groups = refresh_macro_water(self.tracks.intel)
        hype_px = None
        try:
            with self.tracks.db._connect() as tc:
                row = tc.execute("SELECT price FROM spot_quotes WHERE symbol='HYPE'").fetchone()
                if row and row[0]:
                    hype_px = float(row[0])
        except Exception:
            hype_px = None
        with self._state_lock:
            c_heat = dict(self._stats.get("chain_heat") or {})
        conf = evaluate_and_persist_confluence(
            self.tracks.intel,
            groups,
            hype_spot_price=hype_px,
            btc_regime=get_active_btc_regime(),
            chain_heat=c_heat,
        )
        return {
            "ok": True,
            "regime": conf["regime"],
            "regime_multiplier": conf.get("regime_multiplier"),
            "green": conf["green_count"],
            "red": conf["red_count"],
        }

    def _run_paper_marks(self) -> None:
        if self._stop_event.wait(2.0):
            return
        while not self._stop_event.is_set():
            self._mark_wake.clear()
            with self._mark_lock:
                self._safe_exec("mark", self._run_mark_guardian)
            cfg = load_thresholds().get("daemon", {})
            wait_sec = (
                max(3, int(cfg.get("fast_mark_retry_sec", 10)))
                if self._has_queued_actions()
                else max(5, int(cfg.get("mark_guardian_sec", 20)))
            )
            self._mark_wake.wait(wait_sec)
