"""真实内核身份、陈旧业务状态和只读锁检查。"""

import os
import time

import pytest

from goofish_bridge.lifecycle import (
    RuntimeEvidence,
    atomic_json,
    evidence,
    file_lock,
    lock_available,
    process_command_line,
    process_identity,
    same_process,
)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows 内核进程证据")


def test_pid_reuse_and_stale_heartbeat(tmp_path):
    atomic_json(tmp_path / "instance.json", {"instance_id": "test"})
    with RuntimeEvidence(tmp_path) as writer:
        writer.update(accounts=[{"key": "A1", "state": "ONLINE"}])
        assert evidence(tmp_path)["alive"]
        assert evidence(tmp_path)["heartbeat_fresh"]
        writer.state["heartbeat_at"] = time.time() - 60
        atomic_json(writer.path, writer.state)
        assert not evidence(tmp_path)["heartbeat_fresh"]
        writer.state["identity"]["created"] += 1
        atomic_json(writer.path, writer.state)
        assert not evidence(tmp_path)["alive"]
        assert evidence(tmp_path)["accounts"] == []


def test_lock_and_no_read_side_effect(tmp_path):
    lock = tmp_path / "data" / "bridge.lock"
    assert lock_available(lock)
    assert not lock.parent.exists()
    with file_lock(lock):
        assert not lock_available(lock)
        with pytest.raises(BlockingIOError), file_lock(lock):
            pass
    assert lock_available(lock)


def test_instance_mismatch(tmp_path):
    # 运行状态按数据目录归属：复制到另一目录的状态文件不算本实例的进程。
    data, other = tmp_path / "data", tmp_path / "other"
    with RuntimeEvidence(data):
        assert evidence(data)["alive"]
        other.mkdir()
        (other / "runtime-state.json").write_bytes((data / "runtime-state.json").read_bytes())
        assert not evidence(other)["alive"]
    identity = process_identity(os.getpid())
    assert same_process(identity)
    assert not same_process({"pid": identity["pid"], "created": 0})


def test_evidence_reports_feishu_switch(tmp_path):
    atomic_json(tmp_path / "instance.json", {"instance_id": "test"})
    with RuntimeEvidence(tmp_path) as writer:
        writer.update(accounts=[{"key": "A1", "state": "ONLINE"}])
        assert evidence(tmp_path)["feishu_enabled"] is True
        writer.last_write = 0
        writer.update(accounts=[{"key": "A1", "state": "ONLINE"}], feishu_enabled=False)
        assert evidence(tmp_path)["feishu_enabled"] is False


def test_state_file_held_by_reader_does_not_stop_bridge(tmp_path):
    """2026-11-21 正式运行：桌面界面读状态文件时替换被拒绝（PermissionError），消息桥整体退出两次。"""
    atomic_json(tmp_path / "instance.json", {"instance_id": "test"})
    with RuntimeEvidence(tmp_path) as writer:
        with writer.path.open(encoding="utf-8"):
            writer.last_write = 0
            writer.update(accounts=[{"key": "A1", "state": "ONLINE"}])
        assert not list(writer.path.parent.glob("*.tmp"))
        writer.update(accounts=[{"key": "A1", "state": "ONLINE"}])
        assert evidence(tmp_path)["accounts"] == [{"key": "A1", "state": "ONLINE"}]


def test_final_state_write_held_by_reader_does_not_raise(tmp_path):
    writer = RuntimeEvidence(tmp_path).__enter__()
    with writer.path.open(encoding="utf-8"):
        writer.__exit__(None, None, None)
    assert not list(writer.path.parent.glob("*.tmp"))


def test_process_command_line_reads_other_process_arguments():
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "--headless-marker"])
    try:
        assert "--headless-marker" in process_command_line(child.pid)
    finally:
        child.kill()
        child.wait()
    # 已退出、无效或无权读取的进程返回空串，调用方不据此关闭窗口。
    assert process_command_line(child.pid) == ""
    assert process_command_line(0) == "" and process_command_line(-1) == ""


def test_file_log_is_added_once_and_records_info(tmp_path):
    """账号子进程也要写日志文件：打包后 stderr 为空设备，没有文件日志就看不到发货结果和告警。"""
    import logging

    from goofish_bridge.lifecycle import configure_file_log

    logger = logging.getLogger("goofish_bridge")
    before = list(logger.handlers)
    try:
        configure_file_log(tmp_path, "worker-A1.log")
        configure_file_log(tmp_path, "worker-A1.log")
        added = [h for h in logger.handlers if h not in before]
        assert len(added) == 1
        logger.info("账号 A1 无需物流发货结果 DONE")
        added[0].flush()
        assert "发货结果 DONE" in (tmp_path / "logs" / "worker-A1.log").read_text(encoding="utf-8")
    finally:
        for handler in [h for h in logger.handlers if h not in before]:
            logger.removeHandler(handler)
            handler.close()
