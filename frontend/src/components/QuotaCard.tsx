import React from 'react';
import { Clock, ExternalLink, SlidersHorizontal } from 'lucide-react';
import { QuotaAccount, QuotaWindow } from '../types';
import {
  agentLabel,
  confidenceTierMeta,
  evidenceStateMeta,
  fmtCountdown,
  fmtNativeMoney,
  fmtRelativeAgo,
  fmtResetBjt,
  fmtTokens,
  sourceKindLabel,
} from '../format';

interface Props {
  account: QuotaAccount;
  isDark: boolean;
  reorderHandle?: React.ReactNode;
  onCalibrate?: (account: QuotaAccount) => void;
}

function windowLabel(name: string): string {
  const m: Record<string, string> = {
    '5h_rolling': '5小时额度',
    '7d_weekly': '7天额度',
    '7d_gemini': 'Gemini 周额度',
    '7d_claude': '第三方模型周额度',
    monthly_quota: '月度配额',
    cash_balance: '账户余额',
    promo_credit: '订阅赠金',
    monthly_budget: '本月预算进度',
    credits_balance: '补充额度',
  };
  return m[name] || name;
}

function fmtWindowValue(val: number | null, unit: string): string {
  if (val === null || val === undefined) return '—';
  const u = unit.toLowerCase();
  if (u === 'percent') return `${val.toFixed(1)}%`;
  if (u === 'cny') return `¥${val.toFixed(2)}`;
  if (u === 'usd') return `$${val.toFixed(2)}`;
  if (u === 'tokens') return fmtTokens(val);
  return `${val.toFixed(2)} ${unit}`;
}

export const QuotaCard: React.FC<Props> = ({ account, isDark, onCalibrate, reorderHandle }) => {
  const isInactiveHist =
    account.quota_source === 'historical_inactive' || account.subscription_status === 'cancelled';

  const borderAccent =
    account.severity === 'critical'
      ? 'border-rose-500/70'
      : account.severity === 'warning'
      ? 'border-amber-500/60'
      : account.is_subscription
      ? isDark
        ? 'border-violet-500/25'
        : 'border-violet-200'
      : isDark
      ? 'border-slate-800'
      : 'border-slate-200';

  const latestObs = account.windows[0]?.observed_at;
  const safeConsoleUrl = account.console_url && /^https?:\/\//i.test(account.console_url) ? account.console_url : null;

  const subStatusBadge = (() => {
    if (!account.is_subscription) {
      if (account.billing_mode === 'promo_credit') {
        return (
          <span className="rounded bg-teal-500/15 px-1.5 py-0.5 text-[10px] font-medium text-teal-300">
            订阅赠金
          </span>
        );
      }
      return (
        <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-400">
          按量 API
        </span>
      );
    }
    if (account.subscription_status === 'cancelled') {
      return (
        <span className="rounded bg-slate-500/20 px-1.5 py-0.5 text-[10px] font-medium text-slate-400">
          历史已停用
        </span>
      );
    }
    if (account.subscription_status === 'cancelling') {
      return (
        <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-300">
          {account.active_to ? `${account.active_to.slice(5)}止` : '已设取消'}
        </span>
      );
    }
    if (account.subscription_status === 'payment_issue') {
      return (
        <span className="rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-medium text-rose-300">
          续费待更新
        </span>
      );
    }
    if (account.fee_configured === false) {
      return (
        <span className="rounded border border-dashed border-violet-500/50 px-1.5 py-0.5 text-[10px] font-medium text-violet-300">
          订阅·待填月费
        </span>
      );
    }
    return (
      <span className="rounded bg-violet-500/15 px-1.5 py-0.5 text-[10px] font-medium text-violet-300">
        包月订阅
      </span>
    );
  })();

  return (
    <div
      className={`flex flex-col justify-between rounded-xl border p-3.5 transition ${borderAccent} ${
        isDark ? 'bg-slate-900/75 hover:border-slate-700' : 'bg-white hover:border-slate-300'
      }`}
    >
      <div>
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="inline-flex min-w-0 max-w-full items-center gap-1">
                {reorderHandle}
                <span className="min-w-0 break-words text-sm font-semibold">{account.display_name}</span>
              </span>
              {subStatusBadge}
              {!isInactiveHist && account.severity === 'critical' && (
                <span className="rounded bg-rose-500/20 px-1.5 py-0.5 text-[10px] font-medium text-rose-400">紧张</span>
              )}
              {!isInactiveHist && account.severity === 'warning' && (
                <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-medium text-amber-400">预警</span>
              )}
              {!isInactiveHist && account.confidence_tier && (
                <span
                  className={`rounded border px-1.5 py-0.5 text-[10px] font-medium whitespace-nowrap ${
                    confidenceTierMeta(account.confidence_tier).cls
                  }`}
                  title={account.query_note || undefined}
                >
                  {confidenceTierMeta(account.confidence_tier).label}
                </span>
              )}
              {!isInactiveHist &&
                (() => {
                  const evBadge = evidenceStateMeta(account.evidence_state);
                  return evBadge ? (
                    <span
                      className={`rounded border px-1.5 py-0.5 text-[10px] font-medium whitespace-nowrap ${evBadge.cls}`}
                      title={account.evidence_reason || '检测到读数波动或冲突，已保留上次稳定结果'}
                    >
                      {evBadge.label}
                    </span>
                  ) : null;
                })()}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-1">
              {account.linked_agents.map((ag) => (
                <span
                  key={ag}
                  className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                    isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-100 text-slate-700'
                  }`}
                >
                  {agentLabel(ag)}
                </span>
              ))}
              {account.is_subscription && account.monthly_fee && account.monthly_fee > 0 ? (
                <span className="rounded bg-violet-500/10 px-1.5 py-0.5 text-[10px] tabular-nums text-violet-300">
                  {fmtNativeMoney(account.monthly_fee, account.fee_currency)}/月
                </span>
              ) : null}
            </div>
          </div>

          {(safeConsoleUrl || (onCalibrate && account.billing_mode === 'window_percent' && !isInactiveHist)) && (
            <div className="flex shrink-0 items-center gap-1.5">
              {safeConsoleUrl && (
                <a
                  href={safeConsoleUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  title={`打开平台控制台 / 登录管理 (${safeConsoleUrl})`}
                  className={`inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] transition ${
                    isDark ? 'bg-slate-800 text-slate-300 hover:bg-slate-700' : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                  }`}
                >
                  <ExternalLink className="h-3 w-3" />
                  控制台
                </a>
              )}
              {onCalibrate && account.billing_mode === 'window_percent' && !isInactiveHist && (
                <button
                  type="button"
                  onClick={() => onCalibrate(account)}
                  title="手动录入或粘贴平台剩余额度进行校准"
                  className={`inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] transition ${
                    isDark ? 'bg-slate-800 text-slate-300 hover:bg-slate-700' : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                  }`}
                >
                  <SlidersHorizontal className="h-3 w-3" />
                  校准
                </button>
              )}
            </div>
          )}
        </div>

        <div className="mt-3 space-y-2.5">
          {isInactiveHist ? (
            <div className={`rounded-lg border p-2.5 text-xs ${isDark ? 'border-slate-800 bg-slate-950/60 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-600'}`}>
              <div className="flex items-center justify-between font-medium">
                <span>历史订阅归档</span>
                <span className="tabular-nums text-[11px] text-violet-300">
                  {account.active_from || '—'} ~ {account.active_to || '—'}
                </span>
              </div>
              {account.billing_note && (
                <p className="mt-1 text-[11px] leading-relaxed opacity-85">{account.billing_note}</p>
              )}
            </div>
          ) : account.windows.length === 0 ? (
            <div
              className={`rounded-lg border border-dashed p-2.5 text-xs ${
                account.reachable
                  ? 'border-rose-500/40 bg-rose-500/5 text-rose-300'
                  : 'border-slate-700/60 text-slate-400'
              }`}
              title={account.query_note || undefined}
            >
              {account.reachable
                ? `暂未检测到查询授权（近24小时用量 ${fmtTokens(account.tokens_24h)}）`
                : `平台暂未开放余额查询，仅展示本地统计（近24小时用量 ${fmtTokens(account.tokens_24h)}）`}
            </div>
          ) : (
            account.windows.map((w: QuotaWindow) => {
              const isUncalibratedTokens =
                w.source_kind === 'local_estimate' && w.limit_value === null && w.unit === 'tokens';

              if (isUncalibratedTokens) {
                const effTok = Number(w.extra?.effective_tokens || 0);
                const hitRate = w.extra?.cache_hit_rate;
                const reqs7d = w.extra?.requests_7d;
                const isClaudePool = w.window_name === '7d_claude';
                return (
                  <div
                    key={w.window_name}
                    className={`rounded-lg border p-2 text-xs ${
                      isClaudePool
                        ? isDark
                          ? 'border-[#d97757]/35 bg-[#d97757]/10'
                          : 'border-orange-200 bg-orange-50/50'
                        : isDark
                        ? 'border-slate-800/90 bg-slate-950/55'
                        : 'border-slate-200 bg-slate-50'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className={`inline-flex items-center gap-1.5 ${isClaudePool ? 'font-medium text-[#e89577]' : isDark ? 'text-slate-400' : 'text-slate-600'}`}>
                        {isClaudePool && <span className="h-1.5 w-1.5 rounded-full bg-[#d97757]" />}
                        {windowLabel(w.window_name)}用量
                      </span>
                      <span className={`tabular-nums font-semibold ${isClaudePool ? 'text-[#f0a58a]' : 'text-sky-400'}`}>
                        {fmtTokens(w.used_value)}
                      </span>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center justify-between gap-1 text-[10px] text-slate-500 tabular-nums">
                      <span>
                        新增+输出 <strong className={isDark ? 'text-slate-300' : 'text-slate-700'}>{fmtTokens(effTok)}</strong>
                        {hitRate !== undefined && (w.used_value ?? 0) > 0 ? ` · 缓存命中 ${hitRate}%` : ''}
                        {reqs7d ? ` · ${reqs7d}次` : ''}
                      </span>
                      {w.burn_rate_per_hour !== null && w.burn_rate_per_hour > 0 && (
                        <span>{fmtTokens(w.burn_rate_per_hour)}/h</span>
                      )}
                    </div>
                  </div>
                );
              }

              const pct = w.used_percent;
              const barColor =
                pct !== null
                  ? pct >= 90
                    ? 'bg-rose-500'
                    : pct >= 75
                    ? 'bg-amber-500'
                    : 'bg-emerald-500'
                  : 'bg-cyan-500';

              return (
                <div key={w.window_name} className="space-y-1">
                  <div className="flex items-center justify-between text-xs">
                    <span className={isDark ? 'text-slate-400' : 'text-slate-600'}>
                      {w.window_name === '5h_rolling' && w.extra?.bucket_id === 'gemini-5h'
                        ? 'Gemini 5小时额度'
                        : windowLabel(w.window_name)}
                    </span>
                    <span className="tabular-nums font-medium">
                      {w.window_name === 'cash_balance' ? (
                        <span className="text-emerald-400">
                          剩 {fmtWindowValue(w.remaining_value, w.unit)}
                        </span>
                      ) : w.unit === 'percent' ? (
                        (() => {
                          if (w.used_value === null || w.used_value === undefined) {
                            return (
                              <span className="text-rose-400">
                                {w.evidence_state === 'unknown' ? '已过期 / 待复测' : '数据未知'}
                              </span>
                            );
                          }
                          const remPct = w.remaining_value ?? Math.max(0, 100 - w.used_value);
                          const remCls =
                            remPct <= 5
                              ? 'text-rose-400'
                              : remPct <= 25
                              ? 'text-amber-400'
                              : 'text-emerald-400';
                          return (
                            <span title={`已用 ${w.used_value.toFixed(2)}% · 剩 ${remPct.toFixed(2)}%`}>
                              已用 {w.used_value.toFixed(1)}% ·{' '}
                              <span className={remCls}>剩 {remPct.toFixed(1)}%</span>
                            </span>
                          );
                        })()
                      ) : (
                        <span>
                          {fmtWindowValue(w.used_value, w.unit)} / {fmtWindowValue(w.limit_value, w.unit)}
                        </span>
                      )}
                    </span>
                  </div>

                  {pct !== null && (
                    <div className={`h-1.5 w-full overflow-hidden rounded-full ${isDark ? 'bg-slate-800' : 'bg-slate-200'}`}>
                      <div className={`h-full rounded-full transition-all duration-500 ${barColor}`} style={{ width: `${Math.min(100, Math.max(1, pct))}%` }} />
                    </div>
                  )}

                  <div className="flex flex-wrap items-center justify-between gap-1 text-[11px] text-slate-500">
                    <span className="inline-flex flex-wrap items-center gap-1">
                      <span className={`rounded px-1 py-0.5 text-[10px] ${isDark ? 'bg-slate-800/90 text-slate-400' : 'bg-slate-100 text-slate-600'}`}>
                        {w.window_name === 'monthly_quota' && w.extra?.source_cli
                          ? '官方CLI实测'
                          : sourceKindLabel(w.source_kind)}
                      </span>
                      {(() => {
                        const warnState = w.probe_warning?.evidence_state || w.evidence_state;
                        const wb = evidenceStateMeta(warnState);
                        return wb ? (
                          <span
                            className={`rounded border px-1 py-0.5 text-[10px] whitespace-nowrap ${wb.cls}`}
                            title={w.probe_warning?.evidence_reason || w.evidence_reason || '已保留上次稳定读数'}
                          >
                            {wb.label}
                          </span>
                        ) : null;
                      })()}
                      {w.burn_rate_per_hour !== null && w.burn_rate_per_hour > 0 && (
                        <span className="tabular-nums">
                          速率 {fmtWindowValue(w.burn_rate_per_hour, w.unit)}/h
                        </span>
                      )}
                      {w.extra?.tokens_7d > 0 && w.unit === 'percent' && (
                        <span className="tabular-nums text-slate-400">
                          近7天用量 {fmtTokens(w.extra.tokens_7d)}
                        </span>
                      )}
                      {w.extra?.tokens_5h > 0 && w.unit === 'percent' && (
                        <span className="tabular-nums text-slate-400">
                          近5小时用量 {fmtTokens(w.extra.tokens_5h)}
                        </span>
                      )}
                      {w.extra?.five_hour_disabled && (
                        <span className="rounded bg-rose-500/15 px-1 py-0.5 text-[10px] text-rose-400">
                          周额度用尽暂停
                        </span>
                      )}
                      {w.extra?.five_hour_disabled === false &&
                        typeof w.extra?.five_hour_remaining_pct === 'number' && (
                          <span className="tabular-nums text-slate-400">
                            · 5小时剩 {Number(w.extra.five_hour_remaining_pct).toFixed(0)}%
                          </span>
                        )}
                    </span>
                    <span
                      className="inline-flex items-center gap-1 tabular-nums"
                      title={w.resets_at ? `北京时间 ${fmtResetBjt(w.resets_at, true)} 重置` : undefined}
                    >
                      {w.resets_at ? (
                        <>
                          <Clock className="h-3 w-3 shrink-0" />
                          {w.window_name === 'monthly_quota'
                            ? `${fmtResetBjt(w.resets_at)} · ${fmtCountdown(w.resets_at)}重置`
                            : `${fmtCountdown(w.resets_at)}重置`}
                        </>
                      ) : w.estimated_depletion_at ? (
                        <>预计 {fmtCountdown(w.estimated_depletion_at)}用完</>
                      ) : null}
                    </span>
                  </div>
                  {w.window_name === 'monthly_quota' &&
                    (Number(w.extra?.month_tokens || 0) > 0 || w.extra?.month_equiv_amount !== undefined) && (
                      <div className="flex flex-wrap items-center justify-between gap-1 text-[10px] text-slate-500 tabular-nums">
                        <span>
                          本月账本 {fmtTokens(Number(w.extra?.month_tokens || 0))} · 等效{' '}
                          <strong className={isDark ? 'text-slate-300' : 'text-slate-700'}>
                            {fmtNativeMoney(w.extra?.month_equiv_amount, w.extra?.month_equiv_currency || 'CNY')}
                          </strong>
                          {w.extra?.monthly_budget
                            ? ` / ${fmtNativeMoney(w.extra.monthly_budget, w.extra?.month_equiv_currency || 'CNY')}`
                            : ''}
                        </span>
                      </div>
                    )}
                  {(w.source_kind === 'budget_estimate' || w.window_name === 'monthly_quota') &&
                    w.probe_warning?.evidence_reason && (
                      <div className="break-words text-[10px] leading-snug text-amber-400/90">
                        {w.probe_warning.evidence_reason}
                      </div>
                    )}
                </div>
              );
            })
          )}
          {account.windows.some((w) => w.source_kind === 'local_estimate' && w.limit_value === null) && (
            <div className="text-[10px] text-slate-500">
              平台未公开固定上限，当前仅统计实际用量，可点击右上角「校准」手动更新剩余比例
            </div>
          )}
        </div>
      </div>

      <div className={`mt-3 flex items-center justify-between border-t pt-2 text-[11px] text-slate-500 ${isDark ? 'border-slate-800/80' : 'border-slate-100'}`}>
        <span className="tabular-nums">近24小时: {fmtTokens(account.tokens_24h)}</span>
        <span>{isInactiveHist ? '已归档' : `更新于 ${fmtRelativeAgo(latestObs)}`}</span>
      </div>
    </div>
  );
};
