"""只用虚构订单和模拟的闲鱼页面验证手动退款。"""

from unittest.mock import MagicMock

import pytest

from goofish_bridge import refunds

ORDER, REFUND = "7000001", "8000002"


def button():
    api = {"apiName": "mtop.taobao.idle.merchant.refund.agree.url.query", "params": {"refundId": REFUND}}
    confirm = {"name": "确定", "code": "agreeRefundApply", "clickEvent": {"data": {"mtop": api}}}
    dialog = {"title": "同意退款？", "content": "同意后将会立即退款3.20元，请确认", "buttonList": [confirm]}
    event = {"type": "doubleCheck", "data": {"doubleCheck": {"doubleCheckVO": dialog}}}
    return {"code": "agreeRefundApply", "name": "同意退款", "clickEvent": event}


def item():
    return {"commonData": {"orderId": ORDER, "refundStatus": "1", "itemId": "345",
                           "orderStatus": "未发货退款"},
            "priceVO": {"refundFee": "3.20"}, "itemVO": {"title": "测试商品"},
            "refundInfoVO": {"refundId": REFUND, "refundType": "1", "goodsNeeds": "0",
                             "reason": "双方协商一致/与卖家协商一致", "gmtCreate": "2026-01-01 12:00:00",
                             "refundStatus": "等待卖家处理", "refundStatusDesc": "剩余 1 天"},
            "rightVO": {"btnList": [button()]}}


def detail():
    info = {"applyMoney": "3.20", "refundType": "REFUND", "refundId": REFUND,
            "refundStatus": "REFUND_WAIT_SELLER_AGREE", "reasonText": "与卖家协商一致",
            "csStatus": "CS_NOT_NEED_HANDLE", "goodsStatus": "UNSHIPPED"}
    return {"seller": True, "orderId": ORDER, "refundId": REFUND, "itemId": "345", "refundStatus": 1,
            "components": [{"render": "bottomBar", "data": [button()]},
                           {"render": "basicRefundInfo", "data": info}]}


def test_preview_and_detail():
    row = refunds.parse_item(item())
    assert row.eligible and row.amount == "3.20"
    refunds.check_detail(detail(), row)
    assert not refunds.completed(detail(), row)
    assert refunds.completed(dict(detail(), refundStatus=5), row)
    assert not refunds.completed(dict(detail(), refundStatus=5, refundId="8000003"), row)
    assert not refunds.completed(dict(detail(), refundStatus=5, seller=False), row)


@pytest.mark.parametrize("part,field,value", [
    ("commonData", "refundStatus", "5"), ("refundInfoVO", "goodsNeeds", "1"),
    ("refundInfoVO", "refundType", "2"), ("rightVO", "btnList", []),
    ("rightVO", "btnList", [button(), button()]), ("rightVO", "btnList", None),
    ("priceVO", "refundFee", "3.21"),
])
def test_disallow_unsafe_preview(part, field, value):
    data = item()
    data[part][field] = value
    assert not refunds.parse_item(data).eligible


@pytest.mark.parametrize("amount", ["", None, "0", "-1", "0.001", "NaN", "3e2", 3.2])
def test_invalid_amount(amount):
    data = item()
    data["priceVO"]["refundFee"] = amount
    with pytest.raises(ValueError):
        refunds.parse_item(data)


@pytest.mark.parametrize("change", [
    {"orderId": "7000003"}, {"seller": False}, {"refundStatus": 5}, {"refundId": "9000001"},
    {"itemId": "999"}, {"components": []}, {"components": None},
])
def test_wrong_detail(change):
    with pytest.raises(ValueError):
        refunds.check_detail(dict(detail(), **change), refunds.parse_item(item()))


@pytest.mark.parametrize("key,value", [
    ("refundStatus", "REFUND_CLOSED"), ("applyMoney", "3.21"), ("csStatus", "DISPUTE"),
    ("refundType", "RETURN"), ("refundId", "9000002"), ("reasonText", "其他原因"),
])
def test_changed_application(key, value):
    data = detail()
    data["components"][1]["data"][key] = value
    with pytest.raises(ValueError):
        refunds.check_detail(data, refunds.parse_item(item()))


def test_reject_wrong_button_target():
    data = detail()
    dialog = data["components"][0]["data"][0]["clickEvent"]["data"]["doubleCheck"]["doubleCheckVO"]
    dialog["buttonList"][0]["clickEvent"]["data"]["mtop"]["params"]["refundId"] = "8000003"
    with pytest.raises(ValueError):
        refunds.check_detail(data, refunds.parse_item(item()))


def test_changed_account_does_not_open_browser(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(refunds, "BitBrowserClient", client)
    monkeypatch.setattr(refunds, "account_profile", lambda *_: ("profile", "another"))
    with pytest.raises(ValueError, match="绑定"):
        refunds.query(None, {}, "A1", "original", "")
    client.assert_not_called()


@pytest.mark.parametrize("verify,finished,expected", [
    (True, False, "VERIFY"), (False, False, "UNKNOWN"), (False, True, "DONE"),
])
def test_confirmation_checks_platform_result(monkeypatch, verify, finished, expected):
    dialog, page = MagicMock(), MagicMock()
    dialog.inner_text.return_value = "同意退款\n同意后将直接退款3.20给买家，请谨慎操作"
    dialog.locator.return_value.count.return_value = int(verify)
    monkeypatch.setattr(refunds, "_identity", lambda *_: None)
    monkeypatch.setattr(refunds, "_load", lambda *_: dict(detail(), refundStatus=5 if finished else 1))
    assert refunds._submit(page, "seller", refunds.parse_item(item()), dialog) == expected
    assert dialog.get_by_role.return_value.click.call_count == (0 if verify else 1)


def test_confirmation_failure_never_retries(monkeypatch):
    from playwright.sync_api import Error

    dialog = MagicMock()
    dialog.inner_text.return_value = "同意退款\n同意后将直接退款3.20给买家，请谨慎操作"
    dialog.locator.return_value.count.return_value = 0
    monkeypatch.setattr(refunds, "_identity", lambda *_: None)
    click = dialog.get_by_role.return_value.click
    click.side_effect = Error("断网")
    assert refunds._submit(MagicMock(), "seller", refunds.parse_item(item()), dialog) == "UNKNOWN"
    click.assert_called_once()


def test_different_modal_amount_is_blocked(monkeypatch):
    page = MagicMock()
    page.locator.return_value.inner_text.return_value = "订单 7000001 退款编号 8000002"
    page.get_by_role.return_value.inner_text.return_value = "同意退款\n同意后将直接退款6.40给买家"
    monkeypatch.setattr(refunds, "_load", lambda *_: detail())
    monkeypatch.setattr(refunds, "_identity", lambda *_: None)
    with pytest.raises(ValueError, match="不符"):
        refunds._open_confirmation(page, "seller", refunds.parse_item(item()))
    page.get_by_role.return_value.get_by_role.return_value.click.assert_not_called()
