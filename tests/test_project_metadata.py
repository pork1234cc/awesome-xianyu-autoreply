"""验证安装入口及消息桥资源完整。"""
from __future__ import annotations

import importlib
import tomllib
from pathlib import Path


def test_distribution_entrypoints_import():
    root = Path(__file__).resolve().parents[1]
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    # 终端命令已移除，产品只有桌面 EXE 与 python -m goofish_bridge 入口。
    assert "scripts" not in metadata["project"]
    assert hasattr(importlib.import_module("goofish_bridge.__main__"), "main")
    for package in metadata["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]:
        assert (root / package).is_dir()
    assert (root / "src/goofish_cli/static/goofish_js_version_2.js").is_file()


def test_version_has_single_source():
    """版本号只在 pyproject 维护：包与界面标题都与之一致。"""
    import re

    import goofish_bridge

    root = Path(__file__).resolve().parents[1]
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert goofish_bridge.__version__ == version
    index = (root / "src/goofish_bridge/static/index.html").read_text(encoding="utf-8")
    assert "__VERSION__" in index and not re.search(r"V\d+\.\d+\.\d+", index)


def test_repeated_windows_build_preserves_name_and_previous_exe(tmp_path, monkeypatch):
    """连续打包都使用产品名，保留前一次的文件。"""
    from scripts import build_windows

    monkeypatch.setattr(build_windows, "ROOT", tmp_path)
    monkeypatch.setattr(build_windows.sysconfig, "get_platform", lambda: "win-amd64")
    monkeypatch.setattr(build_windows, "verify", lambda exe: None)
    builds = iter([b"first", b"second"])

    def fake_pyinstaller(command, **kwargs):
        output = Path(command[command.index("--distpath") + 1])
        (output / "闲鱼工作台.exe").write_bytes(next(builds))

    monkeypatch.setattr(build_windows.subprocess, "run", fake_pyinstaller)
    build_windows.main()
    build_windows.main()
    dist = tmp_path / "dist"
    assert (dist / "闲鱼工作台.exe").read_bytes() == b"first"
    assert [exe.read_bytes() for exe in dist.glob("*/闲鱼工作台.exe")] == [b"second"]
