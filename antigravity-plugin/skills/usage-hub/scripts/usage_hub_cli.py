#!/usr/bin/env python3
"""Cross-agent CLI entry for Agent Usage Hub (summary / open / calibrate)."""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

HUB_URL = os.environ.get("AGENT_USAGE_HUB_URL", "http://127.0.0.1:8787").rstrip("/")


def _data_dir() -> Path:
    env = os.environ.get("AGENT_USAGE_HUB_DATA_DIR", "").strip()
    return Path(env) if env else (Path.home() / ".agent-usage-hub")


def _resolve_hub_app_dir() -> Path | None:
    env_dir = os.environ.get("AGENT_USAGE_HUB_APP_DIR", "").strip()
    if env_dir:
        p = Path(env_dir)
        if (p / "backend" / "app.py").is_file():
            return p
    # Check relative repo layout (e.g., running from repo or antigravity-plugin/skills/usage-hub/scripts)
    cur = Path(__file__).resolve()
    for parent in cur.parents:
        if (parent / "backend" / "app.py").is_file():
            return parent
    hint = _data_dir() / "hub_app_dir"
    if hint.is_file():
        try:
            p = Path(hint.read_text(encoding="utf-8").strip())
            if (p / "backend" / "app.py").is_file():
                return p
        except OSError:
            pass
    return None


def _resolve_access_token(explicit: str | None = None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    env_tok = os.environ.get("AGENT_USAGE_HUB_TOKEN", "").strip()
    if env_tok:
        return env_tok
    cfg_path = _data_dir() / "config.yaml"
    if cfg_path.is_file():
        try:
            import yaml  # optional dependency

            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            srv = raw.get("server") if isinstance(raw, dict) else {}
            if isinstance(srv, dict):
                return str(srv.get("access_token") or "").strip()
        except Exception:
            pass
    return ""


def _http_json(
    path: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: float = 8.0,
    token: str | None = None,
) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    tok = _resolve_access_token(token) if token is not None else _resolve_access_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{HUB_URL}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ensure_hub_running() -> bool:
    try:
        h = _http_json("/api/v1/health", timeout=1.8, token="")
        if h.get("ok"):
            return True
    except Exception:
        pass

    hub_dir = _resolve_hub_app_dir()
    if not hub_dir or not hub_dir.is_dir():
        return False
    runner = hub_dir / "run_hub_silent.pyw"
    pyw = shutil.which("pythonw.exe") or shutil.which("pythonw") or sys.executable
    cmd = [pyw, str(runner)] if runner.is_file() else [pyw, "-m", "backend.app"]
    flags = 0
    if os.name == "nt":
        flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    subprocess.Popen(cmd, cwd=str(hub_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    for _ in range(20):
        time.sleep(0.4)
        try:
            if _http_json("/api/v1/health", timeout=1.5, token="").get("ok"):
                return True
        except Exception:
            pass
    return False


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _shown(value: Any, suffix: str = "") -> str:
    return f"{value}{suffix}" if _number(value) else "未返回"


def _fmt_tok(n: int | float | None) -> str:
    if not _number(n):
        return "未返回"
    v = float(n)
    if v >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}B"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}K"
    return str(int(v))


def _resolve_period(period: str) -> tuple[str, str, str]:
    p = (period or "today").strip().lower()
    today = date.today()
    if p in ("all", "all_time", "alltime"):
        return "all", "all", "迄今为止"
    if p == "30d":
        return (today - timedelta(days=29)).isoformat(), today.isoformat(), "近30天"
    if p == "7d":
        return (today - timedelta(days=6)).isoformat(), today.isoformat(), "近7天"
    if p == "yesterday":
        y = (today - timedelta(days=1)).isoformat()
        return y, y, "昨日"
    t = today.isoformat()
    return t, t, "今日"


def cmd_summary(period: str, as_json: bool, token: str | None = None) -> int:
    if not ensure_hub_running():
        print(f"ERROR: Agent Usage Hub 未能启动 ({HUB_URL})", file=sys.stderr)
        return 1
    s_date, e_date, label = _resolve_period(period)
    try:
        ov = _http_json(f"/api/v1/overview?start_date={s_date}&end_date={e_date}", timeout=12.0, token=token)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            print("ERROR: 鉴权失败 (401)，请传入 --token 或设置 AGENT_USAGE_HUB_TOKEN。", file=sys.stderr)
            return 1
        raise
    if as_json:
        print(json.dumps(ov, ensure_ascii=False, indent=2))
        return 0

    fx = ov.get("exchange_rate_cny_per_usd")
    kpi, ca, rng = (ov.get(key) or {} for key in ("kpi", "cost_analysis", "range"))

    def money(key: str) -> str:
        usd = ca.get(key)
        if not _number(usd):
            return "未返回"
        if not _number(fx) or fx <= 0:
            return f"USD {usd:.2f}"
        return f"¥{usd * fx:.2f}"

    print(f"Agent Usage Hub · {label}  {rng.get('start_date') or '未返回'} 至 {rng.get('end_date') or '未返回'}")
    print(f"数据时点  {ov.get('last_updated_at') or '未返回'}")
    print(f"运行任务 {_shown(kpi.get('running_tasks'))} ｜ 助手 {_shown(kpi.get('running_agents'))} ｜ "
          f"总 Token {_fmt_tok(kpi.get('total_tokens'))} ｜ 缓存命中 {_shown(kpi.get('cache_hit_rate'), '%')}")
    print(f"现金实付 {money('total_cash_usd')} ｜ 固定订阅 {money('fixed_subscription_usd')} ｜ API 实付 {money('api_actual_usd')}")
    print(f"订阅等效 API 估算 {money('subscription_shadow_usd')} ｜ 倍数 {_shown(ca.get('overall_sub_roi_multiple'), 'x')} ｜ "
          f"估算净节省 {money('subscription_net_savings_usd')}")

    print("\n[各 Agent 消耗]")
    for ag in ov.get("agents") or []:
        pools = [f"{pool.get('pool') or '未返回'} {_fmt_tok(pool.get('tokens'))} ({_shown(pool.get('share_pct'), '%')})"
                 for pool in ag.get("model_pools") or []]
        print(f"- {ag.get('display_name') or '未返回'} [{ag.get('status') or '未返回'}] "
              f"{_fmt_tok(ag.get('period_tokens'))} (今日 {_fmt_tok(ag.get('today_tokens'))}) "
              f"命中 {_shown(ag.get('cache_hit_rate'), '%')} " + " | ".join(pools))

    print("\n[关键账户额度]")
    if not ov.get("quotas"):
        print("未返回")
    for q in ov.get("quotas") or []:
        if q.get("subscription_status") == "cancelled":
            continue
        win_parts = []
        for window in q.get("windows") or []:
            name, unit = window.get("window_name"), window.get("unit")
            estimate = "估算 " if "estimat" in str(window.get("source_kind")).lower() else ""
            if unit == "percent":
                label = "剩余 " + _shown(window.get("remaining_value"), "%")
            elif unit in ("cny", "usd"):
                balance = name == "cash_balance"
                value = window.get("remaining_value" if balance else "used_value")
                symbol = "¥" if unit == "cny" else "$"
                label = ("剩余 " if balance else "本月已用 ") + (f"{symbol}{value:.2f}" if _number(value) else "未返回")
            elif unit == "tokens":
                label = "用量 " + _fmt_tok(window.get("used_value"))
            else:
                label = "未返回"
            win_parts.append(f"{name or '未返回'} {estimate}{label}")
        print(f"- {q.get('display_name') or '未返回'} " + (" | ".join(win_parts) or "未返回"))
    print(f"\n看板地址: {HUB_URL}/")
    return 0


def cmd_advice(task_kind: str, as_json: bool, token: str | None = None) -> int:
    if not ensure_hub_running():
        print(f"ERROR: Agent Usage Hub 未能启动 ({HUB_URL})", file=sys.stderr)
        return 1
    kind = quote(str(task_kind or "general").strip() or "general")
    try:
        advice = _http_json(f"/api/v1/quotas/advice?task_kind={kind}", timeout=12.0, token=token)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            print(f"ERROR: 鉴权失败 ({exc.code})，请传入 --token 或设置 AGENT_USAGE_HUB_TOKEN。", file=sys.stderr)
            return 1
        if exc.code == 404:
            print("ERROR: 当前后端未提供 /api/v1/quotas/advice 端点（需 v2.0.0 及以上后端）。", file=sys.stderr)
            return 1
        raise
    if as_json:
        print(json.dumps(advice, ensure_ascii=False, indent=2))
        return 0

    print(advice.get("summary_text") or "未返回配额摘要。")
    pools = advice.get("pools") or []
    if pools:
        print("\n[关键池余量与重置倒计时]")
        for p in pools:
            pct = p.get("remaining_pct")
            pct_s = f"{pct}%" if _number(pct) else "未知"
            rem = p.get("remaining_value")
            unit = str(p.get("unit") or "")
            val_s = f"{rem} {unit}".strip() if _number(rem) else "余量未知"
            rh = p.get("reset_in_hours")
            reset_s = f"{rh:.1f}h 后重置" if _number(rh) else "无重置窗"
            name = p.get("display_name") or p.get("account_id") or "未知账户"
            extra = ""
            if p.get("next_expires_at"):
                extra = f" | 下一笔赠金到期 {p['next_expires_at']}"
            print(
                f"- {name}: 剩余 {pct_s} ({val_s}) | {reset_s} | "
                f"{p.get('confidence_tier')}/{p.get('evidence_state')} | 风险 {p.get('risk_level')}{extra}"
            )
    recs = advice.get("recommendations") or []
    if recs:
        print("\n[推荐排序]")
        for r in recs:
            codes = ", ".join(r.get("reason_codes") or [])
            print(f"{r.get('rank')}. {r.get('account_id')} ({r.get('risk_level')}) [{codes}] {r.get('summary')}")
    return 0


def cmd_open() -> int:
    if not ensure_hub_running():
        print(f"ERROR: Agent Usage Hub 未能启动 ({HUB_URL})", file=sys.stderr)
        return 1
    webbrowser.open(f"{HUB_URL}/")
    print(f"已打开看板: {HUB_URL}/")
    return 0


def cmd_calibrate(
    account: str,
    window: str,
    remaining: float | None,
    used: float | None,
    resets_at: str | None,
    token: str | None = None,
) -> int:
    def instant(text: str) -> datetime:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if value.utcoffset() is None or ("T" not in text and " " not in text):
            raise ValueError("missing time zone or time")
        return value.astimezone(timezone.utc)

    value = remaining if remaining is not None else used
    if (not account.strip() or not window.strip() or (remaining is None) == (used is None)
            or not _number(value) or not 0 <= value <= 100):
        print("请指定账户与窗口，剩余或已用百分比恰填一项，限 0 至 100。", file=sys.stderr)
        return 2
    try:
        reset = instant(resets_at) if resets_at is not None else None
    except (ValueError, OverflowError):
        print("重置时间需包含有效日期、时间和时区。", file=sys.stderr)
        return 2
    if not ensure_hub_running():
        print("无法连接用量服务。", file=sys.stderr)
        return 1
    body = {"account_id": account, "window_name": window,
            ("remaining_percent" if remaining is not None else "used_percent"): value}
    if reset is not None:
        body["resets_at"] = reset.isoformat()
    try:
        sent_at = datetime.now(timezone.utc).replace(microsecond=0)
        res = _http_json("/api/v1/quotas/calibrate", method="POST", body=body, token=token)
        response = _http_json("/api/v1/quotas?start_date=all&end_date=all", token=token)
        matches = [w for q in response["quotas"] if q.get("account_id") == account
                   for w in q["windows"] if w.get("window_name") == window]
        if len(matches) == 1 and res.get("ok") is True:
            current = matches[0]
            expected_used = round(100 - remaining, 2) if remaining is not None else used
            fields = [("used_value", round(expected_used, 4)), ("remaining_value", round(100 - expected_used, 2))]
            returned_reset = instant(current["resets_at"]) if current.get("resets_at") else None
            if (current.get("unit") == "percent" and current.get("source_kind") == "cli_calibrated"
                    and instant(current["observed_at"]) >= sent_at and returned_reset == reset
                    and all(_number(current.get(k)) and math.isclose(current[k], v, abs_tol=1e-7) for k, v in fields)):
                print("校准成功，已回读原账户与窗口。")
                return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        pass
    print("校准待核实。回执或窗口未能唯一确认，请先只读核对，勿重复提交。", file=sys.stderr)
    return 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Agent Usage Hub CLI")
    parser.add_argument("--token", default=None, help="Optional access_token (or set AGENT_USAGE_HUB_TOKEN)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sum = sub.add_parser("summary", help="Print real-time multi-Agent usage summary")
    p_sum.add_argument("--period", default="today", choices=["today", "yesterday", "7d", "30d", "all"])
    p_sum.add_argument("--json", action="store_true")

    sub.add_parser("open", help="Ensure hub is running and open dashboard in browser")

    p_cal = sub.add_parser("calibrate", help="Calibrate remaining/used percentage for a quota window")
    p_cal.add_argument("--account", required=True)
    p_cal.add_argument("--window", default="7d_gemini")
    p_cal.add_argument("--remaining", type=float, default=None)
    p_cal.add_argument("--used", type=float, default=None)
    p_cal.add_argument("--resets-at", default=None)

    p_adv = sub.add_parser("advice", help="Read-only quota advice: pool headroom, resets, grant expiries, peak/off-peak ranking")
    p_adv.add_argument("--task-kind", default="general", help="Optional generic task label (default: general)")
    p_adv.add_argument("--json", action="store_true")

    args = parser.parse_args()
    if args.cmd == "summary":
        return cmd_summary(args.period, args.json, token=args.token)
    if args.cmd == "open":
        return cmd_open()
    if args.cmd == "calibrate":
        return cmd_calibrate(args.account, args.window, args.remaining, args.used, args.resets_at, token=args.token)
    if args.cmd == "advice":
        return cmd_advice(args.task_kind, args.json, token=args.token)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
