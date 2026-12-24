"""Regression tests for segmented historical pricing, anti-retroactive guards, Hanako OpenAI cache_write fix, and weekly pricing scanner."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.adapters.hanako import HanakoAdapter
from backend.app import create_app
from backend.config import format_utc
from backend.db import UsageDatabase
from backend.models import IngestBatchRequest, UsageEventIn
from backend.pricing import PricingEngine, validate_pricing_models
from backend.pricing_scanner import (
    build_pricing_audit,
    list_scan_reports,
    run_pricing_scan,
    validate_source_url,
)


def test_effective_periods_boundaries_isolation_and_multiplier(tmp_path: Path):
    p = PricingEngine(tmp_path)
    models = dict(p.models)
    models["segmented-model"] = {
        "currency": "CNY",
        "input": 10.0,
        "cache_read": 1.0,
        "cache_write": 12.5,
        "output": 30.0,
        "effective_periods": [
            {
                "period_id": "launch-promo",
                "effective_from": None,
                "effective_to": "2026-10-01T00:00:00Z",
                "input": 5.0,
                "cache_read": 0.5,
                "cache_write": 5.0,
                "output": 15.0,
                "off_peak": None,
            },
            {
                "period_id": "standard-with-night-40pct",
                "effective_from": "2026-10-01T00:00:00Z",
                "effective_to": "2027-01-01T00:00:00Z",
                "input": 10.0,
                "cache_read": 1.0,
                "cache_write": 12.5,
                "output": 30.0,
                "rate_rules": [
                    {"min_input": 200000, "rates": {"input": 20.0, "cache_read": 2.0, "cache_write": 25.0, "output": 60.0}}
                ],
                "off_peak": {
                    "tz": "Asia/Shanghai",
                    "start": "22:00",
                    "end": "08:00",
                    "multiplier": 0.4,
                },
            },
            {
                "period_id": "future-2027",
                "effective_from": "2027-01-01T00:00:00Z",
                "effective_to": None,
                "input": 8.0,
                "cache_read": 0.8,
                "cache_write": 8.0,
                "output": 24.0,
                "rate_rules": [],
                "off_peak": None,
            },
        ],
    }
    p.save(models)

    # Half-open boundary: 1 second before 2026-10-01T00:00:00Z stays in launch-promo (no prompt-band bleed, no off-peak)
    d_pre = p.compute_cost_detailed("segmented-model", 300_000, 0, 0, 100_000, "2026-09-30T23:59:59Z")
    assert d_pre["pricing_period_id"] == "launch-promo"
    assert d_pre["pricing_tier"] == "standard"
    assert d_pre["cost_usd"] == round((0.3 * 5.0 + 0.1 * 15.0) / 7.25, 6)

    # Exact boundary 2026-10-01T00:00:00Z (08:00 CST -> daytime standard!) enters period 2 + high band
    d_at_day = p.compute_cost_detailed("segmented-model", 300_000, 0, 0, 100_000, "2026-10-01T00:00:00Z")
    assert d_at_day["pricing_period_id"] == "standard-with-night-40pct"
    assert d_at_day["pricing_tier"] == "standard"
    assert d_at_day["cost_usd"] == round((0.3 * 20.0 + 0.1 * 60.0) / 7.25, 6)

    # Night off-peak (23:00 CST == 15:00 UTC) applies 0.4x multiplier dynamically onto high band!
    d_night = p.compute_cost_detailed("segmented-model", 300_000, 0, 0, 100_000, "2026-10-01T15:00:00Z")
    assert d_night["pricing_period_id"] == "standard-with-night-40pct"
    assert d_night["pricing_tier"] == "off_peak"
    assert d_night["cost_usd"] == round((0.3 * 20.0 + 0.1 * 60.0) * 0.4 / 7.25, 6)

    # Future period 2027-01-01T00:00:00Z disables rate_rules & off_peak cleanly
    d_fut = p.compute_cost_detailed("segmented-model", 300_000, 0, 0, 100_000, "2027-01-01T15:00:00Z")
    assert d_fut["pricing_period_id"] == "future-2027"
    assert d_fut["pricing_tier"] == "standard"
    assert d_fut["cost_usd"] == round((0.3 * 8.0 + 0.1 * 24.0) / 7.25, 6)


def test_claude_fable_5_2_split_and_validation_rejects_overlap(tmp_path: Path):
    p = PricingEngine(tmp_path)
    # Historical Fable 5 remains $10/$1/$12.5/$50; Fable 5.2 is $8/$0.20/$10/$40
    d50 = p.compute_cost_detailed("claude-fable-5", 1_000_000, 1_000_000, 0, 1_000_000, "2026-06-15T00:00:00Z")
    assert d50["cost_usd"] == 61.0
    canon, _ = p.canonicalize_model("claude-fable-5.2")
    assert canon == "claude-fable-5-2"
    d52 = p.compute_cost_detailed(canon, 1_000_000, 1_000_000, 0, 1_000_000, "2026-11-10T00:00:00Z")
    assert d52["pricing_period_id"] == "launch-2026-11"
    assert d52["cost_usd"] == 48.2

    # Overlapping effective_periods rejected
    bad = {
        "bad-model": {
            "currency": "USD",
            "input": 1.0,
            "output": 2.0,
            "effective_periods": [
                {"period_id": "a", "effective_from": "2026-01-01T00:00:00Z", "effective_to": "2026-06-02T00:00:00Z", "input": 1.0},
                {"period_id": "b", "effective_from": "2026-06-01T00:00:00Z", "effective_to": "2026-12-01T00:00:00Z", "input": 2.0},
            ],
        }
    }
    errs = validate_pricing_models(bad)
    assert any("overlapping" in e for e in errs)
    with pytest.raises(ValueError, match="overlapping"):
        p.save({**p.models, **bad})


def test_startup_anti_retroactive_guard_and_scoped_recompute(tmp_path: Path):
    db = UsageDatabase(tmp_path, timezone_name="UTC")
    db.ingest_batch(
        IngestBatchRequest(
            events=[
                UsageEventIn(
                    event_id="ev-hist",
                    agent_id="claude",
                    task_id="t1",
                    model_raw="claude-sonnet-5",
                    input_uncached=1_000_000,
                    output_total=0,
                    occurred_at="2026-10-01T00:00:00Z",
                ),
                UsageEventIn(
                    event_id="ev-recent",
                    agent_id="claude",
                    task_id="t1",
                    model_raw="claude-sonnet-5",
                    input_uncached=1_000_000,
                    output_total=0,
                    occurred_at="2026-12-10T00:00:00Z",
                ),
                UsageEventIn(
                    event_id="ev-reported",
                    agent_id="claude",
                    task_id="t1",
                    model_raw="claude-sonnet-5",
                    input_uncached=1_000_000,
                    output_total=0,
                    cost_usd=9.99,
                    cost_is_reported=True,
                    occurred_at="2026-12-10T00:05:00Z",
                ),
            ]
        )
    )
    with db.read_conn() as c:
        before = {r["event_id"]: (r["cost_usd"], r["pricing_version"]) for r in c.execute("SELECT event_id, cost_usd, pricing_version FROM usage_events")}
    assert before["ev-hist"][0] == 2.0
    assert before["ev-recent"][0] == 2.0
    assert before["ev-reported"][0] == 9.99

    # 1. Adding a future effective_from period (2027-01-01) must leave historical rows 100% untouched on restart!
    p = db.pricing
    models = dict(p.models)
    models["claude-sonnet-5"] = {
        **models["claude-sonnet-5"],
        "effective_periods": [
            {"period_id": "pre-2027", "effective_from": None, "effective_to": "2027-01-01T00:00:00Z", "input": 2.0, "cache_read": 0.2, "cache_write": 2.5, "output": 10.0},
            {"period_id": "post-2027", "effective_from": "2027-01-01T00:00:00Z", "effective_to": None, "input": 5.0, "cache_read": 0.5, "cache_write": 6.25, "output": 25.0},
        ],
    }
    p.save(models)
    db.close()

    db2 = UsageDatabase(tmp_path, timezone_name="UTC")
    assert db2.get_pricing_pending_diff() is None
    with db2.read_conn() as c:
        after_fut = {r["event_id"]: r["cost_usd"] for r in c.execute("SELECT event_id, cost_usd FROM usage_events")}
    assert after_fut == {"ev-hist": 2.0, "ev-recent": 2.0, "ev-reported": 9.99}

    # 2. Changing historical flat price on disk must NOT auto-overwrite historical DB rows on restart!
    models2 = dict(db2.pricing.models)
    models2["claude-sonnet-5"] = {"currency": "USD", "input": 6.0, "cache_read": 0.6, "cache_write": 7.5, "output": 30.0}
    db2.pricing.save(models2)
    db2.close()

    db3 = UsageDatabase(tmp_path, timezone_name="UTC")
    pending = db3.get_pricing_pending_diff()
    assert pending is not None
    assert pending["changed_events"] == 2
    assert pending["delta_usd"] == 8.0
    with db3.read_conn() as c:
        still_old = {r["event_id"]: r["cost_usd"] for r in c.execute("SELECT event_id, cost_usd FROM usage_events")}
    assert still_old == {"ev-hist": 2.0, "ev-recent": 2.0, "ev-reported": 9.99}

    # 3. Scoped recompute (start_utc=2026-12-01) updates ONLY ev-recent, never ev-hist and never ev-reported
    res = db3.recompute_costs(start_utc="2026-12-01T00:00:00Z", only_changed=True)
    assert res["updated_events"] == 1
    with db3.read_conn() as c:
        scoped = {r["event_id"]: r["cost_usd"] for r in c.execute("SELECT event_id, cost_usd FROM usage_events")}
    assert scoped == {"ev-hist": 2.0, "ev-recent": 6.0, "ev-reported": 9.99}
    db3.close()


def test_hanako_openai_cache_write_normalization_live_and_migration(tmp_path: Path):
    hana_root = tmp_path / "hana"
    hana_root.mkdir()
    ledger = hana_root / "usage-ledger.sqlite"
    now = datetime.now(timezone.utc) - timedelta(minutes=2)
    conn = sqlite3.connect(str(ledger))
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
    ts = format_utc(now)
    # 1) OpenAI Responses synthetic cw (uncached=3, cw=99997 -> 100K <= 272K band: $0.80 NOT $1.00)
    ej_openai = json.dumps({
        "requestId": "req-oai-1",
        "attribution": {"agentId": "hanako", "sessionId": "s1"},
        "model": {"provider": "openai", "modelId": "gpt-6.2-astra", "api": "openai-responses"},
        "usage": {
            "costTotal": 0,
            "input": {"totalTokens": 3, "uncachedTokens": 3},
            "cache": {"readTokens": 0, "writeTokens": 99997, "created": True, "hit": False},
            "output": {"totalTokens": 0, "reasoningTokens": 0},
            "totalTokens": 100000,
        },
        "startedAt": ts,
        "endedAt": ts,
        "status": "ok",
    })
    # 2) Moonshot Kimi cw must stay in cache_write untouched
    ej_kimi = json.dumps({
        "requestId": "req-kimi-1",
        "attribution": {"agentId": "hanako", "sessionId": "s1"},
        "model": {"provider": "moonshot", "modelId": "kimi-k3.1-pro", "api": "openai-completions"},
        "usage": {
            "costTotal": 0,
            "input": {"totalTokens": 3, "uncachedTokens": 3},
            "cache": {"readTokens": 0, "writeTokens": 999997, "created": True, "hit": False},
            "output": {"totalTokens": 0, "reasoningTokens": 0},
            "totalTokens": 1000000,
        },
        "startedAt": ts,
        "endedAt": ts,
        "status": "ok",
    })
    conn.executemany(
        "INSERT INTO usage_entries VALUES (?, ?, ?, ?, 'ok', ?, ?, ?)",
        [
            (1, "req-oai-1", ts, ts, "openai", "gpt-6.2-astra", ej_openai),
            (2, "req-kimi-1", ts, ts, "moonshot", "kimi-k3.1-pro", ej_kimi),
        ],
    )
    conn.commit()
    conn.close()

    db = UsageDatabase(tmp_path / "hub", timezone_name="UTC")
    adapter = HanakoAdapter(hana_home=hana_root)
    batch = adapter.sync(db)
    db.ingest_batch(batch)
    with db.read_conn() as c:
        rows = {r["event_id"]: dict(r) for r in c.execute("SELECT * FROM usage_events")}
    oai = rows["hanako:req-oai-1"]
    assert (oai["input_uncached"], oai["cache_write"], oai["total_tokens"], oai["context_tokens"]) == (100_000, 0, 100_000, 100_000)
    assert oai["cost_usd"] == 0.8  # 1.0x input ($0.80), NOT 1.25x cache_write ($1.00)
    kimi = rows["hanako:req-kimi-1"]
    assert (kimi["input_uncached"], kimi["cache_write"]) == (3, 999_997)

    # Also test historical DB migration repair (1M prompt -> >272K 2x band: $20 cw -> $16 input, -$4.00)
    db.ingest_batch(
        IngestBatchRequest(
            events=[
                UsageEventIn(
                    event_id="hanako:legacy-oai",
                    agent_id="hanako",
                    task_id="hanako:s2",
                    provider="openai",
                    model_raw="gpt-6.2-astra",
                    input_uncached=3,
                    cache_read=0,
                    cache_write=999_997,
                    output_total=0,
                    total_tokens=1_000_000,
                    occurred_at="2026-12-01T00:00:00Z",
                )
            ]
        )
    )
    with db.read_conn() as c:
        legacy_before = c.execute("SELECT cost_usd FROM usage_events WHERE event_id='hanako:legacy-oai'").fetchone()["cost_usd"]
    assert legacy_before == 19.999988  # 3*$16 + 999997*$20 per 1M (>272K band)
    mig = db.normalize_hanako_openai_cache_writes()
    assert mig["normalized_events"] == 1
    assert mig["delta_usd"] == -4.0
    with db.read_conn() as c:
        legacy_after = dict(c.execute("SELECT input_uncached, cache_write, cost_usd FROM usage_events WHERE event_id='hanako:legacy-oai'").fetchone())
    assert legacy_after == {"input_uncached": 1_000_000, "cache_write": 0, "cost_usd": 16.0}
    db.close()


def test_pricing_scanner_ssrf_signal_diff_and_api_endpoints(tmp_path: Path):
    # SSRF guards
    for bad_url in ("http://example.com/pricing", "https://localhost/p", "https://127.0.0.1/p", "https://192.168.1.1/p"):
        with pytest.raises(ValueError):
            validate_source_url(bad_url)
    assert validate_source_url("https://developers.openai.com/api/docs/pricing").startswith("https://")

    db = UsageDatabase(tmp_path, timezone_name="UTC")
    pricing = db.pricing
    pricing_bytes_before = pricing.pricing_path.read_bytes()

    # Check upcoming transitions from 2026-12-16 catch gemini-3.8-flash (2027-01-01) & gemini-4-* (2027-01-12)
    upcoming = pricing.list_upcoming_transitions(as_of_utc=datetime(2026, 12, 16, tzinfo=timezone.utc), lookahead_days=35)
    models_flagged = {u["model"] for u in upcoming}
    assert "gemini-3.8-flash" in models_flagged
    assert "gemini-4-carbon" in models_flagged

    # Deterministic mock fetcher: baseline -> unchanged -> cosmetic change -> real price change
    page_v1 = "<html><body><h1>OpenAI API Pricing</h1>" + ("Standard pricing details. " * 25) + "GPT-6.3 Astra input $8.00 / 1M, output $40.00 / 1M, prompt caching effective 2026-12-01.</body></html>"
    page_v2_cosmetic = page_v1 + "<footer>Updated build 9981</footer>"
    page_v3_price_drop = page_v1.replace("$8.00", "$6.00") + " Limited promo 20% off until 2027-02-01."

    r1 = run_pricing_scan(db, pricing, tmp_path, vendors=["openai"], fetcher=lambda _u, _t: (200, page_v1))
    assert r1["source_results"][0]["status"] == "first_baseline"
    assert Path(r1["report_files"]["json"]).is_file()
    assert Path(r1["report_files"]["markdown"]).is_file()

    r2 = run_pricing_scan(db, pricing, tmp_path, vendors=["openai"], fetcher=lambda _u, _t: (200, page_v1))
    assert r2["source_results"][0]["status"] == "unchanged"

    r3 = run_pricing_scan(db, pricing, tmp_path, vendors=["openai"], fetcher=lambda _u, _t: (200, page_v2_cosmetic))
    assert r3["source_results"][0]["status"] == "page_changed_signals_same"
    assert r3["summary"]["signal_changed_count"] == 0

    r4 = run_pricing_scan(db, pricing, tmp_path, vendors=["openai"], fetcher=lambda _u, _t: (200, page_v3_price_drop))
    assert r4["source_results"][0]["status"] == "signal_changed"
    assert r4["summary"]["signal_changed_count"] == 1
    assert any("$6.00" in tok for tok in r4["source_results"][0]["added_price_tokens"])
    assert any("20% off" in tok.lower() for tok in r4["source_results"][0]["added_price_tokens"])

    # Scanner MUST NEVER mutate pricing.yaml
    assert pricing.pricing_path.read_bytes() == pricing_bytes_before

    audit = build_pricing_audit(db, pricing, tmp_path)
    assert audit["validation_ok"] is True
    assert audit["summary"]["models_with_effective_periods_count"] >= 6
    assert audit["scan_status"]["stale"] is False
    assert len(list_scan_reports(tmp_path)["reports"]) >= 1
    db.close()

    # FastAPI endpoints test
    app = create_app(data_dir=tmp_path, enable_collectors=False)
    with TestClient(app) as client:
        resp_audit = client.get("/api/v1/pricing/audit")
        assert resp_audit.status_code == 200
        assert resp_audit.json()["validation_ok"] is True

        resp_scans = client.get("/api/v1/pricing/scans")
        assert resp_scans.status_code == 200
        assert resp_scans.json()["stale"] is False

        resp_recomp = client.post("/api/v1/pricing/recompute", json={"dry_run": True})
        assert resp_recomp.status_code == 200
        assert resp_recomp.json()["dry_run"] is True

        # Reject invalid overlapping periods via HTTP 400
        bad_models = dict(app.state.pricing.models)
        bad_models["overlap-bad"] = {
            "currency": "USD",
            "input": 1.0,
            "output": 2.0,
            "effective_periods": [
                {"period_id": "p1", "effective_from": "2026-01-01T00:00:00Z", "effective_to": "2026-06-02T00:00:00Z"},
                {"period_id": "p2", "effective_from": "2026-06-01T00:00:00Z", "effective_to": "2026-12-01T00:00:00Z"},
            ],
        }
        resp_bad = client.post("/api/v1/pricing", json={"models": bad_models})
        assert resp_bad.status_code == 400
