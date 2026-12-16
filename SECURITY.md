# Security Policy

## Scope & design boundary

Agent Usage Hub is a **local-first, read-only observer**:

- It only reads local agent log files and SQLite databases that already exist on your machine. Live source reads run with `mode=ro` + `query_only=ON` inside `BEGIN`/`ROLLBACK` WAL snapshot transactions, so a half-written database can never produce an inconsistent view.
- It **never** proxies, intercepts or replays upstream model requests, and **never** scrapes browser cookies or session stores.
- It **never** uploads your logs, tokens or billing data. The only outbound calls are optional, user-configured balance/quota probes to the official endpoints of the providers you already use.
- The server binds to `127.0.0.1:8787` by default. Binding to other interfaces is an explicit configuration choice and should always be paired with an access token and a trusted transport (see below).

## Authentication

| Mechanism | Behavior |
|---|---|
| `server.access_token` | Long-lived shared secret. Accepted as `Authorization: Bearer <token>` for API/CLI/MCP calls. Never placed in URLs, `localStorage`, or MCP tool responses. |
| Session cookie | `POST /api/v1/auth/login` exchanges the token for a revocable, `HttpOnly` 12-hour session cookie whose value is **not** the raw token. `POST /api/v1/auth/logout` revokes it server-side; replaying an old cookie fails. |
| Bootstrap code | `POST /api/v1/auth/bootstrap` (Bearer-authenticated) mints a single-use code valid for 60 seconds, used for the MCP/browser handoff redirect. The redirect carries neither token nor code; replay returns 401. |
| Login gate | With a token configured, all read endpoints (except `/api/v1/health` and auth status) return 401 until authenticated; the frontend shows a lock screen. |

## CSRF & host validation

Every write endpoint enforces same-origin checks on `Host`, `Origin`, `Referer` and `Sec-Fetch-Site`. Cross-site, `null` origin and foreign-host requests are rejected with 403. Only the configured server origin and the local Vite dev origin are accepted.

## External ingest restrictions

`POST /api/v1/ingest/batch` accepts a restricted external schema: it cannot write internal collector cursors and cannot spoof official (`exact_api`) quota snapshots. Violations return HTTP 422. When `ingest_token` / `access_token` is configured, ingest requires `Authorization: Bearer <token>` or `X-Ingest-Token`.

## Work ledger evidence (L4)

Raw turn evidence is the most sensitive surface and is guarded accordingly:

- disabled in lists, SSE streams and SWR snapshots by default;
- fetched only on explicit opt-in (`x-work-ledger-evidence` header) with separate authentication;
- credentials (`sk-…`, `ghp_…`, `AIza…`, Bearer tokens, password assignments, long opaque secrets) are redacted before persistence and before display;
- override payloads that look like secrets are rejected as invalid rules/labels.

## `read_local_provider_keys_for_balance`

When enabled (default `true`), the quota poller may read provider API keys **already present on your machine** — environment variables such as `DEEPSEEK_API_KEY` / `MOONSHOT_API_KEY`, or keys stored in local agent configuration files — solely to call the corresponding provider's official balance endpoint.

- Keys are used in-memory for the balance request only; they are not written to the usage database, logs, or API responses.
- Set `collector.read_local_provider_keys_for_balance: false` to disable all local key discovery; balance cards then fall back to honest local estimates.

## Remote access recipes

If you need phone/LAN access, prefer a trusted transport over exposing the port directly:

1. **Cloudflare Tunnel + Zero Trust**: run `cloudflared` pointing at `http://127.0.0.1:8787`, set a strong `server.access_token`, and layer Cloudflare Access on top.
2. **Tailscale**: `tailscale serve --bg 8787` for encrypted access between your own devices.

Never expose the dashboard to the public internet without both a strong access token and an authenticated transport.

## Runtime data hygiene

Keep `~/.agent-usage-hub/` (or your `AGENT_USAGE_HUB_DATA_DIR`) outside cloud-sync directories to avoid SQLite sync locks, and treat `config.yaml` as a secret-bearing file: it may contain your access token and billing metadata. The repository's `.gitignore` excludes runtime databases, logs, keys and personal config by default.

## Reporting a vulnerability

Please **do not** open public issues for security problems.

1. Preferred: use GitHub's private vulnerability reporting ("Report a vulnerability" under the repository's **Security** tab) to open a draft security advisory.
2. Include: affected version/commit, reproduction steps, impact assessment, and any suggested fix.
3. We aim to acknowledge reports within 7 days and will coordinate a fix and disclosure timeline with you.

Only the latest released minor version is actively supported with security fixes.