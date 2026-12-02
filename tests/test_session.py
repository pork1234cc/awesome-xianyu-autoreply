"""账号 Cookie 文件的加密写入与读取。"""
import json
import os

import pytest

from goofish_cli.core import session as session_mod
from goofish_cli.core.crypto import decrypt_cookies
from goofish_cli.core.errors import AuthRequiredError


def test_write_cookies_json_format(tmp_path):
    """write_cookies_json 应写加密格式，解密后内容正确。"""
    target = tmp_path / "out.json"
    session_mod.write_cookies_json(target, {"a": "1", "b": "2"})
    raw = target.read_bytes()
    with pytest.raises((json.JSONDecodeError, UnicodeDecodeError)):
        json.loads(raw)
    data = decrypt_cookies(raw)
    assert {r["name"]: r["value"] for r in data} == {"a": "1", "b": "2"}
    if os.name != "nt":
        assert (target.stat().st_mode & 0o777) == 0o600


def test_load_cookies_keeps_domain_and_reads_legacy_plaintext(tmp_path):
    encrypted = tmp_path / "cookies.json"
    session_mod.write_cookies_json(encrypted, [{"name": "unb", "value": "U9", "domain": ".goofish.com", "path": "/"}])
    assert session_mod._load_cookies(encrypted) == [
        {"name": "unb", "value": "U9", "domain": ".goofish.com", "path": "/"}]
    plaintext = tmp_path / "legacy.json"
    plaintext.write_text(json.dumps({"unb": "UL", "_m_h5_tk": "TL_x_1"}), encoding="utf-8")
    assert {r["name"]: r["domain"] for r in session_mod._load_cookies(plaintext)} == {"unb": "", "_m_h5_tk": ""}


def test_unreadable_cookie_file_requires_login(tmp_path):
    broken = tmp_path / "cookies.json"
    broken.write_bytes(b"\x00not-json")
    with pytest.raises(AuthRequiredError):
        session_mod._load_cookies(broken)


def test_h5_token_tolerates_same_name_cookie_from_server():
    """服务端用带 Domain 的 Set-Cookie 更新 _m_h5_tk 后 jar 有两条同名 Cookie，取最新一条而不是抛 CookieConflictError。"""
    import requests

    http = requests.Session()
    http.cookies.update({"_m_h5_tk": "old_1"})
    http.cookies.set("_m_h5_tk", "new_2", domain=".goofish.com", path="/")
    session = session_mod.Session(http=http, unb="U", tracknick="", device_id="d")
    assert session.h5_token == "new"
