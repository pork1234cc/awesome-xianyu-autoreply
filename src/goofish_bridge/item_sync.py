"""商品同步：在账号绑定的比特窗口里打开闲鱼个人主页，读取页面自身加载的在售商品列表，
再逐个打开需要的商品详情页读取商品描述。

只监听页面发出的接口响应，程序不主动调用任何闲鱼接口（2026-11-20 直连商品详情接口曾触发风控）。
窗口已打开时只新开一个临时标签页，读完关闭该标签页；窗口未打开时以无头模式打开，读完关闭整个窗口。
"""

from __future__ import annotations

import random
import time
import webbrowser
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from goofish_bridge.account import BITBROWSER_ACCOUNT_TIMEOUT
from goofish_bridge.bitbrowser_cookie import BitBrowserClient, BitBrowserError, plain_failure
from goofish_bridge.config import bitbrowser_api_url, load_accounts
from goofish_bridge.messages import PRICE, is_item_id, item_pic_url

SITE = "https://www.goofish.com"
# 右上角账号名链接指向的个人主页，“宝贝”标签默认显示在售商品。
PERSONAL_URL = SITE + "/personal"
LIST_API = "mtop.idle.web.xyh.item.list"
ON_SALE = 0
MAX_PAGES = 50
# 首屏等待个人主页加载商品列表，滚动后等待下一页。
FIRST_WAIT = 20
NEXT_WAIT = 10
# 商品详情页自己请求的详情接口，商品描述在 data.itemDO.desc（2026-11-26 A3 实测）。
DETAIL_API = "mtop.taobao.idle.pc.detail"
DETAIL_URL = SITE + "/item?id={}"
# 打开每个详情页前随机等待的秒数，避免短时间连开多个详情页。
DETAIL_INTERVAL = (5, 8)
DETAIL_WAIT = 20
# 一次同步最多读取的描述数，其余下次同步再读。
MAX_DESCRIPTIONS = 20
MAX_DESCRIPTION_CHARS = 2000


@dataclass(frozen=True)
class ListedItem:
    item_id: str
    title: str
    # 列表显示价（元）；带“2人小刀价”等标签时是小刀价，不一定是一口价。
    price: str
    pic_url: str = ""


@dataclass(frozen=True)
class SyncResult:
    items: list[ListedItem]
    # 本次读到的商品描述 {商品 ID: 描述}；描述为空的商品也记一条空串，表示已读过。
    descriptions: dict[str, str] = field(default_factory=dict)
    # 需要读描述但本次没读到（超过 MAX_DESCRIPTIONS 或中途停止）的商品数。
    description_left: int = 0
    # 读描述中途停止的原因；为空表示没有出错。
    description_error: str = ""


def _main_pic(data: dict) -> str:
    """只读商品图片字段，避免混入卖家头像、标签图标等。"""
    for key in ("picInfo", "picUrl", "mainPic", "itemMainPic", "imageUrl", "imageInfos", "picList"):
        candidate = data.get(key)
        if isinstance(candidate, list):
            candidate = candidate[0] if candidate else None
        if isinstance(candidate, dict):
            candidate = candidate.get("picUrl") or candidate.get("url") or candidate.get("imageUrl")
        if url := item_pic_url(candidate):
            return url
    return ""


def parse_item_list(payload: Any) -> tuple[list[ListedItem], bool]:
    """解析个人主页商品列表响应，返回在售商品与是否还有下一页；缺 ID、标题或价格的卡片跳过。"""
    if not isinstance(payload, dict):
        raise BitBrowserError("个人主页商品列表返回格式异常")
    ret = payload.get("ret") or []
    if not any(str(r).startswith("SUCCESS") for r in ret):
        raise BitBrowserError(f"个人主页商品列表读取失败（{';'.join(map(str, ret))}），请检查窗口闲鱼登录状态")
    data = payload.get("data")
    cards = data.get("cardList") if isinstance(data, dict) else None
    if not isinstance(cards, list):
        raise BitBrowserError("个人主页商品列表返回格式异常")
    items = []
    for card in cards:
        detail = card.get("cardData") if isinstance(card, dict) else None
        if not isinstance(detail, dict) or detail.get("itemStatus") != ON_SALE:
            continue
        item_id, title = str(detail.get("id") or ""), str(detail.get("title") or "").strip()
        price = str((detail.get("priceInfo") or {}).get("price") or "")
        if not is_item_id(item_id) or not item_id.strip("0") or not title or not PRICE.fullmatch(price):
            continue
        items.append(ListedItem(item_id, title, price, _main_pic(detail)))
    return items, data.get("nextPage") is True


def parse_item_detail(payload: Any) -> str:
    """解析商品详情响应，返回商品描述（可能为空）；返回失败多半是触发了验证或登录失效。"""
    if not isinstance(payload, dict):
        raise BitBrowserError("商品详情返回格式异常")
    ret = payload.get("ret") or []
    if not any(str(r).startswith("SUCCESS") for r in ret):
        raise BitBrowserError(f"商品详情读取失败（{';'.join(map(str, ret))}）")
    data = payload.get("data")
    item = data.get("itemDO") if isinstance(data, dict) else None
    if not isinstance(item, dict):
        raise BitBrowserError("商品详情返回格式异常")
    return str(item.get("desc") or "").strip()[:MAX_DESCRIPTION_CHARS]


def needs_description(items: list[ListedItem], known: dict) -> list[str]:
    """新商品、标题或价格变了的商品、还没读过描述的商品需要读描述。

    known 为商品资料库现状 {商品 ID: (标题, 价格, 是否读过描述)}。"""
    need = []
    for item in items:
        old = known.get(item.item_id)
        if old is None or (old[0], old[1]) != (item.title[:100], item.price) or not old[2]:
            need.append(item.item_id)
    return need


def sync_account_items(root: Path, config_raw: dict, account_key: str, known: dict | None = None,
                       client_factory=BitBrowserClient) -> SyncResult:
    """按账号绑定的比特窗口 ID 读取在售商品与所需的商品描述；不访问比特全部窗口列表。

    账号每次从数据目录现读：桌面启动后消息桥才同步出的账号也能同步商品。known 见 needs_description。"""
    profile_id, uid = _account_profile(root, account_key)
    api = client_factory(bitbrowser_api_url(config_raw), timeout=BITBROWSER_ACCOUNT_TIMEOUT, timeout_retries=1)
    return fetch_listed_items(api, profile_id, uid, known)


def _account_profile(root, account_key):
    account = next((a for a in load_accounts(root) if a.get("key") == account_key), None)
    if account is None:
        raise ValueError("账号不存在或已删除，请刷新页面后重试")
    profile_id = account.get("bitbrowser_profile_id")
    if not profile_id:
        raise ValueError("该账号未绑定比特窗口")
    return profile_id, account.get("expected_uid", "")


def _context_uid(context):
    records = BitBrowserClient._first_party_cookies(BitBrowserClient._parse_cookies(context.cookies([SITE])))
    return {r["value"] for r in records if r["name"] == "unb"}


def open_item(root, config_raw, account_key, uid, item_id, target="bitbrowser"):
    """用户主动打开的商品页保持可见，不复用或关闭已有标签页。只接受商品编号。"""
    if not is_item_id(item_id) or not item_id.strip("0"):
        raise ValueError("商品 ID 无效")
    url = DETAIL_URL.format(item_id)
    if target == "system":
        if not webbrowser.open_new_tab(url):
            raise ValueError("无法打开系统浏览器，请检查默认浏览器设置")
        return
    if target != "bitbrowser":
        raise ValueError("请选择比特浏览器或系统浏览器")
    profile_id, expected_uid = _account_profile(root, account_key)
    if not uid or uid != expected_uid:
        raise ValueError("店铺绑定已变化，请刷新后重试")
    from playwright.sync_api import Error, sync_playwright

    api = BitBrowserClient(bitbrowser_api_url(config_raw), timeout=60)
    try:
        pids = api._post("/browser/pids", {"ids": [profile_id]}) or {}
        if not isinstance(pids, dict) or api._leftover_headless(pids.get(profile_id)):
            raise ValueError("比特窗口正在后台运行，请稍后重试或右键选择系统浏览器")
        opened = api._post("/browser/open", {"id": profile_id, "queue": True, "ignoreDefaultUrls": True})
        endpoint = (opened.get("ws") or opened.get("http")) if isinstance(opened, dict) else None
        if not endpoint:
            raise ValueError("未能连接比特窗口，请检查窗口是否已打开")
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(endpoint, timeout=15000)
            if len(browser.contexts) != 1 or _context_uid(browser.contexts[0]) != {uid}:
                raise ValueError("比特窗口未登录当前店铺，请检查闲鱼登录账号")
            page = browser.contexts[0].new_page()
            page.bring_to_front()
            page.goto(url, wait_until="commit", timeout=30000)
    except BitBrowserError as exc:
        raise ValueError(plain_failure(exc, "无法打开比特窗口，请检查店铺绑定或右键选择系统浏览器")) from exc
    except Error as exc:
        raise ValueError("商品页打开失败，请检查比特窗口和网络，或右键选择系统浏览器") from exc


def fetch_listed_items(api: BitBrowserClient, profile_id: str, expected_uid: str,
                       known: dict | None = None) -> SyncResult:
    pids = api._post("/browser/pids", {"ids": [profile_id]}) or {}
    if not isinstance(pids, dict):
        raise BitBrowserError("比特浏览器窗口状态返回格式不正确")
    running = bool(pids.get(profile_id))
    # 本程序此前无头打开却未关闭的残留窗口，与本次临时窗口一样读完关闭；本人打开的窗口只关临时标签页。
    temporary = not running or api._leftover_headless(pids[profile_id])
    try:
        opened = (api._post("/browser/open", {"id": profile_id, "queue": True, "ignoreDefaultUrls": True})
                  if running else api.open_headless(profile_id))
        endpoint = opened.get("ws") or opened.get("http") if isinstance(opened, dict) else None
        if not endpoint:
            raise BitBrowserError("比特窗口未返回调试地址")
        return _scrape(endpoint, expected_uid, close_browser=temporary, known=known or {})
    finally:
        if temporary:
            # 打开请求即使超时也可能已创建窗口，因此也必须进入清理。
            api.close(profile_id)


def _fill_page_pictures(page, items: dict[str, ListedItem]) -> None:
    """列表数据缺图时，从已渲染的商品链接中按 ID 找主图，不按展示位置匹配。"""
    from playwright.sync_api import Error

    try:
        page.wait_for_timeout(250)
        pairs = page.locator('a[href*="/item?"] img').evaluate_all("""images => images.flatMap(img => {
          const url = new URL(img.closest("a").href);
          if (url.origin !== location.origin || url.pathname !== "/item") return [];
          const id = url.searchParams.get("id");
          const box = img.getBoundingClientRect();
          if (!id || Math.min(box.width, box.height) < 60) return [];
          return [[id, img.dataset.src || img.currentSrc || img.src]];
        })""")
    except Error:
        return
    for item_id, address in pairs:
        item = items.get(item_id)
        if item and not item.pic_url and (url := item_pic_url(address)):
            items[item_id] = replace(item, pic_url=url)


def _scrape(endpoint: str, expected_uid: str, *, close_browser: bool, known: dict | None = None) -> SyncResult:
    from playwright.sync_api import Error, sync_playwright

    lists: list[Any] = []
    details: list[Any] = []

    def collect(response):
        if LIST_API in response.url:
            lists.append(response)
        elif DETAIL_API in response.url:
            details.append(response)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(endpoint, timeout=15000)
            page = None
            try:
                if len(browser.contexts) != 1:
                    raise BitBrowserError("绑定窗口浏览器上下文不唯一")
                context = browser.contexts[0]
                uids = _context_uid(context)
                if expected_uid and uids and uids != {expected_uid}:
                    raise BitBrowserError("窗口登录的闲鱼账号与绑定账号不一致，已停止同步")
                page = context.new_page()
                page.on("response", collect)
                page.goto(PERSONAL_URL, wait_until="domcontentloaded", timeout=30000)
                items: dict[str, ListedItem] = {}
                for index in range(MAX_PAGES):
                    payload = _next_payload(page, lists, index, FIRST_WAIT if index == 0 else NEXT_WAIT)
                    batch, more = parse_item_list(payload)
                    for item in batch:
                        if item.pic_url or item.item_id not in items:
                            items[item.item_id] = item
                    if any(not item.pic_url for item in batch):
                        _fill_page_pictures(page, items)
                    if not more:
                        return _read_descriptions(page, details, list(items.values()), known or {})
                    # 滚到底部让页面自己加载下一页。
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                raise BitBrowserError("在售商品超过分页上限，已停止同步")
            finally:
                if page is not None:
                    with suppress(Error):
                        page.close()
                if close_browser:
                    # 正常退出本次无头浏览器，避免 Local API 停在“正在关闭”。
                    with suppress(Error):
                        browser.new_browser_cdp_session().send("Browser.close")
    except Error as exc:
        raise BitBrowserError("打开闲鱼个人主页失败，请检查窗口网络或登录状态") from exc


def _read_descriptions(page, details: list, items: list[ListedItem], known: dict) -> SyncResult:
    """在同一标签页逐个打开需要的商品详情页读取描述，每次打开前随机等待；
    出错（验证、登录失效、页面打不开）即停止读取，已读到的照常返回，商品列表不受影响。"""
    from playwright.sync_api import Error

    need = needs_description(items, known)
    descriptions: dict[str, str] = {}
    pictures = {}
    error = ""
    for item_id in need[:MAX_DESCRIPTIONS]:
        page.wait_for_timeout(random.uniform(*DETAIL_INTERVAL) * 1000)
        details.clear()
        try:
            page.goto(DETAIL_URL.format(item_id), wait_until="domcontentloaded", timeout=30000)
            payload = _next_payload(page, details, 0, DETAIL_WAIT, "商品详情页未加载出商品信息")
            descriptions[item_id] = parse_item_detail(payload)
            pictures[item_id] = _main_pic(payload["data"]["itemDO"])
        except BitBrowserError as exc:
            error = f"读取商品描述已停止：{exc}"
            break
        except Error:
            error = "读取商品描述已停止：打开商品详情页失败"
            break
    items = [replace(item, pic_url=pictures[item.item_id]) if not item.pic_url and pictures.get(item.item_id)
             else item for item in items]
    return SyncResult(items, descriptions, len(need) - len(descriptions), error)


def _next_payload(page, responses: list, index: int, wait: float, timeout_message: str = "") -> Any:
    """等待第 index 个接口响应；超时说明页面未加载出内容（未登录、验证或网络问题）。"""
    deadline = time.monotonic() + wait
    while len(responses) <= index:
        if time.monotonic() >= deadline:
            raise BitBrowserError(timeout_message or (
                "个人主页未加载出商品列表，请检查窗口闲鱼登录状态或网络" if index == 0
                else "个人主页下一页商品未加载，请稍后重试"))
        page.wait_for_timeout(500)
    try:
        return responses[index].json()
    except ValueError as exc:
        raise BitBrowserError("返回内容格式异常") from exc
