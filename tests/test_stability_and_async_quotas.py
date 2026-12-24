"""Unit & integration tests for crash logging, collector resilience, and non-blocking CLI quota caching."""
from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from backend import runtime_logging as rl
from backend.adapters import quotas as quotas_mod
from backend.adapters.quotas import QuotaPoller
from backend.app import create_app
from backend.collector_manager import CollectorManager
from backend.config import format_utc, load_config
from backend.db import UsageDatabase
from backend.models import IngestBatchRequest, QuotaSnapshotIn
from backend.sse import SSEBroadcaster


def _make_cfg(tmp_path: Path, **collector_kw) -> dict:
    cfg = load_config(tmp_path)
    cfg["collector"] = {
        **(cfg.get("collector") or {}),
        "read_local_provider_keys_for_balance": False,
        **collector_kw,
    }
    cfg["accounts"] = [
        {
            "account_id": "dashscope-token-plan",
            "platform": "alibaba",
            "display_name": "Bailian Token Plan",
            "plan_type": "subscription",
            "billing_mode": "budget_estimate",
            "currency": "CNY",
            "monthly_budget": 800.0,
            "linked_agents": ["hanako"],
            "routing": {"providers": ["dashscope-coding"]},
            "quota_source": "bailian_token_plan_cli",
            "monthly_fee": 132.0,
            "fee_currency": "CNY",
            "fee_configured": True,
            "subscription_status": "active",
        },
        {
            "account_id": "antigravity-plan",
            "platform": "google",
            "display_name": "Antigravity Plan",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "currency": "USD",
            "linked_agents": ["antigravity"],
            "routing": {"agents": ["antigravity"]},
            "quota_source": "antigravity_waterline",
            "monthly_fee": 20.0,
            "fee_currency": "USD",
            "fee_configured": True,
            "subscription_status": "active",
        },
    ]
    return cfg


def _proc(rc: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def _agy_ok_stdout(rem_frac: float = 0.4) -> str:
    future_reset = format_utc(datetime.now(timezone.utc) + timedelta(days=2))
    return json.dumps(
        {
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": rem_frac,
                                    "reset_time": future_reset,
                                    "disabled": False,
                                }
                            ],
                        }
                    ]
                }
            }
        }
    )


def _bl_ok_stdout(pct: float = 0.75) -> str:
    future_ms = int((datetime.now(timezone.utc) + timedelta(days=10)).timestamp() * 1000)
    return json.dumps({"per1MonthPercentage": pct, "per1MonthResetTime": future_ms, "hasQuotaData": True})


def test_runtime_logging_rotation_redaction_and_thread_hook(tmp_path: Path, monkeypatch):
    log_dir = tmp_path / "ext_logs"
    monkeypatch.setenv("AGENT_USAGE_HUB_LOG_DIR", str(log_dir))
    fake_sk = "sk" + "-testSecretValue9999"
    fake_tok = "tok" + "SecretValue8888"
    try:
        status = rl.setup_runtime_logging(
            component="pytest",
            max_bytes=1200,
            backup_count=2,
            redirect_stdio=False,
            install_hooks=True,
        )
        assert status["initialized"] is True
        assert Path(status["log_dir"]) == log_dir
        assert Path(status["fault_log"]).exists()

        # Emit enough redacted lines to force rotation
        for i in range(40):
            rl.log_event(f"entry {i} Bearer {fake_sk} access_token={fake_tok} payload=" + ("x" * 60))

        rotated = list(log_dir.glob("hub_runtime.log*"))
        assert len(rotated) >= 2
        assert len(rotated) <= 3  # active + backup_count=2
        for f in rotated:
            txt = f.read_text(encoding="utf-8")
            assert fake_sk not in txt
            assert fake_tok not in txt

        # Unhandled thread exception must land in hub_crash.log (redacted)
        def _boom():
            raise RuntimeError(f"boom token={fake_tok}")

        t = threading.Thread(target=_boom, name="pytest-boom-thread")
        t.start()
        t.join(timeout=3.0)

        crash_txt = Path(status["crash_log"]).read_text(encoding="utf-8")
        assert "pytest-boom-thread" in crash_txt
        assert "RuntimeError" in crash_txt
        assert fake_tok not in crash_txt
        assert "[redacted]" in crash_txt
    finally:
        rl.close_runtime_logging()


def test_runtime_logging_redirects_none_stdio_safely(tmp_path: Path, monkeypatch):
    log_dir = tmp_path / "stdio_logs"
    monkeypatch.setenv("AGENT_USAGE_HUB_LOG_DIR", str(log_dir))
    orig_out, orig_err = sys.stdout, sys.stderr
    try:
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        status = rl.setup_runtime_logging(component="pythonw-sim", redirect_stdio=True, install_hooks=False)
        assert status["stdio_redirected"] is True
        assert sys.stdout is not None and sys.stderr is not None
        print("stdout hello from simulated pythonw")
        sys.stderr.write("stderr warning line\n")
        sys.stdout.flush()
        sys.stderr.flush()
        runtime_txt = Path(status["runtime_log"]).read_text(encoding="utf-8")
        assert "stdout hello from simulated pythonw" in runtime_txt
        assert "stderr warning line" in runtime_txt
    finally:
        rl.close_runtime_logging()
        sys.stdout, sys.stderr = orig_out, orig_err


def test_agy_cli_cache_timeout_and_nonzero_preserve_stale_without_fabrication(tmp_path: Path, monkeypatch):
    clock = [500.0]
    monkeypatch.setattr(quotas_mod.time, "monotonic", lambda: clock[0])
    cfg = _make_cfg(tmp_path, antigravity_cli_cache_ttl_seconds=120.0, antigravity_cli_error_ttl_seconds=60.0)
    qp = QuotaPoller(cfg)
    monkeypatch.setattr(qp, "_find_agy_binary", lambda: "agy")
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: None)

    mode = ["ok"]
    calls = 0

    def _fake_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        if mode[0] == "ok":
            return _proc(rc=0, stdout=_agy_ok_stdout(0.35))
        if mode[0] == "timeout":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=12.0)
        return _proc(rc=2, stdout="", stderr="agy failed with exit 2")

    monkeypatch.setattr(quotas_mod.subprocess, "run", _fake_run)
    try:
        snaps1, st1 = qp.poll_all_with_status()
        agy1 = [s for s in snaps1 if s.account_id == "antigravity-plan"]
        assert st1["antigravity_cli"] == "ok"
        assert len(agy1) == 1
        assert agy1[0].remaining_value == 35.0
        first_obs = agy1[0].observed_at
        assert agy1[0].extra["stale"] is False
        assert calls == 1

        # Within TTL: cache hit
        clock[0] = 560.0
        snaps2, st2 = qp.poll_all_with_status()
        agy2 = [s for s in snaps2 if s.account_id == "antigravity-plan"]
        assert st2["antigravity_cli"] == "ok"
        assert agy2[0].observed_at == first_obs
        assert calls == 1

        # After TTL + timeout: keeps last valid snapshot marked stale=True with original observed_at
        clock[0] = 630.0
        mode[0] = "timeout"
        snaps3, st3 = qp.poll_all_with_status()
        agy3 = [s for s in snaps3 if s.account_id == "antigravity-plan"]
        assert st3["antigravity_cli"] == "stale"
        assert len(agy3) == 1
        assert agy3[0].remaining_value == 35.0
        assert agy3[0].observed_at == first_obs
        assert agy3[0].extra["stale"] is True
        assert agy3[0].extra["last_error_kind"] == "timeout"

        # After error TTL + non-zero exit: still preserves stale reading without fabricating
        clock[0] = 700.0
        mode[0] = "exit2"
        snaps4, st4 = qp.poll_all_with_status()
        agy4 = [s for s in snaps4 if s.account_id == "antigravity-plan"]
        assert st4["antigravity_cli"] == "stale"
        assert agy4[0].remaining_value == 35.0
        assert agy4[0].observed_at == first_obs
        assert agy4[0].extra["last_error_kind"] == "cli_error"
    finally:
        qp.close()


def test_async_cli_refresh_single_flight_and_non_blocking(tmp_path: Path, monkeypatch):
    cfg = _make_cfg(
        tmp_path,
        bailian_cli_cache_ttl_seconds=0.05,
        bailian_cli_error_ttl_seconds=0.05,
        bailian_cli_timeout_seconds=2.0,
        antigravity_cli_cache_ttl_seconds=0.05,
        antigravity_cli_error_ttl_seconds=0.05,
    )
    bl_started = threading.Event()
    bl_release = threading.Event()
    bl_calls = 0
    refreshed: list[tuple[str, list[QuotaSnapshotIn], str]] = []
    done_ev = threading.Event()

    def _on_refresh(provider: str, snaps: list[QuotaSnapshotIn], status: str) -> None:
        refreshed.append((provider, snaps, status))
        if provider == "bailian_token_plan":
            done_ev.set()

    qp = QuotaPoller(cfg, async_cli_refresh=True, on_cli_refresh=_on_refresh)
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: ["bl"])
    monkeypatch.setattr(qp, "_find_agy_binary", lambda: None)

    def _slow_run(cmd, **kwargs):
        nonlocal bl_calls
        bl_calls += 1
        bl_started.set()
        bl_release.wait(timeout=3.0)
        return _proc(rc=0, stdout=_bl_ok_stdout(0.62))

    monkeypatch.setattr(quotas_mod.subprocess, "run", _slow_run)
    try:
        t0 = time.perf_counter()
        snaps1, st1 = qp.poll_all_with_status()
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.25
        assert st1["bailian_token_plan"] == "refreshing"
        assert snaps1 == []
        assert bl_started.wait(timeout=1.0)

        # Second concurrent call must stay non-blocking and NOT spawn a duplicate worker
        snaps2, st2 = qp.poll_all_with_status()
        assert st2["bailian_token_plan"] == "refreshing"
        assert snaps2 == []
        assert bl_calls == 1
        assert qp.get_cli_probe_status()["bailian_token_plan"]["refreshing"] is True

        # Unblock worker -> callback fires with exact parsed reading
        bl_release.set()
        assert done_ev.wait(timeout=2.0)
        time.sleep(0.05)

        bl_st = qp.get_cli_probe_status()["bailian_token_plan"]
        assert bl_st["refreshing"] is False
        assert bl_st["has_value"] is True
        assert bl_st["observed_at"] is not None
        bl_refreshed = [r for r in refreshed if r[0] == "bailian_token_plan"]
        assert len(bl_refreshed) == 1
        assert bl_refreshed[0][2] == "ok"
        assert bl_refreshed[0][1][0].used_value == 62.0
    finally:
        bl_release.set()
        qp.close()


def test_http_health_quotas_and_sync_never_blocked_by_slow_cli(tmp_path: Path, monkeypatch):
    cfg = _make_cfg(
        tmp_path,
        bailian_cli_cache_ttl_seconds=0.0,
        bailian_cli_error_ttl_seconds=0.0,
        bailian_cli_timeout_seconds=1.0,
        antigravity_cli_cache_ttl_seconds=0.0,
        antigravity_cli_error_ttl_seconds=0.0,
    )
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    block_ev = threading.Event()

    def _blocking_run(cmd, **kwargs):
        block_ev.wait(timeout=2.5)
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)

    monkeypatch.setattr(quotas_mod.subprocess, "run", _blocking_run)
    monkeypatch.setattr(QuotaPoller, "_find_bailian_command", lambda self: ["bl"])
    monkeypatch.setattr(QuotaPoller, "_find_agy_binary", lambda self: "agy")

    app = create_app(data_dir=tmp_path, enable_collectors=False)
    db = app.state.db
    mgr = CollectorManager(db=db, cfg=cfg, broadcaster=app.state.broadcaster, aggregator=app.state.aggregator)
    mgr.adapters = [SimpleNamespace(adapter_id="noop", watch_paths=lambda: [], sync=lambda *a, **kw: IngestBatchRequest())]
    app.state.collector_holder["mgr"] = mgr

    # Seed one valid Bailian reading so /api/v1/quotas has real historical truth
    now_s = format_utc(datetime.now(timezone.utc))
    reset_s = format_utc(datetime.now(timezone.utc) + timedelta(days=10))
    db.ingest_batch(
        IngestBatchRequest(
            quotas=[
                QuotaSnapshotIn(
                    account_id="dashscope-token-plan",
                    window_name="monthly_quota",
                    used_value=71.5,
                    limit_value=100.0,
                    remaining_value=28.5,
                    unit="percent",
                    resets_at=reset_s,
                    source_kind="exact_api",
                    observed_at=now_s,
                )
            ]
        )
    )

    try:
        mgr.trigger_quota_poll_async()
        time.sleep(0.05)

        with TestClient(app) as client:
            t0 = time.perf_counter()
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futs = [
                    pool.submit(client.get, "/api/v1/health"),
                    pool.submit(client.get, "/api/v1/health"),
                    pool.submit(client.get, "/api/v1/quotas"),
                    pool.submit(client.get, "/api/v1/quotas"),
                    pool.submit(client.post, "/api/v1/sync/now"),
                ]
                results = [f.result(timeout=1.5) for f in futs]
            elapsed = time.perf_counter() - t0

        assert elapsed < 1.2
        assert all(r.status_code == 200 for r in results)
        health_data = results[0].json()
        assert health_data["ok"] is True
        assert "quota_probe_status" in health_data
        quotas_data = results[2].json()
        assert "external_cli_status" in quotas_data
        bl_card = next(q for q in quotas_data["quotas"] if q["account_id"] == "dashscope-token-plan")
        assert bl_card["windows"][0]["used_percent"] == 71.5
        sync_data = results[4].json()
        assert sync_data["ok"] is True
        assert "quota_poll_scheduled" in sync_data["summary"]
    finally:
        block_ev.set()
        mgr.stop()
        db.close()


def test_collector_loop_survives_sqlite_disk_io_error(tmp_path: Path, monkeypatch):
    log_dir = tmp_path / "collector_logs"
    monkeypatch.setenv("AGENT_USAGE_HUB_LOG_DIR", str(log_dir))
    rl.setup_runtime_logging(component="collector-test", redirect_stdio=False, install_hooks=False)

    cfg = _make_cfg(tmp_path, poll_interval_seconds=0.5, quota_poll_interval_seconds=60.0)
    db = UsageDatabase(data_dir=tmp_path, accounts_cfg=cfg["accounts"])
    broadcaster = SSEBroadcaster()
    from backend.aggregator import UsageAggregator

    agg = UsageAggregator(db)
    mgr = CollectorManager(db=db, cfg=cfg, broadcaster=broadcaster, aggregator=agg)

    calls = 0
    recovered = threading.Event()

    def _flaky_sync(_db, backfill_days=30):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("disk I/O error")
        if calls >= 2:
            recovered.set()
        return IngestBatchRequest()

    mgr.adapters = [SimpleNamespace(adapter_id="flaky", watch_paths=lambda: [], sync=_flaky_sync)]
    monkeypatch.setattr(mgr.quota_poller, "poll_all_with_status", lambda: ([], {}))

    orig_ingest = db.ingest_batch

    def _flaky_ingest(batch):
        if calls == 1 and batch.heartbeats:
            raise sqlite3.OperationalError("disk I/O error")
        return orig_ingest(batch)

    monkeypatch.setattr(db, "ingest_batch", _flaky_ingest)

    try:
        mgr._thread = threading.Thread(target=mgr._run_loop, name="pytest-collector", daemon=True)
        mgr._thread.start()
        time.sleep(0.15)
        # Re-mark dirty to verify the loop survived the first disk I/O error and handles the next cycle
        mgr._mark_dirty("flaky")
        assert recovered.wait(timeout=3.0)
        assert mgr.is_collector_alive() is True
    finally:
        mgr.stop()
        db.close()
        rl.close_runtime_logging()


def test_collector_loop_recovers_from_uncaught_sync_once_exception(tmp_path: Path, monkeypatch):
    log_dir = tmp_path / "collector_outer_logs"
    monkeypatch.setenv("AGENT_USAGE_HUB_LOG_DIR", str(log_dir))
    rl.setup_runtime_logging(component="collector-outer-test", redirect_stdio=False, install_hooks=False)

    cfg = _make_cfg(tmp_path, poll_interval_seconds=0.2, quota_poll_interval_seconds=60.0)
    db = UsageDatabase(data_dir=tmp_path, accounts_cfg=cfg["accounts"])
    broadcaster = SSEBroadcaster()
    from backend.aggregator import UsageAggregator

    agg = UsageAggregator(db)
    mgr = CollectorManager(db=db, cfg=cfg, broadcaster=broadcaster, aggregator=agg)
    monkeypatch.setattr(mgr.quota_poller, "poll_all_with_status", lambda: ([], {}))

    calls = 0
    recovered = threading.Event()

    def _boom_then_ok(**_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("disk I/O error")
        recovered.set()
        return {"adapters": {}, "total_inserted_events": 0, "total_quotas": 0}

    monkeypatch.setattr(mgr, "sync_once", _boom_then_ok)
    try:
        mgr._thread = threading.Thread(target=mgr._run_loop, name="pytest-collector-outer", daemon=True)
        mgr._thread.start()
        assert recovered.wait(timeout=3.0)
        assert mgr.is_collector_alive() is True
        crash_txt = (log_dir / "hub_crash.log").read_text(encoding="utf-8")
        assert "disk I/O error" in crash_txt
    finally:
        mgr.stop()
        db.close()
        rl.close_runtime_logging()


def test_db_busy_timeout_and_read_conn_recovery(tmp_path: Path, monkeypatch):
    db = UsageDatabase(data_dir=tmp_path)
    try:
        with db.read_conn() as conn:
            bt = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            assert int(bt) == 15000

        # Simulate poisoned pooled read connection throwing OperationalError on BEGIN
        class _PoisonConn:
            def __init__(self):
                self.closed = False

            def execute(self, sql):
                raise sqlite3.OperationalError("disk I/O error")

            def close(self):
                self.closed = True

        poison = _PoisonConn()
        db._read_local.conn = poison
        db._read_local.depth = 0
        with db._read_conns_lock:
            db._read_conns.add(poison)

        with db.read_conn() as fresh_conn:
            assert poison.closed is True
            assert fresh_conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        db.close()


def test_run_hub_silent_logs_startup_crash(tmp_path: Path, monkeypatch):
    import importlib.machinery
    import importlib.util
    import backend.app as app_mod

    log_dir = tmp_path / "silent_logs"
    monkeypatch.setenv("AGENT_USAGE_HUB_LOG_DIR", str(log_dir))
    script_path = Path(__file__).resolve().parent.parent / "run_hub_silent.pyw"
    loader = importlib.machinery.SourceFileLoader("run_hub_silent_under_test", str(script_path))
    spec = importlib.util.spec_from_file_location("run_hub_silent_under_test", script_path, loader=loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def _boom_main():
        raise RuntimeError("simulated startup crash")

    import backend.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "load_config", lambda *a, **kw: {"server": {"host": "127.0.0.1", "port": 59999}})
    monkeypatch.setattr(app_mod, "main", _boom_main)
    try:
        with pytest.raises(RuntimeError, match="simulated startup crash"):
            mod._run()
        crash_txt = (log_dir / "hub_crash.log").read_text(encoding="utf-8")
        assert "Fatal error in run_hub_silent.pyw" in crash_txt
        assert "simulated startup crash" in crash_txt
    finally:
        rl.close_runtime_logging()


def test_redirected_stderr_rollover_failure_does_not_deadlock(tmp_path: Path, monkeypatch):
    log_dir = tmp_path / "deadlock_logs"
    monkeypatch.setenv("AGENT_USAGE_HUB_LOG_DIR", str(log_dir))
    orig_out, orig_err = sys.stdout, sys.stderr
    try:
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        rl.setup_runtime_logging(component="rollover-fail", max_bytes=1024, backup_count=1, redirect_stdio=True, install_hooks=False)

        # Force every emit on the active runtime handler to fail as on Windows locked rollover
        def _fail_emit(record):
            try:
                raise PermissionError("file locked during rollover")
            except Exception:
                rl._runtime_handler.handleError(record)

        monkeypatch.setattr(rl._runtime_handler, "emit", _fail_emit)

        done = threading.Event()

        def _writer():
            sys.stderr.write("line1\nline2\n")
            sys.stderr.flush()
            done.set()

        t = threading.Thread(target=_writer, daemon=True)
        t.start()
        assert done.wait(timeout=2.0), "redirected stderr write deadlocked on handler failure"
        st = rl.get_logging_status()
        assert st["rotation_error_count"] >= 1
    finally:
        rl.close_runtime_logging()
        sys.stdout, sys.stderr = orig_out, orig_err


def test_stop_drains_and_blocks_inflight_async_cli_callback_writes(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    db = UsageDatabase(data_dir=tmp_path, accounts_cfg=cfg["accounts"])
    broadcaster = SSEBroadcaster()
    from backend.aggregator import UsageAggregator

    mgr = CollectorManager(db=db, cfg=cfg, broadcaster=broadcaster, aggregator=UsageAggregator(db))
    now_s = format_utc(datetime.now(timezone.utc))
    snap = QuotaSnapshotIn(
        account_id="dashscope-token-plan",
        window_name="monthly_quota",
        used_value=50.0,
        limit_value=100.0,
        remaining_value=50.0,
        unit="percent",
        resets_at=format_utc(datetime.now(timezone.utc) + timedelta(days=10)),
        source_kind="exact_api",
        observed_at=now_s,
    )

    entered = threading.Event()
    release = threading.Event()
    writes_after_stop = []

    orig_ingest = db.ingest_batch

    def _spy_ingest(batch):
        if mgr._closing:
            writes_after_stop.append(batch)
        return orig_ingest(batch)

    db.ingest_batch = _spy_ingest

    def _delayed_cb():
        entered.set()
        release.wait(timeout=2.0)
        mgr._on_async_cli_refresh("bailian_token_plan", [snap], "ok")

    t = threading.Thread(target=_delayed_cb, daemon=True)
    t.start()
    assert entered.wait(timeout=1.0)
    mgr.stop()
    release.set()
    t.join(timeout=2.0)
    with db.read_conn() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM quota_snapshots").fetchone()[0]
    db.close()
    assert writes_after_stop == []
    assert cnt == 0
    # After db.close(), direct write_conn must reject writes cleanly
    with pytest.raises(RuntimeError, match="closed"):
        with db.write_conn() as _:
            pass


def test_cold_start_failure_keeps_observed_at_none_and_agy_missing_reports_error(tmp_path: Path, monkeypatch):
    cfg = _make_cfg(tmp_path, bailian_cli_error_ttl_seconds=0.0, antigravity_cli_error_ttl_seconds=0.0)
    qp = QuotaPoller(cfg)
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: ["bl"])
    monkeypatch.setattr(qp, "_find_agy_binary", lambda: None)
    monkeypatch.setattr(
        quotas_mod.subprocess,
        "run",
        lambda cmd, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=cmd, timeout=8.0)),
    )
    try:
        snaps, statuses = qp.poll_all_with_status()
        assert statuses["bailian_token_plan"] == "empty_or_error"
        assert statuses["antigravity_cli"] == "empty_or_error"
        st = qp.get_cli_probe_status(include_error_detail=True)
        # Cold-start failure must NEVER fabricate observed_at
        assert st["bailian_token_plan"]["observed_at"] is None
        assert st["bailian_token_plan"]["has_value"] is False
        assert st["bailian_token_plan"]["stale"] is True
        assert st["bailian_token_plan"]["last_error_kind"] == "timeout"
        assert st["antigravity_cli"]["observed_at"] is None
        assert st["antigravity_cli"]["last_error_kind"] == "not_installed"
        # Health mode omits raw last_error prose
        health_st = qp.get_cli_probe_status(include_error_detail=False)
        assert "last_error" not in health_st["bailian_token_plan"]
        assert "last_error" not in health_st["antigravity_cli"]
    finally:
        qp.close()


def test_read_conn_evicts_on_query_error_and_rollback_error(tmp_path: Path):
    db = UsageDatabase(data_dir=tmp_path)
    try:
        # 1. Query error after BEGIN succeeds
        with db.read_conn() as c1:
            real_conn_1 = c1
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            with db.read_conn() as c2:
                assert c2 is real_conn_1
                c2.execute("SELECT * FROM nonexistent_table_xyz")
        # Poisoned/errored connection must be evicted and replaced on next borrow
        with db.read_conn() as c3:
            assert c3 is not real_conn_1
            assert c3.execute("SELECT 1").fetchone()[0] == 1

        # 2. Rollback failure also evicts connection
        class _BadRollbackConn:
            def __init__(self):
                self.closed = False

            def execute(self, sql):
                return SimpleNamespace(fetchone=lambda: (1,))

            def rollback(self):
                raise sqlite3.OperationalError("disk I/O error on rollback")

            def close(self):
                self.closed = True

        bad_rb = _BadRollbackConn()
        db._read_local.conn = bad_rb
        db._read_local.depth = 0
        with db._read_conns_lock:
            db._read_conns.add(bad_rb)
        with db.read_conn() as c4:
            assert c4.execute("SELECT 1").fetchone()[0] == 1
        assert bad_rb.closed is True
        with db.read_conn() as c5:
            assert c5.execute("SELECT 1").fetchone()[0] == 1
    finally:
        db.close()


def test_multi_provider_heartbeat_preserves_failure_and_atomic_async_trigger(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    db = UsageDatabase(data_dir=tmp_path, accounts_cfg=cfg["accounts"])
    broadcaster = SSEBroadcaster()
    from backend.aggregator import UsageAggregator

    mgr = CollectorManager(db=db, cfg=cfg, broadcaster=broadcaster, aggregator=UsageAggregator(db))
    try:
        # One provider fails, another succeeds -> aggregate MUST remain degraded with failure detail
        mgr._on_async_cli_refresh("bailian_token_plan", [], "empty_or_error")
        mgr._on_async_cli_refresh("antigravity_cli", [], "ok")
        with db.read_conn() as conn:
            hb = conn.execute("SELECT status, error_message FROM collector_heartbeats WHERE adapter_id='quota-poller'").fetchone()
            assert hb is not None
            assert hb["status"] == "degraded"
            assert "bailian_token_plan" in str(hb["error_message"])

        # Concurrent trigger_quota_poll_async calls must spawn exactly 1 poll thread
        started = threading.Event()
        release = threading.Event()
        poll_count = 0
        cnt_lock = threading.Lock()

        def _slow_poll():
            nonlocal poll_count
            with cnt_lock:
                poll_count += 1
            started.set()
            release.wait(timeout=2.0)
            return {"inserted_quotas": 0, "provider_statuses": {}}

        mgr.poll_quotas_once = _slow_poll
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            flags = list(pool.map(lambda _: mgr.trigger_quota_poll_async(), range(6)))
        assert flags.count(True) == 1
        assert started.wait(timeout=1.0)
        release.set()
    finally:
        mgr.stop()
        db.close()


def test_unified_redaction_covers_session_cookie_and_auth_headers():
    samples = [
        ("usage_hub_session=abcDEF123456789", "abcDEF123456789"),
        ("authorization: Bearer tok_super_secret_12345", "tok_super_secret_12345"),
        ("password=mySuperSecretPassword", "mySuperSecretPassword"),
        ("x-ingest-token=ingest_secret_value_99", "ingest_secret_value_99"),
    ]
    for raw, secret in samples:
        out = rl.redact_secrets(raw)
        assert secret not in out
        assert "[redacted]" in out


def test_async_cli_refresh_error_persists_warning_and_degraded_heartbeat(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    db = UsageDatabase(data_dir=tmp_path, accounts_cfg=cfg["accounts"])
    broadcaster = SSEBroadcaster()
    from backend.aggregator import UsageAggregator

    mgr = CollectorManager(db=db, cfg=cfg, broadcaster=broadcaster, aggregator=UsageAggregator(db))
    now_s = format_utc(datetime.now(timezone.utc))
    warn_snap = QuotaSnapshotIn(
        account_id="dashscope-token-plan",
        window_name="monthly_quota",
        used_value=0.0,
        limit_value=None,
        remaining_value=None,
        unit="percent",
        source_kind="exact_api",
        observed_at=now_s,
        evidence_state="suspect",
        evidence_reason="百炼 CLI 执行超时(8s)",
        extra={"error_kind": "timeout", "stale": True},
    )
    try:
        mgr._on_async_cli_refresh("bailian_token_plan", [warn_snap], "empty_or_error")
        with db.read_conn() as conn:
            hb = conn.execute("SELECT status, error_message FROM collector_heartbeats WHERE adapter_id='quota-poller'").fetchone()
            assert hb is not None
            # Only configured/reported provider failed -> accurate aggregate status is 'error'
            assert hb["status"] == "error"
            assert "超时" in str(hb["error_message"])
    finally:
        mgr.stop()
        db.close()


def test_stop_tracks_and_drains_full_backfill_and_blocks_post_close_read_conn(tmp_path: Path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    db = UsageDatabase(data_dir=tmp_path, accounts_cfg=cfg["accounts"])
    broadcaster = SSEBroadcaster()
    from backend.aggregator import UsageAggregator

    mgr = CollectorManager(db=db, cfg=cfg, broadcaster=broadcaster, aggregator=UsageAggregator(db))
    bf_entered = threading.Event()
    bf_release = threading.Event()
    writes_after_stop = []

    orig_ingest = db.ingest_batch

    def _spy_ingest(batch):
        if mgr._closing:
            writes_after_stop.append(batch)
        return orig_ingest(batch)

    db.ingest_batch = _spy_ingest

    def _slow_adapter(_db, backfill_days=30):
        bf_entered.set()
        bf_release.wait(timeout=2.0)
        return IngestBatchRequest(
            agents=[],
            tasks=[],
            events=[],
            quotas=[
                QuotaSnapshotIn(
                    account_id="dashscope-token-plan",
                    window_name="monthly_quota",
                    used_value=12.0,
                    limit_value=100.0,
                    remaining_value=88.0,
                    unit="percent",
                    resets_at=format_utc(datetime.now(timezone.utc) + timedelta(days=10)),
                    source_kind="exact_api",
                    observed_at=format_utc(datetime.now(timezone.utc)),
                )
            ],
        )

    mgr.adapters = [SimpleNamespace(adapter_id="slow", watch_paths=lambda: [], sync=_slow_adapter)]
    monkeypatch.setattr(mgr.quota_poller, "poll_all_with_status", lambda: ([], {}))

    res = mgr.trigger_full_backfill(days=7)
    assert res["started"] is True
    assert bf_entered.wait(timeout=1.0)
    with mgr._bg_threads_lock:
        assert any(t.name == "usage-full-backfill" for t in mgr._bg_threads)

    stop_t = threading.Thread(target=mgr.stop)
    stop_t.start()
    time.sleep(0.05)
    bf_release.set()
    stop_t.join(timeout=5.0)
    assert not stop_t.is_alive()
    # After stop(), backfill thread must be drained and no new backfill can start
    assert mgr.trigger_full_backfill(days=7)["started"] is False
    with mgr._bg_threads_lock:
        assert not any(t.is_alive() for t in mgr._bg_threads)

    # Close DB and verify concurrent read_conn creation / BEGIN-retry rebuild are both rejected cleanly
    db.close()
    assert len(db._read_conns) == 0

    errors = []

    def _try_read():
        try:
            with db.read_conn() as _:
                pass
        except RuntimeError as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=_try_read) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2.0)

    assert len(errors) == 4
    assert all("closed" in e for e in errors)
    assert len(db._read_conns) == 0
    assert writes_after_stop == []


def test_invalid_contradicted_reading_never_overwrites_last_good_cache(tmp_path: Path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(quotas_mod.time, "monotonic", lambda: clock[0])
    cfg = _make_cfg(
        tmp_path,
        antigravity_cli_cache_ttl_seconds=60.0,
        antigravity_cli_error_ttl_seconds=30.0,
        bailian_cli_cache_ttl_seconds=60.0,
        bailian_cli_error_ttl_seconds=30.0,
    )
    qp = QuotaPoller(cfg)
    monkeypatch.setattr(qp, "_find_agy_binary", lambda: "agy")
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: ["bl"])

    phase = ["ok"]

    def _fake_run(cmd, **kwargs):
        is_agy = "agy" in str(cmd[0])
        if phase[0] == "ok":
            return _proc(rc=0, stdout=_agy_ok_stdout(0.42) if is_agy else _bl_ok_stdout(0.68))
        if phase[0] == "bad":
            # Out-of-range ratios -> quota_evidence classifies as contradicted
            return _proc(rc=0, stdout=_agy_ok_stdout(1.5) if is_agy else _bl_ok_stdout(1.5))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=8.0)

    monkeypatch.setattr(quotas_mod.subprocess, "run", _fake_run)
    try:
        # T1: Valid readings establish baseline observed_at
        s1, st1 = qp.poll_all_with_status()
        assert st1["antigravity_cli"] == "ok" and st1["bailian_token_plan"] == "ok"
        probe1 = qp.get_cli_probe_status()
        agy_t1 = probe1["antigravity_cli"]["observed_at"]
        bl_t1 = probe1["bailian_token_plan"]["observed_at"]
        assert agy_t1 is not None and bl_t1 is not None

        # T2: Contradicted readings returned raw for audit, but MUST NOT overwrite last-good cache
        clock[0] = 200.0
        phase[0] = "bad"
        s2, _ = qp.poll_all_with_status()
        agy_bad = next(s for s in s2 if s.account_id == "antigravity-plan")
        bl_bad = next(s for s in s2 if s.account_id == "dashscope-token-plan")
        assert agy_bad.extra.get("evidence_state") == "contradicted"
        assert bl_bad.extra.get("evidence_state") == "contradicted"
        probe2 = qp.get_cli_probe_status()
        assert probe2["antigravity_cli"]["observed_at"] == agy_t1
        assert probe2["antigravity_cli"]["stale"] is True
        assert probe2["antigravity_cli"]["last_error_kind"] == "invalid_reading"
        assert probe2["bailian_token_plan"]["observed_at"] == bl_t1
        assert probe2["bailian_token_plan"]["stale"] is True
        assert probe2["bailian_token_plan"]["last_error_kind"] == "invalid_reading"

        # T3: Timeout MUST fall back to T1 valid readings, NEVER T2 invalid readings
        clock[0] = 300.0
        phase[0] = "timeout"
        s3, st3 = qp.poll_all_with_status()
        assert st3["antigravity_cli"] == "stale"
        agy_fb = next(s for s in s3 if s.account_id == "antigravity-plan")
        assert agy_fb.remaining_value == 42.0
        assert agy_fb.observed_at == agy_t1
        assert agy_fb.extra["stale"] is True
        probe3 = qp.get_cli_probe_status()
        assert probe3["antigravity_cli"]["observed_at"] == agy_t1
        assert probe3["bailian_token_plan"]["observed_at"] == bl_t1
        assert probe3["bailian_token_plan"]["last_error_kind"] == "timeout"
    finally:
        qp.close()


def test_same_cycle_sudden_drop_suspect_never_overwrites_last_good_cache(tmp_path: Path, monkeypatch):
    """P1-B: T1 valid (58%/68%) -> T2 same-cycle drop (5%/5% within 60s) -> T3 timeout keeps T1."""
    clock = [1000.0]
    monkeypatch.setattr(quotas_mod.time, "monotonic", lambda: clock[0])
    cfg = _make_cfg(
        tmp_path,
        antigravity_cli_cache_ttl_seconds=30.0,
        antigravity_cli_error_ttl_seconds=30.0,
        bailian_cli_cache_ttl_seconds=30.0,
        bailian_cli_error_ttl_seconds=30.0,
    )
    qp = QuotaPoller(cfg)
    monkeypatch.setattr(qp, "_find_agy_binary", lambda: "agy")
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: ["bl"])

    fixed_reset_dt = datetime.now(timezone.utc) + timedelta(days=5)
    fixed_reset_iso = format_utc(fixed_reset_dt)
    fixed_reset_ms = int(fixed_reset_dt.timestamp() * 1000)

    def _agy_payload(rem_frac: float) -> str:
        return json.dumps(
            {
                "command": {
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": rem_frac,
                                        "reset_time": fixed_reset_iso,
                                        "disabled": False,
                                    }
                                ],
                            }
                        ]
                    }
                }
            }
        )

    def _bl_payload(used_frac: float) -> str:
        return json.dumps(
            {
                "per1MonthPercentage": used_frac,
                "per1MonthResetTime": fixed_reset_ms,
                "hasQuotaData": True,
            }
        )

    phase = ["ok"]

    def _fake_run(cmd, **kwargs):
        is_agy = "agy" in str(cmd[0])
        if phase[0] == "ok":
            # AGY 42% rem = 58% used; Bailian 68% used
            return _proc(rc=0, stdout=_agy_payload(0.42) if is_agy else _bl_payload(0.68))
        if phase[0] == "drop":
            # Same-cycle sudden drop to 5% used within 60s -> suspect under evaluate_quota_snapshot
            return _proc(rc=0, stdout=_agy_payload(0.95) if is_agy else _bl_payload(0.05))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=8.0)

    monkeypatch.setattr(quotas_mod.subprocess, "run", _fake_run)
    try:
        # T1 valid baseline
        s1, st1 = qp.poll_all_with_status()
        assert st1["antigravity_cli"] == "ok" and st1["bailian_token_plan"] == "ok"
        p1 = qp.get_cli_probe_status()
        agy_t1 = p1["antigravity_cli"]["observed_at"]
        bl_t1 = p1["bailian_token_plan"]["observed_at"]

        # T2 same-cycle sudden drop (60s later, same resets_at)
        clock[0] = 1060.0
        phase[0] = "drop"
        s2, _ = qp.poll_all_with_status()
        agy_drop = next(s for s in s2 if s.account_id == "antigravity-plan")
        bl_drop = next(s for s in s2 if s.account_id == "dashscope-token-plan")
        assert agy_drop.extra.get("evidence_state") == "suspect"
        assert bl_drop.extra.get("evidence_state") == "suspect"
        p2 = qp.get_cli_probe_status()
        assert p2["antigravity_cli"]["observed_at"] == agy_t1
        assert p2["antigravity_cli"]["last_error_kind"] == "invalid_reading"
        assert p2["bailian_token_plan"]["observed_at"] == bl_t1
        assert p2["bailian_token_plan"]["last_error_kind"] == "invalid_reading"

        # T3 timeout -> must retain T1 (58%/68% used), never T2 (5%)
        clock[0] = 1120.0
        phase[0] = "timeout"
        s3, st3 = qp.poll_all_with_status()
        assert st3["antigravity_cli"] == "stale"
        agy_fb = next(s for s in s3 if s.account_id == "antigravity-plan")
        assert agy_fb.used_value == 58.0
        assert agy_fb.observed_at == agy_t1
        p3 = qp.get_cli_probe_status()
        assert p3["antigravity_cli"]["observed_at"] == agy_t1
        assert p3["bailian_token_plan"]["observed_at"] == bl_t1
        assert p3["bailian_token_plan"]["last_error_kind"] == "timeout"
    finally:
        qp.close()


def test_poll_async_cb_and_stop_have_no_lock_inversion_deadlock(tmp_path: Path, monkeypatch):
    """P1-A: concurrent poll_quotas_once + _on_async_cli_refresh + stop must never deadlock."""
    cfg = _make_cfg(tmp_path)
    db = UsageDatabase(data_dir=tmp_path, accounts_cfg=cfg["accounts"])
    broadcaster = SSEBroadcaster()
    from backend.aggregator import UsageAggregator

    mgr = CollectorManager(db=db, cfg=cfg, broadcaster=broadcaster, aggregator=UsageAggregator(db))
    poll_entered = threading.Event()
    poll_release = threading.Event()

    def _slow_poll():
        poll_entered.set()
        poll_release.wait(timeout=1.5)
        return ([], {"deepseek": "ok"})

    monkeypatch.setattr(mgr.quota_poller, "poll_all_with_status", _slow_poll)
    now_s = format_utc(datetime.now(timezone.utc))
    snap = QuotaSnapshotIn(
        account_id="dashscope-token-plan",
        window_name="monthly_quota",
        used_value=40.0,
        limit_value=100.0,
        remaining_value=60.0,
        unit="percent",
        resets_at=format_utc(datetime.now(timezone.utc) + timedelta(days=5)),
        source_kind="exact_api",
        observed_at=now_s,
    )

    t_poll = threading.Thread(target=mgr.poll_quotas_once, name="test-poll")
    t_cb = threading.Thread(target=lambda: mgr._on_async_cli_refresh("bailian_token_plan", [snap], "ok"), name="test-cb")
    t_stop = threading.Thread(target=mgr.stop, name="test-stop")

    t_poll.start()
    assert poll_entered.wait(timeout=1.0)
    # Launch callback while poll holds _quota_lock, then stop concurrently
    t_cb.start()
    time.sleep(0.05)
    t_stop.start()
    time.sleep(0.05)
    poll_release.set()

    for t in (t_poll, t_cb, t_stop):
        t.join(timeout=3.0)
        assert not t.is_alive(), f"deadlock detected in {t.name}"
    db.close()


def _dual_agy_stdout(gemini_used_pct: float | None, claude_used_pct: float | None, reset_iso: str) -> str:
    groups = []
    if gemini_used_pct is not None:
        groups.append(
            {
                "name": "Gemini Models",
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "window": "weekly",
                        "remaining_fraction": round(1.0 - gemini_used_pct / 100.0, 4),
                        "reset_time": reset_iso,
                        "disabled": False,
                    }
                ],
            }
        )
    if claude_used_pct is not None:
        groups.append(
            {
                "name": "Claude / GPT",
                "buckets": [
                    {
                        "id": "3p-weekly",
                        "window": "weekly",
                        "remaining_fraction": round(1.0 - claude_used_pct / 100.0, 4),
                        "reset_time": reset_iso,
                        "disabled": False,
                    }
                ],
            }
        )
    return json.dumps({"command": {"data": {"groups": groups}}})


def test_mixed_invalid_batch_updates_valid_window_and_blocks_later_drop(tmp_path: Path, monkeypatch):
    """P1-B: T+0 (58/68) -> T+270 (150/95) -> T+360 (62/5) -> T+630 timeout keeps Gemini=58/62 & Claude=95."""
    base_dt = datetime.now(timezone.utc)
    reset_iso = format_utc(base_dt + timedelta(days=5))
    clock = [1000.0]
    monkeypatch.setattr(quotas_mod.time, "monotonic", lambda: clock[0])
    cfg = _make_cfg(tmp_path, antigravity_cli_cache_ttl_seconds=180.0, antigravity_cli_error_ttl_seconds=60.0)
    qp = QuotaPoller(cfg)
    monkeypatch.setattr(qp, "_find_agy_binary", lambda: "agy")
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: None)

    step = [0]
    seq = [
        (58.0, 68.0),   # T+0s: both valid
        (150.0, 95.0),  # T+270s: Gemini out-of-range (contradicted), Claude valid (95%)
        (62.0, 5.0),    # T+360s: Gemini valid (62%), Claude drops 95%->5% in 90s (suspect!)
        None,           # T+630s: CLI timeout
    ]

    def _fake_run(cmd, **kwargs):
        cur = seq[step[0]]
        if cur is None:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=12.0)
        return _proc(rc=0, stdout=_dual_agy_stdout(cur[0], cur[1], reset_iso))

    monkeypatch.setattr(quotas_mod.subprocess, "run", _fake_run)
    try:
        # T+0s
        t0_s = format_utc(base_dt)
        s0, st0 = qp._refresh_antigravity_cli_sync(t0_s, "antigravity-plan")
        assert st0 == "ok"

        # T+270s: Gemini invalid, Claude valid (95% must advance its own per-window baseline)
        clock[0] = 1270.0
        step[0] = 1
        t1_s = format_utc(base_dt + timedelta(seconds=270))
        s1, st1 = qp._refresh_antigravity_cli_sync(t1_s, "antigravity-plan")
        assert st1 == "stale"
        g1 = next(x for x in s1 if x.window_name == "7d_gemini")
        c1 = next(x for x in s1 if x.window_name == "7d_claude")
        assert g1.extra.get("evidence_state") == "contradicted"
        assert "evidence_state" not in c1.extra

        # T+360s: Claude 95% -> 5% in 90s MUST be flagged suspect (must NOT poison last-good cache!)
        clock[0] = 1360.0
        step[0] = 2
        t2_s = format_utc(base_dt + timedelta(seconds=360))
        s2, st2 = qp._refresh_antigravity_cli_sync(t2_s, "antigravity-plan")
        assert st2 == "stale"
        c2 = next(x for x in s2 if x.window_name == "7d_claude")
        assert c2.extra.get("evidence_state") == "suspect"

        # T+630s: timeout MUST fall back to Gemini=62%@T+360s and Claude=95%@T+270s (never 150% or 5%)
        clock[0] = 1630.0
        step[0] = 3
        t3_s = format_utc(base_dt + timedelta(seconds=630))
        s3, st3 = qp._refresh_antigravity_cli_sync(t3_s, "antigravity-plan")
        assert st3 == "stale"
        by_w = {x.window_name: x for x in s3}
        assert by_w["7d_gemini"].used_value == 62.0
        assert by_w["7d_gemini"].observed_at == t2_s
        assert by_w["7d_claude"].used_value == 95.0
        assert by_w["7d_claude"].observed_at == t1_s
    finally:
        qp.close()


def test_partial_missing_window_preserves_history_and_blocks_later_drop(tmp_path: Path, monkeypatch):
    """P1-B: T+0 (58/68) -> T+60 (60/missing) -> T+120 (61/5) flags Claude suspect & keeps 68%@T+0."""
    base_dt = datetime.now(timezone.utc)
    reset_iso = format_utc(base_dt + timedelta(days=5))
    clock = [2000.0]
    monkeypatch.setattr(quotas_mod.time, "monotonic", lambda: clock[0])
    cfg = _make_cfg(tmp_path, antigravity_cli_cache_ttl_seconds=30.0, antigravity_cli_error_ttl_seconds=30.0)
    qp = QuotaPoller(cfg)
    monkeypatch.setattr(qp, "_find_agy_binary", lambda: "agy")
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: None)

    step = [0]
    seq = [
        (58.0, 68.0),  # T+0s: both windows present
        (60.0, None),  # T+60s: Claude briefly missing
        (61.0, 5.0),   # T+120s: Claude returns with sudden drop 68%->5% (suspect!)
        None,          # T+180s: timeout
    ]

    def _fake_run(cmd, **kwargs):
        cur = seq[step[0]]
        if cur is None:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=12.0)
        return _proc(rc=0, stdout=_dual_agy_stdout(cur[0], cur[1], reset_iso))

    monkeypatch.setattr(quotas_mod.subprocess, "run", _fake_run)
    try:
        t0_s = format_utc(base_dt)
        _, st0 = qp._refresh_antigravity_cli_sync(t0_s, "antigravity-plan")
        assert st0 == "ok"

        clock[0] = 2060.0
        step[0] = 1
        t1_s = format_utc(base_dt + timedelta(seconds=60))
        s1, st1 = qp._refresh_antigravity_cli_sync(t1_s, "antigravity-plan")
        assert st1 == "ok"
        assert [x.window_name for x in s1] == ["7d_gemini"]

        clock[0] = 2120.0
        step[0] = 2
        t2_s = format_utc(base_dt + timedelta(seconds=120))
        s2, st2 = qp._refresh_antigravity_cli_sync(t2_s, "antigravity-plan")
        assert st2 == "stale"
        c2 = next(x for x in s2 if x.window_name == "7d_claude")
        assert c2.extra.get("evidence_state") == "suspect"

        clock[0] = 2180.0
        step[0] = 3
        t3_s = format_utc(base_dt + timedelta(seconds=180))
        s3, st3 = qp._refresh_antigravity_cli_sync(t3_s, "antigravity-plan")
        assert st3 == "stale"
        by_w = {x.window_name: x for x in s3}
        assert by_w["7d_gemini"].used_value == 61.0
        assert by_w["7d_gemini"].observed_at == t2_s
        assert by_w["7d_claude"].used_value == 68.0
        assert by_w["7d_claude"].observed_at == t0_s
    finally:
        qp.close()
