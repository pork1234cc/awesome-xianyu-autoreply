"""跨进程入站身份检查与数据库提交确认。"""

import queue
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from goofish_bridge import store as store_module
from goofish_bridge.store import Store
from goofish_bridge.supervisor import (
    WORKER_START_INTERVAL,
    IdentityConflictError,
    build_auto_replier,
    dispatch_account,
    drain_local_events,
    drain_worker_events,
    handle_worker_event,
    pop_due,
    purge_if_due,
    queue_auto_shipments,
    stagger_starts,
)
from tests.test_bridge_store import incoming


def test_ipc_ack_only_after_persist(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        channel = queue.Queue()
        item = dict(id="receipt", kind="incoming", account="A1", uid="uid-a", payload=incoming(), durable=True)
        handle_worker_event(store, item, {"A1": channel})
        assert store.db.execute("SELECT count(*) FROM inbox_messages").fetchone()[0] == 1
        assert channel.get_nowait() == {"kind": "committed", "id": "receipt"}
    finally:
        store.close()


def test_payload_cannot_impersonate_another_account(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        store.bind_account("A2", "uid-b", "账号二", now=100)
        channel = queue.Queue()
        item = dict(id="receipt", kind="incoming", account="A1", uid="uid-a",
                    payload=incoming("A2", "uid-b"), durable=True)
        with pytest.raises(ValueError):
            handle_worker_event(store, item, {"A1": channel})
        assert channel.empty()
        assert store.db.execute("SELECT count(*) FROM inbox_messages").fetchone()[0] == 0
    finally:
        store.close()


def test_test_mode_filters_other_customers(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        channel = queue.Queue()
        item = dict(id="receipt", kind="incoming", account="A1", uid="uid-a", payload=incoming(), durable=True)
        handle_worker_event(store, item, {"A1": channel}, test_customer="different-test-buyer")
        assert store.db.execute("SELECT count(*) FROM inbox_messages").fetchone()[0] == 0
        assert not channel.empty()
    finally:
        store.close()


def test_takeover_event_marks_human_priority_and_item_event_is_rejected(tmp_path):
    store = Store(tmp_path / "bridge.sqlite", manual_pause_seconds=60)
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        channel = queue.Queue()
        handle_worker_event(store, dict(id="t", kind="takeover", account="A1", uid="uid-a",
                                        payload={"cid": "chat"}, durable=True), {"A1": channel})
        assert not store.chat_paused("A1", "uid-a", "chat")
        assert store._chat_state("A1", "uid-a", "chat")["manual_reason"] == "闲鱼App人工回复"
        assert store._chat_state("A1", "uid-a", "chat")["manual_at"] > 0
        assert channel.get_nowait() == {"kind": "committed", "id": "t"}
        # 带正文的接管事件同时记录 App 回复；旧版只带 cid 的事件仍只标记人工优先。
        handle_worker_event(store, dict(id="t2", kind="takeover", account="A1", uid="uid-a", durable=False,
                                        payload={"cid": "chat", "source_message_id": "own-1", "text": "包邮的"}), {})
        assert [tuple(r) for r in store.db.execute("SELECT cid,text FROM app_replies")] == [("chat", "包邮的")]
        # 商品详情拉取已移除，旧版账号进程的 item 事件按未知类型拒绝。
        with pytest.raises(ValueError, match="未知"):
            handle_worker_event(store, dict(id="i", kind="item", account="A1", uid="uid-a", durable=False,
                                            payload={"item_id": "777", "summary": "x", "error": ""}), {})
        with pytest.raises(ValueError, match="UID"):
            handle_worker_event(store, dict(id="x", kind="takeover", account="A1", uid="other",
                                            payload={"cid": "chat"}, durable=False), {})
    finally:
        store.close()


def test_history_reply_event_records_seller_message_without_takeover(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        at = time.time() - 60
        handle_worker_event(store, dict(id="h", kind="history_reply", account="A1", uid="uid-a", durable=False,
                                        payload={"cid": "chat", "source_message_id": "own-1", "text": "在的",
                                                 "source_time": at}), {})
        handle_worker_event(store, dict(id="i", kind="history_reply", account="A1", uid="uid-a", durable=False,
                                        payload={"cid": "chat", "source_message_id": "own-2", "text": "[图片]",
                                                 "source_time": at + 1, "image_url": "https://img.alicdn.com/a.jpg"}), {})
        assert [tuple(r) for r in store.db.execute("SELECT cid,text,created_at,image_url FROM app_replies")] == [
            ("chat", "在的", at, ""), ("chat", "[图片]", at + 1, "https://img.alicdn.com/a.jpg")]
        assert store._chat_state("A1", "uid-a", "chat")["manual_at"] == 0
    finally:
        store.close()


def test_session_item_event_records_chat_item(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        channel = queue.Queue()
        event = dict(id="s", kind="session_item", account="A1", uid="uid-a", durable=True,
                     payload={"cid": "chat", "item_id": "555", "title": "耳机"})
        # 测试模式只过滤消息入库；商品记录不涉及客户，照常写入。
        handle_worker_event(store, event, {"A1": channel}, test_customer="test-buyer")
        assert store._chat_state("A1", "uid-a", "chat")["item_title"] == "耳机"
        assert store.chat_item("A1", "uid-a", "chat") == "555"
        assert channel.get_nowait() == {"kind": "committed", "id": "s"}
        pic = "https://img.alicdn.com/bao/a.jpg"
        handle_worker_event(store, {**event, "payload": {"cid": "chat", "item_id": "555", "title": "耳机", "pic": pic}},
                            {"A1": channel})
        assert store.item_pics(["555"]) == {"555": {"pic": pic, "title": "耳机"}}
        assert channel.get_nowait() == {"kind": "committed", "id": "s"}
        with pytest.raises(ValueError, match="商品 ID"):
            handle_worker_event(store, {**event, "payload": {"cid": "chat", "item_id": "x1", "title": ""}},
                                {"A1": channel})
        assert channel.empty()
    finally:
        store.close()


def test_auto_replier_always_built_without_seeding_rules(tmp_path, monkeypatch):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        bridge = {"reply_ttl_seconds": 300}
        # auto_reply.enabled 不再使用：未写或写 false 都创建调度，是否回复由界面按账号开关决定。
        for raw in ({"bridge": bridge}, {"bridge": bridge, "auto_reply": {"enabled": False}}):
            replier = build_auto_replier(SimpleNamespace(root=tmp_path, raw=raw), store, None)
            assert replier.settings.enabled is False and replier.ttl == 300 and replier.human_wait == 30
        assert store.keyword_rules() == [] and store.default_replies() == []
        replier = build_auto_replier(SimpleNamespace(root=tmp_path, raw={"bridge": bridge, "auto_reply": {
            "enabled": True, "human_wait_seconds": 90}}), store, None)
        assert replier.human_wait == 90
        for bad in (0, 300):
            with pytest.raises(ValueError, match="human_wait_seconds"):
                build_auto_replier(SimpleNamespace(root=tmp_path, raw={"bridge": bridge, "auto_reply": {
                    "enabled": True, "human_wait_seconds": bad}}), store, None)
        # 启用 AI 但未填密钥时仍能创建调度，AI 自动禁用。
        monkeypatch.delenv("deepseek_api", raising=False)
        monkeypatch.setenv("deepseek_model", "deepseek-chat")
        replier = build_auto_replier(SimpleNamespace(root=tmp_path, raw={
            "bridge": bridge, "auto_reply": {"enabled": True}, "ai": {"enabled": True}}), store, None)
        assert replier.settings.enabled is False and "密钥未填写" in replier.settings.notice
        # 服务运行中按数据目录的 .env 跟上界面保存的 AI 设置。
        assert replier.reloader.env_path == tmp_path / ".env" and replier.reloader.settings is replier.settings
    finally:
        store.close()


def test_feishu_runtime_is_skipped_when_disabled(monkeypatch):
    from goofish_bridge import supervisor

    def forbidden(*args, **kwargs):
        raise AssertionError("飞书关闭时不得创建飞书连接")

    monkeypatch.setattr(supervisor, "FeishuRuntime", forbidden)
    assert supervisor.start_feishu(SimpleNamespace(raw={"feishu": {"enabled": False}}), queue.Queue()) is None
    started = []

    class Fake:
        def __init__(self, config, events):
            started.append(config)

        def start(self):
            started.append("start")

    monkeypatch.setattr(supervisor, "FeishuRuntime", Fake)
    config = SimpleNamespace(raw={"feishu": {}})
    assert isinstance(supervisor.start_feishu(config, queue.Queue()), Fake) and started == [config, "start"]


def test_session_order_event_records_order_without_delivery(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        channel = queue.Queue()
        event = dict(id="o", kind="session_order", account="A1", uid="uid-a", durable=True,
                     payload={"cid": "chat", "order_id": "1234567890123456789", "item_id": "555", "source": "card"})
        handle_worker_event(store, event, {"A1": channel}, test_customer="test-buyer")
        assert [o["order_id"] for o in store.chat_orders("A1", "uid-a", "chat")] == ["1234567890123456789"]
        assert channel.get_nowait() == {"kind": "committed", "id": "o"}
        # 只记录订单号，不产生任何发送任务。
        assert store.db.execute("SELECT COUNT(*) FROM reply_tasks").fetchone()[0] == 0
        with pytest.raises(ValueError, match="订单号"):
            handle_worker_event(store, {**event, "payload": {"cid": "chat", "order_id": "12a"}}, {"A1": channel})
        assert channel.empty()
    finally:
        store.close()


def test_consign_result_event_finishes_only_own_dispatching_shipment(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        store.bind_account("A2", "uid-b", "账号二", now=100)
        channel = queue.Queue()
        shipment = store.request_shipment("A1", "chat", "1234567890123456789", now=200)
        assert store.claim_shipment("A1", now=201)["id"] == shipment["id"]
        event = dict(id="c", kind="consign_result", account="A2", uid="uid-b", durable=True,
                     payload={"shipment_id": shipment["id"], "state": "DONE", "error": "", "note": ""})
        with pytest.raises(ValueError, match="不属于"):
            handle_worker_event(store, event, {"A2": channel})
        handle_worker_event(store, {**event, "account": "A1", "uid": "uid-a"}, {"A1": channel})
        assert store.shipment(shipment["id"])["state"] == "DONE"
        assert channel.get_nowait() == {"kind": "committed", "id": "c"}
    finally:
        store.close()


def test_auto_shipments_follow_account_switch_test_customer_and_throttle(tmp_path, monkeypatch):
    from goofish_bridge import supervisor

    monkeypatch.setattr(supervisor, "_auto_ship_checked", {})
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        store.save_item_note("555", "", delivery_text="网盘链接", auto_ship=True)
        for cid, buyer, order in (("c1", "buyer-1", "1000001"), ("c2", "buyer-2", "1000002")):
            store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=f"pay-{cid}",
                              customer_uid=buyer, cid=cid, text="我已付款，等待你发货", source_time=time.time(),
                              received_at=time.time(), parse_state="OK", message_type="card", item_id="",
                              customer_name="交易消息"))
            store.record_chat_order("A1", "uid-a", cid, order, item_id="555")
        queue_auto_shipments(store, "A1", now=0)
        assert store.shipments("A1") == []  # 总开关默认关
        store.set_auto_ship_enabled("A1", True)
        queue_auto_shipments(store, "A1", now=1)
        assert store.shipments("A1") == []  # 5 秒内不重复查
        queue_auto_shipments(store, "A1", test_customer="buyer-2", now=10)
        shipped = store.shipments("A1")
        assert [(s["order_id"], s["source"], s["trade_text"]) for s in shipped] == [("1000002", "auto", "网盘链接")]
        queue_auto_shipments(store, "A1", now=20)
        assert sorted(s["order_id"] for s in store.shipments("A1")) == ["1000001", "1000002"]
    finally:
        store.close()


def test_workers_start_one_by_one():
    # 账号进程依次启动，不同时请求比特本地接口。
    schedule = stagger_starts(["A1", "A2", "A3"], 100.0)
    assert pop_due(schedule, 100.0) == ["A1"]
    assert pop_due(schedule, 100.0 + WORKER_START_INTERVAL - 0.1) == []
    assert pop_due(schedule, 100.0 + WORKER_START_INTERVAL) == ["A2"]
    assert pop_due(schedule, 200.0) == ["A3"]
    assert schedule == {} and pop_due(schedule, 300.0) == []


def test_due_workers_return_in_scheduled_order():
    # 重启排期与首次启动混在一起时按时间先后启动。
    schedule = {"A1": 112.5, "A2": 102.0, "A3": 150.0}
    assert pop_due(schedule, 120.0) == ["A2", "A1"]
    assert schedule == {"A3": 150.0}


def test_one_bad_worker_event_does_not_stop_others(tmp_path):
    """单条子进程事件处理失败只记日志并确认，后续事件照常处理，不让整个消息桥退出。"""
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        channel, events = queue.Queue(), queue.Queue()
        events.put(dict(id="bad", kind="result", account="A1", uid="uid-a", durable=True,
                        payload={"task_id": "missing", "state": "SERVER_ACCEPTED", "message_id": "m", "error": ""}))
        events.put(dict(id="good", kind="incoming", account="A1", uid="uid-a", payload=incoming(), durable=True))
        drain_worker_events(store, events, {"A1": channel})
        assert store.db.execute("SELECT count(*) FROM inbox_messages").fetchone()[0] == 1
        assert [channel.get_nowait()["id"], channel.get_nowait()["id"]] == ["bad", "good"]
    finally:
        store.close()


def test_worker_identity_conflict_still_stops_bridge(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        events = queue.Queue()
        events.put(dict(id="x", kind="state", account="A1", uid="uid-other", payload={"state": "ONLINE"},
                        durable=False))
        with pytest.raises(IdentityConflictError):
            drain_worker_events(store, events, {"A1": queue.Queue()})
    finally:
        store.close()


def test_rejected_operator_event_is_committed_with_notice(tmp_path, monkeypatch):
    """飞书回复被业务规则拒绝时，给出提示并确认事件，后续事件照常处理。"""
    import goofish_bridge.supervisor as supervisor

    store = Store(tmp_path / "bridge.sqlite")
    calls = []

    def fake_route(store_, raw, binding, ttl, keys=None):
        calls.append(raw["n"])
        if raw["n"] == 1:
            raise ValueError("引用目标账号绑定已变更，拒绝发送")

    monkeypatch.setattr(supervisor, "route_operator", fake_route)
    try:
        local = queue.Queue()
        first = {"kind": "operator", "raw": {"n": 1, "header": {"event_id": "e1"}}, "committed": threading.Event()}
        second = {"kind": "operator", "raw": {"n": 2, "header": {"event_id": "e2"}}, "committed": threading.Event()}
        local.put(first)
        local.put(second)
        drain_local_events(store, local, {}, ttl=600)
        assert calls == [1, 2]
        assert first["committed"].is_set() and second["committed"].is_set()
        assert "拒绝发送" in first["error"] and "error" not in second
        assert store.db.execute("SELECT count(*) FROM feishu_outbox").fetchone()[0] == 1
    finally:
        store.close()


def test_operator_event_not_committed_when_database_fails(tmp_path, monkeypatch):
    """写库失败不确认，飞书超时后重投，避免丢失本人回复。"""
    import sqlite3

    import goofish_bridge.supervisor as supervisor

    store = Store(tmp_path / "bridge.sqlite")

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(supervisor, "route_card_operator", locked)
    try:
        local = queue.Queue()
        item = {"kind": "card", "raw": {}, "committed": threading.Event()}
        local.put(item)
        drain_local_events(store, local, {}, ttl=600)
        assert not item["committed"].is_set()
    finally:
        store.close()


def test_dispatch_marks_task_failed_when_worker_channel_is_full(tmp_path):
    """任务未交给账号进程即确定未发出，记失败而不是一直停在派发中。"""
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        store.ingest(incoming())
        store.state("A1", "ONLINE")
        task = store.enqueue_local_reply("A1", "chat", "buyer", "你好")
        full = queue.Queue(maxsize=1)
        full.put("占位")
        dispatch_account(store, "A1", full)
        row = store.task(task["task_id"])
        assert row["state"] == "FAILED" and "未发送" in row["error"]
    finally:
        store.close()


def test_worker_restart_budget_resets_after_stable_online_and_gives_notice(tmp_path):
    """重启次数按连续异常计：稳定在线一段时间后清零；用完时提示本人，不再静默停住。"""
    from goofish_bridge import supervisor

    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        counts, pending, online_since = {"A1": 0}, {}, {}
        for _ in range(supervisor.WORKER_RESTART_LIMIT):
            supervisor.on_worker_exit(store, "A1", counts, pending, now=1000)
        assert counts["A1"] == supervisor.WORKER_RESTART_LIMIT and "A1" in pending
        pending.clear()
        supervisor.on_worker_exit(store, "A1", counts, pending, now=1000)
        assert pending == {}
        account = store.account("A1")
        assert account["state"] == "STOPPED" and "停止自动重启" in account["error"]

        store.state("A1", "ONLINE")
        supervisor.track_stability(store, "A1", counts, online_since, now=2000)
        assert counts["A1"] == supervisor.WORKER_RESTART_LIMIT
        supervisor.track_stability(store, "A1", counts, online_since, now=2000 + supervisor.WORKER_STABLE_SECONDS)
        assert counts["A1"] == 0
    finally:
        store.close()


def test_reconnect_stops_only_requested_worker_then_restarts_at_once(tmp_path):
    """设置页重新连接：只停目标账号，退出后立即重启、清零重启次数、删除熔断；已停止自动重启的账号直接启动。"""
    from goofish_bridge import supervisor

    store = Store(tmp_path / "bridge.sqlite")
    try:
        for key, uid in (("A1", "uid-a"), ("A2", "uid-b"), ("A3", "uid-c"), ("A4", "uid-d")):
            store.bind_account(key, uid, key, now=100)
            (tmp_path / "accounts" / key).mkdir(parents=True)
            (tmp_path / "accounts" / key / "circuit.json").write_text('{"until": 9999999999}', encoding="utf-8")
        keys = ["A1", "A2", "A3"]
        stops = {key: threading.Event() for key in ("A1", "A2")}
        processes, reconnecting, pending = dict.fromkeys(("A1", "A2")), {}, {}
        counts = {"A1": 2, "A2": 1, "A3": supervisor.WORKER_RESTART_LIMIT}
        # A3 已停止自动重启（不在运行），A4 不在本次监控中。
        for key in ("A1", "A3", "A4"):
            store.request_reconnect(key)
        supervisor.take_reconnects(store, tmp_path, keys, processes, stops, reconnecting, counts, pending, now=1000)
        assert stops["A1"].is_set() and not stops["A2"].is_set()
        assert reconnecting == {"A1": 1000 + supervisor.RECONNECT_STOP_SECONDS}
        assert pending == {"A3": 1000} and counts == {"A1": 0, "A2": 1, "A3": 0}
        circuit = lambda key: (tmp_path / "accounts" / key / "circuit.json").exists()  # noqa: E731
        # 运行中的账号退出后才删熔断；未运行的立即删；不在监控中的不动。
        assert circuit("A1") and not circuit("A3") and circuit("A4")
        assert store.take_reconnect_requests() == []

        # 等待退出期间重复点击不重复处理。
        store.request_reconnect("A1")
        supervisor.take_reconnects(store, tmp_path, keys, processes, stops, reconnecting, counts, pending, now=1001)
        assert reconnecting == {"A1": 1000 + supervisor.RECONNECT_STOP_SECONDS}

        supervisor.clear_circuit(tmp_path, "A1")
        supervisor.on_worker_exit(store, "A1", counts, pending, now=1005, reconnect=True)
        assert pending["A1"] == 1005 and counts["A1"] == 0 and not circuit("A1")
    finally:
        store.close()


def test_account_avatar_event_updates_only_matching_account(tmp_path):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        store.bind_account("A2", "uid-b", "账号二", now=100)
        handle_worker_event(store, dict(id="v", kind="account_avatar", account="A1", uid="uid-a", durable=False,
                                        payload={"url": "https://img.alicdn.com/shop.jpg"}), {})
        rows = dict(store.db.execute("SELECT account_key,avatar_url FROM accounts").fetchall())
        assert rows == {"A1": "https://img.alicdn.com/shop.jpg", "A2": ""}
        # 不合格地址记为空；UID 不符的不写。
        store.set_account_avatar("A1", "uid-a", "http://img.alicdn.com/shop.jpg")
        store.set_account_avatar("A2", "uid-x", "https://img.alicdn.com/x.jpg")
        rows = dict(store.db.execute("SELECT account_key,avatar_url FROM accounts").fetchall())
        assert rows == {"A1": "", "A2": ""}
    finally:
        store.close()


def test_account_nickname_replaces_window_name_and_survives_rebind(tmp_path):
    """2026-11-25 用户要求界面显示闲鱼昵称：取得昵称前显示比特窗口名，取得后显示昵称，重新绑定也不被窗口名覆盖。"""
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "窗口名", now=100)
        assert store.account("A1")["name"] == "窗口名"
        handle_worker_event(store, dict(id="v", kind="account_avatar", account="A1", uid="uid-a", durable=False,
                                        payload={"url": "", "nickname": "闲鱼昵称"}), {})
        assert (store.account("A1")["name"], store.account("A1")["nickname"]) == ("闲鱼昵称", "闲鱼昵称")
        store.bind_account("A1", "uid-a", "改过的窗口名", now=200)
        assert store.account("A1")["name"] == "闲鱼昵称"
        # 本次没取到昵称（空或超长）时保留原名称；UID 不符的不写。
        store.set_account_avatar("A1", "uid-a", "", "")
        store.set_account_avatar("A1", "uid-a", "", "长" * 51)
        store.set_account_avatar("A1", "uid-x", "", "别人")
        assert store.account("A1")["name"] == "闲鱼昵称"
        # 旧版账号进程不带昵称字段时只更新头像。
        handle_worker_event(store, dict(id="w", kind="account_avatar", account="A1", uid="uid-a", durable=False,
                                        payload={"url": "https://img.alicdn.com/shop.jpg"}), {})
        assert (store.account("A1")["name"], store.account("A1")["avatar_url"]) == (
            "闲鱼昵称", "https://img.alicdn.com/shop.jpg")
    finally:
        store.close()


def test_own_avatar_due_only_when_never_queried_or_expired(tmp_path):
    """2026-11-26 用户要求本店头像保存时间拉长：查过（含没取到头像）30 天内启动不再查。"""
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        assert store.own_avatar_due("A1", now=1000) is True
        store.set_account_avatar("A1", "uid-a", "", now=1000)
        refresh = store_module.OWN_AVATAR_REFRESH_SECONDS
        assert refresh == 30 * 86400
        assert store.own_avatar_due("A1", now=1000 + refresh) is False
        assert store.own_avatar_due("A1", now=1001 + refresh) is True
        # UID 不符的不写，也不刷新查询时间。
        store.set_account_avatar("A1", "uid-x", "", now=5000 + refresh)
        assert store.own_avatar_due("A1", now=1001 + refresh) is True
    finally:
        store.close()


def test_customer_avatar_event_is_rejected(tmp_path):
    """2026-11-26 起不再查买家头像，账号进程不再上报 customer_avatar。"""
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        with pytest.raises(ValueError, match="未知子进程事件"):
            handle_worker_event(store, dict(id="v", kind="customer_avatar", account="A1", uid="uid-a", durable=False,
                                            payload={"customer_uid": "buyer", "url": "https://img.alicdn.com/a.jpg"}),
                                {})
    finally:
        store.close()


def test_upgrade_drops_customer_avatars_and_keeps_queried_shop_avatar(tmp_path):
    """旧库升级：删除买家头像表；已有本店头像的账号按刚查过计，升级后启动不再查。"""
    path = tmp_path / "bridge.sqlite"
    store = Store(path)
    store.bind_account("A1", "uid-a", "账号一", now=100)
    store.bind_account("A2", "uid-b", "账号二", now=100)
    store.close()
    db = sqlite3.connect(path)
    with db:
        db.execute("ALTER TABLE accounts DROP COLUMN avatar_at")
        db.execute("UPDATE accounts SET avatar_url='https://img.alicdn.com/shop.jpg' WHERE account_key='A1'")
        db.execute("CREATE TABLE customer_avatars (customer_uid TEXT PRIMARY KEY, avatar_url TEXT, updated_at REAL)")
    db.close()
    store = Store(path)
    try:
        assert store.db.execute("SELECT name FROM sqlite_master WHERE name='customer_avatars'").fetchone() is None
        assert (store.own_avatar_due("A1"), store.own_avatar_due("A2")) == (False, True)
    finally:
        store.close()


def test_purge_if_due_runs_once_a_day_and_survives_database_errors(tmp_path, monkeypatch):
    store = Store(tmp_path / "bridge.sqlite")
    try:
        store.bind_account("A1", "uid-a", "账号一", now=100)
        old = time.time() - 40 * 86400
        store.ingest(incoming() | {"source_time": old, "received_at": old})
        assert purge_if_due(store) == {"chats": 1, "inbox_messages": 1, "feishu_cards": 1, "feishu_outbox": 1,
                                       "sync_state": 1}
        assert purge_if_due(store) is None  # 24 小时内不再清理

        def broken(now=None):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(store, "purge_due", lambda now=None: True)
        monkeypatch.setattr(store, "purge_expired", broken)
        assert purge_if_due(store) is None
    finally:
        store.close()


def test_main_loop_removes_stop_request_on_exit(tmp_path, monkeypatch):
    """消息桥退出后删除停止请求，数据目录不留残留文件；启动前已有的旧请求不会让主循环立即退出。"""
    from goofish_bridge import supervisor
    from goofish_bridge.config import Config

    monkeypatch.setenv("FEISHU_ENABLED", "")
    (tmp_path / "stop.request").write_text("旧请求", encoding="utf-8")
    started = time.monotonic()
    supervisor._run_locked(Config.load(tmp_path), [], "stop.request", None, 1)
    assert time.monotonic() - started >= 1
    assert not (tmp_path / "stop.request").exists()
