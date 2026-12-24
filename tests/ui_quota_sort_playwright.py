"""Exercise quota cards, pointer capture and local order in isolated browser contexts.

Defaults to launching an isolated ephemeral server seeded with synthetic demo accounts.
Pass `--url http://127.0.0.1:8787/` to audit an already-running instance instead.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.request

from playwright.sync_api import Page, sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _ephemeral_demo_server():
    import subprocess

    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}/"
    try:
        import uvicorn
        from backend.app import create_app
        from backend.demo_seed import seed_demo_app, write_demo_config

        tmp_dir = Path(tempfile.mkdtemp(prefix="auh_quota_sort_"))
        write_demo_config(tmp_dir)
        app = create_app(data_dir=tmp_dir, enable_collectors=False, work_ledger_sources={})
        seed_demo_app(app)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            for _ in range(50):
                try:
                    with urllib.request.urlopen(f"{base_url}api/v1/health", timeout=1.0) as resp:
                        if resp.status == 200:
                            break
                except Exception:
                    time.sleep(0.1)
            yield base_url
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            try:
                app.state.db.close()
            except Exception:
                pass
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return
    except ImportError:
        pass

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
                    [*prefix, "-m", "backend.app", "--demo", "--host", "127.0.0.1", "--port", str(port)],
                    cwd=str(REPO_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                break
        except Exception:
            continue
    if proc is None:
        raise RuntimeError("Could not find a Python interpreter with fastapi + uvicorn installed.")

    try:
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"{base_url}api/v1/health", timeout=1.0) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def order(page: Page) -> list[str]:
    cards = page.locator("[data-quota-account]")
    cards.first.wait_for()
    return cards.evaluate_all("(cards) => cards.map(c => c.dataset.quotaAccount)")


def check_sort(browser, url: str, size: tuple[int, int], output: Path) -> None:
    width, height = size
    touch = width <= 1024
    context = browser.new_context(viewport={"width": width, "height": height}, has_touch=touch)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    zh_url = f"{url}{'&' if '?' in url else '?'}lang=zh"
    page.goto(zh_url, wait_until="domcontentloaded")
    cards = page.locator("[data-quota-account]")
    before = order(page)
    assert len(set(before)) == len(before) >= 2
    grip = cards.nth(1).get_by_role("button", name="调整", exact=False)
    grip.evaluate("(el) => el.scrollIntoView({block: 'center'})")
    grip.evaluate("(el) => el.focus({preventScroll: true})")
    page.wait_for_timeout(150)
    box = grip.bounding_box()
    dest = cards.first.bounding_box()
    sx, sy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    dx = dest["x"] + dest["width"] / 2
    dy = min(height - 80, max(70, dest["y"] + min(dest["height"] - 10, max(25, sy - dest["y"]))))
    assert page.evaluate("([x,y]) => document.elementFromPoint(x,y)?.closest('[data-quota-account]')?.dataset.quotaAccount", [dx, dy]) == before[0]
    if touch:
        cdp = context.new_cdp_session(page)
        for event, x, y in [("touchStart", sx, sy), ("touchMove", dx, dy), ("touchEnd", dx, dy)]:
            cdp.send("Input.dispatchTouchEvent", {"type": event, "touchPoints": [] if event == "touchEnd" else [{"x": x, "y": y}]})
    else:
        page.mouse.move(sx, sy)
        page.mouse.down()
        page.mouse.move(dx, dy, steps=8)
        page.mouse.up()
    expected = [before[1], before[0], *before[2:]]
    assert order(page) == expected
    page.reload(wait_until="domcontentloaded")
    assert order(page) == expected
    nav = page.locator("nav.fixed" if width < 768 else "header nav")
    nav.get_by_role("button", name="额度", exact=False).click()
    page.get_by_text("全平台账户与剩余额度", exact=True).wait_for()
    assert order(page) == expected
    # Keyboard ordering uses the same preference as mouse and touch.
    cards.first.get_by_role("button", name="调整", exact=False).press("ArrowRight")
    assert order(page) == before
    # When a card disappears, new accounts still render even with stale saved IDs.
    page.evaluate("ids => localStorage.setItem('auh_quota_account_order_v1', JSON.stringify(['retired', ids[1], ids[1]]))", before)
    page.reload(wait_until="domcontentloaded")
    assert order(page) == expected
    # The per-account controls remain separately accessible.
    edit = cards.get_by_role("button", name="校准", exact=True).first
    edit.click()
    page.get_by_role("heading", name="校准剩余额度", exact=False).wait_for()
    page.get_by_role("button", name="取消", exact=True).click()
    cards.first.evaluate("(el) => el.scrollIntoView({block: 'start'})")
    page.evaluate("window.scrollBy(0, -95)")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for node in cards.all():
        handle = node.get_by_role("button", name="调整", exact=False).bounding_box()
        rect = node.bounding_box()
        assert rect["x"] <= handle["x"] and handle["x"] + handle["width"] <= rect["x"] + rect["width"] + 1
    page.screenshot(path=str(output / f"quota-sort-{width}x{height}.png"))
    assert not errors, errors
    print(json.dumps({"viewport": size, "input": "touch" if touch else "mouse", "accounts": len(before)}, ensure_ascii=False), flush=True)
    context.close()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description="Multi-viewport quota card sorting audit")
    cli.add_argument("output", nargs="?", default="./_ui_quota_sort_out", type=Path)
    cli.add_argument("--url", default="", help="Optional running Hub URL; omit to launch synthetic demo server")
    args = cli.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

    def _run(target_url: str) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for size in [(1440, 900), (390, 844), (412, 915), (844, 390), (1024, 768), (1920, 1080)]:
                check_sort(browser, target_url, size, args.output)
            browser.close()

    if args.url:
        _run(args.url.rstrip("/") + "/")
    else:
        with _ephemeral_demo_server() as base_url:
            _run(base_url)
