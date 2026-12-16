"""Antigravity MCP App server for Agent Usage Hub (global sidebar + aux pane + chat summary tool)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

APP_URI = "ui://agent-usage-hub/dashboard.html"
HUB_URL = os.environ.get("AGENT_USAGE_HUB_URL", "http://127.0.0.1:8787").rstrip("/")
HTML_PATH = Path(os.environ.get("USAGE_HUB_APP_HTML", str(Path(__file__).resolve().parent / "dashboard.html")))

mcp = FastMCP("agent-usage-hub")


def _data_dir() -> Path:
    env = os.environ.get("AGENT_USAGE_HUB_DATA_DIR", "").strip()
    return Path(env) if env else (Path.home() / ".agent-usage-hub")


def _resolve_hub_app_dir() -> Path | None:
    env_dir = os.environ.get("AGENT_USAGE_HUB_APP_DIR", "").strip()
    if env_dir:
        p = Path(env_dir)
        if (p / "backend" / "app.py").is_file():
            return p
    repo_candidate = Path(__file__).resolve().parents[2]
    if (repo_candidate / "backend" / "app.py").is_file():
        return repo_candidate
    hint_file = _data_dir() / "hub_app_dir"
    if hint_file.is_file():
        try:
            p = Path(hint_file.read_text(encoding="utf-8").strip())
            if (p / "backend" / "app.py").is_file():
                return p
        except OSError:
            pass
    return None


def _resolve_access_token() -> str:
    env_tok = os.environ.get("AGENT_USAGE_HUB_TOKEN", "").strip()
    if env_tok:
        return env_tok
    cfg_path = _data_dir() / "config.yaml"
    if cfg_path.is_file():
        try:
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            srv = raw.get("server") if isinstance(raw, dict) else {}
            if isinstance(srv, dict):
                return str(srv.get("access_token") or "").strip()
        except Exception:
            pass
    return ""


def _http_get_json(path: str, timeout: float = 5.0, token: str | None = None) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    tok = token if token is not None else _resolve_access_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(f"{HUB_URL}{path}", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _check_health(timeout: float = 1.8) -> dict[str, Any] | None:
    try:
        return _http_get_json("/api/v1/health", timeout=timeout, token="")
    except Exception:
        return None


def _ensure_running() -> dict[str, Any]:
    health = _check_health()
    if health and health.get("ok"):
        return {"ok": True, "url": HUB_URL, "started": False, "health": health}

    hub_dir = _resolve_hub_app_dir()
    if not hub_dir:
        return {
            "ok": False,
            "url": HUB_URL,
            "started": False,
            "error": "Hub directory not found. Set AGENT_USAGE_HUB_APP_DIR or start backend.app manually.",
        }

    pyw = shutil.which("pythonw.exe") or shutil.which("pythonw") or sys.executable or shutil.which("python.exe") or shutil.which("python")
    if not pyw:
        return {"ok": False, "url": HUB_URL, "started": False, "error": "python executable not found"}

    creation_flags = 0
    if os.name == "nt":
        creation_flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    try:
        subprocess.Popen(
            [pyw, "-m", "backend.app"],
            cwd=str(hub_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creation_flags,
            close_fds=True,
        )
    except Exception as exc:
        return {"ok": False, "url": HUB_URL, "started": False, "error": str(exc)}

    for _ in range(20):
        time.sleep(0.4)
        health = _check_health(timeout=1.2)
        if health and health.get("ok"):
            return {"ok": True, "url": HUB_URL, "started": True, "health": health}

    return {"ok": False, "url": HUB_URL, "started": True, "error": "Service started but /api/v1/health did not respond in time"}


def _fmt_tok(n: int | float) -> str:
    v = float(n or 0)
    if v >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}B"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}K"
    return str(int(v))


def _resolve_period_params(period: str) -> tuple[str, str, str]:
    p = (period or "today").strip().lower()
    today = date.today()
    if p in ("all", "all_time", "alltime", "迄今", "迄今为止"):
        return "all", "all", "迄今为止"
    if p in ("30d", "month", "30天"):
        return (today - timedelta(days=29)).isoformat(), today.isoformat(), "近30天"
    if p in ("7d", "week", "7天"):
        return (today - timedelta(days=6)).isoformat(), today.isoformat(), "近7天"
    if p in ("yesterday", "昨日"):
        y = (today - timedelta(days=1)).isoformat()
        return y, y, "昨日"
    t = today.isoformat()
    return t, t, "今日"


def _build_summary_text(ov: dict[str, Any], label: str) -> str:
    fx = float(ov.get("exchange_rate_cny_per_usd") or 7.25)
    kpi = ov.get("kpi") or {}
    ca = ov.get("cost_analysis") or {}
    lines = [
        f"Agent Usage Hub ({label} · {ov.get('range', {}).get('start_date')} ~ {ov.get('range', {}).get('end_date')}):",
        f"- 运行中: {kpi.get('running_tasks', 0)} 任务 ({kpi.get('running_agents', 0)} Agent) | 总 Token: {_fmt_tok(kpi.get('total_tokens', 0))} | 缓存命中: {kpi.get('cache_hit_rate', 0)}%",
        f"- 现金实付: ¥{float(ca.get('total_cash_usd', 0.0)) * fx:.2f} (固定订阅 ¥{float(ca.get('fixed_subscription_usd', 0.0)) * fx:.2f} + API ¥{float(ca.get('api_actual_usd', 0.0)) * fx:.2f}) | 订阅等效API: ¥{float(ca.get('subscription_shadow_usd', 0.0)) * fx:.2f}",
    ]
    if ca.get("overall_sub_roi_multiple") is not None:
        lines.append(
            f"- 订阅杠杆: {ca['overall_sub_roi_multiple']}x | 净省: ¥{float(ca.get('subscription_net_savings_usd', 0.0)) * fx:.2f}"
        )
    lines.append("- 各 Agent 消耗:")
    for ag in ov.get("agents") or []:
        if int(ag.get("period_tokens") or 0) <= 0 and ag.get("status") != "running":
            continue
        extra = ""
        if ag.get("model_pools"):
            extra = " [" + " / ".join(f"{mp['pool']} {_fmt_tok(mp['tokens'])}" for mp in ag["model_pools"]) + "]"
        lines.append(
            f"  * {ag['display_name']} ({ag['status']}): {_fmt_tok(ag.get('period_tokens', 0))} · 命中 {ag.get('cache_hit_rate', 0)}%{extra}"
        )
    lines.append(f"- 看板地址: {HUB_URL}/")
    return "\n".join(lines)


PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "用量看板"},
            {"type": "global", "title": "用量看板"},
        ]
    },
}

APP_ONLY_META = {
    "ui": {"visibility": ["app"]},
}

RESOURCE_META = {
    "ui": {
        "prefersBorder": False,
        "csp": {
            "frameDomains": [HUB_URL],
            "connectDomains": [HUB_URL],
        },
    }
}


@mcp.tool(
    name="open_usage_dashboard",
    title="用量看板",
    description="打开多 Agent 实时用量与成本看板（支持左侧栏全屏与右侧辅助面板实时查看 Codex、Antigravity、Kimi、Hanako、Claude）。",
    meta=PANE_META,
)
def open_usage_dashboard(period: str = "today") -> CallToolResult:
    st = _ensure_running()
    s_date, e_date, label = _resolve_period_params(period)
    payload: dict[str, Any] = {
        "ok": st["ok"],
        "url": HUB_URL,
        "period": period,
        "start_date": s_date,
        "end_date": e_date,
        "label": label,
        "error": st.get("error"),
    }
    if st["ok"]:
        summary_text = f"Agent Usage Hub 已就绪（{label} · {HUB_URL}/），看板页面正在加载最新数据。"
    else:
        summary_text = f"Agent Usage Hub 启动未就绪: {st.get('error')}"
    return CallToolResult(
        content=[TextContent(type="text", text=summary_text)],
        structuredContent=payload,
    )


@mcp.tool(
    name="get_usage_summary",
    title="查询多 Agent 用量汇总",
    description="读取 Agent Usage Hub 实时汇总：各 Agent 运行状态、Token 消耗、剩余额度、Antigravity Gemini/Claude 双池与订阅 vs API 实付对比。period 可选 today / yesterday / 7d / 30d / all。",
)
def get_usage_summary(period: str = "today") -> str:
    st = _ensure_running()
    if not st["ok"]:
        return f"Agent Usage Hub 未运行且自动启动失败: {st.get('error')}"
    s_date, e_date, label = _resolve_period_params(period)
    try:
        ov = _http_get_json(f"/api/v1/overview?start_date={s_date}&end_date={e_date}", timeout=10.0)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return "Agent Usage Hub 已启用 access_token 鉴权，请设置环境变量 AGENT_USAGE_HUB_TOKEN 或检查 ~/.agent-usage-hub/config.yaml。"
        return f"读取用量汇总失败: HTTP {exc.code}"
    return _build_summary_text(ov, label)


def _build_advice_text(advice: dict[str, Any]) -> str:
    lines = [str(advice.get("summary_text") or "未返回配额摘要。").rstrip()]
    pools = advice.get("pools") or []
    if pools:
        lines.append("")
        lines.append("[关键池余量与重置倒计时]")
        for p in pools[:6]:
            pct = p.get("remaining_pct")
            pct_s = f"{pct}%" if isinstance(pct, (int, float)) and not isinstance(pct, bool) else "未知"
            rem = p.get("remaining_value")
            unit = str(p.get("unit") or "")
            val_s = f"{rem} {unit}".strip() if isinstance(rem, (int, float)) and not isinstance(rem, bool) else "余量未知"
            rh = p.get("reset_in_hours")
            reset_s = f"{rh:.1f}h 后重置" if isinstance(rh, (int, float)) and not isinstance(rh, bool) else "无重置窗"
            name = p.get("display_name") or p.get("account_id") or "未知账户"
            lines.append(
                f"- {name}: 剩余 {pct_s} ({val_s}) | {reset_s} | "
                f"{p.get('confidence_tier')}/{p.get('evidence_state')} | 风险 {p.get('risk_level')}"
            )
    recs = advice.get("recommendations") or []
    pos = [r for r in recs if r.get("risk_level") in ("safe", "caution", "expiring_credit")][:3]
    if pos:
        lines.append("")
        lines.append("[推荐]")
        for r in pos:
            lines.append(f"{r.get('rank')}. {r.get('account_id')} ({r.get('risk_level')}): {r.get('summary')}")
    return "\n".join(lines)


@mcp.tool(
    name="get_quota_advice",
    title="查询配额建议",
    description="只读查询各额度池余量、重置倒计时、赠金到期与峰谷费率，并给出通用排序的可用池建议。task_kind 为可选任务标签（默认 general）。",
)
def get_quota_advice(task_kind: str = "general") -> str:
    st = _ensure_running()
    if not st["ok"]:
        return f"Agent Usage Hub 未运行且自动启动失败: {st.get('error')}"
    kind = quote(str(task_kind or "general").strip() or "general")
    try:
        advice = _http_get_json(f"/api/v1/quotas/advice?task_kind={kind}", timeout=10.0)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return (
                f"配额建议读取被拒绝（HTTP {exc.code}）：未鉴权或权限不足。"
                "请设置环境变量 AGENT_USAGE_HUB_TOKEN 或检查 ~/.agent-usage-hub/config.yaml 的 server.access_token。"
            )
        if exc.code == 404:
            return "当前后端未提供 /api/v1/quotas/advice 端点（需 v2.0.0 及以上后端）。"
        return f"读取配额建议失败: HTTP {exc.code}"
    except OSError as exc:
        return f"读取配额建议失败: {exc}"
    if not isinstance(advice, dict):
        return "配额建议返回格式异常（非 JSON 对象）。"
    return _build_advice_text(advice)


def _request_bootstrap_code(token: str, timeout: float = 3.0) -> str | None:
    """Exchange local Bearer token for a 60s single-use bootstrap code (never returns long-lived token to iframe/MCP)."""
    if not token:
        return None
    req = urllib.request.Request(
        f"{HUB_URL}/api/v1/auth/bootstrap",
        data=b"{}",
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            code = payload.get("bootstrap_code")
            return str(code).strip() if code else None
    except Exception:
        return None


@mcp.tool(
    name="ensure_hub_running",
    title="确保本地用量看板服务在线",
    description="App 内部调用：检查服务健康状态并在离线时静默拉起本地服务。",
    meta=APP_ONLY_META,
)
def ensure_hub_running() -> dict[str, Any]:
    st = _ensure_running()
    tok = _resolve_access_token()
    if tok and st.get("ok") and (st.get("health") or {}).get("auth_required"):
        code = _request_bootstrap_code(tok)
        if code:
            st["bootstrap_code"] = code
    return st


@mcp.resource(
    APP_URI,
    name="Agent Usage Hub Dashboard",
    description="Interactive multi-Agent real-time usage and cost dashboard.",
    mime_type="text/html;profile=mcp-app",
    meta=RESOURCE_META,
)
def dashboard_html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


if __name__ == "__main__":
    mcp.run(transport="stdio")
