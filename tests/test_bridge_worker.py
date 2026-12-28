"""账号进程的发送阶段及账号身份检查，使用模拟连接。"""

import asyncio
import base64
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from goofish_bridge import account_worker


@pytest.mark.asyncio
async def test_image_summary_triggers_history_fetch(monkeypatch):
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recent_sends = []
    worker.uid = "seller"
    worker.pending_history = {}
    seen = []

    async def ingest(event):
        seen.append(event)

    worker.ingest = ingest
    image = {"cid": "chat", "customer_uid": "buyer", "source_message_id": "image-id",
             "text": "[图片]", "message_type": "text_or_summary"}
    monkeypatch.setattr(account_worker, "from_push", lambda *args: image)
    worker.key, worker.timezone = "A1", "UTC"
    await worker.decoded({"1": {}})
    assert seen == [image]
    assert worker.pending_history == {"chat": {"image-id"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["[卡片消息]", "[系统消息]", "[我已付款，等待你发货]"])
async def test_card_summary_triggers_history_fetch(monkeypatch, text):
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recent_sends = []
    worker.key, worker.uid, worker.timezone = "A1", "seller", "UTC"
    worker.pending_history = {}

    async def ingest(event):
        pass

    worker.ingest = ingest
    monkeypatch.setattr(account_worker, "from_push", lambda *args: {
        "cid": "chat", "customer_uid": "buyer", "source_message_id": "card-id",
        "text": text, "message_type": "text_or_summary", "parse_state": "OK",
    })
    await worker.decoded({"1": {}})
    assert worker.pending_history == {"chat": {"card-id"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("sender,state", [("seller", "OK"), ("buyer", "ERROR")])
async def test_untrusted_or_self_card_does_not_trigger_history(monkeypatch, sender, state):
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recheck = asyncio.Event()
    worker.recent_sends = []
    worker.key, worker.uid, worker.timezone = "A1", "seller", "UTC"
    worker.pending_history = {}

    async def ingest(event):
        pass

    emitted = []

    async def emit(kind, payload, durable=False):
        emitted.append((kind, payload))

    worker.ingest, worker.emit = ingest, emit
    monkeypatch.setattr(account_worker, "from_push", lambda *args: {
        "cid": "chat", "customer_uid": sender, "source_message_id": "card-id",
        "text": "交易提醒", "message_type": "text_or_summary", "parse_state": state,
        "needs_history": True,
    })
    await worker.decoded({"1": {}})
    assert worker.pending_history == {}
    assert worker.recheck.is_set() == (state == "ERROR")
    # 本人可信消息不补拉历史，但作为人工接管上报；不可信路由不上报。
    assert emitted == ([("takeover", {"cid": "chat", "source_message_id": "card-id", "text": "交易提醒"})]
                       if sender == "seller" else [])


def own_push(monkeypatch, worker, text, cid="chat"):
    monkeypatch.setattr(account_worker, "from_push", lambda *args: {
        "cid": cid, "customer_uid": "seller", "source_message_id": f"own-{text}",
        "text": text, "message_type": "text_or_summary", "parse_state": "OK"})
    return worker.decoded({"1": {}})


@pytest.mark.asyncio
async def test_own_echo_is_ignored_but_manual_app_message_triggers_takeover(monkeypatch):
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid, worker.timezone = "A1", "seller", "UTC"
    worker.pending_history, emitted = {}, []
    now = time.monotonic()
    worker.recent_sends = [("chat", "在的，可以直接拍", now), ("chat", "很长的一段自动回复内容", now),
                           ("chat", "[图片]", now), ("other", "别的会话", now), ("chat", "过期", now - 121)]

    async def ingest(event):
        pass

    async def emit(kind, payload, durable=False):
        emitted.append((kind, payload, durable))

    worker.ingest, worker.emit = ingest, emit
    await own_push(monkeypatch, worker, "在的，可以直接拍")
    await own_push(monkeypatch, worker, "很长的一段…")
    await own_push(monkeypatch, worker, "[图片]")
    assert emitted == []
    await own_push(monkeypatch, worker, "在的，可以直接拍")
    await own_push(monkeypatch, worker, "别的会话")
    await own_push(monkeypatch, worker, "过期")
    assert emitted == [("takeover", {"cid": cid, "source_message_id": f"own-{text}", "text": text}, True)
                       for cid, text in (("chat", "在的，可以直接拍"), ("chat", "别的会话"), ("chat", "过期"))]
    assert worker.recent_sends == [("other", "别的会话", now)]
    # 本程序发的图片回显不补拉；本人在 App 发的图片只有摘要，补拉历史取图片地址。
    assert worker.pending_history == {}
    await own_push(monkeypatch, worker, "[图片]")
    assert worker.pending_history == {"chat": {"own-[图片]"}}


@pytest.mark.asyncio
async def test_push_classification_is_logged_without_text(monkeypatch, caplog):
    """2026-11-24 真机：账号在线却收不到消息，日志无从区分没收到推送还是没认出来；每条推送记分类，不记正文。"""
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid, worker.timezone = "A1", "seller", "UTC"
    worker.pending_history, worker.recent_sends, worker.seen_sources = {}, [], set()

    async def ignore(*args, **kwargs):
        pass

    worker.ingest, worker.emit = ignore, ignore
    monkeypatch.setattr(account_worker, "from_push", lambda *args: {
        "cid": "chat", "customer_uid": "buyer", "source_message_id": "m1",
        "text": "买家的私密正文", "message_type": "text", "parse_state": "OK"})
    with caplog.at_level("INFO", logger="goofish_bridge"):
        await worker.decoded({"1": {}})
        monkeypatch.setattr(account_worker, "from_push", lambda *args: None)
        await worker.decoded({"9": 1})
    assert "推送：消息 cid=chat 消息ID=m1 本人=False" in caplog.text
    assert "推送：其他 键=['9']" in caplog.text
    assert "私密正文" not in caplog.text


@pytest.mark.asyncio
async def test_session_activation_reports_item_and_fetches_history():
    """买家从商品页进入聊天时，商品只在会话激活事件里；须交给主进程记录，同时照常补拉该会话。"""
    from tests.test_bridge_messages import activation

    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid, worker.timezone = "A1", "seller", "UTC"
    worker.pending_history, worker.seen_sources, emitted = {}, set(), []

    async def emit(kind, payload, durable=False):
        emitted.append((kind, payload, durable))

    worker.emit = emit
    await worker.decoded(activation(title="耳机"))
    assert worker.pending_history == {"chat": set()}
    assert emitted == [("session_item", {"cid": "chat", "item_id": "1086704869812", "title": "耳机", "pic": ""}, True)]
    emitted.clear()
    await worker.decoded(activation(item_id="", outer="other@goofish", inner="other@goofish"))
    assert worker.pending_history == {"chat": set(), "other": set()} and emitted == []


@pytest.mark.asyncio
async def test_multiple_hints_and_activation_preserve_every_id_across_history_pages(monkeypatch):
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid = "A1", "seller"
    worker.pending_history, worker.seen_sources = {}, set()
    now = int(time.time())
    worker.positions, worker.checkpoints = {"chat": now}, {"chat": now - 90}
    worker.message_floor, worker.last_history_request = now - 1800, 0
    for mid in ["older", "newer", "newer"]:
        await worker.decoded({"1": "chat@goofish", "2": 1, "3": mid})
    await worker.decoded({"sessionId": "chat", "operation": {"sessionInfo": {"sessionId": "chat"}}})
    await worker.decoded({"operation": {"sessionInfo": {"sessionId": "inner@goofish"}}})
    assert worker.pending_history == {"chat": {"older", "newer"}, "inner": set()}

    pages, received = iter([("newer", 10, 1), ("older", 30, 0)]), []

    async def request(frame):
        mid, age, more = next(pages)
        model = {"message": {"cid": "chat", "messageId": mid, "createAt": (now - age) * 1000,
                             "extension": {"senderUserId": "buyer"},
                             "content": {"contentType": 1, "text": {"text": "咨询"}}}}
        return {"code": 200, "body": {"hasMore": more, "nextCursor": 2, "userMessageModels": [model]}}

    async def emit(kind, payload, durable=False):
        if kind == "incoming":
            received.append(payload["source_message_id"])

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(account_worker.asyncio, "sleep", no_sleep)
    worker.client, worker.emit = SimpleNamespace(request=request), emit
    assert await worker.read_history("chat", worker.pending_history["chat"])
    assert received == ["newer", "older"]
    assert worker.checkpoints["chat"] == now - 90


@pytest.mark.asyncio
async def test_worker_never_fetches_item_details():
    """2026-11-20 程序直连商品详情接口触发风控（FAIL_SYS_USER_VALIDATE），账号进程不得再提供该能力。"""
    assert not hasattr(account_worker, "fetch_item_summary")
    assert not hasattr(account_worker.Worker, "fetch_item")
    worker = account_worker.Worker.__new__(account_worker.Worker)
    sent = []

    class Commands:
        def __init__(self):
            self.items = [{"kind": "item", "item_id": "777"}]

        def get(self, block, timeout):
            if self.items:
                return self.items.pop(0)
            worker.stop.set()
            raise account_worker.queue.Empty

    worker.commands, worker.stop, worker.sending = Commands(), asyncio.Event(), None
    worker.send = lambda task: sent.append(task)
    await worker.command_loop()
    assert sent == [] and worker.sending is None


@pytest.mark.asyncio
async def test_seen_summary_does_not_prove_history_body_was_found(monkeypatch):
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recent_sends = []
    worker.positions, worker.checkpoints = {"chat": 200}, {}
    worker.monitor_start = worker.message_floor = 100
    worker.last_history_request = 0
    worker.seen_sources = {"missing-body"}
    reports = []

    async def request(frame):
        return {"code": 200, "body": {"hasMore": 0, "userMessageModels": []}}

    async def emit(kind, payload, durable=False):
        reports.append(payload)

    worker.client = SimpleNamespace(request=request)
    worker.emit = emit
    await worker.read_history("chat", "missing-body")
    assert reports[-1]["complete"] is False
    assert reports[-1]["gap"] == "轻量通知对应正文未补齐"


@pytest.mark.asyncio
async def test_expected_card_body_is_ingested_even_before_recent_watermark():
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recent_sends = []
    worker.key, worker.uid, worker.timezone = "A1", "seller", "UTC"
    worker.monitor_start = worker.message_floor = worker.last_history_request = 0
    worker.positions, worker.checkpoints = {"chat": time.time()}, {}
    worker.seen_sources = {"older-card"}
    seen = []
    model = {"message": {
        "cid": "chat", "messageId": "older-card", "createAt": int((time.time() - 30) * 1000),
        "extension": {"senderUserId": "buyer"},
        "content": {"contentType": 10, "card": {"title": "订单已付款"}},
    }}

    async def request(frame):
        return {"code": 200, "body": {"hasMore": 0, "userMessageModels": [model]}}

    async def ingest(event, urgent=None):
        seen.append(event)

    async def emit(kind, payload, durable=False):
        assert payload["complete"] is True

    worker.client = SimpleNamespace(request=request)
    worker.ingest, worker.emit = ingest, emit
    await worker.read_history("chat", "older-card")
    assert seen[0]["text"] == "订单已付款"


@pytest.mark.asyncio
async def test_history_reports_own_messages_for_transcript_without_takeover():
    """补拉历史中本人发的文字和图片上报为 history_reply 供界面一问一答显示；卡片、过旧消息不上报，也不触发接管。"""
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid, worker.timezone = "A1", "seller", "UTC"
    now = time.time()
    worker.monitor_start = worker.message_floor = now - 3600
    worker.last_history_request = 0
    worker.positions, worker.checkpoints, worker.seen_sources = {}, {}, set()
    emitted = []

    def model(source, sender, content, at):
        return {"message": {"cid": "chat", "messageId": source, "createAt": int(at * 1000),
                            "extension": {"senderUserId": sender}, "content": content}}

    text = {"contentType": 1, "text": {"text": "在的"}}
    models = [model("m4", "seller", {"contentType": 10, "card": {"title": "已发货"}}, now - 10),
              model("m3", "seller", {"contentType": 2, "image": {"pics": [{"url": "https://img.alicdn.com/a.jpg"}]}},
                    now - 20),
              model("m2", "seller", text, now - 30),
              model("m1", "buyer", {"contentType": 1, "text": {"text": "在吗"}}, now - 40),
              model("m0", "seller", text, now - 7200)]

    async def request(frame):
        return {"code": 200, "body": {"hasMore": 0, "userMessageModels": models}}

    async def emit(kind, payload, durable=False):
        emitted.append((kind, payload))

    worker.client = SimpleNamespace(request=request)
    worker.emit = emit
    await worker.read_history("chat")
    replies = [payload for kind, payload in emitted if kind == "history_reply"]
    assert [(r["source_message_id"], r["text"]) for r in replies] == [("m2", "在的"), ("m3", "[图片]")]
    assert replies[0] == {"cid": "chat", "source_message_id": "m2", "text": "在的", "source_time": replies[0]["source_time"]}
    assert abs(replies[0]["source_time"] - (now - 30)) < 1
    assert replies[1]["image_url"] == "https://img.alicdn.com/a.jpg"
    assert "takeover" not in [kind for kind, _ in emitted]


@pytest.mark.asyncio
async def test_new_chat_history_starts_from_message_floor_and_stops_at_page_limit(monkeypatch):
    """新会话按消息下限（保留期）补拉，不受会话下限（同步天数）截断；每个会话最多翻 10 页。"""
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid, worker.timezone = "A1", "seller", "UTC"
    now = time.time()
    worker.monitor_start, worker.message_floor = now - 3 * 86400, now - 30 * 86400
    worker.last_history_request = 0
    worker.positions, worker.checkpoints, worker.seen_sources = {}, {}, set()
    ingested, reports, pages = [], [], []

    async def no_sleep(seconds):
        pass

    async def request(frame):
        index = len(pages)
        pages.append(index)
        at = now - (5 + index) * 86400
        model = {"message": {"cid": "chat", "messageId": f"m{index}", "createAt": int(at * 1000),
                             "extension": {"senderUserId": "buyer"},
                             "content": {"contentType": 1, "text": {"text": "在吗"}}}}
        return {"code": 200, "body": {"hasMore": 1, "nextCursor": index + 1, "userMessageModels": [model]}}

    async def ingest(event, urgent=None):
        ingested.append(event["source_message_id"])

    async def emit(kind, payload, durable=False):
        reports.append((kind, payload))

    monkeypatch.setattr(account_worker.asyncio, "sleep", no_sleep)
    worker.client = SimpleNamespace(request=request)
    worker.ingest, worker.emit = ingest, emit
    assert await worker.read_history("chat") is False
    assert len(pages) == 10
    assert ingested == [f"m{i}" for i in range(10)]
    assert reports[-1] == ("sync", {"cid": "chat", "complete": False, "gap": "历史达到页数上限"})


def catchup_worker(monkeypatch, pages, sessions=(), config=None):
    """启动补拉发现用的账号进程：pages 为会话列表各次请求的回包，sessions 为 session.sync 的会话。"""
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.session = "A1", SimpleNamespace()
    worker.config = SimpleNamespace(raw=config or {})
    worker.monitor_start, worker.last_history_request = 1000, 0
    worker.reconnect_since = None
    worker.catchup_queue = []
    worker.positions, worker.checkpoints = {}, {}
    worker.http_lock = asyncio.Lock()
    worker.requests, worker.reports = [], []
    replies = iter(pages)

    async def request(frame):
        worker.requests.append(frame["body"])
        return next(replies)

    async def emit(kind, payload, durable=False):
        worker.reports.append((kind, payload))

    def fake_call(session, api, data, **kwargs):
        assert api == "mtop.taobao.idlemessage.pc.session.sync"
        return {"data": {"sessions": [{"session": {"sessionId": sid}, "message": {"summary": {"ts": ts}}}
                                      for sid, ts in sessions]}}

    worker.client, worker.emit = SimpleNamespace(request=request), emit
    monkeypatch.setattr(account_worker, "call", fake_call)
    return worker


def conversation_page(has_more, cursor, *chats):
    return {"code": 200, "body": {"hasMore": has_more, "nextCursor": cursor, "userConvs": [
        {"type": 1, "singleChatUserConversation": {"modifyTime": int(at * 1000),
                                                   "singleChatConversation": {"cid": f"{cid}@goofish"}}}
        for cid, at in chats]}}


@pytest.mark.asyncio
async def test_catchup_pages_chat_list_until_floor_and_skips_synced_chats(monkeypatch):
    """会话列表翻到同步起点之前即停；已同步到最后活跃时间的会话、列表里没有的旧已知会话都不补拉。"""
    worker = catchup_worker(monkeypatch, [
        conversation_page(1, 5, ("a", 2000), ("synced", 1500), ("b", 1800)),
        conversation_page(1, 4, ("c", 1200), ("too-old", 900)),
    ], sessions=[("system", 1_100_000), ("a", 1_999_000)])
    worker.positions = {"synced": 1500, "invalid": 1000}
    worker.checkpoints = {"synced": 1500, "invalid": 1000}
    await worker.catchup()
    assert worker.requests == [[9007199254740991, 50], [5, 50]]
    assert worker.catchup_queue == ["a", "b", "c", "system"]
    assert worker.catchup_stats == {"total": 4, "complete": 0, "gap": ""}
    assert worker.reports == []


@pytest.mark.asyncio
async def test_catchup_uses_newer_session_time_when_conversation_list_lags(monkeypatch):
    worker = catchup_worker(monkeypatch, [conversation_page(0, 0, ("chat", 1500), ("old", 1200))],
                            sessions=[("chat@goofish", 1_800_000), ("old", 1_100_000)])
    worker.checkpoints = {"chat": 1500, "old": 1200}
    await worker.catchup()
    assert worker.catchup_queue == ["chat"]


@pytest.mark.asyncio
async def test_recovery_checkpoint_covers_only_returned_history(monkeypatch):
    """查询历史时收到更新推送，列表下轮仍停在较早时间，也要继续补未覆盖的区间。"""
    now = int(time.time())
    worker = catchup_worker(monkeypatch, [conversation_page(0, 0, ("chat", now - 120))])
    worker.uid, worker.message_floor, worker.seen_sources = "seller", now - 3600, set()
    worker.checkpoints = {"chat": now - 600}
    worker.positions = {"chat": now - 90}
    worker.reconnect_since = now - 300
    model = {"message": {"cid": "chat", "messageId": "earlier", "createAt": (now - 120) * 1000,
                         "extension": {"senderUserId": "buyer"},
                         "content": {"contentType": 1, "text": {"text": "在吗"}}}}

    async def request(frame):
        return {"code": 200, "body": {"hasMore": 0, "userMessageModels": [model]}}

    listing, worker.client = worker.client, SimpleNamespace(request=request)
    assert await worker.read_history("chat", recovering=True)
    assert worker.checkpoints["chat"] == now - 120
    assert worker.reports[-1][1]["checkpoint"] == now - 120
    worker.client, worker.last_history_request = listing, 0
    worker.reconnect_since = now - 60
    await worker.catchup()
    assert worker.catchup_queue == ["chat"]


@pytest.mark.asyncio
async def test_catchup_keeps_discovered_chats_when_session_sync_times_out(monkeypatch):
    worker = catchup_worker(monkeypatch, [conversation_page(0, 0, ("buyer", 1800))])
    worker.reconnect_since = 1500

    def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(account_worker, "call", timeout)
    await worker.catchup()
    assert worker.catchup_queue == ["buyer"]
    assert "超时" in worker.catchup_stats["gap"]


@pytest.mark.asyncio
async def test_catchup_caps_queue_and_reports_when_nothing_is_due(monkeypatch):
    """超过补拉上限只排最近活跃的若干个并记缺口；没有待补会话时直接收尾提示。"""
    worker = catchup_worker(monkeypatch, [conversation_page(0, 0, ("a", 3000), ("b", 2000), ("c", 1500))],
                            config={"recovery": {"catchup_max_chats": 2}})
    await worker.catchup()
    assert worker.catchup_queue == ["a", "b"]
    assert worker.catchup_stats["gap"] == "待补会话 3 个超过上限 2 个"

    idle = catchup_worker(monkeypatch, [conversation_page(0, 0, ("old", 500))])
    await idle.catchup()
    assert idle.catchup_queue == [] and idle.reports == []


@pytest.mark.asyncio
async def test_catchup_backs_off_on_flow_control_then_falls_back_to_known_chats(monkeypatch):
    """会话列表被流控：退避重试两次仍失败则记缺口，并退回复查全部已知会话。"""
    monkeypatch.setattr(account_worker, "FLOW_CONTROL_BACKOFF", 0)
    limited = {"code": 200, "body": {"code": account_worker.FLOW_CONTROL_CODE}}
    worker = catchup_worker(monkeypatch, [limited, limited, limited])
    worker.positions = {"known": 1200}
    await worker.catchup()
    assert len(worker.requests) == 3
    assert worker.catchup_queue == ["known"]
    assert worker.catchup_stats["gap"] == "会话列表被流控"


class FakeStop:
    """记录等待秒数；第 stop_after 次等待时收到停止信号。"""

    def __init__(self, stop_after=None):
        self.waits, self.stop_after = [], stop_after

    def wait(self, seconds):
        self.waits.append(seconds)
        return len(self.waits) == self.stop_after


class FakeQueue:
    def __init__(self):
        self.items = []

    def put(self, item, block=True, timeout=None):
        self.items.append(item)


def failing_worker(monkeypatch, failures):
    """前 failures 次构造抛比特错误，记录每次收到的同步详情。"""
    details = []

    def build(config, key, commands, events, stop, initial):
        details.append(initial["bitbrowser_detail"])
        if len(details) <= failures:
            raise account_worker.BitBrowserError("timeout of 30000ms exceeded")
        return "worker"

    monkeypatch.setattr(account_worker, "Worker", build)
    monkeypatch.setattr(account_worker, "bound_uid", lambda paths: "uid-A1")
    return details


def test_bitbrowser_failure_on_load_reports_and_retries_instead_of_exiting(monkeypatch, tmp_path):
    details = failing_worker(monkeypatch, failures=2)
    events, stop = FakeQueue(), FakeStop()
    config = SimpleNamespace(root=tmp_path)
    worker = account_worker.build_worker(config, "A1", None, events, stop, {"bitbrowser_detail": {"id": "p1"}})
    assert worker == "worker"
    # 首次 1 分钟后重试，之后从 10 分钟起逐轮加长；重试不再复用同步交来的详情。
    assert stop.waits == [60, 600]
    assert details == [{"id": "p1"}, None, None]
    assert [e["payload"] for e in events.items] == [
        {"state": "AUTH_REQUIRED", "error": "timeout of 30000ms exceeded"}] * 2
    assert all(e["account"] == "A1" and e["uid"] == "uid-A1" and e["kind"] == "state" for e in events.items)


def test_load_retry_waits_grow_to_one_hour(monkeypatch, tmp_path):
    """比特限制窗口打开次数：装载失败 1 分钟后重试一次，之后间隔 10、20、40 分钟后固定每小时。"""
    failing_worker(monkeypatch, failures=6)
    stop = FakeStop()
    assert account_worker.build_worker(SimpleNamespace(root=tmp_path), "A1", None, FakeQueue(), stop,
                                       {"bitbrowser_detail": None}) == "worker"
    assert stop.waits == [60, 600, 1200, 2400, 3600, 3600]


def test_stop_during_load_retry_exits_quietly(monkeypatch, tmp_path):
    details = failing_worker(monkeypatch, failures=5)
    stop = FakeStop(stop_after=1)
    assert account_worker.build_worker(SimpleNamespace(root=tmp_path), "A1", None, FakeQueue(), stop,
                                       {"bitbrowser_detail": None}) is None
    assert len(details) == 1


def test_non_bitbrowser_load_errors_still_stop_the_worker(monkeypatch, tmp_path):
    def build(*args):
        raise ValueError("当前凭据身份与绑定不符或缺少签名 Token")

    monkeypatch.setattr(account_worker, "Worker", build)
    with pytest.raises(ValueError):
        account_worker.build_worker(SimpleNamespace(root=tmp_path), "A1", None, FakeQueue(), FakeStop(), {})


def test_worker_applies_configured_rate_limit(monkeypatch, tmp_path):
    config = SimpleNamespace(root=tmp_path, raw={"bridge": {"write_rpm_per_account": 12}, "app": {}})
    initialized = []

    def initialize(config, key):
        # 保留真实初始化的关键副作用，包括 Worker 构造时的第二次覆盖。
        initialized.append(key)
        monkeypatch.setenv("GOOFISH_WRITE_RPM", "1")

    monkeypatch.setenv("GOOFISH_WRITE_RPM", "1")
    monkeypatch.setattr(account_worker.Config, "load", lambda _: config)
    monkeypatch.setattr(account_worker, "initialize_account", initialize)
    monkeypatch.setattr(account_worker, "load_session", lambda *_: SimpleNamespace(unb="account"))
    monkeypatch.setattr(account_worker, "account_lock", lambda _: nullcontext())
    monkeypatch.setattr(account_worker, "configure_file_log", lambda *_: None)
    monkeypatch.setattr(account_worker.limiter, "STATE_PATH", tmp_path / "limiter.json")
    ticks = iter([100 + 5 * i for i in range(13)])
    monkeypatch.setattr(account_worker.limiter.time, "time", lambda: next(ticks))

    async def run(self):
        assert initialized == ["A1", "A1"]
        assert account_worker.limiter._rpm() == 12
        for _ in range(13):
            account_worker.limiter.check("message.write")

    monkeypatch.setattr(account_worker.Worker, "run", run)
    account_worker.worker_main("config.yaml", "A1", None, None, None,
                               {"positions": [], "monitor_start": 0, "message_floor": 0})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [("accept", "SERVER_ACCEPTED"), ("timeout", "UNKNOWN"),
                                            ("wrong-account", "FAILED"), ("expired", "EXPIRED")])
async def test_worker_send_stages(monkeypatch, mode, expected):
    sent, reports = [], []

    async def request(frame):
        sent.append(frame)
        payload = json.loads(base64.b64decode(frame["body"][0]["content"]["custom"]["data"]))
        assert payload["text"]["text"] == " 原文不改 "
        assert frame["body"][1]["actualReceivers"] == ["buyer@goofish", "account@goofish"]
        if mode == "timeout":
            raise TimeoutError
        return {"code": 200, "body": {"messageId": "server-id"}}

    async def emit(kind, payload, durable=False):
        reports.append((kind, payload, durable))

    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recent_sends = []
    worker.key, worker.uid = "A1", "account"
    worker.config, worker.paths = None, None
    worker.session = SimpleNamespace(unb="account")
    worker.http_lock = asyncio.Lock()
    worker.client = SimpleNamespace(reader=SimpleNamespace(done=lambda: False), request=request)
    worker.emit = emit
    monkeypatch.setattr(account_worker, "validate_uid", lambda *args: None)
    monkeypatch.setattr(account_worker.guard, "check", lambda: None)
    monkeypatch.setattr(account_worker.limiter, "check", lambda _: None)
    task = dict(task_id="task", account_key="A1", account_uid="other" if mode == "wrong-account" else "account",
                expires_at=time.time() + (-10 if mode == "expired" else 60), cid="chat", customer_uid="buyer",
                text=" 原文不改 ", request_id="request", client_uuid="uuid")
    await worker.send(task)
    assert reports[-1][1]["state"] == expected
    assert reports[-1][2] is True
    assert len(sent) == (1 if mode in {"accept", "timeout"} else 0)


@pytest.mark.asyncio
async def test_ipc_receipt_waits_for_main_process_commit():
    class EventQueue:
        def put(self, event, block, timeout):
            emitted.append(event)

    emitted = []
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recent_sends = []
    worker.events = EventQueue()
    worker.futures = {}
    worker.key, worker.uid = "A1", "account"
    task = asyncio.create_task(worker.emit("incoming", {"text": "测试"}, durable=True))
    for _ in range(100):
        if emitted:
            break
        await asyncio.sleep(0.01)
    assert emitted
    assert not task.done()
    worker.futures[emitted[0]["id"]].set_result(True)
    await task


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [
    ("accept", "SERVER_ACCEPTED"), ("upload-fail", "FAILED"),
    ("timeout", "UNKNOWN"), ("expires-during-upload", "EXPIRED"),
    ("disconnect-during-upload", "FAILED"), ("wrong-account", "FAILED"),
])
async def test_worker_image_send_stages(monkeypatch, mode, expected):
    sent, reports, uploads = [], [], []
    disconnected = False

    async def request(frame):
        sent.append(frame)
        custom = frame["body"][0]["content"]["custom"]
        assert custom["type"] == 2
        payload = json.loads(base64.b64decode(custom["data"]))
        assert payload == {"contentType": 2, "image": {"pics": [
            {"type": 0, "url": "https://img.alicdn.com/test.jpg", "width": 20, "height": 30}]}}
        assert frame["body"][1]["actualReceivers"] == ["buyer@goofish", "account@goofish"]
        if mode == "timeout":
            raise TimeoutError
        return {"code": 200, "body": {"messageId": "server-image"}}

    async def emit(kind, payload, durable=False):
        reports.append(payload)

    def prepare(config, session, task):
        nonlocal disconnected
        assert session is worker.session
        uploads.append(task)
        if mode == "upload-fail":
            raise account_worker.MediaError("闲鱼图片上传失败")
        if mode == "expires-during-upload":
            task["expires_at"] = 0
        if mode == "disconnect-during-upload":
            disconnected = True
        return {"url": "https://img.alicdn.com/test.jpg", "width": 20, "height": 30}

    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recent_sends = []
    worker.key, worker.uid = "A1", "account"
    worker.config, worker.paths = None, None
    worker.session = SimpleNamespace(unb="account")
    worker.http_lock = asyncio.Lock()
    worker.client = SimpleNamespace(reader=SimpleNamespace(done=lambda: disconnected), request=request)
    worker.emit = emit
    monkeypatch.setattr(account_worker, "prepare_image", prepare)
    monkeypatch.setattr(account_worker, "validate_uid", lambda *args: None)
    monkeypatch.setattr(account_worker.guard, "check", lambda: None)
    monkeypatch.setattr(account_worker.limiter, "check", lambda _: None)
    task = dict(task_id="image-task", account_key="A1", account_uid="other" if mode == "wrong-account" else "account",
                expires_at=time.time() + 60, cid="chat", customer_uid="buyer", text="[图片]",
                request_id="request", client_uuid="uuid", message_type="image", image_key="img-test")
    await worker.send(task)
    assert reports[-1]["state"] == expected
    assert len(sent) == (1 if mode in {"accept", "timeout"} else 0)
    assert len(uploads) == (0 if mode == "wrong-account" else 1)
    if mode == "upload-fail":
        assert reports[-1]["error"] == "闲鱼图片上传失败"


@pytest.mark.asyncio
async def test_order_card_and_session_activation_report_order_id():
    """订单号只上报给主进程记录，不触发发货；卡片与会话激活两个来源。"""
    from tests.test_bridge_messages import ORDER, activation

    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid, worker.timezone = "A1", "seller", "UTC"
    worker.pending_history, worker.seen_sources, worker.positions, worker.message_floor = {}, set(), {}, 0
    emitted = []

    async def emit(kind, payload, durable=False):
        emitted.append((kind, payload, durable))

    worker.emit = emit
    await worker.ingest({"cid": "chat", "source_message_id": "m1", "source_time": 1.0,
                         "order_id": ORDER, "item_id": "555"})
    await worker.ingest({"cid": "chat", "source_message_id": "m2", "source_time": 2.0})
    assert [e for e in emitted if e[0] == "session_order"] == [
        ("session_order", {"cid": "chat", "order_id": ORDER, "item_id": "555", "source": "card"}, True)]
    emitted.clear()
    raw = activation(title="耳机")
    raw["operation"]["sessionInfo"]["extensions"]["orderId"] = ORDER
    await worker.decoded(raw)
    assert emitted == [
        ("session_item", {"cid": "chat", "item_id": "1086704869812", "title": "耳机", "pic": ""}, True),
        ("session_order", {"cid": "chat", "order_id": ORDER, "item_id": "1086704869812", "source": "session"}, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected,error", [
    ("success", "DONE", ""),
    ("already", "DONE", ""),
    ("biz", "FAILED", "FAIL_BIZ_ORDER_STATUS 订单状态不允许发货"),
    ("status", "FAILED", "闲鱼拒绝发货，请核对订单号，确认订单为待发货且未退款后再试（ORDER_STATUS_ERROR）"),
    ("unconfirmed", "FAILED", "买家还没确认信息，暂时不能发货"),
    ("risk", "RISK", "触发风控，账号已暂停"),
    ("auth", "FAILED", "登录态失效（AuthRequiredError:FAIL_SYS_SESSION_EXPIRED），恢复后请重试"),
    ("network", "UNKNOWN", "ConnectionError，请到闲鱼核对是否已发货"),
    ("bad-json", "UNKNOWN", "JSONDecodeError，请到闲鱼核对是否已发货"),
    ("fuse", "FAILED", "风控熔断中，未发货"),
    ("rate", "FAILED", "发货过于频繁，请稍后重试"),
    ("wrong-account", "FAILED", "发货目标账号身份冲突"),
    ("bad-order", "FAILED", "订单号不合法"),
])
async def test_worker_consign_outcomes(monkeypatch, mode, expected, error):
    """无需物流发货只调用一次接口、不自动重试；风控暂停账号，结果不明记 UNKNOWN。"""
    import requests

    from goofish_cli.core import errors

    calls, reports, states = [], [], []

    def fake_call(session, api, data, **kwargs):
        calls.append((api, data, kwargs))
        if mode == "already":
            raise errors.GoofishError("x", raw={"ret": ["ORDER_ALREADY_DELIVERY::订单已发货"]})
        if mode == "biz":
            raise errors.GoofishError("x", raw={"ret": ["FAIL_BIZ_ORDER_STATUS::订单状态不允许发货"]})
        if mode == "status":
            raise errors.GoofishError("x", raw={"ret": ["ORDER_STATUS_ERROR::订单状态不正确"]})
        if mode == "unconfirmed":
            raise errors.GoofishError("x", raw={"ret": ["BUYER_CONFIRM_INFO::买家确认信息后才能发货"]})
        if mode == "risk":
            raise errors.RiskControlError("x", raw={"ret": ["FAIL_SYS_USER_VALIDATE::哎哟喂"]})
        if mode == "auth":
            raise errors.AuthRequiredError("[api] 登录态失效：FAIL_SYS_SESSION_EXPIRED::过期")
        if mode == "network":
            raise requests.ConnectionError("cookie=secret")
        if mode == "bad-json":
            raise requests.JSONDecodeError("x", "doc", 0)
        return {"ret": ["SUCCESS::调用成功"]}

    def guard_check():
        if mode == "fuse":
            raise errors.RiskControlError("熔断")

    def limiter_check(bucket):
        assert bucket == "order.consign"
        if mode == "rate":
            raise errors.RateLimitedError("限流")

    async def emit(kind, payload, durable=False):
        (reports if kind == "consign_result" else states).append((kind, payload, durable))

    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid = "A1", "account"
    worker.config, worker.paths = None, None
    worker.session = SimpleNamespace(unb="account")
    worker.http_lock = asyncio.Lock()
    worker.manual_pause, worker.auth_error = False, None
    worker.emit = emit
    monkeypatch.setattr(account_worker, "call", fake_call)
    monkeypatch.setattr(account_worker, "validate_uid", lambda *args: None)
    monkeypatch.setattr(account_worker.guard, "check", guard_check)
    monkeypatch.setattr(account_worker.guard, "trip", lambda *args: None)
    monkeypatch.setattr(account_worker.limiter, "check", limiter_check)
    task = dict(id="ship-1", account_key="A1", account_uid="other" if mode == "wrong-account" else "account",
                order_id="12a" if mode == "bad-order" else "1234567890123456789", trade_text="网盘链接")
    await worker.consign(task)
    assert reports == [("consign_result", {"shipment_id": "ship-1", "state": expected, "error": error,
                                           "note": "平台显示订单已发货" if mode == "already" else ""}, True)]
    attempted = mode not in {"fuse", "rate", "wrong-account", "bad-order"}
    assert calls == ([("mtop.taobao.idle.logistic.consign.dummy",
                       {"orderId": "1234567890123456789", "tradeText": "网盘链接", "picList": [], "newUnconsign": True},
                       {})] if attempted else [])
    assert worker.manual_pause is (mode == "risk")
    assert states == ([("state", {"state": "RISK_PAUSED", "error": "发货接口触发风控"}, False)] if mode == "risk" else [])
    assert (worker.auth_error is not None) is (mode == "auth")
    assert "secret" not in str(reports)


@pytest.mark.asyncio
async def test_local_image_task_without_feishu_key_is_sent(monkeypatch):
    sent, reports, prepared = [], [], []

    async def request(frame):
        sent.append(frame)
        return {"code": 200, "body": {"messageId": "server-image"}}

    async def emit(kind, payload, durable=False):
        reports.append(payload)

    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.recent_sends = []
    worker.key, worker.uid = "A1", "account"
    worker.config, worker.paths = None, None
    worker.session = SimpleNamespace(unb="account")
    worker.http_lock = asyncio.Lock()
    worker.client = SimpleNamespace(reader=SimpleNamespace(done=lambda: False), request=request)
    worker.emit = emit
    monkeypatch.setattr(account_worker, "prepare_image", lambda config, session, task: prepared.append(task) or
                        {"url": "https://img.alicdn.com/x.jpg", "width": 1, "height": 1})
    monkeypatch.setattr(account_worker, "validate_uid", lambda *args: None)
    monkeypatch.setattr(account_worker.guard, "check", lambda: None)
    monkeypatch.setattr(account_worker.limiter, "check", lambda _: None)
    task = dict(task_id="t", account_key="A1", account_uid="account", expires_at=time.time() + 60, cid="chat",
                customer_uid="buyer", text="[图片]", request_id="r", client_uuid="u", message_type="image",
                image_key="", image_source="local", image_ref="a" * 32 + ".png")
    await worker.send(task)
    assert reports[-1]["state"] == "SERVER_ACCEPTED" and len(sent) == 1 and prepared == [task]
    await worker.send({**task, "task_id": "t2", "image_ref": ""})
    assert reports[-1]["state"] == "FAILED" and "资源标识缺失" in reports[-1]["error"]


def avatar_worker(monkeypatch, responses):
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid, worker.session = "A1", "seller", object()
    worker.client, worker.manual_pause, worker.http_lock = object(), False, asyncio.Lock()
    worker.own_avatar_due = True
    worker.stop = SimpleNamespace(is_set=lambda: False)
    emitted, calls = [], []

    async def emit(kind, payload, durable=False):
        emitted.append((kind, payload, durable))

    def call(session, api, data):
        calls.append((api, data))
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    worker.emit = emit
    monkeypatch.setattr(account_worker, "call", call)
    return worker, emitted, calls


@pytest.mark.asyncio
async def test_avatar_loop_queries_own_shop_avatar_once(monkeypatch, tmp_path):
    """2026-11-24 用户要求聊天框显示本店真实头像：到期时查一次本店头像（self=true），连同闲鱼昵称上报；
    2026-11-26 起不再查买家头像，失败也不重试，下次启动再查。"""
    monkeypatch.setattr(account_worker.guard, "STATE_PATH", tmp_path / "circuit.json")
    head = {"data": {"module": {"base": {"avatar": {"avatar": "http://img.alicdn.com/shop.jpg"},
                                         "displayName": "本店昵称"}}}}
    worker, emitted, calls = avatar_worker(monkeypatch, [head])
    await asyncio.wait_for(worker.avatar_loop(), 2)
    assert calls == [("mtop.idle.web.user.page.head", {"self": True})]
    assert emitted == [("account_avatar", {"url": "https://img.alicdn.com/shop.jpg", "nickname": "本店昵称"}, False)]
    assert worker.own_avatar_due is False

    worker, emitted, calls = avatar_worker(monkeypatch, [account_worker.GoofishError("x")])
    await asyncio.wait_for(worker.avatar_loop(), 2)
    assert len(calls) == 1 and emitted == []


@pytest.mark.asyncio
async def test_avatar_loop_skips_when_stored_avatar_is_fresh(monkeypatch):
    worker, emitted, calls = avatar_worker(monkeypatch, [])
    worker.own_avatar_due = False
    await asyncio.wait_for(worker.avatar_loop(), 2)
    assert calls == [] and emitted == []


@pytest.mark.asyncio
async def test_own_avatar_risk_does_not_trip_account_breaker(monkeypatch, tmp_path):
    """2026-11-26 用户电脑：查头像遇 FAIL_SYS_USER_VALIDATE 经 guard.watch 写入账号熔断，随后回复失败、
    重启即风控暂停。头像不影响收发，风控只记日志，不写熔断；熔断中则不查。"""
    monkeypatch.setattr(account_worker.guard, "STATE_PATH", tmp_path / "circuit.json")
    worker, emitted, calls = avatar_worker(monkeypatch, [account_worker.RiskControlError("FAIL_SYS_USER_VALIDATE")])
    await asyncio.wait_for(worker.avatar_loop(), 2)
    assert emitted == [] and len(calls) == 1
    account_worker.guard.check()

    account_worker.guard.trip()
    worker, emitted, calls = avatar_worker(monkeypatch, [])
    await asyncio.wait_for(worker.avatar_loop(), 2)
    assert calls == [] and emitted == []


@pytest.mark.asyncio
async def test_avatar_loop_waits_until_online_for_own_avatar(monkeypatch):
    worker, emitted, calls = avatar_worker(monkeypatch, [])
    worker.own_avatar_due, worker.client = True, None
    ticks = iter([False, False] + [True] * 5)
    worker.stop = SimpleNamespace(is_set=lambda: next(ticks))
    sleep = asyncio.sleep
    monkeypatch.setattr(account_worker.asyncio, "sleep", lambda _: sleep(0))
    await worker.avatar_loop()
    assert calls == [] and worker.own_avatar_due is True
