import React, { Suspense, lazy, useCallback, useEffect, useMemo, useState } from 'react';
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  CheckSquare,
  ChevronDown,
  ChevronUp,
  FolderArchive,
  Plus,
  Save,
  Search,
  Sparkles,
  Square,
  X,
} from 'lucide-react';
import { apiGet, isAbortError } from '../api';
import { agentLabel, fmtActiveDuration, fmtCost, fmtDateTime, fmtTokens, provenanceStatusMeta } from '../format';
import { TaskBundleSummary, TaskListItem } from '../types';
import type { BundleModalTarget } from '../components/TaskBundleModal';

const LazyTaskBundleModal = lazy(() =>
  import('../components/TaskBundleModal').then((m) => ({ default: m.TaskBundleModal }))
);

type SortField =
  | 'last_active'
  | 'total_tokens'
  | 'cost_usd'
  | 'api_cost_usd'
  | 'requests'
  | 'input_uncached'
  | 'output_total'
  | 'cache_hit_rate';

interface SelectedTaskSnap {
  task_id: string;
  title: string;
  agent_id: string;
  project_name: string;
  total_tokens: number;
  cost_usd: number;
  api_cost_usd: number;
  credit_covered_usd: number;
  sub_equiv_usd: number;
}

const SELECTED_STORAGE_KEY = 'auh_selected_tasks_v1';

function toSelectedSnap(t: TaskListItem): SelectedTaskSnap {
  return {
    task_id: t.task_id,
    title: t.title,
    agent_id: t.agent_id,
    project_name: t.project_name,
    total_tokens: t.total_tokens,
    cost_usd: t.cost_usd,
    api_cost_usd: t.api_cost_usd ?? 0,
    credit_covered_usd: t.credit_covered_usd ?? 0,
    sub_equiv_usd: t.sub_equiv_usd ?? 0,
  };
}

function loadSavedSelection(): Record<string, SelectedTaskSnap> {
  try {
    const raw = window.localStorage.getItem(SELECTED_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const out: Record<string, SelectedTaskSnap> = {};
    for (const [k, v] of Object.entries(parsed)) {
      if (v && typeof v === 'object' && typeof (v as SelectedTaskSnap).task_id === 'string') {
        out[k] = v as SelectedTaskSnap;
      }
    }
    return out;
  } catch {
    return {};
  }
}

interface Props {
  startDate: string;
  endDate: string;
  initialAgent?: string;
  initialModel?: string;
  initialProject?: string;
  initialBillingType?: string;
  initialSortBy?: SortField;
  refreshSeq: number;
  bundlesSeq?: number;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
  onSelectTask: (taskId: string) => void;
  onResetFilters?: () => void;
}

export const TasksView: React.FC<Props> = ({
  startDate,
  endDate,
  initialAgent = 'all',
  initialModel = 'all',
  initialProject = 'all',
  initialBillingType = 'all',
  initialSortBy = 'last_active',
  refreshSeq,
  bundlesSeq = 0,
  currency,
  fx,
  isDark,
  onSelectTask,
  onResetFilters,
}) => {
  const [agent, setAgent] = useState(initialAgent);
  const [subAgent, setSubAgent] = useState('all');
  const [triggerSource, setTriggerSource] = useState('all');
  const [status, setStatus] = useState('all');
  const [billingType, setBillingType] = useState(initialBillingType);
  const [model, setModel] = useState(initialModel);
  const [project, setProject] = useState(initialProject);
  const [search, setSearch] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [collapseSubagents, setCollapseSubagents] = useState(true);
  const [sortBy, setSortBy] = useState<SortField>(initialSortBy);
  const [sortDir, setSortDir] = useState<'desc' | 'asc'>('desc');
  const [pageLimit, setPageLimit] = useState<number>(100);

  const [tasks, setTasks] = useState<TaskListItem[]>([]);
  const [totalCount, setTotalCount] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [facets, setFacets] = useState<{ sub_agents: string[]; projects: string[] }>({ sub_agents: [], projects: [] });
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState('');
  const [retryTick, setRetryTick] = useState(0);

  // Persistent cross-search selection memory & Task Bundles state
  const [selectedMap, setSelectedMap] = useState<Record<string, SelectedTaskSnap>>(() => loadSavedSelection());
  const [showSelectedBasket, setShowSelectedBasket] = useState(false);
  const [bundles, setBundles] = useState<TaskBundleSummary[]>([]);
  const [bundleModal, setBundleModal] = useState<BundleModalTarget | null>(null);

  const selectedIds = useMemo(() => new Set(Object.keys(selectedMap)), [selectedMap]);

  useEffect(() => {
    try {
      if (Object.keys(selectedMap).length === 0) {
        window.localStorage.removeItem(SELECTED_STORAGE_KEY);
      } else {
        window.localStorage.setItem(SELECTED_STORAGE_KEY, JSON.stringify(selectedMap));
      }
    } catch {
      // Ignore storage quota / private-mode errors
    }
  }, [selectedMap]);

  useEffect(() => {
    if (selectedIds.size === 0) setShowSelectedBasket(false);
  }, [selectedIds.size]);

  // Keep remembered snapshots fresh when matching tasks appear in latest API response
  useEffect(() => {
    if (tasks.length === 0) return;
    setSelectedMap((prev) => {
      if (Object.keys(prev).length === 0) return prev;
      let changed = false;
      const next = { ...prev };
      for (const t of tasks) {
        const cur = prev[t.task_id];
        if (!cur) continue;
        if (
          cur.title !== t.title ||
          cur.total_tokens !== t.total_tokens ||
          cur.cost_usd !== t.cost_usd ||
          cur.project_name !== t.project_name
        ) {
          next[t.task_id] = toSelectedSnap(t);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [tasks]);

  const toggleSort = (field: SortField) => {
    if (sortBy === field) {
      setSortDir((d) => (d === 'desc' ? 'asc' : 'desc'));
    } else {
      setSortBy(field);
      setSortDir('desc');
    }
  };

  useEffect(() => {
    setAgent(initialAgent || 'all');
  }, [initialAgent]);
  useEffect(() => {
    setModel(initialModel || 'all');
  }, [initialModel]);
  useEffect(() => {
    setProject(initialProject || 'all');
  }, [initialProject]);
  useEffect(() => {
    setBillingType(initialBillingType || 'all');
  }, [initialBillingType]);
  useEffect(() => {
    if (initialSortBy) setSortBy(initialSortBy);
  }, [initialSortBy]);

  // 300ms debounce on search input to avoid querying per keystroke
  useEffect(() => {
    const t = window.setTimeout(() => setDebouncedSearch(search), 300);
    return () => window.clearTimeout(t);
  }, [search]);

  // Reset pagination cap when filter dimensions change
  useEffect(() => {
    setPageLimit(100);
  }, [startDate, endDate, agent, subAgent, triggerSource, status, billingType, model, project, debouncedSearch, collapseSubagents, sortBy, sortDir]);

  const fetchBundles = useCallback((signal?: AbortSignal) => {
    apiGet<{ bundles: TaskBundleSummary[] }>('api/v1/bundles', undefined, { signal })
      .then((res) => setBundles(res.bundles || []))
      .catch(() => {});
  }, []);

  useEffect(() => {
    const ac = new AbortController();
    fetchBundles(ac.signal);
    return () => ac.abort();
  }, [fetchBundles, bundlesSeq]);

  useEffect(() => {
    const ac = new AbortController();
    setLoading(true);
    apiGet<{ tasks: TaskListItem[]; total_count: number; has_more?: boolean; facets: { sub_agents: string[]; projects: string[] } }>(
      'api/v1/tasks',
      {
        start_date: startDate,
        end_date: endDate,
        agent,
        sub_agent: subAgent,
        trigger_source: triggerSource,
        status,
        billing_type: billingType,
        model,
        project,
        search: debouncedSearch.trim() || undefined,
        collapse_subagents: collapseSubagents,
        sort_by: sortBy,
        sort_dir: sortDir,
        limit: pageLimit,
      },
      { signal: ac.signal }
    )
      .then((res) => {
        setTasks(res.tasks);
        setTotalCount(res.total_count);
        setHasMore(Boolean(res.has_more ?? res.tasks.length < res.total_count));
        setFacets(res.facets);
        setErr('');
      })
      .catch((ex) => {
        if (!isAbortError(ex)) setErr(ex?.message || '加载任务列表失败');
      })
      .finally(() => {
        if (!ac.signal.aborted) setLoading(false);
      });
    return () => {
      ac.abort();
    };
  }, [startDate, endDate, agent, subAgent, triggerSource, status, billingType, model, project, debouncedSearch, collapseSubagents, sortBy, sortDir, pageLimit, refreshSeq, retryTick]);

  const hasActiveFilters =
    agent !== 'all' ||
    subAgent !== 'all' ||
    triggerSource !== 'all' ||
    status !== 'all' ||
    billingType !== 'all' ||
    model !== 'all' ||
    project !== 'all' ||
    search.trim() !== '';

  const clearAllFilters = () => {
    setAgent('all');
    setSubAgent('all');
    setTriggerSource('all');
    setStatus('all');
    setBillingType('all');
    setModel('all');
    setProject('all');
    setSearch('');
    setDebouncedSearch('');
    setSortBy('last_active');
    setSortDir('desc');
    onResetFilters?.();
  };

  const toggleSelect = (task: TaskListItem) => {
    setSelectedMap((prev) => {
      const next = { ...prev };
      if (next[task.task_id]) delete next[task.task_id];
      else next[task.task_id] = toSelectedSnap(task);
      return next;
    });
  };

  const removeSelectedId = (tid: string) => {
    setSelectedMap((prev) => {
      if (!prev[tid]) return prev;
      const next = { ...prev };
      delete next[tid];
      return next;
    });
  };

  const clearSelection = () => {
    setSelectedMap({});
    setShowSelectedBasket(false);
  };

  const allVisibleSelected = tasks.length > 0 && tasks.every((t) => selectedIds.has(t.task_id));

  const toggleSelectAllVisible = () => {
    setSelectedMap((prev) => {
      const next = { ...prev };
      if (allVisibleSelected) {
        tasks.forEach((t) => {
          delete next[t.task_id];
        });
      } else {
        tasks.forEach((t) => {
          next[t.task_id] = toSelectedSnap(t);
        });
      }
      return next;
    });
  };

  const selectedQuickStats = useMemo(() => {
    const items = Object.values(selectedMap);
    let tok = 0;
    let cost = 0;
    let apiCash = 0;
    for (const item of items) {
      tok += item.total_tokens;
      cost += item.cost_usd;
      apiCash += item.api_cost_usd;
    }
    const visibleSet = new Set(tasks.map((t) => t.task_id));
    let visibleCount = 0;
    for (const item of items) {
      if (visibleSet.has(item.task_id)) visibleCount += 1;
    }
    const hiddenCount = Math.max(0, items.length - visibleCount);
    return { count: items.length, visibleCount, hiddenCount, tok, cost, apiCash, items };
  }, [selectedMap, tasks]);

  const openAdhocBundle = (startSaving = false) => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) return;
    const defaultName =
      search.trim() && selectedQuickStats.hiddenCount === 0
        ? `专题：${search.trim()}`
        : `已选 ${ids.length} 条任务合算`;
    setBundleModal({
      name: defaultName,
      taskIds: ids,
      keywordQuery: '',
      startSaving,
    });
  };

  const openKeywordBundle = (startSaving = false) => {
    const kw = search.trim();
    if (!kw) return;
    const pickedIds = Array.from(selectedIds);
    setBundleModal({
      name: pickedIds.length > 0 ? `专题：${kw} + 已选${pickedIds.length}项` : `专题：${kw}`,
      taskIds: pickedIds,
      keywordQuery: kw,
      startSaving,
    });
  };

  const inputCls = `rounded-lg border px-2.5 py-1.5 text-xs ${
    isDark ? 'border-slate-700 bg-slate-900 text-slate-100' : 'border-slate-300 bg-white text-slate-800'
  }`;

  return (
    <div className="space-y-4 pb-16">
      {/* Saved Task Bundles Strip */}
      <div className={`rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-xs">
            <FolderArchive className="h-4 w-4 text-indigo-400" />
            <span className="font-semibold">专题任务包（跨助手 / 跨天合并统计）</span>
            <span className="text-[11px] text-slate-400">
              下方勾选任意任务或输入关键词即可临时合算，也可保存为长期专题包
            </span>
          </div>
          <button
            type="button"
            onClick={() =>
              setBundleModal({
                name: search.trim() ? `专题：${search.trim()}` : '',
                taskIds: Array.from(selectedIds),
                keywordQuery: search.trim(),
                startSaving: true,
              })
            }
            className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-indigo-500"
          >
            <Plus className="h-3.5 w-3.5" />
            新建专题包
          </button>
        </div>

        {bundles.length > 0 && (
          <div className="mt-2.5 flex flex-wrap gap-2">
            {bundles.map((b) => (
              <button
                key={b.bundle_id}
                type="button"
                onClick={() =>
                  setBundleModal({
                    bundleId: b.bundle_id,
                    name: b.name,
                    description: b.description,
                    taskIds: b.task_ids,
                    excludeTaskIds: b.exclude_task_ids || [],
                    taskTimeWindows: b.task_time_windows || {},
                    keywordQuery: b.keyword_query,
                    startSaving: false,
                  })
                }
                className={`group flex items-center gap-2.5 rounded-lg border px-3 py-1.5 text-left text-xs transition ${
                  isDark
                    ? 'border-slate-700/80 bg-slate-950/70 hover:border-indigo-500/60 hover:bg-slate-800/80'
                    : 'border-slate-200 bg-slate-50 hover:border-indigo-400 hover:bg-indigo-50/40'
                }`}
              >
                <div>
                  <div className="flex flex-wrap items-center gap-1.5 font-semibold">
                    <span>{b.name}</span>
                    <span className="rounded bg-indigo-500/15 px-1.5 py-0.5 text-[10px] text-indigo-300 tabular-nums">
                      {b.matched_tasks} 任务
                    </span>
                    {(b.excluded_count ?? 0) > 0 && (
                      <span className="rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] text-rose-300 tabular-nums">
                        排 {b.excluded_count}
                      </span>
                    )}
                    {(b.sliced_count ?? 0) > 0 && (
                      <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-300 tabular-nums">
                        切 {b.sliced_count}
                      </span>
                    )}
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[10px] text-slate-400 tabular-nums">
                    <span className="font-semibold text-sky-400">等效 {fmtCost(b.total_equiv_usd, currency, fx)}</span>
                    <span>{fmtTokens(b.total_tokens)}</span>
                    {b.api_cash_usd > 0 && (
                      <span className="text-amber-400">API {fmtCost(b.api_cash_usd, currency, fx)}</span>
                    )}
                    {b.credit_covered_usd > 0 && (
                      <span className="text-teal-300">赠金 {fmtCost(b.credit_covered_usd, currency, fx)}</span>
                    )}
                  </div>
                </div>
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Filter Bar */}
      <div className={`flex flex-wrap items-center gap-2 rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
        <div className="relative min-w-[210px] flex-1">
          <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-500" />
          <input
            type="text"
            placeholder="搜索任务标题、项目、路径或模型（支持空格多词，切换搜索保留已选）..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className={`${inputCls} w-full pl-8 pr-7`}
          />
          {search && (
            <button
              type="button"
              onClick={() => {
                setSearch('');
                setDebouncedSearch('');
              }}
              aria-label="清空搜索词"
              title="清空搜索词（保留已勾选任务）"
              className="absolute right-2 top-1.5 rounded p-0.5 text-slate-400 hover:bg-slate-700/50 hover:text-slate-200"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>

        {search.trim() && (
          <button
            type="button"
            onClick={() => openKeywordBundle(false)}
            className="inline-flex items-center gap-1 rounded-lg bg-indigo-500/20 px-2.5 py-1.5 text-xs font-semibold text-indigo-300 ring-1 ring-indigo-500/40 transition hover:bg-indigo-500/30"
            title="按当前搜索词跨所有日期和 Agent 打包核算（自动保留已勾选任务）"
          >
            <Sparkles className="h-3.5 w-3.5" />
            {selectedIds.size > 0
              ? `合并已选(${selectedIds.size}) +「${search.trim().slice(0, 10)}」`
              : `打包核算「${search.trim().slice(0, 14)}」全量`}
          </button>
        )}

        <select value={agent} onChange={(e) => setAgent(e.target.value)} className={inputCls}>
          <option value="all">全部助手</option>
          <option value="codex">Codex</option>
          <option value="antigravity">Antigravity</option>
          <option value="kimi">Kimi (Work+Code)</option>
          <option value="hanako">Hanako</option>
          <option value="claude">Claude Code</option>
        </select>

        {facets.sub_agents.length > 0 && (
          <select value={subAgent} onChange={(e) => setSubAgent(e.target.value)} className={inputCls}>
            <option value="all">全部角色</option>
            {facets.sub_agents.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
        )}

        <select value={triggerSource} onChange={(e) => setTriggerSource(e.target.value)} className={inputCls}>
          <option value="all">全部来源</option>
          <option value="user">人工对话</option>
          <option value="automation">后台巡检/定时</option>
          <option value="subagent">子任务</option>
        </select>

        <select value={status} onChange={(e) => setStatus(e.target.value)} className={inputCls}>
          <option value="all">全部状态</option>
          <option value="running">运行中</option>
          <option value="completed">已完成</option>
          <option value="idle">空闲</option>
        </select>

        <select value={billingType} onChange={(e) => setBillingType(e.target.value)} className={inputCls} title="按订阅、赠金或按量 API 计费方式筛选">
          <option value="all">全部计费方式</option>
          <option value="api">含按量 API 实付</option>
          <option value="credit">含订阅赠金抵扣</option>
          <option value="subscription">含包月订阅（含赠金）</option>
          <option value="mixed">仅混合计费</option>
        </select>

        {facets.projects.length > 0 && (
          <select value={project} onChange={(e) => setProject(e.target.value)} className={`${inputCls} max-w-[170px]`}>
            <option value="all">全部项目</option>
            {facets.projects.map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
          </select>
        )}

        {model !== 'all' && (
          <button
            type="button"
            onClick={() => setModel('all')}
            className="rounded-lg bg-indigo-500/20 px-2.5 py-1.5 text-xs text-indigo-300 hover:bg-indigo-500/30"
          >
            模型: {model} ×
          </button>
        )}

        <div className="inline-flex items-center gap-1">
          <select
            value={sortBy}
            onChange={(e) => setSortBy(e.target.value as SortField)}
            className={inputCls}
            title="选择任务排序指标"
          >
            <option value="last_active">排序：最近活跃</option>
            <option value="total_tokens">排序：总 Token 消耗</option>
            <option value="api_cost_usd">排序：API 实付费用</option>
            <option value="cost_usd">排序：总费用 / 等效价值</option>
            <option value="requests">排序：请求轮次</option>
            <option value="input_uncached">排序：非缓存新输入</option>
            <option value="output_total">排序：输出 Token</option>
            <option value="cache_hit_rate">排序：缓存命中率</option>
          </select>
          <button
            type="button"
            onClick={() => setSortDir((d) => (d === 'desc' ? 'asc' : 'desc'))}
            className={`${inputCls} inline-flex items-center gap-1 hover:border-indigo-500/60`}
            title={sortDir === 'desc' ? '当前降序（从高到低），点击切换升序' : '当前升序（从低到高），点击切换降序'}
          >
            {sortDir === 'desc' ? <ArrowDown className="h-3.5 w-3.5 text-indigo-400" /> : <ArrowUp className="h-3.5 w-3.5 text-indigo-400" />}
            <span>{sortDir === 'desc' ? '降序' : '升序'}</span>
          </button>
        </div>

        {hasActiveFilters && (
          <button
            type="button"
            onClick={clearAllFilters}
            className="inline-flex items-center gap-1 rounded-lg bg-rose-500/15 px-2.5 py-1.5 text-xs font-medium text-rose-300 hover:bg-rose-500/25"
          >
            <X className="h-3.5 w-3.5" />
            清除全部筛选
          </button>
        )}

        <label
          className="ml-auto inline-flex cursor-pointer items-center gap-1.5 text-xs text-slate-400"
          title="将子任务消耗折叠并计入父任务合计"
        >
          <input
            type="checkbox"
            checked={collapseSubagents}
            onChange={(e) => setCollapseSubagents(e.target.checked)}
            className="rounded border-slate-600"
          />
          合并显示子任务
        </label>
      </div>

      {err && (
        <div className="flex items-center justify-between gap-2 rounded-xl border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
          <span>刷新任务列表失败（当前保留上次已同步的数据）：{err}</span>
          <button
            type="button"
            onClick={() => setRetryTick((n) => n + 1)}
            className="shrink-0 rounded bg-rose-500/20 px-2 py-0.5 text-rose-200 hover:bg-rose-500/30"
          >
            重试
          </button>
        </div>
      )}

      {/* Table / Mobile Cards */}
      <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
        <div className={`flex flex-wrap items-center justify-between gap-2 border-b px-4 py-2.5 text-xs ${isDark ? 'border-slate-800 text-slate-400' : 'border-slate-100 text-slate-500'}`}>
          <div className="flex flex-wrap items-center gap-2.5">
            <span>
              已显示 <strong className={isDark ? 'text-slate-200' : 'text-slate-800'}>{tasks.length}</strong> / 共{' '}
              <strong className={isDark ? 'text-slate-200' : 'text-slate-800'}>{totalCount}</strong> 条任务
            </span>
            {tasks.length > 0 && (
              <button
                type="button"
                onClick={toggleSelectAllVisible}
                className="inline-flex items-center gap-1 rounded bg-slate-800/80 px-2 py-0.5 text-[11px] text-indigo-300 hover:bg-indigo-500/20"
                title="仅作用于当前列表，不影响之前搜索中已勾选的任务"
              >
                {allVisibleSelected
                  ? '取消本页勾选'
                  : selectedIds.size > 0
                  ? `追加勾选本页 (${tasks.length})`
                  : `全选当前列表 (${tasks.length})`}
              </button>
            )}
          </div>
          {loading && <span>刷新中...</span>}
        </div>

        {/* Mobile/Narrow Card View (< md) */}
        <div className={`divide-y md:hidden ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
          {tasks.length === 0 ? (
            <div className="py-14 text-center text-xs text-slate-500">当前筛选条件下暂无任务记录</div>
          ) : (
            tasks.map((t) => {
              const checked = selectedIds.has(t.task_id);
              return (
                <div
                  key={t.task_id}
                  className={`p-3 text-xs tabular-nums ${
                    checked
                      ? isDark
                        ? 'bg-indigo-950/35'
                        : 'bg-indigo-50/70'
                      : ''
                  }`}
                >
                  <div className="flex items-start gap-2.5">
                    <button
                      type="button"
                      onClick={() => toggleSelect(t)}
                      className="mt-0.5 shrink-0 text-slate-400"
                      aria-label="选择任务"
                    >
                      {checked ? (
                        <CheckSquare className="h-4 w-4 text-indigo-400" />
                      ) : (
                        <Square className="h-4 w-4" />
                      )}
                    </button>
                    <div className="min-w-0 flex-1">
                      <div className="flex items-start justify-between gap-2">
                        <button
                          type="button"
                          onClick={() => onSelectTask(t.task_id)}
                          className="min-w-0 text-left font-medium leading-snug hover:text-indigo-400"
                        >
                          <span className="line-clamp-2">{t.title}</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => onSelectTask(t.task_id)}
                          className="shrink-0 rounded bg-indigo-500/15 px-2 py-0.5 text-[11px] font-medium text-indigo-300"
                        >
                          详情
                        </button>
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-400">
                        <span className="font-medium text-slate-300">{agentLabel(t.agent_id)}</span>
                        {t.sub_agent_name && <span className="text-amber-400">· {t.sub_agent_name}</span>}
                        <span>· {t.project_name}</span>
                        {t.delegation && (
                          <span
                            className="rounded bg-cyan-500/15 px-1 text-cyan-300"
                            title={t.delegation.billing_note}
                          >
                            来自 {t.delegation.from_label}
                          </span>
                        )}
                        {t.status === 'running' && (
                          <span className="rounded bg-emerald-500/20 px-1 text-emerald-400">运行中</span>
                        )}
                      </div>
                      <div className="mt-1.5 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                        <span className="font-semibold">
                          {fmtTokens(t.total_tokens)} · {t.requests}轮 · 命中{t.cache_hit_rate}%
                          {(t.active_duration_ms ?? 0) > 0 && (
                            <span className="ml-1 font-normal text-slate-400">· 专注 {fmtActiveDuration(t.active_duration_ms)}</span>
                          )}
                        </span>
                        <span className="inline-flex items-center gap-1 font-medium text-sky-400">
                          {t.billing_type === 'api'
                            ? fmtCost(t.api_cost_usd ?? t.cost_usd, currency, fx)
                            : t.billing_type === 'credit'
                            ? `赠 ${fmtCost(t.credit_covered_usd ?? t.cost_usd, currency, fx)}`
                            : `~${fmtCost(t.cost_usd, currency, fx)}`}
                          {(() => {
                            const est = t.cost_provenance?.estimate_status;
                            if (!est || est === 'rate_card') return null;
                            const pm = provenanceStatusMeta(est);
                            return pm ? (
                              <span className={`rounded px-1 py-0.5 text-[9px] font-medium ${pm.cls}`}>
                                {pm.label}
                              </span>
                            ) : null;
                          })()}
                        </span>
                      </div>
                    </div>
                  </div>
                </div>
              );
            })
          )}
        </div>

        <div className="hidden overflow-x-auto md:block">
          <table className="w-full text-left text-xs tabular-nums">
            <thead className={`border-b whitespace-nowrap ${isDark ? 'border-slate-800 text-slate-400' : 'border-slate-200 text-slate-500'}`}>
              <tr>
                <th className="w-9 py-2.5 pl-3 pr-1 text-center">
                  <button
                    type="button"
                    onClick={toggleSelectAllVisible}
                    className="inline-flex items-center justify-center text-slate-400 hover:text-indigo-400"
                    title={allVisibleSelected ? '取消全选' : '全选当前列表'}
                  >
                    {allVisibleSelected ? (
                      <CheckSquare className="h-4 w-4 text-indigo-400" />
                    ) : (
                      <Square className="h-4 w-4" />
                    )}
                  </button>
                </th>
                <th className="py-2.5 pl-2 pr-3">任务名称 / 项目</th>
                <th className="py-2.5 px-2">助手 / 角色</th>
                <th className="py-2.5 px-2">状态</th>
                <th className="py-2.5 px-2">所用模型</th>
                <th className="py-2.5 px-2 text-right">
                  <button type="button" onClick={() => toggleSort('total_tokens')} className={`inline-flex items-center gap-1 hover:text-indigo-400 ${sortBy === 'total_tokens' ? 'text-indigo-400 font-bold' : ''}`}>
                    总 Token
                    {sortBy === 'total_tokens' ? (sortDir === 'desc' ? <ArrowDown className="h-3 w-3" /> : <ArrowUp className="h-3 w-3" />) : <ArrowUpDown className="h-3 w-3 opacity-40" />}
                  </button>
                </th>
                <th className="py-2.5 px-2 text-right">
                  <button type="button" onClick={() => toggleSort('input_uncached')} className={`inline-flex items-center gap-1 hover:text-indigo-400 ${sortBy === 'input_uncached' ? 'text-indigo-400 font-bold' : ''}`}>
                    新输入 / 缓存 / 输出
                    {sortBy === 'input_uncached' ? (sortDir === 'desc' ? <ArrowDown className="h-3 w-3" /> : <ArrowUp className="h-3 w-3" />) : <ArrowUpDown className="h-3 w-3 opacity-40" />}
                  </button>
                </th>
                <th className="py-2.5 px-2 text-right">
                  <button type="button" onClick={() => toggleSort('cache_hit_rate')} className={`inline-flex items-center gap-1 hover:text-indigo-400 ${sortBy === 'cache_hit_rate' ? 'text-indigo-400 font-bold' : ''}`}>
                    缓存命中率
                    {sortBy === 'cache_hit_rate' ? (sortDir === 'desc' ? <ArrowDown className="h-3 w-3" /> : <ArrowUp className="h-3 w-3" />) : <ArrowUpDown className="h-3 w-3 opacity-40" />}
                  </button>
                </th>
                <th className="py-2.5 px-2 text-right">
                  <button type="button" onClick={() => toggleSort('requests')} className={`inline-flex items-center gap-1 hover:text-indigo-400 ${sortBy === 'requests' ? 'text-indigo-400 font-bold' : ''}`}>
                    请求 / 工具
                    {sortBy === 'requests' ? (sortDir === 'desc' ? <ArrowDown className="h-3 w-3" /> : <ArrowUp className="h-3 w-3" />) : <ArrowUpDown className="h-3 w-3 opacity-40" />}
                  </button>
                </th>
                <th className="py-2.5 px-2 text-right">
                  <button type="button" onClick={() => toggleSort('cost_usd')} className={`inline-flex items-center gap-1 hover:text-indigo-400 ${sortBy === 'cost_usd' ? 'text-indigo-400 font-bold' : ''}`}>
                    费用
                    {sortBy === 'cost_usd' ? (sortDir === 'desc' ? <ArrowDown className="h-3 w-3" /> : <ArrowUp className="h-3 w-3" />) : <ArrowUpDown className="h-3 w-3 opacity-40" />}
                  </button>
                </th>
                <th className="py-2.5 pl-2 pr-4 text-right">
                  <button type="button" onClick={() => toggleSort('last_active')} className={`inline-flex items-center gap-1 hover:text-indigo-400 ${sortBy === 'last_active' ? 'text-indigo-400 font-bold' : ''}`}>
                    最近活跃
                    {sortBy === 'last_active' ? (sortDir === 'desc' ? <ArrowDown className="h-3 w-3" /> : <ArrowUp className="h-3 w-3" />) : <ArrowUpDown className="h-3 w-3 opacity-40" />}
                  </button>
                </th>
              </tr>
            </thead>
            <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
              {tasks.length === 0 ? (
                <tr>
                  <td colSpan={11} className="py-16 text-center text-slate-500">
                    当前筛选条件下暂无任务记录
                  </td>
                </tr>
              ) : (
                tasks.map((t) => {
                  const checked = selectedIds.has(t.task_id);
                  return (
                    <tr
                      key={t.task_id}
                      onClick={() => onSelectTask(t.task_id)}
                      className={`cursor-pointer transition ${
                        checked
                          ? isDark
                            ? 'bg-indigo-950/35 hover:bg-indigo-950/50'
                            : 'bg-indigo-50/70 hover:bg-indigo-50'
                          : isDark
                          ? 'hover:bg-slate-800/60'
                          : 'hover:bg-slate-50'
                      }`}
                    >
                      <td
                        className="w-9 py-2.5 pl-3 pr-1 text-center"
                        onClick={(e) => {
                          e.stopPropagation();
                          toggleSelect(t);
                        }}
                      >
                        {checked ? (
                          <CheckSquare className="mx-auto h-4 w-4 text-indigo-400" />
                        ) : (
                          <Square className="mx-auto h-4 w-4 text-slate-500 hover:text-indigo-400" />
                        )}
                      </td>
                      <td className="max-w-[270px] py-2.5 pl-2 pr-3">
                        <div className="truncate font-medium" title={t.title}>
                          {t.title}
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-500">
                          <span className="truncate">{t.project_name}</span>
                          {t.delegation && (
                            <span
                              className="rounded bg-cyan-500/15 px-1 text-cyan-300 whitespace-nowrap"
                              title={t.delegation.billing_note}
                            >
                              来自 {t.delegation.from_label}（本端计费）
                            </span>
                          )}
                          {t.child_count > 0 && (
                            <span className="rounded bg-violet-500/15 px-1 text-violet-300">+{t.child_count} 子任务</span>
                          )}
                          {t.compaction_count > 0 && (
                            <span className="rounded bg-rose-500/15 px-1 text-rose-300">压缩×{t.compaction_count}</span>
                          )}
                          {(t.active_duration_ms ?? 0) > 0 && (
                            <span
                              className="rounded bg-emerald-500/10 px-1 text-emerald-300 whitespace-nowrap"
                              title={t.wall_duration_ms ? `总跨度 ${fmtActiveDuration(t.wall_duration_ms)} · 专注率 ${t.focus_ratio_pct ?? '—'}%` : '专注时长（按 3 分钟闲置分段统计）'}
                            >
                              专注 {fmtActiveDuration(t.active_duration_ms)}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="py-2.5 px-2 whitespace-nowrap">
                        <div className="font-medium">{agentLabel(t.agent_id)}</div>
                        {t.sub_agent_name && <div className="text-[10px] text-amber-400">{t.sub_agent_name}</div>}
                      </td>
                      <td className="py-2.5 px-2 whitespace-nowrap">
                        {t.status === 'running' ? (
                          <span className="inline-flex items-center gap-1 rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-medium text-emerald-400">
                            <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 animate-pulse" />
                            运行中
                          </span>
                        ) : (
                          <span className={`rounded px-1.5 py-0.5 text-[10px] ${isDark ? 'bg-slate-800 text-slate-400' : 'bg-slate-100 text-slate-600'}`}>
                            {t.status === 'completed'
                              ? '已完成'
                              : t.status === 'idle'
                              ? '空闲'
                              : t.status === 'error'
                              ? '异常'
                              : t.status}
                          </span>
                        )}
                      </td>
                      <td className="max-w-[210px] py-2.5 px-2">
                        <div className="flex flex-wrap gap-1">
                          {t.models.map((m) => (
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
                      <td className="py-2.5 px-2 text-right font-semibold">{fmtTokens(t.total_tokens)}</td>
                      <td className="py-2.5 px-2 text-right whitespace-nowrap text-[11px] text-slate-400">
                        <span className="text-indigo-300">{fmtTokens(t.input_uncached)}</span> /{' '}
                        <span className="text-emerald-400">{fmtTokens(t.cache_read)}</span> /{' '}
                        <span className="text-cyan-400">{fmtTokens(t.output_total)}</span>
                      </td>
                      <td className="py-2.5 px-2 text-right">{t.cache_hit_rate}%</td>
                      <td className="py-2.5 px-2 text-right text-slate-400">
                        {t.requests} / {t.tool_calls}
                      </td>
                      <td className="py-2.5 px-2 text-right whitespace-nowrap">
                        {t.billing_type === 'api' ? (
                          <span className="text-amber-400" title="独立 API 实付">
                            {fmtCost(t.api_cost_usd ?? t.cost_usd, currency, fx)}
                          </span>
                        ) : t.billing_type === 'credit' ? (
                          <span className="text-teal-300" title="订阅赠金池抵扣（独立实付 ¥0）">
                            赠 {fmtCost(t.credit_covered_usd ?? t.cost_usd, currency, fx)}
                          </span>
                        ) : t.billing_type === 'mixed' ? (
                          <span title="橙=独立API / 青=赠金 / 蓝=订阅等效">
                            {(t.api_cost_usd ?? 0) > 0 && (
                              <span className="text-amber-400">{fmtCost(t.api_cost_usd ?? 0, currency, fx)}</span>
                            )}
                            {(t.credit_covered_usd ?? 0) > 0 && (
                              <span className="ml-0.5 text-teal-300">+赠{fmtCost(t.credit_covered_usd ?? 0, currency, fx)}</span>
                            )}
                            {(t.sub_equiv_usd ?? 0) > 0 && (
                              <span className="ml-0.5 text-sky-400">+~{fmtCost(t.sub_equiv_usd ?? 0, currency, fx)}</span>
                            )}
                          </span>
                        ) : (
                          <span className="text-sky-400" title="订阅包内等效 API 价值">
                            ~{fmtCost(t.cost_usd, currency, fx)}
                          </span>
                        )}
                        {(() => {
                          const est = t.cost_provenance?.estimate_status;
                          if (!est || est === 'rate_card') return null;
                          const pm = provenanceStatusMeta(est);
                          return pm ? (
                            <div className="mt-0.5">
                              <span
                                className={`inline-block rounded px-1 py-0.5 text-[9px] font-medium ${pm.cls}`}
                                title={pm.label}
                              >
                                {pm.label}
                              </span>
                            </div>
                          ) : null;
                        })()}
                      </td>
                      <td className="py-2.5 pl-2 pr-4 text-right whitespace-nowrap text-slate-400">
                        {fmtDateTime(t.last_active_at)}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
        {hasMore && (
          <div className={`flex items-center justify-center border-t py-3 text-xs ${isDark ? 'border-slate-800' : 'border-slate-100'}`}>
            <button
              type="button"
              disabled={loading}
              onClick={() => setPageLimit((n) => Math.min(500, n + 100))}
              className={`rounded-lg px-4 py-1.5 font-medium transition ${
                isDark ? 'bg-slate-800 text-slate-200 hover:bg-slate-700' : 'bg-slate-100 text-slate-700 hover:bg-slate-200'
              }`}
            >
              {loading ? '加载中...' : `加载更多（已显示 ${tasks.length} / ${totalCount}）`}
            </button>
          </div>
        )}
      </div>

      {/* Floating Bottom Cross-Search Selection Basket */}
      {selectedIds.size > 0 && (
        <div className="fixed bottom-16 left-1/2 z-40 w-[94vw] max-w-3xl -translate-x-1/2 md:bottom-5">
          {showSelectedBasket && (
            <div
              className={`mb-2 max-h-64 overflow-y-auto rounded-2xl border p-3 shadow-2xl backdrop-blur-md ${
                isDark
                  ? 'border-indigo-500/40 bg-slate-900/95 text-slate-100'
                  : 'border-indigo-200 bg-white/95 text-slate-900'
              }`}
            >
              <div className="mb-2 flex items-center justify-between gap-2 text-xs">
                <span className="font-semibold text-indigo-400">
                  已记忆的跨搜索勾选清单（{selectedQuickStats.count} 条 · 切换搜索词或刷新页面均自动保留）
                </span>
                <button
                  type="button"
                  onClick={() => setShowSelectedBasket(false)}
                  className="rounded p-1 text-slate-400 hover:bg-slate-800/50"
                  aria-label="收起清单"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
              <div className="space-y-1 text-xs tabular-nums">
                {selectedQuickStats.items.map((item) => {
                  const inCurrentList = tasks.some((t) => t.task_id === item.task_id);
                  return (
                    <div
                      key={item.task_id}
                      className={`flex items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 ${
                        isDark ? 'bg-slate-950/70 hover:bg-slate-800/70' : 'bg-slate-50 hover:bg-slate-100'
                      }`}
                    >
                      <button
                        type="button"
                        onClick={() => onSelectTask(item.task_id)}
                        className="flex min-w-0 flex-1 items-center gap-2 text-left"
                      >
                        <span
                          className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] ${
                            isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-200 text-slate-700'
                          }`}
                        >
                          {agentLabel(item.agent_id)}
                        </span>
                        <span className="truncate font-medium hover:text-indigo-400" title={item.title}>
                          {item.title}
                        </span>
                        {!inCurrentList && (
                          <span className="shrink-0 rounded bg-teal-500/15 px-1.5 py-0.5 text-[10px] text-teal-300">
                            跨搜索记忆
                          </span>
                        )}
                      </button>
                      <div className="flex shrink-0 items-center gap-2 text-[11px] text-slate-400">
                        <span>{fmtTokens(item.total_tokens)}</span>
                        <span className="text-sky-400">{fmtCost(item.cost_usd, currency, fx)}</span>
                        <button
                          type="button"
                          onClick={() => removeSelectedId(item.task_id)}
                          aria-label={`移除 ${item.title}`}
                          title="移出勾选"
                          className="rounded p-0.5 text-slate-400 hover:bg-rose-500/20 hover:text-rose-300"
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          <div
            className={`flex flex-wrap items-center justify-between gap-2 rounded-2xl border px-3 py-2 shadow-2xl backdrop-blur-md sm:px-4 sm:py-2.5 ${
              isDark
                ? 'border-indigo-500/50 bg-slate-900/95 text-slate-100'
                : 'border-indigo-300 bg-white/95 text-slate-900'
            }`}
          >
            <div className="flex flex-wrap items-center gap-2 text-xs tabular-nums">
              <button
                type="button"
                onClick={() => setShowSelectedBasket((v) => !v)}
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-500/15 px-2 py-1 font-bold text-indigo-300 transition hover:bg-indigo-500/25"
                title="展开或收起跨搜索已勾选任务清单"
              >
                <FolderArchive className="h-4 w-4" />
                <span>已选 {selectedQuickStats.count} 条</span>
                {showSelectedBasket ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronUp className="h-3.5 w-3.5" />}
              </button>
              {selectedQuickStats.hiddenCount > 0 && (
                <span className="rounded bg-teal-500/15 px-1.5 py-0.5 text-[10px] font-medium text-teal-300">
                  含 {selectedQuickStats.hiddenCount} 条跨搜索记忆
                </span>
              )}
              {selectedQuickStats.tok > 0 && (
                <span className="text-slate-400">
                  累计 <strong className={isDark ? 'text-slate-200' : 'text-slate-800'}>{fmtTokens(selectedQuickStats.tok)}</strong> ·{' '}
                  <strong className="text-sky-400">{fmtCost(selectedQuickStats.cost, currency, fx)}</strong>
                </span>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <button
                type="button"
                onClick={() => openAdhocBundle(false)}
                className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-3 py-1.5 font-semibold text-white hover:bg-indigo-500 whitespace-nowrap"
              >
                <FolderArchive className="h-3.5 w-3.5" />
                立即打包核算
              </button>
              <button
                type="button"
                onClick={() => openAdhocBundle(true)}
                className="inline-flex items-center gap-1 rounded-lg bg-emerald-600/90 px-3 py-1.5 font-semibold text-white hover:bg-emerald-500 whitespace-nowrap"
              >
                <Save className="h-3.5 w-3.5" />
                保存为专题包
              </button>
              <button
                type="button"
                onClick={clearSelection}
                className={`inline-flex items-center gap-1 rounded-lg px-2 py-1.5 whitespace-nowrap ${
                  isDark ? 'bg-slate-800 text-slate-300 hover:bg-slate-700' : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                }`}
                title="清空全部已勾选任务"
              >
                <X className="h-3.5 w-3.5" />
                清空
              </button>
            </div>
          </div>
        </div>
      )}

      {bundleModal && (
        <Suspense fallback={null}>
          <LazyTaskBundleModal
            target={bundleModal}
            pageStartDate={startDate}
            pageEndDate={endDate}
            currency={currency}
            fx={fx}
            isDark={isDark}
            onClose={() => setBundleModal(null)}
            onSelectTask={onSelectTask}
            onBundlesChanged={() => fetchBundles()}
          />
        </Suspense>
      )}
    </div>
  );
};
