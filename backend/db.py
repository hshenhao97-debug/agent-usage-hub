"""SQLite WAL storage layer with idempotent event ingestion and cursor management."""
from __future__ import annotations

import json
import sqlite3
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
import re
from typing import Any, Iterator

from .billing import compute_config_hashes
from .config import ensure_runtime_files, format_utc, get_zone, normalize_project_name, parse_iso_utc, to_local_date_hour
from .models import (
    AgentUpsert,
    CollectorHeartbeatIn,
    IngestBatchRequest,
    QuotaSnapshotIn,
    TaskUpsert,
    UsageEventIn,
)
from .pricing import PricingEngine
from .quota_evidence import evaluate_quota_snapshot, parse_strict_iso_utc
from .provider_directory import (
    AGENT_DIRECTORY,
    is_subscription_account_record,
    normalize_provider_platform,
)

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = OFF;
PRAGMA busy_timeout = 15000;

CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    platform TEXT NOT NULL,
    host_id TEXT NOT NULL DEFAULT 'local',
    status TEXT NOT NULL DEFAULT 'idle',
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    sub_agent_id TEXT,
    sub_agent_name TEXT,
    trigger_source TEXT NOT NULL DEFAULT 'user',
    parent_task_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'idle',
    active_model TEXT,
    workspace_path TEXT,
    project_name TEXT NOT NULL DEFAULT '未归类工作区',
    compaction_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    last_active_at TEXT NOT NULL,
    ended_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_tasks_agent_active ON tasks(agent_id, last_active_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_name);

CREATE TABLE IF NOT EXISTS usage_events (
    event_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    sub_agent_id TEXT,
    sub_agent_name TEXT,
    task_id TEXT NOT NULL,
    account_id TEXT,
    provider TEXT NOT NULL DEFAULT 'unknown',
    model_raw TEXT NOT NULL,
    model_canonical TEXT NOT NULL,
    call_category TEXT NOT NULL DEFAULT 'conversation',
    thinking_effort TEXT,
    turn_index INTEGER,
    input_uncached INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0,
    cache_write INTEGER NOT NULL DEFAULT 0,
    output_total INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    context_tokens INTEGER,
    context_window INTEGER,
    duration_ms INTEGER,
    duration_quality TEXT NOT NULL DEFAULT 'unavailable',
    ttft_ms INTEGER,
    decode_tps REAL,
    status TEXT NOT NULL DEFAULT 'ok',
    stop_reason TEXT,
    error_message TEXT,
    tool_calls_count INTEGER NOT NULL DEFAULT 0,
    tool_names_json TEXT NOT NULL DEFAULT '[]',
    cost_usd REAL NOT NULL DEFAULT 0.0,
    reported_cost_usd REAL,
    cost_source TEXT NOT NULL DEFAULT 'rate_card',
    cache_savings_usd REAL NOT NULL DEFAULT 0.0,
    pricing_tier TEXT NOT NULL DEFAULT 'standard',
    occurred_at TEXT NOT NULL,
    local_date TEXT NOT NULL,
    local_hour INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_occurred ON usage_events(occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_local_date_agent ON usage_events(local_date, agent_id);
CREATE INDEX IF NOT EXISTS idx_events_task_time ON usage_events(task_id, occurred_at ASC);
CREATE INDEX IF NOT EXISTS idx_events_model_date ON usage_events(model_canonical, local_date);
CREATE INDEX IF NOT EXISTS idx_events_account_date ON usage_events(account_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_account_local_date ON usage_events(account_id, local_date);
CREATE INDEX IF NOT EXISTS idx_events_zero_cache_heavy ON usage_events(local_date, task_id, occurred_at) WHERE input_uncached >= 20000 AND cache_read = 0;
CREATE INDEX IF NOT EXISTS idx_events_input_spike_v2 ON usage_events(local_date, input_uncached DESC, task_id, agent_id, model_canonical, cost_usd, occurred_at) WHERE input_uncached >= 50000;
CREATE INDEX IF NOT EXISTS idx_events_ag_dup_v2 ON usage_events(occurred_at, model_raw, input_uncached, cache_read, output_total, tool_calls_count, task_id, local_date) WHERE agent_id = 'antigravity' AND total_tokens > 0 AND call_category != 'subagent' AND (sub_agent_name IS NULL OR sub_agent_name = '');
CREATE INDEX IF NOT EXISTS idx_events_model_effort ON usage_events(local_date, agent_id, model_canonical, thinking_effort) WHERE thinking_effort IS NOT NULL AND thinking_effort != '';

CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    display_name TEXT NOT NULL,
    plan_type TEXT NOT NULL DEFAULT 'payg',
    billing_mode TEXT NOT NULL DEFAULT 'budget_estimate',
    currency TEXT NOT NULL DEFAULT 'USD',
    monthly_budget REAL,
    linked_agents_json TEXT NOT NULL DEFAULT '[]',
    quota_source TEXT NOT NULL DEFAULT 'budget_estimate',
    config_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS quota_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    window_name TEXT NOT NULL,
    used_value REAL NOT NULL DEFAULT 0.0,
    limit_value REAL,
    remaining_value REAL,
    unit TEXT NOT NULL DEFAULT 'percent',
    burn_rate_per_hour REAL,
    estimated_depletion_at TEXT,
    resets_at TEXT,
    source_kind TEXT NOT NULL DEFAULT 'local_estimate',
    observed_at TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_quota_acct_win_time ON quota_snapshots(account_id, window_name, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_quota_acct_win_time_id ON quota_snapshots(account_id, window_name, observed_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS quota_latest (
    account_id TEXT NOT NULL,
    window_name TEXT NOT NULL,
    snapshot_id INTEGER NOT NULL DEFAULT 0,
    used_value REAL NOT NULL DEFAULT 0.0,
    limit_value REAL,
    remaining_value REAL,
    unit TEXT NOT NULL DEFAULT 'percent',
    burn_rate_per_hour REAL,
    estimated_depletion_at TEXT,
    resets_at TEXT,
    source_kind TEXT NOT NULL DEFAULT 'local_estimate',
    observed_at TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (account_id, window_name)
);

CREATE TABLE IF NOT EXISTS daily_rollup (
    local_date TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    sub_agent_key TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT 'unknown',
    model_canonical TEXT NOT NULL,
    call_category TEXT NOT NULL DEFAULT 'conversation',
    pricing_tier TEXT NOT NULL DEFAULT 'standard',
    cost_source TEXT NOT NULL DEFAULT 'rate_card',
    req_count INTEGER NOT NULL DEFAULT 0,
    err_count INTEGER NOT NULL DEFAULT 0,
    input_uncached INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0,
    cache_write INTEGER NOT NULL DEFAULT 0,
    output_total INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    cache_savings_usd REAL NOT NULL DEFAULT 0.0,
    duration_sum_ms INTEGER NOT NULL DEFAULT 0,
    duration_cnt INTEGER NOT NULL DEFAULT 0,
    tps_sum REAL NOT NULL DEFAULT 0.0,
    tps_cnt INTEGER NOT NULL DEFAULT 0,
    slow_reqs INTEGER NOT NULL DEFAULT 0,
    slow_dur_sum_ms INTEGER NOT NULL DEFAULT 0,
    slow_tps_sum REAL NOT NULL DEFAULT 0.0,
    slow_tps_cnt INTEGER NOT NULL DEFAULT 0,
    slow_tokens INTEGER NOT NULL DEFAULT 0,
    last_occurred_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (local_date, agent_id, sub_agent_key, account_id, provider, model_canonical, call_category, pricing_tier, cost_source)
);

CREATE INDEX IF NOT EXISTS idx_daily_rollup_date_agent ON daily_rollup(local_date, agent_id);
CREATE INDEX IF NOT EXISTS idx_daily_rollup_acct_date ON daily_rollup(account_id, local_date);
CREATE INDEX IF NOT EXISTS idx_daily_rollup_model_date ON daily_rollup(model_canonical, local_date);

CREATE TABLE IF NOT EXISTS task_daily_rollup (
    task_id TEXT NOT NULL,
    local_date TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    model_canonical TEXT NOT NULL,
    pricing_tier TEXT NOT NULL DEFAULT 'standard',
    req_count INTEGER NOT NULL DEFAULT 0,
    err_count INTEGER NOT NULL DEFAULT 0,
    input_uncached INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0,
    cache_write INTEGER NOT NULL DEFAULT 0,
    output_total INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    overhead_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    cache_savings_usd REAL NOT NULL DEFAULT 0.0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    max_context_tokens INTEGER NOT NULL DEFAULT 0,
    max_context_fill_pct REAL NOT NULL DEFAULT 0.0,
    overkill_reqs INTEGER NOT NULL DEFAULT 0,
    overkill_tokens INTEGER NOT NULL DEFAULT 0,
    overkill_cost_usd REAL NOT NULL DEFAULT 0.0,
    first_occurred_at TEXT NOT NULL DEFAULT '',
    last_occurred_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (task_id, local_date, agent_id, account_id, model_canonical, pricing_tier)
);

CREATE INDEX IF NOT EXISTS idx_tdr_date_agent ON task_daily_rollup(local_date, agent_id);
CREATE INDEX IF NOT EXISTS idx_tdr_task ON task_daily_rollup(task_id);

CREATE TABLE IF NOT EXISTS daily_ctx_rollup (
    local_date TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    ctx_bucket TEXT NOT NULL,
    req_count INTEGER NOT NULL DEFAULT 0,
    input_uncached INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0,
    duration_sum_ms INTEGER NOT NULL DEFAULT 0,
    duration_cnt INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (local_date, agent_id, ctx_bucket)
);

CREATE TABLE IF NOT EXISTS task_activity_daily (
    task_id TEXT NOT NULL, local_date TEXT NOT NULL, active_duration_ms INTEGER NOT NULL DEFAULT 0,
    first_active_ms INTEGER, last_active_ms INTEGER, last_event_ms INTEGER,
    tail_start_ms INTEGER, tail_end_ms INTEGER, PRIMARY KEY(task_id, local_date)
);
CREATE TABLE IF NOT EXISTS task_activity_intervals (
    task_id TEXT NOT NULL, local_date TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
    PRIMARY KEY(task_id, local_date, start_ms, end_ms), CHECK(start_ms < end_ms)
);
CREATE INDEX IF NOT EXISTS idx_activity_date_start ON task_activity_intervals(local_date, start_ms, end_ms);
CREATE INDEX IF NOT EXISTS idx_activity_date ON task_activity_daily(local_date);
CREATE TABLE IF NOT EXISTS global_activity_daily (
    local_date TEXT PRIMARY KEY, active_duration_ms INTEGER NOT NULL DEFAULT 0,
    task_active_sum_ms INTEGER NOT NULL DEFAULT 0, first_active_ms INTEGER, last_active_ms INTEGER
);
CREATE TABLE IF NOT EXISTS quota_source_latest (
    account_id TEXT NOT NULL, window_name TEXT NOT NULL, source_kind TEXT NOT NULL,
    used_value REAL, limit_value REAL, remaining_value REAL, unit TEXT, burn_rate_per_hour REAL,
    estimated_depletion_at TEXT, resets_at TEXT, observed_at TEXT, received_at TEXT,
    evidence_state TEXT NOT NULL DEFAULT 'stable', evidence_reason TEXT, extra_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(account_id, window_name, source_kind)
);

CREATE TABLE IF NOT EXISTS collector_cursors (
    cursor_key TEXT PRIMARY KEY,
    cursor_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collector_heartbeats (
    adapter_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'ok',
    last_sync_at TEXT NOT NULL,
    events_ingested INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS task_bundles (
    bundle_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    task_ids_json TEXT NOT NULL DEFAULT '[]',
    exclude_task_ids_json TEXT NOT NULL DEFAULT '[]',
    task_time_windows_json TEXT NOT NULL DEFAULT '{}',
    keyword_query TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS historical_backfills (
    task_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'historical_backfill',
    raw_tokens_used INTEGER NOT NULL DEFAULT 0,
    inherited_base_tokens INTEGER NOT NULL DEFAULT 0,
    effective_tokens INTEGER NOT NULL DEFAULT 0,
    is_fork_adjusted INTEGER NOT NULL DEFAULT 0,
    fork_parent_task_id TEXT,
    model_raw TEXT NOT NULL DEFAULT 'unknown',
    model_canonical TEXT NOT NULL DEFAULT 'unknown',
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    title TEXT NOT NULL DEFAULT '',
    workspace_path TEXT,
    project_name TEXT NOT NULL DEFAULT '未归类工作区',
    parent_task_id TEXT,
    trigger_source TEXT NOT NULL DEFAULT 'user',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    local_date TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_backfills_agent_date ON historical_backfills(agent_id, local_date);
CREATE INDEX IF NOT EXISTS idx_backfills_project ON historical_backfills(project_name);

CREATE TABLE IF NOT EXISTS skydive_windows (
    window_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    scope_id TEXT NOT NULL DEFAULT 'default',
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    local_date TEXT NOT NULL,
    task_count INTEGER NOT NULL DEFAULT 0,
    history_item_count INTEGER NOT NULL DEFAULT 0,
    kinds_json TEXT NOT NULL DEFAULT '{}',
    quota_before_pct REAL,
    quota_after_pct REAL,
    raw_delta_pct REAL,
    concurrent_codex_tokens INTEGER NOT NULL DEFAULT 0,
    concurrent_codex_equiv_usd REAL NOT NULL DEFAULT 0.0,
    concurrent_codex_est_pct REAL NOT NULL DEFAULT 0.0,
    skydive_delta_pct REAL,
    est_sub_cash_alloc_usd REAL NOT NULL DEFAULT 0.0,
    est_equiv_usd_low REAL NOT NULL DEFAULT 0.0,
    est_equiv_usd_high REAL NOT NULL DEFAULT 0.0,
    calibration_note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_skydive_windows_date ON skydive_windows(local_date DESC, start_at DESC);

CREATE TABLE IF NOT EXISTS skydive_tasks (
    task_id TEXT PRIMARY KEY,
    window_id TEXT NOT NULL,
    scope_id TEXT NOT NULL DEFAULT 'default',
    title TEXT NOT NULL DEFAULT '',
    request_preview TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    local_date TEXT NOT NULL,
    wire_bytes INTEGER NOT NULL DEFAULT 0,
    history_item_count INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_skydive_tasks_window ON skydive_tasks(window_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_skydive_tasks_date ON skydive_tasks(local_date DESC);
"""


DEFAULT_AGENTS = [
    (meta["agent_id"], meta["display_name"], meta["platform"])
    for meta in AGENT_DIRECTORY.values()
]

DIAG_HEAVY_MODELS = frozenset(
    {
        "gpt-6.2-sol",
        "gpt-6.2-astra",
        "gpt-6.3-astra",
        "gemini-4-neon",
        "claude-opus-5-5",
        "claude-opus-5-5-high",
        "claude-opus-4-8",
        "grok-4.6",
    }
)
DIAG_HIGH_EFFORTS = frozenset({"high", "xhigh", "max"})


ACTIVITY_T = 180_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MS = timedelta(milliseconds=1)


def _epoch_ms(dt: datetime) -> int:
    return (dt - _EPOCH) // _MS


@lru_cache(maxsize=1024)
def _day_bounds(day: str, zone: str) -> tuple[int, int]:
    midnight = datetime.fromisoformat(day).replace(tzinfo=get_zone(zone))
    return _epoch_ms(midnight), _epoch_ms(midnight + timedelta(days=1))


def _activity_start(end, duration, quality, prev):
    dur = max(0, int(duration or 0))
    own = 0 if quality == 'estimated' and dur > ACTIVITY_T else min(dur, ACTIVITY_T)
    start = end - own
    return min(start, prev) if prev is not None and 0 <= end - prev <= ACTIVITY_T else start


def _union(ordered):
    """Merge sorted, nonempty half-open intervals. Touching endpoints coalesce."""
    left = right = None
    for a, b in ordered:
        if right is not None and a <= right:
            right = max(right, b)
        else:
            if right is not None:
                yield left, right
            left, right = a, b
    if right is not None:
        yield left, right


_QUOTA_ORDER = ('exact_api', 'embedded_log', 'cli_calibrated', 'budget_estimate', 'local_estimate')
_QUOTA_VALUES = ('used_value', 'limit_value', 'remaining_value', 'unit', 'burn_rate_per_hour',
                 'estimated_depletion_at', 'resets_at', 'extra_json')
_QUOTA_VERDICT = ('evidence_state', 'evidence_reason')


def _insert_row(conn, table, values, *, replace=False):
    # Only derived rows may replace an existing key; audit and new event inserts fail on conflict.
    verb = 'INSERT OR REPLACE' if replace else 'INSERT'
    conn.execute(f"{verb} INTO {table} ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
                 tuple(values.values()))


def _quota_head(conn, key, stable_only=False):
    trusted = " AND evidence_state='stable'" if stable_only else ''
    return conn.execute('SELECT * FROM quota_snapshots WHERE account_id=? AND window_name=? AND source_kind=?'
                        + trusted + ' ORDER BY COALESCE(last_confirmed_at,observed_at) DESC,id DESC LIMIT 1', key).fetchone()


def publish_quota_latest_for_window(conn: sqlite3.Connection, account_id: str, window_name: str) -> bool:
    """Project audit evidence, not arrival order or yesterday's published row. Caller owns transaction."""
    key = (account_id, window_name)
    old = conn.execute('SELECT * FROM quota_latest WHERE account_id=? AND window_name=?', key).fetchone()
    stable, warnings = [], []
    for source in _QUOTA_ORDER:
        head = _quota_head(conn, (*key, source))
        if head is None:
            continue
        source_row = {k: head[k] for k in ('account_id','window_name','source_kind', *_QUOTA_VALUES, *_QUOTA_VERDICT)}
        source_row.update(observed_at=head['last_confirmed_at'] or head['observed_at'],
                          received_at=head['received_at'] or head['observed_at'])
        _insert_row(conn, 'quota_source_latest', source_row, replace=True)
        if head['evidence_state'] != 'stable':
            warnings.append({k: source_row[k] for k in ('source_kind','evidence_state','evidence_reason','observed_at')})
            head = _quota_head(conn, (*key, source), stable_only=True)
        if head is not None:
            stable.append(head)
    if not stable and not warnings:
        return False
    now = format_utc(datetime.now(timezone.utc))
    # A rejected probe cannot elect a different source. Select on stable evidence alone,
    # then apply the publication-time expiry guard to the chosen stable observation.
    as_of = max((r['last_confirmed_at'] or r['observed_at'] for r in stable), default=now)
    winner = next((r for r in stable if not r['resets_at'] or r['resets_at'] > as_of), stable[0] if stable else None)
    _WARN_SEVERITY = {'stable': 0, 'suspect': 1, 'pending_reset': 2, 'unstable': 3, 'unknown': 4, 'contradicted': 5}
    worst_warn = max(warnings, key=lambda w: _WARN_SEVERITY.get(w['evidence_state'], 5)) if warnings else None
    if winner is not None:
        confirmed = winner['last_confirmed_at'] or winner['observed_at']
        publish = {k: winner[k] for k in ('account_id','window_name','source_kind', *_QUOTA_VALUES, *_QUOTA_VERDICT)}
        publish.update(snapshot_id=winner['id'], observed_at=confirmed, last_confirmed_at=confirmed)
        if worst_warn and winner['resets_at'] and winner['resets_at'] <= max(now, *(w['observed_at'] for w in warnings)):
            publish.update(evidence_state='unknown', evidence_reason=worst_warn['evidence_reason'])
    else:
        # No trusted numeric reading yet. Do not copy the rejected probe into the serving layer.
        publish = dict(account_id=account_id, window_name=window_name, snapshot_id=0, used_value=0.0,
                       unit='unknown', source_kind='unknown', observed_at=worst_warn['observed_at'],
                       extra_json='{}', evidence_state='unknown', evidence_reason=worst_warn['evidence_reason'],
                       last_confirmed_at=None)
    publish['probe_warning_json'] = json.dumps({**worst_warn, 'sources': warnings}, sort_keys=True) if worst_warn else None
    if old is not None and all(old[k] == v for k,v in publish.items()):
        return False
    _insert_row(conn, 'quota_latest', publish, replace=True)
    return True


class UsageDatabase:
    def __init__(
        self,
        data_dir: Path | None = None,
        timezone_name: str = "Asia/Shanghai",
        pricing: PricingEngine | None = None,
        accounts_cfg: list[dict[str, Any]] | None = None,
        auto_recompute_on_pricing_change: bool = False,
    ):
        self.data_dir = data_dir
        _, _, self.db_path = ensure_runtime_files(data_dir)
        self.timezone_name = timezone_name
        self.pricing = pricing or PricingEngine(data_dir)
        self.auto_recompute_on_pricing_change = bool(auto_recompute_on_pricing_change)
        self._write_lock = threading.RLock()
        self._data_version = 1
        self._heartbeat_version = 1
        self._global_invalidation_version = 1
        self._date_versions: dict[str, int] = {}
        self._account_versions: dict[str, int] = {}
        self._quota_version = 1
        self._task_version = 1
        self._read_local = threading.local()
        self._read_conns_lock = threading.Lock()
        self._read_conns: set[sqlite3.Connection] = set()
        self._accounts_cache: list[dict[str, Any]] = []
        self._accounts_by_id: dict[str, dict[str, Any]] = {}
        self._config_hashes: dict[str, str] = {}
        # P0-2 frozen startup order:
        # 1. Schema/DDL -> 2. Sync accounts & build immutable routing snapshot -> 3. Startup migrations
        self._init_schema()
        if accounts_cfg is not None:
            self.sync_accounts_from_config(accounts_cfg, bump_version=False)
        else:
            self._refresh_accounts_cache()
        self._run_startup_migrations()

    @property
    def data_version(self) -> int:
        return self._data_version

    @property
    def heartbeat_version(self) -> int:
        return self._heartbeat_version

    @property
    def quota_version(self) -> int:
        return self._quota_version

    @property
    def task_version(self) -> int:
        return self._task_version

    def range_version_token(self, start_date: str, end_date: str) -> tuple[int, int]:
        """Fine-grained version token for a date range so historical static ranges stay cached."""
        with self._write_lock:
            max_dv = 0
            for d, v in self._date_versions.items():
                if start_date <= d <= end_date and v > max_dv:
                    max_dv = v
            return (self._global_invalidation_version, max_dv)

    def accounts_version_token(self, account_ids: set[str] | list[str]) -> tuple[int, int]:
        """Fine-grained version token for a set of account_ids (e.g. promo-credit accounts)."""
        with self._write_lock:
            max_av = 0
            for a in account_ids:
                v = self._account_versions.get(a, 0)
                if v > max_av:
                    max_av = v
            return (self._global_invalidation_version, max_av)

    def bump_data_version(
        self,
        touched_dates: set[str] | None = None,
        quota_changed: bool = False,
        touched_accounts: set[str] | None = None,
        task_changed: bool = False,
    ) -> int:
        with self._write_lock:
            self._data_version += 1
            if touched_dates is None:
                self._global_invalidation_version += 1
                self._date_versions.clear()
                self._account_versions.clear()
                self._quota_version += 1
                self._task_version += 1
            else:
                for d in touched_dates:
                    self._date_versions[d] = self._data_version
                if touched_accounts:
                    for a in touched_accounts:
                        self._account_versions[a] = self._data_version
                if quota_changed:
                    self._quota_version += 1
                if task_changed:
                    self._task_version += 1
            return self._data_version

    def bump_heartbeat_version(self) -> int:
        with self._write_lock:
            self._heartbeat_version += 1
            return self._heartbeat_version

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000;")
        conn.execute("PRAGMA cache_size = -65536;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        return conn

    def _get_pooled_read_conn(self) -> sqlite3.Connection:
        with self._read_conns_lock:
            if getattr(self, "_closed", False):
                raise RuntimeError("UsageDatabase is closed")
            conn = getattr(self._read_local, "conn", None)
            if conn is not None:
                return conn
            conn = self._connect()
            self._read_local.conn = conn
            self._read_local.depth = 0
            self._read_conns.add(conn)
            return conn

    def _evict_read_conn(self, conn: sqlite3.Connection) -> None:
        """Close and remove a poisoned or stale thread-local read connection."""
        with self._read_conns_lock:
            self._read_conns.discard(conn)
        try:
            conn.close()
        except Exception:
            pass
        if getattr(self._read_local, "conn", None) is conn:
            self._read_local.conn = None
            self._read_local.depth = 0

    def close(self) -> None:
        """Mark database closed and close all thread-local pooled read connections cleanly."""
        with self._write_lock:
            self._closed = True
            with self._read_conns_lock:
                conns = list(self._read_conns)
                self._read_conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        if hasattr(self._read_local, "conn"):
            self._read_local.conn = None
            self._read_local.depth = 0

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._get_pooled_read_conn()
        depth = int(getattr(self._read_local, "depth", 0))
        if depth == 0:
            try:
                # Explicit deferred read transaction pins a consistent WAL snapshot across multi-query endpoints
                conn.execute("BEGIN")
            except (sqlite3.ProgrammingError, sqlite3.OperationalError, sqlite3.DatabaseError):
                # Pooled connection was closed or poisoned after a transient disk I/O error; replace once if still open
                self._evict_read_conn(conn)
                conn = self._get_pooled_read_conn()
                conn.execute("BEGIN")
            self._read_local.depth = 1
            broken = False
            try:
                yield conn
            except (sqlite3.ProgrammingError, sqlite3.OperationalError, sqlite3.DatabaseError):
                broken = True
                raise
            finally:
                self._read_local.depth = 0
                if broken:
                    self._evict_read_conn(conn)
                else:
                    try:
                        conn.rollback()
                    except Exception:
                        self._evict_read_conn(conn)
        else:
            self._read_local.depth = depth + 1
            broken = False
            try:
                yield conn
            except (sqlite3.ProgrammingError, sqlite3.OperationalError, sqlite3.DatabaseError):
                broken = True
                raise
            finally:
                if broken:
                    self._evict_read_conn(conn)
                else:
                    self._read_local.depth = depth

    @contextmanager
    def write_conn(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            if getattr(self, "_closed", False):
                raise RuntimeError("UsageDatabase is closed")
            conn = self._connect()
            try:
                # Lock before the first read in a read/modify/write transaction (also across instances).
                conn.execute('BEGIN IMMEDIATE')
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self.write_conn() as conn:
            conn.executescript(SCHEMA_SQL)
            # Lightweight non-destructive schema migration for existing SQLite databases
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(usage_events)").fetchall()}
            if "error_message" not in cols:
                conn.execute("ALTER TABLE usage_events ADD COLUMN error_message TEXT")
            if "reported_cost_usd" not in cols:
                conn.execute("ALTER TABLE usage_events ADD COLUMN reported_cost_usd REAL")
            if "cost_source" not in cols:
                conn.execute("ALTER TABLE usage_events ADD COLUMN cost_source TEXT NOT NULL DEFAULT 'rate_card'")
            bcols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(task_bundles)").fetchall()}
            if "exclude_task_ids_json" not in bcols:
                conn.execute("ALTER TABLE task_bundles ADD COLUMN exclude_task_ids_json TEXT NOT NULL DEFAULT '[]'")
            if "task_time_windows_json" not in bcols:
                conn.execute("ALTER TABLE task_bundles ADD COLUMN task_time_windows_json TEXT NOT NULL DEFAULT '{}'")
            acols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
            if "archived" not in acols:
                conn.execute("ALTER TABLE accounts ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            dr_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(daily_rollup)").fetchall()}
            drop_dr = bool(dr_cols) and ("provider" not in dr_cols or "slow_reqs" not in dr_cols)
            if drop_dr:
                conn.execute("DROP TABLE daily_rollup")
            tdr_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(task_daily_rollup)").fetchall()}
            drop_tdr = bool(tdr_cols) and ("overhead_tokens" not in tdr_cols or "overkill_reqs" not in tdr_cols)
            if drop_tdr:
                conn.execute("DROP TABLE task_daily_rollup")
            for old_idx in ("idx_events_input_spike", "idx_events_slow", "idx_events_overkill", "idx_events_ag_dup"):
                conn.execute(f"DROP INDEX IF EXISTS {old_idx}")
            if drop_dr or drop_tdr:
                conn.executescript(SCHEMA_SQL)
            # Additive upgrades only; keep the historical rollup primary keys intact.
            for table, declarations in {
                'usage_events': ('pricing_model_id TEXT', 'pricing_version TEXT', 'pricing_period_id TEXT'),
                'task_daily_rollup': ('fallback_tokens INTEGER NOT NULL DEFAULT 0',
                                      'fallback_cost_usd REAL NOT NULL DEFAULT 0.0',
                                      'source_reported_cost_usd REAL NOT NULL DEFAULT 0.0',
                                      'fallback_req_count INTEGER NOT NULL DEFAULT 0',
                                      'reported_req_count INTEGER NOT NULL DEFAULT 0'),
                'quota_snapshots': ("evidence_state TEXT NOT NULL DEFAULT 'stable'", 'evidence_reason TEXT',
                                    'received_at TEXT', 'last_confirmed_at TEXT'),
                'quota_latest': ("evidence_state TEXT NOT NULL DEFAULT 'stable'", 'evidence_reason TEXT',
                                 'last_confirmed_at TEXT', 'probe_warning_json TEXT'),
            }.items():
                columns = {r['name'] for r in conn.execute(f'PRAGMA table_info({table})')}
                for declaration in declarations:
                    if declaration.split()[0] not in columns:
                        conn.execute(f'ALTER TABLE {table} ADD COLUMN {declaration}')
            for suffix, condition in (('any', ''), ('stable', " WHERE evidence_state='stable'")):
                conn.execute(f'CREATE INDEX IF NOT EXISTS idx_q_source_{suffix} ON quota_snapshots('
                             'account_id,window_name,source_kind,COALESCE(last_confirmed_at,observed_at) DESC,id DESC)'
                             + condition)
            now_s = format_utc(datetime.now(timezone.utc))
            for aid, name, plat in DEFAULT_AGENTS:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO agents(agent_id, display_name, platform, host_id, status, last_seen_at)
                    VALUES (?, ?, ?, 'local', 'idle', ?)
                    """,
                    (aid, name, plat, now_s),
                )

    def _run_startup_migrations(self) -> None:
        """Idempotent startup migrations: AG fork dedup, pricing hash recompute, Codex project sync."""
        if self.get_cursor("hub:ag_fork_cleanup_v1") != "done":
            ag_home = (Path.home() / ".gemini" / "antigravity") if self.data_dir is None else None
            self.cleanup_antigravity_fork_duplicates(ag_home=ag_home)
            self.set_cursor("hub:ag_fork_cleanup_v1", "done")

        if self.get_cursor("hub:hanako_openai_cw_norm_v1") != "done":
            with self.read_conn() as conn:
                has_misbucketed = (
                    conn.execute(
                        """
                        SELECT 1 FROM usage_events
                        WHERE agent_id = 'hanako' AND provider = 'openai'
                          AND cache_write > 0 AND input_uncached <= 16
                          AND reported_cost_usd IS NULL
                        LIMIT 1
                        """
                    ).fetchone()
                    is not None
                )
            if has_misbucketed:
                self.normalize_hanako_openai_cache_writes()
            self.set_cursor("hub:hanako_openai_cw_norm_v1", "done")

        cur_hash = getattr(self.pricing, "config_sha256", "")
        stored_hash = self.get_cursor("hub:pricing_sha256")
        if cur_hash and stored_hash != cur_hash:
            with self.read_conn() as conn:
                has_ev = conn.execute("SELECT 1 FROM usage_events LIMIT 1").fetchone() is not None
            if has_ev and self.get_cursor("hub:v200_telemetry_v1") == "done":
                preview = self.preview_recompute_costs()
                if preview["changed_events"] == 0:
                    self.set_cursor("hub:pricing_sha256", cur_hash)
                    self.set_cursor("hub:pricing_pending_diff_json", "")
                elif self.auto_recompute_on_pricing_change:
                    self.recompute_costs(only_changed=True, update_pricing_hash=True)
                else:
                    pending_payload = {
                        "detected_at": format_utc(datetime.now(timezone.utc)),
                        "applied_pricing_sha256": stored_hash or "",
                        "pending_pricing_sha256": cur_hash,
                        "scanned_events": preview["scanned_events"],
                        "changed_events": preview["changed_events"],
                        "old_total_usd": preview["old_total_usd"],
                        "new_total_usd": preview["new_total_usd"],
                        "delta_usd": preview["delta_usd"],
                        "delta_cny": preview["delta_cny"],
                        "top_models": preview["by_model"][:10],
                        "by_account": preview["by_account"][:10],
                    }
                    self.set_cursor("hub:pricing_pending_diff_json", json.dumps(pending_payload, ensure_ascii=False))
            else:
                self.set_cursor("hub:pricing_sha256", cur_hash)

        if self.data_dir is None and self.get_cursor("hub:codex_project_sync_v1") != "done":
            try:
                from .adapters.codex import CodexAdapter

                with self.read_conn() as conn:
                    has_cx = conn.execute("SELECT 1 FROM tasks WHERE agent_id = 'codex' LIMIT 1").fetchone() is not None
                if has_cx:
                    CodexAdapter().sync_project_names(self)
                self.set_cursor("hub:codex_project_sync_v1", "done")
            except Exception:
                pass

        # Materialized rollup tables migration (idempotent, ~200ms on 110k events)
        if self.get_cursor('hub:v200_telemetry_v1') != 'done':
            with self.write_conn() as conn:
                self._reprice_in_conn(conn)
                self._rebuild_rollups_in_conn(conn)
                self._rebuild_all_activity(conn)
                # v1.9 coalesced stable polling confirmations only on the serving row.
                conn.execute('''UPDATE quota_snapshots AS q SET last_confirmed_at=l.observed_at
                    FROM quota_latest AS l WHERE l.snapshot_id=q.id AND l.account_id=q.account_id
                    AND l.window_name=q.window_name AND l.source_kind=q.source_kind
                    AND q.evidence_state='stable' AND q.last_confirmed_at IS NULL AND l.observed_at>q.observed_at''')
                conn.execute('UPDATE quota_snapshots SET received_at=observed_at WHERE received_at IS NULL')
                self._rebuild_quota_latest_in_conn(conn)
                conn.executemany('INSERT OR REPLACE INTO collector_cursors VALUES (?, ?, ?)',
                                 [(key, 'done', format_utc(datetime.now(timezone.utc))) for key in
                                  ('hub:v200_telemetry_v1', 'hub:rollups_v3')])
            return
        needs_rollup = self.get_cursor("hub:rollups_v3") != "done"
        if not needs_rollup:
            with self.read_conn() as conn:
                has_ev = conn.execute("SELECT 1 FROM usage_events LIMIT 1").fetchone() is not None
                has_dr = conn.execute("SELECT 1 FROM daily_rollup LIMIT 1").fetchone() is not None
                has_cr = conn.execute("SELECT 1 FROM daily_ctx_rollup LIMIT 1").fetchone() is not None
                has_qs = conn.execute("SELECT 1 FROM quota_snapshots LIMIT 1").fetchone() is not None
                has_ql = conn.execute("SELECT 1 FROM quota_latest LIMIT 1").fetchone() is not None
                if (has_ev and (not has_dr or not has_cr)) or (has_qs and not has_ql):
                    needs_rollup = True
        if needs_rollup:
            with self.write_conn() as conn:
                self._rebuild_rollups_in_conn(conn)
                self._rebuild_quota_latest_in_conn(conn)
                self._rebuild_all_activity(conn)
            self.set_cursor("hub:rollups_v3", "done")

    @staticmethod
    def _is_slow_event(dur_ms: int | None, tps: float | None, out_t: int) -> bool:
        return bool((dur_ms and dur_ms >= 25_000) or (tps is not None and 0 < tps < 15.0 and out_t >= 200))

    @staticmethod
    def _is_overkill_event(model_canonical: str, thinking_effort: str | None, out_t: int, status: str) -> bool:
        eff = str(thinking_effort or "").lower()
        return status == "ok" and 0 < out_t < 150 and (model_canonical in DIAG_HEAVY_MODELS or eff in DIAG_HIGH_EFFORTS)

    @staticmethod
    def _ctx_bucket_name(ctx_tokens: int) -> str:
        if ctx_tokens < 20_000:
            return "<20K"
        if ctx_tokens < 50_000:
            return "20-50K"
        if ctx_tokens < 100_000:
            return "50-100K"
        if ctx_tokens < 200_000:
            return "100-200K"
        return ">200K"

    def _upsert_rollups_delta(
        self,
        conn: sqlite3.Connection,
        *,
        local_date: str,
        agent_id: str,
        sub_agent_key: str,
        account_id: str,
        provider: str,
        model_canonical: str,
        call_category: str,
        pricing_tier: str,
        cost_source: str,
        task_id: str,
        req_delta: int,
        err_delta: int,
        in_u_delta: int,
        cr_delta: int,
        cw_delta: int,
        out_delta: int,
        reas_delta: int,
        tot_delta: int,
        cost_delta: float,
        sav_delta: float,
        dur_sum_delta: int,
        dur_cnt_delta: int,
        tps_sum_delta: float = 0.0,
        tps_cnt_delta: int = 0,
        slow_req_delta: int = 0,
        slow_dur_delta: int = 0,
        slow_tps_sum_delta: float = 0.0,
        slow_tps_cnt_delta: int = 0,
        slow_tok_delta: int = 0,
        overkill_req_delta: int = 0,
        overkill_tok_delta: int = 0,
        overkill_cost_delta: float = 0.0,
        tools_delta: int = 0,
        ctx_tokens_obs: int = 0,
        ctx_fill_pct_obs: float = 0.0,
        ctx_bucket_obs: str | None = None,
        occurred_at: str = "",
    ) -> None:
        overhead_delta = tot_delta if call_category != "conversation" else 0
        conn.execute(
            """
            INSERT INTO daily_rollup(
                local_date, agent_id, sub_agent_key, account_id, provider, model_canonical,
                call_category, pricing_tier, cost_source,
                req_count, err_count, input_uncached, cache_read, cache_write,
                output_total, reasoning_tokens, total_tokens, cost_usd, cache_savings_usd,
                duration_sum_ms, duration_cnt, tps_sum, tps_cnt,
                slow_reqs, slow_dur_sum_ms, slow_tps_sum, slow_tps_cnt, slow_tokens,
                last_occurred_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(local_date, agent_id, sub_agent_key, account_id, provider, model_canonical, call_category, pricing_tier, cost_source)
            DO UPDATE SET
                req_count = daily_rollup.req_count + excluded.req_count,
                err_count = daily_rollup.err_count + excluded.err_count,
                input_uncached = daily_rollup.input_uncached + excluded.input_uncached,
                cache_read = daily_rollup.cache_read + excluded.cache_read,
                cache_write = daily_rollup.cache_write + excluded.cache_write,
                output_total = daily_rollup.output_total + excluded.output_total,
                reasoning_tokens = daily_rollup.reasoning_tokens + excluded.reasoning_tokens,
                total_tokens = daily_rollup.total_tokens + excluded.total_tokens,
                cost_usd = daily_rollup.cost_usd + excluded.cost_usd,
                cache_savings_usd = daily_rollup.cache_savings_usd + excluded.cache_savings_usd,
                duration_sum_ms = daily_rollup.duration_sum_ms + excluded.duration_sum_ms,
                duration_cnt = daily_rollup.duration_cnt + excluded.duration_cnt,
                tps_sum = daily_rollup.tps_sum + excluded.tps_sum,
                tps_cnt = daily_rollup.tps_cnt + excluded.tps_cnt,
                slow_reqs = daily_rollup.slow_reqs + excluded.slow_reqs,
                slow_dur_sum_ms = daily_rollup.slow_dur_sum_ms + excluded.slow_dur_sum_ms,
                slow_tps_sum = daily_rollup.slow_tps_sum + excluded.slow_tps_sum,
                slow_tps_cnt = daily_rollup.slow_tps_cnt + excluded.slow_tps_cnt,
                slow_tokens = daily_rollup.slow_tokens + excluded.slow_tokens,
                last_occurred_at = CASE WHEN excluded.last_occurred_at > daily_rollup.last_occurred_at THEN excluded.last_occurred_at ELSE daily_rollup.last_occurred_at END
            """,
            (
                local_date,
                agent_id,
                sub_agent_key,
                account_id,
                provider,
                model_canonical,
                call_category,
                pricing_tier,
                cost_source,
                req_delta,
                err_delta,
                in_u_delta,
                cr_delta,
                cw_delta,
                out_delta,
                reas_delta,
                tot_delta,
                cost_delta,
                sav_delta,
                dur_sum_delta,
                dur_cnt_delta,
                tps_sum_delta,
                tps_cnt_delta,
                slow_req_delta,
                slow_dur_delta,
                slow_tps_sum_delta,
                slow_tps_cnt_delta,
                slow_tok_delta,
                occurred_at,
            ),
        )
        conn.execute(
            """
            INSERT INTO task_daily_rollup(
                task_id, local_date, agent_id, account_id, model_canonical, pricing_tier,
                req_count, err_count, input_uncached, cache_read, cache_write,
                output_total, reasoning_tokens, total_tokens, overhead_tokens,
                cost_usd, cache_savings_usd, tool_calls,
                max_context_tokens, max_context_fill_pct,
                overkill_reqs, overkill_tokens, overkill_cost_usd,
                first_occurred_at, last_occurred_at,
                fallback_tokens, fallback_cost_usd, source_reported_cost_usd, fallback_req_count, reported_req_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id, local_date, agent_id, account_id, model_canonical, pricing_tier)
            DO UPDATE SET
                req_count = task_daily_rollup.req_count + excluded.req_count,
                err_count = task_daily_rollup.err_count + excluded.err_count,
                input_uncached = task_daily_rollup.input_uncached + excluded.input_uncached,
                cache_read = task_daily_rollup.cache_read + excluded.cache_read,
                cache_write = task_daily_rollup.cache_write + excluded.cache_write,
                output_total = task_daily_rollup.output_total + excluded.output_total,
                reasoning_tokens = task_daily_rollup.reasoning_tokens + excluded.reasoning_tokens,
                total_tokens = task_daily_rollup.total_tokens + excluded.total_tokens,
                overhead_tokens = task_daily_rollup.overhead_tokens + excluded.overhead_tokens,
                cost_usd = task_daily_rollup.cost_usd + excluded.cost_usd,
                cache_savings_usd = task_daily_rollup.cache_savings_usd + excluded.cache_savings_usd,
                fallback_tokens = task_daily_rollup.fallback_tokens + excluded.fallback_tokens,
                fallback_cost_usd = task_daily_rollup.fallback_cost_usd + excluded.fallback_cost_usd,
                source_reported_cost_usd = task_daily_rollup.source_reported_cost_usd + excluded.source_reported_cost_usd,
                fallback_req_count = task_daily_rollup.fallback_req_count + excluded.fallback_req_count,
                reported_req_count = task_daily_rollup.reported_req_count + excluded.reported_req_count,
                tool_calls = task_daily_rollup.tool_calls + excluded.tool_calls,
                max_context_tokens = MAX(task_daily_rollup.max_context_tokens, excluded.max_context_tokens),
                max_context_fill_pct = MAX(task_daily_rollup.max_context_fill_pct, excluded.max_context_fill_pct),
                overkill_reqs = task_daily_rollup.overkill_reqs + excluded.overkill_reqs,
                overkill_tokens = task_daily_rollup.overkill_tokens + excluded.overkill_tokens,
                overkill_cost_usd = task_daily_rollup.overkill_cost_usd + excluded.overkill_cost_usd,
                first_occurred_at = CASE
                    WHEN task_daily_rollup.first_occurred_at = '' OR (excluded.first_occurred_at != '' AND excluded.first_occurred_at < task_daily_rollup.first_occurred_at)
                    THEN excluded.first_occurred_at ELSE task_daily_rollup.first_occurred_at END,
                last_occurred_at = CASE WHEN excluded.last_occurred_at > task_daily_rollup.last_occurred_at THEN excluded.last_occurred_at ELSE task_daily_rollup.last_occurred_at END
            """,
            (
                task_id,
                local_date,
                agent_id,
                account_id,
                model_canonical,
                pricing_tier,
                req_delta,
                err_delta,
                in_u_delta,
                cr_delta,
                cw_delta,
                out_delta,
                reas_delta,
                tot_delta,
                overhead_delta,
                cost_delta,
                sav_delta,
                tools_delta,
                ctx_tokens_obs,
                ctx_fill_pct_obs,
                overkill_req_delta,
                overkill_tok_delta,
                overkill_cost_delta, occurred_at, occurred_at,
                tot_delta if cost_source == 'default_fallback' else 0,
                cost_delta if cost_source == 'default_fallback' else 0.0,
                cost_delta if cost_source == 'source_reported' else 0.0,
                req_delta if cost_source == 'default_fallback' else 0,
                req_delta if cost_source == 'source_reported' else 0,
            ),
        )
        if ctx_bucket_obs is not None and (req_delta != 0 or in_u_delta != 0 or cr_delta != 0 or dur_sum_delta != 0):
            conn.execute(
                """
                INSERT INTO daily_ctx_rollup(
                    local_date, agent_id, ctx_bucket, req_count, input_uncached, cache_read, duration_sum_ms, duration_cnt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(local_date, agent_id, ctx_bucket)
                DO UPDATE SET
                    req_count = daily_ctx_rollup.req_count + excluded.req_count,
                    input_uncached = daily_ctx_rollup.input_uncached + excluded.input_uncached,
                    cache_read = daily_ctx_rollup.cache_read + excluded.cache_read,
                    duration_sum_ms = daily_ctx_rollup.duration_sum_ms + excluded.duration_sum_ms,
                    duration_cnt = daily_ctx_rollup.duration_cnt + excluded.duration_cnt
                """,
                (local_date, agent_id, ctx_bucket_obs, req_delta, in_u_delta, cr_delta, dur_sum_delta, dur_cnt_delta),
            )

    @classmethod
    def _mark_rollup_groups(cls, r, daily, tasks, contexts):
        day, agent = r['local_date'], r['agent_id']
        daily.add((day, agent, r['sub_agent_name'] or r['sub_agent_id'] or '', r['account_id'] or '',
                   r['provider'] or 'unknown', r['model_canonical'], r['call_category'], r['pricing_tier'], r['cost_source']))
        tasks.add((r['task_id'], day))
        contexts.add((day, agent, cls._ctx_bucket_name(r['context_tokens'] or (r['input_uncached'] + r['cache_read']))))

    def _rebuild_rollups_in_conn(self, conn: sqlite3.Connection) -> None:
        self._rebuild_daily_rollup(conn)
        self._rebuild_task_daily_rollup(conn)
        self._rebuild_daily_ctx_rollup(conn)

    def _rebuild_daily_rollup(self, conn, key=None):
        args = key or ()
        where = 'WHERE local_date=? AND agent_id=? AND sub_agent_key=? AND account_id=? AND provider=? AND model_canonical=? AND call_category=? AND pricing_tier=? AND cost_source=?' if key else ''
        conn.execute(f'DELETE FROM daily_rollup {where}', args)
        # The source uses nullable dimensions; mirror their GROUP BY normalization.
        if key:
            where = "WHERE local_date=? AND agent_id=? AND COALESCE(NULLIF(sub_agent_name,''),sub_agent_id,'')=? AND COALESCE(account_id,'')=? AND COALESCE(provider,'unknown')=? AND model_canonical=? AND call_category=? AND pricing_tier=? AND COALESCE(cost_source,'rate_card')=?"
        slow_cond = "(duration_ms >= 25000 OR (decode_tps > 0 AND decode_tps < 15 AND output_total >= 200))"
        conn.execute(
            f"""
            INSERT INTO daily_rollup(
                local_date, agent_id, sub_agent_key, account_id, provider, model_canonical,
                call_category, pricing_tier, cost_source,
                req_count, err_count, input_uncached, cache_read, cache_write,
                output_total, reasoning_tokens, total_tokens, cost_usd, cache_savings_usd,
                duration_sum_ms, duration_cnt, tps_sum, tps_cnt,
                slow_reqs, slow_dur_sum_ms, slow_tps_sum, slow_tps_cnt, slow_tokens,
                last_occurred_at
            )
            SELECT
                local_date,
                agent_id,
                COALESCE(NULLIF(sub_agent_name, ''), sub_agent_id, '') AS sub_agent_key,
                COALESCE(account_id, '') AS account_id,
                COALESCE(provider, 'unknown') AS provider,
                model_canonical,
                call_category,
                pricing_tier,
                COALESCE(cost_source, 'rate_card') AS cost_source,
                COUNT(*) AS req_count,
                SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS err_count,
                COALESCE(SUM(input_uncached), 0),
                COALESCE(SUM(cache_read), 0),
                COALESCE(SUM(cache_write), 0),
                COALESCE(SUM(output_total), 0),
                COALESCE(SUM(reasoning_tokens), 0),
                COALESCE(SUM(total_tokens), 0),
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(SUM(cache_savings_usd), 0.0),
                COALESCE(SUM(CASE WHEN duration_ms > 0 THEN duration_ms ELSE 0 END), 0),
                SUM(CASE WHEN duration_ms > 0 THEN 1 ELSE 0 END),
                COALESCE(SUM(CASE WHEN decode_tps IS NOT NULL THEN decode_tps ELSE 0.0 END), 0.0),
                SUM(CASE WHEN decode_tps IS NOT NULL THEN 1 ELSE 0 END),
                SUM(CASE WHEN {slow_cond} THEN 1 ELSE 0 END),
                COALESCE(SUM(CASE WHEN {slow_cond} AND duration_ms > 0 THEN duration_ms ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN {slow_cond} AND decode_tps > 0 THEN decode_tps ELSE 0.0 END), 0.0),
                SUM(CASE WHEN {slow_cond} AND decode_tps > 0 THEN 1 ELSE 0 END),
                COALESCE(SUM(CASE WHEN {slow_cond} THEN total_tokens ELSE 0 END), 0),
                COALESCE(MAX(occurred_at), '')
            FROM usage_events {where}
            GROUP BY local_date, agent_id, sub_agent_key, account_id, provider, model_canonical, call_category, pricing_tier, cost_source
            """, args
        )

    def _rebuild_task_daily_rollup(self, conn, key=None):
        args = key or ()
        where = 'WHERE task_id=? AND local_date=?' if key else ''
        conn.execute(f'DELETE FROM task_daily_rollup {where}', args)
        hm_sql = ",".join(f"'{m}'" for m in sorted(DIAG_HEAVY_MODELS))
        he_sql = ",".join(f"'{e}'" for e in sorted(DIAG_HIGH_EFFORTS))
        overkill_cond = f"(status = 'ok' AND output_total > 0 AND output_total < 150 AND (model_canonical IN ({hm_sql}) OR LOWER(COALESCE(thinking_effort, '')) IN ({he_sql})))"
        conn.execute(
            f"""
            INSERT INTO task_daily_rollup(
                task_id, local_date, agent_id, account_id, model_canonical, pricing_tier,
                req_count, err_count, input_uncached, cache_read, cache_write,
                output_total, reasoning_tokens, total_tokens, overhead_tokens,
                cost_usd, cache_savings_usd, tool_calls,
                max_context_tokens, max_context_fill_pct,
                overkill_reqs, overkill_tokens, overkill_cost_usd,
                first_occurred_at, last_occurred_at,
                fallback_tokens, fallback_cost_usd, source_reported_cost_usd, fallback_req_count, reported_req_count
            )
            SELECT
                task_id,
                local_date,
                agent_id,
                COALESCE(account_id, '') AS account_id,
                model_canonical,
                pricing_tier,
                COUNT(*) AS req_count,
                SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS err_count,
                COALESCE(SUM(input_uncached), 0),
                COALESCE(SUM(cache_read), 0),
                COALESCE(SUM(cache_write), 0),
                COALESCE(SUM(output_total), 0),
                COALESCE(SUM(reasoning_tokens), 0),
                COALESCE(SUM(total_tokens), 0),
                COALESCE(SUM(CASE WHEN call_category != 'conversation' THEN total_tokens ELSE 0 END), 0),
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(SUM(cache_savings_usd), 0.0),
                COALESCE(SUM(tool_calls_count), 0),
                COALESCE(MAX(COALESCE(NULLIF(context_tokens, 0), input_uncached + cache_read)), 0),
                COALESCE(MAX(CASE WHEN context_window > 0 THEN (COALESCE(NULLIF(context_tokens, 0), input_uncached + cache_read) * 100.0 / context_window) ELSE 0.0 END), 0.0),
                SUM(CASE WHEN {overkill_cond} THEN 1 ELSE 0 END),
                COALESCE(SUM(CASE WHEN {overkill_cond} THEN total_tokens ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN {overkill_cond} THEN cost_usd ELSE 0.0 END), 0.0),
                COALESCE(MIN(occurred_at), ''), COALESCE(MAX(occurred_at), ''),
                SUM(CASE WHEN cost_source='default_fallback' THEN total_tokens ELSE 0 END),
                SUM(CASE WHEN cost_source='default_fallback' THEN cost_usd ELSE 0.0 END),
                SUM(CASE WHEN cost_source='source_reported' THEN cost_usd ELSE 0.0 END),
                SUM(cost_source='default_fallback'), SUM(cost_source='source_reported')
            FROM usage_events {where}
            GROUP BY task_id, local_date, agent_id, account_id, model_canonical, pricing_tier
            """, args
        )

    def _rebuild_daily_ctx_rollup(self, conn, key=None):
        args = key or ()
        where = 'WHERE local_date=? AND agent_id=? AND ctx_bucket=?' if key else ''
        conn.execute(f'DELETE FROM daily_ctx_rollup {where}', args)
        conn.execute(
            f"""
            INSERT INTO daily_ctx_rollup(
                local_date, agent_id, ctx_bucket, req_count, input_uncached, cache_read, duration_sum_ms, duration_cnt
            )
            SELECT
                local_date,
                agent_id,
                CASE
                    WHEN COALESCE(NULLIF(context_tokens, 0), input_uncached + cache_read) < 20000 THEN '<20K'
                    WHEN COALESCE(NULLIF(context_tokens, 0), input_uncached + cache_read) < 50000 THEN '20-50K'
                    WHEN COALESCE(NULLIF(context_tokens, 0), input_uncached + cache_read) < 100000 THEN '50-100K'
                    WHEN COALESCE(NULLIF(context_tokens, 0), input_uncached + cache_read) < 200000 THEN '100-200K'
                    ELSE '>200K'
                END AS ctx_bucket,
                COUNT(*) AS req_count,
                COALESCE(SUM(input_uncached), 0),
                COALESCE(SUM(cache_read), 0),
                COALESCE(SUM(CASE WHEN duration_ms > 0 THEN duration_ms ELSE 0 END), 0),
                SUM(CASE WHEN duration_ms > 0 THEN 1 ELSE 0 END)
            FROM usage_events {where}
            GROUP BY local_date, agent_id, ctx_bucket
            """, args
        )

    def _activity_keys(self, task, day, end):
        lo, hi = _day_bounds(day, self.timezone_name)
        yield task, day
        if end - ACTIVITY_T < lo:
            yield task, (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        if end + ACTIVITY_T >= hi:
            yield task, (date.fromisoformat(day) + timedelta(days=1)).isoformat()

    def _rebuild_activity_day(self, conn, task, day):
        lo, hi = _day_bounds(day, self.timezone_name)
        bounds = [format_utc(_EPOCH + n * _MS) for n in (lo - ACTIVITY_T, hi + ACTIVITY_T)]
        rows = conn.execute('''SELECT occurred_at, duration_ms, duration_quality FROM usage_events
            WHERE task_id=? AND occurred_at BETWEEN ? AND ? ORDER BY occurred_at,event_id''', (task, *bounds))
        spans = []
        prev = last_event = None
        for stamp, duration, quality in rows:
            end = _epoch_ms(parse_iso_utc(stamp))
            start = _activity_start(end, duration, quality, prev)
            prev = end
            if lo <= end < hi:
                last_event = end
            a, b = max(lo, start), min(hi, end)
            if a < b:
                spans.append((a, b))
        intervals = list(_union(sorted(spans)))
        conn.execute('DELETE FROM task_activity_intervals WHERE task_id=? AND local_date=?', (task, day))
        if not intervals and last_event is None:
            conn.execute('DELETE FROM task_activity_daily WHERE task_id=? AND local_date=?', (task, day))
            return
        conn.executemany('INSERT INTO task_activity_intervals VALUES (?,?,?,?)',
                         ((task, day, a, b) for a, b in intervals))
        first = intervals[0][0] if intervals else None
        tail, last = intervals[-1] if intervals else (None, None)
        conn.execute('INSERT OR REPLACE INTO task_activity_daily VALUES (?,?,?,?,?,?,?,?)',
                     (task, day, sum(b-a for a,b in intervals), first, last, last_event, tail, last))

    @staticmethod
    def _refresh_global_day(conn, day):
        total = conn.execute('SELECT SUM(active_duration_ms) FROM task_activity_daily WHERE local_date=?',
                             (day,)).fetchone()[0]
        if total is None:
            conn.execute('DELETE FROM global_activity_daily WHERE local_date=?', (day,))
            return
        spans = conn.execute('SELECT start_ms,end_ms FROM task_activity_intervals WHERE local_date=? ORDER BY start_ms,end_ms', (day,))
        first = last = None
        length = 0
        for a, b in _union(spans):
            first = a if first is None else first
            last = b
            length += b-a
        conn.execute('INSERT OR REPLACE INTO global_activity_daily VALUES (?,?,?,?,?)', (day, length, total, first, last))

    def _flush_activity(self, conn, keys, days):
        for task, day in sorted(keys):
            self._rebuild_activity_day(conn, task, day)
            days.add(day)
        for day in days:
            self._refresh_global_day(conn, day)

    def _rebuild_all_activity(self, conn):
        for table in ('task_activity_intervals','task_activity_daily','global_activity_daily'):
            conn.execute(f'DELETE FROM {table}')
        keys = set()
        for task, day, first in conn.execute('SELECT task_id,local_date,MIN(occurred_at) FROM usage_events GROUP BY task_id,local_date'):
            # An interval can spill into the preceding date, never beyond its own end.
            keys.add((task, day))
            if _epoch_ms(parse_iso_utc(first)) - ACTIVITY_T < _day_bounds(day, self.timezone_name)[0]:
                keys.add((task, (date.fromisoformat(day)-timedelta(days=1)).isoformat()))
        self._flush_activity(conn, keys, set())

    def _append_activity(self, conn, task, day, end, duration, quality, global_dirty):
        prev_row = conn.execute('''SELECT * FROM task_activity_daily WHERE task_id=?
            AND last_event_ms IS NOT NULL ORDER BY local_date DESC LIMIT 1''', (task,)).fetchone()
        prev = prev_row['last_event_ms'] if prev_row else None
        start = _activity_start(end, duration, quality, prev)
        lo, _ = _day_bounds(day, self.timezone_name)
        if (prev is not None and end < prev) or start < lo:
            return False
        row = prev_row if prev_row and prev_row['local_date'] == day else None
        tail = row['tail_start_ms'] if row else None
        tail_end = row['tail_end_ms'] if row else None
        if tail is not None and start < tail:
            return False
        total = row['active_duration_ms'] if row else 0
        first = row['first_active_ms'] if row else None
        added_from = start
        if start < end:
            if tail is not None and start <= tail_end:
                added_from = tail_end
                conn.execute('UPDATE task_activity_intervals SET end_ms=? WHERE task_id=? AND local_date=? AND start_ms=? AND end_ms=?',
                             (end, task, day, tail, tail_end))
            else:
                tail = start
                conn.execute('INSERT INTO task_activity_intervals VALUES (?,?,?,?)', (task, day, start, end))
            tail_end = end
            first = start if first is None else first
        delta = end - added_from
        conn.execute('INSERT OR REPLACE INTO task_activity_daily VALUES (?,?,?,?,?,?,?,?)',
                     (task, day, total+delta, first, tail_end, end, tail, tail_end))
        if day not in global_dirty:
            g = conn.execute('SELECT * FROM global_activity_daily WHERE local_date=?', (day,)).fetchone()
            if g and delta and g['last_active_ms'] is not None and added_from < g['last_active_ms']:
                global_dirty.add(day)  # Another task may cover part of this new suffix.
            else:
                gfirst = g['first_active_ms'] if g else None
                glast = g['last_active_ms'] if g else None
                conn.execute('INSERT OR REPLACE INTO global_activity_daily VALUES (?,?,?,?,?)',
                             (day, (g['active_duration_ms'] if g else 0)+delta,
                              (g['task_active_sum_ms'] if g else 0)+delta,
                              added_from if delta and gfirst is None else gfirst, end if delta else glast))
        return True

    def _rebuild_quota_latest_in_conn(self, conn: sqlite3.Connection) -> None:
        conn.execute('DELETE FROM quota_latest')
        conn.execute('DELETE FROM quota_source_latest')
        for account, window in conn.execute('SELECT DISTINCT account_id,window_name FROM quota_snapshots'):
            publish_quota_latest_for_window(conn, account, window)

    @staticmethod
    def _record_quota(conn, q: QuotaSnapshotIn, now_s: str) -> int:
        def normalize(s):
            dt = parse_strict_iso_utc(s)
            return format_utc(dt) if dt is not None else None

        # Never turn a malformed observation into a fresh, trusted reading.
        obs = normalize(q.observed_at) or ''
        record = dict(account_id=q.account_id, window_name=q.window_name, source_kind=q.source_kind,
                      used_value=q.used_value, limit_value=q.limit_value, remaining_value=q.remaining_value,
                      unit=q.unit, burn_rate_per_hour=q.burn_rate_per_hour, resets_at=normalize(q.resets_at),
                      estimated_depletion_at=normalize(q.estimated_depletion_at), evidence_state=q.evidence_state,
                      evidence_reason=q.evidence_reason, extra_json=json.dumps(q.extra, sort_keys=True, ensure_ascii=False),
                      observed_at=obs, received_at=normalize(q.received_at) or now_s)
        key = (q.account_id, q.window_name, q.source_kind)
        head = _quota_head(conn, key)
        if q.evidence_state in ('stable', 'unstable'):
            stable = _quota_head(conn, key, stable_only=True)
            prev = dict(stable) if stable is not None else None
            if prev:
                prev['observed_at'] = prev['last_confirmed_at'] or prev['observed_at']
            peers = [dict(r) for r in conn.execute('''SELECT * FROM quota_source_latest
                WHERE account_id=? AND window_name=? AND source_kind<>? AND evidence_state='stable' ''', key)]
            # Order and reset boundaries use observation time, including during replay.
            # A failed live probe cannot revive a value expired at publication time.
            verdict = evaluate_quota_snapshot(record, prev, peers,
                                              now_utc=parse_strict_iso_utc(obs) or parse_strict_iso_utc(now_s))
            state, reason = verdict['evidence_state'], verdict['evidence_reason']
            if state in ('suspect', 'pending_reset', 'unstable', 'contradicted') and prev and prev['resets_at']:
                if prev['resets_at'] < now_s:
                    state, reason = 'unknown', reason + '; previous stable value expired'
            if q.resets_at and not record['resets_at']:
                state, reason = 'unknown', 'invalid reset timestamp'
            record.update(evidence_state=state, evidence_reason=(reason + ': ' + q.evidence_reason
                          if q.evidence_state == 'unstable' and q.evidence_reason else reason))
            # Rechecking a confirmed reset can return "consistent" on its second delivery.
            # Preserve the original decision text when the confirmed measurement is identical.
            if head and state == head['evidence_state'] == 'stable' and all(head[k] == record[k] for k in _QUOTA_VALUES):
                record['evidence_reason'] = head['evidence_reason']
        if head is not None and obs < (head['last_confirmed_at'] or head['observed_at']):
            # Historical replays stay idempotent without dropping same-time corrections.
            at_time = conn.execute('''SELECT * FROM quota_snapshots WHERE account_id=? AND window_name=?
                AND source_kind=? AND observed_at=? ORDER BY id DESC LIMIT 1''', (*key, obs)).fetchone()
            if at_time and all(at_time[k] == record[k] for k in (*_QUOTA_VALUES, *_QUOTA_VERDICT)):
                return 0
        if head is not None and all(head[k] == record[k] for k in (*_QUOTA_VALUES, *_QUOTA_VERDICT)):
            latest = head['last_confirmed_at'] or head['observed_at']
            if obs == latest:
                return 0
            if (q.source_kind != 'cli_calibrated' and record['evidence_state'] == 'stable' and obs > latest
                    and (parse_iso_utc(obs) - parse_iso_utc(head['observed_at'])).total_seconds() < 600):
                # Persist the high-water mark on the audit run: restart must not lose a confirmation.
                conn.execute('UPDATE quota_snapshots SET last_confirmed_at=?, received_at=? WHERE id=?',
                             (obs, record['received_at'], head['id']))
                return 0
        _insert_row(conn, 'quota_snapshots', record)
        return 1

    def rebuild_rollups(self) -> None:
        with self.write_conn() as conn:
            self._rebuild_rollups_in_conn(conn)
            self._rebuild_all_activity(conn)
            self._rebuild_quota_latest_in_conn(conn)
        self.bump_data_version()

    def cleanup_antigravity_fork_duplicates(self, ag_home: Path | None = None) -> dict[str, Any]:
        """Idempotently remove duplicated prefix events copied by Antigravity branch/fork conversations."""
        from .adapters.antigravity import ag_event_fingerprint, extract_antigravity_fork_ancestors

        fork_ancestors: dict[str, set[str]] = {}
        brain_dir: Path | None = None
        if ag_home is not None and ag_home.exists():
            fork_ancestors = extract_antigravity_fork_ancestors(ag_home)
            bd = ag_home / "brain"
            if bd.exists():
                brain_dir = bd

        with self.write_conn() as conn:
            rows = conn.execute(
                """
                SELECT e.rowid AS rid, e.event_id, e.task_id, e.call_category, e.model_raw,
                       e.input_uncached, e.cache_read, e.output_total, e.total_tokens,
                       e.cost_usd, e.tool_calls_count, e.tool_names_json, e.occurred_at,
                       t.started_at AS task_started_at
                FROM usage_events e
                LEFT JOIN tasks t ON t.task_id = e.task_id
                WHERE e.agent_id = 'antigravity'
                ORDER BY e.occurred_at ASC, e.rowid ASC
                """
            ).fetchall()
            if not rows:
                return {"duplicate_groups": 0, "deleted_events": 0, "deleted_tokens": 0, "deleted_cost_usd": 0.0}

            groups: dict[tuple[str, str, str, int, int, int, str], list[Any]] = defaultdict(list)
            for r in rows:
                if str(r["call_category"] or "") == "subagent":
                    continue
                eid = str(r["event_id"])
                parts = eid.split(":", 2)
                step_part = parts[2] if len(parts) >= 3 else eid
                fp = ag_event_fingerprint(
                    str(r["occurred_at"] or ""),
                    step_part,
                    str(r["model_raw"] or ""),
                    int(r["input_uncached"] or 0),
                    int(r["cache_read"] or 0),
                    int(r["output_total"] or 0),
                    int(r["tool_calls_count"] or 0),
                    str(r["tool_names_json"] or "[]"),
                )
                groups[fp].append(r)

            birth_cache: dict[str, float] = {}

            def _task_origin_key(task_id: str, task_started: str | None, rid: int) -> tuple[int, float, str, int]:
                conv = task_id.split(":", 1)[1] if ":" in task_id else task_id
                if conv not in birth_cache:
                    b_val = float("inf")
                    if brain_dir is not None:
                        tp = brain_dir / conv / ".system_generated" / "logs" / "transcript.jsonl"
                        if tp.is_file():
                            try:
                                st_tp = tp.stat()
                                b_val = float(getattr(st_tp, "st_birthtime", None) or st_tp.st_ctime)
                            except OSError:
                                pass
                    birth_cache[conv] = b_val
                is_fork = 1 if fork_ancestors.get(conv) else 0
                return (is_fork, birth_cache[conv], str(task_started or "9999"), rid)

            # First pass: count shared fingerprints per (keeper_task, other_task) pair so isolated
            # single coincidences without a verified ancestor link are never blindly deleted.
            pair_shared_counts: dict[tuple[str, str], int] = defaultdict(int)
            sorted_groups: list[tuple[str, list[Any]]] = []
            for items in groups.values():
                distinct_tasks = {str(x["task_id"]) for x in items}
                if len(distinct_tasks) <= 1:
                    continue
                sorted_items = sorted(
                    items,
                    key=lambda x: _task_origin_key(str(x["task_id"]), x["task_started_at"], int(x["rid"])),
                )
                keeper_task = str(sorted_items[0]["task_id"])
                sorted_groups.append((keeper_task, sorted_items))
                seen_others = {str(x["task_id"]) for x in sorted_items[1:] if str(x["task_id"]) != keeper_task}
                for other_task in seen_others:
                    pair_shared_counts[(keeper_task, other_task)] += 1

            del_ids: list[str] = []
            affected_tasks: set[str] = set()
            dirty_activity_keys = set()
            dup_groups = 0
            del_tokens = 0
            del_cost = 0.0

            for keeper_task, sorted_items in sorted_groups:
                keeper_conv = keeper_task.split(":", 1)[1] if ":" in keeper_task else keeper_task
                group_deleted = False
                for x in sorted_items[1:]:
                    other_task = str(x["task_id"])
                    if other_task == keeper_task:
                        continue
                    other_conv = other_task.split(":", 1)[1] if ":" in other_task else other_task
                    is_explicit_fork = keeper_conv in fork_ancestors.get(other_conv, set())
                    confirmed_prefix = pair_shared_counts.get((keeper_task, other_task), 0) >= 2
                    if not (is_explicit_fork or confirmed_prefix):
                        continue
                    group_deleted = True
                    del_ids.append(str(x["event_id"]))
                    affected_tasks.add(other_task)
                    stamp = parse_iso_utc(x['occurred_at'])
                    day, _ = to_local_date_hour(stamp, self.timezone_name)
                    dirty_activity_keys.update(self._activity_keys(other_task, day, _epoch_ms(stamp)))
                    del_tokens += int(x["total_tokens"] or 0)
                    del_cost += float(x["cost_usd"] or 0.0)
                if group_deleted:
                    dup_groups += 1

            if del_ids:
                for i in range(0, len(del_ids), 400):
                    chunk = del_ids[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(f"DELETE FROM usage_events WHERE event_id IN ({ph})", chunk)
                for tid in affected_tasks:
                    rem = conn.execute(
                        """
                        SELECT COUNT(*) AS cnt,
                               MIN(occurred_at) AS min_at,
                               MAX(occurred_at) AS max_at,
                               SUM(CASE WHEN call_category = 'compaction' THEN 1 ELSE 0 END) AS comp_cnt
                        FROM usage_events WHERE task_id = ?
                        """,
                        (tid,),
                    ).fetchone()
                    if rem and int(rem["cnt"] or 0) > 0:
                        conn.execute(
                            """
                            UPDATE tasks SET
                                compaction_count = ?,
                                started_at = COALESCE(?, started_at),
                                last_active_at = COALESCE(?, last_active_at)
                            WHERE task_id = ?
                            """,
                            (int(rem["comp_cnt"] or 0), rem["min_at"], rem["max_at"], tid),
                        )
                self._rebuild_rollups_in_conn(conn)
                self._flush_activity(conn, dirty_activity_keys, set())

        if del_ids:
            self.bump_data_version()
        return {
            "duplicate_groups": dup_groups,
            "deleted_events": len(del_ids),
            "deleted_tokens": del_tokens,
            "deleted_cost_usd": round(del_cost, 4),
        }

    def _refresh_accounts_cache(self) -> None:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT * FROM accounts ORDER BY rowid ASC").fetchall()
        active_list: list[dict[str, Any]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                linked = json.loads(r["linked_agents_json"] or "[]")
            except Exception:
                linked = []
            try:
                extra = json.loads(r["config_json"] or "{}")
            except Exception:
                extra = {}
            routing = extra.get("routing") if isinstance(extra.get("routing"), dict) else {}
            archived = bool(r["archived"]) if "archived" in r.keys() else False
            rec = {
                "account_id": str(r["account_id"]),
                "platform": str(r["platform"] or "custom").lower(),
                "display_name": str(r["display_name"] or r["account_id"]),
                "plan_type": str(r["plan_type"] or "payg").lower(),
                "billing_mode": str(r["billing_mode"] or "budget_estimate").lower(),
                "currency": str(r["currency"] or "USD").upper(),
                "monthly_budget": r["monthly_budget"],
                "linked_agents": [str(x).lower() for x in linked if str(x).strip()],
                "quota_source": str(r["quota_source"] or "budget_estimate").lower(),
                "routing_agents": [str(x).lower() for x in (routing.get("agents") or []) if str(x).strip()],
                "routing_providers": [str(x).lower() for x in (routing.get("providers") or []) if str(x).strip()],
                "exclude_agents": {str(x).lower() for x in (routing.get("exclude_agents") or []) if str(x).strip()},
                "archived": archived,
                "extra": extra,
            }
            by_id[rec["account_id"]] = rec
            if not archived:
                active_list.append(rec)
        # Sort active cache deterministically by account_id so routing never depends on config order
        active_list.sort(key=lambda x: x["account_id"])
        self._accounts_cache = active_list
        self._accounts_by_id = by_id

    def sync_accounts_from_config(
        self,
        accounts_cfg: list[dict[str, Any]] | None,
        *,
        bump_version: bool = True,
    ) -> None:
        if accounts_cfg is None:
            self._refresh_accounts_cache()
            return
        if not isinstance(accounts_cfg, list):
            raise ValueError("accounts_cfg must be a list of account mappings")
        keep_ids: list[str] = []
        with self.write_conn() as conn:
            for item in accounts_cfg:
                if not isinstance(item, dict):
                    continue
                aid = str(item.get("account_id") or "").strip()
                if not aid:
                    continue
                keep_ids.append(aid)
                extra = {
                    k: v
                    for k, v in item.items()
                    if k not in {"account_id", "platform", "display_name", "plan_type", "billing_mode", "currency", "monthly_budget", "linked_agents", "quota_source", "archived"}
                }
                conn.execute(
                    """
                    INSERT INTO accounts(account_id, platform, display_name, plan_type, billing_mode, currency, monthly_budget, linked_agents_json, quota_source, config_json, archived)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT(account_id) DO UPDATE SET
                        platform=excluded.platform,
                        display_name=excluded.display_name,
                        plan_type=excluded.plan_type,
                        billing_mode=excluded.billing_mode,
                        currency=excluded.currency,
                        monthly_budget=excluded.monthly_budget,
                        linked_agents_json=excluded.linked_agents_json,
                        quota_source=excluded.quota_source,
                        config_json=excluded.config_json,
                        archived=0
                    """,
                    (
                        aid,
                        str(item.get("platform") or "custom"),
                        str(item.get("display_name") or aid),
                        str(item.get("plan_type") or "payg"),
                        str(item.get("billing_mode") or "budget_estimate"),
                        str(item.get("currency") or "USD").upper(),
                        float(item["monthly_budget"]) if item.get("monthly_budget") is not None else None,
                        json.dumps(item.get("linked_agents") or [], ensure_ascii=False),
                        str(item.get("quota_source") or "budget_estimate"),
                        json.dumps(extra, ensure_ascii=False),
                    ),
                )
            # P0-2: Preserve historical accounts referenced by usage_events as archived=1; delete only unused removed rows
            existing_ids = [
                str(r["account_id"])
                for r in conn.execute("SELECT account_id FROM accounts").fetchall()
            ]
            keep_set = set(keep_ids)
            for old_id in existing_ids:
                if old_id in keep_set:
                    continue
                has_hist = conn.execute(
                    "SELECT 1 FROM usage_events WHERE account_id = ? LIMIT 1",
                    (old_id,),
                ).fetchone() is not None
                if has_hist:
                    conn.execute("UPDATE accounts SET archived = 1 WHERE account_id = ?", (old_id,))
                else:
                    conn.execute("DELETE FROM accounts WHERE account_id = ?", (old_id,))
        self._refresh_accounts_cache()
        hashes = compute_config_hashes(accounts_cfg, getattr(self.pricing, "config_sha256", ""), self.timezone_name)
        self._config_hashes = hashes
        self.set_cursors_bulk(
            {
                "hub:routing_sha256": hashes["routing_hash"],
                "hub:billing_sha256": hashes["billing_hash"],
                "hub:timezone": hashes["timezone"],
            }
        )
        if bump_version:
            self.bump_data_version()

    def get_cursor(self, key: str) -> str | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT cursor_value FROM collector_cursors WHERE cursor_key = ?", (key,)).fetchone()
            return str(row["cursor_value"]) if row else None

    def set_cursor(self, key: str, value: str) -> None:
        now_s = format_utc(datetime.now(timezone.utc))
        with self.write_conn() as conn:
            conn.execute(
                """
                INSERT INTO collector_cursors(cursor_key, cursor_value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cursor_key) DO UPDATE SET
                    cursor_value=excluded.cursor_value,
                    updated_at=excluded.updated_at
                """,
                (key, value, now_s),
            )

    def get_cursors_by_prefix(self, prefix: str) -> dict[str, str]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT cursor_key, cursor_value FROM collector_cursors WHERE cursor_key LIKE ?",
                (f"{prefix}%",),
            ).fetchall()
            return {str(r["cursor_key"]): str(r["cursor_value"]) for r in rows}

    def set_cursors_bulk(self, items: dict[str, str]) -> None:
        if not items:
            return
        now_s = format_utc(datetime.now(timezone.utc))
        with self.write_conn() as conn:
            conn.executemany(
                """
                INSERT INTO collector_cursors(cursor_key, cursor_value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cursor_key) DO UPDATE SET
                    cursor_value=excluded.cursor_value,
                    updated_at=excluded.updated_at
                """,
                [(k, v, now_s) for k, v in items.items()],
            )

    def resolve_account_for_quota(self, quota_source: str, fallback: str | None = None) -> str | None:
        """Resolve uniquely configured active account_id matching a quota_source (None if missing or ambiguous)."""
        qs = (quota_source or "").strip().lower()
        if not qs:
            return None
        if not self._accounts_cache:
            return None if self._accounts_by_id or fallback is None else fallback
        matches = [acct["account_id"] for acct in self._accounts_cache if acct["quota_source"] == qs]
        if len(matches) == 1:
            return matches[0]
        return None

    def _resolve_account_id(
        self,
        agent_id: str,
        provider: str,
        explicit: str | None,
        *,
        allow_archived: bool = False,
    ) -> str:
        """P0-1 strict 6-tier order-independent account router (never guesses subscription on ambiguity).

        Priority:
          1. Valid active explicit account_id (archived accounts never accept new events)
          2. Exact configured routing rules (agent + raw provider > raw provider > agent-only > agent + norm platform)
          3. Explicit subscription lane hints (openai-codex / kimi-coding / kimi-code / dashscope-coding / dashscope-token-plan)
          4. Exact PAYG provider match (non-subscription accounts only)
          5. Unique unambiguous configured match (e.g. single-account subscription client like codex/antigravity/claude/kimi)
          6. Unmatched or ambiguous -> "unresolved" (NEVER guesses subscription identity)
        """
        if explicit and str(explicit).strip():
            cand_id = str(explicit).strip()
            cand = self._accounts_by_id.get(cand_id)
            if cand is not None and (allow_archived or not cand.get("archived")):
                return cand_id
            # Unregistered or archived explicit account_id is never trusted for new events; fall through to active routing.

        aid = (agent_id or "").strip().lower()
        prov = (provider or "").strip().lower()
        norm_plat = normalize_provider_platform(prov) if prov else ""
        active = [acct for acct in self._accounts_cache if aid not in acct["exclude_agents"]]
        if not active:
            return "unresolved"

        # Tier 2: Explicit routing rules
        # 2a. Exact agent + raw provider
        if aid and prov:
            t2a = [a["account_id"] for a in active if aid in a["routing_agents"] and prov in a["routing_providers"]]
            if len(t2a) == 1:
                return t2a[0]
            if len(t2a) > 1:
                return "unresolved"

        # 2b. Exact raw provider rule (no agent filter or agent explicitly linked)
        if prov:
            t2b = [
                a["account_id"]
                for a in active
                if not a["routing_agents"]
                and prov in a["routing_providers"]
                and (not a["linked_agents"] or aid in a["linked_agents"])
            ]
            if len(t2b) == 1:
                return t2b[0]
            if len(t2b) > 1:
                return "unresolved"

        # 2c. Agent-dedicated catch-all routing rule (routing.agents contains aid, routing.providers empty)
        if aid:
            t2c = [a["account_id"] for a in active if aid in a["routing_agents"] and not a["routing_providers"]]
            if len(t2c) == 1:
                return t2c[0]
            if len(t2c) > 1:
                return "unresolved"

        # 2d. Exact agent + normalized platform in routing.providers
        if aid and norm_plat:
            t2d = [a["account_id"] for a in active if aid in a["routing_agents"] and norm_plat in a["routing_providers"]]
            if len(t2d) == 1:
                return t2d[0]
            if len(t2d) > 1:
                return "unresolved"

        # Tier 3: Explicit subscription channel lanes (preserve raw provider before normalization)
        SUBSCRIPTION_LANES = {"openai-codex", "kimi-coding", "kimi-code", "dashscope-coding", "dashscope-token-plan"}
        if prov in SUBSCRIPTION_LANES:
            t3_exact = [a["account_id"] for a in active if a["account_id"] == prov or prov in a["routing_providers"]]
            if len(t3_exact) == 1:
                return t3_exact[0]
            t3_sub = [
                a["account_id"]
                for a in active
                if is_subscription_account_record(a) and a["platform"] == norm_plat
            ]
            if len(t3_sub) == 1:
                return t3_sub[0]
            return "unresolved"

        # Tier 4: Exact PAYG provider match (strictly non-subscription accounts; linked_agents narrows without forcing sub)
        if prov and prov != "unknown":
            t4 = [
                a["account_id"]
                for a in active
                if not is_subscription_account_record(a)
                and (prov in a["routing_providers"] or a["platform"] == norm_plat)
                and (not a["linked_agents"] or aid in a["linked_agents"])
            ]
            if len(t4) == 1:
                return t4[0]
            if len(t4) > 1:
                return "unresolved"

        # Tier 5: Unique unambiguous configured match
        # 5a. Dedicated single-account client ONLY (never catch-all for multi-provider clients like hanako,
        # and never bypass an explicit routing_providers constraint)
        MULTI_PROVIDER_CLIENTS = {"hanako"}
        if aid and aid not in MULTI_PROVIDER_CLIENTS:
            linked_only = [a for a in active if aid in a["linked_agents"]]
            if len(linked_only) == 1 and not linked_only[0]["routing_providers"]:
                return linked_only[0]["account_id"]

        # 5b. Unlinked PAYG platform match when no agent-scoped PAYG account matched
        if prov and prov != "unknown" and norm_plat:
            t5_payg = [
                a["account_id"]
                for a in active
                if not is_subscription_account_record(a) and a["platform"] == norm_plat
            ]
            if len(t5_payg) == 1:
                return t5_payg[0]

        # Tier 6: Unmatched or ambiguous -> unresolved (NEVER guess a subscription account)
        return "unresolved"

    def _is_subscription_account(self, account_id: str) -> bool:
        if not account_id or account_id == "unresolved":
            return False
        acct = self._accounts_by_id.get(account_id)
        if acct is not None:
            return is_subscription_account_record(acct)
        return False

    @staticmethod
    def _touch_event_task(conn, row, compaction_delta):
        # An event may arrive without a TaskUpsert, including a corrected stream reassigned to another task.
        conn.execute('''INSERT INTO tasks(task_id,agent_id,sub_agent_id,sub_agent_name,trigger_source,
            active_model,started_at,last_active_at,compaction_count) VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(task_id) DO UPDATE SET
                active_model=CASE WHEN excluded.last_active_at>=tasks.last_active_at THEN excluded.active_model ELSE tasks.active_model END,
                started_at=MIN(tasks.started_at,excluded.started_at), last_active_at=MAX(tasks.last_active_at,excluded.last_active_at),
                compaction_count=MAX(0,tasks.compaction_count+excluded.compaction_count)''',
            (row['task_id'], row['agent_id'], row['sub_agent_id'], row['sub_agent_name'],
             {'automation':'automation','subagent':'subagent'}.get(row['call_category'], 'user'),
             row['model_canonical'], row['occurred_at'], row['occurred_at'], compaction_delta))

    def ingest_batch(self, batch: IngestBatchRequest) -> dict[str, int]:
        """Atomically and idempotently ingest agents, tasks, usage events, quotas, and heartbeats."""
        now_utc = datetime.now(timezone.utc)
        now_s = format_utc(now_utc)
        inserted_events = 0
        enriched_events = 0
        upserted_tasks = 0
        inserted_quotas = 0
        heartbeat_changed = False
        inserted_task_ids: set[str] = set()
        touched_dates: set[str] = set()
        touched_accounts: set[str] = set()
        quota_latest_updated = False
        daily_keys, task_keys, ctx_keys = set(), set(), set()
        dirty_tasks, dirty_activity_keys, global_dirty = set(), set(), set()

        with self.write_conn() as conn:
            for a in batch.agents:
                seen = format_utc(parse_iso_utc(a.last_seen_at)) if a.last_seen_at else now_s
                conn.execute(
                    """
                    INSERT INTO agents(agent_id, display_name, platform, host_id, status, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(agent_id) DO UPDATE SET
                        display_name=COALESCE(NULLIF(excluded.display_name, ''), agents.display_name),
                        platform=excluded.platform,
                        host_id=excluded.host_id,
                        status=excluded.status,
                        last_seen_at=CASE WHEN excluded.last_seen_at > agents.last_seen_at THEN excluded.last_seen_at ELSE agents.last_seen_at END
                    """,
                    (a.agent_id, a.display_name, a.platform, a.host_id, a.status, seen),
                )

            for t in batch.tasks:
                started = format_utc(parse_iso_utc(t.started_at)) if t.started_at else now_s
                last_act = format_utc(parse_iso_utc(t.last_active_at)) if t.last_active_at else started
                ended = format_utc(parse_iso_utc(t.ended_at)) if t.ended_at else None
                proj = t.project_name or normalize_project_name(t.workspace_path)
                conn.execute(
                    """
                    INSERT INTO tasks(
                        task_id, agent_id, sub_agent_id, sub_agent_name, trigger_source,
                        parent_task_id, title, status, active_model, workspace_path,
                        project_name, compaction_count, started_at, last_active_at, ended_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        sub_agent_id=COALESCE(excluded.sub_agent_id, tasks.sub_agent_id),
                        sub_agent_name=COALESCE(excluded.sub_agent_name, tasks.sub_agent_name),
                        trigger_source=CASE WHEN excluded.trigger_source != 'user' THEN excluded.trigger_source ELSE tasks.trigger_source END,
                        parent_task_id=COALESCE(excluded.parent_task_id, tasks.parent_task_id),
                        title=CASE WHEN excluded.title != '' THEN excluded.title ELSE tasks.title END,
                        status=CASE
                            WHEN excluded.last_active_at >= tasks.last_active_at THEN excluded.status
                            ELSE tasks.status
                        END,
                        active_model=COALESCE(excluded.active_model, tasks.active_model),
                        workspace_path=COALESCE(excluded.workspace_path, tasks.workspace_path),
                        project_name=CASE WHEN excluded.project_name != '未归类工作区' THEN excluded.project_name ELSE tasks.project_name END,
                        compaction_count=MAX(tasks.compaction_count, excluded.compaction_count),
                        started_at=CASE WHEN excluded.started_at < tasks.started_at THEN excluded.started_at ELSE tasks.started_at END,
                        last_active_at=CASE WHEN excluded.last_active_at > tasks.last_active_at THEN excluded.last_active_at ELSE tasks.last_active_at END,
                        ended_at=COALESCE(excluded.ended_at, tasks.ended_at)
                    """,
                    (
                        t.task_id,
                        t.agent_id,
                        t.sub_agent_id,
                        t.sub_agent_name,
                        t.trigger_source,
                        t.parent_task_id,
                        t.title.strip(),
                        t.status,
                        t.active_model,
                        t.workspace_path,
                        proj,
                        int(t.compaction_count or 0),
                        started,
                        last_act,
                        ended,
                    ),
                )
                upserted_tasks += 1

            for ev in batch.events:
                dt_utc = parse_iso_utc(ev.occurred_at)
                occ_s = format_utc(dt_utc)
                local_date, local_hour = to_local_date_hour(dt_utc, self.timezone_name)
                canonical, inferred_effort = self.pricing.canonicalize_model(ev.model_canonical or ev.model_raw)
                effort = ev.thinking_effort or inferred_effort
                account_id = self._resolve_account_id(ev.agent_id, ev.provider, ev.account_id)

                in_u = max(0, int(ev.input_uncached or 0))
                cr = max(0, int(ev.cache_read or 0))
                cw = max(0, int(ev.cache_write or 0))
                out_t = max(0, int(ev.output_total or 0))
                reas = max(0, int(ev.reasoning_tokens or 0))
                tot = int(ev.total_tokens) if ev.total_tokens is not None else (in_u + cr + cw + out_t)
                if tot < in_u + cr + cw + out_t:
                    tot = in_u + cr + cw + out_t

                ctx_tok = max(0, ev.context_tokens) if ev.context_tokens is not None else (in_u + cr + cw)
                ctx_win = self.pricing.get_context_window(canonical, ev.context_window)

                dur_ms = int(ev.duration_ms) if ev.duration_ms is not None and ev.duration_ms > 0 else None
                tps = ev.decode_tps
                if tps is None and dur_ms and dur_ms > 0 and out_t > 0:
                    tps = round(out_t / (dur_ms / 1000.0), 2)

                reported = ev.cost_usd if ev.cost_is_reported or (ev.cost_usd is not None and ev.cost_usd > 0) else None
                detail = self.pricing.compute_cost_detailed(canonical, in_u, cr, cw, out_t, dt_utc,
                                                            self._is_subscription_account(account_id), reported)
                cost_usd, cost_source = detail['cost_usd'], detail['cost_source']
                savings_usd = ev.cache_savings_usd if (ev.cache_savings_usd or 0) > 0 else detail['cache_savings_usd']
                tier = ev.pricing_tier or detail['pricing_tier']
                tools_json = json.dumps(ev.tool_names or [], ensure_ascii=False)
                tools_cnt = max(int(ev.tool_calls_count or 0), len(ev.tool_names or []))
                row = dict(event_id=ev.event_id, agent_id=ev.agent_id, task_id=ev.task_id, account_id=account_id,
                           sub_agent_name=ev.sub_agent_name or None, sub_agent_id=ev.sub_agent_id,
                           provider=ev.provider or 'unknown', model_raw=ev.model_raw, model_canonical=canonical,
                           call_category=ev.call_category, thinking_effort=effort, turn_index=ev.turn_index,
                           input_uncached=in_u, cache_read=cr, cache_write=cw, output_total=out_t,
                           total_tokens=tot, reasoning_tokens=reas, context_tokens=ctx_tok, context_window=ctx_win,
                           duration_ms=dur_ms, duration_quality=ev.duration_quality, ttft_ms=ev.ttft_ms,
                           decode_tps=tps, status=ev.status, stop_reason=ev.stop_reason,
                           error_message=ev.error_message[:500] if ev.error_message else None,
                           tool_names_json=tools_json, tool_calls_count=tools_cnt, reported_cost_usd=reported,
                           cost_usd=cost_usd, cost_source=cost_source, pricing_model_id=detail['pricing_model_id'],
                           pricing_version=detail['pricing_version'], pricing_period_id=detail['pricing_period_id'],
                           cache_savings_usd=savings_usd,
                           pricing_tier=tier, occurred_at=occ_s, local_date=local_date, local_hour=local_hour)
                old = conn.execute('SELECT * FROM usage_events WHERE event_id=?', (ev.event_id,)).fetchone()
                if old is None:
                    _insert_row(conn, 'usage_events', row)
                    end = _epoch_ms(dt_utc)
                    if ev.task_id in dirty_tasks or not self._append_activity(
                            conn, ev.task_id, local_date, end, dur_ms, ev.duration_quality, global_dirty):
                        dirty_tasks.add(ev.task_id)
                        dirty_activity_keys.update(self._activity_keys(ev.task_id, local_date, end))
                    inserted_events += 1
                    inserted_task_ids.add(ev.task_id)
                    touched_dates.add(local_date)
                    if account_id:
                        touched_accounts.add(str(account_id))
                    ctx_eff = ctx_tok if (ctx_tok is not None and ctx_tok > 0) else (in_u + cr)
                    ctx_fill = (ctx_eff * 100.0 / ctx_win) if (ctx_win and ctx_win > 0) else 0.0
                    is_slow = self._is_slow_event(dur_ms, tps, out_t)
                    is_okill = self._is_overkill_event(canonical, effort, out_t, ev.status)
                    self._upsert_rollups_delta(
                        conn,
                        local_date=local_date,
                        agent_id=ev.agent_id,
                        sub_agent_key=str(ev.sub_agent_name or ev.sub_agent_id or ""),
                        account_id=str(account_id or ""),
                        provider=str(ev.provider or "unknown"),
                        model_canonical=canonical,
                        call_category=ev.call_category,
                        pricing_tier=tier,
                        cost_source=cost_source,
                        task_id=ev.task_id,
                        req_delta=1,
                        err_delta=1 if ev.status != "ok" else 0,
                        in_u_delta=in_u,
                        cr_delta=cr,
                        cw_delta=cw,
                        out_delta=out_t,
                        reas_delta=reas,
                        tot_delta=tot,
                        cost_delta=cost_usd,
                        sav_delta=savings_usd,
                        dur_sum_delta=dur_ms if (dur_ms and dur_ms > 0) else 0,
                        dur_cnt_delta=1 if (dur_ms and dur_ms > 0) else 0,
                        tps_sum_delta=float(tps) if tps is not None else 0.0,
                        tps_cnt_delta=1 if tps is not None else 0,
                        slow_req_delta=1 if is_slow else 0,
                        slow_dur_delta=(dur_ms if (is_slow and dur_ms and dur_ms > 0) else 0),
                        slow_tps_sum_delta=(float(tps) if (is_slow and tps is not None and tps > 0) else 0.0),
                        slow_tps_cnt_delta=(1 if (is_slow and tps is not None and tps > 0) else 0),
                        slow_tok_delta=(tot if is_slow else 0),
                        overkill_req_delta=1 if is_okill else 0,
                        overkill_tok_delta=(tot if is_okill else 0),
                        overkill_cost_delta=(cost_usd if is_okill else 0.0),
                        tools_delta=tools_cnt,
                        ctx_tokens_obs=ctx_eff,
                        ctx_fill_pct_obs=ctx_fill,
                        ctx_bucket_obs=self._ctx_bucket_name(ctx_eff),
                        occurred_at=occ_s,
                    )
                    self._touch_event_task(conn, row, int(ev.call_category == 'compaction'))
                else:
                    if old['agent_id'] != ev.agent_id:
                        continue
                    if not (ev.agent_id == 'claude' and (
                        out_t > old['output_total'] or tot > old['total_tokens'] or
                        (out_t == old['output_total'] and tot == old['total_tokens'] and occ_s >= old['occurred_at'])
                    )):
                        # A replay/partial record can fill missing telemetry or newly authoritative reported cost, never regress usage.
                        update = dict(old)
                        for k in ('duration_ms','decode_tps','thinking_effort','stop_reason','error_message','ttft_ms'):
                            if update[k] is None:
                                update[k] = row[k]
                        if old['duration_ms'] is None and dur_ms is not None:
                            update['duration_quality'] = ev.duration_quality
                        if old['reported_cost_usd'] is None and row['reported_cost_usd'] is not None:
                            for ck in ('reported_cost_usd', 'cost_usd', 'cost_source', 'cache_savings_usd', 'pricing_model_id', 'pricing_version', 'pricing_period_id'):
                                update[ck] = row[ck]
                        update['tool_calls_count'] = max(old['tool_calls_count'], tools_cnt)
                        if old['tool_names_json'] == '[]':
                            update['tool_names_json'] = tools_json
                        row = update
                    if all(old[k] == v for k,v in row.items()):
                        continue
                    # Preserve rowid: fork dedup uses it as an origin tie-breaker.
                    changed = {k: v for k,v in row.items() if old[k] != v}
                    conn.execute('UPDATE usage_events SET ' + ','.join(f'{k}=?' for k in changed)
                                 + ' WHERE event_id=?', (*changed.values(), row['event_id']))
                    if changed.keys() & {'task_id', 'call_category', 'model_canonical', 'occurred_at'}:
                        moved = row['task_id'] != old['task_id']
                        if moved:
                            inserted_task_ids.add(row['task_id'])
                            if old['call_category'] == 'compaction':
                                conn.execute('UPDATE tasks SET compaction_count=MAX(0,compaction_count-1) WHERE task_id=?',
                                             (old['task_id'],))
                        self._touch_event_task(conn, row, int(row['call_category'] == 'compaction')
                                              - int(not moved and old['call_category'] == 'compaction'))
                    enriched_events += 1
                    for record in (old, row):
                        day, task = record['local_date'], record['task_id']
                        self._mark_rollup_groups(record, daily_keys, task_keys, ctx_keys)
                        dirty_tasks.add(task)
                        dirty_activity_keys.update(self._activity_keys(task, day, _epoch_ms(parse_iso_utc(record['occurred_at']))))
                        touched_dates.add(day)
                        touched_accounts.add(record['account_id'])

            for key in daily_keys:
                self._rebuild_daily_rollup(conn, key)
            for key in task_keys:
                self._rebuild_task_daily_rollup(conn, key)
            for key in ctx_keys:
                self._rebuild_daily_ctx_rollup(conn, key)
            self._flush_activity(conn, dirty_activity_keys, global_dirty)
            touched_dates.update(global_dirty)

            for q in batch.quotas:
                inserted_quotas += self._record_quota(conn, q, now_s)
                # The next probe in this transaction must see this source head.
                quota_latest_updated |= publish_quota_latest_for_window(conn, q.account_id, q.window_name)
                touched_accounts.add(q.account_id)

            for hb in batch.heartbeats:
                sync_s = format_utc(parse_iso_utc(hb.last_sync_at))
                prev_hb = conn.execute(
                    "SELECT status, error_message FROM collector_heartbeats WHERE adapter_id = ?",
                    (hb.adapter_id,),
                ).fetchone()
                if (
                    prev_hb is None
                    or str(prev_hb["status"] or "") != str(hb.status or "")
                    or (prev_hb["error_message"] or None) != (hb.error_message or None)
                ):
                    heartbeat_changed = True
                conn.execute(
                    """
                    INSERT INTO collector_heartbeats(adapter_id, status, last_sync_at, events_ingested, error_message)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(adapter_id) DO UPDATE SET
                        status=excluded.status,
                        last_sync_at=excluded.last_sync_at,
                        events_ingested=collector_heartbeats.events_ingested + excluded.events_ingested,
                        error_message=excluded.error_message
                    """,
                    (hb.adapter_id, hb.status, sync_s, int(hb.events_ingested or 0), hb.error_message),
                )

            if batch.cursors:
                conn.executemany(
                    """
                    INSERT INTO collector_cursors(cursor_key, cursor_value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(cursor_key) DO UPDATE SET
                        cursor_value=excluded.cursor_value,
                        updated_at=excluded.updated_at
                    """,
                    [(str(k), str(v), now_s) for k, v in batch.cursors.items()],
                )

            if inserted_task_ids:
                tids_list = list(inserted_task_ids)
                for i in range(0, len(tids_list), 400):
                    chunk = tids_list[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(f"DELETE FROM historical_backfills WHERE task_id IN ({ph})", chunk)

        if inserted_events > 0 or enriched_events > 0 or upserted_tasks > 0 or inserted_quotas > 0 or quota_latest_updated:
            self.bump_data_version(
                touched_dates=touched_dates,
                quota_changed=(inserted_quotas > 0 or quota_latest_updated),
                touched_accounts=touched_accounts,
                task_changed=bool(upserted_tasks or inserted_events or enriched_events),
            )
        if heartbeat_changed:
            self.bump_heartbeat_version()

        return {
            "inserted_events": inserted_events,
            "enriched_events": enriched_events,
            "upserted_tasks": upserted_tasks,
            "inserted_quotas": inserted_quotas,
        }

    def _build_reprice_plan(
        self,
        conn: sqlite3.Connection,
        *,
        start_utc: str | None = None,
        end_utc: str | None = None,
        models: list[str] | None = None,
        accounts: list[str] | None = None,
        only_changed: bool = False,
    ) -> tuple[list[tuple[Any, ...]], dict[str, Any]]:
        from .adapters.antigravity import infer_antigravity_provider

        clauses: list[str] = []
        params: list[Any] = []
        if start_utc:
            clauses.append("occurred_at >= ?")
            params.append(format_utc(parse_iso_utc(start_utc)))
        if end_utc:
            clauses.append("occurred_at < ?")
            params.append(format_utc(parse_iso_utc(end_utc)))
        if models:
            norm_models = sorted({str(m).strip().lower() for m in models if str(m).strip()})
            if norm_models:
                ph = ",".join("?" for _ in norm_models)
                clauses.append(f"(LOWER(model_canonical) IN ({ph}) OR LOWER(model_raw) IN ({ph}))")
                params.extend(norm_models)
                params.extend(norm_models)
        if accounts:
            norm_accts = sorted({str(a).strip() for a in accounts if str(a).strip()})
            if norm_accts:
                ph = ",".join("?" for _ in norm_accts)
                clauses.append(f"account_id IN ({ph})")
                params.extend(norm_accts)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"""
            SELECT event_id, agent_id, account_id, provider, model_raw, model_canonical,
                   thinking_effort, context_window, input_uncached, cache_read, cache_write,
                   output_total, reported_cost_usd, occurred_at, cost_usd, cost_source,
                   cache_savings_usd, pricing_tier, pricing_model_id, pricing_version, pricing_period_id
            FROM usage_events
            {where_sql}
            """,
            params,
        ).fetchall()
        known_accounts = set(self._accounts_by_id.keys()) | {
            str(row[0]) for row in conn.execute("SELECT account_id FROM accounts").fetchall()
        }

        updates: list[tuple[Any, ...]] = []
        old_total_usd = 0.0
        new_total_usd = 0.0
        changed_events = 0
        skipped_reported = 0
        by_model: dict[str, dict[str, Any]] = {}
        by_account: dict[str, dict[str, Any]] = {}

        for r in rows:
            raw = r["model_raw"] if r["model_raw"] not in ("unknown", "", None) else r["model_canonical"]
            canonical, inferred_effort = self.pricing.canonicalize_model(raw)
            effort = r["thinking_effort"] or inferred_effort
            prov = str(r["provider"] or "unknown")
            if r["agent_id"] == "antigravity":
                prov = infer_antigravity_provider(str(r["model_raw"] or canonical))
            cur_acct = str(r["account_id"] or "")
            if cur_acct and cur_acct in known_accounts:
                acct_id = cur_acct
            elif not cur_acct or cur_acct.endswith("-account"):
                resolved_acct = self._resolve_account_id(
                    str(r["agent_id"] or ""), prov, cur_acct or None, allow_archived=True
                )
                acct_id = resolved_acct if (not cur_acct or resolved_acct in known_accounts) else cur_acct
            else:
                acct_id = cur_acct
            ctx_win = self.pricing.get_context_window(canonical, r["context_window"])
            is_sub = self._is_subscription_account(acct_id)
            detail = self.pricing.compute_cost_detailed(
                canonical,
                r["input_uncached"],
                r["cache_read"],
                r["cache_write"],
                r["output_total"],
                r["occurred_at"],
                is_sub,
                r["reported_cost_usd"],
            )

            old_cost = float(r["cost_usd"] or 0.0)
            new_cost = float(detail["cost_usd"] or 0.0)
            old_total_usd += old_cost
            new_total_usd += new_cost
            if r["reported_cost_usd"] is not None:
                skipped_reported += 1

            old_period = r["pricing_period_id"]
            new_period = detail["pricing_period_id"]
            materially_changed = (
                canonical != r["model_canonical"]
                or effort != r["thinking_effort"]
                or prov != str(r["provider"] or "unknown")
                or acct_id != cur_acct
                or ctx_win != r["context_window"]
                or abs(new_cost - old_cost) > 1e-9
                or detail["cost_source"] != r["cost_source"]
                or abs(float(detail["cache_savings_usd"] or 0.0) - float(r["cache_savings_usd"] or 0.0)) > 1e-9
                or detail["pricing_tier"] != r["pricing_tier"]
                or detail["pricing_model_id"] != (r["pricing_model_id"] or "")
            )
            if materially_changed:
                changed_events += 1
                mstat = by_model.setdefault(
                    canonical,
                    {
                        "model": canonical,
                        "events_changed": 0,
                        "old_usd": 0.0,
                        "new_usd": 0.0,
                        "periods": set(),
                    },
                )
                mstat["events_changed"] += 1
                mstat["old_usd"] += old_cost
                mstat["new_usd"] += new_cost
                if new_period:
                    mstat["periods"].add(new_period)

                astat = by_account.setdefault(
                    acct_id or "unresolved",
                    {
                        "account_id": acct_id or "unresolved",
                        "events_changed": 0,
                        "old_usd": 0.0,
                        "new_usd": 0.0,
                    },
                )
                astat["events_changed"] += 1
                astat["old_usd"] += old_cost
                astat["new_usd"] += new_cost

            if (not only_changed) or materially_changed or (old_period is None and new_period != ""):
                updates.append(
                    (
                        canonical,
                        effort,
                        prov,
                        acct_id,
                        ctx_win,
                        detail["cost_usd"],
                        detail["cost_source"],
                        detail["cache_savings_usd"],
                        detail["pricing_tier"],
                        detail["pricing_model_id"],
                        detail["pricing_version"],
                        new_period,
                        r["event_id"],
                    )
                )

        fx = float(self.pricing.fx or 7.25)
        model_rows = [
            {
                "model": m["model"],
                "events_changed": m["events_changed"],
                "old_usd": round(m["old_usd"], 4),
                "new_usd": round(m["new_usd"], 4),
                "delta_usd": round(m["new_usd"] - m["old_usd"], 4),
                "delta_cny": round((m["new_usd"] - m["old_usd"]) * fx, 2),
                "periods_applied": sorted(m["periods"]),
            }
            for m in sorted(by_model.values(), key=lambda x: abs(x["new_usd"] - x["old_usd"]), reverse=True)
        ]
        acct_rows = [
            {
                "account_id": a["account_id"],
                "events_changed": a["events_changed"],
                "old_usd": round(a["old_usd"], 4),
                "new_usd": round(a["new_usd"], 4),
                "delta_usd": round(a["new_usd"] - a["old_usd"], 4),
                "delta_cny": round((a["new_usd"] - a["old_usd"]) * fx, 2),
            }
            for a in sorted(by_account.values(), key=lambda x: abs(x["new_usd"] - x["old_usd"]), reverse=True)
        ]
        delta_usd = new_total_usd - old_total_usd
        summary = {
            "scanned_events": len(rows),
            "changed_events": changed_events,
            "unchanged_events": len(rows) - changed_events,
            "skipped_reported_events": skipped_reported,
            "old_total_usd": round(old_total_usd, 4),
            "new_total_usd": round(new_total_usd, 4),
            "delta_usd": round(delta_usd, 4),
            "delta_cny": round(delta_usd * fx, 2),
            "fx_cny_per_usd": fx,
            "scope": {
                "start_utc": start_utc,
                "end_utc": end_utc,
                "models": models,
                "accounts": accounts,
            },
            "by_model": model_rows,
            "by_account": acct_rows,
        }
        return updates, summary

    def _reprice_in_conn(self, conn: sqlite3.Connection) -> int:
        updates, _ = self._build_reprice_plan(conn, only_changed=False)
        conn.executemany(
            """
            UPDATE usage_events
            SET model_canonical = ?, thinking_effort = ?, provider = ?, account_id = ?,
                context_window = ?, cost_usd = ?, cost_source = ?, cache_savings_usd = ?, pricing_tier = ?,
                pricing_model_id = ?, pricing_version = ?, pricing_period_id = ?
            WHERE event_id = ?
            """,
            updates,
        )
        return len(updates)

    def preview_recompute_costs(
        self,
        *,
        start_utc: str | None = None,
        end_utc: str | None = None,
        models: list[str] | None = None,
        accounts: list[str] | None = None,
    ) -> dict[str, Any]:
        """Pure read-only dry-run preview of how current pricing.yaml would affect scoped events."""
        with self.read_conn() as conn:
            _, summary = self._build_reprice_plan(
                conn,
                start_utc=start_utc,
                end_utc=end_utc,
                models=models,
                accounts=accounts,
                only_changed=True,
            )
        return summary

    def recompute_costs(
        self,
        *,
        start_utc: str | None = None,
        end_utc: str | None = None,
        models: list[str] | None = None,
        accounts: list[str] | None = None,
        only_changed: bool = True,
        update_pricing_hash: bool = True,
    ) -> dict[str, Any]:
        """Scoped, non-destructive cost recomputation with rollup consistency."""
        is_full_scope = not any((start_utc, end_utc, models, accounts))
        with self.write_conn() as conn:
            updates, summary = self._build_reprice_plan(
                conn,
                start_utc=start_utc,
                end_utc=end_utc,
                models=models,
                accounts=accounts,
                only_changed=only_changed,
            )
            if updates:
                conn.executemany(
                    """
                    UPDATE usage_events
                    SET model_canonical = ?, thinking_effort = ?, provider = ?, account_id = ?,
                        context_window = ?, cost_usd = ?, cost_source = ?, cache_savings_usd = ?, pricing_tier = ?,
                        pricing_model_id = ?, pricing_version = ?, pricing_period_id = ?
                    WHERE event_id = ?
                    """,
                    updates,
                )
                self._rebuild_rollups_in_conn(conn)
                self._rebuild_all_activity(conn)
                self._rebuild_quota_latest_in_conn(conn)
            if update_pricing_hash and is_full_scope:
                now_s = format_utc(datetime.now(timezone.utc))
                conn.execute(
                    "INSERT OR REPLACE INTO collector_cursors VALUES (?, ?, ?)",
                    ("hub:pricing_sha256", self.pricing.config_sha256, now_s),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO collector_cursors VALUES (?, ?, ?)",
                    ("hub:pricing_pending_diff_json", "", now_s),
                )
        if updates:
            self.bump_data_version()
        return {**summary, "updated_events": len(updates), "only_changed": only_changed}

    def normalize_hanako_openai_cache_writes(self) -> dict[str, Any]:
        """Idempotently fold Hanako's synthetic OpenAI Responses cache_write tokens into input_uncached."""
        with self.write_conn() as conn:
            rows = conn.execute(
                """
                SELECT event_id, account_id, model_canonical, input_uncached, cache_read, cache_write,
                       output_total, occurred_at, reported_cost_usd, cost_usd
                FROM usage_events
                WHERE agent_id = 'hanako' AND provider = 'openai'
                  AND cache_write > 0 AND input_uncached <= 16
                  AND reported_cost_usd IS NULL
                """
            ).fetchall()
            if not rows:
                return {"normalized_events": 0, "old_usd": 0.0, "new_usd": 0.0, "delta_usd": 0.0}
            updates = []
            old_usd = 0.0
            new_usd = 0.0
            for r in rows:
                new_in_u = int(r["input_uncached"] or 0) + int(r["cache_write"] or 0)
                cr = int(r["cache_read"] or 0)
                out_t = int(r["output_total"] or 0)
                is_sub = self._is_subscription_account(str(r["account_id"] or ""))
                detail = self.pricing.compute_cost_detailed(
                    str(r["model_canonical"]),
                    new_in_u,
                    cr,
                    0,
                    out_t,
                    r["occurred_at"],
                    is_sub,
                    None,
                )
                old_usd += float(r["cost_usd"] or 0.0)
                new_usd += float(detail["cost_usd"] or 0.0)
                updates.append(
                    (
                        new_in_u,
                        0,
                        detail["cost_usd"],
                        detail["cost_source"],
                        detail["cache_savings_usd"],
                        detail["pricing_tier"],
                        detail["pricing_model_id"],
                        detail["pricing_version"],
                        detail["pricing_period_id"],
                        r["event_id"],
                    )
                )
            conn.executemany(
                """
                UPDATE usage_events
                SET input_uncached = ?, cache_write = ?, cost_usd = ?, cost_source = ?,
                    cache_savings_usd = ?, pricing_tier = ?, pricing_model_id = ?,
                    pricing_version = ?, pricing_period_id = ?
                WHERE event_id = ?
                """,
                updates,
            )
            self._rebuild_rollups_in_conn(conn)
            self._rebuild_all_activity(conn)
        self.bump_data_version()
        return {
            "normalized_events": len(updates),
            "old_usd": round(old_usd, 4),
            "new_usd": round(new_usd, 4),
            "delta_usd": round(new_usd - old_usd, 4),
            "delta_cny": round((new_usd - old_usd) * float(self.pricing.fx or 7.25), 2),
        }

    def get_pricing_pending_diff(self) -> dict[str, Any] | None:
        raw = self.get_cursor("hub:pricing_pending_diff_json")
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def get_active_model_usage_summary(self, days: int = 30) -> dict[str, Any]:
        """Summarize active models across all time and recent N days for pricing audits & weekly scans."""
        cutoff_iso = format_utc(datetime.now(timezone.utc) - timedelta(days=max(1, int(days))))
        with self.read_conn() as conn:
            all_rows = conn.execute(
                """
                SELECT model_canonical,
                       COUNT(*) AS events,
                       SUM(total_tokens) AS total_tokens,
                       ROUND(SUM(cost_usd), 4) AS cost_usd,
                       MIN(occurred_at) AS first_seen,
                       MAX(occurred_at) AS last_seen,
                       SUM(CASE WHEN cost_source = 'default_fallback' THEN 1 ELSE 0 END) AS fallback_events,
                       SUM(CASE WHEN occurred_at >= ? THEN 1 ELSE 0 END) AS recent_events,
                       ROUND(SUM(CASE WHEN occurred_at >= ? THEN cost_usd ELSE 0 END), 4) AS recent_cost_usd
                FROM usage_events
                GROUP BY model_canonical
                ORDER BY SUM(cost_usd) DESC
                """,
                (cutoff_iso, cutoff_iso),
            ).fetchall()
            period_rows = conn.execute(
                """
                SELECT model_canonical, COALESCE(pricing_period_id, '') AS pricing_period_id,
                       COUNT(*) AS events, ROUND(SUM(cost_usd), 4) AS cost_usd
                FROM usage_events
                WHERE pricing_period_id IS NOT NULL AND pricing_period_id != ''
                GROUP BY model_canonical, pricing_period_id
                ORDER BY model_canonical, pricing_period_id
                """
            ).fetchall()

        periods_by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for pr in period_rows:
            periods_by_model[str(pr["model_canonical"])].append(
                {
                    "period_id": str(pr["pricing_period_id"]),
                    "events": int(pr["events"]),
                    "cost_usd": float(pr["cost_usd"] or 0.0),
                }
            )

        models_out: list[dict[str, Any]] = []
        recent_models: list[str] = []
        unpriced_models: list[dict[str, Any]] = []
        for r in all_rows:
            m = str(r["model_canonical"])
            _, matched_key, is_fallback = self.pricing.resolve_rate_card_with_key(m)
            item = {
                "model": m,
                "matched_rate_key": matched_key,
                "is_fallback": is_fallback or int(r["fallback_events"] or 0) > 0,
                "events": int(r["events"] or 0),
                "recent_events": int(r["recent_events"] or 0),
                "total_tokens": int(r["total_tokens"] or 0),
                "cost_usd": float(r["cost_usd"] or 0.0),
                "recent_cost_usd": float(r["recent_cost_usd"] or 0.0),
                "first_seen": r["first_seen"],
                "last_seen": r["last_seen"],
                "applied_periods": periods_by_model.get(m, []),
            }
            models_out.append(item)
            if item["recent_events"] > 0:
                recent_models.append(m)
            if item["is_fallback"] and item["total_tokens"] > 0:
                unpriced_models.append(item)

        return {
            "lookback_days": int(days),
            "cutoff_utc": cutoff_iso,
            "total_models_seen": len(models_out),
            "recent_active_models": recent_models,
            "unpriced_models": unpriced_models,
            "models": models_out,
        }

    def recompute_all_costs(self) -> int:
        with self.write_conn() as conn:
            updated = self._reprice_in_conn(conn)
            self._rebuild_rollups_in_conn(conn)
            self._rebuild_all_activity(conn)
            self._rebuild_quota_latest_in_conn(conn)
            now_s = format_utc(datetime.now(timezone.utc))
            conn.execute('INSERT OR REPLACE INTO collector_cursors VALUES (?, ?, ?)',
                         ('hub:pricing_sha256', self.pricing.config_sha256, now_s))
            conn.execute('INSERT OR REPLACE INTO collector_cursors VALUES (?, ?, ?)',
                         ('hub:pricing_pending_diff_json', '', now_s))
        self.bump_data_version()
        return updated

    def delete_events_and_rebuild(self, event_ids: list[str]) -> int:
        """Delete verified duplicate/invalid events by exact event_id and atomically rebuild rollups & activity."""
        ids = sorted({str(eid).strip() for eid in event_ids if str(eid).strip()})
        if not ids:
            return 0
        deleted = 0
        with self.write_conn() as conn:
            for i in range(0, len(ids), 400):
                chunk = ids[i : i + 400]
                ph = ",".join("?" for _ in chunk)
                cur = conn.execute(f"DELETE FROM usage_events WHERE event_id IN ({ph})", chunk)
                deleted += int(cur.rowcount or 0)
            if deleted > 0:
                self._rebuild_rollups_in_conn(conn)
                self._rebuild_all_activity(conn)
        if deleted > 0:
            self.bump_data_version()
        return deleted

    def replace_agent_historical_backfills(self, agent_id: str, items: list[dict[str, Any]]) -> int:
        """Atomically replace historical_backfills rows for an agent (never touching usage_events)."""
        with self.write_conn() as conn:
            conn.execute("DELETE FROM historical_backfills WHERE agent_id = ?", (agent_id,))
            if items:
                conn.executemany(
                    """
                    INSERT INTO historical_backfills(
                        task_id, agent_id, source_kind, raw_tokens_used, inherited_base_tokens,
                        effective_tokens, is_fork_adjusted, fork_parent_task_id, model_raw, model_canonical,
                        estimated_cost_usd, title, workspace_path, project_name, parent_task_id,
                        trigger_source, created_at, updated_at, local_date, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            str(it["task_id"]),
                            str(it.get("agent_id") or agent_id),
                            str(it.get("source_kind") or "historical_backfill"),
                            int(it.get("raw_tokens_used") or 0),
                            int(it.get("inherited_base_tokens") or 0),
                            int(it.get("effective_tokens") or 0),
                            1 if it.get("is_fork_adjusted") else 0,
                            it.get("fork_parent_task_id"),
                            str(it.get("model_raw") or "unknown"),
                            str(it.get("model_canonical") or "unknown"),
                            float(it.get("estimated_cost_usd") or 0.0),
                            str(it.get("title") or ""),
                            it.get("workspace_path"),
                            str(it.get("project_name") or "未归类工作区"),
                            it.get("parent_task_id"),
                            str(it.get("trigger_source") or "user"),
                            str(it.get("created_at") or ""),
                            str(it.get("updated_at") or ""),
                            str(it.get("local_date") or ""),
                            str(it.get("note") or ""),
                        )
                        for it in items
                    ],
                )
        self.bump_data_version()
        return len(items)

    def clear_historical_backfills(self, agent_id: str | None = None) -> int:
        with self.write_conn() as conn:
            if agent_id:
                cur = conn.execute("DELETE FROM historical_backfills WHERE agent_id = ?", (agent_id,))
            else:
                cur = conn.execute("DELETE FROM historical_backfills")
            deleted = cur.rowcount
        if deleted > 0:
            self.bump_data_version()
        return deleted

    def list_historical_backfills(self, agent_id: str | None = None, limit: int = 200) -> dict[str, Any]:
        with self.read_conn() as conn:
            where = "WHERE agent_id = ?" if agent_id else ""
            params: list[Any] = [agent_id] if agent_id else []
            sum_row = conn.execute(
                f"""
                SELECT COUNT(*) AS thread_count,
                       SUM(CASE WHEN is_fork_adjusted = 1 THEN 1 ELSE 0 END) AS fork_adjusted_threads,
                       COALESCE(SUM(raw_tokens_used), 0) AS raw_tokens_used,
                       COALESCE(SUM(inherited_base_tokens), 0) AS deducted_inherited_tokens,
                       COALESCE(SUM(effective_tokens), 0) AS effective_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd
                FROM historical_backfills {where}
                """,
                params,
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT * FROM historical_backfills {where}
                ORDER BY effective_tokens DESC, updated_at DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
            items = [
                {
                    **dict(r),
                    "is_fork_adjusted": bool(r["is_fork_adjusted"]),
                }
                for r in rows
            ]
            return {
                "source_kind": "historical_backfill",
                "thread_count": int(sum_row["thread_count"] or 0) if sum_row else 0,
                "fork_adjusted_threads": int(sum_row["fork_adjusted_threads"] or 0) if sum_row else 0,
                "raw_tokens_used": int(sum_row["raw_tokens_used"] or 0) if sum_row else 0,
                "deducted_inherited_tokens": int(sum_row["deducted_inherited_tokens"] or 0) if sum_row else 0,
                "effective_tokens": int(sum_row["effective_tokens"] or 0) if sum_row else 0,
                "estimated_cost_usd": round(float(sum_row["estimated_cost_usd"] or 0.0), 4) if sum_row else 0.0,
                "items": items,
            }

    def replace_skydive_observations(
        self,
        windows: list[dict[str, Any]],
        tasks: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Atomically replace isolated Skydive observation tables (never writes to usage_events)."""
        with self.write_conn() as conn:
            conn.execute("DELETE FROM skydive_tasks")
            conn.execute("DELETE FROM skydive_windows")
            if windows:
                conn.executemany(
                    """
                    INSERT INTO skydive_windows(
                        window_id, account_id, scope_id, start_at, end_at, local_date,
                        task_count, history_item_count, kinds_json,
                        quota_before_pct, quota_after_pct, raw_delta_pct,
                        concurrent_codex_tokens, concurrent_codex_equiv_usd, concurrent_codex_est_pct,
                        skydive_delta_pct, est_sub_cash_alloc_usd, est_equiv_usd_low, est_equiv_usd_high,
                        calibration_note, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            str(w["window_id"]),
                            str(w.get("account_id") or "codex-pro"),
                            str(w.get("scope_id") or "default"),
                            str(w.get("start_at") or ""),
                            str(w.get("end_at") or ""),
                            str(w.get("local_date") or ""),
                            int(w.get("task_count") or 0),
                            int(w.get("history_item_count") or 0),
                            str(w.get("kinds_json") or "{}"),
                            w.get("quota_before_pct"),
                            w.get("quota_after_pct"),
                            w.get("raw_delta_pct"),
                            int(w.get("concurrent_codex_tokens") or 0),
                            float(w.get("concurrent_codex_equiv_usd") or 0.0),
                            float(w.get("concurrent_codex_est_pct") or 0.0),
                            w.get("skydive_delta_pct"),
                            float(w.get("est_sub_cash_alloc_usd") or 0.0),
                            float(w.get("est_equiv_usd_low") or 0.0),
                            float(w.get("est_equiv_usd_high") or 0.0),
                            str(w.get("calibration_note") or ""),
                            str(w.get("updated_at") or ""),
                        )
                        for w in windows
                    ],
                )
            if tasks:
                conn.executemany(
                    """
                    INSERT INTO skydive_tasks(
                        task_id, window_id, scope_id, title, request_preview,
                        created_at, updated_at, local_date, wire_bytes, history_item_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            str(t["task_id"]),
                            str(t["window_id"]),
                            str(t.get("scope_id") or "default"),
                            str(t.get("title") or ""),
                            str(t.get("request_preview") or ""),
                            str(t.get("created_at") or ""),
                            str(t.get("updated_at") or ""),
                            str(t.get("local_date") or ""),
                            int(t.get("wire_bytes") or 0),
                            int(t.get("history_item_count") or 0),
                        )
                        for t in tasks
                    ],
                )
        self.bump_data_version()
        return {"written_windows": len(windows), "written_tasks": len(tasks)}

    def list_skydive_observations(
        self,
        *,
        limit_windows: int = 50,
        limit_tasks: int = 200,
    ) -> dict[str, Any]:
        with self.read_conn() as conn:
            sum_row = conn.execute(
                """
                SELECT COUNT(*) AS window_count,
                       COALESCE(SUM(task_count), 0) AS task_count,
                       COALESCE(SUM(history_item_count), 0) AS history_item_count,
                       COALESCE(SUM(COALESCE(skydive_delta_pct, 0.0)), 0.0) AS total_skydive_delta_pct,
                       COALESCE(SUM(est_sub_cash_alloc_usd), 0.0) AS total_est_sub_cash_alloc_usd,
                       COALESCE(SUM(est_equiv_usd_low), 0.0) AS total_est_equiv_usd_low,
                       COALESCE(SUM(est_equiv_usd_high), 0.0) AS total_est_equiv_usd_high,
                       MAX(updated_at) AS last_synced_at
                FROM skydive_windows
                """
            ).fetchone()
            win_rows = conn.execute(
                "SELECT * FROM skydive_windows ORDER BY start_at DESC LIMIT ?",
                (limit_windows,),
            ).fetchall()
            task_rows = conn.execute(
                "SELECT * FROM skydive_tasks ORDER BY updated_at DESC, wire_bytes DESC LIMIT ?",
                (limit_tasks,),
            ).fetchall()
            windows_out = []
            for r in win_rows:
                d = dict(r)
                try:
                    d["kinds"] = json.loads(d.pop("kinds_json", "{}") or "{}")
                except Exception:
                    d["kinds"] = {}
                windows_out.append(d)
            tasks_out = [dict(r) for r in task_rows]
            return {
                "source_kind": "quota_delta_est",
                "window_count": int(sum_row["window_count"] or 0) if sum_row else 0,
                "task_count": int(sum_row["task_count"] or 0) if sum_row else 0,
                "history_item_count": int(sum_row["history_item_count"] or 0) if sum_row else 0,
                "total_skydive_delta_pct": round(float(sum_row["total_skydive_delta_pct"] or 0.0), 2) if sum_row else 0.0,
                "total_est_sub_cash_alloc_usd": round(float(sum_row["total_est_sub_cash_alloc_usd"] or 0.0), 4) if sum_row else 0.0,
                "total_est_equiv_usd_low": round(float(sum_row["total_est_equiv_usd_low"] or 0.0), 2) if sum_row else 0.0,
                "total_est_equiv_usd_high": round(float(sum_row["total_est_equiv_usd_high"] or 0.0), 2) if sum_row else 0.0,
                "last_synced_at": sum_row["last_synced_at"] if sum_row else None,
                "windows": windows_out,
                "tasks": tasks_out,
            }

    @staticmethod
    def _parse_json_list(raw: str | None) -> list[str]:
        try:
            arr = json.loads(raw or "[]")
            return [str(x).strip() for x in arr if str(x).strip()] if isinstance(arr, list) else []
        except Exception:
            return []

    @staticmethod
    def _parse_json_windows(raw: str | None) -> dict[str, dict[str, str | None]]:
        try:
            obj = json.loads(raw or "{}")
            if not isinstance(obj, dict):
                return {}
            out: dict[str, dict[str, str | None]] = {}
            for k, v in obj.items():
                tk = str(k).strip()
                if not tk or not isinstance(v, dict):
                    continue
                sa = str(v.get("start_at")).strip() if v.get("start_at") else None
                ea = str(v.get("end_at")).strip() if v.get("end_at") else None
                if sa or ea:
                    out[tk] = {"start_at": sa, "end_at": ea}
            return out
        except Exception:
            return {}

    def normalize_time_window_bound(self, val: str | None, is_end: bool = False) -> str | None:
        if val is None:
            return None
        s = str(val).strip()
        if not s:
            return None
        tz = get_zone(self.timezone_name)
        if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
            try:
                d = datetime.strptime(s, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError(f"Invalid time window date: {s!r}") from exc
            if is_end:
                dt_local = d.replace(hour=23, minute=59, second=59, microsecond=999000, tzinfo=tz)
            else:
                dt_local = d.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=tz)
            return format_utc(dt_local.astimezone(timezone.utc))
        s_iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        try:
            dt = datetime.fromisoformat(s_iso)
        except ValueError as exc:
            raise ValueError(f"Invalid time window timestamp: {s!r}") from exc
        if dt.tzinfo is None:
            if is_end and len(s) == 16:
                dt = dt.replace(second=59, microsecond=999000)
            dt = dt.replace(tzinfo=tz)
        return format_utc(dt.astimezone(timezone.utc))

    def sanitize_task_time_windows(
        self, raw_windows: dict[str, Any] | None
    ) -> dict[str, dict[str, str | None]]:
        if not raw_windows or not isinstance(raw_windows, dict):
            return {}
        out: dict[str, dict[str, str | None]] = {}
        for k, v in raw_windows.items():
            tk = str(k).strip()
            if not tk or v is None:
                continue
            if hasattr(v, "model_dump"):
                v = v.model_dump()
            if not isinstance(v, dict):
                continue
            sa = self.normalize_time_window_bound(v.get("start_at"), is_end=False)
            ea = self.normalize_time_window_bound(v.get("end_at"), is_end=True)
            if sa and ea and sa > ea:
                sa, ea = ea, sa
            if sa or ea:
                out[tk] = {"start_at": sa, "end_at": ea}
        return out

    def list_task_bundles(self) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM task_bundles ORDER BY updated_at DESC, created_at DESC"
            ).fetchall()
            out = []
            for r in rows:
                keys = r.keys()
                out.append(
                    {
                        "bundle_id": r["bundle_id"],
                        "name": r["name"],
                        "description": r["description"] or "",
                        "task_ids": self._parse_json_list(r["task_ids_json"]),
                        "exclude_task_ids": self._parse_json_list(r["exclude_task_ids_json"] if "exclude_task_ids_json" in keys else "[]"),
                        "task_time_windows": self._parse_json_windows(r["task_time_windows_json"] if "task_time_windows_json" in keys else "{}"),
                        "keyword_query": r["keyword_query"] or "",
                        "created_at": r["created_at"],
                        "updated_at": r["updated_at"],
                    }
                )
            return out

    def get_task_bundle(self, bundle_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            r = conn.execute("SELECT * FROM task_bundles WHERE bundle_id = ?", (bundle_id,)).fetchone()
            if not r:
                return None
            keys = r.keys()
            return {
                "bundle_id": r["bundle_id"],
                "name": r["name"],
                "description": r["description"] or "",
                "task_ids": self._parse_json_list(r["task_ids_json"]),
                "exclude_task_ids": self._parse_json_list(r["exclude_task_ids_json"] if "exclude_task_ids_json" in keys else "[]"),
                "task_time_windows": self._parse_json_windows(r["task_time_windows_json"] if "task_time_windows_json" in keys else "{}"),
                "keyword_query": r["keyword_query"] or "",
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }

    def upsert_task_bundle(
        self,
        bundle_id: str,
        name: str,
        description: str,
        task_ids: list[str],
        keyword_query: str,
        exclude_task_ids: list[str] | None = None,
        task_time_windows: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now_s = format_utc(datetime.now(timezone.utc)) or ""
        dedup_ids = list(dict.fromkeys(str(x).strip() for x in task_ids if str(x).strip()))
        dedup_excl = list(dict.fromkeys(str(x).strip() for x in (exclude_task_ids or []) if str(x).strip()))
        clean_windows = self.sanitize_task_time_windows(task_time_windows)
        clean_name = name.strip() or "未命名任务包"
        clean_desc = (description or "").strip()
        clean_kw = (keyword_query or "").strip()
        with self.write_conn() as conn:
            existing = conn.execute("SELECT created_at FROM task_bundles WHERE bundle_id = ?", (bundle_id,)).fetchone()
            created_at = str(existing["created_at"]) if existing else now_s
            conn.execute(
                """
                INSERT INTO task_bundles(
                    bundle_id, name, description, task_ids_json, exclude_task_ids_json,
                    task_time_windows_json, keyword_query, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bundle_id) DO UPDATE SET
                    name=excluded.name,
                    description=excluded.description,
                    task_ids_json=excluded.task_ids_json,
                    exclude_task_ids_json=excluded.exclude_task_ids_json,
                    task_time_windows_json=excluded.task_time_windows_json,
                    keyword_query=excluded.keyword_query,
                    updated_at=excluded.updated_at
                """,
                (
                    bundle_id,
                    clean_name,
                    clean_desc,
                    json.dumps(dedup_ids, ensure_ascii=False),
                    json.dumps(dedup_excl, ensure_ascii=False),
                    json.dumps(clean_windows, ensure_ascii=False),
                    clean_kw,
                    created_at,
                    now_s,
                ),
            )
        self.bump_data_version()
        return {
            "bundle_id": bundle_id,
            "name": clean_name,
            "description": clean_desc,
            "task_ids": dedup_ids,
            "exclude_task_ids": dedup_excl,
            "task_time_windows": clean_windows,
            "keyword_query": clean_kw,
            "created_at": created_at,
            "updated_at": now_s,
        }

    def delete_task_bundle(self, bundle_id: str) -> bool:
        with self.write_conn() as conn:
            cur = conn.execute("DELETE FROM task_bundles WHERE bundle_id = ?", (bundle_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.bump_data_version()
        return deleted
