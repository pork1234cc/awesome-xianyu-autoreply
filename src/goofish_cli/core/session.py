"""账号会话：requests.Session、Cookie 加密存取、h5 Token 与设备 ID。

会话由 goofish_bridge.account 按账号目录构造，Cookie 来自比特浏览器窗口或扫码登录。
"""
from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from goofish_cli.core.client_profile import ClientProfile
from goofish_cli.core.cookie_types import CookieRecord
from goofish_cli.core.crypto import decrypt_cookies, encrypt_cookies
from goofish_cli.core.errors import AuthRequiredError
from goofish_cli.core.sign import generate_device_id

DEVICE_CACHE_PATH = Path.home() / ".goofish-cli" / "device.json"


def _records_to_flat(records: list[CookieRecord]) -> dict[str, str]:
    """提取 records 中 {name, value} 为 flat dict，供 requests jar 使用。"""
    return {r["name"]: r["value"] for r in records if r.get("value")}


def _coerce_records(cookies: dict[str, str] | list[CookieRecord]) -> list[CookieRecord]:
    """dict | list → list[CookieRecord]。dict 时填充 domain='' path=''（legacy）。"""
    if isinstance(cookies, list):
        return [
            {
                "name": r["name"],
                "value": r["value"],
                "domain": r.get("domain", ""),
                "path": r.get("path", ""),
            }
            for r in cookies
            if r.get("value")
        ]
    return [
        {"name": k, "value": v, "domain": "", "path": ""}
        for k, v in cookies.items()
        if v
    ]


@dataclass
class Session:
    http: requests.Session
    unb: str
    tracknick: str
    device_id: str
    cookie_records: list[CookieRecord] = field(default_factory=list)
    client: ClientProfile = field(default_factory=ClientProfile)
    websocket_connect: Callable[..., Any] | None = field(default=None, repr=False)

    @property
    def h5_token(self) -> str:
        # 服务端带 Domain 的 Set-Cookie 会与装载时无 Domain 的同名 Cookie 并存，cookies.get 会抛
        # CookieConflictError；取 jar 中最后一条（服务端最新下发）。
        values = [cookie.value for cookie in self.http.cookies if cookie.name == "_m_h5_tk" and cookie.value]
        return values[-1].split("_")[0] if values else ""


def write_cookies_json(path: Path, cookies) -> None:
    """cookies 可为 {name: value} dict 或 list[Record]。"""
    records = _coerce_records(cookies) if isinstance(cookies, dict) else cookies
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encrypt_cookies(records))
    path.chmod(0o600)


def _load_or_mint_device_id(unb: str, cache_path: Path | None = None) -> str:
    """device_id 必须在 unb 维度稳定。

    IM WebSocket 的 accessToken 会绑定 (appKey, deviceId)。若每次装载会话都
    重新随机生成 device_id，token 签发时用 A，/reg 时用 B，会返回 401
    "device id or appkey is not equal"。
    """
    path = cache_path if cache_path is not None else DEVICE_CACHE_PATH
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("unb") == unb and raw.get("device_id"):
                return raw["device_id"]
        except (json.JSONDecodeError, OSError):
            pass
    device_id = generate_device_id(unb)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"unb": unb, "device_id": device_id}, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)
    return device_id


def _load_cookies(path: Path) -> list[CookieRecord]:
    raw_bytes = path.read_bytes()
    # 优先尝试解密（加密格式或明文 JSON）
    data: dict | list | None = None
    with contextlib.suppress(Exception):
        data = decrypt_cookies(raw_bytes)
    if data is None:
        try:
            data = json.loads(raw_bytes)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise AuthRequiredError(f"cookie 文件格式不识别：{path}") from e
    return _coerce_records(data)

