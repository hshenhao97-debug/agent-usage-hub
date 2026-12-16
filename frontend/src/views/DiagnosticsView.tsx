import React, { useEffect, useMemo, useState } from 'react';
import { AlertCircle, AlertTriangle, CheckCircle2, Info, Sparkles, Wand2 } from 'lucide-react';
import { apiGet, apiPost, isAbortError } from '../api';
import { agentLabel, fmtCost, fmtTokens } from '../format';
import { DiagnosticsResponse } from '../types';
import { ChartOption, EChartBox } from '../components/EChartBox';

interface Props {
  startDate: string;
  endDate: string;
  refreshSeq: number;
  currency: 'CNY' | 'USD';
  isDark: boolean;
  onSelectTask: (taskId: string) => void;
}

export const DiagnosticsView: React.FC<Props> = ({
  startDate,
  endDate,
  refreshSeq,
  currency,
  isDark,
  onSelectTask,
}) => {
  const [data, setData] = useState<DiagnosticsResponse | null>(null);
  const [err, setErr] = useState('');
  const [agentFilter, setAgentFilter] = useState('all');
  const [sevFilter, setSevFilter] = useState<'all' | 'critical' | 'warning'>('all');
  const [retryTick, setRetryTick] = useState(0);
  const [cleanupBusy, setCleanupBusy] = useState(false);
  const [cleanupMsg, setCleanupMsg] = useState('');

  const handleCleanupAgDuplicates = async () => {
    setCleanupBusy(true);
    setCleanupMsg('');
    try {
      const res = await apiPost<{ ok: boolean; deleted_events: number }>('api/v1/diagnostics/cleanup-ag-duplicates', {});
      setCleanupMsg(`已完成去重清理：移除 ${res.deleted_events || 0} 条分叉重复前缀事件`);
      setRetryTick((n) => n + 1);
    } catch (ex: any) {
      setCleanupMsg(`清理失败：${ex?.message || ex}`);
    } finally {
      setCleanupBusy(false);
    }
  };

  useEffect(() => {
    const ac = new AbortController();
    apiGet<DiagnosticsResponse>(
      'api/v1/diagnostics',
      {
        start_date: startDate,
        end_date: endDate,
        agent: agentFilter,
      },
      { signal: ac.signal }
    )
      .then((res) => {
        setData(res);
        setErr('');
      })
      .catch((ex) => {
        if (!isAbortError(ex)) setErr(ex?.message || '加载诊断数据失败');
      });
    return () => {
      ac.abort();
    };
  }, [startDate, endDate, agentFilter, refreshSeq, retryTick]);

  const fx = data?.exchange_rate_cny_per_usd || 7.25;

  const radarOption = useMemo<ChartOption | null>(() => {
    if (!data) return null;
    return {
      backgroundColor: 'transparent',
      radar: {
        indicator: data.radar_scores.map((r) => ({ name: `${r.name}\n(${r.score})`, max: 100 })),
        radius: '62%',
        axisName: { color: isDark ? '#cbd5e1' : '#334155', fontSize: 11 },
        splitArea: { areaStyle: { color: isDark ? ['#0f172a', '#1e293b'] : ['#f8fafc', '#f1f5f9'] } },
        splitLine: { lineStyle: { color: isDark ? '#334155' : '#cbd5e1' } },
        axisLine: { lineStyle: { color: isDark ? '#334155' : '#cbd5e1' } },
      },
      series: [
        {
          type: 'radar',
          data: [
            {
              value: data.radar_scores.map((r) => r.score),
              name: '健康维度评分',
              areaStyle: { color: 'rgba(99, 102, 241, 0.32)' },
              lineStyle: { color: '#818cf8', width: 2 },
              itemStyle: { color: '#6366f1' },
            },
          ],
        },
      ],
    };
  }, [data, isDark]);

  // Task efficiency bubble scatter: X = turns, Y = tokens, size = cost, color = cache hit rate
  const scatterOption = useMemo<ChartOption | null>(() => {
    if (!data) return null;
    const pts = data.efficiency_scatter;
    const maxCost = Math.max(0.01, ...pts.map((p) => p.cost_usd));
    return {
      backgroundColor: 'transparent',
      tooltip: {
        backgroundColor: isDark ? '#0f172a' : '#ffffff',
        borderColor: isDark ? '#334155' : '#e2e8f0',
        textStyle: { color: isDark ? '#e2e8f0' : '#0f172a', fontSize: 12 },
        formatter: (p: any) => {
          const d = p.data.meta;
          return `<strong>${d.title}</strong><br/>助手: ${agentLabel(d.agent_id)} · ${d.model}<br/>轮次: ${d.requests} · 总消耗: ${fmtTokens(d.total_tokens)}<br/>缓存命中: <strong>${d.cache_hit_rate}%</strong> · 非主对话占比: ${d.overhead_pct}%<br/>费用: ${fmtCost(d.cost_usd, currency, fx)}<br/><span style="color:#818cf8">点击查看任务详情</span>`;
        },
      },
      grid: { left: 52, right: 20, top: 20, bottom: 34 },
      xAxis: {
        name: '调用轮次',
        nameLocation: 'middle',
        nameGap: 22,
        nameTextStyle: { color: '#64748b', fontSize: 10 },
        axisLabel: { color: '#64748b', fontSize: 10 },
        splitLine: { lineStyle: { color: isDark ? '#1e293b' : '#f1f5f9' } },
      },
      yAxis: {
        name: '总Token',
        nameTextStyle: { color: '#64748b', fontSize: 10 },
        axisLabel: { color: '#64748b', fontSize: 10, formatter: (v: number) => fmtTokens(v) },
        splitLine: { lineStyle: { color: isDark ? '#1e293b' : '#f1f5f9' } },
      },
      series: [
        {
          type: 'scatter',
          data: pts.map((pt) => {
            const color = pt.cache_hit_rate >= 80 ? '#10b981' : pt.cache_hit_rate >= 50 ? '#f59e0b' : '#f43f5e';
            const size = Math.max(9, Math.min(34, 8 + Math.sqrt(pt.cost_usd / maxCost) * 26));
            return {
              value: [pt.requests, pt.total_tokens],
              symbolSize: size,
              itemStyle: { color, opacity: 0.78, borderColor: '#ffffff33', borderWidth: 1 },
              meta: pt,
            };
          }),
        },
      ],
    };
  }, [data, currency, fx, isDark]);

  // Context size bucket vs Latency & Cache Hit Rate
  const ctxLatencyOption = useMemo<ChartOption | null>(() => {
    if (!data) return null;
    const rows = data.context_latency_buckets;
    return {
      backgroundColor: 'transparent',
      tooltip: {
        trigger: 'axis' as const,
        backgroundColor: isDark ? '#0f172a' : '#ffffff',
        borderColor: isDark ? '#334155' : '#e2e8f0',
        textStyle: { color: isDark ? '#e2e8f0' : '#0f172a', fontSize: 12 },
      },
      legend: { top: 0, textStyle: { color: isDark ? '#94a3b8' : '#475569', fontSize: 11 } },
      grid: { left: 42, right: 42, top: 32, bottom: 24 },
      xAxis: {
        type: 'category' as const,
        data: rows.map((r) => r.bucket),
        axisLabel: { color: '#64748b', fontSize: 10 },
      },
      yAxis: [
        {
          type: 'value' as const,
          name: '均耗(s)',
          nameTextStyle: { color: '#64748b', fontSize: 10 },
          axisLabel: { color: '#64748b', fontSize: 10 },
          splitLine: { lineStyle: { color: isDark ? '#1e293b' : '#f1f5f9' } },
        },
        {
          type: 'value' as const,
          name: '命中%',
          max: 100,
          nameTextStyle: { color: '#10b981', fontSize: 10 },
          axisLabel: { color: '#10b981', fontSize: 10 },
          splitLine: { show: false },
        },
      ],
      series: [
        {
          name: '平均耗时(s)',
          type: 'bar',
          barMaxWidth: 22,
          itemStyle: { color: '#6366f1', borderRadius: [3, 3, 0, 0] },
          data: rows.map((r) => r.avg_duration_s),
        },
        {
          name: '缓存命中率(%)',
          type: 'line',
          yAxisIndex: 1,
          smooth: 0.25,
          itemStyle: { color: '#10b981' },
          data: rows.map((r) => r.cache_hit_rate),
        },
      ],
    };
  }, [data, isDark]);

  if (!data) {
    return err ? (
      <div className="my-8 rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-center text-xs text-rose-300">
        <div>{err}</div>
        <button
          type="button"
          onClick={() => setRetryTick((n) => n + 1)}
          className="mt-2 rounded-lg bg-rose-500/20 px-3 py-1 font-medium text-rose-200 hover:bg-rose-500/30"
        >
          重试加载
        </button>
      </div>
    ) : (
      <div className="py-20 text-center text-sm text-slate-400">正在分析用量数据...</div>
    );
  }

  const filteredFindings = data.findings.filter((f) => {
    if (sevFilter === 'critical') return f.severity === 'critical';
    if (sevFilter === 'warning') return f.severity === 'critical' || f.severity === 'warning';
    return true;
  });

  const scoreTone =
    data.health_score >= 85 ? 'text-emerald-400' : data.health_score >= 70 ? 'text-amber-400' : 'text-rose-400';

  return (
    <div className="space-y-5">
      {err && (
        <div className="flex items-center justify-between gap-2 rounded-xl border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
          <span>刷新失败（当前展示上次已同步的数据 {data.range.start_date} ~ {data.range.end_date}）：{err}</span>
          <button
            type="button"
            onClick={() => setRetryTick((n) => n + 1)}
            className="shrink-0 rounded bg-rose-500/20 px-2 py-0.5 text-rose-200 hover:bg-rose-500/30"
          >
            重试
          </button>
        </div>
      )}
      {(data.unpriced_models?.length || 0) > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-200">
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 shrink-0 text-amber-400" />
            <span>
              <strong>模型未配置单价提醒：</strong>
              以下高用量模型暂未设置单价，当前按默认费率估算（输入 $1 / 缓存 $0.1 / 输出 $4，每百万 Token）：
              <span className="ml-1 font-mono text-[11px] text-amber-300">
                {(data.unpriced_models || []).map((m) => `${m.model} (${fmtTokens(m.total_tokens)})`).join('、')}
              </span>
            </span>
          </div>
          <span className="text-[11px] text-amber-300">请前往「额度与成本」配置模型单价</span>
        </div>
      )}

      {cleanupMsg && (
        <div className="rounded-xl border border-emerald-500/40 bg-emerald-500/10 px-4 py-2 text-xs text-emerald-300">
          {cleanupMsg}
        </div>
      )}

      {/* Header Banner */}
      <div className={`flex flex-wrap items-center justify-between gap-3 rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
        <div className="flex flex-wrap items-center gap-4">
          <div className="flex items-baseline gap-2 tabular-nums">
            <span className={`text-4xl font-black ${scoreTone}`}>{data.health_score}</span>
            <span className="text-sm font-semibold text-slate-400">/ 100 · {data.grade} 级</span>
          </div>
          <div className="text-xs text-slate-400">
            <div>
              已扫描 <strong className={isDark ? 'text-slate-100' : 'text-slate-900'}>{data.summary.analyzed_tasks}</strong> 个任务 /{' '}
              <strong className={isDark ? 'text-slate-100' : 'text-slate-900'}>{data.summary.analyzed_requests.toLocaleString()}</strong> 次调用（{fmtTokens(data.summary.analyzed_tokens)}）
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-2">
              <span className="text-rose-400">高危 {data.summary.critical_count} 项</span>
              <span className="text-amber-400">警告 {data.summary.warning_count} 项</span>
              <span className="text-emerald-400">
                预计可节省 {fmtCost(data.summary.potential_savings_usd, currency, fx)}
              </span>
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-xs">
          <select
            value={agentFilter}
            onChange={(e) => setAgentFilter(e.target.value)}
            className={`rounded-lg border px-2.5 py-1.5 ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
          >
            <option value="all">全部助手</option>
            <option value="codex">仅 Codex</option>
            <option value="antigravity">仅 Antigravity</option>
            <option value="kimi">仅 Kimi</option>
            <option value="hanako">仅 Hanako</option>
            <option value="claude">仅 Claude Code</option>
          </select>

          {([
            ['all', '全部检查项'],
            ['warning', '仅看告警以上'],
            ['critical', '仅看高危'],
          ] as const).map(([k, lbl]) => (
            <button
              key={k}
              type="button"
              onClick={() => setSevFilter(k)}
              className={`rounded-lg px-2.5 py-1.5 transition ${
                sevFilter === k
                  ? 'bg-indigo-600 text-white'
                  : isDark
                  ? 'bg-slate-800 text-slate-300 hover:bg-slate-700'
                  : 'bg-slate-100 text-slate-700'
              }`}
            >
              {lbl}
            </button>
          ))}
        </div>
      </div>

      {/* Visual Diagnostic Row: Radar + Task Efficiency Bubble Scatter + Context vs Latency */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <h3 className="mb-1 text-sm font-semibold">综合健康评分</h3>
          <p className="mb-2 text-[11px] text-slate-400">缓存效率 · 上下文控制 · 开销控制 · 速度与稳定</p>
          {radarOption && <EChartBox option={radarOption} height={240} />}
        </div>

        <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <h3 className="mb-1 text-sm font-semibold">任务效率分布（点击查看详情）</h3>
          <p className="mb-2 text-[11px] text-slate-400">绿≥80%命中 · 黄50-80% · 红&lt;50%（右上角红色大圆点为优先优化项）</p>
          {scatterOption && (
            <EChartBox
              option={scatterOption}
              height={240}
              onChartClick={(p) => {
                if (p?.data?.meta?.task_id) onSelectTask(p.data.meta.task_id);
              }}
            />
          )}
        </div>

        <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <h3 className="mb-1 text-sm font-semibold">上下文长度与响应速度</h3>
          <p className="mb-2 text-[11px] text-slate-400">查看对话变长后，响应是否变慢或缓存命中是否下降</p>
          {ctxLatencyOption && <EChartBox option={ctxLatencyOption} height={240} />}
        </div>
      </div>

      {/* 7 Structured Diagnostic Findings */}
      <div className="space-y-3.5">
        {filteredFindings.map((f) => {
          const icon =
            f.severity === 'critical' ? (
              <AlertCircle className="h-5 w-5 text-rose-400" />
            ) : f.severity === 'warning' ? (
              <AlertTriangle className="h-5 w-5 text-amber-400" />
            ) : f.severity === 'good' ? (
              <CheckCircle2 className="h-5 w-5 text-emerald-400" />
            ) : (
              <Info className="h-5 w-5 text-cyan-400" />
            );

          const borderCls =
            f.severity === 'critical'
              ? 'border-rose-500/45'
              : f.severity === 'warning'
              ? 'border-amber-500/40'
              : f.severity === 'good'
              ? 'border-emerald-500/35'
              : isDark
              ? 'border-slate-800'
              : 'border-slate-200';

          return (
            <div
              key={f.id}
              className={`rounded-xl border p-4 ${borderCls} ${isDark ? 'bg-slate-900/80' : 'bg-white'}`}
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="flex items-start gap-2.5">
                  <div className="mt-0.5 shrink-0">{icon}</div>
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <h3 className="text-sm font-bold">{f.title}</h3>
                      <span className={`rounded px-1.5 py-0.5 text-[10px] ${isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-100 text-slate-600'}`}>
                        {f.category}
                      </span>
                      {f.score_impact > 0 && (
                        <span className="rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-medium text-rose-400">
                          -{f.score_impact} 分
                        </span>
                      )}
                    </div>
                    <p className="mt-1 text-xs font-medium">{f.headline}</p>
                  </div>
                </div>

                <div className="text-right text-xs tabular-nums">
                  <div className="font-mono font-bold">{f.metric_value}</div>
                  <div className="text-[11px] text-slate-400">{f.benchmark}</div>
                  {f.potential_savings_usd > 0 && (
                    <div className="mt-0.5 font-medium text-emerald-400">
                      预估可省 {fmtCost(f.potential_savings_usd, currency, fx)}
                    </div>
                  )}
                  {f.id === 'cross_session_duplicates' && (
                    <button
                      type="button"
                      disabled={cleanupBusy}
                      onClick={handleCleanupAgDuplicates}
                      className="mt-1.5 inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                    >
                      <Wand2 className="h-3 w-3" />
                      {cleanupBusy ? '去重清理中...' : '一键清理分叉重复'}
                    </button>
                  )}
                </div>
              </div>

              <div className={`mt-3 grid grid-cols-1 gap-3 rounded-lg p-3 text-xs md:grid-cols-2 ${isDark ? 'bg-slate-950/65 text-slate-300' : 'bg-slate-50 text-slate-700'}`}>
                <div>
                  <div className="mb-1 text-[11px] font-semibold text-slate-400">根因分析</div>
                  <p className="leading-relaxed">{f.explanation}</p>
                </div>
                <div>
                  <div className="mb-1 flex items-center gap-1 text-[11px] font-semibold text-indigo-400">
                    <Sparkles className="h-3 w-3" />
                    优化建议
                  </div>
                  <p className="leading-relaxed">{f.recommendation}</p>
                </div>
              </div>

              {f.affected_items.length > 0 && (
                <div className="mt-3">
                  <div className="mb-1.5 text-[11px] font-semibold text-slate-400">
                    {f.affected_items.some((it) => Boolean(it.task_id)) ? '关联任务（点击查看详情）' : '涉及对象'}
                  </div>
                  <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                    {f.affected_items.map((item, idx) => (
                      <div
                        key={`${f.id}-${idx}`}
                        onClick={() => item.task_id && onSelectTask(item.task_id)}
                        className={`flex items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs transition ${
                          item.task_id ? 'cursor-pointer' : ''
                        } ${
                          isDark
                            ? 'border-slate-800/90 bg-slate-950/50 hover:border-indigo-500/50'
                            : 'border-slate-200 bg-slate-50 hover:border-indigo-400'
                        }`}
                      >
                        <div className="min-w-0 flex-1">
                          <div className="truncate font-medium" title={item.title}>
                            {item.agent_id && item.agent_id !== 'all' && (
                              <span className="mr-1.5 rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300">
                                {agentLabel(item.agent_id)}
                              </span>
                            )}
                            {item.title}
                          </div>
                          <div className="mt-0.5 text-[11px] text-amber-400">{item.detail_metric}</div>
                        </div>
                        <div className="shrink-0 text-right tabular-nums text-slate-400">
                          <div className={isDark ? 'font-semibold text-slate-200' : 'font-semibold text-slate-900'}>
                            {item.tokens > 0 ? fmtTokens(item.tokens) : '—'}
                          </div>
                          {item.cost_usd > 0 && <div className="text-[10px] text-amber-400">{fmtCost(item.cost_usd, currency, fx)}</div>}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
};
