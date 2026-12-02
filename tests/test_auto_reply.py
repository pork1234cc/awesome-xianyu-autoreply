"""自动回复调度：关键词优先、AI 线程池、议价、失败回退默认回复、类型过滤、接管与商品等待。"""

import logging
from concurrent.futures import Future

import pytest

from goofish_bridge import auto_reply
from goofish_bridge.ai_client import AiError, AiReply, AiSettings
from goofish_bridge.auto_reply import AutoReplier
from goofish_bridge.knowledge import KnowledgeLoader
from goofish_bridge.store import Store


class ManualExecutor:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args, **kwargs):
        future = Future()
        self.jobs.append((future, fn, args, kwargs))
        return future

    def run_all(self):
        for future, fn, args, kwargs in self.jobs:
            if not future.done():
                try:
                    future.set_result(fn(*args, **kwargs))
                except Exception as exc:
                    future.set_exception(exc)


def settings(enabled=True):
    return AiSettings(enabled=enabled, base_url="https://api.deepseek.com", api_key="k", model="m",
                      timeout=30, temperature=0.6, max_bargain_rounds=3, context_messages=10,
                      max_reply_chars=120, bargain_final_reply="最低价啦")


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path / "bridge.sqlite")
    instance.bind_account("A1", "uid-a", "小店", now=100)
    instance.set_auto_reply_enabled("A1", True)
    yield instance
    instance.close()


@pytest.fixture
def calls(monkeypatch):
    recorded = []

    def fake(settings, text, **kwargs):
        recorded.append({"text": text, **kwargs})
        return AiReply("AI 回答", "default", kwargs["bargain_count"], "model")

    monkeypatch.setattr(auto_reply, "generate_reply", fake)
    return recorded


def incoming(store, source, text="随便问问", received=1000, item="", kind="text_or_summary", name="小王"):
    return store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=source, customer_uid="buyer",
                             cid="chat", text=text, source_time=received, received_at=received, parse_state="OK",
                             message_type=kind, item_id=item, customer_name=name))


def decision(store, inbox_id):
    row = store.db.execute("SELECT decision,detail FROM auto_reply_log WHERE inbox_message_id=?",
                           (inbox_id,)).fetchone()
    return tuple(row) if row else None


def queued(store):
    return [r["text"] for r in store.db.execute(
        "SELECT text FROM reply_tasks WHERE source='auto' ORDER BY created_at,rowid")]


def replier(store, enabled=True):
    executor = ManualExecutor()
    return AutoReplier(store, settings(enabled), executor), executor


def test_keyword_reply_renders_variables_and_segments_without_ai(store, calls):
    store.save_keyword_rule("global", "包邮", "{买家昵称}您好######{账号名称}默认包邮")
    inbox = incoming(store, "m1", "包邮吗")
    bot, executor = replier(store)
    bot.tick(now=1004)
    assert queued(store) == []
    bot.tick(now=1006)
    assert queued(store) == ["小王您好", "小店默认包邮"]
    assert decision(store, inbox)[0] == "keyword" and executor.jobs == []


def test_silent_keyword_logs_without_task(store, calls):
    store.save_keyword_rule("global", "广告", "")
    inbox = incoming(store, "m1", "看看广告")
    replier(store)[0].tick(now=1010)
    assert decision(store, inbox) == ("keyword", "命中但不回复") and queued(store) == []


def test_ai_runs_in_executor_with_context_excluding_current_message(store, calls):
    incoming(store, "m0", "在吗", received=900)
    store.skip_auto_reply(store.db.execute("SELECT id FROM inbox_messages").fetchone()[0], "TEST", now=901)
    inbox = incoming(store, "m1", "这个怎么用", received=1000)
    bot, executor = replier(store)
    bot.tick(now=1010)
    bot.tick(now=1011)
    assert len(executor.jobs) == 1 and queued(store) == []
    executor.run_all()
    bot.tick(now=1012)
    assert queued(store) == ["AI 回答"]
    assert decision(store, inbox) == ("ai", "default")
    assert calls[0]["context"] == [{"role": "buyer", "text": "在吗"}]
    assert calls[0]["item_summary"] == "" and calls[0]["bargain_count"] == 0
    # 未配置知识库时不带知识库。
    assert calls[0]["knowledge"] is None


def test_ai_gets_latest_knowledge_and_logs_sections_read(store, monkeypatch, tmp_path, caplog):
    seen = []

    def fake(settings, text, **kwargs):
        seen.append(kwargs["knowledge"])
        return AiReply("24 小时内发", "default", 0, "model", ("发货",))

    monkeypatch.setattr(auto_reply, "generate_reply", fake)
    path = tmp_path / "知识库.md"
    path.write_bytes("# 发货\n当天发".encode())
    executor = ManualExecutor()
    bot = AutoReplier(store, settings(), executor, knowledge=KnowledgeLoader(path))
    incoming(store, "m1", "多久发货", received=1000)
    bot.tick(now=1010)
    executor.run_all()
    with caplog.at_level(logging.INFO, logger="goofish_bridge"):
        bot.tick(now=1011)
    assert seen[0].catalog() == ["发货"] and queued(store) == ["24 小时内发"]
    assert "AI 查阅知识库：发货" in caplog.text


def test_bargain_round_is_recorded_and_passed_back(store, monkeypatch):
    replies = iter([AiReply("不能少哦", "price", 1, "model"), AiReply("最低价啦", "price", 4, "bargain_limit")])
    seen = []

    def fake(settings, text, **kwargs):
        seen.append(kwargs["bargain_count"])
        return next(replies)

    monkeypatch.setattr(auto_reply, "generate_reply", fake)
    bot, executor = replier(store)
    first = incoming(store, "m1", "便宜点", received=1000)
    bot.tick(now=1010)
    executor.run_all()
    bot.tick(now=1011)
    assert store.bargain_count("A1", "uid-a", "chat") == 1
    second = incoming(store, "m2", "再少点", received=1020)
    bot.tick(now=1030)
    executor.run_all()
    bot.tick(now=1031)
    assert seen == [0, 1]
    assert decision(store, first) == ("ai", "price") and decision(store, second) == ("bargain_limit", "price")
    assert store.bargain_count("A1", "uid-a", "chat") == 4


@pytest.mark.parametrize(("error", "detail"), [(AiError("TIMEOUT", "超时"), "AI_TIMEOUT"),
                                               (RuntimeError("boom"), "AI_ERROR:RuntimeError")])
def test_ai_failure_falls_back_to_default_once_per_chat(store, monkeypatch, error, detail):
    def fail(settings, text, **kwargs):
        raise error

    monkeypatch.setattr(auto_reply, "generate_reply", fail)
    store.save_default_reply("global", "{买家昵称}稍等")
    bot, executor = replier(store)
    first = incoming(store, "m1", received=1000)
    bot.tick(now=1010)
    executor.run_all()
    bot.tick(now=1011)
    assert queued(store) == ["小王稍等"] and decision(store, first) == ("default", detail)
    second = incoming(store, "m2", received=1020)
    bot.tick(now=1030)
    executor.run_all()
    bot.tick(now=1031)
    assert queued(store) == ["小王稍等"] and decision(store, second) == ("skipped", f"NO_REPLY:{detail}")


def test_ai_disabled_uses_default_or_skips(store, calls):
    bot, executor = replier(store, enabled=False)
    first = incoming(store, "m1", received=1000)
    bot.tick(now=1010)
    assert decision(store, first) == ("skipped", "NO_REPLY:AI_DISABLED")
    store.save_default_reply("global", "已收到", once_per_chat=False)
    second = incoming(store, "m2", received=1020)
    bot.tick(now=1030)
    assert decision(store, second) == ("default", "AI_DISABLED") and executor.jobs == [] and calls == []


def test_tick_uses_latest_ai_settings_from_reloader(store, calls):
    # 服务运行中界面填好 AI 设置：下一轮调度即改用 AI，不用重启服务。
    class Reloader:
        value = settings(enabled=False)

        def current(self):
            return self.value

    reloader, executor = Reloader(), ManualExecutor()
    bot = AutoReplier(store, settings(), executor, reloader=reloader)
    first = incoming(store, "m1", received=1000)
    bot.tick(now=1010)
    assert decision(store, first) == ("skipped", "NO_REPLY:AI_DISABLED") and executor.jobs == []
    reloader.value = settings()
    incoming(store, "m2", received=1020)
    bot.tick(now=1030)
    assert len(executor.jobs) == 1 and executor.jobs[0][2][0] is reloader.value


@pytest.mark.parametrize(("text", "kind"), [("订单卡片", "card"), ("客户发送了一张图片", "image"), ("  ", "text")])
def test_non_text_messages_are_not_answered(store, calls, text, kind):
    inbox = incoming(store, "m1", text, kind=kind)
    replier(store)[0].tick(now=1010)
    assert decision(store, inbox) == ("skipped", "UNSUPPORTED_TYPE") and calls == []


@pytest.mark.parametrize("text", ["[不想宝贝被砍价?设置不砍价回复  ]", "[图片]", "[我已付款，等待你发货]", "[微笑]"])
def test_bracketed_notice_is_not_answered(store, calls, text):
    # 2026-11-20 真机：我方回复提到价格后闲鱼推送该提示，发送者为买家 UID，曾被当成议价消息循环回复。
    store.save_keyword_rule("global", "砍价", "不议价")
    inbox = incoming(store, "m1", text)
    bot, executor = replier(store)
    bot.tick(now=1010)
    assert decision(store, inbox) == ("skipped", "SYSTEM_NOTICE")
    assert executor.jobs == [] and queued(store) == []


def test_notice_does_not_supersede_buyer_message(store, calls):
    buyer = incoming(store, "m1", "能便宜点吗", received=1000)
    notice = incoming(store, "m2", "[不想宝贝被砍价?设置不砍价回复  ]", received=1002)
    bot, executor = replier(store)
    bot.tick(now=1010)
    assert decision(store, notice) == ("skipped", "SYSTEM_NOTICE")
    assert [job[2][1] for job in executor.jobs] == ["能便宜点吗"]
    executor.run_all()
    bot.tick(now=1012)
    assert decision(store, buyer) == ("ai", "default") and queued(store) == ["AI 回答"]


def test_after_takeover_ai_steps_in_when_nobody_replies_within_wait(store, calls):
    store.mark_manual("A1", "uid-a", "chat", "闲鱼App人工回复", now=900)
    inbox = incoming(store, "m1", "最低多少", received=1000)
    bot, executor = replier(store)
    # 默认等 30 秒（HUMAN_WAIT_SECONDS）。
    bot.tick(now=1029)
    assert decision(store, inbox) is None and executor.jobs == []
    bot.tick(now=1030)
    assert len(executor.jobs) == 1
    executor.run_all()
    bot.tick(now=1031)
    assert decision(store, inbox) == ("ai", "default") and queued(store) == ["AI 回答"]


def test_takeover_reply_within_wait_keeps_ai_silent(store, calls):
    store.mark_manual("A1", "uid-a", "chat", "闲鱼App人工回复", now=900)
    inbox = incoming(store, "m1", "最低多少", received=1000)
    bot, executor = replier(store)
    store.mark_manual("A1", "uid-a", "chat", "闲鱼App人工回复", now=1020)
    bot.tick(now=1070)
    assert decision(store, inbox) == ("skipped", "HUMAN_REPLIED") and executor.jobs == []


def test_ai_context_only_covers_recent_window(store, calls):
    old = incoming(store, "m0", "能同时管理几个店铺", received=1000)
    store.skip_auto_reply(old, "TEST", now=1001)
    incoming(store, "m1", "这个怎么用", received=1000 + auto_reply.CONTEXT_WINDOW + 10)
    bot, executor = replier(store)
    bot.tick(now=1000 + auto_reply.CONTEXT_WINDOW + 20)
    executor.run_all()
    assert calls[0]["context"] == []


def test_paused_chat_skips_before_calling_ai(store, calls):
    store.pause_chat("A1", "uid-a", "chat", "App 人工回复", now=990)
    inbox = incoming(store, "m1")
    bot, executor = replier(store)
    bot.tick(now=1010)
    assert decision(store, inbox) == ("skipped", "PAUSED") and executor.jobs == []


def test_newer_message_during_ai_supersedes_old_answer(store, calls):
    bot, executor = replier(store)
    first = incoming(store, "m1", "问题一", received=1000)
    bot.tick(now=1010)
    second = incoming(store, "m2", "问题二", received=1011)
    executor.run_all()
    bot.tick(now=1012)
    assert decision(store, first) == ("skipped", "SUPERSEDED") and queued(store) == []
    bot.tick(now=1020)
    executor.run_all()
    bot.tick(now=1021)
    assert decision(store, second) == ("ai", "default") and queued(store) == ["AI 回答"]


def test_ai_uses_local_item_notes_without_waiting(store, calls):
    store.save_item_note("777", "支持多店铺\n标价试用一周", title="红薯多店发笔记", price="9.9")
    bot, executor = replier(store)
    incoming(store, "m1", item="777", received=1000)
    bot.tick(now=1010)
    executor.run_all()
    assert calls[0]["item_summary"] == "标题：红薯多店发笔记\n价格：¥9.9\n支持多店铺\n标价试用一周"


def test_item_context_includes_synced_description():
    note = {"title": "键盘", "price": "199", "notes": "", "description": "九成新，青轴"}
    assert auto_reply.item_context(note) == "标题：键盘\n价格：¥199\n闲鱼描述：九成新，青轴"
    # 有描述时本人资料标为补充资料，便于 AI 区分来源。
    assert auto_reply.item_context(note | {"notes": "可以面交"}) == (
        "标题：键盘\n价格：¥199\n闲鱼描述：九成新，青轴\n补充资料：可以面交")


def test_message_without_item_id_uses_chat_item_notes(store, calls):
    store.save_item_note("777", "只写了资料没写标题")
    bot, executor = replier(store)
    first = incoming(store, "m1", item="777", received=1000)
    store.skip_auto_reply(first, "TEST", now=1001)
    incoming(store, "m2", "后续没带商品 ID", received=1010)
    bot.tick(now=1020)
    executor.run_all()
    assert calls[0]["item_summary"] == "只写了资料没写标题"


def test_item_without_notes_gives_empty_context(store, calls):
    bot, executor = replier(store)
    incoming(store, "m1", item="888", received=1000)
    bot.tick(now=1010)
    executor.run_all()
    assert calls[0]["item_summary"] == ""


def test_inflight_limit(store, calls):
    bot, executor = replier(store)
    for index in range(auto_reply.MAX_INFLIGHT + 2):
        store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=f"m{index}",
                          customer_uid=f"b{index}", cid=f"c{index}", text="问", source_time=1000,
                          received_at=1000, parse_state="OK", message_type="text"))
    bot.tick(now=1010)
    assert len(executor.jobs) == auto_reply.MAX_INFLIGHT
    executor.run_all()
    bot.tick(now=1011)
    assert len(executor.jobs) == auto_reply.MAX_INFLIGHT + 2


@pytest.mark.parametrize("account", ["", "A1"])
def test_switch_off_skips_before_and_during_ai(store, calls, account):
    bot, executor = replier(store)
    first = incoming(store, "m1", received=1000)
    bot.tick(now=1010)
    store.set_auto_reply_enabled(account, False)
    executor.run_all()
    bot.tick(now=1011)
    assert decision(store, first) == ("skipped", "AUTO_REPLY_OFF") and queued(store) == []
    second = incoming(store, "m2", received=1020)
    bot.tick(now=1030)
    assert decision(store, second) == ("skipped", "AUTO_REPLY_OFF") and len(executor.jobs) == 1
    # 重新开启后只处理新消息，关闭期间的消息不补回。
    store.set_auto_reply_enabled(account, True)
    bot.tick(now=1031)
    assert decision(store, second) == ("skipped", "AUTO_REPLY_OFF") and len(executor.jobs) == 1


def test_new_account_defaults_off(tmp_path, calls):
    fresh = Store(tmp_path / "fresh.sqlite")
    try:
        fresh.bind_account("A1", "uid-a", "小店", now=100)
        bot, executor = replier(fresh)
        first = incoming(fresh, "m1", received=1000)
        bot.tick(now=1010)
        assert decision(fresh, first) == ("skipped", "AUTO_REPLY_OFF") and executor.jobs == []
    finally:
        fresh.close()
