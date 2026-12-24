"""Unit & integration tests for Alibaba Bailian Token Plan official CLI quota integration (OSS-clean)."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import yaml
from fastapi.testclient import TestClient

from backend.adapters import quotas as quotas_mod
from backend.adapters.quotas import QuotaPoller
from backend.app import create_app
from backend.config import format_utc, load_config
from backend.models import IngestBatchRequest, QuotaSnapshotIn, UsageEventIn


def _bailian_cfg(tmp_path: Path, quota_source: str = "bailian_token_plan_cli", **collector_kw) -> dict:
    cfg = load_config(tmp_path)
    cfg["collector"] = {**(cfg.get("collector") or {}), **collector_kw}
    cfg["accounts"] = [
        {
            "account_id": "dashscope-token-plan",
            "platform": "alibaba",
            "display_name": "Alibaba Bailian Token Plan",
            "plan_type": "subscription",
            "billing_mode": "budget_estimate",
            "currency": "CNY",
            "monthly_budget": 800.0,
            "linked_agents": ["hanako"],
            "routing": {"providers": ["dashscope-coding", "dashscope-token-plan"]},
            "quota_source": quota_source,
            "monthly_fee": 132.0,
            "fee_currency": "CNY",
            "fee_configured": True,
            "subscription_status": "active",
        }
    ]
    return cfg


def _proc(rc: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def test_bailian_cli_normal_parse_and_stderr_isolation(tmp_path: Path, monkeypatch):
    cfg = _bailian_cfg(tmp_path, bailian_cli_cache_ttl_seconds=300.0)
    qp = QuotaPoller(cfg)
    seen_calls: list[dict] = []
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: ["node", "bailian.mjs"])

    def _fake_run(cmd, **kwargs):
        seen_calls.append({"cmd": cmd, "kwargs": kwargs})
        return _proc(
            rc=0,
            stdout=json.dumps(
                {
                    "per1MonthPercentage": 0.70270425305,
                    "per1MonthResetTime": 1799415816000,
                    "hasQuotaData": True,
                }
            ),
            stderr=json.dumps(
                {
                    "warning": {
                        "message": "Update available: 2.24.0 -> 2.25.0.",
                        "code": "UPDATE_AVAILABLE",
                    }
                }
            ),
        )

    monkeypatch.setattr(quotas_mod.subprocess, "run", _fake_run)
    try:
        snaps, statuses = qp.poll_all_with_status()
        assert statuses["bailian_token_plan"] == "ok"
        assert len(snaps) == 1
        snap = snaps[0]
        assert snap.account_id == "dashscope-token-plan"
        assert snap.window_name == "monthly_quota"
        assert snap.used_value == 70.27
        assert snap.remaining_value == 29.73
        assert snap.limit_value == 100.0
        assert snap.unit == "percent"
        assert snap.source_kind == "exact_api"
        assert snap.resets_at == "2027-01-08T13:43:36.000Z"
        assert snap.evidence_state == "stable"
        assert snap.extra["oauth_retried"] is False
        assert snap.extra["source_cli"] == "bl usage token-plan --output json"
        assert len(seen_calls) == 1
        assert seen_calls[0]["cmd"] == ["node", "bailian.mjs", "usage", "token-plan", "--output", "json"]
        if os.name == "nt":
            assert seen_calls[0]["kwargs"]["creationflags"] == subprocess.CREATE_NO_WINDOW
        assert seen_calls[0]["kwargs"]["stdin"] is subprocess.DEVNULL

        # Second call within TTL must hit cache and preserve original observed_at
        snaps2, statuses2 = qp.poll_all_with_status()
        assert statuses2["bailian_token_plan"] == "ok"
        assert len(seen_calls) == 1
        assert snaps2[0].observed_at == snap.observed_at
    finally:
        qp.close()


def test_bailian_cli_oauth_expiry_retries_once_and_recovers(tmp_path: Path, monkeypatch):
    cfg = _bailian_cfg(tmp_path, bailian_cli_cache_ttl_seconds=0.0, bailian_cli_error_ttl_seconds=0.0)
    qp = QuotaPoller(cfg)
    calls = 0
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: ["bl"])

    def _fake_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _proc(
                rc=1,
                stdout="",
                stderr=(
                    '{"warning":{"code":"UPDATE_AVAILABLE","message":"update"}}\n'
                    '{"error":{"code":"expired-console-session","message":"Session expired, Bearer eyJhbGciOi.payload.sig"}}'
                ),
            )
        return _proc(
            rc=0,
            stdout=json.dumps(
                {
                    "per1MonthPercentage": 0.42,
                    "per1MonthResetTime": 1799415816000,
                    "hasQuotaData": True,
                }
            ),
        )

    monkeypatch.setattr(quotas_mod.subprocess, "run", _fake_run)
    try:
        snaps, statuses = qp.poll_all_with_status()
        assert calls == 2
        assert statuses["bailian_token_plan"] == "ok"
        assert snaps[0].used_value == 42.0
        assert snaps[0].remaining_value == 58.0
        assert snaps[0].extra["oauth_retried"] is True
    finally:
        qp.close()


def test_bailian_cli_oauth_expiry_exhausts_single_retry_and_redacts_secrets(tmp_path: Path, monkeypatch):
    cfg = _bailian_cfg(tmp_path, bailian_cli_error_ttl_seconds=0.0)
    qp = QuotaPoller(cfg)
    calls = 0
    fake_secret = "sk" + "-dummyTest" + "Value123456"
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: ["bl"])

    def _fake_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        return _proc(
            rc=1,
            stdout="",
            stderr=json.dumps({"error": {"code": "expired-console-session", "message": f"token={fake_secret} expired"}}),
        )

    monkeypatch.setattr(quotas_mod.subprocess, "run", _fake_run)
    try:
        snaps, statuses = qp.poll_all_with_status()
        assert calls == 2  # initial + exactly 1 retry
        assert statuses["bailian_token_plan"] == "empty_or_error"
        assert len(snaps) == 1
        w = snaps[0]
        assert w.evidence_state == "suspect"
        assert w.extra["error_kind"] == "oauth_expired"
        assert w.extra["oauth_retried"] is True
        assert fake_secret not in (w.evidence_reason or "")
        assert "[redacted]" in (w.evidence_reason or "")
    finally:
        qp.close()


def test_bailian_cli_acl_error_missing_and_timeout_do_not_retry(tmp_path: Path, monkeypatch):
    # 1. ACL failure: no retry, clear acl_error warning
    cfg = _bailian_cfg(tmp_path / "acl", bailian_cli_error_ttl_seconds=0.0)
    qp_acl = QuotaPoller(cfg)
    acl_calls = 0
    monkeypatch.setattr(qp_acl, "_find_bailian_command", lambda: ["bl"])

    def _acl_run(cmd, **kwargs):
        nonlocal acl_calls
        acl_calls += 1
        return _proc(rc=1, stderr="OAuth session file access failed: private ACL required")

    monkeypatch.setattr(quotas_mod.subprocess, "run", _acl_run)
    try:
        snaps, statuses = qp_acl.poll_all_with_status()
        assert acl_calls == 1
        assert statuses["bailian_token_plan"] == "empty_or_error"
        assert snaps[0].extra["error_kind"] == "acl_error"
        assert "私有ACL" in (snaps[0].evidence_reason or "")
    finally:
        qp_acl.close()

    # 2. Missing CLI binary: returns suspect not_installed warning
    qp_miss = QuotaPoller(_bailian_cfg(tmp_path / "miss"))
    monkeypatch.setattr(qp_miss, "_find_bailian_command", lambda: None)
    try:
        snaps, statuses = qp_miss.poll_all_with_status()
        assert statuses["bailian_token_plan"] == "empty_or_error"
        assert snaps[0].evidence_state == "suspect"
        assert snaps[0].extra["error_kind"] == "not_installed"
    finally:
        qp_miss.close()

    # 3. Timeout: returns suspect timeout warning
    qp_to = QuotaPoller(_bailian_cfg(tmp_path / "timeout", bailian_cli_timeout_seconds=3.0))
    monkeypatch.setattr(qp_to, "_find_bailian_command", lambda: ["bl"])

    def _timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=3.0)

    monkeypatch.setattr(quotas_mod.subprocess, "run", _timeout_run)
    try:
        snaps, statuses = qp_to.poll_all_with_status()
        assert statuses["bailian_token_plan"] == "empty_or_error"
        assert snaps[0].evidence_state == "suspect"
        assert snaps[0].extra["error_kind"] == "timeout"
    finally:
        qp_to.close()

    # 4. hasQuotaData=false must not fabricate 0%
    qp_empty = QuotaPoller(_bailian_cfg(tmp_path / "nodata"))
    monkeypatch.setattr(qp_empty, "_find_bailian_command", lambda: ["bl"])
    monkeypatch.setattr(
        quotas_mod.subprocess,
        "run",
        lambda cmd, **kwargs: _proc(rc=0, stdout='{"hasQuotaData": false}'),
    )
    try:
        snaps, statuses = qp_empty.poll_all_with_status()
        assert statuses["bailian_token_plan"] == "empty_or_error"
        assert snaps[0].extra["error_kind"] == "no_quota_data"
    finally:
        qp_empty.close()


def test_bailian_cli_ttl_cache_expires_and_refreshes(tmp_path: Path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(quotas_mod.time, "monotonic", lambda: clock[0])
    qp = QuotaPoller(_bailian_cfg(tmp_path, bailian_cli_cache_ttl_seconds=300.0))
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: ["bl"])
    pcts = [0.5, 0.55]
    calls = 0

    def _run(cmd, **kwargs):
        nonlocal calls
        val = pcts[calls]
        calls += 1
        return _proc(rc=0, stdout=json.dumps({"per1MonthPercentage": val, "per1MonthResetTime": 1799415816000, "hasQuotaData": True}))

    monkeypatch.setattr(quotas_mod.subprocess, "run", _run)
    try:
        s1, _ = qp.poll_all_with_status()
        clock[0] = 1200.0  # within 300s TTL
        s2, _ = qp.poll_all_with_status()
        clock[0] = 1301.0  # past 300s TTL
        s3, _ = qp.poll_all_with_status()
        assert calls == 2
        assert s1[0].used_value == 50.0
        assert s2[0].used_value == 50.0
        assert s3[0].used_value == 55.0
    finally:
        qp.close()


def test_bailian_legacy_config_resolution_and_empty_accounts_guard(tmp_path: Path):
    legacy = _bailian_cfg(tmp_path, quota_source="budget_estimate")
    qp = QuotaPoller(legacy)
    assert qp._resolve_bailian_account() == "dashscope-token-plan"
    qp.close()

    empty_qp = QuotaPoller({"accounts": []})
    assert empty_qp._resolve_bailian_account() is None
    empty_qp.close()


def test_api_quotas_and_advice_live_upgrade_fallback_and_recovery(tmp_path: Path):
    # Use legacy quota_source="budget_estimate" on disk to verify zero-rewrite seamless upgrade
    cfg = _bailian_cfg(tmp_path, quota_source="budget_estimate")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    app = create_app(data_dir=tmp_path, enable_collectors=False)
    db = app.state.db
    client = TestClient(app)

    now = datetime.now(timezone.utc)
    now_s = format_utc(now)
    reset_future = format_utc(now + timedelta(days=18))

    # Ingest one Hanako Token Plan usage event so local monthly ledger stats exist
    db.ingest_batch(
        IngestBatchRequest(
            events=[
                UsageEventIn(
                    event_id="hk:bl_live_1",
                    agent_id="hanako",
                    task_id="hanako:t_bl_live",
                    provider="dashscope-coding",
                    model_raw="qwen4-max",
                    input_uncached=1_000_000,
                    output_total=1_000_000,
                    occurred_at=now_s,
                )
            ]
        )
    )

    # 1. Cold-start CLI failure -> graceful fallback to budget_estimate with numeric values intact & probe_warning
    db.ingest_batch(
        IngestBatchRequest(
            quotas=[
                QuotaSnapshotIn(
                    account_id="dashscope-token-plan",
                    window_name="monthly_quota",
                    used_value=0.0,
                    limit_value=None,
                    remaining_value=None,
                    unit="percent",
                    source_kind="exact_api",
                    observed_at=now_s,
                    evidence_state="suspect",
                    evidence_reason="OAuth会话文件访问失败(code=1): 需保持当前用户私有ACL；暂按月度预算估算",
                    extra={"error_kind": "acl_error", "source_cli": "bl usage token-plan --output json"},
                )
            ]
        )
    )
    q_fb = client.get("/api/v1/quotas").json()
    card_fb = next(q for q in q_fb["quotas"] if q["account_id"] == "dashscope-token-plan")
    assert card_fb["has_live_snapshot"] is False
    assert card_fb["quota_source"] == "bailian_token_plan_cli"
    assert card_fb["reachable"] is True
    assert card_fb["confidence_tier"] == "local_estimate"
    assert len(card_fb["windows"]) == 1
    w_fb = card_fb["windows"][0]
    assert w_fb["window_name"] == "monthly_budget"
    assert w_fb["source_kind"] == "budget_estimate"
    assert w_fb["unit"] == "cny"
    assert w_fb["limit_value"] == 800.0
    assert w_fb["remaining_value"] is not None and w_fb["remaining_value"] > 0
    assert w_fb["probe_warning"] is not None
    assert "私有ACL" in w_fb["probe_warning"]["evidence_reason"]

    adv_fb = client.get("/api/v1/quotas/advice").json()
    p_fb = next(p for p in adv_fb["pools"] if p["account_id"] == "dashscope-token-plan")
    assert p_fb["confidence_tier"] == "local_estimate"
    assert p_fb["evidence_state"] == "suspect"
    assert p_fb["risk_level"] == "caution"

    # 2. Live CLI succeeds -> promotes to official monthly_quota, clears warning, keeps ledger stats in extra
    t2_s = format_utc(now + timedelta(seconds=5))
    db.ingest_batch(
        IngestBatchRequest(
            quotas=[
                QuotaSnapshotIn(
                    account_id="dashscope-token-plan",
                    window_name="monthly_quota",
                    used_value=70.27,
                    limit_value=100.0,
                    remaining_value=29.73,
                    unit="percent",
                    resets_at=reset_future,
                    source_kind="exact_api",
                    observed_at=t2_s,
                    extra={
                        "raw_percentage": 0.70270425305,
                        "has_quota_data": True,
                        "source_cli": "bl usage token-plan --output json",
                    },
                )
            ]
        )
    )
    q_live = client.get("/api/v1/quotas").json()
    card_live = next(q for q in q_live["quotas"] if q["account_id"] == "dashscope-token-plan")
    assert card_live["has_live_snapshot"] is True
    assert card_live["quota_source"] == "bailian_token_plan_cli"
    assert card_live["reachable"] is True
    assert card_live["confidence_tier"] == "official"
    assert card_live["evidence_state"] == "stable"
    assert len(card_live["windows"]) == 1
    w_live = card_live["windows"][0]
    assert w_live["window_name"] == "monthly_quota"
    assert w_live["source_kind"] == "exact_api"
    assert w_live["used_percent"] == 70.27
    assert w_live["remaining_value"] == 29.73
    assert w_live["unit"] == "percent"
    assert w_live["resets_at"] == reset_future
    assert w_live["probe_warning"] is None
    assert w_live["extra"]["month_tokens"] == 2_000_000
    assert w_live["extra"]["monthly_budget"] == 800.0
    assert abs(w_live["extra"]["month_equiv_cny"] - 40.0) < 0.05

    adv_live = client.get("/api/v1/quotas/advice").json()
    p_live = next(p for p in adv_live["pools"] if p["account_id"] == "dashscope-token-plan")
    assert p_live["confidence_tier"] == "official"
    assert p_live["evidence_state"] == "stable"
    assert p_live["remaining_pct"] == 29.73
    assert p_live["risk_level"] == "safe"
    rec_live = next(r for r in adv_live["recommendations"] if r["account_id"] == "dashscope-token-plan")
    assert "official_evidence" in rec_live["reason_codes"]
    assert "fixed_subscription_headroom" in rec_live["reason_codes"]

    # 3. Subsequent transient CLI error while unexpired -> retains official value + surfaces suspect probe_warning
    t3_s = format_utc(now + timedelta(seconds=10))
    db.ingest_batch(
        IngestBatchRequest(
            quotas=[
                QuotaSnapshotIn(
                    account_id="dashscope-token-plan",
                    window_name="monthly_quota",
                    used_value=0.0,
                    limit_value=None,
                    remaining_value=None,
                    unit="percent",
                    source_kind="exact_api",
                    observed_at=t3_s,
                    evidence_state="suspect",
                    evidence_reason="百炼 CLI 执行超时(15s)；暂按月度预算估算",
                    extra={"error_kind": "timeout"},
                )
            ]
        )
    )
    card_warn = next(q for q in client.get("/api/v1/quotas").json()["quotas"] if q["account_id"] == "dashscope-token-plan")
    w_warn = card_warn["windows"][0]
    assert w_warn["window_name"] == "monthly_quota"
    assert w_warn["remaining_value"] == 29.73
    assert w_warn["probe_warning"] is not None
    assert w_warn["evidence_state"] == "suspect"
    assert "超时" in w_warn["probe_warning"]["evidence_reason"]

    # 4. Subsequent unknown warning (e.g. expired reset) falls back to monthly_budget instead of nulling values
    t4_s = format_utc(now + timedelta(seconds=15))
    db.ingest_batch(
        IngestBatchRequest(
            quotas=[
                QuotaSnapshotIn(
                    account_id="dashscope-token-plan",
                    window_name="monthly_quota",
                    used_value=20.0,
                    limit_value=100.0,
                    remaining_value=80.0,
                    unit="percent",
                    resets_at="2023-11-14T00:00:00.000Z",
                    source_kind="exact_api",
                    observed_at=t4_s,
                )
            ]
        )
    )
    card_exp_fb = next(q for q in client.get("/api/v1/quotas").json()["quotas"] if q["account_id"] == "dashscope-token-plan")
    w_exp_fb = card_exp_fb["windows"][0]
    assert card_exp_fb["quota_source"] == "bailian_token_plan_cli"
    assert card_exp_fb["reachable"] is True
    assert w_exp_fb["window_name"] == "monthly_budget"
    assert w_exp_fb["source_kind"] == "budget_estimate"
    assert w_exp_fb["remaining_value"] is not None and w_exp_fb["remaining_value"] > 0
    assert w_exp_fb["probe_warning"] is not None

    # 5. Legacy config keeps bailian_token_plan_cli & reachable=True even on contradicted monthly_quota
    t5_s = format_utc(now + timedelta(seconds=20))
    db.ingest_batch(
        IngestBatchRequest(
            quotas=[
                QuotaSnapshotIn(
                    account_id="dashscope-token-plan",
                    window_name="monthly_quota",
                    used_value=105.0,
                    limit_value=100.0,
                    remaining_value=-5.0,
                    unit="percent",
                    resets_at=reset_future,
                    source_kind="exact_api",
                    observed_at=t5_s,
                )
            ]
        )
    )
    card_con = next(q for q in client.get("/api/v1/quotas").json()["quotas"] if q["account_id"] == "dashscope-token-plan")
    assert card_con["quota_source"] == "bailian_token_plan_cli"
    assert card_con["reachable"] is True
    db.close()


def test_bailian_secret_redaction_warning_isolation_and_bad_reset_time(tmp_path: Path, monkeypatch):
    fake_tok = "dummy" + "JwtLikeVal999"
    fake_ref = "ref" + "SecretVal888"
    fake_sid = "SESS" + "ION12345678"
    assert fake_tok not in quotas_mod._sanitize_probe_text(f'{{"access_token":"{fake_tok}","refresh_token":"{fake_ref}"}}')
    assert fake_ref not in quotas_mod._sanitize_probe_text(f'{{"access_token":"{fake_tok}","refresh_token":"{fake_ref}"}}')
    assert fake_sid not in quotas_mod._sanitize_probe_text(f"Cookie: session_id={fake_sid}; other=1")

    # UPDATE_AVAILABLE warning containing "401" or "expired" must NOT misclassify non-auth failures as oauth_expired
    k1, _ = quotas_mod._summarize_bailian_error(
        '{"error":"network timeout 503"}',
        '{"warning":{"code":"UPDATE_AVAILABLE","message":"see issue 401"}}',
        1,
    )
    assert k1 == "cli_error"
    k2, _ = quotas_mod._summarize_bailian_error(
        '{"error":"rate limit"}',
        '{"warning":{"code":"UPDATE_AVAILABLE","message":"old mirror expired"}}',
        1,
    )
    assert k2 == "cli_error"

    # Malformed non-null per1MonthResetTime must return parse_error instead of silently dropping to None
    qp = QuotaPoller(_bailian_cfg(tmp_path, bailian_cli_error_ttl_seconds=0.0))
    monkeypatch.setattr(qp, "_find_bailian_command", lambda: ["bl"])
    monkeypatch.setattr(
        quotas_mod.subprocess,
        "run",
        lambda cmd, **kwargs: _proc(
            rc=0,
            stdout=json.dumps({"per1MonthPercentage": 0.5, "per1MonthResetTime": "not-a-ts", "hasQuotaData": True}),
        ),
    )
    try:
        snaps, statuses = qp.poll_all_with_status()
        assert statuses["bailian_token_plan"] == "empty_or_error"
        assert snaps[0].extra["error_kind"] == "parse_error"
        assert "per1MonthResetTime" in (snaps[0].evidence_reason or "")
    finally:
        qp.close()
