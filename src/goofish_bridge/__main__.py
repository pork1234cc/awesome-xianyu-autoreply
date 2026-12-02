"""Windows 命令入口；阶段 0 验证完成前不开放常驻转发。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sqlite3
import sys
import time
from importlib.metadata import version
from pathlib import Path

from goofish_bridge.config import AccountPaths, Config, feishu_enabled
from goofish_bridge.lifecycle import configure_file_log

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass


def doctor(config: Config) -> int:
    checks = []
    feishu_on = feishu_enabled(config.raw)
    for name in ("requests", "websockets", "lark-oapi", "playwright") if feishu_on else (
            "requests", "websockets", "playwright"):
        checks.append({"检查": name, "版本": version(name), "通过": True})
    checks.append({"检查": "Node.js", "通过": bool(shutil.which("node"))})
    checks.append({"检查": "项目虚拟环境", "通过": Path(sys.prefix) == config.root / ".venv"})
    for account in config.raw["accounts"]:
        paths = AccountPaths(config.root, account["key"])
        checks.append({"检查": f"{paths.key} 凭据与人工绑定",
                       "通过": paths.file("cookies.json").exists()
                       and paths.file("binding.json").exists()})
    if not feishu_on:
        checks.append({"检查": "飞书", "通过": True, "说明": "已关闭"})
    else:
        feishu = config.raw["feishu"]
        for field in ("app_id_env", "app_secret_env", "allowed_open_id_env"):
            checks.append({"检查": f"环境变量 {feishu[field]}", "通过": bool(os.getenv(feishu[field]))})
    print(json.dumps({"阶段": "MVP 开发版；本地准备检查不代表完整运行验收", "检查结果": checks},
                     ensure_ascii=False, indent=2))
    return 0 if all(item["通过"] for item in checks) else 2


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="闲鱼飞书消息桥：阶段 0 验证工具")
    root.add_argument("--data", type=Path, default=Path("data"), help="数据目录（账号、数据库、日志与 .env 所在处）")
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="本地检查，不向客户发送消息")
    sub.add_parser("status", help="显示本地准备状态")
    sub.add_parser("sync-accounts", help="读取比特闲鱼分组，去重并补建本地账号")
    for name in ("probe-watch", "probe-history", "probe-roundtrip", "probe-route"):
        probe = sub.add_parser(name, help="单账号真实协议验证")
        probe.add_argument("--account", required=True)
        probe.add_argument("--seconds", type=int, default=60)
        if name in {"probe-history", "probe-roundtrip"}:
            probe.add_argument("--cid", required=True)
        if name == "probe-route":
            probe.add_argument("--marker", required=True)
        if name == "probe-history":
            probe.add_argument("--compare-message-id", default="")
            probe.add_argument("--compare-source-time", default="")
        if name == "probe-roundtrip":
            probe.add_argument("--customer-uid", required=True)
            probe.add_argument("--text", required=True)
            probe.add_argument("--confirm-test-target", action="store_true", required=True,
                               help="确认目标为本人控制的测试客户和已有会话")
    export = sub.add_parser("export-samples", help="导出脱敏协议结构，不导出发送目标")
    export.add_argument("--output", type=Path, required=True)
    for name in ("bind-feishu", "probe-feishu"):
        feishu = sub.add_parser(name, help="验证飞书本人私聊与直接引用事件")
        feishu.add_argument("--seconds", type=int, default=180)
    sub.add_parser("feishu-test-message", help="向已确认的本人私聊发送一条固定引用验证消息")
    runtime = sub.add_parser("run", help="启动已绑定账号的双向消息桥")
    runtime.add_argument("--accounts", nargs="+", help="默认同步后启动全部已绑定账号")
    runtime.add_argument("--test-customer-uid", help="只接收/发送指定测试客户，使用独立测试数据库")
    runtime.add_argument("--duration", type=int, help="运行指定秒数后安全退出")
    sub.add_parser("stop", help="请求正在运行的消息桥安全退出")
    desktop = sub.add_parser("desktop", help="打开本地桌面界面（自动回复规则、会话与启停）")
    desktop.add_argument("--browser", action="store_true", help="用系统浏览器代替桌面窗口")
    desktop.add_argument("--port", type=int, default=0, help="本地端口，默认随机")
    return root


def probe(config: Config, args) -> int:
    from goofish_bridge.account import account_lock, initialize_account, load_session
    from goofish_bridge.goofish_adapter import (
        capture_test_route,
        probe_history,
        probe_roundtrip,
        probe_watch,
    )
    from goofish_bridge.probe_store import ProbeStore

    if not 1 <= args.seconds <= 600:
        raise ValueError("观察时间必须在 1～600 秒之间")
    paths = initialize_account(config, args.account)
    with account_lock(paths):
        store = ProbeStore(config.root)
        session = None
        try:
            store.recover_account(args.account)
            session = load_session(config, paths)
            if args.command == "probe-route":
                result = asyncio.run(capture_test_route(session, store, args.marker, args.seconds))
            elif args.command == "probe-watch":
                result = asyncio.run(probe_watch(session, store, args.seconds))
            elif args.command == "probe-history":
                result = asyncio.run(probe_history(
                    session, store, args.cid, timeout=min(args.seconds, 60),
                    compare_message_id=args.compare_message_id,
                    compare_source_time=args.compare_source_time,
                ))
            else:
                result = asyncio.run(probe_roundtrip(session, store, args.account, args.cid,
                                                    args.customer_uid, args.text, args.seconds))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        finally:
            if session:
                session.http.close()
            store.close()


def main() -> int:
    args = parser().parse_args()
    from loguru import logger

    # 上游异常可能包含认证 URL 或原始包；诊断工具不启用这些日志。
    logger.disable("goofish_cli")
    try:
        config = Config.load(args.data)
        if args.command == "sync-accounts":
            from goofish_bridge.supervisor import synchronize

            config = synchronize(config)
            print(f"同步完成，本地账号共 {len(config.raw['accounts'])} 个。")
            return 0
        if args.command == "doctor":
            return doctor(config)
        if args.command == "status":
            database = (config.root / config.raw["app"]["database"]).resolve()
            if not database.exists():
                print("正式业务库尚未初始化。")
                return doctor(config)
            with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as db:
                for row in db.execute("SELECT account_key,state,error FROM accounts ORDER BY account_key"):
                    print(f"{row[0]}：{row[1]} {row[2]}")
                counts = dict(db.execute("SELECT state,count(*) FROM reply_tasks GROUP BY state"))
                print(json.dumps(counts, ensure_ascii=False))
            return 0
        if args.command == "stop":
            stop_path = config.root / "stop.request"
            stop_path.parent.mkdir(parents=True, exist_ok=True)
            stop_path.write_text(str(time.time()), encoding="utf-8")
            print("已请求消息桥安全退出。")
            return 0
        if args.command == "run":
            from goofish_bridge.supervisor import run

            handler = configure_file_log(config.root, "bridge.log")
            bridge_logger = logging.getLogger("goofish_bridge")
            if args.duration is not None and not 1 <= args.duration <= 86400:
                raise ValueError("运行时长应在 1～86400 秒之间")
            if args.accounts is not None and len(set(args.accounts)) != len(args.accounts):
                raise ValueError("启动账号不能重复")
            bridge_logger.info("启动账号：%s", ",".join(args.accounts) if args.accounts else "自动同步全部账号")
            try:
                return run(config, args.accounts,
                           test_customer=args.test_customer_uid, duration=args.duration) or 0
            finally:
                bridge_logger.info("主进程退出")
                handler.close()
                bridge_logger.removeHandler(handler)
        if args.command == "desktop":
            from goofish_bridge.desktop import run_desktop

            if not 0 <= args.port <= 65535:
                raise ValueError("端口必须在 0～65535 之间")
            return run_desktop(config, browser=args.browser, port=args.port)
        if args.command in {"bind-feishu", "probe-feishu", "feishu-test-message"}:
            if not feishu_enabled(config.raw):
                print("飞书已关闭，如需使用请先在界面“系统设置 → 飞书”开启。")
                return 2
            from goofish_bridge.feishu_adapter import (
                bind_feishu,
                load_binding,
                probe_events,
                send_test_message,
            )
            from goofish_bridge.probe_store import ProbeStore

            if args.command == "feishu-test-message":
                print(json.dumps(send_test_message(config), ensure_ascii=False, indent=2))
                return 0
            if not 1 <= args.seconds <= 600:
                raise ValueError("飞书验证时间必须在 1～600 秒之间")
            if args.command == "bind-feishu":
                bind_feishu(config, args.seconds)
                return 0
            store = ProbeStore(config.root)
            try:
                events = asyncio.run(probe_events(config, store, args.seconds, load_binding(config)))
                print(json.dumps(events, ensure_ascii=False, indent=2))
            finally:
                store.close()
            return 0
        if args.command.startswith("probe-"):
            return probe(config, args)
        if args.command == "export-samples":
            from goofish_bridge.probe_store import ProbeStore

            store = ProbeStore(config.root)
            try:
                store.export(args.output)
            finally:
                store.close()
            print("已导出脱敏结构；这些样本不代表真实业务验收已完成。")
            return 0
        print("未知命令。")
        return 2
    except (ValueError, RuntimeError, NotImplementedError, FileNotFoundError, TimeoutError) as exc:
        print(f"操作停止：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已安全退出。")
        return 130
    except Exception as exc:
        # 不输出潜在包含凭据的第三方异常正文。
        print(f"操作停止：{type(exc).__name__}；请检查本地环境或重新人工登录。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
