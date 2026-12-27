"""已实测协议字段与异常身份的规范化。"""

import base64
import json
import time

import pytest

from goofish_bridge.messages import (
    from_history,
    from_push,
    order_role,
    order_stage,
    profile_avatar,
    profile_nickname,
    session_item,
    session_order,
    strip_markup,
)


def test_verified_legacy_id_and_time_are_preserved():
    stamp = str(int(time.time() * 1000))
    raw = {"1": {"1": {"1": "buyer@goofish"}, "2": "chat@goofish", "3": "source.PNM",
                 "5": stamp, "10": {"senderUserId": "buyer", "reminderContent": "你好"}}}
    parsed = from_push(raw, "A1", "account")
    assert parsed["source_message_id"] == "source.PNM"
    assert parsed["source_time"] == int(stamp) / 1000
    assert parsed["cid"] == "chat"
    assert parsed["parse_state"] == "OK"


def test_conflicting_sender_prevents_reply():
    raw = {"1": {"1": {"1": "other@goofish"}, "2": "chat", "3": "source", "5": int(time.time() * 1000),
                 "10": {"senderUserId": "buyer", "reminderContent": "文字"}}}
    assert from_push(raw, "A1", "account")["parse_state"] == "ERROR"


def test_unknown_metadata_does_not_get_guessed_identity():
    assert from_push({"operation": {}}, "A1", "account") is None
    row = from_history({"message": {"extension": {"senderUserId": "buyer"}}}, "A1", "account")
    assert row["source_message_id"] is None
    assert row["parse_state"] == "ERROR"
    assert "display_time" not in row


def test_malformed_text_is_preserved_as_non_replyable_anomaly():
    raw = {"1": {"1": {"1": "buyer@goofish"}, "2": "chat", "3": "source",
                 "5": int(time.time() * 1000), "10": {
                     "senderUserId": "buyer", "reminderContent": {"unexpected": "object"}}}}
    result = from_push(raw, "A1", "account")
    assert isinstance(result["text"], str)
    assert result["parse_state"] == "ERROR"


def test_customer_image_history_keeps_verified_image_resource():
    payload = {"contentType": 2, "image": {"pics": [{
        "type": 0, "url": "https://img.alicdn.com/test.jpg", "width": 864, "height": 1920,
    }]}}
    model = {"message": {
        "cid": "chat@goofish", "messageId": "image-source",
        "createAt": str(int(time.time() * 1000)),
        "extension": {"senderUserId": "buyer", "reminderTitle": "客户"},
        "content": {"contentType": 101, "custom": {
            "data": base64.b64encode(json.dumps(payload).encode()).decode(),
        }},
    }}
    result = from_history(model, "A1", "account")
    assert result["message_type"] == "image"
    assert result["image_url"] == "https://img.alicdn.com/test.jpg"
    assert result["parse_state"] == "OK"


def card_history(payload, extension=None):
    return {"message": {
        "cid": "chat", "messageId": "card-source", "createAt": int(time.time() * 1000),
        "extension": {"senderUserId": "buyer", **(extension or {})},
        "content": {"contentType": 101, "custom": {
            "data": base64.b64encode(json.dumps(payload).encode("utf-8")).decode(),
        }},
    }}


def test_card_history_extracts_display_text_without_protocol_metadata():
    # 人工合成结构验证通用展示字段，不作为真实订单卡片格式的证据。
    payload = {"contentType": 10, "card": {
        "title": "等待发货", "sections": [{"text": "买家已付款"}, {"itemTitle": "测试商品"}],
        "orderId": "private-order", "token": "private-token", "url": "app://private-link",
    }}
    result = from_history(card_history(payload), "A1", "account")
    assert result["message_type"] == "card"
    assert result["text"] == "等待发货\n买家已付款\n测试商品"
    assert result["parse_state"] == "OK"


def test_system_card_history_preserves_extension_notice():
    result = from_history(card_history({"contentType": 12}, {
        "reminderContent": "[卡片消息]", "detailNotice": "交易已关闭", "searchableContent": "交易已关闭",
    }), "A1", "account")
    assert result["message_type"] == "card"
    assert result["text"] == "交易已关闭"


def test_broken_custom_card_keeps_readable_reminder():
    model = card_history({})
    model["message"]["content"]["custom"]["data"] = "broken"
    model["message"]["extension"]["reminderContent"] = "[我已拍下，待付款]"
    result = from_history(model, "A1", "account")
    assert result["text"] == "[我已拍下，待付款]"


def test_card_push_uses_notice_and_requests_history():
    raw = {"1": {"2": "chat", "3": "card-source", "5": int(time.time() * 1000), "10": {
        "senderUserId": "buyer", "reminderContent": "[卡片消息]", "detailNotice": "交易提醒",
    }}}
    result = from_push(raw, "A1", "account")
    assert result["text"] == "交易提醒"
    assert result["needs_history"] is True


@pytest.mark.parametrize("payload", [None, [], "文字", {"contentType": 10, "card": {}}])
def test_empty_or_invalid_card_payload_keeps_safe_fallback(payload):
    result = from_history(card_history(payload), "A1", "account")
    assert result["text"] == "收到暂不支持解析的消息，请到闲鱼查看。"


def test_card_text_extraction_is_bounded_and_deduplicated():
    payload = {"contentType": 10, "card": {"title": "重复", "text": "重复",
                                          "sections": [{"text": "长" * 10000}]}}
    result = from_history(card_history(payload), "A1", "account")
    assert result["text"].count("重复") == 1
    assert len(result["text"]) <= 4000


def test_card_data_json_string_and_direct_content_are_readable():
    model = card_history({})
    model["message"]["content"] = {"contentType": 10, "cardData": json.dumps({
        "title": "系统提醒", "body": {"text": "请及时处理订单"},
    })}
    result = from_history(model, "A1", "account")
    assert result["text"] == "系统提醒\n请及时处理订单"


def test_verified_dx_system_card_body_is_extracted_in_reading_order():
    # 路径来自真实历史，文字与账号使用合成值；不导出真实用户数据。
    payload = {"contentType": 28, "dxCard": {"item": {"main": {"exContent": {
        "button": {"text": "查看详情", "clickParam": {"args": {"token": "private"}}},
        "timeString": "今天", "tag": "系统通知", "title": "订单处理提醒",
        "content": "请及时处理已付款订单",
        "descInfo": {"firstLineText": "测试商品", "avatarName": "不展示的昵称"},
    }}}, "template": {"name": "private-template", "url": "https://private-template"}}}
    result = from_history(card_history(payload, {"reminderContent": "[卡片消息]"}),
                          "A1", "account")
    assert result["message_type"] == "card"
    assert result["text"].startswith("订单处理提醒\n请及时处理已付款订单")
    assert "测试商品" in result["text"]
    assert "private" not in result["text"]
    assert "不展示的昵称" not in result["text"]


@pytest.mark.parametrize("content_type,fields,expected", [
    (26, {"title": "已付款，等待发货", "desc": "请尽快安排发货"},
     "已付款，等待发货\n请尽快安排发货"),
    (25, {"title": "交易通知", "subTitle": "订单状态已更新"},
     "交易通知\n订单状态已更新"),
])
def test_verified_dx_order_structures_preserve_status_text(content_type, fields, expected):
    payload = {"contentType": content_type, "dxCard": {"item": {"main": {
        "clickParam": {"args": {"task_id": "private"}}, "exContent": fields,
        "targetUrl": "app://private",
    }}}}
    result = from_history(card_history(payload), "A1", "account")
    assert result["message_type"] == "card"
    assert result["text"] == expected


def test_verified_tip_body_is_displayed_without_extension_reminder():
    result = from_history(card_history({"contentType": 14, "tip": {"tip": "交易系统提示"}}),
                          "A1", "account")
    assert result["text"] == "交易系统提示"


@pytest.mark.parametrize("field", ["message", "extension"])
def test_malformed_history_metadata_does_not_crash(field):
    model = card_history({"contentType": 10, "card": {"title": "系统提醒"}})
    if field == "message":
        model["message"] = []
    else:
        model["message"]["extension"] = ["错误结构"]
    result = from_history(model, "A1", "account")
    assert result["parse_state"] == "ERROR"
    assert result["item_id"] == ""


def push_with(extension):
    return {"1": {"1": {"1": "buyer@goofish"}, "2": "chat@goofish", "3": "source",
                  "5": str(int(time.time() * 1000)),
                  "10": {"senderUserId": "buyer", "reminderContent": "还在吗", **extension}}}


@pytest.mark.parametrize(("extension", "expected"), [
    ({"reminderUrl": "fleamarket://message_chat?itemId=123456&peerUserId=9"}, "123456"),
    ({"bizTag": json.dumps({"itemId": "222"})}, "222"),
    ({"extJson": json.dumps({"itemId": 333})}, "333"),
    ({"reminderUrl": "fleamarket://chat?itemId=111", "bizTag": json.dumps({"itemId": "222"})}, "111"),
    ({"reminderUrl": "fleamarket://chat?itemId=abc", "extJson": json.dumps({"itemId": "444"})}, "444"),
    ({"reminderUrl": "fleamarket://chat?itemId=1;drop", "bizTag": "{坏 JSON"}, ""),
    ({"bizTag": json.dumps(["itemId"]), "extJson": 5}, ""),
    ({}, ""),
])
def test_item_id_extraction_prefers_reminder_url_and_rejects_non_digits(extension, expected):
    assert from_push(push_with(extension), "A1", "account")["item_id"] == expected


def test_shared_item_in_history_and_summary():
    push = from_push(push_with({"reminderContent": "[宝贝]", "itemId": "0"}), "A1", "account")
    assert push["needs_history"] and not push["item_id"]
    payload = {"contentType": 25, "dxCard": {"item": {"main": {
        "targetUrl": "fleamarket://item?id=555",
        "exContent": {"itemTitle": " 耳机 ", "itemMainPic": "//img.alicdn.com/p.jpg"}}}}}
    event = from_history(card_history(payload), "A1", "account")
    assert event["item_id"] == "555" and event["item_shared"]
    assert event["item_title"] == "耳机" and event["item_pic"] == "https://img.alicdn.com/p.jpg"
    assert "order_id" not in event


def test_nested_card_with_item_fields_and_no_summary():
    payload = {"cardData": json.dumps({"item": {"itemId": 777, "itemTitle": "台灯",
                                               "itemMainPic": "https://invalid.example/p.png"}})}
    event = from_history(card_history(payload, {"reminderUrl": "fleamarket://chat?itemId=0"}), "A1", "account")
    assert event["item_id"] == "777" and event["item_title"] == "台灯" and not event.get("item_pic")
    payload = {"card": {"title": "宝贝", "itemId": "555", "targetUrl": "fleamarket://item?id=777"}}
    assert not from_history(card_history(payload), "A1", "account")["item_id"]


@pytest.mark.parametrize("text,expected", [
    ("看看 https://www.goofish.com/item?id=555&spm=test 这个", "555"),
    ("https://www.goofish.com/item?id=555 https://www.goofish.com/item?id=666", ""),
    ("https://www.goofish.com.example.org/item?id=555", ""),
    ("https://www.goofish.com/order_detail?id=555555", ""),
    ("商品编号 555555", ""),
])
def test_only_unambiguous_item_links_in_buyer_text(text, expected):
    push = from_push(push_with({"reminderContent": text}), "A1", "account")
    history = from_history(card_history({"contentType": 1, "text": {"text": text}}), "A1", "account")
    for event in (push, history):
        assert event["item_id"] == expected and "order_id" not in event


def test_history_item_id_comes_from_extension():
    model = {"message": {"cid": "chat@goofish", "messageId": "m1", "createAt": str(int(time.time() * 1000)),
                         "extension": {"senderUserId": "buyer", "reminderUrl": "x://y?itemId=987"},
                         "content": {"contentType": 1, "text": {"text": "包邮吗"}}}}
    assert from_history(model, "A1", "account")["item_id"] == "987"


def activation(item_id="1086704869812", title=" 多店铺管理工具 ", inner="chat@goofish", outer="chat@goofish", pic=None):
    """会话激活事件：买家从商品页进入聊天时推送，商品只出现在 sessionInfo.extensions。"""
    info = {"sessionId": inner, "extensions": {"itemId": item_id, "itemTitle": title, "itemSellerId": "seller"}}
    if pic is not None:
        info["extensions"]["itemMainPic"] = pic
    if inner is None:
        info.pop("sessionId")
    return {"chatType": 1, "sessionId": outer, "operation": {"content": {}, "sessionInfo": info}}


def test_session_activation_carries_item_id_and_title():
    assert session_item(activation()) == {"cid": "chat", "item_id": "1086704869812", "title": "多店铺管理工具", "pic": ""}
    assert session_item(activation(item_id=987, title=None, inner=None)) == {
        "cid": "chat", "item_id": "987", "title": "", "pic": ""}
    assert session_item(activation(title="长" * 300))["title"] == "长" * 200


@pytest.mark.parametrize(("pic", "expected"), [
    ("https://img.alicdn.com/bao/uploaded/i4/a.jpg", "https://img.alicdn.com/bao/uploaded/i4/a.jpg"),
    (" //gw.alicdn.com/bao/a.jpg ", "https://gw.alicdn.com/bao/a.jpg"),
    ("http://img.alicdn.com/a.png", "https://img.alicdn.com/a.png"),
    ("https://evil.com/a.jpg", ""), ("https://alicdn.com.evil.com/a.jpg", ""), ("https://img.alicdn.com", ""),
    ("https://u:p@img.alicdn.com/a.jpg", ""), ("https://img.alicdn.com:8443/a.jpg", ""),
    ("https://img.alicdn.com:x/a.jpg", ""), ("javascript:alert(1)", ""), ("https://img.alicdn.com/" + "a" * 2048, ""),
    (123, ""), ("", ""),
])
def test_session_activation_main_pic_only_accepts_alicdn_https(pic, expected):
    """主图只放行阿里图片 CDN；不合法的主图留空，不影响商品 ID 与标题。"""
    item = session_item(activation(pic=pic))
    assert item["pic"] == expected and item["item_id"] == "1086704869812"


@pytest.mark.parametrize("raw", [
    activation(item_id=""), activation(item_id="12a"), activation(item_id="1" * 21), activation(item_id=True),
    activation(inner="other@goofish"), activation(outer=""), activation(outer=123),
    {"sessionId": "chat", "operation": {"sessionInfo": {"extensions": "x"}}},
    {"sessionId": "chat", "operation": {}}, {"operation": "x"}, [], None,
])
def test_session_activation_without_trusted_item_is_ignored(raw):
    assert session_item(raw) is None


NO_BARGAIN = ('不想宝贝被砍价? <a size=13 href="fleamarket://message_no_bargain?flutter=true&itemId=1" '
              'isNeedBorder=true>设置不砍价回复</a>')
FOREST = ("卖出获150g蚂蚁森林能量，1分钱兑好礼  <a size=13 data-intent='{\"intentType\":3,\"page\":"
          "{\"jumpUrl\":\"https://ssr.m.goofish.com/x?a=1&b=2\"}}'>去兑换</a>")


@pytest.mark.parametrize("raw,clean", [
    (NO_BARGAIN, "不想宝贝被砍价? 设置不砍价回复"),
    (FOREST, "卖出获150g蚂蚁森林能量，1分钱兑好礼 去兑换"),
    ("<b>加粗</b>\n第二行", "加粗\n第二行"),
    ("价格<300 也行 <3", "价格<300 也行 <3"),
    ("", ""), (None, None),
])
def test_card_markup_is_reduced_to_visible_text(raw, clean):
    """2026-11-21 正式库：部分卡片正文带原始 <a> 标签，界面原样显示了链接代码。"""
    assert strip_markup(raw) == clean


def test_history_card_text_has_no_markup():
    payload = base64.b64encode(json.dumps({"contentType": 6, "title": NO_BARGAIN}).encode()).decode()
    model = {"message": {"cid": "chat@goofish", "messageId": "m1", "createAt": str(int(time.time() * 1000)),
                         "extension": {"senderUserId": "buyer"}, "content": {"custom": {"data": payload}}}}
    row = from_history(model, "A1", "account")
    assert (row["message_type"], row["text"]) == ("card", "不想宝贝被砍价? 设置不砍价回复")


ORDER = "1234567890123456789"


def paid_card(button_url=f"fleamarket://order_detail?id={ORDER}&role=seller", main_url=None):
    """付款卡片按 zhinianboke 解析路径构造（dxCard 按钮 targetUrl）；文字来自 2026-11-22 测试订单界面。"""
    ex = {"title": "我已付款，等待你发货", "content": "请包装好商品，并按我在闲鱼上提供的地址发货",
          "button": {"text": "去发货", "targetUrl": button_url}}
    main = {"exContent": ex}
    if main_url is not None:
        main["targetUrl"] = main_url
    return {"contentType": 26, "dxCard": {"item": {"main": main}}}


@pytest.mark.parametrize("payload,extension", [
    (paid_card(), None),
    (paid_card(button_url=f"https://h5.m.goofish.com/trade?orderId={ORDER}"), None),
    (paid_card(button_url="fleamarket://x"), {"reminderUrl": f"fleamarket://order_detail?id={ORDER}"}),
    (paid_card(main_url=json.dumps({"url": f"fleamarket://order?bizOrderId={ORDER}"})), None),
])
def test_paid_card_carries_order_id(payload, extension):
    row = from_history(card_history(payload, extension), "A1", "account")
    assert row["message_type"] == "card" and row["order_id"] == ORDER
    assert ORDER not in row["text"]


@pytest.mark.parametrize("payload", [
    paid_card(button_url="fleamarket://order_detail?id=12ab"),
    paid_card(button_url="fleamarket://chat?id=" + ORDER),
    paid_card(main_url="fleamarket://order_detail?id=1234567890"),
    paid_card(button_url=None),
])
def test_untrusted_or_conflicting_order_id_is_ignored(payload):
    """非数字、非订单链接的 id、同一卡片两个不同订单号均不识别。"""
    assert "order_id" not in from_history(card_history(payload), "A1", "account")


def test_typed_text_with_order_link_is_not_an_order():
    model = {"message": {"cid": "chat@goofish", "messageId": "m1", "createAt": str(int(time.time() * 1000)),
                         "extension": {"senderUserId": "buyer", "reminderUrl": f"x://order_detail?id={ORDER}"},
                         "content": {"contentType": 1, "text": {"text": f"x://order_detail?orderId={ORDER}"}}}}
    assert "order_id" not in from_history(model, "A1", "account")


def test_session_activation_carries_order_id():
    raw = activation()
    raw["operation"]["sessionInfo"]["extensions"]["orderId"] = ORDER
    assert session_order(raw) == {"cid": "chat", "order_id": ORDER, "item_id": "1086704869812", "source": "session"}
    raw["operation"]["sessionInfo"]["extensions"]["itemId"] = "坏"
    assert session_order(raw)["item_id"] == ""


@pytest.mark.parametrize("order_id", [None, "", "12a", "123", "1" * 26, True, 3.5])
def test_session_activation_without_trusted_order_is_ignored(order_id):
    raw = activation()
    raw["operation"]["sessionInfo"]["extensions"]["orderId"] = order_id
    assert session_order(raw) is None
    assert session_order(activation(inner="other@goofish")) is None


@pytest.mark.parametrize(("text", "stage"), [
    # 2026-11-23 正式库实见的订单卡片与方括号摘要。
    ("我已拍下，待付款\n请双方沟通及时确认价格\n修改价格", "待付款"),
    ("[我已拍下，待付款]", "待付款"),
    ("我已付款，等待你发货\n请包装好商品，并按我在闲鱼上提供的地址发货\n去发货", "待发货"),
    ("[我已付款，等待你发货]", "待发货"),
    ("我已小刀，待刀成\n买家已付款", "待刀成"),
    ("[我已小刀，待刀成]", "待刀成"),
    ("我已成功小刀，待发货\n请包装好商品，并按我在闲鱼上提供的地址发货\n去发货", "待发货"),
    ("[我已成功小刀，待发货]", "待发货"),
    ("未付款，买家关闭了订单", "已关闭"),
    ("未付款，买家关闭订单\n交易履约 · 订单", "已关闭"),
    ("小刀成功，等待买家确认信息", "待确认"),
    ("小刀成功，等待你发货", "待发货"),
    ("已刀成\n去发货", "待发货"),
    ("退款成功，钱款已原路退返", "已关闭"),
    ("你已发货", "已发货"),
    ("[卖家已发货]", "已发货"),
    ("买家已确认收货，交易成功\n交易履约 · 订单\n2026-10-19 12:47:23\n去查看", "交易成功"),
    ("你已确认收货，交易成功", "交易成功"),
    ("超时未付款，系统关闭了订单", "已关闭"),
    ("[你关闭了订单，钱款已原路退返]", "已关闭"),
    ("[我发起了退款申请]", "退款中"),
    # 提醒类和非首行出现的状态文字不算。
    ("[记得及时发货]", ""),
    ("快给ta一个评价吧～\n说说这次的交易体验", ""),
    ("备注\n你已发货", ""),
    ("", ""),
    (None, ""),
])
def test_order_stage_reads_first_line_of_order_cards(text, stage):
    assert order_stage(text) == stage


@pytest.mark.parametrize(("text", "role"), [
    # 2026-12-19 两个自有账号互拍：卖家号收到买家发的卡片，买家号收到卖家改价和“卖家已发货”。
    ("[我已拍下，待付款]", "seller"),
    ("我已付款，等待你发货\n请包装好商品，并按我在闲鱼上提供的地址发货\n去发货", "seller"),
    ("我已小刀，待刀成", "seller"),
    ("我已成功小刀，待发货", "seller"),
    ("[你已发货]", "seller"),
    ("[我发起了退款申请]", "seller"),
    ("未付款，买家关闭订单\n交易履约 · 订单", "seller"),
    ("[未付款，买家关闭了订单]", "seller"),
    ("我已修改价格，等待你付款\n请确认价格与协商一致，并在24小时内付款\n去付款", "buyer"),
    ("卖家已发货", "buyer"),
    ("你已确认收货，交易成功", "buyer"),
    ("[你关闭了订单，钱款已原路退返]", ""),
    ("备注\n你已发货", ""),
    ("", ""),
    (None, ""),
])
def test_order_role_reads_perspective_of_order_cards(text, role):
    assert order_role(text) == role


def test_order_and_item_id_accept_only_ascii_digits():
    """订单号 6～25 位、商品 ID 1～20 位，只接受 ASCII 数字；全角或其他 Unicode 数字不能进入发货接口。"""
    from goofish_bridge.messages import is_item_id, is_order_id

    assert is_order_id("1234567") and not is_order_id("12345") and not is_order_id("1" * 26)
    assert not is_order_id("１２３４５６７") and not is_order_id(1234567) and not is_order_id(None)
    assert is_item_id("1") and is_item_id("9" * 20) and not is_item_id("") and not is_item_id("9" * 21)
    assert not is_item_id("１２") and not is_item_id("12a")


def test_profile_avatar_reads_page_head_and_accepts_only_alicdn():
    """个人主页头部接口的买家头像（2026-11-24 A3 实测路径）：http 补成 https，非 alicdn 或结构不符返回空串。"""
    def head(url):
        return {"data": {"module": {"base": {"avatar": {"avatar": url}}}}}

    assert profile_avatar(head("http://img.alicdn.com/bao/uploaded/a.jpg")) == "https://img.alicdn.com/bao/uploaded/a.jpg"
    assert profile_avatar(head("https://evil.example.com/a.jpg")) == ""
    for raw in ({}, {"data": None}, {"data": {"module": {"base": {}}}}, head(None), None):
        assert profile_avatar(raw) == ""


def test_profile_nickname_reads_display_name():
    """个人主页头部接口的闲鱼昵称（2026-11-25 A3 实测路径）：去首尾空白，非字符串、超长或结构不符返回空串。"""
    def head(name):
        return {"data": {"module": {"base": {"displayName": name}}}}

    assert profile_nickname(head(" 影刀RPA专家 ")) == "影刀RPA专家"
    assert profile_nickname(head("名" * 50)) == "名" * 50
    for raw in (head("名" * 51), head(None), head(123), {}, {"data": None}, None):
        assert profile_nickname(raw) == ""
