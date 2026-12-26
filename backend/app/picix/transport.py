"""CloakBrowser 传输层：所有 picix API 请求经真实隐身 Chromium 发出。

背景：站点 API（/api/adult/*）被 Cloudflare 按 TLS/HTTP2 指纹强制质询，
纯 HTTP 客户端（httpx/curl_cffi + 任意指纹模拟）一律 403「Just a moment」，
连浏览器内 fetch 都依赖页面导航后的完整浏览器上下文。唯一稳定通路是真实
浏览器网络栈：CloakBrowser（源码级指纹隐身 Chromium，Playwright 兼容 API）
加载站点页面后，在页面上下文内发 fetch，签名头原样带上。

并发优化：
- 读（GET）通过读写锁并发进入页面上下文，复用 Chromium HTTP/2 多路复用。
- 写（非 GET）以及浏览器初始化/重建独占写锁，严格保持串行与不重放语义。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import Any, Callable
from urllib.parse import urlparse

from .client import BASE_URL

log = logging.getLogger("picix.transport")

_UNSET = object()

_JS_FETCH = """async ([url, method, headers, body, timeoutMs]) => {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort("timeout"), timeoutMs || 45000);
    try {
        const resp = await fetch(url, {
            method,
            headers,
            body: body == null || body === "" ? undefined : body,
            credentials: "include",
            signal: ctrl.signal,
        });
        const text = await resp.text();
        return { status: resp.status, text };
    } catch (err) {
        // 网络失败/超时（AbortError）→ status 0，由上层按「未知结果」分类
        return { status: 0, text: String(err && err.message ? err.message : err) };
    } finally {
        clearTimeout(timer);
    }
}"""


def _mask_proxy_text(text: str) -> str:
    if not text:
        return text
    return re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/]+@", r"\1***@", text)


def _mask_proxy(proxy: str | None) -> str:
    if not proxy:
        return "(直连)"
    try:
        u = urlparse(proxy)
        if u.username is not None or u.password is not None:
            host = u.hostname or ""
            port = f":{u.port}" if u.port else ""
            return f"{u.scheme}://***@{host}{port}"
    except ValueError:
        return _mask_proxy_text(proxy)
    return proxy


def _cookie_matches_host(cookie: dict[str, Any], host: str) -> bool:
    """判断 cookie 的 domain 是否归属目标主机（排除 .cloudflare.com 等第三方域）。"""
    domain = str(cookie.get("domain") or "").strip().lower().lstrip(".")
    if not domain:
        return True
    target = host.lower()
    return target == domain or target.endswith("." + domain)


def _has_target_cf_clearance(cookies: list[dict[str, Any]], base_url: str = BASE_URL) -> bool:
    """仅认目标站点作用域下的 cf_clearance（不认 .cloudflare.com 或 cf_chl_* 临时 cookie）。"""
    host = (urlparse(base_url).hostname or "").lower()
    return any(
        c.get("name") == "cf_clearance" and _cookie_matches_host(c, host)
        for c in cookies
    )


_NO_TITLE_ATTR = object()


def _is_cf_challenge_title(title: str | None) -> bool:
    """页面标题是否仍停留在 Cloudflare 质询页或跳转过渡态（空标题 / Loading）。"""
    if title is None:
        return True
    stripped = title.strip()
    if not stripped:
        return True
    low = stripped.lower()
    return "just a moment" in low or "attention required" in low or low.startswith("loading ")


async def _safe_page_title(page: Any) -> Any:
    """读取页面标题；页面导航切换中（context destroyed）返回 None 表示尚未稳定。

    若页面对象本身无 title() 方法（单元测试桩），返回 _NO_TITLE_ATTR 以跳过标题检查。
    """
    title_fn = getattr(page, "title", None)
    if not callable(title_fn):
        return _NO_TITLE_ATTR
    try:
        res = title_fn()
        if asyncio.iscoroutine(res):
            res = await res
        return str(res or "")
    except Exception:  # noqa: BLE001 — 质询回跳瞬间的导航竞争
        return None


class _RWLock:
    """写者优先的轻量 asyncio 读写锁。"""

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._writers_waiting = 0

    @asynccontextmanager
    async def read(self):
        async with self._cond:
            while self._writer or self._writers_waiting > 0:
                await self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            async with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @asynccontextmanager
    async def write(self):
        async with self._cond:
            self._writers_waiting += 1
            try:
                while self._writer or self._readers > 0:
                    await self._cond.wait()
                self._writer = True
            finally:
                self._writers_waiting -= 1
                if not self._writer and self._writers_waiting == 0:
                    self._cond.notify_all()
        try:
            yield
        finally:
            async with self._cond:
                self._writer = False
                self._cond.notify_all()


class TransportUnknown(Exception):
    """传输层未知结果：超时/连接中断/非预期响应。

    上层不得当作普通失败处理（服务端可能已受理扣额度），需回读对账。
    """


class BrowserTransport:
    """单浏览器单页面传输层。GET 并发多路复用，非 GET/重建独占写锁。"""

    def __init__(self, headless: bool | None = None):
        self._browser = None
        self._page = None
        self._proxy: str | None = None
        self._rw = _RWLock()
        self._gen = 0
        env = os.environ.get("PICIX_HEADLESS")
        self._headless = (env != "0") if env is not None else (headless if headless is not None else True)

    def _is_ready_for(self, proxy: Any) -> bool:
        if proxy is not _UNSET:
            want = (str(proxy).strip() or None) if proxy else None
            if self._proxy != want:
                return False
        if self._page is None or self._browser is None:
            return False
        try:
            return not self._page.is_closed() and self._browser.is_connected()
        except Exception:  # noqa: BLE001
            return False

    async def _ensure_locked(self, proxy: Any = _UNSET) -> Any:
        """初始化或返回可用页面。调用方必须持有写锁。"""
        if proxy is not _UNSET:
            want = (str(proxy).strip() or None) if proxy else None
            if self._proxy != want:
                await self._restart_locked()
                self._proxy = want

        if self._page is not None and self._browser is not None:
            try:
                if not self._page.is_closed() and self._browser.is_connected():
                    return self._page
            except Exception:  # noqa: BLE001
                pass
            await self._restart_locked()
        elif self._browser is not None:
            await self._restart_locked()

        from cloakbrowser import launch_async

        browser = await launch_async(
            headless=self._headless,
            proxy=self._proxy or None,
            args=["--no-first-run", "--disable-dev-shm-usage"],
        )
        try:
            page = await browser.new_page()
            resp = await page.goto(BASE_URL, wait_until="load", timeout=60000)
            log.info(
                "CloakBrowser 启动 headless=%s proxy=%s goto=%s(%s)",
                self._headless,
                _mask_proxy(self._proxy),
                BASE_URL,
                resp.status if resp else "n/a",
            )
            # 自适应轮询目标站点 cf_clearance，并等待页面离开 CF 质询页（前 5s 每 0.25s，之后每秒，总预算 60s）
            elapsed = 0.0
            last_has_clearance = False
            last_title: str | None = ""
            for i in range(75):
                try:
                    cookies = await page.context.cookies([BASE_URL])
                except TypeError:
                    cookies = await page.context.cookies()
                last_has_clearance = _has_target_cf_clearance(cookies, BASE_URL)
                title_val = await _safe_page_title(page)
                title_ready = (title_val is _NO_TITLE_ATTR) or (not _is_cf_challenge_title(title_val))
                last_title = "" if title_val is _NO_TITLE_ATTR else title_val
                if last_has_clearance and title_ready:
                    log.info("CF clearance 就绪（约 %.1fs）", elapsed)
                    break
                step = 0.25 if i < 20 else 1.0
                await asyncio.sleep(step)
                elapsed += step
            else:
                log.warning(
                    "60s 内未完成 CF 质询（has_clearance=%s title=%r），继续尝试",
                    last_has_clearance,
                    last_title,
                )
            stable = BASE_URL.rstrip("/") + "/favicon.ico"
            resp2 = None
            for attempt in range(2):
                try:
                    resp2 = await page.goto(stable, wait_until="load", timeout=30000)
                    break
                except Exception as e:  # noqa: BLE001 — SPA/CF 尾随重定向抢占导航时短等重试一次
                    if attempt == 0 and "interrupted by another navigation" in str(e).lower():
                        log.info("稳定页导航被页面重定向打断，短暂等待后重试: %s", e)
                        await asyncio.sleep(0.5)
                        continue
                    raise
            log.info("传输层稳定页 %s(%s)", stable, resp2.status if resp2 else "n/a")
        except BaseException:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), timeout=10)
            raise

        self._browser = browser
        self._page = page
        self._gen += 1
        return page

    async def _eval_fetch(
        self,
        page: Any,
        url: str,
        method: str,
        headers: dict[str, str],
        body: str | None,
        timeout_ms: int,
    ) -> dict[str, Any]:
        py_timeout = max(timeout_ms / 1000.0, 5.0) + 15.0
        return await asyncio.wait_for(
            page.evaluate(_JS_FETCH, [url, method, headers, body, timeout_ms]),
            timeout=py_timeout,
        )

    @staticmethod
    def _resolve_headers(headers: dict[str, str] | Callable[[], dict[str, str]]) -> dict[str, str]:
        return headers() if callable(headers) else headers

    async def _ensure_or_unknown(self, proxy: Any) -> Any:
        try:
            return await self._ensure_locked(proxy)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            raise TransportUnknown(f"transport init error: {_mask_proxy_text(repr(e))}") from e

    async def _fetch_get(
        self,
        url: str,
        headers: dict[str, str] | Callable[[], dict[str, str]],
        body: str | None,
        proxy: Any,
        timeout_ms: int,
    ) -> tuple[int, str]:
        """GET 快路径：读锁并发执行；遇异常/status=0/CF 403 单飞重建后重试一次。"""
        gen = -1
        result: dict[str, Any] | None = None
        first_err: Exception | None = None

        for _ in range(2):
            ready = False
            async with self._rw.read():
                if self._is_ready_for(proxy):
                    ready = True
                    page = self._page
                    gen = self._gen
                    hdrs = self._resolve_headers(headers)
                    try:
                        result = await self._eval_fetch(page, url, "GET", hdrs, body, timeout_ms)
                    except Exception as e:  # noqa: BLE001
                        first_err = e
                    break
            if not ready:
                async with self._rw.write():
                    await self._ensure_or_unknown(proxy)

        if result is None and first_err is None:
            # 兜底：若连续两次抢锁期间代理被改或页面关闭，进写锁直接执行
            async with self._rw.write():
                page = await self._ensure_or_unknown(proxy)
                gen = self._gen
                hdrs = self._resolve_headers(headers)
                try:
                    result = await self._eval_fetch(page, url, "GET", hdrs, body, timeout_ms)
                except Exception as e:  # noqa: BLE001
                    first_err = e

        if first_err is None and result is not None:
            status = int(result.get("status") or 0)
            text = str(result.get("text") or "")
            if status != 0 and not (status == 403 and "just a moment" in text.lower()):
                return status, text
            reason = "CF 拦截 API 请求" if status == 403 else f"浏览器 fetch 失败（{text[:120]}）"
            log.warning("%s，重建浏览器会话: %s", reason, url)
        else:
            log.warning("浏览器 fetch 异常，重建会话: %r", first_err)

        async with self._rw.write():
            if self._gen == gen:
                await self._restart_locked()
            page = await self._ensure_or_unknown(proxy)
            hdrs = self._resolve_headers(headers)
            try:
                result = await self._eval_fetch(page, url, "GET", hdrs, body, timeout_ms)
            except Exception as e2:  # noqa: BLE001
                await self._restart_locked()
                raise TransportUnknown(f"transport error after retry: {_mask_proxy_text(repr(e2))}") from e2
            status = int(result.get("status") or 0)
            text = str(result.get("text") or "")
            if status == 0:
                raise TransportUnknown(f"transport unknown after retry: {text[:200]}")
            return status, text

    async def _fetch_write(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | Callable[[], dict[str, str]],
        body: str | None,
        proxy: Any,
        timeout_ms: int,
    ) -> tuple[int, str]:
        """非 GET：全程独占写锁，除 CF 403 外严禁重放。"""
        async with self._rw.write():
            page = await self._ensure_or_unknown(proxy)
            hdrs = self._resolve_headers(headers)
            try:
                result = await self._eval_fetch(page, url, method, hdrs, body, timeout_ms)
            except Exception as e:  # noqa: BLE001
                log.warning("浏览器 fetch 异常（非 GET 不重放）: %s", _mask_proxy_text(repr(e)))
                await self._restart_locked()
                raise TransportUnknown(f"transport error: {_mask_proxy_text(repr(e))}") from e
            status = int(result.get("status") or 0)
            text = str(result.get("text") or "")
            if status == 0:
                raise TransportUnknown(f"transport unknown: {text[:200]}")
            if status == 403 and "just a moment" in text.lower():
                log.warning("CF 拦截 API 请求，重建浏览器会话: %s", url)
                await self._restart_locked()
                page = await self._ensure_or_unknown(proxy)
                hdrs = self._resolve_headers(headers)
                try:
                    result = await self._eval_fetch(page, url, method, hdrs, body, timeout_ms)
                except Exception as e2:  # noqa: BLE001
                    await self._restart_locked()
                    raise TransportUnknown(f"transport unknown after CF retry: {_mask_proxy_text(repr(e2))}") from e2
                status = int(result.get("status") or 0)
                text = str(result.get("text") or "")
                if status == 0:
                    raise TransportUnknown(f"transport unknown after CF retry: {text[:200]}")
            return status, text

    async def fetch(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | Callable[[], dict[str, str]],
        body: str | None,
        *,
        proxy: Any = _UNSET,
        timeout_ms: int = 45000,
    ) -> tuple[int, str]:
        if method.upper() == "GET":
            return await self._fetch_get(url, headers, body, proxy, timeout_ms)
        return await self._fetch_write(method, url, headers, body, proxy, timeout_ms)

    async def restart(self) -> None:
        async with self._rw.write():
            await self._restart_locked()

    async def _restart_locked(self) -> None:
        """关闭当前浏览器实例。调用方必须持有写锁。"""
        self._page = None
        browser = self._browser
        self._browser = None
        self._gen += 1
        if browser is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), timeout=10)

    async def stop(self) -> None:
        await self.restart()


_transport: BrowserTransport | None = None


def get_transport(proxy: str | None = None) -> BrowserTransport:
    """进程级单例。proxy 切换在持写锁的 _ensure_locked 内执行，避免无锁竞态。"""
    global _transport
    if _transport is None:
        t = BrowserTransport()
        t._proxy = (str(proxy).strip() or None) if proxy else None
        _transport = t
    return _transport


async def reset_transport() -> None:
    global _transport
    if _transport is not None:
        await _transport.stop()
        _transport = None
