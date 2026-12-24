import React, { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, Cpu, GitBranch, Layers, Wrench, X } from 'lucide-react';
import { apiGet, isAbortError } from '../api';
import {
  agentLabel,
  categoryLabel,
  fmtActiveDuration,
  fmtCost,
  fmtDateTime,
  fmtDuration,
  fmtExact,
  fmtTokens,
  provenanceStatusMeta,
} from '../format';
import { useI18n } from '../i18n';
import { localizeDelegationNote, localizeProjectName } from '../i18n/backendText';
import { TaskDetailResponse } from '../types';
import { EChartBox } from './EChartBox';

interface Props {
  taskId: string | null;
  onClose: () => void;
  onSelectTask: (tid: string) => void;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
}

export const TaskDrawer: React.FC<Props> = ({
  taskId,
  onClose,
  onSelectTask,
  currency,
  fx,
  isDark,
}) => {
  const { lang, tr } = useI18n();
  const [data, setData] = useState<TaskDetailResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [err, setErr] = useState('');
  const [includeChildren, setIncludeChildren] = useState(true);

  useEffect(() => {
    if (!taskId) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [taskId, onClose]);

  useEffect(() => {
    if (!taskId) {
      setData(null);
      setErr('');
      return;
    }
    const ac = new AbortController();
    setLoading(true);
    setErr('');
    apiGet<TaskDetailResponse>(
      `api/v1/tasks/${encodeURIComponent(taskId)}`,
      {
        include_children: includeChildren,
        turn_limit: 80,
        turn_offset: 0,
      },
      { signal: ac.signal }
    )
      .then((res) => {
        setData(res);
      })
      .catch((ex) => {
        if (!isAbortError(ex)) {
          setErr(ex?.message || '加载任务详情失败');
        }
      })
      .finally(() => {
        if (!ac.signal.aborted) setLoading(false);
      });
    return () => {
      ac.abort();
    };
  }, [taskId, includeChildren]);

  const loadMoreTurns = async (limit = 100) => {
    if (!taskId || !data || loadingMore) return;
    setLoadingMore(true);
    try {
      const nextOffset = data.turns.length;
      const res = await apiGet<TaskDetailResponse>(`api/v1/tasks/${encodeURIComponent(taskId)}`, {
        include_children: includeChildren,
        turn_limit: limit,
        turn_offset: nextOffset,
      });
      setData((prev) =>
        prev
          ? {
              ...prev,
              turns: [...prev.turns, ...res.turns],
              turns_total: res.turns_total ?? prev.turns_total,
              turns_has_more: res.turns_has_more,
            }
          : res
      );
    } catch (ex: any) {
      setErr(ex?.message || '加载更多轮次失败');
    } finally {
      setLoadingMore(false);
    }
  };

  const displayErr = (msg: string) => {
    if (msg === '加载任务详情失败') return tr(msg, 'Failed to load task details');
    if (msg === '加载更多轮次失败') return tr(msg, 'Failed to load more turns');
    return msg;
  };

  const contextOption = useMemo(() => {
    if (!data || !data.context_growth.length) return null;
    const pts = data.context_growth;
    const steps = pts.map((p) => `#${p.step}`);
    const markLines = pts
      .filter((p) => p.is_compaction)
      .map((p) => ({
        xAxis: `#${p.step}`,
        name: tr('压缩/检查点', 'Compaction / Checkpoint'),
        lineStyle: { color: '#f43f5e', type: 'dashed' as const, width: 1.5 },
        label: { formatter: tr('压缩', 'Compact'), color: '#fb7185', fontSize: 10 },
      }));

    return {
      backgroundColor: 'transparent',
      tooltip: {
        trigger: 'axis' as const,
        backgroundColor: isDark ? '#0f172a' : '#ffffff',
        borderColor: isDark ? '#334155' : '#e2e8f0',
        textStyle: { color: isDark ? '#e2e8f0' : '#0f172a', fontSize: 12 },
      },
      legend: {
        top: 0,
        textStyle: { color: isDark ? '#94a3b8' : '#475569', fontSize: 11 },
      },
      grid: { left: 48, right: 16, top: 48, bottom: 24 },
      xAxis: {
        type: 'category' as const,
        data: steps,
        axisLabel: { color: '#64748b', fontSize: 10 },
      },
      yAxis: {
        type: 'value' as const,
        axisLabel: {
          color: '#64748b',
          fontSize: 10,
          formatter: (v: number) => fmtTokens(v),
        },
        splitLine: { lineStyle: { color: isDark ? '#1e293b' : '#f1f5f9' } },
      },
      series: [
        {
          name: tr('缓存读取', 'Cache Read'),
          type: 'line' as const,
          stack: 'ctx',
          smooth: 0.2,
          showSymbol: false,
          areaStyle: { opacity: 0.35 },
          itemStyle: { color: '#10b981' },
          data: pts.map((p) => p.cache_read),
          markLine: markLines.length ? { symbol: 'none', data: markLines } : undefined,
        },
        {
          name: tr('新增输入', 'Uncached Input'),
          type: 'line' as const,
          stack: 'ctx',
          smooth: 0.2,
          showSymbol: false,
          areaStyle: { opacity: 0.4 },
          itemStyle: { color: '#6366f1' },
          data: pts.map((p) => p.input_uncached),
        },
        {
          name: tr('输出 Token', 'Output Tokens'),
          type: 'bar' as const,
          barMaxWidth: 8,
          itemStyle: { color: '#06b6d4' },
          data: pts.map((p) => p.output_total),
        },
      ],
    };
  }, [data, isDark, lang, tr]);

  if (!taskId) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/55 backdrop-blur-[2px]" onClick={onClose}>
      <div
        className={`flex h-full w-full max-w-4xl flex-col overflow-hidden border-l shadow-2xl ${
          isDark ? 'border-slate-800 bg-slate-950 text-slate-100' : 'border-slate-200 bg-slate-50 text-slate-900'
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className={`flex items-start justify-between gap-3 border-b px-5 py-4 ${isDark ? 'border-slate-800 bg-slate-900/80' : 'border-slate-200 bg-white'}`}>
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="rounded bg-indigo-500/20 px-2 py-0.5 text-xs font-medium text-indigo-400">
                {data ? agentLabel(data.task.agent_id) : '...'}
              </span>
              {data?.task.sub_agent_name && (
                <span className="rounded bg-amber-500/20 px-2 py-0.5 text-xs font-medium text-amber-400">
                  {tr('角色: {name}', 'Role: {name}', { name: data.task.sub_agent_name })}
                </span>
              )}
              {data && (
                <span
                  className={`rounded px-2 py-0.5 text-xs font-medium ${
                    data.task.status === 'running'
                      ? 'bg-emerald-500/20 text-emerald-400'
                      : isDark
                      ? 'bg-slate-800 text-slate-300'
                      : 'bg-slate-200 text-slate-700'
                  }`}
                >
                  {data.task.status === 'running'
                    ? tr('运行中', 'Running')
                    : data.task.status === 'completed'
                    ? tr('已完成', 'Completed')
                    : data.task.status === 'idle'
                    ? tr('空闲', 'Idle')
                    : data.task.status === 'error'
                    ? tr('异常', 'Error')
                    : data.task.status}
                </span>
              )}
              {data?.task.project_name && (
                <span className="text-xs text-slate-400">
                  {tr('项目: {name}', 'Project: {name}', {
                    name: localizeProjectName(data.task.project_name, lang),
                  })}
                </span>
              )}
              {data?.task.delegation && (
                <span
                  className="rounded bg-cyan-500/15 px-2 py-0.5 text-[11px] font-medium text-cyan-300"
                  title={localizeDelegationNote(
                    data.task.delegation.billing_note,
                    data.task.delegation.from_label,
                    lang
                  )}
                >
                  {tr('来自 {src}（本端计费）', 'From {src} (billed here)', {
                    src: data.task.delegation.from_label,
                  })}
                </span>
              )}
            </div>
            <h2 className="mt-1.5 truncate text-base font-semibold">
              {data?.task.title || taskId}
            </h2>
            {data && (
              <div className="mt-1 flex flex-wrap items-center gap-3 text-xs text-slate-400 tabular-nums">
                <span>{tr('开始 {ts}', 'Started {ts}', { ts: fmtDateTime(data.task.started_at) })}</span>
                <span>{tr('最近活跃 {ts}', 'Last active {ts}', { ts: fmtDateTime(data.task.last_active_at) })}</span>
                <span>{tr('压缩 {n} 次', '{n} compactions', { n: data.task.compaction_count })}</span>
                {typeof data.totals.active_duration_ms === 'number' && data.totals.active_duration_ms > 0 && (
                  <span
                    className="text-emerald-400"
                    title={tr('按 3 分钟闲置切分计算的真实活跃专注时长', 'Active focus time split by 3-minute idle gaps')}
                  >
                    {tr('专注 {dur}', 'Focus {dur}', { dur: fmtActiveDuration(data.totals.active_duration_ms) })}
                    {typeof data.totals.focus_ratio_pct === 'number' ? ` (${data.totals.focus_ratio_pct.toFixed(0)}%)` : ''}
                  </span>
                )}
                {(() => {
                  const est = data.totals.cost_provenance?.estimate_status;
                  if (!est || est === 'rate_card') return null;
                  const pm = provenanceStatusMeta(est);
                  return pm ? (
                    <span className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${pm.cls}`}>
                      {pm.label}
                      {(data.totals.cost_provenance?.fallback_share_pct ?? 0) > 0
                        ? tr(' · 占 {pct}%', ' · {pct}%', {
                            pct: data.totals.cost_provenance!.fallback_share_pct.toFixed(1),
                          })
                        : ''}
                    </span>
                  ) : null;
                })()}
                {data.children.length > 0 && (
                  <label className="inline-flex cursor-pointer items-center gap-1.5 text-indigo-400">
                    <input
                      type="checkbox"
                      checked={includeChildren}
                      onChange={(e) => setIncludeChildren(e.target.checked)}
                      className="rounded border-slate-600"
                    />
                    {tr('合并 {n} 个子任务消耗', 'Include {n} child task(s)', { n: data.children.length })}
                  </label>
                )}
              </div>
            )}
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label={tr('关闭', 'Close')}
            title={tr('关闭 (ESC)', 'Close (Esc)')}
            className={`rounded-lg p-1.5 ${isDark ? 'hover:bg-slate-800' : 'hover:bg-slate-200'}`}
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        {/* Scrollable Content */}
        <div className="flex-1 space-y-5 overflow-y-auto p-5">
          {!loading && err && !data ? (
            <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-xs text-rose-300">
              {displayErr(err)}
            </div>
          ) : loading || !data ? (
            <div className="py-20 text-center text-sm text-slate-400">{tr('加载任务明细中...', 'Loading task details...')}</div>
          ) : (
            <>
              {data.cache_miss_warning && (
                <div className="flex items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-300">
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  <span>
                    {tr(
                      '检测到连续 {n} 轮大上下文（≥20K）未能复用缓存，可能因系统提示词或工具列表变动导致。',
                      '{n} consecutive large-context turns (≥20K) missed the prompt cache, likely due to system prompt or tool-list changes.',
                      { n: data.max_zero_cache_streak }
                    )}
                  </span>
                </div>
              )}

              {/* 5-bucket summary strip */}
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
                {[
                  [tr('总消耗 Token', 'Total Tokens'), fmtTokens(data.totals.total_tokens), fmtExact(data.totals.total_tokens), 'text-indigo-400'],
                  [tr('新增输入', 'Uncached Input'), fmtTokens(data.totals.input_uncached), tr('写缓存 {tok}', 'Cache write {tok}', { tok: fmtTokens(data.totals.cache_write) }), 'text-indigo-300'],
                  [tr('缓存读取', 'Cache Read'), fmtTokens(data.totals.cache_read), tr('命中率 {rate}%', 'Hit rate {rate}%', { rate: data.totals.cache_hit_rate }), 'text-emerald-400'],
                  [tr('输出 / 思考', 'Output / Think'), fmtTokens(data.totals.output_total), tr('推理 {tok}', 'Reasoning {tok}', { tok: fmtTokens(data.totals.reasoning_tokens) }), 'text-cyan-400'],
                  [tr('等效费用', 'Equiv. Cost'), fmtCost(data.totals.cost_usd, currency, fx), tr('缓存节省 {cost}', 'Saved {cost}', { cost: fmtCost(data.totals.cache_savings_usd, currency, fx) }), 'text-amber-400'],
                ].map(([label, main, sub, cls]) => (
                  <div key={label} className={`rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
                    <div className="text-[11px] text-slate-400">{label}</div>
                    <div className={`mt-1 text-lg font-bold tabular-nums ${cls}`}>{main}</div>
                    <div className="mt-0.5 text-[11px] text-slate-500 tabular-nums">{sub}</div>
                  </div>
                ))}
              </div>

              {/* Section A: Multi-Model Breakdown */}
              <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
                <div className="mb-3 flex items-center justify-between">
                  <div className="flex items-center gap-2 text-sm font-semibold">
                    <Cpu className="h-4 w-4 text-indigo-400" />
                    <span>{tr('模型消耗拆解（共调用 {n} 个模型）', 'Model Breakdown ({n} model(s))', { n: data.model_breakdown.length })}</span>
                  </div>
                  <span className="text-xs text-slate-400 tabular-nums">
                    {tr('任务合计：{tok} · {n} 次请求', 'Task total: {tok} · {n} req', {
                      tok: fmtTokens(data.totals.total_tokens),
                      n: data.totals.requests,
                    })}
                  </span>
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs tabular-nums">
                    <thead className={`border-b ${isDark ? 'border-slate-800 text-slate-400' : 'border-slate-200 text-slate-500'}`}>
                      <tr>
                        <th className="py-2 pr-3">{tr('模型', 'Model')}</th>
                        <th className="py-2 px-2 text-right">{tr('占比', 'Share')}</th>
                        <th className="py-2 px-2 text-right">{tr('请求数', 'Req')}</th>
                        <th className="py-2 px-2 text-right">{tr('新输入', 'New In')}</th>
                        <th className="py-2 px-2 text-right">{tr('缓存读', 'Cache Rd')}</th>
                        <th className="py-2 px-2 text-right">{tr('输出(思考)', 'Out (Think)')}</th>
                        <th className="py-2 px-2 text-right">{tr('合计 Token', 'Total Tokens')}</th>
                        <th className="py-2 px-2 text-right">{tr('命中率', 'Hit Rate')}</th>
                        <th className="py-2 pl-2 text-right">{tr('费用', 'Cost')}</th>
                      </tr>
                    </thead>
                    <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                      {data.model_breakdown.map((m) => (
                        <tr key={m.model}>
                          <td className="py-2 pr-3 font-medium">
                            <div>{m.model}</div>
                            <div className="text-[10px] text-slate-500">
                              {m.provider}
                              {m.efforts.length ? ` · ${m.efforts.join('/')}` : ''}
                            </div>
                          </td>
                          <td className="py-2 px-2 text-right">
                            <div className="inline-flex items-center gap-1.5">
                              <div className={`h-1.5 w-14 overflow-hidden rounded-full ${isDark ? 'bg-slate-800' : 'bg-slate-200'}`}>
                                <div className="h-full bg-indigo-500" style={{ width: `${m.share_pct}%` }} />
                              </div>
                              <span>{m.share_pct}%</span>
                            </div>
                          </td>
                          <td className="py-2 px-2 text-right">{m.requests}</td>
                          <td className="py-2 px-2 text-right text-indigo-300">{fmtTokens(m.input_uncached)}</td>
                          <td className="py-2 px-2 text-right text-emerald-400">{fmtTokens(m.cache_read)}</td>
                          <td className="py-2 px-2 text-right text-cyan-400">
                            {fmtTokens(m.output_total)}
                            {m.reasoning_tokens > 0 && <span className="text-violet-400"> ({fmtTokens(m.reasoning_tokens)})</span>}
                          </td>
                          <td className="py-2 px-2 text-right font-semibold">{fmtTokens(m.total_tokens)}</td>
                          <td className="py-2 px-2 text-right">{m.cache_hit_rate}%</td>
                          <td className="py-2 pl-2 text-right text-amber-400">{fmtCost(m.cost_usd, currency, fx)}</td>
                        </tr>
                      ))}
                      <tr className={`font-semibold ${isDark ? 'bg-slate-800/40' : 'bg-slate-50'}`}>
                        <td className="py-2 pr-3">{tr('任务总计', 'Total')}</td>
                        <td className="py-2 px-2 text-right">100%</td>
                        <td className="py-2 px-2 text-right">{data.totals.requests}</td>
                        <td className="py-2 px-2 text-right">{fmtTokens(data.totals.input_uncached)}</td>
                        <td className="py-2 px-2 text-right">{fmtTokens(data.totals.cache_read)}</td>
                        <td className="py-2 px-2 text-right">{fmtTokens(data.totals.output_total)}</td>
                        <td className="py-2 px-2 text-right">{fmtTokens(data.totals.total_tokens)}</td>
                        <td className="py-2 px-2 text-right">{data.totals.cache_hit_rate}%</td>
                        <td className="py-2 pl-2 text-right text-amber-400">{fmtCost(data.totals.cost_usd, currency, fx)}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>

              {/* Section B: Context Growth Curve */}
              {contextOption && (
                <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
                  <div className="mb-2 flex items-center justify-between">
                    <div className="flex items-center gap-2 text-sm font-semibold">
                      <Layers className="h-4 w-4 text-emerald-400" />
                      <span>{tr('逐轮上下文变化', 'Context Growth per Turn')}</span>
                    </div>
                    <span className="text-xs text-slate-400">
                      {tr('红色虚线标示上下文压缩节点', 'Dashed red lines mark compaction points')}
                    </span>
                  </div>
                  <EChartBox option={contextOption} height={220} />
                </div>
              )}

              {/* Section C: Overhead + Top Tools + Child Tasks */}
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
                  <div className="mb-2.5 flex items-center gap-2 text-sm font-semibold">
                    <Wrench className="h-4 w-4 text-cyan-400" />
                    <span>{tr('工具调用频次（共 {n} 次）', 'Tool Calls ({n} total)', { n: data.totals.tool_calls })}</span>
                  </div>
                  {data.top_tools.length === 0 ? (
                    <div className="text-xs text-slate-500">
                      {tr('本任务无显式工具调用记录', 'No explicit tool calls recorded for this task.')}
                    </div>
                  ) : (
                    <div className="flex flex-wrap gap-1.5">
                      {data.top_tools.map((t) => (
                        <span
                          key={t.name}
                          className={`inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-mono ${
                            isDark ? 'bg-slate-800 text-slate-200' : 'bg-slate-100 text-slate-800'
                          }`}
                        >
                          <span>{t.name}</span>
                          <span className="rounded bg-cyan-500/20 px-1 text-[10px] text-cyan-400">{t.count}</span>
                        </span>
                      ))}
                    </div>
                  )}
                </div>

                <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
                  <div className="mb-2.5 flex items-center gap-2 text-sm font-semibold">
                    <GitBranch className="h-4 w-4 text-violet-400" />
                    <span>{tr('消耗构成与子任务', 'Breakdown & Child Tasks')}</span>
                  </div>
                  <div className="mb-2 flex flex-wrap gap-2 text-xs">
                    {Object.entries(data.overhead_breakdown).map(([cat, tok]) => (
                      <span
                        key={cat}
                        className={`rounded-md px-2 py-1 tabular-nums ${
                          isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-100 text-slate-700'
                        }`}
                      >
                        {categoryLabel(cat)}: <strong>{fmtTokens(tok)}</strong>
                      </span>
                    ))}
                  </div>
                  {data.children.length > 0 && (
                    <div className="mt-2 space-y-1.5">
                      {data.children.map((c) => (
                        <button
                          key={c.task_id}
                          type="button"
                          onClick={() => onSelectTask(c.task_id)}
                          className={`flex w-full items-center justify-between rounded-lg border px-2.5 py-1.5 text-left text-xs transition ${
                            isDark ? 'border-slate-800 hover:border-indigo-500/50 hover:bg-slate-800/60' : 'border-slate-200 hover:bg-slate-50'
                          }`}
                        >
                          <span className="truncate font-medium">
                            {c.sub_agent_name ? `[${c.sub_agent_name}] ` : ''}
                            {c.title}
                          </span>
                          <span className="ml-2 shrink-0 tabular-nums text-slate-400">
                            {fmtTokens(c.total_tokens)} · {tr('{n}轮', '{n}t', { n: c.requests })}
                          </span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>

              {/* Section D: Per-Turn Request Log */}
              <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
                <div className="mb-3 flex items-center justify-between">
                  <h3 className="text-sm font-semibold">
                    {tr('逐轮调用明细（共 {n} 条）', 'Turn-by-Turn Calls ({n} shown)', { n: data.turns.length })}
                  </h3>
                  <span className="text-xs text-slate-400 tabular-nums">
                    {tr('累计模型耗时 {dur}', 'Total LLM time {dur}', { dur: fmtDuration(data.totals.total_llm_duration_ms) })}
                  </span>
                </div>
                <div className="max-h-96 overflow-auto">
                  <table className="w-full text-left text-xs tabular-nums">
                    <thead className={`sticky top-0 border-b ${isDark ? 'border-slate-800 bg-slate-900 text-slate-400' : 'border-slate-200 bg-white text-slate-500'}`}>
                      <tr>
                        <th className="py-2 pr-2">#</th>
                        <th className="py-2 px-2">{tr('时间', 'Time')}</th>
                        <th className="py-2 px-2">{tr('模型 / 档位', 'Model / Effort')}</th>
                        <th className="py-2 px-2">{tr('类别', 'Type')}</th>
                        <th className="py-2 px-2 text-right">{tr('新输入', 'New In')}</th>
                        <th className="py-2 px-2 text-right">{tr('缓存读', 'Cache Rd')}</th>
                        <th className="py-2 px-2 text-right">{tr('输出', 'Output')}</th>
                        <th className="py-2 px-2 text-right">{tr('缓存命中率', 'Cache Hit')}</th>
                        <th className="py-2 px-2 text-right">{tr('耗时 / 生成速度', 'Latency / Speed')}</th>
                        <th className="py-2 pl-2">{tr('工具 / 状态', 'Tools / Status')}</th>
                      </tr>
                    </thead>
                    <tbody className={`divide-y ${isDark ? 'divide-slate-800/60' : 'divide-slate-100'}`}>
                      {data.turns.map((t) => (
                        <tr key={t.event_id} className={t.is_child ? 'opacity-80' : ''}>
                          <td className="py-1.5 pr-2 text-slate-500">{t.step}</td>
                          <td className="py-1.5 px-2 whitespace-nowrap text-slate-400">{fmtDateTime(t.occurred_at)}</td>
                          <td className="py-1.5 px-2">
                            <span className="font-medium">{t.model}</span>
                            {t.thinking_effort && (
                              <span className="ml-1 rounded bg-violet-500/20 px-1 py-0.5 text-[10px] text-violet-300">
                                {t.thinking_effort}
                              </span>
                            )}
                          </td>
                          <td className="py-1.5 px-2 text-slate-400">{categoryLabel(t.call_category)}</td>
                          <td className="py-1.5 px-2 text-right text-indigo-300">{fmtTokens(t.input_uncached)}</td>
                          <td className="py-1.5 px-2 text-right text-emerald-400">{fmtTokens(t.cache_read)}</td>
                          <td className="py-1.5 px-2 text-right text-cyan-400">{fmtTokens(t.output_total)}</td>
                          <td className="py-1.5 px-2 text-right">{t.cache_hit_rate}%</td>
                          <td
                            className="py-1.5 px-2 text-right whitespace-nowrap"
                            title={t.duration_quality === 'estimated' ? tr('估算耗时', 'Estimated duration') : undefined}
                          >
                            <span>{t.duration_quality === 'estimated' && t.duration_ms ? '~' : ''}{fmtDuration(t.duration_ms)}</span>
                            {t.decode_tps ? <span className="ml-1 text-[10px] text-slate-500">{t.decode_tps} tok/s</span> : null}
                          </td>
                          <td className="py-1.5 pl-2 text-[11px] text-slate-400">
                            {t.tool_names.length > 0
                              ? t.tool_names.slice(0, 3).join(', ')
                              : t.status === 'error'
                              ? tr('报错', 'Error')
                              : t.status === 'aborted'
                              ? tr('已中断', 'Aborted')
                              : t.stop_reason === 'stop' || t.stop_reason === 'end_turn' || t.status === 'ok'
                              ? tr('正常完成', 'OK')
                              : t.stop_reason || t.status}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                {err && (
                  <div className="mt-2 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-1.5 text-xs text-rose-300">
                    {displayErr(err)}
                  </div>
                )}
                {(data.turns_has_more || (data.turns_total ?? data.turns.length) > data.turns.length) && (
                  <div className="mt-2.5 flex items-center justify-center gap-2 text-xs">
                    <button
                      type="button"
                      disabled={loadingMore}
                      onClick={() => void loadMoreTurns(100)}
                      className={`rounded-lg px-3 py-1.5 ${isDark ? 'bg-slate-800 text-slate-200 hover:bg-slate-700' : 'bg-slate-100 text-slate-700 hover:bg-slate-200'}`}
                    >
                      {loadingMore
                        ? tr('加载中...', 'Loading...')
                        : tr('加载更多（已显示 {shown} / {total}）', 'Load more ({shown} / {total} shown)', {
                            shown: data.turns.length,
                            total: data.turns_total ?? data.turns.length,
                          })}
                    </button>
                    <button
                      type="button"
                      disabled={loadingMore}
                      onClick={() => void loadMoreTurns(1500)}
                      className="rounded-lg bg-indigo-600/20 px-3 py-1.5 text-indigo-300 hover:bg-indigo-600/30"
                    >
                      {tr('加载剩余全部', 'Load all remaining')}
                    </button>
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
