"""Synthetic unit tests for horizontal coding-agent adapters (deepseek-dsh, gemini-cli, opencode)."""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import patch

from backend.adapters.deepseek_dsh import DeepSeekHarnessAdapter, decode_dsh_cwd_segment
from backend.adapters.gemini_cli import GeminiCliAdapter
from backend.adapters.opencode import OpenCodeAdapter
from backend.db import UsageDatabase
from backend.pricing import PricingEngine


def _make_db(tmp_path: Path) -> UsageDatabase:
    pricing = PricingEngine(tmp_path)
    return UsageDatabase(data_dir=tmp_path, timezone_name="Asia/Shanghai", pricing=pricing)


def test_missing_dirs_return_empty_and_no_cursors(tmp_path: Path):
    db = _make_db(tmp_path / "hub")

    dsh = DeepSeekHarnessAdapter(dsh_home=tmp_path / "no-dsh")
    gcli = GeminiCliAdapter(gemini_home=tmp_path / "no-gemini")
    oc = OpenCodeAdapter(db_path=tmp_path / "no-opencode" / "opencode.db")

    for adapter in (dsh, gcli, oc):
        assert adapter.watch_paths() == []
        batch = adapter.sync(db)
        assert batch.agents == []
        assert batch.tasks == []
        assert batch.events == []
        assert batch.cursors == {}


def test_deepseek_dsh_jsonl_incremental_cache_and_idempotency(tmp_path: Path):
    db = _make_db(tmp_path / "hub")
    dsh_home = tmp_path / "dsh"
    session_dir = dsh_home / "sessions" / "--Users-dev-sample-project--"
    session_dir.mkdir(parents=True)
    log_file = session_dir / "session-001.jsonl"

    assert decode_dsh_cwd_segment("--Users-dev-sample-project--") == "/Users/dev/sample-project"

    line1 = {
        "type": "user/message",
        "session_id": "s-dsh-1",
        "timestamp": "2026-04-01T10:00:00Z",
        "content": "Fix parser edge case",
    }
    line2 = {
        "type": "assistant/attempt",
        "id": "att-1",
        "session_id": "s-dsh-1",
        "timestamp": "2026-04-01T10:00:05Z",
        "model": "deepseek-chat",
        "usage": {
            "prompt_cache_hit_tokens": 300,
            "prompt_cache_miss_tokens": 120,
            "output_tokens": 80,
            "reasoning_tokens": 20,
        },
    }
    line3 = {
        "type": "assistant/message",
        "id": "att-2",
        "session_id": "s-dsh-1",
        "timestamp": "2026-04-01T10:00:10Z",
        "model": "deepseek-reasoner",
        "usage": {
            "input_tokens": 500,
            "cache_read_input_tokens": 200,
            "cache_write_input_tokens": 50,
            "output_tokens": 100,
            "completion_tokens_details": {"reasoning_tokens": 40},
        },
    }
    log_file.write_text(
        "\n".join(json.dumps(x) for x in (line1, line2, line3)) + "\n",
        encoding="utf-8",
    )

    adapter = DeepSeekHarnessAdapter(dsh_home=dsh_home)
    assert adapter.watch_paths() == [dsh_home / "sessions"]

    b1 = adapter.sync(db)
    assert len(b1.events) == 2
    assert len(b1.tasks) == 1
    assert b1.agents[0].agent_id == "deepseek-dsh"
    assert b1.agents[0].display_name == "DeepSeek Harness (dsh)"
    assert b1.agents[0].platform == "deepseek"
    assert b1.tasks[0].task_id == "deepseek-dsh:s-dsh-1"
    assert b1.tasks[0].title == "Fix parser edge case"
    assert b1.tasks[0].project_name == "sample-project"

    ev1, ev2 = b1.events
    assert ev1.event_id == "dsh:s-dsh-1:att-1"
    assert (ev1.input_uncached, ev1.cache_read, ev1.cache_write, ev1.output_total, ev1.reasoning_tokens, ev1.total_tokens) == (
        120, 300, 0, 80, 20, 500
    )
    assert ev2.event_id == "dsh:s-dsh-1:att-2"
    assert (ev2.input_uncached, ev2.cache_read, ev2.cache_write, ev2.output_total, ev2.reasoning_tokens, ev2.total_tokens) == (
        300, 200, 50, 100, 40, 650
    )

    db.ingest_batch(b1)

    # Idempotent second sync
    b2 = adapter.sync(db)
    assert b2.events == []
    assert b2.tasks == []

    # Incremental append preserves prior session title/cwd/id
    line4 = {
        "type": "assistant",
        "id": "att-3",
        "timestamp": "2026-04-01T10:00:20Z",
        "model": "deepseek-chat",
        "usage": {
            "prompt_tokens": 100,
            "cached_input_tokens": 40,
            "completion_tokens": 30,
            "total_tokens": 170,  # proves prompt_tokens is already uncached
        },
    }
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line4) + "\n")

    b3 = adapter.sync(db)
    assert len(b3.events) == 1
    ev3 = b3.events[0]
    assert ev3.event_id == "dsh:s-dsh-1:att-3"
    assert (ev3.input_uncached, ev3.cache_read, ev3.output_total, ev3.total_tokens) == (100, 40, 30, 170)
    assert b3.tasks[0].title == "Fix parser edge case"
    assert b3.tasks[0].project_name == "sample-project"


def test_deepseek_dsh_zstd_and_fallback_cursor_guard(tmp_path: Path):
    db = _make_db(tmp_path / "hub")
    dsh_home = tmp_path / "dsh"
    session_dir = dsh_home / "sessions" / "--home-coder-my-repo--"
    session_dir.mkdir(parents=True)
    zfile = session_dir / "archived.jsonl.zstd"

    payload_lines = [
        json.dumps({"type": "user", "session_id": "s-zst-1", "content": "Compressed task"}),
        json.dumps(
            {
                "type": "model_response",
                "id": "z-1",
                "session_id": "s-zst-1",
                "timestamp": "2026-04-02T08:00:00Z",
                "model": "deepseek-chat",
                "usage": {"prompt_cache_miss_tokens": 80, "prompt_cache_hit_tokens": 20, "output_tokens": 50},
            }
        ),
    ]
    raw_bytes = ("\n".join(payload_lines) + "\n").encode("utf-8")

    # Compress with real zstd if node 22+ is available; otherwise test mocked CLI fallback.
    node_cli = shutil.which("node")
    compressed = None
    if node_cli:
        proc = subprocess.run(
            [
                node_cli,
                "-e",
                "const z=require('zlib');if(z.zstdCompressSync){"
                "const chunks=[];process.stdin.on('data',c=>chunks.push(c));"
                "process.stdin.on('end',()=>process.stdout.write(z.zstdCompressSync(Buffer.concat(chunks))));"
                "}else{process.exit(2)}",
            ],
            input=raw_bytes,
            capture_output=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout:
            compressed = proc.stdout

    zfile.write_bytes(compressed if compressed is not None else b"fake-zstd-payload")
    adapter = DeepSeekHarnessAdapter(dsh_home=dsh_home)

    if compressed is not None:
        b1 = adapter.sync(db)
        assert len(b1.events) == 1
        assert b1.events[0].event_id == "dsh:s-zst-1:z-1"
        assert b1.events[0].total_tokens == 150
        assert b1.tasks[0].project_name == "my-repo"
        db.ingest_batch(b1)
        assert adapter.sync(db).events == []
    else:
        with patch("backend.adapters.deepseek_dsh._read_zstd_lines", return_value=payload_lines):
            b1 = adapter.sync(db)
            assert len(b1.events) == 1
            assert b1.events[0].event_id == "dsh:s-zst-1:z-1"
            assert b1.events[0].total_tokens == 150
            assert b1.tasks[0].project_name == "my-repo"
            db.ingest_batch(b1)
        assert adapter.sync(db).events == []

    # Cursor must not advance when decompression fails on a new file.
    zfile2 = session_dir / "unreadable.jsonl.zstd"
    zfile2.write_bytes(b"corrupt")
    with patch("backend.adapters.deepseek_dsh._read_zstd_lines", return_value=None):
        bfail = adapter.sync(db)
        assert bfail.events == []
        assert "dsh:file:--home-coder-my-repo--/unreadable.jsonl.zstd" not in bfail.cursors


def test_gemini_cli_jsonl_and_legacy_json_conservation(tmp_path: Path):
    db = _make_db(tmp_path / "hub")
    gemini_home = tmp_path / "gemini"
    proj_dir = gemini_home / "tmp" / "hash-abc123"
    chats_dir = proj_dir / "chats"
    chats_dir.mkdir(parents=True)
    (proj_dir / ".project_root").write_text("/workspace/demo-app\n", encoding="utf-8")

    # Non-chat file should be ignored
    (chats_dir / "notes.json").write_text("{}", encoding="utf-8")

    jsonl_file = chats_dir / "session-2026-04-01.jsonl"
    jsonl_records = [
        {"type": "session_metadata", "sessionId": "g-jsonl-1", "startTime": "2026-04-01T12:00:00Z", "projectHash": "hash-abc123"},
        {"type": "user", "id": "u1", "content": "Review unit tests"},
        {
            "type": "gemini",
            "id": "m1",
            "timestamp": "2026-04-01T12:00:08Z",
            "model": "gemini-2.5-pro",
            "tokens": {"input": 1000, "cached": 400, "output": 100, "thoughts": 50, "tool": 0, "total": 1150},
        },
        {
            "type": "model",
            "id": "m2",
            "timestamp": "2026-04-01T12:00:15Z",
            "model": "gemini-2.5-flash",
            "stats": {
                "input_token_count": 600,
                "cached_content_token_count": 400,
                "output_token_count": 100,
                "thoughts_token_count": 50,
                "latency_ms": 820,
            },
        },
    ]
    jsonl_file.write_text("\n".join(json.dumps(r) for r in jsonl_records) + "\n", encoding="utf-8")

    legacy_file = chats_dir / "session-legacy.json"
    legacy_payload = {
        "sessionId": "g-legacy-1",
        "startTime": "2026-04-01T09:00:00Z",
        "lastUpdated": "2026-04-01T09:05:00Z",
        "projectHash": "hash-abc123",
        "messages": [
            {"type": "user", "content": [{"text": "Legacy session title"}]},
            {
                "type": "assistant",
                "id": "lm1",
                "timestamp": "2026-04-01T09:01:00Z",
                "model": "gemini-2.5-pro",
                # thoughts already included in output; cached separate from input
                "tokens": {"input": 500, "cached": 300, "output": 150, "thoughts": 50, "tool": 50, "total": 1000},
            },
        ],
    }
    legacy_file.write_text(json.dumps(legacy_payload), encoding="utf-8")

    adapter = GeminiCliAdapter(gemini_home=gemini_home)
    assert adapter.watch_paths() == [gemini_home / "tmp"]

    b1 = adapter.sync(db)
    assert len(b1.events) == 3
    assert len(b1.tasks) == 2
    assert b1.agents[0].agent_id == "gemini-cli"
    assert b1.agents[0].platform == "google"

    by_id = {e.event_id: e for e in b1.events}
    m1 = by_id["gcli:g-jsonl-1:m1"]
    assert (m1.input_uncached, m1.cache_read, m1.output_total, m1.reasoning_tokens, m1.total_tokens) == (
        600, 400, 150, 50, 1150
    )
    m2 = by_id["gcli:g-jsonl-1:m2"]
    assert (m2.input_uncached, m2.cache_read, m2.output_total, m2.reasoning_tokens, m2.total_tokens, m2.duration_ms) == (
        200, 400, 150, 50, 750, 820
    )
    lm1 = by_id["gcli:g-legacy-1:lm1"]
    assert (lm1.input_uncached, lm1.cache_read, lm1.output_total, lm1.reasoning_tokens, lm1.total_tokens) == (
        500, 300, 150, 50, 1000
    )

    tasks_by_id = {t.task_id: t for t in b1.tasks}
    assert tasks_by_id["gemini-cli:g-jsonl-1"].workspace_path == "/workspace/demo-app"
    assert tasks_by_id["gemini-cli:g-jsonl-1"].project_name == "demo-app"
    assert tasks_by_id["gemini-cli:g-jsonl-1"].title == "Review unit tests"
    assert tasks_by_id["gemini-cli:g-legacy-1"].title == "Legacy session title"

    db.ingest_batch(b1)
    b2 = adapter.sync(db)
    assert b2.events == []
    assert b2.tasks == []


def test_opencode_schema_a_json_data_and_incremental_hierarchy(tmp_path: Path):
    db = _make_db(tmp_path / "hub")
    oc_db = tmp_path / "opencode.db"

    conn = sqlite3.connect(oc_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            title TEXT,
            directory TEXT,
            parent_id TEXT,
            time_created INTEGER,
            time_updated INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE message (
            id TEXT PRIMARY KEY,
            session_id TEXT,
            time_created INTEGER,
            time_updated INTEGER,
            data TEXT
        )
        """
    )
    conn.executemany(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("s-parent", "Parent refactor", "/repos/web-app", None, 1743500000000, 1743500010000),
            ("s-child", "Child test run", "/repos/web-app", "s-parent", 1743500002000, 1743500012000),
        ],
    )
    conn.executemany(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        [
            ("u-1", "s-parent", 1743500000000, 1743500000000, json.dumps({"role": "user", "text": "Refactor module"})),
            (
                "m-1",
                "s-parent",
                1743500001000,
                1743500005000,
                json.dumps(
                    {
                        "role": "assistant",
                        "modelID": "claude-sonnet-4",
                        "providerID": "anthropic",
                        "cost": 0.0125,
                        "finish": "stop",
                        "tokens": {"input": 400, "output": 120, "reasoning": 30, "cache": {"read": 1000, "write": 200}},
                        "time": {"created": 1743500001000, "completed": 1743500005000},
                    }
                ),
            ),
            (
                "m-2",
                "s-child",
                1743500003000,
                1743500006000,
                json.dumps(
                    {
                        "role": "assistant",
                        "model": "gpt-4o",
                        "provider": "openai",
                        "tokens": {"input": 250, "output": 50, "reasoning": 0, "cache": {"read": 50, "write": 0}},
                    }
                ),
            ),
        ],
    )
    conn.commit()
    conn.close()

    adapter = OpenCodeAdapter(db_path=oc_db)
    assert adapter.watch_paths() == [oc_db]

    b1 = adapter.sync(db)
    assert len(b1.events) == 2
    assert len(b1.tasks) == 2
    assert b1.agents[0].agent_id == "opencode"
    assert b1.agents[0].display_name == "OpenCode"

    ev_by_id = {e.event_id: e for e in b1.events}
    m1 = ev_by_id["opencode:m-1"]
    assert (m1.input_uncached, m1.cache_read, m1.cache_write, m1.output_total, m1.reasoning_tokens, m1.total_tokens) == (
        400, 1000, 200, 120, 30, 1720
    )
    assert m1.cost_usd == 0.0125 and m1.cost_is_reported is True
    assert m1.duration_ms == 4000 and m1.duration_quality == "exact"

    tasks_by_id = {t.task_id: t for t in b1.tasks}
    assert tasks_by_id["opencode:s-parent"].parent_task_id is None
    assert tasks_by_id["opencode:s-child"].parent_task_id == "opencode:s-parent"
    assert tasks_by_id["opencode:s-child"].trigger_source == "subagent"
    assert tasks_by_id["opencode:s-parent"].project_name == "web-app"

    db.ingest_batch(b1)

    # Idempotent re-sync
    b2 = adapter.sync(db)
    assert b2.events == []

    # Append a new message and verify incremental cursor picks up only m-3
    conn = sqlite3.connect(oc_db)
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        (
            "m-3",
            "s-parent",
            1743500020000,
            1743500022000,
            json.dumps(
                {
                    "role": "assistant",
                    "modelID": "claude-sonnet-4",
                    "providerID": "anthropic",
                    "tokens": {"input": 100, "output": 40, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                }
            ),
        ),
    )
    conn.commit()
    conn.close()

    b3 = adapter.sync(db)
    assert [e.event_id for e in b3.events] == ["opencode:m-3"]
    assert b3.events[0].total_tokens == 140


def test_opencode_schema_b_flat_columns(tmp_path: Path):
    db = _make_db(tmp_path / "hub")
    oc_db = tmp_path / "opencode_v2.db"

    conn = sqlite3.connect(oc_db)
    conn.execute(
        """
        CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY,
            title TEXT,
            directory TEXT,
            parent_id TEXT,
            time_created INTEGER,
            time_updated INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT,
            role TEXT,
            model_id TEXT,
            provider_id TEXT,
            tokens_input INTEGER,
            tokens_output INTEGER,
            tokens_reasoning INTEGER,
            tokens_cache_read INTEGER,
            tokens_cache_write INTEGER,
            cost REAL,
            time_created INTEGER,
            time_updated INTEGER
        )
        """
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)",
        ("sv2-1", "Flat schema session", "/work/service-api", None, 1743501000000, 1743501005000),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("sm-1", "sv2-1", "assistant", "deepseek-chat", "deepseek", 300, 90, 15, 150, 25, 0.002, 1743501001000, 1743501005000),
    )
    conn.commit()
    conn.close()

    adapter = OpenCodeAdapter(db_path=oc_db)
    b1 = adapter.sync(db)
    assert len(b1.events) == 1
    ev = b1.events[0]
    assert ev.event_id == "opencode:sm-1"
    assert ev.provider == "deepseek"
    assert ev.model_raw == "deepseek-chat"
    assert (ev.input_uncached, ev.cache_read, ev.cache_write, ev.output_total, ev.reasoning_tokens, ev.total_tokens) == (
        300, 150, 25, 90, 15, 565
    )
    assert ev.cost_usd == 0.002 and ev.cost_is_reported is True
    assert b1.tasks[0].title == "Flat schema session"
    assert b1.tasks[0].project_name == "service-api"
    db.ingest_batch(b1)
    assert adapter.sync(db).events == []
