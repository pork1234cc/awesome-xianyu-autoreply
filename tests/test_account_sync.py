"""窗口发现与本地身份去重回归，不访问真实浏览器。"""

from unittest.mock import Mock

import pytest

from goofish_bridge.bitbrowser_cookie import (
    BitBrowserClient,
    BitBrowserError,
    BitBrowserProfile,
    ProfileNotFoundError,
)
from goofish_bridge.config import AccountPaths, Config
from goofish_bridge.monitor_selection import load_selection, save_selection
from goofish_cli.core.session import _load_cookies
from tests.test_bridge_config import make_instance


@pytest.fixture(autouse=True)
def no_start_interval(monkeypatch):
    # 窗口错开开始的等待单独测试，其余用例不等待。
    monkeypatch.setattr("goofish_bridge.account_sync.SYNC_START_INTERVAL", (0, 0))


def windows(api, profiles):
    """按 ID 查询窗口的替身；不在列表中的 ID 视为已删除。"""
    by_id = {p.profile_id: p for p in profiles}

    def profile(profile_id):
        if profile_id not in by_id:
            raise ProfileNotFoundError(f"比特窗口 {profile_id} 不存在")
        return by_id[profile_id]

    api.profile.side_effect = profile


def setup_sync(tmp_path):
    path = make_instance(tmp_path, [])
    api = Mock(spec=BitBrowserClient)
    windows(api, [BitBrowserProfile(f"p{i}", f"窗口{i}", "") for i in range(5)])
    save_selection(tmp_path, [f"p{i}" for i in range(5)])
    api.cookies.side_effect = lambda pid, expected="": [
        {"name": name, "value": value} for name, value in
        [("unb", pid), ("cookie2", "C"), ("_m_h5_tk", "T")]]
    # 同步实际调用带详情/续登标记的版本，委托给上面可逐例替换的 profile 与 cookies。
    api.profile_detail.side_effect = lambda pid: (api.profile(pid), {"id": pid})
    api.read_cookies.side_effect = lambda pid, expected="": (api.cookies(pid, expected), False)
    return path, api


def test_five_windows_create_five_accounts_and_repeat_is_idempotent(tmp_path):
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    config = sync_accounts(Config.load(path), api)
    assert len(config.raw["accounts"]) == 5
    original = _load_cookies(AccountPaths(tmp_path, "A1").file("cookies.json"))
    config = sync_accounts(Config.load(path), api)
    assert len(config.raw["accounts"]) == 5
    assert len(Config.load(path).raw["accounts"]) == 5
    # 已绑定账号重写为本次读到的同一凭据（加密密文每次不同，比较内容）。
    assert _load_cookies(AccountPaths(tmp_path, "A1").file("cookies.json")) == original


def test_bound_account_saves_fresh_cookies_and_hands_detail_to_worker(tmp_path):
    from goofish_bridge.account_sync import sync_accounts_with_details

    path, api = setup_sync(tmp_path)
    _, details = sync_accounts_with_details(Config.load(path), api)
    assert sorted(details) == [f"A{i}" for i in range(1, 6)]
    api.cookies.side_effect = lambda pid, expected="": [
        {"name": name, "value": value} for name, value in
        [("unb", pid), ("cookie2", "NEW"), ("_m_h5_tk", "T2")]]
    # 第二个窗口需要续登：凭据照常保存；续登后 UA 可能变，补查一次详情交出，账号进程不必再开窗口。
    calls = {}

    def profile_detail(pid):
        calls[pid] = calls.get(pid, 0) + 1
        return api.profile(pid), {"id": pid, "query": calls[pid]}

    api.profile_detail.side_effect = profile_detail
    api.read_cookies.side_effect = lambda pid, expected="": (api.cookies(pid, expected), pid == "p1")
    _, details = sync_accounts_with_details(Config.load(path), api)
    flat = {r["name"]: r["value"] for r in _load_cookies(AccountPaths(tmp_path, "A1").file("cookies.json"))}
    assert flat["cookie2"] == "NEW"
    assert details["A1"] == {"id": "p0", "query": 1}
    assert details["A2"] == {"id": "p1", "query": 2}


def test_renewed_window_detail_query_failure_hands_no_detail(tmp_path):
    from goofish_bridge.account_sync import sync_accounts_with_details

    path, api = setup_sync(tmp_path)
    sync_accounts_with_details(Config.load(path), api)
    calls = {}

    def profile_detail(pid):
        calls[pid] = calls.get(pid, 0) + 1
        if calls[pid] > 1:
            raise BitBrowserError("比特浏览器 API 响应超时")
        return api.profile(pid), {"id": pid}

    api.profile_detail.side_effect = profile_detail
    api.cookies.side_effect = lambda pid, expected="": [
        {"name": name, "value": value} for name, value in
        [("unb", pid), ("cookie2", "NEW"), ("_m_h5_tk", "T2")]]
    api.read_cookies.side_effect = lambda pid, expected="": (api.cookies(pid, expected), pid == "p1")
    _, details = sync_accounts_with_details(Config.load(path), api)
    # 补查失败只是不交详情（账号进程照旧按原窗口完整读取），续登得到的凭据照常保存。
    assert "A2" not in details and details["A1"] == {"id": "p0"}
    flat = {r["name"]: r["value"] for r in _load_cookies(AccountPaths(tmp_path, "A2").file("cookies.json"))}
    assert flat["cookie2"] == "NEW"


def test_failed_window_gets_no_detail_and_keeps_old_cookies(tmp_path):
    from goofish_bridge.account_sync import sync_accounts_with_details

    path, api = setup_sync(tmp_path)
    sync_accounts_with_details(Config.load(path), api)
    original = _load_cookies(AccountPaths(tmp_path, "A1").file("cookies.json"))
    api.cookies.side_effect = BitBrowserError("timeout of 30000ms exceeded")
    _, details = sync_accounts_with_details(Config.load(path), api)
    assert details == {}
    assert _load_cookies(AccountPaths(tmp_path, "A1").file("cookies.json")) == original


def test_duplicate_uid_and_bad_window_are_skipped(tmp_path):
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    api.cookies.side_effect = [
        [{"name": n, "value": v} for n, v in [("unb", "same"), ("cookie2", "C"), ("_m_h5_tk", "T")]],
    ] * 4 + [BitBrowserError("未登录")]
    config = sync_accounts(Config.load(path), api)
    assert len(config.raw["accounts"]) == 1


def test_bound_windows_renew_with_their_uid_and_new_windows_without(tmp_path):
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    sync_accounts(Config.load(path), api)
    # 凭据并行读取，调用先后不固定。
    assert sorted(c.args for c in api.cookies.call_args_list) == [(f"p{i}", "") for i in range(5)]
    api.cookies.reset_mock()
    sync_accounts(Config.load(path), api)
    # 测试替身中窗口 UID 与窗口 ID 相同；已绑定窗口续登前后核对原 UID。
    assert sorted(c.args for c in api.cookies.call_args_list) == [(f"p{i}", f"p{i}") for i in range(5)]


def test_bound_window_cannot_change_uid(tmp_path):
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    sync_accounts(Config.load(path), api)
    api.cookies.side_effect = lambda pid, expected="": [
        {"name": n, "value": v} for n, v in [("unb", "changed"), ("cookie2", "C"), ("_m_h5_tk", "T")]]
    with pytest.raises(ValueError, match="身份"):
        sync_accounts(Config.load(path), api)


def test_existing_three_accounts_keep_keys_when_two_are_added(tmp_path):
    from goofish_bridge.account import save_login
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    path = make_instance(tmp_path)
    config = Config.load(path)
    config.initialize_directories()
    for index, account in enumerate(config.raw["accounts"]):
        save_login(config, AccountPaths(tmp_path, account["key"]), api.cookies(f"p{index}"), f"p{index}")
    result = sync_accounts(config, api)
    assert [(a["key"], a["expected_uid"]) for a in result.raw["accounts"]] == [
        (f"A{i + 1}", f"p{i}") for i in range(5)]
    assert len(Config.load(path).raw["accounts"]) == 5


def test_same_name_different_uids_remain_separate(tmp_path):
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    windows(api, [BitBrowserProfile(f"p{i}", "同名", "") for i in range(5)])
    result = sync_accounts(Config.load(path), api)
    assert len(result.raw["accounts"]) == 5


def test_startup_sync_runs_before_default_account_selection(tmp_path, monkeypatch):
    from goofish_bridge import supervisor
    from goofish_bridge.account_sync import sync_accounts_with_details

    path, api = setup_sync(tmp_path)
    config = Config.load(path)
    monkeypatch.setattr("goofish_bridge.account_sync.sync_accounts_with_details",
                        lambda c: sync_accounts_with_details(c, api))
    seen, handed = [], {}
    monkeypatch.setattr(supervisor, "_run_locked",
                        lambda c, keys, *args: seen.extend(keys) or handed.update(args[-1]))
    supervisor.run(config, None)
    assert seen == ["A1", "A2", "A3", "A4", "A5"]
    # 同步查到的窗口详情交给账号进程复用。
    assert handed == {f"A{i + 1}": {"id": f"p{i}"} for i in range(5)}


def test_all_selected_windows_deleted_creates_nothing(tmp_path, caplog):
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    windows(api, [])
    assert sync_accounts(Config.load(path), api).raw["accounts"] == []
    api.cookies.assert_not_called()
    assert "5 个勾选的比特窗口已不存在" in caplog.text


def test_only_selected_windows_are_read(tmp_path):
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    save_selection(tmp_path, ["p1", "p3", "gone"])
    result = sync_accounts(Config.load(path), api)
    assert sorted(a["bitbrowser_profile_id"] for a in result.raw["accounts"]) == ["p1", "p3"]
    assert sorted(call.args[0] for call in api.cookies.call_args_list) == ["p1", "p3"]
    # 只按勾选的窗口 ID 查询，不拉全部分组和窗口列表；已删除窗口不读凭据、不尝试打开。
    assert sorted(call.args[0] for call in api.profile.call_args_list) == ["gone", "p1", "p3"]
    api.all_profiles.assert_not_called()
    api.profiles.assert_not_called()


def test_window_lookup_failure_skips_only_that_window(tmp_path, caplog):
    # 比特一时超时只跳过该窗口，不让整个消息桥启动失败。
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    lookup = api.profile.side_effect

    def profile(profile_id):
        if profile_id == "p2":
            raise BitBrowserError("比特浏览器 API 响应超时（45 秒）：/browser/detail")
        return lookup(profile_id)

    api.profile.side_effect = profile
    result = sync_accounts(Config.load(path), api)
    assert sorted(a["bitbrowser_profile_id"] for a in result.raw["accounts"]) == ["p0", "p1", "p3", "p4"]
    assert "响应超时" in caplog.text


def test_sync_client_waits_longer_and_retries(tmp_path, monkeypatch):
    from goofish_bridge import account_sync

    path, api = setup_sync(tmp_path)
    seen = []

    class Factory:
        validate_records = staticmethod(BitBrowserClient.validate_records)

        def __new__(cls, url, **options):
            seen.append(options)
            return api

    monkeypatch.setattr(account_sync, "BitBrowserClient", Factory)
    assert len(account_sync.sync_accounts(Config.load(path)).raw["accounts"]) == 5
    assert seen == [{"timeout": 45, "timeout_retries": 1}]


def test_no_selection_monitors_nothing_and_skips_api(tmp_path):
    from goofish_bridge import supervisor
    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    (tmp_path / "monitored_profiles.json").unlink()
    assert load_selection(tmp_path) == []
    assert sync_accounts(Config.load(path), api).raw["accounts"] == []
    api.profile.assert_not_called()
    api.cookies.assert_not_called()
    with pytest.raises(ValueError, match="勾选"):
        supervisor.run(Config.load(path), None)


def test_unselected_account_keeps_data_but_is_not_started(tmp_path, monkeypatch):
    from goofish_bridge import supervisor
    from goofish_bridge.account_sync import sync_accounts, sync_accounts_with_details

    path, api = setup_sync(tmp_path)
    sync_accounts(Config.load(path), api)
    save_selection(tmp_path, ["p0", "p2"])
    monkeypatch.setattr("goofish_bridge.account_sync.sync_accounts_with_details",
                        lambda c: sync_accounts_with_details(c, api))
    seen = []
    monkeypatch.setattr(supervisor, "_run_locked", lambda c, keys, *args: seen.extend(keys))
    supervisor.run(Config.load(path), None)
    assert seen == ["A1", "A3"]
    assert len(Config.load(path).raw["accounts"]) == 5
    assert AccountPaths(tmp_path, "A2").file("binding.json").exists()


@pytest.mark.parametrize("content", ["not json", '{"profile_ids": "p1"}', '{"profile_ids": [""]}', "[]"])
def test_corrupt_selection_fails_closed(tmp_path, content):
    (tmp_path / "monitored_profiles.json").write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="重新勾选"):
        load_selection(tmp_path)


def test_save_selection_dedupes_and_rejects_bad_input(tmp_path):
    assert save_selection(tmp_path, ["p1", " p1 ", "p2"]) == ["p1", "p2"]
    assert load_selection(tmp_path) == ["p1", "p2"]
    assert save_selection(tmp_path, []) == []
    for bad in (None, "p1", [1], [""]):
        with pytest.raises(ValueError):
            save_selection(tmp_path, bad)


def test_cookie_reads_run_in_parallel_up_to_setting(tmp_path, monkeypatch):
    import threading
    import time

    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    reader = api.cookies.side_effect
    lock, active, peak = threading.Lock(), [0], [0]

    def slow(pid, expected=""):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.1)
        with lock:
            active[0] -= 1
        return reader(pid, expected)

    api.cookies.side_effect = slow
    monkeypatch.delenv("BITBROWSER_SYNC_CONCURRENCY", raising=False)
    assert len(sync_accounts(Config.load(path), api).raw["accounts"]) == 5
    assert peak[0] == 3
    peak[0] = 0
    monkeypatch.setenv("BITBROWSER_SYNC_CONCURRENCY", "1")
    sync_accounts(Config.load(path), api)
    assert peak[0] == 1


def test_parallel_windows_start_at_least_one_interval_apart(tmp_path, monkeypatch):
    import time

    from goofish_bridge import account_sync

    # 撤销自动夹具的置零；实际默认每个窗口间隔 1～1.5 秒开始，避免同时请求比特触发 429。
    monkeypatch.undo()
    assert account_sync.SYNC_START_INTERVAL == (1, 1.5)
    monkeypatch.setattr(account_sync, "SYNC_START_INTERVAL", (0.05, 0.05))
    path, api = setup_sync(tmp_path)
    detail = api.profile_detail.side_effect
    starts = []
    api.profile_detail.side_effect = lambda pid: starts.append(time.monotonic()) or detail(pid)
    monkeypatch.setenv("BITBROWSER_SYNC_CONCURRENCY", "5")
    account_sync.sync_accounts(Config.load(path), api)
    starts.sort()
    assert len(starts) == 5
    assert all(later - earlier >= 0.045 for earlier, later in zip(starts, starts[1:], strict=False))


def test_parallel_completion_order_does_not_change_account_keys(tmp_path, monkeypatch):
    import time

    from goofish_bridge.account_sync import sync_accounts

    path, api = setup_sync(tmp_path)
    reader = api.cookies.side_effect

    def reversed_finish(pid, expected=""):
        # 排在前面的窗口最后完成，编号仍须按窗口顺序分配。
        time.sleep(0.05 * (5 - int(pid[1:])))
        return reader(pid, expected)

    api.cookies.side_effect = reversed_finish
    monkeypatch.setenv("BITBROWSER_SYNC_CONCURRENCY", "5")
    result = sync_accounts(Config.load(path), api)
    assert [(a["key"], a["bitbrowser_profile_id"]) for a in result.raw["accounts"]] == [
        (f"A{i + 1}", f"p{i}") for i in range(5)]


@pytest.mark.parametrize(("value", "expected"), [
    (None, 3), ("", 3), ("5", 5), (" 10 ", 10), ("1", 1), ("0", 3), ("11", 3), ("abc", 3), ("2.5", 3)])
def test_sync_concurrency_setting(monkeypatch, value, expected):
    from goofish_bridge.config import bitbrowser_sync_concurrency

    if value is None:
        monkeypatch.delenv("BITBROWSER_SYNC_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv("BITBROWSER_SYNC_CONCURRENCY", value)
    assert bitbrowser_sync_concurrency() == expected
