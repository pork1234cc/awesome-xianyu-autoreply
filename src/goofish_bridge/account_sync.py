"""启动前发现窗口账号；调用方持有消息桥单实例锁。"""

from __future__ import annotations

import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

from goofish_bridge.account import (
    BITBROWSER_ACCOUNT_TIMEOUT,
    account_lock,
    bound_uid,
    save_login,
    store_bitbrowser_cookies,
)
from goofish_bridge.bitbrowser_cookie import BitBrowserClient, BitBrowserError, ProfileNotFoundError
from goofish_bridge.config import (
    AccountPaths,
    Config,
    bitbrowser_api_url,
    bitbrowser_sync_concurrency,
    write_account_metadata,
)
from goofish_bridge.monitor_selection import load_selection

# 勾选的窗口已在比特中删除。
MISSING = object()
# 并发读取时相邻两个窗口开始的随机间隔秒数；同时请求比特会返回 429（请求过于频繁）。
SYNC_START_INTERVAL = (1, 1.5)


def sync_accounts(config: Config, api: BitBrowserClient | None = None) -> Config:
    """按 UID 补建本地账号，不删除账号或改绑已有身份。"""
    return sync_accounts_with_details(config, api)[0]


def sync_accounts_with_details(config: Config, api: BitBrowserClient | None = None) -> tuple[Config, dict]:
    """同 sync_accounts，另返回 {账号键: 窗口详情}：凭据已写入本地且未续登的账号，账号进程首次启动直接复用。"""
    # 比特详情接口偶尔十几秒到半分钟才返回，与账号进程一样放宽等待并重试一次。
    api = api or BitBrowserClient(bitbrowser_api_url(config.raw), timeout=BITBROWSER_ACCOUNT_TIMEOUT,
                                  timeout_retries=1)
    result = Config(config.root, deepcopy(config.raw))
    accounts = result.raw["accounts"]
    by_uid, by_profile = {}, {}
    # 同时对比磁盘绑定，避免遗漏配置外的已有账号。
    for binding in (config.root / "accounts").glob("A*/binding.json"):
        key = binding.parent.name
        if not any(a["key"] == key for a in accounts):
            accounts.append({"key": key, "name": key, "data_dir": f"accounts/{key}",
                             "expected_uid": bound_uid(AccountPaths(config.root, key))})
    for account in accounts:
        paths = AccountPaths(config.root, account["key"])
        uid = account.get("expected_uid", "")
        if paths.file("binding.json").exists():
            binding_uid = bound_uid(paths)
            if uid and uid != binding_uid:
                raise ValueError("本地账号配置与绑定身份冲突")
            uid = binding_uid
        if uid:
            if uid in by_uid:
                raise ValueError("本地多个账号绑定同一身份")
            by_uid[uid] = account
        profile_id = account.get("bitbrowser_profile_id")
        if profile_id:
            if profile_id in by_profile:
                raise ValueError("本地多个账号绑定同一窗口")
            by_profile[profile_id] = account
    # 只处理本人勾选的窗口；未勾选窗口不读取凭据，也不会被临时无头打开。
    # 全部窗口列表只在设置页勾选时使用，同步只按勾选的窗口 ID 查询。
    selected = sorted(load_selection(config.root), key=lambda i: (i not in by_profile, i))

    def read(profile_id):
        """先按 ID 查详情取名称并确认窗口存在，再读凭据；窗口已删除返回 MISSING，其他失败返回 None。

        续登过的窗口 UA 可能已变，不返回此前的详情，改为补查一次；补查失败不返回详情。"""
        log = logging.getLogger("goofish_bridge")
        try:
            profile, detail = api.profile_detail(profile_id)
        except ProfileNotFoundError:
            return MISSING
        except BitBrowserError as exc:
            log.warning("跳过比特窗口 %s：窗口信息读取失败（%s）", profile_id, exc)
            return None
        pinned = by_profile.get(profile_id)
        # 已绑定窗口续登（“快速进入”）前后核对原 UID；未绑定的新窗口只要求 UID 唯一。
        expected = next((u for u, a in by_uid.items() if a is pinned), "") if pinned else ""
        try:
            records, renewed = api.read_cookies(profile_id, expected)
            BitBrowserClient.validate_records(records, profile.name, "")
        except BitBrowserError as exc:
            log.warning("跳过比特窗口 %s：凭据读取失败或未登录，请检查原窗口（%s）", profile.name, exc)
            return None
        if renewed:
            # 补查续登后的详情交给账号进程，免得它因没有详情按原窗口再打开一次（比特限制打开次数）。
            try:
                detail = api.profile_detail(profile_id)[1]
            except BitBrowserError as exc:
                log.warning("比特窗口 %s 续登后详情读取失败，账号进程启动时重新读取（%s）", profile.name, exc)
                detail = None
        return profile, records, detail

    # 读取凭据（可能无头续登）最耗时，按设置的并发数并行；身份核对与账号分配仍按原顺序串行，结果与逐个读取一致。
    workers = max(1, min(bitbrowser_sync_concurrency(), len(selected)))
    gate, next_start = threading.Lock(), [0.0]

    def paced(profile_id):
        """窗口之间错开开始，不同时请求比特；只排队开始时间，读取本身仍并行。"""
        with gate:
            delay = next_start[0] - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            next_start[0] = time.monotonic() + random.uniform(*SYNC_START_INTERVAL)
        return read(profile_id)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bitbrowser-sync") as pool:
        fetched = list(pool.map(paced, selected))
    missing = sum(item is MISSING for item in fetched)
    if missing:
        logging.getLogger("goofish_bridge").warning(
            "%d 个勾选的比特窗口已不存在，请在设置页重新勾选", missing)
    seen, plans = set(), []
    for item in fetched:
        if item is None or item is MISSING:
            continue
        profile, records, detail = item
        pinned = by_profile.get(profile.profile_id)
        uid = next(r["value"] for r in records if r["name"] == "unb")
        if pinned is not None and by_uid.get(uid) is not pinned:
            raise ValueError("比特窗口登录身份已改变，禁止自动改绑")
        if uid in seen:
            continue
        seen.add(uid)
        account = by_uid.get(uid)
        if account is None:
            # 仅复用没有身份的同名预留槽位；昵称不能覆盖既有 UID。
            candidates = [a for a in accounts if a["name"] == profile.name
                          and not a.get("bitbrowser_profile_id")
                          and a not in by_uid.values()]
            if len(candidates) == 1:
                account = candidates[0]
            else:
                # 用最小的空编号；删除后释放的编号可复用，目录仍在（含删除标记）的跳过。
                used = {a["key"] for a in accounts}
                number = 1
                while f"A{number}" in used or (config.root / "accounts" / f"A{number}").exists():
                    number += 1
                account = {"key": f"A{number}", "data_dir": f"accounts/A{number}"}
                accounts.append(account)
            by_uid[uid] = account
        if account.get("bitbrowser_profile_id", profile.profile_id) != profile.profile_id:
            # 已有稳定来源不因重复窗口而变更。
            continue
        account.update(name=profile.name or account["key"], expected_uid=uid,
                       bitbrowser_profile_id=profile.profile_id)
        plans.append((account, records, uid, detail))
    details = {}
    for account, records, uid, detail in plans:
        paths = AccountPaths(config.root, account["key"])
        paths.directory.mkdir(parents=True, exist_ok=True)
        if not paths.directory.resolve().is_relative_to(config.root.resolve()):
            raise ValueError("账号目录不允许指向项目之外")
        with account_lock(paths):
            write_account_metadata(paths, account)
            if not paths.file("binding.json").exists() or not paths.file("cookies.json").exists():
                save_login(result, paths, records, uid)
                logging.getLogger("goofish_bridge").info("自动建立本地账号 %s", account["key"])
            else:
                # 已绑定账号也保存本次读到的凭据（身份已按原 UID 核对），账号进程启动时不再向比特重读。
                store_bitbrowser_cookies(paths, records)
        if detail is not None:
            details[account["key"]] = detail
    return result, details
