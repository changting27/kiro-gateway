# 配置

[← 返回 README](README.md)

网关从项目根目录的 `.env` 读取设置。请以 [`.env.example`](../../.env.example) 为起点，那里列出了每个设置项、默认值和说明。真实环境变量优先于 `.env`，命令行参数 `--host`、`--port` 又优先于两者。

下面每种方式都还需要 `PROXY_API_KEY`：客户端连接您的网关时使用的密码。请设成一个足够长的随机字符串，内置默认值是公开的。

## 凭据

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

# AWS SSO (Builder ID 和企业账户) 用户可以不设 PROFILE_ARN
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

**注意：** AWS SSO 用户（Builder ID 和企业账户）可以不设 `PROFILE_ARN`。设置了的话，网关会在每个请求中带上它。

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

# AWS SSO (Builder ID 和企业账户) 用户可以不设 PROFILE_ARN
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

## VPN/代理支持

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

### 企业 TLS 检查

如果企业代理用自己的根 CA 重新签发 HTTPS 流量，请把这个 CA（PEM 格式）告诉网关：

```env
KIRO_EXTRA_CA_CERTS="certs/extra-root-ca.pem"
```

这个证书是追加在默认 CA 之上的，公网端点仍按正常方式校验。与装进操作系统信任库不同，它只影响网关本身。

## 请求格式（客户端画像）

生成请求默认按 kiro-cli 的形态发送（`KIRO_CLIENT_PROFILE=cli`）：kiro-cli 的 user agent 和请求头、
`origin: KIRO_CLI`、系统提示词作为单独的一轮历史发送、工具轮的内容为空，并把客户端的推理强度
（`output_config.effort`、`reasoning_effort`、`reasoning.effort`）作为 Kiro 的
`additionalModelRequestFields` 转发给 Claude 4.6 及更新的模型。设置 `KIRO_CLIENT_PROFILE=ide`
可恢复以前的 Kiro IDE 形态。如果要让请求与 kiro-cli 完全一致，还要设置 `FAKE_REASONING=false` 和
`TRUNCATION_RECOVERY=false`，否则这两项会往提示词里加入网关自己的文字。

Claude Code 的系统提示词以一行 `x-anthropic-billing-header: ...` 开头，这是客户端元数据而不是指令。
网关会在提示词发往 Kiro 之前去掉这开头的一行；设置 `STRIP_BILLING_HEADER=false` 则原样转发系统提示词。

## 网页搜索

`WEB_SEARCH_ENABLED=true`（默认）时，网关会在三种 API 的每个请求中加入一个 `web_search` 工具。
模型调用它时，网关通过 Kiro 执行搜索，把结果交给模型，并在同一个响应里继续流式返回模型后续的回答，
因此 Claude Code 这类 agent 客户端在搜索后能继续工作。搜索按各 API 的原生形态呈现：
`server_tool_use` + `web_search_tool_result` 块（Anthropic Messages）、`web_search_call` 条目
（OpenAI Responses），或 `<web_search>` 文本摘要（OpenAI Chat Completions）。Anthropic 客户端在后续轮次
发回的搜索会重放给模型，模型因此保留搜索结果。

```env
WEB_SEARCH_ENABLED=true          # 设为 false 则不再注入该工具
WEB_SEARCH_MAX_CONTINUATIONS=5   # 每个响应的搜索轮数（0-20）
```

客户端自己名为 `web_search` 的工具原样透传。Anthropic 原生的 `web_search_20250305` 工具单独处理，
不受此设置影响。

## 设置速查

完整列表、默认值和说明见 [`.env.example`](../../.env.example)，下面的分组与它的章节一致。

| 分组 | 设置项 | 详见 |
|------|--------|------|
| 必填 | `PROXY_API_KEY`，以及一种凭据来源（`KIRO_CREDS_FILE`、`REFRESH_TOKEN` 或 `KIRO_CLI_DB_FILE`） | [凭据](#凭据) |
| 凭据 | `PROFILE_ARN`、`KIRO_REGION`、`KIRO_API_REGION`、`SQLITE_READONLY` | [凭据](#凭据) |
| 服务 | `SERVER_HOST`（默认 `0.0.0.0`）、`SERVER_PORT`（默认 `8000`）、`SSL_CERTFILE`、`SSL_KEYFILE`、`LOG_LEVEL` | [团队平台](team-platform.md#对外提供服务) |
| 网络 | `VPN_PROXY_URL`、`KIRO_EXTRA_CA_CERTS`、`TOKEN_REFRESH_MAX_ATTEMPTS` | [VPN/代理](#vpn代理支持) |
| 账户 | `ACCOUNT_SYSTEM`、`ACCOUNTS_CONFIG_FILE`、`ACCOUNTS_STATE_FILE`、`ACCOUNT_SCHEDULING`、`ACCOUNT_SESSION_TTL`，以及熔断和额度相关的 `ACCOUNT_*` | [账户系统](accounts.md) |
| 重试与超时 | `INVALID_MODEL_*`、`FIRST_TOKEN_TIMEOUT`、`FIRST_TOKEN_MAX_RETRIES`、`STREAMING_READ_TIMEOUT`、`STREAMING_KEEPALIVE_INTERVAL`、`NONSTREAM_INTERRUPT_MAX_ATTEMPTS` | [故障排除](troubleshooting.md) |
| 请求形态 | `KIRO_CLIENT_PROFILE`、`STRIP_BILLING_HEADER`、`FAKE_REASONING*`、`TRUNCATION_RECOVERY`、`REFUSAL_FALLBACK_MODELS`、`KIRO_GENERATE_ASSISTANT_RESPONSE_PATH` | [请求格式](#请求格式客户端画像) |
| 网页搜索 | `WEB_SEARCH_ENABLED`、`WEB_SEARCH_MAX_CONTINUATIONS` | [网页搜索](#网页搜索) |
| 请求体大小 | `AUTO_TRIM_PAYLOAD`、`KIRO_MAX_PAYLOAD_BYTES`、`TOOL_DESCRIPTION_MAX_LENGTH`、`REASONING_REPLAY*` | `.env.example` |
| 团队平台 | `PLATFORM_*` | [团队平台](team-platform.md) |
| 调试与监控 | `DEBUG_MODE`、`DEBUG_DIR`、`OBSERVABILITY_*`、`TIKTOKEN_CACHE_DIR` | [故障排除](troubleshooting.md#调试日志) |
