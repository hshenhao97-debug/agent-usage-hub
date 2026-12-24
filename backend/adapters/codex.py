"""Codex adapter: rollout-*.jsonl + state_5.sqlite + global-state native projects + controlled historical backfill."""
from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import format_utc, normalize_project_name, parse_iso_utc, to_local_date_hour
from ..db import UsageDatabase
from ..models import AgentUpsert, IngestBatchRequest, QuotaSnapshotIn, TaskUpsert, UsageEventIn
from ..quota_evidence import evaluate_quota_snapshot, parse_strict_iso_utc
from .base import (
    BaseAdapter,
    clean_title,
    cutoff_epoch_seconds,
    has_unread_backlog,
    is_cursor_up_to_date,
    read_incremental_jsonl,
)
from ._sqlite_guard import read_sqlite_snapshot

_CODEX_FORK_SUFFIX_RE = re.compile(r"^(.*?)\s*\((\d+)\)\s*$")
_ROLLOUT_TS_PREFIX_RE = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$")
_DESKTOP_NAMES = {"desktop", "桌面", "桌面工作区", "未归类工作区"}


class CodexAdapter(BaseAdapter):
    adapter_id = "codex"

    def __init__(self, codex_home: Path | None = None):
        env_home = os.environ.get("CODEX_HOME", "").strip()
        self.home = codex_home or (Path(env_home) if env_home else (Path.home() / ".codex"))
        self._last_meta_sig: tuple[int, ...] | None = None
        self._cached_meta_sig: tuple[int, ...] | None = None
        self._cached_threads_meta: dict[str, dict[str, Any]] = {}
        self._cached_parent_map: dict[str, str] = {}

    def watch_paths(self) -> list[Path]:
        paths = []
        for sub in (self.home / "sessions", self.home / "archived_sessions"):
            if sub.exists():
                paths.append(sub)
        return paths

    def _load_global_state_projects(self) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        """Read legacy local-projects, thread-project-assignments, sidebar orders, and app-server ID map."""
        gs_path = self.home / ".codex-global-state.json"
        project_names: dict[str, str] = {}
        thread_to_pid: dict[str, str] = {}
        legacy_to_app: dict[str, str] = {}
        if not gs_path.is_file():
            return project_names, thread_to_pid, legacy_to_app
        try:
            gs = json.loads(gs_path.read_text(encoding="utf-8", errors="ignore"))
            if not isinstance(gs, dict):
                return project_names, thread_to_pid, legacy_to_app

            lp = gs.get("local-projects")
            if isinstance(lp, dict):
                for pid, info in lp.items():
                    if isinstance(info, dict) and info.get("name"):
                        project_names[str(pid)] = str(info["name"]).strip()

            mig_map = gs.get("app-server-project-id-by-legacy-project-id-by-host")
            if isinstance(mig_map, dict):
                for host_map in mig_map.values():
                    if isinstance(host_map, dict):
                        for leg_id, app_id in host_map.items():
                            legacy_to_app[str(leg_id)] = str(app_id)

            tpa = gs.get("thread-project-assignments")
            if isinstance(tpa, dict):
                for tid, assign in tpa.items():
                    if isinstance(assign, dict) and assign.get("projectId"):
                        thread_to_pid[str(tid)] = str(assign["projectId"])

            spto = gs.get("sidebar-project-thread-orders")
            if isinstance(spto, dict):
                for pid, obj in spto.items():
                    tids = obj.get("threadIds") if isinstance(obj, dict) else (obj if isinstance(obj, list) else [])
                    if isinstance(tids, list):
                        for tid in tids:
                            thread_to_pid.setdefault(str(tid), str(pid))
        except Exception:
            pass
        return project_names, thread_to_pid, legacy_to_app

    def _load_threads_meta(self) -> tuple[dict[str, dict[str, Any]], dict[str, str], bool]:
        """Return (threads_meta, parent_map, read_ok). read_ok=False on a failed
        state_5.sqlite snapshot read so callers never advance the meta cursor."""
        db_path = self.home / "state_5.sqlite"
        threads: dict[str, dict[str, Any]] = {}
        parent_map: dict[str, str] = {}
        s5_projects: dict[str, str] = {}
        gs_projects, gs_thread_pid, legacy_to_app = self._load_global_state_projects()
        read_ok = True

        if db_path.is_file():

            def _reader(conn: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, str]]:
                t_local: dict[str, dict[str, Any]] = {}
                p_local: dict[str, str] = {}
                s5_local: dict[str, str] = {}
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "thread_spawn_edges" in tables:
                    for r in conn.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges").fetchall():
                        if r["child_thread_id"] and r["parent_thread_id"]:
                            p_local[str(r["child_thread_id"])] = str(r["parent_thread_id"])
                if "projects" in tables:
                    for r in conn.execute("SELECT id, name FROM projects").fetchall():
                        if r["id"] and r["name"]:
                            s5_local[str(r["id"])] = str(r["name"]).strip()
                if "threads" in tables:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
                    want_cols = (
                        "id",
                        "title",
                        "name",
                        "cwd",
                        "source",
                        "thread_source",
                        "model_provider",
                        "model",
                        "reasoning_effort",
                        "tokens_used",
                        "created_at",
                        "updated_at",
                        "archived",
                        "agent_nickname",
                        "project_id",
                        "first_user_message",
                    )
                    select_cols = [c for c in want_cols if c in cols]
                    for r in conn.execute(f"SELECT {', '.join(select_cols)} FROM threads").fetchall():
                        d = {c: r[c] for c in select_cols}
                        tid = str(d["id"])
                        src = str(d.get("source") or "")
                        if src.startswith("{"):
                            try:
                                so = json.loads(src)
                                sp = (so.get("subagent") or {}).get("thread_spawn") or {}
                                if sp.get("parent_thread_id") and tid not in p_local:
                                    p_local[tid] = str(sp["parent_thread_id"])
                                if sp.get("agent_nickname") and not d.get("agent_nickname"):
                                    d["agent_nickname"] = sp["agent_nickname"]
                            except Exception:
                                pass
                        pid_s5 = str(d.get("project_id") or "").strip()
                        pid_gs = gs_thread_pid.get(tid, "")
                        nat_name = None
                        if pid_s5:
                            nat_name = s5_local.get(pid_s5) or gs_projects.get(pid_s5)
                        if not nat_name and pid_gs:
                            nat_name = gs_projects.get(pid_gs) or s5_local.get(legacy_to_app.get(pid_gs, ""))
                        if nat_name:
                            d["native_project"] = nat_name
                        t_local[tid] = d
                return t_local, p_local, s5_local

            result, state, _reason = read_sqlite_snapshot(db_path, _reader)
            if state == "stable" and result is not None:
                t_local, p_local, s5_local = result
                threads.update(t_local)
                parent_map.update(p_local)
                s5_projects = s5_local
            else:
                # Failed read: discard partial results, keep previous stable cache upstream.
                read_ok = False

        # Ensure threads only referenced in global-state still carry native_project
        for tid, pid_gs in gs_thread_pid.items():
            if tid not in threads:
                nat_name = gs_projects.get(pid_gs) or s5_projects.get(legacy_to_app.get(pid_gs, ""))
                if nat_name:
                    threads[tid] = {"id": tid, "native_project": nat_name}
        return threads, parent_map, read_ok

    @staticmethod
    def resolve_codex_project_name(
        tid: str,
        cwd: str | None,
        threads_meta: dict[str, dict[str, Any]],
        parent_map: dict[str, str],
    ) -> str:
        """Priority: Codex native project folder > non-desktop business cwd > 桌面工作区."""
        nat_proj: str | None = None
        seen: set[str] = set()
        cur: str | None = tid
        while cur and cur not in seen and len(seen) < 6:
            seen.add(cur)
            meta = threads_meta.get(cur) or {}
            cand = str(meta.get("native_project") or "").strip()
            if cand:
                nat_proj = cand
                break
            cur = parent_map.get(cur)

        cwd_proj = normalize_project_name(cwd)
        if nat_proj and nat_proj.lower() not in _DESKTOP_NAMES:
            return nat_proj
        if cwd_proj not in ("桌面工作区", "未归类工作区"):
            return cwd_proj
        if nat_proj and nat_proj.lower() in ("desktop", "桌面", "桌面工作区"):
            return "桌面工作区"
        return cwd_proj

    def _meta_files_signature(self) -> tuple[int, ...]:
        def _stat_pair(p: Path) -> tuple[int, int]:
            try:
                st = p.stat()
                return (int(st.st_size), int(st.st_mtime_ns))
            except OSError:
                return (0, 0)

        s5 = _stat_pair(self.home / "state_5.sqlite")
        s5_wal = _stat_pair(self.home / "state_5.sqlite-wal")
        gs = _stat_pair(self.home / ".codex-global-state.json")
        return (s5[0], s5[1], s5_wal[0], s5_wal[1], gs[0], gs[1])

    def _get_threads_meta_cached(self) -> tuple[dict[str, dict[str, Any]], dict[str, str], tuple[int, ...]]:
        sig = self._meta_files_signature()
        if sig != self._cached_meta_sig:
            tmeta, pmap, read_ok = self._load_threads_meta()
            if read_ok:
                self._cached_threads_meta = tmeta
                self._cached_parent_map = pmap
                self._cached_meta_sig = sig
            # Read failure: keep the previous stable cache and do NOT advance the
            # signature cursor, so the next poll retries the failed read.
        return self._cached_threads_meta, self._cached_parent_map, sig

    def sync_project_names(
        self,
        db: UsageDatabase,
        threads_meta: dict[str, dict[str, Any]] | None = None,
        parent_map: dict[str, str] | None = None,
    ) -> int:
        """Reconcile existing Codex tasks' project_name and renamed title against state_5.sqlite without modifying workspace_path."""
        if threads_meta is None or parent_map is None:
            threads_meta, parent_map, _read_ok = self._load_threads_meta()
        if not threads_meta:
            return 0
        updated = 0
        with db.write_conn() as conn:
            rows = conn.execute(
                "SELECT task_id, title, workspace_path, project_name FROM tasks WHERE agent_id = 'codex'"
            ).fetchall()
            updates: list[tuple[str, str, str]] = []
            for r in rows:
                full_tid = str(r["task_id"])
                tid = full_tid.split(":", 1)[1] if ":" in full_tid else full_tid
                tm = threads_meta.get(tid)
                if not tm:
                    continue
                cwd = r["workspace_path"] or tm.get("cwd")
                target_proj = self.resolve_codex_project_name(tid, cwd, threads_meta, parent_map)
                cur_proj = str(r["project_name"] or "")
                eff_proj = target_proj if target_proj != "未归类工作区" else (cur_proj or "未归类工作区")

                cur_title = str(r["title"] or "").strip()
                meta_name = clean_title(tm.get("name")) if tm.get("name") else ""
                meta_title = clean_title(tm.get("title")) if tm.get("title") else ""
                # Prefer explicit renamed `name`, else `title`, never regress to empty
                eff_title = meta_name or meta_title or cur_title

                if eff_proj != cur_proj or eff_title != cur_title:
                    updates.append((eff_title, eff_proj, full_tid))
            if updates:
                conn.executemany("UPDATE tasks SET title = ?, project_name = ? WHERE task_id = ?", updates)
                updated = len(updates)
        if updated > 0:
            db.bump_data_version(touched_dates=set(), task_changed=True)
        return updated

    sync_thread_metadata = sync_project_names

    @staticmethod
    def _match_fork_parent(
        thread: dict[str, Any],
        sorted_threads: list[dict[str, Any]],
        parent_map: dict[str, str],
    ) -> tuple[dict[str, Any] | None, int | None]:
        """Identify Codex '(2)' / '(3)' forked thread parent to avoid double-counting inherited tokens_used."""
        tid = str(thread.get("id") or "")
        if tid in parent_map or str(thread.get("thread_source") or "") in ("subagent", "guardian_review"):
            return None, None

        raw_name = str(thread.get("name") or "").strip()
        if not raw_name:
            return None, None
        m = _CODEX_FORK_SUFFIX_RE.match(raw_name)
        if not m:
            return None, None
        fork_num = int(m.group(2))
        if fork_num < 2:
            return None, None
        base_prefix = m.group(1).rstrip("…").strip()
        if not base_prefix:
            return None, None

        t_created = int(thread.get("created_at") or 0)
        t_cwd = str(thread.get("cwd") or "")
        candidates: list[tuple[int, int, dict[str, Any]]] = []

        for cand in sorted_threads:
            cid = str(cand.get("id") or "")
            if cid == tid or cid in parent_map:
                continue
            if int(cand.get("created_at") or 0) > t_created:
                continue
            if str(cand.get("thread_source") or "") in ("subagent", "guardian_review"):
                continue
            c_raw = str(cand.get("name") or cand.get("title") or "").strip()
            if not c_raw:
                continue
            cm = _CODEX_FORK_SUFFIX_RE.match(c_raw)
            if cm:
                c_base = cm.group(1).rstrip("…").strip()
                c_num = int(cm.group(2))
            else:
                c_base = c_raw.rstrip("…").strip()
                c_num = 1
            if not c_base or c_num >= fork_num:
                continue
            exact = c_base == base_prefix
            prefix_hit = len(base_prefix) >= 8 and (
                c_base.startswith(base_prefix[:20]) or base_prefix.startswith(c_base[:20])
            )
            if not (exact or prefix_hit):
                continue
            same_cwd_score = 1 if (t_cwd and str(cand.get("cwd") or "") == t_cwd) else 0
            candidates.append((same_cwd_score, c_num, cand))

        if not candidates:
            return None, fork_num
        # Prefer same cwd, then closest lower fork index (e.g. (2) for (3), (1) for (2))
        candidates.sort(key=lambda x: (x[0], x[1], int(x[2].get("created_at") or 0)), reverse=True)
        return candidates[0][2], fork_num

    def collect_state_backfills(self, db: UsageDatabase) -> dict[str, Any]:
        """Compute controlled historical_backfill records for rolled-off Codex threads lacking detail events."""
        threads_meta, parent_map, _read_ok = self._load_threads_meta()
        with db.read_conn() as conn:
            existing_event_tids = {
                str(r["task_id"])
                for r in conn.execute("SELECT DISTINCT task_id FROM usage_events WHERE agent_id = 'codex'").fetchall()
            }

        all_threads = [
            t for t in threads_meta.values() if isinstance(t, dict) and t.get("id")
        ]
        all_threads.sort(key=lambda t: (int(t.get("created_at") or 0), str(t.get("id") or "")))

        items: list[dict[str, Any]] = []
        skipped_existing = 0
        fork_adjusted_count = 0
        raw_sum = 0
        deducted_sum = 0
        effective_sum = 0
        est_cost_sum = 0.0

        for t in all_threads:
            tid = str(t["id"])
            raw_tok = int(t.get("tokens_used") or 0)
            if raw_tok <= 0:
                continue
            full_tid = f"codex:{tid}"
            if full_tid in existing_event_tids:
                skipped_existing += 1
                continue

            parent_row, fork_num = self._match_fork_parent(t, all_threads, parent_map)
            inherited_base = 0
            is_fork_adj = False
            fork_parent_tid: str | None = None
            note = "state_5.sqlite 已滚动历史汇总（无逐轮明细，独立口径不混入 usage_events）"

            if parent_row is not None and fork_num is not None:
                par_tok = int(parent_row.get("tokens_used") or 0)
                inherited_base = min(raw_tok, par_tok)
                eff_tok = max(0, raw_tok - par_tok)
                is_fork_adj = True
                fork_parent_tid = f"codex:{parent_row['id']}"
                fork_adjusted_count += 1
                note = (
                    f"分叉线程 ({fork_num}) 已扣减父线程 {str(parent_row['id'])[:8]} "
                    f"继承基数 {inherited_base:,}（原 state_5={raw_tok:,}）"
                )
                if raw_tok <= par_tok:
                    note += "；父线程后续增长超过当前值，保守计增量 0"
            elif fork_num is not None:
                eff_tok = raw_tok
                is_fork_adj = True
                fork_adjusted_count += 1
                note = f"疑似分叉线程 ({fork_num})，未匹配到同源父线程，保留原值（可能含继承基数）"
            else:
                eff_tok = raw_tok

            model_raw = str(t.get("model") or "gpt-6-astra")
            canonical, _ = db.pricing.canonicalize_model(model_raw)
            created_dt = parse_iso_utc(t.get("created_at"))
            updated_dt = parse_iso_utc(t.get("updated_at") or t.get("created_at"))
            created_s = format_utc(created_dt) or ""
            updated_s = format_utc(updated_dt) or created_s
            local_d, _ = to_local_date_hour(updated_dt, db.timezone_name)

            # Conservative empirical Codex blend (2.5% uncached, 97.2% cache_read, 0.3% output)
            in_u = int(eff_tok * 0.025)
            cr = int(eff_tok * 0.972)
            out_t = max(0, eff_tok - in_u - cr)
            est_cost, _, _ = db.pricing.compute_cost(
                canonical, in_u, cr, 0, out_t, updated_dt, is_subscription=True
            )

            cwd = t.get("cwd")
            proj_name = self.resolve_codex_project_name(tid, cwd, threads_meta, parent_map)
            raw_title = str(t.get("name") or t.get("title") or "").strip()
            title = clean_title(raw_title) or f"Codex {tid[:12]}"
            par_edge = parent_map.get(tid)
            trig = "subagent" if par_edge else "user"

            raw_sum += raw_tok
            deducted_sum += inherited_base
            effective_sum += eff_tok
            est_cost_sum += est_cost

            items.append(
                {
                    "task_id": full_tid,
                    "agent_id": "codex",
                    "source_kind": "historical_backfill",
                    "raw_tokens_used": raw_tok,
                    "inherited_base_tokens": inherited_base,
                    "effective_tokens": eff_tok,
                    "is_fork_adjusted": is_fork_adj,
                    "fork_parent_task_id": fork_parent_tid,
                    "model_raw": model_raw,
                    "model_canonical": canonical,
                    "estimated_cost_usd": round(est_cost, 4),
                    "title": title,
                    "workspace_path": str(cwd) if cwd else None,
                    "project_name": proj_name,
                    "parent_task_id": f"codex:{par_edge}" if par_edge else None,
                    "trigger_source": trig,
                    "created_at": created_s,
                    "updated_at": updated_s,
                    "local_date": local_d,
                    "note": note,
                }
            )

        return {
            "eligible_threads": len(items),
            "skipped_existing_threads": skipped_existing,
            "fork_adjusted_threads": fork_adjusted_count,
            "raw_tokens_used": raw_sum,
            "deducted_inherited_tokens": deducted_sum,
            "effective_tokens": effective_sum,
            "estimated_cost_usd": round(est_cost_sum, 4),
            "items": items,
        }

    def sync_state_backfills(self, db: UsageDatabase) -> dict[str, Any]:
        """Persist controlled historical_backfill records into isolated historical_backfills table."""
        res = self.collect_state_backfills(db)
        written = db.replace_agent_historical_backfills("codex", res["items"])
        return {**{k: v for k, v in res.items() if k != "items"}, "written": written}

    @staticmethod
    def _read_rollout_lines(path: Path) -> list[str] | None:
        """Read a plain .jsonl or compressed (.jsonl.gz / .jsonl.zst) Codex rollout file."""
        name = path.name.lower()
        try:
            if name.endswith(".jsonl.gz"):
                with gzip.open(path, "rt", encoding="utf-8", errors="ignore") as f:
                    return f.readlines()
            if name.endswith(".jsonl.zst"):
                try:
                    from compression import zstd as _stdlib_zstd  # Python 3.14+

                    return _stdlib_zstd.decompress(path.read_bytes()).decode("utf-8", errors="ignore").splitlines()
                except Exception:
                    pass
                try:
                    import zstandard as _zstd  # type: ignore

                    dctx = _zstd.ZstdDecompressor()
                    with path.open("rb") as fh, dctx.stream_reader(fh) as reader:
                        return reader.read().decode("utf-8", errors="ignore").splitlines()
                except Exception:
                    pass
                zstd_cli = shutil.which("zstd")
                if zstd_cli:
                    res = subprocess.run([zstd_cli, "-dc", str(path)], capture_output=True, timeout=20)
                    if res.returncode == 0:
                        return res.stdout.decode("utf-8", errors="ignore").splitlines()
                node_cli = shutil.which("node")
                if node_cli:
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
                        return res.stdout.decode("utf-8", errors="ignore").splitlines()
                return None
            return path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return None

    @staticmethod
    def _extract_filename_thread_id(filename: str) -> str:
        """Extract exact thread_id suffix from rollout filename without loose substring matching."""
        low = filename.lower()
        stem = filename
        for ext in (".jsonl.zst", ".jsonl.gz", ".jsonl"):
            if low.endswith(ext):
                stem = filename[: -len(ext)]
                break
        m = _ROLLOUT_TS_PREFIX_RE.match(stem)
        return m.group(1) if m else stem

    @staticmethod
    def _prefix_had_usage_events(path: Path, byte_limit: int) -> bool:
        """Inspect bytes [0, byte_limit) of a plain rollout to recover had_events for legacy pre-v2 cursors."""
        if byte_limit <= 0:
            return False
        task_running = False
        had_events = False
        compaction_count = 0
        last_tur_ordinal = -999
        try:
            with path.open("rb") as fh:
                while fh.tell() < byte_limit:
                    raw_line = fh.readline()
                    if not raw_line or fh.tell() > byte_limit or not raw_line.endswith(b"\n"):
                        break
                    text = raw_line.decode("utf-8-sig", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    rtype = obj.get("type")
                    ordinal = obj.get("ordinal")
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    if rtype == "compacted":
                        compaction_count += 1
                    elif rtype == "token_usage_record":
                        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                        in_raw = int(usage.get("input_tokens") or 0)
                        cached = int(usage.get("cached_input_tokens") or 0)
                        cwrite = int(usage.get("cache_write_input_tokens") or 0)
                        out_t = int(usage.get("output_tokens") or 0)
                        if max(0, in_raw - cached) + cached + cwrite + out_t > 0:
                            return True
                    elif rtype == "event_msg":
                        ptype = payload.get("type")
                        if ptype == "task_started":
                            task_running = True
                        elif ptype == "task_complete":
                            task_running = False
                        elif ptype == "token_count":
                            info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                            last_u = info.get("last_token_usage")
                            is_dup_with_tur = isinstance(ordinal, int) and abs(ordinal - last_tur_ordinal) <= 3
                            if isinstance(last_u, dict) and not is_dup_with_tur and last_tur_ordinal == -999:
                                in_raw = int(last_u.get("input_tokens") or 0)
                                cached = int(last_u.get("cached_input_tokens") or 0)
                                cwrite = int(last_u.get("cache_write_input_tokens") or 0)
                                out_t = int(last_u.get("output_tokens") or 0)
                                tot = max(0, in_raw - cached) + cached + cwrite + out_t
                                tot_u = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                                cum_tot = int(tot_u.get("total_tokens") or 0)
                                is_inh = (not task_running) and (not had_events) and (cum_tot > tot or compaction_count > 0)
                                if tot > 0 and not is_inh:
                                    return True
        except OSError:
            return False
        return had_events

    @classmethod
    def _identify_inherited_tc_records(
        cls, path: Path
    ) -> tuple[
        str | None,
        bool,
        dict[str, list[tuple[int, str | None, bool]]],
        dict[str, list[tuple[int, str | None]]],
        bool,
    ] | None:
        """Replay a raw rollout and return (file_tid, has_authoritative_tid, observed_tc_lists, inherited_tc_lists, has_corrupt_lines)."""
        has_corrupt_lines = False
        if path.name.lower().endswith(".jsonl"):
            try:
                raw_bytes = path.read_bytes()
                if raw_bytes and not raw_bytes.endswith(b"\n"):
                    has_corrupt_lines = True
            except OSError:
                return None
        lines = cls._read_rollout_lines(path)
        if lines is None:
            return None
        file_tid: str | None = None
        has_authoritative_tid = False
        observed_tc: dict[str, list[tuple[int, str | None, bool]]] = {}
        inherited: dict[str, list[tuple[int, str | None]]] = {}
        task_running = False
        had_events = False
        compaction_count = 0
        last_tur_ordinal = -999
        for line_no, raw in enumerate(lines, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                has_corrupt_lines = True
                continue
            if not isinstance(obj, dict):
                has_corrupt_lines = True
                continue
            rtype = obj.get("type")
            ordinal = obj.get("ordinal")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if rtype == "session_meta":
                if payload.get("id") and not file_tid:
                    file_tid = str(payload["id"])
                    has_authoritative_tid = True
            elif rtype == "compacted":
                compaction_count += 1
            elif rtype == "token_usage_record":
                if payload.get("thread_id") and not file_tid:
                    file_tid = str(payload["thread_id"])
                    has_authoritative_tid = True
                usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                in_raw = int(usage.get("input_tokens") or 0)
                cached = int(usage.get("cached_input_tokens") or 0)
                cwrite = int(usage.get("cache_write_input_tokens") or 0)
                out_t = int(usage.get("output_tokens") or 0)
                if max(0, in_raw - cached) + cached + cwrite + out_t > 0:
                    had_events = True
                    if isinstance(ordinal, int):
                        last_tur_ordinal = ordinal
                    elif last_tur_ordinal == -999:
                        last_tur_ordinal = -1
            elif rtype == "event_msg":
                ptype = payload.get("type")
                if ptype == "task_started":
                    task_running = True
                elif ptype == "task_complete":
                    task_running = False
                elif ptype == "token_count":
                    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                    last_u = info.get("last_token_usage")
                    if isinstance(last_u, dict):
                        in_raw = int(last_u.get("input_tokens") or 0)
                        cached = int(last_u.get("cached_input_tokens") or 0)
                        cwrite = int(last_u.get("cache_write_input_tokens") or 0)
                        out_t = int(last_u.get("output_tokens") or 0)
                        tot = max(0, in_raw - cached) + cached + cwrite + out_t
                        ord_key = str(ordinal if ordinal is not None else line_no)
                        ts_dt = parse_strict_iso_utc(obj.get("timestamp"))
                        ts_s = format_utc(ts_dt) if ts_dt is not None else None
                        is_dup_with_tur = isinstance(ordinal, int) and abs(ordinal - last_tur_ordinal) <= 3
                        is_fallback_candidate = (not is_dup_with_tur) and (last_tur_ordinal == -999)
                        tot_u = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                        cum_tot = int(tot_u.get("total_tokens") or 0)
                        is_inh = (
                            is_fallback_candidate
                            and (not task_running)
                            and (not had_events)
                            and (cum_tot > tot or compaction_count > 0)
                        )
                        if tot > 0:
                            observed_tc.setdefault(ord_key, []).append((tot, ts_s, is_inh))
                            if is_inh:
                                inherited.setdefault(ord_key, []).append((tot, ts_s))
                            elif is_fallback_candidate:
                                had_events = True
        return file_tid, has_authoritative_tid, observed_tc, inherited, has_corrupt_lines

    def prune_inherited_snapshot_events(self, db: UsageDatabase) -> dict[str, Any]:
        """Idempotently verify and remove historical pre-start inherited codex:tc:* snapshots using raw rollouts."""
        with db.read_conn() as conn:
            tc_rows = conn.execute(
                "SELECT event_id, total_tokens, occurred_at FROM usage_events "
                "WHERE agent_id = 'codex' AND event_id LIKE 'codex:tc:%'"
            ).fetchall()
        if not tc_rows:
            return {
                "checked": 0,
                "matched": 0,
                "deleted": 0,
                "deleted_tokens": 0,
                "missing_files": 0,
                "unreadable_archives": 0,
                "unresolved_candidates": 0,
            }

        by_tid: dict[str, list[tuple[str, str, int, str]]] = {}
        for r in tc_rows:
            ev_id = str(r["event_id"])
            parts = ev_id.split(":")
            if len(parts) < 4:
                continue
            tid = ":".join(parts[2:-1])
            ord_s = parts[-1]
            by_tid.setdefault(tid, []).append((ev_id, ord_s, int(r["total_tokens"] or 0), str(r["occurred_at"] or "")))

        target_tids = set(by_tid.keys())
        files_by_tid: dict[str, Path] = {}
        unmatched_files: list[Path] = []
        for sub_name in ("sessions", "archived_sessions"):
            sub = self.home / sub_name
            if not sub.exists():
                continue
            for p in sub.rglob("*.jsonl*"):
                if not p.is_file():
                    continue
                nm = p.name.lower()
                if not (nm.endswith(".jsonl") or nm.endswith(".jsonl.zst") or nm.endswith(".jsonl.gz")):
                    continue
                fn_tid = self._extract_filename_thread_id(p.name)
                if fn_tid in target_tids and fn_tid not in files_by_tid:
                    files_by_tid[fn_tid] = p
                else:
                    unmatched_files.append(p)

        # Fallback for custom filenames without thread_id suffix: inspect exact session_meta.id
        remaining_tids = target_tids - set(files_by_tid.keys())
        if remaining_tids and len(unmatched_files) <= 64:
            for p in unmatched_files:
                if not remaining_tids:
                    break
                lines = self._read_rollout_lines(p)
                if not lines:
                    continue
                for raw in lines[:5]:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        continue
                    if isinstance(obj, dict) and obj.get("type") == "session_meta":
                        sid = str((obj.get("payload") or {}).get("id") or "")
                        if sid in remaining_tids:
                            files_by_tid[sid] = p
                            remaining_tids.discard(sid)
                        break

        to_delete: list[str] = []
        deleted_tokens = 0
        missing_files = 0
        unreadable_archives = 0
        unresolved_candidates = 0
        for tid, items in by_tid.items():
            p = files_by_tid.get(tid)
            if p is None:
                missing_files += 1
                unresolved_candidates += len(items)
                continue
            parsed = self._identify_inherited_tc_records(p)
            if parsed is None:
                unreadable_archives += 1
                unresolved_candidates += len(items)
                continue
            file_tid, has_auth_tid, observed_tc, inherited_records, has_corrupt_lines = parsed
            if not has_auth_tid or file_tid != tid or has_corrupt_lines:
                unresolved_candidates += len(items)
                continue
            for ev_id, ord_s, tot, occ_s in items:
                occ_dt = parse_strict_iso_utc(occ_s)
                occ_norm = format_utc(occ_dt) if occ_dt is not None else None
                recs = observed_tc.get(ord_s)
                if not recs:
                    unresolved_candidates += 1
                    continue
                if len(recs) > 1:
                    # Ambiguous duplicate ord_key within the same thread: NEVER auto-delete.
                    # Only treat as resolved when the DB row strictly matches a non-inherited record.
                    legit_match = any(
                        (not r_inh) and r_tot == tot and r_ts is not None and occ_norm is not None and r_ts == occ_norm
                        for r_tot, r_ts, r_inh in recs
                    )
                    if not legit_match:
                        unresolved_candidates += 1
                    continue
                rec_tot, rec_ts, rec_is_inh = recs[0]
                if rec_tot != tot or rec_ts is None or occ_norm is None or rec_ts != occ_norm:
                    unresolved_candidates += 1
                    continue
                if rec_is_inh:
                    inh_list = inherited_records.get(ord_s) or []
                    if len(inh_list) == 1 and inh_list[0] == (tot, occ_norm):
                        to_delete.append(ev_id)
                        deleted_tokens += tot
                    else:
                        unresolved_candidates += 1

        deleted = db.delete_events_and_rebuild(to_delete) if to_delete else 0
        return {
            "checked": len(tc_rows),
            "matched": len(to_delete),
            "deleted": deleted,
            "deleted_tokens": deleted_tokens if deleted > 0 else 0,
            "missing_files": missing_files,
            "unreadable_archives": unreadable_archives,
            "unresolved_candidates": unresolved_candidates,
        }

    def sync(self, db: UsageDatabase, backfill_days: int = 30) -> IngestBatchRequest:
        batch = IngestBatchRequest()
        if not self.home.exists():
            return batch

        cutoff_ts = cutoff_epoch_seconds(backfill_days)
        threads_meta, parent_map, meta_sig = self._get_threads_meta_cached()
        existing_cursors = db.get_cursors_by_prefix("codex:file:")
        updated_cursors: dict[str, str] = {}

        candidates_with_mtime: list[tuple[float, Path]] = []
        cursor_cache: dict[str, dict[str, Any]] = {}
        for sub in (self.home / "sessions", self.home / "archived_sessions"):
            if not sub.exists():
                continue
            for p in sub.rglob("*.jsonl"):
                try:
                    st_p = p.stat()
                except OSError:
                    continue
                ckey_p = f"codex:file:{str(p).lower()}"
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

        latest_rate_limit_obs: tuple[str, dict[str, Any]] | None = None
        any_running = False
        latest_agent_seen: str | None = None

        for path in candidates:
            ckey = f"codex:file:{str(path).lower()}"
            cur = cursor_cache.get(ckey, {})
            try:
                st = path.stat()
            except OSError:
                continue
            if is_cursor_up_to_date(cur, st):
                continue

            state = dict(cur.get("state") or {})
            thread_id = str(state.get("thread_id") or "")
            cwd = state.get("cwd")
            provider = str(state.get("provider") or "openai")
            cur_model = str(state.get("model") or "gpt-6.2-sol")
            cur_effort = state.get("effort")
            ctx_window = state.get("context_window")
            turn_index = int(state.get("turn_index") or 0)
            compaction_count = int(state.get("compaction_count") or 0)
            task_running = bool(state.get("running", False))
            pending_tools: list[str] = list(state.get("pending_tools") or [])
            last_event_ts_s: str | None = state.get("last_event_ts")
            last_tur_ordinal = int(state.get("last_tur_ordinal") or -999)
            if "had_events" in state:
                had_events = bool(state.get("had_events"))
            elif last_tur_ordinal != -999:
                had_events = True
            elif int(cur.get("offset") or 0) > 0:
                tid_probe = thread_id or self._extract_filename_thread_id(path.name)
                db_has = False
                if tid_probe:
                    with db.read_conn() as conn:
                        db_has = (
                            conn.execute(
                                "SELECT 1 FROM usage_events WHERE task_id = ? LIMIT 1",
                                (f"codex:{tid_probe}",),
                            ).fetchone()
                            is not None
                        )
                had_events = db_has or self._prefix_had_usage_events(path, int(cur.get("offset") or 0))
            else:
                had_events = False
            started_at: str | None = state.get("started_at")
            last_active_at: str | None = state.get("last_active_at")
            first_user_title: str = str(state.get("title") or "")

            file_had_events = False
            any_progress = False
            new_cur = cur

            for _chunk in range(100):
                prev_off = int(cur.get("offset") or 0)
                rows, new_cur = read_incremental_jsonl(path, cur)
                new_off = int(new_cur.get("offset") or 0)
                if new_off > prev_off or new_cur.get("eof") != cur.get("eof"):
                    any_progress = True
                if not rows:
                    cur = new_cur
                    if new_cur.get("eof") or new_off <= prev_off:
                        break
                    continue

                for line_no, obj in rows:
                    ts_raw = obj.get("timestamp")
                    ts_dt = parse_iso_utc(ts_raw) if ts_raw else datetime.now(timezone.utc)
                    ts_s = format_utc(ts_dt)
                    if started_at is None or (ts_s and ts_s < started_at):
                        started_at = ts_s
                    if last_active_at is None or (ts_s and ts_s > last_active_at):
                        last_active_at = ts_s

                    rtype = obj.get("type")
                    ordinal = obj.get("ordinal")
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

                    if rtype == "session_meta":
                        # Only take the FIRST session_meta.id as this rollout file's own thread_id;
                        # forked/subagent files emit a second inherited parent session_meta whose id is the parent's.
                        if payload.get("id") and not thread_id:
                            thread_id = str(payload["id"])
                        if payload.get("session_id") and thread_id and str(payload["session_id"]) != thread_id:
                            parent_map.setdefault(thread_id, str(payload["session_id"]))
                        if payload.get("cwd") and not cwd:
                            cwd = str(payload["cwd"])
                        if payload.get("model_provider"):
                            provider = str(payload["model_provider"])
                    elif rtype == "turn_context":
                        if payload.get("model"):
                            cur_model = str(payload["model"])
                        if payload.get("effort"):
                            cur_effort = str(payload["effort"])
                        if payload.get("cwd"):
                            cwd = str(payload["cwd"])
                        turn_index += 1
                        last_event_ts_s = ts_s
                    elif rtype == "compacted":
                        compaction_count += 1
                    elif rtype == "response_item":
                        ptype = payload.get("type")
                        if ptype in ("function_call", "custom_tool_call") and payload.get("name"):
                            pending_tools.append(str(payload["name"]))
                        elif ptype == "message" and payload.get("role") == "user" and not first_user_title:
                            content = payload.get("content")
                            if isinstance(content, list):
                                txt = " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
                            else:
                                txt = str(content or "")
                            cleaned = clean_title(txt)
                            if cleaned:
                                first_user_title = cleaned
                    elif rtype == "token_usage_record":
                        ev_tid = str(payload.get("thread_id") or thread_id or path.stem)
                        if not thread_id and payload.get("thread_id"):
                            thread_id = str(payload["thread_id"])
                        if payload.get("session_id") and str(payload["session_id"]) != ev_tid:
                            parent_map.setdefault(ev_tid, str(payload["session_id"]))
                        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                        in_raw = int(usage.get("input_tokens") or 0)
                        cached = int(usage.get("cached_input_tokens") or 0)
                        cwrite = int(usage.get("cache_write_input_tokens") or 0)
                        out_t = int(usage.get("output_tokens") or 0)
                        reas = int(usage.get("reasoning_output_tokens") or 0)
                        in_uncached = max(0, in_raw - cached)
                        tot = in_uncached + cached + cwrite + out_t
                        if tot <= 0:
                            continue

                        resp_id = payload.get("response_id")
                        tid_eff = ev_tid
                        ord_key = ordinal if ordinal is not None else line_no
                        ev_id = f"codex:{resp_id}" if resp_id else f"codex:{tid_eff}:{ord_key}"

                        dur_ms = None
                        dur_q = "unavailable"
                        if last_event_ts_s:
                            diff = int((ts_dt - parse_iso_utc(last_event_ts_s)).total_seconds() * 1000)
                            if 100 <= diff <= 300_000:
                                dur_ms = diff
                                dur_q = "estimated"
                        last_event_ts_s = ts_s

                        parent_tid = parent_map.get(tid_eff)
                        call_cat = "subagent" if parent_tid else "conversation"

                        batch.events.append(
                            UsageEventIn(
                                event_id=ev_id,
                                agent_id="codex",
                                task_id=f"codex:{tid_eff}",
                                account_id=None,
                                provider=provider,
                                model_raw=cur_model,
                                call_category=call_cat,
                                thinking_effort=cur_effort,
                                turn_index=turn_index or None,
                                input_uncached=in_uncached,
                                cache_read=cached,
                                cache_write=cwrite,
                                output_total=out_t,
                                reasoning_tokens=reas,
                                total_tokens=tot,
                                context_tokens=in_raw,
                                context_window=ctx_window,
                                duration_ms=dur_ms,
                                duration_quality=dur_q,
                                status="ok",
                                tool_calls_count=len(pending_tools),
                                tool_names=pending_tools[:20],
                                occurred_at=ts_s or format_utc(datetime.now(timezone.utc)),
                            )
                        )
                        pending_tools = []
                        if isinstance(ordinal, int):
                            last_tur_ordinal = ordinal
                        elif last_tur_ordinal == -999:
                            last_tur_ordinal = -1
                        had_events = True
                        file_had_events = True

                    elif rtype == "event_msg":
                        ptype = payload.get("type")
                        if ptype == "task_started":
                            task_running = True
                            last_event_ts_s = ts_s
                        elif ptype == "task_complete":
                            task_running = False
                        elif ptype == "token_count":
                            info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                            if info.get("model_context_window"):
                                ctx_window = int(info["model_context_window"])
                            # Fallback for older rollouts lacking token_usage_record
                            last_u = info.get("last_token_usage")
                            is_dup_with_tur = isinstance(ordinal, int) and abs(ordinal - last_tur_ordinal) <= 3
                            if isinstance(last_u, dict) and not is_dup_with_tur and last_tur_ordinal == -999:
                                in_raw = int(last_u.get("input_tokens") or 0)
                                cached = int(last_u.get("cached_input_tokens") or 0)
                                cwrite = int(last_u.get("cache_write_input_tokens") or 0)
                                out_t = int(last_u.get("output_tokens") or 0)
                                reas = int(last_u.get("reasoning_output_tokens") or 0)
                                in_uncached = max(0, in_raw - cached)
                                tot = in_uncached + cached + cwrite + out_t
                                tot_u = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                                cum_tot = int(tot_u.get("total_tokens") or 0)
                                is_inherited_snapshot = (
                                    (not task_running)
                                    and (not had_events)
                                    and (cum_tot > tot or compaction_count > 0)
                                )
                                if tot > 0 and not is_inherited_snapshot:
                                    tid_eff = thread_id or path.stem
                                    ord_key = ordinal if ordinal is not None else line_no
                                    batch.events.append(
                                        UsageEventIn(
                                            event_id=f"codex:tc:{tid_eff}:{ord_key}",
                                            agent_id="codex",
                                            task_id=f"codex:{tid_eff}",
                                            account_id=None,
                                            provider=provider,
                                            model_raw=cur_model,
                                            call_category="subagent" if parent_map.get(tid_eff) else "conversation",
                                            thinking_effort=cur_effort,
                                            turn_index=turn_index or None,
                                            input_uncached=in_uncached,
                                            cache_read=cached,
                                            cache_write=cwrite,
                                            output_total=out_t,
                                            reasoning_tokens=reas,
                                            total_tokens=tot,
                                            context_tokens=in_raw,
                                            context_window=ctx_window,
                                            status="ok",
                                            occurred_at=ts_s or format_utc(datetime.now(timezone.utc)),
                                        )
                                    )
                                    had_events = True
                                    file_had_events = True

                            rl = payload.get("rate_limits")
                            if isinstance(rl, dict) and ts_s:
                                if latest_rate_limit_obs is None or ts_s > latest_rate_limit_obs[0]:
                                    latest_rate_limit_obs = (ts_s, rl)

                cur = new_cur
                if new_cur.get("eof") or new_off <= prev_off:
                    break

            if not any_progress and not file_had_events:
                continue

            tid_eff = thread_id or path.stem
            tmeta = threads_meta.get(tid_eff) or {}
            title = str(tmeta.get("title") or tmeta.get("name") or "").strip() or first_user_title
            if tmeta.get("cwd") and not cwd:
                cwd = str(tmeta["cwd"])
            if tmeta.get("model") and cur_model == "gpt-6.2-sol":
                cur_model = str(tmeta["model"])

            parent_tid = parent_map.get(tid_eff)
            sub_nick = tmeta.get("agent_nickname")
            if parent_tid and sub_nick and not title:
                title = f"子任务 · {sub_nick}"
            proj_name = self.resolve_codex_project_name(tid_eff, cwd, threads_meta, parent_map)

            if file_had_events or tid_eff in threads_meta:
                batch.tasks.append(
                    TaskUpsert(
                        task_id=f"codex:{tid_eff}",
                        agent_id="codex",
                        sub_agent_name=str(sub_nick) if sub_nick else None,
                        trigger_source="subagent" if parent_tid else "user",
                        parent_task_id=f"codex:{parent_tid}" if parent_tid else None,
                        title=title,
                        status="running" if task_running else "completed",
                        active_model=cur_model,
                        workspace_path=cwd,
                        project_name=proj_name,
                        compaction_count=compaction_count,
                        started_at=started_at,
                        last_active_at=last_active_at,
                        ended_at=None if task_running else last_active_at,
                    )
                )
                if task_running:
                    any_running = True
                if last_active_at and (latest_agent_seen is None or last_active_at > latest_agent_seen):
                    latest_agent_seen = last_active_at

            new_cur["state"] = {
                "thread_id": tid_eff,
                "cwd": cwd,
                "provider": provider,
                "model": cur_model,
                "effort": cur_effort,
                "context_window": ctx_window,
                "turn_index": turn_index,
                "compaction_count": compaction_count,
                "running": task_running,
                "pending_tools": pending_tools[-10:],
                "last_event_ts": last_event_ts_s,
                "last_tur_ordinal": last_tur_ordinal,
                "had_events": had_events,
                "started_at": started_at,
                "last_active_at": last_active_at,
                "title": first_user_title,
            }
            updated_cursors[ckey] = json.dumps(new_cur, ensure_ascii=False)

        codex_acct_id = db._resolve_account_id("codex", "openai-codex", None)

        # Emit latest embedded rate_limits snapshot
        if latest_rate_limit_obs:
            obs_ts, rl = latest_rate_limit_obs
            plan_type = rl.get("plan_type") or "pro"
            for slot_key in ("primary", "secondary"):
                slot = rl.get(slot_key)
                if not isinstance(slot, dict):
                    continue
                used_pct = float(slot.get("used_percent") or 0.0)
                win_min = int(slot.get("window_minutes") or 0)
                if win_min >= 10000:
                    win_name = "7d_weekly"
                elif win_min >= 240:
                    win_name = "5h_rolling"
                else:
                    win_name = f"{win_min}m_window" if win_min else slot_key
                resets_raw = slot.get("resets_at")
                # Support both numeric Unix epoch (seconds or ms) emitted by Codex rate_limits and strict ISO-UTC strings.
                resets_s: str | None = None
                if isinstance(resets_raw, (int, float)) and not isinstance(resets_raw, bool):
                    epoch_val = float(resets_raw)
                    if epoch_val > 1e12:
                        epoch_val /= 1000.0
                    if epoch_val >= 1_000_000_000.0:
                        try:
                            resets_s = format_utc(datetime.fromtimestamp(epoch_val, tz=timezone.utc))
                        except (OSError, OverflowError, ValueError):
                            resets_s = None
                elif isinstance(resets_raw, str):
                    resets_s = format_utc(parse_strict_iso_utc(resets_raw))
                raw_remaining = round(100.0 - used_pct, 2)
                snap = QuotaSnapshotIn(
                    account_id=codex_acct_id,
                    window_name=win_name,
                    used_value=round(used_pct, 2),
                    limit_value=100.0,
                    remaining_value=raw_remaining,
                    unit="percent",
                    resets_at=resets_s,
                    source_kind="embedded_log",
                    observed_at=obs_ts,
                    extra={"plan_type": plan_type, "window_minutes": win_min, "limit_id": rl.get("limit_id")},
                )
                verdict = evaluate_quota_snapshot(snap.model_dump(), None, [])
                if verdict["evidence_state"] != "stable":
                    snap.extra["evidence_state"] = verdict["evidence_state"]
                    snap.extra["evidence_reason"] = verdict["evidence_reason"]
                batch.quotas.append(snap)
            credits = rl.get("credits")
            if isinstance(credits, dict) and credits.get("has_credits"):
                try:
                    bal = float(credits.get("balance") or 0)
                    batch.quotas.append(
                        QuotaSnapshotIn(
                            account_id=codex_acct_id,
                            window_name="credits_balance",
                            used_value=0.0,
                            limit_value=None,
                            remaining_value=bal,
                            unit="credits",
                            source_kind="embedded_log",
                            observed_at=obs_ts,
                            extra={"unlimited": bool(credits.get("unlimited"))},
                        )
                    )
                except ValueError:
                    pass

        if latest_agent_seen:
            batch.agents.append(
                AgentUpsert(
                    agent_id="codex",
                    display_name="Codex",
                    platform="codex",
                    status="running" if any_running else "idle",
                    last_seen_at=latest_agent_seen,
                )
            )

        if updated_cursors:
            batch.cursors.update(updated_cursors)

        if meta_sig != self._last_meta_sig:
            self.sync_project_names(db, threads_meta=threads_meta, parent_map=parent_map)
            self._last_meta_sig = meta_sig

        return batch
