"""单账号进程初始化与凭据保存；账号的凭据、网络和 UA 都来自绑定的比特窗口。"""

from __future__ import annotations

import json
import os
import shutil
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from goofish_bridge.config import AccountPaths, Config, bitbrowser_api_url

_active_directory: Path | None = None
# 账号进程读取比特窗口的单次等待秒数（启动装载与续登）。
BITBROWSER_ACCOUNT_TIMEOUT = 45


def initialize_account(config: Config, key: str) -> AccountPaths:
    """仅允许在独立账号命令进程启动时设置一次上游兼容路径。"""
    global _active_directory
    paths = AccountPaths(config.root, key)
    if _active_directory is not None and _active_directory != paths.directory:
        raise RuntimeError("禁止在同一进程切换账号，请启动新的命令进程")
    _active_directory = paths.directory
    paths.directory.mkdir(parents=True, exist_ok=True)
    os.environ["GOOFISH_WRITE_RPM"] = "1"
    # 继承的 IM Token 可能属于另一个账号，禁止使用。
    os.environ.pop("GOOFISH_IM_TOKEN", None)
    from goofish_cli.core import guard, limiter, session, token

    session.DEVICE_CACHE_PATH = paths.file("device.json")
    token.TOKEN_CACHE = paths.file("im_token.json")
    guard.STATE_PATH = paths.file("circuit.json")
    limiter.STATE_PATH = paths.file("limiter.json")
    return paths


# 续登与重新登录前备份旧凭据，只保留最近几份。
COOKIE_BACKUPS_KEPT = 3


def replace_cookies(paths: AccountPaths, records: list, *, backup: bool = False) -> None:
    """原子替换账号凭据，写入一半不会覆盖原文件；backup 时先备份旧凭据并清理更早的备份。调用方已核对 UID。"""
    from goofish_cli.core.session import write_cookies_json

    target = paths.file("cookies.json")
    if backup and target.exists():
        shutil.copy2(target, paths.file(f"cookies-backup-{uuid4().hex}.bin"))
        # copy2 保留原文件时间，按时间倒序即按凭据新旧排序。
        backups = sorted(paths.directory.glob("cookies-backup-*.bin"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in backups[COOKIE_BACKUPS_KEPT:]:
            old.unlink(missing_ok=True)
    pending = paths.file(f"cookies-pending-{uuid4().hex}.bin")
    try:
        write_cookies_json(pending, records)
        pending.replace(target)
    except OSError:
        pending.unlink(missing_ok=True)
        raise


def store_bitbrowser_cookies(paths: AccountPaths, records: list) -> None:
    """启动同步读到的窗口凭据直接替换，不留备份。"""
    replace_cookies(paths, records)


def _refresh_bitbrowser_cookie(config: Config, paths: AccountPaths, detail: dict | None = None):
    """装载会话时一次读取同窗口 Cookie、网络和 UA；初始化不重复刷新。

    detail 为本次启动同步刚查到的窗口详情：同步已把新鲜凭据写入本地时直接复用，不再向比特重读。"""
    settings = config.raw.get("bitbrowser") or {}
    from goofish_bridge.bitbrowser_cookie import BitBrowserClient

    expected_uid = bound_uid(paths)
    if detail is not None and paths.file("cookies.json").exists():
        from goofish_cli.core.session import _load_cookies

        records = _load_cookies(paths.file("cookies.json"))
        uids = {r["value"] for r in records if r["name"] == "unb"}
        # 令牌看着有效但服务端已失效时，连接会报认证失败并走原窗口续登，掉线仍能发现。
        if uids == {expected_uid} and BitBrowserClient._fresh(records):
            return BitBrowserClient.parse_settings(detail)
    base_url = bitbrowser_api_url(config.raw)
    group_name = settings.get("group_name", "闲鱼")
    # 比特列表与详情接口偶尔十几秒到半分钟才返回，账号进程放宽等待并重试一次。
    api = BitBrowserClient(base_url, timeout=BITBROWSER_ACCOUNT_TIMEOUT, timeout_retries=1)
    records, network, client = api.account_context(
        group_name, config.account(paths.key)["name"], expected_uid,
        **({"profile_id": config.account(paths.key)["bitbrowser_profile_id"]}
           if config.account(paths.key).get("bitbrowser_profile_id") else {}))
    store_bitbrowser_cookies(paths, records)
    return network, client


def _lock_byte(handle, unlock: bool = False) -> None:
    """非阻塞锁住首字节；非 Windows 平台（仅 CI 测试）用 flock 保持同样的互斥语义。"""
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def account_lock(paths: AccountPaths):
    """文件锁退出自动释放，保留锁文件，不删除运行数据。"""
    with paths.file("account.lock").open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        try:
            _lock_byte(handle)
        except OSError as exc:
            raise RuntimeError("该账号已有登录或验证进程运行") from exc
        try:
            yield
        finally:
            _lock_byte(handle, unlock=True)


class _InstancePaths:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)

    def file(self, name):
        return self.directory / "bridge.lock"


def instance_lock(root: Path):
    """消息桥单实例锁（数据目录的 bridge.lock）：运行、同步账号、删除账号互斥；复用账号文件锁机制。"""
    return account_lock(_InstancePaths(root))


def bound_uid(paths: AccountPaths) -> str:
    binding = paths.file("binding.json")
    if not binding.exists():
        raise ValueError("账号尚未绑定，请先执行 login")
    uid = json.loads(binding.read_text(encoding="utf-8")).get("uid")
    if not isinstance(uid, str) or not uid:
        raise ValueError("本地账号绑定无效")
    return uid


def validate_uid(config: Config, paths: AccountPaths, uid: str) -> None:
    expected = config.account(paths.key).get("expected_uid", "")
    if expected.startswith("<"):
        raise ValueError("请先清除或填写 expected_uid 占位值")
    if expected and expected != uid:
        raise ValueError("凭据 UID 与配置不符，账号已停止")
    if paths.file("binding.json").exists() and bound_uid(paths) != uid:
        raise ValueError("凭据 UID 与原绑定不符，禁止改绑或消费旧任务")
    keys = {a["key"] for a in config.raw["accounts"]}
    keys.update(p.parent.name for p in (config.root / "accounts").glob("A*/binding.json"))
    for key in keys:
        other = AccountPaths(config.root, key)
        if key != paths.key and other.file("binding.json").exists() and bound_uid(other) == uid:
            raise ValueError("该 UID 已绑定到另一账号槽位")


def save_login(config: Config, paths: AccountPaths, records: list, confirmed_uid: str) -> None:
    from goofish_cli.core.session import _records_to_flat

    flat = _records_to_flat(records)
    uid = flat.get("unb", "")
    if not uid or not flat.get("_m_h5_tk") or confirmed_uid != uid:
        raise ValueError("凭据缺少关键字段或人工确认 UID 不一致，未保存")
    validate_uid(config, paths, uid)
    replace_cookies(paths, records, backup=True)
    if not paths.file("binding.json").exists():
        with paths.file("binding.json").open("x", encoding="utf-8") as handle:
            json.dump({"uid": uid, "confirmed_at": datetime.now(UTC).isoformat()},
                      handle, ensure_ascii=False)


def load_session(config: Config, paths: AccountPaths, bitbrowser_detail: dict | None = None):
    from goofish_cli.core.session import Session, _load_cookies, _load_or_mint_device_id

    uid = bound_uid(paths)
    validate_uid(config, paths, uid)
    runtime_settings = _refresh_bitbrowser_cookie(config, paths, bitbrowser_detail)
    records = _load_cookies(paths.file("cookies.json"))
    flat = {r["name"]: r["value"] for r in records}
    if flat.get("unb") != uid or not flat.get("_m_h5_tk"):
        raise ValueError("当前凭据身份与绑定不符或缺少签名 Token")
    network, client = runtime_settings
    http = network.http()
    http.cookies.update(flat)
    return Session(http, uid, flat.get("tracknick", ""),
                   _load_or_mint_device_id(uid, paths.file("device.json")), records,
                   client=client, websocket_connect=network.websocket)


def refresh_session(config: Config, paths: AccountPaths, session) -> None:
    """只续登当前绑定账号；保留设备、代理、UA 和调用方 Session。"""
    from goofish_bridge.bitbrowser_cookie import BitBrowserClient

    settings = config.raw.get("bitbrowser") or {}
    validate_uid(config, paths, session.unb)
    api = BitBrowserClient(bitbrowser_api_url(config.raw), timeout=BITBROWSER_ACCOUNT_TIMEOUT, timeout_retries=1)
    account = config.account(paths.key)
    profile = api.profile_for_account(settings.get("group_name", "闲鱼"), account["name"],
                                      profile_id=account.get("bitbrowser_profile_id", ""))
    records = api.refresh_cookies(profile.profile_id, session.unb)
    uids = {record["value"] for record in records if record["name"] == "unb"}
    if uids != {session.unb}:
        raise ValueError("续登 Cookie UID 与原账号不一致，禁止覆盖凭据")
    api.validate_records(records, account["name"], session.unb)
    validate_uid(config, paths, session.unb)
    replace_cookies(paths, records, backup=True)
    session.http.cookies.clear()
    session.http.cookies.update({record["name"]: record["value"] for record in records})
    session.cookie_records = records

