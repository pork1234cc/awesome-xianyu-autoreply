"""界面记忆项：主题、各列表每页条数、会话页折叠、商品同步勾选的账号，保存在数据目录的 ui_prefs.json。

桌面窗口每次启动的端口不同，pywebview 又是无痕模式，页面的 localStorage 不能跨次保留，所以存到服务端，
由界面服务在返回页面时写进 <html data-theme> 与 <html data-prefs>，页面打开即为上次的设置，只有本人再改才变。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from goofish_bridge.lifecycle import atomic_json

UI_PREFS_FILE = Path("ui_prefs.json")
THEMES = ("system", "light", "dark")
PAGE_SIZES = (10, 20, 50)
PAGE_SIZE_KEYS = {"rulePageSize", "itemPageSize", "decisionPageSize", "accountPageSize", "windowPageSize",
                  "kbPageSize", "productPageSize"}
MAX_SYNC_ACCOUNTS = 500
# 界面服务多线程处理请求，读改写整个文件时串行，避免同时改两项时丢掉一项。
_lock = threading.Lock()
# 保存后通知同进程的桌面窗口（如主题变了要更新系统标题栏），回调参数为 (key, value)。
listeners: list = []


def valid_publish_settings(value) -> bool:
    minimums = {"quantity": 1, "interval": 0, "parallel": 1}
    return (isinstance(value, dict) and set(value) == set(minimums) | {"headless"}
            and type(value["headless"]) is bool
            and all(type(value[k]) is int and low <= value[k] < 2**53 for k, low in minimums.items()))


def _valid(key: str, value) -> bool:
    if key == "theme":
        return value in THEMES
    if key in PAGE_SIZE_KEYS:
        return type(value) is int and value in PAGE_SIZES
    if key == "publishSettings":
        return valid_publish_settings(value)
    if key == "fold":
        return isinstance(value, dict) and set(value) == {"list", "ctx"} and all(type(v) is bool for v in value.values())
    if key == "syncAccounts":
        return (isinstance(value, list) and len(value) <= MAX_SYNC_ACCOUNTS
                and all(isinstance(k, str) and 0 < len(k) <= 64 for k in value))
    raise ValueError("界面设置项无效")


def load(root: Path) -> dict:
    """文件不存在或损坏时为空；个别项无效时只丢弃该项，界面对缺少的项用默认值。"""
    try:
        data = json.loads((root / UI_PREFS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    prefs = {}
    for key, value in data.items():
        try:
            if _valid(key, value):
                prefs[key] = value
        except ValueError:
            continue
    return prefs


def load_theme(root: Path) -> str:
    return load(root).get("theme", "system")


def save(root: Path, key, value):
    if not isinstance(key, str) or not _valid(key, value):
        raise ValueError("界面设置取值无效")
    with _lock:
        prefs = load(root)
        prefs[key] = value
        atomic_json(root / UI_PREFS_FILE, prefs)
    for listener in list(listeners):
        listener(key, value)
    return value
