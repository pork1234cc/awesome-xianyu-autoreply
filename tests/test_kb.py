"""知识库待补充：收集原始问答、AI 整理结果校验、建议的合并与处理、采纳写入知识库和商品资料。"""

import json

import pytest

from goofish_bridge import kb_harvest, knowledge
from goofish_bridge.ai_client import AiError, AiSettings
from goofish_bridge.store import Store


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path / "bridge.sqlite")
    instance.bind_account("A1", "uid-a", "账号一", now=100)
    yield instance
    instance.close()


def incoming(store, source, text, received, cid="chat", item=""):
    return store.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id=source, customer_uid="buyer",
                             cid=cid, text=text, source_time=received, received_at=received, parse_state="OK",
                             message_type="text_or_summary", item_id=item, offline=False))


def send(store, task, now):
    store.state("A1", "ONLINE")
    store.claim_reply("A1", f"req-{task}", f"uuid-{task}", now=now)
    store.finish_reply(task, "SERVER_ACCEPTED", f"server-{task}")


# ---------- 收集 ----------
def test_candidates_collect_unanswered_ai_and_human_answers(store):
    unclear = incoming(store, "m1", "能开发票吗", 1000, item="777")
    [task] = store.enqueue_auto_reply(unclear, ["我确认一下稍后回复您"], "ai", now=1001)
    send(store, task, 1002)
    answered = incoming(store, "m2", "这个是什么轴", 1010, item="777")
    # AI 正常答上的不收集。
    [task] = store.enqueue_auto_reply(answered, ["青轴哦"], "ai", now=1011)
    send(store, task, 1012)
    # 本人在本程序回复（两条合并）和在闲鱼 App 回复都算人工回答。
    local = incoming(store, "m3", "包邮吗", 1100, cid="chat2")
    first = store.enqueue_local_reply("A1", "chat2", "buyer", "江浙沪包邮", now=1110)
    send(store, first["task_id"], 1111)
    second = store.enqueue_local_reply("A1", "chat2", "buyer", "偏远地区不包", now=1120)
    send(store, second["task_id"], 1121)
    incoming(store, "m4", "可以自提吗", 1200, cid="chat3")
    store.record_app_reply("A1", "uid-a", "chat3", "app-1", "不支持自提", now=1210)
    # 超过 30 分钟才回复的不配对；图片不算。
    incoming(store, "m5", "在吗", 2000, cid="chat4")
    store.record_app_reply("A1", "uid-a", "chat4", "app-2", "在的", now=4000)
    store.record_app_reply("A1", "uid-a", "chat3", "app-3", "[图片]", now=1220)
    assert local
    candidates = store.kb_candidates(0, 5000)
    assert [(c["kind"], c["question"], c["answer"], c["item_id"]) for c in candidates] == [
        ("unanswered", "能开发票吗", "", "777"),
        ("answered", "包邮吗", "江浙沪包邮\n偏远地区不包", ""),
        ("answered", "可以自提吗", "不支持自提", ""),
    ]
    # 只取时间窗内的，且按 limit 取最近的。
    assert [c["question"] for c in store.kb_candidates(1105, 5000)] == ["包邮吗", "可以自提吗"]
    assert [c["question"] for c in store.kb_candidates(0, 5000, limit=1)] == ["可以自提吗"]


def test_harvest_time_and_suggestion_lifecycle(store):
    assert store.kb_harvest_at() == 0
    store.set_kb_harvest_at(1234.5)
    assert store.kb_harvest_at() == 1234.5
    base = {"target": "knowledge", "item_id": "", "answer": "", "conflict": ""}
    added = store.add_kb_suggestions([base | {"question": "能开发票吗", "asked": 2},
                                      base | {"question": "包邮吗", "answer": "江浙沪包邮", "asked": 1}], now=10)
    assert added == 2
    # 同一问题再次整理出来时合并：次数相加，原答案为空时用新答案。
    assert store.add_kb_suggestions([base | {"question": "能开发票吗", "answer": "不开发票", "asked": 1}], now=20) == 0
    rows = store.kb_suggestions()
    assert [(r["question"], r["answer"], r["asked"]) for r in rows] == [("能开发票吗", "不开发票", 3), ("包邮吗", "江浙沪包邮", 1)]
    first, second = rows
    assert store.close_kb_suggestion(first["id"], "ignored") is True
    assert store.close_kb_suggestion(first["id"], "adopted") is False
    assert store.close_kb_suggestion(second["id"], "adopted") is True
    assert store.kb_suggestions() == []
    # 已忽略的告诉 AI 不再提出；已采纳的已在知识库里，不重复列出。
    assert store.kb_known_questions() == ["能开发票吗"]
    with pytest.raises(ValueError):
        store.close_kb_suggestion(first["id"], "pending")


def test_item_suggestion_shows_title_and_append_note(store):
    store.save_item_note("777", "原资料", title="机械键盘", price="199")
    store.add_kb_suggestions([{"target": "item", "item_id": "777", "question": "什么轴", "answer": "青轴",
                               "asked": 1, "conflict": ""}])
    assert store.kb_suggestions()[0]["item_title"] == "机械键盘"
    assert store.append_item_note("777", "问：什么轴\n答：青轴")["notes"] == "原资料\n问：什么轴\n答：青轴"
    # 没有资料的商品新建一条。
    assert store.append_item_note("888", "问：a\n答：b")["notes"] == "问：a\n答：b"
    with pytest.raises(ValueError, match="精简"):
        store.append_item_note("777", "字" * 2000)


# ---------- 整理 ----------
def settings():
    return AiSettings(enabled=True, base_url="https://api.deepseek.com", api_key="k", model="m", timeout=30,
                      temperature=0.6, max_bargain_rounds=3, context_messages=10, max_reply_chars=120,
                      bargain_final_reply="x")


class Response:
    status_code = 200

    def __init__(self, content):
        self.content = content

    def json(self):
        return {"choices": [{"message": {"content": self.content}, "finish_reason": "stop"}]}


class Session:
    trust_env = True

    def __init__(self, content):
        self.content, self.calls = content, []

    def post(self, url, **kwargs):
        self.calls.append(kwargs)
        return Response(self.content)


CANDIDATES = [{"kind": "unanswered", "question": "能开发票吗", "answer": "", "item_id": "777"},
              {"kind": "answered", "question": "包邮吗", "answer": "江浙沪包邮", "item_id": ""}]


def test_organize_sends_materials_and_parses_suggestions():
    content = json.dumps({"suggestions": [
        {"target": "knowledge", "item_id": "", "question": "能开发票吗", "answer": "", "asked": 2, "conflict": ""},
        {"target": "item", "item_id": "777", "question": " 什么  轴 ", "answer": "青轴", "asked": "x"},
        {"target": "item", "item_id": "999", "question": "不在材料里的商品", "answer": "改为知识库"},
        {"target": "knowledge", "question": "联系方式", "answer": "加我微信 abc"},
        {"target": "other", "question": "无效归属"}, {"target": "knowledge", "question": " "}, "坏数据"]})
    session = Session(content)
    result = kb_harvest.organize(settings(), CANDIDATES, "## 发货\n当天发", {"777": "标题：键盘"}, ["已忽略的问题"],
                                 session=session)
    assert [(r["target"], r["item_id"], r["question"], r["answer"], r["asked"]) for r in result] == [
        ("knowledge", "", "能开发票吗", "", 2), ("item", "777", "什么 轴", "青轴", 1),
        ("knowledge", "", "不在材料里的商品", "改为知识库", 1), ("knowledge", "", "联系方式", "", 1)]
    payload = session.calls[0]["json"]
    system, user = payload["messages"][0]["content"], payload["messages"][1]["content"]
    assert payload["response_format"] == {"type": "json_object"} and payload["max_tokens"] == 8192
    assert "## 发货\n当天发" in system and "商品 ID 777：\n标题：键盘" in system and "- 已忽略的问题" in system
    assert "[1] 未答上 | 商品 ID：777 | 问：能开发票吗" in user and "[2] 人工回答 | 商品 ID：无 | 问：包邮吗 | 答：江浙沪包邮" in user
    assert session.trust_env is False and session.calls[0]["timeout"] == kb_harvest.ORGANIZE_TIMEOUT


@pytest.mark.parametrize("content", ["不是 JSON", "[]", json.dumps({"suggestions": "x"}), None])
def test_organize_rejects_unparseable_output(content):
    with pytest.raises(AiError, match="格式无法解析"):
        kb_harvest.organize(settings(), CANDIDATES, "", {}, [], session=Session(content))


class ScriptedSession(Session):
    """按调用顺序返回：字符串为模型输出，"TRUNCATED" 表示该次输出被截断。"""

    def __init__(self, outputs):
        super().__init__("")
        self.outputs = list(outputs)

    def post(self, url, **kwargs):
        self.calls.append(kwargs)
        output = self.outputs.pop(0)
        response = Response(output)
        if output == "TRUNCATED":
            response.json = lambda: {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}
        return response


def suggestion_json(*questions):
    return json.dumps({"suggestions": [{"target": "knowledge", "question": q, "answer": "答"} for q in questions]})


def test_organize_in_batches_and_tells_later_batches_earlier_questions(monkeypatch):
    monkeypatch.setattr(kb_harvest, "BATCH_SIZE", 2)
    materials = [{"kind": "answered", "question": f"问{i}", "answer": "答", "item_id": ""} for i in range(3)]
    session = ScriptedSession([suggestion_json("甲"), suggestion_json("乙")])
    result = kb_harvest.organize(settings(), materials, "", {}, ["旧"], session=session)
    assert [r["question"] for r in result] == ["甲", "乙"] and len(session.calls) == 2
    second_system = session.calls[1]["json"]["messages"][0]["content"]
    assert "- 旧\n- 甲" in second_system and "[1] 人工回答 | 商品 ID：无 | 问：问2" in session.calls[1]["json"]["messages"][1]["content"]


def test_truncated_batch_is_split_in_half(monkeypatch):
    monkeypatch.setattr(kb_harvest, "MIN_SPLIT", 2)
    materials = [{"kind": "answered", "question": f"问{i}", "answer": "答", "item_id": ""} for i in range(6)]
    session = ScriptedSession(["TRUNCATED", suggestion_json("甲"), suggestion_json("乙")])
    assert [r["question"] for r in kb_harvest.organize(settings(), materials, "", {}, [], session=session)] == ["甲", "乙"]
    # 拆到不超过 MIN_SPLIT 条仍截断就报错，不无限重试。
    session = ScriptedSession(["TRUNCATED", "TRUNCATED"])
    with pytest.raises(AiError, match="过长被截断"):
        kb_harvest.organize(settings(), materials[:4], "", {}, [], session=session)
    assert len(session.calls) == 2


def test_organize_requires_ai():
    disabled = AiSettings.from_config({})
    with pytest.raises(AiError, match="AI 模型"):
        kb_harvest.organize(disabled, CANDIDATES, "", {}, [], session=Session("{}"))


# ---------- 写入知识库常见问题 ----------
def test_add_faq_inserts_into_existing_section_with_backup(tmp_path):
    path = tmp_path / "知识库.md"
    path.write_bytes("# 发货\n当天发\n\n# 常见问题\n- 问：a 答：b\n\n# 退换\n不退\n".encode())
    knowledge.add_faq(tmp_path, "能开发票吗", "个人闲置，\n不能开发票", now=1_764_000_000)
    assert path.read_text(encoding="utf-8") == (
        "# 发货\n当天发\n\n# 常见问题\n- 问：a 答：b\n- 问：能开发票吗 答：个人闲置， 不能开发票\n\n# 退换\n不退\n")
    assert len(list((tmp_path / "backups").iterdir())) == 1
    parsed = knowledge.Knowledge.parse(path.read_text(encoding="utf-8"))
    assert "能开发票吗" in next(s.body for s in parsed.sections if s.title == "常见问题")


def test_add_faq_creates_section_and_validates(tmp_path):
    knowledge.add_faq(tmp_path, "包邮吗", "江浙沪包邮")
    text = (tmp_path / "知识库.md").read_text(encoding="utf-8")
    assert text.startswith("<!--") and text.endswith("\n\n# 常见问题\n- 问：包邮吗 答：江浙沪包邮\n")
    with pytest.raises(ValueError, match="都要填写"):
        knowledge.add_faq(tmp_path, "问题", " ")
    (tmp_path / "知识库.md").write_bytes(("# 甲\n" + "字" * knowledge.MAX_CHARS).encode())
    with pytest.raises(ValueError, match="精简"):
        knowledge.add_faq(tmp_path, "问题", "答案")
