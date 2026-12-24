import React, { Suspense, lazy, useCallback, useEffect, useRef, useState } from 'react';
import {
  Activity,
  Briefcase,
  Cpu,
  Database,
  FolderKanban,
  Gauge,
  HeartPulse,
  KeyRound,
  LayoutDashboard,
  ListChecks,
  Menu,
  Moon,
  Radio,
  RefreshCw,
  Sun,
  X,
} from 'lucide-react';
import {
  apiGet,
  apiPost,
  checkAuthStatus,
  clearStoredToken,
  connectSSE,
  isAbortError,
  isUnauthorizedError,
  loginWithToken,
} from './api';
import { fmtRelativeAgo, fmtTimeShort, localDateOffset } from './format';
import { useI18n } from './i18n';
import { localizeBackendError, localizeQuotaNote } from './i18n/backendText';
import { FreshnessResponse, OverviewResponse, QuotaAccount } from './types';
import type { CostModalTab } from './components/CostBreakdownModal';
import { OverviewView } from './views/OverviewView';

const DiagnosticsView = lazy(() => import('./views/DiagnosticsView').then((m) => ({ default: m.DiagnosticsView })));
const LiveLogView = lazy(() => import('./views/LiveLogView').then((m) => ({ default: m.LiveLogView })));
const ModelsView = lazy(() => import('./views/ModelsView').then((m) => ({ default: m.ModelsView })));
const ProjectsView = lazy(() => import('./views/ProjectsView').then((m) => ({ default: m.ProjectsView })));
const QuotasCostView = lazy(() => import('./views/QuotasCostView').then((m) => ({ default: m.QuotasCostView })));
const TasksView = lazy(() => import('./views/TasksView').then((m) => ({ default: m.TasksView })));
const WorkLedgerView = lazy(() => import('./views/WorkLedgerView').then((m) => ({ default: m.WorkLedgerView })));

const TaskDrawer = lazy(() => import('./components/TaskDrawer').then((m) => ({ default: m.TaskDrawer })));
const CalibrateModal = lazy(() => import('./components/CalibrateModal').then((m) => ({ default: m.CalibrateModal })));
const CostBreakdownModal = lazy(() =>
  import('./components/CostBreakdownModal').then((m) => ({ default: m.CostBreakdownModal }))
);
const ErrorEventsModal = lazy(() =>
  import('./components/ErrorEventsModal').then((m) => ({ default: m.ErrorEventsModal }))
);

type TabKey = 'overview' | 'work-ledger' | 'diagnostics' | 'tasks' | 'models' | 'projects' | 'quotas' | 'live';
type DatePreset = 'today' | 'yesterday' | '7d' | '30d' | 'ytd' | 'all' | 'custom';
type TaskSortField = 'last_active' | 'total_tokens' | 'cost_usd' | 'api_cost_usd';

const ViewFallback = () => {
  const { tr } = useI18n();
  return <div className="py-20 text-center text-xs text-slate-400">{tr('正在加载页面...', 'Loading view...')}</div>;
};

const OVERVIEW_SWR_PREFIX = 'usage_hub_overview_swr_v2';
const OVERVIEW_SWR_MAX_AGE_MS = 24 * 60 * 60 * 1000;

function swrStorageKey(scopeVersion: string): string {
  const origin = typeof window !== 'undefined' ? window.location.origin : 'local';
  return `${OVERVIEW_SWR_PREFIX}:${origin}:${scopeVersion || 'v1'}`;
}

function readOverviewSwr(expectedKey: string, scopeVersion: string): OverviewResponse | null {
  try {
    const raw = localStorage.getItem(swrStorageKey(scopeVersion));
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || parsed.key !== expectedKey || !parsed.data || typeof parsed.ts !== 'number') return null;
    if (Date.now() - parsed.ts > OVERVIEW_SWR_MAX_AGE_MS) return null;
    return parsed.data as OverviewResponse;
  } catch {
    return null;
  }
}

function writeOverviewSwr(key: string, scopeVersion: string, data: OverviewResponse): void {
  try {
    localStorage.setItem(swrStorageKey(scopeVersion), JSON.stringify({ key, ts: Date.now(), data }));
  } catch {
    // Ignore localStorage quota / private mode errors
  }
}

function clearAllOverviewSwr(): void {
  try {
    localStorage.removeItem('usage_hub_overview_swr_v1');
    const toRemove: string[] = [];
    for (let i = 0; i < localStorage.length; i += 1) {
      const k = localStorage.key(i);
      if (k && k.startsWith(OVERVIEW_SWR_PREFIX)) toRemove.push(k);
    }
    for (const k of toRemove) localStorage.removeItem(k);
  } catch {
    // ignore
  }
}

export default function App() {
  const { lang, tr, toggleLang } = useI18n();
  const [tab, setTab] = useState<TabKey>('overview');
  const [preset, setPreset] = useState<DatePreset>('today');
  const [startDate, setStartDate] = useState<string>(() => localDateOffset(0));
  const [endDate, setEndDate] = useState<string>(() => localDateOffset(0));
  const [heatmapDays, setHeatmapDays] = useState<number>(182);
  const [currency, setCurrency] = useState<'CNY' | 'USD'>(() => {
    try {
      const saved = localStorage.getItem('usage_hub_currency');
      if (saved === 'CNY' || saved === 'USD') return saved;
    } catch {
      // ignore
    }
    return lang === 'en' ? 'USD' : 'CNY';
  });

  const [isDark, setIsDark] = useState<boolean>(() => {
    const p = new URLSearchParams(window.location.search);
    const ht = (p.get('hana-theme') || '').toLowerCase();
    if (ht === 'light') return false;
    if (ht === 'dark') return true;
    const saved = localStorage.getItem('usage_hub_theme');
    return saved ? saved === 'dark' : true;
  });

  const [sseState, setSseState] = useState<'connected' | 'reconnecting'>('reconnecting');
  const [overviewSeq, setOverviewSeq] = useState<number>(0);
  const [viewSeq, setViewSeq] = useState<number>(0);
  const [quotasSeq, setQuotasSeq] = useState<number>(0);
  const [bundlesSeq, setBundlesSeq] = useState<number>(0);

  const [syncingNow, setSyncingNow] = useState(false);
  const [backfillingAll, setBackfillingAll] = useState(false);
  const [backfillNotice, setBackfillNotice] = useState<{ kind: 'running' | 'done'; added?: number } | null>(null);
  const [showHealth, setShowHealth] = useState(false);
  const [showMobileMore, setShowMobileMore] = useState(false);

  const initialKeyRef = useRef<string>(`${startDate}_${endDate}_${heatmapDays}`);
  // P0-3: Never hydrate SWR snapshot before auth status is verified
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [freshness, setFreshness] = useState<FreshnessResponse | null>(null);
  const [err, setErr] = useState<string>('');
  const overviewMemCacheRef = useRef<Map<string, OverviewResponse>>(new Map());
  const swrScopeRef = useRef<string>('v1');
  const [authChecking, setAuthChecking] = useState<boolean>(true);
  const [authLocked, setAuthLocked] = useState<boolean>(false);
  const [authTokenInput, setAuthTokenInput] = useState<string>('');
  const [authError, setAuthError] = useState<string>('');
  const [authBusy, setAuthBusy] = useState<boolean>(false);

  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [taskAgentFilter, setTaskAgentFilter] = useState<string>('all');
  const [taskModelFilter, setTaskModelFilter] = useState<string>('all');
  const [taskProjectFilter, setTaskProjectFilter] = useState<string>('all');
  const [taskBillingFilter, setTaskBillingFilter] = useState<string>('all');
  const [taskSortBy, setTaskSortBy] = useState<TaskSortField>('last_active');
  const [selectedModel, setSelectedModel] = useState<string | null>(null);
  const [calibrateAccount, setCalibrateAccount] = useState<QuotaAccount | null>(null);
  const [showErrorModal, setShowErrorModal] = useState<boolean>(false);
  const [costModalState, setCostModalState] = useState<{ open: boolean; tab: CostModalTab }>({
    open: false,
    tab: 'api',
  });

  const tabRef = useRef<TabKey>(tab);
  tabRef.current = tab;
  const presetRef = useRef<DatePreset>(preset);
  presetRef.current = preset;
  const endDateRef = useRef<string>(endDate);
  endDateRef.current = endDate;
  const serverTodayRef = useRef<string>(localDateOffset(0));
  if (freshness?.today) serverTodayRef.current = freshness.today;
  else if (overview?.range?.today) serverTodayRef.current = overview.range.today;
  const sseConnectedRef = useRef<boolean>(false);
  const hadConnectedOnceRef = useRef<boolean>(false);

  useEffect(() => {
    document.documentElement.classList.toggle('dark', isDark);
    localStorage.setItem('usage_hub_theme', isDark ? 'dark' : 'light');
  }, [isDark]);

  useEffect(() => {
    try {
      const saved = localStorage.getItem('usage_hub_currency');
      if (saved === 'CNY' || saved === 'USD') return;
    } catch {
      // ignore
    }
    setCurrency(lang === 'en' ? 'USD' : 'CNY');
  }, [lang]);

  // Listen to host postMessage theme updates (Antigravity MCP App / Hanako Webview host) without reloading iframe
  useEffect(() => {
    const onMsg = (ev: MessageEvent) => {
      if (window.parent !== window && ev.source !== window.parent) return;
      const orig = String(ev.origin || '');
      const allowedOrigin =
        orig === window.location.origin ||
        orig === '' ||
        orig === 'null' ||
        orig.startsWith('http://127.0.0.1') ||
        orig.startsWith('http://localhost') ||
        orig.startsWith('vscode-webview://') ||
        orig.startsWith('file://');
      if (!allowedOrigin) return;
      const d = ev.data;
      if (d && typeof d === 'object' && d.type === 'hub-theme' && (d.theme === 'dark' || d.theme === 'light')) {
        setIsDark(d.theme === 'dark');
      }
    };
    window.addEventListener('message', onMsg);
    return () => window.removeEventListener('message', onMsg);
  }, []);

  const lockAndPurgeCaches = useCallback((reason = '') => {
    clearStoredToken();
    clearAllOverviewSwr();
    overviewMemCacheRef.current.clear();
    setOverview(null);
    setFreshness(null);
    setAuthLocked(true);
    if (reason) setAuthError(reason);
  }, []);

  useEffect(() => {
    let active = true;
    checkAuthStatus()
      .then((st) => {
        if (!active) return;
        const scopeVer = st.config_version || 'v1';
        swrScopeRef.current = scopeVer;
        if (st.auth_required && !st.authenticated) {
          lockAndPurgeCaches();
        } else {
          setAuthLocked(false);
          const initKey = initialKeyRef.current;
          const cached = readOverviewSwr(initKey, scopeVer);
          if (cached) {
            overviewMemCacheRef.current.set(initKey, cached);
            setOverview((cur) => cur ?? cached);
          }
        }
      })
      .catch(() => {
        if (active) {
          // P0-3 fail closed: auth status check failure keeps UI locked and clears cached data
          lockAndPurgeCaches('无法验证访问权限，请确认本地服务已启动后重试');
        }
      })
      .finally(() => {
        if (active) setAuthChecking(false);
      });
    return () => {
      active = false;
    };
  }, [lockAndPurgeCaches]);

  const applyPreset = (p: DatePreset) => {
    setPreset(p);
    const serverToday = freshness?.today || overview?.range?.today || localDateOffset(0);
    if (p === 'today') {
      setStartDate(serverToday);
      setEndDate(serverToday);
    } else if (p === 'yesterday') {
      const y = localDateOffset(-1);
      setStartDate(y);
      setEndDate(y);
    } else if (p === '7d') {
      setStartDate(localDateOffset(-6));
      setEndDate(serverToday);
    } else if (p === '30d') {
      setStartDate(localDateOffset(-29));
      setEndDate(serverToday);
    } else if (p === 'ytd') {
      setStartDate(`${serverToday.slice(0, 4)}-01-01`);
      setEndDate(serverToday);
    } else if (p === 'all') {
      setStartDate('all');
      setEndDate('all');
    }
  };

  // Atomic task navigation: always writes full filter tuple so stale billing/agent filters never leak
  const navigateToTasks = useCallback(
    (opts: {
      agent?: string;
      model?: string;
      project?: string;
      billingType?: string;
      sortBy?: TaskSortField;
    }) => {
      setTaskAgentFilter(opts.agent ?? 'all');
      setTaskModelFilter(opts.model ?? 'all');
      setTaskProjectFilter(opts.project ?? 'all');
      setTaskBillingFilter(opts.billingType ?? 'all');
      setTaskSortBy(opts.sortBy ?? 'last_active');
      setTab('tasks');
    },
    []
  );

  const resetTaskFilters = useCallback(() => {
    setTaskAgentFilter('all');
    setTaskModelFilter('all');
    setTaskProjectFilter('all');
    setTaskBillingFilter('all');
    setTaskSortBy('last_active');
  }, []);

  const fetchFreshness = useCallback((signal?: AbortSignal) => {
    apiGet<FreshnessResponse>('api/v1/freshness', undefined, { signal })
      .then((res) => {
        setFreshness(res);
        // Auto-advance 'today' / 'ytd' preset cleanly across server timezone midnight
        if (presetRef.current === 'today' && res.today) {
          setStartDate((cur) => (cur !== res.today ? res.today : cur));
          setEndDate((cur) => (cur !== res.today ? res.today : cur));
        } else if (presetRef.current === 'ytd' && res.today) {
          const yStart = `${res.today.slice(0, 4)}-01-01`;
          setStartDate((cur) => (cur !== yStart ? yStart : cur));
          setEndDate((cur) => (cur !== res.today ? res.today : cur));
        }
      })
      .catch(() => {});
  }, []);

  // SWR fetch /overview: paint cached preset immediately at 0ms, then seamlessly hydrate fresh data
  useEffect(() => {
    if (authChecking || authLocked) return;
    if (tab !== 'overview' && overview !== null) return;
    const cacheKey = `${startDate}_${endDate}_${heatmapDays}`;
    const memHit = overviewMemCacheRef.current.get(cacheKey);
    if (memHit) {
      setOverview(memHit);
    }
    const ac = new AbortController();
    apiGet<OverviewResponse>(
      'api/v1/overview',
      {
        start_date: startDate,
        end_date: endDate,
        heatmap_days: heatmapDays,
      },
      { signal: ac.signal }
    )
      .then((res) => {
        setOverview(res);
        setErr('');
        if (overviewMemCacheRef.current.size >= 16) {
          const oldest = overviewMemCacheRef.current.keys().next().value;
          if (oldest) overviewMemCacheRef.current.delete(oldest);
        }
        overviewMemCacheRef.current.set(cacheKey, res);
        // Persist latest default/today snapshot for instant paint on next authenticated dashboard open
        if (presetRef.current === 'today' || cacheKey === `${res.range?.today}_${res.range?.today}_${heatmapDays}`) {
          writeOverviewSwr(
            `${res.range?.today || startDate}_${res.range?.today || endDate}_${heatmapDays}`,
            swrScopeRef.current,
            res
          );
        }
        if (presetRef.current === 'today' && res.range?.today) {
          setStartDate((cur) => (cur !== res.range.today ? res.range.today : cur));
          setEndDate((cur) => (cur !== res.range.today ? res.range.today : cur));
        } else if (presetRef.current === 'ytd' && res.range?.today) {
          const yStart = `${res.range.today.slice(0, 4)}-01-01`;
          setStartDate((cur) => (cur !== yStart ? yStart : cur));
          setEndDate((cur) => (cur !== res.range.today ? res.range.today : cur));
        }
      })
      .catch((ex) => {
        if (isUnauthorizedError(ex)) {
          lockAndPurgeCaches();
          return;
        }
        if (!isAbortError(ex)) {
          setErr(ex?.message || '连接 Agent Usage Hub 失败');
        }
      });
    return () => {
      ac.abort();
    };
  }, [authChecking, authLocked, tab, startDate, endDate, heatmapDays, overviewSeq, lockAndPurgeCaches]);

  // Scoped SSE refresh with visibility pause, 2.5s sync storm throttling, and static-range guard
  useEffect(() => {
    if (authChecking || authLocked) return;
    let debounceTimer: number | null = null;
    let pendingKinds = new Set<string>();
    let lastLiveFlushAt = 0;

    const IMMEDIATE_KINDS = new Set([
      'pricing_updated',
      'subscriptions_updated',
      'quota_calibrated',
      'quota_evidence_changed',
      'codex_backfill_updated',
      'ag_duplicates_cleaned',
      'bundle_updated',
      'ledger_published',
      'reconnect',
    ]);

    const flushKinds = () => {
      debounceTimer = null;
      if (document.hidden) return;
      if (pendingKinds.size === 0) return;
      const kinds = Array.from(pendingKinds);
      pendingKinds.clear();
      lastLiveFlushAt = Date.now();
      const active = tabRef.current;

      const hasConfigOrExplicitChange = kinds.some((k) => IMMEDIATE_KINDS.has(k));
      const hasDataChange = kinds.some((k) =>
        [
          'collector_sync',
          'ingest',
          'activity_changed',
          'ledger_published',
          'pricing_updated',
          'subscriptions_updated',
          'codex_backfill_updated',
          'ag_duplicates_cleaned',
          'reconnect',
          'fallback',
        ].includes(k)
      );
      const hasQuotaChange = kinds.some((k) =>
        [
          'quota_polled',
          'quota_calibrated',
          'quota_evidence_changed',
          'pricing_updated',
          'subscriptions_updated',
          'reconnect',
          'fallback',
        ].includes(k)
      );
      const hasBundleChange = kinds.some((k) =>
        ['bundle_updated', 'collector_sync', 'pricing_updated'].includes(k)
      );

      // Historical static date range (end_date strictly before today) does not need heavy refetches on routine today syncs
      const curEnd = endDateRef.current;
      const isStaticHistoricalRange =
        curEnd !== 'all' && /^\d{4}-\d{2}-\d{2}$/.test(curEnd) && curEnd < serverTodayRef.current;

      if (isStaticHistoricalRange && !hasConfigOrExplicitChange && !hasQuotaChange) {
        fetchFreshness();
        return;
      }

      if (active === 'overview') {
        if (hasDataChange || hasQuotaChange) setOverviewSeq((n) => n + 1);
      } else {
        fetchFreshness();
        if (active === 'quotas') {
          if (hasQuotaChange || hasDataChange) setQuotasSeq((n) => n + 1);
        } else if (hasDataChange) {
          setViewSeq((n) => n + 1);
        }
        if (active === 'tasks' && hasBundleChange) {
          setBundlesSeq((n) => n + 1);
        }
      }
    };

    const scheduleFlush = (immediate: boolean) => {
      if (document.hidden) return;
      const now = Date.now();
      const delay = immediate ? 250 : Math.max(400, 2500 - (now - lastLiveFlushAt));
      if (debounceTimer) window.clearTimeout(debounceTimer);
      debounceTimer = window.setTimeout(flushKinds, delay);
    };

    const enqueueKind = (kind: string) => {
      const k = kind || 'collector_sync';
      pendingKinds.add(k);
      scheduleFlush(IMMEDIATE_KINDS.has(k));
    };

    const onVisibilityChange = () => {
      if (!document.hidden && pendingKinds.size > 0) {
        scheduleFlush(true);
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    const close = connectSSE(
      (payload) => {
        enqueueKind(String(payload?.kind || 'collector_sync'));
      },
      (st) => {
        setSseState(st);
        const nowConn = st === 'connected';
        if (nowConn && !sseConnectedRef.current && hadConnectedOnceRef.current) {
          enqueueKind('reconnect');
        }
        if (nowConn) hadConnectedOnceRef.current = true;
        sseConnectedRef.current = nowConn;
      }
    );

    // Fallback poll ONLY runs when SSE is disconnected and tab is visible
    const fallbackTimer = window.setInterval(() => {
      if (!sseConnectedRef.current && !document.hidden) {
        enqueueKind('fallback');
      }
    }, 15000);

    return () => {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      if (debounceTimer) window.clearTimeout(debounceTimer);
      window.clearInterval(fallbackTimer);
      close();
    };
  }, [authChecking, authLocked, fetchFreshness]);

  const handleLoginSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!authTokenInput.trim()) {
      setAuthError('请输入访问口令');
      return;
    }
    setAuthBusy(true);
    setAuthError('');
    try {
      await loginWithToken(authTokenInput);
      setAuthTokenInput('');
      setAuthLocked(false);
      setOverviewSeq((n) => n + 1);
      setQuotasSeq((n) => n + 1);
      setViewSeq((n) => n + 1);
    } catch (ex: any) {
      setAuthError(ex?.message || '验证失败');
    } finally {
      setAuthBusy(false);
    }
  };

  const bumpAllVisible = () => {
    setOverviewSeq((n) => n + 1);
    setViewSeq((n) => n + 1);
    setQuotasSeq((n) => n + 1);
    setBundlesSeq((n) => n + 1);
    fetchFreshness();
  };

  const triggerManualSync = async () => {
    setSyncingNow(true);
    try {
      await apiPost('api/v1/sync/now', {});
      bumpAllVisible();
    } catch (ex: any) {
      setErr(ex?.message || '手动同步失败');
    } finally {
      setSyncingNow(false);
    }
  };

  const triggerBackfillAll = async () => {
    setBackfillingAll(true);
    setBackfillNotice({ kind: 'running' });
    try {
      await apiPost('api/v1/sync/backfill_all', {});
      const poll = window.setInterval(async () => {
        try {
          const st = await apiGet<{ running: boolean; last_result?: any }>('api/v1/sync/backfill_status');
          if (!st.running) {
            window.clearInterval(poll);
            setBackfillingAll(false);
            const added = st.last_result?.total_inserted_events ?? 0;
            setBackfillNotice({ kind: 'done', added });
            bumpAllVisible();
            window.setTimeout(() => setBackfillNotice(null), 6000);
          }
        } catch {
          window.clearInterval(poll);
          setBackfillingAll(false);
        }
      }, 2500);
    } catch {
      setBackfillingAll(false);
      setBackfillNotice(null);
    }
  };

  const displayAuthError = (msg: string) => {
    if (msg === '无法验证访问权限，请确认本地服务已启动后重试') {
      return tr(msg, 'Unable to verify access. Make sure the local server is running and retry.');
    }
    if (msg === '请输入访问口令') return tr(msg, 'Please enter your access token.');
    if (msg === '验证失败') return tr(msg, 'Verification failed');
    return localizeBackendError(msg, lang);
  };

  const displayErr = (msg: string) => {
    if (msg === '连接 Agent Usage Hub 失败') return tr(msg, 'Failed to connect to Agent Usage Hub');
    if (msg === '手动同步失败') return tr(msg, 'Manual sync failed');
    return localizeBackendError(msg, lang);
  };

  const diagAlerts =
    (overview?.diagnostics_summary?.summary.critical_count || 0) +
    (overview?.diagnostics_summary?.summary.warning_count || 0);

  const navItems: { key: TabKey; label: string; shortLabel?: string; icon: React.ReactNode; mobile?: boolean; badge?: number }[] = [
    { key: 'overview', label: tr('总览', 'Overview'), icon: <LayoutDashboard className="h-4 w-4" />, mobile: true },
    { key: 'work-ledger', label: tr('工作台账', 'Ledger'), shortLabel: tr('台账', 'Ledger'), icon: <Briefcase className="h-4 w-4" /> },
    { key: 'tasks', label: tr('任务', 'Tasks'), icon: <ListChecks className="h-4 w-4" />, mobile: true },
    { key: 'quotas', label: tr('额度与成本', 'Quotas'), shortLabel: tr('额度', 'Quotas'), icon: <Gauge className="h-4 w-4" />, mobile: true },
    { key: 'diagnostics', label: tr('诊断', 'Health'), icon: <HeartPulse className="h-4 w-4" />, mobile: true, badge: diagAlerts },
    { key: 'models', label: tr('模型', 'Models'), icon: <Cpu className="h-4 w-4" /> },
    { key: 'projects', label: tr('项目', 'Projects'), icon: <FolderKanban className="h-4 w-4" /> },
    { key: 'live', label: tr('实时流水', 'Live'), icon: <Radio className="h-4 w-4" /> },
  ];

  const fx = overview?.exchange_rate_cny_per_usd || 7.25;
  const resolvedStart = startDate === 'all' ? overview?.all_time?.earliest_date || localDateOffset(-29) : startDate;
  const resolvedEnd = endDate === 'all' ? freshness?.today || localDateOffset(0) : endDate;
  const latestUpdatedAt = freshness?.last_updated_at || overview?.last_updated_at;
  const secondaryActive = tab === 'work-ledger' || tab === 'models' || tab === 'projects' || tab === 'live';

  return (
    <div className={`min-h-screen pb-16 md:pb-6 ${isDark ? 'bg-slate-950 text-slate-100' : 'bg-slate-50 text-slate-900'}`}>
      {/* Top Bar */}
      <header className={`sticky top-0 z-30 border-b backdrop-blur-md ${isDark ? 'border-slate-800/90 bg-slate-950/85' : 'border-slate-200 bg-white/90'}`}>
        <div className="mx-auto flex max-w-[1600px] flex-wrap items-center justify-between gap-2 px-3 py-2 sm:px-5 sm:py-2.5">
          <div className="flex items-center gap-3">
            <div className="flex items-center gap-2">
              <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-indigo-600 text-white">
                <Activity className="h-4 w-4" />
              </div>
              <div className="leading-tight">
                <div className="text-sm font-bold tracking-tight">Agent Usage Hub</div>
                <div className="hidden text-[10px] text-slate-400 lg:block">Codex · Antigravity · Kimi · Hanako · Claude</div>
              </div>
            </div>

            <nav className="hidden items-center gap-1 md:flex">
              {navItems.map((it) => (
                <button
                  key={it.key}
                  type="button"
                  onClick={() => setTab(it.key)}
                  className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium whitespace-nowrap transition ${
                    tab === it.key
                      ? 'bg-indigo-600 text-white shadow-sm'
                      : isDark
                      ? 'text-slate-300 hover:bg-slate-800'
                      : 'text-slate-600 hover:bg-slate-100'
                  }`}
                >
                  {it.icon}
                  <span>{it.label}</span>
                  {it.badge && it.badge > 0 ? (
                    <span
                      className={`ml-0.5 rounded-full px-1.5 py-0.2 text-[10px] font-bold ${
                        tab === it.key ? 'bg-white/20 text-white' : 'bg-rose-500/20 text-rose-400'
                      }`}
                    >
                      {it.badge}
                    </span>
                  ) : null}
                </button>
              ))}
            </nav>
          </div>

          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            {/* Date Preset Pills — includes 今年 (YTD) and 迄今为止 (All-time) */}
            <div className={`inline-flex items-center rounded-lg border p-0.5 ${isDark ? 'border-slate-800 bg-slate-900' : 'border-slate-200 bg-slate-100'}`}>
              {([
                ['today', tr('今日', 'Today')],
                ['yesterday', tr('昨日', '1d')],
                ['7d', tr('7天', '7d')],
                ['30d', tr('30天', '30d')],
                ['ytd', tr('今年', 'YTD')],
                ['all', tr('迄今为止', 'All')],
              ] as const).map(([k, lbl]) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => applyPreset(k)}
                  className={`rounded-md px-2 py-1 text-[11px] font-medium whitespace-nowrap transition ${
                    preset === k
                      ? 'bg-indigo-600 text-white'
                      : isDark
                      ? 'text-slate-400 hover:text-slate-200'
                      : 'text-slate-600 hover:text-slate-900'
                  }`}
                >
                  {lbl}
                </button>
              ))}
            </div>

            {preset === 'all' && (
              <button
                type="button"
                onClick={triggerBackfillAll}
                disabled={backfillingAll}
                title={tr('扫描本机更早期的历史日志文件并导入', 'Scan and import older local session logs')}
                className={`inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-[11px] whitespace-nowrap transition ${
                  isDark
                    ? 'border-indigo-500/40 bg-indigo-500/15 text-indigo-300 hover:bg-indigo-500/25'
                    : 'border-indigo-300 bg-indigo-50 text-indigo-700'
                }`}
              >
                <Database className={`h-3 w-3 ${backfillingAll ? 'animate-pulse' : ''}`} />
                {backfillingAll ? tr('导入中...', 'Importing...') : tr('补全更早历史', 'Backfill Logs')}
              </button>
            )}

            <div className="hidden items-center gap-1 lg:flex">
              <input
                type="date"
                aria-label={tr('开始日期', 'Start date')}
                value={resolvedStart}
                onChange={(e) => {
                  setPreset('custom');
                  setStartDate(e.target.value);
                  if (e.target.value > resolvedEnd) setEndDate(e.target.value);
                  else setEndDate(resolvedEnd);
                }}
                className={`rounded-md border px-1.5 py-1 text-[11px] tabular-nums ${
                  isDark ? 'border-slate-800 bg-slate-900 text-slate-200' : 'border-slate-300 bg-white text-slate-700'
                }`}
              />
              <span className="text-slate-500">~</span>
              <input
                type="date"
                aria-label={tr('结束日期', 'End date')}
                value={resolvedEnd}
                onChange={(e) => {
                  setPreset('custom');
                  setEndDate(e.target.value);
                  if (e.target.value < resolvedStart) setStartDate(e.target.value);
                  else setStartDate(resolvedStart);
                }}
                className={`rounded-md border px-1.5 py-1 text-[11px] tabular-nums ${
                  isDark ? 'border-slate-800 bg-slate-900 text-slate-200' : 'border-slate-300 bg-white text-slate-700'
                }`}
              />
            </div>

            {/* Live SSE & Freshness Pill */}
            <div className="relative">
              <button
                type="button"
                onClick={() => setShowHealth((v) => !v)}
                title={tr('查看数据同步状态', 'View collector sync status')}
                className={`inline-flex items-center gap-1.5 rounded-lg border px-2 py-1 text-[11px] tabular-nums whitespace-nowrap ${
                  isDark ? 'border-slate-800 bg-slate-900 hover:border-slate-700' : 'border-slate-200 bg-white hover:border-slate-300'
                }`}
              >
                <span
                  className={`h-2 w-2 rounded-full ${
                    sseState === 'connected' ? 'bg-emerald-400 shadow-[0_0_6px_#34d399]' : 'bg-amber-400 animate-pulse'
                  }`}
                />
                <span className="hidden sm:inline">
                  {sseState === 'connected' ? tr('实时', 'Live') : tr('重连中', 'Syncing')} · {fmtTimeShort(latestUpdatedAt)}
                </span>
                <span className="sm:hidden">{fmtTimeShort(latestUpdatedAt)}</span>
              </button>

              {showHealth && overview && (
                <div
                  className={`absolute right-0 mt-2 w-72 rounded-xl border p-3 shadow-xl ${
                    isDark ? 'border-slate-700 bg-slate-900 text-slate-100' : 'border-slate-200 bg-white text-slate-900'
                  }`}
                >
                  <div className="mb-2 flex items-center justify-between text-xs font-semibold">
                    <span>{tr('数据同步状态', 'Sync Status')}</span>
                    <span className="text-[10px] font-normal text-slate-400">
                      {tr('历史最早 {date}', 'Since {date}', { date: overview.all_time?.earliest_date || '—' })}
                    </span>
                  </div>
                  <div className="space-y-1.5 text-xs">
                    {overview.heartbeats.map((hb) => (
                      <div key={hb.adapter_id} className="flex items-center justify-between gap-2">
                        <span className="flex items-center gap-1.5 min-w-0">
                          <span
                            className={`h-2 w-2 shrink-0 rounded-full ${
                              hb.status === 'ok'
                                ? 'bg-emerald-400'
                                : hb.status === 'degraded'
                                ? 'bg-amber-400'
                                : 'bg-rose-400'
                            }`}
                          />
                          <span className="truncate font-mono" title={localizeQuotaNote(hb.error_message, lang) || hb.status}>
                            {hb.adapter_id}
                          </span>
                        </span>
                        <span className="shrink-0 text-[11px] text-slate-400 tabular-nums">{fmtRelativeAgo(hb.last_sync_at)}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>

            <button
              type="button"
              onClick={triggerManualSync}
              disabled={syncingNow}
              title={tr('立即同步全部日志与余额', 'Sync all logs and balances now')}
              aria-label={tr('立即同步全部日志与余额', 'Sync all logs and balances now')}
              className={`shrink-0 rounded-lg border p-1.5 ${isDark ? 'border-slate-800 bg-slate-900 hover:bg-slate-800' : 'border-slate-200 bg-white hover:bg-slate-100'}`}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${syncingNow ? 'animate-spin text-indigo-400' : ''}`} />
            </button>

            <button
              type="button"
              onClick={() =>
                setCurrency((c) => {
                  const next = c === 'CNY' ? 'USD' : 'CNY';
                  try {
                    localStorage.setItem('usage_hub_currency', next);
                  } catch {
                    // ignore
                  }
                  return next;
                })
              }
              title={tr('切换显示币种（人民币 / 美元）', 'Switch display currency (CNY / USD)')}
              aria-label={tr('切换显示币种', 'Switch display currency')}
              className={`shrink-0 whitespace-nowrap rounded-lg border px-2 py-1 text-[11px] font-semibold ${isDark ? 'border-slate-800 bg-slate-900 hover:bg-slate-800' : 'border-slate-200 bg-white hover:bg-slate-100'}`}
            >
              {currency === 'CNY' ? '¥' : '$'}
            </button>

            <button
              type="button"
              data-lang-toggle="true"
              onClick={toggleLang}
              title={lang === 'en' ? '切换到简体中文' : 'Switch to English'}
              aria-label={lang === 'en' ? '切换到简体中文' : 'Switch to English'}
              className={`shrink-0 whitespace-nowrap rounded-lg border px-2 py-1 text-[11px] font-semibold transition ${isDark ? 'border-slate-800 bg-slate-900 hover:bg-slate-800' : 'border-slate-200 bg-white hover:bg-slate-100'}`}
            >
              {lang === 'en' ? '中' : 'EN'}
            </button>

            <button
              type="button"
              onClick={() => setIsDark((d) => !d)}
              className={`shrink-0 rounded-lg border p-1.5 ${isDark ? 'border-slate-800 bg-slate-900 hover:bg-slate-800' : 'border-slate-200 bg-white hover:bg-slate-100'}`}
              title={tr('切换深色/浅色主题', 'Toggle dark/light theme')}
              aria-label={tr('切换深色/浅色主题', 'Toggle dark/light theme')}
            >
              {isDark ? <Sun className="h-3.5 w-3.5" /> : <Moon className="h-3.5 w-3.5" />}
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-[1600px] px-3 py-4 sm:px-5">
        {authLocked ? (
          <div className="mx-auto my-16 max-w-sm rounded-2xl border border-slate-800 bg-slate-900/90 p-6 shadow-2xl">
            <div className="flex items-center gap-2.5 text-sm font-bold text-slate-100">
              <KeyRound className="h-4 w-4 text-indigo-400" />
              <span>{tr('需要访问口令', 'Access Token Required')}</span>
            </div>
            <p className="mt-2 text-xs leading-relaxed text-slate-400">
              {tr('当前看板已启用口令保护，请输入访问口令后继续。', 'This dashboard is token-protected. Enter your access token to continue.')}
            </p>
            <form onSubmit={handleLoginSubmit} className="mt-4 space-y-3">
              <input
                type="password"
                value={authTokenInput}
                onChange={(e) => setAuthTokenInput(e.target.value)}
                placeholder={tr('请输入访问口令', 'Enter access token')}
                autoFocus
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100 focus:border-indigo-500 focus:outline-none"
              />
              {authError && <div className="text-xs text-rose-400">{displayAuthError(authError)}</div>}
              <button
                type="submit"
                disabled={authBusy}
                className="w-full rounded-lg bg-indigo-600 px-3 py-2 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-50"
              >
                {authBusy ? tr('验证中...', 'Verifying...') : tr('解锁看板', 'Unlock Dashboard')}
              </button>
            </form>
          </div>
        ) : (
        <>
        {err && (
          <div className="mb-4 flex items-center justify-between gap-2 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-2.5 text-xs text-rose-300">
            <span>
              {overview
                ? tr('刷新失败（当前展示上次已同步的数据 {start} ~ {end}）：{msg}', 'Refresh failed (showing last synced data {start} ~ {end}): {msg}', {
                    start: overview.range.start_date,
                    end: overview.range.end_date,
                    msg: displayErr(err),
                  })
                : displayErr(err)}
            </span>
            <button
              type="button"
              onClick={bumpAllVisible}
              className="shrink-0 rounded bg-rose-500/20 px-2.5 py-1 font-medium text-rose-200 hover:bg-rose-500/30"
            >
              {tr('重试', 'Retry')}
            </button>
          </div>
        )}
        {backfillNotice && (
          <div className="mb-4 rounded-xl border border-indigo-500/40 bg-indigo-500/10 px-4 py-2.5 text-xs text-indigo-300">
            {backfillNotice.kind === 'running'
              ? tr('正在后台导入更早历史日志...', 'Importing older historical logs in the background...')
              : tr('历史记录补全完成（新增 {count} 条记录）', 'History backfill complete ({count} new events)', {
                  count: backfillNotice.added ?? 0,
                })}
          </div>
        )}

        {tab === 'overview' &&
          (overview ? (
            <OverviewView
              data={overview}
              currency={currency}
              isDark={isDark}
              heatmapDays={heatmapDays}
              onHeatmapDaysChange={setHeatmapDays}
              onSelectAgent={(agId) => navigateToTasks({ agent: agId })}
              onSelectTask={(tid) => setSelectedTaskId(tid)}
              onSelectModel={(m) => {
                setSelectedModel(m);
                setTab('models');
              }}
              onSelectDate={(d) => {
                setPreset('custom');
                setStartDate(d);
                setEndDate(d);
              }}
              onCalibrateQuota={(acct) => setCalibrateAccount(acct)}
              onOpenDiagnostics={() => setTab('diagnostics')}
              onOpenQuotas={() => setTab('quotas')}
              onOpenErrors={() => setShowErrorModal(true)}
              onOpenCostBreakdown={(t = 'api') => setCostModalState({ open: true, tab: t })}
            />
          ) : (
            <div className="py-24 text-center text-sm text-slate-400">{tr('正在加载实时用量数据...', 'Loading live usage data...')}</div>
          ))}

        <Suspense fallback={<ViewFallback />}>
          {tab === 'work-ledger' && (
            <WorkLedgerView
              startDate={startDate}
              endDate={endDate}
              refreshSeq={viewSeq}
              currency={currency}
              fx={fx}
              isDark={isDark}
              onSelectTask={(tid) => setSelectedTaskId(tid)}
            />
          )}

          {tab === 'diagnostics' && (
            <DiagnosticsView
              startDate={startDate}
              endDate={endDate}
              refreshSeq={viewSeq}
              currency={currency}
              isDark={isDark}
              onSelectTask={(tid) => setSelectedTaskId(tid)}
            />
          )}

          {tab === 'tasks' && (
            <TasksView
              startDate={startDate}
              endDate={endDate}
              initialAgent={taskAgentFilter}
              initialModel={taskModelFilter}
              initialProject={taskProjectFilter}
              initialBillingType={taskBillingFilter}
              initialSortBy={taskSortBy}
              refreshSeq={viewSeq}
              bundlesSeq={bundlesSeq}
              currency={currency}
              fx={fx}
              isDark={isDark}
              onSelectTask={(tid) => setSelectedTaskId(tid)}
              onResetFilters={resetTaskFilters}
            />
          )}

          {tab === 'models' && (
            <ModelsView
              startDate={startDate}
              endDate={endDate}
              selectedModelInitial={selectedModel}
              refreshSeq={viewSeq}
              currency={currency}
              fx={fx}
              isDark={isDark}
              onSelectTask={(tid) => setSelectedTaskId(tid)}
            />
          )}

          {tab === 'projects' && (
            <ProjectsView
              startDate={startDate}
              endDate={endDate}
              refreshSeq={viewSeq}
              currency={currency}
              fx={fx}
              isDark={isDark}
              onSelectProject={(proj) => navigateToTasks({ project: proj })}
            />
          )}

          {tab === 'quotas' && (
            <QuotasCostView
              startDate={startDate}
              endDate={endDate}
              refreshSeq={quotasSeq}
              currency={currency}
              isDark={isDark}
              onCalibrateQuota={(acct) => setCalibrateAccount(acct)}
              onPricingSaved={bumpAllVisible}
              onOpenCostBreakdown={(t = 'api') => setCostModalState({ open: true, tab: t })}
            />
          )}

          {tab === 'live' && (
            <LiveLogView
              refreshSeq={viewSeq}
              currency={currency}
              fx={fx}
              isDark={isDark}
              onSelectTask={(tid) => setSelectedTaskId(tid)}
            />
          )}
        </Suspense>
        </>
        )}
      </main>

      {/* Mobile / Narrow Sidebar "More" Drawer Sheet */}
      {showMobileMore && (
        <div
          className="fixed inset-0 z-40 flex items-end bg-black/55 md:hidden"
          onClick={() => setShowMobileMore(false)}
        >
          <div
            className={`w-full rounded-t-2xl border-t p-4 pb-6 shadow-2xl ${
              isDark ? 'border-slate-800 bg-slate-900 text-slate-100' : 'border-slate-200 bg-white text-slate-900'
            }`}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="mb-3 flex items-center justify-between text-xs font-semibold">
              <span>{tr('更多页面与日期范围', 'More Views & Date Range')}</span>
              <button
                type="button"
                onClick={() => setShowMobileMore(false)}
                aria-label={tr('关闭', 'Close')}
                className="rounded p-1 text-slate-400 hover:bg-slate-800/50"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="grid grid-cols-3 gap-2 text-xs">
              {navItems
                .filter((i) => !i.mobile)
                .map((it) => (
                  <button
                    key={it.key}
                    type="button"
                    onClick={() => {
                      setTab(it.key);
                      setShowMobileMore(false);
                    }}
                    className={`flex flex-col items-center justify-center gap-1 rounded-xl border py-3 font-medium ${
                      tab === it.key
                        ? 'border-indigo-500 bg-indigo-600 text-white'
                        : isDark
                        ? 'border-slate-800 bg-slate-950/70 text-slate-300'
                        : 'border-slate-200 bg-slate-50 text-slate-700'
                    }`}
                  >
                    {it.icon}
                    <span>{it.label}</span>
                  </button>
                ))}
            </div>
            <div className="mt-3 border-t border-slate-800/60 pt-3">
              <div className="mb-1.5 text-[11px] text-slate-400">{tr('自定义日期区间', 'Custom Date Range')}</div>
              <div className="flex items-center gap-2 text-xs">
                <input
                  type="date"
                  aria-label={tr('开始日期', 'Start date')}
                  value={resolvedStart}
                  onChange={(e) => {
                    setPreset('custom');
                    setStartDate(e.target.value);
                    if (e.target.value > resolvedEnd) setEndDate(e.target.value);
                    else setEndDate(resolvedEnd);
                  }}
                  className={`flex-1 rounded-lg border px-2 py-1.5 text-xs tabular-nums ${
                    isDark ? 'border-slate-700 bg-slate-950 text-slate-200' : 'border-slate-300 bg-white text-slate-700'
                  }`}
                />
                <span className="text-slate-500">~</span>
                <input
                  type="date"
                  aria-label={tr('结束日期', 'End date')}
                  value={resolvedEnd}
                  onChange={(e) => {
                    setPreset('custom');
                    setEndDate(e.target.value);
                    if (e.target.value < resolvedStart) setStartDate(e.target.value);
                    else setStartDate(resolvedStart);
                  }}
                  className={`flex-1 rounded-lg border px-2 py-1.5 text-xs tabular-nums ${
                    isDark ? 'border-slate-700 bg-slate-950 text-slate-200' : 'border-slate-300 bg-white text-slate-700'
                  }`}
                />
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Mobile Bottom Fixed Navigation (5 slots including "更多") */}
      <nav
        className={`fixed bottom-0 left-0 right-0 z-30 grid grid-cols-5 border-t md:hidden ${
          isDark ? 'border-slate-800 bg-slate-950/95' : 'border-slate-200 bg-white/95'
        }`}
      >
        {navItems
          .filter((i) => i.mobile)
          .map((it) => (
            <button
              key={it.key}
              type="button"
              onClick={() => {
                setShowMobileMore(false);
                setTab(it.key);
              }}
              className={`flex flex-col items-center justify-center gap-0.5 py-2 text-[11px] font-medium ${
                tab === it.key ? 'text-indigo-400' : 'text-slate-500'
              }`}
            >
              {it.icon}
              <span>{it.shortLabel || it.label}</span>
            </button>
          ))}
        <button
          type="button"
          onClick={() => setShowMobileMore((v) => !v)}
          className={`flex flex-col items-center justify-center gap-0.5 py-2 text-[11px] font-medium ${
            showMobileMore || secondaryActive ? 'text-indigo-400' : 'text-slate-500'
          }`}
        >
          <Menu className="h-4 w-4" />
          <span>{tr('更多', 'More')}</span>
        </button>
      </nav>

      {/* Lazy-mounted Modals & Drawers */}
      <Suspense fallback={null}>
        {selectedTaskId && (
          <TaskDrawer
            taskId={selectedTaskId}
            onClose={() => setSelectedTaskId(null)}
            onSelectTask={(tid) => setSelectedTaskId(tid)}
            currency={currency}
            fx={fx}
            isDark={isDark}
          />
        )}

        {calibrateAccount && (
          <CalibrateModal
            account={calibrateAccount}
            onClose={() => setCalibrateAccount(null)}
            onSaved={() => {
              setQuotasSeq((n) => n + 1);
              setOverviewSeq((n) => n + 1);
            }}
            isDark={isDark}
          />
        )}

        {showErrorModal && (
          <ErrorEventsModal
            open={showErrorModal}
            startDate={startDate}
            endDate={endDate}
            currency={currency}
            fx={fx}
            isDark={isDark}
            onClose={() => setShowErrorModal(false)}
            onSelectTask={(tid) => setSelectedTaskId(tid)}
          />
        )}

        {costModalState.open && (
          <CostBreakdownModal
            open={costModalState.open}
            initialTab={costModalState.tab}
            startDate={startDate}
            endDate={endDate}
            currency={currency}
            fx={fx}
            isDark={isDark}
            onClose={() => setCostModalState((s) => ({ ...s, open: false }))}
            onSelectTask={(tid) => setSelectedTaskId(tid)}
            onOpenApiTasks={(billing = 'api') =>
              navigateToTasks({
                billingType: billing,
                sortBy: billing === 'api' ? 'api_cost_usd' : 'cost_usd',
              })
            }
            onOpenQuotas={() => setTab('quotas')}
          />
        )}
      </Suspense>
    </div>
  );
}
