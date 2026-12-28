"""模拟同一条 IM 连接上的在线补查，不需要浏览器、网络或真实账号。"""

import asyncio
import json
import queue
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from goofish_bridge import account_worker as module
from goofish_bridge.store import Store
from goofish_bridge.supervisor import handle_worker_event
from tests.test_bridge_auth_recovery import worker_for_run
from tests.test_bridge_goofish_adapter import SyncServer, sync_connection
from tests.test_bridge_worker import conversation_page


def test_six_workers_keep_separate_slots_after_slow_start():
    slots = [module.next_check_time(100 + index * 2, index / 6) for index in range(6)]
    assert len({slot % 45 for slot in slots}) == 6
    for index, slot in enumerate(slots):
        assert 15 <= slot - (100 + index * 2) <= 60
        assert module.next_check_time(slot + 2, index / 6) == slot + 45


def online_worker():
    worker = worker_for_run()
    del worker.catchup
    worker.own_avatar_due = False
    worker.monitor_start = worker.message_floor = time.time() - 3600
    worker.positions, worker.checkpoints, worker.seen_sources = {}, {}, set()
    worker.last_history_request = 0
    return worker


def history(cid, *rows):
    return {"code": 200, "body": {"hasMore": 0, "userMessageModels": [
        {"message": {"cid": cid, "messageId": mid, "createAt": at * 1000,
                     "extension": {"senderUserId": "buyer"},
                     "content": {"contentType": 1, "text": {"text": "咨询"}}}}
        for mid, at in rows]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["timer", "reset"])
async def test_online_scan_fills_gap_once_even_if_new_push_precedes_it(monkeypatch, tmp_path, trigger):
    worker = online_worker()
    now = int(time.time())
    worker.checkpoints = {"chat": now - 60, "idle": now - 600}
    worker.positions = worker.checkpoints.copy()
    store = Store(tmp_path / "offline.sqlite")
    store.bind_account("A1", "seller", "离线测试", now=now - 1800)
    channels = {"A1": queue.Queue()}
    pages, histories = [], []
    http = Mock(return_value={"data": {"sessions": []}})
    monkeypatch.setattr(module, "call", http)

    async def emit(kind, payload, durable=False):
        handle_worker_event(store, {"kind": kind, "account": worker.key, "uid": worker.uid,
                                    "id": "test", "payload": payload, "durable": durable}, channels)

    async def request(frame):
        if frame["lwp"].endswith("listNewestPagination"):
            pages.append(frame)
            changed = now if trigger == "timer" and len(pages) > 1 else now - 60
            return conversation_page(0, 0, ("chat", changed), ("idle", now - 600))
        assert frame["lwp"].endswith("listUserMessages")
        histories.append(frame["body"][0])
        return history("chat", ("push", now), ("missing", now - 12))

    async def observe(seconds):
        if len(pages) == 1:
            await worker.decoded({"1": {"2": "chat", "3": "push", "5": now * 1000,
                                       "10": {"senderUserId": "buyer", "reminderContent": "咨询"}}})
            if trigger == "reset":
                worker.recheck.set()
            else:
                worker.next_check = 0
        elif len(pages) == 2:
            worker.next_check = 0
        else:
            worker.stop.set()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield SimpleNamespace(last_received=time.monotonic(), request=request, observe=observe)

    async def no_sleep(seconds):
        pass

    worker.emit = emit
    monkeypatch.setattr(module, "connection", connect)
    monkeypatch.setattr(module.asyncio, "sleep", no_sleep)
    try:
        await asyncio.wait_for(worker.run(), 2)
        assert http.call_count == 1
        assert histories == ["chat@goofish"]
        rows = store.db.execute("SELECT source_message_id,offline FROM inbox_messages").fetchall()
        assert sorted(map(tuple, rows)) == [("missing", 1), ("push", 0)]
        assert store.db.execute("SELECT COUNT(inbox_message_id) FROM feishu_outbox").fetchone()[0] == 2
        assert worker.checkpoints["chat"] == now
    finally:
        store.close()


@pytest.mark.asyncio
async def test_connection_limit_pauses_only_current_account(monkeypatch):
    worker = online_worker()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        raise module.ConnectionLimitError("连接数受限")
        yield

    monkeypatch.setattr(module, "connection", connect)
    monkeypatch.setattr(module, "refresh_session", Mock(side_effect=AssertionError("不应反复续登")))
    await asyncio.wait_for(worker.run(), 1)
    assert worker.reports[-1] == ("state", {"state": "STOPPED", "error": "连接数受限"})


@pytest.mark.asyncio
async def test_failed_history_keeps_old_and_concurrent_hints():
    worker = online_worker()
    worker.online_queue, worker.history_retries = {}, {}
    worker.pending_history = {"chat": {"old"}}
    requests = []

    async def read_history(cid, expected, recovering=False):
        requests.append((cid, expected.copy(), recovering))
        if len(requests) == 1:
            worker._need_history("chat", "new")
            return False
        return True

    worker.read_history = read_history
    await worker._process_history("chat")
    assert worker.history_retries["chat"][2] > time.monotonic()
    await worker._process_history("chat")
    assert requests == [("chat", {"old"}, False), ("chat", {"old", "new"}, True)]
    assert worker.pending_history == worker.history_retries == {}


@pytest.mark.asyncio
async def test_changed_list_with_lagging_history_gets_one_delayed_retry():
    worker = online_worker()
    now = int(time.time())
    worker.online_queue, worker.history_retries = {"chat": now}, {}
    worker.checkpoints = {"chat": now - 30}
    replies = iter([history("chat"), history("chat", ("missing", now))])

    async def request(frame):
        return next(replies)

    worker.client = SimpleNamespace(request=request)
    await worker._process_history("chat")
    assert worker.checkpoints == {"chat": now - 30}
    assert worker.history_retries["chat"][2] > time.monotonic()
    worker.last_history_request = 0
    await worker._process_history("chat")
    assert worker.checkpoints == {"chat": now}
    assert not worker.history_retries


@pytest.mark.asyncio
async def test_online_throttle_defers_recheck_without_falling_back_to_full_history():
    worker = online_worker()
    worker.positions = {"chat": time.time()}
    worker.recheck = asyncio.Event()
    worker.recheck.set()
    worker.checked_at = time.time() - 20
    previous = worker.checked_at
    worker.online_queue, worker.listed_times = {}, {}
    calls = []

    async def request(frame):
        calls.append(frame["lwp"])
        return {"code": 200, "body": {"code": module.FLOW_CONTROL_CODE}}

    worker.client = SimpleNamespace(request=request)
    await worker._check_online()
    assert calls == ["/r/Conversation/listNewestPagination"]
    assert not worker.online_queue
    assert worker.checked_at == previous and worker.recheck.is_set()
    assert worker.check_after == worker.next_check > time.monotonic()


@pytest.mark.asyncio
async def test_six_accounts_recover_over_their_own_connections(monkeypatch, tmp_path):
    """每个账号使用完全相同的会话和消息编号，覆盖静默漏推、重同步、坏包及重复消息。"""
    now = int(time.time())
    store = Store(tmp_path / "six.sqlite")
    workers, servers, channels = [], {}, {}

    class Server(SyncServer):
        def __init__(self, worker, mode):
            super().__init__()
            self.worker, self.mode = worker, mode
            self.list_calls = self.history_calls = 0

        async def send(self, raw):
            frame = json.loads(raw)
            path = frame.get("lwp", "")
            await super().send(raw)
            if path.endswith("listNewestPagination"):
                self.list_calls += 1
                reply = conversation_page(0, 0, ("shared", now - 30 if self.list_calls == 1 else now))
            elif path.endswith("listUserMessages"):
                self.history_calls += 1
                reply = history("shared", ("live", now), ("missing", now - 5))
            else:
                return
            reply["headers"] = {"mid": frame["headers"]["mid"]}
            self.incoming.put_nowait(reply)

        def simulate(self):
            self.incoming.put_nowait({"lwp": "/s/sync", "headers": {"mid": "live"},
                "body": {"syncPushPackage": {"data": [{"data": {"1": {
                    "2": "shared", "3": "live", "5": now * 1000,
                    "10": {"senderUserId": "buyer", "reminderContent": "咨询"}}}}]}}})
            if self.mode == 0:
                self.worker.next_check = 0
            elif self.mode == 1:
                self.incoming.put_nowait({"lwp": "/s/sync", "headers": {"mid": "resync"},
                                          "body": {"syncExtraType": {"type": 2}}})
            else:
                self.incoming.put_nowait({"lwp": "/s/sync", "headers": {"mid": "bad"},
                                          "body": {"syncPushPackage": {"data": [None]}}})

    def connect(session, *args, **kwargs):
        return sync_connection(monkeypatch, servers[session.unb], **kwargs)

    def handler(worker):
        async def emit(kind, payload, durable=False):
            handle_worker_event(store, {"kind": kind, "account": worker.key, "uid": worker.uid,
                                        "id": "test", "payload": payload, "durable": durable}, channels)
            if kind == "sync" and payload["complete"]:
                worker.stop.set()
        return emit

    async def simulate(server):
        while not hasattr(server.worker, "next_check"):
            await asyncio.sleep(0.01)
        server.simulate()

    monkeypatch.setattr(module, "connection", connect)
    monkeypatch.setattr(module, "call", Mock(return_value={"data": {"sessions": []}}))
    for index in range(6):
        worker = online_worker()
        worker.key, worker.uid = f"A{index + 1}", f"seller-{index}"
        worker.session.unb = worker.uid
        worker.poll_phase = index / 6
        worker.checkpoints = {"shared": now - 30}
        worker.emit = handler(worker)
        workers.append(worker)
        channels[worker.key] = queue.Queue()
        store.bind_account(worker.key, worker.uid, "测试店铺", now=now - 1800)
        servers[worker.uid] = Server(worker, index % 3)
    try:
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            for worker in workers:
                group.create_task(worker.run())
                group.create_task(simulate(servers[worker.uid]))
        for worker in workers:
            server = servers[worker.uid]
            assert (server.list_calls, server.history_calls) == (2, 1)
            assert len(server.ack_replies) == (2 if server.mode == 1 else 1)
            rows = store.db.execute("SELECT source_message_id FROM inbox_messages WHERE account_key=? AND account_uid=?",
                                    (worker.key, worker.uid))
            assert sorted(row[0] for row in rows) == ["live", "missing"]
        assert store.db.execute("SELECT COUNT(inbox_message_id) FROM feishu_outbox").fetchone()[0] == 12
    finally:
        store.close()
