"""Single source of truth for provider, agent, and quota-source metadata."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

# Canonical provider directory (modeled on session-insight provider-directory pattern):
# `query.reachable` distinguishes:
#   True  -> official balance/quota API or CLI exists (missing key/login is a user-configurable gap)
#   False -> provider has no public balance/quota endpoint (local consumption / budget estimate only)
PROVIDER_DIRECTORY: dict[str, dict[str, Any]] = {
    "openai": {
        "provider_id": "openai",
        "display_name": "OpenAI",
        "platform": "openai",
        "console_url": "https://platform.openai.com/settings/organization/billing/overview",
        "billing": "metered",
        "query": {
            "kind": "budget",
            "reachable": False,
            "via": "local_estimate",
            "note": "官方常规 API Key 无公开余额接口，按本地预算或赠金池估算",
        },
    },
    "openai-codex": {
        "provider_id": "openai-codex",
        "display_name": "Codex Subscription",
        "platform": "openai",
        "console_url": "https://chatgpt.com/codex/settings/usage",
        "billing": "subscription",
        "query": {
            "kind": "quota",
            "reachable": False,
            "via": "codex_embedded",
            "note": "从本地 Codex 会话日志自动同步剩余额度",
        },
    },
    "google": {
        "provider_id": "google",
        "display_name": "Google AI",
        "platform": "google",
        "console_url": "https://aistudio.google.com/app/usage",
        "billing": "metered",
        "query": {
            "kind": "budget",
            "reachable": False,
            "via": "local_estimate",
            "note": "Google AI Studio 官方无余额查询接口，按本地预算估算",
        },
    },
    "gemini": {
        "provider_id": "gemini",
        "display_name": "Gemini API",
        "platform": "google",
        "console_url": "https://aistudio.google.com/app/usage",
        "billing": "metered",
        "query": {
            "kind": "budget",
            "reachable": False,
            "via": "local_estimate",
            "note": "Google AI Studio 官方无余额查询接口，按本地预算估算",
        },
    },
    "antigravity": {
        "provider_id": "antigravity",
        "display_name": "Antigravity Plan",
        "platform": "google",
        "console_url": "https://one.google.com/settings",
        "billing": "subscription",
        "query": {
            "kind": "quota",
            "reachable": True,
            "via": "agy usage --json",
            "note": "自动读取已登录的 Antigravity 双池余量",
        },
    },
    "moonshot": {
        "provider_id": "moonshot",
        "display_name": "Moonshot Open Platform",
        "platform": "moonshot",
        "console_url": "https://platform.moonshot.cn/",
        "billing": "metered",
        "query": {
            "kind": "balance",
            "reachable": True,
            "via": "GET https://api.moonshot.cn/v1/users/me/balance",
            "note": "配置 Moonshot API 密钥后可自动查询实时余额",
        },
    },
    "kimi-coding": {
        "provider_id": "kimi-coding",
        "display_name": "Kimi Code Subscription",
        "platform": "moonshot",
        "console_url": "https://www.kimi.com/code",
        "billing": "subscription",
        "query": {
            "kind": "quota",
            "reachable": True,
            "via": "GET https://api.kimi.com/coding/v1/usages",
            "note": "本机登录 Kimi 或配置访问凭据后可自动同步额度",
        },
    },
    "deepseek": {
        "provider_id": "deepseek",
        "display_name": "DeepSeek API",
        "platform": "deepseek",
        "console_url": "https://platform.deepseek.com/usage",
        "billing": "metered",
        "query": {
            "kind": "balance",
            "reachable": True,
            "via": "GET https://api.deepseek.com/user/balance",
            "note": "配置 DeepSeek API 密钥后可自动查询实时余额",
        },
    },
    "anthropic": {
        "provider_id": "anthropic",
        "display_name": "Anthropic API",
        "platform": "anthropic",
        "console_url": "https://console.anthropic.com/settings/billing",
        "billing": "metered",
        "query": {
            "kind": "budget",
            "reachable": False,
            "via": "local_estimate",
            "note": "Anthropic 常规密钥无公开余额接口，按本地预算估算",
        },
    },
    "claude": {
        "provider_id": "claude",
        "display_name": "Claude Code Subscription",
        "platform": "anthropic",
        "console_url": "https://claude.ai/settings/billing",
        "billing": "subscription",
        "query": {
            "kind": "local",
            "reachable": False,
            "via": "local_estimate",
            "note": "官方无网页订阅配额公开 API，展示本地会话实耗或手动校准",
        },
    },
    "dashscope": {
        "provider_id": "dashscope",
        "display_name": "Alibaba Bailian (DashScope)",
        "platform": "alibaba",
        "console_url": "https://bailian.console.aliyun.com/",
        "billing": "metered",
        "query": {
            "kind": "budget",
            "reachable": False,
            "via": "local_estimate",
            "note": "阿里云百炼无免签余额查询接口，按本地预算估算",
        },
    },
    "dashscope-coding": {
        "provider_id": "dashscope-coding",
        "display_name": "Alibaba Bailian Token Plan",
        "platform": "alibaba",
        "console_url": "https://bailian.console.aliyun.com/",
        "billing": "subscription",
        "query": {
            "kind": "quota",
            "reachable": True,
            "via": "bl usage token-plan --output json",
            "note": "自动读取已登录的阿里云百炼 Token Plan 月度配额真值（不可用时回退月度预算估算）",
        },
    },
    "xai": {
        "provider_id": "xai",
        "display_name": "xAI Grok API",
        "platform": "xai",
        "console_url": "https://console.x.ai/",
        "billing": "metered",
        "query": {
            "kind": "budget",
            "reachable": False,
            "via": "local_estimate",
            "note": "常规推理密钥无余额查询接口，按本地预算估算",
        },
    },
    "minimax": {
        "provider_id": "minimax",
        "display_name": "MiniMax Open Platform",
        "platform": "minimax",
        "console_url": "https://platform.minimaxi.com/",
        "billing": "metered",
        "query": {
            "kind": "budget",
            "reachable": False,
            "via": "local_estimate",
            "note": "官方暂未提供公共余额接口，按本地预算估算",
        },
    },
}

QUOTA_SOURCE_META: dict[str, dict[str, Any]] = {
    "deepseek_balance": {
        "provider": "deepseek",
        "reachable": True,
        "kind": "balance",
        "via": "GET https://api.deepseek.com/user/balance",
        "note": "暂未检测到 DeepSeek API 密钥，配置后可自动同步余额",
        "default_account_id": "deepseek-api",
    },
    "moonshot_balance": {
        "provider": "moonshot",
        "reachable": True,
        "kind": "balance",
        "via": "GET https://api.moonshot.cn/v1/users/me/balance",
        "note": "暂未检测到 Moonshot API 密钥，配置后可自动同步余额",
        "default_account_id": "moonshot-api",
    },
    "kimi_code_api": {
        "provider": "kimi-coding",
        "reachable": True,
        "kind": "quota",
        "via": "GET https://api.kimi.com/coding/v1/usages",
        "note": "暂未检测到 Kimi 授权凭据，登录后自动同步或点击「校准」手动更新",
        "default_account_id": "kimi-code-sub",
    },
    "antigravity_waterline": {
        "provider": "antigravity",
        "reachable": True,
        "kind": "quota",
        "via": "agy usage --json",
        "note": "暂未检测到本机 Antigravity 登录状态，可通过「校准」手动更新双池余量",
        "default_account_id": "antigravity-plan",
    },
    "bailian_token_plan_cli": {
        "provider": "dashscope-coding",
        "reachable": True,
        "kind": "quota",
        "via": "bl usage token-plan --output json",
        "note": "暂未检测到本机 bl 登录态或 ACL 受阻，暂按月度预算估算",
        "default_account_id": "dashscope-token-plan",
    },
    "codex_embedded": {
        "provider": "openai-codex",
        "reachable": False,
        "kind": "embedded_log",
        "via": "Codex session rate_limits",
        "note": "从本地 Codex 会话日志自动同步剩余额度",
        "default_account_id": "codex-pro",
    },
    "promo_credit": {
        "provider": "openai",
        "reachable": False,
        "kind": "credit_pool",
        "via": "config.credit_grants",
        "note": "按已配置的赠金额度与本地实际消耗逐笔抵扣",
        "default_account_id": "openai-api",
    },
    "budget_estimate": {
        "provider": "custom",
        "reachable": False,
        "kind": "budget",
        "via": "local_estimate",
        "note": "平台暂未开放余额查询，按月度预算与本地消耗估算",
        "default_account_id": None,
    },
    "historical_inactive": {
        "provider": "claude",
        "reachable": False,
        "kind": "historical",
        "via": "historical_archive",
        "note": "已归档的历史订阅周期",
        "default_account_id": None,
    },
}

AGENT_DIRECTORY: dict[str, dict[str, Any]] = {
    "codex": {
        "agent_id": "codex",
        "display_name": "Codex",
        "platform": "codex",
        "card_group": "codex",
        "card_label": "Codex",
        "default_account_id": "codex-pro",
        "default_billing": "subscription",
    },
    "antigravity": {
        "agent_id": "antigravity",
        "display_name": "Antigravity",
        "platform": "antigravity",
        "card_group": "antigravity",
        "card_label": "Antigravity",
        "default_account_id": "antigravity-plan",
        "default_billing": "subscription",
    },
    "kimi-work": {
        "agent_id": "kimi-work",
        "display_name": "Kimi Work",
        "platform": "kimi",
        "card_group": "kimi",
        "card_label": "Kimi",
        "default_account_id": "kimi-code-sub",
        "default_billing": "subscription",
    },
    "kimi-code": {
        "agent_id": "kimi-code",
        "display_name": "Kimi Code",
        "platform": "kimi",
        "card_group": "kimi",
        "card_label": "Kimi",
        "default_account_id": "kimi-code-sub",
        "default_billing": "subscription",
    },
    "hanako": {
        "agent_id": "hanako",
        "display_name": "Hanako",
        "platform": "hanako",
        "card_group": "hanako",
        "card_label": "Hanako",
        "default_account_id": None,
        "default_billing": "api",
    },
    "claude": {
        "agent_id": "claude",
        "display_name": "Claude Code",
        "platform": "claude",
        "card_group": "claude",
        "card_label": "Claude Code",
        "default_account_id": "claude-sub",
        "default_billing": "subscription",
    },
    "deepseek-dsh": {
        "agent_id": "deepseek-dsh",
        "display_name": "DeepSeek Harness (dsh)",
        "platform": "deepseek",
        "card_group": "deepseek-dsh",
        "card_label": "DeepSeek (dsh)",
        "default_account_id": "deepseek-api",
        "default_billing": "api",
    },
    "gemini-cli": {
        "agent_id": "gemini-cli",
        "display_name": "Gemini CLI",
        "platform": "google",
        "card_group": "gemini-cli",
        "card_label": "Gemini CLI",
        "default_account_id": "gemini-api",
        "default_billing": "api",
    },
    "opencode": {
        "agent_id": "opencode",
        "display_name": "OpenCode",
        "platform": "opencode",
        "card_group": "opencode",
        "card_label": "OpenCode",
        "default_account_id": None,
        "default_billing": "api",
    },
}

PROVIDER_ALIASES: dict[str, str] = {
    "openai-codex": "openai",
    "gemini": "google",
    "kimi-coding": "moonshot",
    "kimi-code": "moonshot",
    "dashscope": "alibaba",
    "dashscope-coding": "alibaba",
    "dashscope-token-plan": "alibaba",
    "xai-oauth": "xai",
    "minimax-cn": "minimax",
}


def normalize_provider_platform(provider: str | None) -> str:
    raw = (provider or "").strip().lower()
    return PROVIDER_ALIASES.get(raw, raw or "custom")


def get_provider_meta(provider_or_platform: str | None) -> dict[str, Any]:
    key = (provider_or_platform or "").strip().lower()
    if key in PROVIDER_DIRECTORY:
        return PROVIDER_DIRECTORY[key]
    norm = normalize_provider_platform(key)
    return PROVIDER_DIRECTORY.get(
        norm,
        {
            "provider_id": norm or "custom",
            "display_name": provider_or_platform or "Custom Provider",
            "platform": norm or "custom",
            "console_url": None,
            "billing": "metered",
            "query": {
                "kind": "budget",
                "reachable": False,
                "via": "local_estimate",
                "note": "无官方配额查询接口，按本地记录估算",
            },
        },
    )


def get_quota_source_meta(quota_source: str | None, platform: str | None = None) -> dict[str, Any]:
    qs = (quota_source or "budget_estimate").strip().lower()
    meta = QUOTA_SOURCE_META.get(qs)
    if meta and qs != "budget_estimate":
        return meta
    pmeta = get_provider_meta(platform)
    qinfo = pmeta.get("query") or {}
    return {
        "provider": pmeta.get("platform") or "custom",
        "reachable": bool(qinfo.get("reachable", False)),
        "kind": qinfo.get("kind") or "budget",
        "via": qinfo.get("via") or "local_estimate",
        "note": qinfo.get("note") or "基于本地记录估算",
        "default_account_id": None,
    }


def is_subscription_account_record(account: dict[str, Any]) -> bool:
    """Determine subscription status strictly from account configuration fields."""
    if not isinstance(account, dict):
        return False
    plan_type = str(account.get("plan_type") or "").strip().lower()
    billing_mode = str(account.get("billing_mode") or "").strip().lower()
    if plan_type in ("subscription", "pro", "google_ai_plan", "team", "enterprise", "max", "plus"):
        return True
    if plan_type == "payg":
        return False
    if billing_mode == "window_percent":
        return True
    return False


_INSTALLED_CACHE_LOCK = threading.Lock()
_INSTALLED_CACHE_TTL_SECONDS = 60.0
_INSTALLED_CACHE_ENTRY: tuple[tuple[str, ...], float, dict[str, bool]] | None = None


def clear_installed_agents_cache() -> None:
    global _INSTALLED_CACHE_ENTRY
    with _INSTALLED_CACHE_LOCK:
        _INSTALLED_CACHE_ENTRY = None


def detect_installed_agents(*, bypass_cache: bool = False) -> dict[str, bool]:
    """Detect which supported Agent data directories exist on the current machine (60s TTL cached)."""
    global _INSTALLED_CACHE_ENTRY
    env_key = (
        str(Path.home()),
        os.environ.get("CODEX_HOME", ""),
        os.environ.get("ANTIGRAVITY_HOME", ""),
        os.environ.get("KIMI_HOME", ""),
        os.environ.get("KIMI_CODE_HOME", ""),
        os.environ.get("HANA_HOME", ""),
        os.environ.get("CLAUDE_CONFIG_DIR", ""),
        os.environ.get("DSH_HOME", ""),
        os.environ.get("GEMINI_CLI_HOME", ""),
        os.environ.get("OPENCODE_DATA", ""),
        os.environ.get("XDG_DATA_HOME", ""),
        os.environ.get("LOCALAPPDATA", ""),
    )
    now_mono = time.monotonic()
    if not bypass_cache:
        with _INSTALLED_CACHE_LOCK:
            if (
                _INSTALLED_CACHE_ENTRY is not None
                and _INSTALLED_CACHE_ENTRY[0] == env_key
                and (now_mono - _INSTALLED_CACHE_ENTRY[1]) < _INSTALLED_CACHE_TTL_SECONDS
            ):
                return dict(_INSTALLED_CACHE_ENTRY[2])

    home = Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME") or (home / ".codex"))
    ag_home = Path(os.environ.get("ANTIGRAVITY_HOME") or (home / ".gemini" / "antigravity"))
    kimi_work_home = Path(os.environ.get("KIMI_HOME") or (home / ".kimi"))
    kimi_code_home = Path(os.environ.get("KIMI_CODE_HOME") or (home / ".kimi-code"))
    hana_home = Path(os.environ.get("HANA_HOME") or (home / ".hanako"))
    claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (home / ".claude"))
    dsh_home = Path(os.environ.get("DSH_HOME") or (home / ".dsh"))
    gcli_home = Path(os.environ.get("GEMINI_CLI_HOME") or (home / ".gemini"))
    opencode_candidates = []
    if os.environ.get("OPENCODE_DATA", "").strip():
        oc_p = Path(os.environ["OPENCODE_DATA"].strip())
        opencode_candidates.extend([oc_p, oc_p / "opencode.db", oc_p / "opencode" / "opencode.db"])
    if os.environ.get("XDG_DATA_HOME", "").strip():
        opencode_candidates.append(Path(os.environ["XDG_DATA_HOME"].strip()) / "opencode" / "opencode.db")
    opencode_candidates.append(home / ".local" / "share" / "opencode" / "opencode.db")
    if os.name == "nt" and os.environ.get("LOCALAPPDATA", "").strip():
        opencode_candidates.append(Path(os.environ["LOCALAPPDATA"].strip()) / "opencode" / "opencode.db")

    detected = {
        "codex": (codex_home / "sessions").is_dir() or (codex_home / "state_5.sqlite").is_file(),
        "antigravity": (ag_home / "brain").is_dir() or (ag_home / "conversations").is_dir(),
        "kimi": kimi_work_home.is_dir() or kimi_code_home.is_dir(),
        "kimi-work": (kimi_work_home / "sessions").is_dir(),
        "kimi-code": (kimi_code_home / "sessions").is_dir() or (kimi_code_home / "credentials").is_dir(),
        "hanako": hana_home.is_dir(),
        "claude": (claude_home / "projects").is_dir(),
        "deepseek-dsh": (dsh_home / "sessions").is_dir() or (dsh_home / "sessions.sqlite").is_file() or (dsh_home / "dsh.db").is_file(),
        "gemini-cli": (gcli_home / "tmp").is_dir() and any((gcli_home / "tmp").glob("*/chats")),
        "opencode": any(p.is_file() for p in opencode_candidates),
    }
    with _INSTALLED_CACHE_LOCK:
        _INSTALLED_CACHE_ENTRY = (env_key, now_mono, dict(detected))
    return detected


def export_provider_directory_summary(*, installed_agents: dict[str, bool] | None = None) -> dict[str, Any]:
    """Serializable provider & agent metadata for API consumers and UI hints."""
    installed = dict(installed_agents) if installed_agents is not None else detect_installed_agents()
    providers = {}
    for pid, meta in PROVIDER_DIRECTORY.items():
        q = meta.get("query") or {}
        providers[pid] = {
            "provider_id": meta["provider_id"],
            "display_name": meta["display_name"],
            "platform": meta["platform"],
            "console_url": meta.get("console_url"),
            "billing": meta.get("billing", "metered"),
            "reachable": bool(q.get("reachable", False)),
            "query_kind": q.get("kind"),
            "query_via": q.get("via"),
            "query_note": q.get("note"),
        }
    return {
        "providers": providers,
        "installed_agents": installed,
    }
