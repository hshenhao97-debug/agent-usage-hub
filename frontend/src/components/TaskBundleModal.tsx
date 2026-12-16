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
import { apiDelete, apiPost, apiPut } from '../api';
import { agentColor, agentLabel, fmtCost, fmtDateTime, fmtDuration, fmtTokens } from '../format';
import { TaskBundleAnalyzeResponse, TaskTimeWindow } from '../types';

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

function isoToLocalInput(iso: string | null | undefined): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatWindowShort(w: TaskTimeWindow): string {
  const s = w.start_at ? fmtDateTime(w.start_at) : '不限起';
  const e = w.end_at ? fmtDateTime(w.end_at) : '不限止';
  return `${s} ~ ${e}`;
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
  const [scopeMode, setScopeMode] = useState<'all' | 'page'>('all');
  const [includeChildren, setIncludeChildren] = useState<boolean>(true);
  const [includeBackfill, setIncludeBackfill] = useState<boolean>(false);
  const [taskIds, setTaskIds] = useState<string[]>([]);
  const [excludeTaskIds, setExcludeTaskIds] = useState<string[]>([]);
  const [taskTimeWindows, setTaskTimeWindows] = useState<Record<string, TaskTimeWindow>>({});
  const [keywordQuery, setKeywordQuery] = useState<string>('');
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
  const [saveMsg, setSaveMsg] = useState<string>('');
  const [copied, setCopied] = useState<boolean>(false);

  useEffect(() => {
    if (!target) return;
    setBundleId(target.bundleId);
    setTaskIds(target.taskIds || []);
    setExcludeTaskIds(target.excludeTaskIds || []);
    setTaskTimeWindows(target.taskTimeWindows || {});
    setKeywordQuery(target.keywordQuery || '');
    setNameInput(target.name || (target.keywordQuery ? `专题：${target.keywordQuery}` : '自定义任务包'));
    setDescInput(target.description || '');
    setEditingMeta(Boolean(target.startSaving));
    setEditingWindowTask(null);
    setIncludeBackfill(false);
    setScopeMode('all');
    setSaveMsg('');
    setCopied(false);
  }, [target]);

  useEffect(() => {
    if (!target) return;
    if (taskIds.length === 0 && !keywordQuery.trim()) {
      setData(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    apiPost<TaskBundleAnalyzeResponse>('api/v1/bundles/analyze', {
      bundle_id: bundleId,
      name: nameInput,
      task_ids: taskIds,
      exclude_task_ids: excludeTaskIds,
      task_time_windows: taskTimeWindows,
      keyword_query: keywordQuery.trim(),
      start_date: scopeMode === 'all' ? 'all' : pageStartDate,
      end_date: scopeMode === 'all' ? 'all' : pageEndDate,
      include_children: includeChildren,
      include_historical_backfill: includeBackfill,
    })
      .then((res) => {
        if (!cancelled) setData(res);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [
    target,
    bundleId,
    taskIds,
    excludeTaskIds,
    taskTimeWindows,
    keywordQuery,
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

  const handleSaveBundle = async () => {
    if (!nameInput.trim()) return;
    if (taskIds.length === 0 && !keywordQuery.trim()) {
      setSaveMsg('请至少保留 1 个勾选任务或填写关键词');
      return;
    }
    setSaving(true);
    setSaveMsg('');
    try {
      if (bundleId) {
        await apiPut(`api/v1/bundles/${bundleId}`, {
          name: nameInput.trim(),
          description: descInput.trim(),
          task_ids: taskIds,
          exclude_task_ids: excludeTaskIds,
          task_time_windows: taskTimeWindows,
          keyword_query: keywordQuery.trim(),
        });
        setSaveMsg('专题包已更新');
      } else {
        const res = await apiPost<{ ok: boolean; bundle: { bundle_id: string } }>('api/v1/bundles', {
          name: nameInput.trim(),
          description: descInput.trim(),
          task_ids: taskIds,
          exclude_task_ids: excludeTaskIds,
          task_time_windows: taskTimeWindows,
          keyword_query: keywordQuery.trim(),
        });
        setBundleId(res.bundle.bundle_id);
        setSaveMsg('已保存为专题任务包');
      }
      setEditingMeta(false);
      onBundlesChanged();
    } catch (err: any) {
      setSaveMsg(`保存失败: ${err?.message || err}`);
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
    const lines = [
      `【任务包核算】${nameInput || '未命名任务包'}`,
      `范围：${scopeMode === 'all' ? '包内任务全周期' : `${pageStartDate} ~ ${pageEndDate}`}${keywordQuery.trim() ? ` | 关键词：${keywordQuery.trim()}` : ''}`,
      `规模：${t.matched_root_tasks} 个主任务${t.expanded_child_tasks > 0 ? ` (+${t.expanded_child_tasks} 子任务)` : ''} | ${t.requests} 轮请求 | ${t.active_days} 活跃天`,
      `消耗：总 Token ${fmtTokens(t.total_tokens)}（新入 ${fmtTokens(t.input_uncached)} / 缓存读 ${fmtTokens(t.cache_read)} / 输出 ${fmtTokens(t.output_total)} | 缓存命中 ${t.cache_hit_rate}%）`,
      `费用：等效总成本 ${fmtCost(t.total_equiv_usd, currency, fx)} = 按量 API 实付 ${fmtCost(t.api_cash_usd, currency, fx)} + 订阅赠金抵扣 ${fmtCost(t.credit_covered_usd, currency, fx)} + 订阅折算价值 ${fmtCost(t.sub_equiv_usd, currency, fx)}`,
      `按助手：${data.by_agent.map((a) => `${agentLabel(a.agent_group)} ${fmtTokens(a.total_tokens)} (${a.share_tokens_pct}%)`).join(' / ')}`,
      `核心模型：${data.by_model.slice(0, 5).map((m) => `${m.model} ${fmtCost(m.total_equiv_usd, currency, fx)} (${fmtTokens(m.total_tokens)})`).join('；')}`,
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
                <h3 className="truncate text-sm font-bold">{nameInput || '任务打包核算'}</h3>
                {bundleId ? (
                  <span className="rounded bg-indigo-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-300">
                    已保存专题包
                  </span>
                ) : (
                  <span className="rounded bg-slate-700/60 px-1.5 py-0.5 text-[10px] text-slate-300">
                    临时合算
                  </span>
                )}
                {saveMsg && <span className="text-[11px] text-emerald-400">{saveMsg}</span>}
              </div>
              <p className="text-[11px] text-slate-400">
                自动去重汇总（父子任务同选不重复计费），分别核算独立 API 实付、订阅赠金与订阅折算价值
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <button
              type="button"
              onClick={handleCopySummary}
              disabled={!data}
              className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 transition ${
                isDark ? 'border-slate-700 bg-slate-950 hover:bg-slate-800' : 'border-slate-300 bg-white hover:bg-slate-50'
              }`}
              title="复制纯文本汇总用于汇报或复盘"
            >
              {copied ? <Check className="h-3.5 w-3.5 text-emerald-400" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? '已复制' : '复制汇总'}
            </button>
            <button
              type="button"
              onClick={() => setEditingMeta((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 font-medium text-white hover:bg-indigo-500"
            >
              <Save className="h-3.5 w-3.5" />
              {bundleId ? '编辑规则/保存' : '保存为专题包'}
            </button>
            {bundleId && (
              <button
                type="button"
                onClick={handleDeleteBundle}
                disabled={saving}
                className="inline-flex items-center gap-1 rounded-lg bg-rose-500/15 px-2 py-1 text-rose-400 hover:bg-rose-500/25"
                title="删除此专题任务包（不影响底层任务数据）"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              className={`rounded-lg p-1.5 transition ${isDark ? 'hover:bg-slate-800' : 'hover:bg-slate-100'}`}
              title="关闭 (ESC)"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Save / Edit Bundle Rule Panel */}
        {editingMeta && (
          <div className={`border-b px-5 py-3 text-xs ${isDark ? 'border-slate-800 bg-slate-950/70' : 'border-slate-200 bg-indigo-50/40'}`}>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
              <div>
                <label className="mb-1 block text-[10px] text-slate-400">专题包名称</label>
                <input
                  type="text"
                  value={nameInput}
                  onChange={(e) => setNameInput(e.target.value)}
                  placeholder="例如：前端重构 / 研究专题"
                  className={`${inputCls} w-full`}
                />
              </div>
              <div>
                <label className="mb-1 block text-[10px] text-slate-400">
                  动态关键词规则（支持标题 / 项目 / 工作区路径，多词用 | 分隔）
                </label>
                <input
                  type="text"
                  value={keywordQuery}
                  onChange={(e) => setKeywordQuery(e.target.value)}
                  placeholder="例如：usage-hub|refactor|docs"
                  className={`${inputCls} w-full`}
                />
              </div>
              <div>
                <label className="mb-1 block text-[10px] text-slate-400">备注说明（选填）</label>
                <input
                  type="text"
                  value={descInput}
                  onChange={(e) => setDescInput(e.target.value)}
                  placeholder="例如：跨 Codex + Hanako 成本复盘"
                  className={`${inputCls} w-full`}
                />
              </div>
            </div>
            <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
              <span className="text-[11px] text-slate-400">
                当前包含：手工勾选 {taskIds.length} 条任务
                {keywordQuery.trim() ? ` + 关键词「${keywordQuery.trim()}」` : ''}
                {excludeTaskIds.length > 0 ? ` · 已排除 ${excludeTaskIds.length} 条` : ''}
                {Object.keys(taskTimeWindows).length > 0 ? ` · 时间切片 ${Object.keys(taskTimeWindows).length} 条` : ''}
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setEditingMeta(false)}
                  className={`rounded-lg px-2.5 py-1 ${isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-200 text-slate-700'}`}
                >
                  收起
                </button>
                <button
                  type="button"
                  onClick={handleSaveBundle}
                  disabled={saving || !nameInput.trim()}
                  className="rounded-lg bg-emerald-600 px-3 py-1 font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
                >
                  {saving ? '保存中...' : bundleId ? '更新专题包' : '确认保存'}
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
                className={`rounded-md px-2.5 py-0.5 text-[11px] font-medium transition ${
                  scopeMode === 'all' ? 'bg-indigo-600 text-white' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                包内全周期（推荐）
              </button>
              <button
                type="button"
                onClick={() => setScopeMode('page')}
                className={`rounded-md px-2.5 py-0.5 text-[11px] font-medium transition ${
                  scopeMode === 'page' ? 'bg-indigo-600 text-white' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                仅当前日期 ({pageStartDate === 'all' ? '迄今为止' : `${pageStartDate}~${pageEndDate}`})
              </button>
            </div>

            <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-slate-400">
              <input
                type="checkbox"
                checked={includeChildren}
                onChange={(e) => setIncludeChildren(e.target.checked)}
                className="rounded border-slate-600"
              />
              自动并入关联子任务消耗
            </label>

            <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-indigo-300">
              <input
                type="checkbox"
                checked={includeBackfill}
                onChange={(e) => setIncludeBackfill(e.target.checked)}
                className="rounded border-slate-600"
              />
              对照早期历史补录（独立统计）
            </label>
          </div>
          {loading && <span className="text-[11px] text-slate-400">核算中...</span>}
        </div>

        {/* Body */}
        <div className="flex-1 space-y-5 overflow-y-auto p-5">
          {loading && !data ? (
            <div className="py-16 text-center text-xs text-slate-400">正在合算任务包用量与费用...</div>
          ) : !data || !t || t.matched_root_tasks === 0 ? (
            <div className="py-16 text-center text-xs text-slate-400">
              当前未匹配到任何任务，请在上方填入关键词或回到任务页勾选任务
            </div>
          ) : (
            <>
              {/* Top 4 KPI Cards */}
              <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                <div className={`rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
                  <div className="text-[11px] text-slate-400">打包规模</div>
                  <div className="mt-1 flex items-baseline gap-1.5 tabular-nums">
                    <span className="text-xl font-bold">{t.matched_root_tasks}</span>
                    <span className="text-xs text-slate-400">主任务</span>
                    {t.expanded_child_tasks > 0 && (
                      <span className="rounded bg-violet-500/15 px-1.5 py-0.5 text-[10px] text-violet-300">
                        +{t.expanded_child_tasks} 子任务
                      </span>
                    )}
                  </div>
                  <div className="mt-1.5 text-[10px] text-slate-400 tabular-nums">
                    {t.requests.toLocaleString()} 轮 · {t.tool_calls.toLocaleString()} 工具 · {t.active_days} 天
                    {t.errors > 0 && <span className="ml-1 text-rose-400">· 异常 {t.errors}</span>}
                  </div>
                </div>

                <div className={`rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
                  <div className="text-[11px] text-slate-400">合计消耗 Token</div>
                  <div className="mt-1 flex items-baseline gap-2 tabular-nums">
                    <span className="text-xl font-bold text-indigo-300">{fmtTokens(t.total_tokens)}</span>
                    <span className="text-[11px] text-emerald-400">命中 {t.cache_hit_rate}%</span>
                  </div>
                  <div className="mt-1.5 flex h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                    <div className="bg-emerald-500" style={{ width: `${pctCr}%` }} />
                    <div className="bg-indigo-500" style={{ width: `${pctIn}%` }} />
                    <div className="bg-amber-500" style={{ width: `${pctCw}%` }} />
                    <div className="bg-cyan-400" style={{ width: `${pctOut}%` }} />
                  </div>
                  <div className="mt-1 flex flex-wrap gap-x-2 text-[10px] text-slate-400 tabular-nums">
                    <span>入 {fmtTokens(t.input_uncached)}</span>
                    <span>缓 {fmtTokens(t.cache_read)}</span>
                    <span>出 {fmtTokens(t.output_total)}</span>
                  </div>
                </div>

                <div className={`rounded-xl border p-3 ${isDark ? 'border-amber-500/30 bg-slate-950/60' : 'border-amber-200 bg-amber-50/40'}`}>
                  <div className="text-[11px] text-slate-400">等效 API 总成本（按计费方式拆解）</div>
                  <div className="mt-1 text-xl font-bold tabular-nums text-sky-400">
                    {fmtCost(t.total_equiv_usd, currency, fx)}
                  </div>
                  <div className="mt-1.5 flex flex-wrap gap-x-2 gap-y-0.5 text-[10px] tabular-nums">
                    <span className="font-semibold text-amber-400">
                      独立API {fmtCost(t.api_cash_usd, currency, fx)}
                    </span>
                    {t.credit_covered_usd > 0 && (
                      <span className="font-semibold text-teal-300">
                        赠金 {fmtCost(t.credit_covered_usd, currency, fx)}
                      </span>
                    )}
                    <span className="text-sky-300">
                      订阅等效 {fmtCost(t.sub_equiv_usd, currency, fx)}
                    </span>
                  </div>
                </div>

                <div className={`rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
                  <div className="text-[11px] text-slate-400">缓存节省 / 系统开销 / 耗时</div>
                  <div className="mt-1 flex items-baseline gap-2 tabular-nums">
                    <span className="text-xl font-bold text-emerald-400">
                      {fmtCost(t.cache_savings_usd, currency, fx)}
                    </span>
                    <span className="text-[10px] text-slate-400">缓存省下</span>
                  </div>
                  <div className="mt-1.5 text-[10px] text-slate-400 tabular-nums">
                    系统开销 {t.overhead_ratio}% · 模型耗时 {fmtDuration(t.total_llm_duration_ms)}
                  </div>
                </div>
              </div>

              {/* By Agent Breakdown + Daily Mini Bars */}
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                <div className={`rounded-xl border p-3.5 ${isDark ? 'border-slate-800 bg-slate-950/50' : 'border-slate-200 bg-slate-50/70'}`}>
                  <div className="mb-2.5 text-xs font-semibold text-slate-300">一、按助手拆解（跨助手协作分布）</div>
                  <div className="space-y-2.5 text-xs tabular-nums">
                    {data.by_agent.map((a) => (
                      <div key={a.agent_group} className="space-y-1">
                        <div className="flex items-center justify-between gap-2">
                          <span className="inline-flex items-center gap-1.5 font-medium">
                            <span className="h-2 w-2 rounded-full" style={{ backgroundColor: agentColor(a.agent_group) }} />
                            {agentLabel(a.agent_group)}
                            <span className="text-[10px] text-slate-400">
                              ({a.tasks}任务 · {a.requests}轮)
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
                        <div className="flex flex-wrap gap-x-3 text-[10px] text-slate-400">
                          {a.api_cash_usd > 0 && <span className="text-amber-400">独立API {fmtCost(a.api_cash_usd, currency, fx)}</span>}
                          {a.credit_covered_usd > 0 && <span className="text-teal-300">赠金 {fmtCost(a.credit_covered_usd, currency, fx)}</span>}
                          {a.sub_equiv_usd > 0 && <span className="text-sky-400">订阅等效 {fmtCost(a.sub_equiv_usd, currency, fx)}</span>}
                          <span>命中 {a.cache_hit_rate}%</span>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>

                <div className={`rounded-xl border p-3.5 ${isDark ? 'border-slate-800 bg-slate-950/50' : 'border-slate-200 bg-slate-50/70'}`}>
                  <div className="mb-2.5 flex items-center justify-between text-xs">
                    <span className="font-semibold text-slate-300">二、按日消耗节奏（共 {data.daily_series.length} 天）</span>
                    {t.first_active_at && (
                      <span className="text-[10px] text-slate-500 tabular-nums">
                        {t.first_active_at.slice(0, 10)} ~ {(t.last_active_at || '').slice(0, 10)}
                      </span>
                    )}
                  </div>
                  {data.daily_series.length === 0 ? (
                    <div className="py-8 text-center text-xs text-slate-500">无按日数据</div>
                  ) : (
                    <div className="max-h-48 space-y-1.5 overflow-y-auto pr-1 text-[11px] tabular-nums">
                      {data.daily_series.map((d) => {
                        const w = Math.max(4, Math.round((d.total_tokens / maxDayTok) * 100));
                        return (
                          <div key={d.date} className="flex items-center gap-2">
                            <span className="w-20 shrink-0 text-slate-400">{d.date}</span>
                            <div className="flex-1 h-2 overflow-hidden rounded-full bg-slate-800">
                              <div className="h-full rounded-full bg-indigo-500" style={{ width: `${w}%` }} />
                            </div>
                            <span className="w-16 shrink-0 text-right font-medium">{fmtTokens(d.total_tokens)}</span>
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
                  三、按模型与渠道拆解（共 {data.by_model.length} 项）
                </div>
                <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-xs tabular-nums">
                      <thead className={`border-b ${isDark ? 'border-slate-800 bg-slate-950/70 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                        <tr>
                          <th className="py-2 pl-3 pr-2">模型</th>
                          <th className="py-2 px-2">Agent / 计费渠道</th>
                          <th className="py-2 px-2 text-right">轮次</th>
                          <th className="py-2 px-2 text-right">总 Token</th>
                          <th className="py-2 px-2 text-right">命中率</th>
                          <th className="py-2 px-2 text-right">独立 API</th>
                          <th className="py-2 px-2 text-right">赠金抵扣</th>
                          <th className="py-2 pl-2 pr-3 text-right">订阅等效 / 总计</th>
                        </tr>
                      </thead>
                      <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                        {data.by_model.map((m, i) => (
                          <tr key={`${m.model}-${m.agent_group}-${m.account_id}-${i}`}>
                            <td className="py-2 pl-3 pr-2 font-mono font-semibold text-indigo-300">{m.model}</td>
                            <td className="py-2 px-2 text-slate-300">
                              {agentLabel(m.agent_group)} · <span className="text-[11px] text-slate-400">{m.account_name}</span>
                            </td>
                            <td className="py-2 px-2 text-right">{m.requests}</td>
                            <td className="py-2 px-2 text-right font-medium">{fmtTokens(m.total_tokens)}</td>
                            <td className="py-2 px-2 text-right text-emerald-400">{m.cache_hit_rate}%</td>
                            <td className="py-2 px-2 text-right text-amber-400">
                              {m.api_cash_usd > 0 ? fmtCost(m.api_cash_usd, currency, fx) : '—'}
                            </td>
                            <td className="py-2 px-2 text-right text-teal-300">
                              {m.credit_covered_usd > 0 ? fmtCost(m.credit_covered_usd, currency, fx) : '—'}
                            </td>
                            <td className="py-2 pl-2 pr-3 text-right font-semibold text-sky-400">
                              {fmtCost(m.total_equiv_usd, currency, fx)}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>

              {/* Section 4: Tasks in Bundle */}
              <div>
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span className="font-semibold text-slate-300">
                    四、包内逐任务明细（共 {data.tasks.length} 个主任务，点击任务行查看详情）
                  </span>
                  <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                    {(data.excluded_tasks || []).map((ex) => (
                      <button
                        key={ex.task_id}
                        type="button"
                        onClick={() => handleRestoreExcluded(ex.task_id)}
                        className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-2 py-0.5 text-rose-300 hover:bg-rose-500/25"
                        title={`点击撤销排除（${ex.project_name}）`}
                      >
                        已排除：{ex.title.slice(0, 16)} ×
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
                          title="清除此任务时间切片"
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
                        设置会话时间切片：{editingWindowTask.title}
                      </div>
                      <div className="text-[11px] text-slate-400 tabular-nums">
                        全长范围：{fmtDateTime(editingWindowTask.firstAt)} ~ {fmtDateTime(editingWindowTask.lastAt)}
                      </div>
                    </div>
                    <div className="mt-2 flex flex-wrap items-center gap-2">
                      <label className="flex items-center gap-1.5">
                        <span className="text-slate-400">开始</span>
                        <input
                          type="datetime-local"
                          value={winStartInput}
                          onChange={(e) => setWinStartInput(e.target.value)}
                          className={inputCls}
                        />
                      </label>
                      <label className="flex items-center gap-1.5">
                        <span className="text-slate-400">结束</span>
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
                        className="rounded-lg bg-amber-600 px-3 py-1 font-medium text-white hover:bg-amber-500"
                      >
                        应用切片
                      </button>
                      {taskTimeWindows[editingWindowTask.taskId] && (
                        <button
                          type="button"
                          onClick={() => clearTaskWindow(editingWindowTask.taskId)}
                          className="rounded-lg bg-rose-500/20 px-2.5 py-1 text-rose-300 hover:bg-rose-500/30"
                        >
                          清除切片
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => setEditingWindowTask(null)}
                        className={`rounded-lg px-2.5 py-1 ${isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-200 text-slate-700'}`}
                      >
                        取消
                      </button>
                    </div>
                  </div>
                )}

                <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-xs tabular-nums">
                      <thead className={`border-b ${isDark ? 'border-slate-800 bg-slate-950/70 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                        <tr>
                          <th className="py-2 pl-3 pr-2">任务名称 / 项目</th>
                          <th className="py-2 px-2">Agent</th>
                          <th className="py-2 px-2">模型</th>
                          <th className="py-2 px-2 text-right">总 Token / 占比</th>
                          <th className="py-2 px-2 text-right">费用分账</th>
                          <th className="py-2 px-2 text-right">最近活跃</th>
                          <th className="py-2 pl-1 pr-3 text-right">操作</th>
                        </tr>
                      </thead>
                      <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                        {data.tasks.map((tk) => (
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
                                <span className="truncate">{tk.project_name}</span>
                                {tk.child_count > 0 && (
                                  <span className="rounded bg-violet-500/15 px-1 text-violet-300">+{tk.child_count}子任务</span>
                                )}
                                <span className="rounded bg-slate-800 px-1 text-slate-400">
                                  {tk.match_source === 'keyword' ? '关键词命中' : tk.match_source === 'both' ? '勾选+关键词' : '手工勾选'}
                                </span>
                                {(tk.time_window || taskTimeWindows[tk.task_id]) && (
                                  <span className="inline-flex items-center gap-0.5 rounded bg-amber-500/15 px-1 text-amber-300">
                                    <Clock className="h-2.5 w-2.5" />
                                    已时间切片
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
                              <div className="text-[10px] text-slate-400">{tk.share_tokens_pct}% · {tk.requests}轮</div>
                            </td>
                            <td className="whitespace-nowrap py-2 px-2 text-right">
                              {tk.api_cash_usd > 0 && (
                                <div className="font-semibold text-amber-400">API {fmtCost(tk.api_cash_usd, currency, fx)}</div>
                              )}
                              {tk.credit_covered_usd > 0 && (
                                <div className="font-semibold text-teal-300">赠金 {fmtCost(tk.credit_covered_usd, currency, fx)}</div>
                              )}
                              {tk.sub_equiv_usd > 0 && (
                                <div className="text-sky-400">~{fmtCost(tk.sub_equiv_usd, currency, fx)}</div>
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
                                  className={`rounded px-1.5 py-0.5 text-[10px] ${
                                    tk.time_window || taskTimeWindows[tk.task_id]
                                      ? 'bg-amber-500/20 text-amber-300 hover:bg-amber-500/30'
                                      : 'bg-slate-800 text-slate-400 hover:bg-amber-500/20 hover:text-amber-300'
                                  }`}
                                  title="对该会话按开始/结束时间切片"
                                >
                                  切片
                                </button>
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleRemoveTask(tk.task_id, tk.match_source);
                                  }}
                                  className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-400 hover:bg-rose-500/20 hover:text-rose-400"
                                  title={tk.match_source === 'manual' ? '从勾选列表移出' : '排除该误匹配任务'}
                                >
                                  {tk.match_source === 'manual' ? '移出' : '排除'}
                                </button>
                              </div>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>

              {includeBackfill && data.backfill_summary && (
                <div className={`rounded-xl border border-dashed p-3.5 text-xs ${isDark ? 'border-indigo-500/40 bg-indigo-950/20' : 'border-indigo-300 bg-indigo-50/40'}`}>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 font-semibold text-indigo-300">
                      <ArchiveRestore className="h-4 w-4" />
                      <span>[早期历史补录 · 独立统计] Codex 已清理的早期对话（不计入上方精确账单）</span>
                    </div>
                    <div className="tabular-nums text-slate-300">
                      {data.backfill_summary.thread_count} 条对话 · 净增{' '}
                      <strong>{fmtTokens(data.backfill_summary.effective_tokens)}</strong> · 估算价值{' '}
                      <strong className="text-sky-400">
                        {fmtCost(data.backfill_summary.estimated_cost_usd, currency, fx)}
                      </strong>
                      {data.backfill_summary.fork_adjusted_threads > 0 && (
                        <span className="ml-1.5 text-[10px] text-amber-400">
                          (已扣 {data.backfill_summary.fork_adjusted_threads} 条分叉重复 -{fmtTokens(data.backfill_summary.deducted_inherited_tokens)})
                        </span>
                      )}
                    </div>
                  </div>
                  {(data.backfill_tasks?.length || 0) > 0 && (
                    <div className="mt-2 max-h-40 space-y-1 overflow-y-auto pr-1 text-[11px] tabular-nums">
                      {(data.backfill_tasks || []).map((bt) => (
                        <div key={bt.task_id} className="flex items-center justify-between gap-2 rounded bg-slate-950/50 px-2.5 py-1">
                          <span className="truncate" title={bt.title}>
                            {bt.title} <span className="text-slate-500">· {bt.project_name}</span>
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
            </>
          )}
        </div>
      </div>
    </div>
  );
};
