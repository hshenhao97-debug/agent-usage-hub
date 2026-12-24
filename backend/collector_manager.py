"""Background collector orchestrator: watchdog file events + periodic polling + quota refresh + SSE broadcast."""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .adapters.antigravity import AntigravityAdapter
from .adapters.base import BaseAdapter
from .adapters.claude import ClaudeAdapter
from .adapters.codex import CodexAdapter
from .adapters.codex_skydive import CodexSkydiveObserver
from .adapters.deepseek_dsh import DeepSeekHarnessAdapter
from .adapters.gemini_cli import GeminiCliAdapter
from .adapters.hanako import HanakoAdapter
from .adapters.kimi import KimiAdapter
from .adapters.opencode import OpenCodeAdapter
from .adapters.quotas import QuotaPoller
from .aggregator import UsageAggregator
from .config import format_utc
from .db import UsageDatabase
from .models import CollectorHeartbeatIn, IngestBatchRequest
from .runtime_logging import log_event, log_exception, redact_secrets
from .sse import SSEBroadcaster


class _DirtyFlagHandler(FileSystemEventHandler):
    def __init__(self, adapter_id: str, on_change):
        super().__init__()
        self._adapter_id = adapter_id
        self._on_change = on_change

    def on_modified(self, event):
        if not event.is_directory:
            self._on_change(self._adapter_id)

    def on_created(self, event):
        if not event.is_directory:
            self._on_change(self._adapter_id)


class CollectorManager:
    def __init__(
        self,
        db: UsageDatabase,
        cfg: dict[str, Any],
        broadcaster: SSEBroadcaster,
        aggregator: UsageAggregator,
    ):
        self.db = db
        self.cfg = cfg
        self.broadcaster = broadcaster
        self.aggregator = aggregator
        ccfg = cfg.get("collector") or {}
        self.poll_interval = max(0.5, float(ccfg.get("poll_interval_seconds") or 1.5))
        self.quota_interval = max(20.0, float(ccfg.get("quota_poll_interval_seconds") or 90.0))
        self.backfill_days = int(ccfg.get("backfill_days") or 30)

        self.adapters: list[BaseAdapter] = [
            HanakoAdapter(),
            CodexAdapter(),
            AntigravityAdapter(),
            KimiAdapter(),
            ClaudeAdapter(),
            DeepSeekHarnessAdapter(),
            GeminiCliAdapter(),
            OpenCodeAdapter(),
        ]
        self.skydive_observer = CodexSkydiveObserver()
        self.quota_poller = QuotaPoller(
            cfg,
            async_cli_refresh=True,
            on_cli_refresh=self._on_async_cli_refresh,
        )

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._dirty_lock = threading.Lock()
        self._dirty_adapters: set[str] = set()
        self._last_full_sweep = 0.0
        self._last_heartbeat_write: dict[str, float] = {}
        self._sync_lock = threading.Lock()
        self._quota_lock = threading.Lock()
        self._quota_schedule_lock = threading.Lock()
        self._quota_poll_running = False
        self._quota_provider_states: dict[str, tuple[str, str | None]] = {}
        self._db_lifecycle_lock = threading.RLock()
        self._closing = False
        self._bg_threads_lock = threading.Lock()
        self._bg_threads: set[threading.Thread] = set()
        self._evidence_lock = threading.Lock()
        self._announced_quota_version = db.quota_version
        self._backfill_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._observer: Observer | None = None
        self._last_quota_poll = 0.0
        self._backfill_state: dict[str, Any] = {"running": False, "last_finished_at": None, "last_result": None}

    def _mark_dirty(self, adapter_id: str | None = None) -> None:
        with self._dirty_lock:
            if adapter_id:
                self._dirty_adapters.add(adapter_id)
            else:
                for ad in self.adapters:
                    self._dirty_adapters.add(ad.adapter_id)
        self._wake_event.set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()

        # Start watchdog observers on all existing adapter watch paths (scoped per adapter)
        try:
            obs = Observer()
            watched: set[tuple[str, str]] = set()
            for ad in self.adapters:
                handler = _DirtyFlagHandler(ad.adapter_id, self._mark_dirty)
                for p in ad.watch_paths():
                    key = (ad.adapter_id, str(p).lower())
                    if p.exists() and key not in watched:
                        obs.schedule(handler, str(p), recursive=True)
                        watched.add(key)
            obs.daemon = True
            obs.start()
            self._observer = obs
        except Exception as exc:
            print(f"[collector] watchdog init fallback to polling only: {exc}")

        self._thread = threading.Thread(target=self._run_loop, name="usage-collector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        # Prevent any background quota/CLI callback from starting new DB writes once stop completes.
        with self._db_lifecycle_lock:
            self._closing = True
        self.quota_poller.close()
        if self._observer:
            try:
                self._observer.stop()
                self._observer.join(timeout=3)
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=4)
        with self._bg_threads_lock:
            pending = list(self._bg_threads)
        for t in pending:
            if t is not threading.current_thread():
                try:
                    t.join(timeout=3.0)
                except RuntimeError:
                    pass
                if t.is_alive():
                    log_event(f"[collector] background thread still alive at shutdown timeout: {t.name}", level=30)

    def _publish_quota_change(self, before: int, ts: str) -> None:
        with self._evidence_lock:
            version = self.db.quota_version
            if version <= max(before, self._announced_quota_version):
                return
            for kind in ('quota_evidence_changed', 'quotas_updated'):
                self.broadcaster.publish('update', dict(kind=kind, ts=ts, quota_version=version))
            self._announced_quota_version = version

    def is_collector_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set())

    def get_quota_probe_status(self, *, include_error_detail: bool = False) -> dict[str, dict[str, Any]]:
        fn = getattr(self.quota_poller, "get_cli_probe_status", None)
        if not callable(fn):
            return {}
        try:
            return fn(include_error_detail=include_error_detail)
        except TypeError:
            try:
                raw = fn()
                if include_error_detail or not isinstance(raw, dict):
                    return raw
                return {
                    k: {fk: fv for fk, fv in v.items() if fk != "last_error"} if isinstance(v, dict) else v
                    for k, v in raw.items()
                }
            except Exception:
                return {}
        except Exception:
            return {}

    def _start_and_register_bg_thread(self, t: threading.Thread) -> bool:
        """Start thread and register only after start() succeeds, preventing join-before-start races."""
        with self._bg_threads_lock:
            if self._closing or self._stop_event.is_set():
                return False
            t.start()
            self._bg_threads.add(t)
        return True

    def _unregister_bg_thread(self, t: threading.Thread) -> None:
        with self._bg_threads_lock:
            self._bg_threads.discard(t)

    def trigger_quota_poll_async(self) -> bool:
        """Atomically start at most one background quota poll thread."""
        if self._stop_event.is_set() or self._closing:
            return False
        with self._quota_schedule_lock:
            if self._stop_event.is_set() or self._closing or self._quota_poll_running:
                return False
            self._quota_poll_running = True

        def _runner() -> None:
            cur = threading.current_thread()
            try:
                self.poll_quotas_once()
            except Exception as exc:
                log_exception("[collector] async quota poll failed", exc)
            finally:
                with self._quota_schedule_lock:
                    self._quota_poll_running = False
                self._unregister_bg_thread(cur)

        t = threading.Thread(target=_runner, name="usage-quota-poll", daemon=True)
        try:
            started = self._start_and_register_bg_thread(t)
        except Exception as exc:
            with self._quota_schedule_lock:
                self._quota_poll_running = False
            log_exception("[collector] failed to spawn usage-quota-poll thread", exc)
            return False
        if not started:
            with self._quota_schedule_lock:
                self._quota_poll_running = False
            return False
        return True

    def _safe_write_heartbeat(self, hb: CollectorHeartbeatIn) -> bool:
        with self._db_lifecycle_lock:
            if self._closing or self._stop_event.is_set():
                return False
            try:
                self.db.ingest_batch(IngestBatchRequest(heartbeats=[hb]))
                return True
            except Exception as exc:
                log_exception(f"[collector] heartbeat write failed for {hb.adapter_id}", exc)
                return False

    def _update_quota_provider_states(
        self,
        updates: dict[str, str],
        reasons: dict[str, str | None] | None = None,
    ) -> tuple[str, str | None]:
        """Track per-provider health so a healthy callback never masks another failing provider."""
        reason_map = reasons or {}
        with self._quota_schedule_lock:
            for prov, st in updates.items():
                if st in ("unconfigured", "refreshing"):
                    continue
                self._quota_provider_states[prov] = (st, reason_map.get(prov))
            snapshot = dict(self._quota_provider_states)

        if not snapshot:
            return "ok", None
        failed = [(p, st, r) for p, (st, r) in sorted(snapshot.items()) if st != "ok"]
        if not failed:
            return "ok", None
        if len(failed) < len(snapshot):
            names = ", ".join(p for p, _, _ in failed)
            first_reason = next((r for _, _, r in failed if r), None)
            msg = f"部分供应方未返回快照: {names}" + (f" ({first_reason})" if first_reason else "")
            return "degraded", redact_secrets(msg)[:240]
        names = ", ".join(p for p, _, _ in failed)
        first_reason = next((r for _, _, r in failed if r), None)
        msg = f"全部已配置供应方轮询失败: {names}" + (f" ({first_reason})" if first_reason else "")
        return "error", redact_secrets(msg)[:240]

    def _on_async_cli_refresh(self, provider: str, q_snaps: list[Any], status: str) -> None:
        """Persist completed background CLI quota refresh safely against shutdown races.

        Canonical lock order everywhere: _quota_lock -> _db_lifecycle_lock (prevents
        shutdown lock-order inversion with poll_quotas_once()).
        """
        if self._closing or self._stop_event.is_set():
            return
        with self._quota_lock:
            if self._closing or self._stop_event.is_set():
                return
            quota_before = self.db.quota_version
            now_s = format_utc(datetime.now(timezone.utc))
            inserted = 0
            try:
                with self._db_lifecycle_lock:
                    if self._closing or self._stop_event.is_set():
                        return
                    if q_snaps:
                        q_stats = self.db.ingest_batch(IngestBatchRequest(quotas=q_snaps))
                        inserted = int(q_stats.get("inserted_quotas") or 0)
                    reason = next(
                        (redact_secrets(str(s.evidence_reason or ""))[:140] for s in q_snaps if getattr(s, "evidence_reason", None)),
                        None,
                    )
                    hb_status, err_msg = self._update_quota_provider_states(
                        {provider: status},
                        {provider: None if status == "ok" else (reason or status)},
                    )
                    self._safe_write_heartbeat(
                        CollectorHeartbeatIn(
                            adapter_id="quota-poller",
                            status=hb_status,
                            last_sync_at=now_s,
                            events_ingested=len(q_snaps),
                            error_message=err_msg,
                        )
                    )
                if inserted > 0 and not self._closing and not self._stop_event.is_set():
                    self.broadcaster.publish(
                        "update",
                        {
                            "kind": "quota_polled",
                            "ts": now_s,
                            "inserted_quotas": inserted,
                            "provider_statuses": {provider: status},
                        },
                    )
            except Exception as exc:
                if not self._closing and not self._stop_event.is_set():
                    log_exception(f"[collector] async CLI refresh persist failed for {provider}", exc)
                    safe_err = redact_secrets(str(exc))[:240]
                    self._update_quota_provider_states({provider: "empty_or_error"}, {provider: safe_err})
                    self._safe_write_heartbeat(
                        CollectorHeartbeatIn(
                            adapter_id="quota-poller",
                            status="error",
                            last_sync_at=now_s,
                            events_ingested=0,
                            error_message=safe_err,
                        )
                    )
            finally:
                if not self._closing and not self._stop_event.is_set():
                    try:
                        self._publish_quota_change(quota_before, now_s)
                    except Exception as exc:
                        log_exception("[collector] publish_quota_change failed after async CLI refresh", exc)

    def poll_quotas_once(self) -> dict[str, Any]:
        """Poll external quota/balance APIs & official CLIs under a dedicated lock (never blocking log ingestion)."""
        if self._closing or self._stop_event.is_set():
            return {"inserted_quotas": 0, "provider_statuses": {}}
        with self._quota_lock:
            if self._closing or self._stop_event.is_set():
                return {"inserted_quotas": 0, "provider_statuses": {}}
            quota_before = self.db.quota_version
            now_s = format_utc(datetime.now(timezone.utc))
            inserted = 0
            statuses: dict[str, str] = {}
            try:
                # Run external HTTP/CLI polling WITHOUT holding _db_lifecycle_lock so shutdown never blocks on network.
                q_snaps, statuses = self.quota_poller.poll_all_with_status()
                with self._db_lifecycle_lock:
                    if self._closing or self._stop_event.is_set():
                        return {"inserted_quotas": 0, "provider_statuses": statuses}
                    if q_snaps:
                        q_stats = self.db.ingest_batch(IngestBatchRequest(quotas=q_snaps))
                        inserted = q_stats["inserted_quotas"]

                    hb_status, err_msg = self._update_quota_provider_states(statuses)
                    hb = CollectorHeartbeatIn(
                        adapter_id="quota-poller",
                        status=hb_status,
                        last_sync_at=now_s,
                        events_ingested=len(q_snaps),
                        error_message=err_msg,
                    )
                    self._safe_write_heartbeat(hb)
                if inserted > 0 and not self._closing and not self._stop_event.is_set():
                    self.broadcaster.publish(
                        "update",
                        {
                            "kind": "quota_polled",
                            "ts": now_s,
                            "inserted_quotas": inserted,
                            "provider_statuses": statuses,
                        },
                    )
            except Exception as exc:
                if not self._closing and not self._stop_event.is_set():
                    log_exception("[collector] poll_quotas_once failed", exc)
                    safe_err = redact_secrets(str(exc))[:240]
                    hb = CollectorHeartbeatIn(
                        adapter_id="quota-poller",
                        status="error",
                        last_sync_at=now_s,
                        events_ingested=0,
                        error_message=safe_err,
                    )
                    self._safe_write_heartbeat(hb)
                    statuses["error"] = safe_err[:200]
            finally:
                if not self._closing and not self._stop_event.is_set():
                    try:
                        self._publish_quota_change(quota_before, now_s)
                    except Exception as exc:
                        log_exception("[collector] publish_quota_change failed", exc)
                self._last_quota_poll = time.monotonic()
            return {"inserted_quotas": inserted, "provider_statuses": statuses}

    def sync_once(
        self,
        include_quotas: bool = False,
        backfill_days_override: int | None = None,
        reset_hanako_cursor: bool = False,
        only_adapters: set[str] | None = None,
    ) -> dict[str, Any]:
        now_s = format_utc(datetime.now(timezone.utc))
        now_mono = time.monotonic()
        summary: dict[str, Any] = {"adapters": {}, "total_inserted_events": 0, "total_quotas": 0}
        changed = False
        had_db_error = False

        with self._sync_lock:
            if self._closing or self._stop_event.is_set():
                return summary
            quota_before = self.db.quota_version
            activity_changed = False
            if reset_hanako_cursor:
                with self._db_lifecycle_lock:
                    if self._closing or self._stop_event.is_set():
                        return summary
                    self.db.set_cursor("hanako:ledger:last_entry_order", "0")
            days = int(backfill_days_override or self.backfill_days)

            for ad in self.adapters:
                if self._closing or self._stop_event.is_set():
                    return summary
                if only_adapters is not None and ad.adapter_id not in only_adapters:
                    continue
                try:
                    batch = ad.sync(self.db, backfill_days=days)
                    has_payload = bool(batch.events or batch.tasks or batch.agents or batch.quotas or batch.cursors)
                    if has_payload:
                        hb = CollectorHeartbeatIn(
                            adapter_id=ad.adapter_id,
                            status="ok",
                            last_sync_at=now_s,
                            events_ingested=len(batch.events),
                        )
                        batch.heartbeats.append(hb)
                        with self._db_lifecycle_lock:
                            if self._closing or self._stop_event.is_set():
                                return summary
                            stats = self.db.ingest_batch(batch)
                        self._last_heartbeat_write[ad.adapter_id] = now_mono
                    else:
                        stats = {"inserted_events": 0, "enriched_events": 0, "upserted_tasks": 0, "inserted_quotas": 0}
                        last_hb = self._last_heartbeat_write.get(ad.adapter_id, 0.0)
                        if (now_mono - last_hb) >= 30.0:
                            hb = CollectorHeartbeatIn(
                                adapter_id=ad.adapter_id,
                                status="ok",
                                last_sync_at=now_s,
                                events_ingested=0,
                            )
                            if self._safe_write_heartbeat(hb):
                                self._last_heartbeat_write[ad.adapter_id] = now_mono
                            else:
                                had_db_error = True
                    activity_changed |= bool(stats['inserted_events'] or stats['enriched_events'])
                    summary["adapters"][ad.adapter_id] = stats
                    summary["total_inserted_events"] += stats["inserted_events"]
                    summary["total_quotas"] += stats["inserted_quotas"]
                    if stats["inserted_events"] > 0 or stats["enriched_events"] > 0 or stats["upserted_tasks"] > 0 or stats["inserted_quotas"] > 0:
                        changed = True
                    if isinstance(ad, CodexAdapter) and self.db.get_cursor("codex:migration:prune_inherited_tc_v2") != "done":
                        prune_stats = ad.prune_inherited_snapshot_events(self.db)
                        if (
                            int(prune_stats.get("unreadable_archives") or 0) == 0
                            and int(prune_stats.get("missing_files") or 0) == 0
                            and int(prune_stats.get("unresolved_candidates") or 0) == 0
                        ):
                            self.db.set_cursor("codex:migration:prune_inherited_tc_v2", "done")
                        if int(prune_stats.get("deleted") or 0) > 0:
                            changed = True
                            activity_changed = True
                        summary["adapters"]["codex_inherited_tc_prune"] = prune_stats
                    if (
                        isinstance(ad, CodexAdapter)
                        and self.cfg.get("collector", {}).get("codex_state_backfill_enabled")
                        and (only_adapters is None or stats["inserted_events"] > 0)
                    ):
                        bf_stats = ad.sync_state_backfills(self.db)
                        summary["adapters"]["codex_state_backfill"] = bf_stats
                    if isinstance(ad, CodexAdapter) and (only_adapters is None or "codex" in only_adapters):
                        try:
                            sd_stats = self.skydive_observer.sync(self.db)
                            if sd_stats.get("written_windows") or sd_stats.get("written_tasks"):
                                summary["adapters"]["codex_skydive"] = sd_stats
                                changed = True
                        except Exception as sd_exc:
                            log_event(f"[collector] codex_skydive observe skipped: {type(sd_exc).__name__}", level=30)
                except Exception as exc:
                    if isinstance(exc, (sqlite3.OperationalError, sqlite3.DatabaseError)):
                        had_db_error = True
                    safe_err = redact_secrets(str(exc))[:240]
                    log_event(f"[collector] adapter {ad.adapter_id} sync error: {type(exc).__name__}: {safe_err[:200]}", level=30)
                    hb = CollectorHeartbeatIn(
                        adapter_id=ad.adapter_id,
                        status="error",
                        last_sync_at=now_s,
                        events_ingested=0,
                        error_message=safe_err,
                    )
                    if self._safe_write_heartbeat(hb):
                        self._last_heartbeat_write[ad.adapter_id] = now_mono
                    else:
                        had_db_error = True
                    summary["adapters"][ad.adapter_id] = {"error": safe_err}

            self._publish_quota_change(quota_before, now_s)
            if activity_changed:
                # One invalidation per committed sweep, independent of batch size or adapter count.
                self.broadcaster.publish('update', dict(kind='activity_changed', ts=now_s))

        if changed:
            self.broadcaster.publish(
                "update",
                {
                    "kind": "collector_sync",
                    "ts": now_s,
                    "inserted_events": summary["total_inserted_events"],
                    "inserted_quotas": summary["total_quotas"],
                },
            )

        if include_quotas:
            q_res = self.poll_quotas_once()
            summary["total_quotas"] += int(q_res.get("inserted_quotas") or 0)
            summary["quota_providers"] = q_res.get("provider_statuses") or {}

        if had_db_error:
            summary["had_db_error"] = True
        return summary

    def get_backfill_status(self) -> dict[str, Any]:
        with self._backfill_lock:
            return dict(self._backfill_state)

    def trigger_full_backfill(self, days: int = 3650) -> dict[str, Any]:
        """Run a background full-history import across all adapters (tracked for graceful shutdown)."""
        if self._closing or self._stop_event.is_set():
            return {"started": False, "message": "服务正在停机，已跳过全量历史回溯", "state": self.get_backfill_status()}
        with self._backfill_lock:
            if self._backfill_state.get("running"):
                return {"started": False, "message": "全量历史回溯正在进行中", "state": dict(self._backfill_state)}
            self._backfill_state = {
                "running": True,
                "started_at": format_utc(datetime.now(timezone.utc)),
                "last_finished_at": self._backfill_state.get("last_finished_at"),
                "last_result": None,
            }
            snap_state = dict(self._backfill_state)

        def _worker():
            cur = threading.current_thread()
            try:
                if self._closing or self._stop_event.is_set():
                    with self._backfill_lock:
                        self._backfill_state = {
                            "running": False,
                            "last_finished_at": format_utc(datetime.now(timezone.utc)),
                            "last_result": {"cancelled": True},
                        }
                    return
                res = self.sync_once(include_quotas=True, backfill_days_override=days, reset_hanako_cursor=True)
                with self._backfill_lock:
                    self._backfill_state = {
                        "running": False,
                        "last_finished_at": format_utc(datetime.now(timezone.utc)),
                        "last_result": res,
                    }
            except Exception as exc:
                safe_err = redact_secrets(str(exc))[:240]
                log_exception("[collector] full backfill failed", exc)
                with self._backfill_lock:
                    self._backfill_state = {
                        "running": False,
                        "last_finished_at": format_utc(datetime.now(timezone.utc)),
                        "last_result": {"error": safe_err},
                    }
            finally:
                self._unregister_bg_thread(cur)

        t = threading.Thread(target=_worker, name="usage-full-backfill", daemon=True)
        try:
            started = self._start_and_register_bg_thread(t)
        except Exception as exc:
            safe_err = redact_secrets(str(exc))[:240]
            with self._backfill_lock:
                self._backfill_state = {
                    "running": False,
                    "last_finished_at": format_utc(datetime.now(timezone.utc)),
                    "last_result": {"error": safe_err},
                }
            log_exception("[collector] failed to spawn usage-full-backfill thread", exc)
            return {"started": False, "message": f"启动后台回溯失败: {safe_err}", "state": self.get_backfill_status()}
        if not started:
            with self._backfill_lock:
                self._backfill_state = {
                    "running": False,
                    "last_finished_at": format_utc(datetime.now(timezone.utc)),
                    "last_result": {"cancelled": True},
                }
            return {"started": False, "message": "服务正在停机，已跳过全量历史回溯", "state": self.get_backfill_status()}
        return {"started": True, "message": "已启动后台全量历史回溯", "state": snap_state}

    def _run_loop(self) -> None:
        # Initial backfill + non-blocking quota sync (hardened against transient SQLite / adapter errors)
        fail_streak = 0
        try:
            init_res = self.sync_once(include_quotas=False)
            if init_res.get("had_db_error"):
                fail_streak = 1
                log_event("[collector] initial sync_once reported DB error; entering backoff", level=30)
            else:
                self._last_full_sweep = time.monotonic()
        except Exception as exc:
            fail_streak = 1
            log_exception("[collector] initial sync_once failed; continuing loop", exc)
        self.trigger_quota_poll_async()
        while not self._stop_event.is_set():
            wait_s = self.poll_interval if fail_streak == 0 else min(30.0, self.poll_interval * (2 ** min(fail_streak, 5)))
            woke = self._wake_event.wait(timeout=wait_s)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            if woke:
                # Small debounce for rapid burst file writes
                time.sleep(0.25)
            try:
                now_mono = time.monotonic()
                with self._dirty_lock:
                    dirty = set(self._dirty_adapters)
                    self._dirty_adapters.clear()
                if (now_mono - self._last_full_sweep) >= 30.0:
                    sweep_res = self.sync_once(include_quotas=False, only_adapters=None)
                    if not sweep_res.get("had_db_error"):
                        self._last_full_sweep = now_mono
                elif dirty:
                    sweep_res = self.sync_once(include_quotas=False, only_adapters=dirty)
                else:
                    sweep_res = {}
                if (now_mono - self._last_quota_poll) >= self.quota_interval:
                    self.trigger_quota_poll_async()
                if sweep_res.get("had_db_error"):
                    fail_streak += 1
                    log_event(f"[collector] transient DB error detected; backoff streak={fail_streak}", level=30)
                else:
                    fail_streak = 0
            except Exception as exc:
                fail_streak += 1
                log_exception(f"[collector] loop iteration failed (streak={fail_streak}); recovering", exc)
