import React, { useMemo, useState } from 'react';
import { fmtCost, fmtExact, fmtTokens } from '../format';
import { useI18n } from '../i18n';

interface HeatmapDay {
  date: string;
  total_tokens: number;
  cost_usd: number;
  requests: number;
  level: number;
}

interface Props {
  days: HeatmapDay[];
  currency: 'CNY' | 'USD';
  fx: number;
  spanDays: number;
  onSpanChange: (d: number) => void;
  onSelectDate?: (date: string) => void;
  isDark: boolean;
}

export const HeatmapGrid: React.FC<Props> = ({
  days,
  currency,
  fx,
  spanDays,
  onSpanChange,
  onSelectDate,
  isDark,
}) => {
  const { lang, tr } = useI18n();
  const [metric, setMetric] = useState<'tokens' | 'cost' | 'requests'>('tokens');
  const [hovered, setHovered] = useState<HeatmapDay | null>(null);

  // Re-bucket levels dynamically when switching metric
  const { weeks, monthLabels } = useMemo(() => {
    if (!days.length) return { weeks: [] as (HeatmapDay | null)[][], monthLabels: [] as { col: number; text: string }[] };
    const vals = days
      .map((d) => (metric === 'tokens' ? d.total_tokens : metric === 'cost' ? d.cost_usd : d.requests))
      .filter((v) => v > 0)
      .sort((a, b) => a - b);
    const q1 = vals[Math.floor(vals.length * 0.25)] || 1;
    const q2 = vals[Math.floor(vals.length * 0.5)] || 2;
    const q3 = vals[Math.floor(vals.length * 0.75)] || 3;

    const enriched = days.map((d) => {
      const v = metric === 'tokens' ? d.total_tokens : metric === 'cost' ? d.cost_usd : d.requests;
      const level = v <= 0 ? 0 : v <= q1 ? 1 : v <= q2 ? 2 : v <= q3 ? 3 : 4;
      return { ...d, level };
    });

    const firstWeekday = new Date(enriched[0].date + 'T00:00:00').getDay(); // 0=Sun
    const padded: (HeatmapDay | null)[] = Array(firstWeekday).fill(null).concat(enriched);
    const cols: (HeatmapDay | null)[][] = [];
    for (let i = 0; i < padded.length; i += 7) {
      cols.push(padded.slice(i, i + 7));
    }

    const mLabels: { col: number; text: string }[] = [];
    let lastMonth = '';
    cols.forEach((col, idx) => {
      const valid = col.find((c) => c !== null);
      if (valid) {
        const ym = valid.date.slice(0, 7);
        if (ym !== lastMonth) {
          lastMonth = ym;
          const mLabel =
            lang === 'en'
              ? new Date(valid.date + 'T00:00:00').toLocaleString('en-US', { month: 'short' })
              : `${parseInt(valid.date.slice(5, 7), 10)}月`;
          mLabels.push({ col: idx, text: mLabel });
        }
      }
    });
    return { weeks: cols, monthLabels: mLabels };
  }, [days, metric, lang]);

  const cellColor = (lvl: number) => {
    if (isDark) {
      return [
        'bg-slate-800/80 border-slate-800',
        'bg-emerald-950 border-emerald-900',
        'bg-emerald-800 border-emerald-700',
        'bg-emerald-600 border-emerald-500',
        'bg-emerald-400 border-emerald-300',
      ][lvl] || 'bg-slate-800/80';
    }
    return [
      'bg-slate-100 border-slate-200',
      'bg-emerald-100 border-emerald-200',
      'bg-emerald-300 border-emerald-400',
      'bg-emerald-500 border-emerald-600',
      'bg-emerald-700 border-emerald-800',
    ][lvl] || 'bg-slate-100';
  };

  return (
    <div className={`rounded-xl border p-4 ${isDark ? 'border-slate-800 bg-slate-900/70' : 'border-slate-200 bg-white'}`}>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold">{tr('活动热力图', 'Activity Heatmap')}</h3>
          <p className={`text-xs ${isDark ? 'text-slate-400' : 'text-slate-500'}`}>
            {tr('点击任意日期查看当日明细', 'Click any day to inspect that date')}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          {([
            ['tokens', tr('Token', 'Tokens')],
            ['cost', tr('费用', 'Cost')],
            ['requests', tr('请求数', 'Requests')],
          ] as const).map(([k, lbl]) => (
            <button
              key={k}
              onClick={() => setMetric(k)}
              className={`rounded-md px-2 py-1 transition ${
                metric === k
                  ? 'bg-indigo-600 text-white'
                  : isDark
                  ? 'bg-slate-800 text-slate-300 hover:bg-slate-700'
                  : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
              }`}
            >
              {lbl}
            </button>
          ))}
          <span className="mx-1 text-slate-600">|</span>
          {[
            [28, tr('28天', '28d')],
            [182, tr('26周', '26w')],
            [365, tr('全年', '1y')],
          ].map(([d, lbl]) => (
            <button
              key={d}
              onClick={() => onSpanChange(d as number)}
              className={`rounded-md px-2 py-1 transition ${
                spanDays === d
                  ? 'bg-emerald-600 text-white'
                  : isDark
                  ? 'bg-slate-800 text-slate-300 hover:bg-slate-700'
                  : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
              }`}
            >
              {lbl}
            </button>
          ))}
        </div>
      </div>

      <div className="overflow-x-auto pb-1">
        <div className="inline-flex flex-col gap-1">
          <div className="flex gap-[3px] pl-6 text-[10px] text-slate-500">
            {weeks.map((_, idx) => {
              const found = monthLabels.find((m) => m.col === idx);
              return (
                <div key={idx} className="w-[12px] shrink-0 overflow-visible whitespace-nowrap">
                  {found ? found.text : ''}
                </div>
              );
            })}
          </div>
          <div className="flex gap-1">
            <div className="flex flex-col justify-between py-[1px] pr-1 text-[10px] text-slate-500">
              <span>{tr('日', 'Sun')}</span>
              <span>{tr('三', 'Wed')}</span>
              <span>{tr('六', 'Sat')}</span>
            </div>
            <div className="flex gap-[3px]">
              {weeks.map((col, ci) => (
                <div key={ci} className="flex flex-col gap-[3px]">
                  {col.map((cell, ri) =>
                    cell ? (
                      <button
                        key={cell.date}
                        type="button"
                        onMouseEnter={() => setHovered(cell)}
                        onMouseLeave={() => setHovered(null)}
                        onClick={() => onSelectDate?.(cell.date)}
                        title={`${cell.date}: ${fmtExact(cell.total_tokens)} tokens`}
                        className={`h-[12px] w-[12px] rounded-[2px] border transition hover:scale-125 ${cellColor(cell.level)}`}
                      />
                    ) : (
                      <div key={`empty-${ci}-${ri}`} className="h-[12px] w-[12px]" />
                    )
                  )}
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>

      <div className={`mt-3 flex flex-wrap items-center justify-between gap-2 border-t pt-2 text-xs ${isDark ? 'border-slate-800 text-slate-400' : 'border-slate-100 text-slate-600'}`}>
        <div className="tabular-nums">
          {hovered ? (
            <span>
              <strong className={isDark ? 'text-slate-100' : 'text-slate-900'}>{hovered.date}</strong>
              {' · '}
              {fmtTokens(hovered.total_tokens)} ({fmtExact(hovered.total_tokens)})
              {' · '}
              {fmtCost(hovered.cost_usd, currency, fx)}
              {' · '}
              {tr('{n} 次请求', '{n} requests', { n: hovered.requests })}
            </span>
          ) : (
            <span>{tr('悬停色块查看当日 Token、费用与请求数', 'Hover a cell for daily tokens, cost, and requests')}</span>
          )}
        </div>
        <div className="flex items-center gap-1 text-[11px]">
          <span>{tr('低', 'Less')}</span>
          {[0, 1, 2, 3, 4].map((lvl) => (
            <span key={lvl} className={`inline-block h-2.5 w-2.5 rounded-[2px] border ${cellColor(lvl)}`} />
          ))}
          <span>{tr('高', 'More')}</span>
        </div>
      </div>
    </div>
  );
};
