"""飞书引用、白名单和租户校验，不连接真实平台。"""

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from goofish_bridge.feishu_adapter import build_customer_card, parse_operator_event


def event():
    return {"header": {"app_id": "app", "tenant_key": "tenant", "event_type": "im.message.receive_v1"},
            "event": {"sender": {"sender_id": {"open_id": "owner"}, "sender_type": "user", "tenant_key": "tenant"},
                      "message": {"chat_type": "p2p", "message_type": "text", "message_id": "reply",
                                  "chat_id": "chat", "content": '{"text":" 原文 "}',
                                  "create_time": "1900000000000", "parent_id": "original", "root_id": "root"}}}


def test_preserves_text_and_direct_parent_only():
    parsed = parse_operator_event(event(), "app", "owner")
    assert parsed["text"] == " 原文 "
    assert parsed["parent_id"] == "original"
    raw = event()
    raw["event"]["message"].pop("parent_id")
    assert parse_operator_event(raw, "app", "owner")["parent_id"] == ""


@pytest.mark.parametrize("path,value", [
    (("header", "app_id"), "other"),
    (("header", "tenant_key"), "other"),
    (("event", "sender", "sender_type"), "app"),
    (("event", "sender", "sender_id", "open_id"), "stranger"),
    (("event", "message", "chat_type"), "group"),
    (("event", "message", "message_type"), "image"),
    (("event", "message", "content"), "not-json"),
    (("event", "message", "create_time"), None),
])
def test_unauthorized_or_invalid_events_rejected(path, value):
    raw = copy.deepcopy(event())
    node = raw
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    assert parse_operator_event(raw, "app", "owner") is None


def test_binding_restricts_chat():
    binding = {"app_id": "app", "tenant_key": "tenant", "open_id": "owner", "chat_id": "other-chat"}
    assert parse_operator_event(event(), "app", "owner", binding) is None


@pytest.mark.parametrize("key", ["img-test", "", None, 42, " " * 3, "a" * 513])
def test_image_event_resource_validation(key):
    raw = event()
    raw["event"]["message"].update(message_type="image", content=json.dumps({"image_key": key}))
    parsed = parse_operator_event(raw, "app", "owner")
    if key == "img-test":
        assert parsed["message_type"] == "image"
        assert parsed["image_key"] == key
        assert parsed["parent_id"] == "original"
        assert parsed["text"] == "[图片]"
    else:
        assert parsed is None


@pytest.mark.asyncio
async def test_sdk_receiver_is_collected_before_disconnect(monkeypatch):
    import lark_oapi as lark

    from goofish_bridge import feishu_adapter

    class FakeClient:
        def __init__(self, *args, event_handler, **kwargs):
            self.handler = event_handler
            self.reader = None

        async def _connect(self):
            self.reader = asyncio.create_task(asyncio.Event().wait())
            asyncio.get_running_loop().call_soon(
                self.handler._do_without_validation, json.dumps({"schema": "2.0", **event()}).encode(),
            )

        async def _ping_loop(self):
            await asyncio.Event().wait()

        async def _disconnect(self):
            assert self.reader.done(), "正常关闭前必须先取消并回收 SDK 接收任务"

    monkeypatch.setattr(lark.ws, "Client", FakeClient)
    monkeypatch.setattr(feishu_adapter, "credentials", lambda _: ("app", "secret", "owner"))
    monkeypatch.setattr(feishu_adapter, "configure_sdk_direct", lambda: SimpleNamespace(close=lambda: None))
    rows = await feishu_adapter.probe_events(None, SimpleNamespace(event=lambda *args: None), seconds=1)
    assert rows[0]["parent_id"] == "original"


@pytest.mark.asyncio
async def test_listen_reconnects_when_sdk_task_cancelled(monkeypatch):
    # 真机断线时 websockets 取消内部心跳任务；监听不得因 CancelledError 退出，应进入重连。
    import queue
    import threading

    import lark_oapi as lark

    from goofish_bridge.feishu_adapter import FeishuRuntime

    runtime = FeishuRuntime.__new__(FeishuRuntime)
    runtime.app_id, runtime.secret, runtime.open_id, runtime.binding = "app", "secret", "owner", None
    runtime.events, runtime.stop, runtime.online = queue.Queue(), threading.Event(), threading.Event()
    connects = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def _connect(self):
            connects.append(self)
            if len(connects) > 1:
                runtime.stop.set()
                return
            keepalive = asyncio.create_task(asyncio.Event().wait())
            asyncio.get_running_loop().call_later(0.05, keepalive.cancel)

        async def _ping_loop(self):
            await asyncio.Event().wait()

        async def _disconnect(self):
            pass

    monkeypatch.setattr(lark.ws, "Client", FakeClient)
    await asyncio.wait_for(runtime.listen(), timeout=10)
    assert len(connects) == 2
    assert runtime.events.get_nowait() == {"kind": "feishu_error", "error": "ConnectionError"}


def test_owner_candidate_accepts_only_owner_private_message():
    from goofish_bridge.feishu_adapter import owner_candidate

    raw = event()
    assert owner_candidate(raw, "app", "owner") == {
        "app_id": "app", "tenant_key": "tenant", "open_id": "owner", "chat_id": "chat"}
    # 任意消息类型都可以；其他人、其他应用、群聊不算。
    raw["event"]["message"]["message_type"] = "sticker"
    assert owner_candidate(raw, "app", "owner")["chat_id"] == "chat"
    assert owner_candidate(event(), "app", "someone") is None
    assert owner_candidate(event(), "other", "owner") is None
    raw = event()
    raw["event"]["message"]["chat_type"] = "group"
    assert owner_candidate(raw, "app", "owner") is None


def fake_ws_client(events):
    """连接后依次投递事件；接收任务保持运行，直到被调用方取消。"""
    class FakeClient:
        def __init__(self, *args, event_handler, **kwargs):
            self.handler = event_handler

        async def _connect(self):
            asyncio.create_task(asyncio.Event().wait())
            for raw in events:
                asyncio.get_running_loop().call_soon(
                    self.handler._do_without_validation, json.dumps({"schema": "2.0", **raw}).encode())

        async def _ping_loop(self):
            await asyncio.Event().wait()

        async def _disconnect(self):
            pass

    return FakeClient


@pytest.mark.asyncio
async def test_wait_owner_message_returns_owner_reply(monkeypatch):
    import threading

    import lark_oapi as lark

    from goofish_bridge import feishu_adapter

    other = event()
    other["event"]["sender"]["sender_id"]["open_id"] = "someone"
    connected = []
    monkeypatch.setattr(feishu_adapter, "configure_sdk_direct", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(lark.ws, "Client", fake_ws_client([other, event()]))
    found = await feishu_adapter.wait_owner_message("app", "secret", "owner", 5, connected=lambda: connected.append(1))
    assert found["open_id"] == "owner" and found["chat_id"] == "chat" and connected == [1]
    # 未收到本人消息时，取消信号使等待提前结束并返回 None。
    stop = threading.Event()
    asyncio.get_running_loop().call_later(0.1, stop.set)
    monkeypatch.setattr(lark.ws, "Client", fake_ws_client([other]))
    assert await feishu_adapter.wait_owner_message("app", "secret", "owner", 5, stop=stop) is None
    with pytest.raises(TimeoutError):
        await feishu_adapter.wait_owner_message("app", "secret", "owner", 0.2)


def test_send_text_direct_reports_result_without_raising(monkeypatch):
    import requests

    from goofish_bridge import feishu_adapter

    posts = []

    class Http:
        def __init__(self, replies):
            self.replies = replies

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, **kwargs):
            posts.append((url, kwargs))
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return SimpleNamespace(json=lambda: reply)

    def use(*replies):
        posts.clear()
        monkeypatch.setattr(feishu_adapter, "NetworkProfile", lambda: SimpleNamespace(http=lambda: Http(list(replies))))

    use({"code": 0, "tenant_access_token": "t-1"}, {"code": 0})
    assert feishu_adapter.send_text_direct("app", "secret", "open_id", "owner", "你好") is True
    url, kwargs = posts[1]
    assert url.endswith("/im/v1/messages") and kwargs["params"] == {"receive_id_type": "open_id"}
    assert kwargs["headers"]["Authorization"] == "Bearer t-1"
    assert kwargs["json"]["receive_id"] == "owner" and json.loads(kwargs["json"]["content"]) == {"text": "你好"}
    use({"code": 10014})
    assert feishu_adapter.send_text_direct("app", "secret", "open_id", "owner", "你好") is False
    use({"code": 0, "tenant_access_token": "t-1"}, {"code": 230013})
    assert feishu_adapter.send_text_direct("app", "secret", "open_id", "owner", "你好") is False
    use(requests.ConnectionError())
    assert feishu_adapter.send_text_direct("app", "secret", "open_id", "owner", "你好") is False


def test_owner_record_round_trip_and_rejects_broken(tmp_path):
    from goofish_bridge.feishu_adapter import load_owner, owner_path, save_owner

    assert load_owner(tmp_path) is None
    save_owner(tmp_path, "cli_app", "ou_scan")
    assert load_owner(tmp_path) == {"app_id": "cli_app", "open_id": "ou_scan"}
    for broken in ("not-json", "[]", '{"app_id": "cli_app"}', '{"app_id": "", "open_id": "x"}'):
        owner_path(tmp_path).write_text(broken, encoding="utf-8")
        assert load_owner(tmp_path) is None


def test_save_binding_refuses_different_existing(tmp_path):
    from goofish_bridge.feishu_adapter import binding_path, save_binding

    candidate = {"app_id": "app", "tenant_key": "tenant", "open_id": "owner", "chat_id": "chat"}
    save_binding(tmp_path, candidate)
    save_binding(tmp_path, dict(candidate))
    with pytest.raises(ValueError, match="不同飞书绑定"):
        save_binding(tmp_path, {**candidate, "open_id": "other"})
    assert json.loads(binding_path(tmp_path).read_text(encoding="utf-8")) == candidate


def test_success_without_message_id_remains_unknown():
    from goofish_bridge.feishu_adapter import FeishuRuntime

    runtime = FeishuRuntime.__new__(FeishuRuntime)
    runtime.binding = {"chat_id": "chat"}
    response = SimpleNamespace(success=lambda: True, data=None, code=0)
    runtime.api = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        message=SimpleNamespace(create=lambda _: response))))
    state, message_id, _ = runtime.send({"delivery_id": "delivery", "text": "测试"})
    assert state == "UNKNOWN"
    assert message_id is None


def test_customer_card_hides_routing_identifiers_and_contains_reply_input():
    card = build_customer_card({"account_name": "AI编程哥", "customer_name": "客户甲",
                                "entries": [{"speaker": "客户", "text": "请问还有货？"}]})
    content = json.dumps(card, ensure_ascii=False)
    assert "AI编程哥" in content
    assert "请问还有货？" in content
    assert "reply_text" in content
    assert "查看更多" in content
    assert "uid" not in content.lower()
    assert "card_key" not in content


@pytest.mark.parametrize("item,expected", [
    ({"item_title": "蓝牙耳机", "item_price": "9.90"}, "商品：蓝牙耳机 · ¥9.90"),
    ({"item_title": "蓝牙耳机"}, "商品：蓝牙耳机\n"),
    ({"item_price": "9.90"}, "商品：¥9.90"),
    ({}, None),
])
def test_customer_card_shows_item_title_and_price(item, expected):
    content = build_customer_card({"account_name": "账号", "customer_name": "客户", **item,
                                   "entries": [{"speaker": "客户", "text": "在吗"}]})["elements"][0]["text"]["content"]
    if expected:
        assert expected in content
    else:
        assert "商品：" not in content
        assert content.startswith("**账号** · 客户\n\n")


def test_customer_card_default_view_uses_latest_four_entries():
    entries = [{"speaker": "客户", "text": f"消息{i}"} for i in range(1, 7)]
    content = json.dumps(build_customer_card({"entries": entries}), ensure_ascii=False)
    assert "消息1" not in content
    assert "消息2" not in content
    assert all(f"消息{i}" in content for i in range(3, 7))


@pytest.mark.parametrize("outcome,expected", [
    ("success", "SERVER_ACCEPTED"), ("missing_id", "UNKNOWN"),
    ("rejected", "FAILED"), ("timeout", "UNKNOWN"),
])
def test_customer_reminder_uses_quote_api_and_never_patches_card(outcome, expected):
    from goofish_bridge.feishu_adapter import FeishuRuntime

    calls = []

    def reply(request):
        calls.append(request)
        if outcome == "timeout":
            raise TimeoutError("模拟网络结果未知")
        return SimpleNamespace(success=lambda: outcome != "rejected", code=230011,
                               msg="测试拒绝", data=SimpleNamespace(
                                   message_id=None if outcome == "missing_id" else "new-reminder"))

    def unexpected(_):
        pytest.fail("提醒不得更新原卡片或降级为重复建卡")

    runtime = FeishuRuntime.__new__(FeishuRuntime)
    runtime.binding = {"chat_id": "owner-chat"}
    runtime.api = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        message=SimpleNamespace(reply=reply, create=unexpected, patch=unexpected))))
    text = "闲鱼账号：北美草原狼\n客户昵称：张先生\n新消息：还有货吗？"
    state, message_id, _ = runtime.send({"kind": "CUSTOMER_REMINDER", "delivery_id": "stable-uuid",
                                       "target_message_id": "original-card", "text": text})
    assert state == expected
    assert message_id == ("new-reminder" if outcome == "success" else None)
    assert len(calls) == 1
    assert calls[0].message_id == "original-card"
    assert calls[0].request_body.msg_type == "text"
    assert json.loads(calls[0].request_body.content) == {"text": text}
    assert calls[0].request_body.uuid == "stable-uuid"
    assert calls[0].request_body.reply_in_thread is False


def test_customer_image_is_uploaded_and_replied_to_original_card(monkeypatch):
    from goofish_bridge import media
    from goofish_bridge.feishu_adapter import FeishuRuntime

    requests = []

    def upload(request):
        requests.append(("upload", request))
        assert request.request_body.image_type == "message"
        assert request.request_body.image.name == "customer.jpg"
        assert request.request_body.image.read() == b"image-bytes"
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(image_key="image-key"))

    def reply_image(request):
        requests.append(("reply", request))
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="image-message"))

    monkeypatch.setattr(media, "download_customer_image", lambda _: b"image-bytes")
    monkeypatch.setattr(media, "inspect_image", lambda _: ("jpg", "image/jpeg", 12, 20))
    runtime = FeishuRuntime.__new__(FeishuRuntime)
    runtime.binding = {"chat_id": "owner-chat"}
    runtime.api = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        image=SimpleNamespace(create=upload), message=SimpleNamespace(reply=reply_image))))
    state, message_id, error = runtime.send({"kind": "CUSTOMER_IMAGE", "delivery_id": "fixed-id",
                                                  "target_message_id": "original-card",
                                                  "text": "https://img.alicdn.com/test.jpg"})
    assert (state, message_id, error) == ("SERVER_ACCEPTED", "image-message", "")
    assert [kind for kind, _ in requests] == ["upload", "reply"]
    sent = requests[1][1]
    assert sent.message_id == "original-card"
    assert sent.request_body.msg_type == "image"
    assert json.loads(sent.request_body.content) == {"image_key": "image-key"}
    assert sent.request_body.uuid == "fixed-id"


def test_customer_image_missing_resource_scope_is_actionable(monkeypatch):
    from goofish_bridge import media
    from goofish_bridge.feishu_adapter import FeishuRuntime

    monkeypatch.setattr(media, "download_customer_image", lambda _: b"image-bytes")
    monkeypatch.setattr(media, "inspect_image", lambda _: ("jpg", "image/jpeg", 12, 20))
    runtime = FeishuRuntime.__new__(FeishuRuntime)
    runtime.binding = {"chat_id": "owner-chat"}
    runtime.api = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        image=SimpleNamespace(create=lambda _: SimpleNamespace(
            success=lambda: False, code=99991672)))))
    state, message_id, error = runtime.send({"kind": "CUSTOMER_IMAGE", "delivery_id": "fixed-id",
                                                  "target_message_id": "original-card",
                                                  "text": "https://img.alicdn.com/test.jpg"})
    assert state == "FAILED"
    assert message_id is None
    assert "im:resource" in error


def test_unexpected_send_error_is_logged_without_content(caplog):
    """投递中的意外异常记为待确认，同时写日志（只记类型和位置，不记正文），便于区分程序错误。"""
    from goofish_bridge.feishu_adapter import FeishuRuntime

    runtime = FeishuRuntime.__new__(FeishuRuntime)
    runtime.binding = {"chat_id": "chat"}

    def create(_):
        raise KeyError("私密正文")

    runtime.api = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(create=create))))
    with caplog.at_level("ERROR", logger="goofish_bridge"):
        state, _, error = runtime.send({"delivery_id": "delivery", "text": "测试"})
    assert (state, error) == ("UNKNOWN", "KeyError")
    assert "KeyError" in caplog.text and "私密正文" not in caplog.text
