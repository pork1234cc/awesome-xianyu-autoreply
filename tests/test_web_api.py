"""桌面界面本地接口：令牌与 Host 校验、会话回复与接管、规则维护、运行开关、启停操作和错误处理。"""

import asyncio
import contextlib
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
from http.server import HTTPServer
from types import SimpleNamespace

import pytest
import requests

from goofish_bridge import __version__, ai_client, ai_providers, monitor_selection, web_api
from goofish_bridge.store import Store
from goofish_bridge.web_api import Api, BridgeControl, make_handler, serve

TOKEN = "test-token"


class Server:
    def __init__(self, tmp_path, config_raw, control):
        self.ready, self.error = threading.Event(), None
        self.alive = True
        self.thread = threading.Thread(target=self._serve, args=(tmp_path, config_raw, control), daemon=True)
        self.thread.start()
        assert self.ready.wait(10)
        self.http = requests.Session()
        self.http.trust_env = False

    def _serve(self, tmp_path, config_raw, control):
        # Store 连接只能在创建它的线程使用，与正式服务一致在服务线程内创建。
        self.store = Store(tmp_path / "bridge.sqlite")
        self.store.bind_account("A1", "uid-a", "小店", now=100)
        # 会话列表只显示最近同步天数内的会话，测试消息用当前时间。
        now = time.time()
        self.store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="m1", customer_uid="buyer",
                               cid="chat", text="在吗", source_time=now, received_at=now, parse_state="OK",
                               message_type="text", customer_name="小王"))
        evidence = lambda root: {"alive": self.alive, "heartbeat_fresh": True, "phase": "RUNNING",  # noqa: E731
                                 "feishu_online": False, "accounts": [{"key": "A1", "state": "ONLINE"}]}
        api = Api(tmp_path, config_raw, self.store, control, bridge_evidence=evidence)
        self.server = HTTPServer(("127.0.0.1", 0), make_handler(api, TOKEN))
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.ready.set()
        self.server.serve_forever(poll_interval=0.05)
        self.store.close()

    def get(self, path, token=TOKEN, **kwargs):
        return self.http.get(self.url + path, headers={"X-Token": token, **kwargs.pop("headers", {})}, **kwargs)

    def post(self, path, payload, token=TOKEN, **kwargs):
        return self.http.post(self.url + path, json=payload, headers={"X-Token": token}, **kwargs)

    def close(self):
        self.server.shutdown()
        self.thread.join(5)


class FakeRunner:
    def __init__(self, release=None):
        self.calls, self.release = [], release

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        if self.release:
            self.release.wait(5)
        return SimpleNamespace(stdout='日志\n{"ok": true, "code": "RUNNING"}\n')


@pytest.fixture
def server(tmp_path, monkeypatch):
    # 开启自动回复会把 FEISHU_ENABLED 写进进程环境变量，先登记以便测试结束还原。
    monkeypatch.setenv("FEISHU_ENABLED", "")
    monkeypatch.setenv("deepseek_api", "sk-secret")
    monkeypatch.setenv("deepseek_model", "deepseek-chat")
    config = {"bridge": {"reply_ttl_seconds": 300}, "auto_reply": {"enabled": True}, "ai": {"enabled": True}}
    instance = Server(tmp_path, config, BridgeControl(tmp_path, python="python", runner=FakeRunner()))
    yield instance
    instance.close()


def test_status_reports_ai_auto_disabled_when_key_missing(server, monkeypatch):
    monkeypatch.delenv("deepseek_api", raising=False)
    ai = server.get("/api/status").json()["ai"]
    assert ai["enabled"] is False and ai["error"] == "" and "密钥未填写" in ai["notice"]
    # 密钥和模型名都没填视为不使用 AI，不给界面横幅提示。
    monkeypatch.delenv("deepseek_model")
    ai = server.get("/api/status").json()["ai"]
    assert ai["enabled"] is False and ai["notice"] == ""


def _page_prefs(server):
    """页面 <html> 上写好的主题与界面记忆项。"""
    match = re.search(r'<html lang="zh-CN" data-theme="(\w+)" data-prefs="([^"]*)">', server.http.get(server.url + "/").text)
    return match[1], json.loads(html.unescape(match[2]))


def test_ui_prefs_are_saved_in_data_dir_and_rendered_into_page(server, tmp_path):
    """2026-11-26：桌面窗口每次启动端口不同且为无痕模式，localStorage 重启即丢。
    主题、每页条数、折叠、同步账号改存数据目录，页面打开时由服务端写好，只有本人再改才变。"""
    assert _page_prefs(server) == ("system", {})
    for key, value in [("theme", "dark"), ("rulePageSize", 20), ("windowPageSize", 50),
                       ("fold", {"list": True, "ctx": False}), ("syncAccounts", ["A1", "A2"])]:
        assert server.post("/api/ui/prefs", {"key": key, "value": value}).json() == {"ok": True, "value": value}
    saved = {"theme": "dark", "rulePageSize": 20, "windowPageSize": 50,
             "fold": {"list": True, "ctx": False}, "syncAccounts": ["A1", "A2"]}
    assert json.loads((tmp_path / "ui_prefs.json").read_text(encoding="utf-8")) == saved
    assert _page_prefs(server) == ("dark", saved)
    # 账号编号里有引号等字符时页面属性照样转义，不会截断。
    assert server.post("/api/ui/prefs", {"key": "syncAccounts", "value": ['a"><b']}).status_code == 200
    assert _page_prefs(server)[1]["syncAccounts"] == ['a"><b']
    for key, value in [("theme", "blue"), ("rulePageSize", 30), ("rulePageSize", True), ("fold", {"list": 1}),
                       ("syncAccounts", "A1"), ("unknown", 1)]:
        bad = server.post("/api/ui/prefs", {"key": key, "value": value})
        assert bad.status_code == 400 and "界面设置" in bad.json()["error"]
    assert server.post("/api/ui/prefs", {"key": "theme", "value": "light"}, token="").status_code == 401
    # 文件里个别项无效时只丢弃该项；整个文件损坏时全部按默认。
    (tmp_path / "ui_prefs.json").write_text('{"theme": "blue", "itemPageSize": 20}', encoding="utf-8")
    assert _page_prefs(server) == ("system", {"itemPageSize": 20})
    (tmp_path / "ui_prefs.json").write_text("{", encoding="utf-8")
    assert _page_prefs(server) == ("system", {})


def test_api_requires_token_and_local_host(server):
    assert server.get("/api/status", token="").status_code == 401
    assert server.get("/api/status", token="wrong").status_code == 401
    assert server.get("/api/status", headers={"Host": "evil.example:80"}).status_code == 403
    assert server.get("/api/nothing").status_code == 404


def test_status_reports_bridge_accounts_and_ai_without_secret(server):
    body = server.get("/api/status").json()
    assert body["ok"] and body["bridge"]["phase"] == "RUNNING"
    assert body["accounts"][0]["account_key"] == "A1" and body["accounts"][0]["auto_reply_enabled"] is False
    assert body["ai"] == {"enabled": True, "model": "deepseek-chat", "max_bargain_rounds": 3, "error": "",
                          "notice": ""}
    assert (body["auto_reply"]["enabled_count"], body["auto_reply"]["account_count"]) == (0, 1)
    assert body["feishu"] == {"enabled": True} and "deleted_count" not in body
    assert "sk-secret" not in json.dumps(body)
    assert body["accounts"][0]["avatar_url"] == ""


def test_status_reports_unread_chats_per_account(server, tmp_path):
    """2026-11-24 用户要求：左侧账号栏头像右上角显示未读会话数，打开会话后减少。"""
    unread = lambda: server.get("/api/status").json()["accounts"][0]["unread"]  # noqa: E731
    assert unread() == 1
    assert server.post("/api/chats/read", {"account": "A1", "cid": "chat"}).json()["ok"]
    assert unread() == 0
    # Store 连接不能跨线程使用，测试线程另开连接写入同一数据库。
    seed = Store(tmp_path / "bridge.sqlite")
    later = time.time() + 5
    seed.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="new", customer_uid="buyer",
                     cid="chat", text="还在吗", source_time=later, received_at=later,
                     parse_state="OK", message_type="text", customer_name="小王"))
    seed.close()
    assert unread() == 1


def test_customer_note_edits_only_local_annotation(server):
    target = dict(account="A1", account_uid="uid-a", cid="chat", customer="buyer")
    before = server.get("/api/chats").json()["chats"][0]
    assert before["unread"] and not before["customer_flag"] and not before["customer_note"]
    messages = server.get("/api/transcript", params=target).json()
    for flag, note in [("red", "  <老客户>  "), ("", "跟进"), ("purple", "  "), ("", "")]:
        assert server.post("/api/chats/note", dict(target, flag=flag, note=note)).json()["ok"]
        chat = server.get("/api/chats").json()["chats"][0]
        assert chat == dict(before, customer_flag=flag, customer_note=note.strip())
    assert server.get("/api/transcript", params=target).json() == messages


def test_customer_note_rejects_invalid_or_stale_target_and_keeps_saved_content(server):
    payload = dict(account="A1", account_uid="uid-a", cid="chat", customer="buyer", flag="green", note="待跟进")
    assert server.post("/api/chats/note", payload, token="").status_code == 401
    assert server.post("/api/chats/note", payload).json()["ok"]
    for change in ({"account": "A2"}, {"account_uid": "old"}, {"cid": "other"}, {"customer": "other"},
                   {"customer": []}, {"flag": "#fff"}, {"flag": []}, {"note": None}, {"note": "长" * 201},
                   {"note": "一\n二"}):
        assert server.post("/api/chats/note", {**payload, **change}).status_code == 400
    assert server.post("/api/chats/note", {"account": "A1"}).status_code == 400
    chat = server.get("/api/chats").json()["chats"][0]
    assert (chat["customer_flag"], chat["customer_note"]) == ("green", "待跟进")


def test_reply_enqueues_local_task_and_marks_human_priority(server):
    chats = server.get("/api/chats").json()["chats"]
    assert [(c["cid"], c["customer_name"], c["paused_until"]) for c in chats] == [("chat", "小王", 0)]
    assert server.post("/api/reply", {"account": "A1", "cid": "chat", "customer": "buyer",
                                      "text": "我来回复"}).json()["ok"]
    messages = server.get("/api/transcript", params={"account": "A1", "cid": "chat", "customer": "buyer"}).json()
    assert [(m["role"], m["text"], m["source"]) for m in messages["messages"]] == [
        ("buyer", "在吗", ""), ("seller", "我来回复", "local")]
    chat = server.get("/api/chats").json()["chats"][0]
    assert chat["paused_until"] == 0 and chat["manual_at"] > 0 and chat["manual_reason"] == "本地界面人工回复"
    assert server.post("/api/resume", {"account": "A1", "cid": "chat"}).json()["ok"]
    assert server.get("/api/chats").json()["chats"][0]["manual_at"] == 0
    assert server.post("/api/pause", {"account": "A1", "cid": "chat", "minutes": 5}).json()["ok"]
    assert server.get("/api/chats").json()["chats"][0]["paused_until"] > 0
    # 关闭本会话自动回复：截止时间为状态接口给出的“一直关闭”值，打开即恢复。
    forever = server.get("/api/status").json()["auto_reply"]["pause_forever"]
    assert server.post("/api/pause", {"account": "A1", "cid": "chat", "forever": True}).json()["ok"]
    chat = server.get("/api/chats").json()["chats"][0]
    assert chat["paused_until"] == forever and chat["pause_reason"] == "本地界面关闭本会话自动回复"
    assert server.post("/api/resume", {"account": "A1", "cid": "chat"}).json()["ok"]
    assert server.get("/api/chats").json()["chats"][0]["paused_until"] == 0
    bad = server.post("/api/reply", {"account": "A1", "cid": "chat", "customer": "stranger", "text": "好"})
    assert bad.status_code == 400 and "会话不存在" in bad.json()["error"]


def test_rules_crud_and_validation_messages(server):
    saved = server.post("/api/rules/keyword", {"scope": "global", "keywords": "包邮,运费", "reply": "看页面",
                                               "match_mode": "contains"}).json()["rule"]
    assert saved["keywords"] == ["包邮", "运费"]
    updated = server.post("/api/rules/keyword", {**saved, "keywords": ["包邮"], "enabled": False}).json()["rule"]
    assert updated["rule_id"] == saved["rule_id"] and updated["enabled"] is False
    assert server.post("/api/rules/default", {"scope": "account", "account_key": "A1",
                                              "reply": "稍等"}).json()["default"]["once_per_chat"] is True
    rules = server.get("/api/rules").json()
    assert len(rules["keyword"]) == 1 and len(rules["defaults"]) == 1 and rules["accounts"] == ["A1"]
    bad = server.post("/api/rules/keyword", {"scope": "global", "keywords": "", "reply": "x"})
    assert bad.status_code == 400 and bad.json()["error"] == "至少需要一个关键词"
    missing = server.post("/api/rules/keyword", {"keywords": "x"})
    assert missing.status_code == 400 and "缺失" in missing.json()["error"]
    assert server.post("/api/rules/keyword/delete", {"rule_id": saved["rule_id"]}).json()["deleted"] is True
    assert server.post("/api/rules/default/delete", {"scope": "account", "account_key": "A1"}).json()["deleted"]
    # 内置规则由启动时写入，手动导入接口已删除。
    assert server.post("/api/rules/seed", {}).status_code == 404


def test_serve_writes_builtin_rules_on_startup(tmp_path):
    def ready(http_server, token):
        threading.Thread(target=http_server.shutdown, daemon=True).start()

    control = BridgeControl(tmp_path, python="python", runner=FakeRunner())
    serve(tmp_path, {}, lambda: Store(tmp_path / "bridge.sqlite"), ready=ready, control=control)
    store = Store(tmp_path / "bridge.sqlite")
    try:
        assert len(store.keyword_rules()) > 0 and len(store.default_replies()) == 1
    finally:
        store.close()


def test_auto_reply_switch_all_and_account(server):
    assert server.post("/api/auto-reply", {"enabled": True}).json()["ok"]
    status = server.get("/api/status").json()
    assert status["auto_reply"]["enabled_count"] == 1 and status["accounts"][0]["auto_reply_enabled"] is True
    server.post("/api/auto-reply", {"account": "A1", "enabled": False})
    status = server.get("/api/status").json()
    assert status["auto_reply"]["enabled_count"] == 0 and status["accounts"][0]["auto_reply_enabled"] is False
    assert server.post("/api/auto-reply", {"account": "A9", "enabled": True}).status_code == 400
    assert server.post("/api/auto-reply", {"account": "A1"}).status_code == 400


def test_feishu_and_auto_reply_are_mutually_exclusive(server, tmp_path, feishu_env):
    """2026-11-24 用户要求：在家用自动回复、外出开飞书，两者只开一种；打开一个时自动关闭另一个。"""
    feishu_env()
    # 测试配置未写 feishu 段，飞书默认开启；开启自动回复即关闭飞书，消息桥重启后生效。
    assert server.post("/api/auto-reply", {"account": "A1", "enabled": True}).json()["feishu_disabled"] is True
    assert "FEISHU_ENABLED=false\n" in (tmp_path / ".env").read_text(encoding="utf-8")
    assert server.get("/api/status").json()["feishu"] == {"enabled": False}
    assert server.store.feishu_enabled is False
    assert server.post("/api/auto-reply", {"enabled": True}).json()["feishu_disabled"] is False
    # 账号不存在时不改动飞书。
    server.post("/api/settings/feishu", {"enabled": True, "app_id": "cli_app"})
    assert server.post("/api/auto-reply", {"account": "A9", "enabled": True}).status_code == 400
    assert server.get("/api/settings/feishu").json()["settings"]["enabled"] is True
    # 开启飞书即关闭全部账号自动回复（立即生效）；关闭自动回复不影响飞书。
    assert server.get("/api/status").json()["auto_reply"]["enabled_count"] == 0
    assert server.post("/api/auto-reply", {"enabled": False}).json()["feishu_disabled"] is False
    assert server.get("/api/settings/feishu").json()["settings"]["enabled"] is True
    server.post("/api/auto-reply", {"enabled": True})
    body = server.post("/api/settings/feishu", {"enabled": True, "app_id": "cli_app"}).json()
    assert body["auto_reply_disabled"] is True and server.store.feishu_enabled is True
    assert server.get("/api/status").json()["auto_reply"]["enabled_count"] == 0
    assert server.post("/api/settings/feishu", {"enabled": True, "app_id": "cli_app"}).json()[
        "auto_reply_disabled"] is False


def test_post_requires_json_object_within_limit(server):
    url = server.url + "/api/resume"
    headers = {"X-Token": TOKEN}
    assert server.http.post(url, data="x", headers={**headers, "Content-Type": "text/plain"}).status_code == 415
    assert server.http.post(url, data="[1]", headers={**headers, "Content-Type": "application/json"}).status_code == 400
    assert server.http.post(url, data="{坏", headers={**headers, "Content-Type": "application/json"}).status_code == 400
    big = json.dumps({"x": "a" * 70000})
    assert server.http.post(url, data=big, headers={**headers, "Content-Type": "application/json"}).status_code == 413


def test_bridge_control_runs_script_in_background_and_rejects_overlap(tmp_path):
    release = threading.Event()
    runner = FakeRunner(release)
    control = BridgeControl(tmp_path, python="py", runner=runner)
    assert control.begin("start") is True
    assert control.begin("stop") is False and control.snapshot()["running"] is True
    release.set()
    for _ in range(100):
        if not control.snapshot()["running"]:
            break
        threading.Event().wait(0.02)
    assert control.snapshot() == {"operation": "start", "running": False, "result": {"ok": True, "code": "RUNNING"}}
    assert runner.calls[0][1:4] == [str(tmp_path / "scripts" / "bridge_control.py"), "start", "--instance"]
    # 界面启动/重启不等账号全部在线；停止不带该参数。
    assert runner.calls[0][-1] == "--no-wait-accounts"
    control.begin("stop", wait=True)
    assert "--no-wait-accounts" not in runner.calls[1]
    with pytest.raises(ValueError):
        control.begin("upgrade")


def test_bridge_control_reports_script_failure(tmp_path):
    def broken(command, **kwargs):
        return SimpleNamespace(stdout="")

    control = BridgeControl(tmp_path, runner=broken)
    control.begin("stop", wait=True)
    assert control.snapshot()["result"]["code"] == "ERROR"


def test_slow_bitbrowser_request_does_not_block_store_requests(tmp_path, monkeypatch):
    from goofish_bridge import monitor_selection
    from goofish_bridge.web_api import serve

    release, entered, ready, store_threads = threading.Event(), threading.Event(), {}, set()

    def slow_list(root, raw, refresh=False):
        entered.set()
        release.wait(10)
        return {"windows": []}

    class TrackedStore(Store):
        def history_days(self):
            # 数据库访问必须始终在同一个线程，否则 SQLite 报跨线程错误。
            store_threads.add(threading.get_ident())
            return super().history_days()

    monkeypatch.setattr(monitor_selection, "list_windows", slow_list)
    thread = threading.Thread(target=serve, daemon=True, args=(
        tmp_path, {}, lambda: TrackedStore(tmp_path / "bridge.sqlite")),
        kwargs={"ready": lambda server, token: ready.update(server=server, token=token) or None,
                "control": BridgeControl(tmp_path, runner=FakeRunner())})
    thread.start()
    for _ in range(250):
        if ready:
            break
        threading.Event().wait(0.02)
    server, headers = ready["server"], {"X-Token": ready["token"]}
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        slow = threading.Thread(target=requests.get, args=(url + "/api/bitbrowser/profiles",),
                                kwargs={"headers": headers, "timeout": 10}, daemon=True)
        slow.start()
        assert entered.wait(5)
        # 慢请求未返回期间，读写数据库的请求照常响应。
        for _ in range(3):
            response = requests.get(url + "/api/settings", headers=headers, timeout=3)
            assert response.status_code == 200 and response.json()["settings"]["history_days"] == 3
        assert len(store_threads) == 1
    finally:
        release.set()
        server.shutdown()
        thread.join(5)


def test_bridge_endpoint_starts_operation(server):
    body = server.post("/api/bridge", {"operation": "restart"}).json()
    assert body["ok"] and body["control"]["operation"] == "restart"
    assert server.post("/api/bridge", {"operation": "rm"}).status_code == 400


def test_static_page_is_served_without_token_with_csp(server):
    page = server.http.get(server.url + "/")
    assert page.status_code == 200 and f"<title>闲鱼工作台 V{__version__}</title>" in page.text
    assert "</svg><span>闲鱼工作台</span>" in page.text
    assert "<span>闲鱼工作台</span>" in page.text.split('id="section-about"', 1)[1]
    # 左栏品牌不显示版本号（2026-11-26 用户要求），版本只在“关于”页显示。
    assert "<small>" not in page.text and f"<span>V{__version__}</span>" in page.text
    assert page.headers["Content-Security-Policy"].startswith("default-src 'self'")
    # 只放行闲鱼图片 CDN，用于在聊天记录里显示客户图片。
    assert "img-src 'self' blob: https://*.alicdn.com;" in page.headers["Content-Security-Policy"]
    assert page.headers["Content-Security-Policy"].count("blob:") == 1  # blob: 只用于图片
    assert server.http.get(server.url + "/app.js").headers["Content-Type"].startswith("text/javascript")
    assert server.http.get(server.url + "/app.css").status_code == 200
    assert server.http.get(server.url + "/../store.py").status_code == 404
    assert server.http.get(server.url + "/favicon.ico").status_code == 404
    assert server.http.get(server.url + "/", headers={"Host": "evil.example"}).status_code == 403


def test_item_notes_api_lists_and_saves_notes(server):
    listed = server.get("/api/items").json()
    assert listed["notes"] == [] and listed["accounts"] == ["A1"] and "seen" not in listed
    saved = server.post("/api/items", {"item_id": "1086704869812", "title": "红薯多店发笔记",
                                       "notes": "支持多店铺", "account_key": "A1", "price": "9.9"}).json()["note"]
    assert (saved["item_id"], saved["price"], saved["notes"]) == ("1086704869812", "9.9", "支持多店铺")
    assert server.get("/api/items").json()["notes"][0]["title"] == "红薯多店发笔记"
    assert server.post("/api/items", {"item_id": "1", "price": "8"}).json()["note"]["notes"] == ""
    bad = server.post("/api/items", {"item_id": "abc", "notes": "x"})
    assert bad.status_code == 400 and "数字" in bad.json()["error"]
    assert server.post("/api/items/delete", {"item_id": "1086704869812"}).json()["deleted"] is True


def test_sync_items_saves_listed_items_and_reports_bitbrowser_errors(server, monkeypatch):
    from goofish_bridge import item_sync
    from goofish_bridge.bitbrowser_cookie import BitBrowserError
    from goofish_bridge.item_sync import ListedItem, SyncResult

    calls = []
    monkeypatch.setattr(item_sync, "sync_account_items", lambda root, raw, key, known: calls.append((key, known)) or (
        SyncResult([ListedItem("1086704869812", "红薯多店发笔记", "9.90")], {"1086704869812": "自动发布"}, 2,
                   "读取商品描述已停止：商品详情页未加载出商品信息")))
    result = server.post("/api/items/sync", {"account_key": "A1"}).json()
    assert (result["ok"], result["added"], result["updated"], result["described"], calls) == (
        True, 1, 0, 1, [("A1", {})])
    # 读描述中途停止不算同步失败，原因与剩余数随结果返回。
    assert (result["description_left"], result["description_error"]) == (2, "读取商品描述已停止：商品详情页未加载出商品信息")
    assert {k: server.get("/api/items").json()["notes"][0][k] for k in ("price", "notes", "description")} == {
        "price": "9.90", "notes": "", "description": "自动发布"}
    # 第二次同步把现状传给同步模块，用于判断哪些商品要读描述。
    server.post("/api/items/sync", {"account_key": "A1"})
    assert calls[-1][1] == {"1086704869812": ("红薯多店发笔记", "9.90", True)}

    def broken(root, raw, key, known):
        raise BitBrowserError("个人主页未加载出商品列表")

    monkeypatch.setattr(item_sync, "sync_account_items", broken)
    failed = server.post("/api/items/sync", {"account_key": "A1"})
    assert failed.status_code == 400 and "同步商品失败：个人主页未加载出商品列表" in failed.json()["error"]
    assert server.post("/api/items/sync", {}).status_code == 400


def test_item_images_sync_local_api_and_failed_refresh(server, tmp_path, monkeypatch):
    from goofish_bridge import item_images, item_sync
    from tests.test_item_images import FIRST, SECOND, picture

    urls = [FIRST, FIRST, SECOND, "", ""]
    received = []

    def download(url):
        received.append(url)
        return b"invalid" if len(received) == 2 else picture("red" if url == FIRST else "blue")

    def sync(root, raw, key, known):
        return item_sync.SyncResult([item_sync.ListedItem("555", "耳机", "9.90", urls.pop(0))])

    monkeypatch.setattr(item_images, "_download", download)
    monkeypatch.setattr(item_sync, "sync_account_items", sync)
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        db.execute("INSERT INTO chat_state(account_key,account_uid,cid,item_id,updated_at) VALUES('A1','uid-a','chat','555',1)")
        db.execute("INSERT INTO item_pics(item_id,pic_url,title,updated_at) VALUES('555','https://img.alicdn.com/chat.jpg','耳机',1)")

    def run():
        return server.post("/api/items/sync", {"account_key": "A1"}).json()

    def note():
        return server.get("/api/items").json()["notes"][0]

    def main_pic():
        return server.get("/api/item-image", params={"item_id": "555"})

    assert run()["images_saved"] == 1
    response = main_pic()
    assert response.headers["Content-Type"] == "image/webp"
    assert response.content == (tmp_path / "item_images" / "555.webp").read_bytes()
    assert server.get("/api/item-image?item_id=555", token="invalid").status_code == 401
    assert server.get("/api/item-image?item_id=../555").status_code == 404
    version = note()["cache_version"]
    assert version and note()["sync_pic"] == FIRST and note()["pic"].endswith("chat.jpg")
    assert run()["images_saved"] == 0 and received == [FIRST]
    assert run()["images_failed"] == 1
    assert note()["sync_pic"] == SECOND and note()["cache_version"] == version
    assert main_pic().content == response.content
    assert run()["images_saved"] == 1
    assert note()["cache_version"] != version and main_pic().content != response.content
    item = server.get("/api/orders", params={"account": "A1", "cid": "chat"}).json()["items"]["555"]
    assert item["sync_pic"] == SECOND and item["pic"].endswith("chat.jpg")
    assert item["cache_version"] == note()["cache_version"]
    path = tmp_path / "item_images" / "555.webp"
    path.rename(path.with_suffix(".old"))
    assert main_pic().status_code == 404
    assert run()["images_saved"] == 1 and path.exists()
    # 列表暂缺主图时，用最近一次同步地址重试或补齐文件。
    assert received == [FIRST, SECOND, SECOND, SECOND]


def test_opening_chat_marks_it_read(server, tmp_path):
    assert server.post("/api/chats/read", {"account": "A1", "cid": "chat"}).json()["ok"]
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        assert db.execute("SELECT read_at FROM chat_state WHERE cid='chat'").fetchone()[0] > 0
    assert server.post("/api/chats/read", {"account": "A9", "cid": "chat"}).status_code == 400
    assert server.post("/api/chats/read", {"account": "A1"}).status_code == 400


def test_refund_requires_matching_single_use_confirmation(server, monkeypatch):
    from goofish_bridge import refunds

    row = refunds.Refund("7000001", "8000002", "345", "测试商品", "3.20", "协商一致", "昨天", "待处理", "", True)
    requests_made = []
    monkeypatch.setattr(refunds, "query", lambda *args: ([row], False))
    monkeypatch.setattr(refunds, "agree", lambda *args: requests_made.append(args) or "DONE")
    path = "/api/refunds/agree"
    assert server.post(path, {"account": "A1"}).status_code == 400
    assert server.post("/api/refunds", {"account": "A1"}, token="").status_code == 401
    result = server.post("/api/refunds", {"account": "A1"}).json()
    entry, = result["refunds"]
    assert entry["amount"] == "3.20" and entry["confirmation"]
    valid = {"account": "A1", "order_id": row.order_id, "refund_id": row.refund_id,
             "amount": row.amount, "confirmation": entry["confirmation"], "confirmed": True}
    for change in ({"amount": "0.01"}, {"refund_id": "8000003"}, {"order_id": "9000004"},
                   {"account": "A2"}, {"confirmed": "true"}, {"confirmation": ""}):
        assert server.post(path, {**valid, **change}).status_code == 400
    assert not requests_made
    assert server.post(path, valid).json()["state"] == "DONE"
    assert server.post(path, valid).status_code == 400
    assert len(requests_made) == 1 and requests_made[0][2:] == ("A1", "uid-a", row)
    assert not server.post("/api/refunds", {"account": "A1"}).json()["refunds"][0]["confirmation"]


def test_refund_unknown_is_not_repeated(server, monkeypatch):
    from goofish_bridge import refunds

    row = refunds.Refund("7000001", "8000002", "345", "测试商品", "3.20", "协商一致", "昨天", "待处理", "", True)
    monkeypatch.setattr(refunds, "query", lambda *args: ([row], False))
    monkeypatch.setattr(refunds, "agree", lambda *args: "UNKNOWN")
    def preview():
        return server.post("/api/refunds", {"account": "A1"}).json()["refunds"][0]["confirmation"]
    first, second = preview(), preview()
    data = dict(account="A1", order_id=row.order_id, refund_id=row.refund_id, amount="3.20", confirmed=True)
    assert server.post("/api/refunds/agree", dict(data, confirmation=first)).status_code == 400
    assert server.post("/api/refunds/agree", dict(data, confirmation=second)).json()["state"] == "UNKNOWN"
    assert not preview()


def test_orders_and_manual_shipment(server, tmp_path):
    order = "1234567890123456789"
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        db.execute("""INSERT INTO chat_orders(account_key,account_uid,order_id,cid,item_id,source,first_seen_at,updated_at)
          VALUES('A1','uid-a',?,'chat','555','card',100,100)""", (order,))
    body = server.get("/api/orders", params={"account": "A1", "cid": "chat"}).json()
    assert [o["order_id"] for o in body["orders"]] == [order] and body["shipments"] == []
    assert body["items"] == {} and body["role"] == ""
    pic = "https://img.alicdn.com/bao/a.jpg"
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        db.executemany("INSERT INTO item_pics(item_id,pic_url,title,updated_at) VALUES(?,?,?,1)",
                       [("555", pic, "耳机"), ("777", "", "会话商品"), ("999", pic, "无关商品")])
        db.execute("""INSERT INTO chat_state(account_key,account_uid,cid,item_id,updated_at)
          VALUES('A1','uid-a','chat','777',1) ON CONFLICT(account_key,account_uid,cid) DO UPDATE SET item_id='777'""")
    # 只返回订单商品与会话当前商品的主图记录。
    items = server.get("/api/orders", params={"account": "A1", "cid": "chat"}).json()["items"]
    assert items == {"555": {"pic": pic, "title": "耳机"}, "777": {"pic": "", "title": "会话商品"}}
    shipment = server.post("/api/ship", {"account": "A1", "cid": "chat", "order_id": f" {order} "}).json()["shipment"]
    assert (shipment["order_id"], shipment["state"]) == (order, "QUEUED")
    again = server.post("/api/ship", {"account": "A1", "cid": "chat", "order_id": order})
    assert again.status_code == 400 and "正在发货" in again.json()["error"]
    assert server.get("/api/orders", params={"account": "A1", "cid": "chat"}).json()["shipments"][0]["id"] == shipment["id"]
    bad = server.post("/api/ship", {"account": "A1", "cid": "chat", "order_id": "12a"})
    assert bad.status_code == 400 and "订单号" in bad.json()["error"]
    assert server.post("/api/ship", {"account": "A9", "cid": "chat", "order_id": order}).status_code == 400


def test_order_times_follow_each_order_and_keep_the_original_card_time(server, tmp_path):
    seed = Store(tmp_path / "bridge.sqlite")
    try:
        for number in ("1111111", "2222222", "3333333"):
            seed.record_chat_order("A1", "uid-a", "chat", number, now=600)
        seed.record_chat_order("A1", "uid-a", "chat", "3333333", now=700)
        # 补拉先收到发货、付款，再收到拍下卡片。多单会话里无单号的提示不能串到别的订单。
        for number, at, text in [
            ("1111111", 400, "你已发货"),
            ("1111111", 200, "我已付款，等待你发货"),
            ("1111111", 100, "我已拍下，待付款"),
            ("2222222", 300, "我已付款，等待你发货"),
            ("", 50, "我已拍下，待付款"),
        ]:
            seed.ingest(dict(account_key="A1", account_uid="uid-a", cid="chat", customer_uid="buyer",
                             source_message_id=f"card-{at}", order_id=number, text=text, message_type="card",
                             source_time=at, received_at=600, offline=True, parse_state="OK"))
    finally:
        seed.close()
    data = server.get("/api/orders", params={"account": "A1", "cid": "chat"}).json()
    orders = {row["order_id"]: row for row in data["orders"]}
    assert orders["1111111"]["ordered_at"] == 100
    assert orders["1111111"]["stage"] == "已发货"
    assert "ordered_at" not in orders["2222222"] and orders["2222222"]["first_card_at"] == 300
    assert "ordered_at" not in orders["3333333"] and "first_card_at" not in orders["3333333"]
    assert orders["3333333"]["first_seen_at"] == 600
    assert data["default_order_id"] == "2222222"


def test_multiple_orders_require_selection_and_use_per_order_status(server, tmp_path):
    params = {"account": "A1", "cid": "chat"}
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        db.executemany("""INSERT INTO chat_orders(account_key,account_uid,order_id,cid,item_id,source,first_seen_at,updated_at)
          VALUES('A1','uid-a',?,'chat','555','card',?,100)""", [("1111111", 100), ("2222222", 200)])
    assert server.get("/api/orders", params=params).json()["default_order_id"] == ""
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        db.executemany("""INSERT INTO inbox_messages(id,account_key,account_uid,cid,customer_uid,source_message_id,
          source_time,received_at,customer_name,text,message_type,parse_state,order_id)
          VALUES(?,'A1','uid-a','chat','buyer',?,100,100,'交易消息',?,'card','OK',?)""",
                       [("ready", "ready", "我已成功小刀，待发货", "1111111"),
                        ("closed", "closed", "未付款，买家关闭了订单", "2222222")])
    options = server.get("/api/orders", params=params).json()
    assert options["default_order_id"] == "1111111"
    assert [(o["order_id"], o["stage"]) for o in options["orders"]] == [("1111111", "待发货"), ("2222222", "已关闭")]
    rejected = server.post("/api/ship", {**params, "order_id": "2222222"})
    assert rejected.status_code == 400 and "已关闭" in rejected.json()["error"]
    assert server.post("/api/ship", {**params, "order_id": "1111111"}).json()["shipment"]["state"] == "QUEUED"


def test_item_delivery_text_fills_order_and_ships_with_trade_text(server, tmp_path):
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        db.execute("""INSERT INTO chat_orders(account_key,account_uid,order_id,cid,item_id,source,first_seen_at,updated_at)
          VALUES('A1','uid-a','1234567','chat','555','card',100,100)""")
    saved = server.post("/api/items", {"item_id": "555", "price": "1", "delivery_text": "网盘链接"}).json()["note"]
    assert saved["delivery_text"] == "网盘链接"
    items = server.get("/api/orders", params={"account": "A1", "cid": "chat"}).json()["items"]
    assert items["555"]["delivery_text"] == "网盘链接"
    shipment = server.post("/api/ship", {"account": "A1", "cid": "chat", "order_id": "1234567",
                                         "trade_text": "改过的说明"}).json()["shipment"]
    assert shipment["trade_text"] == "改过的说明"


def test_auto_ship_switch_and_item_flag(server):
    assert server.get("/api/status").json()["accounts"][0]["auto_ship_enabled"] is False
    assert server.post("/api/auto-ship", {"account": "A1", "enabled": True}).status_code == 200
    assert server.get("/api/status").json()["accounts"][0]["auto_ship_enabled"] is True
    assert server.post("/api/auto-ship", {"enabled": False}).status_code == 200
    assert server.get("/api/status").json()["accounts"][0]["auto_ship_enabled"] is False
    assert server.post("/api/auto-ship", {"account": "A9", "enabled": True}).status_code == 400
    bad = server.post("/api/items", {"item_id": "555", "price": "1", "auto_ship": True})
    assert bad.status_code == 400 and "发货说明" in bad.json()["error"]
    note = server.post("/api/items", {"item_id": "555", "delivery_text": "链接", "auto_ship": True}).json()["note"]
    assert note["auto_ship"] == 1


def test_buyer_chat_hides_and_rejects_shipment(server, tmp_path):
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        db.execute("""INSERT INTO inbox_messages(id,account_key,account_uid,cid,customer_uid,source_message_id,
          source_time,received_at,customer_name,text,message_type,parse_state)
          VALUES('m-buy','A1','uid-a','bought','seller','s-buy',100,100,'交易消息','卖家已发货','card','OK')""")
    assert server.get("/api/orders", params={"account": "A1", "cid": "bought"}).json()["role"] == "buyer"
    rejected = server.post("/api/ship", {"account": "A1", "cid": "bought", "order_id": "1234567"})
    assert rejected.status_code == 400 and "你是买家" in rejected.json()["error"]


def test_orders_items_carry_price_from_item_notes(server, tmp_path):
    # 右侧商品卡片在标题后显示价格：价格取自商品资料；没有主图记录的商品也要带出价格，空价格不返回该字段。
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        db.execute("""INSERT INTO chat_orders(account_key,account_uid,order_id,cid,item_id,source,first_seen_at,updated_at)
          VALUES('A1','uid-a','1234567890123456789','chat','555','card',100,100)""")
        db.execute("""INSERT INTO chat_state(account_key,account_uid,cid,item_id,updated_at)
          VALUES('A1','uid-a','chat','777',1)""")
        db.execute("INSERT INTO item_pics(item_id,pic_url,title,updated_at) VALUES('555','','耳机',1)")
        db.executemany("INSERT INTO item_notes(item_id,title,price,notes,updated_at) VALUES(?,?,?,?,1)",
                       [("555", "耳机", "39.9", ""), ("777", "会话商品", "12", ""), ("888", "无关", "5", "x")])
    items = server.get("/api/orders", params={"account": "A1", "cid": "chat"}).json()["items"]
    assert items == {"555": {"pic": "", "title": "耳机", "price": "39.9"},
                     "777": {"pic": "", "title": "", "price": "12"}}
    with sqlite3.connect(tmp_path / "bridge.sqlite") as db:
        db.execute("UPDATE item_notes SET price='' WHERE item_id='777'")
    items = server.get("/api/orders", params={"account": "A1", "cid": "chat"}).json()["items"]
    assert "777" not in items and items["555"]["price"] == "39.9"


def test_reply_image_upload_and_thumbnail(server, tmp_path):
    from io import BytesIO

    from PIL import Image

    output = BytesIO()
    Image.new("RGB", (12, 20), "white").save(output, format="PNG")
    data = output.getvalue()
    params = {"account": "A1", "cid": "chat", "customer": "buyer"}

    def upload(payload, content_type="image/png", **extra):
        return server.http.post(server.url + "/api/reply-image", params={**params, **extra}, data=payload,
                                headers={"X-Token": TOKEN, "Content-Type": content_type})

    body = upload(data).json()
    assert body["ok"] and body["image_ref"].endswith(".png")
    seller = [m for m in server.get("/api/transcript", params=params).json()["messages"] if m["role"] == "seller"]
    assert [(m["message_type"], m["image_source"], m["image_ref"]) for m in seller] == [
        ("image", "local", body["image_ref"])]
    thumb = server.get("/api/outgoing-image", params={"ref": body["image_ref"]})
    assert thumb.status_code == 200 and thumb.content == data and thumb.headers["Content-Type"] == "image/png"
    assert server.get("/api/outgoing-image", params={"ref": "../bridge.sqlite"}).status_code == 404
    assert server.get("/api/outgoing-image", params={"ref": body["image_ref"]}, token="").status_code == 401
    assert upload(data, content_type="application/json").status_code == 415
    bad = upload(b"not image")
    assert bad.status_code == 400 and "格式无法识别" in bad.json()["error"]
    assert upload(data, customer="stranger").status_code == 400
    # 超过上限不读入请求体并关闭连接；客户端可能收到 413，也可能在发送中途被断开（界面上传前已先校验大小）。
    with contextlib.suppress(requests.ConnectionError):
        assert upload(b"x" * (10 * 1024 * 1024 + 1)).status_code == 413


def test_chat_image_proxies_customer_image(server, monkeypatch):
    """右键复制/另存客户图片：页面 CSP 不能直连 CDN，经本地接口取回，地址校验沿用 media.download_customer_image。"""
    from io import BytesIO

    from PIL import Image

    from goofish_bridge import media

    output = BytesIO()
    Image.new("RGB", (8, 6), "white").save(output, format="JPEG")
    data, seen = output.getvalue(), []
    real_download = media.download_customer_image
    monkeypatch.setattr(media, "download_customer_image", lambda url: seen.append(url) or data)
    url = "https://img.alicdn.com/bao/uploaded/x.jpg"
    image = server.get("/api/chat-image", params={"url": url})
    assert image.status_code == 200 and image.content == data and image.headers["Content-Type"] == "image/jpeg"
    assert seen == [url]
    assert server.get("/api/chat-image", params={"url": url}, token="").status_code == 401
    # 非闲鱼图片 CDN 地址在联网前被拒绝。
    monkeypatch.setattr(media, "download_customer_image", real_download)
    bad = server.get("/api/chat-image", params={"url": "https://example.com/x.jpg"})
    assert bad.status_code == 404 and bad.json()["error"] == "图片获取失败，请到闲鱼查看原图"
    assert server.get("/api/chat-image").status_code == 404


VALID_SETTINGS = {"bitbrowser_api_url": "http://192.168.1.8:54346"}


@pytest.fixture
def ai_env(monkeypatch):
    # 保存 AI 设置会改写本进程环境变量，先登记以便测试结束后恢复。
    names = ["BITBROWSER_API_URL", "AI_BASE_URL", ai_providers.CUSTOM_URL_ENV, "AI_LOCAL_CLI", "AI_MODEL_CODEX"]
    for pid in [*ai_providers.BY_ID, ai_providers.CUSTOM]:
        names += [ai_providers.key_env(pid), ai_providers.model_env(pid)]
    for name in names:
        monkeypatch.setenv(name, "")


def test_local_cli_detection_is_read_only_and_refreshes(server, tmp_path, monkeypatch):
    folder = tmp_path / "模拟安装 目录"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(tmp_path))
    endpoint = "/api/settings/local-clis"
    assert server.get(endpoint, token="wrong").status_code == 401
    # 编辑器启动器不是 Antigravity 模型命令行。
    (folder / ("antigravity.cmd" if os.name == "nt" else "antigravity")).touch(mode=0o755)
    first = server.get(endpoint).json()["clis"]
    assert [item["command"] for item in first] == ["codex", "claude", "agy"]
    assert not any(item["detected"] for item in first)

    (folder / ("codex.cmd" if os.name == "nt" else "codex")).touch(mode=0o755)
    local = tmp_path / ".local/bin"
    local.mkdir(parents=True)
    (local / ("claude.exe" if os.name == "nt" else "claude")).touch(mode=0o755)
    (folder / ("agy.exe" if os.name == "nt" else "agy")).touch(mode=0o755)
    result = server.get(endpoint).json()["clis"]
    assert [item["name"] for item in result] == ["Codex", "Claude Code", "Antigravity"]
    assert all(item["detected"] for item in result)
    assert all(set(item) == {"name", "command", "detected"} for item in result)
    assert not (tmp_path / ".env").exists()


def test_local_cli_test_save_and_switch_back(server, tmp_path, ai_env, monkeypatch):
    from goofish_bridge import local_cli

    sent = []
    monkeypatch.setattr(local_cli, "find", lambda command: tmp_path / "codex.exe")
    monkeypatch.setattr(ai_client, "ping", sent.append)
    form = {"ai_provider": "codex", "ai_model": "gpt-test", "ai_api_key": "ignored"}
    assert server.post("/api/settings/test-ai", form).json()["reachable"]
    assert sent[-1].cli == "codex" and not sent[-1].api_key and sent[-1].model == "gpt-test"
    assert not (tmp_path / ".env").exists()
    saved = server.post("/api/settings", {**VALID_SETTINGS, **form}).json()["settings"]
    assert saved["ai_provider"] == "codex" and saved["ai_model"] == "gpt-test"
    assert not saved["ai_api_key_set"] and not saved["ai_api_key_masked"]
    assert "ignored" not in (tmp_path / ".env").read_text(encoding="utf-8")
    assert server.get("/api/status").json()["ai"]["enabled"]
    assert server.post("/api/settings/test-ai", {"ai_provider": "deepseek"}).json()["reachable"]
    assert not sent[-1].cli and sent[-1].api_key
    monkeypatch.setattr(local_cli, "find", lambda command: None)
    assert server.post("/api/settings", {**VALID_SETTINGS, **form}).status_code == 400
    assert server.get("/api/settings").json()["settings"]["ai_provider"] == "codex"
    saved = server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": "deepseek",
                                         "ai_model": "", "ai_api_key": ""}).json()["settings"]
    assert saved["ai_provider"] == "deepseek" and saved["ai_model"] == "deepseek-chat"
    assert saved["ai_api_key_set"] and os.environ["AI_LOCAL_CLI"] == ""
    saved = server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": "off"}).json()["settings"]
    assert saved["ai_provider"] == "off" and not server.get("/api/status").json()["ai"]["enabled"]
    assert saved["ai_providers"][0]["key_set"]


def test_settings_masks_key_and_writes_env_lines(server, tmp_path, monkeypatch, ai_env):
    monkeypatch.setenv("BITBROWSER_API_URL", "")
    monkeypatch.setenv("BITBROWSER_SYNC_CONCURRENCY", "")
    (tmp_path / ".env").write_text("FEISHU_APP_ID=keep\n# 注释保留\ndeepseek_api=sk-secret\n", encoding="utf-8")
    current = server.get("/api/settings").json()["settings"]
    providers = current.pop("ai_providers")
    assert current == {"bitbrowser_api_url": "http://127.0.0.1:54345", "sync_concurrency": 3,
                       "ai_base_url": "https://api.deepseek.com", "ai_provider": "deepseek",
                       "ai_api_key_masked": "****", "ai_api_key_set": True, "ai_model": "deepseek-chat",
                       "history_days": 3, "retention_days": 7}
    deepseek = ai_providers.BY_ID["deepseek"]
    assert providers[0] == {"id": "deepseek", "name": "DeepSeek", "models": list(deepseek.models),
                            "base_url": "https://api.deepseek.com", "model": "deepseek-chat",
                            "key_set": True, "key_masked": "****"}
    assert [p["id"] for p in providers] == [*ai_providers.BY_ID, "custom", "codex", "claude", "agy"]
    assert providers[-4] == {"id": "custom", "name": "自定义", "models": [], "base_url": "", "model": "",
                             "key_set": False, "key_masked": ""}
    # 不提交 AI 项时只改比特地址。
    saved = server.post("/api/settings", {"bitbrowser_api_url": " http://192.168.1.8:54346/ "}).json()["settings"]
    assert saved["bitbrowser_api_url"] == "http://192.168.1.8:54346"
    assert (tmp_path / ".env").read_text(encoding="utf-8") == (
        "FEISHU_APP_ID=keep\n# 注释保留\ndeepseek_api=sk-secret\nBITBROWSER_API_URL=http://192.168.1.8:54346\n")
    # 同一服务商密钥留空表示不修改，只换模型；生效的一套和该服务商名下各写一份。
    saved = server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": "deepseek", "ai_api_key": "",
                                          "ai_model": "deepseek-reasoner"}).json()["settings"]
    assert saved["ai_model"] == "deepseek-reasoner" and saved["ai_base_url"] == "https://api.deepseek.com"
    assert (tmp_path / ".env").read_text(encoding="utf-8") == (
        "FEISHU_APP_ID=keep\n# 注释保留\ndeepseek_api=sk-secret\nBITBROWSER_API_URL=http://192.168.1.8:54346\n"
        "AI_KEY_DEEPSEEK=sk-secret\nAI_MODEL_DEEPSEEK=deepseek-reasoner\nAI_BASE_URL=https://api.deepseek.com\n"
        "deepseek_model=deepseek-reasoner\n")
    saved = server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": "deepseek",
                                          "ai_api_key": "sk-new-0123456789"}).json()["settings"]
    assert saved["ai_api_key_masked"] == "sk-****6789" and saved["ai_model"] == "deepseek-reasoner"
    assert "deepseek_api=sk-new-0123456789\n" in (tmp_path / ".env").read_text(encoding="utf-8")
    status = server.get("/api/status").json()
    assert status["ai"]["model"] == "deepseek-reasoner" and "sk-new" not in json.dumps(status)
    # 并发数随表单提交时才写入 .env，当前设置立即反映（消息桥重启后生效）。
    saved = server.post("/api/settings", {**VALID_SETTINGS, "sync_concurrency": " 10 "}).json()["settings"]
    assert saved["sync_concurrency"] == 10
    assert "BITBROWSER_SYNC_CONCURRENCY=10\n" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_switching_ai_provider_keeps_each_providers_key_and_model(server, tmp_path, ai_env):
    other = ai_providers.PROVIDERS[1]
    assert server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": other.id}).json()["error"] == "请填写 API 密钥"
    assert not (tmp_path / ".env").exists()
    # 首次切到新服务商：原来生效的 DeepSeek 一套记到它名下，模型名没填时用该服务商的第一个预设。
    saved = server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": other.id,
                                          "ai_api_key": "sk-other-0123456789", "ai_model": ""}).json()["settings"]
    assert (saved["ai_provider"], saved["ai_base_url"], saved["ai_model"]) == (other.id, other.base_url,
                                                                              other.models[0])
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "AI_KEY_DEEPSEEK=sk-secret\n" in text and "AI_MODEL_DEEPSEEK=deepseek-chat\n" in text
    assert "deepseek_api=sk-other-0123456789\n" in text
    deepseek = saved["ai_providers"][0]
    assert (deepseek["key_set"], deepseek["model"]) == (True, "deepseek-chat")
    # 切回 DeepSeek 不用重填密钥和模型名。
    saved = server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": "deepseek", "ai_api_key": "",
                                          "ai_model": ""}).json()["settings"]
    assert (saved["ai_provider"], saved["ai_model"], saved["ai_api_key_masked"]) == ("deepseek", "deepseek-chat",
                                                                                     "****")
    assert server.get("/api/status").json()["ai"]["model"] == "deepseek-chat"
    # 自定义服务商连地址一起保存；填的地址正好是内置服务商时按该服务商保存。
    saved = server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": "custom",
                                          "ai_base_url": "https://api.example.com/v1/", "ai_api_key": "sk-c",
                                          "ai_model": "my-model"}).json()["settings"]
    assert (saved["ai_provider"], saved["ai_base_url"]) == ("custom", "https://api.example.com/v1")
    saved = server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": other.id}).json()["settings"]
    custom = next(p for p in saved["ai_providers"] if p["id"] == "custom")
    assert (custom["base_url"], custom["model"], custom["key_masked"]) == ("https://api.example.com/v1", "my-model",
                                                                          "****")
    saved = server.post("/api/settings", {**VALID_SETTINGS, "ai_provider": "custom",
                                          "ai_base_url": other.base_url}).json()["settings"]
    assert saved["ai_provider"] == other.id and saved["ai_model"] == other.models[0]


def test_ai_test_uses_form_values_and_saved_key_without_writing(server, tmp_path, monkeypatch, ai_env):
    sent = []

    def fake_ping(settings):
        sent.append(settings)
        if settings.api_key == "sk-bad":
            raise ai_client.AiError("AUTH", "模型接口返回 HTTP 401")

    monkeypatch.setattr(ai_client, "ping", fake_ping)
    body = server.post("/api/settings/test-ai", {"ai_provider": "deepseek", "ai_api_key": "",
                                                 "ai_model": "deepseek-reasoner"}).json()
    assert (body["reachable"], body["message"]) == (True, "连接成功")
    assert (sent[0].api_key, sent[0].model, sent[0].base_url, sent[0].timeout) == (
        "sk-secret", "deepseek-reasoner", "https://api.deepseek.com", 15.0)
    body = server.post("/api/settings/test-ai", {"ai_provider": "deepseek", "ai_api_key": "sk-bad",
                                                 "ai_model": "deepseek-chat"}).json()
    assert (body["reachable"], body["message"]) == (False, "API 密钥无效，请检查是否填错")
    other = ai_providers.PROVIDERS[1]
    response = server.post("/api/settings/test-ai", {"ai_provider": other.id, "ai_api_key": "", "ai_model": ""})
    assert response.status_code == 400 and response.json()["error"] == "请填写 API 密钥"
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize("payload", [
    {"bitbrowser_api_url": ""}, {"bitbrowser_api_url": "127.0.0.1:54345"},
    {"bitbrowser_api_url": "ftp://127.0.0.1:54345"}, {"bitbrowser_api_url": "http://127.0.0.1:54345/api"},
    {"bitbrowser_api_url": "http://127.0.0.1:99999"},
    {"ai_base_url": ""}, {"ai_base_url": "http://api.deepseek.com"}, {"ai_base_url": "https://u:p@api.x.com"},
    {"ai_base_url": "https://api.x.com/v1?a=1"}, {"ai_provider": "nope"},
    {"ai_provider": "deepseek", "ai_api_key": "sk-a\nFEISHU_APP_ID=x"}, {"ai_provider": "deepseek", "ai_model": "deep seek"},
    {"ai_provider": "custom", "ai_base_url": "https://api.x.com/v1", "ai_api_key": "", "ai_model": "m"},
    {"ai_provider": "custom", "ai_base_url": "https://api.x.com/v1", "ai_api_key": "sk-x", "ai_model": ""},
    {"sync_concurrency": 0}, {"sync_concurrency": 11}, {"sync_concurrency": ""}, {"sync_concurrency": "abc"},
    {"sync_concurrency": 2.5}, {"sync_concurrency": True}, {"sync_concurrency": None},
    {"retention_days": 15}, {"retention_days": "30"}, {"history_days": 31},
    {"history_days": 8, "retention_days": 7},
])
def test_settings_rejects_invalid_values_without_writing(server, tmp_path, payload):
    response = server.post("/api/settings", {**VALID_SETTINGS, **payload})
    assert response.status_code == 400 and response.json()["error"]
    assert not (tmp_path / ".env").exists()
    saved = server.get("/api/settings").json()["settings"]
    assert saved["history_days"] == 3 and saved["retention_days"] == 7


def test_settings_saves_retention_days_with_history_days(server, monkeypatch):
    # 保存设置会同步本进程环境变量，先登记以便测试结束后恢复，不影响后面的比特缓存测试。
    monkeypatch.setenv("BITBROWSER_API_URL", "")
    monkeypatch.setenv("AI_BASE_URL", "")
    saved = server.post("/api/settings", {**VALID_SETTINGS, "history_days": 7, "retention_days": 7}).json()
    assert saved["settings"]["history_days"] == 7 and saved["settings"]["retention_days"] == 7
    current = server.get("/api/settings").json()["settings"]
    assert current["history_days"] == 7 and current["retention_days"] == 7
    # 只改同步天数时按库里的保留天数校验。
    assert server.post("/api/settings", {**VALID_SETTINGS, "history_days": 8}).status_code == 400
    saved = server.post("/api/settings", {**VALID_SETTINGS, "retention_days": 90}).json()["settings"]
    assert saved["history_days"] == 7 and saved["retention_days"] == 90


@pytest.fixture
def feishu_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FEISHU_ENABLED", "")
    monkeypatch.setenv("FEISHU_APP_ID", "cli_app")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret-0123456789")
    monkeypatch.setenv("OPEN_ID", "ou_owner")

    def bind(app_id="cli_app", open_id="ou_owner"):
        (tmp_path / "feishu-binding.json").write_text(json.dumps(
            {"app_id": app_id, "tenant_key": "tenant", "open_id": open_id, "chat_id": "chat"}), encoding="utf-8")
    return bind


def test_feishu_settings_only_saves_switch(server, tmp_path, feishu_env):
    """2026-11-26 用户要求：凭证只由扫码创建写入，设置页只保存开关；开关写 .env，重启消息桥后生效。"""
    current = server.get("/api/settings/feishu").json()["settings"]
    assert current == {"enabled": True, "app_id": "cli_app", "app_secret_set": True, "binding": "none",
                       "owner": False}
    feishu_env()
    assert server.get("/api/settings/feishu").json()["settings"]["binding"] == "ok"
    # 提交的 App ID、Secret 一律忽略；关闭后状态接口与界面进程的投递开关立即跟随。
    saved = server.post("/api/settings/feishu", {"enabled": False, "app_id": "cli_other",
                                                 "app_secret": "new-secret"}).json()["settings"]
    assert saved["enabled"] is False and saved["app_id"] == "cli_app" and saved["binding"] == "ok"
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "FEISHU_ENABLED=false\n"
    assert server.get("/api/status").json()["feishu"] == {"enabled": False}
    assert server.store.feishu_enabled is False
    assert server.post("/api/settings/feishu", {"enabled": True}).json()["settings"]["enabled"] is True
    assert server.store.feishu_enabled is True
    body = json.dumps(server.get("/api/settings/feishu").json())
    assert "secret-0123456789" not in body and "ou_owner" not in body


@pytest.mark.parametrize(("payload", "bound", "env"), [
    ({"enabled": True}, False, {}),
    ({"enabled": "true"}, True, {}), ({"enabled": None}, True, {}),
    ({"enabled": True}, True, {"FEISHU_APP_SECRET": ""}),
    ({"enabled": True}, True, {"OPEN_ID": ""}),
    ({"enabled": True}, True, {"FEISHU_APP_ID": "cli_other"}),
])
def test_feishu_settings_rejects_invalid_without_writing(server, tmp_path, feishu_env, monkeypatch, payload, bound,
                                                         env):
    if bound:
        feishu_env()
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    response = server.post("/api/settings/feishu", payload)
    assert response.status_code == 400 and response.json()["error"]
    assert not (tmp_path / ".env").exists()
    assert server.store.feishu_enabled is True


def wait_state(server, path, key, state):
    # 后台线程首次导入飞书 SDK 需要数秒。
    for _ in range(750):
        current = server.get(path).json()[key]
        if current["state"] == state:
            return current
        time.sleep(0.02)
    raise AssertionError(current)


def wait_bind_state(server, state):
    return wait_state(server, "/api/feishu/bind", "bind", state)


def wait_register_state(server, state):
    return wait_state(server, "/api/feishu/register", "register", state)


def wait_until(check):
    for _ in range(250):
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("等待超时")


@pytest.fixture
def feishu_calls(monkeypatch):
    """替换扫码注册、等待本人消息与机器人私聊，记录调用。"""
    from goofish_bridge import feishu_adapter, feishu_register, product_table

    calls = SimpleNamespace(sent=[], waits=[], tables=[], scanned=threading.Event(), reply=threading.Event(),
                            result={"client_id": "cli_new", "client_secret": "new-secret-0123456789",
                                    "user_info": {"open_id": "ou_scan", "tenant_brand": "feishu"}})

    def fake_register(on_qr_code, cancel_event):
        on_qr_code({"url": "https://open.feishu.cn/page/launcher?user_code=TEST", "expire_in": 3600})
        assert calls.scanned.wait(5)
        return calls.result

    async def fake_wait(app_id, secret, open_id, seconds, stop=None, connected=None):
        calls.waits.append((app_id, secret, open_id))
        connected()
        while not calls.reply.is_set():
            if stop.is_set():
                return None
            await asyncio.sleep(0.01)
        return {"app_id": app_id, "tenant_key": "tenant", "open_id": open_id, "chat_id": "chat_scan"}

    def fake_send(*args):
        calls.sent.append(args)
        return True

    monkeypatch.setattr(feishu_register, "register_app", fake_register)
    monkeypatch.setattr(product_table, "ensure_table",
                        lambda client, path, owner: calls.tables.append((path.stem, owner)))
    monkeypatch.setattr(feishu_adapter, "wait_owner_message", fake_wait)
    monkeypatch.setattr(feishu_adapter, "send_text_direct", fake_send)
    return calls


def test_feishu_register_then_auto_bind(server, tmp_path, feishu_env, feishu_calls, monkeypatch):
    """2026-11-26 用户要求：只走全自动流程。扫码创建写入凭证并记下扫码人，随后机器人私聊本人，
    本人回复任意内容即完成绑定，不需要验证码和确认。"""
    feishu_env()  # 原应用的绑定，扫码换新应用后改名备份。
    server.alive = False
    # 飞书开启时拒绝，避免运行中的配置被替换。
    response = server.post("/api/feishu/register/start", {})
    assert response.status_code == 400 and "关闭飞书" in response.json()["error"]
    monkeypatch.setenv("FEISHU_ENABLED", "false")
    assert server.post("/api/feishu/register/start", {}).json()["register"]["state"] in {"starting", "waiting"}
    waiting = wait_register_state(server, "waiting")
    assert waiting["qr"].startswith("<svg") and 3590 <= waiting["remaining"] <= 3600
    assert server.post("/api/feishu/register/start", {}).status_code == 400
    feishu_calls.scanned.set()
    assert wait_register_state(server, "done") == {"state": "done", "error": "", "qr": "", "remaining": 0}
    wait_until(lambda: feishu_calls.tables == [("cli_new", "ou_scan")])
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert env == "FEISHU_APP_ID=cli_new\nFEISHU_APP_SECRET=new-secret-0123456789\n"
    assert json.loads((tmp_path / "feishu-owner.json").read_text(encoding="utf-8")) == {
        "app_id": "cli_new", "open_id": "ou_scan"}
    assert len(list(tmp_path.glob("feishu-binding-*.json.bak"))) == 1
    settings = server.get("/api/settings/feishu").json()["settings"]
    assert settings["app_id"] == "cli_new" and settings["binding"] == "none" and settings["owner"] is True
    # 自动开始绑定：连上后机器人私聊扫码人。
    bind = wait_bind_state(server, "waiting")
    assert bind["seconds"] == 600
    wait_until(lambda: server.get("/api/feishu/bind").json()["bind"]["prompted"])
    assert feishu_calls.waits == [("cli_new", "new-secret-0123456789", "ou_scan")]
    assert feishu_calls.sent[0][2:4] == ("open_id", "ou_scan")
    feishu_calls.reply.set()
    wait_bind_state(server, "done")
    assert json.loads((tmp_path / "feishu-binding.json").read_text(encoding="utf-8")) == {
        "app_id": "cli_new", "tenant_key": "tenant", "open_id": "ou_scan", "chat_id": "chat_scan"}
    assert "OPEN_ID=ou_scan\n" in (tmp_path / ".env").read_text(encoding="utf-8")
    assert server.get("/api/settings/feishu").json()["settings"]["binding"] == "ok"
    wait_until(lambda: len(feishu_calls.sent) == 2)
    assert feishu_calls.sent[1][2:4] == ("chat_id", "chat_scan")
    body = json.dumps([server.get(path).json() for path in ("/api/feishu/register", "/api/feishu/bind")])
    assert "new-secret" not in body and "ou_scan" not in body and "chat_scan" not in body
    assert server.post("/api/settings/feishu", {"enabled": True}).json()["settings"]["enabled"] is True


def test_feishu_bind_preconditions_and_errors(server, tmp_path, feishu_env, feishu_calls, monkeypatch):
    from goofish_bridge import feishu_adapter

    feishu_env()
    # 没有扫码人记录（手动配置的旧应用）或记录属于其他应用时不能自动绑定，须重新扫码。
    assert "扫码" in server.post("/api/feishu/bind/start", {}).json()["error"]
    feishu_adapter.save_owner(tmp_path, "cli_other", "ou_scan")
    assert "扫码" in server.post("/api/feishu/bind/start", {}).json()["error"]
    feishu_adapter.save_owner(tmp_path, "cli_app", "ou_scan")
    # 消息桥运行且使用飞书时两个连接会抢同一事件，拒绝开始。
    response = server.post("/api/feishu/bind/start", {})
    assert response.status_code == 400 and "停止服务" in response.json()["error"]
    server.alive = False
    assert server.post("/api/feishu/bind/start", {}).json()["bind"]["state"] == "waiting"
    assert server.post("/api/feishu/bind/start", {}).status_code == 400
    assert server.post("/api/feishu/bind/cancel", {}).json()["bind"]["state"] == "idle"
    feishu_calls.reply.set()
    time.sleep(0.1)
    assert server.get("/api/feishu/bind").json()["bind"]["state"] == "idle"

    async def timeout(*args, **kwargs):
        raise TimeoutError("等待本人消息超时")

    monkeypatch.setattr(feishu_adapter, "wait_owner_message", timeout)
    server.post("/api/feishu/bind/start", {})
    assert "未收到回复" in wait_bind_state(server, "error")["error"]
    # 确认与解除绑定接口已删除；旧绑定原样保留。
    assert server.post("/api/feishu/bind/confirm", {}).status_code == 404
    assert server.post("/api/feishu/unbind", {}).status_code == 404
    assert json.loads((tmp_path / "feishu-binding.json").read_text(encoding="utf-8"))["open_id"] == "ou_owner"


def test_feishu_table_failure_does_not_block_binding(server, feishu_env, feishu_calls, monkeypatch):
    from goofish_bridge import product_table

    def denied(*args):
        raise product_table.BitableError("请检查多维表格权限")

    monkeypatch.setenv("FEISHU_ENABLED", "false")
    monkeypatch.setattr(product_table, "ensure_table", denied)
    server.alive = False
    feishu_calls.scanned.set()
    feishu_calls.reply.set()
    server.post("/api/feishu/register/start", {})
    wait_register_state(server, "done")
    wait_bind_state(server, "done")
    status = wait_state(server, "/api/feishu/products", "products", "error")
    assert "权限" in status["error"] and not status["openable"]
    assert server.get("/api/settings/feishu").json()["settings"]["binding"] == "ok"


@pytest.mark.parametrize("identity", ["scan", "binding", "binding_with_old_scan"])
def test_feishu_products_independent_of_push(server, tmp_path, feishu_env, monkeypatch, identity):
    from goofish_bridge import feishu_adapter, product_table

    url = "/api/feishu/products"
    monkeypatch.setenv("FEISHU_ENABLED", "false")
    assert server.get(url).json()["products"]["state"] == "unconfigured"
    assert server.post(url + "/ensure", {}).status_code == 400
    if identity == "scan":
        feishu_adapter.save_owner(tmp_path, "cli_app", "ou_owner")
    else:
        feishu_env()
        if identity == "binding_with_old_scan":
            feishu_adapter.save_owner(tmp_path, "cli_old", "ou_old")
        settings = server.get("/api/settings/feishu").json()["settings"]
        assert settings["binding"] == "ok" and not settings["owner"]
    assert server.get(url).json()["products"]["state"] == "idle"
    assert not (tmp_path / "feishu-products").exists()
    release = threading.Event()

    def fake_request(self, method, path, *, params=None, json=None):
        assert self._credentials == {"app_id": "cli_app", "app_secret": os.environ["FEISHU_APP_SECRET"]}
        if path == "/bitable/v1/apps":
            assert release.wait(5)
            return {"app": {"app_token": "hiddenBase"}}
        if path.endswith("/members"):
            assert json["member_id"] == "ou_owner"
            return {}
        if path.endswith("/tables"):
            return {"items": []} if method == "GET" else {"table_id": "hiddenTable"}
        if path.endswith("/fields"):
            return {"items": product_table.FIELDS}
        assert path.endswith("/records/search")
        return {"items": [{"fields": {"商品名称": "测试商品", "比特窗口序号": 45}}]}

    monkeypatch.setattr(product_table.Bitable, "request", fake_request)
    assert server.post(url + "/ensure", {}).json()["products"]["state"] == "running"
    assert server.post(url + "/ensure", {}).status_code == 400
    assert server.post("/api/feishu/register/start", {}).status_code == 400
    release.set()
    status = wait_state(server, url, "products", "ready")
    assert status["openable"]
    assert all(value not in str(status) for value in ("hidden", "ou_owner", os.environ["FEISHU_APP_SECRET"]))
    assert server.post(url + "/preview", {}, token="wrong").status_code == 401
    rows = server.post(url + "/preview", {}).json()["rows"]
    assert rows[0]["fields"]["比特窗口序号"] == "45" and "hidden" not in str(rows)
    assert server.get("/api/settings/feishu").json()["settings"]["enabled"] is False
    if identity != "scan":
        assert server.get("/api/settings/feishu").json()["settings"] == settings
        assert (tmp_path / "feishu-binding.json").is_file() and not (tmp_path / ".env").exists()


@pytest.mark.parametrize("problem", ["wrong_app", "wrong_user", "damaged", "missing_secret", "blank_user"])
def test_feishu_products_reject_unverified_binding(server, tmp_path, feishu_env, feishu_calls, monkeypatch, problem):
    feishu_env()
    if problem == "wrong_app":
        monkeypatch.setenv("FEISHU_APP_ID", "cli_other")
    elif problem == "wrong_user":
        monkeypatch.setenv("OPEN_ID", "ou_other")
    elif problem == "damaged":
        (tmp_path / "feishu-binding.json").write_text("{", encoding="utf-8")
    elif problem == "missing_secret":
        monkeypatch.delenv("FEISHU_APP_SECRET")
    else:
        feishu_env(open_id=" ")
        monkeypatch.setenv("OPEN_ID", " ")
    url = "/api/feishu/products"
    assert server.get(url).json()["products"]["state"] == "unconfigured"
    assert server.post(url + "/ensure", {}).status_code == 400
    assert not feishu_calls.tables and not feishu_calls.sent


def test_product_preview_reuses_account_binding_and_reads_once(server, tmp_path, monkeypatch):
    from goofish_bridge import monitor_selection, product_table

    monkeypatch.setenv("BITBROWSER_API_URL", "http://127.0.0.1:1")
    profiles = [{"id": "p1", "seq": 45, "name": "同名店"}, {"id": "p2", "seq": 41, "name": "同名店"}]
    cache = tmp_path / monitor_selection.CACHE_FILE

    def write_profiles():
        cache.write_text(json.dumps({"api_url": "http://127.0.0.1:1", "fetched_at": 100, "profiles": profiles}),
                         encoding="utf-8")

    write_profiles()
    for key, profile in [("A1", "p2"), ("A2", "p1")]:
        directory = tmp_path / "accounts" / key
        directory.mkdir(parents=True)
        (directory / "account.json").write_text(json.dumps({"key": key, "bitbrowser_profile_id": profile}),
                                                 encoding="utf-8")
    calls = []

    def preview(self, *, window_seqs):
        calls.append(window_seqs)
        return [{"fields": {"比特窗口序号": str(seq)}, "issues": []} for seq in sorted(window_seqs)]

    monkeypatch.setattr(product_table.ProductTable, "preview", preview)
    url = "/api/feishu/products/preview"
    settings = {"quantity": 1, "interval": 0, "parallel": 1, "headless": False}
    body = {"account_keys": ["A2", "A1"], "settings": settings}
    result = server.post(url, body).json()
    assert result["windows"] == {"A2": 45, "A1": 41}
    assert [(t["batch"], t["index"]) for t in result["plan"]] == [(1, 1), (2, 0)]
    assert server.post(url, {"account_keys": ["A1"]}).json()["windows"] == {"A1": 41}
    for keys in [[], [""], ["A1", "A1"], ["A3"], ["A2", "A3"], "A1", None]:
        assert server.post(url, {"account_keys": keys}).status_code == 400
    for seq in [None, True, 41, 0, -1]:
        profiles[0]["seq"] = seq
        write_profiles()
        assert "序号" in server.post(url, body).json()["error"]
    assert calls == [{41, 45}, {41}]
    for key, value in [("publishSettings", settings), ("productPageSize", 50)]:
        assert server.post("/api/ui/prefs", {"key": key, "value": value}).status_code == 200
        assert _page_prefs(server)[1][key] == value
    for invalid in ({"quantity": 0}, {"interval": -1}, {"parallel": False}, {"headless": 1}, {"other": 1}):
        bad = {**settings, **invalid}
        assert server.post(url, {**body, "settings": bad}).status_code == 400
        assert server.post("/api/ui/prefs", {"key": "publishSettings", "value": bad}).status_code == 400


def test_feishu_register_busy_bridge_leaves_bind_error(server, tmp_path, feishu_env, feishu_calls, monkeypatch):
    """扫码成功但消息桥仍在使用飞书：凭证照常写入，绑定记为出错，停止服务后点“开始绑定”。"""
    monkeypatch.setenv("FEISHU_ENABLED", "false")
    feishu_calls.scanned.set()
    server.post("/api/feishu/register/start", {})
    wait_register_state(server, "done")
    assert "停止服务" in wait_bind_state(server, "error")["error"]
    assert feishu_calls.waits == []
    assert server.get("/api/settings/feishu").json()["settings"]["owner"] is True


def test_feishu_register_errors_and_cancel(server, tmp_path, feishu_env, monkeypatch):
    from lark_oapi.scene.registration.errors import (
        AppAccessDeniedError,
        AppExpiredError,
        RegisterAppError,
    )

    from goofish_bridge import feishu_register

    monkeypatch.setenv("FEISHU_ENABLED", "false")
    for exc, text in ((AppExpiredError("expired_token", ""), "已过期"),
                      (AppAccessDeniedError("access_denied", ""), "取消创建"),
                      (RegisterAppError("server_error", ""), "server_error"),
                      (KeyError("client_id"), "未返回完整"),
                      (RuntimeError("x"), "RuntimeError")):
        def failing(on_qr_code, cancel_event, exc=exc):
            raise exc

        monkeypatch.setattr(feishu_register, "register_app", failing)
        server.post("/api/feishu/register/start", {})
        assert text in wait_register_state(server, "error")["error"]
    # 没有扫码人信息时不写凭证。
    monkeypatch.setattr(feishu_register, "register_app",
                        lambda on_qr_code, cancel_event: {"client_id": "cli_x", "client_secret": "s"})
    server.post("/api/feishu/register/start", {})
    assert "未返回完整" in wait_register_state(server, "error")["error"]
    released = threading.Event()

    def blocking(on_qr_code, cancel_event):
        on_qr_code({"url": "https://open.feishu.cn/page/launcher?user_code=TEST", "expire_in": 600})
        assert cancel_event.wait(5)
        released.set()
        # 取消后 SDK 仍可能返回结果，此时不写凭证。
        return {"client_id": "cli_late", "client_secret": "late-secret", "user_info": {"open_id": "ou_late"}}

    monkeypatch.setattr(feishu_register, "register_app", blocking)
    server.post("/api/feishu/register/start", {})
    wait_register_state(server, "waiting")
    assert server.post("/api/feishu/register/cancel", {}).json()["register"]["state"] == "idle"
    assert released.wait(5)
    time.sleep(0.1)
    assert server.get("/api/feishu/register").json()["register"]["state"] == "idle"
    assert not (tmp_path / ".env").exists() and not (tmp_path / "feishu-owner.json").exists()


def test_check_bitbrowser_reports_result_without_raising():
    from goofish_bridge.bitbrowser_cookie import BitBrowserError
    from goofish_bridge.local_settings import check_bitbrowser

    calls = []

    class Fake:
        def __init__(self, url, timeout):
            calls.append((url, timeout))

        def ping(self):
            if calls[-1][0].endswith("1"):
                raise BitBrowserError("比特浏览器 API 不可用：/group/list")

    assert check_bitbrowser("http://127.0.0.1:54345/", Fake) == {"reachable": True, "message": "连接成功"}
    assert check_bitbrowser("http://127.0.0.1:1", Fake)["reachable"] is False
    assert calls == [("http://127.0.0.1:54345", 5), ("http://127.0.0.1:1", 5)]
    with pytest.raises(ValueError, match="格式"):
        check_bitbrowser("not-a-url", Fake)


def test_test_bitbrowser_endpoint_reports_unreachable(server):
    body = server.post("/api/settings/test-bitbrowser", {"bitbrowser_api_url": "http://127.0.0.1:1"}).json()
    assert body["ok"] and body["reachable"] is False
    assert body["message"] == "连接不上，请确认比特浏览器已打开、地址填写正确"


@pytest.mark.parametrize(("cause", "message"), [
    (requests.ConnectTimeout(), "比特浏览器没有响应，请稍后再试"),
    (requests.ConnectionError(), "连接不上，请确认比特浏览器已打开、地址填写正确"),
    (requests.HTTPError(response=SimpleNamespace(status_code=429)), "比特浏览器正忙，请稍后再试"),
    (requests.HTTPError(response=SimpleNamespace(status_code=500)), "连接不上，请确认比特浏览器已登录、地址填写正确"),
    (ValueError("bad json"), "连接不上，请确认比特浏览器已登录、地址填写正确"),
    (None, "连接不上，请确认比特浏览器已登录、地址填写正确"),
])
def test_check_bitbrowser_explains_failure_in_plain_words(cause, message):
    # 测试连接给使用者看：不出现接口路径、HTTP 状态码等技术细节，按失败类型说清怎么处理。
    from goofish_bridge.bitbrowser_cookie import BitBrowserError
    from goofish_bridge.local_settings import check_bitbrowser

    class Fake:
        def __init__(self, url, timeout):
            pass

        def ping(self):
            try:
                raise cause or RuntimeError()
            except Exception as exc:
                raise BitBrowserError("比特浏览器 API 返回失败：/group/list：未登录") from (cause and exc)

    assert check_bitbrowser("http://127.0.0.1:54345", Fake) == {"reachable": False, "message": message}


def test_open_knowledge_creates_template_then_opens(server, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr("goofish_bridge.web_api.open_file", opened.append)
    assert server.post("/api/knowledge/open", {}).json()["ok"]
    path = tmp_path / "知识库.md"
    assert opened == [path] and "<!--" in path.read_text(encoding="utf-8")
    # 已有内容不覆盖。
    path.write_bytes("# 发货\n当天发".encode())
    assert server.post("/api/knowledge/open", {}).json()["ok"]
    assert path.read_text(encoding="utf-8") == "# 发货\n当天发"

    def broken(path):
        raise OSError("no app")

    monkeypatch.setattr("goofish_bridge.web_api.open_file", broken)
    response = server.post("/api/knowledge/open", {})
    assert response.status_code == 500 and "本地读写" in response.json()["error"]


def test_open_file_always_uses_notepad(monkeypatch, tmp_path):
    # .md 的默认程序常是 VS Code 等开发工具，固定用记事本。
    started = []
    monkeypatch.setattr("goofish_bridge.web_api.subprocess.Popen", started.append)
    web_api.open_file(tmp_path / "知识库.md")
    assert started == [["notepad.exe", str(tmp_path / "知识库.md")]]


def test_knowledge_organize_adopt_and_ignore(server, tmp_path, monkeypatch):
    from goofish_bridge import kb_harvest
    from goofish_bridge.ai_client import AiError

    assert server.get("/api/knowledge/suggestions").json()["suggestions"] == []
    candidates = []
    monkeypatch.setattr(Store, "kb_candidates", lambda self, since, until: list(candidates))
    # 没有新记录时不调用 AI，只前移整理时间。
    monkeypatch.setattr(kb_harvest, "organize", lambda *args, **kwargs: pytest.fail("没有材料不应调用 AI"))
    assert server.post("/api/knowledge/organize", {}).json() == {"ok": True, "candidates": 0, "added": 0}
    first_at = server.get("/api/knowledge/suggestions").json()["harvest_at"]
    assert first_at > 0

    candidates[:] = [{"kind": "answered", "question": "包邮吗", "answer": "江浙沪包邮", "item_id": "1086704869812",
                      "at": 1}]
    (tmp_path / "知识库.md").write_bytes("# 发货\n当天发\n".encode())
    seen = {}

    def fake(settings, materials, knowledge_text, items, known):
        seen.update(materials=materials, knowledge=knowledge_text, items=items)
        return [{"target": "knowledge", "item_id": "", "question": "包邮吗", "answer": "江浙沪包邮", "asked": 1,
                 "conflict": ""},
                {"target": "item", "item_id": "1086704869812", "question": "什么尺寸", "answer": "", "asked": 2,
                 "conflict": "与商品资料不一致"}]

    monkeypatch.setattr(kb_harvest, "organize", fake)
    assert server.post("/api/knowledge/organize", {}).json()["added"] == 2
    assert seen["knowledge"] == "## 发货\n当天发" and list(seen["items"]) == ["1086704869812"]
    rows = server.get("/api/knowledge/suggestions").json()["suggestions"]
    assert [(r["question"], r["asked"]) for r in rows] == [("什么尺寸", 2), ("包邮吗", 1)]
    item_row, kb_row = rows

    # 失败时报给使用者，不前移整理时间。
    def broken(*args, **kwargs):
        raise AiError("TIMEOUT", "模型请求超时")

    monkeypatch.setattr(kb_harvest, "organize", broken)
    before = server.get("/api/knowledge/suggestions").json()["harvest_at"]
    failed = server.post("/api/knowledge/organize", {})
    assert failed.status_code == 400 and failed.json()["error"] == "整理失败：模型请求超时"
    assert server.get("/api/knowledge/suggestions").json()["harvest_at"] == before

    # 采纳：答案以界面上改过的为准；空答案不能采纳；处理过的不能再处理。
    empty = server.post("/api/knowledge/adopt", {"id": item_row["id"], "question": "什么尺寸", "answer": " "})
    assert empty.status_code == 400 and "都要填写" in empty.json()["error"]
    assert server.post("/api/knowledge/adopt", {"id": kb_row["id"], "question": "包邮吗",
                                                "answer": "江浙沪包邮，偏远地区不包"}).json()["ok"]
    assert (tmp_path / "知识库.md").read_text(encoding="utf-8").endswith(
        "# 常见问题\n- 问：包邮吗 答：江浙沪包邮，偏远地区不包\n")
    again = server.post("/api/knowledge/adopt", {"id": kb_row["id"], "question": "包邮吗", "answer": "x"})
    assert again.status_code == 400 and "已处理" in again.json()["error"]
    assert server.post("/api/knowledge/adopt", {"id": item_row["id"], "question": "什么尺寸",
                                                "answer": "长 30 厘米"}).json()["ok"]
    assert server.get("/api/items").json()["notes"][0]["notes"] == "问：什么尺寸\n答：长 30 厘米"
    assert server.get("/api/knowledge/suggestions").json()["suggestions"] == []
    assert server.post("/api/knowledge/ignore", {"id": item_row["id"]}).json()["ignored"] is False


def test_import_knowledge_uploads_raw_file(server, tmp_path):
    def upload(payload, name="常见问题.txt", content_type="application/octet-stream"):
        return server.http.post(server.url + "/api/knowledge/import", params={"name": name}, data=payload,
                                headers={"X-Token": TOKEN, "Content-Type": content_type})

    body = upload("# 自提\n不支持自提".encode()).json()
    assert body == {"ok": True, "sections": 1}
    assert (tmp_path / "知识库.md").read_text(encoding="utf-8").endswith("# 自提\n不支持自提\n")
    assert upload(b"x", content_type="application/json").status_code == 415
    bad = upload(b"x", name="a.pdf")
    assert bad.status_code == 400 and "只支持" in bad.json()["error"]
    assert server.http.post(server.url + "/api/knowledge/import", data=b"x",
                            headers={"X-Token": TOKEN, "Content-Type": "application/octet-stream"}).status_code == 400
    assert server.http.post(server.url + "/api/knowledge/import", params={"name": "a.txt"}, data=b"x",
                            headers={"Content-Type": "application/octet-stream"}).status_code == 401
    # 超过上限不读入请求体并关闭连接。
    with contextlib.suppress(requests.ConnectionError):
        assert upload(b"x" * (10 * 1024 * 1024 + 1)).status_code == 413


class FakeWindows:
    def __init__(self, url, timeout):
        assert timeout == 15

    def all_profiles(self):
        from goofish_bridge.bitbrowser_cookie import BitBrowserProfile

        return [BitBrowserProfile("p1", "店一", "闲鱼", 1), BitBrowserProfile("p2", "其他", "工作", 2)]


def test_window_list_marks_selection_and_bound_account(tmp_path):
    from goofish_bridge.monitor_selection import list_windows, load_selection, update_selection

    (tmp_path / "accounts" / "A1").mkdir(parents=True)
    (tmp_path / "accounts" / "A1" / "account.json").write_text(
        json.dumps({"key": "A1", "bitbrowser_profile_id": "p1"}), encoding="utf-8")
    raw = {"bitbrowser": {}}
    listed = list_windows(tmp_path, raw, FakeWindows)
    assert listed["selected"] == [] and listed["error"] == ""
    assert [(w["id"], w["group"], w["selected"], w["account"]) for w in listed["profiles"]] == [
        ("p1", "闲鱼", False, "A1"), ("p2", "工作", False, "")]
    saved = update_selection(tmp_path, raw, ["p2"], FakeWindows)
    assert saved["selected"] == ["p2"] and [w["selected"] for w in saved["profiles"]] == [False, True]
    with pytest.raises(ValueError, match="不存在"):
        update_selection(tmp_path, raw, ["p2", "gone"], FakeWindows)
    assert load_selection(tmp_path) == ["p2"]


class CountingWindows(FakeWindows):
    calls = 0
    fail = False

    def all_profiles(self):
        from goofish_bridge.bitbrowser_cookie import BitBrowserError

        CountingWindows.calls += 1
        if CountingWindows.fail:
            raise BitBrowserError("比特浏览器 API 响应超时（15 秒）：/group/list") from requests.ReadTimeout()
        return super().all_profiles()


@pytest.fixture
def counting():
    CountingWindows.calls, CountingWindows.fail = 0, False
    return CountingWindows


def test_settings_page_uses_cached_window_list(tmp_path, counting):
    # 比特列表接口常要十几秒；切到设置页直接显示缓存，只有点刷新才访问比特。
    from goofish_bridge.monitor_selection import list_windows

    raw = {"bitbrowser": {}}
    first = list_windows(tmp_path, raw, counting)
    assert counting.calls == 1 and first["fetched_at"] > 0
    again = list_windows(tmp_path, raw, counting)
    assert counting.calls == 1
    assert [w["id"] for w in again["profiles"]] == ["p1", "p2"] and again["fetched_at"] == first["fetched_at"]
    assert again["profiles"][0] == {"id": "p1", "name": "店一", "group": "闲鱼", "seq": 1,
                                    "selected": False, "account": ""}
    list_windows(tmp_path, raw, counting, refresh=True)
    assert counting.calls == 2


def test_cached_list_recomputes_selection_and_bound_account(tmp_path, counting):
    from goofish_bridge.monitor_selection import list_windows, save_selection

    raw = {"bitbrowser": {}}
    list_windows(tmp_path, raw, counting)
    save_selection(tmp_path, ["p2"])
    (tmp_path / "accounts" / "A1").mkdir(parents=True)
    (tmp_path / "accounts" / "A1" / "account.json").write_text(
        json.dumps({"key": "A1", "bitbrowser_profile_id": "p1"}), encoding="utf-8")
    listed = list_windows(tmp_path, raw, counting)
    assert counting.calls == 1
    assert [(w["id"], w["selected"], w["account"]) for w in listed["profiles"]] == [
        ("p1", False, "A1"), ("p2", True, "")]


def test_refresh_failure_keeps_cached_list_with_reason(tmp_path, counting):
    from goofish_bridge.monitor_selection import list_windows

    raw = {"bitbrowser": {}}
    cached = list_windows(tmp_path, raw, counting)
    counting.fail = True
    failed = list_windows(tmp_path, raw, counting, refresh=True)
    assert failed["error"] == "比特浏览器没有响应，请稍后再试"
    assert [w["id"] for w in failed["profiles"]] == ["p1", "p2"] and failed["fetched_at"] == cached["fetched_at"]


@pytest.mark.parametrize("content", ["坏数据", '{"profiles": "x"}', '{"api_url": "http://127.0.0.1:54345"}'])
def test_invalid_cache_or_other_address_reads_bitbrowser_again(tmp_path, counting, content):
    from goofish_bridge.monitor_selection import list_windows

    (tmp_path / "bitbrowser_windows_cache.json").write_text(content, encoding="utf-8")
    list_windows(tmp_path, {"bitbrowser": {}}, counting)
    assert counting.calls == 1
    # 缓存属于另一个比特地址（如换了电脑）时不沿用。
    list_windows(tmp_path, {"bitbrowser": {"enabled": True, "api_url": "http://127.0.0.1:50000"}}, counting)
    assert counting.calls == 2


def test_save_selection_checks_against_cache_without_calling_bitbrowser(tmp_path, counting):
    from goofish_bridge.monitor_selection import list_windows, load_selection, update_selection

    raw = {"bitbrowser": {}}
    list_windows(tmp_path, raw, counting)
    counting.fail = True
    saved = update_selection(tmp_path, raw, ["p1"], counting)
    assert counting.calls == 1 and saved["selected"] == ["p1"] and saved["error"] == ""
    with pytest.raises(ValueError, match="不存在"):
        update_selection(tmp_path, raw, ["p1", "gone"], counting)
    assert load_selection(tmp_path) == ["p1"]


def test_window_endpoint_refreshes_only_when_asked(server, monkeypatch):
    from goofish_bridge import monitor_selection

    seen = []
    monkeypatch.setattr(monitor_selection, "list_windows",
                        lambda root, raw, refresh=False: seen.append(refresh) or {"profiles": []})
    server.get("/api/bitbrowser/profiles")
    server.get("/api/bitbrowser/profiles?refresh=1")
    assert seen == [False, True]


def test_window_endpoints_report_unreachable_and_allow_clearing(server, tmp_path, monkeypatch):
    monkeypatch.setenv("BITBROWSER_API_URL", "http://127.0.0.1:1")
    body = server.get("/api/bitbrowser/profiles").json()
    assert body["ok"] and body["profiles"] == []
    assert body["error"] == "连接不上，请确认比特浏览器已打开、地址填写正确"
    response = server.post("/api/bitbrowser/selection", {"profile_ids": ["p1"]})
    assert response.status_code == 400
    assert response.json()["error"] == "无法核对比特窗口：连接不上，请确认比特浏览器已打开、地址填写正确"
    assert not (tmp_path / "monitored_profiles.json").exists()
    assert server.post("/api/bitbrowser/selection", {"profile_ids": []}).json()["selected"] == []
    assert server.post("/api/bitbrowser/selection", {"profile_ids": "p1"}).status_code == 400


def test_window_list_failure_without_network_cause_uses_plain_words(tmp_path, monkeypatch):
    # 比特返回失败（如未登录）或列表数据异常时没有网络层原因，提示登录并刷新重试，不显示接口路径。
    from goofish_bridge import monitor_selection
    from goofish_bridge.bitbrowser_cookie import BitBrowserError

    monkeypatch.setenv("BITBROWSER_API_URL", "http://127.0.0.1:54345")

    class Fake:
        def __init__(self, url, timeout):
            pass

        def all_profiles(self):
            raise BitBrowserError("比特浏览器 API 返回失败：/browser/list：未登录")

    result = monitor_selection.list_windows(tmp_path, {}, client_factory=Fake)
    assert result["error"] == "读取窗口列表失败，请确认比特浏览器已登录，稍后点“刷新列表”重试"


def test_frozen_bridge_control_uses_builtin_script(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    runner = FakeRunner()
    BridgeControl(tmp_path, python="app.exe", runner=runner).begin("stop", wait=True)
    assert runner.calls[0][:3] == ["app.exe", "--bridge-control", "stop"]


def test_delete_account_requires_stopped_bridge_and_purges_chats(server, tmp_path):
    (tmp_path / "accounts" / "A1").mkdir(parents=True)
    (tmp_path / "accounts" / "A1" / "account.json").write_text(json.dumps(
        {"key": "A1", "name": "小店", "expected_uid": "uid-a", "data_dir": "./accounts/A1"}), encoding="utf-8")
    assert server.post("/api/reply", {"account": "A1", "cid": "chat", "customer": "buyer", "text": "稍等"}).json()["ok"]
    running = server.post("/api/accounts/delete", {"account": "A1"})
    assert running.status_code == 400 and "停止服务" in running.json()["error"]
    server.alive = False
    deleted = server.post("/api/accounts/delete", {"account": "A1"}).json()["deleted"]
    assert deleted["name"] == "小店" and deleted["cancelled_replies"] == 1
    assert deleted["moved_to"].startswith("accounts/_deleted/A1-")
    status = server.get("/api/status").json()
    assert status["accounts"] == [] and status["auto_reply"]["account_count"] == 0
    # 删除时取消的回复不计入“发送异常”。
    assert status["queue"] == {}
    assert server.get("/api/rules").json()["accounts"] == []
    assert server.get("/api/chats").json()["chats"] == []
    assert server.get("/api/chats", params={"account": "A1"}).json()["chats"] == []
    messages = server.get("/api/transcript", params={"account": "A1", "cid": "chat", "customer": "buyer"}).json()
    assert messages["messages"] == []
    bad = server.post("/api/reply", {"account": "A1", "cid": "chat", "customer": "buyer", "text": "好"})
    assert bad.status_code == 400 and "账号未初始化" in bad.json()["error"]
    # 账号行和编号目录都已移除，再删提示不存在。
    assert not (tmp_path / "accounts" / "A1").exists()
    assert server.post("/api/accounts/delete", {"account": "A1"}).json()["error"] == "账号不存在"
    assert server.post("/api/accounts/delete", {"account": "A9"}).json()["error"] == "账号不存在"


def test_status_marks_accounts_of_selected_windows(server, tmp_path):
    from goofish_bridge.monitor_selection import save_selection

    seed = Store(tmp_path / "bridge.sqlite")
    seed.bind_account("A2", "uid-b", "未勾选店", now=100)
    seed.close()
    for key, profile in (("A1", "p1"), ("A2", "p2")):
        (tmp_path / "accounts" / key).mkdir(parents=True, exist_ok=True)
        (tmp_path / "accounts" / key / "account.json").write_text(json.dumps(
            {"key": key, "name": key, "expected_uid": "", "data_dir": f"./accounts/{key}",
             "bitbrowser_profile_id": profile}), encoding="utf-8")
    save_selection(tmp_path, ["p1"])
    accounts = {a["account_key"]: a["monitored"] for a in server.get("/api/status").json()["accounts"]}
    assert accounts == {"A1": True, "A2": False}
    # 勾选记录损坏时按都未勾选。
    (tmp_path / "monitored_profiles.json").write_text("坏", encoding="utf-8")
    assert not any(a["monitored"] for a in server.get("/api/status").json()["accounts"])


def seed_workbench_shops(root, count):
    """各店使用相同会话和买家标识，旧店的消息较新，便于检查筛选是否先于条数限制。"""
    seed = Store(root / "bridge.sqlite")
    try:
        now = time.time()
        # 旧店消息比新店靠前，所有模拟消息都在启用未读统计之后。
        with seed.db:
            seed.db.execute("UPDATE runtime_flags SET value=? WHERE name='unread_since'", (str(now - 60),))
        for number in range(1, count + 1):
            key, uid = f"A{number}", f"uid-{number}"
            folder = root / "accounts" / key
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "account.json").write_text(json.dumps(
                {"key": key, "bitbrowser_profile_id": f"p{number}"}), encoding="utf-8")
            if number == 1:
                continue  # 测试服务已建好 A1 的会话。
            seed.bind_account(key, uid, f"店铺{number}")
            seed.ingest(dict(account_key=key, account_uid=uid, source_message_id="m1", customer_uid="buyer",
                             cid="chat", text=f"消息{number}", source_time=now - number, received_at=now - number,
                             parse_state="OK", message_type="text", customer_name=f"买家{number}"))
    finally:
        seed.close()


def test_workbench_changes_six_shops_to_three_before_filtering_and_limiting(server, tmp_path):
    seed_workbench_shops(tmp_path, 9)
    server.alive = False

    def keys(**params):
        return [c["account_key"] for c in server.get("/api/chats", params=params).json()["chats"]]

    first = [f"p{i}" for i in range(1, 7)]
    monitor_selection.save_selection(tmp_path, first)
    assert keys() == [f"A{i}" for i in range(1, 7)]
    monitor_selection.save_selection(tmp_path, ["p7", "p8", "p9"])
    assert keys(limit=2) == ["A7", "A8"]
    assert keys(name="买家") == ["A7", "A8", "A9"]
    assert keys(account="A2") == [] and keys(account="A8") == ["A8"]
    assert keys(name="小王") == []
    status = server.get("/api/status").json()
    assert len(status["accounts"]) == 9
    assert status["auto_reply"]["account_count"] == 3
    assert [a["account_key"] for a in status["accounts"] if a["unread"]] == ["A7", "A8", "A9"]
    target = {"account": "A1", "cid": "chat", "customer": "buyer"}
    assert server.get("/api/transcript", params=target).json()["messages"] == []
    assert server.get("/api/orders", params=target).status_code == 400
    assert server.post("/api/reply", {**target, "text": "旧窗口残留回复"}).status_code == 400
    assert server.post("/api/ship", {**target, "order_id": "12345"}).status_code == 400
    assert server.post("/api/chats/read", target).status_code == 400
    monitor_selection.save_selection(tmp_path, first)
    assert server.get("/api/transcript", params=target).json()["messages"][0]["text"] == "在吗"
    assert server.get("/api/status").json()["accounts"][0]["unread"] == 1


@pytest.mark.parametrize(("path", "field"), [("auto-reply", "auto_reply_enabled"), ("auto-ship", "auto_ship_enabled")])
def test_workbench_switches_only_change_selected_or_still_running_shops(server, tmp_path, path, field):
    seed_workbench_shops(tmp_path, 3)
    monitor_selection.save_selection(tmp_path, ["p2"])

    def enabled():
        return [a["account_key"] for a in server.get("/api/status").json()["accounts"] if a[field]]

    # A1 取消勾选后仍在运行，A2 已勾选但尚未启动，A3 仅保留历史数据。
    assert server.post(f"/api/{path}", {"enabled": True}).json()["ok"]
    assert enabled() == ["A1", "A2"]
    # 明确指定单店时保留设置页的管理能力，随后关闭全部也不影响它。
    assert server.post(f"/api/{path}", {"account": "A3", "enabled": True}).json()["ok"]
    server.alive = False
    assert server.post(f"/api/{path}", {"enabled": False}).json()["ok"]
    assert enabled() == ["A1", "A3"]
    assert server.get("/api/status").json()["auto_reply"]["enabled_count"] == 0
    monitor_selection.save_selection(tmp_path, [])
    assert server.post(f"/api/{path}", {"enabled": False}).status_code == 400
    assert enabled() == ["A1", "A3"]


def test_empty_or_broken_selection_never_falls_back_to_history(server, tmp_path):
    server.alive = False
    for content in ('{"profile_ids":[]}', '坏数据'):
        (tmp_path / "monitored_profiles.json").write_text(content, encoding="utf-8")
        assert server.get("/api/chats").json()["chats"] == []
        assert server.get("/api/status").json()["auto_reply"]["account_count"] == 0
        assert server.post("/api/auto-reply", {"enabled": True}).status_code == 400
        assert server.get("/api/status").json()["feishu"]["enabled"] is True


def test_reconnect_account_requires_running_monitored_account(server, tmp_path):
    seed = Store(tmp_path / "bridge.sqlite")
    seed.bind_account("A2", "uid-b", "未监控店", now=100)
    seed.close()
    assert server.post("/api/accounts/reconnect", {"account": "A1"}).json()["ok"]
    unmonitored = server.post("/api/accounts/reconnect", {"account": "A2"})
    assert unmonitored.status_code == 400 and "未在监控中" in unmonitored.json()["error"]
    assert server.post("/api/accounts/reconnect", {"account": "A9"}).json()["error"] == "账号未初始化"
    server.alive = False
    stopped = server.post("/api/accounts/reconnect", {"account": "A1"})
    assert stopped.status_code == 400 and "服务未运行" in stopped.json()["error"]
    seed = Store(tmp_path / "bridge.sqlite")
    assert seed.take_reconnect_requests() == ["A1"]
    seed.close()


def test_chat_list_follows_history_days_and_filters_by_nickname(server, tmp_path, monkeypatch):
    # 保存设置会把地址写进进程环境变量，先登记以便测试结束还原，否则会串到之后的 AI 设置测试。
    monkeypatch.setenv("BITBROWSER_API_URL", "")
    monkeypatch.setenv("AI_BASE_URL", "")
    assert server.post("/api/settings", {**VALID_SETTINGS, "history_days": 7}).json()["settings"]["history_days"] == 7
    now = time.time()
    # Store 连接不能跨线程使用，测试线程另开连接写入同一数据库。
    seed = Store(tmp_path / "bridge.sqlite")
    seed.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="old", customer_uid="old-buyer",
                     cid="old-chat", text="五天前", source_time=now - 5 * 86400, received_at=now - 5 * 86400,
                     parse_state="OK", message_type="text", customer_name="老张_100%"))
    seed.close()
    names = lambda **params: [c["customer_name"] for c in server.get("/api/chats", params=params).json()["chats"]]  # noqa: E731
    assert names() == ["小王", "老张_100%"]
    # 下划线和百分号按字面匹配，不当作通配符。
    assert names(name="张_100%") == ["老张_100%"] and names(name="张%") == []
    assert names(name=" 小 ") == ["小王"]
    assert server.post("/api/settings", {**VALID_SETTINGS, "history_days": 3}).json()["ok"]
    assert names() == ["小王"]


def test_records_page_hides_single_and_all_decisions(server, tmp_path):
    seed = Store(tmp_path / "bridge.sqlite")
    inbox = seed.db.execute("SELECT id FROM inbox_messages").fetchone()[0]
    seed.skip_auto_reply(inbox, "UNSUPPORTED_TYPE")
    seed.close()
    assert [d["inbox_message_id"] for d in server.get("/api/decisions").json()["decisions"]] == [inbox]
    assert server.post("/api/decisions/delete", {"inbox_message_id": " "}).status_code == 400
    assert server.post("/api/decisions/delete", {"inbox_message_id": inbox}).json()["hidden"] == 1
    assert server.get("/api/decisions").json()["decisions"] == []
    assert server.post("/api/decisions/clear", {}).json()["hidden"] == 0


def test_local_file_error_returns_json_error(tmp_path):
    """保存图片等本地文件读写失败（如磁盘满）时返回 JSON 错误，界面能显示原因而不是连接中断。"""
    api = Api.__new__(Api)
    api.store_runner = None

    def broken(query, body):
        raise OSError(28, "No space left on device")

    api.routes = {("POST", "/api/reply-image"): broken}
    status, payload = api.handle("POST", "/api/reply-image", {}, {})
    assert status == 500 and payload["ok"] is False and "OSError" in payload["error"]
