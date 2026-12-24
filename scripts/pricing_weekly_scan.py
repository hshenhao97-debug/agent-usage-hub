"""Standalone CLI for Agent Usage Hub pricing audit, weekly scan, and guarded recompute.

Examples:
    python scripts/pricing_weekly_scan.py --audit-only
    python scripts/pricing_weekly_scan.py --scan
    python scripts/pricing_weekly_scan.py --preview-recompute
    python scripts/pricing_weekly_scan.py --apply-recompute --only-changed
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from backend.config import get_data_dir, load_config  # noqa: E402
from backend.db import UsageDatabase  # noqa: E402
from backend.pricing import PricingEngine  # noqa: E402
from backend.pricing_scanner import build_pricing_audit, render_scan_markdown, run_pricing_scan  # noqa: E402


def _backup_runtime_files(data_dir: Path, pricing_sha: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    bdir = data_dir / "backups" / f"pricing-{stamp}-{pricing_sha[:8]}"
    bdir.mkdir(parents=True, exist_ok=True)
    hashes: list[str] = []
    for fname in ("pricing.yaml", "usage_hub.sqlite", "work_ledger.sqlite"):
        src = data_dir / fname
        if src.is_file():
            dst = bdir / fname
            shutil.copy2(src, dst)
            h = hashlib.sha256(dst.read_bytes()).hexdigest()
            hashes.append(f"{h}  {fname}")
    (bdir / "SHA256.txt").write_text("\n".join(hashes) + "\n", encoding="utf-8")
    return bdir


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Usage Hub weekly pricing scanner & guarded recompute CLI")
    parser.add_argument("--data-dir", type=Path, default=None, help="Override runtime data dir (default ~/.agent-usage-hub)")
    parser.add_argument("--audit-only", action="store_true", help="Run offline pricing & usage audit only")
    parser.add_argument("--scan", action="store_true", help="Fetch official vendor pricing URLs and save dated diff report")
    parser.add_argument("--vendors", type=str, default=None, help="Comma-separated vendor filter for --scan")
    parser.add_argument("--lookahead-days", type=int, default=45, help="Upcoming transition lookahead window in days")
    parser.add_argument("--timeout", type=int, default=15, help="Per-URL HTTP timeout in seconds")
    parser.add_argument("--preview-recompute", action="store_true", help="Run read-only dry-run recompute diff preview")
    parser.add_argument("--apply-recompute", action="store_true", help="Apply guarded recompute (auto-backs up first)")
    parser.add_argument("--only-changed", action="store_true", default=True, help="Update only rows whose computed pricing changed")
    parser.add_argument("--all-rows", action="store_true", help="Force update all rows in scope (sets pricing_version everywhere)")
    parser.add_argument("--start-utc", type=str, default=None, help="Inclusive UTC start bound for recompute")
    parser.add_argument("--end-utc", type=str, default=None, help="Exclusive UTC end bound for recompute")
    parser.add_argument("--models", type=str, default=None, help="Comma-separated canonical model filter for recompute")
    parser.add_argument("--accounts", type=str, default=None, help="Comma-separated account_id filter for recompute")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    args = parser.parse_args()

    data_dir = args.data_dir or get_data_dir()
    cfg = load_config(data_dir)
    tz_name = str((cfg.get("server") or {}).get("timezone") or cfg.get("timezone") or "Asia/Shanghai")
    pricing = PricingEngine(data_dir)
    db = UsageDatabase(
        data_dir=data_dir,
        timezone_name=tz_name,
        pricing=pricing,
        accounts_cfg=cfg.get("accounts") if "accounts" in cfg else None,
        auto_recompute_on_pricing_change=False,
    )
    try:
        model_list = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else None
        acct_list = [a.strip() for a in args.accounts.split(",") if a.strip()] if args.accounts else None

        if args.apply_recompute:
            backup_dir = _backup_runtime_files(data_dir, pricing.config_sha256)
            res = db.recompute_costs(
                start_utc=args.start_utc,
                end_utc=args.end_utc,
                models=model_list,
                accounts=acct_list,
                only_changed=(not args.all_rows),
                update_pricing_hash=True,
            )
            res["backup_dir"] = str(backup_dir)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"[Backup] {backup_dir}")
                print(
                    f"[Recompute Applied] scanned={res['scanned_events']} changed={res['changed_events']} "
                    f"updated={res['updated_events']} old=${res['old_total_usd']:.4f} "
                    f"new=${res['new_total_usd']:.4f} delta=${res['delta_usd']:+.4f} (¥{res['delta_cny']:+.2f})"
                )
            return 0

        if args.preview_recompute:
            res = db.preview_recompute_costs(
                start_utc=args.start_utc,
                end_utc=args.end_utc,
                models=model_list,
                accounts=acct_list,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[Dry-Run Preview] scanned={res['scanned_events']} changed={res['changed_events']} "
                    f"old=${res['old_total_usd']:.4f} new=${res['new_total_usd']:.4f} "
                    f"delta=${res['delta_usd']:+.4f} (¥{res['delta_cny']:+.2f})"
                )
                for row in res["by_model"][:15]:
                    print(
                        f"  - {row['model']:26s} events={row['events_changed']:6d} "
                        f"${row['old_usd']:10.2f} -> ${row['new_usd']:10.2f} "
                        f"(delta=${row['delta_usd']:+9.2f} / ¥{row['delta_cny']:+10.2f}) periods={row['periods_applied']}"
                    )
            return 0

        if args.scan:
            vendor_list = [v.strip() for v in args.vendors.split(",") if v.strip()] if args.vendors else None
            report = run_pricing_scan(
                db,
                pricing,
                data_dir,
                vendors=vendor_list,
                lookahead_days=args.lookahead_days,
                timeout_seconds=args.timeout,
                save_report=True,
            )
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(render_scan_markdown(report))
                print(f"Saved report: {report['report_files'].get('markdown')}")
            return 0

        # Default: --audit-only
        audit = build_pricing_audit(db, pricing, data_dir, lookahead_days=args.lookahead_days)
        if args.json:
            print(json.dumps(audit, ensure_ascii=False, indent=2))
        else:
            s = audit["summary"]
            print(
                f"[Pricing Audit] configured={s['configured_models_count']} "
                f"segmented={s['models_with_effective_periods_count']} "
                f"upcoming={s['upcoming_transitions_count']} (urgent={s['upcoming_urgent_count']}) "
                f"unpriced_active={s['unpriced_active_count']} "
                f"pending_diff={s['has_pending_recompute_diff']} "
                f"scan_stale={s['scan_stale']}"
            )
            for u in audit["upcoming_transitions"]:
                print(f"  - [{u['days_until']}d] {u['model']} {u['kind']} ({u['period_id']}) @ {u['effective_at']} {u['note']}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
