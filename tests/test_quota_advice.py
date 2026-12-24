"""Generic quota advice engine (schema 2.0): structure, privacy, per-card peak/off-peak,
FEFO grant expiries, untrusted-pool exclusion, ranking, CLI advice and MCP get_quota_advice."""
from __future__ import annotations

import importlib.util
import io
import json
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from backend.app import create_app
from backend.models import IngestBatchRequest, QuotaSnapshotIn, UsageEventIn
from backend.quota_advice import build_quota_advice

REPO_ROOT = Path(__file__).resolve().parent.parent

# Sensitive tokens are assembled at runtime so this test file itself stays OSS-clean.
_FORBIDDEN_TOKENS = [
    "Su" + "perAgent",
    "research_" + "audit",
    "coding_" + "dispatch",
    "avoid_" + "pools",
    "hu" + "ang",
    "0123" + "68",
    "Gm" + "ail",
    "Google " + "Play",
    "支付" + "宝",
    "澳" + "区",
    "Super" + "Grok",
    "Alle" + "gro",
    "Alleg" + "retto",
    "246" + ".02",
    "13" + ".52",
    "67" + "08",
    "锂" + "电",
    "碳" + "管",
    "投" + "后",
    "投" + "管",
    "述" + "职",
]

_POOL_KEYS = {
    "account_id", "display_name", "platform", "billing_mode", "is_subscription", "linked_agents",
    "windows", "confidence_tier", "evidence_state", "remaining_pct", "remaining_value", "unit",
    "resets_at", "reset_in_hours", "valid_until", "grant_expiries", "next_expires_at",
    "next_expiry_days_remaining", "cash_overflow_risk", "risk_level",
    "observed_at", "oldest_observed_at", "observed_age_seconds", "all_windows_observed",
}
_WINDOW_KEYS = {
    "window_name", "remaining_pct", "used_pct", "remaining_value", "unit", "resets_at",
    "reset_in_hours", "valid_until", "source_kind", "confidence_tier", "evidence_state",
    "observed_at", "observed_age_seconds",
}
_PRICING_KEYS = {"rate_card_id", "timezone", "is_peak", "multiplier_or_discount", "next_change_at", "next_change_local"}
_REC_KEYS = {"account_id", "rank", "risk_level", "confidence_tier", "reason_codes", "summary"}
_TIERS = {"official", "cli_calibrated", "local_estimate", "unknown"}
_EVIDENCE = {"stable", "suspect", "pending_reset", "contradicted", "unstable", "unknown"}
_RISKS = {"safe", "caution", "critical", "exhausted", "expiring_credit", "unknown"}
_OVERFLOW = {"none", "low", "medium", "high", "unknown"}


def _load_py_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_app(tmp_path: Path, accounts: list[dict] | None = None, pricing_models: dict | None = None):
    cfg = yaml.safe_load((REPO_ROOT / "config.default.yaml").read_text(encoding="utf-8"))
    if accounts is not None:
        cfg["accounts"] = accounts
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    if pricing_models is not None:
        (tmp_path / "pricing.yaml").write_text(
            yaml.safe_dump({"exchange_rate_cny_per_usd": 7.25, "models": pricing_models}, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
    app = create_app(data_dir=tmp_path, enable_collectors=False)
    return app, app.state.db, app.state.aggregator


def _snap(
    account_id: str,
    window_name: str,
    used: float,
    remaining: float | None = None,
    *,
    limit: float | None = 100.0,
    unit: str = "percent",
    source: str = "exact_api",
    resets_in_hours: float | None = 5.0,
    observed_at: datetime | None = None,
    extra: dict | None = None,
) -> QuotaSnapshotIn:
    now = _utcnow()
    return QuotaSnapshotIn(
        account_id=account_id,
        window_name=window_name,
        used_value=used,
        limit_value=limit,
        remaining_value=remaining if remaining is not None else (max(0.0, limit - used) if limit is not None else None),
        unit=unit,
        source_kind=source,
        resets_at=_iso(now + timedelta(hours=resets_in_hours)) if resets_in_hours is not None else None,
        observed_at=_iso(observed_at or now),
        extra=extra or {},
    )


def _event(event_id: str, account_id: str, cost_usd: float) -> UsageEventIn:
    return UsageEventIn(
        event_id=event_id,
        agent_id="hanako",
        task_id=f"task-{event_id}",
        account_id=account_id,
        provider="openai",
        model_raw="gpt-6.2-sol",
        input_uncached=1000,
        output_total=200,
        cost_usd=cost_usd,
        occurred_at=_iso(_utcnow()),
    )


def _acct(account_id: str, **kw) -> dict:
    base = {
        "account_id": account_id,
        "platform": "openai",
        "display_name": account_id.replace("-", " ").title(),
        "plan_type": "payg",
        "billing_mode": "budget_estimate",
        "currency": "USD",
        "linked_agents": ["hanako"],
        "quota_source": "manual",
    }
    base.update(kw)
    return base


def _today_local() -> str:
    return _utcnow().astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")


def _ymd(offset_days: int) -> str:
    base = _utcnow().astimezone(ZoneInfo("Asia/Shanghai")).date()
    return (base + timedelta(days=offset_days)).isoformat()


def _advice_fixture() -> dict:
    return {
        "schema_version": "2.0",
        "generated_at": "2026-12-13T05:00:00.000Z",
        "timezone": "Asia/Shanghai",
        "pools": [
            {
                "account_id": "demo-sub", "display_name": "Demo Sub", "platform": "openai",
                "billing_mode": "window_percent", "is_subscription": True, "linked_agents": ["codex"],
                "windows": [], "confidence_tier": "official", "evidence_state": "stable",
                "remaining_pct": 70.0, "remaining_value": 70.0, "unit": "percent",
                "resets_at": "2026-12-13T10:00:00.000Z", "reset_in_hours": 5.0,
                "valid_until": "2026-12-13T10:00:00.000Z", "grant_expiries": [],
                "next_expires_at": None, "next_expiry_days_remaining": None,
                "cash_overflow_risk": "none", "risk_level": "safe",
            },
        ],
        "pricing_windows": [],
        "recommendations": [
            {"account_id": "demo-sub", "rank": 1, "risk_level": "safe", "confidence_tier": "official",
             "reason_codes": ["fixed_subscription_headroom"], "summary": "Demo Sub：剩余 70.0%。"},
        ],
        "summary_text": "配额建议（1 个活跃账户 · 时区 Asia/Shanghai）：\n- 首选 Demo Sub。\n- 峰谷：0 张费率卡处于低谷。",
    }


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://127.0.0.1:8787/api/v1/quotas/advice", code, "err", {}, io.BytesIO(b""))


# ---------------------------------------------------------------------------
# Structure & OSS privacy
# ---------------------------------------------------------------------------

def test_module_and_output_privacy_hygiene(tmp_path: Path):
    for rel in (
        "backend/quota_advice.py",
        "antigravity-plugin/bin/server.py",
        "antigravity-plugin/skills/usage-hub/scripts/usage_hub_cli.py",
        "antigravity-plugin/skills/usage-hub/SKILL.md",
    ):
        content = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for tok in _FORBIDDEN_TOKENS:
            assert tok not in content, f"{rel} leaks forbidden token"

    app, db, agg = _make_app(tmp_path)
    advice = build_quota_advice(db, agg)
    blob = json.dumps(advice, ensure_ascii=False)
    for tok in _FORBIDDEN_TOKENS:
        assert tok not in blob, "advice output leaks forbidden token"
    db.close()


def test_frozen_schema_structure(tmp_path: Path):
    app, db, agg = _make_app(tmp_path)
    advice = build_quota_advice(db, agg, task_kind="general")

    assert set(advice.keys()) == {
        "schema_version", "generated_at", "timezone", "pools", "pricing_windows", "recommendations", "summary_text",
    }
    assert advice["schema_version"] == "2.0"
    assert advice["generated_at"].endswith("Z")
    assert advice["timezone"] == db.timezone_name

    summary_accounts = {a["account_id"] for a in agg.get_quotas_summary()}
    assert {p["account_id"] for p in advice["pools"]} == summary_accounts
    for p in advice["pools"]:
        assert _POOL_KEYS.issubset(p.keys())
        assert p["confidence_tier"] in _TIERS
        assert p["evidence_state"] in _EVIDENCE
        assert p["risk_level"] in _RISKS
        assert p["cash_overflow_risk"] in _OVERFLOW
        assert isinstance(p["grant_expiries"], list)
        for w in p["windows"]:
            assert _WINDOW_KEYS.issubset(w.keys())
            assert w["confidence_tier"] in _TIERS
            assert w["evidence_state"] in _EVIDENCE

    # pricing_windows: exactly the rate cards that configure off_peak, evaluated per card.
    models = db.pricing.config.get("models") or {}
    expected_cards = {k for k, v in models.items() if isinstance(v, dict) and isinstance(v.get("off_peak"), dict)}
    assert {pw["rate_card_id"] for pw in advice["pricing_windows"]} == expected_cards
    assert "default" not in expected_cards
    for pw in advice["pricing_windows"]:
        assert _PRICING_KEYS.issubset(pw.keys())
        assert isinstance(pw["is_peak"], bool)

    ranks = [r["rank"] for r in advice["recommendations"]]
    assert ranks == list(range(1, len(ranks) + 1))
    assert {r["account_id"] for r in advice["recommendations"]} == summary_accounts
    for r in advice["recommendations"]:
        assert _REC_KEYS.issubset(r.keys())
        assert isinstance(r["reason_codes"], list) and r["reason_codes"]

    lines = advice["summary_text"].splitlines()
    assert 3 <= len(lines) <= 5
    db.close()


def test_empty_database_still_valid(tmp_path: Path):
    app, db, agg = _make_app(tmp_path, accounts=[])
    advice = build_quota_advice(db, agg)
    assert advice["pools"] == []
    assert advice["recommendations"] == []
    assert 3 <= len(advice["summary_text"].splitlines()) <= 5
    db.close()


# ---------------------------------------------------------------------------
# Per-rate-card peak/off-peak windows
# ---------------------------------------------------------------------------

def _pricing_cards() -> dict:
    return {
        "advice-card-workday": {
            "currency": "CNY", "input": 8.0, "cache_read": 0.3, "output": 24.0,
            "off_peak": {
                "tz": "Asia/Shanghai", "peak_weekdays": [1, 2, 3, 4, 5],
                "peak_windows": [{"start": "09:00", "end": "12:00"}, {"start": "14:00", "end": "18:00"}],
                "input": 4.0, "cache_read": 0.15, "output": 12.0,
            },
        },
        "advice-card-night": {
            "currency": "USD", "input": 2.0, "output": 8.0,
            "off_peak": {"tz": "Asia/Shanghai", "start": "22:00", "end": "06:00", "input": 1.0, "output": 4.0},
        },
        "advice-card-evening": {
            "currency": "USD", "input": 4.0, "output": 16.0,
            "off_peak": {
                "tz": "Asia/Shanghai",
                "peak_windows": [{"start": "18:00", "end": "22:00"}],
                "input": 2.0, "output": 8.0,
            },
        },
        "advice-card-flat": {"currency": "USD", "input": 3.0, "output": 12.0},
    }


def test_pricing_windows_per_card_independent(tmp_path: Path):
    app, db, agg = _make_app(tmp_path, accounts=[], pricing_models=_pricing_cards())
    by_id = lambda adv: {pw["rate_card_id"]: pw for pw in adv["pricing_windows"]}

    # 2026-12-09 is a Wednesday. 02:30Z = 10:30 Asia/Shanghai (workday peak, night peak, evening off-peak).
    t1 = datetime(2026, 12, 9, 2, 30, tzinfo=timezone.utc)
    a1 = by_id(build_quota_advice(db, agg, now_utc=t1))
    assert a1["advice-card-workday"]["is_peak"] is True
    assert a1["advice-card-night"]["is_peak"] is True
    assert a1["advice-card-evening"]["is_peak"] is False
    assert "advice-card-flat" not in a1
    # Per-card independence: workday peak while evening off-peak at the same instant.
    assert a1["advice-card-workday"]["is_peak"] != a1["advice-card-evening"]["is_peak"]
    assert a1["advice-card-workday"]["multiplier_or_discount"] == 0.5
    assert a1["advice-card-night"]["multiplier_or_discount"] == 0.5
    assert a1["advice-card-evening"]["multiplier_or_discount"] == 0.5
    # Next flip: workday peak ends 12:00 local = 04:00Z; evening peak starts 18:00 local = 10:00Z;
    # night off-peak starts 22:00 local = 14:00Z.
    assert a1["advice-card-workday"]["next_change_at"].startswith("2026-12-09T04:00:00")
    assert a1["advice-card-evening"]["next_change_at"].startswith("2026-12-09T10:00:00")
    assert a1["advice-card-night"]["next_change_at"].startswith("2026-12-09T14:00:00")
    assert "+08:00" in a1["advice-card-workday"]["next_change_local"]

    # 13:00Z = 21:00 local: evening peak while workday off-peak (reverse divergence).
    t2 = datetime(2026, 12, 9, 13, 0, tzinfo=timezone.utc)
    a2 = by_id(build_quota_advice(db, agg, now_utc=t2))
    assert a2["advice-card-evening"]["is_peak"] is True
    assert a2["advice-card-workday"]["is_peak"] is False
    assert a2["advice-card-night"]["is_peak"] is True

    # 15:30Z = 23:30 local: night off-peak, workday off-peak, evening off-peak.
    t3 = datetime(2026, 12, 9, 15, 30, tzinfo=timezone.utc)
    a3 = by_id(build_quota_advice(db, agg, now_utc=t3))
    assert a3["advice-card-night"]["is_peak"] is False
    assert a3["advice-card-workday"]["is_peak"] is False
    assert a3["advice-card-evening"]["is_peak"] is False
    # Night off-peak ends 06:00 next day = 22:00Z.
    assert a3["advice-card-night"]["next_change_at"].startswith("2026-12-09T22:00:00")

    # Saturday 10:30 local: workday schedule inactive (weekend) -> off-peak.
    t4 = datetime(2026, 12, 12, 2, 30, tzinfo=timezone.utc)
    a4 = by_id(build_quota_advice(db, agg, now_utc=t4))
    assert a4["advice-card-workday"]["is_peak"] is False
    assert a4["advice-card-night"]["is_peak"] is True
    db.close()


# ---------------------------------------------------------------------------
# FEFO grant expiries: next *valid* expiry, never the latest end date
# ---------------------------------------------------------------------------

def _credit_accounts(soon_offset: int = 7, later_offset: int = 180) -> list[dict]:
    return [
        _acct(
            "advice-credit-api",
            billing_mode="promo_credit",
            quota_source="promo_credit",
            credit_grants=[
                {"grant_id": "g-expired", "amount_usd": 5.0, "start": _ymd(-60), "end": _ymd(-30)},
                {"grant_id": "g-soon", "amount_usd": 10.0, "start": _ymd(-10), "end": _ymd(soon_offset)},
                {"grant_id": "g-later", "amount_usd": 20.0, "start": _ymd(-10), "end": _ymd(later_offset)},
            ],
        ),
    ]


def test_grant_next_expiry_is_next_valid_not_latest(tmp_path: Path):
    app, db, agg = _make_app(tmp_path, accounts=_credit_accounts())
    db.ingest_batch(IngestBatchRequest(events=[_event("ev-credit-1", "advice-credit-api", 3.0)]))
    advice = build_quota_advice(db, agg)
    pool = next(p for p in advice["pools"] if p["account_id"] == "advice-credit-api")

    ends = [g["end"] for g in pool["grant_expiries"]]
    assert ends == [_ymd(7), _ymd(180)]  # expired grant excluded, sorted end ASC
    assert pool["next_expires_at"] == f"{_ymd(7)}T23:59:59Z"
    assert pool["next_expires_at"] != f"{_ymd(180)}T23:59:59Z"
    assert pool["next_expiry_days_remaining"] == 7
    assert pool["risk_level"] == "expiring_credit"
    assert pool["cash_overflow_risk"] == "low"
    assert pool["valid_until"] == pool["next_expires_at"]
    # Pool-level remaining_pct stays None for non-percent pools (frozen contract).
    assert pool["remaining_pct"] is None
    assert pool["remaining_value"] == 27.0  # 7 left on g-soon + 20 untouched g-later
    db.close()


def test_grant_next_expiry_skips_fully_consumed_grant(tmp_path: Path):
    app, db, agg = _make_app(tmp_path, accounts=_credit_accounts())
    # 12 USD drains g-soon (10) entirely and dips 2 into g-later.
    db.ingest_batch(IngestBatchRequest(events=[_event("ev-credit-2", "advice-credit-api", 12.0)]))
    advice = build_quota_advice(db, agg)
    pool = next(p for p in advice["pools"] if p["account_id"] == "advice-credit-api")
    assert [g["grant_id"] for g in pool["grant_expiries"]] == ["g-soon", "g-later"]
    assert pool["next_expires_at"] == f"{_ymd(180)}T23:59:59Z"
    assert pool["next_expiry_days_remaining"] == 180
    assert pool["risk_level"] != "expiring_credit"
    db.close()


def test_all_grants_expired_pool_untrusted(tmp_path: Path):
    accounts = [
        _acct(
            "advice-credit-dead",
            billing_mode="promo_credit",
            quota_source="promo_credit",
            credit_grants=[{"grant_id": "g-old", "amount_usd": 8.0, "start": _ymd(-90), "end": _ymd(-10)}],
        ),
    ]
    app, db, agg = _make_app(tmp_path, accounts=accounts)
    advice = build_quota_advice(db, agg)
    pool = advice["pools"][0]
    assert pool["grant_expiries"] == []
    assert pool["next_expires_at"] is None
    assert pool["next_expiry_days_remaining"] is None
    assert pool["confidence_tier"] == "unknown"
    assert pool["risk_level"] in ("unknown", "exhausted")
    rec = advice["recommendations"][0]
    assert rec["risk_level"] in ("unknown", "exhausted")
    assert "untrusted_evidence" in rec["reason_codes"] or "exhausted" in rec["reason_codes"]
    db.close()


# ---------------------------------------------------------------------------
# Safety floor: unknown / expired / contradicted / exhausted never positively ranked
# ---------------------------------------------------------------------------

def test_untrusted_and_exhausted_pools_not_recommended(tmp_path: Path):
    accounts = [
        _acct("advice-healthy", plan_type="subscription", billing_mode="window_percent"),
        _acct("advice-unknown", quota_source="historical_inactive"),
        _acct("advice-contradicted", billing_mode="window_percent"),
        _acct("advice-exhausted", billing_mode="window_percent"),
        _acct("advice-expired", billing_mode="window_percent"),
    ]
    app, db, agg = _make_app(tmp_path, accounts=accounts)
    db.ingest_batch(
        IngestBatchRequest(
            quotas=[
                _snap("advice-healthy", "5h_rolling", 30.0, 70.0, source="exact_api", resets_in_hours=5.0),
                # used 60 + remaining 60 != limit 100 -> arithmetic contradiction
                _snap("advice-contradicted", "5h_rolling", 60.0, 60.0, source="exact_api", resets_in_hours=5.0),
                _snap("advice-exhausted", "5h_rolling", 99.0, 1.0, source="exact_api", resets_in_hours=5.0),
                # reset already elapsed -> aggregator drops the stale percent snapshot
                _snap("advice-expired", "5h_rolling", 40.0, 60.0, source="cli_calibrated", resets_in_hours=-2.0),
            ]
        )
    )
    advice = build_quota_advice(db, agg)
    pools = {p["account_id"]: p for p in advice["pools"]}
    recs = {r["account_id"]: r for r in advice["recommendations"]}

    assert pools["advice-healthy"]["risk_level"] == "safe"
    assert pools["advice-healthy"]["confidence_tier"] == "official"
    assert pools["advice-healthy"]["remaining_pct"] == 70.0

    assert pools["advice-unknown"]["evidence_state"] == "unknown"
    assert pools["advice-unknown"]["confidence_tier"] == "unknown"
    assert pools["advice-contradicted"]["evidence_state"] == "contradicted"
    assert pools["advice-contradicted"]["confidence_tier"] == "unknown"
    assert pools["advice-exhausted"]["risk_level"] == "exhausted"
    # Expired reset is never surfaced with stale usable headroom (v2.0.0 surfaces explicit unknown evidence)
    assert pools["advice-expired"]["remaining_pct"] is None
    assert pools["advice-expired"]["evidence_state"] in ("unknown", "pending_reset")
    assert pools["advice-expired"]["confidence_tier"] == "unknown"

    assert recs["advice-healthy"]["rank"] == 1
    for bad in ("advice-unknown", "advice-contradicted", "advice-exhausted", "advice-expired"):
        assert recs[bad]["rank"] > 1
        assert recs[bad]["risk_level"] in ("unknown", "exhausted")
        codes = recs[bad]["reason_codes"]
        assert "untrusted_evidence" in codes or "exhausted" in codes
    positive = [r for r in advice["recommendations"] if r["risk_level"] in ("safe", "caution", "expiring_credit")]
    assert [r["account_id"] for r in positive] == ["advice-healthy"]
    db.close()


def test_critical_headroom_pool_not_positively_ranked(tmp_path: Path):
    accounts = [
        _acct("advice-healthy", plan_type="subscription", billing_mode="window_percent"),
        _acct("advice-low", billing_mode="window_percent"),
    ]
    app, db, agg = _make_app(tmp_path, accounts=accounts)
    db.ingest_batch(
        IngestBatchRequest(
            quotas=[
                _snap("advice-healthy", "5h_rolling", 20.0, 80.0),
                _snap("advice-low", "5h_rolling", 95.0, 5.0),
            ]
        )
    )
    advice = build_quota_advice(db, agg)
    pools = {p["account_id"]: p for p in advice["pools"]}
    recs = {r["account_id"]: r for r in advice["recommendations"]}
    assert pools["advice-low"]["risk_level"] == "critical"
    assert recs["advice-low"]["rank"] > recs["advice-healthy"]["rank"]
    assert "critical_headroom" in recs["advice-low"]["reason_codes"]
    db.close()


# ---------------------------------------------------------------------------
# Generic ranking & reason codes
# ---------------------------------------------------------------------------

def _no_offpeak_models() -> dict:
    # Override every default card that ships off_peak so off_peak_any is deterministically False.
    return {
        "deepseek-v4-pro": {"currency": "CNY", "input": 9.0, "output": 27.0},
        "deepseek-v4-flash": {"currency": "CNY", "input": 2.0, "output": 8.0},
        "deepseek-v4.1-flash": {"currency": "CNY", "input": 2.0, "output": 8.0},
        "advice-card-flat": {"currency": "USD", "input": 3.0, "output": 12.0},
    }


def test_ranking_expiring_credit_first_and_reason_codes(tmp_path: Path):
    accounts = _credit_accounts(soon_offset=3) + [
        _acct("advice-sub", plan_type="subscription", billing_mode="window_percent"),
        _acct("advice-budget", billing_mode="budget_estimate", quota_source="budget_estimate", monthly_budget=100.0),
    ]
    app, db, agg = _make_app(tmp_path, accounts=accounts, pricing_models=_no_offpeak_models())
    db.ingest_batch(
        IngestBatchRequest(
            events=[_event("ev-rank-1", "advice-credit-api", 2.0)],
            quotas=[_snap("advice-sub", "7d_weekly", 30.0, 70.0, source="exact_api", resets_in_hours=48.0)],
        )
    )
    advice = build_quota_advice(db, agg)
    assert advice["pricing_windows"] == []  # no off_peak cards -> no global peak boolean anywhere
    recs = advice["recommendations"]
    positive = [r for r in recs if r["risk_level"] in ("safe", "caution", "expiring_credit")]
    assert [r["account_id"] for r in positive] == ["advice-credit-api", "advice-sub", "advice-budget"]
    assert positive[0]["reason_codes"][0] == "expiring_credit_priority"
    assert "fixed_subscription_headroom" in positive[1]["reason_codes"]
    assert "official_evidence" in positive[1]["reason_codes"]
    assert "local_estimate_only" in positive[2]["reason_codes"]
    for r in positive:
        assert "off_peak_active" not in r["reason_codes"]
        assert r["summary"]
    db.close()


def test_off_peak_active_reason_when_any_card_off_peak(tmp_path: Path):
    models = _no_offpeak_models()
    models["advice-card-always-off"] = {
        "currency": "USD", "input": 2.0, "output": 8.0,
        "off_peak": {"tz": "Asia/Shanghai", "start": "00:00", "end": "24:00", "input": 1.0, "output": 4.0},
    }
    accounts = [_acct("advice-sub", plan_type="subscription", billing_mode="window_percent")]
    app, db, agg = _make_app(tmp_path, accounts=accounts, pricing_models=models)
    db.ingest_batch(IngestBatchRequest(quotas=[_snap("advice-sub", "7d_weekly", 25.0, 75.0)]))
    advice = build_quota_advice(db, agg)
    pw = next(p for p in advice["pricing_windows"] if p["rate_card_id"] == "advice-card-always-off")
    assert pw["is_peak"] is False
    assert pw["multiplier_or_discount"] == 0.5
    # A card that is off-peak around the clock has no scheduled flip: honest None.
    assert pw["next_change_at"] is None
    assert pw["next_change_local"] is None
    rec = advice["recommendations"][0]
    assert "off_peak_active" in rec["reason_codes"]
    db.close()


# ---------------------------------------------------------------------------
# Observation timestamps and freshness
# ---------------------------------------------------------------------------

def _observed_pool(tmp_path: Path, monkeypatch, windows: list[dict], now: datetime) -> tuple[object, dict]:
    app, db, agg = _make_app(tmp_path, accounts=[])
    account = {
        "account_id": "advice-observed",
        "display_name": "Observed",
        "platform": "openai",
        "billing_mode": "window_percent",
        "is_subscription": True,
        "linked_agents": [],
        "windows": windows,
    }
    monkeypatch.setattr(agg, "get_quotas_summary", lambda: [account])
    return db, build_quota_advice(db, agg, now_utc=now)["pools"][0]


def _observed_window(window_name: str, remaining_pct: float, observed_at) -> dict:
    return {
        "window_name": window_name,
        "used_percent": 100.0 - remaining_pct,
        "remaining_value": remaining_pct,
        "limit_value": 100.0,
        "unit": "percent",
        "source_kind": "exact_api",
        "resets_at": "2026-12-23T00:00:00Z",
        "observed_at": observed_at,
    }


def test_observed_at_pool_rollup_uses_oldest_and_worst_age(tmp_path: Path, monkeypatch):
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    older = " 2026-12-21T22:00:00Z "
    newer = "2026-12-21T23:30:00Z"
    db, pool = _observed_pool(
        tmp_path,
        monkeypatch,
        [
            _observed_window("5h_rolling", 80.0, older),
            _observed_window("7d_weekly", 60.0, newer),
        ],
        now,
    )

    windows = {w["window_name"]: w for w in pool["windows"]}
    assert windows["5h_rolling"]["observed_at"] == older.strip()
    assert windows["5h_rolling"]["observed_age_seconds"] == 7200.0
    assert windows["7d_weekly"]["observed_at"] == newer
    assert windows["7d_weekly"]["observed_age_seconds"] == 1800.0
    # The tighter weekly window is binding; its timestamp wins over the pool fallback.
    assert pool["observed_at"] == newer
    assert pool["oldest_observed_at"] == older.strip()
    assert pool["observed_age_seconds"] == 7200.0
    assert pool["all_windows_observed"] is True
    assert pool["observed_at"] != "2026-12-22T00:00:00.000Z"
    db.close()


def test_observed_at_missing_disables_pool_age(tmp_path: Path, monkeypatch):
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    present = "2026-12-21T23:00:00Z"
    db, pool = _observed_pool(
        tmp_path,
        monkeypatch,
        [
            _observed_window("5h_rolling", 60.0, None),
            _observed_window("7d_weekly", 80.0, present),
        ],
        now,
    )

    assert pool["windows"][0]["observed_at"] is None
    assert pool["windows"][0]["observed_age_seconds"] is None
    # The binding window is missing its reading, so fall back to the oldest valid one.
    assert pool["observed_at"] == present
    assert pool["oldest_observed_at"] == present
    assert pool["observed_age_seconds"] is None
    assert pool["all_windows_observed"] is False
    db.close()


def test_observed_at_future_clamps_age_to_zero(tmp_path: Path, monkeypatch):
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    future = "2026-12-22T00:05:00Z"
    db, pool = _observed_pool(
        tmp_path, monkeypatch, [_observed_window("5h_rolling", 60.0, future)], now
    )

    assert pool["windows"][0]["observed_age_seconds"] == 0.0
    assert pool["observed_age_seconds"] == 0.0
    assert pool["all_windows_observed"] is True
    db.close()


def test_observed_at_invalid_does_not_fabricate_freshness(tmp_path: Path, monkeypatch):
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    bad_cases = [
        ("not-a-time", "not-a-time"),
        ("2026-12-22", "2026-12-22"),
        ("2026-12-22T00:00:00", "2026-12-22T00:00:00"),
        ("999999999999999999", "999999999999999999"),
        ("0001-01-01T00:00:00+01:00", "0001-01-01T00:00:00+01:00"),
        ("9999-12-31T23:50:00-02:00", "9999-12-31T23:50:00-02:00"),
        (1700000000, "1700000000"),
    ]
    for idx, (bad, expected_raw) in enumerate(bad_cases):
        sub = tmp_path / f"bad_{idx}"
        sub.mkdir(exist_ok=True)
        db, pool = _observed_pool(
            sub, monkeypatch, [_observed_window("5h_rolling", 60.0, bad)], now
        )
        assert pool["windows"][0]["observed_at"] == expected_raw
        assert pool["windows"][0]["observed_age_seconds"] is None
        assert pool["windows"][0]["evidence_state"] == "unknown"
        assert pool["oldest_observed_at"] is None
        assert pool["observed_age_seconds"] is None
        assert pool["all_windows_observed"] is False
        db.close()


def test_upstream_probe_warning_suspect_is_preserved(tmp_path: Path, monkeypatch):
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    win = _observed_window("5h_rolling", 70.0, "2026-12-21T23:55:00Z")
    win["probe_warning"] = {"evidence_state": "suspect", "sources": [{"evidence_state": "suspect"}]}
    db, pool = _observed_pool(tmp_path, monkeypatch, [win], now)
    assert pool["windows"][0]["evidence_state"] == "suspect"
    assert pool["evidence_state"] == "suspect"
    db.close()


# ---------------------------------------------------------------------------
# Read-only guarantee & latency target
# ---------------------------------------------------------------------------

def test_readonly_and_latency(tmp_path: Path):
    app, db, agg = _make_app(tmp_path)
    cfg_hash = (tmp_path / "config.yaml").read_bytes()
    pricing_hash = (tmp_path / "pricing.yaml").read_bytes()
    before = json.dumps(agg.get_quotas_summary(), sort_keys=True, ensure_ascii=False)
    with db.read_conn() as conn:
        n_snap = conn.execute("SELECT COUNT(*) AS n FROM quota_snapshots").fetchone()["n"]

    build_quota_advice(db, agg)  # warm caches
    samples = []
    for _ in range(5):
        t0 = time.perf_counter()
        build_quota_advice(db, agg)
        samples.append(time.perf_counter() - t0)

    assert (tmp_path / "config.yaml").read_bytes() == cfg_hash
    assert (tmp_path / "pricing.yaml").read_bytes() == pricing_hash
    assert json.dumps(agg.get_quotas_summary(), sort_keys=True, ensure_ascii=False) == before
    with db.read_conn() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM quota_snapshots").fetchone()["n"] == n_snap
    assert min(samples) < 0.010, f"advice engine too slow: {samples}"
    db.close()


# ---------------------------------------------------------------------------
# CLI advice subcommand
# ---------------------------------------------------------------------------

def test_cli_advice_subcommand(tmp_path: Path, monkeypatch, capsys):
    cli = _load_py_module(
        REPO_ROOT / "antigravity-plugin" / "skills" / "usage-hub" / "scripts" / "usage_hub_cli.py",
        "advice_cli_under_test",
    )
    fixture = _advice_fixture()
    calls: list[dict] = []

    def fake_http(path, method="GET", body=None, timeout=8.0, token=None):
        calls.append({"path": path, "method": method, "token": token})
        return fixture

    monkeypatch.setattr(cli, "ensure_hub_running", lambda: True)
    monkeypatch.setattr(cli, "_http_json", fake_http)

    assert cli.cmd_advice("general", False) == 0
    out = capsys.readouterr().out
    assert fixture["summary_text"].splitlines()[0] in out
    assert "Demo Sub" in out
    assert "5.0h 后重置" in out
    assert calls[-1]["path"] == "/api/v1/quotas/advice?task_kind=general"
    assert calls[-1]["method"] == "GET"

    assert cli.cmd_advice("general", True, token="tok-123") == 0
    out = capsys.readouterr().out
    assert json.loads(out) == fixture
    assert calls[-1]["token"] == "tok-123"

    assert cli.cmd_advice("batch job", False) == 0
    capsys.readouterr()
    assert calls[-1]["path"] == "/api/v1/quotas/advice?task_kind=batch%20job"

    # argparse wiring: advice subcommand exists with --task-kind / --json defaults.
    monkeypatch.setattr(cli, "cmd_advice", lambda kind, as_json, token=None: 0)
    monkeypatch.setattr("sys.argv", ["usage_hub_cli.py", "advice"])
    assert cli.main() == 0
    monkeypatch.setattr("sys.argv", ["usage_hub_cli.py", "advice", "--task-kind", "general", "--json"])
    assert cli.main() == 0


def test_cli_advice_auth_rejection_nonzero_exit(tmp_path: Path, monkeypatch, capsys):
    cli = _load_py_module(
        REPO_ROOT / "antigravity-plugin" / "skills" / "usage-hub" / "scripts" / "usage_hub_cli.py",
        "advice_cli_auth_under_test",
    )
    monkeypatch.setattr(cli, "ensure_hub_running", lambda: True)

    for code in (401, 403):
        def raise_auth(path, method="GET", body=None, timeout=8.0, token=None, _code=code):
            raise _http_error(_code)

        monkeypatch.setattr(cli, "_http_json", raise_auth)
        assert cli.cmd_advice("general", False) == 1
        captured = capsys.readouterr()
        assert "鉴权失败" in captured.err
        assert str(code) in captured.err
        assert "Demo Sub" not in captured.out  # never bypasses auth to render data

    def raise_404(path, method="GET", body=None, timeout=8.0, token=None):
        raise _http_error(404)

    monkeypatch.setattr(cli, "_http_json", raise_404)
    assert cli.cmd_advice("general", False) == 1
    assert "端点" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# MCP get_quota_advice tool
# ---------------------------------------------------------------------------

def test_mcp_get_quota_advice_tool(tmp_path: Path, monkeypatch):
    srv = _load_py_module(REPO_ROOT / "antigravity-plugin" / "bin" / "server.py", "advice_mcp_under_test")
    fixture = _advice_fixture()
    calls: list[str] = []

    def fake_http(path, timeout=5.0, token=None):
        calls.append(path)
        return fixture

    monkeypatch.setattr(srv, "_ensure_running", lambda: {"ok": True, "url": "http://127.0.0.1:8787", "started": False})
    monkeypatch.setattr(srv, "_http_get_json", fake_http)

    text = srv.get_quota_advice("general")
    assert fixture["summary_text"].splitlines()[0] in text
    assert "Demo Sub" in text
    assert "5.0h 后重置" in text
    assert "[推荐]" in text
    assert calls[-1] == "/api/v1/quotas/advice?task_kind=general"

    srv.get_quota_advice("batch job")
    assert calls[-1] == "/api/v1/quotas/advice?task_kind=batch%20job"

    # Existing tools and bootstrap logic remain intact.
    for name in ("open_usage_dashboard", "get_usage_summary", "ensure_hub_running", "_request_bootstrap_code"):
        assert callable(getattr(srv, name))


def test_mcp_get_quota_advice_auth_rejection(monkeypatch):
    srv = _load_py_module(REPO_ROOT / "antigravity-plugin" / "bin" / "server.py", "advice_mcp_auth_under_test")
    monkeypatch.setattr(srv, "_ensure_running", lambda: {"ok": True, "url": "http://127.0.0.1:8787", "started": False})

    for code in (401, 403):
        def raise_auth(path, timeout=5.0, token=None, _code=code):
            raise _http_error(_code)

        monkeypatch.setattr(srv, "_http_get_json", raise_auth)
        text = srv.get_quota_advice("general")
        assert str(code) in text
        assert "未鉴权" in text or "权限不足" in text
        assert "AGENT_USAGE_HUB_TOKEN" in text
        assert "Demo Sub" not in text  # no data rendered without auth

    def raise_404(path, timeout=5.0, token=None):
        raise _http_error(404)

    monkeypatch.setattr(srv, "_http_get_json", raise_404)
    assert "端点" in srv.get_quota_advice("general")
