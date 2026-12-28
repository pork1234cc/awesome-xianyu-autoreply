"""Windows 桌面单文件配置，EXE 使用桌面产品名。"""

from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

from goofish_bridge import APP_NAME

root = Path(SPECPATH).parent
static = root / "src/goofish_bridge/static"
resources = [
    (str(static / name), "goofish_bridge/static")
    for name in ("index.html", "app.css", "app.js", "app.ico")
]
resources.extend([
    (str(root / "src/goofish_cli/static/goofish_js_version_2.js"), "goofish_cli/static"),
    (str(root / "LICENSE"), "."),
    (str(root / "NOTICE"), "."),
])
# 版本号和服务启动前的依赖检查均使用 importlib.metadata。
for package in ("goofish-cli", "requests", "websockets", "lark-oapi", "playwright", "pillow"):
    resources.extend(copy_metadata(package))

analysis = Analysis(
    [str(root / "src/goofish_bridge/launcher.py")],
    pathex=[str(root / "src"), str(root / "scripts")],
    datas=resources,
    # 管理探针由 runpy 启动，签名脚本由 importlib.resources 读取。
    hiddenimports=["goofish_bridge.management_probe", "goofish_cli.static"],
)
# PyInstaller 也会自动收集项目安装元数据，排除记录本机路径的安装和缓存信息。
datas = [
    entry for entry in analysis.datas
    if Path(entry[0]).name not in {"direct_url.json", "uv_build.json", "uv_cache.json"}
]
exe = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    analysis.binaries,
    datas,
    name=APP_NAME,
    icon=str(static / "app.ico"),
    console=False,
    upx=False,
)
