"""桌面程序：本地服务在后台线程启动并带令牌地址；窗口关闭后服务停止；启动失败时抛出原异常。"""

import subprocess
import sys
import types

import pytest
import requests

from goofish_bridge import __version__, desktop, ui_prefs
from goofish_bridge.config import Config


def config(tmp_path):
    return Config(tmp_path, {"app": {"database": "data/bridge.sqlite"}, "bridge": {},
                             "auto_reply": {"manual_pause_minutes": 10}})


def get_status(url):
    base, token = url.split("/#token=")
    http = requests.Session()
    http.trust_env = False
    return http.get(f"{base}/api/status", headers={"X-Token": token}, timeout=5)


def test_start_server_serves_api_with_token_url(tmp_path):
    server, url, thread = desktop.start_server(config(tmp_path))
    try:
        assert url.startswith("http://127.0.0.1:") and "/#token=" in url
        assert get_status(url).json()["auto_reply"]["manual_pause_minutes"] == 10
        assert (tmp_path / "data" / "bridge.sqlite").exists()
    finally:
        server.shutdown()
        thread.join(5)
    assert not thread.is_alive()


class Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self

    def fire(self):
        return [handler() for handler in list(self.handlers)]


class Window:
    def __init__(self):
        self.calls = []
        self.events = types.SimpleNamespace(closing=Event(), minimized=Event(), restored=Event(),
                                            maximized=Event(), shown=Event(), loaded=Event())

    def __getattr__(self, name):
        if name in {"show", "hide", "restore", "destroy"}:
            return lambda: self.calls.append(name)
        raise AttributeError(name)


@pytest.fixture
def tray(monkeypatch):
    """托盘测试不建真实托盘图标；每个用例从“未退出”开始。"""
    icons = []
    monkeypatch.setattr(desktop.TrayWindow, "start_icon",
                        lambda self: icons.append(self) or setattr(self, "icon", types.SimpleNamespace(
                            title="", stop=lambda: icons.append("stopped"))))
    monkeypatch.setattr(desktop, "_exiting", desktop.threading.Event())
    return icons


def test_window_mode_opens_url_and_stops_server_on_close(tmp_path, monkeypatch, tray):
    seen, window = {}, Window()

    def create_window(title, url, **kwargs):
        seen.update(title=title, url=url, **kwargs)
        return window

    def start(icon=None):
        # 窗口打开期间接口可用；返回即表示窗口已真正关闭（停止并退出）。
        seen["icon"] = icon
        seen["status"] = get_status(seen["url"]).status_code
        window.native = types.SimpleNamespace(Handle=types.SimpleNamespace(ToInt64=lambda: 1234))
        window.events.shown.fire()
        # 页面每次导航都触发 loaded，剪贴板读取权限只放行一次。
        window.events.loaded.fire()
        window.events.loaded.fire()
        # 设置页切换主题：系统标题栏随即跟着变。
        base, token = seen["url"].split("/#token=")
        requests.post(base + "/api/ui/prefs", json={"key": "theme", "value": "light"}, headers={"X-Token": token},
                      timeout=5).raise_for_status()

    monkeypatch.setattr(desktop, "hide_caption", lambda hwnd: seen.update(caption_hwnd=hwnd))
    clipboard = []
    monkeypatch.setattr(desktop, "allow_clipboard_read", clipboard.append)
    title_bar = []
    monkeypatch.setattr(desktop, "set_title_bar_dark", lambda hwnd, dark: title_bar.append((hwnd, dark)))
    ui_prefs.save(tmp_path, "theme", "dark")
    settings = {"ALLOW_DOWNLOADS": False}
    monkeypatch.setitem(sys.modules, "webview", types.SimpleNamespace(create_window=create_window, start=start,
                                                                      settings=settings))
    assert desktop.run_desktop(config(tmp_path)) == 0
    # 窗口标题保留名称和版本（任务栏、Alt+Tab 显示），显示后标题栏不画图标和文字（用户要求）。
    assert seen["title"] == f"闲鱼工作台 V{__version__}" and seen["status"] == 200
    assert seen["caption_hwnd"] == 1234
    # 任务栏、Alt+Tab 用程序自己的图标（开发时不再显示 python.exe 图标）。
    assert seen["icon"] == str(desktop.APP_ICON)
    assert (seen["width"], seen["height"], seen["min_size"]) == (1440, 900, desktop.MIN_WINDOW_SIZE)
    # 聊天图片可拖到窗口外，“图片另存为”经下载弹出保存对话框（pywebview 默认均禁止）。
    assert seen["draggable"] is True and settings["ALLOW_DOWNLOADS"] is True
    assert seen["background_color"] == desktop.CANVAS_COLORS["dark"]
    # 2026-11-26 用户要求：系统标题栏跟着程序主题走，打开时按已存主题，切换后立即更新。
    assert title_bar == [(1234, True), (1234, False)]
    # 输入框右键“粘贴”读剪贴板不弹 WebView2 权限询问。
    assert clipboard == [window.native]
    ui_prefs.save(tmp_path, "theme", "dark")  # 窗口关闭后不再响应
    assert title_bar == [(1234, True), (1234, False)]
    assert tray[0].window is window and tray[-1] == "stopped"
    with pytest.raises(requests.RequestException):
        get_status(seen["url"])


@pytest.mark.parametrize(("saved", "system_dark", "color"), [
    (None, False, "#eceef1"), (None, True, "#0f1012"), ("dark", False, "#0f1012"), ("light", True, "#eceef1"),
])
def test_window_background_follows_saved_theme(tmp_path, monkeypatch, saved, system_dark, color):
    """窗口底色与页面底色一致：WebView2 画出页面前的空白不再是白色。"""
    if saved:
        ui_prefs.save(tmp_path, "theme", saved)
    monkeypatch.setattr(desktop, "system_dark", lambda: system_dark)
    assert desktop.window_background(tmp_path) == color


def test_close_button_hides_to_tray_until_exit(tmp_path, tray):
    """2026-11-25 用户要求：点 × 只在托盘保留图标，双击打开界面；只有停止并退出才真正关闭。"""
    window = Window()
    tray_window = desktop.TrayWindow(window, tmp_path)
    assert window.events.closing.fire() == [False]
    for thread in desktop.threading.enumerate():
        if thread.name == "desktop-hide":
            thread.join(5)
    assert window.calls == ["hide"]
    tray_window.show()
    window.events.minimized.fire()
    tray_window.show()
    assert window.calls == ["hide", "show", "show", "restore"]
    desktop._exiting.set()
    assert window.events.closing.fire() == [True]


def control(code, calls):
    class Control:
        def __init__(self, root):
            calls.append(("root", root))

        def begin(self, operation, wait=False):
            calls.append((operation, wait))

        def snapshot(self):
            return {"result": {"code": code, "next_action": "请稍后重试"}}

    return Control


@pytest.mark.parametrize("code", ["STOPPED", "ALREADY_STOPPED"])
def test_stop_and_exit_stops_bridge_then_closes_window(tmp_path, monkeypatch, tray, code):
    calls, window = [], Window()
    monkeypatch.setitem(sys.modules, "webview", types.SimpleNamespace(windows=[window]))
    desktop.TrayWindow(window, tmp_path, control(code, calls)).stop_and_exit()
    assert calls == [("root", tmp_path), ("stop", True)]
    assert window.calls == ["destroy"] and desktop._exiting.is_set()


def test_stop_failure_keeps_window_open(tmp_path, monkeypatch, tray):
    calls, messages, window = [], [], Window()
    monkeypatch.setattr(desktop, "show_message", messages.append)
    tray_window = desktop.TrayWindow(window, tmp_path, control("LOCKED", calls))
    titles = []
    monkeypatch.setattr(tray_window, "set_title", titles.append)
    tray_window.stop_and_exit()
    assert titles == ["闲鱼工作台正在停止服务…", f"闲鱼工作台 V{__version__}"]
    assert window.calls == ["show"] and not desktop._exiting.is_set()
    assert "服务未能停止" in messages[0] and "请稍后重试" in messages[0]


@pytest.mark.skipif(sys.platform != "win32", reason="界面实例锁只在 Windows 上生效")
def test_second_launch_wakes_existing_window(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "_instance", {})
    assert desktop.claim_instance(tmp_path) is True
    try:
        code = f"from goofish_bridge.desktop import claim_instance; print(claim_instance(r'{tmp_path}'))"
        second = subprocess.run([sys.executable, "-c", code], capture_output=True, encoding="utf-8", timeout=60)
        assert second.stdout.strip() == "False"
        shown, done = [], desktop.threading.Event()
        desktop.watch_show_requests(lambda: shown.append(1) or done.set(), done)
        assert shown == [1]
    finally:
        kernel = desktop._kernel32()
        for handle in desktop._instance.values():
            kernel.CloseHandle(handle)


def test_window_size_fits_screen_and_keeps_minimum():
    """2026-11-24 界面改为账号栏 + 会话列表 + 聊天 + 订单信息栏，默认窗口加大；小屏按屏幕缩小。"""
    screen = lambda w, h: types.SimpleNamespace(width=w, height=h)  # noqa: E731
    assert desktop.window_size([]) == (1440, 900)
    assert desktop.window_size([screen(1920, 1080)]) == (1440, 900)
    assert desktop.window_size([screen(1366, 768)]) == (1326, 708)
    assert desktop.window_size([screen(1024, 600)]) == desktop.MIN_WINDOW_SIZE


def test_start_failure_is_raised(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("端口被占用")

    monkeypatch.setattr(desktop, "serve", broken)
    with pytest.raises(OSError, match="端口被占用"):
        desktop.start_server(config(tmp_path))


def test_app_icon_has_windows_sizes_and_tray_uses_it():
    """程序图标含 Windows 常用尺寸（EXE、任务栏、托盘共用），托盘取 64 像素版本。"""
    from PIL import Image

    with Image.open(desktop.APP_ICON) as icon:
        assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= icon.info["sizes"]
    image = desktop.tray_image()
    assert (image.size, image.mode) == ((64, 64), "RGBA")
