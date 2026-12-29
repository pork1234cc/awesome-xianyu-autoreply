"""在临时工作台中检查右键操作，用页面内的剪贴板替身保护本机剪贴板。"""

import time
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from goofish_bridge.monitor_selection import save_selection
from goofish_bridge.store import Store
from tests import test_web_api

web_server = test_web_api.server


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        if Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe").is_file():
            instance = playwright.chromium.launch(channel="msedge")
        elif Path(playwright.chromium.executable_path).is_file():
            instance = playwright.chromium.launch()
        else:
            pytest.skip("需要本机 Edge 或 Playwright Chromium")
        yield instance
        instance.close()


@pytest.fixture
def page(browser, web_server, monkeypatch):
    monkeypatch.setenv("BITBROWSER_API_URL", "http://127.0.0.1:1")
    tab = browser.new_page()
    errors = []
    tab.on("pageerror", lambda error: errors.append(str(error)))
    tab.set_default_timeout(10000)
    tab.add_init_script("""Object.defineProperty(navigator, "clipboard", {value: {
        async writeText(text) { window.copied = text; },
        async read() { return [new ClipboardItem({"text/plain": new Blob(["粘贴内容"], {type:"text/plain"})})]; }
    }});""")
    tab.goto(f"{web_server.url}/#token={test_web_api.TOKEN}")
    yield tab
    tab.close()
    assert not errors


def copy_text(page, target, expected, label="复制"):
    page.evaluate("window.copied = null")
    page.locator(target).click(button="right")
    action = page.get_by_role("button", name=label, exact=True).or_(
        page.get_by_role("menuitem", name=label, exact=True)
    )
    assert action.is_visible()
    action.click()
    assert page.evaluate("window.copied") == expected


def test_copy_chat_list_and_message(page):
    copy_text(page, ".acc-name", "小店")
    copy_text(page, ".ci-name", "小王", "复制昵称")
    copy_text(page, ".ci-prev", "在吗", "复制消息")
    page.locator(".ci-name").click(button="right")
    page.locator("#note-text").fill("周五联系")
    page.locator("#note-copy").click()
    assert page.locator("#note-text").is_visible()
    page.locator("#note-text").press("Enter")
    copy_text(page, ".ci-note", "周五联系", "复制备注")
    assert not page.locator("#transcript").is_visible()
    page.locator(".ci-name").click()
    copy_text(page, "#chat-header strong", "小王")
    copy_text(page, ".bub", "在吗")
    page.locator("#reply-text").fill("草稿")
    copy_text(page, "#reply-text", "草稿")
    assert page.locator("#reply-text").input_value() == "草稿"


def test_hidden_shop_disappears_from_open_chat_and_stage_counts(page, web_server, tmp_path):
    test_web_api.seed_workbench_shops(tmp_path, 2)
    save_selection(tmp_path, ["p2"])
    page.reload()
    expect(page.locator(".ci")).to_have_count(2)
    page.locator(".ci-name").filter(has_text="小王").click()
    expect(page.locator(".bub")).to_have_text("在吗")
    page.locator("#reply-text").fill("原店铺的回复")
    # 在“全部账号”查看 A1 时，服务停止，A1 没有勾选。这里只刷新状态，模拟会话请求尚未返回。
    web_server.alive = False
    page.evaluate("refreshStatus()")
    expect(page.locator("#transcript")).to_be_hidden()
    expect(page.locator("#reply-form")).to_be_hidden()
    expect(page.locator("#ctx-body")).to_be_hidden()
    expect(page.locator(".ci-name")).to_have_text("买家2")
    expect(page.locator("#stage-tabs .n").first).to_have_text("1")
    page.locator(".ci-name").click()
    expect(page.locator(".bub")).to_have_text("消息2")
    expect(page.locator("#reply-text")).to_have_value("")
    save_selection(tmp_path, [])
    page.evaluate("refreshStatus()")
    expect(page.locator(".ci")).to_have_count(0)
    expect(page.locator("#stage-tabs .n").first).to_have_text("0")
    expect(page.locator("#list-auto")).to_be_disabled()
    expect(page.locator("#list-ship")).to_be_disabled()
    save_selection(tmp_path, ["p1"])
    page.evaluate("refreshStatus()")
    expect(page.locator(".ci-name")).to_have_text("小王")


def test_switching_monitored_shop_ignores_late_chat_list(page, web_server, tmp_path):
    test_web_api.seed_workbench_shops(tmp_path, 2)
    web_server.alive = False
    save_selection(tmp_path, ["p1"])
    page.reload()
    page.locator(".acc-name").click()
    expect(page.locator("#list-title")).to_have_text("小店")
    page.locator(".ci-name").click()
    expect(page.locator(".bub")).to_have_text("在吗")
    # 刻意延后一次会话查询的返回，切换店铺后再放行。
    page.evaluate("""async () => {
        const original = window.fetch;
        const ready = Promise.withResolvers(), release = Promise.withResolvers();
        window.fetch = async (...args) => {
            if (!String(args[0]).startsWith("/api/chats?")) return original(...args);
            window.fetch = original;
            const response = await original(...args);
            ready.resolve();
            await release.promise;
            return response;
        };
        const pending = refreshChats();
        window.finishOldQuery = () => { release.resolve(); return pending; };
        await ready.promise;
    }""")
    save_selection(tmp_path, ["p2"])
    page.evaluate("refreshStatus()")
    expect(page.locator("#list-title")).to_have_text("全部账号")
    expect(page.locator(".ci-name")).to_have_text("买家2")
    page.evaluate("finishOldQuery()")
    expect(page.locator(".ci-name")).to_have_text("买家2")
    expect(page.locator("#transcript")).to_be_hidden()


def test_note_save_and_delete_only_affect_right_clicked_chat(page, tmp_path):
    seed = Store(tmp_path / "bridge.sqlite")
    try:
        now = time.time()
        seed.ingest(dict(account_key="A1", account_uid="uid-a", source_message_id="m2", customer_uid="buyer",
                         cid="other", text="第二件商品", source_time=now, received_at=now, parse_state="OK",
                         message_type="text", customer_name="小王"))
    finally:
        seed.close()
    page.reload()
    first = page.locator(".ci").filter(has_text="在吗")
    other = page.locator(".ci").filter(has_text="第二件商品")
    first.click(button="right")
    page.locator('#note-flags [data-flag="blue"]').click()
    page.locator("#note-text").fill("周五联系")
    page.locator("#note-save").click()
    expect(first.locator(".ci-note")).to_have_text("周五联系")
    expect(other.locator(".ci-note, [data-flag]")).to_have_count(0)

    other.click(button="right")
    delete = page.locator("#note-save + #note-delete")
    expect(delete).to_be_disabled()
    expect(page.locator("#note-text")).to_have_value("")
    page.locator("#note-text").fill("等待发货")
    page.locator("#note-text").press("Enter")
    expect(other.locator(".ci-note")).to_have_text("等待发货")
    first.click(button="right")
    delete.click()
    expect(delete).to_have_text("确认删除")
    # 换到另一条会话时，不能沿用之前的删除确认。
    page.keyboard.press("Escape")
    other.click(button="right")
    expect(delete).to_have_text("删除")
    page.keyboard.press("Escape")
    first.click(button="right")
    delete.click()
    delete.click()
    expect(page.locator("#note-dialog")).to_be_hidden()
    expect(first.locator(".ci-note, [data-flag]")).to_have_count(0)
    expect(other.locator(".ci-note")).to_have_text("等待发货")
    page.reload()
    expect(other.locator(".ci-note")).to_have_text("等待发货")
    expect(first.locator(".ci-note, [data-flag]")).to_have_count(0)
    expect(page.locator(".ci.un")).to_have_count(2)
    expect(page.locator("#transcript")).to_be_hidden()


def test_note_delete_failure_preserves_draft_and_allows_retry(page):
    page.locator(".ci").click(button="right")
    page.locator('#note-flags [data-flag="green"]').click()
    page.locator("#note-save").click()
    page.locator('.ci [data-flag="green"]').click(button="right")
    page.locator("#note-text").fill("尚未保存")
    page.route("**/api/chats/note", lambda route: route.fulfill(json={"ok": False}), times=1)
    delete = page.locator("#note-delete")
    delete.click()
    delete.click()
    expect(page.locator("#toast")).to_contain_text("备注删除失败")
    expect(page.locator("#note-text")).to_have_value("尚未保存")
    expect(page.locator('.ci [data-flag="green"]')).to_be_visible()
    expect(delete).to_have_text("删除")
    delete.click()
    delete.click()
    expect(page.locator("#note-dialog")).to_be_hidden()
    expect(page.locator(".ci .ci-note, .ci [data-flag]")).to_have_count(0)


def test_cut_does_not_lose_text_if_clipboard_fails(page):
    page.evaluate("() => { navigator.clipboard.writeText = async () => { throw new DOMException(); }; }")
    box = page.locator("#chat-name")
    box.fill("查找买家")
    box.select_text()
    box.click(button="right", position={"x": 48, "y": 14})
    page.get_by_role("menuitem", name="剪切").click()
    expect(page.locator("#toast")).to_contain_text("剪切失败")
    assert box.input_value() == "查找买家"


def test_copy_cell_selection_and_dialog_fields(page, web_server):
    item = {
        "item_id": "123456", "title": "整套课件", "notes": "第一行\n第二行",
        "auto_ship": True, "delivery_text": "发货说明", "account_key": "A1",
    }
    assert web_server.post("/api/items", item).json()["ok"]
    page.locator(".acc-name").wait_for()
    page.locator('[data-tab="items"]').click()
    copy_text(page, "#item-notes td:nth-child(2)", "123456")
    copy_text(page, "#item-notes td:nth-child(3)", "整套课件")
    page.locator("#item-notes td:nth-child(2)").evaluate("""cell => {
        getSelection().setBaseAndExtent(cell.firstChild, 2, cell.nextElementSibling.firstChild, 2);
    }""")
    copy_text(page, "#item-notes td:nth-child(2)", "3456\t整套", "复制所选")
    page.locator("#item-notes .ops button").first.click()
    copy_text(page, "#item-title", "编辑商品资料")
    page.locator('#item-form [name="item_id"]').click(button="right")
    assert page.get_by_role("menuitem").all_text_contents() == ["复制"]
    page.keyboard.press("Escape")
    copy_text(page, "#item-form select", "小店")
    notes = page.locator('#item-form [name="notes"]')
    copy_text(page, '#item-form [name="notes"]', item["notes"])
    notes.select_text()
    notes.click(button="right", position={"x": 16, "y": 14})
    page.get_by_role("menuitem", name="剪切").click()
    assert page.evaluate("window.copied") == item["notes"]
    assert notes.input_value() == ""
    notes.click(button="right")
    page.get_by_role("menuitem", name="粘贴").click()
    expect(notes).to_have_value("粘贴内容")
    notes.click(button="right")
    page.keyboard.press("Escape")
    assert not page.locator("#chat-menu").is_visible()
    assert page.locator("#item-dialog").is_visible()


def test_share_card_and_image_keep_special_actions(page):
    messages = [
        {"role": "buyer", "item_card": {"item_id": "123", "title": "课件", "price": "9.9"}},
        {"role": "buyer", "image_url": "https://img.alicdn.com/example.png"},
    ]
    page.route("https://img.alicdn.com/**", lambda route: route.fulfill(
        content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"/>'
    ))
    page.route("**/api/transcript?*", lambda route: route.fulfill(json={"ok": True, "messages": messages}))
    page.locator(".ci-name").click()
    copy_text(page, ".share-name", "课件", "复制商品标题")
    copy_text(page, ".share-price", "¥9.9", "复制价格")
    copy_text(page, ".share-name", "https://www.goofish.com/item?id=123", "复制商品链接")
    page.locator("img.chat-image").click(button="right")
    assert page.get_by_role("menuitem").all_text_contents() == ["复制图片", "图片另存为…"]


def test_key_field_only_allows_paste_even_when_revealed(page):
    page.route("**/api/settings/local-clis", lambda route: route.fulfill(json={"ok": True, "clis": []}))
    page.locator('[data-tab="settings"]').click()
    page.locator('[data-section="ai"]').click()
    page.locator("#set-ai-provider").select_option("custom")
    key = page.locator("#set-ai-key")
    key.fill("模拟输入")
    for field_type in ("password", "text"):
        if field_type == "text":
            page.locator("#settings-key-toggle").click()
        assert key.get_attribute("type") == field_type
        key.select_text()
        key.click(button="right", position={"x": 14, "y": 14})
        assert page.get_by_role("menuitem").all_text_contents() == ["粘贴"]
        page.keyboard.press("Escape")


def test_copy_order_time_follows_selected_order(page):
    page.set_viewport_size({"width": 1440, "height": 900})
    start = page.evaluate("new Date(2026, 11, 28, 14, 30, 10).getTime() / 1000")
    orders = [
        {"order_id": "1111111", "ordered_at": start, "first_seen_at": start + 300},
        {"order_id": "2222222", "first_card_at": start + 60, "first_seen_at": start + 300},
        {"order_id": "3333333", "first_seen_at": start + 120},
    ]
    page.route("**/api/orders?*", lambda route: route.fulfill(json={
        "ok": True, "orders": orders, "default_order_id": "", "shipments": [], "items": {}, "role": "seller",
    }))
    page.locator(".ci-name").click()
    selector = page.locator("#ship-select")
    stamp = page.locator("#ship-order-time")
    expect(selector).to_be_visible()
    expect(stamp).to_be_hidden()
    selector.select_option("1111111")
    copy_text(page, "#ship-order-time", "下单时间 2026/12/28 14:30:10")
    selector.select_option("2222222")
    expect(stamp).to_have_text("首条订单消息 2026/12/28 14:31:10")
    selector.select_option("3333333")
    expect(stamp).to_have_text("首次识别时间 2026/12/28 14:32:10")
    selector.select_option("manual")
    page.locator("#ship-order").fill("4444444")
    expect(stamp).to_be_hidden()
    expect(stamp).to_have_text("")
