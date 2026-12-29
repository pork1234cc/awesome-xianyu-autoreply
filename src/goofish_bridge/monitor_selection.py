"""监控窗口勾选：比特窗口 ID 列表保存在数据目录的 monitored_profiles.json。

未勾选（文件不存在或列表为空）即不监控任何比特窗口；取消勾选只停止监控，不删除本地账号数据。
"""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path

from goofish_bridge.bitbrowser_cookie import BitBrowserClient, BitBrowserError, plain_failure
from goofish_bridge.config import AccountPaths, bitbrowser_api_url
from goofish_bridge.lifecycle import atomic_json

SELECTION_FILE = Path("monitored_profiles.json")
# 比特全部窗口列表的缓存，供设置页直接显示；只有点“刷新列表”或没有缓存时才访问比特。
CACHE_FILE = Path("bitbrowser_windows_cache.json")
MAX_PROFILES = 500
# 比特返回失败（多为未登录）或列表数据异常时给界面的提示。
LIST_FAILED = "读取窗口列表失败，请确认比特浏览器已登录，稍后点“刷新列表”重试"
# 比特开关窗口、续登时接口会变慢；窗口列表放宽等待，减少一时忙被误报为不可用。
LIST_TIMEOUT = 15


def _validate(profile_ids) -> list[str]:
    if (not isinstance(profile_ids, list) or len(profile_ids) > MAX_PROFILES
            or not all(isinstance(i, str) and i.strip() for i in profile_ids)):
        raise ValueError("监控窗口列表格式无效")
    # 去重并保留勾选顺序。
    return list(dict.fromkeys(i.strip() for i in profile_ids))


def load_selection(root: Path) -> list[str]:
    path = root / SELECTION_FILE
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return _validate(data.get("profile_ids") if isinstance(data, dict) else None)
    except (ValueError, OSError) as exc:
        # 记录损坏时不猜测监控范围，提示本人重新勾选。
        raise ValueError("监控窗口记录无效，请在设置页重新勾选") from exc


def save_selection(root: Path, profile_ids) -> list[str]:
    ids = _validate(profile_ids)
    atomic_json(root / SELECTION_FILE, {"profile_ids": ids})
    return ids


def bound_profiles(root: Path, *, account_key=None) -> dict[str, str]:
    """窗口 ID → 本地账号编号，读取同步写入的 accounts/A*/account.json。"""
    result = {}
    files = (sorted((root / "accounts").glob("A*/account.json")) if account_key is None
             else [AccountPaths(root, account_key).file("account.json")])
    for metadata in files:
        try:
            data = json.loads(metadata.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if isinstance(data, dict) and isinstance(data.get("bitbrowser_profile_id"), str):
            result[data["bitbrowser_profile_id"]] = metadata.parent.name
    return result


def _load_cache(root: Path, api_url: str) -> dict | None:
    """读取窗口列表缓存；缓存损坏或属于其他比特地址（如换了电脑）时视为没有缓存。"""
    path = root / CACHE_FILE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    if (not isinstance(data, dict) or data.get("api_url") != api_url
            or not isinstance(data.get("fetched_at"), (int, float))
            or not isinstance(data.get("profiles"), list)
            or not all(isinstance(p, dict) and isinstance(p.get("id"), str) for p in data["profiles"])):
        return None
    return data


def _fetch(root: Path, api_url: str, client_factory) -> dict:
    """调用比特全部窗口列表并原子写入缓存；比特不可用时抛 BitBrowserError。"""
    profiles = client_factory(api_url, timeout=LIST_TIMEOUT).all_profiles()
    data = {"api_url": api_url, "fetched_at": time.time(),
            "profiles": [{"id": p.profile_id, "name": p.name, "group": p.group_name, "seq": p.seq}
                         for p in profiles]}
    atomic_json(root / CACHE_FILE, data)
    return data


def list_windows(root: Path, raw: dict, client_factory=BitBrowserClient, refresh: bool = False) -> dict:
    """列出比特全部窗口及勾选状态，比特不可用时返回原因而不报错。

    比特列表接口常要十几秒：默认直接用缓存，没有缓存或 refresh（界面点“刷新列表”）才访问比特；
    刷新失败时仍显示上次缓存并附原因。勾选状态与绑定账号每次从本地文件现算。"""
    selected = load_selection(root)
    api_url = bitbrowser_api_url(raw)
    result = {"selected": selected, "profiles": [], "error": "", "fetched_at": 0}
    cache = _load_cache(root, api_url)
    if refresh or cache is None:
        try:
            cache = _fetch(root, api_url, client_factory)
        except BitBrowserError as exc:
            result["error"] = plain_failure(exc, LIST_FAILED)
            if cache is None:
                return result
    bound = bound_profiles(root)
    result["fetched_at"] = cache["fetched_at"]
    result["profiles"] = [{"id": p["id"], "name": p.get("name", ""), "group": p.get("group", ""),
                           "seq": p.get("seq"), "selected": p["id"] in selected,
                           "account": bound.get(p["id"], "")}
                          for p in cache["profiles"]]
    return result


def bound_window_seqs(root: Path, raw: dict, account_keys: list[str]) -> dict[str, int]:
    """沿用监控窗口按 ID 绑定的账号，序号不明确时禁止按昵称或账号编号推断。"""
    if (not isinstance(account_keys, list) or not 1 <= len(account_keys) <= MAX_PROFILES
            or not all(isinstance(k, str) and k.strip() for k in account_keys)
            or len(set(account_keys)) != len(account_keys)):
        raise ValueError("请在左侧选择闲鱼账号，不能重复选择")
    windows = list_windows(root, raw)
    if windows["error"]:
        raise ValueError(windows["error"])
    profiles = windows["profiles"]
    counts = Counter(p["seq"] for p in profiles if type(p["seq"]) is int)
    by_account = {}
    for profile in profiles:
        if profile["id"] and profile["account"]:
            by_account.setdefault(profile["account"], []).append(profile["seq"])
    result = {}
    for index, key in enumerate(account_keys, 1):
        matches = by_account.get(key, [])
        if not matches:
            raise ValueError(f"所选第 {index} 家店铺未绑定比特窗口或窗口已失效，请在监控窗口刷新列表并核对绑定")
        seq = matches[0]
        if len(matches) != 1 or type(seq) is not int or not 0 < seq < 2**53 or counts[seq] != 1:
            raise ValueError(f"所选第 {index} 家店铺的比特窗口序号缺失或重复，请在监控窗口刷新列表并核对序号")
        result[key] = seq
    return result


def update_selection(root: Path, raw: dict, profile_ids, client_factory=BitBrowserClient) -> dict:
    """按窗口列表缓存核对勾选的窗口，不再实时拉取；窗口若已在比特删除，启动同步时跳过并提示。"""
    ids = _validate(profile_ids)
    if ids:
        api_url = bitbrowser_api_url(raw)
        cache = _load_cache(root, api_url)
        if cache is None:
            try:
                cache = _fetch(root, api_url, client_factory)
            except BitBrowserError as exc:
                raise ValueError(f"无法核对比特窗口：{plain_failure(exc, LIST_FAILED)}") from exc
        if not set(ids) <= {p["id"] for p in cache["profiles"]}:
            raise ValueError("部分勾选的窗口已不存在，请刷新列表后重新勾选")
    save_selection(root, ids)
    return list_windows(root, raw, client_factory)
