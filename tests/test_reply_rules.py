"""自动回复规则：关键词校验、范围优先级、精确与包含匹配、变量分段及规则持久化。"""

import pytest

from goofish_bridge import reply_rules
from goofish_bridge.reply_rules import (
    match_keyword,
    normalize_keywords,
    normalize_scope,
    pick_default,
    render,
)
from goofish_bridge.store import Store


def rule(rule_id, keywords, reply="答", scope="global", account_key="", item_id="",
         match_mode="contains", enabled=True, created_at=1.0):
    return dict(rule_id=rule_id, scope=scope, account_key=account_key, item_id=item_id, keywords=keywords,
                match_mode=match_mode, reply=reply, enabled=enabled, created_at=created_at)


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path / "bridge.sqlite")
    instance.bind_account("A1", "uid-a", "账号一", now=100)
    instance.bind_account("A2", "uid-b", "账号二", now=100)
    yield instance
    instance.close()


def test_keywords_split_trim_and_case_insensitive_dedupe():
    assert normalize_keywords("包邮\n 运费 ,邮费，包邮、HELLO|hello") == ["包邮", "运费", "邮费", "HELLO"]
    assert normalize_keywords(["  在吗 ", "", "在吗"]) == ["在吗"]


@pytest.mark.parametrize("raw", ["", " ,，\n", [], None])
def test_keywords_reject_empty(raw):
    with pytest.raises(ValueError, match="至少需要一个关键词"):
        normalize_keywords(raw)


def test_keywords_reject_overlong_and_too_many():
    with pytest.raises(ValueError, match="不能超过"):
        normalize_keywords("长" * (reply_rules.MAX_KEYWORD_LENGTH + 1))
    with pytest.raises(ValueError, match="最多"):
        normalize_keywords([f"词{i}" for i in range(reply_rules.MAX_KEYWORDS + 1)])


@pytest.mark.parametrize("args", [("global", "A1", ""), ("global", "", "item"), ("account", "", ""),
                                  ("account", "A1", "item"), ("item", "A1", ""), ("other", "", "")])
def test_scope_rejects_inconsistent_targets(args):
    with pytest.raises(ValueError):
        normalize_scope(*args)


def test_scope_priority_item_then_account_then_global():
    rules = [rule("g", ["发货"], "全局"), rule("a", ["发货"], "账号", "account", "A1"),
             rule("i", ["发货"], "商品", "item", "", "item-1")]
    assert match_keyword(rules, "什么时候发货", "A1", "item-1").reply == "商品"
    assert match_keyword(rules, "什么时候发货", "A1").reply == "账号"
    assert match_keyword(rules, "什么时候发货", "A2", "item-2").reply == "全局"


def test_item_rule_bound_to_account_does_not_leak_to_other_account():
    rules = [rule("i", ["发货"], "商品", "item", "A1", "item-1")]
    assert match_keyword(rules, "发货", "A2", "item-1") is None
    assert match_keyword(rules, "发货", "A1", "item-1").rule_id == "i"


def test_longest_keyword_wins_then_creation_order():
    rules = [rule("short", ["发货"], created_at=1), rule("long", ["什么时候发货"], created_at=2),
             rule("same", ["发货"], created_at=3)]
    match = match_keyword(rules, "请问什么时候发货", "A1")
    assert (match.rule_id, match.keyword) == ("long", "什么时候发货")
    assert match_keyword(rules[::2], "发货吗", "A1").rule_id == "short"


def test_disabled_rules_are_ignored_and_no_match_returns_none():
    rules = [rule("off", ["包邮"], enabled=False)]
    assert match_keyword(rules, "包邮吗", "A1") is None
    assert match_keyword([], "包邮吗", "A1") is None


def test_exact_mode_ignores_edge_punctuation_but_not_longer_sentences():
    rules = [rule("hi", ["在吗", "Hello"], match_mode="exact")]
    for text in ("在吗", " 在吗？", "在吗~", "hello!", "HELLO"):
        assert match_keyword(rules, text, "A1").rule_id == "hi"
    assert match_keyword(rules, "在吗，这个能便宜点吗", "A1") is None


def test_common_rules_route_typical_questions():
    rules = [rule(str(i), r["keywords"], r["reply"], match_mode=r["match_mode"], created_at=i)
             for i, r in enumerate(reply_rules.COMMON_KEYWORD_RULES)]
    expected = {"在吗？": "在的", "还在吗": "宝贝还在", "有货吗亲": "宝贝还在", "包邮吗": "运费以商品页面",
                "多久发货呀": "尽快安排发货", "能面交吗": "面交或自提", "收到坏了怎么办": "第一时间帮您处理"}
    for text, prefix in expected.items():
        assert prefix in match_keyword(rules, text, "A1").reply, text
    # 打招呼带实际问题时不抢答，交给后续 AI 或默认回复。
    assert match_keyword(rules, "你好，能便宜点吗", "A1") is None


def test_render_substitutes_variables_and_splits_segments():
    reply = "{买家昵称}您好######我是{账号名称}###### "
    assert render(reply, "小王", "店铺一") == ["小王您好", "我是店铺一"]
    assert render("{买家昵称}好", None, None) == ["好"]
    assert render("") == []
    assert render("  ######  ") == []


def test_pick_default_prefers_item_then_account_then_global():
    defaults = [dict(scope="global", account_key="", item_id="", enabled=True, reply="全局"),
                dict(scope="account", account_key="A1", item_id="", enabled=True, reply="账号"),
                dict(scope="item", account_key="", item_id="item-1", enabled=False, reply="商品")]
    assert pick_default(defaults, "A1", "item-1")["reply"] == "账号"
    assert pick_default(defaults, "A2")["reply"] == "全局"
    assert pick_default([], "A1") is None


def test_store_keyword_rule_crud_preserves_creation_time(store):
    created = store.save_keyword_rule("account", "包邮,运费", "{买家昵称}您好", account_key="A1", now=10)
    assert created["keywords"] == ["包邮", "运费"] and created["enabled"] is True
    updated = store.save_keyword_rule("account", ["包邮"], "改了", account_key="A1",
                                      enabled=False, rule_id=created["rule_id"], now=20)
    assert (updated["created_at"], updated["updated_at"], updated["reply"]) == (10, 20, "改了")
    assert updated["enabled"] is False
    assert [r["rule_id"] for r in store.keyword_rules()] == [created["rule_id"]]
    assert store.delete_keyword_rule(created["rule_id"]) is True
    assert store.delete_keyword_rule(created["rule_id"]) is False
    assert store.keyword_rules() == []


def test_store_rejects_unknown_account_mode_and_missing_rule(store):
    with pytest.raises(ValueError, match="账号未初始化"):
        store.save_keyword_rule("account", "包邮", "答", account_key="A9")
    with pytest.raises(ValueError, match="匹配方式"):
        store.save_keyword_rule("global", "包邮", "答", match_mode="regex")
    with pytest.raises(ValueError, match="规则不存在"):
        store.save_keyword_rule("global", "包邮", "答", rule_id="missing")
    with pytest.raises(ValueError, match="不能超过"):
        store.save_keyword_rule("global", "包邮", "长" * (reply_rules.MAX_REPLY_LENGTH + 1))
    assert store.keyword_rules() == []


def test_store_allows_empty_keyword_reply_as_silent_match(store):
    saved = store.save_keyword_rule("global", "广告", "  ")
    assert saved["reply"] == "" and render(saved["reply"]) == []


def test_store_default_reply_upsert_and_once_per_chat_records(store):
    store.save_default_reply("global", "全局默认", now=1)
    saved = store.save_default_reply("global", "新的默认", once_per_chat=False, now=2)
    assert (saved["reply"], saved["once_per_chat"], len(store.default_replies())) == ("新的默认", False, 1)
    with pytest.raises(ValueError, match="不能为空"):
        store.save_default_reply("account", " ", account_key="A1")
    assert store.default_reply_used("A1", "uid-a", "chat") is False
    # 自动回复入队时与任务同一事务写入该记录；重复写入忽略。
    for now in (5, 6):
        store.db.execute("INSERT OR IGNORE INTO default_reply_records VALUES(?,?,?,?)", ("A1", "uid-a", "chat", now))
    assert store.default_reply_used("A1", "uid-a", "chat") is True
    assert store.default_reply_used("A2", "uid-b", "chat") is False
    assert store.delete_default_reply("global") is True
    assert store.default_replies() == []


def test_builtin_rules_seeded_once_and_never_over_existing_config(store, tmp_path):
    assert store.ensure_builtin_rules(now=100) == len(reply_rules.COMMON_KEYWORD_RULES)
    assert store.ensure_builtin_rules(now=200) == 0
    rules = store.keyword_rules()
    assert [r["keywords"] for r in rules] == [r["keywords"] for r in reply_rules.COMMON_KEYWORD_RULES]
    assert match_keyword(rules, "在吗", "A1").reply.startswith("在的")
    assert store.default_replies()[0]["once_per_chat"] is True
    # 用户删光内置规则后不再补回。
    for rule in rules:
        store.delete_keyword_rule(rule["rule_id"])
    store.delete_default_reply("global")
    assert store.ensure_builtin_rules() == 0 and store.keyword_rules() == [] and store.default_replies() == []

    other = Store(tmp_path / "other.sqlite")
    other.save_default_reply("global", "我自己的默认")
    assert other.ensure_builtin_rules() == 0 and other.keyword_rules() == []
    other.close()


def test_rule_tables_keep_schema_version_and_survive_reopen(tmp_path):
    path = tmp_path / "bridge.sqlite"
    first = Store(path)
    first.save_keyword_rule("global", "包邮", "答")
    first.close()
    second = Store(path)
    assert second.db.execute("PRAGMA user_version").fetchone()[0] == 4
    assert second.keyword_rules()[0]["keywords"] == ["包邮"]
    second.close()
