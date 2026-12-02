"""闲鱼协议层异常体系。mtop 根据回包 ret 自动抛对应异常，桥接账号进程按类型决定重连、续登或暂停。"""
from __future__ import annotations


class GoofishError(Exception):
    def __init__(self, message: str, *, raw: dict | None = None):
        super().__init__(message)
        self.raw = raw


class AuthRequiredError(GoofishError):
    """登录态失效，需要按原比特窗口续登。"""


class SignError(GoofishError):
    """签名错误。"""


class RateLimitedError(GoofishError):
    """超出本地写操作限流。"""


class RiskControlError(GoofishError):
    """触发风控：RGV587 / punish / FAIL_SYS_USER_VALIDATE 等。"""


class NotFoundError(GoofishError):
    """接口返回目标不存在。"""
