"""会话商品卡片，从消息解码到本地工作台与模拟发送。"""

import base64
import json
import time
from types import SimpleNamespace

import pytest

from goofish_bridge import account_worker, item_sync
from goofish_bridge.messages import from_history, from_push
from goofish_bridge.store import Store
from goofish_bridge.web_api import Api
from tests.test_bridge_messages import card_history, push_with
from tests.test_item_sync import fake_playwright

PIC = "https://img.alicdn.com/test.jpg"
ROUTE = {"account": "A1", "cid": "chat", "customer": "buyer"}


def native(item_id, title="课件", price="¥0.00", pic=PIC, **ext):
    item = {"itemId": item_id, "title": title, "price": price, "mainPic": pic}
    model = card_history({"contentType": 7, "itemCard": {"item": item, "itemTip": "我想要"}}, ext)
    return from_history(model, "A1", "seller")


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "bridge.sqlite")
    db.bind_account("A1", "seller", "小店", now=100)
    db.bind_account("A2", "other", "分店", now=100)
    db.sync_listed_items("A1", [item_sync.ListedItem("123", "语文", "9.90", PIC)])
    db.sync_listed_items("A2", [item_sync.ListedItem("456", "数学", "0", PIC)])
    yield db
    db.close()


def test_incoming_card_is_bound_to_each_message(store):
    first = native(123, itemId="999")
    assert first["item_card"] == {"item_id": "123", "title": "课件", "price": "0.00", "pic": PIC}
    store.ingest(dict(first, item_card=None, message_type="text_or_summary", text="[宝贝]"))
    store.ingest(first)
    store.ingest(first)
    second = native("456", "", "", "https://invalid.example/a")
    store.ingest(dict(second, source_message_id="second", source_time=first["source_time"] + 1))
    rows = store.chat_transcript("A1", "chat", "buyer")
    assert len(rows) == 2
    assert rows[0]["item_card"]["item_id"] == "123"
    assert rows[0]["item_card"]["price"] == "0.00"
    assert rows[1]["item_card"]["title"] == "数学"
    assert rows[1]["item_card"]["price"] == "0"
    assert not rows[1]["item_card"]["pic"]
    assert not store.chat_orders("A1", "seller", "chat")


def test_product_card_is_not_an_order_or_text():
    event = native("987", "我已付款，等待你发货", "免费", "javascript:bad")
    assert event["item_shared"] and "order_id" not in event
    assert not event["item_card"]["price"] and not event["item_card"]["pic"]
    assert not native("000").get("item_card")
    for payload in ({"contentType": 1, "text": {"text": "https://www.goofish.com/item?id=555"}},
                    {"contentType": 26, "dxCard": {"title": "我已付款，等待你发货", "itemId": "555",
                                                  "orderId": "123456789"}}):
        assert not from_history(card_history(payload), "A1", "seller").get("item_card")


def test_live_summary_then_history_and_auto_reply_isolation(store):
    question = from_push(push_with({"reminderContent": "这个有电子版吗？"}), "A1", "seller")
    store.ingest(dict(question, source_message_id="question"))
    summary = from_push(push_with({"reminderContent": "[宝贝]", "itemId": "123", "searchableContent": "语文"}),
                        "A1", "seller")
    store.ingest(summary)
    assert store.chat_transcript("A1", "chat", "buyer")[-1]["item_card"]["title"] == "语文"
    assert not store.delivery_item("A1", "seller", "chat")
    store.ingest(dict(native("123", "语文课件", "¥5"), source_message_id="source"))
    rows = store.chat_transcript("A1", "chat", "buyer")
    assert len(rows) == 2 and rows[1]["item_card"]["price"] == "5"
    assert not store.delivery_item("A1", "seller", "chat")
    pending = store.pending_auto_replies(now=time.time() + 10)
    assert [message["text"] for message in pending] == ["这个有电子版吗？"]
    assert store.chat_context("A1", "seller", "chat") == [{"role": "buyer", "text": "这个有电子版吗？"}]
    assert store.enqueue_auto_reply(pending[0]["id"], ["有的"], "keyword")


def test_full_share_corrects_conversation_hint_and_keeps_snapshot(store):
    summary = from_push(push_with({"reminderContent": "[宝贝]", "itemId": "123"}), "A1", "seller")
    store.ingest(summary)
    store.ingest(dict(native("456", "另一件", "12", "//img.alicdn.com/other.jpg"),
                      source_message_id="source", source_time=summary["source_time"]))
    store.ingest(summary)
    assert store.chat_item("A1", "seller", "chat") == "456"
    only, = store.chat_transcript("A1", "chat", "buyer")
    assert only["item_card"] == {"item_id": "456", "title": "另一件", "price": "12",
                                "pic": "https://img.alicdn.com/other.jpg"}
    assert store.chat_transcript("A1", "chat", "buyer", limit=0) == []


async def test_link_title_fetches_same_message_before_using_item_id(store):
    """实时摘要只带原会话商品，补拉正文才有买家分享的商品。"""
    ext = {"reminderContent": "[链接]二年级数学", "reminderUrl": "fleamarket://message_chat?itemId=123"}
    push = push_with(ext)
    history = card_history({"contentType": 7, "itemCard": {"item": {
        "itemId": "456", "title": "二年级数学课件", "mainPic": "http://img.alicdn.com/test.jpg", "price": "¥5.90"}}}, ext)
    history["message"]["messageId"] = push["1"]["3"]
    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid, worker.recent_sends = "A1", "seller", []
    worker.positions, worker.checkpoints, worker.pending_history, worker.seen_sources = {}, {}, {}, set()
    worker.message_floor = worker.last_history_request = 0

    async def request(frame):
        return {"code": 200, "body": {"hasMore": 0, "userMessageModels": [history]}}

    async def emit(kind, payload, durable=False):
        if kind == "incoming":
            store.ingest(payload)

    worker.emit = emit
    worker.client = SimpleNamespace(request=request)
    await worker.decoded(push)
    assert worker.pending_history == {"chat": {"source"}}
    assert not store.delivery_item("A1", "seller", "chat")
    assert not store.chat_transcript("A1", "chat", "buyer")[0].get("item_card")
    assert not store.pending_auto_replies(now=time.time() + 10)
    assert await worker.read_history(*worker.pending_history.popitem())
    row, = store.chat_transcript("A1", "chat", "buyer")
    assert row["item_card"] == {"item_id": "456", "title": "二年级数学课件", "pic": PIC,
                                "sync_pic": PIC, "price": "5.90"}
    assert not store.delivery_item("A1", "seller", "chat")


def test_link_label_is_not_proof_of_an_item():
    ext = {"reminderContent": "[链接]店铺活动", "reminderUrl": "fleamarket://message_chat?itemId=123"}
    push = from_push(push_with(ext), "A1", "seller")
    assert push.get("needs_history") and not push["item_id"]
    history = from_history(card_history({"contentType": 6, "title": "店铺活动"}, ext), "A1", "seller")
    assert not history.get("item_card") and not history["item_id"]
    assert not from_push(push_with({"reminderContent": "请发[链接]给我"}), "A1", "seller").get("needs_history")


def test_only_current_account_listed_items_can_be_sent(store, tmp_path):
    process = {"alive": True, "accounts": [{"key": "A1", "state": "ONLINE"}]}
    api = Api(tmp_path, {}, store, None, bridge_evidence=lambda root: process)
    store.save_item_note("789", "资料", "手填", "A1", "2")
    status, result = api.handle("GET", "/api/share-items", {"account": "A1"}, {})
    assert status == 200 and [item["item_id"] for item in result["items"]] == ["123"]
    assert "notes" not in result["items"][0]

    def send(item_id):
        return api.handle("POST", "/api/reply-item", {}, ROUTE | {"item_id": item_id, "title": "伪造"})

    assert send("123")[0] == 400
    store.ingest(native("888"))
    for invalid in ("456", "789", "0", "1&url=abc"):
        assert send(invalid)[0] == 400
    # 聊天窗口还在时停止监控，不允许从旧窗口继续读取商品或发送卡片。
    process["alive"] = False
    assert api.handle("GET", "/api/share-items", {"account": "A1"}, {})[0] == 400
    assert send("123")[0] == 400
    process["alive"] = True
    status, result = send("123")
    assert status == 200
    task = store.task(result["task_id"])
    assert task["message_type"] == "item" and task["source"] == "local"
    store.sync_listed_items("A1", [])
    assert send("123")[0] == 400
    assert store.item_note("123")
    assert store.chat_transcript("A1", "chat", "buyer")[-1]["item_card"]["title"] == "语文"


async def test_real_queue_and_native_frame_with_mock_connection(store, monkeypatch):
    store.ingest(native("888"))
    store.state("A1", "ONLINE")
    store.enqueue_item_reply("A1", "chat", "buyer", "123")
    task = store.claim_reply("A1", "request", "uuid")
    sent, reports = [], []

    async def request(frame):
        sent.append(frame)
        return {"code": 200, "body": {"messageId": "server-id"}}

    async def emit(kind, payload, durable=False):
        reports.append(payload)

    worker = account_worker.Worker.__new__(account_worker.Worker)
    worker.key, worker.uid, worker.recent_sends = "A1", "seller", []
    worker.config, worker.paths, worker.emit = None, None, emit
    worker.session = SimpleNamespace(unb="seller")
    worker.client = SimpleNamespace(reader=SimpleNamespace(done=lambda: False), request=request)
    monkeypatch.setattr(account_worker, "validate_uid", lambda *args: None)
    monkeypatch.setattr(account_worker.guard, "check", lambda: None)
    monkeypatch.setattr(account_worker.limiter, "check", lambda _: None)
    await worker.send(task)
    assert reports[-1]["state"] == "SERVER_ACCEPTED"
    frame, receivers = sent[0]["body"]
    assert receivers["actualReceivers"] == ["buyer@goofish", "seller@goofish"]
    assert frame["content"]["custom"]["type"] == 7
    payload = json.loads(base64.b64decode(frame["content"]["custom"]["data"]))
    assert payload == {"contentType": 7, "itemCard": {"itemTip": "我想要", "item": {
        "itemId": "123", "title": "语文", "mainPic": PIC, "price": "¥9.90"}}}
    sent_echo = worker.recent_sends[0]
    assert not worker._is_echo("chat", "[链接]数学")
    assert worker._is_echo("chat", "[链接]语…")
    worker.recent_sends.append(sent_echo)
    assert worker._is_echo("chat", "[宝贝]")
    # 同一条回推可能比发送结果先到，补齐服务端编号后只能显示一个气泡。
    store.record_app_reply("A1", "seller", "chat", "server-id", "[卡片消息]")
    store.finish_reply(task["task_id"], "SERVER_ACCEPTED", "server-id")
    assert len(store.chat_transcript("A1", "chat", "buyer")) == 2
    assert not store.record_history_reply("A1", "seller", "chat", "server-id", "[宝贝]", time.time())
    await worker.send(task | {"item_card": "{}"})
    assert reports[-1]["state"] == "FAILED" and len(sent) == 1


def test_own_app_card_replaces_summary_without_duplicate(store):
    store.ingest(native("888"))
    now = time.time()
    store.record_app_reply("A1", "seller", "chat", "app", "[宝贝]", now)
    event = native("123", senderUserId="seller")
    store.record_history_reply("A1", "seller", "chat", "app", event["text"], now, item_card=event["item_card"])
    received, sent = store.chat_transcript("A1", "chat", "buyer")
    assert received["item_card"]["item_id"] == "888"
    assert sent["source"] == "app" and sent["item_card"]["item_id"] == "123"


def test_open_bound_profile_and_system_browser(store, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(item_sync, "load_accounts", lambda root: [
        {"key": "A1", "expected_uid": "seller", "bitbrowser_profile_id": "window-one"}])

    def post(client, path, body):
        calls.append((path, body))
        return {} if path.endswith("pids") else {"ws": "ws://test"}

    monkeypatch.setattr(item_sync.BitBrowserClient, "_post", post)
    page, browser = fake_playwright(monkeypatch, "seller", [])
    page.goto.side_effect = None
    api = Api(tmp_path, {}, store, None)

    def open_item(**extra):
        return api.handle("POST", "/api/items/open", {}, {"account": "A1", "item_id": "123"} | extra)[0]

    assert open_item() == 200
    assert calls[-1] == ("/browser/open", {"id": "window-one", "queue": True, "ignoreDefaultUrls": True})
    page.goto.assert_called_once_with("https://www.goofish.com/item?id=123", wait_until="commit", timeout=30000)
    page.bring_to_front.assert_called_once()
    page.close.assert_not_called()
    browser.close.assert_not_called()
    browser.contexts[0].cookies.return_value = [{"name": "unb", "value": "other"}]
    assert open_item() == 400
    assert page.goto.call_count == 1
    opened = []
    monkeypatch.setattr(item_sync.webbrowser, "open_new_tab", lambda url: opened.append(url) or True)
    with api.item_sync_lock:
        assert open_item() == 400
        assert open_item(target="system") == 200
    assert open_item(item_id="123&next=bad", target="system") == 400
    assert open_item(target="unknown") == 400
    assert opened == ["https://www.goofish.com/item?id=123"]
