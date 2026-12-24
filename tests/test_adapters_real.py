"""Phase 2 & 3 real-machine verification: sync all 4 local platforms and cross-check raw logs with 0-error tolerance."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from backend.adapters.kimi import resolve_kimi_work_home
from backend.aggregator import UsageAggregator
from backend.collector_manager import CollectorManager
from backend.config import load_config
from backend.db import UsageDatabase
from backend.pricing import PricingEngine
from backend.sse import SSEBroadcaster


def test_real_four_platform_sync_and_reconciliation(tmp_path: Path):
    required_paths = [
        Path.home() / ".hanako" / "usage-ledger.sqlite",
        Path.home() / ".codex" / "sessions",
        Path.home() / ".gemini" / "antigravity" / "brain",
        resolve_kimi_work_home() / "sessions",
    ]
    if not all(p.exists() for p in required_paths):
        pytest.skip("Real local agent home directories are not present (CI / anonymous clone environment).")

    cfg = load_config(tmp_path)
    # Use 7-day backfill in test for fast thorough validation
    cfg["collector"]["backfill_days"] = 7
    pricing = PricingEngine(tmp_path)
    db = UsageDatabase(data_dir=tmp_path, timezone_name="Asia/Shanghai", pricing=pricing)
    db.sync_accounts_from_config(cfg.get("accounts") or [])
    agg = UsageAggregator(db)
    broadcaster = SSEBroadcaster()

    mgr = CollectorManager(db=db, cfg=cfg, broadcaster=broadcaster, aggregator=agg)
    test_start_ts = time.time()

    t0 = time.perf_counter()
    s1 = mgr.sync_once(include_quotas=True)
    dt1 = time.perf_counter() - t0
    print(f"\n[Sync #1 in {dt1:.2f}s] summary={json.dumps(s1, ensure_ascii=False)}")

    # Verify zero adapter errors
    for aid, st in s1["adapters"].items():
        assert "error" not in st, f"Adapter {aid} failed: {st}"

    # Verify all 4 platforms ingested real events
    with db.read_conn() as conn:
        counts = dict(conn.execute("SELECT agent_id, COUNT(*) FROM usage_events GROUP BY agent_id").fetchall())
        print("[Events by agent_id]", counts)
        assert counts.get("hanako", 0) > 0, "Expected Hanako events"
        assert counts.get("codex", 0) > 0, "Expected Codex events"
        assert counts.get("antigravity", 0) > 0, "Expected Antigravity events"
        cutoff_7d = time.time() - 7 * 86400
        kimi_recent = any(
            p.stat().st_mtime >= cutoff_7d
            for root in (resolve_kimi_work_home() / "sessions", Path.home() / ".kimi-code" / "sessions")
            if root.is_dir()
            for p in root.rglob("*.jsonl")
        )
        if kimi_recent:
            assert (counts.get("kimi-work", 0) + counts.get("kimi-code", 0)) > 0, "Expected Kimi events"
        assert counts.get("claude", 0) > 0, "Expected Claude historical events"

    # Second sync must be fast and idempotent (0 or minimal live delta)
    t1 = time.perf_counter()
    s2 = mgr.sync_once(include_quotas=False)
    dt2 = time.perf_counter() - t1
    print(f"[Sync #2 in {dt2:.3f}s] summary={json.dumps(s2, ensure_ascii=False)}")
    assert dt2 < 5.0

    # --- RECONCILIATION CHECK 1: Hanako latest 5 settled entries in usage-ledger.sqlite ---
    hana_ledger = Path.home() / ".hanako" / "usage-ledger.sqlite"
    if hana_ledger.is_file():
        synced_order_s = db.get_cursor("hanako:ledger:last_entry_order")
        max_synced_order = int(synced_order_s) if (synced_order_s and synced_order_s.isdigit()) else 0
        hconn = sqlite3.connect(f"file:{hana_ledger}?mode=ro", uri=True)
        hrows = hconn.execute(
            "SELECT request_id, entry_json FROM usage_entries WHERE entry_order <= ? ORDER BY entry_order DESC LIMIT 5",
            (max_synced_order,),
        ).fetchall()
        hconn.close()
        with db.read_conn() as conn:
            for req_id, ej_s in hrows:
                ej = json.loads(ej_s)
                expected_tot = int((ej.get("usage") or {}).get("totalTokens") or 0)
                got = conn.execute(
                    "SELECT total_tokens, input_uncached, cache_read, cache_write, output_total FROM usage_events WHERE event_id = ?",
                    (f"hanako:{req_id}",),
                ).fetchone()
                assert got is not None, f"Missing hanako event {req_id}"
                assert int(got["total_tokens"]) == expected_tot, f"Hanako mismatch for {req_id}: {dict(got)} vs {expected_tot}"
        print("[Reconcile Hanako] 5/5 latest ledger rows matched with 0 error.")

    # --- RECONCILIATION CHECK 2: Antigravity latest settled non-forked transcript ---
    from backend.adapters.antigravity import extract_antigravity_fork_ancestors

    ag_home = Path.home() / ".gemini" / "antigravity"
    fork_ancestors = extract_antigravity_fork_ancestors(ag_home)
    ag_logs = sorted(
        (ag_home / "brain").glob("*/.system_generated/logs/transcript.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    non_fork_logs = [
        p for p in ag_logs
        if not fork_ancestors.get(p.parents[2].name) and p.stat().st_mtime < test_start_ts - 15
    ]
    target_log = non_fork_logs[0] if non_fork_logs else None
    if target_log is not None:
        cid = target_log.parents[2].name
        raw_tot = 0
        seen_steps: set[str] = set()
        for line_no, line in enumerate(target_log.open(encoding="utf-8", errors="ignore"), start=1):
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("type") in ("PLANNER_RESPONSE", "CHECKPOINT"):
                in_u = int(o.get("input_tokens") or 0)
                cr = int(o.get("cache_read_tokens") or 0)
                out_t = int(o.get("output_tokens") or 0)
                tot = in_u + cr + out_t
                if tot <= 0:
                    continue
                step_idx = o.get("step_index")
                step_part = str(step_idx if step_idx is not None else line_no)
                if step_part in seen_steps:
                    continue
                seen_steps.add(step_part)
                raw_tot += tot
        if raw_tot > 0:
            detail = agg.get_task_detail(f"antigravity:{cid}", include_children=False)
            assert detail is not None
            assert detail["totals"]["total_tokens"] == raw_tot, f"AG mismatch: {detail['totals']['total_tokens']} vs {raw_tot}"
            print(f"[Reconcile Antigravity] conv={cid[:8]} matched raw={raw_tot} with 0 error.")

    # --- RECONCILIATION CHECK 3: Kimi Work latest settled wire.jsonl (within 7d backfill window) ---
    kw_files = sorted(
        (
            p
            for p in (resolve_kimi_work_home() / "sessions").rglob("wire.jsonl")
            if cutoff_7d <= p.stat().st_mtime < test_start_ts - 15
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if kw_files:
        kf = kw_files[0]
        sess_dir = kf.parents[2]
        st_f = sess_dir / "state.json"
        sid = json.loads(st_f.read_text(encoding="utf-8", errors="ignore")).get("id") if st_f.is_file() else sess_dir.name
        raw_tot = 0
        for line in kf.open(encoding="utf-8", errors="ignore"):
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("type") == "usage.record":
                u = o.get("usage") or {}
                raw_tot += int(u.get("inputOther") or 0) + int(u.get("inputCacheRead") or 0) + int(u.get("inputCacheCreation") or 0) + int(u.get("output") or 0)
        if raw_tot > 0:
            detail = agg.get_task_detail(f"kimi-work:{sid}", include_children=False)
            assert detail is not None
            assert detail["totals"]["total_tokens"] == raw_tot, f"Kimi mismatch: {detail['totals']['total_tokens']} vs {raw_tot}"
            print(f"[Reconcile Kimi Work] session={sid[:12]} matched raw={raw_tot} with 0 error.")

    # --- RECONCILIATION CHECK 4: Codex latest settled rollout file ---
    codex_files = sorted(
        (p for p in (Path.home() / ".codex" / "sessions").rglob("*.jsonl") if p.stat().st_mtime < test_start_ts - 15),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if codex_files:
        cf = codex_files[0]
        raw_tot = 0
        tid = None
        seen_resp = set()
        for line in cf.open(encoding="utf-8", errors="ignore"):
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("type") == "session_meta" and not tid:
                tid = (o.get("payload") or {}).get("id")
            elif o.get("type") == "token_usage_record":
                pl = o.get("payload") or {}
                if not tid and pl.get("thread_id"):
                    tid = pl["thread_id"]
                rid = pl.get("response_id")
                if rid and rid in seen_resp:
                    continue
                if rid:
                    seen_resp.add(rid)
                u = pl.get("usage") or {}
                in_raw = int(u.get("input_tokens") or 0)
                cached = int(u.get("cached_input_tokens") or 0)
                cwrite = int(u.get("cache_write_input_tokens") or 0)
                out_t = int(u.get("output_tokens") or 0)
                raw_tot += max(0, in_raw - cached) + cached + cwrite + out_t
        if tid and raw_tot > 0:
            detail = agg.get_task_detail(f"codex:{tid}", include_children=False)
            assert detail is not None
            assert detail["totals"]["total_tokens"] == raw_tot, f"Codex mismatch: {detail['totals']['total_tokens']} vs {raw_tot}"
            print(f"[Reconcile Codex] thread={tid[:12]} matched raw={raw_tot} with 0 error.")

    # --- RECONCILIATION CHECK 5: Claude Code full deduplicated reconciliation ---
    claude_root = Path.home() / ".claude" / "projects"
    if claude_root.is_dir():
        raw_claude_tot = 0
        raw_claude_reqs = 0
        for cf in sorted(claude_root.rglob("*.jsonl")):
            seen: dict[str, tuple[int, int, int, int]] = {}
            for line in cf.open(encoding="utf-8", errors="ignore"):
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if o.get("type") != "assistant":
                    continue
                msg = o.get("message") or {}
                m = str(msg.get("model") or "").strip()
                if not m or m == "<synthetic>":
                    continue
                u = msg.get("usage")
                if not isinstance(u, dict):
                    continue
                in_u = max(0, int(u.get("input_tokens") or 0))
                cr = max(0, int(u.get("cache_read_input_tokens") or 0))
                cw = max(0, int(u.get("cache_creation_input_tokens") or 0))
                out_t = max(0, int(u.get("output_tokens") or 0))
                if in_u + cr + cw + out_t <= 0:
                    continue
                rid = str(o.get("requestId") or msg.get("id") or o.get("uuid"))
                prev = seen.get(rid)
                if prev is None or out_t >= prev[3]:
                    if prev is not None:
                        seen[rid] = (max(prev[0], in_u), max(prev[1], cr), max(prev[2], cw), out_t)
                    else:
                        seen[rid] = (in_u, cr, cw, out_t)
            for vals in seen.values():
                raw_claude_reqs += 1
                raw_claude_tot += sum(vals)
        with db.read_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_tokens), 0) AS tot FROM usage_events WHERE agent_id = 'claude'"
            ).fetchone()
            assert int(row["cnt"]) == raw_claude_reqs, f"Claude req mismatch: {row['cnt']} vs {raw_claude_reqs}"
            assert int(row["tot"]) == raw_claude_tot, f"Claude token mismatch: {row['tot']} vs {raw_claude_tot}"
            print(f"[Reconcile Claude] {raw_claude_reqs} reqs / {raw_claude_tot:,} tokens matched with 0 error.")

    # --- QUOTAS & OVERVIEW SANITY ---
    ov = agg.get_overview()
    print("[Quotas snapshot summary]:")
    for q in ov["quotas"]:
        ws = [(w["window_name"], w["used_value"], w["remaining_value"], w["unit"], w["source_kind"]) for w in q["windows"]]
        print(f"  {q['account_id']} ({q['linked_agents']}): {ws}")

    codex_q = next(q for q in ov["quotas"] if q["account_id"] == "codex-pro")
    assert len(codex_q["windows"]) > 0, "Expected embedded Codex rate_limits quota"
    ag_q = next(q for q in ov["quotas"] if q["account_id"] == "antigravity-plan")
    assert len(ag_q["windows"]) > 0, "Expected Antigravity quota or token summary window"
    mgr.quota_poller.close()
