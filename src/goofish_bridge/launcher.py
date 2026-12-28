"""单文件 EXE 入口：双击打开桌面界面；带参数时转给原有命令。

界面启停消息桥、管理探针和账号子进程都复用同一个 EXE：
- `-m 模块 参数...` 等同 `python -m`，供管理脚本调用探针与消息桥；
- `-c 代码` 等同 `python -c`；
- `--bridge-control 操作 ...` 运行 scripts/bridge_control.py；
- 其他参数交给 `python -m goofish_bridge`。
"""

from __future__ import annotations

import multiprocessing
import os
import runpy
import sys
from pathlib import Path

from goofish_bridge import APP_NAME

FROZEN = bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """实例目录：打包后为 EXE 同目录，源码运行时为项目根；运行数据都在其下的 data（见 config.data_root）。"""
    if FROZEN:
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resource_root() -> Path:
    """随程序分发的只读资源（自带 node.exe 等）。"""
    return Path(getattr(sys, "_MEIPASS", app_root()))


def use_bundled_node() -> None:
    """签名依赖 Node.js；用 Playwright 驱动自带的 node.exe，使用者无需另装。"""
    driver = resource_root() / "playwright" / "driver"
    if (driver / "node.exe").is_file():
        os.environ["PATH"] = str(driver) + os.pathsep + os.environ.get("PATH", "")


def show_error(message: str) -> None:
    """窗口程序没有控制台，用系统对话框提示错误。"""
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)
    except (AttributeError, OSError):
        print(message, file=sys.stderr)


def run_desktop(root: Path) -> int:
    import io

    from goofish_bridge.__main__ import main as bridge_main
    from goofish_bridge.config import data_root
    from goofish_bridge.desktop import claim_instance

    # 界面已打开（含藏在托盘）时只唤醒它，不另开窗口。
    try:
        if not claim_instance(root):
            return 0
    except OSError as exc:
        show_error(f"界面实例锁创建失败：{exc}")
        return 2
    errors = io.StringIO()
    previous = sys.stderr
    sys.stderr = errors
    try:
        sys.argv = [sys.argv[0], "--data", str(data_root(root)), "desktop"]
        code = bridge_main()
    except (ValueError, OSError) as exc:
        print(f"启动失败：{exc}", file=errors)
        code = 2
    finally:
        sys.stderr = previous
    if code:
        show_error(errors.getvalue().strip() or f"界面异常退出（代码 {code}）")
    return code


def main() -> int:
    if FROZEN:
        # 窗口程序双击启动时没有标准输出，避免第三方库写入时报错。
        # 须在 freeze_support 之前：子进程异常退出时 multiprocessing 会写 stderr。
        # 进程级替身，随进程退出关闭。
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    # 多进程子进程在这里接管并退出，必须先于其他逻辑执行。
    multiprocessing.freeze_support()
    root = app_root()
    if FROZEN:
        use_bundled_node()
        os.chdir(root)
    else:
        sys.path.insert(0, str(root / "scripts"))
    args = sys.argv[1:]
    if not args:
        return run_desktop(root)
    if args[0] == "-m" and len(args) > 1:
        sys.argv = [sys.argv[0], *args[2:]]
        runpy.run_module(args[1], run_name="__main__", alter_sys=True)
        return 0
    if args[0] == "-c" and len(args) > 1:
        sys.argv = ["-c", *args[2:]]
        exec(compile(args[1], "<string>", "exec"), {"__name__": "__main__"})
        return 0
    if args[0] == "--bridge-control":
        import bridge_control

        return bridge_control.main(args[1:])
    from goofish_bridge.__main__ import main as bridge_main

    return bridge_main()


if __name__ == "__main__":
    raise SystemExit(main())
