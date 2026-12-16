import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';

const DEFAULT_HUB_BASE = 'http://127.0.0.1:8787/';

const frame = document.getElementById('hub-frame') as HTMLIFrameElement;
const overlay = document.getElementById('status-overlay') as HTMLDivElement;
const statusTitle = document.getElementById('status-title') as HTMLDivElement;
const statusDesc = document.getElementById('status-desc') as HTMLDivElement;
const retryBtn = document.getElementById('btn-retry') as HTMLButtonElement;
const externalBtn = document.getElementById('btn-external') as HTMLButtonElement;

let currentTheme: 'dark' | 'light' = 'dark';
let currentBaseUrl = DEFAULT_HUB_BASE;
let pendingBootstrapCode = '';
let loadedUrl = '';

function normalizeBaseUrl(raw?: string): string {
  if (!raw || typeof raw !== 'string') return currentBaseUrl;
  const trimmed = raw.trim();
  if (!/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?(\/|$)/.test(trimmed)) return currentBaseUrl;
  return trimmed.endsWith('/') ? trimmed : `${trimmed}/`;
}

function buildTargetUrl(theme: 'dark' | 'light'): string {
  if (pendingBootstrapCode) {
    const code = pendingBootstrapCode;
    pendingBootstrapCode = '';
    const u = new URL('api/v1/auth/bootstrap', currentBaseUrl);
    u.searchParams.set('code', code);
    u.searchParams.set('theme', theme);
    return u.toString();
  }
  const u = new URL(currentBaseUrl);
  u.searchParams.set('hana-theme', theme);
  return u.toString();
}

async function probeHubFast(timeoutMs = 450): Promise<{ ok: boolean; authRequired: boolean }> {
  const ac = new AbortController();
  const timer = window.setTimeout(() => ac.abort(), timeoutMs);
  try {
    const r = await fetch(`${currentBaseUrl}api/v1/health`, { cache: 'no-store', signal: ac.signal });
    if (!r.ok) return { ok: false, authRequired: false };
    const data = await r.json().catch(() => ({}));
    return { ok: Boolean(data?.ok ?? true), authRequired: Boolean(data?.auth_required) };
  } catch {
    return { ok: false, authRequired: false };
  } finally {
    window.clearTimeout(timer);
  }
}

function showOverlay(title: string, desc: string, showRetry = false) {
  statusTitle.textContent = title;
  statusDesc.textContent = desc;
  retryBtn.style.display = showRetry ? 'inline-flex' : 'none';
  overlay.style.display = 'flex';
}

function hideOverlay() {
  overlay.style.display = 'none';
}

function mountFrame(forceReload = false) {
  const target = buildTargetUrl(currentTheme);
  if (forceReload || loadedUrl !== target) {
    loadedUrl = target;
    frame.src = target;
  }
  hideOverlay();
}

const app = new App({ name: 'Agent Usage Hub', version: '2.0.0' }, {});

async function bootHub(forceReload = false) {
  // Fast path: if local Hub is online and does not require auth bootstrap, mount in <500ms without MCP round-trip
  if (!forceReload) {
    const probe = await probeHubFast(450);
    if (probe.ok && !probe.authRequired) {
      mountFrame(false);
      return;
    }
  }
  showOverlay('正在连接 Agent Usage Hub', '检测本地服务状态（离线时自动拉起）...');
  try {
    const res = await app.callServerTool({
      name: 'ensure_hub_running',
      arguments: {},
    });
    const sc = (res as any)?.structuredContent;
    if (sc?.url) {
      currentBaseUrl = normalizeBaseUrl(sc.url);
    }
    if (sc?.bootstrap_code) {
      pendingBootstrapCode = String(sc.bootstrap_code).trim();
    }
    if (sc && sc.ok === false) {
      showOverlay('本地服务未就绪', sc.error || `无法连接 ${currentBaseUrl}`, true);
      return;
    }
    mountFrame(forceReload || Boolean(pendingBootstrapCode));
  } catch {
    mountFrame(forceReload);
  }
}

app.ontoolinput = () => {
  if (!loadedUrl) {
    showOverlay('正在打开多 Agent 用量看板', '加载实时数据...');
  }
};

app.ontoolresult = (result: any) => {
  const sc = result?.structuredContent;
  if (sc?.url) {
    currentBaseUrl = normalizeBaseUrl(sc.url);
  }
  if (sc?.bootstrap_code) {
    pendingBootstrapCode = String(sc.bootstrap_code).trim();
  }
  if (sc && sc.ok === false) {
    showOverlay('本地服务未就绪', sc.error || `无法连接 ${currentBaseUrl}`, true);
    return;
  }
  mountFrame(Boolean(pendingBootstrapCode));
};

app.onhostcontextchanged = (ctx: any) => {
  if (ctx?.theme) {
    applyDocumentTheme(ctx.theme);
    const nextTheme: 'dark' | 'light' = ctx.theme === 'light' ? 'light' : 'dark';
    if (nextTheme !== currentTheme) {
      currentTheme = nextTheme;
      if (loadedUrl && frame.contentWindow) {
        try {
          frame.contentWindow.postMessage({ type: 'hub-theme', theme: nextTheme }, new URL(currentBaseUrl).origin);
        } catch {
          mountFrame(true);
        }
      }
    }
  }
  if (ctx?.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
};

retryBtn.addEventListener('click', () => {
  void bootHub(true);
});

externalBtn.addEventListener('click', async () => {
  const caps = app.getHostCapabilities();
  if (caps?.openLinks) {
    try {
      await app.openLink({ url: currentBaseUrl });
      return;
    } catch {
      // fall through
    }
  }
  window.open(currentBaseUrl, '_blank', 'noopener');
});

async function init() {
  try {
    await app.connect();
    const ctx = app.getHostContext();
    if (ctx?.theme) {
      applyDocumentTheme(ctx.theme);
      currentTheme = ctx.theme === 'light' ? 'light' : 'dark';
    }
    if (ctx?.styles?.variables) {
      applyHostStyleVariables(ctx.styles.variables);
    }
    await bootHub(false);
  } catch (err: any) {
    showOverlay('MCP App 握手失败', String(err?.message || err || '未知错误'), true);
  }
}

void init();
