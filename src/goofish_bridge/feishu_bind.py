"""设置页自动绑定：机器人私聊扫码人，本人回复即写入绑定。"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

from goofish_bridge import feishu_adapter
from goofish_bridge.local_settings import write_env

BIND_SECONDS = 600
PROMPT_TEXT = "请回复任意内容，完成闲鱼消息推送绑定"
DONE_TEXT = "绑定成功，可以在软件里启用飞书推送"


class FeishuBinder:
    """状态：idle / waiting / done / error，供界面轮询。"""

    def __init__(self, root: Path, raw: dict, busy=lambda: False, seconds=BIND_SECONDS):
        self.root, self.raw, self.busy, self.seconds = root, raw, busy, seconds
        self.lock = threading.Lock()
        self.state, self.error, self.prompted = "idle", "", None
        self.stop = None

    def snapshot(self):
        with self.lock:
            return self._snapshot_locked()

    def _snapshot_locked(self):
        # prompted 为 False：主动私聊失败，需本人先发消息。
        return {"state": self.state, "error": self.error, "prompted": self.prompted, "seconds": self.seconds}

    def start(self):
        app_id, secret, _ = feishu_adapter.raw_credentials(self.raw, owner=False)
        owner = feishu_adapter.load_owner(self.root)
        if not owner or owner["app_id"] != app_id:
            raise ValueError("请先扫码创建机器人")
        if self.busy():
            raise ValueError("服务正在使用飞书连接：请先停止服务，再点“开始绑定”")
        with self.lock:
            if self.state == "waiting":
                raise ValueError("正在等待本人回复，请先取消")
            stop = self.stop = threading.Event()
            self.state, self.error, self.prompted = "waiting", "", None
            snapshot = self._snapshot_locked()
        threading.Thread(target=self._run, args=(app_id, secret, owner["open_id"], stop), name="feishu-bind",
                         daemon=True).start()
        return snapshot

    def begin(self):
        """扫码成功后自动调用；不能开始时记为出错。"""
        try:
            return self.start()
        except ValueError as exc:
            with self.lock:
                self.state, self.error, self.prompted = "error", str(exc), None
                return self._snapshot_locked()

    def _prompt(self, app_id, secret, open_id, stop):
        sent = feishu_adapter.send_text_direct(app_id, secret, "open_id", open_id, PROMPT_TEXT)
        with self.lock:
            if self.stop is stop and self.state == "waiting":
                self.prompted = sent

    def _run(self, app_id, secret, open_id, stop):
        from lark_oapi.ws.exception import ClientException, ServerException

        def connected():
            # 连上后再让机器人私聊，本人的回复不会落在连接建立之前。
            threading.Thread(target=self._prompt, args=(app_id, secret, open_id, stop), name="feishu-bind-prompt",
                             daemon=True).start()

        candidate, error = None, ""
        try:
            candidate = asyncio.run(feishu_adapter.wait_owner_message(
                app_id, secret, open_id, self.seconds, stop, connected=connected))
        except TimeoutError as exc:
            # 等待超时带说明；建立连接超时（asyncio.timeout）没有说明。
            error = (f"{self.seconds // 60} 分钟内未收到回复，请点“开始绑定”重试" if str(exc)
                     else "连接飞书超时，请检查网络后点“开始绑定”重试")
        except ConnectionError:
            error = "飞书连接中断，请检查网络后点“开始绑定”重试"
        except (ClientException, ServerException) as exc:
            # 平台返回的代码和说明（如凭据错误），不含密钥。
            error = f"连接飞书失败（{exc}），请重新扫码创建"
        except Exception as exc:
            error = f"连接飞书失败：{type(exc).__name__}"
        with self.lock:
            # 已取消或被新会话取代时不覆盖当前状态，也不写绑定。
            if self.stop is not stop or stop.is_set():
                return
            if not candidate:
                self.state, self.error = ("error", error) if error else ("idle", "")
                return
            try:
                self._save(candidate)
            except (OSError, ValueError) as exc:
                self.state, self.error = "error", f"保存绑定失败：{exc}"
                return
            self.state, self.error = "done", ""
        feishu_adapter.send_text_direct(app_id, secret, "chat_id", candidate["chat_id"], DONE_TEXT)

    def _save(self, candidate):
        feishu_adapter.backup_binding(self.root)
        feishu_adapter.save_binding(self.root, candidate)
        write_env(self.root, {feishu_adapter.feishu_env_names(self.raw)[2]: candidate["open_id"]})

    def cancel(self):
        with self.lock:
            if self.stop:
                self.stop.set()
            self.state, self.error, self.prompted = "idle", "", None
            return self._snapshot_locked()
