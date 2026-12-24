"""Base adapter protocol and shared safe file/SQLite reading helpers."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

T = TypeVar("T")

from ..db import UsageDatabase
from ..models import IngestBatchRequest
from ._sqlite_guard import read_sqlite_snapshot, sqlite_file_signature

_NOISE_PATTERNS = [
    re.compile(r"^\s*# AGENTS\.md instructions.*?<INSTRUCTIONS>.*?</INSTRUCTIONS>\s*", re.S),
    re.compile(r"^\s*<environment_context>.*?</environment_context>\s*", re.S),
    re.compile(r"^\s*<USER_REQUEST>\s*", re.S),
    re.compile(r"\s*</USER_REQUEST>.*$", re.S),
    re.compile(r"^\s*(?:<meta\b[^>]*/>\s*)+", re.I),
    re.compile(r"^\s*<opening>.*?</opening>\s*", re.I | re.S),
    re.compile(r"〔AG-[a-f0-9]+\.\d+〕\s*"),
]


def _unwrap_json_task_text(text: str) -> str:
    """Safely unwrap single-object JSON task wrappers like {\"task\": \"...\"} used by bridge sessions."""
    s = text.strip()
    if not (s.startswith("{") and ('"task"' in s[:64] or '"prompt"' in s[:64] or '"message"' in s[:64])):
        return text
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            for key in ("task", "prompt", "message", "title"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val
    except Exception:
        # Handle truncated or malformed JSON wrappers gracefully: extract the value after `"task": "`
        m = re.match(r'^\s*\{\s*"(?:task|prompt|message|title)"\s*:\s*"(.*)', s, re.S)
        if m:
            raw = m.group(1)
            raw = re.sub(r'"\s*\}\s*$', "", raw)
            return raw.replace('\\"', '"').replace("\\n", "\n")
    return text


def clean_title(text: str | None, max_len: int = 220) -> str:
    if not text:
        return ""
    s = _unwrap_json_task_text(str(text))
    for pat in _NOISE_PATTERNS:
        s = pat.sub("", s)
    # Collapse whitespace and join first meaningful lines so full work-order titles stay searchable
    lines = [ln.strip() for ln in s.splitlines() if ln.strip() and not ln.strip().startswith("<")]
    if not lines:
        return ""
    joined = re.sub(r"\s+", " ", " ".join(lines[:3])).strip()
    if len(joined) > max_len:
        return joined[: max_len - 1] + "…"
    return joined


@contextmanager
def open_sqlite_ro(path: Path, retries: int = 3) -> Iterator[sqlite3.Connection]:
    """Open an external SQLite database strictly read-only with short busy timeout.

    Only connection-establishment errors are retried. Errors raised inside the
    with-body propagate directly to the caller: the legacy version caught them
    around the ``yield`` and re-entered the loop, risking a second ``yield``
    (RuntimeError "generator didn't stop after throw()") and duplicated work.
    """
    conn: sqlite3.Connection | None = None
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 2000;")
            break
        except sqlite3.Error as exc:
            last_err = exc
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            time.sleep(0.08 * (attempt + 1))
    if conn is None:
        assert last_err is not None
        raise last_err
    try:
        yield conn
    finally:
        conn.close()


def with_sqlite_snapshot(
    db_path: Path,
    reader_fn: Callable[[sqlite3.Connection], T],
    *,
    timeout_s: float = 2.0,
    retry_delay_s: float = 0.05,
) -> tuple[T | None, str, str | None]:
    """Callback-style read-only WAL transaction snapshot (preferred entry point).

    Thin wrapper over :func:`_sqlite_guard.read_sqlite_snapshot`; returns
    ``(result, evidence_state, reason)`` and never leaks a connection.
    """
    return read_sqlite_snapshot(db_path, reader_fn, timeout_s=timeout_s, retry_delay_s=retry_delay_s)


def load_file_cursor(db: UsageDatabase, cursor_key: str) -> dict[str, Any]:
    raw = db.get_cursor(cursor_key)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_cursor_up_to_date(cursor: dict[str, Any], st: os.stat_result) -> bool:
    """Return True only when a file cursor has already drained to EOF for the current size and mtime."""
    if not cursor:
        return False
    offset = int(cursor.get("offset") or 0)
    return offset >= st.st_size and cursor.get("size") == st.st_size and cursor.get("mtime_ns") == st.st_mtime_ns


def has_unread_backlog(cursor: dict[str, Any], st: os.stat_result) -> bool:
    """Return True when a previously tracked file still has unread tail bytes."""
    if not cursor:
        return False
    offset = int(cursor.get("offset") or 0)
    return 0 < offset < st.st_size


def read_incremental_jsonl(
    path: Path,
    cursor: dict[str, Any],
    max_lines: int = 20_000,
) -> tuple[list[tuple[int, dict[str, Any]]], dict[str, Any]]:
    """Read complete newly appended JSON lines from a file, returning ([(line_no, obj), ...], new_cursor)."""
    try:
        st = path.stat()
    except OSError:
        return [], cursor

    size = st.st_size
    prev_offset = int(cursor.get("offset") or 0)
    prev_line_no = int(cursor.get("line_no") or 0)
    prev_size = int(cursor.get("size") or 0)

    # Reset if file was truncated/rotated
    if size < prev_offset or size < prev_size:
        prev_offset = 0
        prev_line_no = 0
        cursor = {}

    if size == prev_offset:
        if cursor.get("eof") is True and cursor.get("size") == size and cursor.get("mtime_ns") == st.st_mtime_ns:
            return [], cursor
        synced_cursor = dict(cursor)
        synced_cursor["offset"] = prev_offset
        synced_cursor["size"] = size
        synced_cursor["line_no"] = prev_line_no
        synced_cursor["mtime_ns"] = st.st_mtime_ns
        synced_cursor["eof"] = True
        return [], synced_cursor

    rows: list[tuple[int, dict[str, Any]]] = []
    offset = prev_offset
    line_no = prev_line_no
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            for _ in range(max_lines):
                raw_line = fh.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    # Partial line currently being written; retry on next poll
                    break
                offset = fh.tell()
                line_no += 1
                try:
                    text = raw_line.decode("utf-8-sig", errors="replace").strip()
                    if not text:
                        continue
                    obj = json.loads(text)
                    if isinstance(obj, dict):
                        rows.append((line_no, obj))
                except Exception:
                    continue
    except OSError:
        return [], cursor

    new_cursor = dict(cursor)
    new_cursor["offset"] = offset
    new_cursor["size"] = size
    new_cursor["line_no"] = line_no
    new_cursor["mtime_ns"] = st.st_mtime_ns
    new_cursor["eof"] = offset >= size
    return rows, new_cursor


def cutoff_epoch_seconds(backfill_days: int) -> float:
    return (datetime.now(timezone.utc) - timedelta(days=max(1, backfill_days))).timestamp()


class BaseAdapter:
    adapter_id: str = "base"

    def watch_paths(self) -> list[Path]:
        return []

    def sync(self, db: UsageDatabase, backfill_days: int = 30) -> IngestBatchRequest:
        raise NotImplementedError
