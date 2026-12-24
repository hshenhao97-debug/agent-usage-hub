"""Detached service acceptance: real WAL, real engine, HTTP dependencies, reproducible interleavings."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event, Lock
from time import perf_counter

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from backend.db import SCHEMA_SQL
from backend.work_ledger import ConservationError, WorkLedgerService, create_work_ledger_router
from backend.work_ledger import schema, service as impl

API = '/api/v1/work-ledger'
ROOT = 'codex:demo'
WORK = 'engineering'
DAY = (datetime.now(timezone.utc).date() - timedelta(days=3)).isoformat()
NEXT = (datetime.fromisoformat(DAY).date() + timedelta(days=1)).isoformat()
SECRETS = ['sk-'+'f'*20, 'ghp_'+'g'*20, 'Bearer '+'b'*16, 'AIza'+'x'*20, 'password="sample value"', 'aB12' * 14 + '==']


def at(i):
    return f'{DAY if i < 2 else NEXT}T00:0{i}:00Z'


@pytest.fixture
def files(tmp_path):
    with closing(sqlite3.connect(tmp_path/'usage_hub.sqlite')) as c:
        c.executescript(SCHEMA_SQL)
        c.execute('INSERT INTO tasks(task_id,agent_id,title,started_at,last_active_at) VALUES(?,?,?,?,?)',
                  (ROOT, 'codex', 'Example session', at(0), at(3)))
        for i in range(4):
            c.execute('''INSERT INTO usage_events(event_id,task_id,agent_id,account_id,model_raw,model_canonical,
                      occurred_at,local_date,local_hour,total_tokens,cost_usd,cost_source,duration_ms)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''', (f'e{i}', ROOT, 'codex', 'api', 'sample', 'sample',
                          at(i), at(i)[:10], 0, 10, .000009, 'default_fallback' if i < 2 else 'rate_card', 500))
        c.commit()
    (tmp_path/'work_catalog.yaml').write_text('work_items:\n  - work_id: engineering\n    name: Engineering\n    sector: Core\n    content_patterns: [refactor]\n', encoding='utf-8')
    source = tmp_path/'logs'/'sessions'/'sample.jsonl'
    source.parent.mkdir(parents=True)
    source.write_text('\n'.join(map(json.dumps, [dict(type='session_meta', payload=dict(id='demo')),
        dict(type='response_item', timestamp=at(0), payload=dict(role='user', content='refactor prism '+ ' '.join(SECRETS)+' end '+'x '*200))]))+'\n', encoding='utf-8')
    return tmp_path


def service(path, **kw):
    return WorkLedgerService(path, sources={'codex': path/'logs'}, **kw)


@contextmanager
def http(svc):
    def auth(req: Request):
        if req.headers.get('x-test-auth') != 'allowed':
            raise HTTPException(401)

    def csrf(req: Request):
        if req.headers.get('sec-fetch-site') == 'cross-site':
            raise HTTPException(403)

    app = FastAPI()
    app.include_router(create_work_ledger_router(svc, auth, csrf))
    with TestClient(app, headers={'x-test-auth':'allowed'}) as client:
        yield client


@pytest.fixture
def hub(files):
    with closing(service(files)) as svc, http(svc) as client:
        yield svc, client


def post(client, action, p, rev, key=None):
    return client.post(API+'/overrides', json=dict(action=action, payload=p, expected_revision=rev, idempotency_key=key or f'k{rev}'))


def undo(client, oid, rev, key=None):
    return client.post(f'{API}/overrides/{oid}/undo', json=dict(expected_revision=rev, idempotency_key=key or f'u{rev}'))


def assert_balanced(data, count=4):
    t = data['totals']
    assert t['conservation_diff_micro'] == 0 and t['conservation_ok'] is True
    assert t['event_count'] == count and t['total_tokens'] == 10 * count
    assert t['api_cash_usd'] == .000009 * count and t['equiv_api_usd'] == t['api_cash_usd']
    assert sum(i['requests'] for i in data['items']) == count


def test_schema_first_publication_filtering_and_hot_http(hub, monkeypatch):
    svc, client = hub
    with schema.transaction(svc.path) as c:
        assert c.execute('SELECT active_run_id FROM ledger_meta').fetchone()[0] is None
        assert all(c.execute('PRAGMA '+name).fetchone()[0] == value for name,value in
                   [('journal_mode','wal'),('synchronous',1),('busy_timeout',5000),('foreign_keys',1)])
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {'ledger_meta','ledger_runs','ledger_work_items','ledger_segments','ledger_source_cache','work_overrides','work_pin_rules'} <= tables
    before = client.get(API).json()
    assert_balanced(before)
    assert before['totals']['fallback_tokens'] == 20 and before['totals']['fallback_est_usd'] == .000018
    assert before['items'][0]['sector'] == 'Core' and before['sectors'][0]['work_count'] == 1
    after = client.post(API+'/refresh', json={'full':False}).json()
    assert after['run_id'] != before['run_id'] and after['revision'] == 0
    monkeypatch.setattr(impl, 'load_raw_snapshot', lambda *a, **k: pytest.fail('hot read touched sources'))
    for params in ({}, dict(start_date=DAY, end_date=DAY, sector='Core', search='ngine', month=DAY[:7])):
        def get():
            res = client.get(API, params=params)
            assert res.status_code == 200
            return res.json()
        data = get()
        assert_balanced(data, 2 if params else 4)
        assert data['run_id'] == after['run_id'] and data['months'][0]['total_tokens'] >= 20
        start = perf_counter()
        get()
        assert perf_counter()-start < .030
    detail = client.get(API+'/items/'+WORK, params={'start_date':NEXT,'end_date':NEXT}).json()
    assert detail['item']['requests'] == detail['segments'][0]['event_count'] == 2
    assert detail['segments'][0]['start_at'] == at(2) and detail['item']['fallback_tokens'] == 0
    assert detail['segments'][0]['first_event_id'] == 'e0'
    assert client.get(API, params={'sector':'other'}).json()['items'] == []
    assert client.get(API, params={'month':'invalid'}).status_code == 422


def test_recovery_and_persistent_private_cache(files, monkeypatch):
    with closing(service(files)) as first:
        rid = first.refresh()['run_id']
        with pytest.raises(RuntimeError, match='writer'):
            service(files)
        with schema.transaction(first.path, write=True) as c:
            c.execute("INSERT INTO ledger_runs(run_id,status) VALUES('unfinished','building')")
            saved = c.execute('SELECT state_json FROM ledger_source_cache').fetchone()[0]
            assert '[REDACTED]' in saved and not any(s in saved for s in SECRETS)
    with closing(service(files)) as restored:
        assert restored.get_ledger()['run_id'] == rid
        with schema.transaction(restored.path) as c:
            assert c.execute("SELECT status FROM ledger_runs WHERE run_id='unfinished'").fetchone()[0] == 'aborted'
        original = Path.open
        def guarded(path, *args, **kwargs):
            if path.suffix == '.jsonl':
                pytest.fail('unchanged transcript was reopened')
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'open', guarded)
        assert restored.refresh()['run_id'] != rid
        assert_balanced(restored.get_ledger())


def test_privacy_read_and_write_guards(hub):
    svc, client = hub
    for resource in ('','/overrides','/items/engineering?include_evidence=true'):
        assert client.get(API+resource, headers={'x-test-auth':'no'}).status_code == 401
    for resource in ('/refresh','/overrides','/overrides/target/undo'):
        assert client.post(API+resource, headers={'x-test-auth':'no'}, json={}).status_code == 401
        assert client.post(API+resource, headers={'sec-fetch-site':'cross-site'}, json={}).status_code == 403
    text = client.get(API).text
    assert 'evidence_snippet' not in text and 'evidence_locator' not in text
    assert client.get(API+'/items/'+WORK+'?include_evidence=true').status_code == 403
    for param, hdrs in (('', {}), ('?include_evidence=false', {}), ('?include_evidence=true', {'X-Work-Ledger-Evidence': '1'})):
        seg = client.get(API+'/items/'+WORK+param, headers=hdrs).json()['segments'][0]
        if param.endswith('true'):
            assert seg['evidence_locator']['locator'].endswith(':L2')
            assert seg['evidence_snippet'].count('[REDACTED]') == len(SECRETS)
            assert len(seg['evidence_snippet']) <= 240 and not any(s in seg['evidence_snippet'] for s in SECRETS)
        else:
            assert seg['evidence_snippet'] is None and seg['evidence_locator'] is None
    with schema.transaction(svc.path) as c:
        stored = c.execute('SELECT evidence_snippet_redacted FROM ledger_segments').fetchone()[0]
        assert not any(s in stored for s in SECRETS) and len(stored) <= 240


def test_idempotent_split_reassign_merge_rename_and_undo(hub):
    svc, client = hub
    p = dict(root_task_id=ROOT, split_at=at(2), after_work_id='later')
    assert post(client,'split_session',p,4).status_code == 409
    r = post(client,'split_session',p,0).json()
    assert post(client,'split_session',dict(reversed(list(p.items()))),0).json() == r
    assert post(client,'split_session',dict(p, after_work_id='other'),0).status_code == 409
    earlier = post(client,'split_session',dict(p, split_at=at(1), after_work_id='middle'),1).json()
    def state():
        data = svc.get_ledger()
        assert_balanced(data)
        return {i['work_id']: i['requests'] for i in data['items']}
    assert state() == {WORK:1, 'middle':1, 'later':2}
    seg = client.get(API+'/items/later').json()['segments'][0]
    moved = post(client,'reassign_segment',dict(segment_id=seg['segment_id'],root_task_id=ROOT,
                    first_event_id=seg['first_event_id'],target_title='New item',target_sector='Review'),2).json()
    new = svc.get_ledger(sector='Review')['items'][0]
    assert new['title'] == 'New item' and new['requests'] == 2
    assert post(client,'rename_work',dict(work_id=new['work_id'],new_name='Renamed'),3).status_code == 200
    assert svc.get_work_item_detail(new['work_id'])['item']['title'] == 'Renamed'
    merged = post(client,'merge_work',dict(source_work_id=new['work_id'],target_work_id=WORK),4).json()
    assert state() == {WORK:3, 'middle':1}
    u = undo(client,merged['override_id'],5).json()
    assert undo(client,merged['override_id'],5).json() == u
    assert undo(client,merged['override_id'],6).status_code == 409
    assert undo(client,'missing',6).status_code == 409
    assert undo(client,moved['override_id'],6).status_code == 200
    assert undo(client,earlier['override_id'],7).status_code == 200
    assert undo(client,r['override_id'],8).status_code == 200
    assert state() == {WORK:4}
    audit = client.get(API+'/overrides').json()
    assert audit['revision'] == len(audit['overrides']) == 9
    assert [o['action'] for o in audit['overrides'][-4:]] == ['undo']*4
    assert audit['overrides'][0]['undone']


def test_database_only_literal_pin_and_reversible_audit(hub, files):
    svc, client = hub
    before = {p.name:p.read_bytes() for p in files.glob('*.yaml')}
    p = dict(work_id='prism', title='Pinned', sector='Projects', pattern='prism')
    pin = post(client,'pin_rule',p,0).json()
    data = svc.get_ledger()
    assert_balanced(data)
    assert [(i['work_id'],i['sector'],i['title']) for i in data['items']] == [('prism','Projects','Pinned')]
    reverse = undo(client,pin['override_id'],1).json()
    assert svc.get_ledger()['items'][0]['work_id'] == WORK
    with schema.transaction(svc.path) as c:
        assert tuple(c.execute('SELECT work_id,pattern,active FROM work_pin_rules').fetchone()) == ('prism','prism',0)
        assert c.execute('SELECT count(*) FROM work_overrides').fetchone()[0] == 2
    assert undo(client,reverse['override_id'],2).status_code == 200
    assert svc.get_ledger()['items'][0]['work_id'] == 'prism'
    assert {p.name:p.read_bytes() for p in files.glob('*.yaml')} == before
    assert_balanced(svc.get_ledger())


def test_refresh_races_with_committed_http_override(files, monkeypatch):
    notices = []
    with closing(service(files, on_published=lambda *args: notices.append(args))) as svc, http(svc) as client:
        before = svc.get_ledger()
        entered, release, accepted = Event(), Event(), Event()
        original, request = impl.run_work_ledger, svc._request
        calls = []
        def pause(*args, **kw):
            calls.append(len(kw['overrides']))
            if len(calls) == 1:
                entered.set()
                assert release.wait(5)
            return original(*args, **kw)
        def observe(full=False):
            f = request(full)
            if svc.list_overrides()['revision'] == 1:
                accepted.set()
            return f
        monkeypatch.setattr(impl,'run_work_ledger',pause)
        monkeypatch.setattr(svc,'_request',observe)
        with ThreadPoolExecutor(2) as pool:
            background = pool.submit(svc.refresh)
            assert entered.wait(5)
            try:
                correction = pool.submit(post, client, 'rename_work', dict(work_id=WORK,title='Revised'),0)
                assert accepted.wait(5), 'correction could not commit while engine was computing'
                old = svc.get_ledger()
                assert old['run_id'] == before['run_id'] and old['revision'] == 0 and old['stale'] and old['refreshing']
            finally:
                release.set()
            assert correction.result(5).status_code == 200 and background.result(5)['revision'] == 1
        data = svc.get_ledger()
        assert calls == [0,1] and data['items'][0]['title'] == 'Revised'
        assert notices == [(before['run_id'],0),(data['run_id'],1)]
        assert_balanced(data)
        with schema.transaction(svc.path) as c:
            assert c.execute("SELECT count(*) FROM ledger_runs WHERE status='aborted'").fetchone()[0] == 1


def test_overlapping_refresh_requests_share_one_writer(hub, monkeypatch):
    svc, _ = hub
    original, barrier = impl.run_work_ledger, Barrier(5)
    requests, lock = [], Lock()
    def pause(*a, **kw):
        barrier.wait(5)
        return original(*a, **kw)
    monkeypatch.setattr(impl, 'run_work_ledger', pause)
    def refresh():
        f = svc._request()
        with lock:
            requests.append(f)
        barrier.wait(5)
        return f.result(5)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: refresh(), range(4)))
    assert len(set(requests)) == len({r['run_id'] for r in results}) == 1


@pytest.mark.parametrize('corruption',[{'all_conserved':False},{'cash_diff_micro':1}])
def test_failed_conservation_never_switches_active_run(hub, monkeypatch, corruption):
    svc, _ = hub
    rid = svc.refresh()['run_id']
    original = impl.run_work_ledger
    def corrupt(*a, **kw):
        out = original(*a, **kw)
        out['conservation'].update(corruption)
        return out
    monkeypatch.setattr(impl, 'run_work_ledger', corrupt)
    with pytest.raises(ConservationError):
        svc.refresh()
    assert svc.get_ledger()['run_id'] == rid
    with schema.transaction(svc.path) as c:
        assert c.execute("SELECT error_message FROM ledger_runs WHERE status='failed'").fetchone()[0] == 'ConservationError'


def test_failed_correction_recovered_once_after_restart(files, monkeypatch):
    published = Event()
    with closing(service(files)) as svc:
        old = svc.refresh()['run_id']
        with monkeypatch.context() as patch:
            def fail(*a, **kw):
                raise ConservationError('injected failure before publication')
            patch.setattr(impl, 'run_work_ledger', fail)
            with pytest.raises(ConservationError):
                svc.apply_override('rename_work', {'work_id':WORK,'title':'Recovered'}, 0, 'retry')
        assert svc.get_ledger()['run_id'] == old
    with closing(service(files, on_published=lambda *_: published.set())) as svc:
        assert published.wait(5)
        active = svc.get_ledger()
        assert active['revision'] == 1 and active['items'][0]['title'] == 'Recovered'
        result = svc.apply_override('rename_work', {'work_id':WORK,'title':'Recovered'}, 0, 'retry')
        assert result['revision'] == len(svc.list_overrides()['overrides']) == 1
        assert svc.get_ledger()['run_id'] == active['run_id']
    with pytest.raises(RuntimeError, match='closed'):
        svc.apply_override('rename_work', {'work_id':WORK,'title':'Late'}, 1, 'late')


def test_conflicting_anchor_does_not_append_or_advance(hub):
    svc, client = hub
    seg = svc.get_work_item_detail(WORK)['segments'][0]
    p = dict(segment_id=seg['segment_id'], root_task_id=ROOT, first_event_id='other', target_work_id='new')
    assert post(client, 'reassign_segment', p, 0).status_code == 422
    assert svc.list_overrides() == {'revision':0, 'overrides':[]}
    p['first_event_id'] = seg['first_event_id']
    assert post(client, 'reassign_segment', p, 0).status_code == 200
    assert svc.get_ledger()['items'][0]['work_id'] == 'new'


def test_host_auth_dependencies_with_work_ledger_routes(files, hub, monkeypatch):
    from backend.app import create_app
    from backend.work_ledger import extractors
    # The host's own routes precede the test router. Its lazy service must
    # never discover desktop transcripts, even with collectors disabled.
    monkeypatch.setattr(extractors, 'discover_sources', lambda: {})
    svc, _ = hub
    root = files/'test-host'
    root.mkdir()
    (root/'config.yaml').write_text('server:\n  access_token: synthetic-value\n', encoding='utf-8')
    app = create_app(root, enable_collectors=False)
    route = next(r for r in app.routes if getattr(r,'path',None) == '/api/v1/bundles' and 'POST' in r.methods)
    auth, csrf = (dep.dependency for dep in route.dependencies)
    # Model the production mounting point: API routes must precede the host's SPA catch-all.
    spa = next(r for r in app.routes if getattr(r, 'path', None) == '/{full_path:path}')
    app.router.routes.remove(spa)
    app.include_router(create_work_ledger_router(svc, auth, csrf))
    app.router.routes.append(spa)
    with TestClient(app) as client:
        assert client.get(API+'/items/'+WORK+'?include_evidence=true').status_code == 401
        client.headers['Authorization'] = 'Bearer synthetic-value'
        assert client.get(API).status_code == 200
        assert client.post(API+'/refresh', headers={'Origin':'https://foreign.example'}, json={}).status_code == 403
        assert client.post(API+'/refresh', json={}).status_code == 200
        with schema.transaction(app.state.get_work_ledger().path) as c:
            assert c.execute('SELECT count(*) FROM ledger_source_cache').fetchone()[0] == 0


def test_fee_only_day_is_materialized_without_reallocating(files):
    with closing(sqlite3.connect(files/'usage_hub.sqlite')) as c:
        c.execute('INSERT INTO accounts(account_id,platform,display_name,plan_type,config_json) VALUES(?,?,?,?,?)',
                  ('idle','example','Example','subscription', json.dumps(dict(billing_periods=[dict(start=DAY,end=NEXT,total_net=.000020)]))))
        c.commit()
    with (files/'work_catalog.yaml').open('a', encoding='utf-8') as f:
        f.write(f'off_ledger_subscriptions:\n  - account_id: external\n    billing_periods:\n      - {{start: "{DAY}", end: "{NEXT}", total_net: 0.000006}}\n')
    with closing(service(files)) as svc:
        for lo, hi, gap, off in [(None,None,20,6),(DAY,DAY,10,3),(NEXT,NEXT,10,3)]:
            data = svc.get_ledger(lo,hi)
            t = data['totals']
            assert t['unlogged_sub_gap_usd'] == gap/1e6 and t['off_ledger_sub_usd'] == off/1e6
            assert t['all_cash_usd'] == (gap+off+9*t['event_count'])/1e6
            assert_balanced(data, 4 if lo is None else 2)
