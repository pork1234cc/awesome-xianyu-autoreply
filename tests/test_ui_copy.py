"""在临时工作台中检查右键操作，用页面内的剪贴板替身保护本机剪贴板。"""

from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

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
