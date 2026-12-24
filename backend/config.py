"""Configuration, path discovery, and timezone utilities for Agent Usage Hub."""
from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

APP_ROOT = Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    """Runtime data directory (kept outside cloud-sync directories to prevent SQLite sync locks)."""
    env = os.environ.get("AGENT_USAGE_HUB_DATA_DIR", "").strip()
    base = Path(env) if env else (Path.home() / ".agent-usage-hub")
    base.mkdir(parents=True, exist_ok=True)
    return base


def _apply_safe_config_defaults_in_memory(current: dict[str, Any]) -> dict[str, Any]:
    """Non-destructively enrich missing safe metadata in memory ONLY (never mutates existing disk YAML)."""
    default_cfg_path = APP_ROOT / "config.default.yaml"
    if not default_cfg_path.exists():
        default_cfg_path = APP_ROOT / "config.example.yaml"
    if not default_cfg_path.exists():
        return current
    try:
        defaults = yaml.safe_load(default_cfg_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return current

    merged = dict(current)
    cur_coll = merged.get("collector")
    def_coll = defaults.get("collector")
    if isinstance(cur_coll, dict) and isinstance(def_coll, dict):
        if "codex_state_backfill_enabled" in def_coll and "codex_state_backfill_enabled" not in cur_coll:
            cur_coll = dict(cur_coll)
            cur_coll["codex_state_backfill_enabled"] = def_coll["codex_state_backfill_enabled"]
            merged["collector"] = cur_coll

    cur_accts = merged.get("accounts")
    def_accts = defaults.get("accounts")
    if isinstance(cur_accts, list) and isinstance(def_accts, list):
        by_def = {str(a.get("account_id")): a for a in def_accts if isinstance(a, dict) and a.get("account_id")}
        enriched_accts: list[Any] = []
        for ca in cur_accts:
            if not isinstance(ca, dict):
                enriched_accts.append(ca)
                continue
            item = dict(ca)
            aid = str(item.get("account_id") or "")
            da = by_def.get(aid)
            if da and "console_url" in da and "console_url" not in item:
                item["console_url"] = da["console_url"]
            enriched_accts.append(item)
        merged["accounts"] = enriched_accts
    return merged


def merge_pricing_defaults_in_memory(current: dict[str, Any]) -> dict[str, Any]:
    """Non-destructively fill missing default models/aliases/windows/FX in memory ONLY (never mutates disk YAML)."""
    default_pricing_path = APP_ROOT / "pricing.default.yaml"
    if not default_pricing_path.exists():
        return current
    try:
        defaults = yaml.safe_load(default_pricing_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return current

    merged = dict(current)
    if "exchange_rate_aud_per_usd" not in merged and "exchange_rate_aud_per_usd" in defaults:
        merged["exchange_rate_aud_per_usd"] = defaults["exchange_rate_aud_per_usd"]

    for section in ("default_context_windows", "canonical_aliases", "models", "pricing_sources"):
        def_map = defaults.get(section)
        if not isinstance(def_map, dict):
            continue
        cur_map = dict(merged.get(section) or {}) if isinstance(merged.get(section), dict) else {}
        for k, v in def_map.items():
            if k not in cur_map:
                cur_map[k] = v
        merged[section] = cur_map
    return merged


def ensure_runtime_files(data_dir: Path | None = None) -> tuple[Path, Path, Path]:
    """Ensure config.yaml, pricing.yaml, and SQLite path exist in data_dir without rewriting existing files."""
    root = data_dir or get_data_dir()
    root.mkdir(parents=True, exist_ok=True)
    cfg_path = root / "config.yaml"
    pricing_path = root / "pricing.yaml"
    db_path = root / "usage_hub.sqlite"

    if not cfg_path.exists():
        default_cfg = APP_ROOT / "config.default.yaml"
        if not default_cfg.exists():
            default_cfg = APP_ROOT / "config.example.yaml"
        if default_cfg.exists():
            shutil.copy2(default_cfg, cfg_path)
        else:
            cfg_path.write_text("server:\n  host: 127.0.0.1\n  port: 8787\n", encoding="utf-8")

    if not pricing_path.exists():
        default_pricing = APP_ROOT / "pricing.default.yaml"
        if default_pricing.exists():
            shutil.copy2(default_pricing, pricing_path)
        else:
            pricing_path.write_text("exchange_rate_cny_per_usd: 7.25\nmodels: {}\n", encoding="utf-8")

    return cfg_path, pricing_path, db_path


def load_config(data_dir: Path | None = None) -> dict[str, Any]:
    cfg_path, _, _ = ensure_runtime_files(data_dir)
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid config.yaml root type: expected mapping, got {type(raw).__name__}")
    return _apply_safe_config_defaults_in_memory(raw)


def save_config(cfg: dict[str, Any], data_dir: Path | None = None) -> None:
    cfg_path, _, _ = ensure_runtime_files(data_dir)
    tmp = cfg_path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
    os.replace(tmp, cfg_path)


def get_zone(tz_name: str = "Asia/Shanghai") -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("Asia/Shanghai")


def parse_iso_utc(ts: str | int | float | datetime | None) -> datetime:
    """Parse ISO string, epoch sec/ms, or datetime into timezone-aware UTC datetime."""
    if ts is None:
        return datetime.now(timezone.utc)
    if isinstance(ts, datetime):
        return ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    if isinstance(ts, (int, float)):
        val = float(ts)
        if val > 1e12:  # milliseconds
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=timezone.utc)
    s = str(ts).strip()
    if not s:
        return datetime.now(timezone.utc)
    if s.isdigit():
        return parse_iso_utc(int(s))
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def to_local_date_hour(dt_utc: datetime, tz_name: str = "Asia/Shanghai") -> tuple[str, int]:
    local = dt_utc.astimezone(get_zone(tz_name))
    return local.strftime("%Y-%m-%d"), local.hour


def normalize_project_name(workspace_path: str | None) -> str:
    """Extract a clean human-readable project name from a workspace/cwd path."""
    if not workspace_path:
        return "未归类工作区"
    from urllib.parse import unquote
    cleaned = str(workspace_path).strip().strip('[]" ').rstrip("\\/")
    if not cleaned:
        return "未归类工作区"
    # Strip file:// prefix and decode URL percent-encoding if present
    if cleaned.lower().startswith("file:///"):
        cleaned = cleaned[8:]
    if "%" in cleaned:
        cleaned = unquote(cleaned)
    cleaned = cleaned.strip('[]" ').rstrip("\\/")
    if cleaned.startswith("/") and len(cleaned) >= 3 and cleaned[1] == ":" and cleaned[2] in ("/", "\\"):
        cleaned = cleaned[1:]
    parts = [part for part in cleaned.replace("\\", "/").split("/") if part and not part.endswith(":")]
    if not parts:
        return "未归类工作区"
    name = parts[-1]
    # Normalize common user desktop aliases
    if name.lower() in ("桌面", "desktop"):
        return "桌面工作区"
    if len(parts) >= 2 and name.lower() in ("store", "workspace", "home"):
        return f"{parts[-2]}/{name}"
    return name
