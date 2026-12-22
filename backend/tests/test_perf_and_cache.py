from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app import main as app_main
from app.cache import ResponseCache
from app.picix.signing import load_private_key_pem, new_private_key, private_key_pem, sign_request
from app.picix.transport import BrowserTransport, reset_transport
from app.store import Store


class FakeAsyncPage:
    def __init__(self, delay: float = 0.15):
        self.delay = delay
        self.closed = False
        self.context = MagicMock()
        self.context.cookies = AsyncMock(return_value=[{"name": "cf_clearance", "value": "ok"}])

    def is_closed(self) -> bool:
        return self.closed

    async def goto(self, url, wait_until="load", timeout=30000):
        return MagicMock(status=200)

    async def evaluate(self, script, args):
        await asyncio.sleep(self.delay)
        return {"status": 200, "text": '{"success":true,"data":{}}'}


class FakeAsyncBrowser:
    def __init__(self, page: FakeAsyncPage):
        self._page = page
        self.closed = False

    def is_connected(self) -> bool:
        return not self.closed

    async def new_page(self):
        return self._page

    async def close(self):
        self.closed = True


class PerfAndCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.store = Store(self.data_dir)

    def tearDown(self) -> None:
        asyncio.run(reset_transport())
        self.store.close()
        self.tmp.cleanup()

    def test_store_persistent_conn_and_config_cache_isolation(self) -> None:
        t0 = time.perf_counter()
        for i in range(100):
            self.store.put(f"k:{i}", {"i": i})
            self.assertEqual(self.store.get(f"k:{i}")["i"], i)
        for _ in range(200):
            cfg = self.store.get_config()
            cfg["accept_task_codes"].append("MUTATED")
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 2.0, f"persistent SQLite too slow: {elapsed:.3f}s")
        # 外部篡改返回副本不应污染内部缓存
        self.assertNotIn("MUTATED", self.store.get_config()["accept_task_codes"])

        self.store.update_config({"schedule_time": "08:30"})
        self.assertEqual(self.store.get_config()["schedule_time"], "08:30")
        self.store.delete("config")
        self.assertEqual(self.store.get_config()["schedule_time"], "09:00")

    def test_signing_lru_cache(self) -> None:
        pem = private_key_pem(new_private_key())
        k1 = load_private_key_pem(pem)
        k2 = load_private_key_pem(pem)
        self.assertIs(k1, k2)
        h1 = sign_request("session", "tok-abc", "GET", "/adult/Tasks/list", "", k1, now=1700000000)
        h2 = sign_request("session", "tok-abc", "GET", "/adult/Tasks/list", "", k2, now=1700000000)
        self.assertIn("X-Picix-Proof-Signature", h1)
        self.assertNotEqual(h1["X-Picix-Proof-Nonce"], h2["X-Picix-Proof-Nonce"])

    def test_response_cache_swr_singleflight_invalidate_and_error_skip(self) -> None:
        async def _run() -> None:
            cache = ResponseCache()
            calls = 0

            async def _fetcher():
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.05)
                return {"n": calls}

            # 并发 miss 合并为 1 次 single-flight
            r1, r2 = await asyncio.gather(
                cache.get_or_fetch("k", 10.0, _fetcher),
                cache.get_or_fetch("k", 10.0, _fetcher),
            )
            self.assertEqual(calls, 1)
            self.assertEqual(r1[0]["n"], 1)
            self.assertEqual(r2[0]["n"], 1)

            # fresh hit 直接返回 cache
            val, src = await cache.get_or_fetch("k", 10.0, _fetcher)
            self.assertEqual(src, "cache")
            self.assertEqual(val["n"], 1)
            self.assertEqual(calls, 1)

            # stale 先行返回旧值，后台异步刷新
            cache.set_stale("k", {"n": 1}, 10.0)
            val_s, src_s = await cache.get_or_fetch("k", 10.0, _fetcher, allow_stale=True)
            self.assertEqual(src_s, "stale")
            self.assertEqual(val_s["n"], 1)
            await asyncio.sleep(0.1)
            val_f, src_f = await cache.get_or_fetch("k", 10.0, _fetcher)
            self.assertEqual(src_f, "cache")
            self.assertEqual(val_f["n"], 2)

            # invalidate 期间在途旧请求不得回写
            gate = asyncio.Event()

            async def _slow():
                await gate.wait()
                return {"n": 999}

            t = asyncio.create_task(cache.get_or_fetch("race", 10.0, _slow, force=True))
            await asyncio.sleep(0.02)
            cache.invalidate("race")
            gate.set()
            await t
            self.assertEqual(cache.peek("race"), (None, False))

            # should_cache=False 不缓存错误载荷
            err_res, err_src = await cache.get_or_fetch(
                "err", 10.0, AsyncMock(return_value={"api_error": "boom"}), should_cache=lambda d: "api_error" not in d
            )
            self.assertEqual(err_src, "live")
            self.assertIn("api_error", err_res)
            self.assertEqual(cache.peek("err"), (None, False))
            await cache.close()

        asyncio.run(_run())

    def test_cache_invalidate_detaches_inflight_and_consumes_cancelled_waiter_exc(self) -> None:
        async def _run() -> None:
            cache = ResponseCache()
            gate = asyncio.Event()
            calls = 0

            async def _fetch():
                nonlocal calls
                calls += 1
                n = calls
                if n == 1:
                    await gate.wait()
                return {"n": n}

            t_old = asyncio.create_task(cache.get_or_fetch("k", 10.0, _fetch, force=True))
            await asyncio.sleep(0.02)
            cache.invalidate("k")
            val_new, src_new = await cache.get_or_fetch("k", 10.0, _fetch, force=True)
            self.assertEqual(src_new, "live")
            self.assertEqual(val_new["n"], 2)
            gate.set()
            val_old, _ = await t_old
            self.assertEqual(val_old["n"], 1)
            # 缓存仍应保留新值 2，未被旧值 1 覆写
            self.assertEqual(cache.peek("k"), ({"n": 2}, True))

            # clear() 同样剥离在途任务
            gate2 = asyncio.Event()
            c2 = 0

            async def _fetch2():
                nonlocal c2
                c2 += 1
                n = c2
                if n == 1:
                    await gate2.wait()
                return {"n": n}

            t_old2 = asyncio.create_task(cache.get_or_fetch("k2", 10.0, _fetch2, force=True))
            await asyncio.sleep(0.02)
            cache.clear()
            v2, _ = await cache.get_or_fetch("k2", 10.0, _fetch2, force=True)
            self.assertEqual(v2["n"], 2)
            gate2.set()
            await t_old2
            self.assertEqual(cache.peek("k2"), ({"n": 2}, True))

            # 前台 waiter 取消后，上游抛错不应泄漏未检索异常
            err_gate = asyncio.Event()
            unretrieved: list[dict] = []
            loop = asyncio.get_running_loop()
            prev_handler = loop.get_exception_handler()
            loop.set_exception_handler(lambda _lp, ctx: unretrieved.append(ctx))
            try:
                async def _boom():
                    await err_gate.wait()
                    raise RuntimeError("late boom")

                tw = asyncio.create_task(cache.get_or_fetch("boom", 10.0, _boom, force=True))
                await asyncio.sleep(0.02)
                tw.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await tw
                err_gate.set()
                await asyncio.sleep(0.05)
                await cache.close()
            finally:
                loop.set_exception_handler(prev_handler)
            self.assertEqual(unretrieved, [])

        asyncio.run(_run())

    def test_status_snapshot_cold_start_only_and_no_post_logout_writeback(self) -> None:
        from app import service
        from app.picix.client import PicixError

        # 冷启动预种快照：只在 lifespan 植入一次，mutation 后非 refresh /api/status 不复活旧快照
        s_init = Store(self.data_dir)
        s_init.save_session({"token": "tok", "session_id": "sid", "priv_pem": "pem"})
        s_init.put("status_snapshot", {"tasks": [], "user_config": {"points": 111}})
        s_init.close()

        with (
            patch.object(app_main, "DATA_DIR", self.data_dir),
            patch.object(app_main.Scheduler, "startup_catchup", new=AsyncMock()),
        ):
            with TestClient(app_main.app) as client:
                with patch.object(app_main, "fetch_status_remote", new=AsyncMock(return_value={"tasks": [], "user_config": {"points": 111}})):
                    r_cold = client.get("/api/status")
                    self.assertEqual(r_cold.headers.get("X-Cache"), "stale")
                    self.assertEqual(r_cold.json()["user_config"]["points"], 111)

                # buy 清理快照与缓存后，下一次普通 /api/status 应走 live 而非复活旧 111 快照
                with patch.object(app_main, "buy_good", new=AsyncMock(return_value={"status": "success"})):
                    client.post("/api/mall/buy", json={"good_id": 1})
                async def _live_remote(store, cli, sess):
                    return {"tasks": [], "user_config": {"points": 222}}
                with patch.object(app_main, "fetch_status_remote", side_effect=_live_remote):
                    r_after = client.get("/api/status")
                self.assertEqual(r_after.headers.get("X-Cache"), "live")
                self.assertEqual(r_after.json()["user_config"]["points"], 222)

                # 登出或换号后，在途 fetch_status_remote 不得回写旧快照或误标 session_invalid
                old_sess = {"token": "tok_old", "session_id": "sid_old", "priv_pem": "pem"}
                new_sess = {"token": "tok_new", "session_id": "sid_new", "priv_pem": "pem"}
                app_main.app.state.store.save_session(dict(new_sess))
                fake_cli = MagicMock()
                fake_cli.load_user_config = AsyncMock(return_value={"points": 999})
                with patch.object(service, "_collect_tasks_async", new=AsyncMock(return_value=[])):
                    asyncio.run(service.fetch_status_remote(app_main.app.state.store, fake_cli, old_sess))
                self.assertIsNone(app_main.app.state.store.get("status_snapshot"))

                fake_cli.load_user_config = AsyncMock(side_effect=PicixError(401, {}, "/x"))
                with patch.object(service, "_collect_tasks_async", new=AsyncMock(return_value=[])):
                    asyncio.run(service.fetch_status_remote(app_main.app.state.store, fake_cli, old_sess))
                self.assertIsNone(app_main.app.state.store.get("session_invalid"))

    def test_transport_concurrent_get_and_serial_post(self) -> None:
        async def _run() -> None:
            bt = BrowserTransport()
            page = FakeAsyncPage(delay=0.15)
            browser = FakeAsyncBrowser(page)
            fake_mod = types.SimpleNamespace(launch_async=AsyncMock(return_value=browser))
            with patch.dict(sys.modules, {"cloakbrowser": fake_mod}):
                # 先完成冷启动
                await bt.fetch("GET", "https://jav.picix.us/api/adult/a", {}, None)
                t0 = time.perf_counter()
                await asyncio.gather(
                    bt.fetch("GET", "https://jav.picix.us/api/adult/b", {}, None),
                    bt.fetch("GET", "https://jav.picix.us/api/adult/c", {}, None),
                )
                get_elapsed = time.perf_counter() - t0
                self.assertLess(get_elapsed, 0.25, f"GET requests did not multiplex: {get_elapsed:.3f}s")

                t1 = time.perf_counter()
                await asyncio.gather(
                    bt.fetch("POST", "https://jav.picix.us/api/adult/p1", {}, "{}"),
                    bt.fetch("POST", "https://jav.picix.us/api/adult/p2", {}, "{}"),
                )
                post_elapsed = time.perf_counter() - t1
                self.assertGreaterEqual(post_elapsed, 0.28, f"POST requests overlapped: {post_elapsed:.3f}s")

        asyncio.run(_run())

    def test_status_swr_refresh_logout_gzip_and_immutable_assets(self) -> None:
        with patch.object(app_main, "DATA_DIR", self.data_dir):
            with TestClient(app_main.app) as client:
                app_main.app.state.store.save_session(
                    {"token": "tok", "session_id": "sid", "priv_pem": "pem"}
                )
                calls = 0

                async def _fake_remote(store, cli, sess):
                    nonlocal calls
                    calls += 1
                    snap = {"tasks": [{"code": "D_UL_1", "name": f"任务{calls}"}], "user_config": {"points": 1000 + calls}}
                    store.put("status_snapshot", snap)
                    return snap

                with patch.object(app_main, "fetch_status_remote", side_effect=_fake_remote):
                    r1 = client.get("/api/status", headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(r1.status_code, 200)
                    self.assertEqual(r1.headers.get("X-Cache"), "live")
                    self.assertEqual(r1.json()["user_config"]["points"], 1001)

                    r2 = client.get("/api/status")
                    self.assertEqual(r2.headers.get("X-Cache"), "cache")
                    self.assertEqual(r2.json()["user_config"]["points"], 1001)
                    self.assertEqual(calls, 1)

                    r3 = client.get("/api/status?refresh=1")
                    self.assertEqual(r3.headers.get("X-Cache"), "live")
                    self.assertEqual(r3.json()["user_config"]["points"], 1002)
                    self.assertEqual(calls, 2)

                    # logout 前确实存在快照，登出后清空缓存与 status_snapshot
                    self.assertIsNotNone(app_main.app.state.store.get("status_snapshot"))
                    client.post("/api/logout")
                    self.assertIsNone(app_main.app.state.store.get("status_snapshot"))
                    self.assertEqual(app_main.app.state.cache.peek("status"), (None, False))

                # 验证 /assets 返回强缓存头
                assets_dir = app_main.FRONTEND_DIST / "assets"
                if assets_dir.is_dir():
                    js_file = next(assets_dir.glob("index-*.js"), None)
                    if js_file is not None:
                        ra = client.get(f"/assets/{js_file.name}", headers={"Accept-Encoding": "gzip"})
                        self.assertEqual(ra.status_code, 200)
                        self.assertIn("immutable", ra.headers.get("cache-control", ""))
                        self.assertEqual(ra.headers.get("content-encoding"), "gzip")


if __name__ == "__main__":
    unittest.main()
