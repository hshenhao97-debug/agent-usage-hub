"""Quota poller for live upstream balances & subscription windows (read-only, keys never persisted or logged)."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml

from ..config import format_utc
from ..models import QuotaSnapshotIn
from ..provider_directory import QUOTA_SOURCE_META, is_subscription_account_record
from ..quota_evidence import evaluate_quota_snapshot, parse_strict_iso_utc
from ..runtime_logging import log_event, redact_secrets

_BAILIAN_ACL_MARKERS = (
    "oauth session file access failed",
    "private acl",
    "会话文件访问失败",
    "access is denied",
    "permissionerror",
    "permission denied",
    "拒绝访问",
    "权限被拒绝",
)
_BAILIAN_OAUTH_MISSING_MARKERS = (
    "missing-console-token",
    "not logged in",
    "no console token",
)
_BAILIAN_OAUTH_RELOGIN_MARKERS = (
    "the previous oauth refresh did not finish safely",
    "oauth refresh did not finish safely",
    "sign in again",
    "上次 oauth 刷新未安全完成",
    "请重新登录",
)
_BAILIAN_OAUTH_EXPIRED_MARKERS = (
    "expired-console-session",
    "unverified-console-renewal",
    "session expired",
    "token expired",
    "session has expired",
    "token has expired",
    "oauth session expired",
    "oauth expired",
    "unauthorized",
)
_HTTP_401_RE = re.compile(r"(?i)\b(?:http\s+401|status\s*[:=]?\s*401)\b")


def _sanitize_probe_text(raw: str, max_len: int = 140) -> str:
    """Strip whitespace and redact bearer/JWT/key/cookie-like substrings via shared redactor."""
    if not raw:
        return ""
    cleaned = redact_secrets(raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def _iter_json_objects(text: str):
    """Yield top-level JSON objects found in a stream string."""
    s = (text or "").strip()
    if not s:
        return
    try:
        parsed = json.loads(s)
        if isinstance(parsed, dict):
            yield parsed
            return
    except Exception:
        pass
    decoder = json.JSONDecoder()
    idx = s.find("{")
    while idx >= 0:
        try:
            obj, end = decoder.raw_decode(s[idx:])
            if isinstance(obj, dict):
                yield obj
                idx = s.find("{", idx + max(1, end))
                continue
        except Exception:
            pass
        idx = s.find("{", idx + 1)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Strictly parse a JSON object from stdout (ignoring any trailing non-JSON noise)."""
    for obj in _iter_json_objects(text):
        return obj
    return None


def _summarize_bailian_error(stdout: str, stderr: str, returncode: int | None) -> tuple[str, str]:
    """Classify and summarize Bailian CLI failure without leaking secrets or raw credential paths."""
    combined = "\n".join(x for x in (stdout, stderr) if x)
    low = combined.lower()
    if any(m in low for m in _BAILIAN_ACL_MARKERS):
        return "acl_error", f"OAuth会话文件访问失败(code={returncode}): 需保持当前用户私有ACL"

    # Strip UPDATE_AVAILABLE warning JSON blobs from stderr so warning prose cannot misclassify errors.
    filtered_stderr_parts: list[str] = []
    for line in (stderr or "").splitlines():
        obj = _extract_json_object(line)
        if isinstance(obj, dict):
            w = obj.get("warning")
            if isinstance(w, dict) and str(w.get("code") or "").upper() == "UPDATE_AVAILABLE" and not obj.get("error"):
                continue
        filtered_stderr_parts.append(line)
    filtered_stderr = "\n".join(filtered_stderr_parts).strip()

    payload: dict[str, Any] | None = None
    for candidate in (stdout, filtered_stderr):
        for obj in _iter_json_objects(candidate):
            w = obj.get("warning")
            if isinstance(w, dict) and str(w.get("code") or "").upper() == "UPDATE_AVAILABLE" and not obj.get("error"):
                continue
            if obj.get("error") or obj.get("code") or obj.get("message"):
                payload = obj
                break
        if payload is not None:
            break

    code: Any = returncode
    message = ""
    if isinstance(payload, dict):
        err = payload.get("error")
        if payload.get("code") is not None:
            code = payload.get("code")
        if isinstance(err, dict):
            if err.get("code") is not None:
                code = err.get("code")
            message = str(err.get("message") or err.get("msg") or err.get("detail") or err.get("code") or "")
        elif err:
            message = str(err)
        elif payload.get("message"):
            message = str(payload.get("message"))

    auth_haystack = f"{message} {code}".lower() if payload is not None else f"{stdout}\n{filtered_stderr}".lower()
    is_missing = any(m in auth_haystack for m in _BAILIAN_OAUTH_MISSING_MARKERS)
    is_relogin = (not is_missing) and any(m in auth_haystack for m in _BAILIAN_OAUTH_RELOGIN_MARKERS)
    is_401 = str(code).strip() == "401" or bool(_HTTP_401_RE.search(auth_haystack))
    is_expired = (not is_missing) and (not is_relogin) and (is_401 or any(m in auth_haystack for m in _BAILIAN_OAUTH_EXPIRED_MARKERS))

    if is_missing:
        return "auth_missing", f"百炼 CLI 未检测到 OAuth 登录态(code={code})，请运行 bl login"
    if is_relogin:
        return "oauth_relogin_required", "百炼 CLI OAuth 刷新状态失效，请在终端运行 bl login 重新登录"
    if is_expired:
        detail = _sanitize_probe_text(message or f"code={code}", max_len=100)
        return "oauth_expired", f"百炼 CLI OAuth 会话已过期({detail})"

    fallback = _sanitize_probe_text(message or filtered_stderr or stdout or f"bl exit={returncode}", max_len=120)
    return "cli_error", f"百炼 CLI 返回错误({fallback})"


class QuotaPoller:
    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        async_cli_refresh: bool = False,
        on_cli_refresh: Any | None = None,
    ):
        self.cfg = cfg
        collector_cfg = cfg.get("collector") or {}
        self.read_local_keys = bool(collector_cfg.get("read_local_provider_keys_for_balance", True))
        self._async_cli_refresh = bool(async_cli_refresh)
        self._on_cli_refresh = on_cli_refresh
        self._closed = False
        self._bailian_cache_ttl = max(0.0, float(collector_cfg.get("bailian_cli_cache_ttl_seconds", 300.0)))
        self._bailian_error_ttl = max(0.0, float(collector_cfg.get("bailian_cli_error_ttl_seconds", 120.0)))
        self._bailian_timeout = max(0.5, float(collector_cfg.get("bailian_cli_timeout_seconds", 8.0)))
        self._agy_cache_ttl = max(0.0, float(collector_cfg.get("antigravity_cli_cache_ttl_seconds", 180.0)))
        self._agy_error_ttl = max(0.0, float(collector_cfg.get("antigravity_cli_error_ttl_seconds", 60.0)))
        self._agy_timeout = max(0.5, float(collector_cfg.get("antigravity_cli_timeout_seconds", 12.0)))
        self._bailian_lock = threading.Lock()
        self._bailian_cache: tuple[float, float, list[QuotaSnapshotIn], str] | None = None
        self._agy_lock = threading.Lock()
        self._agy_cache: tuple[float, float, list[QuotaSnapshotIn], str] | None = None
        self._cli_state_lock = threading.Lock()
        self._cli_refreshing: dict[str, bool] = {"bailian_token_plan": False, "antigravity_cli": False}
        self._cli_probe_state: dict[str, dict[str, Any]] = {
            "bailian_token_plan": {
                "observed_at": None,
                "last_attempt_at": None,
                "last_error_at": None,
                "last_error_kind": None,
                "last_error": None,
                "stale": False,
                "refreshing": False,
                "has_value": False,
                "_last_good_snaps": [],
                "_last_good_by_window": {},
                "_last_good_mono": None,
            },
            "antigravity_cli": {
                "observed_at": None,
                "last_attempt_at": None,
                "last_error_at": None,
                "last_error_kind": None,
                "last_error": None,
                "stale": False,
                "refreshing": False,
                "has_value": False,
                "_last_good_snaps": [],
                "_last_good_by_window": {},
                "_last_good_mono": None,
            },
        }
        self._client = httpx.Client(timeout=8.0, follow_redirects=False)

    def _record_cli_state_success(
        self,
        provider: str,
        snaps: list[QuotaSnapshotIn],
        now_s: str,
        *,
        clear_error: bool = True,
    ) -> None:
        """Merge valid snapshots per (account_id, window_name) without erasing other windows."""
        copied = [s.model_copy(deep=True) for s in snaps]
        mono = time.monotonic()
        with self._cli_state_lock:
            st = self._cli_probe_state.setdefault(provider, {})
            by_win: dict[tuple[str, str], QuotaSnapshotIn] = dict(st.get("_last_good_by_window") or {})
            for s in copied:
                by_win[(s.account_id, s.window_name)] = s
            merged = [by_win[k] for k in sorted(by_win.keys())]
            obs_candidates = [s.observed_at for s in copied if s.observed_at]
            obs_at = max(obs_candidates) if obs_candidates else st.get("observed_at")
            update_fields: dict[str, Any] = {
                "observed_at": obs_at,
                "last_attempt_at": now_s,
                "has_value": bool(merged),
                "_last_good_by_window": by_win,
                "_last_good_snaps": merged,
            }
            if clear_error:
                update_fields.update(
                    {
                        "last_error_at": None,
                        "last_error_kind": None,
                        "last_error": None,
                        "stale": False,
                        "_last_good_mono": mono,
                    }
                )
            st.update(update_fields)

    def _record_cli_state_error(
        self,
        provider: str,
        now_s: str,
        error_kind: str,
        error_msg: str,
    ) -> list[QuotaSnapshotIn]:
        safe_msg = _sanitize_probe_text(error_msg, max_len=160)
        with self._cli_state_lock:
            st = self._cli_probe_state.setdefault(provider, {})
            by_win: dict[tuple[str, str], QuotaSnapshotIn] = dict(st.get("_last_good_by_window") or {})
            raw_good = [by_win[k] for k in sorted(by_win.keys())] if by_win else list(st.get("_last_good_snaps") or [])
            has_good = bool(raw_good)
            st.update(
                {
                    "last_attempt_at": now_s,
                    "last_error_at": now_s,
                    "last_error_kind": error_kind,
                    "last_error": safe_msg,
                    "stale": True,
                    "has_value": has_good,
                }
            )
            # Never fabricate observed_at when no valid reading has ever been observed.
            if not has_good:
                st["observed_at"] = None
        return [s.model_copy(deep=True) for s in raw_good]

    def get_cli_probe_status(self, *, include_error_detail: bool = False) -> dict[str, dict[str, Any]]:
        """Non-blocking, read-only status copy for /api/v1/health (redacted) and /api/v1/quotas."""
        now_mono = time.monotonic()
        out: dict[str, dict[str, Any]] = {}
        with self._cli_state_lock:
            for provider, st in self._cli_probe_state.items():
                ttl = self._bailian_cache_ttl if provider == "bailian_token_plan" else self._agy_cache_ttl
                good_mono = st.get("_last_good_mono")
                is_expired = (
                    good_mono is not None and ttl > 0.0 and (now_mono - float(good_mono)) >= ttl
                )
                entry: dict[str, Any] = {
                    "observed_at": st.get("observed_at"),
                    "last_attempt_at": st.get("last_attempt_at"),
                    "last_error_at": st.get("last_error_at"),
                    "last_error_kind": st.get("last_error_kind"),
                    "stale": bool(st.get("stale") or is_expired),
                    "refreshing": bool(self._cli_refreshing.get(provider, False)),
                    "has_value": bool(st.get("has_value")),
                }
                if include_error_detail:
                    entry["last_error"] = st.get("last_error")
                out[provider] = entry
        return out

    def _spawn_cli_refresh(self, provider: str, target_fn) -> bool:
        """Start at most one daemon refresh thread per external CLI provider."""
        if self._closed:
            return False
        with self._cli_state_lock:
            if self._closed or self._cli_refreshing.get(provider):
                return False
            self._cli_refreshing[provider] = True

        def _worker() -> None:
            try:
                if self._closed:
                    return
                snaps, status = target_fn()
                for snap in snaps:
                    self._annotate_evidence(snap)
                cb = self._on_cli_refresh
                if cb is not None and not self._closed:
                    try:
                        cb(provider, snaps, status)
                    except Exception as exc:
                        log_event(f"[quota-poller] async callback failed for {provider}: {_sanitize_probe_text(str(exc), 120)}", level=30)
            except Exception as exc:
                err_now = format_utc(datetime.now(timezone.utc))
                safe_err = _sanitize_probe_text(f"{type(exc).__name__}: {exc}", 120)
                log_event(f"[quota-poller] background refresh failed for {provider}: {safe_err}", level=30)
                fallback_snaps = self._record_cli_state_error(provider, err_now, "worker_error", safe_err)
                if provider == "bailian_token_plan":
                    with self._bailian_lock:
                        self._bailian_cache = (time.monotonic(), self._bailian_error_ttl, [], "empty_or_error")
                elif provider == "antigravity_cli":
                    with self._agy_lock:
                        self._agy_cache = (
                            time.monotonic(),
                            self._agy_error_ttl,
                            [s.model_copy(deep=True) for s in fallback_snaps],
                            "stale" if fallback_snaps else "empty_or_error",
                        )
            finally:
                with self._cli_state_lock:
                    self._cli_refreshing[provider] = False

        t = threading.Thread(target=_worker, name=f"usage-cli-{provider}", daemon=True)
        try:
            t.start()
        except Exception as exc:
            err_now = format_utc(datetime.now(timezone.utc))
            self._record_cli_state_error(provider, err_now, "spawn_error", f"{type(exc).__name__}: {exc}")
            with self._cli_state_lock:
                self._cli_refreshing[provider] = False
            log_event(f"[quota-poller] failed to spawn refresh thread for {provider}: {_sanitize_probe_text(str(exc), 120)}", level=30)
            return False
        return True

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

    def _run_antigravity_cli_uncached(self, now_s: str, target_acct: str) -> tuple[list[QuotaSnapshotIn], str, str, str]:
        """Run one read-only `agy usage --json` call and parse buckets without silent swallowing."""
        agy_bin = self._find_agy_binary()
        if not agy_bin:
            return [], "empty_or_error", "not_installed", "未找到 agy CLI 可执行文件"
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            proc = subprocess.run(
                [agy_bin, "usage", "--json"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=self._agy_timeout,
                creationflags=creation_flags,
            )
        except subprocess.TimeoutExpired:
            return [], "empty_or_error", "timeout", f"agy CLI 执行超时({self._agy_timeout:g}s)"
        except PermissionError as exc:
            return [], "empty_or_error", "acl_error", f"agy CLI 权限受阻({_sanitize_probe_text(str(exc), 80)})"
        except OSError as exc:
            return [], "empty_or_error", "cli_error", f"agy CLI 启动失败({_sanitize_probe_text(type(exc).__name__, 40)})"
        except Exception as exc:
            return [], "empty_or_error", "cli_error", f"agy CLI 异常({_sanitize_probe_text(type(exc).__name__, 40)})"

        if proc.returncode != 0:
            err_msg = _sanitize_probe_text(proc.stderr or proc.stdout or f"agy exit={proc.returncode}", 120)
            return [], "empty_or_error", "cli_error", f"agy CLI 返回非零退出码({proc.returncode}): {err_msg}"

        raw_out = (proc.stdout or "").strip()
        if not raw_out:
            return [], "empty_or_error", "parse_error", "agy CLI 返回空输出"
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
            return [], "empty_or_error", "parse_error", "agy CLI 未返回有效 JSON"
        cmd = payload.get("command") if isinstance(payload.get("command"), dict) else {}
        data = cmd.get("data") if isinstance(cmd.get("data"), dict) else {}
        groups = data.get("groups") if isinstance(data.get("groups"), list) else []
        if not groups:
            return [], "empty_or_error", "no_quota_data", "agy CLI 未返回配额分组"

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
                        try:
                            claude_5h_info = {
                                "five_hour_disabled": False,
                                "five_hour_remaining_pct": round(float(rem_raw) * 100.0, 2),
                                "five_hour_reset_at": reset_s,
                            }
                        except (TypeError, ValueError):
                            pass
                    continue

                if not w_name or disabled or rem_raw is None:
                    continue
                try:
                    rem_val = float(rem_raw)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(rem_val):
                    continue
                # RAW fraction: no [0, 1] clamp. Illegal fractions pass through to
                # evaluate_quota_snapshot and are marked contradicted with reason.
                rem_pct = round(rem_val * 100.0, 2)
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
                        "stale": False,
                    },
                )
                if w_name == "7d_claude":
                    claude_weekly_snap = snap
                snaps.append(snap)

        if claude_weekly_snap and claude_5h_info:
            claude_weekly_snap.extra.update(claude_5h_info)
        if not snaps:
            return [], "empty_or_error", "no_quota_data", "agy CLI 未返回可用窗口快照"
        return snaps, "ok", "", ""

    def _validate_snaps_before_cache(
        self,
        provider: str,
        snaps: list[QuotaSnapshotIn],
    ) -> tuple[list[QuotaSnapshotIn], list[str]]:
        """Evaluate every window independently against per-(account_id, window_name) history.

        Returns (valid_snaps, invalid_reasons). Never short-circuits on the first invalid
        window, so valid peer windows in a mixed batch still advance their own baseline.
        """
        with self._cli_state_lock:
            st = self._cli_probe_state.get(provider) or {}
            by_win = dict(st.get("_last_good_by_window") or {})
            if not by_win:
                for s in st.get("_last_good_snaps") or []:
                    by_win[(s.account_id, s.window_name)] = s
        prev_by_key = {k: v.model_dump() for k, v in by_win.items()}

        valid_snaps: list[QuotaSnapshotIn] = []
        invalid_reasons: list[str] = []
        for snap in snaps:
            key = (snap.account_id, snap.window_name)
            prev_snap = prev_by_key.get(key)
            verdict = evaluate_quota_snapshot(snap.model_dump(), prev_snap, [])
            ev_state = str(verdict.get("evidence_state") or "stable").strip().lower()
            if ev_state != "stable":
                reason = str(verdict.get("evidence_reason") or f"invalid evidence_state={ev_state}")
                snap.extra["evidence_state"] = ev_state
                snap.extra["evidence_reason"] = reason
                invalid_reasons.append(f"{snap.window_name}: {reason}")
            else:
                valid_snaps.append(snap)
        return valid_snaps, invalid_reasons

    def _refresh_antigravity_cli_sync(self, now_s: str, target_acct: str) -> tuple[list[QuotaSnapshotIn], str]:
        snaps, status, err_kind, err_msg = self._run_antigravity_cli_uncached(now_s, target_acct)
        if status == "ok" and snaps:
            valid_snaps, invalid_reasons = self._validate_snaps_before_cache("antigravity_cli", snaps)
            if not invalid_reasons:
                self._record_cli_state_success("antigravity_cli", valid_snaps, now_s, clear_error=True)
                with self._agy_lock:
                    self._agy_cache = (time.monotonic(), self._agy_cache_ttl, [s.model_copy(deep=True) for s in snaps], "ok")
                return snaps, "ok"
            # Promote valid peer windows independently while keeping invalid windows out of _last_good_by_window.
            if valid_snaps:
                self._record_cli_state_success("antigravity_cli", valid_snaps, now_s, clear_error=False)
            err_kind = "invalid_reading"
            err_msg = "; ".join(invalid_reasons) or "agy CLI 返回异常证据状态"
            log_event(f"[quota-poller] antigravity CLI returned invalid snapshot (invalid windows isolated): {_sanitize_probe_text(err_msg, 120)}", level=30)
            fallback_snaps = self._record_cli_state_error("antigravity_cli", now_s, err_kind, err_msg)
            for s in fallback_snaps:
                s.extra["stale"] = True
                s.extra["last_error_kind"] = err_kind
                s.extra["last_error_at"] = now_s
            with self._agy_lock:
                self._agy_cache = (
                    time.monotonic(),
                    self._agy_error_ttl,
                    [s.model_copy(deep=True) for s in fallback_snaps],
                    "stale" if fallback_snaps else "empty_or_error",
                )
            return snaps, ("stale" if fallback_snaps else "empty_or_error")

        log_event(f"[quota-poller] antigravity CLI probe warning ({err_kind}): {err_msg}", level=30)
        fallback_snaps = self._record_cli_state_error("antigravity_cli", now_s, err_kind or "cli_error", err_msg)
        for s in fallback_snaps:
            s.extra["stale"] = True
            s.extra["last_error_kind"] = err_kind or "cli_error"
            s.extra["last_error_at"] = now_s
        with self._agy_lock:
            self._agy_cache = (
                time.monotonic(),
                self._agy_error_ttl,
                [s.model_copy(deep=True) for s in fallback_snaps],
                "stale" if fallback_snaps else "empty_or_error",
            )
        return fallback_snaps, ("stale" if fallback_snaps else "empty_or_error")

    def _poll_antigravity_cli_with_status(
        self,
        now_s: str,
        account_id: str | None = None,
        *,
        allow_async: bool = False,
    ) -> tuple[list[QuotaSnapshotIn], str]:
        """Poll official Antigravity CLI with TTL cache, stale-while-revalidate, and optional async refresh."""
        target_acct = account_id or self._resolve_quota_account("antigravity_waterline")
        if not target_acct:
            return [], "unconfigured"

        now_mono = time.monotonic()
        cached_entry = None
        with self._agy_lock:
            if self._agy_cache is not None:
                cached_at, ttl_s, cached_snaps, cached_status = self._agy_cache
                if (now_mono - cached_at) < ttl_s:
                    return [s.model_copy(deep=True) for s in cached_snaps], cached_status
                cached_entry = ([s.model_copy(deep=True) for s in cached_snaps], cached_status)

        if allow_async and self._async_cli_refresh:
            spawned = self._spawn_cli_refresh(
                "antigravity_cli",
                lambda: self._refresh_antigravity_cli_sync(format_utc(datetime.now(timezone.utc)), target_acct),
            )
            with self._cli_state_lock:
                is_running = bool(self._cli_refreshing.get("antigravity_cli", False))
            if not spawned and not is_running:
                return [], ("stale" if cached_entry is not None else "empty_or_error")
            if cached_entry is not None:
                stale_snaps, _ = cached_entry
                for s in stale_snaps:
                    s.extra["stale"] = True
                return [], "refreshing"
            return [], "refreshing"

        return self._refresh_antigravity_cli_sync(now_s, target_acct)

    def _poll_antigravity_cli(self, now_s: str, account_id: str | None = None) -> list[QuotaSnapshotIn]:
        """Poll official Antigravity CLI `agy usage --json` for exact Gemini & Claude/GPT quota percentages."""
        snaps, _ = self._poll_antigravity_cli_with_status(now_s, account_id=account_id, allow_async=False)
        return snaps

    def _resolve_bailian_account(self) -> str | None:
        """Resolve unique account configured for Bailian Token Plan CLI (with read-only legacy fallback)."""
        explicit = self._resolve_quota_account("bailian_token_plan_cli")
        if explicit:
            return explicit
        accounts = self.cfg.get("accounts")
        if isinstance(accounts, list):
            if len(accounts) == 0:
                return None
            # Honor explicit legacy dashscope-token-plan subscription configs without rewriting config.yaml
            matches = [
                str(item.get("account_id") or "").strip()
                for item in accounts
                if isinstance(item, dict)
                and str(item.get("account_id") or "").strip() == "dashscope-token-plan"
                and str(item.get("quota_source") or "budget_estimate").strip().lower() in ("budget_estimate", "bailian_token_plan_cli")
                and is_subscription_account_record(item)
            ]
            return matches[0] if len(matches) == 1 else None
        meta = QUOTA_SOURCE_META.get("bailian_token_plan_cli") or {}
        return meta.get("default_account_id")

    def _find_bailian_command(self) -> list[str] | None:
        """Resolve official Bailian CLI invocation, preferring direct node + bailian.mjs on Windows."""
        env_bin = os.environ.get("BAILIAN_CLI_BIN", "").strip()
        if env_bin and Path(env_bin).is_file():
            env_path = Path(env_bin)
            if env_path.suffix.lower() == ".mjs":
                node_bin = shutil.which("node") or shutil.which("node.exe")
                if node_bin:
                    return [node_bin, str(env_path)]
            return [str(env_path)]

        if os.name == "nt":
            candidate_dirs: list[Path] = []
            bl_cmd = shutil.which("bl.cmd") or shutil.which("bailian.cmd")
            if bl_cmd:
                candidate_dirs.append(Path(bl_cmd).resolve().parent)
            appdata = os.environ.get("APPDATA", "").strip()
            if appdata:
                candidate_dirs.append(Path(appdata) / "npm")
            candidate_dirs.append(Path.home() / "AppData" / "Roaming" / "npm")

            seen_dirs: set[str] = set()
            for npm_dir in candidate_dirs:
                key = str(npm_dir).lower()
                if key in seen_dirs:
                    continue
                seen_dirs.add(key)
                mjs = npm_dir / "node_modules" / "bailian-cli" / "dist" / "bailian.mjs"
                if mjs.is_file():
                    local_node = npm_dir / "node.exe"
                    node_bin = str(local_node) if local_node.is_file() else (shutil.which("node") or shutil.which("node.exe"))
                    if node_bin:
                        return [node_bin, str(mjs)]

            if bl_cmd:
                return [bl_cmd]
            for npm_dir in candidate_dirs:
                fallback_cmd = npm_dir / "bl.cmd"
                if fallback_cmd.is_file():
                    return [str(fallback_cmd)]
            return None

        found = shutil.which("bl") or shutil.which("bailian")
        return [found] if found else None

    @staticmethod
    def _build_bailian_warning_snapshot(account_id: str, now_s: str, error_kind: str, reason: str) -> QuotaSnapshotIn:
        return QuotaSnapshotIn(
            account_id=account_id,
            window_name="monthly_quota",
            used_value=0.0,
            limit_value=None,
            remaining_value=None,
            unit="percent",
            source_kind="exact_api",
            observed_at=now_s,
            evidence_state="suspect",
            evidence_reason=_sanitize_probe_text(reason, max_len=180),
            extra={
                "error_kind": error_kind,
                "source_cli": "bl usage token-plan --output json",
            },
        )

    def _run_bailian_once(self, cmd: list[str]) -> tuple[dict[str, Any] | None, str, str]:
        """Run one read-only `bl usage token-plan --output json` invocation with strict stdout/stderr isolation."""
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            proc = subprocess.run(
                [*cmd, "usage", "token-plan", "--output", "json"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self._bailian_timeout,
                creationflags=creation_flags,
            )
        except subprocess.TimeoutExpired:
            return None, "timeout", f"百炼 CLI 执行超时({self._bailian_timeout:g}s)"
        except PermissionError as exc:
            return None, "acl_error", f"百炼 CLI 权限受阻({_sanitize_probe_text(str(exc), 80)})"
        except OSError as exc:
            if getattr(exc, "winerror", None) == 5:
                return None, "acl_error", "百炼 CLI 或 OAuth 会话目录拒绝访问(ACL)"
            return None, "cli_error", f"百炼 CLI 启动失败({_sanitize_probe_text(type(exc).__name__, 40)})"

        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        if proc.returncode != 0:
            err_kind, err_msg = _summarize_bailian_error(stdout, stderr, proc.returncode)
            return None, err_kind, err_msg

        # Strict stdout/stderr isolation: stderr may contain UPDATE_AVAILABLE JSON warnings.
        payload = _extract_json_object(stdout)
        if not isinstance(payload, dict):
            # Only treat non-JSON stdout as CLI error (never parse stderr as quota data)
            err_kind, err_msg = _summarize_bailian_error("", stderr, proc.returncode)
            if err_kind in ("acl_error", "auth_missing", "oauth_expired", "oauth_relogin_required"):
                return None, err_kind, err_msg
            return None, "parse_error", "百炼 CLI 未返回有效 JSON 配额数据"

        if payload.get("error"):
            err_kind, err_msg = _summarize_bailian_error(stdout, stderr, proc.returncode)
            return None, err_kind, err_msg

        if payload.get("hasQuotaData") is False:
            return None, "no_quota_data", "百炼 CLI 返回 hasQuotaData=false（暂无月度配额数据）"

        pct_raw = payload.get("per1MonthPercentage")
        if isinstance(pct_raw, bool) or not isinstance(pct_raw, (int, float)) or not math.isfinite(float(pct_raw)):
            return None, "parse_error", "百炼 CLI 返回缺少有效的 per1MonthPercentage"

        reset_ms = payload.get("per1MonthResetTime")
        reset_s: str | None = None
        if reset_ms is not None:
            if isinstance(reset_ms, bool) or not isinstance(reset_ms, (int, float)) or not math.isfinite(float(reset_ms)) or float(reset_ms) <= 0:
                return None, "parse_error", "百炼 CLI 返回无效的 per1MonthResetTime"
            try:
                reset_dt = datetime.fromtimestamp(float(reset_ms) / 1000.0, tz=timezone.utc)
                reset_s = format_utc(reset_dt)
            except (OSError, OverflowError, ValueError):
                return None, "parse_error", "百炼 CLI 返回越界的 per1MonthResetTime"

        # RAW percentage: do not clamp out-of-range ratios; quota_evidence adjudicates anomalies.
        used_pct = round(float(pct_raw) * 100.0, 2)
        rem_pct = round(100.0 - used_pct, 2)
        return (
            {
                "used_value": used_pct,
                "remaining_value": rem_pct,
                "resets_at": reset_s,
                "raw_percentage": float(pct_raw),
                "has_quota_data": bool(payload.get("hasQuotaData", True)),
            },
            "ok",
            "",
        )

    def _refresh_bailian_token_plan_sync(self, now_s: str, target_acct: str) -> tuple[list[QuotaSnapshotIn], str]:
        now_mono = time.monotonic()
        cmd = self._find_bailian_command()
        if not cmd:
            warn_snap = self._build_bailian_warning_snapshot(
                target_acct,
                now_s,
                "not_installed",
                "未找到 bl CLI 可执行文件",
            )
            snaps = [warn_snap]
            status = "empty_or_error"
            self._record_cli_state_error("bailian_token_plan", now_s, "not_installed", "未找到 bl CLI 可执行文件")
            with self._bailian_lock:
                self._bailian_cache = (now_mono, self._bailian_error_ttl, [s.model_copy(deep=True) for s in snaps], status)
            return snaps, status

        item, err_kind, err_msg = self._run_bailian_once(cmd)
        # Single safe retry when Bailian CLI reports a transient/expired OAuth console session (never retry ACL or missing login).
        retried = False
        if item is None and err_kind == "oauth_expired":
            retried = True
            item, err_kind, err_msg = self._run_bailian_once(cmd)

        if item is not None:
            snap = QuotaSnapshotIn(
                account_id=target_acct,
                window_name="monthly_quota",
                used_value=item["used_value"],
                limit_value=100.0,
                remaining_value=item["remaining_value"],
                unit="percent",
                resets_at=item["resets_at"],
                source_kind="exact_api",
                observed_at=now_s,
                extra={
                    "raw_percentage": item["raw_percentage"],
                    "has_quota_data": item["has_quota_data"],
                    "source_cli": "bl usage token-plan --output json",
                    "oauth_retried": retried,
                    "stale": False,
                },
            )
            snaps = [snap]
            valid_snaps, invalid_reasons = self._validate_snaps_before_cache("bailian_token_plan", snaps)
            if not invalid_reasons:
                status = "ok"
                ttl = self._bailian_cache_ttl
                self._record_cli_state_success("bailian_token_plan", valid_snaps, now_s, clear_error=True)
            else:
                inv_msg = "; ".join(invalid_reasons) or "百炼 CLI 返回异常证据状态"
                log_event(f"[quota-poller] bailian CLI returned invalid snapshot (cache preserved): {_sanitize_probe_text(inv_msg, 120)}", level=30)
                good_snaps = self._record_cli_state_error("bailian_token_plan", now_s, "invalid_reading", inv_msg)
                snap.extra["stale"] = True
                if good_snaps:
                    snap.extra["last_good_observed_at"] = good_snaps[0].observed_at
                status = "stale" if (self._async_cli_refresh and good_snaps) else "empty_or_error"
                ttl = self._bailian_error_ttl
                stale_copies = [s.model_copy(deep=True) for s in good_snaps]
                for sc in stale_copies:
                    sc.extra["stale"] = True
                    sc.extra["last_error_kind"] = "invalid_reading"
                    sc.extra["last_error_at"] = now_s
                with self._bailian_lock:
                    self._bailian_cache = (time.monotonic(), ttl, stale_copies, status)
                return snaps, status
        else:
            final_kind = err_kind or "cli_error"
            final_msg = err_msg or "百炼 CLI 查询失败"
            log_event(f"[quota-poller] bailian CLI probe warning ({final_kind}): {_sanitize_probe_text(final_msg, 120)}", level=30)
            good_snaps = self._record_cli_state_error("bailian_token_plan", now_s, final_kind, final_msg)
            warn_snap = self._build_bailian_warning_snapshot(
                target_acct,
                now_s,
                final_kind,
                final_msg,
            )
            if retried:
                warn_snap.extra["oauth_retried"] = True
            warn_snap.extra["stale"] = True
            if good_snaps:
                warn_snap.extra["last_good_observed_at"] = good_snaps[0].observed_at
            # Preserve the warning snapshot contract for quota_evidence/aggregator while
            # _cli_probe_state keeps _last_good_snaps and exact last-good observed_at untouched.
            snaps = [warn_snap]
            status = "stale" if (self._async_cli_refresh and good_snaps) else "empty_or_error"
            ttl = self._bailian_error_ttl

        with self._bailian_lock:
            self._bailian_cache = (time.monotonic(), ttl, [s.model_copy(deep=True) for s in snaps], status)
        return snaps, status

    def _poll_bailian_token_plan_cli(
        self,
        now_s: str,
        account_id: str | None = None,
        *,
        allow_async: bool = False,
    ) -> tuple[list[QuotaSnapshotIn], str]:
        """Poll official Bailian CLI with TTL cache, single OAuth-expiry retry, stale tracking, and optional async refresh."""
        target_acct = account_id or self._resolve_bailian_account()
        if not target_acct:
            return [], "unconfigured"

        now_mono = time.monotonic()
        with self._bailian_lock:
            if self._bailian_cache is not None:
                cached_at, ttl_s, cached_snaps, cached_status = self._bailian_cache
                if (now_mono - cached_at) < ttl_s:
                    return [s.model_copy(deep=True) for s in cached_snaps], cached_status

        if allow_async and self._async_cli_refresh:
            spawned = self._spawn_cli_refresh(
                "bailian_token_plan",
                lambda: self._refresh_bailian_token_plan_sync(format_utc(datetime.now(timezone.utc)), target_acct),
            )
            with self._cli_state_lock:
                is_running = bool(self._cli_refreshing.get("bailian_token_plan", False))
            if not spawned and not is_running:
                return [], "empty_or_error"
            return [], "refreshing"

        return self._refresh_bailian_token_plan_sync(now_s, target_acct)

    @staticmethod
    def _annotate_evidence(snap: QuotaSnapshotIn) -> QuotaSnapshotIn:
        """Standalone boundary adjudication for producers without prev/peer context.

        Preserves any history-aware non-stable verdict already recorded by
        _validate_snaps_before_cache(). Raw values stay intact for audit/DB ingest.
        """
        if snap.extra.get("evidence_state"):
            return snap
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
        if ag_acct:
            ag, ag_status = self._poll_antigravity_cli_with_status(now_s, account_id=ag_acct, allow_async=True)
            snaps.extend(ag)
            statuses["antigravity_cli"] = ag_status
        else:
            statuses["antigravity_cli"] = "unconfigured"

        bl_acct = self._resolve_bailian_account()
        if bl_acct:
            bl_snaps, bl_status = self._poll_bailian_token_plan_cli(now_s, account_id=bl_acct, allow_async=True)
            snaps.extend(bl_snaps)
            statuses["bailian_token_plan"] = bl_status
        else:
            statuses["bailian_token_plan"] = "unconfigured"

        for snap in snaps:
            self._annotate_evidence(snap)
        return snaps, statuses

    def poll_all(self) -> list[QuotaSnapshotIn]:
        snaps, _ = self.poll_all_with_status()
        return snaps

    def close(self) -> None:
        self._closed = True
        try:
            self._client.close()
        except Exception:
            pass
