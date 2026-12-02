"""比特浏览器分组 Cookie 读取模块测试。"""

from __future__ import annotations

import re
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from goofish_bridge.bitbrowser_cookie import BitBrowserClient, BitBrowserError


def fresh_cookies(uid="U"):
    return [{"name": name, "value": value} for name, value in
            [("unb", uid), ("cookie2", "C"), ("_m_h5_tk", "T_9999999999999")]]


@pytest.fixture(autouse=True)
def user_windows_by_default(monkeypatch):
    # 测试中的进程号是虚构的；默认按本人打开的窗口处理，残留无头窗口的用例单独覆盖。
    monkeypatch.setattr(BitBrowserClient, "_leftover_headless", staticmethod(lambda pid: False))


def leftover_post(calls, extra=None):
    """运行中窗口进程号 123，关闭后不再运行；extra 处理其他接口。"""
    state = {"closed": False}

    def post(path, body):
        calls.append(path)
        if path == "/browser/cookies/get":
            return []
        if path == "/browser/pids":
            return {} if state["closed"] else {"p1": 123}
        if path == "/browser/close":
            state["closed"] = True
            return None
        return extra(path, body) if extra else None

    return post


def test_leftover_headless_window_is_read_then_closed(monkeypatch):
    # 账号进程被终止或比特排队打开时，临时无头窗口会残留；再次读取时按临时窗口读完即关闭。
    client = BitBrowserClient("http://bitbrowser")
    calls, seen = [], []
    monkeypatch.setattr(BitBrowserClient, "_leftover_headless", staticmethod(lambda pid: seen.append(pid) or True))
    monkeypatch.setattr(client, "_post", leftover_post(calls))
    monkeypatch.setattr(client, "_read_running_context_cookies", lambda _: fresh_cookies())
    assert client.cookies("p1", "U") == client._parse_cookies(fresh_cookies())
    assert seen == [123]
    assert calls[-2:] == ["/browser/close", "/browser/pids"]


def test_leftover_headless_window_on_login_dialog_quick_enters_and_closes(monkeypatch):
    from goofish_bridge.bitbrowser_cookie import StaleCookieError

    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def stale(profile_id):
        raise StaleCookieError("原窗口尚未取得有效 Cookie")

    renew = MagicMock(return_value=fresh_cookies())
    monkeypatch.setattr(BitBrowserClient, "_leftover_headless", staticmethod(lambda pid: True))
    monkeypatch.setattr(client, "_post", leftover_post(calls, lambda path, body: {"ws": "ws://localhost/left"}))
    monkeypatch.setattr(client, "_read_running_context_cookies", stale)
    monkeypatch.setattr(client, "_renew_context", renew)
    assert client.cookies("p1", "U") == fresh_cookies()
    renew.assert_called_once_with({"ws": "ws://localhost/left"}, "U", close_browser=True)
    assert calls[-2:] == ["/browser/close", "/browser/pids"]


def test_leftover_headless_window_is_closed_even_when_reading_fails(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def broken(profile_id):
        raise BitBrowserError("读取绑定窗口实时 Cookie 失败")

    monkeypatch.setattr(BitBrowserClient, "_leftover_headless", staticmethod(lambda pid: True))
    monkeypatch.setattr(client, "_post", leftover_post(calls))
    monkeypatch.setattr(client, "_read_running_context_cookies", broken)
    with pytest.raises(BitBrowserError, match="实时 Cookie"):
        client.cookies("p1", "U")
    assert calls[-2:] == ["/browser/close", "/browser/pids"]


def test_auth_refresh_closes_leftover_headless_window(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    calls = []
    renew = MagicMock(return_value=fresh_cookies())
    monkeypatch.setattr(BitBrowserClient, "_leftover_headless", staticmethod(lambda pid: True))
    monkeypatch.setattr(client, "_post", leftover_post(calls, lambda path, body: {"ws": "ws://localhost/left"}))
    monkeypatch.setattr(client, "_renew_context", renew)
    assert client.refresh_cookies("p1", "U") == fresh_cookies()
    # 残留窗口已在运行，直接接管读取，不再另开无头窗口。
    assert [path for path in calls if path == "/browser/open"] == ["/browser/open"]
    renew.assert_called_once_with({"ws": "ws://localhost/left"}, "U", close_browser=True)
    assert calls[-2:] == ["/browser/close", "/browser/pids"]


@pytest.mark.parametrize(("command_line", "expected"), [
    ('"D:\bitbrowser\BitBrowser.exe" --user-data-dir="D:\cache\p1" --headless --remote-debugging-port=1', True),
    ('"D:\bitbrowser\BitBrowser.exe" --user-data-dir="D:\cache\p1" --remote-debugging-port=1', False),
    ("", False),  # 读不到启动参数时按本人窗口处理，不关闭
])
def test_leftover_headless_is_judged_by_process_command_line(monkeypatch, command_line, expected):
    from goofish_bridge import bitbrowser_cookie

    monkeypatch.undo()
    monkeypatch.setattr(bitbrowser_cookie, "process_command_line", lambda pid: command_line)
    assert BitBrowserClient._leftover_headless(123) is expected
    assert BitBrowserClient._leftover_headless("123") is False


@pytest.mark.parametrize("live", [None, [], {"cookies": []}, {"list": []}, "[]",
                                [{"name": "unb", "value": "U"}],
                                fresh_cookies() + [{"name": "_m_h5_tk", "value": "old_1"}],
                                [{"name": name, "value": value} for name, value in
                                 [("unb", "U"), ("cookie2", "C"), ("_m_h5_tk", "old_1")]]])
def test_unusable_live_cookie_reads_original_running_window(monkeypatch, live):
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def post(path, body):
        calls.append(path)
        if path == "/browser/cookies/get":
            return live
        assert path == "/browser/pids"
        return {"p1": 123}

    reader = MagicMock(return_value=fresh_cookies())
    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(client, "_read_running_context_cookies", reader)
    assert client.cookies("p1") == client._parse_cookies(fresh_cookies())
    reader.assert_called_once_with("p1")
    assert "/browser/detail" not in calls


def test_failed_live_api_reads_running_window(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")

    def post(path, body):
        if path == "/browser/cookies/get":
            raise BitBrowserError("实时接口读取失败")
        assert path == "/browser/pids"
        return {"p1": 123}

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(client, "_read_running_context_cookies", lambda _: fresh_cookies())
    assert client.cookies("p1") == client._parse_cookies(fresh_cookies())


@pytest.mark.parametrize("ready", [True, False])
def test_running_context_waits_without_touching_user_pages(monkeypatch, ready):
    import playwright.sync_api

    client = BitBrowserClient("http://bitbrowser")
    calls, sleeps = [], []
    context, browser, chromium = MagicMock(), MagicMock(), MagicMock()
    context.cookies.side_effect = [[], fresh_cookies()] if ready else [[]] * 5
    browser.contexts = [context]
    chromium.connect_over_cdp.return_value = browser
    manager = MagicMock()
    manager.__enter__.return_value = SimpleNamespace(chromium=chromium)
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: manager)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    def post(path, body):
        calls.append((path, body))
        return {"p1": 123} if path == "/browser/pids" else {"ws": "ws://localhost/test"}

    monkeypatch.setattr(client, "_post", post)
    if ready:
        assert client._read_running_context_cookies("p1") == client._parse_cookies(fresh_cookies())
        assert sleeps == [1]
    else:
        with pytest.raises(BitBrowserError, match="不能据此判断.*退出登录"):
            client._read_running_context_cookies("p1")
        assert sleeps == [1] * 4
    context.new_page.assert_not_called()
    browser.close.assert_not_called()
    context.close.assert_not_called()
    assert [path for path, _ in calls] == ["/browser/pids", "/browser/open"]
    assert calls[-1][1] == {"id": "p1", "queue": True, "ignoreDefaultUrls": True}


def test_conflicting_live_cookies_use_browser_context(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    fresh = fresh_cookies() + [{"name": "_m_h5_tk_enc", "value": "new-enc"}]
    mixed = fresh + [{"name": "_m_h5_tk", "value": "old_1"},
                     {"name": "_m_h5_tk_enc", "value": "old-enc"}]
    monkeypatch.setattr(client, "_post", lambda path, body:
                        {"p1": 123} if path == "/browser/pids" else mixed)
    monkeypatch.setattr(client, "_read_running_context_cookies", lambda profile: fresh, raising=False)
    assert client.cookies("p1") == client._parse_cookies(fresh)


def test_context_cookie_conflict_is_rejected(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    mixed = [{"name": "_m_h5_tk", "value": "new_9999999999999"},
             {"name": "_m_h5_tk", "value": "old_1"}]
    monkeypatch.setattr(client, "_post", lambda path, body:
                        {"p1": 123} if path == "/browser/pids" else mixed)
    monkeypatch.setattr(client, "_read_running_context_cookies", lambda profile: mixed, raising=False)
    with pytest.raises(BitBrowserError, match="冲突"):
        client.cookies("p1")


def test_first_party_partition_replaces_stale_unpartitioned_pair():
    records = [
        {"name": "_m_h5_tk", "value": "new", "partitionKey": "https://goofish.com"},
        {"name": "_m_h5_tk_enc", "value": "new-enc", "partitionKey": "https://goofish.com"},
        {"name": "_m_h5_tk", "value": "old"},
        {"name": "_m_h5_tk_enc", "value": "old-enc"},
        {"name": "cookie2", "value": "shared"},
        {"name": "cookie2", "value": "other", "partitionKey": "https://example.com"},
    ]
    selected = BitBrowserClient._first_party_cookies(records)
    assert {r["name"]: r["value"] for r in selected} == {
        "_m_h5_tk": "new", "_m_h5_tk_enc": "new-enc", "cookie2": "shared"}
    assert BitBrowserClient._first_party_cookies(list(reversed(records))) == list(reversed(selected))


def test_profiles_filters_group_and_goofish(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")

    def fake_post(path, body):
        if path == "/group/list":
            return {"list": [{"id": "g1", "groupName": "闲鱼"}]}
        assert path == "/browser/list"
        assert body["groupId"] == "g1"
        return {"list": [
            {"id": "p1", "name": "A1", "platform": "https://www.goofish.com/"},
            {"id": "p2", "name": "其他", "platform": "https://example.com/"},
        ]}

    monkeypatch.setattr(client, "_post", fake_post)
    assert client.profiles("闲鱼")[0].profile_id == "p1"


def test_profiles_reads_all_pages_and_windows_without_platform(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")

    def post(path, body):
        if path == "/group/list":
            return {"list": [{"id": "g", "groupName": "闲鱼"}]}
        if body["page"] == 0:
            return {"list": [{"id": f"p{i}", "name": str(i)} for i in range(100)]}
        return {"list": [{"id": "last", "name": "末页"}]}

    monkeypatch.setattr(client, "_post", post)
    assert len(client.profiles("闲鱼")) == 101


def all_windows_post(path, body):
    if path == "/group/list":
        return {"list": [{"id": "g1", "groupName": "闲鱼"}, {"id": "g2", "groupName": "其他"}]}
    assert path == "/browser/list" and "groupId" not in body
    return {"list": [{"id": "p1", "name": "A1", "groupId": "g1", "seq": 3},
                     {"id": "p2", "name": "B", "groupId": "g2", "platform": "https://example.com/"},
                     {"id": "p3", "name": "无分组"}]}


def test_all_profiles_lists_every_group_without_reading_cookies(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    monkeypatch.setattr(client, "_post", all_windows_post)
    assert [(p.profile_id, p.group_name, p.seq) for p in client.all_profiles()] == [
        ("p1", "闲鱼", 3), ("p2", "其他", None), ("p3", "", None)]


def test_bound_window_is_found_by_id_with_detail_only(monkeypatch):
    # 已绑定窗口 ID 时只查一次详情，不拉分组和窗口列表；窗口可不在指定分组。
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def post(path, body):
        calls.append(path)
        if body["id"] == "gone":
            raise BitBrowserError("比特浏览器 API 返回失败：/browser/detail：服务调用成功，但没有找到相应数据！")
        return {"id": body["id"], "name": "B", "groupId": "g2", "seq": 7}

    monkeypatch.setattr(client, "_post", post)
    profile = client.profile_for_account("闲鱼", "B", "p2")
    assert (profile.profile_id, profile.name, profile.seq) == ("p2", "B", 7)
    assert calls == ["/browser/detail"]
    with pytest.raises(BitBrowserError, match="账号 B 绑定的比特窗口不存在"):
        client.profile_for_account("闲鱼", "B", "gone")


def test_bound_window_lookup_keeps_timeout_reason(monkeypatch):
    # 超时不能误报为窗口已删除。
    client = BitBrowserClient("http://bitbrowser")

    def post(path, body):
        raise BitBrowserError("比特浏览器 API 响应超时（45 秒）：/browser/detail") from requests.ReadTimeout()

    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(BitBrowserError, match="响应超时"):
        client.profile_for_account("闲鱼", "B", "p2")


@pytest.mark.parametrize("detail", [None, "x", {"id": "other"}])
def test_bound_window_invalid_detail_is_rejected(monkeypatch, detail):
    client = BitBrowserClient("http://bitbrowser")
    monkeypatch.setattr(client, "_post", lambda path, body: detail)
    with pytest.raises(BitBrowserError, match="比特窗口详情"):
        client.profile_for_account("闲鱼", "B", "p2")


def test_cookies_for_account_reads_detail_cookie_json(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")

    monkeypatch.setattr(client, "profiles", lambda _: [
        type("Profile", (), {"profile_id": "p1", "name": "A1"})(),
    ])
    monkeypatch.setattr(client, "_post", lambda path, body: {
        "cookie": '[{"name":"unb","value":"U"},{"name":"_m_h5_tk","value":"T"},'
                  '{"name":"cookie2","value":"C"}]'.replace('"T"', '"T_9999999999999"'),
    } if path == "/browser/detail" else None)
    records = client.cookies_for_account("闲鱼", "A1", "U")
    assert {item["name"] for item in records} == {"unb", "_m_h5_tk", "cookie2"}


def test_cookie_uid_mismatch_is_rejected(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    monkeypatch.setattr(client, "profiles", lambda _: [
        type("Profile", (), {"profile_id": "p1", "name": "A1"})(),
    ])
    monkeypatch.setattr(client, "_post", lambda path, body: {
        "cookie": '[{"name":"unb","value":"OTHER"},{"name":"_m_h5_tk","value":"T"},'
                  '{"name":"cookie2","value":"C"}]'.replace('"T"', '"T_9999999999999"'),
    } if path == "/browser/detail" else None)
    with pytest.raises(BitBrowserError, match="UID"):
        client.cookies_for_account("闲鱼", "A1", "EXPECTED")


def test_headless_open_ignores_default_urls(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    calls = []
    monkeypatch.setattr(client, "_post", lambda path, body: calls.append((path, body)))
    client.open_headless("profile-1")
    assert calls == [("/browser/open", {
        "id": "profile-1", "args": ["--headless"], "queue": True,
        "ignoreDefaultUrls": True,
    })]


def test_live_cookies_take_priority_without_opening_or_closing_window(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def fake_post(path, body):
        calls.append(path)
        if path == "/browser/cookies/get":
            assert body == {"browserId": "profile-1"}
            return fresh_cookies("LIVE")
        return {"cookie": '[{"name":"unb","value":"STALE"}]'}

    monkeypatch.setattr(client, "_post", fake_post)
    assert client.cookies("profile-1")[0]["value"] == "LIVE"
    assert calls == ["/browser/cookies/get"]
    # 未打开窗口续登，此前读到的详情仍可复用。
    assert client.read_cookies("profile-1")[1] is False


def test_headless_renewal_is_reported_so_detail_is_read_again(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    monkeypatch.setattr(client, "_post", lambda path, body: {"cookie": ""} if path == "/browser/detail" else None)
    monkeypatch.setattr(client, "_renew_context", lambda opened, uid, close_browser: fresh_cookies())
    records, renewed = client.read_cookies("profile-1")
    assert records == fresh_cookies() and renewed is True


def test_realtime_cookie_fetch_closes_temporary_window(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def fake_post(path, body):
        calls.append((path, body))
        if path == "/browser/detail":
            return {"cookie": ""}
        if path == "/browser/cookies/get":
            return [{"name": "unb", "value": "U"}] if any(
                call[0] == "/browser/open" for call in calls
            ) else []
        return None

    monkeypatch.setattr(client, "_post", fake_post)
    monkeypatch.setattr(client, "_renew_context", lambda opened, uid, close_browser: [{"name": "unb", "value": "U"}])
    assert client.cookies("profile-1")[0]["value"] == "U"
    assert [path for path, _ in calls] == [
        "/browser/cookies/get", "/browser/pids",
        "/browser/detail", "/browser/open", "/browser/close", "/browser/pids",
    ]


def test_empty_live_cookies_never_close_existing_window(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def fake_post(path, body):
        calls.append(path)
        return {"profile-1": 123} if path == "/browser/pids" else []

    monkeypatch.setattr(client, "_post", fake_post)
    with pytest.raises(BitBrowserError, match="未返回调试地址"):
        client.cookies("profile-1")
    assert calls == ["/browser/cookies/get", "/browser/pids", "/browser/pids", "/browser/open"]


@pytest.mark.parametrize("source", ["live", "snapshot", "headless"])
def test_all_sources_select_first_party_partition_before_freshness(monkeypatch, source):
    client = BitBrowserClient("http://bitbrowser")
    fresh = [{**r, "partitionKey": "https://goofish.com"} for r in fresh_cookies()]
    mixed = fresh + [{"name": "_m_h5_tk", "value": "old_1"},
                     {"name": "unb", "value": "OTHER", "partitionKey": "https://example.com"}]
    calls = []

    def post(path, body):
        calls.append(path)
        if path == "/browser/cookies/get":
            return mixed if source == "live" else {"cookies": []}
        if path == "/browser/detail":
            return {"cookie": mixed if source == "snapshot" else []}
        if path == "/browser/open":
            assert source == "headless"
            return {"ws": "ws://localhost/test"}
        return {}

    monkeypatch.setattr(client, "_post", post)
    if source == "headless":
        import playwright.sync_api

        context, chromium, manager = MagicMock(), MagicMock(), MagicMock()
        context.cookies.return_value = mixed
        chromium.connect_over_cdp.return_value.contexts = [context]
        manager.__enter__.return_value = SimpleNamespace(chromium=chromium)
        monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: manager)
    records = client.cookies("p1")
    assert {r["name"]: r["value"] for r in records} == {
        r["name"]: r["value"] for r in fresh_cookies()}
    assert all(r["partitionKey"] == "https://goofish.com" for r in records)
    if source != "headless":
        assert "/browser/open" not in calls
        assert "/browser/close" not in calls


@pytest.mark.parametrize("failure", [None, "open", "load"])
def test_disconnected_live_api_temporarily_opens_closed_original_window(monkeypatch, failure):
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def post(path, body):
        calls.append((path, body))
        if path == "/browser/cookies/get":
            raise BitBrowserError("窗口未连接，无法读取实时 Cookie")
        if path == "/browser/open":
            assert body["id"] == "p1" and body["args"] == ["--headless"]
            if failure == "open":
                raise BitBrowserError("临时打开失败")
            return {"ws": "ws://localhost/original"}
        assert path in {"/browser/pids", "/browser/close"}
        return {}

    def load(opened, uid, close_browser):
        assert close_browser is True
        if failure == "load":
            raise BitBrowserError("读取 Cookie 失败")
        return fresh_cookies()

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(client, "_renew_context", load)
    if failure:
        with pytest.raises(BitBrowserError, match="失败"):
            client.cookies("p1")
    else:
        assert client.cookies("p1") == fresh_cookies()
    assert [path for path, _ in calls][-2:] == ["/browser/close", "/browser/pids"]
    assert all(path != "/browser/detail" for path, _ in calls)


@pytest.mark.parametrize("pids", [None, [], "unknown"])
def test_disconnected_api_with_unknown_window_state_never_opens_or_closes(monkeypatch, pids):
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def post(path, body):
        calls.append(path)
        if path == "/browser/cookies/get":
            raise BitBrowserError("窗口未连接")
        assert path == "/browser/pids"
        return pids

    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(BitBrowserError):
        client.cookies("p1")
    assert calls == ["/browser/cookies/get", "/browser/pids"]


def test_window_stops_during_read_does_not_reopen(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def post(path, body):
        calls.append(path)
        if path == "/browser/cookies/get":
            return []
        assert path == "/browser/pids"
        return {"p1": 123} if len(calls) == 2 else {}

    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(BitBrowserError, match="已停止"):
        client.cookies("p1")


def test_fallback_still_rejects_uid_mismatch(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    monkeypatch.setattr(client, "profiles", lambda _: [SimpleNamespace(name="A1", profile_id="p1")])
    monkeypatch.setattr(client, "_post", lambda path, body:
                        {"p1": 123} if path == "/browser/pids" else [])
    monkeypatch.setattr(client, "_read_running_context_cookies", lambda _: fresh_cookies("OTHER"))
    with pytest.raises(BitBrowserError, match="UID"):
        client.cookies_for_account("闲鱼", "A1", "EXPECTED")


@pytest.mark.parametrize("path,statuses,expected_calls", [
    ("/group/list", [429, 200], 2),
    ("/browser/detail", [429] * 5, 5),
    ("/browser/open", [429], 1),
    ("/group/list", [403], 1),
])
def test_read_api_rate_limit_is_bounded_and_writes_are_not_retried(monkeypatch, path, statuses, expected_calls):
    calls, sleeps = [], []

    def fake_post(*args, **kwargs):
        calls.append(args)
        response = requests.Response()
        response.status_code = statuses[len(calls) - 1]
        response._content = b'{"success":true,"data":{"list":[]}}'
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.Session, "post", fake_post)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    client = BitBrowserClient("http://bitbrowser")
    if statuses[-1] == 200:
        assert client._post(path, {}) == {"list": []}
    else:
        with pytest.raises(BitBrowserError):
            client._post(path, {})
    assert len(calls) == expected_calls
    assert sleeps == [2 ** index for index in range(expected_calls - 1)]


def ok_response():
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"success":true,"data":{"list":[]}}'
    response._content_consumed = True
    return response


@pytest.mark.parametrize("path,retries,failures,expected_calls,succeeds", [
    ("/browser/list", 1, 1, 2, True),     # 超时一次，等待后重试成功
    ("/browser/detail", 1, 2, 2, False),  # 重试后仍超时，按超时报错
    ("/browser/list", 0, 1, 1, False),    # 默认不重试，界面列表另有自己的重试
    ("/browser/open", 1, 1, 1, False),    # 打开窗口等写操作不重试
])
def test_read_api_timeout_retry_is_bounded(monkeypatch, path, retries, failures, expected_calls, succeeds):
    calls, sleeps = [], []

    def fake_post(*args, **kwargs):
        calls.append(kwargs["timeout"])
        if len(calls) <= failures:
            raise requests.ReadTimeout()
        return ok_response()

    monkeypatch.setattr(requests.Session, "post", fake_post)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    client = BitBrowserClient("http://bitbrowser", timeout=45, timeout_retries=retries)
    if succeeds:
        assert client._post(path, {}) == {"list": []}
    else:
        with pytest.raises(BitBrowserError, match=re.escape("响应超时（45 秒）")):
            client._post(path, {})
    assert calls == [45] * expected_calls
    assert sleeps == [5] * (expected_calls - 1)


def busy_response():
    """比特客户端内部等待超时：HTTP 200 但 success 为假。"""
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"success":false,"msg":"timeout of 30000ms exceeded"}'
    response._content_consumed = True
    return response


@pytest.mark.parametrize("path,retries,busy,expected_calls,succeeds", [
    ("/browser/detail", 1, 1, 2, True),   # 比特内部超时一次，等待后重试成功
    ("/browser/detail", 1, 2, 2, False),  # 重试后仍超时，保留比特原因报错
    ("/browser/detail", 0, 1, 1, False),  # 默认不重试
    ("/browser/open", 1, 1, 1, False),    # 打开窗口等写操作不重试
])
def test_bitbrowser_internal_timeout_is_retried_like_http_timeout(monkeypatch, path, retries, busy,
                                                                  expected_calls, succeeds):
    calls, sleeps = [], []

    def fake_post(*args, **kwargs):
        calls.append(args)
        return busy_response() if len(calls) <= busy else ok_response()

    monkeypatch.setattr(requests.Session, "post", fake_post)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    client = BitBrowserClient("http://bitbrowser", timeout=45, timeout_retries=retries)
    if succeeds:
        assert client._post(path, {}) == {"list": []}
    else:
        with pytest.raises(BitBrowserError, match="timeout of 30000ms exceeded"):
            client._post(path, {})
    assert len(calls) == expected_calls
    assert sleeps == [5] * (expected_calls - 1)


def test_other_bitbrowser_failures_are_not_retried(monkeypatch):
    calls = []

    def fake_post(*args, **kwargs):
        calls.append(args)
        response = ok_response()
        response._content = '{"success":false,"msg":"没有找到相应数据"}'.encode()
        return response

    monkeypatch.setattr(requests.Session, "post", fake_post)
    client = BitBrowserClient("http://bitbrowser", timeout=45, timeout_retries=1)
    with pytest.raises(BitBrowserError, match="没有找到"):
        client._post("/browser/detail", {})
    assert len(calls) == 1


def test_local_api_ignores_system_proxy(monkeypatch):
    seen = []

    def fake_post(self, *args, **kwargs):
        seen.append(self.trust_env)
        return ok_response()

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setattr(requests.Session, "post", fake_post)
    BitBrowserClient("http://bitbrowser")._post("/group/list", {})
    assert seen == [False]


@pytest.mark.parametrize("token", ["T_1", "T", "", "T_1000000"])
def test_expired_or_invalid_snapshot_uses_headless_and_closes(monkeypatch, token):
    client = BitBrowserClient("http://bitbrowser")
    calls = []
    snapshot = [{"name": name, "value": value} for name, value in
                [("unb", "U"), ("cookie2", "C"), ("_m_h5_tk", token)]]

    def fake_post(path, body):
        calls.append(path)
        return {"cookie": snapshot} if path == "/browser/detail" else None

    monkeypatch.setattr(client, "_post", fake_post)
    monkeypatch.setattr(client, "_renew_context", lambda opened, uid, close_browser: [{"name": "unb", "value": "NEW"}])
    assert client.cookies("p1")[0]["value"] == "NEW"
    assert calls[-3:] == ["/browser/open", "/browser/close", "/browser/pids"]


@pytest.mark.parametrize("failure", ["open", "load"])
def test_headless_failure_still_closes_window(monkeypatch, failure):
    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def fake_post(path, body):
        calls.append(path)
        if path == "/browser/open" and failure == "open":
            raise BitBrowserError("打开失败")
        return None

    def fail_load(opened, uid, close_browser):
        raise BitBrowserError("加载失败")

    monkeypatch.setattr(client, "_post", fake_post)
    monkeypatch.setattr(client, "_renew_context", fail_load)
    with pytest.raises(BitBrowserError, match="失败"):
        client.cookies("p1")
    assert calls[-2:] == ["/browser/close", "/browser/pids"]


@pytest.mark.parametrize("ready", [True, False])
def test_closed_window_quick_enters_headless_waits_for_token_and_closes(monkeypatch, ready):
    import playwright.sync_api

    client = BitBrowserClient("http://bitbrowser")
    calls = []
    page, context, browser, manager = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    context.new_page.return_value = page
    # 初始无凭据；续登后令牌稍后下发，或一直未就绪。
    context.cookies.side_effect = [[], [], fresh_cookies()] if ready else [[]] * 17
    browser.contexts = [context]
    manager.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: manager)
    quick = page.query_selector.return_value.content_frame.return_value.get_by_text.return_value
    quick.count.return_value = 1
    quick.first.is_visible.return_value = True

    def fake_post(path, body):
        calls.append(path)
        return {"ws": "ws://localhost/test"} if path == "/browser/open" else None

    monkeypatch.setattr(client, "_post", fake_post)
    if ready:
        assert client.cookies("p1", "U")[0]["value"] == "U"
    else:
        with pytest.raises(BitBrowserError, match="快速进入"):
            client.cookies("p1", "U")
        assert page.wait_for_timeout.call_args_list.count(((1000,),)) == 15
    quick.first.click.assert_called_once()
    page.goto.assert_called_once_with("https://www.goofish.com/bought", wait_until="domcontentloaded", timeout=30000)
    browser.new_browser_cdp_session.return_value.send.assert_called_once_with("Browser.close")
    assert calls[-2:] == ["/browser/close", "/browser/pids"]


@pytest.mark.parametrize("expected", ["U", ""])
def test_running_window_on_login_dialog_quick_enters_in_new_tab(monkeypatch, expected):
    from goofish_bridge.bitbrowser_cookie import StaleCookieError

    client = BitBrowserClient("http://bitbrowser")
    calls = []

    def post(path, body):
        calls.append((path, body))
        if path == "/browser/cookies/get":
            return []
        if path == "/browser/pids":
            return {"p1": 123}
        assert path == "/browser/open" and "args" not in body
        return {"ws": "ws://localhost/user-window"}

    def stale(profile_id):
        raise StaleCookieError("原窗口尚未取得有效 Cookie")

    renew = MagicMock(return_value=fresh_cookies())
    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(client, "_read_running_context_cookies", stale)
    monkeypatch.setattr(client, "_renew_context", renew)
    assert client.cookies("p1", expected) == fresh_cookies()
    # 用户自己打开的窗口不关闭：只在原窗口新开临时页，结束后不调用关闭接口。
    renew.assert_called_once_with({"ws": "ws://localhost/user-window"}, expected, close_browser=False)
    assert "/browser/close" not in [path for path, _ in calls]


def test_quick_enter_unavailable_is_reported_as_bitbrowser_error(monkeypatch):
    from goofish_cli.core.errors import AuthRequiredError

    client = BitBrowserClient("http://bitbrowser")

    def need_user(opened, uid, close_browser):
        raise AuthRequiredError("原绑定窗口需要本人登录或完成验证")

    monkeypatch.setattr(client, "_renew_context", need_user)
    with pytest.raises(BitBrowserError, match="需要本人登录.*快速进入"):
        client._quick_enter({"ws": "ws://x"}, "U", close_browser=True)


def test_unbound_window_renewal_accepts_single_uid_and_rejects_mixed(monkeypatch):
    import playwright.sync_api

    client = BitBrowserClient("http://bitbrowser")
    page, context, browser, manager = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    context.new_page.return_value = page
    page.query_selector.return_value = None
    browser.contexts = [context]
    manager.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: manager)
    context.cookies.return_value = fresh_cookies("NEW")
    assert client._renew_context({"ws": "ws://x"}, "")[0]["value"] == "NEW"
    context.cookies.return_value = fresh_cookies("NEW") + [{"name": "unb", "value": "OTHER"}]
    with pytest.raises(ValueError, match="UID"):
        client._renew_context({"ws": "ws://x"}, "")


def test_close_failure_is_reported(monkeypatch):
    client = BitBrowserClient("http://bitbrowser")
    monkeypatch.setattr(client, "_post", lambda path, body: {"p1": 123})
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(BitBrowserError, match="未确认关闭"):
        client.close("p1")


@pytest.mark.parametrize("seconds,expected", [(0, False), (60, False), (61, True)])
def test_snapshot_expiry_boundary(monkeypatch, seconds, expected):
    monkeypatch.setattr(time, "time", lambda: 1000)
    records = [{"name": name, "value": value} for name, value in
               [("unb", "U"), ("cookie2", "C"), ("_m_h5_tk", f"T_{(1000 + seconds) * 1000}")]]
    assert BitBrowserClient._fresh(records) is expected


@pytest.mark.parametrize("running", [True, False])
def test_auth_refresh_renews_original_context_even_when_snapshot_is_fresh(monkeypatch, running):
    client = BitBrowserClient("http://bitbrowser")
    calls = []
    opened = {"ws": "ws://localhost/original"}

    def post(path, body):
        calls.append((path, body))
        if path == "/browser/pids":
            return {"p1": 123} if running and len(calls) == 1 else {}
        assert path in {"/browser/open", "/browser/close"}
        return opened

    renew = MagicMock(return_value=fresh_cookies())
    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(client, "_renew_context", renew, raising=False)
    assert client.refresh_cookies("p1", "U") == fresh_cookies()
    renew.assert_called_once_with(opened, "U", close_browser=not running)
    assert all(path != "/browser/cookies/get" for path, _ in calls)
    assert ("/browser/close" in [path for path, _ in calls]) is not running


@pytest.mark.parametrize("owned", [False, True])
def test_auth_refresh_uses_remembered_login_and_preserves_user_window(monkeypatch, owned):
    import playwright.sync_api

    client = BitBrowserClient("http://bitbrowser")
    page, context, browser, manager = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    context.cookies.return_value = fresh_cookies()
    context.new_page.return_value = page
    browser.contexts = [context]
    manager.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: manager)
    quick = page.query_selector.return_value.content_frame.return_value.get_by_text.return_value
    quick.count.return_value = 1
    quick.first.is_visible.return_value = True
    records = client._renew_context({"ws": "ws://localhost/original"}, "U", close_browser=owned)
    assert records == client._parse_cookies(fresh_cookies())
    page.goto.assert_called_once_with("https://www.goofish.com/bought",
                                      wait_until="domcontentloaded", timeout=30000)
    quick.first.click.assert_called_once()
    page.close.assert_called_once()
    assert browser.new_browser_cdp_session.return_value.send.called is owned
    context.close.assert_not_called()
    browser.close.assert_not_called()


def test_auth_refresh_rejects_switched_identity_before_navigation(monkeypatch):
    import playwright.sync_api

    client = BitBrowserClient("http://bitbrowser")
    context, browser, manager = MagicMock(), MagicMock(), MagicMock()
    context.cookies.return_value = fresh_cookies("OTHER")
    browser.contexts = [context]
    manager.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: manager)
    with pytest.raises(ValueError, match="UID"):
        client._renew_context({"ws": "ws://localhost/original"}, "U")
    context.new_page.assert_not_called()


def test_auth_refresh_without_remembered_login_requires_user_validation(monkeypatch):
    import playwright.sync_api

    from goofish_cli.core.errors import AuthRequiredError

    client = BitBrowserClient("http://bitbrowser")
    page, context, browser, manager = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    context.cookies.return_value = fresh_cookies()
    context.new_page.return_value = page
    browser.contexts = [context]
    manager.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: manager)
    quick = page.query_selector.return_value.content_frame.return_value.get_by_text.return_value
    quick.count.return_value = 0
    with pytest.raises(AuthRequiredError):
        client._renew_context({"ws": "ws://localhost/original"}, "U")
    page.close.assert_called_once()
    quick.first.click.assert_not_called()


@pytest.mark.parametrize(("failure", "expected"), [
    (requests.ConnectTimeout(), "响应超时（10 秒）"),
    (requests.ReadTimeout(), "响应超时（10 秒）"),
    (requests.ConnectionError(), "连接失败"),
    (429, "请求过于频繁（429）"),
    (500, "返回 HTTP 500"),
    (b"<html>not json</html>", "返回内容格式异常"),
    (requests.TooManyRedirects(), "不可用：/group/list（TooManyRedirects）"),
])
def test_unavailable_reason_names_failure_type(monkeypatch, failure, expected):
    def fake_post(*args, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        response = requests.Response()
        response.status_code = failure if isinstance(failure, int) else 200
        response._content = failure if isinstance(failure, bytes) else b"{}"
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.Session, "post", fake_post)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(BitBrowserError, match=re.escape(expected)):
        BitBrowserClient("http://bitbrowser")._post("/group/list", {})


@pytest.mark.parametrize("payload", [None, [], "busy"])
def test_non_object_response_is_bitbrowser_error(monkeypatch, payload):
    """比特接口返回 null、列表等非对象时按比特错误处理，不能抛 AttributeError 中断整轮账号同步。"""
    response = SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: payload)
    client = BitBrowserClient("http://127.0.0.1:54345")
    monkeypatch.setattr(client, "_send", lambda *args: response)
    with pytest.raises(BitBrowserError):
        client._post("/browser/detail", {"id": "x"})
