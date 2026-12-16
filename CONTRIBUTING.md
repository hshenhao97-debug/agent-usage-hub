# Contributing to Agent Usage Hub

Thanks for helping improve the hub. This guide covers the dev loop, verification gates and the rules that keep the project safe to publish.

## Development setup

Requirements: **Python 3.12+**, **Node.js 22+**, and a Chromium build for the UI audits.

```bash
# Backend
pip install -r requirements.txt
python -m backend.app                 # http://127.0.0.1:8787/

# Frontend (dev server with /api proxy to 8787)
cd frontend
npm ci
npm run dev                           # http://127.0.0.1:5173/

# Frontend production build (served by the backend from frontend/dist)
npm run build
```

Runtime data lives in `~/.agent-usage-hub/` (override with `AGENT_USAGE_HUB_DATA_DIR`). For development against fixtures, point the env var at a scratch directory — never develop against a directory holding real personal history you do not intend to expose.

## Verification gates (all must pass before a PR)

### 1. Backend tests

```bash
python -m pytest -q
```

The suite includes adapter reconciliation, billing conservation, quota arbitration, auth/CSRF flows, and the **OSS privacy hygiene gate** (`tests/test_security_and_oss.py`). No skipped-by-default real-log dependency: everything runs on synthetic fixtures.

### 2. Frontend build

```bash
cd frontend && npm ci && npm run build
```

Must complete with zero TypeScript / Vite errors.

### 3. Headless Playwright UI audits (synthetic mode)

```bash
pip install playwright
python -m playwright install chromium

python tests/ui_audit_playwright.py ./_ui_audit_out
python tests/ui_work_ledger_playwright.py ./_ui_work_ledger_out
```

Both scripts launch an isolated ephemeral server on a random free port with synthetic multi-agent data — they never read real agent logs and never touch a hub running on 8787. Review the generated screenshots page by page: zero horizontal overflow, zero wrapped short buttons, zero console/page/HTTP errors. `--url` is available when you intentionally want to audit a running instance.

## Pricing-rate submissions

Rate cards are the most trust-sensitive data in the repo:

1. Every new or changed rate in `pricing.default.yaml` must cite a **public, vendor-official source** (pricing page, model card, or documented cache/tier rule) in [`PRICING.md`](PRICING.md). No private invoices, personal bills or unreferenced estimates.
2. Preserve the documented estimation boundaries: input tier judged by uncached + cache-read + cache-write sum; time windows include start and exclude end; source-reported amounts always win.
3. Run the rate regression suite and include the result in your PR:

   ```bash
   python -m pytest tests/test_pricing_rates.py -q
   ```

4. If a rate cannot be verified publicly, leave the model on the `default` fallback and say so in `PRICING.md` — do not guess.

## Privacy hygiene (hard gate)

This repository must stay publishable:

- **No real user data anywhere** — no personal paths, account IDs, session/thread IDs, real token counts, real dollar amounts, emails, or internal tool names in code, tests, fixtures, docs or screenshots.
- All test fixtures and UI audits use **synthetic data only**.
- `tests/test_security_and_oss.py::test_oss_repository_privacy_hygiene` scans the tree for forbidden tokens (including a case-insensitive cloud-sync directory name check) and fails the build on any hit. Do not weaken or bypass this gate; if a legitimate generic term collides with it, discuss in the PR first.
- Screenshots committed to `docs/images/` must come from the synthetic audits.

## Code style & scope

- Keep changes minimal and traceable to the issue being solved; no drive-by refactors.
- Backend: type hints, `from __future__ import annotations`, standard library first (the fuzzy search engine is deliberately zero-dependency).
- Frontend: React 18 + TypeScript strict, Tailwind utilities, ECharts via the shared `EChartBox` wrapper; preserve responsive behavior on desktop / tablet / phone portrait & landscape.
- Money math stays in integer micro-USD through `backend/billing.py`; never introduce float accumulation into conservation-checked paths.
- User-facing copy: plain, human, no internal architecture jargon (L1–L4, FEFO, revision numbers) leaking into the UI.

## Pull requests

- Branch from `main`, keep commits atomic and descriptive.
- Fill in the PR template: what changed, why, and the verification output (pytest count, build result, UI audit result).
- A PR that touches rates, auth, ingest or the ledger must name the specific regression tests it ran.