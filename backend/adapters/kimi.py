"""Kimi dual-channel adapter: Kimi Work (daimon-storage shareDir) + Kimi Code (~/.kimi-code)."""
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
    read_incremental_jsonl,
)


def resolve_kimi_work_home() -> Path:
    override = os.environ.get("KIMI_WORK_HOME", "").strip()
    if override:
        return Path(override)
    appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    storage_cfg = appdata / "kimi-desktop" / "daimon-storage.json"
    share_dir = ""
    if storage_cfg.is_file():
        try:
            parsed = json.loads(storage_cfg.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict) and parsed.get("shareDir"):
                share_dir = str(parsed["shareDir"]).strip()
        except Exception:
            pass
    base = Path(share_dir) if share_dir else (appdata / "kimi-desktop" / "daimon-share")
    return base / "daimon" / "runtime" / "kimi-code" / "home"


class KimiAdapter(BaseAdapter):
    adapter_id = "kimi"

    def __init__(self, kimi_work_home: Path | None = None, kimi_code_home: Path | None = None):
        self.work_home = kimi_work_home or resolve_kimi_work_home()
        env_kc = os.environ.get("KIMI_CODE_HOME", "").strip()
        self.code_home = kimi_code_home or (Path(env_kc) if env_kc else (Path.home() / ".kimi-code"))
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        self.desktop_meta_dir = appdata / "kimi-desktop" / "kimi-agent"
        self._desktop_meta_sig: tuple[int, ...] | None = None
        self._desktop_meta_cache: tuple[dict[str, str], dict[str, str]] = ({}, {})

    def watch_paths(self) -> list[Path]:
        paths = []
        for root in (self.work_home / "sessions", self.code_home / "sessions"):
            if root.exists():
                paths.append(root)
        return paths

    def _load_desktop_meta(self) -> tuple[dict[str, str], dict[str, str]]:
        sig_parts: list[int] = []
        for fname in ("conversation-titles.json", "conversation-statuses.json"):
            fp = self.desktop_meta_dir / fname
            try:
                st = fp.stat()
                sig_parts.extend((int(st.st_size), int(st.st_mtime_ns)))
            except OSError:
                sig_parts.extend((0, 0))
        sig = tuple(sig_parts)
        if sig == self._desktop_meta_sig:
            return self._desktop_meta_cache
        titles: dict[str, str] = {}
        statuses: dict[str, str] = {}
        for fname, target in (("conversation-titles.json", titles), ("conversation-statuses.json", statuses)):
            fp = self.desktop_meta_dir / fname
            if not fp.is_file():
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict):
                    for k, v in data.items():
                        if isinstance(v, str):
                            # Keys look like "agent:main:main:conversation:<uuid>" -> index both full key & suffix
                            target[str(k)] = v
                            if ":" in str(k):
                                target[str(k).rsplit(":", 1)[-1]] = v
            except Exception:
                pass
        self._desktop_meta_sig = sig
        self._desktop_meta_cache = (titles, statuses)
        return titles, statuses

    def _sync_channel(
        self,
        agent_id: str,
        display_name: str,
        sessions_root: Path,
        desktop_titles: dict[str, str],
        desktop_statuses: dict[str, str],
        db: UsageDatabase,
        existing_cursors: dict[str, str],
        updated_cursors: dict[str, str],
        cutoff_ts: float,
        batch: IngestBatchRequest,
    ) -> None:
        if not sessions_root.exists():
            return

        candidates_with_mtime: list[tuple[float, Path]] = []
        cursor_cache: dict[str, dict[str, Any]] = {}

        def _iter_wire_files(root: Path):
            """Depth-bounded scandir for Kimi wire.jsonl (avoids walking thousands of artifact/context files)."""
            try:
                lvl1 = list(os.scandir(root))
            except OSError:
                return
            for e1 in lvl1:
                if not e1.is_dir(follow_symlinks=False):
                    continue
                p1 = Path(e1.path)
                w1 = p1 / "wire.jsonl"
                if w1.is_file():
                    yield w1
                ag1 = p1 / "agents"
                if ag1.is_dir():
                    try:
                        for sub in os.scandir(ag1):
                            if sub.is_dir(follow_symlinks=False):
                                wa = Path(sub.path) / "wire.jsonl"
                                if wa.is_file():
                                    yield wa
                    except OSError:
                        pass
                try:
                    for e2 in os.scandir(p1):
                        if not e2.is_dir(follow_symlinks=False) or e2.name in ("agents", "context", "uploads", "outputs", "artifacts"):
                            continue
                        p2 = Path(e2.path)
                        w2 = p2 / "wire.jsonl"
                        if w2.is_file():
                            yield w2
                        ag2 = p2 / "agents"
                        if ag2.is_dir():
                            try:
                                for sub2 in os.scandir(ag2):
                                    if sub2.is_dir(follow_symlinks=False):
                                        wa2 = Path(sub2.path) / "wire.jsonl"
                                        if wa2.is_file():
                                            yield wa2
                            except OSError:
                                pass
                except OSError:
                    pass

        for p in _iter_wire_files(sessions_root):
            try:
                st_p = p.stat()
            except OSError:
                continue
            ckey_p = f"kimi:file:{str(p).lower()}"
            cur_p: dict[str, Any] = {}
            if ckey_p in existing_cursors:
                try:
                    cur_p = json.loads(existing_cursors[ckey_p])
                except Exception:
                    cur_p = {}
            cursor_cache[ckey_p] = cur_p
            if st_p.st_mtime >= cutoff_ts or has_unread_backlog(cur_p, st_p):
                candidates_with_mtime.append((st_p.st_mtime, p))
        candidates_with_mtime.sort(key=lambda item: item[0])
        candidates = [p for _, p in candidates_with_mtime]

        any_running = False
        latest_seen: str | None = None

        for wire_path in candidates:
            ckey = f"kimi:file:{str(wire_path).lower()}"
            cur = cursor_cache.get(ckey, {})
            try:
                st = wire_path.stat()
            except OSError:
                continue
            if is_cursor_up_to_date(cur, st):
                continue

            # Locate session state.json (typically ../../state.json from agents/main/wire.jsonl)
            session_dir = wire_path.parents[2] if len(wire_path.parents) >= 3 else wire_path.parent
            sub_role = wire_path.parent.name  # usually "main" or subagent name
            state_json: dict[str, Any] = {}
            state_file = session_dir / "state.json"
            if state_file.is_file():
                try:
                    state_json = json.loads(state_file.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    state_json = {}

            session_id = str(state_json.get("id") or session_dir.name)
            custom = state_json.get("custom") if isinstance(state_json.get("custom"), dict) else {}
            conv_key = str(custom.get("conversationKey") or custom.get("stableSessionKey") or session_id)
            cwd = str(custom.get("workspacePath") or state_json.get("cwd") or "") or None

            state = dict(cur.get("state") or {})
            cur_model = str(state.get("model") or "kimi-for-coding")
            cur_provider = str(state.get("provider") or "moonshot")
            cur_effort = state.get("effort")
            last_req_ms: int | None = state.get("last_req_ms")
            turn_index = int(state.get("turn_index") or 0)
            running = bool(state.get("running", False))
            pending_tools: list[str] = list(state.get("pending_tools") or [])
            started_at: str | None = state.get("started_at")
            last_active_at: str | None = state.get("last_active_at")
            first_title: str = str(state.get("title") or "")
            last_ctx_tokens: int | None = state.get("last_ctx_tokens")

            had_events = False
            any_progress = False
            new_cur = cur

            for _chunk in range(100):
                prev_off = int(cur.get("offset") or 0)
                rows, new_cur = read_incremental_jsonl(wire_path, cur)
                new_off = int(new_cur.get("offset") or 0)
                if new_off > prev_off or new_cur.get("eof") != cur.get("eof"):
                    any_progress = True
                if not rows:
                    cur = new_cur
                    if new_cur.get("eof") or new_off <= prev_off:
                        break
                    continue

                for line_no, obj in rows:
                    rtype = str(obj.get("type") or "")
                    t_raw = obj.get("time") or obj.get("created_at")
                    ts_dt = parse_iso_utc(t_raw) if t_raw else datetime.now(timezone.utc)
                    ts_s = format_utc(ts_dt)
                    if started_at is None or (ts_s and ts_s < started_at):
                        started_at = ts_s
                    if last_active_at is None or (ts_s and ts_s > last_active_at):
                        last_active_at = ts_s

                    if rtype == "profile.bind":
                        if obj.get("modelAlias"):
                            cur_model = str(obj["modelAlias"])
                        if obj.get("thinkingEffort"):
                            cur_effort = str(obj["thinkingEffort"])
                    elif rtype == "agent.turn.started":
                        running = True
                        turn_index += 1
                    elif rtype in ("agent.turn.ended", "turn.ended", "prompt.completed"):
                        running = False
                    elif rtype == "turn.prompt" and not first_title:
                        inp = obj.get("input")
                        if isinstance(inp, list):
                            txt = " ".join(str(x.get("text") or "") for x in inp if isinstance(x, dict))
                        else:
                            txt = str(inp or "")
                        cleaned = clean_title(txt)
                        if cleaned:
                            first_title = cleaned
                    elif rtype == "llm.request":
                        if obj.get("modelAlias") or obj.get("model"):
                            cur_model = str(obj.get("modelAlias") or obj.get("model"))
                        if obj.get("thinkingEffort"):
                            cur_effort = str(obj["thinkingEffort"])
                        # Kimi wire.jsonl sets provider="openai" for OpenAI-compatible wire protocol; keep moonshot for Kimi models
                        raw_prov = str(obj.get("provider") or "moonshot").lower()
                        cur_provider = "moonshot" if ("kimi" in cur_model.lower() or "k3" in cur_model.lower() or "k2" in cur_model.lower()) else raw_prov
                        if isinstance(t_raw, (int, float)):
                            last_req_ms = int(t_raw)
                    elif rtype == "agent.message.appended":
                        msg_wrap = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                        inner = msg_wrap.get("message") if isinstance(msg_wrap.get("message"), dict) else {}
                        tcalls = inner.get("toolCalls")
                        if isinstance(tcalls, list):
                            for tc in tcalls:
                                if isinstance(tc, dict):
                                    fn = tc.get("name") or (tc.get("function") or {}).get("name")
                                    if fn:
                                        pending_tools.append(str(fn))
                    elif rtype == "token_counting.measured":
                        if obj.get("tokens"):
                            last_ctx_tokens = int(obj["tokens"])
                    elif rtype == "usage.record":
                        u = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                        in_u = int(u.get("inputOther") or 0)
                        cr = int(u.get("inputCacheRead") or 0)
                        cw = int(u.get("inputCacheCreation") or 0)
                        out_t = int(u.get("output") or 0)
                        tot = in_u + cr + cw + out_t
                        if tot <= 0:
                            continue

                        m_raw = str(obj.get("model") or cur_model)
                        dur_ms = None
                        dur_q = "unavailable"
                        if last_req_ms is not None and isinstance(t_raw, (int, float)):
                            diff = int(t_raw) - last_req_ms
                            if 20 <= diff <= 600_000:
                                dur_ms = diff
                                dur_q = "exact"
                        last_req_ms = None

                        ev_agent_sub = str(obj.get("agentId") or sub_role or "main")
                        call_cat = "subagent" if ev_agent_sub != "main" else "conversation"
                        ev_id = f"{agent_id}:{session_id}:{ev_agent_sub}:{line_no}:{t_raw or ''}"

                        batch.events.append(
                            UsageEventIn(
                                event_id=ev_id,
                                agent_id=agent_id,
                                sub_agent_id=ev_agent_sub if ev_agent_sub != "main" else None,
                                sub_agent_name=ev_agent_sub if ev_agent_sub != "main" else None,
                                task_id=f"{agent_id}:{session_id}",
                                account_id=None,
                                provider=cur_provider,
                                model_raw=m_raw,
                                call_category=call_cat,
                                thinking_effort=cur_effort,
                                turn_index=turn_index or None,
                                input_uncached=in_u,
                                cache_read=cr,
                                cache_write=cw,
                                output_total=out_t,
                                reasoning_tokens=0,
                                total_tokens=tot,
                                context_tokens=last_ctx_tokens or (in_u + cr + cw),
                                context_window=None,
                                duration_ms=dur_ms,
                                duration_quality=dur_q,
                                status="ok",
                                stop_reason="tool_use" if pending_tools else "stop",
                                tool_calls_count=len(pending_tools),
                                tool_names=pending_tools[:20],
                                occurred_at=ts_s or format_utc(datetime.now(timezone.utc)),
                            )
                        )
                        pending_tools = []
                        had_events = True

                cur = new_cur
                if new_cur.get("eof") or new_off <= prev_off:
                    break

            if not any_progress and not had_events:
                continue

            # Cursor invariant (AUH-V200-W1B): read_incremental_jsonl returns the
            # ORIGINAL cursor on OSError, so a failed read yields no progress and
            # lands in the guard above — the file cursor is never advanced over
            # unread tail bytes. The depth-bounded scandir walk (5 levels incl.
            # agents/ subtrees) keeps zero-miss collection unchanged.

            if had_events:
                # Resolve desktop title if available
                d_title = (
                    desktop_titles.get(conv_key)
                    or desktop_titles.get(session_id)
                    or desktop_titles.get(session_id.replace("conv-", ""))
                    or first_title
                )
                d_status = desktop_statuses.get(conv_key) or desktop_statuses.get(session_id)
                eff_status = "running" if (running or d_status == "running") else "completed"
                batch.tasks.append(
                    TaskUpsert(
                        task_id=f"{agent_id}:{session_id}",
                        agent_id=agent_id,
                        trigger_source="user",
                        title=d_title,
                        status=eff_status,
                        active_model=cur_model,
                        workspace_path=cwd,
                        project_name=normalize_project_name(cwd),
                        started_at=started_at,
                        last_active_at=last_active_at,
                        ended_at=None if eff_status == "running" else last_active_at,
                    )
                )
                if eff_status == "running":
                    any_running = True
                if last_active_at and (latest_seen is None or last_active_at > latest_seen):
                    latest_seen = last_active_at

            new_cur["state"] = {
                "model": cur_model,
                "provider": cur_provider,
                "effort": cur_effort,
                "last_req_ms": last_req_ms,
                "turn_index": turn_index,
                "running": running,
                "pending_tools": pending_tools[-10:],
                "started_at": started_at,
                "last_active_at": last_active_at,
                "title": first_title,
                "last_ctx_tokens": last_ctx_tokens,
            }
            updated_cursors[ckey] = json.dumps(new_cur, ensure_ascii=False)

        if latest_seen:
            batch.agents.append(
                AgentUpsert(
                    agent_id=agent_id,
                    display_name=display_name,
                    platform="kimi",
                    status="running" if any_running else "idle",
                    last_seen_at=latest_seen,
                )
            )

    def sync(self, db: UsageDatabase, backfill_days: int = 30) -> IngestBatchRequest:
        batch = IngestBatchRequest()
        cutoff_ts = cutoff_epoch_seconds(backfill_days)
        existing_cursors = db.get_cursors_by_prefix("kimi:file:")
        updated_cursors: dict[str, str] = {}
        desktop_titles, desktop_statuses = self._load_desktop_meta()

        self._sync_channel(
            "kimi-work",
            "Kimi Work",
            self.work_home / "sessions",
            desktop_titles,
            desktop_statuses,
            db,
            existing_cursors,
            updated_cursors,
            cutoff_ts,
            batch,
        )
        self._sync_channel(
            "kimi-code",
            "Kimi Code",
            self.code_home / "sessions",
            desktop_titles,
            desktop_statuses,
            db,
            existing_cursors,
            updated_cursors,
            cutoff_ts,
            batch,
        )

        if updated_cursors:
            batch.cursors.update(updated_cursors)
        return batch
