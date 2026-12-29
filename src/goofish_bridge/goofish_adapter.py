"""单账号有限时长协议探针；收包仅由一个协程负责。"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import time
from contextlib import asynccontextmanager, nullcontext, suppress

from goofish_bridge.network import NetworkProfile
from goofish_bridge.probe_store import ProbeStore
from goofish_bridge.reply_rules import MAX_REPLY_LENGTH
from goofish_cli.core import guard, limiter
from goofish_cli.core.errors import AuthRequiredError, RiskControlError
from goofish_cli.core.sign import decrypt, generate_mid, generate_uuid
from goofish_cli.core.token import get_access_token
from goofish_cli.core.ws import (
    WS_URL,
    SyncPositionError,
    _handshake_headers,
    ack_diff_frame,
    build_ack,
    extract_incoming_text,
    extract_meta_event,
    extract_push_messages,
    send_register,
    sync_instruction,
    sync_state_frame,
)

log = logging.getLogger("goofish_bridge")


class ConnectionLimitError(ConnectionError):
    """平台明确移除当前连接，等待本人核对，避免多端反复互踢。"""


async def heartbeat_loop(client, interval=15, timeout=30):
    """只以本次心跳的回包判断链路，输入状态和其他请求不能代替。"""
    await client.registered.wait()
    while True:
        await asyncio.sleep(interval)
        try:
            response = await client.request({"lwp": "/!", "headers": {"mid": generate_mid()}}, timeout)
        except TimeoutError as exc:
            raise ConnectionError("IM 心跳回包超时") from exc
        if response.get("code") == 401:
            raise AuthRequiredError("IM_401")
        if response.get("code") == 403:
            raise RiskControlError("IM 心跳被平台拒绝")
        if response.get("code") != 200:
            raise ConnectionError("IM 心跳回包异常")


def send_frame(mid, client_uuid, cid, customer_uid, seller_uid, custom_type, payload):
    """发送消息帧（sendByReceiverScope）：正文经 base64(JSON) 编码；1 为文字，2 为图片，7 为商品卡片。"""
    data = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
    return {"lwp": "/r/MessageSend/sendByReceiverScope", "headers": {"mid": mid},
            "body": [{"uuid": client_uuid, "cid": f"{cid}@goofish", "conversationType": 1,
                      "content": {"contentType": 101, "custom": {"type": custom_type, "data": data}},
                      "redPointPolicy": 0, "extension": {"extJson": "{}"},
                      "ctx": {"appVersion": "1.0", "platform": "web"}, "mtags": {}, "msgReadStatusSetting": 1},
                     {"actualReceivers": [f"{customer_uid}@goofish", f"{seller_uid}@goofish"]}]}


def history_frame(mid, cid, cursor, page_size):
    """按游标从新到旧拉取会话历史的帧（listUserMessages）。"""
    return {"lwp": "/r/MessageManager/listUserMessages", "headers": {"mid": mid},
            "body": [f"{cid}@goofish", False, cursor, page_size, False]}


def conversation_frame(mid, cursor, page_size):
    """按游标从新到旧分页拉取会话列表的帧（listNewestPagination，网页端左栏同一接口）。

    首页游标传 9007199254740991，翻页传上一页的 nextCursor；2026-11-24 实测 50 条/页可翻完全部会话。"""
    return {"lwp": "/r/Conversation/listNewestPagination", "headers": {"mid": mid}, "body": [cursor, page_size]}


def conversation_entries(body):
    """会话列表页中的单聊会话：[(cid, 最后活跃时间秒)]，按接口顺序；结构未知返回 None。

    末页实测 hasMore=0 且无会话；群聊等非单聊条目没有 singleChatUserConversation，跳过。"""
    convs = body.get("userConvs")
    if convs is None and body.get("hasMore") == 0:
        return []
    if not isinstance(convs, list):
        return None
    entries = []
    for conv in convs:
        single = conv.get("singleChatUserConversation") if isinstance(conv, dict) else None
        if not isinstance(single, dict):
            continue
        chat = single.get("singleChatConversation")
        cid = chat.get("cid") if isinstance(chat, dict) else None
        modified = single.get("modifyTime")
        if not isinstance(cid, str) or not isinstance(modified, (int, float)) or isinstance(modified, bool):
            continue
        try:
            entries.append((normalize_id(cid), modified / 1000))
        except ValueError:
            continue
    return entries


def undecoded_pushes(frame, decoded, limit=3):
    """同步帧里未能解析的数据项：返回（数量, 前几项的失败原因类型），不含正文。

    只在有失败时逐项重试以取得原因，正常帧不额外解密。"""
    body = frame.get("body")
    if not isinstance(body, dict) or "syncPushPackage" not in body:
        return 0, []
    package = body["syncPushPackage"]
    if not isinstance(package, dict):
        return 1, ["同步包结构异常"]
    items = package.get("data", [])
    if not isinstance(items, list):
        return 1, ["同步数据不是列表"]
    failed = len(items) - len(decoded)
    if failed <= 0:
        return 0, []
    errors = []
    for item in items:
        if len(errors) >= limit or not isinstance(item, dict):
            continue
        data = item.get("data")
        if isinstance(data, dict):
            continue
        if not isinstance(data, str):
            errors.append("数据项不是字符串")
            continue
        with suppress(ValueError):
            json.loads(data)
            continue
        with suppress(ValueError, TypeError):
            json.loads(base64.b64decode(data))
            continue
        try:
            json.loads(decrypt(data))
        except Exception as exc:  # noqa: BLE001  只取类型，不记正文
            errors.append(type(exc).__name__)
    return failed, errors


def normalize_id(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("会话和客户 ID 必须是非空字符串")
    result = value.removesuffix("@goofish")
    if not result or "@" in result or result.strip() != result:
        raise ValueError("ID 含不支持的后缀或空白")
    return result


class ProbeConnection:
    def __init__(self, session, store: ProbeStore, channel: str, on_message=None, on_decoded=None, recheck=None):
        self.session = session
        self.store = store
        self.channel = channel
        self.on_message = on_message
        self.on_decoded = on_decoded
        self.pending: dict[str, asyncio.Future] = {}
        self.ready = asyncio.Event()
        self.registered = asyncio.Event()
        self._sync_requested = asyncio.Event()
        self.recheck = recheck if recheck is not None else asyncio.Event()
        self.reg_ok = False
        self.sync_ok = False
        self.vulcan_seen = False
        self.frames = 0
        self.messages = 0
        self.notifications = 0
        self.last_received = time.monotonic()

    async def receive(self):
        """读帧与处理推送分开：处理推送要逐条等主进程确认（一帧可达 50 条、近一分钟），
        不能挡住心跳、补拉和发送确认的回包，否则会被误判为连接无响应而反复重连。"""
        frames = asyncio.Queue()
        reading = asyncio.create_task(self._read_frames(frames))
        handling = asyncio.create_task(self._handle_frames(frames))
        syncing = asyncio.create_task(self._sync_loop())
        heartbeat = asyncio.create_task(heartbeat_loop(self))
        tasks = (reading, handling, syncing, heartbeat)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if syncing in done:
                syncing.result()
            if reading in done:
                reading.result()
                # 连接正常关闭：已收到的推送处理完再结束。
                frames.put_nowait(None)
            if heartbeat in done:
                heartbeat.result()
                raise ConnectionError("IM 心跳提前停止")
            await handling
        finally:
            self.ready.clear()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _sync_request(self, frame, action):
        try:
            response = await self.request(frame)
        except TimeoutError as exc:
            log.warning("IM %s超时，重新连接", action)
            raise TimeoutError(f"IM {action}超时") from exc
        code = response.get("code")
        if code == 200:
            return response.get("body")
        safe_code = code if type(code) is int else "未知"
        log.warning("IM %s被拒，代码 %s", action, safe_code)
        if code == 401:
            raise AuthRequiredError("IM_401")
        if code == 403:
            raise RiskControlError(f"IM {action}被平台拒绝，需要人工核对")
        raise ConnectionError(f"IM {action}被拒（代码 {safe_code}），重新连接")

    async def _sync_loop(self):
        """单连接串行查询和确认位置。不能在读帧任务中等自己的回包，也不等业务入库。"""
        await self.registered.wait()
        initial = True
        while True:
            # 确认阶段再收到指令时允许重新查询一次，持续循环则走外层重连退避。
            for _ in range(2):
                state = await self._sync_request(sync_state_frame(generate_mid()), "查询同步位置")
                try:
                    confirmation = ack_diff_frame(generate_mid(), state)
                except SyncPositionError as exc:
                    log.warning("%s，重新连接", exc)
                    raise
                # 查询期间的重复指令合并。
                self._sync_requested.clear()
                await self._sync_request(confirmation, "同步确认")
                if not self._sync_requested.is_set():
                    break
            else:
                log.warning("IM 连续要求重新同步，停止本轮查询")
                raise ConnectionError("IM 连续要求重新同步，重新连接")
            self.sync_ok = True
            if not initial:
                self.recheck.set()
            initial = False
            if self.vulcan_seen:
                self.ready.set()
            log.info("IM 服务端同步位置已确认")
            await self._sync_requested.wait()

    async def _read_frames(self, frames):
        """只做轻量工作：更新活动时间、核对注册、交付请求回包，其余交给处理任务。"""
        failure = ConnectionError("接收连接已关闭")
        try:
            async for raw in self.ws:
                try:
                    frame = json.loads(raw)
                except ValueError as exc:
                    raise ConnectionError("服务端帧不是合法 JSON，重新连接") from exc
                self.last_received = time.monotonic()
                # 畸形帧按连接故障重连；ValueError 在账号进程中表示身份冲突，会永久停止账号。
                if not isinstance(frame, dict):
                    raise ConnectionError("服务端帧不是对象，重新连接")
                if frame.get("lwp") == "/push/kickout":
                    log.warning("IM 收到 /push/kickout，连接认证失效")
                    raise AuthRequiredError("IM_KICKOUT")
                if frame.get("lwp") == "/s/session/remove":
                    log.warning("IM 收到 /s/session/remove，连接数受限")
                    raise ConnectionLimitError("闲鱼连接数受限，请核对同一账号的其他连接后手动重新连接")
                decoded = extract_push_messages(frame)
                if decoded or str(frame.get("lwp", "")).startswith("/s/"):
                    # 只记服务端推送帧（心跳回包等不记），用于排查连接在线却收不到推送。
                    log.info("收到推送帧 %s 代码 %s，数据项 %s 个", frame.get("lwp", ""), frame.get("code", ""),
                             len(decoded))
                failed, errors = undecoded_pushes(frame, decoded)
                if failed:
                    self.recheck.set()
                    log.warning("推送帧 %s 有 %s 个数据项未能解析（%s），已请求核对会话",
                                frame.get("lwp", ""), failed, "、".join(errors) or "原因未知")
                self.frames += 1
                mid = (frame.get("headers") or {}).get("mid")
                if not self.reg_ok and mid == self.mids["reg"]:
                    if frame.get("code") == 401:
                        raise AuthRequiredError("IM 认证失效，需要人工重新登录")
                    if frame.get("code") == 403:
                        raise RiskControlError("IM 注册被平台拒绝，需要人工核对")
                    if frame.get("code") != 200:
                        raise RuntimeError("IM 注册被拒绝，请人工检查账号状态")
                    self.reg_ok = True
                    self.registered.set()
                instruction = sync_instruction(frame)
                if instruction is not None:
                    log.info("收到 IM 重新同步指令，类型 %s", instruction)
                    self.sync_ok = False
                    self.ready.clear()
                    self._sync_requested.set()
                if frame.get("lwp") == "/s/vulcan":
                    self.vulcan_seen = True
                if self.reg_ok and self.sync_ok and self.vulcan_seen:
                    self.ready.set()
                future = self.pending.get(mid)
                if future is not None and not future.done() and "code" in frame and not str(frame.get("lwp", "")).startswith("/s/"):
                    future.set_result(frame)
                frames.put_nowait((frame, decoded))
        except (AuthRequiredError, ConnectionLimitError, RiskControlError) as exc:
            # 同时在补查或发送时，也要把真正的退出原因交给账号进程。
            failure = exc
            raise
        finally:
            self.ready.clear()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(failure)

    async def _handle_frames(self, frames):
        """按到达顺序处理推送；必须持久化成功才能 ACK。"""
        while (queued := await frames.get()) is not None:
            frame, decoded = queued
            # 脱敏结构只用于阶段 0 诊断。
            if self.store is not None:
                self.store.event(self.channel, {"frame": frame, "decoded": decoded})
            for item in decoded:
                if not isinstance(item, dict):
                    continue
                if self.on_decoded:
                    result = self.on_decoded(item)
                    if inspect.isawaitable(result):
                        await result
                event = extract_meta_event(item) or extract_incoming_text(item)
                if event:
                    self.messages += event["event"] == "message"
                    self.notifications += event["event"] == "new_msg"
                    if self.on_message:
                        self.on_message(event)
            if frame.get("lwp"):
                await self.ws.send(json.dumps(build_ack(frame), ensure_ascii=False))

    async def wait_registered(self, timeout=20):
        await self._wait(self.registered, timeout, "没有收到注册成功回包")

    async def wait_ready(self, timeout=20):
        await self._wait(self.ready, timeout, "没有同时收到注册成功、同步确认回包和会话就绪事件")

    async def _wait(self, event, timeout, message):
        waiter = asyncio.create_task(event.wait())
        try:
            done, _ = await asyncio.wait({waiter, self.reader}, timeout=timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if self.reader in done:
                await self.reader
                raise ConnectionError("连接在注册完成前关闭")
            if waiter not in done:
                raise TimeoutError(message)
        finally:
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter

    async def observe(self, seconds: float):
        done, _ = await asyncio.wait({self.reader}, timeout=seconds)
        if done:
            await self.reader
            raise ConnectionError("监听提前关闭")

    async def request(self, frame: dict, timeout=15):
        if self.reader.done():
            await self.reader
            raise ConnectionError("接收连接已关闭，不能发起新请求")
        mid = frame["headers"]["mid"]
        future = asyncio.get_running_loop().create_future()
        self.pending[mid] = future
        try:
            await self.ws.send(json.dumps(frame, ensure_ascii=False))
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(mid, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()


@asynccontextmanager
async def connection(session, store: ProbeStore, channel: str, on_message=None, on_decoded=None, recheck=None):
    guard.check()
    with guard.watch():
        token = await asyncio.to_thread(get_access_token, session)
    connector = session.websocket_connect or NetworkProfile().websocket
    async with connector(
        WS_URL, additional_headers=_handshake_headers(session),
        ping_interval=None, max_size=4 * 1024 * 1024, open_timeout=15,
    ) as ws:
        client = ProbeConnection(session, store, channel, on_message, on_decoded, recheck)
        client.ws = ws
        client.mids = {"reg": await send_register(ws, session, token)}
        client.reader = asyncio.create_task(client.receive())
        try:
            await client.wait_registered()
            await client.wait_ready()
            yield client
        finally:
            client.reader.cancel()
            await asyncio.gather(client.reader, return_exceptions=True)


async def probe_watch(session, store, seconds=60):
    async with connection(session, store, "goofish-listen") as client:
        print("闲鱼注册已获服务端接受，监听验证已开始。请使用自有测试客户发送消息。", flush=True)
        await client.observe(seconds)
        return {"frames": client.frames, "messages": client.messages,
                "new_msg_notifications": client.notifications,
                "source_identity_verified": False}


def match_test_route(decoded, marker, account_uid):
    """精确匹配用户从测试客户发来的随机标记，不根据最近客户猜目标。"""
    event = extract_incoming_text(decoded)
    if (not event or event.get("send_message") != marker or not event.get("cid")
            or not event.get("send_user_id")):
        return None
    customer = normalize_id(event["send_user_id"])
    if customer == account_uid:
        return None
    # 数字字段仅记录为待核对候选；在历史交叉验证前不能用于正式消息身份。
    one = decoded.get("1")
    fields = {}
    if isinstance(one, dict):
        for key in ("1", "3", "5", "7"):
            value = one.get(key)
            if key == "1" and isinstance(value, dict):
                value = value.get("1")
            if isinstance(value, (str, int)):
                fields[f"1.{key}" + (".1" if key == "1" else "")] = value
    return {"account_uid": account_uid, "cid": normalize_id(event["cid"]),
            "customer_uid": customer, "candidate_fields_unverified": fields}


async def capture_test_route(session, store, marker, seconds=120):
    if not marker or len(marker) > 100:
        raise ValueError("测试标记必须为 1～100 字符")
    routes = []
    found = asyncio.Event()

    def decoded(item):
        route = match_test_route(item, marker, session.unb)
        if route:
            routes.append(route)
            found.set()

    async with connection(session, store, "goofish-test-route", on_decoded=decoded) as client:
        print(f"请从自有测试客户向当前闲鱼账号发送完整标记：{marker}", flush=True)
        waiter = asyncio.create_task(found.wait())
        try:
            done, _ = await asyncio.wait({waiter, client.reader}, timeout=seconds,
                                         return_when=asyncio.FIRST_COMPLETED)
            if client.reader in done:
                await client.reader
                raise ConnectionError("测试客户识别时监听中断")
            if waiter not in done:
                raise TimeoutError("未收到精确匹配的测试标记")
            unique = {(r["cid"], r["customer_uid"]) for r in routes}
            if len(unique) != 1:
                raise ValueError("同一标记对应多个会话，拒绝选择测试目标")
            return routes[0]
        finally:
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter


def matching_paths(value, expected: str, prefix="body"):
    """在真实历史中按完整值寻找字段路径，供人工核对协议身份。"""
    if not expected:
        return []
    if isinstance(value, dict):
        return [p for key, item in value.items()
                for p in matching_paths(item, expected, f"{prefix}.{key}")]
    if isinstance(value, list):
        return [p for index, item in enumerate(value)
                for p in matching_paths(item, expected, f"{prefix}[{index}]")]
    return [prefix] if isinstance(value, (str, int)) and str(value) == expected else []


def history_models(body):
    """空会话实测省略列表；只有明确无更多且未降级时才能视为空结果。"""
    models = body.get("userMessageModels")
    if "userMessageModels" not in body and body.get("hasMore") == 0 and body.get("degradeFailover") == 0:
        return []
    return models


async def probe_history(session, store, cid, max_pages=5, page_size=20, timeout=60,
                        compare_message_id="", compare_source_time=""):
    cid = normalize_id(cid)
    if not 1 <= max_pages <= 5 or not 1 <= page_size <= 20 or not 1 <= timeout <= 60:
        raise ValueError("历史探针上限：5 页、每页 20 条、总计 60 秒")
    count = 0
    complete = False
    pages = 0
    reason = "达到页数上限"
    matches = {"message_id_paths": [], "source_time_paths": []}
    try:
        async with asyncio.timeout(timeout), connection(session, store, "goofish-history") as client:
            cursor = 9007199254740991
            seen = {cursor}
            for _page in range(max_pages):
                pages += 1
                ack = await client.request(history_frame(generate_mid(), cid, cursor, page_size))
                if ack.get("code") != 200:
                    reason = "服务端未接受历史查询"
                    break
                body = ack.get("body") or {}
                models = history_models(body)
                if not isinstance(models, list):
                    reason = "历史正文结构不符合预期"
                    break
                count += len(models)
                matches["message_id_paths"].extend(matching_paths(body, compare_message_id))
                matches["source_time_paths"].extend(matching_paths(body, compare_source_time))
                if body.get("hasMore") in (0, False):
                    complete, reason = True, "服务端报告当前会话无更多历史"
                    break
                next_cursor = body.get("nextCursor")
                if (body.get("hasMore") != 1 or not isinstance(next_cursor, (str, int))
                        or next_cursor in seen):
                    reason = "历史游标缺失、重复或分页状态未知"
                    break
                cursor = next_cursor
                seen.add(cursor)
                await asyncio.sleep(1)
    except TimeoutError:
        reason = "达到总时间上限"
    return {"pages": pages, "messages": count, "complete": complete, "reason": reason, **matches}


async def send_probe(session, store, key, cid, customer_uid, text, *, client=None):
    cid, customer_uid = normalize_id(cid), normalize_id(customer_uid)
    if not text.strip() or len(text) > MAX_REPLY_LENGTH:
        raise ValueError(f"测试正文必须为 1～{MAX_REPLY_LENGTH} 字符，保留原文，不自动截断")
    if customer_uid == session.unb:
        raise ValueError("测试客户不能是当前账号自身")
    if client is not None and client.session is not session:
        raise ValueError("发送连接与当前账号会话不一致")
    # 每个测试发送连接仍遵守每账号 1 次/分钟。
    guard.check()
    limiter.check("message.write")
    context = nullcontext(client) if client is not None else connection(session, store, "goofish-send")
    async with context as client:
        mid, client_uuid = generate_mid(), generate_uuid()
        frame = send_frame(mid, client_uuid, cid, customer_uid, session.unb, 1,
                           {"contentType": 1, "text": {"text": text}})
        task = store.prepare_send(key, session.unb, cid, customer_uid, mid, client_uuid)
        try:
            ack = await client.request(frame)
        except (Exception, asyncio.CancelledError) as exc:
            store.finish_send(task, "UNKNOWN", error_type=type(exc).__name__)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return {"task": task, "state": "UNKNOWN", "retry": False}
        code = ack.get("code")
        state = "SERVER_ACCEPTED" if code == 200 else "FAILED" if isinstance(code, int) else "UNKNOWN"
        message_id = str((ack.get("body") or {}).get("messageId") or "")
        store.finish_send(task, state, message_id)
        return {"task": task, "state": state, "retry": False}


async def probe_roundtrip(session, store, key, cid, customer_uid, text, seconds=60):
    """先看到指定已有会话的客户消息才发送；发送后继续监听验证连接共存。"""
    cid, customer_uid = normalize_id(cid), normalize_id(customer_uid)
    seen = asyncio.Event()
    count = 0

    def on_message(event):
        nonlocal count
        if (event.get("event") == "message" and event.get("cid")
                and event.get("send_user_id")
                and normalize_id(event["cid"]) == cid
                and normalize_id(event["send_user_id"]) == customer_uid):
            count += 1
            seen.set()

    async with connection(session, store, "goofish-roundtrip-listen", on_message) as listener:
        print("已开始监听；请让指定自有测试客户在原会话发送一条消息。", flush=True)
        waiter = asyncio.create_task(seen.wait())
        try:
            done, _ = await asyncio.wait({waiter, listener.reader}, timeout=seconds,
                                         return_when=asyncio.FIRST_COMPLETED)
            if listener.reader in done:
                await listener.reader
                raise ConnectionError("测试监听连接已关闭")
            if waiter not in done:
                raise TimeoutError("未观察到指定客户和会话的消息，没有执行测试发送")
        finally:
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter
        result = await send_probe(session, store, key, cid, customer_uid, text, client=listener)
        before = count
        print(f"发送状态：{result['state']}。请让测试客户再发一条消息，以验证接收仍正常。", flush=True)
        await listener.observe(seconds)
        result["received_after_send"] = count > before
        return result
