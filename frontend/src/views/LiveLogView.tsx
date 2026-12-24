import React, { useEffect, useState } from 'react';
import { Pause, Play } from 'lucide-react';
import { apiGet, isAbortError } from '../api';
import { agentLabel, categoryLabel, fmtCost, fmtDateTime, fmtDuration, fmtTokens } from '../format';
import { useI18n } from '../i18n';
import { LiveEventItem } from '../types';

interface Props {
  refreshSeq: number;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
  onSelectTask: (taskId: string) => void;
}

export const LiveLogView: React.FC<Props> = ({ refreshSeq, currency, fx, isDark, onSelectTask }) => {
  const { tr } = useI18n();
  const [events, setEvents] = useState<LiveEventItem[]>([]);
  const [paused, setPaused] = useState(false);
  const [agent, setAgent] = useState('all');
  const [category, setCategory] = useState('all');

  useEffect(() => {
    if (paused) return;
    const ac = new AbortController();
    apiGet<{ events: LiveEventItem[] }>(
      'api/v1/live',
      {
        limit: 120,
        agent,
        category,
      },
      { signal: ac.signal }
    )
      .then((res) => setEvents(res.events))
      .catch((ex) => {
        if (!isAbortError(ex)) console.warn('[live]', ex);
      });
    return () => ac.abort();
  }, [refreshSeq, paused, agent, category]);

  const selCls = `rounded-lg border px-2.5 py-1.5 text-xs ${
    isDark ? 'border-slate-700 bg-slate-950 text-slate-100' : 'border-slate-300 bg-white text-slate-800'
  }`;

  return (
    <div className="space-y-4">
      <div className={`flex flex-wrap items-center justify-between gap-2 rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-semibold">{tr('实时调用流水', 'Live Event Stream')}</span>
          <select value={agent} onChange={(e) => setAgent(e.target.value)} className={selCls}>
            <option value="all">{tr('全部助手', 'All Agents')}</option>
            <option value="codex">Codex</option>
            <option value="antigravity">Antigravity</option>
            <option value="kimi">Kimi</option>
            <option value="hanako">Hanako</option>
            <option value="claude">Claude Code</option>
          </select>
          <select value={category} onChange={(e) => setCategory(e.target.value)} className={selCls}>
            <option value="all">{tr('全部调用类别', 'All Categories')}</option>
            <option value="conversation">{tr('主对话', 'Conversation')}</option>
            <option value="subagent">{tr('子任务', 'Subagent')}</option>
            <option value="compaction">{tr('上下文压缩', 'Compaction')}</option>
            <option value="automation">{tr('后台巡检', 'Automation')}</option>
            <option value="auxiliary">{tr('系统辅助', 'Auxiliary')}</option>
          </select>
        </div>

        <button
          type="button"
          onClick={() => setPaused((v) => !v)}
          className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium whitespace-nowrap ${
            paused ? 'bg-amber-500/20 text-amber-300' : 'bg-emerald-500/20 text-emerald-400'
          }`}
        >
          {paused ? <Play className="h-3.5 w-3.5" /> : <Pause className="h-3.5 w-3.5" />}
          {paused ? tr('已暂停更新', 'Paused') : tr('实时更新中', 'Live')}
        </button>
      </div>

      <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs tabular-nums">
            <thead className={`border-b whitespace-nowrap ${isDark ? 'border-slate-800 text-slate-400' : 'border-slate-200 text-slate-500'}`}>
              <tr>
                <th className="py-2.5 pl-4 pr-2">{tr('时间', 'Time')}</th>
                <th className="py-2.5 px-2">{tr('助手 / 角色', 'Agent / Role')}</th>
                <th className="py-2.5 px-2">{tr('任务', 'Task')}</th>
                <th className="py-2.5 px-2">{tr('模型 / 档位', 'Model / Effort')}</th>
                <th className="py-2.5 px-2">{tr('类别', 'Category')}</th>
                <th className="py-2.5 px-2 text-right">{tr('新输入', 'Input')}</th>
                <th className="py-2.5 px-2 text-right">{tr('缓存读', 'Cache Read')}</th>
                <th className="py-2.5 px-2 text-right">{tr('输出(思考)', 'Output (Think)')}</th>
                <th className="py-2.5 px-2 text-right">{tr('缓存命中率', 'Cache Hit')}</th>
                <th className="py-2.5 px-2 text-right">{tr('耗时 / 生成速度', 'Latency / TPS')}</th>
                <th className="py-2.5 px-2">{tr('工具 / 状态', 'Tools / Status')}</th>
                <th className="py-2.5 pl-2 pr-4 text-right">{tr('费用', 'Cost')}</th>
              </tr>
            </thead>
            <tbody className={`divide-y ${isDark ? 'divide-slate-800/60' : 'divide-slate-100'}`}>
              {events.map((e) => (
                <tr
                  key={e.event_id}
                  onClick={() => onSelectTask(e.task_id)}
                  className={`cursor-pointer transition ${isDark ? 'hover:bg-slate-800/60' : 'hover:bg-slate-50'}`}
                >
                  <td className="py-2 pl-4 pr-2 whitespace-nowrap text-slate-400">{fmtDateTime(e.occurred_at)}</td>
                  <td className="py-2 px-2 whitespace-nowrap">
                    <span className="font-medium">{agentLabel(e.agent_id)}</span>
                    {e.sub_agent_name && <span className="ml-1 text-[10px] text-amber-400">· {e.sub_agent_name}</span>}
                  </td>
                  <td className="max-w-[200px] truncate py-2 px-2" title={e.task_title}>
                    {e.task_title}
                  </td>
                  <td className="py-2 px-2 whitespace-nowrap font-mono">
                    <span className="text-indigo-300">{e.model}</span>
                    {e.thinking_effort && (
                      <span className="ml-1 rounded bg-violet-500/20 px-1 py-0.5 font-sans text-[10px] text-violet-300">
                        {e.thinking_effort}
                      </span>
                    )}
                  </td>
                  <td className="py-2 px-2 whitespace-nowrap text-slate-400">{categoryLabel(e.call_category)}</td>
                  <td className="py-2 px-2 text-right text-indigo-300">{fmtTokens(e.input_uncached)}</td>
                  <td className="py-2 px-2 text-right text-emerald-400">{fmtTokens(e.cache_read)}</td>
                  <td className="py-2 px-2 text-right text-cyan-400">
                    {fmtTokens(e.output_total)}
                    {e.reasoning_tokens > 0 && <span className="text-violet-400"> ({fmtTokens(e.reasoning_tokens)})</span>}
                  </td>
                  <td className="py-2 px-2 text-right">{e.cache_hit_rate}%</td>
                  <td
                    className="py-2 px-2 text-right whitespace-nowrap text-slate-400"
                    title={e.duration_quality === 'estimated' ? tr('估算耗时', 'Estimated latency') : undefined}
                  >
                    {e.duration_quality === 'estimated' && e.duration_ms ? '~' : ''}
                    {fmtDuration(e.duration_ms)}
                    {e.decode_tps ? <span className="ml-1 text-[10px]">{e.decode_tps} tok/s</span> : null}
                  </td>
                  <td className="max-w-[140px] truncate py-2 px-2 text-[11px] text-slate-400">
                    {e.tool_names.length > 0
                      ? e.tool_names.slice(0, 2).join(', ')
                      : e.status === 'error'
                      ? tr('失败', 'Error')
                      : e.status === 'aborted'
                      ? tr('已中断', 'Aborted')
                      : e.stop_reason === 'stop' || e.stop_reason === 'end_turn' || e.status === 'ok'
                      ? tr('正常完成', 'Completed')
                      : e.stop_reason === 'tool_calls' || e.stop_reason === 'tool_use'
                      ? tr('调用工具', 'Tool call')
                      : e.stop_reason === 'length' || e.stop_reason === 'max_tokens'
                      ? tr('达到长度上限', 'Max tokens')
                      : e.stop_reason || e.status}
                  </td>
                  <td className={`py-2 pl-2 pr-4 text-right whitespace-nowrap ${e.pricing_tier === 'subscription_equiv' ? 'text-sky-400' : 'text-amber-400'}`}>
                    {e.pricing_tier === 'subscription_equiv' ? '~' : ''}
                    {fmtCost(e.cost_usd, currency, fx)}
                    {e.pricing_tier === 'off_peak' && (
                      <span className="ml-1 text-[9px] text-emerald-400">{tr('错峰', 'Off-peak')}</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};
