import React, { useEffect, useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { apiGet, isAbortError } from '../api';
import { agentLabel, fmtCost, fmtDateTime, fmtDuration, fmtTokens } from '../format';
import { useI18n } from '../i18n';
import { ModelItem } from '../types';

interface Props {
  startDate: string;
  endDate: string;
  selectedModelInitial?: string | null;
  refreshSeq: number;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
  onSelectTask: (taskId: string) => void;
}

interface ModelDetail {
  model: string;
  by_agent: { agent_id: string; agent_group: string; requests: number; tasks: number; total_tokens: number; cache_hit_rate: number; cost_usd: number }[];
  by_effort: { effort: string; requests: number; total_tokens: number }[];
  tasks: { task_id: string; title: string; agent_id: string; sub_agent_name: string | null; project_name: string; requests: number; total_tokens: number; cache_hit_rate: number; cost_usd: number; last_at: string }[];
}

export const ModelsView: React.FC<Props> = ({
  startDate,
  endDate,
  selectedModelInitial,
  refreshSeq,
  currency,
  fx,
  isDark,
  onSelectTask,
}) => {
  const { isEn, tr } = useI18n();
  const [models, setModels] = useState<ModelItem[]>([]);
  const [expanded, setExpanded] = useState<string | null>(selectedModelInitial || null);
  const [detail, setDetail] = useState<ModelDetail | null>(null);
  const [agentFilter, setAgentFilter] = useState('all');
  const zeroCash = currency === 'CNY' ? '¥0' : '$0';

  useEffect(() => {
    if (selectedModelInitial) setExpanded(selectedModelInitial);
  }, [selectedModelInitial]);

  useEffect(() => {
    const ac = new AbortController();
    apiGet<{ models: ModelItem[] }>(
      'api/v1/models',
      {
        start_date: startDate,
        end_date: endDate,
        agent: agentFilter,
      },
      { signal: ac.signal }
    )
      .then((res) => setModels(res.models))
      .catch((ex) => {
        if (!isAbortError(ex)) console.warn('[models]', ex);
      });
    return () => ac.abort();
  }, [startDate, endDate, agentFilter, refreshSeq]);

  useEffect(() => {
    if (!expanded) {
      setDetail(null);
      return;
    }
    const ac = new AbortController();
    apiGet<ModelDetail>(
      `api/v1/models/${encodeURIComponent(expanded)}`,
      {
        start_date: startDate,
        end_date: endDate,
      },
      { signal: ac.signal }
    )
      .then((res) => setDetail(res))
      .catch((ex) => {
        if (!isAbortError(ex)) console.warn('[model detail]', ex);
      });
    return () => ac.abort();
  }, [expanded, startDate, endDate, refreshSeq]);

  return (
    <div className="space-y-4">
      <div className={`flex flex-wrap items-center justify-between gap-2 rounded-xl border p-3 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-400">
          <span>
            {tr(
              '各模型用量汇总（点击任意模型查看分布与关联任务）',
              'Usage by model (click a row for breakdown & tasks)'
            )}
          </span>
          <span className="text-[11px] text-slate-500">
            <span className="text-amber-400">{tr('橙', 'Amber')}</span>={tr('API实付', 'API cash')} ·{' '}
            <span className="text-teal-300">{tr('青', 'Teal')}</span>={tr('赠金抵扣', 'Promo credit')} ·{' '}
            <span className="text-sky-400">{tr('蓝(~)', 'Sky(~)')}</span>={tr('订阅折算', 'Sub equiv.')}
          </span>
        </div>
        <select
          value={agentFilter}
          onChange={(e) => setAgentFilter(e.target.value)}
          className={`rounded-lg border px-2.5 py-1.5 text-xs ${isDark ? 'border-slate-700 bg-slate-950' : 'border-slate-300 bg-white'}`}
        >
          <option value="all">{tr('全部助手', 'All Agents')}</option>
          <option value="codex">Codex</option>
          <option value="antigravity">Antigravity</option>
          <option value="kimi">Kimi</option>
          <option value="hanako">Hanako</option>
          <option value="claude">Claude Code</option>
        </select>
      </div>

      <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs tabular-nums">
            <thead className={`border-b whitespace-nowrap ${isDark ? 'border-slate-800 text-slate-400' : 'border-slate-200 text-slate-500'}`}>
              <tr>
                <th className="py-2.5 pl-4 pr-3">{tr('模型', 'Model')}</th>
                <th className="py-2.5 px-2">{tr('使用助手', 'Agents')}</th>
                <th className="py-2.5 px-2 text-right">{tr('占比', 'Share')}</th>
                <th className="py-2.5 px-2 text-right">{tr('总 Token', 'Total Tokens')}</th>
                <th className="py-2.5 px-2 text-right">{tr('新输入 / 缓存 / 输出(思考)', 'Input / Cache / Output (Think)')}</th>
                <th className="py-2.5 px-2 text-right">{tr('缓存命中率', 'Cache Hit')}</th>
                <th className="py-2.5 px-2 text-right">{tr('平均耗时 / 速度', 'Latency / Speed')}</th>
                <th className="py-2.5 px-2 text-right">{tr('任务 / 请求', 'Tasks / Req')}</th>
                <th className="py-2.5 pl-2 pr-4 text-right">{tr('费用（实付 / 等效）', 'Cost (Cash / Equiv.)')}</th>
              </tr>
            </thead>
            <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
              {models.length === 0 ? (
                <tr>
                  <td colSpan={9} className="py-14 text-center text-slate-500">
                    {tr('所选时间范围暂无模型调用记录', 'No model usage in the selected date range')}
                  </td>
                </tr>
              ) : (
                models.map((m) => {
                  const isOpen = expanded === m.model;
                  return (
                    <React.Fragment key={m.model}>
                      <tr
                        onClick={() => setExpanded(isOpen ? null : m.model)}
                        className={`cursor-pointer transition ${
                          isOpen
                            ? isDark
                              ? 'bg-indigo-950/35'
                              : 'bg-indigo-50/70'
                            : isDark
                            ? 'hover:bg-slate-800/60'
                            : 'hover:bg-slate-50'
                        }`}
                      >
                        <td className="py-2.5 pl-4 pr-3 font-mono font-semibold">
                          <div className="inline-flex items-center gap-1.5">
                            {isOpen ? <ChevronDown className="h-3.5 w-3.5 text-indigo-400" /> : <ChevronRight className="h-3.5 w-3.5 text-slate-500" />}
                            <span>{m.model}</span>
                          </div>
                          {m.efforts.length > 0 && (
                            <div className="pl-5 text-[10px] font-sans text-violet-400">
                              {tr('档位', 'Effort')}: {m.efforts.join(' / ')}
                            </div>
                          )}
                        </td>
                        <td className="py-2.5 px-2">
                          <div className="flex flex-wrap gap-1">
                            {m.agents.map((ag) => (
                              <span key={ag} className={`rounded px-1.5 py-0.5 text-[10px] ${isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-100 text-slate-700'}`}>
                                {agentLabel(ag)}
                              </span>
                            ))}
                          </div>
                        </td>
                        <td className="py-2.5 px-2 text-right">{m.share_pct}%</td>
                        <td className="py-2.5 px-2 text-right font-semibold">{fmtTokens(m.total_tokens)}</td>
                        <td className="py-2.5 px-2 text-right whitespace-nowrap text-[11px]">
                          <span className="text-indigo-300">{fmtTokens(m.input_uncached)}</span> /{' '}
                          <span className="text-emerald-400">{fmtTokens(m.cache_read)}</span> /{' '}
                          <span className="text-cyan-400">{fmtTokens(m.output_total)}</span>
                          {m.reasoning_tokens > 0 && <span className="text-violet-400"> ({fmtTokens(m.reasoning_tokens)})</span>}
                        </td>
                        <td className="py-2.5 px-2 text-right">{m.cache_hit_rate}%</td>
                        <td className="py-2.5 px-2 text-right whitespace-nowrap text-slate-400">
                          {fmtDuration(m.avg_duration_ms)}
                          {m.avg_tps ? ` · ${m.avg_tps}t/s` : ''}
                        </td>
                        <td className="py-2.5 px-2 text-right text-slate-400">
                          {m.tasks} / {m.requests}
                        </td>
                        <td className="py-2.5 pl-2 pr-4 text-right whitespace-nowrap">
                          {m.billing_type === 'api' ? (
                            <span className="text-amber-400" title={tr('独立 API 实付', 'API cash spend')}>
                              {fmtCost(m.api_cost_usd ?? m.cost_usd, currency, fx)}
                            </span>
                          ) : m.billing_type === 'credit' ? (
                            <span
                              className="text-teal-300"
                              title={tr('订阅赠金池抵扣（独立实付 ¥0）', 'Covered by promo credit ({zero} cash)', {
                                zero: zeroCash,
                              })}
                            >
                              {tr('赠', 'Cr.')} {fmtCost(m.credit_covered_usd ?? m.cost_usd, currency, fx)}
                            </span>
                          ) : m.billing_type === 'mixed' ? (
                            <span
                              title={tr(
                                '橙=独立API实付 / 青=订阅赠金抵扣 / 蓝=订阅包月等效',
                                'Amber=API cash / Teal=Promo credit / Sky=Sub equiv.'
                              )}
                            >
                              {(m.api_cost_usd ?? 0) > 0 && (
                                <span className="text-amber-400">{fmtCost(m.api_cost_usd ?? 0, currency, fx)}</span>
                              )}
                              {(m.credit_covered_usd ?? 0) > 0 && (
                                <span className={(m.api_cost_usd ?? 0) > 0 ? 'ml-0.5 text-teal-300' : 'text-teal-300'}>
                                  {(m.api_cost_usd ?? 0) > 0 ? '+' : ''}
                                  {tr('赠', 'Cr.')}
                                  {fmtCost(m.credit_covered_usd ?? 0, currency, fx)}
                                </span>
                              )}
                              {(m.sub_equiv_usd ?? 0) > 0 && (
                                <span className="ml-0.5 text-sky-400">
                                  +~{fmtCost(m.sub_equiv_usd ?? 0, currency, fx)}
                                </span>
                              )}
                            </span>
                          ) : (
                            <span className="text-sky-400" title={tr('订阅包内等效 API 价值', 'Subscription equivalent API value')}>
                              ~{fmtCost(m.cost_usd, currency, fx)}
                            </span>
                          )}
                        </td>
                      </tr>

                      {isOpen && detail && detail.model === m.model && (
                        <tr>
                          <td colSpan={9} className={`p-4 ${isDark ? 'bg-slate-950/70' : 'bg-slate-50'}`}>
                            <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
                              <div className={`rounded-lg border p-3 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
                                <h4 className="mb-2 text-xs font-semibold text-slate-400">
                                  {tr('各助手调用分布', 'Breakdown by Agent')}
                                </h4>
                                <div className="space-y-2">
                                  {detail.by_agent.map((ba) => (
                                    <div key={ba.agent_id} className="flex items-center justify-between text-xs">
                                      <span className="font-medium">{agentLabel(ba.agent_id)}</span>
                                      <span className="text-slate-400">
                                        {fmtTokens(ba.total_tokens)} ·{' '}
                                        {isEn && ba.tasks === 1
                                          ? '1 task'
                                          : tr('{n}任务', '{n} tasks', { n: ba.tasks })}{' '}
                                        · {tr('命中{pct}%', '{pct}% hit', { pct: ba.cache_hit_rate })}
                                      </span>
                                    </div>
                                  ))}
                                </div>
                                {detail.by_effort.length > 0 && (
                                  <div className="mt-3 border-t border-slate-800 pt-2">
                                    <h5 className="mb-1.5 text-[11px] text-slate-500">
                                      {tr('推理强度分布', 'Reasoning Effort')}
                                    </h5>
                                    <div className="flex flex-wrap gap-1.5">
                                      {detail.by_effort.map((ef) => (
                                        <span key={ef.effort} className="rounded bg-violet-500/15 px-2 py-0.5 text-[10px] text-violet-300">
                                          {ef.effort}: {fmtTokens(ef.total_tokens)} ({tr('{n}次', '{n} req', { n: ef.requests })})
                                        </span>
                                      ))}
                                    </div>
                                  </div>
                                )}
                              </div>

                              <div className={`rounded-lg border p-3 lg:col-span-2 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
                                <h4 className="mb-2 text-xs font-semibold text-slate-400">
                                  {tr('调用过 {model} 的任务明细', 'Tasks Using {model}', { model: m.model })}
                                </h4>
                                <div className="max-h-64 space-y-1.5 overflow-y-auto">
                                  {detail.tasks.map((t) => (
                                    <button
                                      key={t.task_id}
                                      type="button"
                                      onClick={() => onSelectTask(t.task_id)}
                                      className={`flex w-full items-center justify-between rounded-md px-2.5 py-1.5 text-left text-xs transition ${
                                        isDark ? 'hover:bg-slate-800' : 'hover:bg-slate-100'
                                      }`}
                                    >
                                      <div className="min-w-0 flex-1 pr-2">
                                        <span className="mr-1.5 rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300">
                                          {agentLabel(t.agent_id)}
                                        </span>
                                        <span className="truncate font-medium">{t.title}</span>
                                      </div>
                                      <div className="shrink-0 text-right text-slate-400">
                                        <strong className={isDark ? 'text-slate-100' : 'text-slate-900'}>{fmtTokens(t.total_tokens)}</strong>
                                        {' · '}
                                        {fmtCost(t.cost_usd, currency, fx)}
                                        {' · '}
                                        {fmtDateTime(t.last_at)}
                                      </div>
                                    </button>
                                  ))}
                                </div>
                              </div>
                            </div>
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};
