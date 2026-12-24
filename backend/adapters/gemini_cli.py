"""Gemini CLI adapter: ~/.gemini/tmp/*/chats/session-*.{jsonl,json} with .project_root workspace resolution."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import format_utc, normalize_project_name, parse_iso_utc
from ..db import UsageDatabase
from ..models import AgentUpsert, IngestBatchRequest, TaskUpsert, UsageEventIn
from .base import (
    BaseAdapter,
    clean_title,
    cutoff_epoch_seconds,
    has_unread_backlog,
    is_cursor_up_to_date,
    load_file_cursor,
    read_incremental_jsonl,
)

_META_TYPES = frozenset({"session_metadata", "session", "metadata"})
_USER_TYPES = frozenset({"user"})
_MODEL_TYPES = frozenset({"assistant", "gemini", "model"})


def _to_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return clean_title(content)
    if isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                t = clean_title(part)
                if t:
                    return t
            elif isinstance(part, dict):
                t = clean_title(part.get("text"))
                if t:
                    return t
    return ""


def _compute_gemini_tokens(tok: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
    """Return (input_uncached, cache_read, output_total, reasoning_tokens, tool_tokens, total_tokens).

    Conserves total tokens when ``total`` is present by checking whether ``input``
    already includes ``cached`` and whether ``output`` already includes ``thoughts``.
    """
    cached = _to_int(tok.get("cached") if tok.get("cached") is not None else tok.get("cached_content_token_count"))
    in_raw = _to_int(tok.get("input") if tok.get("input") is not None else tok.get("input_token_count"))
    out_t = _to_int(tok.get("output") if tok.get("output") is not None else tok.get("output_token_count"))
    reas = _to_int(tok.get("thoughts") if tok.get("thoughts") is not None else tok.get("thoughts_token_count"))
    tool_t = _to_int(tok.get("tool") if tok.get("tool") is not None else tok.get("tool_token_count"))
    raw_total = _to_int(tok.get("total") if tok.get("total") is not None else tok.get("total_token_count"))

    if raw_total > 0:
        if cached > 0 and in_raw >= cached and (in_raw + out_t + reas + tool_t) == raw_total:
            in_u = in_raw - cached
        elif (in_raw + cached + out_t + reas + tool_t) == raw_total:
            in_u = in_raw
        elif cached > 0 and in_raw >= cached and (in_raw + out_t + tool_t) == raw_total:
            in_u = in_raw - cached
        elif (in_raw + cached + out_t + tool_t) == raw_total:
            in_u = in_raw
        else:
            in_u = max(0, in_raw - cached) if (cached > 0 and in_raw >= cached) else in_raw

        if reas > 0 and (in_u + cached + out_t + reas + tool_t) == raw_total:
            output_total = out_t + reas
        elif reas > 0 and (in_u + cached + out_t + tool_t) == raw_total:
            output_total = out_t
        else:
            output_total = out_t + reas
    else:
        in_u = max(0, in_raw - cached) if (cached > 0 and in_raw >= cached) else in_raw
        output_total = out_t + reas

    tot = in_u + cached + output_total + tool_t
    return in_u, cached, output_total, reas, tool_t, tot


def _extract_tool_names(obj: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for key in ("toolCalls", "tool_calls"):
        tcs = obj.get(key)
        if isinstance(tcs, list):
            for tc in tcs:
                if isinstance(tc, dict):
                    nm = tc.get("name") or tc.get("displayName")
                    if nm:
                        names.append(str(nm))
    return names


class GeminiCliAdapter(BaseAdapter):
    adapter_id = "gemini-cli"

    def __init__(self, gemini_home: Path | None = None):
        if gemini_home is not None:
            self.home = Path(gemini_home)
        else:
            env_home = os.environ.get("GEMINI_CLI_HOME", "").strip()
            self.home = Path(env_home) if env_home else (Path.home() / ".gemini")
        self.tmp_dir = self.home / "tmp"

    def watch_paths(self) -> list[Path]:
        return [self.tmp_dir] if self.tmp_dir.exists() else []

    @staticmethod
    def _read_project_root(project_dir: Path, cache: dict[Path, str | None]) -> str | None:
        if project_dir in cache:
            return cache[project_dir]
        root_file = project_dir / ".project_root"
        resolved: str | None = None
        if root_file.is_file():
            try:
                text = root_file.read_text(encoding="utf-8", errors="ignore").strip()
                if text:
                    resolved = text
            except OSError:
                resolved = None
        cache[project_dir] = resolved
        return resolved

    def _iter_session_files(self) -> list[tuple[Path, Path]]:
        """Yield (project_dir, session_file) for tmp/*/chats/session-*.{jsonl,json}."""
        found: list[tuple[Path, Path]] = []
        try:
            proj_entries = sorted(os.scandir(self.tmp_dir), key=lambda e: e.name)
        except OSError:
            return found
        for proj_entry in proj_entries:
            if not proj_entry.is_dir(follow_symlinks=False):
                continue
            proj_dir = Path(proj_entry.path)
            chats_dir = proj_dir / "chats"
            if not chats_dir.is_dir():
                continue
            try:
                chat_entries = sorted(os.scandir(chats_dir), key=lambda e: e.name)
            except OSError:
                continue
            for ce in chat_entries:
                if not ce.is_file(follow_symlinks=False):
                    continue
                low = ce.name.lower()
                if low.startswith("session-") and (low.endswith(".jsonl") or low.endswith(".json")):
                    found.append((proj_dir, Path(ce.path)))
        return found

    def _process_records(
        self,
        records: list[tuple[int, dict[str, Any]]],
        state: dict[str, Any],
        fallback_session_id: str,
        project_root: str | None,
    ) -> list[UsageEventIn]:
        session_id = str(state.get("session_id") or "") or fallback_session_id
        workspace = state.get("workspace_path") or project_root
        project_hash = state.get("project_hash")
        title = str(state.get("title") or "")
        started_at = state.get("started_at")
        last_active_at = state.get("last_active_at")
        active_model = state.get("active_model")
        turn_index = int(state.get("event_count") or 0)

        events: list[UsageEventIn] = []
        for idx, obj in records:
            typ = str(obj.get("type") or obj.get("role") or "").strip().lower()

            if typ in _META_TYPES:
                meta_sid = obj.get("sessionId") or obj.get("session_id")
                if meta_sid and not state.get("session_id"):
                    session_id = str(meta_sid).strip()
                    state["session_id"] = session_id
                start_raw = obj.get("startTime") or obj.get("start_time")
                if start_raw:
                    s_iso = format_utc(parse_iso_utc(start_raw))
                    if s_iso and (started_at is None or s_iso < started_at):
                        started_at = s_iso
                upd_raw = obj.get("lastUpdated") or obj.get("last_updated")
                if upd_raw:
                    u_iso = format_utc(parse_iso_utc(upd_raw))
                    if u_iso and (last_active_at is None or u_iso > last_active_at):
                        last_active_at = u_iso
                if obj.get("projectHash"):
                    project_hash = str(obj["projectHash"]).strip()
                if not workspace:
                    ws = obj.get("cwd") or obj.get("workspace") or obj.get("projectRoot")
                    if isinstance(ws, str) and ws.strip():
                        workspace = ws.strip()
                if not title and obj.get("summary"):
                    title = clean_title(obj.get("summary"))
                continue

            ts_raw = obj.get("timestamp") or obj.get("createdAt") or obj.get("time")
            ts_iso = format_utc(parse_iso_utc(ts_raw)) if ts_raw is not None else None
            if ts_iso:
                if started_at is None or ts_iso < started_at:
                    started_at = ts_iso
                if last_active_at is None or ts_iso > last_active_at:
                    last_active_at = ts_iso

            if typ in _USER_TYPES:
                if not title:
                    cand = _extract_content_text(obj.get("content") if "content" in obj else obj.get("parts"))
                    if cand:
                        title = cand
                continue

            if typ not in _MODEL_TYPES:
                continue

            tok = obj.get("tokens")
            stats = obj.get("stats")
            tok_dict: dict[str, Any] | None = None
            if isinstance(tok, dict) and tok:
                tok_dict = tok
            elif isinstance(stats, dict) and stats:
                tok_dict = stats
            if not tok_dict:
                continue

            in_u, cached, output_total, reas, tool_t, tot = _compute_gemini_tokens(tok_dict)
            if tot <= 0:
                continue

            model_raw = str(obj.get("model") or obj.get("modelVersion") or obj.get("model_name") or "gemini-unknown").strip()
            msg_id_raw = obj.get("id") or obj.get("messageId") or obj.get("message_id") or obj.get("uuid")
            msg_key = str(msg_id_raw).strip() if msg_id_raw else str(idx)
            latency_raw = (stats.get("latency_ms") if isinstance(stats, dict) else None) or obj.get("latencyMs") or obj.get("latency_ms")
            duration_ms = _to_int(latency_raw) if latency_raw is not None else 0
            tool_names = _extract_tool_names(obj)
            turn_index += 1
            active_model = model_raw
            occurred_at = ts_iso or last_active_at or format_utc(datetime.now(timezone.utc))
            assert occurred_at is not None

            events.append(
                UsageEventIn(
                    event_id=f"gcli:{session_id}:{msg_key}",
                    agent_id=self.adapter_id,
                    task_id=f"gemini-cli:{session_id}",
                    provider="google",
                    model_raw=model_raw,
                    call_category="conversation",
                    turn_index=turn_index,
                    input_uncached=in_u,
                    cache_read=cached,
                    cache_write=0,
                    output_total=output_total,
                    reasoning_tokens=reas,
                    total_tokens=tot,
                    context_tokens=in_u + cached + tool_t,
                    duration_ms=duration_ms if duration_ms > 0 else None,
                    duration_quality="exact" if duration_ms > 0 else "unavailable",
                    status="ok",
                    tool_calls_count=len(tool_names),
                    tool_names=tool_names[:12],
                    occurred_at=occurred_at,
                )
            )

        state["session_id"] = session_id
        state["workspace_path"] = workspace or project_hash
        state["project_hash"] = project_hash
        state["title"] = title
        state["started_at"] = started_at
        state["last_active_at"] = last_active_at
        state["active_model"] = active_model
        state["event_count"] = turn_index
        return events

    @staticmethod
    def _build_task(state: dict[str, Any], events: list[UsageEventIn]) -> TaskUpsert:
        session_id = str(state["session_id"])
        ws = state.get("workspace_path") or state.get("project_hash")
        now_utc = datetime.now(timezone.utc)
        last_ts = state.get("last_active_at") or (events[-1].occurred_at if events else format_utc(now_utc))
        started_ts = state.get("started_at") or (events[0].occurred_at if events else last_ts)
        last_dt = parse_iso_utc(last_ts)
        is_running = (now_utc - last_dt).total_seconds() < 120
        return TaskUpsert(
            task_id=f"gemini-cli:{session_id}",
            agent_id="gemini-cli",
            trigger_source="user",
            title=str(state.get("title") or "") or f"Gemini CLI {session_id[:8]}",
            status="running" if is_running else "completed",
            active_model=state.get("active_model"),
            workspace_path=ws,
            project_name=normalize_project_name(ws),
            started_at=started_ts,
            last_active_at=last_ts,
            ended_at=None if is_running else last_ts,
        )

    def sync(self, db: UsageDatabase, backfill_days: int = 30) -> IngestBatchRequest:
        batch = IngestBatchRequest()
        if not self.tmp_dir.exists():
            return batch

        initial_done = db.get_cursor("gemini-cli:initial_backfill_done") == "1"
        cutoff = 0.0 if (not initial_done or backfill_days >= 365) else cutoff_epoch_seconds(backfill_days)
        proj_root_cache: dict[Path, str | None] = {}

        for proj_dir, f in self._iter_session_files():
            try:
                st = f.stat()
            except OSError:
                continue
            if st.st_size <= 0:
                continue

            rel_key = str(f.relative_to(self.tmp_dir)).replace(chr(92), "/")
            cursor_key = f"gcli:file:{rel_key}"
            cursor = load_file_cursor(db, cursor_key)
            fallback_sid = f.stem.removeprefix("session-")
            project_root = self._read_project_root(proj_dir, proj_root_cache)

            if f.name.lower().endswith(".jsonl"):
                if is_cursor_up_to_date(cursor, st):
                    continue
                if cutoff > 0 and st.st_mtime < cutoff and not has_unread_backlog(cursor, st):
                    continue
                rows, new_cursor = read_incremental_jsonl(f, cursor)
                if new_cursor == cursor and not rows:
                    continue
                rotated = int(new_cursor.get("offset") or 0) < int(cursor.get("offset") or 0) or st.st_size < int(cursor.get("size") or 0)
                state = {} if rotated else dict(cursor)
                events = self._process_records(rows, state, fallback_sid, project_root)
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
                try:
                    raw = json.loads(f.read_text(encoding="utf-8-sig", errors="ignore"))
                except (OSError, json.JSONDecodeError):
                    # Leave cursor unchanged so partial/locked legacy files retry next poll.
                    continue
                if not isinstance(raw, dict):
                    continue
                messages = raw.get("messages")
                msg_list = messages if isinstance(messages, list) else []
                state = {
                    "session_id": str(raw.get("sessionId") or raw.get("session_id") or "").strip() or fallback_sid,
                    "workspace_path": project_root or raw.get("cwd") or raw.get("workspace") or raw.get("projectHash"),
                    "project_hash": str(raw.get("projectHash")).strip() if raw.get("projectHash") else None,
                    "title": clean_title(raw.get("summary") or raw.get("title")),
                    "started_at": format_utc(parse_iso_utc(raw.get("startTime"))) if raw.get("startTime") else None,
                    "last_active_at": format_utc(parse_iso_utc(raw.get("lastUpdated"))) if raw.get("lastUpdated") else None,
                }
                records = [(idx, m) for idx, m in enumerate(msg_list, start=1) if isinstance(m, dict)]
                events = self._process_records(records, state, fallback_sid, project_root)
                batch.cursors[cursor_key] = json.dumps(
                    {"sig": sig, "size": st.st_size, "mtime_ns": st.st_mtime_ns},
                    ensure_ascii=False,
                )
                if events:
                    batch.events.extend(events)
                    batch.tasks.append(self._build_task(state, events))

        if not initial_done:
            batch.cursors["gemini-cli:initial_backfill_done"] = "1"

        if batch.tasks or batch.events:
            latest_seen = max((t.last_active_at for t in batch.tasks if t.last_active_at), default=None)
            any_running = any(t.status == "running" for t in batch.tasks)
            batch.agents.append(
                AgentUpsert(
                    agent_id=self.adapter_id,
                    display_name="Gemini CLI",
                    platform="google",
                    status="running" if any_running else "idle",
                    last_seen_at=latest_seen or format_utc(datetime.now(timezone.utc)),
                )
            )
        return batch
