"""认证恢复沿用原账号和原连接队列，不访问真实平台。"""

import asyncio
import queue
import threading
import time
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from goofish_bridge import account_worker
from goofish_bridge.store import Store
from goofish_bridge.supervisor import handle_worker_event
from goofish_cli.core.errors import AuthRequiredError, RiskControlError
from tests.test_bridge_worker import conversation_page


@pytest.fixture(autouse=True)
def isolated_guard(monkeypatch):
    monkeypatch.setattr(account_worker.guard, "check", lambda: None)
    monkeypatch.setattr(account_worker.guard, "watch", nullcontext)


def worker_for_run():
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recent_sends = []
    worker.key, worker.uid = "A1", "seller"
    worker.config = SimpleNamespace(raw={"bitbrowser": {}})
    worker.paths = SimpleNamespace(key="A1")
    worker.session = SimpleNamespace(unb="seller", http=SimpleNamespace(close=Mock()))
    worker.stop = threading.Event()
    worker.client, worker.sending = None, None
    worker.manual_pause, worker.auth_error = False, None
    worker.pending_history, worker.auth_attempts = {}, []
    worker.auth_round, worker.online_since = 0, None
    worker.catchup_queue, worker.catchup_stats = [], {}
    worker.reconnect_since = None
    worker.http_lock = asyncio.Lock()
    worker.session_refresh_at = time.monotonic() + 600
    worker.reports = []

    async def emit(kind, payload, durable=False):
        worker.reports.append((kind, payload))
        if kind == "state" and payload["state"] in {"AUTH_REQUIRED", "RISK_PAUSED", "STOPPED"}:
            worker.stop.set()

    async def command_loop():
        await asyncio.Event().wait()

    async def catchup():
        worker.stop.set()

    worker.emit, worker.command_loop, worker.catchup = emit, command_loop, catchup
    return worker


@pytest.mark.asyncio
@pytest.mark.parametrize(("disconnect", "interrupted"), [
    (ConnectionError, False), (AuthRequiredError, False), (ConnectionError, True),
])
async def test_reconnect_recovers_missed_messages_even_with_early_push(monkeypatch, tmp_path, disconnect, interrupted):
    """重连时同会话的新摘要先到、另一会话列表时间未更新，还有离线期间首次联系的新买家。"""
    now = int(time.time())
    worker = worker_for_run()
    del worker.catchup  # 使用真实的会话发现与历史队列。
    worker.own_avatar_due = False
    worker.monitor_start, worker.message_floor = now - 86400, now - 7 * 86400
    recent, old = now - 25 * 60, now - 31 * 60
    worker.checkpoints = {"chat": now - 500, "recent": recent, "old": old}
    worker.positions = worker.checkpoints.copy()
    worker.last_history_request, worker.seen_sources = 0, set()
    store = Store(tmp_path / "bridge.sqlite")
    store.bind_account("A1", "seller", "测试账号", now=now - 3600)
    store.ingest(dict(account_key="A1", account_uid="seller", cid="recent", customer_uid="buyer",
                      source_message_id="seen", source_time=recent, received_at=recent, text="咨询商品",
                      message_type="text", parse_state="OK"))
    channels = {"A1": queue.Queue()}
    connections, histories = [], []

    async def emit(kind, payload, durable=False):
        handle_worker_event(store, {"kind": kind, "account": worker.key, "uid": worker.uid,
                                    "id": "test", "payload": payload, "durable": durable}, channels)

    async def request(frame):
        if frame["lwp"].endswith("listNewestPagination"):
            if len(connections) == 1:
                return conversation_page(0, 0, *worker.checkpoints.items())
            if len(connections) == 3:
                # 补拉中途又断线，下次列表暂时找不到刚才的新会话。
                return conversation_page(0, 0, ("chat", now), ("recent", recent))
            return conversation_page(0, 0, ("chat", now), ("new", now - 15),
                                     ("recent", recent), ("old", old))
        cid = frame["body"][0].removesuffix("@goofish")
        histories.append((len(connections), cid))
        if interrupted and len(connections) == 2 and cid == "new":
            raise ConnectionError("历史查询中断")
        messages = {"chat": [("push", now), ("missed", now - 20)],
                    "new": [("first", now - 15)],
                    "recent": [("delayed", now - 10), ("seen", recent), ("earlier", now - 29 * 60)]}
        models = [{"message": {"cid": cid, "createAt": at * 1000, "messageId": source,
                               "extension": {"senderUserId": "buyer"},
                               "content": {"contentType": 1, "text": {"text": "咨询商品"}}}}
                  for source, at in messages[cid]]
        return {"code": 200, "body": {"hasMore": 0, "userMessageModels": models}}

    async def observe(seconds):
        if len(connections) == 1:
            raise disconnect("连接中断")
        if not worker.catchup_queue and not worker.pending_history:
            worker.stop.set()

    @asynccontextmanager
    async def connect(*args, on_decoded, **kwargs):
        connections.append(True)
        if len(connections) == 2:
            await on_decoded({"1": {"2": "chat", "3": "push", "5": now * 1000,
                                    "10": {"senderUserId": "buyer", "reminderContent": "[图片]"}}})
        yield SimpleNamespace(last_received=time.monotonic(), request=request, observe=observe)

    async def no_sleep(seconds):
        pass

    worker.emit = emit
    monkeypatch.setattr(account_worker.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", Mock())
    monkeypatch.setattr(account_worker, "get_access_token", Mock(return_value="token"))
    monkeypatch.setattr(account_worker, "call", Mock(return_value={"data": {"sessions": []}}))
    try:
        await asyncio.wait_for(worker.run(), 3)
        rows = store.db.execute("SELECT source_message_id,offline FROM inbox_messages").fetchall()
        assert sorted(map(tuple, rows)) == [
            ("delayed", 1), ("earlier", 1), ("first", 1), ("missed", 1), ("push", 0), ("seen", 0)]
        # 同一编号只显示一次，但买家确实发了多条相同内容时都要保留。
        recent_chat = store.chat_transcript("A1", "recent", "buyer")
        assert [row["at"] for row in recent_chat] == [now - 29 * 60, recent, now - 10]
        assert len(store.chat_transcript("A1", "chat", "buyer")) == 2
        if interrupted:
            assert histories[:2] == [(2, "chat"), (2, "new")]
            assert sorted(histories[2:]) == [(3, "chat"), (3, "new"), (3, "recent")]
        else:
            assert histories == [(2, "chat"), (2, "new"), (2, "recent")]
        # 正常断网还会有一条账号状态通知，只统计买家消息的投递。
        assert store.db.execute("SELECT COUNT(inbox_message_id) FROM feishu_outbox").fetchone()[0] == 6
    finally:
        store.close()


@pytest.mark.asyncio
async def test_expired_auth_recovers_original_session_and_reconnects(monkeypatch):
    worker = worker_for_run()
    calls = []

    @asynccontextmanager
    async def connect(session, *args, **kwargs):
        assert session is worker.session
        calls.append("connect")
        if calls.count("connect") == 1:
            raise AuthRequiredError("FAIL_SYS_SESSION_EXPIRED::private-cookie-value")
        yield SimpleNamespace(last_received=time.monotonic())

    refresh = Mock()
    token = Mock(return_value="private-token")
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", refresh, raising=False)
    monkeypatch.setattr(account_worker, "get_access_token", token, raising=False)
    await asyncio.wait_for(worker.run(), 1)
    refresh.assert_called_once_with(worker.config, worker.paths, worker.session)
    token.assert_called_once_with(worker.session, force_refresh=True)
    assert calls == ["connect", "connect"]
    states = [payload["state"] for kind, payload in worker.reports if kind == "state"]
    assert "AUTH_REFRESHING" in states and states[-1] == "ONLINE"
    assert "AUTH_REQUIRED" not in states
    assert "private-cookie-value" not in str(worker.reports)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RiskControlError("FAIL_SYS_USER_VALIDATE"),
                                   RiskControlError("FAIL_SYS_ILLEGAL_ACCESS")])
async def test_risk_control_does_not_refresh_credentials(monkeypatch, error):
    worker = worker_for_run()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        raise error
        yield

    refresh = Mock()
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", refresh, raising=False)
    await asyncio.wait_for(worker.run(), 1)
    refresh.assert_not_called()
    assert worker.reports[-1][1]["state"] == "RISK_PAUSED"


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_fails", [False, True])
async def test_auth_recovery_is_bounded_even_when_reconnection_keeps_failing(monkeypatch, refresh_fails):
    worker = worker_for_run()
    connections = []

    @asynccontextmanager
    async def connect(*args, **kwargs):
        connections.append(True)
        raise AuthRequiredError("FAIL_SYS_SESSION_EXPIRED")
        yield

    refresh = Mock(side_effect=AuthRequiredError("需要本人验证") if refresh_fails else None)
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", refresh, raising=False)
    monkeypatch.setattr(account_worker, "get_access_token", Mock(return_value="token"), raising=False)
    monkeypatch.setattr(account_worker, "AUTH_RECOVERY_DELAY", 0, raising=False)
    await asyncio.wait_for(worker.run(), 1)
    assert refresh.call_count == 2
    assert len(connections) == (1 if refresh_fails else 3)
    assert worker.reports[-1][1]["state"] == "AUTH_REQUIRED"


@pytest.mark.asyncio
async def test_runtime_calls_login_keepalive_without_reloading_browser(monkeypatch):
    worker = worker_for_run()
    worker.session_refresh_at = 0

    async def catchup():
        pass

    async def observe(seconds):
        worker.stop.set()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield SimpleNamespace(last_received=time.monotonic(), observe=observe)

    worker.catchup = catchup
    keepalive, refresh = Mock(), Mock()
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_login", keepalive, raising=False)
    monkeypatch.setattr(account_worker, "refresh_session", refresh, raising=False)
    await asyncio.wait_for(worker.run(), 1)
    keepalive.assert_called_once_with(worker.session)
    refresh.assert_not_called()


@pytest.mark.asyncio
async def test_stop_during_catchup_exits_without_waiting_for_its_limit(monkeypatch):
    """会话多的账号连上后补拉可跑满 60 秒；期间点停止不能等补拉结束，也不能重连。"""
    worker = worker_for_run()
    connections = []

    async def catchup():
        worker.stop.set()
        await asyncio.Event().wait()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        connections.append(True)
        yield SimpleNamespace(last_received=time.monotonic())

    worker.catchup = catchup
    monkeypatch.setattr(account_worker, "connection", connect)
    await asyncio.wait_for(worker.run(), 1)
    assert len(connections) == 1
    assert not [payload for kind, payload in worker.reports if kind == "notice"]


@pytest.mark.asyncio
async def test_catchup_queue_runs_after_live_history_and_reports_gaps(monkeypatch):
    """启动补拉排队在后台逐个进行：实时补正文始终优先；跑完后有未补全才发提示。"""
    worker = worker_for_run()
    worker.pending_history = {"live": {"msg"}}
    order = []

    async def catchup():
        worker.catchup_queue = ["c1", "c2"]
        worker.catchup_stats = {"total": 2, "complete": 0, "gap": ""}

    async def read_history(cid, expected="", recovering=False):
        order.append((cid, recovering))
        if cid == "c1":
            worker.pending_history["live2"] = {"msg2"}
        return cid != "c2"

    async def observe(seconds):
        if not worker.catchup_queue and not worker.pending_history:
            worker.stop.set()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield SimpleNamespace(last_received=time.monotonic(), observe=observe)

    worker.catchup, worker.read_history = catchup, read_history
    monkeypatch.setattr(account_worker, "connection", connect)
    await asyncio.wait_for(worker.run(), 1)
    assert order == [("live", False), ("c1", True), ("live2", False), ("c2", True)]
    notices = [payload for kind, payload in worker.reports if kind == "notice"]
    assert notices == ["启动补拉完成 1/2 个会话，1 个会话未补全，请到闲鱼核对。"]


@pytest.mark.asyncio
async def test_stop_during_notified_history_read_exits_promptly(monkeypatch):
    """轻量通知触发的单次补拉最长 30 秒，期间点停止同样要及时退出。"""
    worker = worker_for_run()
    worker.pending_history = {"cid": {"msg"}}

    async def catchup():
        pass

    async def read_history(cid, expected=""):
        worker.stop.set()
        await asyncio.Event().wait()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield SimpleNamespace(last_received=time.monotonic())

    worker.catchup, worker.read_history = catchup, read_history
    monkeypatch.setattr(account_worker, "connection", connect)
    await asyncio.wait_for(worker.run(), 1)


@pytest.mark.asyncio
async def test_stop_during_refresh_does_not_request_token_or_reconnect(monkeypatch):
    worker = worker_for_run()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        raise AuthRequiredError("FAIL_SYS_SESSION_EXPIRED")
        yield

    token = Mock()
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", lambda *args: worker.stop.set(), raising=False)
    monkeypatch.setattr(account_worker, "get_access_token", token, raising=False)
    await asyncio.wait_for(worker.run(), 1)
    token.assert_not_called()


@pytest.mark.asyncio
async def test_identity_mismatch_during_refresh_stops_without_retry(monkeypatch):
    worker = worker_for_run()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        raise AuthRequiredError("FAIL_SYS_SESSION_EXPIRED")
        yield

    refresh = Mock(side_effect=ValueError("UID mismatch"))
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", refresh, raising=False)
    await asyncio.wait_for(worker.run(), 1)
    refresh.assert_called_once()
    assert worker.reports[-1][1]["state"] == "STOPPED"


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [False, True])
async def test_send_auth_failure_recovers_connection_without_replaying_reply(monkeypatch, unknown):
    worker = worker_for_run()
    sends = []
    task = dict(task_id="reply", account_key="A1", account_uid="seller", expires_at=time.time() + 60,
                cid="chat", customer_uid="buyer", text="只发送一次", request_id="request", client_uuid="uuid")

    async def request(frame):
        sends.append(frame)
        if unknown:
            raise AuthRequiredError("FAIL_SYS_SESSION_EXPIRED")
        return {"code": 401}

    async def catchup():
        if sends:
            worker.stop.set()
        else:
            await worker.send(task)

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield SimpleNamespace(last_received=time.monotonic(), request=request,
                              reader=SimpleNamespace(done=lambda: False))

    worker.catchup = catchup
    monkeypatch.setattr(account_worker, "validate_uid", lambda *args: None)
    monkeypatch.setattr(account_worker.guard, "check", lambda: None)
    monkeypatch.setattr(account_worker.limiter, "check", lambda _: None)
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", Mock(), raising=False)
    monkeypatch.setattr(account_worker, "get_access_token", Mock(return_value="token"), raising=False)
    await asyncio.wait_for(worker.run(), 1)
    assert len(sends) == 1
    results = [payload for kind, payload in worker.reports if kind == "result"]
    assert len(results) == 1 and results[0]["state"] == ("UNKNOWN" if unknown else "FAILED")
    assert worker.reports[-1][1]["state"] == "ONLINE"


@pytest.mark.asyncio
async def test_brief_online_state_does_not_reset_recovery_budget(monkeypatch):
    worker = worker_for_run()

    async def catchup():
        pass

    async def observe(seconds):
        raise AuthRequiredError("FAIL_SYS_SESSION_EXPIRED")

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield SimpleNamespace(last_received=time.monotonic(), observe=observe)

    worker.catchup = catchup
    refresh = Mock()
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", refresh)
    monkeypatch.setattr(account_worker, "get_access_token", Mock(return_value="token"))
    monkeypatch.setattr(account_worker, "AUTH_RECOVERY_DELAY", 0)
    await asyncio.wait_for(worker.run(), 1)
    assert refresh.call_count == 2
    assert worker.reports[-1][1]["state"] == "AUTH_REQUIRED"


@pytest.mark.asyncio
async def test_auth_required_retries_later_and_recovers_without_restart(monkeypatch):
    """2026-11-21 用户要求：需要登录后定时重试；本人在比特窗口处理好后无需重启消息桥即可恢复。"""
    worker = worker_for_run()
    states = []

    async def emit(kind, payload, durable=False):
        if kind == "state":
            states.append(payload["state"])

    worker.emit = emit
    connections = []

    @asynccontextmanager
    async def connect(*args, **kwargs):
        connections.append(True)
        if len(connections) == 1:
            raise AuthRequiredError("FAIL_SYS_SESSION_EXPIRED")
        yield SimpleNamespace(last_received=time.monotonic())

    refresh = Mock(side_effect=[AuthRequiredError("需要本人验证")] * 2 + [None])
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", refresh, raising=False)
    monkeypatch.setattr(account_worker, "get_access_token", Mock(return_value="token"), raising=False)
    monkeypatch.setattr(account_worker, "AUTH_RECOVERY_DELAY", 0, raising=False)
    monkeypatch.setattr(account_worker, "AUTH_RETRY_DELAYS", (0,))
    await asyncio.wait_for(worker.run(), 1)
    assert refresh.call_count == 3
    assert len(connections) == 2
    assert "AUTH_REQUIRED" in states and states[-1] == "ONLINE"


def always_failing_recovery(monkeypatch, worker, rounds):
    """认证恢复一直失败；记录每轮等待秒数，等满 rounds 轮后停止。"""
    @asynccontextmanager
    async def connect(*args, **kwargs):
        raise AuthRequiredError("FAIL_SYS_SESSION_EXPIRED")
        yield

    waits = []

    async def wait_or_stop(seconds):
        waits.append(seconds)
        if len(waits) == rounds:
            worker.stop.set()
        return worker.stop.is_set()

    async def emit(kind, payload, durable=False):
        worker.reports.append((kind, payload))

    worker.emit, worker.wait_or_stop = emit, wait_or_stop
    refresh = Mock(side_effect=AuthRequiredError("需要本人验证"))
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", refresh)
    monkeypatch.setattr(account_worker, "AUTH_RECOVERY_DELAY", 0)
    return waits, refresh


@pytest.mark.asyncio
async def test_auth_retry_waits_grow_to_one_hour_with_one_attempt_per_round(monkeypatch):
    """比特限制窗口打开次数：首次最多续登两次，之后每轮一次，间隔 10、20、40 分钟后固定每小时。"""
    worker = worker_for_run()
    waits, refresh = always_failing_recovery(monkeypatch, worker, rounds=6)
    await asyncio.wait_for(worker.run(), 1)
    assert waits == [600, 1200, 2400, 3600, 3600, 3600]
    # 首轮 2 次，之后每轮 1 次；第 6 轮等待中收到停止，不再续登。
    assert refresh.call_count == 2 + 5


@pytest.mark.asyncio
@pytest.mark.parametrize(("online_for", "first_wait"), [(None, 2400), (30, 2400), (601, 600)])
async def test_auth_retry_interval_restarts_only_after_stable_online(monkeypatch, online_for, first_wait):
    """恢复后很快又失效时继续加长间隔；稳定在线满十分钟后才从 10 分钟重新计。"""
    worker = worker_for_run()
    worker.auth_round = 2
    if online_for is not None:
        worker.online_since = time.monotonic() - online_for
    waits, _ = always_failing_recovery(monkeypatch, worker, rounds=1)
    await asyncio.wait_for(worker.run(), 1)
    assert waits == [first_wait]


@pytest.mark.asyncio
async def test_transient_platform_error_during_recovery_is_retried(monkeypatch):
    """认证恢复中平台临时故障（如网关返回非 JSON）计一次失败后重试，不能把账号停掉。"""
    from goofish_cli.core.errors import GoofishError

    worker = worker_for_run()
    calls = []

    @asynccontextmanager
    async def connect(session, *args, **kwargs):
        calls.append("connect")
        if calls.count("connect") == 1:
            raise AuthRequiredError("FAIL_SYS_SESSION_EXPIRED")
        yield SimpleNamespace(last_received=time.monotonic())

    token = Mock(side_effect=[GoofishError("[mtop.taobao.idlemessage.pc.login.token] 返回内容不是 JSON 对象（HTTP 502）"),
                              "token"])
    monkeypatch.setattr(account_worker, "connection", connect)
    monkeypatch.setattr(account_worker, "refresh_session", Mock(), raising=False)
    monkeypatch.setattr(account_worker, "get_access_token", token, raising=False)
    monkeypatch.setattr(account_worker, "AUTH_RECOVERY_DELAY", 0, raising=False)
    await asyncio.wait_for(worker.run(), 2)
    states = [payload["state"] for kind, payload in worker.reports if kind == "state"]
    assert token.call_count == 2
    assert "STOPPED" not in states and states[-1] == "ONLINE"


@pytest.mark.asyncio
async def test_command_channel_failure_exits_worker_instead_of_reconnecting(monkeypatch):
    """命令通道异常退出后无法再收发；退出进程交主进程按重启策略拉起，而不是反复重连补拉。"""
    worker = worker_for_run()
    connects = []

    async def broken():
        raise RuntimeError("主进程发送并发违反每账号串行限制")

    async def catchup():
        return None

    async def observe(seconds):
        await asyncio.sleep(seconds)

    @asynccontextmanager
    async def connect(session, *args, **kwargs):
        connects.append(1)
        yield SimpleNamespace(last_received=time.monotonic(), observe=observe)

    worker.command_loop, worker.catchup = broken, catchup
    monkeypatch.setattr(account_worker, "connection", connect)
    await asyncio.wait_for(worker.run(), 1)
    assert connects == [1]
    assert "RECONNECTING" not in [payload["state"] for kind, payload in worker.reports if kind == "state"]
