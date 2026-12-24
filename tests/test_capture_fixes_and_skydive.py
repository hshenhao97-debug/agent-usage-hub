"""Tests for v2.3.0 capture fixes (W1), Codex Skydive read-only observer (W2), pricing cards (W3), and Bailian OAuth diagnosis (W4)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from backend.adapters.antigravity import AntigravityAdapter
from backend.adapters.base import clean_title
from backend.adapters.codex import CodexAdapter
from backend.adapters.codex_skydive import CodexSkydiveObserver
from backend.adapters.hanako import HanakoAdapter
from backend.adapters.quotas import QuotaPoller, _summarize_bailian_error
from backend.aggregator import UsageAggregator
from backend.app import create_app
from backend.db import UsageDatabase
from backend.models import IngestBatchRequest, QuotaSnapshotIn, TaskUpsert, UsageEventIn
from backend.pricing import PricingEngine


def _make_db(tmp_path: Path) -> UsageDatabase:
    pricing = PricingEngine(data_dir=tmp_path)
    db = UsageDatabase(tmp_path / "usage.db", pricing=pricing, timezone_name="Asia/Shanghai")
    return db


def test_w3_pricing_cards_gemini_helium_and_kimi_k32_flash(tmp_path: Path) -> None:
    pricing = PricingEngine(data_dir=tmp_path)

    canon, effort = pricing.canonicalize_model("gemini-helium-tiered-xhigh")
    assert canon == "gemini-helium"
    assert effort == "xhigh"
    assert pricing.get_context_window(canon) == 1_000_000

    dt_2026 = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    det_2026 = pricing.compute_cost_detailed("gemini-helium", 1_000_000, 1_000_000, 1_000_000, 1_000_000, dt_2026)
    assert det_2026["cost_source"] == "rate_card"
    assert det_2026["cost_usd"] == 10.575  # 1.50 + 0.075 + 1.50 + 7.50

    dt_2027 = datetime(2027, 1, 15, 0, 0, tzinfo=timezone.utc)
    det_2027 = pricing.compute_cost_detailed("gemini-helium", 1_000_000, 1_000_000, 1_000_000, 1_000_000, dt_2027)
    assert det_2027["cost_source"] == "rate_card"
    assert det_2027["cost_usd"] == 10.95  # 1.50 + 0.075 + 1.875 + 7.50

    for raw in ("k3.2-flash", "kimi-code/k3.2-flash", "kimi-coding/k3.2-flash", "kimi-k3.2-flash"):
        c_kimi, _ = pricing.canonicalize_model(raw)
        assert c_kimi == "kimi-k3.2-flash"
    assert pricing.get_context_window("kimi-k3.2-flash") == 1_000_000
    det_kimi = pricing.compute_cost_detailed("kimi-k3.2-flash", 1_000_000, 1_000_000, 1_000_000, 1_000_000, dt_2026)
    assert det_kimi["cost_source"] == "rate_card"
    assert det_kimi["cost_usd"] == 1.806  # 0.30 + 0.006 + 0.30 + 1.20


def test_w1_clean_title_unwraps_json_and_preserves_220_chars() -> None:
    payload = json.dumps(
        {
            "task": "Portfolio risk attribution dashboard phase-2 verification across quarterly holdings and multi-currency cashflow reconciliation report"
        }
    )
    cleaned = clean_title(payload)
    assert not cleaned.startswith("{")
    assert "Portfolio risk attribution dashboard" in cleaned
    assert "multi-currency cashflow reconciliation report" in cleaned
    assert len(cleaned) > 72


def test_w1_antigravity_native_project_and_eof_rename_reconciliation(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    ag_home = tmp_path / ".gemini" / "antigravity"
    projects_dir = tmp_path / ".gemini" / "config" / "projects"
    projects_dir.mkdir(parents=True)
    conv_id = "11111111-2222-3333-4444-555555555555"
    brain_dir = ag_home / "brain" / conv_id
    logs_dir = brain_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)

    (projects_dir / "proj-alpha.json").write_text(
        json.dumps({"id": "proj-alpha", "name": "Alpha Portfolio Suite"}),
        encoding="utf-8",
    )
    summ_db = ag_home / "conversation_summaries.db"
    with sqlite3.connect(str(summ_db)) as conn:
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                status TEXT,
                workspace_uris TEXT,
                project_id TEXT,
                parent_conversation_id TEXT,
                not_fully_idle INTEGER,
                last_modified_time INTEGER,
                raw_summary BLOB
            )
            """
        )
        conn.execute(
            """
            INSERT INTO conversation_summaries(
                conversation_id, title, preview, status, workspace_uris,
                project_id, parent_conversation_id, not_fully_idle, last_modified_time, raw_summary
            ) VALUES (?, ?, '', 'IDLE', '["file:///workspace/Desktop"]', ?, '', 0, 1766484000, X'')
            """,
            (conv_id, "Initial untitled draft", "proj-alpha"),
        )
        conn.commit()

    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-23T10:00:00Z",
                "model": "gemini-helium-xhigh",
                "step_index": 1,
                "input_tokens": 2000,
                "cache_read_tokens": 500,
                "output_tokens": 300,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    adapter = AntigravityAdapter(ag_home=ag_home)
    batch1 = adapter.sync(db, backfill_days=30)
    db.ingest_batch(batch1)

    with db.read_conn() as conn:
        row1 = conn.execute("SELECT title, project_name FROM tasks WHERE task_id = ?", (f"antigravity:{conv_id}",)).fetchone()
    assert row1 is not None
    assert row1["title"] == "Initial untitled draft"
    assert row1["project_name"] == "Alpha Portfolio Suite"

    # Now rename title & project in conversation_summaries.db WITHOUT appending transcript.jsonl (EOF metadata reconcile)
    (projects_dir / "proj-beta.json").write_text(
        json.dumps({"id": "proj-beta", "name": "Beta Analytics Workspace"}),
        encoding="utf-8",
    )
    with sqlite3.connect(str(summ_db)) as conn:
        conn.execute(
            "UPDATE conversation_summaries SET title = ?, project_id = ? WHERE conversation_id = ?",
            ("Renamed Quarterly Valuation Review", "proj-beta", conv_id),
        )
        conn.commit()
    batch2 = adapter.sync(db, backfill_days=30)
    db.ingest_batch(batch2)

    with db.read_conn() as conn:
        row2 = conn.execute("SELECT title, project_name FROM tasks WHERE task_id = ?", (f"antigravity:{conv_id}",)).fetchone()
    assert row2["title"] == "Renamed Quarterly Valuation Review"
    assert row2["project_name"] == "Beta Analytics Workspace"


def test_w1_codex_sync_reconciles_renamed_title_and_project(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    codex_home = tmp_path / ".codex"
    codex_home.mkdir(parents=True)
    tid = "codex:01999999-aaaa-bbbb-cccc-1234567890ab"
    db.ingest_batch(
        IngestBatchRequest(
            tasks=[
                TaskUpsert(
                    task_id=tid,
                    agent_id="codex",
                    title="Old initial prompt",
                    status="completed",
                    project_name="未归类工作区",
                    started_at="2026-12-23T08:00:00Z",
                    last_active_at="2026-12-23T08:10:00Z",
                )
            ]
        )
    )
    state_db = codex_home / "state_5.sqlite"
    with sqlite3.connect(str(state_db)) as conn:
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, title TEXT, name TEXT)"
        )
        conn.execute(
            "INSERT INTO threads(id, cwd, title, name) VALUES (?, ?, ?, ?)",
            (
                "01999999-aaaa-bbbb-cccc-1234567890ab",
                "/workspace/atlas-platform",
                "Fallback prompt title",
                "Pinned Custom Thread Title",
            ),
        )
        conn.commit()

    adapter = CodexAdapter(codex_home=codex_home)
    updated = adapter.sync_project_names(db)
    assert updated == 1
    with db.read_conn() as conn:
        row = conn.execute("SELECT title, project_name FROM tasks WHERE task_id = ?", (tid,)).fetchone()
    assert row["title"] == "Pinned Custom Thread Title"
    assert row["project_name"] == "atlas-platform"


def test_w1_hanako_sync_truncated_titles_idempotent(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    hana_home = tmp_path / ".hanako"
    sess_dir = hana_home / "sessions"
    sess_dir.mkdir(parents=True)
    long_json_prompt = json.dumps(
        {
            "task": "Automated reconciliation of Q4 multi-currency holdings and bridge dispatch verification for analytics suite"
        }
    )
    sess_jsonl = sess_dir / "sess-hanako-01.jsonl"
    sess_jsonl.write_text(
        json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": long_json_prompt}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    manifest_db = hana_home / "session-manifest.db"
    with sqlite3.connect(str(manifest_db)) as conn:
        conn.execute(
            """
            CREATE TABLE session_manifests (
                session_id TEXT PRIMARY KEY,
                owner_agent_id TEXT,
                kind TEXT,
                lifecycle TEXT,
                current_locator_path TEXT,
                parent_session_id TEXT,
                scheduled_job_id TEXT,
                provenance_json TEXT,
                created_at TEXT,
                updated_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO session_manifests(
                session_id, owner_agent_id, kind, lifecycle, current_locator_path,
                parent_session_id, scheduled_job_id, provenance_json, created_at, updated_at
            ) VALUES ('sess-hanako-01', 'hanako', 'chat', 'active', ?, NULL, NULL, '{}', '2026-12-23T09:00:00Z', '2026-12-23T09:05:00Z')
            """,
            (str(sess_jsonl),),
        )
        conn.commit()

    db.ingest_batch(
        IngestBatchRequest(
            tasks=[
                TaskUpsert(
                    task_id="hanako:sess-hanako-01",
                    agent_id="hanako",
                    title='{"task":"Automated reconciliation of Q4 multi-currency holdings and ...',
                    status="completed",
                    project_name="未归类工作区",
                    started_at="2026-12-23T09:00:00Z",
                    last_active_at="2026-12-23T09:05:00Z",
                )
            ]
        )
    )

    adapter = HanakoAdapter(hana_home=hana_home)
    repaired_1 = adapter.sync_truncated_titles(db)
    assert repaired_1 == 1
    with db.read_conn() as conn:
        row = conn.execute("SELECT title FROM tasks WHERE task_id = 'hanako:sess-hanako-01'").fetchone()
    assert row["title"].startswith("Automated reconciliation of Q4 multi-currency holdings")
    assert "bridge dispatch verification for analytics suite" in row["title"]
    assert not row["title"].startswith("{")

    # Idempotent: second call does zero work
    repaired_2 = adapter.sync_truncated_titles(db)
    assert repaired_2 == 0


def test_w1_bundle_backfill_expands_children_and_respects_exclusions(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    agg = UsageAggregator(db)
    db.replace_agent_historical_backfills(
        "codex",
        [
            {
                "task_id": "codex:bf-parent",
                "agent_id": "codex",
                "raw_tokens_used": 100_000,
                "effective_tokens": 100_000,
                "model_canonical": "gpt-6.2-astra",
                "estimated_cost_usd": 1.2,
                "title": "Atlas Ledger Main Sprint",
                "project_name": "atlas-ledger",
                "parent_task_id": None,
                "created_at": "2026-11-15T01:00:00Z",
                "updated_at": "2026-11-15T02:00:00Z",
                "local_date": "2026-11-15",
            },
            {
                "task_id": "codex:bf-child-keep",
                "agent_id": "codex",
                "raw_tokens_used": 50_000,
                "effective_tokens": 50_000,
                "model_canonical": "gpt-6.2-astra",
                "estimated_cost_usd": 0.6,
                "title": "Neutral worker subtask",
                "project_name": "未归类工作区",
                "parent_task_id": "codex:bf-parent",
                "created_at": "2026-11-15T01:10:00Z",
                "updated_at": "2026-11-15T01:50:00Z",
                "local_date": "2026-11-15",
            },
            {
                "task_id": "codex:bf-child-excluded",
                "agent_id": "codex",
                "raw_tokens_used": 80_000,
                "effective_tokens": 80_000,
                "model_canonical": "gpt-6.2-astra",
                "estimated_cost_usd": 0.9,
                "title": "Excluded child subtask",
                "project_name": "未归类工作区",
                "parent_task_id": "codex:bf-parent",
                "created_at": "2026-11-15T01:15:00Z",
                "updated_at": "2026-11-15T01:40:00Z",
                "local_date": "2026-11-15",
            },
        ],
    )

    res = agg.analyze_task_bundle(
        keyword_query="Atlas Ledger",
        exclude_task_ids=["codex:bf-child-excluded"],
        include_children=True,
        include_historical_backfill=True,
    )
    bf_ids = {it["task_id"] for it in res["backfill_tasks"]}
    assert bf_ids == {"codex:bf-parent", "codex:bf-child-keep"}
    assert res["backfill_summary"]["effective_tokens"] == 150_000

    res_no_children = agg.analyze_task_bundle(
        keyword_query="Atlas Ledger",
        include_children=False,
        include_historical_backfill=True,
    )
    assert {it["task_id"] for it in res_no_children["backfill_tasks"]} == {"codex:bf-parent"}


def test_w2_skydive_observer_isolated_quota_delta_and_api(tmp_path: Path, monkeypatch) -> None:
    codex_home = tmp_path / ".codex"
    sd_dir = codex_home / "skydive" / "scope-abc12345"
    sd_dir.mkdir(parents=True)
    sd_db = sd_dir / "primary.sqlite3"

    # Build synthetic Skydive DB with plaintext tasks.record and encrypted history_items payload
    t_start = int(datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc).timestamp())
    t_mid = int(datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc).timestamp())
    t_end = int(datetime(2026, 12, 23, 16, 30, tzinfo=timezone.utc).timestamp())
    with sqlite3.connect(str(sd_db)) as conn:
        conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, record BLOB, wire_bytes INTEGER)")
        conn.execute(
            "CREATE TABLE history_items (id INTEGER PRIMARY KEY, kind TEXT, created INTEGER, record BLOB)"
        )
        conn.execute(
            "INSERT INTO tasks(id, record, wire_bytes) VALUES (?, ?, ?)",
            (
                1,
                json.dumps(
                    {
                        "title": "Atlas Portfolio Skydive Sweep",
                        "request": "Run batch evaluation on Atlas Portfolio modules",
                        "created": t_start,
                        "changed": t_end,
                    }
                ).encode("utf-8"),
                12000,
            ),
        )
        conn.execute(
            "INSERT INTO tasks(id, record, wire_bytes) VALUES (?, ?, ?)",
            (
                2,
                json.dumps(
                    {
                        "title": "Unrelated Sandbox Exploration",
                        "request": "Check sample docs",
                        "created": t_mid,
                        "changed": t_end,
                    }
                ).encode("utf-8"),
                4000,
            ),
        )
        for idx, (ts, kind) in enumerate([(t_start, "turn"), (t_mid, "tool"), (t_end, "turn")], start=1):
            # ciphertext blob must NEVER be touched or decrypted
            conn.execute(
                "INSERT INTO history_items(id, kind, created, record) VALUES (?, ?, ?, ?)",
                (idx, kind, ts, b'{"ciphertext":"SHOULD_NEVER_BE_READ"}'),
            )
        conn.commit()

    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    app = create_app(data_dir=tmp_path / "hubdata", enable_collectors=False)
    db: UsageDatabase = app.state.db
    agg: UsageAggregator = app.state.aggregator

    # Seed codex-pro monthly fee ($200/mo), non-Skydive calibration step (+10% = $200 equiv => $20/1%),
    # and Skydive window bracketing snapshots (30% -> 60%, +30pp) plus $40 concurrent Codex usage (~2pp)
    with db.write_conn() as conn:
        conn.execute(
            """
            INSERT INTO accounts(account_id, platform, display_name, plan_type, billing_mode, currency, linked_agents_json, quota_source, config_json)
            VALUES ('codex-pro', 'openai', 'Codex Pro', 'subscription', 'window_percent', 'USD', '["codex"]', 'codex_embedded', ?)
            ON CONFLICT(account_id) DO UPDATE SET config_json = excluded.config_json
            """,
            (json.dumps({"monthly_fee": 200.0, "fee_currency": "USD", "fee_configured": True}),),
        )

    db.ingest_batch(
        IngestBatchRequest(
            tasks=[
                TaskUpsert(
                    task_id="codex:cal-task",
                    agent_id="codex",
                    title="Calibration Codex Task",
                    status="completed",
                    started_at="2026-12-22T10:00:00Z",
                    last_active_at="2026-12-22T11:00:00Z",
                ),
                TaskUpsert(
                    task_id="codex:conc-task",
                    agent_id="codex",
                    title="Concurrent Codex Task",
                    status="completed",
                    started_at="2026-12-23T14:30:00Z",
                    last_active_at="2026-12-23T15:00:00Z",
                ),
            ],
            events=[
                UsageEventIn(
                    event_id="codex:cal-1",
                    agent_id="codex",
                    task_id="codex:cal-task",
                    account_id="codex-pro",
                    provider="openai-codex",
                    model_raw="gpt-6.3-astra",
                    model_canonical="gpt-6.3-astra",
                    input_uncached=5_000_000,
                    output_total=4_000_000,
                    total_tokens=9_000_000,
                    occurred_at="2026-12-22T10:30:00Z",
                ),
                UsageEventIn(
                    event_id="codex:conc-1",
                    agent_id="codex",
                    task_id="codex:conc-task",
                    account_id="codex-pro",
                    provider="openai-codex",
                    model_raw="gpt-6.3-astra",
                    model_canonical="gpt-6.3-astra",
                    input_uncached=1_000_000,
                    output_total=800_000,
                    total_tokens=1_800_000,
                    occurred_at="2026-12-23T14:45:00Z",
                ),
            ],
            quotas=[
                QuotaSnapshotIn(
                    account_id="codex-pro",
                    window_name="7d_weekly",
                    used_value=20.0,
                    limit_value=100.0,
                    remaining_value=80.0,
                    unit="percent",
                    resets_at="2026-12-28T00:00:00Z",
                    source_kind="embedded_log",
                    observed_at="2026-12-22T09:50:00Z",
                ),
                QuotaSnapshotIn(
                    account_id="codex-pro",
                    window_name="7d_weekly",
                    used_value=30.0,
                    limit_value=100.0,
                    remaining_value=70.0,
                    unit="percent",
                    resets_at="2026-12-28T00:00:00Z",
                    source_kind="embedded_log",
                    observed_at="2026-12-23T13:40:00Z",
                ),
                QuotaSnapshotIn(
                    account_id="codex-pro",
                    window_name="7d_weekly",
                    used_value=60.0,
                    limit_value=100.0,
                    remaining_value=40.0,
                    unit="percent",
                    resets_at="2026-12-28T00:00:00Z",
                    source_kind="embedded_log",
                    observed_at="2026-12-23T16:50:00Z",
                ),
            ],
        )
    )

    with db.read_conn() as conn:
        events_before = conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]

    client = TestClient(app)
    resp_sync = client.post("/api/v1/backfills/skydive/sync")
    assert resp_sync.status_code == 200
    body_sync = resp_sync.json()
    assert body_sync["ok"] is True
    assert body_sync["stats"]["written_windows"] == 1
    assert body_sync["stats"]["written_tasks"] == 2

    # Strictly zero synthetic rows written to usage_events
    with db.read_conn() as conn:
        events_after = conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
    assert events_after == events_before

    resp_get = client.get("/api/v1/backfills/skydive")
    assert resp_get.status_code == 200
    sd = resp_get.json()
    assert sd["available"] is True
    assert sd["window_count"] == 1
    assert sd["task_count"] == 2
    assert sd["history_item_count"] == 3
    win = sd["windows"][0]
    assert win["raw_delta_pct"] == 30.0
    assert win["concurrent_codex_est_pct"] == 2.0  # $40 / ($20/1%) = 2.0pp
    assert win["skydive_delta_pct"] == 28.0
    assert win["est_sub_cash_alloc_usd"] > 0
    assert win["est_equiv_usd_high"] >= win["est_equiv_usd_low"] > 0

    # Bundle analysis matches 1 of 2 tasks in the burst window => 50% proportional share
    b_res = agg.analyze_task_bundle(keyword_query="Atlas Portfolio", include_historical_backfill=True)
    sd_sum = b_res["skydive_summary"]
    assert sd_sum is not None
    assert sd_sum["matched_task_count"] == 1
    assert sd_sum["window_total_tasks"] == 2
    assert sd_sum["attributed_delta_pct"] == 14.0
    assert len(b_res["skydive_tasks"]) == 1
    assert b_res["skydive_tasks"][0]["title"] == "Atlas Portfolio Skydive Sweep"


def test_w4_bailian_oauth_relogin_diagnosis_no_retry() -> None:
    raw_err = "The previous OAuth refresh did not finish safely; sign in again. / 上次 OAuth 刷新未安全完成，请重新登录。"
    kind, msg = _summarize_bailian_error("", raw_err, 1)
    assert kind == "oauth_relogin_required"
    assert "bl login" in msg

    poller = QuotaPoller({"accounts": [{"account_id": "dashscope-token-plan", "quota_source": "bailian_token_plan_cli", "plan_type": "subscription"}]})
    calls = {"n": 0}

    def fake_once(_cmd):
        calls["n"] += 1
        return None, "oauth_relogin_required", "百炼 CLI OAuth 刷新状态失效，请在终端运行 bl login 重新登录"

    poller._find_bailian_command = lambda: ["bl"]  # type: ignore[method-assign]
    poller._run_bailian_once = fake_once  # type: ignore[method-assign]
    snaps, _status = poller._refresh_bailian_token_plan_sync("2026-12-24T00:00:00Z", "dashscope-token-plan")
    assert calls["n"] == 1  # Must NOT retry corrupted OAuth refresh state
    assert snaps and snaps[0].extra.get("error_kind") == "oauth_relogin_required"
    assert "bl login" in (snaps[0].evidence_reason or "")
