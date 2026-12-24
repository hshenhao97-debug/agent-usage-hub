export function fmtTokens(n: number | null | undefined): string {
  const v = Number(n || 0);
  if (v >= 1_000_000_000) return `${(v / 1_000_000_000).toFixed(2)}B`;
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 10_000) return `${(v / 1_000).toFixed(1)}K`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(2)}K`;
  return v.toLocaleString('en-US');
}

export function fmtExact(n: number | null | undefined): string {
  return Math.round(Number(n || 0)).toLocaleString('en-US');
}

export function fmtCost(usd: number | null | undefined, currency: 'USD' | 'CNY' = 'CNY', fx = 7.25): string {
  const v = Number(usd || 0);
  if (currency === 'CNY') {
    const cny = v * fx;
    if (cny < 0.01 && cny > 0) return `¥${cny.toFixed(4)}`;
    return `¥${cny.toFixed(2)}`;
  }
  if (v < 0.01 && v > 0) return `$${v.toFixed(4)}`;
  return `$${v.toFixed(2)}`;
}

export function fmtDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || ms <= 0) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)}s`;
  const m = Math.floor(s / 60);
  const rem = Math.round(s % 60);
  return `${m}m${rem}s`;
}

export function fmtTimeShort(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

export function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('zh-CN', {
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

export function fmtRelativeAgo(iso: string | null | undefined): string {
  if (!iso) return '暂无';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  const sec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
  if (sec < 5) return '刚刚';
  if (sec < 60) return `${sec}秒前`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}分钟前`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr}小时前`;
  return `${Math.floor(hr / 24)}天前`;
}

export function fmtCountdown(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  const diffSec = Math.floor((d.getTime() - Date.now()) / 1000);
  if (diffSec <= 0) return '即将重置';
  const days = Math.floor(diffSec / 86400);
  const hrs = Math.floor((diffSec % 86400) / 3600);
  const mins = Math.floor((diffSec % 3600) / 60);
  if (days > 0) return `${days}天${hrs}小时后`;
  if (hrs > 0) return `${hrs}小时${mins}分后`;
  return `${mins}分钟后`;
}

export function fmtResetBjt(iso: string | null | undefined, withYear = false): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const opts: Intl.DateTimeFormatOptions = {
    timeZone: 'Asia/Shanghai',
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  };
  if (withYear) opts.year = 'numeric';
  return d.toLocaleString('zh-CN', opts).replace(/\//g, '-');
}

export function fmtNativeMoney(amount: number | null | undefined, currency = 'USD'): string {
  const v = Number(amount || 0);
  const c = (currency || 'USD').toUpperCase();
  if (c === 'CNY') return `¥${v.toFixed(2)}`;
  if (c === 'AUD') return `A$${v.toFixed(2)}`;
  return `$${v.toFixed(2)}`;
}

export function agentLabel(id: string): string {
  const m: Record<string, string> = {
    all: '全部助手',
    codex: 'Codex',
    antigravity: 'Antigravity',
    kimi: 'Kimi',
    'kimi-work': 'Kimi Work',
    'kimi-code': 'Kimi Code',
    hanako: 'Hanako',
    claude: 'Claude Code',
  };
  return m[id] || id;
}

export function agentColor(id: string): string {
  if (id === 'codex') return '#10b981';
  if (id === 'antigravity') return '#6366f1';
  if (id.startsWith('kimi')) return '#06b6d4';
  if (id === 'hanako') return '#f59e0b';
  if (id === 'claude') return '#d97757';
  return '#a855f7';
}

export function categoryLabel(cat: string): string {
  const m: Record<string, string> = {
    conversation: '主对话',
    subagent: '子任务',
    compaction: '上下文压缩',
    automation: '后台巡检',
    auxiliary: '系统辅助',
  };
  return m[cat] || cat;
}

export function sourceKindLabel(kind: string): string {
  const m: Record<string, string> = {
    exact_api: '实时同步',
    exact_credit_pool: '赠金额度',
    embedded_log: '日志同步',
    cli_calibrated: '手动校准',
    local_estimate: '实耗统计',
    budget_estimate: '按预算估算',
  };
  return m[kind] || kind;
}

export function localDateOffset(daysOffset: number): string {
  const d = new Date();
  d.setDate(d.getDate() + daysOffset);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

export function fmtActiveDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || ms <= 0) return '—';
  const totalSec = Math.round(ms / 1000);
  if (totalSec < 60) return `${totalSec}s`;
  const totalMin = Math.floor(totalSec / 60);
  if (totalMin < 60) {
    const remSec = totalSec % 60;
    return remSec > 0 ? `${totalMin}m${remSec}s` : `${totalMin}m`;
  }
  const hrs = Math.floor(totalMin / 60);
  const remMin = totalMin % 60;
  return remMin > 0 ? `${hrs}h${remMin}m` : `${hrs}h`;
}

export function confidenceTierMeta(tier?: string): { label: string; cls: string } {
  switch (tier) {
    case 'official':
      return { label: '官方数据', cls: 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30' };
    case 'cli_calibrated':
      return { label: '日志/手动校准', cls: 'bg-sky-500/15 text-sky-400 border-sky-500/30' };
    case 'local_estimate':
      return { label: '本地估算', cls: 'bg-slate-500/15 text-slate-400 border-slate-600/40' };
    case 'unknown':
      return { label: '待核实', cls: 'bg-rose-500/15 text-rose-400 border-rose-500/30' };
    default:
      return { label: '本地估算', cls: 'bg-slate-500/15 text-slate-400 border-slate-600/40' };
  }
}

export function evidenceStateMeta(state?: string): { label: string; cls: string } | null {
  switch (state) {
    case 'contradicted':
      return { label: '读数冲突', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35' };
    case 'unstable':
      return { label: '同步中', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' };
    case 'suspect':
      return { label: '待复测', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' };
    case 'pending_reset':
      return { label: '等待重置', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35' };
    case 'unknown':
      return { label: '暂无有效读数', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35' };
    default:
      return null;
  }
}

export function provenanceStatusMeta(status?: string): { label: string; cls: string } | null {
  switch (status) {
    case 'source_reported':
      return { label: '平台实报', cls: 'bg-emerald-500/15 text-emerald-400' };
    case 'rate_card':
      return { label: '单价表', cls: 'bg-sky-500/15 text-sky-400' };
    case 'mixed_with_fallback':
      return { label: '含默认估算', cls: 'bg-amber-500/15 text-amber-300' };
    case 'fallback_only':
      return { label: '默认估算', cls: 'bg-rose-500/15 text-rose-300' };
    default:
      return null;
  }
}
