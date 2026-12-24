"""Single-publisher WorkLedger. Readers pin one WAL snapshot for an entire response."""
from __future__ import annotations

import calendar
import hashlib
import json
import logging
import re
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache, wraps
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..billing import daily_subscription_fixed_micro, micro_to_usd
from ..fuzzy_search import compile_query, match_compiled_doc, prepare_doc
from . import schema
from .catalog import PENDING, hub_dir, load_catalog, read_yaml
from .engine import (ConservationError, IDLE_MS, _account_cfg, _configured_starts,
                     is_subscription_account, load_raw_snapshot, run_work_ledger)
from .extractors import timestamp


class RevisionConflictError(ValueError):
    def __init__(self, current_revision, expected_revision):
        self.current_revision, self.expected_revision = current_revision, expected_revision
        super().__init__('override revision conflict')


class IdempotencyConflictError(ValueError):
    pass


class UndoConflictError(ValueError):
    pass


class InvalidRequest(ValueError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


_CREDENTIAL = re.compile(
    r'''(?:["']?(?:password|passwd|pwd|密码|api[_-]?key|access[_-]?token|secret)["']?\s*[:=]\s*(?:"[^"\n]*(?:"|$)|'[^'\n]*(?:'|$)|[^\s,;}]+))'''
    r'|\bBearer[ \t]+[\w.~+/=:-]+|\b(?:sk-|ghp_|AIza)[A-Za-z0-9._+/=-]+'
    r'|(?<![\w/+\-])[A-Za-z0-9_+/\-]{40,}={0,2}', re.I)


def _redact(value):
    return _CREDENTIAL.sub('[REDACTED]', value)


def _safe_tree(obj):
    if isinstance(obj, str):
        return _redact(obj)
    if isinstance(obj, dict):
        return {k: _safe_tree(v) for k, v in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [_safe_tree(v) for v in obj]
    return obj


def _clean_cache(state):
    # Preserve opaque session IDs, call/receipt IDs and content digests exactly for replay.
    # Only compact turn evidence and cwd contain source prose, including the torn-line cursor.
    state = dict(state)
    for k in ('cwd', 'turns'):
        if k in state:
            state[k] = _safe_tree(state[k])
    if tail := state.get('tail'):
        cursor = dict(tail['cursor'])
        cursor['cwd'] = _redact(cursor['cwd'])
        state['tail'] = dict(tail, cursor=cursor, last_turn=_safe_tree(tail['last_turn']))
    return state


class _SourceCache(dict):
    """Extractor uses filenames in memory. Only a digest of each path is persisted."""
    def __init__(self, persisted):
        super().__init__()
        self.persisted = persisted

    def get(self, path, default=None):
        if path not in self:
            saved = self.persisted.get(_hash(path))
            if saved is not None:
                self[path] = json.loads(saved)
        return super().get(path, default)


def _live(rows):
    disabled = set()
    for r in reversed(rows):
        if r['override_id'] not in disabled and r['action'] == 'undo':
            disabled.add(r['target_override_id'])
    return disabled


_FIELDS = {
    'reassign_segment': ('segment_id root_task_id first_event_id target_work_id target_title target_sector', ''),
    'split_session': ('root_task_id split_at after_work_id before_work_id', 'root_task_id split_at'),
    'merge_work': ('source_work_id target_work_id target_title target_sector', 'source_work_id target_work_id'),
    'rename_work': ('work_id title new_title new_name name sector', 'work_id'),
    'pin_rule': ('work_id title sector pattern', 'work_id pattern'),
    'undo': ('target_override_id', 'target_override_id'),
}


def _operation(action, p, rid):
    if action not in _FIELDS or not isinstance(p, dict):
        raise InvalidRequest('unknown action or invalid payload')
    allowed, required = _FIELDS[action]
    if (p.keys() - set(allowed.split()) or any(not isinstance(v, str) or len(v) > 512 for v in p.values() if v is not None)
            or any(not (p.get(k) or '').strip() for k in required.split())):
        raise InvalidRequest('invalid override fields')
    r = {k: v.strip() for k, v in p.items() if v and v.strip()}
    for k in ('title', 'new_title', 'target_title', 'name', 'new_name', 'sector', 'target_sector', 'pattern'):
        if k in r and r[k] != _redact(r[k]):
            raise InvalidRequest('sensitive text is not a rule or label')
    if action == 'reassign_segment':
        if all(r.get(k) for k in ('segment_id', 'root_task_id', 'first_event_id')) and r['segment_id'] != 'seg:' + _hash([r['root_task_id'], r['first_event_id']]):
            raise InvalidRequest('segment anchors disagree')
        if not r.get('segment_id') and not (r.get('root_task_id') and r.get('first_event_id')):
            raise InvalidRequest('missing segment anchor')
        if not r.get('target_work_id'):
            if not r.get('target_title'):
                raise InvalidRequest('missing target')
            r['target_work_id'] = 'work:' + rid
    if action == 'split_session':
        if timestamp(r['split_at']) is None:
            raise InvalidRequest('invalid split_at')
        r['split_at_utc'] = r['split_at']
    if action == 'rename_work':
        r['new_name'] = r.get('new_name') or r.get('new_title') or r.get('title') or r.get('name')
        if not r['new_name']:
            raise InvalidRequest('missing title')
    if action == 'pin_rule':
        # The UI accepts a path fragment or keyword (not trusted executable regex).
        r.update(keyword=re.escape(r['pattern']), target_work_id=r['work_id'], target_name=r.get('title'))
    elif r.get('target_title'):
        r['target_name'] = r['target_title']
    return dict(r, op=action, override_id=rid)


_SUM = ('event_count', 'total_tokens', 'api_cash_micro', 'sub_cash_alloc_micro', 'equiv_api_micro',
        'fallback_tokens', 'fallback_cost_micro')
_CASH = ('api_cash', 'sub_cash_alloc', 'total_cash', 'equiv_api')


def _empty():
    return dict.fromkeys(_SUM, 0) | dict(spans=[], start_at=None, end_at=None)


def _spans(periods):
    merged = []
    for a, b in sorted(periods):
        if merged and a <= merged[-1][1] + IDLE_MS:
            merged[-1][1] = max(b, merged[-1][1])
        else:
            merged.append([a, b])
    return merged


def _combine(rows):
    result = _empty()
    for r in rows:
        for k in _SUM:
            result[k] += r[k]
        result['spans'].extend(r['spans'])
        for k, choose in [('start_at', min), ('end_at', max)]:
            if r[k]:
                result[k] = choose(result[k], r[k], key=timestamp) if result[k] else r[k]
    result['spans'] = _spans(result['spans'])
    return result


def _measures(m):
    return {k: m[k] for k in ('total_tokens', 'api_cash_micro', 'sub_cash_alloc_micro', 'equiv_api_micro')} | dict(
        active_duration_ms=sum(b-a for a, b in m['spans']), total_cash_micro=m['api_cash_micro'] + m['sub_cash_alloc_micro'])


def _item(wid, title, sector, m, agents, segments, bridges):
    return dict(work_id=wid, title=title, sector=sector, agents_json=_json(sorted(agents)),
                segment_count=len(segments), bridge_count=len(bridges), requests=m['event_count'],
                first_active_at=m['start_at'], last_active_at=m['end_at'], is_unclassified=wid == PENDING,
                fallback_tokens=m['fallback_tokens'], fallback_cost_micro=m['fallback_cost_micro'],
                fallback_share_pct=100*m['fallback_cost_micro']/m['equiv_api_micro'] if m['equiv_api_micro'] else 0,
                **_measures(m))


def _public(row, *, item=False):
    d = dict(row)
    d.pop('run_id', None)
    for k in (*_CASH, *(('fallback_cost',) if item else ())):
        d[k + '_usd'] = micro_to_usd(d.pop(k + '_micro'))
    if item:
        d['agents'] = json.loads(d.pop('agents_json'))
        d['is_unclassified'] = bool(d['is_unclassified'])
    return d


def _totals(m, gap, off):
    cash = m['api_cash_micro'] + m['sub_cash_alloc_micro'] + gap
    return dict(event_count=m['event_count'], total_tokens=m['total_tokens'], api_cash_usd=micro_to_usd(m['api_cash_micro']),
                sub_cash_alloc_usd=micro_to_usd(m['sub_cash_alloc_micro']), unlogged_sub_gap_usd=micro_to_usd(gap),
                total_configured_cash_usd=micro_to_usd(cash), off_ledger_sub_usd=micro_to_usd(off), all_cash_usd=micro_to_usd(cash+off),
                equiv_api_usd=micro_to_usd(m['equiv_api_micro']), fallback_est_usd=micro_to_usd(m['fallback_cost_micro']),
                fallback_tokens=m['fallback_tokens'], conservation_diff_micro=0, conservation_ok=True,
                active_duration_ms=sum(b-a for a, b in m['spans']))


def _group(days, fees, labels):
    """Aggregate only materialized day fragments. Merge time intervals across parallel tasks."""
    works, months, fee_months = defaultdict(list), defaultdict(list), defaultdict(lambda: [0, 0])
    for day, wid, sid, agent, bridge, m in days:
        works[wid].append((sid, agent, bridge, m))
        months[day[:7]].append(m)
    for day, gap, off in fees:
        fee_months[day[:7]][0] += gap
        fee_months[day[:7]][1] += off
    items, sector_items, sector_metrics = [], defaultdict(list), defaultdict(list)
    for wid, fragments in works.items():
        title, sector = labels[wid]
        metrics = _combine(f[3] for f in fragments)
        item = _item(wid, title, sector, metrics, {f[1] for f in fragments}, {f[0] for f in fragments},
                     {f[0] for f in fragments if f[2]})
        items.append(item)
        sector_items[sector].append(item)
        sector_metrics[sector].append(metrics)
    sectors, metrics = [], []
    for sector in sorted(sector_items):
        m = _combine(sector_metrics[sector])
        metrics.append(m)
        sectors.append(_public(dict(sector=sector, work_count=len(sector_items[sector]),
                          segment_count=sum(i['segment_count'] for i in sector_items[sector]), **_measures(m))))
    summary = _totals(_combine(metrics), sum(x[0] for x in fee_months.values()), sum(x[1] for x in fee_months.values()))
    monthly = []
    for month in sorted(months.keys() | fee_months.keys()):
        t = _totals(_combine(months[month]), *fee_months[month])
        monthly.append(dict(month=month, **{k: t[k] for k in ('total_tokens', 'api_cash_usd', 'sub_cash_alloc_usd',
                                                            'unlogged_sub_gap_usd', 'equiv_api_usd')}))
    items.sort(key=lambda i: (-i['total_cash_micro'], i['work_id']))
    return items, sectors, summary, monthly


def _fee_days(snap, cat, out, low, high):
    # A weighted subscription is already allocated to event IDs. Only pools without weights
    # and external subscriptions need an independent, calendar-dated fee projection.
    missing = {(p['account_id'], p['month']) for p in out['monthly_pools'] if p['unlogged_sub_gap_micro']}
    earliest = {}
    for e in snap['events']:
        earliest[e['account_id']] = min(earliest.get(e['account_id'], e['local_date']), e['local_date'])
    fees = defaultdict(lambda: [0, 0])
    configs = [(r['account_id'], _account_cfg(r), 0) for r in snap['accounts_by_id'].values()
               if is_subscription_account(r) and any(k[0] == r['account_id'] for k in missing)]
    configs.extend((cfg['account_id'], cfg, 1) for cfg in cat.off_ledger_subscriptions)
    for aid, cfg, external in configs:
        first = date.fromisoformat(earliest[aid]) if aid in earliest else None
        for n in range((high-low).days + 1):
            d = low + timedelta(days=n)
            day = d.isoformat()
            if external or (aid, day[:7]) in missing:
                v = daily_subscription_fixed_micro(cfg, d, high, earliest_event_d=first, fx_cny=snap['fx_cny'], fx_aud=snap['fx_aud'])
                if v:
                    fees[day][external] += v
    return [(d, *pair) for d, pair in fees.items()]


def _project(snap, cat, out, labels, low, high):
    check = out['conservation']
    if check.get('all_conserved') is not True or check.get('cash_diff_micro') != 0:
        raise ConservationError('projection refused: engine did not conserve')
    events = {e['event_id']: e for e in snap['events']}
    segments, days = [], []
    for s in out['segments']:
        sid, wid, tid = s['segment_id'], s['work_id'], s['root_task_id']
        ev = s['evidence']
        agent = ev['platform']
        bridge = bool(s.get('bridge_ref') or tid in out['bridge_graph'])
        daily = defaultdict(_empty)
        for eid in s['event_ids']:
            e, f = events[eid], out['event_finance'][eid]
            m = daily[e['local_date']]
            t = e['occurred_at']
            end = round(timestamp(t)*1000)
            m['spans'].append((end-max(0, int(e.get('duration_ms') or 0)), end))
            m['start_at'], m['end_at'] = m['start_at'] or t, t
            m['event_count'] += 1
            m['total_tokens'] += e['total_tokens']
            for k in ('api_cash_micro', 'sub_cash_alloc_micro'):
                m[k] += f[k]
            m['equiv_api_micro'] += f['equiv_micro']
            if e.get('cost_source') == 'default_fallback':
                m['fallback_tokens'] += e['total_tokens']
                m['fallback_cost_micro'] += f['equiv_micro']
        for day, m in daily.items():
            m['spans'] = _spans(m['spans'])
            days.append((day, wid, sid, agent, bridge, m))
        m = _combine(daily.values())
        anchor = _redact(ev['matched_anchor'])
        segments.append(dict(segment_id=sid, work_id=wid, root_task_id=tid, first_event_id=s['first_event_id'],
            agent_id=agent, title=_redact(snap['tasks_by_id'].get(tid, {}).get('title') or tid)[:240],
            start_at=m['start_at'], end_at=m['end_at'], event_count=m['event_count'], **_measures(m),
            is_bridge_child=bridge, bridge_origin_task_id=s['parent_task_id'] if bridge else None,
            matched_anchor=anchor, matched_rule=anchor.partition(':')[0], evidence_snippet_redacted=_redact(ev['snippet'])[:240],
            evidence_locator_json=_json({'locator': _redact(ev['locator']), 'platform': agent, 'session_id': ev['session_id']}),
            confidence=1.0 if anchor.startswith('manual:') else None))
    fees = _fee_days(snap, cat, out, low, high)
    items, sectors, totals, months = _group(days, fees, labels)
    t = out['totals']
    expected = (t['total_api_cash_micro'], t['total_sub_cash_alloc_micro'], t['total_equiv_micro'], t['unlogged_sub_gap_micro'], t['off_ledger_micro'])
    got = (*(sum(i[k] for i in items) for k in ('api_cash_micro', 'sub_cash_alloc_micro', 'equiv_api_micro')),
           sum(g for _, g, _ in fees), sum(o for _, _, o in fees))
    if got != expected or sum(got[:2]) + got[3] != t['total_configured_cash_micro']:
        raise ConservationError('materialized cash differs from source ledger')
    return items, segments, days, fees, sectors, totals, months


def _range(start, end, month, run):
    try:
        low = date.fromisoformat(run['start_date'] if start in (None, 'all') else start)
        high = date.fromisoformat(run['end_date'] if end in (None, 'all') else end)
        if start not in (None, 'all') and end not in (None, 'all') and low > high:
            raise InvalidRequest('inverted dates')
        if month not in (None, 'all'):
            first = date.fromisoformat(month + '-01')
            low = max(low, first)
            high = min(high, first.replace(day=calendar.monthrange(first.year, first.month)[1]))
    except ValueError as exc:
        raise InvalidRequest('invalid date range') from exc
    return low.isoformat(), high.isoformat()


def _audit(conn, revision):
    rows = list(conn.execute('SELECT * FROM work_overrides WHERE revision<=? ORDER BY revision', (revision,)))
    undone = _live(rows)
    return [dict(override_id=r['override_id'], revision=r['revision'], action=r['action'], payload=json.loads(r['payload_json']),
                 created_at=r['created_at'], undone=r['override_id'] in undone) for r in rows]


def _store(path, table, rows):
    # Staging is invisible to readers. Bound each write transaction so incoming corrections can commit.
    from itertools import islice
    it = iter(rows)
    while batch := list(islice(it, 256)):
        cols = tuple(batch[0])
        sql = f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' for _ in cols)})"
        with schema.transaction(path, write=True) as c:
            c.executemany(sql, (tuple(r[k] for k in cols) for r in batch))


def _admitted(method):
    """Drain admitted HTTP requests before relinquishing the process-wide lease."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        if getattr(self._local, 'admitted', False):
            return method(self, *args, **kwargs)
        with self._lifetime:
            if self._closing:
                raise RuntimeError('WorkLedger service is closed')
            self._users += 1
        self._local.admitted = True
        try:
            return method(self, *args, **kwargs)
        finally:
            self._local.admitted = False
            with self._lifetime:
                self._users -= 1
                self._lifetime.notify_all()
    return wrapped


class WorkLedgerService:
    def __init__(self, data_dir=None, db=None, main_db_path=None, sources=None, on_published=None):
        self.data_dir = hub_dir(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / 'work_ledger.sqlite'
        self.main_db_path = Path(main_db_path or getattr(db, 'db_path', None) or self.data_dir/'usage_hub.sqlite')
        if self.path.resolve() == self.main_db_path.resolve():
            raise ValueError('usage and work ledger databases must be distinct')
        self.db, self.sources, self.on_published = db, sources, on_published
        self._mu = threading.Lock()
        self._lifetime, self._local = threading.Condition(), threading.local()
        self._users, self._closing = 0, False
        self._future, self._full, self._closed = None, False, False
        self._filtered = lru_cache(maxsize=32)(self._filter_snapshot)
        self._search_index = lru_cache(maxsize=4)(self._build_search_index)
        self._resources = ExitStack()
        try:
            self._resources.enter_context(schema.writer_lease(self.path))
            self._keeper = schema.initialize(self.path)
            self._resources.callback(self._keeper.close)
            self._pool = self._resources.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix='ledger-publish'))
            pending = self._keeper.execute('''SELECT m.revision > coalesce(r.revision,0) FROM ledger_meta m
                                              LEFT JOIN ledger_runs r ON r.run_id=m.active_run_id''').fetchone()[0]
            if pending:
                self._request()  # recover a committed correction after process death, without blocking readers
        except BaseException:
            self._resources.close()
            raise

    def close(self):
        with self._lifetime:
            self._closing = True
            self._lifetime.wait_for(lambda: self._users == 0)
        with self._mu:
            if self._closed:
                return
            self._closed = True
        self._resources.close()  # executor drains before WAL connection and writer lease close
        self._filtered.cache_clear()
        self._search_index.cache_clear()

    def _request(self, full=False):
        with self._mu:
            if self._closed:
                raise RuntimeError('WorkLedger service is closed')
            if self._future is None or self._future.done() or (full and not self._full):
                self._full = full
                self._future = self._pool.submit(self._build, full)
            return self._future

    @_admitted
    def refresh(self, full=False):
        return self._request(full).result()

    def _build(self, full):
        while True:
            rid = uuid4().hex
            with schema.transaction(self.path) as c:
                revision = c.execute('SELECT revision FROM ledger_meta').fetchone()[0]
                rows = list(c.execute('SELECT * FROM work_overrides ORDER BY revision'))
                pins = {r['override_id']: r for r in c.execute('SELECT * FROM work_pin_rules')}
                old_cache = dict(c.execute('SELECT source_key,state_json FROM ledger_source_cache'))
            cache = _SourceCache({} if full else old_cache)
            with schema.transaction(self.path, write=True) as c:
                c.execute("INSERT INTO ledger_runs(run_id,status,revision,override_revision,created_at) VALUES(?,'building',?,?,?)",
                          (rid, revision, revision, _now()))
            try:
                version = getattr(self.db, 'data_version', 0)
                snap = load_raw_snapshot(self.data_dir, db_path=self.main_db_path, sources=self.sources, source_cache=cache)
                snap['unified_turns'] = _safe_tree(snap['unified_turns'])
                for t in snap['tasks_by_id'].values():
                    if t.get('title'):
                        t['title'] = _redact(t['title'])
                cat = load_catalog(self.data_dir)
                cat_path = self.data_dir/'work_catalog.yaml'
                sectors = {r['work_id']: r['sector'] for r in (read_yaml(cat_path).get('work_items', []) if cat_path.exists() else []) if r.get('sector')}
                ops, disabled = [], _live(rows)
                for row in rows:
                    oid, action, p = row['override_id'], row['action'], json.loads(row['payload_json'])
                    if action == 'pin_rule':
                        pin = pins[oid]
                        if bool(pin['active']) != (oid not in disabled):
                            raise ValueError('inconsistent pin audit')
                        p = dict(work_id=pin['work_id'], title=pin['title'], sector=pin['sector'], pattern=pin['pattern'])
                    op = _operation(action, p, oid)
                    ops.append(op)  # pins replay in revision order, not ahead of earlier corrections
                    if oid not in disabled and (sector := op.get('target_sector') or op.get('sector')):
                        sectors[op.get('target_work_id') or op['work_id']] = sector
                high = datetime.fromtimestamp(timestamp(snap['snapshot_as_of_utc']), ZoneInfo(snap['timezone'])).date()
                cutoff = timestamp(snap['snapshot_as_of_utc'])
                starts = [date.fromisoformat(e['local_date']) for e in snap['events'] if timestamp(e['occurred_at']) <= cutoff]
                for cfg in [*(_account_cfg(a) for a in snap['accounts_by_id'].values() if is_subscription_account(a)), *cat.off_ledger_subscriptions]:
                    starts.extend(_configured_starts(cfg))
                low = min([high, *starts])
                out = run_work_ledger(self.data_dir, raw_snapshot=snap, catalog=cat, overrides=ops,
                                      start_date=low.isoformat(), end_date=high.isoformat())
                labels = {w['work_id']: (_redact(w['name']), sectors.get(w['work_id']) or ('Unclassified' if w['work_id'] == PENDING else 'General')) for w in out['work_items']}
                items, segs, days, fees, sector_rows, totals, months = _project(snap, cat, out, labels, low, high)
                _store(self.path, 'ledger_work_items', (dict(run_id=rid, **r) for r in items))
                _store(self.path, 'ledger_segments', (dict(run_id=rid, **r) for r in segs))
                _store(self.path, 'ledger_segment_days', (dict(run_id=rid, day=d, work_id=w, segment_id=s, metrics=_json(m)) for d,w,s,_,_,m in days))
                _store(self.path, 'ledger_fee_days', (dict(run_id=rid, day=d, gap=g, off=o) for d,g,o in fees))
                self._save_cache(cache, old_cache)
                pricing = self.data_dir/'pricing.yaml'
                ph = hashlib.sha256(pricing.read_bytes() if pricing.exists() else b'').hexdigest()
                bh = hashlib.sha256(json.dumps([snap['accounts_by_id'], cat.off_ledger_subscriptions, snap['timezone']],
                                               sort_keys=True, default=str).encode()).hexdigest()
                fingerprint = _hash([snap['events'], snap['tasks_by_id'], sorted((k, v.get('mtime_ns'), v.get('size')) for k,v in cache.items()), ph, bh, high.isoformat()])
                backfill = out['codex_historical_backfill_layer']
                values = (version, ph, bh, low.isoformat(), high.isoformat(), _json(totals), _json(months), _json(sector_rows),
                          _json(dict(available=True, **backfill) if backfill is not None else None), snap['fx_cny'])
                now = _now()
                with schema.transaction(self.path, write=True) as c:
                    if revision != c.execute('SELECT revision FROM ledger_meta').fetchone()[0]:
                        c.execute("UPDATE ledger_runs SET status='aborted',error_message='superseded revision' WHERE run_id=?", (rid,))
                        continue
                    c.execute("""UPDATE ledger_runs SET status='published',source_data_version=?,pricing_hash=?,billing_hash=?,
                        start_date=?,end_date=?,totals_json=?,months_json=?,sectors_json=?,codex_backfill_json=?,exchange_rate_cny_per_usd=?,
                        conservation_diff_micro=0,conservation_ok=1,published_at=? WHERE run_id=?""", (*values, now, rid))
                    c.execute('UPDATE ledger_meta SET active_run_id=?,last_published_at=?,source_fingerprint=?,stale=0 WHERE id=1',
                              (rid, now, fingerprint))
            except Exception as exc:
                with schema.transaction(self.path, write=True) as c:
                    c.execute("UPDATE ledger_runs SET status='failed',error_message=? WHERE run_id=?", (type(exc).__name__, rid))
                    c.execute('UPDATE ledger_meta SET stale=1 WHERE id=1')
                raise
            if self.on_published:
                try:
                    self.on_published(rid, revision)
                except Exception:
                    logging.getLogger(__name__).warning('WorkLedger notification failed after commit')
            return dict(run_id=rid, revision=revision)

    def _save_cache(self, cache, old):
        changed = []
        for path, state in cache.items():
            key = _hash(path)
            safe = _json(_clean_cache(state))
            if old.pop(key, None) != safe:
                changed.append((key, safe))
        for sql, args in [('DELETE FROM ledger_source_cache WHERE source_key=?', [(k,) for k in old]),
                          ('INSERT OR REPLACE INTO ledger_source_cache VALUES(?,?)', changed)]:
            for i in range(0, len(args), 64):
                with schema.transaction(self.path, write=True) as c:
                    c.executemany(sql, args[i:i+64])

    @contextmanager
    def _active(self):
        while True:
            with schema.transaction(self.path) as c:
                run = c.execute("""SELECT r.*,m.stale FROM ledger_meta m JOIN ledger_runs r ON r.run_id=m.active_run_id
                                   WHERE m.id=1 AND r.status='published'""").fetchone()
                if run:
                    yield c, run
                    return
            self.refresh()

    @_admitted
    def list_overrides(self):
        with schema.transaction(self.path) as c:
            rev = c.execute('SELECT revision FROM ledger_meta').fetchone()[0]
            return dict(revision=rev, overrides=_audit(c, rev))

    def apply_override(self, action, payload, expected_revision, idempotency_key):
        if action == 'undo':
            raise InvalidRequest('use the undo resource')
        return self._append(action, payload, expected_revision, idempotency_key)

    def undo_override(self, target_override_id, expected_revision, idempotency_key):
        return self._append('undo', dict(target_override_id=target_override_id), expected_revision, idempotency_key)

    @_admitted
    def _append(self, action, payload, expected, key):
        if not isinstance(key, str) or not key.strip() or len(key) > 256 or type(expected) is not int:
            raise InvalidRequest('invalid request key or expected revision')
        rid, digest = uuid4().hex, _hash([action, payload])
        with schema.transaction(self.path, write=True) as c:
            prev = c.execute('SELECT * FROM work_overrides WHERE idempotency_key=?', (key,)).fetchone()
            if prev:
                if prev['payload_hash'] != digest:
                    raise IdempotencyConflictError('key already used for a different request')
                rid, rev = prev['override_id'], prev['revision']
            else:
                current = c.execute('SELECT revision FROM ledger_meta').fetchone()[0]
                if expected != current:
                    raise RevisionConflictError(current, expected)
                op = _operation(action, payload, rid)
                head = c.execute('''SELECT r.run_id FROM ledger_runs r JOIN ledger_meta m ON r.run_id=m.active_run_id
                                    WHERE r.revision=?''', (current,)).fetchone()
                if head and action == 'reassign_segment':
                    if op.get('segment_id'):
                        hit = c.execute('SELECT 1 FROM ledger_segments WHERE run_id=? AND segment_id=?', (head[0], op['segment_id'])).fetchone()
                    else:
                        hit = c.execute('SELECT 1 FROM ledger_segments WHERE run_id=? AND root_task_id=? AND first_event_id=?',
                                        (head[0], op['root_task_id'], op['first_event_id'])).fetchone()
                    if not hit:
                        raise InvalidRequest('unknown segment anchor')
                rev, now = current + 1, _now()
                target = op.get('target_override_id')
                if target:
                    history = list(c.execute('SELECT action,override_id,target_override_id FROM work_overrides ORDER BY revision'))
                    if target not in {r['override_id'] for r in history} or target in _live(history):
                        raise UndoConflictError('target missing or already undone')
                c.execute('INSERT INTO work_overrides VALUES(?,?,?,?,?,?,?,?)', (rid, rev, key, action, _json(payload), digest, target, now))
                if action == 'pin_rule':
                    c.execute('INSERT INTO work_pin_rules VALUES(?,?,?,?,?,?,1,?)', (rid, rid, op['work_id'], op.get('title'), op.get('sector'), op['pattern'], now))
                elif target:
                    history.append(dict(action='undo', override_id=rid, target_override_id=target))
                    disabled = _live(history)
                    c.executemany('UPDATE work_pin_rules SET active=? WHERE override_id=?',
                                  [(int(pin[0] not in disabled), pin[0]) for pin in c.execute('SELECT override_id FROM work_pin_rules')])
                c.execute('UPDATE ledger_meta SET revision=?,stale=1 WHERE id=1', (rev,))
            active = c.execute('SELECT r.revision FROM ledger_runs r JOIN ledger_meta m ON r.run_id=m.active_run_id').fetchone()
        # An idempotent retry after a crash must also wait for the original revision to be visible.
        visible = active[0] if active else -1
        while visible < rev:
            visible = self.refresh()['revision']
        return dict(override_id=rid, revision=rev, action=action)

    def _build_search_index(self, rid):
        """Build once per immutable published run_id to avoid rescanning tens of thousands of segment rows per query."""
        with schema.transaction(self.path) as c:
            item_rows = c.execute(
                'SELECT work_id, title, sector FROM ledger_work_items WHERE run_id=?',
                (rid,),
            ).fetchall()
            seg_fields: dict[str, list[str]] = defaultdict(list)
            seen_seg: dict[str, set[str]] = defaultdict(set)
            for sr in c.execute(
                'SELECT work_id, title, matched_anchor, evidence_snippet_redacted FROM ledger_segments WHERE run_id=?',
                (rid,),
            ):
                wid_s = sr['work_id']
                seen = seen_seg[wid_s]
                arr = seg_fields[wid_s]
                for raw_v in (
                    sr['title'],
                    sr['matched_anchor'],
                    str(sr['evidence_snippet_redacted'])[:240] if sr['evidence_snippet_redacted'] else None,
                ):
                    if raw_v:
                        txt = str(raw_v).strip()
                        if txt and txt not in seen:
                            seen.add(txt)
                            arr.append(txt)
            entries = []
            for ir in item_rows:
                wid_i = ir['work_id']
                primary_vals = (ir['title'], ir['sector'], wid_i)
                primary_doc = prepare_doc(('p', v) for v in primary_vals)
                deep_vals = (*primary_vals, *seg_fields.get(wid_i, ()))
                deep_doc = prepare_doc(('d', v) for v in deep_vals)
                entries.append((wid_i, ir['sector'], primary_doc, deep_doc))
            return tuple(entries)

    def _filter_snapshot(self, rid, low, high, sector, search):
        # Published rows are immutable. The run ID is part of the bounded derived-response cache key.
        where = 'd.run_id=? AND d.day BETWEEN ? AND ?'
        args = [rid, low, high]
        if sector:
            where += ' AND i.sector=?'
            args.append(sector)
        search_clean = str(search or '').strip()
        matched_scores: dict[str, float] | None = None
        if search_clean:
            compiled = compile_query(search_clean)
            if compiled.branches:
                matched_scores = {}
                for wid_i, item_sector, primary_doc, deep_doc in self._search_index(rid):
                    if sector and item_sector != sector:
                        continue
                    primary_sc = match_compiled_doc(compiled, primary_doc)
                    if primary_sc > 0.0:
                        matched_scores[wid_i] = 1.0 + primary_sc
                    else:
                        deep_sc = match_compiled_doc(compiled, deep_doc)
                        if deep_sc > 0.0:
                            matched_scores[wid_i] = deep_sc * 0.6
                if not matched_scores:
                    return _json(dict(items=[], sectors=[], totals=_totals(_empty(), 0, 0), months=[]))
        with schema.transaction(self.path) as c:
            rows = c.execute(f'''SELECT d.*,i.title,i.sector,s.agent_id,s.is_bridge_child FROM ledger_segment_days d
                JOIN ledger_work_items i USING(run_id,work_id) JOIN ledger_segments s USING(run_id,segment_id)
                WHERE {where}''', args)
            days, labels = [], {}
            for r in rows:
                wid = r['work_id']
                if matched_scores is not None and wid not in matched_scores:
                    continue
                labels[wid] = r['title'], r['sector']
                days.append((r['day'], wid, r['segment_id'], r['agent_id'], r['is_bridge_child'], json.loads(r['metrics'])))
            # Account-level gaps/external fees belong only to the unfiltered ledger, never to a work item.
            fees = [] if sector or search_clean else c.execute('SELECT day,gap,off FROM ledger_fee_days WHERE run_id=? AND day BETWEEN ? AND ?', (rid, low, high))
            items, sectors, totals, months = _group(days, fees, labels)
            if matched_scores is not None:
                items.sort(key=lambda i: (-round(matched_scores.get(i['work_id'], 0.0), 3), -i['total_cash_micro'], i['work_id']))
            return _json(dict(items=[_public(i, item=True) for i in items], sectors=sectors, totals=totals, months=months))

    @_admitted
    def get_ledger(self, start_date=None, end_date=None, sector=None, month=None, search=None):
        with self._active() as (c, run):
            rid = run['run_id']
            low, high = _range(start_date, end_date, month, run)
            if sector == 'all':
                sector = None
            if low == run['start_date'] and high == run['end_date'] and not sector and not search:
                data = {k: json.loads(run[k+'_json']) for k in ('sectors','months','totals')}
                data['items'] = [_public(i, item=True) for i in c.execute('SELECT * FROM ledger_work_items WHERE run_id=? ORDER BY total_cash_micro DESC, work_id', (rid,))]
            else:
                data = json.loads(self._filtered(rid, low, high, sector, search))
            return dict(run_id=rid, revision=run['revision'], generated_at=run['published_at'],
                        stale=bool(run['stale'] or getattr(self.db, 'data_version', 0) != run['source_data_version']),
                        refreshing=self._future is not None and not self._future.done(), range=dict(start_date=low, end_date=high),
                        exchange_rate_cny_per_usd=run['exchange_rate_cny_per_usd'], codex_backfill=json.loads(run['codex_backfill_json']),
                        override_count=run['revision'], **data)

    @_admitted
    def get_work_item_detail(self, work_id, start_date=None, end_date=None, include_evidence=False):
        with self._active() as (c, run):
            rid = run['run_id']
            low, high = _range(start_date, end_date, None, run)
            item = c.execute('SELECT * FROM ledger_work_items WHERE run_id=? AND work_id=?', (rid, work_id)).fetchone()
            if not item:
                raise KeyError('work item not found')
            parts = None
            if (low, high) != (run['start_date'], run['end_date']):
                parts = defaultdict(list)
                for row in c.execute('SELECT segment_id,metrics FROM ledger_segment_days WHERE run_id=? AND work_id=? AND day BETWEEN ? AND ?',
                                     (rid, work_id, low, high)):
                    parts[row[0]].append(json.loads(row[1]))
                if not parts:
                    raise KeyError('no work item in date range')
            segments = []
            for row in c.execute('SELECT * FROM ledger_segments WHERE run_id=? AND work_id=? ORDER BY start_at,segment_id', (rid, work_id)):
                s = dict(row)
                sid = s['segment_id']
                if parts is not None:
                    if sid not in parts:
                        continue
                    m = _combine(parts[sid])
                    s.update(_measures(m), start_at=m['start_at'], end_at=m['end_at'], event_count=m['event_count'])
                snippet, locator = s.pop('evidence_snippet_redacted'), s.pop('evidence_locator_json')
                s.pop('work_id')
                s.update(evidence_snippet=_redact(snippet)[:240] if include_evidence else None,
                         evidence_locator=json.loads(locator) if include_evidence else None, is_bridge_child=bool(s['is_bridge_child']))
                if s['confidence'] is None:
                    s.pop('confidence')
                segments.append(_public(s))
            if parts is not None:
                item = _item(work_id, item['title'], item['sector'], _combine(m for ms in parts.values() for m in ms),
                             {s['agent_id'] for s in segments}, parts, [s for s in segments if s['is_bridge_child']])
            anchors = {s[k] for s in segments for k in ('segment_id','root_task_id')}
            relevant, related = set(), []
            for row in _audit(c, run['revision']):
                p = row['payload']
                if (any(p.get(k) == work_id for k in ('work_id','source_work_id','target_work_id','before_work_id','after_work_id')) or
                    work_id == 'work:' + row['override_id'] or any(p.get(k) in anchors for k in ('segment_id','root_task_id')) or
                    p.get('target_override_id') in relevant):
                    related.append(row)
                    relevant.add(row['override_id'])
            return dict(run_id=rid, revision=run['revision'], item=_public(item, item=True), segments=segments, overrides=related)
