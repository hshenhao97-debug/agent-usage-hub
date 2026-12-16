"""Open-source sanitization, security, config-driven routing, cross-platform decode, and synthetic-home verification."""
from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from backend.adapters.antigravity import AntigravityAdapter
from backend.adapters.claude import ClaudeAdapter, decode_claude_project_dir
from backend.adapters.codex import CodexAdapter
from backend.adapters.hanako import HanakoAdapter
from backend.adapters.kimi import KimiAdapter
from backend.app import create_app


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_synthetic_multi_agent_end_to_end_sync(tmp_path: Path):
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    day_path = now_dt.strftime("%Y/%m/%d").split("/")

    # 1. Synthetic Hanako usage-ledger.sqlite
    hana_home = tmp_path / "hana_home"
    hana_home.mkdir(parents=True)
    hconn = sqlite3.connect(hana_home / "usage-ledger.sqlite")
    hconn.execute(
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
    entry_payload = {
        "requestId": "req_hana_syn_1",
        "attribution": {"agentId": "hanako", "sessionId": "sess-hana-1"},
        "source": {"kind": "tui"},
        "model": {"provider": "deepseek", "modelId": "deepseek-v4-pro"},
        "usage": {
            "input": 2000,
            "cacheRead": 8000,
            "cacheWrite": 0,
            "output": 500,
            "totalTokens": 10500,
        },
        "durationMs": 1200,
    }
    hconn.execute(
        "INSERT INTO usage_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (1, "req_hana_syn_1", now_iso, now_iso, "ok", "deepseek", "deepseek-v4-pro", json.dumps(entry_payload)),
    )
    hconn.commit()
    hconn.close()

    # 2. Synthetic Codex rollout JSONL
    codex_home = tmp_path / "codex_home"
    cx_dir = codex_home / "sessions" / day_path[0] / day_path[1] / day_path[2]
    cx_dir.mkdir(parents=True)
    tid = "01990000-0000-7000-8000-000000000001"
    (cx_dir / f"rollout-{tid[:8]}.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"timestamp": now_iso, "type": "session_meta", "payload": {"id": tid, "cwd": str(tmp_path / "proj-a"), "model_provider": "openai"}}),
                json.dumps({"timestamp": now_iso, "type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}),
                json.dumps(
                    {
                        "timestamp": now_iso,
                        "type": "token_usage_record",
                        "ordinal": 1,
                        "payload": {
                            "thread_id": tid,
                            "response_id": "resp_codex_syn_1",
                            "usage": {"input_tokens": 3000, "cached_input_tokens": 1000, "output_tokens": 400},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 3. Synthetic Antigravity transcript JSONL
    ag_home = tmp_path / "ag_home"
    ag_log = ag_home / "brain" / "conv-ag-syn-1" / ".system_generated" / "logs" / "transcript.jsonl"
    ag_log.parent.mkdir(parents=True)
    ag_log.write_text(
        "\n".join(
            [
                json.dumps({"type": "USER_INPUT", "created_at": now_iso, "content": "Analyze synthetic trace"}),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": now_iso,
                        "step_index": 1,
                        "model": "gemini-4-neon",
                        "input_tokens": 4000,
                        "cache_read_tokens": 16000,
                        "output_tokens": 600,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 4. Synthetic Kimi Code wire.jsonl
    kimi_work = tmp_path / "kimi_work_empty"
    kimi_code = tmp_path / "kimi_code"
    kw_wire = kimi_code / "sessions" / "ws-1" / "sess-kimi-1" / "agents" / "main" / "wire.jsonl"
    kw_wire.parent.mkdir(parents=True)
    kw_wire.write_text(
        "\n".join(
            [
                json.dumps({"type": "turn.prompt", "time": now_iso, "input": "Kimi synthetic task"}),
                json.dumps({"type": "llm.request", "time": now_iso, "provider": "moonshot", "model": "kimi-k3.1-pro"}),
                json.dumps(
                    {
                        "type": "usage.record",
                        "time": now_iso,
                        "model": "kimi-k3.1-pro",
                        "usage": {"inputOther": 1500, "inputCacheRead": 500, "inputCacheCreation": 0, "output": 200},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 5. Synthetic Claude Code JSONL
    claude_dir = tmp_path / "claude_dir"
    cl_dir = claude_dir / "projects" / "-Users-alice-demo-repo"
    cl_dir.mkdir(parents=True)
    (cl_dir / "sess-claude-1.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": "sess-claude-1",
                "timestamp": now_iso,
                "requestId": "req_cl_syn_1",
                "message": {
                    "model": "claude-sonnet-5",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1200, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 0, "output_tokens": 300},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    data_dir = tmp_path / "hub_data"
    app = create_app(data_dir=data_dir, enable_collectors=False)
    db = app.state.db
    adapters = [
        HanakoAdapter(hana_home=hana_home),
        CodexAdapter(codex_home=codex_home),
        AntigravityAdapter(ag_home=ag_home),
        KimiAdapter(kimi_work_home=kimi_work, kimi_code_home=kimi_code),
        ClaudeAdapter(claude_dir=claude_dir),
    ]
    for ad in adapters:
        batch = ad.sync(db, backfill_days=7)
        assert len(batch.events) >= 1, f"Adapter {ad.adapter_id} emitted no events"
        db.ingest_batch(batch)
        # Second incremental run must emit 0 duplicates
        batch2 = ad.sync(db, backfill_days=7)
        assert len(batch2.events) == 0, f"Adapter {ad.adapter_id} re-emitted events on incremental sync"

    client = TestClient(app)
    ov = client.get("/api/v1/overview?start_date=all&end_date=all").json()
    # 10500 + 3400 + 20600 + 2200 + 2300 = 39000
    assert ov["kpi"]["total_tokens"] == 39_000
    assert ov["kpi"]["requests"] == 5
    agent_ids = {c["agent_id"] for c in ov["agents"] if c.get("has_history")}
    assert {"hanako", "codex", "antigravity", "claude"}.issubset(agent_ids)
    assert any(aid.startswith("kimi") for aid in agent_ids)


def test_claude_decode_project_dir_cross_platform(tmp_path: Path):
    # Existing directory with hyphenated names resolves accurately by greedy prefix match
    proj = tmp_path / "my-org" / "agent-usage-hub"
    proj.mkdir(parents=True)
    parts = proj.parts
    if parts[0].endswith(":\\"):
        drive = parts[0][0]
        encoded_disk = f"{drive}--" + "-".join(parts[1:])
    else:
        encoded_disk = "-" + "-".join(p.strip("/") for p in parts if p != "/")
    decoded_disk = decode_claude_project_dir(encoded_disk)
    assert Path(decoded_disk) == proj

    # Non-existent cross-OS POSIX path preserves container & hyphenated leaf repo name
    assert decode_claude_project_dir("-Users-alice-agent-usage-hub") == "/Users/alice/agent-usage-hub"
    assert decode_claude_project_dir("-home-dev-projects-my-service") == "/home/dev/projects/my-service"
    assert decode_claude_project_dir("C--Users-alice-repos-web-app") == r"C:\Users\alice\repos\web-app"


def test_config_driven_account_routing_and_non_resurrection(tmp_path: Path):
    default_cfg = yaml.safe_load((REPO_ROOT / "config.default.yaml").read_text(encoding="utf-8"))
    # Remove claude-sub & moonshot-api and add a custom team account routing rule
    custom_accounts = [a for a in default_cfg["accounts"] if a["account_id"] not in ("claude-sub", "moonshot-api")]
    custom_accounts.insert(
        0,
        {
            "account_id": "team-openai-gateway",
            "platform": "openai",
            "display_name": "Team OpenAI Gateway",
            "plan_type": "payg",
            "billing_mode": "budget_estimate",
            "currency": "USD",
            "monthly_budget": 100.0,
            "linked_agents": ["hanako"],
            "routing": {"agents": ["hanako"], "providers": ["openai"]},
            "quota_source": "budget_estimate",
        },
    )
    default_cfg["accounts"] = custom_accounts
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump(default_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    # Reboot app (triggers _merge_missing_config_defaults + sync_accounts_from_config)
    app = create_app(data_dir=tmp_path, enable_collectors=False)
    db = app.state.db

    # Deleted accounts must NEVER resurrect in config.yaml or SQLite accounts table!
    reloaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    cfg_ids = {a["account_id"] for a in reloaded["accounts"]}
    assert "claude-sub" not in cfg_ids
    assert "moonshot-api" not in cfg_ids
    assert "team-openai-gateway" in cfg_ids

    with db.read_conn() as conn:
        db_ids = {r["account_id"] for r in conn.execute("SELECT account_id FROM accounts").fetchall()}
    assert "claude-sub" not in db_ids
    assert "moonshot-api" not in db_ids

    # Dynamic config-driven routing honors team-openai-gateway for hanako + openai
    assert db._resolve_account_id("hanako", "openai", None) == "team-openai-gateway"


def test_provider_directory_reachable_and_endpoint(tmp_path: Path):
    client = TestClient(create_app(data_dir=tmp_path, enable_collectors=False))

    pd_resp = client.get("/api/v1/provider-directory")
    assert pd_resp.status_code == 200
    pd_data = pd_resp.json()
    assert "providers" in pd_data and "openai" in pd_data["providers"]
    assert pd_data["providers"]["openai"]["platform"] == "openai"
    assert "installed_agents" in pd_data and "hanako" in pd_data["installed_agents"]

    q_resp = client.get("/api/v1/quotas?start_date=all&end_date=all")
    assert q_resp.status_code == 200
    q_by_id = {q["account_id"]: q for q in q_resp.json()["quotas"]}
    # Providers with official upstream query endpoints/CLIs expose reachable=True
    assert q_by_id["moonshot-api"]["reachable"] is True
    assert q_by_id["moonshot-api"]["query_kind"] == "balance"
    assert q_by_id["deepseek-api"]["reachable"] is True
    assert q_by_id["antigravity-plan"]["reachable"] is True
    assert q_by_id["antigravity-plan"]["has_live_snapshot"] is False
    # Embedded-log and local-estimate accounts expose reachable=False with honest notes
    assert q_by_id["codex-pro"]["reachable"] is False
    assert q_by_id["codex-pro"]["query_kind"] == "embedded_log"
    assert q_by_id["gemini-api"]["reachable"] is False
    assert q_by_id["gemini-api"]["query_kind"] == "budget"


def test_access_token_auth_and_cookie_flow(tmp_path: Path):
    cfg = yaml.safe_load((REPO_ROOT / "config.default.yaml").read_text(encoding="utf-8"))
    cfg["server"]["access_token"] = "oss-secret-token-123"
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    client = TestClient(create_app(data_dir=tmp_path, enable_collectors=False))

    # Health stays reachable without secret leakage; status reports unauthenticated
    health = client.get("/api/v1/health").json()
    assert health["ok"] is True and health["auth_required"] is True
    st0 = client.get("/api/v1/auth/status").json()
    assert st0["auth_required"] is True and st0["authenticated"] is False
    assert client.get("/api/v1/overview").status_code == 401
    assert client.get("/api/v1/provider-directory").status_code == 401
    # P0-3: Query ?token= must NOT authenticate browser URLs
    assert client.get("/api/v1/overview?token=oss-secret-token-123").status_code == 401

    # Bearer header unlocks read + restricted external ingest endpoints
    ok_bearer = client.get("/api/v1/overview", headers={"Authorization": "Bearer oss-secret-token-123"})
    assert ok_bearer.status_code == 200
    assert client.post("/api/v1/ingest/batch", json={"events": []}).status_code == 401
    assert (
        client.post(
            "/api/v1/ingest/batch",
            json={"events": []},
            headers={"Authorization": "Bearer oss-secret-token-123"},
        ).status_code
        == 200
    )
    # P0-3: External /ingest/batch forbids spoofing exact_api quota snapshots or writing internal cursors
    spoof_resp = client.post(
        "/api/v1/ingest/batch",
        json={
            "quotas": [
                {
                    "account_id": "codex-pro",
                    "window_name": "7d_weekly",
                    "used_value": 1.0,
                    "source_kind": "exact_api",
                    "observed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            ]
        },
        headers={"Authorization": "Bearer oss-secret-token-123"},
    )
    assert spoof_resp.status_code == 422

    # Login endpoint sets revocable HttpOnly session cookie (value != raw access_token)
    bad_login = client.post("/api/v1/auth/login", json={"token": "wrong-token"})
    assert bad_login.status_code == 401

    good_login = client.post("/api/v1/auth/login", json={"token": "oss-secret-token-123"})
    assert good_login.status_code == 200
    assert "usage_hub_session" in client.cookies
    saved_sid = client.cookies["usage_hub_session"]
    assert saved_sid != "oss-secret-token-123"
    st1 = client.get("/api/v1/auth/status").json()
    assert st1["auth_required"] is True and st1["authenticated"] is True
    assert client.get("/api/v1/overview").status_code == 200

    # Logout genuinely revokes session on server even if old cookie is replayed
    assert client.post("/api/v1/auth/logout").status_code == 200
    assert client.get("/api/v1/overview").status_code == 401
    assert client.get("/api/v1/overview", cookies={"usage_hub_session": saved_sid}).status_code == 401

    # Single-use MCP bootstrap code flow: works once, sets HttpOnly session cookie, fails on replay
    boot = client.post("/api/v1/auth/bootstrap", headers={"Authorization": "Bearer oss-secret-token-123"})
    assert boot.status_code == 200
    code = boot.json()["bootstrap_code"]
    assert code and code != "oss-secret-token-123"
    ex1 = client.get(f"/api/v1/auth/bootstrap?code={code}&theme=dark", follow_redirects=False)
    assert ex1.status_code == 303
    assert "token=" not in ex1.headers.get("location", "")
    assert "code=" not in ex1.headers.get("location", "")
    assert client.get("/api/v1/overview").status_code == 200
    ex2 = client.get(f"/api/v1/auth/bootstrap?code={code}", follow_redirects=False)
    assert ex2.status_code == 401


def test_write_csrf_same_origin_enforcement(tmp_path: Path):
    client = TestClient(create_app(data_dir=tmp_path, enable_collectors=False))

    assert client.post("/api/v1/sync/now", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post("/api/v1/sync/now", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/v1/sync/now", headers={"Origin": "null"}).status_code == 403
    assert (
        client.post(
            "/api/v1/bundles",
            json={"name": "evil", "keyword_query": "x"},
            headers={"Origin": "http://attacker.local:9999"},
        ).status_code
        == 403
    )

    # Allowed same-origin or localhost Vite dev origin passes CSRF check
    same_origin = client.post(
        "/api/v1/bundles",
        json={"name": "local-bundle", "keyword_query": "demo"},
        headers={"Origin": "http://127.0.0.1:8787"},
    )
    assert same_origin.status_code == 200


def _load_py_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_and_mcp_server_token_passthrough(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "hub_data"
    data_dir.mkdir(parents=True)
    (data_dir / "config.yaml").write_text(
        yaml.safe_dump({"server": {"access_token": "cfg-token-456"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_USAGE_HUB_DATA_DIR", str(data_dir))
    monkeypatch.delenv("AGENT_USAGE_HUB_TOKEN", raising=False)

    cli_mod = _load_py_module(
        REPO_ROOT / "antigravity-plugin" / "skills" / "usage-hub" / "scripts" / "usage_hub_cli.py",
        "oss_usage_hub_cli",
    )
    srv_mod = _load_py_module(
        REPO_ROOT / "antigravity-plugin" / "bin" / "server.py",
        "oss_mcp_server",
    )

    assert cli_mod._resolve_access_token() == "cfg-token-456"
    assert srv_mod._resolve_access_token() == "cfg-token-456"
    assert cli_mod._resolve_access_token("cli-override-789") == "cli-override-789"

    monkeypatch.setenv("AGENT_USAGE_HUB_TOKEN", "env-override-999")
    assert cli_mod._resolve_access_token() == "env-override-999"
    assert srv_mod._resolve_access_token() == "env-override-999"


def test_oss_repository_privacy_hygiene():
    forbidden_tokens = [
        "huang",
        "012368",
        "Gmail",
        "Google Play",
        "支付宝",
        "澳区",
        "SuperGrok",
        "Allegro",
        "Allegretto",
        "246.02",
        "13.52",
        "6708",
        "锂电",
        "碳管",
        "投后",
        "投管",
        "述职",
        # v2.0.3 OSS release gate additions
        "SHON",
        "Shon",
        "neko",
        "8790",
        "agent-bridge",
        "hanako-patches",
        "HanaAgent.exe",
        "MyWorkType",
        "WorkBuddy",
        "01a12559",
        "a6b90aa3",
        "118,940",
        "113,287",
    ]
    # Short alphanumeric tokens are matched case-insensitively on word boundaries so
    # vendored bundles (e.g. the Esperanto word "Nekonata" in zod locales) and
    # lockfile integrity hashes cannot trigger false positives.
    boundary_tokens = {
        "SHON", "Shon", "neko", "8790", "MyWorkType", "WorkBuddy", "01a12559", "a6b90aa3",
    }
    boundary_res = {
        tok: re.compile(r"\b" + re.escape(tok) + r"\b", re.IGNORECASE)
        for tok in boundary_tokens
    }
    # dist/ is a generated, git-ignored build artifact, not published source.
    skip_dirs = {".git", "node_modules", "__pycache__", ".pytest_cache", "dist"}
    text_exts = {".py", ".pyw", ".ts", ".tsx", ".js", ".mjs", ".css", ".html", ".json", ".yaml", ".yml", ".md", ".cmd", ".ps1", ".txt"}

    hits: list[str] = []
    for path in REPO_ROOT.rglob("*"):
        if any(part in skip_dirs for part in path.parts):
            continue
        if not path.is_file() or path.suffix.lower() not in text_exts:
            continue
        # Self-reference inside this test file's own forbidden list is exempt
        if path.resolve() == Path(__file__).resolve():
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        rel = path.relative_to(REPO_ROOT).as_posix()
        seen: set[str] = set()
        for tok in forbidden_tokens:
            key = tok.casefold()
            if key in seen:
                continue
            if tok in boundary_res:
                found = boundary_res[tok].search(content) is not None
            else:
                found = tok in content
            if found:
                seen.add(key)
                hits.append(f"{rel} contains {tok!r}")
        # Case-insensitive zero-hit gate for the cloud-sync directory name.
        if re.search(r"onedrive", content, re.IGNORECASE):
            hits.append(f"{rel} contains 'onedrive' (case-insensitive)")

    assert not hits, "OSS privacy hygiene gate failed:\n" + "\n".join(hits[:30])


def test_p0_1_account_routing_matrix_order_independent(tmp_path: Path):
    """P0-1: Legacy 12-account config without routing rules routes identically in forward & reverse order without sub leakage."""
    from backend.adapters.quotas import QuotaPoller
    from backend.db import UsageDatabase

    legacy_accounts = [
        {"account_id": "codex-pro", "platform": "openai", "plan_type": "pro", "billing_mode": "window_percent", "quota_source": "codex_embedded", "linked_agents": ["codex", "hanako"]},
        {"account_id": "antigravity-plan", "platform": "google", "plan_type": "google_ai_plan", "billing_mode": "window_percent", "quota_source": "antigravity_waterline", "linked_agents": ["antigravity"]},
        {"account_id": "kimi-code-sub", "platform": "moonshot", "plan_type": "subscription", "billing_mode": "window_percent", "quota_source": "kimi_code_api", "linked_agents": ["kimi-work", "kimi-code"]},
        {"account_id": "dashscope-token-plan", "platform": "alibaba", "plan_type": "subscription", "billing_mode": "budget_estimate", "quota_source": "budget_estimate", "linked_agents": ["hanako"]},
        {"account_id": "moonshot-api", "platform": "moonshot", "plan_type": "payg", "billing_mode": "balance", "quota_source": "moonshot_balance", "linked_agents": ["hanako"]},
        {"account_id": "deepseek-api", "platform": "deepseek", "plan_type": "payg", "billing_mode": "balance", "quota_source": "deepseek_balance", "linked_agents": ["hanako"]},
        {"account_id": "gemini-api", "platform": "google", "plan_type": "payg", "billing_mode": "budget_estimate", "quota_source": "budget_estimate", "linked_agents": ["hanako"]},
        {"account_id": "openai-api", "platform": "openai", "plan_type": "payg", "billing_mode": "promo_credit", "quota_source": "promo_credit", "linked_agents": ["hanako"]},
        {"account_id": "dashscope-api", "platform": "alibaba", "plan_type": "payg", "billing_mode": "budget_estimate", "quota_source": "budget_estimate", "linked_agents": ["hanako"]},
        {"account_id": "xai-api", "platform": "xai", "plan_type": "payg", "billing_mode": "budget_estimate", "quota_source": "budget_estimate", "linked_agents": ["hanako"]},
        {"account_id": "claude-sub", "platform": "anthropic", "plan_type": "subscription", "billing_mode": "window_percent", "quota_source": "historical_inactive", "linked_agents": ["claude"]},
        {"account_id": "minimax-api", "platform": "minimax", "plan_type": "payg", "billing_mode": "budget_estimate", "quota_source": "budget_estimate", "linked_agents": ["hanako"]},
    ]
    expected = [
        ("hanako", "openai", "openai-api"),
        ("hanako", "openai-codex", "codex-pro"),
        ("hanako", "dashscope", "dashscope-api"),
        ("hanako", "dashscope-token-plan", "dashscope-token-plan"),
        ("hanako", "dashscope-coding", "dashscope-token-plan"),
        ("hanako", "kimi-coding", "kimi-code-sub"),
        ("hanako", "moonshot", "moonshot-api"),
        ("hanako", "deepseek", "deepseek-api"),
        ("hanako", "gemini", "gemini-api"),
        ("hanako", "xai", "xai-api"),
        ("hanako", "minimax", "minimax-api"),
        ("hanako", "anthropic", "unresolved"),
        ("hanako", "unknown", "unresolved"),
        ("codex", "openai", "codex-pro"),
        ("antigravity", "google", "antigravity-plan"),
        ("antigravity", "openai", "antigravity-plan"),
        ("kimi-code", "moonshot", "kimi-code-sub"),
        ("claude", "anthropic", "claude-sub"),
    ]
    for idx, acct_order in enumerate((legacy_accounts, list(reversed(legacy_accounts)))):
        db = UsageDatabase(data_dir=tmp_path / f"order_{idx}", accounts_cfg=acct_order)
        for ag, prov, exp in expected:
            assert db._resolve_account_id(ag, prov, None) == exp, f"order={idx} {ag}/{prov}"
        db.close()

    # Empty explicit account list must NEVER fall back to default quota account or guess subscription
    db_empty = UsageDatabase(data_dir=tmp_path / "empty_accts", accounts_cfg=[])
    assert db_empty._resolve_account_id("codex", "openai", None) == "unresolved"
    assert db_empty.resolve_account_for_quota("codex_embedded") is None
    db_empty.close()
    poller = QuotaPoller({"accounts": []})
    assert poller._resolve_quota_account("deepseek_balance") is None
    # Ambiguous quota_source matching 2 accounts must return None
    poller_dup = QuotaPoller(
        {
            "accounts": [
                {"account_id": "ds-1", "quota_source": "deepseek_balance"},
                {"account_id": "ds-2", "quota_source": "deepseek_balance"},
            ]
        }
    )
    assert poller_dup._resolve_quota_account("deepseek_balance") is None


def test_p0_2_readonly_yaml_and_billing_conservation(tmp_path: Path):
    """P0-2: Existing config/pricing YAML byte-hashes never mutate on startup; historical removed accounts archive cleanly."""
    import hashlib
    from backend.billing import allocate_largest_remainder, replay_promo_credit_ledger
    from backend.models import IngestBatchRequest, UsageEventIn

    cfg_path = tmp_path / "config.yaml"
    pricing_path = tmp_path / "pricing.yaml"
    cfg_raw = yaml.safe_load((REPO_ROOT / "config.default.yaml").read_text(encoding="utf-8"))
    cfg_path.write_text(yaml.safe_dump(cfg_raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    pricing_path.write_text("exchange_rate_cny_per_usd: 7.25\nmodels:\n  default:\n    input: 1.0\n    output: 2.0\n", encoding="utf-8")

    cfg_h0 = hashlib.sha256(cfg_path.read_bytes()).hexdigest()
    pr_h0 = hashlib.sha256(pricing_path.read_bytes()).hexdigest()

    app = create_app(data_dir=tmp_path, enable_collectors=False)
    assert hashlib.sha256(cfg_path.read_bytes()).hexdigest() == cfg_h0
    assert hashlib.sha256(pricing_path.read_bytes()).hexdigest() == pr_h0

    # Ingest one event under codex-pro, then remove codex-pro from accounts -> must archive=1 (NOT delete)
    db = app.state.db
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.ingest_batch(
        IngestBatchRequest(
            events=[
                UsageEventIn(
                    event_id="ev-archive-test-1",
                    agent_id="codex",
                    task_id="codex:arch-1",
                    provider="openai",
                    model_raw="gpt-6.2-sol",
                    input_uncached=1000,
                    output_total=200,
                    occurred_at=now_iso,
                )
            ]
        )
    )
    db.sync_accounts_from_config([a for a in cfg_raw["accounts"] if a["account_id"] != "codex-pro"])
    with db.read_conn() as conn:
        row = conn.execute("SELECT account_id, archived FROM accounts WHERE account_id = 'codex-pro'").fetchone()
    assert row is not None and int(row["archived"]) == 1
    assert db._is_subscription_account("codex-pro") is True
    db.close()

    # Shared billing kernel: exact integer micro-USD largest-remainder conservation & multi-grant FEFO
    alloc = allocate_largest_remainder(1_000_000, [("a", 1), ("b", 1), ("c", 1)])
    assert sum(alloc.values()) == 1_000_000
    assert alloc == {"a": 333_334, "b": 333_333, "c": 333_333}

    ledger = replay_promo_credit_ledger(
        accounts_rows=[
            {
                "account_id": "openai-api",
                "display_name": "OpenAI API",
                "platform": "openai",
                "config_json": json.dumps(
                    {
                        "credit_grants": [
                            {"grant_id": "g2", "amount_usd": 10.0, "start": "2026-01-01", "end": "2026-12-31", "source_subscription": "sub-b"},
                            {"grant_id": "g1", "amount_usd": 5.0, "start": "2026-01-01", "end": "2026-06-30", "source_subscription": "sub-a"},
                        ]
                    }
                ),
            }
        ],
        credit_events=[
            {"event_id": "e1", "account_id": "openai-api", "agent_id": "hanako", "task_id": "t1", "local_date": "2026-05-01", "local_hour": 10, "total_tokens": 1000, "cost_usd": 8.0},
        ],
        today_str="2026-05-02",
    )
    assert ledger["event_split_micro"]["e1"] == (8_000_000, 0)
    # Single event spanning 2 grants records both grant allocations explicitly (5.0 from g1 + 3.0 from g2)
    allocs = ledger["event_grant_allocations"]["e1"]
    assert [(a.grant_id, a.covered_micro) for a in allocs] == [("g1", 5_000_000), ("g2", 3_000_000)]


def test_demo_seed_isolated_and_conserved(tmp_path: Path):
    """Demo dataset seeds all 5 agents, configured plans, quotas, diagnostics, and conserved WorkLedger."""
    from datetime import timedelta
    from fastapi.testclient import TestClient
    from backend.demo_seed import seed_demo_app, write_demo_config

    write_demo_config(tmp_path)
    app = create_app(data_dir=tmp_path, enable_collectors=False, work_ledger_sources={})
    stats = seed_demo_app(app)
    assert stats["tasks"] >= 10
    assert stats["events"] >= 20

    with TestClient(app) as client:
        start_str = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d")
        end_str = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
        qstr = f"start_date={start_str}&end_date={end_str}"

        ov = client.get(f"/api/v1/overview?{qstr}").json()
        assert ov["kpi"]["total_tokens"] > 20_000_000
        assert len(ov["agents"]) >= 5

        quotas = client.get(f"/api/v1/quotas?{qstr}").json()
        configured_subs = [a for a in quotas["quotas"] if a.get("plan_type") == "subscription" and a.get("fee_configured")]
        assert len(configured_subs) >= 4
        ca = quotas["cost_analysis"]
        assert ca["all_api_equiv_usd"] > ca["total_cash_usd"] > 0
        assert ca["overall_sub_roi_multiple"] is not None and ca["overall_sub_roi_multiple"] > 1.5

        diag = client.get(f"/api/v1/diagnostics?{qstr}").json()
        assert diag["health_score"] < 100
        assert len(diag["findings"]) >= 1

        wl = client.get("/api/v1/work-ledger").json()
        assert wl["totals"]["conservation_diff_micro"] == 0
        assert wl["totals"]["conservation_ok"] is True
        assert len(wl["items"]) >= 4

    app.state.db.close()


def test_missing_frontend_dist_returns_helpful_html_and_json(tmp_path: Path, monkeypatch):
    """Browser visits get a build-hint HTML page when frontend/dist is absent; API callers still get JSON."""
    from fastapi.testclient import TestClient
    import backend.app as app_mod

    monkeypatch.setattr(app_mod, "APP_ROOT", tmp_path)
    app = app_mod.create_app(data_dir=tmp_path, enable_collectors=False)
    with TestClient(app) as client:
        html_resp = client.get("/", headers={"Accept": "text/html"})
        assert html_resp.status_code == 200
        assert "text/html" in html_resp.headers.get("content-type", "")
        assert "npm run build" in html_resp.text

        json_resp = client.get("/", headers={"Accept": "application/json"})
        assert json_resp.status_code == 200
        assert json_resp.json()["hint"] == "Frontend not built yet."
    app.state.db.close()

