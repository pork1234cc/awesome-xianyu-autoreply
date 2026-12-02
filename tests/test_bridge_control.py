"""服务管理脚本（启停与状态）的离线行为；不使用真实账号或客户。"""

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("bridge_control", SCRIPTS / "bridge_control.py")
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


def test_failed_doctor_never_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "evidence", lambda _: {"alive": False, "children_alive": []})
    monkeypatch.setattr(control, "doctor", lambda _: {"ok": False, "code": "CONFIG_REQUIRED"})
    monkeypatch.setattr(control.subprocess, "Popen", lambda *a, **k: pytest.fail("不能启动"))
    assert control.start(tmp_path, 1)["code"] == "CONFIG_REQUIRED"


def test_stale_pid_with_lock_never_writes_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "evidence", lambda _: {"alive": False, "children_alive": []})
    monkeypatch.setattr(control, "lock_available", lambda _: False)
    with pytest.raises(control.ControlError, match="LOCKED"):
        control.stop(tmp_path, 0.01)
    assert not (tmp_path / "data/stop.request").exists()


def test_restart_does_not_start_on_stop_timeout(tmp_path, monkeypatch, capsys):
    if os.name != "nt":
        pytest.skip("Windows 管理锁")
    monkeypatch.setattr(control, "is_project", lambda _: True)
    def timeout(*_):
        raise control.ControlError("TIMEOUT", "等待超时")
    monkeypatch.setattr(control, "stop", timeout)
    monkeypatch.setattr(control, "start", lambda *_: pytest.fail("停止未完成不能启动"))
    assert control.main(["restart", "--instance", str(tmp_path)]) == 5
    assert json.loads(capsys.readouterr().out)["code"] == "TIMEOUT"
    # 管理锁放在数据目录，实例目录只留程序。
    assert (tmp_path / "data" / ".management.lock").exists() and not (tmp_path / ".management.lock").exists()


def test_environment_drops_foreign_python_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "another-project")
    env = control.environment(tmp_path)
    assert "PYTHONPATH" not in env
    assert env["VIRTUAL_ENV"] == str(tmp_path / ".venv")


@pytest.mark.skipif(os.name != "nt", reason="Windows 后台生命周期")
def test_detached_start_double_start_and_safe_stop(tmp_path, monkeypatch):
    worker = tmp_path / "mock_runtime.py"
    worker.write_text('''import sys, time, ctypes, json, multiprocessing
from pathlib import Path
from goofish_bridge.lifecycle import RuntimeEvidence, file_lock
def child_probe(path):
    Path(path).write_text(json.dumps({"console": ctypes.windll.kernel32.GetConsoleWindow()}), encoding="utf-8")
if __name__ == "__main__":
    root = Path(sys.argv[1])
    child_probe(root / "parent-console.json")
    child = multiprocessing.get_context("spawn").Process(target=child_probe, args=(root / "child-console.json",))
    child.start()
    child.join(5)
    with file_lock(root / "data/bridge.lock"), RuntimeEvidence(root / "data") as state:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (root / "data/stop.request").exists():
            state.update(accounts=[{"key": "A1", "state": "ONLINE"}], feishu_online=True)
            time.sleep(0.05)
''', encoding="utf-8")
    real_popen = control.subprocess.Popen
    def mock_process(command, **kwargs):
        return real_popen([command[0], str(worker), str(tmp_path)], **kwargs)
    monkeypatch.setattr(control.subprocess, "Popen", mock_process)
    monkeypatch.setattr(control, "interpreter", lambda _: Path(sys.executable))
    monkeypatch.setattr(control, "doctor", lambda _: {"ok": True})
    try:
        assert control.start(tmp_path, 5)["code"] == "RUNNING"
        assert control.start(tmp_path, 1)["code"] == "ALREADY_RUNNING"
        time.sleep(0.1)
        assert control.evidence(tmp_path / "data")["alive"]
        assert json.loads((tmp_path / "parent-console.json").read_text(encoding="utf-8"))["console"] == 0
        assert json.loads((tmp_path / "child-console.json").read_text(encoding="utf-8"))["console"] == 0
    finally:
        stopped = control.stop(tmp_path, 5)
    assert stopped["code"] == "STOPPED"
    assert not control.evidence(tmp_path / "data")["alive"]
    # 启动输出写入数据目录下固定文件名，每次覆盖，不随启动次数累积。
    assert sorted(p.name for p in (tmp_path / "data" / "logs").iterdir()) == ["start.stderr.log", "start.stdout.log"]


@pytest.mark.skipif(os.name != "nt", reason="Windows 后台生命周期")
def test_no_wait_start_returns_while_accounts_still_starting(tmp_path, monkeypatch):
    worker = tmp_path / "mock_runtime.py"
    worker.write_text('''import sys, time
from pathlib import Path
from goofish_bridge.lifecycle import RuntimeEvidence, file_lock
root = Path(sys.argv[1])
with file_lock(root / "data/bridge.lock"), RuntimeEvidence(root / "data") as state:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not (root / "data/stop.request").exists():
        state.update(accounts=[{"key": "A1", "state": "STARTING"}], feishu_online=True)
        time.sleep(0.05)
''', encoding="utf-8")
    real_popen = control.subprocess.Popen
    monkeypatch.setattr(control.subprocess, "Popen",
                        lambda command, **kwargs: real_popen([command[0], str(worker), str(tmp_path)], **kwargs))
    monkeypatch.setattr(control, "interpreter", lambda _: Path(sys.executable))
    monkeypatch.setattr(control, "doctor", lambda _: {"ok": True})
    try:
        # 账号一直未上线：界面启动在主循环运行后即返回，不等到超时。
        output = control.start(tmp_path, 10, wait_accounts=False)
        assert output["ok"] and output["code"] == "PARTIAL_READY"
    finally:
        assert control.stop(tmp_path, 5)["code"] == "STOPPED"


def test_status_partial_is_not_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "evidence", lambda _: {
        "alive": True, "heartbeat_fresh": True, "phase": "RUNNING", "children_alive": [],
        "accounts": [{"key": "A1", "state": "AUTH_REQUIRED"}], "feishu_online": True})
    monkeypatch.setattr(control, "probe", lambda _: {"queue": None, "checks": {}})
    assert control.status(tmp_path)["code"] == "PARTIAL_READY"


def test_execute_runs_without_windows_only_flags(tmp_path, monkeypatch):
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    seen = {}

    def run(command, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(control.subprocess, "run", run)
    control.execute(["python", "--version"], tmp_path, env={"PYTHONUTF8": "1"})
    assert seen["creationflags"] == 0


@pytest.mark.parametrize(("enabled", "online", "code"), [(True, False, "PARTIAL_READY"), (True, True, "RUNNING"),
                                                         (False, False, "RUNNING")])
def test_status_requires_feishu_only_when_enabled(tmp_path, monkeypatch, enabled, online, code):
    monkeypatch.setattr(control, "evidence", lambda _: {
        "alive": True, "heartbeat_fresh": True, "phase": "RUNNING", "children_alive": [],
        "accounts": [{"key": "A1", "state": "ONLINE"}], "feishu_online": online, "feishu_enabled": enabled})
    monkeypatch.setattr(control, "probe", lambda _: {"queue": None, "checks": {}})
    monkeypatch.setattr(control, "lock_available", lambda _: True)
    assert control.status(tmp_path)["code"] == code


def _stopped(monkeypatch):
    monkeypatch.setattr(control, "evidence", lambda _: {"alive": False, "children_alive": []})
    monkeypatch.setattr(control, "lock_available", lambda _: True)


def test_bitbrowser_start_syncs_accounts_before_rechecking(tmp_path, monkeypatch):
    _stopped(monkeypatch)
    checks = iter([{"ok": False, "code": "LOGIN_REQUIRED"}, {"ok": True, "code": "OK"}])
    monkeypatch.setattr(control, "doctor", lambda _: next(checks))
    calls = []
    monkeypatch.setattr(control, "interpreter", lambda _: Path("py"))
    monkeypatch.setattr(control, "execute", lambda command, *a, **k: calls.append(command) or "")

    def launched(*_, **__):
        raise control.ControlError("START_FAILED", "到达启动即可")
    monkeypatch.setattr(control.subprocess, "Popen", launched)
    with pytest.raises(control.ControlError, match="START_FAILED"):
        control.start(tmp_path, 1)
    assert calls == [["py", "-m", "goofish_bridge", "--data", str(tmp_path / "data"), "sync-accounts"]]


def test_bitbrowser_sync_without_accounts_never_starts(tmp_path, monkeypatch):
    _stopped(monkeypatch)
    monkeypatch.setattr(control, "doctor", lambda _: {"ok": False, "code": "LOGIN_REQUIRED"})
    monkeypatch.setattr(control, "sync_accounts", lambda _: None)
    monkeypatch.setattr(control.subprocess, "Popen", lambda *a, **k: pytest.fail("不能启动"))
    outcome = control.start(tmp_path, 1)
    assert outcome["code"] == "LOGIN_REQUIRED" and "比特浏览器" in outcome["next_action"]


def test_doctor_guides_to_tick_windows_without_syncing(tmp_path, monkeypatch):
    _stopped(monkeypatch)
    monkeypatch.setattr(control, "status", lambda root, operation: {
        "checks": {"accounts": False, "monitored_windows": False}})
    monkeypatch.setattr(control, "sync_accounts", lambda _: pytest.fail("未勾选窗口不同步"))
    monkeypatch.setattr(control.subprocess, "Popen", lambda *a, **k: pytest.fail("不能启动"))
    outcome = control.start(tmp_path, 1)
    assert outcome["code"] == "CONFIG_REQUIRED" and "监控窗口" in outcome["next_action"]


def test_bitbrowser_sync_failure_is_login_required(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "interpreter", lambda _: Path("py"))

    def failed(*_, **__):
        raise control.ControlError("ENVIRONMENT_REQUIRED", "依赖或配置命令失败")
    monkeypatch.setattr(control, "execute", failed)
    with pytest.raises(control.ControlError, match="LOGIN_REQUIRED"):
        control.sync_accounts(tmp_path)


def test_frozen_exe_uses_itself_and_own_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setattr(control, "FROZEN", True)
    monkeypatch.setattr(control, "APP_ROOT", tmp_path.resolve())
    assert control.resolve_instance(None) == tmp_path.resolve()
    assert control.resolve_instance(str(tmp_path)) == tmp_path.resolve()
    # 打包版只管理 EXE 所在目录，指定其他目录拒绝。
    with pytest.raises(control.ControlError, match="CONFIG_REQUIRED"):
        control.resolve_instance(str(tmp_path / "其他"))
    assert control.interpreter(tmp_path) == Path(sys.executable)
    assert "VIRTUAL_ENV" not in control.environment(tmp_path)


def test_frozen_bridge_extracts_its_own_runtime(tmp_path, monkeypatch):
    _stopped(monkeypatch)
    monkeypatch.setattr(control, "FROZEN", True)
    monkeypatch.setattr(control, "doctor", lambda _: {"ok": True, "code": "OK"})
    monkeypatch.setattr(control, "interpreter", lambda _: Path("app.exe"))
    seen = {}

    def launched(command, **kwargs):
        seen.update(command=command, env=kwargs["env"])
        raise control.ControlError("START_FAILED", "到达启动即可")
    monkeypatch.setattr(control.subprocess, "Popen", launched)
    with pytest.raises(control.ControlError, match="START_FAILED"):
        control.start(tmp_path, 1)
    assert seen["command"][:3] == ["app.exe", "-m", "goofish_bridge.management_probe"]
    assert seen["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_source_run_manages_project_root_or_given_project(tmp_path):
    assert control.resolve_instance(None) == control.APP_ROOT
    with pytest.raises(control.ControlError) as relative:
        control.resolve_instance("relative")
    assert "绝对路径" in relative.value.action
    # 不是本项目的目录拒绝管理。
    with pytest.raises(control.ControlError, match="CONFIG_REQUIRED"):
        control.resolve_instance(str(tmp_path))
    (tmp_path / "src/goofish_bridge").mkdir(parents=True)
    (tmp_path / "src/goofish_bridge/__main__.py").write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    assert control.resolve_instance(str(tmp_path)) == tmp_path.resolve()
