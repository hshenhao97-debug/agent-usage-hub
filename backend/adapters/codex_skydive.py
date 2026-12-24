"""Read-only Codex Skydive observer: plaintext task metadata + 7d_weekly quota_delta_est attribution.

Strictly NEVER decrypts encrypted history_items ciphertext and NEVER writes synthetic token
events into usage_events. All output lives in isolated skydive_windows / skydive_tasks tables.
"""
from __future__ import annotations

import json
import os
import sqlite3
import statistics
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..config import format_utc, parse_iso_utc, to_local_date_hour
from ..db import UsageDatabase
from .base import clean_title
from ._sqlite_guard import read_sqlite_snapshot, sqlite_file_signature

BURST_GAP_SECONDS = 90 * 60  # 90 minutes separates distinct Skydive bursts
WEEKS_PER_MONTH = 4.33


def _epoch_to_utc(val: Any) -> datetime | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if fv <= 1_000_000_000:
        return None
    if fv > 1e12:
        fv /= 1000.0
    try:
        return datetime.fromtimestamp(fv, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


class CodexSkydiveObserver:
    """Strictly read-only metadata & quota-delta observer for ~/.codex/skydive/**/primary.sqlite3."""

    def __init__(self, codex_home: Path | None = None):
        env_home = os.environ.get("CODEX_HOME", "").strip()
        self.codex_home = codex_home or (Path(env_home) if env_home else (Path.home() / ".codex"))
        self.skydive_root = self.codex_home / "skydive"
        self._last_sig: tuple[tuple[str, int, int, int, int], ...] | None = None

    def discover_databases(self) -> list[Path]:
        if not self.skydive_root.is_dir():
            return []
        found: list[Path] = []
        try:
            for p in sorted(self.skydive_root.rglob("primary.sqlite3")):
                if p.is_file():
                    found.append(p)
        except OSError:
            return []
        return found

    def files_signature(self) -> tuple[tuple[str, int, int, int, int], ...]:
        dbs = self.discover_databases()
        return tuple((str(p), *sqlite_file_signature(p)) for p in dbs)

    @staticmethod
    def _read_single_db(db_path: Path) -> tuple[list[dict[str, Any]], list[tuple[float, str]], bool]:
        """Read ONLY plaintext task metadata and history_items (id, kind, created); NEVER touch ciphertext."""

        def _reader(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[tuple[float, str]]]:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            tasks_out: list[dict[str, Any]] = []
            if "tasks" in tables:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
                sel = [c for c in ("id", "record", "wire_bytes") if c in cols]
                if "id" in sel and "record" in sel:
                    wb_sql = ", wire_bytes" if "wire_bytes" in sel else ", 0 AS wire_bytes"
                    for r in conn.execute(f"SELECT id, record{wb_sql} FROM tasks ORDER BY id ASC").fetchall():
                        raw_rec = r["record"]
                        if isinstance(raw_rec, memoryview):
                            raw_rec = bytes(raw_rec)
                        obj: dict[str, Any] = {}
                        if isinstance(raw_rec, (bytes, bytearray)):
                            try:
                                parsed = json.loads(raw_rec.decode("utf-8", errors="ignore"))
                                if isinstance(parsed, dict):
                                    obj = parsed
                            except Exception:
                                obj = {}
                        elif isinstance(raw_rec, str):
                            try:
                                parsed = json.loads(raw_rec)
                                if isinstance(parsed, dict):
                                    obj = parsed
                            except Exception:
                                obj = {}
                        # Skip if a future version encrypts tasks.record itself
                        if "ciphertext" in obj or "sealed" in obj or "encrypted" in obj:
                            obj = {}
                        tasks_out.append(
                            {
                                "raw_id": int(r["id"]),
                                "title": clean_title(obj.get("title"), max_len=160),
                                "request": clean_title(obj.get("request"), max_len=220),
                                "created": obj.get("created"),
                                "changed": obj.get("changed"),
                                "activated": obj.get("activated"),
                                "last_accessed": obj.get("last_accessed"),
                                "wire_bytes": int(r["wire_bytes"] or 0),
                            }
                        )

            hist_out: list[tuple[float, str]] = []
            if "history_items" in tables:
                hcols = {r[1] for r in conn.execute("PRAGMA table_info(history_items)").fetchall()}
                if "created" in hcols:
                    kind_sql = "kind" if "kind" in hcols else "'unknown' AS kind"
                    for r in conn.execute(f"SELECT created, {kind_sql} FROM history_items ORDER BY created ASC").fetchall():
                        dt = _epoch_to_utc(r["created"])
                        if dt is not None:
                            hist_out.append((dt.timestamp(), str(r["kind"] or "unknown")))
            return tasks_out, hist_out

        res, state, _reason = read_sqlite_snapshot(db_path, _reader)
        if state != "stable" or res is None:
            return [], [], False
        return res[0], res[1], True

    @staticmethod
    def _estimate_codex_monthly_fee_usd(db: UsageDatabase, account_id: str) -> float:
        with db.read_conn() as conn:
            row = conn.execute(
                "SELECT currency, config_json FROM accounts WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        if not row:
            return 0.0
        try:
            cfg = json.loads(row["config_json"] or "{}")
        except Exception:
            cfg = {}
        cur = str(cfg.get("fee_currency") or row["currency"] or "USD").upper()
        fee = float(cfg.get("monthly_fee") or 0.0)
        if fee <= 0:
            periods = cfg.get("billing_periods")
            if isinstance(periods, list) and periods:
                for bp in reversed(periods):
                    if isinstance(bp, dict) and float(bp.get("monthly_fee") or 0.0) > 0:
                        fee = float(bp["monthly_fee"])
                        cur = str(bp.get("currency") or cur).upper()
                        break
        return db.pricing.to_usd(fee, cur) if fee > 0 else 0.0

    @staticmethod
    def _calibrate_usd_per_1pct(
        conn: sqlite3.Connection,
        account_id: str,
        excluded_spans: list[tuple[float, float]],
    ) -> tuple[float, float, float, int]:
        """Calibrate empirical (low, mid, high, sample_count) equiv_usd per 1% of Codex 7d_weekly quota."""
        snaps = conn.execute(
            """
            SELECT observed_at, used_value, resets_at
            FROM quota_snapshots
            WHERE account_id = ? AND window_name = '7d_weekly'
              AND source_kind IN ('embedded_log', 'exact_api')
              AND COALESCE(evidence_state, 'stable') = 'stable'
            ORDER BY observed_at ASC
            """,
            (account_id,),
        ).fetchall()
        if len(snaps) < 2:
            return 0.0, 0.0, 0.0, 0

        # Group snapshots by resets_at cycle, then find clean non-Skydive steps >= 2%
        ratios: list[float] = []
        anchor = snaps[0]
        for cur in snaps[1:]:
            if str(cur["resets_at"] or "") != str(anchor["resets_at"] or ""):
                anchor = cur
                continue
            delta_pct = float(cur["used_value"] or 0.0) - float(anchor["used_value"] or 0.0)
            if delta_pct < 2.0:
                if delta_pct < 0:
                    anchor = cur
                continue
            t0 = parse_iso_utc(anchor["observed_at"]).timestamp()
            t1 = parse_iso_utc(cur["observed_at"]).timestamp()
            overlaps_skydive = any(not (t1 < s0 - 600 or t0 > s1 + 600) for s0, s1 in excluded_spans)
            if not overlaps_skydive and t1 > t0:
                ev_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(cost_usd), 0.0) AS equiv_usd
                    FROM usage_events
                    WHERE agent_id = 'codex' AND occurred_at >= ? AND occurred_at <= ?
                    """,
                    (anchor["observed_at"], cur["observed_at"]),
                ).fetchone()
                eq = float(ev_row["equiv_usd"] or 0.0) if ev_row else 0.0
                if eq > 0.05:
                    ratios.append(eq / delta_pct)
            anchor = cur

        if not ratios:
            return 0.0, 0.0, 0.0, 0
        ratios.sort()
        mid = statistics.median(ratios)
        if len(ratios) >= 4:
            q1 = ratios[len(ratios) // 4]
            q3 = ratios[(3 * len(ratios)) // 4]
            low = min(q1, mid)
            high = max(q3, mid)
        else:
            low = mid * 0.75
            high = mid * 1.25
        return round(low, 4), round(mid, 4), round(high, 4), len(ratios)

    def collect(self, db: UsageDatabase) -> dict[str, Any]:
        """Collect read-only Skydive activity windows & task metadata with quota_delta_est attribution."""
        db_paths = self.discover_databases()
        if not db_paths:
            return {
                "available": False,
                "source_kind": "quota_delta_est",
                "database_count": 0,
                "windows": [],
                "tasks": [],
            }

        account_id = db.resolve_account_for_quota("codex_embedded", fallback="codex-pro") or "codex-pro"
        monthly_fee_usd = self._estimate_codex_monthly_fee_usd(db, account_id)

        raw_windows: list[dict[str, Any]] = []
        raw_tasks: list[dict[str, Any]] = []

        for dbp in db_paths:
            scope_id = dbp.parent.name[:16] or "default"
            t_rows, h_rows, ok = self._read_single_db(dbp)
            if not ok:
                continue

            # Collect all timestamps for burst clustering
            all_ts: list[tuple[float, str | None]] = [(ts, kind) for ts, kind in h_rows]
            task_ts_map: dict[int, tuple[float | None, float | None]] = {}
            for tr in t_rows:
                dts = [
                    dt.timestamp()
                    for dt in (
                        _epoch_to_utc(tr["created"]),
                        _epoch_to_utc(tr["changed"]),
                        _epoch_to_utc(tr["activated"]),
                        _epoch_to_utc(tr["last_accessed"]),
                    )
                    if dt is not None
                ]
                t_min = min(dts) if dts else None
                t_max = max(dts) if dts else None
                task_ts_map[tr["raw_id"]] = (t_min, t_max)
                if t_min is not None:
                    all_ts.append((t_min, None))
                if t_max is not None and t_max != t_min:
                    all_ts.append((t_max, None))

            if not all_ts:
                continue
            all_ts.sort(key=lambda x: x[0])

            # Group into contiguous burst windows separated by > BURST_GAP_SECONDS
            bursts: list[dict[str, Any]] = []
            cur_b: dict[str, Any] | None = None
            for ts, kind in all_ts:
                if cur_b is None or (ts - cur_b["end_ts"]) > BURST_GAP_SECONDS:
                    cur_b = {
                        "scope_id": scope_id,
                        "start_ts": ts,
                        "end_ts": ts,
                        "history_item_count": 0,
                        "kinds": Counter(),
                    }
                    bursts.append(cur_b)
                else:
                    if ts > cur_b["end_ts"]:
                        cur_b["end_ts"] = ts
                if kind is not None:
                    cur_b["history_item_count"] += 1
                    cur_b["kinds"][kind] += 1

            # Assign window_ids and map tasks to their burst window
            for b in bursts:
                s_dt = datetime.fromtimestamp(b["start_ts"], tz=timezone.utc)
                e_dt = datetime.fromtimestamp(b["end_ts"], tz=timezone.utc)
                s_iso = format_utc(s_dt) or ""
                e_iso = format_utc(e_dt) or ""
                ld, _ = to_local_date_hour(s_dt, db.timezone_name)
                b["window_id"] = f"skydive:{scope_id[:8]}:{s_iso[:16]}"
                b["start_at"] = s_iso
                b["end_at"] = e_iso
                b["local_date"] = ld
                b["task_count"] = 0

            # Map tasks to best-matching burst window
            for tr in t_rows:
                t_min, t_max = task_ts_map.get(tr["raw_id"], (None, None))
                target_b = bursts[-1]
                if t_min is not None:
                    best_dist = float("inf")
                    for b in bursts:
                        if b["start_ts"] - 300 <= t_min <= b["end_ts"] + 300:
                            target_b = b
                            break
                        dist = min(abs(t_min - b["start_ts"]), abs(t_min - b["end_ts"]))
                        if dist < best_dist:
                            best_dist = dist
                            target_b = b
                target_b["task_count"] += 1
                c_dt = datetime.fromtimestamp(t_min, tz=timezone.utc) if t_min else datetime.fromtimestamp(target_b["start_ts"], tz=timezone.utc)
                u_dt = datetime.fromtimestamp(t_max, tz=timezone.utc) if t_max else c_dt
                ld, _ = to_local_date_hour(u_dt, db.timezone_name)
                display_title = tr["title"] or tr["request"] or f"Skydive Task #{tr['raw_id']}"
                raw_tasks.append(
                    {
                        "task_id": f"skydive:{scope_id[:8]}:{tr['raw_id']}",
                        "window_id": target_b["window_id"],
                        "scope_id": scope_id,
                        "title": display_title[:220],
                        "request_preview": tr["request"][:220],
                        "created_at": format_utc(c_dt) or "",
                        "updated_at": format_utc(u_dt) or "",
                        "local_date": ld,
                        "wire_bytes": tr["wire_bytes"],
                        "history_item_count": 0,
                    }
                )
            raw_windows.extend(bursts)

        excluded_spans = [(w["start_ts"], w["end_ts"]) for w in raw_windows]
        now_s = format_utc(datetime.now(timezone.utc)) or ""

        windows_out: list[dict[str, Any]] = []
        with db.read_conn() as conn:
            low_rate, mid_rate, high_rate, cal_samples = self._calibrate_usd_per_1pct(
                conn, account_id, excluded_spans
            )
            for w in raw_windows:
                s_dt = datetime.fromtimestamp(w["start_ts"], tz=timezone.utc)
                e_dt = datetime.fromtimestamp(w["end_ts"], tz=timezone.utc)
                pre_lo = format_utc(s_dt - timedelta(hours=24))
                pre_hi = format_utc(s_dt + timedelta(minutes=15))
                post_lo = format_utc(e_dt - timedelta(minutes=15))
                post_hi = format_utc(e_dt + timedelta(hours=6))

                before_snap = conn.execute(
                    """
                    SELECT observed_at, used_value, resets_at
                    FROM quota_snapshots
                    WHERE account_id = ? AND window_name = '7d_weekly'
                      AND source_kind IN ('embedded_log', 'exact_api')
                      AND COALESCE(evidence_state, 'stable') = 'stable'
                      AND observed_at BETWEEN ? AND ?
                    ORDER BY observed_at DESC LIMIT 1
                    """,
                    (account_id, pre_lo, pre_hi),
                ).fetchone()

                after_snap = conn.execute(
                    """
                    SELECT observed_at, used_value, resets_at
                    FROM quota_snapshots
                    WHERE account_id = ? AND window_name = '7d_weekly'
                      AND source_kind IN ('embedded_log', 'exact_api')
                      AND COALESCE(evidence_state, 'stable') = 'stable'
                      AND observed_at BETWEEN ? AND ?
                    ORDER BY observed_at ASC LIMIT 1
                    """,
                    (account_id, post_lo, post_hi),
                ).fetchone()

                ev_start = before_snap["observed_at"] if before_snap else w["start_at"]
                ev_end = after_snap["observed_at"] if after_snap else w["end_at"]
                ev_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(total_tokens), 0) AS tok,
                           COALESCE(SUM(cost_usd), 0.0) AS equiv_usd
                    FROM usage_events
                    WHERE agent_id = 'codex' AND occurred_at >= ? AND occurred_at <= ?
                    """,
                    (ev_start, ev_end),
                ).fetchone()
                conc_tok = int(ev_row["tok"] or 0) if ev_row else 0
                conc_eq = round(float(ev_row["equiv_usd"] or 0.0), 4) if ev_row else 0.0

                q_before = float(before_snap["used_value"]) if before_snap else None
                q_after = float(after_snap["used_value"]) if after_snap else None
                raw_delta: float | None = None
                conc_est_pct = 0.0
                sd_delta: float | None = None
                est_sub_cash = 0.0
                est_eq_low = 0.0
                est_eq_high = 0.0
                note_parts: list[str] = []

                if before_snap and after_snap:
                    same_cycle = str(before_snap["resets_at"] or "") == str(after_snap["resets_at"] or "")
                    if not same_cycle:
                        note_parts.append("窗口跨越周额度重置，跳过百分比差分（仅保留活动时间线）")
                    else:
                        raw_delta = round(max(0.0, q_after - q_before), 2)
                        if mid_rate > 0 and conc_eq > 0:
                            conc_est_pct = round(min(raw_delta, conc_eq / mid_rate), 2)
                        sd_delta = round(max(0.0, raw_delta - conc_est_pct), 2)
                        if monthly_fee_usd > 0 and sd_delta > 0:
                            est_sub_cash = round(monthly_fee_usd * (sd_delta / (100.0 * WEEKS_PER_MONTH)), 4)
                        if low_rate > 0 and high_rate > 0 and sd_delta > 0:
                            est_eq_low = round(sd_delta * low_rate, 2)
                            est_eq_high = round(sd_delta * high_rate, 2)
                        note_parts.append(
                            f"基于 codex-pro 7d_weekly 官方快照差分：{q_before:.0f}% → {q_after:.0f}%（+{raw_delta:.1f}pp），"
                            f"扣除同期常规 Codex 日志消耗（约 {conc_est_pct:.1f}pp）后净归因 Skydive 约 {sd_delta:.1f}pp"
                        )
                        if cal_samples > 0:
                            note_parts.append(f"校准样本 {cal_samples} 段非 Skydive 周期（每 1% 约 ${low_rate:.2f}–${high_rate:.2f}）")
                else:
                    note_parts.append("缺少窗口前后完整 7d_weekly 官方快照锚点，仅展示只读活动时间线")

                windows_out.append(
                    {
                        "window_id": w["window_id"],
                        "account_id": account_id,
                        "scope_id": w["scope_id"],
                        "start_at": w["start_at"],
                        "end_at": w["end_at"],
                        "local_date": w["local_date"],
                        "task_count": int(w["task_count"]),
                        "history_item_count": int(w["history_item_count"]),
                        "kinds_json": json.dumps(dict(w["kinds"]), ensure_ascii=False),
                        "quota_before_pct": q_before,
                        "quota_after_pct": q_after,
                        "raw_delta_pct": raw_delta,
                        "concurrent_codex_tokens": conc_tok,
                        "concurrent_codex_equiv_usd": conc_eq,
                        "concurrent_codex_est_pct": conc_est_pct,
                        "skydive_delta_pct": sd_delta,
                        "est_sub_cash_alloc_usd": est_sub_cash,
                        "est_equiv_usd_low": est_eq_low,
                        "est_equiv_usd_high": est_eq_high,
                        "calibration_note": "；".join(note_parts),
                        "updated_at": now_s,
                    }
                )

        return {
            "available": True,
            "source_kind": "quota_delta_est",
            "database_count": len(db_paths),
            "windows": windows_out,
            "tasks": raw_tasks,
        }

    def sync(self, db: UsageDatabase, *, force: bool = False) -> dict[str, Any]:
        sig = self.files_signature()
        if not sig:
            return {"available": False, "written_windows": 0, "written_tasks": 0}
        if not force and sig == self._last_sig:
            return {"available": True, "skipped": True, "written_windows": 0, "written_tasks": 0}
        collected = self.collect(db)
        if not collected.get("available"):
            return {"available": False, "written_windows": 0, "written_tasks": 0}
        res = db.replace_skydive_observations(collected["windows"], collected["tasks"])
        self._last_sig = sig
        return {"available": True, **res}
