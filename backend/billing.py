"""Shared single-source-of-truth billing kernel (integer micro-USD + largest-remainder conservation).

Consumed identically by UsageAggregator and WorkLedger so promo-credit FEFO/FIFO replay,
multi-currency daily subscription amortization, and exact-conservation monthly splits never drift.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from typing import Any, Iterable

MICRO_USD_SCALE = 1_000_000


def usd_to_micro(val: float | int | None) -> int:
    """Convert USD float to integer micro-USD (1 USD = 1_000_000 micro_usd)."""
    if val is None:
        return 0
    return int(round(float(val) * MICRO_USD_SCALE))


def micro_to_usd(micro: int) -> float:
    return round(micro / MICRO_USD_SCALE, 6)


def currency_to_usd(amount: float, currency: str | None, fx_cny: float = 7.25, fx_aud: float = 1.54) -> float:
    cur = str(currency or "USD").upper()
    if cur == "CNY":
        return float(amount) / float(fx_cny or 7.25)
    if cur == "AUD":
        return float(amount) / float(fx_aud or 1.54)
    return float(amount)


@lru_cache(maxsize=2048)
def parse_ymd(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        try:
            return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


def allocate_largest_remainder(total_micro: int, weighted_keys: list[tuple[str, int]]) -> dict[str, int]:
    """Deterministically allocate integer micro-USD across keys with exact zero remainder error.

    - Positive weights receive floor share + 1 micro-USD in descending fractional-remainder order,
      breaking ties deterministically by ascending key.
    - Guarantees sum(result.values()) == total_micro whenever total_weight > 0.
    """
    if not weighted_keys or total_micro == 0:
        return {k: 0 for k, _ in weighted_keys}

    positive = [(str(k), max(0, int(w))) for k, w in weighted_keys]
    total_w = sum(w for _, w in positive)
    if total_w <= 0:
        return {k: 0 for k, _ in positive}

    sign = 1 if total_micro >= 0 else -1
    abs_total = abs(int(total_micro))

    floors: dict[str, int] = {}
    remainders: list[tuple[int, str]] = []
    allocated = 0
    for k, w in positive:
        num = abs_total * w
        q, r = divmod(num, total_w)
        floors[k] = q
        allocated += q
        remainders.append((r, k))

    leftover = abs_total - allocated
    if leftover > 0:
        remainders.sort(key=lambda item: (-item[0], item[1]))
        for i in range(leftover):
            floors[remainders[i][1]] += 1

    return {k: sign * floors[k] for k, _ in positive}


def daily_subscription_fixed_micro(
    cfg_extra: dict[str, Any],
    day_d: date,
    today_d: date,
    *,
    fx_cny: float = 7.25,
    fx_aud: float = 1.54,
    earliest_event_d: date | None = None,
) -> int:
    """Exact integer micro-USD fixed subscription amortization for one calendar day.

    For exact-period ``total_net`` billing periods, converts the period net total to integer
    micro-USD once and distributes across ``[ps, pe]`` with deterministic largest-remainder
    so summing every day in the period equals the exact period total with 0 micro-USD drift.
    """
    if cfg_extra.get("fee_configured") is False:
        return 0
    periods = cfg_extra.get("billing_periods")
    fee_cur = str(cfg_extra.get("fee_currency") or "USD").upper()
    if isinstance(periods, list) and periods:
        total_micro = 0
        for p in periods:
            if not isinstance(p, dict):
                continue
            ps = parse_ymd(p.get("start"))
            pe = parse_ymd(p.get("end")) or today_d
            if not ps or day_d < ps or day_d > pe:
                continue
            p_cur = str(p.get("currency") or fee_cur).upper()
            if p.get("total_net") is not None:
                p_days = max(1, (pe - ps).days + 1)
                period_micro = usd_to_micro(currency_to_usd(float(p["total_net"]), p_cur, fx_cny, fx_aud))
                base, rem = divmod(period_micro, p_days)
                day_idx = (day_d - ps).days
                total_micro += base + (1 if day_idx < rem else 0)
            elif p.get("monthly_fee") is not None:
                total_micro += usd_to_micro(currency_to_usd(float(p["monthly_fee"]) / 30.0, p_cur, fx_cny, fx_aud))
        return total_micro

    monthly_fee = float(cfg_extra.get("monthly_fee") or 0.0)
    if monthly_fee <= 0:
        return 0
    eff_start = parse_ymd(cfg_extra.get("active_from")) or earliest_event_d
    eff_end = parse_ymd(cfg_extra.get("active_to")) or today_d
    if not eff_start or day_d < eff_start or day_d > eff_end:
        return 0
    return usd_to_micro(currency_to_usd(monthly_fee / 30.0, fee_cur, fx_cny, fx_aud))


def daily_subscription_fixed_usd(
    cfg_extra: dict[str, Any],
    day_d: date,
    today_d: date,
    *,
    fx_cny: float = 7.25,
    fx_aud: float = 1.54,
    earliest_event_d: date | None = None,
) -> float:
    """Exact USD fixed subscription amortization for one calendar day (aligned with micro-USD kernel)."""
    return micro_to_usd(
        daily_subscription_fixed_micro(
            cfg_extra,
            day_d,
            today_d,
            fx_cny=fx_cny,
            fx_aud=fx_aud,
            earliest_event_d=earliest_event_d,
        )
    )


def compute_config_hashes(
    accounts_cfg: list[dict[str, Any]],
    pricing_sha256: str,
    timezone_name: str,
) -> dict[str, str]:
    """Compute deterministic hashes for routing, billing, and pricing configuration."""
    routing_projection = []
    billing_projection = []
    for a in accounts_cfg:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("account_id") or "").strip()
        if not aid:
            continue
        routing_projection.append(
            {
                "account_id": aid,
                "platform": str(a.get("platform") or "").lower(),
                "plan_type": str(a.get("plan_type") or "").lower(),
                "billing_mode": str(a.get("billing_mode") or "").lower(),
                "linked_agents": sorted(str(x).lower() for x in (a.get("linked_agents") or []) if str(x).strip()),
                "routing": a.get("routing") or {},
                "quota_source": str(a.get("quota_source") or "").lower(),
            }
        )
        billing_projection.append(
            {
                "account_id": aid,
                "plan_type": str(a.get("plan_type") or "").lower(),
                "billing_mode": str(a.get("billing_mode") or "").lower(),
                "currency": str(a.get("currency") or "USD").upper(),
                "monthly_fee": a.get("monthly_fee"),
                "fee_currency": a.get("fee_currency"),
                "fee_configured": a.get("fee_configured"),
                "active_from": a.get("active_from"),
                "active_to": a.get("active_to"),
                "billing_periods": a.get("billing_periods") or [],
                "credit_grants": a.get("credit_grants") or [],
            }
        )
    routing_projection.sort(key=lambda x: x["account_id"])
    billing_projection.sort(key=lambda x: x["account_id"])
    r_hash = hashlib.sha256(json.dumps(routing_projection, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    b_hash = hashlib.sha256(
        json.dumps({"accounts": billing_projection, "timezone": timezone_name}, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {
        "routing_hash": r_hash,
        "billing_hash": b_hash,
        "pricing_hash": str(pricing_sha256 or ""),
        "timezone": str(timezone_name or "Asia/Shanghai"),
    }


@dataclass(frozen=True)
class GrantAllocation:
    event_id: str
    account_id: str
    grant_id: str
    source_subscription: str
    local_date: str
    covered_micro: int


def replay_promo_credit_ledger(
    accounts_rows: Iterable[dict[str, Any]],
    credit_events: Iterable[dict[str, Any]],
    today_str: str,
) -> dict[str, Any]:
    """Deterministic FEFO/FIFO promo-credit replay in integer micro-USD (exact conservation).

    Grant priority: (end ASC, start ASC, grant_id ASC).
    Event order: caller must provide events ordered by (occurred_at ASC, event_id ASC).
    Returns both integer micro-USD structures (for WorkLedger 0-error conservation) and
    backward-compatible float summaries (for UsageAggregator).
    """
    today_d = parse_ymd(today_str) or date.today()
    acct_grants: dict[str, list[dict[str, Any]]] = {}
    acct_meta: dict[str, dict[str, Any]] = {}

    for acct in accounts_rows:
        aid = str(acct["account_id"])
        raw_cfg = acct.get("config_json")
        if isinstance(raw_cfg, str):
            try:
                cfg = json.loads(raw_cfg or "{}")
            except Exception:
                cfg = {}
        elif isinstance(raw_cfg, dict):
            cfg = raw_cfg
        else:
            cfg = {}
        raw_grants = cfg.get("credit_grants")
        if not (isinstance(raw_grants, list) and raw_grants):
            continue
        grants: list[dict[str, Any]] = []
        for idx, g in enumerate(raw_grants):
            if not isinstance(g, dict):
                continue
            amt_micro = usd_to_micro(g.get("amount_usd"))
            if amt_micro <= 0:
                continue
            grants.append(
                {
                    "grant_id": str(g.get("grant_id") or f"{aid}-grant-{idx + 1}"),
                    "label": str(g.get("label") or f"Credit #{idx + 1}"),
                    "amount_micro": amt_micro,
                    "used_micro": 0,
                    "remaining_micro": amt_micro,
                    "start": str(g.get("start") or "2000-01-01"),
                    "end": str(g.get("end") or "2099-12-31"),
                    "source_subscription": str(g.get("source_subscription") or ""),
                }
            )
        if grants:
            grants.sort(key=lambda x: (x["end"], x["start"], x["grant_id"]))
            acct_grants[aid] = grants
            acct_meta[aid] = {
                "display_name": str(acct.get("display_name") or aid),
                "platform": str(acct.get("platform") or ""),
            }

    event_split: dict[str, tuple[float, float, str]] = {}
    event_split_micro: dict[str, tuple[int, int]] = {}
    grant_allocations: list[GrantAllocation] = []
    event_grant_allocations: dict[str, list[GrantAllocation]] = defaultdict(list)

    credit_by_day_ag_micro: dict[tuple[str, str], int] = defaultdict(int)
    credit_tok_by_day_ag: dict[tuple[str, str], int] = defaultdict(int)
    credit_req_by_day_ag: dict[tuple[str, str], int] = defaultdict(int)
    credit_full_req_by_day_ag: dict[tuple[str, str], int] = defaultdict(int)
    credit_by_date_hour_ag_micro: dict[tuple[str, int, str], int] = defaultdict(int)
    credit_by_sub_day_micro: dict[tuple[str, str], int] = defaultdict(int)
    credit_by_sub_day_ag_micro: dict[tuple[str, str, str], int] = defaultdict(int)
    credit_by_acct_day_micro: dict[tuple[str, str], int] = defaultdict(int)
    credit_by_task_day_micro: dict[tuple[str, str], int] = defaultdict(int)
    overflow_by_acct_micro: dict[str, int] = defaultdict(int)
    active_days_by_acct: dict[str, set[str]] = defaultdict(set)

    for r in credit_events:
        aid = str(r["account_id"])
        if aid not in acct_grants:
            continue
        eid = str(r["event_id"])
        ld = str(r.get("local_date") or "")
        lh = int(r.get("local_hour") or 0)
        ag_raw = str(r.get("agent_id") or "")
        ag = "kimi" if ag_raw in ("kimi-work", "kimi-code") else ag_raw
        tid = str(r.get("task_id") or "")
        cost_micro = max(0, usd_to_micro(r.get("cost_usd")))
        tok = int(r.get("total_tokens") or 0)

        rem_to_cover = cost_micro
        covered_micro = 0
        primary_sub = ""

        if cost_micro > 0:
            active_days_by_acct[aid].add(ld)
            for g in acct_grants[aid]:
                if rem_to_cover <= 0:
                    break
                if g["start"] <= ld <= g["end"] and g["remaining_micro"] > 0:
                    take = min(rem_to_cover, g["remaining_micro"])
                    g["remaining_micro"] -= take
                    g["used_micro"] += take
                    rem_to_cover -= take
                    covered_micro += take
                    src_sub = g["source_subscription"]
                    alloc = GrantAllocation(
                        event_id=eid,
                        account_id=aid,
                        grant_id=g["grant_id"],
                        source_subscription=src_sub,
                        local_date=ld,
                        covered_micro=take,
                    )
                    grant_allocations.append(alloc)
                    event_grant_allocations[eid].append(alloc)
                    if src_sub:
                        credit_by_sub_day_micro[(src_sub, ld)] += take
                        credit_by_sub_day_ag_micro[(src_sub, ld, ag)] += take
                        if not primary_sub:
                            primary_sub = src_sub

        cash_micro = max(0, cost_micro - covered_micro)
        event_split_micro[eid] = (covered_micro, cash_micro)
        event_split[eid] = (covered_micro / MICRO_USD_SCALE, cash_micro / MICRO_USD_SCALE, primary_sub)

        if covered_micro > 0:
            ratio = min(1.0, covered_micro / cost_micro) if cost_micro > 0 else 0.0
            credit_by_day_ag_micro[(ld, ag)] += covered_micro
            credit_tok_by_day_ag[(ld, ag)] += int(round(tok * ratio))
            credit_req_by_day_ag[(ld, ag)] += 1
            if cash_micro == 0:
                credit_full_req_by_day_ag[(ld, ag)] += 1
            credit_by_date_hour_ag_micro[(ld, lh, ag)] += covered_micro
            credit_by_acct_day_micro[(aid, ld)] += covered_micro
            credit_by_task_day_micro[(tid, ld)] += covered_micro
        if cash_micro > 0:
            overflow_by_acct_micro[aid] += cash_micro

    pools: list[dict[str, Any]] = []
    pools_by_account: dict[str, dict[str, Any]] = {}
    for aid, grants in acct_grants.items():
        total_granted_m = sum(g["amount_micro"] for g in grants)
        total_used_m = sum(g["used_micro"] for g in grants)
        active_rem_m = sum(g["remaining_micro"] for g in grants if g["start"] <= today_str <= g["end"])
        earliest_start = min(g["start"] for g in grants)
        latest_end = max(g["end"] for g in grants)
        active_grants = [g for g in grants if g["start"] <= today_str <= g["end"] and g["remaining_micro"] > 0]
        next_expiring_end = min((g["end"] for g in active_grants), default=latest_end)
        src_subs = sorted({g["source_subscription"] for g in grants if g["source_subscription"]})
        d_start = parse_ymd(earliest_start) or today_d
        d_end = parse_ymd(latest_end) or today_d
        d_next = parse_ymd(next_expiring_end) or d_end
        elapsed_days = max(1, (min(today_d, d_end) - d_start).days + 1)
        days_remaining = max(0, (d_end - today_d).days)
        next_expiry_days = max(0, (d_next - today_d).days)
        act_days = len(active_days_by_acct.get(aid, set()))

        total_granted = total_granted_m / MICRO_USD_SCALE
        total_used = total_used_m / MICRO_USD_SCALE
        active_remaining = active_rem_m / MICRO_USD_SCALE
        daily_burn_cal = total_used / elapsed_days if elapsed_days > 0 else 0.0
        daily_burn_act = total_used / act_days if act_days > 0 else 0.0
        proj_add = daily_burn_cal * days_remaining
        proj_overflow = max(0.0, proj_add - active_remaining)
        proj_unused = max(0.0, active_remaining - proj_add)

        pool_obj = {
            "account_id": aid,
            "display_name": acct_meta[aid]["display_name"],
            "source_subscription": src_subs[0] if src_subs else None,
            "total_granted_usd": round(total_granted, 4),
            "used_usd": round(total_used, 4),
            "remaining_usd": round(active_remaining, 4),
            "used_percent": round(min(100.0, (total_used / total_granted) * 100.0), 1) if total_granted > 0 else 0.0,
            "overflow_cash_usd": round(overflow_by_acct_micro.get(aid, 0) / MICRO_USD_SCALE, 4),
            "earliest_start": earliest_start,
            "expires_at": latest_end,
            "next_expires_at": next_expiring_end,
            "next_expiry_days_remaining": next_expiry_days,
            "elapsed_days": elapsed_days,
            "active_days": act_days,
            "days_remaining": days_remaining,
            "daily_burn_calendar_usd": round(daily_burn_cal, 4),
            "daily_burn_active_usd": round(daily_burn_act, 4),
            "projected_additional_before_expiry_usd": round(proj_add, 4),
            "projected_overflow_before_expiry_usd": round(proj_overflow, 4),
            "projected_unused_at_expiry_usd": round(proj_unused, 4),
            "post_expiry_monthly_est_usd": round(daily_burn_cal * 30.0, 4),
            "grants": [
                {
                    "grant_id": g["grant_id"],
                    "label": g["label"],
                    "amount_usd": round(g["amount_micro"] / MICRO_USD_SCALE, 4),
                    "used_usd": round(g["used_micro"] / MICRO_USD_SCALE, 4),
                    "remaining_usd": round(g["remaining_micro"] / MICRO_USD_SCALE, 4),
                    "amount_micro": g["amount_micro"],
                    "used_micro": g["used_micro"],
                    "remaining_micro": g["remaining_micro"],
                    "start": g["start"],
                    "end": g["end"],
                    "source_subscription": g["source_subscription"] or None,
                    "expired": g["end"] < today_str,
                }
                for g in grants
            ],
        }
        pools.append(pool_obj)
        pools_by_account[aid] = pool_obj

    return {
        "event_split": event_split,
        "event_split_micro": event_split_micro,
        "grant_allocations": grant_allocations,
        "event_grant_allocations": dict(event_grant_allocations),
        "credit_acct_ids": set(acct_grants.keys()),
        "credit_by_day_ag": defaultdict(float, {k: v / MICRO_USD_SCALE for k, v in credit_by_day_ag_micro.items()}),
        "credit_tok_by_day_ag": credit_tok_by_day_ag,
        "credit_req_by_day_ag": credit_req_by_day_ag,
        "credit_full_req_by_day_ag": credit_full_req_by_day_ag,
        "credit_by_date_hour_ag": defaultdict(float, {k: v / MICRO_USD_SCALE for k, v in credit_by_date_hour_ag_micro.items()}),
        "credit_by_sub_day": defaultdict(float, {k: v / MICRO_USD_SCALE for k, v in credit_by_sub_day_micro.items()}),
        "credit_by_sub_day_ag": defaultdict(float, {k: v / MICRO_USD_SCALE for k, v in credit_by_sub_day_ag_micro.items()}),
        "credit_by_acct_day": defaultdict(float, {k: v / MICRO_USD_SCALE for k, v in credit_by_acct_day_micro.items()}),
        "credit_by_task_day": defaultdict(float, {k: v / MICRO_USD_SCALE for k, v in credit_by_task_day_micro.items()}),
        "pools": pools,
        "pools_by_account": pools_by_account,
    }
