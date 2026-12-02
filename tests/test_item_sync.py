"""商品同步：个人主页商品列表解析与比特窗口开关策略测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from goofish_bridge import item_sync
from goofish_bridge.bitbrowser_cookie import BitBrowserClient, BitBrowserError
from goofish_bridge.item_sync import (
    ListedItem,
    SyncResult,
    fetch_listed_items,
    needs_description,
    parse_item_detail,
    parse_item_list,
    sync_account_items,
)


def card(item_id="1001", title="商品", price="9.90", status=0, tags=()):
    return {"cardData": {"id": item_id, "title": title, "itemStatus": status, "priceInfo": {"price": price},
                         "itemLabelDataVO": {"labelData": {"r3": {"tagList": [
                             {"data": {"type": "text", "content": tag}} for tag in tags]}}}}}


def payload(*cards, next_page=False, ret="SUCCESS::调用成功"):
    return {"ret": [ret], "data": {"cardList": list(cards), "nextPage": next_page}}


def test_parse_keeps_on_sale_items():
    items, more = parse_item_list(payload(
        card("1", "甲", "8.91", tags=["2人小刀价", "1人想要"]), card("2", "乙", "9.90", tags=["1人想要"]),
        card("3", "已售", status=1), card("", "无 ID"), card("4", " "), card("5", "无价", price=""),
        next_page=True))
    assert items == [ListedItem("1", "甲", "8.91"), ListedItem("2", "乙", "9.90")]
    assert more is True


@pytest.mark.parametrize("bad", [None, [], {"ret": ["SUCCESS"], "data": {}}, {"ret": ["SUCCESS"]}])
def test_parse_rejects_malformed_payload(bad):
    with pytest.raises(BitBrowserError, match="格式异常"):
        parse_item_list(bad)


def test_parse_reports_failed_ret_as_login_problem():
    with pytest.raises(BitBrowserError, match="FAIL_SYS_SESSION_EXPIRED.*登录状态"):
        parse_item_list(payload(ret="FAIL_SYS_SESSION_EXPIRED::Session过期"))


class FakeApi:
    def __init__(self, running, leftover=False):
        self.running, self.leftover, self.calls = running, leftover, []

    def _post(self, path, body):
        self.calls.append(path)
        if path == "/browser/pids":
            return {"p1": 123} if self.running else {}
        return {"ws": "ws://running"}

    def _leftover_headless(self, pid):
        return self.leftover

    def open_headless(self, profile_id):
        self.calls.append("open_headless")
        return {"ws": "ws://headless"}

    def close(self, profile_id):
        self.calls.append("close")


@pytest.mark.parametrize("running,leftover,opened,closed", [
    (True, False, "/browser/open", False),
    (True, True, "/browser/open", True),
    (False, False, "open_headless", True),
])
def test_window_is_closed_only_when_opened_by_program(monkeypatch, running, leftover, opened, closed):
    scraped = []
    monkeypatch.setattr(item_sync, "_scrape", lambda endpoint, uid, close_browser, known: scraped.append(
        (endpoint, uid, close_browser)) or SyncResult([]))
    api = FakeApi(running, leftover)
    assert fetch_listed_items(api, "p1", "U1") == SyncResult([])
    assert opened in api.calls
    assert ("close" in api.calls) is closed
    assert scraped[0][1:] == ("U1", closed)


def test_headless_window_is_closed_even_when_scrape_fails(monkeypatch):
    def broken(*args, **kwargs):
        raise BitBrowserError("页面加载失败")

    monkeypatch.setattr(item_sync, "_scrape", broken)
    api = FakeApi(running=False)
    with pytest.raises(BitBrowserError):
        fetch_listed_items(api, "p1", "U1")
    assert api.calls[-1] == "close"


def fake_playwright(monkeypatch, uid, responses, details=None):
    """模拟浏览器：注册的响应监听在 goto 个人主页与每次滚动后收到下一个商品列表响应；
    打开商品详情页时收到 details 里该商品的详情响应（没有则不响应）。"""
    import playwright.sync_api

    page, context, browser, chromium = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    context.cookies.return_value = [{"name": "unb", "value": uid}]
    context.new_page.return_value = page
    browser.contexts = [context]
    chromium.connect_over_cdp.return_value = browser
    manager = MagicMock()
    manager.__enter__.return_value = SimpleNamespace(chromium=chromium)
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: manager)
    pending = list(responses)
    details = details or {}

    def deliver(url=None, **kwargs):
        handler = page.on.call_args[0][1]
        if isinstance(url, str) and "/item?id=" in url:
            item_id = url.split("=")[-1]
            if item_id in details:
                body = details[item_id]
                if isinstance(body, Exception):
                    raise body
                handler(SimpleNamespace(url=f"https://h5api.m.goofish.com/h5/{item_sync.DETAIL_API}/1.0/",
                                        json=lambda: body))
            return
        if pending:
            body = pending.pop(0)
            handler(SimpleNamespace(url=f"https://h5api.m.goofish.com/h5/{item_sync.LIST_API}/1.0/",
                                    json=lambda: body))

    page.goto.side_effect = deliver
    page.evaluate.side_effect = deliver
    return page, browser


def detail(desc="", ret="SUCCESS::调用成功"):
    return {"ret": [ret], "data": {"itemDO": {"desc": desc}}}


def test_scrape_scrolls_until_last_page_and_closes_only_its_tab(monkeypatch):
    page, browser = fake_playwright(monkeypatch, "U1", [
        payload(card("1"), next_page=True), payload(card("1"), card("2"))])
    # 两个商品都已读过描述且未变，不打开详情页。
    known = {"1": ("商品", "9.90", True), "2": ("商品", "9.90", True)}
    result = item_sync._scrape("ws://x", "U1", close_browser=False, known=known)
    items = result.items
    assert [i.item_id for i in items] == ["1", "2"] and result.descriptions == {}
    assert page.goto.call_count == 1
    assert page.goto.call_args[0][0] == item_sync.PERSONAL_URL
    page.evaluate.assert_called_once()
    page.close.assert_called_once()
    browser.new_browser_cdp_session.assert_not_called()


def test_scrape_refuses_window_logged_in_as_other_account(monkeypatch):
    page, _ = fake_playwright(monkeypatch, "OTHER", [payload(card("1"))])
    with pytest.raises(BitBrowserError, match="不一致"):
        item_sync._scrape("ws://x", "U1", close_browser=False)
    page.goto.assert_not_called()


def test_scrape_times_out_when_list_never_loads(monkeypatch):
    page, _ = fake_playwright(monkeypatch, "U1", [])
    monkeypatch.setattr(item_sync, "FIRST_WAIT", 0)
    with pytest.raises(BitBrowserError, match="未加载出商品列表"):
        item_sync._scrape("ws://x", "U1", close_browser=True)
    page.close.assert_called_once()


def test_sync_requires_bound_window(monkeypatch, tmp_path):
    monkeypatch.setattr(item_sync, "load_accounts", lambda root: [{"key": "A1", "expected_uid": "U1"}])
    with pytest.raises(ValueError, match="未绑定比特窗口"):
        sync_account_items(tmp_path, {}, "A1")
    with pytest.raises(ValueError, match="账号不存在"):
        sync_account_items(tmp_path, {}, "A9")


def test_sync_reads_accounts_from_data_dir_and_uses_bound_profile_id(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(item_sync, "fetch_listed_items",
                        lambda api, profile_id, uid, known: seen.update(api=api, profile_id=profile_id, uid=uid) or [])
    roots = []
    monkeypatch.setattr(item_sync, "load_accounts", lambda root: roots.append(root) or [
        {"key": "A1", "expected_uid": "U1", "bitbrowser_profile_id": "p1"}])
    sync_account_items(tmp_path, {}, "A1")
    assert roots == [tmp_path]
    assert (seen["profile_id"], seen["uid"]) == ("p1", "U1")
    assert isinstance(seen["api"], BitBrowserClient)


def test_parse_item_detail_reads_description():
    assert parse_item_detail(detail("  九成新  ")) == "九成新"
    assert parse_item_detail(detail("")) == ""
    assert len(parse_item_detail(detail("字" * 3000))) == item_sync.MAX_DESCRIPTION_CHARS
    with pytest.raises(BitBrowserError, match="FAIL_SYS_USER_VALIDATE"):
        parse_item_detail(detail(ret="FAIL_SYS_USER_VALIDATE::验证"))
    for bad in (None, {"ret": ["SUCCESS"], "data": {}}, {"ret": ["SUCCESS"], "data": []}):
        with pytest.raises(BitBrowserError, match="格式异常"):
            parse_item_detail(bad)


def test_needs_description_for_new_changed_or_unread_items():
    items = [ListedItem("1", "甲", "9.90"), ListedItem("2", "乙", "5.00"), ListedItem("3", "丙", "1.00"),
             ListedItem("4", "丁", "2.00"), ListedItem("5", "长" * 120, "3.00")]
    known = {"1": ("甲", "9.90", True), "2": ("乙", "4.00", True), "4": ("丁", "2.00", False),
             "5": ("长" * 100, "3.00", True)}
    # 标题按入库时的 100 字截断比较。
    assert needs_description(items, known) == ["2", "3", "4"]


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(item_sync, "DETAIL_WAIT", 0)
    monkeypatch.setattr(item_sync.random, "uniform", lambda a, b: 6.5)


def test_scrape_reads_descriptions_with_interval(monkeypatch, no_wait):
    page, _ = fake_playwright(monkeypatch, "U1", [payload(card("1"), card("2"), card("3"))],
                              details={"1": detail("一号描述"), "3": detail("")})
    result = item_sync._scrape("ws://x", "U1", close_browser=False, known={"2": ("商品", "9.90", True)})
    assert result.descriptions == {"1": "一号描述", "3": ""}
    assert (result.description_left, result.description_error) == (0, "")
    urls = [call.args[0] for call in page.goto.call_args_list]
    assert urls == [item_sync.PERSONAL_URL, item_sync.DETAIL_URL.format("1"), item_sync.DETAIL_URL.format("3")]
    # 每次打开详情页前都随机等待（毫秒）。
    assert [call.args[0] for call in page.wait_for_timeout.call_args_list].count(6500) == 2


def test_scrape_limits_descriptions_per_sync(monkeypatch, no_wait):
    monkeypatch.setattr(item_sync, "MAX_DESCRIPTIONS", 2)
    page, _ = fake_playwright(monkeypatch, "U1", [payload(card("1"), card("2"), card("3"))],
                              details={key: detail(key) for key in "123"})
    result = item_sync._scrape("ws://x", "U1", close_browser=False, known={})
    assert (result.descriptions, result.description_left) == ({"1": "1", "2": "2"}, 1)


@pytest.mark.parametrize(("details", "message"), [
    ({"1": detail("一"), "2": detail(ret="FAIL_SYS_USER_VALIDATE::验证")}, "FAIL_SYS_USER_VALIDATE"),
    ({"1": detail("一")}, "商品详情页未加载出商品信息"),
], ids=["risk", "timeout"])
def test_scrape_stops_descriptions_on_error_but_keeps_list(monkeypatch, no_wait, details, message):
    page, _ = fake_playwright(monkeypatch, "U1", [payload(card("1"), card("2"), card("3"))], details=details)
    result = item_sync._scrape("ws://x", "U1", close_browser=False, known={})
    assert [i.item_id for i in result.items] == ["1", "2", "3"]
    assert result.descriptions == {"1": "一"} and result.description_left == 2
    assert result.description_error.startswith("读取商品描述已停止") and message in result.description_error
    # 出错后不再打开第三个详情页。
    assert page.goto.call_count == 3


def test_scrape_stops_descriptions_when_detail_page_fails_to_open(monkeypatch, no_wait):
    from playwright.sync_api import Error

    page, _ = fake_playwright(monkeypatch, "U1", [payload(card("1"), card("2"))],
                              details={"1": Error("net::ERR_TIMED_OUT")})
    result = item_sync._scrape("ws://x", "U1", close_browser=False, known={})
    assert result.descriptions == {} and result.description_error == "读取商品描述已停止：打开商品详情页失败"
    page.close.assert_called_once()
