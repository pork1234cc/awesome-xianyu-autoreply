"""删除账号：只在消息桥停止时执行，比特浏览器里的窗口本身不动。

账号目录整体移到 accounts/_deleted/编号-时间，原位置先留 deleted.json 删除标记占住编号；
业务库删除账号行及会话、决策、发货记录、该账号的规则和商品资料后，移除标记目录，编号可复用。
同时从监控勾选与商品同步勾选里移除，账号日志移入备份目录。中途中断时标记目录留着，
再次删除或下次启动消息桥（clear_deleted）补完。
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path

from goofish_bridge import monitor_selection, ui_prefs
from goofish_bridge.account import account_lock, instance_lock
from goofish_bridge.config import TOMBSTONE, AccountPaths

DELETED_DIR = "_deleted"


def _unselect(root: Path, profile_id: str) -> None:
    try:
        selected = monitor_selection.load_selection(root)
    except ValueError:
        # 勾选记录损坏时不改动，启动时会提示本人重新勾选。
        return
    if profile_id in selected:
        monitor_selection.save_selection(root, [i for i in selected if i != profile_id])


def _retire_directory(root: Path, paths: AccountPaths, database, now) -> tuple[str, str]:
    """移走账号目录并留下删除标记，移除监控勾选；返回账号名和移入位置。"""
    metadata = paths.file("account.json")
    account = json.loads(metadata.read_text(encoding="utf-8")) if metadata.exists() else {}
    moved_to = ""
    if paths.directory.exists():
        try:
            with account_lock(paths):
                pass
        except RuntimeError as exc:
            raise ValueError("该账号有登录或验证进程正在运行，请先关闭后再删除") from exc
        target = root / "accounts" / DELETED_DIR / f"{paths.key}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}"
        target.parent.mkdir(parents=True, exist_ok=True)
        # 同盘重命名，失败时原目录保持不动；不用复制方式，避免只搬走一部分凭据。
        os.rename(paths.directory, target)
        moved_to = target.relative_to(root).as_posix()
    paths.directory.mkdir(parents=True, exist_ok=True)
    name = account.get("name") or (database or {}).get("name") or paths.key
    paths.file(TOMBSTONE).write_text(json.dumps(
        {"key": paths.key, "name": name, "deleted_at": now, "moved_to": moved_to}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    if account.get("bitbrowser_profile_id"):
        _unselect(root, account["bitbrowser_profile_id"])
    return name, moved_to


def _release_key(root: Path, paths: AccountPaths) -> None:
    """业务库已删除后：账号日志移入备份目录，从商品同步勾选去掉编号，移除删除标记目录，编号可复用。"""
    try:
        moved_to = json.loads(paths.file(TOMBSTONE).read_text(encoding="utf-8")).get("moved_to") or ""
    except (OSError, ValueError):
        moved_to = ""
    target = root / moved_to if moved_to else None
    if target and target.is_dir():
        for log in (root / "logs").glob(f"worker-{paths.key}.log*"):
            with contextlib.suppress(OSError):
                os.replace(log, target / log.name)
    synced = ui_prefs.load(root).get("syncAccounts")
    if synced and paths.key in synced:
        ui_prefs.save(root, "syncAccounts", [k for k in synced if k != paths.key])
    paths.file(TOMBSTONE).unlink(missing_ok=True)
    # 只删空目录；目录里另有文件时保留，编号继续占用。
    with contextlib.suppress(OSError):
        paths.directory.rmdir()


def clear_deleted(root: Path, store) -> None:
    """补完中断的删除：只剩删除标记的编号目录，先删业务库账号再释放编号；调用方持有单实例锁。"""
    for marker in (root / "accounts").glob(f"A*/{TOMBSTONE}"):
        paths = AccountPaths(root, marker.parent.name)
        if paths.file("account.json").exists():
            continue
        with contextlib.suppress(ValueError):
            store.delete_account(paths.key)
        _release_key(root, paths)


def delete_account(root: Path, store, key: str, now=None) -> dict:
    paths = AccountPaths(root, key)
    now = time.time() if now is None else now
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(instance_lock(root))
        except RuntimeError as exc:
            raise ValueError("服务正在运行或正在同步账号，请先停止服务再删除") from exc
        try:
            database = store.account(key)
        except ValueError:
            database = None
        tombstoned = paths.file(TOMBSTONE).exists()
        if database is None and not tombstoned and not paths.file("account.json").exists():
            raise ValueError("账号不存在")
        if tombstoned:
            # 上次已移走目录但没删完，这次只补完。
            name, moved_to = (database or {}).get("name") or key, ""
        else:
            name, moved_to = _retire_directory(root, paths, database, now)
        result = {"name": name, "moved_to": moved_to, "cancelled_replies": 0, "cancelled_shipments": 0}
        if database:
            result |= store.delete_account(key, now)
        _release_key(root, paths)
        return result
