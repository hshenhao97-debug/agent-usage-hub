"""Reusable multi-viewport Playwright UI & functional simulator for Agent Usage Hub.

Defaults to spinning up an isolated ephemeral FastAPI server seeded with synthetic fixture data so any
developer or CI runner can run full UI verification offline without local user history.
Pass `--url http://127.0.0.1:8787/` to audit an already running instance instead.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

VIEWPORTS = [
    ("desktop_1440", 1440, 900),
    ("tablet_1024", 1024, 768),
    ("mobile_portrait_390", 390, 844),
    ("mobile_portrait_412", 412, 915),
    ("mobile_landscape_844", 844, 390),
]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_synthetic_data(app, token: str = "") -> None:
    db = app.state.db
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    t1_iso = (now_dt - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_5h = (now_dt + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_7d = (now_dt + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    from backend.models import IngestBatchRequest

    batch = IngestBatchRequest.model_validate(
        {
            "tasks": [
                {
                    "task_id": "codex:syn_task_1",
                    "agent_id": "codex",
                    "title": "Build synthetic OSS dashboard view",
                    "project_name": "agent-usage-hub",
                    "workspace_path": "/workspace/agent-usage-hub",
                    "status": "completed",
                    "started_at": t1_iso,
                    "last_active_at": now_iso,
                },
                {
                    "task_id": "hanako:syn_task_2",
                    "agent_id": "hanako",
                    "title": "Audit API cost aggregation pipeline",
                    "project_name": "core-backend",
                    "workspace_path": "/workspace/core-backend",
                    "status": "running",
                    "started_at": t1_iso,
                    "last_active_at": now_iso,
                },
                {
                    "task_id": "antigravity:syn_task_3",
                    "agent_id": "antigravity",
                    "title": "Inspect responsive grid geometry",
                    "project_name": "agent-usage-hub",
                    "workspace_path": "/workspace/agent-usage-hub",
                    "status": "completed",
                    "started_at": t1_iso,
                    "last_active_at": now_iso,
                },
            ],
            "events": [
                {
                    "event_id": "codex:syn_ev_1",
                    "agent_id": "codex",
                    "task_id": "codex:syn_task_1",
                    "provider": "openai",
                    "model_raw": "gpt-6.2-sol",
                    "input_uncached": 18000,
                    "cache_read": 72000,
                    "output_total": 2400,
                    "duration_ms": 2200,
                    "occurred_at": t1_iso,
                },
                {
                    "event_id": "hanako:syn_ev_2",
                    "agent_id": "hanako",
                    "task_id": "hanako:syn_task_2",
                    "account_id": "minimax-api",
                    "provider": "minimax",
                    "model_raw": "MiniMax-M4",
                    "input_uncached": 12000,
                    "cache_read": 36000,
                    "output_total": 1600,
                    "duration_ms": 1800,
                    "occurred_at": now_iso,
                },
                {
                    "event_id": "antigravity:syn_ev_3",
                    "agent_id": "antigravity",
                    "task_id": "antigravity:syn_task_3",
                    "provider": "google",
                    "model_raw": "gemini-4-neon",
                    "input_uncached": 25000,
                    "cache_read": 100000,
                    "output_total": 3100,
                    "duration_ms": 2400,
                    "occurred_at": now_iso,
                },
            ],
            "quotas": [
                {
                    "account_id": "codex-pro",
                    "window_name": "5h",
                    "used_value": 12.0,
                    "limit_value": 100.0,
                    "remaining_value": 88.0,
                    "unit": "percent",
                    "resets_at": reset_5h,
                    "source_kind": "embedded_log",
                    "observed_at": now_iso,
                },
                {
                    "account_id": "antigravity-plan",
                    "window_name": "7d_gemini",
                    "used_value": 15.0,
                    "limit_value": 100.0,
                    "remaining_value": 85.0,
                    "unit": "percent",
                    "resets_at": reset_7d,
                    "source_kind": "cli_calibrated",
                    "observed_at": now_iso,
                },
            ],
        }
    )
    db.ingest_batch(batch)
    assert isinstance(token, str)


@contextmanager
def _ephemeral_server(access_token: str = ""):
    with tempfile.TemporaryDirectory(prefix="auh_ui_audit_") as tmp_str:
        data_dir = Path(tmp_str)
        cfg = yaml.safe_load((REPO_ROOT / "config.default.yaml").read_text(encoding="utf-8"))
        port = _pick_free_port()
        cfg["server"]["host"] = "127.0.0.1"
        cfg["server"]["port"] = port
        cfg["server"]["access_token"] = access_token
        (data_dir / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

        base_url = f"http://127.0.0.1:{port}/"
        try:
            import uvicorn
            from backend.app import create_app

            app = create_app(data_dir=data_dir, enable_collectors=False)
            _seed_synthetic_data(app, token=access_token)
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            for _ in range(50):
                try:
                    with urllib.request.urlopen(base_url + "api/v1/health", timeout=1.0) as resp:
                        if resp.status == 200:
                            break
                except Exception:
                    time.sleep(0.1)
            try:
                yield base_url
            finally:
                server.should_exit = True
                thread.join(timeout=5.0)
            return
        except ImportError:
            pass

        runner_code = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "from pathlib import Path; import uvicorn;"
            "from backend.app import create_app;"
            "from tests.ui_audit_playwright import _seed_synthetic_data;"
            "app = create_app(data_dir=Path(sys.argv[2]), enable_collectors=False);"
            "_seed_synthetic_data(app, token=sys.argv[4]);"
            "uvicorn.run(app, host='127.0.0.1', port=int(sys.argv[3]), log_level='warning', timeout_graceful_shutdown=1)"
        )
        candidates: list[list[str]] = []
        if shutil.which("py"):
            try:
                real_py = subprocess.check_output(
                    ["py", "-3.12", "-c", "import sys; print(sys.executable)"],
                    text=True,
                    timeout=5,
                ).strip()
                if real_py:
                    candidates.append([real_py])
            except Exception:
                candidates.append(["py", "-3.12"])
        candidates.extend([[sys.executable], ["python"], ["python3"]])

        proc = None
        for prefix in candidates:
            try:
                probe = subprocess.run([*prefix, "-c", "import fastapi, uvicorn"], capture_output=True, timeout=10)
                if probe.returncode == 0:
                    proc = subprocess.Popen(
                        [*prefix, "-c", runner_code, str(REPO_ROOT), str(data_dir), str(port), access_token],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    break
            except Exception:
                continue
        if proc is None:
            raise RuntimeError("No Python interpreter with fastapi + uvicorn found; pass --url to audit an existing Hub.")

        ready = False
        for _ in range(80):
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(base_url + "api/v1/health", timeout=1.0) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.15)
        try:
            if not ready:
                raise RuntimeError(f"Ephemeral Hub server failed to start on {base_url}")
            yield base_url
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def check_geometry(page, label: str) -> dict:
    info = page.evaluate(
        """() => {
            const doc = document.documentElement;
            const overflow = Math.max(0, doc.scrollWidth - doc.clientWidth);
            const canvases = Array.from(document.querySelectorAll('canvas')).map(c => {
                const r = c.getBoundingClientRect();
                return { w: Math.round(r.width), h: Math.round(r.height) };
            });
            const badButtons = [];
            for (const btn of document.querySelectorAll('header button')) {
                const r = btn.getBoundingClientRect();
                const txt = (btn.innerText || '').trim();
                if (r.width > 0 && r.height > 42 && txt.length > 0 && txt.length <= 12) {
                    badButtons.push({ txt, w: Math.round(r.width), h: Math.round(r.height) });
                }
            }
            const dateInputsVisible = Array.from(document.querySelectorAll('header input[type="date"]')).filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            }).length;
            return {
                scrollWidth: doc.scrollWidth,
                clientWidth: doc.clientWidth,
                overflow,
                canvasCount: canvases.length,
                nonZeroCanvases: canvases.filter(c => c.w > 40 && c.h > 40).length,
                badButtons,
                dateInputsVisible,
            };
        }"""
    )
    print(f"  [GEOM {label}] {json.dumps(info, ensure_ascii=False)}")
    assert info["overflow"] <= 2, f"Horizontal overflow on {label}: {info}"
    assert not info["badButtons"], f"Wrapped header buttons on {label}: {info['badButtons']}"
    return info


def run_auth_gate_audit(playwright, base_url: str, token: str, out_dir: Path) -> None:
    browser = playwright.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page_errors: list[str] = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))

    zh_url = f"{base_url}{'&' if '?' in base_url else '?'}lang=zh"
    page.goto(zh_url, wait_until="domcontentloaded")
    page.wait_for_selector("text=需要访问口令", timeout=10000)
    page.locator("input[placeholder='请输入访问口令']").fill("wrong-token")
    page.locator("button:has-text('解锁看板')").click()
    page.wait_for_timeout(400)
    assert page.locator("text=需要访问口令").count() == 1, "Invalid token must remain locked!"

    page.locator("input[placeholder='请输入访问口令']").fill(token)
    page.locator("button:has-text('解锁看板')").click()
    page.wait_for_selector("canvas", timeout=12000)
    page.wait_for_timeout(500)
    check_geometry(page, "auth_unlocked_1280")
    page.screenshot(path=str(out_dir / "auth_unlocked_1280.png"), full_page=False)
    assert not page_errors, f"Auth audit page errors: {page_errors}"
    ctx.close()
    browser.close()
    print("  [OK] Auth login modal verified with wrong-token rejection + Cookie unlock")


def run_audit(base_url: str, out_dir: Path) -> None:
    from playwright.sync_api import sync_playwright

    console_errors: list[str] = []
    page_errors: list[str] = []
    http_errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for vp_name, w, h in VIEWPORTS:
            print(f"\n=== VIEWPORT {vp_name} ({w}x{h}) ===")
            ctx = browser.new_context(viewport={"width": w, "height": h})
            page = ctx.new_page()
            page.on("console", lambda msg: console_errors.append(f"[{vp_name}] {msg.text}") if msg.type == "error" else None)
            page.on("pageerror", lambda exc: page_errors.append(f"[{vp_name}] {exc}"))
            page.on(
                "response",
                lambda resp: http_errors.append(f"[{vp_name}] {resp.status} {resp.url}")
                if resp.status >= 400 and "bad-date" not in resp.url
                else None,
            )

            # 1. Overview
            zh_url = f"{base_url}{'&' if '?' in base_url else '?'}lang=zh"
            page.goto(zh_url, wait_until="domcontentloaded")
            page.wait_for_selector("text=Agent Usage Hub", timeout=15000)
            page.wait_for_selector("canvas", timeout=15000)
            page.wait_for_timeout(900)
            g_ov = check_geometry(page, f"{vp_name}:overview")
            assert g_ov["nonZeroCanvases"] >= 2, f"Expected >=2 ECharts canvases on overview ({vp_name}): {g_ov}"
            if w >= 1024:
                assert g_ov["dateInputsVisible"] == 2, f"Expected visible header date inputs on {vp_name}: {g_ov}"
            page.screenshot(path=str(out_dir / f"{vp_name}_overview.png"), full_page=False)

            is_mobile_nav = w < 768

            # 2. Tasks view
            if is_mobile_nav:
                page.locator("nav.fixed button:has-text('任务')").click()
            else:
                page.locator("header nav button:has-text('任务')").click()
            page.wait_for_selector("text=专题任务包", timeout=12000)
            if not is_mobile_nav:
                page.wait_for_selector("tbody tr td:nth-child(2)", timeout=12000)
            page.wait_for_timeout(400)
            check_geometry(page, f"{vp_name}:tasks")
            page.screenshot(path=str(out_dir / f"{vp_name}_tasks.png"), full_page=False)

            # Open TaskDrawer & TaskBundleModal on desktop
            if vp_name == "desktop_1440":
                first_row = page.locator("tbody tr").first
                if first_row.count() > 0:
                    first_row.click()
                    page.wait_for_selector("text=逐轮调用明细", timeout=12000)
                    page.wait_for_timeout(400)
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(250)
                    assert page.locator("text=逐轮调用明细").count() == 0, "TaskDrawer did not close on Escape!"
                    print("  [OK] TaskDrawer opened & closed cleanly on Escape")

                page.locator("button:has-text('新建专题包')").click()
                page.wait_for_selector("text=动态关键词规则", timeout=8000)
                kw_in = page.locator("input[placeholder*='usage-hub']").first
                kw_in.fill("agent-usage-hub")
                page.wait_for_timeout(1200)
                check_geometry(page, f"{vp_name}:bundle_modal")
                page.screenshot(path=str(out_dir / f"{vp_name}_bundle_modal.png"), full_page=False)
                page.keyboard.press("Escape")
                page.wait_for_timeout(250)
                assert page.locator("text=动态关键词规则").count() == 0, "TaskBundleModal did not close on Escape!"
                print("  [OK] TaskBundleModal opened, analyzed & closed cleanly on Escape")

            # 3. Quotas & Cost view + Draft Isolation check
            if is_mobile_nav:
                page.locator("nav.fixed button:has-text('额度')").click()
            else:
                page.locator("header nav button:has-text('额度与成本')").click()
            page.wait_for_selector("text=订阅与 API 成本对比", timeout=12000)
            page.wait_for_selector("text=MiniMax 开放平台 API", timeout=12000)
            page.wait_for_timeout(700)
            check_geometry(page, f"{vp_name}:quotas")
            page.screenshot(path=str(out_dir / f"{vp_name}_quotas.png"), full_page=False)

            if vp_name == "desktop_1440":
                page.locator("button:has-text('设置月费与起止日期')").click()
                fee_input = page.locator("table input[type='number']").first
                fee_input.wait_for(state="visible", timeout=5000)
                fee_input.fill("777.77")
                req = urllib.request.Request(base_url + "api/v1/sync/now", method="POST", data=b"{}")
                with urllib.request.urlopen(req, timeout=20) as r:
                    assert r.status == 200
                page.wait_for_timeout(1200)
                val_after = fee_input.input_value()
                assert val_after == "777.77", f"Draft overwritten on live refresh! Got {val_after!r}"
                print("  [OK] QuotasCostView edit draft preserved across live SSE refresh (777.77 intact)")
                page.locator("button:has-text('取消编辑')").click()

            # 4. Diagnostics view
            if is_mobile_nav:
                page.locator("nav.fixed button:has-text('诊断')").click()
            else:
                page.locator("header nav button:has-text('诊断')").click()
            page.wait_for_selector("text=健康", timeout=12000)
            page.wait_for_timeout(700)
            check_geometry(page, f"{vp_name}:diagnostics")
            page.screenshot(path=str(out_dir / f"{vp_name}_diagnostics.png"), full_page=False)

            # 5. Mobile "More" menu -> Models route accessibility test
            if is_mobile_nav:
                page.locator("nav.fixed button:has-text('更多')").click()
                page.wait_for_selector("text=更多页面与日期范围", timeout=5000)
                page.screenshot(path=str(out_dir / f"{vp_name}_more_sheet.png"), full_page=False)
                page.locator("button:has-text('模型'):visible").first.click()
                page.wait_for_timeout(600)
                check_geometry(page, f"{vp_name}:models_via_more")
                print(f"  [OK] Mobile 'More' sheet -> Models view verified ({vp_name})")

            ctx.close()
        browser.close()

    assert not console_errors, f"Console errors detected: {console_errors}"
    assert not page_errors, f"Page errors detected: {page_errors}"
    assert not http_errors, f"HTTP errors detected: {http_errors}"
    print("\nALL_VIEWPORTS_AND_INTERACTIONS_PASSED!")


def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-viewport Playwright audit for Agent Usage Hub")
    parser.add_argument("output", nargs="?", default="./_ui_audit_out", help="Screenshot output directory")
    parser.add_argument("--url", default="", help="Optional running Hub URL; omit to launch synthetic test server")
    parser.add_argument("--skip-auth", action="store_true", help="Skip auth lock-screen browser test in standalone mode")
    args = parser.parse_args()

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.url:
        run_audit(args.url.rstrip("/") + "/", out_dir)
        return

    with _ephemeral_server() as base_url:
        run_audit(base_url, out_dir)

    if not args.skip_auth:
        from playwright.sync_api import sync_playwright

        token = "oss-playwright-demo-token"
        with _ephemeral_server(access_token=token) as auth_url:
            with sync_playwright() as p:
                run_auth_gate_audit(p, auth_url, token, out_dir)


if __name__ == "__main__":
    main()
