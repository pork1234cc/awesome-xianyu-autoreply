"""飞书商品发布表。按应用保存进度，扫码建表与手动补齐共用一条路径。"""

from __future__ import annotations

import json
import re
import threading
import webbrowser
from decimal import Decimal, InvalidOperation
from itertools import zip_longest
from urllib.parse import urlsplit

from goofish_bridge import feishu_adapter
from goofish_bridge.feishu_bitable import Bitable, BitableError, field_text
from goofish_bridge.lifecycle import atomic_json
from goofish_bridge.local_settings import feishu_binding_state
from goofish_cli.core.crypto import decrypt_cookies, encrypt_cookies

BASE_NAME = "闲鱼工作台"
TABLE_NAME = "商品发布"
SERVICES = ("24小时发货", "48小时发货", "描述不符包邮退")
SHIPPING = ("包邮", "按距离计费", "一口价", "运费模板", "无需邮寄")


def _choice(kind, options):
    return {"type": kind, "property": {"options": [{"name": name} for name in options]}}


MONEY = {"type": 2, "property": {"formatter": "0.00"}}
SPEC = {
    "商品名称": {"type": 1},
    "比特窗口序号": {"type": 2},
    "宝贝图片": {"type": 17},
    "宝贝视频": {"type": 17},
    "宝贝描述": {"type": 1},
    "分类": {"type": 1},
    "规格": {"type": 1},
    "价格": MONEY,
    "原价": MONEY,
    "库存": {"type": 2},
    "服务": _choice(4, SERVICES),
    "发货设置": _choice(3, SHIPPING),
    "邮费": MONEY,
    "运费模板": {"type": 1},
    "支持自提": {"type": 7},
    "宝贝所在地": {"type": 1},
    "发布状态": _choice(3, ("待发布", "已发布")),
}
FIELDS = [{"field_name": key, **value} for key, value in SPEC.items()]


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise BitableError("飞书表格标识不完整，请检查表格配置")
    return value


def _schema(client, token, table_id, *, repair=False, preview=False):
    """只补缺列。列类型不符也不覆盖用户数据，新增后必须回读。"""
    current = {}
    for field in client.fields(token, table_id):
        if not isinstance(field.get("field_name"), str) or not field.get("type"):
            raise BitableError("飞书未返回完整的字段名和类型，请稍后重试")
        current[field["field_name"]] = field["type"]
    missing = [f for f in FIELDS if f["field_name"] not in current]
    if repair and missing:
        for field in missing:
            client.create_field(token, table_id, field)
        return _schema(client, token, table_id)
    if preview:
        # 旧表允许直接预览，只在主动补齐时创建新列。
        missing = [f for f in missing if f["field_name"] not in {"规格", "发布状态"}]
    if missing:
        raise BitableError("请点“检查并补齐”，缺少字段 " + "、".join(f["field_name"] for f in missing))
    wrong = [key for key in SPEC if key in current and current[key] != SPEC[key]["type"]]
    if wrong:
        types = {1: "文本", 2: "数字", 3: "单选", 4: "多选", 7: "复选框", 17: "附件"}
        expected = "、".join(f"「{key}」应为{types[SPEC[key]['type']]}" for key in wrong)
        raise BitableError(f"飞书字段类型不符，{expected}。请核对原表，程序未修改已有列。")
    return [key for key in SPEC if key in current]


def _number(value):
    try:
        number = Decimal(field_text(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def preview_row(fields):
    """只返回表单可见的内容，附件仅传文件名，不传下载地址、文件凭证。"""
    row, issues = {}, []
    for key, spec in SPEC.items():
        value = fields.get(key)
        if spec["type"] == 17:
            row[key] = [field_text(f.get("name")) or "未命名附件" for f in value if isinstance(f, dict)
                        and f.get("file_token")] if isinstance(value, list) else []
        elif spec["type"] == 4:
            values = value if isinstance(value, list) else [value]
            row[key] = [name for item in values if (name := field_text(item).strip())]
        elif spec["type"] == 7:
            row[key] = value is True
        else:
            row[key] = field_text(value).strip()
    for key, maximum in (("比特窗口序号", 2**53 - 1), ("库存", 9999)):
        number = _number(row[key])
        if number is None or not 1 <= number <= maximum or number != number.to_integral_value():
            issues.append(f"{key}需为正整数" if key != "库存" else "库存需为 1 至 9999 的整数")
        else:
            row[key] = str(int(number))
    for key in ("价格", "原价", "邮费"):
        if not row[key] and key != "价格" and not (key == "邮费" and row["发货设置"] == "一口价"):
            continue
        number = _number(row[key])
        if (number is None or not 0 <= number <= Decimal("99999999.99")
                or (key == "价格" and not number) or number != number.quantize(Decimal("0.01"))):
            issues.append(f"请核对{key}")
        else:
            row[key] = f"{number:.2f}"
    if not row["宝贝描述"] or len(row["宝贝描述"]) > 1500:
        issues.append("宝贝描述需填 1 至 1500 字")
    if not row["宝贝图片"] or len(row["宝贝视频"]) > 1 or len(row["宝贝图片"]) + len(row["宝贝视频"]) > 9:
        issues.append("至少一张图片，最多一个视频，合计不超过 9 个")
    if set(SERVICES[:2]).issubset(row["服务"]):
        issues.append("24小时发货和48小时发货只能选一个")
    if set(row["服务"]).difference(SERVICES):
        issues.append("请核对服务选项")
    if row["发货设置"] not in SHIPPING or (row["发货设置"] == "运费模板" and not row["运费模板"]):
        issues.append("请核对发货设置和运费模板")
    if not row["宝贝所在地"]:
        issues.append("请填写宝贝所在地")
    return {"fields": row, "issues": issues}


def preview_queue(rows, windows, *, quantity, interval, parallel):
    """按所选店铺顺序分批。每店串行，偏移量只计算间隔，不估计实际上传耗时。"""
    shops = {str(seq): [] for seq in windows}
    for index, row in enumerate(rows):
        items = shops.get(row["fields"]["比特窗口序号"])
        if items is not None and len(items) < quantity and not row["issues"]:
            items.append(index)
    groups = [items for items in shops.values() if items]
    plan = []
    for start in range(0, len(groups), parallel):
        batch = groups[start:start + parallel]
        for step, indices in enumerate(zip_longest(*batch)):
            for index in indices:
                if index is not None:
                    plan.append({"index": index, "batch": start // parallel + 1,
                                 "position": step + 1, "offset": step * interval})
    return plan


def _load(path):
    if not path.is_file():
        return {}
    try:
        state = decrypt_cookies(json.loads(path.read_text(encoding="utf-8"))["encrypted"].encode("ascii"))
        if isinstance(state, dict) and state.get("token"):
            return state
    except (KeyError, TypeError, AttributeError, ValueError, OSError):
        pass
    raise BitableError("无法读取本机保存的表格信息，请检查数据目录，未自动新建")


def _save(path, state):
    atomic_json(path, {"encrypted": encrypt_cookies(state).decode("ascii")})


def ensure_table(client, path, open_id):
    state = _load(path)
    if not state:
        base = client.create_bitable(BASE_NAME)
        state = {"token": _identifier(base["app_token"]), "url": base.get("url") or ""}
        # 建表、授权、补列任一步中断，都尽量从已创建的多维表格继续。
        _save(path, state)
    token = _identifier(state["token"])
    if not state.get("shared"):
        client.add_editor(token, open_id)
        state["shared"] = True
        _save(path, state)
    tables = list(client.tables(token))
    table_id = state.get("table_id")
    if table_id and not any(t.get("table_id") == table_id for t in tables):
        raise BitableError("原商品发布表已找不到，请先检查飞书回收站和访问权限")
    if not table_id:
        existing = next((t for t in tables if t.get("name") == TABLE_NAME), None)
        table_id = existing.get("table_id") if existing else client.create_table(token, TABLE_NAME, FIELDS)
        state["table_id"] = _identifier(table_id)
        _save(path, state)
    _schema(client, token, _identifier(table_id), repair=True)
    state["ready"] = True
    _save(path, state)


class ProductTable:
    def __init__(self, root, raw):
        self.root, self.raw = root, raw
        self.lock = threading.Lock()
        self.running = False
        self.problem = None

    def _account(self):
        try:
            app_id, secret, open_id = feishu_adapter.raw_credentials(self.raw, owner=False)
        except ValueError:
            raise BitableError("缺少飞书应用凭证，请先在飞书推送中配置机器人") from None
        owner = feishu_adapter.load_owner(self.root)
        # 新应用在本人回复前就会建表。旧应用没有对应扫码记录时，只接受设置页已核验的本人绑定。
        if owner and owner["app_id"] == app_id:
            open_id = owner["open_id"]
        elif feishu_binding_state(self.root, app_id, open_id) != "ok":
            raise BitableError("无法确认表格编辑人，请在飞书推送中检查当前机器人的本人绑定")
        path = self.root / "feishu-products" / f"{_identifier(app_id)}.json"
        return path, open_id, Bitable(app_id, secret)

    def status(self):
        try:
            path, _, _ = self._account()
        except ValueError:
            return {"state": "unconfigured", "error": "", "openable": False}
        with self.lock:
            if self.running:
                return {"state": "running", "error": "", "openable": False}
            problem = self.problem
        try:
            state = _load(path)
        except BitableError as exc:
            return {"state": "error", "error": str(exc), "openable": False}
        error = problem[1] if problem and path == problem[0] else ""
        return {"state": "error" if error else "ready" if state.get("ready") else "idle",
                "error": error, "openable": bool(state.get("shared")), "columns": len(FIELDS)}

    def start(self):
        with self.lock:
            if self.running:
                raise BitableError("正在准备商品发布表，请稍后再试")
            path, owner, client = self._account()
            self.running, self.problem = True, None
        threading.Thread(target=self._run, args=(path, owner, client), name="feishu-products", daemon=True).start()
        return {"state": "running", "error": "", "openable": False}

    def _run(self, path, owner, client):
        error = ""
        try:
            ensure_table(client, path, owner)
        except BitableError as exc:
            error = str(exc)
        except OSError:
            error = "表格信息保存失败，请先检查数据目录和飞书创建结果"
        except Exception:
            error = "商品发布表准备失败，请核对飞书表格和权限后重试"
        finally:
            with self.lock:
                self.problem = (path, error) if error else None
                self.running = False

    def preview(self, *, window_seqs=None):
        path, _, client = self._account()
        state = _load(path)
        if not state.get("ready") or self.running:
            raise BitableError("请先完成商品发布表的创建和字段检查")
        token, table_id = _identifier(state["token"]), _identifier(state["table_id"])
        columns = _schema(client, token, table_id, preview=True)
        rows = []
        for record in client.records(token, table_id, columns):
            fields = record.get("fields")
            if fields is None or fields == {}:
                continue
            if not isinstance(fields, dict):
                raise BitableError("飞书商品记录格式有误，请核对表格")
            if window_seqs is not None:
                if _number(fields.get("比特窗口序号")) not in window_seqs:
                    continue
                if field_text(fields.get("发布状态")).strip() not in {"", "待发布"}:
                    continue
            # 飞书可能在空行返回未勾选的复选框。显式填写的数值 0 仍需展示和校验。
            if any(value or type(value) in (int, float) for key, value in fields.items() if key in SPEC):
                rows.append(preview_row(fields))
        if self._account()[0] != path:
            raise BitableError("飞书应用已切换，请重新读取")
        return rows

    def open(self):
        path, _, _ = self._account()
        state = _load(path)
        if not state.get("shared"):
            raise BitableError("请先检查并补齐商品发布表")
        token = _identifier(state["token"])
        # 只允许打开本机记录的飞书表格，前端不传入链接。
        host = urlsplit(state["url"]).hostname or ""
        if not re.fullmatch(r"[a-zA-Z0-9-]+\.feishu\.cn", host):
            host = "www.feishu.cn"
        url = f"https://{host}/base/{token}"
        if state.get("table_id"):
            url += "?table=" + _identifier(state["table_id"])
        if not webbrowser.open_new_tab(url):
            raise BitableError("无法打开系统浏览器，请在飞书中查看闲鱼工作台")
