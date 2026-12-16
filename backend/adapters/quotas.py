"""Quota poller for live upstream balances & subscription windows (read-only, keys never persisted or logged)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml

from ..config import format_utc
from ..models import QuotaSnapshotIn
from ..provider_directory import QUOTA_SOURCE_META
from ..quota_evidence import evaluate_quota_snapshot, parse_strict_iso_utc


class QuotaPoller:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        collector_cfg = cfg.get("collector") or {}
        self.read_local_keys = bool(collector_cfg.get("read_local_provider_keys_for_balance", True))
        self._client = httpx.Client(timeout=8.0, follow_redirects=False)

    def _resolve_quota_account(self, quota_source: str) -> str | None:
        """Resolve uniquely configured account_id for a quota_source (None if empty, missing, or ambiguous)."""
        qsrc = (quota_source or "").strip().lower()
        if not qsrc:
            return None
        accounts = self.cfg.get("accounts")
        if isinstance(accounts, list):
            if len(accounts) == 0:
                return None
            matches = [
                str(item.get("account_id") or "").strip()
                for item in accounts
                if isinstance(item, dict)
                and str(item.get("quota_source") or "").strip().lower() == qsrc
                and str(item.get("account_id") or "").strip()
            ]
            if len(matches) == 1:
                return matches[0]
            return None
        meta = QUOTA_SOURCE_META.get(qsrc) or {}
        return meta.get("default_account_id")

    def _load_hanako_provider_keys(self) -> dict[str, str]:
        """Read provider API keys into memory only when explicitly enabled by local config. Never logged or stored."""
        keys: dict[str, str] = {}
        # Environment variables take priority
        if os.environ.get("DEEPSEEK_API_KEY"):
            keys["deepseek"] = os.environ["DEEPSEEK_API_KEY"].strip()
        if os.environ.get("MOONSHOT_API_KEY"):
            keys["moonshot"] = os.environ["MOONSHOT_API_KEY"].strip()

        if not self.read_local_keys:
            return keys

        hana_home = Path(os.environ.get("HANA_HOME") or (Path.home() / ".hanako"))
        catalog_json = hana_home / "provider-catalog.json"
        if catalog_json.is_file():
            try:
                raw = json.loads(catalog_json.read_text(encoding="utf-8", errors="ignore"))
                provs = raw.get("providers") if isinstance(raw, dict) and isinstance(raw.get("providers"), dict) else {}
                for pname, pval in provs.items():
                    if isinstance(pval, dict):
                        k = pval.get("api_key") or pval.get("apiKey") or pval.get("key")
                        if isinstance(k, str) and k.strip() and not k.strip().startswith("${"):
                            keys.setdefault(str(pname).lower(), k.strip())
            except Exception:
                pass
        added_yaml = hana_home / "added-models.yaml"
        if added_yaml.is_file():
            try:
                raw = yaml.safe_load(added_yaml.read_text(encoding="utf-8", errors="ignore")) or {}
                provs = raw.get("providers") if isinstance(raw, dict) and isinstance(raw.get("providers"), dict) else raw
                if isinstance(provs, dict):
                    for pname, pval in provs.items():
                        if isinstance(pval, dict):
                            k = pval.get("apiKey") or pval.get("api_key") or pval.get("key")
                            if isinstance(k, str) and k.strip() and not k.strip().startswith("${"):
                                keys.setdefault(str(pname).lower(), k.strip())
            except Exception:
                pass
        return keys

    def _load_kimi_code_tokens(self, provider_keys: dict[str, str] | None = None) -> list[str]:
        """Collect deduplicated Kimi Code candidate credentials in priority order (env -> CLI OAuth -> local provider API key)."""
        tokens: list[str] = []
        seen: set[str] = set()

        def _add(val: Any) -> None:
            if isinstance(val, str):
                s = val.strip()
                if s and not s.startswith("${") and s not in seen:
                    seen.add(s)
                    tokens.append(s)

        _add(os.environ.get("KIMI_CODE_TOKEN"))
        if not self.read_local_keys:
            return tokens

        kc_home = Path(os.environ.get("KIMI_CODE_HOME") or (Path.home() / ".kimi-code"))
        cred_path = kc_home / "credentials" / "kimi-code.json"
        if cred_path.is_file():
            try:
                data = json.loads(cred_path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict):
                    for field in ("access_token", "accessToken", "token", "api_key", "apiKey"):
                        _add(data.get(field))
            except Exception:
                pass

        pkeys = provider_keys if provider_keys is not None else self._load_hanako_provider_keys()
        for key_name in ("kimi-coding", "kimi-code", "kimi_coding"):
            _add(pkeys.get(key_name))
        return tokens

    def _load_kimi_code_token(self) -> str | None:
        toks = self._load_kimi_code_tokens()
        return toks[0] if toks else None

    def _poll_deepseek(self, api_key: str, now_s: str, account_id: str | None = None) -> list[QuotaSnapshotIn]:
        target_acct = account_id or self._resolve_quota_account("deepseek_balance")
        if not target_acct:
            return []
        snaps: list[QuotaSnapshotIn] = []
        try:
            resp = self._client.get(
                "https://api.deepseek.com/user/balance",
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            )
            if resp.status_code != 200:
                return snaps
            data = resp.json()
            infos = [i for i in (data.get("balance_infos") or []) if isinstance(i, dict)]
            # Prefer non-zero currency entries (e.g. CNY: 206.81 over USD: 0.00); fall back to CNY/first
            nonzero = [i for i in infos if float(i.get("total_balance") or 0.0) > 0]
            chosen = nonzero if nonzero else ([i for i in infos if str(i.get("currency") or "").upper() == "CNY"] or infos[:1])
            for info in chosen:
                curr = str(info.get("currency") or "CNY").lower()
                total_bal = float(info.get("total_balance") or 0.0)
                granted = float(info.get("granted_balance") or 0.0)
                topped = float(info.get("topped_up_balance") or 0.0)
                win_name = "cash_balance" if len(chosen) == 1 else f"cash_balance_{curr}"
                snaps.append(
                    QuotaSnapshotIn(
                        account_id=target_acct,
                        window_name=win_name,
                        used_value=0.0,
                        limit_value=None,
                        remaining_value=round(total_bal, 4),
                        unit=curr,
                        source_kind="exact_api",
                        observed_at=now_s,
                        extra={
                            "is_available": bool(data.get("is_available", True)),
                            "topped_up_balance": round(topped, 4),
                            "granted_balance": round(granted, 4),
                        },
                    )
                )
        except Exception:
            pass
        return snaps

    def _poll_moonshot(self, api_key: str, now_s: str, account_id: str | None = None) -> list[QuotaSnapshotIn]:
        target_acct = account_id or self._resolve_quota_account("moonshot_balance")
        if not target_acct:
            return []
        snaps: list[QuotaSnapshotIn] = []
        try:
            resp = self._client.get(
                "https://api.moonshot.cn/v1/users/me/balance",
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            )
            if resp.status_code != 200:
                return snaps
            payload = resp.json()
            d = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            avail = float(d.get("available_balance") or 0.0)
            cash = float(d.get("cash_balance") or 0.0)
            voucher = float(d.get("voucher_balance") or 0.0)
            snaps.append(
                QuotaSnapshotIn(
                    account_id=target_acct,
                    window_name="cash_balance",
                    used_value=0.0,
                    limit_value=None,
                    remaining_value=round(avail, 4),
                    unit="cny",
                    source_kind="exact_api",
                    observed_at=now_s,
                    extra={"cash_balance": round(cash, 4), "voucher_balance": round(voucher, 4)},
                )
            )
        except Exception:
            pass
        return snaps

    def _poll_kimi_code(self, token: str, now_s: str, account_id: str | None = None) -> list[QuotaSnapshotIn]:
        target_acct = account_id or self._resolve_quota_account("kimi_code_api")
        if not target_acct:
            return []
        snaps: list[QuotaSnapshotIn] = []
        try:
            resp = self._client.get(
                "https://api.kimi.com/coding/v1/usages",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
            if resp.status_code != 200:
                return snaps
            data = resp.json()
            # Handle common Kimi Code usage JSON structures defensively
            usage_obj = data.get("usage") if isinstance(data.get("usage"), dict) else None
            limits = data.get("limits") if isinstance(data.get("limits"), list) else []

            if usage_obj:
                lim = float(usage_obj.get("limit") or 0)
                used = float(usage_obj.get("used") or 0)
                rem = float(usage_obj.get("remaining") if usage_obj.get("remaining") is not None else max(0.0, lim - used))
                # Strict ISO-UTC: an invalid resetTime stays None (never falls back to now).
                reset_s = format_utc(parse_strict_iso_utc(usage_obj.get("resetTime")))
                if lim > 0:
                    # RAW percentage: no min(100, ...) clamp. Out-of-range values pass
                    # through to evaluate_quota_snapshot and are marked contradicted.
                    used_pct = round(used / lim * 100.0, 2)
                    snaps.append(
                        QuotaSnapshotIn(
                            account_id=target_acct,
                            window_name="7d_weekly",
                            used_value=used_pct,
                            limit_value=100.0,
                            remaining_value=round(100.0 - used_pct, 2),
                            unit="percent",
                            resets_at=reset_s,
                            source_kind="exact_api",
                            observed_at=now_s,
                            extra={"raw_used": used, "raw_limit": lim, "raw_remaining": rem},
                        )
                    )

            for item in limits:
                if not isinstance(item, dict):
                    continue
                detail = item.get("detail") if isinstance(item.get("detail"), dict) else item
                win = item.get("window") if isinstance(item.get("window"), dict) else {}
                lim = float(detail.get("limit") or 0)
                if detail.get("used") is not None:
                    used = float(detail.get("used") or 0)
                elif detail.get("remaining") is not None:
                    used = max(0.0, lim - float(detail.get("remaining") or 0))
                else:
                    used = 0.0
                if lim <= 0:
                    continue
                dur = int(win.get("duration") or 0)
                tunit = str(win.get("timeUnit") or "").lower()
                if "hour" in tunit or dur == 300:
                    wname = f"{dur}h_rolling" if "hour" in tunit else "5h_rolling"
                else:
                    wname = "5h_rolling"
                reset_s = format_utc(parse_strict_iso_utc(detail.get("resetTime")))
                used_pct = round(used / lim * 100.0, 2)
                snaps.append(
                    QuotaSnapshotIn(
                        account_id=target_acct,
                        window_name=wname,
                        used_value=used_pct,
                        limit_value=100.0,
                        remaining_value=round(100.0 - used_pct, 2),
                        unit="percent",
                        resets_at=reset_s,
                        source_kind="exact_api",
                        observed_at=now_s,
                        extra={"raw_used": used, "raw_limit": lim},
                    )
                )
        except Exception:
            pass
        return snaps

    def _find_agy_binary(self) -> str | None:
        env_bin = os.environ.get("ANTIGRAVITY_CLI_BIN", "").strip()
        if env_bin and Path(env_bin).is_file():
            return env_bin
        found = shutil.which("agy") or shutil.which("agy.exe")
        if found:
            return found
        win_default = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
        if win_default.is_file():
            return str(win_default)
        return None

    def _poll_antigravity_cli(self, now_s: str, account_id: str | None = None) -> list[QuotaSnapshotIn]:
        """Poll official Antigravity CLI `agy usage --json` for exact Gemini & Claude/GPT quota percentages."""
        target_acct = account_id or self._resolve_quota_account("antigravity_waterline")
        if not target_acct:
            return []
        agy_bin = self._find_agy_binary()
        if not agy_bin:
            return []
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            proc = subprocess.run(
                [agy_bin, "usage", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=12.0,
                creationflags=creation_flags,
            )
            if proc.returncode != 0:
                return []
            raw_out = (proc.stdout or "").strip()
            if not raw_out:
                return []
            # Locate the JSON payload line defensively
            payload = None
            try:
                payload = json.loads(raw_out)
            except Exception:
                for line in reversed(raw_out.splitlines()):
                    s = line.strip()
                    if s.startswith("{") and s.endswith("}"):
                        try:
                            payload = json.loads(s)
                            break
                        except Exception:
                            continue
            if not isinstance(payload, dict):
                return []
            cmd = payload.get("command") if isinstance(payload.get("command"), dict) else {}
            data = cmd.get("data") if isinstance(cmd.get("data"), dict) else {}
            groups = data.get("groups") if isinstance(data.get("groups"), list) else []
            if not groups:
                return []

            snaps: list[QuotaSnapshotIn] = []
            claude_5h_info: dict[str, Any] | None = None
            claude_weekly_snap: QuotaSnapshotIn | None = None

            for grp in groups:
                if not isinstance(grp, dict):
                    continue
                gname = str(grp.get("name") or "").lower()
                gdesc = str(grp.get("description") or "")
                buckets = grp.get("buckets") if isinstance(grp.get("buckets"), list) else []
                is_claude_grp = ("claude" in gname) or ("3p" in gname) or ("gpt" in gname)
                is_gemini_grp = "gemini" in gname

                for b in buckets:
                    if not isinstance(b, dict):
                        continue
                    bid = str(b.get("id") or "").lower()
                    bwin = str(b.get("window") or "").lower()
                    disabled = bool(b.get("disabled", False))
                    rem_raw = b.get("remaining_fraction")
                    reset_raw = b.get("reset_time")
                    reset_s = format_utc(parse_strict_iso_utc(reset_raw)) if isinstance(reset_raw, str) else None
                    bdesc = str(b.get("description") or "")

                    w_name: str | None = None
                    if bid == "gemini-weekly" or (is_gemini_grp and bwin == "weekly"):
                        w_name = "7d_gemini"
                    elif bid == "gemini-5h" or (is_gemini_grp and bwin == "5h"):
                        w_name = "5h_rolling"
                    elif bid == "3p-weekly" or (is_claude_grp and bwin == "weekly"):
                        w_name = "7d_claude"
                    elif bid == "3p-5h" or (is_claude_grp and bwin == "5h"):
                        if disabled:
                            claude_5h_info = {"five_hour_disabled": True, "five_hour_note": bdesc}
                            continue
                        if rem_raw is not None:
                            claude_5h_info = {
                                "five_hour_disabled": False,
                                "five_hour_remaining_pct": round(float(rem_raw) * 100.0, 2),
                                "five_hour_reset_at": reset_s,
                            }
                        continue

                    if not w_name or disabled or rem_raw is None:
                        continue
                    # RAW fraction: no [0, 1] clamp. Illegal fractions pass through to
                    # evaluate_quota_snapshot and are marked contradicted with reason.
                    rem_pct = round(float(rem_raw) * 100.0, 2)
                    used_pct = round(100.0 - rem_pct, 2)
                    snap = QuotaSnapshotIn(
                        account_id=target_acct,
                        window_name=w_name,
                        used_value=used_pct,
                        limit_value=100.0,
                        remaining_value=rem_pct,
                        unit="percent",
                        resets_at=reset_s,
                        source_kind="exact_api",
                        observed_at=now_s,
                        extra={
                            "bucket_id": bid,
                            "group_name": grp.get("name"),
                            "group_models": gdesc,
                            "status_description": bdesc,
                            "source_cli": "agy usage --json",
                        },
                    )
                    if w_name == "7d_claude":
                        claude_weekly_snap = snap
                    snaps.append(snap)

            if claude_weekly_snap and claude_5h_info:
                claude_weekly_snap.extra.update(claude_5h_info)
            return snaps
        except Exception:
            return []

    @staticmethod
    def _annotate_evidence(snap: QuotaSnapshotIn) -> QuotaSnapshotIn:
        """Standalone boundary adjudication for producers without prev/peer context.

        Raw values are preserved; non-stable verdicts are recorded in extra so
        downstream ingest can mark contradicted snapshots instead of displaying
        clamped-looking legal percentages.
        """
        verdict = evaluate_quota_snapshot(snap.model_dump(), None, [])
        if verdict["evidence_state"] != "stable":
            snap.extra["evidence_state"] = verdict["evidence_state"]
            snap.extra["evidence_reason"] = verdict["evidence_reason"]
        return snap

    def poll_all_with_status(self) -> tuple[list[QuotaSnapshotIn], dict[str, str]]:
        """Poll all configured quota/balance providers and return (snapshots, per_provider_status)."""
        now_s = format_utc(datetime.now(timezone.utc))
        snaps: list[QuotaSnapshotIn] = []
        statuses: dict[str, str] = {}
        keys = self._load_hanako_provider_keys()

        ds_acct = self._resolve_quota_account("deepseek_balance")
        if "deepseek" in keys and ds_acct:
            ds = self._poll_deepseek(keys["deepseek"], now_s, account_id=ds_acct)
            snaps.extend(ds)
            statuses["deepseek"] = "ok" if ds else "empty_or_error"
        else:
            statuses["deepseek"] = "unconfigured"

        ms_acct = self._resolve_quota_account("moonshot_balance")
        if "moonshot" in keys and ms_acct:
            ms = self._poll_moonshot(keys["moonshot"], now_s, account_id=ms_acct)
            snaps.extend(ms)
            statuses["moonshot"] = "ok" if ms else "empty_or_error"
        else:
            statuses["moonshot"] = "unconfigured"

        kimi_acct = self._resolve_quota_account("kimi_code_api")
        kimi_toks = self._load_kimi_code_tokens(keys) if kimi_acct else []
        if kimi_toks and kimi_acct:
            km: list[QuotaSnapshotIn] = []
            for tok in kimi_toks:
                km = self._poll_kimi_code(tok, now_s, account_id=kimi_acct)
                if km:
                    break
            snaps.extend(km)
            statuses["kimi_code"] = "ok" if km else "empty_or_error"
        else:
            statuses["kimi_code"] = "unconfigured"

        ag_acct = self._resolve_quota_account("antigravity_waterline")
        agy_bin = self._find_agy_binary() if ag_acct else None
        if agy_bin and ag_acct:
            ag = self._poll_antigravity_cli(now_s, account_id=ag_acct)
            snaps.extend(ag)
            statuses["antigravity_cli"] = "ok" if ag else "empty_or_error"
        else:
            statuses["antigravity_cli"] = "unconfigured"

        for snap in snaps:
            self._annotate_evidence(snap)
        return snaps, statuses

    def poll_all(self) -> list[QuotaSnapshotIn]:
        snaps, _ = self.poll_all_with_status()
        return snaps

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass
