# 回复助手架构

## 运行链路

产品形态是单文件桌面程序 `闲鱼工作台.exe`（`launcher.py` 入口），开发者以源码运行；根 src 为唯一业务源码，scripts 为管理与打包工具，docs 为说明。曾经的 Skill 分发（`SKILL.md`、发布清单 `bundle-manifest.json` 及其生成校验脚本、`bridge_control` 的 init/upgrade/install-startup/实例登记）已于 2026-11-25 删除。

`scripts/bridge_control.py` 只保留 start、stop、restart、status、doctor：界面“启动/停止/重启服务”、托盘“停止并退出”都经它执行（打包版用 `--bridge-control` 参数转入）。打包名、窗口、托盘、弹窗、网页标题、左栏及关于页共用 `goofish_bridge.APP_NAME`。服务管理通过启动时的 `sys.executable` 调用本程序，需完全退出后再改名或移动。管理的目录固定为程序目录：打包版是 EXE 所在目录，源码运行是项目根或 `--instance` 指定的项目目录，其他目录拒绝。`lifecycle` 使用 Windows 内核 PID 与创建时间核对进程身份，按数据目录判断状态文件归属；主循环每两秒原子记录心跳、账号状态和子进程身份。管理查询使用十五秒新鲜度阈值，不以数据库遗留 ONLINE 推断运行状态。

`management_probe` 在程序解释器内做只读配置与数据库摘要，管理启动时也通过它统一 .env 优先级；原 CLI 的环境变量优先规则保持不变。

`goofish_bridge.__main__` → `supervisor` → 每账号独立 `account_worker`。

### 运行参数与数据目录（2026-11-25）

- 参数：`goofish_bridge/defaults.py` 的 `DEFAULTS` 是唯一参数来源，不再读取 `config.yaml`（`config.example.yaml`、`.env.example` 已删除）。飞书 `feishu.enabled` 默认关闭；比特浏览器固定启用，没有 `bitbrowser.enabled`；`ai.enabled` 固定开启，未填密钥或模型名时 `AiSettings` 自动禁用 AI，自动回复只用关键词与默认回复；两项都没填视为不使用 AI、不提示，只填了一项才在界面提示缺哪项。界面可改的项（比特地址、同步并发数、AI 地址/密钥/模型、飞书开关与凭据）写入数据目录的 `.env`，读取时进程环境变量 > `.env` > 内置参数。其余参数调整需改 `defaults.py` 重新打包。`Config.load` 深拷贝 `DEFAULTS`，账号取 `accounts/A*/account.json`，再读取 `.env`。旧版 `config.yaml` 的 `accounts` 列表迁移、首次运行生成配置文件的逻辑，以及未使用的 `recovery.history_max_pages_per_chat`、`history_page_size`、`catchup_timeout_seconds_per_account` 均已删除。
- 目录：实例目录（EXE 所在目录或源码项目根）下只有程序和 `data`。`Config.root` 指数据目录 `data`，`Config.instance` 为上一级实例目录，供管理脚本与界面单实例锁使用；所有相对路径相对于数据目录。`data` 下有 `accounts/`、`bridge.sqlite`、`logs/`、`.env`、`monitored_profiles.json`、`bitbrowser_windows_cache.json`、`feishu-binding.json`、`outgoing_images`、`runtime-state.json`、`bridge.lock`、`.management.lock`、`stop.request`。命令行 `--data`（默认 `data`）指定数据目录，替代原 `--config`。
- 消息桥退出时删除 `stop.request`。
- 不做旧布局自动迁移：旧安装换新 EXE 后需手动把旧目录的 `accounts\`、`logs\`、`.env` 搬进 `data\`（`data\` 原有文件保留），`config.yaml` 可删除。

Windows 管理启动使用 `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`，标准输入为空设备，输出重定向到 `data/logs/start.stdout.log` 与 `start.stderr.log`（固定文件名，每次启动覆盖，不再按随机 ID 累积）。不能用 `DETACHED_PROCESS` 代替无窗口标志：本项目虚拟环境启动器在该方式下会创建控制台。生命周期回归通过真实 Windows 进程核查主进程与 spawn 子进程的控制台句柄均为零，并检查启动命令返回后的存活、重复启动和安全停止。

闲鱼入站由 `goofish_adapter` 与 `messages` 解析，经主进程落库后，通过 `feishu_adapter` 转发。本人飞书卡片或引用回复经 `router` 精确定位账号、客户、会话，由 `store` 持久化并排队，再由对应账号进程发送。

## 保留模块

- `account`、`config`、`network`、`bitbrowser_cookie`：账号隔离、身份校验、独立出口、凭据获取和刷新。
- `goofish_cli/core` 与 `static/goofish_js_version_2.js`：会话、签名、Token、协议、限流、风控和异常。
- `messages`、`router`、`store`：消息归一化、固定路由、会话记录、去重、任务生命周期和恢复。
- `account_worker`、`supervisor`、`feishu_adapter`：同连接收发、进程管理、飞书事件和投递。
- `probe_store`、探针命令、测试与启动脚本：协议排障、回归验证和运行支持。

账号、客户及会话由确定性代码和持久化映射选择。发送结果未知时不自动重发。正式业务数据库及其 WAL 不属于可清理缓存。

## 账号网络与客户端声明

账号只通过比特浏览器窗口建立（2026-11-25 起比特浏览器固定启用，`login` 扫码登录与导入 Cookie 已删除）。`run` 在单实例锁内只按本人勾选的窗口 ID（`monitor_selection`，见下文“监控窗口勾选”）逐个查 `/browser/detail` 取名称并确认窗口存在（`BitBrowserClient.profile`），不调用全部分组和窗口列表接口；查不到的窗口（比特返回“没有找到相应数据”）不读凭据、不尝试打开，汇总警告后跳过，单个窗口超时也只跳过该窗口，不让消息桥启动失败。查详情与读凭据一起按同步并发数并行，再按 Cookie `unb` UID 与配置及磁盘绑定去重，补建本地账号；账号编号支持 A1、A2…，不再限制三个。已有账号保留编号、绑定和历史路由，同 UID 多窗口只使用一个来源，同名不同 UID 独立建号。未绑定的同名预留槽位可复用，已有窗口切换 UID 时停止同步，禁止自动改绑。未登录或凭据读取失败的窗口记录警告后跳过，本地已有账号不因窗口缺失而删除。

账号只来自数据目录下各账号 `accounts/A*/account.json`（比特同步写入），配置装载时按编号排序读取，子进程也读取同一份记录。旧版 `config.yaml` 的 `accounts` 列表转存逻辑已于 2026-11-25 删除。凭据沿用原加密保存流程，重复同步时已绑定账号以本次按原 UID 核对过的凭据原子替换（供账号进程启动复用，见下文“启动凭据只读一次”），读取失败则保留原凭据；元数据先原子保存，凭据保存中断时下次同步可继续。绑定窗口 ID 后，凭据、代理和 UA 均按该 ID 直接查 `/browser/detail` 定位（不限分组，不再拉全部分组和窗口列表；比特返回“没有找到相应数据”时提示绑定窗口已删除）；未同步的旧账号仍按 `group_name` 分组内名称定位。`sync-accounts` 可仅同步，使用与运行相同的单实例锁；默认 `run` 只启动勾选窗口对应的已绑定账号，`--accounts` 可显式指定启动范围。当前在启动或显式命令时同步，不在运行中热添加进程。

账号优先按已绑定窗口 ID 唯一定位窗口，旧账号未绑定窗口 ID 时按名称定位，校验其 Cookie UID 与本地绑定相符，从同一窗口 `/browser/detail` 读取代理及 `browserFingerPrint.userAgent`。窗口配置是唯一来源，账号没有手工 `network` / `client` 配置，也不读取代理环境变量。只有明确 `proxyType=noproxy` 才直连；支持自定义 HTTP、HTTPS、SOCKS5 和认证，动态提取、全局代理、SSH、缺失字段或读取失败均拒绝，不用旧地址猜测。Cookie 和运行配置在 load_session 时一次获取，避免入口与 Worker 构造重复刷新。

`NetworkProfile` 只有直连（`direct`）和比特窗口给出的代理地址（`proxy` + `proxy_url`）两种；按环境变量名取代理（`proxy_url_env`、`GOOFISH_A*_PROXY_URL`）已于 2026-11-25 删除。HTTP Session 和 WebSocket 连接工厂共用同一个 NetworkProfile，监听、收发、历史查询及重连不另选出口；窗口修改在重启账号进程后生效。SOCKS5 统一为 socks5h，由代理解析目标域名；代理失败不回退直连。飞书固定直连（原 `feishu.network` 配置与“飞书仅支持直连”检查已删除）。PySocks 和 python-socks 分别服务于 HTTP 与 WebSocket；websockets 限定 15.x，锁定 15.0.1，特殊字符认证通过隔离连接子类解码，不修改第三方模块全局函数，保持 HTTPS 代理及目标 WSS 的 TLS 验证。

HTTP 请求头、WebSocket 握手和 IM 注册共用一个 ClientProfile，Client Hints 和 IM 附加版本信息由 UA 派生。UA 取自比特窗口，窗口缺少明确 UA 时报错，提示先保存窗口指纹配置。程序只读比特代理和指纹字段，不改写窗口配置，不自动轮换代理或指纹。

`device.json` 是程序自身的稳定 IM 设备 ID，按账号路径显式读取，并同时用于 Token 获取和 IM 注册。已有 ID 不因代理、UA 或 Cookie 更新而重建；不导入、覆盖为比特设备指纹。从比特窗口读取的仅为 Cookie 记录，不包含完整浏览器指纹、localStorage 或浏览器网络栈。统一客户端声明不等于复制浏览器设备环境，也不保证平台风控结果。

## 程序直连的平台接口（2026-11-26）

程序自己签名发出（不经比特窗口页面）的平台请求只有下表这些。新增前先对照本表并经本人批准；会随买家数或消息量增长的调用不得加入。

| 接口 | 用途 | 频率 |
|---|---|---|
| `mtop.taobao.idlemessage.pc.login.token` | 消息长连接令牌 | 每次连接、重连与认证恢复 |
| `mtop.taobao.idlemessage.pc.loginuser.get` | 保活 | 每账号每 10 分钟 |
| `mtop.taobao.idlemessage.pc.session.sync` | 补充会话列表 | 每账号启动或重连成功后，每轮发现最多一次 |
| 图片上传（`media.upload_image`） | 回复图片 | 只在发图片时 |
| `mtop.taobao.idle.logistic.consign.dummy` | 无需物流发货 | 本人手动点击时 |
| `mtop.idle.web.user.page.head`（`self=true`） | 本店头像与闲鱼昵称 | 没查过或超过 30 天，启动后一次 |

商品列表与详情由比特窗口页面自己发出请求，程序只截取回包（见“商品信息”）；会话列表、历史与发送走消息长连接，均不在此列。

2026-11-26 用户电脑：启动后每 2 秒查一个买家个人主页（每账号最多 50 个），约 25 秒后 A1、A2 返回 `FAIL_SYS_USER_VALIDATE`；头像调用包在 `guard.watch` 里，写入账号熔断 10 分钟，随后自动回复因熔断失败、账号进入风控暂停，10 分钟内重启也直接暂停。已去掉买家头像；本店头像失败（含风控）只记日志，不写熔断。

## IM 长连接同步位置

每个账号独立维护连接。注册成功后在原连接发送 `/r/SyncStatus/getState`，请求体为 `[{"topic":"sync"}]`。收到匹配请求标识的成功回包后，检查同步主题和 `pts`，将完整的 `body` 作为 `/r/SyncStatus/ackDiff` 的唯一参数。保留服务端的时间、序号和扩展字段。注册成功、同步确认成功、收到 `/s/vulcan` 三项齐备，账号才首次上线。

闲鱼网页版 0.0.177 的消息脚本在 `body.syncExtraType.type` 为数字 1 或 2 时重新查询并确认位置。工作台在 `/s/sync` 和 `/s/sync_failover` 上识别这两种指令。连接建立时主动查询一次，之后只响应明确指令。普通空帧、心跳、输入状态和每条聊天消息都不会触发额外查询。查询期间的重复指令合并，确认期间再次收到指令最多追加一轮，持续异常则退出连接并按原策略退避。

读帧、处理业务推送、同步位置各自运行。只有读帧任务读取 WebSocket，按请求标识分发回包。业务推送仍在持久化后回包。同步位置接口不更改本地会话历史检查点，不触发已读操作。位置无效、超时或普通拒绝交给重连处理，401 走认证恢复，403 走风控暂停。日志记录同步指令类型和确认结果，不记录位置原文。

## 会话保活与认证恢复（2026-11-11）

账号连接就绪后，每十分钟调用已有的登录保活接口；WebSocket 的十五秒空心跳只维护消息连接，不能替代接口会话保活。保活、历史会话发现、图片上传和凭据更新共用账号内 HTTP 锁，避免同一 requests Session 并发改写 Cookie。

认证失败先进入 `AUTH_REFRESHING`，不立即通知本人重新登录。每账号十分钟内最多尝试两次，后续尝试间隔五秒；短暂 ONLINE 不清空尝试次数，防止注册成功后立即失败造成无限刷新。旧 IM 连接退出、旧发送结果落定后，才从原绑定比特窗口续登并强制获取新 accessToken，再进入正常连接与有界补拉。回复失败或结果未知只保留原任务结果，不因恢复认证重发。

续登只连接原绑定窗口的原浏览器上下文，新建临时页面访问 `/bought`；若出现记忆登录入口，仅使用“快速进入”。操作前后核对 Cookie UID，出现其他 UID 立即停用，不改绑、不覆盖该账号凭据。新 Cookie 加密保存前备份旧文件，运行中只更新 Cookie，保留原设备 ID、代理、UA、限流与熔断状态。已打开的用户窗口及原页面不关闭；本次打开的无头窗口正常退出并通过 Local API 核对关闭。缺少记忆登录、验证码或恢复耗尽后才提示本人检查原窗口。

`FAIL_SYS_ILLEGAL_ACCESS`（`mtop` 归入 `RiskControlError`，2026-11-24）、明确风控错误直接暂停；身份或配置校验失败进入 STOPPED，不当作可续登错误。通用浏览器自动刷新仍关闭，避免加载其他账号。恢复失败提示为“消息接口认证恢复失败，自动重试，间隔逐步延长到 1 小时；若一直失败，请检查原比特窗口是否需要登录或验证”。进入 AUTH_REQUIRED 后不再永久停住：按同一流程（原窗口续登、必要时“快速进入”）重试，本人处理好原窗口后无需重启消息桥（2026-11-21）。2026-11-25 起重试间隔逐轮加长（`AUTH_RETRY_DELAYS`：10、20、40 分钟，之后固定每 60 分钟），每轮清空恢复计数后只续登一次（`recover_auth(limit=1)`）；首次失效仍按十分钟内最多两次。轮数只在上次上线（ONLINE）后稳定满 `AUTH_RECOVERY_WINDOW`（10 分钟）时清零，恢复后很快又失效（含上线前失效）继续加长。原因：比特对窗口打开次数有限制，原先每 10 分钟续登两次，一直失败时单账号一天可打开约 240～290 次，现约 25 次。风控与身份校验失败仍不重试。日志只记录异常类型和白名单错误码，不记录原始返回、Cookie、地址或聊天内容。

## 自动回复

2026-11-20 起改为自动回复为主：关键词（商品 > 账号 > 全局）→ AI（DeepSeek）→ 默认回复，配合本地网页与 pywebview 桌面窗口；飞书保留为可选。模型只生成正文，不选择或改写账号、客户和会话目标；自动回复与人工回复同样经过身份校验、固定路由、持久化队列和限流。

### 规则引擎（P1，2026-11-20）

`reply_rules` 为纯函数模块，不访问网络或数据库：校验关键词（换行、中英文逗号、顿号或竖线分隔，忽略大小写去重，单条最多 20 个、每个最长 50 字符）、规则范围和回复内容（最长 2000 字符）。匹配方式分为 `contains`（包含，忽略大小写）与 `exact`（精确，忽略首尾空白和常见标点）；打招呼类规则使用精确匹配，避免“你好，能便宜点吗”被问候语抢答。优先级为商品规则 > 账号规则 > 全局规则，同范围内命中关键词越长越优先，再按创建时间。商品规则可限定账号，未知商品时不生效；入站消息的商品 ID 提取在 P3 补齐。回复支持 `{买家昵称}`、`{账号名称}` 变量，以 `######` 拆为多条；关键词规则回复为空表示命中但不回复，默认回复不允许为空。

`store` 新增 `keyword_rules`、`default_replies`（每个范围目标一条，可设每会话只回复一次）和 `default_reply_records`。只新增独立表，`user_version` 保持 4，旧版本仍可打开同一数据库。`seed_common_rules`（2026-11-25 起改为启动时自动执行的 `ensure_builtin_rules`，见文末）仅在两类规则都为空时写入常见咨询模板（问候、是否有货、怎么买、发货、运费、快递、面交、细节图、售后及一条全局默认回复）；模板不承诺具体时效、价格或售后条款。P1 只提供存储和匹配，尚未接入消息链路。

### AI 客户端（P2a，2026-11-20）

`ai_client` 以同步 requests 调用 OpenAI 兼容 `/chat/completions`（服务商见下文“内置服务商”），由主进程线程池执行，不阻塞收发循环，不新增依赖。参数取内置的 `ai` 段（`defaults.py`，2026-11-25 前读 `config.yaml`），密钥和模型名从 `.env` 的 `deepseek_api`、`deepseek_model` 读取；`ai.enabled` 固定开启，缺失时自动禁用 AI，不阻止消息桥启动；两项都缺视为不使用 AI、不提示，只缺一项时提示缺“密钥”或“模型名”（不含变量名和值）。模型请求设置 `trust_env=False` 独立直连，不继承系统代理或任何闲鱼账号的 Cookie、代理和身份。

意图按关键词分为议价与默认两类，以便确定性地统计轮数。每个会话议价前三次调用模型，提示词禁止答应降价、报出低于标价的价格或承诺折扣；第四次起不调用模型，直接返回 `bargain_final_reply`。轮数由调用方传入并持久化（P3）。上下文只取最近 `context_messages` 条，商品摘要截断至 1500 字符。

输出去除首尾引号和空白；空回复、超过 `max_reply_chars`、含微信/QQ/电话或七位以上数字时拒绝发送。请求的 `max_tokens` 默认 1024（`ai.max_tokens`，256～8192）：推理模型的思考过程也计入该上限，2026-11-20 真机测试中旧上限 240 曾把议价回复截成“价格”二字；`finish_reason` 为 `length` 时记 TRUNCATED，不发送半句话。错误码为 DISABLED、TIMEOUT、NETWORK、AUTH、QUOTA、RATE_LIMIT、SERVER、BAD_REQUEST、BAD_RESPONSE、TRUNCATED、EMPTY、TOO_LONG、UNSAFE_CONTACT，消息不含密钥或响应原文。2026-11-20 使用虚构买家问题真实调用一次，密钥与模型可用。

### 本机模型 CLI（2026-12-24）

打开“系统设置 → AI 模型”或点“重新检测”时，页面单独请求 `GET /api/settings/local-clis`。接口沿用本地鉴权，在请求线程执行（`STORE_FREE_ROUTES`），返回 `clis` 数组，每项包含名称 `name`、命令 `command` 和布尔值 `detected`。不接收自定义命令和路径，不返回安装路径。

`local_cli.find` 检查 PATH 中的绝对目录和常见安装目录（用户的 `.local/bin`、Codex 独立版和桌面版、Windows npm 与 agy 目录）。只查找 Codex（`codex`）、Claude Code（`claude`）和 Antigravity CLI（`agy`），避免把编辑器入口 `antigravity` 当作模型命令。检测不启动子进程、不检查登录或模型可用性，不写配置。重新检测保留尚未保存的表单内容。

`GET /api/settings` 的 `ai_providers` 包含带 `cli: true` 的本机选项。服务商下拉按检测结果启用选项。手动选择后，`POST /api/settings/test-ai` 只对当前表单发一句测试，`POST /api/settings` 保存后生效。两者都使用 `ai_provider`（codex、claude、agy）与可选的 `ai_model`，忽略密钥和接口地址。两者均重新检查命令是否存在。模型名限 100 个字符，留空表示不传 `--model`。选择“不使用 AI”（`ai_provider=off`）可以停用 AI，无需删除任何保存的配置。

`.env` 的 `AI_LOCAL_CLI` 缺失或为空沿用 API 逻辑，`off` 停用 AI，其余只接受上述三个命令。每个 CLI 的模型名独立存于 `AI_MODEL_CODEX`、`AI_MODEL_CLAUDE`、`AI_MODEL_AGY`。切至本机保留原接口整套参数，CLI 调用不带接口密钥。服务通过 `AiSettingsReloader` 热更新；已开始的请求沿用原设置。

`ai_client.complete` 为测试、自动回复和知识库整理的共同入口。CLI 不提供应用的按需查阅工具，自动回复按已有的整份知识库模式组装消息，仍执行议价上限、正文长度和联系方式检查；知识库整理沿用分批、JSON 校验和人工采纳。**本机 CLI 可能上传聊天、商品资料和知识库到服务商云端，使用登录账号额度，并按工具自身策略保留历史。** CLI 失败时不尝试其他服务商，自动回复按原规则走默认回复，知识库整理提示错误。每进程最多并发两次，测试和回复限 90 秒，整理每批 120 秒。

调用使用独立临时工作目录、环境变量白名单、固定参数和标准输入，错误提示不回显原始输出。只处理最终成功的文字结果。建议使用最新版并先点“测试”验证，旧版本可能缺少以下参数。不支持时不降低权限重试。

- [Codex](https://developers.openai.com/codex/noninteractive/) 使用 `exec --json`、临时会话、只读沙箱，忽略用户配置，关闭命令、插件、应用、搜索等工具。留空模型时使用 CLI 内置默认值，依赖自定义配置的登录方式可能无法使用。
- [Claude Code](https://code.claude.com/docs/en/cli-reference) 使用 `-p --output-format json`，禁用工具、用户钩子、会话保存与外部 MCP 配置。
- [Antigravity](https://antigravity.google/docs/cli/headless/) 使用单条 `stream-json` 输入和独立服务，通过[会话权限](https://antigravity.google/docs/permissions/?tab=cli)拒绝命令、文件、URL 和 MCP 操作。

### 店铺知识库（2026-11-26）

用户要求：用一份本地文档存全店通用的知识（发货、快递、退换、常见问题等），AI 回复时参考；全部账号共用一份；不必每次都带上全文，按需读取。

- 文件：数据目录的 `知识库.md`（`knowledge.KNOWLEDGE_FILE`），本人用任意编辑器修改。界面左侧“知识库”页的“打开”（2026-11-26 起从设置页 AI 模型移到知识库页，设置页不再有入口）调用 `POST /api/knowledge/open`（`STORE_FREE_ROUTES`），不存在时先写入模板 `knowledge.TEMPLATE`（只有 `<!-- -->` 写法说明，解析时去掉注释，AI 读到的仍为空），再用记事本打开（`web_api.open_file` 固定 `notepad.exe`：.md 的默认程序常被关联到 VS Code 等开发工具，2026-11-26 用户要求）。发布包不带此文件。读取兼容 UTF-8、带 BOM 的 UTF-8 和 GBK；超过 `MAX_CHARS`（2 万字）截断并记警告。
- 导入（2026-11-26 用户要求，格式与合并方式由用户选定）：“知识库 → 导入”选 .md、.txt 或 .docx，`app.js` 以原始字节（`application/octet-stream`，文件名放查询参数 `name`）上传 `POST /api/knowledge/import`，请求层与图片上传共用 `_raw_upload`，上限 `MAX_IMPORT_BYTES`（10 MiB，超过不读请求体并断开）。`knowledge.import_file` 只接受这三种扩展名；文本按 UTF-8（含 BOM）/ GBK 解码；Word 用标准库 zipfile + ElementTree 解析 `word/document.xml`，不新增依赖：样式表里内部名为 `heading N` / `Title` 或带大纲级别的段落样式转为对应级别的 `#` 标题（中文版 Word 的样式 ID 是“1”“2”，所以按名称而不是 ID 判断），段落自身的大纲级别优先，带编号的正文段落转为“- ”，表格每行各格以“ | ”连接，内容控件里的段落也取出，图片忽略；单个 XML 解压后超过 30 MiB 拒绝。内容开头没有标题时以文件名作标题，避免并入原知识库的最后一段。没有可用文字、追加后超过 `MAX_CHARS` 时拒绝，原文件不动；否则先把原文件复制到数据目录 `backups/知识库-年月日-时分秒.md`，再把内容追加到末尾（UTF-8 写回），返回导入段数，界面提示“已导入 N 段”。2026-11-26 用本机 Word 生成的 .docx（标题 1、标题 2、项目符号、表格）实测转换正确。
- 切段：按 Markdown 标题（1～6 级）切段，子标题拼上父标题（如“退换 / 质量问题”），只有标题没有正文的段丢弃。第一个标题之前的内容和标题以“（常驻）”结尾的段为常驻段。
- 加载：`KnowledgeLoader` 由 `supervisor.build_auto_replier` 创建并交给 `AutoReplier`，每次调用 AI 前 `current()` 比较文件修改时间，变化才重读，保存后下一条回复即生效，不用重启服务；文件不存在为空知识库；读取失败沿用上次内容并记警告（不记录修改时间，下次再试）。日志记“知识库已加载：N 段，M 字”。
- 提示词：店铺知识放在规则之后、商品信息之前（各会话相同的前缀更长，接口前缀缓存更易命中），注明“与商品信息不一致时以商品信息为准”；规则第 2 条改为依据店铺知识、商品信息和聊天记录回答。知识库为空时提示词与原来相同。
- 整份 / 按需：全文不超过 `FULL_LOAD_CHARS`（3000 字）时整份带上，只调用一次模型。超过时只带常驻段和其余段的标题目录，请求附带工具 `read_knowledge(titles)`（`tool_choice: auto`）；模型调用后按标题取段（先完全相同，再互相包含，常驻段不计），全部调用合计最多 `MAX_READ_SECTIONS`（3）段，每个工具调用都返回一条结果（没找到时为“目录里没有这些段落”），原样带回模型的工具调用（含推理模型的 `reasoning_content`），第二次请求 `tool_choice: none`，只查一轮。第二次仍无正文按 EMPTY 处理并回退默认回复。模型不调用工具时直接用第一次的回答。
- 退回：带工具的请求（第一次或第二次）返回 HTTP 400 时视为接口或模型不支持工具调用，记入 `ai_client._NO_TOOLS`（按接口地址与模型名，本进程有效），改为整份带上知识库重试一次，之后同一地址与模型直接整份带上；其他错误码照常抛出，不重试。
- 日志：AI 读过段落时记“AI 查阅知识库：标题、标题”（`AiReply.knowledge_read`），用于区分答错是因为没读到还是读到了没答好。
- 2026-11-26 用 `deepseek-flash` 和虚构知识库（约 3800 字，走按需读取）实测：“多久能到手？我在杭州”读“发货”段（标题里没有“到手”二字），“可以开发票吗”读“发票”段，“在吗”不读直接回答，三条回复均符合知识库内容。

### 知识库待补充：半自动越用越全（2026-11-26）

用户要求：知识库与商品资料“越用越全”，做成半自动——程序收集、AI 整理、本人确认后才写入；手动点“整理”才调用 AI；入口为左侧新增的“知识库”页（导航在“商品资料”与“回复记录”之间），页头“打开 / 导入 / 整理”，下方“待补充”列表。

- 收集（`Store.kb_candidates(since, until)`，只读）：① 没答上：`auto_reply_log.decision='ai'` 且发出的回复含 `KB_UNANSWERED_MARKS`（“确认一下”“确认下”“稍后回复”“核实一下”）的买家消息；AI 失败转默认回复的不算（多为网络或配置问题，不是知识缺口）。② 人工回答：`reply_tasks` 中来源 local / feishu、已被服务端接受的文字回复，以及 `app_replies` 的文字回复（图片、系统提示除外），配上同会话回复前 30 分钟内买家最后一条文字消息（一条相关子查询，不逐条查询），同一问题的多条回复合并。商品 ID 取消息的 itemId，没有时取会话商品。按时间取最近 `KB_MAX_CANDIDATES`（150）条。
- 时间窗：`runtime_flags.kb_harvest_at` 记上次整理时间，首次取最近 30 天（`web_api.KB_FIRST_WINDOW`）；没有材料时不调用 AI，只前移时间；AI 失败时不前移，下次重来。
- 整理（`kb_harvest.organize`）：材料、现有知识库全文、相关商品信息（`auto_reply.item_context`，含闲鱼描述）、已有待审与已忽略的问题一起交给模型，`response_format: json_object`、温度 0.2、超时 120 秒、`max_tokens` 8192，输出 `{"suggestions": [{target, item_id, question, answer, asked, conflict}]}`。提示词要求合并同义问题并计次、去个人信息、不收打招呼/闲聊/订单进度/一次性情况/个别让价/站外联系方式、已覆盖的不收、矛盾时标 conflict、只和商品有关的归 item。分批：每批 `BATCH_SIZE`（30）条，前面批次整理出的问题加入后续批次的“已有问题”；推理模型的思考过程也计入输出上限，某批被截断（finish_reason=length）时对半拆开重试，拆到不超过 `MIN_SPLIT`（4）条仍截断才报错。2026-11-26 实测 77 条一次整理被截断后加的分批，分批后 3 批共 137 秒，整理出 8 条。
- 校验（`parse_suggestions`）：归属只能是 knowledge / item，item 的商品 ID 必须出现在材料里，否则改为 knowledge；问题为空丢弃；答案含站外联系方式（`ai_client.CONTACT_PATTERN`）时清空由本人重填；每批最多 50 条。
- 存储：新表 `kb_suggestions`（target、item_id、question、answer、asked、conflict、state = pending / adopted / ignored）。写入时与待审建议问题完全相同（同归属）的合并：次数相加，原答案为空时用新答案。
- 采纳（`POST /api/knowledge/adopt`，问题与答案以界面上改过的为准，答案为空拒绝）：知识库建议经 `knowledge.add_faq` 加到“# 常见问题”段末尾（按标题层级找段尾，没有该段就在文件末尾新建），写入前备份；商品建议经 `Store.append_item_note` 以“问：…\n答：…”追加到该商品资料末尾（没有资料则新建，超过 2000 字拒绝）。忽略（`POST /api/knowledge/ignore`）后整理时告诉 AI 不再提出。整理与采纳在请求线程执行（`STORE_FREE_ROUTES`），读写数据库的步骤经 `Api._run` 交给数据库线程。
- 界面：列表列为问题、答案（可编辑文本框）、写入（知识库 / 商品：标题）、次数、操作（采纳、忽略），有冲突时答案下方显示“与现有内容不一致”及说明；按次数排序，页内分页（`ui_prefs.json` 的 `kbPageSize`）。页面不随 3 秒轮询刷新；改过的答案记回数据，采纳或忽略某一行只在本地移除该行，不冲掉其他行正在改的答案。

### 商品信息：本地商品资料库（P6，2026-11-20）

原 P2b 曾由账号进程用自身 requests 会话调用 `mtop.taobao.idle.pc.detail` 拉取商品详情。2026-11-20 A3 真机测试中该调用 6 秒内返回 `FAIL_SYS_USER_VALIDATE`，账号进入风控暂停（同一接口由真实浏览器页面发起时正常）。已整体移除 `item_info` 模块、账号进程 `item` 命令、主进程转发与 `item_summaries` 缓存；旧版账号进程若发送 `item` 事件，主进程按未知事件拒绝。**自动回复不得新增程序直连的 mtop 业务接口调用。**现有直连调用与批准的例外见“程序直连的平台接口”。

AI 所需商品信息只来自本地 `item_notes`（商品 ID 主键、可选标题与所属账号、价格 `price`、资料不超过 2000 字符），调度器按消息 itemId 或会话商品读取，以“标题：…”“价格：¥…”加资料文本（空项省略）放入提示词；没有记录时为空，AI 对具体问题回答“确认后回复”。价格只存数字（`store.PRICE`：最多 9 位整数、两位小数），资料可空，价格与资料至少填一项。资料可手填，也可用“同步商品”写入（见下）。

商品列表（2026-11-25）：商品资料页只有一个“商品列表”（主图 / ID / 标题 / 价格 / 资料 / 账号 / 更新时间），`GET /api/items` 一次返回全部记录，页面内分页，每页 10 / 20 / 50 条（数据目录 `ui_prefs.json` 的 `itemPageSize`，默认 10）。原“待补资料”（`seen_items`）与“忽略”（`ignored_items` 表、`POST /api/items/ignore`）已删除。本人决定不做旧库升级：`item_notes` 建表语句直接含 `price` 列，旧库需删除重建。

商品 ID 筛选（2026-12-28）：`renderItems` 先在全部商品中按 `item_id` 字符串包含关系筛选，再按匹配结果计数和分页。输入或清空时回到第一页，忽略首尾空白，空值显示全部商品。筛选不额外请求接口。

回复记录分页（2026-11-25）：`GET /api/decisions?limit=200` 仍一次取最近 200 条，页面内分页，每页 10 / 20 / 50 条（数据目录 `ui_prefs.json` 的 `decisionPageSize`，默认 10，与商品列表分开记）。3 秒刷新只在数据变化时重绘并保持当前页；删除后总数变少时停在仍存在的最后一页，改每页条数回到第 1 页。列为时间、账号、买家、消息、处理、操作（2026-11-25 起不单列“说明”）：处理列用 `decisionText` 把决策与原因合成一句，与会话聊天记录一致。

同步商品（2026-11-25）：商品资料页页头多选账号（复选框下拉，数据目录 `ui_prefs.json` 的 `syncAccounts`，从未选过时全选），点“同步商品”后界面按顺序逐个调用单账号接口 `POST /api/items/sync`（`item_sync.sync_account_items`），不并发（每个账号都要开关一次比特窗口，并发易致比特接口超时）；单个失败只计入汇总，不中断其余账号。账号每次从数据目录 `accounts/A*/account.json` 现读，按其 `bitbrowser_profile_id` 只调用 `/browser/pids` 与 `/browser/open`，不拉比特全部窗口列表。窗口已由本人打开时经 CDP 在其唯一上下文新开临时标签页，读完只关该标签页；窗口未打开（或是本程序残留的无头窗口）时以 `--headless` 打开，读完 `Browser.close` 并经比特关闭。打开前核对上下文 `unb` 与账号 `expected_uid`，不一致即停止。临时页访问 `https://www.goofish.com/personal`（右上角账号名链接的目标，“宝贝”默认显示在售），**列表数据取自页面自身发起的 `mtop.idle.web.xyh.item.list` 响应，不直连闲鱼业务接口**；`nextPage` 为真时滚到底部让页面加载下一页（最多 50 页，首屏等 20 秒、下一页等 10 秒）。只取 `itemStatus=0` 的卡片，取 `id`、`title`、`priceInfo.price`（列表显示价；带“2人小刀价”标签时是小刀价，详情页一口价可能更高，2026-11-25 A3 实测列表 8.91、详情 9.90；本人决定只存数字，不保存标签）。当时不读取描述（本人决定；2026-11-26 改为读取，见下“闲鱼描述”）。入库 `Store.sync_listed_items`：写入标题（截断到 100 字）、价格与所属账号，资料不动，新商品资料为空；三项都没变的不计入“更新”。比特访问在请求线程执行（`STORE_FREE_ROUTES`），入库再交给数据库线程。下架或卖出的商品不删除已有资料。2026-11-25 A3（比特窗口 45，本人已打开）实测 6 个在售商品约 2.3 秒；窗口未打开的无头路径仅有单元测试覆盖。

商品主图（2026-12-27）随“同步商品”获取。优先读在售卡片的图片字段，缺图时按商品 ID 匹配当前列表页的商品链接图片，也可从本次读取描述的详情响应补齐。仍缺图时沿用上次同步地址。不会为了主图多打开详情页。下载只访问公开的 `https://*.alicdn.com` 图片，不带账号凭据，不跟随重定向。单图最多 10 MiB、2500 万像素，拒绝单边仅 1 像素的占位图。等比例缩至最长边不超过 800 像素，小图不放大，按质量 85 编成 WebP。

- 文件位于数据目录的 `item_images/<商品ID>.webp`。地址未变且本地文件可解码时跳过下载。新图先写临时文件，成功后再替换。下载或写入失败保留旧图，下次同步重试。下架或售出后保留已缓存图片供历史会话使用。
- 旧库自动给 `item_pics` 追加 `sync_pic`（最新同步地址）、`cached_url`（本地文件对应的来源地址）和 `cache_version`（成功写入的版本）。聊天主图仍使用 `pic_url`，聊天时间戳独立更新。图片下载在请求线程执行，同步请求串行处理。
- `POST /api/items/sync` 额外返回本次缓存成功数 `images_saved`、失败数 `images_failed` 和缺少地址数 `images_missing`。主图失败不影响其他商品资料同步。商品资料列表和订单接口通过 `pic`、`sync_pic`、`cache_version` 提供可用的图片信息。

闲鱼描述（2026-11-26 用户要求，读取间隔由用户定）：读完商品列表后，在同一临时标签页逐个打开商品详情页 `https://www.goofish.com/item?id=…`，只监听页面自己发出的 `mtop.taobao.idle.pc.detail` 响应，取 `data.itemDO.desc`（2026-11-26 A3 实测字段，纯文本），截断到 2000 字。只读需要的商品（`item_sync.needs_description`）：新商品、标题（按入库的 100 字截断比较）或价格变了的商品、还没读过描述的商品；同步前由数据库线程取 `Store.item_sync_state()` 传入。每次打开详情页前随机等待 5～8 秒（`DETAIL_INTERVAL`），单次最多 20 个（`MAX_DESCRIPTIONS`），其余下次同步再读。详情返回失败（如验证、登录失效）、20 秒内没有详情响应或页面打不开时立即停止读描述，已读到的照常入库，商品列表不受影响；接口返回 `description_left`（剩余数）与 `description_error`（停止原因），界面在同步结果提示中显示。描述存 `item_notes.description`，读取时间存 `description_at`（0 表示没读过；描述为空也记时间，不再重读），旧库启动时自动补列；本人保存资料不改这两列。AI 的商品信息为“标题、价格、闲鱼描述：…、补充资料：…（本人资料，没有描述时不加前缀）”，商品信息上限由 1500 字放宽到 4200 字（`ai_client.MAX_ITEM_CHARS`）。商品资料编辑框显示只读的“闲鱼描述”（没有时隐藏）。2026-11-26 A3 实跑：6 个在售商品全部读到描述（281～497 字），用时 48 秒，未触发拦截；再次同步不重读。

### 自动回复持久化（P3a，2026-11-20）

`messages` 为实时推送和历史消息补充 `item_id`。优先读 `reminderUrl` 的 `itemId` 参数及扩展、`bizTag`、`extJson` 的 `itemId`，过滤全零占位值。扩展缺失时从卡片字段和闲鱼商品直链（goofish.com/item、fleamarket://item）取唯一商品 ID，不打开短链接，不猜测纯文字编号。卡片标题限 200 字，主图按会话主图规则校验。2026-11-21 核对正式库：消息自身很少带商品 ID（实时推送 331 条仅 1 条），主要来源改为会话激活事件，见下。

会话商品（2026-11-21）：买家从商品页进入聊天时，闲鱼推送会话激活事件（`sessionId` + `operation.sessionInfo`），商品 ID 与标题稳定出现在 `sessionInfo.extensions.itemId` / `itemTitle`（诊断记录 36 次，内外两层 sessionId 一致）。`messages.session_item` 只接受纯数字 ID、且内层 sessionId 与外层一致；账号进程照常补拉该会话，并发出可靠事件 `session_item`，主进程以 `Store.set_chat_item` 写入 `chat_state.item_id` 与追加列 `item_title`（截断 200 字）。同一来源的消息补拉后可补写商品 ID、标题和主图。会话以 `chat_state.item_at` 比较商品时间，消息用发送时间，会话激活用本机时间。换商品时清空旧标题。仅从分享识别的商品标记 `item_shared`，可用于会话展示和商品规则，不能代替订单商品预填或自动发送发货说明。测试模式只过滤消息入库，商品记录照常写入。

`store` 以追加列和独立表实现，`user_version` 保持 4：`inbox_messages.item_id`、`reply_tasks.source`（默认 feishu，自动回复为 auto）与 `reply_tasks.inbox_message_id`；`chat_state` 保存会话商品（会话激活事件或最近携带商品 ID 的消息，取较晚者）与闲鱼商品标题、议价次数和人工接管截止时间；`auto_reply_log` 以入站消息 ID 为主键，每条消息只决策一次。自动任务的 `feishu_reply_message_id` 存 `auto:<入站ID>:<分段序号>` 作为幂等键，避免重建带 NOT NULL 约束的旧表。

合并连发由数据库驱动：`pending_auto_replies` 只取实时消息（`offline=0`），以及发送于账号接入（`monitor_start`）后且在 5 分钟内的补拉消息（轻量通知只能按 ID 补拉正文，这类新消息带 `offline=1`）；同一账号、会话和客户只保留最新一条，较早消息记为 SUPERSEDED；最新消息静默 5 秒后返回；超过 5 分钟未决策记为 STALE，因此补拉历史和重启前的积压不会自动回复。`enqueue_auto_reply` 在同一事务内再次检查接管与更新消息，分段按顺序入队并沿用现有限流和发送队列；默认回复同时写入每会话一次记录，议价次数取较大值。飞书人工回复成功入队即把该会话标记为人工优先（P6f）。`chat_context` 合并买家消息与服务端已接受的我方文字回复。排序时实时买家消息用本机收到时间、补拉历史用服务器时间，我方回复用本机创建时间：2026-11-20 真机测得本机时钟比闲鱼服务器快约 29 秒，全按服务器时间会把我方回复错位到下一条买家消息之后。

### 自动回复调度（P3b，2026-11-20）

`AutoReplier.tick` 在主进程轮询中执行：先收取已完成的 AI 结果入队，再处理 `pending_auto_replies` 返回的各会话最新消息。仅 `text`、`text_or_summary` 且不是卡片或图片摘要的消息参与回复，其余记 UNSUPPORTED_TYPE；会话处于接管时直接记 PAUSED，不调用模型。顺序为关键词（会话商品取消息 itemId，缺失时沿用会话记录）→ AI → 默认回复。AI 通过注入的线程池执行，同时最多 5 条在途，上下文排除当前消息本身；AI 未启用或失败（AiError 码及线程内任意异常）回退默认回复，记录 `AI_<码>`，默认回复缺失或已按每会话一次用过则记 `NO_REPLY:<原因>`。AI 运行期间买家发来新消息时，旧结果在入队事务中记为 SUPERSEDED，只回复新消息。

商品信息直接读取本地商品资料库，不等待、不发起网络请求。日志只记录决策类型、原因和入队条数，不记录聊天内容。

### 系统提示、防循环与上下文窗口（P6e，2026-11-20）

真机重测时，我方回复提到价格后闲鱼会以**买家 UID** 推送 `[不想宝贝被砍价?设置不砍价回复  ]`，类型与普通文本相同；它含“砍价”被当作议价消息回复，回复后又触发同一提示，形成循环（2 条买家消息引出 7 条自动回复）。修复：

- `messages.is_notice`：整条被方括号包住（1～200 字）的内容视为系统提示、卡片摘要或纯表情。`pending_auto_replies` 直接记 SYSTEM_NOTICE，不顶替同会话买家消息；入队事务的“更新消息”检查与 `chat_context` 都排除它（SQLite 注册同名函数）。
- 防循环兜底（P6f 按用户要求调整）：同一会话 10 分钟内**同一内容**已自动回复 8 次，再出现只把该条记 LOOP_GUARD 跳过，不暂停会话；内容不同不限次数。未识别的系统推送通常内容相同，最多多回 8 条即停。
- AI 上下文只取最近 30 分钟（`auto_reply.CONTEXT_WINDOW`），提示词要求只回复买家最后一条，避免重复回答早已处理过的问题。

### 人工优先（P6f，2026-11-20）

用户要求：人工接管后不再整段暂停，而是“1 分钟没人回就由 AI 接手”。`chat_state` 追加 `manual_at`、`manual_reason` 两列（旧库自动补列）。闲鱼 App（`takeover` 事件）、飞书、本地界面的人工回复都调用 `_manual_locked` 记录最近一次人工回复时间。之后该会话买家消息的静默期由 5 秒改为 `auto_reply.human_wait_seconds`（默认 30 秒，2026-11-24 由 60 秒调整；须小于 300 秒的超时判定）；消息之后已有人工回复的记 HUMAN_REPLIED，入队事务内再查一次，防止 AI 生成期间本人已回复。人工优先没有期限，界面“恢复自动回复”同时清除。界面“暂停自动回复”仍是彻底暂停（`paused_until`，默认 `manual_pause_minutes`），到期或恢复前一律记 PAUSED。

### 飞书可选（P5，2026-11-20）

开关为 `feishu.enabled`（`config.feishu_enabled`，非布尔值拒绝加载；2026-11-24 起 `.env` 的 `FEISHU_ENABLED` 优先，见下节；2026-11-25 起不再读 `config.yaml`，内置默认关闭）。关闭时：

- 主进程 `start_feishu` 返回 None，不建立飞书连接、不投递队列；运行状态写入 `feishu_enabled: false`（旧状态文件按开启处理）。
- `Store(feishu_enabled=False)` 跳过全部 `feishu_outbox` 写入（通知、客户卡片、提醒、图片、回执），避免无人投递时无限堆积；`feishu_cards` 仍按会话一行保存，供自动回复和本地回复关联。
- 重新开启后（2026-11-24 修复）：会话卡片已存在但从未排过建卡任务（飞书关闭期间只存本地）时，新消息补建完整客户卡片（含关闭期间的对话），而不是排一条永远等不到原卡片的提醒。排过建卡任务的（含失败、结果未知）仍走原路径：失败由 `recover` 重建，未知不重发。`recover` 同时修复旧版本已卡住的提醒：按会话补建卡片，提醒记为 SUPPRESSED（已并入卡片），卡住的客户图片在卡片建好后照常发出。
- 实例探针与 `doctor` 不再检查 lark-oapi、飞书凭据和绑定；`bridge_control` 在账号全部在线时即判定 RUNNING。
- `bind-feishu`、`probe-feishu`、`feishu-test-message` 提示“飞书已关闭”并返回 2；桌面界面概览显示“已关闭”。
- 客户卡片带会话商品（2026-12-18 用户要求，只带标题和价格，不上传主图）：`Store._card_payload` 按卡片会话的 `chat_state.item_id` 取标题（商品资料 > 会话闲鱼标题 > `item_pics` 标题）与价格（只取商品资料，未同步或未手填的没有价格），在“账号 · 客户”下加一行“商品：标题 · ¥价格”，缺项不显示。会话激活事件常晚于首条消息到达：`set_chat_item` 或消息带来的商品 ID 有变化时，`_refresh_chat_cards_locked` 改写该会话未发出的卡片任务，已发出的卡片排一次原地更新；商品资料改动不主动刷新，等下次卡片更新带上。新消息提醒文字不变。

### 设置页飞书分区（2026-11-24）

用户要求开关与配置在界面填写。开关写 `.env` 的 `FEISHU_ENABLED`（`true`/`false`），优先于内置的 `feishu.enabled`（默认关闭）；留空沿用内置值，其他值加载即报错。`Config.load` 在读取 `.env` 之后校验开关。

- 设置接口 `GET/POST /api/settings/feishu`（`local_settings.current_feishu_settings` / `save_feishu_settings`）：App ID 原样返回，Secret 只回传是否已设置，本人 OPEN_ID 不回传；绑定状态 `none` / `ok`（与当前 App ID、OPEN_ID 一致）/ `mismatch`；`owner` 表示当前应用有扫码人记录。2026-11-26 起凭证只由扫码创建写入，保存只处理开关（提交的 App ID、Secret 忽略）。开启前须凭证齐全且绑定为 `ok`，否则拒绝且不写文件。保存后同步界面进程 `Store.feishu_enabled`，关闭后界面操作不再写飞书投递队列；消息桥按启动时的值运行，重启后生效。
- 自动绑定（2026-11-26 用户要求只走全自动流程，取代验证码绑定与“确认绑定”“解除绑定”；`feishu_bind.FeishuBinder`，`/api/feishu/bind` 查询、`/start`、`/cancel`）：扫码创建成功后由 `on_created` 自动开始，也可点“开始绑定”重试。须有与当前 App ID 一致的扫码人记录 `data/feishu-owner.json`（`{app_id, open_id}`，open_id 按应用区分，所以不复用 `.env` 的 OPEN_ID）。后台线程经 `feishu_adapter.wait_owner_message` 建立一次长连接（`receive_until`），连上后另起线程用 `send_text_direct`（直连 REST，不经 SDK 的模块替换）让机器人按 open_id 私聊本人“请回复任意内容”；只接受扫码人发来的私聊消息（`owner_candidate`，任意消息类型，仍经 `operator_identity` 校验应用、租户、私聊和用户发送者），从中取得 tenant_key 与 chat_id。收到后旧绑定改名备份为 `data/feishu-binding-时间.json.bak`，写绑定文件和 `.env` 的 OPEN_ID，再回复“绑定成功”。主动私聊失败时 `prompted=false`，界面改为提示本人先发消息。查询企业信息取 tenant_key 需 `tenant:tenant:readonly`，扫码应用默认没有（实测 99991672），所以仍须本人发一条消息。等待 10 分钟。
- 消息桥运行且使用飞书时（运行状态 `feishu_enabled`，旧状态按开启）不能开始绑定：两个长连接会分走同一条事件。扫码后自动开始遇到这种情况记为出错，停止服务后点“开始绑定”。同一时间只有一个绑定会话，等待期间可取消（`stop` 每 0.5 秒检查）。超时、连接中断、凭据错误（SDK `ClientException` / `ServerException` 的代码与说明）分别提示，不显示其他异常正文。
- 手动配置的旧应用没有扫码人记录：已绑定的照常使用；需要重新绑定时只能重新扫码。
- 扫码创建（2026-11-26 用户要求：用户不用自己去开放平台建应用、复制凭证）：`feishu_register.FeishuRegistrar`，`/api/feishu/register` 查询、`/start`、`/cancel`。后台线程调用 SDK `lark_oapi.scene.registration.register_app`（OAuth 设备授权，`archetype=PersonalAgent`），预填名称“闲鱼消息助手”（`app_preset`，用户在创建页可改，机器人名即应用名）；SDK 内部用全局 `requests`，替换为直连 Session。二维码由 `segno` 生成带白底的 SVG，状态 `starting` / `waiting`（含 `qr`、剩余秒数）/ `done` / `error`；成功后旧绑定改名备份，把 App ID、Secret 写入 `.env`，扫码人 open_id（SDK 返回的 `user_info`）写入 `feishu-owner.json`，再自动开始绑定；Secret 不回传界面，缺少扫码人信息时报错不写凭证。飞书开启时拒绝开始；取消或被新会话取代后即使 SDK 返回结果也不写凭证。拒绝授权、二维码过期、平台错误、网络错误分别提示。实测（lark-oapi 1.6.8）：扫码创建的应用已带机器人能力、消息与 `im:resource` 权限、长连接 `im.message.receive_v1` 与 `card.action.trigger`，无需发布版本即可收发；二维码有效期以接口返回为准（实测 3600 秒）。1.6.8 没有文档中的 `addons`、`app_id` 参数。
- 命令行 `bind-feishu` 保留原方式（预先填写 OPEN_ID，输入完整 chat_id 确认）。
- 与自动回复互斥（2026-11-24 用户要求：在家自动回复、外出飞书，只开一种）：`POST /api/settings/feishu` 保存为开启时关闭全部账号自动回复（`set_auto_reply_enabled("", False)`，返回 `auto_reply_disabled`）；`POST /api/auto-reply` 开启时若飞书开着，写 `.env` 的 `FEISHU_ENABLED=false` 并同步界面进程 `Store.feishu_enabled`（返回 `feishu_disabled`），消息桥重启后断开。先改自动回复再关飞书，账号不存在时报错且不动飞书。关闭任一方不会打开另一方。概览在开关已关但飞书仍在线时显示“已关闭（重启后断开）”。曾考虑把成功的自动回复推送到飞书，用户改为互斥后取消。

### 飞书商品发布表（2026-12-28）

保留现有机器人模板和消息绑定流程。项目锁定的飞书 SDK 1.6.8 不接受增量权限参数，`feishu_register._table_qr` 按新版注册协议在扫码地址上附加 `bitable:app`。扫码保存应用和扫码人后自动启动建表，和本人消息绑定互相独立。旧机器人由用户点“新建数据表”开始建表。建表和读取商品均不依赖推送开关，不改变自动回复、账号监控或商品资料库。

`ProductTable._account` 读取当前应用的 App ID 和 App Secret，优先给该应用的扫码人授予编辑权限。没有对应扫码记录时，沿用设置页的 `feishu_binding_state` 校验本人绑定。绑定记录中的 App ID 和 OPEN_ID 必须与当前配置一致，否则停止建表。建表不会补写扫码人或更改消息绑定。应用缺少多维表格权限时，提示在原应用开通权限并发布版本。

应用新建「闲鱼工作台」多维表格，只给上述编辑人授权，不开放链接、不转移所有权、不删除原始空白表。多维表格、授权及数据表创建后分步保存本机加密进度。重试优先复用已保存的表标识，尚无标识时按「商品发布」精确匹配，已知表丢失或本地文件损坏时停止。初次创建多维表格若网络中断且未收到标识，需核实结果后再手动重试。补字段只增加缺列，回读检查列名和类型，不改已有字段的类型、选项、格式或任何记录。

字段定义在 `product_table.SPEC`。商品名称是索引列，单行对应一件商品。附件仅展示名称和数量。服务为可空多选，发货时限互斥，发货设置为单选，宝贝所在地为搜索文本。规格为文本，发布状态为单选。旧表缺少这两列仍可读取，预览只查询现有字段。新表和手动补齐后回读全部字段。实际服务资格、地点和类目仍需卖家工作台核实。

建表、补字段和打开原表集中在「系统设置 → 飞书推送」底部。左侧「商品发布」默认沿用当前会话账号，点击店铺单选，复选框增减店铺，标题可全选或取消。预览单独保留选择，不影响会话。店铺切换时立即清空旧结果，连续选择合并为一次请求，丢弃晚到的旧响应。状态轮询不会定时刷新飞书。

`monitor_selection.bound_window_seqs` 沿用监控窗口列表和本机账号的比特窗口 ID 绑定。有缓存时只读缓存，缓存缺失时尝试拉取比特列表。无绑定、窗口失效、序号重复或缺失时中止，不猜测店铺。更新比特窗口后在「监控窗口」刷新列表。多个店铺共同读取一次飞书表，按序号精确匹配，只保留发布状态为空或待发布的商品。缺少状态列时按空白处理。

商品发布页只读取待发布列表，不请求队列预演。每店数量、间隔（秒）、并发窗口数、无头模式偏好默认分别为 1、30、3、关闭，统一存为 `ui_prefs.json` 的 `publishSettings`，列表分页存为 `productPageSize`。修改这些偏好不会重新读取飞书或改变商品顺序。

本地接口保留对旧版预演请求的支持。仅当请求带有 `settings` 时，`product_table.preview_queue` 按勾选顺序将有合格商品的店铺分批，每批最多占用指定数量的窗口。每店按飞书返回顺序取前若干件合格商品，待检查商品不占名额。各店从本批零秒开始，店内第 n 件的间隔累计为 (n − 1) × 每店间隔。零间隔仍保持店内顺序。预演不计上传耗时，不打开比特窗口，不提交到闲鱼，也不改飞书记录。

本地接口沿用桌面令牌及 Host 校验。建表在独立线程执行，读取在 HTTP 请求线程执行，不占用数据库线程。

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/feishu/products` | 只读本机状态，返回是否可打开和最近错误。 |
| `POST /api/feishu/products/ensure` | 旧应用初始化或补齐缺列。拒绝并发建表和扫码期间的请求。 |
| `POST /api/feishu/products/open` | 使用本机保存的飞书地址在系统浏览器打开表格，不接受外部传入的地址。 |
| `POST /api/feishu/products/preview` | 商品发布页传非空、有序且不重复的 `account_keys`，返回 `windows` 映射和 `rows`。预演时另传 `settings`（`quantity`、`interval`、`parallel`、`headless`），重新读取并返回 `plan`，每项含行下标、批次、店内顺序和累计间隔秒数。保留旧版空对象请求的全表检查，空账号列表会报错。 |

### 进程接入（P3c，2026-11-20）

`config.yaml` 新增 `auto_reply` 段（`enabled` 默认关闭、`quiet_seconds`、`manual_pause_minutes`）。关闭时不创建调度器，消息桥保持原有人工回复行为；开启时启动阶段校验 AI 配置（`ai.enabled` 为真但缺密钥或模型名直接拒绝启动），在规则库为空时写入常见咨询模板。（后续已改：`auto_reply.enabled` 由界面按账号开关取代，见 P4a；2026-11-25 起参数内置于 `defaults.py`，缺密钥或模型名时自动禁用 AI，不再拒绝启动，见“运行参数与数据目录”。）主循环每秒执行一次 `AutoReplier.tick`，AI 使用独立三线程池；数据库或校验异常只记录类型，不中断人工链路。退出时取消未完成的 AI 请求，对应消息未决策，重启后五分钟内仍可处理。

账号进程新增 `takeover` 事件（原 `item` 拉取命令已于 P6 移除）。发送前登记“会话+正文”（图片登记为 `[图片]`），120 秒内收到本账号相同内容的实时推送视为回显并消耗记录，推送截断的长文本按前缀匹配；其余本账号实时推送上报 `takeover`（2026-11-21 起附带源消息 ID 与正文），主进程以 `Store.record_app_reply` 把该会话标记为人工优先（见下），并把正文按源消息 ID 去重写入新表 `app_replies`（截断 2000 字）：界面聊天记录显示为“闲鱼 App 人工回复”，AI 上下文按我方发言计入（系统提示除外）。旧版账号进程只带 cid 的 `takeover` 仍只标记人工优先。历史补拉不触发接管；2026-11-23 起补拉到的本账号文字/图片消息（图片记为 `[图片]`，卡片与系统消息除外）由账号进程上报 `history_reply` 事件，主进程以 `Store.record_history_reply` 写入 `app_replies`：`created_at` 取消息时间，与补拉的买家消息按时间交替显示为一问一答；不标人工优先；`reply_tasks.server_message_id` 已有的（本程序发出的回复）跳过以免重复；超出同步天数的不入库。因此接入前和消息桥停止期间在 App 发的回复，下次补拉该会话时会补录。闲鱼是否回推本程序消息和 App 消息以真机为准。2026-11-25 起本人图片也显示原图：`history_reply` 对图片附带 `image_url`（`messages._image_url` 校验的单张 `img.alicdn.com` 地址），写入 `app_replies.image_url`（新增列，旧记录不回填）；实时推送只有 `[图片]` 摘要的本人非回显消息，在上报 `takeover` 的同时按源消息 ID 补拉该会话历史，取到地址后对已有同源记录补写（只补空值）。本程序发出图片的回显不补拉，本人发的卡片也不补拉。`chat_transcript` 中带地址的 App 回复 `message_type` 为 `image`，界面与客户图片同样显示 CDN 图片（alt 为“我方图片”），右键复制/另存沿用 `/api/chat-image`。

### 桌面界面数据接口（P4a，2026-11-20）

桌面界面为独立进程，经 `Store` 方法读写同一 SQLite（WAL，连接默认等待锁 5 秒），不再是主进程独占写入；可写入规则、会话接管状态、会话备注、本地人工回复与运行开关等，消息收发与回复任务状态仍由消息桥主进程推进。`list_chats` 返回各会话最近一条可信买家消息及会话备注、接管状态、会话商品和最近决策（预览文字与时间取会话最新一条消息，不分买家卖家，见“会话列表”）；`chat_transcript` 合并买家消息（含决策）与全部来源的我方回复任务；`enqueue_local_reply` 只允许回复已有可信买家消息的会话，来源记为 local，幂等键为 `local:<任务ID>`，入队即暂停该会话自动回复。`runtime_flags` 保存全部或单账号的自动回复暂停开关，调度器每次决策前及收取 AI 结果时读取，暂停期间消息记 GLOBAL_PAUSED 或 ACCOUNT_PAUSED，已生成的 AI 结果丢弃且不回退默认回复。

`web_api` 使用标准库 `ThreadingHTTPServer` 多线程处理请求，只监听 127.0.0.1。Store（SQLite 连接）只在一个专用线程内创建和使用，读写数据库的接口经 `Api.store_runner` 排队交给该线程串行执行；只访问比特浏览器的慢接口（`STORE_FREE_ROUTES`：测试连接、窗口列表、保存勾选）直接在请求线程并发执行，比特响应慢时不再卡住会话列表和状态轮询。静态页面不需令牌；`/api/*` 必须携带 `X-Token`（每次启动随机生成，常量时间比较），所有请求校验 Host 为 `127.0.0.1:端口` 或 `localhost:端口`，防止 DNS 重绑定；POST 只接受 64 KiB 内的 JSON 对象。页面响应带 `Content-Security-Policy: default-src 'self'`，所有响应禁止缓存且不输出访问日志。接口覆盖运行状态（不含密钥）、启停消息桥、会话列表与详情、本地人工回复、会话暂停与恢复、按账号自动回复开关（`runtime_flags.auto_reply_on:{账号}`，默认关闭，账号为空表示一键开关当前全部账号；调度器每次决策前读取，旧版 `auto_reply_paused:*` 不再读取，原 `config.yaml` 的 `auto_reply.enabled` 废弃）、关键词与默认回复维护及决策记录。启停通过后台线程调用 `scripts/bridge_control.py`，同一时间只允许一个操作，结果供界面轮询。

### 桌面窗口（P4b/P4c，2026-11-20）

`python -m goofish_bridge desktop` 在后台线程启动 `web_api`（随机端口），以 `http://127.0.0.1:端口/#token=令牌` 打开 pywebview 窗口（Windows 使用 WebView2）；`--browser` 改用系统浏览器。令牌只放在地址片段中，不随请求发送到服务端日志。依赖 `pywebview>=5.3`（锁定 6.2.1）。

托盘（2026-11-25 用户要求）：窗口模式点 × 不退出，`TrayWindow.on_closing` 取消关闭并隐藏窗口，界面服务与消息桥继续运行；托盘图标用 `pystray`（锁定 0.19.5，图标取 `static/app.ico` 的 64 像素版本），左键单击或双击、菜单“打开界面”显示窗口（最小化时同时还原），菜单“停止并退出”在后台线程用 `BridgeControl` 停止消息桥，结果为 STOPPED / ALREADY_STOPPED 时调用 `exit_ui` 真正关闭，否则显示窗口并弹出原因、界面保持打开。`exit_ui` 先置位 `_exiting` 放行关闭事件再销毁窗口。`--browser` 模式不建托盘。

单实例：`desktop.claim_instance(根目录)` 按根目录路径哈希建命名事件与互斥锁（`Local\xianyu_auto_reply_ui_*`），已有界面时向其事件发信号后返回 False，已有界面的 `watch_show_requests` 线程收到后显示窗口。双击 EXE 时 `launcher.run_desktop` 先检查，已有界面就只唤醒。不按进程名 taskkill 残留进程，而消息桥与界面是同一个 EXE，会误杀消息桥。

页面由 `static/index.html`、`app.js`、`app.css` 组成（CSP 禁止内联脚本），全部文本经 `textContent` 写入。（2026-11-24 起改为账号栏 + 会话工作台布局，概览页与顶栏已取消，见文末“桌面界面重构”；以下为当时的页面说明，各功能逻辑不变。）概览页显示消息桥状态与启停、账号状态（含“删除”按钮，见下）、按账号自动回复开关（顶部开关一键全部开启或关闭，部分开启时半选）、AI 与发送队列；会话页显示会话列表、聊天记录（买家消息附决策，我方回复附来源与发送状态；双方图片显示缩略图，悬停放大、点击固定，见文末“聊天图片预览”）、暂停或恢复接管和人工回复；规则页维护关键词规则与默认回复（2026-11-25 起合并为一张表，内置规则启动时自动写入，见文末），删除需两次点击确认；商品资料页维护 `item_notes`，并列出会话中出现但尚未填写资料的商品（`seen_items`，取自 `chat_state`，含尚未发消息的会话，显示闲鱼标题），可一键预填商品 ID、账号与标题；会话页带商品 ID 时显示商品标题并提供“商品资料”按钮直接编辑；记录页显示最近决策。状态每 3 秒刷新，会话与记录页同步刷新，规则页不自动刷新以免打断编辑。非 `/api/` 的未知路径直接返回 404。客户图片（2026-11-21）：`inbox_messages` 追加列 `image_url`，首次入库或历史补拉补正文时写入（已由 `messages._image_url` 限定为 https://img.alicdn.com），与飞书开关无关；旧库加列时从 `feishu_outbox` 的 CUSTOMER_IMAGE 记录补回。页面 CSP 只额外放行 `img-src https://img.alicdn.com`，图片不带 Referer（已核对 CDN 无需 Referer 即返回 200）。卡片正文（2026-11-21）：部分卡片带原始 `<a ...>` 标签，`messages.strip_markup` 在提取展示字段时去掉标签、保留链接文字；旧库已存的卡片在 `chat_transcript` 与 `list_chats` 中经同名 SQLite 函数清理后显示（仅 message_type=card，买家文字不处理）。正式库 20 条“[卡片消息]”均为 9～10 月旧数据，11 月起卡片都已补到正文，不再补拉；界面对其注明“未取到正文，请到闲鱼查看”。未读会话（2026-11-21）：`chat_state` 追加列 `read_at`，界面点开会话或正在前台查看时调用 `POST /api/chats/read`（`Store.mark_chat_read`，只前移）；`list_chats` 返回 `unread`（`read_at` 与 `runtime_flags.unread_since` 中较晚者之后，有非系统提示的买家消息），未读排在最前，界面以底色、左边红线和“新消息”标签标出。`unread_since` 在首次启用时写入，此前的旧会话视为已读。2026-11-20 用模拟数据库和无头 Edge 截图核对四个页面及规则校验提示。

## 裁剪范围

移除商品管理、搜索、分类、地址、独立图片上传命令、MCP、插件、技能安装、宣传素材及上游发布工作流。保留认证、消息诊断和全部消息桥基础设施。图片回复专用上传由 `goofish_bridge.media` 提供。

## 聊天商品卡片（2026-12-28）

实测闲鱼商品分享的实时摘要可能为 `[链接]` 加截断标题，`reminderUrl` 中的 `itemId` 却属于会话原商品。收到这种摘要时保留原文，不采用该编号，也不按标题猜测。账号进程把会话和源消息编号加入原有补拉队列。补拉到的类型 7 消息以 `itemCard.item.itemId` 为准，同一条气泡补齐标题、价格与主图。普通活动链接没有商品依据时保持原有展示。本人发送的分享摘要按同会话和标题前缀识别回显。

聊天输入框旁的「发送商品」只发送手动选中的商品，不提交文字或图片草稿。选品时固定账号、会话和买家，发送前再次核对当前会话。每个账号成功同步在售列表时，在同一事务内刷新该账号的 `item_notes.listed` 标记。上次有、本次没有的商品保留资料，退出选品列表。旧库升级和新增手填资料默认为未确认在售，需同步后才能发送。列表和价格取本地记录，上下架或调价后应先同步。

| 本地接口 | 行为 |
| --- | --- |
| `GET /api/share-items?account=…` | 返回当前账号可选的商品编号、标题、价格、主图和缓存版本。弹窗按标题或编号筛选，可用原有 `POST /api/items/sync` 刷新。 |
| `POST /api/reply-item` | 接受 `account`、`cid`、`customer` 和 `item_id`。后端从本账号在售列表重新取商品，校验可信会话后返回 `task_id`，沿用人工优先、排队、过期和回执处理。 |
| `GET /api/transcript` | 商品消息附带 `item_card`，含 `item_id`、`title`、`price`、`pic` 和可用的主图缓存信息。 |
| `POST /api/items/open` | 接受 `account`、`item_id` 和可选的 `target`。默认 `bitbrowser`，右键可指定 `system`。仅使用非全零的 1～20 位数字编号拼接固定闲鱼详情地址。 |

发送任务用 `source=local`、`message_type=item`。依据闲鱼网页版 IM 0.0.177 的发送宝贝格式，将 `itemCard.item` 中的 `itemId`、`title`、`price`、`mainPic` 和 `itemCard.itemTip` 封装为类型 7 的消息，复用现有发送连接。发货说明、店铺资料和本地文件路径不进入卡片。模拟测试覆盖出站帧与回执，买家真机展示和跳转仍需测试账号验证。

`inbox_messages`、`reply_tasks`、`app_replies` 各追加 `item_card` 列保存消息快照。实时摘要按源消息编号补全，原生分享正文优先于摘要中的会话商品。服务端消息编号用于去除本人消息回显。缺失字段按消息自己的商品编号批量补齐。只有普通文字、订单或会话商品编号时维持原有展示。商品分享不触发自动回复，不挤掉买家问题，也不能单独用于选择发货说明。

打开商品由请求线程执行。比特模式按具体账号读取绑定窗口，核对窗口登录的闲鱼 UID 后新建可见标签页。后台无头窗口、未登录和身份不符都提示处理，不静默切换账号。系统浏览器由本人在右键菜单明确选择。两种方式都保留工作台当前会话。

## 图片回复（2026-09-20）

飞书只接收绑定本人的私聊 `image` 消息，以 `parent_id` 固定定位原账号、客户、会话，不使用 `root_id` 兜底。`reply_tasks` schema 升级到 4，新增 `message_type`（旧任务默认 text）和 `image_key`；保留原飞书消息 ID 作为幂等身份，卡片文字提交继续走原路径。

账号 Worker 在原串行发送任务中调用 `media.prepare_image`，通过线程执行网络和图片验证，避免阻塞 WebSocket 接收。飞书凭据通过固定直连接口换取 tenant token，再按消息 ID 和 image key 流式下载，图片只驻留内存。PNG、JPEG（包含 .jpg/.jpeg）按实际内容校验，限制静态单帧、10 MiB、2500 万像素，不主动重编码。随后使用目标账号 Session 向闲鱼上传，继承账号 Cookie、代理和 UA，检查响应状态、图片 URL 和尺寸，再通过原 IM 连接发送 `custom.type=2` / `contentType=2` 图片消息。

下载、上传在任务领取后完成，后续文字不会越过正在处理的图片任务。上传完成后重新检查过期、连接及风控。图片准备失败为 FAILED，发送请求后的超时为 UNKNOWN；进程中断的 DISPATCHING 任务仍保守恢复为 UNKNOWN，不自动重发。图片资源标识持久化，二进制及上传地址只在本次任务内存中，不创建媒体磁盘缓存。已排队且尚未领取的任务重启后可以重新下载；领取后的任务需要人工核对，不宣称跨崩溃断点续传。

图片异常回执显示经过媒体模块脱敏的失败原因。2026-09-20 安全重启后，用户确认图片发送测试成功；未分别报告全部格式、大小边界及多图场景的真机结果。自动测试模拟外部接口。仅返回服务端接受不等于买家实际收到。

## 客户图片转发到飞书（2026-09-22）

闲鱼实时轻量推送中的 `[图片]` 只有摘要，账号 Worker 先按原路径保存摘要并提醒，再按会话和源消息 ID 补拉历史。真实历史样本为 `contentType=101` 的 custom 包装，base64 负载中 `contentType=2`，`image.pics` 含图片 URL 和尺寸；仅接受单张、HTTPS `img.alicdn.com` 地址。历史记录与摘要使用同一源消息 ID，数据库对已有摘要补齐 `message_type=image`，并以入站消息 ID 创建唯一图片投递任务；不重复创建客户卡片或文字提醒。

图片任务在原客户卡片建立后领取。发送线程从固定图片 CDN 流式下载，拒绝重定向，限制 10 MiB，并按实际内容验证静态 PNG/JPEG/WebP 和 2500 万像素；闲鱼 CDN 返回的静态 WebP 在内存中转为 JPEG，带透明通道时转为 PNG。飞书先上传图片取得 `image_key`，再作为图片消息直接回复原客户卡片；该飞书消息 ID 关联原入站消息，直接引用图片也能回到冻结的闲鱼账号、客户和会话。图片下载或上传失败保留原 `[图片]` 文字提醒，图片任务记为失败并向本人发送原因；图片消息请求结果不确定时保留 UNKNOWN，提醒人工核对，不自动重发。图片字节只驻留内存，URL 保存在已有投递队列中供崩溃恢复。飞书应用需要 `im:resource` 图片资源权限；实测缺少该权限时上传接口返回 `99991672`。

比特 Cookie 读取先解析响应，再检查关键字段、H5 Token 一分钟有效余量及同名冲突。实时接口为空（包括 cookies/list 包装的空集合）、不完整、过期、冲突或读取失败时，查询原绑定窗口状态；窗口仍在运行则通过 CDP 整组读取闲鱼 Cookie，最多读取五次、间隔一秒，等待页面自行完成加载，不导航、新建页面或关闭用户窗口。读取前再次检查运行状态，停止或无法确认时终止；仍无有效凭据时报告获取失败，不据此认定浏览器退出登录。UID 校验在读取后照常执行。

残留无头窗口（2026-11-23）：临时无头打开（`open_headless`，启动参数带 `--headless`）后在 `finally` 关闭，但账号进程在读取中途被终止（停止或重启消息桥时主进程等 20 秒后强制结束），或比特排队打开、我方已放弃后才真正打开时，窗口会残留；原逻辑把运行中的窗口一律当作本人窗口只读不关，残留因此一直保留。现按 `/browser/pids` 返回的进程号读取启动参数（`lifecycle.process_command_line`，Windows `NtQueryInformationProcess`，不启动子进程），带 `--headless` 的视为本程序残留（`BitBrowserClient._leftover_headless`）：`cookies` 读取或“快速进入”后关闭，读取失败也关闭；`refresh_cookies` 直接接管该窗口续登后关闭。读不到启动参数时按本人窗口处理，不关闭。本方案只保证残留在下次读取时被清理，不阻止其产生。

实时接口、同步快照、CDP 读取及无头刷新统一保留 partitionKey 并筛选：优先闲鱼顶层站点 https://goofish.com 分区中的同名字段，其余字段使用非分区 Cookie；排除其他站点分区。仍有同名冲突则拒绝，不按顺序或令牌到期时间拼接签名字段。确认窗口已关闭且实时接口正常返回时，可以使用有效快照，否则临时打开原窗口读取。2026-11-11 按用户要求补充：实时 Cookie 接口报未连接或读取失败，但 Local API 明确确认原窗口已关闭时，也临时无头打开该绑定窗口，获取有效 Cookie 后正常关闭；打开或读取失败仍执行关闭清理，不使用旧快照替代该次读取。窗口状态无法确认时保留错误，不打开或关闭窗口；原本已打开的用户窗口继续保留。读取后的账号 UID 校验保持生效。2026-11-23：启动与同步读取也复用续登（`_renew_context`）——已打开窗口 CDP 读取仍缺字段或令牌过期（`StaleCookieError`，常见于掉线后停在登录弹窗）时，在原窗口新开临时页访问 `/bought` 并只点“快速进入”，只关临时页；已关闭窗口临时无头打开后同样续登再关闭，替换原先只访问首页被动等待的做法。续登后最多再等 15 秒令牌下发。`cookies(profile_id, expected_uid)`：已绑定账号（`account_context`、同步中已绑定的窗口）前后核对原 UID；同步发现的未绑定窗口只要求 UID 唯一。“快速进入”不可用或需要验证时转为 `BitBrowserError`，同步跳过该窗口并在日志写明原因，不中断启动。

## 订单与系统卡片文字展示（2026-10-03）

实时卡片、订单状态、系统摘要及空摘要沿原会话补拉历史，使用可信源消息 ID 对齐正文。历史解析兼容直接内容和 custom base64 JSON 包装；从白名单展示字段提取标题、正文、描述、商品名称及状态文字，支持指定卡片容器内的 JSON 字符串。有界遍历限制八层、二百节点、四千字符，并去除重复文字，不展示原始协议、凭据、路由参数或执行卡片动作。这里的 card 是文字展示类型，不将未知类型编号解释为某种交易状态；没有可读正文时保留 detailNotice、searchableContent、reminderContent 等摘要，不猜测金额、状态码或订单业务规则。

同源摘要补齐时，仅允许原账号、会话、发送者和路由校验状态一致的记录更新。原入站记录与会话中的对应文字更新，不新增源消息；会话内新增入站记录标识用于精确替换，发送给飞书的展示数据会移除该内部标识。旧会话没有标识时只替换唯一匹配的客户摘要。尚未投递的卡片或提醒更新正文；已投递、发送中或结果未知的摘要只创建一次独立正文提醒，不重发旧投递，也不自动刷新现有输入卡片。正文提醒继续引用原客户卡片，保持原固定回复路由。

缺少可信会话或客户的系统消息在异常通知中显示可读文字，不能作为回复入口。历史是否补齐以查询实际返回的源消息为准，不能用已收到轻量摘要来认定正文已找到。指定源消息早于最新会话水位时仍解析该条；入库继续遵守原监控开始时间。

2026-10-03 实际历史核对已确认：系统 contentType=28 的正文位于 dxCard.item.main.exContent，说明可位于 descInfo.firstLineText；订单相关 contentType=25/26 同样使用 dxCard.item.main.exContent，含 title、subTitle 或 desc；系统提示 contentType=14 使用 tip.tip。解析按标题、正文、说明顺序展示，忽略颜色、点击参数、升级链接与模板配置。A3 正式库三条拍下/付款摘要全部匹配到历史正文；这些证据限定于本轮观察到的格式，不代表所有闲鱼卡片均已支持，也不将数字类型码作为订单状态机。

## 手动同意退款（2026-12-28）

选中单个店铺后点击“店铺退款”，即使消息桥停止也可以用已绑定的比特窗口查询。卖家会话的“查看退款”限定所选的退款中订单，买家不显示该入口。会话轮询不查退款，不会触发退款操作。沿用本地 HTTP 令牌和 Host 校验，两个请求都在请求线程运行，与商品同步、打开商品共用比特窗口锁。

- `POST /api/refunds` 接收 `account` 和可选的 `order_id`。核对数据库 UID、窗口绑定和实时登录身份，使用临时标签读取闲鱼官方卖家退款管理页自身返回的列表。只展示首页，`more` 表示还有后续记录。结果 `refunds` 只给符合仅退款、待处理、平台允许同意且二次确认信息一致的申请发放一次性 `confirmation`，店铺再次查询或超过五分钟失效。
- `POST /api/refunds/agree` 接收 `account`、`order_id`、`refund_id`、`amount`（元，两位小数字符串）、`confirmation` 和布尔值 `confirmed=true`。消费预览凭据，在可见比特窗口的独立标签打开指定详情。再次校验卖家、订单、商品、退款单、申请原因、金额、处理状态与平台按钮。在确认框核对显示的金额。操作通过闲鱼页面完成，程序不直连退款接口，不接收前端传入的目标网址或平台动作。
- 支付宝核验出现时返回 `VERIFY`，本人在原窗口操作后点击“刷新”查询。普通确认最多点击一次，仅重新读取到同一卖家、同一订单和退款单的成功状态才返回 `DONE`。结果不明返回 `UNKNOWN`。上述三种结果在本次工作台运行期间都禁止再次发起该申请，不自动重试。退款状态以闲鱼为准，不写入模拟的会话订单卡片。退货退款、平台介入等不匹配流程留在闲鱼处理。

## 手动无需物流发货（2026-11-22）

只做手动发货，不自动发货、不发图片；发货图片由本人另行发送。

订单号识别（只记录）：`messages._order_id` 只对卡片消息（`kind=card`）有界遍历链接字段，取 `orderId=`、`bizOrderId=` 或 `order_detail` / `order-detail` 链接的 `id`，并读取扩展字段 `reminderUrl`；只接受 6～25 位数字，同一卡片出现多个不同订单号时不识别，买家手打文字不识别。`messages.session_order` 读取会话激活事件 `operation.sessionInfo.extensions.orderId`（2026-09 探针库已见该路径），与 `session_item` 共用会话 ID 校验。账号进程发出可靠事件 `session_order`，主进程写入 `chat_orders`（账号 + UID + 订单号唯一，重复出现只刷新时间）。2026-11-22 测试订单的付款卡片显示“我已付款，等待你发货 / 去发货”，但该卡片在上线前已入库，原始链接结构尚未在本账号实测，首次真实识别结果待下次付款核对；识别不到时界面可手填。

发货：界面 `POST /api/ship` 写入 `shipments`（每个订单一行，状态 QUEUED → DISPATCHING → DONE / FAILED / UNKNOWN / RISK）。进行中或已发货的订单拒绝重复提交，失败、未知、风控后本人可重新提交。主进程在账号 ONLINE 时每账号同一时间只派发一条，经账号通道下发 `consign` 命令；账号进程校验身份与订单号，经 `guard.check()`、`limiter.check("order.consign")` 后持 `http_lock` 调用 `mtop.call(..., _auto_refresh=False)`，data 为 `{"orderId", "tradeText": 发货说明, "picList": [], "newUnconsign": true}`（参照 zhinianboke/xianyu-auto-reply）。结果由可靠事件 `consign_result` 回写，只接受派发中的记录，迟到结果不覆盖。

结果映射：SUCCESS 与 `ORDER_ALREADY_DELIVERY` 为 DONE（后者备注平台已是发货状态）；风控为 RISK 并使账号进入 RISK_PAUSED（熔断期间未发出请求则为 FAILED）；登录态失效为 FAILED 并走现有认证恢复；其他业务错误为 FAILED，只保留平台错误码与提示；请求已发出但结果不明（网络、响应解析、进程退出、消息桥重启）为 UNKNOWN。`BUYER_CONFIRM_INFO`（2026-12-19 小刀订单付款后买家尚未确认信息时实见）为 FAILED，提示“买家还没确认信息，暂时不能发货”。**不自动重试**（zhinianboke 会立即递归重试 5 次）；平台对已发货订单返回 `ORDER_ALREADY_DELIVERY`，本人重新提交安全。日志只记录账号、状态和错误码，不记录 Cookie 或原始响应。

### 按订单核对发货状态（2026-12-27）

- `inbox_messages.order_id` 保存卡片中明确的订单号，同源摘要补回正文时也能补写。按账号、账号 UID、会话和订单号匹配，按平台消息时间排序，缺失时使用接收时间。未付款关闭、退款成功归到已关闭。只有一笔已知订单时，可沿用没有订单号的卡片。旧库的多单会话不按补拉入库时间推断卡片归属。
- `GET /api/orders` 保留原订单列表，订单可带 `stage`，无法确定时省略。返回 `default_order_id`，空串表示不自动选单。多单时仅预选唯一明确待发货的订单，晚到且无法归属的更新状态会取消预选。会话列表显示最近的会话状态，订单栏按所选单号显示，二者可能不同。
- 订单栏按所选单号显示下单时间 `ordered_at`，取最早一条“我已拍下，待付款”卡片的平台时间。没有拍下记录时，依次显示最早的订单状态消息时间 `first_card_at`、本机首次识别时间 `first_seen_at`，并标明来源。前两项随 `GET /api/orders` 逐单返回，缺少有效平台时间时省略。未选单或手填未识别的单号时隐藏时间。发货判断仍使用最新状态及其时间。
- 工作台多单时提供下拉选择和手填入口。未选单时发货按钮不可用。切换订单取消二次确认，发货说明草稿在当前会话内按单号分别保存。待刀成、待确认时显示核对提示，保留在闲鱼核实后手动发货的入口。
- `POST /api/ship` 入队和派发前均检查订单归属与状态。已知单号属于其他会话、买家会话、订单退款中、已关闭、已发货或交易成功时拒绝发货。排队期间状态变化被拦截时记为 FAILED，平台尝试次数不增加。平台回 `ORDER_STATUS_ERROR` 时提示核对订单号、待发货状态和退款情况，不自行重试。

发货说明（2026-12-19）：两个自有账号互拍实测，`tradeText` 带网盘链接提交返回 SUCCESS，买家手机上能看到说明。商品资料新增 `item_notes.delivery_text`（不超过 200 字，平台上限未测），只在无需物流发货时带出，`auto_reply.item_context` 不读取，付款前不会经 AI 发给买家；“同步商品”和采纳问答不改它。`GET /api/orders` 的 `items` 对填了发货说明的商品带 `delivery_text`，界面按订单商品预填订单卡片的“发货说明”框，本人改过后轮询不覆盖；`POST /api/ship` 的 `trade_text` 写入 `shipments.trade_text`，派发时随任务交给账号进程。两列都是带默认值的追加列，`user_version` 不变。

买家会话不能发货（2026-12-19）：买家号会话里的订单卡片同样会带出订单号，曾提交成功、平台回 `ORDER_ALREADY_DELIVERY`，界面显示“已发货”。两个自有账号互拍实测：买家发的卡片（我已拍下 / 我已付款，等待你发货 / 我已小刀 / 我发起了退款申请）只推给卖家，平台另按各自视角推“你已发货”“卖家已发货”“未付款，买家关闭订单”等。`messages.order_role` 按卡片首行判断本账号身份（卖家：我已拍下、我已付款，等待你发货、我已小刀、你已发货、买家已确认收货、我发起了退款申请、未付款，买家关闭；买家：我已修改价格、卖家已发货、你已确认收货），`Store.chat_role` 取会话最近一张能判断身份的卡片。买家时 `/api/orders` 的 `role` 为 `buyer`，界面隐藏发货按钮并显示“你是买家，不用发货”，`request_shipment` 拒绝；没有订单卡片、只能手填订单号的会话照旧可以提交。新表均为独立表，`user_version` 保持 4。

商品详情（2026-12-27）。商品资料缩略图和会话商品卡片均可点击放大并编辑商品资料。订单优先显示所选订单关联的商品，缺少订单商品时回退到会话商品。没有商品 ID 时禁用会话详情。主图与标题可以由会话激活事件或商品分享补充，空值不覆盖已有数据。无需抓取订单详情。

工作台依次尝试本地缓存、商品同步地址、聊天主图地址，均不可用时显示“暂无主图”。有缓存版本时通过带 `X-Token` 的 `GET /api/item-image?item_id=商品ID` 读取 WebP，在页面内生成临时对象地址。接口仅按数字 ID 读取固定目录的文件，缺图时返回 404。在线地址仅允许阿里图片 CDN，通过带 `referrerpolicy="no-referrer"` 的图片元素加载，不向 CDN 发送工作台令牌。

## 自动发货（2026-12-19）

用户要求用开关控制自动发货，确认两级开关与 24 小时窗口；失败不自动重试、不另发飞书提醒。

- 开关：商品资料 `item_notes.auto_ship`（须已填发货说明，`save_item_note` 校验；实物商品不要开）与账号总开关 `runtime_flags.auto_ship_on:账号`（默认关，`/api/auto-ship`，账号为空表示全部）。两者都开才生效。删除账号时一并删除总开关。
- `Store.auto_ship_orders` 批量读取当前账号最近 24 小时有待发货卡片的会话，沿用订单栏逐单判断。只有卖家会话中唯一明确待发货、待发货卡片距今不超过 24 小时、从未尝试过发货的订单参与。多单要求卡片可关联单号，且订单有商品 ID。单笔订单缺商品 ID 时只用平台关联的会话商品。商品必须开启自动发货且填过发货说明。失败或结果未知时不自动重发。
- 排队：主循环每 50 毫秒调度一次，`supervisor.queue_auto_shipments` 每账号每 `AUTO_SHIP_CHECK_SECONDS`（5 秒）查一次，总开关关着不查库；以 `request_shipment(..., source="auto")` 写入，发货说明取商品资料。之后与手动发货同一条派发链路（每账号同一时间一条、限流、风控暂停、不自动重试）。测试模式只发测试客户的订单。
- 记录：`shipments.source`（manual / auto，追加列）；订单卡片发货状态前加“自动”。界面：会话列表头标题下一行放“自动回复”“自动发货”两个开关（“全部账号”时一键全开全关、部分开启半选）；商品资料对话框有“自动发货”开关，商品列表标题后显示“自动发货”标记。
- 小刀“我已小刀，待刀成”即使附带“买家已付款”也算待刀成。刀成但缺少可发货信号时算待确认。同一张待刀成、待确认卡片补拉到明确后续状态时更新原记录。2026-12-27 两笔真实订单均收到独立的“我已成功小刀，待发货”卡片，识别为卖家待发货。小刀订单付款后买家未确认信息时平台回 `BUYER_CONFIRM_INFO`，自动发货会记为失败，需等买家确认后手动重发。

## 本地界面设置页（2026-11-22）

界面“设置”页修改比特 Local API 地址、AI 接口地址、密钥与模型名，换电脑时不必手改配置文件。`local_settings` 用 python-dotenv 的 `set_key` 只改 `.env` 对应行（不加引号，值不得含空白、引号、# 或反斜杠，防止注入额外行），保留其他内容，并同步界面进程的环境变量，概览页 AI 状态即时刷新；`.env` 不存在时在第一次保存时创建于数据目录。比特地址与同步并发数需重启消息桥生效，界面保存后显示重启按钮。AI 三项不用重启（2026-11-25 用户要求）：消息桥只在启动时把 `.env` 读入环境变量，`AutoReplier.tick` 每轮先向 `ai_client.AiSettingsReloader` 取设置，`.env` 修改时间变化时只重读 `AI_BASE_URL` 与密钥、模型名两个变量，按 `AiSettings.from_config(raw, env)` 重建（不改本进程环境变量；文件中没有的项沿用启动时的值；Windows 下 `os.environ` 键名为大写，不能 `dict(os.environ)` 后按小写名查找）；新值校验失败时沿用旧设置并记录警告，已发出的 AI 请求用旧设置完成。日志只记“AI 设置已更新”及是否含 AI，不记密钥。比特地址统一由 `config.bitbrowser_api_url` 读取：`.env` 的 `BITBROWSER_API_URL` → 内置 `bitbrowser.api_url` → 默认 `http://127.0.0.1:54345`，账号装载、续登、账号发现均经此函数。地址只接受 `http(s)://主机[:端口]`。AI 接口地址同理由 `ai_client.ai_base_url` 读取：`.env` 的 `AI_BASE_URL` → 内置 `ai.base_url` → `https://api.deepseek.com`，界面只接受 https，可带路径（如 `/v1`），不允许查询串和账号口令。密钥与模型名写入 `ai.api_key_env`、`ai.model_env` 指定的变量，留空表示不修改；`GET /api/settings` 只返回打码密钥（少于 12 位只显示 `****`）。`POST /api/settings/test-bitbrowser` 以 5 秒超时调用只读 `/group/list`（`BitBrowserClient.ping`），不可用时返回原因而不报错。

内置服务商（2026-11-26 用户要求只收国内模型、每家密钥分开保存）：`ai_providers.PROVIDERS` 列 DeepSeek、通义千问（百炼 compatible-mode）、豆包（火山方舟 v3）、Kimi、智谱 GLM、硅基流动、MiniMax（`api.minimax.cn`，旧 `api.minimaxi.com` 作别名），地址与模型名当日按各家官方文档核对，无密钥请求均返回 401。腾讯混元按用户要求不内置（旧接口已停止新购，新接口 TokenHub 域名文档不一致），需要时选自定义。界面只显示服务商、模型、API 密钥三项；选“自定义”才显示接口地址；模型下拉末项“其他模型”可手填。运行中的服务仍只读生效的一套（`AI_BASE_URL`、`deepseek_api`、`deepseek_model`，变量名沿用旧版以免迁移），每家另存 `AI_KEY_<ID>`、`AI_MODEL_<ID>`，自定义另存 `AI_URL_CUSTOM`。服务商不单独保存，按 `AI_BASE_URL` 反推（`provider_of`，对不上为自定义），旧版 `.env` 无需改动。保存时（`local_settings._ai_updates`）：密钥、模型名留空取该服务商已保存的值，模型名仍空取第一个预设；换服务商前把生效的一套记到原服务商名下（旧版只存了一套）；新服务商从没填过密钥时报“请填写 API 密钥”。`POST /api/settings` 只在提交 `ai_provider` 或 `ai_base_url` 时处理 AI 项，其他设置页保存不再带 AI 字段。`POST /api/settings/test-ai`（`STORE_FREE_ROUTES`）按同样规则组装后调 `ai_client.ping`：15 秒超时、`max_tokens` 16，推理模型被截断（TRUNCATED）也算连通，失败按错误码返回 `AI_TEST_FAILURES` 的通俗原因，不写 `.env`；2026-11-26 用真实 DeepSeek 密钥实测 `deepseek-flash`、`deepseek-v4-pro` 连通，错模型名报“检查模型名”，错密钥报“密钥无效”。

各家差异在 `ai_client.complete` 统一经 `ai_providers.adapt` 处理：Kimi K3 系列始终思考且 `reasoning_effort` 默认 max，1024 的输出上限会被思考占满，固定传 `low`；其温度固定为 1、文档建议不传，故去掉 `temperature`。其余服务商照常发送。未处理、需要时再看：各家多数模型默认开启思考（DeepSeek、豆包、智谱用 `thinking: {"type": "disabled"}`，百炼、硅基流动用 `enable_thinking: false` 可关），关掉能更快更省但未逐家实测；智谱温度上限 1（当前 0.6 与知识库整理的 0.2 均在范围内）；MiniMax 温度不生效；MiniMax 是否支持知识库整理用的 `response_format: json_object` 未确认。

## 监控窗口勾选（2026-11-23）

比特浏览器里可能有很多与闲鱼无关的窗口，原先按 `group_name` 扫描整个分组，非闲鱼窗口也会被读取凭据，甚至被临时无头打开。现改为由本人在“设置 → 监控窗口”勾选。`monitor_selection` 把勾选的窗口 ID 原子写入 `data/monitored_profiles.json`（`{"profile_ids": [...]}`，去重、最多 500 个）。文件不存在或列表为空表示**不监控任何比特窗口**；记录损坏时拒绝猜测，提示重新勾选。

- `BitBrowserClient.all_profiles` 分页读取全部分组的窗口（`/group/list` + 不带 `groupId` 的 `/browser/list`），只调用列表接口，不读取凭据、不打开窗口，返回 ID、名称、分组名和序号。
- `sync_accounts` 只对勾选的窗口读取 Cookie 并补建账号，未勾选为空时不调用比特接口；勾选的窗口已不存在时记录警告。
- `supervisor.run` 未指定 `--accounts` 时，只启动 `bitbrowser_profile_id` 在勾选列表内的已绑定账号；取消勾选的账号保留目录、凭据和绑定，只是不启动。
- 已绑定窗口 ID 的账号由 `profile_for_account` 在全部窗口中按 ID 定位，勾选的窗口不必在 `group_name` 分组内。
- `management_probe` 增加 `monitored_windows` 检查（比特固定启用后不再返回 `bitbrowser_enabled`）；未勾选时 `bridge_control.doctor` 返回 `CONFIG_REQUIRED`，提示到设置页勾选，不进入自动同步，避免启动后才报错退出。
- 接口：`GET /api/bitbrowser/profiles` 返回全部窗口、勾选状态、绑定的本地账号编号（读 `accounts/A*/account.json`）；比特不可用时返回 `error` 而不报错。`POST /api/bitbrowser/selection {profile_ids}` 先核对窗口仍存在再保存，空列表可在比特不可用时直接清空。设置页把窗口显示为表格（选择、序号、窗口名称、分组、状态），状态只按是否有绑定编号显示“已绑定 / 未绑定”，不显示 A1 等编号；表头复选框只作用于当前页。
- 窗口列表缓存（2026-11-23）：实测比特 `serviceapi.bitbrowser.cn` 服务器对一个 404 根路径也要 0.8～25 秒才回应（同线路的 `apiservice.bitbrowser.cn` 约 0.1 秒，TLS 握手均约 0.1 秒，网络与本机 Clash 直连规则无问题），比特列表/详情接口因此 1～30 秒波动，属于比特服务端，程序只能少调用。成功读取全部窗口后写入 `data/bitbrowser_windows_cache.json`（`api_url`、`fetched_at`、窗口 id/名称/分组/序号，原子替换）。切到设置页默认直接显示缓存并标注读取时间，只有点“刷新列表”（`?refresh=1`）或没有缓存时才访问比特；刷新失败时继续显示上次缓存并附原因，仍可保存。缓存损坏或比特地址不同（换电脑）时视为没有缓存。勾选状态与绑定账号每次从本地文件现算。保存勾选按缓存核对窗口是否存在，不再实时拉取；窗口若已在比特删除，启动同步按 ID 查询时跳过并提示。界面读取失败时禁用“保存勾选”，防止空列表误清空已有勾选。与其他设置一样，重启消息桥后生效。

### 启动提速：并行同步与界面不等待（2026-11-23）

- `sync_accounts` 把最耗时的“读取窗口凭据 / 必要时无头续登”（`api.cookies` + `validate_records`）放进线程池并行，并发数由 `config.bitbrowser_sync_concurrency()` 读取 `.env` 的 `BITBROWSER_SYNC_CONCURRENCY`（1～10，留空或非法值按 3），界面“设置 → 比特浏览器 → 同步并发数”写入，重启消息桥生效。读取结果按原窗口顺序串行做 UID 核对、编号分配和写绑定，结果与逐个读取一致；单个窗口失败仍只跳过。相邻两个窗口开始读取至少间隔 `SYNC_START_INTERVAL`（随机 1～1.5 秒，锁内排队开始时间，读取本身仍并行）：2026-11-23 实测 3 个窗口同时请求时比特对 `/browser/open` 返回 429，该接口属写操作不重试，窗口因此被跳过。Playwright 每次调用各自创建实例，线程间不共享。
- 比特接口失败按类型提示（`BitBrowserClient._failure_reason`）：超时（附等待秒数，多为比特开关窗口、续登时一时忙）、429 限流、连接失败（客户端未启动或地址错误）、HTTP 状态码、返回内容不是 JSON；原先一律报“API 不可用”，看不出是否需要处理。设置页窗口列表与保存勾选的等待从 5 秒放宽到 15 秒（`monitor_selection.LIST_TIMEOUT`），读取失败时界面隔 2 秒自动重试一次，仍失败才显示原因；“测试连接”保持 5 秒。
- 账号进程读取比特放宽等待（2026-11-23）：实测比特 `/group/list`、`/browser/list`、`/browser/detail` 在只有 4 个分组、13 个窗口时也会 1～30 秒波动（`/browser/pids` 稳定 0 秒），原 10 秒超时导致账号进程启动失败退出。`account._refresh_bitbrowser_cookie`（启动装载）与 `refresh_session`（续登）以及启动同步 `sync_accounts` 使用 `BITBROWSER_ACCOUNT_TIMEOUT`=45 秒、`timeout_retries=1`：只读接口（`READONLY_PATHS`）超时后等 5 秒再试一次，打开、关闭窗口等写操作不重试；设置页（测试连接、窗口列表、保存勾选）保持原超时、不重试。参照 xhsnotev4：全部窗口列表只在设置页勾选时使用，启动与运行只按窗口 ID 操作。Local API 请求每次用独立 `requests.Session` 且 `trust_env=False`，不走系统或环境变量代理，多线程共用客户端互不干扰。
- 比特内部超时也重试（2026-11-23）：比特 `/browser/detail` 等接口自身等云端超过 30 秒时返回 HTTP 200 加 `{"success":false,"msg":"timeout of 30000ms exceeded"}`，实测 6 次中 4 次如此（最快 5.6 秒）。`BitBrowserClient._post` 对只读接口把这类返回（`_busy`）与 HTTP 超时同样处理，按 `timeout_retries` 等 5 秒重试；其他失败（如“没有找到相应数据”）不重试。
- 启动凭据只读一次（2026-11-23）：原先启动同步读完凭据后只给新账号保存，账号进程装载时又查 2 次详情、读 1 次凭据，比特详情接口 10～30 秒一次，单账号可拖 1～2 分钟。现在 `sync_accounts_with_details` 用 `profile_detail` 一次取得名称与原始详情、`read_cookies` 读凭据并返回是否打开窗口续登；已绑定账号也在账号锁内原子保存本次凭据（`account.store_bitbrowser_cookies`），未续登的账号把详情按账号键交给 `supervisor`。`_run_locked` 只在账号进程首次启动时经 `initial["bitbrowser_detail"]` 传入（取出即删，重启不再用）；`_refresh_bitbrowser_cookie` 在本地凭据 UID 等于绑定且令牌仍新鲜（`_fresh`）时直接 `parse_settings(detail)`，不再请求比特，否则照旧完整读取。续登过的窗口 UA 可能变化，不交出旧详情，改为续登后补查一次 `profile_detail` 交出（2026-11-25：原先不交详情，账号进程按原窗口完整重读，比特快照有同名冲突的窗口每次启动被无头打开两次；比特对窗口打开次数有限制），补查失败才不交。令牌未过期但服务端已失效时连接报认证失败，走原窗口续登，掉线判断不受影响。`sync_accounts` 保留原签名供 `sync-accounts` 与管理脚本使用。
- 装载失败不退出（2026-11-23）：账号进程构造 `Worker` 时读取比特失败（`BitBrowserError`，窗口掉线或比特一时忙）由 `account_worker.build_worker` 捕获，上报 `AUTH_REQUIRED`（附原因），首次 `LOAD_RETRY_SECONDS`（60 秒）后、之后与认证恢复相同按 `AUTH_RETRY_DELAYS` 逐轮加长（10、20、40 分钟，之后每 60 分钟；2026-11-25 起，原为每 10 分钟）按原窗口完整重读，收到停止信号即退出；本人在比特窗口处理好后无需重启即可恢复。UID 不符等 `ValueError` 仍直接退出。原先进程退出后被重启 3 次（每次比特读取最长 45 秒并重试）即停在 STOPPED。
- 账号进程启动节奏（`supervisor`）：按账号顺序每隔 `WORKER_START_INTERVAL`（2 秒）启动一个，不同时请求比特；进程退出后随机等 `WORKER_RESTART_DELAY`（10～15 秒）再重启，连续异常最多 `WORKER_RESTART_LIMIT`（3）次，等待期间主循环照常运行；账号持续在线满 `WORKER_STABLE_SECONDS`（300 秒）后重启次数清零，用完时账号状态写明“已停止自动重启”（2026-11-24）。账号进程的命令通道（`command_loop`）异常退出后不再反复重连，直接退出进程交主进程重启。主进程日志写 `data/logs/bridge.log`，每个账号子进程写 `data/logs/worker-<账号>.log`（`lifecycle.configure_file_log`）。
- 设置页重新连接（2026-11-25 用户要求）：“设置 → 闲鱼账号”每行有“重新连接”按钮，只对服务正在监控的账号可点（`status.bridge.accounts`），用于风控暂停后在比特窗口过完验证、需检查登录不想等下一轮重试、已停止自动重启或在线却收不到消息时手动恢复，不弹确认。`POST /api/accounts/reconnect {account}` 在服务未运行或账号不在本次监控中时拒绝，否则写 `runtime_flags` 的 `reconnect:<账号>`（`Store.request_reconnect`）。主进程每秒用 `Store.take_reconnect_requests` 取走请求（启动时清掉上次残留），交 `supervisor.take_reconnects`：清零该账号连续重启次数；进程在运行则只发该账号的停止信号（主进程原先全部账号共用一个停止事件，现每个账号一个，整体退出时全部发出），等待退出期间不再派发任务，`RECONNECT_STOP_SECONDS`（20 秒）内未退出强制结束，退出后删除账号目录的 `circuit.json`（风控熔断）并立即重启，不等 `WORKER_RESTART_DELAY`、不计重启次数；进程未运行（等待重启或已停止自动重启）则直接删熔断并立即启动。重启后的账号进程没有启动详情，按原窗口重新读取，凭据过期时续登会打开一次比特窗口。
- 主循环错误隔离（2026-11-24）：子进程事件由 `drain_worker_events`、飞书事件由 `drain_local_events` 逐条处理，单条失败不影响其他事件和账号。写库失败（`sqlite3.Error`）不确认，子进程或飞书超时后重放；数据或业务校验失败（如引用目标账号已变更）记日志、提示本人后确认放行。整轮调度失败记录堆栈后 1 秒继续。只有 `IdentityConflictError`（子进程 UID、事件信封、任务或发货归属与绑定不符）仍停止整个消息桥。`dispatch_account` 派发时账号进程队列已满，任务确定未发出，直接记 FAILED。
- 平台临时故障不停号（2026-11-24）：账号进程把 `ValueError` 视为身份冲突并停在 STOPPED，因此协议层不得让 `ValueError` 透出。`mtop.call` 回包不是 JSON 对象时，含风控关键字抛 `RiskControlError`，否则抛 `GoofishError`；IM 帧不是合法 JSON 对象时抛 `ConnectionError` 重连；认证恢复中的 `GoofishError` 计一次失败后重试。打包后的窗口程序在 `freeze_support()` 之前替换为空的 stdout/stderr：子进程在其中运行，异常退出时 multiprocessing 写 stderr，原先为 None 会再抛 AttributeError 并弹出报错框。
- `bridge_control.py start|restart --no-wait-accounts`：主循环进入 RUNNING 后即返回 `PARTIAL_READY`（已有账号 `AUTH_REQUIRED` 时仍返回 `LOGIN_REQUIRED`），不等账号全部在线。只有界面的 `BridgeControl` 传此参数，按钮随即恢复，账号状态由轮询逐个显示；命令行和 Skill 默认行为不变。

### 删除账号（2026-11-23，2026-12-19 改为彻底删除、编号可复用）

- 入口：`POST /api/accounts/delete {account}` → `account_admin.delete_account`。消息桥心跳证据为存活时直接拒绝；实际执行前再取消息桥单实例锁（`account.instance_lock`，与 `run`、`sync-accounts` 共用 `data/bridge.lock`），并试取该账号的 `account.lock`，有登录或验证进程占用时拒绝。
- 文件：账号目录整体 `os.rename` 到 `accounts/_deleted/编号-时间`（同盘重命名，不复制），原位置重建空目录并写 `deleted.json`，删除过程中占住编号。`Config.load` 只认 `account.json`，删除标记目录不算账号；比特同步分配编号时因目录存在而跳过。2026-12-19 起业务库删完后（`account_admin._release_key`）把 `logs/worker-编号.log*` 移入备份目录、从 `ui_prefs.json` 的 `syncAccounts` 去掉该编号、删掉 `deleted.json` 并移除空的编号目录，编号可复用；新账号用最小的空编号（`account_sync`，已有账号或目录仍在的编号跳过）。对应比特窗口 ID 从 `data/monitored_profiles.json` 移除（记录损坏时不改动）。
- 业务库：`accounts` 追加列 `deleted_at`、`deleted_uid`（带默认值，不改 user_version）。旧版删除时账号行保留作删除标记（原 UID 移到 `deleted_uid`、`expected_uid` 改为 `deleted:编号`）；2026-12-19 起（用户要求删除的账号在数据里去掉）删除时连账号行一起删除，打开数据库时把旧版留下的标记行连同数据补删，两列只为识别旧标记行保留。2026-11-24 起删除账号连同数据一起删除（`Store._purge_account_locked`）：消息、自动回复决策、回复任务、App 回复、会话状态、同步水位、订单号、默认回复记录、发货记录、飞书卡片及其投递（按消息、回复任务、卡片关联），以及该账号专属（`account_key` 为该编号，含商品范围）的关键词规则、默认回复、商品资料和忽略商品，并删除自动回复开关标记；与账号无关的通知和商品主图不动。返回值仍是删除前尚未发出的回复与发货数量（`cancelled_replies`、`cancelled_shipments`）。删除后账号不存在，本地回复、图片回复、发货、自动回复开关等经 `Store.account` 报“账号未初始化”；`chat_transcript` 对不存在的账号返回空记录（界面刚删完可能还在刷新）；同一编号再 `bind_account` 即为新账号。飞书里引用旧消息或卡片的回复因转发记录已删而找不到目标，直接忽略。界面不再有“已删除账号”入口（状态接口去掉 `deleted_count`，会话去掉 `account_deleted`），删除成功后若正在查看该账号的会话则关闭。
- 中断恢复：目录已移走但业务库没删完时，再次删除只补完；消息桥启动打开数据库后（非测试库）调用 `account_admin.clear_deleted`，对只剩 `deleted.json` 的编号目录先删业务库账号再释放编号，仍有 `account.json` 的目录不动。
- 左侧账号栏（2026-12-19 用户要求，以免误导）：状态接口每个账号带 `monitored`（`bitbrowser_profile_id` 在 `monitored_profiles.json` 中；记录损坏按未勾选），界面 `inRail` 只显示勾选的账号或服务正在运行的账号（运行中取消勾选，停止前仍显示）；“全部账号”的数量、一键自动回复开关的勾选/半选和服务面板的开启数（`railAuto`）也只算这些账号。设置页“闲鱼账号”仍列出全部账号，可删除。
- 飞书“状态”回复（2026-12-19 用户要求）：本人在飞书直接发“状态”（不引用），`Store.status_text(keys)` 只列本次消息桥运行的账号（`drain_local_events` 经 `route_operator` 传入 `keys`），显示闲鱼昵称（`accounts.name`）与中文状态（`ACCOUNT_STATE_LABELS`，与界面一致），不显示编号；已删除账号的标记行与取消勾选未运行的账号不出现。消息桥退出时打印的状态同样只列本次账号。

## 历史同步天数与会话筛选（2026-11-23）

- 设置：`runtime_flags.history_days`（默认 3，范围 1～90 的整数），`Store.history_days` / `set_history_days`，校验函数 `store.check_history_days`。`GET /api/settings` 返回 `history_days`；`POST /api/settings` 先校验天数再写 `.env`，最后写库，任一校验失败都不写入。天数存业务库而非 `.env`，界面保存后入库过滤与会话列表立即生效。
- 两个下限（2026-11-24 起拆分）：天数只决定拉哪些会话，会话内容按保留天数完整补拉。
  - 会话下限 `Store.history_floor(时间)` = 时间 − 同步天数：决定补拉哪些会话、会话列表显示哪些会话。
  - 消息下限 `Store.message_floor(时间)` = 时间 − 保留天数（`Store.retention_days`，见下节）：会话内补拉与入库的最早时间，与清理范围一致，避免删了又拉回来。不受账号接入时间限制，新账号首次接入也同步接入前的消息。
- 入库：`Store.ingest` 与 `record_history_reply`（本人历史消息）以本机收到时间为基准，`source_time` 早于消息下限的不入库（`source_time` 为空的照旧）。实时推送都是新消息，不受影响。
- 只显示不推送：`source_time` 早于账号 `monitor_start` **或**早于会话下限的消息（`ingest` 中的 `history_only`）只入库供本地会话页显示，不生成飞书卡片、提醒或异常通知，也不会自动回复；会话下限之后、接入之后的消息（含重启后补拉的离线消息）照常推飞书。
- 启动和重连后，每个账号独立执行一次 `catchup`。会话列表与 `session.sync` 取同一会话较新的活动时间。发现会话限时 60 秒，超时保留已取得的列表。按最近活动时间排序，每轮最多处理 200 个会话。每个会话最多 10 页，每页 20 条，限时 60 秒。达到上限或发现缺口时记录日志。
- 重连后，从上次连接最后收到数据的时间往前多查 30 分钟，再补拉整个离线期间的消息。手动重连或账号进程重启时，主进程从该账号进程退出时间向前取 30 分钟。即使列表时间没有变化，也复查这段时间内活跃的会话。同一进程再次断线时，未处理完的会话留到下次连接。原检查点更早时继续从检查点补拉。
- 聊天记录按平台消息编号去重。同一会话里，买家两次发送相同内容且编号不同时保留两条。本人发出的文字、图片、商品卡片若在发送确认前已通过回推或补拉写入，确认后只显示对应的发送任务。
- `watermark` 表示已收到的最新消息时间，`checkpoint` 表示已完整补拉到的位置。历史查询从检查点增量补拉，新会话从保留期起点拉起。实时摘要与待补会话重合时优先查询该会话，并在同一次查询中核对摘要编号。只有完整覆盖的历史才能推进检查点，查询期间收到的更新推送不能跨过缺口。入库沿用账号、账号 UID、会话和源消息编号联合去重。同步天数与保留天数在账号进程启动时传入，修改后需重启消息桥才影响补拉，入库过滤立即生效。
- 会话列表：`list_chats(account, limit, name, since)`；`GET /api/chats` 以“当前时间 − 天数”为 `since`，只返回最近一条买家消息在此之后的会话。`name` 参数按买家昵称（最近一条消息的 `customer_name`）模糊匹配，`%`、`_`、`\` 转义后按字面匹配，最多取前 50 字。界面在账号下拉框下方提供昵称输入框，停止输入 300 毫秒后查询。2026-11-24 起预览 `last_text`/`last_at` 取会话最新一条消息，不分买家卖家：我方消息为同会话同买家 `reply_tasks.state='SERVER_ACCEPTED'` 与同会话 `app_replies`（闲鱼 App 回复与补拉的本人历史消息）中 `created_at` 最晚的一条，晚于买家消息（`_buyer_at`，与聊天记录同一时钟）时显示为“我：”加正文（图片回复正文为“[图片]”），时间取其 `created_at`；排队、失败、过期的回复不算。列表按 `last_at` 排序（待回复仍在前）；时间范围、昵称筛选、待回复、决策标签仍以买家消息为准。账号下拉框随状态刷新比对账号编号与名称，变化时重建并保留当前选择（所选账号被删除则回到“全部账号”）；2026-11-23 修正此前只填充一次、新装或删库后界面先于账号绑定打开导致下拉框一直没有账号的问题。
- 已入库的旧消息不随同步天数删除，只是不在列表显示（超出保留天数的不活跃会话由自动清理删除，见下节）；直接打开旧会话的聊天记录接口不受天数限制。
- 记录页与“未填写资料的商品”同样只显示最近 N 天（`Api._since`，`recent_decisions` / `seen_items` 的 `since` 参数）。

## 消息保留与自动清理（2026-11-24）

- 设置：`runtime_flags.retention_days`，只能为 7、30、90（`store.RETENTION_CHOICES`），默认 7（`RETENTION_DAYS`；2026-11-25 由 30 调整，30 天补拉过多曾出现账号风控）；`Store.retention_days` / `set_retention_days`，校验函数 `store.check_retention_days`。设置页“消息同步”下的“保留天数”下拉框（与“同步天数”同一行）。`GET /api/settings` 返回 `retention_days`；`POST /api/settings` 用 `check_sync_days(同步天数, 保留天数)` 一起校验（各自合法且保留天数不少于同步天数，否则发现的会话内容已被清理），未提交的一项取库里现值，任一校验失败都不写入。保存后消息下限与清理范围立即生效。
- 清理单位是会话（账号编号 + 账号 UID + 会话编号），不是单条消息：活跃会话里早于保留期的消息照样保留，会话内容保持完整。`Store.purge_expired(now)`：
  - 最后活跃：会话中买家消息（`source_time`，为空时 `received_at`）、回复任务 `created_at`、`app_replies.created_at` 的最晚者；没有任何消息的会话，取其余记录（会话状态、同步水位、飞书卡片、默认回复记录、订单号、发货）时间的最晚者。会话状态的 `updated_at` 会因标记已读而更新，所以有消息时不参与，打开过老会话不算活跃。
  - 最后活跃早于消息下限的会话整体删除：飞书投递（引用其消息、回复或卡片的）、自动回复决策、买家消息、回复任务、App 回复、飞书卡片、发货、会话状态、同步水位、默认回复记录、订单号。同步水位一并删除，会话日后再活跃时从保留期起点重新补拉；默认回复记录删除后，该会话再来消息会再发一次“每会话一次”的默认回复。
  - 会话里有排队中或发送中（`QUEUED` / `DISPATCHING`）的回复任务或发货时整个跳过。
  - 不属于会话的数据按时间删除：不引用任何消息、回复、卡片的飞书投递（通知类；飞书关闭时一直排队，派发中的除外）、`cid` 为空且不在进行中的发货、早于下限、没有会话引用且未记录同步地址的聊天商品主图。
  - 保留：账号、关键词规则、默认回复设置、商品资料、忽略商品、开关等配置。
  - 分批：过期会话一次查出，每 `PURGE_BATCH`（200）个会话一个事务，写入临时表 `purge_chats` 后按集合删除。`feishu_outbox(inbox_message_id)` 有索引 `feishu_outbox_inbox`：库里开了外键，删除消息时要按此列查引用，没有索引时每删一条消息都扫全表（实测 5000 个会话从 140 秒降到 2 秒）。
  - 不执行 `VACUUM`，文件不缩小，空间由后续写入复用。
  - 返回各表删除行数（`chats` 为会话数，计数为 0 的不列出），记录本次时间到 `runtime_flags.purged_at`。
- 调度：`supervisor.purge_if_due` 在主循环中每小时调用一次，`Store.purge_due` 判断距 `purged_at` 满 `PURGE_INTERVAL`（24 小时）才清理，从未清理过的启动后立即清理；时间存库，频繁重启不会重复清理。数据库异常只记日志，下个小时再试，不影响收发。只在消息桥运行时清理。

## 记录与未填写商品的删除（2026-11-23）

- 记录页：`auto_reply_log` 追加列 `hidden_at`（带默认值，不改 user_version）。决策行是“该入站消息已处理”的凭据（`pending_auto_replies` 以无决策行判定待处理），真删会让 5 分钟内的消息重新决策、更早的消息被补记 STALE，因此删除只打隐藏标记。`POST /api/decisions/delete {inbox_message_id}` 隐藏一条（编号为空返回 400，防止误清空），`POST /api/decisions/clear` 隐藏当前全部；`recent_decisions` 只返回未隐藏行，会话列表与聊天记录里的决策照常显示。界面每行“删除”、表头“清空记录”均为两次点击确认；记录页每 3 秒刷新，内容未变时不重绘，以免打断确认。
- 未填写资料的商品：新表 `ignored_items(item_id, account_key, ignored_at)`，`POST /api/items/ignore {item_id, account_key}` 写入或刷新忽略时间。`seen_items` 只列出最近活动晚于忽略时间的商品，即该商品关联的会话有新消息（或新的会话激活）后重新出现；按账号忽略，其他账号的同一商品照常列出。不改 `chat_state.item_id`，AI 回答商品问题和按商品匹配的规则不受影响。

## 会话列表订单状态与当前会话样式（2026-11-23）

- 识别：`messages.order_stage(text)` 按订单卡片首行（或整条方括号摘要去掉括号后）的前缀判断状态：待付款（我已拍下，待付款）、待刀成、待确认、待发货（我已付款，等待你发货，或小刀卡片有明确的卖家发货提示）、已发货（你已发货 / 卖家已发货）、交易成功（买家已确认收货 / 你已确认收货，交易成功）、已关闭（超时未付款，系统关闭了订单 / 你关闭了订单 / 未付款，买家关闭了订单 / 退款成功，钱款已原路退返）。识别不了返回空串，界面不显示标签；普通订单文字前缀来自 2026-11-23 正式库实见卡片。
- 查询：`Store` 注册 SQLite 函数 `order_stage`；`list_chats` 返回字段 `order_stage`，取会话（账号、UID、cid）内最近一条可识别的卡片或系统提示（`message_type='card'` 或 `is_notice`，买家手打文字不参与），本程序“无需物流”发货 `shipments.state='DONE'` 以 `finished_at` 作为一条“已发货”参与比较。同一会话多笔订单只看最新一条。“最近”按 `_buyer_at`（实时消息用本机收到时间，补拉历史用 `source_time`，与聊天记录排序一致），同一时间取后入库的；2026-11-23 修正此前按 `received_at` 比较的问题：历史补拉从新往旧翻页，较旧的卡片后入库，正式库曾有会话把“交易成功”显示成“已发货”。只读已入库消息，不调用闲鱼接口、不新增表。
- 只标买家会话：有会话商品（`chat_state.item_id`）或买家手打消息的会话才返回状态。“工作台通知”这类纯通知会话（2026-11-23 正式库均无商品、无手打消息）返回空串。2026-11-24 起买家会话从未出现过可识别订单卡片时返回“待下单”（只咨询、未拍下），对应界面重构后与闲鱼 App 一致的筛选标签：全部 / 待下单 / 待付款 / 待发货 / 已发货 / 退款中；交易成功、已关闭的会话只在“全部”中。“退款中”按“我发起了退款申请”识别（2026-12-19 测试订单实见，卖家号以摘要“[我发起了退款申请]”收到）；此前 2026-11-24 正式库只有“你关闭了订单，钱款已原路退返”（记为已关闭）。
- 未读数：`Store.unread_counts(since)` 返回各未删除账号的未读会话数（只含有未读的账号），未读与时间范围口径同 `list_chats`（测试核对两者一致）；`GET /api/status` 的 `accounts[].unread` 由此填充（`since` 为同步天数起点），供界面账号栏头像角标。2026-11-24 起未读改为“待回复”（`_awaiting_reply`，`list_chats` 与 `unread_counts` 共用）：在原条件之外，该买家消息还须晚于我方最近一次成功回复——同会话同买家 `reply_tasks.state='SERVER_ACCEPTED'` 的 `created_at`，或同会话 `app_replies.created_at`（闲鱼 App 人工回复与补拉的历史本人消息）；买家消息时间按 `_buyer_at`（补拉的历史用服务器时间），与回复时间同一时钟。自动回复成功即取消角标，发送失败、过期、结果待确认、未命中规则或跳过的会话保留；会话列表的自动回复决策标签仍只在待回复时显示。界面悬停提示改为“N 个会话待回复”“待回复”。
- 会话名：闲鱼系统卡片以买家 UID 推送，发送人名称是卡片标题（“快给ta一个评价吧～”“交易消息”“等待你发货”等），之前列表取最近一条消息的名称，会把买家昵称盖掉。现在 `list_chats.customer_name` 从非卡片消息里选名，依次优先：非通用标题 → 买家手打消息 → 实时推送（补拉的名称只作兜底）→ 最近收到；没有非卡片消息时用最近一条消息的名称。按昵称搜索用的也是这个名称。通用标题见 `store.GENERIC_NICKNAMES`，目前只有“你有一条新消息”：2026-11-23 补拉到的一条买家手打消息 `reminderTitle` 是它，把实时推送得到的昵称盖掉了。探针库原始消息里除了 `reminderTitle` 没有别的昵称字段。
- 界面：会话列表在“新消息”后显示状态标签，待发货用主题色实底，已发货蓝、交易成功绿，待付款与已关闭用描边。当前会话改为主题色浅底、左侧主题色竖线、昵称变色，与鼠标悬停的灰底区分；同时未读时以当前会话样式为准。

## 桌面界面重构：账号栏 + 会话工作台（2026-11-24）

用户要求把“顶栏 + 标签页”改为左右栏：左侧店铺账号上下排列，有新消息在头像右上角提示，点击进入单账号会话列表；会话列表顶部按闲鱼 App 的会话筛选加状态标签。原型见 `output/ui_redesign_prototype.html`（本地文件，不入库）。

- 布局：左侧深色账号栏（216px）+ 内容区。账号栏依次为品牌、“全部账号”（聚合收件箱，角标为未读合计，不显示副标题）、各店铺（头像右上角红色角标＝`/api/status` 的 `accounts[].unread` 未读会话数，右下角圆点＝在线状态：绿在线、黄重连/启动/认证恢复、红需检查登录/风控暂停、灰已停止；第二行显示“在线 · 自动回复开/关”或异常状态；关闭自动回复的店铺头像变灰），底部为规则、商品资料、记录、设置与消息桥状态。店铺按账号编号自然排序（A2 在 A10 前），头像底色按编号取色。店铺区占满剩余高度、放不下时区内滚动（实测 1920×1080 约 11 个、1600×900 约 8 个、1366×768 约 5 个），有未读但未完整显示的店铺在顶部/底部出现“↑/↓ N 个店铺有新消息”提示条，点击滚到最近一个；账号栏每 3 秒随状态重绘但内容未变不重建，并保留滚动位置。
- 会话工作台：会话列表（400px）/ 聊天 / 订单与商品信息栏（300px）。列表头显示账号名、状态与本账号自动回复开关（“全部账号”时为一键全部开关，部分开启半选），下方昵称搜索与 6 个状态标签：全部 / 待下单 / 待付款 / 待发货 / 已发货 / 退款中（一行等分完整显示，带数量；待发货、退款中有会话时数量标红；交易成功、已关闭只在“全部”中）。界面一次取 500 条（`limit=500`，仍限同步天数内），标签筛选和计数在前端完成。排序：未读在前，其余按接口时间顺序；选中会话不挪位置、列表不滚动，只切换高亮（2026-11-24 取消选中置顶）。列表时间今天显示时分、昨天显示“昨天”、今年显示月-日。
- 聊天区的标题栏显示买家、账号、商品与订单状态。订单卡片和方括号系统提示居中，商品卡片根据发送方靠左或靠右。输入框上方显示本会话自动回复状态，底部提供图片、发送商品和发送按钮。
- 信息栏：订单卡片（状态、订单号、下单时间、无需物流发货两次确认与发货结果）、商品卡片（主图来自 `/api/orders` 的 `items`，点击放大为原“商品详情”对话框；标题、商品 ID、编辑商品资料）、本会话自动回复卡片（自动回复中 / 人工优先 / 暂停至 / 本账号未开启，及暂停、恢复按钮）。窗口窄于 1360px 时信息栏改为抽屉，由聊天标题栏“订单/商品”按钮拉出。
- 原顶栏与概览页：消息桥启停、全部账号自动回复开关和运行信息移到账号栏底部“消息桥”按钮的弹层；账号开关与“删除”移到“设置 → 账号”；设置页左侧分为账号 / 监控窗口 / 比特浏览器、AI 与同步。操作结果与错误在右下角提示条显示（同一启停结果只提示一次）。2026-11-25 弹层精简：进程在时只显示重启 / 停止，不在时只显示启动；不再常驻上次操作结果；运行信息只在需要注意时列出（部分账号开启自动回复、飞书已关但仍在线或开着却离线、有待发送回复），人工优先等待、AI、飞书配置和发送异常数不再显示。
- 设置页分组（2026-11-25 用户要求）：左侧分类分三组——账号（闲鱼账号、监控窗口）、运行参数（比特浏览器、AI 模型、消息同步、飞书推送）、系统（关于），右侧不再重复显示标题，并删掉不必要的说明文字。监控窗口保持原样式；其余面板统一为内容区加底部操作栏（左侧提示或保存结果与错误，右侧“重启服务”“保存”），字段为左标签右输入框，输入框文字不再加粗。原“比特浏览器、AI 与同步”拆成三页，仍共用 `POST /api/settings`：接口每次都要求比特地址和 AI 接口地址，`app.js` 用上次读取的值补齐本页以外的字段，保存后只回填本页，不覆盖其他页未保存的修改；同步并发数从比特页移到消息同步页，只有它改动时才提示重启；AI 模型页保存后立即生效，不显示重启按钮。飞书推送按“应用凭证 → 绑定本人 → 启用推送”三步排列，按已保存状态标记完成步骤，未绑定时开关禁用（已开启的仍可关闭）。版本改为项 / 值列表。
- 比特地址并入监控窗口（2026-11-26 用户要求）：去掉“运行参数 → 比特浏览器”一页，比特地址、测试连接、保存放在“监控窗口”面板顶部一行，与窗口列表同在一个面板（`#bitbrowser-form.window-api` 与 `#windows-form.window-select` 两个表单并列，后者 `display: contents` 沿用面板的纵向间距）。地址行与下方分组筛选行同一格式：左侧控件，按钮收进靠右的 `.row-acts` 组；地址行的状态文字（`.msg`）放在下方单独一行、空时隐藏（2026-12-22 加下载按钮后中间放不下），窄时整组换行仍靠右，两行按钮右缘对齐；按钮依次为“下载比特浏览器”（`a.btn` 链接，`target="_blank"` 由 pywebview 交给系统浏览器打开推广链接）、“测试”、“保存”（2026-12-22 由“测试连接/保存地址”改名）（`footNote` 改为取表单内的 `.msg`）。保存仍走 `POST /api/settings`；`write_env` 同时更新界面进程的环境变量，窗口列表缓存又按地址区分，所以地址改动后立即 `refreshWindows(true)` 按新地址读取，并显示本页“重启生效”按钮（运行中的服务仍用旧地址）；地址未变只提示“已保存”。服务启动或重启成功（`renderStatus` 收到新的成功结果、操作不是 stop）时，`clearRestartHints` 收起各设置面板里显示着的 `[data-bridge]` 按钮，并把同一面板的 `.msg` 复原为 data-hint，失败时保留。
- 窗口标题（2026-11-26 用户要求，同日改为图标也不显示，参照 Telegram 只留三个按钮）：标题栏不显示图标和文字，但任务栏、Alt+Tab 仍要显示名称和图标。窗口标题为“闲鱼工作台 V版本”，`shown` 事件里 `desktop.hide_caption` 对窗口句柄（`window.native.Handle`）调用 uxtheme `SetWindowThemeAttribute(WTA_NONCLIENT, WTNCA_NODRAWCAPTION | WTNCA_NODRAWICON)`，加扩展样式 `WS_EX_DLGMODALFRAME`，`WM_SETICON` 清掉小图标（大图标保留给任务栏和 Alt+Tab），再 `SetWindowPos(SWP_FRAMECHANGED)` 重画；失败时照常显示。Win11 实测：只用 `WTNCA_NODRAWICON`，或只加样式并清小图标，标题栏都仍有图标，三者同时用才隐藏，浅色、深色标题栏均已核对。曾试过空标题，任务栏和 Alt+Tab 也随之没有名称，已弃用。2026-11-26 Win11 实测真实窗口：标题为名称、标题栏无文字。托盘提示和窗口标题使用同一产品名与版本。再次打开程序切回已有窗口靠命名事件，不依赖窗口标题。
- 程序图标（2026-11-26 用户要求自己设计、不与闲鱼官方冲突）：深色圆角底加黄色对话气泡，气泡内三个点表示“正在回复”；闲鱼官方是黄色底加鱼形字标，所以底色用深色，不用鱼形和“闲”字。`scripts/make_icon.py` 生成 `src/goofish_bridge/static/app.ico`（16～256 像素），用于任务栏与 Alt+Tab（`webview.start(icon=…)`，源码运行时也不再是 python.exe 图标）、托盘（`desktop.tray_image`）。界面左上角 Logo 是 `index.html` 里同样图形的内联 SVG（原“闲”字黄方块），改图形时两处同步。
- 本会话自动回复开关（2026-11-26 用户要求）：信息栏“本会话自动回复”卡片第一行为“自动回复”开关（`#chat-auto`）与“暂停 30 分钟”按钮，状态文字在下方。开关默认跟随账号：账号未开启时显示为关且禁用；账号开启时，关掉调用 `POST /api/pause {forever: true}`，`Store.pause_chat(forever=True)` 把 `paused_until` 记为 `store.PAUSE_FOREVER`（9999-12-31，经 `/api/status` 的 `auto_reply.pause_forever` 下发给界面），原因“本地界面关闭本会话自动回复”，直到打开（`/api/resume`）才恢复；调度仍只判断 `paused_until > now`，未改。限时暂停期间开关也显示为关，打开即恢复。“暂停 30 分钟”只在开关开着时出现；“恢复自动回复”只在人工优先时出现，用于取消人工优先。会话列表对一直关闭的会话标“已关闭”，限时暂停仍标“已暂停”。卡片内状态文字只在已关闭、暂停中、人工优先时显示，账号未开启和正常自动回复时为空并隐藏（`.mode-text:empty`）；输入框底栏原有的状态小字（`#mode-hint`）删除，“发送”按钮自身靠右。
- 账号栏全部账号入口（2026-11-26 用户要求，取代上文“布局”中的“全部账号”一行）：删掉店铺列表顶部的“全部账号”按钮，“店铺账号（N）”标题改为 `#rail-all` 按钮，放在可滚动的 `#rail-accs`（`.accs-box`）之外，店铺列表滚动时不动，“↑ 上方有新消息”提示条仍在列表区内、不压标题。点击 `selectAccount("")`；会话页且 `state.account` 为空时加 `.on`（与选中店铺同样浮起），右侧 `.count` 为全部店铺未读合计；无账号时禁用并显示勾选提示。窄屏（≤760px）账号栏横排时标题照常显示、不换行。
- 翻页栏格式（2026-11-26 用户要求）：五处页内分页（规则、商品资料、回复记录、监控窗口、闲鱼账号）统一为“上一页 / `#X-page` 第 X / Y 页 / 下一页 / 每页条数 / `#X-total` 共 N 单位”，单位沿用各列表（条、个商品、个窗口、个账号）；监控窗口的总数是当前分组筛选后的窗口数。
- 闲鱼账号分页（2026-11-26 用户要求）：设置页账号列表按编号排序后在页面内分页（`accountPager`，每页条数存数据目录 `ui_prefs.json` 的 `accountPageSize`，10 / 20 / 50）。`renderAccountSettings` 的重绘签名带上页码、每页条数、总数和本页账号，3 秒轮询内容不变时仍不重绘；翻页、改条数用 `state.status` 立即重绘，删除后总数变少时停在仍存在的最后一页。
- 关于页：“系统”下“关于”（`data-section="about"`）只显示当前版本，取自包元数据。
- 使用教程（2026-11-26 用户要求）：“系统”下依次为“使用教程”（`data-section="guide"`）、“切换主题”、“关于”（2026-11-26 用户要求调整顺序并把“主题”改名“切换主题”），静态内容写在 `index.html` 的 `#guide-detail` 里，分首次使用、回复客户、自动回复怎么工作、回复规则、商品资料、知识库、系统设置、日常使用、常见问题九节；`app.js` 按每节标题生成卡片（2026-11-26 用户要求，教程太长要一直滑动），点卡片只显示该节，“返回”或再点左侧“使用教程”回到卡片列表。新增一节只需加一个 `section.group`，卡片自动生成。给使用者的说明以此为准，不再另附介绍文档；README 与 docs 面向开发者。**功能、默认参数（如 5 秒合并、30 秒人工优先、议价 3 次）或界面文字改动时须同步修改教程。**
- 界面记忆项持久化（2026-11-26 用户要求，含主题切换）：“系统”下加“主题”（`data-section="theme"`），分段按钮“跟随系统 / 浅色 / 深色”（`[data-theme-value]`），点选即生效。主题、五处每页条数（`rulePageSize` `itemPageSize` `decisionPageSize` `accountPageSize` `windowPageSize`，10/20/50）、会话页折叠（`fold: {list, ctx}`）、商品同步勾选的账号（`syncAccounts`）统一存数据目录 `ui_prefs.json`（`ui_prefs.py`，按项白名单校验，无效项丢弃、文件损坏按默认），只有本人再改才变。经 `POST /api/ui/prefs {key, value}` 逐项保存（读改写加锁），保存失败时提示，主题退回原值。不用 localStorage：桌面窗口每次启动端口随机、pywebview 为无痕模式，localStorage 重启即丢（原 `ui.*` 各项即如此）。服务端返回 `index.html` 时把 `__THEME__`、`__PREFS__` 替换为保存的值写进 `<html data-theme data-prefs>`（JSON 经 `html.escape`），`app.js` 开头同步读入 `prefs`，首次绘制即为所选主题；折叠状态打开页面时与已存相同不写回。`app.css` 深色变量写两份——`@media (prefers-color-scheme: dark)` 下的 `:root:not([data-theme="light"])` 与 `:root[data-theme="dark"]`，改深色配色时两段须同步。窗口底色：WebView2 画出页面前显示窗口底色，pywebview 默认白色，用户实测打开时闪白；`desktop.window_background` 按保存的主题（跟随系统时读注册表 `AppsUseLightTheme`）取 `CANVAS_COLORS`（与 `--canvas` 一致）传给 `create_window(background_color=…)`。曾试过窗口隐藏到页面载入后再显示，WebView2 显示瞬间仍闪白约 0.1 秒，已弃用。系统标题栏（2026-11-26 用户要求跟着程序主题走）：`desktop.set_title_bar_dark` 用 `DwmSetWindowAttribute(DWMWA_USE_IMMERSIVE_DARK_MODE)`（先试 20，旧版 Win10 为 19）再 `SetWindowPos(SWP_FRAMECHANGED)` 重画；窗口 `shown` 时按已存主题设置，设置页切换主题时 `ui_prefs.save` 通知 `ui_prefs.listeners`，桌面进程随即更新（窗口关闭时移除回调）。系统不支持时标题栏保持原样。选“跟随系统”时程序运行中改 Windows 深浅色：页面由 CSS 跟随，`app.js` 监听 `prefers-color-scheme` 变化后再保存一次 `theme: system`，桌面进程据此重读注册表更新标题栏。
- 规则页表格（2026-11-24）：除关键词、回复两列（`td.wrap`）外，范围、匹配、状态、每会话一次和操作列不换行并收缩到内容宽度（`#tab-rules .table td:not(.wrap)`），避免长回复把“精确”“启用”挤成两行。
- 折叠（2026-11-24）：会话列表标题行左侧按钮把列表收起为 64px 头像窄栏（网格列宽由 CSS 变量 `--list-w` 控制，收起时隐藏标题、搜索、状态筛选和正文，悬停显示昵称与预览，点头像照常切换会话；手机宽度上下排列时不生效）。宽屏（≥1360px）下订单卡片标题旁的按钮收起整个信息栏，聊天标题栏“订单/商品”按钮随之显示并用于展开；窄屏仍为抽屉（`ctx-open`），两套按钮由 `app.js` 按同一阈值的 `matchMedia` 区分。两栏折叠状态存数据目录 `ui_prefs.json` 的 `fold`（见“界面记忆项持久化”），保存失败时只在本次生效。
- 左侧菜单（2026-11-24）：“规则”“记录”“设置”改名为“回复规则”“回复记录”“系统设置”（设置页标题同改），界面提示与 README 中的页面名随之更新；本文其余各处的旧名均指同一页面。
- 桌面窗口：默认 1440×900（四栏同时显示），屏幕较小时按屏幕留边缩小（`desktop.window_size`，取 `webview.screens` 失败时用默认值），最小 1100×680。
- CSP 为 `default-src 'self'`，页面不能有内联 `style` 属性；头像底色等动态样式由脚本经 `element.style` 设置。2026-11-24 用模拟库（12 个账号、多种订单状态）和无头 Edge 核对 1440×900 与 1200×760 两种尺寸、账号切换、状态筛选、选中置顶、发送回复、运行状态弹层、设置页和窄窗口抽屉，页面无脚本错误。
- 买家头像（2026-11-24 加，2026-11-26 去掉）：曾按买家 UID 查个人主页头部接口取头像，在用户电脑上触发平台验证（见“程序直连的平台接口”），已去掉。会话列表与聊天标题栏的买家头像只显示昵称首字；`customer_avatars` 表在启动迁移时删除，`list_chats` 不再返回 `customer_avatar`，主进程收到 `customer_avatar` 事件按未知事件拒绝。评估过 `session.sync` 的 `session.userInfo.logo`：实测只回最近 10 个会话、多为系统通知，未采用。
- 本店头像（2026-11-24）：左侧账号栏与设置页账号列表用本店真实头像，没有头像或加载失败时退回“按编号取色 + 店铺名首字”（alicdn 对失效图片回 404 附 1×1 透明 GIF，不触发 error，界面按加载后宽度 ≤1 判定失败，`app.js` 的 `avatarImage`/`shopAvatar`）。聊天记录气泡曾在两侧显示双方头像，2026-11-26 本人要求取消：气泡不带头像，买家靠左白底、我方靠右黄底、系统提示居中，已足够区分。
  - 获取：个人主页头部接口 `mtop.idle.web.user.page.head`，参数 `{"self": true}`（2026-11-24 用 A3 实测），头像在 `data.module.base.avatar.avatar`，`messages.profile_avatar` 只接受 `*.alicdn.com` 并把 http 补成 https。主进程启动账号进程时按 `Store.own_avatar_due` 传入 `own_avatar_due`：还没查过或 `accounts.avatar_at` 早于 `OWN_AVATAR_REFRESH_SECONDS`（30 天，2026-11-26 本人要求拉长）才查。`avatar_loop` 等首次在线且未人工暂停时查一次；熔断中跳过；失败（含风控）只记日志、不写账号熔断，下次启动再查。
  - 存储：`accounts.avatar_url` 与 `accounts.avatar_at`（启动迁移补列；补 `avatar_at` 时已有头像的账号按刚查过计），由非可靠事件 `account_avatar` 经 `Store.set_account_avatar(key, uid, url, nickname)` 写入并记查询时间，只更新编号与 UID 一致且未删除的账号，非 https 或超长地址记空；查到没有头像也记时间，30 天内不再查；查询失败保留旧值。`GET /api/status` 的 `accounts[].avatar_url` 下发给界面。
  - 闲鱼昵称（2026-11-25）：本人要求界面只显示闲鱼昵称，编号 A1、A2 只在程序内部引用。同一回包的 `data.module.base.displayName`（A3 实测）由 `messages.profile_nickname` 读取（去首尾空白，超过 50 字或非字符串记空），随 `account_avatar` 事件的 `nickname` 字段上报；`set_account_avatar(key, uid, url, nickname)` 在昵称非空时同时写 `accounts.nickname` 与显示名称 `accounts.name`，为空时两者都保留旧值。`bind_account` 每次启动用比特窗口名更新 `name`，但已有昵称的账号保持昵称；因此首次上线前显示窗口名，之后飞书卡片、提醒、回复记录与界面都显示昵称。`nickname` 列直接写在建表语句中，本人决定不做旧库升级。界面 `app.js` 的 `accountName(key)` 从状态取名称，账号栏提示、删除确认、设置页账号行、规则范围与账号下拉框、商品列表“账号”列与“所属账号”、同步商品下拉框均只显示名称；状态里的名称变化时重绘商品与规则列表。重名账号不区分（本人决定，人工可分辨）。
- 会话列表选中不置顶（2026-11-24）：取消“当前会话固定第一位、点击后滚回顶部”，只保留未读在前。

## 回复规则内置与合并列表（2026-11-25）

- 内置规则：`Store.ensure_builtin_rules` 取代原 `seed_common_rules`，桌面界面服务启动时（`web_api.serve`，在 Store 线程）调用一次。以 `runtime_flags.builtin_rules_seeded` 为标记只写一次：规则库为空时写入 `reply_rules.COMMON_KEYWORD_RULES` 与 `COMMON_DEFAULT_REPLY`，已有任何规则时只打标记；用户删除内置规则后不再补回。不放在 `Store.__init__`，避免测试和消息桥进程的新库被动写入。`POST /api/rules/seed` 与界面“写入常见模板”按钮删除。不做旧库迁移。
- 规则页：关键词回复与默认回复合并为一张表，列为类型、范围、关键词、匹配、回复、每会话一次、状态，不适用的列显示“—”。关键词回复按创建先后在前，默认回复按商品、账号、全局在后；顶部“全部 / 关键词回复 / 默认回复”标签筛选并显示数量。底部翻页，每页 10 / 20 / 50 条（数据目录 `ui_prefs.json` 的 `rulePageSize`）。只保留一个“新增规则”按钮，弹窗里选类型（默认跟随当前筛选标签），编辑时类型不可改。`GET /api/rules` 返回结构不变，合并、筛选、分页都在前端完成。

## 会话列表的备注与小旗（2026-12-29）

- 本地表 `chat_notes` 以 `(account_key, account_uid, cid, customer_uid)` 为主键。同一买家的不同会话各自保存标记。清理过期消息后原会话再次出现时仍可看到标记，删除店铺通过外键级联清除。数据库版本仍为 4。
- 旧表 `customer_notes` 没有记录原始会话编号。首次升级时，为该店铺该买家当前有可信消息的每条会话分别复制一份旧标记，保留旧表。复制与写入 `runtime_flags.chat_notes_migrated` 标记在同一事务完成。日常读写只用新表，后续新会话不会继承旧标记，删除后重启也不会补回。
- `POST /api/chats/note` 接收 `account`、`account_uid`、`cid`、`customer`、`flag` 和 `note`。保存和删除前均核对账号绑定与会话中的可信消息。小旗可选 `red`、`orange`、`yellow`、`green`、`blue`、`purple` 或空串，备注为最多 200 字的单行文字。两者都留空时仅移除目标会话的标记。
- `GET /api/chats` 通过一次左连接返回 `customer_flag` 和 `customer_note`，缺省为空串。备注仅供本地列表展示，不写入聊天记录、回复任务、飞书卡片或 AI 上下文。
- 弹窗绑定右键点中的会话，不切换聊天或标记已读。按回车或点“保存”更新标记。“保存”右侧的“删除”在有已保存的备注或小旗时可用，再点“确认删除”一并移除两者。成功后按完整会话标识更新对应行，忽略操作完成前发出的列表查询结果。请求失败时保留草稿。列表折叠时保留头像小旗，悬停可看备注。

## 聊天图片预览（2026-12-28）

买家和卖家从闲鱼 App 发送的图片、本地发送的图片都由 `chatImage` 生成缩略图。鼠标停留 180 毫秒后，工作台根节点下的 `#chat-zoom` 复用缩略图的 CDN 或 `blob:` 地址，按窗口大小等比显示，避开聊天区裁切。悬停时浮层不拦截鼠标，移出、滚动聊天记录或重绘消息时收起。点击缩略图后固定浮层，长图在浮层内滚动，再次点击或按 Esc 关闭。预览不改变气泡布局，也不调用复制和另存图片的接口。

## 全局右键菜单与聊天图片拖出（2026-12-28）

- 桌面窗口：pywebview 非调试模式关闭 WebView2 默认右键菜单（与开发者工具绑定，不打开），并默认拦截图片拖动、取消下载。`desktop.run_desktop` 以 `draggable=True` 创建窗口，并设 `webview.settings["ALLOW_DOWNLOADS"] = True`：页面触发的下载由 pywebview 弹出 Windows 保存对话框（默认“下载”文件夹，取消即不保存）。
- 客户图片取回：页面 CSP 的 `connect-src` 只允许本机，前端拿不到 CDN 图片字节。新增 `GET /api/chat-image?url=`（需令牌），复用 `media.download_customer_image`（只接受 https://img.alicdn.com、不跟随重定向、10 MiB 与 60 秒上限，WebP 转 PNG/JPEG），按实际内容返回 `image/png` 或 `image/jpeg`；地址不合格或下载失败统一返回 404“图片获取失败，请到闲鱼查看原图”。本地发出的图片仍用 `/api/outgoing-image`。
- `app.js` 在文档上监听 `contextmenu`，动态列表也使用同一套菜单。右键点中的字段与选区相交时复制所选文字，可跨多条消息或单元格。无选区时复制该字段，保留被省略的正文，排除同格标签和按钮。下拉框只复制当前选项的显示文字。菜单打开时固定文本，轮询重绘不会改变复制内容。
- 会话行和商品卡片优先处理右键。会话行把复制入口放在小旗和备注上方，复制时保留未保存的修改。商品卡片保留两种打开方式和复制链接，另可复制标题或价格。
- 输入框优先复制选中文字，未选中时复制整个值。只读或禁用的字段不提供剪切、粘贴，密码框与 API 密钥框即使切换到明文也不提供剪切、复制。可编辑的文本框在剪贴板写入成功且原内容和焦点未变时才删除选区。仅回复框接受粘贴图片。
- 打开模态框后将 `#chat-menu` 和 `#toast` 按需移入弹窗，避免遮罩拦截。点击其他位置、滚动、窗口失焦、缩放或关闭弹窗时收起菜单。菜单打开时按 Esc 只关闭菜单。
- 右键聊天图片显示“复制图片”“图片另存为…”。图片元素带 `data-fetch`（客户图片为 `/api/chat-image`，本地发出的为 `/api/outgoing-image`；`blob:` 不在 CSP `connect-src` 内，不能直接读缩略图地址）与 `data-at`（消息时间）。复制图片经 canvas 转 PNG 后写入剪贴板，另存为用 `<a download>` 触发下载，文件名“闲鱼图片_年月日_时分秒.jpg/png”，blob 地址 10 分钟后释放（保存对话框确认后才读取）。2026-11-25 用模拟库与 Edge 核对复制文字、复制所选、复制图片（剪贴板为 image/png）与两类图片另存。
- 拖出图片：不另写拖放代码，`draggable=True` 后由 WebView2 自带的图片拖放生成文件。2026-11-25 在真实 pywebview 窗口核对：图片 `dragstart` 不再被拦截，复制图片后系统剪贴板有图，另存为弹出 Windows“另存为”对话框且取消不报错；拖到窗口外经用户手动确认可用。
