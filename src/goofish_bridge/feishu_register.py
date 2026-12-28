"""设置页扫码创建飞书机器人：写入凭证与扫码人后自动开始绑定。"""

from __future__ import annotations

import base64
import gzip
import json
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode, urlsplit

from goofish_bridge import feishu_adapter
from goofish_bridge.config import feishu_enabled
from goofish_bridge.local_settings import write_env
from goofish_bridge.network import NetworkProfile

# 创建页预填值，用户可改。
APP_PRESET = {"name": "闲鱼消息助手", "desc": "闲鱼客户消息推送与回复、商品发布表管理"}
_sdk_lock = threading.Lock()


def _table_qr(info):
    """复制自 jxskill/feishu 的扫码增量权限编码。保留现有 SDK 的机器人模板。"""
    parts = urlsplit(info["url"])
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    payload = json.dumps({"scopes": {"tenant": ["bitable:app"]}}, separators=(",", ":")).encode("utf-8")
    query["addons"] = base64.urlsafe_b64encode(gzip.compress(payload, mtime=0)).decode("ascii").rstrip("=")
    return {**info, "url": parts._replace(query=urlencode(query)).geturl()}


def register_app(on_qr_code, cancel_event):
    """阻塞到扫码完成；SDK 内部用全局 requests，替换为直连。"""
    from lark_oapi.scene import registration

    # 取消后旧轮询可能还在退出，不能与新一轮扫码交叉替换 SDK 的 requests。
    with _sdk_lock, NetworkProfile().http() as http:
        original = registration.requests
        registration.requests = SimpleNamespace(post=partial(http.post, timeout=15))
        try:
            return registration.register_app(lambda info: on_qr_code(_table_qr(info)),
                                             source="xianyureply", cancel_event=cancel_event,
                                             app_preset=APP_PRESET)
        finally:
            registration.requests = original


def qr_svg(url: str) -> str:
    import segno

    # 白底，深色主题也能扫。
    return segno.make(url, error="m").svg_inline(border=2, light="#fff", omitsize=True)


class FeishuRegistrar:
    """状态：idle / starting / waiting / done / error，供界面轮询。"""

    def __init__(self, root: Path, raw: dict, on_created=lambda: None):
        self.root, self.raw, self.on_created = root, raw, on_created
        self.lock = threading.Lock()
        self.state, self.error, self.qr, self.expires_at = "idle", "", "", 0.0
        self.stop = None

    def snapshot(self):
        with self.lock:
            return self._snapshot_locked()

    def _snapshot_locked(self):
        remaining = max(0, int(self.expires_at - time.monotonic())) if self.state == "waiting" else 0
        return {"state": self.state, "error": self.error, "qr": self.qr if self.state == "waiting" else "",
                "remaining": remaining}

    def start(self):
        if feishu_enabled(self.raw):
            raise ValueError("请先关闭飞书推送并保存，再扫码创建")
        with self.lock:
            if self.state in {"starting", "waiting"}:
                raise ValueError("正在等待扫码，请先取消")
            stop = self.stop = threading.Event()
            self.state, self.error, self.qr, self.expires_at = "starting", "", "", 0.0
            snapshot = self._snapshot_locked()
        threading.Thread(target=self._run, args=(stop,), name="feishu-register", daemon=True).start()
        return snapshot

    def _on_qr_code(self, stop, info):
        svg = qr_svg(info["url"])
        with self.lock:
            if self.stop is stop and not stop.is_set():
                self.state, self.qr = "waiting", svg
                self.expires_at = time.monotonic() + int(info.get("expire_in") or 0)

    def _run(self, stop):
        import requests
        from lark_oapi.scene.registration.errors import (
            AppAccessDeniedError,
            AppExpiredError,
            RegisterAppError,
        )

        result, error = None, ""
        try:
            result = register_app(partial(self._on_qr_code, stop), stop)
            app_id, secret = result["client_id"], result["client_secret"]
            open_id = (result.get("user_info") or {}).get("open_id")
            if not all(isinstance(value, str) and value for value in (app_id, secret, open_id)):
                raise KeyError("client_id")
            if result["user_info"].get("tenant_brand") == "lark":
                error = "请使用飞书国内版账号重新扫码创建"
        except AppAccessDeniedError:
            error = "已在飞书中取消创建"
        except AppExpiredError:
            error = "二维码已过期，请重新扫码创建"
        except RegisterAppError as exc:
            # 平台返回的错误代码，不含凭据。
            error = f"飞书创建失败（{exc.code}），请重新扫码创建"
        except (KeyError, TypeError):
            error = "飞书未返回完整的应用信息，请重新扫码创建"
        except requests.RequestException:
            error = "连接飞书失败，请检查网络后重试"
        except ValueError:
            error = "飞书扫码信息有误，请重新扫码创建"
        except Exception as exc:
            error = f"扫码创建失败：{type(exc).__name__}"
        with self.lock:
            # 已取消或被新会话取代时不覆盖当前状态，也不写凭证。
            if self.stop is not stop or stop.is_set():
                return
            if error:
                self.state, self.error, self.qr = "error", error, ""
                return
            id_env, secret_env, _ = feishu_adapter.feishu_env_names(self.raw)
            try:
                # 旧绑定属于原应用，改名备份。
                feishu_adapter.backup_binding(self.root)
                write_env(self.root, {id_env: app_id, secret_env: secret})
                feishu_adapter.save_owner(self.root, app_id, open_id)
            except (OSError, ValueError) as exc:
                self.state, self.error, self.qr = "error", f"保存凭证失败：{exc}", ""
                return
            self.state, self.error, self.qr = "done", "", ""
            # 在界面读到完成状态前先启动两个后台任务，防止轮询错过建表。
            self.on_created()

    def cancel(self):
        with self.lock:
            if self.stop:
                self.stop.set()
            self.state, self.error, self.qr, self.expires_at = "idle", "", "", 0.0
            return self._snapshot_locked()
