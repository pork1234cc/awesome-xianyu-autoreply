"""内置运行参数：不再读取 config.yaml，使用者只在桌面界面操作。

界面可改的项（比特地址、AI 密钥与地址、飞书开关与凭据等）写入数据目录的 .env，读取时 .env 优先于这里；
其余参数固定在程序内，调整需改代码重新打包。Config.load 使用深拷贝，不会改动本对象。
"""

from __future__ import annotations

DEFAULTS = {
    "app": {
        "database": "./bridge.sqlite",
    },
    "feishu": {
        # 默认关闭；界面“系统设置 → 飞书”写入 .env 的 FEISHU_ENABLED，优先于此项。
        "enabled": False,
        "app_id_env": "FEISHU_APP_ID",
        "app_secret_env": "FEISHU_APP_SECRET",
        "allowed_open_id_env": "OPEN_ID",
    },
    "bridge": {
        "reply_mode": "direct_parent_only",
        "write_rpm_per_account": 12,
        "reply_ttl_seconds": 600,
        "auto_retry_unknown_send": False,
    },
    "recovery": {
        # 启动补拉每次最多补的会话数：按最后活跃时间从新到旧，只补“历史消息同步天数”内有新消息的会话。
        "catchup_max_chats": 200,
    },
    "auto_reply": {
        # 同一会话静默多少秒后只回复最新一条消息。
        "quiet_seconds": 5,
        # 人工优先：本人回复过的会话，买家新消息先等这么多秒，期间本人回复则不自动回复。
        "human_wait_seconds": 30,
        # 界面“暂停自动回复”的默认分钟数。
        "manual_pause_minutes": 30,
    },
    "ai": {
        # 开启；.env 未填密钥或模型名时自动禁用 AI，自动回复只用关键词与默认回复。
        "enabled": True,
        # .env 的 AI_BASE_URL（界面设置页写入）优先于这里。
        "base_url": "https://api.deepseek.com",
        "api_key_env": "deepseek_api",
        "model_env": "deepseek_model",
        "timeout_seconds": 30,
        "temperature": 0.6,
        "context_messages": 10,
        "max_reply_chars": 120,
        # 推理模型的思考过程也计入，过小会把回复截断（截断时不发送）。
        "max_tokens": 1024,
        # 每个会话最多由 AI 回应的议价次数；超过后固定回复下面的话术。
        "max_bargain_rounds": 3,
        "bargain_final_reply": "已经是最低价啦，喜欢的话可以直接拍下哦～",
    },
    "bitbrowser": {
        # .env 的 BITBROWSER_API_URL（界面设置页写入）优先于这里。
        "api_url": "http://127.0.0.1:54345",
        # 仅用于尚未绑定窗口 ID 的旧账号按名称定位。
        "group_name": "闲鱼",
    },
}
