"""Local work attribution. Classification can change the partition, never an event's money.

Dates are inclusive local ledger dates. Fixed fees are assigned to immutable event IDs in
whole calendar months (through the snapshot horizon); filtering selects these shares, not
an independently prorated invoice. A month without any usage weight retains dated gap fees.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import math
import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from zoneinfo import ZoneInfo

from ..billing import (MICRO_USD_SCALE, allocate_largest_remainder, daily_subscription_fixed_micro,
                       micro_to_usd, replay_promo_credit_ledger, usd_to_micro)
from ..provider_directory import is_subscription_account_record
from .catalog import HEARTBEAT, PENDING, compile_pin, hub_dir, load_catalog, read_yaml
from .extractors import HEART, extract_sources, sqlite_snapshot, timestamp

TOKENS = ('input_uncached', 'cache_read', 'cache_write', 'output_total', 'reasoning_tokens', 'total_tokens')
MONEY = ('equiv_micro', 'api_cash_micro', 'credit_covered_micro', 'sub_cash_alloc_micro')
SUB_PLANS = {'pro', 'subscription', 'google_ai_plan', 'team', 'enterprise', 'max', 'plus'}
NEG_INF = float('-inf')
IDLE_MS = 180_000


def is_subscription_account(account_row: dict) -> bool:
    """Delegate subscription classification to the single authoritative provider_directory rule."""
    if not isinstance(account_row, dict):
        return False
    merged = {**account_row, **_account_cfg(account_row)}
    return is_subscription_account_record(merged)


class ConservationError(ValueError):
    """Source events and independently accumulated attribution totals disagree."""


def _equal(label, actual, expected):
    if actual != expected:
        raise ConservationError(f'{label}: {actual} != {expected}')


def _ts(value):
    t = timestamp(value)
    if t is None or not math.isfinite(t):
        raise ValueError(f'invalid timestamp: {value!r}')
    return t


def load_raw_snapshot(data_dir=None, *, db_path=None, sources=None, source_cache=None, as_of_utc=None):
    """Materialize the three primary tables on exactly one read transaction. Never time-box grants."""
    directory = hub_dir(data_dir)
    with sqlite_snapshot(db_path or directory / 'usage_hub.sqlite') as conn:
        tasks = {r['task_id']: dict(r) for r in conn.execute('SELECT * FROM tasks')}
        accounts = {r['account_id']: dict(r) for r in conn.execute('SELECT * FROM accounts')}
        events = [dict(r) for r in conn.execute('''SELECT event_id,task_id,agent_id,account_id,
            occurred_at,local_date,local_hour,turn_index,input_uncached,cache_read,cache_write,
            output_total,reasoning_tokens,total_tokens,cost_usd,cost_source,reported_cost_usd,
            duration_ms,pricing_tier FROM usage_events ORDER BY occurred_at,event_id''')]
    settings = read_yaml(directory / 'config.yaml') if (directory / 'config.yaml').is_file() else {}
    pricing = read_yaml(directory / 'pricing.yaml') if (directory / 'pricing.yaml').is_file() else {}
    return dict(tasks_by_id=tasks, accounts_by_id=accounts, events=events,
                snapshot_as_of_utc=as_of_utc or datetime.now(timezone.utc).isoformat(),
                timezone=settings.get('server', {}).get('timezone', 'Asia/Shanghai'),
                fx_cny=pricing.get('exchange_rate_cny_per_usd', 7.25), fx_aud=pricing.get('exchange_rate_aud_per_usd', 1.54),
                **extract_sources(tasks, sources, source_cache, logged_tasks={e['task_id'] for e in events}))


def _account_cfg(a):
    value = a.get('config_json') or {}
    return json.loads(value) if isinstance(value, str) else value


def _configured_starts(cfg):
    return [date.fromisoformat(str(v)[:10]) for v in
            [cfg.get('active_from'), *(p.get('start') for p in cfg.get('billing_periods', []))] if v]


def _money(events, accounts, external, low, high, horizon, fx):
    """Independent per-event ledger; no segment IDs or attribution rules enter this function."""
    subs = {a: _account_cfg(r) for a, r in accounts.items() if is_subscription_account(r)}
    replay = replay_promo_credit_ledger(accounts.values(),
        (e for e in events if e.get('pricing_tier') != 'subscription_equiv'), horizon.isoformat())

    def is_sub(e):
        return e.get('pricing_tier') == 'subscription_equiv' or (
            e['account_id'] in subs and e['event_id'] not in replay['event_split_micro'])

    fin, earliest = {}, {}
    weights, token_weights = defaultdict(Counter), defaultdict(Counter)
    for e in events:
        eid, aid, day = e['event_id'], e['account_id'], e['local_date']
        month = day[:7]
        earliest[aid] = min(day, earliest.get(aid, day))
        eq = usd_to_micro(e['cost_usd'])
        grants = replay['event_grant_allocations'].get(eid, [])
        credit, cash = replay['event_split_micro'].get(eid, (0, 0 if is_sub(e) else eq))
        _equal('event grants', sum(g.covered_micro for g in grants), credit)
        if is_sub(e):
            weights[aid, month][eid] = eq
            token_weights[aid, month][eid] = e['total_tokens']
        else:
            _equal('event cash and credit', credit + cash, eq)
            for g in grants:
                if g.source_subscription:
                    weights[g.source_subscription, month][eid] += g.covered_micro
        fin[eid] = dict(equiv_micro=eq, api_cash_micro=cash, credit_covered_micro=credit,
                        sub_cash_alloc_micro=0, grant_allocations=[asdict(g) for g in grants], sub_sources={})

    first = low.replace(day=1)
    last = min(high.replace(day=calendar.monthrange(high.year, high.month)[1]), horizon)
    fees, gap_in_range, off = defaultdict(int), Counter(), Counter()
    for cfg, aid, is_external in [(v, k, False) for k, v in subs.items()] + [(x, x['account_id'], True) for x in external]:
        ed = date.fromisoformat(earliest[aid]) if aid in earliest else None
        for i in range((last - first).days + 1):
            d = first + timedelta(days=i)
            fixed = daily_subscription_fixed_micro(cfg, d, horizon, earliest_event_d=ed, **fx)
            if not fixed:
                continue
            month = d.isoformat()[:7]
            if is_external:
                if low <= d <= high:
                    off[aid] += fixed
            else:
                fees[aid, month] += fixed
                if low <= d <= high:
                    gap_in_range[aid, month] += fixed
    dates = {e['event_id']: e['local_date'] for e in events}
    lo, hi = low.isoformat(), high.isoformat()
    pools, allocated, gap, configured = [], 0, 0, 0
    for key, fixed in sorted(fees.items()):
        aid, month = key
        w = weights[key] if sum(weights[key].values()) > 0 else token_weights[key]
        selected, missing = 0, 0
        if sum(w.values()) > 0:
            shares = allocate_largest_remainder(fixed, list(w.items()))
            _equal('monthly fixed allocation', sum(shares.values()), fixed)
            outside = 0
            for eid, share in shares.items():
                fin[eid]['sub_cash_alloc_micro'] += share
                fin[eid]['sub_sources'][aid] = share
                if lo <= dates[eid] <= hi:
                    selected += share
                else:
                    outside += share
            visible_fixed = fixed - outside
        else:
            visible_fixed = missing = gap_in_range[key]
        _equal('pool scope', selected + missing, visible_fixed)
        allocated += selected
        gap += missing
        configured += visible_fixed
        pools.append(dict(account_id=aid, month=month, month_fixed_micro=fixed, configured_micro=visible_fixed,
                          sub_cash_alloc_micro=selected, unlogged_sub_gap_micro=missing))
    visible = [e for e in events if lo <= e['local_date'] <= hi]
    equiv = sum(usd_to_micro(e['cost_usd']) for e in visible)
    credit = sum(g.covered_micro for g in replay['grant_allocations'] if lo <= g.local_date <= hi)
    cash = sum(usd_to_micro(e['cost_usd']) for e in visible if not is_sub(e)) - credit
    totals = dict(total_equiv_micro=equiv, total_api_cash_micro=cash, total_credit_covered_micro=credit,
                  total_sub_cash_alloc_micro=allocated, unlogged_sub_gap_micro=gap,
                  total_configured_cash_micro=cash + configured, off_ledger_micro=sum(off.values()))
    return visible, fin, totals, pools, dict(off)


@dataclass
class Slice:
    tid: str
    start: float
    work: str
    anchor: str
    snippet: str
    locator: str
    evidence: list = field(default_factory=list)
    events: list = field(default_factory=list)
    explicit: bool = False
    turns: list = field(default_factory=list)
    start_step: int | None = None

    def refresh_evidence(self):
        self.evidence = [' '.join((r[3], r[5])) for r in self.turns]
        self.snippet, self.locator = (self.turns[0][3:5] if self.turns else ('', ''))

    @property
    def segment_id(self):
        if not self.events:
            return None
        # JSON tuple encoding is unambiguous for arbitrary upstream identifiers.
        key = json.dumps([self.tid, self.events[0]['event_id']], ensure_ascii=False, separators=(',', ':'))
        return 'seg:' + hashlib.sha256(key.encode()).hexdigest()

    def assign(self, wid, anchor):
        self.work, self.anchor, self.explicit = wid, anchor, True


class Timeline:
    def __init__(self, slices):
        self.slices = slices
        self.starts = [s.start for s in slices]
        self.cuts = {}

    def at(self, t):
        return self.slices[bisect_right(self.starts, t) - 1]

    def split(self, cut, before, after):
        # A new point only touches its neighboring manual intervals. A prior cut's
        # right-hand label wins over the next cut's optional left-hand label.
        idx = bisect_right(self.starts, cut)
        s = self.slices[idx - 1]
        if s.start != cut:
            right = replace(s, start=cut, events=[], turns=[r for r in s.turns if r[0] >= cut])
            s.turns = [r for r in s.turns if r[0] < cut]
            # Metadata-only slices keep their session evidence on both sides.
            if s.turns or right.turns:
                s.refresh_evidence()
                right.refresh_evidence()
            left = []
            for e in s.events:
                (right.events if e['_ts'] >= cut else left).append(e)
            s.events = left
            self.slices.insert(idx, right)
            self.starts.insert(idx, cut)
        prev = max((k for k in self.cuts if k < cut), default=NEG_INF)
        nxt = min((k for k in self.cuts if k > cut), default=math.inf)
        # Step-index routing can distinguish events at identical wall times. A
        # manual wall-clock cut has precedence, including at such an exact tie.
        moved = []
        for seg in self.slices:
            keep = []
            for e in seg.events:
                if (e['_ts'] < cut) != (seg.start < cut):
                    moved.append(e)
                else:
                    keep.append(e)
            seg.events = keep
            if before and not self.cuts.get(prev) and prev <= seg.start < cut:
                seg.assign(before, 'manual:split before')
            if after and cut <= seg.start < nxt:
                seg.assign(after, 'manual:split after')
        touched = set()
        for e in moved:
            dest = self.at(e['_ts'])
            dest.events.append(e)
            touched.add(id(dest))
        for seg in self.slices:
            if id(seg) in touched:
                seg.events.sort(key=lambda e: (e['_ts'], e['event_id']))
        self.cuts[cut] = after or self.cuts.get(cut)


def _timeline(tid, task, turns, events, catalog):
    title = task.get('title') or ''
    meta = [v for v in (task.get('workspace_path'), task.get('project_name')) if v]
    fallback, anchor = catalog.match(title, meta)
    if not turns and HEART.search(title):
        fallback, anchor = HEARTBEAT, 'heartbeat:title'
    records = []
    steps = [(int(step), e['_ts']) for e in events if (step := e['event_id'].rsplit(':', 1)[-1]).isdigit()
             and e['event_id'].startswith('agy:')]
    steps.sort()
    step_numbers = [a for a, _ in steps]
    current = fallback
    for turn in turns:
        text = turn['text']
        paths = turn.get('paths', [])
        t = timestamp(turn.get('ts'))
        step = turn.get('step_index')
        if steps and step is not None:
            # Some planner transcripts have coarser or missing wall-clock timestamps.
            idx = bisect_left(step_numbers, int(step))
            if idx < len(steps) and (t is None or steps[idx][1] < t):
                t = steps[idx][1]
        if t is None:
            t = NEG_INF if not records else records[-1][0]
        if turn.get('op_mode') == 'heartbeat' or turn.get('is_heartbeat') or HEART.search(text[:400]):
            wid, hit = HEARTBEAT, 'heartbeat:turn'
        else:
            wid, hit = catalog.match(text, paths)
            if anchor.startswith('pin:') and not hit.startswith('pin:'):
                wid, hit = fallback, anchor
            if wid == PENDING:
                wid = fallback if current == HEARTBEAT else current
                hit = anchor if wid == fallback else 'topic:continuation'
        current = wid
        records.append((t, wid, hit, text, turn.get('locator', ''), ' '.join(paths), step))
    records.sort(key=lambda r: r[0])
    runs = [(wid, list(g)) for wid, g in groupby(records, key=lambda r: r[1])]
    slices = []
    for i, (wid, group) in enumerate(runs):
        t, _, hit, snippet, locator, _, step = group[0]
        # Hysteresis: accept sustained evidence, a pivot cue or a separated new topic.
        # A single transient detour bracketed by the old topic is absorbed retroactively.
        if slices and wid != HEARTBEAT and slices[-1].work != HEARTBEAT and len(group) == 1:
            prior = runs[i-1][1][-1][0]
            sandwich = i+1 < len(runs) and runs[i+1][0] == slices[-1].work and runs[i+1][1][0][0]-t <= 180
            pivot = re.search(r'\b(?:switch to|new topic)\b|换个事|切换到', snippet, re.I)
            if sandwich or (t-prior < 180 and not pivot and not hit.startswith('path:')):
                wid = slices[-1].work
        blob = [' '.join((r[3], r[5])) for r in group]
        if slices and slices[-1].work == wid:
            slices[-1].evidence.extend(blob)
            slices[-1].turns.extend(group)
        else:
            slices.append(Slice(tid, t if slices else NEG_INF, wid, hit, snippet, locator, blob,
                                turns=list(group), start_step=int(step) if step is not None else None))
    if not slices:
        slices = [Slice(tid, NEG_INF, fallback, anchor, title, '', [title, *meta])]
    line = Timeline(slices)
    step_bounds = [s.start_step for s in slices]
    use_steps = steps and all(n is not None for n in step_bounds) and step_bounds == sorted(step_bounds)
    for e in events:
        owner = line.at(e['_ts'])
        if use_steps and e['event_id'].startswith('agy:') and (n := e['event_id'].rsplit(':', 1)[-1]).isdigit():
            owner = slices[max(0, bisect_right(step_bounds, int(n))-1)]
        owner.events.append(e)
    return line


_STOP = {
    'please', 'continue', 'check', 'review', 'update', 'task', 'the', 'and', 'with', 'this', 'that',
    'for', 'from', 'into', 'about', 'have', 'your', 'you', 'are', 'not', 'can', 'will', 'all', 'use',
    'using', 'help', 'make', 'read', 'write', 'show', 'list', 'code', 'json', 'jsonl', 'yaml', 'sqlite',
    'users', 'user', 'desktop', 'documents', 'appdata', 'local', 'temp', 'tmp', 'files',
    'file', 'path', 'folder', 'dir', 'session', 'sessions', 'sessionfile', 'fileid', 'attachment',
    'plugin', 'plugins', 'instructions', 'loaded', 'workspace', 'workspaces', 'worktree', 'worktrees',
    'git', 'main', 'kimi', 'codex', 'claude', 'antigravity', 'hanako', 'agent', 'agents', 'subagent',
    'chinese', 'characters', 'http', 'https', 'com', 'www', 'redacted', 'shared', 'references',
    '帮我', '继续', '一下', '分析', '工作区', '未归类', '归类工', '类工作', '未归', '归类', '类工', '工作', '作区',
    '桌面', '桌面工作区', '文件', '文件夹', '路径', '目录', '内容', '信息', '问题', '东西', '今天', '现在', '目前',
    '这个', '那个', '可以', '需要', '读取', '查看', '检查', '修改', '整理', '处理', '开始', '完成', '请你',
}


def _terms(text):
    terms = Counter()
    prev = None
    for word in re.findall(r'[a-z][a-z0-9_-]{2,}|[\u3400-\u9fff]+', text.casefold()):
        if word in _STOP:
            prev = None
            continue
        if word.isascii():
            terms[word] += 1
            if prev:
                terms[prev + ' ' + word] += 1
            prev = word
        else:
            prev = None
            terms.update(word[i:i+n] for n in (2, 3) for i in range(len(word)-n+1) if word[i:i+n] not in _STOP)
    return terms


def _cluster(timelines, parents):
    # Children already inherit a parent. They cannot independently corroborate a topic.
    docs = [s for tid, line in timelines.items() if tid not in parents
            for s in line.slices if s.work == PENDING and s.events]
    counts = [_terms(' '.join(s.evidence)[:3200]) for s in docs]
    df = Counter(term for c in counts for term in c)
    postings, parent = defaultdict(list), list(range(len(docs)))
    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i, c in enumerate(counts):
        vec = {k: (1+math.log(v))*(1+math.log((1+len(docs))/(1+df[k]))) for k, v in c.items()
               if len(docs) < 10 or df[k] <= max(3, len(docs)*0.6)}
        norm = math.sqrt(sum(x*x for x in vec.values())) or 1
        dots, shared = Counter(), Counter()
        for k, x in vec.items():
            for j, y in postings[k]:
                dots[j] += x/norm*y
                shared[j] += 1
            postings[k].append((i, x/norm))
        for j, score in dots.items():
            if docs[i].tid != docs[j].tid and shared[j] >= 2 and score >= 0.38:
                parent[root(i)] = root(j)
    groups, names = defaultdict(list), {}
    for i in range(len(docs)):
        groups[root(i)].append(i)
    for members in groups.values():
        if len(members) < 2:
            continue
        features = Counter(k for i in members for k in counts[i])
        top = sorted(features, key=lambda k: (-features[k], -len(k), k))[:4]
        key = min(docs[i].segment_id for i in members)
        wid = 'topic:' + key[4:24]
        names[wid] = ' / '.join(top)
        for i in members:
            docs[i].work, docs[i].anchor = wid, 'tf-idf:' + names[wid]
    return names


def _active_overrides(rows):
    """An active undo disables an earlier operation, including another undo."""
    indexed, seen = [], set()
    for seq, row in enumerate(rows, 1):
        rid = str(row.get('override_id', row.get('id', seq)))
        if rid in seen:
            raise ValueError(f'duplicate override id: {rid}')
        if row['op'] == 'undo':
            target = str(row.get('target_override_id', row.get('target_id', '')))
            if target not in seen:
                raise ValueError(f'undo target is not an earlier override: {target}')
        seen.add(rid)
        indexed.append((rid, row))
    disabled, active = set(), []
    for rid, row in reversed(indexed):
        if rid in disabled or not row.get('active', True):
            continue
        if row['op'] == 'undo':
            disabled.add(str(row.get('target_override_id', row.get('target_id'))))
        else:
            active.append((rid, row))
    return reversed(active)


def _parents(tasks, timelines, snap):
    blocked = set(snap.get('designated', ()))
    edges = {}
    for tid in timelines:
        task = tasks.get(tid, {})
        link = snap.get('bridge_graph', {}).get(tid, {})
        parent = link.get('parent_task_id') or task.get('parent_task_id')
        if tid not in blocked and parent in timelines and parent != tid:
            t = link.get('created_ts')
            edges[tid] = (parent, _ts(t) if t is not None else timestamp(task.get('started_at')) or NEG_INF,
                          'bridge' if link else 'native')
    # Reject every edge inside a cycle; a damaged graph must not become order-dependent.
    done = set()
    for tid in list(edges):
        trail = {}
        while tid in edges and tid not in done:
            if tid in trail:
                for k in list(trail)[trail[tid]:]:
                    edges.pop(k)
                break
            trail[tid] = len(trail)
            tid = edges[tid][0]
        done.update(trail)
    return edges


def _owner(s, timelines, parents):
    while not s.explicit and s.work != HEARTBEAT and s.tid in parents:
        ptid, t, _ = parents[s.tid]
        s = timelines[ptid].at(t)
    return s


def _apply(timelines, parents, overrides, names):
    audit = []
    for rid, r in _active_overrides(overrides):
        op = r['op']
        if op == 'split_session':
            line = timelines.get(r['root_task_id'])
            if line:
                line.split(_ts(r['split_at_utc']), r.get('before_work_id'), r.get('after_work_id'))
        elif op == 'rename_work':
            names[r['work_id']] = r.get('new_name') or r['name']
        elif op in ('merge_work', 'merge_work_items', 'pin_rule', 'reassign_segment'):
            matches = []
            rx = compile_pin(r)[0] if op == 'pin_rule' else None
            for line in timelines.values():
                for s in line.slices:
                    if rx:
                        hit = (not r.get('only_pending') or _owner(s, timelines, parents).work == PENDING) and rx.search('\n'.join(s.evidence))
                    elif op == 'reassign_segment':
                        hit = (s.segment_id is not None and s.segment_id == r.get('segment_id')) or (
                            s.tid == r.get('root_task_id') and s.events and s.events[0]['event_id'] == r.get('first_event_id'))
                    else:
                        hit = _owner(s, timelines, parents).work == r['source_work_id']
                    if hit:
                        matches.append(s)
            for s in matches:
                s.assign(r['target_work_id'], f'manual:{op}:{rid}')
        else:
            raise ValueError(f'unknown override: {op}')
        if r.get('target_name'):
            names[r['target_work_id']] = r['target_name']
        audit.append({'override_id': rid, 'op': op})
    return audit


def _duration(events):
    """Union request intervals (occurred_at is completion), bridging idle gaps <= 3 min.
    A longer gap contributes nothing. Parallel sessions in a work item are unioned again.
    """
    periods = []
    for e in events:
        end = round(e['_ts'] * 1000)
        periods.append((end - max(0, int(e.get('duration_ms') or 0)), end))
    active = 0
    last = None
    for a, b in sorted(periods):
        if last is None or a-last > IDLE_MS:
            active += b-a
        else:
            active += max(0, b-last)
        last = max(b, last) if last is not None else b
    return active


def _summary(events, fin):
    sums = {k: sum(e[k] for e in events) for k in TOKENS}
    sums.update({k: sum(fin[e['event_id']][k] for e in events) for k in MONEY})
    counts = Counter(e.get('cost_source') or 'rate_card' for e in events)
    fallback = [e for e in events if e.get('cost_source') == 'default_fallback']
    fb = sum(fin[e['event_id']]['equiv_micro'] for e in fallback)
    sums.update(events_count=len(events), active_duration_ms=_duration(events), cost_provenance=dict(
        events_by_source=dict(counts), fallback_equiv_micro=fb, fallback_tokens=sum(e['total_tokens'] for e in fallback),
        fallback_cost_share=fb/sums['equiv_micro'] if sums['equiv_micro'] else 0))
    return sums


def _verify(events, segments, totals):
    expected = Counter(e['event_id'] for e in events)
    actual = Counter(eid for s in segments for eid in s['event_ids'])
    if any(n != 1 for n in expected.values()) or actual != expected:
        raise ConservationError('event IDs are not an exact 1:1 partition of source IDs')
    _equal('event count', sum(s['events_count'] for s in segments), len(events))
    for k in TOKENS:
        _equal(k, sum(s[k] for s in segments), sum(e[k] for e in events))
    for k in MONEY:
        _equal(k, sum(s[k] for s in segments), totals['total_' + k])
    _equal('configured cash', totals['total_api_cash_micro'] + totals['total_sub_cash_alloc_micro'] +
           totals['unlogged_sub_gap_micro'], totals['total_configured_cash_micro'])


def _verify_configured_accrual(accounts, all_events, totals, pools, low, high, horizon, fx):
    """Unconditional independent configured subscription accrual reconciliation across actual date range."""
    earliest_all: dict[str, str] = {}
    for ev in all_events:
        aid = ev['account_id']
        day = ev['local_date']
        earliest_all[aid] = min(day, earliest_all.get(aid, day))
    first = low.replace(day=1)
    last = min(high.replace(day=calendar.monthrange(high.year, high.month)[1]), horizon)
    indep_month_fixed: dict[tuple[str, str], int] = defaultdict(int)
    for aid, r in accounts.items():
        if not is_subscription_account(r):
            continue
        cfg = _account_cfg(r)
        ed = date.fromisoformat(earliest_all[aid]) if aid in earliest_all else None
        for i in range((last - first).days + 1):
            d = first + timedelta(days=i)
            fixed = daily_subscription_fixed_micro(cfg, d, horizon, earliest_event_d=ed, **fx)
            if fixed:
                indep_month_fixed[(aid, d.isoformat()[:7])] += fixed
    pool_map = {(p['account_id'], p['month']): p['month_fixed_micro'] for p in pools}
    expected_map = {k: v for k, v in indep_month_fixed.items() if v > 0}
    _equal('configured subscription pools', pool_map, expected_map)
    _equal('configured subscription monthly sum', sum(p['month_fixed_micro'] for p in pools), sum(expected_map.values()))
    _equal('visible configured subscription sum',
           totals['total_sub_cash_alloc_micro'] + totals['unlogged_sub_gap_micro'],
           sum(p['configured_micro'] for p in pools))


def run_work_ledger(data_dir=None, *, db_path=None, start_date=None, end_date=None, as_of_utc=None,
                    sources=None, source_cache=None, raw_snapshot=None, catalog=None, overrides=(),
                    pin_rules=(), off_ledger_subscriptions=()):
    """Compute a JSON-serializable view without writing the ledger, native logs, or sidecar.

    Inject sources={} to disable discovery. Pass a detached raw_snapshot for repeatable replay.
    Override rows are applied in input order. An undo names its prior target_override_id.
    """
    snap = raw_snapshot if raw_snapshot is not None else load_raw_snapshot(data_dir, db_path=db_path,
            sources=sources, source_cache=source_cache, as_of_utc=as_of_utc)
    cat = catalog or load_catalog(data_dir, pin_rules=pin_rules, off_ledger_subscriptions=off_ledger_subscriptions)
    cutoff = _ts(snap['snapshot_as_of_utc'])
    if as_of_utc is not None:
        cutoff = min(cutoff, _ts(as_of_utc))
    horizon = datetime.fromtimestamp(cutoff, ZoneInfo(snap.get('timezone', 'UTC'))).date()
    events = [dict(e, _ts=t) for e in snap['events'] if (t := _ts(e['occurred_at'])) <= cutoff]
    events.sort(key=lambda e: (e['_ts'], e['event_id']))
    if len({e['event_id'] for e in events}) != len(events):
        raise ConservationError('duplicate source event ID')
    accounts, tasks = snap['accounts_by_id'], snap['tasks_by_id']
    starts = [date.fromisoformat(events[0]['local_date'])] if events else []
    for cfg in [*(_account_cfg(a) for a in accounts.values() if is_subscription_account(a)), *cat.off_ledger_subscriptions]:
        starts.extend(_configured_starts(cfg))
    high = horizon if end_date in (None, 'all') else date.fromisoformat(str(end_date))
    low = min([high, horizon, *starts]) if start_date in (None, 'all') else date.fromisoformat(str(start_date))
    if low > high:
        raise ValueError('start_date exceeds end_date')
    visible, fin, totals, pools, off = _money(events, accounts, cat.off_ledger_subscriptions, low, high,
            horizon, {'fx_cny': snap.get('fx_cny', 7.25), 'fx_aud': snap.get('fx_aud', 1.54)})
    by_task = defaultdict(list)
    for e in events:
        by_task[e['task_id']].append(e)
    lines, with_turns = {}, set()
    for tid in sorted(tasks.keys() | by_task.keys()):
        turns = [t for t in snap.get('unified_turns', {}).get(tid, []) if (timestamp(t.get('ts')) or NEG_INF) <= cutoff]
        if turns:
            with_turns.add(tid)
        lines[tid] = _timeline(tid, tasks.get(tid, {}), turns, by_task[tid], cat)
    parents = _parents(tasks, lines, snap)
    names = {**cat.items, **_cluster(lines, parents)}
    audit = _apply(lines, parents, overrides or (), names)
    selected = {e['event_id'] for e in visible}
    segments, work_events, work_segments = [], defaultdict(list), defaultdict(list)
    for tid, line in lines.items():
        for idx, s in enumerate(line.slices):
            subset = [e for e in s.events if e['event_id'] in selected]
            if not subset:
                continue
            owner = _owner(s, lines, parents)
            first, last = subset[0], subset[-1]
            edge = parents.get(tid)
            anchor = s.anchor if owner is s else f'{edge[2]}:{owner.tid}:{owner.anchor}'
            evidence = dict(platform=first['agent_id'], session_id=tid.partition(':')[2] or tid,
                            time_window=[first['occurred_at'], last['occurred_at']], matched_anchor=anchor,
                            snippet=(s.snippet or tasks.get(tid, {}).get('title') or first['event_id'])[:240],
                            locator=s.locator or 'usage_events:' + first['event_id'])
            seg = dict(segment_id=s.segment_id, first_event_id=s.events[0]['event_id'], root_task_id=tid,
                       split_anchor_start_ts=None if s.start == NEG_INF else s.start,
                       split_anchor_end_ts=line.starts[idx+1] if idx+1 < len(line.starts) else None,
                       work_id=owner.work, parent_task_id=edge[0] if edge else None,
                       bridge_ref=snap.get('bridge_graph', {}).get(tid, {}).get('bridge_ref') if edge else None,
                       evidence=evidence, event_ids=[e['event_id'] for e in subset], **_summary(subset, fin))
            segments.append(seg)
            work_events[owner.work].extend(subset)
            work_segments[owner.work].append(seg)
    works = [dict(work_id=w, name=names.get(w, w), segments=work_segments[w], **_summary(work_events[w], fin)) for w in sorted(work_events)]
    _verify(visible, segments, totals)
    _verify_configured_accrual(
        accounts,
        events,
        totals,
        pools,
        low,
        high,
        horizon,
        {'fx_cny': snap.get('fx_cny', 7.25), 'fx_aud': snap.get('fx_aud', 1.54)},
    )
    for k in (*TOKENS, *MONEY, 'events_count'):
        _equal('work total: ' + k, sum(w[k] for w in works), sum(s[k] for s in segments))
    coverage = defaultdict(Counter)
    for e in visible:
        counter = coverage[e['agent_id']]
        counter['events_total'] += 1
        counter['tokens_total'] += e['total_tokens']
        if e['task_id'] in with_turns:
            counter['events_with_turns'] += 1
            counter['tokens_with_turns'] += e['total_tokens']
    return dict(segments=segments, work_items=works, totals=totals, monthly_pools=pools,
                content_coverage_by_agent={a: dict(c, tokens_with_turns_pct=100*c['tokens_with_turns']/c['tokens_total']
                                              if c['tokens_total'] else 0) for a, c in coverage.items()},
                codex_historical_backfill_layer=snap.get('codex_historical_backfill_layer'),
                event_finance={e['event_id']: fin[e['event_id']] for e in visible}, off_ledger_subscriptions=off,
                bridge_graph={k: v for k, v in snap.get('bridge_graph', {}).items() if k in parents},
                designated=snap.get('designated', []), diagnostics=snap.get('diagnostics', []), override_audit_log=audit,
                conservation=dict(all_conserved=True, events_diff=0, tokens_diff=0, cash_diff_micro=0),
                micro_usd_scale=MICRO_USD_SCALE, configured_cash_usd=micro_to_usd(totals['total_configured_cash_micro']))
