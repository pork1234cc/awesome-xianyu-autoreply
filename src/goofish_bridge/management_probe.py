"""实例解释器内的只读配置检查；stdout 仅输出脱敏 JSON。"""

from __future__ import annotations

import importlib.metadata
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

from dotenv import dotenv_values

from goofish_bridge.config import Config, data_root, feishu_enabled
from goofish_bridge.monitor_selection import load_selection
from goofish_bridge.store import SCHEMA_VERSION

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass


def inspect(root: Path) -> dict:
    """root 为实例目录；账号、数据库与 .env 在其下的数据目录。"""
    data = data_root(root)
    # 已有 .env 明确优先，防止 Agent 的另一个实例环境变量串入。
    for key, value in dotenv_values(data / ".env", encoding="utf-8").items():
        os.environ[key] = value or ""
    config = Config.load(data)
    feishu = feishu_enabled(config.raw)
    # 单文件 EXE 自带运行环境，不要求实例 .venv。
    frozen = bool(getattr(sys, "frozen", False))
    checks = {"environment": frozen or Path(sys.prefix).resolve() == (root / ".venv").resolve(),
              "node": bool(shutil.which("node"))}
    # 飞书关闭时不要求飞书 SDK、凭据和绑定，只用本地界面与自动回复。
    packages = ("requests", "websockets", "lark-oapi", "playwright", "pillow") if feishu else (
        "requests", "websockets", "playwright", "pillow")
    for package in packages:
        try:
            importlib.metadata.version(package)
            checks[package] = True
        except importlib.metadata.PackageNotFoundError:
            checks[package] = False
    for field in ("app_id_env", "app_secret_env", "allowed_open_id_env") if feishu else ():
        checks[field] = bool(os.getenv(config.raw["feishu"][field]))
    accounts = config.raw["accounts"]
    checks["accounts"] = bool(accounts)
    checks["account_bindings"] = bool(accounts) and all(
        (data / "accounts" / a["key"] / "binding.json").is_file()
        and (data / "accounts" / a["key"] / "cookies.json").is_file() for a in accounts)
    # 未勾选监控窗口时不监控任何账号；勾选记录损坏同样视为未勾选。
    try:
        checks["monitored_windows"] = bool(load_selection(data))
    except ValueError:
        checks["monitored_windows"] = False
    if feishu:
        checks["feishu_binding"] = (data / "feishu-binding.json").is_file()
    database = (data / config.raw["app"]["database"]).resolve()
    if not database.is_relative_to(data.resolve()):
        raise ValueError("业务数据库必须在数据目录内")
    queue, database_accounts, schema = None, [], None
    if database.is_file():
        with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=2) as db:
            schema = db.execute("PRAGMA user_version").fetchone()[0]
            if schema == SCHEMA_VERSION:
                queue = dict(db.execute("SELECT state,count(*) FROM reply_tasks GROUP BY state"))
                database_accounts = [{"key": k, "state": s} for k, s in db.execute(
                    "SELECT account_key,state FROM accounts ORDER BY account_key")]
            else:
                checks["database_schema"] = False
    return {"checks": checks, "feishu_enabled": feishu, "queue": queue,
            "database_accounts": database_accounts,
            "database": str(database.relative_to(root.resolve())), "database_schema": schema,
            "configured_accounts": [a["key"] for a in accounts]}


def main():
    root = Path(sys.argv[1]).resolve()
    if "--run" in sys.argv[2:]:
        # 启动与探针使用相同的实例 .env 优先级。
        for key, value in dotenv_values(data_root(root) / ".env", encoding="utf-8").items():
            os.environ[key] = value or ""
        from goofish_bridge.__main__ import main as bridge_main
        sys.argv = [sys.argv[0], "--data", str(data_root(root)), "run"]
        raise SystemExit(bridge_main())
    try:
        result = inspect(root)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        result = {"checks": {"configuration": False}, "queue": None,
                  "database_accounts": [], "database_schema": None}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
