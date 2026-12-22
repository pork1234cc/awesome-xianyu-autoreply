"""删除账号：只在消息桥停止时执行，目录移入回收区，账号行与会话等业务数据一并删除，编号可复用。"""

import pytest

from goofish_bridge import account_admin, monitor_selection, ui_prefs
from goofish_bridge.account import account_lock, instance_lock
from goofish_bridge.config import TOMBSTONE, AccountPaths, Config, write_account_metadata
from goofish_bridge.store import Store


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path / "bridge.sqlite")
    instance.bind_account("A1", "uid-a", "账号一", now=100)
    instance.bind_account("A2", "uid-b", "账号二", now=100)
    instance.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="m1", customer_uid="buyer",
                         cid="chat", text="在吗", source_time=1000, received_at=1000, parse_state="OK",
                         message_type="text", customer_name="小王"))
    yield instance
    instance.close()


def account_dir(root, key, profile=""):
    paths = AccountPaths(root, key)
    write_account_metadata(paths, {"key": key, "name": f"店{key}", "expected_uid": "", "data_dir": f"./accounts/{key}",
                                   **({"bitbrowser_profile_id": profile} if profile else {})})
    paths.file("cookies.json").write_text("{}", encoding="utf-8")
    return paths


ACCOUNT_TABLES = ("inbox_messages", "reply_tasks", "feishu_cards", "chat_state", "shipments", "auto_reply_log",
                  "keyword_rules", "default_replies", "item_notes")


def seed_account_data(store, key, uid, item):
    """给账号写入规则、默认回复、商品资料、本地回复、发货申请和自动回复决策。"""
    store.save_keyword_rule("account", "包邮", "包邮的", account_key=key)
    store.save_keyword_rule("item", "尺寸", "均码", account_key=key, item_id=item)
    store.save_default_reply("account", "稍等", account_key=key)
    store.save_item_note(item, "全新", account_key=key)
    cid = "chat" if key == "A1" else "chat2"
    store.ingest(dict(account_key=key, account_uid=uid, source_message_id=f"{key}-m9", customer_uid="buyer",
                      cid=cid, text="还在吗", source_time=1001, received_at=1001, parse_state="OK",
                      message_type="text", customer_name="小王"))
    store.enqueue_local_reply(key, cid, "buyer", "稍等")
    store.request_shipment(key, cid, "1234567")
    inbox = store.db.execute("SELECT * FROM inbox_messages WHERE account_key=? LIMIT 1", (key,)).fetchone()
    with store.db:
        store._log_auto_reply_locked(inbox, "SKIPPED")


def counts(store, key):
    result = {table: store.db.execute(f"SELECT count(*) FROM {table} WHERE account_key=?", (key,)).fetchone()[0]
              for table in ACCOUNT_TABLES}
    result["feishu_outbox"] = store.db.execute(
        "SELECT count(*) FROM feishu_outbox WHERE inbox_message_id IN "
        "(SELECT id FROM inbox_messages WHERE account_key=?) OR card_key LIKE ?", (key, f"{key}:%")).fetchone()[0]
    return result


def test_store_delete_removes_account_and_purges_data(store):
    seed_account_data(store, "A1", "uid-a", "1001")
    seed_account_data(store, "A2", "uid-b", "2001")
    store.set_auto_reply_enabled("", True)
    before = counts(store, "A2")
    assert all(before.values()) and all(counts(store, "A1").values())
    result = store.delete_account("A1", now=200)
    assert result == {"name": "账号一", "cancelled_replies": 1, "cancelled_shipments": 1}
    assert store.active_account_keys() == ["A2"] and store.auto_reply_enabled("A1") is False
    # 账号行、会话、发货、决策、飞书投递及专属规则和商品资料全部删除，其他账号不受影响。
    assert not any(counts(store, "A1").values()) and counts(store, "A2") == before
    assert store.chat_transcript("A1", "chat", "buyer") == []
    assert [c["account_key"] for c in store.list_chats()] == ["A2"] and store.list_chats("A1") == []
    for action in (lambda: store.account("A1"),
                   lambda: store.enqueue_local_reply("A1", "chat", "buyer", "好"),
                   lambda: store.request_shipment("A1", "chat", "7654321"),
                   lambda: store.set_auto_reply_enabled("A1", True),
                   lambda: store.delete_account("A1")):
        with pytest.raises(ValueError, match="账号未初始化"):
            action()
    # 编号可复用给另一个闲鱼号，新账号不带旧数据；同一闲鱼号也可用其他编号重新接入。
    store.bind_account("A1", "uid-new", "新账号", now=300)
    assert store.account("A1")["expected_uid"] == "uid-new" and store.list_chats("A1") == []
    store.bind_account("A3", "uid-a", "账号一", now=300)


def test_reopen_removes_accounts_deleted_by_old_version(tmp_path, store):
    seed_account_data(store, "A1", "uid-a", "1001")
    seed_account_data(store, "A2", "uid-b", "2001")
    before = counts(store, "A2")
    # 旧版删除账号只把账号行标记为删除，数据保留。
    with store.db:
        store.db.execute("""UPDATE accounts SET deleted_at=200,deleted_uid=expected_uid,expected_uid='deleted:A1'
          WHERE account_key='A1'""")
    store.close()
    reopened = Store(tmp_path / "bridge.sqlite")
    try:
        assert not any(counts(reopened, "A1").values()) and counts(reopened, "A2") == before
        assert reopened.active_account_keys() == ["A2"]
    finally:
        reopened.close()


def test_delete_moves_directory_unselects_window_and_releases_key(tmp_path, store):
    account_dir(tmp_path, "A1", profile="p1")
    monitor_selection.save_selection(tmp_path, ["p1", "p2"])
    ui_prefs.save(tmp_path, "syncAccounts", ["A1", "A2"])
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "worker-A1.log").write_text("旧日志", encoding="utf-8")
    (tmp_path / "logs" / "worker-A10.log").write_text("其他账号", encoding="utf-8")
    result = account_admin.delete_account(tmp_path, store, "A1", now=200)
    moved = tmp_path / result["moved_to"]
    assert result["cancelled_replies"] == 0 and (moved / "cookies.json").exists()
    assert (moved / "worker-A1.log").read_text(encoding="utf-8") == "旧日志"
    assert (tmp_path / "logs" / "worker-A10.log").exists()
    assert monitor_selection.load_selection(tmp_path) == ["p2"]
    assert ui_prefs.load(tmp_path)["syncAccounts"] == ["A2"]
    # 账号行和编号目录都已移除，编号可复用。
    assert not AccountPaths(tmp_path, "A1").directory.exists()
    with pytest.raises(ValueError, match="账号未初始化"):
        store.account("A1")


def test_interrupted_delete_is_finished_when_bridge_starts(tmp_path, store, monkeypatch):
    """目录已移走、业务库没删完时，启动消息桥补删账号并释放编号；仍有账号文件的目录不动。"""
    account_dir(tmp_path, "A1")

    def busy(key, now=None):
        raise RuntimeError("库忙")

    monkeypatch.setattr(store, "delete_account", busy)
    with pytest.raises(RuntimeError):
        account_admin.delete_account(tmp_path, store, "A1")
    monkeypatch.undo()
    assert AccountPaths(tmp_path, "A1").file(TOMBSTONE).exists() and store.account("A1")
    account_dir(tmp_path, "A2").file(TOMBSTONE).write_text("{}", encoding="utf-8")
    account_admin.clear_deleted(tmp_path, store)
    assert not AccountPaths(tmp_path, "A1").directory.exists()
    with pytest.raises(ValueError, match="账号未初始化"):
        store.account("A1")
    assert AccountPaths(tmp_path, "A2").file("account.json").exists() and store.account("A2")


def test_delete_refuses_while_bridge_or_login_holds_lock(tmp_path, store):
    paths = account_dir(tmp_path, "A1")
    with instance_lock(tmp_path), pytest.raises(ValueError, match="停止服务"):
        account_admin.delete_account(tmp_path, store, "A1")
    with account_lock(paths), pytest.raises(ValueError, match="登录或验证进程"):
        account_admin.delete_account(tmp_path, store, "A1")
    assert paths.file("account.json").exists() and store.account("A1")["deleted_at"] == 0


def test_delete_disk_only_account_and_resume_after_partial_failure(tmp_path, store, monkeypatch):
    account_dir(tmp_path, "A5")
    assert account_admin.delete_account(tmp_path, store, "A5")["name"] == "店A5"
    for key in ("A5", "A9"):
        with pytest.raises(ValueError, match="账号不存在"):
            account_admin.delete_account(tmp_path, store, key)
    # 目录已移走但业务库删除失败时，再次删除只补完。
    account_dir(tmp_path, "A2")

    def busy(key, now=None):
        raise RuntimeError("库忙")

    monkeypatch.setattr(store, "delete_account", busy)
    with pytest.raises(RuntimeError):
        account_admin.delete_account(tmp_path, store, "A2")
    monkeypatch.undo()
    assert account_admin.delete_account(tmp_path, store, "A2")["moved_to"] == ""
    assert store.active_account_keys() == ["A1"] and not AccountPaths(tmp_path, "A2").directory.exists()


def test_released_key_is_reused_by_sync(tmp_path, store):
    from goofish_bridge.account_sync import sync_accounts
    from tests.test_account_sync import setup_sync

    path, api = setup_sync(tmp_path)
    account_dir(tmp_path, "A1")
    account_dir(tmp_path, "A3")
    account_admin.delete_account(tmp_path, store, "A1")
    # 空出的 A1 先用，A3 仍是已有账号目录，新账号跳过它。
    result = sync_accounts(Config.load(path), api)
    assert sorted(a["key"] for a in result.raw["accounts"] if a.get("bitbrowser_profile_id")) == [
        "A1", "A2", "A4", "A5", "A6"]
