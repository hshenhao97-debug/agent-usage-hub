import React, { useEffect, useState } from 'react';
import { AlertCircle, ExternalLink, X } from 'lucide-react';
import { apiGet } from '../api';
import { agentLabel, categoryLabel, fmtCost, fmtDateTime, fmtDuration, fmtTokens } from '../format';
import { useI18n } from '../i18n';
import { ErrorEventsResponse } from '../types';

interface Props {
  open: boolean;
  startDate: string;
  endDate: string;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
  onClose: () => void;
  onSelectTask: (taskId: string) => void;
}

export const ErrorEventsModal: React.FC<Props> = ({
  open,
  startDate,
  endDate,
  currency,
  fx,
  isDark,
  onClose,
  onSelectTask,
}) => {
  const { tr } = useI18n();
  const [data, setData] = useState<ErrorEventsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [agentFilter, setAgentFilter] = useState('all');
  const [statusFilter, setStatusFilter] = useState('all');

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoading(true);
    apiGet<ErrorEventsResponse>('api/v1/errors', {
      start_date: startDate,
      end_date: endDate,
      agent: agentFilter,
      status: statusFilter,
      limit: 150,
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
  }, [open, startDate, endDate, agentFilter, statusFilter]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;

  const statusLabel = (s: string) =>
    s === 'aborted' ? tr('已中断', 'Aborted') : s === 'error' ? tr('报错', 'Error') : s;

  const selCls = `rounded-lg border px-2 py-1 text-xs ${
    isDark ? 'border-slate-700 bg-slate-950 text-slate-200' : 'border-slate-300 bg-white text-slate-800'
  }`;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-3 backdrop-blur-[2px] sm:p-5"
      onClick={onClose}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[88vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border shadow-2xl ${
          isDark ? 'border-slate-700 bg-slate-900 text-slate-100' : 'border-slate-200 bg-white text-slate-900'
        }`}
      >
        {/* Modal Header */}
        <div className={`flex flex-wrap items-center justify-between gap-2 border-b px-5 py-3.5 ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
          <div className="flex items-center gap-2.5">
            <AlertCircle className="h-5 w-5 text-rose-400" />
            <div>
              <h3 className="text-sm font-bold">
                {tr('异常与中断请求明细', 'Errors & Aborted Requests')}
                {data && (
                  <span className="ml-2 rounded bg-rose-500/20 px-1.5 py-0.5 text-xs font-semibold text-rose-400 tabular-nums">
                    {tr('共 {n} 条', '{n} total', { n: data.total_errors.toLocaleString() })}
                  </span>
                )}
              </h3>
              <p className="text-[11px] text-slate-400">
                {data ? `${data.range.start_date} ~ ${data.range.end_date}` : `${startDate} ~ ${endDate}`}
                {data && data.total_wasted_tokens > 0
                  ? tr(' · 已产生 Token {tok} ({cost})', ' · {tok} tokens ({cost})', {
                      tok: fmtTokens(data.total_wasted_tokens),
                      cost: fmtCost(data.total_cost_usd, currency, fx),
                    })
                  : ''}
                {tr(' · 点击任意一行查看对应任务详情', ' · Click any row to inspect the task')}
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <select
              value={agentFilter}
              onChange={(e) => setAgentFilter(e.target.value)}
              aria-label={tr('筛选助手', 'Filter by agent')}
              className={selCls}
            >
              <option value="all">{tr('全部助手', 'All Agents')}</option>
              <option value="antigravity">Antigravity</option>
              <option value="hanako">Hanako</option>
              <option value="codex">Codex</option>
              <option value="kimi">Kimi</option>
              <option value="claude">Claude Code</option>
            </select>
            <select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              aria-label={tr('筛选状态', 'Filter by status')}
              className={selCls}
            >
              <option value="all">{tr('全部状态', 'All Statuses')}</option>
              <option value="error">{tr('仅报错', 'Errors Only')}</option>
              <option value="aborted">{tr('仅已中断', 'Aborted Only')}</option>
            </select>
            <button
              type="button"
              onClick={onClose}
              className={`rounded-lg p-1.5 transition ${isDark ? 'hover:bg-slate-800' : 'hover:bg-slate-100'}`}
              title={tr('关闭 (ESC)', 'Close (Esc)')}
              aria-label={tr('关闭', 'Close')}
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Body */}
        <div className="flex-1 space-y-4 overflow-y-auto p-5">
          {loading && !data ? (
            <div className="py-16 text-center text-xs text-slate-400">{tr('正在加载异常详情...', 'Loading error events...')}</div>
          ) : !data || data.total_errors === 0 ? (
            <div className="py-16 text-center text-sm text-emerald-400">
              {tr('所选时段及筛选条件下无异常请求记录', 'No error or aborted requests for the selected range and filters.')}
            </div>
          ) : (
            <>
              {/* Root-Cause Clusters */}
              <div>
                <div className="mb-2 text-xs font-semibold text-slate-400">
                  {tr('按错误原因汇总（前 {n} 项）', 'Grouped by Root Cause (Top {n})', {
                    n: data.summary_groups.length,
                  })}
                </div>
                <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
                  {data.summary_groups.map((g, idx) => (
                    <div
                      key={`${g.agent_group}-${g.model}-${idx}`}
                      className={`rounded-lg border p-2.5 text-xs ${
                        isDark ? 'border-rose-500/25 bg-slate-950/70' : 'border-rose-200 bg-rose-50/40'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${isDark ? 'bg-slate-800 text-slate-200' : 'bg-slate-200 text-slate-800'}`}>
                            {agentLabel(g.agent_group)}
                          </span>
                          <span className="font-mono text-[11px] text-indigo-300">{g.model}</span>
                          <span className={`rounded px-1.5 py-0.5 text-[10px] ${g.status === 'aborted' ? 'bg-amber-500/20 text-amber-300' : 'bg-rose-500/20 text-rose-400'}`}>
                            {statusLabel(g.status)}
                          </span>
                        </div>
                        <span className="shrink-0 font-bold text-rose-400 tabular-nums">× {g.count.toLocaleString()}</span>
                      </div>
                      <div
                        className={`mt-1.5 break-all font-mono text-[11px] leading-relaxed ${isDark ? 'text-slate-300' : 'text-slate-700'}`}
                        title={g.reason}
                      >
                        {g.reason}
                      </div>
                      <div className="mt-1 flex items-center justify-between text-[10px] text-slate-500 tabular-nums">
                        <span>{tr('最近 {ts}', 'Last {ts}', { ts: fmtDateTime(g.latest_at) })}</span>
                        <span>
                          {g.wasted_tokens > 0
                            ? tr('耗 {tok} · {cost}', '{tok} · {cost}', {
                                tok: fmtTokens(g.wasted_tokens),
                                cost: fmtCost(g.cost_usd, currency, fx),
                              })
                            : tr('未扣费 (0 Token)', 'Unbilled (0 tokens)')}
                        </span>
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              {/* Event List */}
              <div>
                <div className="mb-2 flex items-center justify-between text-xs text-slate-400">
                  <span className="font-semibold">
                    {tr('逐条异常请求（最新 {n} 条）', 'Error Event Log (Latest {n})', { n: data.events.length })}
                  </span>
                  {loading && <span>{tr('刷新中...', 'Refreshing...')}</span>}
                </div>
                <div className={`overflow-x-auto rounded-xl border ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                  <table className="w-full text-left text-xs tabular-nums">
                    <thead className={`border-b ${isDark ? 'border-slate-800 bg-slate-950/70 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                      <tr>
                        <th className="py-2 pl-3 pr-2">{tr('时间', 'Time')}</th>
                        <th className="py-2 px-2">{tr('助手 / 任务', 'Agent / Task')}</th>
                        <th className="py-2 px-2">{tr('模型 / 类别', 'Model / Type')}</th>
                        <th className="py-2 px-2">{tr('状态与原因', 'Status & Reason')}</th>
                        <th className="py-2 px-2 text-right">{tr('耗时', 'Latency')}</th>
                        <th className="py-2 pl-2 pr-3 text-right">{tr('Token / 费用', 'Tokens / Cost')}</th>
                      </tr>
                    </thead>
                    <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
                      {data.events.map((ev) => (
                        <tr
                          key={ev.event_id}
                          onClick={() => {
                            onClose();
                            onSelectTask(ev.task_id);
                          }}
                          className={`cursor-pointer transition ${isDark ? 'hover:bg-slate-800/60' : 'hover:bg-slate-50'}`}
                        >
                          <td className="py-2 pl-3 pr-2 whitespace-nowrap text-slate-400">{fmtDateTime(ev.occurred_at)}</td>
                          <td className="max-w-[200px] py-2 px-2">
                            <div className="flex items-center gap-1">
                              <span className="font-medium">{agentLabel(ev.agent_id)}</span>
                              {ev.sub_agent_name && <span className="text-[10px] text-amber-400">· {ev.sub_agent_name}</span>}
                              <ExternalLink className="ml-auto h-3 w-3 shrink-0 text-slate-500" />
                            </div>
                            <div className="truncate text-[11px] text-slate-400" title={ev.task_title}>
                              {ev.task_title}
                            </div>
                          </td>
                          <td className="py-2 px-2 whitespace-nowrap">
                            <div className="font-mono text-indigo-300">{ev.model}</div>
                            <div className="text-[10px] text-slate-500">{categoryLabel(ev.call_category)}</div>
                          </td>
                          <td className="max-w-[340px] py-2 px-2">
                            <span
                              className={`mr-1.5 inline-block rounded px-1.5 py-0.5 text-[10px] font-medium ${
                                ev.status === 'aborted' ? 'bg-amber-500/20 text-amber-300' : 'bg-rose-500/20 text-rose-400'
                              }`}
                            >
                              {statusLabel(ev.status)}
                            </span>
                            <span className={`break-all font-mono text-[11px] ${isDark ? 'text-slate-300' : 'text-slate-700'}`}>
                              {ev.error_message || ev.stop_reason || tr('未记录具体报错正文', 'No error details recorded')}
                            </span>
                          </td>
                          <td className="py-2 px-2 text-right whitespace-nowrap text-slate-400">{fmtDuration(ev.duration_ms)}</td>
                          <td className="py-2 pl-2 pr-3 text-right whitespace-nowrap">
                            <div>{ev.total_tokens > 0 ? fmtTokens(ev.total_tokens) : '0'}</div>
                            {ev.cost_usd > 0 && (
                              <div className={`text-[10px] ${ev.pricing_tier === 'subscription_equiv' ? 'text-sky-400' : 'text-amber-400'}`}>
                                {ev.pricing_tier === 'subscription_equiv' ? '~' : ''}
                                {fmtCost(ev.cost_usd, currency, fx)}
                              </div>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
