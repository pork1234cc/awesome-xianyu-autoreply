# 开发指南

面向维护者：环境搭建、源码运行、诊断、测试，以及开发中积累的决策和教训。模块设计与数据流见 [架构说明](architecture.md)；使用者的操作说明只在程序内“系统设置 → 使用教程”，改功能、参数或按钮名时同步修改 `src/goofish_bridge/static/index.html` 的教程面板。

## 环境要求

| 依赖 | 说明 |
| --- | --- |
| Windows 10/11 | 进程管理、桌面窗口和托盘只按 Windows 实现 |
| Python 3.12 | 项目 `.venv` 使用 3.12.14；包声明最低 3.11 |
| [uv](https://docs.astral.sh/uv/) | 按 `uv.lock` 安装锁定依赖 |
| Node.js | 用于接口签名（`node` 可调用即可） |
| 比特浏览器 | 必需，账号只通过比特窗口建立；需开启 Local API（默认 `http://127.0.0.1:54345`） |
| WebView2 | 桌面窗口依赖，Windows 10/11 通常自带 |

## 安装依赖

```powershell
uv venv --python 3.12.14 .venv
uv sync --locked --extra dev            # 开发与测试
```

分发包名仍为上游的 `goofish-cli`，不要用 PyPI 上的同名包替代。不要在正式服务运行时改动其虚拟环境。

## 打包与发布

本地和 GitHub Actions 使用同一份 [PyInstaller 配置](../scripts/XianyuWorkbench.spec) 和 [打包脚本](../scripts/build_windows.py)。在 Windows x64 项目根目录运行以下命令。

```powershell
uv sync --locked --extra dev --group build
.\.venv\Scripts\python.exe scripts/build_windows.py
```

打包脚本在 `build` 下的独立目录调用 PyInstaller，随后用生成的程序离线检查文件名、窗口标题、版本号、界面资源、内置 Node.js 签名、Playwright 驱动、飞书 SDK 和管理子进程。自检通过后，文件放到 `dist/闲鱼工作台.exe`。已有同名文件时保留原件，新文件放到 `dist/windows-<随机标识>/闲鱼工作台.exe`，以脚本最后输出的路径为准。只上传 EXE，避免外发运行数据。

将 [Windows EXE 工作流](../.github/workflows/windows-exe.yml) 随代码推送到默认分支后，可按需选择以下方式。

- **试用构建**　在 GitHub 的 **Actions → Windows EXE → Run workflow** 选择分支，完成后在该次运行的 **Artifacts** 中下载 EXE。手动运行不会发布版本。
- **正式发布**　先更新 `pyproject.toml` 的版本号并同步 `uv.lock`，再从包含这些改动的提交创建对应标签，在 **Releases → Draft a new release** 中选择标签并点 **Publish release**。工作流按标签对应的代码构建，成功后自动将 EXE 添加到该 Release 的 **Assets**。仅推送标签不会触发构建。
- **手动上传**　在 Release 草稿中附上本地构建的 EXE，再发布。若附件名为 `闲鱼工作台.exe`，工作流会跳过自动构建和上传。

自动上传使用仓库自带的 `GITHUB_TOKEN`，只有上传任务申请 `contents: write`。若仓库禁止写入或启用了不可变发布，请在发布草稿前手动附上 EXE。

## 源码运行

```powershell
# 桌面界面（独立进程，可在界面里启停服务）；--browser 改用系统浏览器打开
.\.venv\Scripts\python.exe -m goofish_bridge desktop

# 不开界面，前台运行服务：先同步设置页勾选的窗口，再启动对应账号
.\.venv\Scripts\python.exe -m goofish_bridge run
.\.venv\Scripts\python.exe -m goofish_bridge run --accounts A1 A2

# 测试模式：只收发指定测试客户，使用独立的 data/bridge-test.sqlite，限时 300 秒
.\.venv\Scripts\python.exe -m goofish_bridge run --accounts A1 --test-customer-uid 测试客户UID --duration 300

.\.venv\Scripts\python.exe -m goofish_bridge status          # 读正式库的账号状态
.\.venv\Scripts\python.exe -m goofish_bridge stop            # 请求安全退出
.\.venv\Scripts\python.exe -m goofish_bridge doctor          # 本地准备检查，退出码 2 表示有未通过项
.\.venv\Scripts\python.exe -m goofish_bridge sync-accounts   # 只同步账号，不启动服务
```

- 所有命令默认使用当前目录下的 `data`，在子命令前加 `--data 路径` 可指定其他数据目录。
- 同一数据目录只运行一个服务实例；服务运行期间不能执行 `sync-accounts`。
- 界面的启动、停止、重启和托盘“停止并退出”都经 `scripts/bridge_control.py`（start / stop / restart / status / doctor），打包版以 `--bridge-control` 参数转入。
- 测试模式也会真实发送回复，只对本人控制的买家小号使用；测试库的飞书卡片不能在正式模式中回复。

## 参数与数据目录

运行参数只有一个来源：`src/goofish_bridge/defaults.py` 的 `DEFAULTS`，不读取任何配置文件。界面可改的项写入 `data/.env`，读取优先级为进程环境变量 > `data/.env` > 内置参数。

| `.env` 变量 | 设置页位置 | 生效 |
| --- | --- | --- |
| `BITBROWSER_API_URL` | 监控窗口 → 比特地址 | 重启服务 |
| `BITBROWSER_SYNC_CONCURRENCY` | 消息同步 → 同步并发数 | 重启服务 |
| `AI_BASE_URL`、`deepseek_api`、`deepseek_model`（生效的一套） | AI 模型 | 立即（服务按 `.env` 修改时间重读） |
| `AI_KEY_<服务商>`、`AI_MODEL_<服务商>`、`AI_URL_CUSTOM` | AI 模型（各服务商保存的值） | 只在切换服务商时读取 |
| `FEISHU_ENABLED`、`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`OPEN_ID` | 飞书推送 | 重启服务 |

实例目录（EXE 所在目录或源码项目根）下只有程序和 `data`：

| 路径 | 内容 |
| --- | --- |
| `data/accounts/A*/` | 每账号的加密凭据、UID 绑定、设备 ID 与 IM Token |
| `data/bridge.sqlite` | 正式业务库：会话、路由、回复任务、规则、商品资料、发货记录 |
| `data/bridge-test.sqlite` | 测试模式的数据 |
| `data/.env` | 设置页保存的地址、密钥与飞书凭据（首次保存时创建） |
| `data/知识库.md` | 店铺知识库 |
| `data/monitored_profiles.json` | 勾选的监控窗口 |
| `data/feishu-binding.json` | 本人飞书私聊绑定 |
| `data/feishu-owner.json` | 扫码创建机器人的扫码人（自动绑定用） |
| `data/feishu-products/<应用标识>.json` | 按飞书应用隔离的加密多维表格定位信息和创建进度，依赖本机与当前 Windows 用户 |
| `data/logs/` | `bridge.log`、`worker-A*.log` 与最近一次后台启动输出 |

另有窗口列表缓存、界面偏好、运行状态和锁文件。`data` 整体含密钥和私密数据，不要提交或外发；数据库与 WAL、`device.json`、`im_token.json` 不是缓存，不要为解决登录问题清空。备份或迁移先停服务再整体复制 `data`。

## 诊断工具

以下命令直接连闲鱼或飞书，只在排障时使用。**正式服务在线时不要对同一账号另建 IM 连接**，会挤掉正式连接并引发认证失败。

| 命令 | 用途 |
| --- | --- |
| `probe-watch --account A1 --seconds 120` | 单账号监听，注册成功、完成服务端同步位置确认并收到 `/s/vulcan` 后报告就绪 |
| `probe-route --account A1 --marker 随机标记` | 匹配测试客户发来的标记，输出会话与客户 ID |
| `probe-history --account A1 --cid 会话ID` | 有界历史查询（最多 5 页、每页 20 条、60 秒） |
| `probe-roundtrip --account A1 --cid … --customer-uid … --text … --confirm-test-target` | 向本人测试客户的已有会话收发一次 |
| `bind-feishu` / `probe-feishu` / `feishu-test-message` | 命令行绑定飞书、核对直接引用事件的 `parent_id` |
| `export-samples --output data\samples-编号.jsonl` | 导出脱敏协议结构（不覆盖已有文件） |
| `scripts/probe_bitbrowser_proxy.py --account A1` | 匿名验证窗口代理到闲鱼的 TLS 与 WSS 握手，不带 Cookie |

探针数据写入 `data/probe.sqlite`，与正式库分离。

## 测试与检查

```powershell
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/check_sensitive_identifiers.py   # 扫描已跟踪文件中的账号与会话 ID
```

CI（`.github/workflows/ci.yml`）分三组：Windows 上跑 Ruff 与生命周期测试、Ubuntu 上扫描敏感标识、Ubuntu 3.11/3.12 跑全量测试。自动测试只证明本地行为，长期在线、客户实际收件仍需真机核对；真机测试只用本人控制的账号与买家小号。

## 版本号

版本号只在 `pyproject.toml` 维护，程序和窗口标题都从包元数据读取。

## 关键决策

- **底座**：选本仓库而非 xianyu-auto-reply——后者需要 MySQL、Redis 和多服务，代理失败会回退直连，扫码、续期、过滑块不走账号代理。只借鉴其规则设计思路，不复制代码（对方 AGPL-3.0，本仓库 Apache-2.0）。
- **账号来源**：账号、代理和 UA 只来自比特窗口，按窗口 ID 操作；读取失败不回退直连，不另设手工代理。
- **不新增直连业务接口**：程序直连 `mtop.taobao.idle.pc.detail` 曾在 6 秒内触发风控。商品信息来自本地商品资料和比特窗口页面自己加载的数据；手动“无需物流”发货（`mtop.taobao.idle.logistic.consign.dummy`）是本人批准的唯一例外，网页版闲鱼没有发货入口。
- **固定路由**：账号、客户、会话由持久化映射决定，模型只生成正文；不按昵称或“最近聊天的客户”猜测目标，飞书只认直接引用的 `parent_id`，不用 `root_id` 兜底。
- **结果未知不重发**：`SERVER_ACCEPTED` 只表示服务端接受；请求已发出但结果不明记为 `UNKNOWN`，由本人核对。AI 生成可有界重试，但生成重试不等于重新发送。
- **数据库只追加**：新增数据都用追加列和独立表，`user_version` 保持 4，旧版本仍能打开同一数据库。
- **规则匹配**：包含匹配之外增加精确匹配，避免问候语抢答带实际问题的消息。
- **AI 隔离**：AI 网络独立配置，不继承任何闲鱼账号的 Cookie、代理或身份，只提交生成回答所需的内容。

## 协议与平台要点

- IM 请求的 `mid` 与客户端 UUID 有固定格式，换成普通 UUID 后历史查询不再返回匹配回包；现由 Python 按原 JS 格式生成。
- 连接建立时按 `/reg` → `getState` → `ackDiff` 的顺序逐步等待成功回包。同步确认使用服务端返回的完整位置，不根据本机时间生成。同步位置与推送帧的 200 回执分别处理。
- 比特已登录但工作台反复重连时，先查对应账号日志。出现“IM 同步位置无效”表示注册和位置查询已成功，本地校验未通过。日志只记录校验原因。整数 `pts = -1` 的完整同步回包按[同步位置规则](architecture.md#im-长连接同步位置)原样确认，仍需核对确认是否成功。
- 排查在线漏收时，按账号核对日志中的“收到 IM 重新同步指令”和“IM 服务端同步位置已确认”，再用消息标识核对实际入库。数据项为零不能单独证明异常。历史查询拒绝和同步位置接口拒绝应分开判断。
- 排查补查结果时，查同账号的“在线核对”“历史同步未完整”和心跳异常。普通定时核对没有变化时不逐轮写日志。`tests/test_online_recovery.py` 用模拟连接和临时数据库覆盖六账号并发、静默漏推、重同步、坏包、补查流控和历史延迟。
- 收发必须复用同一条 WebSocket；另开发送连接会让原监听断开。读帧与处理推送分开，回包立即交付，推送入库成功后才 ACK。
- 空会话的历史回包可能省略 `userMessageModels`，只有 `hasMore=0` 且 `degradeFailover=0` 时才认定为空历史。
- 闲鱼会以买家 UID 推送系统提示（如“[不想宝贝被砍价?设置不砍价回复]”），不能只靠发送者区分买家消息。
- 程序设备 ID 与比特浏览器指纹不是一回事；更换代理或 UA 不要重置设备 ID 或 IM Token。
- 比特实时 Cookie 接口参数是 `browserId`；接口可能把分区 Cookie 与旧非分区 Cookie 一起返回，须按闲鱼站点分区选取。Cookie 为空、过期或读取异常都不能直接认定窗口已退出登录。
- 比特窗口详情接口很慢（5～30 秒），窗口列表依赖比特自家服务器；只读接口遇 429 有界退避，超时等 5 秒重试一次。比特对窗口打开次数有限制，续登重试间隔逐轮加长。
- websockets 15 走 SOCKS5 时会把 URL 编码后的认证串原样发送，需在连接子类中解码。
- 飞书 SDK 断开时须先取消并回收接收协程再关闭连接；被取消的心跳任务抛 `CancelledError`（BaseException），不被 `except Exception` 捕获。

## 待真机验证

- 商品 ID：从会话激活事件 `sessionInfo.extensions.itemId` 读取，代码已完成，待买家小号从商品页发消息核对。
- 手动发货：用测试订单在界面手填订单号真实发货一次；订单号自动识别待下次付款时核对是否自动带出。
- 飞书断网重连：`listen()` 被取消任务导致不重连已修，待重新启用飞书后验证。

## 踩过的坑

- **循环回复（2026-11-20）**：我方回复提到价格后，闲鱼以买家身份推送“不砍价”系统提示，被当成议价消息，2 条买家消息引出 7 条自动回复。凡是“收到消息→自动发消息”的链路都要有会话级频率兜底。
- **服务自行退出（2026-11-21）**：主进程每 2 秒替换 `runtime-state.json`，界面同时读取时 Windows 报 `PermissionError`，未捕获导致整个服务退出。心跳写入被拒时跳过本次；单条异常事件也要逐条隔离，不能让主循环退出。
- **跨层配置被覆盖（2026-09-19）**：发送限流在 Worker 构造期间被初始化两次重置为 1 条/分钟，而测试把初始化替换成空操作绕过了这个副作用。改跨层配置要追踪全部赋值与启动顺序，测试替身要保留影响被测行为的副作用。
- **消息 ID 生成拖慢入库**：每次生成 mid 都新起 Node 进程（约 0.3 秒），一轮近 2 秒；改用 Python 生成。优化连接或签名耗时前先核对请求顺序，部分时序曾隐性依赖这段延迟。
- 标准库 HTTP 服务拒绝过大请求时若不读完请求体，Windows 客户端收到连接重置而不是 413；拒绝前先有界读完请求体。
- `pytest ... | tail -1 && git commit` 管道会吞掉失败退出码，曾在测试失败时照常提交；串联提交先 `set -o pipefail`。
- Bash 工具会把双反斜杠收成单反斜杠，heredoc 写补丁时 `\n`、`\t` 会落成真实换行和制表符；含反斜杠的改动用 Edit 工具。
- Windows 默认 GBK：读写文本显式 UTF-8；Unix 的 `0600` 权限断言不代表 Windows ACL，只在非 Windows 执行。
- `memory/`、`output/` 为本机笔记与素材，不纳入提交。

## 高频问题记录

- 比特窗口已登录时，`AUTH_REQUIRED` 不能直接解释成账号掉线：先核对绑定窗口、实时 Cookie 与已同步快照的差异，Token 快照过期不等于浏览器登录失效。
- 凭据诊断必须复用生产接口参数与进程边界：`load_session` 含同步 Playwright 调用，要在事件循环外执行，各账号在独立进程初始化。
- 后台启动不能仅凭启动参数断言无弹窗：要核对主进程与子进程的控制台归属，并在启动器退出后复查心跳；数据库里的 ONLINE 不能代替进程存活证据。
- 单条命令被工具拒绝，不能推断整个文件系统禁止该操作；报告可验证的事实并给出替代做法。
