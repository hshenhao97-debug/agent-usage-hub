import React, { useEffect, useMemo, useState } from 'react';
import { FolderKanban, Search, X } from 'lucide-react';
import { apiGet, isAbortError } from '../api';
import { agentLabel, fmtCost, fmtDateTime, fmtTokens } from '../format';
import { useI18n } from '../i18n';
import { localizeProjectName } from '../i18n/backendText';
import { ProjectItem } from '../types';
import { fuzzyMatchScore } from '../utils/fuzzySearch';
import { useSmartSearch } from '../utils/useSmartSearch';

interface Props {
  startDate: string;
  endDate: string;
  refreshSeq: number;
  currency: 'CNY' | 'USD';
  fx: number;
  isDark: boolean;
  onSelectProject: (projectName: string) => void;
}

export const ProjectsView: React.FC<Props> = ({
  startDate,
  endDate,
  refreshSeq,
  currency,
  fx,
  isDark,
  onSelectProject,
}) => {
  const { lang, tr } = useI18n();
  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const smartSearch = useSmartSearch('', { debounceMs: 250, blockSingleAscii: false });

  useEffect(() => {
    const ac = new AbortController();
    apiGet<{ projects: ProjectItem[] }>(
      'api/v1/projects',
      {
        start_date: startDate,
        end_date: endDate,
      },
      { signal: ac.signal }
    )
      .then((res) => setProjects(res.projects))
      .catch((ex) => {
        if (!isAbortError(ex)) console.warn('[projects]', ex);
      });
    return () => ac.abort();
  }, [startDate, endDate, refreshSeq]);

  const filteredProjects = useMemo(() => {
    const q = smartSearch.committed.trim();
    if (!q) return projects;
    return projects
      .map((p) => ({
        p,
        score: fuzzyMatchScore(q, [
          p.project_name,
          localizeProjectName(p.project_name, lang),
          p.workspace_path,
          ...p.agents,
          ...p.agents.map(agentLabel),
          ...p.models,
        ]),
      }))
      .filter((x) => x.score > 0)
      .sort((a, b) => b.score - a.score || b.p.total_tokens - a.p.total_tokens)
      .map((x) => x.p);
  }, [projects, smartSearch.committed, lang]);

  return (
    <div className={`overflow-hidden rounded-xl border ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
      <div className={`flex flex-wrap items-center justify-between gap-2 border-b px-4 py-3 ${isDark ? 'border-slate-800' : 'border-slate-100'}`}>
        <div className="flex items-center gap-2 text-sm font-semibold">
          <FolderKanban className="h-4 w-4 text-indigo-400" />
          <span>{tr('按工作目录汇总（跨助手投入）', 'By Workspace (Cross-Agent)')}</span>
          <span className="text-xs font-normal text-slate-400">
            {smartSearch.committed.trim()
              ? `${filteredProjects.length} / ${projects.length}`
              : tr('{n} 项', '{n} items', { n: projects.length })}
          </span>
        </div>
        <div className="relative w-full sm:w-80">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
          <input
            type="text"
            {...smartSearch.inputProps}
            placeholder={tr('搜索目录名、路径或模型（支持空格多词）...', 'Search workspace, path, or model...')}
            className={`w-full rounded-lg border py-1.5 pl-8 pr-7 text-xs outline-none ${
              isDark
                ? 'border-slate-700 bg-slate-950/80 text-slate-100 placeholder:text-slate-500 focus:border-indigo-500'
                : 'border-slate-200 bg-slate-50 text-slate-900 placeholder:text-slate-400 focus:border-indigo-500'
            }`}
          />
          {smartSearch.draft && (
            <button
              type="button"
              onClick={() => smartSearch.clear()}
              aria-label={tr('清空搜索', 'Clear search')}
              className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-200"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs tabular-nums">
          <thead className={`border-b whitespace-nowrap ${isDark ? 'border-slate-800 text-slate-400' : 'border-slate-200 text-slate-500'}`}>
            <tr>
              <th className="py-2.5 pl-4 pr-3">{tr('工作目录', 'Workspace')}</th>
              <th className="py-2.5 px-2">{tr('使用助手', 'Agents')}</th>
              <th className="py-2.5 px-2">{tr('常用模型', 'Models')}</th>
              <th className="py-2.5 px-2 text-right">{tr('占比', 'Share')}</th>
              <th className="py-2.5 px-2 text-right">{tr('任务 / 请求', 'Tasks / Req')}</th>
              <th className="py-2.5 px-2 text-right">{tr('总消耗 Token', 'Total Tokens')}</th>
              <th className="py-2.5 px-2 text-right">{tr('缓存命中率', 'Cache Hit')}</th>
              <th className="py-2.5 px-2 text-right">{tr('等效费用', 'Equiv. Cost')}</th>
              <th className="py-2.5 pl-2 pr-4 text-right">{tr('最近活动', 'Last Active')}</th>
            </tr>
          </thead>
          <tbody className={`divide-y ${isDark ? 'divide-slate-800/70' : 'divide-slate-100'}`}>
            {filteredProjects.length === 0 ? (
              <tr>
                <td colSpan={9} className="py-14 text-center text-slate-500">
                  {smartSearch.committed.trim()
                    ? tr('无匹配的项目 / 工作区', 'No matching projects or workspaces')
                    : tr('暂无项目工作区数据', 'No workspace data yet')}
                </td>
              </tr>
            ) : (
              filteredProjects.map((p) => (
                <tr
                  key={p.project_name}
                  onClick={() => onSelectProject(p.project_name)}
                  className={`cursor-pointer transition ${isDark ? 'hover:bg-slate-800/60' : 'hover:bg-slate-50'}`}
                >
                  <td className="max-w-[260px] py-2.5 pl-4 pr-3">
                    <div className="truncate font-semibold">{localizeProjectName(p.project_name, lang)}</div>
                    {p.workspace_path && (
                      <div className="truncate text-[10px] text-slate-500" title={p.workspace_path}>
                        {p.workspace_path}
                      </div>
                    )}
                  </td>
                  <td className="py-2.5 px-2">
                    <div className="flex flex-wrap gap-1">
                      {p.agents.map((a) => (
                        <span key={a} className={`rounded px-1.5 py-0.5 text-[10px] ${isDark ? 'bg-slate-800 text-slate-300' : 'bg-slate-100 text-slate-700'}`}>
                          {agentLabel(a)}
                        </span>
                      ))}
                    </div>
                  </td>
                  <td className="max-w-[200px] py-2.5 px-2">
                    <div className="flex flex-wrap gap-1">
                      {p.models.slice(0, 3).map((m) => (
                        <span key={m} className="rounded bg-indigo-500/15 px-1.5 py-0.5 font-mono text-[10px] text-indigo-300">
                          {m}
                        </span>
                      ))}
                    </div>
                  </td>
                  <td className="py-2.5 px-2 text-right">{p.share_pct}%</td>
                  <td className="py-2.5 px-2 text-right text-slate-400">
                    {p.tasks} / {p.requests}
                  </td>
                  <td className="py-2.5 px-2 text-right font-semibold">{fmtTokens(p.total_tokens)}</td>
                  <td className="py-2.5 px-2 text-right text-emerald-400">{p.cache_hit_rate}%</td>
                  <td className="py-2.5 px-2 text-right text-amber-400">{fmtCost(p.cost_usd, currency, fx)}</td>
                  <td className="py-2.5 pl-2 pr-4 text-right whitespace-nowrap text-slate-400">
                    {fmtDateTime(p.last_at)}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};
