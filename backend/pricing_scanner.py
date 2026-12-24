"""Dynamic weekly pricing & promotion scanner (non-destructive audit + official source diff)."""
from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import format_utc, get_data_dir, parse_iso_utc
from .db import UsageDatabase
from .pricing import PricingEngine

_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style|noscript|svg|template)\b[^>]*>.*?</(?:script|style|noscript|svg|template)>", re.I | re.S)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_PRICE_SIGNAL_RE = re.compile(
    r"(?:(?:\$|USD\s*|CNY\s*|RMB\s*|¥|￥)\s*\d+(?:\.\d{1,4})?(?:\s*/\s*(?:1\s*[mM]|million|百万|1[kK]|千))?"
    r"|\d+(?:\.\d{1,4})?\s*(?:元|美元)\s*/\s*(?:百万|1M|千)"
    r"|\d+(?:\.\d{1,2})?\s*折"
    r"|\d{1,2}%\s*(?:off|discount|折扣))",
    re.I,
)
_PROMO_KEYWORD_RE = re.compile(
    r"(?:off[- ]?peak|错峰|夜间|限时|促销|优惠|折扣|discount|promo|free\s*tier|免费额度|cache\s*write|缓存写入|context\s*cach|effective\s+(?:from|date)|生效日期|202[6-9]-\d{2}-\d{2}|202[6-9]年\d{1,2}月)",
    re.I,
)

FetcherFn = Callable[[str, int], tuple[int, str]]


def get_scans_dir(data_dir: Path | None = None) -> Path:
    root = (data_dir or get_data_dir()) / "pricing_scans"
    root.mkdir(parents=True, exist_ok=True)
    return root


def validate_source_url(url: str) -> str:
    """Allow only public HTTPS URLs (SSRF guardrail)."""
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Only https:// pricing source URLs are allowed: {url}")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal")):
        raise ValueError(f"Disallowed local/private host in pricing source URL: {url}")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            raise ValueError(f"Disallowed IP address in pricing source URL: {url}")
    except ValueError as exc:
        if "Disallowed" in str(exc):
            raise
    return parsed.geturl()


def extract_visible_text(raw_html: str) -> str:
    cleaned = _COMMENT_RE.sub(" ", raw_html or "")
    cleaned = _SCRIPT_STYLE_RE.sub(" ", cleaned)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def extract_pricing_signals(text: str, max_snippets: int = 24) -> dict[str, Any]:
    """Extract normalized price figures, promo/off-peak keywords, and effective dates."""
    raw_prices = [m.group(0).strip() for m in _PRICE_SIGNAL_RE.finditer(text)]
    unique_prices = sorted({re.sub(r"\s+", " ", p) for p in raw_prices})

    snippets: list[str] = []
    seen_snip: set[str] = set()
    for m in _PROMO_KEYWORD_RE.finditer(text):
        start = max(0, m.start() - 45)
        end = min(len(text), m.end() + 75)
        snip = text[start:end].strip()
        key = snip.lower()
        if key not in seen_snip:
            seen_snip.add(key)
            snippets.append(snip)
            if len(snippets) >= max_snippets:
                break

    dates = sorted(set(re.findall(r"202[6-9]-\d{2}-\d{2}", text)))
    signal_payload = {
        "prices": unique_prices[:120],
        "dates": dates[:40],
        "promo_hits": len(snippets),
    }
    signal_fp = hashlib.sha256(
        json.dumps(signal_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {
        "signal_fingerprint": signal_fp,
        "price_tokens_count": len(unique_prices),
        "price_tokens_sample": unique_prices[:30],
        "dates_found": dates[:20],
        "promo_snippets": snippets,
    }


def _default_fetch(url: str, timeout_seconds: int = 15) -> tuple[int, str]:
    safe_url = validate_source_url(url)
    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": "AgentUsageHub-PricingScanner/2.0 (+local-readonly-audit)",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=max(3, int(timeout_seconds))) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        raw = resp.read(2_500_000)
        charset = resp.headers.get_content_charset() or "utf-8"
        text = raw.decode(charset, errors="replace")
        return status, text


def _load_scan_state(scans_dir: Path) -> dict[str, Any]:
    state_path = scans_dir / "state.json"
    if not state_path.is_file():
        return {"last_scan_at": None, "sources": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"last_scan_at": None, "sources": {}}
    except Exception:
        return {"last_scan_at": None, "sources": {}}


def _save_scan_state(scans_dir: Path, state: dict[str, Any]) -> None:
    state_path = scans_dir / "state.json"
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, state_path)


def list_scan_reports(data_dir: Path | None = None, limit: int = 20) -> dict[str, Any]:
    scans_dir = get_scans_dir(data_dir)
    state = _load_scan_state(scans_dir)
    reports: list[dict[str, Any]] = []
    for p in sorted(scans_dir.glob("scan-*.json"), reverse=True)[: max(1, int(limit))]:
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
            summary = payload.get("summary") or {}
            reports.append(
                {
                    "file": p.name,
                    "path": str(p),
                    "scanned_at": payload.get("scanned_at"),
                    "sources_checked": summary.get("sources_checked", 0),
                    "signal_changed_count": summary.get("signal_changed_count", 0),
                    "needs_manual_web_verify_count": summary.get("needs_manual_web_verify_count", 0),
                    "upcoming_urgent_count": summary.get("upcoming_urgent_count", 0),
                    "unpriced_active_count": summary.get("unpriced_active_count", 0),
                }
            )
        except Exception:
            continue

    last_scan_at = state.get("last_scan_at")
    days_since: float | None = None
    if last_scan_at:
        try:
            days_since = round((datetime.now(timezone.utc) - parse_iso_utc(last_scan_at)).total_seconds() / 86400.0, 2)
        except Exception:
            days_since = None

    return {
        "scans_dir": str(scans_dir),
        "last_scan_at": last_scan_at,
        "days_since_last_scan": days_since,
        "stale": (days_since is None or days_since > 7.0),
        "reports": reports,
    }


def build_pricing_audit(
    db: UsageDatabase,
    pricing: PricingEngine,
    data_dir: Path | None = None,
    *,
    lookahead_days: int = 45,
    active_lookback_days: int = 30,
) -> dict[str, Any]:
    """Read-only pricing health audit: validation, periods, active models, pending diffs, and scan freshness."""
    validation_errors = pricing.validate()
    upcoming = pricing.list_upcoming_transitions(lookahead_days=lookahead_days)
    usage_summary = db.get_active_model_usage_summary(days=active_lookback_days)
    pending_diff = db.get_pricing_pending_diff()
    scan_meta = list_scan_reports(data_dir, limit=10)

    models_with_periods = [
        k for k, card in sorted(pricing.models.items())
        if isinstance(card.get("effective_periods"), list) and len(card["effective_periods"]) > 0
    ]
    models_with_off_peak = [
        k for k, card in sorted(pricing.models.items())
        if isinstance(card.get("off_peak"), dict)
        or any(isinstance(p, dict) and isinstance(p.get("off_peak"), dict) for p in (card.get("effective_periods") or []))
    ]
    configured_named = [k for k in pricing.models.keys() if k != "default"]

    return {
        "audited_at": format_utc(datetime.now(timezone.utc)),
        "pricing_path": str(pricing.pricing_path),
        "config_sha256": pricing.config_sha256,
        "applied_pricing_sha256": db.get_cursor("hub:pricing_sha256") or "",
        "fx_cny_per_usd": pricing.fx,
        "fx_aud_per_usd": pricing.fx_aud,
        "validation_ok": len(validation_errors) == 0,
        "validation_errors": validation_errors,
        "summary": {
            "configured_models_count": len(configured_named),
            "models_with_effective_periods_count": len(models_with_periods),
            "models_with_off_peak_count": len(models_with_off_peak),
            "monitored_vendors_count": len(pricing.sources),
            "upcoming_transitions_count": len(upcoming),
            "upcoming_urgent_count": sum(1 for item in upcoming if item.get("urgent")),
            "unpriced_active_count": len(usage_summary["unpriced_models"]),
            "recent_active_models_count": len(usage_summary["recent_active_models"]),
            "has_pending_recompute_diff": pending_diff is not None,
            "scan_stale": scan_meta["stale"],
        },
        "models_with_effective_periods": models_with_periods,
        "models_with_off_peak": models_with_off_peak,
        "upcoming_transitions": upcoming,
        "usage_summary": usage_summary,
        "pending_recompute_diff": pending_diff,
        "pricing_sources": pricing.sources,
        "scan_status": scan_meta,
    }


def render_scan_markdown(report: dict[str, Any]) -> str:
    """Render a concise human-readable Markdown report for weekly pricing review."""
    s = report["summary"]
    lines = [
        f"# Agent Usage Hub 动态价格与优惠巡检报告 ({report['scanned_at'][:10]})",
        "",
        f"- 扫描时间 (UTC): `{report['scanned_at']}`",
        f"- 当前费率指纹: `{report['config_sha256'][:12]}`（已应用 DB 指纹: `{report['applied_pricing_sha256'][:12] or '未记录'}`）",
        f"- 安全门禁: **只读扫描，绝不自动改写 `pricing.yaml` 或历史账单**；新增调价一律追加 `effective_from` 分段并先跑 Dry-Run 对比。",
        "",
        "## 一、巡检摘要",
        "",
        "| 指标 | 数值 | 说明 |",
        "|---|---:|---|",
        f"| 已核查官方来源 URL | {s['sources_checked']} | 覆盖 {s['vendors_checked']} 家厂商 |",
        f"| 价格/优惠信号变动 | {s['signal_changed_count']} | 需核对是否调价或上线新促销 |",
        f"| 需 Web 搜索复核（JS 渲染或抓取受限） | {s['needs_manual_web_verify_count']} | 建议自动化任务用 Web Search 交叉核验 |",
        f"| 未来 {report['lookahead_days']} 天内生效/到期切换 | {s['upcoming_transitions_count']}（其中 14 天内紧急 {s['upcoming_urgent_count']}） | 含促销截止、缓存写调价、节假日表续期 |",
        f"| 活跃兜底未定价模型 | {s['unpriced_active_count']} | 命中 `default` 兜底价的模型数 |",
        f"| 待确认历史重算差异 | {'有' if s['has_pending_recompute_diff'] else '无'} | 若存在，先通过 `preview_recompute_costs` 审查 |",
        "",
    ]

    upcoming = report.get("upcoming_transitions") or []
    lines.append("## 二、即将到期的优惠与费率切换")
    lines.append("")
    if upcoming:
        lines.append("| 模型 | 类型 | 阶段 ID | 生效时间 (UTC) | 剩余天数 | 备注 |")
        lines.append("|---|---|---|---|---:|---|")
        for u in upcoming:
            flag = " **[紧急]**" if u.get("urgent") else ""
            lines.append(
                f"| `{u['model']}` | `{u['kind']}` | `{u['period_id']}` | `{u['effective_at']}` | {u['days_until']}d{flag} | {u.get('note', '')} |"
            )
    else:
        lines.append(f"- 未来 {report['lookahead_days']} 天内无已配置的切价或促销到期节点。")
    lines.append("")

    unpriced = (report.get("usage_summary") or {}).get("unpriced_models") or []
    if unpriced:
        lines.append("## 三、未定价兜底模型告警")
        lines.append("")
        lines.append("| 模型 | 历史请求数 | 总 Tokens | 估算金额 (USD) | 最近使用 |")
        lines.append("|---|---:|---:|---:|---|")
        for m in unpriced:
            lines.append(
                f"| `{m['model']}` | {m['events']} | {m['total_tokens']:,} | ${m['cost_usd']:.4f} | `{m['last_seen']}` |"
            )
        lines.append("")

    lines.append("## 四、各厂商官方价表来源扫描明细")
    lines.append("")
    lines.append("| 厂商 | 状态 | HTTP | 价格信号数 | 促销/优惠命中 | 来源 URL | 备注 |")
    lines.append("|---|---|---:|---:|---:|---|---|")
    for item in report.get("source_results") or []:
        note = item.get("error") or item.get("diff_summary") or item.get("watch_notes", "")
        note = str(note).replace("|", "/")[:120]
        lines.append(
            f"| {item['display_name']} | `{item['status']}` | {item.get('http_status') or '-'} | "
            f"{item.get('price_tokens_count', 0)} | {item.get('promo_hits', 0)} | {item['url']} | {note} |"
        )
    lines.append("")

    changed_items = [x for x in (report.get("source_results") or []) if x["status"] == "signal_changed"]
    if changed_items:
        lines.append("## 五、信号变动详情（需人工或 Web Search 核价）")
        lines.append("")
        for item in changed_items:
            lines.append(f"### {item['display_name']} — {item['url']}")
            if item.get("added_price_tokens"):
                lines.append(f"- 新增价格标记: `{', '.join(item['added_price_tokens'][:15])}`")
            if item.get("removed_price_tokens"):
                lines.append(f"- 移除价格标记: `{', '.join(item['removed_price_tokens'][:15])}`")
            if item.get("promo_snippets"):
                lines.append("- 优惠/错峰/日期摘录:")
                for sn in item["promo_snippets"][:6]:
                    lines.append(f"  - {sn}")
            lines.append("")

    return "\n".join(lines) + "\n"


def run_pricing_scan(
    db: UsageDatabase,
    pricing: PricingEngine,
    data_dir: Path | None = None,
    *,
    vendors: list[str] | None = None,
    lookahead_days: int = 45,
    timeout_seconds: int = 15,
    save_report: bool = True,
    fetcher: FetcherFn | None = None,
) -> dict[str, Any]:
    """Scan monitored official pricing URLs, diff signals against previous baseline, and persist report."""
    now_dt = datetime.now(timezone.utc)
    now_s = format_utc(now_dt) or now_dt.isoformat()
    scans_dir = get_scans_dir(data_dir)
    prev_state = _load_scan_state(scans_dir)
    prev_sources = dict(prev_state.get("sources") or {})
    new_sources_state = dict(prev_sources)

    audit = build_pricing_audit(db, pricing, data_dir, lookahead_days=lookahead_days)
    fetch_fn = fetcher or _default_fetch
    vendor_filter = {str(v).strip().lower() for v in vendors if str(v).strip()} if vendors else None

    source_results: list[dict[str, Any]] = []
    vendors_checked: set[str] = set()

    for vendor_id, cfg in sorted(pricing.sources.items()):
        if vendor_filter and vendor_id not in vendor_filter:
            continue
        vendors_checked.add(vendor_id)
        display_name = str(cfg.get("display_name") or vendor_id)
        watch_notes = str(cfg.get("watch_notes") or "")
        urls = cfg.get("urls") or []
        for url in urls:
            url_s = str(url).strip()
            if not url_s:
                continue
            prev_entry = prev_sources.get(url_s) if isinstance(prev_sources.get(url_s), dict) else None
            row: dict[str, Any] = {
                "vendor_id": vendor_id,
                "display_name": display_name,
                "url": url_s,
                "watch_notes": watch_notes,
                "http_status": None,
                "status": "fetch_failed",
                "needs_web_verify": False,
                "price_tokens_count": 0,
                "promo_hits": 0,
                "content_sha256": None,
                "signal_fingerprint": None,
                "added_price_tokens": [],
                "removed_price_tokens": [],
                "promo_snippets": [],
                "diff_summary": "",
                "error": None,
            }
            try:
                http_status, raw_body = fetch_fn(url_s, timeout_seconds)
                row["http_status"] = http_status
                visible = extract_visible_text(raw_body)
                content_sha = hashlib.sha256(visible.encode("utf-8")).hexdigest()
                sig = extract_pricing_signals(visible)
                row["content_sha256"] = content_sha
                row["signal_fingerprint"] = sig["signal_fingerprint"]
                row["price_tokens_count"] = sig["price_tokens_count"]
                row["promo_hits"] = len(sig["promo_snippets"])
                row["promo_snippets"] = sig["promo_snippets"][:8]
                row["dates_found"] = sig["dates_found"]

                if http_status >= 400:
                    row["status"] = "fetch_failed"
                    row["needs_web_verify"] = True
                    row["error"] = f"HTTP {http_status}"
                elif len(visible) < 300 or sig["price_tokens_count"] == 0:
                    row["status"] = "js_rendered_thin"
                    row["needs_web_verify"] = True
                    row["diff_summary"] = f"页面静态文本仅 {len(visible)} 字或未提取到价格标记，建议 Web Search 核验"
                elif prev_entry is None:
                    row["status"] = "first_baseline"
                    row["diff_summary"] = f"首次建档基线（提取 {sig['price_tokens_count']} 个价格标记）"
                elif prev_entry.get("content_sha256") == content_sha:
                    row["status"] = "unchanged"
                    row["diff_summary"] = "页面与上次基线完全一致"
                elif prev_entry.get("signal_fingerprint") == sig["signal_fingerprint"]:
                    row["status"] = "page_changed_signals_same"
                    row["diff_summary"] = "页面文案微调，但价格/日期/优惠信号未变"
                else:
                    row["status"] = "signal_changed"
                    row["needs_web_verify"] = True
                    prev_prices = set(prev_entry.get("price_tokens_sample") or [])
                    cur_prices = set(sig["price_tokens_sample"])
                    added = sorted(cur_prices - prev_prices)
                    removed = sorted(prev_prices - cur_prices)
                    row["added_price_tokens"] = added[:20]
                    row["removed_price_tokens"] = removed[:20]
                    row["diff_summary"] = f"价格/优惠信号变化（+{len(added)} / -{len(removed)} 标记）"

                if http_status < 400 and len(visible) >= 300 and sig["price_tokens_count"] > 0:
                    new_sources_state[url_s] = {
                        "vendor_id": vendor_id,
                        "last_ok_at": now_s,
                        "content_sha256": content_sha,
                        "signal_fingerprint": sig["signal_fingerprint"],
                        "price_tokens_sample": sig["price_tokens_sample"],
                        "dates_found": sig["dates_found"],
                    }
            except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                row["status"] = "fetch_failed"
                row["needs_web_verify"] = True
                row["error"] = str(exc)[:180]
            source_results.append(row)

    summary = {
        "vendors_checked": len(vendors_checked),
        "sources_checked": len(source_results),
        "signal_changed_count": sum(1 for r in source_results if r["status"] == "signal_changed"),
        "page_changed_signals_same_count": sum(1 for r in source_results if r["status"] == "page_changed_signals_same"),
        "unchanged_count": sum(1 for r in source_results if r["status"] == "unchanged"),
        "first_baseline_count": sum(1 for r in source_results if r["status"] == "first_baseline"),
        "needs_manual_web_verify_count": sum(1 for r in source_results if r["needs_web_verify"]),
        "upcoming_transitions_count": len(audit["upcoming_transitions"]),
        "upcoming_urgent_count": audit["summary"]["upcoming_urgent_count"],
        "unpriced_active_count": audit["summary"]["unpriced_active_count"],
        "has_pending_recompute_diff": audit["summary"]["has_pending_recompute_diff"],
    }

    report: dict[str, Any] = {
        "scanned_at": now_s,
        "lookahead_days": int(lookahead_days),
        "config_sha256": pricing.config_sha256,
        "applied_pricing_sha256": audit["applied_pricing_sha256"],
        "validation_ok": audit["validation_ok"],
        "validation_errors": audit["validation_errors"],
        "summary": summary,
        "upcoming_transitions": audit["upcoming_transitions"],
        "usage_summary": audit["usage_summary"],
        "pending_recompute_diff": audit["pending_recompute_diff"],
        "source_results": source_results,
        "report_files": {},
    }

    if save_report:
        stamp = now_dt.strftime("%Y-%m-%dT%H%M%SZ")
        day_s = now_dt.strftime("%Y-%m-%d")
        json_path = scans_dir / f"scan-{stamp}.json"
        md_path = scans_dir / f"scan-{day_s}.md"
        latest_md_path = scans_dir / "latest-scan.md"
        md_text = render_scan_markdown(report)
        report["report_files"] = {
            "json": str(json_path),
            "markdown": str(md_path),
            "latest_markdown": str(latest_md_path),
        }
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(md_text, encoding="utf-8")
        latest_md_path.write_text(md_text, encoding="utf-8")
        _save_scan_state(scans_dir, {"last_scan_at": now_s, "sources": new_sources_state})

    return report
