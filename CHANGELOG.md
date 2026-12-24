# Changelog

All notable public changes to **Agent Usage Hub** are documented in this file.

Runtime SQLite databases and user configuration overrides live outside the repository in `~/.agent-usage-hub/` (or `AGENT_USAGE_HUB_DATA_DIR`).

## [v2.3.0] - 2026-12-25

### Highlights

- **Three new horizontal coding-agent adapters (zero extra dependencies, read-only)**:
  - **DeepSeek Harness (`deepseek-dsh`)** (`backend/adapters/deepseek_dsh.py`): ingests `~/.dsh/sessions/**/*.{jsonl,jsonl.zstd,jsonl.zst}` and optional local SQLite (`sessions.sqlite`/`dsh.db`), decodes `--cwd--` folder paths, and conserves cache-hit vs cache-miss input tokens.
  - **Gemini CLI (`gemini-cli`)** (`backend/adapters/gemini_cli.py`): ingests `~/.gemini/tmp/*/chats/session-*.{jsonl,json}` (never touching `~/.gemini/antigravity`), resolves `.project_root` workspaces, and conserves `input`/`cached`/`thoughts`/`tool`/`output` totals.
  - **OpenCode (`opencode`)** (`backend/adapters/opencode.py`): strictly read-only WAL snapshots over `opencode.db` (`OPENCODE_DATA` / `XDG_DATA_HOME` / `~/.local/share/opencode` / Windows `%LOCALAPPDATA%`), supporting both JSON `data` and flat-column schemas with parent/child task hierarchy preservation.
  - Uninstalled horizontal agents stay hidden on Overview by default (zero visual clutter) and activate automatically once installed or used.
- **Read-only Codex Skydive black-box observer (`quota_delta_est`)**:
  - Added `CodexSkydiveObserver` (`backend/adapters/codex_skydive.py`), isolated SQLite tables (`skydive_windows`, `skydive_tasks`), and APIs (`GET /api/v1/backfills/skydive`, `POST /api/v1/backfills/skydive/sync`).
  - Reads ONLY plaintext task titles and `history_items` timestamps/kinds from `~/.codex/skydive/**/primary.sqlite3` via `read_sqlite_snapshot` — **never** decrypts `ciphertext` and **never** injects synthetic tokens into `usage_events`.
  - Brackets Skydive activity bursts against official `codex-pro` `7d_weekly` quota snapshots (deducting concurrent regular Codex rollouts) and calibrates an empirical USD-per-1% equivalent range from clean non-Skydive intervals. Surfaced in bilingual isolated dashed cards in Quotas & Cost and Task Bundles (hidden when absent).
- **Structural capture & reconciliation fixes**:
  - **Antigravity**: maps native sidebar project folders from `~/.gemini/config/projects/*.json` and reconciles renamed titles & project folders via `sync_conversation_metadata()` even when `transcript.jsonl` is at EOF.
  - **Codex**: extends `sync_project_names()` to reconcile updated `name`/`title` fields from `state_5.sqlite`.
  - **Hanako**: unwraps JSON `{"task": ...}` / `{"prompt": ...}` wrappers in `clean_title()`, raises default title length from 72 to 220 chars, and runs idempotent `sync_truncated_titles()` to repair legacy truncated titles.
  - **Historical backfill child expansion**: `_query_bundle_backfills()` now performs BFS subagent expansion along `historical_backfills.parent_task_id` while enforcing `exclude_task_ids` before expansion.
- **Official pricing cards & Bailian OAuth diagnosis**:
  - Added official rate cards and aliases for **`gemini-helium`** (`$1.50 / $0.075 / $1.50` -> `$1.875` from `2027-01-12Z` / `$7.50`, 1M ctx, `-tiered-{xhigh,high,medium,low}` & `-{xhigh,high,medium,low}`) and **`kimi-k3.2-flash`** (`$0.30 / $0.006 / $0.30 / $1.20`, 1M ctx, `k3.2-flash`, `kimi-code/k3.2-flash`, `kimi-coding/k3.2-flash`), updating `pricing.default.yaml` and `PRICING.md` (51 named rate cards).
  - Enhanced Alibaba Bailian CLI (`bl`) error classification (`oauth_relogin_required`) so broken OAuth refresh state skips redundant retries and surfaces clear bilingual `bl login` guidance directly on the quota card.
- **CI timezone stability & test coverage**:
  - Added `tests/test_capture_fixes_and_skydive.py` and `tests/test_horizontal_adapters.py`; fixed midnight UTC-vs-CST date mismatch in `test_task_bundle_prorates_subscription_cash_consistent_with_overview`.

## [v2.2.1] - 2026-12-24

### Performance & UX Fixes

- **High-volume smart search acceleration (`backend/fuzzy_search.py`, `backend/aggregator.py`, `backend/work_ledger/service.py`)**:
  - Added pre-compiled query and document preparation (`compile_query()`, `prepare_doc()`, `match_compiled_doc()`, `match_compiled_with_evidence()`) with C-level substring fast paths, CJK/ASCII field skipping, and length-bucketed 1-edit matching.
  - Added a bounded thread-safe task document cache (`_TASK_DOC_CACHE`, up to 16,000 entries) and scoped promo-credit / activity SQL queries to matched `task_id`s when search matches `<= 500` tasks instead of scanning the full event ledger on every query.
  - Added an immutable per-`run_id` WorkLedger search index cache (`_search_index`, cleared on `close()`) that deduplicates segment strings once per published run, accelerating repeated searches by an order of magnitude.
- **IME-safe search hook, request cancellation, SSE throttling & bundle pagination (`frontend/src/utils/useSmartSearch.ts`, `api.ts`, `TasksView.tsx`, `TaskBundleModal.tsx`, `WorkLedgerView.tsx`, `ProjectsView.tsx`)**:
  - Introduced `useSmartSearch` across Tasks, Work Ledger, Task Bundle keyword rules, and Projects: blocks requests mid-IME composition (`compositionstart`/`compositionend`/`isComposing`), skips single-ASCII and pinyin-apostrophe fragments during auto-debounce (`650ms` default / `220ms` clear), and supports instant execution via `Enter` or an explicit Search / Apply button.
  - Added `AbortSignal` support to `apiPost` so superseded bundle analyses cancel cleanly in flight, throttled SSE `refreshSeq` refetches to `>= 30s` while an active search filter is applied, and paginated `TaskBundleModal` task rows (first 100 rows by default with `+100` / `Show All`, keeping top KPIs and charts exact over 100% of matched tasks).
- **Overview-consistent prorated subscription cash in Task Bundles (`backend/aggregator.py`, `frontend/src/components/TaskBundleModal.tsx`, `TasksView.tsx`, `types.ts`)**:
  - Added `_compute_monthly_sub_alloc_rates()` using the same monthly per-account fixed subscription fee allocation rule as Overview and WorkLedger (weighted by monthly usage and subscription-backed promo credits), exposing `sub_cash_alloc_usd`, `total_cash_usd`, `sub_roi_multiple`, and `net_savings_usd` across bundle totals, agents, models, daily series, per-task rows, and saved bundle summaries.
  - Updated `TaskBundleModal` and saved bundle chips to display actual cash spend (`sub_cash_alloc + API cash`) and ROI leverage alongside equivalent API value so subscription shadow value is never mistaken for actual subscription spend.

## [v2.2.0] - 2026-12-24

### Highlights

- **Full bilingual web dashboard (English / 简体中文)**:
  - Added a zero-dependency React i18n layer (`frontend/src/i18n/index.tsx`, `frontend/src/i18n/backendText.ts`) with automatic browser-locale detection (`navigator.language`), `?lang=en|zh` query override, `localStorage` persistence, locale-aware default currency (`$` in EN / `¥` in ZH when unset), and an instant top-bar `EN / 中` toggle.
  - Localized all 8 views (`Overview`, `Work Ledger`, `Tasks`, `Quotas & Cost`, `Diagnostics`, `Models`, `Projects`, `Live`), all modals & drawers (`TaskBundleModal`, `TaskDrawer`, `CostBreakdownModal`, `CalibrateModal`, `ErrorEventsModal`), all ECharts legends/axes/tooltips, `format.ts` relative/countdown/status formatters, and backend-originated display labels (default account names, quota probe/evidence notes, delegation notes, WorkLedger system buckets, and all 10 diagnostic rule templates) without breaking any backend API contract.
  - Added `tests/ui_i18n_playwright.py` enforcing zero stray Chinese characters across all 8 views and key modals/drawers in English mode plus 5-viewport geometric checks (`1440×900`, `1024×768`, `390×844`, `412×915`, `844×390`) and live toggle / reload persistence.
  - Refreshed repository preview screenshots into dedicated English (`docs/images/*.png`) and Simplified Chinese (`docs/images/zh/*.png`) sets generated from `--demo`.

## [v2.1.0] - 2026-12-24

### Highlights

- **Flexible task bundling & cross-day accounting (`backend/aggregator.py`, `backend/app.py`)**:
  - Unified query matching across the Tasks view, Task Bundle keywords, and separate historical backfills (space-separated `AND` across title, task ID, project name, workspace path, and in-range models; `|` / `,` / `、` / `;` `OR` branches; literal matching for platform-prefixed task IDs).
  - Arbitrary-depth subagent expansion folded onto the highest selected ancestor with exclusion precedence, nearest-ancestor per-task time-window slicing, cycle-safe parent traversal, post-fold rounding, and in-window contributor counting.
  - Bundle analytics expose `selection_scope`, `match_source`, `match_evidence`, and `children`, and support temporary clearing of manual picks or keywords when previewing a saved bundle.
- **Cross-window ticket grouping & WorkLedger segment precision (`backend/work_ledger/engine.py`, `backend/work_ledger/catalog.py`)**:
  - Groups explicit multi-segment tickets across windows when workspace directories do not match, strictly scoped by project, workspace, and bracketed/spaced site or phase qualifiers so conflicting or colliding tickets stay in the review pool instead of mis-merging.
  - Preserves independently evidenced short work segments before rapid returns to an earlier project and tightens cross-window similarity checks while maintaining zero-error integer micro-USD conservation.
- **Historical effective-period pricing, anti-retroactive guard & weekly scanner (`backend/pricing.py`, `backend/pricing_scanner.py`, `backend/db.py`, `backend/adapters/hanako.py`, `scripts/pricing_weekly_scan.py`, `pricing.default.yaml`, `PRICING.md`)**:
  - Added first-class UTC `[effective_from, effective_to)` `effective_periods` with overlap/order/negative-rate validation, dynamic `off_peak.multiplier` support, and auditable `usage_events.pricing_period_id`.
  - Replaced silent startup history overwrites on `pricing_sha256` changes with dry-run diff tracking (`hub:pricing_pending_diff_json`) plus explicit scoped recomputation (`POST /api/v1/pricing/recompute`, `dry_run=True` by default).
  - Fixed Hanako `openai-responses` misclassifying uncached input tokens as cache-write tokens (with idempotent migration `normalize_hanako_openai_cache_writes()`).
  - Added an SSRF-guarded weekly pricing & promotion scanner (`GET /api/v1/pricing/audit`, `GET /api/v1/pricing/scans`, `POST /api/v1/pricing/scan`, and `scripts/pricing_weekly_scan.py`) covering 9 public provider pricing pages and upcoming transition alerts.
- **Alibaba Bailian Token Plan official CLI quota truth (`backend/adapters/quotas.py`, `backend/provider_directory.py`, `backend/aggregator.py`, `config.default.yaml`, `frontend/src/components/QuotaCard.tsx`, `frontend/src/format.ts`, `frontend/src/types.ts`)**:
  - Added read-only `bl usage token-plan --output json` probing (isolated stdout/stderr, TTL caching, single OAuth-refresh retry, zero secret leakage) reporting official `monthly_quota` progress and reset countdowns, with seamless fallback to `monthly_budget` estimates when `bl` is unavailable.
- **Runtime stability, non-blocking async CLI probes & safe shutdown (`backend/runtime_logging.py`, `backend/collector_manager.py`, `backend/adapters/quotas.py`, `backend/db.py`, `backend/app.py`, `run_hub_silent.pyw`)**:
  - Added external rotating, secret-redacted runtime/crash/fault logs (`%LOCALAPPDATA%\AgentUsageHub\logs` on Windows; `~/.local/state/agent-usage-hub/logs` on Linux/macOS) with `faulthandler`, thread/asyncio exception hooks, and pre-start duplicate-port detection.
  - Converted `/api/v1/health` to pure async (zero SQLite I/O, zero external CLI calls), moved `agy` and `bl` CLI polling to single-flight background refresh with per-window evidence caches and stale fallback, added SQLite `busy_timeout=15000` with bad-connection eviction, and unified shutdown lock ordering to prevent deadlocks.
- **Quota observation freshness (`backend/quota_advice.py`)**:
  - Exposed raw `observed_at` and `observed_age_seconds` per normalized quota window alongside pool-level binding/earliest timestamps, staleness age, and observation completeness without fabricating timestamps when upstream data is missing or malformed.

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
