"""商品发布表离线验收。所有表、授权、记录均为内存模拟。"""

import base64
import gzip
import json
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from goofish_bridge import feishu_adapter, feishu_register, product_table
from goofish_bridge.feishu_bitable import Bitable, BitableError
from goofish_bridge.product_table import SPEC, ProductTable, ensure_table, preview_row


class FakeTable:
    def __init__(self, *_):
        self.calls, self.tables_list, self.columns, self.rows = [], [], [], []

    def create_bitable(self, name):
        self.calls.append(("base", name))
        return {"app_token": "privateBase", "url": "https://example.feishu.cn/base/privateBase"}

    def add_editor(self, token, owner):
        self.calls.append(("edit", owner))

    def tables(self, token):
        return self.tables_list

    def create_table(self, token, name, fields):
        self.calls.append(("table", name))
        self.columns = list(fields)
        self.tables_list.append({"name": name, "table_id": "privateTab"})
        return "privateTab"

    def fields(self, token, table_id):
        return self.columns

    def create_field(self, token, table_id, field):
        self.calls.append(("field", field["field_name"]))
        self.columns.append(field)

    def records(self, token, table_id, names):
        assert table_id == "privateTab" and token == "privateBase"
        assert names == [key for key in SPEC if key in {field["field_name"] for field in self.columns}]
        return self.rows


@pytest.fixture
def products(tmp_path, monkeypatch):
    monkeypatch.setenv("FEISHU_APP_ID", "cli_current")
    monkeypatch.setenv("FEISHU_APP_SECRET", "local-test")
    monkeypatch.setenv("FEISHU_ENABLED", "false")
    feishu_adapter.save_owner(tmp_path, "cli_current", "owner")
    client = FakeTable()
    monkeypatch.setattr(product_table, "Bitable", lambda *_: client)
    table = ProductTable(tmp_path, {})
    path = table._account()[0]
    return table, client, path


def test_registration_keeps_bot_and_adds_table_scope(monkeypatch):
    from lark_oapi.scene import registration

    def register(callback, **kwargs):
        callback({"url": "https://accounts.feishu.cn/test?code=test%2B1&from=sdk", "expire_in": 60})
    old = registration.requests
    monkeypatch.setattr(registration, "register_app", register)
    calls = []
    feishu_register.register_app(calls.append, threading.Event())
    query = parse_qs(urlsplit(calls[0]["url"]).query)
    assert calls[0]["expire_in"] == 60 and query["code"] == ["test+1"]
    scopes = json.loads(gzip.decompress(base64.urlsafe_b64decode(query["addons"][0] + "===")))
    assert scopes == {"scopes": {"tenant": ["bitable:app"]}}
    assert registration.requests is old


def test_create_once_repair_and_check_types(products, monkeypatch):
    service, client, path = products
    assert service.status()["state"] == "idle"
    ensure_table(client, path, "owner")
    assert client.calls == [("base", "闲鱼工作台"), ("edit", "owner"), ("table", "商品发布")]
    assert service.status()["state"] == "ready"
    assert "privateBase" not in path.read_text(encoding="utf-8")
    assert client.columns[0]["type"] == 1 and SPEC["宝贝图片"]["type"] == 17
    assert SPEC["服务"]["type"] == 4 and SPEC["比特窗口序号"]["type"] == 2
    client.calls.clear()
    ensure_table(client, path, "owner")
    assert client.calls == []
    client.columns = [f for f in client.columns if f["field_name"] not in ("服务", "库存")]
    with pytest.raises(BitableError, match="检查并补齐"):
        service.preview()
    assert client.calls == []
    ensure_table(client, path, "owner")
    assert client.calls == [("field", "库存"), ("field", "服务")]
    client.columns[0] = {"field_name": "商品名称", "type": 2}
    with pytest.raises(BitableError, match="商品名称」应为文本"):
        ensure_table(client, path, "owner")
    assert client.columns[0]["type"] == 2
    opened = []
    monkeypatch.setattr(product_table.webbrowser, "open_new_tab", lambda url: opened.append(url) or True)
    service.open()
    assert opened == ["https://example.feishu.cn/base/privateBase?table=privateTab"]
    monkeypatch.setenv("FEISHU_APP_ID", "cli_other")
    assert service.status()["state"] == "unconfigured"
    with pytest.raises(ValueError):
        service.preview()
    feishu_adapter.save_owner(service.root, "cli_other", "else")
    assert service.status()["state"] == "idle"


def test_resume_after_partial_creation_and_damaged_file(products, monkeypatch):
    service, client, path = products
    original = client.create_table
    def late(*args):
        original(*args)
        raise BitableError("连接中断")
    monkeypatch.setattr(client, "create_table", late)
    with pytest.raises(BitableError, match="中断"):
        ensure_table(client, path, "owner")
    ensure_table(client, path, "owner")
    assert len(client.calls) == 3 and service.status()["state"] == "ready"
    client.tables_list.clear()
    with pytest.raises(BitableError, match="回收站"):
        ensure_table(client, path, "owner")
    path.write_text("损坏", encoding="utf-8")
    assert service.status()["state"] == "error"
    with pytest.raises(BitableError, match="未自动新建"):
        ensure_table(client, path, "owner")
    assert len(client.calls) == 3


def test_selected_windows_pending_and_legacy_columns(products):
    service, client, path = products
    ensure_table(client, path, "owner")
    client.calls.clear()
    assert SPEC["规格"]["type"] == 1 and SPEC["发布状态"]["type"] == 3
    client.rows = [{"fields": {"比特窗口序号": number, "发布状态": status, "规格": [{"text": "电子版"}]}}
                   for number, status in [(45.0, ""), (4, {"name": "待发布"}), (45, "已发布"),
                                          (45, "暂停"), (450, None), (None, ""), (4.5, ""), (0, "")]]
    rows = service.preview(window_seqs={45, 4})
    assert [r["fields"]["比特窗口序号"] for r in rows] == ["45", "4"]
    assert rows[1]["fields"]["规格"] == "电子版"
    assert service.preview(window_seqs=set()) == []
    client.columns = [f for f in client.columns if f["field_name"] not in {"规格", "发布状态"}]
    client.rows = [{"fields": {"比特窗口序号": 45}}]
    assert service.preview(window_seqs={45})[0]["fields"]["规格"] == ""
    assert client.calls == []
    ensure_table(client, path, "owner")
    assert client.calls == [("field", "规格"), ("field", "发布状态")]


def test_preview_queue_orders_per_shop_and_limits_parallel_windows():
    rows = [{"fields": {"比特窗口序号": str(number)}, "issues": ["待检查"] if i == 1 else []}
            for i, number in enumerate([45, 45, 46, 44, 45, 45, 47, 44, 48])]
    plan = product_table.preview_queue(rows, [44, 46, 49, 45, 47], quantity=2, interval=30, parallel=2)
    assert [(task["index"], task["batch"], task["position"], task["offset"]) for task in plan] == [
        (3, 1, 1, 0), (2, 1, 1, 0), (7, 1, 2, 30),
        (0, 2, 1, 0), (6, 2, 1, 0), (4, 2, 2, 30)]
    assert product_table.preview_queue(rows, [49], quantity=1, interval=0, parallel=3) == []
    serial = product_table.preview_queue(rows, [45, 44], quantity=3, interval=0, parallel=1)
    assert [(t["batch"], t["index"], t["offset"]) for t in serial] == [
        (1, 0, 0), (1, 4, 0), (1, 5, 0), (2, 3, 0), (2, 7, 0)]


def test_preview_all_stores_rich_text_prices_and_attachments(products):
    service, client, path = products
    ensure_table(client, path, "owner")
    client.calls.clear()
    assert service.preview() == []
    good = {"商品名称": [{"type": "text", "text": "数学"}, {"text": "课件"}],
            "比特窗口序号": 45.0, "价格": 9.9, "库存": 99, "宝贝描述": [{"text": "面积和面积单位"}],
            "宝贝图片": [{"name": "主图.jpg", "file_token": "hidden", "url": "private-url"}],
            "发货设置": "无需邮寄", "宝贝所在地": "中关村广场", "服务": ["24小时发货"]}
    client.rows = [{"fields": good}, {"fields": {}}, {"fields": None}, {"fields": {"比特窗口序号": 46}},
                   {"fields": {"库存": 0, "价格": 0}}, {"fields": {"支持自提": False}}]
    rows = service.preview()
    assert len(rows) == 3 and rows[0]["issues"] == []
    row = rows[0]["fields"]
    assert (row["比特窗口序号"], row["商品名称"], row["价格"]) == ("45", "数学课件", "9.90")
    assert row["服务"] == ["24小时发货"] and row["宝贝图片"] == ["主图.jpg"]
    assert rows[1]["fields"]["比特窗口序号"] == "46" and rows[1]["issues"]
    assert rows[2]["fields"]["库存"] == "0" and rows[2]["issues"]
    assert all(s not in str(rows) for s in ("hidden", "private-url", "privateBase", "privateTab"))
    assert client.calls == []


def test_preview_invalid_values_and_optional_service():
    for seq in ("NaN", -2, 1.23, 0, "", None):
        row = preview_row({"比特窗口序号": seq, "服务": ["48小时发货", "24小时发货"], "价格": "2.555"})
        issues = "".join(row["issues"])
        assert "比特窗口序号" in issues and "价格" in issues and "只能选一个" in issues
    assert preview_row({"服务": None})["fields"]["服务"] == []


def test_client_pages_and_limited_grant(monkeypatch):
    results = iter([{"items": [{"id": 1}], "has_more": True, "page_token": "p2"},
                    {"items": [{"id": 2}]}, {"items": None}, {"total": 0}, {}])
    calls = []
    def fake(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return next(results)
    client = Bitable("test", "unit")
    monkeypatch.setattr(client, "request", fake)
    assert list(client.records("test", "tab", ["价格"])) == [{"id": 1}, {"id": 2}]
    assert calls[1][2]["params"]["page_token"] == "p2"
    assert list(client.tables("test")) == []
    assert list(client.records("test", "tab", ["价格"])) == []
    client.add_editor("test", "owner")
    assert calls[-1][2]["json"] == {"member_id": "owner", "member_type": "openid", "perm": "edit"}
    assert calls[-1][2]["params"]["need_notification"] == "false"


def test_no_automatic_retry_or_secret_in_error(monkeypatch):
    client = Bitable("test", "unit")
    client._token = "temporary"
    calls = []
    def timeout(*args, **kwargs):
        calls.append(1)
        raise requests.Timeout("hidden-detail")
    monkeypatch.setattr(requests.Session, "request", timeout)
    with pytest.raises(BitableError, match="连接中断") as failure:
        client.create_bitable("闲鱼工作台")
    assert "hidden-detail" not in str(failure.value) and len(calls) == 1
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: SimpleNamespace(
        json=lambda: {"code": 99991672, "msg": "hidden-detail"}))
    with pytest.raises(BitableError, match="权限不足") as failure:
        client.create_bitable("闲鱼工作台")
    message = str(failure.value)
    assert "hidden-detail" not in message
    assert "bitable:app" in message and "发布" in message


def test_http_contract_token_refresh_and_incomplete_pagination(monkeypatch):
    replies = iter([
        {"code": 0, "tenant_access_token": "first"},
        {"code": 99991663},
        {"code": 0, "tenant_access_token": "second"},
        {"code": 0, "data": {"table_id": "new"}},
        {"code": 0, "data": {"items": [], "has_more": True, "page_token": "repeat"}},
        {"code": 0, "data": {"items": [], "has_more": True, "page_token": "repeat"}},
    ])
    calls = []

    def send(session, method, url, **kw):
        assert not session.trust_env and not kw["allow_redirects"]
        calls.append((url, kw))
        return SimpleNamespace(json=lambda: next(replies))

    monkeypatch.setattr(requests.Session, "request", send)
    client = Bitable("test", "unit")
    assert client.create_table("base", "商品发布", product_table.FIELDS) == "new"
    assert calls[0][0].endswith("/auth/v3/tenant_access_token/internal")
    assert calls[1][1]["headers"]["Authorization"] == "Bearer first"
    assert calls[3][1]["headers"]["Authorization"] == "Bearer second"
    assert calls[3][1]["json"]["table"]["fields"][0]["field_name"] == "商品名称"
    with pytest.raises(BitableError, match="分页中断"):
        list(client.tables("base"))
