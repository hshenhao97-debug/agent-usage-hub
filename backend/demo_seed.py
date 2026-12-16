"""Deterministic synthetic multi-agent demo dataset for Agent Usage Hub.

Used by `python -m backend.app --demo`, documentation screenshot capture, and
isolated UI tests. Never reads real user logs or personal configuration files.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from .config import APP_ROOT, format_utc
from .models import IngestBatchRequest


DEMO_WORK_CATALOG: dict[str, Any] = {
    "work_items": [
        {
            "work_id": "acme-api",
            "name": "Acme API Gateway",
            "sector": "Backend",
            "path_patterns": [r"acme-api"],
            "content_patterns": [r"\b(?:OAuth2|PostgreSQL|webhook|CSRF|WAL|schema)\b"],
        },
        {
            "work_id": "acme-console",
            "name": "Acme Web Console",
            "sector": "Frontend",
            "path_patterns": [r"acme-console"],
            "content_patterns": [r"\b(?:metrics grid|ECharts|design tokens|mobile bottom navigation)\b"],
        },
        {
            "work_id": "acme-analytics",
            "name": "Telemetry & Benchmarks",
            "sector": "Data",
            "path_patterns": [r"acme-analytics"],
            "content_patterns": [r"\b(?:inference|telemetry|ETL|benchmark)\b"],
        },
        {
            "work_id": "acme-docs",
            "name": "API Docs & SDK Guides",
            "sector": "Docs",
            "path_patterns": [r"acme-docs"],
            "content_patterns": [r"\b(?:OpenAPI|RFC|SDK examples|migration guide)\b"],
        },
        {
            "work_id": "system-heartbeat",
            "name": "System heartbeat",
        },
        {
            "work_id": "unclassified-pool",
            "name": "Unclassified",
        },
    ],
    "pin_rules": [],
    "off_ledger_subscriptions": [],
}


def build_demo_config(timezone_name: str = "Asia/Shanghai", access_token: str = "") -> dict[str, Any]:
    """Return a clean synthetic config with illustrative monthly subscription plans."""
    default_path = APP_ROOT / "config.default.yaml"
    cfg = yaml.safe_load(default_path.read_text(encoding="utf-8")) or {}
    cfg.setdefault("server", {})
    cfg["server"]["host"] = "127.0.0.1"
    cfg["server"]["port"] = 8787
    cfg["server"]["timezone"] = timezone_name
    cfg["server"]["access_token"] = access_token

    cfg.setdefault("collector", {})
    cfg["collector"]["read_local_provider_keys_for_balance"] = False
    cfg["collector"]["codex_state_backfill_enabled"] = False

    now_utc = datetime.now(timezone.utc)
    month_first = now_utc.replace(day=1)
    active_start = max(month_first, now_utc - timedelta(days=14))
    month_start = active_start.strftime("%Y-%m-%d")

    sample_plans: dict[str, tuple[float, str, str]] = {
        "codex-pro": (20.0, "USD", "Demo sample plan ($20/mo)"),
        "antigravity-plan": (20.0, "USD", "Demo sample plan ($20/mo)"),
        "claude-sub": (20.0, "USD", "Demo sample plan ($20/mo)"),
        "kimi-code-sub": (49.0, "CNY", "Demo sample plan (CNY 49/mo)"),
        "dashscope-token-plan": (39.0, "CNY", "Demo sample plan (CNY 39/mo)"),
    }
    for acct in cfg.get("accounts") or []:
        if not isinstance(acct, dict):
            continue
        aid = str(acct.get("account_id") or "")
        if aid in sample_plans:
            fee, currency, note = sample_plans[aid]
            acct["monthly_fee"] = fee
            acct["fee_currency"] = currency
            acct["fee_configured"] = True
            acct["active_from"] = month_start
            acct["active_to"] = None
            acct["subscription_status"] = "active"
            acct["billing_note"] = note

    return cfg


def write_demo_config(data_dir: Path, timezone_name: str = "Asia/Shanghai", access_token: str = "") -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg = build_demo_config(timezone_name=timezone_name, access_token=access_token)
    cfg_path = data_dir / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
    cat_path = data_dir / "work_catalog.yaml"
    cat_path.write_text(yaml.safe_dump(DEMO_WORK_CATALOG, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return cfg_path


def seed_demo_app(app: Any, now_utc: datetime | None = None) -> dict[str, int]:
    """Populate an isolated UsageDatabase + WorkLedger with rich synthetic data."""
    db = app.state.db
    now = now_utc or datetime.now(timezone.utc)
    now_iso = format_utc(now)

    def ts(days_ago: int = 0, hours_ago: float = 0.0, minutes_ago: float = 0.0) -> str:
        dt = now - timedelta(days=days_ago, hours=hours_ago, minutes=minutes_ago)
        return format_utc(dt)

    agents = [
        {"agent_id": "codex", "display_name": "Codex", "platform": "openai", "status": "running", "last_seen_at": now_iso},
        {"agent_id": "antigravity", "display_name": "Antigravity", "platform": "google", "status": "idle", "last_seen_at": ts(minutes_ago=14)},
        {"agent_id": "claude", "display_name": "Claude Code", "platform": "anthropic", "status": "idle", "last_seen_at": ts(minutes_ago=35)},
        {"agent_id": "kimi-code", "display_name": "Kimi Code", "platform": "moonshot", "status": "idle", "last_seen_at": ts(hours_ago=1.2)},
        {"agent_id": "hanako", "display_name": "Hanako", "platform": "multi", "status": "running", "last_seen_at": ts(minutes_ago=3)},
    ]

    # Tuple per turn: (input_uncached, cache_read, cache_write, output_total, reasoning, duration_ms, context_tokens, context_window)
    task_specs = [
        # Today — spread across recent working hours for an active, natural hourly curve
        {
            "task_id": "codex:demo_auth_refactor",
            "agent_id": "codex",
            "title": "Refactor OAuth2 token refresh & session rotation",
            "status": "running",
            "active_model": "gpt-6.3-astra",
            "provider": "openai",
            "workspace_path": "/workspace/acme-api",
            "project_name": "acme-api",
            "days_ago": 0,
            "base_hours_ago": 0.02,
            "turns": [
                (82_000, 480_000, 0, 18_400, 7_200, 3_600, 118_000, 400_000),
                (74_000, 560_000, 0, 21_200, 8_400, 4_100, 146_000, 400_000),
                (68_000, 620_000, 0, 19_600, 7_900, 3_900, 168_000, 400_000),
            ],
        },
        {
            "task_id": "ag:demo_dashboard_grid",
            "agent_id": "antigravity",
            "title": "Design responsive metrics grid & keyboard navigation",
            "status": "idle",
            "active_model": "gemini-4-neon",
            "provider": "google",
            "workspace_path": "/workspace/acme-console",
            "project_name": "acme-console",
            "days_ago": 0,
            "base_hours_ago": 1.3,
            "turns": [
                (94_000, 590_000, 0, 19_200, 6_400, 2_800, 128_000, 1_000_000),
                (86_000, 680_000, 0, 22_800, 7_200, 3_100, 152_000, 1_000_000),
                (79_000, 760_000, 0, 24_100, 7_800, 3_400, 174_000, 1_000_000),
            ],
        },
        {
            "task_id": "claude:demo_sql_migration",
            "agent_id": "claude",
            "title": "Audit PostgreSQL index migration & query plans",
            "status": "completed",
            "active_model": "claude-sonnet-4-6",
            "provider": "anthropic",
            "workspace_path": "/workspace/acme-api",
            "project_name": "acme-api",
            "days_ago": 0,
            "base_hours_ago": 2.6,
            "turns": [
                (78_000, 420_000, 38_000, 16_900, 0, 3_200, 108_000, 200_000),
                (69_000, 495_000, 32_000, 18_300, 0, 3_500, 131_000, 200_000),
                (61_000, 540_000, 24_000, 15_400, 0, 2_900, 148_000, 200_000),
            ],
        },
        {
            "task_id": "kimi:demo_docs_release",
            "agent_id": "kimi-code",
            "title": "Draft v2 OpenAPI specification & migration guide",
            "status": "completed",
            "active_model": "kimi-k3.1-pro",
            "provider": "kimi-code",
            "workspace_path": "/workspace/acme-docs",
            "project_name": "acme-docs",
            "days_ago": 0,
            "base_hours_ago": 4.1,
            "turns": [
                (68_000, 460_000, 0, 18_600, 0, 2_600, 96_000, 1_000_000),
                (59_000, 540_000, 0, 21_400, 0, 2_900, 124_000, 1_000_000),
                (54_000, 610_000, 0, 19_200, 0, 2_700, 142_000, 1_000_000),
            ],
        },
        {
            "task_id": "hanako:demo_eval_runner",
            "agent_id": "hanako",
            "title": "Benchmark streaming latency across inference nodes",
            "status": "running",
            "active_model": "deepseek-v4-pro",
            "provider": "deepseek",
            "workspace_path": "/workspace/acme-analytics",
            "project_name": "acme-analytics",
            "days_ago": 0,
            "base_hours_ago": 0.03,
            "turns": [
                (92_000, 410_000, 0, 21_800, 0, 3_100, 98_000, 128_000),
                (84_000, 490_000, 0, 24_200, 0, 3_400, 114_000, 128_000),
            ],
        },
        # Diagnostic showcase task: uncached replay + growing context -> realistic findings
        {
            "task_id": "hanako:demo_log_parser_debug",
            "agent_id": "hanako",
            "title": "Debug large telemetry ingestion parser with uncached replay",
            "status": "completed",
            "active_model": "MiniMax-M4",
            "provider": "minimax",
            "workspace_path": "/workspace/acme-analytics",
            "project_name": "acme-analytics",
            "days_ago": 0,
            "base_hours_ago": 5.4,
            "turns": [
                (115_000, 28_000, 0, 4_400, 0, 6_800, 143_000, 1_000_000),
                (138_000, 32_000, 0, 5_100, 0, 8_400, 170_000, 1_000_000),
                (162_000, 36_000, 0, 5_400, 0, 10_200, 198_000, 1_000_000),
                (185_000, 40_000, 0, 4_800, 0, 11_900, 225_000, 1_000_000),
            ],
        },
        # Previous 9 days — rich multi-day cadence & strong subscription-vs-API leverage
        {
            "task_id": "codex:demo_d1_webhook",
            "agent_id": "codex",
            "title": "Implement idempotent webhook retry queue",
            "status": "completed",
            "active_model": "gpt-6.3-astra",
            "provider": "openai",
            "workspace_path": "/workspace/acme-api",
            "project_name": "acme-api",
            "days_ago": 1,
            "base_hours_ago": 2.0,
            "turns": [
                (145_000, 920_000, 0, 38_400, 14_200, 4_200, 152_000, 400_000),
                (132_000, 1_040_000, 0, 41_100, 15_600, 4_600, 178_000, 400_000),
                (128_000, 1_120_000, 0, 36_800, 13_900, 4_100, 194_000, 400_000),
            ],
        },
        {
            "task_id": "ag:demo_d1_charts",
            "agent_id": "antigravity",
            "title": "Add interactive ECharts drill-down tooltips",
            "status": "completed",
            "active_model": "gemini-4-neon",
            "provider": "google",
            "workspace_path": "/workspace/acme-console",
            "project_name": "acme-console",
            "days_ago": 1,
            "base_hours_ago": 5.0,
            "turns": [
                (164_000, 1_150_000, 0, 42_600, 12_400, 3_500, 154_000, 1_000_000),
                (148_000, 1_260_000, 0, 46_900, 13_800, 3_800, 174_000, 1_000_000),
                (136_000, 1_340_000, 0, 44_200, 13_100, 3_700, 188_000, 1_000_000),
            ],
        },
        {
            "task_id": "claude:demo_d2_security",
            "agent_id": "claude",
            "title": "Review CSRF middleware & cookie SameSite hardening",
            "status": "completed",
            "active_model": "claude-opus-4-6",
            "provider": "anthropic",
            "workspace_path": "/workspace/acme-api",
            "project_name": "acme-api",
            "days_ago": 2,
            "base_hours_ago": 3.0,
            "turns": [
                (152_000, 990_000, 68_000, 39_200, 0, 5_100, 144_000, 200_000),
                (138_000, 1_135_000, 54_000, 41_700, 0, 4_900, 162_000, 200_000),
                (124_000, 1_260_000, 46_000, 37_400, 0, 4_500, 176_000, 200_000),
            ],
        },
        {
            "task_id": "kimi:demo_d2_arch_rfc",
            "agent_id": "kimi-code",
            "title": "Synthesize multi-region failover architecture RFC",
            "status": "completed",
            "active_model": "kimi-k3.1-pro",
            "provider": "kimi-code",
            "workspace_path": "/workspace/acme-docs",
            "project_name": "acme-docs",
            "days_ago": 2,
            "base_hours_ago": 6.0,
            "turns": [
                (182_000, 1_380_000, 0, 51_400, 0, 4_200, 185_000, 1_000_000),
                (164_000, 1_530_000, 0, 54_800, 0, 4_600, 218_000, 1_000_000),
                (152_000, 1_610_000, 0, 49_600, 0, 4_400, 232_000, 1_000_000),
            ],
        },
        {
            "task_id": "hanako:demo_d3_etl",
            "agent_id": "hanako",
            "title": "Tune batch ETL deduplication pipeline",
            "status": "completed",
            "active_model": "qwen4-max",
            "provider": "dashscope-coding",
            "workspace_path": "/workspace/acme-analytics",
            "project_name": "acme-analytics",
            "days_ago": 3,
            "base_hours_ago": 2.5,
            "turns": [
                (168_000, 1_080_000, 0, 44_500, 0, 3_700, 148_000, 1_000_000),
                (154_000, 1_225_000, 0, 48_200, 0, 3_900, 174_000, 1_000_000),
                (142_000, 1_310_000, 0, 42_900, 0, 3_800, 189_000, 1_000_000),
            ],
        },
        {
            "task_id": "codex:demo_d3_cli",
            "agent_id": "codex",
            "title": "Add JSON schema validation for config CLI",
            "status": "completed",
            "active_model": "gpt-6.3-astra",
            "provider": "openai",
            "workspace_path": "/workspace/acme-api",
            "project_name": "acme-api",
            "days_ago": 3,
            "base_hours_ago": 6.0,
            "turns": [
                (148_000, 940_000, 0, 36_100, 11_200, 3_300, 138_000, 400_000),
                (136_000, 1_095_000, 0, 39_900, 12_500, 3_500, 162_000, 400_000),
            ],
        },
        {
            "task_id": "ag:demo_d4_theme",
            "agent_id": "antigravity",
            "title": "Polish dark/light design tokens & accessibility contrast",
            "status": "completed",
            "active_model": "gemini-4-neon",
            "provider": "google",
            "workspace_path": "/workspace/acme-console",
            "project_name": "acme-console",
            "days_ago": 4,
            "base_hours_ago": 4.0,
            "turns": [
                (174_000, 1_390_000, 0, 48_600, 14_100, 3_900, 178_000, 1_000_000),
                (158_000, 1_545_000, 0, 51_400, 15_300, 4_200, 202_000, 1_000_000),
            ],
        },
        {
            "task_id": "claude:demo_d5_tests",
            "agent_id": "claude",
            "title": "Write property-based billing conservation tests",
            "status": "completed",
            "active_model": "claude-opus-4-6",
            "provider": "anthropic",
            "workspace_path": "/workspace/acme-api",
            "project_name": "acme-api",
            "days_ago": 5,
            "base_hours_ago": 3.0,
            "turns": [
                (161_000, 1_160_000, 72_000, 44_200, 0, 5_300, 162_000, 200_000),
                (144_000, 1_310_000, 59_000, 41_500, 0, 4_900, 178_000, 200_000),
            ],
        },
        {
            "task_id": "hanako:demo_d6_report",
            "agent_id": "hanako",
            "title": "Automate weekly benchmark regression summary",
            "status": "completed",
            "active_model": "deepseek-v4-pro",
            "provider": "deepseek",
            "workspace_path": "/workspace/acme-analytics",
            "project_name": "acme-analytics",
            "days_ago": 6,
            "base_hours_ago": 4.0,
            "turns": [
                (162_000, 910_000, 0, 38_800, 0, 4_100, 118_000, 128_000),
                (145_000, 1_050_000, 0, 41_400, 0, 4_400, 124_000, 128_000),
            ],
        },
        {
            "task_id": "kimi:demo_d7_changelog",
            "agent_id": "kimi-code",
            "title": "Curate SDK examples & bilingual quick-start docs",
            "status": "completed",
            "active_model": "kimi-k3.1-pro",
            "provider": "kimi-code",
            "workspace_path": "/workspace/acme-docs",
            "project_name": "acme-docs",
            "days_ago": 7,
            "base_hours_ago": 3.5,
            "turns": [
                (168_000, 1_240_000, 0, 46_800, 0, 3_600, 168_000, 1_000_000),
                (152_000, 1_390_000, 0, 49_600, 0, 3_900, 192_000, 1_000_000),
            ],
        },
        {
            "task_id": "codex:demo_d8_worker",
            "agent_id": "codex",
            "title": "Build incremental SQLite WAL snapshot reader",
            "status": "completed",
            "active_model": "gpt-6.3-astra",
            "provider": "openai",
            "workspace_path": "/workspace/acme-api",
            "project_name": "acme-api",
            "days_ago": 8,
            "base_hours_ago": 4.0,
            "turns": [
                (156_000, 1_120_000, 0, 42_400, 14_500, 4_300, 168_000, 400_000),
                (141_000, 1_275_000, 0, 44_100, 15_800, 4_700, 192_000, 400_000),
            ],
        },
        {
            "task_id": "ag:demo_d9_mobile",
            "agent_id": "antigravity",
            "title": "Implement mobile bottom navigation & drawer gestures",
            "status": "completed",
            "active_model": "gemini-4-neon",
            "provider": "google",
            "workspace_path": "/workspace/acme-console",
            "project_name": "acme-console",
            "days_ago": 9,
            "base_hours_ago": 2.5,
            "turns": [
                (159_000, 1_255_000, 0, 41_700, 12_600, 3_400, 162_000, 1_000_000),
                (143_000, 1_405_000, 0, 44_300, 13_900, 3_700, 186_000, 1_000_000),
            ],
        },
    ]

    tasks: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []

    for spec in task_specs:
        turns = spec["turns"]
        start_iso = ts(days_ago=spec["days_ago"], hours_ago=spec["base_hours_ago"] + 0.15 * len(turns))
        end_iso = ts(days_ago=spec["days_ago"], hours_ago=spec["base_hours_ago"])
        tasks.append(
            {
                "task_id": spec["task_id"],
                "agent_id": spec["agent_id"],
                "title": spec["title"],
                "status": spec["status"],
                "active_model": spec["active_model"],
                "workspace_path": spec["workspace_path"],
                "project_name": spec["project_name"],
                "started_at": start_iso,
                "last_active_at": end_iso,
                "ended_at": None if spec["status"] == "running" else end_iso,
            }
        )
        for idx, (inp, cr, cw, out, reas, dur, ctx, ctx_win) in enumerate(turns, 1):
            ev_iso = ts(
                days_ago=spec["days_ago"],
                hours_ago=spec["base_hours_ago"] + 0.15 * (len(turns) - idx),
            )
            events.append(
                {
                    "event_id": f"{spec['task_id']}:turn_{idx}",
                    "agent_id": spec["agent_id"],
                    "task_id": spec["task_id"],
                    "provider": spec["provider"],
                    "model_raw": spec["active_model"],
                    "turn_index": idx,
                    "input_uncached": inp,
                    "cache_read": cr,
                    "cache_write": cw,
                    "output_total": out,
                    "reasoning_tokens": reas,
                    "context_tokens": ctx,
                    "context_window": ctx_win,
                    "duration_ms": dur,
                    "duration_quality": "exact",
                    "ttft_ms": max(240, int(dur * 0.22)),
                    "decode_tps": round(out / max(0.5, dur / 1000.0), 1),
                    "tool_calls_count": 2 if idx % 2 else 1,
                    "occurred_at": ev_iso,
                }
            )

    reset_5h = format_utc(now + timedelta(hours=3, minutes=18))
    reset_7d = format_utc(now + timedelta(days=4, hours=9))
    reset_ag = format_utc(now + timedelta(days=2, hours=14))

    quotas = [
        {
            "account_id": "codex-pro",
            "window_name": "5h_rolling",
            "used_value": 34.0,
            "limit_value": 100.0,
            "remaining_value": 66.0,
            "unit": "percent",
            "resets_at": reset_5h,
            "source_kind": "embedded_log",
            "observed_at": now_iso,
        },
        {
            "account_id": "codex-pro",
            "window_name": "7d_weekly",
            "used_value": 52.0,
            "limit_value": 100.0,
            "remaining_value": 48.0,
            "unit": "percent",
            "resets_at": reset_7d,
            "source_kind": "embedded_log",
            "observed_at": now_iso,
        },
        {
            "account_id": "antigravity-plan",
            "window_name": "7d_gemini",
            "used_value": 38.0,
            "limit_value": 100.0,
            "remaining_value": 62.0,
            "unit": "percent",
            "resets_at": reset_ag,
            "source_kind": "exact_api",
            "observed_at": now_iso,
        },
        {
            "account_id": "antigravity-plan",
            "window_name": "5h_rolling",
            "used_value": 24.0,
            "limit_value": 100.0,
            "remaining_value": 76.0,
            "unit": "percent",
            "resets_at": reset_5h,
            "source_kind": "exact_api",
            "observed_at": now_iso,
        },
        {
            "account_id": "antigravity-plan",
            "window_name": "7d_claude",
            "used_value": 68.0,
            "limit_value": 100.0,
            "remaining_value": 32.0,
            "unit": "percent",
            "resets_at": reset_ag,
            "source_kind": "exact_api",
            "observed_at": now_iso,
        },
        {
            "account_id": "kimi-code-sub",
            "window_name": "5h_rolling",
            "used_value": 19.0,
            "limit_value": 100.0,
            "remaining_value": 81.0,
            "unit": "percent",
            "resets_at": reset_5h,
            "source_kind": "exact_api",
            "observed_at": now_iso,
        },
        {
            "account_id": "kimi-code-sub",
            "window_name": "7d_weekly",
            "used_value": 31.0,
            "limit_value": 100.0,
            "remaining_value": 69.0,
            "unit": "percent",
            "resets_at": reset_7d,
            "source_kind": "exact_api",
            "observed_at": now_iso,
        },
        {
            "account_id": "deepseek-api",
            "window_name": "cash_balance",
            "used_value": 0.0,
            "limit_value": None,
            "remaining_value": 148.60,
            "unit": "cny",
            "source_kind": "exact_api",
            "observed_at": now_iso,
        },
    ]

    heartbeats = [
        {"adapter_id": aid, "status": "ok", "last_sync_at": now_iso, "events_ingested": 6}
        for aid in ("codex", "antigravity", "claude", "kimi", "hanako")
    ]

    batch = IngestBatchRequest.model_validate(
        {
            "agents": agents,
            "tasks": tasks,
            "events": events,
            "quotas": quotas,
            "heartbeats": heartbeats,
        }
    )
    res = db.ingest_batch(batch)
    if getattr(app.state, "work_ledger", None) is not None:
        app.state.work_ledger.refresh(full=True)
    return {
        "tasks": len(tasks),
        "events": len(events),
        "quotas": len(quotas),
        "ingested_events": int(res.get("events_ingested", len(events))),
    }
