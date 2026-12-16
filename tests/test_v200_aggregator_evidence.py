"""Read-model contracts on synthetic data. No live collectors or provider calls."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.aggregator import UsageAggregator
from backend.collector_manager import CollectorManager
from backend.config import format_utc
from backend.db import UsageDatabase
from backend.diagnostics import DiagnosticsEngine
from backend.models import IngestBatchRequest, QuotaSnapshotIn


@pytest.fixture
def hub(tmp_path):
    db = UsageDatabase(tmp_path, timezone_name='UTC', accounts_cfg=[{'account_id': 'fixture'}])
    yield db, UsageAggregator(db)
    db.close()


def ingest(db, **parts):
    return db.ingest_batch(IngestBatchRequest.model_validate(parts))


def probe(at, used, reset=None, **options):
    return dict(dict(account_id='fixture', window_name='fixed', source_kind='exact_api', unit='percent',
                     limit_value=100, used_value=used, remaining_value=100-used,
                     observed_at=format_utc(at), resets_at=format_utc(reset)), **options)


def window(agg):
    account, = agg.get_quotas()['quotas']
    w, = account['windows']
    return account, w


def test_fixed_cycle_reset_and_suspect(hub):
    db, agg = hub
    now = datetime.now(timezone.utc)
    end = now + timedelta(hours=1)
    t = lambda s: now + timedelta(seconds=s)
    ingest(db, quotas=[probe(now, 87, end), probe(t(1), 0, end + timedelta(days=1))])
    account, w = window(agg)
    assert (w['used_percent'], w['evidence_state'], w['confidence_tier'], w['confidence_label']) == (
        0, 'stable', 'official', '官方实测')
    assert 'reset' in w['evidence_reason'] and account['confidence_tier'] == 'official'
    end += timedelta(days=1)
    ingest(db, quotas=[probe(t(2), 70, end)])
    version = db.quota_version
    ingest(db, quotas=[probe(t(3), 5, end)])
    account, w = window(agg)
    assert db.quota_version > version
    assert w['used_value'] == 70 and w['probe_warning']['evidence_state'] == 'suspect'
    assert w['evidence_state'] == account['evidence_state'] == 'suspect'
    assert agg.get_overview()['quotas'] == [account]
    ingest(db, quotas=[probe(t(4), 71, end)])
    assert window(agg)[1]['probe_warning'] is None


def test_cross_source_same_batch_and_expired_replay(hub):
    db, agg = hub
    now = datetime.now(timezone.utc)
    end = now + timedelta(hours=2)
    ingest(db, quotas=[probe(now, 78, end), probe(now, 4, end, source_kind='embedded_log')])
    account, w = window(agg)
    assert (w['used_value'], w['source_kind'], w['confidence_tier']) == (78, 'exact_api', 'unknown')
    assert w['probe_warning']['evidence_state'] == account['evidence_state'] == 'contradicted'
    with db.read_conn() as c:
        assert c.execute("SELECT evidence_state FROM quota_source_latest WHERE source_kind='embedded_log'").fetchone()[0] == 'contradicted'
        assert c.execute('SELECT COUNT(*) FROM quota_snapshots').fetchone()[0] == 2
    old = now - timedelta(days=2)
    expired = old + timedelta(hours=1)
    ingest(db, quotas=[probe(old, 13, expired, window_name='old'),
                       probe(old+timedelta(seconds=5), 90, expired, window_name='old', evidence_state='unstable')])
    w = next(v for v in agg.get_quotas()['quotas'][0]['windows'] if v['window_name'] == 'old')
    assert w['probe_warning']['evidence_state'] == w['evidence_state'] == w['confidence_tier'] == 'unknown'
    assert w['used_percent'] is None and w['remaining_value'] is None
    with db.read_conn() as c:
        assert tuple(c.execute("SELECT used_value,evidence_state FROM quota_latest WHERE window_name='old'").fetchone()) == (13, 'unknown')


def test_local_credit_replay_is_not_official(hub):
    db, agg = hub
    day = datetime.now(timezone.utc).date()
    db.sync_accounts_from_config([dict(account_id='fixture', billing_mode='promo_credit', credit_grants=[
        dict(amount_usd=10, start=str(day-timedelta(days=1)), end=str(day+timedelta(days=2)))])])
    account, w = window(agg)
    assert w['source_kind'] == 'exact_credit_pool'
    assert w['confidence_tier'] == account['confidence_tier'] == 'local_estimate'
    assert w['confidence_label'] == '本地估算' and w['probe_warning'] is None


def event(key, at, task='parent', model='unlisted', **options):
    return dict(dict(event_id=key, task_id=task, agent_id='codex', account_id='fixture', model_raw=model,
                     input_uncached=1000, occurred_at=format_utc(at)), **options)


def test_cost_partition_and_duration_scope(hub):
    db, agg = hub
    db.pricing.save({**db.pricing.models, 'priced': {'input': 2}})
    t = datetime(2030, 2, 1, 12, tzinfo=timezone.utc)
    day = str(t.date())
    ingest(db, tasks=[dict(task_id='child', parent_task_id='parent', agent_id='codex')], events=[
        event('a', t, cost_usd=.5), event('b', t+timedelta(minutes=1), model='priced'),
        event('c', t+timedelta(minutes=2)), event('d', t+timedelta(seconds=30), 'child', cost_usd=0., cost_is_reported=True),
        event('e', t+timedelta(seconds=150), 'child', cost_usd=0., cost_is_reported=True)])
    totals = agg.get_overview(day, day)['totals']
    assert (totals['active_duration_ms'], totals['task_active_sum_ms'], totals['focus_ratio_pct']) == (150000, 240000, 100.)
    p = totals['cost_provenance']
    assert (p['source_reported_usd'], p['rate_card_usd'], p['fallback_tokens']) == (.5, .002, 1000)
    assert p['fallback_usd'] > 0 and p['estimate_status'] == 'mixed_with_fallback'
    assert p['fallback_share_pct'] == round(100*p['fallback_usd']/(.502+p['fallback_usd']), 2)
    parent = agg.get_tasks(day, day)['tasks'][0]
    assert parent['cost_provenance'] == agg.get_task_detail('parent')['totals']['cost_provenance'] == p
    assert (parent['active_duration_ms'], parent['wall_duration_ms'], parent['focus_ratio_pct']) == (120000, 120000, 100.)
    detail = agg.get_task_detail('parent', include_children=False)['totals']
    assert (detail['active_duration_ms'], detail['wall_duration_ms'], detail['focus_ratio_pct']) == (120000, 120000, 100.)
    assert agg.get_task_detail('child')['totals']['cost_provenance']['estimate_status'] == 'source_reported'
    priced, = agg.get_tasks(day, day, model='priced', collapse_subagents=False)['tasks']
    assert priced['cost_provenance']['estimate_status'] == 'rate_card'
    assert priced['active_duration_ms'] == 120000
    ingest(db, events=[event('fallback', t, task='solo')])
    fallback = agg.get_task_detail('solo')['totals']['cost_provenance']
    assert (fallback['estimate_status'], fallback['pricing_model_id'], fallback['fallback_share_pct']) == (
        'fallback_only', 'default', 100.)
    empty = agg.get_overview('2030-02-02', '2030-02-02')['totals']
    assert empty['active_duration_ms'] == empty['task_active_sum_ms'] == 0 and empty['focus_ratio_pct'] is None


def test_diagnostics_only_emits_aggregate_exposure(hub):
    db, agg = hub
    at = datetime.now(timezone.utc)
    day = str(at.date())
    diag = DiagnosticsEngine(db, agg)
    ingest(db, quotas=[probe(at, 82)])
    ids = {'quota_evidence_conflict', 'pricing_fallback_exposure'}
    assert not ids.intersection(f['id'] for f in diag.analyze(day, day)['findings'])
    ingest(db, events=[event('one', at)], quotas=[probe(at, 1, evidence_state='suspect', evidence_reason='fixture-marker')])
    found = {f['id']: f for f in diag.analyze(day, day)['findings'] if f['id'] in ids}
    assert set(found) == ids and 'fixture' not in json.dumps(found)
    assert found['quota_evidence_conflict']['metric_value'] == '1个窗口'
    assert '编辑模型单价' in found['pricing_fallback_exposure']['recommendation']
    assert found['pricing_fallback_exposure']['metric_value'] == '1.00K Token'


def test_collector_broadcasts_once_per_sweep(hub, monkeypatch):
    db, agg = hub
    seen = []
    m = CollectorManager(db, {}, SimpleNamespace(publish=lambda event, payload: seen.append((event, payload['kind']))), agg)
    t = datetime.now(timezone.utc)
    q = probe(t, 14)
    batch = IngestBatchRequest.model_validate({'events': [event('e', t), event('f', t+timedelta(seconds=10))], 'quotas': [q]})
    m.adapters = [SimpleNamespace(adapter_id='fixture', sync=lambda *a, **kw: batch)]
    m.sync_once()
    assert seen.count(('update', 'activity_changed')) == seen.count(('update', 'quota_evidence_changed')) == 1
    seen.clear()
    m.sync_once()
    assert not seen
    q.update(evidence_state='unstable')
    monkeypatch.setattr(m.quota_poller, 'poll_all_with_status', lambda: ([QuotaSnapshotIn(**q)], {'fixture':'ok'}))
    try:
        m.poll_quotas_once()
        assert set(seen) == {('update', k) for k in ('quota_polled', 'quota_evidence_changed', 'quotas_updated')}
        seen.clear()
        m.poll_quotas_once()
        assert not seen
        q.update(observed_at=format_utc(t+timedelta(seconds=1)), evidence_state='stable')
        m.poll_quotas_once()
        seen.clear()
        q.update(observed_at=format_utc(t+timedelta(seconds=2)))
        assert m.poll_quotas_once()['inserted_quotas'] == 0
        assert ('update', 'quota_evidence_changed') in seen
    finally:
        m.stop()


def test_order_sensitive_overview_alert(tmp_path):
    # Identical daily inputs and active spans do not imply identical cache-miss runs.
    at = datetime(2030, 2, 1, 12, tzinfo=timezone.utc)
    outputs = []
    snapshots = []
    for tag, sequence in [('continuous', [30000, 30000, 30000, 1]), ('split', [30000, 1, 30000, 30000])]:
        db = UsageDatabase(tmp_path / tag, timezone_name='UTC')
        try:
            ingest(db, events=[event(str(i), at+timedelta(seconds=i), input_uncached=n, cost_usd=1.)
                               for i, n in enumerate(sequence)])
            with db.read_conn() as conn:
                snapshots.append([[tuple(r) for r in conn.execute(f'SELECT * FROM {table}')] for table in
                                  ('daily_rollup', 'task_daily_rollup', 'task_activity_daily', 'global_activity_daily',
                                   'quota_latest', 'quota_source_latest')])
            overview = UsageAggregator(db).get_overview(str(at.date()), str(at.date()))
            outputs.append([a['consecutive_zero_cache_turns'] for a in overview['cache_miss_alerts']])
        finally:
            db.close()
    assert snapshots[0] == snapshots[1]
    assert outputs == [[3], []]


def test_explicit_unknown_at_validated_internal_ingress(hub):
    db, agg = hub
    now = datetime.now(timezone.utc)
    ingest(db, quotas=[probe(now, 23), probe(now, 87, evidence_state='unknown')])
    _, w = window(agg)
    assert w['probe_warning']['evidence_state'] == 'unknown' and w['used_value'] == 23


@pytest.mark.parametrize('method', ['get_quotas', 'get_overview', 'get_tasks'])
def test_hot_reads_do_not_consult_event_history(hub, method):
    db, agg = hub
    old_ts = datetime.now(timezone.utc) - timedelta(days=5)
    day = str(old_ts.date())
    ts_start = (old_ts - timedelta(minutes=2)).isoformat().replace('+00:00', 'Z')
    ts_end = old_ts.isoformat().replace('+00:00', 'Z')
    ingest(
        db,
        tasks=[dict(task_id='t1', agent_id='codex', title='completed', status='completed',
                    started_at=ts_start, last_active_at=ts_end, ended_at=ts_end)],
        events=[event('a', old_ts, duration_ms=15000)],
        quotas=[probe(datetime.now(timezone.utc), 25)],
    )
    # 1. Verify no full table SCAN usage_events occurs on any hot read.
    traced_sql: list[str] = []
    with db.read_conn() as conn:
        conn.set_trace_callback(traced_sql.append)
        try:
            res = getattr(agg, method)(day, day)
        finally:
            conn.set_trace_callback(None)
        assert res
        for sql in traced_sql:
            if 'usage_events' in sql.lower() and sql.strip().upper().startswith('SELECT'):
                plan_rows = conn.execute(f'EXPLAIN QUERY PLAN {sql}').fetchall()
                plan_text = ' | '.join(str(r[-1]) for r in plan_rows)
                has_unindexed_scan = ('SCAN usage_events' in plan_text and 'USING INDEX' not in plan_text)
                assert not has_unindexed_scan, f'Unindexed full scan on usage_events: {plan_text}\nSQL: {sql}'
    # 2. Prove v2.0.0 metrics (active_duration_ms & cost_provenance) read strictly from materialized tables
    #    even when historical raw usage_events rows are absent.
    with db.write_conn() as conn:
        conn.execute('DELETE FROM usage_events')
    agg2 = UsageAggregator(db)
    res2 = getattr(agg2, method)(day, day)
    if method == 'get_overview':
        assert res2['totals']['active_duration_ms'] == 15000
        assert res2['totals']['cost_provenance']['estimate_status'] in ('source_reported', 'rate_card', 'mixed_with_fallback', 'fallback_only')
    elif method == 'get_tasks':
        assert res2['tasks'][0]['active_duration_ms'] == 15000
        assert res2['tasks'][0]['cost_provenance']['estimate_status'] in ('source_reported', 'rate_card', 'mixed_with_fallback', 'fallback_only')
