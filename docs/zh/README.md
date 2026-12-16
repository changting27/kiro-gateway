<div align="center">

# 👻 Kiro Gateway

**Kiro API (Amazon Q Developer / AWS CodeWhisperer) 代理网关**

[🇬🇧 English](../../README.md) • [🇷🇺 Русский](../ru/README.md) • 🇨🇳 中文 • [🇪🇸 Español](../es/README.md) • [🇮🇩 Indonesia](../id/README.md) • [🇧🇷 Português](../pt/README.md) • [🇯🇵 日本語](../ja/README.md) • [🇰🇷 한국어](../ko/README.md)

由 [@Jwadow](https://github.com/jwadow) 用 ❤️ 制作

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)
[![Sponsor](https://img.shields.io/badge/💖_Sponsor-支持开发-ff69b4)](#-支持项目)

*通过 Claude Code、OpenCode、OpenClaw、Claw Code、Codex app、Cursor、Cline、Roo Code、Kilo Code、Obsidian、OpenAI SDK、LangChain、Continue 和其他兼容 OpenAI 或 Anthropic 的工具使用 Kiro 的 Claude 模型*

[模型](#-支持的模型) • [功能](#-功能特性) • [快速开始](#-快速开始) • [配置](#%EF%B8%8F-配置) • [💖 支持](#-支持项目)

</div>

---

## 🤖 可用模型（免费列表）

> ⚠️ **重要：** 模型可用性取决于您的 Kiro 套餐（免费/付费）。网关提供对您的 IDE 或 CLI 中基于订阅可用的模型的访问。下面的列表显示**免费套餐**上通常可用的模型。

> 🔒 **Claude Opus 4.5** 已于 2026 年 1 月 17 日从免费套餐中移除。它可能在付费套餐上可用 — 请检查您的 IDE/CLI 模型列表。

🚀 **Claude Sonnet 4.5** — 性能均衡。非常适合编程、写作和通用任务。

⚡ **Claude Haiku 4.5** — 闪电般快速。非常适合快速响应、简单任务和聊天。

📦 **Claude Sonnet 4** — 上一代模型。对于大多数用例仍然强大可靠。

💤 **GLM-5** — 开源MoE模型（744B参数，40B活跃）。用于复杂系统工程和长期代理任务的先进模型。

🐋 **DeepSeek-V3.2** — 开源MoE模型（685B参数，37B活跃）。编程、推理和通用任务的均衡性能。

🧩 **MiniMax M2.5** — 开源MoE模型（230B参数，10B活跃）。增强版本，具有改进的推理和任务处理能力。

🧩 **MiniMax M2.1** — 开源MoE模型（230B参数，10B活跃）。适合复杂任务、规划和多步工作流。

🤖 **Qwen3-Coder-Next** — 开源MoE模型（80B参数，3B活跃）。专注于编程。适合开发和大型项目。

> 💡 **智能模型解析：** 使用任何模型名称格式 — `claude-sonnet-4-5`、`claude-sonnet-4.5`，甚至版本化名称如 `claude-sonnet-4-5-20250929`。网关会自动标准化它们。

---

## ✨ 功能特性

| 功能 | 描述 |
|------|------|
| 🔌 **兼容 OpenAI 的 API** | 与任何兼容 OpenAI 的工具配合使用 |
| 🔌 **兼容 Anthropic 的 API** | 原生 `/v1/messages` 端点 |
| 🔀 **多账户支持** | 多个账户之间的智能故障转移 |
| 👥 **团队平台** | 个人密钥、每月额度和管理员页面，适合多人共用 |
| 🌐 **VPN/代理支持** | 用于受限网络的 HTTP/SOCKS5 代理 |
| 🧠 **扩展思维** | 推理功能是我们项目的独家特性 |
| 👁️ **视觉支持** | 向模型发送图像 |
| 🔍 **网络搜索** | 搜索互联网上的最新信息 |
| 🛠️ **工具调用** | 支持函数调用 |
| 💬 **完整消息历史** | 传递完整的对话上下文 |
| 📡 **流式传输** | 完整的 SSE 流式传输支持 |
| 🔄 **重试逻辑** | 错误时自动重试（403、429、5xx） |
| 📋 **扩展模型列表** | 包括版本化模型 |
| 🔐 **智能令牌管理** | 到期前自动刷新 |

---

## 🚀 快速开始

**选择您的部署方法：**
- 🐍 **原生 Python** - 完全控制，轻松调试
- 🐳 **Docker** - 隔离环境，轻松部署 → [跳转到 Docker](#-docker-deployment)

### 前置要求

- Python 3.10+ (Linux, macOS, Windows)
- 以下之一：
  - 已登录账户的 [Kiro IDE](https://kiro.dev/)，或
  - 带有 AWS SSO (AWS IAM Identity Center, OIDC) 的 [Kiro CLI](https://kiro.dev/cli/) - 免费 Builder ID 或企业账户

### 安装

```bash
# 克隆仓库（需要 Git）
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway

# 或下载 ZIP：Code → Download ZIP → 解压 → 打开 kiro-gateway 文件夹

# 安装依赖
pip install -r requirements.txt

# 配置（参见配置部分）
cp .env.example .env    # Windows cmd: copy .env.example .env
# 复制并编辑 .env 文件，填入您的凭据

# 启动服务器
python main.py

# 或使用自定义端口（如果 8000 被占用）
python main.py --port 9000
```

服务器将在 `http://localhost:8000` 上可用

---

## ⚙️ 配置

> 💡 **高级用户：** 寻找多账户支持？请参阅下面的 [账户系统](#-账户系统高级)。

### 选项 1：JSON 凭据文件 (Kiro IDE / Enterprise)

指定凭据文件的路径：

适用于：
- **Kiro IDE**（标准）- 用于个人账户
- **Enterprise** - 用于带有 SSO 的企业账户

```env
KIRO_CREDS_FILE="~/.aws/sso/cache/kiro-auth-token.json"

# 保护您的代理服务器的密码（设置任何安全字符串）
# 连接到您的网关时，您将使用它作为 api_key
PROXY_API_KEY="my-super-secret-password-123"
```

<details>
<summary>📄 JSON 文件格式</summary>

```json
{
  "accessToken": "eyJ...",
  "refreshToken": "eyJ...",
  "expiresAt": "2025-01-12T23:00:00.000Z",
  "profileArn": "arn:aws:codewhisperer:us-east-1:...",
  "region": "us-east-1",
  "clientIdHash": "abc123..."  // Optional: for corporate SSO setups
}
```

> **注意：** 如果您在 `~/.aws/sso/cache/` 中有两个 JSON 文件（例如 `kiro-auth-token.json` 和一个带有哈希名称的文件），请在 `KIRO_CREDS_FILE` 中使用 `kiro-auth-token.json`。网关将自动加载另一个文件。

</details>

### 选项 2：环境变量（.env 文件）

在项目根目录创建 `.env` 文件：

```env
# 必需
REFRESH_TOKEN="您的_kiro_refresh_token"

# 保护您的代理服务器的密码（设置任何安全字符串）
PROXY_API_KEY="my-super-secret-password-123"

# 可选
PROFILE_ARN="arn:aws:codewhisperer:us-east-1:..."
KIRO_REGION="us-east-1"
```

### 选项 3：AWS SSO 凭据 (kiro-cli / Enterprise)

如果您使用带有 AWS SSO (AWS IAM Identity Center) 的 `kiro-cli` 或 Kiro IDE，网关将自动检测并使用相应的认证。

适用于免费 Builder ID 账户和企业账户。

```env
KIRO_CREDS_FILE="~/.aws/sso/cache/your-sso-cache-file.json"

# 保护您的代理服务器的密码
PROXY_API_KEY="my-super-secret-password-123"

# 注意：AWS SSO (Builder ID 和企业账户) 用户不需要 PROFILE_ARN
# 网关无需它即可工作
```

<details>
<summary>📄 AWS SSO JSON 文件格式</summary>

AWS SSO 凭据文件（来自 `~/.aws/sso/cache/`）包含：

```json
{
  "accessToken": "eyJ...",
  "refreshToken": "eyJ...",
  "expiresAt": "2025-01-12T23:00:00.000Z",
  "region": "us-east-1",
  "clientId": "...",
  "clientSecret": "..."
}
```

**注意：** AWS SSO (Builder ID 和企业账户) 用户不需要 `profileArn`。网关无需它即可工作（如果指定，将被忽略）。

</details>

<details>
<summary>🔍 工作原理</summary>

网关根据凭据文件自动检测认证类型：

- **Kiro Desktop Auth**（默认）：当 `clientId` 和 `clientSecret` 不存在时使用
  - 端点：`https://prod.{region}.auth.desktop.kiro.dev/refreshToken`
  
- **AWS SSO (OIDC)**：当 `clientId` 和 `clientSecret` 存在时使用
  - 端点：`https://oidc.{region}.amazonaws.com/token`

无需额外配置 — 只需指向您的凭据文件！

</details>

### 选项 4：kiro-cli SQLite 数据库

如果您使用 `kiro-cli` 并希望直接使用其 SQLite 数据库：

```env
KIRO_CLI_DB_FILE="~/.local/share/kiro-cli/data.sqlite3"
# Windows: KIRO_CLI_DB_FILE="~/AppData/Local/kiro-cli/data.sqlite3"

# 保护您的代理服务器的密码
PROXY_API_KEY="my-super-secret-password-123"

# 注意：AWS SSO (Builder ID 和企业账户) 用户不需要 PROFILE_ARN
# 网关无需它即可工作
```

<details>
<summary>📄 数据库位置</summary>

| CLI 工具 | 数据库路径 |
|----------|-----------|
| kiro-cli（Linux/macOS） | `~/.local/share/kiro-cli/data.sqlite3` |
| kiro-cli（Windows） | `%LOCALAPPDATA%\kiro-cli\data.sqlite3`，在 `.env` 中写成 `~/AppData/Local/kiro-cli/data.sqlite3`（只展开 `~`） |
| amazon-q-developer-cli | `~/.local/share/amazon-q/data.sqlite3` |

网关从 `auth_kv` 表读取凭据，该表存储：
- `kirocli:odic:token` 或 `codewhisperer:odic:token` — 访问令牌、刷新令牌、过期时间
- `kirocli:odic:device-registration` 或 `codewhisperer:odic:device-registration` — 客户端 ID 和密钥

两种键格式都支持，以兼容不同版本的 kiro-cli。

</details>

### 获取凭据

**Kiro IDE 用户：**
- 登录 Kiro IDE 并使用上面的选项 1（JSON 凭据文件）
- 凭据文件在登录后自动创建

**Kiro CLI 用户：**
- 使用 `kiro-cli login` 登录并使用上面的选项 3 或选项 4
- 无需手动提取令牌！

<details>
<summary>🔧 高级：手动提取令牌</summary>

如果您需要手动提取 refresh token（例如用于调试），您可以拦截 Kiro IDE 流量：
- 查找发往以下地址的请求：`prod.us-east-1.auth.desktop.kiro.dev/refreshToken`

</details>

---

## 🔀 账户系统（高级）

账户系统是一种管理多个 Kiro 账户并实现自动故障转移的方式。未来，该系统将取代 `.env` 文件用于凭据配置，但目前它是可选的，适用于想要使用多个账户的用户。

### 为什么需要

如果您有多个 Kiro 账户，网关可以在一个账户暂时不可用时自动切换到另一个账户。

该系统也适用于单个账户 — 只是没有切换功能。

### 如何启用

在您的 `.env` 中添加：

```env
ACCOUNT_SYSTEM=true
```

**会发生什么：**
- 首次启动时，您的 `.env` 中的凭据会自动迁移到 `credentials.json`（仅一次）
- 之后，`.env` 中的所有账户和区域设置都会被忽略
- 账户管理仅通过 `credentials.json` 进行

<details>
<summary>📄 配置示例</summary>

**单个账户：**
```json
[
  {
    "type": "json",
    "path": "~/.aws/sso/cache/kiro-auth-token.json"
  }
]
```

**多个账户：**
```json
[
  {
    "type": "json",
    "path": "~/.aws/sso/cache/kiro-auth-token.json"
  },
  {
    "type": "sqlite",
    "path": "~/.local/share/kiro-cli/data.sqlite3"
  },
  {
    "type": "refresh_token",
    "refresh_token": "eyJhbGc...",
    "profile_arn": "arn:aws:codewhisperer:us-east-1:..."
  }
]
```

**包含文件的文件夹：**
```json
[
  {
    "type": "json",
    "path": "C:\\MyAccs\\kiro67"
  }
]
```

网关将扫描文件夹中的所有文件并将其添加为单独的账户。

</details>

### 在多个账户之间分摊流量

`ACCOUNT_SCHEDULING` 决定每个请求先尝试哪个账户。故障转移、熔断和额度暂停在两种模式下完全相同。

```env
ACCOUNT_SCHEDULING=balanced   # 默认：sticky
ACCOUNT_SESSION_TTL=21600     # 仅 balanced：会话最后一次请求后保持绑定的秒数
```

| | `sticky`（默认） | `balanced` |
|---|---|---|
| 新会话 | 当前账户（上次成功的那个，所有模型共用） | 额度占用率最低的账户 |
| 同一会话的后续请求 | 跟着当前账户走 | 固定在首次服务它的账户 |
| 何时换账户 | 当前账户出错时（429、额度、限制、网络） | 每个新会话重新挑选；会话中途只在其账户出错时换 |
| 流量分布 | 几乎全部集中在一个账户 | 按占用率分散 |
| prompt 缓存 | 切换前有效，切换后所有会话一起失效 | 按会话保持；一个账户出问题只影响绑定在它上面的会话 |
| 使用的数据 | 无 | Kiro 每次响应返回的 credits、用量轮询、`state.json` 中的会话绑定 |

`balanced` 的工作方式：

- **会话标识**：优先用 Claude Code 请求中 `metadata.user_id` 里的 `session_id`；否则用系统提示和第一条用户消息的哈希。三种 API 都支持。
- **占用率**：（上次轮询的用量 + 此后 Kiro 在 `meteringEvent` 中报告的 credits）÷ 账户上限；开启 overage 时上限包含 overage 部分。没有用量数据的账户按其他账户占用率的中位数排序；占用率相同时优先选绑定会话少的账户。
- **绑定**：首次成功响应时建立；故障转移成功后改绑到新账户；超过 `ACCOUNT_SESSION_TTL` 无请求则过期；重启后保留。

如何选择：

- `sticky` 让用量、限流和内容拒答在同一时间都集中在一个账户上。行为可预测，但可能出现一个账户被限制、其他账户闲置的情况。
- `balanced` 把这些负载分摊开，所有账户的占用率大致同步上涨。已经进入 overage 的账户会继续被使用并计费，不会等其他账户先用完。不同会话可能落在不同账户上，账户之间模型列表不同时需要注意。
- 只有一个账户，或未开启 `ACCOUNT_SYSTEM` 时，两种模式行为相同。

切回 `sticky` 后重启即对新请求生效；已有的会话绑定会被忽略，并自动过期。

### 故障转移如何工作

当一个账户返回错误（429 速率限制、402 配额超出）时，网关会自动尝试列表中的下一个账户。如果一个账户连续多次失败，网关会暂时停止使用它，并定期检查它是否已恢复。

对于单个账户，故障转移不起作用 — 您会收到来自 Kiro API 的原始错误。

完整的配置示例（包括每个账户的区域设置）请参见 [`credentials.json.example`](../../credentials.json.example)。

---

## 👥 团队平台（高级）

团队平台让一个网关服务多个人。每位成员有自己的 API 密钥、每月额度和并发上限。管理员页面用来管理成员和 Kiro 账户，每位成员也有查看自己用量的页面。该功能默认关闭；`PLATFORM_ENABLED=false` 时，下面描述的内容都不会生效。

### 如何启用

团队平台依赖[账户系统](#-账户系统高级)。在 `.env` 中添加：

```env
ACCOUNT_SYSTEM=true
PLATFORM_ENABLED=true
PLATFORM_ADMIN_SECRET="至少16个字符的随机长字符串"
PROXY_API_KEY="your-own-gateway-password"
# PLATFORM_DATA_DIR=""   # 可选，见"数据存放位置"
```

请用 `python main.py` 启动网关。直接运行 `uvicorn main:app` 会跳过下面的 TLS 和服务检查，开启平台后不要这样启动。

以下情况启动会失败并给出提示：`ACCOUNT_SYSTEM` 未开启、管理员密钥短于 16 个字符或与 `PROXY_API_KEY` 相同、`PROXY_API_KEY` 仍是内置默认值。开启平台后，`/docs`、`/redoc` 和 `/openapi.json` 会关闭，访问 `/metrics` 需要 `Authorization: Bearer <PLATFORM_ADMIN_SECRET>` 或管理员会话。

### 首次登录

1. 打开 `http://127.0.0.1:8000/admin`，用 `PLATFORM_ADMIN_SECRET` 登录。
2. 您原有的 `PROXY_API_KEY` 会保留，成为管理员成员自己的 API 密钥，现有客户端无需改动。管理员成员的并发上限是最高值 64；新成员默认使用 `PLATFORM_DEFAULT_CONCURRENCY`（默认 `24`）。该设置的取值范围是 1 到 64：小于 1 按 1 处理，大于 64 时启动会失败并给出提示。
3. 用密钥登录的成员只能看到成员页面。管理员页面始终需要管理员密钥。

开启平台后，`credentials.json` 只在第一次启动时导入一次。此后以平台数据库为准：之后对 `credentials.json` 的修改会被忽略，网关会输出一行 INFO 日志说明这一点。账户请在管理员页面管理。网关允许在没有任何账户时启动，方便您在页面上添加第一个账户；添加之前会持续输出 WARNING。

### 邀请成员

在管理员页面创建成员（名称、每月额度、并发数），然后复制邀请链接。链接只能使用一次，24 小时后过期。成员打开链接后，会看到自己的密钥（`sk-kg-...`），密钥只显示这一次，同时自动登录到自己的用量页面。成员之后可以在该页面重置自己的密钥；管理员也可以吊销成员的所有密钥、停用成员，或为当月追加额度。

成员把自己的密钥当作 API key 使用，方式与下文示例中的 `PROXY_API_KEY` 完全相同。密钥只以哈希形式保存，任何人都无法读回。

### 添加账户

在管理员页面，可以用三种方式添加 Kiro 账户：

- **本机 kiro-cli 数据库。** 填写网关所在主机上 kiro-cli SQLite 文件的路径。这类账户归管理员所有。
- **AWS 设备登录。** 网关发起 AWS 设备登录，并显示验证码和链接。需要设置 `PLATFORM_SSO_START_URL`、`PLATFORM_SSO_REGION` 和 `PLATFORM_PROFILE_ARN`（三项要么全设，要么都不设）：

  ```env
  PLATFORM_SSO_START_URL="https://example-org.awsapps.com/start"
  PLATFORM_SSO_REGION="us-east-1"
  PLATFORM_PROFILE_ARN="arn:aws:codewhisperer:us-east-1:111122223333:profile/EXAMPLE"
  ```

  不支持 Builder ID 的起始地址。
- **所有者邀请。** 选择一位成员并创建邀请。成员打开链接后自己登录 AWS，由此创建一个归该成员所有的账户。所有者可以暂停或恢复该账户，并查看其他人用了多少。账户名称对所有者不可见，他们的页面按加入日期标识每个账户。

管理员可以对每个账户设置：暂停、限制其他成员每月可使用的额度上限，以及允许或禁止 overage。overage 默认允许。禁止后，只有最近一次用量查询确认 Kiro 端 overage 已关闭时，才会使用该账户；用量查询失败或状态未知时不会使用。每次启动时，网关会先重新查询这些账户的用量，然后才开始处理请求。查询逐个进行，两次之间间隔 8 到 20 秒，所以每多一个这样的账户，启动最多会多花约 30 秒（每次查询最多等 10 秒，加上两次查询之间的间隔）。开始查询前会先输出一行 INFO 日志，给出最长耗时：`Refreshing usage of N overage-restricted account(s) before serving; this takes up to ~S s`。`ACCOUNT_USAGE_POLL_INTERVAL`（默认 `21600` 秒）决定网关多快能发现您在 Kiro 端所做的更改；需要更快发现时，请在 `.env` 中调小它。

刷新令牌已被吊销（`invalid_grant`）的账户会标记为"需要重新授权"并被跳过。页面会在存储的重新授权日期前 14 天提醒。对于管理员所有的账户，请用 kiro-cli 重新登录，然后点击"重新检查"；由网关登录的账户可以直接在页面上重新授权。

### 额度、限制与两种 429

一个月指 UTC 日历月，在每月 1 日 00:00 UTC 重置。请求计入它开始时所在的月份。额度按 Kiro 计量的 credits 计算，客户端中途取消的流式请求也包含在内。

成员的请求可能因两个不同原因被 429 拒绝，此外还有账户系统的"账户池耗尽"429：

| 429 消息 | 原因 | `Retry-After` |
|----------|------|---------------|
| `Monthly credit allowance used up (...)` | 成员已用完额度和追加额度 | 距下次重置的秒数 |
| `Too many concurrent requests for this key (limit N)` | 成员达到并发上限（默认 `PLATFORM_DEFAULT_CONCURRENCY=24`） | `1` |
| 所有账户都受配额限制或不可用 | 账户池没有可用账户 | 最早恢复的时间 |

网关不会修改请求内容，只负责放行或拒绝。

### 对外提供服务

设置 `PLATFORM_TEAM_MODE=true` 或 `PLATFORM_ALLOW_PLAIN_HTTP=true`，或 `SERVER_HOST` 不是回环地址（默认的 `0.0.0.0` 也算）时，团队模式生效。团队模式下，必须满足以下之一，网关才会启动：

- **由网关自己提供 TLS。** 同时设置 `SSL_CERTFILE` 和 `SSL_KEYFILE`，且都指向已存在的文件。团队模式下只设置其中一个时，启动会失败并给出提示。不在团队模式，或未开启平台时，只设置其中一个会输出一条 WARNING，服务器以明文 HTTP 运行。
- **前面有 TLS 反向代理。** 设置 `PLATFORM_ALLOW_PLAIN_HTTP=true`。代理必须原样转发 `Host` 头，否则浏览器的写操作会通不过 Origin 检查。把 `FORWARDED_ALLOW_IPS` 设为代理的地址，例如 `FORWARDED_ALLOW_IPS=203.0.113.10`。网关会拒绝 `FORWARDED_ALLOW_IPS=*`，因为这样 uvicorn 会信任客户端自己提供的 `X-Forwarded-For`。同时请设置 [`PLATFORM_ALLOWED_HOSTS`](#允许的主机名)。

  网关运行在 Docker 中、代理运行在 Docker 宿主机上时，连接是从 Docker 网络的网关地址到达网关的，所以要填这个地址。在 Docker 默认的 bridge 网络上，它通常是 `172.17.0.1`：

  ```env
  FORWARDED_ALLOW_IPS=172.17.0.1
  ```

  运行 `docker network inspect bridge`，在 `IPAM.Config` 下的 `Gateway` 字段里可以看到您的实际地址。本仓库的 `docker-compose.yml` 使用自己的网络，请改为运行 `docker network inspect kiro-gateway-network`。如果代理也运行在同一网络的容器里，请填写那个容器的地址。

  反向代理和网关在同一台主机上时，同样算团队模式：只要设置了 `PLATFORM_ALLOW_PLAIN_HTTP=true`，即使 `SERVER_HOST` 是回环地址，团队模式也会生效。请把网关绑定在只有代理能访问到的地址上，代理在同一台主机时就是 `SERVER_HOST=127.0.0.1`。否则其他机器可以绕过代理的 TLS，直接访问网关的明文 HTTP 端口。

只在本机使用平台、前面没有代理时，设置 `SERVER_HOST=127.0.0.1`，并保持 `PLATFORM_ALLOW_PLAIN_HTTP` 关闭。

调试日志会把请求体写到磁盘，所以团队模式下每次启动都是关闭的，不管 `DEBUG_MODE` 写了什么（会有一条 WARNING 说明已忽略）。管理员可以在"设置"里打开它，到下次重启为止，打开期间页面顶部会显示红色横幅。

### 允许的主机名

网页界面（`/admin`、`/me`、`/login`、`/invite`、`/join`、`/api/...`、`/static/...`）和 `/metrics` 只响应允许的主机名。这是为了防止 DNS 重绑定：恶意网页把自己的域名解析到您网关的地址上，浏览器就会把网关当成那个网页所在站点的一部分。`/v1/...` API 和 `/health` 从不检查。

- **不在团队模式时**，允许的主机名是 `localhost`、`127.0.0.1`、`[::1]` 和 `SERVER_HOST`（此时它是回环地址），再加上 `PLATFORM_ALLOWED_HOSTS` 里列出的名称。无需设置。
- **团队模式下**，请列出大家打开网关时使用的主机名，用逗号分隔，不带协议和路径：

  ```env
  PLATFORM_ALLOWED_HOSTS="gateway.example.com"
  ```

  条目里的端口和请求 `Host` 头里的端口都会被忽略，回环名称始终允许。某个条目不是主机名时，启动会失败并给出提示。
- **团队模式下列表为空时**，不做这项检查，启动时会输出一条 WARNING。网关在 TLS 反向代理后面时也属于团队模式，所以同样要设置这个列表。

`Host` 头不在列表里的请求会收到 HTTP 421，错误为 `bad_host`。用未列出的 IP 地址直接打开网关也是如此，例如 `https://203.0.113.10/admin`。如果大家需要这样打开网关，请把该地址加入列表。

### 升级说明

- 升级到此版本后第一次启动时，所有管理员网页会话都会退出登录一次，因为保存的管理员密钥指纹换了格式。请用 `PLATFORM_ADMIN_SECRET` 重新登录。成员会话不受影响。
- `platform.db` 中的管理员密钥指纹现在是加盐的 scrypt 哈希，拿到数据库副本的人每猜一次密钥都要做一次 scrypt 计算。升级前生成的每日快照里仍是旧的 HMAC-SHA256 指纹，用它验证猜测很快；这些快照最多要过 `PLATFORM_SNAPSHOT_KEEP` 天才会被轮换掉。如果您在意这一点，请删除 `snapshots/` 中的这些快照，或者更换 `PLATFORM_ADMIN_SECRET`。
- 未开启平台时，使用原生 web search 的 Anthropic 请求如果找不到已初始化的账户，现在会返回 HTTP 503，以及正常的 Anthropic 错误体（`api_error`，`No initialized accounts available`）。以前这种情况会抛出未处理的异常（纯文本的 HTTP 500）。没有已初始化的账户时网关仍然不会启动，所以客户端通常遇不到这种情况。开启平台时，如果成员的请求已被放行，但没有任何已初始化的账户可用，也会返回同样的 503。不可用的原因包括：账户已暂停、需要重新授权、账户的共享额度已用完（且该成员不是它的所有者），或者禁止了 overage 而用量查询尚未确认 overage 已关闭。
- `PLATFORM_DEFAULT_CONCURRENCY` 的默认值改为 `24`（原来是 `3`），新安装时创建的管理员成员并发上限为 64。已有成员保持原来的上限，包括旧版本以 `3` 创建的管理员成员。如需调高，请在"成员"页面修改。
- 未开启平台且 `PROXY_API_KEY=""` 时，以前请求头 `Authorization: Bearer `（空密钥）也能通过，现在会返回 401。请把 `PROXY_API_KEY` 设为非空值，并在客户端里使用它。
- 平台启动过一次之后再修改 `PROXY_API_KEY`，管理员成员的密钥仍是旧值，使用新值的客户端会收到 401（启动时会有一条 WARNING 提示）。请在"成员"页面重新邀请管理员成员，打开链接拿到新密钥，再更新这些客户端。

### 数据存放位置

`PLATFORM_DATA_DIR` 下存放 `platform.db`、每日快照，以及由网关登录的账户。默认位置是 `~/.local/state/kiro-gateway/platform`；设置了 `LOCALAPPDATA` 时（Windows）为 `%LOCALAPPDATA%\kiro-gateway\platform`。数据库每天写一次快照，保留最近 7 份（`PLATFORM_SNAPSHOT_KEEP`，设为 `0` 则不保留）。逐请求的用量记录保留 90 天（`PLATFORM_USAGE_RETENTION_DAYS`）。请把该目录（至少 `snapshots/`）纳入日常备份。

每次启动时，网关会在开始处理请求之前清理 `<data_dir>/accounts/`：删除数据库中没有任何账户引用的账户目录（例如中断的设备登录或删除失败后留下的目录），以及仍在使用的目录里超过一小时的临时令牌文件。它只处理以网关自己的命名方式（32 个十六进制字符）命名的目录，也不会碰 `<data_dir>/accounts/` 以外的任何内容。它从不跟随符号链接或 Windows 目录联接（junction）：出现在账户目录或临时文件位置上的链接会原样保留。如果某个在用账户的文件路径无法解析，这次清理不会删除任何目录。清理结果会以一行 INFO 日志给出数量。

### 安全说明

- 成员密钥只以哈希形式保存，只在签发或重置时显示一次。
- 由网关登录的账户的令牌以未加密形式保存在 `<data_dir>/accounts/` 下，文件权限为 `0600`。请像对待其他凭据文件一样保护该目录。
- 邀请和加入令牌会从日志中脱敏，异常堆栈不会打印变量值。日志中成员以名称和密钥末 4 位标识。
- 网页会话空闲 12 小时或最长 7 天后失效。写操作会检查 Origin 头和 CSRF 令牌。登录失败每个 IP 每分钟最多 5 次。
- 修改 `PLATFORM_ADMIN_SECRET` 后，下次启动时所有管理员会话都会退出登录，成员会话不受影响。
- 开启平台后，CORS 不再允许携带凭据，其他来源的网页无法发送会话 cookie。API 客户端通过请求头发送密钥，不受影响。

---

## 🐳 Docker Deployment

> **基于 Docker 的部署。** 更喜欢原生 Python？请参阅上面的 [快速开始](#-快速开始)。

### 快速开始

```bash
# 1. 克隆并配置
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway
cp .env.example .env
# 使用您的凭据编辑 .env

# 2. 使用 docker-compose 运行
docker-compose up -d

# 3. 检查状态
docker-compose logs -f
curl http://localhost:8000/health
```

### Docker Run（不使用 Compose）

<details>
<summary>🔹 使用环境变量</summary>

```bash
docker run -d \
  -p 8000:8000 \
  -e PROXY_API_KEY="my-super-secret-password-123" \
  -e REFRESH_TOKEN="your_refresh_token" \
  --name kiro-gateway \
  ghcr.io/jwadow/kiro-gateway:latest
```

</details>

<details>
<summary>🔹 使用凭据文件</summary>

**Linux/macOS:**
```bash
docker run -d \
  -p 8000:8000 \
  -v ~/.aws/sso/cache:/home/kiro/.aws/sso/cache:ro \
  -e KIRO_CREDS_FILE=/home/kiro/.aws/sso/cache/kiro-auth-token.json \
  -e PROXY_API_KEY="my-super-secret-password-123" \
  --name kiro-gateway \
  ghcr.io/jwadow/kiro-gateway:latest
```

**Windows (PowerShell):**
```powershell
docker run -d `
  -p 8000:8000 `
  -v ${HOME}/.aws/sso/cache:/home/kiro/.aws/sso/cache:ro `
  -e KIRO_CREDS_FILE=/home/kiro/.aws/sso/cache/kiro-auth-token.json `
  -e PROXY_API_KEY="my-super-secret-password-123" `
  --name kiro-gateway `
  ghcr.io/jwadow/kiro-gateway:latest
```

</details>

<details>
<summary>🔹 使用 .env 文件</summary>

```bash
docker run -d -p 8000:8000 --env-file .env --name kiro-gateway ghcr.io/jwadow/kiro-gateway:latest
```

</details>

### Docker Compose 配置

编辑 `docker-compose.yml` 并为您的操作系统取消注释卷挂载：

```yaml
volumes:
  # Kiro IDE 凭据（选择您的操作系统）
  - ~/.aws/sso/cache:/home/kiro/.aws/sso/cache:ro              # Linux/macOS
  # - ${USERPROFILE}/.aws/sso/cache:/home/kiro/.aws/sso/cache:ro  # Windows
  
  # kiro-cli 数据库（选择您的操作系统）
  - ~/.local/share/kiro-cli:/home/kiro/.local/share/kiro-cli  # Linux/macOS
  # - ${USERPROFILE}/.local/share/kiro-cli:/home/kiro/.local/share/kiro-cli  # Windows
  
  # 调试日志（可选）
  - ./debug_logs:/app/debug_logs
```

### 管理命令

```bash
docker-compose logs -f      # 查看日志
docker-compose restart      # 重启
docker-compose down         # 停止
docker-compose pull && docker-compose up -d  # 更新
```

<details>
<summary>🔧 从源代码构建</summary>

```bash
docker build -t kiro-gateway .
docker run -d -p 8000:8000 --env-file .env kiro-gateway
```

</details>

---

## 🌐 VPN/代理支持

**适用于中国、企业网络或与 AWS 服务连接存在问题的地区的用户。**

网关支持通过 VPN 或代理服务器路由所有 Kiro API 请求。如果您遇到与 AWS 端点的连接问题或需要使用企业代理，这是必需的。

### 配置

添加到您的 `.env` 文件：

```env
# HTTP 代理
VPN_PROXY_URL=http://127.0.0.1:7890

# SOCKS5 代理
VPN_PROXY_URL=socks5://127.0.0.1:1080

# 带身份验证（企业代理）
VPN_PROXY_URL=http://username:password@proxy.company.com:8080

# 无协议（默认为 http://）
VPN_PROXY_URL=192.168.1.100:8080
```

### 支持的协议

- ✅ **HTTP** — 标准代理协议
- ✅ **HTTPS** — 安全代理连接
- ✅ **SOCKS5** — 高级代理协议（VPN 软件中常见）
- ✅ **身份验证** — URL 中嵌入的用户名/密码

### 何时需要

| 情况 | 解决方案 |
|------|---------|
| 与 AWS 连接超时 | 使用 VPN/代理路由流量 |
| 企业网络限制 | 配置您公司的代理 |
| 区域连接问题 | 使用支持代理的 VPN 服务 |
| 隐私要求 | 通过您自己的代理服务器路由 |

### 支持代理的流行 VPN 软件

大多数 VPN 客户端提供本地代理服务器：
- **Sing-box** — 支持 HTTP/SOCKS5 代理的现代 VPN 客户端
- **Clash** — 通常在 `http://127.0.0.1:7890` 上运行
- **V2Ray** — 可配置的 SOCKS5/HTTP 代理
- **Shadowsocks** — SOCKS5 代理支持
- **企业 VPN** — 向您的 IT 部门咨询代理设置

如果您不需要代理支持，请将 `VPN_PROXY_URL` 留空（默认）。

---

## 📡 API 参考

### 端点

| 端点 | 方法 | 描述 |
|------|------|------|
| `/` | GET | 健康检查 |
| `/health` | GET | 详细健康检查 |
| `/v1/models` | GET | 列出可用模型 |
| `/v1/chat/completions` | POST | OpenAI Chat Completions API |
| `/v1/messages` | POST | Anthropic Messages API |

---

## 💡 使用示例

### OpenAI API

<details>
<summary>🔹 简单 cURL 请求</summary>

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [{"role": "user", "content": "你好！"}],
    "stream": true
  }'
```

> **注意：** 将 `my-super-secret-password-123` 替换为您在 `.env` 文件中设置的 `PROXY_API_KEY`。

</details>

<details>
<summary>🔹 流式请求</summary>

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [
      {"role": "system", "content": "你是一个有帮助的助手。"},
      {"role": "user", "content": "2+2 等于多少？"}
    ],
    "stream": true
  }'
```

</details>

<details>
<summary>🛠️ 带工具调用</summary>

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [{"role": "user", "content": "伦敦的天气怎么样？"}],
    "tools": [{
      "type": "function",
      "function": {
        "name": "get_weather",
        "description": "获取某个位置的天气",
        "parameters": {
          "type": "object",
          "properties": {
            "location": {"type": "string", "description": "城市名称"}
          },
          "required": ["location"]
        }
      }
    }]
  }'
```

</details>

<details>
<summary>🐍 Python OpenAI SDK</summary>

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="my-super-secret-password-123"  # 您在 .env 中的 PROXY_API_KEY
)

response = client.chat.completions.create(
    model="claude-sonnet-4-5",
    messages=[
        {"role": "system", "content": "你是一个有帮助的助手。"},
        {"role": "user", "content": "你好！"}
    ],
    stream=True
)

for chunk in response:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

</details>

<details>
<summary>🦜 LangChain</summary>

```python
from langchain_openai import ChatOpenAI

llm = ChatOpenAI(
    base_url="http://localhost:8000/v1",
    api_key="my-super-secret-password-123",  # 您在 .env 中的 PROXY_API_KEY
    model="claude-sonnet-4-5"
)

response = llm.invoke("你好，你好吗？")
print(response.content)
```

</details>

### Anthropic API

<details>
<summary>🔹 简单 cURL 请求</summary>

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "你好！"}]
  }'
```

> **注意：** Anthropic API 使用 `x-api-key` 头而不是 `Authorization: Bearer`。两者都支持。

</details>

<details>
<summary>🔹 带系统提示</summary>

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "system": "你是一个有帮助的助手。",
    "messages": [{"role": "user", "content": "你好！"}]
  }'
```

> **注意：** 在 Anthropic API 中，`system` 是一个单独的字段，而不是消息。

</details>

<details>
<summary>📡 流式传输</summary>

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "stream": true,
    "messages": [{"role": "user", "content": "你好！"}]
  }'
```

</details>

<details>
<summary>🐍 Python Anthropic SDK</summary>

```python
import anthropic

client = anthropic.Anthropic(
    api_key="my-super-secret-password-123",  # 您在 .env 中的 PROXY_API_KEY
    base_url="http://localhost:8000"
)

# 非流式
response = client.messages.create(
    model="claude-sonnet-4-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "你好！"}]
)
print(response.content[0].text)

# 流式
with client.messages.stream(
    model="claude-sonnet-4-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "你好！"}]
) as stream:
    for text in stream.text_stream:
        print(text, end="", flush=True)
```

</details>

---

## 🔧 调试

调试日志**默认禁用**。要启用，请在您的 `.env` 中添加：

```env
# 调试日志模式：
# - off：禁用（默认）
# - errors：仅保存失败请求的日志（4xx、5xx）- 推荐用于故障排除
# - all：保存每个请求的日志（每次请求时覆盖）
DEBUG_MODE=errors
```

### 调试模式

| 模式 | 描述 | 使用场景 |
|------|------|----------|
| `off` | 禁用（默认） | 生产环境 |
| `errors` | 仅保存失败请求的日志（4xx、5xx） | **推荐用于故障排除** |
| `all` | 保存每个请求的日志 | 开发/调试 |

### 调试文件

启用后，请求将记录到 `debug_logs/` 文件夹：

| 文件 | 描述 |
|------|------|
| `request_body.json` | 来自客户端的传入请求（OpenAI 格式） |
| `kiro_request_body.json` | 发送到 Kiro API 的请求 |
| `response_stream_raw.txt` | 来自 Kiro 的原始流 |
| `response_stream_modified.txt` | 转换后的流（OpenAI 格式） |
| `app_logs.txt` | 请求的应用程序日志 |
| `error_info.json` | 错误详情（仅在出错时） |

---

## 📜 许可证

本项目采用 **GNU Affero 通用公共许可证 v3.0 (AGPL-3.0)** 许可。

这意味着：
- ✅ 您可以使用、修改和分发此软件
- ✅ 您可以将其用于商业目的
- ⚠️ **您必须公开源代码** 当您分发软件时
- ⚠️ **网络使用即为分发** — 如果您在服务器上运行修改版本并让他人与之交互，您必须向他们提供源代码
- ⚠️ 修改必须在相同许可证下发布

完整许可证文本请参见 [LICENSE](../../LICENSE) 文件。

### 为什么选择 AGPL-3.0？

AGPL-3.0 确保对此软件的改进惠及整个社区。如果您修改此网关并将其部署为服务，您必须与您的用户分享您的改进。

### 贡献者许可协议 (CLA)

通过向本项目提交贡献，您同意我们的[贡献者许可协议 (CLA)](../../CLA.md) 的条款。这确保：
- 您有权提交贡献
- 您授予维护者使用和重新许可您的贡献的权利
- 项目保持法律保护

---

## 💖 支持项目

<div align="center">

<img src="https://raw.githubusercontent.com/Tarikul-Islam-Anik/Animated-Fluent-Emojis/master/Emojis/Smilies/Smiling%20Face%20with%20Hearts.png" alt="Love" width="80" />

**如果这个项目为您节省了时间或金钱，请考虑支持它！**

每一份贡献都有助于保持这个项目的活力和发展

<br>

### 🤑 捐赠

[**☕ 一次性支持**](https://app.lava.top/products/b4e34d12-3b6b-49b7-be50-50b6a20ed262/f3ea941f-de73-4ad1-bbb6-f82042ef8132)

<br>

### 🪙 或发送加密货币

| 货币 | 网络 | 地址 |
|:----:|:----:|:-----|
| **USDT** | TRC20 | `TSVtgRc9pkC1UgcbVeijBHjFmpkYHDRu26` |
| **BTC** | Bitcoin | `12GZqxqpcBsqJ4Vf1YreLqwoMGvzBPgJq6` |
| **ETH** | Ethereum | `0xc86eab3bba3bbaf4eb5b5fff8586f1460f1fd395` |
| **SOL** | Solana | `9amykF7KibZmdaw66a1oqYJyi75fRqgdsqnG66AK3jvh` |
| **TON** | TON | `UQBVh8T1H3GI7gd7b-_PPNnxHYYxptrcCVf3qQk5v41h3QTM` |

</div>

---

## ⚠️ 免责声明

本项目与 Amazon Web Services (AWS)、Anthropic 或 Kiro IDE 无关，未经其认可或赞助。使用风险自负，并遵守底层 API 的服务条款。

---

<div align="center">

**[⬆ 返回顶部](#-kiro-gateway)**

</div>
