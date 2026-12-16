"""Independent quota evidence adjudication & reset-priority arbitration engine.

Pure functions, zero database coupling (reusable by ``db.py`` / ``quotas.py`` /
``aggregator.py``). Frozen contract AUH-V200-W1B:

* Strict ISO-UTC parsing: invalid timestamps return ``None`` and are marked
  invalid; the quota path NEVER silently falls back to the current time.
* Four confidence tiers. Local grant replay (``exact_credit_pool``) is a
  ``local_estimate`` and must never impersonate an official measurement.
* Reset-priority evidence evaluation: true fixed-window resets pass
  ``87% -> 0%`` with zero false kills, clock-skew boundaries hold as
  ``pending_reset``, rolling windows release naturally, abnormal same-cycle
  drops become ``suspect``, cross-source conflicts arbitrate by trust,
  late observations never overwrite, and expired stable values fall back to
  ``unknown`` instead of displaying stale quota as valid.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

__all__ = [
    "parse_strict_iso_utc",
    "classify_confidence_tier",
    "evaluate_quota_snapshot",
]

# Explicit numeric UTC offset at the end (+08:00 / -0500); 'Z' handled separately.
_OFFSET_RE = re.compile(r"[+-]\d{2}:?\d{2}$")

# Cross-source trust order: exact_api > embedded_log > cli_calibrated > budget_estimate > local_estimate.
# exact_credit_pool is a LOCAL grant replay, ranked with local_estimate (never official).
_SOURCE_TRUST: dict[str, int] = {
    "exact_api": 5,
    "embedded_log": 4,
    "cli_calibrated": 3,
    "budget_estimate": 2,
    "local_estimate": 1,
    "exact_credit_pool": 1,
}

_PCT_UPPER = 100.5          # percent upper bound (tolerates upstream rounding)
_REM_LOWER = -0.5           # remaining lower bound (tolerates upstream rounding)
_SUSPECT_DROP_PP = 15.0     # same-cycle sudden-drop threshold (percentage points)
_SUSPECT_WINDOW_S = 300.0   # sudden-drop comparison window (5 minutes)
_PEER_CONFLICT_PP = 25.0    # cross-source conflict threshold (percentage points)
_PEER_WINDOW_S = 600.0      # cross-source comparability window (10 minutes)
_RESET_SKEW_S = 180.0       # reset-boundary clock-skew window
_RESET_ADVANCE_S = 60.0     # minimal resets_at advance proving a new cycle


def parse_strict_iso_utc(raw: str | None) -> datetime | None:
    """Parse a strict ISO-8601 timestamp with explicit UTC designator or offset.

    Returns an aware UTC datetime, or ``None`` for anything invalid (empty,
    garbage, naive without timezone, date-only, epoch numbers). NEVER falls
    back to ``datetime.now()``: an invalid quota timestamp must stay invalid.
    """
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    elif not _OFFSET_RE.search(s):
        # No explicit timezone designator -> not a strict ISO UTC instant.
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def classify_confidence_tier(
    source_kind: str,
    evidence_state: str,
    *,
    is_expired: bool = False,
) -> tuple[str, str]:
    """Map (source_kind, evidence_state) to a four-tier confidence (tier, label).

    Expired or contradicted/unstable/unknown evidence is always ``unknown``.
    ``exact_credit_pool`` (local grant replay) maps to ``local_estimate``.
    """
    if is_expired or evidence_state in ("contradicted", "unstable", "unknown"):
        return ("unknown", "未知/待核")
    sk = (source_kind or "").strip().lower()
    if sk == "exact_api":
        return ("official", "官方实测")
    if sk in ("embedded_log", "cli_calibrated"):
        return ("cli_calibrated", "日志/校准")
    if sk in ("exact_credit_pool", "budget_estimate", "local_estimate"):
        return ("local_estimate", "本地估算")
    return ("unknown", "未知/待核")


def _num(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _dt(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc) if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return parse_strict_iso_utc(v)


def _is_rolling(window_name: str) -> bool:
    return "rolling" in (window_name or "").lower()


def _trust(source_kind: str) -> int:
    return _SOURCE_TRUST.get((source_kind or "").strip().lower(), 0)


def _expired_fallback(verdict: dict, prev_reset: datetime | None, now: datetime, source_kind: str) -> dict:
    """Rule 8: expired previous stable value + bad new evidence -> publish unknown."""
    if (
        verdict["evidence_state"] in ("contradicted", "unstable")
        and prev_reset is not None
        and prev_reset < now
    ):
        tier, _label = classify_confidence_tier(source_kind, "unknown")
        return {
            "evidence_state": "unknown",
            "evidence_reason": verdict["evidence_reason"] + "; previous stable value expired -> publish unknown",
            "should_publish": True,
            "preserve_previous_value": False,
            "confidence_tier": tier,
        }
    return verdict


def _arbitrate_peers(
    new_snap: dict,
    used: float | None,
    new_obs: datetime,
    new_reset: datetime | None,
    peer_sources: list[dict],
    unit: str,
    limit: float | None,
    window_name: str,
) -> tuple[str, str, bool] | None:
    """Rule 7: cross-source comparable conflict arbitration by trust order.

    Comparable = same unit, same limit, same reset cycle, observation gap <= 10min.
    A >25pp gap lets higher trust override lower trust; a lower-trust newcomer
    conflicting with higher-trust evidence is ``contradicted``.
    """
    if used is None or not peer_sources:
        return None
    src = str(new_snap.get("source_kind") or "").strip().lower()
    new_trust = _trust(src)
    best: tuple[int, float, str] | None = None
    for peer in peer_sources:
        if not isinstance(peer, dict):
            continue
        p_src = str(peer.get("source_kind") or "").strip().lower()
        if not p_src or p_src == src:
            continue  # same-source history is handled by prev_same_source rules
        if str(peer.get("unit") or "percent").lower() != unit:
            continue
        p_win = str(peer.get("window_name") or "")
        if window_name and p_win and p_win != window_name:
            continue
        p_limit = _num(peer.get("limit_value"))
        if (limit is None) != (p_limit is None):
            continue
        if limit is not None and p_limit is not None and abs(limit - p_limit) > 1e-9:
            continue
        p_reset = _dt(peer.get("resets_at"))
        if (new_reset is None) != (p_reset is None):
            continue
        if new_reset is not None and p_reset is not None and new_reset != p_reset:
            continue
        p_obs = _dt(peer.get("observed_at"))
        if p_obs is None or abs((new_obs - p_obs).total_seconds()) > _PEER_WINDOW_S:
            continue
        p_used = _num(peer.get("used_value"))
        if p_used is None:
            continue
        diff = abs(used - p_used)
        if diff <= _PEER_CONFLICT_PP:
            continue
        p_trust = _trust(p_src)
        if best is None or p_trust > best[0]:
            best = (p_trust, diff, p_src)
    if best is None:
        return None
    p_trust, diff, p_src = best
    if new_trust > p_trust:
        return ("stable", f"higher-trust {src} overrides conflicting {p_src} (gap {diff:.1f}pp)", True)
    return ("contradicted", f"lower-trust {src} conflicts with {p_src} (gap {diff:.1f}pp > 25pp)", False)


def evaluate_quota_snapshot(
    new_snap: dict,
    prev_same_source: dict | None,
    peer_sources: list[dict],
    *,
    now_utc: datetime | None = None,
) -> dict:
    """Adjudicate a new quota snapshot against same-source history and peers.

    Returns ``{evidence_state, evidence_reason, should_publish,
    preserve_previous_value, confidence_tier}``.

    Decision order (reset priority over drop heuristics):
      0. invalid observed_at / incoming unstable reader evidence
      1. raw boundary validation (no pre-clamping whitewash)
      2. stale out-of-order observation
      3. true fixed-window reset (passes 87% -> 0%)
      4. reset-boundary clock-skew pending_reset
      5. rolling windows release naturally (exempt from rule 6)
      6. same fixed-cycle abnormal sudden drop -> suspect
      7. cross-source trust arbitration
      8. expired previous stable value + bad evidence -> unknown
    """
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    src = str(new_snap.get("source_kind") or "").strip().lower()
    win = str(new_snap.get("window_name") or "")
    unit = str(new_snap.get("unit") or "percent").lower()
    rolling = _is_rolling(win)

    used = _num(new_snap.get("used_value"))
    rem = _num(new_snap.get("remaining_value"))
    limit = _num(new_snap.get("limit_value"))
    new_obs = _dt(new_snap.get("observed_at"))
    new_reset = _dt(new_snap.get("resets_at"))

    prev = prev_same_source if isinstance(prev_same_source, dict) else None
    prev_used = _num(prev.get("used_value")) if prev else None
    prev_obs = _dt(prev.get("observed_at")) if prev else None
    prev_reset = _dt(prev.get("resets_at")) if prev else None
    prev_src = str(prev.get("source_kind") or "").strip().lower() if prev else ""

    def verdict(state: str, reason: str, publish: bool, preserve: bool, *, expired: bool = False) -> dict:
        tier, _label = classify_confidence_tier(src, state, is_expired=expired)
        return {
            "evidence_state": state,
            "evidence_reason": reason,
            "should_publish": publish,
            "preserve_previous_value": preserve,
            "confidence_tier": tier,
        }

    # Rule 0a: reader already reported unstable/corrupted evidence for this snapshot.
    incoming_state = str(new_snap.get("evidence_state") or "").strip().lower()
    if incoming_state in ("unstable", "corrupted"):
        if prev_reset is not None and prev_reset < now:
            return verdict("unknown", f"reader evidence {incoming_state} and previous stable value expired", True, False)
        return verdict("unstable", f"reader evidence_state={incoming_state}", False, prev is not None)

    # Rule 0b: an observation without a valid strict-UTC timestamp cannot be ordered.
    if new_obs is None:
        return verdict("unknown", "observed_at missing or invalid (strict ISO-UTC required)", False, prev is not None)

    # Rule 1: boundary validation on RAW percentage values (never pre-clamped).
    if unit == "percent":
        if used is not None and (used < 0.0 or used > _PCT_UPPER):
            return _expired_fallback(
                verdict("contradicted", f"used_value {used} outside [0, 100.5]", False, prev is not None),
                prev_reset, now, src,
            )
        if rem is not None and (rem < _REM_LOWER or rem > _PCT_UPPER):
            return _expired_fallback(
                verdict("contradicted", f"remaining_value {rem} outside [-0.5, 100.5]", False, prev is not None),
                prev_reset, now, src,
            )
        if used is not None and rem is not None and limit is not None:
            if abs((used + rem) - limit) > max(5.0, limit * 0.05):
                return _expired_fallback(
                    verdict(
                        "contradicted",
                        f"used+remaining {used + rem} inconsistent with limit {limit}",
                        False,
                        prev is not None,
                    ),
                    prev_reset, now, src,
                )

    # Rule 2: late / out-of-order observation is kept for audit, never overwrites.
    if prev is not None and prev_obs is not None and new_obs < prev_obs:
        return verdict("stale_out_of_order", "new observation older than previous same-source snapshot", False, True)

    # Rule 3: true fixed-window reset exempts same-source drop heuristics (Rules 4 & 6),
    # but STILL proceeds to Rule 7 cross-source arbitration for the new cycle.
    reset_confirmed = (
        not rolling
        and prev is not None
        and prev_reset is not None
        and new_reset is not None
        and new_reset > prev_reset
        and (now >= prev_reset or new_reset > prev_reset + timedelta(seconds=_RESET_ADVANCE_S))
    )

    drop = (prev_used - used) if (prev_used is not None and used is not None) else None

    if not reset_confirmed:
        # Rule 4: reset-boundary clock skew -> hold previous value pending next observation.
        if (
            not rolling
            and prev is not None
            and prev_reset is not None
            and abs((now - prev_reset).total_seconds()) <= _RESET_SKEW_S
            and drop is not None
            and drop > _SUSPECT_DROP_PP
            and (new_reset is None or new_reset <= prev_reset)
        ):
            return verdict("pending_reset", "drop near reset boundary but resets_at not advanced (clock-skew window)", False, True)

        # Rule 6: same fixed cycle + same source + non-calibrated sudden drop -> suspect.
        # Rule 5: rolling windows (5h_rolling / rolling) release naturally and are exempt.
        if (
            not rolling
            and prev is not None
            and drop is not None
            and drop > _SUSPECT_DROP_PP
            and prev_src == src
            and src != "cli_calibrated"
            and prev_obs is not None
            and 0.0 <= (new_obs - prev_obs).total_seconds() <= _SUSPECT_WINDOW_S
        ):
            same_cycle = (
                (new_reset is not None and prev_reset is not None and new_reset == prev_reset)
                or (new_reset is None and prev_reset is None)
            )
            not_due = prev_reset is None or now < prev_reset
            if same_cycle and not_due:
                return verdict(
                    "suspect",
                    f"used_value dropped {drop:.1f}pp within 5min in the same fixed cycle",
                    False,
                    True,
                )

    # Rule 7: cross-source comparable conflict arbitration (applies even across a reset into a new cycle).
    peer_result = _arbitrate_peers(new_snap, used, new_obs, new_reset, peer_sources, unit, limit, win)
    if peer_result is not None:
        state, reason, publish = peer_result
        return verdict(state, reason, publish, state == "contradicted")

    # An observation whose own window already expired cannot be published as valid.
    if new_reset is not None and new_reset < now:
        return verdict("unknown", "snapshot window already expired at evaluation time", False, prev is not None, expired=True)

    if reset_confirmed:
        return verdict("stable", "fixed-window reset confirmed: resets_at advanced into a new cycle", True, False)

    return verdict("stable", "consistent observation", True, False)
