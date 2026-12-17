# Configuration

[← Back to README](../../README.md)

The gateway reads its settings from `.env` in the project root; start from
[`.env.example`](../../.env.example), which lists every setting with its default and
a comment. Real environment variables override `.env`, and the command-line flags
`--host` and `--port` override both.

Every option below also needs `PROXY_API_KEY`: the password clients send to your
gateway. Pick a long random string; the built-in default is public.

## Credentials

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

# PROFILE_ARN is optional for AWS SSO (Builder ID and corporate accounts)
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

**Note:** AWS SSO users (Builder ID and corporate accounts) can leave `PROFILE_ARN` unset. When it is set, the gateway sends it with each request.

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

# PROFILE_ARN is optional for AWS SSO (Builder ID and corporate accounts)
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

## VPN/Proxy Support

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

### Corporate TLS Inspection

If a corporate proxy re-signs HTTPS traffic with its own root CA, point the gateway at
that CA in PEM format:

```env
KIRO_EXTRA_CA_CERTS="certs/extra-root-ca.pem"
```

The certificate is added to the default CAs, so public endpoints still verify normally,
and unlike installing it in the OS trust store it affects only the gateway.

## Request Format (Client Profile)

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

## Web Search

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

## Settings Reference

[`.env.example`](../../.env.example) has the full list with defaults and comments. The
groups below follow its sections.

| Group | Settings | More |
|-------|----------|------|
| Required | `PROXY_API_KEY` and one credential source (`KIRO_CREDS_FILE`, `REFRESH_TOKEN` or `KIRO_CLI_DB_FILE`) | [Credentials](#credentials) |
| Credentials | `PROFILE_ARN`, `KIRO_REGION`, `KIRO_API_REGION`, `SQLITE_READONLY` | [Credentials](#credentials) |
| Server | `SERVER_HOST` (default `0.0.0.0`), `SERVER_PORT` (default `8000`), `SSL_CERTFILE`, `SSL_KEYFILE`, `LOG_LEVEL` | [Team platform](team-platform.md#serving-beyond-localhost) |
| Network | `VPN_PROXY_URL`, `KIRO_EXTRA_CA_CERTS`, `TOKEN_REFRESH_MAX_ATTEMPTS` | [VPN/Proxy](#vpnproxy-support) |
| Accounts | `ACCOUNT_SYSTEM`, `ACCOUNTS_CONFIG_FILE`, `ACCOUNTS_STATE_FILE`, `ACCOUNT_SCHEDULING`, `ACCOUNT_SESSION_TTL`, circuit-breaker and quota settings (`ACCOUNT_*`) | [Account system](accounts.md) |
| Retries and timeouts | `INVALID_MODEL_*`, `FIRST_TOKEN_TIMEOUT`, `FIRST_TOKEN_MAX_RETRIES`, `STREAMING_READ_TIMEOUT`, `STREAMING_KEEPALIVE_INTERVAL`, `NONSTREAM_INTERRUPT_MAX_ATTEMPTS` | [Troubleshooting](troubleshooting.md) |
| Request shaping | `KIRO_CLIENT_PROFILE`, `STRIP_BILLING_HEADER`, `FAKE_REASONING*`, `TRUNCATION_RECOVERY`, `REFUSAL_FALLBACK_MODELS`, `KIRO_GENERATE_ASSISTANT_RESPONSE_PATH` | [Request format](#request-format-client-profile) |
| Web search | `WEB_SEARCH_ENABLED`, `WEB_SEARCH_MAX_CONTINUATIONS` | [Web search](#web-search) |
| Payload size | `AUTO_TRIM_PAYLOAD`, `KIRO_MAX_PAYLOAD_BYTES`, `TOOL_DESCRIPTION_MAX_LENGTH`, `REASONING_REPLAY*` | `.env.example` |
| Team platform | `PLATFORM_*` | [Team platform](team-platform.md) |
| Debug and metrics | `DEBUG_MODE`, `DEBUG_DIR`, `OBSERVABILITY_*`, `TIKTOKEN_CACHE_DIR` | [Troubleshooting](troubleshooting.md#debug-logging) |
