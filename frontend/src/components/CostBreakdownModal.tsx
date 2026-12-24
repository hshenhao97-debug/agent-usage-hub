import React, { useEffect, useState } from 'react';
import { AlertTriangle, ArrowUpRight, ExternalLink, Flame, Gift, Layers, Scale, X } from 'lucide-react';
import { apiGet, isAbortError } from '../api';
import { agentLabel, fmtCost, fmtDateTime, fmtNativeMoney, fmtTokens } from '../format';
import { useI18n } from '../i18n';
import { localizeAccountName, localizeBackendError, localizeProjectName } from '../i18n/backendText';
import { CostBreakdownModelItem, CostBreakdownResponse, CostBreakdownTaskItem } from '../types';

export type CostModalTab = 'api' | 'credit' | 'subscription';

interface Props {
  open: boolean;
  initialTab?: CostModalTab;
  startDate: string;
  endDate: string;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
  onClose: () => void;
  onSelectTask: (taskId: string) => void;
  onOpenApiTasks?: (billing?: 'api' | 'credit') => void;
  onOpenQuotas?: () => void;
}

export const CostBreakdownModal: React.FC<Props> = ({
  open,
  initialTab = 'api',
  startDate,
  endDate,
  currency,
  fx,
  isDark,
  onClose,
  onSelectTask,
  onOpenApiTasks,
  onOpenQuotas,
}) => {
  const { lang, isEn, tr } = useI18n();
  const [activeTab, setActiveTab] = useState<CostModalTab>(initialTab);
  const [agentFilter, setAgentFilter] = useState('all');
  const [data, setData] = useState<CostBreakdownResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState('');
  const [retryTick, setRetryTick] = useState(0);

  useEffect(() => {
    if (open) {
      setActiveTab(initialTab);
    }
  }, [open, initialTab]);

  useEffect(() => {
    if (!open) return;
    const ac = new AbortController();
    setLoading(true);
    setErr('');
    apiGet<CostBreakdownResponse>(
      'api/v1/cost-breakdown',
      {
        start_date: startDate,
        end_date: endDate,
        agent: agentFilter,
        limit: 100,
      },
      { signal: ac.signal }
    )
      .then((res) => {
        setData(res);
      })
      .catch((ex) => {
        if (!isAbortError(ex)) setErr(ex?.message || 'load_failed');
      })
      .finally(() => {
        if (!ac.signal.aborted) setLoading(false);
      });
    return () => {
      ac.abort();
    };
  }, [open, startDate, endDate, agentFilter, retryTick]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;

  const selCls = `rounded-lg border px-2 py-1 text-xs ${
    isDark ? 'border-slate-700 bg-slate-950 text-slate-200' : 'border-slate-300 bg-white text-slate-800'
  }`;

  const ca = data?.cost_analysis;
  const creditPools = data?.credit_pools || ca?.credit_pools || [];
  const models: CostBreakdownModelItem[] =
    activeTab === 'api'
      ? data?.api_models || []
      : activeTab === 'credit'
      ? data?.credit_models || []
      : data?.sub_models || [];
  const tasks: CostBreakdownTaskItem[] =
    activeTab === 'api'
      ? data?.api_tasks || []
      : activeTab === 'credit'
      ? data?.credit_tasks || []
      : data?.sub_tasks || [];
  const sideSum =
    activeTab === 'api'
      ? data?.api_summary
      : activeTab === 'credit'
      ? data?.credit_summary
      : data?.sub_summary;
  const activeSubs = (ca?.subscriptions || []).filter(
    (s) => s.period_fixed_usd > 0 || s.period_tokens > 0 || (s.period_credit_covered_usd || 0) > 0
  );

  const accentText =
    activeTab === 'api' ? 'text-amber-400' : activeTab === 'credit' ? 'text-teal-300' : 'text-sky-400';
  const accentBar =
    activeTab === 'api' ? 'bg-amber-400' : activeTab === 'credit' ? 'bg-teal-400' : 'bg-sky-400';
  const zeroCash = currency === 'CNY' ? '¥0' : '$0';
  const fmtTaskCount = (n: number) =>
    isEn && n === 1 ? '1 task' : tr('{n} 任务', '{n} tasks', { n });

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-3 backdrop-blur-[2px] sm:p-5"
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[90vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border shadow-2xl ${
          isDark ? 'border-slate-700 bg-slate-900 text-slate-100' : 'border-slate-200 bg-white text-slate-900'
        }`}
      >
        {/* Header */}
        <div className={`flex flex-wrap items-center justify-between gap-2 border-b px-5 py-3.5 ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
          <div className="flex items-center gap-2.5">
            <Flame className="h-5 w-5 text-amber-400" />
            <div>
              <h3 className="text-sm font-bold">
                {tr('等效 API 价值与实付现金明细', 'Equivalent API Value & Cash Spend Breakdown')}
                {ca && (
                  <span className="ml-2 rounded bg-sky-500/20 px-1.5 py-0.5 text-xs font-semibold text-sky-400 tabular-nums">
                    {tr('等效价值', 'Equiv. Value')} {fmtCost(ca.all_api_equiv_usd, currency, fx)}
                  </span>
                )}
                {data && (
                  <span className="ml-1.5 rounded bg-amber-500/20 px-1.5 py-0.5 text-xs font-semibold text-amber-400 tabular-nums">
                    {tr('独立 API', 'API Cash')} {fmtCost(data.api_summary.cost_usd, currency, fx)}
                  </span>
                )}
                {data && (data.credit_summary?.cost_usd || 0) > 0 && (
                  <span className="ml-1.5 rounded bg-teal-500/20 px-1.5 py-0.5 text-xs font-semibold text-teal-300 tabular-nums">
                    {tr('赠金抵扣', 'Promo Credits')} {fmtCost(data.credit_summary?.cost_usd || 0, currency, fx)}
                  </span>
                )}
              </h3>
              <p className="text-[11px] text-slate-400">
                {data ? `${data.range.start_date} ~ ${data.range.end_date}` : `${startDate} ~ ${endDate}`}
                {tr(
                  ' · 赠金范围内归属「订阅(赠金)」不计独立现金，超出赠金或到期后自动计入独立 API 支出',
                  ' · Usage within promo grants counts under Subscriptions (Credits) at $0 extra cash; overflow or post-expiry usage bills as API cash.'
                )}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <select value={agentFilter} onChange={(e) => setAgentFilter(e.target.value)} className={selCls}>
              <option value="all">{tr('全部助手', 'All Agents')}</option>
              <option value="hanako">Hanako</option>
              <option value="codex">Codex</option>
              <option value="antigravity">Antigravity</option>
              <option value="kimi">Kimi</option>
              <option value="claude">Claude Code</option>
            </select>
            {onOpenApiTasks && (
              <button
                type="button"
                onClick={() => {
                  onClose();
                  onOpenApiTasks(activeTab === 'credit' ? 'credit' : 'api');
                }}
                className="inline-flex items-center gap-1 rounded-lg bg-amber-500/15 px-2.5 py-1 text-xs font-medium text-amber-400 hover:bg-amber-500/25 whitespace-nowrap"
              >
                {activeTab === 'credit'
                  ? tr('任务页仅看赠金', 'Credit Tasks')
                  : tr('任务页仅看独立 API', 'API Cash Tasks')}
                <ArrowUpRight className="h-3.5 w-3.5" />
              </button>
            )}
            {onOpenQuotas && (
              <button
                type="button"
                onClick={() => {
                  onClose();
                  onOpenQuotas();
                }}
                className="inline-flex items-center gap-1 rounded-lg bg-violet-500/15 px-2.5 py-1 text-xs font-medium text-violet-300 hover:bg-violet-500/25 whitespace-nowrap"
              >
                <Scale className="h-3.5 w-3.5" />
                {tr('成本对比', 'Cost Compare')}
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

        {err && (
          <div className="flex items-center justify-between gap-2 border-b border-rose-500/30 bg-rose-500/10 px-5 py-2 text-xs text-rose-300">
            <span>
              {tr('加载费用明细失败：{err}', 'Failed to load cost breakdown: {err}', {
                err: err === 'load_failed' ? tr('加载费用明细失败', 'Request failed') : localizeBackendError(err, lang),
              })}
            </span>
            <button
              type="button"
              onClick={() => setRetryTick((n) => n + 1)}
              className="shrink-0 rounded bg-rose-500/20 px-2 py-0.5 text-rose-200 hover:bg-rose-500/30 whitespace-nowrap"
            >
              {tr('重试', 'Retry')}
            </button>
          </div>
        )}

        {(data?.unpriced_models?.length || 0) > 0 && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-amber-500/35 bg-amber-500/10 px-5 py-2 text-xs text-amber-200">
            <div className="flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0 text-amber-400" />
              <span>
                {isEn ? (
                  <>
                    Detected <strong>{data?.unpriced_models?.length}</strong> high-volume model(s) without custom pricing; using fallback rates ($1 in / $0.1 cache / $4 out per 1M tokens):
                  </>
                ) : (
                  <>
                    检测到 <strong>{data?.unpriced_models?.length}</strong> 个高用量模型暂未设置单价，当前按默认费率估算（输入 $1 / 缓存 $0.1 / 输出 $4，每百万 Token）：
                  </>
                )}
                <span className="ml-1 font-mono text-[11px] text-amber-300">
                  {(data?.unpriced_models || [])
                    .map((m) => `${m.model}(${fmtTokens(m.total_tokens)})`)
                    .join(isEn ? ', ' : '、')}
                </span>
              </span>
            </div>
            {onOpenQuotas && (
              <button
                type="button"
                onClick={() => {
                  onClose();
                  onOpenQuotas();
                }}
                className="shrink-0 rounded bg-amber-500/20 px-2.5 py-0.5 font-medium text-amber-300 hover:bg-amber-500/30 whitespace-nowrap"
              >
                {tr('配置模型单价', 'Edit Pricing')}
              </button>
            )}
          </div>
        )}

        {/* Reconciliation Summary Strip (Equivalent API Value First!) */}
        {ca && (
          <div className={`grid grid-cols-2 gap-2 border-b px-5 py-3 text-xs sm:grid-cols-5 ${isDark ? 'border-slate-800 bg-slate-950/60' : 'border-slate-200 bg-slate-50'}`}>
            <div>
              <div className="text-[10px] text-slate-400">{tr('等效 API 总价值', 'Total Equiv. API Value')}</div>
              <div className="mt-0.5 text-base font-bold tabular-nums text-sky-400">
                {fmtCost(ca.all_api_equiv_usd, currency, fx)}
              </div>
            </div>
            <div>
              <div className="text-[10px] text-slate-400">{tr('订阅包内等效', 'Subscription Equiv.')}</div>
              <div className="mt-0.5 text-base font-bold tabular-nums text-sky-300">
                {fmtCost(ca.direct_subscription_shadow_usd ?? ca.subscription_shadow_usd, currency, fx)}
              </div>
            </div>
            <div>
              <div className="text-[10px] text-slate-400">
                {tr('订阅赠金抵扣（实付 ¥0）', 'Promo Credits ({zero} cash)', { zero: zeroCash })}
              </div>
              <div className="mt-0.5 text-base font-bold tabular-nums text-teal-300">
                {fmtCost(agentFilter === 'all' ? ca.api_credit_covered_usd || 0 : data?.credit_summary?.cost_usd || 0, currency, fx)}
              </div>
            </div>
            <div>
              <div className="text-[10px] text-slate-400">{tr('独立 API 实付（不含赠金）', 'API Cash (excl. credits)')}</div>
              <div className="mt-0.5 text-base font-bold tabular-nums text-amber-400">
                {fmtCost(agentFilter === 'all' ? ca.api_actual_usd : data?.api_summary.cost_usd || 0, currency, fx)}
              </div>
            </div>
            <div>
              <div className="text-[10px] text-slate-400">{tr('对照：实际现金支出', 'Ref: Actual Cash Spend')}</div>
              <div className="mt-0.5 flex items-baseline gap-1.5 tabular-nums">
                <span className="text-base font-bold text-violet-300">{fmtCost(ca.total_cash_usd, currency, fx)}</span>
                {ca.overall_sub_roi_multiple !== null && (
                  <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-400">
                    {ca.overall_sub_roi_multiple}x
                  </span>
                )}
              </div>
            </div>
          </div>
        )}

        {/* Sub-Tabs */}
        <div className={`flex flex-wrap items-center justify-between gap-2 border-b px-5 py-2 text-xs ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              onClick={() => setActiveTab('api')}
              className={`rounded-lg px-3 py-1.5 font-semibold transition whitespace-nowrap ${
                activeTab === 'api'
                  ? 'bg-amber-500/20 text-amber-400 ring-1 ring-amber-500/40'
                  : isDark
                  ? 'text-slate-400 hover:bg-slate-800'
                  : 'text-slate-600 hover:bg-slate-100'
              }`}
            >
              {tr('独立 API 实付', 'API Cash')}{isEn ? ' (' : '（'}{data ? `${fmtTaskCount(data.api_summary.tasks)} · ${fmtCost(data.api_summary.cost_usd, currency, fx)}` : '...'}{isEn ? ')' : '）'}
            </button>
            <button
              type="button"
              onClick={() => setActiveTab('credit')}
              className={`rounded-lg px-3 py-1.5 font-semibold transition whitespace-nowrap ${
                activeTab === 'credit'
                  ? 'bg-teal-500/20 text-teal-300 ring-1 ring-teal-500/40'
                  : isDark
                  ? 'text-slate-400 hover:bg-slate-800'
                  : 'text-slate-600 hover:bg-slate-100'
              }`}
            >
              {tr('订阅赠金抵扣', 'Promo Credits')}{isEn ? ' (' : '（'}{data ? `${fmtTaskCount(data.credit_summary?.tasks ?? 0)} · ${fmtCost(data.credit_summary?.cost_usd ?? 0, currency, fx)}` : '...'}{isEn ? ')' : '）'}
            </button>
            <button
              type="button"
              onClick={() => setActiveTab('subscription')}
              className={`rounded-lg px-3 py-1.5 font-semibold transition whitespace-nowrap ${
                activeTab === 'subscription'
                  ? 'bg-violet-500/20 text-violet-300 ring-1 ring-violet-500/40'
                  : isDark
                  ? 'text-slate-400 hover:bg-slate-800'
                  : 'text-slate-600 hover:bg-slate-100'
              }`}
            >
              {tr('固定订阅分摊与包内等效', 'Subscriptions & Equiv.')}{isEn ? ' (' : '（'}{data ? `${fmtTaskCount(data.sub_summary.tasks)} · ${tr('订阅', 'Sub')} ${fmtCost(ca?.fixed_subscription_usd ?? 0, currency, fx)}` : '...'}{isEn ? ')' : '）'}
            </button>
          </div>
          {loading && <span className="text-[11px] text-slate-400">{tr('刷新中...', 'Refreshing...')}</span>}
        </div>

        {/* Body */}
        <div className="flex-1 space-y-5 overflow-y-auto p-5">
          {loading && !data ? (
            <div className="py-16 text-center text-xs text-slate-400">
              {tr('正在加载费用拆解明细...', 'Loading cost breakdown...')}
            </div>
          ) : (
            <>
              {/* Credit Pool Live Status Cards (on credit tab) */}
              {activeTab === 'credit' && creditPools.length > 0 && (
                <div>
                  <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold text-teal-300">
                    <Gift className="h-3.5 w-3.5" />
                    {tr('订阅附赠 API 赠金余额与到期测算', 'Promo-Credit Pool Balances & Expiry Forecast')}
                  </div>
                  <div className="space-y-2.5">
                    {creditPools.map((pool) => (
                      <div
                        key={pool.account_id}
                        className={`rounded-xl border p-3.5 text-xs ${isDark ? 'border-teal-500/30 bg-teal-950/20' : 'border-teal-200 bg-teal-50/50'}`}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-bold">{localizeAccountName(pool.display_name, pool.account_id, lang)}</span>
                            <span className="rounded bg-teal-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-teal-300">
                              {tr('归属 {src}', 'From {src}', {
                                src: localizeAccountName(pool.source_subscription || tr('订阅赠金', 'Promo Credit'), undefined, lang),
                              })}
                            </span>
                            <span className="text-[11px] text-slate-400">
                              {tr('有效期至 {date}（剩 {days} 天）', 'Valid until {date} ({days}d left)', {
                                date: pool.expires_at,
                                days: pool.days_remaining,
                              })}
                            </span>
                          </div>
                          <div className="tabular-nums font-bold text-teal-300">
                            {tr('已用', 'Used')} {fmtCost(pool.used_usd, currency, fx)} / {tr('总额', 'Total')} {fmtCost(pool.total_granted_usd, currency, fx)}
                            <span className="ml-1.5 text-emerald-400">
                              {tr('（剩 {rem}）', '({rem} left)', { rem: fmtCost(pool.remaining_usd, currency, fx) })}
                            </span>
                          </div>
                        </div>
                        <div className="mt-2 h-2 w-full overflow-hidden rounded-full bg-slate-800">
                          <div className="h-full bg-teal-400 transition-all" style={{ width: `${Math.min(100, pool.used_percent)}%` }} />
                        </div>
                        <div className="mt-2 grid grid-cols-1 gap-2 text-[11px] text-slate-400 sm:grid-cols-3 tabular-nums">
                          <div>
                            {tr('日均消耗：', 'Daily burn: ')}
                            <strong className="text-slate-200">
                              {fmtCost(pool.daily_burn_calendar_usd, currency, fx)}{tr('/日历天', '/cal day')}
                            </strong>
                            {tr('（活跃日 {val}/天）', ' ({val}/active day)', { val: fmtCost(pool.daily_burn_active_usd, currency, fx) })}
                          </div>
                          <div>
                            {tr('到期前预计：', 'Pre-expiry est.: ')}
                            {pool.projected_overflow_before_expiry_usd > 0 ? (
                              <strong className="text-amber-400">
                                {tr('将超额 {val} 转独立支出', '{val} overflow to API cash', {
                                  val: fmtCost(pool.projected_overflow_before_expiry_usd, currency, fx),
                                })}
                              </strong>
                            ) : (
                              <strong className="text-emerald-400">
                                {tr('预计尚余 {val}（期内零独立支出）', '{val} unused ({zero} cash overflow)', {
                                  val: fmtCost(pool.projected_unused_at_expiry_usd, currency, fx),
                                  zero: zeroCash,
                                })}
                              </strong>
                            )}
                          </div>
                          <div>
                            {pool.expires_at
                              ? tr('{date} 赠金到期后：', 'After {date} expiry: ', { date: pool.expires_at })
                              : tr('赠金到期后：', 'After expiry: ')}
                            <strong className="text-amber-300">
                              {tr('按现强度预计新增 {val}/月 独立 API 现金', '~{val}/mo new API cash at current pace', {
                                val: fmtCost(pool.post_expiry_monthly_est_usd, currency, fx),
                              })}
                            </strong>
                          </div>
                        </div>
                        {pool.grants.length > 0 && (
                          <div className="mt-2 flex flex-wrap gap-2 text-[10px] text-slate-400 tabular-nums">
                            {pool.grants.map((g) => (
                              <span
                                key={g.grant_id}
                                className={`rounded border px-2 py-0.5 ${isDark ? 'border-slate-700 bg-slate-900/70' : 'border-slate-200 bg-white'}`}
                              >
                                {g.label}{isEn ? ' (' : '（'}{g.start}~{g.end}{isEn ? '): ' : '）：'}{tr('已用', 'Used')} ${g.used_usd.toFixed(2)} / ${g.amount_usd.toFixed(2)} · {tr('剩', 'Left')} ${g.remaining_usd.toFixed(2)}
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Subscription Fixed Allocation Cards (only on subscription tab) */}
              {activeTab === 'subscription' && activeSubs.length > 0 && (
                <div>
                  <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold text-violet-300">
                    <Layers className="h-3.5 w-3.5" />
                    {tr('本期固定订阅分摊清单（共 {val}）', 'Fixed Subscription Allocation ({val} total)', {
                      val: fmtCost(ca?.fixed_subscription_usd ?? 0, currency, fx),
                    })}
                  </div>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
                    {activeSubs.map((s) => (
                      <div
                        key={s.account_id}
                        className={`rounded-lg border p-3 text-xs ${isDark ? 'border-slate-800 bg-slate-950/70' : 'border-slate-200 bg-slate-50'}`}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-semibold">{localizeAccountName(s.display_name, s.account_id, lang)}</span>
                          {s.roi_multiple !== null && (
                            <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-400">
                              {s.roi_multiple}x
                            </span>
                          )}
                        </div>
                        <div className="mt-1.5 flex items-baseline justify-between tabular-nums">
                          <span className="font-bold text-violet-300">
                            {tr('订阅', 'Sub')} {fmtCost(s.period_fixed_usd, currency, fx)}
                          </span>
                          <span className="text-[11px] text-sky-400">
                            {tr('等效', 'Equiv.')} {fmtCost(s.period_shadow_usd, currency, fx)}
                          </span>
                        </div>
                        <div className="mt-1 text-[10px] text-slate-400">
                          {s.fee_configured
                            ? tr('月费 {fee} · 覆盖 {days} 天 · {tok}', '{fee}/mo · {days}d overlap · {tok}', {
                                fee: fmtNativeMoney(s.monthly_fee, s.fee_currency),
                                days: s.active_overlap_days,
                                tok: fmtTokens(s.period_tokens),
                              })
                            : tr('月费待补录 · 本期消耗 {tok}', 'Fee unset · {tok} used', {
                                tok: fmtTokens(s.period_tokens),
                              })}
                          {(s.period_credit_covered_usd || 0) > 0 && (
                            <span className="ml-1 text-teal-300">
                              · {tr('含赠金', 'incl. credit')} {fmtCost(s.period_credit_covered_usd || 0, currency, fx)}
                            </span>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Section 1: By Model + Agent + Channel */}
              <div>
                <div className="mb-2 flex items-center justify-between text-xs">
                  <span className={`font-semibold ${accentText}`}>
                    {activeTab === 'api'
                      ? tr(
                          '一、独立 API 实付模型与渠道（共 {n} 项 · {req} 轮 · {tok}）',
                          '1. API Cash by Model & Channel ({n} items · {req} req · {tok})',
                          { n: models.length, req: sideSum?.requests ?? 0, tok: fmtTokens(sideSum?.total_tokens ?? 0) }
                        )
                      : activeTab === 'credit'
                      ? tr(
                          '一、订阅赠金抵扣的模型分布（共 {n} 项 · {req} 轮 · {tok}）',
                          '1. Promo Credits by Model ({n} items · {req} req · {tok})',
                          { n: models.length, req: sideSum?.requests ?? 0, tok: fmtTokens(sideSum?.total_tokens ?? 0) }
                        )
                      : tr(
                          '一、订阅包内直接消耗模型分布（共 {n} 项 · {req} 轮 · {tok}）',
                          '1. Subscription Direct Usage by Model ({n} items · {req} req · {tok})',
                          { n: models.length, req: sideSum?.requests ?? 0, tok: fmtTokens(sideSum?.total_tokens ?? 0) }
                        )}
                  </span>
                </div>
                {models.length === 0 ? (
                  <div className={`rounded-xl border py-8 text-center text-xs ${isDark ? 'border-slate-800 text-slate-400' : 'border-slate-200 text-slate-500'}`}>
                    {activeTab === 'api'
                      ? tr('所选时段与筛选条件下无独立 API 现金支出', 'No API cash spend for the selected period and filters.')
                      : activeTab === 'credit'
                      ? tr('所选时段与筛选条件下无订阅赠金抵扣记录', 'No promo-credit usage for the selected period and filters.')
                      : tr('所选时段与筛选条件下无订阅包内消耗', 'No subscription usage for the selected period and filters.')}
                  </div>
                ) : (
                  <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                    <div className="overflow-x-auto">
                      <table className="w-full text-left text-xs tabular-nums">
                        <thead className={`border-b whitespace-nowrap ${isDark ? 'border-slate-800 bg-slate-950/70 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                          <tr>
                            <th className="py-2 pl-3 pr-2">{tr('模型', 'Model')}</th>
                            <th className="py-2 px-2">{tr('助手 / 角色', 'Agent / Role')}</th>
                            <th className="py-2 px-2">{tr('计费渠道', 'Billing Account')}</th>
                            <th className="py-2 px-2 text-right">{tr('任务 / 轮次', 'Tasks / Req')}</th>
                            <th className="py-2 px-2 text-right">{tr('总 Token', 'Total Tokens')}</th>
                            <th className="py-2 px-2 text-right">{tr('缓存命中', 'Cache Hit')}</th>
                            <th className="py-2 pl-2 pr-3 text-right">
                              {activeTab === 'api'
                                ? tr('独立 API 实付', 'API Cash')
                                : activeTab === 'credit'
                                ? tr('赠金抵扣额度', 'Credits Used')
                                : tr('等效 API / 占比', 'Equiv. / Share')}
                            </th>
                          </tr>
                        </thead>
                        <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                          {models.map((m, idx) => (
                            <tr key={`${m.agent_group}-${m.sub_agent_name || ''}-${m.account_id}-${m.model}-${idx}`}>
                              <td className="py-2 pl-3 pr-2 font-mono font-semibold text-indigo-300">{m.model}</td>
                              <td className="py-2 px-2">
                                <span className="font-medium">{agentLabel(m.agent_group)}</span>
                                {m.sub_agent_name && (
                                  <span className="ml-1 rounded bg-slate-700/50 px-1 py-0.5 text-[10px] text-slate-300">
                                    {m.sub_agent_name}
                                  </span>
                                )}
                              </td>
                              <td className="py-2 px-2 text-[11px] text-slate-400">
                                {localizeAccountName(m.account_name, m.account_id, lang)}
                              </td>
                              <td className="py-2 px-2 text-right text-slate-300">
                                {m.tasks} / {m.requests}
                              </td>
                              <td className="py-2 px-2 text-right">{fmtTokens(m.total_tokens)}</td>
                              <td className="py-2 px-2 text-right text-emerald-400">{m.cache_hit_rate}%</td>
                              <td className="py-2 pl-2 pr-3 text-right">
                                <div className="flex flex-col items-end gap-0.5">
                                  <span className={`font-bold ${accentText}`}>
                                    {fmtCost(m.cost_usd, currency, fx)}
                                    <span className="ml-1 text-[10px] font-normal text-slate-400">({m.share_pct}%)</span>
                                  </span>
                                  <div className="h-1 w-20 overflow-hidden rounded-full bg-slate-800">
                                    <div
                                      className={`h-full ${accentBar}`}
                                      style={{ width: `${Math.min(100, Math.max(3, m.share_pct))}%` }}
                                    />
                                  </div>
                                </div>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
              </div>

              {/* Section 2: By Task */}
              <div>
                <div className="mb-2 flex items-center justify-between text-xs">
                  <span className="font-semibold text-slate-300">
                    {activeTab === 'api'
                      ? tr(
                          '二、独立 API 实付任务（按实付降序 · 前 {n} 条，点击展开逐轮明细）',
                          '2. Top API Cash Tasks (Top {n}, click for turn details)',
                          { n: tasks.length }
                        )
                      : activeTab === 'credit'
                      ? tr(
                          '二、走订阅赠金抵扣的任务（按抵扣额降序 · 前 {n} 条，点击展开逐轮明细）',
                          '2. Top Promo-Credit Tasks (Top {n}, click for turn details)',
                          { n: tasks.length }
                        )
                      : tr(
                          '二、订阅包内高消耗任务（按等效 API 价值降序 · 前 {n} 条，点击展开逐轮明细）',
                          '2. Top Subscription Tasks by Equiv. Value (Top {n}, click for turn details)',
                          { n: tasks.length }
                        )}
                  </span>
                </div>
                {tasks.length === 0 ? (
                  <div className={`rounded-xl border py-8 text-center text-xs ${isDark ? 'border-slate-800 text-slate-400' : 'border-slate-200 text-slate-500'}`}>
                    {tr('无匹配任务记录', 'No matching tasks')}
                  </div>
                ) : (
                  <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                    <div className="overflow-x-auto">
                      <table className="w-full text-left text-xs tabular-nums">
                        <thead className={`border-b whitespace-nowrap ${isDark ? 'border-slate-800 bg-slate-950/70 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                          <tr>
                            <th className="py-2 pl-3 pr-2">{tr('任务名称 / 项目', 'Task / Project')}</th>
                            <th className="py-2 px-2">{tr('助手 / 角色', 'Agent / Role')}</th>
                            <th className="py-2 px-2">{tr('所用模型', 'Models')}</th>
                            <th className="py-2 px-2 text-right">{tr('轮次 / Token', 'Req / Tokens')}</th>
                            <th className="py-2 px-2 text-right">{tr('最近活跃', 'Last Active')}</th>
                            <th className="py-2 pl-2 pr-3 text-right">
                              {activeTab === 'api'
                                ? tr('独立 API 实付', 'API Cash')
                                : activeTab === 'credit'
                                ? tr('赠金抵扣', 'Credits')
                                : tr('等效 API', 'Equiv. API')}
                            </th>
                          </tr>
                        </thead>
                        <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                          {tasks.map((t) => (
                            <tr
                              key={t.task_id}
                              onClick={() => {
                                onClose();
                                onSelectTask(t.task_id);
                              }}
                              className={`cursor-pointer transition ${isDark ? 'hover:bg-slate-800/70' : 'hover:bg-slate-50'}`}
                            >
                              <td className="max-w-[290px] py-2 pl-3 pr-2">
                                <div className="flex items-center gap-1 font-medium">
                                  <span className="truncate" title={t.title}>
                                    {t.title}
                                  </span>
                                  <ExternalLink className="h-3 w-3 shrink-0 text-slate-500" />
                                </div>
                                <div className="truncate text-[10px] text-slate-500">
                                  {localizeProjectName(t.project_name, lang)}
                                </div>
                              </td>
                              <td className="whitespace-nowrap py-2 px-2">
                                <div className="font-medium">{agentLabel(t.agent_group)}</div>
                                {t.sub_agent_name && <div className="text-[10px] text-slate-400">{t.sub_agent_name}</div>}
                              </td>
                              <td className="py-2 px-2">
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
                              <td className="whitespace-nowrap py-2 px-2 text-right">
                                <div>{tr('{n} 轮', '{n} req', { n: t.requests })}</div>
                                <div className="text-[10px] text-slate-400">{fmtTokens(t.total_tokens)}</div>
                              </td>
                              <td className="whitespace-nowrap py-2 px-2 text-right text-[11px] text-slate-400">
                                {fmtDateTime(t.last_active_at)}
                              </td>
                              <td className="whitespace-nowrap py-2 pl-2 pr-3 text-right">
                                <div className={`font-bold ${accentText}`}>
                                  {fmtCost(t.cost_usd, currency, fx)}
                                </div>
                                <div className="text-[10px] text-slate-400">{t.share_pct}%</div>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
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
