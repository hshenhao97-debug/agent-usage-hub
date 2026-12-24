"""Regression tests reproducing every P0/P1 finding from Codex Tier-1 blind audit (AUH-V200-EVAL)."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.adapters.hanako import HanakoAdapter
from backend.aggregator import UsageAggregator
from backend.app import create_app
from backend.billing import daily_subscription_fixed_micro, usd_to_micro
from backend.config import format_utc, load_config, save_config
from backend.db import UsageDatabase
from backend.models import IngestBatchRequest, QuotaSnapshotIn, UsageEventIn
from backend.pricing import PricingEngine
from backend.quota_advice import build_quota_advice
from backend.quota_evidence import evaluate_quota_snapshot
from backend.work_ledger.engine import run_work_ledger


def _iso(dt: datetime) -> str:
    return format_utc(dt)


def test_p0_1_hanako_single_subscription_never_misroutes_or_trusts_unregistered_explicit(tmp_path: Path):
    accounts = [
        {
            "account_id": "dashscope-token-plan",
            "platform": "dashscope",
            "display_name": "DashScope Token Plan",
            "plan_type": "subscription",
            "billing_mode": "budget_estimate",
            "currency": "CNY",
            "linked_agents": ["hanako"],
            "routing": {"agents": ["hanako"], "providers": ["dashscope-coding", "dashscope-token-plan"]},
        }
    ]
    db = UsageDatabase(data_dir=tmp_path, timezone_name="UTC", pricing=PricingEngine(tmp_path), accounts_cfg=accounts)
    try:
        for prov in ("deepseek", "moonshot", "openai", "unknown"):
            assert db._resolve_account_id("hanako", prov, None) == "unresolved"
        assert db._resolve_account_id("hanako", "dashscope-coding", None) == "dashscope-token-plan"
        assert db._resolve_account_id("hanako", "openai", "missing-sub") == "unresolved"
        assert db._is_subscription_account("missing-sub") is False
        assert db._is_subscription_account("dashscope-token-plan") is True
    finally:
        db.close()


def test_p0_2_hanako_reported_zero_cost_preserved_end_to_end(tmp_path: Path):
    hana_root = tmp_path / "hana_home"
    hana_root.mkdir(parents=True)
    db_file = hana_root / "usage-ledger.sqlite"
    now = datetime.now(timezone.utc) - timedelta(minutes=2)
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        CREATE TABLE usage_entries (
            entry_order INTEGER PRIMARY KEY,
            request_id TEXT,
            started_at TEXT,
            ended_at TEXT,
            status TEXT,
            provider TEXT,
            model_id TEXT,
            entry_json TEXT
        )
        """
    )
    rows = [
        (1, "req-zero-explicit", 0.0, True, 1500),
        (2, "req-zero-placeholder", 0.0, False, 1500),
        (3, "req-null", None, False, 1500),
        (4, "req-pos", 1.25, False, 1500),
    ]
    for order, rid, cost_val, explicit_rep, tot_tok in rows:
        ts = _iso(now + timedelta(seconds=order * 10))
        usage = {
            "input": {"uncachedTokens": 1000},
            "output": {"totalTokens": 500},
            "cache": {"readTokens": 0, "writeTokens": 0},
            "totalTokens": tot_tok,
        }
        if cost_val is not None:
            usage["costTotal"] = cost_val
        if explicit_rep:
            usage["costReported"] = True
        ej = json.dumps(
            {
                "requestId": rid,
                "attribution": {"agentId": "hanako", "sessionId": "sess-1"},
                "model": {"provider": "custom-zero", "modelId": "unknown-free-model"},
                "usage": usage,
                "startedAt": ts,
                "endedAt": ts,
                "status": "ok",
                "durationMs": 1200,
            }
        )
        conn.execute(
            "INSERT INTO usage_entries VALUES (?,?,?,?,?,?,?,?)",
            (order, rid, ts, ts, "ok", "custom-zero", "unknown-free-model", ej),
        )
    conn.commit()
    conn.close()

    db = UsageDatabase(data_dir=tmp_path / "hub", timezone_name="UTC", pricing=PricingEngine(tmp_path / "hub"))
    try:
        adapter = HanakoAdapter(hana_home=hana_root)
        batch = adapter.sync(db, backfill_days=30)
        by_id = {e.event_id: e for e in batch.events}
        assert by_id["hanako:req-zero-explicit"].cost_usd == 0.0
        assert by_id["hanako:req-zero-explicit"].cost_is_reported is True
        assert by_id["hanako:req-zero-placeholder"].cost_usd is None
        assert by_id["hanako:req-zero-placeholder"].cost_is_reported is False
        assert by_id["hanako:req-null"].cost_usd is None
        assert by_id["hanako:req-null"].cost_is_reported is False
        assert by_id["hanako:req-pos"].cost_usd == 1.25
        assert by_id["hanako:req-pos"].cost_is_reported is True

        db.ingest_batch(batch)

        def check_rows():
            with db.read_conn() as c:
                ev_map = {
                    r["event_id"]: dict(r)
                    for r in c.execute(
                        "SELECT event_id, reported_cost_usd, cost_usd, cost_source FROM usage_events"
                    ).fetchall()
                }
                assert ev_map["hanako:req-zero-explicit"]["reported_cost_usd"] == 0.0
                assert ev_map["hanako:req-zero-explicit"]["cost_usd"] == 0.0
                assert ev_map["hanako:req-zero-explicit"]["cost_source"] == "source_reported"
                # Unannotated Hanako placeholder 0.0 on tokens>0 stays rate-card/fallback priced (never wipes spend)
                assert ev_map["hanako:req-zero-placeholder"]["reported_cost_usd"] is None
                assert ev_map["hanako:req-zero-placeholder"]["cost_usd"] > 0.0
                assert ev_map["hanako:req-null"]["reported_cost_usd"] is None
                assert ev_map["hanako:req-null"]["cost_usd"] > 0.0
                assert ev_map["hanako:req-null"]["cost_source"] == "default_fallback"
                assert ev_map["hanako:req-pos"]["reported_cost_usd"] == 1.25
                assert ev_map["hanako:req-pos"]["cost_usd"] == 1.25
                assert ev_map["hanako:req-pos"]["cost_source"] == "source_reported"
                tdr = c.execute(
                    "SELECT SUM(source_reported_cost_usd) AS sr, SUM(fallback_cost_usd) AS fb FROM task_daily_rollup"
                ).fetchone()
                assert abs(float(tdr["sr"]) - 1.25) < 1e-9
                exp_fb = float(ev_map["hanako:req-null"]["cost_usd"]) + float(ev_map["hanako:req-zero-placeholder"]["cost_usd"])
                assert abs(float(tdr["fb"]) - exp_fb) < 1e-9

        check_rows()
        db.recompute_all_costs()
        check_rows()
    finally:
        db.close()


@pytest.mark.parametrize("plan_type", ["pro", "plus", "team", "enterprise", "max", "subscription"])
def test_p0_3_work_ledger_recognizes_all_subscription_plan_types(tmp_path: Path, plan_type: str):
    day = "2026-12-01"
    snap = {
        "snapshot_as_of_utc": "2026-12-03T23:59:59Z",
        "timezone": "UTC",
        "fx_cny": 7.25,
        "fx_aud": 1.54,
        "accounts_by_id": {
            "sub-acct": {
                "account_id": "sub-acct",
                "platform": "openai",
                "plan_type": plan_type,
                "billing_mode": "window_percent",
                "config_json": json.dumps(
                    {
                        "fee_configured": True,
                        "fee_currency": "USD",
                        "billing_periods": [{"start": "2026-12-01", "end": "2026-12-03", "total_net": 30.0, "currency": "USD"}],
                    }
                ),
            }
        },
        "tasks_by_id": {
            "codex:t1": {
                "task_id": "codex:t1",
                "agent_id": "codex",
                "title": "Sample engineering work",
                "started_at": "2026-12-01T10:00:00Z",
                "last_active_at": "2026-12-01T10:05:00Z",
            }
        },
        "events": [
            {
                "event_id": "e1",
                "task_id": "codex:t1",
                "agent_id": "codex",
                "account_id": "sub-acct",
                "occurred_at": "2026-12-01T10:01:00Z",
                "local_date": day,
                "local_hour": 10,
                "turn_index": 1,
                "input_uncached": 1000,
                "cache_read": 0,
                "cache_write": 0,
                "output_total": 500,
                "reasoning_tokens": 0,
                "total_tokens": 1500,
                "cost_usd": 12.0,
                "cost_source": "rate_card",
                "reported_cost_usd": None,
                "duration_ms": 5000,
                "pricing_tier": "subscription_equiv",
            }
        ],
        "unified_turns": {},
        "bridge_graph": {},
        "designated": [],
        "diagnostics": [],
    }
    out = run_work_ledger(tmp_path, raw_snapshot=snap, start_date="2026-12-01", end_date="2026-12-03")
    assert out["conservation"]["all_conserved"] is True
    assert out["totals"]["total_configured_cash_micro"] == 30_000_000
    assert out["totals"]["total_sub_cash_alloc_micro"] == 30_000_000


def test_p1_1_update_subscription_plans_total_net_only_change(tmp_path: Path):
    cfg = load_config(tmp_path)
    cfg["accounts"] = [
        {
            "account_id": "sub-net",
            "platform": "openai",
            "display_name": "Sub Net",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "currency": "USD",
            "monthly_fee": 10.0,
            "fee_currency": "USD",
            "fee_configured": True,
            "active_from": "2026-12-01",
            "active_to": None,
            "billing_periods": [{"start": "2026-12-01", "end": None, "total_net": 100.0, "currency": "USD"}],
        }
    ]
    save_config(cfg, tmp_path)
    app = create_app(data_dir=tmp_path, enable_collectors=False, work_ledger_sources={})
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/accounts/subscriptions",
            json={
                "plans": [
                    {
                        "account_id": "sub-net",
                        "monthly_fee": 10.0,
                        "fee_currency": "USD",
                        "fee_configured": True,
                        "active_from": "2026-12-01",
                        "active_to": None,
                        "total_net": 80.0,
                    }
                ]
            },
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
    updated = load_config(tmp_path)
    bp = updated["accounts"][0]["billing_periods"][0]
    assert bp["total_net"] == 80.0


def test_p1_2_expired_weekly_window_not_masked_by_valid_5h_window(tmp_path: Path):
    accounts = [
        {
            "account_id": "codex-sub",
            "platform": "openai",
            "display_name": "Codex Sub",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "currency": "USD",
            "linked_agents": ["codex"],
            "quota_source": "codex_embedded",
        },
        {
            "account_id": "healthy-sub",
            "platform": "google",
            "display_name": "Healthy Sub",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "currency": "USD",
            "linked_agents": ["antigravity"],
            "quota_source": "antigravity_waterline",
        },
    ]
    db = UsageDatabase(data_dir=tmp_path, timezone_name="UTC", pricing=PricingEngine(tmp_path), accounts_cfg=accounts)
    try:
        agg = UsageAggregator(db)
        now = datetime.now(timezone.utc)
        db.ingest_batch(
            IngestBatchRequest(
                quotas=[
                    QuotaSnapshotIn(
                        account_id="codex-sub",
                        window_name="7d_weekly",
                        used_value=97.0,
                        limit_value=100.0,
                        remaining_value=3.0,
                        unit="percent",
                        resets_at=_iso(now - timedelta(hours=1)),
                        source_kind="embedded_log",
                        observed_at=_iso(now - timedelta(hours=2)),
                    ),
                    QuotaSnapshotIn(
                        account_id="codex-sub",
                        window_name="5h_rolling",
                        used_value=20.0,
                        limit_value=100.0,
                        remaining_value=80.0,
                        unit="percent",
                        resets_at=_iso(now + timedelta(hours=4)),
                        source_kind="embedded_log",
                        observed_at=_iso(now),
                    ),
                    QuotaSnapshotIn(
                        account_id="healthy-sub",
                        window_name="7d_gemini",
                        used_value=25.0,
                        limit_value=100.0,
                        remaining_value=75.0,
                        unit="percent",
                        resets_at=_iso(now + timedelta(days=3)),
                        source_kind="exact_api",
                        observed_at=_iso(now),
                    ),
                ]
            )
        )
        advice = build_quota_advice(db, agg, now_utc=now)
        pools = {p["account_id"]: p for p in advice["pools"]}
        recs = {r["account_id"]: r for r in advice["recommendations"]}
        assert any(w["window_name"] == "7d_weekly" and w["evidence_state"] == "unknown" for w in pools["codex-sub"]["windows"])
        assert pools["codex-sub"]["confidence_tier"] == "unknown"
        assert pools["codex-sub"]["risk_level"] == "unknown"
        assert recs["healthy-sub"]["rank"] == 1
        assert recs["codex-sub"]["rank"] > 1
        assert "untrusted_evidence" in recs["codex-sub"]["reason_codes"]
    finally:
        db.close()


def test_p1_3_fixed_window_reset_still_enforces_cross_source_arbitration():
    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    prev_same = {
        "window_name": "7d_weekly",
        "source_kind": "embedded_log",
        "used_value": 85.0,
        "remaining_value": 15.0,
        "limit_value": 100.0,
        "unit": "percent",
        "resets_at": _iso(now - timedelta(minutes=30)),
        "observed_at": _iso(now - timedelta(hours=1)),
    }
    new_cycle_reset = _iso(now + timedelta(days=7))
    peer_official = {
        "window_name": "7d_weekly",
        "source_kind": "exact_api",
        "used_value": 78.0,
        "remaining_value": 22.0,
        "limit_value": 100.0,
        "unit": "percent",
        "resets_at": new_cycle_reset,
        "observed_at": _iso(now - timedelta(seconds=30)),
    }
    incoming_log = {
        "window_name": "7d_weekly",
        "source_kind": "embedded_log",
        "used_value": 4.0,
        "remaining_value": 96.0,
        "limit_value": 100.0,
        "unit": "percent",
        "resets_at": new_cycle_reset,
        "observed_at": _iso(now),
    }
    verdict = evaluate_quota_snapshot(incoming_log, prev_same, [peer_official], now_utc=now)
    assert verdict["evidence_state"] == "contradicted"
    assert verdict["should_publish"] is False


def test_p1_4_period_total_net_daily_micro_usd_zero_tail_drift():
    cfg = {
        "fee_configured": True,
        "fee_currency": "USD",
        "billing_periods": [{"start": "2026-12-01", "end": "2026-12-03", "total_net": 1.0, "currency": "USD"}],
    }
    today_d = date(2026, 12, 3)
    days = [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)]
    shares = [daily_subscription_fixed_micro(cfg, d, today_d) for d in days]
    assert shares == [333_334, 333_333, 333_333]
    assert sum(shares) == usd_to_micro(1.0) == 1_000_000


def test_p1_5_work_ledger_independent_l4_evidence_authorization(tmp_path: Path):
    cfg = load_config(tmp_path)
    cfg["server"]["access_token"] = "read-token-123"
    cfg["server"]["evidence_token"] = "ev-secret-456"
    save_config(cfg, tmp_path)

    app = create_app(data_dir=tmp_path, enable_collectors=False, work_ledger_sources={})
    now = datetime.now(timezone.utc) - timedelta(minutes=5)
    app.state.db.ingest_batch(
        IngestBatchRequest(
            events=[
                UsageEventIn(
                    event_id="ev-l4-1",
                    agent_id="codex",
                    task_id="codex:l4-task",
                    provider="openai-codex",
                    model_raw="gpt-6.2-astra",
                    input_uncached=500,
                    output_total=200,
                    total_tokens=700,
                    occurred_at=_iso(now),
                )
            ]
        )
    )
    with TestClient(app) as client:
        # 1. Unauthenticated -> 401
        assert client.get("/api/v1/work-ledger").status_code == 401

        # 2. Normal read token can read L1/L2 and L3 (include_evidence=false), NEVER L4!
        read_hdr = {"Authorization": "Bearer read-token-123"}
        r_list = client.get("/api/v1/work-ledger", headers=read_hdr)
        assert r_list.status_code == 200
        wid = r_list.json()["items"][0]["work_id"]
        r_l3 = client.get(f"/api/v1/work-ledger/items/{wid}?include_evidence=false", headers=read_hdr)
        assert r_l3.status_code == 200
        assert all(seg["evidence_snippet"] is None for seg in r_l3.json()["segments"])

        # Standard read token attempting include_evidence=true (even with opt-in header) -> 403 Forbidden!
        r_l4_denied = client.get(
            f"/api/v1/work-ledger/items/{wid}?include_evidence=true",
            headers={**read_hdr, "X-Work-Ledger-Evidence": "1"},
        )
        assert r_l4_denied.status_code == 403

        # 3. Dedicated evidence token grants L4 access
        r_l4_ok = client.get(
            f"/api/v1/work-ledger/items/{wid}?include_evidence=true",
            headers={**read_hdr, "X-Evidence-Token": "ev-secret-456"},
        )
        assert r_l4_ok.status_code == 200
        assert r_l4_ok.json()["segments"][0]["evidence_snippet"] is not None


def test_r2_p0_1_upgrade_replay_backfills_authoritative_reported_zero(tmp_path: Path):
    db = UsageDatabase(data_dir=tmp_path, timezone_name="UTC", pricing=PricingEngine(tmp_path))
    try:
        ts = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        # Legacy ingest without cost_is_reported -> fallback priced
        db.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="hanako:legacy-upgrade-1",
                        agent_id="hanako",
                        task_id="hanako:t1",
                        provider="custom-zero",
                        model_raw="unknown-free-model",
                        input_uncached=1000,
                        output_total=500,
                        total_tokens=1500,
                        cost_usd=0.0,
                        cost_is_reported=False,
                        occurred_at=ts,
                    )
                ]
            )
        )
        with db.read_conn() as c:
            r0 = c.execute("SELECT reported_cost_usd, cost_usd, cost_source FROM usage_events WHERE event_id='hanako:legacy-upgrade-1'").fetchone()
            assert r0["reported_cost_usd"] is None and r0["cost_usd"] > 0.0

        # Upgraded trusted replay with cost_is_reported=True backfills reported_cost_usd=0.0 and updates rollups
        db.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="hanako:legacy-upgrade-1",
                        agent_id="hanako",
                        task_id="hanako:t1",
                        provider="custom-zero",
                        model_raw="unknown-free-model",
                        input_uncached=1000,
                        output_total=500,
                        total_tokens=1500,
                        cost_usd=0.0,
                        cost_is_reported=True,
                        occurred_at=ts,
                    )
                ]
            )
        )
        for _ in range(2):
            with db.read_conn() as c:
                r1 = c.execute("SELECT reported_cost_usd, cost_usd, cost_source FROM usage_events WHERE event_id='hanako:legacy-upgrade-1'").fetchone()
                assert r1["reported_cost_usd"] == 0.0
                assert r1["cost_usd"] == 0.0
                assert r1["cost_source"] == "source_reported"
                tdr = c.execute("SELECT fallback_cost_usd, source_reported_cost_usd FROM task_daily_rollup WHERE task_id='hanako:t1'").fetchone()
                assert tdr["fallback_cost_usd"] == 0.0
                assert tdr["source_reported_cost_usd"] == 0.0
            db.recompute_all_costs()
    finally:
        db.close()


def test_r2_p1_1_archived_account_rejects_new_events_while_preserving_history(tmp_path: Path):
    old_sub = {
        "account_id": "legacy-sub",
        "platform": "openai",
        "display_name": "Legacy Sub",
        "plan_type": "subscription",
        "billing_mode": "window_percent",
        "currency": "USD",
        "linked_agents": ["hanako"],
        "routing": {"agents": ["hanako"], "providers": ["openai"]},
    }
    new_payg = {
        "account_id": "active-openai-payg",
        "platform": "openai",
        "display_name": "Active OpenAI PAYG",
        "plan_type": "payg",
        "billing_mode": "budget_estimate",
        "currency": "USD",
        "linked_agents": ["hanako"],
    }
    db = UsageDatabase(data_dir=tmp_path, timezone_name="UTC", pricing=PricingEngine(tmp_path), accounts_cfg=[old_sub])
    try:
        ts1 = _iso(datetime.now(timezone.utc) - timedelta(days=2))
        db.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="ev-hist",
                        agent_id="hanako",
                        task_id="hanako:hist",
                        account_id="legacy-sub",
                        provider="openai",
                        model_raw="gpt-6.2-astra",
                        input_uncached=1000,
                        output_total=500,
                        total_tokens=1500,
                        occurred_at=ts1,
                    )
                ]
            )
        )
        # Archive legacy-sub by removing it from active config and adding active-openai-payg
        db.sync_accounts_from_config([new_payg])
        assert db._accounts_by_id["legacy-sub"]["archived"] is True

        # New event explicitly carrying archived legacy-sub MUST NOT route to archived subscription
        ts2 = _iso(datetime.now(timezone.utc) - timedelta(minutes=1))
        db.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="ev-new",
                        agent_id="hanako",
                        task_id="hanako:new",
                        account_id="legacy-sub",
                        provider="openai",
                        model_raw="gpt-6.2-astra",
                        input_uncached=1000,
                        output_total=500,
                        total_tokens=1500,
                        cost_usd=1.0,
                        cost_is_reported=True,
                        occurred_at=ts2,
                    )
                ]
            )
        )
        db.recompute_all_costs()
        with db.read_conn() as c:
            hist_row = c.execute("SELECT account_id, pricing_tier FROM usage_events WHERE event_id='ev-hist'").fetchone()
            new_row = c.execute("SELECT account_id, pricing_tier, cost_usd FROM usage_events WHERE event_id='ev-new'").fetchone()
            assert hist_row["account_id"] == "legacy-sub"
            assert hist_row["pricing_tier"] == "subscription_equiv"
            assert new_row["account_id"] == "active-openai-payg"
            assert new_row["pricing_tier"] != "subscription_equiv"
            assert usd_to_micro(new_row["cost_usd"]) == 1_000_000
    finally:
        db.close()


def test_r2_p1_2_subscription_save_never_disables_positive_total_net_period(tmp_path: Path):
    cfg = load_config(tmp_path)
    cfg["accounts"] = [
        {
            "account_id": "net-only-sub",
            "platform": "openai",
            "display_name": "Net Only Sub",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "currency": "USD",
            "monthly_fee": 0.0,
            "fee_currency": "USD",
            "fee_configured": True,
            "active_from": "2026-12-01",
            "active_to": "2026-12-03",
            "billing_periods": [{"start": "2026-12-01", "end": "2026-12-03", "total_net": 30.0, "currency": "USD"}],
        }
    ]
    save_config(cfg, tmp_path)
    app = create_app(data_dir=tmp_path, enable_collectors=False, work_ledger_sources={})
    with TestClient(app) as client:
        # Simulate form save where monthly_fee=0 derives fee_configured=False
        resp = client.post(
            "/api/v1/accounts/subscriptions",
            json={
                "plans": [
                    {
                        "account_id": "net-only-sub",
                        "monthly_fee": 0.0,
                        "fee_currency": "USD",
                        "fee_configured": False,
                        "active_from": "2026-12-01",
                        "active_to": "2026-12-03",
                    }
                ]
            },
        )
        assert resp.status_code == 200
    updated = load_config(tmp_path)["accounts"][0]
    assert updated["fee_configured"] is True
    total_micro = sum(
        daily_subscription_fixed_micro(updated, date(2026, 12, d), date(2026, 12, 3))
        for d in (1, 2, 3)
    )
    assert total_micro == 30_000_000


def test_r2_p1_3_multi_warning_sources_contradicted_not_masked_by_suspect(tmp_path: Path):
    accounts = [
        {
            "account_id": "multi-warn",
            "platform": "openai",
            "display_name": "Multi Warn",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "currency": "USD",
            "linked_agents": ["codex"],
            "quota_source": "codex_embedded",
        },
        {
            "account_id": "clean-peer",
            "platform": "google",
            "display_name": "Clean Peer",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "currency": "USD",
            "linked_agents": ["antigravity"],
            "quota_source": "antigravity_waterline",
        },
    ]
    db = UsageDatabase(data_dir=tmp_path, timezone_name="UTC", pricing=PricingEngine(tmp_path), accounts_cfg=accounts)
    try:
        agg = UsageAggregator(db)
        now = datetime.now(timezone.utc)
        reset_at = _iso(now + timedelta(days=5))
        db.ingest_batch(
            IngestBatchRequest(
                quotas=[
                    # 1. Stable exact_api 78%
                    QuotaSnapshotIn(
                        account_id="multi-warn", window_name="7d_weekly", used_value=78.0,
                        limit_value=100.0, remaining_value=22.0, unit="percent",
                        resets_at=reset_at, source_kind="exact_api", observed_at=_iso(now - timedelta(seconds=60)),
                    ),
                    # 2. Conflicting embedded_log 4% -> contradicted
                    QuotaSnapshotIn(
                        account_id="multi-warn", window_name="7d_weekly", used_value=4.0,
                        limit_value=100.0, remaining_value=96.0, unit="percent",
                        resets_at=reset_at, source_kind="embedded_log", observed_at=_iso(now - timedelta(seconds=30)),
                    ),
                    # 3. Sudden drop on exact_api 78% -> 40% -> suspect (now [suspect, contradicted] coexist!)
                    QuotaSnapshotIn(
                        account_id="multi-warn", window_name="7d_weekly", used_value=40.0,
                        limit_value=100.0, remaining_value=60.0, unit="percent",
                        resets_at=reset_at, source_kind="exact_api", observed_at=_iso(now),
                    ),
                    QuotaSnapshotIn(
                        account_id="clean-peer", window_name="7d_gemini", used_value=25.0,
                        limit_value=100.0, remaining_value=75.0, unit="percent",
                        resets_at=reset_at, source_kind="exact_api", observed_at=_iso(now),
                    ),
                ]
            )
        )
        advice = build_quota_advice(db, agg, now_utc=now)
        pools = {p["account_id"]: p for p in advice["pools"]}
        recs = {r["account_id"]: r for r in advice["recommendations"]}
        assert pools["multi-warn"]["evidence_state"] == "contradicted"
        assert pools["multi-warn"]["confidence_tier"] == "unknown"
        assert pools["multi-warn"]["risk_level"] == "unknown"
        assert recs["clean-peer"]["rank"] == 1
        assert recs["multi-warn"]["rank"] > 1
        assert "untrusted_evidence" in recs["multi-warn"]["reason_codes"]
    finally:
        db.close()


def test_r2_p1_4_mid_month_start_unconditionally_catches_omitted_subscription_accrual(tmp_path: Path, monkeypatch):
    from backend.work_ledger import engine as wl_engine

    snap = {
        "snapshot_as_of_utc": "2026-01-21T23:59:59Z",
        "timezone": "UTC",
        "fx_cny": 7.25,
        "fx_aud": 1.54,
        "accounts_by_id": {
            "mid-sub": {
                "account_id": "mid-sub",
                "platform": "openai",
                "plan_type": "plus",
                "billing_mode": "window_percent",
                "config_json": json.dumps(
                    {
                        "fee_configured": True,
                        "fee_currency": "USD",
                        "billing_periods": [{"start": "2026-01-19", "end": "2026-01-21", "total_net": 30.0, "currency": "USD"}],
                    }
                ),
            }
        },
        "tasks_by_id": {
            "codex:mid1": {
                "task_id": "codex:mid1",
                "agent_id": "codex",
                "title": "Mid month work",
                "started_at": "2026-01-19T10:00:00Z",
                "last_active_at": "2026-01-19T10:05:00Z",
            }
        },
        "events": [
            {
                "event_id": "e-mid-1",
                "task_id": "codex:mid1",
                "agent_id": "codex",
                "account_id": "mid-sub",
                "occurred_at": "2026-01-19T10:01:00Z",
                "local_date": "2026-01-19",
                "local_hour": 10,
                "turn_index": 1,
                "input_uncached": 1000,
                "cache_read": 0,
                "cache_write": 0,
                "output_total": 500,
                "reasoning_tokens": 0,
                "total_tokens": 1500,
                "cost_usd": 10.0,
                "cost_source": "rate_card",
                "reported_cost_usd": None,
                "duration_ms": 5000,
                "pricing_tier": "subscription_equiv",
            }
        ],
        "unified_turns": {},
        "bridge_graph": {},
        "designated": [],
        "diagnostics": [],
    }
    # Normal mid-month start passes with exact $30
    out = run_work_ledger(tmp_path, raw_snapshot=snap)
    assert out["totals"]["total_configured_cash_micro"] == 30_000_000

    # Inject omitted subscription fault into _money while keeping mid-month start 2026-01-19 -> MUST raise ConservationError
    orig_money = wl_engine._money

    def omitted_sub_money(events, accounts, external, low, high, horizon, fx):
        return orig_money(events, {}, external, low, high, horizon, fx)

    monkeypatch.setattr(wl_engine, "_money", omitted_sub_money)
    with pytest.raises(wl_engine.ConservationError):
        run_work_ledger(tmp_path, raw_snapshot=snap)


def test_codex_skips_inherited_pre_start_token_count_snapshot(tmp_path: Path):
    """Forked/compacted Codex rollouts emit an inherited token_count snapshot before task_started; must not double-count."""
    from backend.adapters.codex import CodexAdapter

    codex_home = tmp_path / ".codex"
    rollout_dir = codex_home / "sessions" / "2026" / "12" / "13"
    rollout_dir.mkdir(parents=True, exist_ok=True)
    rollout = rollout_dir / "rollout-2026-12-13T15-21-24-fork-thread-1.jsonl"
    lines = [
        {"timestamp": "2026-12-13T07:21:24Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "fork-thread-1"}},
        {"timestamp": "2026-12-13T07:21:24Z", "ordinal": 1, "type": "compacted", "payload": {}},
        {
            "timestamp": "2026-12-13T07:21:24Z",
            "ordinal": 4,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 84207, "cached_input_tokens": 80000, "output_tokens": 96, "total_tokens": 84303},
                    "total_token_usage": {"input_tokens": 1100000, "output_tokens": 3904, "total_tokens": 1103904},
                },
            },
        },
        {"timestamp": "2026-12-13T07:21:25Z", "ordinal": 7, "type": "event_msg", "payload": {"type": "task_started"}},
        {
            "timestamp": "2026-12-13T07:21:30Z",
            "ordinal": 14,
            "type": "token_usage_record",
            "payload": {
                "thread_id": "fork-thread-1",
                "response_id": "resp-real-1",
                "usage": {"input_tokens": 94655, "cached_input_tokens": 90000, "output_tokens": 96, "total_tokens": 94751},
            },
        },
        {
            "timestamp": "2026-12-13T07:21:30Z",
            "ordinal": 15,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 94655, "cached_input_tokens": 90000, "output_tokens": 96, "total_tokens": 94751},
                    "total_token_usage": {"input_tokens": 1194655, "output_tokens": 4000, "total_tokens": 1198655},
                },
            },
        },
    ]
    rollout.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    data_dir = tmp_path / "data"
    db = UsageDatabase(data_dir=data_dir, timezone_name="Asia/Shanghai", pricing=PricingEngine(data_dir))
    try:
        adapter = CodexAdapter(codex_home=codex_home)
        batch = adapter.sync(db, backfill_days=7)
        assert len(batch.events) == 1
        assert batch.events[0].event_id == "codex:resp-real-1"
        assert batch.events[0].total_tokens == 94751
    finally:
        db.close()


def test_r3_p1_1_archived_account_ending_with_dash_account_survives_recompute(tmp_path: Path):
    """R3 P1-1: archived subscription account named '*-account' MUST keep historical ownership across recompute_all_costs."""
    db = UsageDatabase(data_dir=tmp_path, timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path))
    try:
        legacy_sub = {
            "account_id": "legacy-account",
            "platform": "openai",
            "display_name": "Legacy Account Sub",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "currency": "USD",
            "monthly_fee": 20.0,
            "fee_currency": "USD",
            "fee_configured": True,
            "linked_agents": ["hanako"],
            "routing": {"agents": ["hanako"], "providers": ["openai"]},
        }
        active_payg = {
            "account_id": "active-openai-payg",
            "platform": "openai",
            "display_name": "Active OpenAI PAYG",
            "plan_type": "payg",
            "billing_mode": "budget_estimate",
            "currency": "USD",
            "linked_agents": ["hanako"],
            "routing_agents": ["hanako"],
            "routing_providers": ["openai"],
        }
        db.sync_accounts_from_config([legacy_sub])
        ts1 = _iso(datetime.now(timezone.utc) - timedelta(days=2))
        db.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="ev-legacy-acct-hist",
                        agent_id="hanako",
                        task_id="hanako:hist-acct",
                        account_id="legacy-account",
                        provider="openai",
                        model_raw="gpt-6.2-astra",
                        input_uncached=1000,
                        output_total=500,
                        total_tokens=1500,
                        cost_usd=1.0,
                        cost_is_reported=True,
                        occurred_at=ts1,
                    )
                ]
            )
        )
        # Archive legacy-account and activate active-openai-payg
        db.sync_accounts_from_config([active_payg])
        assert db._accounts_by_id["legacy-account"]["archived"] is True

        ts2 = _iso(datetime.now(timezone.utc) - timedelta(minutes=2))
        db.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="ev-legacy-acct-new",
                        agent_id="hanako",
                        task_id="hanako:new-acct",
                        account_id="legacy-account",
                        provider="openai",
                        model_raw="gpt-6.2-astra",
                        input_uncached=1000,
                        output_total=500,
                        total_tokens=1500,
                        cost_usd=1.0,
                        cost_is_reported=True,
                        occurred_at=ts2,
                    )
                ]
            )
        )
        # Also insert an unregistered legacy placeholder row directly to verify placeholder migration still works
        with db.write_conn() as c:
            c.execute(
                """
                INSERT INTO usage_events(
                    event_id, agent_id, task_id, account_id, provider, model_raw, model_canonical,
                    call_category, input_uncached, cache_read, cache_write, output_total, total_tokens,
                    reasoning_tokens, status, cost_usd, cost_source, pricing_tier, occurred_at, local_date, local_hour
                ) VALUES (?, 'hanako', 'hanako:old-ph', 'ghost-account', 'openai', 'gpt-6.2-astra', 'gpt-6.2-astra',
                          'conversation', 100, 0, 0, 50, 150, 0, 'ok', 0.25, 'source_reported', 'standard', ?, '2026-12-13', 10)
                """,
                ("ev-placeholder-old", ts2),
            )

        db.recompute_all_costs()
        with db.read_conn() as c:
            r_hist = c.execute(
                "SELECT account_id, pricing_tier, cost_usd FROM usage_events WHERE event_id='ev-legacy-acct-hist'"
            ).fetchone()
            r_new = c.execute(
                "SELECT account_id, pricing_tier, cost_usd FROM usage_events WHERE event_id='ev-legacy-acct-new'"
            ).fetchone()
            r_ph = c.execute(
                "SELECT account_id FROM usage_events WHERE event_id='ev-placeholder-old'"
            ).fetchone()
            api_cash = c.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM usage_events "
                "WHERE event_id IN ('ev-legacy-acct-hist', 'ev-legacy-acct-new') AND pricing_tier != 'subscription_equiv'"
            ).fetchone()[0]
            assert r_hist["account_id"] == "legacy-account"
            assert r_hist["pricing_tier"] == "subscription_equiv"
            assert r_new["account_id"] == "active-openai-payg"
            assert r_new["pricing_tier"] != "subscription_equiv"
            assert usd_to_micro(api_cash) == 1_000_000  # Exactly $1, NOT $2
            assert r_ph["account_id"] == "active-openai-payg"
    finally:
        db.close()


def test_r3_p1_2_codex_prune_inherited_snapshot_events_is_idempotent_and_preserves_valid_tc(tmp_path: Path):
    """R3 P1-2: prune_inherited_snapshot_events deletes only verified inherited snapshots (.jsonl & .jsonl.gz) and preserves valid codex:tc:*."""
    import gzip
    from backend.adapters.codex import CodexAdapter

    codex_home = tmp_path / ".codex"
    sess_dir = codex_home / "sessions" / "2026" / "12" / "13"
    arch_dir = codex_home / "archived_sessions" / "2026" / "12" / "12"
    sess_dir.mkdir(parents=True, exist_ok=True)
    arch_dir.mkdir(parents=True, exist_ok=True)

    # 1. Plain .jsonl with inherited snapshot at ord 4 + real TUR
    plain_lines = [
        {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "fork-plain-1"}},
        {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 1, "type": "compacted", "payload": {}},
        {
            "timestamp": "2026-12-13T07:00:00Z",
            "ordinal": 4,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 14000, "cached_input_tokens": 10000, "output_tokens": 157, "total_tokens": 14157},
                    "total_token_usage": {"input_tokens": 370000, "output_tokens": 869, "total_tokens": 370869},
                },
            },
        },
        {"timestamp": "2026-12-13T07:00:01Z", "ordinal": 7, "type": "event_msg", "payload": {"type": "task_started"}},
        {
            "timestamp": "2026-12-13T07:00:05Z",
            "ordinal": 14,
            "type": "token_usage_record",
            "payload": {
                "thread_id": "fork-plain-1",
                "response_id": "resp-plain-1",
                "usage": {"input_tokens": 50000, "cached_input_tokens": 40000, "output_tokens": 200, "total_tokens": 50200},
            },
        },
    ]
    (sess_dir / "rollout-2026-12-13T15-00-00-fork-plain-1.jsonl").write_text(
        "\n".join(json.dumps(x) for x in plain_lines) + "\n", encoding="utf-8"
    )

    # 2. Compressed .jsonl.gz with inherited snapshot at ord 4
    gz_lines = [
        {"timestamp": "2026-12-12T07:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "fork-gz-1"}},
        {
            "timestamp": "2026-12-12T07:00:00Z",
            "ordinal": 4,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 20000, "cached_input_tokens": 18000, "output_tokens": 100, "total_tokens": 20100},
                    "total_token_usage": {"input_tokens": 900000, "output_tokens": 1000, "total_tokens": 901000},
                },
            },
        },
    ]
    with gzip.open(arch_dir / "rollout-2026-12-12T15-00-00-fork-gz-1.jsonl.gz", "wt", encoding="utf-8") as gz_f:
        gz_f.write("\n".join(json.dumps(x) for x in gz_lines) + "\n")

    # 3. Legitimate legacy rollout with valid codex:tc:* events (MUST NOT be deleted)
    legit_lines = [
        {"timestamp": "2026-12-13T06:00:00Z", "type": "session_meta", "payload": {"id": "legit-legacy-1"}},
        {
            "timestamp": "2026-12-13T06:00:05Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 80, "cached_input_tokens": 0, "output_tokens": 20, "total_tokens": 100},
                    "total_token_usage": {"input_tokens": 80, "output_tokens": 20, "total_tokens": 100},
                },
            },
        },
        {
            "timestamp": "2026-12-13T06:00:10Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 160, "cached_input_tokens": 0, "output_tokens": 40, "total_tokens": 200},
                    "total_token_usage": {"input_tokens": 240, "output_tokens": 60, "total_tokens": 300},
                },
            },
        },
    ]
    (sess_dir / "rollout-2026-12-13T14-00-00-legit-legacy-1.jsonl").write_text(
        "\n".join(json.dumps(x) for x in legit_lines) + "\n", encoding="utf-8"
    )

    data_dir = tmp_path / "data"
    db = UsageDatabase(data_dir=data_dir, timezone_name="Asia/Shanghai", pricing=PricingEngine(data_dir))
    try:
        # Simulate pre-fix DB containing the 2 inherited snapshots + real TUR + 2 valid legacy tc rows
        db.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="codex:tc:fork-plain-1:4",
                        agent_id="codex",
                        task_id="codex:fork-plain-1",
                        provider="openai",
                        model_raw="gpt-6.2-sol",
                        input_uncached=4000,
                        cache_read=10000,
                        output_total=157,
                        total_tokens=14157,
                        occurred_at="2026-12-13T07:00:00Z",
                    ),
                    UsageEventIn(
                        event_id="codex:resp-plain-1",
                        agent_id="codex",
                        task_id="codex:fork-plain-1",
                        provider="openai",
                        model_raw="gpt-6.2-sol",
                        input_uncached=10000,
                        cache_read=40000,
                        output_total=200,
                        total_tokens=50200,
                        occurred_at="2026-12-13T07:00:05Z",
                    ),
                    UsageEventIn(
                        event_id="codex:tc:fork-gz-1:4",
                        agent_id="codex",
                        task_id="codex:fork-gz-1",
                        provider="openai",
                        model_raw="gpt-6.2-sol",
                        input_uncached=2000,
                        cache_read=18000,
                        output_total=100,
                        total_tokens=20100,
                        occurred_at="2026-12-12T07:00:00Z",
                    ),
                    UsageEventIn(
                        event_id="codex:tc:legit-legacy-1:2",
                        agent_id="codex",
                        task_id="codex:legit-legacy-1",
                        provider="openai",
                        model_raw="gpt-6.2-sol",
                        input_uncached=80,
                        output_total=20,
                        total_tokens=100,
                        occurred_at="2026-12-13T06:00:05Z",
                    ),
                    UsageEventIn(
                        event_id="codex:tc:legit-legacy-1:3",
                        agent_id="codex",
                        task_id="codex:legit-legacy-1",
                        provider="openai",
                        model_raw="gpt-6.2-sol",
                        input_uncached=160,
                        output_total=40,
                        total_tokens=200,
                        occurred_at="2026-12-13T06:00:10Z",
                    ),
                ]
            )
        )
        adapter = CodexAdapter(codex_home=codex_home)
        r1 = adapter.prune_inherited_snapshot_events(db)
        assert r1["deleted"] == 2
        assert r1["deleted_tokens"] == 14157 + 20100
        assert r1["unreadable_archives"] == 0

        with db.read_conn() as c:
            rem_ids = {r[0] for r in c.execute("SELECT event_id FROM usage_events").fetchall()}
            assert rem_ids == {"codex:resp-plain-1", "codex:tc:legit-legacy-1:2", "codex:tc:legit-legacy-1:3"}
            rollup_tot = c.execute("SELECT COALESCE(SUM(total_tokens), 0) FROM daily_rollup").fetchone()[0]
            assert rollup_tot == 50200 + 300

        # Idempotent second run deletes nothing
        r2 = adapter.prune_inherited_snapshot_events(db)
        assert r2["deleted"] == 0
        assert r2["matched"] == 0
    finally:
        db.close()


def test_r3_p1_3_codex_incremental_sync_matches_full_sync_without_task_started(tmp_path: Path):
    """R3 P1-3: legacy rollout lacking task_started & token_usage_record MUST yield identical 300 tokens in 1-pass vs 2-pass sync."""
    from backend.adapters.codex import CodexAdapter

    line_meta = {"timestamp": "2026-12-13T07:00:00Z", "type": "session_meta", "payload": {"id": "inc-legacy-1"}}
    line_tc1 = {
        "timestamp": "2026-12-13T07:00:05Z",
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {"input_tokens": 80, "cached_input_tokens": 0, "output_tokens": 20, "total_tokens": 100},
                "total_token_usage": {"input_tokens": 80, "output_tokens": 20, "total_tokens": 100},
            },
        },
    }
    line_tc2 = {
        "timestamp": "2026-12-13T07:00:10Z",
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {"input_tokens": 160, "cached_input_tokens": 0, "output_tokens": 40, "total_tokens": 200},
                "total_token_usage": {"input_tokens": 240, "output_tokens": 60, "total_tokens": 300},
            },
        },
    }

    # Full single-pass sync
    home_full = tmp_path / "full_codex"
    dir_full = home_full / "sessions" / "2026" / "12" / "13"
    dir_full.mkdir(parents=True, exist_ok=True)
    (dir_full / "rollout-2026-12-13T15-00-00-inc-legacy-1.jsonl").write_text(
        "\n".join(json.dumps(x) for x in (line_meta, line_tc1, line_tc2)) + "\n", encoding="utf-8"
    )
    db_full = UsageDatabase(data_dir=tmp_path / "data_full", timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path / "data_full"))
    try:
        b_full = CodexAdapter(codex_home=home_full).sync(db_full, backfill_days=7)
        db_full.ingest_batch(b_full)
        with db_full.read_conn() as c:
            full_tot = c.execute("SELECT COALESCE(SUM(total_tokens), 0) FROM usage_events").fetchone()[0]
            assert full_tot == 300
    finally:
        db_full.close()

    # Incremental two-pass sync
    home_inc = tmp_path / "inc_codex"
    dir_inc = home_inc / "sessions" / "2026" / "12" / "13"
    dir_inc.mkdir(parents=True, exist_ok=True)
    rollout = dir_inc / "rollout-2026-12-13T15-00-00-inc-legacy-1.jsonl"
    rollout.write_text("\n".join(json.dumps(x) for x in (line_meta, line_tc1)) + "\n", encoding="utf-8")

    db_inc = UsageDatabase(data_dir=tmp_path / "data_inc", timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path / "data_inc"))
    try:
        adapter = CodexAdapter(codex_home=home_inc)
        b1 = adapter.sync(db_inc, backfill_days=7)
        db_inc.ingest_batch(b1)
        assert sum(e.total_tokens for e in b1.events) == 100

        # Append second turn & run incremental sync #2
        with rollout.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line_tc2) + "\n")
        b2 = adapter.sync(db_inc, backfill_days=7)
        db_inc.ingest_batch(b2)
        assert sum(e.total_tokens for e in b2.events) == 200

        with db_inc.read_conn() as c:
            inc_tot = c.execute("SELECT COALESCE(SUM(total_tokens), 0) FROM usage_events").fetchone()[0]
            assert inc_tot == full_tot == 300
    finally:
        db_inc.close()


def test_r4_p1_1_migration_target_ending_with_dash_account_succeeds(tmp_path: Path):
    """R4 P1-1: unregistered placeholder ghost-account MUST migrate to registered subscription active-openai-account."""
    db = UsageDatabase(data_dir=tmp_path, timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path))
    try:
        active_sub = {
            "account_id": "active-openai-account",
            "platform": "openai",
            "display_name": "Active OpenAI Sub Account",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "currency": "USD",
            "monthly_fee": 20.0,
            "fee_currency": "USD",
            "fee_configured": True,
            "linked_agents": ["hanako"],
            "routing": {"agents": ["hanako"], "providers": ["openai"]},
        }
        db.sync_accounts_from_config([active_sub])
        ts = _iso(datetime.now(timezone.utc) - timedelta(minutes=5))
        with db.write_conn() as c:
            c.execute(
                """
                INSERT INTO usage_events(
                    event_id, agent_id, task_id, account_id, provider, model_raw, model_canonical,
                    call_category, input_uncached, cache_read, cache_write, output_total, total_tokens,
                    reasoning_tokens, status, reported_cost_usd, cost_usd, cost_source, pricing_tier, occurred_at, local_date, local_hour
                ) VALUES (?, 'hanako', 'hanako:ghost', 'ghost-account', 'openai', 'gpt-6.2-astra', 'gpt-6.2-astra',
                          'conversation', 1000, 0, 0, 500, 1500, 0, 'ok', 1.0, 1.0, 'source_reported', 'standard', ?, '2026-12-13', 10)
                """,
                ("ev-ghost-to-dash-acct", ts),
            )
        db.recompute_all_costs()
        with db.read_conn() as c:
            row = c.execute(
                "SELECT account_id, pricing_tier, cost_usd FROM usage_events WHERE event_id='ev-ghost-to-dash-acct'"
            ).fetchone()
            api_cash = c.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM usage_events "
                "WHERE event_id='ev-ghost-to-dash-acct' AND pricing_tier != 'subscription_equiv'"
            ).fetchone()[0]
            assert row["account_id"] == "active-openai-account"
            assert row["pricing_tier"] == "subscription_equiv"
            assert usd_to_micro(api_cash) == 0
    finally:
        db.close()


def test_r4_p1_2_legacy_cursor_header_only_upgrade_skips_inherited_snapshot(tmp_path: Path):
    """R4 P1-2: legacy cursor without had_events at offset>0 after header-only read MUST still skip L4 inherited snapshot."""
    from backend.adapters.codex import CodexAdapter

    # Case A: Header-only legacy cursor (offset>0, 0 usage events, no had_events key) -> L4 inherited snapshot skipped
    home_a = tmp_path / "codex_a"
    d_a = home_a / "sessions" / "2026" / "12" / "13"
    d_a.mkdir(parents=True, exist_ok=True)
    rollout_a = d_a / "rollout-2026-12-13T15-21-24-hdr-fork-1.jsonl"
    header_lines = [
        {"timestamp": "2026-12-13T07:21:24Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "hdr-fork-1"}},
        {"timestamp": "2026-12-13T07:21:24Z", "ordinal": 1, "type": "compacted", "payload": {}},
        {"timestamp": "2026-12-13T07:21:24Z", "ordinal": 3, "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
    ]
    rollout_a.write_text("\n".join(json.dumps(x) for x in header_lines) + "\n", encoding="utf-8")
    hdr_size = rollout_a.stat().st_size

    tail_lines = [
        {
            "timestamp": "2026-12-13T07:21:24Z",
            "ordinal": 4,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 84207, "cached_input_tokens": 80000, "output_tokens": 96, "total_tokens": 84303},
                    "total_token_usage": {"input_tokens": 1100000, "output_tokens": 3904, "total_tokens": 1103904},
                },
            },
        },
        {"timestamp": "2026-12-13T07:21:25Z", "ordinal": 7, "type": "event_msg", "payload": {"type": "task_started"}},
        {
            "timestamp": "2026-12-13T07:21:30Z",
            "ordinal": 14,
            "type": "token_usage_record",
            "payload": {
                "thread_id": "hdr-fork-1",
                "response_id": "resp-hdr-1",
                "usage": {"input_tokens": 94655, "cached_input_tokens": 90000, "output_tokens": 96, "total_tokens": 94751},
            },
        },
    ]
    with rollout_a.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(x) for x in tail_lines) + "\n")

    db_a = UsageDatabase(data_dir=tmp_path / "data_a", timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path / "data_a"))
    try:
        # Inject pre-v2 cursor positioned right after header_lines, WITHOUT 'had_events' key
        ckey = f"codex:file:{str(rollout_a).lower()}"
        legacy_cursor = {
            "offset": hdr_size,
            "size": hdr_size,
            "line_no": len(header_lines),
            "mtime_ns": 0,
            "eof": True,
            "state": {
                "thread_id": "hdr-fork-1",
                "model": "gpt-6.2-sol",
                "compaction_count": 1,
                "running": False,
                "last_tur_ordinal": -999,
            },
        }
        db_a.set_cursor(ckey, json.dumps(legacy_cursor))
        batch_a = CodexAdapter(codex_home=home_a).sync(db_a, backfill_days=7)
        db_a.ingest_batch(batch_a)
        assert [e.event_id for e in batch_a.events] == ["codex:resp-hdr-1"]
        assert sum(e.total_tokens for e in batch_a.events) == 94751
    finally:
        db_a.close()

    # Case B: Legacy cursor without had_events AFTER ingesting tc1 (100 tokens) -> MUST still emit tc2 (200 tokens)
    home_b = tmp_path / "codex_b"
    d_b = home_b / "sessions" / "2026" / "12" / "13"
    d_b.mkdir(parents=True, exist_ok=True)
    rollout_b = d_b / "rollout-2026-12-13T15-00-00-leg-cur-b.jsonl"
    b_init = [
        {"timestamp": "2026-12-13T07:00:00Z", "type": "session_meta", "payload": {"id": "leg-cur-b"}},
        {
            "timestamp": "2026-12-13T07:00:05Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 80, "cached_input_tokens": 0, "output_tokens": 20, "total_tokens": 100},
                    "total_token_usage": {"input_tokens": 80, "output_tokens": 20, "total_tokens": 100},
                },
            },
        },
    ]
    rollout_b.write_text("\n".join(json.dumps(x) for x in b_init) + "\n", encoding="utf-8")
    init_size = rollout_b.stat().st_size
    b_next = {
        "timestamp": "2026-12-13T07:00:10Z",
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {"input_tokens": 160, "cached_input_tokens": 0, "output_tokens": 40, "total_tokens": 200},
                "total_token_usage": {"input_tokens": 240, "output_tokens": 60, "total_tokens": 300},
            },
        },
    }
    with rollout_b.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(b_next) + "\n")

    db_b = UsageDatabase(data_dir=tmp_path / "data_b", timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path / "data_b"))
    try:
        ckey_b = f"codex:file:{str(rollout_b).lower()}"
        db_b.set_cursor(
            ckey_b,
            json.dumps(
                {
                    "offset": init_size,
                    "size": init_size,
                    "line_no": 2,
                    "mtime_ns": 0,
                    "eof": True,
                    "state": {"thread_id": "leg-cur-b", "running": False, "last_tur_ordinal": -999},
                }
            ),
        )
        batch_b = CodexAdapter(codex_home=home_b).sync(db_b, backfill_days=7)
        assert len(batch_b.events) == 1
        assert batch_b.events[0].total_tokens == 200
    finally:
        db_b.close()


def test_r4_p1_3_prune_exact_tid_no_prefix_collision_and_retries_when_archive_missing(tmp_path: Path):
    """R4 P1-3: exact thread_id/token/timestamp matching prevents fork-thread-1 vs fork-thread-10 collision and missing archive keeps migration retryable."""
    from backend.adapters.codex import CodexAdapter
    from backend.aggregator import UsageAggregator
    from backend.collector_manager import CollectorManager
    from backend.sse import SSEBroadcaster

    # Part A: fork-thread-1 (normal 100-token event at ord 4) vs fork-thread-10 (inherited 84303 snapshot at ord 4)
    codex_home = tmp_path / ".codex"
    d_early = codex_home / "sessions" / "2026" / "12" / "01"
    d_late = codex_home / "sessions" / "2026" / "12" / "13"
    d_early.mkdir(parents=True, exist_ok=True)
    d_late.mkdir(parents=True, exist_ok=True)

    # Put fork-thread-10 in an EARLIER directory so rglob enumerates it BEFORE fork-thread-1
    lines_10 = [
        {"timestamp": "2026-12-01T07:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "fork-thread-10"}},
        {"timestamp": "2026-12-01T07:00:00Z", "ordinal": 1, "type": "compacted", "payload": {}},
        {
            "timestamp": "2026-12-01T07:00:00Z",
            "ordinal": 4,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 84207, "cached_input_tokens": 80000, "output_tokens": 96, "total_tokens": 84303},
                    "total_token_usage": {"input_tokens": 1100000, "output_tokens": 3904, "total_tokens": 1103904},
                },
            },
        },
    ]
    (d_early / "rollout-2026-12-01T15-00-00-fork-thread-10.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines_10) + "\n", encoding="utf-8"
    )
    lines_1 = [
        {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "fork-thread-1"}},
        {"timestamp": "2026-12-13T07:00:01Z", "ordinal": 1, "type": "event_msg", "payload": {"type": "task_started"}},
        {
            "timestamp": "2026-12-13T07:00:02Z",
            "ordinal": 4,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 80, "cached_input_tokens": 0, "output_tokens": 20, "total_tokens": 100},
                    "total_token_usage": {"input_tokens": 80, "output_tokens": 20, "total_tokens": 100},
                },
            },
        },
    ]
    (d_late / "rollout-2026-12-13T15-00-00-fork-thread-1.jsonl").write_text(
        "\n".join(json.dumps(x) for x in lines_1) + "\n", encoding="utf-8"
    )

    data_a = tmp_path / "data_a"
    db_a = UsageDatabase(data_dir=data_a, timezone_name="Asia/Shanghai", pricing=PricingEngine(data_a))
    try:
        db_a.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="codex:tc:fork-thread-1:4",
                        agent_id="codex",
                        task_id="codex:fork-thread-1",
                        provider="openai",
                        model_raw="gpt-6.2-sol",
                        input_uncached=80,
                        output_total=20,
                        total_tokens=100,
                        occurred_at="2026-12-13T07:00:02Z",
                    ),
                    UsageEventIn(
                        event_id="codex:tc:fork-thread-10:4",
                        agent_id="codex",
                        task_id="codex:fork-thread-10",
                        provider="openai",
                        model_raw="gpt-6.2-sol",
                        input_uncached=4207,
                        cache_read=80000,
                        output_total=96,
                        total_tokens=84303,
                        occurred_at="2026-12-01T07:00:00Z",
                    ),
                ]
            )
        )
        res_a = CodexAdapter(codex_home=codex_home).prune_inherited_snapshot_events(db_a)
        assert res_a["deleted"] == 1
        assert res_a["missing_files"] == 0
        with db_a.read_conn() as c:
            rem = [r[0] for r in c.execute("SELECT event_id FROM usage_events").fetchall()]
            assert rem == ["codex:tc:fork-thread-1:4"]
    finally:
        db_a.close()

    # Part B: Temporarily missing archive MUST NOT prematurely mark migration done; restoring archive cleans on next sync_once
    home_b = tmp_path / "codex_retry"
    arch_b = home_b / "archived_sessions" / "2026" / "12" / "13"
    arch_b.mkdir(parents=True, exist_ok=True)
    data_b = tmp_path / "data_b"
    cfg_b = load_config(data_b)
    db_b = UsageDatabase(data_dir=data_b, timezone_name="Asia/Shanghai", pricing=PricingEngine(data_b))
    try:
        db_b.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="codex:tc:delayed-fork:4",
                        agent_id="codex",
                        task_id="codex:delayed-fork",
                        provider="openai",
                        model_raw="gpt-6.2-sol",
                        input_uncached=4207,
                        cache_read=80000,
                        output_total=96,
                        total_tokens=84303,
                        occurred_at="2026-12-13T07:00:00Z",
                    )
                ]
            )
        )
        mgr = CollectorManager(db=db_b, cfg=cfg_b, broadcaster=SSEBroadcaster(), aggregator=UsageAggregator(db_b))
        mgr.adapters = [CodexAdapter(codex_home=home_b)]
        try:
            # First sync while archive file is absent -> missing_files == 1, cursor MUST NOT be 'done'
            s1 = mgr.sync_once(include_quotas=False, only_adapters={"codex"})
            assert s1["adapters"]["codex_inherited_tc_prune"]["missing_files"] == 1
            assert db_b.get_cursor("codex:migration:prune_inherited_tc_v2") != "done"

            # Restore archive file -> next sync_once prunes it and marks 'done'
            delayed_lines = [
                {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "delayed-fork"}},
                {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 1, "type": "compacted", "payload": {}},
                {
                    "timestamp": "2026-12-13T07:00:00Z",
                    "ordinal": 4,
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"input_tokens": 84207, "cached_input_tokens": 80000, "output_tokens": 96, "total_tokens": 84303},
                            "total_token_usage": {"input_tokens": 1100000, "output_tokens": 3904, "total_tokens": 1103904},
                        },
                    },
                },
            ]
            (arch_b / "rollout-2026-12-13T15-00-00-delayed-fork.jsonl").write_text(
                "\n".join(json.dumps(x) for x in delayed_lines) + "\n", encoding="utf-8"
            )
            s2 = mgr.sync_once(include_quotas=False, only_adapters={"codex"})
            assert s2["adapters"]["codex_inherited_tc_prune"]["deleted"] == 1
            assert s2["adapters"]["codex_inherited_tc_prune"]["missing_files"] == 0
            assert s2["adapters"]["codex_inherited_tc_prune"]["unresolved_candidates"] == 0
            assert db_b.get_cursor("codex:migration:prune_inherited_tc_v2") == "done"
            with db_b.read_conn() as c:
                assert c.execute("SELECT COUNT(*) FROM usage_events WHERE event_id='codex:tc:delayed-fork:4'").fetchone()[0] == 0
        finally:
            mgr.quota_poller.close()
    finally:
        db_b.close()


def test_r5_p1_1_v2_cursor_invalidates_stale_v1_done_and_retries_empty_or_header_only_archive(tmp_path: Path):
    """R5 P1-1: stale v1='done' MUST be ignored by v2 cursor, and empty or header-only archives MUST keep migration retryable."""
    from backend.adapters.codex import CodexAdapter
    from backend.aggregator import UsageAggregator
    from backend.collector_manager import CollectorManager
    from backend.sse import SSEBroadcaster

    home = tmp_path / ".codex"
    arch = home / "archived_sessions" / "2026" / "12" / "13"
    arch.mkdir(parents=True, exist_ok=True)
    rollout = arch / "rollout-2026-12-13T15-00-00-stale-v1-fork.jsonl"

    data_dir = tmp_path / "data"
    cfg = load_config(data_dir)
    db = UsageDatabase(data_dir=data_dir, timezone_name="Asia/Shanghai", pricing=PricingEngine(data_dir))
    try:
        # Simulate R4 DB where v1='done' was prematurely written while inherited snapshot remains
        db.set_cursor("codex:migration:prune_inherited_tc_v1", "done")
        db.ingest_batch(
            IngestBatchRequest(
                events=[
                    UsageEventIn(
                        event_id="codex:tc:stale-v1-fork:4",
                        agent_id="codex",
                        task_id="codex:stale-v1-fork",
                        provider="openai",
                        model_raw="gpt-6.2-sol",
                        input_uncached=4207,
                        cache_read=80000,
                        output_total=96,
                        total_tokens=84303,
                        occurred_at="2026-12-13T07:00:00Z",
                    )
                ]
            )
        )
        mgr = CollectorManager(db=db, cfg=cfg, broadcaster=SSEBroadcaster(), aggregator=UsageAggregator(db))
        mgr.adapters = [CodexAdapter(codex_home=home)]
        try:
            # 1. Empty archive -> MUST NOT mark v2 done
            rollout.write_text("", encoding="utf-8")
            s1 = mgr.sync_once(include_quotas=False, only_adapters={"codex"})
            assert s1["adapters"]["codex_inherited_tc_prune"]["unresolved_candidates"] >= 1
            assert db.get_cursor("codex:migration:prune_inherited_tc_v2") != "done"

            # 2. Header-only archive (missing ordinal 4) -> MUST NOT mark v2 done
            header_only = [
                {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "stale-v1-fork"}},
                {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 1, "type": "compacted", "payload": {}},
            ]
            rollout.write_text("\n".join(json.dumps(x) for x in header_only) + "\n", encoding="utf-8")
            s2 = mgr.sync_once(include_quotas=False, only_adapters={"codex"})
            assert s2["adapters"]["codex_inherited_tc_prune"]["unresolved_candidates"] >= 1
            assert db.get_cursor("codex:migration:prune_inherited_tc_v2") != "done"

            # 3. Full archive restored -> v2 prunes 84,303 tokens and marks v2='done'
            full_lines = header_only + [
                {
                    "timestamp": "2026-12-13T07:00:00Z",
                    "ordinal": 4,
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"input_tokens": 84207, "cached_input_tokens": 80000, "output_tokens": 96, "total_tokens": 84303},
                            "total_token_usage": {"input_tokens": 1100000, "output_tokens": 3904, "total_tokens": 1103904},
                        },
                    },
                }
            ]
            rollout.write_text("\n".join(json.dumps(x) for x in full_lines) + "\n", encoding="utf-8")
            s3 = mgr.sync_once(include_quotas=False, only_adapters={"codex"})
            assert s3["adapters"]["codex_inherited_tc_prune"]["deleted"] == 1
            assert s3["adapters"]["codex_inherited_tc_prune"]["unresolved_candidates"] == 0
            assert db.get_cursor("codex:migration:prune_inherited_tc_v2") == "done"
            with db.read_conn() as c:
                assert c.execute("SELECT COUNT(*) FROM usage_events WHERE event_id='codex:tc:stale-v1-fork:4'").fetchone()[0] == 0
        finally:
            mgr.quota_poller.close()
    finally:
        db.close()


def test_r5_p1_2_prune_requires_authoritative_tid_and_strict_utc_timestamp(tmp_path: Path):
    """R5 P1-2: destructive prune MUST refuse deletion and preserve valid 100-token event if thread metadata OR timestamp evidence is missing."""
    from backend.adapters.codex import CodexAdapter

    for case_name, lines in [
        (
            "missing_thread_meta",
            [
                {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 1, "type": "compacted", "payload": {}},
                {
                    "timestamp": "2026-12-13T07:00:02Z",
                    "ordinal": 4,
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"input_tokens": 80, "cached_input_tokens": 0, "output_tokens": 20, "total_tokens": 100},
                            "total_token_usage": {"input_tokens": 80, "output_tokens": 20, "total_tokens": 100},
                        },
                    },
                },
            ],
        ),
        (
            "missing_timestamp",
            [
                {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "safe-ev-1"}},
                {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 1, "type": "compacted", "payload": {}},
                {
                    "ordinal": 4,
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"input_tokens": 80, "cached_input_tokens": 0, "output_tokens": 20, "total_tokens": 100},
                            "total_token_usage": {"input_tokens": 80, "output_tokens": 20, "total_tokens": 100},
                        },
                    },
                },
            ],
        ),
    ]:
        home = tmp_path / f"codex_{case_name}"
        sess = home / "sessions" / "2026" / "12" / "13"
        sess.mkdir(parents=True, exist_ok=True)
        (sess / "rollout-2026-12-13T15-00-00-safe-ev-1.jsonl").write_text(
            "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8"
        )
        data = tmp_path / f"data_{case_name}"
        db = UsageDatabase(data_dir=data, timezone_name="Asia/Shanghai", pricing=PricingEngine(data))
        try:
            db.ingest_batch(
                IngestBatchRequest(
                    events=[
                        UsageEventIn(
                            event_id="codex:tc:safe-ev-1:4",
                            agent_id="codex",
                            task_id="codex:safe-ev-1",
                            provider="openai",
                            model_raw="gpt-6.2-sol",
                            input_uncached=80,
                            output_total=20,
                            total_tokens=100,
                            occurred_at="2026-12-13T07:00:02Z",
                        )
                    ]
                )
            )
            res = CodexAdapter(codex_home=home).prune_inherited_snapshot_events(db)
            assert res["deleted"] == 0, f"{case_name} must never delete without full evidence: {res}"
            assert res["unresolved_candidates"] >= 1, f"{case_name} must remain unresolved for retry: {res}"
            with db.read_conn() as c:
                tot = c.execute("SELECT COALESCE(SUM(total_tokens), 0) FROM usage_events WHERE event_id='codex:tc:safe-ev-1:4'").fetchone()[0]
                assert tot == 100
        finally:
            db.close()


def test_r6_p1_duplicate_ord_key_collision_never_splices_or_deletes_normal_event(tmp_path: Path):
    """R6 P1: when an inherited token_count (ord=4) and a later normal token_count (missing ord -> line_no=4) share ord_key '4', CollectorManager.sync_once MUST preserve the 100-token normal event & rollups."""
    from backend.adapters.codex import CodexAdapter
    from backend.aggregator import UsageAggregator
    from backend.collector_manager import CollectorManager
    from backend.sse import SSEBroadcaster

    for case_name, inherited_ts in [
        ("with_inherited_ts", "2026-12-13T07:00:00Z"),
        ("without_inherited_ts", None),
    ]:
        home = tmp_path / f"codex_{case_name}"
        sess = home / "sessions" / "2026" / "12" / "13"
        sess.mkdir(parents=True, exist_ok=True)
        inh_rec = {
            "ordinal": 4,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 84207, "cached_input_tokens": 80000, "output_tokens": 96, "total_tokens": 84303},
                    "total_token_usage": {"input_tokens": 1100000, "output_tokens": 3904, "total_tokens": 1103904},
                },
            },
        }
        if inherited_ts is not None:
            inh_rec["timestamp"] = inherited_ts
        # Exact 4-line reproduction: L1 session_meta, L2 inherited ord=4, L3 task_started, L4 normal missing ord (line_no=4)
        lines = [
            {"timestamp": "2026-12-13T07:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "ord-collide-1"}},
            inh_rec,
            {"timestamp": "2026-12-13T07:00:01Z", "ordinal": 7, "type": "event_msg", "payload": {"type": "task_started"}},
            {
                "timestamp": "2026-12-13T07:00:05Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 80, "cached_input_tokens": 0, "output_tokens": 20, "total_tokens": 100},
                        "total_token_usage": {"input_tokens": 1100080, "output_tokens": 3924, "total_tokens": 1104004},
                    },
                },
            },
        ]
        (sess / "rollout-2026-12-13T15-00-00-ord-collide-1.jsonl").write_text(
            "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8"
        )

        data = tmp_path / f"data_{case_name}"
        cfg = load_config(data)
        db = UsageDatabase(data_dir=data, timezone_name="Asia/Shanghai", pricing=PricingEngine(data))
        try:
            mgr = CollectorManager(db=db, cfg=cfg, broadcaster=SSEBroadcaster(), aggregator=UsageAggregator(db))
            mgr.adapters = [CodexAdapter(codex_home=home)]
            try:
                s1 = mgr.sync_once(include_quotas=False, only_adapters={"codex"})
                assert s1["adapters"]["codex"]["inserted_events"] == 1
                assert s1["adapters"]["codex_inherited_tc_prune"]["deleted"] == 0
                with db.read_conn() as c:
                    ev_tot = c.execute("SELECT COALESCE(SUM(total_tokens), 0) FROM usage_events WHERE task_id='codex:ord-collide-1'").fetchone()[0]
                    rollup_tot = c.execute("SELECT COALESCE(SUM(total_tokens), 0) FROM daily_rollup").fetchone()[0]
                    assert ev_tot == 100, f"{case_name} lost normal event: {ev_tot}"
                    assert rollup_tot == 100, f"{case_name} lost rollup tokens: {rollup_tot}"
            finally:
                mgr.quota_poller.close()
        finally:
            db.close()
