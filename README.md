<div align="center">

# 闲鱼工作台

多账号闲鱼客服桌面工具：关键词、AI 与默认回复自动应答，本地工作台集中查看和人工回复。

![Platform](https://img.shields.io/badge/platform-Windows-0078D6)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)
![License](https://img.shields.io/badge/license-Apache--2.0-blue)

</div>

## 简介

闲鱼工作台把多个闲鱼账号的买家消息集中到一个本地桌面窗口，按规则或 AI 自动回复，需要时人工接手。账号通过比特浏览器窗口接入，每个账号使用独立进程、独立凭据和窗口自带的代理与 UA。

本项目基于 [fancyboi999/goofish-cli](https://github.com/fancyboi999/goofish-cli) 二次开发，保留其闲鱼认证、接口签名与消息协议层，裁剪了商品管理、搜索、MCP 等能力，在此基础上实现多账号消息服务、自动回复和桌面界面。

## 功能特性

- **多账号接入**：在设置页勾选比特浏览器窗口即建立账号，按闲鱼 UID 去重；登录态失效时用记忆登录“快速进入”自动续登。
- **自动回复**：关键词（商品 > 账号 > 全局）→ AI → 默认回复；连发只回最新一条，议价由 AI 应对 3 轮后固定回复，防循环与频率兜底。
- **AI 回复**：可选用本机已登录的 Codex、Claude Code 或 Antigravity CLI，也支持 DeepSeek、通义千问、豆包、Kimi、智谱 GLM、硅基流动、MiniMax 和自定义 OpenAI 兼容接口。回复时参考商品资料与店铺知识库，知识库“整理”从聊天中提取待补充的问答。
- **人工优先**：本人在闲鱼 App 或界面回复过的会话，买家新消息先等 30 秒，无人回复再自动接手。
- **桌面工作台**支持收发图片和商品卡片。可从当前店铺同步的在售商品中搜索并发送，点击卡片在绑定的比特窗口查看详情，右键可用系统浏览器打开或复制链接。保留头像、待回复标记和深浅色主题。
- **商品与订单**：同步在售商品的标题、价格和描述；识别订单号，手动“无需物流”发货。
- **飞书推送（可选）**：外出时把买家消息推到飞书机器人私聊，引用卡片即可回复；与自动回复二选一。
- **商品发布**支持按一个或多个店铺筛选飞书待发布商品，展开查看商品详情和待检查原因。
- **可靠投递**　会话与回复任务持久化，支持限流、风控熔断和断线重连。各账号在线时每 45 秒错峰核对会话，按需补拉缺失消息。发送结果不明时不自动重发。

## 环境要求

- Windows 10/11（含 WebView2）
- [比特浏览器](https://www.bitbrowser.cn/)，开启 Local API，窗口内已登录闲鱼账号
- 仅从源码运行时需要 Python 3.11+（推荐 3.12）、[uv](https://docs.astral.sh/uv/) 和 Node.js

## 快速开始

### 下载 Windows x64 版

在 [最新版本](https://github.com/pork1234cc/awesome-xianyu-autoreply/releases/latest) 的 **Assets** 中下载 Windows x64 单文件程序，放到有写入权限的独立文件夹，双击打开。新包名为 `闲鱼工作台.exe`，旧版本可能使用英文文件名。程序自带 Python 和 Node.js。

升级前从托盘选择“停止并退出”，备份同目录下的 `data`，再替换 EXE。运行期间请勿改名或移动 EXE，启动、停止及重启服务都需要按原路径调用它。

选用本机 CLI 时，先单独安装并登录对应工具。在“系统设置 → AI 模型”中选择已检测到的 CLI，模型名可留空。点击“测试”确认可用后保存。检测不会调用模型，测试和使用会消耗相应账号额度。自动回复和知识库整理可能通过 CLI 将聊天、商品资料和知识库发送到云端。

### 从源码运行

```powershell
git clone https://github.com/pork1234cc/awesome-xianyu-autoreply.git
cd awesome-xianyu-autoreply
uv sync --locked --extra dev
.\.venv\Scripts\python.exe -m goofish_bridge desktop
```

### 首次设置

1. 在“系统设置 → 监控窗口”勾选要接入的比特窗口并保存，点“启动”。
2. 按需填写“系统设置 → AI 模型”，在服务面板打开“全部账号自动回复”（默认关闭）。

详细操作见程序内“系统设置 → 使用教程”。运行数据保存在 EXE 同目录或源码项目根的 `data` 文件夹，包含凭据和聊天记录，请勿上传。更多命令见 [开发指南](docs/development.md#源码运行)。

## 配置

不需要配置文件。运行参数内置在 [`src/goofish_bridge/defaults.py`](src/goofish_bridge/defaults.py)，使用者可调的项都在界面“系统设置”中填写，保存到 `data/.env`：

| 设置页 | 内容 |
| --- | --- |
| 监控窗口 | 比特 Local API 地址、要接入的窗口 |
| AI 模型 | 选择 API 服务商，或选用本机已登录的 Codex、Claude Code、Antigravity CLI。选“不使用 AI”时只用关键词和默认回复 |
| 消息同步 | 历史同步天数、消息保留天数、同步并发数 |
| 飞书推送 | 应用凭证、绑定本人、启用推送、管理商品发布表 |

### 飞书机器人（可选）

1. 先停止服务，在“系统设置 → 飞书推送”点“扫码创建”，用飞书 App 扫码，按页面提示创建机器人。所需权限、长连接事件与卡片回调由飞书自动配好，无需去开放平台设置或发布版本。
2. 创建后机器人会私聊你，在飞书里回复任意内容即完成绑定。
3. 打开“启用飞书推送”并保存，启动服务。

不支持手动填写 App ID、App Secret；更换机器人时点“重新扫码”，旧绑定自动备份。

### 查看待发布商品

1. 在“系统设置 → 飞书推送”底部管理所有店铺共用的「商品发布」表。已有机器人显示“已绑定”时，可直接点“新建数据表”，无需重新扫码或开启推送。新机器人扫码后会自动建表。若提示应用权限不足，给原应用开通多维表格读写权限（`bitable:app`）并发布版本后重试。
2. 每行填一件商品，填写店铺对应的比特窗口序号。发布状态留空或选“待发布”。旧表缺少“规格”和“发布状态”也能查看。
3. 点左侧“商品发布”，点店铺单选或勾选多家店铺。程序沿用已有的比特窗口绑定。点“刷新”重新读取，展开商品可检查图片名称、服务、发货设置、所在地和缺项。
4. 每店数量、每店间隔、并发窗口数和无头模式只保存在本机，不影响列表。查看商品不会回写飞书或提交到闲鱼。点“返回会话”继续之前的聊天。

## 项目结构

```text
├── src/
│   ├── goofish_bridge/      # 消息服务、自动回复、桌面界面
│   │   ├── supervisor.py    # 主进程：账号进程管理、数据库唯一写入方
│   │   ├── account_worker.py# 每账号一个进程：IM 长连接收发、补拉、续登
│   │   ├── auto_reply.py    # 自动回复调度
│   │   ├── store.py         # SQLite 持久化
│   │   ├── web_api.py       # 界面本地接口（仅 127.0.0.1）
│   │   ├── desktop.py       # pywebview 窗口、托盘、单实例
│   │   ├── launcher.py      # 单文件打包时的入口
│   │   └── static/          # 界面 HTML/CSS/JS
│   └── goofish_cli/core/    # 上游协议层：签名、Token、mtop、WebSocket、限流与风控
├── scripts/                 # 服务管理、诊断、Windows 打包与自检脚本
├── tests/                   # pytest 测试
└── docs/                    # 架构说明与开发指南
```

## 开发

在 GitHub 的 **Actions → Windows EXE → Run workflow** 可手动打包并下载 EXE。发布 Release 时工作流会自动构建并上传附件。详见[打包与发布](docs/development.md#打包与发布)。

```powershell
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -m pytest -q
```

环境、调试细节及开发中积累的决策和教训见 [开发指南](docs/development.md)。

## 文档

- [架构说明](docs/architecture.md)：运行链路、模块设计、各功能的实现细节
- [开发指南](docs/development.md)：环境、运行、诊断、测试与维护要点
- [变更记录](CHANGELOG.md)

## 致谢

感谢 [fancyboi999/goofish-cli](https://github.com/fancyboi999/goofish-cli) 的作者 **fancy** 及贡献者开源闲鱼账号认证、接口签名与消息协议实现。自动回复规则的设计参考了 [zhinianboke/xianyu-auto-reply](https://github.com/zhinianboke/xianyu-auto-reply) 的思路（未使用其代码）。

## 许可证

本项目沿用上游的 [Apache License 2.0](LICENSE)，并保留上游署名，见 [NOTICE](NOTICE)。

## 免责声明

本工具仅用于管理使用者**自己的**闲鱼账号，禁止用于刷单、虚假交易、批量铺货、数据爬取贩卖等任何违反法律法规或《闲鱼用户服务协议》的行为。自动化操作存在账号被风控的风险，由使用者自行承担。
