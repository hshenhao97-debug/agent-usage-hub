import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  ArrowRightLeft,
  Briefcase,
  CheckCircle2,
  Clock,
  ExternalLink,
  GitBranch,
  GitMerge,
  History,
  Layers,
  Pencil,
  Pin,
  RefreshCw,
  Scissors,
  Search,
  Undo2,
  X,
} from 'lucide-react';
import { apiGet, apiPost, isAbortError } from '../api';
import {
  agentLabel,
  fmtActiveDuration,
  fmtCost,
  fmtDateTime,
  fmtTokens,
} from '../format';
import {
  WorkLedgerItemDetailResponse,
  WorkLedgerOverrideItem,
  WorkLedgerResponse,
  WorkLedgerSegment,
  WorkLedgerWorkItem,
} from '../types';

export interface WorkLedgerViewProps {
  startDate: string;
  endDate: string;
  refreshSeq: number;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
  onSelectTask?: (taskId: string) => void;
}

function makeIdempotencyKey(prefix: string): string {
  return `${prefix}:${Date.now()}:${Math.random().toString(36).slice(2, 10)}`;
}

function sectorDisplay(sec?: string | null): string {
  if (!sec || sec === 'Unclassified') return '待归类';
  if (sec === 'General') return '常规事项';
  return sec;
}

function itemTitleDisplay(title?: string | null, isUnclassified?: boolean): string {
  if (!title || title === 'Unclassified') return isUnclassified ? '待归类事项' : '未命名项目';
  return title;
}

function isoToLocalDateTimeInput(iso?: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatMatchedAnchor(raw?: string | null): string {
  if (!raw) return '';
  const s = raw.trim();
  const isParent = s.startsWith('bridge:') || s.includes(':parent:') || s.startsWith('parent:');
  const entityMatch = s.match(/(?:^|:)(?:entity|keyword|kw|pattern):([^:]+)$/i);
  if (entityMatch && entityMatch[1]) {
    const val = entityMatch[1].trim();
    return isParent ? `承接父任务（匹配关键词「${val}」）` : `匹配关键词「${val}」`;
  }
  const pathMatch = s.match(/(?:^|:)(?:path|dir|workspace|project):(.+)$/i);
  if (pathMatch && pathMatch[1]) {
    const val = pathMatch[1].trim();
    return isParent ? `承接父任务（匹配目录「${val}」）` : `匹配目录「${val}」`;
  }
  if (s.startsWith('override:') || s.startsWith('manual:')) {
    return '手动调整归类';
  }
  if (s.startsWith('catalog:') || s.startsWith('rule:')) {
    const cleaned = s.replace(/^(catalog|rule):/i, '').trim();
    return cleaned ? `匹配项目规则（${cleaned}）` : '匹配预设项目规则';
  }
  if (isParent) {
    return '承接跨助手父任务归属';
  }
  // Strip any internal agent prefixes or UUIDs so raw IDs never leak
  const parts = s
    .split(':')
    .map((p) => p.trim())
    .filter(
      (p) =>
        p &&
        !/^(native|bridge|codex|claude|hanako|antigravity|kimi|kimi-work|kimi-code|task|seg|work|entity|rule|auto)$/i.test(p) &&
        !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(p) &&
        !/^[0-9a-f]{12,}$/i.test(p)
    );
  if (parts.length > 0) {
    return `匹配特征「${parts[parts.length - 1]}」`;
  }
  return '按会话上下文自动归类';
}

function overrideActionLabel(action: string): string {
  const m: Record<string, string> = {
    merge_work: '合并项目',
    rename_work: '修改名称/板块',
    reassign_segment: '移动记录',
    split_session: '切分会话',
    pin_rule: '保存归类规则',
    undo: '撤销调整',
  };
  return m[action] || '手动调整';
}

function formatOverrideSummary(ov: WorkLedgerOverrideItem, titleById: Map<string, string>): string {
  const p = ov.payload || {};
  const labelOf = (wid?: string, fallbackTitle?: string) => {
    if (fallbackTitle) return fallbackTitle;
    if (wid && titleById.has(wid)) return titleById.get(wid)!;
    return wid ? '目标项目' : '—';
  };
  switch (ov.action) {
    case 'merge_work':
      return `将「${labelOf(p.source_work_id)}」并入「${labelOf(p.target_work_id, p.target_title)}」`;
    case 'rename_work': {
      const parts: string[] = [];
      if (p.title) parts.push(`名称改为「${p.title}」`);
      if (p.sector) parts.push(`板块改为「${sectorDisplay(p.sector)}」`);
      return parts.join('，') || '更新项目信息';
    }
    case 'reassign_segment':
      return `移动会话记录至「${labelOf(p.target_work_id, p.target_title)}」`;
    case 'split_session':
      return `按时间点 ${fmtDateTime(p.split_at)} 切分会话${p.after_work_id ? `，后半段归至「${labelOf(p.after_work_id)}」` : ''}`;
    case 'pin_rule':
      return `关键词「${p.pattern || '—'}」自动归入「${labelOf(p.work_id, p.title)}」`;
    case 'undo':
      return '撤销先前的一条手动调整';
    default:
      return '已执行归属调整';
  }
}

export const WorkLedgerView: React.FC<WorkLedgerViewProps> = ({
  startDate,
  endDate,
  refreshSeq,
  currency,
  fx,
  isDark,
  onSelectTask,
}) => {
  const [data, setData] = useState<WorkLedgerResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [err, setErr] = useState('');
  const [notice, setNotice] = useState('');

  const [sectorFilter, setSectorFilter] = useState<string>('all');
  const [monthFilter, setMonthFilter] = useState<string>('all');
  const [search, setSearch] = useState<string>('');
  const [sortBy, setSortBy] = useState<'total_cash_usd' | 'equiv_api_usd' | 'total_tokens' | 'active_duration_ms'>('total_cash_usd');
  const [checkedItemsMap, setCheckedItemsMap] = useState<Record<string, WorkLedgerWorkItem>>({});
  const [onlyChecked, setOnlyChecked] = useState(false);
  const [batchMode, setBatchMode] = useState<'none' | 'merge' | 'rename'>('none');
  const [mergeTargetWorkId, setMergeTargetWorkId] = useState('');
  const [mergeNewTitle, setMergeNewTitle] = useState('');
  const [mergeNewSector, setMergeNewSector] = useState('');
  const [renameTitleInput, setRenameTitleInput] = useState('');
  const [renameSectorInput, setRenameSectorInput] = useState('');

  const [selectedWorkId, setSelectedWorkId] = useState<string | null>(null);
  const [detail, setDetail] = useState<WorkLedgerItemDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [includeEvidence, setIncludeEvidence] = useState(false);
  const [checkedSegIds, setCheckedSegIds] = useState<string[]>([]);
  const [batchSegOpen, setBatchSegOpen] = useState(false);
  const [batchSegTargetId, setBatchSegTargetId] = useState('');
  const [batchSegNewTitle, setBatchSegNewTitle] = useState('');
  const [batchSegSector, setBatchSegSector] = useState('');
  const [overridesList, setOverridesList] = useState<WorkLedgerOverrideItem[]>([]);
  const [showOverrides, setShowOverrides] = useState(false);

  // Override action states inside drawer
  const [actionBusy, setActionBusy] = useState(false);
  const [actionErr, setActionErr] = useState('');
  const [reassignTargetSeg, setReassignTargetSeg] = useState<WorkLedgerSegment | null>(null);
  const [reassignWorkId, setReassignWorkId] = useState('');
  const [reassignNewTitle, setReassignNewTitle] = useState('');
  const [reassignSector, setReassignSector] = useState('');
  const [splitTargetSeg, setSplitTargetSeg] = useState<WorkLedgerSegment | null>(null);
  const [splitAtInput, setSplitAtInput] = useState('');
  const [splitAfterWorkId, setSplitAfterWorkId] = useState('');
  const [pinKeyword, setPinKeyword] = useState('');

  const loadLedger = useCallback(
    (signal?: AbortSignal) => {
      setLoading(true);
      apiGet<WorkLedgerResponse>(
        'api/v1/work-ledger',
        {
          start_date: startDate,
          end_date: endDate,
          sector: sectorFilter === 'all' ? undefined : sectorFilter,
          month: monthFilter === 'all' ? undefined : monthFilter,
          search: search.trim() || undefined,
        },
        { signal }
      )
        .then((res) => {
          setData(res);
          setErr('');
        })
        .catch((ex) => {
          if (!isAbortError(ex)) {
            setErr(ex?.message || '加载工作项目台账失败');
          }
        })
        .finally(() => {
          if (!signal?.aborted) setLoading(false);
        });
    },
    [startDate, endDate, sectorFilter, monthFilter, search]
  );

  useEffect(() => {
    const ac = new AbortController();
    loadLedger(ac.signal);
    return () => ac.abort();
  }, [loadLedger, refreshSeq]);

  const loadItemDetail = useCallback(
    (workId: string, withEvidence = false, signal?: AbortSignal) => {
      setDetailLoading(true);
      setActionErr('');
      apiGet<WorkLedgerItemDetailResponse>(
        `api/v1/work-ledger/items/${encodeURIComponent(workId)}`,
        { start_date: startDate, end_date: endDate, include_evidence: withEvidence },
        {
          signal,
          headers: withEvidence ? { 'X-Work-Ledger-Evidence': '1' } : undefined,
        }
      )
        .then((res) => setDetail(res))
        .catch((ex) => {
          if (!isAbortError(ex)) {
            if (ex?.status === 403 && withEvidence) {
              setIncludeEvidence(false);
              setActionErr('当前未开启对话摘要查看权限，暂仅显示基础记录。');
            } else {
              setActionErr(ex?.message || '加载会话记录失败');
            }
          }
        })
        .finally(() => {
          if (!signal?.aborted) setDetailLoading(false);
        });
    },
    [startDate, endDate]
  );

  useEffect(() => {
    setIncludeEvidence(false);
    setCheckedSegIds([]);
    setBatchSegOpen(false);
  }, [selectedWorkId]);

  // Keep remembered checked items synced with latest metrics when ledger refreshes
  useEffect(() => {
    if (!data?.items) return;
    const latestById = new Map(data.items.map((it) => [it.work_id, it]));
    const isUnfiltered = !search.trim() && sectorFilter === 'all' && monthFilter === 'all';
    setCheckedItemsMap((prev) => {
      const keys = Object.keys(prev);
      if (keys.length === 0) return prev;
      let changed = false;
      const next: Record<string, WorkLedgerWorkItem> = {};
      for (const id of keys) {
        const fresh = latestById.get(id);
        if (fresh) {
          next[id] = fresh;
          if (fresh !== prev[id]) changed = true;
        } else if (!isUnfiltered) {
          next[id] = prev[id];
        } else {
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [data?.items, search, sectorFilter, monthFilter]);

  useEffect(() => {
    if (!selectedWorkId) {
      setDetail(null);
      return;
    }
    const ac = new AbortController();
    loadItemDetail(selectedWorkId, includeEvidence, ac.signal);
    return () => ac.abort();
  }, [selectedWorkId, includeEvidence, loadItemDetail]);

  const loadOverrides = useCallback(() => {
    apiGet<{ overrides: WorkLedgerOverrideItem[] }>('api/v1/work-ledger/overrides')
      .then((res) => setOverridesList(res.overrides || []))
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (showOverrides) loadOverrides();
  }, [showOverrides, loadOverrides]);

  const triggerRefresh = async (full = false) => {
    setRefreshing(true);
    setNotice('');
    try {
      await apiPost('api/v1/work-ledger/refresh', { full });
      setNotice('台账已刷新');
      loadLedger();
      if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      window.setTimeout(() => setNotice(''), 4500);
    } catch (ex: any) {
      setErr(ex?.message || '刷新台账失败');
    } finally {
      setRefreshing(false);
    }
  };

  const submitOverride = async (action: string, payload: Record<string, any>) => {
    if (!data) return;
    setActionBusy(true);
    setActionErr('');
    try {
      await apiPost('api/v1/work-ledger/overrides', {
        action,
        payload,
        expected_revision: data.revision,
        idempotency_key: makeIdempotencyKey(action),
      });
      setReassignTargetSeg(null);
      setSplitTargetSeg(null);
      setPinKeyword('');
      setNotice('调整已保存，台账数据已重新汇总');
      loadLedger();
      if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      if (showOverrides) loadOverrides();
      window.setTimeout(() => setNotice(''), 4500);
    } catch (ex: any) {
      if (ex?.status === 409) {
        setActionErr('台账刚刚有变动，已自动同步最新数据，请确认后再提交。');
        loadLedger();
        if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      } else {
        setActionErr(ex?.message || '保存调整失败');
      }
    } finally {
      setActionBusy(false);
    }
  };

  const undoOverride = async (overrideId: string) => {
    if (!data) return;
    setActionBusy(true);
    setActionErr('');
    try {
      await apiPost(`api/v1/work-ledger/overrides/${encodeURIComponent(overrideId)}/undo`, {
        expected_revision: data.revision,
        idempotency_key: makeIdempotencyKey('undo'),
      });
      setNotice('已撤销调整并还原归属');
      loadLedger();
      if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      loadOverrides();
      window.setTimeout(() => setNotice(''), 4500);
    } catch (ex: any) {
      setActionErr(ex?.message || '撤销失败');
    } finally {
      setActionBusy(false);
    }
  };

  const submitOverridesSequence = async (
    ops: Array<{ action: string; payload: Record<string, any> }>,
    successMsg: string,
    onDone?: () => void
  ) => {
    if (!data || ops.length === 0) return;
    setActionBusy(true);
    setActionErr('');
    let curRev = data.revision;
    let createdWorkId: string | null = null;
    try {
      for (const op of ops) {
        const finalPayload = { ...op.payload };
        if (createdWorkId && finalPayload.__useCreatedTarget) {
          delete finalPayload.__useCreatedTarget;
          finalPayload.target_work_id = createdWorkId;
          delete finalPayload.target_title;
          delete finalPayload.target_sector;
        } else {
          delete finalPayload.__useCreatedTarget;
        }
        const res = await apiPost<{ override_id?: string; revision?: number }>('api/v1/work-ledger/overrides', {
          action: op.action,
          payload: finalPayload,
          expected_revision: curRev,
          idempotency_key: makeIdempotencyKey(op.action),
        });
        if (typeof res?.revision === 'number') {
          curRev = res.revision;
        } else {
          curRev += 1;
        }
        if (!createdWorkId && !finalPayload.target_work_id && res?.override_id) {
          createdWorkId = `work:${res.override_id}`;
        }
      }
      setNotice(successMsg);
      onDone?.();
      loadLedger();
      if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      if (showOverrides) loadOverrides();
      window.setTimeout(() => setNotice(''), 4500);
    } catch (ex: any) {
      if (ex?.status === 409) {
        setActionErr('台账刚刚有更新，已自动重新拉取最新数据，请核对后再试一次。');
        loadLedger();
        if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      } else {
        setActionErr(ex?.message || '保存调整失败');
      }
    } finally {
      setActionBusy(false);
    }
  };

  const sortedItems = useMemo(() => {
    const base = onlyChecked ? Object.values(checkedItemsMap) : [...(data?.items || [])];
    base.sort((a, b) => Number(b[sortBy] || 0) - Number(a[sortBy] || 0));
    return base;
  }, [data?.items, sortBy, onlyChecked, checkedItemsMap]);

  const checkedList = useMemo(() => Object.values(checkedItemsMap), [checkedItemsMap]);
  const checkedCount = checkedList.length;
  const allVisibleChecked =
    sortedItems.length > 0 && sortedItems.every((it) => Boolean(checkedItemsMap[it.work_id]));

  const checkedSummary = useMemo(() => {
    return checkedList.reduce(
      (acc, it) => ({
        cash: acc.cash + (it.total_cash_usd || 0),
        apiCash: acc.apiCash + (it.api_cash_usd || 0),
        subCash: acc.subCash + (it.sub_cash_alloc_usd || 0),
        equiv: acc.equiv + (it.equiv_api_usd || 0),
        tokens: acc.tokens + (it.total_tokens || 0),
        activeMs: acc.activeMs + (it.active_duration_ms || 0),
        segments: acc.segments + (it.segment_count || 0),
      }),
      { cash: 0, apiCash: 0, subCash: 0, equiv: 0, tokens: 0, activeMs: 0, segments: 0 }
    );
  }, [checkedList]);

  const toggleCheckItem = (it: WorkLedgerWorkItem) => {
    setCheckedItemsMap((prev) => {
      const next = { ...prev };
      if (next[it.work_id]) {
        delete next[it.work_id];
      } else {
        next[it.work_id] = it;
      }
      if (Object.keys(next).length === 0) {
        setOnlyChecked(false);
        setBatchMode('none');
      }
      return next;
    });
  };

  const toggleAllVisible = () => {
    if (allVisibleChecked) {
      setCheckedItemsMap((prev) => {
        const next = { ...prev };
        for (const it of sortedItems) delete next[it.work_id];
        if (Object.keys(next).length === 0) {
          setOnlyChecked(false);
          setBatchMode('none');
        }
        return next;
      });
    } else {
      setCheckedItemsMap((prev) => {
        const next = { ...prev };
        for (const it of sortedItems) next[it.work_id] = it;
        return next;
      });
    }
  };

  const openMergePanel = () => {
    const byCash = [...checkedList].sort((a, b) => b.total_cash_usd - a.total_cash_usd);
    const primary = byCash[0];
    setMergeTargetWorkId(primary?.work_id || '');
    setMergeNewTitle('');
    setMergeNewSector(primary?.sector && primary.sector !== 'Unclassified' ? primary.sector : '');
    setBatchMode((m) => (m === 'merge' ? 'none' : 'merge'));
  };

  const openRenamePanel = () => {
    const first = checkedList[0];
    setRenameTitleInput(checkedList.length === 1 ? first?.title || '' : '');
    setRenameSectorInput(first?.sector && first.sector !== 'Unclassified' ? first.sector : '');
    setBatchMode((m) => (m === 'rename' ? 'none' : 'rename'));
  };

  const handleBatchMerge = async () => {
    if (checkedList.length === 0) return;
    const isNew = mergeTargetWorkId === '__new__';
    if (isNew && !mergeNewTitle.trim()) return;
    const targetId = isNew ? `work:merge_${Date.now().toString(36)}` : mergeTargetWorkId;
    if (!targetId) return;
    const sources = checkedList.filter((it) => it.work_id !== targetId);
    if (sources.length === 0) {
      setActionErr('请选择至少一个与目标不同的工作项进行合并。');
      return;
    }
    const ops = sources.map((src, idx) => ({
      action: 'merge_work',
      payload: {
        source_work_id: src.work_id,
        target_work_id: targetId,
        target_title: isNew && idx === 0 ? mergeNewTitle.trim() : undefined,
        target_sector: isNew && idx === 0 ? mergeNewSector.trim() || undefined : undefined,
      },
    }));
    await submitOverridesSequence(ops, `已将 ${sources.length} 个工作项合并归入同一项目`, () => {
      setCheckedItemsMap({});
      setOnlyChecked(false);
      setBatchMode('none');
    });
  };

  const handleBatchRename = async () => {
    if (checkedList.length === 0) return;
    const sec = renameSectorInput.trim();
    const ops = checkedList
      .map((it) => {
        const nextTitle = checkedList.length === 1 ? renameTitleInput.trim() || it.title : it.title;
        return {
          action: 'rename_work',
          payload: {
            work_id: it.work_id,
            title: nextTitle,
            sector: sec || undefined,
          },
        };
      })
      .filter((op) => op.payload.title);
    await submitOverridesSequence(ops, `已更新 ${ops.length} 个工作项的归属信息`, () => {
      setCheckedItemsMap({});
      setOnlyChecked(false);
      setBatchMode('none');
    });
  };

  const handleBatchSegReassign = async () => {
    if (!detail || checkedSegIds.length === 0) return;
    if (!batchSegTargetId && !batchSegNewTitle.trim()) return;
    const segById = new Map(detail.segments.map((s) => [s.segment_id, s]));
    const picked = checkedSegIds.map((id) => segById.get(id)).filter(Boolean) as WorkLedgerSegment[];
    if (picked.length === 0) return;
    const ops = picked.map((seg, idx) => ({
      action: 'reassign_segment',
      payload: {
        segment_id: seg.segment_id,
        root_task_id: seg.root_task_id,
        first_event_id: seg.first_event_id,
        target_work_id: batchSegTargetId || undefined,
        target_title: !batchSegTargetId && idx === 0 ? batchSegNewTitle.trim() : undefined,
        target_sector: !batchSegTargetId && idx === 0 ? batchSegSector.trim() || undefined : undefined,
        __useCreatedTarget: !batchSegTargetId && idx > 0,
      },
    }));
    await submitOverridesSequence(ops, `已将 ${picked.length} 条会话记录批量移至目标项目`, () => {
      setCheckedSegIds([]);
      setBatchSegOpen(false);
      setBatchSegTargetId('');
      setBatchSegNewTitle('');
    });
  };

  const cardCls = isDark
    ? 'border-slate-800 bg-slate-900/75 text-slate-100'
    : 'border-slate-200 bg-white text-slate-900';
  const inputCls = `rounded-lg border px-2.5 py-1.5 text-xs ${
    isDark
      ? 'border-slate-700 bg-slate-950 text-slate-200 placeholder-slate-500'
      : 'border-slate-300 bg-white text-slate-800 placeholder-slate-400'
  }`;

  const totals = data?.totals;
  const titleById = useMemo(
    () => new Map((data?.items || []).map((it) => [it.work_id, itemTitleDisplay(it.title, it.is_unclassified)])),
    [data?.items]
  );

  return (
    <div className="space-y-4">
      {/* Header & Actions */}
      <div className={`flex flex-wrap items-center justify-between gap-3 rounded-2xl border p-4 ${cardCls}`}>
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <Briefcase className="h-4 w-4 text-indigo-400" />
            <h1 className="text-base font-bold">工作项目台账</h1>
            {totals && (
              <span
                className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium whitespace-nowrap ${
                  totals.conservation_ok
                    ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-400'
                    : 'border-rose-500/40 bg-rose-500/15 text-rose-400'
                }`}
                title={
                  totals.conservation_ok
                    ? '各项目汇总金额与账户实付总额核对一致'
                    : '汇总金额与账户实付总额存在偏差，建议刷新核对'
                }
              >
                {totals.conservation_ok ? (
                  <>
                    <CheckCircle2 className="h-3 w-3" />
                    账目已核平
                  </>
                ) : (
                  <>
                    <AlertTriangle className="h-3 w-3" />
                    账目待核对
                  </>
                )}
              </span>
            )}
          </div>
          <p className="mt-1 text-xs text-slate-400">
            按实际工作项目汇总跨助手投入与成本；包月费用按当月各项目用量比例自动分摊，不跨月混算。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setShowOverrides((v) => !v)}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium whitespace-nowrap transition ${
              isDark
                ? 'border-slate-700 bg-slate-800 text-slate-200 hover:bg-slate-700'
                : 'border-slate-300 bg-slate-100 text-slate-700 hover:bg-slate-200'
            }`}
          >
            <History className="h-3.5 w-3.5" />
            调整记录{data?.override_count ? ` (${data.override_count})` : ''}
          </button>
          <button
            type="button"
            onClick={() => void triggerRefresh(false)}
            disabled={refreshing}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white whitespace-nowrap transition hover:bg-indigo-500 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} />
            {refreshing ? '刷新中...' : '刷新台账'}
          </button>
        </div>
      </div>

      {notice && (
        <div className="rounded-xl border border-emerald-500/40 bg-emerald-500/10 px-4 py-2 text-xs text-emerald-300">
          {notice}
        </div>
      )}
      {err && (
        <div className="flex items-center justify-between gap-2 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-2.5 text-xs text-rose-300">
          <span>{err}</span>
          <button
            type="button"
            onClick={() => void triggerRefresh(false)}
            className="shrink-0 rounded bg-rose-500/20 px-2.5 py-1 text-rose-200 hover:bg-rose-500/30"
          >
            重新刷新
          </button>
        </div>
      )}

      {/* 5-Card Reconciliation KPI Strip */}
      {totals && (
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
          <div className={`rounded-xl border p-3.5 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">① 按量 API 实付</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-amber-400">
              {fmtCost(totals.api_cash_usd, currency, fx)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-500">已优先抵扣快到期的赠金额度</div>
          </div>
          <div className={`rounded-xl border p-3.5 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">② 已分摊订阅费</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-violet-400">
              {fmtCost(totals.sub_cash_alloc_usd, currency, fx)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-500">按当月用量比例分摊至各项目</div>
          </div>
          <div className={`rounded-xl border p-3.5 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">③ 未分摊订阅费</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-slate-300">
              {fmtCost(totals.unlogged_sub_gap_usd, currency, fx)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-500">
              {totals.off_ledger_sub_usd > 0
                ? `另有未接入统计的订阅 ${fmtCost(totals.off_ledger_sub_usd, currency, fx)}`
                : '当月无使用记录，未摊入具体项目'}
            </div>
          </div>
          <div className={`rounded-xl border p-3.5 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">实付总支出（①+②+③）</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-emerald-400">
              {fmtCost(totals.total_configured_cash_usd, currency, fx)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-500 tabular-nums">
              {fmtTokens(totals.total_tokens)} · {totals.event_count.toLocaleString()} 次调用
            </div>
          </div>
          <div className={`col-span-2 rounded-xl border p-3.5 lg:col-span-1 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">等效 API 总价值</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-sky-400">
              {fmtCost(totals.equiv_api_usd, currency, fx)}
            </div>
            <div className="mt-0.5 flex items-center justify-between gap-1 text-[10px] text-slate-500 tabular-nums">
              <span>专注 {fmtActiveDuration(totals.active_duration_ms)}</span>
              {totals.fallback_est_usd > 0 && (
                <span className="text-amber-400">含默认估价 {fmtCost(totals.fallback_est_usd, currency, fx)}</span>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Business Sectors Strip */}
      {data && data.sectors.length > 0 && (
        <div className={`rounded-2xl border p-3.5 ${cardCls}`}>
          <div className="mb-2 flex items-center justify-between text-xs font-semibold">
            <span className="inline-flex items-center gap-1.5">
              <Layers className="h-3.5 w-3.5 text-indigo-400" />
              业务板块（点击筛选）
            </span>
            {sectorFilter !== 'all' && (
              <button
                type="button"
                onClick={() => setSectorFilter('all')}
                className="text-[11px] text-indigo-400 hover:underline"
              >
                显示全部板块
              </button>
            )}
          </div>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4">
            {data.sectors.map((sec) => {
              const active = sectorFilter === sec.sector;
              return (
                <button
                  key={sec.sector}
                  type="button"
                  onClick={() => setSectorFilter(active ? 'all' : sec.sector)}
                  className={`rounded-xl border p-2.5 text-left transition ${
                    active
                      ? 'border-indigo-500 bg-indigo-500/15'
                      : isDark
                      ? 'border-slate-800 bg-slate-950/60 hover:border-slate-700'
                      : 'border-slate-200 bg-slate-50 hover:border-slate-300'
                  }`}
                >
                  <div className="truncate text-xs font-semibold">{sectorDisplay(sec.sector)}</div>
                  <div className="mt-1 flex items-baseline justify-between gap-1 tabular-nums">
                    <span className="text-sm font-bold text-emerald-400">
                      {fmtCost(sec.total_cash_usd, currency, fx)}
                    </span>
                    <span className="text-[10px] text-slate-400">{sec.work_count} 项</span>
                  </div>
                  <div className="mt-0.5 flex items-center justify-between text-[10px] text-slate-500 tabular-nums">
                    <span>{fmtTokens(sec.total_tokens)}</span>
                    <span>等效 {fmtCost(sec.equiv_api_usd, currency, fx)}</span>
                  </div>
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Filter & Sort Bar */}
      <div className={`flex flex-wrap items-center gap-2 rounded-xl border p-3 ${cardCls}`}>
        <div className="relative min-w-[200px] flex-1">
          <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-500" />
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="搜索项目名称、板块、任务标题或路径（支持空格多词）..."
            className={`${inputCls} w-full pl-8`}
          />
        </div>
        {data?.months && data.months.length > 0 && (
          <select value={monthFilter} onChange={(e) => setMonthFilter(e.target.value)} className={inputCls}>
            <option value="all">全部月份</option>
            {data.months.map((m) => (
              <option key={m.month} value={m.month}>
                {m.month}
              </option>
            ))}
          </select>
        )}
        <select value={sortBy} onChange={(e) => setSortBy(e.target.value as any)} className={inputCls}>
          <option value="total_cash_usd">按实付现金排序</option>
          <option value="equiv_api_usd">按等效 API 价值排序</option>
          <option value="total_tokens">按 Token 总量排序</option>
          <option value="active_duration_ms">按专注时长排序</option>
        </select>
      </div>

      {/* Work Items: Desktop Table (md+) & Mobile Structured Cards (<md) */}
      <div className={`rounded-2xl border ${cardCls}`}>
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800/70 px-4 py-2.5 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-semibold">
              项目投入明细（共 {sortedItems.length} 项）
            </span>
            {checkedCount > 0 && (
              <button
                type="button"
                onClick={() => setOnlyChecked((v) => !v)}
                className={`rounded-full border px-2 py-0.5 text-[11px] font-medium transition ${
                  onlyChecked
                    ? 'border-indigo-500 bg-indigo-500/20 text-indigo-300'
                    : 'border-slate-700 bg-slate-800/70 text-slate-300 hover:border-indigo-500/50'
                }`}
              >
                {onlyChecked ? `仅看已选 (${checkedCount})` : `已选 ${checkedCount} 项 · 仅看已选`}
              </button>
            )}
          </div>
          {data?.generated_at && (
            <span className="text-[11px] text-slate-400 tabular-nums">
              更新于 {fmtDateTime(data.generated_at)}
            </span>
          )}
        </div>

        {/* Selected Items Totals & Batch Action Bar */}
        {checkedCount > 0 && (
          <div
            className={`space-y-2.5 border-b px-4 py-3 text-xs ${
              isDark ? 'border-indigo-500/30 bg-indigo-500/10' : 'border-indigo-200 bg-indigo-50/70'
            }`}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-3 tabular-nums">
                <span className="font-semibold text-indigo-300">已勾选 {checkedCount} 项合计：</span>
                <span>
                  实付 <strong className="text-emerald-400">{fmtCost(checkedSummary.cash, currency, fx)}</strong>
                </span>
                <span className="text-slate-400">
                  (API {fmtCost(checkedSummary.apiCash, currency, fx)} / 订阅分摊{' '}
                  {fmtCost(checkedSummary.subCash, currency, fx)})
                </span>
                <span>
                  等效 <strong className="text-sky-400">{fmtCost(checkedSummary.equiv, currency, fx)}</strong>
                </span>
                <span className="text-slate-300">{fmtTokens(checkedSummary.tokens)}</span>
                <span className="text-slate-400">专注 {fmtActiveDuration(checkedSummary.activeMs)}</span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  disabled={actionBusy}
                  onClick={openMergePanel}
                  className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                >
                  <GitMerge className="h-3 w-3" />
                  合并所选
                </button>
                <button
                  type="button"
                  disabled={actionBusy}
                  onClick={openRenamePanel}
                  className="inline-flex items-center gap-1 rounded-lg border border-indigo-400/40 bg-indigo-500/15 px-2.5 py-1 text-[11px] font-medium text-indigo-200 hover:bg-indigo-500/25 disabled:opacity-50"
                >
                  <Pencil className="h-3 w-3" />
                  {checkedCount === 1 ? '改名 / 改板块' : '批量改板块'}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setCheckedItemsMap({});
                    setOnlyChecked(false);
                    setBatchMode('none');
                  }}
                  className="rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-300 hover:bg-slate-800"
                >
                  清空勾选
                </button>
              </div>
            </div>

            {actionErr && (
              <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-1.5 text-[11px] text-rose-300">
                {actionErr}
              </div>
            )}

            {batchMode === 'merge' && (
              <div className="flex flex-wrap items-center gap-2 rounded-xl border border-indigo-500/30 bg-slate-950/50 p-2.5">
                <span className="text-[11px] text-indigo-200">并入目标项目：</span>
                <select
                  value={mergeTargetWorkId}
                  onChange={(e) => setMergeTargetWorkId(e.target.value)}
                  className={`${inputCls} min-w-[200px] flex-1`}
                >
                  <option value="__new__">新建项目（右侧输入名称与板块）</option>
                  {(data?.items || []).map((opt) => (
                    <option key={opt.work_id} value={opt.work_id}>
                      {itemTitleDisplay(opt.title, opt.is_unclassified)} ({sectorDisplay(opt.sector)})
                    </option>
                  ))}
                </select>
                {mergeTargetWorkId === '__new__' && (
                  <>
                    <input
                      type="text"
                      value={mergeNewTitle}
                      onChange={(e) => setMergeNewTitle(e.target.value)}
                      placeholder="新项目名称"
                      className={inputCls}
                    />
                    <input
                      type="text"
                      value={mergeNewSector}
                      onChange={(e) => setMergeNewSector(e.target.value)}
                      placeholder="所属板块（可选）"
                      className={inputCls}
                    />
                  </>
                )}
                <button
                  type="button"
                  disabled={
                    actionBusy ||
                    (mergeTargetWorkId === '__new__' ? !mergeNewTitle.trim() : !mergeTargetWorkId)
                  }
                  onClick={() => void handleBatchMerge()}
                  className="rounded-lg bg-emerald-600 px-3 py-1 text-[11px] font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
                >
                  {actionBusy ? '合并中...' : '确认合并'}
                </button>
                <button
                  type="button"
                  onClick={() => setBatchMode('none')}
                  className="rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-400"
                >
                  取消
                </button>
              </div>
            )}

            {batchMode === 'rename' && (
              <div className="flex flex-wrap items-center gap-2 rounded-xl border border-indigo-500/30 bg-slate-950/50 p-2.5">
                {checkedCount === 1 && (
                  <input
                    type="text"
                    value={renameTitleInput}
                    onChange={(e) => setRenameTitleInput(e.target.value)}
                    placeholder="项目新名称"
                    className={`${inputCls} min-w-[180px] flex-1`}
                  />
                )}
                <input
                  type="text"
                  value={renameSectorInput}
                  onChange={(e) => setRenameSectorInput(e.target.value)}
                  placeholder="目标板块（如：产业研究与项目尽调）"
                  list="wl-sector-datalist"
                  className={`${inputCls} min-w-[180px] flex-1`}
                />
                <datalist id="wl-sector-datalist">
                  {(data?.sectors || []).map((s) => (
                    <option key={s.sector} value={sectorDisplay(s.sector)} />
                  ))}
                </datalist>
                <button
                  type="button"
                  disabled={actionBusy || (checkedCount === 1 ? !renameTitleInput.trim() && !renameSectorInput.trim() : !renameSectorInput.trim())}
                  onClick={() => void handleBatchRename()}
                  className="rounded-lg bg-emerald-600 px-3 py-1 text-[11px] font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
                >
                  {actionBusy ? '保存中...' : '确认修改'}
                </button>
                <button
                  type="button"
                  onClick={() => setBatchMode('none')}
                  className="rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-400"
                >
                  取消
                </button>
              </div>
            )}
          </div>
        )}

        {loading && !data ? (
          <div className="py-16 text-center text-xs text-slate-400">正在加载工作项目台账...</div>
        ) : sortedItems.length === 0 ? (
          <div className="py-14 text-center text-xs text-slate-400">
            当前筛选范围暂无项目记录，可点击右上角「刷新台账」生成。
          </div>
        ) : (
          <>
            {/* Desktop Table */}
            <div className="hidden overflow-x-auto md:block">
              <table className="w-full text-left text-xs tabular-nums">
                <thead
                  className={`border-b text-[11px] ${
                    isDark ? 'border-slate-800 text-slate-400' : 'border-slate-200 text-slate-500'
                  }`}
                >
                  <tr>
                    <th className="w-9 py-2.5 pl-4 pr-1">
                      <input
                        type="checkbox"
                        checked={allVisibleChecked}
                        onChange={toggleAllVisible}
                        aria-label="全选当前列表项目"
                        className="h-3.5 w-3.5 cursor-pointer accent-indigo-500"
                      />
                    </th>
                    <th className="py-2.5 pl-1 pr-2">项目 / 板块</th>
                    <th className="px-2 py-2.5">使用助手</th>
                    <th className="px-2 py-2.5 text-right">实付现金</th>
                    <th className="px-2 py-2.5 text-right">API / 订阅分摊</th>
                    <th className="px-2 py-2.5 text-right">等效 API 价值</th>
                    <th className="px-2 py-2.5 text-right">Token</th>
                    <th className="px-2 py-2.5 text-right">专注时长</th>
                    <th className="py-2.5 pl-2 pr-4 text-right">会话 / 协作</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/50">
                  {sortedItems.map((it: WorkLedgerWorkItem) => {
                    const isChecked = Boolean(checkedItemsMap[it.work_id]);
                    const dispTitle = itemTitleDisplay(it.title, it.is_unclassified);
                    return (
                    <tr
                      key={it.work_id}
                      onClick={() => setSelectedWorkId(it.work_id)}
                      className={`cursor-pointer transition ${
                        isChecked
                          ? isDark
                            ? 'bg-indigo-500/15 hover:bg-indigo-500/20'
                            : 'bg-indigo-50 hover:bg-indigo-100/70'
                          : isDark
                          ? 'hover:bg-slate-800/60'
                          : 'hover:bg-slate-50'
                      }`}
                    >
                      <td
                        className="py-2.5 pl-4 pr-1"
                        onClick={(e) => {
                          e.stopPropagation();
                          toggleCheckItem(it);
                        }}
                      >
                        <input
                          type="checkbox"
                          checked={isChecked}
                          onChange={() => {}}
                          aria-label={`勾选 ${dispTitle}`}
                          className="h-3.5 w-3.5 cursor-pointer accent-indigo-500"
                        />
                      </td>
                      <td className="py-2.5 pl-1 pr-2">
                        <div className="flex items-center gap-1.5 font-medium">
                          <span className="max-w-[300px] truncate">{dispTitle}</span>
                          {it.is_unclassified && (
                            <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-300 whitespace-nowrap">
                              待归类
                            </span>
                          )}
                          {(it.fallback_share_pct ?? 0) > 1 && (
                            <span className="rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] text-rose-300 whitespace-nowrap">
                              默认估价 {it.fallback_share_pct!.toFixed(0)}%
                            </span>
                          )}
                        </div>
                        <div className="mt-0.5 text-[10px] text-slate-400">{sectorDisplay(it.sector)}</div>
                      </td>
                      <td className="px-2 py-2.5">
                        <div className="flex flex-wrap gap-1">
                          {it.agents.slice(0, 4).map((ag) => (
                            <span
                              key={ag}
                              className={`rounded px-1.5 py-0.5 text-[10px] ${
                                isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-100 text-slate-700'
                              }`}
                            >
                              {agentLabel(ag)}
                            </span>
                          ))}
                        </div>
                      </td>
                      <td className="px-2 py-2.5 text-right font-semibold text-emerald-400">
                        {fmtCost(it.total_cash_usd, currency, fx)}
                      </td>
                      <td className="px-2 py-2.5 text-right text-[11px] text-slate-400">
                        <span className="text-amber-400">{fmtCost(it.api_cash_usd, currency, fx)}</span>
                        {' / '}
                        <span className="text-violet-300">{fmtCost(it.sub_cash_alloc_usd, currency, fx)}</span>
                      </td>
                      <td className="px-2 py-2.5 text-right text-sky-400">
                        {fmtCost(it.equiv_api_usd, currency, fx)}
                      </td>
                      <td className="px-2 py-2.5 text-right font-medium">{fmtTokens(it.total_tokens)}</td>
                      <td className="px-2 py-2.5 text-right text-slate-300">
                        {fmtActiveDuration(it.active_duration_ms)}
                      </td>
                      <td className="py-2.5 pl-2 pr-4 text-right text-slate-400">
                        {it.segment_count} 条记录{it.bridge_count > 0 ? ` · ${it.bridge_count} 次协作` : ''}
                      </td>
                    </tr>
                  );
                  })}
                </tbody>
              </table>
            </div>

            {/* Mobile Structured Cards (<md) */}
            <div className="divide-y divide-slate-800/60 md:hidden">
              {sortedItems.map((it: WorkLedgerWorkItem) => {
                const isChecked = Boolean(checkedItemsMap[it.work_id]);
                const dispTitle = itemTitleDisplay(it.title, it.is_unclassified);
                return (
                <div
                  key={it.work_id}
                  onClick={() => setSelectedWorkId(it.work_id)}
                  className={`flex cursor-pointer items-start gap-2.5 p-3.5 transition ${
                    isChecked ? 'bg-indigo-500/15' : 'hover:bg-slate-800/40'
                  }`}
                >
                  <div
                    className="pt-0.5"
                    onClick={(e) => {
                      e.stopPropagation();
                      toggleCheckItem(it);
                    }}
                  >
                    <input
                      type="checkbox"
                      checked={isChecked}
                      onChange={() => {}}
                      aria-label={`勾选 ${dispTitle}`}
                      className="h-4 w-4 cursor-pointer accent-indigo-500"
                    />
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="break-words text-sm font-semibold">{dispTitle}</div>
                        <div className="mt-0.5 text-[11px] text-slate-400">{sectorDisplay(it.sector)}</div>
                      </div>
                      <div className="shrink-0 text-right tabular-nums">
                        <div className="text-sm font-bold text-emerald-400">
                          {fmtCost(it.total_cash_usd, currency, fx)}
                        </div>
                        <div className="text-[10px] text-sky-400">
                          等效 {fmtCost(it.equiv_api_usd, currency, fx)}
                        </div>
                      </div>
                    </div>
                    <div className="mt-2 flex flex-wrap items-center justify-between gap-1.5 text-[11px] text-slate-400 tabular-nums">
                      <span>
                        {fmtTokens(it.total_tokens)} · {it.segment_count} 条记录
                        {it.bridge_count > 0 ? ` · ${it.bridge_count} 次协作` : ''}
                      </span>
                      <span>专注 {fmtActiveDuration(it.active_duration_ms)}</span>
                    </div>
                  </div>
                </div>
              );
              })}
            </div>
          </>
        )}
      </div>

      {/* Overrides History Panel */}
      {showOverrides && (
        <div className={`rounded-2xl border p-4 ${cardCls}`}>
          <div className="mb-2 flex items-center justify-between text-xs font-semibold">
            <span className="inline-flex items-center gap-1.5">
              <History className="h-3.5 w-3.5 text-indigo-400" />
              手动调整记录
            </span>
            <button
              type="button"
              onClick={() => setShowOverrides(false)}
              className="rounded p-1 text-slate-400 hover:bg-slate-800"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
          {overridesList.length === 0 ? (
            <div className="py-4 text-center text-xs text-slate-400">暂无手动调整记录</div>
          ) : (
            <div className="space-y-2 text-xs">
              {overridesList.map((ov) => (
                <div
                  key={ov.override_id}
                  className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 ${
                    isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'
                  }`}
                >
                  <div className="min-w-0">
                    <span className="rounded bg-indigo-500/15 px-1.5 py-0.5 text-[10px] font-medium text-indigo-300">
                      {overrideActionLabel(ov.action)}
                    </span>{' '}
                    <span className="text-[11px] text-slate-400 tabular-nums">
                      第 {ov.revision} 次调整 · {fmtDateTime(ov.created_at)}
                    </span>
                    <div className="mt-0.5 truncate text-[11px] text-slate-300">
                      {formatOverrideSummary(ov, titleById)}
                    </div>
                  </div>
                  {!ov.undone && ov.action !== 'undo' && (
                    <button
                      type="button"
                      disabled={actionBusy}
                      onClick={() => void undoOverride(ov.override_id)}
                      className="inline-flex items-center gap-1 rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-300 hover:bg-amber-500/20"
                    >
                      <Undo2 className="h-3 w-3" />
                      撤销
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Segment Drill-Down & Correction Drawer */}
      {selectedWorkId && (
        <div
          className="fixed inset-0 z-50 flex justify-end bg-black/60 backdrop-blur-[2px]"
          onClick={() => setSelectedWorkId(null)}
        >
          <div
            className={`flex h-full w-full max-w-3xl flex-col overflow-hidden border-l shadow-2xl ${
              isDark ? 'border-slate-800 bg-slate-950 text-slate-100' : 'border-slate-200 bg-slate-50 text-slate-900'
            }`}
            onClick={(e) => e.stopPropagation()}
          >
            <div
              className={`flex items-start justify-between gap-3 border-b px-5 py-4 ${
                isDark ? 'border-slate-800 bg-slate-900/80' : 'border-slate-200 bg-white'
              }`}
            >
              <div className="min-w-0">
                <div className="text-[11px] text-indigo-400">{detail ? sectorDisplay(detail.item.sector) : '项目会话明细'}</div>
                <h2 className="mt-0.5 truncate text-base font-bold">
                  {detail ? itemTitleDisplay(detail.item.title, detail.item.is_unclassified) : '项目明细'}
                </h2>
                {detail && (
                  <div className="mt-1 flex flex-wrap items-center gap-3 text-xs text-slate-400 tabular-nums">
                    <span>实付 {fmtCost(detail.item.total_cash_usd, currency, fx)}</span>
                    <span>等效 {fmtCost(detail.item.equiv_api_usd, currency, fx)}</span>
                    <span>{fmtTokens(detail.item.total_tokens)}</span>
                    <span>专注 {fmtActiveDuration(detail.item.active_duration_ms)}</span>
                    <button
                      type="button"
                      onClick={() => setIncludeEvidence((v) => !v)}
                      className={`rounded-md border px-2 py-0.5 text-[11px] font-medium transition ${
                        includeEvidence
                          ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-300'
                          : 'border-slate-700 bg-slate-800/70 text-slate-300 hover:border-indigo-500/50 hover:text-indigo-300'
                      }`}
                    >
                      {includeEvidence ? '收起对话摘要' : '显示对话摘要'}
                    </button>
                  </div>
                )}
              </div>
              <button
                type="button"
                aria-label="关闭抽屉"
                onClick={() => setSelectedWorkId(null)}
                className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-800"
              >
                <X className="h-5 w-5" />
              </button>
            </div>

            <div className="flex-1 space-y-4 overflow-y-auto p-5">
              {actionErr && (
                <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
                  {actionErr}
                </div>
              )}

              {/* Quick Pin Rule Bar */}
              {detail && (
                <div className={`rounded-xl border p-3 text-xs ${cardCls}`}>
                  <div className="flex flex-wrap items-center gap-2">
                    <Pin className="h-3.5 w-3.5 text-indigo-400" />
                    <span className="font-medium">添加自动归类规则：</span>
                    <input
                      type="text"
                      value={pinKeyword}
                      onChange={(e) => setPinKeyword(e.target.value)}
                      placeholder="输入关键词或目录片段，后续自动归入此项目..."
                      className={`${inputCls} min-w-[180px] flex-1`}
                    />
                    <button
                      type="button"
                      disabled={actionBusy || !pinKeyword.trim()}
                      onClick={() =>
                        void submitOverride('pin_rule', {
                          work_id: detail.item.work_id,
                          title: detail.item.title,
                          sector: detail.item.sector,
                          pattern: pinKeyword.trim(),
                        })
                      }
                      className="rounded-lg bg-indigo-600 px-2.5 py-1.5 text-xs font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                    >
                      保存规则
                    </button>
                  </div>
                </div>
              )}

              {detailLoading || !detail ? (
                <div className="py-16 text-center text-xs text-slate-400">正在加载会话明细...</div>
              ) : (
                <div className="space-y-3">
                  {/* Segment Multi-Select Toolbar */}
                  {detail.segments.length > 0 && (
                    <div className={`rounded-xl border px-3 py-2 text-xs ${cardCls}`}>
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <label className="inline-flex cursor-pointer items-center gap-2">
                          <input
                            type="checkbox"
                            checked={
                              detail.segments.length > 0 &&
                              checkedSegIds.length === detail.segments.length
                            }
                            onChange={(e) =>
                              setCheckedSegIds(
                                e.target.checked ? detail.segments.map((s) => s.segment_id) : []
                              )
                            }
                            className="h-3.5 w-3.5 cursor-pointer accent-indigo-500"
                          />
                          <span>
                            {checkedSegIds.length > 0
                              ? `已勾选 ${checkedSegIds.length} / ${detail.segments.length} 条记录`
                              : `勾选会话记录可批量移动（共 ${detail.segments.length} 条）`}
                          </span>
                        </label>
                        {checkedSegIds.length > 0 && (
                          <div className="flex items-center gap-1.5">
                            <button
                              type="button"
                              onClick={() => {
                                setBatchSegOpen((v) => !v);
                                setBatchSegSector(detail.item.sector === 'Unclassified' ? '' : detail.item.sector);
                              }}
                              className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-indigo-500"
                            >
                              <ArrowRightLeft className="h-3 w-3" />
                              批量移动 ({checkedSegIds.length})
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                setCheckedSegIds([]);
                                setBatchSegOpen(false);
                              }}
                              className="rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-400"
                            >
                              取消勾选
                            </button>
                          </div>
                        )}
                      </div>
                      {batchSegOpen && checkedSegIds.length > 0 && (
                        <div className="mt-2 flex flex-wrap items-center gap-2 border-t border-slate-800/70 pt-2">
                          <select
                            value={batchSegTargetId}
                            onChange={(e) => setBatchSegTargetId(e.target.value)}
                            className={`${inputCls} min-w-[180px] flex-1`}
                          >
                            <option value="">新建项目（右侧输入名称）</option>
                            {(data?.items || []).map((opt) => (
                              <option key={opt.work_id} value={opt.work_id}>
                                {itemTitleDisplay(opt.title, opt.is_unclassified)} ({sectorDisplay(opt.sector)})
                              </option>
                            ))}
                          </select>
                          {!batchSegTargetId && (
                            <>
                              <input
                                type="text"
                                value={batchSegNewTitle}
                                onChange={(e) => setBatchSegNewTitle(e.target.value)}
                                placeholder="新项目名称"
                                className={inputCls}
                              />
                              <input
                                type="text"
                                value={batchSegSector}
                                onChange={(e) => setBatchSegSector(e.target.value)}
                                placeholder="所属板块"
                                className={inputCls}
                              />
                            </>
                          )}
                          <button
                            type="button"
                            disabled={actionBusy || (!batchSegTargetId && !batchSegNewTitle.trim())}
                            onClick={() => void handleBatchSegReassign()}
                            className="rounded-lg bg-emerald-600 px-3 py-1 text-[11px] font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
                          >
                            {actionBusy ? '处理中...' : '确认批量移动'}
                          </button>
                        </div>
                      )}
                    </div>
                  )}

                  {detail.segments.map((seg) => {
                    const segChecked = checkedSegIds.includes(seg.segment_id);
                    const anchorText = formatMatchedAnchor(seg.matched_anchor);
                    return (
                    <div
                      key={seg.segment_id}
                      className={`rounded-xl border p-3.5 text-xs ${
                        segChecked ? 'border-indigo-500/60 bg-indigo-500/10' : cardCls
                      }`}
                    >
                      <div className="flex items-start justify-between gap-3">
                        <div className="flex min-w-0 flex-1 items-start gap-2.5">
                          <input
                            type="checkbox"
                            checked={segChecked}
                            onChange={() =>
                              setCheckedSegIds((prev) =>
                                prev.includes(seg.segment_id)
                                  ? prev.filter((id) => id !== seg.segment_id)
                                  : [...prev, seg.segment_id]
                              )
                            }
                            aria-label={`勾选记录 ${seg.title || seg.root_task_id}`}
                            className="mt-1 h-3.5 w-3.5 shrink-0 cursor-pointer accent-indigo-500"
                          />
                          <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="rounded bg-indigo-500/15 px-1.5 py-0.5 text-[10px] font-medium text-indigo-300">
                              {agentLabel(seg.agent_id)}
                            </span>
                            {seg.is_bridge_child && (
                              <span className="inline-flex items-center gap-1 rounded bg-cyan-500/15 px-1.5 py-0.5 text-[10px] text-cyan-300">
                                <GitBranch className="h-3 w-3" />
                                跨助手协作归入
                              </span>
                            )}
                            <span className="truncate font-semibold">{seg.title || '未命名会话'}</span>
                          </div>
                          <div className="mt-1 flex flex-wrap items-center gap-2.5 text-[11px] text-slate-400 tabular-nums">
                            <span>
                              {fmtDateTime(seg.start_at)} ~ {fmtDateTime(seg.end_at)}
                            </span>
                            <span>{seg.event_count} 次调用</span>
                            <span>{fmtTokens(seg.total_tokens)}</span>
                            {seg.active_duration_ms ? (
                              <span className="inline-flex items-center gap-0.5 text-emerald-400">
                                <Clock className="h-3 w-3" />
                                {fmtActiveDuration(seg.active_duration_ms)}
                              </span>
                            ) : null}
                          </div>
                          </div>
                        </div>
                        <div className="shrink-0 text-right tabular-nums">
                          <div className="font-bold text-emerald-400">{fmtCost(seg.total_cash_usd, currency, fx)}</div>
                          <div className="text-[10px] text-sky-400">等效 {fmtCost(seg.equiv_api_usd, currency, fx)}</div>
                        </div>
                      </div>

                      {/* Attribution Reason & Optional Conversation Summary */}
                      {(anchorText || seg.evidence_snippet) && (
                        <div
                          className={`mt-2 rounded-lg border px-2.5 py-1.5 text-[11px] ${
                            isDark ? 'border-slate-800 bg-slate-950/70 text-slate-300' : 'border-slate-200 bg-slate-50 text-slate-700'
                          }`}
                        >
                          {anchorText && (
                            <div className="text-[10px] text-indigo-400">归类依据：{anchorText}</div>
                          )}
                          {seg.evidence_snippet && (
                            <div className="mt-0.5 line-clamp-2 opacity-90">{seg.evidence_snippet}</div>
                          )}
                        </div>
                      )}

                      {/* Segment Actions */}
                      <div className="mt-2.5 flex flex-wrap items-center gap-2">
                        {onSelectTask && (
                          <button
                            type="button"
                            onClick={() => onSelectTask(seg.root_task_id)}
                            className="inline-flex items-center gap-1 rounded border border-slate-700 px-2 py-1 text-[11px] text-slate-300 hover:bg-slate-800"
                          >
                            <ExternalLink className="h-3 w-3" />
                            查看原任务
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => {
                            setReassignTargetSeg(seg);
                            setReassignWorkId('');
                            setReassignNewTitle('');
                            setReassignSector(detail.item.sector === 'Unclassified' ? '' : detail.item.sector);
                          }}
                          className="inline-flex items-center gap-1 rounded border border-indigo-500/40 bg-indigo-500/10 px-2 py-1 text-[11px] text-indigo-300 hover:bg-indigo-500/20"
                        >
                          <ArrowRightLeft className="h-3 w-3" />
                          移至其他项目
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            setSplitTargetSeg(seg);
                            setSplitAtInput(isoToLocalDateTimeInput(seg.start_at));
                            setSplitAfterWorkId('');
                          }}
                          className="inline-flex items-center gap-1 rounded border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-[11px] text-amber-300 hover:bg-amber-500/20"
                        >
                          <Scissors className="h-3 w-3" />
                          按时间切分
                        </button>
                      </div>

                      {/* Inline Reassign Panel */}
                      {reassignTargetSeg?.segment_id === seg.segment_id && (
                        <div className="mt-2.5 space-y-2 rounded-lg border border-indigo-500/40 bg-indigo-500/5 p-2.5">
                          <div className="font-medium text-indigo-300">将该记录移至其他项目</div>
                          <div className="flex flex-wrap gap-2">
                            <select
                              value={reassignWorkId}
                              onChange={(e) => setReassignWorkId(e.target.value)}
                              className={`${inputCls} min-w-[180px] flex-1`}
                            >
                              <option value="">新建项目（在右侧填名称）</option>
                              {(data?.items || []).map((opt) => (
                                <option key={opt.work_id} value={opt.work_id}>
                                  {itemTitleDisplay(opt.title, opt.is_unclassified)} ({sectorDisplay(opt.sector)})
                                </option>
                              ))}
                            </select>
                            {!reassignWorkId && (
                              <>
                                <input
                                  type="text"
                                  value={reassignNewTitle}
                                  onChange={(e) => setReassignNewTitle(e.target.value)}
                                  placeholder="新项目名称"
                                  className={inputCls}
                                />
                                <input
                                  type="text"
                                  value={reassignSector}
                                  onChange={(e) => setReassignSector(e.target.value)}
                                  placeholder="所属板块"
                                  className={inputCls}
                                />
                              </>
                            )}
                            <button
                              type="button"
                              disabled={actionBusy || (!reassignWorkId && !reassignNewTitle.trim())}
                              onClick={() =>
                                void submitOverride('reassign_segment', {
                                  segment_id: seg.segment_id,
                                  root_task_id: seg.root_task_id,
                                  first_event_id: seg.first_event_id,
                                  target_work_id: reassignWorkId || undefined,
                                  target_title: reassignNewTitle.trim() || undefined,
                                  target_sector: reassignSector.trim() || undefined,
                                })
                              }
                              className="rounded-lg bg-indigo-600 px-3 py-1 text-xs font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                            >
                              确认移动
                            </button>
                            <button
                              type="button"
                              onClick={() => setReassignTargetSeg(null)}
                              className="rounded-lg border border-slate-700 px-2 py-1 text-xs text-slate-400"
                            >
                              取消
                            </button>
                          </div>
                        </div>
                      )}

                      {/* Inline Split Panel */}
                      {splitTargetSeg?.segment_id === seg.segment_id && (
                        <div className="mt-2.5 space-y-2 rounded-lg border border-amber-500/40 bg-amber-500/5 p-2.5">
                          <div className="font-medium text-amber-300">在指定时间点切分此会话（支持多次切分）</div>
                          <div className="flex flex-wrap gap-2">
                            <input
                              type="datetime-local"
                              value={splitAtInput}
                              onChange={(e) => setSplitAtInput(e.target.value)}
                              className={`${inputCls} min-w-[200px] flex-1`}
                            />
                            <select
                              value={splitAfterWorkId}
                              onChange={(e) => setSplitAfterWorkId(e.target.value)}
                              className={inputCls}
                            >
                              <option value="">后半段自动重新归类</option>
                              {(data?.items || []).map((opt) => (
                                <option key={opt.work_id} value={opt.work_id}>
                                  后段归至：{itemTitleDisplay(opt.title, opt.is_unclassified)}
                                </option>
                              ))}
                            </select>
                            <button
                              type="button"
                              disabled={actionBusy || !splitAtInput.trim()}
                              onClick={() => {
                                const parsed = new Date(splitAtInput);
                                const isoSplit = Number.isNaN(parsed.getTime()) ? splitAtInput.trim() : parsed.toISOString();
                                void submitOverride('split_session', {
                                  root_task_id: seg.root_task_id,
                                  split_at: isoSplit,
                                  after_work_id: splitAfterWorkId || undefined,
                                });
                              }}
                              className="rounded-lg bg-amber-600 px-3 py-1 text-xs font-medium text-white hover:bg-amber-500 disabled:opacity-50"
                            >
                              确认切分
                            </button>
                            <button
                              type="button"
                              onClick={() => setSplitTargetSeg(null)}
                              className="rounded-lg border border-slate-700 px-2 py-1 text-xs text-slate-400"
                            >
                              取消
                            </button>
                          </div>
                        </div>
                      )}
                    </div>
                  );
                  })}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
