# Agent Usage Hub

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](https://www.python.org/)
[![Node.js 22+](https://img.shields.io/badge/Node.js-22%2B-339933.svg)](https://nodejs.org/)
[![Local-First](https://img.shields.io/badge/Mode-Local--First%20%C2%B7%20Read--Only-0f766e.svg)](#security-model)

**[中文文档](README_CN.md)** · **[Pricing Reference](PRICING.md)** · **[Security](SECURITY.md)** · **[Changelog](CHANGELOG.md)**

A local-first, read-only usage and cost dashboard for multi-agent coding workflows.

Agent Usage Hub observes the local session logs of **Codex** (including read-only **Skydive** activity bursts), **Antigravity**, **Claude Code**, **Kimi (Work / Code)**, **Hanako / OpenHanako**, **DeepSeek Harness (`dsh`)**, **Gemini CLI**, and **OpenCode**, turning them into a real-time dashboard: five-bucket token accounting, task & project attribution, subscription-vs-API cost leverage, quota waterlines with evidence arbitration, and a conservation-checked work ledger.

> **Privacy by architecture:** All ingestion and analytics stay on your machine. The hub never proxies or intercepts upstream API traffic, never scrapes browser cookies, and never uploads your logs.
>
> **Bilingual UI (English / 简体中文):** Auto-detects your browser locale on first load, defaults currency to `$` (EN) or `¥` (ZH), and lets you switch instantly via the top-bar `EN / 中` button or `?lang=en|zh`.

![Agent Usage Hub Overview (synthetic demo data)](docs/images/overview.png)
*All screenshots in this repository are captured from the built-in `--demo` synthetic dataset. No real personal logs appear anywhere.*

---

## Try it in 60 seconds (zero risk to your real logs)

Requirements: **Python 3.12+** and **Node.js 22+** (to build the frontend once).

```bash
# 1. Install backend dependencies
pip install -r requirements.txt

# 2. Build the frontend once (outputs frontend/dist, served by FastAPI)
cd frontend
npm ci
npm run build
cd ..

# 3a. Explore immediately with isolated synthetic demo data (never touches ~/.agent-usage-hub or real logs)
python -m backend.app --demo

# 3b. Or start the real local hub (reads your local agent logs read-only -> http://127.0.0.1:8787/)
python -m backend.app
```

- On Windows, after building the frontend once, you can double-click `start_hub.cmd`, or register a silent logon auto-start with `powershell -ExecutionPolicy Bypass -File .\install_autostart.ps1` (`-Uninstall` removes it).
- The first real run creates `~/.agent-usage-hub/` automatically. Set `AGENT_USAGE_HUB_DATA_DIR` to relocate it (keep it outside cloud-sync directories to avoid SQLite file-lock conflicts).
- If you start the backend before building `frontend/dist`, opening `http://127.0.0.1:8787/` in a browser shows a build-instruction page rather than an error.

---

## Architecture

```mermaid
flowchart LR
    subgraph SRC["Local agent logs (read-only)"]
        CX["Codex<br/>~/.codex"]
        AG["Antigravity<br/>~/.gemini/antigravity"]
        CL["Claude Code<br/>~/.claude"]
        KM["Kimi Work / Code"]
        HK["Hanako / OpenHanako<br/>~/.hanako"]
    end

    subgraph HUB["Agent Usage Hub · 127.0.0.1:8787"]
        AD["Adapters<br/>incremental cursors · dedup · debounce"]
        DB[("usage_hub.sqlite<br/>WAL + materialized rollups")]
        WL[("work_ledger.sqlite<br/>single-writer sidecar")]
        BK["Billing kernel<br/>integer micro-USD · FEFO credits"]
        QE["Quota evidence arbitration<br/>4-tier confidence"]
        API["FastAPI<br/>REST + SSE"]
    end

    UI["React dashboard<br/>frontend/dist"]
    MCP["Antigravity MCP plugin<br/>Hanako companion App"]
    EXT["Custom agents<br/>POST /api/v1/ingest/batch"]

    SRC --> AD --> DB
    DB --> WL
    DB --> BK
    DB --> QE
    BK --> API
    QE --> API
    WL --> API
    API --> UI
    API --> MCP
    EXT --> API
```

## Agent support matrix

| Agent | Local read path | Dedup / debounce | Quota probing |
|---|---|---|---|
| **Codex** | `~/.codex/sessions/**/*.jsonl` (+ `archived_sessions`), `state_5.sqlite`, `.codex-global-state.json` | EOF-aware incremental cursors; `response_id` / ordinal dedup; fork-inheritance deduction for rolled threads | Embedded `rate_limits` snapshots (`embedded_log`) with reset countdowns; retired windows stale > 7 days are ignored |
| **Antigravity** | `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl`, `conversation_summaries.db`, annotations | Deterministic content fingerprints + fork-ancestor chains; independent subagents strictly protected | Official `agy usage --json` CLI poll (90 s): `7d_gemini`, `5h_rolling`, `7d_claude` |
| **Claude Code** | `~/.claude/projects/**/*.jsonl` | `requestId` streaming dedup; subagent log folding; cross-platform project-dir decoding | Honest local estimate (rolling 5 h / 7 d spend) |
| **Kimi Work / Code** | Kimi Work `daimon` *(Kimi Desktop's storage directory name)* `sessions/`; `~/.kimi-code/sessions/**/wire.jsonl` | `usage.record` dedup; depth-bounded scandir; `state.json` session-ID mapping | Kimi Code OAuth → API `remaining`; automatic fallback to a long-lived API key on HTTP 401 |
| **Hanako / OpenHanako** | `~/.hanako/usage-ledger.sqlite`, `session-manifest.db`, `task-runtime.sqlite`, live JSONL | `entry_order` / `requestId` dedup; SQLite + WAL signature skip; JSON-wrapper title unwrap | Provider balance APIs (Moonshot / DeepSeek) via local keys; official Alibaba Bailian Token Plan CLI (`bl usage token-plan --output json`, with `bl login` OAuth re-login diagnosis); budget estimates for the rest |
| **DeepSeek Harness (`dsh`)** | `~/.dsh/sessions/**/*.{jsonl,jsonl.zstd,jsonl.zst}`, optional `sessions.sqlite`/`dsh.db` | Incremental JSONL offsets + zstd `size:mtime_ns` cursors; `--cwd--` path decoding | DeepSeek API cash balance via local key |
| **Gemini CLI** | `~/.gemini/tmp/*/chats/session-*.{jsonl,json}` + `.project_root` | Incremental JSONL & legacy JSON cursors; never touches `~/.gemini/antigravity`; `cached`/`thoughts`/`tool` conservation | Budget estimate (`gemini-api`) |
| **OpenCode** | `opencode.db` (`OPENCODE_DATA` / `XDG_DATA_HOME` / `~/.local/share/opencode` / `%LOCALAPPDATA%`) | Strictly read-only WAL snapshots; supports JSON `data` and flat-column schemas; parent/child session hierarchy | Routes per model provider (`anthropic`, `openai`, `google`, `deepseek`, etc.) |
| **Custom agents** | `POST /api/v1/ingest/batch` (Push Ingest) | Caller-supplied stable `event_id` | Caller-reported snapshots under a restricted schema |

## Core capabilities (v2.3.0)

- **8 local coding agents + read-only Codex Skydive observer** — supports **Codex**, **Antigravity**, **Claude Code**, **Kimi (Work / Code)**, **Hanako / OpenHanako**, **DeepSeek Harness (`dsh`)**, **Gemini CLI**, and **OpenCode** out of the box (uninstalled agents stay hidden on Overview until detected). Includes an isolated, strictly read-only **Codex Skydive** observer (`quota_delta_est`) that brackets plaintext task bursts against official `7d_weekly` quota deltas without ever decrypting `ciphertext` or injecting synthetic tokens into `usage_events`.
- **Structural metadata accuracy & 51 official rate cards** — Antigravity maps native sidebar project folders (`~/.gemini/config/projects/*.json`) and reconciles renamed titles even at EOF; Codex reconciles renamed `state_5.sqlite` threads; Hanako unwraps JSON task wrappers up to 220 chars; historical backfills expand subagent trees via `parent_task_id`; rate cards include `gemini-helium` and `kimi-k3.2-flash`.

- **Native bilingual dashboard (English / 简体中文)** — full-stack UI localization across all 8 views, modals, drawers, ECharts charts, tooltips, quota status notes, WorkLedger labels, and nine-dimension diagnostic findings. Auto-detects browser language, supports `?lang=en|zh` deep links, and switches instantaneously via the top-bar toggle.
- **High-volume, IME-safe smart search** — pre-compiled CJK/English fuzzy matching with bounded task-document caching, immutable per-run WorkLedger search indexes, scoped SQL credit/activity lookups, CJK IME composition guards, debounced auto-search (`Enter` / explicit Search button for instant queries), in-flight `AbortController` cancellation, 30 s SSE refetch throttling during active search, and paginated Task Bundle tables (100 rows by default while keeping KPIs and charts 100 % exact).

- **Flexible task bundling & cross-day accounting** — group scattered cross-day / multi-agent sessions into reusable **Task Bundles** by combining manual cross-search task selections with unified search rules (`AND` across spaces, `OR` via `|` / `,` / `;`, spanning title, task ID, project name, workspace path, and models used within the selected window). Bundles expand subagents to arbitrary depth, fold onto the highest selected ancestor, enforce exclusion precedence, clip events to the nearest active time window, count each event strictly once, and expose `selection_scope`, `match_source`, `match_evidence`, and `children` (with non-destructive preview clears for saved bundles).
- **Five-bucket token accounting** — uncached input, cache read, cache write, output, and reasoning tokens per event, task, model, project, and day; cache savings and context-bloat curves included.
- **Historical effective-period pricing & weekly rate scanner** — first-class UTC `[effective_from, effective_to)` `effective_periods` with dynamic off-peak multipliers, anti-retroactive startup guards (dry-run diffs plus explicit scoped `POST /api/v1/pricing/recompute`), and an optional SSRF-guarded weekly pricing & promo scanner (`scripts/pricing_weekly_scan.py`, `/api/v1/pricing/audit|scans|scan`).
- **Four-tier quota confidence, official CLI probes & observation freshness** — every window is labeled `official`, `cli_calibrated`, `local_estimate`, or `unknown`. Supports official `agy usage --json` and Alibaba Bailian Token Plan `bl usage token-plan --output json` probes via single-flight background caching with graceful budget fallback. Reset-first arbitration distinguishes fixed-window resets, clock skew (`pending_reset`), rolling release, same-period drops (`suspect`), and cross-source conflicts > 25 pp (`contradicted`); expired snapshots fall back to `unknown`.
- **Read-only quota advice** — `GET /api/v1/quotas/advice` (Schema 2.0), MCP tool `get_quota_advice`, and CLI `advice`: pricing windows with next flip time, earliest valid FEFO credit expiry, cash-overflow risk, raw `observed_at` / `observed_age_seconds` freshness metadata, and generic recommendation ranking. Unknown, expired, conflicted, or exhausted (<= 2 %) pools never enter positive recommendations.
- **WorkLedger L1–L4 with zero-error conservation & ticket scoping** — sector → work item → session segment → opt-in redacted turn evidence. Supports cross-window explicit ticket grouping scoped by project, workspace, and site/phase qualifiers while preserving independently evidenced short work segments. All money is integer micro-USD (scale 1,000,000) with deterministic largest-remainder allocation; `conservation_diff_micro == 0` across all four cost views. Overrides are idempotent (`expected_revision`, HTTP 409 on conflict); pin rules persist in the sidecar.
- **FEFO promo-credit ledger** — multiple subscription grants replayed first-expiring-first-out; each event splits into independent API cash, credit-covered, and subscription-equivalent value.
- **Nine-dimension health diagnostics** — cache drift, context bloat, runtime overhead, model overkill, loop thrashing, slow latency, quota & sync health, cross-session duplicates, and unpriced-model fallbacks; each finding carries severity and estimated savings.
- **Non-blocking runtime stability & WAL consistency guard** — pure-async `/api/v1/health`, external rotating & secret-redacted runtime/crash/fault logs (`%LOCALAPPDATA%\AgentUsageHub\logs` on Windows, `~/.local/state/agent-usage-hub/logs` on Linux/macOS), SQLite bad-connection eviction with safe shutdown drain, `mode=ro` + `query_only=ON` snapshot reads on live agent databases, and torn-line JSONL protection.
- **Cost provenance & active duration** — `source_reported` / `rate_card` / `mixed_with_fallback` / `fallback_only` exposed per task (source-reported amounts including zero always win); 3-minute idle truncation with global interval union avoids double-counting concurrent parent/child focus time.

### Flexible task bundling rules (at a glance)

- **Unified matching**: The Tasks view, Task Bundle keywords, and separate historical backfills share one query grammar — spaces mean `AND` across title, task ID, project name, workspace path, and models invoked in range; `|`, `,`, `、`, or `;` split `OR` branches; platform-prefixed task IDs match literally.
- **Arbitrary-depth folding with exclusions**: Manual picks and keyword matches union together while explicit exclusions always win. Enabling subagent inclusion expands parent-child chains until hitting an excluded branch (an independently matched or pinned descendant can still join). Multi-path matches fold onto the highest selected ancestor so every event is billed once.
- **Time-window slicing**: Bundles default to all-time history and can switch to the Tasks view range (inclusive start/end dates in the hub timezone). Per-task time windows clip events cleanly; child tasks inherit the nearest ancestor's window unless explicitly overridden. API cash, promo credits, and subscription-equivalent amounts stay cleanly separated.

## More screenshots (synthetic demo data)

### Quotas, subscription leverage & cost breakdown
![Quotas & Cost](docs/images/quotas.png)

### Work Ledger (zero-error project cost conservation)
![Work Ledger](docs/images/work-ledger.png)

### Nine-dimension health diagnostics
![Diagnostics](docs/images/diagnostics.png)

<details>
<summary>Mobile portrait responsive view (390×844)</summary>

![Mobile Overview](docs/images/mobile-overview.png)

</details>

## Configuration

| File | Purpose |
|---|---|
| [`config.example.yaml`](config.example.yaml) | Annotated template: server, collector, accounts, routing, billing periods, credit grants, renewal forecasts |
| `config.default.yaml` | Sanitized defaults merged **in memory only**; your existing `config.yaml` / `pricing.yaml` are never rewritten on disk |
| `~/.agent-usage-hub/config.yaml` | Your live configuration: `server.access_token`, accounts, fees, currencies (`USD` / `CNY` / `AUD`), `billing_periods`, `credit_grants`, `renewal_plan` |
| [`pricing.default.yaml`](pricing.default.yaml) | Per-million-token rate cards with context tiers, cache rules, and off-peak windows |
| [`PRICING.md`](PRICING.md) | Public sources and estimation boundaries behind every rate; read this before trusting any cost figure |

Set `server.access_token` whenever you expose the dashboard beyond loopback (tunnel / LAN). The frontend then presents a login gate; CLI and MCP pass the token via `AGENT_USAGE_HUB_TOKEN` or `--token`.

## Antigravity MCP plugin & Hanako companion App

Deploy the Antigravity sidebar / aux-pane plugin and `usage-hub` skill (the `mcp<2` SDK is included in `requirements.txt`):

```bash
python antigravity-plugin/deploy_antigravity_plugin.py
```

Exposed MCP tools: `open_usage_dashboard`, `get_usage_summary`, `get_quota_advice`, `ensure_hub_running` — all read-only and honoring the same access token. A standalone companion **Hanako v2 App** ([`hanako-usage-dashboard`](https://github.com/hshenhao97-debug/hanako-usage-dashboard)) can scan local logs completely offline and optionally link up with a running hub over loopback.

## Testing & headless self-checks

Every browser audit script defaults to an **isolated ephemeral server on a random free port**, seeded with synthetic fixtures. No real user logs are read, and nothing touches a hub you may already be running.

```bash
# Backend test suite (including the OSS privacy hygiene gate)
python -m pytest -q

# Optional headless Playwright UI & layout geometry audits
pip install playwright
python -m playwright install chromium

python tests/ui_i18n_playwright.py ./_ui_i18n_out                # 5 viewports EN zero-leakage + live EN/ZH toggle
python tests/ui_audit_playwright.py ./_ui_audit_out              # 5 viewports + auth lock-screen flow
python tests/ui_work_ledger_playwright.py ./_ui_work_ledger_out  # 4 viewports, WorkLedger drill-down + quota badges
python tests/ui_quota_sort_playwright.py ./_ui_quota_sort_out    # 6 viewports, mouse/touch/keyboard card sorting
```

Pass `--url http://127.0.0.1:8787/` to any Playwright script to audit an already-running instance instead.

## Security model

Loopback-only by default (`127.0.0.1:8787`); optional `access_token` with revocable `HttpOnly` session cookies and single-use bootstrap codes; same-origin CSRF enforcement on every write route; restricted external ingest schema; credential-redacted, opt-in L4 evidence. Remote access recipes (Cloudflare Tunnel + Zero Trust, Tailscale) and the full threat model live in [`SECURITY.md`](SECURITY.md).

## Push Ingest protocol

Custom agents can push standard events to `POST /api/v1/ingest/batch` (send `Authorization: Bearer <token>` or `X-Ingest-Token` when `ingest_token` / `access_token` is configured):

```json
{
  "tasks": [{
    "task_id": "custom:job_001",
    "agent_id": "my-agent",
    "title": "Sample Task",
    "status": "running",
    "workspace_path": "/work/project"
  }],
  "events": [{
    "event_id": "custom:req_001",
    "agent_id": "my-agent",
    "task_id": "custom:job_001",
    "provider": "openai",
    "model_raw": "gpt-6.2-sol",
    "input_uncached": 4200,
    "cache_read": 18000,
    "output_total": 850,
    "duration_ms": 3200,
    "duration_quality": "exact",
    "occurred_at": "2026-12-01T13:00:00Z"
  }]
}
```

External batches cannot write internal collector cursors or spoof official (`exact_api` / `embedded_log`) quota snapshots — the restricted schema rejects them with HTTP 422.

## Repository layout

```text
backend/            FastAPI app, adapters, aggregator, billing kernel, diagnostics, pricing scanner, WorkLedger, demo_seed
frontend/           React 18 + Vite + Tailwind + ECharts dashboard (built to frontend/dist)
antigravity-plugin/ MCP App, MCP server, usage-hub CLI skill, deploy script
scripts/            Standalone maintenance CLI utilities (weekly pricing & promo scanner)
tests/              pytest suite + headless Playwright audits (synthetic fixtures)
config.example.yaml Annotated configuration template
pricing.default.yaml Default rate cards (with effective_periods) · PRICING.md sources & boundaries
```

## Contributing & license

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the development loop, pricing-rate submission rules, and the privacy hygiene gate. Released under the [MIT License](LICENSE).
