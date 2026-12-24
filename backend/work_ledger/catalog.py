"""Trusted local rules. The shipped catalog is only a fallback, never a personal registry."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

PENDING = 'unclassified-pool'
HEARTBEAT = 'system-heartbeat'


def hub_dir(data_dir=None) -> Path:
    return Path(data_dir or os.getenv('AGENT_USAGE_HUB_DATA_DIR') or Path.home() / '.agent-usage-hub').expanduser()


def read_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding='utf-8-sig')) or {}
    if not isinstance(data, dict):
        raise ValueError(f'expected YAML mapping in {path.name}')
    return data


@dataclass(frozen=True)
class Catalog:
    items: dict
    rules: tuple
    pins: tuple
    off_ledger_subscriptions: tuple
    shipped: bool = False

    def match(self, text, paths):
        path_text = '\n'.join(paths)
        blob = path_text + '\n' + text
        for regex, work in reversed(self.pins):
            if m := regex.search(blob):
                return work, 'pin:' + m[0][:80]
        best = None
        for work, priority, path_rx, body_rx in self.rules:
            path = next((m for rx in path_rx if (m := rx.search(path_text))), None)
            body = [m for rx in body_rx if (m := rx.search(text))]
            if path or body:
                score = (bool(path), priority, len(body))
                if best is None or score > best[0]:
                    best = score, work, ('path:' + path[0] if path else 'entity:' + body[0][0])[:90]
        return best[1:] if best else (PENDING, 'no rule match')


def compile_pin(rule):
    return re.compile(rule['keyword'], re.I), rule['target_work_id']


def load_catalog(data_dir=None, *, pin_rules=(), off_ledger_subscriptions=()) -> Catalog:
    """Sidecar callers inject ordered pin rows (last hit wins) and optional fee configs.

    Off-ledger rows use account_id and the shared billing kernel's fee/period fields.
    Their cash is displayed separately and never becomes event cost.
    """
    path = hub_dir(data_dir) / 'work_catalog.yaml'
    shipped = not path.is_file()
    data = read_yaml(Path(__file__).with_name('work_catalog.default.yaml') if shipped else path)
    items, rules = {}, []
    for item in data.get('work_items', []):
        wid = item['work_id']
        if wid in items:
            raise ValueError(f'duplicate work_id: {wid}')
        items[wid] = item.get('name') or wid
        rules.append((wid, int(item.get('priority', 0)),
                      tuple(re.compile(p, re.I) for p in item.get('path_patterns', [])),
                      tuple(re.compile(p, re.I) for p in item.get('content_patterns', []))))
    pins = tuple(compile_pin(r) for r in (*data.get('pin_rules', []), *pin_rules) if r.get('active', True))
    external = {r['account_id']: r for r in (*data.get('off_ledger_subscriptions', []), *off_ledger_subscriptions)}
    return Catalog(items, tuple(rules), pins, tuple(external.values()), shipped=shipped)
