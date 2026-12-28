"""Windows 消息桥管理入口（界面启停服务、托盘退出调用）；stdout 一个 JSON，所有等待均有界。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

# 单文件 EXE 中 EXE 本身即解释器，程序所在目录即实例目录；源码运行时为项目根。
FROZEN = bool(getattr(sys, "frozen", False))
APP_ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT / "src"))
from goofish_bridge import APP_NAME  # noqa: E402
from goofish_bridge.config import data_root  # noqa: E402
from goofish_bridge.lifecycle import evidence, file_lock, lock_available  # noqa: E402

EXIT_CODES = {"CONFIG_REQUIRED": 2, "LOGIN_REQUIRED": 2, "ENVIRONMENT_REQUIRED": 2,
              "UNSUPPORTED_PLATFORM": 3, "LOCKED": 4, "TIMEOUT": 5}


class ControlError(Exception):
    def __init__(self, code, action):
        self.code, self.action = code, action
        super().__init__(code)


def result(operation, code="OK", ok=True, **extra):
    return {"schema_version": 1, "operation": operation, "ok": ok, "code": code,
            "warnings": [], "next_action": None, **extra}


def environment(root):
    env = os.environ.copy()
    if not FROZEN:
        venv = root / ".venv"
        env.update(VIRTUAL_ENV=str(venv), UV_PROJECT_ENVIRONMENT=str(venv),
                   PATH=str(venv / "Scripts") + os.pathsep + env.get("PATH", ""))
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    # 不让其他项目的 Python 搜索路径影响本程序。
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    return env


def execute(command, root, timeout=60, env=None):
    try:
        completed = subprocess.run(command, cwd=root, env=env or environment(root),
                                   capture_output=True, encoding="utf-8", errors="replace",
                                   timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise ControlError("TIMEOUT", "命令等待超时；检查实例后重试，不强杀服务") from exc
    if completed.returncode:
        # 外部错误可能带认证地址，不转印 stderr。
        raise ControlError("ENVIRONMENT_REQUIRED", "依赖或配置命令失败，请在本机检查环境")
    return completed.stdout


def interpreter(root):
    if FROZEN:
        return Path(sys.executable)
    python = root / ".venv/Scripts/python.exe"
    if not python.is_file() or not (root / ".venv/pyvenv.cfg").is_file():
        raise ControlError("ENVIRONMENT_REQUIRED", "项目 .venv 缺失或损坏，请先按启动说明安装环境")
    output = execute([str(python), "-c", "import sys,json; print(json.dumps({'prefix':sys.prefix,'version':list(sys.version_info[:2])}))"], root)
    info = json.loads(output)
    if Path(info["prefix"]).resolve() != (root / ".venv").resolve() or info["version"] < [3, 11]:
        raise ControlError("ENVIRONMENT_REQUIRED", "项目解释器路径或 Python 版本不符合要求")
    return python


def probe(root):
    python = interpreter(root)
    return json.loads(execute([str(python), "-m", "goofish_bridge.management_probe", str(root)], root))


def is_project(root):
    if FROZEN:
        return root.resolve() == APP_ROOT
    return (root / "pyproject.toml").is_file() and (root / "src/goofish_bridge/__main__.py").is_file()


def resolve_instance(value):
    """打包版为 EXE 所在目录；源码运行为项目根，或 --instance 指定的项目目录。"""
    root = APP_ROOT
    if value:
        root = Path(value)
        if not root.is_absolute():
            raise ControlError("CONFIG_REQUIRED", "--instance 必须使用绝对路径")
        root = root.resolve()
    if not is_project(root):
        raise ControlError("CONFIG_REQUIRED", "目标不是本程序目录，请检查 --instance")
    return root


def feishu_ready(process):
    """飞书关闭时账号全部在线即就绪；开启时还要求飞书在线。"""
    return process.get("feishu_enabled") is False or bool(process.get("feishu_online"))


def status(root, operation="status"):
    process = evidence(data_root(root))
    locked = not lock_available(data_root(root) / "bridge.lock")
    data = probe(root)
    if process["alive"]:
        code = "RUNNING" if process["heartbeat_fresh"] and process["phase"] == "RUNNING" else "STARTING_OR_UNRESPONSIVE"
        if code == "RUNNING" and (not process["accounts"] or not feishu_ready(process)
                                  or any(a["state"] != "ONLINE" for a in process["accounts"])):
            code = "PARTIAL_READY"
    else:
        code = "LOCKED" if locked or process["children_alive"] else "STOPPED"
    return result(operation, code, process=process,
                  accounts=process["accounts"], queue=data.get("queue"),
                  database_accounts=data.get("database_accounts", []),
                  checks=data.get("checks"), bridge_locked=locked)


def doctor(root):
    state = status(root, "doctor")
    missing = [name for name, passed in state["checks"].items() if not passed]
    if missing:
        code = "LOGIN_REQUIRED" if all(k in {"accounts", "account_bindings", "feishu_binding"} for k in missing) else "CONFIG_REQUIRED"
        action = "补齐检查项：" + "、".join(missing)
        if "monitored_windows" in missing:
            # 未勾选监控窗口时同步不到账号，先引导本人勾选，不进入自动同步。
            action = "请在设置页“监控窗口”勾选要监控的比特窗口并保存"
        state.update(ok=False, code=code, next_action=action)
    return state


def sync_accounts(root):
    """按勾选的比特窗口补建本地账号，与 sync-accounts 命令一致。"""
    python = interpreter(root)
    try:
        execute([str(python), "-m", "goofish_bridge", "--data", str(data_root(root)), "sync-accounts"],
                root, timeout=120)
    except ControlError as exc:
        if exc.code == "TIMEOUT":
            raise
        raise ControlError("LOGIN_REQUIRED", "比特浏览器账号同步失败：确认比特客户端已登录、设置页 Local API 地址正确") from None


def start(root, timeout, wait_accounts=True):
    data = data_root(root)
    current = evidence(data)
    if current["alive"]:
        return result("start", "ALREADY_RUNNING", process=current)
    if current["children_alive"] or not lock_available(data / "bridge.lock"):
        raise ControlError("LOCKED", "存在旧实例或子进程，先核对运行状态")
    check = doctor(root)
    if check.get("code") == "LOGIN_REQUIRED":
        # 新装实例尚无绑定：先按比特分组同步，无需另行手动同步。
        sync_accounts(root)
        check = doctor(root)
        if check.get("code") == "LOGIN_REQUIRED":
            check["next_action"] = "未从比特浏览器同步到可用账号：确认设置页勾选的窗口已登录闲鱼"
    if not check["ok"]:
        check["operation"] = "start"
        return check
    python = interpreter(root)
    logs = data / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    # 只保留最近一次启动的输出，每次覆盖，不随启动次数累积。
    with (logs / "start.stdout.log").open("w", encoding="utf-8") as out, (logs / "start.stderr.log").open("w", encoding="utf-8") as err:
        # 虚拟环境启动器在 DETACHED_PROCESS 下仍可能创建控制台，明确禁止窗口。
        env = environment(root)
        if FROZEN:
            # 消息桥比界面活得久，需自行解压运行资源，不能沿用界面进程退出时会删除的临时目录。
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        child = subprocess.Popen([str(python), "-m", "goofish_bridge.management_probe", str(root), "--run"],
                                 cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = evidence(data)
        if child.poll() is not None:
            raise ControlError("START_FAILED", "进程已退出，请查看本机日志的脱敏错误")
        if current["alive"] and current["heartbeat_fresh"] and current["phase"] == "RUNNING":
            states = [a["state"] for a in current["accounts"]]
            if states and all(s == "ONLINE" for s in states) and feishu_ready(current):
                return result("start", "RUNNING", process=current)
            if any(s in {"AUTH_REQUIRED", "LOGIN_REQUIRED"} for s in states):
                return result("start", "LOGIN_REQUIRED", ok=False, process=current,
                              next_action="检查对应账号实时凭据；浏览器登录有效不代表 Cookie 快照有效")
            if not wait_accounts:
                # 界面启动不等账号全部在线，账号状态由界面轮询逐个显示。
                return result("start", "PARTIAL_READY", process=current,
                              warnings=["主循环已运行，账号正在后台上线"])
        time.sleep(0.25)
    current = evidence(data)
    if current["alive"] and current["heartbeat_fresh"] and current["phase"] == "RUNNING":
        return result("start", "PARTIAL_READY", process=current,
                      warnings=["主循环存活，但飞书或部分账号尚未就绪"])
    raise ControlError("TIMEOUT", "启动未在截止时间内就绪；进程可能仍在初始化，请先查询状态")


def stop(root, timeout):
    data = data_root(root)
    current = evidence(data)
    if not current["alive"]:
        if current["children_alive"] or not lock_available(data / "bridge.lock"):
            raise ControlError("LOCKED", "无法确认旧实例归属，不写停止请求或强杀进程")
        return result("stop", "ALREADY_STOPPED", process=current)
    if current["phase"] == "STARTING":
        raise ControlError("LOCKED", "实例仍在启动同步，待进入主循环再停止")
    # 停止标记是既有协议，不直接给 PID 发信号。
    (data / "stop.request").write_text(str(time.time()), encoding="utf-8")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = evidence(data)
        if not state["alive"] and not state["children_alive"] and lock_available(data / "bridge.lock"):
            return result("stop", "STOPPED", process=state)
        time.sleep(0.25)
    raise ControlError("TIMEOUT", "安全停止超时；保留进程与队列，请检查状态，不自动强杀")


def main(argv=None):
    parser = argparse.ArgumentParser(description=f"{APP_NAME}服务管理")
    parser.add_argument("operation", choices=["doctor", "start", "stop", "restart", "status"])
    parser.add_argument("--instance")
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--no-wait-accounts", action="store_true",
                        help="start/restart 在主循环运行后即返回，不等待账号全部在线")
    args = parser.parse_args(argv)
    try:
        if not 0 < args.timeout <= 600:
            raise ControlError("CONFIG_REQUIRED", "等待时间必须大于 0 且不超过 600 秒")
        if os.name != "nt":
            raise ControlError("UNSUPPORTED_PLATFORM", "需要 Windows 本机运行")
        root = resolve_instance(args.instance)
        if args.operation == "status":
            output = status(root)
        elif args.operation == "doctor":
            output = doctor(root)
        else:
            with file_lock(data_root(root) / ".management.lock"):
                if args.operation == "start":
                    output = start(root, args.timeout, not args.no_wait_accounts)
                elif args.operation == "stop":
                    output = stop(root, args.timeout)
                else:
                    stop(root, args.timeout)
                    output = start(root, args.timeout, not args.no_wait_accounts)
                    output["operation"] = "restart"
    except BlockingIOError:
        output = result(args.operation, "LOCKED", False, next_action="另一操作持有实例锁，稍后重试")
    except ControlError as exc:
        output = result(args.operation, exc.code, False, next_action=exc.action)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        output = result(args.operation, "ERROR", False, next_action="本地资源或元数据异常；检查完整性和实例配置")
    print(json.dumps(output, ensure_ascii=False))
    return 0 if output["ok"] else EXIT_CODES.get(output["code"], 1)


if __name__ == "__main__":
    raise SystemExit(main())
