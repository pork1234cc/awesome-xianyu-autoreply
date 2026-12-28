"""构建 Windows 单文件桌面程序，在独立目录中自检后交付。"""

from __future__ import annotations

import os
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from pathlib import Path

from goofish_bridge import APP_NAME

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "scripts/XianyuWorkbench.spec"


def build(output: Path) -> Path:
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--distpath", str(output), str(SPEC),
    ], cwd=ROOT, check=True)
    return output / f"{APP_NAME}.exe"


def verify(exe: Path) -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    # 使用现有 -c 入口，在打包环境中验证，禁止借用本机 Node.js。
    env = os.environ.copy()
    env["PATH"] = str(Path(env["SYSTEMROOT"]) / "System32")
    env.pop("PYTHONPATH", None)
    env.pop("PLAYWRIGHT_NODEJS_PATH", None)
    script = (ROOT / "scripts/smoke_windows.py").read_text(encoding="utf-8")
    result = subprocess.run([exe, "-c", script, version], cwd=exe.parent, env=env,
                            capture_output=True, encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise SystemExit(f"EXE 自检失败，退出码 {result.returncode}：{result.stderr}")


def main() -> None:
    if sysconfig.get_platform() != "win-amd64":
        raise SystemExit("请使用 Windows x64 的 Python 3.11 或更高版本打包")
    (ROOT / "build").mkdir(exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=ROOT / "build", prefix="windows-"))
    exe = build(staging)
    verify(exe)
    target = ROOT / "dist" / exe.name
    target.parent.mkdir(exist_ok=True)
    if target.exists():
        # 旧包可能正在运行，隔离新包并保持 EXE 原名。
        target = target.parent / staging.name / exe.name
        target.parent.mkdir()
    exe.rename(target)
    print(f"打包及自检通过：{target}")


if __name__ == "__main__":
    main()
