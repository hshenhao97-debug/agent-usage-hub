"""Read-only source adapters. An explicit sources mapping disables all other discovery.

Cache entries are caller-owned, keyed by absolute filename and checked against size/mtime.
Only compact attribution evidence and a resumable cursor persist, never raw messages.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..adapters.kimi import resolve_kimi_work_home

HEART = re.compile(r'<heartbeat\b|\[心跳巡检\]|醒来原因\s*[：:]\s*(?:闹钟到点|空闲唤醒|定时唤醒)|\b(?:automation_id|scheduled_job_id)\b', re.I)
PATH = re.compile(r'''(?:[A-Za-z]:[\\/]|(?<![\w:/])/)[^\s"'<>|,;，。；）)\]]{1,240}''')
TITLE_REF = re.compile(r'(?:协作消息〔|协作桥\s*|dispatch\s*[:#]\s*)([0-9a-f]{6,64})', re.I)
NOISE = re.compile(r'<(environment_context|system-reminder|ADDITIONAL_METADATA|system|hana_reference)\b[^>]*>.*?</\1>|\[hana_reference\].*?\[/hana_reference\]', re.I | re.S)


@contextmanager
def sqlite_snapshot(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True,
                                 isolation_level=None, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        try:
            yield conn
        finally:
            conn.execute('ROLLBACK')


def timestamp(v):
    if v is None or v == '':
        return None
    if isinstance(v, (int, float)):
        return v / 1000 if abs(v) >= 1e11 else float(v)
    try:
        dt = datetime.fromisoformat(str(v).replace('Z', '+00:00'))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OverflowError):
        return None


def discover_sources():
    h = Path.home()
    roots = {k: Path(os.getenv(env) or h / default) for k, env, default in (
        ('antigravity', 'ANTIGRAVITY_HOME', '.gemini/antigravity'), ('codex', 'CODEX_HOME', '.codex'),
        ('claude', 'CLAUDE_CONFIG_DIR', '.claude'), ('hanako', 'HANA_HOME', '.hanako'),
        ('kimi-code', 'KIMI_CODE_HOME', '.kimi-code'))}
    roots['kimi-work'] = resolve_kimi_work_home()
    if b := os.getenv('AGENT_BRIDGE_DIR'):
        roots['bridge'] = Path(b)
    return roots


def _text(v):
    if isinstance(v, list):
        return ' '.join(b['text'] for b in v if isinstance(b, dict) and isinstance(b.get('text'), str)
                        and b.get('type') in (None, 'text', 'input_text'))
    return v if isinstance(v, str) else ''


def _paths(value, *, field=''):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _paths(v, field=k)
    elif isinstance(value, list):
        for v in value:
            yield from _paths(v)
    elif isinstance(value, str):
        if field in ('file_path', 'path', 'cwd', 'target_file', 'TargetFile', 'AbsolutePath'):
            yield value[:240]
        else:
            yield from PATH.findall(value[:4096])[:8]


def _tool_calls(obj, payload, msg):
    if obj.get('type') == 'PLANNER_RESPONSE':
        for tc in obj.get('tool_calls') or []:
            if isinstance(tc, dict):
                yield tc
    if obj.get('type') == 'response_item' and payload.get('type') == 'function_call':
        yield payload
    if obj.get('type') != 'assistant' and msg.get('role') != 'assistant':
        return
    blocks = msg.get('content')
    if isinstance(blocks, list):
        yield from (b for b in blocks if isinstance(b, dict) and b.get('type') in ('tool_use', 'toolUse', 'toolCall'))


def _consume(state, obj, platform, path, line):
    typ = obj.get('type')
    msg = obj.get('message') or {}
    payload = obj.get('payload') or {}
    if not isinstance(msg, dict) or not isinstance(payload, dict):
        return
    ts = timestamp(obj.get('timestamp') or obj.get('created_at') or obj.get('time'))
    body = None
    if platform == 'hanako' and typ == 'session' and obj.get('cwd'):
        state['cwd'] = str(obj['cwd'])[:240]
    if platform == 'codex':
        if typ == 'session_meta':
            state['sid'] = payload.get('id') or state['sid']
        if typ in ('session_meta', 'turn_context') and payload.get('cwd'):
            state['cwd'] = str(payload['cwd'])[:240]
        if typ == 'response_item' and payload.get('role') == 'user':
            body = payload.get('content')
    elif platform == 'antigravity' and typ == 'USER_INPUT':
        body = obj.get('content')
    elif platform == 'claude':
        state['sid'] = obj.get('sessionId') or state['sid']
        if obj.get('cwd'):
            state['cwd'] = str(obj['cwd'])[:240]
        if typ == 'user' and not obj.get('isMeta'):
            body = msg.get('content')
    elif platform == 'hanako' and typ == 'message' and msg.get('role') == 'user':
        body = msg.get('content')
    elif platform.startswith('kimi'):
        if typ == 'turn.prompt':
            body = obj.get('input')
        elif typ == 'agent.message.appended':
            nested = msg.get('message', msg)
            if isinstance(nested, dict) and nested.get('role') == 'user':
                body = nested.get('content')

    if body is not None:
        raw = _text(body)
        request = re.search(r'<USER_REQUEST>(.*?)</USER_REQUEST>', raw, re.S | re.I)
        clean = ' '.join(NOISE.sub(' ', request[1] if request else raw).split())
        if clean and not clean.startswith('# AGENTS.md instructions'):
            heart = bool(HEART.search(clean[:400]))
            state['turns'].append(dict(ts=ts, step_index=obj.get('step_index'), text=clean[:600],
                paths=list(dict.fromkeys(PATH.findall(clean) + ([state['cwd']] if state['cwd'] else [])))[:12],
                op_mode='heartbeat' if heart else 'work', locator=f'{path.name}:L{line}'))

    for tool in _tool_calls(obj, payload, msg):
        args = tool.get('args') or tool.get('arguments') or tool.get('input') or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                pass
        if state['turns']:
            turn = state['turns'][-1]
            turn['paths'] = list(dict.fromkeys([*turn['paths'], *_paths(args)]))[:12]
        name = str(tool.get('name', ''))
        if platform == 'antigravity' and ('ask_agent' in name or ('call_mcp_tool' in name and
                isinstance(args, dict) and 'ask_agent' in str(args.get('ToolName') or args.get('tool_name') or args.get('tool') or ''))):
            if ts is not None:
                state['calls'].append((tool.get('id') or tool.get('call_id'), ts))

    # Compact and full transcripts may contain opposite halves of the same call.
    # Store only IDs from structured result records, never IDs in user/assistant prose.
    if platform == 'antigravity' and ts is not None and typ in (
            'TOOL_RESULT', 'TOOL_RESPONSE', 'TOOL_CALL_RESULT', 'FUNCTION_RESULT', 'MCP_TOOL_RESULT', 'MCP_TOOL_RESPONSE'):
        name = str(obj.get('tool_name') or obj.get('name') or '')
        if name and 'ask_agent' not in name and 'call_mcp_tool' not in name:
            return
        raw = json.dumps(obj.get('result') or obj.get('content') or obj.get('output'), ensure_ascii=False).replace('\\"', '"')
        fields = 'task_id|request_id|id' if '"origin"' in raw else 'task_id|request_id'
        for ref in re.findall(rf'"(?:{fields})"\s*:\s*"([a-f0-9]{{10,64}})"', raw, re.I):
            state['receipts'].append((ref.lower(), ts, obj.get('tool_call_id') or obj.get('call_id')))


def _signature(f, size):
    """Detect rotation/replacement on growth without rereading the previous full file."""
    f.seek(0)
    head = f.read(min(192, size))
    f.seek(max(0, size - 192))
    return hashlib.sha256(head + f.read(min(192, size))).hexdigest()


def _scan(path, platform, sid, cache):
    st = path.stat()
    key = str(path.absolute())
    prev = cache.get(key, {})
    same_file = (prev.get('inode'), prev.get('platform')) == (st.st_ino, platform)
    if same_file and (prev['mtime_ns'], prev['size']) == (st.st_mtime_ns, st.st_size):
        return prev
    with path.open('rb') as f:
        if same_file and st.st_size > prev['size'] and _signature(f, prev['size']) == prev['signature']:
            # Do not mutate a previously returned snapshot. Reparse at most one
            # unterminated final line: it may have been a valid row or a torn write.
            state = {**prev, 'turns': list(prev['turns']), 'receipts': list(prev['receipts']), 'calls': list(prev['calls'])}
            if tail := state.pop('tail', None):
                state.update(tail['cursor'])
                del state['turns'][tail['turns']:]
                del state['receipts'][tail['receipts']:]
                del state['calls'][tail['calls']:]
                if state['turns']:
                    state['turns'][-1] = tail['last_turn']
            if state['turns']:
                state['turns'][-1] = dict(state['turns'][-1])
        else:
            state = dict(platform=platform, sid=sid, cwd='', turns=[], receipts=[], calls=[],
                         offset=0, line=0, malformed=0)
        f.seek(state['offset'])
        while state['offset'] < st.st_size:
            raw = f.readline(st.st_size - state['offset'])
            if not raw:
                break
            if not raw.endswith(b'\n'):
                fields = ('sid', 'cwd', 'offset', 'line', 'malformed')
                state['tail'] = dict(cursor={k: state[k] for k in fields}, turns=len(state['turns']),
                                     receipts=len(state['receipts']), calls=len(state['calls']), last_turn=dict(state['turns'][-1]) if state['turns'] else None)
            state['offset'] += len(raw)
            state['line'] += 1
            try:
                obj = json.loads(raw)
            except (ValueError, UnicodeError):
                state['malformed'] += 1
                continue
            if isinstance(obj, dict):
                _consume(state, obj, platform, path, state['line'])
        state.update(size=st.st_size, mtime_ns=st.st_mtime_ns, inode=st.st_ino, signature=_signature(f, st.st_size))
    cache[key] = state
    return state


def _manifest(root):
    db = root / 'session-manifest.db'
    if not db.is_file():
        return {}
    with sqlite_snapshot(db) as conn:
        return {r[0]: Path(r[1]) for r in conn.execute('SELECT session_id,current_locator_path FROM session_manifests') if r[1]}


def _sources(platform, root, manifest):
    if platform == 'hanako':
        for sid, path in manifest.items():
            if path.is_file():
                yield sid, path
        known = set(manifest.values())
        for p in (root / 'sessions').rglob('*.jsonl'):
            if p not in known:
                yield p.stem, p
    elif platform == 'antigravity':
        for p in (root / 'brain').glob('*/.system_generated/logs/transcript*.jsonl'):
            if p.name in ('transcript.jsonl', 'transcript_full.jsonl'):
                yield p.parents[2].name, p
    elif platform == 'codex':
        for folder in ('sessions', 'archived_sessions'):
            for p in (root / folder).rglob('*.jsonl'):
                yield p.stem, p
    elif platform == 'claude':
        for p in (root / 'projects').glob('*/*.jsonl'):
            yield p.stem, p
    elif platform in ('kimi-code', 'kimi-work'):
        for pattern in ('*/wire.jsonl', '*/*/wire.jsonl', '*/agents/main/wire.jsonl', '*/*/agents/main/wire.jsonl'):
            for p in (root / 'sessions').glob(pattern):
                session = p.parents[2] if p.parent.name == 'main' else p.parent
                yield session.name, p
    else:
        raise ValueError(f'unknown source platform: {platform}')


def _normalized(path):
    return str(path).replace('\\', '/').casefold()


def build_bridge_graph(tasks_by_id, mailbox_rows=(), path_to_task=None, receipts=()):
    """Return (child -> edge, designated task IDs). Ambiguous aliases/refs fail closed."""
    aliases = defaultdict(set)
    paths = defaultdict(set)
    for tid in tasks_by_id:
        aliases[tid.partition(':')[2]].add(tid)
    for p, tid in (path_to_task or {}).items():
        paths[_normalized(p)].add(tid)
        paths[_normalized(p).rsplit('/', 1)[-1]].add(tid)

    def resolve(value, platform=None):
        v = str(value or '')
        if not v:
            return None
        if v in tasks_by_id:
            return v
        pp, slash, rest = v.partition('/')
        if slash and f'{pp}:{rest}' in tasks_by_id:
            return f'{pp}:{rest}'
        key = _normalized(v)
        if key in paths or key.rsplit('/', 1)[-1] in paths:
            choices = paths.get(key) or paths[key.rsplit('/', 1)[-1]]
        else:
            raw = v.split(':', 1)[-1]
            if platform and f'{platform}:{raw}' in tasks_by_id:
                return f'{platform}:{raw}'
            choices = aliases.get(raw, set())
        return next(iter(choices)) if len(choices) == 1 else None

    by_ref, by_child, blocked, blocked_refs = defaultdict(list), defaultdict(list), set(), set()
    for row in mailbox_rows:
        ref = str(row['id']).lower()
        child = resolve(row.get('remote'), row.get('target')) or resolve(row.get('locator'), row.get('target'))
        if str(row.get('mode')).lower() == 'designated':
            blocked_refs.add(ref)
            if child:
                blocked.add(child)
        elif str(row.get('mode')).lower() in ('dispatch', 'desktop', 'independent'):
            by_ref[ref[:10]].append(row)
            if child:
                by_child[child].append(row)
    links = {}
    for tid, t in tasks_by_id.items():
        m = TITLE_REF.search(t.get('title') or '')
        ref = m[1].lower()[:10] if m else ''
        if ref and any(r.startswith(ref) for r in blocked_refs):
            blocked.add(tid)
        rows = by_child.get(tid) or [r for r in by_ref.get(ref, []) if not r.get('remote') or resolve(r['remote'], r.get('target')) == tid]
        if not rows and (not ref or ref in by_ref):
            continue
        candidates = set()
        for r in rows or [{}]:
            key = str(r.get('id') or ref).lower()[:10]
            when = timestamp(r.get('created') or t.get('started_at'))
            parent = resolve(r.get('origin'))
            if parent is None:
                hits = {p for rid, p, ts in receipts if rid.startswith(key) and when is not None and abs(ts - when) <= 300}
                parent = hits.pop() if len(hits) == 1 else None
            if parent in tasks_by_id and parent != tid:
                candidates.add((parent, when, key))
        if len(candidates) == 1 and tid not in blocked:
            p, ts, ref = candidates.pop()
            links[tid] = dict(parent_task_id=p, created_ts=ts, bridge_ref=ref)
    return {k: v for k, v in links.items() if k not in blocked}, blocked


def codex_backfill_audit(path, logged_tasks):
    """Opt-in, all-history estimate only. Never invent usage events from thread counters.

    Deduct a fork base only for an unambiguous exact base title within the same cwd.
    This secondary estimate cannot recover the actual token count at fork time.
    """
    with sqlite_snapshot(path) as conn:
        rows = list(conn.execute('SELECT id,title,cwd,tokens_used FROM threads ORDER BY created_at,id'))
    bases = defaultdict(list)
    result = dict(threads=0, raw_tokens=0, fork_deducted_tokens=0, effective_tokens=0)
    for row in rows:
        count = max(0, int(row['tokens_used'] or 0))
        title = (row['title'] or '').strip()
        fork = re.fullmatch(r'(.+?)\s+\(([2-9]|[1-9][0-9]+)\)', title)
        deduct = 0
        if fork:
            candidates = bases[row['cwd'], fork[1]]
            if len(candidates) == 1:
                deduct = min(candidates[0], count)
        elif title:
            bases[row['cwd'], title].append(count)
        if 'codex:' + str(row['id']) not in logged_tasks and count:
            result['threads'] += 1
            result['raw_tokens'] += count
            result['fork_deducted_tokens'] += deduct
            result['effective_tokens'] += count-deduct
    return result


def extract_sources(tasks_by_id, sources=None, source_cache: dict[str, dict] | None = None, *, logged_tasks=()):
    roots = discover_sources() if sources is None else sources
    cache = {} if source_cache is None else source_cache
    turns, paths, receipts, rows, diagnostics = {}, {}, [], [], []
    calls, results = defaultdict(list), defaultdict(list)
    live_files = set()
    backfill = None
    for platform, val in roots.items():
        root = Path(val).expanduser()
        if platform == 'codex_state':
            backfill = codex_backfill_audit(root, logged_tasks)
            continue
        if platform == 'bridge':
            for db in ([root] if root.is_file() else root.rglob('mailbox.sqlite3')):
                with sqlite_snapshot(db) as conn:
                    rows.extend(dict(r) for r in conn.execute('SELECT id,origin,target,mode,locator,created,remote FROM tasks'))
            continue
        manifest = _manifest(root) if platform == 'hanako' else {}
        for sid, path in sorted(_sources(platform, root, manifest)):
            try:
                state = _scan(path, platform, sid, cache)
            except FileNotFoundError:
                diagnostics.append(f'{platform}: source disappeared during scan')
                continue
            live_files.add(str(path.absolute()))
            sid = state['sid']
            if platform in ('kimi-work', 'kimi-code'):
                # The wire directory and the account's native session ID may differ.
                meta = (path.parents[2] if path.parent.name == 'main' else path.parent) / 'state.json'
                if meta.is_file():
                    key = str(meta.absolute())
                    st = meta.stat()
                    item = cache.get(key, {})
                    if (item.get('mtime_ns'), item.get('size')) != (st.st_mtime_ns, st.st_size):
                        data = json.loads(meta.read_text(encoding='utf-8-sig'))
                        item = cache[key] = dict(mtime_ns=st.st_mtime_ns, size=st.st_size, sid=data.get('id') or sid,
                                                cwd=str((data.get('custom') or {}).get('workspacePath') or data.get('cwd') or '')[:240])
                    live_files.add(key)
                    sid = item['sid']
                else:
                    item = {}
            tid = f"{platform}:{sid}"
            if tid not in tasks_by_id:
                continue
            if state['malformed']:
                diagnostics.append(f"{tid}/{path.name}: {state['malformed']} invalid lines")
            paths[str(path)] = tid
            if platform == 'antigravity':
                calls[tid].extend(state['calls'])
                results[tid].extend(state['receipts'])
            # The full transcript is only a fallback for turns; both can contain receipts.
            if state['turns'] and (tid not in turns or path.name == 'transcript.jsonl'):
                if platform.startswith('kimi') and item.get('cwd'):
                    turns[tid] = [dict(t, paths=list(dict.fromkeys([*t['paths'], item['cwd']]))[:12]) for t in state['turns']]
                else:
                    turns[tid] = state['turns']
    for stale in cache.keys() - live_files:
        del cache[stale]
    for tid, replies in results.items():
        by_id = defaultdict(list)
        times = sorted(t for _, t in calls[tid])
        for cid, t in sorted(calls[tid], key=lambda c: c[1]):
            if cid:
                by_id[cid].append(t)
        for ref, ts, cid in replies:
            candidates = by_id[cid] if cid else times
            idx = bisect_right(candidates, ts) - 1
            if idx >= 0 and ts - candidates[idx] <= 120:
                receipts.append((ref, tid, ts))
    links, blocked = build_bridge_graph(tasks_by_id, rows, paths, receipts)
    return dict(unified_turns=turns, bridge_graph=links, designated=sorted(blocked), diagnostics=diagnostics,
                codex_historical_backfill_layer=backfill)
