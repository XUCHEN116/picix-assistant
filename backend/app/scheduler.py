"""APScheduler 封装：每日固定时间执行 + 启动补跑。

补跑规则：应用启动时若「今天已过调度时刻」且「今天尚无成功/部分成功运行记录」，
立即补跑一次（trigger=startup），避免容器重启/停机错过当日任务。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from .store import Store, parse_schedule

log = logging.getLogger("picix.scheduler")

RETRY_DELAYS_SECONDS: tuple[int, ...] = (15 * 60, 30 * 60)

__all__ = ["RETRY_DELAYS_SECONDS", "Scheduler", "parse_schedule"]


class Scheduler:
    def __init__(
        self,
        store: Store,
        job: Callable[..., Awaitable[Any]],
        *,
        retry_delays: tuple[int, ...] = RETRY_DELAYS_SECONDS,
    ):
        self.store = store
        self.job = job
        self._retry_delays = tuple(int(d) for d in retry_delays if int(d) > 0)
        self._scheduler = AsyncIOScheduler()
        self._lock = asyncio.Lock()
        self._startup_check_done = False

    def apply_config(self) -> None:
        """按 store 当前配置重建 cron 触发器。"""
        cfg = self.store.get_config()
        hour, minute = parse_schedule(cfg["schedule_time"])
        tz = ZoneInfo(cfg["timezone"])
        if self._scheduler.get_job("daily"):
            self._scheduler.remove_job("daily")
        self._scheduler.add_job(
            self._run_scheduled,
            CronTrigger(hour=hour, minute=minute, timezone=tz),
            id="daily",
            name="picix daily tasks",
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )
        log.info("调度已设置: %02d:%02d %s", hour, minute, cfg["timezone"])

    def start(self) -> None:
        self._scheduler.start()
        self._startup_check_done = True

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    def next_run_time(self) -> str | None:
        if not self._scheduler.running:
            return None
        times = []
        for job_id in ("daily", "daily_retry"):
            job = self._scheduler.get_job(job_id)
            if job and job.next_run_time:
                times.append(job.next_run_time)
        return min(times).isoformat() if times else None

    def _has_completed_today(self, now: datetime, tz: ZoneInfo) -> bool:
        runs = self.store.list_runs(limit=30)
        for r in runs:
            if not r.get("started_at"):
                continue
            started_local = datetime.fromtimestamp(float(r["started_at"]), tz)
            if started_local.date() < now.date():
                break  # 列表按 id/started_at 倒序，越过今天即无当天记录
            if started_local.date() > now.date():
                continue  # 兼容时钟回拨/时区调整产生的未来日期记录
            if r.get("status") in ("success", "partial"):
                return True
        return False

    def _cancel_retry(self) -> None:
        if self._scheduler.get_job("daily_retry"):
            self._scheduler.remove_job("daily_retry")

    def _should_retry(self, result: Any, exc: BaseException | None = None) -> bool:
        if isinstance(exc, asyncio.CancelledError):
            return False
        if exc is None and (not isinstance(result, dict) or result.get("status") != "failed"):
            return False
        if not self.store.get_session():
            return False
        cfg = self.store.get_config()
        if self.store.get("session_invalid") and not cfg.get("tg_auto_login"):
            return False
        return True

    def _schedule_retry(self, next_attempt: int) -> None:
        idx = next_attempt - 1
        if idx < 0 or idx >= len(self._retry_delays):
            log.info("当日自动重试已达上限（%d 次），不再重试", len(self._retry_delays))
            return
        if not self._scheduler.running:
            return
        cfg = self.store.get_config()
        tz = ZoneInfo(cfg["timezone"])
        now = datetime.now(tz)
        delay_sec = self._retry_delays[idx]
        run_at = now + timedelta(seconds=delay_sec)
        if run_at.date() != now.date():
            log.info("自动重试时间 %s 已跨午夜，跳过安排", run_at.isoformat())
            return
        daily_job = self._scheduler.get_job("daily")
        if daily_job and daily_job.next_run_time:
            if run_at >= daily_job.next_run_time - timedelta(minutes=5):
                log.info("下次定时任务即将触发（%s），跳过自动重试", daily_job.next_run_time.isoformat())
                return
        self._scheduler.add_job(
            self._run_retry,
            DateTrigger(run_date=run_at),
            args=[next_attempt],
            id="daily_retry",
            name="picix daily retry",
            replace_existing=True,
            misfire_grace_time=1800,
            coalesce=True,
            max_instances=1,
        )
        log.info("已安排第 %d/%d 次自动重试: %s（%ds 后）", next_attempt, len(self._retry_delays), run_at.isoformat(), delay_sec)

    async def _run_with_guard(self, trigger: str, *args: Any) -> Any:
        """执行任务并兜底 CancelledError：中断时保留已有 detail 并标记 failed。"""
        try:
            return await self.job(trigger, *args)
        except asyncio.CancelledError:
            for r in self.store.list_runs(limit=20):
                if r.get("status") == "running":
                    detail = r.get("detail") if isinstance(r.get("detail"), dict) else {}
                    errs = detail.setdefault("errors", [])
                    if "任务被中断" not in errs:
                        errs.append("任务被中断")
                    self.store.finish_run(int(r["id"]), "failed", detail)
            log.warning("任务 %s 被中断，running 记录已标记 failed", trigger)
            raise

    async def _run_scheduled(self) -> None:
        self._cancel_retry()
        result: Any = None
        exc: BaseException | None = None
        async with self._lock:
            try:
                result = await self._run_with_guard("schedule")
            except Exception as e:  # noqa: BLE001 — 定时任务失败记日志并按规则安排重试
                exc = e
                log.error("定时任务执行异常: %r", e)
        if self._should_retry(result, exc):
            self._schedule_retry(1)

    async def _run_retry(self, attempt: int) -> None:
        if self._lock.locked():
            log.info("自动重试跳过：已有任务在执行")
            return
        cfg = self.store.get_config()
        tz = ZoneInfo(cfg["timezone"])
        if self._has_completed_today(datetime.now(tz), tz):
            log.info("自动重试跳过：今天已有成功/部分成功运行记录")
            return
        result: Any = None
        exc: BaseException | None = None
        async with self._lock:
            if self._has_completed_today(datetime.now(tz), tz):
                log.info("自动重试跳过：今天已有成功/部分成功运行记录")
                return
            try:
                result = await self._run_with_guard("retry")
            except Exception as e:  # noqa: BLE001 — 自动重试失败记日志并决定是否继续安排
                exc = e
                log.error("自动重试（第 %d 次）执行异常: %r", attempt, e)
        if self._should_retry(result, exc):
            self._schedule_retry(attempt + 1)

    async def run_manual(self, force: bool = False) -> dict[str, Any]:
        if self._lock.locked():
            raise RuntimeError("已有任务正在执行，请稍后再试")
        async with self._lock:
            result = await self._run_with_guard("manual", force)
        if isinstance(result, dict) and result.get("status") in ("success", "partial"):
            self._cancel_retry()
        return result

    async def startup_catchup(self) -> None:
        """启动补跑：今天已过调度时刻且今天没有成功运行 → 立即执行一次。

        「已跑」判定只认 success/partial（PLAN-v3.md 1.10）：
        skipped/failed 都视为当天未完成，启动时补跑。
        按 started_at 归属自然日，避免跨午夜运行误跳过次日补跑。
        （残留 running 记录由应用 lifespan 在 scheduler.start() 前同步清理。）
        """
        if not self._startup_check_done:
            return
        cfg = self.store.get_config()
        hour, minute = parse_schedule(cfg["schedule_time"])
        tz = ZoneInfo(cfg["timezone"])
        now = datetime.now(tz)
        scheduled_today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < scheduled_today:
            return  # 今天的调度还没到，等 cron 即可
        if self._has_completed_today(now, tz):
            return  # 今天已有成功/部分成功运行，不补
        log.info("启动补跑：检测到今天尚未成功执行")
        if self._lock.locked():
            log.info("启动补跑跳过：已有任务在执行")
            return
        result: Any = None
        exc: BaseException | None = None
        async with self._lock:
            try:
                result = await self._run_with_guard("startup")
            except Exception as e:  # noqa: BLE001 — 补跑失败仅记日志，不影响应用启动
                exc = e
                log.error("启动补跑失败: %r", e)
        if self._should_retry(result, exc):
            self._schedule_retry(1)
