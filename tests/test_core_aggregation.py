"""Phase 1 verification suite: idempotency, 5-bucket math, cross-day split, multi-model breakdown, off-peak pricing, overhead, cache-miss alert, and API/SSE."""
from __future__ import annotations

from pathlib import Path
from fastapi.testclient import TestClient

from backend.app import create_app


def _synthetic_billing_accounts() -> dict[str, dict]:
    """Synthetic subscription periods & promo credit grants for billing unit tests."""
    return {
        "antigravity-plan": {
            "monthly_fee": 329.99,
            "fee_currency": "AUD",
            "fee_configured": True,
            "active_from": "2026-11-18",
            "active_to": None,
            "billing_periods": [
                {
                    "label": "Annual Synthetic Plan",
                    "monthly_fee": 329.99,
                    "currency": "AUD",
                    "start": "2026-11-18",
                    "end": None,
                }
            ],
        },
        "claude-sub": {
            "monthly_fee": 160.0,
            "fee_currency": "AUD",
            "fee_configured": True,
            "active_from": "2026-03-22",
            "active_to": "2026-07-20",
            "billing_periods": [
                {
                    "label": "Quarterly Synthetic Plan",
                    "total_net": 645.10,
                    "currency": "AUD",
                    "start": "2026-03-22",
                    "end": "2026-07-20",
                }
            ],
        },
        "kimi-code-sub": {
            "monthly_fee": 559.0,
            "fee_currency": "CNY",
            "fee_configured": True,
            "active_from": "2026-03-09",
            "active_to": None,
            "billing_periods": [
                {
                    "label": "Monthly Synthetic Tier",
                    "monthly_fee": 159.0,
                    "currency": "CNY",
                    "start": "2026-03-09",
                    "end": "2026-07-26",
                },
                {
                    "label": "Annual Synthetic Tier",
                    "total_net": 3650.0,
                    "currency": "CNY",
                    "start": "2026-07-27",
                    "end": "2027-07-26",
                },
            ],
        },
        "dashscope-token-plan": {
            "monthly_fee": 132.0,
            "fee_currency": "CNY",
            "fee_configured": True,
            "active_from": "2026-12-08",
            "active_to": "2027-03-07",
            "billing_periods": [
                {
                    "label": "Quarterly Token Pack",
                    "total_net": 396.0,
                    "currency": "CNY",
                    "start": "2026-12-08",
                    "end": "2027-03-07",
                }
            ],
        },
        "openai-api": {
            "billing_mode": "promo_credit",
            "quota_source": "promo_credit",
            "credit_grants": [
                {
                    "grant_id": "grant-synthetic-1",
                    "label": "Synthetic Promo Credit #1",
                    "amount_usd": 55.0,
                    "start": "2026-11-18",
                    "end": "2026-12-27",
                    "source_subscription": "codex-pro",
                },
                {
                    "grant_id": "grant-synthetic-2",
                    "label": "Synthetic Promo Credit #2",
                    "amount_usd": 200.0,
                    "start": "2026-11-27",
                    "end": "2026-12-27",
                    "source_subscription": "codex-pro",
                },
            ],
        },
    }


def _make_client(tmp_path: Path, custom_accounts: dict[str, dict] | None = None) -> TestClient:
    if custom_accounts:
        import yaml

        default_cfg = yaml.safe_load(Path("config.default.yaml").read_text(encoding="utf-8"))
        for acct in default_cfg.get("accounts", []):
            patch = custom_accounts.get(acct["account_id"])
            if patch:
                acct.update(patch)
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump(default_cfg, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
    app = create_app(data_dir=tmp_path, enable_collectors=False)
    return TestClient(app)


def test_cross_day_multi_model_idempotency_and_off_peak(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())

    # Task crosses day boundary in Asia/Shanghai (UTC+8):
    # Event 1: 2026-11-30 15:50 CST (Mon peak) -> 2026-11-30T07:50:00Z (standard rate)
    # Event 2: 2026-12-01 01:00 CST -> 2026-11-30T17:00:00Z (DeepSeek V4 off-peak!)
    # Event 3: Same task switches model to gemini-4-hydrogen + compaction overhead
    # Event 4: Subagent child task linked to parent
    payload = {
        "tasks": [
            {
                "task_id": "hanako:sess_cross_001",
                "agent_id": "hanako",
                "sub_agent_id": "hanako",
                "sub_agent_name": "Kina",
                "trigger_source": "user",
                "title": "跨夜多模型研究任务",
                "status": "running",
                "workspace_path": r"C:\work\sample-material-analysis",
                "started_at": "2026-11-30T07:50:00Z",
                "last_active_at": "2026-11-30T17:10:00Z",
            },
            {
                "task_id": "hanako:sess_sub_001",
                "agent_id": "hanako",
                "sub_agent_id": "dragonia",
                "sub_agent_name": "Dragonia",
                "trigger_source": "subagent",
                "parent_task_id": "hanako:sess_cross_001",
                "title": "子任务查专利数据",
                "status": "completed",
                "workspace_path": r"C:\work\sample-material-analysis",
                "started_at": "2026-11-30T17:02:00Z",
                "last_active_at": "2026-11-30T17:05:00Z",
            },
        ],
        "events": [
            {
                "event_id": "hanako:req_1",
                "agent_id": "hanako",
                "sub_agent_id": "hanako",
                "sub_agent_name": "Kina",
                "task_id": "hanako:sess_cross_001",
                "provider": "deepseek",
                "model_raw": "deepseek-v4-pro",
                "call_category": "conversation",
                "thinking_effort": "high",
                "input_uncached": 100000,
                "cache_read": 900000,
                "cache_write": 0,
                "output_total": 10000,
                "reasoning_tokens": 3000,
                "duration_ms": 5000,
                "duration_quality": "exact",
                "tool_calls_count": 2,
                "tool_names": ["read_file", "search_web"],
                "occurred_at": "2026-11-30T07:50:00Z",
            },
            {
                "event_id": "hanako:req_2",
                "agent_id": "hanako",
                "sub_agent_id": "hanako",
                "sub_agent_name": "Kina",
                "task_id": "hanako:sess_cross_001",
                "provider": "deepseek",
                "model_raw": "deepseek-v4-pro",
                "call_category": "conversation",
                "thinking_effort": "high",
                "input_uncached": 100000,
                "cache_read": 900000,
                "cache_write": 0,
                "output_total": 10000,
                "reasoning_tokens": 4000,
                "duration_ms": 4000,
                "duration_quality": "exact",
                "tool_calls_count": 1,
                "tool_names": ["read_file"],
                "occurred_at": "2026-11-30T17:00:00Z",  # 01:00 CST next day + off_peak!
            },
            {
                "event_id": "hanako:req_3",
                "agent_id": "hanako",
                "sub_agent_id": "hanako",
                "sub_agent_name": "Kina",
                "task_id": "hanako:sess_cross_001",
                "provider": "gemini",
                "model_raw": "gemini-4-hydrogen-tiered-high",
                "call_category": "compaction",
                "input_uncached": 50000,
                "cache_read": 150000,
                "cache_write": 0,
                "output_total": 5000,
                "duration_ms": 2500,
                "duration_quality": "exact",
                "occurred_at": "2026-11-30T17:08:00Z",  # 01:08 CST next day
            },
            {
                "event_id": "hanako:req_sub_1",
                "agent_id": "hanako",
                "sub_agent_id": "dragonia",
                "sub_agent_name": "Dragonia",
                "task_id": "hanako:sess_sub_001",
                "provider": "moonshot",
                "model_raw": "kimi-k3.1-pro",
                "call_category": "subagent",
                "input_uncached": 20000,
                "cache_read": 80000,
                "cache_write": 0,
                "output_total": 4000,
                "duration_ms": 2000,
                "duration_quality": "exact",
                "occurred_at": "2026-11-30T17:04:00Z",  # 01:04 CST next day
            },
        ],
    }

    r1 = client.post("/api/v1/ingest/batch", json=payload)
    assert r1.status_code == 200
    assert r1.json()["inserted_events"] == 4

    # Re-ingest identical payload: must be 100% idempotent (0 new inserts)
    r2 = client.post("/api/v1/ingest/batch", json=payload)
    assert r2.status_code == 200
    assert r2.json()["inserted_events"] == 0

    # Day 1 (2026-11-30 CST) must contain ONLY Event 1 (1,010,000 tokens)
    ov_day1 = client.get("/api/v1/overview?start_date=2026-11-30&end_date=2026-11-30").json()
    assert ov_day1["kpi"]["total_tokens"] == 1_010_000
    assert ov_day1["kpi"]["cache_hit_rate"] == 90.0
    assert ov_day1["kpi"]["overhead_tokens"] == 0

    # Day 2 (2026-12-01 CST) must contain Events 2 + 3 + 4 = 1,010,000 + 205,000 + 104,000 = 1,319,000
    ov_day2 = client.get("/api/v1/overview?start_date=2026-12-01&end_date=2026-12-01").json()
    assert ov_day2["kpi"]["total_tokens"] == 1_319_000
    # Overhead on Day 2 = Event 3 (compaction 205k) + Event 4 (subagent 104k) = 309,000
    assert ov_day2["kpi"]["overhead_tokens"] == 309_000

    # Check off-peak pricing: Event 2 cost should be exact half of Event 1 cost (DeepSeek 50% off-peak)
    detail = client.get("/api/v1/tasks/hanako:sess_cross_001?include_children=true").json()
    turns_by_id = {t["event_id"]: t for t in detail["turns"]}
    assert turns_by_id["hanako:req_1"]["pricing_tier"] == "standard"
    assert turns_by_id["hanako:req_2"]["pricing_tier"] == "off_peak"
    assert abs(turns_by_id["hanako:req_2"]["cost_usd"] * 2 - turns_by_id["hanako:req_1"]["cost_usd"]) < 1e-4

    # Check multi-model breakdown on parent task (with subagent folded in): 3 distinct models + exact sum
    models_map = {m["model"]: m for m in detail["model_breakdown"]}
    assert set(models_map.keys()) == {"deepseek-v4-pro", "gemini-4-hydrogen", "kimi-k3.1-pro"}
    assert models_map["deepseek-v4-pro"]["total_tokens"] == 2_020_000
    assert models_map["gemini-4-hydrogen"]["total_tokens"] == 205_000
    assert models_map["kimi-k3.1-pro"]["total_tokens"] == 104_000
    assert detail["totals"]["total_tokens"] == 2_329_000
    assert detail["top_tools"][0] == {"name": "read_file", "count": 2}
    # Compaction flag present in context_growth
    assert any(pt["is_compaction"] for pt in detail["context_growth"])

    # Check tasks collapse_subagents=True folds child into parent
    tasks_resp = client.get("/api/v1/tasks?start_date=2026-11-30&end_date=2026-12-01&collapse_subagents=true").json()
    assert tasks_resp["total_count"] == 1
    assert tasks_resp["tasks"][0]["child_count"] == 1
    assert tasks_resp["tasks"][0]["total_tokens"] == 2_329_000

    # Check Projects dimension
    proj_resp = client.get("/api/v1/projects?start_date=2026-11-30&end_date=2026-12-01").json()
    assert proj_resp["projects"][0]["project_name"] == "sample-material-analysis"
    assert proj_resp["projects"][0]["total_tokens"] == 2_329_000


def test_cache_miss_alert_and_quota_calibration(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    events = []
    for i in range(4):
        events.append(
            {
                "event_id": f"codex:resp_{i}",
                "agent_id": "codex",
                "task_id": "codex:thread_bad_cache",
                "provider": "openai",
                "model_raw": "gpt-6.2-sol",
                "input_uncached": 35000,
                "cache_read": 0,
                "output_total": 500,
                "occurred_at": f"2026-12-01T02:0{i}:00Z",
            }
        )
    client.post("/api/v1/ingest/batch", json={"events": events})
    ov = client.get("/api/v1/overview?start_date=2026-12-01&end_date=2026-12-01").json()
    assert len(ov["cache_miss_alerts"]) == 1
    assert ov["cache_miss_alerts"][0]["consecutive_zero_cache_turns"] == 4

    # Test CLI /usage text calibration for Antigravity
    cal = client.post(
        "/api/v1/quotas/calibrate",
        json={
            "account_id": "antigravity-plan",
            "window_name": "5h_rolling",
            "raw_usage_text": "Antigravity 5h quota: 62.5% remaining",
        },
    )
    assert cal.status_code == 200
    quotas = client.get("/api/v1/quotas?start_date=2026-12-01&end_date=2026-12-01").json()["quotas"]
    ag_q = next(q for q in quotas if q["account_id"] == "antigravity-plan")
    w5 = next(w for w in ag_q["windows"] if w["window_name"] == "5h_rolling")
    assert w5["used_value"] == 37.5
    assert w5["remaining_value"] == 62.5
    assert w5["source_kind"] == "cli_calibrated"

    # CSV export sanity
    csv_r = client.get("/api/v1/export/csv?start_date=2026-12-01&end_date=2026-12-01")
    assert csv_r.status_code == 200
    assert "gpt-6.2-sol" in csv_r.text

    # Diagnostics & All-time range sanity
    diag = client.get("/api/v1/diagnostics?start_date=all&end_date=all").json()
    assert 0 <= diag["health_score"] <= 100
    assert len(diag["radar_scores"]) == 4
    assert any(f["id"] == "cache_drift" and f["severity"] in ("warning", "critical") for f in diag["findings"])
    ov_all = client.get("/api/v1/overview?start_date=all&end_date=all").json()
    assert ov_all["all_time"]["earliest_date"] == "2026-12-01"
    assert "diagnostics_summary" in ov_all
    assert "cumulative_tokens" in ov_all["timeseries"]


def test_uncalibrated_antigravity_claude_dedup_and_three_tier_cost(tmp_path: Path):
    import json
    from datetime import datetime, timedelta, timezone
    from backend.adapters.claude import ClaudeAdapter

    client = _make_client(tmp_path, _synthetic_billing_accounts())

    # 1. Antigravity uncalibrated window must NOT fabricate fake 1B token caps or percentage bars
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    client.post(
        "/api/v1/ingest/batch",
        json={
            "events": [
                {
                    "event_id": "ag:e1",
                    "agent_id": "antigravity",
                    "task_id": "antigravity:conv1",
                    "provider": "google",
                    "model_raw": "gemini-4-neon-high",
                    "input_uncached": 500_000,
                    "cache_read": 4_500_000,
                    "output_total": 100_000,
                    "occurred_at": now_iso,
                },
                {
                    "event_id": "ag:e2",
                    "agent_id": "antigravity",
                    "task_id": "antigravity:conv1",
                    "provider": "anthropic",
                    "model_raw": "claude-opus-5-5-high",
                    "input_uncached": 100_000,
                    "cache_read": 900_000,
                    "output_total": 20_000,
                    "occurred_at": now_iso,
                },
            ]
        },
    )
    quotas = client.get("/api/v1/quotas?start_date=all&end_date=all").json()["quotas"]
    ag_q = next(q for q in quotas if q["account_id"] == "antigravity-plan")
    w7g = next(w for w in ag_q["windows"] if w["window_name"] == "7d_gemini")
    w7c = next(w for w in ag_q["windows"] if w["window_name"] == "7d_claude")
    assert w7g["limit_value"] is None and w7g["used_percent"] is None
    assert w7g["used_value"] == 5_100_000
    assert w7g["extra"]["effective_tokens"] == 600_000
    assert w7g["extra"]["cache_hit_rate"] == 90.0
    assert w7c["limit_value"] is None and w7c["used_value"] == 1_020_000
    assert w7c["extra"]["requests_7d"] == 1

    # Calibrating Gemini weekly % must preserve Claude pool window independently
    cal_g = client.post(
        "/api/v1/quotas/calibrate",
        json={"account_id": "antigravity-plan", "window_name": "7d_gemini", "remaining_percent": 65.0},
    )
    assert cal_g.status_code == 200
    q_cal = next(
        q for q in client.get("/api/v1/quotas?start_date=all&end_date=all").json()["quotas"] if q["account_id"] == "antigravity-plan"
    )
    w7g_cal = next(w for w in q_cal["windows"] if w["window_name"] == "7d_gemini")
    w7c_still = next(w for w in q_cal["windows"] if w["window_name"] == "7d_claude")
    assert w7g_cal["source_kind"] == "cli_calibrated" and w7g_cal["remaining_value"] == 65.0
    assert w7g_cal["extra"]["tokens_7d"] == 5_100_000
    assert w7c_still["source_kind"] == "local_estimate" and w7c_still["used_value"] == 1_020_000

    # Expired manual calibration must revert to uncalibrated live stats
    past_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    client.post(
        "/api/v1/quotas/calibrate",
        json={
            "account_id": "antigravity-plan",
            "window_name": "7d_gemini",
            "used_percent": 80.0,
            "resets_at": past_iso,
        },
    )
    quotas_after = client.get("/api/v1/quotas?start_date=all&end_date=all").json()["quotas"]
    ag_q2 = next(q for q in quotas_after if q["account_id"] == "antigravity-plan")
    assert all(w["source_kind"] == "local_estimate" and w["limit_value"] is None for w in ag_q2["windows"])

    # 2. ClaudeAdapter streaming requestId deduplication + subagent linking + <synthetic> skip
    fake_claude = tmp_path / "fake_claude"
    sess_dir = fake_claude / "projects" / "C--Users-test-Desktop"
    sub_dir = sess_dir / "sess-abc" / "subagents"
    sub_dir.mkdir(parents=True)

    main_lines = [
        {"type": "ai-title", "aiTitle": "Claude 历史对账测试", "sessionId": "sess-abc"},
        {
            "type": "assistant",
            "sessionId": "sess-abc",
            "cwd": r"C:\Users\test\Desktop",
            "timestamp": "2026-06-15T10:00:01Z",
            "requestId": "req_dup_1",
            "message": {
                "model": "claude-opus-4-8",
                "stop_reason": None,
                "content": [{"type": "tool_use", "name": "Read"}],
                "usage": {"input_tokens": 1000, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 500, "output_tokens": 50},
            },
        },
        {
            "type": "assistant",
            "sessionId": "sess-abc",
            "cwd": r"C:\Users\test\Desktop",
            "timestamp": "2026-06-15T10:00:03Z",
            "requestId": "req_dup_1",
            "message": {
                "model": "claude-opus-4-8",
                "stop_reason": "end_turn",
                "content": [{"type": "tool_use", "name": "Edit"}],
                "usage": {"input_tokens": 1000, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 500, "output_tokens": 400},
            },
        },
        {
            "type": "assistant",
            "sessionId": "sess-abc",
            "timestamp": "2026-06-15T10:00:04Z",
            "requestId": "req_syn",
            "message": {"model": "<synthetic>", "usage": {"input_tokens": 0, "output_tokens": 0}},
        },
    ]
    (sess_dir / "sess-abc.jsonl").write_text("\n".join(json.dumps(x) for x in main_lines) + "\n", encoding="utf-8")

    sub_lines = [
        {
            "type": "assistant",
            "sessionId": "sess-abc",
            "agentId": "sub123",
            "isSidechain": True,
            "cwd": r"C:\Users\test\Desktop",
            "timestamp": "2026-06-15T10:01:00Z",
            "requestId": "req_sub_1",
            "message": {
                "model": "claude-sonnet-5",
                "stop_reason": "end_turn",
                "content": [],
                "usage": {"input_tokens": 200, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 0, "output_tokens": 100},
            },
        }
    ]
    (sub_dir / "agent-sub123.jsonl").write_text("\n".join(json.dumps(x) for x in sub_lines) + "\n", encoding="utf-8")

    adapter = ClaudeAdapter(claude_dir=fake_claude)
    batch = adapter.sync(client.app.state.db, backfill_days=7)
    assert len(batch.events) == 2
    ev_main = next(e for e in batch.events if e.event_id == "claude:req_dup_1")
    assert ev_main.output_total == 400
    assert ev_main.total_tokens == 10_900
    assert set(ev_main.tool_names) == {"Read", "Edit"}
    client.app.state.db.ingest_batch(batch)

    # Verify subagent folds into parent Claude task
    t_list = client.get("/api/v1/tasks?start_date=2026-06-15&end_date=2026-06-15&agent=claude").json()
    assert t_list["total_count"] == 1
    assert t_list["tasks"][0]["title"] == "Claude 历史对账测试"
    assert t_list["tasks"][0]["child_count"] == 1
    assert t_list["tasks"][0]["total_tokens"] == 12_000
    assert t_list["tasks"][0]["billing_type"] == "subscription"

    # 3. Verify 3-tier cost analysis & subscription update API
    qc = client.get("/api/v1/quotas?start_date=2026-06-01&end_date=2026-06-30").json()
    ca = qc["cost_analysis"]
    claude_sub = next(s for s in ca["subscriptions"] if s["account_id"] == "claude-sub")
    # June 2026 has 30 active days inside Claude's 121-day A$645.10 net period -> ~A$159.94 / 1.54 = ~$103.86 USD
    assert 95.0 < claude_sub["period_fixed_usd"] < 115.0
    assert ca["fixed_subscription_usd"] >= claude_sub["period_fixed_usd"]

    # Verify Kimi multi-period billing: June = Monthly tier (¥159/mo), August = Annual tier (¥3,650/yr)
    kimi_jun = next(s for s in ca["subscriptions"] if s["account_id"] == "kimi-code-sub")
    assert kimi_jun["fee_configured"] is True
    assert abs(kimi_jun["period_fixed_usd"] - (159.0 / 7.25)) < 0.2
    qc_aug = client.get("/api/v1/quotas?start_date=2026-08-01&end_date=2026-08-30").json()
    kimi_aug = next(s for s in qc_aug["cost_analysis"]["subscriptions"] if s["account_id"] == "kimi-code-sub")
    # Exact 365-day annual amortization: ¥3,650 / 365 * 30 / 7.25 ≈ $41.3793 USD
    assert abs(kimi_aug["period_fixed_usd"] - ((3650.0 / 365.0 * 30.0) / 7.25)) < 0.05

    # Update single-period subscription fee via API and confirm immediate effect
    upd = client.post(
        "/api/v1/accounts/subscriptions",
        json={
            "plans": [
                {
                    "account_id": "codex-pro",
                    "monthly_fee": 200.0,
                    "fee_currency": "USD",
                    "fee_configured": True,
                    "active_from": "2026-06-01",
                    "active_to": None,
                }
            ]
        },
    )
    assert upd.status_code == 200
    qc2 = client.get("/api/v1/quotas?start_date=2026-06-01&end_date=2026-06-30").json()
    codex_sub = next(s for s in qc2["cost_analysis"]["subscriptions"] if s["account_id"] == "codex-pro")
    assert codex_sub["fee_configured"] is True
    assert abs(codex_sub["period_fixed_usd"] - 200.0) < 0.2


def test_error_events_endpoint_and_task_sorting(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    payload = {
        "tasks": [
            {
                "task_id": "antigravity:t_small",
                "agent_id": "antigravity",
                "title": "小消耗任务",
                "status": "completed",
                "started_at": "2026-12-02T01:00:00Z",
                "last_active_at": "2026-12-02T05:00:00Z",
            },
            {
                "task_id": "codex:t_big",
                "agent_id": "codex",
                "title": "大消耗任务",
                "status": "completed",
                "started_at": "2026-12-02T01:00:00Z",
                "last_active_at": "2026-12-02T02:00:00Z",
            },
            {
                "task_id": "hanako:t_mid",
                "agent_id": "hanako",
                "title": "中等消耗含异常任务",
                "status": "error",
                "started_at": "2026-12-02T01:00:00Z",
                "last_active_at": "2026-12-02T03:00:00Z",
            },
        ],
        "events": [
            {
                "event_id": "ag:e_small",
                "agent_id": "antigravity",
                "task_id": "antigravity:t_small",
                "provider": "google",
                "model_raw": "gemini-4-neon",
                "input_uncached": 1000,
                "cache_read": 9000,
                "output_total": 500,
                "status": "ok",
                "occurred_at": "2026-12-02T05:00:00Z",
            },
            {
                "event_id": "cx:e_big",
                "agent_id": "codex",
                "task_id": "codex:t_big",
                "provider": "openai",
                "model_raw": "gpt-6.2-sol",
                "input_uncached": 500_000,
                "cache_read": 1_500_000,
                "output_total": 50_000,
                "status": "ok",
                "occurred_at": "2026-12-02T02:00:00Z",
            },
            {
                "event_id": "hk:e_err1",
                "agent_id": "hanako",
                "task_id": "hanako:t_mid",
                "provider": "moonshot",
                "model_raw": "kimi-k3",
                "input_uncached": 20_000,
                "cache_read": 0,
                "output_total": 0,
                "status": "error",
                "error_message": "[memory/rolling_summary] AppError: invalid temperature: only 1 is allowed",
                "occurred_at": "2026-12-02T03:00:00Z",
            },
            {
                "event_id": "hk:e_err2",
                "agent_id": "hanako",
                "task_id": "hanako:t_mid",
                "provider": "moonshot",
                "model_raw": "kimi-k3",
                "input_uncached": 20_000,
                "cache_read": 0,
                "output_total": 0,
                "status": "error",
                "error_message": "[memory/rolling_summary] AppError: invalid temperature: only 1 is allowed",
                "occurred_at": "2026-12-02T03:01:00Z",
            },
            {
                "event_id": "ag:e_err3",
                "agent_id": "antigravity",
                "task_id": "antigravity:t_small",
                "provider": "google",
                "model_raw": "gemini-4-neon",
                "input_uncached": 5_000,
                "cache_read": 0,
                "output_total": 0,
                "status": "error",
                "error_message": "stream reading error: wsarecv forcibly closed",
                "occurred_at": "2026-12-02T05:01:00Z",
            },
        ],
    }
    r = client.post("/api/v1/ingest/batch", json=payload)
    assert r.status_code == 200
    assert r.json()["inserted_events"] == 5

    # 1. Default sort (last_active desc): antigravity:t_small (05:00) -> hanako:t_mid (03:00) -> codex:t_big (02:00)
    t_default = client.get("/api/v1/tasks?start_date=2026-12-02&end_date=2026-12-02").json()["tasks"]
    assert [t["task_id"] for t in t_default] == ["antigravity:t_small", "hanako:t_mid", "codex:t_big"]

    # 2. Sort by total_tokens desc: codex:t_big (2.05M) -> hanako:t_mid (40k) -> antigravity:t_small (15.5k)
    t_tok_desc = client.get(
        "/api/v1/tasks?start_date=2026-12-02&end_date=2026-12-02&sort_by=total_tokens&sort_dir=desc"
    ).json()["tasks"]
    assert [t["task_id"] for t in t_tok_desc] == ["codex:t_big", "hanako:t_mid", "antigravity:t_small"]

    # 3. Sort by total_tokens asc
    t_tok_asc = client.get(
        "/api/v1/tasks?start_date=2026-12-02&end_date=2026-12-02&sort_by=total_tokens&sort_dir=asc"
    ).json()["tasks"]
    assert [t["task_id"] for t in t_tok_asc] == ["antigravity:t_small", "hanako:t_mid", "codex:t_big"]

    # 4. Sort by requests desc: antigravity:t_small (2) and hanako:t_mid (2) before codex:t_big (1)
    t_req_desc = client.get(
        "/api/v1/tasks?start_date=2026-12-02&end_date=2026-12-02&sort_by=requests&sort_dir=desc"
    ).json()["tasks"]
    assert t_req_desc[-1]["task_id"] == "codex:t_big"

    # 5. /api/v1/errors returns clusters, totals, and real error messages
    err_all = client.get("/api/v1/errors?start_date=2026-12-02&end_date=2026-12-02").json()
    assert err_all["total_errors"] == 3
    assert err_all["total_wasted_tokens"] == 45_000
    assert len(err_all["summary_groups"]) == 2
    top_group = err_all["summary_groups"][0]
    assert top_group["agent_group"] == "hanako"
    assert top_group["count"] == 2
    assert "invalid temperature" in top_group["reason"]

    # Filter /api/v1/errors by agent
    err_ag = client.get("/api/v1/errors?start_date=2026-12-02&end_date=2026-12-02&agent=antigravity").json()
    assert err_ag["total_errors"] == 1
    assert "forcibly closed" in err_ag["events"][0]["error_message"]

    # 6. /api/v1/cost-breakdown separates real API spend vs subscription shadow and reconciles to the cent
    cb = client.get("/api/v1/cost-breakdown?start_date=2026-12-02&end_date=2026-12-02").json()
    api_models_sum = round(sum(m["cost_usd"] for m in cb["api_models"]), 4)
    api_tasks_sum = round(sum(t["cost_usd"] for t in cb["api_tasks"]), 4)
    assert abs(api_models_sum - cb["api_summary"]["cost_usd"]) < 1e-3
    assert abs(api_tasks_sum - cb["api_summary"]["cost_usd"]) < 1e-3
    assert abs(cb["api_summary"]["cost_usd"] - cb["cost_analysis"]["api_actual_usd"]) < 1e-3
    assert len(cb["api_tasks"]) == 1 and cb["api_tasks"][0]["task_id"] == "hanako:t_mid"
    assert len(cb["sub_tasks"]) == 2

    # 7. /api/v1/tasks?billing_type=api returns only tasks with actual API cost
    t_api_only = client.get(
        "/api/v1/tasks?start_date=2026-12-02&end_date=2026-12-02&billing_type=api&sort_by=api_cost_usd&sort_dir=desc"
    ).json()["tasks"]
    assert [t["task_id"] for t in t_api_only] == ["hanako:t_mid"]
    t_sub_only = client.get(
        "/api/v1/tasks?start_date=2026-12-02&end_date=2026-12-02&billing_type=subscription"
    ).json()["tasks"]
    assert {t["task_id"] for t in t_sub_only} == {"codex:t_big", "antigravity:t_small"}


def test_promo_credit_pool_fifo_and_overflow_split(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    # Synthetic fixture gives openai-api $55 (11-18~12-27) + $200 (11-27~12-27) = $255 promo credits linked to codex-pro
    # Event 1 (11-20): $30 -> 100% covered by grant #1 ($25 left on grant #1)
    # Event 2 (12-03): $240 -> $225 covered ($25 grant #1 + $200 grant #2), $15 overflows to independent API cash!
    # Event 3 (12-29, after expiry): $10 -> 100% independent API cash!
    # Event 4 (12-03, gemini-api): $5 -> 100% independent API cash!
    payload = {
        "tasks": [
            {"task_id": "hanako:t_c1", "agent_id": "hanako", "title": "赠金内任务", "status": "completed", "started_at": "2026-11-20T02:00:00Z", "last_active_at": "2026-11-20T02:05:00Z"},
            {"task_id": "hanako:t_c2", "agent_id": "hanako", "title": "赠金边界溢出任务", "status": "completed", "started_at": "2026-12-03T02:00:00Z", "last_active_at": "2026-12-03T02:05:00Z"},
            {"task_id": "hanako:t_c3", "agent_id": "hanako", "title": "赠金到期后独立任务", "status": "completed", "started_at": "2026-12-29T02:00:00Z", "last_active_at": "2026-12-29T02:05:00Z"},
            {"task_id": "hanako:t_gem", "agent_id": "hanako", "title": "Gemini 独立 API 任务", "status": "completed", "started_at": "2026-12-03T03:00:00Z", "last_active_at": "2026-12-03T03:05:00Z"},
        ],
        "events": [
            {"event_id": "hk:c1", "agent_id": "hanako", "task_id": "hanako:t_c1", "account_id": "openai-api", "provider": "openai", "model_raw": "gpt-6.2-astra", "input_uncached": 100000, "output_total": 5000, "cost_usd": 30.0, "occurred_at": "2026-11-20T02:00:00Z"},
            {"event_id": "hk:c2", "agent_id": "hanako", "task_id": "hanako:t_c2", "account_id": "openai-api", "provider": "openai", "model_raw": "gpt-6.2-astra", "input_uncached": 500000, "output_total": 10000, "cost_usd": 240.0, "occurred_at": "2026-12-03T02:00:00Z"},
            {"event_id": "hk:c3", "agent_id": "hanako", "task_id": "hanako:t_c3", "account_id": "openai-api", "provider": "openai", "model_raw": "gpt-6.2-sol", "input_uncached": 50000, "output_total": 2000, "cost_usd": 10.0, "occurred_at": "2026-12-29T02:00:00Z"},
            {"event_id": "hk:gem", "agent_id": "hanako", "task_id": "hanako:t_gem", "account_id": "gemini-api", "provider": "gemini", "model_raw": "gemini-4-hydrogen", "input_uncached": 50000, "output_total": 2000, "cost_usd": 5.0, "occurred_at": "2026-12-03T03:00:00Z"},
        ],
    }
    r = client.post("/api/v1/ingest/batch", json=payload)
    assert r.status_code == 200

    # On 2026-11-20: $30 is 100% credit-covered -> independent API = $0!
    cb_nov = client.get("/api/v1/cost-breakdown?start_date=2026-11-20&end_date=2026-11-20").json()
    assert abs(cb_nov["api_summary"]["cost_usd"] - 0.0) < 1e-4
    assert abs(cb_nov["credit_summary"]["cost_usd"] - 30.0) < 1e-4
    assert abs(cb_nov["cost_analysis"]["api_actual_usd"] - 0.0) < 1e-4
    assert abs(cb_nov["cost_analysis"]["api_credit_covered_usd"] - 30.0) < 1e-4

    # On 2026-12-03: $225 credit-covered, $15 OpenAI overflow + $5 Gemini = $20 independent API cash!
    cb_dec3 = client.get("/api/v1/cost-breakdown?start_date=2026-12-03&end_date=2026-12-03").json()
    assert abs(cb_dec3["credit_summary"]["cost_usd"] - 225.0) < 1e-3
    assert abs(cb_dec3["api_summary"]["cost_usd"] - 20.0) < 1e-3
    assert abs(cb_dec3["cost_analysis"]["api_actual_usd"] - 20.0) < 1e-3
    assert abs(cb_dec3["cost_analysis"]["api_credit_covered_usd"] - 225.0) < 1e-3
    # Verify codex-pro subscription shadow includes the $225 credit coverage
    codex_sub = next(s for s in cb_dec3["cost_analysis"]["subscriptions"] if s["account_id"] == "codex-pro")
    assert abs(codex_sub["period_credit_covered_usd"] - 225.0) < 1e-3

    # On 2026-12-29 (after expiry): $10 is 100% independent API cash!
    cb_post = client.get("/api/v1/cost-breakdown?start_date=2026-12-29&end_date=2026-12-29").json()
    assert abs(cb_post["credit_summary"]["cost_usd"] - 0.0) < 1e-4
    assert abs(cb_post["api_summary"]["cost_usd"] - 10.0) < 1e-4

    # Check tasks billing_type=credit filter
    t_cred = client.get("/api/v1/tasks?start_date=2026-11-20&end_date=2026-12-29&billing_type=credit").json()["tasks"]
    assert {t["task_id"] for t in t_cred} == {"hanako:t_c1", "hanako:t_c2"}
    t_api = client.get("/api/v1/tasks?start_date=2026-11-20&end_date=2026-12-29&billing_type=api").json()["tasks"]
    assert {t["task_id"] for t in t_api} == {"hanako:t_c2", "hanako:t_c3", "hanako:t_gem"}

    # Check promo_credit quota window exists on openai-api
    qs = client.get("/api/v1/quotas?start_date=2026-12-03&end_date=2026-12-03").json()["quotas"]
    oa = next(q for q in qs if q["account_id"] == "openai-api")
    pc = next(w for w in oa["windows"] if w["window_name"] == "promo_credit")
    assert pc["limit_value"] == 255.0
    assert abs(pc["used_value"] - 255.0) < 1e-3
    assert abs(pc["remaining_value"] - 0.0) < 1e-3


def test_task_bundles_crud_dedup_keywords_and_three_way_cost(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    payload = {
        "tasks": [
            {"task_id": "codex:t_notion_main", "agent_id": "codex", "title": "Docs 知识库迁移主控", "status": "completed", "started_at": "2026-12-02T01:00:00Z", "last_active_at": "2026-12-02T03:00:00Z"},
            {"task_id": "codex:t_notion_sub", "agent_id": "codex", "parent_task_id": "codex:t_notion_main", "trigger_source": "subagent", "title": "子代理检查页面", "status": "completed", "started_at": "2026-12-02T01:30:00Z", "last_active_at": "2026-12-02T02:00:00Z"},
            {"task_id": "hanako:t_notion_oa", "agent_id": "hanako", "title": "迁移协作校验（OpenAI赠金）", "status": "completed", "started_at": "2026-12-03T02:00:00Z", "last_active_at": "2026-12-03T02:30:00Z"},
            {"task_id": "hanako:t_manual_gem", "agent_id": "hanako", "title": "手工补充核对任务", "status": "completed", "started_at": "2026-12-03T04:00:00Z", "last_active_at": "2026-12-03T04:10:00Z"},
            {"task_id": "antigravity:t_unrelated", "agent_id": "antigravity", "title": "完全无关的日常对话", "status": "completed", "started_at": "2026-12-03T05:00:00Z", "last_active_at": "2026-12-03T05:10:00Z"},
        ],
        "events": [
            {"event_id": "cx:nm1", "agent_id": "codex", "task_id": "codex:t_notion_main", "account_id": "codex-pro", "provider": "openai", "model_raw": "gpt-6.2-sol", "input_uncached": 100000, "cache_read": 900000, "output_total": 10000, "cost_usd": 12.0, "occurred_at": "2026-12-02T01:00:00Z"},
            {"event_id": "cx:ns1", "agent_id": "codex", "task_id": "codex:t_notion_sub", "account_id": "codex-pro", "provider": "openai", "model_raw": "gpt-6.2-sol", "call_category": "subagent", "input_uncached": 50000, "cache_read": 150000, "output_total": 5000, "cost_usd": 3.0, "occurred_at": "2026-12-02T01:40:00Z"},
            {"event_id": "hk:noa1", "agent_id": "hanako", "task_id": "hanako:t_notion_oa", "account_id": "openai-api", "provider": "openai", "model_raw": "gpt-6.2-astra", "input_uncached": 80000, "cache_read": 20000, "output_total": 4000, "cost_usd": 6.0, "occurred_at": "2026-12-03T02:00:00Z"},
            {"event_id": "hk:mg1", "agent_id": "hanako", "task_id": "hanako:t_manual_gem", "account_id": "gemini-api", "provider": "gemini", "model_raw": "gemini-4-hydrogen", "input_uncached": 40000, "cache_read": 60000, "output_total": 2000, "cost_usd": 2.5, "occurred_at": "2026-12-03T04:00:00Z"},
            {"event_id": "ag:unr1", "agent_id": "antigravity", "task_id": "antigravity:t_unrelated", "account_id": "antigravity-plan", "provider": "google", "model_raw": "gemini-4-neon", "input_uncached": 500000, "output_total": 10000, "cost_usd": 50.0, "occurred_at": "2026-12-03T05:00:00Z"},
        ],
    }
    assert client.post("/api/v1/ingest/batch", json=payload).status_code == 200

    # 1. Selecting BOTH parent AND child must NOT double-count child tokens/cost!
    res_dedup = client.post(
        "/api/v1/bundles/analyze",
        json={"task_ids": ["codex:t_notion_main", "codex:t_notion_sub"], "include_children": True},
    ).json()
    assert res_dedup["totals"]["total_tokens"] == 1_010_000 + 205_000
    assert abs(res_dedup["totals"]["sub_equiv_usd"] - 15.0) < 1e-4

    # 2. Save a hybrid bundle (keyword "Docs|迁移" + manual "hanako:t_manual_gem")
    cr = client.post(
        "/api/v1/bundles",
        json={
            "name": "Docs 迁移专题",
            "description": "跨 Codex + Hanako 成本复盘",
            "task_ids": ["hanako:t_manual_gem"],
            "keyword_query": "Docs|迁移",
        },
    )
    assert cr.status_code == 200
    bid = cr.json()["bundle"]["bundle_id"]

    # 3. List bundles with live stats & verify 3-way cost split (sub $15 + credit $6 + indep API $2.5 = $23.5)
    blist = client.get("/api/v1/bundles").json()["bundles"]
    assert len(blist) == 1
    b0 = blist[0]
    assert b0["bundle_id"] == bid
    assert b0["matched_tasks"] == 3  # codex:t_notion_main + hanako:t_notion_oa + hanako:t_manual_gem (sub auto-folded!)
    assert abs(b0["sub_equiv_usd"] - 15.0) < 1e-4
    assert abs(b0["credit_covered_usd"] - 6.0) < 1e-4
    assert abs(b0["api_cash_usd"] - 2.5) < 1e-4
    assert abs(b0["total_equiv_usd"] - 23.5) < 1e-4

    # 4. Analyze by bundle_id + verify daily series spans 2 days and by_agent has codex & hanako
    an = client.post("/api/v1/bundles/analyze", json={"bundle_id": bid}).json()
    assert len(an["daily_series"]) == 2
    assert {a["agent_group"] for a in an["by_agent"]} == {"codex", "hanako"}
    assert an["totals"]["expanded_child_tasks"] == 1

    # 5. Update & Delete bundle
    assert client.put(f"/api/v1/bundles/{bid}", json={"name": "Docs 迁移专题 V2"}).status_code == 200
    assert client.get("/api/v1/bundles").json()["bundles"][0]["name"] == "Docs 迁移专题 V2"
    assert client.delete(f"/api/v1/bundles/{bid}").status_code == 200
    assert client.get("/api/v1/bundles").json()["bundles"] == []


def test_antigravity_cli_quota_poller_and_minimax_account_pricing(tmp_path: Path, monkeypatch):
    import json
    import types
    from datetime import datetime, timedelta, timezone
    from backend.adapters.quotas import QuotaPoller

    now_dt = datetime.now(timezone.utc)
    reset_weekly = (now_dt + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_5h = (now_dt + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_3p = (now_dt + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Mock `agy usage --json` exact payload (including disabled 3p-5h and 0% remaining 3p-weekly)
    sample_agy_out = json.dumps(
        {
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini models",
                            "description": "Gemini 4 Neon, Gemini 4 Hydrogen",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.8326,
                                    "reset_time": reset_weekly,
                                    "disabled": False,
                                    "description": "83% remaining",
                                },
                                {
                                    "id": "gemini-5h",
                                    "window": "5h",
                                    "remaining_fraction": 0.8220,
                                    "reset_time": reset_5h,
                                    "disabled": False,
                                    "description": "82% remaining",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "description": "Claude Opus 5.5, GPT",
                            "buckets": [
                                {
                                    "id": "3p-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0,
                                    "reset_time": reset_3p,
                                    "disabled": False,
                                    "description": "0% remaining",
                                },
                                {
                                    "id": "3p-5h",
                                    "window": "5h",
                                    "remaining_fraction": 1,
                                    "reset_time": "",
                                    "disabled": True,
                                    "description": "Disabled due to weekly limit",
                                },
                            ],
                        },
                    ]
                }
            }
        }
    )

    poller = QuotaPoller({"collector": {"read_local_provider_keys_for_balance": False}})
    monkeypatch.setattr(poller, "_find_agy_binary", lambda: "agy.exe")
    monkeypatch.setattr(
        "backend.adapters.quotas.subprocess.run",
        lambda *args, **kwargs: types.SimpleNamespace(returncode=0, stdout=sample_agy_out, stderr=""),
    )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snaps = poller._poll_antigravity_cli(now_iso)
    poller.close()

    by_win = {s.window_name: s for s in snaps}
    assert set(by_win.keys()) == {"7d_gemini", "5h_rolling", "7d_claude"}
    assert by_win["7d_gemini"].source_kind == "exact_api"
    assert by_win["7d_gemini"].remaining_value == 83.26
    assert by_win["7d_gemini"].used_value == 16.74
    assert by_win["5h_rolling"].remaining_value == 82.2
    assert by_win["5h_rolling"].used_value == 17.8
    assert by_win["7d_claude"].remaining_value == 0.0
    assert by_win["7d_claude"].used_value == 100.0
    assert by_win["7d_claude"].extra["five_hour_disabled"] is True

    # 2. Ingest Antigravity CLI snapshots + MiniMax Hanako events via internal db.ingest_batch (P0-3 restricts exact_api to internal collectors)
    from backend.models import IngestBatchRequest

    client = _make_client(tmp_path, _synthetic_billing_accounts())
    ingest_stats = client.app.state.db.ingest_batch(
        IngestBatchRequest.model_validate(
            {
                "quotas": [s.model_dump() for s in snaps],
                "events": [
                    {
                        "event_id": "ag:live_1",
                        "agent_id": "antigravity",
                        "task_id": "antigravity:live_c1",
                        "provider": "google",
                        "model_raw": "gemini-4-neon-high",
                        "input_uncached": 100_000,
                        "cache_read": 400_000,
                        "output_total": 10_000,
                        "occurred_at": now_iso,
                    },
                    {
                        "event_id": "hk:mm_1",
                        "agent_id": "hanako",
                        "task_id": "hanako:mm_sess_1",
                        "provider": "minimax",
                        "model_raw": "MiniMax-M4",
                        "input_uncached": 100_000,
                        "cache_read": 1_000_000,
                        "cache_write": 200_000,
                        "output_total": 50_000,
                        "occurred_at": "2026-12-07T02:08:00Z",
                    },
                    {
                        "event_id": "hk:mm_legacy",
                        "agent_id": "hanako",
                        "task_id": "hanako:mm_sess_1",
                        "account_id": "minimax-account",
                        "provider": "minimax",
                        "model_raw": "MiniMax-M3.1-Flash",
                        "input_uncached": 1_000_000,
                        "cache_read": 0,
                        "cache_write": 0,
                        "output_total": 1_000_000,
                        "occurred_at": "2026-12-07T02:09:00Z",
                    },
                ],
            }
        )
    )
    assert ingest_stats["inserted_events"] == 3 and ingest_stats["inserted_quotas"] == 3

    # Verify Antigravity quotas show exact_api percentages + enriched 5h/7d real token stats
    q_resp = client.get("/api/v1/quotas?start_date=all&end_date=all").json()["quotas"]
    ag_q = next(q for q in q_resp if q["account_id"] == "antigravity-plan")
    ag_wins = {w["window_name"]: w for w in ag_q["windows"]}
    assert ag_wins["7d_gemini"]["source_kind"] == "exact_api"
    assert ag_wins["7d_gemini"]["remaining_value"] == 83.26
    assert ag_wins["7d_gemini"]["extra"]["tokens_7d"] == 510_000
    assert ag_wins["5h_rolling"]["source_kind"] == "exact_api"
    assert ag_wins["5h_rolling"]["extra"]["tokens_5h"] == 510_000
    assert ag_wins["7d_claude"]["remaining_value"] == 0.0
    assert ag_wins["7d_claude"]["extra"]["five_hour_disabled"] is True

    # Verify MiniMax account exists, M4 pricing honors cache_write=0.0 CNY, and recompute migrates legacy minimax-account
    mm_q = next(q for q in q_resp if q["account_id"] == "minimax-api")
    assert mm_q["currency"] == "CNY"
    # M4 expected CNY: (0.1M * 5.0 + 1.0M * 0.30 + 0.2M * 0.0 + 0.05M * 20.0) = 0.5 + 0.3 + 0 + 1.0 = 1.80 CNY -> / 7.25 USD
    expected_m4_usd = round(1.80 / 7.25, 6)
    models_resp = client.get("/api/v1/models?start_date=2026-12-07&end_date=2026-12-07").json()["models"]
    m4_row = next(m for m in models_resp if m["model"] == "minimax-m4")
    assert abs(m4_row["cost_usd"] - expected_m4_usd) < 1e-4

    # Trigger recompute_all_costs via pricing endpoint and confirm legacy minimax-account migrates to minimax-api
    from backend.db import UsageDatabase
    from backend.pricing import PricingEngine

    db_direct = UsageDatabase(data_dir=tmp_path, pricing=PricingEngine(tmp_path))
    db_direct.recompute_all_costs()
    with db_direct.read_conn() as conn:
        row = conn.execute("SELECT account_id, context_window, cost_usd FROM usage_events WHERE event_id = 'hk:mm_legacy'").fetchone()
    assert row["account_id"] == "minimax-api"
    assert row["context_window"] == 1_000_000
    # M3.1-Flash expected CNY: 1M * 1.0 + 1M * 4.0 = 5.0 CNY -> / 7.25 USD
    assert abs(float(row["cost_usd"]) - (5.0 / 7.25)) < 1e-4


def test_v170_perf_correctness_atomic_cursors_credit_model_filter_and_snapshots(tmp_path: Path, monkeypatch):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    app = client.app
    db = app.state.db
    agg = app.state.aggregator

    # 1. P0-4 Atomic cursor persistence inside internal db.ingest_batch (P0-3 forbids external HTTP cursor writes)
    from backend.models import IngestBatchRequest

    db.ingest_batch(
        IngestBatchRequest.model_validate(
            {
                "tasks": [
                    {
                        "task_id": "hanako:t_mixed_model",
                        "agent_id": "hanako",
                        "title": "跨模型同任务赠金隔离验证",
                        "status": "completed",
                        "started_at": "2026-12-03T01:00:00Z",
                        "last_active_at": "2026-12-03T02:00:00Z",
                    }
                ],
                "events": [
                    # Model A: OpenAI API promo-credit covered ($10)
                    {
                        "event_id": "hk:mm_a",
                        "agent_id": "hanako",
                        "task_id": "hanako:t_mixed_model",
                        "account_id": "openai-api",
                        "provider": "openai",
                        "model_raw": "gpt-6.2-sol",
                        "input_uncached": 100_000,
                        "output_total": 10_000,
                        "cost_usd": 10.0,
                        "occurred_at": "2026-12-03T01:10:00Z",
                    },
                    # Model B: Gemini API independent cash ($5) in SAME task & SAME day
                    {
                        "event_id": "hk:mm_b",
                        "agent_id": "hanako",
                        "task_id": "hanako:t_mixed_model",
                        "account_id": "gemini-api",
                        "provider": "gemini",
                        "model_raw": "gemini-4-hydrogen",
                        "input_uncached": 100_000,
                        "output_total": 10_000,
                        "cost_usd": 5.0,
                        "occurred_at": "2026-12-03T01:20:00Z",
                    },
                ],
                "cursors": {"test:atomic_cursor": "42"},
            }
        )
    )
    assert db.get_cursor("test:atomic_cursor") == "42"

    # 2. P0-5 Model filter MUST NOT bleed Model A promo credit onto Model B cash spend!
    t_b = client.get("/api/v1/tasks?start_date=2026-12-03&end_date=2026-12-03&model=gemini-4-hydrogen").json()["tasks"]
    assert len(t_b) == 1
    assert abs(t_b[0]["api_cost_usd"] - 5.0) < 1e-4
    assert abs(t_b[0]["credit_covered_usd"] - 0.0) < 1e-4

    t_a = client.get("/api/v1/tasks?start_date=2026-12-03&end_date=2026-12-03&model=gpt-6.2-sol").json()["tasks"]
    assert len(t_a) == 1
    assert abs(t_a[0]["api_cost_usd"] - 0.0) < 1e-4
    assert abs(t_a[0]["credit_covered_usd"] - 10.0) < 1e-4

    # 3. P0-2 /overview must compute credit_ledger AT MOST ONCE and quotas AT MOST ONCE (even cold)
    db.bump_data_version()
    orig_ledger = agg._compute_credit_ledger
    orig_quotas = agg.get_quotas_summary
    counts = {"ledger": 0, "quotas": 0}

    def spy_ledger(conn):
        # Count actual uncached misses by checking cache before delegating
        if agg._cache_get("credit_ledger") is None:
            counts["ledger"] += 1
        return orig_ledger(conn)

    def spy_quotas(conn=None, credit_ledger=None):
        counts["quotas"] += 1
        return orig_quotas(conn=conn, credit_ledger=credit_ledger)

    monkeypatch.setattr(agg, "_compute_credit_ledger", spy_ledger)
    monkeypatch.setattr(agg, "get_quotas_summary", spy_quotas)
    ov1 = client.get("/api/v1/overview?start_date=2026-12-03&end_date=2026-12-03", headers={"Accept-Encoding": "gzip"})
    assert ov1.status_code == 200
    assert ov1.headers.get("content-encoding") == "gzip"
    assert counts["ledger"] == 1
    assert counts["quotas"] == 1

    # Second call at same data_version must hit credit_ledger cache (0 additional misses)
    ov2 = client.get("/api/v1/overview?start_date=2026-12-03&end_date=2026-12-03")
    assert ov2.status_code == 200
    assert counts["ledger"] == 1

    # 4. P1 Late older quota snapshot must NOT overwrite newer observed_at snapshot
    db.ingest_batch(
        IngestBatchRequest.model_validate(
            {
                "quotas": [
                    {
                        "account_id": "antigravity-plan",
                        "window_name": "7d_gemini",
                        "used_value": 20.0,
                        "limit_value": 100.0,
                        "remaining_value": 80.0,
                        "unit": "percent",
                        "source_kind": "exact_api",
                        "observed_at": "2026-12-07T10:00:00Z",
                    }
                ]
            }
        )
    )
    db.ingest_batch(
        IngestBatchRequest.model_validate(
            {
                "quotas": [
                    {
                        "account_id": "antigravity-plan",
                        "window_name": "7d_gemini",
                        "used_value": 5.0,
                        "limit_value": 100.0,
                        "remaining_value": 95.0,
                        "unit": "percent",
                        "source_kind": "exact_api",
                        "observed_at": "2026-12-07T08:00:00Z",
                    }
                ]
            }
        )
    )
    q_list = client.get("/api/v1/quotas?start_date=all&end_date=all").json()["quotas"]
    ag_q = next(q for q in q_list if q["account_id"] == "antigravity-plan")
    w7g = next(w for w in ag_q["windows"] if w["window_name"] == "7d_gemini")
    assert w7g["remaining_value"] == 80.0

    # 5. P1 SQLite index usage + invalid date 422 + freshness + task detail turn pagination
    with db.read_conn() as conn:
        plan = " ".join(
            str(r["detail"])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT SUM(cost_usd) FROM usage_events WHERE account_id = 'gemini-api' AND local_date >= '2026-12-01'"
            ).fetchall()
        )
    assert "idx_events_account_local_date" in plan

    bad_date = client.get("/api/v1/overview?start_date=2026-99-99")
    assert bad_date.status_code == 422

    fr = client.get("/api/v1/freshness")
    assert fr.status_code == 200
    assert "data_version" in fr.json() and "today" in fr.json()

    td = client.get("/api/v1/tasks/hanako:t_mixed_model?turn_limit=1&turn_offset=0").json()
    assert td["turns_total"] == 2
    assert len(td["turns"]) == 1
    assert td["turns_has_more"] is True


def test_antigravity_fork_dedup_migration_subagent_safe_and_diagnostics(tmp_path: Path):
    import json
    import os
    import sqlite3
    from datetime import datetime, timezone

    from backend.adapters.antigravity import AntigravityAdapter

    ag_home = tmp_path / "ag_home"
    root_id = "11111111-1111-1111-1111-111111111111"
    fork_id = "22222222-2222-2222-2222-222222222222"
    sub_id = "33333333-3333-3333-3333-333333333333"

    for cid in (root_id, fork_id, sub_id):
        (ag_home / "brain" / cid / ".system_generated" / "logs").mkdir(parents=True, exist_ok=True)

    now_dt = datetime.now(timezone.utc)
    day_s = now_dt.strftime("%Y-%m-%d")
    t1 = f"{day_s}T01:00:00Z"
    t2 = f"{day_s}T01:02:00Z"
    t3 = f"{day_s}T01:05:00Z"

    shared_1 = {
        "type": "PLANNER_RESPONSE",
        "created_at": t1,
        "step_index": 1,
        "model": "gemini-3.8-flash",
        "input_tokens": 2000,
        "cache_read_tokens": 18000,
        "output_tokens": 400,
        "tool_calls": [{"name": "read_file"}],
    }
    shared_2 = {
        "type": "PLANNER_RESPONSE",
        "created_at": t2,
        "step_index": 2,
        "model": "gemini-3.8-flash",
        "input_tokens": 1500,
        "cache_read_tokens": 20000,
        "output_tokens": 500,
        "tool_calls": [],
    }
    fork_only = {
        "type": "PLANNER_RESPONSE",
        "created_at": t3,
        "step_index": 3,
        "model": "gemini-3.8-flash",
        "input_tokens": 3000,
        "cache_read_tokens": 25000,
        "output_tokens": 600,
        "tool_calls": [{"name": "edit_file"}],
    }

    root_log = ag_home / "brain" / root_id / ".system_generated" / "logs" / "transcript.jsonl"
    fork_log = ag_home / "brain" / fork_id / ".system_generated" / "logs" / "transcript.jsonl"
    sub_log = ag_home / "brain" / sub_id / ".system_generated" / "logs" / "transcript.jsonl"

    root_log.write_text(
        "\n".join(json.dumps(x) for x in [{"type": "USER_INPUT", "created_at": t1, "content": "主会话"}, shared_1, shared_2]) + "\n",
        encoding="utf-8",
    )
    fork_log.write_text(
        "\n".join(json.dumps(x) for x in [{"type": "USER_INPUT", "created_at": t1, "content": "分叉会话"}, shared_1, shared_2, fork_only]) + "\n",
        encoding="utf-8",
    )
    # Independent subagent with same step/timestamp/tokens MUST NOT be deduplicated away!
    sub_log.write_text(
        "\n".join(json.dumps(x) for x in [{"type": "USER_INPUT", "created_at": t1, "content": "子代理"}, shared_1]) + "\n",
        encoding="utf-8",
    )

    # Make fork mtime earlier than root to prove fork_ancestors ordering beats mtime!
    base_ts = now_dt.timestamp() - 600
    os.utime(fork_log, (base_ts, base_ts))
    os.utime(root_log, (base_ts + 200, base_ts + 200))
    os.utime(sub_log, (base_ts + 300, base_ts + 300))

    sconn = sqlite3.connect(ag_home / "conversation_summaries.db")
    sconn.execute(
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
    sconn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, '', 'IDLE', '[]', '', '', 0, 100, ?)",
        (root_id, "主会话标题", b"root"),
    )
    sconn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, '', 'IDLE', '[]', '', '', 0, 200, ?)",
        (fork_id, "分叉会话标题", f"forked_from:{root_id}".encode("ascii")),
    )
    sconn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, '', 'IDLE', '[]', '', ?, 0, 250, ?)",
        (sub_id, "独立子代理", root_id, b""),
    )
    sconn.commit()
    sconn.close()

    client = _make_client(tmp_path, _synthetic_billing_accounts())
    db = client.app.state.db
    batch = AntigravityAdapter(ag_home=ag_home).sync(db, backfill_days=30)
    db.ingest_batch(batch)

    with db.read_conn() as conn:
        root_cnt = conn.execute("SELECT COUNT(*) FROM usage_events WHERE task_id = ?", (f"antigravity:{root_id}",)).fetchone()[0]
        fork_cnt = conn.execute("SELECT COUNT(*) FROM usage_events WHERE task_id = ?", (f"antigravity:{fork_id}",)).fetchone()[0]
        sub_cnt = conn.execute("SELECT COUNT(*) FROM usage_events WHERE task_id = ?", (f"antigravity:{sub_id}",)).fetchone()[0]
    assert root_cnt == 2
    assert fork_cnt == 1  # shared_1 and shared_2 skipped; only fork_only kept!
    assert sub_cnt == 1   # independent subagent kept!

    # Now inject direct DB duplicates into a second fork via ingest API -> test diagnostics & idempotent cleanup
    fork2_id = "44444444-4444-4444-4444-444444444444"
    client.post(
        "/api/v1/ingest/batch",
        json={
            "tasks": [
                {
                    "task_id": f"antigravity:{fork2_id}",
                    "agent_id": "antigravity",
                    "title": "历史残留分叉重复",
                    "status": "idle",
                    "started_at": t1,
                    "last_active_at": t2,
                }
            ],
            "events": [
                {
                    "event_id": f"agy:{fork2_id}:1",
                    "agent_id": "antigravity",
                    "task_id": f"antigravity:{fork2_id}",
                    "provider": "google",
                    "model_raw": "gemini-3.8-flash",
                    "call_category": "conversation",
                    "input_uncached": 2000,
                    "cache_read": 18000,
                    "output_total": 400,
                    "tool_calls_count": 1,
                    "tool_names": ["read_file"],
                    "occurred_at": t1,
                },
                {
                    "event_id": f"agy:{fork2_id}:2",
                    "agent_id": "antigravity",
                    "task_id": f"antigravity:{fork2_id}",
                    "provider": "google",
                    "model_raw": "gemini-3.8-flash",
                    "call_category": "conversation",
                    "input_uncached": 1500,
                    "cache_read": 20000,
                    "output_total": 500,
                    "tool_calls_count": 0,
                    "tool_names": [],
                    "occurred_at": t2,
                },
            ],
        },
    )
    diag1 = client.get(f"/api/v1/diagnostics?start_date={day_s}&end_date={day_s}").json()
    dup_finding = next((f for f in diag1["findings"] if f["id"] == "cross_session_duplicates"), None)
    assert dup_finding is not None
    assert dup_finding["wasted_tokens"] == 20400 + 22000

    cl1 = client.post("/api/v1/diagnostics/cleanup-ag-duplicates").json()
    assert cl1["ok"] is True
    assert cl1["deleted_events"] == 2
    cl2 = client.post("/api/v1/diagnostics/cleanup-ag-duplicates").json()
    assert cl2["deleted_events"] == 0

    diag2 = client.get(f"/api/v1/diagnostics?start_date={day_s}&end_date={day_s}").json()
    assert not any(f["id"] == "cross_session_duplicates" for f in diag2["findings"])
    with db.read_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM usage_events WHERE task_id = ?", (f"antigravity:{root_id}",)).fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM usage_events WHERE task_id = ?", (f"antigravity:{sub_id}",)).fetchone()[0] == 1


def test_pricing_new_models_recompute_and_unpriced_fallback_alert(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    pricing = client.app.state.pricing
    for known in ("gpt-6-astra", "k3-agent-swarm", "daimon-kimi-code", "deepseek-v4-flash-vision-exp", "gemini-3.8-flash", "grok-4.7", "qwen3.8-2.4t-a95b"):
        canonical, _ = pricing.canonicalize_model(known)
        assert not pricing.is_unpriced_fallback(canonical), f"Model {known} -> {canonical} fell back to default!"

    resp = client.post(
        "/api/v1/ingest/batch",
        json={
            "events": [
                {
                    "event_id": "ev_kimi_swarm",
                    "agent_id": "kimi-work",
                    "task_id": "kimi-work:swarm1",
                    "provider": "moonshot",
                    "model_raw": "k3-agent-swarm",
                    "input_uncached": 1_000_000,
                    "cache_read": 0,
                    "output_total": 1_000_000,
                    "occurred_at": "2026-12-03T10:00:00Z",
                },
                {
                    "event_id": "ev_unpriced_big",
                    "agent_id": "codex",
                    "task_id": "codex:t_unp",
                    "provider": "openai",
                    "model_raw": "future-unknown-model-x",
                    "input_uncached": 1_500_000,
                    "cache_read": 0,
                    "output_total": 500_000,
                    "occurred_at": "2026-12-03T11:00:00Z",
                },
                {
                    "event_id": "ev_zero_unknown",
                    "agent_id": "codex",
                    "task_id": "codex:t_zero",
                    "provider": "openai",
                    "model_raw": "unknown",
                    "input_uncached": 0,
                    "cache_read": 0,
                    "output_total": 0,
                    "occurred_at": "2026-12-03T11:05:00Z",
                },
            ]
        },
    )
    assert resp.status_code == 200

    # Verify k3-agent-swarm uses Kimi CNY pricing converted via FX (not $1/$4 USD default = $5)
    with client.app.state.db.read_conn() as conn:
        krow = conn.execute("SELECT cost_usd FROM usage_events WHERE event_id = 'ev_kimi_swarm'").fetchone()
    # kimi-k3-agent: 4 CNY in + 16 CNY out = 20 CNY / 7.25 = ~2.7586 USD (NOT $5.00 USD default)
    assert abs(float(krow["cost_usd"]) - (20.0 / 7.25)) < 1e-4

    # Verify unpriced >1M alert appears across diagnostics, quotas, and cost-breakdown, while zero-token unknown is ignored
    diag = client.get("/api/v1/diagnostics?start_date=2026-12-03&end_date=2026-12-03").json()
    assert [m["model"] for m in diag["unpriced_models"]] == ["future-unknown-model-x"]
    assert any(f["id"] == "unpriced_model_fallback" for f in diag["findings"])

    qres = client.get("/api/v1/quotas?start_date=2026-12-03&end_date=2026-12-03").json()
    assert [m["model"] for m in qres["unpriced_models"]] == ["future-unknown-model-x"]

    cb = client.get("/api/v1/cost-breakdown?start_date=2026-12-03&end_date=2026-12-03").json()
    assert [m["model"] for m in cb["unpriced_models"]] == ["future-unknown-model-x"]

    # Add explicit rate card via /api/v1/pricing -> historical recompute clears alert
    models_cfg = dict(pricing.config["models"])
    models_cfg["future-unknown-model-x"] = {"currency": "USD", "input": 2.0, "cache_read": 0.2, "cache_write": 2.0, "output": 8.0}
    up = client.post("/api/v1/pricing", json={"models": models_cfg}).json()
    assert up["ok"] is True
    assert up["recomputed_events"] >= 2

    diag2 = client.get("/api/v1/diagnostics?start_date=2026-12-03&end_date=2026-12-03").json()
    assert diag2["unpriced_models"] == []
    assert not any(f["id"] == "unpriced_model_fallback" for f in diag2["findings"])


def test_codex_retention_and_controlled_state_backfill_fork_dedup(tmp_path: Path):
    import json
    import sqlite3
    from datetime import datetime, timezone

    from backend.adapters.codex import CodexAdapter

    codex_home = tmp_path / "codex_home"
    sess_dir = codex_home / "sessions" / "2026"
    sess_dir.mkdir(parents=True, exist_ok=True)
    now_dt = datetime.now(timezone.utc)
    ts_s = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    live_tid = "019aaaaa-0000-7000-8000-000000000001"
    rolled_root_tid = "019bbbbb-0000-7000-8000-000000000002"
    rolled_fork_tid = "019ccccc-0000-7000-8000-000000000003"

    rollout_file = sess_dir / "rollout-live.jsonl"
    rollout_file.write_text(
        "\n".join(
            [
                json.dumps({"timestamp": ts_s, "type": "session_meta", "payload": {"id": live_tid, "cwd": r"C:\Work\Alpha", "model_provider": "openai"}}),
                json.dumps({"timestamp": ts_s, "type": "turn_context", "payload": {"model": "gpt-6-astra"}}),
                json.dumps(
                    {
                        "timestamp": ts_s,
                        "type": "token_usage_record",
                        "ordinal": 1,
                        "payload": {
                            "thread_id": live_tid,
                            "response_id": "resp_live_1",
                            "usage": {"input_tokens": 50000, "cached_input_tokens": 40000, "output_tokens": 1000},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    s5 = sqlite3.connect(codex_home / "state_5.sqlite")
    s5.execute(
        """
        CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT)
        """
    )
    s5.execute(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY, title TEXT, name TEXT, cwd TEXT, source TEXT,
            thread_source TEXT, model_provider TEXT, model TEXT, reasoning_effort TEXT,
            tokens_used INTEGER, created_at INTEGER, updated_at INTEGER, archived INTEGER,
            agent_nickname TEXT, project_id TEXT, first_user_message TEXT
        )
        """
    )
    s5.execute("CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)")
    base_ep = int(now_dt.timestamp()) - 3600
    s5.execute(
        "INSERT INTO threads VALUES (?, 'Live', 'Live', ?, 'cli', 'user', 'openai', 'gpt-6-astra', 'high', 50000000, ?, ?, 0, '', '', 'hi')",
        (live_tid, r"C:\Work\Alpha", base_ep, base_ep + 10),
    )
    s5.execute(
        "INSERT INTO threads VALUES (?, 'Project Plan Alpha', 'Project Plan Alpha', ?, 'cli', 'user', 'openai', 'gpt-6-astra', 'high', 200000000, ?, ?, 0, '', '', 'go')",
        (rolled_root_tid, r"C:\Work\Alpha", base_ep, base_ep + 20),
    )
    s5.execute(
        "INSERT INTO threads VALUES (?, 'Project Plan Alpha (2)', 'Project Plan Alpha (2)', ?, 'cli', 'user', 'openai', 'gpt-6-astra', 'high', 280000000, ?, ?, 0, '', '', 'go2')",
        (rolled_fork_tid, r"C:\Work\Alpha", base_ep + 100, base_ep + 200),
    )
    s5.commit()
    s5.close()

    client = _make_client(tmp_path, _synthetic_billing_accounts())
    db = client.app.state.db
    # The overview filters by server-local date; derive day_s from the configured
    # timezone so the test also passes between local midnight and 08:00 (UTC date lag).
    from zoneinfo import ZoneInfo

    tz_name = (client.app.state.config.get("server") or {}).get("timezone") or "Asia/Shanghai"
    day_s = now_dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    adapter = CodexAdapter(codex_home=codex_home)
    db.ingest_batch(adapter.sync(db, backfill_days=30))

    # Delete source jsonl file (simulating Codex disk roll-off) and re-sync -> must retain DB history!
    rollout_file.unlink()
    db.ingest_batch(adapter.sync(db, backfill_days=30))
    with db.read_conn() as conn:
        kept_tot = conn.execute("SELECT SUM(total_tokens) FROM usage_events WHERE task_id = ?", (f"codex:{live_tid}",)).fetchone()[0]
    assert int(kept_tot) == 51000

    ov_before = client.get(f"/api/v1/overview?start_date={day_s}&end_date={day_s}").json()["kpi"]["total_tokens"]

    # Execute controlled state_5 backfill -> live thread skipped, fork (2) deducts parent's 200M base!
    bf = adapter.sync_state_backfills(db)
    assert bf["skipped_existing_threads"] == 1
    assert bf["eligible_threads"] == 2
    assert bf["fork_adjusted_threads"] == 1
    assert bf["raw_tokens_used"] == 480_000_000
    assert bf["deducted_inherited_tokens"] == 200_000_000
    assert bf["effective_tokens"] == 280_000_000

    # Exact overview totals MUST NOT mix historical_backfill!
    ov_after = client.get(f"/api/v1/overview?start_date={day_s}&end_date={day_s}").json()["kpi"]["total_tokens"]
    assert ov_after == ov_before == 51000

    listed = client.get("/api/v1/backfills/codex").json()
    assert listed["thread_count"] == 2
    assert listed["effective_tokens"] == 280_000_000

    # When a detail event arrives for rolled_root_tid, its historical_backfill row is auto-cleared
    client.post(
        "/api/v1/ingest/batch",
        json={
            "events": [
                {
                    "event_id": "codex:late_root_ev",
                    "agent_id": "codex",
                    "task_id": f"codex:{rolled_root_tid}",
                    "provider": "openai",
                    "model_raw": "gpt-6-astra",
                    "input_uncached": 1000,
                    "cache_read": 0,
                    "output_total": 200,
                    "occurred_at": ts_s,
                }
            ]
        },
    )
    listed2 = client.get("/api/v1/backfills/codex").json()
    assert listed2["thread_count"] == 1
    assert listed2["items"][0]["task_id"] == f"codex:{rolled_fork_tid}"


def test_codex_native_project_attribution_and_parent_inheritance(tmp_path: Path):
    import json
    import sqlite3
    from datetime import datetime, timezone

    from backend.adapters.codex import CodexAdapter

    codex_home = tmp_path / "codex_home"
    sess_dir = codex_home / "sessions" / "2026"
    sess_dir.mkdir(parents=True, exist_ok=True)
    ts_s = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    tid_s5 = "01910000-0000-7000-8000-000000000001"
    tid_gs = "01920000-0000-7000-8000-000000000002"
    tid_sub = "01930000-0000-7000-8000-000000000003"
    tid_cwd = "01940000-0000-7000-8000-000000000004"

    desktop_cwd = r"C:\Users\alice\Desktop"
    biz_cwd = r"D:\Work\sample-project"

    for tid, cwd_val in [(tid_s5, desktop_cwd), (tid_gs, desktop_cwd), (tid_sub, desktop_cwd), (tid_cwd, biz_cwd)]:
        (sess_dir / f"rollout-{tid[:8]}.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"timestamp": ts_s, "type": "session_meta", "payload": {"id": tid, "cwd": cwd_val, "model_provider": "openai"}}),
                    json.dumps({"timestamp": ts_s, "type": "turn_context", "payload": {"model": "gpt-6-astra"}}),
                    json.dumps(
                        {
                            "timestamp": ts_s,
                            "type": "token_usage_record",
                            "ordinal": 1,
                            "payload": {"thread_id": tid, "response_id": f"r_{tid[:8]}", "usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 100}},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    s5 = sqlite3.connect(codex_home / "state_5.sqlite")
    s5.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT)")
    s5.execute(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY, title TEXT, name TEXT, cwd TEXT, source TEXT,
            thread_source TEXT, model_provider TEXT, model TEXT, reasoning_effort TEXT,
            tokens_used INTEGER, created_at INTEGER, updated_at INTEGER, archived INTEGER,
            agent_nickname TEXT, project_id TEXT, first_user_message TEXT
        )
        """
    )
    s5.execute("CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)")
    s5.execute("INSERT INTO projects VALUES ('p_flow', '流程开发')")
    s5.execute("INSERT INTO projects VALUES ('p_desk', 'Desktop')")
    s5.execute("INSERT INTO threads VALUES (?, 'T1', 'T1', ?, 'cli', 'user', 'openai', 'gpt-6-astra', 'medium', 1100, 100, 110, 0, '', 'p_flow', 'a')", (tid_s5, desktop_cwd))
    s5.execute("INSERT INTO threads VALUES (?, 'T2', 'T2', ?, 'cli', 'user', 'openai', 'gpt-6-astra', 'medium', 1100, 100, 110, 0, '', '', 'b')", (tid_gs, desktop_cwd))
    s5.execute("INSERT INTO threads VALUES (?, 'Sub', 'Sub', ?, 'subagent', 'subagent', 'openai', 'gpt-6-astra', 'medium', 1100, 105, 115, 0, 'Worker', '', 'c')", (tid_sub, desktop_cwd))
    s5.execute("INSERT INTO threads VALUES (?, 'BizCwd', 'BizCwd', ?, 'cli', 'user', 'openai', 'gpt-6-astra', 'medium', 1100, 100, 110, 0, '', 'p_desk', 'd')", (tid_cwd, biz_cwd))
    s5.execute("INSERT INTO thread_spawn_edges VALUES (?, ?)", (tid_s5, tid_sub))
    s5.commit()
    s5.close()

    (codex_home / ".codex-global-state.json").write_text(
        json.dumps(
            {
                "local-projects": {"legacy_sample_proj": {"name": "Sample Project A"}},
                "thread-project-assignments": {tid_gs: {"projectId": "legacy_sample_proj"}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    client = _make_client(tmp_path, _synthetic_billing_accounts())
    db = client.app.state.db
    # Pre-seed an existing Codex task stuck in 桌面工作区 to verify sync_project_names backfill
    client.post(
        "/api/v1/ingest/batch",
        json={
            "tasks": [
                {
                    "task_id": f"codex:{tid_s5}",
                    "agent_id": "codex",
                    "title": "Old",
                    "status": "idle",
                    "workspace_path": desktop_cwd,
                    "project_name": "桌面工作区",
                    "started_at": ts_s,
                    "last_active_at": ts_s,
                }
            ]
        },
    )

    adapter = CodexAdapter(codex_home=codex_home)
    db.ingest_batch(adapter.sync(db, backfill_days=30))

    with db.read_conn() as conn:
        rows = {
            r["task_id"]: (r["project_name"], r["workspace_path"])
            for r in conn.execute("SELECT task_id, project_name, workspace_path FROM tasks WHERE agent_id = 'codex'").fetchall()
        }
    assert rows[f"codex:{tid_s5}"] == ("流程开发", desktop_cwd)
    assert rows[f"codex:{tid_gs}"] == ("Sample Project A", desktop_cwd)
    assert rows[f"codex:{tid_sub}"] == ("流程开发", desktop_cwd)  # Inherited from parent tid_s5!
    assert rows[f"codex:{tid_cwd}"] == ("sample-project", biz_cwd)    # Non-desktop business cwd > Desktop native name!


def test_task_bundles_exclude_time_slice_workspace_match_and_backfill(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    client.post(
        "/api/v1/ingest/batch",
        json={
            "tasks": [
                {
                    "task_id": "codex:t_ws_hit",
                    "agent_id": "codex",
                    "title": "前端页面调试",
                    "project_name": "应用开发",
                    "workspace_path": r"C:\Work\usage-portal\frontend",
                    "status": "idle",
                    "started_at": "2026-12-03T01:00:00Z",
                    "last_active_at": "2026-12-03T02:00:00Z",
                },
                {
                    "task_id": "kimi-work:t_noise",
                    "agent_id": "kimi-work",
                    "title": "Quarterly Slide Deck Draft",
                    "project_name": "platform-core",
                    "workspace_path": r"D:\platform-core",
                    "status": "idle",
                    "started_at": "2026-12-03T03:00:00Z",
                    "last_active_at": "2026-12-03T04:00:00Z",
                },
                {
                    "task_id": "hanako:t_mixed",
                    "agent_id": "hanako",
                    "title": "上午别的事+下午看板专题",
                    "project_name": "通用区",
                    "status": "idle",
                    "started_at": "2026-12-03T01:00:00Z",
                    "last_active_at": "2026-12-03T09:00:00Z",
                },
                {
                    "task_id": "hanako:t_mixed_child",
                    "agent_id": "hanako",
                    "parent_task_id": "hanako:t_mixed",
                    "trigger_source": "subagent",
                    "sub_agent_name": "Worker",
                    "title": "子代理",
                    "status": "idle",
                    "started_at": "2026-12-03T01:10:00Z",
                    "last_active_at": "2026-12-03T09:10:00Z",
                },
            ],
            "events": [
                {
                    "event_id": "ev_ws_1",
                    "agent_id": "codex",
                    "task_id": "codex:t_ws_hit",
                    "provider": "openai",
                    "model_raw": "gpt-6-astra",
                    "input_uncached": 1000,
                    "cache_read": 0,
                    "output_total": 200,
                    "occurred_at": "2026-12-03T01:30:00Z",
                },
                {
                    "event_id": "ev_noise_1",
                    "agent_id": "kimi-work",
                    "task_id": "kimi-work:t_noise",
                    "provider": "moonshot",
                    "model_raw": "k3-agent",
                    "input_uncached": 5000,
                    "cache_read": 0,
                    "output_total": 1000,
                    "occurred_at": "2026-12-03T03:30:00Z",
                },
                # Morning events before cutoff (1200 + 500 = 1700 tokens)
                {
                    "event_id": "ev_mix_am",
                    "agent_id": "hanako",
                    "task_id": "hanako:t_mixed",
                    "provider": "deepseek",
                    "model_raw": "deepseek-v4-chat",
                    "input_uncached": 1000,
                    "cache_read": 0,
                    "output_total": 200,
                    "occurred_at": "2026-12-03T01:30:00Z",
                },
                {
                    "event_id": "ev_mix_child_am",
                    "agent_id": "hanako",
                    "task_id": "hanako:t_mixed_child",
                    "provider": "deepseek",
                    "model_raw": "deepseek-v4-chat",
                    "input_uncached": 400,
                    "cache_read": 0,
                    "output_total": 100,
                    "occurred_at": "2026-12-03T01:35:00Z",
                },
                # Afternoon events after cutoff (3000 + 2000 = 5000 tokens)
                {
                    "event_id": "ev_mix_pm",
                    "agent_id": "hanako",
                    "task_id": "hanako:t_mixed",
                    "provider": "deepseek",
                    "model_raw": "deepseek-v4-chat",
                    "input_uncached": 2500,
                    "cache_read": 0,
                    "output_total": 500,
                    "occurred_at": "2026-12-03T08:30:00Z",
                },
                {
                    "event_id": "ev_mix_child_pm",
                    "agent_id": "hanako",
                    "task_id": "hanako:t_mixed_child",
                    "provider": "deepseek",
                    "model_raw": "deepseek-v4-chat",
                    "input_uncached": 1600,
                    "cache_read": 0,
                    "output_total": 400,
                    "occurred_at": "2026-12-03T08:40:00Z",
                },
            ],
        },
    )

    # 1. Keyword matches workspace_path ('usage-portal' -> codex:t_ws_hit)
    ws_an = client.post(
        "/api/v1/bundles/analyze",
        json={"keyword_query": "usage-portal"},
    ).json()
    assert [t["task_id"] for t in ws_an["tasks"]] == ["codex:t_ws_hit"]
    assert ws_an["totals"]["total_tokens"] == 1200

    # 2. Save bundle matching 'platform|usage-portal' + manual 'hanako:t_mixed', exclude noise, time-slice mixed task
    created = client.post(
        "/api/v1/bundles",
        json={
            "name": "平台研发专题核算",
            "keyword_query": "platform|usage-portal",
            "task_ids": ["hanako:t_mixed"],
            "exclude_task_ids": ["kimi-work:t_noise"],
            "task_time_windows": {
                "hanako:t_mixed": {
                    "start_at": "2026-12-03T06:00:00Z",
                    "end_at": "2026-12-03T23:00:00Z",
                }
            },
        },
    ).json()
    assert created["ok"] is True
    bid = created["bundle"]["bundle_id"]

    bundles_list = client.get("/api/v1/bundles").json()["bundles"]
    b_card = next(b for b in bundles_list if b["bundle_id"] == bid)
    assert b_card["excluded_count"] == 1
    assert b_card["sliced_count"] == 1
    assert b_card["matched_tasks"] == 2
    assert b_card["total_tokens"] == 1200 + 3000 + 2000  # excludes 6000 noise & 1700 morning slice!

    an = client.post("/api/v1/bundles/analyze", json={"bundle_id": bid}).json()
    assert an["totals"]["total_tokens"] == 6200
    assert an["totals"]["excluded_tasks_count"] == 1
    assert [x["task_id"] for x in an["excluded_tasks"]] == ["kimi-work:t_noise"]
    mix_row = next(t for t in an["tasks"] if t["task_id"] == "hanako:t_mixed")
    assert mix_row["total_tokens"] == 5000
    assert mix_row["time_window"] is not None

    # Explicit override exclude_task_ids=[] on analyze removes exclusion without mutating saved bundle
    an_override = client.post(
        "/api/v1/bundles/analyze",
        json={"bundle_id": bid, "exclude_task_ids": []},
    ).json()
    assert an_override["totals"]["total_tokens"] == 6200 + 6000


def test_v181_p0_large_jsonl_tail_drain_and_old_mtime_backlog(tmp_path: Path):
    import json
    import os
    from datetime import datetime, timedelta, timezone

    from backend.adapters.codex import CodexAdapter

    client = _make_client(tmp_path, _synthetic_billing_accounts())
    db = client.app.state.db

    codex_home = tmp_path / "codex_big"
    sess_dir = codex_home / "sessions" / "2026"
    sess_dir.mkdir(parents=True, exist_ok=True)
    ts_s = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tid = "01999999-0000-7000-8000-000000000001"
    rollout = sess_dir / f"rollout-{tid}.jsonl"

    lines = [
        json.dumps({"timestamp": ts_s, "type": "session_meta", "payload": {"id": tid, "cwd": r"D:\Proj", "model_provider": "openai"}}),
        json.dumps({"timestamp": ts_s, "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}),
        json.dumps({
            "timestamp": ts_s, "type": "token_usage_record", "ordinal": 1,
            "payload": {"thread_id": tid, "response_id": "resp_head_1", "usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 200}},
        }),
    ]
    # Pad beyond the 20,000-line per-chunk limit to test multi-chunk EOF draining
    pad_line = json.dumps({"timestamp": ts_s, "type": "event_msg", "payload": {"type": "heartbeat"}})
    lines.extend([pad_line] * 20_500)
    lines.append(
        json.dumps({
            "timestamp": ts_s, "type": "token_usage_record", "ordinal": 20505,
            "payload": {"thread_id": tid, "response_id": "resp_tail_2", "usage": {"input_tokens": 5000, "cached_input_tokens": 1000, "output_tokens": 500}},
        })
    )
    rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Simulate a stuck v1.8.0 cursor (offset < size, yet size == st.st_size & mtime_ns == st.st_mtime_ns)
    # on a file whose mtime is older than backfill_days=30!
    old_epoch = (datetime.now(timezone.utc) - timedelta(days=60)).timestamp()
    os.utime(rollout, (old_epoch, old_epoch))
    st = rollout.stat()
    ckey = f"codex:file:{str(rollout).lower()}"
    first_chunk_off = len(("\n".join(lines[:10]) + "\n").encode("utf-8"))
    db.set_cursor(
        ckey,
        json.dumps({
            "offset": first_chunk_off,
            "size": st.st_size,
            "line_no": 10,
            "mtime_ns": st.st_mtime_ns,
            "state": {"thread_id": tid, "model": "gpt-6.2-sol", "provider": "openai"},
        }),
    )

    adapter = CodexAdapter(codex_home=codex_home)
    batch1 = adapter.sync(db, backfill_days=30)
    res1 = db.ingest_batch(batch1)
    assert res1["inserted_events"] == 1  # resp_tail_2 recovered from beyond line 20,000!

    with db.read_conn() as conn:
        ev = conn.execute("SELECT event_id, total_tokens FROM usage_events WHERE event_id = 'codex:resp_tail_2'").fetchone()
    assert ev is not None
    assert int(ev["total_tokens"]) == 5500

    # Repeat sync must add 0 events and stay cleanly at EOF
    batch2 = adapter.sync(db, backfill_days=30)
    res2 = db.ingest_batch(batch2)
    assert res2["inserted_events"] == 0
    saved_cur = json.loads(db.get_cursor(ckey) or "{}")
    assert saved_cur.get("eof") is True
    assert int(saved_cur.get("offset") or 0) == st.st_size


def test_v181_p0_models_credit_reported_cost_and_subscription_amortization(tmp_path: Path):
    import json

    client = _make_client(tmp_path, _synthetic_billing_accounts())
    db = client.app.state.db

    # 1. Ingest a source-reported cost event ($30.0) under openai-api promo credit + a rate-card event
    r = client.post(
        "/api/v1/ingest/batch",
        json={
            "tasks": [
                {"task_id": "hanako:t_src", "agent_id": "hanako", "title": "源端计费测试", "status": "completed", "started_at": "2026-12-03T02:00:00Z", "last_active_at": "2026-12-03T02:05:00Z"},
            ],
            "events": [
                {
                    "event_id": "hk:src_cost",
                    "agent_id": "hanako",
                    "task_id": "hanako:t_src",
                    "account_id": "openai-api",
                    "provider": "openai",
                    "model_raw": "gpt-6.2-astra",
                    "input_uncached": 1000,
                    "output_total": 100,
                    "cost_usd": 30.0,
                    "occurred_at": "2026-12-03T02:00:00Z",
                },
                {
                    "event_id": "hk:rate_card",
                    "agent_id": "hanako",
                    "task_id": "hanako:t_src",
                    "account_id": "gemini-api",
                    "provider": "gemini",
                    "model_raw": "gemini-4-hydrogen",
                    "input_uncached": 1_000_000,
                    "output_total": 0,
                    "occurred_at": "2026-12-03T02:01:00Z",
                },
            ],
        },
    )
    assert r.status_code == 200

    # P0-2: Models page must classify $30 openai-api under promo credit as credit_covered_usd=30, api_cost_usd=0!
    models_res = client.get("/api/v1/models?start_date=2026-12-03&end_date=2026-12-03").json()["models"]
    astra = next(m for m in models_res if m["model"] == "gpt-6.2-astra")
    assert astra["billing_type"] == "credit"
    assert abs(astra["credit_covered_usd"] - 30.0) < 1e-4
    assert abs(astra["api_cost_usd"] - 0.0) < 1e-4

    # P0-3: recompute_all_costs() must preserve source_reported $30.0 and sync hub:pricing_sha256
    db.recompute_all_costs()
    with db.read_conn() as conn:
        row_src = conn.execute("SELECT cost_usd, reported_cost_usd, cost_source FROM usage_events WHERE event_id = 'hk:src_cost'").fetchone()
        row_rc = conn.execute("SELECT cost_usd, reported_cost_usd, cost_source FROM usage_events WHERE event_id = 'hk:rate_card'").fetchone()
    assert abs(float(row_src["cost_usd"]) - 30.0) < 1e-6
    assert abs(float(row_src["reported_cost_usd"]) - 30.0) < 1e-6
    assert row_src["cost_source"] == "source_reported"
    assert row_rc["reported_cost_usd"] is None
    assert row_rc["cost_source"] == "rate_card"
    assert db.get_cursor("hub:pricing_sha256") == db.pricing.config_sha256

    # P0-4a: Kimi 365-day annual period (2026-07-27 ~ 2027-07-26) amortizes to exact ¥3,650.00!
    from datetime import date, timedelta
    from backend.aggregator import _daily_subscription_fixed_usd

    with db.read_conn() as conn:
        kimi_row = conn.execute("SELECT config_json FROM accounts WHERE account_id = 'kimi-code-sub'").fetchone()
    kimi_cfg = json.loads(kimi_row["config_json"])
    d0 = date(2026, 7, 27)
    ann_usd = sum(_daily_subscription_fixed_usd(kimi_cfg, d0 + timedelta(days=i), date(2027, 7, 26), db.pricing) for i in range(365))
    assert abs(ann_usd * db.pricing.fx - 3650.0) < 1e-2

    # P0-4b: Editing subscription monthly_fee via API updates active billing_periods and changes fixed cost!
    before_cb = client.get("/api/v1/cost-breakdown?start_date=2026-12-09&end_date=2026-12-11").json()
    before_ag = next(s for s in before_cb["cost_analysis"]["subscriptions"] if s["account_id"] == "antigravity-plan")
    upd = client.post(
        "/api/v1/accounts/subscriptions",
        json={
            "plans": [
                {
                    "account_id": "antigravity-plan",
                    "monthly_fee": 32.99,
                    "fee_currency": "AUD",
                    "fee_configured": True,
                    "active_from": "2026-11-18",
                    "active_to": None,
                }
            ]
        },
    )
    assert upd.status_code == 200
    after_cb = client.get("/api/v1/cost-breakdown?start_date=2026-12-09&end_date=2026-12-11").json()
    after_ag = next(s for s in after_cb["cost_analysis"]["subscriptions"] if s["account_id"] == "antigravity-plan")
    assert after_ag["period_fixed_usd"] < before_ag["period_fixed_usd"] * 0.25


def test_v181_p1_p2_pools_routing_dedup_expiry_cache_pricing_and_delegation(tmp_path: Path):
    import json
    from datetime import datetime, timedelta, timezone

    from backend.adapters.antigravity import infer_antigravity_provider
    from backend.diagnostics import DiagnosticsEngine

    client = _make_client(tmp_path, _synthetic_billing_accounts())
    db = client.app.state.db
    agg = client.app.state.aggregator
    diag = DiagnosticsEngine(db, agg)

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    today_str = now_utc.astimezone().strftime("%Y-%m-%d")
    past_iso = (now_utc - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future_iso = (now_utc + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # P1-1 & P1-2: Antigravity built-in GPT -> openai & 3p pool; Hanako anthropic -> anthropic-api (NOT claude-sub!)
    assert infer_antigravity_provider("gpt-6.2-sol") == "openai"
    assert infer_antigravity_provider("claude-opus-5-5") == "anthropic"
    assert infer_antigravity_provider("gemini-4-neon") == "google"
    assert db._resolve_account_id("hanako", "anthropic", None) == "anthropic-api"

    from backend.models import IngestBatchRequest

    st_v181 = db.ingest_batch(
        IngestBatchRequest.model_validate(
            {
                "tasks": [
                    {
                        "task_id": "codex:deleg_1",
                        "agent_id": "codex",
                        "title": "来自 Antigravity 的协作消息〔edfe01b9db〕 联合诊断任务",
                        "status": "completed",
                        "started_at": now_iso,
                        "last_active_at": now_iso,
                    },
                    {
                        "task_id": "antigravity:c_a",
                        "agent_id": "antigravity",
                        "title": "独立会话 A",
                        "status": "completed",
                        "started_at": now_iso,
                        "last_active_at": now_iso,
                    },
                    {
                        "task_id": "antigravity:c_b",
                        "agent_id": "antigravity",
                        "title": "独立会话 B",
                        "status": "completed",
                        "started_at": now_iso,
                        "last_active_at": now_iso,
                    },
                ],
                "events": [
                    # Antigravity Gemini + built-in GPT
                    {
                        "event_id": "agy:c_a:1",
                        "agent_id": "antigravity",
                        "task_id": "antigravity:c_a",
                        "provider": "google",
                        "model_raw": "gemini-4-neon",
                        "input_uncached": 10_000,
                        "output_total": 1_000,
                        "occurred_at": now_iso,
                    },
                    {
                        "event_id": "agy:c_a:2",
                        "agent_id": "antigravity",
                        "task_id": "antigravity:c_a",
                        "provider": "openai",
                        "model_raw": "gpt-6.2-sol",
                        "input_uncached": 20_000,
                        "output_total": 2_000,
                        "occurred_at": now_iso,
                    },
                    # Single coincidental fingerprint on unrelated c_b (NO ancestor link, only 1 collision -> must NOT be deleted!)
                    {
                        "event_id": "agy:c_b:1",
                        "agent_id": "antigravity",
                        "task_id": "antigravity:c_b",
                        "provider": "google",
                        "model_raw": "gemini-4-neon",
                        "input_uncached": 10_000,
                        "output_total": 1_000,
                        "occurred_at": now_iso,
                    },
                    # Hanako Anthropic call -> must land in anthropic-api (NOT claude-sub!)
                    {
                        "event_id": "hk:anth_1",
                        "agent_id": "hanako",
                        "task_id": "hanako:t_anth",
                        "provider": "anthropic",
                        "model_raw": "claude-sonnet-5-5",
                        "input_uncached": 5_000,
                        "output_total": 500,
                        "occurred_at": now_iso,
                    },
                    # Delegated Codex task event
                    {
                        "event_id": "cx:deleg_ev1",
                        "agent_id": "codex",
                        "task_id": "codex:deleg_1",
                        "provider": "openai",
                        "model_raw": "gpt-6.2-sol",
                        "input_uncached": 8_000,
                        "output_total": 800,
                        "occurred_at": now_iso,
                    },
                ],
                "quotas": [
                    # Active Gemini 5h snapshot for Antigravity
                    {
                        "account_id": "antigravity-plan",
                        "window_name": "5h_rolling",
                        "used_value": 15.0,
                        "limit_value": 100.0,
                        "remaining_value": 85.0,
                        "unit": "percent",
                        "resets_at": future_iso,
                        "source_kind": "exact_api",
                        "observed_at": now_iso,
                        "extra": {"bucket_id": "gemini-5h"},
                    },
                    # Expired 95% embedded_log snapshot on Codex (must be dropped and NOT trigger critical!)
                    {
                        "account_id": "codex-pro",
                        "window_name": "5h_rolling",
                        "used_value": 95.0,
                        "limit_value": 100.0,
                        "remaining_value": 5.0,
                        "unit": "percent",
                        "resets_at": past_iso,
                        "source_kind": "embedded_log",
                        "observed_at": past_iso,
                    },
                ],
            }
        )
    )
    assert st_v181["inserted_events"] == 5 and st_v181["inserted_quotas"] == 2

    # Verify Hanako anthropic landed in anthropic-api
    with db.read_conn() as conn:
        anth_acct = conn.execute("SELECT account_id FROM usage_events WHERE event_id = 'hk:anth_1'").fetchone()["account_id"]
    assert anth_acct == "anthropic-api"

    # P1-3: Single coincidental fingerprint without ancestor must NOT be deleted by cleanup
    clean_res = db.cleanup_antigravity_fork_duplicates(ag_home=None)
    assert clean_res["deleted_events"] == 0

    # P1-1: Gemini 5h tokens_5h must ONLY count Gemini (11k + 11k = 22k), excluding GPT (22k)!
    # And GPT (22k) must land in 7d_claude (third-party pool)!
    qs = client.get("/api/v1/quotas?start_date=all&end_date=all").json()["quotas"]
    ag_q = next(q for q in qs if q["account_id"] == "antigravity-plan")
    ag_w = {w["window_name"]: w for w in ag_q["windows"]}
    assert ag_w["5h_rolling"]["extra"]["tokens_5h"] == 22_000
    assert ag_w["5h_rolling"]["extra"]["pool"] == "gemini"
    assert ag_w["7d_claude"]["used_value"] == 22_000

    # P1-4: Expired Codex 95% snapshot must be dropped, falling back to local_estimate with severity == 'ok'
    cx_q = next(q for q in qs if q["account_id"] == "codex-pro")
    assert cx_q["severity"] == "ok"
    assert all(w["source_kind"] == "local_estimate" for w in cx_q["windows"])

    # P1-5a: CostBreakdown filtered by agent=hanako must scope cost_analysis strictly to hanako (no Codex/AG sub!)
    cb_hk = client.get(f"/api/v1/cost-breakdown?start_date={today_str}&end_date={today_str}&agent=hanako").json()
    sub_ids_hk = {s["account_id"] for s in cb_hk["cost_analysis"]["subscriptions"]}
    assert "antigravity-plan" not in sub_ids_hk
    assert "kimi-code-sub" not in sub_ids_hk

    # P1-5b: Future unstarted credit grant excluded from active remaining_usd
    with db.write_conn() as conn:
        future_start = (now_utc + timedelta(days=30)).strftime("%Y-%m-%d")
        future_end = (now_utc + timedelta(days=60)).strftime("%Y-%m-%d")
        conn.execute(
            "UPDATE accounts SET config_json = ? WHERE account_id = 'openai-api'",
            (json.dumps({"credit_grants": [{"grant_id": "g_fut", "amount_usd": 100.0, "start": future_start, "end": future_end}]}),),
        )
    db.bump_data_version()
    with db.read_conn() as conn:
        led = agg._compute_credit_ledger(conn)
    assert led["pools_by_account"]["openai-api"]["remaining_usd"] == 0.0

    # P1-6: Cache version race guard + heartbeat_version invalidation on DiagnosticsEngine
    stale_tok = agg._cache_token()
    db.bump_data_version()
    agg._cache_set("race_probe", {"stale": True}, expected_token=stale_tok)
    assert agg._cache_get("race_probe") is None

    d1 = diag.analyze(start_date="all", end_date="all")
    hb_before = db.heartbeat_version
    client.post(
        "/api/v1/ingest/batch",
        json={"heartbeats": [{"adapter_id": "codex", "status": "error", "last_sync_at": now_iso, "events_ingested": 0, "error_message": "boom"}]},
    )
    assert db.heartbeat_version == hb_before + 1
    d2 = diag.analyze(start_date="all", end_date="all")
    assert d2 is not d1
    assert any(f["id"] == "quota_and_health" for f in d2["findings"])

    # P1-7: Boundary-safe pricing prefix match & off-peak cache_write=0.0
    db.pricing.models["gpt-6"] = {
        "currency": "USD", "input": 10.0, "cache_read": 1.0, "cache_write": 10.0, "output": 20.0,
        "off_peak": {"tz": "UTC", "start": "00:00", "end": "23:59", "input": 5.0, "cache_read": 0.5, "cache_write": 0.0, "output": 10.0},
    }
    assert db.pricing.resolve_rate_card("gpt-6-mini")[1] is False
    assert db.pricing.resolve_rate_card("gpt-60")[1] is True
    off_cost, _, off_tier = db.pricing.compute_cost("gpt-6", 0, 0, 1_000_000, 0, "2026-12-07T02:00:00Z")
    assert off_tier == "off_peak"
    assert off_cost == 0.0

    # P2: Cross-agent delegation badge exposed without double-billing
    t_list = client.get("/api/v1/tasks?start_date=all&end_date=all&agent=codex").json()["tasks"]
    deleg_item = next(t for t in t_list if t["task_id"] == "codex:deleg_1")
    assert deleg_item["delegation"]["from_agent"] == "antigravity"
    assert deleg_item["delegation"]["bridge_ref"] == "edfe01b9db"
    t_det = client.get("/api/v1/tasks/codex:deleg_1").json()
    assert t_det["task"]["delegation"]["from_label"] == "Antigravity"

    # Multi-keyword OR search in /api/v1/tasks (e.g. inv|portal across title/workspace_path)
    client.post(
        "/api/v1/ingest/batch",
        json={
            "tasks": [
                {
                    "task_id": "antigravity:t_inv_en",
                    "agent_id": "antigravity",
                    "title": "Investment Management Web Launch Guide",
                    "workspace_path": r"D:\Work\investment-app",
                    "status": "completed",
                    "started_at": now_iso,
                    "last_active_at": now_iso,
                },
                {
                    "task_id": "codex:t_inv_cn",
                    "agent_id": "codex",
                    "title": "Portal 系统数据库设计",
                    "workspace_path": r"D:\Work\portal-db",
                    "status": "completed",
                    "started_at": now_iso,
                    "last_active_at": now_iso,
                },
            ],
            "events": [
                {
                    "event_id": "ag:inv_en_1",
                    "agent_id": "antigravity",
                    "task_id": "antigravity:t_inv_en",
                    "provider": "google",
                    "model_raw": "gemini-4-neon",
                    "input_uncached": 1000,
                    "output_total": 100,
                    "occurred_at": now_iso,
                },
                {
                    "event_id": "cx:inv_cn_1",
                    "agent_id": "codex",
                    "task_id": "codex:t_inv_cn",
                    "provider": "openai",
                    "model_raw": "gpt-6.2-sol",
                    "input_uncached": 1000,
                    "output_total": 100,
                    "occurred_at": now_iso,
                },
            ],
        },
    )
    or_res = client.get("/api/v1/tasks?start_date=all&end_date=all&search=inv|portal").json()["tasks"]
    assert {t["task_id"] for t in or_res} == {"antigravity:t_inv_en", "codex:t_inv_cn"}
    ws_only = client.get("/api/v1/tasks?start_date=all&end_date=all&search=investment-app").json()["tasks"]
    assert [t["task_id"] for t in ws_only] == ["antigravity:t_inv_en"]


def test_bailian_token_plan_kimi_coding_routing_and_deepseek_peak_windows(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    pricing = client.app.state.pricing
    db = client.app.state.db

    # 1) DeepSeek V4 peak-window off-peak schedule (Mon-Fri 09:00-12:00 & 14:00-18:00 CST = peak; else off-peak)
    # 2026-12-07 is Monday; 2026-12-05 is Saturday
    _, _, t_mon_am = pricing.compute_cost("deepseek-v4-pro", 1_000_000, 0, 0, 0, "2026-12-07T02:30:00Z")  # Mon 10:30 CST
    _, _, t_mon_lunch = pricing.compute_cost("deepseek-v4-pro", 1_000_000, 0, 0, 0, "2026-12-07T05:00:00Z")  # Mon 13:00 CST
    _, _, t_mon_pm = pricing.compute_cost("deepseek-v4-pro", 1_000_000, 0, 0, 0, "2026-12-07T07:30:00Z")  # Mon 15:30 CST
    _, _, t_mon_night = pricing.compute_cost("deepseek-v4-pro", 1_000_000, 0, 0, 0, "2026-12-07T14:00:00Z")  # Mon 22:00 CST
    _, _, t_sat_am = pricing.compute_cost("deepseek-v4-pro", 1_000_000, 0, 0, 0, "2026-12-05T02:30:00Z")  # Sat 10:30 CST
    assert t_mon_am == "standard"
    assert t_mon_lunch == "off_peak"
    assert t_mon_pm == "standard"
    assert t_mon_night == "off_peak"
    assert t_sat_am == "off_peak"
    # YAML 1.1 sexagesimal int compatibility (unquoted 12:00 -> 720)
    assert pricing._parse_hhmm_minutes(720, "00:00") == 720
    assert pricing._parse_hhmm_minutes("14:30", "00:00") == 870

    # 2) New domestic models & aliases must not hit default_fallback
    for m in ("qwen4-max", "qwen3.8-max", "qwen3.7-plus", "glm-5.4", "glm-5.3", "deepseek-v4.1-flash-1017", "k3.1-pro-highspeed"):
        canon, _ = pricing.canonicalize_model(m)
        assert not pricing.is_unpriced_fallback(canon), f"Unexpected fallback for {m} -> {canon}"

    # 3) Hanako dashscope-coding / dashscope-token-plan -> dashscope-token-plan (subscription_equiv)
    #    Hanako kimi-coding -> kimi-code-sub (subscription_equiv)
    resp = client.post(
        "/api/v1/ingest/batch",
        json={
            "events": [
                {
                    "event_id": "hk:bailian_1",
                    "agent_id": "hanako",
                    "task_id": "hanako:t_bailian",
                    "provider": "dashscope-coding",
                    "model_raw": "qwen4-max",
                    "input_uncached": 1_000_000,
                    "cache_read": 0,
                    "output_total": 1_000_000,
                    "occurred_at": "2026-12-08T14:00:00Z",
                },
                {
                    "event_id": "hk:bailian_2",
                    "agent_id": "hanako",
                    "task_id": "hanako:t_bailian",
                    "provider": "dashscope-token-plan",
                    "model_raw": "glm-5.4",
                    "input_uncached": 1_000_000,
                    "cache_read": 0,
                    "output_total": 0,
                    "occurred_at": "2026-12-08T14:05:00Z",
                },
                {
                    "event_id": "hk:kimi_sub_1",
                    "agent_id": "hanako",
                    "task_id": "hanako:t_kimisub",
                    "provider": "kimi-coding",
                    "model_raw": "k3.1-pro-highspeed",
                    "input_uncached": 1_000_000,
                    "cache_read": 0,
                    "output_total": 0,
                    "occurred_at": "2026-12-08T14:10:00Z",
                },
            ]
        },
    )
    assert resp.status_code == 200
    with db.read_conn() as conn:
        rows = {
            r["event_id"]: dict(r)
            for r in conn.execute(
                "SELECT event_id, account_id, model_canonical, pricing_tier, cost_source, cost_usd FROM usage_events"
            ).fetchall()
        }
    assert rows["hk:bailian_1"]["account_id"] == "dashscope-token-plan"
    assert rows["hk:bailian_1"]["pricing_tier"] == "subscription_equiv"
    assert abs(rows["hk:bailian_1"]["cost_usd"] - (40.0 / 7.25)) < 1e-4  # qwen4-max: 10 in + 30 out = 40 CNY
    assert rows["hk:bailian_2"]["account_id"] == "dashscope-token-plan"
    assert rows["hk:bailian_2"]["pricing_tier"] == "subscription_equiv"
    assert abs(rows["hk:bailian_2"]["cost_usd"] - (8.0 / 7.25)) < 1e-4  # glm-5.4: 8 CNY in
    assert rows["hk:kimi_sub_1"]["account_id"] == "kimi-code-sub"
    assert rows["hk:kimi_sub_1"]["model_canonical"] == "kimi-k3.1-pro-highspeed"
    assert rows["hk:kimi_sub_1"]["pricing_tier"] == "subscription_equiv"
    assert rows["hk:kimi_sub_1"]["cost_source"] == "rate_card"
    assert abs(rows["hk:kimi_sub_1"]["cost_usd"] - (26.0 / 7.25)) < 1e-4  # highspeed: 26 CNY in

    # 4) Cost analysis & quotas show dashscope-token-plan as active subscription (¥396/90d = ¥4.40/day; ¥800 monthly pool)
    cb = client.get("/api/v1/cost-breakdown?start_date=2026-12-08&end_date=2026-12-08").json()
    sub = next(s for s in cb["cost_analysis"]["subscriptions"] if s["account_id"] == "dashscope-token-plan")
    assert abs(sub["period_fixed_usd"] - (4.4 / 7.25)) < 1e-3
    assert abs(sub["period_shadow_usd"] - (48.0 / 7.25)) < 1e-3
    assert cb["cost_analysis"]["api_actual_usd"] == 0.0

    q_resp = client.get("/api/v1/quotas?start_date=2026-12-08&end_date=2026-12-08").json()
    q_card = next(q for q in q_resp["quotas"] if q["account_id"] == "dashscope-token-plan")
    assert q_card["is_subscription"] is True
    assert q_card["windows"][0]["limit_value"] == 800.0
    assert q_card["windows"][0]["unit"] == "cny"


def test_console_urls_default_and_api_payloads(tmp_path: Path):
    import yaml

    expected = {
        "codex-pro": "https://chatgpt.com/codex/settings/usage",
        "antigravity-plan": "https://one.google.com/settings",
        "kimi-code-sub": "https://www.kimi.com/code",
        "dashscope-token-plan": "https://bailian.console.aliyun.com/",
        "claude-sub": "https://claude.ai/settings/billing",
        "moonshot-api": "https://platform.moonshot.cn/",
        "deepseek-api": "https://platform.deepseek.com/usage",
        "gemini-api": "https://aistudio.google.com/app/usage",
        "openai-api": "https://platform.openai.com/settings/organization/billing/overview",
        "anthropic-api": "https://console.anthropic.com/settings/billing",
        "dashscope-api": "https://bailian.console.aliyun.com/",
        "xai-api": "https://console.x.ai/",
        "minimax-api": "https://platform.minimaxi.com/",
    }
    default_cfg = yaml.safe_load(Path("config.default.yaml").read_text(encoding="utf-8"))
    configured = {a["account_id"]: a.get("console_url") for a in default_cfg["accounts"]}
    assert configured == expected
    assert all(url.startswith("https://") for url in configured.values())

    client = _make_client(tmp_path)
    ingest = client.post(
        "/api/v1/ingest/batch",
        json={
            "events": [
                {
                    "event_id": "codex:console_url_1",
                    "agent_id": "codex",
                    "task_id": "codex:console_url_task",
                    "provider": "openai",
                    "model_raw": "gpt-6.2-sol",
                    "input_uncached": 100,
                    "cache_read": 0,
                    "output_total": 20,
                    "occurred_at": "2026-12-08T14:00:00Z",
                }
            ]
        },
    )
    assert ingest.status_code == 200

    params = {"start_date": "2026-12-08", "end_date": "2026-12-08"}
    quotas_resp = client.get("/api/v1/quotas", params=params)
    overview_resp = client.get("/api/v1/overview", params={**params, "include_diagnostics": "false"})
    breakdown_resp = client.get("/api/v1/cost-breakdown", params=params)
    assert quotas_resp.status_code == overview_resp.status_code == breakdown_resp.status_code == 200
    quotas_payload = quotas_resp.json()
    overview_payload = overview_resp.json()
    breakdown_payload = breakdown_resp.json()

    for payload in (quotas_payload, overview_payload):
        assert {q["account_id"]: q["console_url"] for q in payload["quotas"]} == expected
        for subscription in payload["cost_analysis"]["subscriptions"]:
            assert subscription["console_url"] == expected[subscription["account_id"]]
    for subscription in breakdown_payload["cost_analysis"]["subscriptions"]:
        assert subscription["console_url"] == expected[subscription["account_id"]]

    account_rows = quotas_payload["account_cost_breakdown"]
    assert len(account_rows) == 1
    assert account_rows[0]["account_id"] == "codex-pro"
    assert account_rows[0]["console_url"] == expected["codex-pro"]


def test_safe_console_url_rejects_unsafe_protocols():
    from backend.aggregator import _safe_console_url

    assert _safe_console_url("  https://platform.example.com/console  ") == "https://platform.example.com/console"
    assert _safe_console_url("http://localhost:8787") == "http://localhost:8787"
    for unsafe in (
        "javascript:alert(1)",
        "data:text/html,alert(1)",
        "ftp://example.com/file",
        "https://",
        "https://example.com/a path",
        "",
        None,
        123,
    ):
        assert _safe_console_url(unsafe) is None


def test_merge_missing_config_defaults_adds_console_url_without_overwrite(tmp_path: Path, monkeypatch):
    import yaml
    import backend.config as config_module

    default_root = tmp_path / "defaults"
    default_root.mkdir()
    (default_root / "config.default.yaml").write_text(
        yaml.safe_dump(
            {
                "accounts": [
                    {"account_id": "codex-pro", "console_url": "https://chatgpt.com/codex/settings/usage"},
                    {"account_id": "moonshot-api", "console_url": "https://platform.moonshot.cn/"},
                ]
            }
        ),
        encoding="utf-8",
    )
    runtime_path = tmp_path / "config.yaml"
    runtime_path.write_text(
        yaml.safe_dump(
            {
                "accounts": [
                    {
                        "account_id": "codex-pro",
                        "display_name": "保留我的自定义名称",
                        "console_url": "https://example.com/custom-console",
                    },
                    {"account_id": "moonshot-api", "display_name": "旧配置"},
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module, "APP_ROOT", default_root)

    orig_bytes = runtime_path.read_bytes()
    merged = config_module.load_config(tmp_path)
    accounts = {a["account_id"]: a for a in merged["accounts"]}
    assert accounts["codex-pro"]["console_url"] == "https://example.com/custom-console"
    assert accounts["codex-pro"]["display_name"] == "保留我的自定义名称"
    assert accounts["moonshot-api"]["console_url"] == "https://platform.moonshot.cn/"
    assert accounts["moonshot-api"]["display_name"] == "旧配置"
    # P0-2: Existing config.yaml must remain byte-identical on disk (in-memory default enrichment only)
    assert runtime_path.read_bytes() == orig_bytes


def test_v190_rollups_parity_claude_streaming_and_p0_fixes(tmp_path: Path):
    client = _make_client(tmp_path)
    db = client.app.state.db
    pricing = client.app.state.pricing

    # 1) P0 pricing fixes: gpt-6.3-astra rate_card, qwen4-max no false effort='max', AUD rate card conversion
    canon_astra, eff_astra = pricing.canonicalize_model("gpt-6.3-astra")
    assert canon_astra == "gpt-6.3-astra" and eff_astra is None
    assert not pricing.is_unpriced_fallback("gpt-6.3-astra")
    assert pricing.get_context_window("gpt-6.3-astra") == 475_000
    assert pricing.get_context_window("kimi-k3.1-pro") == 1_000_000

    canon_qwen, eff_qwen = pricing.canonicalize_model("qwen4-max")
    assert canon_qwen == "qwen4-max" and eff_qwen is None
    canon_qwen38, eff_qwen38 = pricing.canonicalize_model("qwen3.8-max")
    assert canon_qwen38 == "qwen3.8-max" and eff_qwen38 is None

    pricing.models["aud-test-model"] = {"currency": "AUD", "input": 15.4, "cache_read": 1.54, "output": 30.8}
    aud_cost, _, _ = pricing.compute_cost("aud-test-model", 1_000_000, 0, 0, 0, "2026-12-10T02:00:00Z")
    assert abs(aud_cost - (15.4 / pricing.fx_aud)) < 1e-4

    # 2) Claude streaming completion update + 3-level subagent folding + projects api/sub split + rollup parity
    r1 = client.post(
        "/api/v1/ingest/batch",
        json={
            "tasks": [
                {"task_id": "claude:root", "agent_id": "claude", "title": "Root Task", "project_name": "Proj3L", "status": "completed", "started_at": "2026-12-10T01:00:00Z", "last_active_at": "2026-12-10T01:10:00Z"},
                {"task_id": "claude:child", "agent_id": "claude", "parent_task_id": "claude:root", "trigger_source": "subagent", "title": "Child Task", "project_name": "Proj3L", "status": "completed", "started_at": "2026-12-10T01:02:00Z", "last_active_at": "2026-12-10T01:08:00Z"},
                {"task_id": "claude:grandchild", "agent_id": "claude", "parent_task_id": "claude:child", "trigger_source": "subagent", "title": "Grandchild Task", "project_name": "Proj3L", "status": "completed", "started_at": "2026-12-10T01:03:00Z", "last_active_at": "2026-12-10T01:06:00Z"},
            ],
            "events": [
                {
                    "event_id": "claude:stream_req_1",
                    "agent_id": "claude",
                    "task_id": "claude:root",
                    "provider": "anthropic",
                    "model_raw": "claude-opus-4-8",
                    "input_uncached": 1000,
                    "cache_read": 9000,
                    "output_total": 40,
                    "occurred_at": "2026-12-10T01:00:00Z",
                },
                {
                    "event_id": "claude:child_1",
                    "agent_id": "claude",
                    "task_id": "claude:child",
                    "provider": "anthropic",
                    "model_raw": "claude-opus-4-8",
                    "input_uncached": 2000,
                    "cache_read": 0,
                    "output_total": 500,
                    "occurred_at": "2026-12-10T01:02:00Z",
                },
                {
                    "event_id": "claude:grandchild_1",
                    "agent_id": "claude",
                    "task_id": "claude:grandchild",
                    "provider": "anthropic",
                    "model_raw": "claude-opus-4-8",
                    "input_uncached": 3000,
                    "cache_read": 0,
                    "output_total": 500,
                    "occurred_at": "2026-12-10T01:04:00Z",
                },
            ],
        },
    )
    assert r1.status_code == 200 and r1.json()["inserted_events"] == 3

    # Final streaming chunk for claude:stream_req_1 arrives with higher output_total (40 -> 500)
    r2 = client.post(
        "/api/v1/ingest/batch",
        json={
            "events": [
                {
                    "event_id": "claude:stream_req_1",
                    "agent_id": "claude",
                    "task_id": "claude:root",
                    "provider": "anthropic",
                    "model_raw": "claude-opus-4-8",
                    "input_uncached": 1000,
                    "cache_read": 9000,
                    "output_total": 500,
                    "stop_reason": "end_turn",
                    "occurred_at": "2026-12-10T01:00:05Z",
                }
            ]
        },
    )
    assert r2.status_code == 200 and r2.json()["enriched_events"] == 1

    # Verify exact rollup parity after streaming delta update!
    with db.read_conn() as conn:
        raw_s = conn.execute("SELECT COUNT(*) r, SUM(total_tokens) t, SUM(output_total) o, SUM(cost_usd) c FROM usage_events").fetchone()
        dr_s = conn.execute("SELECT SUM(req_count) r, SUM(total_tokens) t, SUM(output_total) o, SUM(cost_usd) c FROM daily_rollup").fetchone()
        tdr_s = conn.execute("SELECT SUM(req_count) r, SUM(total_tokens) t, SUM(output_total) o, SUM(cost_usd) c FROM task_daily_rollup").fetchone()
    assert raw_s["r"] == dr_s["r"] == tdr_s["r"] == 3
    assert raw_s["o"] == dr_s["o"] == tdr_s["o"] == 1500
    assert raw_s["t"] == dr_s["t"] == tdr_s["t"] == 10_500 + 2_500 + 3_500
    assert abs(raw_s["c"] - dr_s["c"]) < 1e-5 and abs(raw_s["c"] - tdr_s["c"]) < 1e-5

    # 3-level subagent folding must preserve grandchild inside root!
    t_res = client.get("/api/v1/tasks?start_date=2026-12-10&end_date=2026-12-10&collapse_subagents=true").json()
    assert t_res["total_count"] == 1
    assert t_res["tasks"][0]["task_id"] == "claude:root"
    assert t_res["tasks"][0]["child_count"] == 2
    assert t_res["tasks"][0]["total_tokens"] == 16_500

    # list_projects must expose api_cost_usd & sub_equiv_usd
    p_res = client.get("/api/v1/projects?start_date=2026-12-10&end_date=2026-12-10").json()
    p0 = p_res["projects"][0]
    assert "api_cost_usd" in p0 and "sub_equiv_usd" in p0
    assert p0["sub_equiv_usd"] > 0 and p0["api_cost_usd"] == 0.0

    # 3) quota_latest throttling skips redundant unchanged non-calibrated snapshots within 600s (via internal db.ingest_batch)
    from backend.models import IngestBatchRequest

    q_snap_1 = {
        "account_id": "deepseek-api",
        "window_name": "balance",
        "used_value": 0.0,
        "remaining_value": 100.0,
        "unit": "cny",
        "source_kind": "exact_api",
        "observed_at": "2026-12-10T02:00:00Z",
    }
    q_snap_2 = {**q_snap_1, "observed_at": "2026-12-10T02:02:00Z"}  # identical values, 120s later -> throttled!
    q_snap_3 = {**q_snap_1, "remaining_value": 95.0, "observed_at": "2026-12-10T02:03:00Z"}  # value changed -> inserted!
    assert db.ingest_batch(IngestBatchRequest.model_validate({"quotas": [q_snap_1]}))["inserted_quotas"] == 1
    assert db.ingest_batch(IngestBatchRequest.model_validate({"quotas": [q_snap_2]}))["inserted_quotas"] == 0
    assert db.ingest_batch(IngestBatchRequest.model_validate({"quotas": [q_snap_3]}))["inserted_quotas"] == 1
    with db.read_conn() as conn:
        ql = conn.execute("SELECT remaining_value FROM quota_latest WHERE account_id='deepseek-api' AND window_name='balance'").fetchone()
    assert float(ql["remaining_value"]) == 95.0

    # 4) Diagnostics Grade D reachable under severe multi-dimension failure
    bad_events = []
    for i in range(25):
        bad_events.append(
            {
                "event_id": f"bad:e{i}",
                "agent_id": "hanako",
                "task_id": f"hanako:bad_{i % 5}",
                "provider": "openai",
                "model_raw": "gpt-6.3-astra",
                "call_category": "automation",
                "input_uncached": 80_000,
                "cache_read": 0,
                "output_total": 50,
                "context_tokens": 420_000,
                "duration_ms": 30_000,
                "status": "error" if i < 6 else "ok",
                "occurred_at": f"2026-12-11T01:{i:02d}:00Z",
            }
        )
    client.post("/api/v1/ingest/batch", json={"events": bad_events})
    diag_bad = client.get("/api/v1/diagnostics?start_date=2026-12-11&end_date=2026-12-11").json()
    assert diag_bad["health_score"] < 60
    assert diag_bad["grade"] == "D"



def test_bundle_search_parity_local_midnight_and_evidence(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    tid = "hanako:focus"
    payload = {
        "tasks": [dict(task_id=tid, agent_id="hanako", title="风电与财务测算",
                       workspace_path="/work/solar", project_name="Agent Usage Hub")],
        "events": [dict(event_id=f"focus-{i}", task_id=tid, agent_id="hanako", provider="openai",
                        account_id="openai-api", model_raw=model, input_uncached=100, cost_usd=2.0,
                        occurred_at=ts) for i, (model, ts) in enumerate([
                            ("gpt-6.2-astra", "2026-12-02T15:59:59Z"),
                            ("gemini-4-hydrogen", "2026-12-02T16:00:00Z")])],
    }
    assert client.post("/api/v1/ingest/batch", json=payload).status_code == 200
    for query in ["gpt-6.2-astra", "风电 财务", "风电测算", "auh solar", "usgae", "无关、风电", "%"]:
        for day in ["2026-12-02", "2026-12-03", "all"]:
            dates = dict(start_date=day, end_date=day)
            listed = client.get("/api/v1/tasks", params=dict(search=query, **dates)).json()["tasks"]
            analysis = client.post("/api/v1/bundles/analyze", json=dict(keyword_query=query, **dates)).json()
            assert [t["task_id"] for t in analysis["tasks"]] == [t["task_id"] for t in listed], (query, day)
            assert analysis["totals"]["total_tokens"] == sum(t["total_tokens"] for t in listed)
    result = client.post("/api/v1/bundles/analyze", json=dict(
        task_ids=[tid], keyword_query="风电 gpt-6.2-astra")).json()
    assert result["totals"]["active_days"] == 2 and result["totals"]["requests"] == 2
    assert result["tasks"][0]["match_source"] == "both"
    assert [m["field"] for m in result["tasks"][0]["match_evidence"]] == ["title", "model"]
    assert result["selection_scope"]["timezone"] == "Asia/Shanghai"
    assert client.post("/api/v1/bundles/analyze", json=dict(keyword_query="、 | ")).json()["tasks"] == []


def test_bundle_deep_descendants_exclusion_and_overlap(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    ids = [f"codex:node{i}" for i in range(9)]
    payload = {
        "tasks": [dict(task_id=t, agent_id="codex", title="专题" if i in (0, 2) else "子任务",
                       parent_task_id=ids[i-1] if i else None) for i, t in enumerate(ids)],
        "events": [dict(event_id=f"tree-{i}", task_id=t, agent_id="codex", provider="openai",
                        account_id="codex-pro", model_raw="gpt-6.2-sol", input_uncached=100, cost_usd=1.0,
                        occurred_at=f"2026-12-02T01:0{i}:00Z") for i, t in enumerate(ids)],
    }
    assert client.post("/api/v1/ingest/batch", json=payload).status_code == 200

    def analyze(**extra):
        return client.post("/api/v1/bundles/analyze", json=dict(
            task_ids=[ids[0], ids[2]], keyword_query="专题", **extra)).json()

    result = analyze()
    t = result["totals"]
    assert (t["matched_root_tasks"], t["expanded_child_tasks"], t["requests"]) == (1, 8, 9)
    assert t["sub_equiv_usd"] == t["total_equiv_usd"] == 9.0
    assert t["total_tokens"] == result["tasks"][0]["total_tokens"] == 900
    assert analyze(include_children=False)["totals"]["requests"] == 2
    assert analyze(exclude_task_ids=[ids[2]])["totals"]["requests"] == 2
    assert analyze(exclude_task_ids=[ids[1]])["totals"]["requests"] == 8
    assert analyze(task_time_windows={ids[2]: {"start_at": "2026-12-02T01:08:00Z"}})["totals"]["requests"] == 3


def test_bundle_explicit_clear_overrides_saved_selection_and_one_sided_date(tmp_path: Path):
    client = _make_client(tmp_path)
    ids = ["codex:a", "codex:b"]
    payload = {
        "tasks": [dict(task_id=t, agent_id="codex", title=t) for t in ids],
        "events": [dict(event_id=f"saved-{i}", task_id=t, agent_id="codex", input_uncached=100,
                        occurred_at=f"2026-12-0{i+2}T01:00:00Z") for i, t in enumerate(ids)],
    }
    assert client.post("/api/v1/ingest/batch", json=payload).status_code == 200
    bid = client.post("/api/v1/bundles", json=dict(
        name="Saved", task_ids=ids[:1], keyword_query=ids[1])).json()["bundle"]["bundle_id"]

    def analyze(**override):
        data = client.post("/api/v1/bundles/analyze", json=dict(bundle_id=bid, **override)).json()
        return sorted(t["task_id"] for t in data["tasks"])

    assert analyze(task_ids=[]) == ids[1:]
    assert analyze(keyword_query="") == ids[:1]
    assert analyze(task_ids=[], keyword_query="") == []
    assert analyze(start_date="2026-12-03") == ids[1:]
    assert analyze(end_date="2026-12-02") == ids[:1]
    assert analyze() == ids


def test_task_cycle_has_one_owner_in_search_and_in_bundle(tmp_path: Path):
    client = _make_client(tmp_path)
    ids = ["codex:a", "codex:b"]
    payload = {
        "tasks": [dict(task_id=t, agent_id="codex", title="循环", parent_task_id=ids[1-i])
                  for i, t in enumerate(ids)],
        "events": [dict(event_id=f"cycle-{i}", task_id=t, agent_id="codex", input_uncached=100,
                        occurred_at="2026-12-02T01:00:00Z") for i, t in enumerate(ids)],
    }
    assert client.post("/api/v1/ingest/batch", json=payload).status_code == 200
    listed = client.get("/api/v1/tasks", params=dict(search="循环", start_date="all")).json()
    bundle = client.post("/api/v1/bundles/analyze", json=dict(keyword_query="循环")).json()
    for result in (listed, bundle):
        assert [(t["task_id"], t["total_tokens"]) for t in result["tasks"]] == [(ids[0], 200)]


def test_task_cost_rounds_only_after_folding(tmp_path: Path):
    client = _make_client(tmp_path, _synthetic_billing_accounts())
    ids = [f"hanako:round{i}" for i in range(9)]
    accounts = ["openai-api", "gemini-api", "codex-pro"] * 3
    data = {
        "tasks": [dict(task_id=t, agent_id="hanako", parent_task_id=ids[0] if i else None)
                  for i, t in enumerate(ids)],
        "events": [dict(event_id=f"fold-{i}", task_id=t, agent_id="hanako", provider="openai",
                        model_raw="gpt-6.2-sol", account_id=accounts[i], input_uncached=100, cost_usd=.00004,
                        cache_savings_usd=.00004, occurred_at="2026-12-02T01:00:00Z")
                   for i, t in enumerate(ids)],
    }
    assert client.post("/api/v1/ingest/batch", json=data).status_code == 200
    root = client.get("/api/v1/tasks", params=dict(start_date="all")).json()["tasks"][0]
    total = client.post("/api/v1/bundles/analyze", json={"task_ids": ids[:1]}).json()["totals"]
    assert root["requests"] == total["requests"] == 9
    assert root["cost_usd"] == total["total_equiv_usd"] == .0004
    assert root["cache_savings_usd"] == total["cache_savings_usd"]
    assert root["api_cost_usd"] == total["api_cash_usd"] == .0001
    assert root["credit_covered_usd"] == total["credit_covered_usd"] == .0001
    assert root["sub_equiv_usd"] == total["sub_equiv_usd"] == .0001


def test_bundle_child_only_window_does_not_count_empty_parent(tmp_path: Path):
    client = _make_client(tmp_path)
    parent, child = "codex:root", "codex:worker"
    data = {
        "tasks": [dict(task_id=parent, agent_id="codex"),
                  dict(task_id=child, agent_id="codex", parent_task_id=parent)],
        "events": [dict(event_id=f"slice-{i}", task_id=child if i else parent, agent_id="codex",
                        input_uncached=100, occurred_at="2026-12-02T01:00:00Z") for i in range(12)],
    }
    assert client.post("/api/v1/ingest/batch", json=data).status_code == 200
    windows = {parent: dict(start_at="2026-12-02T02:00:00Z"), child: dict(start_at="2026-12-02T01:00:00Z")}
    result = client.post("/api/v1/bundles/analyze", json=dict(task_ids=[parent], task_time_windows=windows)).json()
    totals = result["totals"]
    assert totals["requests"] == 11 and totals["total_tokens"] == 1100
    assert result["tasks"][0]["task_id"] == parent and result["tasks"][0]["child_count"] == 1
    assert totals["total_tasks_with_children"] == 1
