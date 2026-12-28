"""桌面程序：后台线程启动本地界面服务，用 pywebview 窗口或系统浏览器打开。

窗口模式点 × 只隐藏到托盘，界面与消息桥继续运行；托盘单击或双击打开界面，菜单“停止并退出”先停消息桥再退出。
同一目录只开一个界面，再次打开程序时唤醒已有窗口。
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import threading
import webbrowser
from pathlib import Path

from goofish_bridge import APP_NAME, __version__, ui_prefs
from goofish_bridge.config import Config
from goofish_bridge.store import Store
from goofish_bridge.web_api import STATIC_DIR, BridgeControl, serve

# 置位后关闭事件放行，窗口真正销毁（停止并退出）；未置位时点 × 只隐藏。
_exiting = threading.Event()
# 本进程持有的界面实例锁与唤醒事件句柄，进程退出时由系统回收。
_instance: dict = {}
ERROR_ALREADY_EXISTS = 183
ASFW_ANY = 0xFFFFFFFF
APP_TITLE = f"{APP_NAME} V{__version__}"


def start_server(config: Config, port=0, timeout=15):
    """返回 (server, url, thread)；Store 在界面服务的专用数据库线程内创建，启动失败时抛出原异常。"""
    ready, result = threading.Event(), {}
    database = (config.root / config.raw["app"]["database"]).resolve()

    def store_factory():
        return Store.for_config(database, config.raw)

    def on_ready(server, token):
        result.update(server=server, token=token)
        ready.set()

    def target():
        try:
            serve(config.root, config.raw, store_factory, port=port, ready=on_ready)
        except Exception as exc:
            result["error"] = exc
            ready.set()

    thread = threading.Thread(target=target, name="desktop-api", daemon=True)
    thread.start()
    if not ready.wait(timeout):
        raise RuntimeError("本地界面服务启动超时")
    if "error" in result:
        raise result["error"]
    server = result["server"]
    url = f"http://127.0.0.1:{server.server_address[1]}/#token={result['token']}"
    return server, url, thread


WINDOW_SIZE = (1440, 900)
MIN_WINDOW_SIZE = (1100, 680)
# 窗口底色取页面底色（app.css 的 --canvas）：WebView2 画出页面前先显示窗口底色，默认白色会闪一下（2026-11-26 用户实测）。
CANVAS_COLORS = {"light": "#eceef1", "dark": "#0f1012"}


def system_dark() -> bool:
    """Windows“应用模式”为深色时返回 True；读不到注册表时按浅色。"""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except (OSError, ImportError):
        return False


def resolve_theme(theme: str) -> str:
    """跟随系统时按 Windows 当前深浅色取 light / dark。"""
    if theme == "system":
        return "dark" if system_dark() else "light"
    return theme


def window_background(root: Path) -> str:
    return CANVAS_COLORS[resolve_theme(ui_prefs.load_theme(root))]


def window_size(screens):
    """默认 1440×900（账号栏、会话列表、聊天与订单信息栏四栏同时显示）；屏幕较小时按屏幕留边缩小，不小于最小尺寸。"""
    width, height = WINDOW_SIZE
    if screens:
        width = min(width, screens[0].width - 40)
        height = min(height, screens[0].height - 60)
    return max(width, MIN_WINDOW_SIZE[0]), max(height, MIN_WINDOW_SIZE[1])


def _kernel32():
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.SetEvent.argtypes = [wintypes.HANDLE]
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


def instance_name(root: Path) -> str:
    digest = hashlib.sha1(str(Path(root).resolve()).lower().encode("utf-8")).hexdigest()[:16]
    return f"Local\\xianyu_auto_reply_ui_{digest}"


def claim_instance(root: Path) -> bool:
    """同一目录只开一个界面：已有界面时通知它显示窗口（藏在托盘也会弹出）并返回 False。
    不按进程名清理残留进程：打包后消息桥与界面是同一个 EXE，会误杀消息桥。"""
    if os.name != "nt" or _instance:
        return True
    kernel, name = _kernel32(), instance_name(root)
    # 先建唤醒事件（自动复位）再抢锁：后启动的实例拿到同一个事件，不存在锁已建、事件未建的空档。
    event = kernel.CreateEventW(None, False, False, name + "_show")
    if not event:
        raise OSError(ctypes.get_last_error(), "创建界面唤醒事件失败")
    ctypes.set_last_error(0)
    mutex = kernel.CreateMutexW(None, False, name + "_lock")
    if not mutex:
        kernel.CloseHandle(event)
        raise OSError(ctypes.get_last_error(), "创建界面实例锁失败")
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        # 允许已有界面抢到前台，否则 Windows 只闪任务栏按钮。
        ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)
        kernel.SetEvent(event)
        kernel.CloseHandle(mutex)
        kernel.CloseHandle(event)
        return False
    _instance.update(mutex=mutex, event=event)
    return True


def watch_show_requests(show, done: threading.Event) -> None:
    """等待再次打开程序的唤醒通知并显示窗口，直到界面退出。"""
    event = _instance.get("event")
    if not event:
        return
    kernel = _kernel32()
    while not done.is_set():
        if kernel.WaitForSingleObject(event, 500) == 0:
            show()


def exit_ui() -> None:
    """真正关闭界面：放行关闭事件后销毁窗口，托盘图标在 run_desktop 收尾时移除。"""
    import webview

    _exiting.set()
    for window in list(webview.windows):
        window.destroy()


WTA_NONCLIENT = 1
WTNCA_NODRAWCAPTION = 0x1
WTNCA_NODRAWICON = 0x2
GWL_EXSTYLE = -20
WS_EX_DLGMODALFRAME = 0x1
WM_SETICON = 0x80
ICON_SMALL = 0
# SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_FRAMECHANGED：只让系统按新设置重画标题栏。
SWP_REFRAME = 0x1 | 0x2 | 0x4 | 0x20


def hide_caption(hwnd: int) -> None:
    """标题栏不画图标和标题文字，只留最小化、最大化、关闭按钮（2026-11-26 用户要求，参照 Telegram）；
    窗口标题和大图标保留，任务栏、Alt+Tab 仍显示名称和图标。
    Win11 实测：只设 WTNCA_NODRAWICON，或只加 WS_EX_DLGMODALFRAME 并清掉小图标，标题栏都仍有图标，三者同时用才隐藏；
    只清小图标（标题栏用小图标，任务栏和 Alt+Tab 用大图标）。"""
    from ctypes import wintypes

    class Options(ctypes.Structure):
        _fields_ = [("flags", wintypes.DWORD), ("mask", wintypes.DWORD)]

    hidden = WTNCA_NODRAWCAPTION | WTNCA_NODRAWICON
    options = Options(hidden, hidden)
    handle, user32 = wintypes.HWND(hwnd), ctypes.windll.user32
    ctypes.windll.uxtheme.SetWindowThemeAttribute(handle, WTA_NONCLIENT, ctypes.byref(options), ctypes.sizeof(options))
    user32.SetWindowLongW(handle, GWL_EXSTYLE, user32.GetWindowLongW(handle, GWL_EXSTYLE) | WS_EX_DLGMODALFRAME)
    user32.SendMessageW(handle, WM_SETICON, ICON_SMALL, 0)
    user32.SetWindowPos(handle, None, 0, 0, 0, 0, SWP_REFRAME)


# 深色标题栏属性：Win10 20H1 起为 20，更早的 Win10 为 19。
DWMWA_USE_IMMERSIVE_DARK_MODE = (20, 19)


def set_title_bar_dark(hwnd: int, dark: bool) -> None:
    """系统标题栏跟着程序主题深浅（2026-11-26 用户要求）；系统不支持时保持原样。"""
    from ctypes import wintypes

    value, handle = ctypes.c_int(1 if dark else 0), wintypes.HWND(hwnd)
    for attribute in DWMWA_USE_IMMERSIVE_DARK_MODE:
        if ctypes.windll.dwmapi.DwmSetWindowAttribute(handle, attribute, ctypes.byref(value),
                                                      ctypes.sizeof(value)) == 0:
            break
    ctypes.windll.user32.SetWindowPos(handle, None, 0, 0, 0, 0, SWP_REFRAME)


def allow_clipboard_read(form) -> None:
    """输入框右键“粘贴”要读剪贴板：直接放行，不弹 WebView2 权限询问。须在页面加载后调用，CoreWebView2 才已就绪。"""
    from Microsoft.Web.WebView2.Core import CoreWebView2PermissionKind, CoreWebView2PermissionState
    from System import Action

    def on_request(_sender, args):
        if args.PermissionKind == CoreWebView2PermissionKind.ClipboardRead:
            args.State = CoreWebView2PermissionState.Allow

    def subscribe():
        form.webview.CoreWebView2.PermissionRequested += on_request

    # WebView2 只能在界面线程操作，pywebview 的事件回调在后台线程。
    form.Invoke(Action(subscribe))


def show_message(message: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x30)
    except (AttributeError, OSError):
        print(message, flush=True)


# 程序图标（scripts/make_icon.py 生成）：任务栏、Alt+Tab、托盘共用，EXE 文件图标由打包脚本写入。
APP_ICON = STATIC_DIR / "app.ico"


def tray_image():
    """托盘图标：取 app.ico 的 64 像素版本。"""
    from PIL import Image

    with Image.open(APP_ICON) as icon:
        icon.size = (64, 64)
        return icon.convert("RGBA")


class TrayWindow:
    """窗口与托盘联动：点 × 隐藏，托盘单击或“打开界面”显示，“停止并退出”停消息桥后退出。"""

    def __init__(self, window, root: Path, control_factory=BridgeControl):
        self.window, self.root, self.control_factory = window, root, control_factory
        self.minimized = False
        self.stopping = threading.Lock()
        self.icon = None
        window.events.closing += self.on_closing
        window.events.minimized += lambda: setattr(self, "minimized", True)
        window.events.restored += lambda: setattr(self, "minimized", False)
        window.events.maximized += lambda: setattr(self, "minimized", False)

    def on_closing(self):
        if _exiting.is_set():
            return True
        # 关闭事件在界面线程同步执行，隐藏放到其他线程，避免在关闭处理中重入窗口操作。
        threading.Thread(target=self.window.hide, name="desktop-hide", daemon=True).start()
        return False

    def show(self):
        self.window.show()
        if self.minimized:
            self.window.restore()

    def stop_and_exit(self):
        # 停止最长要等两分钟，重复点击只执行一次；停不下来时界面保持打开并提示原因。
        if not self.stopping.acquire(blocking=False):
            return
        try:
            self.set_title(f"{APP_NAME}正在停止服务…")
            control = self.control_factory(self.root)
            control.begin("stop", wait=True)
            result = control.snapshot()["result"] or {}
            if result.get("code") in {"STOPPED", "ALREADY_STOPPED"}:
                exit_ui()
                return
            self.set_title(APP_TITLE)
            self.show()
            reason = result.get("next_action") or result.get("code") or "未知原因"
            show_message(f"服务未能停止，界面保持打开。\n\n{reason}")
        finally:
            self.stopping.release()

    def set_title(self, title):
        if self.icon is not None:
            self.icon.title = title

    def start_icon(self):
        import pystray

        def stop_in_background():
            threading.Thread(target=self.stop_and_exit, name="desktop-stop", daemon=True).start()

        menu = pystray.Menu(pystray.MenuItem("打开界面", self.show, default=True),
                            pystray.MenuItem("停止并退出", stop_in_background))
        self.icon = pystray.Icon("xianyu_auto_reply", tray_image(), APP_TITLE, menu)
        self.icon.run_detached()


def run_desktop(config: Config, browser=False, port=0) -> int:
    if not browser and not claim_instance(config.instance):
        print("界面已在运行，已切换到已打开的窗口。", flush=True)
        return 0
    server, url, thread = start_server(config, port)
    tray, done, pref_listener = None, threading.Event(), None
    try:
        if browser:
            webbrowser.open(url)
            print("界面已在浏览器打开；按 Ctrl+C 退出界面服务（不影响消息桥）。", flush=True)
            thread.join()
        else:
            import webview

            try:
                screens = list(getattr(webview, "screens", None) or [])
            except Exception:  # noqa: BLE001 - 取不到屏幕信息时按默认尺寸打开，不影响启动
                screens = []
            width, height = window_size(screens)
            _exiting.clear()
            # pywebview 默认拦截图片拖动并取消下载：聊天图片要能拖到窗口外，“图片另存为”经下载弹出保存对话框。
            webview.settings["ALLOW_DOWNLOADS"] = True
            window = webview.create_window(APP_TITLE, url, width=width, height=height,
                                           min_size=MIN_WINDOW_SIZE, draggable=True,
                                           background_color=window_background(config.root))

            def on_shown():
                # 只影响标题栏外观：取不到窗口句柄或系统不支持时照常显示图标和标题，不影响使用。
                with contextlib.suppress(Exception):
                    hide_caption(window.native.Handle.ToInt64())
                with contextlib.suppress(Exception):
                    set_title_bar_dark(window.native.Handle.ToInt64(),
                                       resolve_theme(ui_prefs.load_theme(config.root)) == "dark")

            def on_pref_saved(key, value):
                # 设置页切换主题后标题栏随即跟着变；窗口尚未显示时取不到句柄，等 on_shown 按已存主题设置。
                if key == "theme":
                    with contextlib.suppress(Exception):
                        set_title_bar_dark(window.native.Handle.ToInt64(), resolve_theme(value) == "dark")

            def on_loaded():
                # 每次导航都会触发，只订阅一次；失败时粘贴退回 WebView2 自带的权限询问。
                with contextlib.suppress(Exception):
                    window.events.loaded -= on_loaded
                    allow_clipboard_read(window.native)

            window.events.shown += on_shown
            window.events.loaded += on_loaded
            pref_listener = on_pref_saved
            ui_prefs.listeners.append(pref_listener)
            tray = TrayWindow(window, config.instance)
            tray.start_icon()
            threading.Thread(target=watch_show_requests, args=(tray.show, done), name="desktop-show",
                             daemon=True).start()
            webview.start(icon=str(APP_ICON))
    finally:
        done.set()
        if pref_listener is not None:
            ui_prefs.listeners.remove(pref_listener)
        if tray is not None and tray.icon is not None:
            tray.icon.stop()
        server.shutdown()
        thread.join(5)
    return 0
