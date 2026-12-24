"""Read-only generic quota advice engine (OSS, frozen schema 2.0).

Pure transformation over ``UsageAggregator.get_quotas_summary()`` and
``PricingEngine.config``. The module never writes to the database, never
performs network I/O, and never mutates its inputs.

Design rules (generic, task-agnostic):
- ``task_kind`` is accepted for forward compatibility; v2.0 recommendations
  are computed from generic rules only and do not branch on task kind.
- Confidence tiers map source kinds: exact_api / embedded_log -> official,
  cli_calibrated -> cli_calibrated, exact_credit_pool / budget_estimate /
  local_estimate -> local_estimate. Missing, expired or contradicted
  evidence degrades the tier to unknown.
- Pools with unknown confidence, contradicted/unstable evidence, expired
  readings, or exhausted headroom (remaining_pct <= 2.0) are never placed
  in the positive recommendation ranks.
- Peak/off-peak pricing is evaluated independently per rate card that
  actually configures ``off_peak`` (never a single global boolean).
- Grant expiries follow FEFO: the next *valid* (active, unexpired, with
  remaining balance) grant expiry is surfaced, not the latest end date.
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any

from .config import format_utc, get_zone, parse_iso_utc
from .pricing import PricingEngine
from .quota_evidence import parse_strict_iso_utc

SCHEMA_VERSION = "2.0"

EXHAUSTED_PCT = 2.0
EXPIRING_CREDIT_DAYS = 7
STALE_OBSERVATION_HOURS = 24.0
UNSTABLE_ETA_HOURS = 24.0

_TIER_RANK = {"official": 3, "cli_calibrated": 2, "local_estimate": 1, "unknown": 0}
_SOURCE_TIER = {
    "exact_api": "official",
    "embedded_log": "official",
    "cli_calibrated": "cli_calibrated",
    "exact_credit_pool": "local_estimate",
    "budget_estimate": "local_estimate",
    "local_estimate": "local_estimate",
}
# Higher wins when rolling up the worst evidence state across windows.
_EVIDENCE_SEVERITY = {"stable": 0, "suspect": 1, "pending_reset": 2, "unstable": 3, "unknown": 4, "contradicted": 5}
_POSITIVE_RISKS = ("safe", "caution", "expiring_credit")
_BLOCKED_EVIDENCE = ("contradicted", "unstable", "pending_reset", "unknown")


def _num(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    return None


def _parse_observed_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return parse_strict_iso_utc(raw)
    except (OverflowError, ValueError, TypeError, OSError):
        return None


def _window_evidence(w: dict[str, Any], now_utc: datetime) -> tuple[str, str]:
    """Return (confidence_tier, evidence_state) for one normalized quota window."""
    source = str(w.get("source_kind") or "")
    tier = _SOURCE_TIER.get(source, "unknown")

    # Respect upstream evidence adjudication from quota_evidence / quota_latest across ALL warning sources.
    upstream_state = str(w.get("evidence_state") or "").strip().lower()
    pw = w.get("probe_warning")
    all_states = [s for s in (upstream_state,) if s]
    if isinstance(pw, dict):
        top_pw = str(pw.get("evidence_state") or "").strip().lower()
        if top_pw:
            all_states.append(top_pw)
        for src_w in pw.get("sources") or []:
            if isinstance(src_w, dict):
                st = str(src_w.get("evidence_state") or "").strip().lower()
                if st:
                    all_states.append(st)
    upstream_suspect = False
    if all_states:
        worst_upstream = max(all_states, key=lambda s: _EVIDENCE_SEVERITY.get(s, 5))
        if worst_upstream in ("contradicted", "unstable", "pending_reset", "unknown"):
            return "unknown", worst_upstream
        if worst_upstream == "suspect":
            upstream_suspect = True

    used_pct = _num(w.get("used_percent"))
    used = _num(w.get("used_value"))
    rem = _num(w.get("remaining_value"))
    limit = _num(w.get("limit_value"))
    unit = str(w.get("unit") or "").lower()

    # Arithmetic contradiction: used + remaining must reconcile with the limit.
    contradicted = False
    if used_pct is not None and (used_pct < -0.01 or used_pct > 100.01):
        contradicted = True
    if rem is not None and rem < -1e-9:
        contradicted = True
    # Credit pools legitimately break used + remaining == limit: the limit includes
    # expired grants while remaining only counts active ones (FEFO accounting).
    if source != "exact_credit_pool" and limit is not None and limit > 0 and used is not None and rem is not None:
        if abs(used + rem - limit) > max(0.05, limit * 0.005):
            contradicted = True
    if unit == "percent" and used_pct is not None and rem is not None and (limit is None or abs(limit - 100.0) < 1e-9):
        if abs((100.0 - used_pct) - rem) > 0.5:
            contradicted = True
    if contradicted:
        return "unknown", "contradicted"

    resets_raw = w.get("resets_at")
    resets_at = parse_iso_utc(resets_raw) if resets_raw else None
    if resets_at is not None and resets_at < now_utc:
        # Reading expired and not refreshed yet: untrusted until a new snapshot lands.
        return "unknown", "pending_reset"

    if tier == "unknown":
        return "unknown", "unknown"

    if source == "budget_estimate":
        return tier, "suspect"
    if source == "local_estimate":
        return tier, "suspect"

    observed_raw = w.get("observed_at")
    if observed_raw is not None and str(observed_raw).strip() != "":
        observed_dt = _parse_observed_utc(observed_raw)
        if observed_dt is None:
            return "unknown", "unknown"
        if (now_utc - observed_dt).total_seconds() > STALE_OBSERVATION_HOURS * 3600.0:
            return tier, "suspect"

    eta_raw = w.get("estimated_depletion_at")
    if eta_raw and rem is not None and rem > 0:
        eta = parse_iso_utc(eta_raw)
        hours_to_eta = (eta - now_utc).total_seconds() / 3600.0
        if 0 <= hours_to_eta <= UNSTABLE_ETA_HOURS and (resets_at is None or eta < resets_at):
            # Actively draining dry before the next refresh: headroom reading is unstable.
            return tier, "unstable"

    if upstream_suspect:
        return tier, "suspect"

    return tier, "stable"


def _normalize_window(w: dict[str, Any], now_utc: datetime) -> dict[str, Any]:
    tier, evidence = _window_evidence(w, now_utc)
    unit = str(w.get("unit") or "")
    used_pct = _num(w.get("used_percent"))
    rem = _num(w.get("remaining_value"))
    limit = _num(w.get("limit_value"))

    remaining_pct: float | None = None
    if unit.lower() == "percent" and used_pct is not None:
        remaining_pct = round(max(0.0, min(100.0, 100.0 - used_pct)), 2)
    elif limit is not None and limit > 0 and rem is not None:
        remaining_pct = round(max(0.0, min(100.0, rem / limit * 100.0)), 2)

    resets_raw = w.get("resets_at")
    reset_in_hours: float | None = None
    if resets_raw:
        reset_dt = parse_iso_utc(resets_raw)
        reset_in_hours = round(max(0.0, (reset_dt - now_utc).total_seconds() / 3600.0), 2)

    valid_until: str | None = None
    if unit.lower() == "percent" or w.get("window_name") in ("monthly_budget", "promo_credit"):
        valid_until = resets_raw

    observed_raw = w.get("observed_at")
    if isinstance(observed_raw, str):
        observed_at = observed_raw.strip() or None
    elif observed_raw is not None:
        observed_at = str(observed_raw).strip() or None
    else:
        observed_at = None
    observed_age_seconds: float | None = None
    if observed_at is not None and isinstance(observed_raw, str):
        observed_dt = _parse_observed_utc(observed_at)
        if observed_dt is not None:
            observed_age_seconds = round(max(0.0, (now_utc - observed_dt).total_seconds()), 1)

    return {
        "window_name": w.get("window_name"),
        "remaining_pct": remaining_pct,
        "used_pct": used_pct,
        "remaining_value": rem,
        "unit": unit,
        "resets_at": resets_raw,
        "reset_in_hours": reset_in_hours,
        "valid_until": valid_until,
        "source_kind": w.get("source_kind"),
        "confidence_tier": tier,
        "evidence_state": evidence,
        "observed_at": observed_at,
        "observed_age_seconds": observed_age_seconds,
    }


def _grant_expiries(extra: dict[str, Any], today_str: str) -> tuple[list[dict[str, Any]], str | None, int | None]:
    """List unexpired grants (end ASC) and the next *valid* grant expiry (FEFO)."""
    grants = extra.get("grants") or []
    today_d = datetime.strptime(today_str, "%Y-%m-%d").date()
    unexpired: list[dict[str, Any]] = []
    for g in grants:
        if not isinstance(g, dict):
            continue
        end = str(g.get("end") or "")
        if len(end) < 10 or end[:10] < today_str:
            continue
        unexpired.append(g)
    unexpired.sort(key=lambda g: (str(g.get("end") or ""), str(g.get("start") or ""), str(g.get("grant_id") or "")))

    entries: list[dict[str, Any]] = []
    next_end: str | None = None
    next_days: int | None = None
    for g in unexpired:
        end = str(g.get("end"))[:10]
        start = str(g.get("start") or "")[:10]
        rem = _num(g.get("remaining_usd"))
        try:
            days = max(0, (datetime.strptime(end, "%Y-%m-%d").date() - today_d).days)
        except ValueError:
            days = None
        entries.append(
            {
                "grant_id": g.get("grant_id"),
                "label": g.get("label"),
                "amount_usd": _num(g.get("amount_usd")),
                "remaining_usd": rem,
                "start": g.get("start"),
                "end": g.get("end"),
                "source_subscription": g.get("source_subscription"),
                "days_remaining": days,
            }
        )
        # Next valid = already started, unexpired, with remaining balance; earliest end wins.
        if next_end is None and rem is not None and rem > 0 and start and start <= today_str <= end:
            next_end = end
            next_days = days

    next_iso = f"{next_end}T23:59:59Z" if next_end else None
    return entries, next_iso, next_days


def _cash_overflow_risk(promo_w: dict[str, Any] | None, next_days: int | None) -> str:
    if promo_w is None:
        return "none"
    extra = promo_w.get("extra") or {}
    rem = _num(promo_w.get("remaining_value"))
    burn = _num(extra.get("daily_burn_usd"))
    overflow = _num(extra.get("overflow_cash_usd")) or 0.0
    if rem is None or burn is None:
        return "unknown"
    if overflow > 0 or (rem <= 0 and burn > 0):
        return "high"
    horizon = next_days if next_days is not None else _num(extra.get("days_remaining"))
    if horizon is not None and burn * float(horizon) > rem:
        return "medium"
    if burn > 0:
        return "low"
    return "none"


def _pick_binding_window(windows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Tightest percent window wins; otherwise the spendable value constraint."""
    pct_windows = [w for w in windows if str(w.get("unit") or "").lower() == "percent" and w.get("remaining_pct") is not None]
    if pct_windows:
        return min(pct_windows, key=lambda w: w["remaining_pct"])
    for name in ("promo_credit", "cash_balance", "monthly_budget"):
        matches = [w for w in windows if w.get("window_name") == name and w.get("remaining_value") is not None]
        if matches:
            return matches[0]
    valued = [w for w in windows if w.get("remaining_value") is not None]
    if valued:
        return valued[0]
    return windows[0] if windows else None


def _pool_risk_level(
    *,
    confidence_tier: str,
    evidence_state: str,
    remaining_pct: float | None,
    value_exhausted: bool,
    promo_w: dict[str, Any] | None,
    next_days: int | None,
    cash_overflow_risk: str,
) -> str:
    if confidence_tier == "unknown" or evidence_state in _BLOCKED_EVIDENCE or evidence_state == "unknown":
        return "unknown"
    if remaining_pct is not None and remaining_pct <= EXHAUSTED_PCT:
        return "exhausted"
    if value_exhausted:
        return "exhausted"
    if promo_w is not None:
        extra = promo_w.get("extra") or {}
        promo_rem = _num(promo_w.get("remaining_value"))
        if extra.get("expired") or (promo_rem is not None and promo_rem <= 0):
            return "exhausted"
        if next_days is not None and next_days <= EXPIRING_CREDIT_DAYS and (promo_rem is None or promo_rem > 0):
            return "expiring_credit"
    if remaining_pct is not None and remaining_pct <= 10.0:
        return "critical"
    if remaining_pct is not None and remaining_pct <= 25.0:
        return "caution"
    if cash_overflow_risk in ("medium", "high"):
        return "caution"
    if evidence_state == "suspect":
        return "caution"
    return "safe"


def _next_pricing_change(now_utc: datetime, off_peak: dict[str, Any], tz_name: str, is_peak: bool) -> tuple[str | None, str | None]:
    """Next local boundary at which this card's peak/off-peak state flips."""
    zone = get_zone(tz_name)
    local_now = now_utc.astimezone(zone)
    peak_windows = off_peak.get("peak_windows")
    use_peak_schedule = isinstance(peak_windows, list) and peak_windows
    peak_weekdays: set[int] | None = None
    if use_peak_schedule:
        raw_days = off_peak.get("peak_weekdays")
        if isinstance(raw_days, list) and raw_days:
            peak_weekdays = {int(d) for d in raw_days}

    def _boundary(day, minutes: int) -> datetime:
        if minutes >= 1440:
            return datetime.combine(day + timedelta(days=1), dtime(0, 0), tzinfo=zone)
        return datetime.combine(day, dtime(minutes // 60, minutes % 60), tzinfo=zone)

    boundaries: list[datetime] = []
    for offset in range(9):
        day = (local_now + timedelta(days=offset)).date()
        if use_peak_schedule:
            if peak_weekdays is not None and day.isoweekday() not in peak_weekdays:
                continue
            for win in peak_windows:
                if not isinstance(win, dict):
                    continue
                for key, default in (("start", "09:00"), ("end", "18:00")):
                    boundaries.append(_boundary(day, PricingEngine._parse_hhmm_minutes(win.get(key), default)))
        else:
            for key, default in (("start", "00:30"), ("end", "08:30")):
                boundaries.append(_boundary(day, PricingEngine._parse_hhmm_minutes(off_peak.get(key), default)))

    for b in sorted(boundaries):
        if b <= local_now:
            continue
        state_at_b = not PricingEngine._is_in_off_peak(b, off_peak)
        if state_at_b != is_peak:
            return format_utc(b), b.isoformat()
    return None, None


def _pricing_windows(config: dict[str, Any], now_utc: datetime) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    models = config.get("models") or {}
    if not isinstance(models, dict):
        return out
    for card_id in sorted(models.keys()):
        card = models[card_id]
        if not isinstance(card, dict):
            continue
        off_peak = card.get("off_peak")
        if not isinstance(off_peak, dict):
            continue
        tz_name = str(off_peak.get("tz") or "Asia/Shanghai")
        is_peak = not PricingEngine._is_in_off_peak(now_utc, off_peak)
        std_in = _num(card.get("input"))
        off_in = _num(off_peak.get("input"))
        multiplier = round(off_in / std_in, 4) if std_in and off_in is not None and std_in > 0 else None
        next_at, next_local = _next_pricing_change(now_utc, off_peak, tz_name, is_peak)
        out.append(
            {
                "rate_card_id": str(card_id),
                "timezone": tz_name,
                "is_peak": is_peak,
                "multiplier_or_discount": multiplier,
                "next_change_at": next_at,
                "next_change_local": next_local,
            }
        )
    return out


def _recommendation_score(p: dict[str, Any], off_peak_any: bool) -> tuple[float, float, str]:
    score = 0.0
    risk = p["risk_level"]
    pct = p.get("remaining_pct")
    if risk == "expiring_credit":
        score -= 100.0
    if p.get("is_subscription") and (pct is None or pct >= 20.0) and risk != "caution":
        score -= 50.0
    if p.get("confidence_tier") == "official":
        score -= 10.0
    if risk == "caution":
        score += 20.0
    if p.get("cash_overflow_risk") == "medium":
        score += 15.0
    elif p.get("cash_overflow_risk") == "high":
        score += 30.0
    if off_peak_any:
        score -= 5.0
    headroom = pct if pct is not None else 0.0
    return score, -headroom, str(p.get("account_id") or "")


def _reason_codes(p: dict[str, Any], off_peak_any: bool) -> list[str]:
    codes: list[str] = []
    risk = p["risk_level"]
    pct = p.get("remaining_pct")
    if risk == "expiring_credit":
        codes.append("expiring_credit_priority")
    if p.get("is_subscription") and (pct is None or pct >= 20.0) and risk != "caution":
        codes.append("fixed_subscription_headroom")
    if off_peak_any:
        codes.append("off_peak_active")
    if p.get("confidence_tier") == "official":
        codes.append("official_evidence")
    if pct is not None and pct >= 60.0:
        codes.append("ample_headroom")
    elif pct is not None and pct < 20.0:
        codes.append("limited_headroom")
    if p.get("cash_overflow_risk") in ("medium", "high"):
        codes.append("cash_overflow_risk")
    if p.get("evidence_state") == "suspect":
        codes.append("local_estimate_only")
    if risk == "caution":
        codes.append("caution")
    if not codes:
        codes.append("available_headroom")
    return codes


_TIER_ZH = {
    "official": "官方数据",
    "cli_calibrated": "日志/手动校准",
    "local_estimate": "本地估算",
    "unknown": "待核实",
}

_RISK_ZH = {
    "safe": "余量充裕",
    "expiring_credit": "赠金临期优先",
    "caution": "余量偏紧",
    "critical": "余量紧张",
    "exhausted": "已耗尽",
    "unknown": "待核实",
}


def _pool_summary(p: dict[str, Any]) -> str:
    name = p.get("display_name") or p.get("account_id")
    pct = p.get("remaining_pct")
    parts: list[str] = []
    if pct is not None:
        parts.append(f"剩余 {pct}%")
    rem = p.get("remaining_value")
    unit = p.get("unit")
    if rem is not None and unit:
        parts.append(f"余量 {rem} {unit}")
    rh = p.get("reset_in_hours")
    if rh is not None:
        parts.append(f"{rh:.1f} 小时后重置")
    if p.get("risk_level") == "expiring_credit" and p.get("next_expiry_days_remaining") is not None:
        parts.append(f"赠金 {p['next_expiry_days_remaining']} 天后到期，宜优先使用")
    head = "，".join(parts) if parts else "余量信息有限"
    tier_zh = _TIER_ZH.get(str(p.get("confidence_tier") or "unknown"), "本地估算")
    return f"{name}：{head}（数据来源：{tier_zh}）。"


def build_quota_advice(
    db,
    aggregator,
    *,
    task_kind: str = "general",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build the frozen schema-2.0 quota advice payload (pure read-only).

    ``task_kind`` is normalized but intentionally does not alter the generic
    ranking rules in v2.0; it is reserved for future OSS extensions.
    """
    _ = str(task_kind or "general").strip() or "general"  # reserved, task-agnostic in v2.0
    now = parse_iso_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    tz_name = str(getattr(db, "timezone_name", "Asia/Shanghai") or "Asia/Shanghai")
    today_str = now.astimezone(get_zone(tz_name)).strftime("%Y-%m-%d")

    accounts = aggregator.get_quotas_summary()
    config = getattr(getattr(db, "pricing", None), "config", {}) or {}

    pools: list[dict[str, Any]] = []
    for acct in accounts:
        raw_windows = acct.get("windows") or []
        windows = [_normalize_window(w, now) for w in raw_windows]
        raw_by_name = {str(w.get("window_name")): w for w in raw_windows}

        if windows:
            evidence_state = max(
                (w["evidence_state"] for w in windows),
                key=lambda s: _EVIDENCE_SEVERITY.get(s, 5),
            )
        else:
            evidence_state = "unknown"

        if not windows or evidence_state in _BLOCKED_EVIDENCE:
            confidence_tier = "unknown"
        else:
            usable = [w["confidence_tier"] for w in windows if w["confidence_tier"] != "unknown"]
            confidence_tier = max(usable, key=lambda t: _TIER_RANK.get(t, 0)) if usable else "unknown"

        binding = _pick_binding_window(windows)
        # Pool-level remaining_pct is strictly the tightest percent-window headroom (None otherwise).
        pct_windows = [
            w for w in windows if str(w.get("unit") or "").lower() == "percent" and w.get("remaining_pct") is not None
        ]
        remaining_pct = min(w["remaining_pct"] for w in pct_windows) if pct_windows else None
        remaining_value = binding.get("remaining_value") if binding else None
        unit = binding.get("unit") if binding else None
        resets_at = binding.get("resets_at") if binding else None
        reset_in_hours = binding.get("reset_in_hours") if binding else None
        valid_until = binding.get("valid_until") if binding else None

        valid_observed_windows = [
            w for w in windows
            if w.get("observed_at") is not None and w.get("observed_age_seconds") is not None
            and _parse_observed_utc(w["observed_at"]) is not None
        ]
        oldest_observed_at = (
            min(valid_observed_windows, key=lambda w: _parse_observed_utc(w["observed_at"]))["observed_at"]
            if valid_observed_windows
            else None
        )
        all_windows_observed = bool(windows) and all(
            w.get("observed_at") is not None and w.get("observed_age_seconds") is not None
            for w in windows
        )
        observed_age_seconds = (
            max(w["observed_age_seconds"] for w in windows) if all_windows_observed else None
        )
        observed_at = (
            binding.get("observed_at")
            if binding is not None and binding.get("observed_at") is not None and binding.get("observed_age_seconds") is not None
            else oldest_observed_at
        )

        promo_raw = raw_by_name.get("promo_credit")
        grant_expiries: list[dict[str, Any]] = []
        next_expires_at: str | None = None
        next_expiry_days: int | None = None
        if promo_raw is not None:
            grant_expiries, next_expires_at, next_expiry_days = _grant_expiries(promo_raw.get("extra") or {}, today_str)
            if next_expires_at and binding is not None and binding.get("window_name") == "promo_credit":
                valid_until = next_expires_at

        cash_overflow = _cash_overflow_risk(promo_raw, next_expiry_days)
        binding_unit = str(binding.get("unit") or "").lower() if binding else ""
        binding_rem = binding.get("remaining_value") if binding else None
        value_exhausted = binding_unit in ("usd", "cny", "aud", "credits") and binding_rem is not None and binding_rem <= 0
        risk_level = _pool_risk_level(
            confidence_tier=confidence_tier,
            evidence_state=evidence_state,
            remaining_pct=remaining_pct,
            value_exhausted=value_exhausted,
            promo_w=promo_raw,
            next_days=next_expiry_days,
            cash_overflow_risk=cash_overflow,
        )

        pools.append(
            {
                "account_id": acct.get("account_id"),
                "display_name": acct.get("display_name"),
                "platform": acct.get("platform"),
                "billing_mode": acct.get("billing_mode"),
                "is_subscription": bool(acct.get("is_subscription")),
                "linked_agents": acct.get("linked_agents") or [],
                "windows": windows,
                "confidence_tier": confidence_tier,
                "evidence_state": evidence_state,
                "remaining_pct": remaining_pct,
                "remaining_value": remaining_value,
                "unit": unit,
                "resets_at": resets_at,
                "reset_in_hours": reset_in_hours,
                "valid_until": valid_until,
                "grant_expiries": grant_expiries,
                "next_expires_at": next_expires_at,
                "next_expiry_days_remaining": next_expiry_days,
                "cash_overflow_risk": cash_overflow,
                "risk_level": risk_level,
                "observed_at": observed_at,
                "oldest_observed_at": oldest_observed_at,
                "observed_age_seconds": observed_age_seconds,
                "all_windows_observed": all_windows_observed,
            }
        )

    pricing_windows = _pricing_windows(config, now)
    off_peak_any = any(not pw["is_peak"] for pw in pricing_windows)

    positive = [
        p
        for p in pools
        if p["risk_level"] in _POSITIVE_RISKS
        and p["confidence_tier"] != "unknown"
        and p["evidence_state"] not in _BLOCKED_EVIDENCE
    ]
    positive.sort(key=lambda p: _recommendation_score(p, off_peak_any))
    positive_ids = {p["account_id"] for p in positive}
    blocked = [p for p in pools if p["account_id"] not in positive_ids]
    blocked.sort(key=lambda p: str(p.get("account_id") or ""))

    recommendations: list[dict[str, Any]] = []
    for rank, p in enumerate(positive, start=1):
        recommendations.append(
            {
                "account_id": p["account_id"],
                "rank": rank,
                "risk_level": p["risk_level"],
                "confidence_tier": p["confidence_tier"],
                "reason_codes": _reason_codes(p, off_peak_any),
                "summary": _pool_summary(p),
            }
        )
    for offset, p in enumerate(blocked):
        codes: list[str] = []
        if p["risk_level"] == "exhausted":
            codes.append("exhausted")
        if p["confidence_tier"] == "unknown" or p["evidence_state"] in _BLOCKED_EVIDENCE or p["risk_level"] == "unknown":
            codes.append("untrusted_evidence")
        if p["risk_level"] == "critical":
            codes.append("critical_headroom")
        if not codes:
            codes.append("not_recommended")
        if p["risk_level"] == "critical":
            blocked_summary = f"{p.get('display_name') or p.get('account_id')}：余量紧张（低于 10%），暂不推荐。"
        else:
            blocked_summary = f"{p.get('display_name') or p.get('account_id')}：证据不足或额度已耗尽，暂不推荐。"
        recommendations.append(
            {
                "account_id": p["account_id"],
                "rank": len(positive) + offset + 1,
                "risk_level": p["risk_level"],
                "confidence_tier": p["confidence_tier"],
                "reason_codes": codes,
                "summary": blocked_summary,
            }
        )

    # 3-5 line generic Chinese summary (no personal strategy vocabulary).
    expiring = [p for p in pools if p["risk_level"] == "expiring_credit"]
    overflow = [p for p in pools if p["cash_overflow_risk"] in ("medium", "high")]
    n_off = sum(1 for pw in pricing_windows if not pw["is_peak"])
    lines = [
        f"配额建议（{len(pools)} 个活跃账户 · 时区 {tz_name}）：",
        (
            f"- 首选 {positive[0]['display_name'] or positive[0]['account_id']}（{_RISK_ZH.get(str(positive[0]['risk_level']), str(positive[0]['risk_level']))}，数据来源：{_TIER_ZH.get(str(positive[0]['confidence_tier']), str(positive[0]['confidence_tier']))}）。"
            if positive
            else "- 当前暂无可正面推荐的额度池。"
        ),
        (
            f"- 赠金临期：{expiring[0]['display_name'] or expiring[0]['account_id']} 下一笔有效赠金 {expiring[0]['next_expiry_days_remaining']} 天后到期，宜优先使用。"
            if expiring
            else f"- 峰谷：{len(pricing_windows)} 张配置峰谷的费率卡中 {n_off} 张当前处于低谷。"
        ),
    ]
    if blocked:
        lines.append(f"- {len(blocked)} 个池因证据不足、已过期、已耗尽或余量紧张，未列入正面推荐。")
    if overflow:
        lines.append(f"- 现金溢出风险：{overflow[0]['display_name'] or overflow[0]['account_id']} 等 {len(overflow)} 个账户需关注赠金耗尽后的现金支出。")
    summary_text = "\n".join(lines[:5])

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": format_utc(now),
        "timezone": tz_name,
        "pools": pools,
        "pricing_windows": pricing_windows,
        "recommendations": recommendations,
        "summary_text": summary_text,
    }
