"""离线验证账号出口、客户端声明和设备缓存，不接触真实凭据。"""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import requests

from goofish_bridge import goofish_adapter as adapter
from goofish_bridge.account import load_session, save_login
from goofish_bridge.bitbrowser_cookie import BitBrowserClient
from goofish_bridge.config import AccountPaths, Config
from goofish_cli.core import mtop, ws
from goofish_cli.core import session as session_module
from tests.test_bridge_config import make_instance

SYNC_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")


def window_detail(key, user_agent=SYNC_UA):
    """模拟启动同步查到的比特窗口详情：每个账号各自的 HTTP 代理与 UA。"""
    return {"proxyMethod": 2, "proxyType": "http", "host": "localhost", "port": 18080 + int(key[-1]),
            "browserFingerPrint": {"userAgent": user_agent}}


def account_session(tmp_path, monkeypatch, key="A1"):
    config = Config.load(make_instance(tmp_path))
    config.initialize_directories()
    paths = AccountPaths(tmp_path, key)
    uid = f"user-{key}"
    # 令牌未过期，按启动同步的窗口详情直接装载，不再向比特重读。
    save_login(config, paths, [{"name": "unb", "value": uid}, {"name": "cookie2", "value": "C"},
                              {"name": "_m_h5_tk", "value": "T_9999999999999"}], uid)
    paths.file("device.json").write_text(json.dumps({"unb": uid, "device_id": f"stable-{key}"}), encoding="utf-8")
    # 若错误地回退到全局缓存，不得读写用户目录。
    monkeypatch.setattr(session_module, "DEVICE_CACHE_PATH", tmp_path / "unexpected-device.json")
    monkeypatch.setattr(session_module, "generate_device_id", lambda _: "unexpected-new-device")
    monkeypatch.setattr(BitBrowserClient, "account_context", lambda *a, **k: pytest.fail("不应再读比特"))
    return config, paths, load_session(config, paths, window_detail(key))


def test_each_account_preserves_existing_device_and_proxy(tmp_path, monkeypatch):
    sessions = []
    for key in ("A1", "A2"):
        config, paths, session = account_session(tmp_path, monkeypatch, key)
        sessions.append(session)
        assert session.device_id == f"stable-{key}"
        assert load_session(config, paths, window_detail(key)).device_id == session.device_id
        assert session.http.proxies["https"] == f"http://localhost:{18080 + int(key[-1])}"
    assert sessions[0].http is not sessions[1].http
    assert not (tmp_path / "unexpected-device.json").exists()


@pytest.mark.asyncio
async def test_real_account_connector_survives_reconnect(tmp_path, monkeypatch):
    _, _, session = account_session(tmp_path, monkeypatch)
    seen = []

    @asynccontextmanager
    async def connect(uri, **kwargs):
        seen.append(kwargs)
        yield SimpleNamespace()

    async def register(*args):
        return "test"

    async def ready(*args):
        return None

    async def wait(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr("goofish_bridge.network.websockets.connect", connect)
    monkeypatch.setattr(adapter.guard, "check", lambda: None)
    monkeypatch.setattr(adapter, "get_access_token", lambda _: "test-token")
    monkeypatch.setattr(adapter, "send_register", register)
    monkeypatch.setattr(adapter, "send_ack_diff", ready)
    monkeypatch.setattr(adapter, "heartbeat_loop", wait)
    monkeypatch.setattr(adapter.ProbeConnection, "wait_registered", ready)
    monkeypatch.setattr(adapter.ProbeConnection, "wait_ready", ready)
    monkeypatch.setattr(adapter.ProbeConnection, "receive", wait)
    for _ in range(2):
        async with adapter.connection(session, None, "test"):
            pass
    assert [item["proxy"] for item in seen] == ["http://localhost:18081"] * 2


@pytest.mark.asyncio
async def test_http_ws_and_registration_share_client_identity(monkeypatch):
    session = session_module.Session(requests.Session(), "test-user", "", "stable-device")
    session.http.cookies.update({"_m_h5_tk": "test_token"})
    posted = {}
    monkeypatch.setattr(mtop, "generate_sign", lambda *args: "test-sign")
    monkeypatch.setattr(session.http, "post", lambda *args, **kw:
                        (posted.update(kw) or SimpleNamespace(json=lambda: {"ret": ["SUCCESS"]})))
    mtop.call(session, "test.api", {})
    handshake = ws._handshake_headers(session)
    assert posted["headers"]["user-agent"] == handshake["User-Agent"]
    assert posted["headers"]["sec-ch-ua-platform"] == '"Windows"'
    frames = []

    async def send(raw):
        frames.append(json.loads(raw))

    await ws.send_register(SimpleNamespace(send=send), session, "test-token")
    assert frames[0]["headers"]["ua"].startswith(handshake["User-Agent"])
    assert frames[0]["headers"]["did"] == "stable-device"


def test_account_uses_window_user_agent(tmp_path, monkeypatch):
    config, paths, _ = account_session(tmp_path, monkeypatch)
    ua = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")
    session = load_session(config, paths, window_detail("A1", ua))
    assert ws._handshake_headers(session)["User-Agent"] == ua
    assert session.client.hints["sec-ch-ua-platform"] == '"macOS"'
    assert 'v="146"' in session.client.hints["sec-ch-ua"]
    assert "Browser(Chrome/146.0.0.0)" in session.client.im_user_agent
    assert session.device_id == "stable-A1"


@pytest.mark.parametrize("ua", [None, "", "Chrome/146.0.0.0", "invalid\r\nheader: value",
                                "Mozilla/5.0 (Linux; Android 12) Chrome/146.0.0.0 Mobile"])
def test_invalid_client_identity_is_rejected(ua):
    from goofish_cli.core.client_profile import ClientProfile

    with pytest.raises(ValueError):
        ClientProfile(user_agent=ua)


def test_session_without_sync_detail_reads_window_context(tmp_path, monkeypatch):
    from goofish_bridge.bitbrowser_cookie import BitBrowserError
    from goofish_bridge.network import NetworkProfile
    from goofish_cli.core.client_profile import ClientProfile

    config, paths, original = account_session(tmp_path, monkeypatch)
    network = NetworkProfile(mode="proxy", proxy_url="socks5://localhost:1080")
    client = ClientProfile()
    seen = []

    def context(self, group, name, expected):
        seen.append((expected, self.timeout, self.timeout_retries))
        return original.cookie_records, network, client

    monkeypatch.setattr(BitBrowserClient, "account_context", context)
    session = load_session(config, paths)
    assert session.http.proxies["https"] == "socks5h://localhost:1080"
    assert session.websocket_connect.__self__ is network
    assert session.client is client
    assert session.device_id == "stable-A1"
    # 账号进程读取比特放宽到 45 秒并重试一次。
    assert seen == [("user-A1", 45, 1)]

    def fail(*args):
        raise BitBrowserError("读取失败")

    monkeypatch.setattr(BitBrowserClient, "account_context", fail)
    with pytest.raises(BitBrowserError):
        load_session(config, paths)


SYNC_DETAIL = {"proxyMethod": 2, "proxyType": "socks5", "host": "localhost", "port": 1081,
               "browserFingerPrint": {"userAgent": SYNC_UA}}


def test_detail_from_startup_sync_reuses_fresh_cookies_without_bitbrowser(tmp_path, monkeypatch):
    from goofish_bridge.account import store_bitbrowser_cookies

    config, paths, _ = account_session(tmp_path, monkeypatch)
    store_bitbrowser_cookies(paths, [{"name": "unb", "value": "user-A1"}, {"name": "cookie2", "value": "C"},
                                     {"name": "_m_h5_tk", "value": "T_9999999999999"}])
    monkeypatch.setattr(BitBrowserClient, "account_context", lambda *a, **k: pytest.fail("不应再读比特"))
    session = load_session(config, paths, SYNC_DETAIL)
    assert session.http.proxies["https"] == "socks5h://localhost:1081"
    assert session.client.user_agent == SYNC_UA


@pytest.mark.parametrize("uid,token", [("user-A1", "T_1"), ("other", "T_9999999999999")])
def test_stale_or_foreign_local_cookies_still_read_bitbrowser(tmp_path, monkeypatch, uid, token):
    from goofish_bridge.account import store_bitbrowser_cookies

    config, paths, original = account_session(tmp_path, monkeypatch)
    store_bitbrowser_cookies(paths, [{"name": "unb", "value": uid}, {"name": "_m_h5_tk", "value": token}])
    seen = []

    def context(self, group, name, expected, **kwargs):
        seen.append(expected)
        return original.cookie_records, *BitBrowserClient.parse_settings(SYNC_DETAIL)

    monkeypatch.setattr(BitBrowserClient, "account_context", context)
    load_session(config, paths, SYNC_DETAIL)
    assert seen == ["user-A1"]


@pytest.mark.parametrize("raw", ["not json", "[1, 2]"])
async def test_malformed_server_frame_reconnects_instead_of_stopping(raw):
    """畸形服务端帧按连接故障处理（重连），不能抛 ValueError 让账号进程永久停止。"""
    class FakeWs:
        def __aiter__(self):
            return self

        async def __anext__(self):
            return raw

    client = adapter.ProbeConnection(None, None, "runtime")
    client.ws = FakeWs()
    with pytest.raises(ConnectionError):
        await client.receive()
