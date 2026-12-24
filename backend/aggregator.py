"""Multi-dimensional DSH-grade analytics and aggregation engine."""
from __future__ import annotations

import calendar
import csv
import functools
import io
import json
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

from .billing import daily_subscription_fixed_usd as _billing_daily_sub_fixed_usd
from .billing import micro_to_usd, replay_promo_credit_ledger
from .config import format_utc, get_zone, parse_iso_utc, to_local_date_hour
from .db import UsageDatabase
from .fuzzy_search import (
    CompiledQuery,
    PreparedDoc,
    compile_query,
    match_compiled_with_evidence,
    match_query as fuzzy_match_query,
    parse_query_branches,
    prepare_doc,
)
from .quota_evidence import classify_confidence_tier, parse_strict_iso_utc
from .provider_directory import (
    detect_installed_agents,
    export_provider_directory_summary,
    get_provider_meta,
    get_quota_source_meta,
)

# Map logical platform cards on homepage (kimi-work + kimi-code roll up cleanly into Kimi card while keeping sub-labels)
PRIMARY_CARD_GROUPS = [
    ("codex", "Codex", ["codex"]),
    ("antigravity", "Antigravity", ["antigravity"]),
    ("kimi", "Kimi", ["kimi-work", "kimi-code"]),
    ("hanako", "Hanako", ["hanako"]),
    ("claude", "Claude Code", ["claude"]),
]


@functools.lru_cache(maxsize=2048)
def _parse_ymd_cached(s: str) -> date | None:
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _parse_ymd(d: str | None) -> date | None:
    if not d:
        return None
    return _parse_ymd_cached(str(d).strip()[:10])


def _usd_to_currency(usd_amount: float, currency: str, pricing) -> float:
    cur = (currency or "USD").upper()
    if cur == "CNY":
        return usd_amount * pricing.fx
    if cur == "AUD":
        return usd_amount * pricing.fx_aud
    return usd_amount


def _daily_subscription_fixed_usd(
    cfg_extra: dict[str, Any],
    day_d,
    today_d,
    pricing,
    earliest_usage_d=None,
) -> float:
    """Return amortized fixed subscription cash cost (USD) for a single calendar date via shared billing kernel."""
    return _billing_daily_sub_fixed_usd(
        cfg_extra,
        day_d,
        today_d,
        fx_cny=float(getattr(pricing, "fx", 7.25) or 7.25),
        fx_aud=float(getattr(pricing, "fx_aud", 1.54) or 1.54),
        earliest_event_d=earliest_usage_d,
    )


def _safe_cache_rate(input_uncached: int, cache_read: int) -> float:
    denom = max(0, input_uncached) + max(0, cache_read)
    if denom <= 0:
        return 0.0
    return round(max(0, cache_read) / denom * 100.0, 2)


def _safe_console_url(val: Any) -> str | None:
    """Return a trimmed HTTP(S) console URL, rejecting unsafe or malformed values."""
    if not isinstance(val, str):
        return None
    url = val.strip()
    if not url or any(ch.isspace() for ch in url):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return None
    except ValueError:
        return None
    return url


def _today_local(tz_name: str) -> str:
    return datetime.now(get_zone(tz_name)).strftime("%Y-%m-%d")


_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DELEGATION_TITLE_RE = re.compile(r"来自\s*([^\s的]{1,24})\s*的协作消息〔([0-9a-fA-F]{6,32})〕")
_DELEGATION_AGENT_MAP: dict[str, tuple[str, str]] = {
    "antigravity": ("antigravity", "Antigravity"),
    "codex": ("codex", "Codex"),
    "hanako": ("hanako", "Hanako"),
    "kimi": ("kimi", "Kimi"),
    "kimi-work": ("kimi", "Kimi"),
    "kimi-code": ("kimi", "Kimi"),
    "claude": ("claude", "Claude Code"),
}


def _task_owners(expanded: set[str], selected: set[str], parents: dict[str, str]) -> dict[str, str]:
    """Find the top selected ancestor once per tree, even for corrupt cycles."""
    owners = {}
    for tid in sorted(expanded):
        trail = {}
        cur = tid
        while cur not in owners and cur not in trail:
            trail[cur] = len(trail)
            if parents.get(cur) not in expanded:
                owners[cur] = cur
                break
            cur = parents[cur]
        if cur not in owners:
            # A malformed parent cycle has no top. Choose one selected member.
            owners[cur] = min(selected.intersection(list(trail)[trail[cur]:]))
        for node in trail:
            owners[node] = owners[cur]
    return owners


_TASK_DOC_CACHE_LOCK = threading.Lock()
_TASK_DOC_CACHE: dict[tuple[str, str, str, str, str], PreparedDoc] = {}
_TASK_DOC_CACHE_MAX = 16000


def _get_prepared_task_doc(row, models_csv) -> PreparedDoc:
    title = str(row["title"] or "")
    task_id = str(row["task_id"] or "")
    project_name = str(row["project_name"] or "")
    workspace_path = str(row["workspace_path"] or "")
    models_str = str(models_csv or "")
    key = (title, task_id, project_name, workspace_path, models_str)
    with _TASK_DOC_CACHE_LOCK:
        cached = _TASK_DOC_CACHE.get(key)
        if cached is not None:
            return cached
    fields: list[tuple[str, str | None]] = [
        ("title", title),
        ("task_id", task_id),
        ("project_name", project_name),
        ("workspace_path", workspace_path),
    ]
    if models_str:
        for model in sorted(set(models_str.split(","))):
            if model:
                fields.append(("model", model))
    doc = prepare_doc(fields)
    with _TASK_DOC_CACHE_LOCK:
        if len(_TASK_DOC_CACHE) >= _TASK_DOC_CACHE_MAX:
            # Drop oldest half to bound memory without full cold-cache cliff.
            for old_key in list(_TASK_DOC_CACHE.keys())[: _TASK_DOC_CACHE_MAX // 2]:
                _TASK_DOC_CACHE.pop(old_key, None)
        _TASK_DOC_CACHE[key] = doc
    return doc


def _task_match(branches_or_compiled, row, models_csv):
    """Return one complete AND branch, with the strongest field for each term."""
    if isinstance(branches_or_compiled, CompiledQuery):
        compiled = branches_or_compiled
    else:
        if not branches_or_compiled:
            return []
        compiled = compile_query(" | ".join(" ".join(b) for b in branches_or_compiled))
    if not compiled.branches:
        return []
    doc = _get_prepared_task_doc(row, models_csv)
    return match_compiled_with_evidence(compiled, doc)


def _parse_task_delegation(title: str | None) -> dict[str, Any] | None:
    """Extract display-only cross-agent delegation metadata from agent_bridge titles (never changes billing)."""
    if not title:
        return None
    m = _DELEGATION_TITLE_RE.search(str(title))
    if not m:
        return None
    raw_from = m.group(1).strip()
    mapped = _DELEGATION_AGENT_MAP.get(raw_from.lower())
    if not mapped:
        return None
    from_id, from_label = mapped
    bridge_ref = m.group(2).lower()
    return {
        "role": "recipient",
        "from_agent": from_id,
        "from_label": from_label,
        "bridge_ref": bridge_ref,
        "billing_note": f"由 {from_label} 经协作桥委派，按本端账户计费（不重复计入发起端）",
    }


def _validate_ymd(val: str | None, field_name: str = "date") -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.lower() == "all":
        return "all"
    if not _YMD_RE.match(s):
        raise ValueError(f"Invalid {field_name}: expected YYYY-MM-DD or 'all', got {s!r}")
    try:
        date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"Invalid {field_name}: {s!r}") from exc
    return s


def _resolve_date_range(start_date: str | None, end_date: str | None, tz_name: str) -> tuple[str, str]:
    today = _today_local(tz_name)
    s_v = _validate_ymd(start_date, "start_date")
    e_v = _validate_ymd(end_date, "end_date")
    s = s_v if (s_v and s_v != "all") else today
    e = e_v if (e_v and e_v != "all") else s
    if s > e:
        s, e = e, s
    return s, e


def _agent_clause(agent_filter: str | None, table_alias: str = "") -> tuple[str, list[Any]]:
    if not agent_filter or agent_filter == "all":
        return "", []
    col = f"{table_alias}.agent_id" if table_alias else "agent_id"
    if agent_filter == "kimi":
        return f" AND {col} IN ('kimi-work', 'kimi-code')", []
    return f" AND {col} = ?", [agent_filter]


# The task rollup stores total, fallback and reported dollars; rate-card dollars
# are their residual. Counts distinguish a reported zero from a missing price.
_TASK_COST_SQL = '''SUM(e.cost_usd) AS all_usd, SUM(e.req_count) AS reqs,
    SUM(e.source_reported_cost_usd) AS reported_usd, SUM(e.reported_req_count) AS reported_n,
    SUM(e.fallback_cost_usd) AS fallback_usd, SUM(e.fallback_tokens) AS fallback_tok,
    SUM(e.fallback_req_count) AS fallback_n'''
_COST_FIELDS = ('all_usd', 'reqs', 'reported_usd', 'reported_n', 'fallback_usd', 'fallback_tok', 'fallback_n')


def _cost_provenance(r, pricing_model_id=None):
    total, n, reported, reported_n, fallback, tokens, fallback_n = (r[k] or 0 for k in _COST_FIELDS)
    if fallback_n:
        status = 'fallback_only' if fallback_n == n else 'mixed_with_fallback'
    else:
        status = 'source_reported' if n and reported_n == n else 'rate_card'
    return dict(estimate_status=status, source_reported_usd=round(float(reported), 6),
                rate_card_usd=round(max(0., total - reported - fallback), 6),
                fallback_usd=round(float(fallback), 6), fallback_tokens=int(tokens),
                fallback_share_pct=round(100 * fallback / total, 2) if total else 0.,
                pricing_model_id='default' if status == 'fallback_only' else pricing_model_id)


_ACTIVITY_SQL = '''SUM(active_duration_ms) AS active, MIN(first_active_ms) AS first_ms,
                   MAX(last_active_ms) AS last_ms'''


def _activity_metrics(row):
    active = int(row['active'] or 0) if row else 0
    wall = row['last_ms'] - row['first_ms'] if row and row['first_ms'] is not None else 0
    return dict(active_duration_ms=active, wall_duration_ms=wall,
                focus_ratio_pct=round(100 * active / wall, 2) if wall else None)


def _quota_confidence(windows, now):
    rank = {'official': 3, 'cli_calibrated': 2, 'local_estimate': 1, 'unknown': 0}
    warn_sev = {'stable': 0, 'suspect': 1, 'pending_reset': 2, 'unstable': 3, 'unknown': 4, 'contradicted': 5}
    for w in windows:
        reset = parse_strict_iso_utc(w.get('resets_at'))
        expired = bool(reset and reset <= now or w.get('extra', {}).get('expired'))
        warning = w.setdefault('probe_warning', None)
        state = w.get('evidence_state', 'stable')
        reason = w.get('evidence_reason')
        if expired or state == 'unknown':
            state, reason = 'unknown', ('quota window expired' if expired else reason or 'no stable observation')
            for key in ('used_value', 'remaining_value', 'used_percent', 'burn_rate_per_hour', 'estimated_depletion_at'):
                w[key] = None
        elif isinstance(warning, dict):
            candidates = [warning] + [s for s in (warning.get('sources') or []) if isinstance(s, dict)]
            worst = max(candidates, key=lambda item: warn_sev.get(str(item.get('evidence_state') or '').lower(), 5))
            state = str(worst.get('evidence_state') or state)
            reason = worst.get('evidence_reason') or reason
        w['evidence_state'], w['evidence_reason'] = state, reason
        w['confidence_tier'], w['confidence_label'] = classify_confidence_tier(w['source_kind'], state, is_expired=expired)
    if windows:
        # A healthy sibling must not mask a rejected probe. Otherwise choose the best source.
        def priority(w):
            anomalous = bool(w['probe_warning']) or w['evidence_state'] != 'stable'
            return anomalous, (-1 if anomalous else 1) * rank[w['confidence_tier']]

        lead = max(windows, key=priority)
        return {k: lead[k] for k in ('confidence_tier', 'confidence_label', 'evidence_state', 'evidence_reason')}
    tier, label = classify_confidence_tier('unknown', 'unknown')
    return dict(confidence_tier=tier, confidence_label=label, evidence_state='unknown', evidence_reason='no evidence')


class UsageAggregator:
    def __init__(
        self,
        db: UsageDatabase,
        idle_timeout_seconds: int = 300,
        codex_state_backfill_enabled: bool = False,
    ):
        self.db = db
        self.idle_timeout_seconds = idle_timeout_seconds
        self.codex_state_backfill_enabled = codex_state_backfill_enabled
        self._cache_lock = threading.Lock()
        self._cache_version = -1
        self._cache_day = ""
        self._cache: dict[str, Any] = {}
        self._resp_lock = threading.Lock()
        self._resp_cache: dict[Any, tuple[Any, Any]] = {}
        self._inflight: dict[Any, threading.Event] = {}

    def _cached_call(
        self,
        logical_key: Any,
        version_fn: Callable[[], Any],
        compute_fn: Callable[[], Any],
        max_entries: int = 96,
    ) -> Any:
        """Thread-safe bounded cache with singleflight deduplication and race-safe version verification."""
        ver = version_fn()
        flight_key = (logical_key, ver)
        wait_ev: threading.Event | None = None
        while True:
            with self._resp_lock:
                hit = self._resp_cache.get(logical_key)
                if hit is not None and hit[0] == ver:
                    return hit[1]
                existing_ev = self._inflight.get(flight_key)
                if existing_ev is None:
                    wait_ev = threading.Event()
                    self._inflight[flight_key] = wait_ev
                    break
            existing_ev.wait(timeout=10.0)
            ver = version_fn()
            flight_key = (logical_key, ver)
        try:
            val = compute_fn()
            if version_fn() == ver:
                with self._resp_lock:
                    if len(self._resp_cache) >= max_entries:
                        self._resp_cache.pop(next(iter(self._resp_cache)))
                    self._resp_cache[logical_key] = (ver, val)
            return val
        finally:
            with self._resp_lock:
                ev = self._inflight.pop(flight_key, None)
            if ev is not None:
                ev.set()

    def _cache_token(self) -> tuple[int, str]:
        return (self.db.data_version, _today_local(self.db.timezone_name))

    def _cache_get(self, key: str, token: tuple[int, str] | None = None) -> Any:
        dv, day = token if token is not None else self._cache_token()
        with self._cache_lock:
            if self._cache_version != dv or self._cache_day != day:
                self._cache.clear()
                self._cache_version = dv
                self._cache_day = day
                return None
            return self._cache.get(key)

    def _cache_set(self, key: str, value: Any, expected_token: tuple[int, str] | None = None) -> Any:
        cur_dv, cur_day = self._cache_token()
        if expected_token is not None and (cur_dv, cur_day) != expected_token:
            return value
        with self._cache_lock:
            if self._cache_version != cur_dv or self._cache_day != cur_day:
                self._cache.clear()
                self._cache_version = cur_dv
                self._cache_day = cur_day
            self._cache[key] = value
        return value

    def resolve_range(self, start_date: str | None, end_date: str | None) -> tuple[str, str]:
        """Resolve date range, supporting 'all' (earliest DB event through today)."""
        today = _today_local(self.db.timezone_name)
        s_v = _validate_ymd(start_date, "start_date")
        e_v = _validate_ymd(end_date, "end_date")
        if s_v == "all" or e_v == "all":
            cache_tok = self._cache_token()
            cached = self._cache_get("all_range", cache_tok)
            if cached is not None:
                return cached
            with self.db.read_conn() as conn:
                row = conn.execute("SELECT MIN(local_date) AS min_d, MAX(local_date) AS max_d FROM daily_rollup").fetchone()
                min_d = str(row["min_d"]) if (row and row["min_d"]) else today
                max_d = str(row["max_d"]) if (row and row["max_d"]) else today
                return self._cache_set("all_range", (min_d, max(max_d, today)), expected_token=cache_tok)
        return _resolve_date_range(s_v, e_v, self.db.timezone_name)

    def get_freshness(self) -> dict[str, Any]:
        """Ultra-lightweight freshness & running-count endpoint for header/non-overview tabs."""
        now_utc = datetime.now(timezone.utc)
        today = _today_local(self.db.timezone_name)
        with self.db.read_conn() as conn:
            hb_row = conn.execute("SELECT MAX(last_sync_at) AS latest_sync FROM collector_heartbeats").fetchone()
            ev_row = conn.execute("SELECT MAX(occurred_at) AS latest_ev FROM usage_events").fetchone()
            t_rows = conn.execute(
                "SELECT task_id, agent_id, status, last_active_at FROM tasks WHERE status = 'running'"
            ).fetchall()
            running_tasks = 0
            running_agent_groups: set[str] = set()
            for tr in t_rows:
                if self._effective_status(tr["status"], tr["last_active_at"], now_utc) == "running":
                    running_tasks += 1
                    ag = str(tr["agent_id"] or "")
                    running_agent_groups.add("kimi" if ag in ("kimi-work", "kimi-code") else ag)
        return {
            "server_time": format_utc(now_utc),
            "last_updated_at": (hb_row["latest_sync"] if hb_row and hb_row["latest_sync"] else None)
            or (ev_row["latest_ev"] if ev_row and ev_row["latest_ev"] else None)
            or format_utc(now_utc),
            "today": today,
            "timezone": self.db.timezone_name,
            "data_version": self.db.data_version,
            "running_agents": len(running_agent_groups),
            "running_tasks": running_tasks,
        }

    def _effective_status(self, raw_status: str | None, last_active_at: str | None, now_utc: datetime) -> str:
        st = (raw_status or "idle").lower()
        if st == "running":
            if last_active_at:
                dt = parse_iso_utc(last_active_at)
                if (now_utc - dt).total_seconds() > self.idle_timeout_seconds:
                    return "idle"
            return "running"
        return st

    def _compute_streaks_and_extremes(self, conn) -> dict[str, Any]:
        days_rows = conn.execute(
            """
            SELECT local_date, SUM(total_tokens) AS tokens, SUM(cost_usd) AS cost, SUM(req_count) AS reqs
            FROM daily_rollup
            GROUP BY local_date
            ORDER BY local_date ASC
            """
        ).fetchall()
        active_days = len(days_rows)
        peak_day = None
        dates: list[str] = []
        for r in days_rows:
            d = str(r["local_date"])
            dates.append(d)
            tok = int(r["tokens"] or 0)
            if peak_day is None or tok > peak_day["total_tokens"]:
                peak_day = {
                    "date": d,
                    "total_tokens": tok,
                    "cost_usd": round(float(r["cost"] or 0.0), 4),
                    "requests": int(r["reqs"] or 0),
                }

        longest_streak = 0
        current_streak = 0
        if dates:
            date_objs = [d_obj for d in dates if (d_obj := _parse_ymd(d)) is not None]
            if date_objs:
                run = 1
                longest_streak = 1
                for i in range(1, len(date_objs)):
                    if (date_objs[i] - date_objs[i - 1]).days == 1:
                        run += 1
                        longest_streak = max(longest_streak, run)
                    else:
                        run = 1
                today_d = datetime.now(get_zone(self.db.timezone_name)).date()
                if (today_d - date_objs[-1]).days <= 1:
                    current_streak = 1
                    for i in range(len(date_objs) - 1, 0, -1):
                        if (date_objs[i] - date_objs[i - 1]).days == 1:
                            current_streak += 1
                        else:
                            break

        heavy_row = conn.execute(
            """
            SELECT sub.task_id, COALESCE(NULLIF(t.title, ''), sub.task_id) AS title,
                   COALESCE(t.agent_id, sub.agent_id) AS agent_id, sub.tokens, sub.cost
            FROM (
                SELECT task_id, MIN(agent_id) AS agent_id, SUM(total_tokens) AS tokens, SUM(cost_usd) AS cost
                FROM task_daily_rollup
                GROUP BY task_id
                ORDER BY tokens DESC
                LIMIT 1
            ) sub
            LEFT JOIN tasks t ON t.task_id = sub.task_id
            """
        ).fetchone()
        heaviest_task = (
            {
                "task_id": heavy_row["task_id"],
                "title": heavy_row["title"],
                "agent_id": heavy_row["agent_id"],
                "total_tokens": int(heavy_row["tokens"] or 0),
                "cost_usd": round(float(heavy_row["cost"] or 0.0), 4),
            }
            if heavy_row
            else None
        )

        return {
            "active_days": active_days,
            "current_streak": current_streak,
            "longest_streak": longest_streak,
            "peak_day": peak_day,
            "heaviest_task": heaviest_task,
        }

    def _detect_cache_miss_alerts(self, conn, start_date: str, end_date: str) -> list[dict[str, Any]]:
        """Flag tasks with >=3 consecutive turns above 20k input where cache_read == 0."""
        cand_rows = conn.execute(
            """
            SELECT task_id
            FROM usage_events
            WHERE local_date BETWEEN ? AND ? AND input_uncached >= 20000 AND cache_read = 0
            GROUP BY task_id
            HAVING COUNT(*) >= 3
            """,
            (start_date, end_date),
        ).fetchall()
        cand_ids = [str(r["task_id"]) for r in cand_rows]
        if not cand_ids:
            return []
        ph = ",".join("?" for _ in cand_ids)
        rows = conn.execute(
            f"""
            SELECT e.task_id, COALESCE(NULLIF(t.title, ''), e.task_id) AS title,
                   e.agent_id, e.model_canonical, e.input_uncached, e.cache_read, e.occurred_at
            FROM usage_events e
            LEFT JOIN tasks t ON t.task_id = e.task_id
            WHERE e.local_date BETWEEN ? AND ? AND e.task_id IN ({ph})
            ORDER BY e.task_id, e.occurred_at ASC
            """,
            [start_date, end_date, *cand_ids],
        ).fetchall()

        alerts: list[dict[str, Any]] = []
        by_task: dict[str, list[Any]] = defaultdict(list)
        for r in rows:
            by_task[str(r["task_id"])].append(r)

        for tid, evs in by_task.items():
            streak = 0
            max_streak = 0
            wasted_tokens = 0
            last_model = ""
            for r in evs:
                in_u = int(r["input_uncached"] or 0)
                cr = int(r["cache_read"] or 0)
                if in_u >= 20_000 and cr == 0:
                    streak += 1
                    wasted_tokens += in_u
                    max_streak = max(max_streak, streak)
                    last_model = str(r["model_canonical"])
                else:
                    streak = 0
            if max_streak >= 3:
                alerts.append(
                    {
                        "task_id": tid,
                        "title": str(evs[0]["title"]),
                        "agent_id": str(evs[0]["agent_id"]),
                        "model": last_model,
                        "consecutive_zero_cache_turns": max_streak,
                        "uncached_tokens_affected": wasted_tokens,
                    }
                )
        alerts.sort(key=lambda x: x["uncached_tokens_affected"], reverse=True)
        return alerts[:8]

    def get_quotas_summary(self, conn=None, credit_ledger: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Build enriched quota cards with burn rate, ETA, and linked agents."""
        today = _today_local(self.db.timezone_name)
        month_prefix = today[:7] + "-01"
        since_7d_date = (datetime.now(get_zone(self.db.timezone_name)).date() - timedelta(days=7)).strftime("%Y-%m-%d")
        dep_start = min(month_prefix, since_7d_date)
        credit_accts = getattr(self, "_known_credit_accts", set())

        def _ver() -> tuple[Any, ...]:
            return (
                self.db.quota_version,
                self.db.range_version_token(dep_start, today),
                self.db.accounts_version_token(credit_accts),
                today,
                int(time.time() // 30),
            )

        def _compute() -> list[dict[str, Any]]:
            from contextlib import nullcontext

            ctx = self.db.read_conn() if conn is None else nullcontext(conn)
            with ctx as c:
                now_utc = datetime.now(timezone.utc)
                since_24h = format_utc(now_utc - timedelta(hours=24))
                since_5h = format_utc(now_utc - timedelta(hours=5))
                dt_7d = now_utc - timedelta(days=7)
                since_7d = format_utc(dt_7d)
                since_7d_local_date, _ = to_local_date_hour(dt_7d, self.db.timezone_name)
                pricing = self.db.pricing

                accounts = c.execute("SELECT * FROM accounts WHERE COALESCE(archived, 0) = 0 ORDER BY rowid ASC").fetchall()
                cl = credit_ledger if credit_ledger is not None else self._compute_credit_ledger(c)

                # 1 query for all latest snapshots via materialized quota_latest (replaces 12x ROW_NUMBER scans)
                snaps_by_acct: dict[str, list[Any]] = defaultdict(list)
                for sr in c.execute("SELECT * FROM quota_latest ORDER BY account_id ASC, window_name ASC").fetchall():
                    snaps_by_acct[str(sr["account_id"])].append(sr)

                # Hybrid 7d/24h/5h stats: 24h+5h on <=24h usage_events (~3ms) + 7d from daily_rollup (> boundary) + boundary day
                rwin_by_acct: dict[str, dict[str, Any]] = defaultdict(
                    lambda: {
                        "tok_24h": 0, "cost_24h": 0.0,
                        "tok_5h": 0, "in_5h": 0, "cr_5h": 0, "out_5h": 0,
                        "tok_7d": 0, "in_7d": 0, "cr_7d": 0, "out_7d": 0,
                    }
                )
                for rw in c.execute(
                    """
                    SELECT
                        account_id,
                        COALESCE(SUM(total_tokens), 0) AS tok_24h,
                        COALESCE(SUM(cost_usd), 0.0) AS cost_24h,
                        COALESCE(SUM(CASE WHEN occurred_at >= ? THEN total_tokens ELSE 0 END), 0) AS tok_5h,
                        COALESCE(SUM(CASE WHEN occurred_at >= ? THEN input_uncached ELSE 0 END), 0) AS in_5h,
                        COALESCE(SUM(CASE WHEN occurred_at >= ? THEN cache_read ELSE 0 END), 0) AS cr_5h,
                        COALESCE(SUM(CASE WHEN occurred_at >= ? THEN output_total ELSE 0 END), 0) AS out_5h
                    FROM usage_events
                    WHERE occurred_at >= ?
                    GROUP BY account_id
                    """,
                    (since_5h, since_5h, since_5h, since_5h, since_24h),
                ).fetchall():
                    slot = rwin_by_acct[str(rw["account_id"] or "")]
                    slot["tok_24h"] = int(rw["tok_24h"] or 0)
                    slot["cost_24h"] = float(rw["cost_24h"] or 0.0)
                    slot["tok_5h"] = int(rw["tok_5h"] or 0)
                    slot["in_5h"] = int(rw["in_5h"] or 0)
                    slot["cr_5h"] = int(rw["cr_5h"] or 0)
                    slot["out_5h"] = int(rw["out_5h"] or 0)

                # Full calendar days strictly after since_7d_local_date from daily_rollup (~0.2ms)
                for r7 in c.execute(
                    """
                    SELECT account_id,
                           COALESCE(SUM(total_tokens), 0) AS tok_7d,
                           COALESCE(SUM(input_uncached), 0) AS in_7d,
                           COALESCE(SUM(cache_read), 0) AS cr_7d,
                           COALESCE(SUM(output_total), 0) AS out_7d
                    FROM daily_rollup
                    WHERE local_date > ?
                    GROUP BY account_id
                    """,
                    (since_7d_local_date,),
                ).fetchall():
                    slot = rwin_by_acct[str(r7["account_id"] or "")]
                    slot["tok_7d"] += int(r7["tok_7d"] or 0)
                    slot["in_7d"] += int(r7["in_7d"] or 0)
                    slot["cr_7d"] += int(r7["cr_7d"] or 0)
                    slot["out_7d"] += int(r7["out_7d"] or 0)

                # Partial boundary day only (local_date = since_7d_local_date AND occurred_at >= since_7d)
                for rb in c.execute(
                    """
                    SELECT account_id,
                           COALESCE(SUM(total_tokens), 0) AS tok_7d,
                           COALESCE(SUM(input_uncached), 0) AS in_7d,
                           COALESCE(SUM(cache_read), 0) AS cr_7d,
                           COALESCE(SUM(output_total), 0) AS out_7d
                    FROM usage_events
                    WHERE local_date = ? AND occurred_at >= ?
                    GROUP BY account_id
                    """,
                    (since_7d_local_date, since_7d),
                ).fetchall():
                    slot = rwin_by_acct[str(rb["account_id"] or "")]
                    slot["tok_7d"] += int(rb["tok_7d"] or 0)
                    slot["in_7d"] += int(rb["in_7d"] or 0)
                    slot["cr_7d"] += int(rb["cr_7d"] or 0)
                    slot["out_7d"] += int(rb["out_7d"] or 0)

                # 1 grouped query on daily_rollup for month-to-date totals across all accounts
                rmonth_by_acct: dict[str, Any] = {}
                for rm in c.execute(
                    """
                    SELECT account_id,
                           COALESCE(SUM(total_tokens), 0) AS tok,
                           COALESCE(SUM(cost_usd), 0.0) AS cost
                    FROM daily_rollup
                    WHERE local_date >= ?
                    GROUP BY account_id
                    """,
                    (month_prefix,),
                ).fetchall():
                    rmonth_by_acct[str(rm["account_id"] or "")] = rm

                result: list[dict[str, Any]] = []
                for acct in accounts:
                    aid = str(acct["account_id"])
                    billing_mode = str(acct["billing_mode"])
                    currency = str(acct["currency"] or "USD").upper()
                    monthly_budget = float(acct["monthly_budget"]) if acct["monthly_budget"] is not None else None
                    linked = json.loads(acct["linked_agents_json"] or "[]")
                    cfg_extra = json.loads(acct["config_json"] or "{}")

                    snaps = snaps_by_acct.get(aid, [])
                    rwin = rwin_by_acct.get(aid)
                    rmonth = rmonth_by_acct.get(aid)

                    tok_24h = int(rwin["tok_24h"] or 0) if rwin else 0
                    cost_24h_usd = float(rwin["cost_24h"] or 0.0) if rwin else 0.0
                    tok_5h = int(rwin["tok_5h"] or 0) if rwin else 0
                    in_5h = int(rwin["in_5h"] or 0) if rwin else 0
                    cr_5h = int(rwin["cr_5h"] or 0) if rwin else 0
                    out_5h = int(rwin["out_5h"] or 0) if rwin else 0
                    tok_7d = int(rwin["tok_7d"] or 0) if rwin else 0
                    in_7d = int(rwin["in_7d"] or 0) if rwin else 0
                    cr_7d = int(rwin["cr_7d"] or 0) if rwin else 0
                    out_7d = int(rwin["out_7d"] or 0) if rwin else 0
                    tok_month = int(rmonth["tok"] or 0) if rmonth else 0
                    cost_month_usd = float(rmonth["cost"] or 0.0) if rmonth else 0.0

                    windows: list[dict[str, Any]] = []
                    expired_calibrations = {}
                    expired_snapshots: dict[str, dict[str, Any]] = {}
                    is_bailian_cli_acct = (
                        acct["quota_source"] == "bailian_token_plan_cli"
                        or (
                            aid == "dashscope-token-plan"
                            and acct["quota_source"] == "budget_estimate"
                            and self.db._is_subscription_account(aid)
                        )
                    )
                    bailian_fallback_warning: dict[str, Any] | None = None
                    for s in snaps:
                        warning = json.loads(s['probe_warning_json']) if s['probe_warning_json'] else None
                        # Bailian Token Plan CLI fallback: if monthly_quota has no valid unexpired official reading
                        # (cold-start failure or elapsed cycle), retain its warning and fall back to monthly_budget.
                        if is_bailian_cli_acct and s["window_name"] == "monthly_quota":
                            src_k = str(s["source_kind"] or "")
                            reset_dt = parse_strict_iso_utc(s["resets_at"]) if s["resets_at"] else None
                            is_expired_mq = bool(reset_dt is not None and reset_dt <= now_utc)
                            warn_states: list[str] = []
                            if isinstance(warning, dict):
                                top_ws = str(warning.get("evidence_state") or "").strip().lower()
                                if top_ws:
                                    warn_states.append(top_ws)
                                for src_w in warning.get("sources") or []:
                                    if isinstance(src_w, dict):
                                        sw = str(src_w.get("evidence_state") or "").strip().lower()
                                        if sw:
                                            warn_states.append(sw)
                            has_unknown_warn = "unknown" in warn_states
                            if src_k == "unknown" or str(s["evidence_state"] or "") == "unknown" or has_unknown_warn or is_expired_mq:
                                warn_reason = (
                                    (warning or {}).get("evidence_reason")
                                    or s["evidence_reason"]
                                    or ("官方 CLI 月度配额窗口已过重置时间，待重新拉取" if is_expired_mq else "官方 CLI 探测失败")
                                )
                                if "回退" not in str(warn_reason) and "估算" not in str(warn_reason):
                                    warn_reason = f"{warn_reason}；已回退本地月度预算估算"
                                fb_state = "contradicted" if "contradicted" in warn_states else "suspect"
                                bailian_fallback_warning = {
                                    "source_kind": "exact_api",
                                    "evidence_state": fb_state,
                                    "evidence_reason": warn_reason,
                                    "observed_at": (warning or {}).get("observed_at") or s["observed_at"],
                                }
                                continue
                        # An explicitly elapsed manual pool calibration withdraws the percentage.
                        # Keep both its audit trail and the warning on the replacement token window.
                        if (acct['quota_source'] == 'antigravity_waterline' and warning
                                and s['source_kind'] == warning['source_kind'] == 'cli_calibrated'
                                and warning['evidence_state'] == 'unknown'
                                and s['window_name'] in ('5h_rolling', '7d_gemini', '7d_claude')):
                            source = c.execute('''SELECT resets_at FROM quota_source_latest
                                WHERE account_id=? AND window_name=? AND source_kind='cli_calibrated' ''',
                                               (aid, s['window_name'])).fetchone()
                            reset = parse_strict_iso_utc(source[0]) if source else None
                            if reset and reset <= now_utc:
                                expired_calibrations[s['window_name']] = warning
                                continue
                        # Drop stale rolling/weekly percent snapshots whose reset timestamp has already elapsed
                        if (
                            s["resets_at"]
                            and str(s["unit"] or "").lower() == "percent"
                            and str(s["source_kind"] or "") in ("cli_calibrated", "embedded_log", "exact_api")
                        ):
                            if (parse_iso_utc(s['resets_at']) < now_utc and not warning
                                    and acct['quota_source'] in ('codex_embedded', 'kimi_code_api', 'antigravity_waterline')
                                    and s['window_name'] in ('5h_rolling', '7d_weekly', '7d_gemini', '7d_claude')):
                                expired_snapshots[str(s['window_name'])] = {
                                    "observed_at": s["observed_at"],
                                    "source_kind": str(s["source_kind"] or ""),
                                }
                                continue
                        used = float(s["used_value"] or 0.0)
                        limit = float(s["limit_value"]) if s["limit_value"] is not None else None
                        rem = float(s["remaining_value"]) if s["remaining_value"] is not None else (
                            max(0.0, limit - used) if limit is not None else None
                        )
                        unit = str(s["unit"])
                        burn_hr = float(s["burn_rate_per_hour"]) if s["burn_rate_per_hour"] is not None else None
                        eta = s["estimated_depletion_at"]
                        if burn_hr is None and unit.lower() in ("cny", "usd", "aud") and cost_24h_usd > 0:
                            burn_hr = round(_usd_to_currency(cost_24h_usd, unit, pricing) / 24.0, 4)
                        if eta is None and burn_hr and burn_hr > 0 and rem is not None and rem > 0:
                            hrs_left = min(24 * 365, rem / burn_hr)
                            eta = format_utc(now_utc + timedelta(hours=hrs_left))

                        pct_used = None
                        if unit == "percent":
                            pct_used = round(used, 2)
                        elif limit and limit > 0:
                            pct_used = round(min(100.0, used / limit * 100.0), 2)

                        windows.append(
                            {
                                "window_name": s["window_name"],
                                "used_value": round(used, 4),
                                "limit_value": round(limit, 4) if limit is not None else None,
                                "remaining_value": round(rem, 4) if rem is not None else None,
                                "used_percent": pct_used,
                                "unit": unit,
                                "burn_rate_per_hour": burn_hr,
                                "estimated_depletion_at": eta,
                                "resets_at": s["resets_at"],
                                "source_kind": s["source_kind"],
                                "observed_at": s["observed_at"],
                                "extra": json.loads(s["extra_json"] or "{}"),
                                "evidence_state": s['evidence_state'],
                                "evidence_reason": s['evidence_reason'],
                                "probe_warning": warning,
                            }
                        )

                    # Antigravity dual-pool (Gemini vs 3p Claude/GPT) hybrid 7d rollup + 5h live query (~1ms total)
                    if acct["quota_source"] == "antigravity_waterline":
                        pool_case_sql = """
                            CASE
                                WHEN LOWER(model_canonical) LIKE 'claude%'
                                  OR LOWER(model_canonical) LIKE 'gpt%'
                                  OR LOWER(model_canonical) LIKE 'o1%'
                                  OR LOWER(model_canonical) LIKE 'o3%'
                                  OR LOWER(model_canonical) LIKE 'o4%'
                                  OR LOWER(model_canonical) LIKE 'codex%'
                                THEN 'claude'
                                WHEN LOWER(model_canonical) LIKE 'gemini%'
                                THEN 'gemini'
                                ELSE 'other'
                            END
                        """
                        pool_stats: dict[str, dict[str, Any]] = {
                            "gemini": {"reqs": 0, "tok": 0, "in_u": 0, "cr": 0, "out_t": 0, "shadow_usd": 0.0},
                            "claude": {"reqs": 0, "tok": 0, "in_u": 0, "cr": 0, "out_t": 0, "shadow_usd": 0.0},
                        }
                        for pr in c.execute(
                            f"""
                            SELECT {pool_case_sql} AS pool,
                                   COALESCE(SUM(req_count), 0) AS reqs,
                                   COALESCE(SUM(total_tokens), 0) AS tok,
                                   COALESCE(SUM(input_uncached), 0) AS in_u,
                                   COALESCE(SUM(cache_read), 0) AS cr,
                                   COALESCE(SUM(output_total), 0) AS out_t,
                                   COALESCE(SUM(cost_usd), 0.0) AS shadow_usd
                            FROM daily_rollup
                            WHERE account_id = ? AND local_date > ?
                            GROUP BY pool
                            """,
                            (aid, since_7d_local_date),
                        ).fetchall():
                            pk = str(pr["pool"])
                            if pk in pool_stats:
                                ps = pool_stats[pk]
                                ps["reqs"] += int(pr["reqs"] or 0)
                                ps["tok"] += int(pr["tok"] or 0)
                                ps["in_u"] += int(pr["in_u"] or 0)
                                ps["cr"] += int(pr["cr"] or 0)
                                ps["out_t"] += int(pr["out_t"] or 0)
                                ps["shadow_usd"] += float(pr["shadow_usd"] or 0.0)
                        for prb in c.execute(
                            f"""
                            SELECT {pool_case_sql} AS pool,
                                   COUNT(*) AS reqs,
                                   COALESCE(SUM(total_tokens), 0) AS tok,
                                   COALESCE(SUM(input_uncached), 0) AS in_u,
                                   COALESCE(SUM(cache_read), 0) AS cr,
                                   COALESCE(SUM(output_total), 0) AS out_t,
                                   COALESCE(SUM(cost_usd), 0.0) AS shadow_usd
                            FROM usage_events
                            WHERE account_id = ? AND local_date = ? AND occurred_at >= ?
                            GROUP BY pool
                            """,
                            (aid, since_7d_local_date, since_7d),
                        ).fetchall():
                            pk = str(prb["pool"])
                            if pk in pool_stats:
                                ps = pool_stats[pk]
                                ps["reqs"] += int(prb["reqs"] or 0)
                                ps["tok"] += int(prb["tok"] or 0)
                                ps["in_u"] += int(prb["in_u"] or 0)
                                ps["cr"] += int(prb["cr"] or 0)
                                ps["out_t"] += int(prb["out_t"] or 0)
                                ps["shadow_usd"] += float(prb["shadow_usd"] or 0.0)
                        for ps in pool_stats.values():
                            ps["shadow_usd"] = round(ps["shadow_usd"], 4)

                        g5 = c.execute(
                            """
                            SELECT
                                COALESCE(SUM(total_tokens), 0) AS tok,
                                COALESCE(SUM(input_uncached), 0) AS in_u,
                                COALESCE(SUM(cache_read), 0) AS cr,
                                COALESCE(SUM(output_total), 0) AS out_t
                            FROM usage_events
                            WHERE account_id = ? AND occurred_at >= ?
                              AND LOWER(model_canonical) LIKE 'gemini%'
                            """,
                            (aid, since_5h),
                        ).fetchone()
                        g5_tok = int(g5["tok"] or 0) if g5 else 0
                        g5_in = int(g5["in_u"] or 0) if g5 else 0
                        g5_cr = int(g5["cr"] or 0) if g5 else 0
                        g5_out = int(g5["out_t"] or 0) if g5 else 0

                        existing_by_name = {w["window_name"]: w for w in windows}
                        ordered_windows: list[dict[str, Any]] = []
                        for w_name, pk, note in (
                            ("7d_gemini", "gemini", "近7天 Gemini 池实耗；点右上角「校准」可填入反重力设置中的周限额%"),
                            ("7d_claude", "claude", "近7天反重力第三方池（Claude / GPT）实耗；点「校准」可同步官方%"),
                        ):
                            ps = pool_stats[pk]
                            if w_name in existing_by_name:
                                w_obj = existing_by_name[w_name]
                                w_obj["extra"] = {
                                    **(w_obj.get("extra") or {}),
                                    "pool": pk,
                                    "tokens_7d": ps["tok"],
                                    "effective_tokens": ps["in_u"] + ps["out_t"],
                                    "requests_7d": ps["reqs"],
                                    "cache_hit_rate": _safe_cache_rate(ps["in_u"], ps["cr"]),
                                    "shadow_usd_7d": ps["shadow_usd"],
                                }
                                ordered_windows.append(w_obj)
                            else:
                                ordered_windows.append(
                                    {
                                        "window_name": w_name,
                                        "used_value": ps["tok"],
                                        "limit_value": None,
                                        "remaining_value": None,
                                        "used_percent": None,
                                        "unit": "tokens",
                                        "burn_rate_per_hour": round(ps["tok"] / 168.0, 1),
                                        "estimated_depletion_at": None,
                                        "resets_at": None,
                                        "source_kind": "local_estimate",
                                        "observed_at": format_utc(now_utc),
                                        "extra": {
                                            "uncalibrated": True,
                                            "pool": pk,
                                            "requests_7d": ps["reqs"],
                                            "input_uncached": ps["in_u"],
                                            "cache_read": ps["cr"],
                                            "output_total": ps["out_t"],
                                            "effective_tokens": ps["in_u"] + ps["out_t"],
                                            "cache_hit_rate": _safe_cache_rate(ps["in_u"], ps["cr"]),
                                            "shadow_usd_7d": ps["shadow_usd"],
                                            "note": note,
                                        },
                                    }
                                )
                        if "5h_rolling" in existing_by_name:
                            w5 = existing_by_name["5h_rolling"]
                            is_gemini_5h = str((w5.get("extra") or {}).get("bucket_id") or "").lower() == "gemini-5h"
                            s5_tok = g5_tok if is_gemini_5h else tok_5h
                            s5_in = g5_in if is_gemini_5h else in_5h
                            s5_cr = g5_cr if is_gemini_5h else cr_5h
                            s5_out = g5_out if is_gemini_5h else out_5h
                            w5["extra"] = {
                                **(w5.get("extra") or {}),
                                "pool": "gemini" if is_gemini_5h else "all",
                                "tokens_5h": s5_tok,
                                "effective_tokens": s5_in + s5_out,
                                "cache_hit_rate": _safe_cache_rate(s5_in, s5_cr),
                            }
                            ordered_windows.append(w5)
                        else:
                            burn_tok_hr = round(tok_5h / 5.0, 1) if tok_5h > 0 else round(tok_24h / 24.0, 1)
                            ordered_windows.append(
                                {
                                    "window_name": "5h_rolling",
                                    "used_value": tok_5h,
                                    "limit_value": None,
                                    "remaining_value": None,
                                    "used_percent": None,
                                    "unit": "tokens",
                                    "burn_rate_per_hour": burn_tok_hr,
                                    "estimated_depletion_at": None,
                                    "resets_at": None,
                                    "source_kind": "local_estimate",
                                    "observed_at": format_utc(now_utc),
                                    "extra": {
                                        "uncalibrated": True,
                                        "input_uncached": in_5h,
                                        "cache_read": cr_5h,
                                        "output_total": out_5h,
                                        "effective_tokens": in_5h + out_5h,
                                        "cache_hit_rate": _safe_cache_rate(in_5h, cr_5h),
                                        "note": "近5小时全池实耗（含 Gemini + 第三方 Claude/GPT）",
                                    },
                                }
                            )
                        pool_names = {w['window_name'] for w in ordered_windows}
                        windows = ordered_windows + [w for w in windows if w['window_name'] not in pool_names]
                    # Fallback synthesized windows when no active external snapshot exists yet
                    elif not windows:
                        if acct["quota_source"] == "historical_inactive":
                            pass
                        elif acct["quota_source"] in ("kimi_code_api", "codex_embedded"):
                            burn_tok_hr = round(tok_5h / 5.0, 1) if tok_5h > 0 else round(tok_24h / 24.0, 1)
                            note_5h = (
                                "官方快照已过重置窗或暂缺，仅展示本地近 5h 实耗；点右上角「校准」可同步官方剩余%"
                                if acct["quota_source"] == "codex_embedded"
                                else "官方未公开固定 Token 上限或快照已过期，仅展示近 5h 实耗；点右上角「校准」可同步官方剩余%"
                            )
                            windows.append(
                                {
                                    "window_name": "5h_rolling",
                                    "used_value": tok_5h,
                                    "limit_value": None,
                                    "remaining_value": None,
                                    "used_percent": None,
                                    "unit": "tokens",
                                    "burn_rate_per_hour": burn_tok_hr,
                                    "estimated_depletion_at": None,
                                    "resets_at": None,
                                    "source_kind": "local_estimate",
                                    "observed_at": format_utc(now_utc),
                                    "extra": {
                                        "uncalibrated": True,
                                        "input_uncached": in_5h,
                                        "cache_read": cr_5h,
                                        "output_total": out_5h,
                                        "effective_tokens": in_5h + out_5h,
                                        "cache_hit_rate": _safe_cache_rate(in_5h, cr_5h),
                                        "note": note_5h,
                                    },
                                }
                            )
                            windows.append(
                                {
                                    "window_name": "7d_weekly",
                                    "used_value": tok_7d,
                                    "limit_value": None,
                                    "remaining_value": None,
                                    "used_percent": None,
                                    "unit": "tokens",
                                    "burn_rate_per_hour": round(tok_7d / 168.0, 1),
                                    "estimated_depletion_at": None,
                                    "resets_at": None,
                                    "source_kind": "local_estimate",
                                    "observed_at": format_utc(now_utc),
                                    "extra": {
                                        "uncalibrated": True,
                                        "input_uncached": in_7d,
                                        "cache_read": cr_7d,
                                        "output_total": out_7d,
                                        "effective_tokens": in_7d + out_7d,
                                        "cache_hit_rate": _safe_cache_rate(in_7d, cr_7d),
                                        "note": "含缓存读在内的近 7 天实耗（缓存读通常权重极低）",
                                    },
                                }
                            )
                        elif aid in cl["pools_by_account"]:
                            pool = cl["pools_by_account"][aid]
                            exp_iso = f"{pool['expires_at']}T23:59:59Z" if pool.get("expires_at") else None
                            burn_hr = round(float(pool.get("daily_burn_calendar_usd") or 0.0) / 24.0, 4)
                            grants_list = pool.get("grants") or []
                            all_expired = bool(grants_list) and all(g.get("expired") for g in grants_list)
                            windows.append(
                                {
                                    "window_name": "promo_credit",
                                    "used_value": pool["used_usd"],
                                    "limit_value": pool["total_granted_usd"],
                                    "remaining_value": pool["remaining_usd"],
                                    "used_percent": pool["used_percent"],
                                    "unit": "usd",
                                    "burn_rate_per_hour": burn_hr,
                                    "estimated_depletion_at": format_utc(
                                        now_utc + timedelta(hours=min(24 * 90, pool["remaining_usd"] / burn_hr))
                                    )
                                    if burn_hr > 0 and pool["remaining_usd"] > 0
                                    else None,
                                    "resets_at": exp_iso,
                                    "source_kind": "exact_credit_pool",
                                    "observed_at": format_utc(now_utc),
                                    "extra": {
                                        "month_tokens": tok_month,
                                        "source_subscription": pool.get("source_subscription"),
                                        "days_remaining": pool.get("days_remaining"),
                                        "daily_burn_usd": pool.get("daily_burn_calendar_usd"),
                                        "post_expiry_monthly_est_usd": pool.get("post_expiry_monthly_est_usd"),
                                        "overflow_cash_usd": pool.get("overflow_cash_usd"),
                                        "grants": grants_list,
                                        "expired": all_expired,
                                    },
                                }
                            )
                        elif billing_mode == "budget_estimate" or monthly_budget is not None:
                            used_native = round(_usd_to_currency(cost_month_usd, currency, pricing), 4)
                            limit_native = monthly_budget
                            rem_native = round(max(0.0, limit_native - used_native), 4) if limit_native else None
                            pct = round(min(100.0, used_native / limit_native * 100.0), 2) if limit_native and limit_native > 0 else None
                            burn_hr = round(_usd_to_currency(cost_24h_usd, currency, pricing) / 24.0, 4)
                            loc_now = now_utc.astimezone(get_zone(self.db.timezone_name))
                            ny = loc_now.year + (1 if loc_now.month == 12 else 0)
                            nm = 1 if loc_now.month == 12 else loc_now.month + 1
                            reset_dt = datetime(ny, nm, 1, 0, 0, tzinfo=get_zone(self.db.timezone_name)).astimezone(timezone.utc)
                            fb_extra: dict[str, Any] = {"month_tokens": tok_month}
                            if bailian_fallback_warning is not None:
                                fb_extra["fallback_from"] = "bailian_token_plan_cli"
                            windows.append(
                                {
                                    "window_name": "monthly_budget",
                                    "used_value": used_native,
                                    "limit_value": limit_native,
                                    "remaining_value": rem_native,
                                    "used_percent": pct,
                                    "unit": currency.lower(),
                                    "burn_rate_per_hour": burn_hr,
                                    "estimated_depletion_at": format_utc(now_utc + timedelta(hours=min(24 * 90, rem_native / burn_hr)))
                                    if burn_hr > 0 and rem_native and rem_native > 0
                                    else None,
                                    "resets_at": format_utc(reset_dt),
                                    "source_kind": "budget_estimate",
                                    "observed_at": format_utc(now_utc),
                                    "probe_warning": bailian_fallback_warning,
                                    "extra": fb_extra,
                                }
                            )

                    # Enrich live Bailian Token Plan monthly_quota window with local monthly ledger statistics
                    # inside `extra` (avoids injecting a second budget_estimate window that would downgrade quota_advice).
                    if is_bailian_cli_acct:
                        used_native = round(_usd_to_currency(cost_month_usd, currency, pricing), 4)
                        rem_native = round(max(0.0, monthly_budget - used_native), 4) if monthly_budget else None
                        local_pct = (
                            round(min(100.0, used_native / monthly_budget * 100.0), 2)
                            if monthly_budget and monthly_budget > 0
                            else None
                        )
                        for w_obj in windows:
                            if w_obj.get("window_name") == "monthly_quota" and w_obj.get("source_kind") == "exact_api":
                                w_obj["extra"] = {
                                    **(w_obj.get("extra") or {}),
                                    "month_tokens": tok_month,
                                    "month_equiv_amount": used_native,
                                    "month_equiv_currency": currency,
                                    "month_equiv_cny": (
                                        used_native
                                        if currency == "CNY"
                                        else round(_usd_to_currency(cost_month_usd, "CNY", pricing), 4)
                                    ),
                                    "monthly_budget": monthly_budget,
                                    "month_remaining_equiv": rem_native,
                                    "local_est_used_percent": local_pct,
                                }

                    # Preserve any expired constraint windows as explicit unknown placeholders so
                    # a healthy short window (e.g. 5h) can NEVER mask an expired weekly window.
                    # Retired historical short windows (e.g. a months-old 5h sub-limit that the SAME upstream
                    # source stopped reporting >7 days before its latest active weekly window) are omitted.
                    present_wins = {w["window_name"] for w in windows}
                    for exp_win, exp_meta in sorted(expired_snapshots.items()):
                        if exp_win not in present_wins:
                            exp_obs = parse_strict_iso_utc(exp_meta.get("observed_at"))
                            exp_src = exp_meta.get("source_kind") or ""
                            is_retired_short_window = (
                                exp_win not in ("7d_weekly", "7d_gemini", "7d_claude")
                                and exp_obs is not None
                                and bool(exp_src)
                                and any(
                                    str(w.get("source_kind") or "") == exp_src
                                    and str(w.get("evidence_state") or "") == "stable"
                                    and (w_obs := parse_strict_iso_utc(w.get("observed_at"))) is not None
                                    and (w_obs - exp_obs).total_seconds() > 7 * 86400
                                    for w in windows
                                )
                            )
                            if is_retired_short_window:
                                continue
                            windows.append(
                                {
                                    "window_name": exp_win,
                                    "used_value": None,
                                    "limit_value": None,
                                    "remaining_value": None,
                                    "used_percent": None,
                                    "unit": "percent",
                                    "burn_rate_per_hour": None,
                                    "estimated_depletion_at": None,
                                    "resets_at": None,
                                    "source_kind": "unknown",
                                    "observed_at": format_utc(now_utc),
                                    "evidence_state": "unknown",
                                    "evidence_reason": "quota window expired",
                                    "extra": {"expired": True},
                                }
                            )
                            present_wins.add(exp_win)
                    for exp_win, exp_warn in sorted(expired_calibrations.items()):
                        if exp_win not in present_wins:
                            windows.append(
                                {
                                    "window_name": exp_win,
                                    "used_value": None,
                                    "limit_value": None,
                                    "remaining_value": None,
                                    "used_percent": None,
                                    "unit": "percent",
                                    "burn_rate_per_hour": None,
                                    "estimated_depletion_at": None,
                                    "resets_at": None,
                                    "source_kind": "unknown",
                                    "observed_at": format_utc(now_utc),
                                    "evidence_state": "unknown",
                                    "evidence_reason": "quota window expired",
                                    "probe_warning": exp_warn,
                                    "extra": {"expired": True},
                                }
                            )
                            present_wins.add(exp_win)

                    # Determine alert severity (only trigger warning/critical on active authoritative sources or budgets)
                    for w in windows:
                        if w['window_name'] in expired_calibrations:
                            w['probe_warning'] = expired_calibrations[w['window_name']]
                        elif w['window_name'] in expired_snapshots:
                            w.update(evidence_state='unknown', evidence_reason='quota window expired')
                    confidence = _quota_confidence(windows, now_utc)
                    severity = "ok"
                    for w in windows:
                        if w.get("source_kind") == "local_estimate":
                            continue
                        if w.get("source_kind") == "exact_credit_pool" and (w.get("extra") or {}).get("expired"):
                            continue
                        pct = w.get("used_percent")
                        if pct is not None:
                            if pct >= 90.0:
                                severity = "critical"
                            elif pct >= 80.0 and severity != "critical":
                                severity = "warning"
                        elif w.get("unit") in ("cny", "usd", "aud") and w.get("remaining_value") is not None:
                            rem = float(w["remaining_value"])
                            thresh_crit = 10.0 if w["unit"] == "cny" else (3.0 if w["unit"] == "aud" else 2.0)
                            thresh_warn = 30.0 if w["unit"] == "cny" else (8.0 if w["unit"] == "aud" else 5.0)
                            if rem <= thresh_crit:
                                severity = "critical"
                            elif rem <= thresh_warn and severity != "critical":
                                severity = "warning"

                    has_live_snapshot = any(
                        w.get("source_kind") in ("exact_api", "embedded_log", "cli_calibrated")
                        and w['confidence_tier'] != 'unknown' for w in windows
                    )
                    has_mq_window = any(w.get("window_name") == "monthly_quota" for w in windows)
                    effective_quota_source = acct["quota_source"]
                    if is_bailian_cli_acct and (has_live_snapshot or has_mq_window or bailian_fallback_warning is not None):
                        effective_quota_source = "bailian_token_plan_cli"
                    qmeta = get_quota_source_meta(effective_quota_source, acct["platform"])
                    pmeta = get_provider_meta(acct["platform"])
                    query_note = qmeta.get("note")
                    if acct["quota_source"] == "kimi_code_api" and has_live_snapshot:
                        query_note = "已实时拉取 Kimi Code 周额度与 5h 滚动窗口"
                    elif is_bailian_cli_acct and has_live_snapshot:
                        has_bl_warn = any(w.get("window_name") == "monthly_quota" and w.get("probe_warning") for w in windows)
                        query_note = (
                            "官方 CLI 最新探测异常，暂沿用上次未过期真值（待复测）"
                            if has_bl_warn
                            else "已通过官方 CLI (bl usage token-plan) 实时同步月度配额真值"
                        )
                    elif is_bailian_cli_acct and bailian_fallback_warning is not None:
                        query_note = str(bailian_fallback_warning.get("evidence_reason") or query_note)
                    result.append(
                        {
                            "account_id": aid,
                            "platform": acct["platform"],
                            "display_name": acct["display_name"],
                            "plan_type": acct["plan_type"],
                            "billing_mode": billing_mode,
                            "currency": currency,
                            "monthly_budget": monthly_budget,
                            "linked_agents": linked,
                            "quota_source": effective_quota_source,
                            "reachable": bool(qmeta.get("reachable", False)),
                            "query_kind": qmeta.get("kind"),
                            "query_via": qmeta.get("via"),
                            "query_note": query_note,
                            "has_live_snapshot": has_live_snapshot,
                            "tokens_24h": tok_24h,
                            "tokens_month": tok_month,
                            "cost_month_usd": round(cost_month_usd, 4),
                            "severity": severity,
                            "windows": windows,
                            **confidence,
                            "is_subscription": self.db._is_subscription_account(aid),
                            "monthly_fee": float(cfg_extra.get("monthly_fee") or 0.0),
                            "fee_currency": str(cfg_extra.get("fee_currency") or currency).upper(),
                            "fee_configured": cfg_extra.get("fee_configured", True),
                            "active_from": cfg_extra.get("active_from"),
                            "active_to": cfg_extra.get("active_to"),
                            "subscription_status": cfg_extra.get("subscription_status"),
                            "billing_note": cfg_extra.get("billing_note"),
                            "console_url": _safe_console_url(cfg_extra.get("console_url") or pmeta.get("console_url")),
                        }
                    )
                return result

        return self._cached_call(("quotas_summary",), _ver, _compute)

    def _compute_credit_ledger(self, conn) -> dict[str, Any]:
        """Compute chronological FEFO/FIFO promo-credit coverage via shared integer micro-USD billing kernel."""
        today_str = _today_local(self.db.timezone_name)
        known_accts = getattr(self, "_known_credit_accts", None)
        if known_accts is not None:
            ver_fast = (self.db.accounts_version_token(known_accts), today_str)
            with self._resp_lock:
                hit = self._resp_cache.get(("credit_ledger",))
                if hit is not None and hit[0] == ver_fast:
                    return hit[1]

        accounts = [dict(r) for r in conn.execute("SELECT * FROM accounts ORDER BY rowid ASC").fetchall()]
        credit_ids: set[str] = set()
        for acct in accounts:
            try:
                cfg = json.loads(acct.get("config_json") or "{}")
            except Exception:
                cfg = {}
            if isinstance(cfg.get("credit_grants"), list) and cfg["credit_grants"]:
                credit_ids.add(str(acct["account_id"]))

        self._known_credit_accts = credit_ids
        cur_ver = (self.db.accounts_version_token(credit_ids), today_str)

        ev_rows: list[dict[str, Any]] = []
        if credit_ids:
            ph = ",".join("?" for _ in credit_ids)
            ev_rows = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT event_id, account_id, agent_id, task_id, local_date, local_hour, total_tokens, cost_usd
                    FROM usage_events
                    WHERE account_id IN ({ph}) AND pricing_tier != 'subscription_equiv'
                    ORDER BY occurred_at ASC, event_id ASC
                    """,
                    sorted(credit_ids),
                ).fetchall()
            ]

        res_ledger = replay_promo_credit_ledger(accounts, ev_rows, today_str)
        if (self.db.accounts_version_token(credit_ids), today_str) == cur_ver:
            with self._resp_lock:
                self._resp_cache[("credit_ledger",)] = (cur_ver, res_ledger)
        return res_ledger

    def _compute_cost_analysis(
        self,
        conn,
        s_date: str,
        e_date: str,
        agent_filter: str | None = None,
        ledger: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, float]]:
        """Compute 3-tier + promo-credit Subscription vs API financial analysis and per-day fixed sub cost map."""
        today_str = _today_local(self.db.timezone_name)
        today_d = _parse_ymd(today_str)
        d1 = _parse_ymd(s_date) or today_d
        d2 = _parse_ymd(e_date) or d1
        span_days = max(1, (d2 - d1).days + 1)
        all_days = [d1 + timedelta(days=i) for i in range(span_days)]
        all_day_strs = [d.strftime("%Y-%m-%d") for d in all_days]
        pricing = self.db.pricing
        credit_ledger = ledger or self._compute_credit_ledger(conn)

        ag_sql, ag_params = _agent_clause(agent_filter)

        # Fetch usage split by subscription vs API from materialized daily_rollup
        split_row = conn.execute(
            f"""
            SELECT
                COALESCE(SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN cost_usd ELSE 0.0 END), 0.0) AS sub_shadow_usd,
                COALESCE(SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN cost_usd ELSE 0.0 END), 0.0) AS api_raw_usd,
                COALESCE(SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN total_tokens ELSE 0 END), 0) AS sub_tokens,
                COALESCE(SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN total_tokens ELSE 0 END), 0) AS api_raw_tokens,
                COALESCE(SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN req_count ELSE 0 END), 0) AS sub_requests,
                COALESCE(SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN req_count ELSE 0 END), 0) AS api_raw_requests
            FROM daily_rollup
            WHERE local_date BETWEEN ? AND ? {ag_sql}
            """,
            [s_date, e_date, *ag_params],
        ).fetchone()

        direct_sub_shadow_usd = float(split_row["sub_shadow_usd"] or 0.0)
        api_raw_usd = float(split_row["api_raw_usd"] or 0.0)
        sub_tokens = int(split_row["sub_tokens"] or 0)
        api_raw_tokens = int(split_row["api_raw_tokens"] or 0)
        sub_requests = int(split_row["sub_requests"] or 0)
        api_raw_requests = int(split_row["api_raw_requests"] or 0)

        # Sum promo-credit-covered API spend inside [s_date, e_date] matching agent_filter
        api_credit_covered_usd = 0.0
        credit_tokens = 0
        credit_requests = 0
        credit_full_requests = 0
        ag_norm = None if (not agent_filter or agent_filter == "all") else ("kimi" if agent_filter in ("kimi-work", "kimi-code", "kimi") else agent_filter)
        for (ds, ag), val in credit_ledger["credit_by_day_ag"].items():
            if s_date <= ds <= e_date and (ag_norm is None or ag == ag_norm):
                api_credit_covered_usd += val
                credit_tokens += credit_ledger["credit_tok_by_day_ag"].get((ds, ag), 0)
                credit_requests += credit_ledger["credit_req_by_day_ag"].get((ds, ag), 0)
                credit_full_requests += credit_ledger["credit_full_req_by_day_ag"].get((ds, ag), 0)

        api_actual_usd = max(0.0, api_raw_usd - api_credit_covered_usd)
        sub_shadow_usd = direct_sub_shadow_usd + api_credit_covered_usd
        api_tokens = max(0, api_raw_tokens - credit_tokens)
        api_requests = max(0, api_raw_requests - credit_full_requests)

        # Per-account period stats from materialized daily_rollup
        acct_period_rows = conn.execute(
            f"""
            SELECT account_id,
                   COALESCE(SUM(total_tokens), 0) AS tokens,
                   COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                   COALESCE(SUM(cache_savings_usd), 0.0) AS cache_savings_usd,
                   COALESCE(SUM(req_count), 0) AS requests
            FROM daily_rollup
            WHERE local_date BETWEEN ? AND ? {ag_sql}
            GROUP BY account_id
            """,
            [s_date, e_date, *ag_params],
        ).fetchall()
        acct_period = {str(r["account_id"]): r for r in acct_period_rows}

        # Historical per-account stats for renewal scenario forecasts from daily_rollup
        acct_alltime_rows = conn.execute(
            """
            SELECT account_id,
                   MIN(local_date) AS min_d,
                   MAX(local_date) AS max_d,
                   COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd,
                   COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM daily_rollup
            GROUP BY account_id
            """
        ).fetchall()
        earliest_map = {str(r["account_id"]): _parse_ymd(r["min_d"]) for r in acct_alltime_rows}
        alltime_map = {str(r["account_id"]): r for r in acct_alltime_rows}

        accounts = conn.execute("SELECT * FROM accounts ORDER BY rowid ASC").fetchall()

        daily_fixed_map: dict[str, float] = {ds: 0.0 for ds in all_day_strs}
        subscriptions: list[dict[str, Any]] = []
        decision_forecasts: list[dict[str, Any]] = []
        total_fixed_sub_usd = 0.0
        configured_shadow_usd = 0.0
        unconfigured_count = 0

        for acct in accounts:
            aid = str(acct["account_id"])
            if not self.db._is_subscription_account(aid):
                continue
            linked = json.loads(acct["linked_agents_json"] or "[]")
            # Respect agent filter when analyzing a specific agent
            if agent_filter and agent_filter != "all":
                if agent_filter == "kimi":
                    if not any(x in ("kimi-work", "kimi-code", "kimi") for x in linked):
                        continue
                elif agent_filter not in linked:
                    continue

            cfg_extra = json.loads(acct["config_json"] or "{}")
            monthly_fee = float(cfg_extra.get("monthly_fee") or 0.0)
            fee_currency = str(cfg_extra.get("fee_currency") or acct["currency"] or "USD").upper()
            fee_configured = bool(cfg_extra.get("fee_configured", monthly_fee > 0 or bool(cfg_extra.get("billing_periods"))))
            active_from = cfg_extra.get("active_from")
            active_to = cfg_extra.get("active_to")
            sub_status = cfg_extra.get("subscription_status") or ("cancelled" if active_to and active_to < today_str else "active")
            billing_note = cfg_extra.get("billing_note") or ""
            renewal_plan = cfg_extra.get("renewal_plan") if isinstance(cfg_extra.get("renewal_plan"), dict) else None
            earliest_d = earliest_map.get(aid)

            acct_fixed_usd = 0.0
            active_overlap_days = 0
            for day_d, ds in zip(all_days, all_day_strs):
                df = _daily_subscription_fixed_usd(cfg_extra, day_d, today_d, pricing, earliest_d)
                if df > 0:
                    acct_fixed_usd += df
                    active_overlap_days += 1
                    daily_fixed_map[ds] = round(daily_fixed_map[ds] + df, 6)

            pr = acct_period.get(aid)
            p_tokens = int(pr["tokens"] or 0) if pr else 0
            p_direct_shadow = float(pr["cost_usd"] or 0.0) if pr else 0.0
            if ag_norm is None:
                p_credit_covered = sum(credit_ledger["credit_by_sub_day"].get((aid, ds), 0.0) for ds in all_day_strs)
            else:
                p_credit_covered = sum(credit_ledger["credit_by_sub_day_ag"].get((aid, ds, ag_norm), 0.0) for ds in all_day_strs)
            p_shadow = p_direct_shadow + p_credit_covered
            p_savings = float(pr["cache_savings_usd"] or 0.0) if pr else 0.0
            p_reqs = int(pr["requests"] or 0) if pr else 0

            total_fixed_sub_usd += acct_fixed_usd
            if fee_configured:
                configured_shadow_usd += p_shadow
            else:
                unconfigured_count += 1

            roi_multiple = round(p_shadow / acct_fixed_usd, 2) if acct_fixed_usd > 0.01 else None
            net_savings = round(p_shadow - acct_fixed_usd, 4) if fee_configured else 0.0
            eff_per_1m = round((acct_fixed_usd / p_tokens) * 1_000_000.0, 4) if (p_tokens > 0 and acct_fixed_usd > 0) else None
            shadow_per_1m = round((p_shadow / p_tokens) * 1_000_000.0, 4) if p_tokens > 0 else None

            if not fee_configured:
                verdict = "unconfigured"
            elif acct_fixed_usd <= 0.001 and p_tokens == 0 and p_credit_covered <= 0.001:
                verdict = "inactive"
            elif roi_multiple is not None and roi_multiple >= 1.5:
                verdict = "worth_it"
            elif roi_multiple is not None and roi_multiple >= 0.8:
                verdict = "break_even"
            elif acct_fixed_usd > 0 and p_shadow < acct_fixed_usd * 0.8:
                verdict = "overpaying"
            else:
                verdict = "inactive"

            cur_mo_usd = pricing.to_usd(monthly_fee, fee_currency)
            subscriptions.append(
                {
                    "account_id": aid,
                    "display_name": acct["display_name"],
                    "platform": acct["platform"],
                    "linked_agents": linked,
                    "monthly_fee": monthly_fee,
                    "fee_currency": fee_currency,
                    "monthly_fee_usd": round(cur_mo_usd, 2),
                    "fee_configured": fee_configured,
                    "active_from": active_from,
                    "active_to": active_to,
                    "subscription_status": sub_status,
                    "billing_note": billing_note,
                    "console_url": _safe_console_url(cfg_extra.get("console_url")),
                    "renewal_plan": renewal_plan,
                    "billing_periods": cfg_extra.get("billing_periods") or [],
                    "active_overlap_days": active_overlap_days,
                    "period_fixed_usd": round(acct_fixed_usd, 4),
                    "period_direct_shadow_usd": round(p_direct_shadow, 4),
                    "period_credit_covered_usd": round(p_credit_covered, 4),
                    "period_shadow_usd": round(p_shadow, 4),
                    "period_cache_savings_usd": round(p_savings, 4),
                    "period_tokens": p_tokens,
                    "period_requests": p_reqs,
                    "net_savings_usd": net_savings,
                    "roi_multiple": roi_multiple,
                    "effective_per_1m_usd": eff_per_1m,
                    "shadow_per_1m_usd": shadow_per_1m,
                    "verdict": verdict,
                }
            )

            # Build quantitative renewal/downgrade forecast if renewal_plan is set
            if renewal_plan and cur_mo_usd > 0:
                tgt_fee = float(renewal_plan.get("target_monthly_fee") or 0.0)
                tgt_cur = str(renewal_plan.get("target_currency") or fee_currency).upper()
                tgt_mo_usd = pricing.to_usd(tgt_fee, tgt_cur)
                ar = alltime_map.get(aid)
                if ar and ar["min_d"] and ar["max_d"]:
                    ad1 = _parse_ymd(ar["min_d"]) or today_d
                    ad2 = max(_parse_ymd(ar["max_d"]) or today_d, today_d)
                    hist_months = max(1.0, ((ad2 - ad1).days + 1) / 30.4375)
                    hist_mo_shadow = float(ar["total_cost_usd"] or 0.0) / hist_months
                else:
                    hist_mo_shadow = 0.0
                decision_forecasts.append(
                    {
                        "id": f"renewal:{aid}",
                        "account_id": aid,
                        "title": f"{acct['display_name']} → {renewal_plan.get('target_label') or '套餐调整测算'}",
                        "switch_date": renewal_plan.get("switch_date"),
                        "current_monthly_usd": round(cur_mo_usd, 2),
                        "target_monthly_usd": round(tgt_mo_usd, 2),
                        "monthly_saving_usd": round(cur_mo_usd - tgt_mo_usd, 2),
                        "annual_saving_usd": round((cur_mo_usd - tgt_mo_usd) * 12.0, 2),
                        "hist_monthly_equiv_usd": round(hist_mo_shadow, 2),
                        "current_projected_roi": round(hist_mo_shadow / cur_mo_usd, 2) if cur_mo_usd > 0 else None,
                        "target_projected_roi": round(hist_mo_shadow / tgt_mo_usd, 2) if tgt_mo_usd > 0 else None,
                        "severity": "warning" if sub_status == "active" else "info",
                    }
                )

        # Add promo-credit expiry forecasts
        for pool in credit_ledger["pools"]:
            decision_forecasts.append(
                {
                    "id": f"credit:{pool['account_id']}",
                    "account_id": pool["account_id"],
                    "title": f"{pool['display_name']} 赠金额度测算",
                    "switch_date": pool["expires_at"],
                    "remaining_usd": pool["remaining_usd"],
                    "total_granted_usd": pool["total_granted_usd"],
                    "days_remaining": pool["days_remaining"],
                    "daily_burn_usd": pool["daily_burn_calendar_usd"],
                    "projected_overflow_usd": pool["projected_overflow_before_expiry_usd"],
                    "post_expiry_monthly_est_usd": pool["post_expiry_monthly_est_usd"],
                    "severity": "warning" if pool["days_remaining"] <= 25 or pool["projected_overflow_before_expiry_usd"] > 0 else "info",
                }
            )

        total_cash_usd = total_fixed_sub_usd + api_actual_usd
        all_api_equiv_usd = sub_shadow_usd + api_actual_usd
        net_sub_savings_usd = configured_shadow_usd - total_fixed_sub_usd
        overall_roi = round(configured_shadow_usd / total_fixed_sub_usd, 2) if total_fixed_sub_usd > 0.01 else None

        tot_tokens = sub_tokens + credit_tokens + api_tokens
        fixed_cash_pct = round(total_fixed_sub_usd / total_cash_usd * 100.0, 1) if total_cash_usd > 0 else 0.0
        api_cash_pct = round(api_actual_usd / total_cash_usd * 100.0, 1) if total_cash_usd > 0 else 0.0
        sub_tok_pct = round((sub_tokens + credit_tokens) / tot_tokens * 100.0, 1) if tot_tokens > 0 else 0.0
        credit_tok_pct = round(credit_tokens / tot_tokens * 100.0, 1) if tot_tokens > 0 else 0.0
        api_tok_pct = round(api_tokens / tot_tokens * 100.0, 1) if tot_tokens > 0 else 0.0

        sub_eff_per_1m = round((total_fixed_sub_usd / (sub_tokens + credit_tokens)) * 1_000_000.0, 4) if ((sub_tokens + credit_tokens) > 0 and total_fixed_sub_usd > 0) else None
        api_per_1m = round((api_actual_usd / api_tokens) * 1_000_000.0, 4) if api_tokens > 0 else None
        sub_shadow_per_1m = round((sub_shadow_usd / (sub_tokens + credit_tokens)) * 1_000_000.0, 4) if (sub_tokens + credit_tokens) > 0 else None

        analysis = {
            "fixed_subscription_usd": round(total_fixed_sub_usd, 4),
            "api_actual_usd": round(api_actual_usd, 4),
            "api_credit_covered_usd": round(api_credit_covered_usd, 4),
            "total_cash_usd": round(total_cash_usd, 4),
            "direct_subscription_shadow_usd": round(direct_sub_shadow_usd, 4),
            "subscription_shadow_usd": round(sub_shadow_usd, 4),
            "configured_subscription_shadow_usd": round(configured_shadow_usd, 4),
            "all_api_equiv_usd": round(all_api_equiv_usd, 4),
            "subscription_net_savings_usd": round(net_sub_savings_usd, 4),
            "overall_sub_roi_multiple": overall_roi,
            "unconfigured_subscriptions": unconfigured_count,
            "span_days": span_days,
            "exchange_rate_aud_per_usd": pricing.fx_aud,
            "cash_structure": {
                "fixed_pct": fixed_cash_pct,
                "api_pct": api_cash_pct,
            },
            "workload_structure": {
                "sub_tokens": sub_tokens,
                "credit_tokens": credit_tokens,
                "api_tokens": api_tokens,
                "sub_requests": sub_requests,
                "credit_requests": credit_requests,
                "api_requests": api_requests,
                "sub_token_pct": sub_tok_pct,
                "credit_token_pct": credit_tok_pct,
                "api_token_pct": api_tok_pct,
            },
            "unit_cost_per_1m": {
                "sub_effective_usd": sub_eff_per_1m,
                "api_actual_usd": api_per_1m,
                "sub_shadow_usd": sub_shadow_per_1m,
            },
            "subscriptions": subscriptions,
            "credit_pools": credit_ledger["pools"],
            "decision_forecasts": decision_forecasts,
        }
        return analysis, daily_fixed_map

    def get_overview(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        agent_filter: str | None = None,
        heatmap_days: int = 182,
    ) -> dict[str, Any]:
        s_date, e_date = self.resolve_range(start_date, end_date)
        today = _today_local(self.db.timezone_name)
        hm_days = max(28, min(371, int(heatmap_days or 182)))
        ag_key = str(agent_filter or "all")

        def _ver() -> tuple[Any, ...]:
            return (
                self.db.data_version,
                self.db.heartbeat_version,
                today,
                int(time.time() // 15),
            )

        def _compute() -> dict[str, Any]:
            now_utc = datetime.now(timezone.utc)
            ag_sql, ag_params = _agent_clause(agent_filter)

            with self.db.read_conn() as conn:
                # 0. All-time metadata (fast rollup query + cached)
                all_meta_tok = self._cache_token()
                all_time_meta = self._cache_get("all_time_meta", all_meta_tok)
                if all_time_meta is None:
                    all_row = conn.execute(
                        """
                        SELECT MIN(local_date) AS earliest_date,
                               COALESCE(SUM(total_tokens), 0) AS total_tokens,
                               COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd,
                               COALESCE(SUM(req_count), 0) AS requests,
                               COUNT(DISTINCT local_date) AS active_days
                        FROM daily_rollup
                        """
                    ).fetchone()
                    all_tasks_row = conn.execute("SELECT COUNT(DISTINCT task_id) AS tasks FROM task_daily_rollup").fetchone()
                    all_time_meta = self._cache_set(
                        "all_time_meta",
                        {
                            "earliest_date": str(all_row["earliest_date"]) if (all_row and all_row["earliest_date"]) else today,
                            "total_tokens": int(all_row["total_tokens"] or 0),
                            "total_cost_usd": round(float(all_row["total_cost_usd"] or 0.0), 4),
                            "requests": int(all_row["requests"] or 0),
                            "tasks": int(all_tasks_row["tasks"] or 0) if all_tasks_row else 0,
                            "active_days": int(all_row["active_days"] or 0),
                        },
                        expected_token=all_meta_tok,
                    )

                activity = conn.execute(f'''SELECT {_ACTIVITY_SQL}, SUM(task_active_sum_ms) AS task_sum
                    FROM global_activity_daily WHERE local_date BETWEEN ? AND ?''', (s_date, e_date)).fetchone()
                # 1. KPI summary for selected date range from daily_rollup
                kpi_row = conn.execute(
                    f"""
                    SELECT
                        COALESCE(SUM(req_count), 0) AS req_count,
                        COALESCE(SUM(err_count), 0) AS err_count,
                        COALESCE(SUM(input_uncached), 0) AS input_uncached,
                        COALESCE(SUM(cache_read), 0) AS cache_read,
                        COALESCE(SUM(cache_write), 0) AS cache_write,
                        COALESCE(SUM(output_total), 0) AS output_total,
                        COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                        COALESCE(SUM(total_tokens), 0) AS total_tokens,
                        COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd,
                        COALESCE(SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN cost_usd ELSE 0.0 END), 0.0) AS sub_equiv_usd,
                        COALESCE(SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN cost_usd ELSE 0.0 END), 0.0) AS api_cost_usd,
                        COALESCE(SUM(cache_savings_usd), 0.0) AS cache_savings_usd,
                        COALESCE(SUM(CASE WHEN call_category = 'conversation' THEN total_tokens ELSE 0 END), 0) AS conv_tokens,
                        COALESCE(SUM(CASE WHEN call_category != 'conversation' THEN total_tokens ELSE 0 END), 0) AS overhead_tokens,
                        SUM(cost_usd) AS all_usd, SUM(req_count) AS reqs,
                        SUM(CASE WHEN cost_source='source_reported' THEN cost_usd END) AS reported_usd,
                        SUM(CASE WHEN cost_source='source_reported' THEN req_count END) AS reported_n,
                        SUM(CASE WHEN cost_source='default_fallback' THEN cost_usd END) AS fallback_usd,
                        SUM(CASE WHEN cost_source='default_fallback' THEN total_tokens END) AS fallback_tok,
                        SUM(CASE WHEN cost_source='default_fallback' THEN req_count END) AS fallback_n,
                        MAX(last_occurred_at) AS latest_event_at
                    FROM daily_rollup
                    WHERE local_date BETWEEN ? AND ? {ag_sql}
                    """,
                    [s_date, e_date, *ag_params],
                ).fetchone()

                in_u = int(kpi_row["input_uncached"] or 0)
                cr = int(kpi_row["cache_read"] or 0)
                cw = int(kpi_row["cache_write"] or 0)
                out_t = int(kpi_row["output_total"] or 0)
                reas = int(kpi_row["reasoning_tokens"] or 0)
                tot = int(kpi_row["total_tokens"] or 0)
                overhead_tok = int(kpi_row["overhead_tokens"] or 0)

                overhead_rows = conn.execute(
                    f"""
                    SELECT call_category,
                           COALESCE(SUM(total_tokens), 0) AS tokens,
                           COALESCE(SUM(req_count), 0) AS reqs,
                           COALESCE(SUM(cost_usd), 0.0) AS cost
                    FROM daily_rollup
                    WHERE local_date BETWEEN ? AND ? {ag_sql}
                    GROUP BY call_category
                    """,
                    [s_date, e_date, *ag_params],
                ).fetchall()
                overhead_breakdown = {
                    str(r["call_category"]): {
                        "tokens": int(r["tokens"] or 0),
                        "requests": int(r["reqs"] or 0),
                        "cost_usd": round(float(r["cost"] or 0.0), 4),
                    }
                    for r in overhead_rows
                }

                # 2. Agent cards (batched rollup queries replace 10+ full-table scans)
                installed_map = detect_installed_agents()
                all_agents = conn.execute("SELECT * FROM agents ORDER BY agent_id").fetchall()
                hist_counts = {
                    str(r["agent_id"]): int(r["cnt"] or 0)
                    for r in conn.execute("SELECT agent_id, SUM(req_count) AS cnt FROM daily_rollup GROUP BY agent_id").fetchall()
                }
                known_primary_ids = {aid for _, _, ids in PRIMARY_CARD_GROUPS for aid in ids}
                card_specs = list(PRIMARY_CARD_GROUPS)
                for a in all_agents:
                    aid = str(a["agent_id"])
                    if aid not in known_primary_ids:
                        card_specs.append((aid, str(a["display_name"]), [aid]))

                p_by_card: dict[str, Any] = {}
                for pr in conn.execute(
                    """
                    SELECT
                        CASE WHEN agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE agent_id END AS card_id,
                        COALESCE(SUM(total_tokens), 0) AS period_tokens,
                        COALESCE(SUM(input_uncached), 0) AS input_uncached,
                        COALESCE(SUM(cache_read), 0) AS cache_read,
                        COALESCE(SUM(cache_write), 0) AS cache_write,
                        COALESCE(SUM(output_total), 0) AS output_total,
                        COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                        COALESCE(SUM(cost_usd), 0.0) AS period_cost_usd,
                        COALESCE(SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN cost_usd ELSE 0.0 END), 0.0) AS period_api_cost_usd,
                        COALESCE(SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN cost_usd ELSE 0.0 END), 0.0) AS period_sub_equiv_usd,
                        COALESCE(SUM(req_count), 0) AS period_requests,
                        MAX(last_occurred_at) AS last_event_at
                    FROM daily_rollup
                    WHERE local_date BETWEEN ? AND ?
                    GROUP BY card_id
                    """,
                    (s_date, e_date),
                ).fetchall():
                    p_by_card[str(pr["card_id"])] = pr

                t_by_card: dict[str, Any] = {}
                for tr in conn.execute(
                    """
                    SELECT
                        CASE WHEN agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE agent_id END AS card_id,
                        COALESCE(SUM(total_tokens), 0) AS today_tokens,
                        COALESCE(SUM(cost_usd), 0.0) AS today_cost_usd
                    FROM daily_rollup
                    WHERE local_date = ?
                    GROUP BY card_id
                    """,
                    (today,),
                ).fetchall():
                    t_by_card[str(tr["card_id"])] = tr

                ptasks_by_card: dict[str, int] = {}
                for ptr in conn.execute(
                    """
                    SELECT
                        CASE WHEN agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE agent_id END AS card_id,
                        COUNT(DISTINCT task_id) AS period_tasks
                    FROM task_daily_rollup
                    WHERE local_date BETWEEN ? AND ?
                    GROUP BY card_id
                    """,
                    (s_date, e_date),
                ).fetchall():
                    ptasks_by_card[str(ptr["card_id"])] = int(ptr["period_tasks"] or 0)

                # Fetch top 12 recent tasks per card and batch-enrich all task_ids in 2 queries
                top_tasks_by_card: dict[str, list[Any]] = {}
                all_top_tids: list[str] = []
                for card_id, _display_name, member_ids in card_specs:
                    placeholders = ",".join("?" for _ in member_ids)
                    tlist = conn.execute(
                        f"""
                        SELECT *
                        FROM tasks
                        WHERE agent_id IN ({placeholders})
                        ORDER BY last_active_at DESC
                        LIMIT 12
                        """,
                        member_ids,
                    ).fetchall()
                    top_tasks_by_card[card_id] = tlist
                    all_top_tids.extend(str(r["task_id"]) for r in tlist)

                agg_by_tid: dict[str, Any] = {}
                last_by_tid: dict[str, Any] = {}
                if all_top_tids:
                    uniq_tids = list(dict.fromkeys(all_top_tids))
                    t_ph = ",".join("?" for _ in uniq_tids)
                    for ur in conn.execute(
                        f"""
                        SELECT task_id,
                               SUM(total_tokens) AS task_tokens,
                               SUM(cost_usd) AS task_cost,
                               SUM(req_count) AS req_count
                        FROM task_daily_rollup
                        WHERE task_id IN ({t_ph})
                        GROUP BY task_id
                        """,
                        uniq_tids,
                    ).fetchall():
                        agg_by_tid[str(ur["task_id"])] = ur
                    for lr in conn.execute(
                        f"""
                        SELECT e.task_id, e.model_canonical, e.thinking_effort, e.context_tokens, e.context_window
                        FROM usage_events e
                        INNER JOIN (
                            SELECT task_id, MAX(occurred_at) AS max_at
                            FROM usage_events
                            WHERE task_id IN ({t_ph})
                            GROUP BY task_id
                        ) m ON e.task_id = m.task_id AND e.occurred_at = m.max_at
                        """,
                        uniq_tids,
                    ).fetchall():
                        last_by_tid[str(lr["task_id"])] = lr

                agent_cards: list[dict[str, Any]] = []
                running_agents_total = 0
                running_tasks_total = 0

                for card_id, display_name, member_ids in card_specs:
                    p_row = p_by_card.get(card_id)
                    t_row = t_by_card.get(card_id)
                    top_tasks = top_tasks_by_card.get(card_id, [])

                    active_tasks: list[dict[str, Any]] = []
                    latest_task: dict[str, Any] | None = None
                    for rt in top_tasks:
                        rt_id = str(rt["task_id"])
                        u_agg = agg_by_tid.get(rt_id)
                        u_last = last_by_tid.get(rt_id)
                        eff_status = self._effective_status(rt["status"], rt["last_active_at"], now_utc)
                        ctx_tok = int((u_last["context_tokens"] if u_last else 0) or 0)
                        ctx_win = int((u_last["context_window"] if u_last else 0) or 0) or None
                        item = {
                            "task_id": rt["task_id"],
                            "agent_id": rt["agent_id"],
                            "sub_agent_id": rt["sub_agent_id"],
                            "sub_agent_name": rt["sub_agent_name"],
                            "trigger_source": rt["trigger_source"],
                            "title": rt["title"] or rt["task_id"].split(":", 1)[-1][:28],
                            "status": eff_status,
                            "model": (u_last["model_canonical"] if u_last else None) or rt["active_model"] or "—",
                            "thinking_effort": u_last["thinking_effort"] if u_last else None,
                            "task_tokens": int((u_agg["task_tokens"] if u_agg else 0) or 0),
                            "task_cost_usd": round(float((u_agg["task_cost"] if u_agg else 0.0) or 0.0), 4),
                            "context_tokens": ctx_tok,
                            "context_window": ctx_win,
                            "context_fill_pct": round(min(100.0, ctx_tok / ctx_win * 100.0), 1) if ctx_win else None,
                            "last_active_at": rt["last_active_at"],
                        }
                        if latest_task is None:
                            latest_task = item
                        if eff_status == "running":
                            active_tasks.append(item)

                    card_status = "running" if active_tasks else "idle"
                    if card_status == "running":
                        running_agents_total += 1
                        running_tasks_total += len(active_tasks)

                    # Distinct active roles for Hanako card from daily_rollup
                    sub_roles = []
                    if card_id == "hanako":
                        role_rows = conn.execute(
                            """
                            SELECT COALESCE(NULLIF(sub_agent_key, ''), 'Hanako') AS role_name,
                                   model_canonical,
                                   SUM(total_tokens) AS tokens,
                                   MAX(last_occurred_at) AS last_at
                            FROM daily_rollup
                            WHERE agent_id = 'hanako' AND local_date BETWEEN ? AND ?
                            GROUP BY role_name, model_canonical
                            """,
                            (s_date, e_date),
                        ).fetchall()
                        role_agg: dict[str, dict[str, Any]] = {}
                        for r in role_rows:
                            rn = str(r["role_name"])
                            tok_v = int(r["tokens"] or 0)
                            lat = str(r["last_at"] or "")
                            slot = role_agg.get(rn)
                            if slot is None:
                                role_agg[rn] = {"name": rn, "tokens": tok_v, "last_model": r["model_canonical"], "last_at": lat}
                            else:
                                slot["tokens"] += tok_v
                                if lat > slot["last_at"]:
                                    slot["last_at"] = lat
                                    slot["last_model"] = r["model_canonical"]
                        sub_roles = sorted(role_agg.values(), key=lambda x: x["tokens"], reverse=True)[:5]

                    # Model pool breakdown for Antigravity from daily_rollup
                    model_pools = []
                    if card_id == "antigravity":
                        mp_rows = conn.execute(
                            """
                            SELECT
                                CASE
                                    WHEN LOWER(model_canonical) LIKE 'claude%'
                                      OR LOWER(model_canonical) LIKE 'gpt%'
                                      OR LOWER(model_canonical) LIKE 'o1%'
                                      OR LOWER(model_canonical) LIKE 'o3%'
                                      OR LOWER(model_canonical) LIKE 'o4%'
                                      OR LOWER(model_canonical) LIKE 'codex%'
                                    THEN '第三方(Claude/GPT)'
                                    WHEN LOWER(model_canonical) LIKE 'gemini%'
                                    THEN 'Gemini'
                                    ELSE '其他'
                                END AS pool,
                                COALESCE(SUM(total_tokens), 0) AS tokens,
                                COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                                COALESCE(SUM(req_count), 0) AS requests
                            FROM daily_rollup
                            WHERE agent_id = 'antigravity' AND local_date BETWEEN ? AND ?
                            GROUP BY pool
                            ORDER BY tokens DESC
                            """,
                            (s_date, e_date),
                        ).fetchall()
                        mp_tot = sum(int(r["tokens"] or 0) for r in mp_rows) or 1
                        model_pools = [
                            {
                                "pool": str(r["pool"]),
                                "tokens": int(r["tokens"] or 0),
                                "share_pct": round(int(r["tokens"] or 0) / mp_tot * 100.0, 1),
                                "cost_usd": round(float(r["cost_usd"] or 0.0), 4),
                                "requests": int(r["requests"] or 0),
                            }
                            for r in mp_rows
                            if int(r["tokens"] or 0) > 0
                        ]

                    primary_task = active_tasks[0] if active_tasks else latest_task
                    p_api = float(p_row["period_api_cost_usd"] or 0.0) if p_row else 0.0
                    p_sub = float(p_row["period_sub_equiv_usd"] or 0.0) if p_row else 0.0
                    if p_api > 0 and p_sub > 0:
                        b_type = "mixed"
                    elif p_sub > 0 or card_id in ("codex", "antigravity", "kimi", "claude"):
                        b_type = "subscription"
                    else:
                        b_type = "api"
                    p_in_u = int(p_row["input_uncached"] or 0) if p_row else 0
                    p_cr = int(p_row["cache_read"] or 0) if p_row else 0
                    p_last_ev = (p_row["last_event_at"] or None) if p_row else None
                    has_hist = sum(hist_counts.get(mid, 0) for mid in member_ids) > 0
                    is_installed = bool(installed_map.get(card_id, False) or any(installed_map.get(mid, False) for mid in member_ids))
                    agent_cards.append(
                        {
                            "agent_id": card_id,
                            "display_name": display_name,
                            "member_agent_ids": member_ids,
                            "installed": is_installed,
                            "has_history": has_hist,
                            "status": card_status,
                            "running_task_count": len(active_tasks),
                            "active_tasks": active_tasks[:3],
                            "current_task": primary_task,
                            "today_tokens": int(t_row["today_tokens"] or 0) if t_row else 0,
                            "today_cost_usd": round(float(t_row["today_cost_usd"] or 0.0), 4) if t_row else 0.0,
                            "period_tokens": int(p_row["period_tokens"] or 0) if p_row else 0,
                            "period_cost_usd": round(float(p_row["period_cost_usd"] or 0.0), 4) if p_row else 0.0,
                            "period_api_cost_usd": round(p_api, 4),
                            "period_sub_equiv_usd": round(p_sub, 4),
                            "billing_type": b_type,
                            "period_requests": int(p_row["period_requests"] or 0) if p_row else 0,
                            "period_tasks": ptasks_by_card.get(card_id, 0),
                            "cache_hit_rate": _safe_cache_rate(p_in_u, p_cr),
                            "token_buckets": {
                                "input_uncached": p_in_u,
                                "cache_read": p_cr,
                                "cache_write": int(p_row["cache_write"] or 0) if p_row else 0,
                                "output_total": int(p_row["output_total"] or 0) if p_row else 0,
                                "reasoning_tokens": int(p_row["reasoning_tokens"] or 0) if p_row else 0,
                            },
                            "sparkline": [],
                            "last_updated_at": p_last_ev or (primary_task["last_active_at"] if primary_task else None),
                            "sub_roles": sub_roles,
                            "model_pools": model_pools,
                        }
                    )

                # Compute 3-tier + promo-credit cost analysis & per-day fixed subscription amortization
                credit_ledger = self._compute_credit_ledger(conn)
                cost_analysis, daily_fixed_map = self._compute_cost_analysis(
                    conn, s_date, e_date, agent_filter=agent_filter, ledger=credit_ledger
                )
                # Adjust agent cards for promo-credit-covered API spend (not out-of-pocket cash API)
                for card in agent_cards:
                    cid = str(card["agent_id"])
                    c_cov = sum(
                        val
                        for (ds, ag), val in credit_ledger["credit_by_day_ag"].items()
                        if s_date <= ds <= e_date and ag == cid
                    )
                    card["period_credit_covered_usd"] = round(c_cov, 4)
                    if c_cov > 1e-9:
                        card["period_api_cost_usd"] = round(max(0.0, card["period_api_cost_usd"] - c_cov), 4)
                        card["period_sub_equiv_usd"] = round(card["period_sub_equiv_usd"] + c_cov, 4)
                        card["billing_type"] = (
                            "mixed"
                            if (card["period_api_cost_usd"] > 0 and card["period_sub_equiv_usd"] > 0)
                            else ("subscription" if card["period_sub_equiv_usd"] > 0 else "api")
                        )

                # 3. Dynamic granularity timeseries (hourly on 1-day usage_events; daily/weekly on daily_rollup)
                d1 = _parse_ymd(s_date) or date.today()
                d2 = _parse_ymd(e_date) or d1
                span_days = (d2 - d1).days + 1
                if span_days == 1:
                    granularity = "hourly"
                    buckets = [f"{h:02d}:00" for h in range(24)]
                    ts_rows = conn.execute(
                        f"""
                        SELECT printf('%02d:00', local_hour) AS bucket,
                               CASE WHEN agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE agent_id END AS ag_group,
                               model_canonical, call_category,
                               SUM(input_uncached) AS in_u, SUM(cache_read) AS cr, SUM(cache_write) AS cw,
                               SUM(output_total) AS out_t, SUM(reasoning_tokens) AS reas,
                               SUM(total_tokens) AS tot, SUM(cost_usd) AS cost,
                               SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS api_cost,
                               SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS sub_shadow,
                               COUNT(*) AS reqs
                        FROM usage_events
                        WHERE local_date = ? {ag_sql}
                        GROUP BY bucket, ag_group, model_canonical, call_category
                        """,
                        [s_date, *ag_params],
                    ).fetchall()
                elif span_days <= 75:
                    granularity = "daily"
                    buckets = [(d1 + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(span_days)]
                    ts_rows = conn.execute(
                        f"""
                        SELECT local_date AS bucket,
                               CASE WHEN agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE agent_id END AS ag_group,
                               model_canonical, call_category,
                               SUM(input_uncached) AS in_u, SUM(cache_read) AS cr, SUM(cache_write) AS cw,
                               SUM(output_total) AS out_t, SUM(reasoning_tokens) AS reas,
                               SUM(total_tokens) AS tot, SUM(cost_usd) AS cost,
                               SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS api_cost,
                               SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS sub_shadow,
                               SUM(req_count) AS reqs
                        FROM daily_rollup
                        WHERE local_date BETWEEN ? AND ? {ag_sql}
                        GROUP BY bucket, ag_group, model_canonical, call_category
                        """,
                        [s_date, e_date, *ag_params],
                    ).fetchall()
                else:
                    granularity = "weekly"
                    first_monday = d1 - timedelta(days=d1.weekday())
                    buckets = []
                    cur_d = first_monday
                    while cur_d <= d2:
                        buckets.append(cur_d.strftime("%Y-%m-%d"))
                        cur_d += timedelta(days=7)
                    raw_daily = conn.execute(
                        f"""
                        SELECT local_date,
                               CASE WHEN agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE agent_id END AS ag_group,
                               model_canonical, call_category,
                               SUM(input_uncached) AS in_u, SUM(cache_read) AS cr, SUM(cache_write) AS cw,
                               SUM(output_total) AS out_t, SUM(reasoning_tokens) AS reas,
                               SUM(total_tokens) AS tot, SUM(cost_usd) AS cost,
                               SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS api_cost,
                               SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS sub_shadow,
                               SUM(req_count) AS reqs
                        FROM daily_rollup
                        WHERE local_date BETWEEN ? AND ? {ag_sql}
                        GROUP BY local_date, ag_group, model_canonical, call_category
                        """,
                        [s_date, e_date, *ag_params],
                    ).fetchall()
                    ts_rows = []
                    for rr in raw_daily:
                        ld = _parse_ymd(str(rr["local_date"])) or d1
                        wk = (ld - timedelta(days=ld.weekday())).strftime("%Y-%m-%d")
                        d_dict = dict(rr)
                        d_dict["bucket"] = wk
                        ts_rows.append(d_dict)

                ts_by_agent: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
                ts_by_model: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
                ts_by_bucket_tokens: dict[str, dict[str, int]] = {
                    b: {"input_uncached": 0, "cache_read": 0, "cache_write": 0, "output_total": 0, "reasoning_tokens": 0, "total_tokens": 0, "conversation": 0, "overhead": 0}
                    for b in buckets
                }
                ts_cost_by_bucket: dict[str, float] = {b: 0.0 for b in buckets}
                ts_api_by_bucket: dict[str, float] = {b: 0.0 for b in buckets}
                ts_credit_by_bucket: dict[str, float] = {b: 0.0 for b in buckets}
                ts_shadow_by_bucket: dict[str, float] = {b: 0.0 for b in buckets}
                ts_fixed_by_bucket: dict[str, float] = {b: 0.0 for b in buckets}

                if granularity == "hourly":
                    day_fixed = daily_fixed_map.get(s_date, 0.0)
                    per_hr = day_fixed / 24.0
                    for b in buckets:
                        ts_fixed_by_bucket[b] = round(per_hr, 4)
                elif granularity == "daily":
                    for b in buckets:
                        ts_fixed_by_bucket[b] = round(daily_fixed_map.get(b, 0.0), 4)
                else:
                    for ds, fv in daily_fixed_map.items():
                        ld = _parse_ymd(ds)
                        if not ld:
                            continue
                        wk = (ld - timedelta(days=ld.weekday())).strftime("%Y-%m-%d")
                        if wk in ts_fixed_by_bucket:
                            ts_fixed_by_bucket[wk] = round(ts_fixed_by_bucket[wk] + fv, 4)

                ag_norm_ts = None if (not agent_filter or agent_filter == "all") else ("kimi" if agent_filter in ("kimi-work", "kimi-code", "kimi") else agent_filter)
                if granularity == "hourly":
                    for (ds, hr, ag), val in credit_ledger["credit_by_date_hour_ag"].items():
                        if ds == s_date and (ag_norm_ts is None or ag == ag_norm_ts):
                            hb = f"{hr:02d}:00"
                            if hb in ts_credit_by_bucket:
                                ts_credit_by_bucket[hb] = round(ts_credit_by_bucket[hb] + val, 4)
                elif granularity == "daily":
                    for (ds, ag), val in credit_ledger["credit_by_day_ag"].items():
                        if s_date <= ds <= e_date and (ag_norm_ts is None or ag == ag_norm_ts) and ds in ts_credit_by_bucket:
                            ts_credit_by_bucket[ds] = round(ts_credit_by_bucket[ds] + val, 4)
                else:
                    for (ds, ag), val in credit_ledger["credit_by_day_ag"].items():
                        if s_date <= ds <= e_date and (ag_norm_ts is None or ag == ag_norm_ts):
                            ld = _parse_ymd(ds)
                            if not ld:
                                continue
                            wk = (ld - timedelta(days=ld.weekday())).strftime("%Y-%m-%d")
                            if wk in ts_credit_by_bucket:
                                ts_credit_by_bucket[wk] = round(ts_credit_by_bucket[wk] + val, 4)

                for r in ts_rows:
                    b = str(r["bucket"])
                    if b not in ts_by_bucket_tokens:
                        continue
                    tot_v = int(r["tot"] or 0)
                    ts_by_agent[str(r["ag_group"])][b] += tot_v
                    ts_by_model[str(r["model_canonical"])][b] += tot_v
                    tb = ts_by_bucket_tokens[b]
                    tb["input_uncached"] += int(r["in_u"] or 0)
                    tb["cache_read"] += int(r["cr"] or 0)
                    tb["cache_write"] += int(r["cw"] or 0)
                    tb["output_total"] += int(r["out_t"] or 0)
                    tb["reasoning_tokens"] += int(r["reas"] or 0)
                    tb["total_tokens"] += tot_v
                    if r["call_category"] == "conversation":
                        tb["conversation"] += tot_v
                    else:
                        tb["overhead"] += tot_v
                    ts_cost_by_bucket[b] = round(ts_cost_by_bucket[b] + float(r["cost"] or 0.0), 4)
                    ts_api_by_bucket[b] = round(ts_api_by_bucket[b] + float(r["api_cost"] or 0.0), 4)
                    ts_shadow_by_bucket[b] = round(ts_shadow_by_bucket[b] + float(r["sub_shadow"] or 0.0), 4)

                for b in buckets:
                    cc = ts_credit_by_bucket[b]
                    if cc > 0:
                        ts_api_by_bucket[b] = round(max(0.0, ts_api_by_bucket[b] - cc), 4)
                        ts_shadow_by_bucket[b] = round(ts_shadow_by_bucket[b] + cc, 4)

                top_models = sorted(
                    ts_by_model.keys(), key=lambda m: sum(ts_by_model[m].values()), reverse=True
                )[:6]

                cum_tokens = []
                running_sum = 0
                for b in buckets:
                    running_sum += ts_by_bucket_tokens[b]["total_tokens"]
                    cum_tokens.append(running_sum)

                for card in agent_cards:
                    ag_series = [ts_by_agent[card["agent_id"]].get(b, 0) for b in buckets]
                    card["sparkline"] = ag_series[-16:]

                timeseries = {
                    "granularity": granularity,
                    "buckets": buckets,
                    "by_agent": {ag: [ts_by_agent[ag].get(b, 0) for b in buckets] for ag in sorted(ts_by_agent.keys())},
                    "by_model": {m: [ts_by_model[m].get(b, 0) for b in buckets] for m in top_models},
                    "by_token_bucket": {
                        k: [ts_by_bucket_tokens[b][k] for b in buckets]
                        for k in ("input_uncached", "cache_read", "cache_write", "output_total", "conversation", "overhead")
                    },
                    "total_tokens": [ts_by_bucket_tokens[b]["total_tokens"] for b in buckets],
                    "cumulative_tokens": cum_tokens,
                    "cost_usd": [ts_cost_by_bucket[b] for b in buckets],
                    "fixed_sub_cost_usd": [ts_fixed_by_bucket[b] for b in buckets],
                    "api_cost_usd": [ts_api_by_bucket[b] for b in buckets],
                    "credit_covered_usd": [ts_credit_by_bucket[b] for b in buckets],
                    "cash_cost_usd": [round(ts_fixed_by_bucket[b] + ts_api_by_bucket[b], 4) for b in buckets],
                    "sub_shadow_usd": [ts_shadow_by_bucket[b] for b in buckets],
                    "all_api_equiv_usd": [round(ts_shadow_by_bucket[b] + ts_api_by_bucket[b], 4) for b in buckets],
                }

                # 4. Top models quick summary from daily_rollup + task_daily_rollup
                top_model_rows = conn.execute(
                    f"""
                    SELECT model_canonical,
                           SUM(total_tokens) AS total_tokens,
                           SUM(input_uncached) AS input_uncached,
                           SUM(cache_read) AS cache_read,
                           SUM(output_total) AS output_total,
                           SUM(cost_usd) AS cost_usd,
                           SUM(req_count) AS requests
                    FROM daily_rollup
                    WHERE local_date BETWEEN ? AND ? {ag_sql}
                    GROUP BY model_canonical
                    ORDER BY total_tokens DESC
                    LIMIT 10
                    """,
                    [s_date, e_date, *ag_params],
                ).fetchall()
                top_m_names = [str(r["model_canonical"]) for r in top_model_rows]
                top_m_tasks: dict[str, int] = {}
                if top_m_names:
                    m_ph = ",".join("?" for _ in top_m_names)
                    for mr in conn.execute(
                        f"""
                        SELECT model_canonical, COUNT(DISTINCT task_id) AS tasks
                        FROM task_daily_rollup
                        WHERE local_date BETWEEN ? AND ? {ag_sql} AND model_canonical IN ({m_ph})
                        GROUP BY model_canonical
                        """,
                        [s_date, e_date, *ag_params, *top_m_names],
                    ).fetchall():
                        top_m_tasks[str(mr["model_canonical"])] = int(mr["tasks"] or 0)
                top_models_list = [
                    {
                        "model": r["model_canonical"],
                        "total_tokens": int(r["total_tokens"] or 0),
                        "cache_hit_rate": _safe_cache_rate(int(r["input_uncached"] or 0), int(r["cache_read"] or 0)),
                        "cost_usd": round(float(r["cost_usd"] or 0.0), 4),
                        "requests": int(r["requests"] or 0),
                        "tasks": top_m_tasks.get(str(r["model_canonical"]), 0),
                    }
                    for r in top_model_rows
                ]

                # 5. GitHub-style activity heatmap from daily_rollup
                hm_end = datetime.now(get_zone(self.db.timezone_name)).date()
                hm_start = hm_end - timedelta(days=hm_days - 1)
                hm_rows = conn.execute(
                    f"""
                    SELECT local_date,
                           SUM(total_tokens) AS tokens,
                           SUM(cost_usd) AS cost_usd,
                           SUM(req_count) AS requests
                    FROM daily_rollup
                    WHERE local_date BETWEEN ? AND ? {ag_sql}
                    GROUP BY local_date
                    """,
                    [hm_start.strftime("%Y-%m-%d"), hm_end.strftime("%Y-%m-%d"), *ag_params],
                ).fetchall()
                hm_map = {str(r["local_date"]): r for r in hm_rows}
                nonzero_toks = sorted(int(r["tokens"] or 0) for r in hm_rows if int(r["tokens"] or 0) > 0)
                q1 = nonzero_toks[len(nonzero_toks) // 4] if nonzero_toks else 1
                q2 = nonzero_toks[len(nonzero_toks) // 2] if nonzero_toks else 2
                q3 = nonzero_toks[(len(nonzero_toks) * 3) // 4] if nonzero_toks else 3

                heatmap: list[dict[str, Any]] = []
                for i in range(hm_days):
                    day_str = (hm_start + timedelta(days=i)).strftime("%Y-%m-%d")
                    r = hm_map.get(day_str)
                    tok_v = int(r["tokens"] or 0) if r else 0
                    lvl = 0
                    if tok_v > 0:
                        lvl = 1 if tok_v <= q1 else (2 if tok_v <= q2 else (3 if tok_v <= q3 else 4))
                    heatmap.append(
                        {
                            "date": day_str,
                            "total_tokens": tok_v,
                            "cost_usd": round(float(r["cost_usd"] or 0.0), 4) if r else 0.0,
                            "requests": int(r["requests"] or 0) if r else 0,
                            "level": lvl,
                        }
                    )

                # 6. Collector heartbeats & freshness
                hb_rows = conn.execute("SELECT * FROM collector_heartbeats ORDER BY adapter_id ASC").fetchall()
                heartbeats = []
                latest_sync = None
                for hb in hb_rows:
                    ls = hb["last_sync_at"]
                    if ls and (latest_sync is None or ls > latest_sync):
                        latest_sync = ls
                    age_sec = max(0, int((now_utc - parse_iso_utc(ls)).total_seconds())) if ls else None
                    heartbeats.append(
                        {
                            "adapter_id": hb["adapter_id"],
                            "status": hb["status"],
                            "last_sync_at": ls,
                            "age_seconds": age_sec,
                            "events_ingested": int(hb["events_ingested"] or 0),
                            "error_message": hb["error_message"],
                        }
                    )

                quotas = self.get_quotas_summary(conn, credit_ledger=credit_ledger)
                ext_tok = self._cache_token()
                extremes = self._cache_get("streaks_extremes", ext_tok)
                if extremes is None:
                    extremes = self._cache_set("streaks_extremes", self._compute_streaks_and_extremes(conn), expected_token=ext_tok)
                cache_alerts = self._detect_cache_miss_alerts(conn, s_date, e_date)

                return {
                    "range": {"start_date": s_date, "end_date": e_date, "today": today, "timezone": self.db.timezone_name},
                    "all_time": all_time_meta,
                    "server_time": format_utc(now_utc),
                    "last_updated_at": latest_sync or (kpi_row["latest_event_at"] or None) or format_utc(now_utc),
                    "exchange_rate_cny_per_usd": self.db.pricing.fx,
                    "kpi": {
                        **_activity_metrics(activity),
                        'activity_scope': 'global',
                        'task_active_sum_ms': int(activity['task_sum'] or 0),
                        'cost_provenance': _cost_provenance(kpi_row),
                        "running_agents": running_agents_total,
                        "running_tasks": running_tasks_total,
                        "requests": int(kpi_row["req_count"] or 0),
                        "errors": int(kpi_row["err_count"] or 0),
                        "input_uncached": in_u,
                        "cache_read": cr,
                        "cache_write": cw,
                        "output_total": out_t,
                        "reasoning_tokens": reas,
                        "total_tokens": tot,
                        "cache_hit_rate": _safe_cache_rate(in_u, cr),
                        "cache_savings_usd": round(float(kpi_row["cache_savings_usd"] or 0.0), 4),
                        "total_cost_usd": round(float(kpi_row["total_cost_usd"] or 0.0), 4),
                        "api_cost_usd": cost_analysis["api_actual_usd"],
                        "api_credit_covered_usd": cost_analysis["api_credit_covered_usd"],
                        "subscription_equiv_usd": cost_analysis["subscription_shadow_usd"],
                        "fixed_subscription_usd": cost_analysis["fixed_subscription_usd"],
                        "total_cash_usd": cost_analysis["total_cash_usd"],
                        "subscription_net_savings_usd": cost_analysis["subscription_net_savings_usd"],
                        "overhead_tokens": overhead_tok,
                        "overhead_ratio": round(overhead_tok / tot * 100.0, 2) if tot > 0 else 0.0,
                        "overhead_breakdown": overhead_breakdown,
                        **extremes,
                    },
                    "cost_analysis": cost_analysis,
                    "agents": agent_cards,
                    "quotas": quotas,
                    "timeseries": timeseries,
                    "top_models": top_models_list,
                    "heatmap": heatmap,
                    "heartbeats": heartbeats,
                    "cache_miss_alerts": cache_alerts,
                    "provider_directory": export_provider_directory_summary(installed_agents=installed_map),
                }

        res = self._cached_call(("overview", s_date, e_date, ag_key, hm_days), _ver, _compute)
        # Return a shallow copy so callers (e.g. app.py attaching diagnostics_summary) never mutate cached dict
        return {**res, 'totals': dict(res['kpi'])}

    def _task_range(self, start_date, end_date):
        """An open end must not discard an explicit date on the other side."""
        low, high = self.resolve_range(start_date, end_date)
        start, end = _validate_ymd(start_date), _validate_ymd(end_date)
        if start == "all" and end and end != "all":
            return min(low, end), end
        if end == "all" and start and start != "all":
            return start, max(high, start)
        return low, high

    def list_tasks(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        agent: str | None = None,
        sub_agent: str | None = None,
        trigger_source: str | None = None,
        model: str | None = None,
        project: str | None = None,
        status: str | None = None,
        billing_type: str | None = None,
        search: str | None = None,
        collapse_subagents: bool = True,
        sort_by: str = "last_active",
        sort_dir: str = "desc",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        s_date, e_date = self._task_range(start_date, end_date)
        today = _today_local(self.db.timezone_name)
        lkey = (
            "tasks",
            s_date,
            e_date,
            str(agent or "all"),
            str(sub_agent or "all"),
            str(trigger_source or "all"),
            str(model or "all"),
            str(project or "all"),
            str(status or "all"),
            str(billing_type or "all"),
            str(search or ""),
            bool(collapse_subagents),
            str(sort_by or "last_active"),
            str(sort_dir or "desc"),
            int(limit),
            int(offset),
        )

        def _ver() -> tuple[Any, ...]:
            return (
                self.db.range_version_token(s_date, e_date),
                self.db.task_version,
                self.db.accounts_version_token(getattr(self, "_known_credit_accts", set())),
                today,
                int(time.time() // 30),
            )

        return self._cached_call(
            lkey,
            _ver,
            lambda: self._list_tasks_uncached(
                s_date=s_date,
                e_date=e_date,
                agent=agent,
                sub_agent=sub_agent,
                trigger_source=trigger_source,
                model=model,
                project=project,
                status=status,
                billing_type=billing_type,
                search=search,
                collapse_subagents=collapse_subagents,
                sort_by=sort_by,
                sort_dir=sort_dir,
                limit=limit,
                offset=offset,
            ),
        )

    def _list_tasks_uncached(
        self,
        *,
        s_date: str,
        e_date: str,
        agent: str | None = None,
        sub_agent: str | None = None,
        trigger_source: str | None = None,
        model: str | None = None,
        project: str | None = None,
        status: str | None = None,
        billing_type: str | None = None,
        search: str | None = None,
        collapse_subagents: bool = True,
        sort_by: str = "last_active",
        sort_dir: str = "desc",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        ag_sql, ag_params = _agent_clause(agent, "e")

        where_parts = ["e.local_date BETWEEN ? AND ?"]
        params: list[Any] = [s_date, e_date]
        if ag_sql:
            where_parts.append(ag_sql.lstrip(" AND "))
            params.extend(ag_params)
        if sub_agent and sub_agent != "all":
            where_parts.append("COALESCE(t.sub_agent_name, t.sub_agent_id, '') = ?")
            params.append(sub_agent)
        if trigger_source and trigger_source != "all":
            where_parts.append("t.trigger_source = ?")
            params.append(trigger_source)
        if model and model != "all":
            where_parts.append("e.model_canonical = ?")
            params.append(model)
        if project and project != "all":
            where_parts.append("t.project_name = ?")
            params.append(project)
        search_clean = str(search or "").strip()

        where_sql = " AND ".join(where_parts)

        with self.db.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    e.task_id,
                    COALESCE(t.agent_id, e.agent_id) AS agent_id,
                    t.sub_agent_id, t.sub_agent_name, t.trigger_source, t.parent_task_id,
                    COALESCE(NULLIF(t.title, ''), e.task_id) AS title,
                    COALESCE(t.status, 'idle') AS raw_status,
                    COALESCE(t.project_name, '未归类工作区') AS project_name,
                    t.workspace_path,
                    COALESCE(t.compaction_count, 0) AS compaction_count,
                    COALESCE(t.started_at, MIN(e.first_occurred_at)) AS started_at,
                    COALESCE(t.last_active_at, MAX(e.last_occurred_at)) AS last_active_at,
                    t.ended_at,
                    SUM(e.input_uncached) AS input_uncached,
                    SUM(e.cache_read) AS cache_read,
                    SUM(e.cache_write) AS cache_write,
                    SUM(e.output_total) AS output_total,
                    SUM(e.reasoning_tokens) AS reasoning_tokens,
                    SUM(e.total_tokens) AS total_tokens,
                    SUM(e.cost_usd) AS cost_usd,
                    SUM(CASE WHEN e.pricing_tier != 'subscription_equiv' THEN e.cost_usd ELSE 0.0 END) AS api_cost_usd,
                    SUM(CASE WHEN e.pricing_tier = 'subscription_equiv' THEN e.cost_usd ELSE 0.0 END) AS sub_equiv_usd,
                    SUM(e.cache_savings_usd) AS cache_savings_usd,
                    SUM(e.tool_calls) AS tool_calls,
                    SUM(e.req_count) AS requests,
                    GROUP_CONCAT(DISTINCT e.model_canonical) AS models_csv,
                    {_TASK_COST_SQL},
                    MAX(e.last_occurred_at) AS period_last_at
                FROM task_daily_rollup e
                LEFT JOIN tasks t ON t.task_id = e.task_id
                WHERE {where_sql}
                GROUP BY e.task_id
                ORDER BY period_last_at DESC
                """,
                params,
            ).fetchall()

            compiled_search = compile_query(search_clean) if search_clean else None
            evidence = {}
            if compiled_search and compiled_search.branches:
                for row in rows:
                    hits = _task_match(compiled_search, row, row["models_csv"])
                    if hits:
                        evidence[row["task_id"]] = hits
                rows = [row for row in rows if row["task_id"] in evidence]

            # Attribute promo-credit strictly by matched event_id (prevents cross-model contamination when filtering by model)
            credit_ledger = self._compute_credit_ledger(conn)
            task_credit_in_range: dict[str, float] = defaultdict(float)
            credit_acct_ids = credit_ledger["credit_acct_ids"]
            matched_tids = [str(r["task_id"]) for r in rows]
            if credit_acct_ids and matched_tids:
                ev_split = credit_ledger["event_split"]
                acct_ph = ",".join("?" for _ in credit_acct_ids)
                if search_clean and len(matched_tids) <= 500:
                    tid_ph = ",".join("?" for _ in matched_tids)
                    cred_ev_rows = conn.execute(
                        f"""
                        SELECT e.task_id, e.event_id
                        FROM usage_events e
                        LEFT JOIN tasks t ON t.task_id = e.task_id
                        WHERE {where_sql}
                          AND e.task_id IN ({tid_ph})
                          AND e.account_id IN ({acct_ph})
                          AND e.pricing_tier != 'subscription_equiv'
                        """,
                        [*params, *matched_tids, *list(credit_acct_ids)],
                    ).fetchall()
                else:
                    cred_ev_rows = conn.execute(
                        f"""
                        SELECT e.task_id, e.event_id
                        FROM usage_events e
                        LEFT JOIN tasks t ON t.task_id = e.task_id
                        WHERE {where_sql}
                          AND e.account_id IN ({acct_ph})
                          AND e.pricing_tier != 'subscription_equiv'
                        """,
                        [*params, *list(credit_acct_ids)],
                    ).fetchall()
                for cr_row in cred_ev_rows:
                    sp = ev_split.get(str(cr_row["event_id"]))
                    if sp and sp[0] > 1e-12:
                        task_credit_in_range[str(cr_row["task_id"])] += sp[0]

            def _classify_task_billing(api_cash: float, credit_cov: float, sub_dir: float) -> str:
                kinds = (1 if api_cash > 1e-6 else 0) + (1 if credit_cov > 1e-6 else 0) + (1 if sub_dir > 1e-6 else 0)
                if kinds > 1:
                    return "mixed"
                if credit_cov > 1e-6:
                    return "credit"
                if sub_dir > 1e-6:
                    return "subscription"
                return "api"

            if not matched_tids:
                activity_by_task = {}
            elif search_clean and len(matched_tids) <= 500:
                tid_ph = ",".join("?" for _ in matched_tids)
                activity_by_task = {
                    r['task_id']: r
                    for r in conn.execute(
                        f'''SELECT task_id, {_ACTIVITY_SQL}
                        FROM task_activity_daily WHERE local_date BETWEEN ? AND ? AND task_id IN ({tid_ph}) GROUP BY task_id''',
                        (s_date, e_date, *matched_tids),
                    )
                }
            else:
                activity_by_task = {r['task_id']: r for r in conn.execute(f'''SELECT task_id, {_ACTIVITY_SQL}
                FROM task_activity_daily WHERE local_date BETWEEN ? AND ? GROUP BY task_id''', (s_date, e_date))}
            cost_by_task = {r['task_id']: Counter({k: r[k] or 0 for k in _COST_FIELDS}) for r in rows}
            raw_map: dict[str, dict[str, Any]] = {}
            for r in rows:
                eff_status = self._effective_status(r["raw_status"], r["last_active_at"], now_utc)
                models = sorted({m for m in str(r["models_csv"] or "").split(",") if m})
                in_u = int(r["input_uncached"] or 0)
                cr = int(r["cache_read"] or 0)
                raw_api_c = float(r["api_cost_usd"] or 0.0)
                cred_c = min(raw_api_c, float(task_credit_in_range.get(str(r["task_id"]), 0.0)))
                api_c = max(0.0, raw_api_c - cred_c)
                sub_c = float(r["sub_equiv_usd"] or 0.0)
                b_type = _classify_task_billing(api_c, cred_c, sub_c)
                raw_map[str(r["task_id"])] = {
                    "task_id": r["task_id"],
                    "agent_id": r["agent_id"],
                    "agent_group": "kimi" if r["agent_id"] in ("kimi-work", "kimi-code") else r["agent_id"],
                    "sub_agent_id": r["sub_agent_id"],
                    "sub_agent_name": r["sub_agent_name"],
                    "trigger_source": r["trigger_source"] or "user",
                    "parent_task_id": r["parent_task_id"],
                    "title": r["title"],
                    "status": eff_status,
                    "project_name": r["project_name"],
                    "workspace_path": r["workspace_path"],
                    "compaction_count": int(r["compaction_count"] or 0),
                    "started_at": r["started_at"],
                    "last_active_at": r["last_active_at"],
                    "ended_at": r["ended_at"],
                    "models": models,
                    "match_evidence": evidence.get(r["task_id"], []),
                    "model_count": len(models),
                    "input_uncached": in_u,
                    "cache_read": cr,
                    "cache_write": int(r["cache_write"] or 0),
                    "output_total": int(r["output_total"] or 0),
                    "reasoning_tokens": int(r["reasoning_tokens"] or 0),
                    "total_tokens": int(r["total_tokens"] or 0),
                    "cache_hit_rate": _safe_cache_rate(in_u, cr),
                    "cost_usd": float(r["cost_usd"] or 0.0),
                    "api_cost_usd": api_c,
                    "credit_covered_usd": cred_c,
                    "sub_equiv_usd": sub_c,
                    "billing_type": b_type,
                    "cache_savings_usd": float(r["cache_savings_usd"] or 0.0),
                    "tool_calls": int(r["tool_calls"] or 0),
                    "requests": int(r["requests"] or 0),
                    "child_count": 0,
                    "children_tokens": 0,
                    **_activity_metrics(activity_by_task.get(r['task_id'])),
                    'activity_scope': 'task',
                    "period_last_at": r["period_last_at"],
                    "delegation": _parse_task_delegation(r["title"]),
                }

            items: list[dict[str, Any]]
            if collapse_subagents:
                selected = set(raw_map)
                parents = {tid: row["parent_task_id"] for tid, row in raw_map.items() if row["parent_task_id"]}
                owners = _task_owners(selected, selected, parents)
                folded: set[str] = set()
                for tid, item in list(raw_map.items()):
                    root_id = owners[tid]
                    if root_id != tid:
                        parent = raw_map[root_id]
                        cost_by_task[root_id].update(cost_by_task[tid])
                        parent["child_count"] += 1
                        parent["children_tokens"] += item["total_tokens"]
                        parent["input_uncached"] += item["input_uncached"]
                        parent["cache_read"] += item["cache_read"]
                        parent["cache_write"] += item["cache_write"]
                        parent["output_total"] += item["output_total"]
                        parent["reasoning_tokens"] += item["reasoning_tokens"]
                        parent["total_tokens"] += item["total_tokens"]
                        parent["cost_usd"] += item["cost_usd"]
                        parent["api_cost_usd"] += item["api_cost_usd"]
                        parent["credit_covered_usd"] += item["credit_covered_usd"]
                        parent["sub_equiv_usd"] += item["sub_equiv_usd"]
                        parent["billing_type"] = _classify_task_billing(
                            parent["api_cost_usd"], parent["credit_covered_usd"], parent["sub_equiv_usd"]
                        )
                        parent["cache_savings_usd"] += item["cache_savings_usd"]
                        parent["tool_calls"] += item["tool_calls"]
                        parent["requests"] += item["requests"]
                        parent["models"] = sorted(set(parent["models"]) | set(item["models"]))
                        parent["model_count"] = len(parent["models"])
                        parent["cache_hit_rate"] = _safe_cache_rate(parent["input_uncached"], parent["cache_read"])
                        if item["status"] == "running":
                            parent["status"] = "running"
                        folded.add(tid)
                items = [v for k, v in raw_map.items() if k not in folded]
            else:
                items = list(raw_map.values())

            # Match bundle precision: keep sub-cent shares until the final owner is known.
            for item in items:
                for field in ("cost_usd", "api_cost_usd", "credit_covered_usd", "sub_equiv_usd", "cache_savings_usd"):
                    item[field] = round(item[field], 4)

            if status and status != "all":
                items = [x for x in items if x["status"] == status]
            if billing_type and billing_type != "all":
                bt = billing_type.strip().lower()
                if bt == "api":
                    items = [x for x in items if x["api_cost_usd"] > 0]
                elif bt == "credit":
                    items = [x for x in items if x["credit_covered_usd"] > 0]
                elif bt == "subscription":
                    items = [x for x in items if (x["sub_equiv_usd"] > 0 or x["credit_covered_usd"] > 0)]
                elif bt == "mixed":
                    items = [x for x in items if x["billing_type"] == "mixed"]

            sort_key_name = (sort_by or "last_active").strip().lower()
            desc = (sort_dir or "desc").strip().lower() != "asc"

            sort_extractors = {
                "last_active": lambda x: x["period_last_at"] or "",
                "total_tokens": lambda x: x["total_tokens"],
                "cost_usd": lambda x: x["cost_usd"],
                "api_cost_usd": lambda x: x["api_cost_usd"],
                "requests": lambda x: x["requests"],
                "cache_hit_rate": lambda x: x["cache_hit_rate"],
                "input_uncached": lambda x: x["input_uncached"],
                "output_total": lambda x: x["output_total"],
                "tool_calls": lambda x: x["tool_calls"],
            }
            key_fn = sort_extractors.get(sort_key_name, sort_extractors["last_active"])

            off = max(0, int(offset or 0))
            if sort_key_name == "last_active" and desc:
                # Default view: running tasks pinned at top, then newest active
                running_first = sorted([x for x in items if x["status"] == "running"], key=key_fn, reverse=True)
                others = sorted([x for x in items if x["status"] != "running"], key=key_fn, reverse=True)
                all_ordered = running_first + others
                ordered = all_ordered[off : off + limit]
                total_matched = len(all_ordered)
            else:
                sorted_items = sorted(items, key=key_fn, reverse=desc)
                ordered = sorted_items[off : off + limit]
                total_matched = len(sorted_items)

            for task in ordered:
                task['cost_provenance'] = _cost_provenance(cost_by_task[task['task_id']])

            # Available filter facets
            roles = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT COALESCE(sub_agent_name, sub_agent_id) FROM tasks WHERE sub_agent_name IS NOT NULL OR sub_agent_id IS NOT NULL ORDER BY 1"
                ).fetchall()
                if r[0]
            ]
            projects = [
                r[0]
                for r in conn.execute("SELECT DISTINCT project_name FROM tasks ORDER BY 1").fetchall()
                if r[0]
            ]

            return {
                "range": {"start_date": s_date, "end_date": e_date},
                "sort_by": sort_key_name,
                "sort_dir": "desc" if desc else "asc",
                "total_count": total_matched,
                "offset": off,
                "limit": limit,
                "has_more": (off + len(ordered)) < total_matched,
                "tasks": ordered,
                "facets": {"sub_agents": roles, "projects": projects},
            }

    def get_task_detail(
        self,
        task_id: str,
        include_children: bool = True,
        turn_limit: int | None = None,
        turn_offset: int = 0,
    ) -> dict[str, Any] | None:
        now_utc = datetime.now(timezone.utc)
        with self.db.read_conn() as conn:
            t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not t_row:
                return None

            child_rows = conn.execute(
                "SELECT task_id, title, agent_id, sub_agent_name, status, active_model, started_at, last_active_at FROM tasks WHERE parent_task_id = ? ORDER BY started_at ASC",
                (task_id,),
            ).fetchall()
            child_ids = [str(c["task_id"]) for c in child_rows]
            target_ids = [task_id, *child_ids] if include_children else [task_id]
            ph = ",".join("?" for _ in target_ids)

            ev_rows = conn.execute(
                f"""
                SELECT * FROM usage_events
                WHERE task_id IN ({ph})
                ORDER BY occurred_at ASC
                """,
                target_ids,
            ).fetchall()

            # Per-model breakdown (core requirement: separate display per model + task total)
            by_model: dict[str, dict[str, Any]] = {}
            by_category: dict[str, int] = defaultdict(int)
            tool_counter: Counter[str] = Counter()
            context_growth: list[dict[str, Any]] = []
            turns: list[dict[str, Any]] = []

            totals = {
                "input_uncached": 0,
                "cache_read": 0,
                "cache_write": 0,
                "output_total": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
                "cache_savings_usd": 0.0,
                "requests": 0,
                "errors": 0,
                "tool_calls": 0,
                "total_llm_duration_ms": 0,
            }

            zero_cache_streak = 0
            max_zero_cache_streak = 0
            step_no = 0
            for r in ev_rows:
                step_no += 1
                m = str(r["model_canonical"])
                in_u = int(r["input_uncached"] or 0)
                cr = int(r["cache_read"] or 0)
                cw = int(r["cache_write"] or 0)
                out_t = int(r["output_total"] or 0)
                reas = int(r["reasoning_tokens"] or 0)
                tot = int(r["total_tokens"] or 0)
                cost = float(r["cost_usd"] or 0.0)
                sav = float(r["cache_savings_usd"] or 0.0)
                dur = int(r["duration_ms"]) if r["duration_ms"] is not None else None
                t_names = json.loads(r["tool_names_json"] or "[]")
                t_cnt = int(r["tool_calls_count"] or 0)

                totals["input_uncached"] += in_u
                totals["cache_read"] += cr
                totals["cache_write"] += cw
                totals["output_total"] += out_t
                totals["reasoning_tokens"] += reas
                totals["total_tokens"] += tot
                totals["cost_usd"] += cost
                totals["cache_savings_usd"] += sav
                totals["requests"] += 1
                if r["status"] != "ok":
                    totals["errors"] += 1
                totals["tool_calls"] += t_cnt
                if dur:
                    totals["total_llm_duration_ms"] += dur

                if m not in by_model:
                    by_model[m] = {
                        "model": m,
                        "provider": r["provider"],
                        "requests": 0,
                        "input_uncached": 0,
                        "cache_read": 0,
                        "cache_write": 0,
                        "output_total": 0,
                        "reasoning_tokens": 0,
                        "total_tokens": 0,
                        "cost_usd": 0.0,
                        "cache_savings_usd": 0.0,
                        "duration_sum_ms": 0,
                        "duration_count": 0,
                        "efforts": set(),
                    }
                bm = by_model[m]
                bm["requests"] += 1
                bm["input_uncached"] += in_u
                bm["cache_read"] += cr
                bm["cache_write"] += cw
                bm["output_total"] += out_t
                bm["reasoning_tokens"] += reas
                bm["total_tokens"] += tot
                bm["cost_usd"] += cost
                bm["cache_savings_usd"] += sav
                if dur:
                    bm["duration_sum_ms"] += dur
                    bm["duration_count"] += 1
                if r["thinking_effort"]:
                    bm["efforts"].add(str(r["thinking_effort"]))

                by_category[str(r["call_category"])] += tot
                for tn in t_names:
                    tool_counter[str(tn)] += 1

                if in_u >= 20_000 and cr == 0:
                    zero_cache_streak += 1
                    max_zero_cache_streak = max(max_zero_cache_streak, zero_cache_streak)
                else:
                    zero_cache_streak = 0

                if str(r["task_id"]) == task_id:
                    context_growth.append(
                        {
                            "step": step_no,
                            "occurred_at": r["occurred_at"],
                            "model": m,
                            "input_uncached": in_u,
                            "cache_read": cr,
                            "output_total": out_t,
                            "context_tokens": int(r["context_tokens"] or (in_u + cr + cw)),
                            "context_window": r["context_window"],
                            "is_compaction": r["call_category"] == "compaction",
                        }
                    )

                turns.append(
                    {
                        "step": step_no,
                        "event_id": r["event_id"],
                        "task_id": r["task_id"],
                        "is_child": str(r["task_id"]) != task_id,
                        "occurred_at": r["occurred_at"],
                        "model": m,
                        "model_raw": r["model_raw"],
                        "provider": r["provider"],
                        "call_category": r["call_category"],
                        "thinking_effort": r["thinking_effort"],
                        "input_uncached": in_u,
                        "cache_read": cr,
                        "cache_write": cw,
                        "output_total": out_t,
                        "reasoning_tokens": reas,
                        "total_tokens": tot,
                        "cache_hit_rate": _safe_cache_rate(in_u, cr),
                        "context_tokens": r["context_tokens"],
                        "context_window": r["context_window"],
                        "duration_ms": dur,
                        "duration_quality": r["duration_quality"],
                        "ttft_ms": r["ttft_ms"],
                        "decode_tps": r["decode_tps"],
                        "status": r["status"],
                        "stop_reason": r["stop_reason"],
                        "tool_calls_count": t_cnt,
                        "tool_names": t_names,
                        "cost_usd": round(cost, 6),
                        "pricing_tier": r["pricing_tier"],
                    }
                )

            model_breakdown = []
            for bm in sorted(by_model.values(), key=lambda x: x["total_tokens"], reverse=True):
                share = round(bm["total_tokens"] / totals["total_tokens"] * 100.0, 2) if totals["total_tokens"] > 0 else 0.0
                model_breakdown.append(
                    {
                        "model": bm["model"],
                        "provider": bm["provider"],
                        "requests": bm["requests"],
                        "input_uncached": bm["input_uncached"],
                        "cache_read": bm["cache_read"],
                        "cache_write": bm["cache_write"],
                        "output_total": bm["output_total"],
                        "reasoning_tokens": bm["reasoning_tokens"],
                        "total_tokens": bm["total_tokens"],
                        "share_pct": share,
                        "cache_hit_rate": _safe_cache_rate(bm["input_uncached"], bm["cache_read"]),
                        "cost_usd": round(bm["cost_usd"], 4),
                        "cache_savings_usd": round(bm["cache_savings_usd"], 4),
                        "avg_duration_ms": int(bm["duration_sum_ms"] / bm["duration_count"]) if bm["duration_count"] else None,
                        "efforts": sorted(bm["efforts"]),
                    }
                )

            # Child task summaries
            children = []
            for c in child_rows:
                cid = str(c["task_id"])
                c_evs = [x for x in turns if x["task_id"] == cid]
                children.append(
                    {
                        "task_id": cid,
                        "title": c["title"] or cid.split(":", 1)[-1][:28],
                        "agent_id": c["agent_id"],
                        "sub_agent_name": c["sub_agent_name"],
                        "status": self._effective_status(c["status"], c["last_active_at"], now_utc),
                        "models": sorted({x["model"] for x in c_evs}),
                        "total_tokens": sum(x["total_tokens"] for x in c_evs),
                        "cost_usd": round(sum(x["cost_usd"] for x in c_evs), 4),
                        "requests": len(c_evs),
                    }
                )

            cost = conn.execute(f'''SELECT {_TASK_COST_SQL} FROM task_daily_rollup e
                WHERE task_id IN ({ph})''', target_ids).fetchone()
            keys = {r['pricing_model_id'] for r in ev_rows if r['pricing_model_id']}
            totals['cost_provenance'] = _cost_provenance(cost, next(iter(keys)) if len(keys) == 1 else None)
            activity = conn.execute(f'SELECT {_ACTIVITY_SQL} FROM task_activity_daily WHERE task_id=?',
                                    (task_id,)).fetchone()
            totals.update(_activity_metrics(activity), activity_scope='task')
            totals["cost_usd"] = round(totals["cost_usd"], 4)
            totals["cache_savings_usd"] = round(totals["cache_savings_usd"], 4)
            totals["cache_hit_rate"] = _safe_cache_rate(totals["input_uncached"], totals["cache_read"])

            # Downsample very long context curves (>200 points) while preserving first, last, and all compaction checkpoints
            if len(context_growth) > 200:
                keep_idx = {0, len(context_growth) - 1}
                for idx, pt in enumerate(context_growth):
                    if pt["is_compaction"]:
                        keep_idx.add(idx)
                step_stride = max(1, len(context_growth) // 180)
                for idx in range(0, len(context_growth), step_stride):
                    keep_idx.add(idx)
                context_growth_out = [context_growth[i] for i in sorted(keep_idx)]
            else:
                context_growth_out = context_growth

            turns_total = len(turns)
            t_off = max(0, int(turn_offset or 0))
            if turn_limit is not None and turn_limit > 0:
                turns_out = turns[t_off : t_off + turn_limit]
            else:
                turns_out = turns[t_off:] if t_off > 0 else turns

            return {
                "task": {
                    "task_id": t_row["task_id"],
                    "agent_id": t_row["agent_id"],
                    "sub_agent_id": t_row["sub_agent_id"],
                    "sub_agent_name": t_row["sub_agent_name"],
                    "trigger_source": t_row["trigger_source"],
                    "parent_task_id": t_row["parent_task_id"],
                    "title": t_row["title"] or t_row["task_id"],
                    "status": self._effective_status(t_row["status"], t_row["last_active_at"], now_utc),
                    "active_model": t_row["active_model"],
                    "workspace_path": t_row["workspace_path"],
                    "project_name": t_row["project_name"],
                    "compaction_count": int(t_row["compaction_count"] or 0),
                    "started_at": t_row["started_at"],
                    "last_active_at": t_row["last_active_at"],
                    "ended_at": t_row["ended_at"],
                    "delegation": _parse_task_delegation(t_row["title"]),
                },
                "totals": totals,
                "model_breakdown": model_breakdown,
                "overhead_breakdown": dict(by_category),
                "top_tools": [{"name": k, "count": v} for k, v in tool_counter.most_common(12)],
                "cache_miss_warning": max_zero_cache_streak >= 3,
                "max_zero_cache_streak": max_zero_cache_streak,
                "context_growth": context_growth_out,
                "children": children,
                "turns_total": turns_total,
                "turns_offset": t_off,
                "turns_has_more": (t_off + len(turns_out)) < turns_total,
                "turns": turns_out,
            }

    def list_models(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        agent: str | None = None,
    ) -> dict[str, Any]:
        s_date, e_date = self.resolve_range(start_date, end_date)
        ag_key = str(agent or "all")

        def _ver() -> tuple[Any, ...]:
            return (
                self.db.range_version_token(s_date, e_date),
                self.db.accounts_version_token(getattr(self, "_known_credit_accts", set())),
                _today_local(self.db.timezone_name),
            )

        def _compute() -> dict[str, Any]:
            ag_sql, ag_params = _agent_clause(agent)
            with self.db.read_conn() as conn:
                rows = conn.execute(
                    f"""
                    SELECT
                        model_canonical,
                        GROUP_CONCAT(DISTINCT provider) AS providers_csv,
                        GROUP_CONCAT(DISTINCT CASE WHEN agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE agent_id END) AS agents_csv,
                        SUM(req_count) AS requests,
                        SUM(err_count) AS errors,
                        SUM(input_uncached) AS input_uncached,
                        SUM(cache_read) AS cache_read,
                        SUM(cache_write) AS cache_write,
                        SUM(output_total) AS output_total,
                        SUM(reasoning_tokens) AS reasoning_tokens,
                        SUM(total_tokens) AS total_tokens,
                        SUM(cost_usd) AS cost_usd,
                        SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS api_cost_usd,
                        SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS sub_equiv_usd,
                        SUM(cache_savings_usd) AS cache_savings_usd,
                        CASE WHEN SUM(duration_cnt) > 0 THEN (SUM(duration_sum_ms) * 1.0 / SUM(duration_cnt)) ELSE NULL END AS avg_duration_ms,
                        CASE WHEN SUM(tps_cnt) > 0 THEN (SUM(tps_sum) / SUM(tps_cnt)) ELSE NULL END AS avg_tps
                    FROM daily_rollup
                    WHERE local_date BETWEEN ? AND ? {ag_sql}
                    GROUP BY model_canonical
                    ORDER BY total_tokens DESC
                    """,
                    [s_date, e_date, *ag_params],
                ).fetchall()

                tasks_by_model = {
                    str(r["model_canonical"]): int(r["tasks"] or 0)
                    for r in conn.execute(
                        f"""
                        SELECT model_canonical, COUNT(DISTINCT task_id) AS tasks
                        FROM task_daily_rollup
                        WHERE local_date BETWEEN ? AND ? {ag_sql}
                        GROUP BY model_canonical
                        """,
                        [s_date, e_date, *ag_params],
                    ).fetchall()
                }
                efforts_by_model = {
                    str(r["model_canonical"]): str(r["efforts_csv"] or "")
                    for r in conn.execute(
                        f"""
                        SELECT model_canonical, GROUP_CONCAT(DISTINCT thinking_effort) AS efforts_csv
                        FROM usage_events
                        WHERE local_date BETWEEN ? AND ? {ag_sql}
                          AND thinking_effort IS NOT NULL AND thinking_effort != ''
                        GROUP BY model_canonical
                        """,
                        [s_date, e_date, *ag_params],
                    ).fetchall()
                }

                credit_ledger = self._compute_credit_ledger(conn)
                model_credit_in_range: dict[str, float] = defaultdict(float)
                credit_acct_ids = credit_ledger["credit_acct_ids"]
                if credit_acct_ids:
                    ev_split = credit_ledger["event_split"]
                    acct_ph = ",".join("?" for _ in credit_acct_ids)
                    cred_ev_rows = conn.execute(
                        f"""
                        SELECT model_canonical, event_id
                        FROM usage_events
                        WHERE local_date BETWEEN ? AND ? {ag_sql}
                          AND account_id IN ({acct_ph})
                          AND pricing_tier != 'subscription_equiv'
                        """,
                        [s_date, e_date, *ag_params, *list(credit_acct_ids)],
                    ).fetchall()
                    for cr_row in cred_ev_rows:
                        sp = ev_split.get(str(cr_row["event_id"]))
                        if sp and sp[0] > 1e-12:
                            model_credit_in_range[str(cr_row["model_canonical"])] += sp[0]

                grand_total = sum(int(r["total_tokens"] or 0) for r in rows) or 1
                models = []
                for r in rows:
                    mc = str(r["model_canonical"])
                    in_u = int(r["input_uncached"] or 0)
                    cr = int(r["cache_read"] or 0)
                    tot = int(r["total_tokens"] or 0)
                    reqs = int(r["requests"] or 0)
                    errs = int(r["errors"] or 0)
                    raw_api_c = float(r["api_cost_usd"] or 0.0)
                    cred_c = min(raw_api_c, float(model_credit_in_range.get(mc, 0.0)))
                    api_c = max(0.0, raw_api_c - cred_c)
                    sub_c = float(r["sub_equiv_usd"] or 0.0)
                    kinds = (1 if api_c > 1e-6 else 0) + (1 if cred_c > 1e-6 else 0) + (1 if sub_c > 1e-6 else 0)
                    if kinds > 1:
                        b_type = "mixed"
                    elif cred_c > 1e-6:
                        b_type = "credit"
                    elif sub_c > 1e-6:
                        b_type = "subscription"
                    else:
                        b_type = "api"
                    models.append(
                        {
                            "model": mc,
                            "providers": sorted({p for p in str(r["providers_csv"] or "").split(",") if p}),
                            "agents": sorted({a for a in str(r["agents_csv"] or "").split(",") if a}),
                            "requests": reqs,
                            "errors": errs,
                            "error_rate": round(errs / reqs * 100.0, 2) if reqs else 0.0,
                            "tasks": tasks_by_model.get(mc, 0),
                            "input_uncached": in_u,
                            "cache_read": cr,
                            "cache_write": int(r["cache_write"] or 0),
                            "output_total": int(r["output_total"] or 0),
                            "reasoning_tokens": int(r["reasoning_tokens"] or 0),
                            "total_tokens": tot,
                            "share_pct": round(tot / grand_total * 100.0, 2),
                            "cache_hit_rate": _safe_cache_rate(in_u, cr),
                            "cost_usd": round(float(r["cost_usd"] or 0.0), 4),
                            "api_cost_usd": round(api_c, 4),
                            "credit_covered_usd": round(cred_c, 4),
                            "sub_equiv_usd": round(sub_c, 4),
                            "billing_type": b_type,
                            "cache_savings_usd": round(float(r["cache_savings_usd"] or 0.0), 4),
                            "avg_duration_ms": int(r["avg_duration_ms"]) if r["avg_duration_ms"] is not None else None,
                            "avg_tps": round(float(r["avg_tps"]), 1) if r["avg_tps"] is not None else None,
                            "efforts": sorted({e for e in efforts_by_model.get(mc, "").split(",") if e}),
                        }
                    )
                return {"range": {"start_date": s_date, "end_date": e_date}, "models": models}

        return self._cached_call(("models", s_date, e_date, ag_key), _ver, _compute)

    def get_model_detail(
        self,
        model_canonical: str,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        s_date, e_date = self.resolve_range(start_date, end_date)
        with self.db.read_conn() as conn:
            ag_rows = conn.execute(
                """
                SELECT
                    CASE WHEN agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE agent_id END AS agent_group,
                    agent_id,
                    COUNT(*) AS requests,
                    COUNT(DISTINCT task_id) AS tasks,
                    SUM(input_uncached) AS input_uncached,
                    SUM(cache_read) AS cache_read,
                    SUM(output_total) AS output_total,
                    SUM(total_tokens) AS total_tokens,
                    SUM(cost_usd) AS cost_usd
                FROM usage_events
                WHERE model_canonical = ? AND local_date BETWEEN ? AND ?
                GROUP BY agent_id
                ORDER BY total_tokens DESC
                """,
                (model_canonical, s_date, e_date),
            ).fetchall()

            task_rows = conn.execute(
                """
                SELECT
                    e.task_id,
                    COALESCE(NULLIF(t.title, ''), e.task_id) AS title,
                    e.agent_id,
                    t.sub_agent_name,
                    t.project_name,
                    COUNT(*) AS requests,
                    SUM(e.input_uncached) AS input_uncached,
                    SUM(e.cache_read) AS cache_read,
                    SUM(e.output_total) AS output_total,
                    SUM(e.total_tokens) AS total_tokens,
                    SUM(e.cost_usd) AS cost_usd,
                    MAX(e.occurred_at) AS last_at
                FROM usage_events e
                LEFT JOIN tasks t ON t.task_id = e.task_id
                WHERE e.model_canonical = ? AND e.local_date BETWEEN ? AND ?
                GROUP BY e.task_id
                ORDER BY total_tokens DESC
                LIMIT 40
                """,
                (model_canonical, s_date, e_date),
            ).fetchall()

            effort_rows = conn.execute(
                """
                SELECT COALESCE(thinking_effort, 'default') AS effort,
                       COUNT(*) AS requests, SUM(total_tokens) AS total_tokens
                FROM usage_events
                WHERE model_canonical = ? AND local_date BETWEEN ? AND ?
                GROUP BY effort
                ORDER BY total_tokens DESC
                """,
                (model_canonical, s_date, e_date),
            ).fetchall()

            return {
                "model": model_canonical,
                "range": {"start_date": s_date, "end_date": e_date},
                "by_agent": [
                    {
                        "agent_id": r["agent_id"],
                        "agent_group": r["agent_group"],
                        "requests": int(r["requests"] or 0),
                        "tasks": int(r["tasks"] or 0),
                        "input_uncached": int(r["input_uncached"] or 0),
                        "cache_read": int(r["cache_read"] or 0),
                        "output_total": int(r["output_total"] or 0),
                        "total_tokens": int(r["total_tokens"] or 0),
                        "cache_hit_rate": _safe_cache_rate(int(r["input_uncached"] or 0), int(r["cache_read"] or 0)),
                        "cost_usd": round(float(r["cost_usd"] or 0.0), 4),
                    }
                    for r in ag_rows
                ],
                "by_effort": [
                    {"effort": r["effort"], "requests": int(r["requests"] or 0), "total_tokens": int(r["total_tokens"] or 0)}
                    for r in effort_rows
                ],
                "tasks": [
                    {
                        "task_id": r["task_id"],
                        "title": r["title"],
                        "agent_id": r["agent_id"],
                        "sub_agent_name": r["sub_agent_name"],
                        "project_name": r["project_name"] or "未归类工作区",
                        "requests": int(r["requests"] or 0),
                        "total_tokens": int(r["total_tokens"] or 0),
                        "cache_hit_rate": _safe_cache_rate(int(r["input_uncached"] or 0), int(r["cache_read"] or 0)),
                        "cost_usd": round(float(r["cost_usd"] or 0.0), 4),
                        "last_at": r["last_at"],
                    }
                    for r in task_rows
                ],
            }

    def list_projects(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        agent: str | None = None,
    ) -> dict[str, Any]:
        s_date, e_date = self.resolve_range(start_date, end_date)
        ag_key = str(agent or "all")

        def _ver() -> tuple[Any, ...]:
            return (self.db.range_version_token(s_date, e_date), self.db.task_version)

        def _compute() -> dict[str, Any]:
            ag_sql, ag_params = _agent_clause(agent, "e")
            with self.db.read_conn() as conn:
                rows = conn.execute(
                    f"""
                    SELECT
                        COALESCE(t.project_name, '未归类工作区') AS project_name,
                        MAX(t.workspace_path) AS workspace_path,
                        GROUP_CONCAT(DISTINCT CASE WHEN e.agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE e.agent_id END) AS agents_csv,
                        GROUP_CONCAT(DISTINCT e.model_canonical) AS models_csv,
                        COUNT(DISTINCT e.task_id) AS tasks,
                        SUM(e.req_count) AS requests,
                        SUM(e.input_uncached) AS input_uncached,
                        SUM(e.cache_read) AS cache_read,
                        SUM(e.output_total) AS output_total,
                        SUM(e.total_tokens) AS total_tokens,
                        SUM(e.cost_usd) AS cost_usd,
                        SUM(CASE WHEN e.pricing_tier != 'subscription_equiv' THEN e.cost_usd ELSE 0.0 END) AS api_cost_usd,
                        SUM(CASE WHEN e.pricing_tier = 'subscription_equiv' THEN e.cost_usd ELSE 0.0 END) AS sub_equiv_usd,
                        SUM(e.cache_savings_usd) AS cache_savings_usd,
                        MAX(e.last_occurred_at) AS last_at
                    FROM task_daily_rollup e
                    LEFT JOIN tasks t ON t.task_id = e.task_id
                    WHERE e.local_date BETWEEN ? AND ? {ag_sql}
                    GROUP BY project_name
                    ORDER BY total_tokens DESC
                    """,
                    [s_date, e_date, *ag_params],
                ).fetchall()

                grand = sum(int(r["total_tokens"] or 0) for r in rows) or 1
                projects = []
                for r in rows:
                    tot = int(r["total_tokens"] or 0)
                    projects.append(
                        {
                            "project_name": r["project_name"],
                            "workspace_path": r["workspace_path"],
                            "agents": sorted({a for a in str(r["agents_csv"] or "").split(",") if a}),
                            "models": sorted({m for m in str(r["models_csv"] or "").split(",") if m})[:6],
                            "tasks": int(r["tasks"] or 0),
                            "requests": int(r["requests"] or 0),
                            "total_tokens": tot,
                            "share_pct": round(tot / grand * 100.0, 2),
                            "cache_hit_rate": _safe_cache_rate(int(r["input_uncached"] or 0), int(r["cache_read"] or 0)),
                            "cost_usd": round(float(r["cost_usd"] or 0.0), 4),
                            "api_cost_usd": round(float(r["api_cost_usd"] or 0.0), 4),
                            "sub_equiv_usd": round(float(r["sub_equiv_usd"] or 0.0), 4),
                            "cache_savings_usd": round(float(r["cache_savings_usd"] or 0.0), 4),
                            "last_at": r["last_at"],
                        }
                    )
                return {"range": {"start_date": s_date, "end_date": e_date}, "projects": projects}

        return self._cached_call(("projects", s_date, e_date, ag_key), _ver, _compute)

    def list_live_events(
        self,
        limit: int = 80,
        agent: str | None = None,
        model: str | None = None,
        category: str | None = None,
        status: str | None = None,
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        where = ["1=1"]
        params: list[Any] = []
        ag_sql, ag_params = _agent_clause(agent, "e")
        if ag_sql:
            where.append(ag_sql.lstrip(" AND "))
            params.extend(ag_params)
        if model and model != "all":
            where.append("e.model_canonical = ?")
            params.append(model)
        if category and category != "all":
            where.append("e.call_category = ?")
            params.append(category)
        if status and status != "all":
            where.append("e.status = ?")
            params.append(status)
        if since:
            where.append("e.occurred_at > ?")
            params.append(since)

        with self.db.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT e.*, COALESCE(NULLIF(t.title, ''), e.task_id) AS task_title,
                       COALESCE(t.project_name, '未归类工作区') AS project_name
                FROM usage_events e
                LEFT JOIN tasks t ON t.task_id = e.task_id
                WHERE {' AND '.join(where)}
                ORDER BY e.occurred_at DESC
                LIMIT ?
                """,
                [*params, min(500, max(1, limit))],
            ).fetchall()

            return [
                {
                    "event_id": r["event_id"],
                    "occurred_at": r["occurred_at"],
                    "agent_id": r["agent_id"],
                    "agent_group": "kimi" if r["agent_id"] in ("kimi-work", "kimi-code") else r["agent_id"],
                    "sub_agent_name": r["sub_agent_name"],
                    "task_id": r["task_id"],
                    "task_title": r["task_title"],
                    "project_name": r["project_name"],
                    "provider": r["provider"],
                    "model": r["model_canonical"],
                    "model_raw": r["model_raw"],
                    "call_category": r["call_category"],
                    "thinking_effort": r["thinking_effort"],
                    "input_uncached": int(r["input_uncached"] or 0),
                    "cache_read": int(r["cache_read"] or 0),
                    "cache_write": int(r["cache_write"] or 0),
                    "output_total": int(r["output_total"] or 0),
                    "reasoning_tokens": int(r["reasoning_tokens"] or 0),
                    "total_tokens": int(r["total_tokens"] or 0),
                    "cache_hit_rate": _safe_cache_rate(int(r["input_uncached"] or 0), int(r["cache_read"] or 0)),
                    "context_tokens": r["context_tokens"],
                    "context_window": r["context_window"],
                    "duration_ms": r["duration_ms"],
                    "duration_quality": r["duration_quality"],
                    "ttft_ms": r["ttft_ms"],
                    "decode_tps": r["decode_tps"],
                    "status": r["status"],
                    "stop_reason": r["stop_reason"],
                    "error_message": r["error_message"] if "error_message" in r.keys() else None,
                    "tool_calls_count": int(r["tool_calls_count"] or 0),
                    "tool_names": json.loads(r["tool_names_json"] or "[]"),
                    "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
                    "pricing_tier": r["pricing_tier"],
                }
                for r in rows
            ]

    def list_error_events(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        agent: str | None = None,
        status: str | None = None,
        limit: int = 150,
    ) -> dict[str, Any]:
        """Return grouped root-cause clusters and detailed error/aborted events for the overview error modal."""
        s_date, e_date = self.resolve_range(start_date, end_date)
        where = ["e.local_date BETWEEN ? AND ?", "e.status != 'ok'"]
        params: list[Any] = [s_date, e_date]
        ag_sql, ag_params = _agent_clause(agent, "e")
        if ag_sql:
            where.append(ag_sql.lstrip(" AND "))
            params.extend(ag_params)
        if status and status != "all":
            where.append("e.status = ?")
            params.append(status)

        where_sql = " AND ".join(where)
        with self.db.read_conn() as conn:
            tot_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(e.total_tokens), 0) AS wasted_tokens,
                       COALESCE(SUM(e.cost_usd), 0.0) AS cost_usd
                FROM usage_events e
                WHERE {where_sql}
                """,
                params,
            ).fetchone()

            group_rows = conn.execute(
                f"""
                SELECT
                    CASE WHEN e.agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE e.agent_id END AS agent_group,
                    e.model_canonical AS model,
                    e.status,
                    COALESCE(NULLIF(e.error_message, ''), NULLIF(e.stop_reason, ''), e.status) AS reason,
                    COUNT(*) AS cnt,
                    COALESCE(SUM(e.total_tokens), 0) AS wasted_tokens,
                    COALESCE(SUM(e.cost_usd), 0.0) AS cost_usd,
                    MAX(e.occurred_at) AS latest_at
                FROM usage_events e
                WHERE {where_sql}
                GROUP BY agent_group, e.model_canonical, e.status, reason
                ORDER BY cnt DESC, latest_at DESC
                LIMIT 15
                """,
                params,
            ).fetchall()

            ev_rows = conn.execute(
                f"""
                SELECT e.*, COALESCE(NULLIF(t.title, ''), e.task_id) AS task_title,
                       COALESCE(t.project_name, '未归类工作区') AS project_name
                FROM usage_events e
                LEFT JOIN tasks t ON t.task_id = e.task_id
                WHERE {where_sql}
                ORDER BY e.occurred_at DESC
                LIMIT ?
                """,
                [*params, min(500, max(1, limit))],
            ).fetchall()

            return {
                "range": {"start_date": s_date, "end_date": e_date},
                "exchange_rate_cny_per_usd": self.db.pricing.fx,
                "total_errors": int(tot_row["cnt"] or 0),
                "total_wasted_tokens": int(tot_row["wasted_tokens"] or 0),
                "total_cost_usd": round(float(tot_row["cost_usd"] or 0.0), 4),
                "summary_groups": [
                    {
                        "agent_group": r["agent_group"],
                        "model": r["model"],
                        "status": r["status"],
                        "reason": r["reason"],
                        "count": int(r["cnt"] or 0),
                        "wasted_tokens": int(r["wasted_tokens"] or 0),
                        "cost_usd": round(float(r["cost_usd"] or 0.0), 4),
                        "latest_at": r["latest_at"],
                    }
                    for r in group_rows
                ],
                "events": [
                    {
                        "event_id": r["event_id"],
                        "occurred_at": r["occurred_at"],
                        "agent_id": r["agent_id"],
                        "agent_group": "kimi" if r["agent_id"] in ("kimi-work", "kimi-code") else r["agent_id"],
                        "sub_agent_name": r["sub_agent_name"],
                        "task_id": r["task_id"],
                        "task_title": r["task_title"],
                        "project_name": r["project_name"],
                        "model": r["model_canonical"],
                        "call_category": r["call_category"],
                        "status": r["status"],
                        "stop_reason": r["stop_reason"],
                        "error_message": r["error_message"] if "error_message" in r.keys() else None,
                        "total_tokens": int(r["total_tokens"] or 0),
                        "duration_ms": r["duration_ms"],
                        "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
                        "pricing_tier": r["pricing_tier"],
                    }
                    for r in ev_rows
                ],
            }

    def get_unpriced_models_summary(
        self,
        conn,
        s_date: str,
        e_date: str,
        agent: str | None = None,
        min_tokens: int = 1_000_000,
    ) -> list[dict[str, Any]]:
        """List models silently falling back to the default rate card above threshold tokens."""
        ag_sql, ag_params = _agent_clause(agent, "e")
        rows = conn.execute(
            f"""
            SELECT e.model_canonical,
                   GROUP_CONCAT(DISTINCT CASE WHEN e.agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE e.agent_id END) AS agents_csv,
                   COALESCE(SUM(e.req_count), 0) AS requests,
                   COALESCE(SUM(e.total_tokens), 0) AS total_tokens,
                   COALESCE(SUM(e.cost_usd), 0.0) AS cost_usd
            FROM daily_rollup e
            WHERE e.local_date BETWEEN ? AND ? {ag_sql}
            GROUP BY e.model_canonical
            ORDER BY total_tokens DESC
            """,
            [s_date, e_date, *ag_params],
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            canonical = str(r["model_canonical"] or "unknown")
            tot = int(r["total_tokens"] or 0)
            if tot <= min_tokens:
                continue
            if not self.db.pricing.is_unpriced_fallback(canonical):
                continue
            raw_rows = conn.execute(
                f"""
                SELECT DISTINCT COALESCE(NULLIF(e.model_raw, ''), e.model_canonical) AS raw_m
                FROM usage_events e
                WHERE e.model_canonical = ? AND e.local_date BETWEEN ? AND ? {ag_sql}
                LIMIT 10
                """,
                [canonical, s_date, e_date, *ag_params],
            ).fetchall()
            out.append(
                {
                    "model": canonical,
                    "raw_models": sorted({str(rr["raw_m"]) for rr in raw_rows if rr["raw_m"]}),
                    "agents": sorted({x for x in str(r["agents_csv"] or "").split(",") if x}),
                    "requests": int(r["requests"] or 0),
                    "total_tokens": tot,
                    "fallback_cost_usd": round(float(r["cost_usd"] or 0.0), 4),
                }
            )
        return out

    def get_cost_breakdown(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        agent: str | None = None,
        limit: int = 80,
    ) -> dict[str, Any]:
        """Return exact independent-API, promo-credit-covered, and direct-subscription breakdowns by model and task."""
        s_date, e_date = self.resolve_range(start_date, end_date)
        lim = min(300, max(1, limit))
        today = _today_local(self.db.timezone_name)

        def _ver() -> tuple[Any, ...]:
            return (
                self.db.range_version_token(s_date, e_date),
                self.db.task_version,
                self.db.accounts_version_token(getattr(self, "_known_credit_accts", set())),
                today,
            )

        return self._cached_call(
            ("cost_breakdown", s_date, e_date, str(agent or "all"), lim),
            _ver,
            lambda: self._get_cost_breakdown_uncached(s_date, e_date, agent=agent, lim=lim),
        )

    def _get_cost_breakdown_uncached(
        self,
        s_date: str,
        e_date: str,
        *,
        agent: str | None = None,
        lim: int = 80,
    ) -> dict[str, Any]:
        ag_sql, ag_params = _agent_clause(agent, "e")

        with self.db.read_conn() as conn:
            credit_ledger = self._compute_credit_ledger(conn)
            cost_analysis, _ = self._compute_cost_analysis(conn, s_date, e_date, agent_filter=agent, ledger=credit_ledger)
            acct_names = {
                str(r["account_id"]): str(r["display_name"] or r["account_id"])
                for r in conn.execute("SELECT account_id, display_name FROM accounts").fetchall()
            }

            def _make_bucket() -> dict[str, Any]:
                return {
                    "cost_usd": 0.0,
                    "requests": 0,
                    "total_tokens": 0,
                    "task_ids": set(),
                    "models": {},
                    "tasks": {},
                }

            api_b = _make_bucket()
            cred_b = _make_bucket()

            # 1a. Fast rollup aggregation for non-subscription accounts WITHOUT promo credits (zero FIFO split!)
            credit_acct_ids = sorted(credit_ledger["credit_acct_ids"])
            if credit_acct_ids:
                c_ph = ",".join("?" for _ in credit_acct_ids)
                non_cred_where = f"e.local_date BETWEEN ? AND ? AND e.pricing_tier != 'subscription_equiv' AND e.account_id NOT IN ({c_ph}) {ag_sql}"
                non_cred_params: list[Any] = [s_date, e_date, *credit_acct_ids, *ag_params]
            else:
                non_cred_where = f"e.local_date BETWEEN ? AND ? AND e.pricing_tier != 'subscription_equiv' {ag_sql}"
                non_cred_params = [s_date, e_date, *ag_params]

            nc_model_task_counts = {
                (str(tr["agent_group"]), str(tr["sub_agent_name"]), str(tr["account_id"]), str(tr["model"])): int(tr["tasks"] or 0)
                for tr in conn.execute(
                    f"""
                    SELECT
                        CASE WHEN e.agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE e.agent_id END AS agent_group,
                        COALESCE(t.sub_agent_name, t.sub_agent_id, '') AS sub_agent_name,
                        e.account_id,
                        e.model_canonical AS model,
                        COUNT(DISTINCT e.task_id) AS tasks
                    FROM task_daily_rollup e
                    LEFT JOIN tasks t ON t.task_id = e.task_id
                    WHERE {non_cred_where}
                    GROUP BY agent_group, sub_agent_name, e.account_id, e.model_canonical
                    """,
                    non_cred_params,
                ).fetchall()
            }
            for r in conn.execute(
                f"""
                SELECT
                    CASE WHEN e.agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE e.agent_id END AS agent_group,
                    e.sub_agent_key AS sub_agent_name,
                    e.account_id,
                    e.provider,
                    e.model_canonical AS model,
                    COALESCE(SUM(e.req_count), 0) AS requests,
                    COALESCE(SUM(e.input_uncached), 0) AS input_uncached,
                    COALESCE(SUM(e.cache_read), 0) AS cache_read,
                    COALESCE(SUM(e.output_total), 0) AS output_total,
                    COALESCE(SUM(e.total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(e.cost_usd), 0.0) AS cost_usd
                FROM daily_rollup e
                WHERE {non_cred_where}
                GROUP BY agent_group, e.sub_agent_key, e.account_id, e.provider, e.model_canonical
                """,
                non_cred_params,
            ).fetchall():
                c_val = float(r["cost_usd"] or 0.0)
                if c_val <= 1e-9:
                    continue
                aid = str(r["account_id"] or "")
                sub_name = str(r["sub_agent_name"] or "")
                reqs = int(r["requests"] or 0)
                tot_v = int(r["total_tokens"] or 0)
                api_b["cost_usd"] += c_val
                api_b["requests"] += reqs
                api_b["total_tokens"] += tot_v
                mkey = (r["agent_group"], sub_name, aid, r["provider"], r["model"])
                api_b["models"][mkey] = {
                    "agent_group": r["agent_group"],
                    "sub_agent_name": sub_name or None,
                    "account_id": aid,
                    "account_name": acct_names.get(aid, aid or r["provider"]),
                    "provider": r["provider"],
                    "model": r["model"],
                    "requests": reqs,
                    "task_ids": set(),
                    "rollup_task_count": nc_model_task_counts.get((str(r["agent_group"]), sub_name, aid, str(r["model"])), 0),
                    "input_uncached": int(r["input_uncached"] or 0),
                    "cache_read": int(r["cache_read"] or 0),
                    "output_total": int(r["output_total"] or 0),
                    "total_tokens": tot_v,
                    "cost_usd": c_val,
                }

            for r in conn.execute(
                f"""
                SELECT
                    e.task_id,
                    COALESCE(NULLIF(t.title, ''), e.task_id) AS title,
                    COALESCE(t.agent_id, e.agent_id) AS agent_id,
                    CASE WHEN COALESCE(t.agent_id, e.agent_id) IN ('kimi-work','kimi-code') THEN 'kimi' ELSE COALESCE(t.agent_id, e.agent_id) END AS agent_group,
                    COALESCE(t.sub_agent_name, '') AS sub_agent_name,
                    COALESCE(t.project_name, '未归类工作区') AS project_name,
                    COALESCE(t.trigger_source, 'user') AS trigger_source,
                    GROUP_CONCAT(DISTINCT e.model_canonical) AS models_csv,
                    GROUP_CONCAT(DISTINCT e.account_id) AS accounts_csv,
                    COALESCE(SUM(e.req_count), 0) AS requests,
                    COALESCE(SUM(e.input_uncached), 0) AS input_uncached,
                    COALESCE(SUM(e.cache_read), 0) AS cache_read,
                    COALESCE(SUM(e.total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(e.cost_usd), 0.0) AS cost_usd,
                    MAX(e.last_occurred_at) AS last_active_at
                FROM task_daily_rollup e
                LEFT JOIN tasks t ON t.task_id = e.task_id
                WHERE {non_cred_where}
                GROUP BY e.task_id
                """,
                non_cred_params,
            ).fetchall():
                c_val = float(r["cost_usd"] or 0.0)
                if c_val <= 1e-9:
                    continue
                tid_s = str(r["task_id"])
                api_b["task_ids"].add(tid_s)
                accts = {acct_names.get(a, a) for a in str(r["accounts_csv"] or "").split(",") if a}
                api_b["tasks"][tid_s] = {
                    "task_id": tid_s,
                    "title": r["title"],
                    "agent_id": r["agent_id"] or r["agent_group"],
                    "agent_group": r["agent_group"],
                    "sub_agent_name": r["sub_agent_name"] or None,
                    "project_name": r["project_name"],
                    "trigger_source": r["trigger_source"],
                    "models": {m for m in str(r["models_csv"] or "").split(",") if m},
                    "accounts": accts,
                    "requests": int(r["requests"] or 0),
                    "input_uncached": int(r["input_uncached"] or 0),
                    "cache_read": int(r["cache_read"] or 0),
                    "total_tokens": int(r["total_tokens"] or 0),
                    "cost_usd": c_val,
                    "last_active_at": r["last_active_at"],
                }

            # 1b. Exact per-event FIFO split ONLY for accounts with promo credit_grants
            def _accum(bucket: dict[str, Any], r, part_cost: float, ratio: float) -> None:
                eid_tid = str(r["task_id"])
                aid = str(r["account_id"] or "")
                sub_name = str(r["sub_agent_name"] or "")
                in_u = int(round(int(r["input_uncached"] or 0) * ratio))
                cr = int(round(int(r["cache_read"] or 0) * ratio))
                out_t = int(round(int(r["output_total"] or 0) * ratio))
                tot = int(round(int(r["total_tokens"] or 0) * ratio))

                bucket["cost_usd"] += part_cost
                bucket["requests"] += 1
                bucket["total_tokens"] += tot
                bucket["task_ids"].add(eid_tid)

                mkey = (r["agent_group"], sub_name, aid, r["provider"], r["model"])
                m = bucket["models"].get(mkey)
                if not m:
                    m = {
                        "agent_group": r["agent_group"],
                        "sub_agent_name": sub_name or None,
                        "account_id": aid,
                        "account_name": acct_names.get(aid, aid or r["provider"]),
                        "provider": r["provider"],
                        "model": r["model"],
                        "requests": 0,
                        "task_ids": set(),
                        "rollup_task_count": 0,
                        "input_uncached": 0,
                        "cache_read": 0,
                        "output_total": 0,
                        "total_tokens": 0,
                        "cost_usd": 0.0,
                    }
                    bucket["models"][mkey] = m
                m["requests"] += 1
                m["task_ids"].add(eid_tid)
                m["input_uncached"] += in_u
                m["cache_read"] += cr
                m["output_total"] += out_t
                m["total_tokens"] += tot
                m["cost_usd"] += part_cost

                t = bucket["tasks"].get(eid_tid)
                if not t:
                    t = {
                        "task_id": eid_tid,
                        "title": r["title"],
                        "agent_id": r["agent_id"] or r["agent_group"],
                        "agent_group": r["agent_group"],
                        "sub_agent_name": sub_name or None,
                        "project_name": r["project_name"],
                        "trigger_source": r["trigger_source"],
                        "models": set(),
                        "accounts": set(),
                        "requests": 0,
                        "input_uncached": 0,
                        "cache_read": 0,
                        "total_tokens": 0,
                        "cost_usd": 0.0,
                        "last_active_at": r["occurred_at"],
                    }
                    bucket["tasks"][eid_tid] = t
                t["models"].add(r["model"])
                if aid:
                    t["accounts"].add(acct_names.get(aid, aid))
                t["requests"] += 1
                t["input_uncached"] += in_u
                t["cache_read"] += cr
                t["total_tokens"] += tot
                t["cost_usd"] += part_cost
                if r["occurred_at"] and (not t["last_active_at"] or r["occurred_at"] > t["last_active_at"]):
                    t["last_active_at"] = r["occurred_at"]

            if credit_acct_ids:
                c_ph = ",".join("?" for _ in credit_acct_ids)
                cred_rows = conn.execute(
                    f"""
                    SELECT
                        e.event_id, e.task_id, e.agent_id,
                        CASE WHEN COALESCE(t.agent_id, e.agent_id) IN ('kimi-work','kimi-code') THEN 'kimi' ELSE COALESCE(t.agent_id, e.agent_id) END AS agent_group,
                        COALESCE(t.sub_agent_name, e.sub_agent_name, '') AS sub_agent_name,
                        COALESCE(NULLIF(t.title, ''), e.task_id) AS title,
                        COALESCE(t.project_name, '未归类工作区') AS project_name,
                        COALESCE(t.trigger_source, 'user') AS trigger_source,
                        COALESCE(e.account_id, '') AS account_id,
                        e.provider,
                        e.model_canonical AS model,
                        e.input_uncached, e.cache_read, e.output_total, e.total_tokens,
                        e.cost_usd, e.occurred_at
                    FROM usage_events e
                    LEFT JOIN tasks t ON t.task_id = e.task_id
                    WHERE e.local_date BETWEEN ? AND ?
                      AND e.pricing_tier != 'subscription_equiv'
                      AND e.account_id IN ({c_ph}) {ag_sql}
                    """,
                    [s_date, e_date, *credit_acct_ids, *ag_params],
                ).fetchall()
                ev_split = credit_ledger["event_split"]
                for r in cred_rows:
                    cost = float(r["cost_usd"] or 0.0)
                    sp = ev_split.get(str(r["event_id"]))
                    if sp is not None:
                        covered, cash, _ = sp
                    else:
                        covered, cash = 0.0, cost
                    if covered > 1e-9:
                        _accum(cred_b, r, covered, min(1.0, covered / cost) if cost > 0 else 1.0)
                    if cash > 1e-9:
                        _accum(api_b, r, cash, min(1.0, cash / cost) if cost > 0 else 1.0)

            def _finalize_bucket(b: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
                tot_c = b["cost_usd"]
                models_out = []
                for m in sorted(b["models"].values(), key=lambda x: (-x["cost_usd"], -x["total_tokens"]))[:60]:
                    models_out.append(
                        {
                            "agent_group": m["agent_group"],
                            "sub_agent_name": m["sub_agent_name"],
                            "account_id": m["account_id"],
                            "account_name": m["account_name"],
                            "provider": m["provider"],
                            "model": m["model"],
                            "requests": m["requests"],
                            "tasks": int(m.get("rollup_task_count") or 0) + len(m["task_ids"]),
                            "input_uncached": m["input_uncached"],
                            "cache_read": m["cache_read"],
                            "output_total": m["output_total"],
                            "total_tokens": m["total_tokens"],
                            "cache_hit_rate": _safe_cache_rate(m["input_uncached"], m["cache_read"]),
                            "cost_usd": round(m["cost_usd"], 4),
                            "share_pct": round((m["cost_usd"] / tot_c) * 100.0, 1) if tot_c > 1e-9 else 0.0,
                        }
                    )
                tasks_out = []
                for t in sorted(b["tasks"].values(), key=lambda x: (-x["cost_usd"], -x["total_tokens"]))[:lim]:
                    tasks_out.append(
                        {
                            "task_id": t["task_id"],
                            "title": t["title"],
                            "agent_id": t["agent_id"],
                            "agent_group": t["agent_group"],
                            "sub_agent_name": t["sub_agent_name"],
                            "project_name": t["project_name"],
                            "trigger_source": t["trigger_source"],
                            "models": sorted(t["models"]),
                            "accounts": sorted(t["accounts"]),
                            "requests": t["requests"],
                            "total_tokens": t["total_tokens"],
                            "cache_hit_rate": _safe_cache_rate(t["input_uncached"], t["cache_read"]),
                            "cost_usd": round(t["cost_usd"], 4),
                            "share_pct": round((t["cost_usd"] / tot_c) * 100.0, 1) if tot_c > 1e-9 else 0.0,
                            "last_active_at": t["last_active_at"],
                        }
                    )
                summary_side = {
                    "cost_usd": round(tot_c, 4),
                    "requests": b["requests"],
                    "tasks": len(b["task_ids"]),
                    "total_tokens": b["total_tokens"],
                }
                return summary_side, models_out, tasks_out

            api_sum, api_models, api_tasks = _finalize_bucket(api_b)
            credit_sum, credit_models, credit_tasks = _finalize_bucket(cred_b)

            # 2. Direct subscription events (from materialized daily_rollup & task_daily_rollup)
            def _query_direct_sub() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
                base_where = f"e.local_date BETWEEN ? AND ? AND e.pricing_tier = 'subscription_equiv' {ag_sql}"
                base_params = [s_date, e_date, *ag_params]
                tot_row = conn.execute(
                    f"""
                    SELECT COALESCE(SUM(e.req_count), 0) AS reqs,
                           COALESCE(SUM(e.total_tokens), 0) AS total_tokens,
                           COALESCE(SUM(e.cost_usd), 0.0) AS cost_usd
                    FROM daily_rollup e
                    WHERE {base_where}
                    """,
                    base_params,
                ).fetchone()
                tot_tasks_row = conn.execute(
                    f"SELECT COUNT(DISTINCT e.task_id) AS tasks FROM task_daily_rollup e WHERE {base_where}",
                    base_params,
                ).fetchone()
                total_cost = float(tot_row["cost_usd"] or 0.0)
                model_rows = conn.execute(
                    f"""
                    SELECT
                        CASE WHEN e.agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE e.agent_id END AS agent_group,
                        e.sub_agent_key AS sub_agent_name,
                        e.account_id,
                        e.provider,
                        e.model_canonical AS model,
                        COALESCE(SUM(e.req_count), 0) AS requests,
                        COALESCE(SUM(e.input_uncached), 0) AS input_uncached,
                        COALESCE(SUM(e.cache_read), 0) AS cache_read,
                        COALESCE(SUM(e.output_total), 0) AS output_total,
                        COALESCE(SUM(e.total_tokens), 0) AS total_tokens,
                        COALESCE(SUM(e.cost_usd), 0.0) AS cost_usd
                    FROM daily_rollup e
                    WHERE {base_where}
                    GROUP BY agent_group, e.sub_agent_key, e.account_id, e.provider, e.model_canonical
                    ORDER BY cost_usd DESC, total_tokens DESC
                    LIMIT 60
                    """,
                    base_params,
                ).fetchall()
                model_task_counts = {
                    (str(tr["agent_group"]), str(tr["sub_agent_name"]), str(tr["account_id"]), str(tr["model"])): int(tr["tasks"] or 0)
                    for tr in conn.execute(
                        f"""
                        SELECT
                            CASE WHEN e.agent_id IN ('kimi-work','kimi-code') THEN 'kimi' ELSE e.agent_id END AS agent_group,
                            COALESCE(t.sub_agent_name, t.sub_agent_id, '') AS sub_agent_name,
                            e.account_id,
                            e.model_canonical AS model,
                            COUNT(DISTINCT e.task_id) AS tasks
                        FROM task_daily_rollup e
                        LEFT JOIN tasks t ON t.task_id = e.task_id
                        WHERE {base_where}
                        GROUP BY agent_group, sub_agent_name, e.account_id, e.model_canonical
                        """,
                        base_params,
                    ).fetchall()
                }
                task_rows = conn.execute(
                    f"""
                    SELECT
                        e.task_id,
                        COALESCE(NULLIF(t.title, ''), e.task_id) AS title,
                        t.agent_id,
                        CASE WHEN COALESCE(t.agent_id, e.agent_id) IN ('kimi-work','kimi-code') THEN 'kimi' ELSE COALESCE(t.agent_id, e.agent_id) END AS agent_group,
                        t.sub_agent_name AS sub_agent_name,
                        COALESCE(t.project_name, '未归类工作区') AS project_name,
                        COALESCE(t.trigger_source, 'user') AS trigger_source,
                        GROUP_CONCAT(DISTINCT e.model_canonical) AS models_csv,
                        GROUP_CONCAT(DISTINCT e.account_id) AS accounts_csv,
                        COALESCE(SUM(e.req_count), 0) AS requests,
                        COALESCE(SUM(e.input_uncached), 0) AS input_uncached,
                        COALESCE(SUM(e.cache_read), 0) AS cache_read,
                        COALESCE(SUM(e.total_tokens), 0) AS total_tokens,
                        COALESCE(SUM(e.cost_usd), 0.0) AS cost_usd,
                        MAX(e.last_occurred_at) AS last_active_at
                    FROM task_daily_rollup e
                    LEFT JOIN tasks t ON t.task_id = e.task_id
                    WHERE {base_where}
                    GROUP BY e.task_id
                    ORDER BY cost_usd DESC, total_tokens DESC
                    LIMIT ?
                    """,
                    [*base_params, lim],
                ).fetchall()
                models_out = []
                for r in model_rows:
                    c_usd = float(r["cost_usd"] or 0.0)
                    aid = str(r["account_id"] or "")
                    sub_n = str(r["sub_agent_name"] or "")
                    models_out.append(
                        {
                            "agent_group": r["agent_group"],
                            "sub_agent_name": sub_n or None,
                            "account_id": aid,
                            "account_name": acct_names.get(aid, aid or r["provider"]),
                            "provider": r["provider"],
                            "model": r["model"],
                            "requests": int(r["requests"] or 0),
                            "tasks": model_task_counts.get((str(r["agent_group"]), sub_n, aid, str(r["model"])), 0),
                            "input_uncached": int(r["input_uncached"] or 0),
                            "cache_read": int(r["cache_read"] or 0),
                            "output_total": int(r["output_total"] or 0),
                            "total_tokens": int(r["total_tokens"] or 0),
                            "cache_hit_rate": _safe_cache_rate(int(r["input_uncached"] or 0), int(r["cache_read"] or 0)),
                            "cost_usd": round(c_usd, 4),
                            "share_pct": round((c_usd / total_cost) * 100.0, 1) if total_cost > 1e-9 else 0.0,
                        }
                    )
                tasks_out = []
                for r in task_rows:
                    c_usd = float(r["cost_usd"] or 0.0)
                    accts = [a for a in str(r["accounts_csv"] or "").split(",") if a]
                    tasks_out.append(
                        {
                            "task_id": r["task_id"],
                            "title": r["title"],
                            "agent_id": r["agent_id"] or r["agent_group"],
                            "agent_group": r["agent_group"],
                            "sub_agent_name": r["sub_agent_name"],
                            "project_name": r["project_name"],
                            "trigger_source": r["trigger_source"],
                            "models": sorted({m for m in str(r["models_csv"] or "").split(",") if m}),
                            "accounts": sorted({acct_names.get(a, a) for a in accts}),
                            "requests": int(r["requests"] or 0),
                            "total_tokens": int(r["total_tokens"] or 0),
                            "cache_hit_rate": _safe_cache_rate(int(r["input_uncached"] or 0), int(r["cache_read"] or 0)),
                            "cost_usd": round(c_usd, 4),
                            "share_pct": round((c_usd / total_cost) * 100.0, 1) if total_cost > 1e-9 else 0.0,
                            "last_active_at": r["last_active_at"],
                        }
                    )
                summary_side = {
                    "cost_usd": round(total_cost, 4),
                    "requests": int(tot_row["reqs"] or 0),
                    "tasks": int(tot_tasks_row["tasks"] or 0) if tot_tasks_row else 0,
                    "total_tokens": int(tot_row["total_tokens"] or 0),
                }
                return summary_side, models_out, tasks_out

            sub_sum, sub_models, sub_tasks = _query_direct_sub()
            unpriced_models = self.get_unpriced_models_summary(conn, s_date, e_date, agent=agent)

            return {
                "range": {"start_date": s_date, "end_date": e_date},
                "exchange_rate_cny_per_usd": self.db.pricing.fx,
                "cost_analysis": cost_analysis,
                "credit_pools": credit_ledger["pools"],
                "unpriced_models": unpriced_models,
                "api_summary": api_sum,
                "api_models": api_models,
                "api_tasks": api_tasks,
                "credit_summary": credit_sum,
                "credit_models": credit_models,
                "credit_tasks": credit_tasks,
                "sub_summary": sub_sum,
                "sub_models": sub_models,
                "sub_tasks": sub_tasks,
            }

    def get_quotas_and_costs(self, start_date: str | None = None, end_date: str | None = None) -> dict[str, Any]:
        s_date, e_date = self.resolve_range(start_date, end_date)
        today = _today_local(self.db.timezone_name)

        def _ver() -> tuple[Any, ...]:
            return (
                self.db.range_version_token(s_date, e_date),
                self.db.quota_version,
                self.db.accounts_version_token(getattr(self, "_known_credit_accts", set())),
                today,
                int(time.time() // 30),
            )

        def _compute() -> dict[str, Any]:
            with self.db.read_conn() as conn:
                credit_ledger = self._compute_credit_ledger(conn)
                quotas = self.get_quotas_summary(conn, credit_ledger=credit_ledger)
                cost_analysis, daily_fixed_map = self._compute_cost_analysis(conn, s_date, e_date, ledger=credit_ledger)

                daily_credit_map: dict[str, float] = defaultdict(float)
                for (ds, _ag), val in credit_ledger["credit_by_day_ag"].items():
                    if s_date <= ds <= e_date:
                        daily_credit_map[ds] += val

                daily_cost_rows = conn.execute(
                    """
                    SELECT local_date,
                           SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS sub_equiv_usd,
                           SUM(CASE WHEN pricing_tier != 'subscription_equiv' THEN cost_usd ELSE 0.0 END) AS api_cost_usd,
                           SUM(cache_savings_usd) AS cache_savings_usd,
                           SUM(total_tokens) AS total_tokens
                    FROM daily_rollup
                    WHERE local_date BETWEEN ? AND ?
                    GROUP BY local_date
                    ORDER BY local_date ASC
                    """,
                    (s_date, e_date),
                ).fetchall()
                ev_by_day = {str(r["local_date"]): r for r in daily_cost_rows}

                d1 = _parse_ymd(s_date)
                d2 = _parse_ymd(e_date)
                span_days = ((d2 - d1).days + 1) if (d1 and d2) else 1
                if span_days <= 90 and d1 and d2:
                    daily_granularity = "daily"
                    daily_costs = []
                    for i in range(span_days):
                        ds = (d1 + timedelta(days=i)).strftime("%Y-%m-%d")
                        r = ev_by_day.get(ds)
                        raw_api = float(r["api_cost_usd"] or 0.0) if r else 0.0
                        cred_c = min(raw_api, float(daily_credit_map.get(ds, 0.0)))
                        api_c = max(0.0, raw_api - cred_c)
                        sub_e = (float(r["sub_equiv_usd"] or 0.0) if r else 0.0) + cred_c
                        fix_c = float(daily_fixed_map.get(ds, 0.0))
                        daily_costs.append(
                            {
                                "date": ds,
                                "fixed_sub_cost_usd": round(fix_c, 4),
                                "api_cost_usd": round(api_c, 4),
                                "credit_covered_usd": round(cred_c, 4),
                                "cash_cost_usd": round(fix_c + api_c, 4),
                                "subscription_equiv_usd": round(sub_e, 4),
                                "all_api_equiv_usd": round(sub_e + api_c, 4),
                                "cache_savings_usd": round(float(r["cache_savings_usd"] or 0.0), 4) if r else 0.0,
                                "total_tokens": int(r["total_tokens"] or 0) if r else 0,
                            }
                        )
                else:
                    daily_granularity = "weekly"
                    wk_map: dict[str, dict[str, Any]] = {}
                    if d1 and d2:
                        cur = d1 - timedelta(days=d1.weekday())
                        while cur <= d2:
                            wk = cur.strftime("%Y-%m-%d")
                            wk_map[wk] = {
                                "date": wk,
                                "fixed_sub_cost_usd": 0.0,
                                "api_cost_usd": 0.0,
                                "credit_covered_usd": 0.0,
                                "cash_cost_usd": 0.0,
                                "subscription_equiv_usd": 0.0,
                                "all_api_equiv_usd": 0.0,
                                "cache_savings_usd": 0.0,
                                "total_tokens": 0,
                            }
                            cur += timedelta(days=7)
                        for i in range(span_days):
                            day_d = d1 + timedelta(days=i)
                            ds = day_d.strftime("%Y-%m-%d")
                            wk = (day_d - timedelta(days=day_d.weekday())).strftime("%Y-%m-%d")
                            if wk not in wk_map:
                                continue
                            r = ev_by_day.get(ds)
                            raw_api = float(r["api_cost_usd"] or 0.0) if r else 0.0
                            cred_c = min(raw_api, float(daily_credit_map.get(ds, 0.0)))
                            api_c = max(0.0, raw_api - cred_c)
                            sub_e = (float(r["sub_equiv_usd"] or 0.0) if r else 0.0) + cred_c
                            fix_c = float(daily_fixed_map.get(ds, 0.0))
                            slot = wk_map[wk]
                            slot["fixed_sub_cost_usd"] = round(slot["fixed_sub_cost_usd"] + fix_c, 4)
                            slot["api_cost_usd"] = round(slot["api_cost_usd"] + api_c, 4)
                            slot["credit_covered_usd"] = round(slot["credit_covered_usd"] + cred_c, 4)
                            slot["cash_cost_usd"] = round(slot["fixed_sub_cost_usd"] + slot["api_cost_usd"], 4)
                            slot["subscription_equiv_usd"] = round(slot["subscription_equiv_usd"] + sub_e, 4)
                            slot["all_api_equiv_usd"] = round(slot["subscription_equiv_usd"] + slot["api_cost_usd"], 4)
                            if r:
                                slot["cache_savings_usd"] = round(slot["cache_savings_usd"] + float(r["cache_savings_usd"] or 0.0), 4)
                                slot["total_tokens"] += int(r["total_tokens"] or 0)
                    daily_costs = list(wk_map.values())

                sub_roi_rows = conn.execute(
                    """
                    SELECT e.account_id, COALESCE(a.display_name, e.account_id) AS display_name,
                           a.config_json AS config_json,
                           SUM(e.total_tokens) AS total_tokens,
                           SUM(e.cost_usd) AS equiv_usd,
                           SUM(CASE WHEN e.pricing_tier != 'subscription_equiv' THEN e.cost_usd ELSE 0.0 END) AS api_cost_usd,
                           SUM(CASE WHEN e.pricing_tier = 'subscription_equiv' THEN e.cost_usd ELSE 0.0 END) AS sub_shadow_usd,
                           SUM(e.cache_savings_usd) AS cache_savings_usd,
                           SUM(e.req_count) AS requests
                    FROM daily_rollup e
                    LEFT JOIN accounts a ON a.account_id = e.account_id
                    WHERE e.local_date BETWEEN ? AND ?
                    GROUP BY e.account_id
                    ORDER BY equiv_usd DESC
                    """,
                    (s_date, e_date),
                ).fetchall()

                sub_fixed_lookup = {s["account_id"]: s["period_fixed_usd"] for s in cost_analysis["subscriptions"]}
                acct_credit_lookup: dict[str, float] = defaultdict(float)
                for (aid_k, ds_k), val in credit_ledger["credit_by_acct_day"].items():
                    if s_date <= ds_k <= e_date:
                        acct_credit_lookup[aid_k] += val

                acct_breakdown = []
                for r in sub_roi_rows:
                    aid = str(r["account_id"] or "")
                    raw_api = float(r["api_cost_usd"] or 0.0)
                    cred_c = min(raw_api, float(acct_credit_lookup.get(aid, 0.0)))
                    acct_breakdown.append(
                        {
                            "account_id": aid,
                            "display_name": r["display_name"],
                            "console_url": _safe_console_url(json.loads(r["config_json"] or "{}").get("console_url")),
                            "is_subscription": self.db._is_subscription_account(aid),
                            "total_tokens": int(r["total_tokens"] or 0),
                            "cost_usd": round(float(r["equiv_usd"] or 0.0), 4),
                            "api_cost_usd": round(max(0.0, raw_api - cred_c), 4),
                            "credit_covered_usd": round(cred_c, 4),
                            "sub_shadow_usd": round(float(r["sub_shadow_usd"] or 0.0), 4),
                            "fixed_sub_usd": round(float(sub_fixed_lookup.get(aid, 0.0)), 4),
                            "cache_savings_usd": round(float(r["cache_savings_usd"] or 0.0), 4),
                            "requests": int(r["requests"] or 0),
                        }
                    )

                unpriced_models = self.get_unpriced_models_summary(conn, s_date, e_date)
                backfill_info = self.db.list_historical_backfills(agent_id="codex", limit=50)
                skydive_info = self.db.list_skydive_observations(limit_windows=20, limit_tasks=50)
                return {
                    "range": {"start_date": s_date, "end_date": e_date},
                    "exchange_rate_cny_per_usd": self.db.pricing.fx,
                    "exchange_rate_aud_per_usd": self.db.pricing.fx_aud,
                    "daily_granularity": daily_granularity,
                    "quotas": quotas,
                    "cost_analysis": cost_analysis,
                    "daily_costs": daily_costs,
                    "account_cost_breakdown": acct_breakdown,
                    "unpriced_models": unpriced_models,
                    "historical_backfill": backfill_info,
                    "skydive_observation": skydive_info,
                    "codex_state_backfill_enabled": bool(self.codex_state_backfill_enabled),
                    "pricing_config": self.db.pricing.config,
                    "provider_directory": export_provider_directory_summary(),
                }

        return self._cached_call(("quotas_and_costs", s_date, e_date), _ver, _compute)

    # Public spellings mirror the existing endpoint payloads.
    get_tasks = list_tasks
    get_quotas = get_quotas_and_costs

    def _split_keywords(self, keyword_query: str | None) -> list[str]:
        if not keyword_query:
            return []
        raw = str(keyword_query).replace("｜", "|").replace("、", "|").replace("，", ",").replace("；", ";")
        parts: list[str] = []
        for chunk in raw.replace(";", "|").replace(",", "|").split("|"):
            tok = chunk.strip()
            if tok:
                parts.append(tok)
        return list(dict.fromkeys(parts))

    def _resolve_bundle_task_ids(
        self,
        conn,
        manual_task_ids: list[str],
        keyword_query: str | None,
        include_children: bool,
        exclude_task_ids: list[str] | None = None,
        *,
        s_date: str,
        e_date: str,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, list]]:
        """Return owner, direct selection source and evidence. Exclusion wins."""
        manual = {str(x).strip() for x in manual_task_ids or [] if str(x).strip()}
        excluded = {str(x).strip() for x in exclude_task_ids or []}
        compiled_kw = compile_query(keyword_query or "")
        evidence = {}
        if compiled_kw.branches:
            where = "" if s_date == "all" else "WHERE e.local_date BETWEEN ? AND ?"
            rows = conn.execute(f"""
                SELECT e.task_id, COALESCE(NULLIF(t.title, ''), e.task_id) AS title,
                       COALESCE(t.project_name, '未归类工作区') AS project_name, t.workspace_path,
                       GROUP_CONCAT(DISTINCT e.model_canonical) AS models_csv
                FROM task_daily_rollup e LEFT JOIN tasks t ON t.task_id = e.task_id
                {where} GROUP BY e.task_id
            """, (s_date, e_date) if where else ())
            for row in rows:
                hits = _task_match(compiled_kw, row, row["models_csv"])
                if hits:
                    evidence[row["task_id"]] = hits

        selected = (manual | evidence.keys()) - excluded
        sources = {tid: "manual" if tid in manual else "keyword" for tid in selected}
        for tid in selected & manual & evidence.keys():
            sources[tid] = "both"
        if not include_children or not selected:
            return {tid: tid for tid in selected}, sources, evidence

        # Traverse even through intermediate tasks without in-range events.
        # An excluded node blocks inheritance, not independently selected descendants.
        children = defaultdict(list)
        parents = {}
        for tid, pid in conn.execute("SELECT task_id, parent_task_id FROM tasks WHERE parent_task_id IS NOT NULL"):
            if tid not in excluded and pid and tid != pid:
                children[pid].append(tid)
                parents[tid] = pid
        expanded = set(selected)
        frontier = list(selected)
        while frontier:
            for child in children.get(frontier.pop(), ()):
                if child not in expanded:
                    expanded.add(child)
                    frontier.append(child)

        owners = _task_owners(expanded, selected, parents)
        return owners, sources, evidence

    def _query_bundle_backfills(
        self,
        conn,
        manual_task_ids: list[str],
        keyword_query: str | None,
        exclude_task_ids: list[str],
        s_date: str,
        e_date: str,
        use_date_filter: bool,
        include_children: bool = True,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Match historical_backfills rows for a bundle completely separate from usage_events.

        When include_children=True, expands spawned subagent descendants via parent_task_id
        (respecting exclude_task_ids before expansion, consistent with _resolve_bundle_task_ids).
        """
        manual_set = {str(x).strip() for x in (manual_task_ids or []) if str(x).strip()}
        exclude_set = {str(x).strip() for x in (exclude_task_ids or []) if str(x).strip()}
        compiled_kw = compile_query(keyword_query or "")
        where = "WHERE local_date = '' OR local_date BETWEEN ? AND ?" if use_date_filter else ""
        all_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM historical_backfills {where} ORDER BY effective_tokens DESC, updated_at DESC",
                (s_date, e_date) if where else (),
            ).fetchall()
        ]
        by_id = {str(r["task_id"]): r for r in all_rows}
        children_map: dict[str, list[str]] = defaultdict(list)
        if include_children:
            for r in all_rows:
                tid = str(r["task_id"])
                pid = str(r.get("parent_task_id") or "").strip()
                if pid and tid != pid and tid not in exclude_set:
                    children_map[pid].append(tid)

        evidence_map: dict[str, list[Any]] = {}
        selected: set[str] = set()
        for row in all_rows:
            tid = str(row["task_id"])
            if tid in exclude_set:
                continue
            hits = _task_match(compiled_kw, row, row["model_canonical"]) if compiled_kw.branches else []
            if hits:
                evidence_map[tid] = hits
            if tid in manual_set or hits:
                selected.add(tid)

        expanded = set(selected)
        if include_children and selected:
            frontier = list(selected)
            while frontier:
                cur = frontier.pop()
                for child_tid in children_map.get(cur, ()):
                    if child_tid not in expanded and child_tid not in exclude_set:
                        expanded.add(child_tid)
                        frontier.append(child_tid)

        items = [
            {
                **by_id[tid],
                "is_fork_adjusted": bool(by_id[tid]["is_fork_adjusted"]),
                "match_evidence": evidence_map.get(tid, []),
            }
            for tid in expanded
            if tid in by_id
        ]
        items.sort(key=lambda x: (-int(x.get("effective_tokens") or 0), str(x.get("updated_at") or "")), reverse=False)
        summary = {
            "source_kind": "historical_backfill",
            "thread_count": len(items),
            "fork_adjusted_threads": sum(1 for x in items if x["is_fork_adjusted"]),
            "raw_tokens_used": sum(int(x["raw_tokens_used"] or 0) for x in items),
            "deducted_inherited_tokens": sum(int(x["inherited_base_tokens"] or 0) for x in items),
            "effective_tokens": sum(int(x["effective_tokens"] or 0) for x in items),
            "estimated_cost_usd": round(sum(float(x["estimated_cost_usd"] or 0.0) for x in items), 4),
        }
        return summary, items

    def _query_bundle_skydive(
        self,
        conn,
        manual_task_ids: list[str],
        keyword_query: str | None,
        exclude_task_ids: list[str],
        s_date: str,
        e_date: str,
        use_date_filter: bool,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Match read-only Skydive observation tasks/windows separately from exact usage_events."""
        manual_set = {str(x).strip() for x in (manual_task_ids or []) if str(x).strip()}
        exclude_set = {str(x).strip() for x in (exclude_task_ids or []) if str(x).strip()}
        compiled_kw = compile_query(keyword_query or "")

        win_where = "WHERE local_date = '' OR local_date BETWEEN ? AND ?" if use_date_filter else ""
        win_rows = {
            str(r["window_id"]): dict(r)
            for r in conn.execute(
                f"SELECT * FROM skydive_windows {win_where} ORDER BY start_at DESC",
                (s_date, e_date) if win_where else (),
            ).fetchall()
        }
        if not win_rows:
            return None, []

        task_where = "WHERE local_date = '' OR local_date BETWEEN ? AND ?" if use_date_filter else ""
        all_tasks = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM skydive_tasks {task_where} ORDER BY updated_at DESC, wire_bytes DESC",
                (s_date, e_date) if task_where else (),
            ).fetchall()
        ]
        matched_tasks: list[dict[str, Any]] = []
        by_window: dict[str, int] = defaultdict(int)
        for row in all_tasks:
            tid = str(row["task_id"])
            if tid in exclude_set:
                continue
            probe = {
                "task_id": tid,
                "title": row.get("title") or "",
                "project_name": "",
                "workspace_path": row.get("request_preview") or "",
                "sub_agent_name": "skydive",
            }
            hits = _task_match(compiled_kw, probe, "skydive") if compiled_kw.branches else []
            if tid in manual_set or hits:
                matched_tasks.append({**row, "match_evidence": hits})
                by_window[str(row["window_id"])] += 1

        if not matched_tasks:
            return None, []

        matched_windows: list[dict[str, Any]] = []
        tot_delta_share = 0.0
        tot_cash_share = 0.0
        tot_eq_low_share = 0.0
        tot_eq_high_share = 0.0
        tot_win_delta = 0.0
        tot_win_tasks = 0
        for wid, m_cnt in by_window.items():
            w = win_rows.get(wid)
            if not w:
                continue
            w_total = max(1, int(w.get("task_count") or m_cnt))
            ratio = min(1.0, m_cnt / float(w_total))
            sd_pct = float(w.get("skydive_delta_pct") or 0.0)
            tot_win_delta += sd_pct
            tot_win_tasks += w_total
            tot_delta_share += sd_pct * ratio
            tot_cash_share += float(w.get("est_sub_cash_alloc_usd") or 0.0) * ratio
            tot_eq_low_share += float(w.get("est_equiv_usd_low") or 0.0) * ratio
            tot_eq_high_share += float(w.get("est_equiv_usd_high") or 0.0) * ratio
            matched_windows.append(
                {
                    "window_id": wid,
                    "start_at": w.get("start_at"),
                    "end_at": w.get("end_at"),
                    "local_date": w.get("local_date"),
                    "matched_tasks": m_cnt,
                    "window_total_tasks": w_total,
                    "matched_ratio": round(ratio, 4),
                    "history_item_count": int(w.get("history_item_count") or 0),
                    "quota_before_pct": w.get("quota_before_pct"),
                    "quota_after_pct": w.get("quota_after_pct"),
                    "skydive_delta_pct": w.get("skydive_delta_pct"),
                    "est_sub_cash_alloc_usd": round(float(w.get("est_sub_cash_alloc_usd") or 0.0) * ratio, 4),
                    "est_equiv_usd_low": round(float(w.get("est_equiv_usd_low") or 0.0) * ratio, 2),
                    "est_equiv_usd_high": round(float(w.get("est_equiv_usd_high") or 0.0) * ratio, 2),
                    "calibration_note": w.get("calibration_note") or "",
                }
            )

        summary = {
            "source_kind": "quota_delta_est",
            "matched_task_count": len(matched_tasks),
            "window_count": len(matched_windows),
            "window_total_tasks": tot_win_tasks,
            "window_skydive_delta_pct": round(tot_win_delta, 2),
            "attributed_delta_pct": round(tot_delta_share, 2),
            "est_sub_cash_alloc_usd": round(tot_cash_share, 4),
            "est_equiv_usd_low": round(tot_eq_low_share, 2),
            "est_equiv_usd_high": round(tot_eq_high_share, 2),
            "windows": matched_windows,
        }
        return summary, matched_tasks[:200]

    def _compute_monthly_sub_alloc_rates(
        self,
        conn,
        credit_ledger: dict[str, Any],
    ) -> dict[tuple[str, str], tuple[str, float]]:
        """Return per-(account_id, YYYY-MM) fixed subscription cash allocation rates matching Overview & WorkLedger."""
        today_str = _today_local(self.db.timezone_name)
        ver = (self._cache_token(), today_str)
        with self._resp_lock:
            hit = self._resp_cache.get(("monthly_sub_alloc_rates",))
            if hit is not None and hit[0] == ver:
                return hit[1]

        today_d = _parse_ymd(today_str) or date.today()
        pricing = self.db.pricing
        accounts = conn.execute("SELECT account_id, config_json FROM accounts").fetchall()
        sub_cfgs: dict[str, dict[str, Any]] = {}
        for acct in accounts:
            aid = str(acct["account_id"])
            if self.db._is_subscription_account(aid):
                try:
                    sub_cfgs[aid] = json.loads(acct["config_json"] or "{}")
                except Exception:
                    sub_cfgs[aid] = {}
        if not sub_cfgs:
            return {}

        rollup_rows = conn.execute(
            """
            SELECT account_id, substr(local_date, 1, 7) AS ym,
                   MIN(local_date) AS min_d,
                   COALESCE(SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN cost_usd ELSE 0.0 END), 0.0) AS sub_cost,
                   COALESCE(SUM(CASE WHEN pricing_tier = 'subscription_equiv' THEN total_tokens ELSE 0 END), 0) AS sub_tok
            FROM daily_rollup
            GROUP BY account_id, ym
            """
        ).fetchall()

        earliest: dict[str, str] = {}
        pool_cost: dict[tuple[str, str], float] = defaultdict(float)
        pool_tok: dict[tuple[str, str], int] = defaultdict(int)
        acct_yms: dict[str, set[str]] = defaultdict(set)

        for r in rollup_rows:
            aid = str(r["account_id"] or "")
            ym = str(r["ym"] or "")
            md = str(r["min_d"] or "")
            if md and (aid not in earliest or md < earliest[aid]):
                earliest[aid] = md
            if aid in sub_cfgs and len(ym) == 7 and ym[4] == "-":
                pool_cost[(aid, ym)] += float(r["sub_cost"] or 0.0)
                pool_tok[(aid, ym)] += int(r["sub_tok"] or 0)
                acct_yms[aid].add(ym)

        for (src_sub, ds), cov in (credit_ledger.get("credit_by_sub_day") or {}).items():
            if src_sub in sub_cfgs and cov > 1e-12 and len(ds) >= 7:
                if src_sub not in earliest or ds < earliest[src_sub]:
                    earliest[src_sub] = ds
                ym = ds[:7]
                pool_cost[(src_sub, ym)] += float(cov)
                acct_yms[src_sub].add(ym)

        rates: dict[tuple[str, str], tuple[str, float]] = {}
        for aid, cfg_extra in sub_cfgs.items():
            ed = _parse_ymd(earliest.get(aid))
            for ym in acct_yms.get(aid, ()):
                try:
                    y, m = int(ym[:4]), int(ym[5:7])
                    d0 = date(y, m, 1)
                    d1 = min(date(y, m, calendar.monthrange(y, m)[1]), today_d)
                except Exception:
                    continue
                if d0 > today_d:
                    continue
                month_fixed_usd = 0.0
                cur = d0
                while cur <= d1:
                    month_fixed_usd += _daily_subscription_fixed_usd(cfg_extra, cur, today_d, pricing, ed)
                    cur += timedelta(days=1)
                if month_fixed_usd <= 0.0:
                    continue
                pc = pool_cost.get((aid, ym), 0.0)
                pt = pool_tok.get((aid, ym), 0)
                if pc > 1e-12:
                    rates[(aid, ym)] = ("cost", month_fixed_usd / pc)
                elif pt > 0:
                    rates[(aid, ym)] = ("tokens", month_fixed_usd / pt)

        if (self._cache_token(), today_str) == ver:
            with self._resp_lock:
                self._resp_cache[("monthly_sub_alloc_rates",)] = (ver, rates)
        return rates

    def analyze_task_bundle(
        self,
        task_ids: list[str] | None = None,
        keyword_query: str | None = None,
        start_date: str | None = "all",
        end_date: str | None = "all",
        include_children: bool = True,
        bundle_meta: dict[str, Any] | None = None,
        exclude_task_ids: list[str] | None = None,
        task_time_windows: dict[str, Any] | None = None,
        include_historical_backfill: bool = False,
    ) -> dict[str, Any]:
        """Aggregate usage, 5-bucket tokens, and 3-way costs across an ad-hoc or saved bundle of tasks (strictly deduplicated by event_id)."""
        use_date_filter = bool(start_date and start_date != "all") or bool(end_date and end_date != "all")
        s_date, e_date = self._task_range(start_date, end_date) if use_date_filter else ("all", "all")

        eff_exclude = exclude_task_ids if exclude_task_ids is not None else ((bundle_meta or {}).get("exclude_task_ids") or [])
        eff_exclude_list = list(dict.fromkeys(str(x).strip() for x in eff_exclude if str(x).strip()))
        eff_windows_raw = task_time_windows if task_time_windows is not None else ((bundle_meta or {}).get("task_time_windows") or {})
        clean_windows = self.db.sanitize_task_time_windows(eff_windows_raw)

        with self.db.read_conn() as conn:
            credit_ledger = self._compute_credit_ledger(conn)
            acct_names = {
                str(r["account_id"]): str(r["display_name"] or r["account_id"])
                for r in conn.execute("SELECT account_id, display_name FROM accounts").fetchall()
            }
            root_owner, match_source, evidence = self._resolve_bundle_task_ids(
                conn,
                task_ids or [],
                keyword_query,
                include_children=include_children,
                exclude_task_ids=eff_exclude_list,
                s_date=s_date, e_date=e_date,
            )
            expanded_ids = set(root_owner)
            root_ids = set(root_owner.values())
            selection_scope = {
                "timezone": self.db.timezone_name,
                "date_basis": "local_date_inclusive",
                "keyword_scope": "task_in_range",
                "cost_scope": "all_in_range_events_after_time_windows",
                "include_children": include_children,
                "exclusion_priority": "exclude_before_expansion",
            }

            excluded_tasks_meta: list[dict[str, Any]] = []
            if eff_exclude_list:
                ph_ex = ",".join("?" for _ in eff_exclude_list)
                ex_rows = conn.execute(
                    f"SELECT task_id, title, agent_id, project_name, workspace_path FROM tasks WHERE task_id IN ({ph_ex})",
                    eff_exclude_list,
                ).fetchall()
                ex_by_id = {str(r["task_id"]): dict(r) for r in ex_rows}
                for ex_id in eff_exclude_list:
                    info = ex_by_id.get(ex_id) or {}
                    ag = str(info.get("agent_id") or "")
                    excluded_tasks_meta.append(
                        {
                            "task_id": ex_id,
                            "title": (info.get("title") or "").strip() or ex_id,
                            "agent_group": "kimi" if ag in ("kimi-work", "kimi-code") else (ag or "unknown"),
                            "project_name": info.get("project_name") or "未归类工作区",
                            "workspace_path": info.get("workspace_path") or "",
                        }
                    )

            backfill_summary: dict[str, Any] | None = None
            backfill_tasks: list[dict[str, Any]] = []
            skydive_summary: dict[str, Any] | None = None
            skydive_tasks: list[dict[str, Any]] = []
            if include_historical_backfill:
                backfill_summary, backfill_tasks = self._query_bundle_backfills(
                    conn,
                    task_ids or [],
                    keyword_query,
                    eff_exclude_list,
                    s_date,
                    e_date,
                    use_date_filter,
                    include_children=include_children,
                )
                skydive_summary, skydive_tasks = self._query_bundle_skydive(
                    conn,
                    task_ids or [],
                    keyword_query,
                    eff_exclude_list,
                    s_date,
                    e_date,
                    use_date_filter,
                )

            empty_totals = {
                "matched_root_tasks": len(root_ids),
                "total_tasks_with_children": len(expanded_ids),
                "expanded_child_tasks": max(0, len(expanded_ids) - len(root_ids)),
                "excluded_tasks_count": len(eff_exclude_list),
                "time_sliced_tasks_count": len(clean_windows),
                "requests": 0,
                "errors": 0,
                "tool_calls": 0,
                "input_uncached": 0,
                "cache_read": 0,
                "cache_write": 0,
                "output_total": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "cache_hit_rate": 0.0,
                "cache_savings_usd": 0.0,
                "api_cash_usd": 0.0,
                "credit_covered_usd": 0.0,
                "sub_equiv_usd": 0.0,
                "sub_cash_alloc_usd": 0.0,
                "total_cash_usd": 0.0,
                "sub_roi_multiple": None,
                "net_savings_usd": 0.0,
                "total_equiv_usd": 0.0,
                "conversation_tokens": 0,
                "overhead_tokens": 0,
                "overhead_ratio": 0.0,
                "total_llm_duration_ms": 0,
                "first_active_at": None,
                "last_active_at": None,
                "active_days": 0,
            }
            if not expanded_ids:
                return {
                    "bundle": bundle_meta,
                    "selection_scope": selection_scope,
                    "range": {"start_date": s_date, "end_date": e_date},
                    "exchange_rate_cny_per_usd": self.db.pricing.fx,
                    "keywords": self._split_keywords(keyword_query),
                    "exclude_task_ids": eff_exclude_list,
                    "excluded_tasks": excluded_tasks_meta,
                    "task_time_windows": clean_windows,
                    "totals": empty_totals,
                    "by_agent": [],
                    "by_model": [],
                    "daily_series": [],
                    "tasks": [],
                    "backfill_summary": backfill_summary,
                    "backfill_tasks": backfill_tasks,
                    "skydive_summary": skydive_summary,
                    "skydive_tasks": skydive_tasks,
                }

            ph = ",".join("?" for _ in expanded_ids)
            task_meta_rows = conn.execute(
                f"SELECT * FROM tasks WHERE task_id IN ({ph})",
                list(expanded_ids),
            ).fetchall()
            task_meta = {str(r["task_id"]): dict(r) for r in task_meta_rows}

            # A child-specific window overrides inherited limits, through any depth.
            effective_windows = {}
            if clean_windows:
                for tid, owner in root_owner.items():
                    cur = tid
                    trail = []
                    while cur != owner and cur not in clean_windows and cur not in effective_windows:
                        trail.append(cur)
                        cur = task_meta[cur]["parent_task_id"]
                    window = clean_windows.get(cur) or effective_windows.get(cur)
                    effective_windows[cur] = window
                    for child in trail:
                        effective_windows[child] = window

            ev_where = f"e.task_id IN ({ph})"
            ev_params: list[Any] = list(expanded_ids)
            if use_date_filter:
                ev_where += " AND e.local_date BETWEEN ? AND ?"
                ev_params.extend([s_date, e_date])

            ev_rows = conn.execute(
                f"""
                SELECT e.event_id, e.task_id, e.agent_id, e.sub_agent_name, e.account_id,
                       e.provider, e.model_canonical, e.call_category,
                       e.input_uncached, e.cache_read, e.cache_write, e.output_total,
                       e.reasoning_tokens, e.total_tokens, e.duration_ms,
                       e.status, e.tool_calls_count, e.cost_usd, e.cache_savings_usd,
                       e.pricing_tier, e.occurred_at, e.local_date
                FROM usage_events e
                WHERE {ev_where}
                ORDER BY e.occurred_at ASC
                """,
                ev_params,
            ).fetchall()

            ev_split = credit_ledger["event_split"]
            ev_grants = credit_ledger.get("event_grant_allocations") or {}
            sub_alloc_rates = self._compute_monthly_sub_alloc_rates(conn, credit_ledger)
            seen_events: set[str] = set()
            used_tasks: set[str] = set()
            totals = dict(empty_totals)
            active_days_set: set[str] = set()
            by_agent: dict[str, dict[str, Any]] = {}
            by_model: dict[tuple[str, str, str], dict[str, Any]] = {}
            by_day: dict[str, dict[str, Any]] = {}
            by_task: dict[str, dict[str, Any]] = {}

            for r in ev_rows:
                eid = str(r["event_id"])
                if eid in seen_events:
                    continue
                seen_events.add(eid)

                tid = str(r["task_id"])
                owner_tid = root_owner.get(tid, tid)
                occ = str(r["occurred_at"] or "")
                tw = effective_windows.get(tid)
                if tw:
                    sa = tw.get("start_at")
                    ea = tw.get("end_at")
                    if sa and (not occ or occ < sa):
                        continue
                    if ea and (not occ or occ > ea):
                        continue
                used_tasks.add(tid)
                ag_raw = str(r["agent_id"] or "")
                ag_group = "kimi" if ag_raw in ("kimi-work", "kimi-code") else ag_raw
                aid = str(r["account_id"] or "")
                model = str(r["model_canonical"] or "unknown")
                ld = str(r["local_date"] or "")
                in_u = int(r["input_uncached"] or 0)
                cr = int(r["cache_read"] or 0)
                cw = int(r["cache_write"] or 0)
                out_t = int(r["output_total"] or 0)
                reas = int(r["reasoning_tokens"] or 0)
                tot = int(r["total_tokens"] or 0)
                dur = int(r["duration_ms"] or 0) if r["duration_ms"] is not None else 0
                tcalls = int(r["tool_calls_count"] or 0)
                sav = float(r["cache_savings_usd"] or 0.0)
                cost = float(r["cost_usd"] or 0.0)
                tier = str(r["pricing_tier"] or "standard")

                if tier == "subscription_equiv":
                    api_cash, cred_cov, sub_eq = 0.0, 0.0, cost
                    rate_info = sub_alloc_rates.get((aid, ld[:7])) if ld else None
                    if rate_info:
                        rmode, rval = rate_info
                        sub_cash = (cost * rval) if rmode == "cost" else (tot * rval)
                    else:
                        sub_cash = 0.0
                else:
                    sp = ev_split.get(eid)
                    if sp is not None:
                        cred_cov, api_cash, _ = sp
                        sub_eq = 0.0
                    else:
                        cred_cov, api_cash, sub_eq = 0.0, cost, 0.0
                    sub_cash = 0.0
                    if cred_cov > 1e-12 and ld:
                        ym = ld[:7]
                        for g in ev_grants.get(eid, ()):
                            if g.source_subscription:
                                rinfo = sub_alloc_rates.get((g.source_subscription, ym))
                                if rinfo and rinfo[0] == "cost":
                                    sub_cash += micro_to_usd(g.covered_micro) * rinfo[1]

                totals["requests"] += 1
                if r["status"] != "ok":
                    totals["errors"] += 1
                totals["tool_calls"] += tcalls
                totals["input_uncached"] += in_u
                totals["cache_read"] += cr
                totals["cache_write"] += cw
                totals["output_total"] += out_t
                totals["reasoning_tokens"] += reas
                totals["total_tokens"] += tot
                totals["cache_savings_usd"] += sav
                totals["api_cash_usd"] += api_cash
                totals["credit_covered_usd"] += cred_cov
                totals["sub_equiv_usd"] += sub_eq
                totals["sub_cash_alloc_usd"] += sub_cash
                totals["total_equiv_usd"] += cost
                totals["total_llm_duration_ms"] += dur
                if r["call_category"] == "conversation":
                    totals["conversation_tokens"] += tot
                else:
                    totals["overhead_tokens"] += tot
                if ld:
                    active_days_set.add(ld)
                if occ:
                    if not totals["first_active_at"] or occ < totals["first_active_at"]:
                        totals["first_active_at"] = occ
                    if not totals["last_active_at"] or occ > totals["last_active_at"]:
                        totals["last_active_at"] = occ

                # Agent roll-up
                ag_slot = by_agent.get(ag_group)
                if not ag_slot:
                    ag_slot = {
                        "agent_group": ag_group,
                        "task_ids": set(),
                        "requests": 0,
                        "input_uncached": 0,
                        "cache_read": 0,
                        "total_tokens": 0,
                        "api_cash_usd": 0.0,
                        "credit_covered_usd": 0.0,
                        "sub_equiv_usd": 0.0,
                        "sub_cash_alloc_usd": 0.0,
                        "total_equiv_usd": 0.0,
                    }
                    by_agent[ag_group] = ag_slot
                ag_slot["task_ids"].add(owner_tid)
                ag_slot["requests"] += 1
                ag_slot["input_uncached"] += in_u
                ag_slot["cache_read"] += cr
                ag_slot["total_tokens"] += tot
                ag_slot["api_cash_usd"] += api_cash
                ag_slot["credit_covered_usd"] += cred_cov
                ag_slot["sub_equiv_usd"] += sub_eq
                ag_slot["sub_cash_alloc_usd"] += sub_cash
                ag_slot["total_equiv_usd"] += cost

                # Model + Agent + Account roll-up
                mkey = (model, ag_group, aid)
                m_slot = by_model.get(mkey)
                if not m_slot:
                    m_slot = {
                        "model": model,
                        "agent_group": ag_group,
                        "account_id": aid,
                        "account_name": acct_names.get(aid, aid or str(r["provider"] or "unknown")),
                        "requests": 0,
                        "input_uncached": 0,
                        "cache_read": 0,
                        "output_total": 0,
                        "total_tokens": 0,
                        "api_cash_usd": 0.0,
                        "credit_covered_usd": 0.0,
                        "sub_equiv_usd": 0.0,
                        "sub_cash_alloc_usd": 0.0,
                        "total_equiv_usd": 0.0,
                    }
                    by_model[mkey] = m_slot
                m_slot["requests"] += 1
                m_slot["input_uncached"] += in_u
                m_slot["cache_read"] += cr
                m_slot["output_total"] += out_t
                m_slot["total_tokens"] += tot
                m_slot["api_cash_usd"] += api_cash
                m_slot["credit_covered_usd"] += cred_cov
                m_slot["sub_equiv_usd"] += sub_eq
                m_slot["sub_cash_alloc_usd"] += sub_cash
                m_slot["total_equiv_usd"] += cost

                # Daily roll-up
                if ld:
                    d_slot = by_day.get(ld)
                    if not d_slot:
                        d_slot = {
                            "date": ld,
                            "requests": 0,
                            "total_tokens": 0,
                            "api_cash_usd": 0.0,
                            "credit_covered_usd": 0.0,
                            "sub_equiv_usd": 0.0,
                            "sub_cash_alloc_usd": 0.0,
                            "total_equiv_usd": 0.0,
                        }
                        by_day[ld] = d_slot
                    d_slot["requests"] += 1
                    d_slot["total_tokens"] += tot
                    d_slot["api_cash_usd"] += api_cash
                    d_slot["credit_covered_usd"] += cred_cov
                    d_slot["sub_equiv_usd"] += sub_eq
                    d_slot["sub_cash_alloc_usd"] += sub_cash
                    d_slot["total_equiv_usd"] += cost

                # Owner task roll-up (child tasks fold cleanly into matched root parent)
                t_slot = by_task.get(owner_tid)
                if not t_slot:
                    tm = task_meta.get(owner_tid) or {}
                    t_ag = str(tm.get("agent_id") or ag_raw)
                    t_slot = {
                        "task_id": owner_tid,
                        "title": (tm.get("title") or "").strip() or owner_tid,
                        "agent_id": t_ag,
                        "agent_group": "kimi" if t_ag in ("kimi-work", "kimi-code") else t_ag,
                        "sub_agent_name": tm.get("sub_agent_name") or r["sub_agent_name"],
                        "project_name": tm.get("project_name") or "未归类工作区",
                        "workspace_path": tm.get("workspace_path") or "",
                        "match_source": match_source.get(owner_tid, "manual"),
                        "time_window": clean_windows.get(owner_tid),
                        "child_ids": set(),
                        "models": set(),
                        "requests": 0,
                        "input_uncached": 0,
                        "cache_read": 0,
                        "total_tokens": 0,
                        "api_cash_usd": 0.0,
                        "credit_covered_usd": 0.0,
                        "sub_equiv_usd": 0.0,
                        "sub_cash_alloc_usd": 0.0,
                        "total_equiv_usd": 0.0,
                        "first_active_at": occ,
                        "last_active_at": occ,
                    }
                    by_task[owner_tid] = t_slot
                if tid != owner_tid:
                    t_slot["child_ids"].add(tid)
                t_slot["models"].add(model)
                t_slot["requests"] += 1
                t_slot["input_uncached"] += in_u
                t_slot["cache_read"] += cr
                t_slot["total_tokens"] += tot
                t_slot["api_cash_usd"] += api_cash
                t_slot["credit_covered_usd"] += cred_cov
                t_slot["sub_equiv_usd"] += sub_eq
                t_slot["sub_cash_alloc_usd"] += sub_cash
                t_slot["total_equiv_usd"] += cost
                if occ and (not t_slot["first_active_at"] or occ < t_slot["first_active_at"]):
                    t_slot["first_active_at"] = occ
                if occ and (not t_slot["last_active_at"] or occ > t_slot["last_active_at"]):
                    t_slot["last_active_at"] = occ

            # Match counts describe the rows actually billed in this slice.
            totals["matched_root_tasks"] = len(by_task)
            totals["expanded_child_tasks"] = sum(len(row["child_ids"]) for row in by_task.values())
            # A displayed owner may have no events of its own after window filtering.
            totals["total_tasks_with_children"] = len(used_tasks)
            tot_tok = totals["total_tokens"]
            totals["cache_hit_rate"] = _safe_cache_rate(totals["input_uncached"], totals["cache_read"])
            totals["overhead_ratio"] = round((totals["overhead_tokens"] / tot_tok) * 100.0, 2) if tot_tok > 0 else 0.0
            raw_api_cash = totals["api_cash_usd"]
            raw_cred_cov = totals["credit_covered_usd"]
            raw_sub_eq = totals["sub_equiv_usd"]
            raw_sub_cash = totals["sub_cash_alloc_usd"]
            raw_sub_shadow = raw_sub_eq + raw_cred_cov
            totals["cache_savings_usd"] = round(totals["cache_savings_usd"], 4)
            totals["api_cash_usd"] = round(raw_api_cash, 4)
            totals["credit_covered_usd"] = round(raw_cred_cov, 4)
            totals["sub_equiv_usd"] = round(raw_sub_eq, 4)
            totals["sub_cash_alloc_usd"] = round(raw_sub_cash, 4)
            totals["total_cash_usd"] = round(raw_api_cash + raw_sub_cash, 4)
            totals["sub_roi_multiple"] = round(raw_sub_shadow / raw_sub_cash, 2) if raw_sub_cash > 0.01 else None
            totals["net_savings_usd"] = round(raw_sub_shadow - raw_sub_cash, 4) if raw_sub_cash > 0.0 else 0.0
            totals["total_equiv_usd"] = round(totals["total_equiv_usd"], 4)
            totals["active_days"] = len(active_days_set)

            agents_out = []
            for a in sorted(by_agent.values(), key=lambda x: (-x["total_tokens"], -x["total_equiv_usd"])):
                ag_sub_shadow = a["sub_equiv_usd"] + a["credit_covered_usd"]
                ag_sub_cash = a["sub_cash_alloc_usd"]
                agents_out.append(
                    {
                        "agent_group": a["agent_group"],
                        "tasks": len(a["task_ids"]),
                        "requests": a["requests"],
                        "total_tokens": a["total_tokens"],
                        "share_tokens_pct": round((a["total_tokens"] / tot_tok) * 100.0, 1) if tot_tok > 0 else 0.0,
                        "cache_hit_rate": _safe_cache_rate(a["input_uncached"], a["cache_read"]),
                        "api_cash_usd": round(a["api_cash_usd"], 4),
                        "credit_covered_usd": round(a["credit_covered_usd"], 4),
                        "sub_equiv_usd": round(a["sub_equiv_usd"], 4),
                        "sub_cash_alloc_usd": round(ag_sub_cash, 4),
                        "total_cash_usd": round(a["api_cash_usd"] + ag_sub_cash, 4),
                        "sub_roi_multiple": round(ag_sub_shadow / ag_sub_cash, 2) if ag_sub_cash > 0.01 else None,
                        "total_equiv_usd": round(a["total_equiv_usd"], 4),
                    }
                )

            models_out = []
            for m in sorted(by_model.values(), key=lambda x: (-x["total_equiv_usd"], -x["total_tokens"])):
                models_out.append(
                    {
                        "model": m["model"],
                        "agent_group": m["agent_group"],
                        "account_id": m["account_id"],
                        "account_name": m["account_name"],
                        "requests": m["requests"],
                        "total_tokens": m["total_tokens"],
                        "output_total": m["output_total"],
                        "cache_hit_rate": _safe_cache_rate(m["input_uncached"], m["cache_read"]),
                        "api_cash_usd": round(m["api_cash_usd"], 4),
                        "credit_covered_usd": round(m["credit_covered_usd"], 4),
                        "sub_equiv_usd": round(m["sub_equiv_usd"], 4),
                        "sub_cash_alloc_usd": round(m["sub_cash_alloc_usd"], 4),
                        "total_cash_usd": round(m["api_cash_usd"] + m["sub_cash_alloc_usd"], 4),
                        "total_equiv_usd": round(m["total_equiv_usd"], 4),
                    }
                )

            daily_out = [
                {
                    "date": d["date"],
                    "requests": d["requests"],
                    "total_tokens": d["total_tokens"],
                    "api_cash_usd": round(d["api_cash_usd"], 4),
                    "credit_covered_usd": round(d["credit_covered_usd"], 4),
                    "sub_equiv_usd": round(d["sub_equiv_usd"], 4),
                    "sub_cash_alloc_usd": round(d["sub_cash_alloc_usd"], 4),
                    "total_cash_usd": round(d["api_cash_usd"] + d["sub_cash_alloc_usd"], 4),
                    "total_equiv_usd": round(d["total_equiv_usd"], 4),
                }
                for d in sorted(by_day.values(), key=lambda x: x["date"])
            ]

            tasks_out = []
            for t in sorted(by_task.values(), key=lambda x: (-x["total_tokens"], -x["total_equiv_usd"])):
                tasks_out.append(
                    {
                        "task_id": t["task_id"],
                        "title": t["title"],
                        "agent_id": t["agent_id"],
                        "agent_group": t["agent_group"],
                        "sub_agent_name": t["sub_agent_name"],
                        "project_name": t["project_name"],
                        "workspace_path": t["workspace_path"],
                        "match_source": t["match_source"],
                        "match_evidence": evidence.get(t["task_id"], []),
                        "children": [
                            {"task_id": child, "match_source": match_source.get(child, "inherited"),
                             "match_evidence": evidence.get(child, []), "time_window": effective_windows.get(child)}
                            for child in sorted(t["child_ids"])
                        ],
                        "time_window": t["time_window"],
                        "child_count": len(t["child_ids"]),
                        "models": sorted(t["models"]),
                        "requests": t["requests"],
                        "total_tokens": t["total_tokens"],
                        "share_tokens_pct": round((t["total_tokens"] / tot_tok) * 100.0, 1) if tot_tok > 0 else 0.0,
                        "cache_hit_rate": _safe_cache_rate(t["input_uncached"], t["cache_read"]),
                        "api_cash_usd": round(t["api_cash_usd"], 4),
                        "credit_covered_usd": round(t["credit_covered_usd"], 4),
                        "sub_equiv_usd": round(t["sub_equiv_usd"], 4),
                        "sub_cash_alloc_usd": round(t["sub_cash_alloc_usd"], 4),
                        "total_cash_usd": round(t["api_cash_usd"] + t["sub_cash_alloc_usd"], 4),
                        "total_equiv_usd": round(t["total_equiv_usd"], 4),
                        "first_active_at": t["first_active_at"],
                        "last_active_at": t["last_active_at"],
                    }
                )

            return {
                "bundle": bundle_meta,
                "selection_scope": selection_scope,
                "range": {"start_date": s_date, "end_date": e_date},
                "exchange_rate_cny_per_usd": self.db.pricing.fx,
                "keywords": self._split_keywords(keyword_query),
                "exclude_task_ids": eff_exclude_list,
                "excluded_tasks": excluded_tasks_meta,
                "task_time_windows": clean_windows,
                "totals": totals,
                "by_agent": agents_out,
                "by_model": models_out,
                "daily_series": daily_out,
                "tasks": tasks_out,
                "backfill_summary": backfill_summary,
                "backfill_tasks": backfill_tasks,
                "skydive_summary": skydive_summary,
                "skydive_tasks": skydive_tasks,
            }

    def list_bundles_with_stats(self, include_stats: bool = True) -> list[dict[str, Any]]:
        """List all saved task bundles with cached quick-summary metrics."""
        bundles = self.db.list_task_bundles()
        if not include_stats:
            return [
                {
                    **b,
                    "matched_tasks": len(b.get("task_ids") or []),
                    "excluded_count": len(b.get("exclude_task_ids") or []),
                    "sliced_count": len(b.get("task_time_windows") or {}),
                    "total_tokens": 0,
                    "requests": 0,
                    "api_cash_usd": 0.0,
                    "credit_covered_usd": 0.0,
                    "sub_equiv_usd": 0.0,
                    "sub_cash_alloc_usd": 0.0,
                    "total_cash_usd": 0.0,
                    "total_equiv_usd": 0.0,
                    "agents": [],
                }
                for b in bundles
            ]
        b_tok = self._cache_token()
        cached = self._cache_get("bundles_with_stats", b_tok)
        if cached is not None:
            return cached
        out = []
        for b in bundles:
            res = self.analyze_task_bundle(
                task_ids=b["task_ids"],
                keyword_query=b["keyword_query"],
                start_date="all",
                end_date="all",
                include_children=True,
                bundle_meta=b,
                exclude_task_ids=b.get("exclude_task_ids"),
                task_time_windows=b.get("task_time_windows"),
            )
            t = res["totals"]
            out.append(
                {
                    **b,
                    "matched_tasks": t["matched_root_tasks"],
                    "excluded_count": len(b.get("exclude_task_ids") or []),
                    "sliced_count": len(b.get("task_time_windows") or {}),
                    "total_tokens": t["total_tokens"],
                    "requests": t["requests"],
                    "api_cash_usd": t["api_cash_usd"],
                    "credit_covered_usd": t["credit_covered_usd"],
                    "sub_equiv_usd": t["sub_equiv_usd"],
                    "sub_cash_alloc_usd": t["sub_cash_alloc_usd"],
                    "total_cash_usd": t["total_cash_usd"],
                    "total_equiv_usd": t["total_equiv_usd"],
                    "agents": [a["agent_group"] for a in res["by_agent"]],
                }
            )
        return self._cache_set("bundles_with_stats", out, expected_token=b_tok)

    def export_csv(self, start_date: str | None = None, end_date: str | None = None) -> str:
        s_date, e_date = self.resolve_range(start_date, end_date)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "date", "agent_id", "sub_agent_name", "model", "call_category",
            "requests", "input_uncached", "cache_read", "cache_write",
            "output_total", "reasoning_tokens", "total_tokens",
            "cache_hit_rate_pct", "cost_usd", "cache_savings_usd",
        ])
        with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT local_date, agent_id, COALESCE(sub_agent_name, '') AS sub_agent,
                       model_canonical, call_category,
                       COUNT(*) AS reqs,
                       SUM(input_uncached) AS in_u, SUM(cache_read) AS cr,
                       SUM(cache_write) AS cw, SUM(output_total) AS out_t,
                       SUM(reasoning_tokens) AS reas, SUM(total_tokens) AS tot,
                       SUM(cost_usd) AS cost, SUM(cache_savings_usd) AS sav
                FROM usage_events
                WHERE local_date BETWEEN ? AND ?
                GROUP BY local_date, agent_id, sub_agent, model_canonical, call_category
                ORDER BY local_date DESC, tot DESC
                """,
                (s_date, e_date),
            ).fetchall()
            for r in rows:
                in_u = int(r["in_u"] or 0)
                cr = int(r["cr"] or 0)
                writer.writerow([
                    r["local_date"], r["agent_id"], r["sub_agent"], r["model_canonical"], r["call_category"],
                    int(r["reqs"] or 0), in_u, cr, int(r["cw"] or 0),
                    int(r["out_t"] or 0), int(r["reas"] or 0), int(r["tot"] or 0),
                    _safe_cache_rate(in_u, cr), round(float(r["cost"] or 0.0), 6), round(float(r["sav"] or 0.0), 6),
                ])
        return buf.getvalue()
