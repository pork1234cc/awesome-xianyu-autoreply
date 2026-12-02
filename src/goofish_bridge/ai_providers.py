"""内置的国内 OpenAI 兼容模型服务商；每家的密钥和模型名各存一份在 .env，切换服务商不用重填。

模型名与地址 2026-11-26 按各家官方文档核对，模型下拉之外也可手填。
踩坑：Kimi K3 系列始终思考且默认 reasoning_effort=max，1024 的输出上限会被思考占满；温度固定，文档建议不传。
"""

from __future__ import annotations

from dataclasses import dataclass, field

CUSTOM = "custom"
CUSTOM_URL_ENV = "AI_URL_CUSTOM"


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    base_url: str
    models: tuple[str, ...]
    aliases: tuple[str, ...] = ()
    # 合并进每次请求的参数；drop 里的参数不发送。
    extra: dict = field(default_factory=dict)
    drop: tuple[str, ...] = ()


PROVIDERS = (
    Provider("deepseek", "DeepSeek", "https://api.deepseek.com", ("deepseek-flash", "deepseek-v4-pro"),
             ("https://api.deepseek.com/v1",)),
    Provider("qwen", "通义千问", "https://dashscope.aliyuncs.com/compatible-mode/v1",
             ("qwen3.8-flash", "qwen3.7-plus", "qwen4-max")),
    Provider("doubao", "豆包", "https://ark.cn-beijing.volces.com/api/v3",
             ("doubao-seed-2-1-lite-260915", "doubao-seed-2-0-mini-260428", "doubao-seed-2-1-turbo-260628",
              "doubao-seed-2-1-pro-260915", "doubao-seed-character-260628")),
    Provider("kimi", "Kimi", "https://api.moonshot.cn/v1", ("kimi-k3.1-pro-highspeed", "kimi-k3.1-pro", "kimi-k3"),
             extra={"reasoning_effort": "low"}, drop=("temperature",)),
    Provider("zhipu", "智谱 GLM", "https://open.bigmodel.cn/api/paas/v4",
             ("glm-4.7-flash", "glm-4.5-air", "glm-4.7-flashx", "glm-5.1")),
    Provider("siliconflow", "硅基流动", "https://api.siliconflow.cn/v1",
             ("deepseek-ai/DeepSeek-V4.1-Flash", "zai-org/GLM-5.3-Flash", "Qwen/Qwen3.5-35B-A3B",
              "deepseek-ai/DeepSeek-V4-Pro")),
    Provider("minimax", "MiniMax", "https://api.minimax.cn/v1", ("MiniMax-M3", "MiniMax-M3.1-Flash"),
             ("https://api.minimaxi.com/v1",)),
)
BY_ID = {p.id: p for p in PROVIDERS}


def key_env(provider_id: str) -> str:
    return f"AI_KEY_{provider_id.upper()}"


def model_env(provider_id: str) -> str:
    return f"AI_MODEL_{provider_id.upper()}"


def provider_of(base_url: str) -> str:
    url = (base_url or "").rstrip("/")
    for p in PROVIDERS:
        if url == p.base_url or url in p.aliases:
            return p.id
    return CUSTOM


def adapt(base_url: str, payload: dict) -> dict:
    provider = BY_ID.get(provider_of(base_url))
    if not provider:
        return payload
    return {k: v for k, v in payload.items() if k not in provider.drop} | provider.extra
