"""单文件 EXE 入口：子进程、自带 node 与命令转发。"""

import sys
from pathlib import Path

import pytest

from goofish_bridge import launcher

PROJECT = Path(__file__).resolve().parents[1]


def test_child_process_has_stderr_before_freeze_support(monkeypatch):
    # 窗口程序的子进程在 freeze_support 内运行；异常退出时 multiprocessing 会写 stderr，
    # 为 None 会再抛 AttributeError 并弹出报错框。
    seen = {}

    def child_takes_over():
        seen["stdout"], seen["stderr"] = sys.stdout, sys.stderr
        raise SystemExit(1)

    monkeypatch.setattr(launcher, "FROZEN", True)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(launcher.multiprocessing, "freeze_support", child_takes_over)
    try:
        with pytest.raises(SystemExit):
            launcher.main()
        assert seen["stderr"] is not None and seen["stdout"] is not None
        seen["stderr"].write("Process goofish-A1:\n")
    finally:
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.close()
