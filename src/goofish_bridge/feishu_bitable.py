"""复制自 jxskill/feishu 的 feishu_api.py，按本项目裁剪为单次任务独享的多维表格客户端。"""

from __future__ import annotations

import time

import requests

from goofish_bridge.network import NetworkProfile

BASE_URL = "https://open.feishu.cn/open-apis"
TOKEN_CODES = {99991661, 99991663, 99991664, 99991668}
BUSY_CODES = {99991400, 1254290, 1254291, 1254607, 1255040, 1770036}


class BitableError(ValueError):
    """只包含可展示的信息，不转发服务端原文、请求地址和应用凭证。"""


def _message(code):
    if code == 99991672:
        return "飞书应用权限不足，请在飞书开放平台为当前应用开通多维表格读写权限（bitable:app），发布版本后重试"
    if code in {91403, 1254302}:
        return "飞书权限不足，请检查应用的多维表格权限和表格访问权限"
    if code in {10003, 10014, *TOKEN_CODES}:
        return "飞书应用凭证无效，请核对当前应用"
    if code in {91402, 1254040, 1254041, 1254045}:
        return "找不到原表格或字段，请核对飞书表格后再检查补齐"
    return "飞书未完成操作，请检查应用权限和表格配置后重试"


class Bitable:
    def __init__(self, app_id, secret):
        self._credentials = {"app_id": app_id, "app_secret": secret}
        self._token = ""

    def request(self, method, path, *, params=None, json=None):
        auth = path == "/auth/v3/tenant_access_token/internal"
        refreshed = False
        for attempt in range(4):
            headers = {}
            if not auth:
                if not self._token:
                    response = self.request("POST", "/auth/v3/tenant_access_token/internal", json=self._credentials)
                    self._token = response.get("tenant_access_token")
                    if not isinstance(self._token, str) or not self._token:
                        raise BitableError("飞书没有返回访问凭证")
                headers["Authorization"] = f"Bearer {self._token}"
            try:
                with NetworkProfile().http() as http:
                    response = http.request(method, BASE_URL + path, params=params, json=json,
                                            headers=headers, timeout=30, allow_redirects=False)
                    body = response.json()
            except (requests.RequestException, ValueError):
                raise BitableError("飞书连接中断或返回异常，请核对操作结果后再试") from None
            if not isinstance(body, dict) or type(body.get("code")) is not int:
                raise BitableError("飞书响应不完整，请核对操作结果后再试")
            code = body["code"]
            if code == 0:
                data = body if auth else body.get("data")
                if not isinstance(data, dict):
                    raise BitableError("飞书未返回操作结果，请核对后再试")
                return data
            if code in TOKEN_CODES and not auth and not refreshed:
                self._token, refreshed = "", True
                continue
            # 只对飞书明确拒绝的限流和写冲突退避，网络超时可能已经写入。
            if code not in BUSY_CODES:
                raise BitableError(_message(code))
            if attempt < 3:
                time.sleep(2 ** attempt)
        raise BitableError("飞书正忙，请稍后重试")

    def pages(self, path, *, body=None):
        seen = set()
        params = {"page_size": 100 if body is None else 500}
        while True:
            data = self.request("GET" if body is None else "POST", path, params=dict(params), json=body)
            items = data.get("items", [] if data.get("total") == 0 else None)
            if "items" in data and items is None:
                items = []
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise BitableError("飞书返回的列表格式有误，请稍后重试")
            yield from items
            if not data.get("has_more"):
                return
            token = data.get("page_token")
            if not isinstance(token, str) or not token or token in seen:
                raise BitableError("飞书分页中断，请重新读取")
            seen.add(token)
            params["page_token"] = token

    def create_bitable(self, name):
        app = self.request("POST", "/bitable/v1/apps", json={"name": name}).get("app")
        if not isinstance(app, dict) or not app.get("app_token"):
            raise BitableError("飞书没有返回新建表格的信息，请先核对创建结果")
        return app

    def add_editor(self, token, open_id):
        self.request("POST", f"/drive/v1/permissions/{token}/members",
                     params={"type": "bitable", "need_notification": "false"},
                     json={"member_type": "openid", "member_id": open_id, "perm": "edit"})

    def tables(self, token):
        return self.pages(f"/bitable/v1/apps/{token}/tables")

    def create_table(self, token, name, fields):
        result = self.request("POST", f"/bitable/v1/apps/{token}/tables",
                              json={"table": {"name": name, "fields": fields}})
        return result.get("table_id")

    def fields(self, token, table_id):
        return self.pages(f"/bitable/v1/apps/{token}/tables/{table_id}/fields")

    def create_field(self, token, table_id, field):
        self.request("POST", f"/bitable/v1/apps/{token}/tables/{table_id}/fields", json=field)

    def records(self, token, table_id, names):
        return self.pages(f"/bitable/v1/apps/{token}/tables/{table_id}/records/search",
                          body={"field_names": names, "automatic_fields": False})


def field_text(value):
    """兼容飞书纯文本、富文本分段和选择项。"""
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "")
    if isinstance(value, list):
        return "".join(field_text(item) for item in value)
    return str(value)
