from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import mall, service
from app.picix.client import PicixError
from app.picix.transport import TransportUnknown
from app.store import Store


class FakeClient:
    def __init__(self):
        self.calls: list[str] = []
        self.goods_calls = 0
        self.pay_calls = 0
        self.unlock_calls: list[int] = []
        self.unlock_behavior: dict[int, Exception | None] = {}
        self.packages_pages = [{"items": [{"id": 1, "total": 1, "used": 0}], "nextCursor": None}]
        self.goods_pages = [{"groups": {"package": [{"id": 1, "name": "轻量包", "amount": 30, "price": 450}]}, "nextCursor": None}]
        self.movies = [
            {"id": 101, "title": "Movie A", "movieListLinkId": 10, "isUnlock": False},
            {"id": 102, "title": "Movie B", "movieListLinkId": 11, "isUnlock": False},
        ]
        self.tasks_data = [
            {"code": "D_UL_1", "name": "每日解锁", "target": 1, "progress": {"progress": 0, "target": 1}},
            {"code": "M_UL_50", "name": "每月解锁", "target": 50, "progress": {"progress": 0, "target": 50}},
        ]
        self.raise_401_on_pkg_once = False
        self.raise_401_on_unlock_once: int | None = None
        self.raise_401_on_unlock_always = False

    async def tasks_list(self, session, after_id=0):
        return {"items": self.tasks_data, "nextCursor": None}

    async def accept_task(self, session, code):
        return {}

    async def packages_list_mine(self, session, cursor=None):
        self.calls.append("packages")
        if self.raise_401_on_pkg_once:
            self.raise_401_on_pkg_once = False
            raise PicixError(401, {"code": "UNAUTHORIZED"}, "/Packages/listMine")
        return self.packages_pages[0]

    async def mall_list_goods(self, session, after_id=0):
        self.goods_calls += 1
        return self.goods_pages[0]

    async def mall_pay_good(self, session, good_id, client_request_id):
        self.pay_calls += 1
        return {"orderCode": "ORD-1"}

    async def get_movie_list(self, session, list_id):
        return {"list": self.movies}

    async def unlock_movie(self, session, movie_id, movie_list_link_id=0):
        self.unlock_calls.append(movie_id)
        if self.raise_401_on_unlock_always:
            raise PicixError(401, {"code": "UNAUTHORIZED"}, "/Movies/unlock")
        if self.raise_401_on_unlock_once == movie_id:
            self.raise_401_on_unlock_once = None
            raise PicixError(401, {"code": "UNAUTHORIZED"}, "/Movies/unlock")
        exc = self.unlock_behavior.get(movie_id)
        if exc:
            raise exc
        return {}

    async def load_user_config(self, session):
        return {"points": 1500}


class PipelineAndMallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.session = {"token": "tok", "session_id": "sid", "priv_pem": "pem"}
        self.store.save_session(dict(self.session))

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_plan_unlocks_cycle_end_at_and_ignores_expired(self) -> None:
        now = time.time()
        tasks = [
            {
                "code": "M_UL_50",
                "target": 50,
                "cycleEndAt": int(now - 3600),  # 已过期，应忽略
                "progress": {"progress": 10},
            },
            {
                "code": "M_UL_ML_20",
                "target": 20,
                "cycleEndAt": int((now + 2 * 86400) * 1000),  # 毫秒，剩 2 天触发冲刺
                "progress": {"progress": 15},
            },
        ]
        plan = service.plan_unlocks(tasks, {"max_unlocks_per_run": 4, "monthly_unlocks_per_day": 1})
        self.assertTrue(plan["sprint"])
        self.assertEqual(plan["total"], 4)

        # periodEndsAt 也兼容
        tasks2 = [
            {"code": "M_UL_50", "target": 50, "periodEndsAt": int(now + 86400), "progress": {"progress": 48}}
        ]
        plan2 = service.plan_unlocks(tasks2, {"max_unlocks_per_run": 5, "monthly_unlocks_per_day": 0})
        self.assertTrue(plan2["sprint"])
        self.assertEqual(plan2["total"], 2)

    def test_finalize_skipped_failed_partial_force(self) -> None:
        d = {"errors": [], "unlocks": [], "accepted": [], "confirmed_unlocks": 0, "mall": {"action": "none"}}
        self.assertEqual(service._finalize(d, {"total": 0}, force=False), "skipped")
        self.assertEqual(service._finalize(d, {"total": 0}, force=True), "success")

        d_fail = {
            "errors": ["解锁失败"],
            "unlocks": [{"movieId": 1, "ok": False, "kind": "business"}],
            "accepted": [],
            "confirmed_unlocks": 0,
            "mall": {"action": "error"},
        }
        self.assertEqual(service._finalize(d_fail, {"total": 1}), "failed")

        d_bought = {
            "errors": ["某错误"],
            "unlocks": [],
            "accepted": [],
            "confirmed_unlocks": 0,
            "mall": {"action": "bought"},
        }
        self.assertEqual(service._finalize(d_bought, {"total": 1}), "partial")

    def test_retry_after_401_subtracts_already_done_and_preserves_plan(self) -> None:
        self.store.update_config(
            {"mall_enabled": True, "mall_good_id": 1, "unlock_list_ids": [10], "max_unlocks_per_run": 2, "monthly_unlocks_per_day": 1}
        )
        # 先验证 stage ② 401 上抛触发恢复：仅 1 次 401，恢复后购 1 包并完成 2 部解锁
        client = FakeClient()
        client.packages_pages = [{"items": [{"id": 1, "total": 1, "used": 0}], "nextCursor": None}]
        client.raise_401_on_pkg_once = True

        with (
            patch.object(service, "_handle_auth_failure", new=AsyncMock(return_value=True)) as mock_auth,
            patch.object(service, "_push", new=AsyncMock(return_value=True)),
        ):
            detail = asyncio.run(service.run_daily(self.store, client, trigger="manual"))
        self.assertEqual(mock_auth.await_count, 1)
        self.assertEqual(detail["confirmed_unlocks"], 2)
        self.assertEqual(client.pay_calls, 1)

        # 第 1 部已解锁且第 2 部 401 恢复后重试：need 扣减 already_done(1) -> 剩余 1 >= need(1)，不再买包！
        client2 = FakeClient()
        client2.packages_pages = [{"items": [{"id": 1, "total": 1, "used": 0}], "nextCursor": None}]
        client2.raise_401_on_unlock_once = 102
        self.store.update_config({"mall_enabled": True})
        # 让首次查包返回 2 次（不买），重试时返回 1 次（已扣掉 101），need=2-1=1 仍不买
        pkg_seq = [
            {"items": [{"id": 1, "total": 2, "used": 0}], "nextCursor": None},
            {"items": [{"id": 1, "total": 1, "used": 0}], "nextCursor": None},
        ]
        client2.packages_list_mine = AsyncMock(side_effect=pkg_seq)
        with (
            patch.object(service, "_handle_auth_failure", new=AsyncMock(return_value=True)),
            patch.object(service, "_push", new=AsyncMock(return_value=True)),
        ):
            d2 = asyncio.run(service.run_daily(self.store, client2, trigger="manual"))
        self.assertEqual(client2.pay_calls, 0)
        self.assertEqual(client2.unlock_calls.count(101), 1)
        self.assertEqual(d2["confirmed_unlocks"], 2)

        # 二次 401 失败时仍保留 detail["plan"]；因本轮已买包（has_action=True），状态应为 partial 防止补跑重买
        client3 = FakeClient()
        client3.raise_401_on_unlock_always = True
        with (
            patch.object(service, "_handle_auth_failure", new=AsyncMock(return_value=True)),
            patch.object(service, "_push", new=AsyncMock(return_value=True)),
        ):
            d3 = asyncio.run(service.run_daily(self.store, client3, trigger="manual"))
        self.assertIsNotNone(d3["plan"])
        self.assertEqual(d3["status"], "partial")

        # 若未买包且二次 401 失败：仍保留 detail["plan"]，且状态为 failed
        self.store.update_config({"mall_enabled": False})
        client4 = FakeClient()
        client4.raise_401_on_unlock_always = True
        with (
            patch.object(service, "_handle_auth_failure", new=AsyncMock(return_value=True)),
            patch.object(service, "_push", new=AsyncMock(return_value=True)),
        ):
            d4 = asyncio.run(service.run_daily(self.store, client4, trigger="manual"))
        self.assertIsNotNone(d4["plan"])
        self.assertEqual(d4["status"], "failed")

    def test_fmt_summary_escaping_large_num_bought_zero_and_cap(self) -> None:
        detail = {
            "plan": {"total": 20, "reason": "每日1+月度1"},
            "confirmed_unlocks": 1,
            "errors": ["坏 <tag> & " + "x" * 200] * 5,
            "unlocks": [{"movieId": i, "title": "<b>片名</b> " + "A" * 80, "ok": True} for i in range(15)],
            "accepted": [],
            "mall": {"action": "bought", "remaining": 0, "bought_amount": 0, "purchase": {"good_name": "包<1>", "price": 450}},
            "points": 1000000,
            "tasks_snapshot": [],
        }
        text = service._fmt_summary(detail, "partial")
        self.assertIn("1000000", text)
        self.assertNotIn("1e+06", text)
        self.assertNotIn("现可用", text)
        self.assertIn("&lt;tag&gt;", text)
        self.assertLessEqual(len(text), 4096)

    def test_mall_buy_status_classification_goods_reuse_and_pagination_dedup(self) -> None:
        c = FakeClient()
        c.packages_pages = [{"items": [{"id": 1, "total": 1, "used": 1}], "nextCursor": None}]
        # ensure_package 复用 goods：仅调用 1 次 mall_list_goods
        res = asyncio.run(mall.ensure_package(self.store, c, self.session, 1, need=2))
        self.assertEqual(res["action"], "bought")
        self.assertEqual(c.goods_calls, 1)

        # 500 -> unknown, 400 -> failed
        c.mall_pay_good = AsyncMock(side_effect=PicixError(500, {"msg": "boom"}, "/pay"))
        p500 = asyncio.run(mall.buy_good(self.store, c, self.session, 1, goods=[]))
        self.assertEqual(p500["status"], "unknown")

        c.mall_pay_good = AsyncMock(side_effect=PicixError(400, {"msg": "no points"}, "/pay"))
        p400 = asyncio.run(mall.buy_good(self.store, c, self.session, 1, goods=[]))
        self.assertEqual(p400["status"], "failed")

        # 重复游标防死循环叠加
        c.packages_list_mine = AsyncMock(return_value={"items": [{"id": 1, "total": 5, "used": 0}], "nextCursor": "dup"})
        pkgs = asyncio.run(mall.paginate_packages(c, self.session))
        self.assertEqual(len(pkgs), 2)

        c.mall_list_goods = AsyncMock(return_value={"groups": {"package": [{"id": 1}]}, "nextCursor": ""})
        goods = asyncio.run(mall.paginate_goods(c, self.session))
        self.assertEqual(len(goods), 1)

    def test_401_retry_skips_second_purchase_after_mall_unknown(self) -> None:
        self.store.update_config(
            {"mall_enabled": True, "mall_good_id": 1, "unlock_list_ids": [10], "max_unlocks_per_run": 2, "monthly_unlocks_per_day": 1}
        )
        client = FakeClient()
        client.packages_pages = [{"items": [], "nextCursor": None}]
        client.raise_401_on_unlock_once = 101

        async def _timeout_pay(session, good_id, cri):
            client.pay_calls += 1
            raise TransportUnknown("pay timeout")

        client.mall_pay_good = _timeout_pay
        with (
            patch.object(service, "_handle_auth_failure", new=AsyncMock(return_value=True)),
            patch.object(service, "_push", new=AsyncMock(return_value=True)),
        ):
            detail = asyncio.run(service.run_daily(self.store, client, trigger="manual"))
        self.assertEqual(client.pay_calls, 1)
        self.assertEqual((detail.get("mall") or {}).get("action"), "unknown")
        self.assertTrue(any("结果未知" in e or "购买未完成" in e for e in detail["errors"]))

    def test_401_recovery_failure_preserves_prior_errors_and_unlocks(self) -> None:
        self.store.update_config(
            {"mall_enabled": False, "unlock_list_ids": [10], "max_unlocks_per_run": 2, "monthly_unlocks_per_day": 1, "tg_auto_login": False}
        )
        client = FakeClient()
        client.unlock_behavior[101] = PicixError(400, {"msg": "no quota"}, "/Movies/unlock")
        client.raise_401_on_unlock_once = 102
        with (
            patch.object(service, "_handle_auth_failure", new=AsyncMock(return_value=False)),
            patch.object(service, "_push", new=AsyncMock(return_value=True)),
        ):
            detail = asyncio.run(service.run_daily(self.store, client, trigger="manual"))
        self.assertEqual(detail["status"], "failed")
        self.assertEqual(len(detail["unlocks"]), 1)
        self.assertTrue(any("101" in e for e in detail["errors"]))

    def test_monthly_state_ignores_expired_and_separates_sprint_deficit(self) -> None:
        now = time.time()
        # 仅过期月度任务 -> 不计入 pace 也不冲刺
        expired_only = [
            {"code": "M_UL_50", "target": 50, "cycleEndAt": int(now - 600), "progress": {"progress": 0}}
        ]
        p_exp = service.plan_unlocks(expired_only, {"max_unlocks_per_run": 5, "monthly_unlocks_per_day": 2})
        self.assertEqual(p_exp["monthly"], 0)
        self.assertFalse(p_exp["sprint"])
        self.assertEqual(p_exp["total"], 0)

        # 20天后到期的大缺口不得放大 2 天后到期小任务的冲刺数
        mixed = [
            {"code": "M_UL_50", "target": 50, "cycleEndAt": int(now + 20 * 86400), "progress": {"progress": 5}},
            {"code": "M_UL_ML_20", "target": 20, "cycleEndAt": int(now + 2 * 86400), "progress": {"progress": 18}},
        ]
        p_mix = service.plan_unlocks(mixed, {"max_unlocks_per_run": 6, "monthly_unlocks_per_day": 1})
        self.assertTrue(p_mix["sprint"])
        self.assertEqual(p_mix["total"], 2)
        self.assertIn("缺口2", p_mix["reason"])

    def test_run_unlocks_skips_list_on_transport_unknown(self) -> None:
        cfg = {"unlock_list_ids": [10, 20], "max_unlocks_per_run": 2}
        detail = {"steps": [], "errors": [], "unlocks": [], "accepted": []}
        client = FakeClient()

        async def _get_ml(session, list_id):
            if list_id == 10:
                raise TransportUnknown("list 10 timeout")
            return {"list": [client.movies[0]]}

        client.get_movie_list = _get_ml
        asyncio.run(service._run_unlocks(client, self.session, cfg, detail, {"total": 1, "reason": "test", "cap": 2}))
        self.assertEqual(client.unlock_calls, [101])
        self.assertTrue(any("10" in e for e in detail["errors"]))

    def test_tg_autosend_no_resurrect_and_auto_relogin_cancel_cleanup(self) -> None:
        # 若 login_pending 已被确认/登出清除，_tg_autosend 不得重新写入
        stale_pending = {"code": "abc", "issued_at": time.time()}
        with patch.object(service, "send_login_confirm", new=AsyncMock()) as mock_send:
            res = asyncio.run(service._tg_autosend(self.store, stale_pending))
        self.assertEqual(res, {})
        self.assertIsNone(self.store.get_login_pending())
        mock_send.assert_not_awaited()

        # auto_relogin 在等待确认阶段被取消时必须清理 from_relogin pending
        self.store.update_config({"tg_auto_login": True})
        client = FakeClient()
        client.get_login_code = AsyncMock(return_value={"code": "relog1", "priv_pem": "pem"})

        async def _run_cancel():
            with patch.object(service, "send_login_confirm", new=AsyncMock()):
                t = asyncio.create_task(service.auto_relogin(self.store, client))
                await asyncio.sleep(0.05)
                self.assertIsNotNone(self.store.get_login_pending())
                t.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t

        asyncio.run(_run_cancel())
        self.assertIsNone(self.store.get_login_pending())

    def test_fmt_summary_truncation_loop_over_limit(self) -> None:
        detail = {
            "plan": {"total": 30, "reason": "每日1+月度1"},
            "confirmed_unlocks": 30,
            "errors": ["超长错误 " + ("错" * 160)] * 25,
            "unlocks": [{"movieId": i, "title": "超长影片名称" * 12, "ok": True} for i in range(40)],
            "accepted": [{"code": f"T_{i}", "name": "任务名" * 8} for i in range(15)],
            "mall": {"action": "bought", "remaining": 5, "bought_amount": 10, "purchase": {"good_name": "资源包", "price": 100}},
            "points": 99999,
            "tasks_snapshot": [],
        }
        text = service._fmt_summary(detail, "partial")
        self.assertLessEqual(len(text), 3950)
        self.assertEqual(text.count("<b>"), text.count("</b>"))

    def test_enrich_packages_total_zero_and_buy_good_cancelled(self) -> None:
        enriched = mall.enrich_packages(
            [{"id": 1, "total": 0, "used": 0}],
            [{"id": 9, "name": "邀请码", "amount": None}],
        )
        self.assertFalse(enriched[0].get("name"))

        client = FakeClient()

        async def _cancel_pay(session, good_id, cri):
            raise asyncio.CancelledError()

        client.mall_pay_good = _cancel_pay
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(mall.buy_good(self.store, client, self.session, 1, goods=[]))
        purchases = self.store.list_purchases(limit=1)
        self.assertEqual(purchases[0]["status"], "unknown")

    def test_handle_auth_failure_propagates_specific_reason_to_errors_and_notify(self) -> None:
        # 场景 A：getLoginCode 被 Cloudflare 403 拦截
        self.store.update_config({"tg_auto_login": True})
        client = FakeClient()
        client.get_login_code = AsyncMock(
            side_effect=PicixError(
                403,
                {"raw": "<html><title>Just a moment...</title></html>"},
                "/api/adult/Users/getLoginCode",
            )
        )
        pushed: list[str] = []

        async def _fake_push(store, text, parse_mode=None):
            pushed.append(text)
            return True

        detail_a: dict = {"steps": [], "errors": []}
        with patch.object(service, "_push", side_effect=_fake_push):
            ok_a = asyncio.run(service._handle_auth_failure(self.store, client, detail_a))
        self.assertFalse(ok_a)
        self.assertIn("Cloudflare 拦截", detail_a["errors"][-1])
        self.assertIn("HTTP 403", detail_a["errors"][-1])
        self.assertTrue(pushed and "Cloudflare 拦截" in pushed[-1])

        # 场景 B：TG 自动确认失败（清理当日去重键以便再次验证推送）
        self.store.delete(f"notify:session:{service._local_date(self.store)}:fail")
        client.get_login_code = AsyncMock(return_value={"code": "relog2", "priv_pem": "pem"})
        detail_b: dict = {"steps": [], "errors": []}
        with (
            patch.object(
                service,
                "send_login_confirm",
                new=AsyncMock(side_effect=service.TgError("Telegram 会话已失效，请重新扫码连接")),
            ),
            patch.object(service, "_push", side_effect=_fake_push),
        ):
            ok_b = asyncio.run(service._handle_auth_failure(self.store, client, detail_b))
        self.assertFalse(ok_b)
        self.assertIsNone(self.store.get_login_pending())
        self.assertIn("TG 自动确认失败", detail_b["errors"][-1])
        self.assertIn("Telegram 会话已失效", detail_b["errors"][-1])
        self.assertIn("Telegram 会话已失效", pushed[-1])

        # 场景 C：未开启 TG 自动重登
        self.store.delete(f"notify:session:{service._local_date(self.store)}:fail")
        self.store.update_config({"tg_auto_login": False})
        detail_c: dict = {"steps": [], "errors": []}
        with patch.object(service, "_push", side_effect=_fake_push):
            ok_c = asyncio.run(service._handle_auth_failure(self.store, client, detail_c))
        self.assertFalse(ok_c)
        self.assertIn("未开启 TG 自动重登", detail_c["errors"][-1])
        self.assertIn("未开启自动重登", pushed[-1])


if __name__ == "__main__":
    unittest.main()
