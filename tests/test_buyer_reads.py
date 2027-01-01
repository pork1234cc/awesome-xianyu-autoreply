"""在临时工作台中验证发送者回执、历史补录和聊天框自动刷新。"""

import base64
import json
import queue
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect

from goofish_bridge.store import Store
from goofish_bridge.supervisor import handle_worker_event
from goofish_cli.core.ws import extract_push_messages
from tests import test_ui_copy
from tests.test_bridge_store import incoming
from tests.test_online_recovery import online_worker

web_server = test_ui_copy.web_server
browser = test_ui_copy.browser
page = test_ui_copy.page


def receipt(mid, cid="chat"):
    return {"1": mid, "2": 1, "3": 0, "4": f"{cid}@goofish", "5": 1, "6": str(int(time.time() * 1000))}


async def push(worker, data, kind=40103):
    encoded = base64.b64encode(json.dumps(data).encode()).decode()
    frame = {"body": {"syncPushPackage": {"data": [{"objectType": kind, "data": encoded}]}}}
    [decoded] = extract_push_messages(frame)
    await worker.decoded(decoded)


@pytest.fixture
def bridge(tmp_path):
    worker = online_worker()
    with closing(Store(tmp_path / "bridge.sqlite", feishu_enabled=False)) as store:
        store.bind_account("A1", "seller", "小店")
        store.bind_account("A2", "other", "其他店")
        store.state("A1", "ONLINE")
        channel = queue.Queue()

        async def emit(kind, payload, durable=False):
            assert durable
            handle_worker_event(store, dict(account=worker.key, uid=worker.uid, id="evt", kind=kind,
                                            payload=payload, durable=durable), {"A1": channel})
            assert channel.get_nowait() == {"kind": "committed", "id": "evt"}

        worker.emit = emit
        yield worker, store


async def test_sender_receipts_survive_early_arrival_replay_and_restart(bridge, tmp_path):
    worker, store = bridge
    store.ingest(incoming(uid="seller"))
    task = store.enqueue_local_reply("A1", "chat", "buyer", "回复", now=301)
    store.claim_reply("A1", "req", "uuid", now=302)
    store.record_app_reply("A1", "seller", "chat", "app", "补充", now=303)
    store.record_app_reply("A2", "other", "chat", "app", "其他店", now=303)
    store.record_app_reply("A1", "seller", "second", "else", "其他会话", now=303)
    before = store.list_chats()
    await push(worker, receipt("early"))
    await push(worker, {"1": [receipt("app"), receipt("app"), receipt("else"), receipt("msg1")]})
    assert store.list_chats() == before
    assert store.chat_transcript("A1", "chat", "buyer")[1]["state"] == "DISPATCHING"
    store.finish_reply(task["task_id"], "SERVER_ACCEPTED", "early")
    with closing(Store(tmp_path / "bridge.sqlite")) as db:
        messages = db.chat_transcript("A1", "chat", "buyer")
        assert [(m["source"], m["buyer_read"]) for m in messages] == [("", False), ("local", True), ("app", True)]
        assert messages[1]["state"] == "SERVER_ACCEPTED"
        assert not db.chat_transcript("A2", "chat", "buyer")[0]["buyer_read"]
        assert not db.chat_transcript("A1", "second", "buyer")[0]["buyer_read"]
        assert db.db.execute("SELECT count(*) FROM buyer_reads").fetchone()[0] == 4
        db.delete_account("A1")
        assert not db.db.execute("SELECT 1 FROM buyer_reads").fetchone()


async def test_reader_sync_and_bad_counts_cannot_mark_seller_messages(bridge):
    worker, store = bridge
    store.record_app_reply("A1", "seller", "chat", "own", "好的")
    store.mark_chat_read("A1", "seller", "chat")
    await push(worker, {"1": ["own"], "2": 2, "3": "chat@goofish", "4": 1, "5": "123"}, kind=40102)
    await push(worker, receipt("own"), kind=40104)
    for change in [{"1": ""}, {"1": []}, {"2": 0}, {"3": 1}, {"3": None}, {"3": False},
                   {"4": "@goofish"}, {"4": "chat@other@goofish"}, {"5": 2}]:
        await push(worker, receipt("own") | change)
    await push(worker, {"1": [None, {}, "own"]})
    assert store.chat_transcript("A1", "chat", "buyer")[0]["buyer_read"] is False
    assert not store.db.execute("SELECT 1 FROM buyer_reads").fetchone()
    assert worker.pending_history == {}


async def test_history_refreshes_counts_before_watermark_without_replaying_text(bridge):
    worker, store = bridge
    now = time.time()
    worker.positions["chat"] = now - 5
    models = []
    for mid, changes in [("older", {}), ("unread", {"unreadCount": 1}), ("off", {"msgReadStatusSetting": 2}),
                         ("missing", {"unreadCount": None}), ("wrong", {"cid": "other"}),
                         ("buyer", {"extension": {"senderUserId": "buyer"}})]:
        store.record_history_reply("A1", "seller", "chat", mid, mid, now - 60)
        models.append({"readStatus": 2, "message": {
            "cid": "chat", "messageId": mid, "createAt": int((now - 60) * 1000),
            "extension": {"senderUserId": "seller"}, "content": {"contentType": 1, "text": {"text": mid}},
            "receiverCount": 1, "unreadCount": 0, "msgReadStatusSetting": 1, **changes}})

    async def request(frame):
        assert frame["lwp"].endswith("listUserMessages")
        return {"code": 200, "body": {"hasMore": 0, "userMessageModels": models}}

    worker.client = SimpleNamespace(request=request)
    assert await worker.read_history("chat")
    rows = store.chat_transcript("A1", "chat", "buyer")
    assert [m["text"] for m in rows if m["buyer_read"]] == ["older"]
    assert len(rows) == len(models) and worker.seen_sources == set()
    assert store.purge_expired(now + 8 * 86400)["buyer_reads"] == 1


def test_open_chat_refreshes_buyer_read_without_changing_send_errors(page, tmp_path):
    with closing(Store(tmp_path / "bridge.sqlite")) as store:
        store.state("A1", "ONLINE")
        now = time.time()
        for i, state in enumerate(["SERVER_ACCEPTED", "FAILED", "UNKNOWN"]):
            at = now + 10 * i
            task = store.enqueue_local_reply("A1", "chat", "buyer", "相同文字", now=at)
            store.claim_reply("A1", f"req-{i}", f"uuid-{i}", now=at)
            store.finish_reply(task["task_id"], state, f"id-{i}")
        store.record_app_reply("A1", "uid-a", "chat", "phone", "手机回复", now=now + 30)
        page.locator(".ci-name").click()
        status = page.locator("#transcript .seller .meta")
        expect(status.first).to_contain_text("本地 · 已发送")
        page.locator("#reply-text").fill("未发出的草稿")
        store.record_buyer_reads("A1", "uid-a", [("chat", mid) for mid in ("id-0", "id-1", "id-2", "phone")])
        expect(status.first).to_contain_text("本地 · 已读", timeout=7000)
        expect(status.nth(1)).to_contain_text("发送失败")
        expect(status.nth(2)).to_contain_text("结果待确认")
        expect(status.last).to_contain_text("闲鱼 App 人工回复 · 已读")
        expect(page.locator("#reply-text")).to_have_value("未发出的草稿")
