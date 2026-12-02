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

import asyncio
import base64
import json
import time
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

    注册成功回包到达后，调用方再用 `send_ack_diff()` 发送同步确认。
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


async def send_ack_diff(ws: ClientConnection, mid: str) -> None:
    """发送 `/r/SyncStatus/ackDiff`（同步确认），必须在注册成功回包之后。

    与 `/reg` 同一毫秒发出时服务端返回 400，连接只收到输入状态等轻量事件、收不到消息推送
    （mid 改为 Python 生成、不再有 node 启动间隔后实测，2026-11-24）。
    """
    current_ms = int(time.time() * 1000)
    ack_diff = {
        "lwp": "/r/SyncStatus/ackDiff",
        "headers": {"mid": mid},
        "body": [
            {
                "pipeline": "sync",
                "tooLong2Tag": "PNM,1",
                "channel": "sync",
                "topic": "sync",
                "highPts": 0,
                "pts": current_ms * 1000,
                "seq": 0,
                "timestamp": current_ms,
            }
        ],
    }
    await ws.send(json.dumps(ack_diff))


async def heartbeat_loop(ws: ClientConnection, interval: float = 15.0) -> None:
    """LWP /! 空心跳，默认 15s 一次。"""
    while True:
        try:
            await ws.send(json.dumps({"lwp": "/!", "headers": {"mid": generate_mid()}}))
        except Exception as e:  # noqa: BLE001
            logger.debug(f"heartbeat send failed: {e}")
            return
        await asyncio.sleep(interval)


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
        decoded = _decode_one(item.get("data", ""))
        if decoded is not None:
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
    read receipt：         {"1":[msgIds],"2":2,"3":"cid@goofish","4":1,"5":"ts"}

    没识别出来返回 None；调用方再尝试 extract_incoming_text。
    """
    if not isinstance(decoded, dict):
        return None
    one, two, three = decoded.get("1"), decoded.get("2"), decoded.get("3")

    # read receipt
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


