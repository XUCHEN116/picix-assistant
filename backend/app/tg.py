"""Telegram 用户会话（Telethon）：扫码连接 + 自动向 @vStreamingBot 发送登录确认 + Bot 推送。

流程（一次性）：
  配置页填 api_id/api_hash（my.telegram.org 免费申请）→ 点「连接 Telegram」
  → 后端出二维码 → 用官方 Telegram App「设置 → 设备 → 链接桌面设备」扫码
  → StringSession 存入 kv:tg_session。

之后每次 Picix 登录（token 失效或手动重登）：tg_auto_login 开启时自动向
@vStreamingBot 发送 `/start login_<code>`，无需人工。

推送唯一通道是 Bot API（bot_send / bot_get_chat_id）；用户 Telethon 会话
只用于登录自动确认。

安全边界：StringSession = TG 账号完全控制权，明文存 /data/picix.db；
可在 TG「设置 → 设备」随时终止本会话（服务端登出见 logout()）。

Telethon 依赖懒加载：未安装 telethon 时 status() 等只读功能仍可用。
"""

from __future__ import annotations

import asyncio
import contextlib
import html as html_lib
import logging
import re
import time
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from .store import Store

log = logging.getLogger("picix.tg")

TG_BOT = "vStreamingBot"
QR_MAX_RECREATES = 8  # 单个 token 约 30s，8 次轮换 ≈ 4 分钟扫码窗口
QR_PASSWORD_TIMEOUT = 180  # 2FA 密码等待超时（秒）
BOT_MSG_LIMIT = 4000  # 留余量避开 Telegram 4096 硬上限

_AUTH_KEY_ERRORS = {
    "AuthKeyDuplicatedError",
    "AuthKeyUnregisteredError",
    "SessionRevokedError",
    "AuthKeyInvalidError",
    "UserDeactivatedError",
    "UserDeactivatedBanError",
}


class TgError(Exception):
    """对用户可读的 Telegram 集成错误。"""


def _mask_proxy_text(text: str) -> str:
    if not text:
        return text
    return re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/]+@", r"\1***@", text)


def _mask_text(text: str, *secrets: str) -> str:
    if not text:
        return text
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return _mask_proxy_text(out)


def _mask_proxy(p: str) -> str:
    if not p:
        return ""
    try:
        u = urlparse(p)
        if u.username is not None or u.password is not None:
            host = u.hostname or ""
            port = f":{u.port}" if u.port else ""
            return f"{u.scheme}://***@{host}{port}"
    except ValueError:
        return _mask_proxy_text(p)
    return p


def _is_auth_key_error(e: BaseException) -> bool:
    return type(e).__name__ in _AUTH_KEY_ERRORS


def _strip_html(text: str) -> str:
    return html_lib.unescape(re.sub(r"<[^>]+>", "", text))


def _has_balanced_bold_tags(text: str) -> bool:
    opens = len(re.findall(r"<b>", text, flags=re.IGNORECASE))
    closes = len(re.findall(r"</b>", text, flags=re.IGNORECASE))
    if opens != closes:
        return False
    depth = 0
    for m in re.finditer(r"</?b>", text, flags=re.IGNORECASE):
        depth += -1 if m.group(0).startswith("</") else 1
        if depth < 0:
            return False
    return depth == 0


def _split_long_line(line: str, limit: int, html: bool) -> list[str]:
    parts: list[str] = []
    pos = 0
    total = len(line)
    while pos < total:
        end = min(pos + limit, total)
        if html and end < total:
            seg = line[pos:end]
            last_lt = seg.rfind("<")
            last_gt = seg.rfind(">")
            if last_lt > last_gt and last_lt > 0:
                end = pos + last_lt
            else:
                tail_start = max(0, len(seg) - 12)
                tail = seg[tail_start:]
                amp = tail.rfind("&")
                if amp != -1 and ";" not in tail[amp:] and (tail_start + amp) > 0:
                    end = pos + tail_start + amp
        piece = line[pos:end].rstrip("\n")
        if piece.strip():
            parts.append(piece)
        pos = end
    return parts


def _split_chunks(text: str, limit: int = BOT_MSG_LIMIT, *, html: bool = False) -> list[str]:
    if not text or not text.strip():
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur = ""
    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            piece = cur.rstrip("\n")
            if piece.strip():
                chunks.append(piece)
            cur = ""
            chunks.extend(_split_long_line(line, limit, html))
            continue
        if len(cur) + len(line) > limit:
            piece = cur.rstrip("\n")
            if piece.strip():
                chunks.append(piece)
            cur = line if line.strip() else ""
        else:
            cur += line
    piece = cur.rstrip("\n")
    if piece.strip():
        chunks.append(piece)
    return chunks


def _proxy_arg(cfg: dict[str, Any]):
    """复用全局 proxy 配置（http/socks5）。返回 pysocks 风格元组，Telethon 需要 python-socks。"""
    p = (cfg.get("proxy") or "").strip()
    if not p:
        return None
    try:
        u = urlparse(p)
    except ValueError as e:
        raise TgError(f"无效代理 URL: {_mask_proxy_text(p)}") from e
    scheme = (u.scheme or "http").lower()
    ptype = {
        "socks4": 1,
        "socks4a": 1,
        "socks5": 2,
        "socks5h": 2,
        "http": 3,
        "https": 3,
    }.get(scheme, 3)
    host = u.hostname
    if not host:
        raise TgError(f"代理地址无法解析: {_mask_proxy(p)}")
    try:
        port = u.port or (1080 if "socks" in scheme else 8080)
    except ValueError as e:
        raise TgError(f"代理端口无效: {_mask_proxy(p)}") from e
    if u.username is not None or u.password is not None:
        return (ptype, host, port, True, unquote(u.username or ""), unquote(u.password or ""))
    return (ptype, host, port, True)  # rdns=True: 域名在代理端解析


def _make_client(cfg: dict[str, Any], session_str: str = ""):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = int(cfg.get("tg_api_id") or 0)
    api_hash = (cfg.get("tg_api_hash") or "").strip()
    if not api_id or not api_hash:
        raise TgError("未配置 tg_api_id / tg_api_hash（在 my.telegram.org → API development tools 免费申请）")
    return TelegramClient(
        StringSession(session_str),
        api_id,
        api_hash,
        proxy=_proxy_arg(cfg),
        device_model="picix-assistant",
        auto_reconnect=False,
    )


# ---- 会话存取（kv: tg_session，等同 picix session 的信任域）----

def _get_session_str(store: Store) -> str:
    return (store.get("tg_session") or {}).get("string") or ""


def _fmt_me(me: Any) -> dict[str, Any]:
    names = " ".join(filter(None, [getattr(me, "first_name", ""), getattr(me, "last_name", "")])).strip()
    return {"name": names or str(me.id), "username": me.username or "", "id": me.id}


async def _save_linked(store: Store, client: Any, me: Any) -> None:
    s = client.session.save()
    if not isinstance(s, str) or not s:
        raise TgError("会话保存失败（StringSession 为空）")
    store.put("tg_session", {"string": s, "account": _fmt_me(me), "linked_at": time.time()})
    log.info("TG 会话已保存 account=%s", _fmt_me(me)["name"])


async def status(store: Store) -> dict[str, Any]:
    cfg = store.get_config()
    linked = bool(_get_session_str(store))
    async with _qr_lock:
        qr_status = _qr.get("status") if _qr else None
    return {
        "configured": bool(int(cfg.get("tg_api_id") or 0) and (cfg.get("tg_api_hash") or "").strip()),
        "linked": linked,
        "auto_enabled": bool(cfg.get("tg_auto_login")),
        "account": (store.get("tg_session") or {}).get("account"),
        "qr_status": qr_status,
    }


# ---- 扫码登录（QRLogin 状态机）----
# _qr: {seq, client, qr, task, pw_timeout_task, status, url, account, error, updated_at, recreates, password_deadline}
_qr: dict[str, Any] = {}
_qr_lock = asyncio.Lock()
_qr_seq = 0
_tg_session_lock = asyncio.Lock()


async def qr_start(store: Store) -> dict[str, Any]:
    global _qr_seq
    cfg = store.get_config()
    async with _qr_lock:
        await _reset_locked()
        _qr_seq += 1
        seq = _qr_seq
        session_str = _get_session_str(store)
        if session_str:
            async with _tg_session_lock:
                client = _make_client(cfg, session_str)
                try:
                    await asyncio.wait_for(client.connect(), timeout=20)
                    if await asyncio.wait_for(client.is_user_authorized(), timeout=20):
                        me = await asyncio.wait_for(client.get_me(), timeout=20)
                        account = _fmt_me(me)
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(client.disconnect(), timeout=10)
                        return {"status": "authorized", "account": account}
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(client.disconnect(), timeout=10)
                except Exception as e:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(client.disconnect(), timeout=10)
                    if _is_auth_key_error(e):
                        log.warning("旧 TG 会话已失效（%s），清空后改用新会话扫码", type(e).__name__)
                        store.delete("tg_session")
                    else:
                        if isinstance(e, TgError):
                            raise
                        raise TgError(
                            f"Telegram 扫码启动失败：{type(e).__name__}: {_mask_proxy_text(str(e))}"
                        ) from e
                except BaseException:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(client.disconnect(), timeout=10)
                    raise
        client = _make_client(cfg, "")
        try:
            await asyncio.wait_for(client.connect(), timeout=20)
            if await asyncio.wait_for(client.is_user_authorized(), timeout=20):
                me = await asyncio.wait_for(client.get_me(), timeout=20)
                await _save_linked(store, client, me)
                account = _fmt_me(me)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(client.disconnect(), timeout=10)
                return {"status": "authorized", "account": account}
            qr = await asyncio.wait_for(client.qr_login(), timeout=20)
            svg = _qr_svg(qr.url)
            _qr.update(
                {
                    "seq": seq,
                    "client": client,
                    "qr": qr,
                    "task": None,
                    "pw_timeout_task": None,
                    "status": "waiting",
                    "url": qr.url,
                    "account": None,
                    "error": None,
                    "updated_at": time.time(),
                    "recreates": 0,
                    "password_deadline": None,
                }
            )
            _qr["task"] = asyncio.create_task(_qr_wait_loop(store, seq))
            return {"status": "waiting", "qr_url": qr.url, "qr_svg": svg}
        except Exception as e:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.disconnect(), timeout=10)
            if isinstance(e, TgError):
                raise
            raise TgError(f"Telegram 扫码启动失败：{type(e).__name__}: {_mask_proxy_text(str(e))}") from e
        except BaseException:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.disconnect(), timeout=10)
            raise
    raise TgError("Telegram 扫码启动失败")


async def _qr_password_timeout(seq: int) -> None:
    try:
        await asyncio.sleep(QR_PASSWORD_TIMEOUT)
    except asyncio.CancelledError:
        return
    client = None
    async with _qr_lock:
        if _qr.get("seq") != seq or _qr.get("status") != "waiting_password":
            return
        client = _qr.pop("client", None)
        _qr["pw_timeout_task"] = None
        _qr["status"] = "error"
        _qr["error"] = "两步验证输入超时，请重新扫码"
    if client:
        with contextlib.suppress(Exception):
            await client.disconnect()
    log.info("TG 2FA 等待超时，已释放连接 seq=%s", seq)


async def _qr_wait_loop(store: Store, seq: int) -> None:
    async with _qr_lock:
        if _qr.get("seq") != seq:
            return
        client, qr = _qr.get("client"), _qr.get("qr")
    try:
        while True:
            try:
                if qr is None:
                    raise TgError("二维码状态已失效，请重新生成")
                await qr.wait()
                break
            except (asyncio.TimeoutError, TimeoutError):
                async with _qr_lock:
                    if _qr.get("seq") != seq:
                        return
                    qr = await _recreate_or_fail_locked()
            except Exception as e:  # noqa: BLE001 — 过期类错误轮换二维码，其余上抛
                if "EXPIRED" in str(e).upper() or "TOKEN" in str(e).upper():
                    async with _qr_lock:
                        if _qr.get("seq") != seq:
                            return
                        qr = await _recreate_or_fail_locked()
                else:
                    raise
        me2 = await client.get_me()
        await _save_linked(store, client, me2)
        account = _fmt_me(me2)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.disconnect(), timeout=10)
        async with _qr_lock:
            if _qr.get("seq") != seq:
                return
            _qr["status"] = "authorized"
            _qr["account"] = account
            _qr.pop("client", None)
        log.info("TG 扫码登录成功 account=%s", account["name"])
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 — 状态机错误落到 UI
        if type(e).__name__ == "SessionPasswordNeededError" or "password is required" in str(e).lower():
            async with _qr_lock:
                if _qr.get("seq") != seq:
                    with contextlib.suppress(Exception):
                        await client.disconnect()
                    return
                _qr["status"] = "waiting_password"
                _qr["error"] = None
                _qr["password_deadline"] = time.time() + QR_PASSWORD_TIMEOUT
                _qr["pw_timeout_task"] = asyncio.create_task(_qr_password_timeout(seq))
            log.info("TG 扫码完成，等待两步验证密码")
            return
        async with _qr_lock:
            stale = _qr.get("seq") != seq
            if not stale:
                _qr["status"] = "error"
                _qr["error"] = str(e) or repr(e)
                _qr.pop("client", None)
        with contextlib.suppress(Exception):
            await client.disconnect()
        if not stale:
            log.warning("TG 扫码登录失败: %r", e)


async def qr_password(store: Store, password: str) -> dict[str, Any]:
    """提交扫码后的 Telegram 两步验证密码；密码只在本次请求和内存中使用。"""
    if not password:
        raise TgError("两步验证密码不能为空")
    async with _qr_lock:
        if _qr.get("status") != "waiting_password" or not _qr.get("client"):
            raise TgError("当前没有等待两步验证密码的扫码会话")
        deadline = _qr.get("password_deadline")
        if deadline is not None and time.time() > float(deadline):
            client = _qr.pop("client", None)
            _qr["status"] = "error"
            _qr["error"] = "两步验证输入超时，请重新扫码"
            if client:
                with contextlib.suppress(Exception):
                    await client.disconnect()
            raise TgError("两步验证输入超时，请重新扫码")
        client = _qr["client"]
        try:
            await asyncio.wait_for(client.sign_in(password=password), timeout=20)
            me = await asyncio.wait_for(client.get_me(), timeout=20)
            await _save_linked(store, client, me)
            account = _fmt_me(me)
            pw_task = _qr.pop("pw_timeout_task", None)
            if pw_task and not pw_task.done():
                pw_task.cancel()
            _qr["status"] = "authorized"
            _qr["account"] = account
            _qr["error"] = None
            _qr.pop("client", None)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.disconnect(), timeout=10)
            return {"status": "authorized", "account": account}
        except Exception as e:  # noqa: BLE001 — Telethon 密码错误类型跨版本兼容
            msg = str(e).lower()
            if "password" in msg or "invalid" in msg:
                _qr["error"] = "两步验证密码错误，请重新输入"
                raise TgError(_qr["error"]) from e
            pw_task = _qr.pop("pw_timeout_task", None)
            if pw_task and not pw_task.done():
                pw_task.cancel()
            _qr["status"] = "error"
            _qr["error"] = f"Telegram 两步验证失败：{_mask_proxy_text(str(e))}"
            _qr.pop("client", None)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.disconnect(), timeout=10)
            raise TgError(_qr["error"]) from e


async def _recreate_or_fail_locked():
    if _qr.get("recreates", 0) >= QR_MAX_RECREATES:
        raise TgError("二维码长时间未扫码已失效，请重新生成")
    qr = _qr["qr"]
    await asyncio.wait_for(qr.recreate(), timeout=20)  # Telethon v1.45 原地更新 _resp，返回 None
    _qr["recreates"] = int(_qr.get("recreates", 0)) + 1
    if getattr(qr, "url", None) is None:
        raise TgError("二维码轮换失败，请重新生成")
    _qr["url"] = qr.url
    _qr["updated_at"] = time.time()
    log.info("QR token 已轮换（第 %d 次）", _qr["recreates"])
    return qr


async def qr_poll(store: Store) -> dict[str, Any]:
    async with _qr_lock:
        seq = _qr.get("seq")
        url = _qr.get("url")
        st = {
            "status": _qr.get("status") or "idle",
            "qr_url": url,
            "qr_svg": _qr_svg(url) if url else None,
            "updated_at": _qr.get("updated_at"),
            "account": _qr.get("account"),
            "error": _qr.get("error"),
        }
    if st["status"] in ("authorized", "error", "idle"):
        st["done"] = True
        if st["status"] == "authorized" and seq is not None:
            asyncio.create_task(_cleanup_done(seq))
    return st


async def _cleanup_done(seq: int) -> None:
    async with _qr_lock:
        if _qr.get("seq") == seq:
            await _reset_locked()


async def qr_cancel() -> dict[str, Any]:
    async with _qr_lock:
        await _reset_locked()
    return {"ok": True}


async def _reset_locked() -> None:
    cur = asyncio.current_task()
    for key in ("task", "pw_timeout_task"):
        task = _qr.pop(key, None)
        if task and task is not cur and not task.done():
            task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await task
    client = _qr.pop("client", None)
    _qr.clear()
    if client:
        with contextlib.suppress(Exception):
            await client.disconnect()


# ---- 自动发送登录确认 ----

async def send_login_confirm(store: Store, code: str) -> dict[str, Any]:
    """向 @vStreamingBot 发送 /start login_<code>（等价于用户点 t.me 深链）。"""
    async with _tg_session_lock:
        cfg = store.get_config()
        session_str = _get_session_str(store)
        if not session_str:
            raise TgError("未连接 Telegram 会话（先在配置页扫码连接）")
        client = _make_client(cfg, session_str)
        try:
            async def _do_send() -> dict[str, Any]:
                await client.connect()
                if not await client.is_user_authorized():
                    store.delete("tg_session")
                    raise TgError("Telegram 会话已失效，请在配置页重新扫码连接")
                entity = await client.get_entity(TG_BOT)
                await client.send_message(entity, f"/start login_{code}")
                log.info("已发送 TG 确认 /start login_%s", code)
                return {"sent": True}

            return await asyncio.wait_for(_do_send(), timeout=30)
        except TgError:
            raise
        except (asyncio.TimeoutError, TimeoutError) as e:
            raise TgError("Telegram 自动确认超时，请稍后重试或手动点击登录链接") from e
        except Exception as e:  # noqa: BLE001 — 统一转为可读 TgError
            if _is_auth_key_error(e):
                store.delete("tg_session")
                raise TgError(
                    f"Telegram 会话已失效（{type(e).__name__}，请确认未在多台设备/容器并发使用同一会话），请重新扫码连接"
                ) from e
            raise TgError(f"Telegram 发送确认失败：{type(e).__name__}: {_mask_proxy_text(str(e))}") from e
        finally:
            with contextlib.suppress(Exception):
                await client.disconnect()


async def bot_send(
    store: Store, text: str, target: int | None = None, parse_mode: str | None = None
) -> dict[str, Any]:
    """经 Bot API 发送推送（唯一推送通道）。target 缺省用配置 bot_chat_id；parse_mode 如 "HTML"。"""
    cfg = store.get_config()
    token = (cfg.get("bot_token") or "").strip()
    chat_id = target if target is not None else int(cfg.get("bot_chat_id") or 0)
    if not token:
        raise TgError("未配置 Bot 推送 token（在 @BotFather 创建后填入配置页）")
    if not chat_id:
        raise TgError("未配置推送目标 chat_id（先给你的 bot 发一条消息，再点「获取 chat_id」）")
    proxy = (cfg.get("proxy") or "").strip() or None
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = _split_chunks(text, BOT_MSG_LIMIT, html=(parse_mode == "HTML"))
    if not chunks:
        raise TgError("推送内容为空")

    async def _post_chunk(c: httpx.AsyncClient, chunk_text: str, mode: str | None) -> httpx.Response:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": chunk_text}
        if mode:
            payload["parse_mode"] = mode
        for attempt in range(2):
            try:
                r = await c.post(url, json=payload)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as e:
                if attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                raise TgError(f"Bot 推送请求失败：{_mask_text(str(e), token)}") from e
            except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
                raise TgError(f"Bot 推送请求失败：{_mask_text(str(e), token)}") from e
            if attempt == 0 and (r.status_code == 429 or r.status_code >= 500):
                delay = 1.5
                if r.status_code == 429:
                    with contextlib.suppress(Exception):
                        ra = float(((r.json().get("parameters") or {}).get("retry_after")) or 1.5)
                        delay = min(max(ra, 0.5), 3.0)
                await asyncio.sleep(delay)
                continue
            return r
        raise TgError("Bot 推送请求失败")

    try:
        async with httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=10) as c:
            for chunk in chunks:
                mode = parse_mode
                send_text = chunk
                if mode == "HTML" and not _has_balanced_bold_tags(send_text):
                    send_text = _strip_html(send_text)
                    mode = None
                r = await _post_chunk(c, send_text, mode)
                if r.status_code != 200:
                    desc = ""
                    with contextlib.suppress(Exception):
                        desc = str(r.json().get("description", ""))
                    if r.status_code == 400 and mode == "HTML" and "parse entities" in desc.lower():
                        log.warning("Bot HTML 解析失败，降级纯文本重试")
                        r = await _post_chunk(c, _strip_html(send_text), None)
                    if r.status_code != 200:
                        desc = ""
                        with contextlib.suppress(Exception):
                            desc = str(r.json().get("description", ""))
                        raise TgError(
                            f"Bot 推送被拒绝（HTTP {r.status_code}）{_mask_text(desc, token)}"
                        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        raise TgError(f"Bot 推送请求失败：{_mask_text(str(e), token)}") from e
    log.info("已发送 Bot 推送到 chat_id=%s（%d 字，%d 段）", chat_id, len(text), len(chunks))
    return {"sent": True, "chat_id": chat_id}


async def bot_get_chat_id(store: Store) -> dict[str, Any]:
    """从 getUpdates 取最近一条消息（含频道/成员变更）的 chat_id。"""
    cfg = store.get_config()
    token = (cfg.get("bot_token") or "").strip()
    if not token:
        raise TgError("未配置 Bot 推送 token")
    proxy = (cfg.get("proxy") or "").strip() or None
    try:
        async with httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=10) as c:
            r = await c.get(
                f"https://api.telegram.org/bot{token}/getUpdates",
                params={"offset": -20, "limit": 20},
            )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
        raise TgError(f"getUpdates 请求失败：{_mask_text(str(e), token)}") from e
    if r.status_code != 200:
        raise TgError(f"getUpdates 被拒绝（HTTP {r.status_code}），检查 token 是否正确")
    try:
        data = r.json()
    except ValueError as e:
        raise TgError("getUpdates 返回了非 JSON 响应，请检查代理或 token") from e
    if not isinstance(data, dict):
        raise TgError("getUpdates 返回格式异常，请检查代理或 token")
    for u in reversed(data.get("result") or []):
        if not isinstance(u, dict):
            continue
        msg = (
            u.get("message")
            or u.get("edited_message")
            or u.get("channel_post")
            or u.get("edited_channel_post")
            or u.get("my_chat_member")
            or {}
        )
        chat = msg.get("chat") or {}
        frm = msg.get("from") or {}
        if chat.get("id"):
            return {
                "chat_id": chat["id"],
                "title": chat.get("title") or chat.get("username") or (frm.get("username") or str(frm.get("id", ""))),
                "type": chat.get("type", ""),
            }
    raise TgError("没有取到消息：请先在 Telegram 里给你的 bot 发送任意一条消息，再点「获取 chat_id」")


async def logout(store: Store) -> dict[str, Any]:
    """终止服务端会话并清除本地 StringSession。"""
    async with _tg_session_lock:
        session_str = _get_session_str(store)
        if session_str:
            client = None
            try:
                client = _make_client(store.get_config(), session_str)

                async def _do_logout() -> None:
                    await client.connect()
                    if await client.is_user_authorized():
                        await client.log_out()

                await asyncio.wait_for(_do_logout(), timeout=15)
            except Exception as e:  # noqa: BLE001 — 服务端登出失败不影响本地清除
                log.warning("TG 服务端登出失败（仍清除本地会话）: %s", e)
            finally:
                if client:
                    with contextlib.suppress(Exception):
                        await client.disconnect()
        store.delete("tg_session")
    return {"ok": True}


# ---- 二维码渲染 ----

def _qr_svg(url: str) -> str:
    import io

    import qrcode
    import qrcode.image.svg

    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=12, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode()
