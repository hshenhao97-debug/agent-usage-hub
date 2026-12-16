"""Claude Code local adapter: ~/.claude/projects/**/*.jsonl with requestId streaming deduplication."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from ..config import format_utc, normalize_project_name, parse_iso_utc
from ..db import UsageDatabase
from ..models import AgentUpsert, IngestBatchRequest, TaskUpsert, UsageEventIn
from .base import BaseAdapter, clean_title, cutoff_epoch_seconds

_WIN_DRIVE_PREFIX_RE = re.compile(r"^([A-Za-z])--(.*)$")
_COMMON_CONTAINER_DIRS = {
    "users",
    "home",
    "desktop",
    "documents",
    "projects",
    "work",
    "workspace",
    "repos",
    "src",
    "code",
    "dev",
    "apps",
    "桌面",
}


def decode_claude_project_dir(encoded: str) -> str:
    """Decode ~/.claude/projects/<encoded-dir> cross-platform without shredding hyphenated project names."""
    raw = str(encoded or "").strip()
    if not raw:
        return ""
    m = _WIN_DRIVE_PREFIX_RE.match(raw)
    if m:
        drive = m.group(1).upper()
        rest = m.group(2)
        sep = "\\"
        cur = Path(f"{drive}:\\")
        prefix_str = f"{drive}:\\"
        should_probe_disk = os.name == "nt"
    elif raw.startswith("-"):
        rest = raw[1:]
        sep = "/"
        cur = Path("/")
        prefix_str = "/"
        should_probe_disk = os.name != "nt"
    else:
        return raw

    parts = [p for p in rest.split("-") if p != ""]
    if not parts:
        return prefix_str

    # 1. Greedy longest-existing-directory match on matching host OS whenever local paths still exist
    resolved: list[str] = []
    idx = 0
    probe_cur = cur
    while should_probe_disk and idx < len(parts):
        matched_end = None
        if probe_cur.exists():
            for end in range(len(parts), idx, -1):
                cand = "-".join(parts[idx:end])
                try:
                    if (probe_cur / cand).exists():
                        matched_end = end
                        probe_cur = probe_cur / cand
                        resolved.append(cand)
                        break
                except OSError:
                    continue
        if matched_end is None:
            break
        idx = matched_end

    if idx >= len(parts):
        return prefix_str + sep.join(resolved)

    # 2. Ambiguity-safe fallback for non-existent / cross-OS paths: preserve common root containers
    # and keep the remaining tail joined with '-' (e.g. -Users-alice-agent-usage-hub -> /Users/alice/agent-usage-hub)
    tail = parts[idx:]
    if not resolved and len(tail) >= 3 and tail[0].lower() in ("users", "home"):
        resolved.append(tail[0])
        resolved.append(tail[1])
        tail = tail[2:]
    elif len(resolved) == 1 and resolved[0].lower() in ("users", "home") and len(tail) >= 2:
        resolved.append(tail[0])
        tail = tail[1:]

    if len(resolved) >= 2 or not resolved:
        while len(tail) > 1 and tail[0].lower() in _COMMON_CONTAINER_DIRS:
            resolved.append(tail[0])
            tail = tail[1:]

    if tail:
        resolved.append("-".join(tail))
    return prefix_str + sep.join(resolved)


def _extract_user_text(msg: Any) -> str:
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return clean_title(content)
    if isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text":
                t = clean_title(blk.get("text"))
                if t:
                    return t
            elif isinstance(blk, str):
                t = clean_title(blk)
                if t:
                    return t
    return ""


class ClaudeAdapter(BaseAdapter):
    adapter_id = "claude"

    def __init__(self, claude_dir: Path | None = None):
        self.claude_dir = claude_dir or (Path.home() / ".claude")
        self.projects_dir = self.claude_dir / "projects"

    def watch_paths(self) -> list[Path]:
        return [self.projects_dir] if self.projects_dir.exists() else []

    def _parse_file(self, path: Path) -> tuple[TaskUpsert | None, list[UsageEventIn], bool]:
        """Parse one session jsonl. Third return value is read_ok: False on OSError
        so the caller never advances the file cursor over unread content."""
        is_sub_file = "subagents" in path.parts
        session_id = ""
        sub_agent_id = None
        cwd = None
        custom_title = ""
        ai_title = ""
        first_user_title = ""
        first_ts: str | None = None
        last_ts: str | None = None

        # Deduplicate streaming assistant chunks per requestId / message.id
        req_records: dict[str, dict[str, Any]] = {}
        req_order: list[str] = []

        try:
            with path.open("r", encoding="utf-8", errors="ignore") as fh:
                for line_no, raw in enumerate(fh, start=1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue

                    if not session_id and obj.get("sessionId"):
                        session_id = str(obj["sessionId"])
                    if is_sub_file and not sub_agent_id and obj.get("agentId"):
                        sub_agent_id = str(obj["agentId"])
                    if not cwd and obj.get("cwd"):
                        cwd = str(obj["cwd"])

                    ts_raw = obj.get("timestamp")
                    ts_iso = format_utc(parse_iso_utc(ts_raw)) if ts_raw else None
                    if ts_iso:
                        if first_ts is None or ts_iso < first_ts:
                            first_ts = ts_iso
                        if last_ts is None or ts_iso > last_ts:
                            last_ts = ts_iso

                    typ = obj.get("type")
                    if typ == "custom-title":
                        ct = clean_title(obj.get("customTitle"))
                        if ct:
                            custom_title = ct
                    elif typ == "ai-title":
                        at = clean_title(obj.get("aiTitle"))
                        if at:
                            ai_title = at
                    elif typ == "user" and not first_user_title:
                        ut = _extract_user_text(obj.get("message"))
                        if ut:
                            first_user_title = ut
                    elif typ == "assistant":
                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
                        model_raw = str(msg.get("model") or "").strip()
                        if not model_raw or model_raw == "<synthetic>":
                            continue
                        usage = msg.get("usage")
                        if not isinstance(usage, dict):
                            continue

                        in_u = max(0, int(usage.get("input_tokens") or 0))
                        cr = max(0, int(usage.get("cache_read_input_tokens") or 0))
                        cw = max(0, int(usage.get("cache_creation_input_tokens") or 0))
                        out_t = max(0, int(usage.get("output_tokens") or 0))
                        if in_u + cr + cw + out_t <= 0:
                            continue

                        rid = str(obj.get("requestId") or msg.get("id") or obj.get("uuid") or f"{path.stem}:{line_no}")

                        # Extract tool_use names and thinking presence from content blocks
                        tool_names: list[str] = []
                        has_thinking = False
                        content = msg.get("content")
                        if isinstance(content, list):
                            for blk in content:
                                if not isinstance(blk, dict):
                                    continue
                                bt = blk.get("type")
                                if bt == "tool_use" and blk.get("name"):
                                    tool_names.append(str(blk["name"]))
                                elif bt == "thinking":
                                    has_thinking = True

                        stop_reason = msg.get("stop_reason")
                        is_side = bool(obj.get("isSidechain")) or is_sub_file

                        existing = req_records.get(rid)
                        if existing is None:
                            req_order.append(rid)
                            req_records[rid] = {
                                "rid": rid,
                                "model_raw": model_raw,
                                "input_uncached": in_u,
                                "cache_read": cr,
                                "cache_write": cw,
                                "output_total": out_t,
                                "occurred_at": ts_iso or last_ts or format_utc(datetime.now(timezone.utc)),
                                "stop_reason": str(stop_reason) if stop_reason else None,
                                "tool_names": list(tool_names),
                                "has_thinking": has_thinking,
                                "is_sidechain": is_side,
                            }
                        else:
                            # Keep final / largest output_tokens chunk and accumulate tool calls across blocks
                            if out_t >= existing["output_total"]:
                                existing["input_uncached"] = max(existing["input_uncached"], in_u)
                                existing["cache_read"] = max(existing["cache_read"], cr)
                                existing["cache_write"] = max(existing["cache_write"], cw)
                                existing["output_total"] = out_t
                            if stop_reason:
                                existing["stop_reason"] = str(stop_reason)
                            if ts_iso and ts_iso > existing["occurred_at"]:
                                existing["occurred_at"] = ts_iso
                            if tool_names:
                                existing["tool_names"].extend(tool_names)
                            if has_thinking:
                                existing["has_thinking"] = True
        except OSError:
            return None, [], False

        if not req_records:
            return None, [], True

        if not session_id:
            session_id = path.stem

        if is_sub_file:
            sid_clean = sub_agent_id or path.stem.replace("agent-", "")
            task_id = f"claude:{session_id}:sub:{sid_clean}"
            parent_task_id = f"claude:{session_id}"
            title = custom_title or ai_title or first_user_title or f"Subagent {sid_clean[:8]}"
            trigger = "subagent"
            category = "subagent"
        else:
            task_id = f"claude:{session_id}"
            parent_task_id = None
            title = custom_title or ai_title or first_user_title or f"Claude {session_id[:8]}"
            trigger = "user"
            category = "conversation"

        # Derive workspace/project fallback from ~/.claude/projects/<encoded-dir>
        workspace = cwd
        if not workspace:
            try:
                rel_top = path.relative_to(self.projects_dir).parts[0]
                if rel_top:
                    workspace = decode_claude_project_dir(rel_top)
            except Exception:
                workspace = None

        now_utc = datetime.now(timezone.utc)
        last_dt = parse_iso_utc(last_ts) if last_ts else now_utc
        is_running = (now_utc - last_dt).total_seconds() < 120
        status = "running" if is_running else "completed"

        events: list[UsageEventIn] = []
        last_model = None
        for idx, rid in enumerate(req_order, start=1):
            rec = req_records[rid]
            last_model = rec["model_raw"]
            in_u = rec["input_uncached"]
            cr = rec["cache_read"]
            cw = rec["cache_write"]
            out_t = rec["output_total"]
            tot = in_u + cr + cw + out_t
            events.append(
                UsageEventIn(
                    event_id=f"claude:{rid}",
                    agent_id="claude",
                    sub_agent_id=sub_agent_id if is_sub_file else None,
                    sub_agent_name=f"Subagent {sub_agent_id[:6]}" if (is_sub_file and sub_agent_id) else None,
                    task_id=task_id,
                    account_id=None,
                    provider="anthropic",
                    model_raw=rec["model_raw"],
                    call_category="subagent" if rec["is_sidechain"] else category,
                    turn_index=idx,
                    input_uncached=in_u,
                    cache_read=cr,
                    cache_write=cw,
                    output_total=out_t,
                    reasoning_tokens=0,
                    total_tokens=tot,
                    context_tokens=in_u + cr + cw,
                    status="ok",
                    stop_reason=rec["stop_reason"],
                    tool_calls_count=len(rec["tool_names"]),
                    tool_names=rec["tool_names"][:12],
                    occurred_at=rec["occurred_at"],
                )
            )

        task = TaskUpsert(
            task_id=task_id,
            agent_id="claude",
            sub_agent_id=sub_agent_id if is_sub_file else None,
            sub_agent_name=f"Subagent {sub_agent_id[:6]}" if (is_sub_file and sub_agent_id) else None,
            trigger_source=trigger,
            parent_task_id=parent_task_id,
            title=title,
            status=status,
            active_model=last_model,
            workspace_path=workspace,
            project_name=normalize_project_name(workspace),
            started_at=first_ts or events[0].occurred_at,
            last_active_at=last_ts or events[-1].occurred_at,
            ended_at=None if is_running else (last_ts or events[-1].occurred_at),
        )
        return task, events, True

    def sync(self, db: UsageDatabase, backfill_days: int = 30) -> IngestBatchRequest:
        batch = IngestBatchRequest()
        if not self.projects_dir.exists():
            return batch

        initial_done = db.get_cursor("claude:initial_backfill_done") == "1"
        cutoff = 0.0 if (not initial_done or backfill_days >= 365) else cutoff_epoch_seconds(backfill_days)
        existing_cursors = db.get_cursors_by_prefix("claude:file:")
        cursor_updates: dict[str, str] = {}

        latest_seen: str | None = None
        any_running = False

        for f in sorted(self.projects_dir.rglob("*.jsonl")):
            try:
                st = f.stat()
            except OSError:
                continue
            if st.st_size <= 0:
                continue
            if cutoff > 0 and st.st_mtime < cutoff:
                continue

            rel_key = f"claude:file:{str(f.relative_to(self.projects_dir)).replace(chr(92), '/')}"
            sig = f"{st.st_size}:{st.st_mtime_ns}"
            if existing_cursors.get(rel_key) == sig:
                continue

            task, events, read_ok = self._parse_file(f)
            if not read_ok:
                # Read failure: do NOT advance the file cursor; the unchanged
                # size:mtime signature guarantees a retry on the next poll.
                # rglob keeps full depth (incl. 6-level subagent trees) so no
                # session file is ever skipped by the walk itself.
                continue
            cursor_updates[rel_key] = sig
            if task:
                batch.tasks.append(task)
                if task.status == "running":
                    any_running = True
                if task.last_active_at and (latest_seen is None or task.last_active_at > latest_seen):
                    latest_seen = task.last_active_at
            if events:
                batch.events.extend(events)

        if cursor_updates:
            batch.cursors.update(cursor_updates)
        if not initial_done:
            batch.cursors["claude:initial_backfill_done"] = "1"

        if batch.tasks or batch.events:
            batch.agents.append(
                AgentUpsert(
                    agent_id="claude",
                    display_name="Claude Code",
                    platform="claude",
                    status="running" if any_running else "idle",
                    last_seen_at=latest_seen or format_utc(datetime.now(timezone.utc)),
                )
            )
        return batch
