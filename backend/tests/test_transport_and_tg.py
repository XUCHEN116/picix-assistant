from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app import tg
from app.picix.client import PicixClient, PicixError
from app.picix.signing import new_private_key, private_key_pem
from app.picix.transport import BrowserTransport, TransportUnknown, _RWLock, get_transport, reset_transport
from app.store import Store


class FakePage:
    def __init__(self, eval_side_effect=None):
        self.eval_side_effect = eval_side_effect
        self.closed = False
        self.context = MagicMock()
        self.context.cookies = AsyncMock(return_value=[{"name": "cf_clearance", "value": "ok"}])

    def is_closed(self):
        return self.closed

    async def goto(self, url, wait_until="load", timeout=30000):
        return MagicMock(status=200)

    async def evaluate(self, script, args):
        if callable(self.eval_side_effect):
            return await self.eval_side_effect(args)
        return self.eval_side_effect


class FakeBrowser:
    def __init__(self, page: FakePage, fail_goto: bool = False):
        self._page = page
        self.fail_goto = fail_goto
        self.closed = False

    def is_connected(self):
        return not self.closed

    async def new_page(self):
        if self.fail_goto:
            p = FakePage()
            p.goto = AsyncMock(side_effect=RuntimeError("goto boom"))
            return p
        return self._page

    async def close(self):
        self.closed = True


class TransportAndTgTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))

    def tearDown(self) -> None:
        asyncio.run(reset_transport())
        self.store.close()
        self.tmp.cleanup()

    def test_ensure_locked_failure_does_not_poison_page_or_leak_browser(self) -> None:
        bt = BrowserTransport()
        bad_browser = FakeBrowser(FakePage(), fail_goto=True)
        fake_mod = types.SimpleNamespace(launch_async=AsyncMock(return_value=bad_browser))
        with patch.dict(sys.modules, {"cloakbrowser": fake_mod}):
            with self.assertRaises(RuntimeError):
                asyncio.run(bt._ensure_locked("http://127.0.0.1:7890"))
        self.assertTrue(bad_browser.closed)
        self.assertIsNone(bt._page)
        self.assertIsNone(bt._browser)

    def test_cf_403_retry_status_0_raises_unknown_and_timeout_forwarded(self) -> None:
        bt = BrowserTransport()
        seen_timeouts: list[int] = []
        seq = [
            {"status": 403, "text": "Just a moment..."},
            {"status": 0, "text": "timeout"},
        ]

        async def _eval(args):
            seen_timeouts.append(args[4])
            return seq.pop(0)

        p1 = FakePage(eval_side_effect=_eval)
        p2 = FakePage(eval_side_effect=_eval)
        browsers = [FakeBrowser(p1), FakeBrowser(p2)]
        fake_mod = types.SimpleNamespace(launch_async=AsyncMock(side_effect=browsers))
        with patch.dict(sys.modules, {"cloakbrowser": fake_mod}):
            with self.assertRaises(TransportUnknown):
                asyncio.run(bt.fetch("POST", "https://jav.picix.us/api/adult/Malls/payGood", {}, "{}", timeout_ms=60000))
        self.assertEqual(seen_timeouts, [60000, 60000])

    def test_get_transport_does_not_mutate_proxy_outside_lock(self) -> None:
        t1 = get_transport("http://a:1")
        t2 = get_transport("http://b:2")
        self.assertIs(t1, t2)
        self.assertEqual(t1._proxy, "http://a:1")

    def test_client_send_rejects_status_0_and_200_html_and_retries_login_proof(self) -> None:
        client = PicixClient()
        fake_t = MagicMock()
        fake_t.fetch = AsyncMock(return_value=(0, "net err"))
        with patch("app.picix.transport.get_transport", return_value=fake_t):
            with self.assertRaises(TransportUnknown):
                asyncio.run(client._send("POST", "/api/adult/x", {}, "{}"))

        fake_t.fetch = AsyncMock(return_value=(200, "<html>portal</html>"))
        with patch("app.picix.transport.get_transport", return_value=fake_t):
            with self.assertRaises(TransportUnknown):
                asyncio.run(client._send("GET", "/api/adult/x", {}, ""))

        # check_login_code retries once on LOGIN_PROOF_EXPIRED
        pem = private_key_pem(new_private_key())
        calls = 0

        async def _fake_fetch(method, url, headers, body, **kwargs):
            nonlocal calls
            calls += 1
            h = headers() if callable(headers) else headers
            self.assertIn("X-Picix-Proof-Signature", h)
            if calls == 1:
                return 401, '{"success":false,"code":"LOGIN_PROOF_EXPIRED","msg":"expired"}'
            return 200, '{"success":true,"data":{"token":"t1","sessionId":"s1"}}'

        fake_t.fetch = _fake_fetch
        with patch("app.picix.transport.get_transport", return_value=fake_t):
            res = asyncio.run(client.check_login_code("code123", pem))
        self.assertEqual(calls, 2)
        self.assertEqual(res["token"], "t1")

    def test_tg_proxy_arg_auth_and_socks5h(self) -> None:
        res = tg._proxy_arg({"proxy": "socks5h://u%401:p%3A2@127.0.0.1:1080"})
        self.assertEqual(res, (2, "127.0.0.1", 1080, True, "u@1", "p:2"))

    def test_bot_send_masks_token_trust_env_false_html_fallback_and_split(self) -> None:
        secret = "123456:SECRETTOKEN"
        self.store.update_config({"bot_token": secret, "bot_chat_id": 42, "proxy": ""})
        seen_trust_env: list[bool] = []
        posts: list[dict] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            body = request.content.decode("utf-8")
            import json
            posts.append(json.loads(body))
            if len(posts) == 1:
                return httpx.Response(400, json={"description": "Bad Request: can't parse entities"})
            return httpx.Response(200, json={"ok": True})

        real_cls = httpx.AsyncClient

        class SpyClient(real_cls):
            def __init__(self, *args, **kwargs):
                seen_trust_env.append(kwargs.get("trust_env", True))
                kwargs["transport"] = httpx.MockTransport(_handler)
                super().__init__(*args, **kwargs)

        with patch.object(tg.httpx, "AsyncClient", SpyClient):
            out = asyncio.run(tg.bot_send(self.store, "<b>hi</b>", parse_mode="HTML"))
        self.assertTrue(out["sent"])
        self.assertEqual(seen_trust_env, [False])
        self.assertEqual(len(posts), 2)
        self.assertNotIn("parse_mode", posts[1])
        self.assertEqual(posts[1]["text"], "hi")

        # Token 脱敏
        class FailClient(real_cls):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError(f"boom {req.url}"))), **kwargs)

        with patch.object(tg.httpx, "AsyncClient", FailClient):
            with patch.object(tg.asyncio, "sleep", new=AsyncMock()):
                with self.assertRaises(tg.TgError) as ctx:
                    asyncio.run(tg.bot_send(self.store, "hello"))
        self.assertNotIn(secret, str(ctx.exception))

        # 长消息分段
        chunks = tg._split_chunks("line\n" * 1200, limit=4000)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 4000 for c in chunks))

    def test_bot_get_chat_id_newest_and_channel_post(self) -> None:
        self.store.update_config({"bot_token": "123:ABC"})
        payload = {
            "result": [
                {"message": {"chat": {"id": 111, "username": "old", "type": "private"}}},
                {"channel_post": {"chat": {"id": -100999, "title": "chan", "type": "channel"}}},
            ]
        }
        real_cls = httpx.AsyncClient

        class MockClient(real_cls):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)), **kwargs)

        with patch.object(tg.httpx, "AsyncClient", MockClient):
            res = asyncio.run(tg.bot_get_chat_id(self.store))
        self.assertEqual(res["chat_id"], -100999)
        self.assertEqual(res["type"], "channel")

    def test_qr_connect_error_cleans_up_and_stale_cleanup_ignored(self) -> None:
        self.store.update_config({"tg_api_id": 123, "tg_api_hash": "hash"})

        fake_client = MagicMock()
        fake_client.connect = AsyncMock()
        fake_client.is_user_authorized = AsyncMock(side_effect=RuntimeError("boom"))
        fake_client.disconnect = AsyncMock()

        with patch.object(tg, "_make_client", return_value=fake_client):
            with self.assertRaises(tg.TgError):
                asyncio.run(tg.qr_start(self.store))
        fake_client.disconnect.assert_awaited_once()

        # 旧 seq cleanup 不得清掉新 seq 会话
        async def _run_stale():
            async with tg._qr_lock:
                tg._qr.clear()
                tg._qr.update({"seq": 99, "status": "waiting"})
            await tg._cleanup_done(98)
            async with tg._qr_lock:
                self.assertEqual(tg._qr.get("seq"), 99)
                tg._qr.clear()

        asyncio.run(_run_stale())

    def test_rwlock_cancelled_writer_wakes_queued_reader(self) -> None:
        async def _run():
            rw = _RWLock()
            entered = asyncio.Event()
            release_w0 = asyncio.Event()
            r1_done = asyncio.Event()

            async def _w0():
                async with rw.write():
                    entered.set()
                    await release_w0.wait()

            async def _r1():
                async with rw.read():
                    r1_done.set()

            async def _w1():
                async with rw.write():
                    pass

            t_w0 = asyncio.create_task(_w0())
            await entered.wait()
            t_r1 = asyncio.create_task(_r1())
            await asyncio.sleep(0.02)
            t_w1 = asyncio.create_task(_w1())
            await asyncio.sleep(0.02)
            release_w0.set()
            t_w1.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t_w1
            await asyncio.wait_for(t_r1, timeout=1.0)
            await t_w0
            self.assertTrue(r1_done.is_set())

        asyncio.run(_run())

    def test_ensure_locked_error_wrapped_with_masked_proxy(self) -> None:
        bt = BrowserTransport()
        proxy = "http://user:p@ssword@127.0.0.1:7890"
        with patch.object(
            bt,
            "_ensure_locked",
            new=AsyncMock(side_effect=RuntimeError(f"ERR_PROXY {proxy}")),
        ):
            with self.assertRaises(TransportUnknown) as ctx:
                asyncio.run(bt.fetch("GET", "https://jav.picix.us/api/adult/x", {}, None, proxy=proxy))
        self.assertNotIn("p@ssword", str(ctx.exception))
        self.assertNotIn("user:", str(ctx.exception))

    def test_mask_proxy_text_bot_send_and_split_chunks_html_safety(self) -> None:
        self.assertNotIn("sec@ret", tg._mask_proxy_text("boom socks4://u:sec@ret@127.0.0.1:1080/path"))
        with self.assertRaises(tg.TgError):
            tg._proxy_arg({"proxy": "http://[::1"})

        self.store.update_config(
            {"bot_token": "123:TOK", "bot_chat_id": 42, "proxy": "socks4://alice:p@ss@127.0.0.1:1080"}
        )
        with self.assertRaises(tg.TgError) as ctx:
            asyncio.run(tg.bot_send(self.store, "hello"))
        self.assertNotIn("alice", str(ctx.exception))
        self.assertNotIn("p@ss", str(ctx.exception))

        # 4000 字符空行边界不产出空分片
        edge = ("a" * 3999 + "\n") + "\n" + ("b" * 4000)
        edge_chunks = tg._split_chunks(edge, limit=4000)
        self.assertTrue(all(c.strip() for c in edge_chunks))
        self.assertEqual(len(edge_chunks), 2)

        # 单行超长 HTML 不截断标签或实体
        long_html = ("x" * 3998) + "<b>hi</b>" + ("y" * 20)
        html_chunks = tg._split_chunks(long_html, limit=4000, html=True)
        self.assertTrue(html_chunks[0].endswith("x"))
        self.assertTrue(html_chunks[1].startswith("<b>hi</b>"))

    def test_bot_get_chat_id_negative_offset_and_non_dict(self) -> None:
        self.store.update_config({"bot_token": "123:ABC", "proxy": ""})
        seen_params: list[str] = []
        real_cls = httpx.AsyncClient

        class MockClient(real_cls):
            def __init__(self, *args, **kwargs):
                def _handler(req: httpx.Request) -> httpx.Response:
                    seen_params.append(str(req.url.query, "utf-8"))
                    return httpx.Response(200, json=["not", "a", "dict"])

                super().__init__(*args, transport=httpx.MockTransport(_handler), **kwargs)

        with patch.object(tg.httpx, "AsyncClient", MockClient):
            with self.assertRaises(tg.TgError):
                asyncio.run(tg.bot_get_chat_id(self.store))
        self.assertTrue(any("offset=-20" in q and "limit=20" in q for q in seen_params))

    def test_qr_wait_loop_disconnects_before_marking_authorized(self) -> None:
        order: list[str] = []

        class FakeQr:
            url = "tg://login?token=abc"

            async def wait(self):
                return None

        fake_client = MagicMock()
        fake_client.get_me = AsyncMock(return_value=MagicMock(id=1, first_name="A", last_name="", username="a"))
        fake_client.session = MagicMock()
        fake_client.session.save = MagicMock(return_value="sess_str")

        async def _disconnect():
            order.append("disconnect")
            async with tg._qr_lock:
                order.append(f"status_during_disconnect={tg._qr.get('status')}")

        fake_client.disconnect = _disconnect

        async def _run():
            async with tg._qr_lock:
                tg._qr.clear()
                tg._qr.update({"seq": 7, "client": fake_client, "qr": FakeQr(), "status": "waiting"})
            await tg._qr_wait_loop(self.store, 7)
            async with tg._qr_lock:
                final_status = tg._qr.get("status")
                tg._qr.clear()
            return final_status

        final_status = asyncio.run(_run())
        self.assertEqual(final_status, "authorized")
        self.assertEqual(order, ["disconnect", "status_during_disconnect=waiting"])

    def test_ensure_locked_ignores_third_party_cf_cookie_and_challenge_title(self) -> None:
        bt = BrowserTransport()
        page = FakePage()
        cookie_seq = [
            [{"name": "cf_clearance", "domain": ".cloudflare.com"}],
            [{"name": "cf_chl_rc_ni", "domain": "jav.picix.us"}],
            [{"name": "cf_clearance", "domain": ".picix.us"}],
            [{"name": "cf_clearance", "domain": ".picix.us"}],
            [{"name": "cf_clearance", "domain": ".picix.us"}],
            [{"name": "cf_clearance", "domain": ".picix.us"}],
            [{"name": "cf_clearance", "domain": ".picix.us"}],
        ]
        title_seq = [
            "Just a moment...",
            "Just a moment...",
            "Just a moment...",
            "",
            "Loading https://jav.picix.us/Users/Login?uri=/Dashs",
            RuntimeError("Execution context was destroyed"),
            "用户登录 · Picix Jav",
        ]
        cookie_calls = 0

        async def _cookies(*_args, **_kwargs):
            nonlocal cookie_calls
            idx = min(cookie_calls, len(cookie_seq) - 1)
            cookie_calls += 1
            return cookie_seq[idx]

        async def _title():
            item = title_seq.pop(0) if title_seq else "用户登录 · Picix Jav"
            if isinstance(item, Exception):
                raise item
            return item

        goto_urls: list[str] = []

        async def _goto(url, wait_until="load", timeout=30000):
            goto_urls.append(url)
            return MagicMock(status=200)

        page.context.cookies = _cookies
        page.title = _title
        page.goto = _goto
        fake_mod = types.SimpleNamespace(launch_async=AsyncMock(return_value=FakeBrowser(page)))

        async def _noop_sleep(_s):
            return None

        with (
            patch.dict(sys.modules, {"cloakbrowser": fake_mod}),
            patch("app.picix.transport.asyncio.sleep", side_effect=_noop_sleep),
        ):
            got = asyncio.run(bt._ensure_locked())
        self.assertIs(got, page)
        self.assertEqual(cookie_calls, 7)
        self.assertTrue(goto_urls[-1].endswith("/favicon.ico"))

    def test_ensure_locked_retries_stable_goto_on_navigation_interruption(self) -> None:
        bt = BrowserTransport()
        page = FakePage()
        stable_attempts = 0

        async def _goto(url, wait_until="load", timeout=30000):
            nonlocal stable_attempts
            if url.endswith("/favicon.ico"):
                stable_attempts += 1
                if stable_attempts == 1:
                    raise RuntimeError(
                        'Page.goto: Navigation to "https://jav.picix.us/favicon.ico" '
                        'is interrupted by another navigation to "https://jav.picix.us/Users/Login"'
                    )
            return MagicMock(status=200)

        page.goto = _goto
        fake_mod = types.SimpleNamespace(launch_async=AsyncMock(return_value=FakeBrowser(page)))

        async def _noop_sleep(_s):
            return None

        with (
            patch.dict(sys.modules, {"cloakbrowser": fake_mod}),
            patch("app.picix.transport.asyncio.sleep", side_effect=_noop_sleep),
        ):
            got = asyncio.run(bt._ensure_locked())
        self.assertIs(got, page)
        self.assertEqual(stable_attempts, 2)


if __name__ == "__main__":
    unittest.main()
