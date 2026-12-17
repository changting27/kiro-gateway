# Team Platform

[← Back to README](../../README.md)

The team platform lets one gateway serve several people. Each member gets a personal API key, a monthly credit allowance and a concurrency limit. An admin page manages members and Kiro accounts, and each member has a page with their own usage. It is off by default; with `PLATFORM_ENABLED=false` nothing described here changes.

## How to Enable

The platform requires the [Account System](accounts.md). Add to your `.env`:

```env
ACCOUNT_SYSTEM=true
PLATFORM_ENABLED=true
PLATFORM_ADMIN_SECRET="a-long-random-secret-of-16-characters-or-more"
PROXY_API_KEY="your-own-gateway-password"
# PLATFORM_DATA_DIR=""   # optional, see "Where Data Lives"
```

Start the gateway with `python main.py`. Running `uvicorn main:app` directly skips the TLS and serving checks below, so do not use it when the platform is on.

Startup fails with a message when `ACCOUNT_SYSTEM` is off, when the admin secret is shorter than 16 characters or equals `PROXY_API_KEY`, or when `PROXY_API_KEY` is still the built-in default. With the platform on, `/docs`, `/redoc` and `/openapi.json` are off, and `/metrics` needs `Authorization: Bearer <PLATFORM_ADMIN_SECRET>` or an admin session.

## First Sign-In

1. Open `http://127.0.0.1:8000/admin` and sign in with `PLATFORM_ADMIN_SECRET`.
2. Your existing `PROXY_API_KEY` is kept as the admin member's own API key, so current clients keep working. The admin member gets the highest concurrency limit, 64; new members start at `PLATFORM_DEFAULT_CONCURRENCY` (default `24`). That setting is kept within 1 to 64: a value below 1 counts as 1, and a value above 64 stops startup with a message.
3. A member who signs in with a key gets the member pages only. The admin pages always need the admin secret.

With the platform on, `credentials.json` is imported once, on the first start. After that the platform database is the source of truth: later edits to `credentials.json` are ignored, and the gateway logs an INFO line saying so. Manage accounts on the admin page. The gateway may start with no accounts so you can add the first one there; it logs a WARNING until you do.

## Inviting Members

On the admin page, create a member (name, monthly allowance, concurrency) and copy the invite link. The link works once and expires after 24 hours. The member opens it, sees their key (`sk-kg-...`) once, and is signed in to their usage page. The member can later reset their own key there; the admin can also revoke a member's keys, disable the member, or grant extra credits for the month.

Members use their key as the API key, exactly like `PROXY_API_KEY` in the [usage examples](usage-examples.md). Keys are stored only as hashes, so nobody can read one back.

## Adding Accounts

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

## Allowances, Limits and the Two 429s

A month is the calendar month in UTC and resets on the 1st at 00:00 UTC. A request counts toward the month in which it started. Credits are what Kiro metered, including for a stream the client cancelled.

A member's request can be rejected with HTTP 429 for two different reasons, plus the pool-exhausted 429 from the Account System:

| 429 message | Cause | `Retry-After` |
|-------------|-------|---------------|
| `Monthly credit allowance used up (...)` | The member used the allowance plus any extra credits | Seconds until the next reset |
| `Too many concurrent requests for this key (limit N)` | The member is at their concurrency limit (default `PLATFORM_DEFAULT_CONCURRENCY=24`) | `1` |
| All accounts quota-limited or unavailable | The pool is out of accounts | Time of the earliest recovery |

The gateway never changes request content; it only admits or rejects.

## Serving Beyond Localhost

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

## Allowed Host Names

The web UI (`/admin`, `/me`, `/login`, `/invite`, `/join`, `/api/...`, `/static/...`) and `/metrics` answer only to allowed host names. This stops DNS rebinding, where a hostile web page points its own domain at your gateway's address so that the browser treats the gateway as part of that page's site. The `/v1/...` API and `/health` are never checked.

- **Outside team mode** the allowed names are `localhost`, `127.0.0.1`, `[::1]` and `SERVER_HOST` (a loopback address there), plus any names listed in `PLATFORM_ALLOWED_HOSTS`. Nothing needs to be set.
- **In team mode** list the names people use to open the gateway, separated by commas, without a scheme or path:

  ```env
  PLATFORM_ALLOWED_HOSTS="gateway.example.com"
  ```

  A port in an entry or in the request's `Host` header is ignored, and the loopback names stay allowed. An entry that is not a host name stops startup with a message.
- **In team mode with the list empty** the check is off and startup logs a WARNING. A gateway behind a TLS reverse proxy is in team mode, so set the list there too.

A request with any other `Host` header gets HTTP 421 with the error `bad_host`. That includes opening the gateway by a raw IP address that is not listed, such as `https://203.0.113.10/admin`. Add the address to the list if people open the gateway that way.

## Upgrade Notes

- The first start after upgrading to this version signs out every admin web session once, because the stored admin-secret fingerprint changes format. Sign in again with `PLATFORM_ADMIN_SECRET`. Member sessions are kept.
- The admin-secret fingerprint in `platform.db` is now a salted scrypt hash, so a copied database costs one scrypt call per guessed secret. Daily snapshots taken before the upgrade still hold the old HMAC-SHA256 fingerprint, which is fast to test guesses against, until they age out after up to `PLATFORM_SNAPSHOT_KEEP` days. If that matters, delete those snapshots from `snapshots/` or change `PLATFORM_ADMIN_SECRET`.
- With the platform off, an Anthropic request that uses native web search and finds no initialized account now gets HTTP 503 with the normal Anthropic error body (`api_error`, `No initialized accounts available`). Before, it failed with an unhandled error (a plain HTTP 500). Startup still refuses to run without an initialized account, so clients normally never see this. With the platform on, the same 503 comes back when the member's request is admitted but no initialized account is eligible: every account is paused, needs re-authorization, has used up its share cap (and this member is not its owner), or has overage disallowed without a usage query confirming it is off.
- The default `PLATFORM_DEFAULT_CONCURRENCY` is now `24` (it was `3`), and a new install creates the admin member with a limit of 64. Members that already exist keep their limit, including an admin member created with `3` by an earlier version. Raise it on the Members page.
- With the platform off and `PROXY_API_KEY=""`, the header `Authorization: Bearer ` (an empty key) used to be accepted. It now gets 401. Set a non-empty `PROXY_API_KEY` and send it from your clients.
- If you change `PROXY_API_KEY` after the platform has started once, the old value stays the admin member's key and clients using the new value get 401 (a startup WARNING says so). Re-invite the admin member on the Members page and open the link to get a new key, then update those clients.

## Where Data Lives

`PLATFORM_DATA_DIR` holds `platform.db`, the daily snapshots and the accounts the gateway logged in. The default is `~/.local/state/kiro-gateway/platform`, or `%LOCALAPPDATA%\kiro-gateway\platform` when `LOCALAPPDATA` is set (Windows). A snapshot is written once a day and the newest 7 are kept (`PLATFORM_SNAPSHOT_KEEP`, `0` for none). Per-request usage rows are kept 90 days (`PLATFORM_USAGE_RETENTION_DAYS`). Back up the directory, or at least `snapshots/`, with your usual backups.

At every start, before it serves requests, the gateway cleans up `<data_dir>/accounts/`. It deletes account directories that no account in the database refers to, such as what an interrupted device login or a failed removal left behind, and temporary token files older than one hour in the directories still in use. It looks only at directories with the gateway's own names (32 hex characters) and touches nothing outside `<data_dir>/accounts/`. It never follows a symbolic link or Windows junction: one that stands where an account directory or a temporary file would be is left alone. If the path of a live account's file cannot be resolved, the sweep deletes no directory at all. One INFO line gives the counts.

## Security Notes

- Member keys are stored only as hashes. A key is shown once, when it is issued or reset.
- Tokens of accounts the gateway logged in are stored unencrypted, with `0600` permissions, under `<data_dir>/accounts/`. Protect the directory like any credentials file.
- Invite and join tokens are redacted from logs, and tracebacks never print variable values. Logs name a member by name and the last 4 characters of the key.
- Web sessions last 12 hours idle and 7 days at most. Writes check an Origin header and a CSRF token. Failed sign-ins are limited to 5 per IP per minute.
- Changing `PLATFORM_ADMIN_SECRET` signs out every admin session on the next start. Member sessions are kept.
- With the platform on, CORS no longer allows credentials, so a browser page on another origin cannot send the session cookie. API clients send keys in headers and are not affected.
