"""Storage contracts; synthetic inputs and isolated SQLite databases only."""
from datetime import datetime, timedelta, timezone
import json
import random

import pytest

from backend.config import format_utc
from backend.db import UsageDatabase
from backend.models import IngestBatchRequest


BASE = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)
ROLLUPS = ('daily_rollup', 'task_daily_rollup', 'daily_ctx_rollup')
ACTIVITY = ('task_activity_daily', 'task_activity_intervals', 'global_activity_daily')
QUOTA = ('quota_snapshots', 'quota_source_latest', 'quota_latest')


@pytest.fixture
def db(tmp_path):
    database = UsageDatabase(tmp_path, timezone_name='UTC')
    yield database
    database.close()


def stamp(ms=0, base=BASE):
    return format_utc(base + timedelta(milliseconds=ms))


def event(i, ms=0, task='parent', **kwargs):
    return dict(dict(event_id=i, task_id=task, agent_id='claude', model_raw='sample-x',
                     input_uncached=100, output_total=10, occurred_at=stamp(ms)), **kwargs)


def ingest(db, **kwargs):
    return db.ingest_batch(IngestBatchRequest.model_validate(kwargs))


def query(db, sql, args=()):
    with db.read_conn() as c:
        return [dict(r) for r in c.execute(sql, args)]


def dump(db, tables):
    with db.read_conn() as c:
        return {t: [tuple(r) for r in c.execute(f'SELECT * FROM {t} ORDER BY ' + ','.join(
            str(i + 1) for i, _ in enumerate(c.execute(f'PRAGMA table_info({t})'))))] for t in tables}


def parity(db, tables):
    before = dump(db, tables)
    db.rebuild_rollups()
    assert dump(db, tables) == before


def test_cost_keys_zero_and_repricing(db):
    p = db.pricing
    p.save({**p.models, 'sample': {'input': 1}, 'sample-x': {'input': 2}})
    for name, key in [('SAMPLE-X', 'sample-x'), ('sample-x:v2', 'sample-x'),
                      ('sample-extra', 'sample'), ('samplexx', 'default')]:
        card, matched, fallback = p.resolve_rate_card_with_key(name)
        assert (matched, fallback) == (key, key == 'default')
        assert p.resolve_rate_card(name) == (card, fallback)
    detail = p.compute_cost_detailed('sample-x:v2', 100, 0, 0, 0, BASE, reported_cost_usd=0.0)
    assert (detail['cost_usd'], detail['pricing_model_id'], detail['reference_rate_key']) == (0.0, '', 'sample-x')
    ingest(db, events=[event('a', model_raw='sample-x:v2', cost_usd=0.0),
                       event('b', cost_usd=0.0, cost_is_reported=True), event('c', cost_usd=0.75),
                       event('d', model_raw='other-x')])

    def sources():
        return [(r['pricing_model_id'], r['cost_source'], r['reported_cost_usd'], r['cost_usd']) for r in
                query(db, 'SELECT * FROM usage_events ORDER BY event_id')]

    a, b, c, d = sources()
    assert a == ('sample-x', 'rate_card', None, 0.0002)
    assert b == ('', 'source_reported', 0, 0) and c == ('', 'source_reported', .75, .75)
    assert d[:3] == ('default', 'default_fallback', None) and d[3] > 0
    r = query(db, '''SELECT SUM(fallback_tokens) t, SUM(fallback_req_count) f, SUM(reported_req_count) n,
                     SUM(source_reported_cost_usd) s, SUM(fallback_cost_usd) c FROM task_daily_rollup''')[0]
    assert r == dict(t=110, f=1, n=2, s=.75, c=d[3])
    old_hash = p.config_sha256
    p.save({**p.models, 'other-x': {'input': 4}})
    assert db.recompute_all_costs() == 4 and old_hash != p.config_sha256
    assert sources() == [a, b, c, ('other-x', 'rate_card', None, .0004)]
    assert query(db, 'SELECT DISTINCT pricing_version AS v FROM usage_events') == [{'v': p.config_sha256[:12]}]
    assert query(db, 'SELECT SUM(fallback_tokens) t FROM task_daily_rollup') == [{'t': 0}]
    parity(db, ROLLUPS + ACTIVITY)


def test_stream_retracts_old_group_and_extrema(db):
    # Another event survives in the old group: dropping the group or just adding a delta both fail.
    before = event('stream', context_tokens=120_000, context_window=150_000,
                   duration_ms=40_000, duration_quality='exact', thinking_effort='high',
                   decode_tps=4, cost_usd=.7, tool_calls_count=3)
    peer = dict(before, event_id='peer', context_tokens=30_000, duration_ms=1000,
                thinking_effort=None, output_total=9, cost_usd=.2, tool_calls_count=1)
    ingest(db, events=[before, peer])
    after = event('stream', ms=86_400_000, context_tokens=4000, context_window=40_000,
                  output_total=500, duration_ms=4000, duration_quality='exact', status='error',
                  call_category='auxiliary', sub_agent_name='worker', cache_read=200, account_id='another')
    assert ingest(db, events=[after])['enriched_events'] == 1
    assert ingest(db, events=[after])['enriched_events'] == 0
    for r, expected in zip(query(db, 'SELECT * FROM daily_rollup ORDER BY local_date'),
                           [(1, 'source_reported', 9, 0), (1, 'default_fallback', 500, 0)], strict=True):
        assert (r['req_count'], r['cost_source'], r['output_total'], r['slow_reqs']) == expected
    old, new = query(db, 'SELECT * FROM task_daily_rollup ORDER BY local_date')
    assert (old['max_context_tokens'], old['max_context_fill_pct'], old['overkill_reqs'],
            old['reported_req_count'], old['tool_calls'], old['source_reported_cost_usd']) == (30_000, 20, 0, 1, 1, .2)
    assert (new['max_context_tokens'], new['max_context_fill_pct'], new['fallback_req_count'],
            new['overhead_tokens'], new['err_count']) == (4000, 10, 1, 800, 1)
    assert [r['ctx_bucket'] for r in query(db, 'SELECT ctx_bucket FROM daily_ctx_rollup ORDER BY local_date')] == ['20-50K', '<20K']
    parity(db, ROLLUPS + ACTIVITY)
    final = dict(after, cost_usd=0, cost_is_reported=True)
    assert ingest(db, events=[final])['enriched_events'] == 1
    r = query(db, "SELECT * FROM task_daily_rollup ORDER BY local_date DESC LIMIT 1")[0]
    assert (r['fallback_tokens'], r['reported_req_count'], r['cost_usd']) == (0, 1, 0)
    parity(db, ROLLUPS + ACTIVITY)


def activity_totals(db):
    return [(r['local_date'], r['active_duration_ms'], r['task_active_sum_ms'])
            for r in query(db, 'SELECT * FROM global_activity_daily ORDER BY local_date')]


def test_fast_tail_multi_model_and_family_union(db, monkeypatch):
    dirty = []
    original = db._rebuild_activity_day

    def counted(conn, task, day):
        dirty.append((task, day))
        original(conn, task, day)

    monkeypatch.setattr(db, '_rebuild_activity_day', counted)
    ingest(db, tasks=[dict(task_id='child', parent_task_id='parent', agent_id='claude')], events=[
        event('p1', 0), event('p2', 90_000, model_raw='sample-y'), event('p3', 180_000),
        event('c1', 60_000, 'child'), event('c2', 240_000, 'child')])
    assert not dirty  # Normal append, including the exact 180s adjacency.
    assert activity_totals(db) == [('2030-01-01', 240_000, 360_000)]
    entries = query(db, 'SELECT task_id,start_ms,end_ms FROM task_activity_intervals ORDER BY start_ms')
    origin = int(BASE.timestamp()) * 1000
    assert [(r['task_id'], r['start_ms']-origin, r['end_ms']-origin) for r in entries] == [
        ('parent', 0, 180_000), ('child', 60_000, 240_000)]
    assert 'active_duration_ms' not in {r['name'] for r in query(db, 'PRAGMA table_info(task_daily_rollup)')}
    parity(db, ACTIVITY)


def test_dirty_same_millisecond_out_of_order_and_duration_fill(db, monkeypatch):
    calls = []
    original = db._rebuild_activity_day

    def counted(conn, task, day):
        calls.append((task, day))
        original(conn, task, day)

    monkeypatch.setattr(db, '_rebuild_activity_day', counted)
    def ev(i, t, **extras):
        return event(i, t, agent_id='codex', **extras)
    ingest(db, events=[ev('first', 0), ev('later', 230_000, duration_ms=1000, duration_quality='exact')])
    assert calls == [] and activity_totals(db)[0][1] == 1000
    ingest(db, events=[ev('earlier-id', 230_000, duration_ms=100_000, duration_quality='exact'),
                       ev('bridge', 120_000), ev('first', 0, duration_ms=5000, duration_quality='exact')])
    assert calls == [('parent', '2030-01-01')]
    assert activity_totals(db) == [('2030-01-01', 235_000, 235_000)]
    parity(db, ROLLUPS + ACTIVITY)


@pytest.mark.parametrize('gap,quality,duration,want', [
    (180_000, 'unavailable', None, 180_000), (180_001, 'unavailable', None, 0),
    (400_000, 'estimated', 180_001, 0), (400_000, 'estimated', 180_000, 180_000),
    (1500, 'estimated', 900_000, 1500), (400_000, 'exact', 900_000, 180_000)])
def test_duration_edges(db, gap, quality, duration, want):
    ingest(db, events=[event('a'), event('b', gap, duration_ms=duration, duration_quality=quality)])
    assert activity_totals(db) == [('2030-01-01', want, want)]
    parity(db, ACTIVITY)


def test_midnight_backfill_and_move(tmp_path):
    db = UsageDatabase(tmp_path, timezone_name='America/New_York')
    # The midnight following a 23-hour local day; no fixed 24h arithmetic.
    midnight = datetime(2024, 3, 11, 4, tzinfo=timezone.utc)
    early = event('a', occurred_at=stamp(-60_000, midnight))
    late = event('b', occurred_at=stamp(60_000, midnight))
    ingest(db, events=[late, early])
    assert activity_totals(db) == [('2024-03-10', 60_000, 60_000), ('2024-03-11', 60_000, 60_000)]
    moved = dict(late, occurred_at=stamp(86_400_000, midnight), output_total=20,
                 duration_ms=1000, duration_quality='exact')
    ingest(db, events=[moved])
    assert activity_totals(db) == [('2024-03-10', 0, 0), ('2024-03-11', 1000, 1000), ('2024-03-12', 0, 0)]
    parity(db, ACTIVITY + ROLLUPS)
    db.close()


def test_delete_fork_prefix_rebuilds_neighbor_and_global_once(db, monkeypatch):
    midnight = datetime(2030, 1, 2, tzinfo=timezone.utc)
    events = [event(f'ag:{task}:{i}', task=task, agent_id='antigravity',
                    occurred_at=stamp(ms, midnight)) for task in ('origin', 'fork')
              for i, ms in enumerate((-60_000, 60_000))]
    ingest(db, events=events)
    assert activity_totals(db) == [('2030-01-01', 60_000, 120_000), ('2030-01-02', 60_000, 120_000)]
    calls = []
    original = db._rebuild_activity_day
    def counted(conn, task, day):
        calls.append((task, day))
        original(conn, task, day)
    monkeypatch.setattr(db, '_rebuild_activity_day', counted)
    assert db.cleanup_antigravity_fork_duplicates()['deleted_events'] == 2
    assert calls == [('fork', '2030-01-01'), ('fork', '2030-01-02')]
    assert activity_totals(db) == [('2030-01-01', 60_000, 60_000), ('2030-01-02', 60_000, 60_000)]
    assert not query(db, "SELECT * FROM task_activity_daily WHERE task_id='fork'")
    parity(db, ROLLUPS + ACTIVITY)


def test_corrected_task_keeps_identity_and_has_no_phantom_activity(db):
    original = event('stream', duration_quality='exact', duration_ms=600, call_category='compaction')
    ingest(db, events=[original])
    rid = query(db, 'SELECT rowid FROM usage_events')
    updated = dict(original, task_id='corrected', output_total=300, call_category='conversation')
    ingest(db, events=[updated])
    assert query(db, 'SELECT rowid FROM usage_events') == rid
    assert query(db, 'SELECT task_id,compaction_count FROM tasks ORDER BY task_id') == [
        dict(task_id='corrected', compaction_count=0), dict(task_id='parent', compaction_count=0)]
    assert query(db, 'SELECT task_id FROM task_activity_daily') == [dict(task_id='corrected')]
    assert activity_totals(db) == [('2030-01-01', 600, 600)]
    parity(db, ROLLUPS + ACTIVITY)


def test_mixed_batches_against_independent_interval_oracle(db):
    rnd = random.Random(2020)
    items, by_task = [], {}
    for i in range(90):
        task = str(i % 4)
        end = rnd.randrange(40) * 70_000
        dur = rnd.choice([None, 0, 19_000, 156_000, 180_000, 200_000])
        qual = rnd.choice(['estimated', 'exact']) if dur else 'unavailable'
        items.append(event(str(i), end, task, duration_ms=dur, duration_quality=qual))
        by_task.setdefault(task, []).append((end, str(i), dur or 0, qual))
    def sweep(spans):
        points = sorted({p for s in spans for p in s})
        return sum(b-a for a,b in zip(points, points[1:]) if any(l <= a < b <= r for l,r in spans))
    lengths, all_spans = [], []
    for events in by_task.values():
        spans, prev = [], None
        for end, _, dur, qual in sorted(events):
            if dur and (qual == 'exact' or dur <= 180_000):
                spans.append((end-min(dur,180_000), end))
            if prev is not None and end-prev <= 180_000:
                spans.append((prev, end))
            prev = end
        lengths.append(sweep(spans))
        all_spans.extend(spans)
    for i in range(0, len(items), 7):
        ingest(db, events=items[i:i+7])
    assert activity_totals(db) == [('2030-01-01', sweep(all_spans), sum(lengths))]
    parity(db, ACTIVITY)


def snap(ms=0, **kwargs):
    return dict(dict(account_id='sample', window_name='rolling', used_value=10,
                     source_kind='exact_api', observed_at=stamp(ms)), **kwargs)


@pytest.mark.parametrize('state', ['contradicted', 'unstable', 'suspect', 'pending_reset'])
def test_rejected_probe_audit_and_restart(db, state):
    ingest(db, quotas=[snap()])
    version = db.quota_version
    rejected = snap(1000, evidence_state=state, evidence_reason='failed cross-check', used_value=97)
    ingest(db, quotas=[rejected])
    r = query(db, 'SELECT * FROM quota_latest')[0]
    assert db.quota_version > version and r['evidence_state'] == 'stable' and r['used_value'] == 10
    assert r['snapshot_id'] == 1 and r['last_confirmed_at'] == stamp()
    assert json.loads(r['probe_warning_json'])['evidence_state'] == state
    assert query(db, 'SELECT evidence_state s,used_value v FROM quota_source_latest') == [dict(s=state, v=97)]
    assert len(query(db, 'SELECT * FROM quota_snapshots')) == 2
    before = dump(db, QUOTA)
    with db.write_conn() as c:
        db._rebuild_quota_latest_in_conn(c)
    assert dump(db, QUOTA) == before
    version = db.quota_version
    ingest(db, quotas=[dict(rejected, evidence_reason='new warning')])
    assert db.quota_version > version
    ingest(db, quotas=[snap(2000)])
    assert query(db, 'SELECT used_value,probe_warning_json FROM quota_latest') == [dict(used_value=10, probe_warning_json=None)]
    parity(db, QUOTA)


def test_expired_or_absent_stable_probe_is_unknown(db):
    expired = snap(resets_at=stamp(1000))
    rejected = snap(2000, evidence_state='contradicted', used_value=80)
    ingest(db, quotas=[expired, rejected, dict(rejected, account_id='empty')])
    empty, prior = query(db, 'SELECT * FROM quota_latest ORDER BY account_id')
    assert (prior['evidence_state'], prior['used_value'], prior['snapshot_id']) == ('unknown', 10, 1)
    assert empty['evidence_state'] == 'unknown' and empty['snapshot_id'] == 0 and empty['last_confirmed_at'] is None
    parity(db, QUOTA)


def test_quota_priority_nonidentical_ties_throttle_and_replay(db):
    sources = ['local_estimate', 'budget_estimate', 'cli_calibrated', 'embedded_log', 'exact_api']
    for i, source in enumerate(sources):
        ingest(db, quotas=[snap(-1000*i, source_kind=source, used_value=i)])
        assert query(db, 'SELECT source_kind FROM quota_latest') == [dict(source_kind=source)]
    assert len(query(db, 'SELECT * FROM quota_source_latest')) == 5
    assert ingest(db, quotas=[snap(-4000, used_value=15)])['inserted_quotas'] == 1
    assert ingest(db, quotas=[snap(-4000, used_value=15, unit='credits')])['inserted_quotas'] == 1
    confirm = snap(1000, used_value=15, unit='credits')
    assert ingest(db, quotas=[confirm])['inserted_quotas'] == 0
    assert query(db, 'SELECT last_confirmed_at FROM quota_latest') == [dict(last_confirmed_at=stamp(1000))]
    # Late rejected reading predates the coalesced confirmation, including after restart.
    late = snap(0, evidence_state='unstable')
    assert ingest(db, quotas=[late])['inserted_quotas'] == 1
    assert ingest(db, quotas=[late])['inserted_quotas'] == 0
    assert query(db, 'SELECT used_value,probe_warning_json FROM quota_latest') == [dict(used_value=15, probe_warning_json=None)]
    parity(db, QUOTA)


def test_v19_shape_upgrades_once(tmp_path, monkeypatch):
    old = UsageDatabase(tmp_path, timezone_name='UTC')
    ingest(old, events=[event('a', duration_ms=10), event('b', cost_usd=.7)], quotas=[snap()])
    # Remove only the additive v2 schema and migration marker. The old PKs/data stay in place.
    with old.write_conn() as c:
        c.execute("DELETE FROM collector_cursors WHERE cursor_key='hub:v200_telemetry_v1'")
        c.execute('UPDATE quota_latest SET observed_at=?', (stamp(1000),))
        for table in ACTIVITY + ('quota_source_latest',):
            c.execute(f'DROP TABLE {table}')
        for i in ('any', 'stable'):
            c.execute(f'DROP INDEX idx_q_source_{i}')
        for table, cols in {
                'usage_events': ('pricing_model_id', 'pricing_version'),
                'task_daily_rollup': ('fallback_tokens', 'fallback_cost_usd', 'source_reported_cost_usd',
                                      'fallback_req_count', 'reported_req_count'),
                'quota_latest': ('evidence_state','evidence_reason','last_confirmed_at','probe_warning_json'),
                'quota_snapshots': ('evidence_state','evidence_reason','received_at','last_confirmed_at')}.items():
            for col in cols:
                c.execute(f'ALTER TABLE {table} DROP COLUMN {col}')
    old.close()
    migrated = UsageDatabase(tmp_path, timezone_name='UTC')
    assert migrated.get_cursor('hub:v200_telemetry_v1') == 'done'
    assert query(migrated, 'SELECT pricing_model_id FROM usage_events ORDER BY event_id') == [
        dict(pricing_model_id='default'), dict(pricing_model_id='')]
    assert activity_totals(migrated) == [('2030-01-01', 10, 10)]
    assert query(migrated, 'SELECT fallback_req_count f,reported_req_count r FROM task_daily_rollup') == [dict(f=1,r=1)]
    assert query(migrated, 'SELECT last_confirmed_at FROM quota_latest') == [dict(last_confirmed_at=stamp(1000))]
    tables = ACTIVITY + ROLLUPS + QUOTA
    result = dump(migrated, tables)
    migrated.close()
    def unexpected(*args):
        pytest.fail('startup reran completed migration')
    monkeypatch.setattr(UsageDatabase, '_reprice_in_conn', unexpected)
    monkeypatch.setattr(UsageDatabase, '_rebuild_all_activity', unexpected)
    reopened = UsageDatabase(tmp_path, timezone_name='UTC')
    assert dump(reopened, tables) == result
    reopened.close()
