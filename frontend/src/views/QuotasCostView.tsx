import React, { useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, ArchiveRestore, Check, Download, Edit3, ExternalLink, Radar, RefreshCw, Save, Scale, Trash2, X } from 'lucide-react';
import { apiDelete, apiGet, apiPost, buildApiUrl, isAbortError } from '../api';
import { fmtCost, fmtDateTime, fmtNativeMoney, fmtTokens } from '../format';
import { useI18n } from '../i18n';
import {
  localizeAccountName,
  localizeBackendError,
  localizeProjectName,
  localizeQuotaNote,
  localizeRenewalTitle,
  localizeSkydiveNote,
} from '../i18n/backendText';
import {
  CostAnalysis,
  HistoricalBackfillSummary,
  QuotaAccount,
  SkydiveObservationSummary,
  SubscriptionRoiItem,
  UnpricedModelItem,
} from '../types';
import { ChartOption, EChartBox } from '../components/EChartBox';
import { SortableQuotaGrid } from '../components/SortableQuotaGrid';

interface Props {
  startDate: string;
  endDate: string;
  refreshSeq: number;
  currency: 'CNY' | 'USD';
  isDark: boolean;
  onCalibrateQuota: (acct: QuotaAccount) => void;
  onPricingSaved: () => void;
  onOpenCostBreakdown?: (tab?: 'api' | 'credit' | 'subscription') => void;
}

interface QuotasCostPayload {
  exchange_rate_cny_per_usd: number;
  exchange_rate_aud_per_usd?: number;
  daily_granularity?: 'daily' | 'weekly';
  quotas: QuotaAccount[];
  cost_analysis: CostAnalysis;
  daily_costs: {
    date: string;
    fixed_sub_cost_usd: number;
    api_cost_usd: number;
    cash_cost_usd: number;
    subscription_equiv_usd: number;
    all_api_equiv_usd: number;
    cache_savings_usd: number;
    total_tokens: number;
  }[];
  account_cost_breakdown: {
    account_id: string;
    display_name: string;
    console_url?: string | null;
    is_subscription?: boolean;
    total_tokens: number;
    cost_usd: number;
    api_cost_usd?: number;
    sub_shadow_usd?: number;
    fixed_sub_usd?: number;
    cache_savings_usd: number;
    requests: number;
  }[];
  unpriced_models?: UnpricedModelItem[];
  historical_backfill?: HistoricalBackfillSummary;
  skydive_observation?: SkydiveObservationSummary;
  codex_state_backfill_enabled?: boolean;
  pricing_config: { exchange_rate_cny_per_usd?: number; models?: Record<string, any>; canonical_aliases?: Record<string, string> };
}

interface EditablePlan {
  account_id: string;
  monthly_fee: string;
  fee_currency: 'USD' | 'CNY' | 'AUD';
  fee_configured: boolean;
  has_total_net: boolean;
  active_from: string;
  active_to: string;
  subscription_status: string;
  billing_note: string;
}

function verdictBadge(
  verdict: SubscriptionRoiItem['verdict'],
  tr: (zh: string, en: string) => string
) {
  if (verdict === 'worth_it') {
    return (
      <span className="rounded bg-emerald-500/20 px-2 py-0.5 text-[10px] font-semibold text-emerald-400">
        {tr('超值续费', 'Great Value')}
      </span>
    );
  }
  if (verdict === 'break_even') {
    return (
      <span className="rounded bg-amber-500/20 px-2 py-0.5 text-[10px] font-semibold text-amber-300">
        {tr('基本持平', 'Break Even')}
      </span>
    );
  }
  if (verdict === 'overpaying') {
    return (
      <span className="rounded bg-rose-500/20 px-2 py-0.5 text-[10px] font-semibold text-rose-400">
        {tr('不划算·建议改API', 'Consider API')}
      </span>
    );
  }
  if (verdict === 'unconfigured') {
    return (
      <span className="rounded border border-dashed border-violet-500/60 px-2 py-0.5 text-[10px] font-semibold text-violet-300">
        {tr('待填月费', 'Fee Unset')}
      </span>
    );
  }
  return (
    <span className="rounded bg-slate-500/20 px-2 py-0.5 text-[10px] text-slate-400">
      {tr('当期未启用', 'Inactive')}
    </span>
  );
}

export const QuotasCostView: React.FC<Props> = ({
  startDate,
  endDate,
  refreshSeq,
  currency,
  isDark,
  onCalibrateQuota,
  onPricingSaved,
  onOpenCostBreakdown,
}) => {
  const { lang, isEn, tr } = useI18n();
  const [data, setData] = useState<QuotasCostPayload | null>(null);
  const [err, setErr] = useState('');
  const [retryTick, setRetryTick] = useState(0);
  const [showPricing, setShowPricing] = useState(false);
  const [pricingText, setPricingText] = useState('');
  const [fxInput, setFxInput] = useState('7.25');
  const [saveMsg, setSaveMsg] = useState('');

  const [editingPlans, setEditingPlans] = useState(false);
  const [planDrafts, setPlanDrafts] = useState<Record<string, EditablePlan>>({});
  const [planSaveMsg, setPlanSaveMsg] = useState('');

  const [backfillBusy, setBackfillBusy] = useState(false);
  const [backfillMsg, setBackfillMsg] = useState('');
  const [backfillPreview, setBackfillPreview] = useState<HistoricalBackfillSummary | null>(null);
  const [showBackfillRows, setShowBackfillRows] = useState(false);
  const [skydiveBusy, setSkydiveBusy] = useState(false);
  const [skydiveMsg, setSkydiveMsg] = useState('');
  const [showSkydiveTasks, setShowSkydiveTasks] = useState(false);

  const handleSyncSkydive = async () => {
    setSkydiveBusy(true);
    setSkydiveMsg('');
    try {
      const res = await apiPost<{ ok: boolean; stats?: { written_windows?: number; written_tasks?: number } }>(
        'api/v1/backfills/skydive/sync',
        {}
      );
      setSkydiveMsg(
        tr(
          '已刷新 Skydive 只读观察：{w} 个活跃窗口 / {t} 条任务',
          'Synced read-only Skydive observation: {w} burst windows / {t} tasks',
          { w: res.stats?.written_windows || 0, t: res.stats?.written_tasks || 0 }
        )
      );
      setRetryTick((n) => n + 1);
    } catch (ex: any) {
      setSkydiveMsg(
        tr('同步失败：{msg}', 'Sync failed: {msg}', {
          msg: localizeBackendError(ex?.message || String(ex), lang),
        })
      );
    } finally {
      setSkydiveBusy(false);
    }
  };

  const handlePreviewBackfill = async () => {
    setBackfillBusy(true);
    setBackfillMsg('');
    try {
      const res = await apiGet<HistoricalBackfillSummary>('api/v1/backfills/codex', { preview: true, limit: 80 });
      setBackfillPreview(res);
      setShowBackfillRows(true);
    } catch (ex: any) {
      setBackfillMsg(
        tr('预览失败：{msg}', 'Preview failed: {msg}', {
          msg: localizeBackendError(ex?.message || String(ex), lang),
        })
      );
    } finally {
      setBackfillBusy(false);
    }
  };

  const handleApplyBackfill = async () => {
    setBackfillBusy(true);
    setBackfillMsg('');
    try {
      const res = await apiPost<{ ok: boolean; stats: { written: number; effective_tokens: number } }>(
        'api/v1/backfills/codex',
        { apply: true }
      );
      setBackfillMsg(
        tr(
          '已写入独立回补台账 {n} 个历史线程（净增量 {tok}）',
          'Backfilled {n} historical threads ({tok} net)',
          { n: res.stats?.written || 0, tok: fmtTokens(res.stats?.effective_tokens || 0) }
        )
      );
      setBackfillPreview(null);
      setRetryTick((n) => n + 1);
      onPricingSaved();
    } catch (ex: any) {
      setBackfillMsg(
        tr('回补失败：{msg}', 'Backfill failed: {msg}', {
          msg: localizeBackendError(ex?.message || String(ex), lang),
        })
      );
    } finally {
      setBackfillBusy(false);
    }
  };

  const handleClearBackfill = async () => {
    setBackfillBusy(true);
    setBackfillMsg('');
    try {
      const res = await apiDelete<{ ok: boolean; deleted: number }>('api/v1/backfills/codex');
      setBackfillMsg(
        tr('已清空 {n} 条独立回补记录', 'Cleared {n} backfill records', {
          n: res.deleted || 0,
        })
      );
      setBackfillPreview(null);
      setShowBackfillRows(false);
      setRetryTick((n) => n + 1);
      onPricingSaved();
    } catch (ex: any) {
      setBackfillMsg(
        tr('清空失败：{msg}', 'Clear failed: {msg}', {
          msg: localizeBackendError(ex?.message || String(ex), lang),
        })
      );
    } finally {
      setBackfillBusy(false);
    }
  };

  const editingPlansRef = useRef(editingPlans);
  editingPlansRef.current = editingPlans;
  const showPricingRef = useRef(showPricing);
  showPricingRef.current = showPricing;

  const buildDraftsFromSubs = (subs: SubscriptionRoiItem[]): Record<string, EditablePlan> => {
    const drafts: Record<string, EditablePlan> = {};
    for (const s of subs) {
      const hasTotalNet = Boolean(
        Array.isArray(s.billing_periods) &&
          s.billing_periods.some((bp) => bp && bp.total_net !== undefined && bp.total_net !== null && Number(bp.total_net) > 0)
      );
      drafts[s.account_id] = {
        account_id: s.account_id,
        monthly_fee: String(s.monthly_fee ?? 0),
        fee_currency: (['USD', 'CNY', 'AUD'].includes(s.fee_currency) ? s.fee_currency : 'USD') as 'USD' | 'CNY' | 'AUD',
        fee_configured: s.fee_configured,
        has_total_net: hasTotalNet,
        active_from: s.active_from || '',
        active_to: s.active_to || '',
        subscription_status: s.subscription_status || 'active',
        billing_note: s.billing_note || '',
      };
    }
    return drafts;
  };

  const openPlanEditor = () => {
    if (data?.cost_analysis?.subscriptions) {
      setPlanDrafts(buildDraftsFromSubs(data.cost_analysis.subscriptions));
    }
    setEditingPlans(true);
  };

  const cancelPlanEditor = () => {
    if (data?.cost_analysis?.subscriptions) {
      setPlanDrafts(buildDraftsFromSubs(data.cost_analysis.subscriptions));
    }
    setEditingPlans(false);
  };

  const togglePricingEditor = () => {
    setShowPricing((prev) => {
      const next = !prev;
      if (next && data) {
        setFxInput(String(data.exchange_rate_cny_per_usd || 7.25));
        setPricingText(JSON.stringify(data.pricing_config?.models || {}, null, 2));
      }
      return next;
    });
  };

  useEffect(() => {
    const ac = new AbortController();
    apiGet<QuotasCostPayload>(
      'api/v1/quotas',
      { start_date: startDate, end_date: endDate },
      { signal: ac.signal }
    )
      .then((res) => {
        setData(res);
        setErr('');
        // Isolate edit drafts: never overwrite active user edits on live SSE refreshes
        if (!showPricingRef.current) {
          setFxInput(String(res.exchange_rate_cny_per_usd || 7.25));
          setPricingText(JSON.stringify(res.pricing_config?.models || {}, null, 2));
        }
        if (!editingPlansRef.current) {
          setPlanDrafts(buildDraftsFromSubs(res.cost_analysis?.subscriptions || []));
        }
      })
      .catch((ex) => {
        if (!isAbortError(ex)) {
          setErr(localizeBackendError(ex?.message, lang) || tr('加载额度与成本数据失败', 'Failed to load quotas & costs'));
        }
      });
    return () => {
      ac.abort();
    };
  }, [startDate, endDate, refreshSeq, retryTick, lang, tr]);

  const fx = data?.exchange_rate_cny_per_usd || 7.25;
  const ca = data?.cost_analysis;

  const costOption = useMemo<ChartOption | null>(() => {
    if (!data) return null;
    const mul = currency === 'CNY' ? fx : 1;
    const sym = currency === 'CNY' ? '¥' : '$';
    return {
      backgroundColor: 'transparent',
      tooltip: {
        trigger: 'axis' as const,
        axisPointer: { type: 'shadow' as const },
        backgroundColor: isDark ? '#0f172a' : '#ffffff',
        borderColor: isDark ? '#334155' : '#e2e8f0',
        textStyle: { color: isDark ? '#e2e8f0' : '#0f172a', fontSize: 12 },
      },
      legend: { top: 0, type: 'scroll' as const, textStyle: { color: isDark ? '#94a3b8' : '#475569', fontSize: 11 } },
      grid: { left: 52, right: 16, top: 36, bottom: 26 },
      xAxis: {
        type: 'category' as const,
        data: data.daily_costs.map((d) => d.date),
        axisLabel: { color: '#64748b', fontSize: 10 },
      },
      yAxis: {
        type: 'value' as const,
        axisLabel: { color: '#64748b', fontSize: 10, formatter: (v: number) => `${sym}${v.toFixed(1)}` },
        splitLine: { lineStyle: { color: isDark ? '#1e293b' : '#f1f5f9' } },
      },
      series: [
        {
          name: tr('等效 API 价值', 'API Equiv. Value'),
          type: 'line',
          smooth: 0.25,
          showSymbol: false,
          lineStyle: { width: 2.5, color: '#38bdf8' },
          itemStyle: { color: '#38bdf8' },
          data: data.daily_costs.map((d) => Number((d.all_api_equiv_usd * mul).toFixed(2))),
        },
        {
          name: tr('包月订阅分摊(实付)', 'Subscription (Cash)'),
          type: 'bar',
          stack: 'cash',
          barMaxWidth: 20,
          itemStyle: { color: '#8b5cf6' },
          data: data.daily_costs.map((d) => Number((d.fixed_sub_cost_usd * mul).toFixed(2))),
        },
        {
          name: tr('按量 API 支出(实付)', 'API Pay-Go (Cash)'),
          type: 'bar',
          stack: 'cash',
          barMaxWidth: 20,
          itemStyle: { color: '#f59e0b' },
          data: data.daily_costs.map((d) => Number((d.api_cost_usd * mul).toFixed(2))),
        },
        {
          name: tr('缓存节省金额', 'Cache Savings'),
          type: 'line',
          smooth: 0.25,
          showSymbol: false,
          lineStyle: { width: 1.5, type: 'dotted', color: '#10b981' },
          itemStyle: { color: '#10b981' },
          data: data.daily_costs.map((d) => Number((d.cache_savings_usd * mul).toFixed(2))),
        },
      ],
    };
  }, [data, currency, fx, isDark, lang, tr]);

  const handleSavePricing = async () => {
    setSaveMsg('');
    try {
      const parsed = JSON.parse(pricingText);
      const res = await apiPost<{ recomputed_events: number }>('api/v1/pricing', {
        exchange_rate_cny_per_usd: Number(fxInput) || 7.25,
        models: parsed,
      });
      setSaveMsg(
        tr('已保存并重算 {n} 条历史记录费用', 'Saved & recomputed {n} records', {
          n: res.recomputed_events,
        })
      );
      onPricingSaved();
    } catch (ex: any) {
      setSaveMsg(
        tr('保存失败：{msg}', 'Save failed: {msg}', {
          msg: localizeBackendError(ex?.message, lang) || tr('JSON 格式错误', 'Invalid JSON'),
        })
      );
    }
  };

  const handleSavePlans = async () => {
    setPlanSaveMsg('');
    try {
      const origSubs = data?.cost_analysis?.subscriptions || [];
      const origDrafts = buildDraftsFromSubs(origSubs);
      const changedDrafts = Object.values(planDrafts).filter((p) => {
        const o = origDrafts[p.account_id];
        if (!o) return true;
        return (
          p.monthly_fee !== o.monthly_fee ||
          p.fee_currency !== o.fee_currency ||
          p.active_from.trim() !== o.active_from.trim() ||
          p.active_to.trim() !== o.active_to.trim() ||
          p.subscription_status !== o.subscription_status ||
          p.billing_note !== o.billing_note
        );
      });
      if (changedDrafts.length === 0) {
        setEditingPlans(false);
        return;
      }
      const plans = changedDrafts.map((p) => {
        const feeVal = Math.max(0, Number(p.monthly_fee) || 0);
        return {
          account_id: p.account_id,
          monthly_fee: feeVal,
          fee_currency: p.fee_currency,
          fee_configured: feeVal > 0 || (p.has_total_net && p.fee_configured),
          active_from: p.active_from.trim() || null,
          active_to: p.active_to.trim() || null,
          subscription_status: p.subscription_status,
          billing_note: p.billing_note,
        };
      });
      await apiPost('api/v1/accounts/subscriptions', { plans });
      setEditingPlans(false);
      setPlanSaveMsg(tr('订阅月费与周期已保存并即时重算', 'Plans saved & recomputed'));
      onPricingSaved();
      window.setTimeout(() => setPlanSaveMsg(''), 4000);
    } catch (ex: any) {
      setPlanSaveMsg(
        tr('保存失败：{msg}', 'Save failed: {msg}', {
          msg: localizeBackendError(ex?.message, lang) || tr('请求异常', 'Request failed'),
        })
      );
    }
  };

  if (!data || !ca) {
    return err ? (
      <div className="my-8 rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-center text-xs text-rose-300">
        <div>{err}</div>
        <button
          type="button"
          onClick={() => setRetryTick((n) => n + 1)}
          className="mt-2 rounded-lg bg-rose-500/20 px-3 py-1 font-medium text-rose-200 hover:bg-rose-500/30"
        >
          {tr('重试加载', 'Retry')}
        </button>
      </div>
    ) : (
      <div className="py-16 text-center text-sm text-slate-400">
        {tr('加载额度与成本中...', 'Loading quotas & costs...')}
      </div>
    );
  }

  const netPositive = ca.subscription_net_savings_usd >= 0;

  return (
    <div className="space-y-5">
      {err && (
        <div className="flex items-center justify-between gap-2 rounded-xl border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
          <span>
            {tr('刷新失败（当前展示上次已同步的数据）：{err}', 'Refresh failed (showing cached data): {err}', {
              err,
            })}
          </span>
          <button
            type="button"
            onClick={() => setRetryTick((n) => n + 1)}
            className="shrink-0 rounded bg-rose-500/20 px-2 py-0.5 text-rose-200 hover:bg-rose-500/30"
          >
            {tr('重试', 'Retry')}
          </button>
        </div>
      )}
      {(data.unpriced_models?.length || 0) > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-200">
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 shrink-0 text-amber-400" />
            <span>
              <strong>{tr('模型未配置单价提醒：', 'Unpriced models: ')}</strong>
              {tr(
                '以下高用量模型暂未设置单价，当前按默认费率估算（输入 $1 / 缓存 $0.1 / 输出 $4，每百万 Token）：',
                'Using fallback rates ($1 in / $0.1 cache / $4 out per 1M tokens) for: '
              )}
              <span className="ml-1 font-mono text-[11px] text-amber-300">
                {(data.unpriced_models || [])
                  .map((m) => `${m.model}(${fmtTokens(m.total_tokens)})`)
                  .join(isEn ? ', ' : '、')}
              </span>
            </span>
          </div>
          <button
            type="button"
            onClick={() => {
              if (!showPricing) togglePricingEditor();
            }}
            className="shrink-0 rounded-lg bg-amber-500/20 px-2.5 py-1 font-medium text-amber-300 hover:bg-amber-500/30"
          >
            {tr('配置模型单价', 'Edit Pricing')}
          </button>
        </div>
      )}

      {/* Section 1: Subscription vs API Cost Comparison */}
      <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Scale className="h-4 w-4 text-violet-400" />
            <div>
              <h2 className="text-sm font-bold tracking-tight">
                {tr('订阅与 API 成本对比', 'Subscription vs. API Cost')}
              </h2>
              <p className="text-[11px] text-slate-400">
                {tr(
                  '对照实际现金支出（订阅月费 + 按量 API）与全部按 API 单价折算的等效价值',
                  'Compare cash spend (subscriptions + API) against API-equivalent value'
                )}
              </p>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <button
              type="button"
              onClick={() => (editingPlans ? cancelPlanEditor() : openPlanEditor())}
              className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 transition ${
                editingPlans
                  ? 'border-violet-500 bg-violet-600 text-white'
                  : isDark
                  ? 'border-slate-700 bg-slate-950 text-slate-200 hover:bg-slate-800'
                  : 'border-slate-300 bg-white hover:bg-slate-50'
              }`}
            >
              <Edit3 className="h-3.5 w-3.5" />
              {editingPlans ? tr('取消编辑', 'Cancel Edit') : tr('设置月费与起止日期', 'Edit Plans & Dates')}
            </button>
            <button
              type="button"
              onClick={togglePricingEditor}
              className={`rounded-lg border px-2.5 py-1.5 ${isDark ? 'border-slate-700 bg-slate-950 hover:bg-slate-800' : 'border-slate-300 bg-white hover:bg-slate-50'}`}
            >
              {showPricing ? tr('收起单价表', 'Hide Pricing') : tr('编辑模型单价', 'Edit Pricing')}
            </button>
            <a
              href={buildApiUrl('api/v1/export/csv', { start_date: startDate, end_date: endDate })}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 font-medium text-white hover:bg-indigo-500"
            >
              <Download className="h-3.5 w-3.5" />
              {tr('导出 CSV', 'Export CSV')}
            </a>
          </div>
        </div>

        {/* 4 Decision KPI Cards (Equivalent API Value First!) */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <div className={`rounded-lg border p-3 ${isDark ? 'border-sky-500/35 bg-slate-950/60' : 'border-sky-200 bg-sky-50/40'}`}>
            <div className="text-[11px] text-slate-400">{tr('等效 API 总价值', 'API Equiv. Value')}</div>
            <div className="mt-1 text-2xl font-bold tabular-nums text-sky-400">
              {fmtCost(ca.all_api_equiv_usd, currency, fx)}
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px] tabular-nums">
              <button
                type="button"
                onClick={() => onOpenCostBreakdown?.('subscription')}
                className="text-sky-300 hover:underline"
                title={tr('查看订阅包内等效明细', 'View subscription equiv. breakdown')}
              >
                {tr('订阅包内 {amt}', 'Sub {amt}', {
                  amt: fmtCost(ca.direct_subscription_shadow_usd ?? ca.subscription_shadow_usd, currency, fx),
                })}
              </button>
              {(ca.api_credit_covered_usd || 0) > 0 && (
                <button
                  type="button"
                  onClick={() => onOpenCostBreakdown?.('credit')}
                  className="rounded bg-teal-500/15 px-1.5 py-0.5 font-medium text-teal-300 hover:bg-teal-500/25"
                >
                  {tr('赠金 {amt}', 'Credit {amt}', {
                    amt: fmtCost(ca.api_credit_covered_usd || 0, currency, fx),
                  })}
                </button>
              )}
              <button
                type="button"
                onClick={() => onOpenCostBreakdown?.('api')}
                className="rounded bg-amber-500/15 px-1.5 py-0.5 font-medium text-amber-400 hover:bg-amber-500/25"
              >
                {tr('按量 API {amt}', 'API {amt}', { amt: fmtCost(ca.api_actual_usd, currency, fx) })}
              </button>
            </div>
            <div className="mt-1 text-[10px] text-slate-500">
              {tr(
                '订阅与赠金承担 {tok}（占总用量 {pct}%）',
                'Subs & credits cover {tok} ({pct}% of total)',
                {
                  tok: fmtTokens(ca.workload_structure.sub_tokens + (ca.workload_structure.credit_tokens || 0)),
                  pct: ca.workload_structure.sub_token_pct,
                }
              )}
            </div>
          </div>

          <div className={`rounded-lg border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
            <div className="text-[11px] text-slate-400">{tr('实际现金支出', 'Cash Spend')}</div>
            <div className="mt-1 text-2xl font-bold tabular-nums text-violet-300">
              {fmtCost(ca.total_cash_usd, currency, fx)}
            </div>
            <div className="mt-2 flex h-1.5 w-full overflow-hidden rounded-full bg-slate-800">
              <div className="bg-violet-500" style={{ width: `${ca.cash_structure.fixed_pct}%` }} />
              <div className="bg-amber-500" style={{ width: `${ca.cash_structure.api_pct}%` }} />
            </div>
            <div className="mt-1.5 flex flex-wrap items-center justify-between gap-1 text-[11px] tabular-nums">
              <button
                type="button"
                onClick={() => onOpenCostBreakdown?.('subscription')}
                className="text-violet-300 hover:underline"
                title={tr('查看订阅分摊与包内明细', 'View subscription allocation')}
              >
                {tr('订阅 {amt} ({pct}%)', 'Sub {amt} ({pct}%)', {
                  amt: fmtCost(ca.fixed_subscription_usd, currency, fx),
                  pct: ca.cash_structure.fixed_pct,
                })}
              </button>
              <button
                type="button"
                onClick={() => onOpenCostBreakdown?.('api')}
                className="rounded bg-amber-500/15 px-1.5 py-0.5 font-medium text-amber-400 transition hover:bg-amber-500/25"
                title={tr('查看按量 API 现金支出明细', 'View API cash spend details')}
              >
                {tr('按量 API {amt} ({pct}%) · 明细', 'API {amt} ({pct}%) · Details', {
                  amt: fmtCost(ca.api_actual_usd, currency, fx),
                  pct: ca.cash_structure.api_pct,
                })}
              </button>
            </div>
          </div>

          <div className={`rounded-lg border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
            <div className="text-[11px] text-slate-400">{tr('订阅净节省与回报倍数', 'Net Savings & ROI')}</div>
            <div className="mt-1 flex items-baseline gap-2 tabular-nums">
              <span className={`text-2xl font-bold ${netPositive ? 'text-emerald-400' : 'text-rose-400'}`}>
                {netPositive ? '+' : ''}
                {fmtCost(ca.subscription_net_savings_usd, currency, fx)}
              </span>
              {ca.overall_sub_roi_multiple !== null && (
                <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-xs font-semibold text-emerald-400">
                  {ca.overall_sub_roi_multiple}x
                </span>
              )}
            </div>
            <div className="mt-2 text-[11px] text-slate-400">
              {ca.overall_sub_roi_multiple === null
                ? tr('当前周期无已计费订阅覆盖', 'No billed subscriptions in range')
                : ca.overall_sub_roi_multiple >= 1.5
                ? tr(
                    '等效价值为实付月费的 {r} 倍，继续包月更划算',
                    '{r}x cash fee — keeping subscriptions pays off',
                    { r: ca.overall_sub_roi_multiple }
                  )
                : ca.overall_sub_roi_multiple >= 0.8
                ? tr(
                    '订阅费与按量 API 费用基本持平，可按使用频率选择',
                    'Roughly break-even vs. pay-as-you-go API'
                  )
                : tr(
                    '当前订阅费高于等效 API 价值，建议评估降档或改用按量 API',
                    'Fee exceeds API value — consider downgrading or API'
                  )}
            </div>
          </div>

          <div className={`rounded-lg border p-3 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
            <div className="text-[11px] text-slate-400">{tr('每百万 Token 有效实付单价', 'Effective Cost / 1M Tokens')}</div>
            <div className="mt-1.5 space-y-1 text-xs tabular-nums">
              <div className="flex justify-between">
                <span className="text-violet-300">{tr('订阅实付均价', 'Sub effective')}</span>
                <strong className="text-violet-300">
                  {ca.unit_cost_per_1m.sub_effective_usd !== null
                    ? `${fmtCost(ca.unit_cost_per_1m.sub_effective_usd, currency, fx)}/1M`
                    : '—'}
                </strong>
              </div>
              <div className="flex justify-between">
                <span className="text-amber-400">{tr('API 实付均价', 'API actual')}</span>
                <strong className="text-amber-400">
                  {ca.unit_cost_per_1m.api_actual_usd !== null
                    ? `${fmtCost(ca.unit_cost_per_1m.api_actual_usd, currency, fx)}/1M`
                    : '—'}
                </strong>
              </div>
              <div className="flex justify-between text-[11px] text-slate-500">
                <span>{tr('订阅按 API 折算', 'Sub API-equiv.')}</span>
                <span>
                  {ca.unit_cost_per_1m.sub_shadow_usd !== null
                    ? `${fmtCost(ca.unit_cost_per_1m.sub_shadow_usd, currency, fx)}/1M`
                    : '—'}
                </span>
              </div>
            </div>
          </div>
        </div>

        {/* Dual Structure Comparison Bars */}
        <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
          <div className={`rounded-lg border p-3 ${isDark ? 'border-slate-800/80 bg-slate-950/45' : 'border-slate-200 bg-slate-50'}`}>
            <div className="mb-1.5 flex justify-between text-[11px] tabular-nums">
              <span className="font-medium text-slate-300">{tr('现金支出构成', 'Cash Mix')}</span>
              <span>
                <span className="text-violet-300">{tr('包月订阅 {p}%', 'Sub {p}%', { p: ca.cash_structure.fixed_pct })}</span>
                {' / '}
                <span className="text-amber-400">{tr('按量 API {p}%', 'API {p}%', { p: ca.cash_structure.api_pct })}</span>
              </span>
            </div>
            <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-slate-800">
              <div className="bg-violet-500 transition-all" style={{ width: `${ca.cash_structure.fixed_pct}%` }} />
              <div className="bg-amber-500 transition-all" style={{ width: `${ca.cash_structure.api_pct}%` }} />
            </div>
          </div>

          <div className={`rounded-lg border p-3 ${isDark ? 'border-slate-800/80 bg-slate-950/45' : 'border-slate-200 bg-slate-50'}`}>
            <div className="mb-1.5 flex justify-between text-[11px] tabular-nums">
              <span className="font-medium text-slate-300">{tr('工作量分担', 'Token Mix')}</span>
              <span>
                <span className="text-sky-400">{tr('包月订阅 {p}%', 'Sub {p}%', { p: ca.workload_structure.sub_token_pct })}</span>
                {' / '}
                <span className="text-amber-400">{tr('按量 API {p}%', 'API {p}%', { p: ca.workload_structure.api_token_pct })}</span>
              </span>
            </div>
            <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-slate-800">
              <div className="bg-sky-500 transition-all" style={{ width: `${ca.workload_structure.sub_token_pct}%` }} />
              <div className="bg-amber-500 transition-all" style={{ width: `${ca.workload_structure.api_token_pct}%` }} />
            </div>
          </div>
        </div>

        {/* Promo Credit & Renewal Decision Forecasts */}
        {ca.decision_forecasts && ca.decision_forecasts.length > 0 && (
          <div className="mt-4">
            <h3 className="mb-2 text-xs font-semibold text-slate-300">
              {tr('赠金消耗与套餐调整测算', 'Credit Runway & Plan Forecasts')}
            </h3>
            <div className="grid grid-cols-1 gap-2.5 lg:grid-cols-3">
              {ca.decision_forecasts.map((fc) => {
                const isCredit = fc.id.startsWith('credit:');
                return (
                  <div
                    key={fc.id}
                    onClick={() => onOpenCostBreakdown?.(isCredit ? 'credit' : 'subscription')}
                    className={`cursor-pointer rounded-lg border p-3 text-xs transition ${
                      fc.severity === 'warning'
                        ? isDark
                          ? 'border-amber-500/40 bg-amber-950/20 hover:border-amber-400/70'
                          : 'border-amber-300 bg-amber-50/60 hover:border-amber-400'
                        : isDark
                        ? 'border-teal-500/30 bg-slate-950/60 hover:border-teal-400/60'
                        : 'border-slate-200 bg-slate-50 hover:border-slate-300'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold">{localizeRenewalTitle(fc.title, lang)}</span>
                      {fc.switch_date && (
                        <span className="shrink-0 rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300 tabular-nums">
                          {isCredit ? tr('到期', 'Expires') : tr('变更', 'Switch')} {fc.switch_date}
                        </span>
                      )}
                    </div>
                    {isCredit ? (
                      <div className="mt-2 space-y-1 text-[11px] text-slate-400 tabular-nums">
                        <div className="flex justify-between">
                          <span>{tr('赠金剩余 / 总额', 'Remaining / Granted')}</span>
                          <strong className="text-teal-300">
                            {fmtCost(fc.remaining_usd ?? 0, currency, fx)} / {fmtCost(fc.total_granted_usd ?? 0, currency, fx)}
                          </strong>
                        </div>
                        <div className="flex justify-between">
                          <span>{tr('日均消耗（剩 {d} 天）', 'Daily burn ({d}d left)', { d: fc.days_remaining ?? 0 })}</span>
                          <span className="text-slate-200">
                            {tr('{amt}/天', '{amt}/d', { amt: fmtCost(fc.daily_burn_usd ?? 0, currency, fx) })}
                          </span>
                        </div>
                        <div className="flex justify-between">
                          <span>{tr('到期后预计月增 API 支出', 'Est. post-expiry API/mo')}</span>
                          <strong className="text-amber-400">
                            {tr('+{amt}/月', '+{amt}/mo', {
                              amt: fmtCost(fc.post_expiry_monthly_est_usd ?? 0, currency, fx),
                            })}
                          </strong>
                        </div>
                      </div>
                    ) : (
                      <div className="mt-2 space-y-1 text-[11px] text-slate-400 tabular-nums">
                        <div className="flex justify-between">
                          <span>{tr('现套餐 → 目标套餐', 'Current → Target')}</span>
                          <strong className="text-violet-300">
                            {tr('{a} → {b}/月', '{a} → {b}/mo', {
                              a: fmtCost(fc.current_monthly_usd ?? 0, currency, fx),
                              b: fmtCost(fc.target_monthly_usd ?? 0, currency, fx),
                            })}
                          </strong>
                        </div>
                        <div className="flex justify-between">
                          <span>{tr('调整后预计年省', 'Est. annual saving')}</span>
                          <strong className="text-emerald-400">
                            {tr('省 {amt}/年', 'Save {amt}/yr', {
                              amt: fmtCost(fc.annual_saving_usd ?? 0, currency, fx),
                            })}
                          </strong>
                        </div>
                        <div className="flex justify-between">
                          <span>{tr('预计回报倍数变化', 'Projected ROI')}</span>
                          <span className="text-sky-400">
                            {fc.current_projected_roi ?? '—'}x → <strong>{fc.target_projected_roi ?? '—'}x</strong>
                          </span>
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        )}

        {/* Per-Subscription ROI Table + Inline Editor */}
        <div className="mt-4">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-xs font-semibold text-slate-300">
              {tr(
                '各订阅套餐明细与性价比（按账单周期核算，1 USD ≈ {aud} AUD ≈ {fx} CNY）',
                'Subscription ROI by Billing Cycle (1 USD ≈ {aud} AUD ≈ {fx} CNY)',
                { aud: ca.exchange_rate_aud_per_usd, fx }
              )}
            </h3>
            {planSaveMsg && <span className="text-xs text-emerald-400">{planSaveMsg}</span>}
            {editingPlans && (
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={handleSavePlans}
                  className="inline-flex items-center gap-1 rounded-md bg-emerald-600 px-3 py-1 text-xs font-medium text-white hover:bg-emerald-500"
                >
                  <Check className="h-3.5 w-3.5" />
                  {tr('保存全部订阅设置', 'Save Plans')}
                </button>
                <button
                  type="button"
                  onClick={cancelPlanEditor}
                  className="inline-flex items-center gap-1 rounded-md bg-slate-700 px-2.5 py-1 text-xs text-slate-200 hover:bg-slate-600"
                >
                  <X className="h-3.5 w-3.5" />
                  {tr('取消', 'Cancel')}
                </button>
              </div>
            )}
          </div>

          {/* Mobile/Narrow Responsive Subscription Cards */}
          <div className="space-y-2.5 md:hidden">
            {ca.subscriptions.map((s) => {
              const draft = planDrafts[s.account_id];
              const displayName = localizeAccountName(s.display_name, s.account_id, lang);
              const noteText = localizeQuotaNote(s.billing_note, lang);
              return (
                <div
                  key={s.account_id}
                  className={`rounded-lg border p-3 text-xs tabular-nums ${
                    isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50/70'
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex items-center gap-1 font-semibold">
                        <span>{displayName}</span>
                        {s.console_url && /^https?:\/\//i.test(s.console_url) && (
                          <a
                            href={s.console_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            title={tr('打开平台控制台 / 登录管理 ({url})', 'Open console ({url})', { url: s.console_url })}
                            className={`shrink-0 transition ${isDark ? 'text-slate-500 hover:text-sky-300' : 'text-slate-400 hover:text-sky-600'}`}
                          >
                            <ExternalLink className="h-3 w-3" />
                          </a>
                        )}
                      </div>
                      <div className="mt-0.5 text-[11px] leading-snug text-slate-400">{noteText}</div>
                    </div>
                    <div className="shrink-0">{verdictBadge(s.verdict, tr)}</div>
                  </div>
                  {editingPlans && draft ? (
                    <div className="mt-2.5 grid grid-cols-2 gap-2">
                      <div className="flex items-center gap-1">
                        <select
                          value={draft.fee_currency}
                          onChange={(e) =>
                            setPlanDrafts((prev) => ({
                              ...prev,
                              [s.account_id]: { ...draft, fee_currency: e.target.value as 'USD' | 'CNY' | 'AUD' },
                            }))
                          }
                          className={`rounded border px-1 py-1 text-[11px] ${isDark ? 'border-slate-700 bg-slate-900' : 'border-slate-300 bg-white'}`}
                        >
                          <option value="AUD">AUD</option>
                          <option value="USD">USD</option>
                          <option value="CNY">CNY</option>
                        </select>
                        <input
                          type="number"
                          step="0.01"
                          value={draft.monthly_fee}
                          onChange={(e) =>
                            setPlanDrafts((prev) => ({
                              ...prev,
                              [s.account_id]: { ...draft, monthly_fee: e.target.value },
                            }))
                          }
                          className={`w-full rounded border px-1.5 py-1 text-[11px] ${isDark ? 'border-slate-700 bg-slate-900' : 'border-slate-300 bg-white'}`}
                        />
                      </div>
                      <div className="flex items-center gap-1">
                        <input
                          type="date"
                          value={draft.active_from}
                          onChange={(e) =>
                            setPlanDrafts((prev) => ({
                              ...prev,
                              [s.account_id]: { ...draft, active_from: e.target.value },
                            }))
                          }
                          className={`w-full rounded border px-1 py-1 text-[10px] ${isDark ? 'border-slate-700 bg-slate-900' : 'border-slate-300 bg-white'}`}
                        />
                      </div>
                    </div>
                  ) : (
                    <div className="mt-2.5 grid grid-cols-2 gap-2 border-t border-slate-800/60 pt-2 text-[11px]">
                      <div>
                        <span className="text-slate-500">{tr('等效 API：', 'API Equiv.: ')}</span>
                        <strong className="text-sky-400">{fmtCost(s.period_shadow_usd, currency, fx)}</strong>
                      </div>
                      <div className="text-right">
                        <span className="text-slate-500">{tr('订阅分摊：', 'Sub Alloc.: ')}</span>
                        <strong className="text-violet-300">
                          {s.fee_configured ? fmtCost(s.period_fixed_usd, currency, fx) : '—'}
                        </strong>
                      </div>
                      <div>
                        <span className="text-slate-500">{tr('月费：', 'Fee: ')}</span>
                        <span className="text-slate-300">
                          {s.fee_configured
                            ? tr('{fee}/月', '{fee}/mo', { fee: fmtNativeMoney(s.monthly_fee, s.fee_currency) })
                            : tr('未配置', 'Unset')}
                        </span>
                      </div>
                      <div className="text-right">
                        <span className="text-slate-500">{tr('回报倍数：', 'ROI: ')}</span>
                        {s.roi_multiple !== null ? (
                          <strong className={s.roi_multiple >= 1.0 ? 'text-emerald-400' : 'text-rose-400'}>
                            {s.roi_multiple}x
                          </strong>
                        ) : (
                          <span className="text-slate-500">—</span>
                        )}
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          <div className="hidden overflow-x-auto rounded-lg border border-slate-800/80 md:block">
            <table className="w-full text-left text-xs tabular-nums">
              <thead className={`border-b whitespace-nowrap ${isDark ? 'border-slate-800 bg-slate-950/70 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                <tr>
                  <th className="py-2 pl-3 pr-2">{tr('订阅套餐与账单说明', 'Plan & Notes')}</th>
                  <th className="py-2 px-2">{tr('月费 / 币种', 'Monthly Fee')}</th>
                  <th className="py-2 px-2">{tr('有效周期', 'Period')}</th>
                  <th className="py-2 px-2 text-right">{tr('周期订阅实付', 'Sub Cash')}</th>
                  <th className="py-2 px-2 text-right">{tr('周期等效 API', 'API Equiv.')}</th>
                  <th className="py-2 px-2 text-right">{tr('用量 Token', 'Tokens')}</th>
                  <th className="py-2 px-2 text-right">{tr('回报倍数 / 净省', 'ROI / Net')}</th>
                  <th className="py-2 pl-2 pr-3 text-right">{tr('评估', 'Status')}</th>
                </tr>
              </thead>
              <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                {ca.subscriptions.map((s) => {
                  const draft = planDrafts[s.account_id];
                  const displayName = localizeAccountName(s.display_name, s.account_id, lang);
                  const noteText = localizeQuotaNote(s.billing_note, lang);
                  return (
                    <tr key={s.account_id} className={isDark ? 'hover:bg-slate-800/35' : 'hover:bg-slate-50'}>
                      <td className="max-w-[280px] py-2.5 pl-3 pr-2">
                        <div className="flex items-center gap-1 font-semibold">
                          <span>{displayName}</span>
                          {s.console_url && /^https?:\/\//i.test(s.console_url) && (
                            <a
                              href={s.console_url}
                              target="_blank"
                              rel="noopener noreferrer"
                              title={tr('打开平台控制台 / 登录管理 ({url})', 'Open console ({url})', { url: s.console_url })}
                              className={`shrink-0 transition ${isDark ? 'text-slate-500 hover:text-sky-300' : 'text-slate-400 hover:text-sky-600'}`}
                            >
                              <ExternalLink className="h-3 w-3" />
                            </a>
                          )}
                        </div>
                        <div className="mt-0.5 text-[10px] leading-snug text-slate-400">{noteText}</div>
                      </td>
                      <td className="py-2.5 px-2 whitespace-nowrap">
                        {editingPlans && draft ? (
                          <div className="flex items-center gap-1">
                            <select
                              value={draft.fee_currency}
                              onChange={(e) =>
                                setPlanDrafts((prev) => ({
                                  ...prev,
                                  [s.account_id]: { ...draft, fee_currency: e.target.value as 'USD' | 'CNY' | 'AUD' },
                                }))
                              }
                              className={`rounded border px-1 py-0.5 text-[11px] ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
                            >
                              <option value="AUD">AUD</option>
                              <option value="USD">USD</option>
                              <option value="CNY">CNY</option>
                            </select>
                            <input
                              type="number"
                              step="0.01"
                              value={draft.monthly_fee}
                              onChange={(e) =>
                                setPlanDrafts((prev) => ({
                                  ...prev,
                                  [s.account_id]: { ...draft, monthly_fee: e.target.value },
                                }))
                              }
                              className={`w-20 rounded border px-1.5 py-0.5 text-[11px] ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
                            />
                          </div>
                        ) : s.fee_configured ? (
                          <div>
                            <span className="font-medium text-violet-300">
                              {tr('{fee}/月', '{fee}/mo', { fee: fmtNativeMoney(s.monthly_fee, s.fee_currency) })}
                            </span>
                            <div className="text-[10px] text-slate-500">
                              ≈ {tr('{fee}/月', '{fee}/mo', { fee: fmtCost(s.monthly_fee_usd, currency, fx) })}
                            </div>
                          </div>
                        ) : (
                          <button
                            type="button"
                            onClick={openPlanEditor}
                            className="rounded border border-dashed border-violet-500/60 px-2 py-0.5 text-[11px] text-violet-300 hover:bg-violet-500/10"
                          >
                            {tr('+ 填写月费', '+ Set Fee')}
                          </button>
                        )}
                      </td>
                      <td className="py-2.5 px-2 whitespace-nowrap text-[11px] text-slate-400">
                        {editingPlans && draft ? (
                          <div className="flex flex-col gap-1">
                            <input
                              type="date"
                              value={draft.active_from}
                              onChange={(e) =>
                                setPlanDrafts((prev) => ({
                                  ...prev,
                                  [s.account_id]: { ...draft, active_from: e.target.value },
                                }))
                              }
                              className={`rounded border px-1 py-0.5 text-[10px] ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
                            />
                            <input
                              type="date"
                              value={draft.active_to}
                              onChange={(e) =>
                                setPlanDrafts((prev) => ({
                                  ...prev,
                                  [s.account_id]: { ...draft, active_to: e.target.value },
                                }))
                              }
                              className={`rounded border px-1 py-0.5 text-[10px] ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
                            />
                          </div>
                        ) : (
                          <div>
                            <div>
                              {s.active_from || tr('自动', 'Auto')} ~ {s.active_to || tr('持续', 'Ongoing')}
                            </div>
                            <div className="text-[10px] text-slate-500">
                              {tr('本周期计费 {d} 天', '{d} billed d', { d: s.active_overlap_days })}
                            </div>
                          </div>
                        )}
                      </td>
                      <td className="py-2.5 px-2 text-right font-semibold text-violet-300">
                        {s.fee_configured ? fmtCost(s.period_fixed_usd, currency, fx) : '—'}
                      </td>
                      <td className="py-2.5 px-2 text-right font-semibold text-sky-400">
                        {fmtCost(s.period_shadow_usd, currency, fx)}
                      </td>
                      <td className="py-2.5 px-2 text-right text-slate-300">
                        {fmtTokens(s.period_tokens)}
                        <div className="text-[10px] text-slate-500">
                          {tr('{n} 次', '{n} reqs', { n: s.period_requests.toLocaleString() })}
                        </div>
                      </td>
                      <td className="py-2.5 px-2 text-right">
                        {s.roi_multiple !== null ? (
                          <div>
                            <div className={`font-bold ${s.roi_multiple >= 1.0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                              {s.roi_multiple}x
                            </div>
                            <div className={`text-[10px] ${s.net_savings_usd >= 0 ? 'text-emerald-400/90' : 'text-rose-400/90'}`}>
                              {s.net_savings_usd >= 0 ? '+' : ''}
                              {fmtCost(s.net_savings_usd, currency, fx)}
                            </div>
                          </div>
                        ) : (
                          <span className="text-slate-500">—</span>
                        )}
                      </td>
                      <td className="py-2.5 pl-2 pr-3 text-right whitespace-nowrap">{verdictBadge(s.verdict, tr)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          <div className={`mt-2.5 rounded-lg border px-3 py-2 text-[11px] leading-relaxed ${isDark ? 'border-slate-800 bg-slate-950/50 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-600'}`}>
            <strong className={isDark ? 'text-slate-200' : 'text-slate-800'}>
              {tr('账单与配置提示：', 'Billing note: ')}
            </strong>
            {tr(
              '点击上方「设置月费与起止日期」可直接修改月费与有效周期；分段账单、赠金额度与续费计划可在配置文件中按模板补充。',
              'Use "Edit Plans & Dates" above to update fees and active dates. Tiered billing periods, promo credits, and renewal plans can be added in your local config file.'
            )}
          </div>
        </div>
      </div>

      {/* Section 2: Cost Trend & Account Breakdown */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className={`rounded-xl border p-4 xl:col-span-2 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold">
              {tr('现金实付与等效 API 费用走势（{gran}）', 'Cash Spend vs. API Equiv. ({gran})', {
                gran: data.daily_granularity === 'weekly' ? tr('按周汇总', 'Weekly') : tr('按天', 'Daily'),
              })}
            </h3>
            <span className="text-[11px] text-slate-400">
              {tr('柱状为实际现金支出，蓝线为按 API 单价折算金额', 'Bars: cash spend · Blue line: API-equivalent value')}
            </span>
          </div>
          {costOption && <EChartBox option={costOption} height={265} />}
        </div>

        <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
          <h3 className="mb-3 text-sm font-semibold">{tr('所选周期分账户明细', 'Spend by Account')}</h3>
          <div className="max-h-[265px] space-y-2 overflow-y-auto pr-1 text-xs tabular-nums">
            {data.account_cost_breakdown.map((ac) => (
              <div
                key={ac.account_id}
                className={`rounded-lg border p-2.5 ${
                  ac.is_subscription
                    ? isDark
                      ? 'border-violet-500/20 bg-slate-950/60'
                      : 'border-violet-200 bg-violet-50/30'
                    : isDark
                    ? 'border-slate-800 bg-slate-950/60'
                    : 'border-slate-100 bg-slate-50'
                }`}
              >
                <div className="flex items-center justify-between gap-2 font-medium">
                  <span className="flex min-w-0 items-center gap-1">
                    <span className="truncate">{localizeAccountName(ac.display_name, ac.account_id, lang)}</span>
                    {ac.console_url && /^https?:\/\//i.test(ac.console_url) && (
                      <a
                        href={ac.console_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        title={tr('打开平台控制台 / 登录管理 ({url})', 'Open console ({url})', { url: ac.console_url })}
                        className={`shrink-0 transition ${isDark ? 'text-slate-500 hover:text-sky-300' : 'text-slate-400 hover:text-sky-600'}`}
                      >
                        <ExternalLink className="h-3 w-3" />
                      </a>
                    )}
                  </span>
                  {ac.is_subscription ? (
                    <span className="shrink-0 text-sky-400" title={tr('订阅包内等效 API 价值', 'Subscription API-equivalent value')}>
                      {tr('等效 {amt}', 'Equiv. {amt}', { amt: fmtCost(ac.sub_shadow_usd ?? ac.cost_usd, currency, fx) })}
                    </span>
                  ) : (
                    <span className="shrink-0 text-amber-400" title={tr('API 实际支出', 'API cash spend')}>
                      {tr('实付 {amt}', 'Cash {amt}', { amt: fmtCost(ac.api_cost_usd ?? ac.cost_usd, currency, fx) })}
                    </span>
                  )}
                </div>
                <div className="mt-1 flex justify-between text-[11px] text-slate-400">
                  <span>
                    {tr('{tok} · {n} 次', '{tok} · {n} reqs', {
                      tok: fmtTokens(ac.total_tokens),
                      n: ac.requests,
                    })}
                  </span>
                  {ac.is_subscription && (ac.fixed_sub_usd ?? 0) > 0 ? (
                    <span className="text-violet-300">
                      {tr('订阅分摊 {amt}', 'Sub alloc. {amt}', { amt: fmtCost(ac.fixed_sub_usd ?? 0, currency, fx) })}
                    </span>
                  ) : (
                    <span className="text-emerald-400">
                      {tr('缓存节省 {amt}', 'Cache saved {amt}', { amt: fmtCost(ac.cache_savings_usd, currency, fx) })}
                    </span>
                  )}
                </div>
              </div>
            ))}
          </div>
        </div>
      </div>

      {/* Section 3: All Platform Account Quotas */}
      <div>
        <div className="mb-2.5 flex items-center justify-between">
          <div>
            <h2 className="text-sm font-semibold">{tr('全平台账户与剩余额度', 'All Accounts & Quotas')}</h2>
            <p className="text-xs text-slate-400">
              {tr(
                '区分包月订阅与按量 API 账户，未公开上限的套餐仅展示实际用量',
                'Separates subscriptions from API keys; uncapped plans show local usage only'
              )}
            </p>
          </div>
        </div>
        <SortableQuotaGrid
          accounts={data.quotas}
          isDark={isDark}
          onCalibrate={onCalibrateQuota}
          className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 lg:grid-cols-3"
        />
      </div>

      {/* Section 4: Codex Historical Record Supplement (Isolated) */}
      <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/75' : 'border-slate-200 bg-white'}`}>
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="flex items-start gap-2.5">
            <ArchiveRestore className="mt-0.5 h-4 w-4 shrink-0 text-indigo-400" />
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h3 className="text-sm font-semibold">
                  {tr('Codex 早期历史记录补录', 'Codex Historical Backfill')}
                </h3>
                <span className="rounded bg-indigo-500/15 px-1.5 py-0.5 text-[10px] font-medium text-indigo-300">
                  {tr('独立统计', 'Isolated')}
                </span>
                {data.codex_state_backfill_enabled && (
                  <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-300">
                    {tr('自动同步已启用', 'Auto-sync on')}
                  </span>
                )}
              </div>
              <p className="mt-0.5 text-[11px] text-slate-400">
                {tr(
                  '找回 Codex 已自动清理的早期对话用量（自动扣除分叉对话的重复计数），单独展示，不计入上方精确账单。',
                  'Recovers pruned early Codex thread totals (deducting forked prefixes) in a separate ledger excluded from main billing.'
                )}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <button
              type="button"
              disabled={backfillBusy}
              onClick={handlePreviewBackfill}
              className={`rounded-lg border px-2.5 py-1.5 transition ${
                isDark ? 'border-slate-700 bg-slate-950 hover:bg-slate-800' : 'border-slate-300 bg-white hover:bg-slate-50'
              }`}
            >
              {tr('预览可补录记录', 'Preview')}
            </button>
            <button
              type="button"
              disabled={backfillBusy}
              onClick={handleApplyBackfill}
              className="rounded-lg bg-indigo-600 px-2.5 py-1.5 font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
            >
              {tr('执行补录', 'Apply Backfill')}
            </button>
            {(data.historical_backfill?.thread_count || 0) > 0 && (
              <button
                type="button"
                disabled={backfillBusy}
                onClick={handleClearBackfill}
                className="inline-flex items-center gap-1 rounded-lg bg-rose-500/15 px-2.5 py-1.5 text-rose-400 hover:bg-rose-500/25"
              >
                <Trash2 className="h-3.5 w-3.5" />
                {tr('清空补录', 'Clear')}
              </button>
            )}
          </div>
        </div>

        {backfillMsg && <div className="mt-2 text-xs text-emerald-400">{backfillMsg}</div>}

        <div className={`mt-3 grid grid-cols-2 gap-2.5 rounded-lg border p-3 text-xs tabular-nums sm:grid-cols-4 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
          <div>
            <div className="text-[10px] text-slate-400">{tr('已补录对话', 'Backfilled Threads')}</div>
            <div className="mt-0.5 font-bold">
              {tr('{n} 条', '{n}', { n: data.historical_backfill?.thread_count || 0 })}
              {(data.historical_backfill?.fork_adjusted_threads || 0) > 0 && (
                <span className="ml-1 text-[10px] font-normal text-amber-400">
                  {tr('(含 {n} 条已去重)', '({n} deduped)', {
                    n: data.historical_backfill?.fork_adjusted_threads ?? 0,
                  })}
                </span>
              )}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400">{tr('原始记录合计', 'Raw Total')}</div>
            <div className="mt-0.5 font-semibold text-slate-300">
              {fmtTokens(data.historical_backfill?.raw_tokens_used || 0)}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400">{tr('扣除重复计数', 'Deduped Prefix')}</div>
            <div className="mt-0.5 font-semibold text-amber-400">
              {(data.historical_backfill?.deducted_inherited_tokens || 0) > 0
                ? `-${fmtTokens(data.historical_backfill?.deducted_inherited_tokens || 0)}`
                : '0'}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400">{tr('净增用量与估价', 'Net Added & Est.')}</div>
            <div className="mt-0.5 font-bold text-indigo-300">
              {fmtTokens(data.historical_backfill?.effective_tokens || 0)} ·{' '}
              {fmtCost(data.historical_backfill?.estimated_cost_usd || 0, currency, fx)}
            </div>
          </div>
        </div>

        {(() => {
          const activePreview = backfillPreview?.preview;
          const rows = activePreview ? activePreview.items : data.historical_backfill?.items || [];
          const hasRows = rows.length > 0;
          if (!hasRows) return null;
          return (
            <div className="mt-3">
              <div className="mb-1.5 flex items-center justify-between text-[11px] text-slate-400">
                <span>
                  {activePreview
                    ? tr(
                        '预览结果：共 {n} 条可补录对话（扣除重复 {ded}，净增 {net}）',
                        'Preview: {n} eligible threads (-{ded} deduped, {net} net)',
                        {
                          n: activePreview.eligible_threads,
                          ded: fmtTokens(activePreview.deducted_inherited_tokens),
                          net: fmtTokens(activePreview.effective_tokens),
                        }
                      )
                    : tr('已保存 {n} 条补录明细', '{n} saved backfill records', { n: rows.length })}
                </span>
                <button
                  type="button"
                  onClick={() => setShowBackfillRows((v) => !v)}
                  className="text-indigo-400 hover:underline"
                >
                  {showBackfillRows ? tr('收起明细', 'Hide rows') : tr('展开明细', 'Show rows')}
                </button>
              </div>
              {showBackfillRows && (
                <div className={`max-h-60 overflow-auto rounded-lg border text-xs tabular-nums ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                  <table className="w-full text-left">
                    <thead className={`border-b text-[11px] ${isDark ? 'border-slate-800 bg-slate-950/80 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                      <tr>
                        <th className="py-1.5 px-2.5">{tr('对话标题 / 项目', 'Thread / Project')}</th>
                        <th className="py-1.5 px-2">{tr('模型', 'Model')}</th>
                        <th className="py-1.5 px-2 text-right">{tr('原始用量', 'Raw')}</th>
                        <th className="py-1.5 px-2 text-right">{tr('扣除重复', 'Deduped')}</th>
                        <th className="py-1.5 px-2 text-right">{tr('净增用量', 'Net')}</th>
                        <th className="py-1.5 px-2.5 text-right">{tr('估算价值', 'Est. Value')}</th>
                      </tr>
                    </thead>
                    <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                      {rows.slice(0, 40).map((it) => (
                        <tr key={it.task_id}>
                          <td className="max-w-[260px] py-1.5 px-2.5">
                            <div className="truncate font-medium" title={it.title}>{it.title}</div>
                            <div className="flex flex-wrap items-center gap-1 text-[10px] text-slate-500">
                              <span>{localizeProjectName(it.project_name, lang)}</span>
                              <span>· {it.local_date || it.updated_at.slice(0, 10)}</span>
                              {it.is_fork_adjusted && (
                                <span className="rounded bg-amber-500/15 px-1 text-amber-300">
                                  {tr('已去重', 'Deduped')}
                                </span>
                              )}
                            </div>
                          </td>
                          <td className="py-1.5 px-2 font-mono text-[11px] text-indigo-300">{it.model_canonical}</td>
                          <td className="py-1.5 px-2 text-right text-slate-400">{fmtTokens(it.raw_tokens_used)}</td>
                          <td className="py-1.5 px-2 text-right text-amber-400">
                            {it.inherited_base_tokens > 0 ? `-${fmtTokens(it.inherited_base_tokens)}` : '—'}
                          </td>
                          <td className="py-1.5 px-2 text-right font-semibold">{fmtTokens(it.effective_tokens)}</td>
                          <td className="py-1.5 px-2.5 text-right text-sky-400">
                            {fmtCost(it.estimated_cost_usd, currency, fx)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          );
        })()}
      </div>

      {/* Section 4b: Codex Skydive Black-Box Observation (Strictly Isolated) */}
      {(data.skydive_observation?.window_count || 0) > 0 && data.skydive_observation && (
        <div className={`rounded-xl border border-dashed p-4 ${isDark ? 'border-amber-500/40 bg-amber-950/15' : 'border-amber-300 bg-amber-50/40'}`}>
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="flex min-w-0 flex-1 items-start gap-2.5">
              <Radar className="mt-0.5 h-4 w-4 shrink-0 text-amber-400" />
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <h3 className="text-sm font-semibold">
                    {tr('Codex Skydive 活动观察', 'Codex Skydive Black-Box Observation')}
                  </h3>
                  <span className="whitespace-nowrap rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-300">
                    {tr('额度差分估算 · 独立观察', 'Quota Delta Est. · Isolated')}
                  </span>
                </div>
                <p className="mt-0.5 text-[11px] leading-relaxed text-slate-400">
                  {tr(
                    '仅只读解析 Skydive 明文任务标题与活动时间线，结合官方 7 天周额度前后快照差分（已扣同期常规 Codex 日志消耗）独立归因，绝不解密密文、不计入精确 Token 账单。',
                    'Read-only metadata & timeline observer paired with official 7d_weekly quota deltas (net of concurrent Codex rollouts). Never decrypts ciphertext or writes synthetic tokens to main billing.'
                  )}
                </p>
              </div>
            </div>

            <button
              type="button"
              disabled={skydiveBusy}
              onClick={handleSyncSkydive}
              className={`inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border px-2.5 py-1.5 text-xs transition ${
                isDark ? 'border-amber-500/40 bg-slate-950 text-amber-300 hover:bg-slate-900' : 'border-amber-300 bg-white text-amber-700 hover:bg-amber-50'
              }`}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${skydiveBusy ? 'animate-spin' : ''}`} />
              {tr('刷新观察', 'Sync Now')}
            </button>
          </div>

          {skydiveMsg && <div className="mt-2 text-xs text-emerald-400">{skydiveMsg}</div>}

          <div className={`mt-3 grid grid-cols-2 gap-2.5 rounded-lg border p-3 text-xs tabular-nums sm:grid-cols-4 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-amber-200 bg-white/80'}`}>
            <div>
              <div className="text-[10px] text-slate-400">{tr('观测窗口 / 任务', 'Bursts / Tasks')}</div>
              <div className="mt-0.5 text-sm font-semibold">
                {tr('{w} 段 · {t} 条', '{w} bursts · {t} tasks', {
                  w: data.skydive_observation.window_count,
                  t: data.skydive_observation.task_count,
                })}
              </div>
              <div className="text-[10px] text-slate-500">
                {tr('{n} 条活动项', '{n} activity items', {
                  n: data.skydive_observation.history_item_count.toLocaleString(),
                })}
              </div>
            </div>
            <div>
              <div className="text-[10px] text-slate-400">{tr('净归因 7d 周额度', 'Net 7d Quota Delta')}</div>
              <div className="mt-0.5 text-sm font-semibold text-amber-400">
                +{data.skydive_observation.total_skydive_delta_pct.toFixed(1)}pp
              </div>
              <div className="text-[10px] text-slate-500">{tr('基于官方快照差分', 'Official snapshot diff')}</div>
            </div>
            <div>
              <div className="text-[10px] text-slate-400">{tr('估算订阅分摊成本', 'Est. Sub Cash Alloc.')}</div>
              <div className="mt-0.5 text-sm font-semibold text-violet-300">
                {fmtCost(data.skydive_observation.total_est_sub_cash_alloc_usd, currency, fx)}
              </div>
              <div className="text-[10px] text-slate-500">{tr('按周额度占比折算', 'Prorated by weekly share')}</div>
            </div>
            <div>
              <div className="text-[10px] text-slate-400">{tr('经验等效 API 区间', 'Empirical Equiv. Range')}</div>
              <div className="mt-0.5 text-sm font-semibold text-sky-400">
                {data.skydive_observation.total_est_equiv_usd_high > 0
                  ? `${fmtCost(data.skydive_observation.total_est_equiv_usd_low, currency, fx)} ~ ${fmtCost(data.skydive_observation.total_est_equiv_usd_high, currency, fx)}`
                  : tr('待更多校准样本', 'Needs more samples')}
              </div>
              <div className="text-[10px] text-slate-500">{tr('非 Skydive 周期经验标定', 'Non-Skydive calibration')}</div>
            </div>
          </div>

          <div className="mt-3 space-y-2 text-xs tabular-nums">
            {data.skydive_observation.windows.map((w) => (
              <div
                key={w.window_id}
                className={`rounded-lg border p-2.5 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-amber-200/80 bg-white'}`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="font-medium">
                    <span>{fmtDateTime(w.start_at)} ~ {fmtDateTime(w.end_at)}</span>
                    <span className="ml-2 text-[11px] text-slate-400">
                      {tr('{t} 条任务 · {h} 条活动', '{t} tasks · {h} items', {
                        t: w.task_count,
                        h: w.history_item_count.toLocaleString(),
                      })}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-2 text-[11px]">
                    {w.skydive_delta_pct !== null && (
                      <span className="rounded bg-amber-500/15 px-1.5 py-0.5 font-medium text-amber-300">
                        {tr('净归因 +{p}pp', 'Net +{p}pp', { p: w.skydive_delta_pct.toFixed(1) })}
                      </span>
                    )}
                    {w.est_sub_cash_alloc_usd > 0 && (
                      <span className="text-violet-300">
                        {tr('分摊 {amt}', 'Alloc. {amt}', { amt: fmtCost(w.est_sub_cash_alloc_usd, currency, fx) })}
                      </span>
                    )}
                    {w.est_equiv_usd_high > 0 && (
                      <span className="text-sky-400">
                        {tr('等效 {lo}~{hi}', 'Equiv. {lo}~{hi}', {
                          lo: fmtCost(w.est_equiv_usd_low, currency, fx),
                          hi: fmtCost(w.est_equiv_usd_high, currency, fx),
                        })}
                      </span>
                    )}
                  </div>
                </div>
                {w.calibration_note && (
                  <div className="mt-1 text-[11px] leading-snug text-slate-400">
                    {localizeSkydiveNote(w.calibration_note, lang)}
                  </div>
                )}
              </div>
            ))}
          </div>

          {data.skydive_observation.tasks.length > 0 && (
            <div className="mt-2.5">
              <div className="flex items-center justify-between text-[11px] text-slate-400">
                <span>
                  {tr('已读取 {n} 条明文任务标题（按最近活跃排序）', '{n} plaintext task titles (most recent first)', {
                    n: data.skydive_observation.tasks.length,
                  })}
                </span>
                <button
                  type="button"
                  onClick={() => setShowSkydiveTasks((v) => !v)}
                  className="text-amber-400 hover:underline"
                >
                  {showSkydiveTasks ? tr('收起任务清单', 'Hide tasks') : tr('展开任务清单', 'Show tasks')}
                </button>
              </div>
              {showSkydiveTasks && (
                <div className="mt-1.5 max-h-48 space-y-1 overflow-y-auto pr-1 text-[11px] tabular-nums">
                  {data.skydive_observation.tasks.slice(0, 50).map((st) => (
                    <div
                      key={st.task_id}
                      className={`flex items-center justify-between gap-2 rounded px-2.5 py-1 ${isDark ? 'bg-slate-950/60' : 'bg-white'}`}
                    >
                      <span className="min-w-0 truncate" title={st.request_preview || st.title}>
                        {st.title}
                      </span>
                      <span className="shrink-0 text-slate-500">{fmtDateTime(st.updated_at)}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Pricing Editor */}
      {showPricing && (
        <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/80' : 'border-slate-200 bg-white'}`}>
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-sm font-semibold">
                {tr(
                  '自定义模型单价表（每百万 Token，支持配置错峰费率）',
                  'Custom Model Rate Card (per 1M tokens, supports off-peak tiers)'
                )}
              </h3>
              <p className="text-xs text-slate-400">
                {tr('保存后立即生效并重新计算历史费用', 'Applies immediately and recomputes historical costs')}
              </p>
            </div>
            <div className="flex items-center gap-2 text-xs">
              <label className="text-slate-400">{tr('汇率 CNY/USD:', 'FX CNY/USD:')}</label>
              <input
                type="number"
                step="0.01"
                value={fxInput}
                onChange={(e) => setFxInput(e.target.value)}
                className={`w-20 rounded border px-2 py-1 ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
              />
              <button
                type="button"
                onClick={handleSavePricing}
                className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 px-3 py-1.5 font-medium text-white hover:bg-emerald-500"
              >
                <Save className="h-3.5 w-3.5" />
                {tr('保存并重算', 'Save & Recompute')}
              </button>
            </div>
          </div>
          {saveMsg && <div className="mb-2 text-xs text-emerald-400">{saveMsg}</div>}
          <textarea
            rows={14}
            value={pricingText}
            onChange={(e) => setPricingText(e.target.value)}
            className={`w-full rounded-lg border p-3 font-mono text-xs ${
              isDark ? 'border-slate-700 bg-slate-950 text-slate-200' : 'border-slate-300 bg-slate-50 text-slate-800'
            }`}
          />
        </div>
      )}
    </div>
  );
};
