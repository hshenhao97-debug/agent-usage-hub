"""Background collector orchestrator: watchdog file events + periodic polling + quota refresh + SSE broadcast."""
from __future__ import annotations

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
from .adapters.hanako import HanakoAdapter
from .adapters.kimi import KimiAdapter
from .adapters.quotas import QuotaPoller
from .aggregator import UsageAggregator
from .config import format_utc
from .db import UsageDatabase
from .models import CollectorHeartbeatIn, IngestBatchRequest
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
        ]
        self.quota_poller = QuotaPoller(cfg)

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._dirty_lock = threading.Lock()
        self._dirty_adapters: set[str] = set()
        self._last_full_sweep = 0.0
        self._last_heartbeat_write: dict[str, float] = {}
        self._sync_lock = threading.Lock()
        self._quota_lock = threading.Lock()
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
        if self._observer:
            try:
                self._observer.stop()
                self._observer.join(timeout=3)
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=4)
        self.quota_poller.close()

    def _publish_quota_change(self, before: int, ts: str) -> None:
        with self._evidence_lock:
            version = self.db.quota_version
            if version <= max(before, self._announced_quota_version):
                return
            for kind in ('quota_evidence_changed', 'quotas_updated'):
                self.broadcaster.publish('update', dict(kind=kind, ts=ts, quota_version=version))
            self._announced_quota_version = version

    def poll_quotas_once(self) -> dict[str, Any]:
        """Poll external quota/balance APIs & official CLIs under a dedicated lock (never blocking log ingestion)."""
        with self._quota_lock:
            quota_before = self.db.quota_version
            now_s = format_utc(datetime.now(timezone.utc))
            inserted = 0
            statuses: dict[str, str] = {}
            try:
                q_snaps, statuses = self.quota_poller.poll_all_with_status()
                if q_snaps:
                    q_stats = self.db.ingest_batch(IngestBatchRequest(quotas=q_snaps))
                    inserted = q_stats["inserted_quotas"]

                configured = {k: v for k, v in statuses.items() if v != "unconfigured"}
                failed = [k for k, v in configured.items() if v != "ok"]
                if not configured:
                    hb_status = "ok"
                    err_msg = None
                elif not failed:
                    hb_status = "ok"
                    err_msg = None
                elif len(failed) < len(configured):
                    hb_status = "degraded"
                    err_msg = f"部分供应方未返回快照: {', '.join(failed)}"
                else:
                    hb_status = "error"
                    err_msg = f"全部已配置供应方轮询失败: {', '.join(failed)}"

                hb = CollectorHeartbeatIn(
                    adapter_id="quota-poller",
                    status=hb_status,
                    last_sync_at=now_s,
                    events_ingested=len(q_snaps),
                    error_message=err_msg,
                )
                self.db.ingest_batch(IngestBatchRequest(heartbeats=[hb]))
                if inserted > 0:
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
                hb = CollectorHeartbeatIn(
                    adapter_id="quota-poller",
                    status="error",
                    last_sync_at=now_s,
                    events_ingested=0,
                    error_message=str(exc)[:240],
                )
                self.db.ingest_batch(IngestBatchRequest(heartbeats=[hb]))
                statuses["error"] = str(exc)[:200]
            finally:
                self._publish_quota_change(quota_before, now_s)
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

        with self._sync_lock:
            quota_before = self.db.quota_version
            activity_changed = False
            if reset_hanako_cursor:
                self.db.set_cursor("hanako:ledger:last_entry_order", "0")
            days = int(backfill_days_override or self.backfill_days)

            for ad in self.adapters:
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
                            self.db.ingest_batch(IngestBatchRequest(heartbeats=[hb]))
                            self._last_heartbeat_write[ad.adapter_id] = now_mono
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
                except Exception as exc:
                    hb = CollectorHeartbeatIn(
                        adapter_id=ad.adapter_id,
                        status="error",
                        last_sync_at=now_s,
                        events_ingested=0,
                        error_message=str(exc)[:240],
                    )
                    self.db.ingest_batch(IngestBatchRequest(heartbeats=[hb]))
                    self._last_heartbeat_write[ad.adapter_id] = now_mono
                    summary["adapters"][ad.adapter_id] = {"error": str(exc)}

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

        return summary

    def get_backfill_status(self) -> dict[str, Any]:
        with self._backfill_lock:
            return dict(self._backfill_state)

    def trigger_full_backfill(self, days: int = 3650) -> dict[str, Any]:
        """Run a background full-history import across all adapters (e.g. for All-time view)."""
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
            try:
                res = self.sync_once(include_quotas=True, backfill_days_override=days, reset_hanako_cursor=True)
                with self._backfill_lock:
                    self._backfill_state = {
                        "running": False,
                        "last_finished_at": format_utc(datetime.now(timezone.utc)),
                        "last_result": res,
                    }
            except Exception as exc:
                with self._backfill_lock:
                    self._backfill_state = {
                        "running": False,
                        "last_finished_at": format_utc(datetime.now(timezone.utc)),
                        "last_result": {"error": str(exc)},
                    }

        t = threading.Thread(target=_worker, name="usage-full-backfill", daemon=True)
        t.start()
        return {"started": True, "message": "已启动后台全量历史回溯", "state": snap_state}

    def _run_loop(self) -> None:
        # Initial backfill + non-blocking quota sync
        self.sync_once(include_quotas=False)
        self._last_full_sweep = time.monotonic()
        threading.Thread(target=self.poll_quotas_once, name="usage-quota-init", daemon=True).start()
        while not self._stop_event.is_set():
            woke = self._wake_event.wait(timeout=self.poll_interval)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            if woke:
                # Small debounce for rapid burst file writes
                time.sleep(0.25)
            now_mono = time.monotonic()
            with self._dirty_lock:
                dirty = set(self._dirty_adapters)
                self._dirty_adapters.clear()
            if (now_mono - self._last_full_sweep) >= 30.0:
                self.sync_once(include_quotas=False, only_adapters=None)
                self._last_full_sweep = now_mono
            elif dirty:
                self.sync_once(include_quotas=False, only_adapters=dirty)
            if (now_mono - self._last_quota_poll) >= self.quota_interval:
                if not self._quota_lock.locked():
                    threading.Thread(target=self.poll_quotas_once, name="usage-quota-poll", daemon=True).start()
