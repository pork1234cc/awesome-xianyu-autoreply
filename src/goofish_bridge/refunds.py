"""本人手动处理仅退款。通过绑定窗口操作卖家页，不直接请求闲鱼接口。"""

import re
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlsplit

from goofish_bridge.bitbrowser_cookie import BitBrowserClient, BitBrowserError, plain_failure
from goofish_bridge.config import bitbrowser_api_url
from goofish_bridge.item_sync import account_profile, context_uid
from goofish_bridge.messages import is_item_id, is_order_id

SELLER = "https://seller.goofish.com/?site=COMMONPRO#/seller-trade/refund-manage"
LIST = "mtop.taobao.idle.merchant.refund.list"
DETAIL = "mtop.taobao.idle.merchant.refund.detail"
CHANGED = "退款信息或操作权限已变化，请重新查询并核对。"


@dataclass(frozen=True)
class Refund:
    order_id: str
    refund_id: str
    item_id: str
    title: str
    amount: str
    reason: str
    created: str
    status: str
    hint: str
    eligible: bool


def _amount(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", value) or Decimal(value) <= 0:
        raise ValueError("无法核对退款金额，请在闲鱼查看。")
    return f"{Decimal(value):.2f}"


def _matches_money(text, amount):
    values = re.findall(r"[0-9]+(?:\.[0-9]+)?", text)
    return len(values) == 1 and _amount(values[0]) == amount


def _allowed(buttons, refund_id, amount):
    """只接受平台返回的同意退款二次确认，核对其中的金额和操作目标。"""
    try:
        button, = [b for b in buttons if b["code"] == "agreeRefundApply"]
        event = button["clickEvent"]
        dialog = event["data"]["doubleCheck"]["doubleCheckVO"]
        confirm, = [b for b in dialog["buttonList"] if b["code"] == "agreeRefundApply"]
        api = confirm["clickEvent"]["data"]["mtop"]
        return (button["name"] == "同意退款" and event["type"] == "doubleCheck"
                and dialog["title"] == "同意退款？" and _matches_money(dialog["content"], amount)
                and confirm["name"] == "确定" and api["params"]["refundId"] == refund_id
                and api["apiName"] == "mtop.taobao.idle.merchant.refund.agree.url.query")
    except (KeyError, TypeError, ValueError):
        return False


def parse_item(data):
    """只提取界面展示和核对需要的字段，不转发平台动作、地址或整份响应。"""
    common, info = data["commonData"], data["refundInfoVO"]
    order, number, item = common["orderId"], info["refundId"], common["itemId"]
    if not is_order_id(order) or not is_order_id(number) or not is_item_id(item):
        raise ValueError("闲鱼返回的订单或退款编号无效。")
    amount = _amount(data["priceVO"]["refundFee"])
    eligible = (common["refundStatus"] == "1" and info.get("refundType") == "1"
                and info.get("goodsNeeds") == "0" and bool(info.get("reason"))
                and _allowed((data.get("rightVO") or {}).get("btnList"), number, amount))
    return Refund(order, number, item, data["itemVO"]["title"], amount, info.get("reason") or "",
                  info["gmtCreate"], info["refundStatus"], info.get("refundStatusDesc") or "", eligible)


def _same_refund(data, row):
    return (data.get("seller") is True and data.get("orderId") == row.order_id
            and data.get("refundId") == row.refund_id and data.get("itemId") == row.item_id)


def completed(data, row):
    return _same_refund(data, row) and data.get("refundStatus") == 5


def check_detail(data, row):
    if not row.eligible or not _same_refund(data, row) or data.get("refundStatus") != 1:
        raise ValueError(CHANGED)
    parts = data.get("components") or []
    try:
        info, = [p["data"] for p in parts if p.get("render") == "basicRefundInfo"]
        bars, = [p["data"] for p in parts if p.get("render") == "bottomBar"]
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(CHANGED) from exc
    if not (info.get("refundStatus") == "REFUND_WAIT_SELLER_AGREE" and info.get("refundType") == "REFUND"
            and info.get("csStatus") == "CS_NOT_NEED_HANDLE" and info.get("refundId") == row.refund_id
            and _amount(info.get("applyMoney")) == row.amount
            and info.get("reasonText") in (row.reason, row.reason.rsplit("/", 1)[-1])
            and _allowed(bars, row.refund_id, row.amount)):
        raise ValueError(CHANGED)


def _identity(page, uid):
    if urlsplit(page.url).netloc != "seller.goofish.com" or context_uid(page.context) != {uid}:
        raise ValueError("请在比特浏览器中登录对应的闲鱼卖家账号。")


@contextmanager
def _seller_page(root, config, key, uid, *, visible=False):
    from playwright.sync_api import Error, sync_playwright

    profile, expected = account_profile(root, key)
    if not uid or uid != expected:
        raise ValueError("店铺绑定已变化，请重新查询。")
    api = BitBrowserClient(bitbrowser_api_url(config), timeout=60)
    temporary = False
    try:
        pids = api._post("/browser/pids", {"ids": [profile]}) or {}
        if not isinstance(pids, dict) or api._leftover_headless(pids.get(profile)):
            raise ValueError("比特窗口正在后台使用，请稍后再试。")
        temporary = not visible and not pids.get(profile)
        opened = (api.open_headless(profile) if temporary else
                  api._post("/browser/open", {"id": profile, "queue": True, "ignoreDefaultUrls": True}))
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(opened["ws"], timeout=15000)
            page = None
            try:
                if len(browser.contexts) != 1 or context_uid(browser.contexts[0]) != {uid}:
                    raise ValueError("比特窗口未登录当前店铺，请在闲鱼核对登录账号。")
                page = browser.contexts[0].new_page()
                page.set_default_timeout(10000)
                if visible:
                    page.bring_to_front()
                yield page
            finally:
                # 核身窗口和付款结果由本人核对，不能随请求结束被关闭。
                if page is not None and not visible:
                    with suppress(Error):
                        page.close()
                if temporary:
                    with suppress(Error):
                        browser.new_browser_cdp_session().send("Browser.close")
    except BitBrowserError as exc:
        raise ValueError(plain_failure(exc, "请检查店铺的比特窗口和登录状态。")) from exc
    except Error as exc:
        raise ValueError("未能读取闲鱼退款页，请检查卖家权限、登录状态和网络。") from exc
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("闲鱼退款信息不完整，请在闲鱼核对。") from exc
    finally:
        if temporary:
            with suppress(BitBrowserError):
                api.close(profile)


def _response(response, name):
    url = urlsplit(response.url)
    return (url.scheme == "https" and url.hostname == "h5api.m.goofish.com"
            and url.path.startswith(f"/h5/{name}/") and response.request.method != "OPTIONS")


def _load(page, uid, row=None):
    url = SELLER
    if row:
        url += f"/refund-detail?orderId={row.order_id}&refundId={row.refund_id}"
    with page.expect_response(lambda r: _response(r, DETAIL if row else LIST), timeout=25000) as response:
        if page.url == url:
            page.reload(wait_until="domcontentloaded", timeout=30000)
        else:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
    _identity(page, uid)
    payload = response.value.json()
    if not any(s.startswith("SUCCESS") for s in payload.get("ret", [])):
        raise ValueError("闲鱼未返回退款信息，请在卖家工作台核对权限和登录状态。")
    return payload["data"]["data"]


def query(root, config, key, uid, order_id):
    """只在本人打开弹窗或手动刷新时读取卖家退款管理页。"""
    with _seller_page(root, config, key, uid) as page:
        data = _load(page, uid)
        rows = [parse_item(item) for item in data["items"]
                if not order_id or item["commonData"]["orderId"] == order_id]
        if len({r.refund_id for r in rows}) != len(rows):
            raise ValueError("发现重复退款编号，请在闲鱼核对。")
        return rows, str(data.get("nextPage")).lower() == "true"


def _open_confirmation(page, uid, row):
    """只打开官方二次确认框。核对详情页和弹窗中的实际显示金额。"""
    check_detail(_load(page, uid, row), row)
    action = page.get_by_role("button", name="同意退款", exact=True)
    action.wait_for(state="visible")
    text = page.locator("body").inner_text()
    if not all(re.search(rf"(?<![0-9]){number}(?![0-9])", text) for number in (row.order_id, row.refund_id)):
        raise ValueError(CHANGED)
    _identity(page, uid)
    action.click()
    dialog = page.get_by_role("dialog")
    dialog.wait_for(state="visible")
    message = dialog.inner_text()
    if "同意退款" not in message or "直接退款" not in message or not _matches_money(message, row.amount):
        raise ValueError("闲鱼确认框内容与预览不符，请在闲鱼核对，暂勿确认。")
    return dialog


def _submit(page, uid, row, dialog):
    """支付宝核身由本人在可见的官方窗口完成。普通确认至多点击一次，结果按重新读取的详情判断。"""
    from playwright.sync_api import Error

    frame = dialog.locator("iframe")
    confirm = dialog.get_by_role("button", name=re.compile(r"^确\s*定$"))
    try:
        frame.or_(confirm).first.wait_for(state="visible")
        if frame.count():
            return "VERIFY"
        _identity(page, uid)
        if not _matches_money(dialog.inner_text(), row.amount):
            raise ValueError(CHANGED)
        confirm.click()
        dialog.wait_for(state="hidden", timeout=15000)
        return "DONE" if completed(_load(page, uid, row), row) else "UNKNOWN"
    except (Error, ValueError, KeyError, TypeError, AttributeError):
        return "UNKNOWN"


def agree(root, config, key, uid, row):
    if not row.eligible:
        raise ValueError(CHANGED)
    with _seller_page(root, config, key, uid, visible=True) as page:
        dialog = _open_confirmation(page, uid, row)
        return _submit(page, uid, row, dialog)
