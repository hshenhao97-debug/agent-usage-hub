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
    def __init__(self, slices, scope):
        self.scope = scope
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


_PIVOT = re.compile(r'\b(?:switch to|new topic|separate task)\b|换个事|切换到|另一个(?:任务|项目)|另起一项', re.I)
_ACTION = re.compile(r'编写|撰写|生成|导出|交付|提交|修复|核验|制作|重算|起草|'
                     r'\b(?:write|draft|generate|export|deliver|submit|fix|verify|create|recalculate)\b', re.I)


# A dispatch template often contributes more shared terms than the actual subject.
# Accept explicit, numbered work orders only. Bare build numbers and project codes
# are not identifiers. Never pick the first code in a comparison or a summary.
_ORDER = re.compile(r'工单|派单|任务单|任务编号|任务号|\b(?:ticket|work[ -]order)\b', re.I)
_CODE = re.compile(r'(?<![a-zA-Z0-9_./-])[A-Z][A-Z0-9]{1,15}(?:[-_][A-Z0-9]{1,16}){1,6}'
                   r'(?:[./][A-Za-z0-9]{1,16}){0,4}(?=$|[\s,，。；;：（）()【】\[\]、…]|[.](?=\s|$))')
_REFERENCE = re.compile(r'(?:参考|引用|关联|对比|比较|合并|查看|涉及|see|related)\s*$', re.I)


def _order_hint(text):
    """Return a strong order code, '' for ambiguous evidence, or None for ordinary text."""
    marker = _ORDER.search(text)
    # A second short reference can occur without another 'ticket' label.
    if re.search(r'[#＃]\s*[0-9]+', text):
        return ''
    if not marker:
        return None
    if _ORDER.search(text, marker.end()):
        return ''
    codes = [m for m in _CODE.finditer(text) if any(c.isdigit() for c in m[0])]
    if not codes:
        # A malformed or unsupported suffix must not be silently discarded
        # and then merged by title similarity.
        return ''
    code = codes[0]
    if (len({m[0] for m in codes}) != 1 or code.start() < marker.end()
            or len(re.split('[-_]', code[0])) < 3 or _REFERENCE.search(text[:marker.start()])
            or not re.fullmatch(r'(?:号|编号|单号|ID)?[\s:：#【\[]*', text[marker.end():code.start()], re.I)):
        return ''
    return code[0]


# Scope the complete window conservatively. Conflicting named projects cannot
# be resolved by choosing the first match or by a generic catalog category.
_PROJECT = re.compile(r'(?:项目(?:名称)?|\bproject)\s*[:：=]\s*([^\s,，;；。|、)\]】）]+)', re.I)
_SITE_TYPE = re.compile(r".(?:项目|园区|基地|电站|公司|厂|矿)")
_SITE_QUALIFIER = re.compile(
    r"(?:[（(].+[)）]|(?:项目|园区|基地|电站|公司|厂|矿)|"
    r"[\w./-]{1,12}(?:分区|片区|区|标段|地块|厂房|车间|园)|"
    r"[A-Za-z0-9]{1,3}|"
    r"[东西南北中上下左右前后第甲乙丙丁一二三四五六七八九十百零〇两期区A-Za-z0-9#＃./-]{0,16}"
    r"(?:期|区|标段|地块|号楼|段|组|线|号|座|单元|井|场|号机组|期工程|分区|号车间|号线|期[A-Za-z0-9]+区))"
)


def _site_name(text: str, *, labelled=False) -> str:
    """Read the whole site with its qualifiers, stopping before the order.

    Keep the same spelling for a compact B2 action and the unedited heading.
    Parentheses inside a name belong to that name, unlike a closing wrapper.
    """
    prefix = _ORDER.split(text, 1)[0].strip().lstrip("[【")
    prefix = re.split(r"[,，;；。|、\]】]", prefix, 1)[0]
    prefix = re.sub(r"[（(][^()（）\n]{1,48}[)）]", lambda m: "".join(m[0].split()), prefix)
    words = prefix.split()
    if not words:
        return ""
    name = words[0]
    for word in words[1:]:
        if not _SITE_QUALIFIER.fullmatch(word):
            break
        name += word
    if name.endswith((")", "）")) and not any(c in name for c in "(（"):
        name = name[:-1]
    return name if labelled or _SITE_TYPE.search(name) else ""


def _project_value(match):
    # Preserve the original one-token contract for plain labels and only
    # extend it when a phase, zone or bracketed part follows the name.
    raw = match[1]
    rest = match.string[match.end(1):match.end(1) + 100]
    if rest.startswith((")", "）")) and not any(c in raw for c in "(（"):
        return raw
    name = _site_name(raw + rest, labelled=True)
    # The marker can touch the project after CJK compaction. Only
    # detach it when followed by an actual code, never in a name alone.
    if (name and raw.startswith(name) and _ORDER.fullmatch(raw[len(name):])
            and re.match(r"[\s:：#【\[]*[A-Z0-9]+[-_][A-Z0-9]+", rest, re.I)):
        return name
    return name if name.startswith(raw) else raw


def _scope(task, headings=()):
    project = (task.get('project_name') or '').strip().casefold()
    path = (task.get('workspace_path') or '').strip().replace('\\', '/').rstrip('/')
    if re.match(r'^[a-z]:/', path, re.I):
        path = path.casefold()
    title = task.get('title') or ''
    labels = set()
    for index, text in enumerate((title, *headings)):
        explicit = {_project_value(m).casefold() for m in _PROJECT.finditer(text)}
        labels.update(explicit)
        if explicit:
            continue
        # A B2 label can push a leading site into the action half. Retain
        # independent heading evidence even when only one sibling was renamed.
        # Do not turn incidental sites in ordinary follow-ups into project switches.
        if index and not _ORDER.search(text):
            continue
        parts = text.split(' · ', 1) if _ORDER.search(text) else (text,)
        for part in parts:
            # Read the entire first token, including phase, zone and internal
            # hyphens. The naming engine may have removed the space before 工单.
            if site := _site_name(part):
                labels.add(site.casefold())
    if project and project != '未归类工作区':  # tasks.project_name schema default
        compact = _site_name(project, labelled=True)
        labels.add(compact if compact == ''.join(project.split()) else project)
    return (next(iter(labels), ''), path) if len(labels) <= 1 else None


def _order_match(code, scope):
    key = json.dumps([scope, code], ensure_ascii=False) if any(scope) else code
    return 'ticket:' + hashlib.sha256(key.encode()).hexdigest()[:24], 'ticket:' + code


def _resolve(catalog, text, paths, scope, *, prior=None, title_match=None, first_turn=False):
    """Use the same identity precedence for title and turn. Never infer an
    order from a quoted line in the body. Pins and heartbeat routing are explicit."""
    wid, hit = catalog.match(text, paths)
    if hit.startswith('pin:'):
        return wid, hit
    if title_match and title_match[1].startswith('pin:'):
        return title_match
    code = _order_hint(text.partition('\n')[0])
    if scope is None or code == '':
        return PENDING, 'ambiguous order'
    if code:
        # On the first turn a disagreeing title is conflicting evidence.
        # A later explicit order instead starts a fresh segment.
        if first_turn:
            title_hit = title_match[1]
            if title_hit == 'ambiguous order' or (title_hit.startswith('ticket:') and title_hit != 'ticket:' + code):
                return PENDING, 'ambiguous order'
        return _order_match(code, scope)
    if prior and (prior[1].startswith('ticket:') or prior[1] == 'ambiguous order'):
        return prior
    if wid == PENDING:
        return prior or (wid, hit)
    if any(scope) and catalog.shipped:
        # A broad classification (e.g. engineering) is not a work identity.
        return PENDING, 'category:' + wid
    return wid, hit


def _timeline(tid, task, turns, events, catalog):
    title = task.get('title') or ''
    meta = [v for v in (task.get('workspace_path'), task.get('project_name')) if v]
    scope = _scope(task, (t['text'].partition('\n')[0] for t in turns))
    fallback, anchor = _resolve(catalog, title, meta, scope)
    if not turns and HEART.search(title):
        fallback, anchor = HEARTBEAT, 'heartbeat:title'
    records = []
    steps = [(int(step), e['_ts']) for e in events if (step := e['event_id'].rsplit(':', 1)[-1]).isdigit()
             and e['event_id'].startswith('agy:')]
    steps.sort()
    step_numbers = [a for a, _ in steps]
    current = fallback, anchor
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
            prior = (fallback, anchor) if current[0] == HEARTBEAT else current
            wid, hit = _resolve(catalog, text, paths, scope, prior=prior,
                                title_match=(fallback, anchor), first_turn=not records)
        current = wid, hit
        records.append((t, wid, hit, text, turn.get('locator', ''), ' '.join(paths), step))
    records.sort(key=lambda r: r[0])
    runs = [(wid, list(g)) for wid, g in groupby(records, key=lambda r: r[1])]
    slices = []
    for i, (wid, group) in enumerate(runs):
        t, _, hit, snippet, locator, _, step = group[0]
        if wid == PENDING:
            # A run of adjacent pending turns is one slice. A weak first turn
            # cannot mask a later conflict and re-enable similarity grouping.
            hit = next((r[2] for r in group if r[2] == 'ambiguous order' or r[2].startswith('category:')), hit)
        # Suppress an isolated mention only. A quick return must not erase an
        # explicit detour or attach the returning work to that detour.
        if slices and wid != HEARTBEAT and slices[-1].work != HEARTBEAT and len(group) == 1:
            prior = runs[i-1][1][-1][0]
            sandwich = i+1 < len(runs) and runs[i+1][0] == slices[-1].work and runs[i+1][1][0][0]-t <= 180
            returning = i >= 2 and wid == runs[i-2][0] and slices[-1].work == runs[i-1][0]
            independent = (hit.startswith(('path:', 'pin:', 'ticket:', 'category:')) or hit == 'ambiguous order'
                           or _PIVOT.search(snippet)
                           or (hit.startswith('entity:') and _ACTION.search(snippet)))
            if not independent and not returning and (sandwich or t-prior < 180):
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
    line = Timeline(slices, scope)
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
            for s in line.slices if s.work == PENDING and s.events
            and s.anchor != 'ambiguous order' and not s.anchor.startswith('category:')]
    # A shared project directory alone cannot corroborate a shared task.
    counts = [_terms((' '.join(s.evidence) if s.turns else s.snippet)[:3200]) for s in docs]
    # A generic shared suffix is weak evidence if the subject of two titles
    # differs. Turn-based matches continue to use the body evidence.
    scopes = [timelines[s.tid].scope for s in docs]
    subjects = [next(iter(c), '') if not s.turns else '' for s, c in zip(docs, counts)]
    df = Counter(term for c in counts for term in c)
    postings, groups, membership = defaultdict(list), defaultdict(list), {}
    for i, c in enumerate(counts):
        vec = {k: (1+math.log(v))*(1+math.log((1+len(docs))/(1+df[k]))) for k, v in c.items()
               if len(docs) < 10 or df[k] <= max(3, len(docs)*0.6)}
        norm = math.sqrt(sum(x*x for x in vec.values())) or 1
        dots, shared = Counter(), Counter()
        for k, x in vec.items():
            for j, y in postings[scopes[i], k]:
                if subjects[i] and subjects[j] and subjects[i] != subjects[j]:
                    continue
                dots[j] += x/norm*y
                shared[j] += 1
            postings[scopes[i], k].append((i, x/norm))
        # Deterministic complete-link admission. A bridge window matching two
        # subjects cannot pull mutually unrelated windows into the same group.
        scores = {j: score for j, score in dots.items()
                  if docs[i].tid != docs[j].tid and shared[j] >= 2 and score >= 0.38}
        candidates = {membership[j] for j in scores}
        eligible = [(min(scores[j] for j in groups[g]), -g) for g in candidates
                    if all(j in scores for j in groups[g])]
        group = -max(eligible)[1] if eligible else i
        groups[group].append(i)
        membership[i] = group
    names = {}
    for tid, line in timelines.items():
        if tid in parents:
            continue
        if line.scope is None:
            continue
        project, _ = line.scope
        for s in line.slices:
            if s.anchor.startswith('ticket:'):
                names[s.work] = ' · '.join(filter(None, (project, '工单 ' + s.anchor[7:])))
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
