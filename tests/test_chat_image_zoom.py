"""用临时工作台和模拟图片验证聊天记录的点击预览。"""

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
def test_only_click_zooms_without_moving_messages(page, message, width, height):
    thumb, = open_pictures(page, [message], width, height)
    original = thumb.bounding_box()
    thumb.hover()
    # 等过旧版的悬停延迟，避免仅因检查太快而通过。
    page.wait_for_timeout(400)
    frame = page.locator("#chat-zoom")
    expect(frame).to_be_hidden()
    thumb.click()
    preview = page.locator("#chat-zoom img")
    expect(preview).to_be_visible()
    assert preview.evaluate("img => img.currentSrc") == thumb.evaluate("img => img.currentSrc")
    box = preview.bounding_box()
    assert box["width"] > original["width"] and box["height"] > original["height"]
    assert box["width"] / box["height"] == pytest.approx(width / height, abs=0.01)
    assert thumb.bounding_box() == original
    for w, h in [(1440, 900), (1200, 720)]:
        page.set_viewport_size({"width": w, "height": h})
        bounds = frame.bounding_box()
        box = preview.bounding_box()
        for axis, size, limit in [("x", "width", w), ("y", "height", h)]:
            assert bounds[size] == pytest.approx(limit * 0.92, abs=1)
            assert box[size] <= bounds[size] + 1
            assert box[axis] + box[size] / 2 == pytest.approx(limit / 2, abs=1)
        assert box["width"] == pytest.approx(min(w * 0.92, h * 0.92 * width / height, width * 3), abs=1)
    preview.click()
    expect(frame).to_be_hidden()


def test_zoom_click_escape_and_context_menu(page):
    thumb, = open_pictures(page, [{"role": "buyer", "image_url": "https://img.alicdn.com/buyer.png"}], 1200, 900)
    original = thumb.bounding_box()
    preview = page.locator("#chat-zoom img")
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
    thumb.click(button="right")
    assert page.get_by_role("menuitem").all_text_contents() == ["复制图片", "图片另存为…"]


def test_long_image_scrolls_inside_preview_and_reopens_at_top(page):
    thumb, = open_pictures(page, [{"role": "seller", "image_url": "https://img.alicdn.com/long.png"}], 800, 3200)
    preview = page.locator("#chat-zoom img")
    thumb.click()
    expect(preview).to_be_visible()
    assert preview.bounding_box()["height"] > page.viewport_size["height"]
    frame = page.locator("#chat-zoom")
    assert frame.bounding_box()["height"] < page.viewport_size["height"]
    assert frame.evaluate("el => el.scrollWidth === el.clientWidth")
    frame.evaluate("el => el.scrollTop = 300")
    assert preview.bounding_box()["y"] < 0
    page.keyboard.press("Escape")
    # 关闭后鼠标仍在原缩略图上，等过悬停延迟也不应重新弹出。
    page.wait_for_timeout(400)
    assert not preview.is_visible()
    page.mouse.move(5, 5)
    thumb.hover()
    page.wait_for_timeout(400)
    assert not preview.is_visible()
    thumb.click()
    expect(preview).to_be_visible()
    assert preview.bounding_box()["y"] > 0
    assert frame.evaluate("el => el.scrollTop") == 0


def test_switch_images_and_lose_focus(page):
    messages = [
        {"role": "buyer", "image_url": "https://img.alicdn.com/first.png"},
        {"role": "seller", "image_url": "https://img.alicdn.com/second.png"},
    ]
    buyer, seller = open_pictures(page, messages, 640, 320)
    preview = page.locator("#chat-zoom img")
    seller.click()
    expect(preview).to_have_attribute("src", messages[1]["image_url"])
    page.mouse.click(5, 5)
    expect(preview).to_be_hidden()
    buyer.click()
    expect(preview).to_have_attribute("src", messages[0]["image_url"])
    page.evaluate("window.dispatchEvent(new Event('blur'))")
    expect(preview).to_be_hidden()
