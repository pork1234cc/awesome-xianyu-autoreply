"""实例只读检查：飞书关闭时不要求飞书配置、绑定和 lark 包。"""

import pytest

from goofish_bridge import management_probe

FEISHU_CHECKS = {"lark-oapi", "app_id_env", "app_secret_env", "allowed_open_id_env", "feishu_binding"}


def instance(tmp_path, monkeypatch, feishu=False):
    """实例目录：飞书开关写在 data/.env；inspect 会把 .env 写进环境变量，先登记以便测试后还原。"""
    for name in ("FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "OPEN_ID"):
        monkeypatch.setenv(name, "")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".env").write_text(f"FEISHU_ENABLED={'true' if feishu else 'false'}\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("enabled", [False, True])
def test_feishu_checks_follow_switch(tmp_path, monkeypatch, enabled):
    result = management_probe.inspect(instance(tmp_path, monkeypatch, enabled))
    assert result["feishu_enabled"] is enabled
    assert (set(result["checks"]) >= FEISHU_CHECKS) is enabled
    assert not FEISHU_CHECKS & set(result["checks"]) or enabled
    assert {"requests", "websockets", "accounts", "account_bindings"} <= set(result["checks"])


def test_frozen_exe_needs_no_venv(tmp_path, monkeypatch):
    monkeypatch.setattr(management_probe.sys, "frozen", True, raising=False)
    assert management_probe.inspect(instance(tmp_path, monkeypatch))["checks"]["environment"] is True


def test_bitbrowser_requires_ticked_windows(tmp_path, monkeypatch):
    from goofish_bridge.monitor_selection import save_selection

    root = instance(tmp_path, monkeypatch)
    assert management_probe.inspect(root)["checks"]["monitored_windows"] is False
    save_selection(root / "data", ["p1"])
    assert management_probe.inspect(root)["checks"]["monitored_windows"] is True
    (root / "data" / "monitored_profiles.json").write_text("坏数据", encoding="utf-8")
    assert management_probe.inspect(root)["checks"]["monitored_windows"] is False
