"""用临时工作台和模拟图片验证聊天记录的悬浮预览。"""

import pytest
from playwright.sync_api import expect

from tests import test_ui_copy

web_server = test_ui_copy.web_server
browser = test_ui_copy.browser
page = test_ui_copy.page


def open_pictures(page, messages, width, height):
    page.set_viewport_size({"width": 1440, "height": 900})
    picture = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
               '<rect width="100%" height="100%"/></svg>')
    for path in ("**/api/outgoing-image?*", "https://img.alicdn.com/**"):
        page.route(path, lambda route: route.fulfill(content_type="image/svg+xml", body=picture))
    page.route("**/api/transcript?*", lambda route: route.fulfill(json={"ok": True, "messages": messages}))
    page.locator(".ci-name").click()
    thumbs = page.locator("#transcript img.chat-image")
    expect(thumbs).to_have_count(len(messages))
    for thumb in thumbs.all():
        expect(thumb).to_have_js_property("naturalWidth", width)
    return thumbs.all()


@pytest.mark.parametrize(("message", "width", "height"), [
    ({"role": "buyer", "image_url": "https://img.alicdn.com/buyer.png"}, 1920, 1080),
    ({"role": "seller", "source": "app", "image_url": "https://img.alicdn.com/seller.png"}, 800, 1600),
    ({"role": "seller", "image_source": "local", "image_ref": "sample.png"}, 160, 120),
])
def test_hover_zoom_fits_window_without_moving_messages(page, message, width, height):
    thumb, = open_pictures(page, [message], width, height)
    original = thumb.bounding_box()
    thumb.hover()
    preview = page.locator("#chat-zoom img")
    expect(preview).to_be_visible(timeout=1500)
    assert preview.evaluate("img => img.currentSrc") == thumb.evaluate("img => img.currentSrc")
    box = preview.bounding_box()
    assert box["width"] > original["width"] and box["height"] > original["height"]
    assert box["width"] / box["height"] == pytest.approx(width / height, abs=0.01)
    assert 0 <= box["x"] < box["x"] + box["width"] <= page.viewport_size["width"]
    assert 0 <= box["y"] < box["y"] + box["height"] <= page.viewport_size["height"]
    assert thumb.bounding_box() == original
    if message["role"] == "buyer":
        assert box["x"] < page.locator("#chat-view").bounding_box()["x"]
    page.mouse.move(5, 5)
    expect(preview).to_be_hidden()


def test_zoom_click_escape_and_context_menu(page):
    thumb, = open_pictures(page, [{"role": "buyer", "image_url": "https://img.alicdn.com/buyer.png"}], 1200, 900)
    original = thumb.bounding_box()
    preview = page.locator("#chat-zoom img")
    thumb.hover()
    expect(preview).to_be_visible(timeout=1500)
    thumb.click(button="right")
    expect(preview).to_be_hidden()
    assert page.get_by_role("menuitem").all_text_contents() == ["复制图片", "图片另存为…"]
    page.keyboard.press("Escape")
    thumb.click()
    page.mouse.move(5, 5)
    expect(preview).to_be_visible()
    preview.click(button="right")
    assert page.get_by_role("menuitem").all_text_contents() == ["复制图片", "图片另存为…"]
    page.keyboard.press("Escape")
    expect(preview).to_be_visible()
    page.keyboard.press("Escape")
    expect(preview).to_be_hidden()
    assert thumb.bounding_box() == original


def test_pinned_long_image_scrolls_and_stays_closed_under_pointer(page):
    thumb, = open_pictures(page, [{"role": "seller", "image_url": "https://img.alicdn.com/long.png"}], 800, 3200)
    preview = page.locator("#chat-zoom img")
    thumb.click()
    expect(preview).to_be_visible()
    assert preview.bounding_box()["height"] > page.viewport_size["height"]
    page.locator("#chat-zoom").evaluate("el => el.scrollTop = 300")
    assert preview.bounding_box()["y"] < 0
    page.keyboard.press("Escape")
    # 关闭后鼠标仍在原缩略图上，等过悬停延迟也不应重新弹出。
    page.wait_for_timeout(400)
    assert not preview.is_visible()
    page.mouse.move(5, 5)
    thumb.hover()
    expect(preview).to_be_visible(timeout=1500)
    assert preview.bounding_box()["y"] > 0


def test_switch_images_and_lose_focus(page):
    messages = [
        {"role": "buyer", "image_url": "https://img.alicdn.com/first.png"},
        {"role": "seller", "image_url": "https://img.alicdn.com/second.png"},
    ]
    buyer, seller = open_pictures(page, messages, 640, 320)
    preview = page.locator("#chat-zoom img")
    buyer.hover()
    seller.hover()
    expect(preview).to_have_attribute("src", messages[1]["image_url"])
    buyer.hover()
    expect(preview).to_have_attribute("src", messages[0]["image_url"])
    page.evaluate("window.dispatchEvent(new Event('blur'))")
    expect(preview).to_be_hidden()
