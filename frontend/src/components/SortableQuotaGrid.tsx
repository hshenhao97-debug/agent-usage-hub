import React, { useEffect, useRef, useState } from 'react';
import { GripVertical } from 'lucide-react';
import { useI18n } from '../i18n';
import { localizeAccountName } from '../i18n/backendText';
import { QuotaAccount } from '../types';
import { QuotaCard } from './QuotaCard';

const orderKey = 'auh_quota_account_order_v1';

function readOrder(): string[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(orderKey) || '[]');
    return Array.isArray(value) ? value.filter((id): id is string => typeof id === 'string') : [];
  } catch {
    return [];
  }
}

interface Props {
  accounts: QuotaAccount[];
  className: string;
  isDark: boolean;
  onCalibrate?: (account: QuotaAccount) => void;
}

interface Drag {
  source: string;
  pointer: number;
  startX: number;
  startY: number;
  x: number;
  y: number;
  moved: boolean;
}

export function SortableQuotaGrid({ accounts, className, isDark, onCalibrate }: Props) {
  const { lang, tr } = useI18n();
  const [saved, setSaved] = useState(readOrder);
  const [target, setTarget] = useState<string | null>(null);
  const [holding, setHolding] = useState<string | null>(null);
  const [movedNotice, setMovedNotice] = useState<{ id: string; rawName: string; pos: number } | null>(null);
  const grid = useRef<HTMLDivElement>(null);
  const drag = useRef<Drag | null>(null);
  const frame = useRef(0);

  useEffect(() => {
    function onStorage(event: StorageEvent) {
      if (event.key === orderKey || event.key === null) setSaved(readOrder());
    }
    window.addEventListener('storage', onStorage);
    return () => {
      window.removeEventListener('storage', onStorage);
      cancelAnimationFrame(frame.current);
    };
  }, []);

  const byId = new Map(accounts.map(account => [account.account_id, account]));
  const ids = [...new Set([...saved.filter(id => byId.has(id)), ...byId.keys()])];

  function move(source: string, destination: string | null) {
    if (!destination || source === destination) return;
    const index = ids.indexOf(destination);
    if (index < 0 || !byId.has(source)) return;
    const next = ids.filter(id => id !== source);
    next.splice(index, 0, source);
    setSaved(next);
    try {
      localStorage.setItem(orderKey, JSON.stringify(next));
    } catch {
      // The current view still supports sorting when browser storage is unavailable.
    }
    setMovedNotice({ id: source, rawName: byId.get(source)?.display_name || source, pos: index + 1 });
  }

  function accountAt(x: number, y: number) {
    const card = document.elementFromPoint(x, y)?.closest<HTMLElement>('[data-quota-account]');
    return card && grid.current?.contains(card) ? card.dataset.quotaAccount || null : null;
  }

  function trackEdge() {
    const active = drag.current;
    if (!active?.moved) return;
    const edge = Math.min(90, window.innerHeight / 5);
    const distance = active.y < edge ? active.y - edge : Math.max(0, active.y - window.innerHeight + edge);
    if (distance) window.scrollBy(0, Math.sign(distance) * Math.min(18, Math.ceil(Math.abs(distance) / 4)));
    setTarget(accountAt(active.x, active.y));
    frame.current = requestAnimationFrame(trackEdge);
  }

  function endDrag() {
    cancelAnimationFrame(frame.current);
    drag.current = null;
    setTarget(null);
    setHolding(null);
  }

  return (
    <div ref={grid} className={className}>
      {ids.map((id, index) => {
        const account = byId.get(id)!;
        const accountName = localizeAccountName(account.display_name, account.account_id, lang);
        const handle = (
          <button
            type="button"
            aria-label={tr('调整{name}顺序', 'Reorder {name}', { name: accountName })}
            title={tr('拖动排序，或用方向键移动', 'Drag to reorder, or use arrow keys')}
            className="inline-flex h-7 w-7 shrink-0 touch-none select-none items-center justify-center rounded text-slate-500 hover:bg-slate-500/15 hover:text-sky-500 focus-visible:outline-sky-500 cursor-grab active:cursor-grabbing"
            onPointerDown={event => {
              if (event.button !== 0 || !event.isPrimary || drag.current) return;
              event.currentTarget.setPointerCapture(event.pointerId);
              drag.current = { source: id, pointer: event.pointerId, startX: event.clientX, startY: event.clientY,
                x: event.clientX, y: event.clientY, moved: false };
            }}
            onPointerMove={event => {
              const active = drag.current;
              if (!active || active.pointer !== event.pointerId) return;
              active.x = event.clientX;
              active.y = event.clientY;
              if (!active.moved && Math.hypot(active.x - active.startX, active.y - active.startY) >= 4) {
                active.moved = true;
                setHolding(id);
                trackEdge();
              }
            }}
            onPointerUp={event => {
              const active = drag.current;
              if (active?.pointer !== event.pointerId) return;
              if (active.moved) move(active.source, accountAt(event.clientX, event.clientY));
              endDrag();
            }}
            onLostPointerCapture={event => {
              if (drag.current?.pointer === event.pointerId) endDrag();
            }}
            onPointerCancel={endDrag}
            onKeyDown={event => {
              if (event.key === 'Escape') { endDrag(); return; }
              if (!grid.current || !event.key.startsWith('Arrow')) return;
              const columns = getComputedStyle(grid.current).gridTemplateColumns.split(' ').length;
              const steps: Record<string, number> = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -columns, ArrowDown: columns };
              event.preventDefault();
              move(id, ids[index + steps[event.key]] || null);
            }}
          >
            <GripVertical className="h-4 w-4" aria-hidden="true" />
          </button>
        );
        return (
          <div key={id} data-quota-account={id}
            className={`grid min-w-0 rounded-xl ${holding === id ? 'opacity-60' : target === id ? 'ring-2 ring-sky-500' : ''}`}>
            <QuotaCard account={account} isDark={isDark} onCalibrate={onCalibrate} reorderHandle={handle} />
          </div>
        );
      })}
      <span role="status" className="sr-only">
        {movedNotice
          ? tr('{name}已移至第 {pos} 位', '{name} moved to position {pos}', {
              name: localizeAccountName(movedNotice.rawName, movedNotice.id, lang),
              pos: movedNotice.pos,
            })
          : ''}
      </span>
    </div>
  );
}
