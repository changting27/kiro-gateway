<div align="center">

# 👻 Kiro Gateway

**Proxy gateway for Kiro API (Amazon Q Developer / AWS CodeWhisperer)**

🇬🇧 English • [🇷🇺 Русский](docs/ru/README.md) • [🇨🇳 中文](docs/zh/README.md) • [🇪🇸 Español](docs/es/README.md) • [🇮🇩 Indonesia](docs/id/README.md) • [🇧🇷 Português](docs/pt/README.md) • [🇯🇵 日本語](docs/ja/README.md) • [🇰🇷 한국어](docs/ko/README.md)

Made with ❤️ by [@Jwadow](https://github.com/jwadow)

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)

*Use Claude models from Kiro with Claude Code, OpenCode, OpenClaw, Claw Code, Codex app, Cursor, Cline, Roo Code, Kilo Code, Obsidian, OpenAI SDK, LangChain, Continue and other OpenAI or Anthropic compatible tools*

[Models](#-supported-models) • [Features](#-features) • [Quick Start](#-quick-start) • [Configuration](#%EF%B8%8F-configuration)

</div>

---

## 🤖 Available Models (Free List)

> ⚠️ **Important:** Model availability depends on your Kiro tier (free/paid). The gateway provides access to whatever models are available in your IDE or CLI based on your subscription. The list below shows models commonly available on the **free tier**.

> 🔒 **Claude Opus 4.5** was removed from the free tier on January 17, 2026. It may be available on paid tiers — check your IDE/CLI model list.

👑 **Claude Opus 4.8** — Most capable Claude model. Best for complex reasoning, system architecture, and long-horizon agentic work.

🚀 **Claude Sonnet 4.5** — Balanced performance. Great for coding, writing, and general-purpose tasks.

⚡ **Claude Haiku 4.5** — Lightning fast. Perfect for quick responses, simple tasks, and chat.

📦 **Claude Sonnet 4** — Previous generation. Still powerful and reliable for most use cases.

💤 **GLM-5** — Open MoE model (744B params, 40B active). Advanced model for complex systems engineering and long-horizon agentic tasks.

🐋 **DeepSeek-V3.2** — Open MoE model (685B params, 37B active). Balanced performance for coding, reasoning, and general tasks.

🧩 **MiniMax M2.5** — Open MoE model (230B params, 10B active). Enhanced version with improved reasoning and task handling.

🧩 **MiniMax M2.1** — Open MoE model (230B params, 10B active). Great for complex tasks, planning, and multi-step workflows.

🤖 **Qwen3-Coder-Next** — Open MoE model (80B params, 3B active). Coding-focused. Excellent for development and large projects.

> 💡 **Smart Model Resolution:** Use any model name format — `claude-sonnet-4-5`, `claude-sonnet-4.5`, or even versioned names like `claude-sonnet-4-5-20250929`. The gateway normalizes them automatically.

---

## ✨ Features

| Feature | Description |
|---------|-------------|
| 🔌 **OpenAI-compatible API** | Works with any OpenAI-compatible tool |
| 🔌 **Anthropic-compatible API** | Native `/v1/messages` endpoint |
| 🔀 **Multi-Account Support** | Intelligent failover between multiple accounts |
| 👥 **Team Platform** | Personal keys, monthly allowances and an admin page for shared use |
| 🌐 **VPN/Proxy Support** | HTTP/SOCKS5 proxy for restricted networks |
| 🧠 **Extended Thinking** | Reasoning is exclusive to our project |
| 👁️ **Vision Support** | Send images to model |
| 🔍 **Web Search** | Search the web for current information |
| 🛠️ **Tool Calling** | Supports function calling |
| 💬 **Full message history** | Passes complete conversation context |
| 📡 **Streaming** | Full SSE streaming support |
| 🔄 **Retry Logic** | Automatic retries on errors (403, 429, 5xx) and mid-response disconnects |
| 📊 **Observability** | Per-request metrics, request-id tracing, Prometheus `/metrics` endpoint, optional JSONL logs |
| 📋 **Extended model list** | Including versioned models |
| 🔐 **Smart token management** | Automatic refresh before expiration |

---

## 🚀 Quick Start

**Choose your deployment method:**
- 🐍 **Native Python** - Full control, easy debugging
- 🐳 **Docker** - Isolated environment, easy deployment → [jump to Docker](#-docker-deployment)

### Prerequisites

- Python 3.10+ on Linux, macOS or Windows (CI runs the test suite on Linux and Windows)
- One of the following:
  - [Kiro IDE](https://kiro.dev/) with logged in account, OR
  - [Kiro CLI](https://kiro.dev/cli/) with AWS SSO (AWS IAM Identity Center, OIDC) - free Builder ID or corporate account

### Installation

```bash
# Clone the repository (requires Git)
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway

# Or download ZIP: Code → Download ZIP → extract → open kiro-gateway folder

# Install dependencies
pip install -r requirements.txt

# Configure (see Configuration section)
cp .env.example .env    # Windows cmd: copy .env.example .env
# Copy and edit .env with your credentials

# Start the server
python main.py

# Or with custom port (if 8000 is busy)
python main.py --port 9000
```

The server will be available at `http://localhost:8000`

---

## ⚙️ Configuration

> 💡 **Advanced users:** Looking for multi-account support? See [Account System](#-account-system-advanced) below.

### Option 1: JSON Credentials File (Kiro IDE / Enterprise)

Specify the path to the credentials file:

Works with:
- **Kiro IDE** (standard) - for personal accounts
- **Enterprise** - for corporate accounts with SSO

```env
KIRO_CREDS_FILE="~/.aws/sso/cache/kiro-auth-token.json"

# Password to protect YOUR proxy server (make up any secure string)
# You'll use this as api_key when connecting to your gateway
PROXY_API_KEY="my-super-secret-password-123"
```

<details>
<summary>📄 JSON file format</summary>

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

> **Note:** If you have two JSON files in `~/.aws/sso/cache/` (e.g., `kiro-auth-token.json` and a file with a hash name), use `kiro-auth-token.json` in `KIRO_CREDS_FILE`. The gateway will automatically load the other file.

</details>

### Option 2: Environment Variables (.env file)

Create a `.env` file in the project root:

```env
# Required
REFRESH_TOKEN="your_kiro_refresh_token"

# Password to protect YOUR proxy server (make up any secure string)
PROXY_API_KEY="my-super-secret-password-123"

# Optional
PROFILE_ARN="arn:aws:codewhisperer:us-east-1:..."
KIRO_REGION="us-east-1"
```

### Option 3: AWS SSO Credentials (kiro-cli / Enterprise)

If you use `kiro-cli` or Kiro IDE with AWS SSO (AWS IAM Identity Center), the gateway will automatically detect and use the appropriate authentication.

Works with both free Builder ID accounts and corporate accounts.

```env
KIRO_CREDS_FILE="~/.aws/sso/cache/your-sso-cache-file.json"

# Password to protect YOUR proxy server
PROXY_API_KEY="my-super-secret-password-123"

# Note: PROFILE_ARN is NOT needed for AWS SSO (Builder ID and corporate accounts)
# The gateway will work without it
```

<details>
<summary>📄 AWS SSO JSON file format</summary>

AWS SSO credentials files (from `~/.aws/sso/cache/`) contain:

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

**Note:** AWS SSO (Builder ID and corporate accounts) users do NOT need `profileArn`. The gateway will work without it (if specified, it will be ignored).

</details>

<details>
<summary>🔍 How it works</summary>

The gateway automatically detects the authentication type based on the credentials file:

- **Kiro Desktop Auth** (default): Used when `clientId` and `clientSecret` are NOT present
  - Endpoint: `https://prod.{region}.auth.desktop.kiro.dev/refreshToken`
  
- **AWS SSO (OIDC)**: Used when `clientId` and `clientSecret` ARE present
  - Endpoint: `https://oidc.{region}.amazonaws.com/token`

No additional configuration is needed — just point to your credentials file!

</details>

### Option 4: kiro-cli SQLite Database

If you use `kiro-cli` and prefer to use its SQLite database directly:

```env
KIRO_CLI_DB_FILE="~/.local/share/kiro-cli/data.sqlite3"
# Windows: KIRO_CLI_DB_FILE="~/AppData/Local/kiro-cli/data.sqlite3"

# Password to protect YOUR proxy server
PROXY_API_KEY="my-super-secret-password-123"

# Note: PROFILE_ARN is NOT needed for AWS SSO (Builder ID and corporate accounts)
# The gateway will work without it
```

<details>
<summary>📄 Database locations</summary>

| CLI Tool | Database Path |
|----------|---------------|
| kiro-cli (Linux/macOS) | `~/.local/share/kiro-cli/data.sqlite3` |
| kiro-cli (Windows) | `%LOCALAPPDATA%\kiro-cli\data.sqlite3` — write it as `~/AppData/Local/kiro-cli/data.sqlite3` in `.env` (only `~` is expanded) |
| amazon-q-developer-cli | `~/.local/share/amazon-q/data.sqlite3` |

The gateway reads credentials from the `auth_kv` table which stores:
- `kirocli:odic:token` or `codewhisperer:odic:token` — access token, refresh token, expiration
- `kirocli:odic:device-registration` or `codewhisperer:odic:device-registration` — client ID and secret

Both key formats are supported for compatibility with different kiro-cli versions.

</details>

### Getting Credentials

**For Kiro IDE users:**
- Log in to Kiro IDE and use Option 1 above (JSON credentials file)
- The credentials file is created automatically after login

**For Kiro CLI users:**
- Log in with `kiro-cli login` and use Option 3 or Option 4 above
- No manual token extraction needed!

<details>
<summary>🔧 Advanced: Manual token extraction</summary>

If you need to manually extract the refresh token (e.g., for debugging), you can intercept Kiro IDE traffic:
- Look for requests to: `prod.us-east-1.auth.desktop.kiro.dev/refreshToken`

</details>

---

## 🔀 Account System (Advanced)

Account System is a way to manage multiple Kiro accounts with automatic failover. In the future, this system will replace `.env` file for credential configuration, but currently it's optional and intended for those who want to use multiple accounts.

### Why You Need This

If you have multiple Kiro accounts, the gateway can automatically switch between them when account is temporarily unavailable.

The system works with a single account too — just without switching.

### How to Enable

Add to your `.env`:

```env
ACCOUNT_SYSTEM=true
```

**What happens:**
- On first startup, your credentials from `.env` are automatically migrated to `credentials.json` (one-time)
- After that, all account and region settings from `.env` are ignored
- Account management only through `credentials.json`

<details>
<summary>📄 Configuration Examples</summary>

**Single account:**
```json
[
  {
    "type": "json",
    "path": "~/.aws/sso/cache/kiro-auth-token.json"
  }
]
```

**Multiple accounts:**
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

**Folder with files:**
```json
[
  {
    "type": "json",
    "path": "C:\\MyAccs\\kiro67"
  }
]
```

The gateway will scan all files in the folder and add them as separate accounts.

</details>

### Spreading Traffic Across Accounts

`ACCOUNT_SCHEDULING` decides which account is tried first for each request. Failover,
the circuit breaker and quota parking work the same in both modes.

```env
ACCOUNT_SCHEDULING=balanced   # default: sticky
ACCOUNT_SESSION_TTL=21600     # balanced only: seconds a conversation stays bound after its last request
```

| | `sticky` (default) | `balanced` |
|---|---|---|
| New conversation | Current account (the one that last succeeded, shared by all models) | Account with the lowest credit utilization |
| Later requests of a conversation | Follow the current account | Stay on the account that first served the conversation |
| Account changes when | The current account fails (429, quota, restriction, network) | A new conversation starts, or the conversation's account fails |
| Traffic distribution | Almost everything on one account | Spread by utilization |
| Prompt cache | Kept until a switch, then lost for every conversation | Kept per conversation; a failing account only affects its own conversations |
| State used | None | Per-response credits from Kiro, usage polls, and conversation bindings in `state.json` |

How `balanced` works:

- **Conversation key**: Claude Code's `session_id` from `metadata.user_id`; otherwise a
  hash of the system prompt and the first user message. Works on all API surfaces.
- **Utilization**: (last polled usage + credits Kiro reported in `meteringEvent` since
  that poll) / the account's cap, including the overage cap when overage is enabled.
  Accounts without usage data rank at the median of the others; ties go to the account
  with fewer bound conversations.
- **Binding**: set on the first successful response, moved to the new account after a
  failover, expired after `ACCOUNT_SESSION_TTL`, and persisted across restarts.

When to choose which:

- `sticky` keeps all usage, rate limits and content refusals on one account at a time.
  Predictable, but one account can get restricted while others sit idle.
- `balanced` spreads that load. All accounts fill up at roughly the same rate, so an
  account already in overage keeps being used (and billed) instead of waiting for others.
  Different conversations may land on different accounts, which matters if the
  accounts' model lists differ.
- With a single account, or without `ACCOUNT_SYSTEM`, both modes behave the same.

Switching back to `sticky` takes effect for new requests after a restart; existing
bindings are ignored and expire on their own.

### How Failover Works

When one account returns an error (429 rate limit, 402 quota exceeded), the gateway automatically tries the next account from the list. If an account fails several times in a row, the gateway temporarily stops using it and periodically checks if it has recovered.

The same applies when an account's credentials stop working, for example when its
refresh token was revoked (`invalid_grant`): the gateway logs
`Account ... cannot authenticate`, tries the next account, and keeps the broken one
in cooldown. When no account can authenticate, clients get HTTP 503 saying which
credentials to renew. Log in to that account again (`kiro-cli login`); the gateway
reloads kiro-cli SQLite credentials on its next refresh attempt, without a restart.

For a single account, failover doesn't work — you get the original error from Kiro API.

For complete configuration examples (including per-account region settings), see [`credentials.json.example`](credentials.json.example).

---

## 👥 Team Platform (Advanced)

The team platform lets one gateway serve several people. Each member gets a personal API key, a monthly credit allowance and a concurrency limit. An admin page manages members and Kiro accounts, and each member has a page with their own usage. It is off by default; with `PLATFORM_ENABLED=false` nothing described here changes.

### How to Enable

The platform requires the [Account System](#-account-system-advanced). Add to your `.env`:

```env
ACCOUNT_SYSTEM=true
PLATFORM_ENABLED=true
PLATFORM_ADMIN_SECRET="a-long-random-secret-of-16-characters-or-more"
PROXY_API_KEY="your-own-gateway-password"
# PLATFORM_DATA_DIR=""   # optional, see "Where Data Lives"
```

Start the gateway with `python main.py`. Running `uvicorn main:app` directly skips the TLS and serving checks below, so do not use it when the platform is on.

Startup fails with a message when `ACCOUNT_SYSTEM` is off, when the admin secret is shorter than 16 characters or equals `PROXY_API_KEY`, or when `PROXY_API_KEY` is still the built-in default. With the platform on, `/docs`, `/redoc` and `/openapi.json` are off, and `/metrics` needs `Authorization: Bearer <PLATFORM_ADMIN_SECRET>` or an admin session.

### First Sign-In

1. Open `http://127.0.0.1:8000/admin` and sign in with `PLATFORM_ADMIN_SECRET`.
2. Your existing `PROXY_API_KEY` is kept as the admin member's own API key, so current clients keep working. The admin member gets the highest concurrency limit, 64; new members start at `PLATFORM_DEFAULT_CONCURRENCY` (default `24`). That setting is kept within 1 to 64: a value below 1 counts as 1, and a value above 64 stops startup with a message.
3. A member who signs in with a key gets the member pages only. The admin pages always need the admin secret.

With the platform on, `credentials.json` is imported once, on the first start. After that the platform database is the source of truth: later edits to `credentials.json` are ignored, and the gateway logs an INFO line saying so. Manage accounts on the admin page. The gateway may start with no accounts so you can add the first one there; it logs a WARNING until you do.

### Inviting Members

On the admin page, create a member (name, monthly allowance, concurrency) and copy the invite link. The link works once and expires after 24 hours. The member opens it, sees their key (`sk-kg-...`) once, and is signed in to their usage page. The member can later reset their own key there; the admin can also revoke a member's keys, disable the member, or grant extra credits for the month.

Members use their key as the API key, exactly like `PROXY_API_KEY` in the examples below. Keys are stored only as hashes, so nobody can read one back.

### Adding Accounts

On the admin page, add a Kiro account in one of three ways:

- **Local kiro-cli database.** Give the path to a kiro-cli SQLite file on the gateway host. The admin owns this account.
- **AWS device login.** The gateway starts an AWS device login and shows a code and a link. This needs `PLATFORM_SSO_START_URL`, `PLATFORM_SSO_REGION` and `PLATFORM_PROFILE_ARN` (all three or none):

  ```env
  PLATFORM_SSO_START_URL="https://example-org.awsapps.com/start"
  PLATFORM_SSO_REGION="us-east-1"
  PLATFORM_PROFILE_ARN="arn:aws:codewhisperer:us-east-1:111122223333:profile/EXAMPLE"
  ```

  Builder ID start URLs are not supported.
- **Owner invite.** Pick a member and create an invite. The member opens the link and signs in to AWS themselves, which creates an account they own. The owner can pause or resume it and see how much others used. Account names stay hidden from owners; their page labels each account by its join date.

Per account the admin can pause it, set a cap on credits other members may use per month, and allow or disallow overage. Overage is allowed by default. When it is disallowed, the account is used only while its latest usage query confirms that overage is off at Kiro. It is not used after a failed usage query or when the status is unknown. On every start the gateway queries usage again for these accounts before it serves requests, one account at a time and 8 to 20 seconds apart, so each such account can add up to about 30 seconds to startup (a query waits at most 10 seconds, plus the pause between two queries). An INFO line gives the worst case first: `Refreshing usage of N overage-restricted account(s) before serving; this takes up to ~S s`. `ACCOUNT_USAGE_POLL_INTERVAL` (default `21600` seconds) bounds how quickly a change made at Kiro is noticed; lower it in `.env` for faster detection.

An account whose refresh token was revoked (`invalid_grant`) is marked "re-authorization needed" and skipped. The page prompts 14 days before the stored re-authorization date. For an account the admin owns, log in again with kiro-cli and press "recheck"; accounts the gateway logged in can be re-authorized from the page.

### Allowances, Limits and the Two 429s

A month is the calendar month in UTC and resets on the 1st at 00:00 UTC. A request counts toward the month in which it started. Credits are what Kiro metered, including for a stream the client cancelled.

A member's request can be rejected with HTTP 429 for two different reasons, plus the pool-exhausted 429 from the Account System:

| 429 message | Cause | `Retry-After` |
|-------------|-------|---------------|
| `Monthly credit allowance used up (...)` | The member used the allowance plus any extra credits | Seconds until the next reset |
| `Too many concurrent requests for this key (limit N)` | The member is at their concurrency limit (default `PLATFORM_DEFAULT_CONCURRENCY=24`) | `1` |
| All accounts quota-limited or unavailable | The pool is out of accounts | Time of the earliest recovery |

The gateway never changes request content; it only admits or rejects.

### Serving Beyond Localhost

Team mode is on when `PLATFORM_TEAM_MODE=true`, when `PLATFORM_ALLOW_PLAIN_HTTP=true`, or when `SERVER_HOST` is not a loopback address (the default `0.0.0.0` counts). In team mode the gateway refuses to start without one of these:

- **TLS in the gateway.** Set `SSL_CERTFILE` and `SSL_KEYFILE` together, both naming existing files. In team mode, setting only one of them stops startup with a message. Outside team mode, and with the platform off, setting only one logs a WARNING and the server runs on plain HTTP.
- **A TLS reverse proxy.** Set `PLATFORM_ALLOW_PLAIN_HTTP=true`. The proxy must forward the `Host` header unchanged, otherwise browser writes fail the Origin check. Set `FORWARDED_ALLOW_IPS` to the proxy's address, for example `FORWARDED_ALLOW_IPS=203.0.113.10`. The gateway refuses `FORWARDED_ALLOW_IPS=*`, because uvicorn would then trust a client-supplied `X-Forwarded-For`. Also set [`PLATFORM_ALLOWED_HOSTS`](#allowed-host-names).

  When the gateway runs in Docker and the proxy runs on the Docker host, connections reach the gateway from the Docker network's gateway address, so list that address. On Docker's default bridge network it is usually `172.17.0.1`:

  ```env
  FORWARDED_ALLOW_IPS=172.17.0.1
  ```

  `docker network inspect bridge` shows yours in the `Gateway` field under `IPAM.Config`. The `docker-compose.yml` in this repository uses its own network, so run `docker network inspect kiro-gateway-network` instead. When the proxy runs in a container on the same network, list that container's address.

  A reverse proxy on the same host counts as team mode too: `PLATFORM_ALLOW_PLAIN_HTTP=true` turns it on even when `SERVER_HOST` is a loopback address. Bind the gateway where only the proxy can reach it, which is `SERVER_HOST=127.0.0.1` for a proxy on the same host. Otherwise other machines can reach the plain-HTTP port directly and skip the proxy's TLS.

To use the platform on one machine only, with no proxy, set `SERVER_HOST=127.0.0.1` and leave `PLATFORM_ALLOW_PLAIN_HTTP` off.

Debug logging writes request bodies to disk, so in team mode it is off on every start whatever `DEBUG_MODE` says (a WARNING notes that it was ignored). The admin can switch it on in Settings; that lasts until the next restart, and a red banner shows while it is on.

### Allowed Host Names

The web UI (`/admin`, `/me`, `/login`, `/invite`, `/join`, `/api/...`, `/static/...`) and `/metrics` answer only to allowed host names. This stops DNS rebinding, where a hostile web page points its own domain at your gateway's address so that the browser treats the gateway as part of that page's site. The `/v1/...` API and `/health` are never checked.

- **Outside team mode** the allowed names are `localhost`, `127.0.0.1`, `[::1]` and `SERVER_HOST` (a loopback address there), plus any names listed in `PLATFORM_ALLOWED_HOSTS`. Nothing needs to be set.
- **In team mode** list the names people use to open the gateway, separated by commas, without a scheme or path:

  ```env
  PLATFORM_ALLOWED_HOSTS="gateway.example.com"
  ```

  A port in an entry or in the request's `Host` header is ignored, and the loopback names stay allowed. An entry that is not a host name stops startup with a message.
- **In team mode with the list empty** the check is off and startup logs a WARNING. A gateway behind a TLS reverse proxy is in team mode, so set the list there too.

A request with any other `Host` header gets HTTP 421 with the error `bad_host`. That includes opening the gateway by a raw IP address that is not listed, such as `https://203.0.113.10/admin`. Add the address to the list if people open the gateway that way.

### Upgrade Notes

- The first start after upgrading to this version signs out every admin web session once, because the stored admin-secret fingerprint changes format. Sign in again with `PLATFORM_ADMIN_SECRET`. Member sessions are kept.
- The admin-secret fingerprint in `platform.db` is now a salted scrypt hash, so a copied database costs one scrypt call per guessed secret. Daily snapshots taken before the upgrade still hold the old HMAC-SHA256 fingerprint, which is fast to test guesses against, until they age out after up to `PLATFORM_SNAPSHOT_KEEP` days. If that matters, delete those snapshots from `snapshots/` or change `PLATFORM_ADMIN_SECRET`.
- With the platform off, an Anthropic request that uses native web search and finds no initialized account now gets HTTP 503 with the normal Anthropic error body (`api_error`, `No initialized accounts available`). Before, it failed with an unhandled error (a plain HTTP 500). Startup still refuses to run without an initialized account, so clients normally never see this. With the platform on, the same 503 comes back when the member's request is admitted but no initialized account is eligible: every account is paused, needs re-authorization, has used up its share cap (and this member is not its owner), or has overage disallowed without a usage query confirming it is off.
- The default `PLATFORM_DEFAULT_CONCURRENCY` is now `24` (it was `3`), and a new install creates the admin member with a limit of 64. Members that already exist keep their limit, including an admin member created with `3` by an earlier version. Raise it on the Members page.
- With the platform off and `PROXY_API_KEY=""`, the header `Authorization: Bearer ` (an empty key) used to be accepted. It now gets 401. Set a non-empty `PROXY_API_KEY` and send it from your clients.
- If you change `PROXY_API_KEY` after the platform has started once, the old value stays the admin member's key and clients using the new value get 401 (a startup WARNING says so). Re-invite the admin member on the Members page and open the link to get a new key, then update those clients.

### Where Data Lives

`PLATFORM_DATA_DIR` holds `platform.db`, the daily snapshots and the accounts the gateway logged in. The default is `~/.local/state/kiro-gateway/platform`, or `%LOCALAPPDATA%\kiro-gateway\platform` when `LOCALAPPDATA` is set (Windows). A snapshot is written once a day and the newest 7 are kept (`PLATFORM_SNAPSHOT_KEEP`, `0` for none). Per-request usage rows are kept 90 days (`PLATFORM_USAGE_RETENTION_DAYS`). Back up the directory, or at least `snapshots/`, with your usual backups.

At every start, before it serves requests, the gateway cleans up `<data_dir>/accounts/`. It deletes account directories that no account in the database refers to, such as what an interrupted device login or a failed removal left behind, and temporary token files older than one hour in the directories still in use. It looks only at directories with the gateway's own names (32 hex characters) and touches nothing outside `<data_dir>/accounts/`. It never follows a symbolic link or Windows junction: one that stands where an account directory or a temporary file would be is left alone. If the path of a live account's file cannot be resolved, the sweep deletes no directory at all. One INFO line gives the counts.

### Security Notes

- Member keys are stored only as hashes. A key is shown once, when it is issued or reset.
- Tokens of accounts the gateway logged in are stored unencrypted, with `0600` permissions, under `<data_dir>/accounts/`. Protect the directory like any credentials file.
- Invite and join tokens are redacted from logs, and tracebacks never print variable values. Logs name a member by name and the last 4 characters of the key.
- Web sessions last 12 hours idle and 7 days at most. Writes check an Origin header and a CSRF token. Failed sign-ins are limited to 5 per IP per minute.
- Changing `PLATFORM_ADMIN_SECRET` signs out every admin session on the next start. Member sessions are kept.
- With the platform on, CORS no longer allows credentials, so a browser page on another origin cannot send the session cookie. API clients send keys in headers and are not affected.

---

## 🐳 Docker Deployment

> **Docker-based deployment.** Prefer native Python? See [Quick Start](#-quick-start) above.

### Quick Start

```bash
# 1. Clone and configure
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway
cp .env.example .env
# Edit .env with your credentials

# 2. Run with docker-compose
docker-compose up -d

# 3. Check status
docker-compose logs -f
curl http://localhost:8000/health
```

### Docker Run (Without Compose)

<details>
<summary>🔹 Using Environment Variables</summary>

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
<summary>🔹 Using Credentials File</summary>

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
<summary>🔹 Using .env File</summary>

```bash
docker run -d -p 8000:8000 --env-file .env --name kiro-gateway ghcr.io/jwadow/kiro-gateway:latest
```

</details>

### Docker Compose Configuration

Edit `docker-compose.yml` and uncomment volume mounts for your OS:

```yaml
volumes:
  # Kiro IDE credentials (choose your OS)
  - ~/.aws/sso/cache:/home/kiro/.aws/sso/cache:ro              # Linux/macOS
  # - ${USERPROFILE}/.aws/sso/cache:/home/kiro/.aws/sso/cache:ro  # Windows
  
  # kiro-cli database (choose your OS)
  - ~/.local/share/kiro-cli:/home/kiro/.local/share/kiro-cli  # Linux/macOS
  # - ${USERPROFILE}/.local/share/kiro-cli:/home/kiro/.local/share/kiro-cli  # Windows
  
  # Debug logs (optional)
  - ./debug_logs:/app/debug_logs
```

### Management Commands

```bash
docker-compose logs -f      # View logs
docker-compose restart      # Restart
docker-compose down         # Stop
docker-compose pull && docker-compose up -d  # Update
```

<details>
<summary>🔧 Building from Source</summary>

```bash
docker build -t kiro-gateway .
docker run -d -p 8000:8000 --env-file .env kiro-gateway
```

</details>

---

## 🌐 VPN/Proxy Support

**For users in China, corporate networks, or regions with connectivity issues to AWS services.**

The gateway supports routing all Kiro API requests through a VPN or proxy server. This is essential if you experience connection problems to AWS endpoints or need to use a corporate proxy.

### Configuration

Add to your `.env` file:

```env
# HTTP proxy
VPN_PROXY_URL=http://127.0.0.1:7890

# SOCKS5 proxy
VPN_PROXY_URL=socks5://127.0.0.1:1080

# With authentication (corporate proxies)
VPN_PROXY_URL=http://username:password@proxy.company.com:8080

# Without protocol (defaults to http://)
VPN_PROXY_URL=192.168.1.100:8080
```

### Supported Protocols

- ✅ **HTTP** — Standard proxy protocol
- ✅ **HTTPS** — Secure proxy connections
- ✅ **SOCKS5** — Advanced proxy protocol (common in VPN software)
- ✅ **Authentication** — Username/password embedded in URL

### When You Need This

| Situation | Solution |
|-----------|----------|
| Connection timeouts to AWS | Use VPN/proxy to route traffic |
| Corporate network restrictions | Configure your company's proxy |
| Regional connectivity issues | Use a VPN service with proxy support |
| Privacy requirements | Route through your own proxy server |

### Popular VPN Software with Proxy Support

Most VPN clients provide a local proxy server you can use:
- **Sing-box** — Modern VPN client with HTTP/SOCKS5 proxy
- **Clash** — Usually runs on `http://127.0.0.1:7890`
- **V2Ray** — Configurable SOCKS5/HTTP proxy
- **Shadowsocks** — SOCKS5 proxy support
- **Corporate VPN** — Check your IT department for proxy settings

Leave `VPN_PROXY_URL` empty (default) if you don't need proxy support.

---

## 📡 API Reference

### Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET | Health check |
| `/health` | GET | Detailed health check |
| `/v1/models` | GET | List available models |
| `/v1/chat/completions` | POST | OpenAI Chat Completions API |
| `/v1/messages` | POST | Anthropic Messages API |
| `/metrics` | GET | Prometheus metrics (per-request observability) |

---

## 💡 Usage Examples

### OpenAI API

<details>
<summary>🔹 Simple cURL Request</summary>

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": true
  }'
```

> **Note:** Replace `my-super-secret-password-123` with the `PROXY_API_KEY` you set in your `.env` file.

</details>

<details>
<summary>🔹 Streaming Request</summary>

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [
      {"role": "system", "content": "You are a helpful assistant."},
      {"role": "user", "content": "What is 2+2?"}
    ],
    "stream": true
  }'
```

</details>

<details>
<summary>🛠️ With Tool Calling</summary>

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [{"role": "user", "content": "What is the weather in London?"}],
    "tools": [{
      "type": "function",
      "function": {
        "name": "get_weather",
        "description": "Get weather for a location",
        "parameters": {
          "type": "object",
          "properties": {
            "location": {"type": "string", "description": "City name"}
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
    api_key="my-super-secret-password-123"  # Your PROXY_API_KEY from .env
)

response = client.chat.completions.create(
    model="claude-sonnet-4-5",
    messages=[
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Hello!"}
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
    api_key="my-super-secret-password-123",  # Your PROXY_API_KEY from .env
    model="claude-sonnet-4-5"
)

response = llm.invoke("Hello, how are you?")
print(response.content)
```

</details>

### Anthropic API

<details>
<summary>🔹 Simple cURL Request</summary>

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "Hello!"}]
  }'
```

> **Note:** Anthropic API uses `x-api-key` header instead of `Authorization: Bearer`. Both are supported.

</details>

<details>
<summary>🔹 With System Prompt</summary>

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "system": "You are a helpful assistant.",
    "messages": [{"role": "user", "content": "Hello!"}]
  }'
```

> **Note:** In Anthropic API, `system` is a separate field, not a message.

</details>

<details>
<summary>📡 Streaming</summary>

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "stream": true,
    "messages": [{"role": "user", "content": "Hello!"}]
  }'
```

</details>

<details>
<summary>🐍 Python Anthropic SDK</summary>

```python
import anthropic

client = anthropic.Anthropic(
    api_key="my-super-secret-password-123",  # Your PROXY_API_KEY from .env
    base_url="http://localhost:8000"
)

# Non-streaming
response = client.messages.create(
    model="claude-sonnet-4-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello!"}]
)
print(response.content[0].text)

# Streaming
with client.messages.stream(
    model="claude-sonnet-4-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello!"}]
) as stream:
    for text in stream.text_stream:
        print(text, end="", flush=True)
```

</details>

---

## 🔧 Debugging

Debug logging is **disabled by default**. To enable, add to your `.env`:

```env
# Debug logging mode:
# - off: disabled (default)
# - errors: save logs only for failed requests (4xx, 5xx) - recommended for troubleshooting
# - all: save logs for every request (overwrites on each request)
DEBUG_MODE=errors
```

### Debug Modes

| Mode | Description | Use Case |
|------|-------------|----------|
| `off` | Disabled (default) | Production |
| `errors` | Save logs only for failed requests (4xx, 5xx) | **Recommended for troubleshooting** |
| `all` | Save logs for every request | Development/debugging |

### Debug Files

When enabled, requests are logged to the `debug_logs/` folder:

| File | Description |
|------|-------------|
| `request_body.json` | Incoming request from client (OpenAI format) |
| `kiro_request_body.json` | Request sent to Kiro API |
| `response_stream_raw.txt` | Raw stream from Kiro |
| `response_stream_modified.txt` | Transformed stream (OpenAI format) |
| `app_logs.txt` | Application logs for the request |
| `error_info.json` | Error details (only on errors) |

> **Privacy:** debug files hold your full conversation, and `kiro_request_body.json` holds your `profileArn`, which contains your AWS account ID. Tokens and the gateway API key are not written. `debug_logs/` is gitignored; before sharing these files (for example in a public issue), replace the `profileArn` value and remove anything private.

---

## 📊 Observability

The gateway records **per-request metrics** (latency, token usage, status, retries) and tags every request with a unique **request ID** that is propagated through the logs for end-to-end tracing. Enabled by default.

| Variable | Default | Description |
|----------|---------|-------------|
| `OBSERVABILITY_ENABLED` | `true` | Master switch for per-request metrics collection |
| `OBSERVABILITY_JSONL_ENABLED` | `true` | Append one JSON record per request to the log directory |
| `OBSERVABILITY_LOG_DIR` | `observability` | Directory for the JSONL metrics log (gitignored) |

- **`GET /metrics`** — Prometheus exposition (request counts, latency, token usage) for scraping or dashboards.
- **Request ID** — included in every loguru log line, so a single request can be traced across the whole pipeline.
- **JSONL sink** — when enabled, each completed request is appended as one JSON record under `OBSERVABILITY_LOG_DIR/`.

To disable it entirely:

```env
OBSERVABILITY_ENABLED=false
```

---

## 🔧 Troubleshooting

### Transient `INVALID_MODEL_ID` errors

Kiro may intermittently return HTTP 400 with `reason: INVALID_MODEL_ID` for a
model that succeeds on a subsequent identical request. The gateway automatically
retries only this exact structured error across OpenAI Chat, OpenAI Responses, and
Anthropic Messages, in both streaming and non-streaming modes. Other HTTP 400
responses are returned immediately.

The default is four total attempts with exponential backoff, bounded jitter, and
no token refresh or credential mutation. Advanced deployments can tune it in
`.env`:

```env
INVALID_MODEL_MAX_RETRIES=4
INVALID_MODEL_BASE_RETRY_DELAY=1.0
INVALID_MODEL_MAX_RETRY_DELAY=8.0
INVALID_MODEL_RETRY_JITTER_RATIO=0.25
```

A genuinely unavailable model still returns the original Kiro 400 after the
bounded retry budget is exhausted, preserving existing error handling and
multi-account failover.

### Account fails to initialize with an empty error

If the log shows `Failed to initialize account ...` for an account whose
credentials work in `kiro-cli`, the token refresh probably failed before any
HTTP response, for example because a TLS handshake to
`oidc.{region}.amazonaws.com` was dropped. The gateway retries such
failures that happen before the request is sent (connect errors and connect
timeouts; `TOKEN_REFRESH_MAX_ATTEMPTS`, default 4), and the log line names the
exception, such as `ConnectError <- SSLEOFError: ...`. Read errors, read
timeouts and HTTP error responses from the auth endpoint are not retried,
because the server may already have processed the refresh. An account that still
fails at startup is initialized again on a later request.

### Content-filter refusals ("safeguards flagged this message")

Kiro's content filter sometimes refuses a request for one model that another
model answers. Clients such as Claude Code then show a refusal message. To have
the gateway try other models instead, list fallback chains in `.env`. Chains
are separated by `;`, models within a chain by `,`:

```env
REFUSAL_FALLBACK_MODELS="claude-opus-5.5,claude-opus-5,claude-opus-4.8;claude-sonnet-5.5,claude-sonnet-5,claude-sonnet-4.6"
```

When a response is refused before the model produced any output, the gateway
re-sends the same request to the next model of the chain that contains the
requested model, and returns the first answer. With the example above, an
`claude-opus-5.5` request tries `claude-opus-5` and then `claude-opus-4.8`, a
`claude-sonnet-5` request tries `claude-sonnet-4.6`, and models in no chain
(such as haiku) keep their refusal. This works on OpenAI Chat, OpenAI Responses and Anthropic Messages, in
streaming and non-streaming modes. The response keeps the model name the
client requested; the gateway log names the model that answered.

The fallback does not apply when the refusal comes after output has started
(the client already received part of the answer), and when every remaining
model in the chain refuses, the original refusal is returned. The setting is empty by
default, which keeps native Kiro behaviour.

### Slow responses, idle-stream aborts and client timeouts

With a large context, Kiro can take minutes to produce one response, for example
when the model writes a long tool-call argument such as a whole file. The gateway
must buffer a tool call until it is complete, so the client may receive nothing
for that time. To keep the stream alive, the gateway sends a keepalive frame after
`STREAMING_KEEPALIVE_INTERVAL` seconds without output (`event: ping` on
Anthropic Messages, an SSE comment on OpenAI Chat and Responses):

```env
STREAMING_KEEPALIVE_INTERVAL=15   # 0 disables keepalives
```

When a client gives up on a request (stream closed, or a non-streaming request
timed out), the gateway stops reading the upstream response so Kiro stops
generating an answer nobody receives. Such requests are logged as
`client disconnected` and recorded with `outcome=client_disconnected` in the
observability metrics (status `499` for non-streaming requests).

If a client still times out, raise its own limits; for Claude Code these are
`API_TIMEOUT_MS` (whole request, default 600000) and
`CLAUDE_STREAM_IDLE_TIMEOUT_MS` (silence within a stream). Asking the model to
write large files in several smaller edits avoids the long silent stretches.

The same silence can also break the connection between the gateway and Kiro.
Keepalives only reach the client; a proxy in front of Kiro, or
`STREAMING_READ_TIMEOUT`, can still close an upstream connection that carries no
data for a long time (in one deployment a proxy closed it after about 120
seconds). A proxy that buffers the response may also hold everything back and
release it in one flush just before it closes. When the upstream connection
breaks after the response has started, the gateway works out how long the
connection had been silent when it broke, measured from the moment the request
was sent (after such a flush, the silence before the flush counts), and checks
which tool call was still open. After at least 60 seconds of silence, the error
names the silence and the tool and recommends smaller tool calls, because
retrying the same request usually fails the same way, for example:

```text
The upstream connection was closed 125s after the request was sent. Before that,
no data arrived for 125s, while the model was writing the arguments of tool
'Write' (42 bytes received). ...
```

Shorter breaks keep the generic message with the connection details appended.
Non-streaming requests are still re-issued once before the error is returned.
A connection that breaks before the response headers arrive keeps the generic
network error.

Every surface logs the diagnosis on the `Upstream stream interrupted` line.
Anthropic streams and all non-streaming responses also return it to the client.
On an upstream cut the gateway currently ends OpenAI Chat and Responses streams
with `data: [DONE]` and sends no error text there. If the gateway runs behind
such a proxy, ask its operator to raise the upstream read timeout for
`runtime.*.kiro.dev`.

### "Model may not exist" with an HTML 404 from upstream

If clients such as Claude Code report that a model does not exist while
`/v1/models` lists it, and `debug_logs/error_info.json` shows an HTML
`404 Not Found` (for example from `openresty`) instead of an AWS JSON error, a
proxy on your network path is rejecting the request path. The gateway sends
generation requests to the canonical `POST https://runtime.{region}.kiro.dev/`
with the operation in the `x-amz-target` header, matching official Kiro
clients. Only if your network specifically requires the legacy REST alias,
override it:

```env
KIRO_GENERATE_ASSISTANT_RESPONSE_PATH="/generateAssistantResponse"
```

Do not bypass your network's DNS for `*.kiro.dev` to fix this: a different
egress path can expose a different model catalog.

The gateway recognizes these intermediary responses (markup body without an
AWS `x-amzn-requestid` header) on every API surface and returns HTTP `502` with
an explanation instead of forwarding the misleading `404`. `429` and `5xx`
keep their status so client retry behavior is unchanged; such errors never
trigger account failover. A non-default `KIRO_GENERATE_ASSISTANT_RESPONSE_PATH`
is logged once at startup.

### Request format (client profile)

Generation requests are shaped like kiro-cli by default (`KIRO_CLIENT_PROFILE=cli`):
kiro-cli user agent and headers, `origin: KIRO_CLI`, the system prompt sent as its
own history exchange, empty content on tool turns, and the client's reasoning effort
(`output_config.effort`, `reasoning_effort`, `reasoning.effort`) forwarded as Kiro's
`additionalModelRequestFields` for Claude 4.6 and newer. Set
`KIRO_CLIENT_PROFILE=ide` to restore the earlier Kiro IDE shape. For requests that
match kiro-cli exactly, also set `FAKE_REASONING=false` and
`TRUNCATION_RECOVERY=false`, which otherwise add gateway text to the prompt.

Claude Code starts its system prompt with an `x-anthropic-billing-header: ...` line,
which is client metadata rather than an instruction. The gateway removes that
leading line before the prompt reaches Kiro; set `STRIP_BILLING_HEADER=false` to
forward the system prompt unchanged.

### Web search

With `WEB_SEARCH_ENABLED=true` (the default) the gateway adds a `web_search` tool
to every request on all three API surfaces. When the model calls it, the gateway
runs the search through Kiro, returns the results to the model, and streams the
model's continued answer in the same response, so agent clients such as Claude
Code keep working after a search. The search is shown in each API's native shape:
`server_tool_use` + `web_search_tool_result` blocks (Anthropic Messages),
`web_search_call` items (OpenAI Responses), or a `<web_search>` text summary
(OpenAI Chat Completions). Searches sent back by Anthropic clients in later turns
are replayed to the model, so it keeps its results.

```env
WEB_SEARCH_ENABLED=true          # set false to stop injecting the tool
WEB_SEARCH_MAX_CONTINUATIONS=5   # search rounds per response (0-20)
```

A client tool named `web_search` is passed through untouched. Native Anthropic
`web_search_20250305` tools are handled separately and work regardless of this
setting.

### Connection Issues

**Error: "Name or service not known" or DNS resolution failed**

The Q API endpoint may not be publicly resolvable in your region. Use a VPN or proxy:

```env
VPN_PROXY_URL=http://127.0.0.1:7890
```

See [VPN/Proxy Support](#-vpnproxy-support) for details.

---

**Error: "503 Service Unavailable" through proxy**

The Q API endpoint exists in specific regions only. Try a different region:

```env
KIRO_API_REGION="eu-central-1"  # or us-east-1
```

Commonly reachable regions: `us-east-1`, `eu-central-1`

---

**OIDC works but Q API fails**

Your SSO region may differ from the Q API region. The gateway auto-detects this from credentials, but you can override:

```env
KIRO_API_REGION="eu-central-1"
```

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
