"""由 build_windows.py 交给打包后的 EXE 执行，不登录账号、不启动消息服务。"""

import json
import shutil
import subprocess
import sys
import traceback
from importlib.metadata import version
from pathlib import Path


def main() -> None:
    import lark_oapi
    import pystray
    import webview
    from playwright.sync_api import sync_playwright

    from goofish_bridge import APP_NAME, __version__, desktop
    from goofish_bridge.web_api import STATIC_DIR
    from goofish_cli.core.sign import generate_sign

    assert sys.frozen and __version__ == sys.argv[1]
    assert Path(sys.executable).name == f"{APP_NAME}.exe"
    assert f"{APP_NAME} V{__version__}" == desktop.APP_TITLE
    bundle = Path(sys._MEIPASS)
    for name in ("data", "accounts", ".env", "logs"):
        assert not (bundle / name).exists(), name
    for name in ("direct_url.json", "uv_build.json", "uv_cache.json"):
        assert not any(bundle.glob(f"*.dist-info/{name}")), name
    assert lark_oapi.Client and version("lark-oapi")
    assert webview.create_window and pystray.Icon and desktop.tray_image()
    for name in ("index.html", "app.js", "app.css", "app.ico"):
        assert (STATIC_DIR / name).stat().st_size > 0, name
    assert Path(shutil.which("node")).is_relative_to(bundle)
    assert len(generate_sign("1700000000000", "test", "{}")) == 32
    with sync_playwright() as playwright:
        assert playwright.chromium.name == "chromium"
    # 与桌面界面一样，通过本 EXE 再启动管理脚本和只读探针。
    process = subprocess.run([sys.executable, "--bridge-control", "status"],
                             capture_output=True, encoding="utf-8", timeout=60, check=True)
    result = json.loads(process.stdout)
    assert result["code"] == "STOPPED", result["code"]
    for name in ("environment", "node", "requests", "websockets", "playwright", "pillow"):
        assert result["checks"][name], name


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # 无控制台程序的未捕获异常会弹窗，CI 需要直接返回失败。
        traceback.print_exc()
        sys.exit(1)
