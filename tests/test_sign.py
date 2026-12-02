"""验 JS 桥接（pyexecjs + goofish_js_version_2.js）能跑通且 deterministic。"""
from __future__ import annotations

import subprocess


def test_import_does_not_patch_global_popen():
    original_popen = subprocess.Popen
    from goofish_cli.core import sign  # noqa: F401

    assert subprocess.Popen is original_popen


def test_node_runs_without_console_window():
    """窗口程序（单文件 EXE）没有控制台，node 每次签名都会弹出新控制台。"""
    import execjs._external_runtime

    from goofish_cli.core import sign  # noqa: F401

    flags = execjs._external_runtime.Popen.keywords.get("creationflags", 0)
    assert flags & getattr(subprocess, "CREATE_NO_WINDOW", 0) == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_generate_sign_deterministic():
    from goofish_cli.core.sign import generate_sign

    sign1 = generate_sign("1700000000000", "abcdef123456", '{"itemId":"1"}')
    sign2 = generate_sign("1700000000000", "abcdef123456", '{"itemId":"1"}')
    assert sign1 == sign2
    assert isinstance(sign1, str)
    assert len(sign1) == 32  # md5


def test_generate_sign_differs_on_input():
    from goofish_cli.core.sign import generate_sign

    s1 = generate_sign("1700000000000", "abcdef123456", '{"itemId":"1"}')
    s2 = generate_sign("1700000000001", "abcdef123456", '{"itemId":"1"}')
    assert s1 != s2


def test_mid_and_uuid_do_not_start_node(monkeypatch):
    """每次调用 JS 都新起一个 node 进程（约 0.3 秒）；主循环、心跳、补拉和发送频繁生成 mid/uuid，
    必须用 Python 实现，否则主循环一轮要近 2 秒、账号事件确认严重滞后。"""
    import re
    import time

    from goofish_cli.core import sign

    def no_node():
        raise AssertionError("生成 mid/uuid 不能调用 JS 运行时")

    monkeypatch.setattr(sign, "_ctx", no_node)
    before = int(time.time() * 1000)
    mid, uuid = sign.generate_mid(), sign.generate_uuid()
    after = int(time.time() * 1000)
    # 与 JS 一致：mid = 0～999 随机数（不补零）+ 毫秒时间戳 + " 0"；uuid = "-" + 毫秒时间戳 + "1"。
    matched = re.fullmatch(r"(\d{1,3})(\d{13}) 0", mid)
    assert matched and 0 <= int(matched.group(1)) <= 999
    assert before <= int(matched.group(2)) <= after
    assert re.fullmatch(r"-\d{13}1", uuid) and before <= int(uuid[1:-1]) <= after


def test_generate_device_id():
    from goofish_cli.core.sign import generate_device_id

    d1 = generate_device_id("testunb")
    # UUID 形式，后缀为 user_id
    assert d1.endswith("-testunb")
    assert len(d1.split("-")) == 6  # UUID 5 段 + user_id
