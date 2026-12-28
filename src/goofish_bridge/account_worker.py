"""每账号独立进程：唯一接收循环、发送队列和有界恢复，不直接写业务库。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import random
import re
import time
from pathlib import Path
from uuid import uuid4

import requests

from goofish_bridge.account import (
    account_lock,
    bound_uid,
    initialize_account,
    load_session,
    refresh_session,
    validate_uid,
)
from goofish_bridge.bitbrowser_cookie import BitBrowserError
from goofish_bridge.config import AccountPaths, Config
from goofish_bridge.goofish_adapter import (
    connection,
    conversation_entries,
    conversation_frame,
    history_frame,
    history_models,
    normalize_id,
    send_frame,
)
from goofish_bridge.lifecycle import configure_file_log
from goofish_bridge.media import MediaError, prepare_image
from goofish_bridge.messages import (
    CARD_SUMMARIES,
    ITEM_SUMMARIES,
    LINK_PREFIX,
    from_history,
    from_push,
    is_link_summary,
    is_order_id,
    item_card_payload,
    profile_avatar,
    profile_nickname,
    session_item,
    session_order,
)
from goofish_bridge.reply_rules import MAX_REPLY_LENGTH
from goofish_cli.core import guard, limiter
from goofish_cli.core.errors import (
    AuthRequiredError,
    GoofishError,
    RateLimitedError,
    RiskControlError,
)
from goofish_cli.core.mtop import call
from goofish_cli.core.sign import generate_mid
from goofish_cli.core.token import get_access_token, refresh_login
from goofish_cli.core.ws import extract_meta_event

SESSION_REFRESH_SECONDS = 600
AUTH_RECOVERY_LIMIT = 2
AUTH_RECOVERY_WINDOW = 600
AUTH_RECOVERY_DELAY = 5
# 认证恢复失败后每轮重试前的等待秒数，逐轮加长，之后固定用最后一项；每轮只按原窗口续登一次。
# 比特限制窗口打开次数，原先每 10 分钟续登两次，一直失败时单账号一天可打开两百多次。
AUTH_RETRY_DELAYS = (600, 1200, 2400, 3600)
# 启动装载凭据首次失败后的重试等待秒数；之后按 AUTH_RETRY_DELAYS。
LOAD_RETRY_SECONDS = 60


def retry_delay(round_index):
    """第 round_index 轮（从 0 起）重试前的等待秒数。"""
    return AUTH_RETRY_DELAYS[min(round_index, len(AUTH_RETRY_DELAYS) - 1)]
# 本程序发出的消息若被服务端回推，在该时间窗内按“会话+正文”识别为回显，不视为本人人工回复。
ECHO_WINDOW_SECONDS = 120
# 启动与重连补拉的会话列表每页条数及每轮会话数上限。
CATCHUP_PAGE_SIZE = 50
CATCHUP_MAX_CHATS = 200
# 从上次连接最后收到数据的时间再往前查 30 分钟，覆盖掉线前未及时同步的消息。
RECONNECT_OVERLAP_SECONDS = 30 * 60
# 单个会话补拉历史：最多翻页数（每页 20 条）与总限时秒数。
HISTORY_MAX_PAGES = 10
HISTORY_TIMEOUT = 60
# 会话列表被流控时 body 里的业务码；沿用开源实现（zhinianboke/xianyu-auto-reply）的退避重试。
FLOW_CONTROL_CODE = "400600001"
FLOW_CONTROL_BACKOFF = 2


CONSIGN_API = "mtop.taobao.idle.logistic.consign.dummy"
# 本店头像与闲鱼昵称：查个人主页头部（只读，self=true）；库里没有或已过期才查，每次运行最多一次。
# 2026-11-26 买家头像已去掉：启动批量查买家主页在用户电脑上触发 FAIL_SYS_USER_VALIDATE。
AVATAR_API = "mtop.idle.web.user.page.head"


def consign_failure(exc, attempted):
    """把发货异常映射为 (状态, 可展示原因)；只保留平台错误码与提示，不含 Cookie 或原始响应。"""
    if isinstance(exc, RiskControlError):
        return ("RISK", "触发风控，账号已暂停") if attempted else ("FAILED", "风控熔断中，未发货")
    if isinstance(exc, RateLimitedError):
        return "FAILED", "发货过于频繁，请稍后重试"
    if isinstance(exc, AuthRequiredError):
        return "FAILED", f"登录态失效（{auth_error_summary(exc)}），恢复后请重试"
    if isinstance(exc, GoofishError):
        ret = (exc.raw or {}).get("ret") if isinstance(exc.raw, dict) else None
        first = str(ret[0]) if isinstance(ret, list) and ret else ""
        code, _, message = first.partition("::")
        if "ORDER_ALREADY_DELIVERY" in first:
            return "DONE", ""
        if code == "ORDER_STATUS_ERROR":
            return "FAILED", "闲鱼拒绝发货，请核对订单号，确认订单为待发货且未退款后再试（ORDER_STATUS_ERROR）"
        if "BUYER_CONFIRM_INFO" in first:  # 2026-12-19 小刀订单付款后买家未确认信息
            return "FAILED", "买家还没确认信息，暂时不能发货"
        code = code if re.fullmatch(r"[A-Za-z0-9_.]{1,64}", code) else "未知错误码"
        return "FAILED", f"{code} {message.strip()[:80]}".strip()
    if isinstance(exc, ValueError) and not attempted:
        return "FAILED", str(exc)[:80]
    if attempted:
        return "UNKNOWN", f"{type(exc).__name__}，请到闲鱼核对是否已发货"
    return "FAILED", type(exc).__name__


def auth_error_summary(exc):
    """仅保留白名单错误码，避免把 Cookie、地址和协议正文写入日志。"""
    codes = ("FAIL_SYS_SESSION_EXPIRED", "FAIL_SYS_TOKEN_EXOIRED", "FAIL_SYS_TOKEN_EMPTY",
             "FAIL_SYS_ILLEGAL_ACCESS", "FAIL_SYS_USER_VALIDATE", "RGV587_ERROR", "IM_401")
    code = next((code for code in codes if code in str(exc)), "")
    return type(exc).__name__ + (f":{code}" if code else "")


class Worker:
    def __init__(self, config, key, commands, events, stop, initial):
        self.config, self.key = config, key
        self.commands, self.events, self.stop = commands, events, stop
        self.paths = initialize_account(config, key)
        self.session = load_session(config, self.paths, initial.get("bitbrowser_detail"))
        self.uid = self.session.unb
        self.futures = {}
        self.client = None
        self.sending = None
        self.consigning = None
        self.pending_history = {}
        self.catchup_queue, self.catchup_stats = [], {}
        self.reconnect_since = initial.get("reconnect_since")
        self.positions = {r["cid"]: r["watermark"] for r in initial["positions"]}
        # monitor_start 为会话下限（同步天数），决定补拉哪些会话；message_floor 为会话内补拉的最早时间（保留天数）。
        self.monitor_start = initial["monitor_start"]
        self.message_floor = initial["message_floor"]
        self.checkpoints = {r["cid"]: r.get("checkpoint") or self.monitor_start for r in initial["positions"]}
        self.seen_sources = set()
        self.last_history_request = 0.0
        self.manual_pause = False
        self.auth_error = None
        self.auth_attempts = []
        # 认证恢复已等待的轮数（决定下次间隔）与最近一次上线时间；稳定在线满 AUTH_RECOVERY_WINDOW 才清零轮数。
        self.auth_round, self.online_since = 0, None
        self.http_lock = asyncio.Lock()
        self.session_refresh_at = time.monotonic() + SESSION_REFRESH_SECONDS
        self.last_auth_error = ""
        self.recent_sends = []
        self.own_avatar_due = initial.get("own_avatar_due", True)

    async def emit(self, kind, payload, durable=False):
        identifier = uuid4().hex
        future = asyncio.get_running_loop().create_future() if durable else None
        if future:
            self.futures[identifier] = future
        try:
            await asyncio.to_thread(self.events.put, {
                "id": identifier, "kind": kind, "account": self.key, "uid": self.uid,
                "payload": payload, "durable": durable,
            }, True, 5)
            if future:
                await asyncio.wait_for(future, 15)
        finally:
            self.futures.pop(identifier, None)

    async def ingest(self, event):
        if event is None:
            return
        await self.emit("incoming", event, durable=True)
        if event.get("order_id") and event.get("cid"):
            # 订单卡片里的订单号只记录到会话上，供本人手动发货时带出，不触发任何发货动作。
            await self.emit("session_order", {"cid": event["cid"], "order_id": event["order_id"],
                                              "item_id": "" if event.get("item_shared") else event.get("item_id", ""),
                                              "source": "card"}, durable=True)
        if event.get("source_message_id"):
            self.seen_sources.add(event["source_message_id"])
            if len(self.seen_sources) > 4000:
                self.seen_sources.clear()
        if event.get("cid") and event.get("source_time"):
            self.positions[event["cid"]] = max(self.positions.get(event["cid"], self.message_floor), event["source_time"])

    def _is_echo(self, cid, text):
        """消耗一条匹配的近期发送记录；推送摘要可能截断长文本，按前缀匹配。"""
        now = time.monotonic()
        self.recent_sends = [s for s in self.recent_sends if now - s[2] < ECHO_WINDOW_SECONDS]
        echo = text.rstrip("…. ")
        for index, (sent_cid, sent_text, _) in enumerate(self.recent_sends):
            if sent_cid == cid and (sent_text == text or (echo and sent_text.startswith(echo))
                                    or (is_link_summary(sent_text) and text in ITEM_SUMMARIES)):
                del self.recent_sends[index]
                return True
        return False

    async def decoded(self, raw):
        # 每条推送记一行分类与标识（不记正文），用于排查“在线却收不到消息”。
        log = logging.getLogger("goofish_bridge")
        event = from_push(raw, self.key, self.uid)
        if event:
            log.info("账号 %s 推送：消息 cid=%s 消息ID=%s 本人=%s 解析=%s 类型=%s", self.key, event.get("cid"),
                     event.get("source_message_id"), event.get("customer_uid") == self.uid,
                     event.get("parse_state"), event.get("message_type"))
            own_reply = (event.get("customer_uid") == self.uid and event.get("parse_state") == "OK"
                         and event.get("cid") and not self._is_echo(event["cid"], event["text"]))
            if own_reply:
                # 实时推送中本账号发出、但不是本程序刚发送的消息，视为本人在闲鱼 App 人工回复；正文一并交给主进程显示。
                await self.emit("takeover", {"cid": event["cid"], "source_message_id": event.get("source_message_id"),
                                             "text": event["text"]}, durable=True)
            await self.ingest(event)
            if event["message_type"] == "text_or_summary" and event.get("parse_state", "OK") == "OK" and event.get("cid"):
                if own_reply:
                    # 本人在 App 发的图片或宝贝只有摘要，补拉后再显示主图和商品详情。
                    wanted = (event["text"] == "[图片]" or event["text"] in ITEM_SUMMARIES
                              or is_link_summary(event["text"]))
                else:
                    wanted = (event.get("customer_uid") != self.uid
                              and (event.get("needs_history") or event["text"] in CARD_SUMMARIES | {"[图片]"}))
                if wanted:
                    # 图片、订单和系统卡片的轻量摘要均按同一源消息 ID 补拉正文。
                    self.pending_history[event["cid"]] = event.get("source_message_id") or ""
            return
        meta = extract_meta_event(raw)
        if meta and meta["event"] == "new_msg":
            log.info("账号 %s 推送：新消息通知 cid=%s 消息ID=%s", self.key, meta.get("cid"), meta.get("msg_id"))
            if meta.get("msg_id") not in self.seen_sources:
                self.pending_history[meta["cid"]] = meta.get("msg_id", "")
            return
        operation = raw.get("operation")
        if isinstance(operation, dict) and raw.get("sessionId"):
            log.info("账号 %s 推送：会话激活 cid=%s", self.key, normalize_id(raw["sessionId"]))
            # 会话激活只能提供 CID，绝不把商品卖家 ID 当作客户。
            self.pending_history[normalize_id(raw["sessionId"])] = ""
            # 买家从商品页进入聊天时，商品只出现在会话激活事件里，交给主进程记到会话上。
            item = session_item(raw)
            if item:
                await self.emit("session_item", item, durable=True)
            order = session_order(raw)
            if order:
                await self.emit("session_order", order, durable=True)
        elif isinstance(raw.get("1"), dict):
            log.info("账号 %s 推送：无法识别 键=%s", self.key, sorted(map(str, raw))[:10])
            await self.emit("notice", "收到暂不支持解析的闲鱼事件，请到闲鱼核对。", durable=True)
        else:
            log.info("账号 %s 推送：其他 键=%s", self.key, sorted(map(str, raw))[:10])
        if len(self.pending_history) > 100:
            self.pending_history.clear()
            await self.emit("notice", "补拉会话超过本轮 100 个上限，补拉未完整，请到闲鱼核对。", durable=True)

    async def _report_own_history(self, event):
        """补录本人的文字、图片和商品分享，不接管，也不把订单通知当成本人回复。"""
        if (event.get("customer_uid") != self.uid or event.get("parse_state") != "OK" or not event.get("cid")
                or (event.get("message_type") not in {"text", "image"} and not event.get("item_card"))
                or event.get("source_time") is None):
            return
        payload = {"cid": event["cid"], "source_message_id": event["source_message_id"],
                   "text": "[图片]" if event["message_type"] == "image" else event["text"],
                   "source_time": event["source_time"]}
        if event.get("image_url"):
            # 图片地址已由 messages._image_url 校验为单张闲鱼图片 CDN 地址。
            payload["image_url"] = event["image_url"]
        if event.get("item_card"):
            payload["item_card"] = event["item_card"]
        await self.emit("history_reply", payload, durable=True)

    async def read_history(self, cid, expected="", recovering=False):
        positions = self.checkpoints if recovering else self.positions
        start = positions.get(cid, self.message_floor)
        if recovering and self.reconnect_since is not None:
            start = min(start, self.reconnect_since)
        since = max(start, self.message_floor) - 2
        checkpoint = self.checkpoints.get(cid, self.message_floor)
        newest = checkpoint
        cursor, seen, complete = 9007199254740991, set(), False
        matched = not expected
        reason = "历史达到页数上限"
        try:
            async with asyncio.timeout(HISTORY_TIMEOUT):
                for _page in range(HISTORY_MAX_PAGES):
                    await asyncio.sleep(max(0, 1 - (time.monotonic() - self.last_history_request)))
                    self.last_history_request = time.monotonic()
                    response = await self.client.request(history_frame(generate_mid(), cid, cursor, 20))
                    if response.get("code") != 200:
                        reason = f"历史查询被拒绝（代码 {response.get('code')}）"
                        break
                    body = response.get("body") or {}
                    models = history_models(body)
                    if not isinstance(models, list):
                        reason = "历史正文结构未知"
                        break
                    oldest = time.time()
                    for model in reversed(models):
                        event = from_history(model, self.key, self.uid)
                        if event["source_message_id"] == expected:
                            matched = True
                        if event["source_time"] is not None:
                            oldest = min(oldest, event["source_time"])
                            if event["cid"] == cid and event["parse_state"] == "OK":
                                newest = max(newest, event["source_time"])
                        if (event["source_time"] is None or event["source_time"] >= since
                                or event["source_message_id"] == expected):
                            await self.ingest(event)
                            await self._report_own_history(event)
                    if body.get("hasMore") == 0 or (models and oldest < since):
                        complete, reason = True, ""
                        break
                    cursor = body.get("nextCursor")
                    if not isinstance(cursor, (str, int)) or cursor in seen:
                        reason = "历史游标异常"
                        break
                    seen.add(cursor)
                    await asyncio.sleep(1)
        except TimeoutError:
            reason = "历史补拉超时"
        if not matched:
            complete, reason = False, "轻量通知对应正文未补齐"
        # 实时补正文只查了最新几条时，不能据此确认之前的缺口已经补齐。
        if complete and not recovering and since > checkpoint:
            return True
        result = {"cid": cid, "complete": complete, "gap": reason}
        if complete:
            # 翻页过程中可能又收到推送，最新收到时间不等于本次历史实际覆盖的时间。
            result["checkpoint"] = newest
        await self.emit("sync", result, durable=True)
        if complete:
            self.checkpoints[cid] = newest
        return complete

    async def _list_chats(self, limit, found):
        """从新到旧翻页，将每页会话及时写进 found，返回未取全的原因。"""
        cursor, seen, retries = 9007199254740991, set(), 0
        while True:
            await asyncio.sleep(max(0, 1 - (time.monotonic() - self.last_history_request)))
            self.last_history_request = time.monotonic()
            try:
                response = await self.client.request(conversation_frame(generate_mid(), cursor, CATCHUP_PAGE_SIZE))
            except TimeoutError:
                return "会话列表查询超时"
            body = response.get("body") if isinstance(response.get("body"), dict) else {}
            if body.get("code") == FLOW_CONTROL_CODE:
                if retries >= 2:
                    return "会话列表被流控"
                retries += 1
                await asyncio.sleep(FLOW_CONTROL_BACKOFF * retries)
                continue
            if response.get("code") != 200:
                return f"会话列表被拒绝（代码 {response.get('code')}）"
            entries = conversation_entries(body)
            if entries is None:
                return "会话列表结构未知"
            retries = 0
            for cid, modified in entries:
                found[cid] = max(found.get(cid, 0), modified)
            if (not body.get("hasMore") or any(modified < self.monitor_start for _, modified in entries)
                    or sum(modified >= self.monitor_start for modified in found.values()) > limit):
                return ""
            cursor = body.get("nextCursor")
            if not isinstance(cursor, (str, int)) or cursor in seen:
                return "会话列表游标异常"
            seen.add(cursor)

    async def catchup(self):
        """发现需补拉的会话并排入后台队列，主循环空闲时逐个补拉，不阻塞实时消息的补正文。

        会话列表可翻页，session.sync 实测只给 10 个。重连时复查断线前后活跃的会话，
        即使列表时间还停在上次检查点。列表未取全时退回复查全部已知会话。"""
        limit = int((self.config.raw.get("recovery") or {}).get("catchup_max_chats", CATCHUP_MAX_CHATS))
        found, raw = {}, {}
        list_gap, session_gap = "会话列表查询超时", ""
        try:
            async with asyncio.timeout(60):
                list_gap = await self._list_chats(limit, found)
                # session.sync 另含系统与官方通知会话。补充接口超时也要保留已发现的会话。
                async with self.http_lock:
                    raw = await asyncio.to_thread(call, self.session,
                        api="mtop.taobao.idlemessage.pc.session.sync", data={"fetchNum": 50}, version="3.0")
        except (TimeoutError, requests.Timeout):
            session_gap = "补拉会话发现超时"
        listed = len(found)
        now = time.time()
        for item in (raw.get("data") or {}).get("sessions") or []:
            cid = (item.get("session") or {}).get("sessionId")
            ts = ((item.get("message") or {}).get("summary") or {}).get("ts")
            if cid:
                cid = normalize_id(str(cid))
                if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
                    found[cid] = max(found.get(cid, 0), ts / 1000)
                else:
                    found.setdefault(cid, now)
        # 读历史时又断线，下一轮列表可能暂时缺少上次已发现的新会话。
        unfinished = set(self.catchup_queue)
        for cid in self.catchup_queue:
            found.setdefault(cid, now)
        for cid, at in self.positions.items():
            if list_gap:
                found.setdefault(cid, now)
            if self.reconnect_since is not None and at > self.monitor_start:
                found[cid] = max(found.get(cid, 0), at)
        due = []
        for cid, modified in found.items():
            recent = self.reconnect_since is not None and modified >= self.reconnect_since
            changed = modified > self.checkpoints.get(cid, 0)
            if cid in unfinished or (modified > self.monitor_start and (recent or changed)):
                due.append(cid)
        due.sort(key=found.get, reverse=True)
        gap = list_gap or session_gap
        if len(due) > limit:
            gap = gap or f"待补会话 {len(due)} 个超过上限 {limit} 个"
        self.catchup_queue = due[:limit]
        self.catchup_stats = {"total": len(self.catchup_queue), "complete": 0, "gap": gap}
        logging.getLogger("goofish_bridge").info(
            "账号 %s 会话发现：列表 %s 个，合计 %s 个，待补拉 %s 个%s", self.key, listed, len(found),
            len(self.catchup_queue), f"（{gap}）" if gap else "")
        if not self.catchup_queue:
            await self._catchup_finished()

    async def _catchup_finished(self):
        """补拉队列跑完：全部补齐只记账号日志；有缺口才发提示（主进程只写日志，不推飞书）。"""
        stats = self.catchup_stats
        phase = "重连" if self.reconnect_since is not None else "启动"
        missing = stats["total"] - stats["complete"]
        if stats["gap"] or missing:
            reason = "；".join(filter(None, [stats["gap"], f"{missing} 个会话未补全" if missing else ""]))
            await self.emit("notice", f"{phase}补拉完成 {stats['complete']}/{stats['total']} 个会话，"
                                      f"{reason}，请到闲鱼核对。", durable=True)
        else:
            logging.getLogger("goofish_bridge").info("账号 %s %s补拉完成 %s 个会话", self.key, phase, stats["total"])

    async def send(self, task):
        state, server_id, error = "FAILED", "", ""
        attempted = False
        try:
            validate_uid(self.config, self.paths, self.session.unb)
            if task["account_uid"] != self.uid or task["account_key"] != self.key:
                raise ValueError("发送目标账号身份冲突")
            if task["expires_at"] <= time.time():
                state = "EXPIRED"
                return
            if self.client is None or self.client.reader.done():
                raise ConnectionError("发送前监听连接不可用")
            cid, customer = normalize_id(task["cid"]), normalize_id(task["customer_uid"])
            kind = task.get("message_type", "text")
            if customer == self.uid or kind not in {"text", "image", "item"}:
                raise ValueError("发送目标或正文不合法")
            if kind == "text" and (not task["text"].strip() or len(task["text"]) > MAX_REPLY_LENGTH):
                raise ValueError("发送目标或正文不合法")
            if kind == "image" and not (task.get("image_key") or task.get("image_ref")):
                raise MediaError("图片资源标识缺失，请重新选择图片")
            guard.check()
            limiter.check("message.write")
            if kind == "item":
                payload = item_card_payload(json.loads(task["item_card"]))
                echo = LINK_PREFIX + payload["itemCard"]["item"]["title"]
            elif kind == "image":
                async with self.http_lock:
                    uploaded = await asyncio.to_thread(prepare_image, self.config, self.session, task)
                if task["expires_at"] <= time.time():
                    state = "EXPIRED"
                    return
                if self.client is None or self.client.reader.done():
                    raise ConnectionError("图片上传后监听连接不可用，未发送")
                guard.check()
                payload = {"contentType": 2, "image": {"pics": [{"type": 0, **uploaded}]}}
                echo = "[图片]"
            else:
                payload = {"contentType": 1, "text": {"text": task["text"]}}
                echo = task["text"]
            frame = send_frame(task["request_id"], task["client_uuid"], cid, customer, self.uid,
                               payload["contentType"], payload)
            # 发送前登记，回显可能早于确认回包到达。
            self.recent_sends.append((cid, echo, time.monotonic()))
            attempted = True
            ack = await self.client.request(frame)
            code = ack.get("code")
            state = "SERVER_ACCEPTED" if code == 200 else "FAILED" if isinstance(code, int) else "UNKNOWN"
            server_id = str((ack.get("body") or {}).get("messageId") or "")
            if code == 401:
                self.auth_error = AuthRequiredError("IM_401")
            elif code == 403:
                self.manual_pause = True
                await self.emit("state", {"state": "RISK_PAUSED", "error": "发送接口代码 403"})
        except (Exception, asyncio.CancelledError) as exc:
            state = "UNKNOWN" if attempted else "FAILED"
            error = str(exc) if isinstance(exc, MediaError) else type(exc).__name__
            if isinstance(exc, RiskControlError):
                self.manual_pause = True
                await self.emit("state", {"state": "RISK_PAUSED", "error": error})
            elif isinstance(exc, AuthRequiredError):
                self.auth_error = exc
        finally:
            await self.emit("result", {"task_id": task["task_id"], "state": state,
                                      "message_id": server_id, "error": error}, durable=True)

    async def consign(self, task):
        """本人手动发起的“无需物流”发货：直连签名调用 consign.dummy（2026-11-22 本人批准的例外）。

        不自动重试：请求已发出但结果不明记 UNKNOWN，由本人确认后重新提交；平台对已发货订单返回
        ORDER_ALREADY_DELIVERY，重复提交安全。风控立即暂停账号。日志与结果只含错误码和平台提示。"""
        state, error, note = "FAILED", "", ""
        attempted = False
        try:
            validate_uid(self.config, self.paths, self.session.unb)
            if task["account_uid"] != self.uid or task["account_key"] != self.key:
                raise ValueError("发货目标账号身份冲突")
            order_id = task["order_id"]
            if not is_order_id(order_id):
                raise ValueError("订单号不合法")
            guard.check()
            limiter.check("order.consign")
            async with self.http_lock:
                attempted = True
                with guard.watch():
                    await asyncio.to_thread(call, self.session, CONSIGN_API,
                                            {"orderId": order_id, "tradeText": task.get("trade_text", ""), "picList": [],
                                             "newUnconsign": True})
            state = "DONE"
        except (Exception, asyncio.CancelledError) as exc:
            state, error = consign_failure(exc, attempted)
            if state == "DONE":
                error, note = "", "平台显示订单已发货"
            elif state == "RISK":
                self.manual_pause = True
                await self.emit("state", {"state": "RISK_PAUSED", "error": "发货接口触发风控"})
            elif isinstance(exc, AuthRequiredError):
                self.auth_error = exc
        finally:
            logging.getLogger("goofish_bridge").info("账号 %s 无需物流发货结果 %s %s", self.key, state, error)
            await self.emit("consign_result", {"shipment_id": task["id"], "state": state,
                                               "error": error, "note": note}, durable=True)

    async def avatar_loop(self):
        """本店头像与闲鱼昵称：库里没有或已过期（主进程按 Store.own_avatar_due 判定）才查，等首次在线且未暂停时查一次。

        头像只供界面显示，不影响收发：失败（含风控）只记日志、不写账号熔断，下次启动再查；熔断中直接跳过。"""
        log = logging.getLogger("goofish_bridge")
        if not self.own_avatar_due:
            return
        while not self.stop.is_set() and (self.client is None or self.manual_pause):
            await asyncio.sleep(0.5)
        if self.stop.is_set():
            return
        self.own_avatar_due = False
        try:
            guard.check()
            async with self.http_lock:
                raw = await asyncio.to_thread(call, self.session, AVATAR_API, {"self": True})
            # 同一回包带本店闲鱼昵称，界面以此作为账号名称。
            await self.emit("account_avatar", {"url": profile_avatar(raw), "nickname": profile_nickname(raw)})
        except (GoofishError, requests.RequestException, queue.Full) as exc:
            log.warning("账号 %s 查本店头像失败，下次启动再查：%s", self.key, auth_error_summary(exc))

    async def command_loop(self):
        while not self.stop.is_set():
            try:
                command = await asyncio.to_thread(self.commands.get, True, 0.5)
            except queue.Empty:
                continue
            if command["kind"] == "committed":
                future = self.futures.get(command["id"])
                if future and not future.done():
                    future.set_result(True)
            elif command["kind"] == "send":
                if self.sending and not self.sending.done():
                    raise RuntimeError("主进程发送并发违反每账号串行限制")
                self.sending = asyncio.create_task(self.send(command["task"]))
            elif command["kind"] == "consign":
                if self.consigning and not self.consigning.done():
                    raise RuntimeError("主进程发货并发违反每账号串行限制")
                self.consigning = asyncio.create_task(self.consign(command["task"]))

    async def until_stopped(self, coro):
        """运行补拉等长耗时步骤，收到停止信号即取消并正常返回，由外层循环按停止退出。"""
        task = asyncio.create_task(coro)
        try:
            while not task.done():
                if self.stop.is_set():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    return
                await asyncio.wait({task}, timeout=0.25)
            return await task
        finally:
            # 外部取消（如 60 秒上限）时一并取消子任务。
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def pause(self, state, error):
        await self.emit("state", {"state": state, "error": error})
        while not self.stop.is_set():
            await asyncio.sleep(0.5)

    async def wait_or_stop(self, seconds):
        """等待 seconds 秒，期间收到停止信号立即返回真。"""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not self.stop.is_set():
            await asyncio.sleep(min(0.5, max(0, deadline - time.monotonic())))
        return self.stop.is_set()

    async def recover_auth(self, exc, limit=AUTH_RECOVERY_LIMIT):
        """按原窗口续登，AUTH_RECOVERY_WINDOW 内最多 limit 次。"""
        self.last_auth_error = auth_error_summary(exc)
        self.auth_attempts = [stamp for stamp in self.auth_attempts
                              if time.monotonic() - stamp < AUTH_RECOVERY_WINDOW]
        if len(self.auth_attempts) >= limit or self.stop.is_set():
            return False
        await self.emit("state", {"state": "AUTH_REFRESHING", "error": self.last_auth_error})
        # 先让旧连接上的发送落定结果；恢复认证不重新提交原任务。
        if self.sending and not self.sending.done():
            await asyncio.shield(self.sending)
        while len(self.auth_attempts) < limit and not self.stop.is_set():
            if self.auth_attempts:
                deadline = time.monotonic() + AUTH_RECOVERY_DELAY
                while time.monotonic() < deadline and not self.stop.is_set():
                    await asyncio.sleep(min(0.25, max(0, deadline - time.monotonic())))
            if self.stop.is_set():
                return False
            self.auth_attempts.append(time.monotonic())
            try:
                guard.check()
                async with self.http_lock:
                    await asyncio.to_thread(refresh_session, self.config, self.paths, self.session)
                    if self.stop.is_set():
                        return False
                    with guard.watch():
                        await asyncio.to_thread(get_access_token, self.session, force_refresh=True)
                self.session_refresh_at = time.monotonic() + SESSION_REFRESH_SECONDS
                self.auth_error = None
                return True
            except (RiskControlError, ValueError) as error:
                state = "RISK_PAUSED" if isinstance(error, RiskControlError) else "STOPPED"
                await self.pause(state, auth_error_summary(error))
                return False
            except (GoofishError, BitBrowserError, requests.RequestException, OSError) as error:
                # GoofishError 含登录失效与平台临时故障（如网关返回非 JSON），都按一次失败计数后重试。
                self.last_auth_error = auth_error_summary(error)
                logging.getLogger("goofish_bridge").warning(
                    "账号 %s 原窗口认证恢复第 %s 次失败：%s",
                    self.key, len(self.auth_attempts), self.last_auth_error)
        return False

    async def run(self):
        pump = asyncio.create_task(self.command_loop())
        avatars = asyncio.create_task(self.avatar_loop())
        attempt = 0
        try:
            while not self.stop.is_set():
                try:
                    await self.emit("state", {"state": "STARTING" if attempt == 0 else "RECONNECTING"})
                    if self.sending and not self.sending.done():
                        await asyncio.shield(self.sending)
                    async with connection(self.session, None, "runtime", on_decoded=self.decoded) as client:
                        self.client = client
                        await self.emit("state", {"state": "ONLINE"})
                        self.online_since = time.monotonic()
                        attempt = 0
                        await self.until_stopped(self.catchup())
                        while not self.stop.is_set():
                            if self.manual_pause:
                                while not self.stop.is_set():
                                    await asyncio.sleep(0.5)
                                break
                            if self.auth_error is not None:
                                error, self.auth_error = self.auth_error, None
                                raise error
                            if time.monotonic() >= self.session_refresh_at:
                                async with self.http_lock:
                                    with guard.watch():
                                        await asyncio.to_thread(refresh_login, self.session)
                                self.session_refresh_at = time.monotonic() + SESSION_REFRESH_SECONDS
                            if time.monotonic() - client.last_received > 60:
                                raise TimeoutError("60 秒没有收到服务端活动，重新验证连接")
                            if pump.done():
                                await pump
                                raise RuntimeError("账号命令通道已停止")
                            if self.pending_history:
                                cid, expected = self.pending_history.popitem()
                                if cid not in self.catchup_queue:
                                    await self.until_stopped(self.read_history(cid, expected))
                                    continue
                                # 同一会话只查一次。用完整检查点补到断线前，不能让新摘要先推进检查点。
                            elif self.catchup_queue:
                                cid, expected = self.catchup_queue[0], ""
                            else:
                                await client.observe(0.5)
                                continue
                            if await self.until_stopped(self.read_history(cid, expected, recovering=True)):
                                self.catchup_stats["complete"] += 1
                            # 请求返回后再出队，连接中断时留给下一轮重试。
                            self.catchup_queue.remove(cid)
                            if self.catchup_queue:
                                await client.observe(1)
                            elif not self.stop.is_set():
                                await self._catchup_finished()
                except AuthRequiredError as exc:
                    # 上次上线后稳定满 AUTH_RECOVERY_WINDOW 才从头计间隔；恢复后很快又失效（含上线前失效）继续加长。
                    stable = (self.online_since is not None
                              and time.monotonic() - self.online_since >= AUTH_RECOVERY_WINDOW)
                    self.online_since = None
                    if stable:
                        self.auth_round = 0
                    recovered = await self.recover_auth(exc)
                    while not recovered and not self.stop.is_set():
                        # 不再永久停住：间隔逐轮加长按原窗口续登，本人在比特窗口处理好后无需重启即可恢复。
                        await self.emit("state", {"state": "AUTH_REQUIRED", "error": self.last_auth_error})
                        delay = retry_delay(self.auth_round)
                        self.auth_round += 1
                        if await self.wait_or_stop(delay):
                            break
                        self.auth_attempts.clear()
                        recovered = await self.recover_auth(exc, limit=1)
                    if recovered:
                        continue
                    break
                except (RiskControlError, ValueError) as exc:
                    state = "RISK_PAUSED" if isinstance(exc, RiskControlError) else "STOPPED"
                    await self.pause(state, auth_error_summary(exc))
                    break
                except Exception as exc:
                    if pump.done():
                        # 命令通道已退出，重连后也无法再收发；退出进程交主进程按重启策略拉起。
                        error = None if pump.cancelled() else pump.exception()
                        logging.getLogger("goofish_bridge").error("账号 %s 命令通道异常退出：%s", self.key, error)
                        break
                    attempt += 1
                    await self.emit("state", {"state": "RECONNECTING", "error": type(exc).__name__})
                    await asyncio.sleep(min(30, 2 ** min(attempt, 5)) + random.random())
                finally:
                    if self.client is not None:
                        # 连接失败、退避和续登期间保留上次成功连接的边界，不能用重新上线时间代替。
                        silent = time.monotonic() - self.client.last_received
                        self.reconnect_since = time.time() - silent - RECONNECT_OVERLAP_SECONDS
                    self.client = None
        finally:
            if self.sending and not self.sending.done():
                self.sending.cancel()
                await asyncio.gather(self.sending, return_exceptions=True)
            pump.cancel()
            avatars.cancel()
            await asyncio.gather(pump, avatars, return_exceptions=True)
            self.session.http.close()


def worker_main(root, key, commands, events, stop, initial):
    from loguru import logger

    logger.disable("goofish_cli")
    config = Config.load(Path(root))
    # 子进程不继承主进程的日志配置；打包后 stderr 为空设备，必须写自己的日志文件。
    configure_file_log(config.root, f"worker-{key}.log")
    paths = initialize_account(config, key)
    with account_lock(paths):
        worker = build_worker(config, key, commands, events, stop, initial)
        if worker is None:
            return
        # Worker 构造也会初始化账号并重置限流，必须在全部初始化后应用桥接额度。
        os.environ["GOOFISH_WRITE_RPM"] = str(config.raw["bridge"]["write_rpm_per_account"])
        asyncio.run(worker.run())


def build_worker(config, key, commands, events, stop, initial):
    """装载会话；读取比特凭据失败（窗口掉线或比特一时忙）不退出进程，报“需检查登录”后定时按原窗口重试。

    收到停止信号返回 None。"""
    failures = 0
    while True:
        try:
            return Worker(config, key, commands, events, stop, initial)
        except BitBrowserError as exc:
            error = str(exc)
        failures += 1
        logging.getLogger("goofish_bridge").warning("账号 %s 装载凭据第 %s 次失败：%s", key, failures, error)
        events.put({"id": uuid4().hex, "kind": "state", "account": key,
                    "uid": bound_uid(AccountPaths(config.root, key)),
                    "payload": {"state": "AUTH_REQUIRED", "error": error}, "durable": False}, True, 5)
        # 首次失败多为比特一时忙，1 分钟后即重试；之后与认证恢复一样间隔逐轮加长。
        if stop.wait(LOAD_RETRY_SECONDS if failures == 1 else retry_delay(failures - 2)):
            return None
        # 同步交来的详情已过时，重试按原窗口完整读取。
        initial = {**initial, "bitbrowser_detail": None}
