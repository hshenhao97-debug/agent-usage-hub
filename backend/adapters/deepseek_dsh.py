"""DeepSeek Harness (dsh) adapter: ~/.dsh/sessions/**/*.{jsonl,jsonl.zstd,jsonl.zst} and optional SQLite store."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from ..config import format_utc, normalize_project_name, parse_iso_utc
from ..db import UsageDatabase
from ..models import AgentUpsert, IngestBatchRequest, TaskUpsert, UsageEventIn
from ._sqlite_guard import read_sqlite_snapshot, sqlite_file_signature
from .base import (
    BaseAdapter,
    clean_title,
    cutoff_epoch_seconds,
    has_unread_backlog,
    is_cursor_up_to_date,
    load_file_cursor,
    read_incremental_jsonl,
)
from .claude import decode_claude_project_dir

_SQLITE_CANDIDATES = ("sessions.sqlite", "dsh.db")
_ZSTD_SUFFIXES = (".jsonl.zstd", ".jsonl.zst")
_USER_TYPES = frozenset({"user", "user/message", "user_message", "input", "prompt"})
_META_TYPES = frozenset({"session", "session_meta", "session/start", "session/metadata", "meta", "metadata"})
_WIN_DRIVE_COLON_RE = re.compile(r"^([A-Za-z]):[-_/](.*)$")
_WIN_DRIVE_SINGLE_SEP_RE = re.compile(r"^([A-Za-z])-(?!-)(.*)$")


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


def _strip_session_suffix(filename: str) -> str:
    low = filename.lower()
    for ext in (".jsonl.zstd", ".jsonl.zst", ".jsonl"):
        if low.endswith(ext):
            return filename[: -len(ext)]
    return Path(filename).stem


def _infer_provider(model_raw: str, explicit: str | None) -> str:
    if explicit and explicit.strip():
        return explicit.strip().lower()
    m = model_raw.lower()
    if "claude" in m:
        return "anthropic"
    if m.startswith(("gpt-", "o1", "o3", "o4", "chatgpt")):
        return "openai"
    if "gemini" in m:
        return "google"
    if "kimi" in m or "moonshot" in m:
        return "moonshot"
    if "qwen" in m:
        return "alibaba"
    if "glm" in m:
        return "zhipu"
    return "deepseek"


def decode_dsh_cwd_segment(segment: str) -> str | None:
    """Decode a ``--<normalized-cwd>--`` folder segment into a workspace path."""
    raw = unquote(str(segment or "").strip())
    if not (raw.startswith("--") and raw.endswith("--") and len(raw) > 4):
        return None
    inner = raw[2:-2]
    if not inner:
        return None

    m_colon = _WIN_DRIVE_COLON_RE.match(inner)
    if m_colon:
        drive, rest = m_colon.group(1), m_colon.group(2)
        return decode_claude_project_dir(f"{drive}--{rest.replace('/', '-')}")
    if re.match(r"^[A-Za-z]--", inner):
        return decode_claude_project_dir(inner)
    m_single = _WIN_DRIVE_SINGLE_SEP_RE.match(inner)
    if m_single:
        return decode_claude_project_dir(f"{m_single.group(1)}--{m_single.group(2)}")
    return decode_claude_project_dir("-" + inner.lstrip("-"))


def _cwd_from_path(path: Path, root: Path) -> str | None:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    for part in parts:
        decoded = decode_dsh_cwd_segment(part)
        if decoded:
            return decoded
    return None


def _read_zstd_lines(path: Path) -> list[str] | None:
    """Safely decompress a ``.jsonl.zstd`` / ``.jsonl.zst`` file via stdlib -> zstandard -> CLI -> node."""
    try:
        from compression import zstd as _stdlib_zstd  # Python 3.14+

        return _stdlib_zstd.decompress(path.read_bytes()).decode("utf-8-sig", errors="ignore").splitlines()
    except Exception:
        pass
    try:
        import zstandard as _zstd  # type: ignore

        dctx = _zstd.ZstdDecompressor()
        with path.open("rb") as fh, dctx.stream_reader(fh) as reader:
            return reader.read().decode("utf-8-sig", errors="ignore").splitlines()
    except Exception:
        pass
    zstd_cli = shutil.which("zstd")
    if zstd_cli:
        try:
            res = subprocess.run([zstd_cli, "-dc", str(path)], capture_output=True, timeout=20)
            if res.returncode == 0:
                return res.stdout.decode("utf-8-sig", errors="ignore").splitlines()
        except Exception:
            pass
    node_cli = shutil.which("node")
    if node_cli:
        try:
            res = subprocess.run(
                [
                    node_cli,
                    "-e",
                    "const fs=require('fs'),z=require('zlib');"
                    "process.stdout.write(z.zstdDecompressSync(fs.readFileSync(process.argv[1])))",
                    str(path),
                ],
                capture_output=True,
                timeout=20,
            )
            if res.returncode == 0:
                return res.stdout.decode("utf-8-sig", errors="ignore").splitlines()
        except Exception:
            pass
    return None


def _extract_text(val: Any) -> str:
    if isinstance(val, str):
        return clean_title(val)
    if isinstance(val, list):
        for blk in val:
            if isinstance(blk, dict):
                if blk.get("type") in ("text", "input_text", None) and blk.get("text"):
                    t = clean_title(blk.get("text"))
                    if t:
                        return t
            elif isinstance(blk, str):
                t = clean_title(blk)
                if t:
                    return t
    return ""


def _pick_first_str(dicts: list[dict[str, Any]], keys: tuple[str, ...]) -> str | None:
    for d in dicts:
        for k in keys:
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _pick_first_value(dicts: list[dict[str, Any]], keys: tuple[str, ...]) -> Any:
    for d in dicts:
        for k in keys:
            if d.get(k) is not None:
                return d.get(k)
    return None


def _find_usage_dict(obj: dict[str, Any], nested: list[dict[str, Any]]) -> dict[str, Any] | None:
    for d in [obj, *nested]:
        u = d.get("usage")
        if isinstance(u, dict) and u:
            return u
    return None


def _extract_tool_names(dicts: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for d in dicts:
        content = d.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") in ("tool_use", "tool_call") and blk.get("name"):
                    names.append(str(blk["name"]))
        tool_calls = d.get("tool_calls") or d.get("toolCalls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                nm = tc.get("name") or fn.get("name")
                if nm:
                    names.append(str(nm))
    return names


def _compute_dsh_tokens(u: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
    """Return (input_uncached, cache_read, cache_write, output_total, reasoning_tokens, total_tokens)."""
    cache_dict = u.get("cache") if isinstance(u.get("cache"), dict) else {}
    prompt_details = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
    comp_details = u.get("completion_tokens_details") if isinstance(u.get("completion_tokens_details"), dict) else {}

    cache_read = _to_int(
        u.get("prompt_cache_hit_tokens")
        or u.get("cache_read_input_tokens")
        or u.get("cached_input_tokens")
        or prompt_details.get("cached_tokens")
        or cache_dict.get("read")
        or 0
    )
    cache_write = _to_int(
        u.get("cache_write_input_tokens")
        or u.get("cache_creation_input_tokens")
        or cache_dict.get("write")
        or 0
    )
    out_t = _to_int(u.get("output_tokens") or u.get("completion_tokens") or 0)
    reas = _to_int(u.get("reasoning_tokens") or comp_details.get("reasoning_tokens") or 0)
    raw_total = _to_int(u.get("total_tokens") or 0)

    if "prompt_cache_miss_tokens" in u and u.get("prompt_cache_miss_tokens") is not None:
        in_u = _to_int(u.get("prompt_cache_miss_tokens"))
    else:
        in_raw = _to_int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
        if cache_read > 0 and in_raw >= cache_read:
            if raw_total > 0 and (in_raw + cache_read + cache_write + out_t) == raw_total:
                in_u = in_raw
            else:
                in_u = in_raw - cache_read
        else:
            in_u = in_raw

    tot = in_u + cache_read + cache_write + out_t
    return in_u, cache_read, cache_write, out_t, reas, tot


class DeepSeekHarnessAdapter(BaseAdapter):
    adapter_id = "deepseek-dsh"

    def __init__(self, dsh_home: Path | None = None):
        if dsh_home is not None:
            self.home = Path(dsh_home)
        else:
            env_home = os.environ.get("DSH_HOME", "").strip()
            self.home = Path(env_home) if env_home else (Path.home() / ".dsh")
        self.sessions_dir = self.home / "sessions"
        self._last_sqlite_sigs: dict[str, tuple[int, int, int, int]] = {}

    def _sqlite_paths(self) -> list[Path]:
        return [self.home / name for name in _SQLITE_CANDIDATES if (self.home / name).is_file()]

    def watch_paths(self) -> list[Path]:
        if self.sessions_dir.exists():
            return [self.sessions_dir]
        if self._sqlite_paths():
            return [self.home]
        return []

    @staticmethod
    def _collect_nested_dicts(obj: dict[str, Any]) -> list[dict[str, Any]]:
        nested: list[dict[str, Any]] = []
        for key in ("payload", "message", "data", "response", "metadata", "meta"):
            val = obj.get(key)
            if isinstance(val, dict):
                nested.append(val)
                sub_msg = val.get("message")
                if isinstance(sub_msg, dict):
                    nested.append(sub_msg)
        return nested

    def _process_events(
        self,
        rows: list[tuple[int, dict[str, Any]]],
        state: dict[str, Any],
        fallback_session_id: str,
        fallback_cwd: str | None,
    ) -> list[UsageEventIn]:
        session_id = str(state.get("session_id") or "") or fallback_session_id
        cwd = state.get("cwd") or fallback_cwd
        title = str(state.get("title") or "")
        parent_session_id = state.get("parent_session_id")
        started_at = state.get("started_at")
        last_active_at = state.get("last_active_at")
        active_model = state.get("active_model")
        turn_index = int(state.get("event_count") or 0)

        events: list[UsageEventIn] = []
        for line_no, obj in rows:
            nested = self._collect_nested_dicts(obj)
            all_dicts = [obj, *nested]

            ev_sid = _pick_first_str(all_dicts, ("session_id", "sessionId"))
            if ev_sid and not state.get("session_id"):
                session_id = ev_sid
                state["session_id"] = ev_sid

            ev_parent = _pick_first_str(all_dicts, ("parent_session_id", "parentSessionId", "parent_id"))
            if ev_parent and not parent_session_id:
                parent_session_id = ev_parent

            ev_cwd = _pick_first_str(all_dicts, ("cwd", "workspace", "workspace_path", "workspacePath", "project_dir"))
            if ev_cwd:
                cwd = ev_cwd

            ts_raw = _pick_first_value(all_dicts, ("timestamp", "occurred_at", "created_at", "createdAt", "ts", "time"))
            ts_iso = format_utc(parse_iso_utc(ts_raw)) if ts_raw is not None else None
            if ts_iso:
                if started_at is None or ts_iso < started_at:
                    started_at = ts_iso
                if last_active_at is None or ts_iso > last_active_at:
                    last_active_at = ts_iso

            ev_type = str(obj.get("type") or obj.get("kind") or "").strip().lower()
            ev_role = str(_pick_first_str(all_dicts, ("role",)) or "").strip().lower()

            if ev_type in _META_TYPES and not title:
                meta_title = _pick_first_str(all_dicts, ("title", "name", "summary"))
                if meta_title:
                    title = clean_title(meta_title)

            if not title and (ev_type in _USER_TYPES or ev_role == "user"):
                for key in ("text", "content", "prompt", "input"):
                    for d in all_dicts:
                        if key in d:
                            cand = _extract_text(d.get(key))
                            if cand:
                                title = cand
                                break
                    if title:
                        break
                continue

            if ev_type in _USER_TYPES or ev_role == "user":
                continue

            usage = _find_usage_dict(obj, nested)
            if not usage:
                continue

            # Accept standard assistant/attempt/response types as well as structured wrapper events carrying usage.
            in_u, cr, cw, out_t, reas, tot = _compute_dsh_tokens(usage)
            if tot <= 0:
                continue

            model_raw = _pick_first_str(all_dicts, ("model", "model_id", "modelId", "model_name")) or "deepseek-unknown"
            explicit_provider = _pick_first_str(all_dicts, ("provider", "provider_id", "providerId"))
            provider = _infer_provider(model_raw, explicit_provider)

            ev_key = _pick_first_str(
                all_dicts,
                ("event_id", "request_id", "requestId", "attempt_id", "attemptId", "message_id", "messageId", "id", "uuid"),
            )
            if not ev_key:
                seq = _pick_first_value(all_dicts, ("seq", "ordinal"))
                ev_key = f"s{seq}" if seq is not None else f"l{line_no}"

            stop_reason = _pick_first_str(all_dicts, ("stop_reason", "finish_reason", "stopReason", "finishReason"))
            cost_val = _to_float_or_none(
                _pick_first_value([usage, *all_dicts], ("cost_usd", "costUsd", "total_cost_usd", "cost"))
            )
            dur_val = _pick_first_value(all_dicts, ("duration_ms", "durationMs", "latency_ms", "latencyMs"))
            duration_ms = _to_int(dur_val) if dur_val is not None else 0
            tool_names = _extract_tool_names(all_dicts)
            turn_index += 1
            active_model = model_raw

            occurred_at = ts_iso or last_active_at or format_utc(datetime.now(timezone.utc))
            assert occurred_at is not None

            events.append(
                UsageEventIn(
                    event_id=f"dsh:{session_id}:{ev_key}",
                    agent_id=self.adapter_id,
                    task_id=f"deepseek-dsh:{session_id}",
                    provider=provider,
                    model_raw=model_raw,
                    call_category="subagent" if parent_session_id else "conversation",
                    turn_index=turn_index,
                    input_uncached=in_u,
                    cache_read=cr,
                    cache_write=cw,
                    output_total=out_t,
                    reasoning_tokens=reas,
                    total_tokens=tot,
                    context_tokens=in_u + cr + cw,
                    duration_ms=duration_ms if duration_ms > 0 else None,
                    duration_quality="exact" if duration_ms > 0 else "unavailable",
                    status="ok",
                    stop_reason=stop_reason,
                    tool_calls_count=len(tool_names),
                    tool_names=tool_names[:12],
                    cost_usd=cost_val,
                    cost_is_reported=cost_val is not None,
                    occurred_at=occurred_at,
                )
            )

        state["session_id"] = session_id
        state["cwd"] = cwd
        state["title"] = title
        state["parent_session_id"] = parent_session_id
        state["started_at"] = started_at
        state["last_active_at"] = last_active_at
        state["active_model"] = active_model
        state["event_count"] = turn_index
        if events:
            state["had_events"] = True
        return events

    @staticmethod
    def _build_task(state: dict[str, Any], events: list[UsageEventIn]) -> TaskUpsert:
        session_id = str(state["session_id"])
        cwd = state.get("cwd")
        parent_sid = state.get("parent_session_id")
        now_utc = datetime.now(timezone.utc)
        last_ts = state.get("last_active_at") or (events[-1].occurred_at if events else format_utc(now_utc))
        started_ts = state.get("started_at") or (events[0].occurred_at if events else last_ts)
        last_dt = parse_iso_utc(last_ts)
        is_running = (now_utc - last_dt).total_seconds() < 120
        return TaskUpsert(
            task_id=f"deepseek-dsh:{session_id}",
            agent_id="deepseek-dsh",
            trigger_source="subagent" if parent_sid else "user",
            parent_task_id=f"deepseek-dsh:{parent_sid}" if parent_sid else None,
            title=str(state.get("title") or "") or f"DeepSeek Harness {session_id[:8]}",
            status="running" if is_running else "completed",
            active_model=state.get("active_model"),
            workspace_path=cwd,
            project_name=normalize_project_name(cwd),
            started_at=started_ts,
            last_active_at=last_ts,
            ended_at=None if is_running else last_ts,
        )

    def _sync_session_files(
        self,
        db: UsageDatabase,
        cutoff: float,
        batch: IngestBatchRequest,
    ) -> None:
        if not self.sessions_dir.exists():
            return

        for f in sorted(self.sessions_dir.rglob("*")):
            if not f.is_file():
                continue
            low = f.name.lower()
            is_zstd = low.endswith(_ZSTD_SUFFIXES)
            is_plain = low.endswith(".jsonl")
            if not (is_plain or is_zstd):
                continue

            try:
                st = f.stat()
            except OSError:
                continue
            if st.st_size <= 0:
                continue

            rel_key = str(f.relative_to(self.sessions_dir)).replace(chr(92), "/")
            cursor_key = f"dsh:file:{rel_key}"
            cursor = load_file_cursor(db, cursor_key)
            fallback_sid = _strip_session_suffix(f.name)
            fallback_cwd = _cwd_from_path(f, self.sessions_dir)

            if is_plain:
                if is_cursor_up_to_date(cursor, st):
                    continue
                if cutoff > 0 and st.st_mtime < cutoff and not has_unread_backlog(cursor, st):
                    continue
                rows, new_cursor = read_incremental_jsonl(f, cursor)
                if new_cursor == cursor and not rows:
                    continue
                # Preserve metadata only when the file was not truncated/rotated.
                rotated = int(new_cursor.get("offset") or 0) < int(cursor.get("offset") or 0) or st.st_size < int(cursor.get("size") or 0)
                state = {} if rotated else dict(cursor)
                events = self._process_events(rows, state, fallback_sid, fallback_cwd)
                merged_cursor = {
                    **state,
                    "offset": new_cursor["offset"],
                    "size": new_cursor["size"],
                    "line_no": new_cursor["line_no"],
                    "mtime_ns": new_cursor["mtime_ns"],
                    "eof": new_cursor["eof"],
                }
                batch.cursors[cursor_key] = json.dumps(merged_cursor, ensure_ascii=False)
                if events:
                    batch.events.extend(events)
                    batch.tasks.append(self._build_task(state, events))
            else:
                sig = f"{st.st_size}:{st.st_mtime_ns}"
                if cursor.get("sig") == sig:
                    continue
                if cutoff > 0 and st.st_mtime < cutoff:
                    continue
                lines = _read_zstd_lines(f)
                if lines is None:
                    # Leave cursor untouched so next poll retries once a decompressor is available.
                    continue
                rows: list[tuple[int, dict[str, Any]]] = []
                for idx, raw in enumerate(lines, start=1):
                    text = raw.strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text)
                    except Exception:
                        continue
                    if isinstance(obj, dict):
                        rows.append((idx, obj))
                state: dict[str, Any] = {}
                events = self._process_events(rows, state, fallback_sid, fallback_cwd)
                batch.cursors[cursor_key] = json.dumps(
                    {"sig": sig, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "had_events": bool(events)},
                    ensure_ascii=False,
                )
                if events:
                    batch.events.extend(events)
                    batch.tasks.append(self._build_task(state, events))

    def _sync_sqlite_file(
        self,
        db_path: Path,
        db: UsageDatabase,
        batch: IngestBatchRequest,
    ) -> None:
        pre_sig = sqlite_file_signature(db_path)
        cursor_key = f"dsh:sqlite:{db_path.name}:last_rowid"
        last_rowid_raw = db.get_cursor(cursor_key) or "0"
        try:
            last_rowid = int(last_rowid_raw)
        except ValueError:
            last_rowid = 0

        if self._last_sqlite_sigs.get(db_path.name) == pre_sig:
            return

        def _reader(conn: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]], list[tuple[int, str, dict[str, Any]]], int]:
            tables = {
                str(r["name"])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            sessions: dict[str, dict[str, Any]] = {}
            for stbl in ("sessions", "session"):
                if stbl in tables:
                    scols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({stbl})").fetchall()}
                    id_col = "id" if "id" in scols else ("session_id" if "session_id" in scols else None)
                    if not id_col:
                        continue
                    for r in conn.execute(f"SELECT * FROM {stbl}").fetchall():
                        d = dict(r)
                        sid = str(d.get(id_col) or "").strip()
                        if sid:
                            sessions[sid] = d
                    break

            event_tbl = next((t for t in ("session_events", "events", "messages", "usage_events") if t in tables), None)
            if not event_tbl:
                return sessions, [], last_rowid

            rows_out: list[tuple[int, str, dict[str, Any]]] = []
            max_rowid = last_rowid
            for r in conn.execute(
                f"SELECT rowid AS _rowid, * FROM {event_tbl} WHERE rowid > ? ORDER BY rowid ASC",
                (last_rowid,),
            ).fetchall():
                d = dict(r)
                rid = int(d.pop("_rowid", 0) or 0)
                if rid > max_rowid:
                    max_rowid = rid
                sid = str(d.get("session_id") or d.get("sessionId") or "").strip()
                parsed_obj: dict[str, Any] = dict(d)
                for jcol in ("data", "payload", "event_json", "message_json"):
                    raw_j = d.get(jcol)
                    if isinstance(raw_j, str) and raw_j.strip().startswith("{"):
                        try:
                            jobj = json.loads(raw_j)
                            if isinstance(jobj, dict):
                                parsed_obj = {**parsed_obj, **jobj}
                                if not sid:
                                    sid = str(jobj.get("session_id") or jobj.get("sessionId") or "").strip()
                        except Exception:
                            pass
                if "usage" not in parsed_obj and any(
                    parsed_obj.get(k) is not None for k in ("input_tokens", "prompt_tokens", "prompt_cache_miss_tokens", "output_tokens")
                ):
                    parsed_obj["usage"] = {
                        k: parsed_obj[k]
                        for k in (
                            "input_tokens",
                            "prompt_tokens",
                            "output_tokens",
                            "completion_tokens",
                            "reasoning_tokens",
                            "prompt_cache_hit_tokens",
                            "prompt_cache_miss_tokens",
                            "cache_read_input_tokens",
                            "cache_write_input_tokens",
                            "total_tokens",
                        )
                        if parsed_obj.get(k) is not None
                    }
                rows_out.append((rid, sid or f"sqlite-{rid}", parsed_obj))
            return sessions, rows_out, max_rowid

        result, state_name, _reason = read_sqlite_snapshot(db_path, _reader)
        if state_name != "stable" or result is None:
            return

        sessions_map, ev_rows, max_rowid = result
        grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for rid, sid, obj in ev_rows:
            grouped.setdefault(sid, []).append((rid, obj))

        for sid, s_rows in grouped.items():
            smeta = sessions_map.get(sid) or {}
            state: dict[str, Any] = {
                "session_id": sid,
                "cwd": smeta.get("cwd") or smeta.get("workspace") or smeta.get("workspace_path"),
                "title": clean_title(smeta.get("title") or smeta.get("name")),
                "parent_session_id": smeta.get("parent_session_id") or smeta.get("parent_id"),
                "started_at": format_utc(parse_iso_utc(smeta.get("started_at") or smeta.get("created_at")))
                if (smeta.get("started_at") or smeta.get("created_at"))
                else None,
            }
            events = self._process_events(s_rows, state, sid, state.get("cwd"))
            if events:
                batch.events.extend(events)
                batch.tasks.append(self._build_task(state, events))

        if max_rowid > last_rowid:
            batch.cursors[cursor_key] = str(max_rowid)
        self._last_sqlite_sigs[db_path.name] = pre_sig

    def sync(self, db: UsageDatabase, backfill_days: int = 30) -> IngestBatchRequest:
        batch = IngestBatchRequest()
        sqlite_files = self._sqlite_paths()
        if not self.sessions_dir.exists() and not sqlite_files:
            return batch

        initial_done = db.get_cursor("deepseek-dsh:initial_backfill_done") == "1"
        cutoff = 0.0 if (not initial_done or backfill_days >= 365) else cutoff_epoch_seconds(backfill_days)

        self._sync_session_files(db, cutoff, batch)
        for db_path in sqlite_files:
            self._sync_sqlite_file(db_path, db, batch)

        if not initial_done:
            batch.cursors["deepseek-dsh:initial_backfill_done"] = "1"

        if batch.tasks or batch.events:
            latest_seen = max((t.last_active_at for t in batch.tasks if t.last_active_at), default=None)
            any_running = any(t.status == "running" for t in batch.tasks)
            batch.agents.append(
                AgentUpsert(
                    agent_id=self.adapter_id,
                    display_name="DeepSeek Harness (dsh)",
                    platform="deepseek",
                    status="running" if any_running else "idle",
                    last_seen_at=latest_seen or format_utc(datetime.now(timezone.utc)),
                )
            )
        return batch
