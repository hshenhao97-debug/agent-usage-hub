import React, { useMemo, useState } from 'react';
import {
  Activity,
  ArrowUpRight,
  Cpu,
  Flame,
  Gauge,
  HeartPulse,
  Layers,
  ShieldCheck,
  Zap,
} from 'lucide-react';
import {
  agentColor,
  agentLabel,
  categoryLabel,
  fmtActiveDuration,
  fmtCost,
  fmtExact,
  fmtRelativeAgo,
  fmtTokens,
  provenanceStatusMeta,
} from '../format';
import { useI18n } from '../i18n';
import {
  localizeAccountName,
  localizeDiagnosticDimension,
  localizeDiagnosticFinding,
} from '../i18n/backendText';
import { OverviewResponse, QuotaAccount } from '../types';
import { ChartOption, EChartBox } from '../components/EChartBox';
import { HeatmapGrid } from '../components/HeatmapGrid';
import { SortableQuotaGrid } from '../components/SortableQuotaGrid';

interface Props {
  data: OverviewResponse;
  currency: 'CNY' | 'USD';
  isDark: boolean;
  heatmapDays: number;
  onHeatmapDaysChange: (d: number) => void;
  onSelectAgent: (agentId: string) => void;
  onSelectTask: (taskId: string) => void;
  onSelectModel: (model: string) => void;
  onSelectDate: (date: string) => void;
  onCalibrateQuota: (acct: QuotaAccount) => void;
  onOpenDiagnostics: () => void;
  onOpenQuotas?: () => void;
  onOpenErrors?: () => void;
  onOpenCostBreakdown?: (tab?: 'api' | 'credit' | 'subscription') => void;
}

const MiniSparkline: React.FC<{ values: number[]; color: string }> = ({ values, color }) => {
  const { tr } = useI18n();
  const pts = values.length ? values : [0];
  const max = Math.max(1, ...pts);
  return (
    <div
      className="flex h-7 items-end gap-[2px]"
      title={tr('当前周期活跃节奏分布', 'Activity distribution across period')}
    >
      {pts.map((v, i) => {
        const h = v > 0 ? Math.max(14, Math.round((v / max) * 100)) : 8;
        return (
          <div
            key={i}
            className="flex-1 rounded-t-[2px] transition-all"
            style={{
              height: `${h}%`,
              backgroundColor: v > 0 ? color : 'rgba(148,163,184,0.18)',
              opacity: v > 0 ? 0.85 : 0.45,
            }}
          />
        );
      })}
    </div>
  );
};

export const OverviewView: React.FC<Props> = ({
  data,
  currency,
  isDark,
  heatmapDays,
  onHeatmapDaysChange,
  onSelectAgent,
  onSelectTask,
  onSelectModel,
  onSelectDate,
  onCalibrateQuota,
  onOpenDiagnostics,
  onOpenQuotas,
  onOpenErrors,
  onOpenCostBreakdown,
}) => {
  const { lang, tr } = useI18n();
  const [chartDim, setChartDim] = useState<'agent' | 'model' | 'tokens' | 'overhead'>('agent');
  const [chartVisual, setChartVisual] = useState<'bar' | 'area' | 'cumulative'>('bar');
  const [overlayCost, setOverlayCost] = useState<boolean>(true);
  const [donutMode, setDonutMode] = useState<'agent' | 'model' | 'tokens' | 'overhead'>('agent');

  const fx = data.exchange_rate_cny_per_usd || 7.25;
  const kpi = data.kpi;
  const diag = data.diagnostics_summary;
  const costAnalysis = data.cost_analysis;

  const [showInactiveAgents, setShowInactiveAgents] = useState<boolean>(false);

  const { visibleAgents, hiddenInactiveCount } = useMemo(() => {
    const sorted = [...data.agents].sort((a, b) => {
      if (a.status === 'running' && b.status !== 'running') return -1;
      if (b.status === 'running' && a.status !== 'running') return 1;
      return b.period_tokens - a.period_tokens;
    });
    if (showInactiveAgents) {
      return { visibleAgents: sorted, hiddenInactiveCount: 0 };
    }
    const active = sorted.filter(
      (a) =>
        a.period_tokens > 0 ||
        a.status === 'running' ||
        (a.installed !== false && a.agent_id !== 'claude')
    );
    if (active.length === 0) {
      return { visibleAgents: sorted, hiddenInactiveCount: 0 };
    }
    return {
      visibleAgents: active,
      hiddenInactiveCount: Math.max(0, sorted.length - active.length),
    };
  }, [data.agents, showInactiveAgents]);

  // Main Hero Trend Chart (moved to top!)
  const trendOption = useMemo<ChartOption>(() => {
    const ts = data.timeseries;
    const series: any[] = [];
    const mul = currency === 'CNY' ? fx : 1;
    const sym = currency === 'CNY' ? '¥' : '$';

    if (chartVisual === 'cumulative') {
      series.push({
        name: tr('累计消耗 Token', 'Cumulative Tokens'),
        type: 'line',
        smooth: 0.25,
        showSymbol: ts.buckets.length <= 24,
        lineStyle: { width: 2.5, color: '#6366f1' },
        itemStyle: { color: '#6366f1' },
        areaStyle: {
          color: {
            type: 'linear',
            x: 0,
            y: 0,
            x2: 0,
            y2: 1,
            colorStops: [
              { offset: 0, color: 'rgba(99,102,241,0.40)' },
              { offset: 1, color: 'rgba(99,102,241,0.02)' },
            ],
          },
        },
        data: ts.cumulative_tokens || [],
      });
    } else {
      const isArea = chartVisual === 'area';
      const common = isArea
        ? { type: 'line', stack: 'total', smooth: 0.28, showSymbol: false, areaStyle: { opacity: 0.35 }, lineStyle: { width: 1.6 } }
        : { type: 'bar', stack: 'total', barMaxWidth: 24 };

      if (chartDim === 'agent') {
        Object.entries(ts.by_agent).forEach(([ag, arr]) => {
          series.push({
            name: agentLabel(ag),
            ...common,
            itemStyle: { color: agentColor(ag), borderRadius: isArea ? 0 : [2, 2, 0, 0] },
            data: arr,
          });
        });
      } else if (chartDim === 'model') {
        const palette = ['#6366f1', '#10b981', '#06b6d4', '#f59e0b', '#ec4899', '#a855f7'];
        Object.entries(ts.by_model).forEach(([m, arr], idx) => {
          series.push({
            name: m,
            ...common,
            itemStyle: { color: palette[idx % palette.length] },
            data: arr,
          });
        });
      } else if (chartDim === 'tokens') {
        series.push(
          { name: tr('缓存读取', 'Cache Read'), ...common, itemStyle: { color: '#10b981' }, data: ts.by_token_bucket.cache_read || [] },
          { name: tr('新增输入', 'Uncached Input'), ...common, itemStyle: { color: '#6366f1' }, data: ts.by_token_bucket.input_uncached || [] },
          { name: tr('缓存写入', 'Cache Write'), ...common, itemStyle: { color: '#f59e0b' }, data: ts.by_token_bucket.cache_write || [] },
          { name: tr('输出', 'Output'), ...common, itemStyle: { color: '#06b6d4' }, data: ts.by_token_bucket.output_total || [] }
        );
      } else {
        series.push(
          { name: tr('主对话', 'Conversation'), ...common, itemStyle: { color: '#6366f1' }, data: ts.by_token_bucket.conversation || [] },
          { name: tr('后台与子任务', 'Overhead & Subagents'), ...common, itemStyle: { color: '#f43f5e' }, data: ts.by_token_bucket.overhead || [] }
        );
      }
    }

    if (overlayCost && chartVisual !== 'cumulative') {
      const cashArr = ts.cash_cost_usd || [];
      const equivArr = ts.all_api_equiv_usd || ts.cost_usd || [];
      series.push(
        {
          name: tr('等效 API 价值({sym})', 'API Equiv. ({sym})', { sym }),
          type: 'line',
          yAxisIndex: 1,
          smooth: 0.25,
          showSymbol: false,
          lineStyle: { width: 2.4, color: '#38bdf8' },
          itemStyle: { color: '#38bdf8' },
          data: equivArr.map((v) => Number((v * mul).toFixed(2))),
        },
        {
          name: tr('实际现金支出({sym})', 'Cash Spend ({sym})', { sym }),
          type: 'line',
          yAxisIndex: 1,
          smooth: 0.25,
          showSymbol: false,
          lineStyle: { width: 1.7, type: 'dashed', color: '#a855f7' },
          itemStyle: { color: '#a855f7' },
          data: cashArr.map((v) => Number((v * mul).toFixed(2))),
        }
      );
    }

    return {
      backgroundColor: 'transparent',
      tooltip: {
        trigger: 'axis' as const,
        axisPointer: { type: chartVisual === 'bar' ? ('shadow' as const) : ('cross' as const) },
        backgroundColor: isDark ? '#0f172a' : '#ffffff',
        borderColor: isDark ? '#334155' : '#e2e8f0',
        textStyle: { color: isDark ? '#e2e8f0' : '#0f172a', fontSize: 12 },
      },
      legend: {
        top: 0,
        type: 'scroll' as const,
        textStyle: { color: isDark ? '#94a3b8' : '#475569', fontSize: 11 },
      },
      grid: { left: 50, right: overlayCost && chartVisual !== 'cumulative' ? 48 : 16, top: 36, bottom: 26 },
      xAxis: {
        type: 'category' as const,
        data: ts.buckets,
        axisLabel: { color: '#64748b', fontSize: 10 },
      },
      yAxis: [
        {
          type: 'value' as const,
          axisLabel: { color: '#64748b', fontSize: 10, formatter: (v: number) => fmtTokens(v) },
          splitLine: { lineStyle: { color: isDark ? '#1e293b' : '#f1f5f9' } },
        },
        {
          type: 'value' as const,
          show: overlayCost && chartVisual !== 'cumulative',
          axisLabel: { color: '#a855f7', fontSize: 10, formatter: (v: number) => `${sym}${v}` },
          splitLine: { show: false },
        },
      ],
      series,
    };
  }, [data.timeseries, chartDim, chartVisual, overlayCost, currency, fx, isDark, lang, tr]);

  // Companion Visual Donut Chart (right next to Hero Trend)
  const donutOption = useMemo<ChartOption>(() => {
    let items: { name: string; value: number; color?: string; rawId?: string }[] = [];
    if (donutMode === 'agent') {
      items = data.agents
        .filter((a) => a.period_tokens > 0)
        .map((a) => ({
          name: localizeAccountName(a.display_name, a.agent_id, lang),
          value: a.period_tokens,
          color: agentColor(a.agent_id),
          rawId: a.agent_id,
        }));
    } else if (donutMode === 'model') {
      const palette = ['#6366f1', '#10b981', '#06b6d4', '#f59e0b', '#ec4899', '#a855f7', '#64748b'];
      items = data.top_models.slice(0, 7).map((m, idx) => ({
        name: m.model,
        value: m.total_tokens,
        color: palette[idx % palette.length],
        rawId: m.model,
      }));
    } else if (donutMode === 'tokens') {
      items = [
        { name: tr('缓存读取', 'Cache Read'), value: kpi.cache_read, color: '#10b981' },
        { name: tr('新增输入', 'Uncached Input'), value: kpi.input_uncached, color: '#6366f1' },
        { name: tr('缓存写入', 'Cache Write'), value: kpi.cache_write, color: '#f59e0b' },
        { name: tr('输出 Token', 'Output Tokens'), value: kpi.output_total, color: '#06b6d4' },
      ].filter((x) => x.value > 0);
    } else {
      const colors: Record<string, string> = {
        conversation: '#6366f1',
        subagent: '#a855f7',
        compaction: '#f43f5e',
        automation: '#f59e0b',
        auxiliary: '#64748b',
      };
      items = Object.entries(kpi.overhead_breakdown)
        .filter(([, v]) => v.tokens > 0)
        .map(([k, v]) => ({ name: categoryLabel(k), value: v.tokens, color: colors[k] || '#64748b' }));
    }

    return {
      backgroundColor: 'transparent',
      tooltip: {
        trigger: 'item' as const,
        backgroundColor: isDark ? '#0f172a' : '#ffffff',
        borderColor: isDark ? '#334155' : '#e2e8f0',
        textStyle: { color: isDark ? '#e2e8f0' : '#0f172a', fontSize: 12 },
        formatter: (p: any) => `${p.name}<br/><strong>${fmtTokens(p.value)}</strong> (${p.percent}%)`,
      },
      legend: {
        bottom: 0,
        type: 'scroll' as const,
        textStyle: { color: isDark ? '#94a3b8' : '#475569', fontSize: 11 },
      },
      title: {
        text: fmtTokens(kpi.total_tokens),
        subtext: tr('现金 {amt}', 'Cash {amt}', {
          amt: fmtCost(kpi.total_cash_usd ?? kpi.api_cost_usd, currency, fx),
        }),
        left: 'center',
        top: '36%',
        textStyle: { color: isDark ? '#f8fafc' : '#0f172a', fontSize: 18, fontWeight: 700 },
        subtextStyle: { color: '#a855f7', fontSize: 12 },
      },
      series: [
        {
          type: 'pie',
          radius: ['52%', '74%'],
          center: ['50%', '43%'],
          avoidLabelOverlap: true,
          label: { show: false },
          itemStyle: { borderColor: isDark ? '#0f172a' : '#ffffff', borderWidth: 2, borderRadius: 4 },
          data: items.map((it) => ({
            name: it.name,
            value: it.value,
            rawId: it.rawId,
            itemStyle: it.color ? { color: it.color } : undefined,
          })),
        },
      ],
    };
  }, [data.agents, data.top_models, donutMode, kpi, currency, fx, isDark, lang, tr]);

  const totForBar = Math.max(1, kpi.total_tokens);
  const pctIn = (kpi.input_uncached / totForBar) * 100;
  const pctCr = (kpi.cache_read / totForBar) * 100;
  const pctCw = (kpi.cache_write / totForBar) * 100;
  const pctOut = (kpi.output_total / totForBar) * 100;

  const granLabel =
    data.timeseries.granularity === 'hourly'
      ? tr('按小时', 'Hourly')
      : data.timeseries.granularity === 'weekly'
      ? tr('按周汇总', 'Weekly')
      : tr('按天', 'Daily');

  const scoreColor =
    (diag?.health_score ?? 100) >= 85
      ? 'text-emerald-400'
      : (diag?.health_score ?? 100) >= 70
      ? 'text-amber-400'
      : 'text-rose-400';

  const dateRangeLabel =
    data.range.start_date === data.range.end_date
      ? data.range.start_date
      : `${data.range.start_date} ~ ${data.range.end_date}`;

  return (
    <div className="space-y-5">
      {/* Row 1: 5 High-Density KPI Capsules */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
        <div className={`rounded-xl border p-3.5 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>{tr('当前运行', 'Active Now')}</span>
            <Activity className={`h-4 w-4 ${kpi.running_tasks > 0 ? 'text-emerald-400 animate-pulse' : 'text-slate-500'}`} />
          </div>
          <div className="mt-1.5 flex items-baseline gap-2 tabular-nums">
            <span className={`text-2xl font-bold ${kpi.running_tasks > 0 ? 'text-emerald-400' : ''}`}>
              {kpi.running_tasks}
            </span>
            <span className="text-xs text-slate-400">
              {tr('运行中 · {n} 个助手', 'running · {n} agents', { n: kpi.running_agents })}
            </span>
          </div>
          <div className="mt-2 flex flex-wrap items-center justify-between gap-1 text-[11px] text-slate-500 tabular-nums">
            <span>
              {tr('请求 {n}', 'Reqs {n}', { n: kpi.requests.toLocaleString() })}
              {typeof kpi.active_duration_ms === 'number' && kpi.active_duration_ms > 0
                ? tr(' · 专注 {dur}', ' · Focus {dur}', { dur: fmtActiveDuration(kpi.active_duration_ms) })
                : ''}
            </span>
            {kpi.errors > 0 ? (
              <button
                type="button"
                onClick={() => onOpenErrors?.()}
                className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-1.5 py-0.5 font-medium text-rose-400 transition hover:bg-rose-500/25"
                title={tr('查看报错与中断明细及关联任务', 'Inspect errors, aborts, and linked tasks')}
              >
                {tr('请求异常 {n} · 明细', '{n} errors · Details', { n: kpi.errors.toLocaleString() })}
              </button>
            ) : (
              <button
                type="button"
                onClick={() => onOpenErrors?.()}
                className="text-emerald-500/80 hover:underline"
                title={tr('查看异常记录', 'View error log')}
              >
                {tr('0 异常', '0 errors')}
              </button>
            )}
          </div>
        </div>

        <div className={`rounded-xl border p-3.5 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>{tr('实际消耗 Token', 'Tokens Used')}</span>
            <Zap className="h-4 w-4 text-indigo-400" />
          </div>
          <div className="mt-1.5 text-2xl font-bold tabular-nums" title={fmtExact(kpi.total_tokens)}>
            {fmtTokens(kpi.total_tokens)}
          </div>
          <div className="mt-2 flex h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
            <div className="bg-emerald-500" style={{ width: `${pctCr}%` }} />
            <div className="bg-indigo-500" style={{ width: `${pctIn}%` }} />
            <div className="bg-amber-500" style={{ width: `${pctCw}%` }} />
            <div className="bg-cyan-400" style={{ width: `${pctOut}%` }} />
          </div>
          <div className="mt-1.5 flex flex-wrap gap-x-2 text-[10px] text-slate-400 tabular-nums">
            <span className="text-indigo-300">{tr('入 {v}', 'In {v}', { v: fmtTokens(kpi.input_uncached) })}</span>
            <span className="text-emerald-400">{tr('缓 {v}', 'Cache {v}', { v: fmtTokens(kpi.cache_read) })}</span>
            <span className="text-cyan-400">{tr('出 {v}', 'Out {v}', { v: fmtTokens(kpi.output_total) })}</span>
          </div>
        </div>

        <div className={`rounded-xl border p-3.5 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>{tr('缓存命中率', 'Cache Hit Rate')}</span>
            <ShieldCheck className="h-4 w-4 text-emerald-400" />
          </div>
          <div className="mt-1.5 flex items-baseline gap-2 tabular-nums">
            <span className="text-2xl font-bold text-emerald-400">{kpi.cache_hit_rate}%</span>
            <span className="text-xs text-slate-400">{tr('缓存复用', 'reuse')}</span>
          </div>
          <div className="mt-2 text-[11px] text-slate-400 tabular-nums">
            {tr('缓存节省 ', 'Saved ')}
            <span className="font-medium text-emerald-400">{fmtCost(kpi.cache_savings_usd, currency, fx)}</span>
          </div>
        </div>

        <div className={`rounded-xl border p-3.5 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>{tr('非主对话占比', 'Overhead Ratio')}</span>
            <Layers className="h-4 w-4 text-rose-400" />
          </div>
          <div className="mt-1.5 flex items-baseline gap-2 tabular-nums">
            <span className="text-2xl font-bold">{kpi.overhead_ratio}%</span>
            <span className="text-xs text-slate-400">{fmtTokens(kpi.overhead_tokens)}</span>
          </div>
          <div className="mt-2 flex flex-wrap gap-1.5 text-[10px] text-slate-400 tabular-nums">
            {(['subagent', 'compaction', 'automation'] as const).map((k) =>
              kpi.overhead_breakdown[k]?.tokens ? (
                <span key={k}>
                  {categoryLabel(k)} {fmtTokens(kpi.overhead_breakdown[k].tokens)}
                </span>
              ) : null
            )}
            {kpi.overhead_tokens === 0 && <span>{tr('全为主对话', 'All conversation')}</span>}
          </div>
        </div>

        <div
          onClick={() =>
            onOpenCostBreakdown
              ? onOpenCostBreakdown(
                  kpi.api_cost_usd > 0
                    ? 'api'
                    : (kpi.api_credit_covered_usd || 0) > 0
                    ? 'credit'
                    : 'subscription'
                )
              : onOpenQuotas?.()
          }
          className={`col-span-2 rounded-xl border p-3.5 transition lg:col-span-1 ${
            onOpenCostBreakdown || onOpenQuotas ? 'cursor-pointer hover:border-sky-500/50' : ''
          } ${isDark ? 'border-sky-500/30 bg-slate-900/75' : 'border-sky-200 bg-white'}`}
          title={tr(
            '查看等效 API 价值、独立 API 实付、订阅赠金抵扣与包月订阅分摊明细',
            'View API-equivalent value, API cash spend, promo credits, and subscription allocation'
          )}
        >
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>{tr('等效 API 总价值', 'API Equiv. Value')}</span>
            <span className="inline-flex items-center gap-1 text-[10px] font-medium text-sky-400">
              {tr('明细', 'Details')}
              <Flame className="h-3.5 w-3.5 text-sky-400" />
            </span>
          </div>
          <div className="mt-1.5 flex items-baseline gap-2 tabular-nums">
            <span className="text-2xl font-bold text-sky-400">
              {fmtCost(costAnalysis?.all_api_equiv_usd ?? kpi.total_cost_usd, currency, fx)}
            </span>
            {costAnalysis?.overall_sub_roi_multiple !== null && costAnalysis?.overall_sub_roi_multiple !== undefined && (
              <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-400">
                {tr('{n}x 回报', '{n}x ROI', { n: costAnalysis.overall_sub_roi_multiple })}
              </span>
            )}
          </div>
          {(() => {
            const allEq = Math.max(1e-6, costAnalysis?.all_api_equiv_usd ?? kpi.total_cost_usd ?? 1);
            const subDir = Math.max(0, costAnalysis?.direct_subscription_shadow_usd ?? (kpi.subscription_equiv_usd - (kpi.api_credit_covered_usd || 0)));
            const cred = Math.max(0, kpi.api_credit_covered_usd || 0);
            const indep = Math.max(0, kpi.api_cost_usd || 0);
            return (
              <div className="mt-2 flex h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
                <div className="bg-sky-400" style={{ width: `${(subDir / allEq) * 100}%` }} title={tr('订阅包内等效 API', 'Subscription API equiv.')} />
                <div className="bg-teal-400" style={{ width: `${(cred / allEq) * 100}%` }} title={tr('订阅赠金抵扣', 'Promo credit covered')} />
                <div className="bg-amber-500" style={{ width: `${(indep / allEq) * 100}%` }} title={tr('按量 API 实际支出', 'API cash spend')} />
              </div>
            );
          })()}
          <div className="mt-1.5 flex flex-wrap items-center gap-x-1.5 gap-y-1 text-[10px] tabular-nums">
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onOpenCostBreakdown ? onOpenCostBreakdown('subscription') : onOpenQuotas?.();
              }}
              className="rounded px-1 py-0.5 text-left text-violet-300 transition hover:bg-violet-500/20"
              title={tr('实际现金总支出（包月订阅分摊 + 按量 API 实付）', 'Total cash spend (subscription alloc. + API pay-as-you-go)')}
            >
              {tr('实付 {cash}（订阅 {sub} + API {api}）', 'Cash {cash} (Sub {sub} + API {api})', {
                cash: fmtCost(kpi.total_cash_usd ?? kpi.api_cost_usd, currency, fx),
                sub: fmtCost(kpi.fixed_subscription_usd ?? 0, currency, fx),
                api: fmtCost(kpi.api_cost_usd, currency, fx),
              })}
            </button>
            {(kpi.api_credit_covered_usd || 0) > 0 && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  onOpenCostBreakdown?.('credit');
                }}
                className="rounded bg-teal-500/15 px-1.5 py-0.5 font-medium text-teal-300 transition hover:bg-teal-500/25"
                title={tr(
                  '订阅附赠 API 额度抵扣（不计入实付现金，点击查看明细）',
                  'Promo API credit covered (excluded from cash spend; click for details)'
                )}
              >
                {tr('赠金抵扣 {amt}', 'Credit {amt}', {
                  amt: fmtCost(kpi.api_credit_covered_usd || 0, currency, fx),
                })}
              </button>
            )}
            {(() => {
              const pm = provenanceStatusMeta(kpi.cost_provenance?.estimate_status);
              return pm && (kpi.cost_provenance?.fallback_share_pct ?? 0) > 0 ? (
                <span
                  className={`rounded px-1 py-0.5 text-[10px] ${pm.cls}`}
                  title={tr(
                    '其中 {pct}% 因模型未配置单价，暂按默认费率估算',
                    '{pct}% estimated using default fallback rates (unpriced model)',
                    { pct: kpi.cost_provenance!.fallback_share_pct.toFixed(1) }
                  )}
                >
                  {tr('含默认估价 {pct}%', 'Est. {pct}%', {
                    pct: kpi.cost_provenance!.fallback_share_pct.toFixed(0),
                  })}
                </span>
              ) : null;
            })()}
          </div>
        </div>
      </div>

      {/* Row 2 (MOVED TO TOP!): Hero Usage Visuals — Trend Total Chart + Multi-Dimensional Donut */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className={`rounded-xl border p-4 xl:col-span-2 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-bold tracking-tight">
                {tr('用量与费用趋势（{gran} · {range}）', 'Usage & Cost Trend ({gran} · {range})', {
                  gran: granLabel,
                  range: dateRangeLabel,
                })}
              </h2>
              <p className="text-[11px] text-slate-400">
                {tr(
                  '蓝线为按 API 单价折算价值，紫虚线为实际现金支出',
                  'Blue: API-equivalent value · Dashed purple: cash spend'
                )}
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-1 text-[11px]">
              {([
                ['bar', tr('柱图', 'Bar')],
                ['area', tr('面积', 'Area')],
                ['cumulative', tr('累计曲线', 'Cumulative')],
              ] as const).map(([v, lbl]) => (
                <button
                  key={v}
                  type="button"
                  onClick={() => setChartVisual(v)}
                  className={`rounded-md px-2 py-1 font-medium transition ${
                    chartVisual === v
                      ? 'bg-emerald-600 text-white'
                      : isDark
                      ? 'bg-slate-800 text-slate-300 hover:bg-slate-700'
                      : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                  }`}
                >
                  {lbl}
                </button>
              ))}
              {chartVisual !== 'cumulative' && (
                <>
                  <span className="mx-0.5 text-slate-600">|</span>
                  {([
                    ['agent', tr('助手', 'Agent')],
                    ['model', tr('模型', 'Model')],
                    ['tokens', tr('构成', 'Buckets')],
                    ['overhead', tr('开销', 'Overhead')],
                  ] as const).map(([k, lbl]) => (
                    <button
                      key={k}
                      type="button"
                      onClick={() => setChartDim(k)}
                      className={`rounded-md px-2 py-1 transition ${
                        chartDim === k
                          ? 'bg-indigo-600 text-white'
                          : isDark
                          ? 'bg-slate-800 text-slate-300 hover:bg-slate-700'
                          : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                      }`}
                    >
                      {lbl}
                    </button>
                  ))}
                  <button
                    type="button"
                    onClick={() => setOverlayCost((v) => !v)}
                    className={`rounded-md px-2 py-1 transition ${
                      overlayCost
                        ? 'bg-amber-500/20 text-amber-300 ring-1 ring-amber-500/40'
                        : isDark
                        ? 'bg-slate-800 text-slate-400'
                        : 'bg-slate-100 text-slate-500'
                    }`}
                  >
                    {tr('费用线', 'Cost')}
                  </button>
                </>
              )}
            </div>
          </div>
          <EChartBox option={trendOption} height={285} />
        </div>

        {/* Companion Donut Breakdown */}
        <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <div className="mb-2 flex flex-wrap items-center justify-between gap-1.5">
            <h2 className="text-sm font-bold tracking-tight">{tr('结构占比图', 'Breakdown')}</h2>
            <div className="flex gap-1 text-[11px]">
              {([
                ['agent', tr('助手', 'Agent')],
                ['model', tr('模型', 'Model')],
                ['tokens', tr('Token', 'Tokens')],
                ['overhead', tr('开销', 'Overhead')],
              ] as const).map(([k, lbl]) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => setDonutMode(k)}
                  className={`rounded-md px-2 py-0.5 transition ${
                    donutMode === k
                      ? 'bg-indigo-600 text-white'
                      : isDark
                      ? 'bg-slate-800 text-slate-400 hover:text-slate-200'
                      : 'bg-slate-100 text-slate-600'
                  }`}
                >
                  {lbl}
                </button>
              ))}
            </div>
          </div>
          <EChartBox
            option={donutOption}
            height={285}
            onChartClick={(p) => {
              if (donutMode === 'agent' && p?.data?.rawId) onSelectAgent(p.data.rawId);
              if (donutMode === 'model' && p?.data?.rawId) onSelectModel(p.data.rawId);
            }}
          />
        </div>
      </div>

      {/* Row 3: Agent Live Cards (with inline Sparkline + 5-Bucket Visual Bar + Billing Color) */}
      <div>
        <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <h2 className="text-sm font-semibold tracking-tight">{tr('各助手运行状态', 'Agent Activity')}</h2>
            {(hiddenInactiveCount > 0 || showInactiveAgents) && (
              <button
                type="button"
                onClick={() => setShowInactiveAgents((v) => !v)}
                className={`rounded-full px-2 py-0.5 text-[10px] transition ${
                  isDark ? 'bg-slate-800 text-slate-400 hover:text-slate-200' : 'bg-slate-100 text-slate-600 hover:text-slate-900'
                }`}
              >
                {showInactiveAgents
                  ? tr('收起无用量助手', 'Hide idle')
                  : tr('已收起 {n} 个未启用或无用量的助手 · 展开', '{n} inactive hidden · Show', {
                      n: hiddenInactiveCount,
                    })}
              </button>
            )}
          </div>
          <div className="flex items-center gap-2 text-[11px] text-slate-400">
            <span className="inline-flex items-center gap-1">
              <span className="h-2 w-2 rounded-full bg-amber-400" />
              {tr('API 实付', 'API Cash')}
            </span>
            <span className="inline-flex items-center gap-1">
              <span className="h-2 w-2 rounded-full border border-dashed border-sky-400 bg-sky-400/25" />
              {tr('订阅折算价值', 'Sub Equiv.')}
            </span>
          </div>
        </div>
        <div className={`grid grid-cols-1 gap-3.5 md:grid-cols-2 ${visibleAgents.length >= 5 ? 'xl:grid-cols-5' : 'xl:grid-cols-4'}`}>
          {visibleAgents.map((ag) => {
            const isRun = ag.status === 'running';
            const ct = ag.current_task;
            const tb = ag.token_buckets;
            const tbTot = Math.max(1, ag.period_tokens);
            const agCol = agentColor(ag.agent_id);

            return (
              <div
                key={ag.agent_id}
                onClick={() => onSelectAgent(ag.agent_id)}
                className={`group cursor-pointer rounded-xl border p-4 transition ${
                  isRun
                    ? 'border-emerald-500/60 shadow-lg shadow-emerald-950/20'
                    : isDark
                    ? 'border-slate-800 hover:border-slate-700'
                    : 'border-slate-200 hover:border-slate-300'
                } ${isDark ? 'bg-slate-900/80' : 'bg-white'}`}
              >
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-2">
                    <span
                      className={`h-2.5 w-2.5 rounded-full ${isRun ? 'animate-pulse' : ''}`}
                      style={{
                        backgroundColor: isRun ? '#34d399' : agCol,
                        boxShadow: isRun ? '0 0 8px #34d399' : 'none',
                      }}
                    />
                    <span className="text-base font-bold">
                      {localizeAccountName(ag.display_name, ag.agent_id, lang)}
                    </span>
                    {isRun ? (
                      <span className="rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-medium text-emerald-400">
                        {ag.running_task_count > 1
                          ? tr('{n} 并行', '{n} live', { n: ag.running_task_count })
                          : tr('运行中', 'Running')}
                      </span>
                    ) : (
                      <span className={`rounded px-1.5 py-0.5 text-[10px] ${isDark ? 'bg-slate-800 text-slate-400' : 'bg-slate-100 text-slate-500'}`}>
                        {tr('空闲', 'Idle')}
                      </span>
                    )}
                  </div>
                  <ArrowUpRight className="h-4 w-4 text-slate-500 transition group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:text-indigo-400" />
                </div>

                {/* Inline Mini Sparkline */}
                <div className="mt-2.5">
                  <MiniSparkline values={ag.sparkline || []} color={agCol} />
                </div>

                {/* Current or Latest Task Block */}
                <div
                  className={`mt-2.5 rounded-lg border p-2.5 ${isDark ? 'border-slate-800/90 bg-slate-950/60' : 'border-slate-100 bg-slate-50'}`}
                  onClick={(e) => {
                    if (ct) {
                      e.stopPropagation();
                      onSelectTask(ct.task_id);
                    }
                  }}
                >
                  <div className="flex items-center justify-between text-[11px] text-slate-400">
                    <span>{isRun ? tr('当前执行任务', 'Active Task') : tr('最近任务', 'Latest Task')}</span>
                    <span className="tabular-nums">{ct ? fmtRelativeAgo(ct.last_active_at) : '—'}</span>
                  </div>
                  <div className="mt-1 truncate text-xs font-medium" title={ct?.title}>
                    {ct ? ct.title : tr('暂无活动记录', 'No activity yet')}
                  </div>
                  {ct && (
                    <>
                      <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px]">
                        <span className="inline-flex items-center gap-1 rounded bg-indigo-500/15 px-1.5 py-0.5 font-mono text-[10px] text-indigo-300">
                          <Cpu className="h-3 w-3" />
                          {ct.model}
                        </span>
                        {ct.thinking_effort && (
                          <span className="rounded bg-violet-500/15 px-1.5 py-0.5 text-[10px] text-violet-300">
                            {ct.thinking_effort}
                          </span>
                        )}
                        {ct.sub_agent_name && (
                          <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-300">
                            {ct.sub_agent_name}
                          </span>
                        )}
                      </div>
                      <div className="mt-2 space-y-1 text-[11px] tabular-nums">
                        <div className="flex items-center justify-between">
                          <span className="text-slate-400">
                            {tr('本任务 ', 'Task ')}
                            <strong className={isDark ? 'text-slate-100' : 'text-slate-900'}>{fmtTokens(ct.task_tokens)}</strong>
                          </span>
                          {ct.context_fill_pct !== null && (
                            <span className={ct.context_fill_pct >= 75 ? 'text-amber-400' : 'text-slate-500'}>
                              {tr('上下文 {pct}%', 'Ctx {pct}%', { pct: ct.context_fill_pct })}
                            </span>
                          )}
                        </div>
                        {ct.context_fill_pct !== null && (
                          <div className={`h-1 w-full overflow-hidden rounded-full ${isDark ? 'bg-slate-800' : 'bg-slate-200'}`}>
                            <div
                              className={`h-full rounded-full ${ct.context_fill_pct >= 75 ? 'bg-amber-500' : 'bg-cyan-500'}`}
                              style={{ width: `${Math.min(100, Math.max(2, ct.context_fill_pct))}%` }}
                            />
                          </div>
                        )}
                      </div>
                    </>
                  )}
                </div>

                {/* 5-bucket bar for this Agent */}
                {tb && ag.period_tokens > 0 && (
                  <div
                    className="mt-2.5 flex h-1.5 w-full overflow-hidden rounded-full bg-slate-800/80"
                    title={tr(
                      '缓存读 {cr} · 新输入 {in} · 输出 {out}',
                      'Cache {cr} · Input {in} · Output {out}',
                      {
                        cr: fmtTokens(tb.cache_read),
                        in: fmtTokens(tb.input_uncached),
                        out: fmtTokens(tb.output_total),
                      }
                    )}
                  >
                    <div className="bg-emerald-500" style={{ width: `${(tb.cache_read / tbTot) * 100}%` }} />
                    <div className="bg-indigo-500" style={{ width: `${(tb.input_uncached / tbTot) * 100}%` }} />
                    <div className="bg-amber-500" style={{ width: `${(tb.cache_write / tbTot) * 100}%` }} />
                    <div className="bg-cyan-400" style={{ width: `${(tb.output_total / tbTot) * 100}%` }} />
                  </div>
                )}

                {ag.model_pools && ag.model_pools.length > 0 && (
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {ag.model_pools.map((mp) => {
                      const isThirdParty = mp.pool === 'Claude' || mp.pool.includes('Claude') || mp.pool.includes('第三方');
                      const poolLabel = localizeAccountName(mp.pool, undefined, lang);
                      return (
                        <span
                          key={mp.pool}
                          className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] tabular-nums ${
                            isThirdParty
                              ? 'bg-[#d97757]/20 text-[#f0a58a]'
                              : isDark
                              ? 'bg-indigo-500/15 text-indigo-300'
                              : 'bg-indigo-50 text-indigo-700'
                          }`}
                          title={tr(
                            '{pool} 模型池：{reqs} 次请求 · 等效 {cost}',
                            '{pool} pool: {reqs} reqs · equiv. {cost}',
                            {
                              pool: poolLabel,
                              reqs: mp.requests,
                              cost: fmtCost(mp.cost_usd, currency, fx),
                            }
                          )}
                        >
                          <span
                            className="h-1.5 w-1.5 rounded-full"
                            style={{ backgroundColor: isThirdParty ? '#d97757' : '#6366f1' }}
                          />
                          {poolLabel} {fmtTokens(mp.tokens)} ({mp.share_pct}%)
                        </span>
                      );
                    })}
                  </div>
                )}

                {ag.sub_roles.length > 0 && (
                  <div className="mt-2 flex flex-wrap gap-1">
                    {ag.sub_roles.slice(0, 4).map((r) => (
                      <span
                        key={r.name}
                        className={`rounded px-1.5 py-0.5 text-[10px] tabular-nums ${
                          isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-100 text-slate-700'
                        }`}
                      >
                        {r.name} {fmtTokens(r.tokens)}
                      </span>
                    ))}
                  </div>
                )}

                <div className={`mt-3 grid grid-cols-2 gap-2 border-t pt-2.5 text-xs tabular-nums ${isDark ? 'border-slate-800/80' : 'border-slate-100'}`}>
                  <div>
                    <div className="text-[10px] text-slate-500">{tr('今日累计', 'Today')}</div>
                    <div className="font-semibold">{fmtTokens(ag.today_tokens)}</div>
                  </div>
                  <div className="text-right">
                    <div className="text-[10px] text-slate-500">
                      {tr('所选周期 · 命中 {pct}%', 'Period · {pct}% hit', { pct: ag.cache_hit_rate })}
                    </div>
                    <div className="font-semibold">
                      <span>{fmtTokens(ag.period_tokens)}</span>
                      {' · '}
                      {ag.billing_type === 'api' ? (
                        <span className="text-amber-400" title={tr('按量 API 实际现金支出', 'API cash spend')}>
                          {fmtCost(ag.period_api_cost_usd ?? ag.period_cost_usd, currency, fx)}
                        </span>
                      ) : ag.billing_type === 'mixed' ? (
                        <span title={tr('橙=API实付 / 蓝=订阅等效', 'Amber: API cash · Blue: Sub equiv.')}>
                          <span className="text-amber-400">{fmtCost(ag.period_api_cost_usd ?? 0, currency, fx)}</span>
                          <span className="text-slate-500">+</span>
                          <span className="text-sky-400">{fmtCost(ag.period_sub_equiv_usd ?? 0, currency, fx)}</span>
                        </span>
                      ) : (
                        <span
                          className="text-sky-400"
                          title={tr(
                            '订阅包内等效 API 价值（非额外现金支出）',
                            'Subscription API-equivalent value (non-cash)'
                          )}
                        >
                          ~{fmtCost(ag.period_sub_equiv_usd ?? ag.period_cost_usd, currency, fx)}
                        </span>
                      )}
                    </div>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* Row 4: Strengthened Diagnostics Summary Strip (click to open full Diagnostics tab or affected task) */}
      {diag && (
        <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <HeartPulse className="h-4 w-4 text-rose-400" />
              <h2 className="text-sm font-bold tracking-tight">{tr('用量体检', 'Usage Health')}</h2>
              <span className={`rounded-md px-2 py-0.5 text-xs font-bold tabular-nums ${isDark ? 'bg-slate-800' : 'bg-slate-100'} ${scoreColor}`}>
                {tr('{s} 分 · {g} 级', '{s} pts · Grade {g}', { s: diag.health_score, g: diag.grade })}
              </span>
              {diag.summary.critical_count > 0 && (
                <span className="rounded bg-rose-500/20 px-1.5 py-0.5 text-[11px] font-medium text-rose-400">
                  {tr('{n} 项高危', '{n} critical', { n: diag.summary.critical_count })}
                </span>
              )}
              {diag.summary.warning_count > 0 && (
                <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[11px] font-medium text-amber-300">
                  {tr('{n} 项警告', '{n} warnings', { n: diag.summary.warning_count })}
                </span>
              )}
              {diag.summary.potential_savings_usd > 0 && (
                <span className="text-xs text-emerald-400 tabular-nums">
                  {tr('预计可节省 {amt}', 'Est. savings {amt}', {
                    amt: fmtCost(diag.summary.potential_savings_usd, currency, fx),
                  })}
                </span>
              )}
            </div>
            <button
              type="button"
              onClick={onOpenDiagnostics}
              className="rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500"
            >
              {tr('查看全部诊断 →', 'Full Diagnostics →')}
            </button>
          </div>

          <div className="grid grid-cols-1 gap-3 lg:grid-cols-4">
            {/* 4-Dimension Mini Score Bars */}
            <div className={`space-y-2 rounded-lg border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-100 bg-slate-50'}`}>
              {diag.radar_scores.map((r) => (
                <div key={r.name} className="space-y-1 text-xs">
                  <div className="flex justify-between tabular-nums">
                    <span className="text-slate-400">{localizeDiagnosticDimension(r.name, lang)}</span>
                    <span className={`font-semibold ${r.score >= 85 ? 'text-emerald-400' : r.score >= 70 ? 'text-amber-400' : 'text-rose-400'}`}>
                      {r.score}
                    </span>
                  </div>
                  <div className={`h-1.5 w-full overflow-hidden rounded-full ${isDark ? 'bg-slate-800' : 'bg-slate-200'}`}>
                    <div
                      className={`h-full rounded-full ${r.score >= 85 ? 'bg-emerald-500' : r.score >= 70 ? 'bg-amber-500' : 'bg-rose-500'}`}
                      style={{ width: `${r.score}%` }}
                    />
                  </div>
                </div>
              ))}
            </div>

            {/* Top 3 Findings Cards */}
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3 lg:col-span-3">
              {diag.top_findings.slice(0, 3).map((f) => {
                const lf = localizeDiagnosticFinding(f, lang);
                const badgeCls =
                  lf.severity === 'critical'
                    ? 'border-rose-500/40 bg-rose-500/10'
                    : lf.severity === 'warning'
                    ? 'border-amber-500/40 bg-amber-500/10'
                    : lf.severity === 'good'
                    ? 'border-emerald-500/30 bg-emerald-500/10'
                    : 'border-slate-700 bg-slate-800/40';
                const topTask = lf.affected_items.find((a) => a.task_id);
                return (
                  <div
                    key={lf.id}
                    onClick={() => (topTask ? onSelectTask(topTask.task_id) : onOpenDiagnostics())}
                    className={`flex cursor-pointer flex-col justify-between rounded-lg border p-3 transition hover:brightness-110 ${badgeCls}`}
                  >
                    <div>
                      <div className="flex items-center justify-between gap-1 text-[11px]">
                        <span className="font-semibold">{lf.title}</span>
                        <span className="shrink-0 font-mono text-[10px] opacity-80">{lf.metric_value}</span>
                      </div>
                      <p className={`mt-1.5 text-xs leading-relaxed ${isDark ? 'text-slate-300' : 'text-slate-700'}`}>
                        {lf.headline}
                      </p>
                    </div>
                    <div className="mt-2 flex items-center justify-between text-[11px] opacity-85">
                      <span>
                        {lf.potential_savings_usd > 0
                          ? tr('可省 {amt}', 'Save {amt}', {
                              amt: fmtCost(lf.potential_savings_usd, currency, fx),
                            })
                          : lf.benchmark}
                      </span>
                      <span className="text-indigo-400">
                        {topTask ? tr('查看任务 →', 'Open task →') : tr('查看建议 →', 'Details →')}
                      </span>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      )}

      {/* Row 5: Accounts & Remaining Quotas */}
      <div>
        <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Gauge className="h-4 w-4 text-emerald-400" />
            <h2 className="text-sm font-semibold tracking-tight">{tr('平台账户与剩余额度', 'Accounts & Remaining Quotas')}</h2>
          </div>
          <span className="text-xs text-slate-400">
            {tr(
              '独立展示各账户与套餐余量、关联助手及重置倒计时',
              'Live headroom, linked agents, and reset timers per account'
            )}
          </span>
        </div>
        <SortableQuotaGrid
          accounts={data.quotas}
          isDark={isDark}
          onCalibrate={onCalibrateQuota}
          className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4"
        />
      </div>

      {/* Row 6: Activity Heatmap + Top Models Horizontal Bars */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className="xl:col-span-2">
          <HeatmapGrid
            days={data.heatmap}
            currency={currency}
            fx={fx}
            spanDays={heatmapDays}
            onSpanChange={onHeatmapDaysChange}
            onSelectDate={onSelectDate}
            isDark={isDark}
          />
        </div>

        <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
          <div className="mb-3 flex items-center justify-between">
            <h3 className="text-sm font-semibold">{tr('模型消耗排行', 'Top Models')}</h3>
            <span className="text-xs text-slate-400">{tr('点击查看', 'Click to inspect')}</span>
          </div>
          <div className="space-y-2.5">
            {data.top_models.length === 0 ? (
              <div className="py-12 text-center text-xs text-slate-500">
                {tr('所选时段暂无调用', 'No requests in range')}
              </div>
            ) : (
              data.top_models.slice(0, 7).map((m) => {
                const maxTok = data.top_models[0]?.total_tokens || 1;
                const w = Math.max(4, Math.round((m.total_tokens / maxTok) * 100));
                return (
                  <button
                    key={m.model}
                    type="button"
                    onClick={() => onSelectModel(m.model)}
                    className={`block w-full rounded-lg p-1.5 text-left transition ${
                      isDark ? 'hover:bg-slate-800/80' : 'hover:bg-slate-50'
                    }`}
                  >
                    <div className="flex items-center justify-between text-xs tabular-nums">
                      <span className="truncate font-mono font-medium">{m.model}</span>
                      <span className="ml-2 shrink-0 font-semibold">{fmtTokens(m.total_tokens)}</span>
                    </div>
                    <div className={`mt-1 h-1.5 w-full overflow-hidden rounded-full ${isDark ? 'bg-slate-800' : 'bg-slate-200'}`}>
                      <div className="h-full rounded-full bg-indigo-500" style={{ width: `${w}%` }} />
                    </div>
                    <div className="mt-1 flex justify-between text-[10px] text-slate-500 tabular-nums">
                      <span>
                        {tr('{t} 任务 · {r} 请求 · 命中 {c}%', '{t} tasks · {r} reqs · {c}% hit', {
                          t: m.tasks,
                          r: m.requests,
                          c: m.cache_hit_rate,
                        })}
                      </span>
                      <span className="text-amber-400">{fmtCost(m.cost_usd, currency, fx)}</span>
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
