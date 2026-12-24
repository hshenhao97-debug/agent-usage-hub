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
import { useI18n } from '../i18n';
import { localizeAccountName, localizeQuotaNote, localizeWindowName } from '../i18n/backendText';

interface Props {
  account: QuotaAccount;
  isDark: boolean;
  reorderHandle?: React.ReactNode;
  onCalibrate?: (account: QuotaAccount) => void;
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
  const { lang, tr } = useI18n();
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
            {tr('订阅赠金', 'Promo Credit')}
          </span>
        );
      }
      return (
        <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-400">
          {tr('按量 API', 'Pay-as-you-go')}
        </span>
      );
    }
    if (account.subscription_status === 'cancelled') {
      return (
        <span className="rounded bg-slate-500/20 px-1.5 py-0.5 text-[10px] font-medium text-slate-400">
          {tr('历史已停用', 'Cancelled')}
        </span>
      );
    }
    if (account.subscription_status === 'cancelling') {
      return (
        <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-300">
          {account.active_to
            ? tr('{date}止', 'Ends {date}', { date: account.active_to.slice(5) })
            : tr('已设取消', 'Cancelling')}
        </span>
      );
    }
    if (account.subscription_status === 'payment_issue') {
      return (
        <span className="rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-medium text-rose-300">
          {tr('续费待更新', 'Payment Due')}
        </span>
      );
    }
    if (account.fee_configured === false) {
      return (
        <span className="rounded border border-dashed border-violet-500/50 px-1.5 py-0.5 text-[10px] font-medium text-violet-300">
          {tr('订阅·待填月费', 'Sub · Set Fee')}
        </span>
      );
    }
    return (
      <span className="rounded bg-violet-500/15 px-1.5 py-0.5 text-[10px] font-medium text-violet-300">
        {tr('包月订阅', 'Subscription')}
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
                <span className="min-w-0 break-words text-sm font-semibold">
                  {localizeAccountName(account.display_name, account.account_id, lang)}
                </span>
              </span>
              {subStatusBadge}
              {!isInactiveHist && account.severity === 'critical' && (
                <span className="rounded bg-rose-500/20 px-1.5 py-0.5 text-[10px] font-medium text-rose-400">
                  {tr('紧张', 'Critical')}
                </span>
              )}
              {!isInactiveHist && account.severity === 'warning' && (
                <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-medium text-amber-400">
                  {tr('预警', 'Warning')}
                </span>
              )}
              {!isInactiveHist && account.confidence_tier && (
                <span
                  className={`rounded border px-1.5 py-0.5 text-[10px] font-medium whitespace-nowrap ${
                    confidenceTierMeta(account.confidence_tier).cls
                  }`}
                  title={localizeQuotaNote(account.query_note, lang) || undefined}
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
                      title={
                        localizeQuotaNote(account.evidence_reason, lang) ||
                        tr('检测到读数波动或冲突，已保留上次稳定结果', 'Reading fluctuated or conflicted; keeping last stable value')
                      }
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
                  {fmtNativeMoney(account.monthly_fee, account.fee_currency)}{tr('/月', '/mo')}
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
                  title={tr('打开平台控制台 / 登录管理 ({url})', 'Open provider console ({url})', { url: safeConsoleUrl })}
                  className={`inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] transition ${
                    isDark ? 'bg-slate-800 text-slate-300 hover:bg-slate-700' : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                  }`}
                >
                  <ExternalLink className="h-3 w-3" />
                  {tr('控制台', 'Console')}
                </a>
              )}
              {onCalibrate && account.billing_mode === 'window_percent' && !isInactiveHist && (
                <button
                  type="button"
                  onClick={() => onCalibrate(account)}
                  title={tr('手动录入或粘贴平台剩余额度进行校准', 'Manually enter or paste remaining quota to calibrate')}
                  className={`inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] transition ${
                    isDark ? 'bg-slate-800 text-slate-300 hover:bg-slate-700' : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                  }`}
                >
                  <SlidersHorizontal className="h-3 w-3" />
                  {tr('校准', 'Calibrate')}
                </button>
              )}
            </div>
          )}
        </div>

        <div className="mt-3 space-y-2.5">
          {isInactiveHist ? (
            <div className={`rounded-lg border p-2.5 text-xs ${isDark ? 'border-slate-800 bg-slate-950/60 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-600'}`}>
              <div className="flex items-center justify-between font-medium">
                <span>{tr('历史订阅归档', 'Archived Subscription')}</span>
                <span className="tabular-nums text-[11px] text-violet-300">
                  {account.active_from || '—'} ~ {account.active_to || '—'}
                </span>
              </div>
              {account.billing_note && (
                <p className="mt-1 text-[11px] leading-relaxed opacity-85">
                  {localizeQuotaNote(account.billing_note, lang)}
                </p>
              )}
            </div>
          ) : account.windows.length === 0 ? (
            <div
              className={`rounded-lg border border-dashed p-2.5 text-xs ${
                account.reachable
                  ? 'border-rose-500/40 bg-rose-500/5 text-rose-300'
                  : 'border-slate-700/60 text-slate-400'
              }`}
              title={localizeQuotaNote(account.query_note, lang) || undefined}
            >
              {account.reachable
                ? tr('暂未检测到查询授权（近24小时用量 {tok}）', 'No quota credentials detected (24h usage {tok})', {
                    tok: fmtTokens(account.tokens_24h),
                  })
                : tr('平台暂未开放余额查询，仅展示本地统计（近24小时用量 {tok}）', 'No balance API available; showing local stats (24h usage {tok})', {
                    tok: fmtTokens(account.tokens_24h),
                  })}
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
                        {tr('{name}用量', '{name} Usage', { name: localizeWindowName(w.window_name, lang) })}
                      </span>
                      <span className={`tabular-nums font-semibold ${isClaudePool ? 'text-[#f0a58a]' : 'text-sky-400'}`}>
                        {fmtTokens(w.used_value)}
                      </span>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center justify-between gap-1 text-[10px] text-slate-500 tabular-nums">
                      <span>
                        {tr('新增+输出', 'New+Out')} <strong className={isDark ? 'text-slate-300' : 'text-slate-700'}>{fmtTokens(effTok)}</strong>
                        {hitRate !== undefined && (w.used_value ?? 0) > 0
                          ? tr(' · 缓存命中 {rate}%', ' · Cache {rate}%', { rate: hitRate })
                          : ''}
                        {reqs7d ? tr(' · {n}次', ' · {n} req', { n: reqs7d }) : ''}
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
                        ? tr('Gemini 5小时额度', 'Gemini 5h Quota')
                        : localizeWindowName(w.window_name, lang)}
                    </span>
                    <span className="tabular-nums font-medium">
                      {w.window_name === 'cash_balance' ? (
                        <span className="text-emerald-400">
                          {tr('剩 {val}', '{val} left', { val: fmtWindowValue(w.remaining_value, w.unit) })}
                        </span>
                      ) : w.unit === 'percent' ? (
                        (() => {
                          if (w.used_value === null || w.used_value === undefined) {
                            return (
                              <span className="text-rose-400">
                                {w.evidence_state === 'unknown'
                                  ? tr('已过期 / 待复测', 'Expired / Retry')
                                  : tr('数据未知', 'Unknown')}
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
                            <span
                              title={tr('已用 {used}% · 剩 {rem}%', 'Used {used}% · {rem}% left', {
                                used: w.used_value.toFixed(2),
                                rem: remPct.toFixed(2),
                              })}
                            >
                              {tr('已用 {used}%', 'Used {used}%', { used: w.used_value.toFixed(1) })} ·{' '}
                              <span className={remCls}>{tr('剩 {rem}%', '{rem}% left', { rem: remPct.toFixed(1) })}</span>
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
                          ? tr('官方CLI实测', 'Official CLI')
                          : sourceKindLabel(w.source_kind)}
                      </span>
                      {(() => {
                        const warnState = w.probe_warning?.evidence_state || w.evidence_state;
                        const wb = evidenceStateMeta(warnState);
                        return wb ? (
                          <span
                            className={`rounded border px-1 py-0.5 text-[10px] whitespace-nowrap ${wb.cls}`}
                            title={
                              localizeQuotaNote(w.probe_warning?.evidence_reason || w.evidence_reason, lang) ||
                              tr('已保留上次稳定读数', 'Retaining last stable reading')
                            }
                          >
                            {wb.label}
                          </span>
                        ) : null;
                      })()}
                      {w.burn_rate_per_hour !== null && w.burn_rate_per_hour > 0 && (
                        <span className="tabular-nums">
                          {tr('速率 {val}/h', 'Rate {val}/h', { val: fmtWindowValue(w.burn_rate_per_hour, w.unit) })}
                        </span>
                      )}
                      {w.extra?.tokens_7d > 0 && w.unit === 'percent' && (
                        <span className="tabular-nums text-slate-400">
                          {tr('近7天用量 {tok}', '7d {tok}', { tok: fmtTokens(w.extra.tokens_7d) })}
                        </span>
                      )}
                      {w.extra?.tokens_5h > 0 && w.unit === 'percent' && (
                        <span className="tabular-nums text-slate-400">
                          {tr('近5小时用量 {tok}', '5h {tok}', { tok: fmtTokens(w.extra.tokens_5h) })}
                        </span>
                      )}
                      {w.extra?.five_hour_disabled && (
                        <span className="rounded bg-rose-500/15 px-1 py-0.5 text-[10px] text-rose-400">
                          {tr('周额度用尽暂停', 'Paused (weekly cap)')}
                        </span>
                      )}
                      {w.extra?.five_hour_disabled === false &&
                        typeof w.extra?.five_hour_remaining_pct === 'number' && (
                          <span className="tabular-nums text-slate-400">
                            {tr('· 5小时剩 {pct}%', '· 5h {pct}% left', {
                              pct: Number(w.extra.five_hour_remaining_pct).toFixed(0),
                            })}
                          </span>
                        )}
                    </span>
                    <span
                      className="inline-flex items-center gap-1 tabular-nums"
                      title={
                        w.resets_at
                          ? tr('北京时间 {ts} 重置', 'Resets {ts} CST (UTC+8)', { ts: fmtResetBjt(w.resets_at, true) })
                          : undefined
                      }
                    >
                      {w.resets_at ? (
                        <>
                          <Clock className="h-3 w-3 shrink-0" />
                          {w.window_name === 'monthly_quota'
                            ? tr('{ts} · {cd}重置', '{ts} · resets {cd}', {
                                ts: fmtResetBjt(w.resets_at),
                                cd: fmtCountdown(w.resets_at),
                              })
                            : tr('{cd}重置', 'Resets {cd}', { cd: fmtCountdown(w.resets_at) })}
                        </>
                      ) : w.estimated_depletion_at ? (
                        <>{tr('预计 {cd}用完', 'Depletes {cd}', { cd: fmtCountdown(w.estimated_depletion_at) })}</>
                      ) : null}
                    </span>
                  </div>
                  {w.window_name === 'monthly_quota' &&
                    (Number(w.extra?.month_tokens || 0) > 0 || w.extra?.month_equiv_amount !== undefined) && (
                      <div className="flex flex-wrap items-center justify-between gap-1 text-[10px] text-slate-500 tabular-nums">
                        <span>
                          {tr('本月账本 {tok} · 等效 ', 'This month {tok} · equiv. ', {
                            tok: fmtTokens(Number(w.extra?.month_tokens || 0)),
                          })}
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
                        <span>{localizeQuotaNote(w.probe_warning.evidence_reason, lang)}</span>
                        {w.probe_warning.evidence_reason.includes('bl login') && (
                          <code className="ml-1.5 rounded bg-amber-500/15 px-1 py-0.5 font-mono text-[10px] text-amber-300">
                            bl login
                          </code>
                        )}
                      </div>
                    )}
                </div>
              );
            })
          )}
          {account.windows.some((w) => w.source_kind === 'local_estimate' && w.limit_value === null) && (
            <div className="text-[10px] text-slate-500">
              {tr(
                '平台未公开固定上限，当前仅统计实际用量，可点击右上角「校准」手动更新剩余比例',
                'No fixed cap published; showing local usage. Click Calibrate to enter remaining %.'
              )}
            </div>
          )}
        </div>
      </div>

      <div className={`mt-3 flex items-center justify-between border-t pt-2 text-[11px] text-slate-500 ${isDark ? 'border-slate-800/80' : 'border-slate-100'}`}>
        <span className="tabular-nums">{tr('近24小时: {tok}', '24h: {tok}', { tok: fmtTokens(account.tokens_24h) })}</span>
        <span>
          {isInactiveHist
            ? tr('已归档', 'Archived')
            : tr('更新于 {ago}', 'Updated {ago}', { ago: fmtRelativeAgo(latestObs) })}
        </span>
      </div>
    </div>
  );
};
