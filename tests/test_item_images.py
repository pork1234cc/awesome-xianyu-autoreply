"""商品主图缓存、同步与本地读取。"""

import sqlite3
from io import BytesIO

import pytest
from PIL import Image

from goofish_bridge import item_images
from goofish_bridge.item_sync import ListedItem, _scrape, parse_item_list
from goofish_bridge.store import Store
from tests.test_item_sync import card, detail, fake_playwright, payload

FIRST = "https://img.alicdn.com/img/a.jpg"
SECOND = "https://gw.alicdn.com/img/b.png"


def picture(color="red", size=(1600, 900)):
    output = BytesIO()
    Image.new("RGB", size, color).save(output, "PNG")
    return output.getvalue()


def test_old_chat_picture_survives_upgrade_and_synced_picture_survives_purge(tmp_path):
    path = tmp_path / "bridge.sqlite"
    db = sqlite3.connect(path)
    with db:
        db.execute("""CREATE TABLE item_pics(item_id TEXT PRIMARY KEY, pic_url TEXT NOT NULL DEFAULT '',
          title TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)""")
        db.execute("INSERT INTO item_pics VALUES('123',?,'聊天标题',100)", (FIRST,))
    db.close()
    store = Store(path, feishu_enabled=False)
    try:
        assert store.item_pics(["123"]) == {"123": {"pic": FIRST, "title": "聊天标题"}}
        store.bind_account("A1", "uid-a", "账号一", now=100)
        item = ListedItem("123", "商品", "9.90", SECOND)
        store.sync_listed_items("A1", [item], image_versions={"123": "v1"})
        store.sync_listed_items("A1", [])
        store.purge_expired()
        assert store.item_pics(["123"])["123"] == {
            "pic": FIRST, "title": "聊天标题", "sync_pic": SECOND, "cache_version": "v1"}
        assert store.item_image_sources() == {"123": (SECOND, SECOND)}
    finally:
        store.close()


def test_parse_product_pictures_and_fallback_to_detail(monkeypatch):
    first, second, third = card("1"), card("2"), card("3")
    first["cardData"]["picInfo"] = {"picUrl": "//img.alicdn.com/img/a.jpg"}
    second["cardData"]["picUrl"] = "https://img.alicdn.com.evil.org/a.jpg"
    third["cardData"]["picInfo"] = {"url": SECOND}
    items, _ = parse_item_list(payload(first, second, third))
    assert [i.pic_url for i in items] == [FIRST, "", SECOND]
    info = detail("说明")
    info["data"]["itemDO"]["imageInfos"] = [{"url": SECOND}, {"url": FIRST}]
    fake_playwright(monkeypatch, "U1", [payload(second)], {"2": info})
    assert _scrape("ws://x", "U1", close_browser=False).items[0].pic_url == SECOND


def test_cache_resize_skip_repair_and_atomic_update(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(item_images, "_download", lambda url: calls.append(url) or picture())
    item = ListedItem("123", "商品", "9.9", FIRST)
    saved, failed = item_images.sync(tmp_path, [item], {})
    assert calls == [FIRST] and saved.keys() == {"123"} and not failed
    path = tmp_path / "item_images" / "123.webp"
    old = path.read_bytes()
    with Image.open(path) as img:
        assert img.format == "WEBP" and img.size == (800, 450)
    assert item_images.sync(tmp_path, [item], {"123": FIRST}) == ({}, 0)
    assert calls == [FIRST]
    assert item_images.sync(tmp_path, [], {}) == ({}, 0)
    assert path.read_bytes() == old
    path.rename(path.with_suffix(".bak"))
    item_images.sync(tmp_path, [item], {"123": FIRST})
    assert calls == [FIRST, FIRST] and path.read_bytes() == old
    other = ListedItem("123", "商品", "9.9", SECOND)
    for bad in (b"invalid", picture("gray", (1, 1))):
        monkeypatch.setattr(item_images, "_download", lambda url, bad=bad: bad)
        assert item_images.sync(tmp_path, [other], {"123": FIRST}) == ({}, 1)
        assert path.read_bytes() == old
    monkeypatch.setattr(item_images, "_download", lambda url: picture("blue", (64, 32)))
    saved, failed = item_images.sync(tmp_path, [other], {"123": FIRST})
    assert saved and not failed and path.read_bytes() != old
    with Image.open(path) as img:
        assert img.size == (64, 32)


@pytest.mark.parametrize("value", ["../config", "0/1", "a", "", "1" * 21])
def test_invalid_cache_key_rejected(tmp_path, value):
    with pytest.raises(ValueError):
        item_images.read(tmp_path, value)


def test_list_page_fills_only_missing_pictures_by_id(monkeypatch):
    first, second = card("1"), card("2")
    second["cardData"]["picUrl"] = SECOND
    page, _ = fake_playwright(monkeypatch, "U1", [payload(first, second)])
    page.locator.return_value.evaluate_all.return_value = [["1", FIRST], ["2", FIRST], ["9", SECOND]]
    known = {"1": ("商品", "9.90", True), "2": ("商品", "9.90", True)}
    result = _scrape("ws://x", "U1", close_browser=False, known=known)
    assert [item.pic_url for item in result.items] == [FIRST, SECOND]
    assert page.goto.call_count == 1


def test_only_public_cdn_is_read_without_redirects_or_account(monkeypatch):
    from unittest.mock import MagicMock

    session = MagicMock()
    monkeypatch.setattr(item_images.NetworkProfile, "http", lambda self: session)
    get = session.__enter__.return_value.get
    for unsafe in ("https://evil.example/test.png", "https://evil.org\\.img.alicdn.com/a.jpg",
                   "https://abc@img.alicdn.com/x", "http://img.alicdn.com/x", "file:///a.png"):
        with pytest.raises(ValueError):
            item_images._download(unsafe)
    get.assert_not_called()
    response = get.return_value.__enter__.return_value
    response.status_code = 302
    with pytest.raises(ValueError):
        item_images._download(FIRST)
    assert get.call_args.kwargs["allow_redirects"] is False
    response.status_code = 200
    response.iter_content.return_value = [b"hello", b"world"]
    assert item_images._download(FIRST) == b"helloworld"
    monkeypatch.setattr(item_images, "MAX_IMAGE_BYTES", 8)
    with pytest.raises(ValueError):
        item_images._download(FIRST)


def test_broken_cache_is_repaired_and_write_failure_keeps_old_file(tmp_path, monkeypatch):
    from pathlib import Path

    item = ListedItem("123", "商品", "9.9", FIRST)
    path = tmp_path / "item_images" / "123.webp"
    path.parent.mkdir()
    path.write_bytes(b"bad")
    monkeypatch.setattr(item_images, "_download", lambda url: picture())
    saved, failed = item_images.sync(tmp_path, [item], {"123": FIRST})
    assert "123" in saved and not failed
    old = item_images.read(tmp_path, "123")

    def fail_replace(self, target):
        raise PermissionError("文件占用")

    monkeypatch.setattr(Path, "replace", fail_replace)
    assert item_images.sync(tmp_path, [item], {"123": SECOND}) == ({}, 1)
    assert path.read_bytes() == old
