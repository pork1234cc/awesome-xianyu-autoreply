"""统一 mtop 调用模板。抽出 headers/params/sign 流程。

要点：
- `t` 取真实毫秒：`int(time.time() * 1000)`，而不是 `int(time.time()) * 1000`（后者末三位恒为 0）
- 自动识别风控关键字抛 RiskControlError
- 自动识别令牌过期抛 AuthRequiredError
"""
from __future__ import annotations

import json
import time
from typing import Any

from goofish_cli.core.client_profile import ClientProfile
from goofish_cli.core.errors import (
    AuthRequiredError,
    GoofishError,
    NotFoundError,
    RiskControlError,
    SignError,
)
from goofish_cli.core.session import Session
from goofish_cli.core.sign import generate_sign

APP_KEY = "34839810"
MTOP_HOST = "https://h5api.m.goofish.com"

# 风控：续登救不了，抛 RiskControlError 触发熔断并暂停账号。
_RISK_KEYWORDS = (
    "RGV587_ERROR",
    "FAIL_SYS_USER_VALIDATE",
    "FAIL_SYS_ILLEGAL_ACCESS",
    "哎哟喂",
    "/punish",
)
# 登录态失效：抛 AuthRequiredError，由账号进程按原比特窗口续登。
_AUTH_KEYWORDS = (
    "FAIL_SYS_SESSION_EXPIRED",
    "FAIL_SYS_TOKEN_EXOIRED",
    "FAIL_SYS_TOKEN_EMPTY",
    "令牌过期",
)


def default_headers(client: ClientProfile | None = None) -> dict[str, str]:
    client = client or ClientProfile()
    return {
        "accept": "application/json",
        "accept-language": "zh-CN,zh;q=0.9",
        "cache-control": "no-cache",
        "content-type": "application/x-www-form-urlencoded",
        "origin": "https://www.goofish.com",
        "pragma": "no-cache",
        "priority": "u=1, i",
        "referer": "https://www.goofish.com/",
        **client.hints,
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
        "user-agent": client.user_agent,
    }


def call(
    session: Session,
    api: str,
    data: dict[str, Any] | list[Any] | str,
    *,
    version: str = "1.0",
    spm_cnt: str = "a21ybx.home.0.0",
    extra_params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """调用 mtop 接口。返回原始 JSON。失败抛 GoofishError 子类。

    登录失效直接抛 AuthRequiredError，由桥接账号进程按原比特窗口续登后重试，这里不自动刷新。
    """
    url = f"{MTOP_HOST}/h5/{api}/{version}/"
    t_ms = str(int(time.time() * 1000))
    data_val = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))

    token = session.h5_token
    if not token:
        raise AuthRequiredError("_m_h5_tk 缺失，请重新登录并导出 cookie")
    sign = generate_sign(t_ms, token, data_val)

    params = {
        "jsv": "2.7.2",
        "appKey": APP_KEY,
        "t": t_ms,
        "sign": sign,
        "v": version,
        "type": "originaljson",
        "accountSite": "xianyu",
        "dataType": "json",
        "timeout": "20000",
        "api": api,
        "sessionOption": "AutoLoginOnly",
        "spm_cnt": spm_cnt,
    }
    if extra_params:
        params.update(extra_params)

    resp = session.http.post(
        url,
        params=params,
        headers=headers or default_headers(session.client),
        data={"data": data_val},
        timeout=30,
    )
    raw = _parse_json(resp, api)
    _classify_error(raw, api)
    return raw


def _parse_json(resp, api: str) -> dict[str, Any]:
    """解析回包。网关错误页或风控页不是 JSON：风控页抛 RiskControlError，其他抛 GoofishError 供上层重试。

    不能让 JSONDecodeError（ValueError 子类）透出，桥接账号进程会把 ValueError 当作身份冲突永久停止。"""
    try:
        raw = resp.json()
    except ValueError:
        raw = None
    if isinstance(raw, dict):
        return raw
    status = getattr(resp, "status_code", "?")
    body = str(getattr(resp, "text", "") or "")[:2000]
    if any(kw in body for kw in _RISK_KEYWORDS):
        raise RiskControlError(f"[{api}] 触发风控：返回验证页面（HTTP {status}）")
    raise GoofishError(f"[{api}] 返回内容不是 JSON 对象（HTTP {status}）")


def _classify_error(raw: dict[str, Any], api: str) -> None:
    """根据 ret 字段分类抛异常。成功则不抛。"""
    ret = raw.get("ret") or []
    ret_str = " | ".join(ret) if isinstance(ret, list) else str(ret)
    if not ret_str or "SUCCESS" in ret_str:
        return

    for kw in _RISK_KEYWORDS:
        if kw in ret_str:
            raise RiskControlError(
                f"[{api}] 触发风控：{ret_str}",
                raw=raw,
            )
    for kw in _AUTH_KEYWORDS:
        if kw in ret_str:
            raise AuthRequiredError(f"[{api}] 登录态失效：{ret_str}", raw=raw)
    if "ILLEGAL_REQUEST" in ret_str or "sign" in ret_str.lower():
        raise SignError(f"[{api}] 签名错误：{ret_str}", raw=raw)
    if "NOT_FOUND" in ret_str or "不存在" in ret_str:
        raise NotFoundError(f"[{api}] 未找到：{ret_str}", raw=raw)
    raise GoofishError(f"[{api}] 调用失败：{ret_str}", raw=raw)
