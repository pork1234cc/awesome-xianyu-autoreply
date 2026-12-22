"""配置和账号目录：参数来自内置默认值（defaults.py）与数据目录的 .env。

实例目录（EXE 所在目录或源码项目根）下只放程序；账号、数据库、日志与 .env 都在其下的 data 目录，
所有相对路径均相对于数据目录。
"""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from goofish_bridge.defaults import DEFAULTS
from goofish_bridge.lifecycle import atomic_json


@dataclass(frozen=True)
class AccountPaths:
    root: Path
    key: str

    def __post_init__(self):
        if not isinstance(self.key, str) or not re.fullmatch(r"A[1-9][0-9]*", self.key):
            raise ValueError("账号编号必须为 A 加正整数，例如 A1、A5")

    @property
    def directory(self) -> Path:
        return self.root / "accounts" / self.key

    def file(self, name: str) -> Path:
        if Path(name).name != name:
            raise ValueError("账号文件名不允许包含目录")
        return self.directory / name


DATA_DIR = "data"


def data_root(instance: Path) -> Path:
    """实例目录下的数据目录。"""
    return instance / DATA_DIR


_ACCOUNT_DIR = re.compile(r"A[1-9][0-9]*")
# 删除账号过程中占住原编号目录的标记（见 account_admin）：该编号不当作账号，删完即移除，编号可复用。
TOMBSTONE = "deleted.json"


def write_account_metadata(paths: AccountPaths, account: dict) -> None:
    """原子写入 accounts/编号/account.json；内容未变时不改写。"""
    metadata = paths.file("account.json")
    if metadata.exists() and metadata.read_text(encoding="utf-8") == json.dumps(account, ensure_ascii=False, indent=2):
        return
    atomic_json(metadata, account)


def _validate_account(root: Path, account: dict) -> None:
    paths = AccountPaths(root, account.get("key"))
    if not isinstance(account.get("expected_uid", ""), str):
        raise ValueError("expected_uid 必须使用引号保存为字符串")
    actual = (root / str(account.get("data_dir", ""))).resolve()
    if actual != paths.directory.resolve():
        raise ValueError("每个账号必须使用数据目录内独立 accounts/编号 目录")
    if not actual.is_relative_to(root):
        raise ValueError("账号目录不允许通过链接指向项目之外")


def load_accounts(root: Path) -> list[dict]:
    """账号只来自 accounts/A*/account.json（比特同步时写入），按编号排序。"""
    accounts = []
    directories = [p for p in (root / "accounts").glob("A*/account.json") if _ACCOUNT_DIR.fullmatch(p.parent.name)]
    for metadata in sorted(directories, key=lambda p: int(p.parent.name[1:])):
        account = json.loads(metadata.read_text(encoding="utf-8"))
        if not isinstance(account, dict) or account.get("key") != metadata.parent.name:
            raise ValueError("账号记录与目录编号不一致")
        _validate_account(root, account)
        accounts.append(account)
    return accounts


def reply_ttl(raw) -> float:
    """回复任务过期秒数（bridge.reply_ttl_seconds，默认 600）。"""
    return (raw.get("bridge") or {}).get("reply_ttl_seconds", 600)


FEISHU_ENABLED_ENV = "FEISHU_ENABLED"


def feishu_enabled(raw) -> bool:
    """飞书开关：.env 的 FEISHU_ENABLED（界面设置页写入）优先；其次内置的 feishu.enabled（默认关闭），
    未写 feishu 段或未写 enabled 时视为开启。"""
    enabled = (raw.get("feishu") or {}).get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("feishu.enabled 需为 true 或 false")
    value = os.getenv(FEISHU_ENABLED_ENV, "").strip().lower()
    if not value:
        return enabled
    if value not in {"true", "false"}:
        raise ValueError(f"{FEISHU_ENABLED_ENV} 需为 true 或 false")
    return value == "true"


DEFAULT_BITBROWSER_API_URL = "http://127.0.0.1:54345"
BITBROWSER_API_URL_ENV = "BITBROWSER_API_URL"


def bitbrowser_api_url(raw) -> str:
    """比特 Local API 地址：.env 的 BITBROWSER_API_URL（界面设置页写入）优先，其次内置参数，最后默认端口。"""
    configured = (raw.get("bitbrowser") or {}).get("api_url")
    return (os.getenv(BITBROWSER_API_URL_ENV, "").strip() or str(configured or "").strip()
            or DEFAULT_BITBROWSER_API_URL)


SYNC_CONCURRENCY_ENV = "BITBROWSER_SYNC_CONCURRENCY"
DEFAULT_SYNC_CONCURRENCY = 3
MAX_SYNC_CONCURRENCY = 10


def bitbrowser_sync_concurrency() -> int:
    """启动同步时并行读取窗口凭据的数量：.env 的 BITBROWSER_SYNC_CONCURRENCY（界面设置页写入），非法值用默认。"""
    try:
        value = int(os.getenv(SYNC_CONCURRENCY_ENV, "").strip())
    except ValueError:
        return DEFAULT_SYNC_CONCURRENCY
    return value if 1 <= value <= MAX_SYNC_CONCURRENCY else DEFAULT_SYNC_CONCURRENCY


@dataclass(frozen=True)
class Config:
    root: Path
    raw: dict

    @classmethod
    def load(cls, root: Path) -> Config:
        """root 为数据目录；参数取内置默认值，账号取 accounts/A*/account.json，再读取数据目录的 .env。"""
        root = root.resolve()
        raw = copy.deepcopy(DEFAULTS)
        accounts = raw["accounts"] = load_accounts(root)
        uids = [a["expected_uid"] for a in accounts
                if a.get("expected_uid") and not a["expected_uid"].startswith("<")]
        if len(set(uids)) != len(uids):
            raise ValueError("不同账号不能绑定同一 UID")
        load_dotenv(root / ".env", override=False, encoding="utf-8")
        # .env 的开关优先于内置值，须在读取 .env 之后校验。
        feishu_enabled(raw)
        return cls(root, raw)

    @property
    def instance(self) -> Path:
        """实例目录：数据目录的上一级，管理脚本与界面单实例锁按它运行。"""
        return self.root.parent

    def account(self, key: str) -> dict:
        AccountPaths(self.root, key)
        return next(a for a in self.raw["accounts"] if a["key"] == key)

    def initialize_directories(self) -> None:
        for account in self.raw["accounts"]:
            AccountPaths(self.root, account["key"]).directory.mkdir(parents=True, exist_ok=True)
        (self.root / "logs").mkdir(parents=True, exist_ok=True)
