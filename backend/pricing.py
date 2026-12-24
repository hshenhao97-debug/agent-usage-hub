"""Pricing engine: model canonicalization, historical effective periods, off-peak rates, and prompt-cache savings."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from .config import ensure_runtime_files, format_utc, get_zone, merge_pricing_defaults_in_memory, parse_iso_utc

EFFORT_SUFFIX_RE = re.compile(r"-(?:tiered-)?(xhigh|high|medium|low|max)$", re.I)
VALID_CURRENCIES = {"USD", "CNY", "AUD"}
_NEG_INF = datetime(1, 1, 1, tzinfo=timezone.utc)
_POS_INF = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


def _parse_optional_utc(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    return parse_iso_utc(value)


def validate_pricing_models(models: dict[str, Any]) -> list[str]:
    """Validate rate cards and effective_periods for non-negative rates and non-overlapping UTC windows."""
    errors: list[str] = []
    if not isinstance(models, dict):
        return ["models must be a mapping"]

    for model_key, card in models.items():
        if not isinstance(card, dict):
            errors.append(f"{model_key}: rate card must be a mapping")
            continue
        cur = str(card.get("currency") or "USD").upper()
        if cur not in VALID_CURRENCIES:
            errors.append(f"{model_key}: unsupported currency '{cur}'")
        for field in ("input", "cache_read", "cache_write", "output"):
            val = card.get(field)
            if val is not None:
                try:
                    if float(val) < 0:
                        errors.append(f"{model_key}: negative {field} rate ({val})")
                except (TypeError, ValueError):
                    errors.append(f"{model_key}: non-numeric {field} rate ({val})")

        periods = card.get("effective_periods")
        if periods is None:
            continue
        if not isinstance(periods, list):
            errors.append(f"{model_key}: effective_periods must be a list")
            continue

        spans: list[tuple[datetime, datetime, str]] = []
        seen_ids: set[str] = set()
        for idx, p in enumerate(periods):
            if not isinstance(p, dict):
                errors.append(f"{model_key}: effective_periods[{idx}] must be a mapping")
                continue
            pid = str(p.get("period_id") or f"period_{idx}")
            if pid in seen_ids:
                errors.append(f"{model_key}: duplicate period_id '{pid}'")
            seen_ids.add(pid)

            p_cur = str(p.get("currency") or cur).upper()
            if p_cur not in VALID_CURRENCIES:
                errors.append(f"{model_key}/{pid}: unsupported currency '{p_cur}'")
            for field in ("input", "cache_read", "cache_write", "output"):
                val = p.get(field)
                if val is not None:
                    try:
                        if float(val) < 0:
                            errors.append(f"{model_key}/{pid}: negative {field} rate ({val})")
                    except (TypeError, ValueError):
                        errors.append(f"{model_key}/{pid}: non-numeric {field} rate ({val})")

            try:
                start_dt = _parse_optional_utc(p.get("effective_from")) or _NEG_INF
                end_dt = _parse_optional_utc(p.get("effective_to")) or _POS_INF
            except Exception as exc:
                errors.append(f"{model_key}/{pid}: invalid effective_from/effective_to ({exc})")
                continue

            if start_dt >= end_dt:
                errors.append(f"{model_key}/{pid}: effective_from must be strictly before effective_to")
                continue
            spans.append((start_dt, end_dt, pid))

        spans.sort(key=lambda item: (item[0], item[1]))
        for i in range(1, len(spans)):
            prev_s, prev_e, prev_id = spans[i - 1]
            cur_s, cur_e, cur_id = spans[i]
            if max(prev_s, cur_s) < min(prev_e, cur_e):
                errors.append(f"{model_key}: overlapping effective_periods '{prev_id}' and '{cur_id}'")

    return errors


class PricingEngine:
    def __init__(self, data_dir: Path | None = None):
        self.data_dir = data_dir
        _, self.pricing_path, _ = ensure_runtime_files(data_dir)
        self.config: dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        raw_bytes = self.pricing_path.read_bytes()
        disk_raw = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
        if not isinstance(disk_raw, dict):
            raise ValueError(f"Invalid pricing.yaml root type: expected mapping, got {type(disk_raw).__name__}")
        raw = merge_pricing_defaults_in_memory(disk_raw)
        canonical_blob = json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        self.config_sha256 = hashlib.sha256(canonical_blob).hexdigest()
        self.disk_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        self.config = raw
        self.fx = float(raw.get("exchange_rate_cny_per_usd") or 7.25)
        self.fx_aud = float(raw.get("exchange_rate_aud_per_usd") or 1.54)
        self.aliases: dict[str, str] = {
            str(k).lower(): str(v) for k, v in (raw.get("canonical_aliases") or {}).items()
        }
        self.windows: dict[str, int] = {
            str(k).lower(): int(v) for k, v in (raw.get("default_context_windows") or {}).items()
        }
        self.models: dict[str, dict[str, Any]] = {
            str(k).lower(): dict(v) for k, v in (raw.get("models") or {}).items() if isinstance(v, dict)
        }
        self.sources: dict[str, dict[str, Any]] = {
            str(k).lower(): dict(v) for k, v in (raw.get("pricing_sources") or {}).items() if isinstance(v, dict)
        }

    def validate(self) -> list[str]:
        return validate_pricing_models(self.models)

    def to_usd(self, amount: float, currency: str | None) -> float:
        cur = str(currency or "USD").upper()
        if cur == "CNY":
            return amount / self.fx
        if cur == "AUD":
            return amount / self.fx_aud
        return amount

    def save(self, new_models: dict[str, dict[str, Any]], exchange_rate: float | None = None) -> None:
        errs = validate_pricing_models(new_models)
        if errs:
            raise ValueError("Invalid pricing configuration: " + "; ".join(errs[:5]))
        raw = dict(self.config)
        if exchange_rate is not None and exchange_rate > 0:
            raw["exchange_rate_cny_per_usd"] = float(exchange_rate)
        raw["models"] = new_models
        tmp = self.pricing_path.with_suffix(".yaml.tmp")
        tmp.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
        os.replace(tmp, self.pricing_path)
        self.reload()

    def canonicalize_model(self, model_raw: str | None) -> tuple[str, str | None]:
        """Return (canonical_model_name, inferred_thinking_effort)."""
        if not model_raw:
            return "unknown", None
        raw = str(model_raw).strip()
        low = raw.lower()
        stripped = low.split("/", 1)[1] if "/" in low else low

        # Models explicitly named with '-max' etc. (e.g. qwen4-max, qwen3.8-max) must NOT be misclassified as thinking_effort='max'
        is_exact_known = (
            low in self.models
            or low in self.windows
            or stripped in self.models
            or stripped in self.windows
        )

        inferred_effort = None
        m = None if is_exact_known else EFFORT_SUFFIX_RE.search(low)
        if m:
            inferred_effort = m.group(1).lower()

        if low in self.aliases:
            return self.aliases[low], inferred_effort

        if stripped in self.aliases:
            return self.aliases[stripped], inferred_effort

        # Strip effort suffix if base model is known
        if m:
            base = EFFORT_SUFFIX_RE.sub("", stripped)
            if base in self.models or base in self.windows:
                return base, inferred_effort

        return stripped, inferred_effort

    @staticmethod
    def _prefix_matches(model_low: str, key_low: str) -> bool:
        """Boundary-safe model prefix match so e.g. 'gpt-6' never steals 'gpt-60'."""
        if model_low == key_low:
            return True
        if not model_low.startswith(key_low):
            return False
        nxt = model_low[len(key_low)]
        return nxt in ("-", ".", ":", "/", "_")

    def get_context_window(self, model_canonical: str, reported: int | None = None) -> int | None:
        if reported and reported > 0:
            return int(reported)
        low = (model_canonical or "").lower()
        if low in self.windows:
            return self.windows[low]
        for key in sorted(self.windows.keys(), key=len, reverse=True):
            if self._prefix_matches(low, key):
                return self.windows[key]
        return None

    def resolve_rate_card(self, model_canonical: str) -> tuple[dict[str, Any], bool]:
        card, _, fallback = self.resolve_rate_card_with_key(model_canonical)
        return card, fallback

    def resolve_rate_card_with_key(self, model_canonical: str) -> tuple[dict[str, Any], str, bool]:
        low = (model_canonical or "").lower()
        if low in self.models and low != "default":
            return self.models[low], low, False
        # Boundary-safe prefix match longest key first
        for key in sorted(self.models.keys(), key=len, reverse=True):
            if key != "default" and self._prefix_matches(low, key):
                return self.models[key], key, False
        default_card = self.models.get(
            "default",
            {"currency": "USD", "input": 1.0, "cache_read": 0.1, "cache_write": 1.0, "output": 4.0},
        )
        return default_card, "default", True

    def is_unpriced_fallback(self, model_canonical: str) -> bool:
        """Return True when the model has no explicit/prefix rate card and silently falls back to default."""
        return self.resolve_rate_card(model_canonical)[1]

    def _lookup_rate_card(self, model_canonical: str) -> dict[str, Any]:
        return self.resolve_rate_card(model_canonical)[0]

    @staticmethod
    def _parse_hhmm_minutes(val: Any, default_hhmm: str) -> int:
        """Parse 'HH:MM' strings or YAML 1.1 sexagesimal integers (e.g. unquoted 12:00 -> 720) into minutes."""
        if isinstance(val, int) and not isinstance(val, bool) and 0 <= val <= 1440:
            return val
        s = str(val if val not in (None, "") else default_hhmm).strip()
        if ":" in s:
            h, m = [int(x) for x in s.split(":", 1)]
            return h * 60 + m
        if s.isdigit():
            iv = int(s)
            if 0 <= iv <= 1440:
                return iv
        h, m = [int(x) for x in default_hhmm.split(":", 1)]
        return h * 60 + m

    @classmethod
    def _is_in_off_peak(cls, dt_utc: datetime, off_peak: dict[str, Any]) -> bool:
        tz_name = off_peak.get("tz") or "Asia/Shanghai"
        local = dt_utc.astimezone(get_zone(tz_name))
        cur_min = local.hour * 60 + local.minute
        if local.date().isoformat() in off_peak.get("holidays", ()):
            return True

        # Peak-exclusion schedule (e.g., DeepSeek V4: Mon-Fri 09:00-12:00 & 14:00-18:00 peak; all else off-peak)
        peak_windows = off_peak.get("peak_windows")
        if isinstance(peak_windows, list) and peak_windows:
            peak_weekdays = off_peak.get("peak_weekdays")
            if isinstance(peak_weekdays, list) and peak_weekdays:
                if local.isoweekday() not in {int(d) for d in peak_weekdays}:
                    return True
            for win in peak_windows:
                if not isinstance(win, dict):
                    continue
                s_min = cls._parse_hhmm_minutes(win.get("start"), "09:00")
                e_min = cls._parse_hhmm_minutes(win.get("end"), "18:00")
                if s_min <= e_min:
                    if s_min <= cur_min < e_min:
                        return False
                else:
                    if cur_min >= s_min or cur_min < e_min:
                        return False
            return True

        start_min = cls._parse_hhmm_minutes(off_peak.get("start"), "00:30")
        end_min = cls._parse_hhmm_minutes(off_peak.get("end"), "08:30")
        if start_min <= end_min:
            return start_min <= cur_min < end_min
        # Overnight window (e.g. 22:00 - 06:00)
        return cur_min >= start_min or cur_min < end_min

    def compute_cost(
        self,
        model_canonical: str,
        input_uncached: int,
        cache_read: int,
        cache_write: int,
        output_total: int,
        occurred_at: str | datetime,
        is_subscription: bool = False,
    ) -> tuple[float, float, str]:
        """Compute (cost_usd, cache_savings_usd, pricing_tier)."""
        detail = self.compute_cost_detailed(model_canonical, input_uncached, cache_read, cache_write,
                                            output_total, occurred_at, is_subscription)
        return detail["cost_usd"], detail["cache_savings_usd"], detail["pricing_tier"]

    @staticmethod
    def _select_effective_period(base_card: dict[str, Any], dt_utc: datetime) -> tuple[dict[str, Any], str]:
        """Resolve an optional half-open UTC [effective_from, effective_to) period without mutating base_card."""
        periods = base_card.get("effective_periods")
        if not isinstance(periods, list) or not periods:
            return base_card, "base"

        for idx, p in enumerate(periods):
            if not isinstance(p, dict):
                continue
            start_dt = _parse_optional_utc(p.get("effective_from"))
            end_dt = _parse_optional_utc(p.get("effective_to"))
            if start_dt is not None and dt_utc < start_dt:
                continue
            if end_dt is not None and dt_utc >= end_dt:
                continue

            merged = dict(base_card)
            for field in ("currency", "input", "cache_read", "cache_write", "output"):
                if field in p and p[field] is not None:
                    merged[field] = p[field]
            if "rate_rules" in p:
                merged["rate_rules"] = p["rate_rules"] or []
            elif p.get("inherit_rate_rules") is False:
                merged["rate_rules"] = []
            if "off_peak" in p:
                merged["off_peak"] = p["off_peak"]
            period_id = str(p.get("period_id") or f"period_{idx}")
            return merged, period_id

        return base_card, "base"

    def list_upcoming_transitions(
        self,
        as_of_utc: datetime | None = None,
        lookahead_days: int = 45,
        holiday_warn_days: int = 90,
    ) -> list[dict[str, Any]]:
        """List scheduled rate changes, promo expirations, and holiday-calendar endings within lookahead window."""
        now_dt = as_of_utc or datetime.now(timezone.utc)
        horizon = now_dt + timedelta(days=max(1, int(lookahead_days)))
        holiday_horizon = now_dt + timedelta(days=max(1, int(holiday_warn_days)))
        events: list[dict[str, Any]] = []

        for model_key, card in sorted(self.models.items()):
            if model_key == "default":
                continue
            periods = card.get("effective_periods")
            if isinstance(periods, list):
                for idx, p in enumerate(periods):
                    if not isinstance(p, dict):
                        continue
                    pid = str(p.get("period_id") or f"period_{idx}")
                    note = str(p.get("note") or "")
                    for kind, field in (("period_start", "effective_from"), ("period_end", "effective_to")):
                        dt = _parse_optional_utc(p.get(field))
                        if dt is not None and now_dt < dt <= horizon:
                            days_left = round((dt - now_dt).total_seconds() / 86400.0, 1)
                            events.append(
                                {
                                    "model": model_key,
                                    "kind": kind,
                                    "period_id": pid,
                                    "effective_at": format_utc(dt),
                                    "days_until": days_left,
                                    "urgent": days_left <= 14.0,
                                    "note": note,
                                }
                            )
            for idx, rule in enumerate(card.get("rate_rules") or ()):
                if not isinstance(rule, dict):
                    continue
                for kind, field in (("rule_start", "from_utc"), ("rule_end", "until_utc")):
                    dt = _parse_optional_utc(rule.get(field))
                    if dt is not None and now_dt < dt <= horizon:
                        days_left = round((dt - now_dt).total_seconds() / 86400.0, 1)
                        events.append(
                            {
                                "model": model_key,
                                "kind": kind,
                                "period_id": f"rule_{idx}",
                                "effective_at": format_utc(dt),
                                "days_until": days_left,
                                "urgent": days_left <= 14.0,
                                "note": f"rate_rules[{idx}] {field}",
                            }
                        )
            off_peak = card.get("off_peak")
            if isinstance(off_peak, dict):
                holidays = off_peak.get("holidays") or []
                if isinstance(holidays, list) and holidays:
                    try:
                        max_h = max(str(d) for d in holidays if d)
                        max_dt = parse_iso_utc(f"{max_h}T23:59:59Z")
                        if max_dt <= holiday_horizon:
                            days_left = round((max_dt - now_dt).total_seconds() / 86400.0, 1)
                            events.append(
                                {
                                    "model": model_key,
                                    "kind": "holiday_calendar_expiry",
                                    "period_id": "off_peak_holidays",
                                    "effective_at": format_utc(max_dt),
                                    "days_until": days_left,
                                    "urgent": days_left <= 30.0,
                                    "note": f"法定节假日表仅覆盖至 {max_h}",
                                }
                            )
                    except Exception:
                        pass

        events.sort(key=lambda item: (item["effective_at"] or "", item["model"], item["kind"]))
        return events

    def compute_cost_detailed(
        self, model_canonical: str, input_uncached: int, cache_read: int, cache_write: int,
        output_total: int, occurred_at: str | datetime, is_subscription: bool = False,
        reported_cost_usd: float | None = None,
    ) -> dict[str, Any]:
        base_card, key, fallback = self.resolve_rate_card_with_key(model_canonical)
        dt_utc = parse_iso_utc(occurred_at)
        card, period_id = self._select_effective_period(base_card, dt_utc)
        # A request uses one band for all tokens. Output and reasoning never
        # count towards the prompt threshold. The three input buckets are disjoint.
        prompt = max(0, input_uncached) + max(0, cache_read) + max(0, cache_write)
        for idx, rule in enumerate(card.get("rate_rules", ())):
            if not isinstance(rule, dict):
                continue
            if prompt < rule.get("min_input", 0):
                continue
            if "from_utc" in rule and dt_utc < parse_iso_utc(rule["from_utc"]):
                continue
            if "until_utc" in rule and dt_utc >= parse_iso_utc(rule["until_utc"]):
                continue
            card = {**card, **(rule.get("rates") or {})}
            if period_id == "base" and ("from_utc" in rule or "until_utc" in rule):
                period_id = str(rule.get("period_id") or f"rule_{idx}")
        off_peak = card.get("off_peak")
        tier = "standard"
        rates = card
        if isinstance(off_peak, dict) and self._is_in_off_peak(dt_utc, off_peak):
            tier = "off_peak"
            mult = float(off_peak["multiplier"]) if off_peak.get("multiplier") is not None else None
            base_in = float(card.get("input") or 0.0)
            base_cr = float(card.get("cache_read") or 0.0)
            base_cw = float(card["cache_write"]) if card.get("cache_write") is not None else base_in
            base_out = float(card.get("output") or 0.0)

            def _off_val(field: str, base_val: float) -> float:
                if field in off_peak and off_peak[field] is not None:
                    return float(off_peak[field])
                if mult is not None:
                    return round(base_val * mult, 8)
                return base_val

            rates = {
                "currency": card.get("currency", "USD"),
                "input": _off_val("input", base_in),
                "cache_read": _off_val("cache_read", base_cr),
                "cache_write": _off_val("cache_write", base_cw),
                "output": _off_val("output", base_out),
            }

        if is_subscription:
            tier = "subscription_equiv"

        in_rate = float(rates.get("input") or 0.0)
        cr_rate = float(rates.get("cache_read") or 0.0)
        cw_rate = float(rates["cache_write"]) if rates.get("cache_write") is not None else in_rate
        out_rate = float(rates.get("output") or 0.0)

        cost_native = (
            max(0, input_uncached) * in_rate
            + max(0, cache_read) * cr_rate
            + max(0, cache_write) * cw_rate
            + max(0, output_total) * out_rate
        ) / 1_000_000.0

        savings_native = max(0, cache_read) * max(0.0, in_rate - cr_rate) / 1_000_000.0

        currency = str(rates.get("currency") or "USD").upper()
        cost_usd = self.to_usd(cost_native, currency)
        savings_usd = self.to_usd(savings_native, currency)

        reported = reported_cost_usd is not None
        return {
            "cost_usd": reported_cost_usd if reported else round(cost_usd, 6),
            "cache_savings_usd": round(savings_usd, 6), "pricing_tier": tier,
            "cost_source": "source_reported" if reported else ("default_fallback" if fallback else "rate_card"),
            "pricing_model_id": "" if reported else key,
            "pricing_period_id": "" if reported else period_id,
            "reference_rate_key": key,
            "pricing_version": self.config_sha256[:12],
            "applied_rates": {
                "currency": currency,
                "input": in_rate,
                "cache_read": cr_rate,
                "cache_write": cw_rate,
                "output": out_rate,
            },
        }
