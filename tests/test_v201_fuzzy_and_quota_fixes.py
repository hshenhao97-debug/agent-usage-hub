"""Tests for v2.0.1 fuzzy/penetrating search and Codex/Kimi subscription quota fixes (OSS-clean)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.adapters.codex import CodexAdapter
from backend.adapters.quotas import QuotaPoller
from backend.aggregator import UsageAggregator
from backend.config import format_utc, load_config
from backend.db import UsageDatabase
from backend.fuzzy_search import (
    compile_query,
    match_compiled_doc,
    match_compiled_with_evidence,
    match_query,
    prepare_doc,
)
from backend.models import IngestBatchRequest, QuotaSnapshotIn, TaskUpsert, UsageEventIn
from backend.pricing import PricingEngine
from backend.work_ledger.service import WorkLedgerService


def test_fuzzy_search_cjk_subsequence_or_and_acronym_and_typo():
    fields = ["先进复合材料 (ACM) 深度行业研究与供需成本模型", "产业研究与项目尽调", "res_acm_model"]
    assert match_query("复材模型", fields) > 0.0
    assert match_query("复合 成本", fields) > 0.0
    assert match_query("陶瓷 | 复合材料", fields) > 0.0
    assert match_query("acm", fields) > 0.0
    assert match_query("完全无关词", fields) == 0.0

    eng_fields = ["Agent Usage Hub", "MyWorkSpace Dashboard", "gpt-6.3-astra"]
    assert match_query("auh", eng_fields) > 0.0
    assert match_query("mws", eng_fields) > 0.0
    assert match_query("myworkspace", eng_fields) > 0.0
    assert match_query("dashbord", eng_fields) > 0.0  # 1-edit deletion
    assert match_query("usgae", eng_fields) > 0.0  # 1 adjacent transposition
    assert match_query("auh unrelated", eng_fields) == 0.0


def test_compiled_fuzzy_search_parity_and_evidence():
    named_fields = [
        ("title", "光伏运维平台 | 先进复合材料 (ACM) 深度研究"),
        ("project_name", "能源运营管理系统"),
        ("workspace_path", "work/energy-operations-hub"),
        ("task_id", "codex:t-energy-01"),
        ("model", "gpt-6.3-astra"),
    ]
    doc_fields = [v for _, v in named_fields]
    doc = prepare_doc(named_fields)
    queries = [
        "光运",
        "光运，能源运营，operations",
        "复材研究",
        "acm",
        "eoh",
        "operatons",
        "codex:t-energy-01",
        "gpt-6.3",
        "光运 | 完全不存在的词",
        "完全无关词xyz",
        "光运 不存在的词",
    ]
    for q in queries:
        legacy = match_query(q, doc_fields)
        cq = compile_query(q)
        fast = match_compiled_doc(cq, doc)
        ev_list = match_compiled_with_evidence(cq, doc)
        assert (fast > 0.0) == (legacy > 0.0), f"mismatch on query={q!r}: legacy={legacy}, fast={fast}"
        assert bool(ev_list) == (legacy > 0.0), f"evidence mismatch on query={q!r}: ev={ev_list}"
        if legacy > 0.0:
            assert all("term" in item and "field" in item and item["score"] > 0.0 for item in ev_list)
        else:
            assert ev_list == []
    # Platform-prefixed task ID must require literal match (1-edit typo rejected)
    assert match_compiled_with_evidence(compile_query("codex:t-energy-02"), doc) == []


def test_list_tasks_fuzzy_search(tmp_path: Path):
    db = UsageDatabase(data_dir=tmp_path, timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path))
    try:
        now_s = format_utc(datetime.now(timezone.utc))
        db.ingest_batch(
            IngestBatchRequest(
                tasks=[
                    TaskUpsert(
                        task_id="codex:t-wind",
                        agent_id="codex",
                        title="70万风电+30万光伏可研与财务测算",
                        status="completed",
                        active_model="gpt-6.3-astra",
                        project_name="新能源测算",
                        workspace_path="/work/wind-solar-model",
                        started_at=now_s,
                        last_active_at=now_s,
                    ),
                    TaskUpsert(
                        task_id="hanako:t-hub",
                        agent_id="hanako",
                        title="Agent Usage Hub Telemetry Audit",
                        status="completed",
                        active_model="kimi-k3.1-pro",
                        project_name="agent-usage-hub",
                        workspace_path="/work/agent-usage-hub",
                        started_at=now_s,
                        last_active_at=now_s,
                    ),
                ],
                events=[
                    UsageEventIn(
                        event_id="ev-wind-1",
                        agent_id="codex",
                        task_id="codex:t-wind",
                        provider="openai-codex",
                        model_raw="gpt-6.3-astra",
                        input_uncached=500,
                        output_total=200,
                        total_tokens=700,
                        occurred_at=now_s,
                    ),
                    UsageEventIn(
                        event_id="ev-hub-1",
                        agent_id="hanako",
                        task_id="hanako:t-hub",
                        provider="kimi-coding",
                        model_raw="kimi-k3.1-pro",
                        input_uncached=400,
                        output_total=100,
                        total_tokens=500,
                        occurred_at=now_s,
                    ),
                ],
            )
        )
        agg = UsageAggregator(db)
        assert [t["task_id"] for t in agg.list_tasks(start_date="all", end_date="all", search="风电测算")["tasks"]] == ["codex:t-wind"]
        assert [t["task_id"] for t in agg.list_tasks(start_date="all", end_date="all", search="风电 财务")["tasks"]] == ["codex:t-wind"]
        assert [t["task_id"] for t in agg.list_tasks(start_date="all", end_date="all", search="auh")["tasks"]] == ["hanako:t-hub"]
        assert [t["task_id"] for t in agg.list_tasks(start_date="all", end_date="all", search="telemety")["tasks"]] == ["hanako:t-hub"]
        assert len(agg.list_tasks(start_date="all", end_date="all", search="风电 | auh")["tasks"]) == 2
        assert [t["task_id"] for t in agg.list_tasks(start_date="all", end_date="all", search="kimi-k3.1")["tasks"]] == ["hanako:t-hub"]
    finally:
        db.close()


def test_work_ledger_penetrating_fuzzy_search(tmp_path: Path):
    (tmp_path / "work_catalog.yaml").write_text(
        "\n".join(
            [
                "work_items:",
                "  - work_id: proj-alpha",
                "    sector: 深度研究板块",
                "    name: 先进陶瓷材料深度调研",
                "    priority: 95",
                "    content_patterns: ['氮化硅', '陶瓷']",
                "  - work_id: unclassified-pool",
                "    sector: Unclassified",
                "    name: Unclassified",
                "    priority: 0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    db = UsageDatabase(data_dir=tmp_path, timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path))
    try:
        now_s = format_utc(datetime.now(timezone.utc))
        db.ingest_batch(
            IngestBatchRequest(
                tasks=[
                    TaskUpsert(
                        task_id="codex:t-cer",
                        agent_id="codex",
                        title="核查氮化硅基板良率与下游客户",
                        status="completed",
                        active_model="gpt-6.3-astra",
                        started_at=now_s,
                        last_active_at=now_s,
                    )
                ],
                events=[
                    UsageEventIn(
                        event_id="ev-cer-1",
                        agent_id="codex",
                        task_id="codex:t-cer",
                        provider="openai-codex",
                        model_raw="gpt-6.3-astra",
                        input_uncached=1000,
                        output_total=500,
                        total_tokens=1500,
                        occurred_at=now_s,
                    )
                ],
            )
        )
        svc = WorkLedgerService(tmp_path, db=db, sources={})
        try:
            svc.refresh(full=True)
            # 1. CJK tight-span subsequence on project title
            r1 = svc.get_ledger(search="陶瓷调研")
            assert [i["work_id"] for i in r1["items"]] == ["proj-alpha"]
            # 2. Penetrating search into underlying task title ("氮化硅")
            r2 = svc.get_ledger(search="氮化硅 良率")
            assert [i["work_id"] for i in r2["items"]] == ["proj-alpha"]
            # 3. Search by sector name
            r3 = svc.get_ledger(search="深度研究板块")
            assert [i["work_id"] for i in r3["items"]] == ["proj-alpha"]
            # 4. Unmatched returns empty with valid conservation totals
            r4 = svc.get_ledger(search="不存在的项目关键字xyz")
            assert r4["items"] == []
            assert r4["totals"]["conservation_ok"] is True

            # 5. Subsequent refresh with newly ingested task invalidates cached search index
            db.ingest_batch(
                IngestBatchRequest(
                    tasks=[
                        TaskUpsert(
                            task_id="codex:t-cer-2",
                            agent_id="codex",
                            title="补充热导率测试与陶瓷烧结工艺对比",
                            status="completed",
                            active_model="gpt-6.3-astra",
                            started_at=now_s,
                            last_active_at=now_s,
                        )
                    ],
                    events=[
                        UsageEventIn(
                            event_id="ev-cer-2",
                            agent_id="codex",
                            task_id="codex:t-cer-2",
                            provider="openai-codex",
                            model_raw="gpt-6.3-astra",
                            input_uncached=300,
                            output_total=100,
                            total_tokens=400,
                            occurred_at=now_s,
                        )
                    ],
                )
            )
            svc.refresh(full=True)
            r5 = svc.get_ledger(search="烧结工艺")
            assert [i["work_id"] for i in r5["items"]] == ["proj-alpha"]
        finally:
            svc.close()
    finally:
        db.close()


def test_codex_numeric_unix_resets_at_parsed(tmp_path: Path):
    codex_home = tmp_path / ".codex"
    d = codex_home / "sessions" / "2026" / "12" / "13"
    d.mkdir(parents=True, exist_ok=True)
    rollout = d / "rollout-2026-12-13T16-00-00-codex-reset-epoch.jsonl"
    epoch_sec = 1797665167  # 2026-12-19T07:26:07Z
    lines = [
        {"timestamp": "2026-12-13T08:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": "codex-reset-epoch"}},
        {
            "timestamp": "2026-12-13T08:00:05Z",
            "ordinal": 1,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": None,
                "rate_limits": {
                    "limit_id": "codex",
                    "plan_type": "pro",
                    "primary": {"used_percent": 76.0, "window_minutes": 10080, "resets_at": epoch_sec},
                    "secondary": None,
                },
            },
        },
    ]
    rollout.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    db = UsageDatabase(data_dir=tmp_path / "data", timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path / "data"))
    try:
        batch = CodexAdapter(codex_home=codex_home).sync(db, backfill_days=7)
        assert len(batch.quotas) == 1
        q = batch.quotas[0]
        assert q.window_name == "7d_weekly"
        assert q.used_value == 76.0
        assert q.remaining_value == 24.0
        assert q.resets_at == "2026-12-19T07:26:07.000Z"
    finally:
        db.close()


def test_kimi_code_poller_falls_back_from_401_oauth_to_provider_key_and_computes_remaining(tmp_path: Path, monkeypatch):
    cfg = load_config(tmp_path)
    cfg["accounts"] = [
        {
            "account_id": "kimi-code-sub",
            "platform": "moonshot",
            "display_name": "Kimi Code Sub",
            "plan_type": "subscription",
            "billing_mode": "window_percent",
            "quota_source": "kimi_code_api",
        }
    ]
    qp = QuotaPoller(cfg)
    try:
        monkeypatch.setattr(qp, "_load_hanako_provider_keys", lambda: {"kimi-coding": "sk-valid-long-lived"})
        monkeypatch.setattr(qp, "_load_kimi_code_tokens", lambda pkeys=None: ["expired-jwt", "sk-valid-long-lived"])

        class _FakeResp:
            def __init__(self, code: int, payload: dict):
                self.status_code = code
                self._payload = payload

            def json(self):
                return self._payload

        calls = []

        def _fake_get(url, headers=None):
            auth = (headers or {}).get("Authorization", "")
            calls.append(auth)
            if "expired-jwt" in auth:
                return _FakeResp(401, {"error": {"message": "expired"}})
            return _FakeResp(
                200,
                {
                    "usage": {"limit": "100", "used": "100", "resetTime": "2026-12-14T04:21:45.728Z"},
                    "limits": [
                        {
                            "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                            "detail": {"limit": "100", "remaining": "65", "resetTime": "2026-12-13T14:00:00Z"},
                        }
                    ],
                },
            )

        monkeypatch.setattr(qp._client, "get", _fake_get)
        snaps, statuses = qp.poll_all_with_status()
        assert statuses["kimi_code"] == "ok"
        assert len(calls) == 2
        by_win = {s.window_name: s for s in snaps}
        assert by_win["7d_weekly"].used_value == 100.0
        assert by_win["7d_weekly"].remaining_value == 0.0
        assert by_win["5h_rolling"].used_value == 35.0
        assert by_win["5h_rolling"].remaining_value == 65.0
    finally:
        qp.close()


def test_retired_ancient_short_window_does_not_poison_fresh_weekly_window(tmp_path: Path):
    cfg = load_config(tmp_path)
    cfg["accounts"] = [
        {
            "account_id": "codex-pro",
            "platform": "openai",
            "display_name": "Codex Pro",
            "plan_type": "pro",
            "billing_mode": "window_percent",
            "quota_source": "codex_embedded",
            "linked_agents": ["codex"],
        }
    ]
    db = UsageDatabase(data_dir=tmp_path, timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path))
    try:
        db.sync_accounts_from_config(cfg["accounts"])
        now = datetime.now(timezone.utc)
        ancient_obs = format_utc(now - timedelta(days=90))
        ancient_reset = format_utc(now - timedelta(days=90) + timedelta(hours=5))
        fresh_obs = format_utc(now - timedelta(minutes=2))
        fresh_reset = format_utc(now + timedelta(days=5))
        db.ingest_batch(
            IngestBatchRequest(
                quotas=[
                    QuotaSnapshotIn(
                        account_id="codex-pro",
                        window_name="5h_rolling",
                        used_value=0.0,
                        limit_value=100.0,
                        remaining_value=100.0,
                        unit="percent",
                        resets_at=ancient_reset,
                        source_kind="embedded_log",
                        observed_at=ancient_obs,
                    ),
                    QuotaSnapshotIn(
                        account_id="codex-pro",
                        window_name="7d_weekly",
                        used_value=76.0,
                        limit_value=100.0,
                        remaining_value=24.0,
                        unit="percent",
                        resets_at=fresh_reset,
                        source_kind="embedded_log",
                        observed_at=fresh_obs,
                    ),
                ]
            )
        )
        agg = UsageAggregator(db)
        q = next(x for x in agg.get_quotas_summary() if x["account_id"] == "codex-pro")
        assert [w["window_name"] for w in q["windows"]] == ["7d_weekly"]
        assert q["confidence_tier"] == "cli_calibrated"
        assert q["evidence_state"] == "stable"
    finally:
        db.close()


def test_task_bundle_prorates_subscription_cash_consistent_with_overview(tmp_path: Path):
    from backend.config import get_zone

    cfg = load_config(tmp_path)
    today_d = datetime.now(get_zone("Asia/Shanghai")).date()
    month_start = today_d.replace(day=1).isoformat()
    today_iso = datetime(today_d.year, today_d.month, today_d.day, 12, 0, tzinfo=get_zone("Asia/Shanghai")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg["accounts"] = [
        {
            "account_id": "codex-pro",
            "platform": "openai",
            "display_name": "Codex Pro",
            "plan_type": "pro",
            "billing_mode": "window_percent",
            "quota_source": "codex_embedded",
            "linked_agents": ["codex"],
            "monthly_fee": 200.0,
            "fee_currency": "USD",
            "fee_configured": True,
            "active_from": month_start,
        },
        {
            "account_id": "deepseek-api",
            "platform": "deepseek",
            "display_name": "DeepSeek API",
            "plan_type": "api_payg",
            "billing_mode": "pay_as_you_go",
            "linked_agents": ["hanako"],
        },
    ]
    db = UsageDatabase(data_dir=tmp_path, timezone_name="Asia/Shanghai", pricing=PricingEngine(tmp_path))
    try:
        db.sync_accounts_from_config(cfg["accounts"])
        db.ingest_batch(
            IngestBatchRequest(
                tasks=[
                    TaskUpsert(
                        task_id="codex:alpha",
                        agent_id="codex",
                        title="Alpha solar analytics",
                        status="completed",
                        active_model="gpt-6.3-astra",
                        started_at=today_iso,
                        last_active_at=today_iso,
                    ),
                    TaskUpsert(
                        task_id="codex:beta",
                        agent_id="codex",
                        title="Beta grid forecast",
                        status="completed",
                        active_model="gpt-6.3-astra",
                        started_at=today_iso,
                        last_active_at=today_iso,
                    ),
                    TaskUpsert(
                        task_id="hanako:alpha-api",
                        agent_id="hanako",
                        title="Alpha API helper",
                        status="completed",
                        active_model="deepseek-v4-flash",
                        started_at=today_iso,
                        last_active_at=today_iso,
                    ),
                ],
                events=[
                    UsageEventIn(
                        event_id="ev-alpha-sub",
                        agent_id="codex",
                        task_id="codex:alpha",
                        account_id="codex-pro",
                        provider="openai-codex",
                        model_raw="gpt-6.3-astra",
                        input_uncached=1_000_000,
                        output_total=500_000,
                        total_tokens=1_500_000,
                        reported_cost_usd=30.0,
                        pricing_tier="subscription_equiv",
                        occurred_at=today_iso,
                    ),
                    UsageEventIn(
                        event_id="ev-beta-sub",
                        agent_id="codex",
                        task_id="codex:beta",
                        account_id="codex-pro",
                        provider="openai-codex",
                        model_raw="gpt-6.3-astra",
                        input_uncached=3_000_000,
                        output_total=1_500_000,
                        total_tokens=4_500_000,
                        reported_cost_usd=90.0,
                        pricing_tier="subscription_equiv",
                        occurred_at=today_iso,
                    ),
                    UsageEventIn(
                        event_id="ev-alpha-api",
                        agent_id="hanako",
                        task_id="hanako:alpha-api",
                        account_id="deepseek-api",
                        provider="deepseek",
                        model_raw="deepseek-v4-flash",
                        input_uncached=200_000,
                        output_total=100_000,
                        total_tokens=300_000,
                        reported_cost_usd=5.0,
                        pricing_tier="standard",
                        occurred_at=today_iso,
                    ),
                ],
            )
        )
        agg = UsageAggregator(db)
        ov = agg.get_overview(start_date=month_start, end_date=today_d.isoformat())
        expected_sub_fixed = ov["kpi"]["fixed_subscription_usd"]
        assert expected_sub_fixed > 0

        b_alpha = agg.analyze_task_bundle(keyword_query="alpha", start_date="all", end_date="all")
        b_beta = agg.analyze_task_bundle(keyword_query="beta", start_date="all", end_date="all")
        ta, tb = b_alpha["totals"], b_beta["totals"]

        # Exact 1:3 monthly subscription cash split conserving Overview fixed_subscription_usd
        assert abs((ta["sub_cash_alloc_usd"] + tb["sub_cash_alloc_usd"]) - expected_sub_fixed) < 1e-2
        assert abs(ta["sub_cash_alloc_usd"] - expected_sub_fixed * 0.25) < 1e-2
        assert abs(tb["sub_cash_alloc_usd"] - expected_sub_fixed * 0.75) < 1e-2

        # Total cash = API cash + prorated subscription cash, conserving Overview totals
        assert abs(ta["api_cash_usd"] - ov["kpi"]["api_cost_usd"]) < 1e-4
        assert abs(ta["total_cash_usd"] - (ta["api_cash_usd"] + ta["sub_cash_alloc_usd"])) < 1e-3
        assert abs((ta["total_cash_usd"] + tb["total_cash_usd"]) - ov["kpi"]["total_cash_usd"]) < 1e-2
        assert ta["sub_roi_multiple"] is not None and ta["sub_roi_multiple"] > 0

        # Agent, model, daily, and task breakdowns also expose prorated cash
        assert abs(sum(a["sub_cash_alloc_usd"] for a in b_alpha["by_agent"]) - ta["sub_cash_alloc_usd"]) < 1e-3
        assert abs(sum(m["total_cash_usd"] for m in b_alpha["by_model"]) - ta["total_cash_usd"]) < 1e-3
        assert abs(sum(d["total_cash_usd"] for d in b_alpha["daily_series"]) - ta["total_cash_usd"]) < 1e-3
        assert abs(sum(tk["total_cash_usd"] for tk in b_alpha["tasks"]) - ta["total_cash_usd"]) < 1e-3
    finally:
        db.close()
