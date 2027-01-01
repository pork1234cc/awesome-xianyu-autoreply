"""仅根据已实测字段规范化消息，未知结构保留异常，不猜路由。"""

from __future__ import annotations

import base64
import json
import re
import time
from contextlib import suppress
from urllib.parse import parse_qs, urlsplit

from goofish_bridge.goofish_adapter import normalize_id

UNSUPPORTED_TEXT = "收到暂不支持解析的消息，请到闲鱼查看。"
ITEM_SUMMARIES = frozenset({
    "[宝贝]", "[商品]", "[宝贝链接]", "[商品链接]", "[商品卡片]", "[宝贝卡片]", "[分享宝贝]", "[分享商品]",
})
CARD_SUMMARIES = ITEM_SUMMARIES | frozenset({
    "[卡片消息]", "[订单消息]", "[系统消息]", "[系统通知]", "[交易消息]",
    "[我已拍下，待付款]", "[我已付款，等待你发货]", UNSUPPORTED_TEXT,
})
_NOTICE_PATTERN = re.compile(r"\[[^\[\]]{1,200}\]")
LINK_PREFIX = "[链接]"
PRICE = re.compile(r"\d{1,9}(\.\d{1,2})?")


def is_link_summary(text):
    """闲鱼分享消息的推送摘要为「[链接]」加截断标题，链接也可能指向非商品。"""
    return isinstance(text, str) and text.lstrip().startswith(LINK_PREFIX)


def is_notice(text):
    """方括号提示、纯表情和待补拉的分享摘要不作为买家提问，不自动回复也不进 AI 上下文。

    2026-11-20 真机：我方回复提到价格后，闲鱼会以买家 UID 推送“[不想宝贝被砍价?设置不砍价回复  ]”。
    """
    return isinstance(text, str) and (is_link_summary(text) or bool(_NOTICE_PATTERN.fullmatch(text.strip())))


_MARKUP_TAG = re.compile(r"</?[A-Za-z][^<>]{0,4000}>")


def strip_markup(text):
    """去掉卡片正文中的 HTML 标签，保留可见文字。

    2026-11-21 正式库：如“不想宝贝被砍价? <a size=13 href="fleamarket://...">设置不砍价回复</a>”，界面曾原样显示标签。"""
    if not isinstance(text, str) or "<" not in text:
        return text
    return re.sub(r"[ \t]{2,}", " ", _MARKUP_TAG.sub("", text)).strip()


# 订单卡片首行（或方括号摘要）开头 → 订单状态。2026-11-23 正式库实见的卡片文字，按首行前缀匹配。
_ORDER_STAGES = (
    ("我已拍下，待付款", "待付款"),
    ("我已付款，等待你发货", "待发货"),
    ("我已成功小刀，待发货", "待发货"),  # 2026-12-27 两笔小刀订单的刀成卡片
    ("未付款，买家关闭了订单", "已关闭"), ("未付款，买家关闭订单", "已关闭"),
    ("你已发货", "已发货"), ("卖家已发货", "已发货"),
    ("买家已确认收货，交易成功", "交易成功"), ("你已确认收货，交易成功", "交易成功"),
    ("超时未付款，系统关闭了订单", "已关闭"), ("你关闭了订单", "已关闭"),
    ("退款成功，钱款已原路退返", "已关闭"),
    ("我发起了退款申请", "退款中"),  # 2026-12-19 测试订单实见
)


def _card_lines(text):
    """卡片正文或方括号摘要的各行；非字符串返回空列表。"""
    if not isinstance(text, str):
        return []
    text = text.strip()
    if is_notice(text):
        text = text[1:-1].strip()
    return [line.strip() for line in text.splitlines()] or [""]


def order_stage(text):
    """从订单卡片正文或方括号摘要识别订单状态，识别不了返回空串。

    只按首行前缀匹配，调用方须限定为卡片或系统提示，买家手打的“多久发货”等不会进来。
    小刀付款可能仍在等刀成或买家确认，只有明确的卖家发货信号才进入待发货。"""
    lines = _card_lines(text)
    if not lines:
        return ""
    first = lines[0]
    for prefix, stage in _ORDER_STAGES:
        if first.startswith(prefix):
            return stage
    if first.startswith(("我已小刀", "小刀成功", "已刀成", "刀成了", "刀成，")):
        if "待刀成" in first:
            return "待刀成"
        if any("待买家确认" in line or "等待买家确认" in line for line in lines):
            return "待确认"
        if "等待你发货" in first or "去发货" in lines[1:]:
            return "待发货"
        return "待确认"
    return ""


# 订单卡片首行 → 本账号在该订单里的身份。2026-12-19 两个自有账号互拍实测：买家发的卡片（拍下、付款、小刀、
# 退款）只推给卖家，平台按各自视角推“你已发货”“卖家已发货”等。
_ORDER_ROLES = (
    ("我已拍下", "seller"), ("我已付款，等待你发货", "seller"), ("我已小刀", "seller"),
    ("你已发货", "seller"), ("买家已确认收货", "seller"), ("我发起了退款申请", "seller"),
    ("未付款，买家关闭", "seller"),
    ("我已修改价格", "buyer"), ("卖家已发货", "buyer"), ("你已确认收货", "buyer"),
)


def order_role(text):
    """从订单卡片正文或方括号摘要判断本账号是卖家（seller）还是买家（buyer），判断不了返回空串。"""
    lines = _card_lines(text)
    first = lines[0] if lines else ""
    if order_stage(text) == "待发货":
        return "seller"
    return next((role for prefix, role in _ORDER_ROLES if first and first.startswith(prefix)), "")


_DISPLAY_ORDER = (
    "title", "subTitle", "subtitle", "itemTitle", "statusText", "text", "content",
    "firstLineText", "desc", "description", "summary", "detailNotice", "searchableContent",
    "reminderContent", "tip", "tag", "timeString", "buttonText",
)
_DISPLAY_FIELDS = frozenset(_DISPLAY_ORDER)
_CARD_CONTAINERS = _DISPLAY_FIELDS | frozenset({
    "card", "cardData", "template", "templateData", "data", "body", "header", "footer",
    "sections", "items", "list", "fields", "buttons", "button", "main", "notice",
    "dxCard", "item", "exContent", "descInfo",
})


def _display_text(payload):
    """只提取展示字段；有界遍历，不展示路由、Token、脚本及原始协议。"""
    lines, seen = [], set()
    remaining, visited = 4000, 0

    def visit(value, field="", depth=0):
        nonlocal remaining, visited
        visited += 1
        if depth > 8 or visited > 200 or remaining <= 0:
            return
        if isinstance(value, dict):
            # 展示顺序固定为标题、正文、补充说明，避免上游先放按钮造成阅读混乱。
            for name in _DISPLAY_ORDER:
                if name in value:
                    visit(value[name], name, depth + 1)
            for name, child in value.items():
                if name in _CARD_CONTAINERS and name not in _DISPLAY_FIELDS:
                    visit(child, name, depth + 1)
        elif isinstance(value, list):
            for child in value[:50]:
                visit(child, field, depth + 1)
        elif isinstance(value, str):
            clean = value.strip()
            if field in _CARD_CONTAINERS and clean.startswith(("{", "[")) and len(clean) <= 65536:
                try:
                    nested = json.loads(clean)
                except (ValueError, RecursionError):
                    pass
                else:
                    visit(nested, field, depth + 1)
                    return
            if field in _DISPLAY_FIELDS:
                clean = strip_markup(clean)
            if (field in _DISPLAY_FIELDS and clean and clean not in CARD_SUMMARIES
                    and clean not in seen and not clean.startswith(("https://", "http://", "app://"))):
                seen.add(clean)
                line = clean[:max(0, remaining - bool(lines))]
                if line:
                    lines.append(line)
                    remaining -= len(line) + (len(lines) > 1)

    visit(payload)
    return "\n".join(lines)


def _notice_text(extension):
    # 只读取已观察到的正文摘要字段；reminderTitle 是昵称，不能作为系统标题。
    fields = {name: extension.get(name) for name in
              ("detailNotice", "searchableContent", "reminderContent")}
    return _display_text(fields)


def _image_url(payload):
    image = payload.get("image") if isinstance(payload, dict) else None
    pics = image.get("pics") if isinstance(image, dict) else None
    if not isinstance(pics, list) or len(pics) != 1 or not isinstance(pics[0], dict):
        return ""
    raw = pics[0].get("url")
    if not isinstance(raw, str) or not raw or len(raw) > 2048:
        return ""
    url = "https:" + raw if raw.startswith("//") else raw
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "img.alicdn.com"
            or not parsed.path or parsed.username or parsed.password or parsed.port not in (None, 443)):
        return ""
    return url


def item_pic_url(raw):
    """商品主图和头像地址：只接受阿里图片 CDN（*.alicdn.com），协议相对或 http 地址补成 https。

    探针库已脱敏，真实主图域名尚未实测，故放宽到 alicdn 子域；界面 CSP 同步放行。"""
    if not isinstance(raw, str) or len(raw) > 2048:
        return ""
    raw = raw.strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("http://"):
        raw = "https://" + raw[7:]
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return ""
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or not re.fullmatch(r"(?:[a-z0-9-]+\.)+alicdn\.com", host) or not parsed.path
            or parsed.username or parsed.password or port not in (None, 443)):
        return ""
    return raw


def profile_avatar(raw):
    """个人主页头部接口 mtop.idle.web.user.page.head 回包里的头像 data.module.base.avatar.avatar
    （2026-11-24 用 A3 账号实测）；与商品主图同样只接受 alicdn 并补成 https，取不到返回空串。"""
    try:
        url = raw["data"]["module"]["base"]["avatar"]["avatar"]
    except (KeyError, TypeError):
        return ""
    return item_pic_url(url)


def profile_nickname(raw):
    """个人主页头部接口回包里的闲鱼昵称 data.module.base.displayName（2026-11-25 用 A3 账号实测），
    供界面显示本店名称；取不到或超过 50 字返回空串。"""
    try:
        name = raw["data"]["module"]["base"]["displayName"]
    except (KeyError, TypeError):
        return ""
    name = name.strip() if isinstance(name, str) else ""
    return name if len(name) <= 50 else ""


def _query(url):
    if not isinstance(url, str) or len(url) > 4096:
        return {}
    try:
        return parse_qs(urlsplit(url).query, max_num_fields=100)
    except ValueError:
        return {}


def _valid_item(value):
    value = str(value or "")
    return value if is_item_id(value) and value.strip("0") else ""


def _native_item(payload):
    """商品卡片携带的是被分享的宝贝，允许与会话最初咨询的商品不同。"""
    if payload.get("contentType") not in (7, 16, None):
        return None
    card = payload.get("itemCard")
    item = card.get("item") if isinstance(card, dict) else None
    if not isinstance(item, dict) or not (item_id := _valid_item(item.get("itemId"))):
        return None
    title = item.get("title")
    price = str(item.get("price", "")).strip().lstrip("¥￥").strip()
    return {"item_id": item_id, "title": strip_markup(title).strip()[:200] if isinstance(title, str) else "",
            "price": price if PRICE.fullmatch(price) else "", "pic": item_pic_url(item.get("mainPic"))}


def _shared_snapshot(event):
    return {"item_id": event["item_id"], "title": event.get("item_title", ""),
            "pic": event.get("item_pic", ""), "price": ""}


def item_card_payload(card):
    """只组装网页版发送宝贝使用的公开字段，不发送本地商品资料和发货说明。"""
    if (not isinstance(card, dict) or not is_item_id(card.get("item_id")) or not card["item_id"].strip("0")
            or not isinstance(card.get("title"), str) or not card["title"].strip()
            or not isinstance(card.get("price"), str) or not PRICE.fullmatch(card["price"])):
        raise ValueError("商品卡片信息不完整，请重新同步商品")
    item = {"itemId": card["item_id"], "title": card["title"], "mainPic": item_pic_url(card.get("pic")),
            "price": "¥" + card["price"]}
    return {"contentType": 7, "itemCard": {"itemTip": "我想要", "item": item}}


_ITEM_LINK = re.compile(
    r"(?<![\w./])(?:https?://(?:www\.)?goofish\.com/item/?|fleamarket://item(?:_detail)?/?)\?[^\s<>\"'，。！？）】]+",
    re.IGNORECASE,
)


def _link_items(text):
    for match in _ITEM_LINK.finditer(text[:65536]):
        query = _query(match.group())
        for value in query.get("id", []) + query.get("itemId", []):
            if item_id := _valid_item(value):
                yield item_id


def _message_item(event, extension, payload=None):
    """优先用消息扩展里的商品，主页会话再从分享卡片或闲鱼商品直链补齐。"""
    event["item_id"] = ""
    if event["parse_state"] != "OK":
        return
    sources = [extension]
    for field in ("bizTag", "extJson"):
        raw = extension.get(field)
        try:
            parsed = json.loads(raw) if isinstance(raw, str) and len(raw) <= 65536 else raw
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, dict):
            sources.append(parsed)
    url = extension.get("reminderUrl")
    ids = _query(url).get("itemId", []) + [source.get("itemId") for source in sources]
    item_id = next((value for candidate in ids if (value := _valid_item(candidate))), "")
    shared = set()
    if isinstance(url, str):
        shared.update(_link_items(url))
    if event["message_type"] in ("text", "text_or_summary"):
        shared.update(_link_items(event["text"]))
    if payload and payload.get("contentType") not in (1, 2):
        for node in _card_nodes(payload):
            if isinstance(node, dict):
                sources.append(node)
                if candidate := _valid_item(node.get("itemId")):
                    shared.add(candidate)
                for field in ("targetUrl", "url", "jumpUrl", "itemUrl"):
                    if isinstance(node.get(field), str):
                        shared.update(_link_items(node[field]))
    if not item_id and len(shared) == 1:
        item_id = next(iter(shared))
        event["item_shared"] = True
    if not item_id:
        return
    event["item_id"] = item_id
    for source in sources:
        source_id = _valid_item(source.get("itemId"))
        if (source_id and source_id != item_id) or (not source_id and shared - {item_id}):
            continue
        title = source.get("itemTitle")
        if not title and event.get("item_shared") and source_id == item_id:
            title = source.get("title")
        if isinstance(title, str) and title.strip():
            event.setdefault("item_title", strip_markup(title).strip()[:200])
        if pic := item_pic_url(source.get("itemMainPic") or source.get("itemPic")):
            event.setdefault("item_pic", pic)


_ORDER_ID = re.compile(r"[0-9]{6,25}")
_ITEM_ID = re.compile(r"[0-9]{1,20}")


def is_order_id(value) -> bool:
    """订单号：6～25 位 ASCII 数字（入站识别、发货请求与账号进程发货共用）。"""
    return isinstance(value, str) and _ORDER_ID.fullmatch(value) is not None


def is_item_id(value) -> bool:
    """商品 ID：1～20 位 ASCII 数字。"""
    return isinstance(value, str) and _ITEM_ID.fullmatch(value) is not None


def _url_order_id(url):
    """“去发货”等按钮链接：查询参数 orderId / bizOrderId，或 order_detail 链接的 id 参数。"""
    if not isinstance(url, str) or len(url) > 4096 or ("order" not in url.lower()):
        return []
    query = _query(url)
    if not query:
        return []
    parts = urlsplit(url)
    found = query.get("orderId", []) + query.get("bizOrderId", [])
    if re.search(r"order[_-]detail", (parts.netloc + parts.path).lower()):
        found += query.get("id", [])
    return found


def _card_nodes(payload):
    """卡片可能嵌套 JSON 字符串，限制遍历深度与总节点数。"""
    stack = [(payload, 0)]
    for _ in range(400):
        if not stack:
            return
        node, depth = stack.pop()
        if depth > 10:
            continue
        if isinstance(node, str):
            node = node.strip()
            if node.startswith(("{", "[")) and len(node) <= 65536:
                with suppress(ValueError, RecursionError):
                    stack.append((json.loads(node), depth + 1))
                continue
        yield node
        if isinstance(node, (dict, list)):
            children = node.values() if isinstance(node, dict) else node[:50]
            for child in children:
                if len(stack) >= 400:
                    break
                stack.append((child, depth + 1))


def _order_id(payload, extension):
    """只认卡片链接里的唯一订单号，多个不同订单号时不猜测。"""
    candidates = []
    for node in _card_nodes(payload):
        if isinstance(node, str):
            candidates.extend(_url_order_id(node))
    if isinstance(extension, dict):
        candidates.extend(_url_order_id(extension.get("reminderUrl")))
    found = {str(c) for c in candidates if is_order_id(str(c))}
    return found.pop() if len(found) == 1 else ""


def _session_extensions(raw):
    """会话激活事件的 (cid, sessionInfo.extensions)；内外两层会话 ID 不一致或结构未知时返回 None。"""
    operation = raw.get("operation") if isinstance(raw, dict) else None
    info = operation.get("sessionInfo") if isinstance(operation, dict) else None
    extensions = info.get("extensions") if isinstance(info, dict) else None
    if not isinstance(extensions, dict):
        return None
    if "sessionId" in info and info["sessionId"] != raw.get("sessionId"):
        return None
    try:
        return normalize_id(raw.get("sessionId")), extensions
    except ValueError:
        return None


def session_item(raw):
    """会话激活事件（买家从商品页进入聊天）的商品：operation.sessionInfo.extensions 的 itemId、itemTitle 与主图 itemMainPic。

    只接受纯数字商品 ID，且内外两层会话 ID 一致；否则返回 None。主图不合法时留空。"""
    session = _session_extensions(raw)
    if session is None:
        return None
    cid, extensions = session
    item_id = extensions.get("itemId")
    if not _valid_item(item_id):
        return None
    title = extensions.get("itemTitle")
    return {"cid": cid, "item_id": str(item_id), "title": title.strip()[:200] if isinstance(title, str) else "",
            "pic": item_pic_url(extensions.get("itemMainPic"))}


def session_order(raw):
    """会话激活事件里的订单号 operation.sessionInfo.extensions.orderId（2026-09 探针库已见该路径）。

    只接受纯数字订单号，商品 ID 不合法时留空；否则返回 None。"""
    session = _session_extensions(raw)
    if session is None:
        return None
    cid, extensions = session
    order_id = extensions.get("orderId")
    if isinstance(order_id, bool) or not is_order_id(str(order_id or "")):
        return None
    item_id = extensions.get("itemId")
    item_id = _valid_item(item_id)
    return {"cid": cid, "order_id": str(order_id), "item_id": item_id, "source": "session"}


def _event(key, uid, cid, customer, source, source_time, text, nickname, kind, offline=False):
    now = time.time()
    valid = True
    try:
        cid, customer = normalize_id(cid), normalize_id(customer)
        if not isinstance(source, str) or not source:
            raise ValueError("缺少可信源消息 ID")
        timestamp = int(source_time) / 1000
        if not 946684800 < timestamp <= now + 86400:
            raise ValueError("消息时间异常")
    except (ValueError, TypeError):
        timestamp, valid = None, False
    if not isinstance(text, str):
        text, kind, valid = "", "unsupported", False
    if not isinstance(nickname, str):
        nickname = "昵称未知"
    return dict(account_key=key, account_uid=uid, cid=cid if isinstance(cid, str) else "",
                customer_uid=customer if isinstance(customer, str) else "",
                source_message_id=source if isinstance(source, str) else None,
                source_time=timestamp, received_at=now, text=text or UNSUPPORTED_TEXT,
                customer_name=nickname or "昵称未知", message_type=kind,
                parse_state="OK" if valid else "ERROR", offline=offline)


def _all_read(receivers, unread):
    """只采信明确的接收人数和未读人数，缺字段、布尔值、空接收列表都不算。"""
    return type(receivers) is int and receivers > 0 and type(unread) is int and unread == 0


def sender_read_receipts(raw):
    """闲鱼 40103 发送者回执，单条和批量都按单聊会话及服务端消息编号匹配。"""
    events = raw.get("events", raw.get("1"))
    if not isinstance(events, list):
        events = [raw]
    reads = []
    for event in events:
        if not isinstance(event, dict):
            continue
        mid = event.get("messageId", event.get("1"))
        kind = event.get("conversationType", event.get("5"))
        if (type(kind) is not int or kind != 1 or not isinstance(mid, str) or not mid or mid != mid.strip()
                or not _all_read(event.get("receiverCount", event.get("2")), event.get("unreadCount", event.get("3")))):
            continue
        try:
            cid = normalize_id(event.get("cid", event.get("4")))
        except ValueError:
            continue
        reads.append((cid, mid))
    return reads


def from_push(decoded, key, uid):
    one = decoded.get("1")
    if not isinstance(one, dict) or not isinstance(one.get("10"), dict):
        return None
    ext = one["10"]
    sender = ext.get("senderUserId", "")
    identity = (one.get("1") or {}).get("1", "") if isinstance(one.get("1"), dict) else ""
    item = _event(key, uid, one.get("2", ""), sender, one.get("3"), one.get("5"),
                  ext.get("reminderContent", ""), ext.get("reminderTitle", ""),
                  "text_or_summary")
    summary = ext.get("reminderContent", "")
    if isinstance(summary, str) and (not summary.strip() or summary in CARD_SUMMARIES):
        # 分享摘要里的 searchableContent 可能是商品标题，不当作买家输入或订单状态。
        if summary not in ITEM_SUMMARIES:
            item["text"] = _notice_text(ext) or item["text"]
        item["needs_history"] = True
    elif is_notice(summary) and order_stage(summary):
        item["needs_history"] = True
    if identity and (not isinstance(identity, str) or identity.removesuffix("@goofish") != sender):
        item["parse_state"] = "ERROR"
        item["text"] = "消息发送者字段不一致，请到闲鱼核对。"
    if is_link_summary(summary):
        # 实测 reminderUrl.itemId 是进入聊天时的商品，真正分享的商品要从同源历史的 itemCard 读取。
        item["item_id"] = ""
        item["needs_history"] = True
        return item
    _message_item(item, ext)
    if item["item_id"] and isinstance(summary, str) and summary in ITEM_SUMMARIES:
        item.update(item_card=_shared_snapshot(item), item_shared=True)
    return item


def from_history(model, key, uid, offline=True):
    message = model.get("message") if isinstance(model, dict) else None
    message = message if isinstance(message, dict) else {}
    ext, content = message.get("extension"), message.get("content")
    ext = ext if isinstance(ext, dict) else {}
    content = content if isinstance(content, dict) else {}
    text, kind, image_url, payload = "", "unsupported", "", None
    try:
        custom = content.get("custom") or {}
        if custom.get("data"):
            payload = json.loads(base64.b64decode(custom["data"], validate=True))
        else:
            payload = content
        if not isinstance(payload, dict):
            raise ValueError("消息正文不是对象")
        if payload.get("contentType") == 1:
            text, kind = (payload.get("text") or {}).get("text", ""), "text"
        elif payload.get("contentType") == 2:
            text, kind = "客户发送了一张图片，请到闲鱼查看。", "image"
            image_url = _image_url(payload)
        else:
            text = _display_text(payload)
            if text:
                kind = "card"
    except (ValueError, TypeError, UnicodeDecodeError, AttributeError):
        text = ""
    if not text:
        text = _notice_text(ext)
        if text:
            kind = "card"
        elif isinstance(ext.get("reminderContent"), str):
            text = ext["reminderContent"]
    event = _event(key, uid, message.get("cid", ""), ext.get("senderUserId", ""),
                   message.get("messageId"), message.get("createAt"), text,
                   ext.get("reminderTitle", ""), kind, offline)
    # 外层 readStatus 只描述当前账号。卖家发出的消息要看内层接收者计数。
    if (event["parse_state"] == "OK" and event["customer_uid"] == uid
            and model.get("msgStatus", 1) == 1 and message.get("displayStyle", 1) == 1
            and message.get("msgReadStatusSetting", 1) == 1 and not message.get("msgReadStatusDowngrade")
            and _all_read(message.get("receiverCount"), message.get("unreadCount"))):
        event["buyer_read"] = True
    if isinstance(payload, dict) and event["parse_state"] == "OK":
        card = _native_item(payload)
        if card:
            event.update(item_card=card, message_type="card", text="[商品卡片] " + (card["title"] or card["item_id"]))
            # 可用来显示商品，不能据此确定订单的发货商品。
            event.update(item_id=card["item_id"], item_shared=True, item_title=card["title"], item_pic=card["pic"])
            return event
    # 通用链接同样可能带原会话的编号。未取到原生商品卡片时，只采纳正文里的分享目标。
    share = is_link_summary(ext.get("reminderContent"))
    _message_item(event, {} if share else ext, payload if isinstance(payload, dict) else None)
    if image_url and event["parse_state"] == "OK":
        event["image_url"] = image_url
    # 只从卡片取订单号：买家手打的文字（contentType 1）即使含链接也不识别。
    if kind == "card" and event["parse_state"] == "OK":
        order_id = _order_id(payload, ext)
        if order_id:
            event["order_id"] = order_id
            return event
    # 旧版分享卡片用 dxCard 或 cardData 表达，普通文字直链仍按文字显示。
    if kind in ("card", "unsupported") and event.get("item_id") and not order_stage(text) and not order_role(text):
        summary = ext.get("reminderContent")
        explicit = isinstance(summary, str) and summary in ITEM_SUMMARIES
        legacy = (event.get("item_shared") and (event.get("item_title") or event.get("item_pic"))
                  and isinstance(payload, dict) and payload.get("contentType") not in (14, 26, 28))
        if explicit or legacy:
            event.update(item_card=_shared_snapshot(event), item_shared=True)
    return event
