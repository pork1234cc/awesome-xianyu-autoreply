"""协议探针的注册、全帧接收、有界查询和未知发送保护。"""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from goofish_bridge import goofish_adapter as adapter
from goofish_bridge.probe_store import ProbeStore
from goofish_cli.core.errors import AuthRequiredError, RiskControlError


class FakeSocket:
    def __init__(self, frames):
        self.frames = frames
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.frames:
            return json.dumps(self.frames.pop(0), ensure_ascii=False)
        await asyncio.Event().wait()

    async def send(self, raw):
        self.sent.append(json.loads(raw))


@pytest.mark.asyncio
async def test_vulcan_without_registration_ack_is_not_ready(tmp_path):
    store = ProbeStore(tmp_path)
    client = adapter.ProbeConnection(None, store, "test")
    client.ws = FakeSocket([{"lwp": "/s/vulcan"}])
    client.mids = {"reg": "reg"}
    client.reader = asyncio.create_task(client.receive())
    try:
        with pytest.raises(TimeoutError):
            await client.wait_ready(0.03)
    finally:
        client.reader.cancel()
        await asyncio.gather(client.reader, return_exceptions=True)
        store.close()


@pytest.mark.asyncio
async def test_all_pushes_persist_before_ack(monkeypatch, tmp_path):
    store = ProbeStore(tmp_path)
    received = []
    frame = {"lwp": "/s/vulcan", "body": {"syncPushPackage": {"data": [
        {"data": json.dumps({"1": "cid@goofish", "2": 1, "3": f"msg-{i}"})}
        for i in range(3)
    ]}}}
    server = SyncServer()
    server.incoming.put_nowait(frame)
    try:
        async with sync_connection(monkeypatch, server, store=store, on_message=received.append):
            assert len(received) == 3
            assert store.connection.execute("SELECT count(*) FROM probe_events").fetchone()[0] == 5
            assert sum(f.get("code") == 200 for f in server.sent) == 2
    finally:
        store.close()


class RespondingSocket:
    """先下发给定帧；收到 /r/ 请求时下发对应 mid 的回包。"""

    def __init__(self, frames):
        self.incoming = asyncio.Queue()
        for frame in frames:
            self.incoming.put_nowait(frame)
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(await self.incoming.get(), ensure_ascii=False)

    async def send(self, raw):
        frame = json.loads(raw)
        self.sent.append(frame)
        if frame.get("lwp", "").startswith("/r/"):
            self.incoming.put_nowait({"code": 200, "headers": {"mid": frame["headers"]["mid"]}})


@pytest.mark.asyncio
async def test_slow_push_handling_does_not_block_request_responses():
    """一帧推送逐条等主进程确认可能长达近一分钟，期间补拉与发送确认的回包必须照常交付，推送仍入库后才 ACK。"""
    release = asyncio.Event()

    async def slow(item):
        await release.wait()

    push = {"lwp": "/s/para", "headers": {"mid": "push-1"}, "body": {"syncPushPackage": {"data": [
        {"data": json.dumps({"1": "cid@goofish", "2": 1, "3": "msg-1"})}]}}}
    client = adapter.ProbeConnection(None, None, "runtime", on_decoded=slow)
    client.ws = RespondingSocket([push])
    client.mids = {"reg": "reg"}
    client.reader = asyncio.create_task(client.receive())
    try:
        response = await client.request({"lwp": "/r/MessageManager/listUserMessages",
                                          "headers": {"mid": "query-1"}}, timeout=1)
        assert response["code"] == 200
        assert [frame.get("lwp") for frame in client.ws.sent] == ["/r/MessageManager/listUserMessages"], \
            "推送处理完成前不能 ACK"
        release.set()
        for _ in range(100):
            if len(client.ws.sent) == 2:
                break
            await asyncio.sleep(0.01)
        assert client.ws.sent[1]["headers"]["mid"] == "push-1"
    finally:
        release.set()
        client.reader.cancel()
        await asyncio.gather(client.reader, return_exceptions=True)


class SyncServer:
    """模拟注册、服务端同步位置和同步确认，记录查询与确认的顺序。"""

    def __init__(self, ack_code=None):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.reg_mid = None
        self.reg_answered = False
        self.ack_code = ack_code
        self.ack_replies = []
        self.state = {"topic": "sync", "pts": 123456, "highPts": 5, "seq": 7, "timestamp": 234}
        self.state_code = 200
        self.confirmed = asyncio.Event()

    def __aiter__(self):
        return self

    async def __anext__(self):
        frame = await self.incoming.get()
        if (frame.get("headers") or {}).get("mid") == self.reg_mid and "code" in frame:
            self.reg_answered = True
        return json.dumps(frame)

    async def send(self, raw):
        frame = json.loads(raw)
        self.sent.append(frame)
        mid = (frame.get("headers") or {}).get("mid")
        if frame.get("lwp") == "/reg":
            self.reg_mid = mid
            self.incoming.put_nowait({"code": 200, "headers": {"mid": mid}})
            self.incoming.put_nowait({"lwp": "/s/vulcan", "headers": {"mid": "vulcan-1"}})
        elif frame.get("lwp") == "/r/SyncStatus/getState":
            assert self.reg_answered
            assert frame["body"] == [{"topic": "sync"}]
            self.incoming.put_nowait({"code": self.state_code, "headers": {"mid": mid}, "body": self.state})
        elif frame.get("lwp") == "/r/SyncStatus/ackDiff":
            code = self.ack_code or (200 if self.reg_answered else 400)
            self.ack_replies.append(code)
            self.incoming.put_nowait({"code": code, "headers": {"mid": mid}})
            self.confirmed.set()


def sync_connection(monkeypatch, server, store=None, **callbacks):
    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield server

    async def idle(ws):
        await asyncio.Event().wait()

    monkeypatch.setattr(adapter.guard, "check", lambda: None)
    monkeypatch.setattr(adapter, "get_access_token", lambda _: "test-token")
    monkeypatch.setattr(adapter, "_handshake_headers", lambda _: {})
    monkeypatch.setattr(adapter, "heartbeat_loop", idle)
    session = SimpleNamespace(websocket_connect=connect, device_id="device",
                              client=SimpleNamespace(im_user_agent="ua"))
    return adapter.connection(session, store, "runtime", **callbacks)


@pytest.mark.asyncio
async def test_sync_ack_is_sent_after_registration_succeeds(monkeypatch):
    """注册与同步确认同一毫秒发出时服务端拒绝同步确认（400），连接只收到输入状态、收不到消息推送。"""
    server = SyncServer()
    async with sync_connection(monkeypatch, server) as client:
        assert client.reg_ok
    assert server.ack_replies == [200], "同步确认必须在注册成功回包之后发出"
    requests = [f for f in server.sent if f.get("lwp")]
    assert [f["lwp"] for f in requests] == ["/reg", "/r/SyncStatus/getState", "/r/SyncStatus/ackDiff"]
    assert requests[-1]["body"] == [server.state], "不能用本机时间替代服务端位置"


def special_sync_state():
    """真实回包的字段结构，时间和标记使用测试值。"""
    return {"topic": "sync", "channel": "sync", "pipeline": "sync", "tooLong2Tag": "test",
            "pts": -1, "highPts": 0, "seq": 0, "timestamp": 123456}


@pytest.mark.parametrize("online", [False, True])
async def test_server_minus_one_position_is_confirmed_verbatim(monkeypatch, online):
    server = SyncServer()
    if not online:
        server.state = special_sync_state()
    async with sync_connection(monkeypatch, server) as client:
        if online:
            server.confirmed.clear()
            server.state = special_sync_state()
            server.incoming.put_nowait({"lwp": "/s/sync", "headers": {"mid": "refresh"},
                                       "body": {"syncExtraType": {"type": 2}}})
            await asyncio.wait_for(server.confirmed.wait(), 0.5)
            await client.wait_ready(0.5)
        assert client.ready.is_set()
        assert client.recheck.is_set() == online
        assert server.ack_replies == ([200, 200] if online else [200])
        assert sum(f.get("lwp") == "/reg" for f in server.sent) == 1
        assert [f["body"] for f in server.sent if f.get("lwp") == "/r/SyncStatus/ackDiff"][-1] == [
            special_sync_state()]


async def test_server_minus_one_requires_successful_confirmation(monkeypatch):
    server = SyncServer(ack_code=400)
    server.state = special_sync_state()
    with pytest.raises(ConnectionError, match="同步确认被拒"):
        async with sync_connection(monkeypatch, server):
            pytest.fail("特殊位置未经服务端确认不能上线")
    assert server.ack_replies == [400]


@pytest.mark.parametrize("change", [
    {"pts": -2}, {"pts": "-1"}, {"pts": -1.0}, {"topic": None}, {"channel": "other"},
    {"pipeline": ""}, {"tooLong2Tag": None}, {"seq": False}, {"highPts": 1},
    {"timestamp": 0}, {"timestamp": True},
])
async def test_negative_position_requires_complete_sync_state(monkeypatch, change):
    server = SyncServer()
    server.state = special_sync_state() | change
    with pytest.raises(ConnectionError, match="同步位置"):
        async with sync_connection(monkeypatch, server):
            pytest.fail("不能确认不符合服务端特殊位置格式的负数")
    assert not server.ack_replies


@pytest.mark.parametrize(("path", "kind"), [
    ("/s/sync", 1), ("/s/sync_failover", 2), ("/s/para", 1), ("/s/vulcan", 2),
])
async def test_online_sync_instruction_renews_position_without_reconnecting(monkeypatch, path, kind):
    server = SyncServer()
    async with sync_connection(monkeypatch, server) as client:
        assert not client.recheck.is_set()
        server.confirmed.clear()
        server.state = {"topic": "sync", "pts": "0", "highPts": 0, "seq": 0, "extra": {"a": 1}}
        server.incoming.put_nowait({"lwp": path, "headers": {"mid": "refresh"},
                                   "body": {"syncExtraType": {"type": kind}}})
        await asyncio.wait_for(server.confirmed.wait(), 0.5)
        await client.wait_ready(0.5)
        assert client.recheck.is_set()
        assert [f["body"] for f in server.sent if f.get("lwp") == "/r/SyncStatus/ackDiff"][-1] == [server.state]
        assert len(server.ack_replies) == 2
        assert sum(f.get("lwp") == "/reg" for f in server.sent) == 1
        assert any(f.get("code") == 200 and f["headers"]["mid"] == "refresh" for f in server.sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "error"), [
    ("/push/kickout", AuthRequiredError), ("/s/session/remove", ConnectionError),
])
async def test_terminal_push_invalidates_connection_and_pending_request(monkeypatch, path, error):
    server = SyncServer()
    async with sync_connection(monkeypatch, server) as client:
        request = asyncio.create_task(client.request({"lwp": "/r/test", "headers": {"mid": "busy"}}))
        await asyncio.sleep(0)
        server.incoming.put_nowait({"lwp": path, "headers": {"mid": "terminal"}})
        with pytest.raises(error):
            await asyncio.wait_for(request, 0.5)
        with pytest.raises(error):
            await client.observe(0.5)
        assert not client.ready.is_set()
        assert not client.pending


@pytest.mark.asyncio
async def test_heartbeat_requires_matching_response_despite_other_traffic(monkeypatch):
    heartbeat = adapter.heartbeat_loop
    server = SyncServer()
    async with sync_connection(monkeypatch, server) as client:
        async def short_heartbeat(client):
            await heartbeat(client, interval=0.005, timeout=0.045)

        task = asyncio.create_task(short_heartbeat(client))
        try:
            for _ in range(15):
                await asyncio.sleep(0.005)
                server.incoming.put_nowait({"lwp": "/s/para", "headers": {"mid": "typing"}})
                if task.done():
                    break
            with pytest.raises(ConnectionError, match="心跳"):
                await asyncio.wait_for(task, 0.3)
            assert sum(f.get("lwp") == "/!" for f in server.sent) == 1
            assert not client.pending
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_heartbeat_failure_ends_reader_after_previous_success(monkeypatch):
    server = SyncServer()
    client = adapter.ProbeConnection(None, None, "runtime")
    client.mids = {"reg": "register"}
    client.ws = server
    await server.send(json.dumps({"lwp": "/reg", "headers": {"mid": "register"}}))
    heartbeat = adapter.heartbeat_loop
    monkeypatch.setattr(adapter, "heartbeat_loop", lambda c: heartbeat(c, interval=0.01, timeout=0.15))
    send = server.send
    beats = []

    async def respond_once(raw):
        await send(raw)
        frame = json.loads(raw)
        if frame.get("lwp") == "/!":
            beats.append(frame)
            response = {"headers": frame["headers"], "code": 200}
            if len(beats) > 1:
                response["lwp"] = "/s/para"
            server.incoming.put_nowait(response)

    server.send = respond_once
    client.reader = asyncio.create_task(client.receive())
    with pytest.raises(ConnectionError, match="心跳"):
        await asyncio.wait_for(client.reader, 2)
    assert len(beats) == 2
    assert not client.ready.is_set() and not client.pending


@pytest.mark.parametrize("state", [None, {}, [], {"pts": True}, {"pts": -1}, {"pts": "坏值"},
                                    {"topic": "other", "pts": 2}])
async def test_invalid_sync_state_never_confirms_a_guessed_position(monkeypatch, state):
    server = SyncServer()
    server.state = state
    with pytest.raises(ConnectionError, match="同步位置"):
        async with sync_connection(monkeypatch, server):
            pytest.fail("无效位置不能上线")
    assert not server.ack_replies


@pytest.mark.parametrize(("state", "reason"), [
    (None, "回包为空"),
    ([], "回包类型为列表"),
    ({"topic": "不应记录", "pts": 1}, "主题不匹配"),
    ({"不应记录": 1, "seq": 0}, "缺少 pts"),
    ({"pts": -123456789}, "pts 为负数"),
    ({"pts": "不应记录"}, "pts 为非数字字符串"),
])
async def test_sync_failure_logs_only_the_validation_reason(monkeypatch, caplog, state, reason):
    server = SyncServer()
    server.state = state
    with pytest.raises(ConnectionError, match="同步位置") as error:
        async with sync_connection(monkeypatch, server):
            pytest.fail("无效位置不能上线")
    assert reason in caplog.text
    assert reason in str(error.value)
    assert "不应记录" not in caplog.text + str(error.value)
    assert "123456789" not in caplog.text + str(error.value)
    assert not server.ack_replies


async def test_online_sync_query_failure_ends_reader(monkeypatch):
    server = SyncServer()
    async with sync_connection(monkeypatch, server) as client:
        server.state_code = 500
        server.incoming.put_nowait({"lwp": "/s/sync", "headers": {"mid": "refresh"},
                                   "body": {"syncExtraType": {"type": 2}}})
        with pytest.raises(ConnectionError, match="500"):
            await client.observe(0.5)
        assert not client.ready.is_set()
        assert server.ack_replies == [200]


@pytest.mark.parametrize(("code", "error"), [(401, AuthRequiredError), (403, RiskControlError)])
@pytest.mark.parametrize("stage", ["state_code", "ack_code"])
async def test_sync_rejections_keep_auth_and_risk_handling(monkeypatch, code, error, stage):
    server = SyncServer()
    setattr(server, stage, code)
    with pytest.raises(error):
        async with sync_connection(monkeypatch, server):
            pytest.fail("认证或风控拒绝后不能上线")


async def test_sync_instructions_coalesce_while_messages_continue(monkeypatch):
    server = SyncServer()
    waiting, received = asyncio.Event(), asyncio.Event()
    send = server.send
    held = []

    async def hold_query(raw):
        frame = json.loads(raw)
        if frame.get("lwp") == "/r/SyncStatus/getState" and server.ack_replies:
            held.append(raw)
            waiting.set()
        else:
            await send(raw)

    server.send = hold_query
    async with sync_connection(monkeypatch, server, on_decoded=lambda _: received.set()) as client:
        instruction = {"lwp": "/s/sync", "headers": {"mid": "notify"}, "body": {"syncExtraType": {"type": 1}}}
        server.incoming.put_nowait(instruction)
        await asyncio.wait_for(waiting.wait(), 1)
        assert not client.ready.is_set()
        server.incoming.put_nowait(instruction)
        server.incoming.put_nowait({"lwp": "/s/sync", "headers": {"mid": "message"},
                                    "body": {"syncPushPackage": {"data": [{"data": "{}"}]}}})
        await asyncio.wait_for(received.wait(), 1)
        assert len(held) == 1
        await send(held[0])
        await client.wait_ready(1)
        assert len(held) == 1
        assert server.ack_replies == [200, 200]


@pytest.mark.parametrize("repeat", [False, True])
async def test_new_instruction_during_confirmation_has_bounded_retry(monkeypatch, repeat):
    server = SyncServer()
    send = server.send

    async def interrupt_ack(raw):
        frame = json.loads(raw)
        if frame.get("lwp") == "/r/SyncStatus/ackDiff":
            if len(server.ack_replies) >= 2:
                pytest.fail("重复指令不应导致无限循环查询")
            if repeat or not server.ack_replies:
                server.state["pts"] += 1
                server.incoming.put_nowait({"lwp": "/s/sync", "headers": {"mid": "refresh"},
                                           "body": {"syncExtraType": {"type": 2}}})
        await send(raw)

    server.send = interrupt_ack
    if repeat:
        with pytest.raises(ConnectionError, match="连续"):
            async with sync_connection(monkeypatch, server):
                pytest.fail("同步确认期间持续收到重同步指令不能上线")
    else:
        async with sync_connection(monkeypatch, server) as client:
            assert client.ready.is_set()
    assert [f["body"][0]["pts"] for f in server.sent if f.get("lwp") == "/r/SyncStatus/ackDiff"] == [
        123456, 123457]


async def test_six_connections_keep_their_own_positions(monkeypatch):
    async def listen(number):
        server = SyncServer()
        server.state["pts"] = number
        async with sync_connection(monkeypatch, server) as client:
            assert client.ready.is_set()
            positions = [f["body"][0]["pts"] for f in server.sent if f.get("lwp") == "/r/SyncStatus/ackDiff"]
            assert positions == [number]

    await asyncio.gather(*(listen(number) for number in range(6)))


@pytest.mark.asyncio
async def test_rejected_sync_ack_reconnects_instead_of_silently_degrading(monkeypatch):
    """同步确认被拒时连接收不到消息推送，必须按连接故障重连，不能报告就绪。"""
    with pytest.raises(ConnectionError):
        async with asyncio.timeout(2):
            async with sync_connection(monkeypatch, SyncServer(ack_code=400)):
                pass


@pytest.mark.asyncio
async def test_undecodable_push_is_logged_instead_of_silently_dropped(monkeypatch, caplog):
    """同步帧里的数据项一条都解析不出时，此前静默丢弃（对应消息丢失且无从排查）；现在记警告，不含正文。"""
    def fail(data):
        raise ValueError("模拟解密失败")

    monkeypatch.setattr(adapter, "decrypt", fail)
    monkeypatch.setattr("goofish_cli.core.ws.decrypt", fail)
    push = {"lwp": "/s/sync", "headers": {"mid": "sync-1"},
            "body": {"syncPushPackage": {"data": [{"data": "不是JSON也不是base64的正文"}]}}}
    client = adapter.ProbeConnection(None, None, "runtime")
    client.ws = FakeSocket([push])
    client.mids = {"reg": "reg"}
    client.reader = asyncio.create_task(client.receive())
    try:
        for _ in range(100):
            if client.ws.sent:
                break
            await asyncio.sleep(0.01)
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert any("1 个数据项未能解析" in w and "ValueError" in w for w in warnings)
        assert not any("正文" in w and "不是JSON" in w for w in warnings), "警告不能包含正文"
        assert client.ws.sent[0]["headers"]["mid"] == "sync-1"
        assert client.recheck.is_set()
    finally:
        client.reader.cancel()
        await asyncio.gather(client.reader, return_exceptions=True)


@pytest.mark.asyncio
async def test_disk_failure_does_not_ack():
    def fail(*args):
        raise OSError("模拟磁盘写入失败")

    client = adapter.ProbeConnection(None, SimpleNamespace(event=fail), "test")
    client.ws = FakeSocket([{"lwp": "/s/vulcan"}])
    client.mids = {"reg": "reg"}
    with pytest.raises(OSError):
        await client.receive()
    assert not client.ws.sent


@pytest.mark.asyncio
async def test_send_timeout_is_unknown_without_retry(tmp_path, monkeypatch):
    calls = []

    async def request(frame):
        calls.append(frame)
        assert store.connection.execute("SELECT state FROM probe_sends").fetchone()[0] == "DISPATCHING"
        raise TimeoutError

    @asynccontextmanager
    async def fake_connection(*args):
        yield SimpleNamespace(request=request)

    monkeypatch.setattr(adapter, "connection", fake_connection)
    monkeypatch.setattr(adapter.guard, "check", lambda: None)
    monkeypatch.setattr(adapter.limiter, "check", lambda _: None)
    store = ProbeStore(tmp_path)
    try:
        result = await adapter.send_probe(SimpleNamespace(unb="account"), store, "A1", "cid", "buyer", " 原文 ")
        assert result["state"] == "UNKNOWN"
        assert len(calls) == 1
        assert store.connection.execute("SELECT state FROM probe_sends").fetchone()[0] == "UNKNOWN"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_history_repeated_cursor_reports_gap(monkeypatch):
    calls = []

    async def request(frame):
        calls.append(frame)
        assert frame["headers"]["mid"].endswith(" 0"), "请求标识必须保留已验证的上游协议格式"
        return {"code": 200, "body": {"userMessageModels": [], "hasMore": 1, "nextCursor": 9007199254740991}}

    @asynccontextmanager
    async def fake_connection(*args):
        yield SimpleNamespace(request=request)

    monkeypatch.setattr(adapter, "connection", fake_connection)
    result = await adapter.probe_history(None, None, "cid")
    assert not result["complete"]
    assert len(calls) == 1


@pytest.mark.parametrize("value", ["", "wrong@other", "@goofish", " x", None, 123])
def test_untrusted_identifiers_rejected(value):
    with pytest.raises(ValueError):
        adapter.normalize_id(value)


def test_route_matches_marker_and_excludes_self():
    frame = {"1": {"1": {"1": "source-candidate"}, "2": "chat@goofish",
                   "5": "timestamp-candidate", "10": {
                       "senderUserId": "buyer", "reminderContent": "MVP-TEST"}}}
    route = adapter.match_test_route(frame, "MVP-TEST", "account")
    assert route["cid"] == "chat"
    assert route["customer_uid"] == "buyer"
    assert route["candidate_fields_unverified"]["1.1.1"] == "source-candidate"
    assert adapter.match_test_route(frame, "other-marker", "account") is None
    assert adapter.match_test_route(frame, "MVP-TEST", "buyer") is None


def test_history_comparison_requires_complete_identifier():
    value = {"messages": [{"messageId": "123.PNM", "createdAt": 1789794132942}]}
    assert adapter.matching_paths(value, "123.PNM") == ["body.messages[0].messageId"]
    assert adapter.matching_paths(value, "123") == []
    assert adapter.matching_paths(value, "1789794132942") == ["body.messages[0].createdAt"]


@pytest.mark.asyncio
async def test_roundtrip_reuses_the_listening_connection(monkeypatch):
    client = SimpleNamespace()
    incoming = {"event": "message", "cid": "cid", "send_user_id": "buyer"}

    @asynccontextmanager
    async def fake_connection(*args):
        callback = args[3]
        client.reader = asyncio.create_task(asyncio.Event().wait())
        callback(incoming)

        async def observe(seconds):
            callback(incoming)

        client.observe = observe
        try:
            yield client
        finally:
            client.reader.cancel()
            await asyncio.gather(client.reader, return_exceptions=True)

    async def send(*args, client=None):
        assert client is not None, "发送必须复用监听连接，禁止另开连接顶掉监听"
        return {"state": "SERVER_ACCEPTED"}

    monkeypatch.setattr(adapter, "connection", fake_connection)
    monkeypatch.setattr(adapter, "send_probe", send)
    result = await adapter.probe_roundtrip(None, None, "A1", "cid", "buyer", "测试", 0.1)
    assert result["received_after_send"]


@pytest.mark.asyncio
async def test_verified_empty_history_response_is_complete(monkeypatch):
    async def request(frame):
        return {"code": 200, "body": {"nextCursor": 0, "hasMore": 0, "degradeFailover": 0}}

    @asynccontextmanager
    async def fake_connection(*args):
        yield SimpleNamespace(request=request)

    monkeypatch.setattr(adapter, "connection", fake_connection)
    result = await adapter.probe_history(None, None, "chat")
    assert result["complete"]
    assert result["messages"] == 0


@pytest.mark.asyncio
async def test_expired_registration_requires_manual_authentication(tmp_path):
    store = ProbeStore(tmp_path)
    client = adapter.ProbeConnection(None, store, "test")
    client.ws = FakeSocket([{"code": 401, "headers": {"mid": "reg"}}])
    client.mids = {"reg": "reg"}
    try:
        with pytest.raises(AuthRequiredError):
            await client.receive()
    finally:
        store.close()


def test_protocol_frames_are_built_in_one_place():
    """发送与历史查询帧只在 goofish_adapter 构造，账号进程与探针共用。"""
    import base64
    import json

    from goofish_bridge.goofish_adapter import history_frame, send_frame

    frame = send_frame("mid-1", "uuid-1", "chat", "buyer", "seller", 1, {"contentType": 1, "text": {"text": "你好"}})
    assert frame["lwp"] == "/r/MessageSend/sendByReceiverScope" and frame["headers"] == {"mid": "mid-1"}
    message, receivers = frame["body"]
    assert (message["uuid"], message["cid"], message["content"]["custom"]["type"]) == ("uuid-1", "chat@goofish", 1)
    assert json.loads(base64.b64decode(message["content"]["custom"]["data"]))["text"]["text"] == "你好"
    assert receivers == {"actualReceivers": ["buyer@goofish", "seller@goofish"]}
    history = history_frame("mid-2", "chat", 123, 20)
    assert history == {"lwp": "/r/MessageManager/listUserMessages", "headers": {"mid": "mid-2"},
                       "body": ["chat@goofish", False, 123, 20, False]}


def test_conversation_list_frame_and_entries():
    """会话列表分页：只取单聊的 cid 与最后活跃时间（毫秒转秒），末页与结构异常分开识别。"""
    from goofish_bridge.goofish_adapter import conversation_entries, conversation_frame

    assert conversation_frame("mid-3", 9007199254740991, 50) == {
        "lwp": "/r/Conversation/listNewestPagination", "headers": {"mid": "mid-3"}, "body": [9007199254740991, 50]}

    def conv(cid, modified):
        return {"type": 1, "singleChatUserConversation": {
            "modifyTime": modified, "singleChatConversation": {"cid": cid}}}

    body = {"hasMore": 1, "nextCursor": 1, "userConvs": [
        conv("111@goofish", 1_700_000_000_500), {"type": 2, "groupConversation": {}},
        conv("bad@x@goofish", 1_700_000_000_000), conv("222@goofish", None), conv("333@goofish", 1_600_000_000_000)]}
    assert conversation_entries(body) == [("111", 1_700_000_000.5), ("333", 1_600_000_000.0)]
    assert conversation_entries({"hasMore": 0, "nextCursor": 0}) == []
    assert conversation_entries({"hasMore": 1}) is None
