<div align="center">

# 👻 Kiro Gateway

**Kiro API (Amazon Q Developer / AWS CodeWhisperer) 代理网关**

[🇬🇧 English](../../README.md) • [🇷🇺 Русский](../ru/README.md) • 🇨🇳 中文 • [🇪🇸 Español](../es/README.md) • [🇮🇩 Indonesia](../id/README.md) • [🇧🇷 Português](../pt/README.md) • [🇯🇵 日本語](../ja/README.md) • [🇰🇷 한국어](../ko/README.md)

由 [@Jwadow](https://github.com/jwadow) 用 ❤️ 制作

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)

*通过 Claude Code、OpenCode、OpenClaw、Claw Code、Codex app、Cursor、Cline、Roo Code、Kilo Code、Obsidian、OpenAI SDK、LangChain、Continue 和其他兼容 OpenAI 或 Anthropic 的工具使用 Kiro 的 Claude 模型*

[模型](#-模型) • [功能](#-功能特性) • [快速开始](#-快速开始) • [配置](#%EF%B8%8F-配置) • [文档](#-文档)

</div>

---

## 🤖 模型

网关提供您的 Kiro 订阅在 IDE 或 CLI 中可用的所有模型，`GET /v1/models` 会列出它们。可用模型取决于您的套餐，并会随时间变化；常见的系列有：

| 系列 | 示例 |
|------|------|
| Claude Opus | `claude-opus-5.5`、`claude-opus-5`、`claude-opus-4.8` |
| Claude Sonnet | `claude-sonnet-5.5`、`claude-sonnet-5`、`claude-sonnet-4.5` |
| Claude Haiku | `claude-haiku-4.5` |
| 其他模型 | `deepseek-3.2`、`glm-5`、`minimax-m2.5`、`qwen3-coder-next` |
| 由 Kiro 自动选择 | `auto-kiro` 或 `claude-auto`（Kiro `auto` 的别名） |

> 💡 **智能模型解析：** 任何写法都可以 — `claude-sonnet-4-5`、`claude-sonnet-4.5` 或 `claude-sonnet-4-5-20250929` 都解析为同一个模型。未知的模型名原样转发给 Kiro。

---

## ✨ 功能特性

| 功能 | 描述 |
|------|------|
| 🔌 **兼容 OpenAI 的 API** | Chat Completions 和 Responses（`/v1/responses`，Codex 使用） |
| 🔌 **兼容 Anthropic 的 API** | 原生 `/v1/messages`，包括 `count_tokens` |
| 🔀 **多账户支持** | 账户间故障转移、按额度暂停账户、均衡调度 |
| 👥 **团队平台** | 个人密钥、每月额度和管理员页面，适合多人共用 |
| 🌐 **VPN/代理支持** | 用于受限网络的 HTTP/SOCKS5 代理和额外 CA 证书 |
| 🧠 **扩展思维** | 推理功能是我们项目的独家特性 |
| 👁️ **视觉支持** | 向模型发送图像 |
| 🔍 **网络搜索** | 搜索互联网上的最新信息 |
| 🛠️ **工具调用** | 支持函数调用 |
| 📡 **流式传输** | 完整的 SSE 流式传输，长时间静默时发送保活帧 |
| 🔄 **重试逻辑** | 错误时（403、429、5xx）和响应中途断开时自动重试 |
| 📊 **可观测性** | 逐请求指标、请求 ID 追踪、Prometheus `/metrics` 端点、可选的 JSONL 日志 |
| 🔐 **智能令牌管理** | 到期前自动刷新 |

---

## 🚀 快速开始

**前置要求：** Linux、macOS 或 Windows 上的 Python 3.10+，以及以下之一：

- 已登录账户的 [Kiro IDE](https://kiro.dev/)，或
- 以 AWS SSO（AWS IAM Identity Center）登录的 [Kiro CLI](https://kiro.dev/cli/) — 免费 Builder ID 或企业账户

```bash
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway
pip install -r requirements.txt

cp .env.example .env    # Windows cmd: copy .env.example .env
# 编辑 .env：设置 PROXY_API_KEY 和一种凭据来源（见"配置"）

python main.py          # 或：python main.py --port 9000
```

用 `curl http://localhost:8000/health` 检查服务，然后把客户端指向 `http://localhost:8000`（Anthropic 客户端）或 `http://localhost:8000/v1`（OpenAI 客户端），以您的 `PROXY_API_KEY` 作为 API key。Claude Code、Codex、各种 SDK 和 cURL 的用法见[使用示例](usage-examples.md)。

> ⚠️ **安全提示：** 网关默认监听所有网卡（`0.0.0.0`），而内置的 `PROXY_API_KEY` 是公开的。请设置您自己的长随机密钥；如果只有本机需要访问，请用 `python main.py --host 127.0.0.1` 启动。

想用容器？见 [Docker 部署](docker.md)。

---

## ⚙️ 配置

设置写在 `.env` 中；[`.env.example`](../../.env.example) 列出了每个选项及其默认值。除了 `PROXY_API_KEY`，您还需要一种凭据来源：

| 方式 | 适用于 | 在 `.env` 中设置 |
|------|--------|------------------|
| 1. JSON 凭据文件 | Kiro IDE（个人或企业） | `KIRO_CREDS_FILE="~/.aws/sso/cache/kiro-auth-token.json"` |
| 2. Refresh token | 您自己提取的令牌 | `REFRESH_TOKEN="..."` |
| 3. AWS SSO 缓存文件 | 使用 AWS SSO 的 kiro-cli 或 Kiro IDE | `KIRO_CREDS_FILE="~/.aws/sso/cache/<file>.json"` |
| 4. kiro-cli SQLite 数据库 | kiro-cli | `KIRO_CLI_DB_FILE="~/.local/share/kiro-cli/data.sqlite3"`（Windows：`~/AppData/Local/kiro-cli/data.sqlite3`） |

认证类型（Kiro Desktop Auth 或 AWS SSO OIDC）根据凭据自动检测。文件格式、区域和其他所有设置见[配置](configuration.md)。

需要多个账户并自动故障转移时，开启[账户系统](accounts.md)（`ACCOUNT_SYSTEM=true`）。要让一个网关供团队共用，再加上[团队平台](team-platform.md)（`PLATFORM_ENABLED=true`）。

---

## 📡 API 参考

| 端点 | 方法 | 描述 |
|------|------|------|
| `/` | GET、HEAD | 健康检查 |
| `/health` | GET、HEAD | 详细健康检查 |
| `/v1/models` | GET | 列出可用模型 |
| `/v1/chat/completions` | POST | OpenAI Chat Completions API |
| `/v1/responses` | POST | OpenAI Responses API |
| `/v1/messages` | POST | Anthropic Messages API |
| `/v1/messages/count_tokens` | POST | Anthropic token 计数 |
| `/metrics` | GET | Prometheus 指标（开启团队平台后需要管理员密钥） |

OpenAI 端点以 `Authorization: Bearer <key>` 接收密钥；Anthropic 端点接受 `x-api-key` 或 `Authorization: Bearer`。开启团队平台后，还会提供 `/admin` 和 `/me` 网页。

---

## 📚 文档

| 文档 | 内容 |
|------|------|
| [配置](configuration.md) | 凭据方式和文件格式、区域、VPN/代理、企业 CA 证书、请求格式、网页搜索、设置速查 |
| [账户系统](accounts.md) | `credentials.json`、多账户调度、故障转移、额度感知账户池 |
| [团队平台](team-platform.md) | 成员和密钥、额度、添加账户、TLS 和主机名、数据与安全 |
| [Docker 部署](docker.md) | Compose 和 `docker run`、卷挂载、在容器中运行团队平台 |
| [使用示例](usage-examples.md) | Claude Code、Codex、OpenAI 和 Anthropic SDK、LangChain、cURL |
| [故障排除](troubleshooting.md) | 调试日志、可观测性、上游错误、内容拒绝、超时、连接问题 |
| [架构（英文）](../en/ARCHITECTURE.md) | 网关的内部工作方式 |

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

## ⚠️ 免责声明

本项目与 Amazon Web Services (AWS)、Anthropic 或 Kiro IDE 无关，未经其认可或赞助。使用风险自负，并遵守底层 API 的服务条款。

---

<div align="center">

**[⬆ 返回顶部](#-kiro-gateway)**

</div>
