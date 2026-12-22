"""批次C 冒烟脚本：对 frontend/dist 静态构建产物做 DOM 结构断言 + 登录态 mock 断言。

用法：
    .venv/Scripts/python.exe .smoke/dom_analysis.py
    PLAYWRIGHT_EXECUTABLE_PATH=/path/to/chrome .venv/Scripts/python.exe .smoke/dom_analysis.py

先在未登录静态视图做 20 项结构/CSS/移动端溢出断言（保留基准截图）；
再在独立 context 中 mock 登录态与后端接口，验证资源包单位、会话失效告警、
任务完成/未领取文案与 CSS 自定义属性无循环引用。
"""
import functools
import http.server
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time

DIST_DIR = os.path.join(os.path.dirname(__file__), "..", "frontend", "dist")
PORT = 8911
BASE_URL = f"http://127.0.0.1:{PORT}/"
SHOT_DIR = os.path.dirname(__file__)

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (" | " + str(detail) if detail else ""))


def wait_port(port, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


def serve():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=DIST_DIR)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), handler)
    httpd.serve_forever()


def _fulfill_json(route, payload, status=200):
    route.fulfill(
        status=status,
        content_type="application/json",
        body=json.dumps(payload, ensure_ascii=False),
    )


def _find_cached_chromium() -> str | None:
    env_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_root:
        cache_root = Path(env_root)
    elif sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if not local_app:
            return None
        cache_root = Path(local_app) / "ms-playwright"
    elif sys.platform == "darwin":
        cache_root = Path.home() / "Library" / "Caches" / "ms-playwright"
    else:
        cache_root = Path.home() / ".cache" / "ms-playwright"
    if not cache_root.is_dir():
        return None
    skip_names = {"chrome_proxy.exe", "chrome_pwa_launcher.exe"}
    target_names = ("chrome-headless-shell.exe", "chrome-headless-shell", "chrome.exe", "chrome")
    for pattern in ("chromium_headless_shell-*", "chromium-*"):
        dirs = sorted((p for p in cache_root.glob(pattern) if p.is_dir()), reverse=True)
        for d in dirs:
            for name in target_names:
                if name in skip_names:
                    continue
                for hit in d.rglob(name):
                    if hit.is_file() and hit.name not in skip_names:
                        return str(hit)
    return None


def main():
    threading.Thread(target=serve, daemon=True).start()
    if not wait_port(PORT):
        print("静态服务器未就绪")
        sys.exit(1)

    from playwright.sync_api import sync_playwright

    launch_kwargs = {"headless": True, "args": ["--no-first-run"]}
    exec_path = os.environ.get("PLAYWRIGHT_EXECUTABLE_PATH", "").strip()
    if exec_path:
        launch_kwargs["executable_path"] = exec_path

    pw = sync_playwright().start()
    browser = None
    try:
        try:
            browser = pw.chromium.launch(**launch_kwargs)
        except Exception as e:
            if not exec_path and "Executable doesn't exist" in str(e):
                fallback = _find_cached_chromium()
                if not fallback:
                    raise
                print(f"[smoke] Playwright 默认版本未安装，回退至缓存浏览器: {fallback}")
                browser = pw.chromium.launch(executable_path=fallback, **launch_kwargs)
            else:
                raise

        # ---------- 未登录静态视口 1280x800 ----------
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.route("**/api/runs*", lambda route: _fulfill_json(route, []))
        page.goto(BASE_URL, wait_until="load", timeout=30000)
        page.wait_for_timeout(1000)

        topbar = page.query_selector(".topbar")
        check("topbar 存在", topbar is not None)
        if topbar:
            text = topbar.inner_text()
            check("topbar 含品牌名 picix-assistant", "picix-assistant" in text, text.replace("\n", " / "))
        tabs = page.query_selector_all(".segmented-nav .tab")
        check("分段导航存在且含 3 个 tab", len(tabs) == 3, f"count={len(tabs)}")
        seg_nav = page.query_selector(".segmented-nav")
        check("分段导航样式类 .segmented-nav 存在", seg_nav is not None)

        status_header = page.query_selector(".status-header")
        check("StatusHeader 挂载点 .status-header 存在", status_header is not None)

        grid = page.query_selector(".status-grid")
        check("status-grid 存在", grid is not None)
        if grid:
            cols = page.evaluate(
                "(el) => getComputedStyle(el).gridTemplateColumns.split(' ').length", grid
            )
            check("status-grid 桌面视口下为两列", cols == 2, f"grid-template-columns 列数={cols}")

        consumption = page.query_selector(".consumption-card")
        check("ConsumptionCard 挂载点 .consumption-card 存在", consumption is not None)
        tasks_card = page.query_selector(".tasks-card")
        check("TasksCard 挂载点 .tasks-card 存在", tasks_card is not None)
        packages_card = page.query_selector(".packages-card")
        check("PackagesCard 挂载点 .packages-card 存在", packages_card is not None)

        retry_btn = page.query_selector(".status-error-banner button")
        check("顶部报错条含重试按钮", retry_btn is not None and retry_btn.inner_text().strip() == "重试")
        body_text = page.inner_text("body")
        check("今日运行记录区块文案存在", "今日运行记录" in body_text)
        page.screenshot(path=os.path.join(SHOT_DIR, "rebuild-desktop-status.png"))

        # ---------- 桌面视口：配置页 ----------
        page.click(".segmented-nav .tab:nth-child(2)")
        page.wait_for_timeout(600)

        section_titles = ["Telegram 连接", "Picix 登录", "调度与运行", "解锁策略", "自动领取的任务", "商城固定购买", "站点数据解析"]
        cfg_text = page.inner_text("body")
        missing = [t for t in section_titles if t not in cfg_text]
        check("配置页 7 个分区标题存在", len(missing) == 0, f"缺失={missing}" if missing else "")

        anchor_nav = page.query_selector(".config-anchor-nav")
        check("config-anchor-nav 存在于 DOM", anchor_nav is not None)
        anchor_visible_1280 = anchor_nav.is_visible() if anchor_nav else False
        check("config-anchor-nav 在 1280 视口可见", anchor_visible_1280)

        save_bar = page.query_selector(".save-bar-sticky")
        check("sticky 保存条 .save-bar-sticky 存在", save_bar is not None)
        page.screenshot(path=os.path.join(SHOT_DIR, "rebuild-desktop-config.png"))

        page.set_viewport_size({"width": 720, "height": 800})
        page.wait_for_timeout(400)
        anchor_nav_720 = page.query_selector(".config-anchor-nav")
        anchor_visible_720 = anchor_nav_720.is_visible() if anchor_nav_720 else False
        check("config-anchor-nav 在 720 视口不可见", not anchor_visible_720)

        # ---------- 桌面视口：历史页 ----------
        page.set_viewport_size({"width": 1280, "height": 800})
        page.wait_for_timeout(300)
        page.click(".segmented-nav .tab:nth-child(3)")
        page.wait_for_timeout(600)
        hist_text = page.inner_text("body")
        check("历史页空态文案「暂无历史」可见", "暂无历史" in hist_text)
        page.screenshot(path=os.path.join(SHOT_DIR, "rebuild-desktop-history.png"))

        # ---------- 移动视口 360x740 ----------
        page.set_viewport_size({"width": 360, "height": 740})
        page.wait_for_timeout(400)

        page.click(".segmented-nav .tab:nth-child(1)")
        page.wait_for_timeout(500)
        overflow = page.evaluate("document.documentElement.scrollWidth")
        check("360px 视口状态页无横向溢出", overflow <= 362, f"scrollWidth={overflow}")
        page.screenshot(path=os.path.join(SHOT_DIR, "rebuild-mobile-status.png"))

        page.click(".segmented-nav .tab:nth-child(2)")
        page.wait_for_timeout(500)
        overflow_cfg = page.evaluate("document.documentElement.scrollWidth")
        check("360px 视口配置页无横向溢出", overflow_cfg <= 362, f"scrollWidth={overflow_cfg}")
        page.screenshot(path=os.path.join(SHOT_DIR, "rebuild-mobile-config.png"))

        page.click(".segmented-nav .tab:nth-child(3)")
        page.wait_for_timeout(500)
        overflow_hist = page.evaluate("document.documentElement.scrollWidth")
        check("360px 视口历史页无横向溢出", overflow_hist <= 362, f"scrollWidth={overflow_hist}")
        page.screenshot(path=os.path.join(SHOT_DIR, "rebuild-mobile-history.png"))
        page.close()

        # ---------- 登录态 mock 回归 ----------
        now_sec = int(time.time())
        mock_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        mpage = mock_ctx.new_page()
        mpage.route(
            "**/api/status*",
            lambda r: _fulfill_json(
                r,
                {
                    "logged_in": True,
                    "version": "1.3.0",
                    "logged_at": now_sec - 3600,
                    "session_invalid": True,
                    "api_error": "[401] SESSION_EXPIRED 会话已失效，请重新登录",
                    "next_run": "2026-12-23T01:00:00+08:00",
                    "schedule_time": "01:00",
                    "user_config": {"points": 1810},
                    "tasks": [
                        {
                            "code": "D_UL_1",
                            "name": "每日解锁",
                            "periodType": "DAILY",
                            "target": 1,
                            "progress": {
                                "progress": 1,
                                "target": 1,
                                "status": "COMPLETED",
                                "finishedAt": now_sec - 7200,
                            },
                        },
                        {
                            "code": "M_UL_50",
                            "name": "每月解锁",
                            "periodType": "MONTHLY",
                            "target": 50,
                            "cycleEndAt": now_sec + 86400 * 5,
                            "progress": None,
                        },
                    ],
                    "last_runs": [],
                },
            ),
        )
        mpage.route(
            "**/api/config",
            lambda r: _fulfill_json(
                r,
                {
                    "schedule_time": "01:00",
                    "timezone": "Asia/Shanghai",
                    "accept_task_codes": ["D_UL_1", "M_UL_50"],
                    "unlock_list_ids": [],
                    "max_unlocks_per_run": 2,
                    "monthly_unlocks_per_day": 1,
                    "mall_enabled": True,
                    "mall_good_id": 1,
                    "proxy": "",
                    "tg_api_id": 0,
                    "tg_api_hash": "",
                    "tg_auto_login": False,
                    "bot_token": "",
                    "bot_chat_id": 0,
                },
            ),
        )
        mpage.route("**/api/tg/status", lambda r: _fulfill_json(r, {"configured": False, "linked": True, "auto_enabled": False}))
        mpage.route(
            "**/api/mall/packages*",
            lambda r: _fulfill_json(
                r,
                {
                    "items": [
                        {"id": 1, "name": "资源轻量包", "total": 10, "used": 2, "expiredAt": now_sec + 864000}
                    ],
                    "traffic": None,
                },
            ),
        )
        mpage.route("**/api/mall/purchases*", lambda r: _fulfill_json(r, []))
        mpage.route("**/api/lists*", lambda r: _fulfill_json(r, {"mine": [], "subscriptions": []}))
        mpage.route("**/api/mall/goods*", lambda r: _fulfill_json(r, {"items": []}))
        mpage.route("**/api/runs*", lambda r: _fulfill_json(r, []))

        mpage.goto(BASE_URL, wait_until="load", timeout=30000)
        mpage.wait_for_timeout(1000)
        mtext = mpage.inner_text("body")
        check("登录态资源包显示按次数单位", "剩余 8 次 / 10 次" in mtext and "8 B" not in mtext)
        check("登录态会话失效徽标与 api_error 告警可见", "Picix 会话已失效" in mtext and "SESSION_EXPIRED" in mtext)
        check("登录态已完成任务显示完成于", "完成于" in mtext)
        check("登录态未领取任务显示未领取且非已过期", "未领取" in mtext and "已过期" not in mtext)

        danger_border = mpage.evaluate(
            "() => getComputedStyle(document.documentElement).getPropertyValue('--color-danger-border').trim()"
        )
        check("CSS 令牌 --color-danger-border 非空无循环引用", bool(danger_border) and "rgba" in danger_border, danger_border)

        mpage.set_viewport_size({"width": 1440, "height": 900})
        mpage.get_by_role("button", name="配置", exact=True).click()
        mpage.wait_for_timeout(400)
        cfg_text = mpage.inner_text("body")
        check("会话失效配置页显示失效徽标与重新登录", "会话已失效" in cfg_text and "重新登录" in cfg_text)
        nav_box = mpage.locator(".config-anchor-nav").bounding_box()
        save_box = mpage.locator(".save-bar-sticky").bounding_box()
        check(
            "桌面端吸底保存栏不覆盖左侧锚点栏",
            bool(nav_box and save_box and save_box["x"] >= nav_box["x"] + nav_box["width"] - 1),
            f"nav={nav_box} save={save_box}",
        )
        mock_ctx.close()
    finally:
        if browser is not None:
            browser.close()
        pw.stop()

    fails = [r for r in results if not r[1]]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(fails)}，失败 {len(fails)}")
    if fails:
        sys.exit(1)


if __name__ == "__main__":
    main()
