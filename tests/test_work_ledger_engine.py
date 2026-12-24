"""Detached synthetic fixtures: never use the desktop logs, a real catalog, or a live account."""
import copy
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter

import pytest
import yaml

from backend.db import SCHEMA_SQL
from backend.work_ledger import ConservationError, load_catalog, load_raw_snapshot, run_work_ledger
from backend.work_ledger import engine, extractors
from backend.work_ledger.catalog import HEARTBEAT, PENDING

DAY = '2030-01-08'
NOW = '2030-03-31T12:00:00Z'
ROOT = 'codex:first'
A, B = 'general-engineering', 'docs-writing'


def at(minute=0, day=DAY):
    return (datetime.fromisoformat(day).replace(tzinfo=timezone.utc) + timedelta(minutes=minute)).isoformat()


def task(tid, title='?', **rest):
    return dict(task_id=tid, agent_id=tid.split(':')[0], title=title, started_at=at(), **rest)


def event(eid, tid=ROOT, minute=0, *, day=DAY, cost=5, aid='api', **kw):
    return dict(dict(event_id=eid, task_id=tid, agent_id=tid.split(':')[0], account_id=aid,
                occurred_at=at(minute, day), local_date=day, local_hour=0, input_uncached=11,
                cache_read=7, cache_write=3, output_total=5, reasoning_tokens=2, total_tokens=26,
                cost_usd=cost/1_000_000, reported_cost_usd=None, cost_source='rate_card',
                pricing_tier='standard', duration_ms=1000, turn_index=None), **kw)


def turn(text, minute, paths=()):
    return dict(ts=at(minute), text=text, paths=list(paths), locator=f'conversation:L{minute+1}')


def snapshot(events, *, tasks=(), accounts=(), turns=None, **rest):
    return dict(tasks_by_id={**{e['task_id']: task(e['task_id']) for e in events}, **{t['task_id']: t for t in tasks}},
                accounts_by_id={a['account_id']: a for a in accounts}, events=events, unified_turns=turns or {},
                snapshot_as_of_utc=NOW, timezone='UTC', **rest)


def sequence(labels):
    events = [event(f'e{i}', minute=i) for i in range(len(labels))]
    return snapshot(events, turns={ROOT: [turn(label, i) for i, label in enumerate(labels)]})


def sql_write(path, rows_by_table):
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(SCHEMA_SQL)
        for table, rows in rows_by_table.items():
            for r in rows:
                conn.execute(f"INSERT INTO {table}({','.join(r)}) VALUES({','.join('?' for _ in r)})", tuple(r.values()))
        conn.commit()


def jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b''.join((json.dumps(r) + '\n').encode() for r in rows))
    return path


@pytest.fixture
def run(tmp_path):
    def compute(snap, **kwargs):
        return run_work_ledger(tmp_path, raw_snapshot=snap, **kwargs)
    return compute


def test_hard_heartbeat_sustained_switch_and_sandwich(run):
    labels = ['refactor', 'documentation', 'refactor', '<heartbeat>', 'refactor', 'documentation', 'user guide']
    segs = run(sequence(labels))['segments']
    assert [(s['work_id'], s['event_ids']) for s in segs] == [
        (A, ['e0', 'e1', 'e2']), (HEARTBEAT, ['e3']), (A, ['e4']), (B, ['e5', 'e6'])]


def test_continuation_and_long_running_single_project_not_fragmented(run):
    snap = sequence(['重构' if i % 9 == 0 else 'continue' for i in range(500)])
    assert [(s['work_id'], len(s['event_ids'])) for s in run(snap)['segments']] == [(A, 500)]


def test_path_and_body_win_over_noisy_title(run):
    tids = ['claude:path', 'hanako:body']
    s = snapshot([event(str(i), t) for i, t in enumerate(tids)], tasks=[task(t, 'deployment') for t in tids],
                 turns={tids[0]: [turn('check it', 0, ['/sample/docs/index'])], tids[1]: [turn('使用手册', 0)]})
    out = run(s)['work_items']
    assert len(out) == 1 and out[0]['work_id'] == B
    assert {s['evidence']['matched_anchor'].split(':')[0] for s in out[0]['segments']} == {'path', 'entity'}


@pytest.mark.parametrize('labels', [ ['aurora lattice spectrum', 'aurora lattice plots'], ['紫晶谱线测量', '紫晶谱线采样'] ])
def test_local_tfidf_discovers_unregistered_topics(run, labels):
    tids = ['claude:x', 'codex:y', 'hanako:z']
    s = snapshot([event(str(i), t) for i, t in enumerate(tids)], turns={t: [turn(label, 0)] for t, label in zip(tids, [*labels, 'unrelated'])})
    out = run(s)
    topics = [w for w in out['work_items'] if w['work_id'].startswith('topic:')]
    assert len(topics) == 1 and len(topics[0]['segments']) == 2 and topics[0]['events_count'] == 2
    assert len(out['work_items']) == 2 and run(s) == out
    assert all(v['tokens_with_turns_pct'] == 100 for v in out['content_coverage_by_agent'].values())


def test_evidence_for_every_segment_including_empty_title(run):
    out = run(snapshot([event('solo')], tasks=[task(ROOT, '')]))
    ev = out['segments'][0]['evidence']
    assert all(ev[k] for k in ('platform', 'session_id', 'time_window', 'matched_anchor', 'snippet', 'locator'))
    assert ev['time_window'] == [at(), at()] and ev['locator'] == 'usage_events:solo'


def test_double_cut_dedup_reverse_insert_and_stable_event_anchors(run):
    s = sequence(['refactor']*8)
    later = dict(op='split_session', root_task_id=ROOT, split_at_utc=at(5), before_work_id='left', after_work_id='right')
    earlier = dict(later, split_at_utc=at(2), after_work_id='middle')
    original = run(s, overrides=[later])['segments'][-1]['segment_id']
    rows = [later, earlier, earlier, dict(op='reassign_segment', segment_id=original, target_work_id='last')]
    out = run(s, overrides=rows)
    assert [(seg['work_id'], seg['event_ids']) for seg in out['segments']] == [
        ('left', ['e0', 'e1']), ('middle', ['e2', 'e3', 'e4']), ('last', ['e5', 'e6', 'e7'])]
    assert out['segments'][-1]['segment_id'] == original
    assert out['segments'][-1]['evidence']['locator'] == 'conversation:L6'
    assert out['totals'] == run(s)['totals'] and run(s, overrides=rows) == out


def test_replay_order_pin_merge_rename_reassign_and_undo_of_undo(run):
    snap = sequence(['refactor']*4)
    frozen = copy.deepcopy(snap)
    rows = [dict(id='cut', op='split_session', root_task_id=ROOT, split_at_utc=at(2), after_work_id='late'),
            dict(id='pin', op='pin_rule', keyword='refactor', target_work_id='pinned'),
            dict(id='move', op='reassign_segment', root_task_id=ROOT, first_event_id='e2', target_work_id='late'),
            dict(id='merge', op='merge_work', source_work_id='pinned', target_work_id='combined'),
            dict(id='name', op='rename_work', work_id='combined', new_name='Combined')]
    after = run(snap, overrides=rows)
    assert {w['work_id']: w['name'] for w in after['work_items']} == {'combined': 'Combined', 'late': 'late'}
    undo = [dict(id='u'+r['id'], op='undo', target_override_id=r['id']) for r in rows]
    assert run(snap, overrides=rows+undo) == run(snap)
    assert run(snap, overrides=rows+undo+[dict(op='undo', target_override_id='ucut')]) == run(snap, overrides=rows[:1])
    assert run(snap, overrides=[dict(r, active=False) for r in rows]) == run(snap)
    assert after['totals'] == run(snap)['totals'] and frozen == snap


def test_catalog_replacement_pin_priority_and_external_fee(tmp_path, run):
    defaults = load_catalog(tmp_path)
    assert defaults.match('refactor', [])[0] == A and defaults.off_ledger_subscriptions == ()
    (tmp_path/'work_catalog.yaml').write_text(yaml.safe_dump(dict(work_items=[dict(work_id='local', content_patterns=['prism'])],
          pin_rules=[dict(keyword='prism', target_work_id='file-pin')], off_ledger_subscriptions=[dict(account_id='external',
          billing_periods=[dict(start=DAY, end=DAY, total_net=3)])])), encoding='utf-8')
    cat = load_catalog(tmp_path, pin_rules=[dict(keyword='prism', target_work_id='sidecar-pin')])
    assert cat.match('refactor', [])[0] == PENDING and cat.match('prism', [])[0] == 'sidecar-pin'
    assert run(sequence(['prism']), catalog=cat)['segments'][0]['work_id'] == 'sidecar-pin'
    s = snapshot([event('one')], tasks=[task(ROOT, 'prism')], turns={ROOT: [turn('check it', 0)]})
    assert run(s, catalog=cat)['segments'][0]['work_id'] == 'sidecar-pin'
    out = run(sequence(['prism']))
    assert out['off_ledger_subscriptions'] == {'external': 3_000_000}
    assert out['totals']['total_configured_cash_micro'] == 5


def test_live_wal_snapshot_on_one_connection_including_uncheckpointed_rows(tmp_path, monkeypatch):
    path = tmp_path/'usage hub #1.sqlite'
    t = dict(task(ROOT), last_active_at=at())
    e = dict(event('one'), model_raw='test', model_canonical='test')
    sql_write(path, {'tasks': [t], 'usage_events': [e]})
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('PRAGMA wal_autocheckpoint=0')
        writer.execute("UPDATE tasks SET title='before'")
        writer.commit()
        original = sqlite3.connect
        traces, uris = [], []
        def trace(stmt):
            traces.append(stmt)
            if stmt == 'SELECT * FROM accounts':
                writer.execute("UPDATE tasks SET title='after'")
                writer.execute('UPDATE usage_events SET input_uncached=99')
                writer.commit()
        def connect(database, **kw):
            uris.append(database)
            conn = original(database, **kw)
            conn.set_trace_callback(trace)
            return conn
        monkeypatch.setattr(sqlite3, 'connect', connect)
        s = load_raw_snapshot(tmp_path, db_path=path, sources={})
        assert s['tasks_by_id'][ROOT]['title'] == 'before' and s['events'][0]['input_uncached'] == 11
        assert s['events'][0]['reported_cost_usd'] is None and s['events'][0]['duration_ms'] == 1000
        assert len(uris) == 1 and uris[0].endswith('?mode=ro')
        assert writer.execute('SELECT input_uncached FROM usage_events').fetchone()[0] == 99
        assert traces[:2] == ['PRAGMA query_only=ON', 'BEGIN'] and traces[-1] == 'ROLLBACK'
        with pytest.raises(sqlite3.OperationalError), extractors.sqlite_snapshot(path) as conn:
            conn.execute('UPDATE usage_events SET total_tokens=0')


def account(aid, plan='subscription', **cfg):
    return dict(account_id=aid, plan_type=plan, config_json=json.dumps(cfg))


def test_grants_across_years_and_two_subscription_pools_exact(run):
    # Prior-year use leaves 3 micro in g1. The January event consumes both sources.
    es = [event('prior', day='2029-12-31', cost=8), event('mixed', cost=14),
          event('direct1', aid='s1', cost=6), event('direct2', aid='s2', cost=7)]
    grants = [dict(grant_id=f'g{i}', source_subscription=f's{i}', start='2029-12-01', end=DAY,
                   amount_usd=amount/1_000_000) for i, amount in [(1, 11), (2, 7)]]
    accts = [account('api', 'payg', credit_grants=grants)] + [account(f's{i}', billing_periods=[
        dict(start=DAY, end=DAY, total_net=fee/1_000_000)]) for i, fee in [(1, 10), (2, 21)]]
    out = run(snapshot(es, accounts=accts), start_date='2030-01-01', end_date='2030-01-31')
    m = out['event_finance']['mixed']
    assert {g['grant_id']: g['covered_micro'] for g in m['grant_allocations']} == {'g1': 3, 'g2': 7}
    assert m['credit_covered_micro'] == 10 and m['api_cash_micro'] == 4
    assert m['sub_sources'] == {'s1': 3, 's2': 10}  # 21 split evenly: lexical first gets the odd micro
    assert out['totals'] == dict(total_equiv_micro=27, total_api_cash_micro=4, total_credit_covered_micro=10,
            total_sub_cash_alloc_micro=31, unlogged_sub_gap_micro=0, total_configured_cash_micro=35, off_ledger_micro=0)


def test_month_gap_and_date_selection_never_reweights(run):
    es = [event('a', aid='sub', day='2030-01-01', cost=1), event('b', aid='sub', day='2030-01-31', cost=3)]
    a = account('sub', monthly_fee=0.000030, active_from='2030-01-01', active_to='2030-02-28')
    s = snapshot(es, accounts=[a])
    full = run(s, start_date='2030-01-01', end_date='2030-02-28')
    jan1 = run(s, start_date='2030-01-01', end_date='2030-01-01')
    jan31 = run(s, start_date='2030-01-31', end_date='2030-01-31')
    feb = run(s, start_date='2030-02-09', end_date='2030-02-11')
    assert [jan1['totals']['total_sub_cash_alloc_micro'], jan31['totals']['total_sub_cash_alloc_micro']] == [8, 23]
    assert jan31['segments'][0]['segment_id'] == jan1['segments'][0]['segment_id']
    assert full['totals']['unlogged_sub_gap_micro'] == 28 and full['totals']['total_configured_cash_micro'] == 59
    assert feb['segments'] == [] and feb['totals']['total_configured_cash_micro'] == feb['totals']['unlogged_sub_gap_micro'] == 3
    cut = [dict(op='split_session', root_task_id=ROOT, split_at_utc=at(day='2030-01-15'), after_work_id='other')]
    assert run(s, overrides=cut)['event_finance'] == full['event_finance']


def test_token_only_weight_and_no_weight_with_recorded_zero_usage(run):
    a = account('sub', billing_periods=[dict(start=DAY, end=DAY, total_net=.000011)])
    es = [event('z', aid='sub', cost=0, total_tokens=5), event('y', aid='sub', cost=0, total_tokens=5)]
    out = run(snapshot(es, accounts=[a]))
    assert [out['event_finance'][i]['sub_cash_alloc_micro'] for i in ('y', 'z')] == [6, 5]
    es = [dict(e, total_tokens=0) for e in es]
    out = run(snapshot(es, accounts=[a]))
    assert out['totals']['unlogged_sub_gap_micro'] == 11 and out['totals']['total_sub_cash_alloc_micro'] == 0


def test_cost_provenance_and_parallel_active_interval_union(run):
    es = [event('a', minute=1, duration_ms=20_000, cost_source='default_fallback', cost=3),
          event('b', 'claude:other', minute=1, duration_ms=40_000, cost_source='source_reported', cost=5),
          event('c', minute=4), event('d', minute=20)]
    s = snapshot(es, tasks=[task(t, 'refactor') for t in (ROOT, 'claude:other')])
    w = run(s)['work_items'][0]
    assert w['active_duration_ms'] == 40_000 + 180_000 + 1000
    assert sum(seg['active_duration_ms'] for seg in w['segments']) > w['active_duration_ms']
    assert w['cost_provenance'] == dict(events_by_source={'default_fallback': 1, 'source_reported': 1, 'rate_card': 2},
                                         fallback_equiv_micro=3, fallback_tokens=26, fallback_cost_share=3/18)


@pytest.mark.parametrize('column', [*engine.TOKENS, *engine.MONEY, 'event_ids', 'events_count', 'total_configured_cash_micro'])
def test_zero_tolerance_fault_injection_before_return(run, monkeypatch, column):
    verify = engine._verify
    def corrupt(events, segments, totals):
        if column == 'event_ids':
            segments[0][column] = ['e0', 'e0']  # unchanged count, one missing ID
        elif column == 'total_configured_cash_micro':
            totals[column] += 1
        else:
            segments[0][column] += 1
        verify(events, segments, totals)
    monkeypatch.setattr(engine, '_verify', corrupt)
    with pytest.raises(ConservationError):
        run(sequence(['refactor']*2))


def test_native_sources_graph_multihop_and_designated_collision(tmp_path):
    roots = {p: tmp_path/p for p in ('codex', 'antigravity', 'claude', 'hanako', 'kimi-code', 'kimi-work', 'bridge')}
    tids = ['codex:p', 'antigravity:q', 'hanako:h', 'kimi-code:k', 'claude:c', 'kimi-work:w']
    tasks = [task(t) for t in tids]
    # Title-only false-positive carries the same short reference as a dedicated job.
    tasks[2]['title'] = 'dispatch:abcdef0123'
    jsonl(roots['codex']/'sessions'/'rollout.jsonl', [dict(type='session_meta', payload={'id':'p'}),
          dict(timestamp=at(), type='response_item', payload=dict(role='user', content=[dict(type='input_text', text='refactor')]))])
    jsonl(roots['antigravity']/'brain/q/.system_generated/logs/transcript_full.jsonl', [dict(type='USER_INPUT',
          created_at=at(), step_index=1, content='<USER_REQUEST>unknown job</USER_REQUEST>')])
    hp = jsonl(roots['hanako']/'archive'/'other.jsonl', [dict(type='message', timestamp=at(), message=dict(role='user', content='documentation'))])
    with closing(sqlite3.connect(roots['hanako']/'session-manifest.db')) as c:
        c.execute('CREATE TABLE session_manifests(session_id,current_locator_path)')
        c.execute('INSERT INTO session_manifests VALUES(?,?)', ('h', str(hp)))
        c.commit()
    for platform, raw in [('kimi-code', 'k'), ('kimi-work', 'w')]:
        jsonl(roots[platform]/'sessions/ws'/raw/'agents/main/wire.jsonl', [dict(type='turn.prompt', time=at(), input='debugging')])
    jsonl(roots['claude']/'projects/ws/c.jsonl', [dict(type='user', sessionId='c', timestamp=at(), message=dict(content='misc')),
          dict(type='assistant', message=dict(content=[dict(type='tool_use', input={'file_path':'/example/src/a'})]))])
    db = roots['bridge']/'mailbox.sqlite3'
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as c:
        c.execute('CREATE TABLE tasks(id,origin,target,mode,locator,created,remote)')
        c.executemany('INSERT INTO tasks VALUES(?,?,?,?,?,?,?)', [
             ('abcdef012345', 'codex/p', 'antigravity', 'desktop', '', at(), 'desktop:q'),
             ('ed0123456789', 'antigravity/q', 'kimi-code', 'dispatch', '', at(), 'chat:k'),
             ('fedcba012345', 'codex/p', 'hanako', 'designated', '', at(), str(hp))])
        c.commit()
    es = [event(f'e{i}', t) for i, t in enumerate(tids)]
    sql_write(tmp_path/'usage_hub.sqlite', {'tasks': [dict(t, last_active_at=at()) for t in tasks],
               'usage_events': [dict(e, model_raw='example', model_canonical='example') for e in es]})
    snap = load_raw_snapshot(tmp_path, sources=roots, as_of_utc=NOW)
    assert set(snap['unified_turns']) == set(tids)
    out = run_work_ledger(tmp_path, raw_snapshot=snap)
    segs = {s['root_task_id']:s for s in out['segments']}
    assert set(out['bridge_graph']) == {'antigravity:q', 'kimi-code:k'} and out['designated'] == ['hanako:h']
    assert segs['hanako:h']['work_id'] == B and segs['hanako:h']['parent_task_id'] is None
    assert segs['kimi-code:k']['parent_task_id'] == 'antigravity:q'
    assert all(segs[t]['work_id'] == A for t in set(tids)-{'hanako:h'})
    assert all(s['evidence']['locator'] and s['evidence']['snippet'] for s in segs.values())
    assert sum(w['events_count'] for w in out['work_items']) == 6


def test_title_receipt_requires_real_call_not_quoted_text_and_designated_ref(tmp_path):
    tasks = {t['task_id']: t for t in [task('antigravity:p'), task('codex:c', 'dispatch:abcd123456'),
                                           task('hanako:h', 'dispatch:aa00112233')]}
    p = tmp_path/'brain/p/.system_generated/logs/transcript.jsonl'
    rows = [dict(type='USER_INPUT', created_at=at(), content='copied {"task_id":"aa00112233"}'),
            dict(type='PLANNER_RESPONSE', created_at=at(), tool_calls=[dict(name='ask_agent', id='call')]),
            dict(type='TOOL_RESULT', created_at=at(), tool_call_id='call', result={'task_id':'abcd123456'})]
    jsonl(p, rows[:2])
    jsonl(p.with_name('transcript_full.jsonl'), [*rows[2:], dict(type='TOOL_RESULT', created_at=at(),
          tool_call_id='different-call', result={'task_id':'aa00112233'})])
    result = extractors.extract_sources(tasks, {'antigravity':tmp_path})
    assert list(result['bridge_graph']) == ['codex:c']
    links, blocked = extractors.build_bridge_graph(tasks, [dict(id='abcd123456xx', mode='designated', origin='antigravity/p')],
                                                   receipts=[('abcd123456', 'antigravity:p', extractors.timestamp(at()))])
    assert 'codex:c' in blocked and not links


def test_bridge_uses_dispatch_time_even_when_parent_now_on_different_topic(run):
    s = sequence(['refactor', 'refactor', 'documentation', 'documentation'])
    child = 'claude:child'
    s['tasks_by_id'][child] = task(child, 'deployment')
    s['events'].append(event('child', child, minute=10))
    s['bridge_graph'] = {child: dict(parent_task_id=ROOT, created_ts=extractors.timestamp(at(1)), bridge_ref='ref')}
    out = run(s)
    assert next(x for x in out['segments'] if x['root_task_id'] == child)['work_id'] == A
    override = dict(op='reassign_segment', root_task_id=ROOT, first_event_id='e0', target_work_id='corrected')
    assert next(x for x in run(s, overrides=[override])['segments'] if x['root_task_id'] == child)['work_id'] == 'corrected'


def test_cache_cold_warm_append_rewrite_and_rotation(tmp_path, monkeypatch):
    sid = 'claude:one'
    tasks = {sid: task(sid)}
    cache = {}
    p = tmp_path/'projects/ws/one.jsonl'
    first = dict(type='user', timestamp=at(), sessionId='one', message=dict(content='refactor '+ 'x'*1000))
    jsonl(p, [first, *([dict(type='assistant', message={'content':'irrelevant '*32})]*12000)])
    def extract():
        return extractors.extract_sources(tasks, {'claude': tmp_path}, cache)['unified_turns'][sid]
    a = extract()
    assert len(a[0]['text']) == 600 and len(json.dumps(cache)) < 2400
    original = Path.open
    def forbid(*args, **kw):
        raise AssertionError('unchanged JSONL was reopened')
    with monkeypatch.context() as m:
        m.setattr(Path, 'open', forbid)
        t = perf_counter()
        assert extract() == a and perf_counter()-t < 1
    second = dict(first, message={'content':'documentation'})
    with original(p, 'ab') as f:
        f.write(json.dumps(second).encode()+b'\n')
    consumed = []
    impl = extractors._consume
    def observe(*args):
        consumed.append(args[-1]); impl(*args)
    monkeypatch.setattr(extractors, '_consume', observe)
    assert len(extract()) == 2 and consumed == [12002]
    jsonl(p, [second])
    assert [r['text'] for r in extract()] == ['documentation']
    p.unlink()
    assert extractors.extract_sources(tasks, {'claude': tmp_path}, cache)['unified_turns'] == {} and not cache


def test_incremental_torn_final_line_without_rescanning_prefix(tmp_path, monkeypatch):
    p = tmp_path/'projects/ws/m.jsonl'
    row = dict(type='user', timestamp=at(), message=dict(content='one'))
    jsonl(p, [row]*12)
    with p.open('ab') as f:
        f.write(b'{"type":"user",')
    cache, tasks = {}, {'claude:m': task('claude:m')}
    old = extractors.extract_sources(tasks, {'claude': tmp_path}, cache)
    assert len(old['unified_turns']['claude:m']) == 12 and len(old['diagnostics']) == 1
    with p.open('ab') as f:
        f.write(b'"message":{"content":"two"}}\n')
    lines = []
    consume = extractors._consume
    def count(*args):
        lines.append(args[-1]); consume(*args)
    monkeypatch.setattr(extractors, '_consume', count)
    new = extractors.extract_sources(tasks, {'claude': tmp_path}, cache)
    assert len(old['unified_turns']['claude:m']) == 12
    assert lines == [13] and not new['diagnostics'] and new['unified_turns']['claude:m'][-1]['text'] == 'two'


def test_step_index_breaks_equal_clock_ties_but_manual_cut_remains_half_open(run):
    tid = 'antigravity:sample'
    es = [event(f'agy:sample:{step}', tid) for step in (2, 4, 6)]
    s = snapshot(es, turns={tid: [dict(turn(text, 0), step_index=idx) for text, idx in
                                   [('refactor', 1), ('<heartbeat>', 3), ('documentation', 5)]]})
    out = run(s)
    assert [(x['event_ids'], x['work_id']) for x in out['segments']] == [
        (['agy:sample:2'], A), (['agy:sample:4'], HEARTBEAT), (['agy:sample:6'], B)]
    cut = dict(op='split_session', root_task_id=tid, split_at_utc=at(), before_work_id='left', after_work_id='right')
    out2 = run(s, overrides=[cut])
    assert {x['work_id'] for x in out2['segments']} == {'right'} and out['totals'] == out2['totals']


def test_optional_codex_thread_estimates_never_enter_the_exact_ledger(tmp_path):
    state = tmp_path/'state.sqlite'
    with closing(sqlite3.connect(state)) as c:
        c.execute('CREATE TABLE threads(id,title,cwd,tokens_used,created_at)')
        c.executemany('INSERT INTO threads VALUES(?,?,?,?,?)', [('first', 'Trace', '/lab', 70, 1),
            ('child', 'Trace (2)', '/lab', 130, 2), ('other', 'Trace (3)', '/other', 90, 3)])
        c.commit()
    t = dict(task(ROOT), last_active_at=at())
    e = dict(event('usage'), model_raw='sample', model_canonical='sample')
    sql_write(tmp_path/'usage_hub.sqlite', {'tasks':[t], 'usage_events':[e]})
    out = run_work_ledger(tmp_path, sources={'codex_state':state}, as_of_utc=NOW)
    assert out['codex_historical_backfill_layer'] == dict(threads=2, raw_tokens=220, fork_deducted_tokens=70, effective_tokens=150)
    assert out['work_items'][0]['total_tokens'] == 26 and out['totals']['total_api_cash_micro'] == 5


def test_native_parent_no_events_and_graph_cycle(run):
    child, other = 'claude:session:sub:unit', 'claude:other'
    p = 'claude:session'
    s = snapshot([event('a', child), event('b', other)], tasks=[task(p, 'documentation'),
                  task(child, parent_task_id=p), task(other, 'refactor')])
    segs = {x['root_task_id']: x for x in run(s)['segments']}
    assert segs[child]['work_id'] == B and segs[child]['parent_task_id'] == p
    s['tasks_by_id'][p]['parent_task_id'] = child
    segs = {x['root_task_id']: x for x in run(s)['segments']}
    assert segs[child]['parent_task_id'] is None and segs[child]['work_id'] == PENDING


def test_local_fee_horizon_and_multicurrency_shared_kernel(run):
    # The UTC instant is already the following local day. An as-of cannot advance
    # beyond the frozen snapshot and no row later than the instant may be included.
    s = snapshot([event('later', day='2030-01-09')], accounts=[account('sub', billing_periods=[
        dict(start='2030-01-09', end='2030-01-09', currency='AUD', total_net=3)])])
    s.update(snapshot_as_of_utc='2030-01-08T18:00:00Z', timezone='Asia/Shanghai', fx_aud=1.5)
    out = run(s, as_of_utc=NOW, start_date=DAY)
    assert out['segments'] == [] and out['totals']['unlogged_sub_gap_micro'] == 2_000_000
    assert run(s, as_of_utc='2030-01-08T14:00:00Z', start_date=DAY)['totals']['total_configured_cash_micro'] == 0


def test_end_to_end_incremental_budget(tmp_path):
    tid = 'claude:sample'
    t = dict(task(tid), last_active_at=at())
    es = [dict(event(f'r{i}', tid, minute=i/60), model_raw='sample', model_canonical='sample') for i in range(2000)]
    db = tmp_path/'usage_hub.sqlite'
    sql_write(db, {'tasks':[t], 'usage_events':es})
    log = jsonl(tmp_path/'native/projects/ws/sample.jsonl', [dict(type='user', timestamp=at(), message={'content':'refactor'}),
          *([dict(type='assistant', message={'content':'transcript detail '*24})]*12000)])
    args = dict(sources={'claude':tmp_path/'native'}, source_cache={}, as_of_utc=NOW)
    baseline = run_work_ledger(tmp_path, **args)
    with log.open('ab') as f:
        f.write((json.dumps(dict(type='user', timestamp=at(40), message={'content':'<heartbeat>'}))+'\n').encode())
    e = dict(es[-1], event_id='new', occurred_at=at(40))
    sql_write(db, {'usage_events':[e]})
    start = perf_counter()
    refreshed = run_work_ledger(tmp_path, **args)
    elapsed = perf_counter()-start
    assert refreshed['segments'][-1]['work_id'] == HEARTBEAT and refreshed['segments'][-1]['event_ids'] == ['new']
    assert refreshed['totals']['total_equiv_micro'] == baseline['totals']['total_equiv_micro'] + 5
    print(f'incremental synthetic refresh: {elapsed:.3f}s (2001 events, 12002 JSONL rows)')
    assert elapsed < 1


@pytest.mark.parametrize('label,paths', [
    ('切换到编写文档', []), ('check it', ['/sample/docs/index']),
    ('请编写文档并输出使用手册', []), ('write a user guide', []),
])
def test_short_independent_detour_survives_fast_return_and_merge(run, label, paths):
    snap = sequence(['refactor', label, 'refactor'])
    snap['unified_turns'][ROOT][1]['paths'] = paths
    snap['events'][1]['account_id'] = 'sub'
    snap['accounts_by_id'] = {
        'api': account('api', 'payg', credit_grants=[dict(grant_id='g', start=DAY, end=DAY, amount_usd=.000006)]),
        'sub': account('sub', billing_periods=[dict(start=DAY, end=DAY, total_net=.000011)]),
    }
    result = run(snap)
    assert [(s['work_id'], s['event_ids']) for s in result['segments']] == [
        (A, ['e0']), (B, ['e1']), (A, ['e2'])]
    t = result['totals']
    assert [t['total_' + col] for col in engine.MONEY] == [15, 4, 6, 11]
    merged = run(snap, overrides=[dict(op='merge_work', source_work_id=B, target_work_id=A)])
    assert len(merged['work_items']) == 1
    assert merged['event_finance'] == result['event_finance'] and merged['totals'] == t


def test_cross_window_similarity_is_not_transitive(run):
    labels = ['aurora lattice', 'aurora lattice basalt mineral', 'basalt mineral']
    for order in (labels, labels[::-1], [labels[1], labels[2], labels[0]]):
        tids = ['codex:x', 'claude:y', 'hanako:z']
        snap = snapshot([event(str(i), tid) for i, tid in enumerate(tids)],
                        turns={tid: [turn(label, 0)] for tid, label in zip(tids, order)})
        out = run(snap)
        topics = [w for w in out['work_items'] if w['work_id'].startswith('topic:')]
        assert len(topics) == 1 and topics[0]['events_count'] == 2
        assert str(order.index(labels[1])) in [eid for s in topics[0]['segments'] for eid in s['event_ids']]
        assert sum(w['events_count'] for w in out['work_items']) == 3


def test_explicit_orders_separate_cloned_titles_and_reunite_daily_followups(run):
    template = '海港建设专项本周交付清单与校对要求 工单 '
    tids = ['codex:one', 'claude:two', 'hanako:three', 'codex:child']
    labels = [template + 'PORT-A2-01', template + 'PORT-A2-02',
              'Ticket: PORT-A2-01 settlement receipts', template + 'PORT-A2-02']
    snap = snapshot([event(str(i), t, day='2030-01-09' if i == 2 else DAY) for i, t in enumerate(tids)],
                    tasks=[task(t, label, parent_task_id=tids[0] if i == 3 else None)
                           for i, (t, label) in enumerate(zip(tids, labels))])
    result = run(snap)
    works = {w['name']: w for w in result['work_items']}
    assert set(works) == {'工单 PORT-A2-01', '工单 PORT-A2-02'}
    assert works['工单 PORT-A2-01']['events_count'] == 3
    filtered = run(snap, start_date='2030-01-09')
    assert filtered['work_items'][0]['work_id'] == works['工单 PORT-A2-01']['work_id']
    merged = run(snap, overrides=[dict(op='merge_work', source_work_id=works['工单 PORT-A2-02']['work_id'],
                                      target_work_id=works['工单 PORT-A2-01']['work_id'])])
    assert len(merged['work_items']) == 1
    assert merged['event_finance'] == result['event_finance'] and merged['totals'] == result['totals']


@pytest.mark.parametrize('title', [
    '工单 PORT-A2-01 与 PORT-A2-02', '参考工单 PORT-A2-01', '工单 #07', '工单 PORT-07',
    '工单 PORT-A2-01 与工单 #03', '工单号：07',
])
def test_uncertain_orders_do_not_enter_similarity_clusters(run, title):
    tids = ['codex:first', 'claude:second']
    snap = snapshot([event(str(i), t) for i, t in enumerate(tids)],
                    tasks=[task(t, title + ' 延期申请材料交接清单') for t in tids])
    result = run(snap)
    assert [w['work_id'] for w in result['work_items']] == [PENDING]


def test_shared_workspace_cannot_group_unrelated_titles(run):
    tasks = [task(t, label, workspace_path='/sample/harbour/container/shipping', project_name='port expansion')
             for t, label in [('codex:first', '报表'), ('claude:second', '调研')]]
    result = run(snapshot([event(str(i), t['task_id']) for i, t in enumerate(tasks)], tasks=tasks))
    assert [w['work_id'] for w in result['work_items']] == [PENDING]


def test_order_change_and_quick_return_preserve_overrides_and_heartbeat(run):
    a, b = '工单 PORT-A2-01', '工单 PORT-A2-02'
    snap = sequence([a, b, a, '继续\n工单 PORT-A2-02', '<heartbeat>', 'continue'])
    snap['tasks_by_id'][ROOT]['title'] = a
    result = run(snap)
    assert [(s['evidence']['matched_anchor'], s['event_ids']) for s in result['segments']] == [
        ('ticket:PORT-A2-01', ['e0']), ('ticket:PORT-A2-02', ['e1']),
        ('ticket:PORT-A2-01', ['e2', 'e3']), ('heartbeat:turn', ['e4']), ('ticket:PORT-A2-01', ['e5'])]
    pinned = run(snap, pin_rules=[dict(keyword='PORT-A2-01', target_work_id='manual')])
    assert {w['work_id'] for w in pinned['work_items']} == {'manual', HEARTBEAT}


@pytest.mark.parametrize('left,right', [
    ({'project_name': '南港'}, {'project_name': '北湾'}),
    ({'workspace_path': '/mnt/west'}, {'workspace_path': '/mnt/east'}),
    ({'project_name': '建造', 'workspace_path': '/mnt/x'},
     {'project_name': '建造', 'workspace_path': '/mnt/y'}),
    ({'project_name': '计划一组'}, {}),
])
def test_scoped_order_and_unregistered_topics_do_not_cross_projects(run, left, right):
    ids = ['codex:port', 'claude:quay']
    for title in ['工单 OPS-B3-011 竣工', '竣工资料同一版式移交清单']:
        snap = snapshot([event(str(i), tid) for i, tid in enumerate(ids)],
                        tasks=[task(t, title, **meta) for t, meta in zip(ids, [left, right])])
        for use_turn in (False, True):
            if use_turn:
                snap['unified_turns'] = {t: [turn(title, 0)] for t in ids}
            out = run(snap)
            assert all(w['work_id'] == PENDING or len(w['segments']) == 1 for w in out['work_items'])


@pytest.mark.parametrize('left,right', [
    ('新安园区', '平山基地'), ('兴达新材', '远翔实业'),
])
def test_generic_suffix_with_different_subjects_is_not_corroboration(run, left, right):
    tail = '运输合同补差凭证整理归档及年度汇总'
    ids = ['codex:first', 'claude:second']
    snap = snapshot([event(str(i), t) for i, t in enumerate(ids)],
                    tasks=[task(t, prefix + tail) for t, prefix in zip(ids, [left, right])])
    assert [w['work_id'] for w in run(snap)['work_items']] == [PENDING]


def test_named_sites_scope_order_without_workspace_metadata(run):
    ids = ['codex:first', 'claude:second']
    snap = snapshot([event(str(i), t) for i, t in enumerate(ids)],
                    tasks=[task(t, prefix + ' 工单 OPS-B3-011') for t, prefix in zip(ids, ['新安园区', '平山基地'])])
    assert len(run(snap)['work_items']) == 2


def test_order_extensions_stay_complete_and_followups_ignore_subject_changes(run):
    titles = ['工单 OPS-B3-011.21 核算', '工单 OPS-B3-011.22', '工单 OPS-B3-011/21',
              '工单 OPS-B3-011', 'Ticket OPS-B3-011.21 closure']
    tasks = [task('codex:' + str(i), title, project_name='迭代',
                  workspace_path='D:/Ship/' if i else r'd:\ship') for i, title in enumerate(titles)]
    snap = snapshot([event(str(i), t['task_id'], day=DAY if i < 4 else '2030-01-09')
                     for i, t in enumerate(tasks)], tasks=tasks)
    items = run(snap)['work_items']
    assert sorted(w['events_count'] for w in items) == [1, 1, 1, 2]
    assert next(w['name'] for w in items if w['events_count'] == 2).endswith('OPS-B3-011.21')


@pytest.mark.parametrize('suffix', ['.2-z', ':ab', '+v3', '~4', '.ABC12345678901234567890'])
def test_unsupported_order_extension_never_becomes_base_order(suffix):
    assert engine._order_hint('工单 OPS-B3-011' + suffix) == ''


@pytest.mark.parametrize('in_turn', [False, True])
@pytest.mark.parametrize('label', ['项目：', 'Project: ', '项目名称='])
def test_order_scope_precedes_generic_class_for_title_and_heading(run, in_turn, label):
    titles = ['工单 QA-Z8-102 单元测试 ' + label + '东林',
              label + '北台 工单 QA-Z8-102 单元测试',
              label + '东林 工单 QA-Z8-103 单元测试',
              label + '东林 Ticket QA-Z8-102 documentation']
    tasks = [task('codex:' + str(i), '?' if in_turn else title, workspace_path='/demo/src')
             for i, title in enumerate(titles)]
    turns = {t['task_id']: [turn(title, 0, ['/demo/src'])] for t, title in zip(tasks, titles)} if in_turn else {}
    snap = snapshot([event(str(i), t['task_id']) for i, t in enumerate(tasks)], tasks=tasks, turns=turns)
    out = run(snap)
    work = {s['first_event_id']: s['work_id'] for s in out['segments']}
    assert all(w.startswith('ticket:') for w in work.values())
    assert len(set(work.values())) == 3 and work['0'] == work['3']


@pytest.mark.parametrize('title', ['工单 QA-Z8-102 和 #13', '＃ 12 / 工单 QA-Z8-102',
                                   '工单 QA-Z8-102 项目：A 项目：B', '工单 QA-Z8-102 与 QA-Z8-103'])
def test_conflicts_do_not_fall_back_to_category_or_similarity(run, title):
    tids = ['codex:x', 'claude:y']
    snap = snapshot([event(str(i), t) for i, t in enumerate(tids)],
                    tasks=[task(t, title + ' 单元测试', workspace_path='/module/src') for t in tids],
                    turns={t: [turn('refactor', 0)] for t in tids})
    assert [w['work_id'] for w in run(snap)['work_items']] == [PENDING]
    pinned = run(snap, pin_rules=[dict(keyword='QA-Z8-102', target_work_id='curated')])
    assert [w['work_id'] for w in pinned['work_items']] == ['curated']


def test_project_metadata_conflict_and_scoped_category_stay_pending(run):
    tids = ['codex:x', 'claude:y', 'hanako:z']
    snap = snapshot([event(str(i), t) for i, t in enumerate(tids)],
                    tasks=[task(t, '单元测试', project_name=p) for t, p in zip(tids, ('甲', '乙', '丙'))],
                    turns={tids[2]: [turn('工单 QA-Z8-102 项目：丁', 0)]})
    result = run(snap)
    assert [w['work_id'] for w in result['work_items']] == [PENDING]
    assert {s['evidence']['matched_anchor'] for s in result['segments']} == {'category:' + A, 'ambiguous order'}


def test_ticket_continuation_preserves_order_and_ignores_quoted_lines(run):
    snap = sequence(['项目：东林 工单 QA-Z8-102', '单元测试', '核验\n项目：北台 工单 QA-Z8-112'])
    snap['unified_turns'][ROOT][1]['paths'] = ['/shared/src']
    result = run(snap)
    assert [w['name'] for w in result['work_items']] == ['东林 · 工单 QA-Z8-102']


def test_consistent_structured_project_and_label_match_and_custom_catalog_survives(tmp_path, run):
    tasks = [task('codex:first', '工单 QA-Z8-102', project_name='东林'),
             task('codex:second', '项目：东林 工单 QA-Z8-102'),
             task('codex:other', '维护设备', project_name='东林')]
    (tmp_path / 'work_catalog.yaml').write_text(
        'work_items:\n  - work_id: local\n    content_patterns: [维护设备]\n', encoding='utf-8')
    result = run(snapshot([event(str(i), t['task_id']) for i, t in enumerate(tasks)], tasks=tasks))
    assert {w['name']: w['events_count'] for w in result['work_items']} == {'东林 · 工单 QA-Z8-102': 2, 'local': 1}


def test_unset_project_placeholder_and_first_heading_conflict(run):
    tasks = [task('codex:first', '工单 QA-Z8-102 项目：东林', project_name='未归类工作区'),
             task('codex:other', '工单 QA-Z8-102', project_name='东林')]
    snap = snapshot([event(str(i), t['task_id']) for i, t in enumerate(tasks)], tasks=tasks,
                    turns={tasks[1]['task_id']: [turn('工单 QA-Z8-103 单元测试', 0)]})
    out = run(snap)
    assert {w['work_id'] for w in out['work_items'] if not w['work_id'].startswith('ticket:')} == {PENDING}
    assert {w['name'] for w in out['work_items']} == {'东林 · 工单 QA-Z8-102', 'Unclassified'}
