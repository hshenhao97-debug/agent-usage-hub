/**
 * API client & SSE helper supporting standalone localhost, HttpOnly session auth,
 * and embedded iframe/proxy deployments.
 *
 * P0-3 security invariant:
 * - Long-lived access tokens are NEVER persisted in localStorage or appended to API/SSE URLs.
 * - Browser sessions use revocable HttpOnly cookies (`credentials: 'same-origin'`).
 */

import { trStatic } from './i18n';

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

export function clearStoredToken(): void {
  // Clean up any legacy token key if present from prior builds
  try {
    localStorage.removeItem('usage_hub_token');
  } catch {
    // ignore
  }
}

export function buildApiUrl(path: string, query?: Record<string, string | number | boolean | undefined | null>): string {
  const clean = path.replace(/^\/+/, '');
  const url = new URL(clean, document.baseURI);
  if (query) {
    for (const [k, v] of Object.entries(query)) {
      if (v !== undefined && v !== null && v !== '') {
        url.searchParams.set(k, String(v));
      }
    }
  }
  return url.toString();
}

export function isAbortError(err: unknown): boolean {
  return Boolean(err && typeof err === 'object' && (err as { name?: string }).name === 'AbortError');
}

export function isUnauthorizedError(err: unknown): boolean {
  return err instanceof ApiError && err.status === 401;
}

export async function apiGet<T>(
  path: string,
  query?: Record<string, any>,
  options?: { signal?: AbortSignal; headers?: Record<string, string> }
): Promise<T> {
  const resp = await fetch(buildApiUrl(path, query), {
    headers: { Accept: 'application/json', ...(options?.headers || {}) },
    credentials: 'same-origin',
    signal: options?.signal,
  });
  if (!resp.ok) {
    throw new ApiError(resp.status, `HTTP ${resp.status}: ${await resp.text()}`);
  }
  return (await resp.json()) as T;
}

export async function apiPost<T>(
  path: string,
  body: any,
  options?: { signal?: AbortSignal }
): Promise<T> {
  const resp = await fetch(buildApiUrl(path), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    credentials: 'same-origin',
    body: JSON.stringify(body),
    signal: options?.signal,
  });
  if (!resp.ok) {
    throw new ApiError(resp.status, `HTTP ${resp.status}: ${await resp.text()}`);
  }
  return (await resp.json()) as T;
}

export async function apiPut<T>(path: string, body: any): Promise<T> {
  const resp = await fetch(buildApiUrl(path), {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    credentials: 'same-origin',
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    throw new ApiError(resp.status, `HTTP ${resp.status}: ${await resp.text()}`);
  }
  return (await resp.json()) as T;
}

export async function apiDelete<T>(path: string): Promise<T> {
  const resp = await fetch(buildApiUrl(path), {
    method: 'DELETE',
    headers: { Accept: 'application/json' },
    credentials: 'same-origin',
  });
  if (!resp.ok) {
    throw new ApiError(resp.status, `HTTP ${resp.status}: ${await resp.text()}`);
  }
  return (await resp.json()) as T;
}

export interface AuthStatusResult {
  auth_required: boolean;
  authenticated: boolean;
  config_version?: string;
}

export async function checkAuthStatus(): Promise<AuthStatusResult> {
  const resp = await fetch(buildApiUrl('api/v1/auth/status'), {
    headers: { Accept: 'application/json' },
    credentials: 'same-origin',
  });
  if (!resp.ok) {
    // P0-3 fail closed: auth status check failure keeps dashboard locked
    throw new ApiError(resp.status, `Auth status check failed: HTTP ${resp.status}`);
  }
  return (await resp.json()) as AuthStatusResult;
}

export async function loginWithToken(token: string): Promise<void> {
  const clean = token.trim();
  const resp = await fetch(new URL('api/v1/auth/login', document.baseURI).toString(), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    credentials: 'same-origin',
    body: JSON.stringify({ token: clean }),
  });
  if (!resp.ok) {
    throw new ApiError(
      resp.status,
      resp.status === 401 ? trStatic('访问口令不正确', 'Invalid access token') : `HTTP ${resp.status}`
    );
  }
  clearStoredToken();
}

export async function logoutSession(): Promise<void> {
  clearStoredToken();
  await fetch(new URL('api/v1/auth/logout', document.baseURI).toString(), {
    method: 'POST',
    headers: { Accept: 'application/json' },
    credentials: 'same-origin',
  });
}

export function connectSSE(
  onUpdate: (data: any) => void,
  onStatus: (state: 'connected' | 'reconnecting') => void
): () => void {
  let es: EventSource | null = null;
  let closed = false;
  let retryTimer: number | null = null;

  const open = () => {
    if (closed) return;
    es = new EventSource(buildApiUrl('api/v1/stream'), { withCredentials: true });
    es.addEventListener('connected', () => onStatus('connected'));
    es.addEventListener('ping', () => onStatus('connected'));
    es.addEventListener('update', (ev) => {
      onStatus('connected');
      try {
        onUpdate(JSON.parse((ev as MessageEvent).data));
      } catch {
        onUpdate({});
      }
    });
    es.onerror = () => {
      onStatus('reconnecting');
      es?.close();
      if (!closed) {
        retryTimer = window.setTimeout(open, 2500);
      }
    };
  };

  open();
  return () => {
    closed = true;
    if (retryTimer) window.clearTimeout(retryTimer);
    es?.close();
  };
}
