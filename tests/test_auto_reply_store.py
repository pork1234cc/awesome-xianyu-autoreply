"""自动回复持久化：会话商品、静默合并、接管暂停、幂等入队、议价计数、上下文与商品缓存。"""

import time

import pytest

from goofish_bridge import store as store_module
from goofish_bridge.store import Store


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path / "bridge.sqlite")
    instance.bind_account("A1", "uid-a", "账号一", now=100)
    instance.bind_account("A2", "uid-b", "账号二", now=100)
    yield instance
    instance.close()


def incoming(store, source, text="在吗", received=1000, cid="chat", buyer="buyer", item="", offline=False,
             key="A1", uid="uid-a"):
    return store.ingest(dict(account_key=key, account_uid=uid, source_message_id=source, customer_uid=buyer,
                             cid=cid, text=text, source_time=received, received_at=received, parse_state="OK",
                             message_type="text_or_summary", item_id=item, offline=offline))


def decision(store, inbox_id):
    row = store.db.execute("SELECT decision,detail FROM auto_reply_log WHERE inbox_message_id=?",
                           (inbox_id,)).fetchone()
    return tuple(row) if row else None


def test_ingest_keeps_latest_item_per_chat(store):
    incoming(store, "m1", item="111")
    incoming(store, "m2", received=1001)
    assert store.chat_item("A1", "uid-a", "chat") == "111"
    incoming(store, "m3", received=1002, item="222")
    assert store.chat_item("A1", "uid-a", "chat") == "222"
    assert store.chat_item("A1", "uid-a", "other") == ""


def test_homepage_chat_enriched_after_summary_without_replacing_newer_item(store):
    incoming(store, "first")
    inbox = incoming(store, "share", "[宝贝]", received=1001)
    event = dict(account_key="A1", account_uid="uid-a", source_message_id="share", customer_uid="buyer",
                 cid="chat", text="耳机", source_time=1001, received_at=1002, parse_state="OK", offline=True,
                 message_type="card", item_id="555", item_title="耳机", item_pic="https://img.alicdn.com/p.jpg",
                 item_shared=True)
    assert store.ingest(event) is None
    assert store.db.execute("SELECT item_id FROM inbox_messages WHERE id=?", (inbox,)).fetchone()[0] == "555"
    assert store.chat_item("A1", "uid-a", "chat") == "555"
    assert store.list_chats()[0]["item_title"] == "耳机"
    assert store.item_pics(["555"])["555"]["pic"] == event["item_pic"]
    incoming(store, "new", item="666", received=1003)
    store.ingest(event)
    store.ingest(dict(event, source_message_id="old", source_time=999))
    assert store.chat_item("A1", "uid-a", "chat") == "666"


def test_shared_item_cannot_select_delivery_text_for_an_unrelated_order(store):
    store.save_item_note("555", "", title="耳机", delivery_text="发货说明", auto_ship=True)
    store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="share", customer_uid="buyer",
                      cid="chat", text="商品链接", source_time=1001, received_at=1002, parse_state="OK",
                      message_type="text", item_id="555", item_shared=True))
    assert store.list_chats()[0]["item_title"] == "耳机"
    paid_chat(store, "chat", "1000002", item="", at=1010)
    assert store.auto_ship_orders("A1", now=1020) == []


def test_session_item_is_recorded_and_message_item_overrides_title(store):
    store.set_chat_item("A1", "uid-a", "chat", "555", "  耳机 ", now=900)
    assert store.chat_item("A1", "uid-a", "chat") == "555"
    incoming(store, "m1")
    chat = store.list_chats()[0]
    assert (chat["item_id"], chat["item_title"]) == ("555", "耳机")
    incoming(store, "m2", received=1001, item="555")
    assert store.list_chats()[0]["item_title"] == "耳机"
    incoming(store, "m3", received=1002, item="666")
    assert (store.list_chats()[0]["item_id"], store.list_chats()[0]["item_title"]) == ("666", "")
    store.set_chat_item("A1", "uid-a", "chat", "777", "", now=1003)
    assert store.chat_item("A1", "uid-a", "chat") == "777"
    for bad in ("", "12a", "1" * 21, None):
        with pytest.raises(ValueError, match="商品 ID"):
            store.set_chat_item("A1", "uid-a", "chat", bad)


def test_session_item_pic_is_recorded_per_item_and_not_cleared_by_empty_values(store):
    """主图按商品记录：空主图或空标题不覆盖已有值，换会话或换账号进入同一商品共用一条。"""
    pic = "https://img.alicdn.com/bao/a.jpg"
    store.set_chat_item("A1", "uid-a", "chat", "555", "耳机", pic, now=900)
    assert store.item_pics(["555"]) == {"555": {"pic": pic, "title": "耳机"}}
    store.set_chat_item("A2", "uid-b", "other", "555", "", "", now=901)
    store.set_chat_item("A1", "uid-a", "chat", "555", "新标题", "", now=902)
    assert store.item_pics(["555", "", None, "404"]) == {"555": {"pic": pic, "title": "新标题"}}
    store.set_chat_item("A1", "uid-a", "chat", "666", "", "", now=903)
    store.set_chat_item("A1", "uid-a", "chat", "777", "", "javascript:x", now=904)
    assert store.item_pics(["666", "777"]) == {}
    assert store.item_pics([]) == {}


def test_pending_waits_quiet_period_and_supersedes_earlier_messages(store):
    first = incoming(store, "m1", "在吗", received=1000)
    second = incoming(store, "m2", "包邮吗", received=1002)
    assert store.pending_auto_replies(now=1004) == []
    assert decision(store, first) == ("skipped", "SUPERSEDED")
    ready = store.pending_auto_replies(now=1007)
    assert [row["id"] for row in ready] == [second]
    # 未决策前重复查询结果不变，由调度方入队或跳过后才会消失。
    assert [row["id"] for row in store.pending_auto_replies(now=1008)] == [second]
    store.skip_auto_reply(second, "UNSUPPORTED_TYPE", now=1008)
    assert store.pending_auto_replies(now=1009) == []


def test_pending_ignores_history_and_marks_stale(store):
    history = incoming(store, "h1", received=1000, offline=True)
    stale = incoming(store, "s1", received=1000, cid="old")
    live = incoming(store, "l1", received=1400, cid="new")
    assert [row["id"] for row in store.pending_auto_replies(now=1410)] == [live]
    assert decision(store, stale) == ("skipped", "STALE")
    assert decision(store, history) is None


@pytest.mark.parametrize("already_queued", [True, False])
def test_late_online_history_never_replaces_newer_question(store, already_queued):
    live = incoming(store, "newer", "什么时候发货", received=1000)
    if already_queued:
        assert store.enqueue_auto_reply(live, ["今天发"], "keyword", now=1006)
    missed = store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="missed",
                               customer_uid="buyer", cid="chat", text="在吗", source_time=990,
                               received_at=1045, parse_state="OK", message_type="text", offline=True))
    assert store.list_chats()[0]["last_text"] == "什么时候发货"
    if not already_queued:
        assert [r["id"] for r in store.pending_auto_replies(now=1055)] == [live]
        assert store.enqueue_auto_reply(live, ["今天发"], "keyword", now=1055)
    assert store.enqueue_auto_reply(missed, ["在的"], "keyword", now=1056) == []
    assert decision(store, missed) == ("skipped", "SUPERSEDED")
    assert store.db.execute("SELECT count(*) FROM reply_tasks").fetchone()[0] == 1


def test_online_recovery_respects_manual_reply_after_original_message(store):
    store.mark_manual("A1", "uid-a", "chat", "人工回复", now=1000)
    missed = store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="missed",
                               customer_uid="buyer", cid="chat", text="在吗", source_time=990,
                               received_at=1045, parse_state="OK", message_type="text", offline=True))
    assert store.pending_auto_replies(now=1110, human_wait=60) == []
    assert decision(store, missed) == ("skipped", "HUMAN_REPLIED")


def test_pending_includes_fresh_history_after_bind(store):
    """轻量通知只能靠补拉拿到正文：接入后 5 分钟内发出的补拉消息照常自动回复，接入前历史与积压不回复。"""
    before_bind = store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="b1", customer_uid="buyer",
                                    cid="pre", text="在吗", source_time=90, received_at=1000, parse_state="OK",
                                    message_type="text", offline=True))
    backlog = store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="k1", customer_uid="buyer",
                                cid="backlog", text="在吗", source_time=600, received_at=1000, parse_state="OK",
                                message_type="text", offline=True))
    fresh = store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="f1", customer_uid="buyer",
                              cid="fresh", text="包邮吗", source_time=990, received_at=1000, parse_state="OK",
                              message_type="text", offline=True))
    assert [row["id"] for row in store.pending_auto_replies(now=1010)] == [fresh]
    assert decision(store, before_bind) is None
    assert decision(store, backlog) is None


def test_chats_and_accounts_are_independent(store):
    a = incoming(store, "a", cid="c1")
    b = incoming(store, "b", cid="c2")
    c = incoming(store, "c", cid="c1", key="A2", uid="uid-b")
    assert {row["id"] for row in store.pending_auto_replies(now=1010)} == {a, b, c}


def test_enqueue_creates_ordered_auto_tasks_once(store):
    inbox = incoming(store, "m1")
    tasks = store.enqueue_auto_reply(inbox, ["第一段", "第二段"], "keyword", rule_id="r1", ttl=600, now=1010)
    rows = [store.task(task) for task in tasks]
    assert [r["text"] for r in rows] == ["第一段", "第二段"]
    assert {r["source"] for r in rows} == {"auto"} and {r["state"] for r in rows} == {"QUEUED"}
    assert rows[0]["feishu_reply_message_id"] == f"auto:{inbox}:0"
    assert rows[0]["inbox_message_id"] == inbox and rows[0]["expires_at"] == 1610
    assert decision(store, inbox) == ("keyword", "")
    assert store.enqueue_auto_reply(inbox, ["重复"], "keyword", now=1011) == []
    store.state("A1", "ONLINE")
    assert store.claim_reply("A1", "req", "uuid", now=1012)["text"] == "第一段"


def test_enqueue_respects_pause_and_resume(store):
    first = incoming(store, "m1")
    store.pause_chat("A1", "uid-a", "chat", "App 人工回复", now=1000)
    assert store.chat_paused("A1", "uid-a", "chat", now=2799)
    assert store.enqueue_auto_reply(first, ["答"], "ai", now=1010) == []
    assert decision(store, first) == ("skipped", "PAUSED")
    store.resume_chat("A1", "uid-a", "chat")
    assert not store.chat_paused("A1", "uid-a", "chat", now=1011)
    second = incoming(store, "m2", received=1020)
    assert len(store.enqueue_auto_reply(second, ["答"], "ai", now=1030)) == 1


def test_close_chat_until_reopened(store):
    first = incoming(store, "m1")
    store.pause_chat("A1", "uid-a", "chat", "关闭", now=1000, forever=True)
    # 一直关闭：远超最长限时暂停（7 天）仍不恢复，再点限时暂停也不缩短。
    store.pause_chat("A1", "uid-a", "chat", "短", now=1000, seconds=60)
    assert store.chat_paused("A1", "uid-a", "chat", now=1000 + 10 * 365 * 86400)
    assert store.enqueue_auto_reply(first, ["答"], "ai", now=1010) == []
    assert decision(store, first) == ("skipped", "PAUSED")
    store.resume_chat("A1", "uid-a", "chat")
    assert not store.chat_paused("A1", "uid-a", "chat", now=1011)


def test_pause_keeps_later_deadline(store):
    store.pause_chat("A1", "uid-a", "chat", "长", now=1000, seconds=3600)
    store.pause_chat("A1", "uid-a", "chat", "短", now=1000, seconds=60)
    assert store.chat_paused("A1", "uid-a", "chat", now=4000)


def test_enqueue_skips_when_newer_message_arrived(store):
    first = incoming(store, "m1", received=1000)
    incoming(store, "m2", received=1001)
    assert store.enqueue_auto_reply(first, ["答"], "ai", now=1010) == []
    assert decision(store, first) == ("skipped", "SUPERSEDED")


def test_empty_segments_log_silent_match(store):
    inbox = incoming(store, "m1")
    assert store.enqueue_auto_reply(inbox, [], "keyword", rule_id="r9", now=1010) == []
    assert decision(store, inbox) == ("keyword", "命中但不回复")


def test_default_and_bargain_bookkeeping(store):
    first = incoming(store, "m1", received=1000)
    store.enqueue_auto_reply(first, ["默认"], "default", now=1010)
    assert store.default_reply_used("A1", "uid-a", "chat")
    second = incoming(store, "m2", received=1020)
    store.enqueue_auto_reply(second, ["别砍了"], "ai", bargain_round=2, now=1030)
    third = incoming(store, "m3", received=1040)
    store.enqueue_auto_reply(third, ["最低价"], "bargain_limit", bargain_round=1, now=1050)
    assert store.bargain_count("A1", "uid-a", "chat") == 2


@pytest.mark.parametrize(("segments", "kind"), [(["好"], "manual"), ([" "], "ai"), (["长" * 2001], "ai")])
def test_enqueue_rejects_invalid_input(store, segments, kind):
    inbox = incoming(store, "m1")
    with pytest.raises(ValueError):
        store.enqueue_auto_reply(inbox, segments, kind, now=1010)
    with pytest.raises(ValueError, match="不存在"):
        store.enqueue_auto_reply("missing", ["好"], "ai", now=1010)


def test_feishu_manual_reply_marks_human_priority_without_pausing(store):
    incoming(store, "m1")
    store.db.execute("UPDATE feishu_cards SET message_id='card-1'")
    task = store.receive_card_reply({"message_id": "f1", "card_message_id": "card-1", "text": "人工回复",
                                     "create_time": 1000}, now=1000)
    assert task["state"] == "QUEUED" and task["source"] == "feishu"
    assert not store.chat_paused("A1", "uid-a", "chat", now=1001)
    state = store._chat_state("A1", "uid-a", "chat")
    assert (state["manual_at"], state["manual_reason"]) == (1000, "飞书人工回复")


def test_human_priority_waits_then_hands_over(store):
    # 人工回复过的会话：买家新消息等 human_wait 秒，期间有人工回复则不自动回复，否则交给自动回复；没有期限。
    store.mark_manual("A1", "uid-a", "chat", "闲鱼App人工回复", now=1000)
    later = incoming(store, "m1", "还在吗", received=5000)
    assert store.pending_auto_replies(now=5010, human_wait=60) == []
    assert [row["id"] for row in store.pending_auto_replies(now=5060, human_wait=60)] == [later]
    other = incoming(store, "o1", "在吗", received=5000, cid="other")
    assert [row["id"] for row in store.pending_auto_replies(now=5006, human_wait=60)] == [other]


def test_human_reply_within_wait_skips_auto_reply(store):
    store.mark_manual("A1", "uid-a", "chat", "闲鱼App人工回复", now=1000)
    first = incoming(store, "m1", "还在吗", received=2000)
    store.mark_manual("A1", "uid-a", "chat", "闲鱼App人工回复", now=2030)
    assert store.pending_auto_replies(now=2100, human_wait=60) == []
    assert decision(store, first) == ("skipped", "HUMAN_REPLIED")


def test_enqueue_rechecks_human_reply_during_generation(store):
    first = incoming(store, "m1", "这个怎么用", received=1000)
    store.mark_manual("A1", "uid-a", "chat", "本地界面人工回复", now=1003)
    assert store.enqueue_auto_reply(first, ["AI 回答"], "ai", now=1008) == []
    assert decision(store, first) == ("skipped", "HUMAN_REPLIED")


def test_resume_clears_human_priority(store):
    store.mark_manual("A1", "uid-a", "chat", "闲鱼App人工回复", now=1000)
    store.resume_chat("A1", "uid-a", "chat", now=1100)
    inbox = incoming(store, "m1", received=2000)
    assert [row["id"] for row in store.pending_auto_replies(now=2006, human_wait=60)] == [inbox]


def test_chat_context_merges_buyer_and_accepted_replies(store):
    first = incoming(store, "m1", "在吗", received=1000)
    [task] = store.enqueue_auto_reply(first, ["在的"], "keyword", now=1001)
    store.state("A1", "ONLINE")
    store.claim_reply("A1", "req", "uuid", now=1002)
    store.finish_reply(task, "SERVER_ACCEPTED", "server-1")
    incoming(store, "m2", "包邮吗", received=1010)
    unsent = incoming(store, "m3", "还在吗", received=1020)
    store.enqueue_auto_reply(unsent, ["未发送"], "keyword", now=1021)
    assert store.chat_context("A1", "uid-a", "chat") == [
        {"role": "buyer", "text": "在吗"}, {"role": "seller", "text": "在的"},
        {"role": "buyer", "text": "包邮吗"}, {"role": "buyer", "text": "还在吗"}]
    assert store.chat_context("A1", "uid-a", "chat", limit=1) == [{"role": "buyer", "text": "还在吗"}]
    assert store.chat_context("A1", "uid-a", "chat", limit=0) == []


def test_chat_context_skips_notices_and_messages_before_since(store):
    first = incoming(store, "m1", "能同时管理几个店铺", received=1000)
    [task] = store.enqueue_auto_reply(first, ["我确认一下"], "ai", now=1001)
    store.state("A1", "ONLINE")
    store.claim_reply("A1", "req", "uuid", now=1002)
    store.finish_reply(task, "SERVER_ACCEPTED", "server-1")
    incoming(store, "m2", "[不想宝贝被砍价?设置不砍价回复  ]", received=3000)
    incoming(store, "m3", "能便宜点吗", received=3001)
    assert store.chat_context("A1", "uid-a", "chat", since=2000) == [{"role": "buyer", "text": "能便宜点吗"}]
    assert {"role": "seller", "text": "我确认一下"} in store.chat_context("A1", "uid-a", "chat")
    assert all(not row["text"].startswith("[") for row in store.chat_context("A1", "uid-a", "chat"))


def test_loop_guard_limits_only_repeated_same_text(store):
    assert store_module.AUTO_LOOP_LIMIT == 8 and store_module.AUTO_LOOP_WINDOW == 600
    for n in range(store_module.AUTO_LOOP_LIMIT):
        inbox = incoming(store, f"m{n}", "[系统提示]", received=1000 + n * 10)
        assert store.enqueue_auto_reply(inbox, ["好", "的"], "ai", now=1001 + n * 10)
    extra = incoming(store, "extra", "[系统提示]", received=1100)
    assert store.enqueue_auto_reply(extra, ["好"], "keyword", now=1101) == []
    assert decision(store, extra) == ("skipped", "LOOP_GUARD")
    # 只跳过这一条，不暂停会话；不同内容照常回复。
    assert not store.chat_paused("A1", "uid-a", "chat", now=1102)
    different = incoming(store, "d1", "包邮吗", received=1110)
    assert store.enqueue_auto_reply(different, ["包邮"], "keyword", now=1111)


def test_different_texts_are_not_limited(store):
    for n in range(store_module.AUTO_LOOP_LIMIT + 4):
        inbox = incoming(store, f"m{n}", f"问题{n}", received=1000 + n * 10)
        assert store.enqueue_auto_reply(inbox, ["好"], "ai", now=1001 + n * 10)


def test_loop_guard_ignores_replies_outside_window(store):
    for n in range(store_module.AUTO_LOOP_LIMIT):
        inbox = incoming(store, f"m{n}", received=1000 + n)
        store.enqueue_auto_reply(inbox, ["好"], "ai", now=1000 + n)
    later = incoming(store, "later", received=1000 + store_module.AUTO_LOOP_WINDOW + 10)
    assert store.enqueue_auto_reply(later, ["好"], "ai", now=1000 + store_module.AUTO_LOOP_WINDOW + 10)


def test_new_columns_are_added_to_existing_database(tmp_path):
    path = tmp_path / "old.sqlite"
    first = Store(path)
    first.db.executescript("""
      CREATE TABLE tmp AS SELECT * FROM reply_tasks; DROP TABLE reply_tasks;
      CREATE TABLE reply_tasks (task_id TEXT PRIMARY KEY, feishu_reply_message_id TEXT UNIQUE NOT NULL,
        event_id TEXT NOT NULL, account_key TEXT NOT NULL, account_uid TEXT NOT NULL, cid TEXT NOT NULL,
        customer_uid TEXT NOT NULL, text TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
        state TEXT NOT NULL, request_id TEXT, client_uuid TEXT, server_message_id TEXT,
        error TEXT NOT NULL DEFAULT '', card_key TEXT, message_type TEXT NOT NULL DEFAULT 'text',
        image_key TEXT NOT NULL DEFAULT '');
      DROP TABLE tmp;""")
    first.close()
    second = Store(path)
    columns = {row[1] for row in second.db.execute("PRAGMA table_info(reply_tasks)")}
    assert {"source", "inbox_message_id"} <= columns
    second.close()
    third = Store(path)
    third.db.executescript("""
      DROP TABLE chat_state;
      CREATE TABLE chat_state (account_key TEXT NOT NULL, account_uid TEXT NOT NULL, cid TEXT NOT NULL,
        item_id TEXT NOT NULL DEFAULT '', bargain_count INTEGER NOT NULL DEFAULT 0,
        paused_until REAL NOT NULL DEFAULT 0, pause_reason TEXT NOT NULL DEFAULT '',
        updated_at REAL NOT NULL, PRIMARY KEY(account_key,account_uid,cid));""")
    third.close()
    second = Store(path)
    assert {"manual_at", "manual_reason"} <= {row[1] for row in second.db.execute("PRAGMA table_info(chat_state)")}
    assert second.db.execute("PRAGMA user_version").fetchone()[0] == 4
    second.close()


def test_customer_note_only_follows_the_target_chat(store, tmp_path):
    incoming(store, "m1")
    incoming(store, "m2", cid="other")
    incoming(store, "m3", cid="third", buyer="second")
    incoming(store, "m4", key="A2", uid="uid-b")
    store.save_customer_note("A1", "uid-a", "chat", "buyer", "blue", "周五跟进")
    # 另开连接确认已落盘，同一买家的另一会话、其他买家和店铺都不受影响。
    reader = Store(tmp_path / "bridge.sqlite")
    try:
        assert {(c["account_key"], c["cid"]): (c["customer_flag"], c["customer_note"])
                for c in reader.list_chats()} == {
            ("A1", "chat"): ("blue", "周五跟进"), ("A1", "other"): ("", ""),
            ("A1", "third"): ("", ""), ("A2", "chat"): ("", ""),
        }
    finally:
        reader.close()
    # 清理过期消息后，只有原会话再次出现时恢复标记。
    store.purge_expired(now=1000 + 100 * 86400)
    assert not store.list_chats()
    incoming(store, "m5", cid="returning", received=1001 + 100 * 86400)
    incoming(store, "m6", received=1002 + 100 * 86400)
    assert {c["cid"]: c["customer_note"] for c in store.list_chats()} == {
        "chat": "周五跟进", "returning": "",
    }
    store.delete_account("A1")
    assert not store.db.execute("SELECT 1 FROM chat_notes").fetchone()


def test_legacy_notes_split_once_and_never_restore_deleted_notes(store, tmp_path):
    incoming(store, "m1")
    incoming(store, "m2", cid="other")
    incoming(store, "m3", cid="other")
    incoming(store, "m4", key="A2", uid="uid-b")
    store.db.executescript("""
      CREATE TABLE IF NOT EXISTS customer_notes (
        account_key TEXT NOT NULL REFERENCES accounts(account_key) ON DELETE CASCADE,
        account_uid TEXT NOT NULL, customer_uid TEXT NOT NULL, flag TEXT NOT NULL, note TEXT NOT NULL,
        PRIMARY KEY(account_key,account_uid,customer_uid));
      INSERT INTO customer_notes VALUES('A1','uid-a','buyer','blue','旧备注');
      INSERT INTO customer_notes VALUES('A1','uid-a','absent','red','已过期');
    """)
    upgraded = Store(tmp_path / "bridge.sqlite")
    try:
        assert {c["cid"]: c["customer_note"] for c in upgraded.list_chats("A1")} == {
            "chat": "旧备注", "other": "旧备注",
        }
        assert not upgraded.list_chats("A2")[0]["customer_note"]
        upgraded.save_customer_note("A1", "uid-a", "other", "buyer", "green", "独立跟进")
        upgraded.save_customer_note("A1", "uid-a", "chat", "buyer", "", "")
        incoming(upgraded, "m5", cid="new")
        incoming(upgraded, "m6", cid="back", buyer="absent")
    finally:
        upgraded.close()
    reopened = Store(tmp_path / "bridge.sqlite")
    try:
        assert {c["cid"]: (c["customer_flag"], c["customer_note"]) for c in reopened.list_chats("A1")} == {
            "chat": ("", ""), "other": ("green", "独立跟进"), "new": ("", ""), "back": ("", ""),
        }
    finally:
        reopened.close()


def test_list_chats_shows_latest_message_pause_and_decision(store):
    first = incoming(store, "m1", "在吗", received=1000, item="777")
    store.enqueue_auto_reply(first, ["在的"], "keyword", now=1001)
    incoming(store, "m2", "别的会话", received=1010, cid="other", key="A2", uid="uid-b")
    store.pause_chat("A1", "uid-a", "chat", "测试", now=1002)
    chats = store.list_chats()
    assert [(c["account_key"], c["cid"]) for c in chats] == [("A2", "other"), ("A1", "chat")]
    a1 = chats[1]
    assert (a1["account_name"], a1["last_text"], a1["item_id"], a1["decision"]) == ("账号一", "在吗", "777", "keyword")
    assert a1["paused_until"] == 2802 and a1["pause_reason"] == "测试" and a1["manual_at"] == 0
    assert [c["cid"] for c in store.list_chats("A1")] == ["chat"]
    assert len(store.list_chats(limit=1)) == 1


def test_list_chats_preview_shows_latest_message_from_either_side(store):
    """2026-11-24 用户要求：会话列表预览显示会话最新一条消息（不分买家卖家），我方消息加“我：”，时间和排序随之。

    我方只算发送成功的回复与闲鱼 App 回复；排队、失败的不算。"""
    store.state("A1", "ONLINE")
    sent = incoming(store, "m1", "在吗", received=1000, cid="sent")
    [task] = store.enqueue_auto_reply(sent, ["在的"], "keyword", now=1001)
    store.claim_reply("A1", "req-1", "uuid-1", now=1002)
    store.finish_reply(task, "SERVER_ACCEPTED", "server-1")
    failed = incoming(store, "m2", "包邮吗", received=1003, cid="failed")
    [task] = store.enqueue_auto_reply(failed, ["包邮"], "keyword", now=1004)
    store.claim_reply("A1", "req-2", "uuid-2", now=1005)
    store.finish_reply(task, "FAILED", error="断线")
    incoming(store, "m3", "还有货吗", received=1006, cid="app")
    store.record_app_reply("A1", "uid-a", "app", "own-1", "有的", now=1020)
    incoming(store, "m4", "看看图", received=1008, cid="image")
    image = store.enqueue_image_reply("A1", "image", "buyer", "local", "pic-1", now=1009)
    store.db.execute("UPDATE reply_tasks SET state='SERVER_ACCEPTED' WHERE task_id=?", (image["task_id"],))
    # 补拉的历史：买家消息按服务器时间与我方历史回复比较。
    incoming(store, "m5", "好的谢谢", received=1100, cid="history", offline=True)
    store.db.execute("UPDATE inbox_messages SET source_time=900 WHERE source_message_id='m5'")
    store.record_history_reply("A1", "uid-a", "history", "own-2", "不客气", source_time=950, now=1100)
    chats = store.list_chats()
    assert [(c["cid"], c["last_text"], c["last_at"]) for c in chats] == [
        ("app", "我：有的", 1020), ("image", "我：[图片]", 1009), ("failed", "包邮吗", 1003),
        ("sent", "我：在的", 1001), ("history", "我：不客气", 950)]
    # 买家再发消息，预览回到买家消息。
    incoming(store, "m6", "那我拍了", received=1030, cid="sent")
    assert (store.list_chats()[0]["cid"], store.list_chats()[0]["last_text"]) == ("sent", "那我拍了")


def test_transcript_merges_buyer_decisions_and_all_reply_sources(store):
    first = incoming(store, "m1", "在吗", received=1000)
    store.enqueue_auto_reply(first, ["在的"], "keyword", now=1001)
    store.enqueue_local_reply("A1", "chat", "buyer", "人工补充", now=1002)
    rows = store.chat_transcript("A1", "chat", "buyer")
    assert [(r["role"], r["text"], r["source"], r["decision"]) for r in rows] == [
        ("buyer", "在吗", "", "keyword"), ("seller", "在的", "auto", ""), ("seller", "人工补充", "local", "")]
    assert store.chat_transcript("A1", "chat", "buyer", limit=1)[0]["text"] == "人工补充"


def test_app_reply_is_shown_in_transcript_and_ai_context(store):
    """本人在闲鱼 App 发的回复：进入人工优先，同时在界面聊天记录与 AI 上下文中可见。"""
    incoming(store, "m1", "包邮吗", received=1000)
    assert store.record_app_reply("A1", "uid-a", "chat", "own-1", "包邮的", now=1005) is True
    assert store.record_app_reply("A1", "uid-a", "chat", "own-1", "包邮的", now=1006) is False
    store.record_app_reply("A1", "uid-a", "chat", "own-2", "[图片]", now=1007)
    store.record_app_reply("A1", "uid-a", "other", "own-3", "别的会话", now=1008)
    state = store._chat_state("A1", "uid-a", "chat")
    assert (state["manual_at"], state["manual_reason"]) == (1007, "闲鱼App人工回复")
    rows = store.chat_transcript("A1", "chat", "buyer")
    assert [(r["role"], r["text"], r["source"], r["at"]) for r in rows] == [
        ("buyer", "包邮吗", "", 1000), ("seller", "包邮的", "app", 1005), ("seller", "[图片]", "app", 1007)]
    assert store.chat_context("A1", "uid-a", "chat") == [
        {"role": "buyer", "text": "包邮吗"}, {"role": "seller", "text": "包邮的"}]
    assert store.record_app_reply("A1", "uid-a", "chat", "own-4", "长" * 3000, now=1009) is True
    assert len(store.chat_transcript("A1", "chat", "buyer")[-1]["text"]) == 2000


def test_history_reply_is_shown_in_order_without_manual_priority(store):
    """补拉历史中本人发的消息：按消息时间与买家消息交替显示，不标人工优先；本程序已发出的按服务端 ID 跳过。"""
    first = incoming(store, "m1", "在吗", received=1000)
    [task] = store.enqueue_auto_reply(first, ["自动回复"], "keyword", now=1001)
    store.state("A1", "ONLINE")
    store.claim_reply("A1", "req", "uuid", now=1002)
    store.finish_reply(task, "SERVER_ACCEPTED", "server-1")
    incoming(store, "m2", "包邮吗", received=1020, offline=True)
    assert store.record_history_reply("A1", "uid-a", "chat", "own-1", "在的", 1010, now=2000) is True
    assert store.record_history_reply("A1", "uid-a", "chat", "own-1", "在的", 1010, now=2001) is False
    state = store._chat_state("A1", "uid-a", "chat")
    assert (state["manual_at"], state["manual_reason"]) == (0, "")
    assert store.record_history_reply("A1", "uid-a", "chat", "server-1", "自动回复", 1003, now=2002) is False
    rows = store.chat_transcript("A1", "chat", "buyer")
    assert [(r["role"], r["text"], r["source"]) for r in rows] == [
        ("buyer", "在吗", ""), ("seller", "自动回复", "auto"), ("seller", "在的", "app"), ("buyer", "包邮吗", "")]
    assert store.chat_context("A1", "uid-a", "chat")[2] == {"role": "seller", "text": "在的"}


def test_own_app_image_gets_url_from_history(store):
    """本人在闲鱼 App 发的图片：实时推送只有“[图片]”摘要，补拉历史后补上地址，聊天记录按图片显示。"""
    incoming(store, "m1", "有实拍吗", received=1000)
    url = "https://img.alicdn.com/own.jpg"
    store.record_app_reply("A1", "uid-a", "chat", "own-1", "[图片]", now=1005)
    assert store.record_history_reply("A1", "uid-a", "chat", "own-1", "[图片]", 1004, now=1010, image_url=url) is False
    assert store.record_history_reply("A1", "uid-a", "chat", "own-2", "[图片]", 1006, now=1010, image_url=url) is True
    store.record_history_reply("A1", "uid-a", "chat", "own-1", "[图片]", 1004, now=1011,
                               image_url="https://img.alicdn.com/other.jpg")
    seller = [m for m in store.chat_transcript("A1", "chat", "buyer") if m["role"] == "seller"]
    assert [(m["text"], m["message_type"], m["image_url"]) for m in seller] == [
        ("[图片]", "image", url), ("[图片]", "image", url)]
    assert store.chat_context("A1", "uid-a", "chat") == [{"role": "buyer", "text": "有实拍吗"}]


def test_history_reply_follows_retention_not_sync_days(store):
    now = 10_000_000
    assert store.record_history_reply("A1", "uid-a", "chat", "own-4d", "四天前的回复", now - 4 * 86400, now=now) is True
    assert store.record_history_reply("A1", "uid-a", "chat", "own-old", "很早的回复", now - 31 * 86400, now=now) is False
    assert store.record_history_reply("A1", "uid-a", "chat", "own-new", "", now - 1000, now=now) is False
    assert store.db.execute("SELECT count(*) FROM app_replies").fetchone()[0] == 1


@pytest.mark.parametrize("feishu", [True, False])
def test_transcript_shows_customer_images_even_without_feishu(tmp_path, feishu):
    """图片地址存到消息上供界面显示；关闭飞书时同样保存（此前只进飞书投递队列）。"""
    store = Store(tmp_path / "bridge.sqlite", feishu_enabled=feishu)
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        url = "https://img.alicdn.com/a.jpg"
        # 实时推送只有“[图片]”摘要，补拉历史后补上图片地址。
        incoming(store, "m1", "[图片]", received=1000)
        image = dict(account_key="A1", account_uid="uid-a", source_message_id="m1", customer_uid="buyer", cid="chat",
                     text="客户发送了一张图片，请到闲鱼查看。", source_time=1000, received_at=1001,
                     parse_state="OK", message_type="image", image_url=url, offline=True)
        assert store.ingest(image) is None
        store.ingest({**image, "source_message_id": "m2", "image_url": url.replace("a.jpg", "b.jpg")})
        incoming(store, "m3", "看看", received=1003)
        store.enqueue_local_reply("A1", "chat", "buyer", "收到", now=1004)
        rows = store.chat_transcript("A1", "chat", "buyer")
        assert [(r["role"], r["message_type"], r["image_url"]) for r in rows] == [
            ("buyer", "image", url), ("buyer", "image", url.replace("a.jpg", "b.jpg")),
            ("buyer", "text_or_summary", ""), ("seller", "text", "")]
    finally:
        store.close()


def test_old_database_recovers_image_urls_from_feishu_queue(tmp_path):
    path = tmp_path / "bridge.sqlite"
    store = Store(path)
    store.bind_account("A1", "uid-a", "账号一", now=100)
    image = dict(account_key="A1", account_uid="uid-a", source_message_id="m1", customer_uid="buyer", cid="chat",
                 text="客户发送了一张图片，请到闲鱼查看。", source_time=1000, received_at=1001,
                 parse_state="OK", message_type="image", image_url="https://img.alicdn.com/a.jpg")
    store.ingest(image)
    store.db.execute("ALTER TABLE inbox_messages DROP COLUMN image_url")
    store.db.commit()
    store.close()
    store = Store(path)
    try:
        assert store.chat_transcript("A1", "chat", "buyer")[0]["image_url"] == "https://img.alicdn.com/a.jpg"
    finally:
        store.close()


def test_legacy_card_markup_is_cleaned_for_display(store):
    """旧库里已存的带标签卡片，在会话列表和聊天记录里按可见文字显示；买家普通文字不处理。"""
    incoming(store, "m1", "价格<b>能少</b>吗", received=1000)
    store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="m2", customer_uid="buyer", cid="chat",
                      text='不想宝贝被砍价? <a size=13 href="fleamarket://x">设置不砍价回复</a>', source_time=1001,
                      received_at=1001, parse_state="OK", message_type="card"))
    assert [r["text"] for r in store.chat_transcript("A1", "chat", "buyer")] == [
        "价格<b>能少</b>吗", "不想宝贝被砍价? 设置不砍价回复"]
    assert store.list_chats()[0]["last_text"] == "不想宝贝被砍价? 设置不砍价回复"


def test_local_reply_requires_known_chat_and_marks_human_priority(store):
    incoming(store, "m1")
    task = store.enqueue_local_reply("A1", "chat", "buyer", "  我来回复  ", ttl=60, now=1000)
    assert (task["text"], task["source"], task["state"], task["expires_at"]) == ("我来回复", "local", "QUEUED", 1060)
    assert task["feishu_reply_message_id"].startswith("local:")
    assert not store.chat_paused("A1", "uid-a", "chat", now=1001)
    assert store._chat_state("A1", "uid-a", "chat")["manual_at"] == 1000
    for args in (("A1", "chat", "stranger", "好"), ("A1", "nochat", "buyer", "好"), ("A1", "chat", "buyer", " ")):
        with pytest.raises(ValueError):
            store.enqueue_local_reply(*args)
    with pytest.raises(ValueError, match="账号未初始化"):
        store.enqueue_local_reply("A9", "chat", "buyer", "好")


def test_auto_reply_switch_defaults_off_per_account(store):
    assert (store.auto_reply_enabled("A1"), store.auto_reply_enabled("A2")) == (False, False)
    store.set_auto_reply_enabled("A1", True)
    assert (store.auto_reply_enabled("A1"), store.auto_reply_enabled("A2")) == (True, False)
    store.set_auto_reply_enabled("", True)
    assert (store.auto_reply_enabled("A1"), store.auto_reply_enabled("A2")) == (True, True)
    store.set_auto_reply_enabled("", False)
    assert (store.auto_reply_enabled("A1"), store.auto_reply_enabled("A2")) == (False, False)
    # 旧版暂停标记不再影响开关。
    store.db.execute("INSERT INTO runtime_flags(name,value,updated_at) VALUES('auto_reply_paused:','0',1)")
    assert store.auto_reply_enabled("A1") is False
    # 一键开启只作用于当时已有的账号，之后新增的账号仍默认关闭。
    store.set_auto_reply_enabled("", True)
    store.bind_account("A3", "uid-c", "新店", now=100)
    assert store.auto_reply_enabled("A3") is False
    with pytest.raises(ValueError):
        store.set_auto_reply_enabled("A9", True)


def test_reconnect_requests_are_taken_once(store):
    assert store.take_reconnect_requests() == []
    store.request_reconnect("A2", now=100)
    store.request_reconnect("A1", now=101)
    # 重复点击只留一条请求。
    store.request_reconnect("A1", now=102)
    assert store.take_reconnect_requests() == ["A1", "A2"]
    assert store.take_reconnect_requests() == []
    with pytest.raises(ValueError):
        store.request_reconnect("A9")


def test_recent_decisions_newest_first(store):
    first = incoming(store, "m1", "在吗", received=1000)
    store.skip_auto_reply(first, "UNSUPPORTED_TYPE", now=1001)
    second = incoming(store, "m2", "包邮吗", received=1002, cid="c2")
    store.enqueue_auto_reply(second, ["看页面"], "keyword", now=1003)
    rows = store.recent_decisions()
    assert [(r["text"], r["decision"], r["account_name"]) for r in rows] == [
        ("包邮吗", "keyword", "账号一"), ("在吗", "skipped", "账号一")]
    assert [r["text"] for r in store.recent_decisions(since=1002)] == ["包邮吗"]


def test_hidden_decisions_leave_records_page_but_stay_decided(store):
    first = incoming(store, "m1", "在吗", received=1000)
    store.skip_auto_reply(first, "UNSUPPORTED_TYPE", now=1001)
    second = incoming(store, "m2", "包邮吗", received=1002, cid="c2")
    store.skip_auto_reply(second, "UNSUPPORTED_TYPE", now=1003)
    assert store.hide_decisions(first, now=1004) == 1
    assert [r["text"] for r in store.recent_decisions()] == ["包邮吗"]
    # 隐藏不删除：调度器不会重新决策，会话聊天记录里仍显示决策。
    assert store.pending_auto_replies(now=1005) == []
    assert decision(store, first) == ("skipped", "UNSUPPORTED_TYPE")
    assert store.chat_transcript("A1", "chat", "buyer")[0]["detail"] == "UNSUPPORTED_TYPE"
    assert store.hide_decisions(now=1006) == 1
    assert store.recent_decisions() == []


def test_context_order_tolerates_server_clock_skew(store):
    """2026-11-20 真机：本机时钟比闲鱼服务器快约 29 秒，按服务器时间排序会把我方回复错位到后一条买家消息之后。"""
    def skewed(source, text, received):
        return store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=source,
                                 customer_uid="buyer", cid="chat", text=text, source_time=received - 29,
                                 received_at=received, parse_state="OK", message_type="text_or_summary"))

    first = skewed("m1", "在吗", 1000)
    [task] = store.enqueue_auto_reply(first, ["在的"], "keyword", now=1006)
    store.state("A1", "ONLINE")
    store.claim_reply("A1", "req", "uuid", now=1007)
    store.finish_reply(task, "SERVER_ACCEPTED", "server-1")
    skewed("m2", "包邮吗", 1020)
    expected = [("buyer", "在吗"), ("seller", "在的"), ("buyer", "包邮吗")]
    assert [(c["role"], c["text"]) for c in store.chat_context("A1", "uid-a", "chat")] == expected
    assert [(m["role"], m["text"]) for m in store.chat_transcript("A1", "chat", "buyer")] == expected


def test_history_backfill_keeps_server_time_order(store):
    # 补拉的历史消息入库时间晚于真实发送时间，仍按服务器时间排在实时消息之前。
    store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="old", customer_uid="buyer",
                      cid="chat", text="旧消息", source_time=900, received_at=2000, parse_state="OK",
                      message_type="text", offline=True))
    incoming(store, "new", "新消息", received=1000)
    assert [c["text"] for c in store.chat_context("A1", "uid-a", "chat")] == ["旧消息", "新消息"]


def test_item_notes_crud_and_validation(store):
    saved = store.save_item_note(" 1086704869812 ", " 支持多店铺 \n标价试用一周 ", title=" 红薯多店发笔记 ",
                                 account_key="A1", price=" 9.90 ", now=10)
    assert (saved["item_id"], saved["title"], saved["price"], saved["notes"], saved["account_key"]) == (
        "1086704869812", "红薯多店发笔记", "9.90", "支持多店铺 \n标价试用一周", "A1")
    updated = store.save_item_note("1086704869812", "只支持 Windows", now=20)
    assert (updated["title"], updated["price"], updated["notes"], updated["account_key"], updated["updated_at"]) == (
        "", "", "只支持 Windows", "", 20)
    # 资料可空，只要填了价格。
    assert store.save_item_note("222", "", price="5", now=30)["notes"] == ""
    assert [n["item_id"] for n in store.item_notes()] == ["222", "1086704869812"]
    assert store.item_note("999") is None
    for args, kwargs, message in [(("abc", "x"), {}, "数字"), (("1" * 21, "x"), {}, "数字"),
                                  (("1", " "), {}, "至少填写一项"), (("1", "长" * 2001), {}, "不超过"),
                                  (("1", "x", "标" * 101), {}, "标题"), (("1", "x"), {"price": "¥9"}, "价格"),
                                  (("1", "x"), {"price": "9.999"}, "价格"), (("1", "x"), {"price": "-1"}, "价格")]:
        with pytest.raises(ValueError, match=message):
            store.save_item_note(*args, **kwargs)
    with pytest.raises(ValueError, match="账号未初始化"):
        store.save_item_note("1", "x", account_key="A9")
    assert store.delete_item_note("222") is True and store.delete_item_note("222") is False


def test_item_delivery_text_is_saved_kept_by_sync_and_left_out_of_ai_context(store):
    from goofish_bridge.auto_reply import item_context
    from goofish_bridge.item_sync import ListedItem

    link = "网盘 https://pan.baidu.com/s/test123 提取码 abcd"
    saved = store.save_item_note("1", "", price="9.9", delivery_text=f" {link} ", now=10)
    assert saved["delivery_text"] == link
    # 只填发货说明也能保存。
    assert store.save_item_note("2", "", delivery_text="链接")["delivery_text"] == "链接"
    with pytest.raises(ValueError, match="发货说明不超过 200"):
        store.save_item_note("3", "x", delivery_text="长" * 201)
    store.sync_listed_items("A1", [ListedItem("1", "新标题", "8.8")], now=20)
    store.append_item_note("1", "问：几天到\n答：秒发")
    assert store.item_note("1")["delivery_text"] == link
    assert store.item_delivery_texts(["1", "2", "9", ""]) == {"1": link, "2": "链接"}
    # 发货说明里的链接不能让 AI 在付款前发给买家。
    assert "pan.baidu.com" not in item_context(store.item_note("1"))


def test_sync_listed_items_writes_title_and_price_and_keeps_notes(store):
    from goofish_bridge.item_sync import ListedItem

    store.save_item_note("1", "支持多店铺", title="旧标题", price="19.9", now=10)
    store.save_item_note("2", "", title="乙", account_key="A1", price="9.90", now=10)
    result = store.sync_listed_items("A1", [
        ListedItem("1", "新标题", "8.91"), ListedItem("2", "乙", "9.90"), ListedItem("3", "新" * 120, "1.00")],
        now=20)
    assert result == {"total": 3, "added": 1, "updated": 1, "described": 0}
    notes = {n["item_id"]: n for n in store.item_notes()}
    assert ({k: notes["1"][k] for k in ("title", "price", "notes", "account_key", "updated_at")} ==
            {"title": "新标题", "price": "8.91", "notes": "支持多店铺", "account_key": "A1", "updated_at": 20})
    assert notes["2"]["updated_at"] == 10
    assert (notes["3"]["title"], notes["3"]["price"], notes["3"]["notes"]) == ("新" * 100, "1.00", "")
    assert store.sync_listed_items("A1", []) == {"total": 0, "added": 0, "updated": 0, "described": 0}
    with pytest.raises(ValueError, match="账号未初始化"):
        store.sync_listed_items("A9", [])


def test_sync_writes_descriptions_without_touching_notes(store):
    from goofish_bridge.item_sync import ListedItem

    store.save_item_note("1", "本人手写", title="甲", account_key="A1", price="9.90", now=10)
    assert store.item_sync_state() == {"1": ("甲", "9.90", False)}
    result = store.sync_listed_items("A1", [ListedItem("1", "甲", "9.90"), ListedItem("2", "乙", "5.00")],
                                     now=20, descriptions={"1": "九成新，配件齐全", "2": ""})
    assert result == {"total": 2, "added": 1, "updated": 0, "described": 2}
    notes = {n["item_id"]: n for n in store.item_notes()}
    assert (notes["1"]["description"], notes["1"]["notes"], notes["1"]["updated_at"]) == ("九成新，配件齐全", "本人手写", 10)
    # 描述为空也记为已读过，下次不再重读。
    assert store.item_sync_state() == {"1": ("甲", "9.90", True), "2": ("乙", "5.00", True)}
    # 本人保存资料不清掉闲鱼描述。
    store.save_item_note("1", "改过的资料", title="甲", price="9.90", now=30)
    assert store.item_note("1")["description"] == "九成新，配件齐全"


def test_old_item_notes_table_gets_description_columns(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite"
    Store(path).close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE item_notes")
        db.execute("""CREATE TABLE item_notes (item_id TEXT PRIMARY KEY, account_key TEXT NOT NULL DEFAULT '',
          title TEXT NOT NULL DEFAULT '', price TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
          updated_at REAL NOT NULL)""")
        db.execute("INSERT INTO item_notes(item_id,notes,updated_at) VALUES('1','旧资料',1)")
    reopened = Store(path)
    try:
        note = reopened.item_note("1")
        assert (note["notes"], note["description"], note["description_at"]) == ("旧资料", "", 0)
    finally:
        reopened.close()


def test_unread_chats_are_listed_first_until_opened(store):
    """2026-11-21 用户要求：买家新消息未在桌面界面看过的会话置顶并标色，点开后取消；系统提示不算新消息。"""
    store.db.execute("UPDATE runtime_flags SET value='500' WHERE name='unread_since'")
    incoming(store, "m1", received=1000)
    incoming(store, "m2", received=1010, cid="other")
    store.mark_chat_read("A1", "uid-a", "other", now=1020)
    chats = store.list_chats()
    assert [(c["cid"], c["unread"]) for c in chats] == [("chat", 1), ("other", 0)]
    incoming(store, "m3", received=1030, cid="other")
    assert [(c["cid"], c["unread"]) for c in store.list_chats()] == [("other", 1), ("chat", 1)]
    store.mark_chat_read("A1", "uid-a", "chat", now=1040)
    store.mark_chat_read("A1", "uid-a", "chat", now=1035)
    incoming(store, "m4", "[不想宝贝被砍价?设置不砍价回复  ]", received=1050)
    assert [(c["cid"], c["unread"]) for c in store.list_chats()] == [("other", 1), ("chat", 0)]


def test_unread_counts_match_unread_chats_in_list(store):
    """2026-11-24 用户要求：左侧账号栏头像右上角显示该账号未读会话数，与会话列表的未读标记一致。"""
    store.db.execute("UPDATE runtime_flags SET value='500' WHERE name='unread_since'")
    incoming(store, "m1", received=1000)
    incoming(store, "m2", received=1001, cid="other")
    incoming(store, "m3", received=1002, cid="read")
    store.mark_chat_read("A1", "uid-a", "read", now=1003)
    incoming(store, "b1", received=1004, key="A2", uid="uid-b")
    # 只有系统提示的会话不算未读；早于同步天数的会话不计入。
    incoming(store, "n1", "[不想宝贝被砍价?设置不砍价回复  ]", received=1005, cid="notice")
    incoming(store, "old", received=600, cid="old")
    assert store.unread_counts(since=900) == {"A1": 2, "A2": 1}
    listed = {}
    for chat in store.list_chats(since=900):
        listed[chat["account_key"]] = listed.get(chat["account_key"], 0) + chat["unread"]
    assert listed == store.unread_counts(since=900)
    assert store.unread_counts(since=0) == {"A1": 3, "A2": 1}
    store.mark_chat_read("A2", "uid-b", "chat", now=1010)
    assert store.unread_counts(since=900) == {"A1": 2}
    store.delete_account("A1", now=1020)
    assert store.unread_counts(since=900) == {}


def test_replied_chats_are_not_unread(store):
    """2026-11-24 用户要求：角标只标待回复的会话；我方回复成功（含闲鱼 App 人工回复）后取消，回复失败仍保留。"""
    store.db.execute("UPDATE runtime_flags SET value='500' WHERE name='unread_since'")
    store.state("A1", "ONLINE")
    sent = incoming(store, "m1", received=1000, cid="sent")
    [task] = store.enqueue_auto_reply(sent, ["在的"], "keyword", now=1001)
    store.claim_reply("A1", "req-1", "uuid-1", now=1002)
    store.finish_reply(task, "SERVER_ACCEPTED", "server-1")
    failed = incoming(store, "m2", received=1000, cid="failed")
    [task] = store.enqueue_auto_reply(failed, ["在的"], "keyword", now=1001)
    store.claim_reply("A1", "req-2", "uuid-2", now=1002)
    store.finish_reply(task, "FAILED", error="断线")
    incoming(store, "m3", received=1000, cid="app")
    store.record_app_reply("A1", "uid-a", "app", "own-1", "包邮的", now=1003)
    # 补拉的历史消息按服务器时间比较：买家在我方历史回复之前发的不算待回复。
    incoming(store, "m4", received=1100, cid="history", offline=True)
    store.db.execute("UPDATE inbox_messages SET source_time=900 WHERE source_message_id='m4'")
    store.record_history_reply("A1", "uid-a", "history", "own-2", "好的", source_time=950, now=1100)
    unread = lambda: {c["cid"]: c["unread"] for c in store.list_chats()}  # noqa: E731
    assert unread() == {"sent": 0, "failed": 1, "app": 0, "history": 0}
    assert store.unread_counts() == {"A1": 1}
    # 回复之后买家再发消息，重新待回复。
    incoming(store, "m5", received=1010, cid="sent")
    assert unread()["sent"] == 1
    assert store.unread_counts() == {"A1": 2}


def test_chats_before_unread_feature_count_as_read(store):
    incoming(store, "m1", received=1000)
    assert store.list_chats()[0]["unread"] == 0


def test_chat_orders_are_deduplicated_and_keep_known_item(store):
    store.record_chat_order("A1", "uid-a", "chat", "1234567890123456789", "555", "session", now=100)
    store.record_chat_order("A1", "uid-a", "chat", "1234567890123456789", "", "card", now=200)
    store.record_chat_order("A1", "uid-a", "chat", "1234567", "坏", "card", now=150)
    store.record_chat_order("A1", "uid-a", "other", "7654321", now=300)
    assert store.chat_orders("A1", "uid-a", "chat") == [
        dict(order_id="1234567", item_id="", source="card", first_seen_at=150, updated_at=150),
        dict(order_id="1234567890123456789", item_id="555", source="session", first_seen_at=100, updated_at=200)]
    assert store.chat_orders("A1", "uid-b", "chat") == []


@pytest.mark.parametrize("order_id", ["", "12345", "1" * 26, "12a456", None, 1234567890123456789])
def test_invalid_chat_order_is_rejected(store, order_id):
    with pytest.raises(ValueError, match="订单号"):
        store.record_chat_order("A1", "uid-a", "chat", order_id)


def test_shipment_lifecycle_rejects_duplicates_and_allows_retry_after_failure(store):
    order = "1234567890123456789"
    first = store.request_shipment("A1", "chat", order, now=100)
    assert (first["state"], first["account_uid"], first["cid"]) == ("QUEUED", "uid-a", "chat")
    with pytest.raises(ValueError, match="正在发货"):
        store.request_shipment("A1", "chat", order)
    claimed = store.claim_shipment("A1", now=101)
    assert (claimed["state"], claimed["attempts"]) == ("DISPATCHING", 1)
    store.request_shipment("A1", "chat", "7654321", now=102)
    assert store.claim_shipment("A1") is None  # 每账号同一时间只派发一条
    store.finish_shipment(first["id"], "UNKNOWN", "ConnectionError", now=103)
    store.finish_shipment(first["id"], "DONE", now=104)  # 迟到的结果不覆盖
    assert store.shipment(first["id"])["state"] == "UNKNOWN"
    again = store.request_shipment("A1", "chat", order, now=105)
    assert (again["id"], again["state"], again["error"]) == (first["id"], "QUEUED", "")
    assert store.claim_shipment("A1")["order_id"] == "7654321"  # 先提交的先派发
    store.fail_dispatching_shipments("A1", "账号进程退出")
    assert store.claim_shipment("A1", now=106)["id"] == first["id"]
    store.finish_shipment(first["id"], "DONE", note="平台显示订单已发货", now=107)
    with pytest.raises(ValueError, match="已发货"):
        store.request_shipment("A1", "chat", order)
    assert [s["state"] for s in store.shipments("A1", "chat")] == ["DONE", "UNKNOWN"]
    with pytest.raises(ValueError, match="状态未知"):
        store.finish_shipment(first["id"], "QUEUED")


def test_auto_ship_requires_delivery_text_and_account_switch_defaults_off(store):
    with pytest.raises(ValueError, match="先填写发货说明"):
        store.save_item_note("555", "", price="1", auto_ship=True)
    assert store.save_item_note("555", "", price="1", delivery_text="链接", auto_ship=True)["auto_ship"] == 1
    assert store.auto_ship_enabled("A1") is False
    store.set_auto_ship_enabled("A1", True)
    assert store.auto_ship_enabled("A1") and not store.auto_reply_enabled("A1")
    store.set_auto_ship_enabled("", False)
    assert store.auto_ship_enabled("A1") is False


def paid_chat(store, cid, order, item="555", at=None, text="我已付款，等待你发货"):
    at = time.time() - 60 if at is None else at
    card(store, f"pay-{cid}-{at}", text, at, cid=cid)
    store.record_chat_order("A1", "uid-a", cid, order, item_id=item, now=at)


def test_auto_ship_orders_picks_paid_seller_orders_of_auto_items(store):
    store.save_item_note("555", "", delivery_text="网盘链接", auto_ship=True)
    store.save_item_note("666", "", delivery_text="说明", auto_ship=False)
    now = time.time()
    paid_chat(store, "ok", "1000001")
    paid_chat(store, "knife", "1000002", text="我已小刀，待刀成\n买家已付款")
    paid_chat(store, "manual-item", "1000003", item="666")
    paid_chat(store, "old", "1000004", at=now - 90000)
    paid_chat(store, "refund", "1000005")
    card(store, "r1", "[我发起了退款申请]", now - 30, cid="refund", message_type="text_or_summary")
    paid_chat(store, "app-shipped", "1000006")
    card(store, "s1", "[你已发货]", now - 30, cid="app-shipped", message_type="text_or_summary")
    paid_chat(store, "done", "1000007")
    store.request_shipment("A1", "done", "1000007")
    paid_chat(store, "no-order", "1000008")
    store.db.execute("DELETE FROM chat_orders WHERE cid='no-order'")
    picked = store.auto_ship_orders("A1", now=now)
    assert sorted((o["cid"], o["order_id"], o["trade_text"]) for o in picked) == [
        ("ok", "1000001", "网盘链接")]
    assert {o["customer_uid"] for o in picked} == {"buyer"}
    # 失败过的订单不再自动发，由本人手动重发。
    failed = store.request_shipment("A1", "ok", "1000001", source="auto")
    store.claim_shipment("A1")
    store.finish_shipment(failed["id"], "FAILED", "x")
    assert store.auto_ship_orders("A1", now=now) == []
    card(store, "confirmed", "小刀成功，等待你发货", now - 5, cid="knife")
    assert [o["cid"] for o in store.auto_ship_orders("A1", now=now)] == ["knife"]


def test_same_knife_card_can_progress_but_not_revert(store):
    store.save_item_note("555", "", delivery_text="说明", auto_ship=True)
    incoming(store, "first", item="555", received=990)
    store.record_chat_order("A1", "uid-a", "chat", "1234567", item_id="555", now=999)
    card(store, "knife", "我已小刀，待刀成\n买家已付款", 1000)
    assert stages(store)["chat"] == "待刀成"
    assert not store.auto_ship_orders("A1", now=1010)
    card(store, "knife", "已刀成\n去发货", 1000)
    card(store, "knife", "我已小刀，待刀成\n买家已付款", 1000)
    assert stages(store)["chat"] == "待发货"
    assert [o["order_id"] for o in store.auto_ship_orders("A1", now=1020)] == ["1234567"]


def test_refunded_knife_order_is_not_submitted(store):
    paid_chat(store, "chat", "1234567", at=1000, text="我已小刀，待刀成\n买家已付款")
    card(store, "refund", "我发起了退款申请", 1010)
    card(store, "closed", "退款成功，钱款已原路退返", 1020)
    with pytest.raises(ValueError, match="已关闭"):
        store.request_shipment("A1", "chat", "1234567")
    assert not store.shipments("A1")
    assert store.request_shipment("A1", "chat", "7654321")["state"] == "QUEUED"


def test_order_number_on_ready_card_wins_over_late_history(store):
    store.save_item_note("555", "", delivery_text="说明", auto_ship=True)
    store.record_chat_order("A1", "uid-a", "chat", "1234567", item_id="555", now=990)
    store.record_chat_order("A1", "uid-a", "chat", "9999999", item_id="555", now=995)
    incoming(store, "pay", "[我已付款，等待你发货]", received=1000)
    store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="pay", customer_uid="buyer",
                      cid="chat", text="我已付款，等待你发货", source_time=1000, received_at=1001,
                      parse_state="OK", message_type="card", order_id="1234567", offline=True))
    assert store.chat_orders("A1", "uid-a", "chat")[0]["order_id"] == "1234567"
    assert [o["order_id"] for o in store.auto_ship_orders("A1", now=1010)] == ["1234567"]


def order_card(store, order_id, text, at, *, received=None):
    store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=f"{order_id}-{at}",
                      customer_uid="buyer", cid="chat", text=text, source_time=at, received_at=received or at,
                      parse_state="OK", message_type="card", item_id="555", order_id=order_id, offline=True))


def test_real_knife_cards_and_reversed_history_choose_only_ready_order(store):
    store.save_item_note("555", "", delivery_text="说明", auto_ship=True)
    for index, number in enumerate(("1111111", "2222222", "3333333")):
        store.record_chat_order("A1", "uid-a", "chat", number, "555", now=1000 + index)
    order_card(store, "1111111", "我已小刀，待刀成\n买家已付款", 960)
    assert not store.auto_ship_orders("A1", now=1010)
    order_card(store, "1111111", "我已成功小刀，待发货\n去发货", 972)
    order_card(store, "2222222", "未付款，买家关闭了订单", 921, received=1010)
    order_card(store, "3333333", "未付款，买家关闭了订单", 922, received=1011)
    assert stages(store)["chat"] == "待发货"
    options = store.order_options("A1", "uid-a", "chat")
    assert options["default_order_id"] == "1111111"
    assert [o["stage"] for o in options["orders"]] == ["待发货", "已关闭", "已关闭"]
    assert [o["order_id"] for o in store.auto_ship_orders("A1", now=1020)] == ["1111111"]
    with pytest.raises(ValueError, match="已关闭"):
        store.request_shipment("A1", "chat", "3333333")
    order_card(store, "2222222", "退款成功，钱款已原路退返", 1030)
    assert store.order_options("A1", "uid-a", "chat")["default_order_id"] == "1111111"
    order_card(store, "1111111", "你已发货", 1040)
    assert not store.auto_ship_orders("A1", now=1050)
    with pytest.raises(ValueError, match="已发货"):
        store.request_shipment("A1", "chat", "1111111")


def test_unlinked_legacy_cards_or_multiple_ready_orders_require_selection(store):
    store.save_item_note("555", "", delivery_text="说明", auto_ship=True)
    for number in ("1111111", "2222222", "3333333"):
        store.record_chat_order("A1", "uid-a", "chat", number, "555")
    card(store, "paid", "我已付款，等待你发货", 1000)
    assert not store.order_options("A1", "uid-a", "chat")["default_order_id"]
    assert not store.auto_ship_orders("A1", now=1010)
    order_card(store, "1111111", "我已成功小刀，待发货", 1020)
    order_card(store, "2222222", "我已付款，等待你发货", 1021)
    assert not store.order_options("A1", "uid-a", "chat")["default_order_id"]
    assert not store.auto_ship_orders("A1", now=1030)
    assert store.request_shipment("A1", "chat", "2222222")["state"] == "QUEUED"


@pytest.mark.parametrize("text,stage", [("你已发货", "已发货"), ("买家已确认收货，交易成功", "交易成功"),
                                        ("我发起了退款申请", "退款中"), ("未付款，买家关闭了订单", "已关闭")])
def test_terminal_card_stops_queued_and_manual_shipping(store, text, stage):
    paid_chat(store, "chat", "1111111", at=1000)
    queued = store.request_shipment("A1", "chat", "1111111")
    card(store, "changed", text, 1010)
    assert store.claim_shipment("A1") is None
    task = store.shipment(queued["id"])
    assert task["state"] == "FAILED" and task["attempts"] == 0 and stage in task["error"]
    with pytest.raises(ValueError, match=stage):
        store.request_shipment("A1", "chat", "1111111")


def test_order_cannot_be_submitted_from_other_chat(store):
    store.record_chat_order("A1", "uid-a", "chat", "1111111", "555")
    order_card(store, "1111111", "你已发货", 1000)
    with pytest.raises(ValueError, match="不属于"):
        store.request_shipment("A1", "other", "1111111")


def test_auto_ship_ignores_buyer_and_late_unlinked_status(store):
    store.save_item_note("555", "", delivery_text="说明", auto_ship=True)
    for number in ("1111111", "2222222"):
        store.record_chat_order("A1", "uid-a", "chat", number, "555")
    order_card(store, "1111111", "我已成功小刀，待发货", 1000)
    card(store, "buyer", "我已修改价格，等待你付款", 1010)
    assert not store.auto_ship_orders("A1", now=1020)
    card(store, "ship", "你已发货", 1030)
    options = store.order_options("A1", "uid-a", "chat")
    assert not options["default_order_id"]
    assert all(o.get("stage") != "待发货" for o in options["orders"])
    assert not store.auto_ship_orders("A1", now=1040)


def test_auto_ship_orders_skips_buyer_chats_and_uses_chat_item(store):
    store.save_item_note("555", "", delivery_text="网盘链接", auto_ship=True)
    now = time.time()
    card(store, "b1", "我已修改价格，等待你付款", now - 120, cid="bought")
    paid_chat(store, "bought", "2000001")
    card(store, "b2", "卖家已发货", now - 10, cid="bought")
    assert store.auto_ship_orders("A1", now=now) == []
    # 订单没带商品 ID 时用会话商品。
    paid_chat(store, "sold", "2000002", item="")
    store.set_chat_item("A1", "uid-a", "sold", "555", "商品")
    assert [o["order_id"] for o in store.auto_ship_orders("A1", now=now)] == ["2000002"]


def test_shipment_carries_trade_text_and_retry_replaces_it(store):
    first = store.request_shipment("A1", "chat", "1234567", trade_text=" 网盘链接 ", now=100)
    assert first["trade_text"] == "网盘链接"
    assert store.claim_shipment("A1", now=101)["trade_text"] == "网盘链接"
    store.finish_shipment(first["id"], "FAILED", "x", now=102)
    assert store.request_shipment("A1", "chat", "1234567", now=103)["trade_text"] == ""
    with pytest.raises(ValueError, match="发货说明不超过 200"):
        store.request_shipment("A1", "chat", "7654321", trade_text="长" * 201)


def test_dispatching_shipment_becomes_unknown_after_restart(tmp_path):
    first = Store(tmp_path / "bridge.sqlite")
    first.bind_account("A1", "uid-a", "账号一", now=100)
    shipment = first.request_shipment("A1", "chat", "1234567890123456789")
    first.claim_shipment("A1")
    first.close()
    second = Store(tmp_path / "bridge.sqlite")
    try:
        second.recover()
        assert second.shipment(shipment["id"])["state"] == "UNKNOWN"
    finally:
        second.close()


@pytest.mark.parametrize("order_id", ["", "12a456", None, "1" * 26])
def test_invalid_shipment_order_is_rejected(store, order_id):
    with pytest.raises(ValueError, match="订单号"):
        store.request_shipment("A1", "chat", order_id)


def test_newest_order_stays_first_when_old_card_is_seen_again(store):
    """补拉历史重新读到老订单卡片只刷新时间，发货栏仍应带出最新下单的订单。"""
    store.record_chat_order("A1", "uid-a", "chat", "1111111", now=100)  # 老订单（已成交）
    store.record_chat_order("A1", "uid-a", "chat", "2222222", now=200)  # 新订单
    store.record_chat_order("A1", "uid-a", "chat", "1111111", now=300)  # 补拉再次读到老订单卡片
    assert [o["order_id"] for o in store.chat_orders("A1", "uid-a", "chat")] == ["2222222", "1111111"]


def test_image_reply_task_records_source_and_shows_in_transcript(store):
    incoming(store, "m1")
    ref = "a" * 32 + ".png"
    task = store.enqueue_image_reply("A1", "chat", "buyer", "local", ref, now=2000)
    assert (task["message_type"], task["text"], task["image_source"], task["image_ref"], task["source"]) == (
        "image", "[图片]", "local", ref, "local")
    assert store.active_image_refs() == {ref}
    seller = [m for m in store.chat_transcript("A1", "chat", "buyer") if m["role"] == "seller"]
    assert [(m["message_type"], m["image_source"], m["image_ref"]) for m in seller] == [("image", "local", ref)]
    assert store._chat_state("A1", "uid-a", "chat")["manual_at"] == 2000  # 与文字回复一样人工优先
    store.db.execute("UPDATE reply_tasks SET state='SERVER_ACCEPTED'")
    assert store.active_image_refs() == set()
    with pytest.raises(ValueError, match="图片来源"):
        store.enqueue_image_reply("A1", "chat", "buyer", "web", ref)
    with pytest.raises(ValueError, match="会话不存在"):
        store.enqueue_image_reply("A1", "chat", "stranger", "local", ref)


def test_list_chats_filters_by_recent_time_and_nickname(store):
    for source, cid, name, received in (("s1", "c1", "小王", 500), ("s2", "c2", "老王", 900)):
        store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=source, customer_uid=cid,
                          cid=cid, text="在吗", source_time=received, received_at=received, parse_state="OK",
                          message_type="text", customer_name=name))
    assert [c["cid"] for c in store.list_chats(since=600)] == ["c2"]
    assert [c["cid"] for c in store.list_chats(name="小")] == ["c1"]
    assert [c["cid"] for c in store.list_chats(name="王", since=600)] == ["c2"]


def card(store, source, text, received, cid="chat", message_type="card", name="交易消息"):
    """闲鱼系统卡片以买家 UID 推送，发送人名称是卡片标题（如“交易消息”“快给ta一个评价吧～”）。"""
    return store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=source, customer_uid="buyer",
                             cid=cid, text=text, source_time=received, received_at=received, parse_state="OK",
                             message_type=message_type, item_id="", customer_name=name))


def stages(store):
    return {c["cid"]: c["order_stage"] for c in store.list_chats()}


def test_list_chats_order_stage_follows_latest_order_card(store):
    """2026-11-23 用户要求：会话列表标出订单状态（待付款、待发货、已发货，及交易成功、已关闭）。"""
    incoming(store, "m1", "多久发货？", received=1000)
    incoming(store, "m2", "你已发货", received=1001, cid="typed")
    assert stages(store) == {"chat": "待下单", "typed": "待下单"}
    card(store, "c1", "[我已拍下，待付款]", 1010, message_type="text_or_summary")
    assert stages(store)["chat"] == "待付款"
    card(store, "c2", "我已付款，等待你发货\n去发货", 1020)
    incoming(store, "m3", "好的谢谢", received=1030)
    assert stages(store)["chat"] == "待发货"
    card(store, "c3", "买家已确认收货，交易成功", 1040)
    assert stages(store)["chat"] == "交易成功"
    # 同一会话再下一单，只看最新的订单卡片。
    card(store, "c4", "我已拍下，待付款\n修改价格", 1050)
    assert stages(store) == {"chat": "待付款", "typed": "待下单"}


def test_list_chats_marks_buyer_chat_without_order_as_waiting_order(store):
    """2026-11-24 用户要求：会话列表按闲鱼 App 的“待下单”筛选，只咨询、没出现过订单卡片的买家会话记为待下单。"""
    incoming(store, "m1", "这个还在吗", received=1000)
    # 买家没打字、只进过商品页：有会话商品也算买家会话。
    store.set_chat_item("A1", "uid-a", "item-only", "555", "耳机", now=900)
    card(store, "c1", "[我已拍下，待付款]", 1010, cid="item-only", message_type="text_or_summary")
    card(store, "w1", "买家已确认收货，交易成功\n交易履约 · 订单", 1020, cid="notice", name="工作台通知")
    card(store, "w2", "快给ta一个评价吧～", 1030, cid="notice2", name="快给ta一个评价吧～")
    assert stages(store) == {"chat": "待下单", "item-only": "待付款", "notice": "", "notice2": ""}


def test_list_chats_order_stage_uses_message_time_for_backfilled_cards(store):
    """2026-11-23 正式库：历史补拉从新往旧翻页，较旧的“已发货”比“交易成功”晚入库，状态曾误显示为已发货。"""
    incoming(store, "m1", "多久发货？", received=900)
    for source, text, sent, received in (("c3", "买家已确认收货，交易成功", 1040, 5000),
                                         ("c1", "我已付款，等待你发货", 1020, 5004),
                                         ("c2", "你已发货", 1030, 5004)):
        store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=source, customer_uid="buyer",
                          cid="chat", text=text, source_time=sent, received_at=received, parse_state="OK",
                          message_type="card", item_id="", customer_name="交易消息", offline=True))
    assert stages(store)["chat"] == "交易成功"
    # 补拉之后实时收到的卡片按本机收到时间，晚于上面的历史。
    card(store, "c4", "我已拍下，待付款", 5010)
    assert stages(store)["chat"] == "待付款"


def test_list_chats_order_stage_counts_own_dummy_shipment(store):
    incoming(store, "m1", "拍了", received=990)
    card(store, "c1", "我已付款，等待你发货", 1000)
    shipment = store.request_shipment("A1", "chat", "1234567", now=1010)
    store.claim_shipment("A1", now=1011)
    assert stages(store)["chat"] == "待发货"
    store.finish_shipment(shipment["id"], "DONE", now=1012)
    assert stages(store)["chat"] == "已发货"
    card(store, "c2", "超时未付款，系统关闭了订单", 1020)
    assert stages(store)["chat"] == "已关闭"
    assert store.list_chats(account_key="A2") == []


def test_buyer_chat_cannot_request_shipment(store):
    """2026-12-19：买家号会话也带出了订单号，提交后平台回“订单已发货”，界面显示成“已发货”。"""
    card(store, "c1", "我已修改价格，等待你付款", 1000, cid="bought")
    card(store, "c2", "[卖家已发货]", 1010, cid="bought", message_type="text_or_summary")
    assert store.chat_role("A1", "uid-a", "bought") == "buyer"
    with pytest.raises(ValueError, match="你是买家"):
        store.request_shipment("A1", "bought", "1234567")
    assert store.shipments("A1") == []
    card(store, "c3", "我已付款，等待你发货", 1000, cid="sold")
    assert store.chat_role("A1", "uid-a", "sold") == "seller"
    assert store.request_shipment("A1", "sold", "7654321")["state"] == "QUEUED"
    # 没有订单卡片、只能手填订单号的会话照旧可以提交。
    assert store.chat_role("A1", "uid-a", "plain") == ""
    assert store.request_shipment("A1", "plain", "2234567")["state"] == "QUEUED"


def test_chat_role_follows_latest_order_card(store):
    card(store, "c1", "卖家已发货", 1000)
    card(store, "c2", "[我已拍下，待付款]", 1010, message_type="text_or_summary")
    assert store.chat_role("A1", "uid-a", "chat") == "seller"
    card(store, "c3", "我已修改价格，等待你付款", 1020)
    assert store.chat_role("A1", "uid-a", "chat") == "buyer"
    assert store.chat_role("A1", "other-uid", "chat") == ""


def test_list_chats_names_buyer_and_hides_stage_of_pure_notice_chat(store):
    """2026-11-23 用户要求：只有买家主会话显示订单状态；最近一条是系统卡片时仍显示买家昵称。"""
    store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="m1", customer_uid="buyer", cid="chat",
                      text="多久发货？", source_time=1000, received_at=1000, parse_state="OK",
                      message_type="text_or_summary", item_id="", customer_name="家和万事兴"))
    card(store, "c1", "买家已确认收货，交易成功", 1010)
    card(store, "c2", "快给ta一个评价吧～\n去评价", 1020, name="快给ta一个评价吧～")
    # 工作台通知：会话里只有系统卡片，不是买家会话。
    card(store, "w1", "[卡片消息]", 1030, cid="notice", message_type="text_or_summary", name="工作台通知")
    card(store, "w2", "买家已确认收货，交易成功\n交易履约 · 订单", 1040, cid="notice", name="工作台通知")
    chats = {c["cid"]: c for c in store.list_chats()}
    assert (chats["chat"]["customer_name"], chats["chat"]["order_stage"]) == ("家和万事兴", "交易成功")
    assert chats["chat"]["last_text"].startswith("快给ta一个评价吧～")
    assert (chats["notice"]["customer_name"], chats["notice"]["order_stage"]) == ("工作台通知", "")
    assert [c["cid"] for c in store.list_chats(name="万事兴")] == ["chat"]
    assert [c["cid"] for c in store.list_chats(name="评价")] == []


def test_list_chats_buyer_who_only_ordered_keeps_name_and_stage(store):
    """买家直接下单、没打过字：会话有商品即是买家会话；昵称取方括号摘要上的买家名，不取卡片标题。"""
    store.set_chat_item("A1", "uid-a", "chat", "555", "耳机", now=900)
    card(store, "c1", "[我已拍下，待付款]", 1000, message_type="text_or_summary", name="买家已拍下，待付款")
    card(store, "c2", "[你已发货]", 1010, message_type="text_or_summary", name="tbNick_vtnc4")
    card(store, "c3", "买家已确认收货，交易成功", 1020)
    card(store, "c4", "快给ta一个评价吧～\n去评价", 1030, name="快给ta一个评价吧～")
    chat = store.list_chats()[0]
    assert (chat["customer_name"], chat["order_stage"]) == ("tbNick_vtnc4", "交易成功")


def named(store, source, text, received, name, offline=False, message_type="text_or_summary"):
    return store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=source, customer_uid="buyer",
                             cid="chat", text=text, source_time=received, received_at=received, parse_state="OK",
                             message_type=message_type, item_id="", customer_name=name, offline=offline))


def test_list_chats_prefers_realtime_name_over_backfilled_generic_title(store):
    """2026-11-23 正式库：补拉到的买家手打消息 reminderTitle 为“你有一条新消息”，盖掉了实时推送的昵称。"""
    named(store, "m1", "5", 1000, "影刀RPA专家")
    named(store, "m2", "亲，软件正常运行", 1010, "你有一条新消息", offline=True, message_type="text")
    assert store.list_chats()[0]["customer_name"] == "影刀RPA专家"
    # 实时推送的名称优先于补拉的名称。
    named(store, "m3", "在吗", 1020, "交易提醒", offline=True, message_type="text")
    assert store.list_chats()[0]["customer_name"] == "影刀RPA专家"
    assert [c["cid"] for c in store.list_chats(name="影刀")] == ["chat"]


def test_list_chats_skips_generic_title_when_only_backfilled(store):
    named(store, "m1", "在吗", 1000, "影刀RPA专家", offline=True, message_type="text")
    named(store, "m2", "亲，软件正常运行", 1010, "你有一条新消息", offline=True, message_type="text")
    card(store, "c1", "买家已确认收货，交易成功", 1020)
    chat = store.list_chats()[0]
    assert (chat["customer_name"], chat["order_stage"]) == ("影刀RPA专家", "交易成功")
