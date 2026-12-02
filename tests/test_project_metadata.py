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
