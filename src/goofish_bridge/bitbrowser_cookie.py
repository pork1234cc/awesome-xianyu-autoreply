"""从比特浏览器指定分组读取闲鱼账号 Cookie。"""

from __future__ import annotations

import json
import re
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests

from goofish_bridge.lifecycle import process_command_line
from goofish_bridge.network import NetworkProfile
from goofish_cli.core.client_profile import ClientProfile


class BitBrowserError(RuntimeError):
    """比特浏览器本地 API 返回失败或数据不符合预期。"""


class StaleCookieError(BitBrowserError):
    """已运行窗口的 Cookie 缺字段或令牌过期，常见于窗口停在闲鱼登录弹窗。"""


class ProfileNotFoundError(BitBrowserError):
    """按 ID 查询的比特窗口不存在，通常是窗口已删除。"""


def plain_failure(exc: BitBrowserError, fallback: str = "连接不上，请确认比特浏览器已登录、地址填写正确") -> str:
    """给使用者看的失败原因（设置页测试连接、监控窗口列表）：按底层异常类型说清怎么处理，
    不带接口路径和状态码；没有网络层原因（比特返回失败、数据异常）时用 fallback。日志仍用 str(exc)。"""
    cause = exc.__cause__
    # ConnectTimeout 同时是 ConnectionError 的子类，需先判断超时。
    if isinstance(cause, requests.Timeout):
        return "比特浏览器没有响应，请稍后再试"
    if isinstance(cause, requests.ConnectionError):
        return "连接不上，请确认比特浏览器已打开、地址填写正确"
    if isinstance(cause, requests.HTTPError) and getattr(cause.response, "status_code", None) == 429:
        return "比特浏览器正忙，请稍后再试"
    return fallback


@dataclass(frozen=True)
class BitBrowserProfile:
    profile_id: str
    name: str
    group_name: str
    seq: int | None = None


READONLY_PATHS = {"/group/list", "/browser/list", "/browser/detail",
                  "/browser/cookies/get", "/browser/pids"}
# 超时重试前的等待秒数；比特列表与详情接口偶尔十几秒才返回，立即重发只会叠加请求。
TIMEOUT_RETRY_DELAY = 5


class BitBrowserClient:
    """比特浏览器 Local API 客户端，只实现本项目需要的只读接口。"""

    def __init__(self, base_url: str, timeout: float = 10, timeout_retries: int = 0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # 只读接口超时后的重试次数；账号进程启动与续登时开启，界面列表另有自己的重试。
        self.timeout_retries = timeout_retries

    def _post(self, path: str, body: dict[str, Any]) -> Any:
        readonly = path in READONLY_PATHS
        attempts = self.timeout_retries + 1 if readonly else 1
        try:
            for attempt in range(attempts):
                try:
                    response = self._send(path, body, readonly)
                except requests.Timeout:
                    if attempt + 1 >= attempts:
                        raise
                    time.sleep(TIMEOUT_RETRY_DELAY)
                    continue
                response.raise_for_status()
                result = response.json()
                # 比特客户端内部等待超时返回 success 为假，与 HTTP 超时同属一时忙，只读接口同样重试。
                if attempt + 1 < attempts and self._busy(result):
                    time.sleep(TIMEOUT_RETRY_DELAY)
                    continue
                break
        except (requests.RequestException, ValueError) as exc:
            raise BitBrowserError(self._failure_reason(path, exc)) from exc
        if not isinstance(result, dict):
            raise BitBrowserError(f"比特浏览器 API 返回格式异常：{path}")
        if result.get("success") is not True:
            raise BitBrowserError(f"比特浏览器 API 返回失败：{path}：{result.get('msg', '')}")
        return result.get("data")

    @staticmethod
    def _busy(result: Any) -> bool:
        """比特返回“timeout of 30000ms exceeded”等内部等待超时。"""
        return (isinstance(result, dict) and result.get("success") is not True
                and bool(re.search(r"timeout of \d+ms exceeded", str(result.get("msg", "")))))

    def _send(self, path: str, body: dict[str, Any], readonly: bool) -> requests.Response:
        # 本地服务不走系统或环境变量代理；每次独立会话，同步时多线程共用客户端也互不干扰。
        with requests.Session() as http:
            http.trust_env = False
            # 多账号并发启动可能触发本地 API 的 429，只对读取接口做有界退避。
            for attempt in range(5):
                response = http.post(self.base_url + path, json=body, timeout=self.timeout)
                if response.status_code != 429 or not readonly or attempt == 4:
                    return response
                delay = 2 ** attempt
                retry_after = response.headers.get("Retry-After", "")
                if retry_after:
                    try:
                        delay = max(delay, float(retry_after))
                    except ValueError:
                        # 非秒数的等待提示不猜测，保留错误交由操作者处理。
                        return response
                    if not 0 <= delay <= 30:
                        return response
                response.close()
                time.sleep(delay)
        return response

    def _failure_reason(self, path: str, exc: Exception) -> str:
        """按失败类型给出原因：超时与限流多为比特一时忙，稍后重试即可；连接失败才需检查客户端和地址。"""
        # ConnectTimeout 同时是 ConnectionError 的子类，需先判断超时。
        if isinstance(exc, requests.Timeout):
            return f"比特浏览器 API 响应超时（{self.timeout:g} 秒）：{path}，比特客户端可能正忙，稍后刷新重试"
        if isinstance(exc, requests.ConnectionError):
            return f"比特浏览器 API 连接失败：{path}，请确认比特客户端已启动并登录，并检查 Local API 地址"
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            if exc.response.status_code == 429:
                return f"比特浏览器 API 请求过于频繁（429）：{path}，稍后刷新重试"
            return f"比特浏览器 API 返回 HTTP {exc.response.status_code}：{path}"
        if isinstance(exc, ValueError):
            return f"比特浏览器 API 返回内容格式异常：{path}，请确认 Local API 地址指向比特客户端"
        return f"比特浏览器 API 不可用：{path}（{type(exc).__name__}）"

    def ping(self) -> None:
        """只读探测 Local API 是否可用，供界面设置页“测试连接”；不可用时抛 BitBrowserError。"""
        self._post("/group/list", {"page": 0, "pageSize": 1})

    def _list_all(self, path: str, **filters) -> list[dict]:
        result, seen = [], set()
        for page in range(1000):
            data = self._post(path, {"page": page, "pageSize": 100, **filters}) or {}
            items = data.get("list") if isinstance(data, dict) else None
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise BitBrowserError("比特列表格式无效")
            for item in items:
                identity = item.get("id")
                if not isinstance(identity, str) or not identity or identity in seen:
                    raise BitBrowserError("比特列表 ID 缺失或分页重复，请重试")
                seen.add(identity)
                result.append(item)
            if len(items) < 100:
                return result
        raise BitBrowserError("比特列表超过分页上限")

    def profiles(self, group_name: str) -> list[BitBrowserProfile]:
        groups = [item for item in self._list_all("/group/list")
                  if item.get("groupName") == group_name]
        if len(groups) != 1:
            raise BitBrowserError(f"比特浏览器分组不存在或重名：{group_name}")
        profiles = self._list_all("/browser/list", groupId=groups[0]["id"])
        result = []
        for item in profiles:
            profile_id = item.get("id")
            if profile_id and (not item.get("platform") or "goofish.com" in item["platform"]):
                result.append(BitBrowserProfile(profile_id, item.get("name", ""), group_name))
        return result

    def all_profiles(self) -> list[BitBrowserProfile]:
        """列出全部分组的窗口供本人勾选监控；只调用列表接口，不读取凭据、不打开窗口。"""
        groups = {item["id"]: item.get("groupName", "") for item in self._list_all("/group/list")}
        return [BitBrowserProfile(item["id"], item.get("name", ""), groups.get(item.get("groupId"), ""),
                                  item.get("seq") if isinstance(item.get("seq"), int) else None)
                for item in self._list_all("/browser/list")]

    @staticmethod
    def _leftover_headless(pid: Any) -> bool:
        """窗口进程带 --headless 启动参数即本程序临时无头打开的窗口（open_headless），本人打开的窗口不带；
        读不到启动参数时按本人窗口处理，不关闭。"""
        return isinstance(pid, int) and "--headless" in process_command_line(pid)

    def open_headless(self, profile_id: str) -> Any:
        """以无头模式打开窗口，使实时 Cookie 接口可用。"""
        return self._post("/browser/open", {"id": profile_id, "args": ["--headless"],
                                      "queue": True, "ignoreDefaultUrls": True})

    def close(self, profile_id: str) -> None:
        """关闭本模块临时打开的窗口。"""
        self._post("/browser/close", {"id": profile_id})
        for _ in range(10):
            pids = self._post("/browser/pids", {"ids": [profile_id]}) or {}
            if isinstance(pids, dict) and not pids.get(profile_id):
                return
            time.sleep(0.5)
        raise BitBrowserError("临时无头窗口未确认关闭，请检查比特浏览器")

    @staticmethod
    def _fresh(records: list[dict[str, Any]]) -> bool:
        """检查关键字段和 H5 令牌毫秒到期时间，预留一分钟启动余量。"""
        flat = {item.get("name"): item.get("value") for item in records}
        if not all(flat.get(name) for name in ("unb", "cookie2", "_m_h5_tk")):
            return False
        try:
            expires = int(flat["_m_h5_tk"].rsplit("_", 1)[1]) / 1000
        except (ValueError, IndexError, AttributeError, TypeError):
            return False
        return expires > time.time() + 60

    def cookies(self, profile_id: str, expected_uid: str = "") -> list[dict[str, Any]]:
        """读取窗口凭据；失效时用“快速进入”续登。expected_uid 为空表示尚未绑定（同步发现新窗口）。"""
        return self.read_cookies(profile_id, expected_uid)[0]

    def read_cookies(self, profile_id: str, expected_uid: str = "") -> tuple[list[dict[str, Any]], bool]:
        """同 cookies，另返回本次是否打开窗口续登；续登后窗口 UA 可能变化，此前读到的详情不能再复用。"""
        # 已打开窗口优先读取实时凭据，避免同步快照覆盖浏览器中的新令牌。
        live_error = None
        try:
            data = self._post("/browser/cookies/get", {"browserId": profile_id})
            records = self._first_party_cookies(self._parse_cookies(data or []))
        except BitBrowserError as exc:
            # 单个实时接口失败不等于原窗口退出登录，继续核对运行窗口。
            live_error, records = exc, []
        if self._fresh(records) and not self._conflicting_cookies(records):
            return records, False
        reported_pids = self._post("/browser/pids", {"ids": [profile_id]})
        if live_error is not None and not isinstance(reported_pids, dict):
            raise BitBrowserError("实时接口未连接且无法确认原窗口状态，暂不打开窗口") from live_error
        pids = reported_pids or {}
        if not isinstance(pids, dict):
            raise BitBrowserError("比特浏览器窗口状态返回格式不正确")
        if pids.get(profile_id):
            # 本程序此前无头打开却未能关闭的窗口（账号进程被终止或比特排队打开）按临时窗口处理，读完即关闭；
            # 本人打开的窗口只读不关。
            leftover = self._leftover_headless(pids[profile_id])
            try:
                # 空值、过期、缺字段或冲突均整组读取，不拼接不同来源的签名字段。
                try:
                    records = self._parse_cookies(self._first_party_cookies(
                        self._read_running_context_cookies(profile_id)))
                except StaleCookieError:
                    # 原窗口常停在“请先登录”弹窗：在原窗口新开临时页点“快速进入”，不关闭用户窗口。
                    opened = self._post("/browser/open", {"id": profile_id, "queue": True,
                                                          "ignoreDefaultUrls": True})
                    return self._quick_enter(opened, expected_uid, close_browser=leftover), True
                if self._conflicting_cookies(records):
                    raise BitBrowserError("实时浏览器 Cookie 仍存在同名冲突，拒绝猜测凭据")
                if not self._fresh(records):
                    raise BitBrowserError("原窗口尚未取得有效 Cookie，不能据此判断浏览器已退出登录")
                return records, False
            finally:
                if leftover:
                    self.close(profile_id)
        if live_error is None:
            detail = self._post("/browser/detail", {"id": profile_id}) or {}
            data = detail.get("cookie", "") if isinstance(detail, dict) else ""
            snapshot = self._first_party_cookies(self._parse_cookies(data or []))
            if self._fresh(snapshot) and not self._conflicting_cookies(snapshot):
                return snapshot, False
        # 实时接口未连接、但原窗口已确认关闭时，临时无头打开原窗口续登并读取新凭据。
        try:
            opened = self.open_headless(profile_id)
            return self._quick_enter(opened, expected_uid, close_browser=True), True
        finally:
            # 打开请求即使超时也可能已创建窗口，因此也必须进入清理。
            self.close(profile_id)

    def refresh_cookies(self, profile_id: str, expected_uid: str) -> list[dict[str, Any]]:
        """认证失败时强制续登原窗口，不以快照令牌新鲜代替服务端认证。"""
        pids = self._post("/browser/pids", {"ids": [profile_id]}) or {}
        if not isinstance(pids, dict):
            raise BitBrowserError("比特浏览器窗口状态返回格式不正确")
        running = bool(pids.get(profile_id))
        # 残留的无头窗口直接接管读取，结束后与本次临时窗口一样关闭。
        temporary = not running or self._leftover_headless(pids[profile_id])
        try:
            opened = (self._post("/browser/open", {"id": profile_id, "queue": True,
                                                   "ignoreDefaultUrls": True})
                      if running else self.open_headless(profile_id))
            return self._renew_context(opened, expected_uid, close_browser=temporary)
        finally:
            if temporary:
                # 打开超时也可能已经创建窗口；保留原窗口，清理本次临时窗口。
                self.close(profile_id)

    def _quick_enter(self, opened: Any, expected_uid: str, *, close_browser: bool) -> list[dict[str, Any]]:
        """启动和同步时的续登；需要本人处理时转为 BitBrowserError，同步只跳过该窗口而不中断。"""
        from goofish_cli.core.errors import AuthRequiredError

        try:
            return self._renew_context(opened, expected_uid, close_browser=close_browser)
        except AuthRequiredError as exc:
            raise BitBrowserError(f"{exc}（“快速进入”不可用或需要验证）") from exc

    def _renew_context(self, opened: Any, expected_uid: str, *,
                       close_browser: bool = False) -> list[dict[str, Any]]:
        """在原窗口上下文新开临时页访问 /bought，出现记忆登录时只点“快速进入”，前后核对 UID。

        expected_uid 为空时（同步发现尚未绑定的窗口）只要求续登后 UID 唯一。"""
        from playwright.sync_api import Error, sync_playwright

        from goofish_cli.core.errors import AuthRequiredError

        endpoint = opened.get("ws") or opened.get("http") if isinstance(opened, dict) else None
        if not endpoint:
            raise BitBrowserError("原绑定窗口未返回调试地址")
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(endpoint, timeout=15000)
                page = None
                try:
                    if len(browser.contexts) != 1:
                        raise BitBrowserError("绑定窗口浏览器上下文不唯一")
                    context = browser.contexts[0]
                    initial = self._parse_cookies(self._first_party_cookies(
                        context.cookies(["https://www.goofish.com"])))
                    initial_uids = {r["value"] for r in initial if r["name"] == "unb"}
                    if expected_uid and initial_uids and initial_uids != {expected_uid}:
                        raise ValueError("原绑定窗口 Cookie UID 不一致，禁止续登其他账号")
                    page = context.new_page()
                    page.goto("https://www.goofish.com/bought",
                              wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                    iframe = page.query_selector("#alibaba-login-box")
                    if iframe:
                        frame = iframe.content_frame()
                        if frame:
                            frame.wait_for_load_state("domcontentloaded", timeout=5000)
                            page.wait_for_timeout(800)
                        quick = frame.get_by_text("快速进入", exact=True) if frame else None
                        if not quick or not quick.count() or not quick.first.is_visible():
                            raise AuthRequiredError("原绑定窗口需要本人登录或完成验证")
                        quick.first.click(timeout=5000)
                        page.wait_for_selector("#alibaba-login-box", state="hidden", timeout=10000)
                        page.wait_for_timeout(500)
                    # 页面加载或续登后令牌可能稍后才下发，最多再等 15 秒。
                    for attempt in range(16):
                        records = self._parse_cookies(self._first_party_cookies(
                            context.cookies(["https://www.goofish.com"])))
                        if (self._fresh(records) and not self._conflicting_cookies(records)) or attempt == 15:
                            break
                        page.wait_for_timeout(1000)
                    uids = {r["value"] for r in records if r["name"] == "unb"}
                    if len(uids) > 1 or (expected_uid and uids and uids != {expected_uid}):
                        raise ValueError("续登后 Cookie UID 与原绑定不一致")
                    if not self._fresh(records) or self._conflicting_cookies(records):
                        raise AuthRequiredError("原绑定窗口凭据尚未就绪，请本人检查登录或验证")
                    return records
                finally:
                    if page is not None:
                        with suppress(Error):
                            page.close()
                    if close_browser:
                        # 正常退出本次无头浏览器，避免 Local API 停在“正在关闭”。
                        with suppress(Error):
                            browser.new_browser_cdp_session().send("Browser.close")
        except Error as exc:
            raise BitBrowserError("原绑定窗口续登失败，请检查页面加载或验证") from exc

    @staticmethod
    def _first_party_cookies(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """当前闲鱼站点分区优先；不混入其他顶层站点的分区凭据。"""
        current = [r for r in records if r.get("partitionKey") == "https://goofish.com"]
        names = {r["name"] for r in current}
        return [r for r in records if r in current or
                (not r.get("partitionKey") and r["name"] not in names)]

    @staticmethod
    def _conflicting_cookies(records: list[dict[str, Any]]) -> bool:
        values: dict[str, str] = {}
        for record in records:
            name, value = record["name"], record["value"]
            if name in values and values[name] != value:
                return True
            values[name] = value
        return False

    def _read_running_context_cookies(self, profile_id: str) -> list[dict[str, Any]]:
        """只读取已运行的绑定窗口；不导航、不关闭用户窗口。"""
        from playwright.sync_api import Error, sync_playwright

        pids = self._post("/browser/pids", {"ids": [profile_id]}) or {}
        if not isinstance(pids, dict) or not pids.get(profile_id):
            raise BitBrowserError("读取期间绑定窗口已停止或状态不可确认，请检查原窗口")
        opened = self._post("/browser/open", {"id": profile_id, "queue": True,
                                               "ignoreDefaultUrls": True})
        endpoint = opened.get("ws") or opened.get("http") if isinstance(opened, dict) else None
        if not endpoint:
            raise BitBrowserError("已运行窗口未返回调试地址")
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(endpoint, timeout=15000)
                if len(browser.contexts) != 1:
                    raise BitBrowserError("绑定窗口浏览器上下文不唯一")
                context = browser.contexts[0]
                for attempt in range(5):
                    records = self._first_party_cookies(self._parse_cookies(
                        context.cookies(["https://www.goofish.com"])))
                    if self._fresh(records) and not self._conflicting_cookies(records):
                        return records
                    if attempt < 4:
                        time.sleep(1)
        except Error as exc:
            raise BitBrowserError("读取绑定窗口实时 Cookie 失败") from exc
        if self._conflicting_cookies(records):
            raise BitBrowserError("实时浏览器 Cookie 仍存在同名冲突，拒绝猜测凭据")
        raise StaleCookieError(
            "原窗口尚未取得有效 Cookie（字段缺失或令牌过期），不能据此判断浏览器已退出登录；"
            "请检查原窗口闲鱼页面是否加载完成或需要验证")

    @staticmethod
    def _parse_cookies(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except json.JSONDecodeError as exc:
                raise BitBrowserError("比特浏览器 Cookie 返回不是有效 JSON") from exc
        if isinstance(data, dict):
            data = data.get("cookies", data.get("list", []))
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise BitBrowserError("比特浏览器 Cookie 返回格式不正确")
        records = []
        for item in data:
            name, value = item.get("name"), item.get("value")
            if isinstance(name, str) and name and isinstance(value, str):
                records.append({"name": name, "value": value,
                                "domain": item.get("domain", ".goofish.com"),
                                "path": item.get("path", "/"),
                                **({"partitionKey": item["partitionKey"]}
                                   if item.get("partitionKey") else {})})
        return records

    def cookies_for_account(self, group_name: str, account_name: str,
                            expected_uid: str = "") -> list[dict[str, Any]]:
        profile = self.profile_for_account(group_name, account_name)
        records = self.cookies(profile.profile_id, expected_uid)
        self.validate_records(records, account_name, expected_uid)
        return records

    def profile_for_account(self, group_name: str, account_name: str,
                            profile_id: str = "") -> BitBrowserProfile:
        if profile_id:
            # 已绑定窗口 ID 时直接查详情，不拉全部分组和窗口列表；勾选的窗口不必放在指定分组。
            try:
                return self.profile(profile_id)
            except ProfileNotFoundError as exc:
                raise BitBrowserError(
                    f"账号 {account_name} 绑定的比特窗口不存在，请检查窗口是否已删除") from exc
        matches = [profile for profile in self.profiles(group_name) if profile.name == account_name]
        if len(matches) != 1:
            raise BitBrowserError(f"分组 {group_name} 中账号名称匹配不唯一：{account_name}")
        return matches[0]

    @staticmethod
    def validate_records(records: list[dict[str, Any]], account_name: str, expected_uid: str) -> None:
        uid = next((item["value"] for item in records if item["name"] == "unb"), "")
        if not uid or (expected_uid and uid != expected_uid):
            raise BitBrowserError(f"比特浏览器账号 {account_name} Cookie UID 与绑定不符")
        required = {item["name"] for item in records if item.get("value")}
        if not {"unb", "_m_h5_tk", "cookie2"} <= required:
            raise BitBrowserError(f"比特浏览器账号 {account_name} Cookie 缺少闲鱼关键字段")

    @staticmethod
    def parse_settings(detail: dict) -> tuple[NetworkProfile, ClientProfile]:
        """只解析明确的自定义代理；动态提取、全局代理不能拿旧地址猜测。"""
        if not isinstance(detail, dict):
            raise BitBrowserError("比特窗口详情格式无效")
        if detail.get("proxyMethod") != 2 or detail.get("isGlobalProxyInfo"):
            raise BitBrowserError("仅支持比特自定义代理；动态提取或全局代理尚不能可靠读取")
        kind = detail.get("proxyType")
        if kind == "noproxy":
            network = NetworkProfile()
        else:
            if kind not in {"http", "https", "socks5"}:
                raise BitBrowserError("比特窗口代理类型缺失或不支持")
            host, port = detail.get("host"), detail.get("port")
            if (not isinstance(host, str) or not host
                    or any(char in host for char in "/@?#") or any(c.isspace() for c in host)):
                raise BitBrowserError("比特窗口代理主机无效")
            if isinstance(port, str) and port.isdecimal():
                port = int(port)
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise BitBrowserError("比特窗口代理端口无效")
            username, password = detail.get("proxyUserName") or "", detail.get("proxyPassword") or ""
            if not isinstance(username, str) or not isinstance(password, str) or (password and not username):
                raise BitBrowserError("比特窗口代理认证字段无效")
            auth = f"{quote(username, safe='')}:{quote(password, safe='')}@" if username else ""
            host = f"[{host}]" if ":" in host and not host.startswith("[") else host
            network = NetworkProfile(mode="proxy", proxy_url=f"{kind}://{auth}{host}:{port}")
        fingerprint = detail.get("browserFingerPrint")
        if not isinstance(fingerprint, dict) or not fingerprint.get("userAgent"):
            raise BitBrowserError("比特窗口缺少明确的 User-Agent，请先保存窗口指纹配置")
        return network, ClientProfile(user_agent=fingerprint["userAgent"])

    def profile(self, profile_id: str) -> BitBrowserProfile:
        """按窗口 ID 查一次详情定位窗口，不调用列表接口；分组名留空，只有 groupId 不再另查。"""
        return self.profile_detail(profile_id)[0]

    def profile_detail(self, profile_id: str) -> tuple[BitBrowserProfile, dict]:
        """同 profile，另返回原始详情，供启动同步交给账号进程解析代理与 UA，免得再查一次详情。"""
        try:
            detail = self._detail(profile_id)
        except BitBrowserError as exc:
            # 比特对已删除窗口返回“没有找到相应数据”；超时等其他失败保留原因。
            if exc.__cause__ is None and "没有找到" in str(exc):
                raise ProfileNotFoundError(f"比特窗口 {profile_id} 不存在，请检查窗口是否已删除") from exc
            raise
        if not isinstance(detail, dict):
            raise BitBrowserError("比特窗口详情格式无效")
        return BitBrowserProfile(profile_id, detail.get("name", ""), "",
                                 detail.get("seq") if isinstance(detail.get("seq"), int) else None), detail

    def _detail(self, profile_id: str) -> Any:
        detail = self._post("/browser/detail", {"id": profile_id})
        if isinstance(detail, dict) and detail.get("id", profile_id) != profile_id:
            raise BitBrowserError("比特窗口详情身份不匹配")
        return detail

    def settings_for_profile(self, profile_id: str) -> tuple[NetworkProfile, ClientProfile]:
        return self.parse_settings(self._detail(profile_id))

    def account_context(self, group_name: str, account_name: str, expected_uid: str,
                        profile_id: str = ""):
        """同一窗口提供凭据、代理与 UA；由调用方固定到账号会话。"""
        profile = self.profile_for_account(group_name, account_name, profile_id)
        records = self.cookies(profile.profile_id, expected_uid)
        self.validate_records(records, account_name, expected_uid)
        # 无头刷新可能更新窗口 UA，读取完成后的配置再固定到会话。
        network, client = self.settings_for_profile(profile.profile_id)
        return records, network, client
