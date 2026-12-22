"""picix-assistant FastAPI 入口。

职责：REST API（状态/登录/配置/运行）+ 托管前端静态文件 + 生命周期管理
（Store、ResponseCache、PicixClient、Scheduler）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import tg as tg_service
from .cache import ResponseCache
from .mall import buy_good, enrich_packages, list_goods_safe, paginate_goods, paginate_packages, purchase_lock
from .picix.client import PicixClient, PicixError
from .picix.transport import TransportUnknown, reset_transport
from .scheduler import Scheduler
from .service import build_status_response, fetch_status_remote, poll_login, run_daily, send_notify_test, start_login
from .store import Store, parse_schedule

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# 抑制 httpx/httpcore INFO 请求行日志，避免明文打印 Telegram Bot Token URL
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

log = logging.getLogger("picix.main")

BACKEND_DIR = Path(__file__).resolve().parent.parent  # backend/
DATA_DIR = Path(os.getenv("DATA_DIR", BACKEND_DIR / "data"))
FRONTEND_DIST = Path(os.getenv("FRONTEND_DIST", BACKEND_DIR.parent / "frontend" / "dist"))
PORT = int(os.getenv("PORT", "8110"))

_STATUS_TTL = 60.0
_PACKAGES_TTL = 60.0
_GOODS_TTL = 300.0
_LISTS_TTL = 300.0


class _ImmutableStaticFiles(StaticFiles):
    """Vite 带 hash 静态资源返回强缓存头，二次打开零往返。"""

    async def get_response(self, path: str, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp


class ConfigUpdate(BaseModel):
    schedule_time: str | None = Field(default=None, description="HH:MM")
    timezone: str | None = None
    unlock_list_ids: list[int] | None = None
    accept_task_codes: list[str] | None = None
    max_unlocks_per_run: int | None = Field(default=None, ge=1, le=50)
    monthly_unlocks_per_day: int | None = Field(default=None, ge=0, le=5, description="月度任务每日额外解锁节奏（0-5）")
    mall_enabled: bool | None = Field(default=None, description="固定购买开关")
    mall_good_id: int | None = Field(default=None, ge=0, description="固定购买商品 id，0=未设置")
    proxy: str | None = Field(default=None, description="http://host:port 或 socks5://…，空为直连")
    tg_api_id: int | None = Field(default=None, ge=0, description="Telegram API id（my.telegram.org）")
    tg_api_hash: str | None = Field(default=None, description="Telegram API hash")
    tg_auto_login: bool | None = Field(default=None, description="登录需确认时自动经 TG 会话发送")
    bot_token: str | None = Field(default=None, description="Bot 推送 token（@BotFather 创建），唯一推送通道")
    bot_chat_id: int | None = Field(default=None, description="Bot 推送目标 chat_id，0=未设置")


@asynccontextmanager
async def lifespan(app: FastAPI):
    store = Store(DATA_DIR)
    cache = ResponseCache()
    try:
        applied = store.apply_config_file()
        if applied:
            log.info("已从 config.json 合并配置键: %s", ", ".join(applied))
    except ValueError as e:
        log.error("config.json 未生效: %s", e)

    async def _run_job(trigger: str, force: bool = False) -> dict[str, Any]:
        try:
            async with build_client(store) as client:
                return await run_daily(store, client, trigger, force)
        finally:
            store.delete("status_snapshot")
            cache.clear()

    interrupted = store.mark_interrupted_runs()
    if interrupted:
        log.info("已标记 %d 条上次进程残留的 running 记录为 failed", interrupted)
    if store.get_session():
        snap = store.get("status_snapshot")
        if isinstance(snap, dict) and snap:
            cache.set_stale("status", snap, _STATUS_TTL)

    scheduler = Scheduler(store, _run_job)
    scheduler.apply_config()
    scheduler.start()
    app.state.store = store
    app.state.cache = cache
    app.state.scheduler = scheduler
    log.info("picix-assistant 启动完成 data=%s", DATA_DIR)
    catchup = asyncio.create_task(scheduler.startup_catchup())
    try:
        yield
    finally:
        catchup.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await catchup
        scheduler.shutdown()
        with contextlib.suppress(Exception):
            await cache.close()
        with contextlib.suppress(Exception):
            await tg_service.qr_cancel()
        with contextlib.suppress(Exception):
            await reset_transport()
        with contextlib.suppress(Exception):
            store.close()


def resolve_proxy(store: Store) -> str:
    """运行时站点代理：环境变量 PICIX_PROXY 优先（部署级声明），否则用配置页保存值。

    只有 Picix 站点流量走它；TG/Telegram 会话不受影响。空串=直连。
    """
    env_proxy = os.getenv("PICIX_PROXY", "").strip()
    return env_proxy or (store.get_config().get("proxy") or "")


def build_client(store: Store) -> PicixClient:
    return PicixClient(proxy=resolve_proxy(store))


def _get_cache(app_obj: FastAPI) -> ResponseCache:
    cache = getattr(app_obj.state, "cache", None)
    if cache is None:
        cache = ResponseCache()
        app_obj.state.cache = cache
    return cache


app = FastAPI(title="picix-assistant", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=512)


# ---------- API ----------

@app.get("/api/status")
async def api_status(refresh: bool = Query(default=False)):
    store: Store = app.state.store
    sched: Scheduler = app.state.scheduler
    session = store.get_session()
    if not session:
        out = build_status_response(store, None)
        out["next_run"] = sched.next_run_time()
        out["schedule_time"] = store.get_config()["schedule_time"]
        return JSONResponse(out, headers={"X-Cache": "bypass"})

    cache = _get_cache(app)

    async def _fetch() -> dict[str, Any]:
        cur_session = store.get_session()
        if not cur_session:
            return {}
        async with build_client(store) as client:
            return await fetch_status_remote(store, client, cur_session)

    remote, source = await cache.get_or_fetch(
        "status",
        _STATUS_TTL,
        _fetch,
        force=refresh,
        allow_stale=True,
        should_cache=lambda d: isinstance(d, dict) and "api_error" not in d and bool(d),
    )
    out = build_status_response(store, remote if isinstance(remote, dict) else None)
    out["next_run"] = sched.next_run_time()
    out["schedule_time"] = store.get_config()["schedule_time"]
    return JSONResponse(out, headers={"X-Cache": source})


@app.post("/api/login/start")
async def api_login_start():
    store: Store = app.state.store
    async with build_client(store) as client:
        try:
            return await start_login(store, client)
        except (PicixError, TransportUnknown) as e:
            raise HTTPException(502, str(e))


@app.post("/api/login/poll")
async def api_login_poll():
    store: Store = app.state.store
    async with build_client(store) as client:
        result = await poll_login(store, client)
    if result.get("status") == "confirmed":
        store.delete("status_snapshot")
        _get_cache(app).clear()
    return result


@app.post("/api/logout")
async def api_logout():
    store: Store = app.state.store
    store.clear_session()
    _get_cache(app).clear()
    return {"ok": True}


# ---------- Telegram 自动确认 ----------

@app.get("/api/tg/status")
async def api_tg_status():
    return await tg_service.status(app.state.store)


@app.post("/api/tg/qr/start")
async def api_tg_qr_start():
    try:
        return await tg_service.qr_start(app.state.store)
    except tg_service.TgError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001 — Telethon/网络错误原样透出
        raise HTTPException(502, f"Telegram 连接失败: {e!r}")


@app.post("/api/tg/qr/password")
async def api_tg_qr_password(body: dict[str, str]):
    try:
        return await tg_service.qr_password(app.state.store, body.get("password", ""))
    except tg_service.TgError as e:
        raise HTTPException(400, str(e))


@app.post("/api/tg/qr/poll")
async def api_tg_qr_poll():
    try:
        return await tg_service.qr_poll(app.state.store)
    except tg_service.TgError as e:
        raise HTTPException(400, str(e))


@app.post("/api/tg/qr/cancel")
async def api_tg_qr_cancel():
    return await tg_service.qr_cancel()


@app.post("/api/tg/logout")
async def api_tg_logout():
    try:
        return await tg_service.logout(app.state.store)
    except tg_service.TgError as e:
        raise HTTPException(400, str(e))


@app.get("/api/config")
async def api_config_get():
    return app.state.store.get_config()


@app.put("/api/config")
async def api_config_put(update: ConfigUpdate):
    store: Store = app.state.store
    prev_proxy = store.get_config().get("proxy")
    changes = update.model_dump(exclude_none=True)
    if "schedule_time" in changes:
        try:
            parse_schedule(changes["schedule_time"])
        except ValueError as e:
            raise HTTPException(400, str(e))
    if "timezone" in changes:
        try:
            ZoneInfo(changes["timezone"])
        except Exception:
            raise HTTPException(400, f"无效时区: {changes['timezone']}")
    updated = store.update_config(changes)
    if "proxy" in changes and changes["proxy"] != prev_proxy:
        store.delete("status_snapshot")
        _get_cache(app).clear()
    app.state.scheduler.apply_config()
    return updated


class ProxyTestRequest(BaseModel):
    proxy: str | None = Field(default=None, description="不传则测当前生效代理（PICIX_PROXY 环境变量优先，其次配置页）；传空字符串测直连")


@app.post("/api/proxy/test")
async def api_proxy_test(req: ProxyTestRequest | None = None):
    store: Store = app.state.store
    proxy = req.proxy if (req and req.proxy is not None) else resolve_proxy(store)
    async with PicixClient(proxy=proxy) as client:
        result = await client.ping()
    result["proxy"] = proxy or "(直连)"
    return result


@app.get("/api/lists")
async def api_lists(refresh: bool = Query(default=False)):
    """配置页选片单用：并发拉取用户片单与订阅片单，带 SWR 缓存。"""
    store: Store = app.state.store
    session = _require_session(store)
    cache = _get_cache(app)

    async def _fetch() -> dict[str, Any]:
        async with build_client(store) as client:
            mine, subs = await asyncio.gather(
                client.list_my_movie_lists(session),
                client.list_movie_list_subscriptions(session),
            )
        sub_items = subs.get("items") if isinstance(subs, dict) else None
        normalized = [
            {**it, "id": it.get("listId", it.get("id")), "subscribed": True}
            for it in (sub_items or [])
            if isinstance(it, dict)
        ]
        out = dict(mine) if isinstance(mine, dict) else {"mine": mine}
        out["subscriptions"] = normalized
        return out

    try:
        data, source = await cache.get_or_fetch("lists", _LISTS_TTL, _fetch, force=refresh, allow_stale=True)
        return JSONResponse(data, headers={"X-Cache": source})
    except (PicixError, TransportUnknown) as e:
        raise HTTPException(502, str(e))


class RunRequest(BaseModel):
    force: bool = Field(default=False, description="强制完整执行（跳过 skipped 判定，仍推送结果）")


@app.post("/api/run")
async def api_run(req: RunRequest | None = None):
    sched: Scheduler = app.state.scheduler
    try:
        result = await sched.run_manual(force=bool(req.force) if req else False)
        app.state.store.delete("status_snapshot")
        _get_cache(app).clear()
        return result
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@app.get("/api/tg/bot/chat_id")
async def api_tg_bot_chat_id():
    """从 bot getUpdates 取最近一条消息的 chat_id（用户先给 bot 发条消息）。"""
    store: Store = app.state.store
    try:
        return await tg_service.bot_get_chat_id(store)
    except tg_service.TgError as e:
        raise HTTPException(400, str(e))


@app.post("/api/notify/test")
async def api_notify_test():
    store: Store = app.state.store
    try:
        return await send_notify_test(store)
    except tg_service.TgError as e:
        raise HTTPException(400, str(e))


@app.get("/api/runs")
async def api_runs(limit: int = Query(default=20, ge=1, le=100)):
    return app.state.store.list_runs(limit=limit)


# ---------- 商城 ----------

def _require_session(store: Store) -> dict[str, Any]:
    session = store.get_session()
    if not session:
        raise HTTPException(401, "未登录")
    return session


@app.get("/api/mall/goods")
async def api_mall_goods(refresh: bool = Query(default=False)):
    store: Store = app.state.store
    session = _require_session(store)
    cache = _get_cache(app)

    async def _fetch() -> dict[str, Any]:
        async with build_client(store) as client:
            return {"items": await paginate_goods(client, session)}

    try:
        data, source = await cache.get_or_fetch("mall:goods", _GOODS_TTL, _fetch, force=refresh, allow_stale=True)
        return JSONResponse(data, headers={"X-Cache": source})
    except (PicixError, TransportUnknown) as e:
        raise HTTPException(502, str(e))


@app.get("/api/mall/packages")
async def api_mall_packages(refresh: bool = Query(default=False)):
    """资源包卡片：我的资源包（按商品目录补齐名称）+ 流量汇总（SWR 缓存）。"""
    store: Store = app.state.store
    session = _require_session(store)
    cache = _get_cache(app)

    async def _fetch() -> dict[str, Any]:
        async with build_client(store) as client:
            packages, traffic, goods = await asyncio.gather(
                paginate_packages(client, session),
                client.traffic_summary(session),
                list_goods_safe(client, session),
            )
            return {"items": enrich_packages(packages, goods), "traffic": traffic}

    try:
        data, source = await cache.get_or_fetch("mall:packages", _PACKAGES_TTL, _fetch, force=refresh, allow_stale=True)
        return JSONResponse(data, headers={"X-Cache": source})
    except (PicixError, TransportUnknown) as e:
        raise HTTPException(502, str(e))


class BuyRequest(BaseModel):
    good_id: int = Field(ge=1)


@app.post("/api/mall/buy")
async def api_mall_buy(req: BuyRequest):
    store: Store = app.state.store
    session = _require_session(store)
    async with purchase_lock:
        async with build_client(store) as client:
            purchase = await buy_good(store, client, session, req.good_id)
    store.delete("status_snapshot")
    _get_cache(app).invalidate("mall:packages", "status")
    return purchase


@app.get("/api/mall/purchases")
async def api_mall_purchases(limit: int = Query(default=20, ge=1, le=100)):
    return app.state.store.list_purchases(limit=limit)


# ---------- 前端静态托管 ----------

if FRONTEND_DIST.is_dir():
    if (FRONTEND_DIST / "assets").is_dir():
        app.mount("/assets", _ImmutableStaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{path:path}")
    async def spa(path: str):
        if path == "api" or path.startswith("api/"):
            raise HTTPException(404, "Not Found")
        candidate = FRONTEND_DIST / path
        if path and candidate.is_file() and FRONTEND_DIST.resolve() in candidate.resolve().parents:
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIST / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=PORT, reload=False)
