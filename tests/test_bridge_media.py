"""图片格式、下载上限和目标账号上传的离线验证。"""

from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from goofish_bridge import media


def picture(kind="PNG"):
    output = BytesIO()
    Image.new("RGB", (12, 20), "white").save(output, format=kind)
    return output.getvalue()


class Response:
    status_code = 200

    def __init__(self, raw=None, data=b"", status=200):
        self.raw, self.data, self.status_code = raw, data, status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def json(self):
        return self.raw

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        yield self.data


@pytest.mark.parametrize("kind,extension,mime", [
    ("PNG", "png", "image/png"), ("JPEG", "jpg", "image/jpeg"),
])
def test_formats_keep_original_bytes_and_account_session(kind, extension, mime):
    data = picture(kind)
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Response({"object": {"url": "https://img.alicdn.com/test", "pix": "12x20"}})

    session = SimpleNamespace(http=SimpleNamespace(post=post),
                              client=SimpleNamespace(user_agent="account-specific-ua"))
    assert media.inspect_image(data) == (extension, mime, 12, 20)
    assert media.upload_image(session, data)["width"] == 12
    assert calls[0][1]["files"]["file"] == (f"reply.{extension}", data, mime)
    assert calls[0][1]["headers"]["user-agent"] == "account-specific-ua"
    assert calls[0][1]["allow_redirects"] is False


@pytest.mark.parametrize("data", [b"", b"not an image", picture("GIF"), picture("JPEG")[:-30]])
def test_invalid_images_rejected(data):
    with pytest.raises(media.MediaError):
        media.inspect_image(data)


def test_image_limits(monkeypatch):
    monkeypatch.setattr(media, "MAX_IMAGE_BYTES", 4)
    with pytest.raises(media.MediaError, match="10 MiB"):
        media.inspect_image(picture())
    monkeypatch.setattr(media, "MAX_IMAGE_BYTES", 10_000)
    monkeypatch.setattr(media, "MAX_IMAGE_PIXELS", 10)
    with pytest.raises(media.MediaError, match="像素"):
        media.inspect_image(picture())


@pytest.mark.parametrize("raw", [{}, {"object": {"url": "http://bad"}},
                                  {"object": {"url": "https://img.example/x", "pix": "0x2"}},
                                  {"object": {"url": "https://img.example/x", "pix": "broken"}}])
def test_bad_upload_response(raw):
    session = SimpleNamespace(http=SimpleNamespace(post=lambda *a, **k: Response(raw)),
                              client=SimpleNamespace(user_agent="ua"))
    with pytest.raises(media.MediaError):
        media.upload_image(session, picture())


def test_download_uses_message_resource_api_and_stream_limit(monkeypatch):
    calls = []

    class Http(Response):
        def post(self, url, **kwargs):
            return Response({"code": 0, "tenant_access_token": "test-token"})

        def get(self, url, **kwargs):
            calls.append((url, kwargs))
            return Response(data=picture())

    monkeypatch.setattr(media, "credentials", lambda _: ("app", "secret", "owner"))
    monkeypatch.setattr(media.NetworkProfile, "http", lambda _: Http())
    assert media.download_image(None, "message/1", "image/key") == picture()
    assert calls[0][0].endswith("/message%2F1/resources/image%2Fkey")
    assert calls[0][1]["params"] == {"type": "image"}
    monkeypatch.setattr(media, "MAX_IMAGE_BYTES", 4)
    with pytest.raises(media.MediaError, match="10 MiB"):
        media.download_image(None, "message", "image")


def test_customer_image_download_is_limited_to_verified_cdn(monkeypatch):
    calls = []

    class Http(Response):
        def get(self, url, **kwargs):
            calls.append((url, kwargs))
            return Response(data=picture("JPEG"))

    monkeypatch.setattr(media.NetworkProfile, "http", lambda _: Http())
    data = media.download_customer_image("https://img.alicdn.com/test.jpg")
    assert data == picture("JPEG")
    assert calls[0][1]["allow_redirects"] is False
    with pytest.raises(media.MediaError):
        media.download_customer_image("https://img.alicdn.com.evil.example/test.jpg")
    assert len(calls) == 1


def test_customer_image_webp_is_converted_for_feishu(monkeypatch):
    class Http(Response):
        def get(self, url, **kwargs):
            return Response(data=picture("WEBP"))

    monkeypatch.setattr(media.NetworkProfile, "http", lambda _: Http())
    data = media.download_customer_image("https://img.alicdn.com/test.jpg")
    assert media.inspect_image(data)[1:] == ("image/jpeg", 12, 20)


def test_outgoing_image_is_saved_once_by_content_and_loaded_as_local_source(tmp_path):
    data = picture()
    ref = media.save_outgoing_image(tmp_path, data)
    assert ref.endswith(".png") and len(ref) == 36
    assert media.save_outgoing_image(tmp_path, data) == ref
    assert [p.name for p in (tmp_path / media.OUTGOING_DIR).iterdir()] == [ref]
    config = SimpleNamespace(root=tmp_path)
    assert media.load_image(config, {"image_source": "local", "image_ref": ref}) == data
    with pytest.raises(media.MediaError, match="格式无法识别"):
        media.save_outgoing_image(tmp_path, b"not image")


@pytest.mark.parametrize("ref", ["../bridge.sqlite", "a" * 32 + ".gif", "", None, "A" * 32 + ".png"])
def test_local_image_ref_cannot_escape_directory(tmp_path, ref):
    with pytest.raises(media.MediaError, match="标识无效"):
        media.load_image(SimpleNamespace(root=tmp_path), {"image_source": "local", "image_ref": ref})


def test_image_source_registry_dispatches_and_rejects_unknown(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(media, "download_image", lambda config, mid, key: calls.append((mid, key)) or b"x")
    # 旧版飞书任务没有 image_source，按飞书处理。
    assert media.load_image(None, {"feishu_reply_message_id": "om", "image_key": "img"}) == b"x"
    assert calls == [("om", "img")]
    with pytest.raises(media.MediaError, match="资源标识缺失"):
        media.load_image(None, {"image_source": "feishu", "image_key": ""})
    with pytest.raises(media.MediaError, match="来源未知"):
        media.load_image(None, {"image_source": "library", "image_ref": "x"})
    missing = "0" * 32 + ".png"
    with pytest.raises(media.MediaError, match="已被清理"):
        media.load_image(SimpleNamespace(root=tmp_path), {"image_source": "local", "image_ref": missing})


def test_cleanup_keeps_recent_and_referenced_images(tmp_path):
    import os

    expired, referenced = (media.save_outgoing_image(tmp_path, picture(kind)) for kind in ("PNG", "JPEG"))
    output = BytesIO()
    Image.new("RGB", (30, 30), "black").save(output, format="PNG")
    recent = media.save_outgoing_image(tmp_path, output.getvalue())
    for ref in (expired, referenced):
        os.utime(tmp_path / media.OUTGOING_DIR / ref, (100, 100))
    now = 100 + media.OUTGOING_KEEP_SECONDS
    os.utime(tmp_path / media.OUTGOING_DIR / recent, (now - 60, now - 60))
    assert media.cleanup_outgoing_images(tmp_path, keep_refs={referenced}, now=now) == 1
    assert sorted(p.name for p in (tmp_path / media.OUTGOING_DIR).iterdir()) == sorted([referenced, recent])
    assert media.cleanup_outgoing_images(tmp_path / "missing", set()) == 0
