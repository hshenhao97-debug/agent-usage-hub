"""AUH-V200-W1B verification suite.

Covers: live SQLite WAL transaction snapshot guard (concurrent writers, lock
backoff retry, corruption, no immutable=1), base generator double-yield fix,
Hanako real-zero-cost preservation + cursor/signature hold on read failure,
Antigravity/Codex stable-cache retention, Claude/Kimi cursor invariants, the
full reset-priority quota evidence matrix, and raw (no pre-clamp) quota polling.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.adapters import _sqlite_guard
from backend.adapters._sqlite_guard import read_sqlite_snapshot, sqlite_file_signature
from backend.adapters.antigravity import AntigravityAdapter, extract_antigravity_fork_ancestors
from backend.adapters.base import open_sqlite_ro, with_sqlite_snapshot
from backend.adapters.claude import ClaudeAdapter
from backend.adapters.codex import CodexAdapter
from backend.adapters.hanako import HanakoAdapter
from backend.adapters.kimi import KimiAdapter
from backend.adapters.quotas import QuotaPoller
from backend.db import UsageDatabase
from backend.quota_evidence import (
    classify_confidence_tier,
    evaluate_quota_snapshot,
    parse_strict_iso_utc,
)

NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _make_items_db(path: Path, wal: bool = True) -> Path:
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, v TEXT)")
    conn.executemany("INSERT INTO items (v) VALUES (?)", [("a",), ("b",), ("c",)])
    conn.commit()
    conn.close()
    return path


# ---------------------------------------------------------------------------
# _sqlite_guard: live WAL transaction snapshot
# ---------------------------------------------------------------------------


def test_snapshot_stable_under_concurrent_wal_writer(tmp_path: Path):
    db_path = _make_items_db(tmp_path / "live.sqlite")
    stop = threading.Event()

    def writer():
        wc = sqlite3.connect(db_path, timeout=5.0)
        i = 0
        while not stop.is_set():
            wc.execute("INSERT INTO items (v) VALUES (?)", (f"w{i}",))
            wc.commit()
            i += 1
            time.sleep(0.01)
        wc.close()

    th = threading.Thread(target=writer, daemon=True)
    th.start()
    try:
        time.sleep(0.05)
        counts: list[int] = []

        def reader(conn: sqlite3.Connection) -> int:
            counts.append(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0])
            time.sleep(0.2)  # writer keeps appending while the snapshot is open
            counts.append(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0])
            return counts[0]

        result, state, reason = read_sqlite_snapshot(db_path, reader)
        assert state == "stable" and reason is None
        assert counts[0] == counts[1], "BEGIN must pin one WAL read snapshot"
        assert result == counts[0]
    finally:
        stop.set()
        th.join(timeout=3)

    wc = sqlite3.connect(db_path)
    final = wc.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    wc.close()
    assert final > result, "writer advanced past the pinned snapshot"


def test_wal_append_changes_signature_but_never_unstable(tmp_path: Path):
    db_path = _make_items_db(tmp_path / "wal.sqlite")
    sig0 = sqlite_file_signature(db_path)
    assert isinstance(sig0, tuple) and len(sig0) == 4
    assert all(isinstance(x, int) for x in sig0)

    wc = sqlite3.connect(db_path)
    wc.execute("INSERT INTO items (v) VALUES ('appended')")
    wc.commit()
    sig1 = sqlite_file_signature(db_path)
    assert sig1 != sig0, "signature is a dirty marker and must see WAL appends"

    result, state, reason = read_sqlite_snapshot(
        db_path, lambda c: c.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    )
    assert state == "stable" and reason is None and result == 4
    wc.close()

    missing = sqlite_file_signature(tmp_path / "absent.sqlite")
    assert missing == (0, 0, 0, 0)


def test_locked_backs_off_and_retries_once(tmp_path: Path, monkeypatch):
    db_path = _make_items_db(tmp_path / "retry.sqlite")
    real_connect = sqlite3.connect
    calls = {"n": 0}

    def flaky_connect(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_connect(*args, **kwargs)

    sleeps: list[float] = []
    monkeypatch.setattr(_sqlite_guard.sqlite3, "connect", flaky_connect)
    monkeypatch.setattr(_sqlite_guard.time, "sleep", lambda s: sleeps.append(s))

    result, state, reason = read_sqlite_snapshot(
        db_path,
        lambda c: c.execute("SELECT COUNT(*) FROM items").fetchone()[0],
        retry_delay_s=0.07,
    )
    assert state == "stable" and reason is None and result == 3
    assert calls["n"] == 2, "exactly one retry after the first locked error"
    assert sleeps == [0.07]


def test_persistent_lock_returns_unstable(tmp_path: Path, monkeypatch):
    def always_locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    sleeps: list[float] = []
    monkeypatch.setattr(_sqlite_guard.sqlite3, "connect", always_locked)
    monkeypatch.setattr(_sqlite_guard.time, "sleep", lambda s: sleeps.append(s))

    result, state, reason = read_sqlite_snapshot(tmp_path / "x.sqlite", lambda c: None)
    assert result is None and state == "unstable"
    assert reason and "locked" in reason
    assert sleeps == [0.05], "one backoff then give up (no infinite retry)"


def test_busy_error_marker_variants(tmp_path: Path, monkeypatch):
    def always_busy(*args, **kwargs):
        raise sqlite3.OperationalError("database table is busy")

    monkeypatch.setattr(_sqlite_guard.sqlite3, "connect", always_busy)
    monkeypatch.setattr(_sqlite_guard.time, "sleep", lambda s: None)
    result, state, reason = read_sqlite_snapshot(tmp_path / "x.sqlite", lambda c: None)
    assert result is None and state == "unstable" and "busy" in reason


def test_corrupted_database_returns_corrupted(tmp_path: Path):
    p = tmp_path / "broken.sqlite"
    p.write_bytes(b"this is not a sqlite database image" * 64)
    result, state, reason = read_sqlite_snapshot(
        p, lambda c: c.execute("SELECT name FROM sqlite_master").fetchall()
    )
    assert result is None and state == "corrupted"
    assert reason


def test_missing_file_returns_unstable(tmp_path: Path):
    result, state, reason = read_sqlite_snapshot(tmp_path / "absent.sqlite", lambda c: None)
    assert result is None and state == "unstable"
    assert reason


def test_readonly_uri_never_uses_immutable(tmp_path: Path, monkeypatch):
    db_path = _make_items_db(tmp_path / "uri.sqlite")
    seen: list[tuple] = []
    real_connect = sqlite3.connect

    def spy_connect(*args, **kwargs):
        seen.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(_sqlite_guard.sqlite3, "connect", spy_connect)
    result, state, _ = read_sqlite_snapshot(db_path, lambda c: c.execute("SELECT 1").fetchone()[0])
    assert state == "stable" and result == 1
    assert seen, "guard must open through sqlite3.connect"
    uri = seen[0][0][0]
    kwargs = seen[0][1]
    assert uri.startswith("file:") and "mode=ro" in uri
    assert "immutable" not in uri, "live DBs must NEVER be opened immutable=1"
    assert kwargs.get("uri") is True
    src = Path(_sqlite_guard.__file__).read_text(encoding="utf-8")
    assert "immutable=1" not in src


def test_query_only_blocks_writes(tmp_path: Path):
    db_path = _make_items_db(tmp_path / "qo.sqlite")

    def bad_reader(conn: sqlite3.Connection):
        conn.execute("INSERT INTO items (v) VALUES ('intruder')")

    result, state, reason = read_sqlite_snapshot(db_path, bad_reader)
    assert result is None and state == "unstable"
    assert reason and "readonly" in reason.lower()

    wc = sqlite3.connect(db_path)
    count = wc.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    wc.close()
    assert count == 3, "query_only must prevent any write through the guard"


def test_busy_lock_absorbed_by_busy_timeout(tmp_path: Path):
    # DELETE journal mode: an EXCLUSIVE writer really blocks readers, so the
    # guard's busy_timeout must absorb a short lock instead of failing.
    db_path = _make_items_db(tmp_path / "locked.sqlite", wal=False)
    blocker = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
    blocker.execute("BEGIN EXCLUSIVE")
    release = threading.Timer(0.3, blocker.rollback)
    release.start()
    try:
        t0 = time.monotonic()
        result, state, reason = read_sqlite_snapshot(
            db_path, lambda c: c.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        )
        elapsed = time.monotonic() - t0
        assert state == "stable" and reason is None and result == 3
        assert elapsed < 2.0, "short lock must be absorbed, not escalated"
    finally:
        release.cancel()
        blocker.close()


# ---------------------------------------------------------------------------
# base.py: generator fix + callback entry
# ---------------------------------------------------------------------------


def test_open_sqlite_ro_body_error_propagates_without_second_yield(tmp_path: Path):
    db_path = _make_items_db(tmp_path / "body.sqlite")
    with pytest.raises(sqlite3.OperationalError, match="body-boom"):
        with open_sqlite_ro(db_path) as conn:
            conn.execute("SELECT 1")
            raise sqlite3.OperationalError("body-boom")
    # The legacy version caught body errors around the yield and re-yielded,
    # producing RuntimeError("generator didn't stop after throw()").
    result, state, reason = with_sqlite_snapshot(
        db_path, lambda c: c.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    )
    assert state == "stable" and reason is None and result == 3


def test_open_sqlite_ro_retries_connect_errors(tmp_path: Path, monkeypatch):
    db_path = _make_items_db(tmp_path / "connretry.sqlite")
    real_connect = sqlite3.connect
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            raise sqlite3.OperationalError("unable to open database file")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr("backend.adapters.base.sqlite3.connect", flaky)
    monkeypatch.setattr("backend.adapters.base.time.sleep", lambda s: None)
    with open_sqlite_ro(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 3
    assert calls["n"] == 3


def test_with_sqlite_snapshot_callback_tuple(tmp_path: Path):
    db_path = _make_items_db(tmp_path / "cb.sqlite")
    result, state, reason = with_sqlite_snapshot(db_path, lambda c: c.execute("SELECT COUNT(*) FROM items").fetchone()[0])
    assert (result, state, reason) == (3, "stable", None)


# ---------------------------------------------------------------------------
# hanako.py: real zero cost + cursor/signature hold
# ---------------------------------------------------------------------------


def _hana_entry(rid: str, cost_total="__missing__") -> dict:
    usage: dict = {"input": {"uncachedTokens": 10}, "output": {"totalTokens": 5}}
    if cost_total != "__missing__":
        usage["costTotal"] = cost_total
    now_iso = _iso(datetime.now(timezone.utc))
    return {
        "requestId": rid,
        "attribution": {"agentId": "hanako", "sessionId": "sess-syn-1"},
        "model": {"provider": "deepseek", "modelId": "deepseek-v4-pro"},
        "usage": usage,
        "startedAt": now_iso,
        "endedAt": now_iso,
        "status": "ok",
    }


def _make_hanako_ledger(home: Path, entries: list[tuple[int, str, dict]]) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    ledger = home / "usage-ledger.sqlite"
    conn = sqlite3.connect(ledger)
    conn.execute(
        """
        CREATE TABLE usage_entries (
            entry_order INTEGER PRIMARY KEY, request_id TEXT, started_at TEXT, ended_at TEXT,
            status TEXT, provider TEXT, model_id TEXT, entry_json TEXT
        )
        """
    )
    now_iso = _iso(datetime.now(timezone.utc))
    for order, rid, ej in entries:
        conn.execute(
            "INSERT INTO usage_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (order, rid, now_iso, now_iso, "ok", "deepseek", "deepseek-v4-pro", json.dumps(ej)),
        )
    conn.commit()
    conn.close()
    return ledger


def test_hanako_preserves_real_zero_cost(tmp_path: Path):
    home = tmp_path / "hana"
    explicit_zero = _hana_entry("req-zero", 0.0)
    explicit_zero["usage"]["costReported"] = True
    placeholder_zero = _hana_entry("req-placeholder-zero", 0.0)
    _make_hanako_ledger(
        home,
        [
            (1, "req-zero", explicit_zero),
            (2, "req-missing", _hana_entry("req-missing")),
            (3, "req-paid", _hana_entry("req-paid", 1.25)),
            (4, "req-placeholder-zero", placeholder_zero),
        ],
    )
    db = UsageDatabase(data_dir=tmp_path / "hub", accounts_cfg=[])
    ad = HanakoAdapter(hana_home=home)
    batch = ad.sync(db, backfill_days=7)
    by_id = {e.event_id: e for e in batch.events}
    assert by_id["hanako:req-zero"].cost_usd == 0.0
    assert by_id["hanako:req-zero"].cost_is_reported is True
    assert by_id["hanako:req-missing"].cost_usd is None
    assert by_id["hanako:req-paid"].cost_usd == 1.25
    assert by_id["hanako:req-paid"].cost_is_reported is True
    # Unannotated local placeholder costTotal=0 with tokens>0 falls back to pricing.yaml rate card
    assert by_id["hanako:req-placeholder-zero"].cost_usd is None
    assert by_id["hanako:req-placeholder-zero"].cost_is_reported is False
    db.close()


def test_hanako_read_failure_holds_cursor_and_signature(tmp_path: Path):
    home = tmp_path / "hana"
    ledger = _make_hanako_ledger(home, [(1, "req-1", _hana_entry("req-1", 0.0))])
    db = UsageDatabase(data_dir=tmp_path / "hub", accounts_cfg=[])
    ad = HanakoAdapter(hana_home=home)

    b1 = ad.sync(db, backfill_days=7)
    assert len(b1.events) == 1
    db.ingest_batch(b1)
    assert db.get_cursor("hanako:ledger:last_entry_order") == "1"

    # Drained successful re-read commits the dirty signature.
    b2 = ad.sync(db, backfill_days=7)
    assert not b2.events
    sig_committed = ad._last_ledger_sig
    assert sig_committed is not None

    # Corrupt the live ledger: read fails -> neither cursor nor signature advances.
    ledger.write_bytes(b"garbage image" * 200)
    b3 = ad.sync(db, backfill_days=7)
    assert not b3.events and not b3.cursors
    assert ad._last_ledger_sig == sig_committed
    assert db.get_cursor("hanako:ledger:last_entry_order") == "1"

    # Restore with a new entry: the preserved cursor picks up ONLY entry 2.
    ledger.unlink()
    _make_hanako_ledger(
        home,
        [(1, "req-1", _hana_entry("req-1", 0.0)), (2, "req-2", _hana_entry("req-2", 2.0))],
    )
    b4 = ad.sync(db, backfill_days=7)
    assert [e.event_id for e in b4.events] == ["hanako:req-2"]
    db.close()


def test_hanako_commit_sync_signature_explicit(tmp_path: Path):
    home = tmp_path / "hana"
    _make_hanako_ledger(home, [(1, "req-1", _hana_entry("req-1", 0.0))])
    db = UsageDatabase(data_dir=tmp_path / "hub", accounts_cfg=[])
    ad = HanakoAdapter(hana_home=home)
    ad.sync(db, backfill_days=7)
    ad.commit_sync_signature()
    assert ad._last_ledger_sig == ad._ledger_signature()
    db.close()


# ---------------------------------------------------------------------------
# antigravity.py / codex.py: stable cache retention on read failure
# ---------------------------------------------------------------------------


def _make_ag_home(tmp_path: Path) -> Path:
    ag_home = tmp_path / "ag"
    ag_home.mkdir(parents=True)
    conn = sqlite3.connect(ag_home / "conversation_summaries.db")
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, status TEXT,
            workspace_uris TEXT, project_id TEXT, parent_conversation_id TEXT,
            not_fully_idle INTEGER, last_modified_time TEXT, raw_summary BLOB
        )
        """
    )
    conn.execute(
        "INSERT INTO conversation_summaries (conversation_id, title, status) VALUES ('conv-syn-1', 'Synthetic', 'IDLE')"
    )
    conn.commit()
    conn.close()
    log = ag_home / "brain" / "conv-syn-1" / ".system_generated" / "logs" / "transcript.jsonl"
    log.parent.mkdir(parents=True)
    now_iso = _iso(datetime.now(timezone.utc))
    log.write_text(
        "\n".join(
            [
                json.dumps({"type": "USER_INPUT", "created_at": now_iso, "content": "synthetic task"}),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": now_iso,
                        "step_index": 1,
                        "model": "gemini-4-neon",
                        "input_tokens": 100,
                        "cache_read_tokens": 200,
                        "output_tokens": 50,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return ag_home


def test_antigravity_failed_read_keeps_stable_cache(tmp_path: Path):
    ag_home = _make_ag_home(tmp_path)
    db = UsageDatabase(data_dir=tmp_path / "hub", accounts_cfg=[])
    ad = AntigravityAdapter(ag_home=ag_home)
    b1 = ad.sync(db, backfill_days=7)
    assert b1.events
    assert "conv-syn-1" in ad._summaries_cache
    sig_before = ad._summaries_sig

    (ag_home / "conversation_summaries.db").write_bytes(b"corrupt image" * 200)
    ad.sync(db, backfill_days=7)
    assert "conv-syn-1" in ad._summaries_cache, "empty dict must NEVER overwrite a good cache"
    assert ad._summaries_sig == sig_before, "signature must not advance on failed read"
    db.close()


def test_extract_fork_ancestors_public_dict_api(tmp_path: Path):
    ag_home = _make_ag_home(tmp_path)
    assert extract_antigravity_fork_ancestors(ag_home) == {}
    (ag_home / "conversation_summaries.db").write_bytes(b"broken" * 300)
    assert extract_antigravity_fork_ancestors(ag_home) == {}


def test_codex_meta_read_failure_holds_cache_and_signature(tmp_path: Path):
    home = tmp_path / "codex"
    home.mkdir()
    conn = sqlite3.connect(home / "state_5.sqlite")
    conn.execute(
        "CREATE TABLE threads (id TEXT PRIMARY KEY, name TEXT, cwd TEXT, created_at INTEGER, updated_at INTEGER, tokens_used INTEGER, model TEXT)"
    )
    conn.execute(
        "INSERT INTO threads VALUES ('tid-syn-1', 'Synthetic thread', 'C:/synthetic/proj', 1, 2, 1000, 'gpt-6.2-sol')"
    )
    conn.commit()
    conn.close()

    ad = CodexAdapter(codex_home=home)
    meta, _pmap, _sig = ad._get_threads_meta_cached()
    assert "tid-syn-1" in meta
    sig_cached = ad._cached_meta_sig

    (home / "state_5.sqlite").write_bytes(b"broken image" * 200)
    meta2, _pmap2, _sig2 = ad._get_threads_meta_cached()
    assert "tid-syn-1" in meta2, "previous stable meta cache must be retained"
    assert ad._cached_meta_sig == sig_cached, "meta signature cursor must not advance on failure"


# ---------------------------------------------------------------------------
# claude.py / kimi.py: cursor invariants + zero-miss walks
# ---------------------------------------------------------------------------


def _claude_assistant_line(rid: str, session_id: str, now_iso: str, agent_id: str | None = None) -> str:
    obj = {
        "type": "assistant",
        "sessionId": session_id,
        "timestamp": now_iso,
        "requestId": rid,
        "message": {
            "model": "claude-sonnet-5",
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 0, "output_tokens": 3},
        },
    }
    if agent_id:
        obj["agentId"] = agent_id
        obj["isSidechain"] = True
    return json.dumps(obj)


def test_claude_read_failure_holds_file_cursor(tmp_path: Path, monkeypatch):
    claude_dir = tmp_path / "claude"
    proj = claude_dir / "projects" / "-synthetic-proj"
    proj.mkdir(parents=True)
    f = proj / "sess-syn-1.jsonl"
    now_iso = _iso(datetime.now(timezone.utc))
    f.write_text(_claude_assistant_line("req-cl-1", "sess-syn-1", now_iso) + "\n", encoding="utf-8")

    db = UsageDatabase(data_dir=tmp_path / "hub", accounts_cfg=[])
    ad = ClaudeAdapter(claude_dir=claude_dir)
    b1 = ad.sync(db, backfill_days=7)
    assert b1.events
    rel = "claude:file:-synthetic-proj/sess-syn-1.jsonl"
    assert rel in b1.cursors
    db.ingest_batch(b1)

    # Append new content, then simulate an OSError during parse.
    f.write_text(f.read_text(encoding="utf-8") + _claude_assistant_line("req-cl-2", "sess-syn-1", now_iso) + "\n", encoding="utf-8")
    monkeypatch.setattr(ad, "_parse_file", lambda p: (None, [], False))
    b2 = ad.sync(db, backfill_days=7)
    assert not b2.events
    assert rel not in b2.cursors, "failed read must NOT advance the file cursor"
    db.close()


def test_claude_deep_subagent_rglob_zero_miss(tmp_path: Path):
    claude_dir = tmp_path / "claude"
    deep = claude_dir / "projects" / "-synthetic-proj" / "sess-syn-1" / "subagents" / "level4" / "level5"
    deep.mkdir(parents=True)
    now_iso = _iso(datetime.now(timezone.utc))
    (deep / "agent-deep.jsonl").write_text(
        _claude_assistant_line("req-deep-1", "sess-syn-1", now_iso, agent_id="agent-deep") + "\n",
        encoding="utf-8",
    )
    db = UsageDatabase(data_dir=tmp_path / "hub", accounts_cfg=[])
    ad = ClaudeAdapter(claude_dir=claude_dir)
    batch = ad.sync(db, backfill_days=7)
    assert any(e.event_id == "claude:req-deep-1" and e.call_category == "subagent" for e in batch.events)
    db.close()


def test_kimi_scandir_depth_and_failed_read_holds_cursor(tmp_path: Path, monkeypatch):
    code_home = tmp_path / "kimi_code"
    work_home = tmp_path / "kimi_work_empty"
    now_iso = _iso(datetime.now(timezone.utc))
    wires = [
        code_home / "sessions" / "ws-1" / "agents" / "main" / "wire.jsonl",
        code_home / "sessions" / "ws-1" / "sess-1" / "agents" / "main" / "wire.jsonl",
    ]
    for w in wires:
        w.parent.mkdir(parents=True)
        w.write_text(
            "\n".join(
                [
                    json.dumps({"type": "llm.request", "time": now_iso, "provider": "moonshot", "model": "kimi-k3.1-pro"}),
                    json.dumps(
                        {
                            "type": "usage.record",
                            "time": now_iso,
                            "model": "kimi-k3.1-pro",
                            "usage": {"inputOther": 10, "inputCacheRead": 5, "inputCacheCreation": 0, "output": 3},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
    db = UsageDatabase(data_dir=tmp_path / "hub", accounts_cfg=[])
    ad = KimiAdapter(kimi_work_home=work_home, kimi_code_home=code_home)
    b1 = ad.sync(db, backfill_days=7)
    assert len(b1.events) == 2, "both scandir branches must be collected (zero miss)"
    db.ingest_batch(b1)

    # Append a new record, then fail the incremental read: cursor must hold.
    w0 = wires[0]
    w0.write_text(
        w0.read_text(encoding="utf-8")
        + json.dumps(
            {
                "type": "usage.record",
                "time": now_iso,
                "model": "kimi-k3.1-pro",
                "usage": {"inputOther": 1, "inputCacheRead": 0, "inputCacheCreation": 0, "output": 1},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "backend.adapters.kimi.read_incremental_jsonl",
        lambda path, cursor, max_lines=20000: ([], cursor),
    )
    b2 = ad.sync(db, backfill_days=7)
    assert not b2.events
    assert not any(k.startswith("kimi:file:") for k in b2.cursors), "failed read must NOT advance the cursor"
    db.close()


# ---------------------------------------------------------------------------
# quota_evidence.py: strict parsing + confidence tiers
# ---------------------------------------------------------------------------


def test_parse_strict_iso_utc_matrix():
    assert parse_strict_iso_utc("2026-12-13T05:00:00Z") == datetime(2026, 12, 13, 5, 0, 0, tzinfo=timezone.utc)
    assert parse_strict_iso_utc("2026-12-13T05:00:00.123Z").microsecond == 123000
    assert parse_strict_iso_utc("2026-12-13T13:00:00+08:00") == datetime(2026, 12, 13, 5, 0, 0, tzinfo=timezone.utc)
    for bad in (
        None,
        "",
        "   ",
        "not-a-time",
        "2026-12-13",
        "2026-12-13T05:00:00",  # naive: no explicit UTC designator
        "1765600000",
        "2026-13-45T99:99:99Z",
    ):
        assert parse_strict_iso_utc(bad) is None, f"invalid input {bad!r} must stay None, never fall back to now"


def test_classify_confidence_tier_matrix():
    assert classify_confidence_tier("exact_api", "stable") == ("official", "官方实测")
    assert classify_confidence_tier("embedded_log", "stable") == ("cli_calibrated", "日志/校准")
    assert classify_confidence_tier("cli_calibrated", "stable") == ("cli_calibrated", "日志/校准")
    # Local grant replay must NOT impersonate an official measurement.
    assert classify_confidence_tier("exact_credit_pool", "stable") == ("local_estimate", "本地估算")
    assert classify_confidence_tier("budget_estimate", "stable") == ("local_estimate", "本地估算")
    assert classify_confidence_tier("local_estimate", "stable") == ("local_estimate", "本地估算")
    assert classify_confidence_tier("mystery_source", "stable") == ("unknown", "未知/待核")
    assert classify_confidence_tier("exact_api", "stable", is_expired=True) == ("unknown", "未知/待核")
    for state in ("contradicted", "unstable", "unknown"):
        assert classify_confidence_tier("exact_api", state)[0] == "unknown"


# ---------------------------------------------------------------------------
# quota_evidence.py: reset-priority evaluation matrix
# ---------------------------------------------------------------------------


def _snap(
    used: float,
    *,
    window: str = "7d_weekly",
    source: str = "exact_api",
    obs: datetime | None = None,
    reset: datetime | None = None,
    rem: float | None = None,
    limit: float | None = 100.0,
    unit: str = "percent",
) -> dict:
    return {
        "account_id": "acct-syn",
        "window_name": window,
        "used_value": used,
        "limit_value": limit,
        "remaining_value": (100.0 - used) if rem is None else rem,
        "unit": unit,
        "resets_at": _iso(reset) if reset is not None else None,
        "source_kind": source,
        "observed_at": _iso(obs if obs is not None else NOW),
        "extra": {},
    }


def test_fixed_window_true_reset_passes_87_to_0():
    old_reset = NOW - timedelta(hours=1)
    prev = _snap(87.0, reset=old_reset, obs=NOW - timedelta(minutes=5))
    new = _snap(0.0, reset=NOW + timedelta(days=6))
    v = evaluate_quota_snapshot(new, prev, [], now_utc=NOW)
    assert v["evidence_state"] == "stable"
    assert v["should_publish"] is True and v["preserve_previous_value"] is False

    # Variant: old reset not yet due, but new resets_at advanced > 60s.
    old_reset2 = NOW + timedelta(hours=2)
    prev2 = _snap(87.0, reset=old_reset2, obs=NOW - timedelta(minutes=5))
    new2 = _snap(0.0, reset=old_reset2 + timedelta(days=7))
    v2 = evaluate_quota_snapshot(new2, prev2, [], now_utc=NOW)
    assert v2["evidence_state"] == "stable" and v2["should_publish"] is True


def test_reset_boundary_clock_skew_pending_reset():
    old_reset = NOW - timedelta(seconds=60)  # within the 180s skew window
    prev = _snap(87.0, reset=old_reset, obs=NOW - timedelta(minutes=2))
    new = _snap(0.0, reset=old_reset)  # resets_at NOT advanced yet
    v = evaluate_quota_snapshot(new, prev, [], now_utc=NOW)
    assert v["evidence_state"] == "pending_reset"
    assert v["should_publish"] is False and v["preserve_previous_value"] is True


def test_rolling_window_natural_release_passes():
    reset = NOW + timedelta(hours=2)
    prev = _snap(80.0, window="5h_rolling", reset=reset, obs=NOW - timedelta(minutes=2))
    new = _snap(40.0, window="5h_rolling", reset=reset)
    v = evaluate_quota_snapshot(new, prev, [], now_utc=NOW)
    assert v["evidence_state"] == "stable" and v["should_publish"] is True


def test_same_fixed_cycle_sudden_drop_suspect():
    reset = NOW + timedelta(days=3)
    prev = _snap(80.0, reset=reset, obs=NOW - timedelta(minutes=2))
    new = _snap(50.0, reset=reset)  # 30pp drop within 5min, same cycle & source
    v = evaluate_quota_snapshot(new, prev, [], now_utc=NOW)
    assert v["evidence_state"] == "suspect"
    assert v["should_publish"] is False and v["preserve_previous_value"] is True


def test_cli_calibrated_drop_is_exempt():
    reset = NOW + timedelta(days=3)
    prev = _snap(80.0, reset=reset, source="cli_calibrated", obs=NOW - timedelta(minutes=2))
    new = _snap(50.0, reset=reset, source="cli_calibrated")
    v = evaluate_quota_snapshot(new, prev, [], now_utc=NOW)
    assert v["evidence_state"] == "stable" and v["should_publish"] is True


def test_boundary_violations_contradicted():
    v = evaluate_quota_snapshot(_snap(150.0), None, [], now_utc=NOW)
    assert v["evidence_state"] == "contradicted" and v["should_publish"] is False
    v2 = evaluate_quota_snapshot(_snap(50.0, rem=-5.0), None, [], now_utc=NOW)
    assert v2["evidence_state"] == "contradicted"
    v3 = evaluate_quota_snapshot(_snap(80.0, rem=50.0), None, [], now_utc=NOW)  # sum 130 vs limit 100
    assert v3["evidence_state"] == "contradicted"
    v4 = evaluate_quota_snapshot(_snap(87.0, rem=13.0), None, [], now_utc=NOW)
    assert v4["evidence_state"] == "stable" and v4["should_publish"] is True


def test_cross_source_trust_arbitration():
    reset = NOW + timedelta(days=3)
    # Low-trust newcomer conflicts with official peer -> contradicted, preserve high-trust value.
    peer_official = _snap(80.0, reset=reset, source="exact_api", obs=NOW - timedelta(minutes=2))
    new_local = _snap(20.0, reset=reset, source="local_estimate")
    v = evaluate_quota_snapshot(new_local, None, [peer_official], now_utc=NOW)
    assert v["evidence_state"] == "contradicted"
    assert v["should_publish"] is False and v["preserve_previous_value"] is True

    # High-trust newcomer overrides low-trust peer.
    peer_local = _snap(20.0, reset=reset, source="local_estimate", obs=NOW - timedelta(minutes=2))
    new_official = _snap(80.0, reset=reset, source="exact_api")
    v2 = evaluate_quota_snapshot(new_official, None, [peer_local], now_utc=NOW)
    assert v2["evidence_state"] == "stable" and v2["should_publish"] is True

    # Gap <= 25pp is not a conflict.
    peer_close = _snap(70.0, reset=reset, source="exact_api", obs=NOW - timedelta(minutes=2))
    v3 = evaluate_quota_snapshot(_snap(50.0, reset=reset, source="embedded_log"), None, [peer_close], now_utc=NOW)
    assert v3["evidence_state"] == "stable"

    # Non-comparable peer (different reset cycle) is ignored.
    peer_other_cycle = _snap(80.0, reset=NOW + timedelta(days=5), source="exact_api", obs=NOW - timedelta(minutes=2))
    v4 = evaluate_quota_snapshot(_snap(20.0, reset=reset, source="local_estimate"), None, [peer_other_cycle], now_utc=NOW)
    assert v4["evidence_state"] == "stable"


def test_stale_out_of_order_never_overwrites():
    reset = NOW + timedelta(days=3)
    prev = _snap(60.0, reset=reset, obs=NOW)
    new = _snap(70.0, reset=reset, obs=NOW - timedelta(minutes=10))
    v = evaluate_quota_snapshot(new, prev, [], now_utc=NOW)
    assert v["evidence_state"] == "stale_out_of_order"
    assert v["should_publish"] is False and v["preserve_previous_value"] is True


def test_expired_previous_plus_bad_evidence_publishes_unknown():
    old_reset = NOW - timedelta(hours=1)
    prev = _snap(87.0, reset=old_reset, obs=NOW - timedelta(minutes=5))
    new = _snap(150.0, reset=old_reset)
    v = evaluate_quota_snapshot(new, prev, [], now_utc=NOW)
    assert v["evidence_state"] == "unknown"
    assert v["should_publish"] is True and v["preserve_previous_value"] is False
    assert v["confidence_tier"] == "unknown"


def test_exact_credit_pool_maps_local_estimate_in_evaluate():
    new = _snap(50.0, source="exact_credit_pool")
    v = evaluate_quota_snapshot(new, None, [], now_utc=NOW)
    assert v["evidence_state"] == "stable"
    assert v["confidence_tier"] == "local_estimate"


def test_incoming_unstable_reader_evidence():
    reset = NOW + timedelta(days=3)
    prev = _snap(60.0, reset=reset, obs=NOW - timedelta(minutes=5))
    new = _snap(60.0, reset=reset)
    new["evidence_state"] = "unstable"
    v = evaluate_quota_snapshot(new, prev, [], now_utc=NOW)
    assert v["evidence_state"] == "unstable" and v["preserve_previous_value"] is True

    prev_expired = _snap(60.0, reset=NOW - timedelta(hours=1), obs=NOW - timedelta(minutes=5))
    v2 = evaluate_quota_snapshot(new, prev_expired, [], now_utc=NOW)
    assert v2["evidence_state"] == "unknown" and v2["should_publish"] is True


def test_invalid_observed_at_unknown():
    new = _snap(50.0)
    new["observed_at"] = "garbage"
    v = evaluate_quota_snapshot(new, None, [], now_utc=NOW)
    assert v["evidence_state"] == "unknown" and v["should_publish"] is False


# ---------------------------------------------------------------------------
# quotas.py: raw values pass through (no pre-clamp whitewash)
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, payload):
        self._payload = payload

    def get(self, url, **kwargs):
        return _FakeResponse(self._payload)

    def close(self):
        pass


def _isolate_quota_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HANA_HOME", str(tmp_path / "empty_hana"))
    monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path / "empty_kc"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    monkeypatch.delenv("KIMI_CODE_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLI_BIN", raising=False)


def test_kimi_code_raw_percent_not_clamped_and_strict_reset(tmp_path: Path, monkeypatch):
    _isolate_quota_env(tmp_path, monkeypatch)
    monkeypatch.setenv("KIMI_CODE_TOKEN", "synthetic-token")
    cfg = {"accounts": [{"account_id": "kimi-code-sub", "quota_source": "kimi_code_api"}]}
    poller = QuotaPoller(cfg)
    poller._client = _FakeClient(
        {"usage": {"limit": 100.0, "used": 150.0, "remaining": -50.0, "resetTime": "definitely-not-a-time"}}
    )
    snaps, statuses = poller.poll_all_with_status()
    assert statuses["kimi_code"] == "ok"
    weekly = [s for s in snaps if s.window_name == "7d_weekly"]
    assert len(weekly) == 1
    s = weekly[0]
    assert s.used_value == 150.0, "raw used must NOT be clamped to 100"
    assert s.remaining_value == -50.0, "raw remaining must NOT be clamped to 0"
    assert s.resets_at is None, "invalid resetTime must stay None, never fall back to now"
    assert s.extra.get("evidence_state") == "contradicted"
    assert s.extra.get("evidence_reason")
    poller.close()


def test_kimi_code_valid_percent_stable_and_reset_parsed(tmp_path: Path, monkeypatch):
    _isolate_quota_env(tmp_path, monkeypatch)
    monkeypatch.setenv("KIMI_CODE_TOKEN", "synthetic-token")
    future_reset = (datetime.now(timezone.utc) + timedelta(days=7)).replace(microsecond=0)
    reset_in = future_reset.strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_expected = future_reset.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    cfg = {"accounts": [{"account_id": "kimi-code-sub", "quota_source": "kimi_code_api"}]}
    poller = QuotaPoller(cfg)
    poller._client = _FakeClient(
        {"usage": {"limit": 100.0, "used": 87.0, "remaining": 13.0, "resetTime": reset_in}}
    )
    snaps, _statuses = poller.poll_all_with_status()
    s = [x for x in snaps if x.window_name == "7d_weekly"][0]
    assert s.used_value == 87.0 and s.remaining_value == 13.0
    assert s.resets_at == reset_expected
    assert "evidence_state" not in s.extra
    poller.close()


def test_antigravity_cli_raw_fraction_not_clamped(tmp_path: Path, monkeypatch):
    _isolate_quota_env(tmp_path, monkeypatch)
    future_reset = (datetime.now(timezone.utc) + timedelta(days=7)).replace(microsecond=0)
    reset_in = future_reset.strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg = {"accounts": [{"account_id": "antigravity-plan", "quota_source": "antigravity_waterline"}]}
    poller = QuotaPoller(cfg)
    monkeypatch.setattr(poller, "_find_agy_binary", lambda: "synthetic-agy")
    payload = {
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "gemini",
                        "description": "synthetic",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 1.5,
                                "reset_time": reset_in,
                                "description": "synthetic bucket",
                            }
                        ],
                    }
                ]
            }
        }
    }

    class _Proc:
        returncode = 0
        stdout = json.dumps(payload)

    monkeypatch.setattr("backend.adapters.quotas.subprocess.run", lambda *a, **k: _Proc())
    snaps = poller._poll_antigravity_cli(_iso(NOW), account_id="antigravity-plan")
    assert len(snaps) == 1
    s = snaps[0]
    assert s.remaining_value == 150.0, "raw fraction 1.5 must pass through, not clamp to 1.0"
    assert s.used_value == -50.0, "raw used must pass through, not clamp to 0"
    v = evaluate_quota_snapshot(s.model_dump(), None, [])
    assert v["evidence_state"] == "contradicted"
    poller.close()


def test_antigravity_cli_valid_fraction_stable(tmp_path: Path, monkeypatch):
    _isolate_quota_env(tmp_path, monkeypatch)
    future_reset = (datetime.now(timezone.utc) + timedelta(days=7)).replace(microsecond=0)
    reset_in = future_reset.strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg = {"accounts": [{"account_id": "antigravity-plan", "quota_source": "antigravity_waterline"}]}
    poller = QuotaPoller(cfg)
    monkeypatch.setattr(poller, "_find_agy_binary", lambda: "synthetic-agy")
    payload = {
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "gemini",
                        "description": "synthetic",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.13,
                                "reset_time": reset_in,
                                "description": "synthetic bucket",
                            }
                        ],
                    }
                ]
            }
        }
    }

    class _Proc:
        returncode = 0
        stdout = json.dumps(payload)

    monkeypatch.setattr("backend.adapters.quotas.subprocess.run", lambda *a, **k: _Proc())
    snaps = poller._poll_antigravity_cli(_iso(NOW), account_id="antigravity-plan")
    assert len(snaps) == 1
    s = snaps[0]
    assert s.used_value == 87.0 and s.remaining_value == 13.0
    v = evaluate_quota_snapshot(s.model_dump(), None, [])
    assert v["evidence_state"] == "stable"
    poller.close()
