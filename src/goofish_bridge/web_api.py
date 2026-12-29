"""桌面界面的本地 HTTP 接口：标准库实现，只监听 127.0.0.1；接口需随机令牌，并校验 Host 防止 DNS 重绑定。

请求在多线程内处理，避免访问比特浏览器等慢请求卡住界面；Store 连接只在一个专用线程创建和使用，
读写数据库的接口都排队交给该线程执行；启停消息桥在后台线程调用管理脚本。
"""

from __future__ import annotations

import contextlib
import html
import json
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from goofish_bridge import (
    APP_NAME,
    __version__,
    account_admin,
    item_images,
    item_sync,
    kb_harvest,
    knowledge,
    local_settings,
    media,
    monitor_selection,
    refunds,
    ui_prefs,
)
from goofish_bridge.ai_client import AiError, AiSettings
from goofish_bridge.auto_reply import item_context
from goofish_bridge.bitbrowser_cookie import BitBrowserError
from goofish_bridge.config import FEISHU_ENABLED_ENV, feishu_enabled, reply_ttl
from goofish_bridge.feishu_bind import FeishuBinder
from goofish_bridge.feishu_register import FeishuRegistrar
from goofish_bridge.lifecycle import evidence
from goofish_bridge.messages import is_order_id
from goofish_bridge.product_table import ProductTable, preview_queue
from goofish_bridge.store import HUMAN_WAIT_SECONDS, PAUSE_FOREVER, check_sync_days

STATIC_DIR = Path(__file__).with_name("static")
STATIC_FILES = {"/": ("index.html", "text/html; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                "/app.css": ("app.css", "text/css; charset=utf-8")}
MAX_BODY = 64 * 1024
MAX_DRAIN = 1024 * 1024
BRIDGE_OPERATIONS = {"start", "stop", "restart"}
# 不读写数据库、只访问比特浏览器等外部接口的慢请求，直接在请求线程并发执行，不占用数据库线程。
STORE_FREE_ROUTES = {("POST", "/api/ui/prefs"), ("POST", "/api/settings/test-bitbrowser"),
                     ("GET", "/api/settings/local-clis"),
                     ("POST", "/api/settings/test-ai"), ("GET", "/api/bitbrowser/profiles"),
                     ("POST", "/api/bitbrowser/selection"), ("GET", "/api/feishu/bind"),
                     ("POST", "/api/feishu/bind/start"), ("POST", "/api/feishu/bind/cancel"),
                     ("GET", "/api/feishu/register"), ("POST", "/api/feishu/register/start"),
                     ("POST", "/api/feishu/register/cancel"),
                     ("GET", "/api/feishu/products"), ("POST", "/api/feishu/products/ensure"),
                     ("POST", "/api/feishu/products/preview"), ("POST", "/api/feishu/products/open"),
                     ("POST", "/api/knowledge/open"), ("POST", "/api/knowledge/import"),
                     # 同步商品先在请求线程访问比特窗口，入库再单独交给数据库线程。
                     ("POST", "/api/items/sync"), ("POST", "/api/items/open"),
                     ("POST", "/api/refunds"), ("POST", "/api/refunds/agree"),
                     # 整理要调用模型、采纳要写知识库文件；读写数据库的部分单独交给数据库线程。
                     ("POST", "/api/knowledge/organize"), ("POST", "/api/knowledge/adopt")}
# 第一次整理只看最近 30 天的记录。
KB_FIRST_WINDOW = 30 * 86400
IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg"}


def open_file(path: Path) -> None:
    """固定用记事本打开：.md 的默认程序常是 VS Code 等开发工具，使用者不一定会用。"""
    subprocess.Popen(["notepad.exe", str(path)])


class BridgeControl:
    """同一时间只执行一个启停操作，结果保存在内存供界面轮询。"""

    def __init__(self, root: Path, python=sys.executable, runner=subprocess.run):
        self.root, self.python, self.runner = root, python, runner
        self.lock = threading.Lock()
        self.state = {"operation": "", "running": False, "result": None}

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def begin(self, operation, wait=False):
        if operation not in BRIDGE_OPERATIONS:
            raise ValueError("不支持的操作")
        with self.lock:
            if self.state["running"]:
                return False
            self.state = {"operation": operation, "running": True, "result": None}
        thread = threading.Thread(target=self._run, args=(operation,), name=f"bridge-{operation}", daemon=True)
        thread.start()
        if wait:
            thread.join()
        return True

    def _run(self, operation):
        # 单文件 EXE 内置管理脚本，用参数转入；源码运行时调用 scripts 下的脚本。
        script = ["--bridge-control"] if getattr(sys, "frozen", False) else [
            str(self.root / "scripts" / "bridge_control.py")]
        # 界面启动只等主循环运行，账号上线状态由界面轮询逐个显示，按钮不必长时间锁住。
        wait = ["--no-wait-accounts"] if operation in {"start", "restart"} else []
        try:
            completed = self.runner([str(self.python), *script, operation, "--instance", str(self.root),
                                     "--timeout", "120", *wait], cwd=self.root, capture_output=True,
                                    encoding="utf-8", timeout=180,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            result = json.loads(completed.stdout.strip().splitlines()[-1])
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired) as exc:
            result = {"ok": False, "code": "ERROR", "next_action": f"管理脚本执行失败：{type(exc).__name__}"}
        with self.lock:
            self.state = {"operation": operation, "running": False, "result": result}


def _flag(value):
    return value is True or value in {1, "1", "true"}


class Api:
    def __init__(self, root: Path, config_raw: dict, store, control, bridge_evidence=evidence, store_runner=None):
        self.root, self.config_raw, self.store, self.control = root, config_raw, store, control
        self.bridge_evidence = bridge_evidence
        self.feishu_binder = FeishuBinder(root, config_raw, busy=self._feishu_busy)
        self.products = ProductTable(root, config_raw)
        self.feishu_registrar = FeishuRegistrar(root, config_raw, on_created=self._feishu_created)
        # store_runner(call) 把读写数据库的处理交给 Store 所在线程；为空时在当前线程直接执行。
        self.store_runner = store_runner
        self.item_sync_lock = threading.Lock()
        # 每个店铺只保留最近一批预览，确认后失效。退款与同步商品共用比特窗口锁。
        self.refund_previews = {}
        self.refund_submitted = set()
        self.routes = {
            ("GET", "/api/status"): self.status, ("POST", "/api/bridge"): self.bridge,
            ("GET", "/api/chats"): self.chats, ("GET", "/api/transcript"): self.transcript,
            ("POST", "/api/chats/read"): self.read_chat,
            ("POST", "/api/chats/note"): self.save_customer_note,
            ("POST", "/api/reply"): self.reply, ("POST", "/api/pause"): self.pause,
            ("POST", "/api/resume"): self.resume, ("POST", "/api/auto-reply"): self.auto_reply_switch,
            ("POST", "/api/auto-ship"): self.auto_ship_switch,
            ("POST", "/api/accounts/delete"): self.delete_account,
            ("POST", "/api/accounts/reconnect"): self.reconnect_account,
            ("GET", "/api/rules"): self.rules, ("POST", "/api/rules/keyword"): self.save_keyword,
            ("POST", "/api/rules/keyword/delete"): self.delete_keyword,
            ("POST", "/api/rules/default"): self.save_default,
            ("POST", "/api/rules/default/delete"): self.delete_default,
            ("GET", "/api/decisions"): self.decisions,
            ("POST", "/api/decisions/delete"): self.delete_decision,
            ("POST", "/api/decisions/clear"): self.clear_decisions,
            ("GET", "/api/items"): self.items, ("POST", "/api/items"): self.save_item,
            ("POST", "/api/items/delete"): self.delete_item,
            ("POST", "/api/items/sync"): self.sync_items,
            ("POST", "/api/items/open"): self.open_item,
            ("GET", "/api/orders"): self.orders, ("POST", "/api/ship"): self.ship,
            ("POST", "/api/refunds"): self.list_refunds,
            ("POST", "/api/refunds/agree"): self.agree_refund,
            ("POST", "/api/reply-image"): self.reply_image,
            ("GET", "/api/share-items"): self.share_items,
            ("POST", "/api/reply-item"): self.reply_item,
            ("GET", "/api/settings"): self.settings, ("POST", "/api/settings"): self.save_settings,
            ("POST", "/api/ui/prefs"): self.save_ui_pref,
            ("POST", "/api/settings/test-bitbrowser"): self.test_bitbrowser,
            ("POST", "/api/settings/test-ai"): self.test_ai,
            ("GET", "/api/settings/local-clis"): self.local_clis,
            ("GET", "/api/settings/feishu"): self.feishu_settings,
            ("POST", "/api/settings/feishu"): self.save_feishu_settings,
            ("GET", "/api/feishu/bind"): self.feishu_bind,
            ("POST", "/api/feishu/bind/start"): self.feishu_bind_start,
            ("POST", "/api/feishu/bind/cancel"): self.feishu_bind_cancel,
            ("GET", "/api/feishu/register"): self.feishu_register,
            ("POST", "/api/feishu/register/start"): self.feishu_register_start,
            ("POST", "/api/feishu/register/cancel"): self.feishu_register_cancel,
            ("GET", "/api/feishu/products"): self.product_status,
            ("POST", "/api/feishu/products/ensure"): self.product_ensure,
            ("POST", "/api/feishu/products/preview"): self.product_preview,
            ("POST", "/api/feishu/products/open"): self.product_open,
            ("GET", "/api/bitbrowser/profiles"): self.bitbrowser_profiles,
            ("POST", "/api/bitbrowser/selection"): self.save_bitbrowser_selection,
            ("POST", "/api/knowledge/open"): self.open_knowledge,
            ("POST", "/api/knowledge/import"): self.import_knowledge,
            ("GET", "/api/knowledge/suggestions"): self.knowledge_suggestions,
            ("POST", "/api/knowledge/organize"): self.organize_knowledge,
            ("POST", "/api/knowledge/adopt"): self.adopt_knowledge,
            ("POST", "/api/knowledge/ignore"): self.ignore_knowledge,
        }
        self._cleanup_images()

    def handle(self, method, path, query, body):
        handler = self.routes.get((method, path))
        if handler is None:
            return 404, {"ok": False, "error": "接口不存在"}
        def call():
            return handler(query, body)

        try:
            direct = self.store_runner is None or (method, path) in STORE_FREE_ROUTES
            return 200, {"ok": True, **(call() if direct else self.store_runner(call))}
        except (ValueError, KeyError, TypeError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else f"请求参数缺失或格式错误：{exc}"
            return 400, {"ok": False, "error": message}
        except sqlite3.Error as exc:
            return 500, {"ok": False, "error": f"数据库暂时不可用：{type(exc).__name__}"}
        except OSError as exc:
            # 本地文件读写（如保存图片时磁盘满）或本机服务连接失败。
            return 500, {"ok": False, "error": f"本地读写或连接失败：{type(exc).__name__}"}

    def _uid(self, key):
        return self.store.account(key)["expected_uid"]

    def _workbench_scope(self, account_key=None):
        """工作台显示已勾选或仍在运行的店铺。单店请求只需检查该店的窗口绑定。"""
        process = self.bridge_evidence(self.root)
        running = {a["key"] for a in process.get("accounts", [])} if process.get("alive") else set()
        try:
            selected = set(monitor_selection.load_selection(self.root))
        except ValueError:
            selected = set()
        monitored = set()
        if selected:
            bindings = monitor_selection.bound_profiles(self.root, account_key=account_key)
            monitored = {key for profile, key in bindings.items() if profile in selected}
        return process, monitored, monitored | running

    def _require_chat_account(self, key):
        """切换监控范围后，拒绝旧会话页面迟到的操作。"""
        _, _, visible = self._workbench_scope(key)
        if key not in visible:
            self.store.account(key)
            raise ValueError("店铺已不在工作台，请重新选择会话")

    def _switch_scope(self, key):
        # 设置页仍可指定某家历史店铺单独配置开关。只有批量操作才取左栏范围。
        if key:
            return None
        _, _, visible = self._workbench_scope()
        return visible

    def status(self, query, body):
        auto = self.config_raw.get("auto_reply") or {}
        try:
            ai = AiSettings.from_config(self.config_raw)
            ai_info = {"enabled": ai.enabled, "model": ai.model, "max_bargain_rounds": ai.max_bargain_rounds,
                       "error": "", "notice": ai.notice}
        except ValueError as exc:
            ai_info = {"enabled": False, "model": "", "max_bargain_rounds": 0, "error": str(exc), "notice": ""}
        accounts = [dict(row) for row in self.store.db.execute(
            "SELECT account_key,name,state,error,last_activity,avatar_url FROM accounts "
            "ORDER BY account_key")]
        process, monitored, visible = self._workbench_scope()
        unread = self.store.unread_counts(self._since(), allowed_keys=visible)
        switches = {row[0] for row in self.store.db.execute(
            "SELECT name FROM runtime_flags WHERE value='1' AND (name GLOB 'auto_reply_on:*' OR name GLOB 'auto_ship_on:*')")}
        for account in accounts:
            key = account["account_key"]
            account["auto_reply_enabled"] = f"auto_reply_on:{key}" in switches
            account["auto_ship_enabled"] = f"auto_ship_on:{key}" in switches
            account["unread"] = unread.get(key, 0)
            account["monitored"] = key in monitored
            account["in_workbench"] = key in visible
        shown = [a for a in accounts if a["in_workbench"]]
        queue = dict(self.store.db.execute(
            "SELECT state,count(*) FROM reply_tasks WHERE state IN ('QUEUED','DISPATCHING','UNKNOWN','FAILED') "
            "GROUP BY state").fetchall())
        return {"bridge": {key: process.get(key) for key in ("alive", "heartbeat_fresh", "phase", "feishu_online")}
                | {"accounts": process.get("accounts", [])},
                "accounts": accounts, "queue": queue, "control": self.control.snapshot(),
                "feishu": {"enabled": feishu_enabled(self.config_raw)},
                "auto_reply": {"quiet_seconds": auto.get("quiet_seconds", 5),
                               "manual_pause_minutes": auto.get("manual_pause_minutes", 30),
                               "pause_forever": PAUSE_FOREVER,
                               "human_wait_seconds": auto.get("human_wait_seconds", HUMAN_WAIT_SECONDS),
                               "enabled_count": sum(a["auto_reply_enabled"] for a in shown),
                               "account_count": len(shown)},
                "ai": ai_info, "now": time.time()}

    def bridge(self, query, body):
        if not self.control.begin(body["operation"]):
            raise ValueError("已有启停操作正在执行，请稍候")
        return {"control": self.control.snapshot()}

    def chats(self, query, body):
        """name 按买家昵称筛选。"""
        key = query.get("account", "")
        _, _, visible = self._workbench_scope(key or None)
        return {"chats": self.store.list_chats(key, int(query.get("limit", 100)),
                                               query.get("name", "").strip()[:50], self._since(), allowed_keys=visible)}

    def transcript(self, query, body):
        _, _, visible = self._workbench_scope(query["account"])
        if query["account"] not in visible:
            return {"messages": []}
        return {"messages": self.store.chat_transcript(query["account"], query["cid"], query["customer"])}

    def reply(self, query, body):
        self._require_chat_account(body["account"])
        ttl = reply_ttl(self.config_raw)
        task = self.store.enqueue_local_reply(body["account"], body["cid"], body["customer"], body["text"], ttl=ttl)
        return {"task_id": task["task_id"]}

    def share_items(self, query, body):
        self._require_chat_account(query["account"])
        return {"items": self.store.share_items(query["account"])}

    def reply_item(self, query, body):
        self._require_chat_account(body["account"])
        task = self.store.enqueue_item_reply(body["account"], body["cid"], body["customer"], body["item_id"],
                                             ttl=reply_ttl(self.config_raw))
        return {"task_id": task["task_id"]}

    def _cleanup_images(self):
        # 暂存图片保留 7 天供聊天记录显示缩略图；排队或发送中的任务引用的图片不删除。
        with contextlib.suppress(sqlite3.Error):
            media.cleanup_outgoing_images(self.root, self.store.active_image_refs())

    def reply_image(self, query, body):
        """本地界面图片回复：body 为图片原始字节（已在请求层限制大小和类型），按实际内容校验后暂存并入队。"""
        self._require_chat_account(query["account"])
        ttl = reply_ttl(self.config_raw)
        ref = media.save_outgoing_image(self.root, body)
        task = self.store.enqueue_image_reply(query["account"], query["cid"], query["customer"], "local", ref, ttl=ttl)
        self._cleanup_images()
        return {"task_id": task["task_id"], "image_ref": ref}

    def outgoing_image(self, query):
        """聊天记录缩略图：只读取暂存目录内按内容哈希命名的图片。"""
        ref = query["ref"]
        data = media.outgoing_path(self.root, ref).read_bytes()
        return data, "image/png" if ref.endswith(".png") else "image/jpeg"

    def chat_image(self, query):
        """聊天记录客户图片（右键复制/另存）：页面 CSP 不能直连 CDN，经本地取回；只接受闲鱼图片 CDN 地址。"""
        data = media.download_customer_image(query["url"])
        return data, media.inspect_image(data)[1]

    def pause(self, query, body):
        """限时暂停本会话自动回复；forever 为关闭本会话自动回复，直到 /api/resume 打开。"""
        self._require_chat_account(body["account"])
        if _flag(body.get("forever")):
            self.store.pause_chat(body["account"], self._uid(body["account"]), body["cid"], "本地界面关闭本会话自动回复",
                                  forever=True)
            return {}
        minutes = float(body.get("minutes") or 0)
        if minutes < 0 or minutes > 7 * 24 * 60:
            raise ValueError("暂停时长需在 0 到 7 天之间")
        self.store.pause_chat(body["account"], self._uid(body["account"]), body["cid"], "本地界面手动暂停",
                              seconds=minutes * 60 if minutes else None)
        return {}

    def read_chat(self, query, body):
        self._require_chat_account(body["account"])
        self.store.mark_chat_read(body["account"], self._uid(body["account"]), body["cid"])
        return {}

    def save_customer_note(self, query, body):
        self._require_chat_account(body["account"])
        self.store.save_customer_note(body["account"], body["account_uid"], body["cid"], body["customer"],
                                      body["flag"], body["note"])
        return {}

    def orders(self, query, body):
        """会话里识别到的订单号与该会话的发货记录，供手动“无需物流”发货使用。

        items 为订单商品与会话当前商品已记录的主图和标题，供“商品详情”弹窗显示；
        商品资料里填了价格的另带 price，显示在右侧商品标题后；填了发货说明的另带 delivery_text，发货时预填。
        orders 的 stage 为逐单状态，ordered_at 和 first_card_at 为拍下和首条订单状态消息的平台时间，
        未知时省略。first_seen_at 为本机首次识别单号的时间。default_order_id 为空时不自动选单。
        role 为本账号在会话里的身份，买家时界面不显示发货。"""
        key, cid = query["account"], query["cid"]
        self._require_chat_account(key)
        uid = self._uid(key)
        options = self.store.order_options(key, uid, cid)
        orders = options["orders"]
        item_ids = [o["item_id"] for o in orders] + [self.store.chat_item(key, uid, cid)]
        items = self.store.item_pics(item_ids)
        for item_id, price in self.store.item_prices(item_ids).items():
            items.setdefault(item_id, {"pic": "", "title": ""})["price"] = price
        delivery_ids = [o["item_id"] for o in orders] + [self.store.delivery_item(key, uid, cid)]
        for item_id, text in self.store.item_delivery_texts(delivery_ids).items():
            items.setdefault(item_id, {"pic": "", "title": ""})["delivery_text"] = text
        return {**options, "shipments": self.store.shipments(key, cid), "items": items,
                "role": self.store.chat_role(key, uid, cid)}

    def ship(self, query, body):
        """本人手动提交“无需物流”发货；由消息桥对应账号进程执行，界面轮询结果。"""
        self._require_chat_account(body["account"])
        order_id = str(body["order_id"]).strip()
        return {"shipment": self.store.request_shipment(body["account"], body["cid"], order_id,
                                                        str(body.get("trade_text") or ""))}

    def list_refunds(self, query, body):
        key, order = body["account"], body.get("order_id", "")
        if order != "" and not is_order_id(order):
            raise ValueError("请核对退款订单号")
        if not self.item_sync_lock.acquire(blocking=False):
            raise ValueError("正在使用比特窗口，请稍后再查。")
        try:
            uid = self._run(lambda: self._uid(key))
            self.refund_previews.pop(key, None)
            rows, more = refunds.query(self.root, self.config_raw, key, uid, order)
            tickets, entries = {}, []
            for row in rows:
                if order and row.order_id != order:
                    raise ValueError(refunds.CHANGED)
                ticket = ""
                if row.eligible and (uid, row.refund_id) not in self.refund_submitted:
                    ticket = secrets.token_urlsafe(24)
                    tickets[ticket] = row
                entries.append({**asdict(row), "confirmation": ticket})
            self.refund_previews[key] = (uid, time.monotonic() + 300, tickets)
            return {"refunds": entries, "more": more}
        finally:
            self.item_sync_lock.release()

    def agree_refund(self, query, body):
        if body.get("confirmed") is not True:
            raise ValueError("请先核对退款信息并确认退款。")
        if not self.item_sync_lock.acquire(blocking=False):
            raise ValueError("正在使用比特窗口，请稍后重新查询退款。")
        try:
            key = body["account"]
            uid, expires, tickets = self.refund_previews.get(key, (None, 0, {}))
            ticket = body.get("confirmation")
            row = tickets.get(ticket)
            if (not row or time.monotonic() >= expires or self._run(lambda: self._uid(key)) != uid
                    or (uid, row.refund_id) in self.refund_submitted
                    or (body.get("order_id"), body.get("refund_id"), body.get("amount"))
                    != (row.order_id, row.refund_id, row.amount)):
                raise ValueError("退款确认已失效或信息不符，请重新查询。")
            del tickets[ticket]
            state = refunds.agree(self.root, self.config_raw, key, uid, row)
            self.refund_submitted.add((uid, row.refund_id))
            return {"state": state}
        finally:
            self.item_sync_lock.release()

    def resume(self, query, body):
        self._require_chat_account(body["account"])
        self.store.resume_chat(body["account"], self._uid(body["account"]), body["cid"])
        return {}

    def auto_reply_switch(self, query, body):
        """account 为空表示一键开启或关闭工作台内全部账号。

        自动回复与飞书只开一种（在家自动回复、外出用飞书）：开启自动回复时关闭飞书，消息桥重启后断开。
        先改自动回复，账号不存在时报错且不改动飞书。"""
        enabled = _flag(body["enabled"])
        key = body.get("account", "")
        self.store.set_auto_reply_enabled(key, enabled, allowed_keys=self._switch_scope(key))
        feishu_disabled = enabled and feishu_enabled(self.config_raw)
        if feishu_disabled:
            local_settings.write_env(self.root, {FEISHU_ENABLED_ENV: "false"})
            self.store.feishu_enabled = False
        return {"feishu_disabled": feishu_disabled}

    def auto_ship_switch(self, query, body):
        """自动发货总开关，account 为空只操作工作台内的账号。"""
        key = body.get("account", "")
        self.store.set_auto_ship_enabled(key, _flag(body["enabled"]), allowed_keys=self._switch_scope(key))
        return {}

    def delete_account(self, query, body):
        """消息桥停止时删除账号；界面已禁用运行中的删除按钮，这里再以单实例锁兜底。"""
        if self.bridge_evidence(self.root).get("alive"):
            raise ValueError("服务正在运行，请先停止服务再删除")
        return {"deleted": account_admin.delete_account(self.root, self.store, body["account"])}

    def reconnect_account(self, query, body):
        """只重启指定账号的进程，由消息桥主进程取走请求执行；只接受正在监控的账号。"""
        process = self.bridge_evidence(self.root)
        if not process.get("alive"):
            raise ValueError("服务未运行，请先启动服务")
        key = self.store.account(body["account"])["account_key"]
        if key not in {account["key"] for account in process.get("accounts", [])}:
            raise ValueError("账号未在监控中，请在“监控窗口”勾选对应比特窗口后重启服务")
        self.store.request_reconnect(key)
        return {}

    def rules(self, query, body):
        return {"keyword": self.store.keyword_rules(), "defaults": self.store.default_replies(),
                "accounts": self.store.active_account_keys()}

    def save_keyword(self, query, body):
        rule = self.store.save_keyword_rule(
            body["scope"], body["keywords"], body.get("reply", ""), account_key=body.get("account_key", ""),
            item_id=body.get("item_id", ""), match_mode=body.get("match_mode", "contains"),
            enabled=_flag(body.get("enabled", True)), rule_id=body.get("rule_id") or None)
        return {"rule": rule}

    def delete_keyword(self, query, body):
        return {"deleted": self.store.delete_keyword_rule(body["rule_id"])}

    def save_default(self, query, body):
        default = self.store.save_default_reply(
            body["scope"], body["reply"], account_key=body.get("account_key", ""), item_id=body.get("item_id", ""),
            once_per_chat=_flag(body.get("once_per_chat", True)), enabled=_flag(body.get("enabled", True)))
        return {"default": default}

    def delete_default(self, query, body):
        return {"deleted": self.store.delete_default_reply(body["scope"], body.get("account_key", ""),
                                                           body.get("item_id", ""))}

    def _since(self):
        """会话列表、记录页和未填写资料商品只显示最近“同步天数”内的内容。"""
        return time.time() - self.store.history_days() * 86400

    def decisions(self, query, body):
        return {"decisions": self.store.recent_decisions(int(query.get("limit", 100)), self._since())}

    def delete_decision(self, query, body):
        # 编号为空会隐藏全部，单条删除必须带编号；清空走 /api/decisions/clear。
        inbox_message_id = str(body["inbox_message_id"]).strip()
        if not inbox_message_id:
            raise ValueError("缺少要删除的记录")
        return {"hidden": self.store.hide_decisions(inbox_message_id)}

    def clear_decisions(self, query, body):
        return {"hidden": self.store.hide_decisions()}

    def items(self, query, body):
        return {"notes": self.store.item_notes(), "accounts": self.store.active_account_keys()}

    def save_item(self, query, body):
        note = self.store.save_item_note(body["item_id"], body.get("notes", ""), title=body.get("title", ""),
                                         account_key=body.get("account_key", ""), price=body.get("price", ""),
                                         delivery_text=body.get("delivery_text", ""),
                                         auto_ship=_flag(body.get("auto_ship", False)))
        return {"note": note}

    def delete_item(self, query, body):
        return {"deleted": self.store.delete_item_note(body["item_id"])}

    def open_item(self, query, body):
        key = body["account"]
        uid = self._run(lambda: self._uid(key))
        target = body.get("target", "bitbrowser")
        # 避免同步结束时把刚用于查看商品的临时窗口一起关闭。
        if target == "system":
            item_sync.open_item(self.root, self.config_raw, key, uid, body["item_id"], target)
        elif self.item_sync_lock.acquire(blocking=False):
            try:
                item_sync.open_item(self.root, self.config_raw, key, uid, body["item_id"], target)
            finally:
                self.item_sync_lock.release()
        else:
            raise ValueError("正在同步或打开商品，请稍后再试，或右键选择系统浏览器")
        return {}

    def sync_items(self, query, body):
        """从账号绑定的比特窗口个人主页读取在售商品与所需的闲鱼描述，写入商品资料库。

        读描述中途停止不算同步失败：商品列表照常入库，原因随结果返回。"""
        key = str(body["account_key"])
        # 多个界面请求也串行处理，防止同一商品的文件与来源记录被交叉更新。
        with self.item_sync_lock:
            known = self._run(self.store.item_sync_state)
            try:
                result = item_sync.sync_account_items(self.root, self.config_raw, key, known)
            except BitBrowserError as exc:
                raise ValueError(f"同步商品失败：{exc}") from exc
            sources = self._run(self.store.item_image_sources)
            items = [replace(i, pic_url=sources[i.item_id][0]) if not i.pic_url and i.item_id in sources else i
                     for i in result.items]
            cached = {key_id: urls[1] for key_id, urls in sources.items()}
            versions, failed = item_images.sync(self.root, items, cached)
            saved = self._run(lambda: self.store.sync_listed_items(
                key, items, descriptions=result.descriptions, image_versions=versions))
            return saved | {"description_left": result.description_left, "description_error": result.description_error,
                            "images_saved": len(versions), "images_failed": failed,
                            "images_missing": sum(not item.pic_url for item in items)}

    def settings(self, query, body):
        return {"settings": local_settings.current_settings(self.config_raw)
                | {"history_days": self.store.history_days(), "retention_days": self.store.retention_days()}}

    def save_settings(self, query, body):
        """.env 部分写入并同步本进程环境变量，消息桥需重启后生效；同步天数与保留天数写入数据库，立即生效。
        两个天数先一起校验（保留天数不少于同步天数），任一校验失败都不写入。"""
        days = body.get("history_days", self.store.history_days())
        retention = body.get("retention_days", self.store.retention_days())
        check_sync_days(days, retention)
        settings = local_settings.save_settings(self.root, self.config_raw, body)
        self.store.set_history_days(days)
        self.store.set_retention_days(retention)
        return {"settings": settings | {"history_days": days, "retention_days": retention}}

    def feishu_settings(self, query, body):
        return {"settings": local_settings.current_feishu_settings(self.root, self.config_raw)}

    def save_feishu_settings(self, query, body):
        """写入 .env，消息桥重启后生效；界面进程的飞书投递队列写入立即跟随开关，关闭后不再积压。
        开启飞书时关闭全部账号自动回复（立即生效），与开启自动回复时关闭飞书对应。"""
        settings = local_settings.save_feishu_settings(self.root, self.config_raw, body)
        self.store.feishu_enabled = settings["enabled"]
        auto_reply_disabled = settings["enabled"] and any(
            self.store.auto_reply_enabled(key) for key in self.store.active_account_keys())
        if auto_reply_disabled:
            self.store.set_auto_reply_enabled("", False)
        return {"settings": settings, "auto_reply_disabled": auto_reply_disabled}

    def feishu_bind(self, query, body):
        return {"bind": self.feishu_binder.snapshot()}

    def _feishu_busy(self):
        # 运行状态按消息桥启动时的开关记录；旧状态文件没有该字段，按开启处理。
        process = self.bridge_evidence(self.root)
        return bool(process.get("alive") and process.get("feishu_enabled", True))

    def feishu_bind_start(self, query, body):
        return {"bind": self.feishu_binder.start()}

    def feishu_bind_cancel(self, query, body):
        return {"bind": self.feishu_binder.cancel()}

    def feishu_register(self, query, body):
        return {"register": self.feishu_registrar.snapshot()}

    def feishu_register_start(self, query, body):
        if self.products.running:
            raise ValueError("正在准备商品发布表，请稍后再扫码")
        return {"register": self.feishu_registrar.start()}

    def feishu_register_cancel(self, query, body):
        return {"register": self.feishu_registrar.cancel()}

    def _feishu_created(self):
        # 商品表失败不能中断机器人绑定，两边可独立重试。
        try:
            self.products.start()
        finally:
            self.feishu_binder.begin()

    def product_status(self, query, body):
        return {"products": self.products.status()}

    def product_ensure(self, query, body):
        if self.feishu_registrar.snapshot()["state"] in {"starting", "waiting"}:
            raise ValueError("请等待扫码完成")
        return {"products": self.products.start()}

    def product_preview(self, query, body):
        if not body:
            return {"rows": self.products.preview()}
        if "settings" in body and not ui_prefs.valid_publish_settings(body["settings"]):
            raise ValueError("请核对发布数量、间隔和并发窗口数")
        windows = monitor_selection.bound_window_seqs(self.root, self.config_raw, body.get("account_keys"))
        rows = self.products.preview(window_seqs=set(windows.values()))
        result = {"windows": windows, "rows": rows}
        if "settings" in body:
            settings = body["settings"]
            result["plan"] = preview_queue(rows, windows.values(), quantity=settings["quantity"],
                                           interval=settings["interval"], parallel=settings["parallel"])
        return result

    def product_open(self, query, body):
        self.products.open()
        return {}

    def test_bitbrowser(self, query, body):
        return local_settings.check_bitbrowser(body.get("bitbrowser_api_url"))

    def test_ai(self, query, body):
        return local_settings.check_ai(self.config_raw, body)

    def local_clis(self, query, body):
        return {"clis": local_settings.local_clis()}

    def bitbrowser_profiles(self, query, body):
        """默认返回窗口列表缓存；refresh=1（点“刷新列表”）才访问比特。"""
        return monitor_selection.list_windows(self.root, self.config_raw, refresh=query.get("refresh") == "1")

    def open_knowledge(self, query, body):
        """用记事本打开数据目录的知识库；不存在时先写入只含写法说明的模板。"""
        open_file(knowledge.ensure_file(self.root))
        return {}

    def import_knowledge(self, query, body):
        """body 为所选文件的原始字节（请求层已限制大小），内容追加到知识库末尾。"""
        return knowledge.import_file(self.root, query["name"], body)

    def _run(self, call):
        """请求线程里需要读写数据库的一步交给数据库线程。"""
        return call() if self.store_runner is None else self.store_runner(call)

    def knowledge_suggestions(self, query, body):
        return {"suggestions": self.store.kb_suggestions(), "harvest_at": self.store.kb_harvest_at()}

    def organize_knowledge(self, query, body):
        """收集上次整理以来没答上的问题和本人回答的问答，交给 AI 整理成待审建议；失败时不前移整理时间。"""
        now = time.time()
        since = self._run(self.store.kb_harvest_at) or now - KB_FIRST_WINDOW
        candidates = self._run(lambda: self.store.kb_candidates(since, now))
        if not candidates:
            self._run(lambda: self.store.set_kb_harvest_at(now))
            return {"candidates": 0, "added": 0}
        item_ids = sorted({c["item_id"] for c in candidates if c["item_id"]})
        items = self._run(lambda: {item_id: item_context(self.store.item_note(item_id)) for item_id in item_ids})
        path = self.root / knowledge.KNOWLEDGE_FILE
        knowledge_text = knowledge.Knowledge.parse(knowledge.read_text(path)).render_all() if path.exists() else ""
        known = self._run(self.store.kb_known_questions)
        try:
            suggestions = kb_harvest.organize(AiSettings.from_config(self.config_raw), candidates, knowledge_text,
                                              items, known)
        except AiError as exc:
            raise ValueError(f"整理失败：{exc}") from exc
        added = self._run(lambda: self.store.add_kb_suggestions(suggestions, now))
        self._run(lambda: self.store.set_kb_harvest_at(now))
        return {"candidates": len(candidates), "added": added}

    def adopt_knowledge(self, query, body):
        """采纳一条建议：问题与答案以界面上（可能改过）的为准，写入知识库“常见问题”段或该商品资料末尾。"""
        suggestion_id = int(body["id"])
        question, answer = str(body.get("question") or "").strip(), str(body.get("answer") or "").strip()
        if not question or not answer:
            raise ValueError("问题和答案都要填写")
        suggestion = self._run(lambda: self.store.kb_suggestion(suggestion_id))
        if not suggestion or suggestion["state"] != "pending":
            raise ValueError("这条建议已处理，请刷新页面")
        if suggestion["target"] == "knowledge":
            knowledge.add_faq(self.root, question, answer)
        else:
            self._run(lambda: self.store.append_item_note(suggestion["item_id"], f"问：{question}\n答：{answer}"))
        self._run(lambda: self.store.close_kb_suggestion(suggestion_id, "adopted"))
        return {}

    def ignore_knowledge(self, query, body):
        return {"ignored": self.store.close_kb_suggestion(int(body["id"]), "ignored")}

    def save_ui_pref(self, query, body):
        return {"value": ui_prefs.save(self.root, body["key"], body["value"])}

    def save_bitbrowser_selection(self, query, body):
        """保存监控窗口勾选；消息桥需重启后生效。"""
        return monitor_selection.update_selection(self.root, self.config_raw, body["profile_ids"])


def make_handler(api: Api, token: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "GoofishDesktop"

        def log_message(self, format, *args):
            # 默认访问日志会包含路径参数，桌面进程不输出。
            pass

        def _send(self, status, body: bytes, content_type, extra=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status, payload, extra=None):
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", extra)

        def _allowed_host(self):
            port = self.server.server_address[1]
            return self.headers.get("Host") in {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _dispatch(self, method):
            if not self._allowed_host():
                return self._json(403, {"ok": False, "error": "Host 不允许"})
            parts = urlsplit(self.path)
            if method == "GET" and parts.path in STATIC_FILES:
                name, content_type = STATIC_FILES[parts.path]
                # 图片只放行阿里图片 CDN（与 messages._image_url、item_pic_url 校验一致），用于聊天记录客户图片与商品主图。
                # blob: 用于本地待发图片预览与已发图片缩略图（经令牌请求后在页面内生成）。
                csp = {"Content-Security-Policy": "default-src 'self'; img-src 'self' blob: https://*.alicdn.com; "
                                                   "frame-ancestors 'none'"}
                content = (STATIC_DIR / name).read_bytes()
                if name == "index.html":
                    # 页面与桌面窗口共用产品名和版本，主题与界面记忆项取自数据目录。
                    prefs = ui_prefs.load(api.root)
                    content = content.replace(b"__APP_NAME__", html.escape(APP_NAME).encode("utf-8"))
                    content = content.replace(b"__VERSION__", __version__.encode("ascii"))
                    content = content.replace(b"__THEME__", prefs.get("theme", "system").encode("ascii"))
                    content = content.replace(b"__PREFS__", html.escape(json.dumps(prefs, ensure_ascii=False)).encode("utf-8"))
                return self._send(200, content, content_type, csp)
            if not parts.path.startswith("/api/"):
                return self._json(404, {"ok": False, "error": "资源不存在"})
            if not secrets.compare_digest(self.headers.get("X-Token", ""), token):
                return self._json(401, {"ok": False, "error": "令牌无效"})
            query = {key: values[-1] for key, values in parse_qs(parts.query).items()}
            if method == "GET" and parts.path == "/api/item-image":
                try:
                    data = item_images.read(api.root, query["item_id"])
                except (ValueError, KeyError, OSError):
                    return self._json(404, {"ok": False, "error": "本地商品主图不可用"})
                return self._send(200, data, "image/webp")
            if method == "GET" and parts.path == "/api/outgoing-image":
                try:
                    data, content_type = api.outgoing_image(query)
                except (ValueError, KeyError, OSError):
                    return self._json(404, {"ok": False, "error": "图片不存在或已清理"})
                return self._send(200, data, content_type)
            if method == "GET" and parts.path == "/api/chat-image":
                try:
                    data, content_type = api.chat_image(query)
                except (ValueError, KeyError):
                    return self._json(404, {"ok": False, "error": "图片获取失败，请到闲鱼查看原图"})
                return self._send(200, data, content_type)
            if method == "POST" and parts.path == "/api/reply-image":
                return self._raw_upload(parts.path, query, media.MAX_IMAGE_BYTES, "图片超过 10 MiB，请缩小后重新发送",
                                        IMAGE_TYPES, "仅支持 PNG/JPG/JPEG 图片")
            if method == "POST" and parts.path == "/api/knowledge/import":
                return self._raw_upload(parts.path, query, knowledge.MAX_IMPORT_BYTES, "文件超过 10 MiB，请拆分后再导入",
                                        {"application/octet-stream"}, "文件上传格式错误")
            body = {}
            if method == "POST":
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_DRAIN:
                    self.close_connection = True
                    return self._json(413, {"ok": False, "error": "请求过大"}, {"Connection": "close"})
                # 拒绝前先读完请求体，否则客户端仍在发送时连接被重置，收不到错误响应。
                raw = self.rfile.read(length)
                if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                    return self._json(415, {"ok": False, "error": "只接受 JSON"})
                if length > MAX_BODY:
                    return self._json(413, {"ok": False, "error": "请求过大"})
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    return self._json(400, {"ok": False, "error": "JSON 格式错误"})
                if not isinstance(body, dict):
                    return self._json(400, {"ok": False, "error": "请求体必须为对象"})
            status, payload = api.handle(method, parts.path, query, body)
            self._json(status, payload)

        def _raw_upload(self, path, query, limit, too_large, types, wrong_type):
            # 图片、导入文件以原始字节上传，不经 JSON；超过上限时不读入请求体并关闭连接。
            length = int(self.headers.get("Content-Length") or 0)
            if length > limit:
                self.close_connection = True
                return self._json(413, {"ok": False, "error": too_large}, {"Connection": "close"})
            raw = self.rfile.read(length)
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() not in types:
                return self._json(415, {"ok": False, "error": wrong_type})
            status, payload = api.handle("POST", path, query, raw)
            self._json(status, payload)

        def do_GET(self):  # noqa: N802 - 标准库约定的方法名
            self._dispatch("GET")

        def do_POST(self):  # noqa: N802 - 标准库约定的方法名
            self._dispatch("POST")

    return Handler


def serve(root: Path, config_raw: dict, store_factory, port=0, ready=None, control=None):
    """多线程处理请求，Store 在专用线程创建和使用；ready(server, token) 回调用于告知端口与令牌。"""
    token = secrets.token_urlsafe(24)
    store_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop-store")

    def run_on_store(call):
        return store_thread.submit(call).result()

    try:
        store = run_on_store(store_factory)
        try:
            # 桌面程序启动时写入内置常见咨询规则（只写一次），无需在界面手动导入。
            run_on_store(store.ensure_builtin_rules)
            # Api 构造时会读数据库清理暂存图片，同样在 Store 线程执行。
            # root 为数据目录；管理脚本按实例目录（上一级）运行。
            api = run_on_store(lambda: Api(root, config_raw, store, control or BridgeControl(root.parent),
                                           store_runner=run_on_store))
            server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(api, token))
            try:
                if ready:
                    ready(server, token)
                server.serve_forever(poll_interval=0.2)
            finally:
                server.server_close()
        finally:
            run_on_store(store.close)
    finally:
        store_thread.shutdown()
