"""Hanako (OpenHanako) adapter: usage-ledger.sqlite + session-manifest.db + task-runtime.sqlite + active jsonl telemetry enrichment."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from ..config import format_utc, normalize_project_name, parse_iso_utc
from ..db import UsageDatabase
from ..models import AgentUpsert, IngestBatchRequest, TaskUpsert, UsageEventIn
from .base import BaseAdapter, clean_title
from ._sqlite_guard import read_sqlite_snapshot, sqlite_file_signature

_ROLE_NAME_RE = re.compile(r"^\s*(?:name|latinName)\s*:\s*(.+?)\s*$")


class HanakoAdapter(BaseAdapter):
    adapter_id = "hanako"

    def __init__(self, hana_home: Path | None = None):
        env_home = os.environ.get("HANA_HOME", "").strip()
        self.home = hana_home or (Path(env_home) if env_home else (Path.home() / ".hanako"))
        self._role_cache: dict[str, str] = {}
        self._role_dir_mtime: int | None = None
        self._session_meta_cache: dict[str, dict[str, Any]] = {}
        self._last_ledger_sig: tuple[int, ...] | None = None
        self._checked_title_backfill = False

    def sync_truncated_titles(self, db: UsageDatabase, *, force: bool = False) -> int:
        """Idempotent one-time refresh of legacy 72-char or JSON-wrapped Hanako task titles from session jsonl."""
        cursor_key = "hanako:title_refresh_v2"
        if not force and db.get_cursor(cursor_key) == "done":
            return 0
        with db.read_conn() as conn:
            cand_rows = conn.execute(
                """
                SELECT task_id, title
                FROM tasks
                WHERE agent_id = 'hanako'
                  AND (title LIKE '{"task"%' OR title LIKE '{"prompt"%' OR (title LIKE '%…' AND LENGTH(title) <= 80))
                """
            ).fetchall()
        if not cand_rows:
            db.set_cursor(cursor_key, "done")
            return 0
        sid_map = {str(r["task_id"]).split(":", 1)[1]: str(r["task_id"]) for r in cand_rows if ":" in str(r["task_id"])}
        manifests = self._load_session_manifests(set(sid_map.keys()))
        # Also index direct session files under self.home when manifest is absent
        updates: list[tuple[str, str]] = []
        old_by_tid = {str(r["task_id"]): str(r["title"] or "") for r in cand_rows}
        for raw_sid, full_tid in sid_map.items():
            m = manifests.get(raw_sid) or {}
            spath = str(m.get("current_locator_path") or "").strip()
            if not spath:
                continue
            jinfo = self._inspect_session_jsonl(spath)
            new_title = str(jinfo.get("title") or "").strip()
            if new_title and new_title != old_by_tid.get(full_tid, ""):
                updates.append((new_title, full_tid))
        if updates:
            with db.write_conn() as conn:
                conn.executemany("UPDATE tasks SET title = ? WHERE task_id = ?", updates)
            db.bump_data_version(touched_dates=set(), task_changed=True)
        db.set_cursor(cursor_key, "done")
        return len(updates)

    def _ledger_signature(self) -> tuple[int, ...]:
        # Dirty marker only (main + WAL size/mtime); normal WAL appends change the
        # signature but are never an instability verdict by themselves.
        return (
            sqlite_file_signature(self.home / "usage-ledger.sqlite")
            + sqlite_file_signature(self.home / "task-runtime.sqlite")
        )

    def commit_sync_signature(self, sig: tuple[int, ...] | None = None) -> None:
        """Advance the ledger dirty-marker ONLY after a successful, non-anomalous read.

        ``sync`` commits the pre-read signature on drained successful reads and
        defers it while a batch still advances the cursor (the next poll verifies
        the persisted cursor first). A failed read NEVER advances cursor or
        signature. Callers may also commit explicitly after a successful ingest.
        """
        self._last_ledger_sig = sig if sig is not None else self._ledger_signature()

    def watch_paths(self) -> list[Path]:
        return [self.home] if self.home.exists() else []

    def _load_role_names(self) -> dict[str, str]:
        agents_dir = self.home / "agents"
        if not agents_dir.is_dir():
            return self._role_cache
        try:
            dir_m = int(agents_dir.stat().st_mtime_ns)
            if self._role_dir_mtime == dir_m and self._role_cache:
                return self._role_cache
            self._role_dir_mtime = dir_m
        except OSError:
            pass
        roles: dict[str, str] = {}
        for ad in agents_dir.iterdir():
            if not ad.is_dir():
                continue
            cfg_p = ad / "config.yaml"
            display = ad.name
            if cfg_p.is_file():
                try:
                    raw = yaml.safe_load(cfg_p.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(raw, dict):
                        display = str(raw.get("name") or raw.get("latinName") or ad.name).strip()
                except Exception:
                    for ln in cfg_p.read_text(encoding="utf-8", errors="ignore").splitlines()[:15]:
                        m = _ROLE_NAME_RE.match(ln)
                        if m:
                            display = m.group(1).strip().strip('"\'')
                            break
            roles[ad.name] = display
        self._role_cache = roles
        return roles

    def _load_session_manifests(self, session_ids: set[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        db_path = self.home / "session-manifest.db"
        if not db_path.is_file() or not session_ids:
            return out

        def _reader(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
            collected: dict[str, dict[str, Any]] = {}
            id_list = list(session_ids)
            for i in range(0, len(id_list), 200):
                chunk = id_list[i : i + 200]
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT session_id, owner_agent_id, kind, lifecycle, current_locator_path,
                           parent_session_id, scheduled_job_id, provenance_json, created_at, updated_at
                    FROM session_manifests
                    WHERE session_id IN ({ph})
                    """,
                    chunk,
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    if not d.get("parent_session_id") and d.get("provenance_json"):
                        try:
                            prov = json.loads(d["provenance_json"])
                            if isinstance(prov, dict) and prov.get("parentSessionId"):
                                d["parent_session_id"] = str(prov["parentSessionId"])
                        except Exception:
                            pass
                    collected[str(r["session_id"])] = d
            return collected

        result, state, _reason = read_sqlite_snapshot(db_path, _reader)
        if state != "stable" or result is None:
            return out
        return result

    def _load_running_sessions_from_runtime(self) -> set[str]:
        active: set[str] = set()
        db_path = self.home / "task-runtime.sqlite"
        if not db_path.is_file():
            return active

        def _reader(conn: sqlite3.Connection) -> set[str]:
            found: set[str] = set()
            rows = conn.execute(
                """
                SELECT DISTINCT t.owner_id, t.root_session_id
                FROM tasks t
                JOIN task_attempts a ON a.task_id = t.task_id AND a.attempt_id = t.current_attempt_id
                WHERE a.phase IN ('queued', 'running', 'waiting')
                """
            ).fetchall()
            for r in rows:
                if r["owner_id"]:
                    found.add(str(r["owner_id"]))
                if r["root_session_id"]:
                    found.add(str(r["root_session_id"]))
            return found

        result, state, _reason = read_sqlite_snapshot(db_path, _reader)
        if state != "stable" or result is None:
            return active
        return result

    def _inspect_session_jsonl(self, path_str: str | None) -> dict[str, Any]:
        """Extract session cwd, title, compaction count, and per-timestamp telemetry (durationMs/thinkingLevel/toolCalls)."""
        if not path_str:
            return {}
        p = Path(path_str)
        if not p.is_file():
            return {}
        try:
            st = p.stat()
        except OSError:
            return {}

        cached = self._session_meta_cache.get(path_str)
        if cached and cached.get("mtime_ns") == st.st_mtime_ns and cached.get("size") == st.st_size:
            return cached

        cwd: str | None = None
        title = ""
        activity_label = ""
        compaction_count = 0
        # Index assistant message telemetry by approximate unix second for fast lookup
        telemetry_points: list[dict[str, Any]] = []

        try:
            with p.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    rtype = obj.get("type")
                    if rtype == "session":
                        if obj.get("cwd"):
                            cwd = str(obj["cwd"])
                    elif rtype == "compaction":
                        compaction_count += 1
                    elif rtype == "custom" and obj.get("customType") == "hana-message-origin":
                        origin = (obj.get("data") or {}).get("origin") or {}
                        if isinstance(origin, dict) and origin.get("label") and not activity_label:
                            activity_label = str(origin["label"])
                    elif rtype == "message":
                        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                        role = msg.get("role")
                        if role == "user" and not title:
                            content = msg.get("content")
                            if isinstance(content, list):
                                txt = " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
                            else:
                                txt = str(content or "")
                            cleaned = clean_title(txt)
                            if cleaned:
                                title = cleaned
                        elif role == "assistant":
                            t_names: list[str] = []
                            content = msg.get("content")
                            if isinstance(content, list):
                                for blk in content:
                                    if isinstance(blk, dict) and blk.get("type") in ("toolCall", "tool_use", "toolUse") and blk.get("name"):
                                        t_names.append(str(blk["name"]))
                            outer_ts = obj.get("timestamp")
                            ts_sec = parse_iso_utc(outer_ts).timestamp() if outer_ts else 0.0
                            telemetry_points.append(
                                {
                                    "ts_sec": ts_sec,
                                    "model": str(msg.get("model") or ""),
                                    "duration_ms": msg.get("durationMs"),
                                    "thinking_level": msg.get("thinkingLevel"),
                                    "stop_reason": msg.get("stopReason"),
                                    "tool_names": t_names,
                                }
                            )
        except OSError:
            pass

        info = {
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
            "cwd": cwd,
            "title": title or activity_label,
            "activity_label": activity_label,
            "compaction_count": compaction_count,
            "telemetry": telemetry_points,
        }
        # Keep bounded cache size
        if len(self._session_meta_cache) > 500:
            self._session_meta_cache.clear()
        self._session_meta_cache[path_str] = info
        return info

    @staticmethod
    def _match_telemetry(info: dict[str, Any], ts_sec: float, model_id: str) -> dict[str, Any] | None:
        pts = info.get("telemetry")
        if not pts:
            return None
        best = None
        best_diff = 8.0  # within 8 seconds
        for pt in pts:
            if pt.get("model") and model_id and pt["model"] != model_id:
                continue
            diff = abs(float(pt["ts_sec"]) - ts_sec)
            if diff < best_diff:
                best_diff = diff
                best = pt
        return best

    @staticmethod
    def _normalize_usage_buckets(
        provider: str,
        api_name: str,
        in_u: int,
        cr: int,
        cw: int,
        cache_obj: dict[str, Any],
    ) -> tuple[int, int, int]:
        """Fold Hanako's synthetic OpenAI Responses cache.writeTokens back into uncached input.

        OpenAI's automatic prompt caching on ``openai-responses`` does not bill a 1.25x
        cache-write surcharge unless explicit paid retention is configured, yet Hanako's
        local usage ledger splits standard uncached prompt tokens into ``uncachedTokens=3``
        plus ``cache.writeTokens=N-3``. Folding ``cw`` into ``in_u`` preserves total and
        context token conservation while preventing a +25% overcharge on OpenAI API rows.
        """
        if provider == "openai" and cw > 0:
            has_explicit_paid_retention = any(
                cache_obj.get(k) not in (None, "", False, 0)
                for k in ("retention", "cacheRetention", "ttl", "paidWrite", "explicitWrite")
            )
            if not has_explicit_paid_retention and (api_name == "openai-responses" or (in_u <= 16 and cw > in_u)):
                return in_u + cw, cr, 0
        return in_u, cr, cw

    @staticmethod
    def _classify_category(source: dict[str, Any], manifest_kind: str | None) -> tuple[str, str]:
        """Return (call_category, trigger_source)."""
        subsys = str(source.get("subsystem") or "").lower()
        op = str(source.get("operation") or "").lower()
        trig = str(source.get("trigger") or "").lower()
        mkind = (manifest_kind or "").lower()

        if "compact" in op or "compact" in subsys:
            return "compaction", "system"
        if mkind == "subagent_child" or "subagent" in subsys or "subagent" in trig:
            return "subagent", "subagent"
        if mkind == "activity" or trig in ("automation", "cron", "heartbeat", "schedule", "system") or "patrol" in op or "heartbeat" in subsys:
            return "automation", "automation"
        if op in ("title", "summary", "reflect", "memory", "classify") or subsys in ("memory", "reflection", "title"):
            return "auxiliary", "system"
        return "conversation", "user"

    def sync(self, db: UsageDatabase, backfill_days: int = 30) -> IngestBatchRequest:
        batch = IngestBatchRequest()
        ledger_path = self.home / "usage-ledger.sqlite"
        if not ledger_path.is_file():
            return batch

        cursor_key = "hanako:ledger:last_entry_order"
        raw_cur = db.get_cursor(cursor_key)
        last_order = int(raw_cur) if (raw_cur and raw_cur.isdigit()) else 0
        sig = self._ledger_signature()
        if not self._checked_title_backfill:
            try:
                self.sync_truncated_titles(db)
            finally:
                self._checked_title_backfill = True
        if last_order > 0 and sig == self._last_ledger_sig:
            return batch

        roles = self._load_role_names()
        running_sessions = self._load_running_sessions_from_runtime()
        now_utc = datetime.now(timezone.utc)

        rows: list[dict[str, Any]] = []

        def _reader(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if last_order == 0:
                cutoff_iso = format_utc(now_utc - timedelta(days=max(1, backfill_days)))
                fetched = conn.execute(
                    """
                    SELECT entry_order, request_id, started_at, ended_at, status, provider, model_id, entry_json
                    FROM usage_entries
                    WHERE started_at >= ?
                    ORDER BY entry_order ASC
                    """,
                    (cutoff_iso,),
                ).fetchall()
            else:
                fetched = conn.execute(
                    """
                    SELECT entry_order, request_id, started_at, ended_at, status, provider, model_id, entry_json
                    FROM usage_entries
                    WHERE entry_order > ?
                    ORDER BY entry_order ASC
                    LIMIT 10000
                    """,
                    (last_order,),
                ).fetchall()
            return [dict(r) for r in fetched]

        result, ev_state, _reason = read_sqlite_snapshot(ledger_path, _reader)
        if ev_state != "stable" or result is None:
            # Read failure: NEVER advance the cursor or the dirty signature.
            return batch
        rows = result

        if not rows:
            self.commit_sync_signature(sig)
            return batch

        # Collect session IDs in this batch
        parsed_rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
        session_ids: set[str] = set()
        for r in rows:
            try:
                ej = json.loads(r["entry_json"])
            except Exception:
                ej = {}
            parsed_rows.append((r, ej))
            sid = (ej.get("attribution") or {}).get("sessionId")
            if sid:
                session_ids.add(str(sid))

        manifests = self._load_session_manifests(session_ids)
        task_accum: dict[str, dict[str, Any]] = {}
        max_order = last_order
        any_running = False
        latest_seen: str | None = None

        for r, ej in parsed_rows:
            order = int(r["entry_order"])
            if order > max_order:
                max_order = order

            req_id = str(ej.get("requestId") or r["request_id"])
            attr = ej.get("attribution") if isinstance(ej.get("attribution"), dict) else {}
            src = ej.get("source") if isinstance(ej.get("source"), dict) else {}
            model_obj = ej.get("model") if isinstance(ej.get("model"), dict) else {}
            usage = ej.get("usage") if isinstance(ej.get("usage"), dict) else {}

            sub_agent_id = str(attr.get("agentId") or "hanako")
            sub_agent_name = roles.get(sub_agent_id, sub_agent_id)
            raw_sid = str(attr.get("sessionId") or f"system_{sub_agent_id}_{str(r['started_at'])[:10]}")
            task_id = f"hanako:{raw_sid}"
            manifest = manifests.get(raw_sid) or {}
            session_path = str(attr.get("sessionPath") or manifest.get("current_locator_path") or "") or None

            # Inspect jsonl for title / cwd / exact durationMs / thinkingLevel / toolCalls
            jinfo = self._inspect_session_jsonl(session_path) if session_path else {}

            provider = str(model_obj.get("provider") or r["provider"] or "unknown").lower()
            api_name = str(model_obj.get("api") or "").lower()
            model_raw = str(model_obj.get("modelId") or r["model_id"] or "unknown")

            in_obj = usage.get("input") if isinstance(usage.get("input"), dict) else {}
            out_obj = usage.get("output") if isinstance(usage.get("output"), dict) else {}
            cache_obj = usage.get("cache") if isinstance(usage.get("cache"), dict) else {}

            in_u = int(in_obj.get("uncachedTokens") if in_obj.get("uncachedTokens") is not None else (in_obj.get("totalTokens") or 0))
            cr = int(cache_obj.get("readTokens") or 0)
            cw = int(cache_obj.get("writeTokens") or 0)
            in_u, cr, cw = self._normalize_usage_buckets(provider, api_name, in_u, cr, cw, cache_obj)
            out_t = int(out_obj.get("totalTokens") or 0)
            reas = int(out_obj.get("reasoningTokens") or 0)
            tot = int(usage.get("totalTokens") or (in_u + cr + cw + out_t))
            # Hanako's local usage-ledger writes costTotal=0 as a placeholder whenever its local
            # model registry has zeroed prices (100% of real local rows with tokens>0). Only treat
            # costTotal==0.0 as an authoritative $0.00 invoice when tokens==0 or explicitly tagged
            # as provider-reported; positive costTotal (>0) is always authoritative.
            cost_raw = usage.get("costTotal")
            cost_reported: float | None
            if cost_raw is None:
                cost_reported = None
            else:
                try:
                    cost_reported = float(cost_raw)
                except (TypeError, ValueError):
                    cost_reported = None
            explicit_reported = bool(usage.get("costReported")) or str(usage.get("costSource") or "").strip().lower() in (
                "provider",
                "upstream",
                "reported",
                "source_reported",
            )
            if cost_reported is not None and cost_reported == 0.0 and tot > 0 and not explicit_reported:
                cost_reported = None

            occ_raw = ej.get("endedAt") or ej.get("startedAt") or r["ended_at"] or r["started_at"]
            occ_dt = parse_iso_utc(occ_raw)
            occ_s = format_utc(occ_dt)

            # Match jsonl telemetry for exact durationMs, thinkingLevel, stopReason, toolCalls
            tele = self._match_telemetry(jinfo, occ_dt.timestamp(), model_raw)
            dur_ms = None
            dur_q = "unavailable"
            if ej.get("durationMs") and int(ej["durationMs"]) > 0:
                dur_ms = int(ej["durationMs"])
                dur_q = "exact"
            elif tele and tele.get("duration_ms") and int(tele["duration_ms"]) > 0:
                dur_ms = int(tele["duration_ms"])
                dur_q = "exact"

            thinking_effort = str(tele["thinking_level"]) if (tele and tele.get("thinking_level")) else None
            stop_reason = str(tele["stop_reason"]) if (tele and tele.get("stop_reason")) else None
            tool_names = list(tele["tool_names"]) if (tele and tele.get("tool_names")) else []

            call_cat, trig_src = self._classify_category(src, manifest.get("kind"))
            ev_status_raw = str(ej.get("status") or r["status"] or "ok").lower()
            ev_status = "ok" if ev_status_raw == "ok" else ("aborted" if ev_status_raw == "aborted" else "error")

            err_msg = None
            err_obj = ej.get("error")
            if isinstance(err_obj, dict):
                ename = str(err_obj.get("name") or "").strip()
                emsg = str(err_obj.get("message") or "").strip()
                op_ctx = "/".join(x for x in (str(src.get("subsystem") or "").strip(), str(src.get("operation") or "").strip()) if x)
                core = f"{ename}: {emsg}" if (ename and emsg) else (emsg or ename)
                if core:
                    err_msg = (f"[{op_ctx}] {core}" if op_ctx else core)[:450]
            elif err_obj:
                err_msg = str(err_obj).strip()[:450]

            batch.events.append(
                UsageEventIn(
                    event_id=f"hanako:{req_id}",
                    agent_id="hanako",
                    sub_agent_id=sub_agent_id,
                    sub_agent_name=sub_agent_name,
                    task_id=task_id,
                    provider=provider,
                    model_raw=model_raw,
                    call_category=call_cat,
                    thinking_effort=thinking_effort,
                    input_uncached=in_u,
                    cache_read=cr,
                    cache_write=cw,
                    output_total=out_t,
                    reasoning_tokens=reas,
                    total_tokens=tot,
                    context_tokens=in_u + cr + cw,
                    duration_ms=dur_ms,
                    duration_quality=dur_q,
                    status=ev_status,
                    stop_reason=stop_reason,
                    error_message=err_msg,
                    tool_calls_count=len(tool_names),
                    tool_names=tool_names[:20],
                    cost_usd=cost_reported,
                    cost_is_reported=(cost_reported is not None),
                    occurred_at=occ_s or format_utc(now_utc),
                )
            )

            # Accumulate task upsert
            recently_active = (now_utc - occ_dt).total_seconds() <= 60.0
            is_running = (raw_sid in running_sessions) or recently_active
            if is_running:
                any_running = True
            if occ_s and (latest_seen is None or occ_s > latest_seen):
                latest_seen = occ_s

            parent_sid = manifest.get("parent_session_id")
            title = jinfo.get("title") or ""
            if not title:
                if call_cat == "automation":
                    title = f"{sub_agent_name} · 后台自动化巡检"
                elif call_cat == "subagent":
                    title = f"{sub_agent_name} · 子任务"
                else:
                    title = f"{sub_agent_name} · 对话 {raw_sid[-8:]}"

            prev_t = task_accum.get(task_id)
            if prev_t is None:
                task_accum[task_id] = {
                    "task_id": task_id,
                    "sub_agent_id": sub_agent_id,
                    "sub_agent_name": sub_agent_name,
                    "trigger_source": trig_src,
                    "parent_task_id": f"hanako:{parent_sid}" if parent_sid else None,
                    "title": title,
                    "status": "running" if is_running else "completed",
                    "active_model": model_raw,
                    "workspace_path": jinfo.get("cwd"),
                    "compaction_count": int(jinfo.get("compaction_count") or 0),
                    "started_at": manifest.get("created_at") or occ_s,
                    "last_active_at": occ_s,
                }
            else:
                prev_t["active_model"] = model_raw
                if occ_s and (prev_t["last_active_at"] is None or occ_s > prev_t["last_active_at"]):
                    prev_t["last_active_at"] = occ_s
                if is_running:
                    prev_t["status"] = "running"

        for t in task_accum.values():
            batch.tasks.append(
                TaskUpsert(
                    task_id=t["task_id"],
                    agent_id="hanako",
                    sub_agent_id=t["sub_agent_id"],
                    sub_agent_name=t["sub_agent_name"],
                    trigger_source=t["trigger_source"],
                    parent_task_id=t["parent_task_id"],
                    title=t["title"],
                    status=t["status"],
                    active_model=t["active_model"],
                    workspace_path=t["workspace_path"],
                    project_name=normalize_project_name(t["workspace_path"]),
                    compaction_count=t["compaction_count"],
                    started_at=t["started_at"],
                    last_active_at=t["last_active_at"],
                    ended_at=None if t["status"] == "running" else t["last_active_at"],
                )
            )

        if latest_seen:
            batch.agents.append(
                AgentUpsert(
                    agent_id="hanako",
                    display_name="Hanako",
                    platform="hanako",
                    status="running" if any_running else "idle",
                    last_seen_at=latest_seen,
                )
            )

        if max_order > last_order:
            batch.cursors[cursor_key] = str(max_order)
        # Deferred signature commit: while this batch advances the cursor, the next
        # poll re-reads from the persisted cursor first and only then marks the
        # ledger drained. A failed ingest can therefore never strand entries
        # behind an already-advanced signature.
        if max_order <= last_order:
            self.commit_sync_signature(sig)

        return batch
