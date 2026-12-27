"""同步时缓存商品主图。仅下载公开的阿里图片，不使用闲鱼账号凭据。"""

from __future__ import annotations

import time
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import requests
from PIL import Image, ImageOps

from goofish_bridge.media import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS
from goofish_bridge.messages import is_item_id, item_pic_url
from goofish_bridge.network import NetworkProfile

MAX_EDGE = 800
QUALITY = 85


def _path(root: Path, item_id: str) -> Path:
    if not is_item_id(item_id) or not item_id.strip("0"):
        raise ValueError("商品 ID 无效")
    folder = root / "item_images"
    path = folder / f"{item_id}.webp"
    if path.resolve().parent != root.resolve() / "item_images" or path.is_symlink():
        raise ValueError("商品图片路径无效")
    return path


def _download(url: str) -> bytes:
    """不跟随跳转，完整读取后再交给解码器。"""
    if not url or item_pic_url(url) != url:
        raise ValueError("商品主图地址无效")
    with (NetworkProfile().http() as http,
          http.get(url, stream=True, timeout=(5, 10), allow_redirects=False) as response):
        if response.status_code != 200:
            raise ValueError("商品主图下载失败")
        data = bytearray()
        deadline = time.monotonic() + 25
        for chunk in response.iter_content(64 * 1024):
            if len(data) + len(chunk) > MAX_IMAGE_BYTES or time.monotonic() > deadline:
                raise ValueError("商品主图过大或下载超时")
            data.extend(chunk)
    return bytes(data)


def _webp(data: bytes) -> bytes:
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("商品主图大小异常")
    formats = ("JPEG", "PNG", "WEBP", "GIF", "AVIF")
    available = set(Image.registered_extensions().values())
    with Image.open(BytesIO(data), formats=[kind for kind in formats if kind in available]) as image:
        # 失效的 CDN 链接可能返回 1 像素占位图，不能用它替换原图。
        if min(image.size) <= 1 or image.width * image.height > MAX_IMAGE_PIXELS:
            raise ValueError("商品主图尺寸异常")
        image.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
        picture = ImageOps.exif_transpose(image)
        mode = "RGBA" if "A" in picture.getbands() or "transparency" in picture.info else "RGB"
        out = BytesIO()
        picture.convert(mode).save(out, format="WEBP", quality=QUALITY)
        return out.getvalue()


def read(root: Path, item_id: str) -> bytes:
    path = _path(root, item_id)
    if not 0 < path.stat().st_size <= MAX_IMAGE_BYTES:
        raise ValueError("商品主图大小异常")
    data = path.read_bytes()
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP" or int.from_bytes(data[4:8], "little") + 8 != len(data):
        raise ValueError("商品主图损坏")
    return data


def _usable(root: Path, item_id: str) -> bool:
    try:
        with Image.open(BytesIO(read(root, item_id)), formats=("WEBP",)) as image:
            if max(image.size) > MAX_EDGE or min(image.size) <= 1:
                return False
            image.load()
            return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def sync(root: Path, items, cached: dict[str, str]) -> tuple[dict[str, str], int]:
    """只在地址变化或缓存不可用时下载，返回本次成功写入的版本号和失败数量。"""
    saved, failed = {}, 0
    for item in items:
        if not item.pic_url:
            continue
        try:
            path = _path(root, item.item_id)
            if cached.get(item.item_id) == item.pic_url and _usable(root, item.item_id):
                continue
            data = _webp(_download(item.pic_url))
            path.parent.mkdir(parents=True, exist_ok=True)
            # 同一文件系统内替换，下载、编码或写入失败时保留上一张可用图。
            with TemporaryDirectory(dir=path.parent) as temp:
                staged = Path(temp) / path.name
                staged.write_bytes(data)
                staged.replace(path)
            saved[item.item_id] = uuid4().hex
        except (requests.RequestException, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            failed += 1
    return saved, failed
