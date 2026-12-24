"""4-viewport Playwright UI geometry & interaction audit for WorkLedgerView and v2.0.0 telemetry badges.

Defaults to spinning up an isolated ephemeral FastAPI server on a random free port, seeded with
synthetic multi-agent + WorkLedger demo data. All agent home directories are redirected to empty
scratch directories for the lifetime of the audit, so no real user logs are ever read and a hub
already running on 127.0.0.1:8787 is never touched. Pass ``--url`` to audit a running instance
instead (explicit override only).
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from zoneinfo import ZoneInfo

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

VIEWPORTS = [
    ("desktop_1440", 1440, 900),
    ("tablet_1024", 1024, 768),
    ("mobile_portrait_390", 390, 844),
    ("mobile_landscape_844", 844, 390),
]

# Environment overrides recognized by backend.work_ledger.extractors.discover_sources()
# and the adapters. Pointing them at empty scratch dirs guarantees full isolation.
_AGENT_HOME_ENV = (
    "CODEX_HOME",
    "ANTIGRAVITY_HOME",
    "CLAUDE_CONFIG_DIR",
    "HANA_HOME",
    "KIMI_CODE_HOME",
    "KIMI_WORK_HOME",
)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _isolated_agent_homes(tmp_root: Path):
    """Redirect every agent home env var to an empty scratch dir; restore afterwards."""
    saved: dict[str, str | None] = {}
    for env_name in _AGENT_HOME_ENV:
        saved[env_name] = os.environ.get(env_name)
        target = tmp_root / "agent_homes" / env_name.lower()
        target.mkdir(parents=True, exist_ok=True)
        os.environ[env_name] = str(target)
    saved["AGENT_BRIDGE_DIR"] = os.environ.pop("AGENT_BRIDGE_DIR", None)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _seed_synthetic_data(app, data_dir: Path) -> None:
    """Inject synthetic 5-agent telemetry + a work catalog, then publish the ledger."""
    db = app.state.db
    now_dt = datetime.now(timezone.utc)
    # Anchor every fixture inside the server-local "today" (config.default.yaml
    # timezone) so the default date filter always shows rows, even when the audit
    # runs just after local midnight. Legacy minute offsets are compressed into
    # the elapsed portion of today instead of crossing the day boundary.
    tz = ZoneInfo("Asia/Shanghai")
    day_start = now_dt.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    span = max((now_dt - day_start).total_seconds(), 0.0)

    def iso(minutes_ago: int) -> str:
        frac = min(max(minutes_ago, 0), 240) / 240.0
        return (day_start + timedelta(seconds=span * (1.0 - frac))).strftime("%Y-%m-%dT%H:%M:%SZ")

    reset_5h = (now_dt + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_7d = (now_dt + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    now_iso = iso(0)

    from backend.models import IngestBatchRequest

    batch = IngestBatchRequest.model_validate(
        {
            "tasks": [
                {
                    "task_id": "codex:syn_wl_1",
                    "agent_id": "codex",
                    "title": "Build synthetic OSS dashboard view",
                    "project_name": "agent-usage-hub",
                    "workspace_path": "/workspace/agent-usage-hub",
                    "status": "completed",
                    "started_at": iso(200),
                    "last_active_at": iso(150),
                },
                {
                    "task_id": "hanako:syn_wl_2",
                    "agent_id": "hanako",
                    "title": "Audit API cost aggregation pipeline",
                    "project_name": "core-backend",
                    "workspace_path": "/workspace/core-backend",
                    "status": "running",
                    "started_at": iso(180),
                    "last_active_at": iso(5),
                },
                {
                    "task_id": "antigravity:syn_wl_3",
                    "agent_id": "antigravity",
                    "title": "Inspect responsive grid geometry",
                    "project_name": "agent-usage-hub",
                    "workspace_path": "/workspace/agent-usage-hub",
                    "status": "completed",
                    "started_at": iso(160),
                    "last_active_at": iso(120),
                },
                {
                    "task_id": "claude:syn_wl_4",
                    "agent_id": "claude",
                    "title": "Refactor session decoder tests",
                    "project_name": "core-backend",
                    "workspace_path": "/workspace/core-backend",
                    "status": "completed",
                    "started_at": iso(140),
                    "last_active_at": iso(100),
                },
                {
                    "task_id": "kimi-code:syn_wl_5",
                    "agent_id": "kimi-code",
                    "title": "Draft industry research notes",
                    "project_name": "research",
                    "workspace_path": "/workspace/research",
                    "status": "idle",
                    "started_at": iso(130),
                    "last_active_at": iso(90),
                },
                {
                    "task_id": "codex:syn_wl_6",
                    "agent_id": "codex",
                    "title": "Fix quota reset countdown",
                    "project_name": "agent-usage-hub",
                    "workspace_path": "/workspace/agent-usage-hub",
                    "status": "completed",
                    "started_at": iso(80),
                    "last_active_at": iso(40),
                },
            ],
            "events": [
                {
                    "event_id": "codex:syn_wl_ev_1",
                    "agent_id": "codex",
                    "task_id": "codex:syn_wl_1",
                    "provider": "openai",
                    "model_raw": "gpt-6.2-sol",
                    "input_uncached": 18000,
                    "cache_read": 72000,
                    "output_total": 2400,
                    "duration_ms": 2200,
                    "occurred_at": iso(195),
                },
                {
                    "event_id": "codex:syn_wl_ev_2",
                    "agent_id": "codex",
                    "task_id": "codex:syn_wl_1",
                    "provider": "openai",
                    "model_raw": "gpt-6.2-sol",
                    "input_uncached": 9000,
                    "cache_read": 41000,
                    "output_total": 1300,
                    "duration_ms": 1700,
                    "occurred_at": iso(155),
                },
                {
                    "event_id": "hanako:syn_wl_ev_3",
                    "agent_id": "hanako",
                    "task_id": "hanako:syn_wl_2",
                    "account_id": "minimax-api",
                    "provider": "minimax",
                    "model_raw": "MiniMax-M4",
                    "input_uncached": 12000,
                    "cache_read": 36000,
                    "output_total": 1600,
                    "duration_ms": 1800,
                    "occurred_at": iso(170),
                },
                {
                    "event_id": "hanako:syn_wl_ev_4",
                    "agent_id": "hanako",
                    "task_id": "hanako:syn_wl_2",
                    "account_id": "minimax-api",
                    "provider": "minimax",
                    "model_raw": "MiniMax-M4",
                    "input_uncached": 8000,
                    "cache_read": 25000,
                    "output_total": 950,
                    "duration_ms": 1400,
                    "occurred_at": iso(10),
                },
                {
                    "event_id": "antigravity:syn_wl_ev_5",
                    "agent_id": "antigravity",
                    "task_id": "antigravity:syn_wl_3",
                    "provider": "google",
                    "model_raw": "gemini-4-neon",
                    "input_uncached": 25000,
                    "cache_read": 100000,
                    "output_total": 3100,
                    "duration_ms": 2400,
                    "occurred_at": iso(150),
                },
                {
                    "event_id": "claude:syn_wl_ev_6",
                    "agent_id": "claude",
                    "task_id": "claude:syn_wl_4",
                    "provider": "anthropic",
                    "model_raw": "claude-sonnet-5",
                    "input_uncached": 6000,
                    "cache_read": 21000,
                    "output_total": 800,
                    "duration_ms": 1200,
                    "occurred_at": iso(135),
                },
                {
                    "event_id": "claude:syn_wl_ev_7",
                    "agent_id": "claude",
                    "task_id": "claude:syn_wl_4",
                    "provider": "anthropic",
                    "model_raw": "claude-sonnet-5",
                    "input_uncached": 4500,
                    "cache_read": 15000,
                    "output_total": 620,
                    "duration_ms": 950,
                    "occurred_at": iso(105),
                },
                {
                    "event_id": "kimi-code:syn_wl_ev_8",
                    "agent_id": "kimi-code",
                    "task_id": "kimi-code:syn_wl_5",
                    "provider": "moonshot",
                    "model_raw": "kimi-k3.1-pro",
                    "input_uncached": 15000,
                    "cache_read": 52000,
                    "output_total": 2000,
                    "duration_ms": 2000,
                    "occurred_at": iso(125),
                },
                {
                    "event_id": "codex:syn_wl_ev_9",
                    "agent_id": "codex",
                    "task_id": "codex:syn_wl_6",
                    "provider": "openai",
                    "model_raw": "gpt-6.2-sol",
                    "input_uncached": 7000,
                    "cache_read": 30000,
                    "output_total": 1100,
                    "duration_ms": 1500,
                    "occurred_at": iso(75),
                },
                {
                    "event_id": "codex:syn_wl_ev_10",
                    "agent_id": "codex",
                    "task_id": "codex:syn_wl_6",
                    "provider": "openai",
                    "model_raw": "gpt-6.2-sol",
                    "input_uncached": 5200,
                    "cache_read": 26000,
                    "output_total": 780,
                    "duration_ms": 1100,
                    "occurred_at": iso(45),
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
                {
                    "account_id": "kimi-code-sub",
                    "window_name": "5h",
                    "used_value": 38.0,
                    "limit_value": 100.0,
                    "remaining_value": 62.0,
                    "unit": "percent",
                    "resets_at": reset_5h,
                    "source_kind": "cli_calibrated",
                    "observed_at": now_iso,
                },
            ],
        }
    )
    db.ingest_batch(batch)

    # Synthetic work catalog: attribution rules match the seeded workspace paths.
    catalog = {
        "work_items": [
            {
                "work_id": "hub-dashboard",
                "name": "Usage Hub Dashboard",
                "sector": "Engineering",
                "priority": 10,
                "path_patterns": ["agent-usage-hub"],
            },
            {
                "work_id": "core-backend",
                "name": "Core Backend",
                "sector": "Engineering",
                "priority": 5,
                "path_patterns": ["core-backend"],
            },
            {
                "work_id": "industry-research",
                "name": "Industry Research",
                "sector": "Research",
                "path_patterns": ["research"],
            },
        ]
    }
    (data_dir / "work_catalog.yaml").write_text(
        yaml.safe_dump(catalog, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    # Publish the ledger from the seeded main DB (agent homes are empty scratch dirs).
    ledger = app.state.get_work_ledger()
    result = ledger.refresh(full=True)
    assert result.get("run_id"), f"WorkLedger publication failed: {result}"


@contextmanager
def _ephemeral_server():
    with tempfile.TemporaryDirectory(prefix="auh_wl_audit_") as tmp_str:
        tmp_root = Path(tmp_str)
        data_dir = tmp_root / "hub_data"
        data_dir.mkdir()
        cfg = yaml.safe_load((REPO_ROOT / "config.default.yaml").read_text(encoding="utf-8"))
        port = _pick_free_port()
        cfg["server"]["host"] = "127.0.0.1"
        cfg["server"]["port"] = port
        cfg["server"]["access_token"] = ""
        (data_dir / "config.yaml").write_text(
            yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )

        base_url = f"http://127.0.0.1:{port}/"
        with _isolated_agent_homes(tmp_root):
            try:
                import uvicorn
                from backend.app import create_app

                app = create_app(data_dir=data_dir, enable_collectors=False)
                _seed_synthetic_data(app, data_dir)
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
                "from tests.ui_work_ledger_playwright import _seed_synthetic_data;"
                "app = create_app(data_dir=Path(sys.argv[2]), enable_collectors=False);"
                "_seed_synthetic_data(app, Path(sys.argv[2]));"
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
                        # Child inherits the isolated agent-home environment set above.
                        proc = subprocess.Popen(
                            [*prefix, "-c", runner_code, str(REPO_ROOT), str(data_dir), str(port)],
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


def _check_geometry(page, tag: str) -> None:
    geom = page.evaluate(
        """() => {
            const doc = document.documentElement;
            const overflow = Math.max(0, doc.scrollWidth - doc.clientWidth);
            const badButtons = [];
            for (const b of document.querySelectorAll('button, a')) {
                const r = b.getBoundingClientRect();
                const txt = (b.innerText || '').trim();
                if (r.width > 0 && r.height > 0 && txt.length > 0 && txt.length <= 6 && r.height > 54) {
                    badButtons.push({ text: txt, w: Math.round(r.width), h: Math.round(r.height) });
                }
            }
            return { scrollWidth: doc.scrollWidth, clientWidth: doc.clientWidth, overflow, badButtons };
        }"""
    )
    print(f"  [WL-GEOM {tag}] {geom}")
    assert geom["overflow"] <= 2, f"{tag} horizontal overflow: {geom}"
    assert not geom["badButtons"], f"{tag} wrapped short buttons: {geom['badButtons']}"


def run_audit(base_url: str, out_dir: Path) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for name, w, h in VIEWPORTS:
            print(f"\n=== VIEWPORT {name} ({w}x{h}) ===")
            ctx = browser.new_context(viewport={"width": w, "height": h})
            page = ctx.new_page()
            console_errors: list[str] = []
            page_errors: list[str] = []
            http_errors: list[str] = []
            page.on("console", lambda msg: console_errors.append(f"[{name}] {msg.text}") if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(f"[{name}] {err}"))
            page.on(
                "response",
                lambda resp: http_errors.append(f"[{name}] {resp.status} {resp.url}") if resp.status >= 400 else None,
            )
            zh_url = f"{base_url}{'&' if '?' in base_url else '?'}lang=zh"
            page.goto(zh_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector("header, nav", timeout=15000)
            page.wait_for_timeout(800)

            # Open WorkLedger tab (top nav on >=768px, or mobile "更多" sheet on <768px)
            if w >= 768:
                page.get_by_role("button", name="工作台账").first.click()
            else:
                page.get_by_role("button", name="更多").first.click()
                page.wait_for_timeout(250)
                page.get_by_role("button", name="工作台账").first.click()
            page.wait_for_selector("text=工作项目台账", timeout=15000)
            page.wait_for_selector("tbody tr" if w >= 768 else "div.md\\:hidden > div", timeout=15000)
            page.wait_for_timeout(800)
            _check_geometry(page, f"{name}:work_ledger")
            page.screenshot(path=str(out_dir / f"{name}_work_ledger.png"))

            # Drill down into the first work item (L3/L4 drawer) on desktop & mobile portrait
            if name in ("desktop_1440", "mobile_portrait_390"):
                row = page.locator("tbody tr").first if w >= 768 else page.locator("div.md\\:hidden > div").first
                row.click()
                page.wait_for_selector("button[aria-label='关闭抽屉']", timeout=12000)
                page.wait_for_timeout(700)
                _check_geometry(page, f"{name}:work_ledger_drawer")
                page.screenshot(path=str(out_dir / f"{name}_work_ledger_drawer.png"))
                page.locator("button[aria-label='关闭抽屉']").first.click()
                page.wait_for_timeout(300)
                assert page.locator("button[aria-label='关闭抽屉']").count() == 0, f"{name} drawer did not close"
                print(f"  [OK] {name} WorkLedger drawer opened & closed cleanly")

            # Also verify Quotas tab confidence badges & zero overflow
            if w >= 768:
                page.get_by_role("button", name="额度与成本").first.click()
            else:
                page.get_by_role("button", name="额度").first.click()
            page.wait_for_selector("text=订阅与 API 成本对比", timeout=15000)
            page.wait_for_timeout(700)
            _check_geometry(page, f"{name}:quotas_v200")
            page.screenshot(path=str(out_dir / f"{name}_quotas_v200.png"))

            assert not console_errors, f"{name} console errors: {console_errors}"
            assert not page_errors, f"{name} page errors: {page_errors}"
            assert not http_errors, f"{name} HTTP errors: {http_errors}"
            ctx.close()
        browser.close()
    print("\nWORK_LEDGER_UI_AUDIT_PASSED!")


def main() -> None:
    parser = argparse.ArgumentParser(description="4-viewport WorkLedger Playwright audit for Agent Usage Hub")
    parser.add_argument("output", nargs="?", default="", help="Screenshot output directory")
    parser.add_argument("--url", default="", help="Optional running Hub URL; omit to launch an isolated synthetic test server")
    args = parser.parse_args()

    out_dir = Path(args.output or os.environ.get("HUB_TEST_SHOTS_DIR") or "./_ui_work_ledger_out")
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.url:
        run_audit(args.url.rstrip("/") + "/", out_dir)
        return

    with _ephemeral_server() as base_url:
        run_audit(base_url, out_dir)


if __name__ == "__main__":
    main()