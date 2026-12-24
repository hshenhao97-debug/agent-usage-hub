import type { DiagnosticFinding } from '../types';
import { getLang, type Lang } from './index';

const ACCOUNT_NAME_EN_BY_ID: Record<string, string> = {
  'codex-pro': 'Codex Subscription',
  'kimi-code-sub': 'Kimi Code Subscription',
  'dashscope-token-plan': 'Alibaba Bailian Token Plan',
  'claude-sub': 'Claude Code Subscription',
  'moonshot-api': 'Moonshot Open Platform API',
  'dashscope-api': 'Alibaba Bailian DashScope API',
  'minimax-api': 'MiniMax Open Platform API',
};

const ACCOUNT_NAME_EN_EXACT: Record<string, string> = {
  'Codex 订阅': 'Codex Subscription',
  'Kimi Code 订阅': 'Kimi Code Subscription',
  '阿里百炼 Token Plan': 'Alibaba Bailian Token Plan',
  'Claude Code 订阅': 'Claude Code Subscription',
  'Moonshot 开放平台 API': 'Moonshot Open Platform API',
  '阿里百炼 DashScope API': 'Alibaba Bailian DashScope API',
  'MiniMax 开放平台 API': 'MiniMax Open Platform API',
  '第三方(Claude/GPT)': 'Third-Party (Claude/GPT)',
  '其他': 'Other',
};

export function localizeAccountName(
  displayName: string | null | undefined,
  accountId?: string | null,
  lang: Lang = getLang()
): string {
  const raw = String(displayName || accountId || '');
  if (lang === 'zh') return raw;
  if (ACCOUNT_NAME_EN_EXACT[raw]) return ACCOUNT_NAME_EN_EXACT[raw];
  if (accountId && ACCOUNT_NAME_EN_BY_ID[accountId] && /[\u4e00-\u9fff]/.test(raw)) {
    return ACCOUNT_NAME_EN_BY_ID[accountId];
  }
  return raw;
}

export function localizeProjectName(name: string | null | undefined, lang: Lang = getLang()): string {
  const raw = String(name || '');
  if (!raw) return lang === 'en' ? 'Uncategorized Workspace' : '未归类工作区';
  if (lang === 'zh') return raw;
  if (raw === '未归类工作区') return 'Uncategorized Workspace';
  if (raw === '桌面工作区' || raw === '桌面') return 'Desktop Workspace';
  return raw;
}

export function localizeWorkName(
  name: string | null | undefined,
  workId?: string | null,
  lang: Lang = getLang()
): string {
  const raw = String(name || '');
  if (lang === 'zh') return raw;
  if (workId === 'unclassified-pool' || raw === '待核池' || raw === '未归集' || raw === '待确认归属') {
    return 'Needs Review';
  }
  if (workId === 'system-heartbeat' || raw === '系统心跳' || raw === '后台巡检 / 心跳') {
    return 'System Heartbeat';
  }
  if (raw === '其他' || raw === '未分类') return 'Other';
  if (raw.includes(' · 工单 ')) return raw.replace(' · 工单 ', ' · Ticket ');
  if (raw.startsWith('工单 ')) return `Ticket ${raw.slice(3)}`;
  if (raw === '未归类工作区') return 'Uncategorized Workspace';
  return raw;
}

export function localizeSectorName(sector: string | null | undefined, lang: Lang = getLang()): string {
  const raw = String(sector || '');
  if (!raw) return lang === 'en' ? 'Unassigned' : '未分板块';
  if (lang === 'zh') return raw;
  const map: Record<string, string> = {
    未分板块: 'Unassigned',
    待核池: 'Needs Review',
    未归集: 'Unclassified',
    系统与运维: 'System & Ops',
    系统辅助: 'System Overhead',
    未归类: 'Unclassified',
    其他: 'Other',
    日常专题: 'General Topic',
    研发工程: 'Engineering',
  };
  return map[raw] || raw;
}

export function localizeWindowName(name: string, lang: Lang = getLang()): string {
  if (lang === 'en') {
    const enMap: Record<string, string> = {
      '5h_rolling': '5h Rolling Quota',
      '7d_weekly': '7d Weekly Quota',
      '7d_gemini': 'Gemini Weekly Quota',
      '7d_claude': '3P Model Weekly Quota',
      monthly_quota: 'Monthly Quota',
      cash_balance: 'Account Balance',
      promo_credit: 'Promo Credit',
      monthly_budget: 'Monthly Budget',
      credits_balance: 'Extra Credits',
    };
    return enMap[name] || name;
  }
  const zhMap: Record<string, string> = {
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
  return zhMap[name] || name;
}

export function localizeDiagnosticDimension(name: string, lang: Lang = getLang()): string {
  if (lang === 'zh') return name;
  const map: Record<string, string> = {
    缓存效率: 'Cache Efficiency',
    上下文控制: 'Context Control',
    开销控制: 'Overhead Control',
    速度与稳定: 'Speed & Stability',
  };
  return map[name] || name;
}

const PROVIDER_NOTE_EN: Record<string, string> = {
  '官方常规 API Key 无公开余额接口，按本地预算或赠金池估算':
    'Standard API keys have no public balance endpoint; estimated from local budget or promo credits.',
  '从本地 Codex 会话日志自动同步剩余额度':
    'Automatically synced from embedded rate limits in local Codex session logs.',
  'Google AI Studio 官方无余额查询接口，按本地预算估算':
    'Google AI Studio exposes no balance API; estimated from local budget.',
  '自动读取已登录的 Antigravity 双池余量':
    'Automatically polls live Antigravity quota pools via the local CLI.',
  '配置 Moonshot API 密钥后可自动查询实时余额':
    'Configure a local Moonshot API key to poll live cash balance.',
  '本机登录 Kimi 或配置访问凭据后可自动同步额度':
    'Sign in to Kimi locally or configure credentials to sync live quota.',
  '配置 DeepSeek API 密钥后可自动查询实时余额':
    'Configure a local DeepSeek API key to poll live cash balance.',
  'Anthropic 常规密钥无公开余额接口，按本地预算估算':
    'Standard Anthropic API keys have no public balance endpoint; estimated from local budget.',
  '官方无网页订阅配额公开 API，展示本地会话实耗或手动校准':
    'No public subscription quota API; showing local spend or manual calibration.',
  '阿里云百炼无免签余额查询接口，按本地预算估算':
    'Alibaba Bailian exposes no unsigned balance endpoint; estimated from local budget.',
  '自动读取已登录的阿里云百炼 Token Plan 月度配额真值（不可用时回退月度预算估算）':
    'Reads live monthly quota via the official Bailian CLI (falls back to monthly budget estimate if unavailable).',
  '常规推理密钥无余额查询接口，按本地预算估算':
    'Standard inference keys expose no balance endpoint; estimated from local budget.',
  '官方暂未提供公共余额接口，按本地预算估算':
    'No public balance endpoint available; estimated from local budget.',
  '暂未检测到 DeepSeek API 密钥，配置后可自动同步余额':
    'No local DeepSeek API key detected; configure one to sync live balance.',
  '暂未检测到 Moonshot API 密钥，配置后可自动同步余额':
    'No local Moonshot API key detected; configure one to sync live balance.',
  '暂未检测到 Kimi 授权凭据，登录后自动同步或点击「校准」手动更新':
    'No local Kimi credentials detected; sign in for live sync or click Calibrate.',
  '暂未检测到本机 Antigravity 登录状态，可通过「校准」手动更新双池余量':
    'No local Antigravity CLI session detected; use Calibrate to update quota manually.',
  '暂未检测到本机 bl 登录态或 ACL 受阻，暂按月度预算估算':
    'Bailian CLI (`bl`) login not detected or blocked by ACL; falling back to monthly budget estimate.',
  '按已配置的赠金额度与本地实际消耗逐笔抵扣':
    'Replayed per event against configured FEFO promo-credit grants.',
  '平台暂未开放余额查询，按月度预算与本地消耗估算':
    'Platform exposes no balance API; estimated against monthly budget and local usage.',
  '已归档的历史订阅周期': 'Archived historical subscription period.',
  '无官方配额查询接口，按本地记录估算': 'No official quota endpoint; estimated from local logs.',
  '基于本地记录估算': 'Estimated from local usage logs.',
  '已实时拉取 Kimi Code 周额度与 5h 滚动窗口':
    'Synced live Kimi Code 7-day and 5-hour rolling windows.',
  '官方 CLI 最新探测异常，暂沿用上次未过期真值（待复测）':
    'Latest official CLI probe failed; retaining last unexpired reading pending retry.',
  '已通过官方 CLI (bl usage token-plan) 实时同步月度配额真值':
    'Synced live monthly quota via official CLI (`bl usage token-plan`).',
  '近7天 Gemini 池实耗；点右上角「校准」可填入反重力设置中的周限额%':
    'Local 7-day Gemini pool usage; click Calibrate to enter your official weekly %.',
  '近7天反重力第三方池（Claude / GPT）实耗；点「校准」可同步官方%':
    'Local 7-day third-party pool (Claude / GPT) usage; click Calibrate to enter official %.',
  '近5小时全池实耗（含 Gemini + 第三方 Claude/GPT）':
    'Local 5-hour total usage across Gemini and third-party (Claude / GPT) pools.',
  '官方快照已过重置窗或暂缺，仅展示本地近 5h 实耗；点右上角「校准」可同步官方剩余%':
    'Official snapshot missing or past reset; showing local 5h spend. Click Calibrate to update.',
  '官方未公开固定 Token 上限或快照已过期，仅展示近 5h 实耗；点右上角「校准」可同步官方剩余%':
    'No fixed token cap published or snapshot expired; showing local 5h spend. Click Calibrate to update.',
  '含缓存读在内的近 7 天实耗（缓存读通常权重极低）':
    'Local 7-day usage including cache reads (cache reads typically carry low quota weight).',
  '官方 CLI 月度配额窗口已过重置时间，待重新拉取':
    'Official CLI monthly quota window passed reset time; awaiting refresh.',
  '官方 CLI 探测失败': 'Official CLI probe failed',
  '同步失败': 'Sync failed',
};

export function localizeQuotaNote(text: string | null | undefined, lang: Lang = getLang()): string {
  const raw = String(text || '');
  if (!raw || lang === 'zh') return raw;
  if (PROVIDER_NOTE_EN[raw]) return PROVIDER_NOTE_EN[raw];

  let out = raw;
  const fallbackSuffix = '；已回退本地月度预算估算';
  let hadFallback = false;
  if (out.endsWith(fallbackSuffix)) {
    hadFallback = true;
    out = out.slice(0, -fallbackSuffix.length);
  }
  if (PROVIDER_NOTE_EN[out]) {
    out = PROVIDER_NOTE_EN[out];
  } else {
    out = out
      .replace(/^OAuth会话文件访问失败\(code=([^)]+)\): 需保持当前用户私有ACL$/, 'OAuth session file access failed (code=$1): keep current-user private ACL')
      .replace(/^百炼 CLI 未检测到 OAuth 登录态\(code=([^)]+)\)(?:，请运行 bl login)?$/, 'Bailian CLI OAuth login not detected (code=$1); run bl login')
      .replace(/^百炼 CLI OAuth 刷新状态失效，请在终端运行 bl login 重新登录$/, 'Bailian CLI OAuth refresh state invalid; run bl login in your terminal to sign in again')
      .replace(/^百炼 CLI OAuth 会话已过期\((.+)\)$/, 'Bailian CLI OAuth session expired ($1)')
      .replace(/^百炼 CLI 返回错误\((.+)\)$/, 'Bailian CLI returned an error ($1)')
      .replace(/^未找到 agy CLI 可执行文件$/, 'agy CLI binary not found')
      .replace(/^agy CLI 执行超时\(([^)]+)\)$/, 'agy CLI timed out ($1)')
      .replace(/^agy CLI 权限受阻\((.+)\)$/, 'agy CLI permission denied ($1)')
      .replace(/^agy CLI 启动失败\((.+)\)$/, 'agy CLI failed to start ($1)')
      .replace(/^agy CLI 异常\((.+)\)$/, 'agy CLI error ($1)')
      .replace(/^agy CLI 返回非零退出码\((\d+)\): (.+)$/, 'agy CLI exited with code $1: $2')
      .replace(/^agy CLI 返回空输出$/, 'agy CLI returned empty output')
      .replace(/^agy CLI 未返回有效 JSON$/, 'agy CLI did not return valid JSON')
      .replace(/^agy CLI 未返回配额分组$/, 'agy CLI returned no quota groups')
      .replace(/^agy CLI 未返回可用窗口快照$/, 'agy CLI returned no usable window snapshots')
      .replace(/^agy CLI 返回异常证据状态$/, 'agy CLI returned anomalous quota evidence')
      .replace(/^未找到 bl CLI 可执行文件$/, 'Bailian CLI (`bl`) binary not found')
      .replace(/^百炼 CLI 执行超时\(([^)]+)\)$/, 'Bailian CLI timed out ($1)')
      .replace(/^百炼 CLI 权限受阻\((.+)\)$/, 'Bailian CLI permission denied ($1)')
      .replace(/^百炼 CLI 或 OAuth 会话目录拒绝访问\(ACL\)$/, 'Bailian CLI or OAuth session directory access denied (ACL)')
      .replace(/^百炼 CLI 启动失败\((.+)\)$/, 'Bailian CLI failed to start ($1)')
      .replace(/^百炼 CLI 未返回有效 JSON 配额数据$/, 'Bailian CLI returned invalid JSON quota payload')
      .replace(/^百炼 CLI 返回 hasQuotaData=false（暂无月度配额数据）$/, 'Bailian CLI returned hasQuotaData=false (no monthly quota data yet)')
      .replace(/^百炼 CLI 返回缺少有效的 per1MonthPercentage$/, 'Bailian CLI payload missing valid per1MonthPercentage')
      .replace(/^百炼 CLI 返回无效的 per1MonthResetTime$/, 'Bailian CLI payload has invalid per1MonthResetTime')
      .replace(/^百炼 CLI 返回越界的 per1MonthResetTime$/, 'Bailian CLI payload has out-of-range per1MonthResetTime')
      .replace(/^百炼 CLI 返回异常证据状态$/, 'Bailian CLI returned anomalous quota evidence')
      .replace(/^百炼 CLI 查询失败$/, 'Bailian CLI query failed');
  }
  if (hadFallback) {
    out = `${out}; fell back to local monthly budget estimate.`;
  }
  return out;
}

export function localizeSkydiveNote(note: string | null | undefined, lang: Lang = getLang()): string {
  const raw = String(note || '');
  if (!raw || lang === 'zh') return raw;
  return raw
    .replace('窗口跨越周额度重置，跳过百分比差分（仅保留活动时间线）', 'Window spans a weekly quota reset; percentage delta skipped (activity timeline preserved).')
    .replace('缺少窗口前后完整 7d_weekly 官方快照锚点，仅展示只读活动时间线', 'Missing bracketing official 7d_weekly snapshots; showing read-only activity timeline.')
    .replace(
      /基于 codex-pro 7d_weekly 官方快照差分：([\d.]+)% → ([\d.]+)%（\+([\d.]+)pp），扣除同期常规 Codex 日志消耗（约 ([\d.]+)pp）后净归因 Skydive 约 ([\d.]+)pp/g,
      'Official codex-pro 7d_weekly delta: $1% → $2% (+$3pp), minus ~$4pp concurrent Codex rollouts = ~$5pp net Skydive attribution'
    )
    .replace(
      /校准样本 (\d+) 段非 Skydive 周期（每 1% 约 \$([\d.]+)–\$([\d.]+)）/g,
      'Calibrated from $1 non-Skydive intervals (~$$$2–$$$3 per 1%)'
    )
    .replace(/；/g, '; ');
}

export function localizeDelegationNote(note: string | null | undefined, fromLabel?: string, lang: Lang = getLang()): string {
  const raw = String(note || '');
  if (lang === 'zh') return raw;
  const src = fromLabel || raw.match(/^由\s+(.+?)\s+经协作桥委派/)?.[1] || 'upstream agent';
  return `Delegated from ${src} via agent bridge; billed to this local account (not double-counted upstream).`;
}

export function localizeRenewalTitle(title: string | null | undefined, lang: Lang = getLang()): string {
  const raw = String(title || '');
  if (lang === 'zh') return raw;
  let out = raw;
  for (const [zh, en] of Object.entries(ACCOUNT_NAME_EN_EXACT)) {
    if (out.includes(zh)) out = out.split(zh).join(en);
  }
  out = out.replace(/套餐调整测算/g, 'Plan Tier Comparison').replace(/\s*赠金额度测算$/, ' Promo-Credit Runway');
  return out;
}

export function localizeBackendError(msg: string | null | undefined, lang: Lang = getLang()): string {
  const raw = String(msg || '');
  if (!raw || lang === 'zh') return raw;
  return raw
    .replace('请至少勾选 1 个任务或填写关键词规则', 'Select at least 1 task or enter a keyword rule.')
    .replace('请提供已用百分比、剩余百分比或有效的 /usage 文本', 'Enter used %, remaining %, or paste valid /usage output.')
    .replace('费率配置校验失败: ', 'Pricing validation failed: ')
    .replace('费率重算失败已回滚原配置: ', 'Pricing recompute failed; reverted previous config: ')
    .replace('访问口令错误', 'Invalid access token');
}

function translateDiagnosticItem(item: DiagnosticFinding['affected_items'][number]): DiagnosticFinding['affected_items'][number] {
  let title = item.title || '';
  let metric = item.detail_metric || '';

  if (title.startsWith('模型 ')) title = `Model ${title.slice(3)}`;
  else if (title.startsWith('账户：')) title = `Account: ${localizeAccountName(title.slice(3), undefined, 'en')}`;
  else if (title.startsWith('数据同步异常：')) title = `Sync issue: ${title.slice(7)}`;
  else {
    const origMatch = title.match(/^(.+?)（原名：(.+?)）$/);
    if (origMatch) title = `${origMatch[1]} (raw: ${origMatch[2]})`;
  }

  // detail_metric patterns from backend/diagnostics.py
  let m: RegExpMatchArray | null;
  if ((m = metric.match(/^连续(\d+)轮零命中 \/ 命中率([\d.]+)%$/))) {
    metric = `${m[1]} consecutive 0% cache turns / ${m[2]}% hit rate`;
  } else if ((m = metric.match(/^大任务缓存命中仅 ([\d.]+)%$/))) {
    metric = `Large-task cache hit only ${m[1]}%`;
  } else if ((m = metric.match(/^峰值上下文 (\d+K)(?: \((\d+)%\))?(?: · 压缩×(\d+))?$/))) {
    metric = `Peak context ${m[1]}${m[2] ? ` (${m[2]}%)` : ''}${m[3] ? ` · ${m[3]}× compaction` : ''}`;
  } else if ((m = metric.match(/^非主对话消耗占比 ([\d.]+)%$/))) {
    metric = `Non-conversation overhead ${m[1]}%`;
  } else if ((m = metric.match(/^(\d+) 轮调用 · 异常 (\d+) 次 \(([\d.]+)%\)$/))) {
    metric = `${m[1]} turns · ${m[2]} errors (${m[3]}%)`;
  } else if ((m = metric.match(/^单轮大输入 (\d+K) Token$/))) {
    metric = `Single-turn input spike ${m[1]} tokens`;
  } else if ((m = metric.match(/^(\d+) 次短输出高阶模型回合$/))) {
    metric = `${m[1]} short-output heavy-model turns`;
  } else if ((m = metric.match(/^(\d+) 次慢请求 · 平均耗时 ([\d.]+s)(?: · ([\d.]+ tok\/s))?$/))) {
    metric = `${m[1]} slow requests · avg ${m[2]}${m[3] ? ` · ${m[3]}` : ''}`;
  } else if ((m = metric.match(/^(\d+) 条重复历史记录$/))) {
    metric = `${m[1]} duplicate historical events`;
  } else if ((m = metric.match(/^(\d+) 次请求 · 默认估算 \$([\d.]+)$/))) {
    metric = `${m[1]} requests · fallback est. $${m[2]}`;
  } else if (metric.includes('已用') || metric.includes('剩')) {
    metric = metric
      .replace(/5小时额度/g, '5h Rolling')
      .replace(/7天额度/g, '7d Weekly')
      .replace(/Gemini 周额度/g, 'Gemini Weekly')
      .replace(/第三方模型周额度/g, '3P Weekly')
      .replace(/账户余额/g, 'Balance')
      .replace(/订阅赠金/g, 'Promo Credit')
      .replace(/本月预算/g, 'Monthly Budget')
      .replace(/补充额度/g, 'Extra Credits')
      .replace(/ 已用 /g, ' used ')
      .replace(/ 剩 /g, ' left ');
  } else {
    metric = localizeQuotaNote(metric, 'en');
  }

  return { ...item, title, detail_metric: metric };
}

export function localizeDiagnosticFinding(
  f: DiagnosticFinding,
  lang: Lang = getLang()
): DiagnosticFinding {
  if (lang === 'zh') return f;

  const items = (f.affected_items || []).map(translateDiagnosticItem);
  const hl = f.headline || '';
  const mv = f.metric_value || '';
  let m: RegExpMatchArray | null;

  switch (f.id) {
    case 'cache_drift': {
      if (f.severity === 'good') {
        m = hl.match(/周期内缓存命中率达 ([\d.]+)%/);
        return {
          ...f,
          title: 'Healthy Cache Reuse',
          category: 'Cache Efficiency',
          headline: m ? `Overall cache hit rate reached ${m[1]}% with stable reuse` : hl,
          benchmark: 'Target ≥ 85%',
          explanation:
            'Most multi-turn sessions reused prior prompt caches effectively, keeping repeat input costs low.',
          recommendation: 'Keep your current session reuse workflow.',
          affected_items: items,
        };
      }
      m = hl.match(/发现 (\d+) 个高消耗任务缓存命中率偏低（整体命中率 ([\d.]+)%）/);
      return {
        ...f,
        title: 'Low Cache Hit Rate',
        category: 'Cache Efficiency',
        headline: m
          ? `${m[1]} high-volume tasks have low cache reuse (overall hit rate ${m[2]}%)`
          : hl,
        benchmark: 'Target ≥ 85%',
        explanation:
          'In long-context sessions, changing system prompts, dynamic timestamps, or tool ordering invalidates prompt caches and triggers full-price re-billing each turn.',
        recommendation:
          'Inspect the affected tasks below turn by turn. Avoid switching models mid-thread, toggling tools repeatedly, or pasting large blocks again.',
        affected_items: items,
      };
    }
    case 'cache_healthy': {
      m = hl.match(/周期内缓存命中率达 ([\d.]+)%/);
      return {
        ...f,
        title: 'Healthy Cache Reuse',
        category: 'Cache Efficiency',
        headline: m ? `Overall cache hit rate reached ${m[1]}% with stable reuse` : hl,
        benchmark: 'Target ≥ 85%',
        explanation:
          'Most multi-turn sessions reused prior prompt caches effectively, keeping repeat input costs low.',
        recommendation: 'Keep your current session reuse workflow.',
        affected_items: items,
      };
    }
    case 'context_bloat': {
      m = hl.match(/(\d+) 个任务上下文过长或频繁压缩，另有 (\d+) 次单轮新输入/);
      return {
        ...f,
        title: 'Context Bloat & Input Spikes',
        category: 'Context Control',
        headline: m
          ? `${m[1]} tasks had oversized context or frequent compactions, plus ${m[2]} single-turn inputs ≥ 50K`
          : hl,
        metric_value: m ? `${m[1]} tasks / ${m[2]} spikes` : mv,
        benchmark: 'Turn input < 50K · fill < 70%',
        explanation:
          'Loading entire long documents or tables unmodified, or staying in one thread across phases, forces every subsequent turn to re-carry hundreds of thousands of tokens.',
        recommendation:
          'Start a fresh thread or compact context between milestones, and extract only the relevant sections before sending large files.',
        affected_items: items,
      };
    }
    case 'overhead_ratio': {
      m = hl.match(/非主对话消耗占周期总用量 ([\d.]+)%（共 ([^）]+)）/);
      return {
        ...f,
        title: 'High Non-Conversation Overhead',
        category: 'Overhead Control',
        headline: m
          ? `Non-conversation overhead accounts for ${m[1]}% of period tokens (${m[2]})`
          : hl,
        benchmark: 'Recommended ≤ 20%',
        explanation:
          'Includes background automation, context compaction, and auxiliary subagents. Running frequent background jobs on flagship models drains quota continuously.',
        recommendation:
          'Route scheduled tasks and helper subagents to lighter models and widen polling intervals where practical.',
        affected_items: items,
      };
    }
    case 'model_overkill': {
      m = hl.match(/(\d+) 次高阶模型或高思考档位请求仅输出 <150 Token（占总请求 ([\d.]+)%）/);
      return {
        ...f,
        title: 'Heavy Models Used on Simple Turns',
        category: 'Model Routing',
        headline: m
          ? `${m[1]} flagship or high-effort requests produced <150 output tokens (${m[2]}% of all requests)`
          : hl,
        metric_value: m ? `${m[2]}% (${m[1]} turns)` : mv,
        benchmark: 'Use lighter models for simple steps',
        explanation:
          'Simple file reads, command confirmations, and short acknowledgements were sent to flagship models or high reasoning tiers at lower cost efficiency.',
        recommendation:
          'Use faster, lower-cost models for exploration and routine edits; reserve flagship tiers for complex analysis and architecture.',
        affected_items: items,
      };
    }
    case 'loop_thrashing': {
      m = hl.match(/检测到 (\d+) 个超长（≥80轮）或高报错任务，周期总体异常率 ([\d.]+)%/);
      return {
        ...f,
        title: 'Long Loops or High Error Rate',
        category: 'Stability',
        headline: m
          ? `${m[1]} sessions exceeded 80 turns or had high error rates (period error rate ${m[2]}%)`
          : hl,
        metric_value: m ? `${m[1]} tasks / ${m[2]}% errors` : mv,
        benchmark: '< 80 turns/task · errors < 3%',
        explanation:
          'Very long turn counts usually signal repeated trial-and-error or consecutive tool failures, multiplying both latency and context spend.',
        recommendation:
          'Split complex work over 60 turns into smaller phases and intervene early when consecutive tool errors appear.',
        affected_items: items,
      };
    }
    case 'slow_latency': {
      m = hl.match(/出现 (\d+) 次慢请求/);
      return {
        ...f,
        title: 'Frequent Slow Responses',
        category: 'Latency',
        headline: m
          ? `${m[1]} slow requests detected (turn duration ≥ 25s or speed < 15 tok/s)`
          : hl,
        metric_value: m ? `${m[1]} slow requests` : mv,
        benchmark: 'Typical turn < 25s',
        explanation:
          'Large contexts, high reasoning effort, or upstream peak congestion increase per-turn waiting time.',
        recommendation:
          'Check the Context vs. Latency chart above; if latency climbs steeply above 100K tokens, trim or compact context sooner.',
        affected_items: items,
      };
    }
    case 'quota_and_health': {
      m = hl.match(/(\d+) 个账户额度偏紧，(\d+) 项数据同步异常/);
      return {
        ...f,
        title: 'Quota & Collector Health Alerts',
        category: 'Quotas & Sync',
        headline: m
          ? `${m[1]} accounts have tight quota headroom; ${m[2]} sync health issue(s)`
          : hl,
        metric_value: m ? `${m[1]} account alert(s)` : mv,
        benchmark: 'Keep > 20% headroom',
        explanation:
          'Running heavy jobs close to a quota limit or reset boundary risks hitting upstream rate limits during critical work.',
        recommendation:
          'Shift non-critical workloads to pools with more headroom or fallback models until the active window resets.',
        affected_items: items,
      };
    }
    case 'cross_session_duplicates': {
      m = hl.match(/发现 (\d+) 条分叉对话产生的重复记录，累计多计 ([^/]+) \/ \$([\d.]+)/);
      return {
        ...f,
        title: 'Duplicate Forked-Session Events',
        category: 'Data Accuracy',
        headline: m
          ? `${m[1]} duplicate prefix events from forked sessions, overcounting ${m[2].trim()} / $${m[3]}`
          : hl,
        metric_value: m ? `${m[1]} duplicates` : mv,
        benchmark: '0 duplicates',
        explanation:
          'Forked conversations copy pre-fork history into the child transcript; summing them raw double-counts tokens and cost.',
        recommendation:
          'Click "Clean Fork Duplicates" at the top right to deduplicate copied prefixes safely.',
        affected_items: items,
      };
    }
    case 'unpriced_models': {
      m = hl.match(/发现 (\d+) 个高用量模型暂未设置单价，当前按默认费率估算（合计 ([^）]+)）/);
      return {
        ...f,
        title: 'Unpriced High-Volume Models',
        category: 'Billing Accuracy',
        headline: m
          ? `${m[1]} high-volume model(s) have no rate card and are using fallback rates (${m[2]})`
          : hl,
        metric_value: m ? `${m[1]} model(s)` : mv,
        benchmark: '0 high-volume fallback models',
        explanation:
          'Models without explicit rates fall back to generic defaults ($1 input / $0.1 cache / $4 output per 1M tokens), which may drift from actual billing.',
        recommendation:
          'Open Quotas & Cost -> Edit Pricing to add explicit rate cards or canonical aliases, then recompute.',
        affected_items: items,
      };
    }
    case 'quota_evidence_conflict': {
      m = hl.match(/(\d+) 个账户额度窗口/);
      return {
        ...f,
        title: 'Quota Reading Conflict or Expiry',
        category: 'Data Reliability',
        headline: m
          ? `${m[1]} quota window(s) reported conflicting or expired readings`
          : hl,
        metric_value: m ? `${m[1]} window(s)` : mv,
        benchmark: '0 anomalous windows',
        explanation:
          'Some quota probes conflicted across sources or expired; the hub is retaining the last stable reading.',
        recommendation:
          'Verify account login state and reset times, or click Calibrate on the quota card to update headroom.',
        affected_items: items,
      };
    }
    case 'fallback_pricing_share': {
      m = hl.match(/有 (.+?) 暂按默认费率估算/);
      return {
        ...f,
        title: 'Usage Estimated with Fallback Rates',
        category: 'Data Reliability',
        headline: m ? `${m[1]} currently estimated using default fallback rates` : hl,
        benchmark: '0 fallback tokens',
        explanation:
          'Some models have no formal rate card configured yet, so cost estimates may differ from provider invoices.',
        recommendation:
          'Open Quotas & Cost -> Edit Pricing to add rate cards and recompute affected records.',
        affected_items: items,
      };
    }
    default:
      return { ...f, affected_items: items };
  }
}
