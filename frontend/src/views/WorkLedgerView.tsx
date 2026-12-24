import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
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
import { useI18n, type Lang } from '../i18n';
import {
  localizeBackendError,
  localizeSectorName,
  localizeWorkName,
} from '../i18n/backendText';
import {
  WorkLedgerItemDetailResponse,
  WorkLedgerOverrideItem,
  WorkLedgerResponse,
  WorkLedgerSegment,
  WorkLedgerWorkItem,
} from '../types';
import { useSmartSearch } from '../utils/useSmartSearch';

export interface WorkLedgerViewProps {
  startDate: string;
  endDate: string;
  refreshSeq: number;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
  onSelectTask?: (taskId: string) => void;
}

type TranslateFn = (zh: string, en: string, vars?: Record<string, string | number>) => string;

function makeIdempotencyKey(prefix: string): string {
  return `${prefix}:${Date.now()}:${Math.random().toString(36).slice(2, 10)}`;
}

function sectorDisplay(sec: string | null | undefined, lang: Lang): string {
  if (!sec || sec === 'Unclassified') return lang === 'en' ? 'Unclassified' : '待归类';
  if (sec === 'General') return lang === 'en' ? 'General' : '常规事项';
  return localizeSectorName(sec, lang);
}

function itemTitleDisplay(title: string | null | undefined, isUnclassified: boolean | undefined, lang: Lang): string {
  if (!title || title === 'Unclassified') {
    if (isUnclassified) return lang === 'en' ? 'Unclassified Work' : '待归类事项';
    return lang === 'en' ? 'Untitled Project' : '未命名项目';
  }
  return localizeWorkName(title, undefined, lang);
}

function isoToLocalDateTimeInput(iso?: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatMatchedAnchor(raw: string | null | undefined, tr: TranslateFn): string {
  if (!raw) return '';
  const s = raw.trim();
  const isParent = s.startsWith('bridge:') || s.includes(':parent:') || s.startsWith('parent:');
  const entityMatch = s.match(/(?:^|:)(?:entity|keyword|kw|pattern):([^:]+)$/i);
  if (entityMatch && entityMatch[1]) {
    const val = entityMatch[1].trim();
    return isParent
      ? tr('承接父任务（匹配关键词「{v}」）', 'Inherited from parent (keyword "{v}")', { v: val })
      : tr('匹配关键词「{v}」', 'Matched keyword "{v}"', { v: val });
  }
  const pathMatch = s.match(/(?:^|:)(?:path|dir|workspace|project):(.+)$/i);
  if (pathMatch && pathMatch[1]) {
    const val = pathMatch[1].trim();
    return isParent
      ? tr('承接父任务（匹配目录「{v}」）', 'Inherited from parent (path "{v}")', { v: val })
      : tr('匹配目录「{v}」', 'Matched path "{v}"', { v: val });
  }
  if (s.startsWith('override:') || s.startsWith('manual:')) {
    return tr('手动调整归类', 'Manual override');
  }
  if (s.startsWith('catalog:') || s.startsWith('rule:')) {
    const cleaned = s.replace(/^(catalog|rule):/i, '').trim();
    return cleaned
      ? tr('匹配项目规则（{v}）', 'Matched rule ({v})', { v: cleaned })
      : tr('匹配预设项目规则', 'Matched preset rule');
  }
  if (isParent) {
    return tr('承接跨助手父任务归属', 'Inherited cross-agent parent project');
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
    return tr('匹配特征「{v}」', 'Matched signal "{v}"', { v: parts[parts.length - 1] });
  }
  return tr('按会话上下文自动归类', 'Auto-assigned from context');
}

function overrideActionLabel(action: string, tr: TranslateFn): string {
  switch (action) {
    case 'merge_work':
      return tr('合并项目', 'Merge');
    case 'rename_work':
      return tr('修改名称/板块', 'Rename / Sector');
    case 'reassign_segment':
      return tr('移动记录', 'Move Session');
    case 'split_session':
      return tr('切分会话', 'Split Session');
    case 'pin_rule':
      return tr('保存归类规则', 'Pin Rule');
    case 'undo':
      return tr('撤销调整', 'Undo');
    default:
      return tr('手动调整', 'Override');
  }
}

function formatOverrideSummary(
  ov: WorkLedgerOverrideItem,
  titleById: Map<string, string>,
  lang: Lang,
  tr: TranslateFn
): string {
  const p = ov.payload || {};
  const labelOf = (wid?: string, fallbackTitle?: string) => {
    if (fallbackTitle) return localizeWorkName(fallbackTitle, wid, lang);
    if (wid && titleById.has(wid)) return titleById.get(wid)!;
    return wid ? tr('目标项目', 'target project') : '—';
  };
  switch (ov.action) {
    case 'merge_work':
      return tr('将「{src}」并入「{dst}」', 'Merged "{src}" into "{dst}"', {
        src: labelOf(p.source_work_id),
        dst: labelOf(p.target_work_id, p.target_title),
      });
    case 'rename_work': {
      const parts: string[] = [];
      if (p.title) parts.push(tr('名称改为「{v}」', 'Title → "{v}"', { v: p.title }));
      if (p.sector) {
        parts.push(tr('板块改为「{v}」', 'Sector → "{v}"', { v: sectorDisplay(p.sector, lang) }));
      }
      return parts.join(lang === 'en' ? ', ' : '，') || tr('更新项目信息', 'Updated project metadata');
    }
    case 'reassign_segment':
      return tr('移动会话记录至「{dst}」', 'Moved session to "{dst}"', {
        dst: labelOf(p.target_work_id, p.target_title),
      });
    case 'split_session':
      return tr('按时间点 {ts} 切分会话{tail}', 'Split session at {ts}{tail}', {
        ts: fmtDateTime(p.split_at),
        tail: p.after_work_id
          ? tr('，后半段归至「{dst}」', '; tail → "{dst}"', { dst: labelOf(p.after_work_id) })
          : '',
      });
    case 'pin_rule':
      return tr('关键词「{kw}」自动归入「{dst}」', 'Rule "{kw}" → "{dst}"', {
        kw: p.pattern || '—',
        dst: labelOf(p.work_id, p.title),
      });
    case 'undo':
      return tr('撤销先前的一条手动调整', 'Reverted a previous override');
    default:
      return tr('已执行归属调整', 'Applied assignment override');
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
  const { lang, tr } = useI18n();
  const [data, setData] = useState<WorkLedgerResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [err, setErr] = useState('');
  const [notice, setNotice] = useState('');

  const [sectorFilter, setSectorFilter] = useState<string>('all');
  const [monthFilter, setMonthFilter] = useState<string>('all');
  const smartSearch = useSmartSearch('', { debounceMs: 650 });
  const lastSearchFetchAtRef = useRef<number>(0);
  const lastQueryKeyRef = useRef<string>('');
  const lastRefreshSeqRef = useRef<number>(refreshSeq);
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
      if (smartSearch.committed.trim()) {
        lastSearchFetchAtRef.current = Date.now();
      }
      setLoading(true);
      apiGet<WorkLedgerResponse>(
        'api/v1/work-ledger',
        {
          start_date: startDate,
          end_date: endDate,
          sector: sectorFilter === 'all' ? undefined : sectorFilter,
          month: monthFilter === 'all' ? undefined : monthFilter,
          search: smartSearch.committed.trim() || undefined,
        },
        { signal }
      )
        .then((res) => {
          setData(res);
          setErr('');
        })
        .catch((ex) => {
          if (!isAbortError(ex)) {
            setErr(localizeBackendError(ex?.message, lang) || tr('加载工作项目台账失败', 'Failed to load work ledger'));
          }
        })
        .finally(() => {
          if (!signal?.aborted) setLoading(false);
        });
    },
    [startDate, endDate, sectorFilter, monthFilter, smartSearch.committed, smartSearch.commitTick, lang, tr]
  );

  useEffect(() => {
    const queryKey = JSON.stringify([
      startDate,
      endDate,
      sectorFilter,
      monthFilter,
      smartSearch.committed,
      smartSearch.commitTick,
    ]);
    const isRefreshOnly = queryKey === lastQueryKeyRef.current && refreshSeq !== lastRefreshSeqRef.current;
    lastRefreshSeqRef.current = refreshSeq;
    if (isRefreshOnly && smartSearch.committed.trim()) {
      if (Date.now() - lastSearchFetchAtRef.current < 30_000) {
        return;
      }
    }
    lastQueryKeyRef.current = queryKey;
    const ac = new AbortController();
    loadLedger(ac.signal);
    return () => ac.abort();
  }, [loadLedger, refreshSeq, startDate, endDate, sectorFilter, monthFilter, smartSearch.committed, smartSearch.commitTick]);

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
              setActionErr(
                tr(
                  '当前未开启对话摘要查看权限，暂仅显示基础记录。',
                  'Redacted snippet viewing is disabled; showing metadata only.'
                )
              );
            } else {
              setActionErr(localizeBackendError(ex?.message, lang) || tr('加载会话记录失败', 'Failed to load sessions'));
            }
          }
        })
        .finally(() => {
          if (!signal?.aborted) setDetailLoading(false);
        });
    },
    [startDate, endDate, lang, tr]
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
    const isUnfiltered = !smartSearch.committed.trim() && sectorFilter === 'all' && monthFilter === 'all';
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
  }, [data?.items, smartSearch.committed, sectorFilter, monthFilter]);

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
      setNotice(tr('台账已刷新', 'Ledger refreshed'));
      loadLedger();
      if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      window.setTimeout(() => setNotice(''), 4500);
    } catch (ex: any) {
      setErr(localizeBackendError(ex?.message, lang) || tr('刷新台账失败', 'Failed to refresh ledger'));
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
      setNotice(tr('调整已保存，台账数据已重新汇总', 'Override saved; ledger rebuilt'));
      loadLedger();
      if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      if (showOverrides) loadOverrides();
      window.setTimeout(() => setNotice(''), 4500);
    } catch (ex: any) {
      if (ex?.status === 409) {
        setActionErr(
          tr(
            '台账刚刚有变动，已自动同步最新数据，请确认后再提交。',
            'Ledger changed concurrently; synced latest revision. Please review and retry.'
          )
        );
        loadLedger();
        if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      } else {
        setActionErr(localizeBackendError(ex?.message, lang) || tr('保存调整失败', 'Failed to save override'));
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
      setNotice(tr('已撤销调整并还原归属', 'Override reverted'));
      loadLedger();
      if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      loadOverrides();
      window.setTimeout(() => setNotice(''), 4500);
    } catch (ex: any) {
      setActionErr(localizeBackendError(ex?.message, lang) || tr('撤销失败', 'Undo failed'));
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
        setActionErr(
          tr(
            '台账刚刚有更新，已自动重新拉取最新数据，请核对后再试一次。',
            'Ledger updated concurrently; refreshed latest revision. Please retry.'
          )
        );
        loadLedger();
        if (selectedWorkId) loadItemDetail(selectedWorkId, includeEvidence);
      } else {
        setActionErr(localizeBackendError(ex?.message, lang) || tr('保存调整失败', 'Failed to save override'));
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
      setActionErr(
        tr('请选择至少一个与目标不同的工作项进行合并。', 'Select at least one source project different from the target.')
      );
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
    await submitOverridesSequence(
      ops,
      tr('已将 {n} 个工作项合并归入同一项目', 'Merged {n} project(s)', { n: sources.length }),
      () => {
        setCheckedItemsMap({});
        setOnlyChecked(false);
        setBatchMode('none');
      }
    );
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
    await submitOverridesSequence(
      ops,
      tr('已更新 {n} 个工作项的归属信息', 'Updated {n} project(s)', { n: ops.length }),
      () => {
        setCheckedItemsMap({});
        setOnlyChecked(false);
        setBatchMode('none');
      }
    );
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
    await submitOverridesSequence(
      ops,
      tr('已将 {n} 条会话记录批量移至目标项目', 'Moved {n} session(s)', { n: picked.length }),
      () => {
        setCheckedSegIds([]);
        setBatchSegOpen(false);
        setBatchSegTargetId('');
        setBatchSegNewTitle('');
      }
    );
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
    () => new Map((data?.items || []).map((it) => [it.work_id, itemTitleDisplay(it.title, it.is_unclassified, lang)])),
    [data?.items, lang]
  );

  return (
    <div className="space-y-4">
      {/* Header & Actions */}
      <div className={`flex flex-wrap items-center justify-between gap-3 rounded-2xl border p-4 ${cardCls}`}>
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <Briefcase className="h-4 w-4 text-indigo-400" />
            <h1 className="text-base font-bold">{tr('工作项目台账', 'Work Project Ledger')}</h1>
            {totals && (
              <span
                className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium whitespace-nowrap ${
                  totals.conservation_ok
                    ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-400'
                    : 'border-rose-500/40 bg-rose-500/15 text-rose-400'
                }`}
                title={
                  totals.conservation_ok
                    ? tr('各项目汇总金额与账户实付总额核对一致', 'Project totals reconcile with account cash spend')
                    : tr('汇总金额与账户实付总额存在偏差，建议刷新核对', 'Totals differ from account cash spend; refresh to verify')
                }
              >
                {totals.conservation_ok ? (
                  <>
                    <CheckCircle2 className="h-3 w-3" />
                    {tr('账目已核平', 'Balanced')}
                  </>
                ) : (
                  <>
                    <AlertTriangle className="h-3 w-3" />
                    {tr('账目待核对', 'Check Needed')}
                  </>
                )}
              </span>
            )}
          </div>
          <p className="mt-1 text-xs text-slate-400">
            {tr(
              '按实际工作项目汇总跨助手投入与成本；包月费用按当月各项目用量比例自动分摊，不跨月混算。',
              'Cross-agent effort and cost per project. Subscription fees allocate monthly by token share.'
            )}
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
            {tr('调整记录', 'History')}
            {data?.override_count ? ` (${data.override_count})` : ''}
          </button>
          <button
            type="button"
            onClick={() => void triggerRefresh(false)}
            disabled={refreshing}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white whitespace-nowrap transition hover:bg-indigo-500 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} />
            {refreshing ? tr('刷新中...', 'Refreshing...') : tr('刷新台账', 'Refresh Ledger')}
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
            {tr('重新刷新', 'Retry')}
          </button>
        </div>
      )}

      {/* 5-Card Reconciliation KPI Strip */}
      {totals && (
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
          <div className={`rounded-xl border p-3.5 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">{tr('① 按量 API 实付', '① API Cash')}</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-amber-400">
              {fmtCost(totals.api_cash_usd, currency, fx)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-500">
              {tr('已优先抵扣快到期的赠金额度', 'FEFO promo credits applied first')}
            </div>
          </div>
          <div className={`rounded-xl border p-3.5 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">{tr('② 已分摊订阅费', '② Sub Allocated')}</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-violet-400">
              {fmtCost(totals.sub_cash_alloc_usd, currency, fx)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-500">
              {tr('按当月用量比例分摊至各项目', 'Prorated monthly by token share')}
            </div>
          </div>
          <div className={`rounded-xl border p-3.5 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">{tr('③ 未分摊订阅费', '③ Sub Unallocated')}</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-slate-300">
              {fmtCost(totals.unlogged_sub_gap_usd, currency, fx)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-500">
              {totals.off_ledger_sub_usd > 0
                ? tr('另有未接入统计的订阅 {amt}', 'Off-ledger subs {amt}', {
                    amt: fmtCost(totals.off_ledger_sub_usd, currency, fx),
                  })
                : tr('当月无使用记录，未摊入具体项目', 'No logged usage this month')}
            </div>
          </div>
          <div className={`rounded-xl border p-3.5 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">{tr('实付总支出（①+②+③）', 'Total Cash (①+②+③)')}</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-emerald-400">
              {fmtCost(totals.total_configured_cash_usd, currency, fx)}
            </div>
            <div className="mt-0.5 text-[10px] text-slate-500 tabular-nums">
              {tr('{tok} · {n} 次调用', '{tok} · {n} calls', {
                tok: fmtTokens(totals.total_tokens),
                n: totals.event_count.toLocaleString(),
              })}
            </div>
          </div>
          <div className={`col-span-2 rounded-xl border p-3.5 lg:col-span-1 ${cardCls}`}>
            <div className="text-[11px] text-slate-400">{tr('等效 API 总价值', 'API Equiv. Value')}</div>
            <div className="mt-1 text-lg font-bold tabular-nums text-sky-400">
              {fmtCost(totals.equiv_api_usd, currency, fx)}
            </div>
            <div className="mt-0.5 flex items-center justify-between gap-1 text-[10px] text-slate-500 tabular-nums">
              <span>{tr('专注 {dur}', 'Focus {dur}', { dur: fmtActiveDuration(totals.active_duration_ms) })}</span>
              {totals.fallback_est_usd > 0 && (
                <span className="text-amber-400">
                  {tr('含默认估价 {amt}', 'Est. {amt}', {
                    amt: fmtCost(totals.fallback_est_usd, currency, fx),
                  })}
                </span>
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
              {tr('业务板块（点击筛选）', 'Business Sectors (click to filter)')}
            </span>
            {sectorFilter !== 'all' && (
              <button
                type="button"
                onClick={() => setSectorFilter('all')}
                className="text-[11px] text-indigo-400 hover:underline"
              >
                {tr('显示全部板块', 'Show all')}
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
                  <div className="truncate text-xs font-semibold">{sectorDisplay(sec.sector, lang)}</div>
                  <div className="mt-1 flex items-baseline justify-between gap-1 tabular-nums">
                    <span className="text-sm font-bold text-emerald-400">
                      {fmtCost(sec.total_cash_usd, currency, fx)}
                    </span>
                    <span className="text-[10px] text-slate-400">
                      {tr('{n} 项', '{n} items', { n: sec.work_count })}
                    </span>
                  </div>
                  <div className="mt-0.5 flex items-center justify-between text-[10px] text-slate-500 tabular-nums">
                    <span>{fmtTokens(sec.total_tokens)}</span>
                    <span>{tr('等效 {amt}', 'Eq. {amt}', { amt: fmtCost(sec.equiv_api_usd, currency, fx) })}</span>
                  </div>
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Filter & Sort Bar */}
      <div className={`flex flex-wrap items-center gap-2 rounded-xl border p-3 ${cardCls}`}>
        <div className="flex min-w-[220px] flex-1 items-center gap-1.5">
          <div className="relative flex-1">
            <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-500" />
            <input
              type="text"
              {...smartSearch.inputProps}
              placeholder={tr(
                '搜索项目名称、板块、任务标题或路径（回车立即搜索）...',
                'Search project, sector, task, or path (press Enter)...'
              )}
              className={`${inputCls} w-full pl-8 pr-7`}
            />
            {smartSearch.draft && (
              <button
                type="button"
                onClick={() => smartSearch.clear()}
                aria-label={tr('清空搜索词', 'Clear search')}
                className="absolute right-2 top-1.5 rounded p-0.5 text-slate-400 hover:bg-slate-700/50 hover:text-slate-200"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
          <button
            type="button"
            onClick={() => smartSearch.commitNow()}
            className={`shrink-0 whitespace-nowrap rounded-lg px-2.5 py-1.5 text-xs font-medium transition ${
              smartSearch.isPending
                ? 'bg-indigo-600 text-white hover:bg-indigo-500'
                : isDark
                ? 'border border-slate-700 bg-slate-800 text-slate-200 hover:border-indigo-500/60 hover:bg-slate-700'
                : 'border border-slate-300 bg-slate-100 text-slate-700 hover:bg-slate-200'
            }`}
            title={tr('立即按当前关键词搜索（或按回车）', 'Search now (or press Enter)')}
          >
            {tr('搜索', 'Search')}
          </button>
        </div>
        {data?.months && data.months.length > 0 && (
          <select value={monthFilter} onChange={(e) => setMonthFilter(e.target.value)} className={inputCls}>
            <option value="all">{tr('全部月份', 'All months')}</option>
            {data.months.map((m) => (
              <option key={m.month} value={m.month}>
                {m.month}
              </option>
            ))}
          </select>
        )}
        <select value={sortBy} onChange={(e) => setSortBy(e.target.value as any)} className={inputCls}>
          <option value="total_cash_usd">{tr('按实付现金排序', 'Sort by Cash')}</option>
          <option value="equiv_api_usd">{tr('按等效 API 价值排序', 'Sort by API Equiv.')}</option>
          <option value="total_tokens">{tr('按 Token 总量排序', 'Sort by Tokens')}</option>
          <option value="active_duration_ms">{tr('按专注时长排序', 'Sort by Focus Time')}</option>
        </select>
      </div>

      {/* Work Items: Desktop Table (md+) & Mobile Structured Cards (<md) */}
      <div className={`rounded-2xl border ${cardCls}`}>
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800/70 px-4 py-2.5 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-semibold">
              {tr('项目投入明细（共 {n} 项）', 'Projects ({n})', { n: sortedItems.length })}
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
                {onlyChecked
                  ? tr('仅看已选 ({n})', 'Selected only ({n})', { n: checkedCount })
                  : tr('已选 {n} 项 · 仅看已选', '{n} selected · Filter', { n: checkedCount })}
              </button>
            )}
          </div>
          {data?.generated_at && (
            <span className="text-[11px] text-slate-400 tabular-nums">
              {tr('更新于 {dt}', 'Updated {dt}', { dt: fmtDateTime(data.generated_at) })}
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
                <span className="font-semibold text-indigo-300">
                  {tr('已勾选 {n} 项合计：', '{n} selected:', { n: checkedCount })}
                </span>
                <span>
                  {tr('实付 ', 'Cash ')}
                  <strong className="text-emerald-400">{fmtCost(checkedSummary.cash, currency, fx)}</strong>
                </span>
                <span className="text-slate-400">
                  {tr('(API {api} / 订阅分摊 {sub})', '(API {api} / Sub {sub})', {
                    api: fmtCost(checkedSummary.apiCash, currency, fx),
                    sub: fmtCost(checkedSummary.subCash, currency, fx),
                  })}
                </span>
                <span>
                  {tr('等效 ', 'Equiv. ')}
                  <strong className="text-sky-400">{fmtCost(checkedSummary.equiv, currency, fx)}</strong>
                </span>
                <span className="text-slate-300">{fmtTokens(checkedSummary.tokens)}</span>
                <span className="text-slate-400">
                  {tr('专注 {dur}', 'Focus {dur}', { dur: fmtActiveDuration(checkedSummary.activeMs) })}
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  disabled={actionBusy}
                  onClick={openMergePanel}
                  className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                >
                  <GitMerge className="h-3 w-3" />
                  {tr('合并所选', 'Merge')}
                </button>
                <button
                  type="button"
                  disabled={actionBusy}
                  onClick={openRenamePanel}
                  className="inline-flex items-center gap-1 rounded-lg border border-indigo-400/40 bg-indigo-500/15 px-2.5 py-1 text-[11px] font-medium text-indigo-200 hover:bg-indigo-500/25 disabled:opacity-50"
                >
                  <Pencil className="h-3 w-3" />
                  {checkedCount === 1
                    ? tr('改名 / 改板块', 'Rename / Sector')
                    : tr('批量改板块', 'Set Sector')}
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
                  {tr('清空勾选', 'Clear')}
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
                <span className="text-[11px] text-indigo-200">{tr('并入目标项目：', 'Merge into:')}</span>
                <select
                  value={mergeTargetWorkId}
                  onChange={(e) => setMergeTargetWorkId(e.target.value)}
                  className={`${inputCls} min-w-[200px] flex-1`}
                >
                  <option value="__new__">{tr('新建项目（右侧输入名称与板块）', 'New project (enter name)')}</option>
                  {(data?.items || []).map((opt) => (
                    <option key={opt.work_id} value={opt.work_id}>
                      {itemTitleDisplay(opt.title, opt.is_unclassified, lang)} ({sectorDisplay(opt.sector, lang)})
                    </option>
                  ))}
                </select>
                {mergeTargetWorkId === '__new__' && (
                  <>
                    <input
                      type="text"
                      value={mergeNewTitle}
                      onChange={(e) => setMergeNewTitle(e.target.value)}
                      placeholder={tr('新项目名称', 'New project name')}
                      className={inputCls}
                    />
                    <input
                      type="text"
                      value={mergeNewSector}
                      onChange={(e) => setMergeNewSector(e.target.value)}
                      placeholder={tr('所属板块（可选）', 'Sector (optional)')}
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
                  {actionBusy ? tr('合并中...', 'Merging...') : tr('确认合并', 'Merge')}
                </button>
                <button
                  type="button"
                  onClick={() => setBatchMode('none')}
                  className="rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-400"
                >
                  {tr('取消', 'Cancel')}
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
                    placeholder={tr('项目新名称', 'New project title')}
                    className={`${inputCls} min-w-[180px] flex-1`}
                  />
                )}
                <input
                  type="text"
                  value={renameSectorInput}
                  onChange={(e) => setRenameSectorInput(e.target.value)}
                  placeholder={tr('目标板块（如：产业研究与项目尽调）', 'Target sector (e.g. Engineering)')}
                  list="wl-sector-datalist"
                  className={`${inputCls} min-w-[180px] flex-1`}
                />
                <datalist id="wl-sector-datalist">
                  {(data?.sectors || []).map((s) => (
                    <option key={s.sector} value={sectorDisplay(s.sector, lang)} />
                  ))}
                </datalist>
                <button
                  type="button"
                  disabled={actionBusy || (checkedCount === 1 ? !renameTitleInput.trim() && !renameSectorInput.trim() : !renameSectorInput.trim())}
                  onClick={() => void handleBatchRename()}
                  className="rounded-lg bg-emerald-600 px-3 py-1 text-[11px] font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
                >
                  {actionBusy ? tr('保存中...', 'Saving...') : tr('确认修改', 'Save')}
                </button>
                <button
                  type="button"
                  onClick={() => setBatchMode('none')}
                  className="rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-400"
                >
                  {tr('取消', 'Cancel')}
                </button>
              </div>
            )}
          </div>
        )}

        {loading && !data ? (
          <div className="py-16 text-center text-xs text-slate-400">
            {tr('正在加载工作项目台账...', 'Loading work ledger...')}
          </div>
        ) : sortedItems.length === 0 ? (
          <div className="py-14 text-center text-xs text-slate-400">
            {tr(
              '当前筛选范围暂无项目记录，可点击右上角「刷新台账」生成。',
              'No projects in this filter. Click Refresh Ledger to rebuild.'
            )}
          </div>
        ) : (
          <>
            {/* Desktop Table */}
            <div className="hidden overflow-x-auto md:block">
              <table className="w-full text-left text-xs tabular-nums">
                <thead
                  className={`border-b whitespace-nowrap text-[11px] ${
                    isDark ? 'border-slate-800 text-slate-400' : 'border-slate-200 text-slate-500'
                  }`}
                >
                  <tr>
                    <th className="w-9 py-2.5 pl-4 pr-1">
                      <input
                        type="checkbox"
                        checked={allVisibleChecked}
                        onChange={toggleAllVisible}
                        aria-label={tr('全选当前列表项目', 'Select all visible projects')}
                        className="h-3.5 w-3.5 cursor-pointer accent-indigo-500"
                      />
                    </th>
                    <th className="py-2.5 pl-1 pr-2">{tr('项目 / 板块', 'Project / Sector')}</th>
                    <th className="px-2 py-2.5">{tr('使用助手', 'Agents')}</th>
                    <th className="px-2 py-2.5 text-right">{tr('实付现金', 'Cash')}</th>
                    <th className="px-2 py-2.5 text-right">{tr('API / 订阅分摊', 'API / Sub')}</th>
                    <th className="px-2 py-2.5 text-right">{tr('等效 API 价值', 'API Equiv.')}</th>
                    <th className="px-2 py-2.5 text-right">{tr('Token', 'Tokens')}</th>
                    <th className="px-2 py-2.5 text-right">{tr('专注时长', 'Focus')}</th>
                    <th className="py-2.5 pl-2 pr-4 text-right">{tr('会话 / 协作', 'Sessions')}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/50">
                  {sortedItems.map((it: WorkLedgerWorkItem) => {
                    const isChecked = Boolean(checkedItemsMap[it.work_id]);
                    const dispTitle = itemTitleDisplay(it.title, it.is_unclassified, lang);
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
                            aria-label={tr('勾选 {title}', 'Select {title}', { title: dispTitle })}
                            className="h-3.5 w-3.5 cursor-pointer accent-indigo-500"
                          />
                        </td>
                        <td className="py-2.5 pl-1 pr-2">
                          <div className="flex items-center gap-1.5 font-medium">
                            <span className="max-w-[300px] truncate">{dispTitle}</span>
                            {it.is_unclassified && (
                              <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-300 whitespace-nowrap">
                                {tr('待归类', 'Unclassified')}
                              </span>
                            )}
                            {(it.fallback_share_pct ?? 0) > 1 && (
                              <span className="rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] text-rose-300 whitespace-nowrap">
                                {tr('默认估价 {pct}%', 'Est. {pct}%', {
                                  pct: it.fallback_share_pct!.toFixed(0),
                                })}
                              </span>
                            )}
                          </div>
                          <div className="mt-0.5 text-[10px] text-slate-400">{sectorDisplay(it.sector, lang)}</div>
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
                        <td className="py-2.5 pl-2 pr-4 text-right whitespace-nowrap text-slate-400">
                          {tr('{n} 条记录', '{n} segs', { n: it.segment_count })}
                          {it.bridge_count > 0
                            ? tr(' · {n} 次协作', ' · {n} bridge', { n: it.bridge_count })
                            : ''}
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
                const dispTitle = itemTitleDisplay(it.title, it.is_unclassified, lang);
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
                        aria-label={tr('勾选 {title}', 'Select {title}', { title: dispTitle })}
                        className="h-4 w-4 cursor-pointer accent-indigo-500"
                      />
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="break-words text-sm font-semibold">{dispTitle}</div>
                          <div className="mt-0.5 text-[11px] text-slate-400">{sectorDisplay(it.sector, lang)}</div>
                        </div>
                        <div className="shrink-0 text-right tabular-nums">
                          <div className="text-sm font-bold text-emerald-400">
                            {fmtCost(it.total_cash_usd, currency, fx)}
                          </div>
                          <div className="text-[10px] text-sky-400">
                            {tr('等效 {amt}', 'Eq. {amt}', { amt: fmtCost(it.equiv_api_usd, currency, fx) })}
                          </div>
                        </div>
                      </div>
                      <div className="mt-2 flex flex-wrap items-center justify-between gap-1.5 text-[11px] text-slate-400 tabular-nums">
                        <span>
                          {fmtTokens(it.total_tokens)} · {tr('{n} 条记录', '{n} segs', { n: it.segment_count })}
                          {it.bridge_count > 0
                            ? tr(' · {n} 次协作', ' · {n} bridge', { n: it.bridge_count })
                            : ''}
                        </span>
                        <span>{tr('专注 {dur}', 'Focus {dur}', { dur: fmtActiveDuration(it.active_duration_ms) })}</span>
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
              {tr('手动调整记录', 'Override History')}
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
            <div className="py-4 text-center text-xs text-slate-400">
              {tr('暂无手动调整记录', 'No manual overrides yet')}
            </div>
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
                      {overrideActionLabel(ov.action, tr)}
                    </span>{' '}
                    <span className="text-[11px] text-slate-400 tabular-nums">
                      {tr('第 {rev} 次调整 · {dt}', 'Rev {rev} · {dt}', {
                        rev: ov.revision,
                        dt: fmtDateTime(ov.created_at),
                      })}
                    </span>
                    <div className="mt-0.5 truncate text-[11px] text-slate-300">
                      {formatOverrideSummary(ov, titleById, lang, tr)}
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
                      {tr('撤销', 'Undo')}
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
                <div className="text-[11px] text-indigo-400">
                  {detail ? sectorDisplay(detail.item.sector, lang) : tr('项目会话明细', 'Project Sessions')}
                </div>
                <h2 className="mt-0.5 truncate text-base font-bold">
                  {detail ? itemTitleDisplay(detail.item.title, detail.item.is_unclassified, lang) : tr('项目明细', 'Project Details')}
                </h2>
                {detail && (
                  <div className="mt-1 flex flex-wrap items-center gap-3 text-xs text-slate-400 tabular-nums">
                    <span>{tr('实付 {amt}', 'Cash {amt}', { amt: fmtCost(detail.item.total_cash_usd, currency, fx) })}</span>
                    <span>{tr('等效 {amt}', 'Eq. {amt}', { amt: fmtCost(detail.item.equiv_api_usd, currency, fx) })}</span>
                    <span>{fmtTokens(detail.item.total_tokens)}</span>
                    <span>{tr('专注 {dur}', 'Focus {dur}', { dur: fmtActiveDuration(detail.item.active_duration_ms) })}</span>
                    <button
                      type="button"
                      onClick={() => setIncludeEvidence((v) => !v)}
                      className={`rounded-md border px-2 py-0.5 text-[11px] font-medium transition ${
                        includeEvidence
                          ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-300'
                          : 'border-slate-700 bg-slate-800/70 text-slate-300 hover:border-indigo-500/50 hover:text-indigo-300'
                      }`}
                    >
                      {includeEvidence ? tr('收起对话摘要', 'Hide Snippets') : tr('显示对话摘要', 'Show Snippets')}
                    </button>
                  </div>
                )}
              </div>
              <button
                type="button"
                aria-label={tr('关闭抽屉', 'Close drawer')}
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
                    <span className="font-medium">{tr('添加自动归类规则：', 'Auto-assign rule:')}</span>
                    <input
                      type="text"
                      value={pinKeyword}
                      onChange={(e) => setPinKeyword(e.target.value)}
                      placeholder={tr(
                        '输入关键词或目录片段，后续自动归入此项目...',
                        'Keyword or path fragment for future matches...'
                      )}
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
                      {tr('保存规则', 'Pin Rule')}
                    </button>
                  </div>
                </div>
              )}

              {detailLoading || !detail ? (
                <div className="py-16 text-center text-xs text-slate-400">
                  {tr('正在加载会话明细...', 'Loading sessions...')}
                </div>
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
                              ? tr('已勾选 {c} / {t} 条记录', '{c} / {t} selected', {
                                  c: checkedSegIds.length,
                                  t: detail.segments.length,
                                })
                              : tr('勾选会话记录可批量移动（共 {t} 条）', 'Select sessions to move ({t} total)', {
                                  t: detail.segments.length,
                                })}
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
                              {tr('批量移动 ({c})', 'Move ({c})', { c: checkedSegIds.length })}
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                setCheckedSegIds([]);
                                setBatchSegOpen(false);
                              }}
                              className="rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-400"
                            >
                              {tr('取消勾选', 'Clear')}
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
                            <option value="">{tr('新建项目（右侧输入名称）', 'New project (enter name)')}</option>
                            {(data?.items || []).map((opt) => (
                              <option key={opt.work_id} value={opt.work_id}>
                                {itemTitleDisplay(opt.title, opt.is_unclassified, lang)} ({sectorDisplay(opt.sector, lang)})
                              </option>
                            ))}
                          </select>
                          {!batchSegTargetId && (
                            <>
                              <input
                                type="text"
                                value={batchSegNewTitle}
                                onChange={(e) => setBatchSegNewTitle(e.target.value)}
                                placeholder={tr('新项目名称', 'New project name')}
                                className={inputCls}
                              />
                              <input
                                type="text"
                                value={batchSegSector}
                                onChange={(e) => setBatchSegSector(e.target.value)}
                                placeholder={tr('所属板块', 'Sector')}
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
                            {actionBusy ? tr('处理中...', 'Moving...') : tr('确认批量移动', 'Move Selected')}
                          </button>
                        </div>
                      )}
                    </div>
                  )}

                  {detail.segments.map((seg) => {
                    const segChecked = checkedSegIds.includes(seg.segment_id);
                    const anchorText = formatMatchedAnchor(seg.matched_anchor, tr);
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
                              aria-label={tr('勾选记录 {t}', 'Select session {t}', { t: seg.title || seg.root_task_id })}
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
                                    {tr('跨助手协作归入', 'Bridge-linked')}
                                  </span>
                                )}
                                <span className="truncate font-semibold">{seg.title || tr('未命名会话', 'Untitled session')}</span>
                              </div>
                              <div className="mt-1 flex flex-wrap items-center gap-2.5 text-[11px] text-slate-400 tabular-nums">
                                <span>
                                  {fmtDateTime(seg.start_at)} ~ {fmtDateTime(seg.end_at)}
                                </span>
                                <span>{tr('{n} 次调用', '{n} calls', { n: seg.event_count })}</span>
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
                            <div className="text-[10px] text-sky-400">
                              {tr('等效 {amt}', 'Eq. {amt}', { amt: fmtCost(seg.equiv_api_usd, currency, fx) })}
                            </div>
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
                              <div className="text-[10px] text-indigo-400">
                                {tr('归类依据：{anchor}', 'Matched: {anchor}', { anchor: anchorText })}
                              </div>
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
                              {tr('查看原任务', 'Open Task')}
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
                            {tr('移至其他项目', 'Move')}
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
                            {tr('按时间切分', 'Split')}
                          </button>
                        </div>

                        {/* Inline Reassign Panel */}
                        {reassignTargetSeg?.segment_id === seg.segment_id && (
                          <div className="mt-2.5 space-y-2 rounded-lg border border-indigo-500/40 bg-indigo-500/5 p-2.5">
                            <div className="font-medium text-indigo-300">
                              {tr('将该记录移至其他项目', 'Move session to another project')}
                            </div>
                            <div className="flex flex-wrap gap-2">
                              <select
                                value={reassignWorkId}
                                onChange={(e) => setReassignWorkId(e.target.value)}
                                className={`${inputCls} min-w-[180px] flex-1`}
                              >
                                <option value="">{tr('新建项目（在右侧填名称）', 'New project (enter name)')}</option>
                                {(data?.items || []).map((opt) => (
                                  <option key={opt.work_id} value={opt.work_id}>
                                    {itemTitleDisplay(opt.title, opt.is_unclassified, lang)} ({sectorDisplay(opt.sector, lang)})
                                  </option>
                                ))}
                              </select>
                              {!reassignWorkId && (
                                <>
                                  <input
                                    type="text"
                                    value={reassignNewTitle}
                                    onChange={(e) => setReassignNewTitle(e.target.value)}
                                    placeholder={tr('新项目名称', 'New project name')}
                                    className={inputCls}
                                  />
                                  <input
                                    type="text"
                                    value={reassignSector}
                                    onChange={(e) => setReassignSector(e.target.value)}
                                    placeholder={tr('所属板块', 'Sector')}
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
                                {tr('确认移动', 'Confirm Move')}
                              </button>
                              <button
                                type="button"
                                onClick={() => setReassignTargetSeg(null)}
                                className="rounded-lg border border-slate-700 px-2 py-1 text-xs text-slate-400"
                              >
                                {tr('取消', 'Cancel')}
                              </button>
                            </div>
                          </div>
                        )}

                        {/* Inline Split Panel */}
                        {splitTargetSeg?.segment_id === seg.segment_id && (
                          <div className="mt-2.5 space-y-2 rounded-lg border border-amber-500/40 bg-amber-500/5 p-2.5">
                            <div className="font-medium text-amber-300">
                              {tr('在指定时间点切分此会话（支持多次切分）', 'Split session at timestamp (multi-split supported)')}
                            </div>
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
                                <option value="">{tr('后半段自动重新归类', 'Re-classify second half')}</option>
                                {(data?.items || []).map((opt) => (
                                  <option key={opt.work_id} value={opt.work_id}>
                                    {tr('后段归至：{title}', 'Second half → {title}', {
                                      title: itemTitleDisplay(opt.title, opt.is_unclassified, lang),
                                    })}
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
                                {tr('确认切分', 'Confirm Split')}
                              </button>
                              <button
                                type="button"
                                onClick={() => setSplitTargetSeg(null)}
                                className="rounded-lg border border-slate-700 px-2 py-1 text-xs text-slate-400"
                              >
                                {tr('取消', 'Cancel')}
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
