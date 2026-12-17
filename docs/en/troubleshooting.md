# Troubleshooting

[← Back to README](../../README.md)

## Debug Logging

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

## Observability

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

## Transient `INVALID_MODEL_ID` errors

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

## Account fails to initialize with an empty error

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

## Content-filter refusals ("safeguards flagged this message")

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

## Slow responses, idle-stream aborts and client timeouts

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

## "Model may not exist" with an HTML 404 from upstream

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

## Connection Issues

**Error: "Name or service not known" or DNS resolution failed**

The Q API endpoint may not be publicly resolvable in your region. Use a VPN or proxy:

```env
VPN_PROXY_URL=http://127.0.0.1:7890
```

See [VPN/Proxy Support](configuration.md#vpnproxy-support) for details.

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
