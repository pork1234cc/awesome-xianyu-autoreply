"""execjs 桥接 goofish_js_version_2.js。提供 sign/device_id/decrypt；mid/uuid 用 Python 实现。"""
from __future__ import annotations

import random
import subprocess
import time
from functools import lru_cache, partial
from importlib.resources import files

import execjs
import execjs._external_runtime

# pyexecjs 内部保存了自己的 Popen 引用；只修补该引用，避免污染全进程的
# subprocess.Popen（MCP SDK 等依赖会在运行时读取其泛型类型信息）。
# 窗口程序（单文件 EXE）没有控制台，不禁止窗口时每次签名都会闪出 node 控制台。
execjs._external_runtime.Popen = partial(subprocess.Popen, encoding="utf-8",
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@lru_cache(maxsize=1)
def _ctx() -> execjs._abstract_runtime.AbstractRuntimeContext:
    js_path = files("goofish_cli.static").joinpath("goofish_js_version_2.js")
    return execjs.compile(js_path.read_text(encoding="utf-8"))


def generate_sign(t: str, token: str, data: str) -> str:
    return _ctx().call("generate_sign", t, token, data)


def generate_device_id(user_id: str) -> str:
    return _ctx().call("generate_device_id", user_id)


# mid/uuid 调用极频繁（主循环、心跳、补拉、发送），每次调 JS 都要新起 node 进程约 0.3 秒，
# 这里按 JS 原实现逐字改写：
#   generate_mid  = "" + Math.floor(1e3 * Math.random()) + new Date().getTime() + " 0"
#   generate_uuid = "-" + Date.now() + "1"
def generate_mid() -> str:
    return f"{random.randrange(1000)}{int(time.time() * 1000)} 0"


def generate_uuid() -> str:
    return f"-{int(time.time() * 1000)}1"


def decrypt(data: str) -> str:
    return _ctx().call("decrypt", data)
