"""OpenCode adapter: read-only WAL snapshot over opencode.db (JSON-data & flat-column schemas).

Token accounting note:
In OpenCode (Vercel AI SDK v4/v5), ``tokens.input`` represents uncached input
tokens separate from ``tokens.cache.read`` and ``tokens.cache.write``. When a
record explicitly carries ``tokens.total`` proving that ``input`` already
includes ``cache.read`` (i.e. ``input + cache_write + output == total``), we
subtract ``cache.read`` to avoid double-counting.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import format_utc, normalize_project_name, parse_iso_utc
from ..db import UsageDatabase
from ..models import AgentUpsert, IngestBatchRequest, TaskUpsert, UsageEventIn
from ._sqlite_guard import read_sqlite_snapshot, sqlite_file_signature
from .base import BaseAdapter, clean_title

_SESSION_TABLES = ("session", "session_v2", "sessions")
_MESSAGE_TABLES = ("message", "session_message", "messages")


def _to_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _to_float_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if num >= 0.0 else None
    except (TypeError, ValueError):
        return None


def _to_epoch_ms(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        num = float(val)
        return int(num if num > 1e12 else num * 1000.0)
    s = str(val).strip()
    if not s:
        return 0
    if s.isdigit():
        return _to_epoch_ms(int(s))
    return int(parse_iso_utc(s).timestamp() * 1000.0)


def _discover_opencode_db_path() -> Path:
    candidates: list[Path] = []
    env_data = os.environ.get("OPENCODE_DATA", "").strip()
    if env_data:
        p = Path(env_data)
        if p.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
            candidates.append(p)
        else:
            candidates.append(p / "opencode.db")
            candidates.append(p / "opencode" / "opencode.db")

    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        candidates.append(Path(xdg_data) / "opencode" / "opencode.db")

    candidates.append(Path.home() / ".local" / "share" / "opencode" / "opencode.db")

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            candidates.append(Path(local_app_data) / "opencode" / "opencode.db")

    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[0]


def _pick_col(cols: set[str], options: tuple[str, ...]) -> str | None:
    for opt in options:
        if opt in cols:
            return opt
    return None


def _extract_model_str(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        for k in ("modelID", "model_id", "id", "name"):
            v = val.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _extract_provider_str(val: Any) -> str:
    if isinstance(val, str):
        return val.strip().lower()
    if isinstance(val, dict):
        for k in ("providerID", "provider_id", "id", "name"):
            v = val.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip().lower()
    return ""


def _extract_user_title_from_data(data: dict[str, Any]) -> str:
    for key in ("text", "content", "title", "prompt"):
        val = data.get(key)
        if isinstance(val, str):
            t = clean_title(val)
            if t:
                return t
        elif isinstance(val, list):
            for part in val:
                if isinstance(part, dict) and part.get("text"):
                    t = clean_title(part.get("text"))
                    if t:
                        return t
    return ""


def _compute_opencode_tokens(
    in_raw: int,
    out_t: int,
    reas: int,
    cr: int,
    cw: int,
    raw_total: int = 0,
) -> tuple[int, int, int, int, int, int]:
    """Return (input_uncached, cache_read, cache_write, output_total, reasoning_tokens, total_tokens)."""
    if raw_total > 0 and cr > 0 and in_raw >= cr and (in_raw + cw + out_t) == raw_total:
        in_u = in_raw - cr
    else:
        in_u = in_raw
    tot = in_u + cr + cw + out_t
    return in_u, cr, cw, out_t, reas, tot


class OpenCodeAdapter(BaseAdapter):
    adapter_id = "opencode"

    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path) if db_path is not None else _discover_opencode_db_path()
        self._last_sig: tuple[int, int, int, int] | None = None

    def watch_paths(self) -> list[Path]:
        return [self.db_path] if self.db_path.is_file() else []

    def _read_db(
        self,
        last_updated_ms: int,
        last_rowid: int,
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], int, int, bool]:
        """Read sessions + incremental messages in one read-only WAL snapshot."""

        def _reader(
            conn: sqlite3.Connection,
        ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], int, int, bool]:
            tables = {
                str(r["name"])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            msg_tbl = next((t for t in _MESSAGE_TABLES if t in tables), None)
            if not msg_tbl:
                return {}, [], last_updated_ms, last_rowid, False

            sess_tbl = next((t for t in _SESSION_TABLES if t in tables), None)
            sessions: dict[str, dict[str, Any]] = {}
            if sess_tbl:
                scols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({sess_tbl})").fetchall()}
                sid_c = _pick_col(scols, ("id", "session_id"))
                if sid_c:
                    title_c = _pick_col(scols, ("title", "name", "summary"))
                    dir_c = _pick_col(scols, ("directory", "cwd", "workspace", "workspace_path", "path"))
                    parent_c = _pick_col(scols, ("parent_id", "parent_session_id"))
                    tc_c = _pick_col(scols, ("time_created", "created_at"))
                    tu_c = _pick_col(scols, ("time_updated", "updated_at"))
                    for r in conn.execute(f"SELECT * FROM {sess_tbl}").fetchall():
                        d = dict(r)
                        sid = str(d.get(sid_c) or "").strip()
                        if not sid:
                            continue
                        sessions[sid] = {
                            "id": sid,
                            "title": d.get(title_c) if title_c else None,
                            "directory": d.get(dir_c) if dir_c else None,
                            "parent_id": d.get(parent_c) if parent_c else None,
                            "time_created": d.get(tc_c) if tc_c else None,
                            "time_updated": d.get(tu_c) if tu_c else None,
                        }

            mcols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({msg_tbl})").fetchall()}
            uses_json_data = "data" in mcols
            upd_expr_col = _pick_col(mcols, ("time_updated", "updated_at", "time_created", "created_at"))
            cr_col = _pick_col(mcols, ("time_created", "created_at"))

            if last_updated_ms > 0 or last_rowid > 0:
                if upd_expr_col and cr_col and upd_expr_col != cr_col:
                    where_sql = f"WHERE COALESCE({upd_expr_col}, {cr_col}, 0) > ? OR rowid > ?"
                    params: tuple[Any, ...] = (last_updated_ms, last_rowid)
                elif upd_expr_col:
                    where_sql = f"WHERE COALESCE({upd_expr_col}, 0) > ? OR rowid > ?"
                    params = (last_updated_ms, last_rowid)
                else:
                    where_sql = "WHERE rowid > ?"
                    params = (last_rowid,)
            else:
                where_sql = ""
                params = ()

            raw_rows = conn.execute(
                f"SELECT rowid AS _rowid, * FROM {msg_tbl} {where_sql} ORDER BY rowid ASC",
                params,
            ).fetchall()

            parsed_rows: list[dict[str, Any]] = []
            max_updated_ms = last_updated_ms
            max_rowid = last_rowid
            for r in raw_rows:
                d = dict(r)
                rid = int(d.pop("_rowid", 0) or 0)
                if rid > max_rowid:
                    max_rowid = rid
                row_updated = _to_epoch_ms(d.get("time_updated") or d.get("updated_at") or d.get("time_created") or d.get("created_at"))
                if row_updated > max_updated_ms:
                    max_updated_ms = row_updated
                d["_rowid"] = rid
                d["_row_updated_ms"] = row_updated
                parsed_rows.append(d)

            return sessions, parsed_rows, max_updated_ms, max_rowid, uses_json_data

        result, state, _reason = read_sqlite_snapshot(self.db_path, _reader)
        if state != "stable" or result is None:
            raise RuntimeError(f"opencode sqlite snapshot {state}: {_reason}")
        return result

    def sync(self, db: UsageDatabase, backfill_days: int = 30) -> IngestBatchRequest:
        _ = backfill_days  # Incremental cursor tracks rowid + time_updated safely across all history.
        batch = IngestBatchRequest()
        if not self.db_path.is_file():
            return batch

        pre_sig = sqlite_file_signature(self.db_path)
        initial_done = db.get_cursor("opencode:initial_backfill_done") == "1"
        if initial_done and self._last_sig == pre_sig:
            return batch

        try:
            last_updated_ms = int(db.get_cursor("opencode:last_updated_ms") or "0")
        except ValueError:
            last_updated_ms = 0
        try:
            last_rowid = int(db.get_cursor("opencode:last_rowid") or "0")
        except ValueError:
            last_rowid = 0

        try:
            sessions_map, msg_rows, max_updated_ms, max_rowid, uses_json_data = self._read_db(
                last_updated_ms, last_rowid
            )
        except Exception:
            # Never advance cursor or dirty signature on snapshot failure.
            return batch

        now_utc = datetime.now(timezone.utc)
        first_user_titles: dict[str, str] = {}
        task_stats: dict[str, dict[str, Any]] = {}
        turn_counters: dict[str, int] = {}

        for row in msg_rows:
            msg_id = str(row.get("id") or f"row-{row['_rowid']}").strip()
            session_id = str(row.get("session_id") or row.get("sessionId") or "").strip()
            if not session_id:
                continue

            if uses_json_data:
                raw_data = row.get("data")
                if isinstance(raw_data, str):
                    try:
                        data = json.loads(raw_data)
                    except Exception:
                        continue
                elif isinstance(raw_data, dict):
                    data = raw_data
                else:
                    continue
                if not isinstance(data, dict):
                    continue

                role = str(data.get("role") or row.get("role") or "").strip().lower()
                if role == "user":
                    if session_id not in first_user_titles:
                        ut = _extract_user_title_from_data(data)
                        if ut:
                            first_user_titles[session_id] = ut
                    continue
                if role != "assistant":
                    continue

                tok = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
                cache_dict = tok.get("cache") if isinstance(tok.get("cache"), dict) else {}
                in_raw = _to_int(tok.get("input"))
                out_t = _to_int(tok.get("output"))
                reas = _to_int(tok.get("reasoning"))
                cr = _to_int(cache_dict.get("read"))
                cw = _to_int(cache_dict.get("write"))
                raw_total = _to_int(tok.get("total"))

                model_raw = _extract_model_str(data.get("modelID") or data.get("model_id") or data.get("model")) or "opencode-unknown"
                provider = _extract_provider_str(data.get("providerID") or data.get("provider_id") or data.get("provider")) or "opencode"
                cost_val = _to_float_or_none(data.get("cost"))
                stop_reason_raw = data.get("finish") or data.get("stopReason") or data.get("stop_reason")
                stop_reason = str(stop_reason_raw).strip() if stop_reason_raw else None
                status = "error" if data.get("error") else "ok"

                time_info = data.get("time") if isinstance(data.get("time"), dict) else {}
                created_raw = time_info.get("created") or row.get("time_created") or row.get("created_at")
                completed_raw = time_info.get("completed") or row.get("time_updated") or row.get("updated_at") or created_raw
            else:
                role = str(row.get("role") or "").strip().lower()
                if role == "user":
                    if session_id not in first_user_titles:
                        ut = clean_title(row.get("content") or row.get("text"))
                        if ut:
                            first_user_titles[session_id] = ut
                    continue
                if role != "assistant":
                    continue

                in_raw = _to_int(row.get("tokens_input") if row.get("tokens_input") is not None else row.get("input_tokens"))
                out_t = _to_int(row.get("tokens_output") if row.get("tokens_output") is not None else row.get("output_tokens"))
                reas = _to_int(row.get("tokens_reasoning") if row.get("tokens_reasoning") is not None else row.get("reasoning_tokens"))
                cr = _to_int(row.get("tokens_cache_read") if row.get("tokens_cache_read") is not None else row.get("cache_read_tokens"))
                cw = _to_int(row.get("tokens_cache_write") if row.get("tokens_cache_write") is not None else row.get("cache_write_tokens"))
                raw_total = _to_int(row.get("tokens_total") if row.get("tokens_total") is not None else row.get("total_tokens"))

                model_raw = _extract_model_str(row.get("model_id") or row.get("model")) or "opencode-unknown"
                provider = _extract_provider_str(row.get("provider_id") or row.get("provider")) or "opencode"
                cost_val = _to_float_or_none(row.get("cost") if row.get("cost") is not None else row.get("cost_usd"))
                stop_reason_raw = row.get("finish_reason") or row.get("stop_reason") or row.get("finish")
                stop_reason = str(stop_reason_raw).strip() if stop_reason_raw else None
                status = "error" if row.get("error") else "ok"

                created_raw = row.get("time_created") or row.get("created_at")
                completed_raw = row.get("time_updated") or row.get("updated_at") or created_raw

            in_u, cr, cw, out_t, reas, tot = _compute_opencode_tokens(in_raw, out_t, reas, cr, cw, raw_total)
            if tot <= 0:
                continue

            created_ms = _to_epoch_ms(created_raw)
            completed_ms = _to_epoch_ms(completed_raw)
            duration_ms = (completed_ms - created_ms) if (created_ms > 0 and completed_ms > created_ms) else 0
            occurred_at = format_utc(parse_iso_utc(completed_raw or created_raw)) or format_utc(now_utc)
            assert occurred_at is not None

            smeta = sessions_map.get(session_id) or {}
            parent_id = str(smeta.get("parent_id") or "").strip() or None
            turn_counters[session_id] = turn_counters.get(session_id, 0) + 1

            batch.events.append(
                UsageEventIn(
                    event_id=f"opencode:{msg_id}",
                    agent_id=self.adapter_id,
                    task_id=f"opencode:{session_id}",
                    provider=provider,
                    model_raw=model_raw,
                    call_category="subagent" if parent_id else "conversation",
                    turn_index=turn_counters[session_id],
                    input_uncached=in_u,
                    cache_read=cr,
                    cache_write=cw,
                    output_total=out_t,
                    reasoning_tokens=reas,
                    total_tokens=tot,
                    context_tokens=in_u + cr + cw,
                    duration_ms=duration_ms if duration_ms > 0 else None,
                    duration_quality="exact" if duration_ms > 0 else "unavailable",
                    status=status,
                    stop_reason=stop_reason,
                    cost_usd=cost_val,
                    cost_is_reported=cost_val is not None,
                    occurred_at=occurred_at,
                )
            )

            ts_entry = task_stats.get(session_id)
            if ts_entry is None:
                task_stats[session_id] = {
                    "started_at": occurred_at,
                    "last_active_at": occurred_at,
                    "active_model": model_raw,
                }
            else:
                if occurred_at < ts_entry["started_at"]:
                    ts_entry["started_at"] = occurred_at
                if occurred_at >= ts_entry["last_active_at"]:
                    ts_entry["last_active_at"] = occurred_at
                    ts_entry["active_model"] = model_raw

        for session_id, ts_entry in task_stats.items():
            smeta = sessions_map.get(session_id) or {}
            parent_id = str(smeta.get("parent_id") or "").strip() or None
            workspace = str(smeta.get("directory") or "").strip() or None
            sess_started = format_utc(parse_iso_utc(smeta["time_created"])) if smeta.get("time_created") else None
            sess_updated = format_utc(parse_iso_utc(smeta["time_updated"])) if smeta.get("time_updated") else None
            started_at = sess_started or ts_entry["started_at"]
            last_active_at = max(ts_entry["last_active_at"], sess_updated or "")
            is_running = (now_utc - parse_iso_utc(last_active_at)).total_seconds() < 120
            title = clean_title(smeta.get("title")) or first_user_titles.get(session_id) or f"OpenCode {session_id[:8]}"

            batch.tasks.append(
                TaskUpsert(
                    task_id=f"opencode:{session_id}",
                    agent_id=self.adapter_id,
                    trigger_source="subagent" if parent_id else "user",
                    parent_task_id=f"opencode:{parent_id}" if parent_id else None,
                    title=title,
                    status="running" if is_running else "completed",
                    active_model=ts_entry["active_model"],
                    workspace_path=workspace,
                    project_name=normalize_project_name(workspace),
                    started_at=started_at,
                    last_active_at=last_active_at,
                    ended_at=None if is_running else last_active_at,
                )
            )

        if max_updated_ms > last_updated_ms:
            batch.cursors["opencode:last_updated_ms"] = str(max_updated_ms)
        if max_rowid > last_rowid:
            batch.cursors["opencode:last_rowid"] = str(max_rowid)
        if not initial_done:
            batch.cursors["opencode:initial_backfill_done"] = "1"

        self._last_sig = pre_sig

        if batch.tasks or batch.events:
            latest_seen = max((t.last_active_at for t in batch.tasks if t.last_active_at), default=None)
            any_running = any(t.status == "running" for t in batch.tasks)
            batch.agents.append(
                AgentUpsert(
                    agent_id=self.adapter_id,
                    display_name="OpenCode",
                    platform="opencode",
                    status="running" if any_running else "idle",
                    last_seen_at=latest_seen or format_utc(now_utc),
                )
            )
        return batch
