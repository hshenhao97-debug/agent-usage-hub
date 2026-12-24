"""Antigravity adapter: brain/*/.system_generated/logs/transcript.jsonl + conversation_summaries.db + annotations."""
from __future__ import annotations

from collections import defaultdict
import json
import re
import sqlite3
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
from ._sqlite_guard import read_sqlite_snapshot, sqlite_file_signature

_ANN_TITLE_RE = re.compile(r'title:\s*"((?:[^"\\]|\\.)*)"')
_UUID_BYTES_RE = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def infer_antigravity_provider(model_name: str) -> str:
    """Infer upstream model provider for Antigravity built-in models (Gemini / Claude / GPT)."""
    low = (model_name or "").strip().lower()
    if low.startswith("claude"):
        return "anthropic"
    if low.startswith(("gpt", "o1", "o3", "o4", "codex")):
        return "openai"
    if low.startswith("gemini"):
        return "google"
    return "unknown"


def ag_event_fingerprint(
    occurred_at: str,
    step_part: str | int,
    model_raw: str,
    input_uncached: int,
    cache_read: int,
    output_total: int,
    tool_calls_count: int,
    tool_names: list[str] | str | None,
) -> tuple[str, str, str, int, int, int, str]:
    """Deterministic content fingerprint for detecting Antigravity fork-copied prefix events."""
    if isinstance(tool_names, str):
        tools_json = tool_names
    else:
        tools_json = json.dumps([str(x) for x in (tool_names or [])[:20]], ensure_ascii=False)
    tool_sig = f"{int(tool_calls_count or 0)}:{tools_json}"
    return (
        str(occurred_at or ""),
        str(step_part),
        str(model_raw or ""),
        int(input_uncached or 0),
        int(cache_read or 0),
        int(output_total or 0),
        tool_sig,
    )


def _extract_fork_ancestors_with_status(ag_home: Path) -> tuple[dict[str, set[str]], bool]:
    """Internal: fork ancestors + read-success flag (failure must not poison caches)."""
    db_path = ag_home / "conversation_summaries.db"
    ancestors: dict[str, set[str]] = {}
    if not db_path.is_file():
        return ancestors, True

    def _reader(conn: sqlite3.Connection) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        rows = conn.execute(
            "SELECT conversation_id, parent_conversation_id, raw_summary FROM conversation_summaries"
        ).fetchall()
        known_ids = {str(r["conversation_id"]) for r in rows if r["conversation_id"]}
        for r in rows:
            cid = str(r["conversation_id"] or "")
            parent_cid = str(r["parent_conversation_id"] or "").strip()
            raw = r["raw_summary"]
            if not cid or parent_cid or not raw:
                continue
            if isinstance(raw, memoryview):
                raw = bytes(raw)
            if not isinstance(raw, (bytes, bytearray)):
                continue
            found = {
                m.decode("ascii")
                for m in _UUID_BYTES_RE.findall(raw)
                if m.decode("ascii") != cid and m.decode("ascii") in known_ids
            }
            if found:
                out[cid] = found
        return out

    result, state, _reason = read_sqlite_snapshot(db_path, _reader)
    if state != "stable" or result is None:
        return {}, False
    return result, True


def extract_antigravity_fork_ancestors(ag_home: Path) -> dict[str, set[str]]:
    """Extract fork source conversation IDs from conversation_summaries.db raw_summary (non-subagent forks).

    Public dict-only API (used by db.py cleanup and tests); a failed read yields
    an empty mapping, while the adapter cache path uses the status-aware variant.
    """
    return _extract_fork_ancestors_with_status(ag_home)[0]


class AntigravityAdapter(BaseAdapter):
    adapter_id = "antigravity"

    def __init__(self, ag_home: Path | None = None):
        self.home = ag_home or (Path.home() / ".gemini" / "antigravity")
        self._summaries_sig: tuple[int, int, int, int] | None = None
        self._summaries_cache: dict[str, dict[str, Any]] = {}
        self._fork_cache: dict[str, set[str]] = {}
        self._projects_sig: tuple[tuple[str, int, int], ...] | None = None
        self._projects_cache: dict[str, str] = {}
        self._last_meta_sync_sig: tuple[Any, ...] | None = None
        self._seen_fp_cache: dict[tuple[str, str, str, int, int, int, str], tuple[str, str, str]] | None = None
        self._seen_fp_db_key: tuple[str, int] | None = None

    def _native_projects_dir(self) -> Path:
        return self.home.parent / "config" / "projects"

    def _native_projects_sig(self) -> tuple[tuple[str, int, int], ...]:
        pdir = self._native_projects_dir()
        if not pdir.is_dir():
            return ()
        sig: list[tuple[str, int, int]] = []
        try:
            for fp in sorted(pdir.glob("*.json")):
                try:
                    st = fp.stat()
                    sig.append((fp.name, int(st.st_size), int(st.st_mtime_ns)))
                except OSError:
                    continue
        except OSError:
            return ()
        return tuple(sig)

    def _load_native_projects(self) -> tuple[dict[str, str], tuple[tuple[str, int, int], ...]]:
        sig = self._native_projects_sig()
        if sig == self._projects_sig:
            return self._projects_cache, sig
        pdir = self._native_projects_dir()
        mapping: dict[str, str] = {}
        if pdir.is_dir():
            for fp in pdir.glob("*.json"):
                try:
                    raw = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    continue
                if not isinstance(raw, dict):
                    continue
                pid = str(raw.get("id") or raw.get("projectId") or fp.stem).strip()
                name = str(raw.get("name") or "").strip()
                if pid and name:
                    mapping[pid] = name
        self._projects_cache = mapping
        self._projects_sig = sig
        return mapping, sig

    @staticmethod
    def resolve_antigravity_project_name(
        project_id: str | None,
        workspace_path: str | None,
        native_projects: dict[str, str],
    ) -> str:
        """Priority: Antigravity native sidebar project folder > non-desktop workspace > 桌面工作区."""
        pid = str(project_id or "").strip()
        nat_proj = native_projects.get(pid, "").strip() if pid else ""
        desktop_names = {"desktop", "桌面", "桌面工作区", "未归类工作区", "outside-of-project"}
        cwd_proj = normalize_project_name(workspace_path)
        if nat_proj and nat_proj.lower() not in desktop_names:
            return nat_proj
        if cwd_proj not in ("桌面工作区", "未归类工作区"):
            return cwd_proj
        if nat_proj and nat_proj.lower() in ("desktop", "桌面", "桌面工作区"):
            return "桌面工作区"
        return cwd_proj

    def sync_conversation_metadata(
        self,
        db: UsageDatabase,
        summaries: dict[str, dict[str, Any]] | None = None,
        native_projects: dict[str, str] | None = None,
    ) -> int:
        """Reconcile existing Antigravity tasks' title & native project_name even when transcript.jsonl is at EOF."""
        if summaries is None:
            summaries, ok = self._load_summaries()
            if not ok:
                return 0
        if native_projects is None:
            native_projects, _ = self._load_native_projects()
        if not summaries and not native_projects:
            return 0
        updated = 0
        with db.write_conn() as conn:
            rows = conn.execute(
                "SELECT task_id, title, workspace_path, project_name FROM tasks WHERE agent_id = 'antigravity'"
            ).fetchall()
            updates: list[tuple[str, str, str]] = []
            for r in rows:
                full_tid = str(r["task_id"])
                conv_id = full_tid.split(":", 1)[1] if ":" in full_tid else full_tid
                summ = summaries.get(conv_id)
                if not summ:
                    continue
                cur_title = str(r["title"] or "").strip()
                cur_proj = str(r["project_name"] or "").strip()
                ann_title = self._read_annotation_title(conv_id)
                summ_title = clean_title(summ.get("title")) if summ.get("title") else ""
                new_title = ann_title or summ_title or cur_title
                ws = r["workspace_path"] or self._extract_workspace(summ.get("workspace_uris"))
                new_proj = self.resolve_antigravity_project_name(summ.get("project_id"), ws, native_projects)
                eff_proj = new_proj if new_proj != "未归类工作区" else (cur_proj or "未归类工作区")
                eff_title = new_title if new_title else cur_title
                if eff_title != cur_title or eff_proj != cur_proj:
                    updates.append((eff_title, eff_proj, full_tid))
            if updates:
                conn.executemany("UPDATE tasks SET title = ?, project_name = ? WHERE task_id = ?", updates)
                updated = len(updates)
        if updated > 0:
            db.bump_data_version(touched_dates=set(), task_changed=True)
        return updated

    def _summaries_db_sig(self) -> tuple[int, int, int, int]:
        # Dirty marker only: normal WAL appends change the signature but are
        # never an instability verdict (the snapshot guard handles reads).
        return sqlite_file_signature(self.home / "conversation_summaries.db")

    def watch_paths(self) -> list[Path]:
        paths = []
        brain = self.home / "brain"
        if brain.exists():
            paths.append(brain)
        return paths

    def _load_summaries(self) -> tuple[dict[str, dict[str, Any]], bool]:
        db_path = self.home / "conversation_summaries.db"
        if not db_path.is_file():
            return {}, True

        def _reader(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            rows = conn.execute(
                """
                SELECT conversation_id, title, preview, status, workspace_uris,
                       project_id, parent_conversation_id, not_fully_idle, last_modified_time
                FROM conversation_summaries
                """
            ).fetchall()
            for r in rows:
                out[str(r["conversation_id"])] = dict(r)
            return out

        result, state, _reason = read_sqlite_snapshot(db_path, _reader)
        if state != "stable" or result is None:
            return {}, False
        return result, True

    def _read_annotation_title(self, conv_id: str) -> str:
        fp = self.home / "annotations" / f"{conv_id}.pbtxt"
        if not fp.is_file():
            return ""
        try:
            txt = fp.read_text(encoding="utf-8", errors="ignore")[:2048]
            m = _ANN_TITLE_RE.search(txt)
            if m:
                raw = m.group(1)
                # Decode protobuf text-format octal byte escapes (\345\244\232) without corrupting already-UTF8 Chinese text
                if re.search(r"\\[0-7]{3}", raw):
                    buf = bytearray()
                    i = 0
                    while i < len(raw):
                        if raw[i] == "\\" and i + 3 < len(raw) and all(c in "01234567" for c in raw[i + 1 : i + 4]):
                            buf.append(int(raw[i + 1 : i + 4], 8))
                            i += 4
                        elif raw[i] == "\\" and i + 1 < len(raw):
                            nxt = raw[i + 1]
                            buf.extend({"n": b"\n", "t": b"\t", '"': b'"', "\\": b"\\"}.get(nxt, nxt.encode("utf-8")))
                            i += 2
                        else:
                            buf.extend(raw[i].encode("utf-8"))
                            i += 1
                    return buf.decode("utf-8", errors="replace").strip()
                return raw.replace('\\"', '"').replace("\\\\", "\\").strip()
        except Exception:
            pass
        return ""

    @staticmethod
    def _extract_workspace(uris: str | None) -> str | None:
        if not uris:
            return None
        s = str(uris).strip()
        if not s:
            return None
        if s.startswith("["):
            try:
                arr = json.loads(s)
                if isinstance(arr, list) and arr:
                    s = str(arr[0]).strip()
            except Exception:
                pass
        first = s.split(",")[0].strip().split("\n")[0].strip().strip('[]" ')
        if first.lower().startswith("file:///"):
            from urllib.parse import unquote
            first = unquote(first[8:]).replace("/", "\\")
        return first or None

    def sync(self, db: UsageDatabase, backfill_days: int = 30) -> IngestBatchRequest:
        batch = IngestBatchRequest()
        brain_dir = self.home / "brain"
        if not brain_dir.exists():
            return batch

        cutoff_ts = cutoff_epoch_seconds(backfill_days)
        sig = self._summaries_db_sig()
        if sig != self._summaries_sig:
            summaries, ok_summaries = self._load_summaries()
            forks, ok_forks = _extract_fork_ancestors_with_status(self.home)
            if ok_summaries and ok_forks:
                self._summaries_cache = summaries
                self._fork_cache = forks
                self._summaries_sig = sig
            # Read failure: keep the last stable cache and signature; an empty
            # dict must NEVER overwrite a good cache, and the next poll retries.
        summaries = self._summaries_cache
        fork_ancestors = self._fork_cache
        native_projects, proj_sig = self._load_native_projects()
        meta_sync_sig = (self._summaries_sig, proj_sig)
        existing_cursors = db.get_cursors_by_prefix("agy:file:")
        updated_cursors: dict[str, str] = {}

        candidates: list[Path] = []
        cursor_cache: dict[str, dict[str, Any]] = {}
        for p in brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
            try:
                st_p = p.stat()
            except OSError:
                continue
            cid_p = p.parents[2].name
            ckey_p = f"agy:file:{cid_p}"
            cur_p: dict[str, Any] = {}
            if ckey_p in existing_cursors:
                try:
                    cur_p = json.loads(existing_cursors[ckey_p])
                except Exception:
                    cur_p = {}
            cursor_cache[ckey_p] = cur_p
            if st_p.st_mtime >= cutoff_ts or has_unread_backlog(cur_p, st_p):
                candidates.append(p)

        def _origin_sort_key(p: Path) -> tuple[int, float, float, str]:
            cid = p.parents[2].name
            try:
                st_p = p.stat()
                birth = float(getattr(st_p, "st_birthtime", None) or st_p.st_ctime)
                mtime = float(st_p.st_mtime)
            except OSError:
                birth = 0.0
                mtime = 0.0
            # Process root conversations before forked descendants so earliest source owns shared prefix
            is_fork = 1 if fork_ancestors.get(cid) else 0
            return (is_fork, birth, mtime, cid)

        candidates.sort(key=_origin_sort_key)

        now_utc = datetime.now(timezone.utc)
        any_running = False
        latest_agent_seen: str | None = None
        db_fp_key = (str(db.db_path), int(getattr(db, "_global_invalidation_version", 1)))
        if self._seen_fp_db_key != db_fp_key:
            self._seen_fp_cache = None
            self._seen_fp_db_key = db_fp_key
        seen_fp_map = self._seen_fp_cache

        for path in candidates:
            conv_id = path.parents[2].name
            ckey = f"agy:file:{conv_id}"
            cur = cursor_cache.get(ckey, {})
            try:
                st = path.stat()
            except OSError:
                continue

            summ = summaries.get(conv_id) or {}
            db_status = str(summ.get("status") or "").upper()
            is_running_db = ("RUNNING" in db_status) or bool(summ.get("not_fully_idle"))

            # If file completely drained (EOF) and unchanged and DB status unchanged, skip heavy parsing
            prev_db_running = bool((cur.get("state") or {}).get("db_running", False))
            if is_cursor_up_to_date(cur, st) and prev_db_running == is_running_db:
                continue

            state = dict(cur.get("state") or {})
            last_model = str(state.get("model") or "gemini-4-neon")
            last_ts_s: str | None = state.get("last_ts")
            started_at: str | None = state.get("started_at")
            last_active_at: str | None = state.get("last_active_at")
            turn_index = int(state.get("turn_index") or 0)
            compaction_count = int(state.get("compaction_count") or 0)
            first_user_title = str(state.get("title") or "")

            parent_conv = str(summ.get("parent_conversation_id") or "").strip() or None
            ws = self._extract_workspace(summ.get("workspace_uris"))
            cur_task_id = f"antigravity:{conv_id}"

            pending_events: list[tuple[tuple[str, str, str, int, int, int, str], UsageEventIn, bool]] = []
            new_cur = cur

            for _chunk in range(100):
                prev_off = int(cur.get("offset") or 0)
                rows, new_cur = read_incremental_jsonl(path, cur)
                new_off = int(new_cur.get("offset") or 0)
                if not rows:
                    cur = new_cur
                    if new_cur.get("eof") or new_off <= prev_off:
                        break
                    continue

                for line_no, obj in rows:
                    rtype = str(obj.get("type") or "")
                    ts_raw = obj.get("created_at")
                    ts_dt = parse_iso_utc(ts_raw) if ts_raw else datetime.now(timezone.utc)
                    ts_s = format_utc(ts_dt)
                    if started_at is None or (ts_s and ts_s < started_at):
                        started_at = ts_s
                    if last_active_at is None or (ts_s and ts_s > last_active_at):
                        last_active_at = ts_s

                    if rtype == "USER_INPUT":
                        turn_index += 1
                        last_ts_s = ts_s
                        if not first_user_title:
                            cleaned = clean_title(obj.get("content"))
                            if cleaned:
                                first_user_title = cleaned
                    elif rtype in ("PLANNER_RESPONSE", "CHECKPOINT"):
                        # Verified on local transcripts: input_tokens and cache_read_tokens are mutually exclusive
                        in_u = int(obj.get("input_tokens") or 0)
                        cr = int(obj.get("cache_read_tokens") or 0)
                        out_t = int(obj.get("output_tokens") or 0)
                        tot = in_u + cr + out_t
                        if tot <= 0:
                            last_ts_s = ts_s
                            continue

                        model_raw = str(obj.get("model") or last_model)
                        if obj.get("model"):
                            last_model = model_raw

                        step_idx = obj.get("step_index")
                        step_part = str(step_idx if step_idx is not None else line_no)
                        ev_id = f"agy:{conv_id}:{step_part}"

                        t_names: list[str] = []
                        raw_tools = obj.get("tool_calls")
                        if isinstance(raw_tools, list):
                            for tc in raw_tools:
                                if isinstance(tc, dict) and tc.get("name"):
                                    t_names.append(str(tc["name"]))

                        dur_ms = None
                        dur_q = "unavailable"
                        if last_ts_s:
                            diff = int((ts_dt - parse_iso_utc(last_ts_s)).total_seconds() * 1000)
                            if 100 <= diff <= 300_000:
                                dur_ms = diff
                                dur_q = "estimated"
                        last_ts_s = ts_s

                        is_checkpoint = rtype == "CHECKPOINT"
                        if is_checkpoint:
                            cat = "compaction"
                        elif parent_conv:
                            cat = "subagent"
                        else:
                            cat = "conversation"

                        occ_str = ts_s or format_utc(now_utc) or ""
                        fp = ag_event_fingerprint(occ_str, step_part, model_raw, in_u, cr, out_t, len(t_names), t_names)
                        ev_status = "error" if str(obj.get("status") or "").upper() == "ERROR" else "ok"
                        stop_r = "tool_use" if t_names else ("error" if ev_status == "error" else "stop")
                        err_raw = obj.get("error")
                        err_msg = str(err_raw).strip()[:450] if err_raw else None

                        ev_in = UsageEventIn(
                            event_id=ev_id,
                            agent_id="antigravity",
                            task_id=cur_task_id,
                            account_id=None,
                            provider=infer_antigravity_provider(model_raw),
                            model_raw=model_raw,
                            call_category=cat,
                            turn_index=turn_index or None,
                            input_uncached=in_u,
                            cache_read=cr,
                            cache_write=0,
                            output_total=out_t,
                            reasoning_tokens=0,
                            total_tokens=tot,
                            context_tokens=in_u + cr,
                            duration_ms=dur_ms,
                            duration_quality=dur_q,
                            status=ev_status,
                            stop_reason=stop_r,
                            error_message=err_msg,
                            tool_calls_count=len(t_names),
                            tool_names=t_names[:20],
                            occurred_at=occ_str,
                        )
                        pending_events.append((fp, ev_in, is_checkpoint))
                    else:
                        last_ts_s = ts_s

                cur = new_cur
                if new_cur.get("eof") or new_off <= prev_off:
                    break

            had_events = False
            if pending_events:
                if seen_fp_map is None:
                    seen_fp_map = {}
                    with db.read_conn() as conn:
                        ag_rows = conn.execute(
                            """
                            SELECT e.event_id, e.task_id, e.call_category, e.model_raw,
                                   e.input_uncached, e.cache_read, e.output_total,
                                   e.tool_calls_count, e.tool_names_json, e.occurred_at,
                                   COALESCE(t.started_at, e.occurred_at) AS task_started_at
                            FROM usage_events e
                            LEFT JOIN tasks t ON t.task_id = e.task_id
                            WHERE e.agent_id = 'antigravity'
                            """
                        ).fetchall()
                        for ar in ag_rows:
                            eid_s = str(ar["event_id"])
                            parts = eid_s.split(":", 2)
                            s_part = parts[2] if len(parts) >= 3 else eid_s
                            afp = ag_event_fingerprint(
                                str(ar["occurred_at"] or ""),
                                s_part,
                                str(ar["model_raw"] or ""),
                                int(ar["input_uncached"] or 0),
                                int(ar["cache_read"] or 0),
                                int(ar["output_total"] or 0),
                                int(ar["tool_calls_count"] or 0),
                                str(ar["tool_names_json"] or "[]"),
                            )
                            seen_fp_map.setdefault(
                                afp,
                                (str(ar["task_id"]), str(ar["call_category"]), str(ar["task_started_at"] or "")),
                            )
                    self._seen_fp_cache = seen_fp_map

                # Count colliding fingerprints per owner conversation so isolated 1-step coincidences
                # without a verified ancestor link are never falsely dropped.
                owner_collision_counts: dict[str, int] = defaultdict(int)
                for fp, ev_in, _ in pending_events:
                    owner = seen_fp_map.get(fp)
                    if owner is not None and owner[0] != cur_task_id:
                        if ev_in.call_category != "subagent" and owner[1] != "subagent":
                            owner_collision_counts[owner[0]] += 1

                cur_origin_ts = started_at or (pending_events[0][1].occurred_at if pending_events else "")
                for fp, ev_in, is_checkpoint in pending_events:
                    owner = seen_fp_map.get(fp)
                    if owner is not None and owner[0] != cur_task_id:
                        owner_task_id, owner_cat, owner_started = owner
                        owner_conv = owner_task_id.split(":", 1)[1] if ":" in owner_task_id else owner_task_id
                        is_explicit_fork = owner_conv in fork_ancestors.get(conv_id, set())
                        is_reverse_fork = conv_id in fork_ancestors.get(owner_conv, set())
                        owner_not_later = (not owner_started) or (not cur_origin_ts) or (owner_started <= cur_origin_ts)
                        confirmed_prefix = (
                            ev_in.call_category != "subagent"
                            and owner_cat != "subagent"
                            and not is_reverse_fork
                            and owner_not_later
                            and owner_collision_counts.get(owner_task_id, 0) >= 2
                        )
                        if is_explicit_fork or confirmed_prefix:
                            continue

                    seen_fp_map.setdefault(fp, (cur_task_id, ev_in.call_category, cur_origin_ts))
                    batch.events.append(ev_in)
                    if is_checkpoint:
                        compaction_count += 1
                    had_events = True

            ann_title = self._read_annotation_title(conv_id)
            title = ann_title or str(summ.get("title") or "").strip() or first_user_title

            # Also treat file modified within last 30s as running
            recently_written = (now_utc.timestamp() - st.st_mtime) <= 30.0
            eff_running = is_running_db or recently_written

            if had_events or prev_db_running != is_running_db:
                batch.tasks.append(
                    TaskUpsert(
                        task_id=f"antigravity:{conv_id}",
                        agent_id="antigravity",
                        trigger_source="subagent" if parent_conv else "user",
                        parent_task_id=f"antigravity:{parent_conv}" if parent_conv else None,
                        title=title,
                        status="running" if eff_running else "completed",
                        active_model=last_model,
                        workspace_path=ws,
                        project_name=self.resolve_antigravity_project_name(summ.get("project_id"), ws, native_projects),
                        compaction_count=compaction_count,
                        started_at=started_at,
                        last_active_at=last_active_at or format_utc(datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)),
                        ended_at=None if eff_running else last_active_at,
                    )
                )
                if eff_running:
                    any_running = True
                act_s = last_active_at or format_utc(datetime.fromtimestamp(st.st_mtime, tz=timezone.utc))
                if act_s and (latest_agent_seen is None or act_s > latest_agent_seen):
                    latest_agent_seen = act_s

            new_cur["state"] = {
                "model": last_model,
                "last_ts": last_ts_s,
                "started_at": started_at,
                "last_active_at": last_active_at,
                "turn_index": turn_index,
                "compaction_count": compaction_count,
                "title": first_user_title,
                "db_running": is_running_db,
            }
            updated_cursors[ckey] = json.dumps(new_cur, ensure_ascii=False)

        if latest_agent_seen:
            batch.agents.append(
                AgentUpsert(
                    agent_id="antigravity",
                    display_name="Antigravity",
                    platform="antigravity",
                    status="running" if any_running else "idle",
                    last_seen_at=latest_agent_seen,
                )
            )

        if updated_cursors:
            batch.cursors.update(updated_cursors)
        if meta_sync_sig != self._last_meta_sync_sig:
            self.sync_conversation_metadata(db, summaries=summaries, native_projects=native_projects)
            self._last_meta_sync_sig = meta_sync_sig
        return batch
