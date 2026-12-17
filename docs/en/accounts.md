# Account System

[← Back to README](../../README.md)

The account system manages one or more Kiro accounts from a `credentials.json` file
and fails over between them. It is optional: without it the gateway uses the single
account configured in `.env` (see [Configuration](configuration.md)).

## Why You Need This

If you have multiple Kiro accounts, the gateway can automatically switch between them when account is temporarily unavailable.

The system works with a single account too — just without switching.

## How to Enable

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

## Spreading Traffic Across Accounts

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

## How Failover Works

When one account returns an error (429 rate limit, a quota error, a restriction or a network failure), the gateway automatically tries the next account from the list. If an account fails several times in a row, the gateway temporarily stops using it and periodically checks if it has recovered.

The same applies when an account's credentials stop working, for example when its
refresh token was revoked (`invalid_grant`): the gateway logs
`Account ... cannot authenticate`, tries the next account, and keeps the broken one
in cooldown. When no account can authenticate, clients get HTTP 503 saying which
credentials to renew. Log in to that account again (`kiro-cli login`); the gateway
reloads kiro-cli SQLite credentials on its next refresh attempt, without a restart.

For a single account, failover doesn't work — you get the original error from Kiro API.

Entries in `credentials.json` that share the same refresh token are loaded once: the
first one is kept and a WARNING names the duplicate.

For complete configuration examples (including per-account region settings), see [`credentials.json.example`](../../credentials.json.example).

## Quota-Aware Pool

Kiro reports a used-up monthly quota as HTTP 400 with reason
`OVERAGE_REQUEST_LIMIT_EXCEEDED`, a `__type` ending in `ServiceQuotaExceededException`,
or HTTP 402 `MONTHLY_REQUEST_COUNT`. In multi-account mode the gateway then tries the
next account and parks the one that failed:

| State | When | Used again |
|-------|------|------------|
| `healthy` | Normal | Always |
| `exhausted` | A read-only `getUsageLimits` query confirms the monthly cap, with a reset date in the future and at most 45 days away | After the reset date plus `ACCOUNT_QUOTA_RESET_GRACE` |
| `blocked` | A quota error arrived, but the cap is not confirmed or the usage query failed | One real request per `ACCOUNT_QUOTA_PROBE_INTERVAL` probes it |

A successful request returns any account to `healthy`. States are saved in
`state.json` and survive restarts.

The usage query makes one attempt with no retry and never forces a token refresh, so a
failing query cannot rewrite credentials; any failure (403, 429, 5xx, timeout) counts as
`blocked`. When no account is available and at least one is quota-limited, clients get
HTTP 429 with a `Retry-After` header and a message naming the earliest recovery time.

```env
ACCOUNT_USAGE_POLL_INTERVAL=21600  # background usage poll of every account; 0 disables
ACCOUNT_QUOTA_PROBE_INTERVAL=3600  # seconds between probes of a blocked account (min 60)
ACCOUNT_QUOTA_RESET_GRACE=300      # extra seconds an exhausted account stays parked
ACCOUNT_FAILOVER_MAX_SECONDS=120   # time budget for one request's failover (min 10)
```

Single-account mode is unchanged: a quota error returns the upstream error in the API's
normal error format.
