"""闲鱼多账号自动回复与飞书消息桥。"""

from importlib.metadata import PackageNotFoundError, version

# 版本号只在 pyproject.toml 维护；打包 EXE 时随包元数据一起带入。
try:
    __version__ = version("goofish-cli")
except PackageNotFoundError:
    __version__ = "0.0.0+dev"
