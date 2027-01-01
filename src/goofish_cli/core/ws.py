"""闲鱼 IM WebSocket 运行时。

协议：LWP（Long-polling WebSocket Protocol，钉钉体系）——JSON 而非 Protobuf。
端点：wss://wss-goofish.dingtalk.com/

职责（连接与收发由 goofish_bridge.goofish_adapter 负责）：
- 握手头与 /reg 注册（accessToken 鉴权）
- 心跳 /!（15s）
- 下行 ack（code=200 回包，透传 mid/sid/app-key/ua/dt）
- 收包解密回退（syncPushPackage.data[].data → json / base64 / decrypt）与消息事件提取
"""
from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable
from typing import Any

from loguru import logger
from websockets.asyncio.client import ClientConnection

from goofish_cli.core.session import Session
from goofish_cli.core.sign import decrypt, generate_mid
from goofish_cli.core.token import IM_APP_KEY

WS_URL = "wss://wss-goofish.dingtalk.com/"


def _cookie_header(session: Session) -> str:
    return "; ".join(f"{k}={v}" for k, v in session.http.cookies.get_dict().items())


def _handshake_headers(session: Session) -> dict[str, str]:
    return {
        "Cookie": _cookie_header(session),
        "Host": "wss-goofish.dingtalk.com",
        "Connection": "Upgrade",
        "Pragma": "no-cache",
        "Cache-Control": "no-cache",
        "User-Agent": session.client.user_agent,
        "Origin": "https://www.goofish.com",
        "Accept-Encoding": "gzip, deflate, br, zstd",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }


async def send_register(ws: ClientConnection, session: Session, token: str) -> str:
    """发送 `/reg`，返回 mid 供调用方校验回包；回包由外层接收循环消化。

    注册成功回包到达后，调用方再查询并确认服务端同步位置。
    """
    reg_mid = generate_mid()
    reg = {
        "lwp": "/reg",
        "headers": {
            "cache-header": "app-key token ua wv",
            "app-key": IM_APP_KEY,
            "token": token,
            "ua": session.client.im_user_agent,
            "dt": "j",
            "wv": "im:3,au:3,sy:6",
            "sync": "0,0;0;0;",
            "did": session.device_id,
            "mid": reg_mid,
        },
    }
    await ws.send(json.dumps(reg))
    return reg_mid


def sync_state_frame(mid: str) -> dict[str, Any]:
    """向当前 IM 连接查询同步位置，禁止用本机时钟推算。"""
    return {"lwp": "/r/SyncStatus/getState", "headers": {"mid": mid}, "body": [{"topic": "sync"}]}


class SyncPositionError(ConnectionError):
    """只传递本地校验原因，不带服务端字段原文。"""

    def __init__(self, reason: str):
        super().__init__(f"IM 同步位置无效（{reason}）")


def _is_minus_one_state(state: dict[str, Any]) -> bool:
    """部分账号的 getState 成功回包携带整数 -1，只接受实测的完整同步结构。"""
    tag = state.get("tooLong2Tag")
    timestamp = state.get("timestamp")
    return (
        state["pts"] == -1
        and all(state.get(key) == "sync" for key in ("topic", "channel", "pipeline"))
        and all(type(state.get(key)) is int and state[key] == 0 for key in ("highPts", "seq"))
        and type(timestamp) is int and timestamp > 0
        and isinstance(tag, str) and bool(tag.strip())
    )


def ack_diff_frame(mid: str, state: Any) -> dict[str, Any]:
    """保留 getState 返回的位置、序号和扩展字段，不能自行重置。"""
    if state is None:
        raise SyncPositionError("回包为空")
    if not isinstance(state, dict):
        raise SyncPositionError("回包类型为列表" if isinstance(state, list) else "回包不是对象")
    if state.get("topic", "sync") != "sync":
        raise SyncPositionError("主题不匹配")
    if "pts" not in state:
        raise SyncPositionError("缺少 pts")
    pts = state["pts"]
    if type(pts) is int:
        if pts < 0 and not _is_minus_one_state(state):
            raise SyncPositionError("pts 为负数且不符合特殊位置格式")
    elif isinstance(pts, str):
        if not (pts.isascii() and pts.isdecimal()):
            raise SyncPositionError("pts 为非数字字符串")
    else:
        raise SyncPositionError("pts 类型异常")
    return {"lwp": "/r/SyncStatus/ackDiff", "headers": {"mid": mid}, "body": [state]}


def sync_instruction(frame: dict[str, Any]) -> int | None:
    """官方网页对同步推送里的类型 1、2 重新查询位置，空数据包本身不是指令。"""
    if frame.get("lwp") not in ("/s/sync", "/s/sync_failover", "/s/para", "/s/vulcan"):
        return None
    body = frame.get("body")
    extra = body.get("syncExtraType") if isinstance(body, dict) else None
    kind = extra.get("type") if isinstance(extra, dict) else None
    return kind if type(kind) is int and kind in (1, 2) else None


def build_ack(msg: dict[str, Any]) -> dict[str, Any]:
    """对下行包回 code=200 ack，透传关键 header。"""
    h = msg.get("headers") or {}
    ack: dict[str, Any] = {
        "code": 200,
        "headers": {
            "mid": h.get("mid") or generate_mid(),
            "sid": h.get("sid", ""),
        },
    }
    for k in ("app-key", "ua", "dt"):
        if k in h:
            ack["headers"][k] = h[k]
    return ack


def _decode_one(raw: str) -> dict[str, Any] | None:
    """三种解码尝试：明文 JSON → base64(JSON) → decrypt。"""
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(base64.b64decode(raw))
    except Exception:  # noqa: BLE001
        pass
    try:
        return json.loads(decrypt(raw))
    except Exception as e:  # noqa: BLE001
        logger.debug(f"decrypt push failed: {e}")
        return None


def extract_push_messages(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """解析 /s/vulcan 推送包。**一帧可能包含多条 push**（实测 32 条/帧很常见）。

    三种编码尝试：明文 JSON / base64(JSON) / decrypt。任一成功即收录。
    """
    try:
        data_list = msg["body"]["syncPushPackage"]["data"]
    except (KeyError, TypeError):
        return []
    if not isinstance(data_list, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data_list:
        if not isinstance(item, dict):
            continue
        data = item.get("data")
        decoded = data if isinstance(data, dict) else _decode_one(data)
        if isinstance(decoded, dict):
            # 保留外层事件类型，区分阅读者本人同步（40102）与发送者收到的回执（40103）。
            if "objectType" in item:
                decoded = {**decoded, "objectType": item["objectType"]}
            out.append(decoded)
    return out


def extract_incoming_text(decoded: dict[str, Any]) -> dict[str, Any] | None:
    """从解码后的推送包里提取一条消息事件。

    两种格式兼容：
    - 新 web 端（base64(JSON)）：顶层有 operation.content.contentType + sessionId
    - 老协议（decrypt 返回）：message["1"]["10"] 挂 reminder*/sender*/cid
    """
    # —— 新格式 ——
    op = decoded.get("operation") if isinstance(decoded, dict) else None
    if isinstance(op, dict):
        content = op.get("content") or {}
        content_type = content.get("contentType")
        sess = op.get("sessionInfo") or {}
        sender = op.get("senderInfo") or {}
        reminder = content.get("reminder") or {}
        cid = str(decoded.get("sessionId") or sess.get("sessionId") or "")
        # contentType=1 文本；2 图片；8 会话激活；101 是 custom
        text = ""
        if content_type == 1:
            text = (content.get("text") or {}).get("text", "") or reminder.get("reminderContent", "")
        elif content_type == 101:
            # custom 包装：data 是 base64(payload)
            custom = content.get("custom") or {}
            data_b64 = custom.get("data", "")
            if data_b64:
                try:
                    payload = json.loads(base64.b64decode(data_b64))
                    text = (payload.get("text") or {}).get("text", "")
                except Exception:  # noqa: BLE001
                    text = ""
            text = text or reminder.get("reminderContent", "")
        else:
            text = reminder.get("reminderContent", "")

        return {
            "event": "message",
            "cid": cid,
            "content_type": content_type,
            "send_user_id": str(sender.get("senderUserId", "") or reminder.get("senderUserId", "")),
            "send_user_name": reminder.get("reminderTitle", ""),
            "send_message": text,
        }

    # —— 老格式（decrypt 后嵌套带正文）——
    one = decoded.get("1") if isinstance(decoded, dict) else None
    if isinstance(one, dict):
        node = one.get("10")
        if isinstance(node, dict):
            cid_full = one.get("2", "")
            cid = cid_full.split("@")[0] if isinstance(cid_full, str) else ""
            return {
                "event": "message",
                "cid": cid,
                "send_user_id": node.get("senderUserId", ""),
                "send_user_name": node.get("reminderTitle", ""),
                "send_message": node.get("reminderContent", ""),
            }

    return None


def extract_meta_event(decoded: dict[str, Any]) -> dict[str, Any] | None:
    """识别 /s/sync 平结构里的元事件：new_msg 通知 / read receipt。

    new_msg 通知（无正文）：{"1":"cid@goofish","2":1,"3":"msgId","4":"ts"}
    阅读者自己的已读同步：{"1":[msgIds],"2":2,"3":"cid@goofish","4":1,"5":"ts"}

    没识别出来返回 None；调用方再尝试 extract_incoming_text。
    """
    if not isinstance(decoded, dict):
        return None
    one, two, three = decoded.get("1"), decoded.get("2"), decoded.get("3")

    # 兼容原有诊断事件，字段 4 是会话类型，不能用于判断对方是否已读。
    if isinstance(one, list) and two == 2 and isinstance(three, str) and three.endswith("@goofish"):
        return {
            "event": "read",
            "cid": three.split("@")[0],
            "msg_ids": [str(x) for x in one],
            "status": decoded.get("4"),
            "ts": str(decoded.get("5", "")),
        }

    # new_msg 轻量通知（cid 在 "1"，msgId 在 "3"）
    if isinstance(one, str) and one.endswith("@goofish") and two == 1 and isinstance(three, str):
        return {
            "event": "new_msg",
            "cid": one.split("@")[0],
            "msg_id": three,
            "ts": str(decoded.get("4", "")),
        }

    return None


MessageHandler = Callable[[dict[str, Any], ClientConnection], Awaitable[None]]


