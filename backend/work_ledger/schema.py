"""WorkLedger owns this database; the usage database is never attached for writing."""
from contextlib import closing, contextmanager
import sqlite3

DDL = '''
CREATE TABLE IF NOT EXISTS ledger_runs (
 run_id TEXT PRIMARY KEY, status TEXT NOT NULL CHECK(status IN ('building','published','failed','aborted')),
 revision INTEGER NOT NULL DEFAULT 0, source_data_version INTEGER, pricing_hash TEXT, billing_hash TEXT,
 override_revision INTEGER, start_date TEXT, end_date TEXT, totals_json TEXT, months_json TEXT,
 sectors_json TEXT, codex_backfill_json TEXT, exchange_rate_cny_per_usd REAL,
 conservation_diff_micro INTEGER, conservation_ok INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
 published_at TEXT, error_message TEXT
);
CREATE TABLE IF NOT EXISTS ledger_meta (
 id INTEGER PRIMARY KEY CHECK(id=1), active_run_id TEXT REFERENCES ledger_runs, revision INTEGER NOT NULL DEFAULT 0,
 last_published_at TEXT, source_fingerprint TEXT, stale INTEGER NOT NULL DEFAULT 1
);
INSERT OR IGNORE INTO ledger_meta(id) VALUES (1);
CREATE TABLE IF NOT EXISTS ledger_work_items (
 run_id TEXT NOT NULL REFERENCES ledger_runs, work_id TEXT NOT NULL, title TEXT, sector TEXT, agents_json TEXT,
 segment_count INTEGER, bridge_count INTEGER, requests INTEGER, total_tokens INTEGER, api_cash_micro INTEGER,
 sub_cash_alloc_micro INTEGER, total_cash_micro INTEGER, equiv_api_micro INTEGER, fallback_tokens INTEGER,
 fallback_cost_micro INTEGER, fallback_share_pct REAL, active_duration_ms INTEGER, first_active_at TEXT,
 last_active_at TEXT, is_unclassified INTEGER, PRIMARY KEY(run_id,work_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ledger_segments (
 run_id TEXT NOT NULL, segment_id TEXT NOT NULL, work_id TEXT NOT NULL, root_task_id TEXT, agent_id TEXT,
 title TEXT, start_at TEXT, end_at TEXT, first_event_id TEXT, event_count INTEGER, total_tokens INTEGER,
 api_cash_micro INTEGER, sub_cash_alloc_micro INTEGER, total_cash_micro INTEGER, equiv_api_micro INTEGER,
 active_duration_ms INTEGER, is_bridge_child INTEGER, bridge_origin_task_id TEXT, matched_anchor TEXT,
 matched_rule TEXT, evidence_snippet_redacted TEXT, evidence_locator_json TEXT, confidence REAL,
 PRIMARY KEY(run_id,segment_id), FOREIGN KEY(run_id,work_id) REFERENCES ledger_work_items
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ledger_segments_work ON ledger_segments(run_id,work_id,start_at);
-- One row per occupied local day, never round or reallocate a monthly fee during a read.
CREATE TABLE IF NOT EXISTS ledger_segment_days (
 run_id TEXT NOT NULL, day TEXT NOT NULL, work_id TEXT NOT NULL, segment_id TEXT NOT NULL, metrics TEXT NOT NULL,
 PRIMARY KEY(run_id,day,work_id,segment_id), FOREIGN KEY(run_id,segment_id) REFERENCES ledger_segments
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ledger_days_work ON ledger_segment_days(run_id,work_id,day);
CREATE TABLE IF NOT EXISTS ledger_fee_days (
 run_id TEXT NOT NULL REFERENCES ledger_runs, day TEXT NOT NULL, gap INTEGER NOT NULL, off INTEGER NOT NULL,
 PRIMARY KEY(run_id,day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ledger_source_cache (source_key TEXT PRIMARY KEY, state_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS work_overrides (
 override_id TEXT PRIMARY KEY, revision INTEGER NOT NULL UNIQUE, idempotency_key TEXT NOT NULL UNIQUE,
 action TEXT NOT NULL, payload_json TEXT NOT NULL, payload_hash TEXT NOT NULL,
 target_override_id TEXT REFERENCES work_overrides, created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS immutable_override_update BEFORE UPDATE ON work_overrides BEGIN
 SELECT RAISE(ABORT,'immutable audit record'); END;
CREATE TRIGGER IF NOT EXISTS immutable_override_delete BEFORE DELETE ON work_overrides BEGIN
 SELECT RAISE(ABORT,'immutable audit record'); END;
CREATE TABLE IF NOT EXISTS work_pin_rules (
 rule_id TEXT PRIMARY KEY, override_id TEXT NOT NULL UNIQUE REFERENCES work_overrides, work_id TEXT NOT NULL,
 title TEXT, sector TEXT, pattern TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1)), created_at TEXT NOT NULL
);
'''


def connect(path, *, read=False):
    conn = sqlite3.connect(path.resolve().as_uri() + ('?mode=ro' if read else '?mode=rwc'),
                           uri=True, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=5000')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA synchronous=NORMAL')
    if read:
        conn.execute('PRAGMA query_only=ON')
    return conn


@contextmanager
def transaction(path, *, write=False):
    with closing(connect(path, read=not write)) as conn:
        conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        with conn:
            yield conn


def initialize(path):
    """Keep WAL open across short transactions, including between request threads."""
    conn = connect(path)
    try:
        if conn.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
            raise RuntimeError('WorkLedger requires WAL')
        conn.executescript(DDL)
        conn.execute("UPDATE ledger_runs SET status='aborted' WHERE status='building'")
        return conn
    except BaseException:
        conn.close()
        raise


@contextmanager
def writer_lease(path):
    """Process-lifetime OS lease. A second service must not abort a live build at startup."""
    import os
    with path.with_suffix('.lock').open('a+b') as handle:
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('WorkLedger already has a writer') from exc
        yield  # closing the descriptor releases the lease, including on process death
