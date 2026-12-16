import React, { useEffect, useState } from 'react';
import { AlertCircle, ExternalLink, X } from 'lucide-react';
import { apiGet } from '../api';
import { agentLabel, categoryLabel, fmtCost, fmtDateTime, fmtDuration, fmtTokens } from '../format';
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
                异常与中断请求明细
                {data && (
                  <span className="ml-2 rounded bg-rose-500/20 px-1.5 py-0.5 text-xs font-semibold text-rose-400 tabular-nums">
                    共 {data.total_errors.toLocaleString()} 条
                  </span>
                )}
              </h3>
              <p className="text-[11px] text-slate-400">
                {data ? `${data.range.start_date} ~ ${data.range.end_date}` : `${startDate} ~ ${endDate}`}
                {data && data.total_wasted_tokens > 0
                  ? ` · 已产生 Token ${fmtTokens(data.total_wasted_tokens)} (${fmtCost(data.total_cost_usd, currency, fx)})`
                  : ''}
                {' · 点击任意一行查看对应任务详情'}
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <select value={agentFilter} onChange={(e) => setAgentFilter(e.target.value)} className={selCls}>
              <option value="all">全部助手</option>
              <option value="antigravity">Antigravity</option>
              <option value="hanako">Hanako</option>
              <option value="codex">Codex</option>
              <option value="kimi">Kimi</option>
              <option value="claude">Claude Code</option>
            </select>
            <select value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)} className={selCls}>
              <option value="all">全部状态</option>
              <option value="error">仅报错</option>
              <option value="aborted">仅已中断</option>
            </select>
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

        {/* Body */}
        <div className="flex-1 space-y-4 overflow-y-auto p-5">
          {loading && !data ? (
            <div className="py-16 text-center text-xs text-slate-400">正在加载异常详情...</div>
          ) : !data || data.total_errors === 0 ? (
            <div className="py-16 text-center text-sm text-emerald-400">所选时段及筛选条件下无异常请求记录</div>
          ) : (
            <>
              {/* Root-Cause Clusters */}
              <div>
                <div className="mb-2 text-xs font-semibold text-slate-400">按错误原因汇总（前 {data.summary_groups.length} 项）</div>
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
                            {g.status === 'aborted' ? '已中断' : g.status === 'error' ? '报错' : g.status}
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
                        <span>最近 {fmtDateTime(g.latest_at)}</span>
                        <span>
                          {g.wasted_tokens > 0 ? `耗 ${fmtTokens(g.wasted_tokens)} · ${fmtCost(g.cost_usd, currency, fx)}` : '未扣费 (0 Token)'}
                        </span>
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              {/* Event List */}
              <div>
                <div className="mb-2 flex items-center justify-between text-xs text-slate-400">
                  <span className="font-semibold">逐条异常请求（最新 {data.events.length} 条）</span>
                  {loading && <span>刷新中...</span>}
                </div>
                <div className={`overflow-x-auto rounded-xl border ${isDark ? 'border-slate-800' : 'border-slate-200'}`}>
                  <table className="w-full text-left text-xs tabular-nums">
                    <thead className={`border-b ${isDark ? 'border-slate-800 bg-slate-950/70 text-slate-400' : 'border-slate-200 bg-slate-50 text-slate-500'}`}>
                      <tr>
                        <th className="py-2 pl-3 pr-2">时间</th>
                        <th className="py-2 px-2">助手 / 任务</th>
                        <th className="py-2 px-2">模型 / 类别</th>
                        <th className="py-2 px-2">状态与原因</th>
                        <th className="py-2 px-2 text-right">耗时</th>
                        <th className="py-2 pl-2 pr-3 text-right">Token / 费用</th>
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
                              {ev.status === 'aborted' ? '已中断' : ev.status === 'error' ? '报错' : ev.status}
                            </span>
                            <span className={`break-all font-mono text-[11px] ${isDark ? 'text-slate-300' : 'text-slate-700'}`}>
                              {ev.error_message || ev.stop_reason || '未记录具体报错正文'}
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
