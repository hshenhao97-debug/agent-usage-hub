import React, { useEffect, useState } from 'react';
import {
  ArchiveRestore,
  Check,
  Clock,
  Copy,
  ExternalLink,
  FolderArchive,
  Save,
  Trash2,
  X,
} from 'lucide-react';
import { apiDelete, apiPost, apiPut, isAbortError } from '../api';
import { agentColor, agentLabel, fmtCost, fmtDateTime, fmtDuration, fmtTokens } from '../format';
import { useI18n } from '../i18n';
import { localizeAccountName, localizeBackendError, localizeProjectName } from '../i18n/backendText';
import { TaskBundleAnalyzeResponse, TaskTimeWindow } from '../types';
import { useSmartSearch } from '../utils/useSmartSearch';

export interface BundleModalTarget {
  bundleId?: string;
  name?: string;
  description?: string;
  taskIds: string[];
  excludeTaskIds?: string[];
  taskTimeWindows?: Record<string, TaskTimeWindow>;
  keywordQuery: string;
  startSaving?: boolean;
}

type SaveMsgState =
  | { kind: 'min_one' }
  | { kind: 'updated' }
  | { kind: 'saved' }
  | { kind: 'failed'; detail: string }
  | null;

function isoToLocalInput(iso: string | null | undefined): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

interface Props {
  target: BundleModalTarget | null;
  pageStartDate: string;
  pageEndDate: string;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
  onClose: () => void;
  onSelectTask: (taskId: string) => void;
  onBundlesChanged: () => void;
}

export const TaskBundleModal: React.FC<Props> = ({
  target,
  pageStartDate,
  pageEndDate,
  currency,
  fx,
  isDark,
  onClose,
  onSelectTask,
  onBundlesChanged,
}) => {
  const { lang, isEn, tr } = useI18n();
  const [scopeMode, setScopeMode] = useState<'all' | 'page'>('all');
  const [includeChildren, setIncludeChildren] = useState<boolean>(true);
  const [includeBackfill, setIncludeBackfill] = useState<boolean>(false);
  const [taskIds, setTaskIds] = useState<string[]>([]);
  const [excludeTaskIds, setExcludeTaskIds] = useState<string[]>([]);
  const [taskTimeWindows, setTaskTimeWindows] = useState<Record<string, TaskTimeWindow>>({});
  const kwSearch = useSmartSearch('', { debounceMs: 700 });
  const resetKwSearch = kwSearch.resetTo;
  const [visibleTaskLimit, setVisibleTaskLimit] = useState<number>(100);
  const [bundleId, setBundleId] = useState<string | undefined>(undefined);
  const [nameInput, setNameInput] = useState<string>('');
  const [descInput, setDescInput] = useState<string>('');
  const [editingMeta, setEditingMeta] = useState<boolean>(false);

  const [editingWindowTask, setEditingWindowTask] = useState<{
    taskId: string;
    title: string;
    firstAt: string | null;
    lastAt: string | null;
  } | null>(null);
  const [winStartInput, setWinStartInput] = useState<string>('');
  const [winEndInput, setWinEndInput] = useState<string>('');

  const [data, setData] = useState<TaskBundleAnalyzeResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [saving, setSaving] = useState<boolean>(false);
  const [saveMsg, setSaveMsg] = useState<SaveMsgState>(null);
  const [copied, setCopied] = useState<boolean>(false);

  const formatWindowShort = (w: TaskTimeWindow): string => {
    const s = w.start_at ? fmtDateTime(w.start_at) : tr('不限起', 'Any start');
    const e = w.end_at ? fmtDateTime(w.end_at) : tr('不限止', 'Any end');
    return `${s} ~ ${e}`;
  };

  useEffect(() => {
    if (!target) return;
    setBundleId(target.bundleId);
    setTaskIds(target.taskIds || []);
    setExcludeTaskIds(target.excludeTaskIds || []);
    setTaskTimeWindows(target.taskTimeWindows || {});
    resetKwSearch(target.keywordQuery || '');
    setVisibleTaskLimit(100);
    setNameInput(
      target.name ||
        (target.keywordQuery
          ? tr('专题：{kw}', 'Topic: {kw}', { kw: target.keywordQuery })
          : tr('自定义任务包', 'Custom Bundle'))
    );
    setDescInput(target.description || '');
    setEditingMeta(Boolean(target.startSaving));
    setEditingWindowTask(null);
    setIncludeBackfill(false);
    setScopeMode('all');
    setSaveMsg(null);
    setCopied(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [target, resetKwSearch]);

  useEffect(() => {
    if (!target) return;
    if (taskIds.length === 0 && !kwSearch.committed.trim()) {
      setData(null);
      return;
    }
    const ac = new AbortController();
    setLoading(true);
    apiPost<TaskBundleAnalyzeResponse>(
      'api/v1/bundles/analyze',
      {
        bundle_id: bundleId,
        name: nameInput,
        task_ids: taskIds,
        exclude_task_ids: excludeTaskIds,
        task_time_windows: taskTimeWindows,
        keyword_query: kwSearch.committed.trim(),
        start_date: scopeMode === 'all' ? 'all' : pageStartDate,
        end_date: scopeMode === 'all' ? 'all' : pageEndDate,
        include_children: includeChildren,
        include_historical_backfill: includeBackfill,
      },
      { signal: ac.signal }
    )
      .then((res) => {
        setData(res);
        setVisibleTaskLimit(100);
      })
      .catch((ex) => {
        if (!isAbortError(ex)) {
          console.warn('[bundle-analyze]', ex);
        }
      })
      .finally(() => {
        if (!ac.signal.aborted) setLoading(false);
      });
    return () => {
      ac.abort();
    };
  }, [
    target,
    bundleId,
    taskIds,
    excludeTaskIds,
    taskTimeWindows,
    kwSearch.committed,
    kwSearch.commitTick,
    scopeMode,
    pageStartDate,
    pageEndDate,
    includeChildren,
    includeBackfill,
  ]);

  useEffect(() => {
    if (!target) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [target, onClose]);

  if (!target) return null;

  const t = data?.totals;

  const renderSaveMsg = (msg: SaveMsgState): string => {
    if (!msg) return '';
    if (msg.kind === 'min_one') {
      return tr('请至少保留 1 个勾选任务或填写关键词', 'Keep at least 1 selected task or enter a keyword rule.');
    }
    if (msg.kind === 'updated') return tr('专题包已更新', 'Bundle updated');
    if (msg.kind === 'saved') return tr('已保存为专题任务包', 'Saved to Task Bundles');
    return tr('保存失败: {err}', 'Save failed: {err}', {
      err: localizeBackendError(msg.detail || '', lang),
    });
  };

  const handleSaveBundle = async () => {
    if (!nameInput.trim()) return;
    const effectiveKeyword = kwSearch.draft.trim();
    if (taskIds.length === 0 && !effectiveKeyword) {
      setSaveMsg({ kind: 'min_one' });
      return;
    }
    if (kwSearch.isPending) {
      kwSearch.commitNow(effectiveKeyword);
    }
    setSaving(true);
    setSaveMsg(null);
    try {
      if (bundleId) {
        await apiPut(`api/v1/bundles/${bundleId}`, {
          name: nameInput.trim(),
          description: descInput.trim(),
          task_ids: taskIds,
          exclude_task_ids: excludeTaskIds,
          task_time_windows: taskTimeWindows,
          keyword_query: effectiveKeyword,
        });
        setSaveMsg({ kind: 'updated' });
      } else {
        const res = await apiPost<{ ok: boolean; bundle: { bundle_id: string } }>('api/v1/bundles', {
          name: nameInput.trim(),
          description: descInput.trim(),
          task_ids: taskIds,
          exclude_task_ids: excludeTaskIds,
          task_time_windows: taskTimeWindows,
          keyword_query: effectiveKeyword,
        });
        setBundleId(res.bundle.bundle_id);
        setSaveMsg({ kind: 'saved' });
      }
      setEditingMeta(false);
      onBundlesChanged();
    } catch (err: any) {
      setSaveMsg({ kind: 'failed', detail: String(err?.message || err) });
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteBundle = async () => {
    if (!bundleId) return;
    setSaving(true);
    try {
      await apiDelete(`api/v1/bundles/${bundleId}`);
      onBundlesChanged();
      onClose();
    } finally {
      setSaving(false);
    }
  };

  const handleRemoveTask = (tid: string, matchSource?: 'manual' | 'keyword' | 'both') => {
    setTaskIds((prev) => prev.filter((x) => x !== tid));
    if (matchSource !== 'manual') {
      setExcludeTaskIds((prev) => (prev.includes(tid) ? prev : [...prev, tid]));
    }
  };

  const handleRestoreExcluded = (tid: string) => {
    setExcludeTaskIds((prev) => prev.filter((x) => x !== tid));
  };

  const openWindowEditor = (tk: {
    task_id: string;
    title: string;
    first_active_at?: string | null;
    last_active_at: string | null;
    time_window?: TaskTimeWindow | null;
  }) => {
    const existing = taskTimeWindows[tk.task_id] || tk.time_window || null;
    setEditingWindowTask({
      taskId: tk.task_id,
      title: tk.title,
      firstAt: tk.first_active_at || null,
      lastAt: tk.last_active_at || null,
    });
    setWinStartInput(isoToLocalInput(existing?.start_at ?? tk.first_active_at));
    setWinEndInput(isoToLocalInput(existing?.end_at ?? tk.last_active_at));
  };

  const applyWindowEditor = () => {
    if (!editingWindowTask) return;
    const sa = winStartInput.trim() || null;
    const ea = winEndInput.trim() || null;
    setTaskTimeWindows((prev) => {
      const next = { ...prev };
      if (!sa && !ea) {
        delete next[editingWindowTask.taskId];
      } else {
        next[editingWindowTask.taskId] = { start_at: sa, end_at: ea };
      }
      return next;
    });
    setEditingWindowTask(null);
  };

  const clearTaskWindow = (tid: string) => {
    setTaskTimeWindows((prev) => {
      const next = { ...prev };
      delete next[tid];
      return next;
    });
    if (editingWindowTask?.taskId === tid) setEditingWindowTask(null);
  };

  const handleCopySummary = () => {
    if (!data || !t) return;
    const subCash = t.sub_cash_alloc_usd ?? 0;
    const totalCash = t.total_cash_usd ?? (t.api_cash_usd + subCash);
    const kwSuffix = kwSearch.committed.trim()
      ? tr(' | 关键词：{kw}', ' | Keywords: {kw}', { kw: kwSearch.committed.trim() })
      : '';
    const childSuffix =
      t.expanded_child_tasks > 0
        ? tr(' (+{n} 子任务)', ' (+{n} subagents)', { n: t.expanded_child_tasks })
        : '';
    const creditNote =
      t.credit_covered_usd > 0
        ? tr('（另有赠金抵扣 {credit}）', ' (+ {credit} promo credits)', {
            credit: fmtCost(t.credit_covered_usd, currency, fx),
          })
        : '';
    const roiNote =
      t.sub_roi_multiple !== null && t.sub_roi_multiple !== undefined
        ? tr('（订阅回报 {r}x）', ' ({r}x sub leverage)', { r: t.sub_roi_multiple })
        : '';
    const lines = [
      tr('【任务包核算】{name}', '[Task Bundle] {name}', {
        name: nameInput || tr('未命名任务包', 'Untitled Bundle'),
      }),
      tr('范围：{scope}{kw}', 'Scope: {scope}{kw}', {
        scope:
          scopeMode === 'all'
            ? tr('包内任务全周期', 'All-time for bundled tasks')
            : `${pageStartDate} ~ ${pageEndDate}`,
        kw: kwSuffix,
      }),
      tr(
        '规模：{roots} 个主任务{children} | {req} 轮请求 | {days} 活跃天',
        'Scale: {roots} root tasks{children} | {req} requests | {days} active days',
        { roots: t.matched_root_tasks, children: childSuffix, req: t.requests, days: t.active_days }
      ),
      tr(
        '消耗：总 Token {tot}（新入 {inp} / 缓存读 {cr} / 输出 {out} | 缓存命中 {hit}%）',
        'Tokens: {tot} total (Input {inp} / Cache read {cr} / Output {out} | Hit {hit}%)',
        {
          tot: fmtTokens(t.total_tokens),
          inp: fmtTokens(t.input_uncached),
          cr: fmtTokens(t.cache_read),
          out: fmtTokens(t.output_total),
          hit: t.cache_hit_rate,
        }
      ),
      tr(
        '实付：实际现金 {cash} = 订阅月费分摊 {subCash} + 独立 API 实付 {api}{creditNote}',
        'Cash: {cash} total = Sub alloc {subCash} + API cash {api}{creditNote}',
        {
          cash: fmtCost(totalCash, currency, fx),
          subCash: fmtCost(subCash, currency, fx),
          api: fmtCost(t.api_cash_usd, currency, fx),
          creditNote,
        }
      ),
      tr(
        '等效：等效 API 总价值 {equiv}{roiNote}',
        'Equiv.: {equiv} API value{roiNote}',
        {
          equiv: fmtCost(t.total_equiv_usd, currency, fx),
          roiNote,
        }
      ),
      tr('按助手：{list}', 'By agent: {list}', {
        list: data.by_agent
          .map(
            (a) =>
              `${agentLabel(a.agent_group)} ${fmtTokens(a.total_tokens)} (${a.share_tokens_pct}% · ${tr('实付', 'Cash')} ${fmtCost(
                a.total_cash_usd ?? a.api_cash_usd,
                currency,
                fx
              )})`
          )
          .join(' / '),
      }),
      tr('核心模型：{list}', 'Top models: {list}', {
        list: data.by_model
          .slice(0, 5)
          .map(
            (m) =>
              `${m.model} ${tr('实付', 'Cash')} ${fmtCost(m.total_cash_usd ?? m.api_cash_usd, currency, fx)} / ${tr(
                '等效',
                'Equiv.'
              )} ${fmtCost(m.total_equiv_usd, currency, fx)}`
          )
          .join(isEn ? '; ' : '；'),
      }),
    ];
    navigator.clipboard?.writeText(lines.join('\n')).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    });
  };

  const totTok = Math.max(1, t?.total_tokens || 1);
  const pctIn = ((t?.input_uncached || 0) / totTok) * 100;
  const pctCr = ((t?.cache_read || 0) / totTok) * 100;
  const pctCw = ((t?.cache_write || 0) / totTok) * 100;
  const pctOut = ((t?.output_total || 0) / totTok) * 100;
  const maxDayTok = Math.max(1, ...(data?.daily_series || []).map((d) => d.total_tokens));

  const inputCls = `rounded-lg border px-2.5 py-1.5 text-xs ${
    isDark ? 'border-slate-700 bg-slate-950 text-slate-100' : 'border-slate-300 bg-white text-slate-900'
  }`;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-3 backdrop-blur-[2px] sm:p-5"
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[92vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border shadow-2xl ${
          isDark ? 'border-slate-700 bg-slate-900 text-slate-100' : 'border-slate-200 bg-white text-slate-900'
        }`}
      >
        {/* Header */}
        <div className={`flex flex-wrap items-center justify-between gap-2 border-b px-5 py-3.5 ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
          <div className="flex items-center gap-2.5 min-w-0">
            <FolderArchive className="h-5 w-5 shrink-0 text-indigo-400" />
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h3 className="truncate text-sm font-bold">{nameInput || tr('任务打包核算', 'Task Bundle Analysis')}</h3>
                {bundleId ? (
                  <span className="rounded bg-indigo-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-300 whitespace-nowrap">
                    {tr('已保存专题包', 'Saved Bundle')}
                  </span>
                ) : (
                  <span className="rounded bg-slate-700/60 px-1.5 py-0.5 text-[10px] text-slate-300 whitespace-nowrap">
                    {tr('临时合算', 'Ad-hoc')}
                  </span>
                )}
                {saveMsg && (
                  <span className={`text-[11px] ${saveMsg.kind === 'failed' || saveMsg.kind === 'min_one' ? 'text-rose-400' : 'text-emerald-400'}`}>
                    {renderSaveMsg(saveMsg)}
                  </span>
                )}
              </div>
              <p className="text-[11px] text-slate-400">
                {tr(
                  '自动去重汇总（父子任务同选不重复计费），与首页同口径核算实际现金支出（按月订阅分摊 + 独立 API）与等效 API 总价值',
                  'Auto-deduplicates parent/child tasks and computes actual cash (monthly sub allocation + API cash) alongside equiv. API value.'
                )}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <button
              type="button"
              onClick={handleCopySummary}
              disabled={!data}
              className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 transition whitespace-nowrap ${
                isDark ? 'border-slate-700 bg-slate-950 hover:bg-slate-800' : 'border-slate-300 bg-white hover:bg-slate-50'
              }`}
              title={tr('复制纯文本汇总用于汇报或复盘', 'Copy plain-text summary for reporting or review')}
            >
              {copied ? <Check className="h-3.5 w-3.5 text-emerald-400" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? tr('已复制', 'Copied') : tr('复制汇总', 'Copy Summary')}
            </button>
            <button
              type="button"
              onClick={() => setEditingMeta((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 font-medium text-white hover:bg-indigo-500 whitespace-nowrap"
            >
              <Save className="h-3.5 w-3.5" />
              {bundleId ? tr('编辑规则/保存', 'Edit Rules') : tr('保存为专题包', 'Save Bundle')}
            </button>
            {bundleId && (
              <button
                type="button"
                onClick={handleDeleteBundle}
                disabled={saving}
                className="inline-flex items-center gap-1 rounded-lg bg-rose-500/15 px-2 py-1 text-rose-400 hover:bg-rose-500/25"
                title={tr('删除此专题任务包（不影响底层任务数据）', 'Delete this bundle (keeps underlying task data intact)')}
                aria-label={tr('删除此专题任务包', 'Delete bundle')}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              className={`rounded-lg p-1.5 transition ${isDark ? 'hover:bg-slate-800' : 'hover:bg-slate-100'}`}
              title={tr('关闭 (ESC)', 'Close (ESC)')}
              aria-label={tr('关闭 (ESC)', 'Close (ESC)')}
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Save / Edit Bundle Rule Panel */}
        {editingMeta && (
          <div className={`border-b px-5 py-3 text-xs ${isDark ? 'border-slate-800 bg-slate-950/70' : 'border-slate-200 bg-indigo-50/40'}`}>
            <div className="grid grid-cols-1 items-end gap-2 sm:grid-cols-3">
              <div>
                <label className="mb-1 block text-[10px] text-slate-400">{tr('专题包名称', 'Bundle Name')}</label>
                <input
                  type="text"
                  value={nameInput}
                  onChange={(e) => setNameInput(e.target.value)}
                  placeholder={tr('例如：前端重构 / 研究专题', 'e.g., Frontend Refactor / Research')}
                  className={`${inputCls} w-full`}
                />
              </div>
              <div>
                <label className="mb-1 block text-[10px] text-slate-400">
                  {tr(
                    '动态关键词规则（标题/项目/路径，| 分隔，回车核算）',
                    'Keyword Rules (title/project/path, | sep, Enter)'
                  )}
                </label>
                <div className="flex items-center gap-1.5">
                  <input
                    type="text"
                    {...kwSearch.inputProps}
                    placeholder={tr('例如：usage-hub|refactor|docs', 'e.g., usage-hub|refactor|docs')}
                    className={`${inputCls} min-w-0 flex-1`}
                  />
                  <button
                    type="button"
                    onClick={() => kwSearch.commitNow()}
                    className={`shrink-0 whitespace-nowrap rounded-lg px-2.5 py-1.5 text-xs font-medium transition ${
                      kwSearch.isPending
                        ? 'bg-indigo-600 text-white hover:bg-indigo-500'
                        : isDark
                        ? 'border border-slate-700 bg-slate-800 text-slate-300 hover:bg-slate-700'
                        : 'border border-slate-300 bg-slate-100 text-slate-700 hover:bg-slate-200'
                    }`}
                    title={tr('立即按当前关键词重新核算', 'Apply keywords and recalculate now')}
                  >
                    {tr('应用', 'Apply')}
                  </button>
                </div>
              </div>
              <div>
                <label className="mb-1 block text-[10px] text-slate-400">{tr('备注说明（选填）', 'Notes (optional)')}</label>
                <input
                  type="text"
                  value={descInput}
                  onChange={(e) => setDescInput(e.target.value)}
                  placeholder={tr('例如：跨 Codex + Hanako 成本复盘', 'e.g., Cross-agent sprint review')}
                  className={`${inputCls} w-full`}
                />
              </div>
            </div>
            <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
              <span className="text-[11px] text-slate-400">
                {tr('当前包含：手工勾选 {n} 条任务', 'Included: {n} selected', { n: taskIds.length })}
                {kwSearch.draft.trim()
                  ? tr(' + 关键词「{kw}」', ' + keyword "{kw}"', { kw: kwSearch.draft.trim() })
                  : ''}
                {excludeTaskIds.length > 0
                  ? tr(' · 已排除 {n} 条', ' · {n} excluded', { n: excludeTaskIds.length })
                  : ''}
                {Object.keys(taskTimeWindows).length > 0
                  ? tr(' · 时间切片 {n} 条', ' · {n} sliced', { n: Object.keys(taskTimeWindows).length })
                  : ''}
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setEditingMeta(false)}
                  className={`rounded-lg px-2.5 py-1 whitespace-nowrap ${isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-200 text-slate-700'}`}
                >
                  {tr('收起', 'Collapse')}
                </button>
                <button
                  type="button"
                  onClick={handleSaveBundle}
                  disabled={saving || !nameInput.trim()}
                  className="rounded-lg bg-emerald-600 px-3 py-1 font-medium text-white hover:bg-emerald-500 disabled:opacity-50 whitespace-nowrap"
                >
                  {saving ? tr('保存中...', 'Saving...') : bundleId ? tr('更新专题包', 'Update Bundle') : tr('确认保存', 'Save Bundle')}
                </button>
              </div>
            </div>
          </div>
        )}

        {/* Controls Strip */}
        <div className={`flex flex-wrap items-center justify-between gap-2 border-b px-5 py-2 text-xs ${isDark ? 'border-slate-800 bg-slate-950/40' : 'border-slate-200 bg-slate-50'}`}>
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex rounded-lg border border-slate-700/70 p-0.5">
              <button
                type="button"
                onClick={() => setScopeMode('all')}
                className={`rounded-md px-2.5 py-0.5 text-[11px] font-medium transition whitespace-nowrap ${
                  scopeMode === 'all' ? 'bg-indigo-600 text-white' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                {tr('包内全周期（推荐）', 'All-time (recommended)')}
              </button>
              <button
                type="button"
                onClick={() => setScopeMode('page')}
                className={`rounded-md px-2.5 py-0.5 text-[11px] font-medium transition whitespace-nowrap ${
                  scopeMode === 'page' ? 'bg-indigo-600 text-white' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                {tr('仅当前日期', 'Page range')} ({pageStartDate === 'all' ? tr('迄今为止', 'All time') : `${pageStartDate}~${pageEndDate}`})
              </button>
            </div>

            <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-slate-400 whitespace-nowrap">
              <input
                type="checkbox"
                checked={includeChildren}
                onChange={(e) => setIncludeChildren(e.target.checked)}
                className="rounded border-slate-600"
              />
              {tr('自动并入关联子任务消耗', 'Include subagents')}
            </label>

            <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-indigo-300 whitespace-nowrap">
              <input
                type="checkbox"
                checked={includeBackfill}
                onChange={(e) => setIncludeBackfill(e.target.checked)}
                className="rounded border-slate-600"
              />
              {tr('对照早期历史补录（独立统计）', 'Compare early backfill (separate)')}
            </label>
          </div>
          {loading && <span className="text-[11px] text-slate-400">{tr('核算中...', 'Calculating...')}</span>}
        </div>

        {/* Body */}
        <div className="flex-1 space-y-5 overflow-y-auto p-5">
          {loading && !data ? (
            <div className="py-16 text-center text-xs text-slate-400">
              {tr('正在合算任务包用量与费用...', 'Calculating bundle usage & cost...')}
            </div>
          ) : !data || !t || t.matched_root_tasks === 0 ? (
            <div className="py-16 text-center text-xs text-slate-400">
              {tr(
                '当前未匹配到任何任务，请在上方填入关键词或回到任务页勾选任务',
                'No matching tasks. Enter keyword rules above or select tasks from the Tasks view.'
              )}
            </div>
          ) : (
            <>
              {/* Top 4 KPI Cards */}
              <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                <div className={`rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
                  <div className="text-[11px] text-slate-400">{tr('打包规模', 'Bundle Size')}</div>
                  <div className="mt-1 flex items-baseline gap-1.5 tabular-nums">
                    <span className="text-xl font-bold">{t.matched_root_tasks}</span>
                    <span className="text-xs text-slate-400">{tr('主任务', isEn && t.matched_root_tasks === 1 ? 'root task' : 'root tasks')}</span>
                    {t.expanded_child_tasks > 0 && (
                      <span className="rounded bg-violet-500/15 px-1.5 py-0.5 text-[10px] text-violet-300 whitespace-nowrap">
                        +{t.expanded_child_tasks} {tr('子任务', isEn && t.expanded_child_tasks === 1 ? 'sub' : 'subs')}
                      </span>
                    )}
                  </div>
                  <div className="mt-1.5 text-[10px] text-slate-400 tabular-nums">
                    {tr('{req} 轮 · {tools} 工具 · {days} 天', '{req} req · {tools} tools · {days}d', {
                      req: t.requests.toLocaleString(),
                      tools: t.tool_calls.toLocaleString(),
                      days: t.active_days,
                    })}
                    {t.errors > 0 && (
                      <span className="ml-1 text-rose-400">
                        · {tr('异常 {n}', '{n} err', { n: t.errors })}
                      </span>
                    )}
                  </div>
                </div>

                <div className={`rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
                  <div className="text-[11px] text-slate-400">{tr('合计消耗 Token', 'Total Tokens')}</div>
                  <div className="mt-1 flex items-baseline gap-2 tabular-nums">
                    <span className="text-xl font-bold text-indigo-300">{fmtTokens(t.total_tokens)}</span>
                    <span className="text-[11px] text-emerald-400">
                      {tr('命中 {pct}%', '{pct}% hit', { pct: t.cache_hit_rate })}
                    </span>
                  </div>
                  <div className="mt-1.5 flex h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                    <div className="bg-emerald-500" style={{ width: `${pctCr}%` }} />
                    <div className="bg-indigo-500" style={{ width: `${pctIn}%` }} />
                    <div className="bg-amber-500" style={{ width: `${pctCw}%` }} />
                    <div className="bg-cyan-400" style={{ width: `${pctOut}%` }} />
                  </div>
                  <div className="mt-1 flex flex-wrap gap-x-2 text-[10px] text-slate-400 tabular-nums">
                    <span>{tr('入', 'In')} {fmtTokens(t.input_uncached)}</span>
                    <span>{tr('缓', 'Cache')} {fmtTokens(t.cache_read)}</span>
                    <span>{tr('出', 'Out')} {fmtTokens(t.output_total)}</span>
                  </div>
                </div>

                <div
                  className={`rounded-xl border p-3 ${isDark ? 'border-sky-500/30 bg-slate-950/60' : 'border-sky-200 bg-sky-50/30'}`}
                  title={tr(
                    '等效 API 总价值 {equiv}（订阅包内等效 {subEq}）；与首页/工作台账同口径按月用量权重分摊订阅月费',
                    'Equiv. API value {equiv} (sub equiv. {subEq}); monthly subscription fees are prorated by usage share matching Overview & Work Ledger.',
                    {
                      equiv: fmtCost(t.total_equiv_usd, currency, fx),
                      subEq: fmtCost(t.sub_equiv_usd, currency, fx),
                    }
                  )}
                >
                  <div className="text-[11px] text-slate-400">{tr('等效 API 总价值 / 实付现金', 'Equiv. API Value / Cash')}</div>
                  <div className="mt-1 flex flex-wrap items-baseline gap-2 tabular-nums">
                    <span className="text-xl font-bold text-sky-400">
                      {fmtCost(t.total_equiv_usd, currency, fx)}
                    </span>
                    {t.sub_roi_multiple !== null && t.sub_roi_multiple !== undefined && (
                      <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-400 whitespace-nowrap">
                        {tr('{r}x 回报', '{r}x ROI', { r: t.sub_roi_multiple })}
                      </span>
                    )}
                  </div>
                  {(() => {
                    const allEq = Math.max(1e-6, t.total_equiv_usd || 1);
                    return (
                      <div className="mt-1.5 flex h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                        <div className="bg-sky-400" style={{ width: `${(t.sub_equiv_usd / allEq) * 100}%` }} title={tr('订阅包内等效 API', 'Subscription equiv. API')} />
                        <div className="bg-teal-400" style={{ width: `${(t.credit_covered_usd / allEq) * 100}%` }} title={tr('订阅赠金抵扣', 'Promo credits')} />
                        <div className="bg-amber-500" style={{ width: `${(t.api_cash_usd / allEq) * 100}%` }} title={tr('按量 API 实际支出', 'Independent API cash')} />
                      </div>
                    );
                  })()}
                  <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10px] tabular-nums">
                    <span className="font-semibold text-violet-300">
                      {tr('实付', 'Cash')}{' '}
                      {fmtCost(t.total_cash_usd ?? (t.api_cash_usd + (t.sub_cash_alloc_usd ?? 0)), currency, fx)}
                    </span>
                    <span className="text-slate-400">
                      {tr('（订阅分摊 {sub} + API ', '(Sub {sub} + API ', {
                        sub: fmtCost(t.sub_cash_alloc_usd ?? 0, currency, fx),
                      })}
                      <span className="text-amber-400">{fmtCost(t.api_cash_usd, currency, fx)}</span>
                      {tr('）', ')')}
                    </span>
                    {t.credit_covered_usd > 0 && (
                      <span className="rounded bg-teal-500/15 px-1 py-0.5 font-medium text-teal-300">
                        {tr('赠金', 'Credit')} {fmtCost(t.credit_covered_usd, currency, fx)}
                      </span>
                    )}
                  </div>
                </div>

                <div className={`rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
                  <div className="text-[11px] text-slate-400">{tr('缓存节省 / 系统开销 / 耗时', 'Cache Saved / Overhead / Time')}</div>
                  <div className="mt-1 flex items-baseline gap-2 tabular-nums">
                    <span className="text-xl font-bold text-emerald-400">
                      {fmtCost(t.cache_savings_usd, currency, fx)}
                    </span>
                    <span className="text-[10px] text-slate-400">{tr('缓存省下', 'saved')}</span>
                  </div>
                  <div className="mt-1.5 text-[10px] text-slate-400 tabular-nums">
                    {tr('系统开销 {pct}% · 模型耗时 {dur}', 'Overhead {pct}% · LLM time {dur}', {
                      pct: t.overhead_ratio,
                      dur: fmtDuration(t.total_llm_duration_ms),
                    })}
                  </div>
                </div>
              </div>

              {/* By Agent Breakdown + Daily Mini Bars */}
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                <div className={`rounded-xl border p-3.5 ${isDark ? 'border-slate-800 bg-slate-950/50' : 'border-slate-200 bg-slate-50/70'}`}>
                  <div className="mb-2.5 text-xs font-semibold text-slate-300">
                    {tr('一、按助手拆解（跨助手协作分布）', '1. By Agent (Cross-Agent Mix)')}
                  </div>
                  <div className="space-y-2.5 text-xs tabular-nums">
                    {data.by_agent.map((a) => (
                      <div key={a.agent_group} className="space-y-1">
                        <div className="flex items-center justify-between gap-2">
                          <span className="inline-flex items-center gap-1.5 font-medium">
                            <span className="h-2 w-2 rounded-full" style={{ backgroundColor: agentColor(a.agent_group) }} />
                            {agentLabel(a.agent_group)}
                            <span className="text-[10px] text-slate-400">
                              {tr('({t}任务 · {r}轮)', '({t} tasks · {r} req)', { t: a.tasks, r: a.requests })}
                            </span>
                          </span>
                          <span className="font-semibold">
                            {fmtTokens(a.total_tokens)} <span className="text-[10px] font-normal text-slate-400">({a.share_tokens_pct}%)</span>
                          </span>
                        </div>
                        <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                          <div
                            className="h-full rounded-full"
                            style={{ width: `${Math.max(2, a.share_tokens_pct)}%`, backgroundColor: agentColor(a.agent_group) }}
                          />
                        </div>
                        <div className="flex flex-wrap gap-x-2.5 gap-y-0.5 text-[10px] text-slate-400">
                          <span className="font-semibold text-violet-300">
                            {tr('实付', 'Cash')}{' '}
                            {fmtCost(a.total_cash_usd ?? (a.api_cash_usd + (a.sub_cash_alloc_usd ?? 0)), currency, fx)}
                          </span>
                          {(a.sub_cash_alloc_usd ?? 0) > 0 && (
                            <span>
                              {tr('订阅分摊', 'Sub')} {fmtCost(a.sub_cash_alloc_usd ?? 0, currency, fx)}
                            </span>
                          )}
                          {a.api_cash_usd > 0 && (
                            <span className="text-amber-400">API {fmtCost(a.api_cash_usd, currency, fx)}</span>
                          )}
                          {a.credit_covered_usd > 0 && (
                            <span className="text-teal-300">{tr('赠金', 'Credit')} {fmtCost(a.credit_covered_usd, currency, fx)}</span>
                          )}
                          <span className="text-sky-400">
                            {tr('等效', 'Equiv.')} {fmtCost(a.total_equiv_usd, currency, fx)}
                            {a.sub_roi_multiple ? ` (${a.sub_roi_multiple}x)` : ''}
                          </span>
                          <span>{tr('命中 {pct}%', '{pct}% hit', { pct: a.cache_hit_rate })}</span>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>

                <div className={`rounded-xl border p-3.5 ${isDark ? 'border-slate-800 bg-slate-950/50' : 'border-slate-200 bg-slate-50/70'}`}>
                  <div className="mb-2.5 flex items-center justify-between text-xs">
                    <span className="font-semibold text-slate-300">
                      {tr('二、按日消耗节奏（共 {n} 天）', '2. Daily Usage Pace ({n} days)', { n: data.daily_series.length })}
                    </span>
                    {t.first_active_at && (
                      <span className="text-[10px] text-slate-500 tabular-nums">
                        {t.first_active_at.slice(0, 10)} ~ {(t.last_active_at || '').slice(0, 10)}
                      </span>
                    )}
                  </div>
                  {data.daily_series.length === 0 ? (
                    <div className="py-8 text-center text-xs text-slate-500">{tr('无按日数据', 'No daily data')}</div>
                  ) : (
                    <div className="max-h-48 space-y-1.5 overflow-y-auto pr-1 text-[11px] tabular-nums">
                      {data.daily_series.map((d) => {
                        const w = Math.max(4, Math.round((d.total_tokens / maxDayTok) * 100));
                        return (
                          <div
                            key={d.date}
                            className="flex items-center gap-2"
                            title={tr(
                              '{date} · 实付 {cash}（订阅分摊 {sub} + API {api}）· 等效 {equiv}',
                              '{date} · Cash {cash} (Sub {sub} + API {api}) · Equiv. {equiv}',
                              {
                                date: d.date,
                                cash: fmtCost(d.total_cash_usd ?? d.api_cash_usd, currency, fx),
                                sub: fmtCost(d.sub_cash_alloc_usd ?? 0, currency, fx),
                                api: fmtCost(d.api_cash_usd, currency, fx),
                                equiv: fmtCost(d.total_equiv_usd, currency, fx),
                              }
                            )}
                          >
                            <span className="w-20 shrink-0 text-slate-400">{d.date}</span>
                            <div className="flex-1 h-2 overflow-hidden rounded-full bg-slate-800">
                              <div className="h-full rounded-full bg-indigo-500" style={{ width: `${w}%` }} />
                            </div>
                            <span className="w-16 shrink-0 text-right font-medium">{fmtTokens(d.total_tokens)}</span>
                            <span className="hidden w-16 shrink-0 text-right text-violet-300 sm:inline">
                              {fmtCost(d.total_cash_usd ?? d.api_cash_usd, currency, fx)}
                            </span>
                            <span className="w-20 shrink-0 text-right text-sky-400">
                              {fmtCost(d.total_equiv_usd, currency, fx)}
                            </span>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              </div>

              {/* Section 3: By Model */}
              <div>
                <div className="mb-2 text-xs font-semibold text-slate-300">
                  {tr('三、按模型与渠道拆解（共 {n} 项）', '3. By Model & Account ({n} items)', { n: data.by_model.length })}
                </div>
                <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-xs tabular-nums">
                      <thead className={`border-b whitespace-nowrap ${isDark ? 'border-slate-800 bg-slate-950/70 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                        <tr>
                          <th className="py-2 pl-3 pr-2">{tr('模型', 'Model')}</th>
                          <th className="py-2 px-2">{tr('Agent / 计费渠道', 'Agent / Account')}</th>
                          <th className="py-2 px-2 text-right">{tr('轮次', 'Req')}</th>
                          <th className="py-2 px-2 text-right">{tr('总 Token', 'Total Tokens')}</th>
                          <th className="py-2 px-2 text-right">{tr('命中率', 'Hit %')}</th>
                          <th className="py-2 px-2 text-right">{tr('实付现金（分摊/API）', 'Cash (Alloc / API)')}</th>
                          <th className="py-2 px-2 text-right">{tr('赠金抵扣', 'Credits')}</th>
                          <th className="py-2 pl-2 pr-3 text-right">{tr('等效 API 价值', 'Equiv. API Value')}</th>
                        </tr>
                      </thead>
                      <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                        {data.by_model.map((m, i) => {
                          const rowCash = m.total_cash_usd ?? (m.api_cash_usd + (m.sub_cash_alloc_usd ?? 0));
                          const isPureApi = m.api_cash_usd > 0 && (m.sub_cash_alloc_usd ?? 0) <= 0;
                          return (
                            <tr key={`${m.model}-${m.agent_group}-${m.account_id}-${i}`}>
                              <td className="py-2 pl-3 pr-2 font-mono font-semibold text-indigo-300">{m.model}</td>
                              <td className="py-2 px-2 text-slate-300">
                                {agentLabel(m.agent_group)} ·{' '}
                                <span className="text-[11px] text-slate-400">
                                  {localizeAccountName(m.account_name, m.account_id, lang)}
                                </span>
                              </td>
                              <td className="py-2 px-2 text-right">{m.requests}</td>
                              <td className="py-2 px-2 text-right font-medium">{fmtTokens(m.total_tokens)}</td>
                              <td className="py-2 px-2 text-right text-emerald-400">{m.cache_hit_rate}%</td>
                              <td className="py-2 px-2 text-right whitespace-nowrap">
                                {rowCash > 0 ? (
                                  <span className={isPureApi ? 'font-semibold text-amber-400' : 'font-semibold text-violet-300'}>
                                    {isPureApi ? 'API ' : tr('分摊 ', 'Sub ')}
                                    {fmtCost(rowCash, currency, fx)}
                                  </span>
                                ) : (
                                  <span className="text-slate-500">—</span>
                                )}
                              </td>
                              <td className="py-2 px-2 text-right text-teal-300">
                                {m.credit_covered_usd > 0 ? fmtCost(m.credit_covered_usd, currency, fx) : '—'}
                              </td>
                              <td className="py-2 pl-2 pr-3 text-right font-semibold text-sky-400">
                                {fmtCost(m.total_equiv_usd, currency, fx)}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>

              {/* Section 4: Tasks in Bundle */}
              <div>
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span className="font-semibold text-slate-300">
                    {tr(
                      '四、包内逐任务明细（共 {n} 个主任务，点击任务行查看详情）',
                      '4. Bundled Tasks ({n} root tasks, click a row for details)',
                      { n: data.tasks.length }
                    )}
                  </span>
                  <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                    {(data.excluded_tasks || []).map((ex) => (
                      <button
                        key={ex.task_id}
                        type="button"
                        onClick={() => handleRestoreExcluded(ex.task_id)}
                        className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-2 py-0.5 text-rose-300 hover:bg-rose-500/25"
                        title={tr('点击撤销排除（{proj}）', 'Click to restore ({proj})', {
                          proj: localizeProjectName(ex.project_name, lang),
                        })}
                      >
                        {tr('已排除：{title}', 'Excluded: {title}', { title: ex.title.slice(0, 16) })} ×
                      </button>
                    ))}
                    {Object.entries(taskTimeWindows).map(([wtid, wobj]) => (
                      <span
                        key={wtid}
                        className="inline-flex items-center gap-1 rounded bg-amber-500/15 px-2 py-0.5 text-amber-300"
                      >
                        <Clock className="h-3 w-3" />
                        <span>
                          {wtid.slice(0, 14)} ({formatWindowShort(wobj)})
                        </span>
                        <button
                          type="button"
                          onClick={() => clearTaskWindow(wtid)}
                          className="ml-0.5 hover:text-white"
                          title={tr('清除此任务时间切片', 'Clear time slice')}
                          aria-label={tr('清除此任务时间切片', 'Clear time slice')}
                        >
                          ×
                        </button>
                      </span>
                    ))}
                  </div>
                </div>

                {editingWindowTask && (
                  <div className={`mb-2.5 rounded-xl border p-3 text-xs ${isDark ? 'border-amber-500/40 bg-amber-950/20' : 'border-amber-300 bg-amber-50/70'}`}>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="font-semibold text-amber-300">
                        {tr('设置会话时间切片：{title}', 'Time slice: {title}', { title: editingWindowTask.title })}
                      </div>
                      <div className="text-[11px] text-slate-400 tabular-nums">
                        {tr('全长范围：', 'Full span: ')}
                        {fmtDateTime(editingWindowTask.firstAt)} ~ {fmtDateTime(editingWindowTask.lastAt)}
                      </div>
                    </div>
                    <div className="mt-2 flex flex-wrap items-center gap-2">
                      <label className="flex items-center gap-1.5">
                        <span className="text-slate-400">{tr('开始', 'Start')}</span>
                        <input
                          type="datetime-local"
                          value={winStartInput}
                          onChange={(e) => setWinStartInput(e.target.value)}
                          className={inputCls}
                        />
                      </label>
                      <label className="flex items-center gap-1.5">
                        <span className="text-slate-400">{tr('结束', 'End')}</span>
                        <input
                          type="datetime-local"
                          value={winEndInput}
                          onChange={(e) => setWinEndInput(e.target.value)}
                          className={inputCls}
                        />
                      </label>
                      <button
                        type="button"
                        onClick={applyWindowEditor}
                        className="rounded-lg bg-amber-600 px-3 py-1 font-medium text-white hover:bg-amber-500 whitespace-nowrap"
                      >
                        {tr('应用切片', 'Apply Slice')}
                      </button>
                      {taskTimeWindows[editingWindowTask.taskId] && (
                        <button
                          type="button"
                          onClick={() => clearTaskWindow(editingWindowTask.taskId)}
                          className="rounded-lg bg-rose-500/20 px-2.5 py-1 text-rose-300 hover:bg-rose-500/30 whitespace-nowrap"
                        >
                          {tr('清除切片', 'Clear Slice')}
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => setEditingWindowTask(null)}
                        className={`rounded-lg px-2.5 py-1 whitespace-nowrap ${isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-200 text-slate-700'}`}
                      >
                        {tr('取消', 'Cancel')}
                      </button>
                    </div>
                  </div>
                )}

                <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-xs tabular-nums">
                      <thead className={`border-b whitespace-nowrap ${isDark ? 'border-slate-800 bg-slate-950/70 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                        <tr>
                          <th className="py-2 pl-3 pr-2">{tr('任务名称 / 项目', 'Task / Project')}</th>
                          <th className="py-2 px-2">{tr('Agent', 'Agent')}</th>
                          <th className="py-2 px-2">{tr('模型', 'Models')}</th>
                          <th className="py-2 px-2 text-right">{tr('总 Token / 占比', 'Tokens / Share')}</th>
                          <th className="py-2 px-2 text-right">{tr('费用分账', 'Cost Split')}</th>
                          <th className="py-2 px-2 text-right">{tr('最近活跃', 'Last Active')}</th>
                          <th className="py-2 pl-1 pr-3 text-right">{tr('操作', 'Actions')}</th>
                        </tr>
                      </thead>
                      <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                        {data.tasks.slice(0, visibleTaskLimit).map((tk) => (
                          <tr
                            key={tk.task_id}
                            onClick={() => {
                              onClose();
                              onSelectTask(tk.task_id);
                            }}
                            className={`cursor-pointer transition ${isDark ? 'hover:bg-slate-800/70' : 'hover:bg-slate-50'}`}
                          >
                            <td className="max-w-[270px] py-2 pl-3 pr-2">
                              <div className="flex items-center gap-1 font-medium">
                                <span className="truncate" title={tk.title}>
                                  {tk.title}
                                </span>
                                <ExternalLink className="h-3 w-3 shrink-0 text-slate-500" />
                              </div>
                              <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-500">
                                <span className="truncate">{localizeProjectName(tk.project_name, lang)}</span>
                                {tk.child_count > 0 && (
                                  <span className="rounded bg-violet-500/15 px-1 text-violet-300 whitespace-nowrap">
                                    +{tk.child_count} {tr('子任务', isEn && tk.child_count === 1 ? 'sub' : 'subs')}
                                  </span>
                                )}
                                <span className="rounded bg-slate-800 px-1 text-slate-400 whitespace-nowrap">
                                  {tk.match_source === 'keyword'
                                    ? tr('关键词命中', 'Keyword')
                                    : tk.match_source === 'both'
                                    ? tr('勾选+关键词', 'Selected + KW')
                                    : tr('手工勾选', 'Selected')}
                                </span>
                                {(tk.time_window || taskTimeWindows[tk.task_id]) && (
                                  <span className="inline-flex items-center gap-0.5 rounded bg-amber-500/15 px-1 text-amber-300 whitespace-nowrap">
                                    <Clock className="h-2.5 w-2.5" />
                                    {tr('已时间切片', 'Sliced')}
                                  </span>
                                )}
                              </div>
                            </td>
                            <td className="whitespace-nowrap py-2 px-2">
                              <div>{agentLabel(tk.agent_group)}</div>
                              {tk.sub_agent_name && <div className="text-[10px] text-slate-400">{tk.sub_agent_name}</div>}
                            </td>
                            <td className="max-w-[180px] py-2 px-2">
                              <div className="flex flex-wrap gap-1">
                                {tk.models.map((m) => (
                                  <span
                                    key={m}
                                    className={`rounded px-1.5 py-0.5 font-mono text-[10px] ${
                                      isDark ? 'bg-slate-800 text-indigo-300' : 'bg-indigo-50 text-indigo-700'
                                    }`}
                                  >
                                    {m}
                                  </span>
                                ))}
                              </div>
                            </td>
                            <td className="whitespace-nowrap py-2 px-2 text-right">
                              <div className="font-semibold">{fmtTokens(tk.total_tokens)}</div>
                              <div className="text-[10px] text-slate-400">
                                {tk.share_tokens_pct}% · {tr('{n}轮', '{n} req', { n: tk.requests })}
                              </div>
                            </td>
                            <td className="whitespace-nowrap py-2 px-2 text-right">
                              {((tk.total_cash_usd ?? (tk.api_cash_usd + (tk.sub_cash_alloc_usd ?? 0))) > 0) && (
                                <div className={`font-semibold ${tk.api_cash_usd > 0 && (tk.sub_cash_alloc_usd ?? 0) <= 0 ? 'text-amber-400' : 'text-violet-300'}`}>
                                  {tr('实付', 'Cash')}{' '}
                                  {fmtCost(tk.total_cash_usd ?? (tk.api_cash_usd + (tk.sub_cash_alloc_usd ?? 0)), currency, fx)}
                                </div>
                              )}
                              {tk.credit_covered_usd > 0 && (
                                <div className="text-[10px] font-medium text-teal-300">
                                  {tr('赠金', 'Credit')} {fmtCost(tk.credit_covered_usd, currency, fx)}
                                </div>
                              )}
                              {tk.total_equiv_usd > 0 && (
                                <div className="text-[10px] text-sky-400">
                                  {tr('等效', 'Equiv.')} {fmtCost(tk.total_equiv_usd, currency, fx)}
                                </div>
                              )}
                            </td>
                            <td className="whitespace-nowrap py-2 px-2 text-right text-[11px] text-slate-400">
                              {fmtDateTime(tk.last_active_at)}
                            </td>
                            <td className="whitespace-nowrap py-2 pl-1 pr-3 text-right">
                              <div className="inline-flex items-center gap-1">
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    openWindowEditor(tk);
                                  }}
                                  className={`rounded px-1.5 py-0.5 text-[10px] whitespace-nowrap ${
                                    tk.time_window || taskTimeWindows[tk.task_id]
                                      ? 'bg-amber-500/20 text-amber-300 hover:bg-amber-500/30'
                                      : 'bg-slate-800 text-slate-400 hover:bg-amber-500/20 hover:text-amber-300'
                                  }`}
                                  title={tr('对该会话按开始/结束时间切片', 'Slice this session by start/end time')}
                                >
                                  {tr('切片', 'Slice')}
                                </button>
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleRemoveTask(tk.task_id, tk.match_source);
                                  }}
                                  className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-400 hover:bg-rose-500/20 hover:text-rose-400 whitespace-nowrap"
                                  title={
                                    tk.match_source === 'manual'
                                      ? tr('从勾选列表移出', 'Remove from selection')
                                      : tr('排除该误匹配任务', 'Exclude this matched task')
                                  }
                                >
                                  {tk.match_source === 'manual' ? tr('移出', 'Remove') : tr('排除', 'Exclude')}
                                </button>
                              </div>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {data.tasks.length > visibleTaskLimit && (
                    <div
                      className={`flex flex-wrap items-center justify-between gap-2 border-t px-3 py-2 text-[11px] ${
                        isDark ? 'border-slate-800 bg-slate-950/60 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'
                      }`}
                    >
                      <span className="tabular-nums">
                        {tr(
                          '已显示前 {shown} / 共 {total} 条任务（上方汇总与图表已按全量精确核算）',
                          'Showing {shown} of {total} tasks (KPIs & charts above include all tasks)',
                          { shown: Math.min(visibleTaskLimit, data.tasks.length), total: data.tasks.length }
                        )}
                      </span>
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => setVisibleTaskLimit((n) => n + 100)}
                          className={`whitespace-nowrap rounded-lg px-2.5 py-1 font-medium transition ${
                            isDark ? 'bg-slate-800 text-slate-200 hover:bg-slate-700' : 'bg-slate-200 text-slate-700 hover:bg-slate-300'
                          }`}
                        >
                          {tr('加载更多 (+100)', 'Show More (+100)')}
                        </button>
                        <button
                          type="button"
                          onClick={() => setVisibleTaskLimit(data.tasks.length)}
                          className="whitespace-nowrap rounded-lg bg-indigo-500/15 px-2.5 py-1 font-medium text-indigo-300 hover:bg-indigo-500/25"
                        >
                          {tr('展开全部 ({n})', 'Show All ({n})', { n: data.tasks.length })}
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              </div>

              {includeBackfill && data.backfill_summary && (
                <div className={`rounded-xl border border-dashed p-3.5 text-xs ${isDark ? 'border-indigo-500/40 bg-indigo-950/20' : 'border-indigo-300 bg-indigo-50/40'}`}>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 font-semibold text-indigo-300">
                      <ArchiveRestore className="h-4 w-4" />
                      <span>
                        {tr(
                          '[早期历史补录 · 独立统计] Codex 已清理的早期对话（不计入上方精确账单）',
                          '[Early Backfill · Separate] Pruned Codex threads (excluded from exact totals above)'
                        )}
                      </span>
                    </div>
                    <div className="tabular-nums text-slate-300">
                      {tr('{n} 条对话 · 净增 ', '{n} threads · Net ', { n: data.backfill_summary.thread_count })}
                      <strong>{fmtTokens(data.backfill_summary.effective_tokens)}</strong> · {tr('估算价值 ', 'Est. value ')}
                      <strong className="text-sky-400">
                        {fmtCost(data.backfill_summary.estimated_cost_usd, currency, fx)}
                      </strong>
                      {data.backfill_summary.fork_adjusted_threads > 0 && (
                        <span className="ml-1.5 text-[10px] text-amber-400">
                          {tr('(已扣 {n} 条分叉重复 -{tok})', '({n} forks deduped -{tok})', {
                            n: data.backfill_summary.fork_adjusted_threads,
                            tok: fmtTokens(data.backfill_summary.deducted_inherited_tokens),
                          })}
                        </span>
                      )}
                    </div>
                  </div>
                  {(data.backfill_tasks?.length || 0) > 0 && (
                    <div className="mt-2 max-h-40 space-y-1 overflow-y-auto pr-1 text-[11px] tabular-nums">
                      {(data.backfill_tasks || []).map((bt) => (
                        <div key={bt.task_id} className="flex items-center justify-between gap-2 rounded bg-slate-950/50 px-2.5 py-1">
                          <span className="truncate" title={bt.title}>
                            {bt.title} <span className="text-slate-500">· {localizeProjectName(bt.project_name, lang)}</span>
                          </span>
                          <span className="shrink-0 text-slate-300">
                            {fmtTokens(bt.effective_tokens)} · {fmtCost(bt.estimated_cost_usd, currency, fx)}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {includeBackfill && data.skydive_summary && data.skydive_summary.matched_task_count > 0 && (
                <div className={`rounded-xl border border-dashed p-3.5 text-xs ${isDark ? 'border-amber-500/40 bg-amber-950/15' : 'border-amber-300 bg-amber-50/40'}`}>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="font-semibold text-amber-300">
                      {tr(
                        '[Skydive 黑盒观察 · 独立估算] 匹配 {m} / {tot} 条窗口任务（不计入上方精确账单）',
                        '[Skydive Black-Box · Separate Est.] Matched {m} / {tot} window tasks (excluded from exact totals above)',
                        {
                          m: data.skydive_summary.matched_task_count,
                          tot: data.skydive_summary.window_total_tasks,
                        }
                      )}
                    </div>
                    <div className="tabular-nums text-slate-300">
                      {tr('按比例归因 ', 'Attributed ')}
                      <strong className="text-amber-400">+{data.skydive_summary.attributed_delta_pct.toFixed(1)}pp</strong>
                      {data.skydive_summary.window_skydive_delta_pct > data.skydive_summary.attributed_delta_pct && (
                        <span className="ml-1 text-[10px] text-slate-400">
                          {tr('(窗口总净归因 +{w}pp)', '(window net +{w}pp)', {
                            w: data.skydive_summary.window_skydive_delta_pct.toFixed(1),
                          })}
                        </span>
                      )}{' '}
                      · {tr('订阅分摊 ', 'Sub alloc. ')}
                      <strong className="text-violet-300">
                        {fmtCost(data.skydive_summary.est_sub_cash_alloc_usd, currency, fx)}
                      </strong>
                      {data.skydive_summary.est_equiv_usd_high > 0 && (
                        <span className="ml-1.5 text-sky-400">
                          · {tr('等效区间 ', 'Equiv. ')}
                          {fmtCost(data.skydive_summary.est_equiv_usd_low, currency, fx)}~{fmtCost(data.skydive_summary.est_equiv_usd_high, currency, fx)}
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="mt-1 text-[10px] text-slate-400">
                    {tr(
                      '仅基于明文任务标题与官方 7d_weekly 额度差分按匹配占比估算，绝不解密密文，仅供独立参考。',
                      'Estimated strictly from plaintext task titles and official 7d_weekly quota deltas; ciphertext is never decrypted.'
                    )}
                  </div>
                  {(data.skydive_tasks?.length || 0) > 0 && (
                    <div className="mt-2 max-h-36 space-y-1 overflow-y-auto pr-1 text-[11px] tabular-nums">
                      {(data.skydive_tasks || []).slice(0, 30).map((st) => (
                        <div key={st.task_id} className="flex items-center justify-between gap-2 rounded bg-slate-950/50 px-2.5 py-1">
                          <span className="min-w-0 truncate" title={st.request_preview || st.title}>
                            {st.title}
                          </span>
                          <span className="shrink-0 text-slate-400">{fmtDateTime(st.updated_at)}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
};
