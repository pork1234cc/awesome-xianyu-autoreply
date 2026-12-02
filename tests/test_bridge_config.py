"""账号目录、配置和直连隔离的离线测试。"""

import json
from copy import deepcopy

import pytest

from goofish_bridge.config import (
    AccountPaths,
    Config,
    bitbrowser_api_url,
    feishu_enabled,
    write_account_metadata,
)
from goofish_bridge.network import NetworkProfile

# 测试用的三个账号。
LEGACY_ACCOUNTS = [{"key": f"A{n}", "name": f"我的闲鱼账号{n}", "expected_uid": "", "data_dir": f"./accounts/A{n}"}
                   for n in (1, 2, 3)]


def make_instance(tmp_path, accounts=None):
    """建实例目录：账号写成 accounts/编号/account.json（不校验，供加载时校验），返回实例目录。"""
    for account in deepcopy(LEGACY_ACCOUNTS) if accounts is None else accounts:
        write_account_metadata(AccountPaths(tmp_path, account["key"]), account)
    return tmp_path


def legacy_accounts(change):
    """三个测试账号的副本，经 change 修改后返回。"""
    accounts = deepcopy(LEGACY_ACCOUNTS)
    change(accounts)
    return accounts


def test_directories_are_separate(tmp_path):
    cfg = Config.load(make_instance(tmp_path))
    cfg.initialize_directories()
    assert len({AccountPaths(tmp_path, key).directory for key in ("A1", "A2", "A3")}) == 3
    assert AccountPaths(tmp_path, "A1").directory.is_dir()


@pytest.mark.parametrize("key", ["../A1", "A0", "A01", "", None])
def test_invalid_account_key(tmp_path, key):
    with pytest.raises(ValueError):
        AccountPaths(tmp_path, key)


def test_shared_account_directory_rejected(tmp_path):
    path = make_instance(tmp_path, legacy_accounts(lambda accounts: accounts[1].update(data_dir="./accounts/A1")))
    with pytest.raises(ValueError):
        Config.load(path)


def test_numeric_uid_rejected(tmp_path):
    path = make_instance(tmp_path, legacy_accounts(lambda accounts: accounts[0].update(expected_uid=123)))
    with pytest.raises(ValueError):
        Config.load(path)


def test_dynamic_account_count(tmp_path):
    def expand(accounts):
        for number in (4, 5):
            accounts.append({"key": f"A{number}", "name": str(number), "data_dir": f"accounts/A{number}"})
    config = Config.load(make_instance(tmp_path, legacy_accounts(expand)))
    config.initialize_directories()
    assert AccountPaths(tmp_path, "A5").directory.is_dir()


def test_direct_http_ignores_environment(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    with NetworkProfile().http() as session:
        options = session.merge_environment_settings("https://example.com", {}, False, True, None)
        assert options["proxies"] == {}
        assert not session.trust_env


def test_proxy_fails_closed():
    with pytest.raises(ValueError):
        NetworkProfile(mode="proxy")


def test_websocket_explicit_direct(monkeypatch):
    seen = {}
    monkeypatch.setattr("goofish_bridge.network.websockets.connect", lambda uri, **kw: seen.update(kw))
    NetworkProfile().websocket("wss://example.com", proxy="http://wrong")
    assert seen["proxy"] is None


def test_account_proxy_applies_to_http_and_websocket(monkeypatch):
    proxy = "http://user:secret@127.0.0.1:18080"
    monkeypatch.setenv("HTTPS_PROXY", "http://wrong:9999")
    profile = NetworkProfile(mode="proxy", proxy_url=proxy)
    with profile.http() as session:
        options = session.merge_environment_settings("https://example.com", {}, False, True, None)
        assert options["proxies"] == {"http": proxy, "https": proxy}
        assert not session.trust_env
    seen = []
    monkeypatch.setattr("goofish_bridge.network.websockets.connect",
                        lambda uri, **kw: seen.append(kw["proxy"]))
    profile.websocket("wss://example.com")
    profile.websocket("wss://example.com")
    assert seen == [proxy, proxy]
    assert "secret" not in repr(profile)


@pytest.mark.parametrize("value", ["", "localhost:8080", "socks4://localhost:1080",
                                  "http://", "http://localhost:bad", "http://localhost/path"])
def test_invalid_proxy_never_falls_back_to_direct(value):
    with pytest.raises(ValueError):
        NetworkProfile(mode="proxy", proxy_url=value)


def test_socks5_uses_remote_dns_in_both_clients(monkeypatch):
    profile = NetworkProfile(mode="proxy", proxy_url="socks5://u:p@localhost:1080")
    assert profile.http().proxies["https"] == "socks5h://u:p@localhost:1080"
    seen = {}
    monkeypatch.setattr("goofish_bridge.network.websockets.connect", lambda uri, **kw: seen.update(kw))
    profile.websocket("wss://example.com")
    assert seen["proxy"] == "socks5h://u:p@localhost:1080"
    assert "u:p" not in repr(profile)


@pytest.mark.parametrize(("feishu", "expected"), [(None, True), ({}, True), ({"enabled": True}, True),
                                                  ({"enabled": False}, False)])
def test_feishu_switch_defaults_to_enabled(feishu, expected, monkeypatch):
    monkeypatch.delenv("FEISHU_ENABLED", raising=False)
    assert feishu_enabled({} if feishu is None else {"feishu": feishu}) is expected


def test_feishu_switch_must_be_boolean(monkeypatch):
    monkeypatch.delenv("FEISHU_ENABLED", raising=False)
    with pytest.raises(ValueError, match="feishu.enabled"):
        feishu_enabled({"feishu": {"enabled": "false"}})


def test_builtin_defaults_without_config_file(tmp_path, monkeypatch):
    """不读取 config.yaml：飞书默认关闭、AI 开启；加载不改动内置默认值。"""
    for name in ("FEISHU_ENABLED", "BITBROWSER_API_URL"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.yaml").write_text("feishu: {enabled: true}\n", encoding="utf-8")
    config = Config.load(tmp_path)
    assert config.root == tmp_path.resolve() and config.raw["accounts"] == []
    assert feishu_enabled(config.raw) is False
    assert config.raw["ai"]["enabled"] is True
    assert bitbrowser_api_url(config.raw) == "http://127.0.0.1:54345"
    config.raw["ai"]["enabled"] = False
    assert Config.load(tmp_path).raw["ai"]["enabled"] is True


def test_feishu_switch_env_overrides_config(tmp_path, monkeypatch):
    """界面设置页把开关写入 .env 的 FEISHU_ENABLED，优先于内置值；留空时沿用内置值。"""
    # 先 setenv 让 monkeypatch 记下原始状态；Config.load 由 .env 写入的值在结束时一并还原。
    monkeypatch.setenv("FEISHU_ENABLED", " TRUE ")
    assert feishu_enabled({"feishu": {"enabled": False}}) is True
    monkeypatch.setenv("FEISHU_ENABLED", "")
    assert feishu_enabled({"feishu": {"enabled": False}}) is False
    monkeypatch.setenv("FEISHU_ENABLED", "yes")
    with pytest.raises(ValueError, match="FEISHU_ENABLED"):
        feishu_enabled({})
    # 环境变量有效时仍校验 feishu.enabled 的写法，避免配置错误被掩盖。
    monkeypatch.setenv("FEISHU_ENABLED", "true")
    with pytest.raises(ValueError, match="feishu.enabled"):
        feishu_enabled({"feishu": {"enabled": "false"}})
    monkeypatch.delenv("FEISHU_ENABLED")
    (tmp_path / ".env").write_text("FEISHU_ENABLED=true\n", encoding="utf-8")
    config = Config.load(make_instance(tmp_path))
    assert feishu_enabled(config.raw) is True
    # .env 中的非法值在加载时即报错（校验须在读取 .env 之后）。
    monkeypatch.delenv("FEISHU_ENABLED")
    (tmp_path / ".env").write_text("FEISHU_ENABLED=on\n", encoding="utf-8")
    with pytest.raises(ValueError, match="FEISHU_ENABLED"):
        Config.load(tmp_path)


def test_bitbrowser_api_url_prefers_env_then_config_then_default(monkeypatch):
    monkeypatch.delenv("BITBROWSER_API_URL", raising=False)
    assert bitbrowser_api_url({}) == "http://127.0.0.1:54345"
    assert bitbrowser_api_url({"bitbrowser": {"api_url": ""}}) == "http://127.0.0.1:54345"
    assert bitbrowser_api_url({"bitbrowser": {"api_url": "http://127.0.0.1:1"}}) == "http://127.0.0.1:1"
    monkeypatch.setenv("BITBROWSER_API_URL", "  http://127.0.0.1:2  ")
    assert bitbrowser_api_url({"bitbrowser": {"api_url": "http://127.0.0.1:1"}}) == "http://127.0.0.1:2"
    monkeypatch.setenv("BITBROWSER_API_URL", "")
    assert bitbrowser_api_url({"bitbrowser": {"api_url": "http://127.0.0.1:1"}}) == "http://127.0.0.1:1"


def test_accounts_come_only_from_account_files_in_numeric_order(tmp_path):
    path = make_instance(tmp_path, [])
    for key in ("A10", "A2"):
        paths = AccountPaths(tmp_path, key)
        write_account_metadata(paths, {"key": key, "name": key, "expected_uid": "", "data_dir": f"./accounts/{key}"})
    (tmp_path / "accounts" / "_deleted" / "A1").mkdir(parents=True)
    (tmp_path / "accounts" / "_deleted" / "A1" / "account.json").write_text("{}", encoding="utf-8")
    config = Config.load(path)
    assert [a["key"] for a in config.raw["accounts"]] == ["A2", "A10"]
    AccountPaths(tmp_path, "A2").file("account.json").write_text(json.dumps({"key": "A3"}), encoding="utf-8")
    with pytest.raises(ValueError, match="目录编号不一致"):
        Config.load(path)
