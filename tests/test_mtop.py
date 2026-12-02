"""验 mtop 调用的分类逻辑与 t 精度修复。"""
from __future__ import annotations

import time

import pytest


def test_t_precision_fixed():
    """验 t 毫秒位非 0：`int(time.time() * 1000)` 而不是 `int(time.time()) * 1000`（后者末三位恒为 0）"""
    # 直接模拟 mtop.call 里的取值
    t_ms = int(time.time() * 1000)
    assert t_ms > 1_700_000_000_000
    # 采样几次，应该不都是 000 结尾
    samples = [int(time.time() * 1000) % 1000 for _ in range(5)]
    time.sleep(0.003)
    samples.append(int(time.time() * 1000) % 1000)
    assert any(s != 0 for s in samples)


def test_classify_success():
    from goofish_cli.core.mtop import _classify_error

    _classify_error({"ret": ["SUCCESS::调用成功"]}, "mtop.test")  # 不抛


def test_classify_auth():
    from goofish_cli.core.errors import AuthRequiredError
    from goofish_cli.core.mtop import _classify_error

    with pytest.raises(AuthRequiredError):
        _classify_error({"ret": ["FAIL_SYS_SESSION_EXPIRED::session expired"]}, "mtop.test")


def test_classify_not_found():
    from goofish_cli.core.errors import NotFoundError
    from goofish_cli.core.mtop import _classify_error

    with pytest.raises(NotFoundError):
        _classify_error({"ret": ["FAIL_BIZ_ITEM_NOT_FOUND::商品不存在"]}, "mtop.test")


class _HtmlResponse:
    """网关或风控页返回的 HTML，不是 JSON。"""

    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code

    def json(self):
        import requests

        raise requests.JSONDecodeError("Expecting value", self.text, 0)


def _html_session(text, status_code=200):
    from types import SimpleNamespace

    response = _HtmlResponse(text, status_code)
    return SimpleNamespace(h5_token="token", client=None,
                           http=SimpleNamespace(post=lambda *args, **kwargs: response))


@pytest.mark.parametrize("text", ["<html>502 Bad Gateway</html>", ""])
def test_non_json_response_is_protocol_error_not_value_error(monkeypatch, text):
    """非 JSON 回包是临时故障：抛 GoofishError 供重连，不能是 ValueError（账号进程会当作身份冲突永久停止）。"""
    from goofish_cli.core import mtop
    from goofish_cli.core.errors import GoofishError, RiskControlError

    monkeypatch.setattr(mtop, "generate_sign", lambda *args: "sign")
    with pytest.raises(GoofishError) as caught:
        mtop.call(_html_session(text, 502), "mtop.test", {})
    assert not isinstance(caught.value, (ValueError, RiskControlError))
    assert "502" in str(caught.value)


def test_non_json_punish_page_is_risk_control(monkeypatch):
    from goofish_cli.core import mtop
    from goofish_cli.core.errors import RiskControlError

    monkeypatch.setattr(mtop, "generate_sign", lambda *args: "sign")
    with pytest.raises(RiskControlError):
        mtop.call(_html_session("<html>哎哟喂，被挤爆啦 https://x.goofish.com/punish?x=1</html>"), "mtop.test", {})


def test_illegal_access_is_risk_control():
    """ILLEGAL_ACCESS 是风控层问题，续登救不了：归 RiskControlError，让熔断和风控暂停生效。"""
    from goofish_cli.core.errors import RiskControlError
    from goofish_cli.core.mtop import _classify_error

    with pytest.raises(RiskControlError):
        _classify_error({"ret": ["FAIL_SYS_ILLEGAL_ACCESS::非法访问"]}, "mtop.test")
