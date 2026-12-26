"""登录服务与每日任务流水线。

登录流程（需用户点一次 Telegram 确认）：
  1. POST /Users/getLoginCode（不签名）→ {code}
  2. 用户打开 https://t.me/vStreamingBot?start=login_<code> 确认
  3. POST /Users/checkLoginCode {code}（login 签名）轮询 → {token, sessionId}
  4. 保存 session（session proof 与 login proof 用同一把 P-256 私钥，
     proofKeyId 换成 sessionId，服务端已通过 proofPublicKey 绑定）

每日流水线（顺序，严格五阶段）：
  ① 任务申领 → ② 资源购买（可用次数不足本轮计划才买）→
  ③ 解锁（plan_unlocks 公式决策，错误三分类）→ ④ 回读（进度+积分+最低消费）→
  ⑤ 消息推送（Bot API 唯一通道；skipped 不推）。

解锁决策公式（）：
  daily = 1（每日任务当期未完成时）
  monthly = monthly_unlocks_per_day（月度任务当期未完成时，默认 1，0-5）
  total = min(daily + monthly, max_unlocks_per_run)   # cap 恒定生效
  冲刺：月度 periodEndsAt/cycleEndAt 剩余自然日 <= 3 且缺口 > 0 且未过期
        → total = max(total, min(cap, 缺口))
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .mall import ensure_package, purchase_lock, to_epoch
from .picix.client import PicixClient, PicixError
from .picix.signing import new_proof_key_id
from .picix.transport import TransportUnknown
from .store import Store
from .tg import TgError, bot_send, send_login_confirm
from .version import APP_VERSION

log = logging.getLogger("picix.service")

TG_BOT = "vStreamingBot"
CODE_TTL_SECONDS = 600  # 前端 V 常量同量级；过期后重新取码
SHANGHAI = timezone(timedelta(hours=8))
_autosend_lock = asyncio.Lock()
_SUMMARY_LIMIT = 3950


# ---------- 登录 ----------

def build_tg_url(code: str) -> str:
    return f"https://t.me/{TG_BOT}?start=login_{code}"


async def start_login(store: Store, client: PicixClient) -> dict[str, Any]:
    pending = await client.get_login_code()
    pending["issued_at"] = time.time()
    store.put("login_pending", pending)
    return {
        "code": pending["code"],
        "tg_url": build_tg_url(pending["code"]),
        "ttl_seconds": CODE_TTL_SECONDS,
    }


async def poll_login(store: Store, client: PicixClient) -> dict[str, Any]:
    """轮询一次登录结果。返回 {status: pending|confirmed|none|expired, ...}"""
    session = store.get_session()
    pending = store.get_login_pending()
    if session and not pending:
        return {"status": "confirmed", "logged_at": session.get("logged_at")}
    if not pending:
        return {"status": "none"}
    if time.time() - pending["issued_at"] > CODE_TTL_SECONDS:
        store.delete("login_pending")
        return {"status": "expired"}
    try:
        resp = await client.check_login_code(pending["code"], pending["priv_pem"])
    except (PicixError, TransportUnknown) as e:
        log.warning("checkLoginCode 失败: %s", e)
        return {
            "status": "pending",
            "code": pending["code"],
            "tg_url": build_tg_url(pending["code"]),
            "error": str(e),
        }
    token = resp.get("token") if isinstance(resp, dict) else None
    session_id = resp.get("sessionId") if isinstance(resp, dict) else None
    if token and session_id:
        store.save_session(
            {
                "token": str(token),
                "session_id": str(session_id),
                "priv_pem": pending["priv_pem"],
                "proof_key_id": pending.get("proof_key_id") or new_proof_key_id(),
            }
        )
        store.delete("login_pending")
        store.delete("session_invalid")  # 新会话生效，解除失效标记
        store.delete("status_snapshot")
        log.info("登录成功 sessionId=%s…", str(session_id)[:8])
        return {"status": "confirmed", "logged_at": (store.get_session() or {}).get("logged_at")}
    auto = await _tg_autosend(store, pending)
    out = {"status": "pending", "code": pending["code"], "tg_url": build_tg_url(pending["code"])}
    out.update(auto)
    return out


async def _tg_autosend(store: Store, pending: dict[str, Any]) -> dict[str, Any]:
    """未确认时按需自动发送 TG 确认（每个登录码只发一次；失败降级为手动链接）。"""
    async with _autosend_lock:
        current = store.get_login_pending()
        if not current or current.get("code") != pending.get("code"):
            return {}
        if current.get("tg_sent") or current.get("tg_error"):
            return {"tg_sent": bool(current.get("tg_sent")), "tg_error": current.get("tg_error")}
        if not store.get_config().get("tg_auto_login"):
            return {}
        try:
            await send_login_confirm(store, current["code"])
        except TgError as e:
            latest = store.get_login_pending()
            if latest and latest.get("code") == current["code"]:
                current["tg_error"] = str(e)
                store.save_login_pending(current)
            log.warning("TG 自动发送失败: %s", e)
            return {"tg_error": str(e)}
        latest = store.get_login_pending()
        if latest and latest.get("code") == current["code"]:
            current["tg_sent"] = True
            current["tg_sent_at"] = time.time()
            store.save_login_pending(current)
        return {"tg_sent": True}


def _clear_relogin_pending(store: Store, code: str | None) -> None:
    if not code:
        return
    cur = store.get_login_pending()
    if cur and cur.get("from_relogin") and cur.get("code") == code:
        store.delete("login_pending")


def _truncate_reason(text: str, limit: int = 120) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"


def _fmt_relogin_error(e: Exception) -> str:
    """将自动重登异常格式化为可展示给用户的简短中文原因。"""
    if isinstance(e, TgError):
        return f"TG 自动确认失败：{_truncate_reason(str(e))}"
    if isinstance(e, PicixError):
        raw = ""
        if isinstance(e.payload, dict):
            raw = str(e.payload.get("raw") or "")
        low = raw.lower()
        if e.status == 403 and ("just a moment" in low or "cloudflare" in low or not e.code):
            return "取登录码被 Cloudflare 拦截（HTTP 403，请检查代理节点）"
        return f"取登录码失败：{_truncate_reason(str(e))}"
    if isinstance(e, TransportUnknown):
        return f"取登录码传输异常：{_truncate_reason(str(e))}"
    return _truncate_reason(str(e))


async def _auto_relogin_with_reason(store: Store, client: PicixClient) -> tuple[bool, str]:
    """401 后自动恢复：取登录码 → TG 发确认 → 轮询（最多 90s）。返回 (是否成功, 失败原因)。

    用户手动登录进行中（pending 新鲜且非本次自动产生）时不覆盖，
    避免顶掉用户正在确认的链接；发送成功即置 tg_sent，防止
    _tg_autosend 在轮询中重复发送同一条确认。
    """
    if not store.get_config().get("tg_auto_login"):
        return False, "未开启 TG 自动重登"
    existing = store.get_login_pending()
    if (
        existing
        and not existing.get("from_relogin")
        and time.time() - existing.get("issued_at", 0) <= CODE_TTL_SECONDS
    ):
        log.info("检测到用户手动登录进行中，跳过自动重登")
        return False, "检测到手动登录进行中，已跳过自动重登"
    relogin_code: str | None = None
    try:
        try:
            pending = await client.get_login_code()
            relogin_code = str(pending["code"])
            async with _autosend_lock:
                pending["issued_at"] = time.time()
                pending["from_relogin"] = True
                store.put("login_pending", pending)
                await send_login_confirm(store, pending["code"])
                latest = store.get_login_pending()
                if latest and latest.get("code") == pending["code"]:
                    pending["tg_sent"] = True
                    pending["tg_sent_at"] = time.time()
                    store.save_login_pending(pending)
        except (TgError, PicixError, TransportUnknown) as e:
            _clear_relogin_pending(store, relogin_code)
            reason = _fmt_relogin_error(e)
            log.warning("自动重新登录失败: %s（%s）", e, reason)
            return False, reason
        last_poll_err = ""
        for _ in range(30):
            await asyncio.sleep(3)
            r = await poll_login(store, client)
            if r.get("status") == "confirmed":
                return True, ""
            if r.get("status") == "expired":
                return False, "登录码已过期"
            if r.get("status") == "none":
                return False, "登录状态已重置"
            if r.get("error"):
                last_poll_err = str(r["error"])
        _clear_relogin_pending(store, relogin_code)
        if last_poll_err:
            return False, f"等待登录确认超时（{_truncate_reason(last_poll_err, 80)}）"
        return False, "已发 TG 确认，但 90s 内未收到站点确认"
    except asyncio.CancelledError:
        _clear_relogin_pending(store, relogin_code)
        raise


async def auto_relogin(store: Store, client: PicixClient) -> bool:
    """401 后自动恢复薄封装（兼容旧调用方）。"""
    ok, _ = await _auto_relogin_with_reason(store, client)
    return ok


# ---------- 任务周期与解锁计划（）----------

def _task_claimed(task: dict[str, Any]) -> bool:
    return bool(task.get("progress"))


def _task_done(task: dict[str, Any]) -> bool:
    """当期完成判定：finishedAt 非零，或 progress >= target。"""
    p = task.get("progress") or {}
    if p.get("finishedAt"):
        return True
    try:
        prog = float(p.get("progress") or 0)
        tgt = float(p.get("target") or task.get("target") or 0)
    except (TypeError, ValueError):
        return False
    return tgt > 0 and prog >= tgt


def _monthly_state(tasks: list[dict[str, Any]]) -> tuple[bool, int, float | None]:
    """扫描月度任务：返回 (是否有有效未完成, 3天内冲刺最大缺口, 最早冲刺到期时间戳)。"""
    need = False
    sprint_deficit = 0
    sprint_end: float | None = None
    now = time.time()
    for t in tasks:
        code = str(t.get("code") or "")
        if not code.startswith("M_UL"):
            continue
        if _task_done(t):
            continue
        if not _task_claimed(t):
            # 未申领的月度任务不计需求（申领失败由流水线记错误）
            continue
        p = t.get("progress") or {}
        pe = (
            p.get("periodEndsAt")
            or t.get("periodEndsAt")
            or p.get("cycleEndAt")
            or t.get("cycleEndAt")
        )
        v = to_epoch(pe)
        if v is not None and v <= now:
            continue  # 已过期月度任务不计需求与冲刺
        need = True
        try:
            tgt = float(p.get("target") or t.get("target") or 0)
            prog = float(p.get("progress") or 0)
            task_deficit = max(1, int(math.ceil(tgt - prog))) if tgt > 0 else 1
        except (TypeError, ValueError):
            task_deficit = 1
        if v is not None and math.ceil((v - now) / 86400) <= 3:
            sprint_end = min(sprint_end, v) if sprint_end is not None else v
            sprint_deficit = max(sprint_deficit, task_deficit)
    return need, sprint_deficit, sprint_end


def plan_unlocks(tasks: list[dict[str, Any]], cfg: dict[str, Any]) -> dict[str, Any]:
    """解锁决策公式。返回 {total, daily, monthly, cap, sprint, reason}。"""
    daily_need = False
    for t in tasks:
        code = str(t.get("code") or "")
        if code.startswith("D_UL") and _task_claimed(t) and not _task_done(t):
            daily_need = True
            break
    monthly_need, monthly_deficit, monthly_end = _monthly_state(tasks)

    cap = int(cfg.get("max_unlocks_per_run") or 2)
    try:
        pace = int(cfg.get("monthly_unlocks_per_day") or 0)
    except (TypeError, ValueError):
        pace = 0
    pace = max(0, min(5, pace))
    daily = 1 if daily_need else 0
    monthly = pace if monthly_need else 0
    total = min(daily + monthly, cap)
    reason = f"每日{daily}+月度{monthly}"
    sprint = False
    if monthly_need and monthly_end is not None:
        now = time.time()
        if now < monthly_end:  # 已过期周期不触发冲刺
            days_left = math.ceil((monthly_end - now) / 86400)
            if days_left <= 3 and monthly_deficit > 0:
                total = max(total, min(cap, monthly_deficit))
                sprint = True
                reason += f"｜冲刺：剩{days_left}天 缺口{monthly_deficit}"
    return {
        "total": total,
        "daily": daily,
        "monthly": monthly,
        "cap": cap,
        "sprint": sprint,
        "reason": reason,
    }


def _finalize(detail: dict[str, Any], plan: dict[str, Any] | None, force: bool = False) -> str:
    """终态归并。仅真实产生结果/副作用（或未知结果）才计 has_action。"""
    errors = detail["errors"]
    done = int(detail.get("confirmed_unlocks") or 0)
    total = int((plan or {}).get("total") or 0)
    mall_action = (
        (detail.get("mall") or {}).get("action")
        if isinstance(detail.get("mall"), dict)
        else None
    )
    has_unknown_unlock = any(u.get("kind") == "unknown" for u in detail["unlocks"])
    has_action = bool(
        done > 0
        or detail["accepted"]
        or mall_action in ("bought", "unknown")
        or has_unknown_unlock
    )
    if not force and total == 0 and not has_action and not errors:
        return "skipped"
    if errors and not has_action:
        return "failed"
    if errors or (total > 0 and done < total):
        return "partial"
    return "success"


# ---------- 推送（）----------

def _local_date(store: Store) -> str:
    tz_name = store.get_config().get("timezone") or "Asia/Shanghai"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = SHANGHAI
    return datetime.now(tz).strftime("%Y-%m-%d")


async def _push(store: Store, text: str, parse_mode: str | None = None) -> bool:
    """经 Bot 推送（唯一通道）。parse_mode="HTML" 时 text 须已转义。失败返回 False（不抛，不阻塞流水线结果）。"""
    try:
        await bot_send(store, text, parse_mode=parse_mode)
        return True
    except Exception as e:  # noqa: BLE001 — 推送失败只记日志
        log.warning("推送失败: %s", e)
        return False


async def _notify_session_invalid(store: Store, recovered: bool, reason: str = "") -> None:
    """会话失效提醒：区分恢复成功/失败，各每自然日最多 1 条（claim_kv 原子占位）。"""
    suffix = "ok" if recovered else "fail"
    key = f"notify:session:{_local_date(store)}:{suffix}"
    if not store.claim_kv(key):
        return
    if recovered:
        text = "Picix 会话已自动恢复，流水线继续。"
    elif reason == "未开启 TG 自动重登":
        text = "Picix 会话失效（未开启自动重登），请到面板重新登录；开启自动重登可自动恢复。"
    elif reason:
        text = f"Picix 会话失效且自动恢复失败：{reason}。请到面板重新登录。"
    else:
        text = "Picix 会话失效且自动恢复失败，请到面板重新登录（开启自动重登可自动恢复）。"
    await _push(store, text)


async def _notify_consumption(store: Store, mc: dict[str, Any] | None) -> None:
    """最低消费临界提醒：每结算周期 1 条，键用 nextSettlementAt 原值。"""
    if not isinstance(mc, dict) or not mc:
        return
    shortfall = mc.get("estimatedShortfall")
    nxt = mc.get("nextSettlementAt")
    if shortfall is None or not nxt:
        return
    try:
        if float(shortfall) <= 0:
            return
    except (TypeError, ValueError):
        return
    nxt_v = to_epoch(nxt)
    if nxt_v is None:
        return
    days = (nxt_v - time.time()) / 86400
    if days > 3:
        return
    key = f"notify:consume:{nxt}"
    if not store.claim_kv(key):
        return
    await _push(store, f"最低消费临界：距结算不足 3 天，预估缺口 {shortfall} 分，请补足。")


_STATUS_LABEL = {"success": ("✅", "运行成功"), "partial": ("⚠️", "部分完成"), "failed": ("❌", "运行失败")}
_MALL_NOT_BOUGHT = {  # 商城 action → 购买未完成的原因（推送用）；都是终态，不对账
    "skipped": "未配置购买商品",
    "error": "资源包状态获取失败",
    "failed": "支付未成功",
    "unknown": "支付结果未知",
}


def _e(value: Any) -> str:
    """Telegram HTML 文本转义（标题/错误信息可能含 < > &）。"""
    return html.escape(str(value if value is not None else ""), quote=False)


def _num(value: Any) -> str:
    """数值展示：非科学计数法、去掉多余小数位；非法值 HTML 转义后输出。"""
    try:
        v = float(value)
        if not math.isfinite(v):
            return _e(value)
        if v.is_integer():
            return str(int(v))
        return f"{v:.4f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return _e(value)


def _fmt_md(ts: Any) -> str:
    v = to_epoch(ts)
    if v is None:
        return ""
    try:
        return f"{datetime.fromtimestamp(v, SHANGHAI):%m-%d}"
    except (OSError, OverflowError, ValueError, TypeError):
        return ""


def _clip(value: Any, n: int) -> str:
    s = str(value or "")
    return s if len(s) <= n else s[:n] + "…"


def _fmt_accepted(detail: dict[str, Any]) -> str:
    """本轮申领的任务：名称×目标（奖励积分）。旧版记录只存 code 字符串，兼容。"""
    items = []
    for a in detail["accepted"]:
        if not isinstance(a, dict):
            items.append(_e(a))
            continue
        s = _e(a.get("name") or a.get("code"))
        if a.get("target"):
            s += f"×{_num(a['target'])}"
        if a.get("rewardPoints"):
            s += f"（+{_num(a['rewardPoints'])}）"
        items.append(s)
    return "、".join(items)


def _fmt_progress(snapshot: list[dict[str, Any]]) -> str:
    """已申领任务的进度（未申领不列）：名称 进度/目标，当期完成打勾。"""
    parts = []
    for t in snapshot:
        prog = t.get("progress")
        if prog is None:
            continue
        tgt = t.get("progressTarget") or t.get("target")
        done = bool(t.get("finishedAt"))
        if not done and tgt:
            try:
                done = float(prog) >= float(tgt)
            except (TypeError, ValueError):
                pass
        name = _e(t.get("name") or t.get("code"))
        target_text = _num(tgt) if tgt is not None else "?"
        parts.append(f"{name} {_num(prog)}/{target_text}" + (" ✅" if done else ""))
    return "｜".join(parts)


def _fmt_mall(mall: dict[str, Any]) -> str:
    """资源包现状（「任务与资产」里的一行）。没买成的原因在 errors 里，归「问题」段。"""
    action = mall.get("action")
    remaining = mall.get("remaining")
    need = int(mall.get("need") or 0)
    if action == "bought":
        purchase = mall.get("purchase") or {}
        amount = int(mall.get("bought_amount") or 0)
        name = purchase.get("good_name") or f"商品#{purchase.get('good_id')}"
        text = f"已购「{_e(name)}」" + (f"{amount} 次" if amount else "")
        if purchase.get("price") is not None:
            text += f"（{_num(purchase['price'])} 分）"
        if remaining is not None and amount > 0:
            text += f"，现可用 {remaining + amount} 次"
        return text
    stock_parts = []
    for p in mall.get("packages") or []:
        md = _fmt_md(p.get("expiresAt"))
        exp_text = f"（{md} 到期）" if md else "（长期）"
        stock_parts.append(f"{_e(p.get('name'))} 剩 {p.get('remaining')}/{p.get('total')} 次{exp_text}")
    if stock_parts:
        return "、".join(stock_parts)
    if remaining is None:
        return "状态未知（列表拉取失败）"
    if remaining > 0:
        return f"可用 {remaining} 次"
    return "无可用包" + ("" if need else "（本轮无解锁计划，未购买）")


def _fmt_unlock(u: dict[str, Any]) -> str:
    """「本次解锁」里的一行；失败原因统一放「问题」段，这里只打标记。"""
    mark = "✅" if u.get("ok") else ("❓" if u.get("kind") == "unknown" else "❌")
    name = _clip(u.get("title"), 40) or f"movieId={u.get('movieId')}"
    return f"· {mark} {_e(name)}（#{u.get('movieId')}）"


def _fmt_points(points: Any, points_prev: Any) -> str:
    """积分余额；能取到上一轮时带环比。"""
    text = _num(points)
    if points_prev is not None:
        try:
            delta = int(float(points) - float(points_prev))
        except (TypeError, ValueError):
            delta = 0
        if delta:
            text += f"（{'+' if delta > 0 else ''}{delta}）"
    return text


def _join_blocks(head: str, section_lines: list[tuple[str, list[str]]]) -> str:
    blocks = [head]
    for title, lines in section_lines:
        if lines:
            blocks.append(title + "\n" + "\n".join(lines))
    return "\n\n".join(blocks)


def _fmt_summary(detail: dict[str, Any], status: str, points_prev: Any = None) -> str:
    """运行结果汇总（Telegram HTML），分段、空行隔开，同一条信息只出现一次。

    超长时按行裁剪次要明细，保证不超过 Telegram 4096 字符限制且 HTML 标签闭合。
    """
    icon, label = _STATUS_LABEL.get(status, ("ℹ️", status))
    plan = detail.get("plan") or {}
    total = int(plan.get("total") or 0)
    done = int(detail.get("confirmed_unlocks") or 0)
    head = f"<b>{icon} Picix {_e(label)}</b>"
    if plan:
        head += f"\n└ 计划 {total}（{_e(plan.get('reason'))}）｜解锁成功 {done}/{total}"

    problems = ["· " + _e(_clip(e, 160)) for e in detail["errors"][:5]]
    if status == "partial" and not detail["errors"]:
        problems.append(f"· 片单里没有可解锁的影片：计划 {total} 部，成功 {done} 部")

    unlocks = detail["unlocks"]
    unlock_lines = [_fmt_unlock(u) for u in unlocks[:10]]
    if len(unlocks) > 10:
        unlock_lines.append(f"· …共 {len(unlocks)} 条解锁记录")

    facts: list[str] = []
    progress = _fmt_progress(detail.get("tasks_snapshot") or [])
    if progress:
        facts.append("· 任务：" + progress)
    if detail["accepted"]:
        facts.append("· 领取：" + _fmt_accepted(detail))
    mall = detail.get("mall")
    if isinstance(mall, dict) and mall:
        facts.append("· 资源包：" + _fmt_mall(mall))
    if detail.get("points") is not None:
        facts.append("· 积分：" + _fmt_points(detail["points"], points_prev))

    sections = [
        ("<b>⚠️ 问题</b>", problems),
        ("<b>🔓 本次解锁</b>", unlock_lines),
        ("<b>📊 任务与资产</b>", facts),
    ]
    text = _join_blocks(head, sections)
    if len(text) <= _SUMMARY_LIMIT:
        return text

    for idx in (1, 0, 2):
        lines = sections[idx][1]
        while len(_join_blocks(head, sections)) > _SUMMARY_LIMIT and len(lines) > 1:
            lines.pop()
        if lines and len(_join_blocks(head, sections)) > _SUMMARY_LIMIT:
            lines[-1] = "· …（内容过长已略）"
        elif len(lines) >= 1 and len(_join_blocks(head, sections)) <= _SUMMARY_LIMIT:
            break
    text = _join_blocks(head, sections)
    if len(text) > _SUMMARY_LIMIT:
        text = head[:_SUMMARY_LIMIT]
    return text


async def send_notify_test(store: Store) -> dict[str, Any]:
    """测试推送端点：不消耗去重键；异常向上抛（端点返回 400 + 原因）。"""
    await bot_send(store, "Picix 助手测试推送：通道正常。")
    return {"sent": True}


# ---------- 401 统一恢复（）----------

async def _handle_auth_failure(store: Store, client: PicixClient, detail: dict[str, Any]) -> bool:
    """标记会话失效（不清除，保留旧会话供人工核对），尝试自动恢复并推送提醒。

    先把 401 记进 errors（恢复中途崩溃时运行记录仍能说明原因）；恢复成功则移除——
    上层会整轮重试，结果以重试为准，401 不算本轮错误。恢复失败才留在 errors。
    """
    store.put("session_invalid", time.time())
    auth_err = "会话失效（401）"
    detail["errors"].append(auth_err)
    recovered, reason = await _auto_relogin_with_reason(store, client)
    if recovered:
        detail["errors"].remove(auth_err)
        detail["steps"].append("TG 自动重新登录成功")
    else:
        suffix = f"（{reason}）" if reason else ""
        detail["errors"][-1] = f"{auth_err}；自动恢复失败{suffix}，请手动登录"
    await _notify_session_invalid(store, recovered, reason=reason)
    return recovered


# ---------- 每日流水线 ----------

async def run_daily(
    store: Store, client: PicixClient, trigger: str = "manual", force: bool = False
) -> dict[str, Any]:
    """执行一次每日流程，返回 detail 结构供 runs 表与 UI 展示。

    401 恢复语义：恢复成功后整轮重试一次（auth_budget 控制，最多一次）；
    恢复失败则本轮按已产生进度归并终态并推送提醒。
    """
    cfg = store.get_config()
    run_id = store.start_run(trigger)
    detail: dict[str, Any] = {
        "run_id": run_id,
        "trigger": trigger,
        "force": force,
        "steps": [],
        "unlocks": [],
        "errors": [],
        "accepted": [],
    }
    session = store.get_session()
    if not session:
        detail["errors"].append("未登录，跳过执行")
        store.finish_run(run_id, "skipped", detail)
        return detail

    plan: dict[str, Any] | None = None
    status = "failed"
    auth_budget = 1  # 每轮 401 恢复预算：恢复后整轮重试一次
    try:
        try:
            for _attempt in range(2):
                session = store.get_session()
                if not session:
                    detail["errors"].append("会话丢失，终止本轮")
                    break
                err_mark = len(detail["errors"])
                try:
                    plan, status = await _pipeline(store, client, session, cfg, detail, force)
                    break
                except PicixError as e:
                    if e.status == 401:
                        if auth_budget > 0:
                            auth_budget -= 1
                            before_recover_err_len = len(detail["errors"])
                            if await _handle_auth_failure(store, client, detail):
                                detail["steps"].append("会话已恢复，整轮重试")
                                detail["unlocks"] = [
                                    u for u in detail["unlocks"] if u.get("ok") or u.get("kind") == "unknown"
                                ]
                                detail["errors"][err_mark:before_recover_err_len] = [
                                    m
                                    for m in detail["errors"][err_mark:before_recover_err_len]
                                    if "结果未知" in m
                                ]
                                continue
                            raise  # 恢复失败，保留此前报错与解锁记录
                        detail["errors"].append("会话恢复后重试仍 401，请手动登录")
                        raise
                    detail["errors"].append(f"API 错误: {e}")
                    raise
        except PicixError:
            pass
        except TransportUnknown as e:
            detail["errors"].append(f"传输未知错误: {e}")
        except Exception as e:  # noqa: BLE001 — 单次运行失败要完整记录，不让调度器静默
            detail["errors"].append(f"意外错误: {e!r}")

        if plan is not None:
            detail["plan"] = plan
        detail["confirmed_unlocks"] = sum(1 for u in detail["unlocks"] if u.get("ok"))
        status = _finalize(detail, detail.get("plan"), force)
        detail["status"] = status

        if status != "skipped":
            try:
                prev_points = next(
                    (
                        r["detail"].get("points")
                        for r in store.list_runs(limit=10)
                        if r.get("id") != run_id
                        and isinstance(r.get("detail"), dict)
                        and r["detail"].get("points") is not None
                    ),
                    None,
                )
                text = _fmt_summary(detail, status, prev_points)
                eff_plan = detail.get("plan")
                if isinstance(eff_plan, dict) and eff_plan.get("sprint"):
                    text = "🚀【冲刺】" + text
                if await _push(store, text, "HTML"):
                    detail["notified"] = True
                await _notify_consumption(store, detail.get("minimum_consumption"))
            except Exception as e:  # noqa: BLE001 — 推送阶段故障不得阻塞 finish_run
                log.warning("推送阶段异常: %r", e)

        store.finish_run(run_id, status, detail)
        log.info(
            "运行结束 status=%s unlocks=%d errors=%d",
            status,
            detail["confirmed_unlocks"],
            len(detail["errors"]),
        )
        return detail
    except asyncio.CancelledError:
        if plan is not None:
            detail["plan"] = plan
        if "任务被中断" not in detail["errors"]:
            detail["errors"].append("任务被中断")
        detail["confirmed_unlocks"] = sum(1 for u in detail["unlocks"] if u.get("ok"))
        status = _finalize(detail, detail.get("plan"), force)
        detail["status"] = status
        store.finish_run(run_id, status, detail)
        raise


async def _run_unlocks(
    client: PicixClient,
    session: dict[str, Any],
    cfg: dict[str, Any],
    detail: dict[str, Any],
    plan: dict[str, Any],
) -> None:
    """阶段 ③：按片单顺序解锁影片（单部失败跳过下一个；未知结果连续 2 次熔断）。"""
    total = int(plan["total"])
    detail["steps"].append(f"解锁计划 {total}（{plan['reason']}），上限 {plan['cap']}")
    done = sum(1 for u in detail["unlocks"] if u.get("ok"))
    attempted_ids: set[int] = set()
    for u in detail["unlocks"]:
        if u.get("movieId") is not None:
            try:
                attempted_ids.add(int(u["movieId"]))
            except (TypeError, ValueError):
                pass
    unknown_streak = 0
    if total <= 0:
        return
    if not cfg["unlock_list_ids"]:
        detail["errors"].append("未配置解锁片单（unlock_list_ids），无法解锁")
        return

    for list_id in cfg["unlock_list_ids"]:
        if done >= total or unknown_streak >= 2:
            break
        try:
            ml = await client.get_movie_list(session, int(list_id))
        except (PicixError, TransportUnknown) as e:
            if isinstance(e, PicixError) and e.status == 401:
                raise
            detail["errors"].append(f"片单 {list_id} 拉取失败: {e}")
            continue
        movies = (
            ml.get("list")
            if isinstance(ml, dict) and isinstance(ml.get("list"), list)
            else []
        )
        for m in movies:
            if done >= total or unknown_streak >= 2:
                break
            if not isinstance(m, dict) or m.get("isUnlock"):
                continue
            movie_id = m.get("id") or m.get("movieId")
            title = str(m.get("title") or "")
            if not movie_id:
                continue
            try:
                mid = int(movie_id)
            except (TypeError, ValueError):
                continue
            if mid in attempted_ids:
                continue
            link_id = int(m.get("movieListLinkId") or 0)
            if not link_id:
                detail["steps"].append(f"影片 {mid} 缺少 movieListLinkId，跳过")
                continue
            attempted_ids.add(mid)
            try:
                await client.unlock_movie(session, mid, link_id)
                done += 1
                unknown_streak = 0
                detail["unlocks"].append(
                    {
                        "movieId": mid,
                        "title": title,
                        "listId": list_id,
                        "movieListLinkId": link_id,
                        "ok": True,
                    }
                )
                log.info("解锁成功 movieId=%s listId=%s linkId=%s", mid, list_id, link_id)
            except PicixError as e:
                if e.status == 401:
                    raise
                detail["unlocks"].append(
                    {
                        "movieId": mid,
                        "title": title,
                        "listId": list_id,
                        "movieListLinkId": link_id,
                        "ok": False,
                        "kind": "business",
                        "error": str(e),
                    }
                )
                detail["errors"].append(f"解锁《{_clip(title, 30) or mid}》（#{mid}）失败：{e}")
            except TransportUnknown as e:
                unknown_streak += 1
                detail["unlocks"].append(
                    {
                        "movieId": mid,
                        "title": title,
                        "listId": list_id,
                        "movieListLinkId": link_id,
                        "ok": False,
                        "kind": "unknown",
                        "error": str(e),
                    }
                )
                detail["errors"].append(f"解锁《{_clip(title, 30) or mid}》（#{mid}）结果未知：{e}")
        if unknown_streak >= 2:
            detail["steps"].append("连续 2 次未知结果，终止本轮解锁")
    if done < total:
        detail["steps"].append(f"解锁完成 {done}/{total}")


async def _pipeline(
    store: Store,
    client: PicixClient,
    session: dict[str, Any],
    cfg: dict[str, Any],
    detail: dict[str, Any],
    force: bool,
) -> tuple[dict[str, Any] | None, str]:
    """五阶段流水线主体。返回 (plan, status)。抛 401 PicixError 由上层恢复重试。"""
    tasks = await _collect_tasks_async(client, session)
    detail["steps"].append(f"任务列表共 {len(tasks)} 项")
    accept_codes = set(cfg.get("accept_task_codes") or [])
    for t in tasks:
        code = str(t.get("code") or "")
        if not t.get("progress") and code in accept_codes:
            try:
                await client.accept_task(session, code)
                detail["accepted"].append(
                    {
                        "code": code,
                        "name": str(t.get("name") or code),
                        "target": t.get("target") or (t.get("progress") or {}).get("target"),
                        "rewardPoints": t.get("rewardPoints"),
                    }
                )
                log.info("领取任务 %s", code)
            except PicixError as e:
                if e.status == 401:
                    raise
                detail["errors"].append(f"领取 {code} 失败: {e}")
    if detail["accepted"]:
        tasks = await _collect_tasks_async(client, session)

    plan = detail.get("plan") or plan_unlocks(tasks, cfg)
    detail["plan"] = plan
    already_done = sum(1 for u in detail["unlocks"] if u.get("ok"))
    need = max(0, int(plan["total"]) - already_done) if cfg["unlock_list_ids"] else 0

    should_check_mall = (
        cfg["mall_enabled"]
        and (force or int(plan["total"]) > 0 or bool(detail["accepted"]))
        and (detail.get("mall") or {}).get("action") not in ("bought", "unknown")
    )
    if should_check_mall:
        async with purchase_lock:
            mall_result = await ensure_package(
                store, client, session, int(cfg["mall_good_id"]), need=need
            )
        detail["mall"] = mall_result
        detail["steps"].append(
            f"商城：可用资源包 {mall_result.get('usable_packages')} 个，剩余 {mall_result.get('remaining')} 次，"
            f"本轮需 {need} 次，动作 {mall_result.get('action')}"
        )
        action = mall_result.get("action")
        if action in _MALL_NOT_BOUGHT:
            purchase = mall_result.get("purchase") or {}
            reason = purchase.get("error") or mall_result.get("error") or "原因未知"
            hint = "；请到站点核对订单" if action == "unknown" else ""
            detail["errors"].append(
                f"资源包购买未完成（{_MALL_NOT_BOUGHT[action]}）：{reason} → 不足部分走积分解锁{hint}"
            )

    await _run_unlocks(client, session, cfg, detail, plan)

    try:
        tasks_after, uc = await asyncio.gather(
            _collect_tasks_async(client, session),
            client.load_user_config(session),
        )
        detail["tasks_snapshot"] = [
            {
                "code": t.get("code"),
                "name": t.get("name"),
                "periodType": t.get("periodType"),
                "cycleEndAt": t.get("cycleEndAt"),
                "acceptStartAt": t.get("acceptStartAt"),
                "target": t.get("target"),
                "rewardPoints": t.get("rewardPoints"),
                "progress": (t.get("progress") or {}).get("progress"),
                "progressTarget": (t.get("progress") or {}).get("target"),
                "finishedAt": (t.get("progress") or {}).get("finishedAt"),
            }
            for t in tasks_after
        ]
        if isinstance(uc, dict):
            detail["points"] = uc.get("points") if "points" in uc else uc.get("pointBalance")
            mc = uc.get("minimumConsumption") or uc.get("minimum_consumption") or {}
            if isinstance(mc, dict) and mc:
                detail["minimum_consumption"] = mc
    except (PicixError, TransportUnknown) as e:
        if isinstance(e, PicixError) and e.status == 401:
            store.put("session_invalid", time.time())
        detail["errors"].append(f"快照失败: {e}")

    detail["confirmed_unlocks"] = sum(1 for u in detail["unlocks"] if u.get("ok"))
    status = _finalize(detail, plan, force)
    return plan, status


async def _collect_tasks_async(client: PicixClient, session: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cursor = 0
    seen: set[int] = {0}
    for _ in range(20):
        resp = await client.tasks_list(session, after_id=cursor)
        page_items = resp.get("items") if isinstance(resp, dict) else None
        if not isinstance(page_items, list) or not page_items:
            break
        items.extend(page_items)
        next_cursor = resp.get("nextCursor")
        if next_cursor in (None, ""):
            break
        try:
            nxt = int(next_cursor)
        except (TypeError, ValueError):
            log.warning("任务游标非整数，停止分页: %r", next_cursor)
            break
        if nxt in seen:
            break
        seen.add(nxt)
        cursor = nxt
    return items


def build_status_response(store: Store, remote_data: dict[str, Any] | None) -> dict[str, Any]:
    """在缓存/实时远端快照上叠加最新本地 SQLite 状态字段。"""
    session = store.get_session()
    out: dict[str, Any] = {"logged_in": bool(session), "version": APP_VERSION}
    if session:
        out["logged_at"] = session.get("logged_at")
        out["session_invalid"] = bool(store.get("session_invalid"))
        if isinstance(remote_data, dict):
            for key in ("tasks", "user_config", "minimum_consumption", "api_error"):
                if key in remote_data:
                    out[key] = remote_data[key]
    out["last_runs"] = store.list_runs(limit=10)
    return out


def _same_session(store: Store, session: dict[str, Any]) -> bool:
    cur = store.get_session()
    if not isinstance(cur, dict):
        return False
    return (
        cur.get("session_id") == session.get("session_id")
        and cur.get("token") == session.get("token")
    )


async def fetch_status_remote(
    store: Store, client: PicixClient, session: dict[str, Any]
) -> dict[str, Any]:
    """并发拉取远端任务与用户配置，并在成功时持久化冷启动快照。"""
    remote: dict[str, Any] = {}
    tasks_task = asyncio.create_task(_collect_tasks_async(client, session))
    uc_task = asyncio.create_task(client.load_user_config(session))
    try:
        tasks, uc = await asyncio.gather(tasks_task, uc_task)
    except (PicixError, TransportUnknown) as e:
        for t in (tasks_task, uc_task):
            if not t.done():
                t.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(tasks_task, uc_task, return_exceptions=True)
        err = str(e)
        if isinstance(e, PicixError) and e.status == 401:
            if _same_session(store, session):
                store.put("session_invalid", time.time())
            err += "（会话失效，待自动恢复或手动登录）"
        remote["api_error"] = err
        return remote

    remote["tasks"] = tasks
    remote["user_config"] = uc if isinstance(uc, dict) else {}
    mc = (
        uc.get("minimumConsumption") or uc.get("minimum_consumption") or {}
        if isinstance(uc, dict)
        else {}
    )
    if isinstance(mc, dict) and mc:
        remote["minimum_consumption"] = mc
    if _same_session(store, session):
        store.delete("session_invalid")
        snap = dict(remote)
        snap["cached_at"] = time.time()
        store.put("status_snapshot", snap)
    return remote


async def fetch_status(store: Store, client: PicixClient) -> dict[str, Any]:
    """供状态页使用：会话态 + 实时任务 + 积分。

    401 不再清除会话（保留旧凭据供恢复/人工核对），只标记 session_invalid。
    """
    session = store.get_session()
    remote = await fetch_status_remote(store, client, session) if session else None
    return build_status_response(store, remote)
