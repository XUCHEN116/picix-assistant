from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app import main as app_main
from app.scheduler import Scheduler
from app.picix.transport import TransportUnknown
from app.store import Store
from app.version import APP_VERSION


class ApiAndStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.store = Store(self.data_dir)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_httpx_logger_suppressed(self) -> None:
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertGreaterEqual(logging.getLogger("httpcore").level, logging.WARNING)

    def test_put_config_rejects_invalid_schedule_without_mutating_db(self) -> None:
        with patch.object(app_main, "DATA_DIR", self.data_dir):
            with TestClient(app_main.app) as client:
                before = client.get("/api/config").json()["schedule_time"]
                for bad in ("25:00", "", "09：00", "12:60"):
                    resp = client.put("/api/config", json={"schedule_time": bad})
                    self.assertEqual(resp.status_code, 400, bad)
                after = client.get("/api/config").json()["schedule_time"]
                self.assertEqual(after, before)

    def test_apply_config_file_parses_bool_and_skips_invalid(self) -> None:
        cfg_file = self.data_dir / "config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "mall_enabled": "false",
                    "tg_auto_login": "true",
                    "schedule_time": "29:99",
                    "timezone": "No/SuchZone",
                    "max_unlocks_per_run": 999,
                    "monthly_unlocks_per_day": 3,
                }
            ),
            encoding="utf-8",
        )
        applied = self.store.apply_config_file()
        cfg = self.store.get_config()
        self.assertIn("mall_enabled", applied)
        self.assertFalse(cfg["mall_enabled"])
        self.assertTrue(cfg["tg_auto_login"])
        self.assertEqual(cfg["schedule_time"], "09:00")
        self.assertEqual(cfg["timezone"], "Asia/Shanghai")
        self.assertEqual(cfg["max_unlocks_per_run"], 2)
        self.assertEqual(cfg["monthly_unlocks_per_day"], 3)

    def test_finish_run_prunes_to_500_rows(self) -> None:
        for i in range(505):
            rid = self.store.start_run("manual")
            self.store.finish_run(rid, "skipped", {"idx": i})
        with self.store._conn() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        self.assertEqual(cnt, 500)

    def test_startup_catchup_cross_midnight_and_same_day(self) -> None:
        self.store.update_config({"schedule_time": "00:00", "timezone": "Asia/Shanghai"})
        tz = ZoneInfo("Asia/Shanghai")
        now = datetime.now(tz)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday_ts = (today_start - timedelta(minutes=2)).timestamp()
        today_finish_ts = (today_start + timedelta(minutes=1)).timestamp()

        with self.store._conn() as conn:
            conn.execute(
                "INSERT INTO runs(started_at, finished_at, status, trigger, detail) VALUES(?,?,?,?,?)",
                (yesterday_ts, today_finish_ts, "success", "manual", "{}"),
            )

        called: list[str] = []

        async def fake_job(trigger: str, *args):
            called.append(trigger)

        sched = Scheduler(self.store, fake_job)
        sched._startup_check_done = True
        asyncio.run(sched.startup_catchup())
        self.assertEqual(called, ["startup"])

        # 今日启动的成功记录应跳过补跑
        called.clear()
        with self.store._conn() as conn:
            conn.execute(
                "INSERT INTO runs(started_at, finished_at, status, trigger, detail) VALUES(?,?,?,?,?)",
                (time.time(), time.time(), "success", "startup", "{}"),
            )
        asyncio.run(sched.startup_catchup())
        self.assertEqual(called, [])

    def test_api_limits_unknown_api_404_and_package_enrichment(self) -> None:
        with patch.object(app_main, "DATA_DIR", self.data_dir):
            with TestClient(app_main.app) as client:
                self.assertEqual(client.get("/api/runs?limit=-1").status_code, 422)
                self.assertEqual(client.get("/api/mall/purchases?limit=-1").status_code, 422)
                if app_main.FRONTEND_DIST.is_dir():
                    self.assertEqual(client.get("/api/does-not-exist").status_code, 404)

                # 登录态 mock 验证 /api/mall/packages 名称补齐
                app_main.app.state.store.save_session(
                    {"token": "tok", "session_id": "sid", "priv_pem": "pem"}
                )
                with (
                    patch.object(app_main, "paginate_packages", new=AsyncMock(return_value=[{"id": 1, "total": 30, "used": 4}])),
                    patch.object(app_main, "list_goods_safe", new=AsyncMock(return_value=[{"id": 7, "name": "资源轻量包", "amount": 30}])),
                    patch("app.picix.client.PicixClient.traffic_summary", new=AsyncMock(return_value={"canStream": True})),
                ):
                    r = client.get("/api/mall/packages")
                self.assertEqual(r.status_code, 200)
                data = r.json()
                self.assertEqual(data["items"][0]["name"], "资源轻量包")


    def test_api_status_version_and_transport_unknown_graceful(self) -> None:
        with patch.object(app_main, "DATA_DIR", self.data_dir):
            with TestClient(app_main.app) as client:
                r0 = client.get("/api/status")
                self.assertEqual(r0.status_code, 200)
                d0 = r0.json()
                self.assertFalse(d0["logged_in"])
                self.assertEqual(d0["version"], APP_VERSION)

                app_main.app.state.store.save_session(
                    {"token": "tok", "session_id": "sid", "priv_pem": "pem"}
                )
                with (
                    patch("app.service._collect_tasks_async", new=AsyncMock(side_effect=TransportUnknown("timeout"))),
                    patch("app.picix.client.PicixClient.load_user_config", new=AsyncMock(return_value={})),
                ):
                    r1 = client.get("/api/status")
                self.assertEqual(r1.status_code, 200)
                d1 = r1.json()
                self.assertTrue(d1["logged_in"])
                self.assertIn("timeout", d1["api_error"])


    def test_store_commit_failure_row_factory_list_validation_and_clear_session(self) -> None:
        s = Store(self.data_dir)
        try:
            # list_runs / mark_interrupted_runs 不得污染持久连接的 row_factory
            s.start_run("manual")
            self.assertIsNone(s._db.row_factory)
            s.list_runs(limit=5)
            self.assertIsNone(s._db.row_factory)
            self.assertEqual(s.mark_interrupted_runs(), 1)
            self.assertIsNone(s._db.row_factory)

            # apply_config_file 跳过元素类型非法或布尔混入的列表
            cfg_file = self.data_dir / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "unlock_list_ids": [1, "bad"],
                        "accept_task_codes": ["D_UL_1", 123],
                        "max_unlocks_per_run": 3,
                    }
                ),
                encoding="utf-8",
            )
            applied = s.apply_config_file()
            self.assertIn("max_unlocks_per_run", applied)
            self.assertNotIn("unlock_list_ids", applied)
            self.assertNotIn("accept_task_codes", applied)

            # clear_session 原子删除全部 4 个会话相关键
            s.save_session({"token": "t", "session_id": "s", "priv_pem": "p"})
            s.put("login_pending", {"code": "c"})
            s.put("status_snapshot", {"tasks": []})
            s.put("session_invalid", time.time())
            s.clear_session()
            for k in ("session", "login_pending", "status_snapshot", "session_invalid"):
                self.assertIsNone(s.get(k))

            # update_config 若提交失败不得污染 _config_cache
            before = s.get_config()["max_unlocks_per_run"]

            class _FailCtx:
                def __enter__(self_inner):
                    return s._db

                def __exit__(self_inner, exc_type, exc, tb):
                    s._db.rollback()
                    raise RuntimeError("commit failed")

            with patch.object(s, "_conn", return_value=_FailCtx()):
                with self.assertRaises(RuntimeError):
                    s.update_config({"max_unlocks_per_run": 9})
            self.assertEqual(s.get_config()["max_unlocks_per_run"], before)
        finally:
            s.close()

    def test_scheduler_delayed_retry_lifecycle(self) -> None:
        async def _run() -> None:
            s = Store(self.data_dir)
            s.save_session({"token": "t", "session_id": "sid", "priv_pem": "p"})
            tz = ZoneInfo("Asia/Shanghai")
            now = datetime.now(tz)
            # 将日常调度设在 23:59，避免靠近调度时刻导致跳过重试
            s.update_config({"schedule_time": "23:59", "timezone": "Asia/Shanghai", "tg_auto_login": False})

            triggers: list[str] = []
            outcomes: list[dict[str, str]] = [
                {"status": "failed"},
                {"status": "failed"},
                {"status": "success"},
            ]

            async def _job(trigger: str, force: bool = False):
                triggers.append(trigger)
                return outcomes.pop(0)

            sched = Scheduler(s, _job, retry_delays=(30, 60))
            sched.apply_config()
            sched.start()
            try:
                # 1. 定时任务 failed -> 安排第 1 次重试，且 next_run_time 指向更早的 retry
                if now.hour < 23 or now.minute < 50:
                    await sched._run_scheduled()
                    self.assertEqual(triggers, ["schedule"])
                    retry_job = sched._scheduler.get_job("daily_retry")
                    self.assertIsNotNone(retry_job)
                    self.assertEqual(sched.next_run_time(), retry_job.next_run_time.isoformat())

                    # 第 1 次重试仍 failed -> 安排第 2 次重试
                    await sched._run_retry(1)
                    self.assertEqual(triggers, ["schedule", "retry"])
                    self.assertIsNotNone(sched._scheduler.get_job("daily_retry"))

                    # 第 2 次重试成功 -> 不再安排新重试
                    sched._cancel_retry()
                    await sched._run_retry(2)
                    self.assertEqual(triggers, ["schedule", "retry", "retry"])
                    self.assertIsNone(sched._scheduler.get_job("daily_retry"))

                # 2. partial / skipped / success / session_invalid(未开自动重登) 均不安排重试
                for st in ("partial", "skipped", "success"):
                    self.assertFalse(sched._should_retry({"status": st}))
                s.put("session_invalid", time.time())
                self.assertFalse(sched._should_retry({"status": "failed"}))
                s.update_config({"tg_auto_login": True})
                self.assertTrue(sched._should_retry({"status": "failed"}))
                s.delete("session_invalid")

                # 3. 手动执行 success 取消待执行重试；若今日已成功，_run_retry 跳过
                sched._schedule_retry(1)
                if now.hour < 23 or now.minute < 50:
                    self.assertIsNotNone(sched._scheduler.get_job("daily_retry"))
                outcomes.append({"status": "success"})
                await sched.run_manual()
                self.assertIsNone(sched._scheduler.get_job("daily_retry"))

                rid = s.start_run("schedule")
                s.finish_run(rid, "success", {})
                before_n = len(triggers)
                await sched._run_retry(1)
                self.assertEqual(len(triggers), before_n)

                # 4. 超过重试上限不再安排
                sched._schedule_retry(3)
                self.assertIsNone(sched._scheduler.get_job("daily_retry"))
            finally:
                sched.shutdown()
                s.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
