"""本机模型 CLI：不执行真实生成命令，用模拟结果验证参数、输出边界与业务链路。"""

import json
import os
import sys
from pathlib import Path

import pytest

from goofish_bridge import kb_harvest, local_cli
from goofish_bridge.ai_client import AiError, AiSettings, AiSettingsReloader, generate_reply
from goofish_bridge.knowledge import Knowledge


def settings(command="codex", model=""):
    return AiSettings.from_config({"ai": {"enabled": True}},
                                  {"AI_LOCAL_CLI": command, f"AI_MODEL_{command.upper()}": model})


@pytest.mark.parametrize("command", ["codex", "claude", "agy"])
def test_cli_reply_isolated_and_uses_only_final_text(command, monkeypatch):
    calls = []
    monkeypatch.setenv("deepseek_api", "private")
    monkeypatch.setenv("FEISHU_APP_SECRET", "private")
    monkeypatch.setattr(local_cli, "find", lambda cmd: Path("example") / cmd)

    def run(args, prompt, folder, env, timeout):
        calls.append(args)
        assert "买家消息" in prompt and "店铺说明" in prompt and "商品资料" in prompt
        assert "买家消息" not in str(args) and "private" not in env.values()
        assert "--model" in args and "test-model" in args
        assert folder != Path.cwd() and 0 < timeout <= local_cli.TIMEOUT
        if command == "codex":
            assert "read-only" in args and "shell_tool" in args and "--ignore-user-config" in args
            return ('{"type":"item.completed","item":{"type":"agent_message","text":"中间过程"}}\n'
                    '{"type":"item.completed","item":{"type":"agent_message","text":"好的"}}\n'
                    '{"type":"turn.completed"}')
        if command == "claude":
            assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args
            return '{"subtype":"success","result":"好的","is_error":false}'
        assert json.loads(prompt)["event"] == "user"
        permissions = json.loads((folder / "settings.json").read_text(encoding="utf-8"))["permissions"]
        assert {"command(*)", "read_file(*)", "mcp(*)"} <= set(permissions["deny"])
        return '{"event":"result","result":{"status":"SUCCESS","response":"好的"}}'

    monkeypatch.setattr(local_cli, "_run", run)
    knowledge = Knowledge.parse("# 说明\n" + "店铺说明" * 2000)
    assert not knowledge.full_load
    config = settings(command, "test-model")
    assert config.enabled and not config.api_key and not config.base_url
    result = generate_reply(config, "买家消息\n& x", item_summary="商品资料", knowledge=knowledge)
    assert result.text == "好的" and len(calls) == 1
    assert generate_reply(config, "便宜吗", bargain_count=3).source == "bargain_limit"
    assert len(calls) == 1


@pytest.mark.parametrize(("command", "output"), [
    ("codex", '{"type":"item.completed","item":{"type":"agent_message","text":"未完成"}}'),
    ("codex", '{"type":"turn.failed"}'),
    ("claude", '{"is_error":true,"result":"失败"}'),
    ("agy", '{"event":"result","result":{"status":"ERROR","response":"失败"}}'),
    ("agy", '{"event":"result","result":{"status":"SUCCESS","response":" "}}'),
    ("claude", "private"),
])
def test_invalid_or_incomplete_cli_result(command, output):
    with pytest.raises(local_cli.CliError) as error:
        local_cli._result(command, output)
    assert "private" not in str(error.value)


def test_cli_reloads_and_switches_back(tmp_path, monkeypatch):
    monkeypatch.setenv("deepseek_api", "test")
    monkeypatch.setenv("deepseek_model", "old")
    monkeypatch.setenv("AI_LOCAL_CLI", "")
    raw = {"ai": {"enabled": True}}
    path = tmp_path / ".env"
    loader = AiSettingsReloader(raw, path, AiSettings.from_config(raw))
    path.write_text("AI_LOCAL_CLI=agy\nAI_MODEL_AGY=\n", encoding="utf-8")
    assert loader.current().cli == "agy" and loader.current().model == ""
    path.write_text("AI_LOCAL_CLI=\n", encoding="utf-8")
    os.utime(path, (12345, 12345))
    assert loader.current().cli == "" and loader.current().model == "old"


@pytest.mark.parametrize(("command", "model"), [("other", ""), ("codex", "--help"), ("agy", "a&b"),
                                                ("claude", "m\nAI_LOCAL_CLI=agy")])
def test_cli_rejects_unknown_command_and_invalid_model(command, model):
    with pytest.raises(ValueError):
        settings(command, model)


def test_cli_uses_existing_reply_checks_and_knowledge_parser(monkeypatch):
    config = settings("claude")
    monkeypatch.setattr(local_cli, "find", lambda cmd: None)
    with pytest.raises(AiError, match="未检测到"):
        generate_reply(config, "在吗")
    monkeypatch.setattr(local_cli, "generate", lambda *args: "加我微信")
    with pytest.raises(AiError, match="站外"):
        generate_reply(config, "在吗")

    def generate(command, model, messages, timeout):
        assert command == "claude" and not model and timeout == kb_harvest.ORGANIZE_TIMEOUT
        assert "如何发货" in messages[-1]["content"]
        return '{"suggestions":[{"target":"knowledge","question":"如何发货","answer":"快递"}]}'

    monkeypatch.setattr(local_cli, "generate", generate)
    data = [{"kind": "answered", "item_id": "", "question": "如何发货", "answer": "快递"}]
    assert kb_harvest.organize(config, data, "", {}, [])[0]["answer"] == "快递"


def test_cli_timeout_stops_own_process(tmp_path):
    with pytest.raises(local_cli.CliError, match="超时"):
        local_cli._run([sys.executable, "-c", "import time; time.sleep(10)"], "", tmp_path, dict(os.environ), 0.2)
