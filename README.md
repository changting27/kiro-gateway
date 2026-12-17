<div align="center">

# 👻 Kiro Gateway

**Proxy gateway for Kiro API (Amazon Q Developer / AWS CodeWhisperer)**

🇬🇧 English • [🇷🇺 Русский](docs/ru/README.md) • [🇨🇳 中文](docs/zh/README.md) • [🇪🇸 Español](docs/es/README.md) • [🇮🇩 Indonesia](docs/id/README.md) • [🇧🇷 Português](docs/pt/README.md) • [🇯🇵 日本語](docs/ja/README.md) • [🇰🇷 한국어](docs/ko/README.md)

Made with ❤️ by [@Jwadow](https://github.com/jwadow)

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)

*Use Claude models from Kiro with Claude Code, OpenCode, OpenClaw, Claw Code, Codex app, Cursor, Cline, Roo Code, Kilo Code, Obsidian, OpenAI SDK, LangChain, Continue and other OpenAI or Anthropic compatible tools*

[Models](#-models) • [Features](#-features) • [Quick Start](#-quick-start) • [Configuration](#%EF%B8%8F-configuration) • [Documentation](#-documentation)

</div>

---

## 🤖 Models

The gateway serves whatever models your Kiro subscription offers in the IDE or CLI, and
`GET /v1/models` lists them. Availability depends on your tier and changes over time;
typical families are:

| Family | Examples |
|--------|----------|
| Claude Opus | `claude-opus-5.5`, `claude-opus-5`, `claude-opus-4.8` |
| Claude Sonnet | `claude-sonnet-5.5`, `claude-sonnet-5`, `claude-sonnet-4.5` |
| Claude Haiku | `claude-haiku-4.5` |
| Other models | `deepseek-3.2`, `glm-5`, `minimax-m2.5`, `qwen3-coder-next` |
| Kiro's automatic choice | `auto-kiro` or `claude-auto` (aliases of Kiro's `auto`) |

> 💡 **Smart model resolution:** any name format works — `claude-sonnet-4-5`,
> `claude-sonnet-4.5` or `claude-sonnet-4-5-20250929` all resolve to the same model.
> Unknown names are passed to Kiro unchanged.

---

## ✨ Features

| Feature | Description |
|---------|-------------|
| 🔌 **OpenAI-compatible API** | Chat Completions and Responses (`/v1/responses`, used by Codex) |
| 🔌 **Anthropic-compatible API** | Native `/v1/messages`, including `count_tokens` |
| 🔀 **Multi-Account Support** | Failover between accounts, quota-aware parking, balanced scheduling |
| 👥 **Team Platform** | Personal keys, monthly allowances and an admin page for shared use |
| 🌐 **VPN/Proxy Support** | HTTP/SOCKS5 proxy and extra CA certificates for restricted networks |
| 🧠 **Extended Thinking** | Reasoning is exclusive to our project |
| 👁️ **Vision Support** | Send images to model |
| 🔍 **Web Search** | Search the web for current information |
| 🛠️ **Tool Calling** | Supports function calling |
| 📡 **Streaming** | Full SSE streaming support, with keepalives on long silences |
| 🔄 **Retry Logic** | Automatic retries on errors (403, 429, 5xx) and mid-response disconnects |
| 📊 **Observability** | Per-request metrics, request-id tracing, Prometheus `/metrics` endpoint, optional JSONL logs |
| 🔐 **Smart token management** | Automatic refresh before expiration |

---

## 🚀 Quick Start

**Prerequisites:** Python 3.10+ on Linux, macOS or Windows, and one of:

- [Kiro IDE](https://kiro.dev/) with a logged-in account, or
- [Kiro CLI](https://kiro.dev/cli/) logged in with AWS SSO (AWS IAM Identity Center) — a free Builder ID or a corporate account

```bash
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway
pip install -r requirements.txt

cp .env.example .env    # Windows cmd: copy .env.example .env
# Edit .env: set PROXY_API_KEY and one credential source (see Configuration)

python main.py          # or: python main.py --port 9000
```

Check it with `curl http://localhost:8000/health`, then point your client at
`http://localhost:8000` (Anthropic clients) or `http://localhost:8000/v1` (OpenAI
clients) with your `PROXY_API_KEY` as the API key. See
[Usage Examples](docs/en/usage-examples.md) for Claude Code, Codex, SDKs and cURL.

> ⚠️ **Security:** the gateway listens on all interfaces (`0.0.0.0`) by default, and the
> built-in `PROXY_API_KEY` is public. Set your own long random key, and start with
> `python main.py --host 127.0.0.1` if only this machine should reach it.

Prefer containers? See [Docker Deployment](docs/en/docker.md).

---

## ⚙️ Configuration

Settings live in `.env`; [`.env.example`](.env.example) lists every option with its
default. Besides `PROXY_API_KEY` you need one credential source:

| Option | You use | Set in `.env` |
|--------|---------|---------------|
| 1. JSON credentials file | Kiro IDE (personal or enterprise) | `KIRO_CREDS_FILE="~/.aws/sso/cache/kiro-auth-token.json"` |
| 2. Refresh token | A token you extracted yourself | `REFRESH_TOKEN="..."` |
| 3. AWS SSO cache file | kiro-cli or Kiro IDE with AWS SSO | `KIRO_CREDS_FILE="~/.aws/sso/cache/<file>.json"` |
| 4. kiro-cli SQLite database | kiro-cli | `KIRO_CLI_DB_FILE="~/.local/share/kiro-cli/data.sqlite3"` (Windows: `~/AppData/Local/kiro-cli/data.sqlite3`) |

The authentication type (Kiro Desktop Auth or AWS SSO OIDC) is detected from the
credentials. File formats, regions and every other setting are described in
[Configuration](docs/en/configuration.md).

For several accounts with automatic failover, enable the
[Account System](docs/en/accounts.md) (`ACCOUNT_SYSTEM=true`). To share one gateway with
a team, add the [Team Platform](docs/en/team-platform.md) (`PLATFORM_ENABLED=true`).

---

## 📡 API Reference

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET, HEAD | Health check |
| `/health` | GET, HEAD | Detailed health check |
| `/v1/models` | GET | List available models |
| `/v1/chat/completions` | POST | OpenAI Chat Completions API |
| `/v1/responses` | POST | OpenAI Responses API |
| `/v1/messages` | POST | Anthropic Messages API |
| `/v1/messages/count_tokens` | POST | Anthropic token counting |
| `/metrics` | GET | Prometheus metrics (with the team platform on, needs the admin secret) |

OpenAI endpoints take the key as `Authorization: Bearer <key>`; Anthropic endpoints
accept `x-api-key` or `Authorization: Bearer`. With the team platform on, the web pages
`/admin` and `/me` are served as well.

---

## 📚 Documentation

| Guide | Covers |
|-------|--------|
| [Configuration](docs/en/configuration.md) | Credential options and file formats, regions, VPN/proxy, corporate CA certificates, request format, web search, settings reference |
| [Account System](docs/en/accounts.md) | `credentials.json`, scheduling across accounts, failover, the quota-aware pool |
| [Team Platform](docs/en/team-platform.md) | Members and keys, allowances, adding accounts, TLS and host names, data and security |
| [Docker Deployment](docs/en/docker.md) | Compose and `docker run`, volume mounts, the team platform in a container |
| [Usage Examples](docs/en/usage-examples.md) | Claude Code, Codex, OpenAI and Anthropic SDKs, LangChain, cURL |
| [Troubleshooting](docs/en/troubleshooting.md) | Debug logs, observability, upstream errors, refusals, timeouts, connection problems |
| [Architecture](docs/en/ARCHITECTURE.md) | How the gateway works inside |

---

## 📜 License

This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)**.

This means:
- ✅ You can use, modify, and distribute this software
- ✅ You can use it for commercial purposes
- ⚠️ **You must disclose source code** when you distribute the software
- ⚠️ **Network use is distribution** — if you run a modified version on a server and let others interact with it, you must make the source code available to them
- ⚠️ Modifications must be released under the same license

See the [LICENSE](LICENSE) file for the full license text.

### Why AGPL-3.0?

AGPL-3.0 ensures that improvements to this software benefit the entire community. If you modify this gateway and deploy it as a service, you must share your improvements with your users.

### Contributor License Agreement (CLA)

By submitting a contribution to this project, you agree to the terms of our [Contributor License Agreement (CLA)](CLA.md). This ensures that:
- You have the right to submit the contribution
- You grant the maintainer rights to use and relicense your contribution
- The project remains legally protected

---

## ⚠️ Disclaimer

This project is not affiliated with, endorsed by, or sponsored by Amazon Web Services (AWS), Anthropic, or Kiro IDE. Use at your own risk and in compliance with the terms of service of the underlying APIs.

---

<div align="center">

**[⬆ Back to Top](#-kiro-gateway)**

</div>
