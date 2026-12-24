"""Bilingual (EN / ZH) zero-leakage & 5-viewport geometric UI audit for Agent Usage Hub.

Boots an isolated synthetic `--demo` server on a random free port (zero real logs),
verifies:
1. English mode (?lang=en) renders ZERO stray Hanzi characters across all 8 views +
   key modals/drawers (innerText, placeholder, title, aria-label; language-toggle button
   exempted since its label intentionally shows '中文').
2. Zero horizontal overflow and zero wrapped/clipped buttons across all 5 viewports
   (1440x900, 1024x768, 390x844, 412x915, 844x390) in English mode.
3. Live top-bar EN <-> 中文 toggle updates DOM instantaneously and persists across reload.
4. Optional --capture-docs flag captures crisp English (docs/images/*.png) and Chinese
   (docs/images/zh/*.png) synthetic demo screenshots.
"""
from __future__ import annotations

import argparse
import json
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import uvicorn
from playwright.sync_api import Page, sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app import create_app
from backend.demo_seed import seed_demo_app, write_demo_config

VIEWPORTS = [
    ("desktop_1440", 1440, 900, False),
    ("tablet_1024", 1024, 768, False),
    ("mobile_portrait_390", 390, 844, True),
    ("mobile_portrait_412", 412, 915, True),
    ("mobile_landscape_844", 844, 390, False),
]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _ephemeral_demo_server() -> Iterator[str]:
    demo_dir = Path(tempfile.mkdtemp(prefix="auh-i18n-audit-"))
    app = None
    server = None
    thread = None
    try:
        write_demo_config(demo_dir)
        app = create_app(data_dir=demo_dir, enable_collectors=False, work_ledger_sources={})
        seed_demo_app(app)
        port = _pick_free_port()
        cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(cfg)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.time() + 15.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{base_url}/api/v1/health", timeout=1.0) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.15)
        yield base_url
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=5.0)
        if app is not None:
            try:
                app.state.db.close()
            except Exception:
                pass
        shutil.rmtree(demo_dir, ignore_errors=True)


def _check_geom_and_hanzi(page: Page, tag: str, check_hanzi: bool = True) -> dict:
    res = page.evaluate(
        """(checkHanzi) => {
            const overflow = Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth);
            const badButtons = [];
            const inHorizontalScroller = (el) => {
                let cur = el.parentElement;
                while (cur && cur !== document.body) {
                    const ox = window.getComputedStyle(cur).overflowX;
                    if ((ox === 'auto' || ox === 'scroll') && cur.scrollWidth > cur.clientWidth + 2) return true;
                    cur = cur.parentElement;
                }
                return false;
            };
            for (const btn of document.querySelectorAll('button')) {
                const r = btn.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) continue;
                const txt = (btn.innerText || '').trim();
                if (!txt) continue;
                if (btn.closest('header') && r.height > 42 && txt.length <= 14) {
                    badButtons.push({ kind: 'wrap', text: txt.slice(0, 40), h: Math.round(r.height) });
                }
                if (r.right > document.documentElement.clientWidth + 2 && !inHorizontalScroller(btn)) {
                    badButtons.push({ kind: 'clip', text: txt.slice(0, 40), right: Math.round(r.right), vw: document.documentElement.clientWidth });
                }
            }
            const hanziHits = [];
            if (checkHanzi) {
                const re = /[\\u4e00-\\u9fff]+/g;
                const isLangToggle = (el) => {
                    if (!el) return false;
                    const own = (el.getAttribute && (el.getAttribute('data-lang-toggle') || '')) || '';
                    if (own) return true;
                    const txt = (el.textContent || '').trim();
                    const aria = (el.getAttribute && (el.getAttribute('aria-label') || '')) || '';
                    return (txt === '中文' || txt === '中' || txt === 'EN / 中文') && /language|语言|switch/i.test(aria + ' ' + ((el.getAttribute && el.getAttribute('title')) || ''));
                };
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                let node;
                while ((node = walker.nextNode())) {
                    const parent = node.parentElement;
                    if (!parent) continue;
                    const tagName = parent.tagName;
                    if (tagName === 'SCRIPT' || tagName === 'STYLE') continue;
                    const style = window.getComputedStyle(parent);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    const closestBtn = parent.closest('button');
                    if (isLangToggle(parent) || isLangToggle(closestBtn)) continue;
                    const t = (node.nodeValue || '').trim();
                    if (t && re.test(t)) {
                        hanziHits.push({ kind: 'text', tag: tagName, snippet: t.slice(0, 90) });
                    }
                }
                for (const el of document.querySelectorAll('[placeholder], [title], [aria-label]')) {
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    if (isLangToggle(el) || isLangToggle(el.closest('button'))) continue;
                    for (const attr of ['placeholder', 'title', 'aria-label']) {
                        const val = el.getAttribute(attr) || '';
                        if (val && re.test(val)) {
                            hanziHits.push({ kind: attr, tag: el.tagName, snippet: val.slice(0, 90) });
                        }
                    }
                }
            }
            return {
                scrollWidth: document.documentElement.scrollWidth,
                clientWidth: document.documentElement.clientWidth,
                overflow,
                badButtons: badButtons.slice(0, 10),
                hanziHits: hanziHits.slice(0, 20),
            };
        }""",
        check_hanzi,
    )
    print(f"  [I18N {tag}] overflow={res['overflow']} badButtons={len(res['badButtons'])} hanziHits={len(res['hanziHits'])}")
    if res["overflow"] > 0:
        raise AssertionError(f"[{tag}] Horizontal overflow: {res}")
    if res["badButtons"]:
        raise AssertionError(f"[{tag}] Clipped buttons: {res['badButtons']}")
    if check_hanzi and res["hanziHits"]:
        raise AssertionError(f"[{tag}] Stray Chinese characters in EN mode: {json.dumps(res['hanziHits'], ensure_ascii=False)}")
    return res


def _click_nav(page: Page, is_mobile: bool, label: str, in_more: bool = False) -> None:
    if is_mobile:
        if in_more:
            page.locator("nav.fixed button:has-text('More')").click()
            page.wait_for_timeout(250)
            page.locator(f"button:has-text('{label}'):visible").first.click()
        else:
            page.locator(f"nav.fixed button:has-text('{label}')").first.click()
    else:
        page.locator(f"header nav button:has-text('{label}')").first.click()
    page.wait_for_timeout(700)


def run_audit(out_dir: Path, capture_docs: bool = False) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with _ephemeral_demo_server() as base_url:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                # 1. All 5 viewports in English mode (?lang=en)
                for vp_name, w, h, is_mobile in VIEWPORTS:
                    print(f"\n=== EN VIEWPORT {vp_name} ({w}x{h}) ===")
                    ctx = browser.new_context(viewport={"width": w, "height": h}, locale="en-US")
                    page = ctx.new_page()
                    console_errs: list[str] = []
                    page.on("pageerror", lambda e: console_errs.append(str(e)))
                    page.goto(f"{base_url}/?lang=en", wait_until="domcontentloaded")
                    page.wait_for_selector("header", timeout=15000)
                    page.wait_for_timeout(1200)

                    # Switch to All-time on desktop so demo data fills all charts & tables
                    if not is_mobile:
                        all_btn = page.locator("header button:has-text('All')").first
                        if all_btn.count() > 0:
                            all_btn.click()
                            page.wait_for_timeout(700)

                    _check_geom_and_hanzi(page, f"{vp_name}:overview")
                    page.screenshot(path=str(out_dir / f"{vp_name}_en_overview.png"))

                    if vp_name == "desktop_1440":
                        # Check all 8 tabs + key modals/drawers in English mode
                        _click_nav(page, False, "Ledger")
                        page.wait_for_timeout(600)
                        _check_geom_and_hanzi(page, f"{vp_name}:work_ledger")
                        page.screenshot(path=str(out_dir / f"{vp_name}_en_work_ledger.png"))

                        # Open WorkLedger drawer by clicking first item row
                        first_row = page.locator("tbody tr").first
                        if first_row.count() > 0:
                            first_row.click()
                            page.wait_for_timeout(500)
                            _check_geom_and_hanzi(page, f"{vp_name}:work_ledger_drawer")
                            close_btn = page.locator("button[aria-label='Close drawer']").first
                            if close_btn.count() > 0:
                                close_btn.click()
                            else:
                                page.keyboard.press("Escape")
                            page.wait_for_timeout(300)

                        _click_nav(page, False, "Tasks")
                        page.wait_for_timeout(600)
                        _check_geom_and_hanzi(page, f"{vp_name}:tasks")
                        page.screenshot(path=str(out_dir / f"{vp_name}_en_tasks.png"))

                        # Open TaskBundleModal (Flexible Task Bundling)
                        bundle_btn = page.locator("button:has-text('New Bundle')").first
                        if bundle_btn.count() > 0:
                            bundle_btn.click()
                            page.wait_for_timeout(600)
                            _check_geom_and_hanzi(page, f"{vp_name}:bundle_modal")
                            page.screenshot(path=str(out_dir / f"{vp_name}_en_bundle_modal.png"))
                            page.keyboard.press("Escape")
                            page.wait_for_timeout(300)

                        _click_nav(page, False, "Quotas")
                        page.wait_for_timeout(800)
                        _check_geom_and_hanzi(page, f"{vp_name}:quotas")
                        page.screenshot(path=str(out_dir / f"{vp_name}_en_quotas.png"))

                        _click_nav(page, False, "Health")
                        page.wait_for_timeout(800)
                        _check_geom_and_hanzi(page, f"{vp_name}:diagnostics")
                        page.screenshot(path=str(out_dir / f"{vp_name}_en_diagnostics.png"))

                        _click_nav(page, False, "Models")
                        page.wait_for_timeout(500)
                        _check_geom_and_hanzi(page, f"{vp_name}:models")

                        _click_nav(page, False, "Projects")
                        page.wait_for_timeout(500)
                        _check_geom_and_hanzi(page, f"{vp_name}:projects")

                        _click_nav(page, False, "Live")
                        page.wait_for_timeout(500)
                        _check_geom_and_hanzi(page, f"{vp_name}:live")

                        # Test live toggle EN -> 中文 -> EN + reload persistence
                        _click_nav(page, False, "Overview")
                        lang_btn = page.locator("button[data-lang-toggle]").first
                        assert lang_btn.count() == 1, "Language toggle button [data-lang-toggle] not found"
                        lang_btn.click()
                        page.wait_for_timeout(400)
                        zh_text = page.locator("header nav").inner_text()
                        assert "总览" in zh_text and "任务" in zh_text, f"Toggle to ZH failed: {zh_text}"
                        page.reload(wait_until="domcontentloaded")
                        page.wait_for_selector("header", timeout=10000)
                        page.wait_for_timeout(500)
                        assert "总览" in page.locator("header nav").inner_text(), "ZH preference did not persist across reload"

                        # Capture Chinese docs screenshots if requested
                        if capture_docs:
                            zh_docs = REPO_ROOT / "docs" / "images" / "zh"
                            zh_docs.mkdir(parents=True, exist_ok=True)
                            all_zh = page.locator("header button:has-text('迄今为止')").first
                            if all_zh.count() > 0:
                                all_zh.click()
                                page.wait_for_timeout(700)
                            page.screenshot(path=str(zh_docs / "overview.png"))
                            page.locator("header nav button:has-text('额度与成本')").first.click()
                            page.wait_for_timeout(800)
                            page.screenshot(path=str(zh_docs / "quotas.png"))
                            page.locator("header nav button:has-text('工作台账')").first.click()
                            page.wait_for_timeout(800)
                            page.screenshot(path=str(zh_docs / "work-ledger.png"))
                            page.locator("header nav button:has-text('诊断')").first.click()
                            page.wait_for_timeout(800)
                            page.screenshot(path=str(zh_docs / "diagnostics.png"))

                        # Toggle back to EN
                        page.locator("button[data-lang-toggle]").first.click()
                        page.wait_for_timeout(400)
                        assert "Overview" in page.locator("header nav").inner_text(), "Toggle back to EN failed"
                        print("  [OK] Live EN <-> 中文 toggle & reload persistence verified")
                    else:
                        # Secondary viewports: check Tasks, Quotas, Health
                        _click_nav(page, is_mobile, "Tasks")
                        _check_geom_and_hanzi(page, f"{vp_name}:tasks")
                        _click_nav(page, is_mobile, "Quotas")
                        _check_geom_and_hanzi(page, f"{vp_name}:quotas")
                        _click_nav(page, is_mobile, "Health")
                        _check_geom_and_hanzi(page, f"{vp_name}:diagnostics")
                        if is_mobile and vp_name == "mobile_portrait_390" and capture_docs:
                            # Also capture ZH mobile overview
                            page.goto(f"{base_url}/?lang=zh", wait_until="domcontentloaded")
                            page.wait_for_selector("header", timeout=10000)
                            page.wait_for_timeout(1000)
                            zh_docs = REPO_ROOT / "docs" / "images" / "zh"
                            zh_docs.mkdir(parents=True, exist_ok=True)
                            page.screenshot(path=str(zh_docs / "mobile-overview.png"))

                    assert not console_errs, f"[{vp_name}] Page errors: {console_errs}"
                    ctx.close()

                if capture_docs:
                    en_docs = REPO_ROOT / "docs" / "images"
                    for src_name, dst_name in [
                        ("desktop_1440_en_overview.png", "overview.png"),
                        ("desktop_1440_en_quotas.png", "quotas.png"),
                        ("desktop_1440_en_work_ledger.png", "work-ledger.png"),
                        ("desktop_1440_en_diagnostics.png", "diagnostics.png"),
                        ("mobile_portrait_390_en_overview.png", "mobile-overview.png"),
                    ]:
                        shutil.copy2(out_dir / src_name, en_docs / dst_name)
                    print(f"  [OK] Updated bilingual docs screenshots in {en_docs}")
            finally:
                browser.close()
    print("\nALL_BILINGUAL_I18N_AND_GEOMETRY_CHECKS_PASSED!")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir", nargs="?", default="./_ui_i18n_out")
    ap.add_argument("--capture-docs", action="store_true")
    args = ap.parse_args()
    run_audit(Path(args.out_dir), capture_docs=args.capture_docs)
