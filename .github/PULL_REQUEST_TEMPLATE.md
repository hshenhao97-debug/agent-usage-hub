## What & why

Describe the change and the problem it solves. Link the related issue.

## Type of change

- [ ] Bug fix
- [ ] New feature
- [ ] Pricing rate update (public source cited in `PRICING.md`)
- [ ] Docs / chore

## Verification (paste actual output)

- [ ] `python -m pytest -q` — all passed (count: ____)
- [ ] `cd frontend && npm ci && npm run build` — zero errors (if frontend touched)
- [ ] `python tests/ui_audit_playwright.py` — synthetic mode, screenshots reviewed (if UI touched)
- [ ] `python tests/ui_work_ledger_playwright.py` — synthetic mode, 4 viewports green (if ledger/quota UI touched)
- [ ] `python -m pytest tests/test_pricing_rates.py -q` — passed (if rates touched)

## Privacy & safety checklist

- [ ] No real user data, personal paths, account/session IDs, tokens or billing amounts anywhere in this PR (code, tests, fixtures, docs, screenshots).
- [ ] The OSS privacy hygiene gate passes unmodified.
- [ ] Money math stays in integer micro-USD; conservation checks still hold.
- [ ] Auth / CSRF / ingest restrictions are not weakened.