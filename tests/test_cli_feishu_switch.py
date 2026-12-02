"""命令行在飞书关闭时的行为：doctor 不检查飞书，飞书专用命令明确拒绝。"""

import json
import sys

import pytest

from goofish_bridge import __main__ as cli
from goofish_bridge.config import Config
from tests.test_bridge_config import make_instance


def test_doctor_skips_feishu_when_disabled(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FEISHU_ENABLED", raising=False)
    cli.doctor(Config.load(make_instance(tmp_path)))
    checks = json.loads(capsys.readouterr().out)["检查结果"]
    names = [item["检查"] for item in checks]
    assert "lark-oapi" not in names and not any("FEISHU" in name or "OPEN_ID" in name for name in names)
    assert {"检查": "飞书", "通过": True, "说明": "已关闭"} in checks


def test_doctor_checks_feishu_when_enabled(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FEISHU_ENABLED", "true")
    cli.doctor(Config.load(make_instance(tmp_path)))
    names = [item["检查"] for item in json.loads(capsys.readouterr().out)["检查结果"]]
    assert "lark-oapi" in names and any("FEISHU_APP_ID" in name for name in names)


@pytest.mark.parametrize("command", ["bind-feishu", "probe-feishu", "feishu-test-message"])
def test_feishu_commands_refuse_when_disabled(tmp_path, monkeypatch, capsys, command):
    monkeypatch.delenv("FEISHU_ENABLED", raising=False)
    path = make_instance(tmp_path)
    monkeypatch.setattr(sys, "argv", ["goofish_bridge", "--data", str(path), command])
    assert cli.main() == 2
    assert "飞书已关闭" in capsys.readouterr().out
