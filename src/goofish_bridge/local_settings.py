"""界面设置页：比特 Local API 地址、同步并发数、AI 服务商与密钥、模型名、飞书开关与凭据写入项目 .env。

只改对应行，保留 .env 其他内容；密钥不回传完整值。
保存后同步当前进程环境变量，消息桥需重启后生效。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import set_key

from goofish_bridge import ai_client, ai_providers, local_cli
from goofish_bridge.ai_client import BASE_URL_ENV, AiError, AiSettings, ai_base_url
from goofish_bridge.ai_providers import BY_ID, CUSTOM, CUSTOM_URL_ENV, PROVIDERS, provider_of
from goofish_bridge.bitbrowser_cookie import BitBrowserClient, BitBrowserError, plain_failure
from goofish_bridge.config import (
    BITBROWSER_API_URL_ENV,
    FEISHU_ENABLED_ENV,
    MAX_SYNC_CONCURRENCY,
    SYNC_CONCURRENCY_ENV,
    bitbrowser_api_url,
    bitbrowser_sync_concurrency,
    feishu_enabled,
)
from goofish_bridge.feishu_adapter import binding_path, feishu_env_names, load_owner

# 写入 .env 时不加引号：只允许不含空白、引号、#、反斜杠的字符，防止注入额外行或被解析截断。
_PLAIN_VALUE = re.compile(r"[^\s'\"#\\]+")
URL_HINT = "比特浏览器 API 地址格式应为 http://127.0.0.1:54345"
AI_URL_HINT = "AI 接口地址格式应为 https://api.deepseek.com（须 https，可带路径如 /v1）"
CONCURRENCY_HINT = f"同步并发数需为 1 到 {MAX_SYNC_CONCURRENCY} 的整数"
AI_TEST_FAILURES = {
    "AUTH": "API 密钥无效，请检查是否填错",
    "QUOTA": "账户余额不足，请到服务商控制台充值",
    "RATE_LIMIT": "请求太频繁或额度已用完，请稍后再试",
    "BAD_REQUEST": "服务商拒绝了请求，请检查模型名是否正确、是否已开通",
    "SERVER": "服务商接口暂时异常，请稍后再试",
    "TIMEOUT": "连接超时，请检查网络",
    "NETWORK": "无法连接服务商，请检查网络或接口地址",
    "BAD_RESPONSE": "接口返回的内容无法识别，请检查接口地址",
}


def local_clis() -> list[dict]:
    """只查安装，不执行命令、不读登录信息、不返回本机路径。"""
    return [{"command": command, "name": name, "detected": local_cli.find(command) is not None}
            for command, name in local_cli.COMMANDS.items()]


def _ai_env_names(raw) -> tuple[str, str]:
    ai = raw.get("ai") or {}
    return ai.get("api_key_env", "deepseek_api"), ai.get("model_env", "deepseek_model")


def _ai_active(raw) -> dict:
    """最近选用的接口地址、服务商、密钥和模型名，切到 CLI 后仍保留。"""
    key_name, model_name = _ai_env_names(raw)
    url = ai_base_url(raw)
    # 模型名读取顺序与 AiSettings 一致：环境变量优先，其次 ai.model。
    model = (os.getenv(model_name, "") or str((raw.get("ai") or {}).get("model") or "")).strip()
    return {"provider": provider_of(url), "base_url": url, "key": os.getenv(key_name, "").strip(), "model": model}


def _ai_slot(provider_id: str, active: dict) -> dict:
    """某服务商保存的地址、密钥、模型名；生效中的服务商以生效值为准（旧版 .env 只存了这一套）。"""
    if provider_id == active["provider"]:
        return active
    base_url = os.getenv(CUSTOM_URL_ENV, "").strip() if provider_id == CUSTOM else BY_ID[provider_id].base_url
    return {"provider": provider_id, "base_url": base_url,
            "key": os.getenv(ai_providers.key_env(provider_id), "").strip(),
            "model": os.getenv(ai_providers.model_env(provider_id), "").strip()}


def _slot_updates(slot: dict) -> dict:
    pid = slot["provider"]
    updates = {ai_providers.key_env(pid): slot["key"], ai_providers.model_env(pid): slot["model"]}
    if pid == CUSTOM:
        updates[CUSTOM_URL_ENV] = slot["base_url"]
    return {name: value for name, value in updates.items() if value}


def _resolve_ai(body: dict, active: dict) -> dict:
    """按表单定出服务商、地址、密钥、模型名；密钥、模型名留空时用该服务商已保存的值。"""
    provider = str(body.get("ai_provider") or "")
    if provider in local_cli.COMMANDS:
        if not local_cli.find(provider):
            raise ValueError("未检测到所选 CLI，请检查安装后重新检测")
        model = local_cli.validate_model(str(body.get("ai_model") or ""))
        return {"provider": provider, "base_url": "", "key": "", "model": model}
    if provider in BY_ID:
        url = BY_ID[provider].base_url
    elif provider in ("", CUSTOM):
        url = normalize_ai_base_url(body.get("ai_base_url"))
    else:
        raise ValueError("未知的 AI 服务商")
    saved = _ai_slot(provider_of(url), active)
    preset = BY_ID.get(saved["provider"])
    key = _plain(body.get("ai_api_key"), "API 密钥", 200) or saved["key"]
    model = _plain(body.get("ai_model"), "模型名", 100) or saved["model"] or (preset.models[0] if preset else "")
    if not key:
        raise ValueError("请填写 API 密钥")
    if not model:
        raise ValueError("请填写模型名")
    return {"provider": saved["provider"], "base_url": url, "key": key, "model": model}


def _ai_updates(raw, body: dict) -> dict:
    if body.get("ai_provider") == "off":
        return {local_cli.CLI_ENV: "off"}
    key_name, model_name = _ai_env_names(raw)
    active = _ai_active(raw)
    chosen = _resolve_ai(body, active)
    if chosen["provider"] in local_cli.COMMANDS:
        # 接口参数整套保留，切回时仍能按原地址找到对应密钥。
        return {ai_providers.model_env(chosen["provider"]): chosen["model"], local_cli.CLI_ENV: chosen["provider"]}
    # 切换服务商前把生效中的一套记到原服务商名下，切回来不用重填。
    updates = _slot_updates(active) if active["provider"] != chosen["provider"] and active["key"] else {}
    updates |= _slot_updates(chosen) | {BASE_URL_ENV: chosen["base_url"], key_name: chosen["key"],
                                        model_name: chosen["model"]}
    if os.getenv(local_cli.CLI_ENV):
        updates[local_cli.CLI_ENV] = ""
    return updates


def mask_secret(value: str) -> str:
    if not value:
        return ""
    # 过短的值露出首尾会泄露大半内容，只显示已设置。
    return "****" if len(value) < 12 else f"{value[:3]}****{value[-4:]}"


def current_settings(raw) -> dict:
    active = _ai_active(raw)
    providers = []
    for pid, name, models in [*((p.id, p.name, p.models) for p in PROVIDERS), (CUSTOM, "自定义", ())]:
        slot = _ai_slot(pid, active)
        providers.append({"id": pid, "name": name, "models": list(models), "base_url": slot["base_url"],
                          "model": slot["model"], "key_set": bool(slot["key"]), "key_masked": mask_secret(slot["key"])})
    selected = os.getenv(local_cli.CLI_ENV, "").strip()
    if selected == "off":
        active = {"provider": "off", "base_url": "", "key": "", "model": ""}
    for command, name in local_cli.COMMANDS.items():
        model = os.getenv(ai_providers.model_env(command), "").strip()
        providers.append({"id": command, "name": name, "cli": True, "model": model})
        if selected == command:
            active = {"provider": command, "base_url": "", "key": "", "model": model}
    return {"bitbrowser_api_url": bitbrowser_api_url(raw), "sync_concurrency": bitbrowser_sync_concurrency(),
            "ai_base_url": active["base_url"], "ai_provider": active["provider"], "ai_providers": providers,
            "ai_api_key_masked": mask_secret(active["key"]), "ai_api_key_set": bool(active["key"]),
            "ai_model": active["model"]}


def _normalize_url(value, schemes: set[str], allow_path: bool, hint: str) -> str:
    url = str(value or "").strip().rstrip("/")
    parts = urlsplit(url)
    try:
        # 端口非数字或超出范围时 urlsplit 不报错，读取 port 才会抛出。
        _ = parts.port
    except ValueError as exc:
        raise ValueError(hint) from exc
    if (parts.scheme not in schemes or not parts.hostname or (parts.path and not allow_path) or parts.query
            or parts.fragment or parts.username or parts.password or not _PLAIN_VALUE.fullmatch(url)):
        raise ValueError(hint)
    return url


def normalize_api_url(value) -> str:
    return _normalize_url(value, {"http", "https"}, False, URL_HINT)


def normalize_ai_base_url(value) -> str:
    # 客户端在地址后拼接 /chat/completions，其他 OpenAI 兼容服务商可带 /v1 等路径。
    return _normalize_url(value, {"https"}, True, AI_URL_HINT)


def normalize_sync_concurrency(value) -> int:
    # 布尔值是 int 子类，需单独排除；只接受整数或纯数字字符串。
    text = "" if isinstance(value, bool) else str(value).strip()
    if not re.fullmatch(r"\d{1,2}", text) or not 1 <= int(text) <= MAX_SYNC_CONCURRENCY:
        raise ValueError(CONCURRENCY_HINT)
    return int(text)


def _plain(value, label: str, limit: int) -> str:
    text = str(value or "").strip()
    if text and (len(text) > limit or not _PLAIN_VALUE.fullmatch(text)):
        raise ValueError(f"{label}不能包含空格、引号、# 或反斜杠，且不超过 {limit} 个字符")
    return text


def save_settings(root: Path, raw: dict, body: dict) -> dict:
    """全部校验通过后再写入；未提交 AI 服务商或地址、同步并发数时不修改对应项。"""
    updates = {BITBROWSER_API_URL_ENV: normalize_api_url(body.get("bitbrowser_api_url"))}
    if "ai_provider" in body or "ai_base_url" in body:
        updates |= _ai_updates(raw, body)
    if "sync_concurrency" in body:
        updates[SYNC_CONCURRENCY_ENV] = str(normalize_sync_concurrency(body["sync_concurrency"]))
    write_env(root, updates)
    return current_settings(raw)


def write_env(root: Path, updates: dict) -> None:
    for name, value in updates.items():
        try:
            set_key(root / ".env", name, value, quote_mode="never")
        except OSError as exc:
            raise ValueError(f"写入 .env 失败：{type(exc).__name__}") from exc
        os.environ[name] = value


def feishu_binding_state(root: Path, app_id: str, open_id: str) -> str:
    """none 未绑定；ok 与当前 App ID、本人 OPEN_ID 一致；mismatch 不一致或绑定文件损坏，需重新绑定。"""
    path = binding_path(root)
    if not path.exists():
        return "none"
    try:
        binding = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "mismatch"
    matched = (isinstance(binding, dict) and app_id and open_id
               and binding.get("app_id") == app_id and binding.get("open_id") == open_id)
    return "ok" if matched else "mismatch"


def current_feishu_settings(root: Path, raw) -> dict:
    """凭证只由扫码创建写入：App ID 原样返回，Secret 只回传是否已设置，本人 OPEN_ID 不回传。
    owner 表示当前应用有扫码人记录，可以自动绑定。"""
    app_id, secret, open_id = (os.getenv(name, "").strip() for name in feishu_env_names(raw))
    owner = load_owner(root)
    return {"enabled": feishu_enabled(raw), "app_id": app_id, "app_secret_set": bool(secret),
            "binding": feishu_binding_state(root, app_id, open_id),
            "owner": bool(app_id and owner and owner["app_id"] == app_id)}


def save_feishu_settings(root: Path, raw: dict, body: dict) -> dict:
    """只保存开关；开启前须凭证齐全且绑定与当前 App ID 一致，避免启动消息桥时才报错。"""
    id_env, secret_env, open_id_env = feishu_env_names(raw)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("飞书开关需为开启或关闭")
    if enabled:
        app_id = os.getenv(id_env, "").strip()
        if not app_id or not os.getenv(secret_env, "").strip():
            raise ValueError("开启飞书前需先扫码创建机器人")
        if feishu_binding_state(root, app_id, os.getenv(open_id_env, "").strip()) != "ok":
            raise ValueError("开启飞书前需完成绑定")
    write_env(root, {FEISHU_ENABLED_ENV: "true" if enabled else "false"})
    return current_feishu_settings(root, raw)


def check_bitbrowser(value, client_factory=BitBrowserClient) -> dict:
    """测试地址是否可连；只调用只读分组列表接口，失败不抛错，返回通俗原因供界面显示。"""
    url = normalize_api_url(value)
    try:
        client_factory(url, timeout=5).ping()
    except BitBrowserError as exc:
        return {"reachable": False, "message": plain_failure(exc)}
    return {"reachable": True, "message": "连接成功"}


def check_ai(raw, body: dict) -> dict:
    """用表单里的服务商、密钥、模型名发一句最短的请求；失败不抛错，返回通俗原因。"""
    chosen = _resolve_ai(body, _ai_active(raw))
    cli = chosen["provider"] if chosen["provider"] in local_cli.COMMANDS else ""
    settings = replace(AiSettings.from_config(raw), enabled=True, base_url=chosen["base_url"], api_key=chosen["key"],
                       model=chosen["model"], cli=cli, timeout=local_cli.TIMEOUT if cli else 15.0)
    try:
        ai_client.ping(settings)
    except AiError as exc:
        return {"reachable": False, "message": AI_TEST_FAILURES.get(exc.code, str(exc))}
    return {"reachable": True, "message": "连接成功"}
