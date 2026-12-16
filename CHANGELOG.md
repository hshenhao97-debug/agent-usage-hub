# Changelog

All notable public changes to **Agent Usage Hub** are documented in this file.

Runtime SQLite databases and user configuration overrides live outside the repository in `~/.agent-usage-hub/` (or `AGENT_USAGE_HUB_DATA_DIR`).

## [v2.0.3] - 2026-12-15 (Initial Public Open-Source Release)

### Highlights

- **Local-first, read-only multi-agent ingestion**: Observes local session logs for **Codex**, **Antigravity**, **Claude Code**, **Kimi (Work / Code)**, and **Hanako / OpenHanako**, plus a restricted Push Ingest API (`POST /api/v1/ingest/batch`) for custom agents. Never intercepts upstream traffic, scrapes browser cookies, or uploads local logs.
- **Five-bucket token & cost accounting**: Separates uncached input, cache read, cache write, output, and reasoning tokens across tasks, models, projects, and days, with an integer micro-USD billing kernel (`1_000_000` scale), deterministic largest-remainder allocation, FEFO promo-credit replay, and source-reported cost priority (including exact zero-cost events).
- **Verified public pricing table (`pricing.default.yaml` & `PRICING.md`)**: Covers 48 named model rate cards plus a generic fallback, context-tier step pricing, cache read/write multipliers, UTC promotional periods, and Beijing-time off-peak / holiday schedules for DeepSeek.
- **Four-tier quota confidence & evidence arbitration**: Labels quota windows as `official`, `cli_calibrated`, `local_estimate`, or `unknown`, with reset-first arbitration for fixed-window resets, clock-skew grace (`pending_reset`), rolling release, anomalous drops (`suspect`), and cross-source conflict detection (`contradicted`).
- **Generic read-only quota advice (`GET /api/v1/quotas/advice`, MCP & CLI)**: Reports active pool headroom, reset countdowns, earliest valid FEFO credit expiry, pricing window flip times, and generic pool recommendations while excluding unknown, expired, conflicted, or exhausted (<= 2%) pools.
- **Conserved WorkLedger (`work_ledger.sqlite`)**: Sidecar attribution engine (sector -> work item -> session segment -> opt-in redacted turn evidence) with zero-error integer micro-USD conservation across all cost views, multi-select merge/rename/resector overrides, optimistic revision guards (`HTTP 409` on conflict), and single-writer lease isolation.
- **SQLite WAL consistency guard**: Reads live agent databases in `mode=ro` + `query_only=ON` inside explicit `BEGIN`/`ROLLBACK` snapshot transactions and avoids advancing JSONL cursors on incomplete trailing lines.
- **Nine-dimension health diagnostics**: Flags cache drift, context bloat, non-conversation overhead, heavy-model small-output usage, loop thrashing, slow latency, quota/sync health, cross-session duplicates, and unpriced-model fallbacks.
- **Instant-open responsive dashboard**: React + Vite + Tailwind + ECharts UI with SWR first-frame snapshots, targeted SSE updates, draft preservation across live refreshes, cross-view fuzzy search, draggable quota card order, and desktop / tablet / mobile portrait & landscape layouts.
- **Hardened security boundary**: Loopback-only default bind (`127.0.0.1:8787`), optional `access_token` authentication with revocable `HttpOnly` cookies and one-time bootstrap exchange, same-origin CSRF checks on write routes, non-mutating in-memory config/pricing default merging, and opt-in credential-redacted L4 evidence.
- **Isolated `--demo` mode & offline self-checks**: `python -m backend.app --demo` boots a self-contained synthetic multi-agent dataset without touching `~/.agent-usage-hub` or real local logs; accompanied by automated `pytest` suites (including an OSS privacy hygiene gate) and headless Playwright multi-viewport audits.
