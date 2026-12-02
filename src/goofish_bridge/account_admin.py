"""删除账号：只在消息桥停止时执行，比特浏览器里的窗口本身不动。

账号目录整体移到 accounts/_deleted/编号-时间，原位置只留 deleted.json 删除标记：
程序不再把它当作账号，比特同步分配新编号时会跳过它，login 也拒绝复用。
同时从监控勾选里移除对应窗口；业务库保留账号行作删除标记，会话、决策、发货记录及该账号的规则和商品资料一并删除。
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path

from goofish_bridge import monitor_selection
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
        if (database and database["deleted_at"]) or (tombstoned and database is None):
            raise ValueError("账号已删除")
        metadata = paths.file("account.json")
        if database is None and not metadata.exists():
            raise ValueError("账号不存在")
        if tombstoned:
            # 上次已移走目录但业务库标记未完成，这次只补完标记。
            name, moved_to = database["name"], ""
        else:
            name, moved_to = _retire_directory(root, paths, database, now)
        result = {"name": name, "moved_to": moved_to, "cancelled_replies": 0, "cancelled_shipments": 0}
        if database:
            result |= store.delete_account(key, now)
        return result
