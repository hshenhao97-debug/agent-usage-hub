"""Deep Usage Diagnostics Engine: 9 actionable diagnostic rules + health scoring + scatter/latency visualization data."""
from __future__ import annotations

from collections import defaultdict
import threading
from typing import Any

from .adapters.antigravity import ag_event_fingerprint
from .aggregator import UsageAggregator, _agent_clause, _safe_cache_rate, _today_local
from .db import DIAG_HEAVY_MODELS, DIAG_HIGH_EFFORTS, UsageDatabase

HEAVY_MODELS = set(DIAG_HEAVY_MODELS)
HIGH_EFFORTS = set(DIAG_HIGH_EFFORTS)
CTX_BUCKET_ORDER = ("<20K", "20-50K", "50-100K", "100-200K", ">200K")


class DiagnosticsEngine:
    def __init__(self, db: UsageDatabase, aggregator: UsageAggregator):
        self.db = db
        self.aggregator = aggregator
        self._cache_lock = threading.Lock()
        self._cache: dict[tuple[str, str, str], tuple[tuple[Any, ...], dict[str, Any]]] = {}
        self._inflight: dict[tuple[Any, ...], threading.Event] = {}

    def _version_token(self, s_date: str, e_date: str) -> tuple[Any, ...]:
        return (
            self.db.range_version_token(s_date, e_date),
            self.db.task_version,
            self.db.heartbeat_version,
            self.db.quota_version,
            _today_local(self.db.timezone_name),
        )

    def analyze(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        agent: str | None = None,
        quotas: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        s_date, e_date = self.aggregator.resolve_range(start_date, end_date)
        cache_key = (s_date, e_date, str(agent or "all"))
        cache_ver = self._version_token(s_date, e_date)
        flight_key = (cache_key, cache_ver)

        while True:
            with self._cache_lock:
                hit = self._cache.get(cache_key)
                if hit is not None and hit[0] == cache_ver:
                    return hit[1]
                existing_ev = self._inflight.get(flight_key)
                if existing_ev is None:
                    self._inflight[flight_key] = threading.Event()
                    break
            existing_ev.wait(timeout=10.0)
            cache_ver = self._version_token(s_date, e_date)
            flight_key = (cache_key, cache_ver)

        try:
            res = self._analyze_uncached(s_date, e_date, agent=agent, quotas=quotas)
            if self._version_token(s_date, e_date) == cache_ver:
                with self._cache_lock:
                    if len(self._cache) >= 32:
                        self._cache.pop(next(iter(self._cache)))
                    self._cache[cache_key] = (cache_ver, res)
            return res
        finally:
            with self._cache_lock:
                ev = self._inflight.pop(flight_key, None)
            if ev is not None:
                ev.set()

    def _analyze_uncached(
        self,
        s_date: str,
        e_date: str,
        *,
        agent: str | None = None,
        quotas: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        ag_sql_raw, ag_params = _agent_clause(agent)
        ag_sql_e, _ = _agent_clause(agent, "e")

        with self.db.read_conn() as conn:
            # 0. Period totals from materialized daily_rollup (~0.5ms)
            tot_row = conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(req_count), 0) AS total_reqs,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(input_uncached), 0) AS total_in_u,
                    COALESCE(SUM(cache_read), 0) AS total_cr,
                    COALESCE(SUM(cost_usd), 0.0) AS total_cost,
                    COALESCE(SUM(err_count), 0) AS total_errors,
                    COALESCE(SUM(CASE WHEN call_category != 'conversation' THEN total_tokens ELSE 0 END), 0) AS overhead_tokens,
                    COALESCE(SUM(CASE WHEN call_category != 'conversation' THEN cost_usd ELSE 0.0 END), 0.0) AS overhead_cost
                FROM daily_rollup
                WHERE local_date BETWEEN ? AND ? {ag_sql_raw}
                """,
                [s_date, e_date, *ag_params],
            ).fetchone()

            total_reqs = int(tot_row["total_reqs"] or 0)
            total_tokens = int(tot_row["total_tokens"] or 0)
            total_in_u = int(tot_row["total_in_u"] or 0)
            total_cr = int(tot_row["total_cr"] or 0)
            total_cost = float(tot_row["total_cost"] or 0.0)
            total_errors = int(tot_row["total_errors"] or 0)
            overhead_tokens = int(tot_row["overhead_tokens"] or 0)
            overhead_cost = float(tot_row["overhead_cost"] or 0.0)

            # 1. Context vs Latency buckets from daily_ctx_rollup (~0.3ms)
            ctx_lat_buckets: dict[str, dict[str, Any]] = {
                b: {"reqs": 0, "dur_sum": 0, "dur_cnt": 0, "in_u": 0, "cr": 0}
                for b in CTX_BUCKET_ORDER
            }
            for br in conn.execute(
                f"""
                SELECT ctx_bucket,
                       COALESCE(SUM(req_count), 0) AS reqs,
                       COALESCE(SUM(input_uncached), 0) AS in_u,
                       COALESCE(SUM(cache_read), 0) AS cr,
                       COALESCE(SUM(duration_sum_ms), 0) AS dur_sum,
                       COALESCE(SUM(duration_cnt), 0) AS dur_cnt
                FROM daily_ctx_rollup
                WHERE local_date BETWEEN ? AND ? {ag_sql_raw}
                GROUP BY ctx_bucket
                """,
                [s_date, e_date, *ag_params],
            ).fetchall():
                bk = ctx_lat_buckets.get(str(br["ctx_bucket"]))
                if bk is not None:
                    bk["reqs"] = int(br["reqs"] or 0)
                    bk["in_u"] = int(br["in_u"] or 0)
                    bk["cr"] = int(br["cr"] or 0)
                    bk["dur_sum"] = int(br["dur_sum"] or 0)
                    bk["dur_cnt"] = int(br["dur_cnt"] or 0)

            # 2. Per-task rollup summary (~2ms across ~3k rows; includes materialized overkill metrics)
            task_rows = conn.execute(
                f"""
                SELECT
                    e.task_id,
                    COALESCE(NULLIF(t.title, ''), e.task_id) AS task_title,
                    COALESCE(t.agent_id, e.agent_id) AS agent_id,
                    COALESCE(t.active_model, MAX(e.model_canonical)) AS last_model,
                    COALESCE(t.compaction_count, 0) AS compaction_count,
                    COALESCE(SUM(e.req_count), 0) AS reqs,
                    COALESCE(SUM(e.err_count), 0) AS errs,
                    COALESCE(SUM(e.input_uncached), 0) AS in_u,
                    COALESCE(SUM(e.cache_read), 0) AS cr,
                    COALESCE(SUM(e.total_tokens), 0) AS tot,
                    COALESCE(SUM(e.overhead_tokens), 0) AS overhead_tok,
                    COALESCE(SUM(e.cost_usd), 0.0) AS cost_usd,
                    COALESCE(MAX(e.max_context_tokens), 0) AS max_ctx_tok,
                    COALESCE(MAX(e.max_context_fill_pct), 0.0) AS max_ctx_fill,
                    COALESCE(SUM(e.overkill_reqs), 0) AS overkill_reqs,
                    COALESCE(SUM(e.overkill_tokens), 0) AS overkill_tokens,
                    COALESCE(SUM(e.overkill_cost_usd), 0.0) AS overkill_cost
                FROM task_daily_rollup e
                LEFT JOIN tasks t ON t.task_id = e.task_id
                WHERE e.local_date BETWEEN ? AND ? {ag_sql_e}
                GROUP BY e.task_id
                """,
                [s_date, e_date, *ag_params],
            ).fetchall()

            # 3. Rule 1 zero-cache streak candidates via partial index idx_events_zero_cache_heavy (~0.5ms)
            zero_cand_rows = conn.execute(
                f"""
                SELECT task_id
                FROM usage_events
                WHERE local_date BETWEEN ? AND ? {ag_sql_raw}
                  AND input_uncached >= 20000 AND cache_read = 0
                GROUP BY task_id
                HAVING COUNT(*) >= 3
                """,
                [s_date, e_date, *ag_params],
            ).fetchall()
            zero_streak_by_task: dict[str, tuple[int, int, float]] = {}
            if zero_cand_rows:
                cand_ids = [str(r["task_id"]) for r in zero_cand_rows]
                ph = ",".join("?" for _ in cand_ids)
                streak_rows = conn.execute(
                    f"""
                    SELECT task_id, input_uncached, cache_read, cost_usd
                    FROM usage_events
                    WHERE local_date BETWEEN ? AND ? AND task_id IN ({ph})
                    ORDER BY task_id, occurred_at ASC
                    """,
                    [s_date, e_date, *cand_ids],
                ).fetchall()
                cur_tid = None
                streak = 0
                max_streak = 0
                s_tok = 0
                s_cost = 0.0
                for sr in streak_rows:
                    tid_s = str(sr["task_id"])
                    if tid_s != cur_tid:
                        if cur_tid is not None and max_streak >= 3:
                            zero_streak_by_task[cur_tid] = (max_streak, s_tok, s_cost)
                        cur_tid = tid_s
                        streak = 0
                        max_streak = 0
                        s_tok = 0
                        s_cost = 0.0
                    iu = int(sr["input_uncached"] or 0)
                    cr_v = int(sr["cache_read"] or 0)
                    if iu >= 20_000 and cr_v == 0:
                        streak += 1
                        s_tok += iu
                        s_cost += float(sr["cost_usd"] or 0.0) * 0.85
                        if streak > max_streak:
                            max_streak = streak
                    else:
                        streak = 0
                if cur_tid is not None and max_streak >= 3:
                    zero_streak_by_task[cur_tid] = (max_streak, s_tok, s_cost)

            # 4. Rule 2 single-turn input spikes via partial index idx_events_input_spike (~0.3ms)
            spike_tot_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(input_uncached), 0) AS tok,
                       COALESCE(SUM(cost_usd), 0.0) AS cost
                FROM usage_events
                WHERE local_date BETWEEN ? AND ? {ag_sql_raw} AND input_uncached >= 50000
                """,
                [s_date, e_date, *ag_params],
            ).fetchone()
            spike_count = int(spike_tot_row["cnt"] or 0)
            spike_tokens_sum = int(spike_tot_row["tok"] or 0)
            spike_cost_sum = float(spike_tot_row["cost"] or 0.0)
            spike_top_rows = []
            if spike_count > 0:
                spike_top_rows = conn.execute(
                    f"""
                    SELECT e.task_id, COALESCE(NULLIF(t.title, ''), e.task_id) AS title,
                           e.agent_id, e.model_canonical AS model, e.input_uncached, e.cost_usd, e.occurred_at
                    FROM usage_events e
                    LEFT JOIN tasks t ON t.task_id = e.task_id
                    WHERE e.local_date BETWEEN ? AND ? {ag_sql_e} AND e.input_uncached >= 50000
                    ORDER BY e.input_uncached DESC
                    LIMIT 4
                    """,
                    [s_date, e_date, *ag_params],
                ).fetchall()

            # 5. Rule 4 overkill (0 extra SQL: already materialized in task_rows!)
            overkill_reqs = 0
            overkill_tokens = 0
            overkill_cost = 0.0
            overkill_cand: list[dict[str, Any]] = []
            for r in task_rows:
                oc = int(r["overkill_reqs"] or 0)
                if oc > 0:
                    otok = int(r["overkill_tokens"] or 0)
                    ocost = float(r["overkill_cost"] or 0.0)
                    overkill_reqs += oc
                    overkill_tokens += otok
                    overkill_cost += ocost
                    overkill_cand.append(
                        {
                            "task_id": str(r["task_id"]),
                            "title": str(r["task_title"]),
                            "agent_id": str(r["agent_id"]),
                            "model": str(r["last_model"] or "unknown"),
                            "count": oc,
                            "tokens": otok,
                            "cost_usd": ocost,
                        }
                    )
            overkill_cand.sort(key=lambda x: x["cost_usd"], reverse=True)
            overkill_list = overkill_cand[:8]

            # 6. Rule 6 slow latency from materialized daily_rollup (~0.5ms)
            slow_rows = conn.execute(
                f"""
                SELECT model_canonical AS model,
                       COALESCE(SUM(slow_reqs), 0) AS cnt,
                       COALESCE(SUM(slow_dur_sum_ms), 0) AS dur_sum,
                       COALESCE(SUM(slow_tps_sum), 0.0) AS tps_sum,
                       COALESCE(SUM(slow_tps_cnt), 0) AS tps_cnt,
                       COALESCE(SUM(slow_tokens), 0) AS tokens
                FROM daily_rollup
                WHERE local_date BETWEEN ? AND ? {ag_sql_raw} AND slow_reqs > 0
                GROUP BY model_canonical
                ORDER BY cnt DESC
                """,
                [s_date, e_date, *ag_params],
            ).fetchall()
            slow_events_cnt = sum(int(r["cnt"] or 0) for r in slow_rows)
            slow_items = [
                {
                    "model": str(r["model"]),
                    "count": int(r["cnt"] or 0),
                    "dur_sum": int(r["dur_sum"] or 0),
                    "tps_sum": float(r["tps_sum"] or 0.0),
                    "tps_cnt": int(r["tps_cnt"] or 0),
                    "tokens": int(r["tokens"] or 0),
                }
                for r in slow_rows[:6]
            ]

            # 7. Rule 8 cross-session fork duplicates (AG-only via idx_events_ag_dup, aligned with cleanup_antigravity_fork_duplicates)
            dup_events_count = 0
            dup_tokens = 0
            dup_cost = 0.0
            dup_task_stats: dict[str, dict[str, Any]] = {}
            if not agent or agent in ("all", "antigravity"):
                ag_dup_rows = conn.execute(
                    """
                    WITH dup_buckets AS (
                        SELECT occurred_at, model_raw, input_uncached, cache_read, output_total, tool_calls_count
                        FROM usage_events
                        WHERE agent_id = 'antigravity'
                          AND local_date BETWEEN ? AND ?
                          AND total_tokens > 0
                          AND call_category != 'subagent'
                          AND (sub_agent_name IS NULL OR sub_agent_name = '')
                        GROUP BY occurred_at, model_raw, input_uncached, cache_read, output_total, tool_calls_count
                        HAVING COUNT(DISTINCT task_id) > 1
                    )
                    SELECT e.event_id, e.task_id, e.agent_id, e.model_canonical, e.model_raw,
                           e.input_uncached, e.cache_read, e.output_total, e.total_tokens,
                           e.cost_usd, e.tool_calls_count, e.tool_names_json, e.occurred_at,
                           COALESCE(NULLIF(t.title, ''), e.task_id) AS task_title
                    FROM usage_events e
                    INNER JOIN dup_buckets d
                      ON e.occurred_at = d.occurred_at
                     AND e.model_raw = d.model_raw
                     AND e.input_uncached = d.input_uncached
                     AND e.cache_read = d.cache_read
                     AND e.output_total = d.output_total
                     AND e.tool_calls_count = d.tool_calls_count
                    LEFT JOIN tasks t ON t.task_id = e.task_id
                    WHERE e.agent_id = 'antigravity'
                      AND e.local_date BETWEEN ? AND ?
                      AND e.total_tokens > 0
                      AND e.call_category != 'subagent'
                      AND (e.sub_agent_name IS NULL OR e.sub_agent_name = '')
                    """,
                    (s_date, e_date, s_date, e_date),
                ).fetchall()
                if ag_dup_rows:
                    fp_groups: dict[tuple[Any, ...], list[Any]] = defaultdict(list)
                    for r in ag_dup_rows:
                        eid = str(r["event_id"])
                        step_part = eid.split(":", 2)[2] if (eid.startswith("agy:") and eid.count(":") >= 2) else ""
                        fp = ag_event_fingerprint(
                            str(r["occurred_at"] or ""),
                            step_part,
                            str(r["model_raw"] or r["model_canonical"]),
                            int(r["input_uncached"] or 0),
                            int(r["cache_read"] or 0),
                            int(r["output_total"] or 0),
                            int(r["tool_calls_count"] or 0),
                            r["tool_names_json"] or "[]",
                        )
                        fp_groups[fp].append(r)

                    # Align strictly with cleanup_antigravity_fork_duplicates: require >=2 shared fingerprints per task pair
                    pair_shared_counts: dict[tuple[str, str], int] = defaultdict(int)
                    ordered_groups: list[tuple[str, list[Any]]] = []
                    for grp in fp_groups.values():
                        distinct_tasks = {str(x["task_id"]) for x in grp}
                        if len(distinct_tasks) <= 1:
                            continue
                        ordered = sorted(grp, key=lambda x: (str(x["occurred_at"] or ""), str(x["task_id"] or "")))
                        keeper = str(ordered[0]["task_id"])
                        ordered_groups.append((keeper, ordered))
                        for other_t in {str(x["task_id"]) for x in ordered[1:] if str(x["task_id"]) != keeper}:
                            pair_shared_counts[(keeper, other_t)] += 1

                    for keeper, ordered in ordered_groups:
                        for extra in ordered[1:]:
                            etid = str(extra["task_id"])
                            if etid == keeper:
                                continue
                            if pair_shared_counts.get((keeper, etid), 0) < 2:
                                continue
                            etok = int(extra["total_tokens"] or 0)
                            ecost = float(extra["cost_usd"] or 0.0)
                            dup_events_count += 1
                            dup_tokens += etok
                            dup_cost += ecost
                            slot = dup_task_stats.setdefault(
                                etid,
                                {
                                    "task_id": etid,
                                    "title": str(extra["task_title"]),
                                    "agent_id": str(extra["agent_id"]),
                                    "model": str(extra["model_canonical"]),
                                    "dups": 0,
                                    "tokens": 0,
                                    "cost_usd": 0.0,
                                },
                            )
                            slot["dups"] += 1
                            slot["tokens"] += etok
                            slot["cost_usd"] += ecost

            # Count affected windows once across the published and per-source heads.
            # No raw probe payload, reason, task title or account identifier is emitted.
            conflict_windows = conn.execute('''SELECT COUNT(*) FROM (
                SELECT account_id, window_name FROM quota_latest WHERE probe_warning_json IS NOT NULL
                   OR evidence_state IN ('contradicted','unstable','suspect','pending_reset')
                UNION SELECT account_id, window_name FROM quota_source_latest
                   WHERE evidence_state IN ('contradicted','unstable','suspect','pending_reset'))''').fetchone()[0]
            fallback_tokens = conn.execute(f'''SELECT COALESCE(SUM(fallback_tokens),0) FROM task_daily_rollup
                WHERE local_date BETWEEN ? AND ? {ag_sql_raw}''', [s_date, e_date, *ag_params]).fetchone()[0]
            if quotas is None:
                quotas = self.aggregator.get_quotas_summary(conn)
            hb_rows = conn.execute("SELECT * FROM collector_heartbeats").fetchall()
            unpriced_models = self.aggregator.get_unpriced_models_summary(
                conn, s_date, e_date, agent=agent, min_tokens=1_000_000
            )

        # Build per-task findings & scatter plot from lightweight task_rows
        cache_miss_tasks: list[dict[str, Any]] = []
        bloat_tasks: list[dict[str, Any]] = []
        thrash_tasks: list[dict[str, Any]] = []
        overhead_tasks: list[dict[str, Any]] = []
        scatter_points: list[dict[str, Any]] = []

        cache_wasted_tokens = 0
        cache_wasted_cost_usd = 0.0

        for r in task_rows:
            tid = str(r["task_id"])
            t_tot = int(r["tot"] or 0)
            t_in_u = int(r["in_u"] or 0)
            t_cr = int(r["cr"] or 0)
            t_cost = float(r["cost_usd"] or 0.0)
            t_reqs = int(r["reqs"] or 0)
            t_errs = int(r["errs"] or 0)
            t_overhead = int(r["overhead_tok"] or 0)
            t_hit = _safe_cache_rate(t_in_u, t_cr)
            t_title = str(r["task_title"])
            t_agent = str(r["agent_id"])
            t_model = str(r["last_model"] or "unknown")
            t_compactions = int(r["compaction_count"] or 0)
            max_ctx_tok = int(r["max_ctx_tok"] or 0)
            max_ctx_fill = float(r["max_ctx_fill"] or 0.0)

            scatter_points.append(
                {
                    "task_id": tid,
                    "title": t_title,
                    "agent_id": t_agent,
                    "model": t_model,
                    "requests": t_reqs,
                    "total_tokens": t_tot,
                    "cost_usd": round(t_cost, 4),
                    "cache_hit_rate": t_hit,
                    "overhead_pct": round(t_overhead / t_tot * 100.0, 1) if t_tot > 0 else 0.0,
                }
            )

            # Rule 1: Cache miss / low cache efficiency on heavy tasks
            zs = zero_streak_by_task.get(tid)
            max_zero_streak = zs[0] if zs else 0
            if max_zero_streak >= 3 or (t_tot >= 200_000 and t_hit < 55.0):
                est_waste_cost = zs[2] if zs else t_cost * max(0.0, (0.85 - t_hit / 100.0)) * 0.7
                est_waste_tok = zs[1] if zs else int(t_in_u * 0.6)
                cache_wasted_tokens += est_waste_tok
                cache_wasted_cost_usd += est_waste_cost
                cache_miss_tasks.append(
                    {
                        "task_id": tid,
                        "title": t_title,
                        "agent_id": t_agent,
                        "model": t_model,
                        "detail_metric": f"连续{max_zero_streak}轮零命中 / 命中率{t_hit}%" if max_zero_streak >= 3 else f"大任务缓存命中仅 {t_hit}%",
                        "tokens": t_tot,
                        "cost_usd": round(est_waste_cost, 4),
                    }
                )

            # Rule 2: Context bloat / frequent compaction
            if max_ctx_fill >= 70.0 or t_compactions >= 2 or max_ctx_tok >= 350_000:
                bloat_tasks.append(
                    {
                        "task_id": tid,
                        "title": t_title,
                        "agent_id": t_agent,
                        "model": t_model,
                        "detail_metric": f"峰值上下文 {round(max_ctx_tok/1000)}K" + (f" ({max_ctx_fill:.0f}%)" if max_ctx_fill > 0 else "") + (f" · 压缩×{t_compactions}" if t_compactions else ""),
                        "tokens": t_tot,
                        "cost_usd": round(t_cost, 4),
                    }
                )

            # Rule 3: Overhead heavy tasks
            if t_overhead >= 500_000:
                overhead_tasks.append(
                    {
                        "task_id": tid,
                        "title": t_title,
                        "agent_id": t_agent,
                        "model": t_model,
                        "detail_metric": f"非主对话消耗占比 {round(t_overhead / max(1, t_tot) * 100, 1)}%",
                        "tokens": t_overhead,
                        "cost_usd": round(t_cost * (t_overhead / max(1, t_tot)), 4),
                    }
                )

            # Rule 4: Long loop / high error rate
            err_rate = t_errs / max(1, t_reqs) * 100.0
            if t_reqs >= 80 or (t_reqs >= 5 and err_rate >= 10.0):
                thrash_tasks.append(
                    {
                        "task_id": tid,
                        "title": t_title,
                        "agent_id": t_agent,
                        "model": t_model,
                        "detail_metric": f"{t_reqs} 轮调用 · 异常 {t_errs} 次 ({err_rate:.1f}%)",
                        "tokens": t_tot,
                        "cost_usd": round(t_cost, 4),
                    }
                )

        cache_miss_tasks.sort(key=lambda x: x["cost_usd"], reverse=True)
        bloat_tasks.sort(key=lambda x: x["tokens"], reverse=True)
        overhead_tasks.sort(key=lambda x: x["tokens"], reverse=True)
        thrash_tasks.sort(key=lambda x: x["tokens"], reverse=True)
        scatter_points.sort(key=lambda x: x["total_tokens"], reverse=True)

        # Build the 9 structured diagnostic findings + 4-dimension scores
        findings: list[dict[str, Any]] = []
        overall_cache_rate = _safe_cache_rate(total_in_u, total_cr)
        overhead_ratio = round(overhead_tokens / max(1, total_tokens) * 100.0, 2)
        error_rate = round(total_errors / max(1, total_reqs) * 100.0, 2)

        def _fmt_tokens_zh(n: int) -> str:
            v = int(n or 0)
            if v >= 1_000_000_000:
                return f"{v / 1_000_000_000:.2f}B Token"
            if v >= 1_000_000:
                return f"{v / 1_000_000:.2f}M Token"
            if v >= 10_000:
                return f"{v / 1_000:.1f}K Token"
            if v >= 1_000:
                return f"{v / 1_000:.2f}K Token"
            return f"{v} Token"

        _WINDOW_ZH = {
            "5h_rolling": "5小时额度",
            "7d_weekly": "7天额度",
            "7d_gemini": "Gemini 周额度",
            "7d_claude": "第三方模型周额度",
            "cash_balance": "账户余额",
            "promo_credit": "订阅赠金",
            "monthly_budget": "本月预算",
            "credits_balance": "补充额度",
        }

        score_cache = 100
        score_context = 100
        score_overhead = 100
        score_stability = 100

        # 1. Cache Health
        if cache_miss_tasks:
            miss_ratio = len(cache_miss_tasks) / max(1, len(task_rows))
            sev = "critical" if (overall_cache_rate < 65 or (overall_cache_rate < 88 and miss_ratio >= 0.15)) else "warning"
            deduct = 45 if sev == "critical" else 12
            score_cache -= deduct
            findings.append(
                {
                    "id": "cache_drift",
                    "title": "缓存命中率偏低",
                    "category": "缓存效率",
                    "severity": sev,
                    "score_impact": deduct,
                    "headline": f"发现 {len(cache_miss_tasks)} 个高消耗任务缓存命中率偏低（整体命中率 {overall_cache_rate}%）",
                    "metric_value": f"{overall_cache_rate}%",
                    "benchmark": "参考目标 ≥ 85%",
                    "wasted_tokens": cache_wasted_tokens,
                    "potential_savings_usd": round(cache_wasted_cost_usd, 4),
                    "explanation": "大上下文对话中，若系统提示词、动态时间或工具列表顺序频繁变动，会导致模型缓存失效，每轮需重新按全价计费并拖慢响应。",
                    "recommendation": "点击下方关联任务查看逐轮上下文变化；尽量避免在长任务中频繁切换模型、反复增减工具或重复粘贴大段文本。",
                    "affected_items": cache_miss_tasks[:8],
                }
            )
        else:
            findings.append(
                {
                    "id": "cache_drift",
                    "title": "缓存命中良好",
                    "category": "缓存效率",
                    "severity": "good",
                    "score_impact": 0,
                    "headline": f"周期内缓存命中率达 {overall_cache_rate}%，缓存复用稳定",
                    "metric_value": f"{overall_cache_rate}%",
                    "benchmark": "参考目标 ≥ 85%",
                    "wasted_tokens": 0,
                    "potential_savings_usd": 0.0,
                    "explanation": "绝大多数多轮对话都复用了历史缓存，有效降低了重复输入成本。",
                    "recommendation": "保持现有会话复用习惯即可。",
                    "affected_items": [],
                }
            )

        # 2. Context Bloat & Single-Turn Input Spikes
        if bloat_tasks or spike_count >= 3:
            sev = "critical" if (len(bloat_tasks) >= 4 or spike_count >= 15) else "warning"
            deduct = 40 if sev == "critical" else 12
            score_context -= deduct
            affected_bloat = bloat_tasks[:5] + [
                {
                    "task_id": str(s["task_id"]),
                    "title": str(s["title"]),
                    "agent_id": str(s["agent_id"]),
                    "model": str(s["model"]),
                    "detail_metric": f"单轮大输入 {round(int(s['input_uncached'] or 0)/1000)}K Token",
                    "tokens": int(s["input_uncached"] or 0),
                    "cost_usd": round(float(s["cost_usd"] or 0.0), 4),
                }
                for s in spike_top_rows
            ]
            findings.append(
                {
                    "id": "context_bloat",
                    "title": "上下文过长与单轮大输入",
                    "category": "上下文控制",
                    "severity": sev,
                    "score_impact": deduct,
                    "headline": f"{len(bloat_tasks)} 个任务上下文过长或频繁压缩，另有 {spike_count} 次单轮新输入 ≥ 50K",
                    "metric_value": f"{len(bloat_tasks)} 任务 / {spike_count} 次大输入",
                    "benchmark": "单轮新输入 < 50K · 窗口占比 < 70%",
                    "wasted_tokens": spike_tokens_sum,
                    "potential_savings_usd": round(spike_cost_sum * 0.4, 4),
                    "explanation": "直接读入整份长文档或大表格未做精简，或长任务未及时开启新会话，会导致后续每一轮都携带数十万上下文反复计费。",
                    "recommendation": "任务阶段性完成后及时新开会话或压缩上下文；处理大文件时先提取关键段落或目标行列再提交给模型。",
                    "affected_items": affected_bloat[:8],
                }
            )

        # 3. Runtime Overhead Bloat
        if overhead_ratio >= 20.0:
            sev = "critical" if overhead_ratio >= 40.0 else "warning"
            deduct = 40 if sev == "critical" else 14
            score_overhead -= deduct
            findings.append(
                {
                    "id": "runtime_overhead",
                    "title": "非主对话消耗占比偏高",
                    "category": "开销控制",
                    "severity": sev,
                    "score_impact": deduct,
                    "headline": f"非主对话消耗占周期总用量 {overhead_ratio}%（共 {_fmt_tokens_zh(overhead_tokens)}）",
                    "metric_value": f"{overhead_ratio}%",
                    "benchmark": "建议控制在 20% 以内",
                    "wasted_tokens": overhead_tokens,
                    "potential_savings_usd": round(overhead_cost * 0.35, 4),
                    "explanation": "包含后台定时巡检、上下文压缩与子任务消耗。若高频定时任务长期使用高价模型，会在后台持续消耗额度。",
                    "recommendation": "建议为定时任务和辅助子任务改用轻量低价模型，并适当拉长巡检间隔。",
                    "affected_items": overhead_tasks[:8],
                }
            )

        # 4. Heavy Model / High Effort Overkill
        overkill_share = round(overkill_reqs / max(1, total_reqs) * 100.0, 1)
        if overkill_reqs >= 20 and overkill_share >= 15.0:
            sev = "warning" if overkill_share >= 30.0 else "info"
            deduct = 12 if sev == "warning" else 5
            score_overhead -= deduct
            findings.append(
                {
                    "id": "model_overkill",
                    "title": "高阶模型用于简单回合较多",
                    "category": "模型路由",
                    "severity": sev,
                    "score_impact": deduct,
                    "headline": f"{overkill_reqs} 次高阶模型或高思考档位请求仅输出 <150 Token（占总请求 {overkill_share}%）",
                    "metric_value": f"{overkill_share}% ({overkill_reqs}次)",
                    "benchmark": "简单步骤建议改用轻量模型",
                    "wasted_tokens": overkill_tokens,
                    "potential_savings_usd": round(overkill_cost * 0.5, 4),
                    "explanation": "大量简单的文件读取、命令确认或简短回复直接使用了高阶模型或高思考档位，性价比偏低。",
                    "recommendation": "探索、读文件整理等简单子任务建议优先使用轻量模型或常规档位，将高阶模型留给复杂分析与核心开发。",
                    "affected_items": [
                        {
                            "task_id": x["task_id"],
                            "title": x["title"],
                            "agent_id": x["agent_id"],
                            "model": x["model"],
                            "detail_metric": f"{x['count']} 次短输出高阶模型回合",
                            "tokens": x["tokens"],
                            "cost_usd": round(x["cost_usd"], 4),
                        }
                        for x in overkill_list[:8]
                    ],
                }
            )

        # 5. Loop Thrashing & Error Rate
        if thrash_tasks or error_rate >= 3.0:
            sev = "critical" if error_rate >= 8.0 else "warning"
            deduct = 35 if sev == "critical" else 10
            score_stability -= deduct
            findings.append(
                {
                    "id": "loop_thrashing",
                    "title": "任务轮次过长或异常偏多",
                    "category": "稳定性",
                    "severity": sev,
                    "score_impact": deduct,
                    "headline": f"检测到 {len(thrash_tasks)} 个超长（≥80轮）或高报错任务，周期总体异常率 {error_rate}%",
                    "metric_value": f"{len(thrash_tasks)} 任务 / {error_rate}% 异常",
                    "benchmark": "单任务 < 80 轮 · 异常 < 3%",
                    "wasted_tokens": sum(x["tokens"] for x in thrash_tasks) // 4,
                    "potential_savings_usd": round(sum(x["cost_usd"] for x in thrash_tasks) * 0.25, 4),
                    "explanation": "单任务轮次过多往往意味着助手反复试错或工具连续报错，既耗时又成倍放大上下文成本。",
                    "recommendation": "超过 60 轮的复杂任务建议拆分为多个阶段，遇到连续报错时及时人工介入调整方向。",
                    "affected_items": thrash_tasks[:8],
                }
            )

        # 6. Slow Latency / Throughput Bottleneck
        if slow_events_cnt >= 10:
            sev = "warning" if slow_events_cnt >= 30 else "info"
            deduct = 8 if sev == "warning" else 3
            score_stability -= deduct
            findings.append(
                {
                    "id": "slow_latency",
                    "title": "响应较慢的请求较多",
                    "category": "响应速度",
                    "severity": sev,
                    "score_impact": deduct,
                    "headline": f"出现 {slow_events_cnt} 次慢请求（单轮耗时 ≥25s 或生成速度 <15 tok/s）",
                    "metric_value": f"{slow_events_cnt} 次慢请求",
                    "benchmark": "常态单轮 < 25s",
                    "wasted_tokens": 0,
                    "potential_savings_usd": 0.0,
                    "explanation": "上下文过长、高思考档位或平台高峰拥堵会拉长单轮等待时间。",
                    "recommendation": "可参考上方「上下文长度与响应速度」图表，若超过 100K 后耗时陡增，建议及时精简上下文。",
                    "affected_items": [
                        {
                            "task_id": "",
                            "title": f"模型 {m['model']}",
                            "agent_id": "all",
                            "model": m["model"],
                            "detail_metric": f"{m['count']} 次慢请求 · 平均耗时 {round((m['dur_sum']/max(1,m['count']))/1000, 1)}s"
                            + (f" · {round(m['tps_sum']/m['tps_cnt'], 1)} tok/s" if m["tps_cnt"] else ""),
                            "tokens": m["tokens"],
                            "cost_usd": 0.0,
                        }
                        for m in slow_items[:6]
                    ],
                }
            )

        # 7. Quota Runway & Collector Freshness
        tight_quotas = [q for q in quotas if q["severity"] in ("critical", "warning")]
        bad_hbs = [dict(h) for h in hb_rows if h["status"] != "ok"]
        if tight_quotas or bad_hbs:
            sev = "critical" if (any(q["severity"] == "critical" for q in tight_quotas) or bad_hbs) else "warning"
            deduct = 20 if sev == "critical" else 8
            score_stability -= deduct
            affected_q = [
                {
                    "task_id": "",
                    "title": f"账户：{q['display_name']}",
                    "agent_id": (q["linked_agents"][0] if q["linked_agents"] else "all"),
                    "model": q["plan_type"],
                    "detail_metric": " / ".join(
                        f"{_WINDOW_ZH.get(str(w['window_name']), str(w['window_name']))} 已用 {w['used_percent']}%"
                        if w.get("used_percent") is not None
                        else f"{_WINDOW_ZH.get(str(w['window_name']), str(w['window_name']))} 剩 {w.get('remaining_value')} {w.get('unit')}"
                        for w in q["windows"]
                    ),
                    "tokens": q["tokens_24h"],
                    "cost_usd": q["cost_month_usd"],
                }
                for q in tight_quotas
            ]
            for h in bad_hbs:
                affected_q.append(
                    {
                        "task_id": "",
                        "title": f"数据同步异常：{h['adapter_id']}",
                        "agent_id": h["adapter_id"],
                        "model": "collector",
                        "detail_metric": str(h.get("error_message") or "同步失败"),
                        "tokens": 0,
                        "cost_usd": 0.0,
                    }
                )
            findings.append(
                {
                    "id": "quota_and_health",
                    "title": "账户额度与同步状态预警",
                    "category": "额度与同步",
                    "severity": sev,
                    "score_impact": deduct,
                    "headline": f"{len(tight_quotas)} 个账户额度偏紧，{len(bad_hbs)} 项数据同步异常",
                    "metric_value": f"{len(tight_quotas)} 个账户预警",
                    "benchmark": "建议保留 > 20% 余量",
                    "wasted_tokens": 0,
                    "potential_savings_usd": 0.0,
                    "explanation": "临近限额或重置周期前若继续高频执行重任务，容易在关键工作时触发平台限流导致中断。",
                    "recommendation": "可将非核心任务分流到余额充足的平台或备用模型，待周期重置后再切回。",
                    "affected_items": affected_q,
                }
            )

        # 8. Cross-Session Suspected Duplicate Events (AG fork prefix duplicates)
        if dup_events_count > 0:
            sev = "critical" if (dup_events_count >= 20 or dup_cost >= 10.0) else "warning"
            deduct = 18 if sev == "critical" else 7
            score_stability -= deduct
            dup_list = sorted(dup_task_stats.values(), key=lambda x: (-x["tokens"], -x["cost_usd"]))
            findings.append(
                {
                    "id": "cross_session_duplicates",
                    "title": "检测到重复计入的对话记录",
                    "category": "统计准确性",
                    "severity": sev,
                    "score_impact": deduct,
                    "headline": f"发现 {dup_events_count} 条分叉对话产生的重复记录，累计多计 {_fmt_tokens_zh(dup_tokens)} / ${round(dup_cost, 2)}",
                    "metric_value": f"{dup_events_count} 条重复记录",
                    "benchmark": "0 条重复记录",
                    "wasted_tokens": dup_tokens,
                    "potential_savings_usd": round(dup_cost, 4),
                    "explanation": "分支或分叉对话会将分叉前的历史记录复制到新会话中，若直接累计会造成重复统计与计费。",
                    "recommendation": "点击右上角「一键清理分叉重复」，合并分支对话复制的历史记录，避免重复计费。",
                    "affected_items": [
                        {
                            "task_id": x["task_id"],
                            "title": x["title"],
                            "agent_id": x["agent_id"],
                            "model": x["model"],
                            "detail_metric": f"{x['dups']} 条重复历史记录",
                            "tokens": x["tokens"],
                            "cost_usd": round(x["cost_usd"], 4),
                        }
                        for x in dup_list[:8]
                    ],
                }
            )

        # 9. Unpriced Model Fallback Warning (>1M tokens falling back to default USD pricing)
        if unpriced_models:
            up_toks = sum(m["total_tokens"] for m in unpriced_models)
            up_cost = sum(m["fallback_cost_usd"] for m in unpriced_models)
            sev = "critical" if up_toks >= 100_000_000 else "warning"
            deduct = 15 if sev == "critical" else 6
            score_stability -= deduct
            findings.append(
                {
                    "id": "unpriced_model_fallback",
                    "title": "存在未配置单价的模型",
                    "category": "计费准确性",
                    "severity": sev,
                    "score_impact": deduct,
                    "headline": f"发现 {len(unpriced_models)} 个高用量模型暂未设置单价，当前按默认费率估算（合计 {_fmt_tokens_zh(up_toks)}）",
                    "metric_value": f"{len(unpriced_models)} 个模型",
                    "benchmark": "0 个高用量模型按默认估算",
                    "wasted_tokens": 0,
                    "potential_savings_usd": round(up_cost, 4),
                    "explanation": "未设置正式单价的模型会暂按默认费率（输入 $1 / 缓存 $0.1 / 输出 $4，每百万 Token）估算，部分人民币计价模型可能存在币种偏差。",
                    "recommendation": "前往「额度与成本」点击「编辑模型单价」，为以下模型补充单价或别名映射后保存重算。",
                    "affected_items": [
                        {
                            "task_id": "",
                            "title": f"{m['model']}（原名：{', '.join(m['raw_models'][:2])}）",
                            "agent_id": m["agents"][0] if m["agents"] else "all",
                            "model": m["model"],
                            "detail_metric": f"{m['requests']} 次请求 · 默认估算 ${m['fallback_cost_usd']:.2f}",
                            "tokens": m["total_tokens"],
                            "cost_usd": m["fallback_cost_usd"],
                        }
                        for m in unpriced_models[:8]
                    ],
                }
            )

        if conflict_windows:
            findings.append(
                dict(
                    id="quota_evidence_conflict",
                    title="账户额度读数存在异常",
                    category="数据可信度",
                    severity="warning",
                    headline=f"{conflict_windows} 个账户额度窗口的读数存在冲突或过期",
                    metric_value=f"{conflict_windows}个窗口",
                    benchmark="0 个异常窗口",
                    score_impact=0,
                    wasted_tokens=0,
                    potential_savings_usd=0.0,
                    explanation="部分账户的额度采集结果出现冲突或过期，系统暂保留上一次稳定读数。",
                    recommendation="核对账户登录状态与重置时间，或在额度卡片点击「校准」更新最新余量。",
                    affected_items=[],
                )
            )
        if fallback_tokens:
            fb_fmt = _fmt_tokens_zh(fallback_tokens)
            findings.append(
                dict(
                    id="pricing_fallback_exposure",
                    title="按默认单价估算的用量",
                    category="数据可信度",
                    severity="warning",
                    headline=f"有 {fb_fmt} 暂按默认费率估算",
                    metric_value=fb_fmt,
                    benchmark="0 Token 按默认估算",
                    score_impact=0,
                    wasted_tokens=0,
                    potential_savings_usd=0.0,
                    explanation="部分模型尚未设置正式单价，相关费用暂按默认费率估算，可能与实际账单存在偏差。",
                    recommendation="前往「额度与成本」点击「编辑模型单价」补充对应费率后重新计算。",
                    affected_items=[],
                )
            )

        score_cache = max(0, min(100, score_cache))
        score_context = max(0, min(100, score_context))
        score_overhead = max(0, min(100, score_overhead))
        score_stability = max(0, min(100, score_stability))
        health_score = round(score_cache * 0.30 + score_context * 0.25 + score_overhead * 0.25 + score_stability * 0.20)

        severity_order = {"critical": 0, "warning": 1, "info": 2, "good": 3}
        findings.sort(key=lambda f: (severity_order.get(f["severity"], 9), -f["potential_savings_usd"]))

        total_potential_savings_usd = round(sum(f["potential_savings_usd"] for f in findings), 4)
        critical_cnt = sum(1 for f in findings if f["severity"] == "critical")
        warning_cnt = sum(1 for f in findings if f["severity"] == "warning")

        ctx_latency_series = []
        for bname in CTX_BUCKET_ORDER:
            bk = ctx_lat_buckets[bname]
            avg_s = round((bk["dur_sum"] / bk["dur_cnt"]) / 1000.0, 2) if bk["dur_cnt"] else 0.0
            ctx_latency_series.append(
                {
                    "bucket": bname,
                    "requests": bk["reqs"],
                    "avg_duration_s": avg_s,
                    "cache_hit_rate": _safe_cache_rate(bk["in_u"], bk["cr"]),
                }
            )

        return {
            "range": {"start_date": s_date, "end_date": e_date},
            "exchange_rate_cny_per_usd": self.db.pricing.fx,
            "health_score": health_score,
            "grade": "A" if health_score >= 88 else ("B" if health_score >= 75 else ("C" if health_score >= 60 else "D")),
            "summary": {
                "critical_count": critical_cnt,
                "warning_count": warning_cnt,
                "total_findings": len([f for f in findings if f["severity"] != "good"]),
                "potential_savings_usd": total_potential_savings_usd,
                "analyzed_requests": total_reqs,
                "analyzed_tasks": len(task_rows),
                "analyzed_tokens": total_tokens,
            },
            "radar_scores": [
                {"name": "缓存效率", "score": score_cache},
                {"name": "上下文控制", "score": score_context},
                {"name": "开销控制", "score": score_overhead},
                {"name": "速度与稳定", "score": score_stability},
            ],
            "findings": findings,
            "unpriced_models": unpriced_models,
            "efficiency_scatter": scatter_points[:60],
            "context_latency_buckets": ctx_latency_series,
        }
