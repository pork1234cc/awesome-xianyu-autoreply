"""DeepSeek 回复生成：配置校验、议价轮数、提示词、错误分类与输出拦截；全部使用模拟接口。"""

import copy
import dataclasses
import logging
import os

import pytest
import requests

from goofish_bridge import ai_client
from goofish_bridge.ai_client import (
    AiError,
    AiSettings,
    AiSettingsReloader,
    ai_base_url,
    build_messages,
    check_output,
    generate_reply,
    is_bargain,
)
from goofish_bridge.knowledge import Knowledge


class Response:
    def __init__(self, status=200, body=None, raw=None):
        self.status_code, self.body, self.raw = status, body, raw

    def json(self):
        if self.raw is not None:
            raise ValueError("not json")
        return self.body


class FakeSession:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls, self.trust_env = response, error, [], True

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response


def ok(content):
    return Response(body={"choices": [{"message": {"content": content}}]})


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("deepseek_api", "sk-test-secret")
    monkeypatch.setenv("deepseek_model", "deepseek-chat")
    return AiSettings.from_config({"ai": {"enabled": True}})


def test_settings_read_env_names_and_defaults(settings):
    assert (settings.api_key, settings.model, settings.base_url) == ("sk-test-secret", "deepseek-chat",
                                                                     "https://api.deepseek.com")
    assert (settings.max_bargain_rounds, settings.context_messages) == (3, 10)


def test_settings_disabled_does_not_require_key(monkeypatch):
    monkeypatch.delenv("deepseek_api", raising=False)
    monkeypatch.delenv("deepseek_model", raising=False)
    assert AiSettings.from_config({}).enabled is False


def test_settings_missing_key_or_model_auto_disables_ai(monkeypatch):
    # 只填了一项不阻止消息桥启动：自动禁用 AI，并用使用者能看懂的名称说明缺哪项（不含密钥值和变量名）。
    monkeypatch.delenv("deepseek_api", raising=False)
    monkeypatch.setenv("deepseek_model", "deepseek-chat")
    settings = AiSettings.from_config({"ai": {"enabled": True}})
    assert settings.enabled is False and "密钥" in settings.notice and "deepseek_api" not in settings.notice
    monkeypatch.setenv("deepseek_api", "sk-x")
    monkeypatch.delenv("deepseek_model")
    settings = AiSettings.from_config({"ai": {"enabled": True}})
    assert settings.enabled is False and "模型名" in settings.notice
    assert "sk-x" not in settings.notice and "ai.model" not in settings.notice
    # 密钥和模型名都没填视为不使用 AI：禁用且不提示，界面不出现横幅。
    monkeypatch.setenv("deepseek_api", " ")
    settings = AiSettings.from_config({"ai": {"enabled": True}})
    assert settings.enabled is False and settings.notice == ""
    # 未开启 AI 时不提示缺项。
    assert AiSettings.from_config({"ai": {"enabled": False}}).notice == ""


@pytest.mark.parametrize("ai", [{"base_url": "http://api.deepseek.com"}, {"timeout_seconds": 0},
                                {"temperature": 3}, {"max_bargain_rounds": -1}, {"context_messages": 51},
                                {"max_reply_chars": 10}, {"bargain_final_reply": " "}, "bad"])
def test_settings_reject_invalid_values(ai):
    with pytest.raises(ValueError):
        AiSettings.from_config({"ai": ai})


def test_base_url_prefers_env_then_config_then_default(monkeypatch):
    monkeypatch.setenv("AI_BASE_URL", "")
    assert ai_base_url({}) == "https://api.deepseek.com"
    assert ai_base_url({"ai": {"base_url": "https://api.a.com/v1/"}}) == "https://api.a.com/v1"
    monkeypatch.setenv("AI_BASE_URL", " https://api.b.com/v1 ")
    assert ai_base_url({"ai": {"base_url": "https://api.a.com/v1"}}) == "https://api.b.com/v1"
    monkeypatch.setenv("AI_BASE_URL", "http://api.b.com")
    with pytest.raises(ValueError, match="https"):
        AiSettings.from_config({"ai": {}})


def write_env(path, text, stamp):
    # 显式设置修改时间，避免连续写入落在同一时间戳上。
    path.write_bytes(text.encode("utf-8"))
    os.utime(path, ns=(stamp, stamp))


@pytest.fixture
def reload_env(monkeypatch, tmp_path):
    """模拟服务启动：环境变量为启动时读入的值，.env 为界面之后会改写的文件。"""
    monkeypatch.delenv("deepseek_api", raising=False)
    monkeypatch.delenv("deepseek_model", raising=False)
    monkeypatch.delenv("AI_BASE_URL", raising=False)
    return tmp_path / ".env"


def test_reloader_follows_env_file_after_save(monkeypatch, reload_env, caplog):
    raw = {"ai": {"enabled": True}}
    write_env(reload_env, "BITBROWSER_API_URL=http://127.0.0.1:54345\n", 1_000_000_000)
    reloader = AiSettingsReloader(raw, reload_env, AiSettings.from_config(raw))
    assert reloader.current().enabled is False
    # 服务运行中界面填好密钥、模型名并改了接口地址：下一次取设置即生效，日志不含密钥。
    write_env(reload_env, "BITBROWSER_API_URL=http://127.0.0.1:54345\ndeepseek_api=sk-new\n"
                          "deepseek_model=new-model\nAI_BASE_URL=https://api.b.com/v1\n", 2_000_000_000)
    with caplog.at_level(logging.INFO, logger="goofish_bridge"):
        current = reloader.current()
    assert (current.enabled, current.api_key, current.model, current.base_url) == (
        True, "sk-new", "new-model", "https://api.b.com/v1")
    assert "AI 设置已更新：含 AI" in caplog.text and "sk-new" not in caplog.text
    # 只更新调度用的设置，不改本进程环境变量。
    assert "deepseek_api" not in os.environ
    # 文件未变时不重读。
    monkeypatch.setattr(ai_client, "dotenv_values", lambda *args, **kwargs: pytest.fail("文件未变不应重读"))
    assert reloader.current() is current


def test_reloader_keeps_startup_values_for_missing_items(monkeypatch, reload_env):
    monkeypatch.setenv("deepseek_api", "sk-start")
    monkeypatch.setenv("deepseek_model", "start-model")
    raw = {"ai": {"enabled": True}}
    reloader = AiSettingsReloader(raw, reload_env, AiSettings.from_config(raw))
    write_env(reload_env, "deepseek_model=new-model\n", 1_000_000_000)
    current = reloader.current()
    assert (current.api_key, current.model) == ("sk-start", "new-model")


def test_reloader_keeps_old_settings_when_new_values_invalid(reload_env, caplog):
    raw = {"ai": {"enabled": True}}
    write_env(reload_env, "deepseek_api=sk-a\ndeepseek_model=m-a\n", 1_000_000_000)
    reloader = AiSettingsReloader(raw, reload_env, AiSettings.from_config(raw))
    old = reloader.current()
    write_env(reload_env, "deepseek_api=sk-b\ndeepseek_model=m-b\nAI_BASE_URL=http://api.b.com\n", 2_000_000_000)
    with caplog.at_level(logging.WARNING, logger="goofish_bridge"):
        assert reloader.current() is old
    assert "AI 设置未更新" in caplog.text and "https" in caplog.text


def test_bargain_detection():
    assert is_bargain("能便宜点吗") and is_bargain("最低多少") and is_bargain("可以小刀吗")
    assert not is_bargain("还在吗") and not is_bargain("什么时候发货")


def test_request_payload_auth_and_direct_network(settings):
    session = FakeSession(ok("在的，可以直接拍～"))
    reply = generate_reply(settings, "还在吗", item_summary="标题：耳机", session=session)
    assert (reply.text, reply.intent, reply.source) == ("在的，可以直接拍～", "default", "model")
    url, kwargs = session.calls[0]
    assert url == "https://api.deepseek.com/chat/completions"
    assert kwargs["headers"]["Authorization"] == "Bearer sk-test-secret"
    assert kwargs["json"]["model"] == "deepseek-chat" and kwargs["json"]["stream"] is False
    assert "标题：耳机" in kwargs["json"]["messages"][0]["content"]
    assert session.trust_env is False


def test_bargain_rounds_call_model_until_limit_then_fixed_reply(settings):
    session = FakeSession(ok("已经很实惠啦～"))
    for previous in range(3):
        reply = generate_reply(settings, "能便宜点吗", bargain_count=previous, session=session)
        assert (reply.intent, reply.bargain_round, reply.source) == ("price", previous + 1, "model")
    assert "第 3 次（上限 3 次）" in session.calls[-1][1]["json"]["messages"][0]["content"]
    assert "不得答应降价" in session.calls[-1][1]["json"]["messages"][0]["content"]
    final = generate_reply(settings, "再少点", bargain_count=3, session=session)
    assert (final.text, final.source, final.bargain_round) == (settings.bargain_final_reply, "bargain_limit", 4)
    assert len(session.calls) == 3


def test_non_bargain_does_not_advance_round(settings):
    reply = generate_reply(settings, "怎么买", bargain_count=2, session=FakeSession(ok("直接拍")))
    assert (reply.intent, reply.bargain_round) == ("default", 2)


def test_context_is_trimmed_and_mapped_to_roles(settings):
    context = [{"role": "buyer", "text": f"问{i}"} if i % 2 == 0 else {"role": "seller", "text": f"答{i}"}
               for i in range(14)]
    messages = build_messages(settings, "最新", "", context, "default", 0)
    assert len(messages) == 1 + 10 + 1
    assert messages[1] == {"role": "user", "content": "问4"}
    assert messages[2] == {"role": "assistant", "content": "答5"}
    assert messages[-1] == {"role": "user", "content": "最新"}
    assert "暂无商品信息" in messages[0]["content"]
    # 真机：模型曾连带回答上次测试遗留的旧问题。
    assert "只回复买家最后一条消息" in messages[0]["content"]


@pytest.mark.parametrize(("response", "error", "code"), [
    (None, requests.Timeout(), "TIMEOUT"), (None, requests.ConnectionError(), "NETWORK"),
    (Response(401, {}), None, "AUTH"), (Response(402, {}), None, "QUOTA"),
    (Response(429, {}), None, "RATE_LIMIT"), (Response(503, {}), None, "SERVER"),
    (Response(400, {}), None, "BAD_REQUEST"), (Response(raw="<html>"), None, "BAD_RESPONSE"),
    (Response(body={"choices": []}), None, "BAD_RESPONSE"), (ok("   "), None, "EMPTY"),
])
def test_errors_are_classified_without_leaking_secret(settings, response, error, code):
    with pytest.raises(AiError) as caught:
        generate_reply(settings, "在吗", session=FakeSession(response, error))
    assert caught.value.code == code
    assert "sk-test-secret" not in str(caught.value)


def test_disabled_settings_refuse_to_call(monkeypatch):
    session = FakeSession(ok("x"))
    with pytest.raises(AiError) as caught:
        generate_reply(AiSettings.from_config({}), "在吗", session=session)
    assert caught.value.code == "DISABLED" and session.calls == []


def test_output_check_trims_quotes_and_blocks_long_or_contact():
    assert check_output(" “在的～” \n", 120) == "在的～"
    with pytest.raises(AiError, match="超过"):
        check_output("长" * 121, 120)
    for unsafe in ("加我微信细聊", "QQ 联系", "打我电话 13800138000"):
        with pytest.raises(AiError) as caught:
            check_output(unsafe, 120)
        assert caught.value.code == "UNSAFE_CONTACT"


def test_truncated_output_is_rejected_not_sent(settings):
    truncated = Response(body={"choices": [{"message": {"content": "价格"}, "finish_reason": "length"}]})
    with pytest.raises(AiError) as caught:
        generate_reply(settings, "能便宜点吗", session=FakeSession(truncated))
    assert caught.value.code == "TRUNCATED"
    finished = Response(body={"choices": [{"message": {"content": "已经很实惠啦"}, "finish_reason": "stop"}]})
    assert generate_reply(settings, "在吗", session=FakeSession(finished)).text == "已经很实惠啦"


def test_max_tokens_default_leaves_room_for_reasoning(settings, monkeypatch):
    session = FakeSession(ok("好"))
    generate_reply(settings, "在吗", session=session)
    assert session.calls[0][1]["json"]["max_tokens"] == 1024
    for bad in (100, 9000):
        with pytest.raises(ValueError, match="max_tokens"):
            AiSettings.from_config({"ai": {"max_tokens": bad}})


# ---------- 店铺知识库 ----------
SMALL_KB = "# 店铺规则（常驻）\n诚心要可小刀。\n\n# 发货\n拍下 24 小时内发，默认中通。"


def big_kb():
    filler = "\n".join(f"# 其他{i}\n" + "说明" * 200 for i in range(10))
    return Knowledge.parse("# 店铺规则（常驻）\n诚心要可小刀。\n\n# 发货\n拍下 24 小时内发，默认中通。\n\n"
                           "# 退换\n二手不退不换。\n\n" + filler)


class SequenceSession(FakeSession):
    """按顺序返回多个响应，记录每次请求体的深拷贝（请求体之后还会被追加消息）。"""

    def __init__(self, *responses):
        super().__init__()
        self.responses = list(responses)

    def post(self, url, **kwargs):
        self.calls.append((url, copy.deepcopy(kwargs)))
        return self.responses.pop(0)


def tool_call(arguments, call_id="call_1"):
    return {"id": call_id, "type": "function", "function": {"name": "read_knowledge", "arguments": arguments}}


def wants(*calls, reasoning=None):
    message = {"role": "assistant", "content": None, "tool_calls": list(calls)}
    if reasoning:
        message["reasoning_content"] = reasoning
    return Response(body={"choices": [{"message": message, "finish_reason": "tool_calls"}]})


@pytest.fixture(autouse=True)
def reset_tool_support():
    ai_client._NO_TOOLS.clear()
    yield
    ai_client._NO_TOOLS.clear()


def test_small_knowledge_is_sent_in_full_before_item_without_tools(settings):
    session = FakeSession(ok("24 小时内发货哦"))
    generate_reply(settings, "什么时候发货", item_summary="标题：耳机", knowledge=Knowledge.parse(SMALL_KB),
                   session=session)
    payload = session.calls[0][1]["json"]
    system = payload["messages"][0]["content"]
    assert "tools" not in payload and "read_knowledge" not in system
    assert "## 发货\n拍下 24 小时内发" in system and "以商品信息为准" in system
    # 知识库在商品信息之前，便于各会话共用前缀缓存。
    assert system.index("店铺知识") < system.index("标题：耳机")


def test_empty_knowledge_keeps_original_prompt(settings):
    for value in (None, Knowledge.parse("<!-- 只有说明 -->")):
        session = FakeSession(ok("在的"))
        generate_reply(settings, "在吗", knowledge=value, session=session)
        assert "店铺知识（" not in session.calls[0][1]["json"]["messages"][0]["content"]


def test_big_knowledge_sends_catalog_then_reads_requested_sections(settings):
    kb = big_kb()
    session = SequenceSession(wants(tool_call('{"titles": ["发货", "不存在"]}'), reasoning="想一下"),
                              ok("拍下 24 小时内发货"))
    reply = generate_reply(settings, "多久能到手", knowledge=kb, session=session)
    assert (reply.text, reply.knowledge_read) == ("拍下 24 小时内发货", ("发货",))
    first, second = (call[1]["json"] for call in session.calls)
    system = first["messages"][0]["content"]
    # 第一次只带常驻段和目录，不带其余正文。
    assert "诚心要可小刀" in system and "- 发货" in system and "默认中通" not in system
    assert first["tools"][0]["function"]["name"] == "read_knowledge" and first["tool_choice"] == "auto"
    # 第二次带回工具调用（含思考内容）和读到的段落，并禁止再调工具。
    echo, result = second["messages"][-2], second["messages"][-1]
    assert echo["tool_calls"][0]["id"] == "call_1" and echo["reasoning_content"] == "想一下"
    assert result == {"role": "tool", "tool_call_id": "call_1", "content": "## 发货\n拍下 24 小时内发，默认中通。"}
    assert second["tool_choice"] == "none"


def test_big_knowledge_answer_without_reading(settings):
    session = SequenceSession(ok("在的，可以直接拍"))
    reply = generate_reply(settings, "在吗", knowledge=big_kb(), session=session)
    assert (reply.text, reply.knowledge_read, len(session.calls)) == ("在的，可以直接拍", (), 1)


def test_tool_reads_are_capped_and_every_call_gets_a_result(settings):
    session = SequenceSession(wants(tool_call('{"titles": ["发货", "退换", "其他1"]}', "a"),
                                    tool_call('{"titles": ["其他2"]}', "b"), tool_call("不是 JSON", "c")),
                              ok("好的"))
    reply = generate_reply(settings, "问题", knowledge=big_kb(), session=session)
    assert reply.knowledge_read == ("发货", "退换", "其他1")
    results = session.calls[1][1]["json"]["messages"][-3:]
    assert [r["tool_call_id"] for r in results] == ["a", "b", "c"]
    assert results[1]["content"] == results[2]["content"] == "目录里没有这些段落"


def test_tools_unsupported_falls_back_to_full_knowledge_and_remembers(settings, caplog):
    kb = big_kb()
    session = SequenceSession(Response(400, {}), ok("二手不退不换哦"))
    with caplog.at_level(logging.WARNING, logger="goofish_bridge"):
        reply = generate_reply(settings, "能退吗", knowledge=kb, session=session)
    assert (reply.text, reply.knowledge_read) == ("二手不退不换哦", ())
    retry = session.calls[1][1]["json"]
    assert "tools" not in retry and "二手不退不换" in retry["messages"][0]["content"]
    assert "不支持按需读取知识库" in caplog.text
    # 之后同一地址和模型直接整份带上，不再先试工具。
    session = SequenceSession(ok("好"))
    generate_reply(settings, "能退吗", knowledge=kb, session=session)
    assert len(session.calls) == 1 and "tools" not in session.calls[0][1]["json"]


def test_tool_flow_other_errors_are_not_retried(settings):
    session = SequenceSession(Response(429, {}))
    with pytest.raises(AiError) as caught:
        generate_reply(settings, "能退吗", knowledge=big_kb(), session=session)
    assert caught.value.code == "RATE_LIMIT" and len(session.calls) == 1
    # 第二次仍要调工具（禁止后没有正文）时按空回复处理，不发送。
    session = SequenceSession(wants(tool_call('{"titles": ["发货"]}')), wants(tool_call('{"titles": ["退换"]}')))
    with pytest.raises(AiError) as caught:
        generate_reply(settings, "能退吗", knowledge=big_kb(), session=session)
    assert caught.value.code == "EMPTY" and len(session.calls) == 2


def test_ping_sends_short_request_and_truncation_counts_as_reachable(settings):
    session = FakeSession(Response(body={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}))
    ai_client.ping(settings, session=session)
    url, kwargs = session.calls[0]
    assert url == "https://api.deepseek.com/chat/completions" and session.trust_env is False
    assert kwargs["json"]["model"] == "deepseek-chat" and kwargs["json"]["max_tokens"] == 16
    with pytest.raises(AiError) as caught:
        ai_client.ping(settings, session=FakeSession(Response(401, {})))
    assert caught.value.code == "AUTH"


def test_provider_specific_params_are_applied_per_request(settings):
    session = FakeSession(ok("在的"))
    generate_reply(settings, "在吗", session=session)
    assert session.calls[0][1]["json"]["temperature"] == 0.6 and "reasoning_effort" not in session.calls[0][1]["json"]
    kimi = dataclasses.replace(settings, base_url="https://api.moonshot.cn/v1")
    session = FakeSession(ok("在的"))
    generate_reply(kimi, "在吗", session=session)
    payload = session.calls[0][1]["json"]
    assert "temperature" not in payload and payload["reasoning_effort"] == "low"
