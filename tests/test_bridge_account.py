"""身份绑定和凭据保存保护，不访问真实账号。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from goofish_bridge.account import account_lock, bound_uid, save_login, validate_uid
from goofish_bridge.config import AccountPaths, Config
from tests.test_bridge_config import make_instance


def setup_account(tmp_path):
    config = Config.load(make_instance(tmp_path))
    config.initialize_directories()
    return config, AccountPaths(tmp_path, "A1")


def records(uid):
    return [{"name": "unb", "value": uid}, {"name": "_m_h5_tk", "value": "fake_token"}]


def test_login_requires_explicit_uid(tmp_path):
    config, paths = setup_account(tmp_path)
    with pytest.raises(ValueError):
        save_login(config, paths, records("user-a"), "user-b")
    assert not paths.file("cookies.json").exists()


def test_wrong_account_never_overwrites_cookie(tmp_path):
    config, paths = setup_account(tmp_path)
    save_login(config, paths, records("user-a"), "user-a")
    original = paths.file("cookies.json").read_bytes()
    with pytest.raises(ValueError):
        save_login(config, paths, records("user-b"), "user-b")
    assert paths.file("cookies.json").read_bytes() == original
    assert bound_uid(paths) == "user-a"


def test_same_uid_cannot_bind_another_slot(tmp_path):
    config, paths = setup_account(tmp_path)
    save_login(config, paths, records("user-a"), "user-a")
    with pytest.raises(ValueError):
        validate_uid(config, AccountPaths(tmp_path, "A2"), "user-a")


def test_renewal_keeps_backup(tmp_path):
    config, paths = setup_account(tmp_path)
    save_login(config, paths, records("user-a"), "user-a")
    original = paths.file("cookies.json").read_bytes()
    save_login(config, paths, records("user-a"), "user-a")
    backups = list(paths.directory.glob("cookies-backup-*.bin"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original


def test_account_lock_is_exclusive_and_released(tmp_path):
    _, paths = setup_account(tmp_path)
    paths.directory.mkdir(parents=True, exist_ok=True)
    with account_lock(paths), pytest.raises(RuntimeError, match="已有登录或验证进程"), account_lock(paths):
        pass
    with account_lock(paths):
        pass
    assert paths.file("account.lock").exists()


@pytest.mark.parametrize("uid", ["user-a", "other"])
def test_runtime_refresh_preserves_bound_identity_and_transport(monkeypatch, tmp_path, uid):
    from goofish_bridge import account
    from goofish_bridge.bitbrowser_cookie import BitBrowserClient

    config, paths = setup_account(tmp_path)
    save_login(config, paths, records("user-a"), "user-a")
    original = paths.file("cookies.json").read_bytes()
    config.raw["bitbrowser"] = {"enabled": True, "api_url": "http://original", "group_name": "闲鱼"}
    fresh = [{"name": name, "value": value} for name, value in
             [("unb", uid), ("cookie2", "new-session"), ("_m_h5_tk", "new_9999999999999")]]
    monkeypatch.setattr(BitBrowserClient, "profile_for_account",
                        lambda *args, **kwargs: SimpleNamespace(profile_id="original-window"))
    refresh = Mock(return_value=fresh)
    monkeypatch.setattr(BitBrowserClient, "refresh_cookies", refresh)
    http = requests.Session()
    http.cookies.update({"unb": "user-a", "stale": "old"})
    client, connector = object(), object()
    session = SimpleNamespace(unb="user-a", http=http, cookie_records=[], device_id="stable",
                              client=client, websocket_connect=connector)
    if uid != "user-a":
        with pytest.raises(ValueError, match="UID"):
            account.refresh_session(config, paths, session)
        assert paths.file("cookies.json").read_bytes() == original
        assert http.cookies.get("stale") == "old"
    else:
        account.refresh_session(config, paths, session)
        assert http.cookies.get("cookie2") == "new-session"
        assert http.cookies.get("stale") is None
        assert session.cookie_records == fresh
        assert list(paths.directory.glob("cookies-backup-*.bin"))[0].read_bytes() == original
    refresh.assert_called_once_with("original-window", "user-a")
    assert session.device_id == "stable"
    assert session.client is client and session.websocket_connect is connector
    http.close()


def test_cookie_backups_keep_only_latest(tmp_path):
    """每次续登都会备份旧凭据，只保留最近几份，避免含凭据的副本无限累积。"""
    import os

    from goofish_bridge import account

    paths = AccountPaths(tmp_path, "A1")
    paths.directory.mkdir(parents=True)
    for index in range(account.COOKIE_BACKUPS_KEPT + 3):
        account.replace_cookies(paths, [{"name": "unb", "value": "user-A1"}, {"name": "_m_h5_tk", "value": f"t{index}_1"}],
                                backup=True)
        os.utime(paths.file("cookies.json"), (1000 + index, 1000 + index))
    backups = list(paths.directory.glob("cookies-backup-*.bin"))
    assert len(backups) == account.COOKIE_BACKUPS_KEPT
    assert not list(paths.directory.glob("cookies-pending-*"))
