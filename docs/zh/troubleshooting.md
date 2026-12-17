# 故障排除

[← 返回 README](README.md)

## 调试日志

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

> **隐私：** 调试文件包含完整对话，`kiro_request_body.json` 还包含您的 `profileArn`，其中有您的 AWS 账户 ID。令牌和网关 API 密钥不会写入。`debug_logs/` 已被 git 忽略；分享这些文件之前（例如贴到公开 issue），请替换 `profileArn` 的值并删除任何隐私内容。

## 可观测性

网关为每个请求记录**指标**（延迟、token 用量、状态、重试次数），并给每个请求打上唯一的**请求 ID**，这个 ID 贯穿日志，可以端到端追踪。默认开启。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `OBSERVABILITY_ENABLED` | `true` | 逐请求指标采集的总开关 |
| `OBSERVABILITY_JSONL_ENABLED` | `true` | 每个请求向日志目录追加一条 JSON 记录 |
| `OBSERVABILITY_LOG_DIR` | `observability` | JSONL 指标日志所在目录（已被 git 忽略） |

- **`GET /metrics`** — Prometheus 格式的指标（请求数、延迟、token 用量），供抓取或做看板。
- **请求 ID** — 出现在每一行 loguru 日志中，可以沿整条处理链追踪单个请求。
- **JSONL 输出** — 开启后，每个完成的请求以一条 JSON 记录追加到 `OBSERVABILITY_LOG_DIR/` 下。

完全关闭：

```env
OBSERVABILITY_ENABLED=false
```

## 偶发的 `INVALID_MODEL_ID` 错误

Kiro 可能偶尔对某个模型返回 HTTP 400 且 `reason: INVALID_MODEL_ID`，而同样的请求再发一次就成功。网关只对这一种结构完全匹配的错误自动重试，覆盖 OpenAI Chat、OpenAI Responses 和 Anthropic Messages，流式与非流式都适用。其他 HTTP 400 立即返回。

默认共尝试四次，指数退避并带有限的随机抖动，不刷新令牌，也不改动凭据。高级部署可以在 `.env` 中调整：

```env
INVALID_MODEL_MAX_RETRIES=4
INVALID_MODEL_BASE_RETRY_DELAY=1.0
INVALID_MODEL_MAX_RETRY_DELAY=8.0
INVALID_MODEL_RETRY_JITTER_RATIO=0.25
```

确实不可用的模型在重试次数用完后仍返回 Kiro 原始的 400，原有的错误处理和多账户故障转移保持不变。

## 账户初始化失败且错误信息为空

如果日志中出现 `Failed to initialize account ...`，而该账户的凭据在 `kiro-cli` 中能正常使用，很可能是令牌刷新在收到任何 HTTP 响应之前就失败了，例如到 `oidc.{region}.amazonaws.com` 的 TLS 握手被断开。网关会重试这类在请求发出之前发生的失败（连接错误和连接超时；`TOKEN_REFRESH_MAX_ATTEMPTS`，默认 4），日志行会写出异常名，例如 `ConnectError <- SSLEOFError: ...`。读取错误、读取超时和认证端点返回的 HTTP 错误不会重试，因为服务端可能已经处理了这次刷新。启动时仍然失败的账户会在之后的请求中再次初始化。

## 内容过滤拒绝（"safeguards flagged this message"）

Kiro 的内容过滤有时会拒绝某个模型的请求，而另一个模型能正常回答。Claude Code 等客户端这时会显示拒绝消息。要让网关改试其他模型，请在 `.env` 中列出回退链。链之间用 `;` 分隔，链内模型用 `,` 分隔：

```env
REFUSAL_FALLBACK_MODELS="claude-opus-5.5,claude-opus-5,claude-opus-4.8;claude-sonnet-5.5,claude-sonnet-5,claude-sonnet-4.6"
```

如果响应在模型输出任何内容之前就被拒绝，网关会把同一个请求发给包含所请求模型的那条链中的下一个模型，并返回第一个得到的回答。按上面的例子，`claude-opus-5.5` 的请求会依次尝试 `claude-opus-5` 和 `claude-opus-4.8`，`claude-sonnet-5` 的请求会尝试 `claude-sonnet-4.6`，不在任何链中的模型（例如 haiku）保持原来的拒绝。该功能适用于 OpenAI Chat、OpenAI Responses 和 Anthropic Messages，流式与非流式都适用。响应中的模型名保持客户端请求的名字；网关日志会写明实际回答的模型。

如果拒绝发生在输出已经开始之后（客户端已经收到部分回答），回退不会生效；链中剩下的模型都拒绝时，返回最初的拒绝。该设置默认为空，即保持 Kiro 原生行为。

## 响应缓慢、空闲流中断与客户端超时

上下文很大时，Kiro 可能要花几分钟才产出一个响应，例如模型在写一个很长的工具调用参数（比如整个文件）。网关必须把工具调用缓存到完整为止，所以客户端在这段时间里可能什么也收不到。为保持流不断开，网关在 `STREAMING_KEEPALIVE_INTERVAL` 秒没有输出后发送一个保活帧（Anthropic Messages 上是 `event: ping`，OpenAI Chat 和 Responses 上是一条 SSE 注释）：

```env
STREAMING_KEEPALIVE_INTERVAL=15   # 0 表示关闭保活
```

客户端放弃请求时（关闭了流，或非流式请求超时），网关停止读取上游响应，Kiro 也就不再生成没人接收的回答。这类请求在日志中记为 `client disconnected`，在可观测性指标中记为 `outcome=client_disconnected`（非流式请求的状态为 `499`）。

如果客户端仍然超时，请调高客户端自己的限制；对 Claude Code 来说是 `API_TIMEOUT_MS`（整个请求，默认 600000）和 `CLAUDE_STREAM_IDLE_TIMEOUT_MS`（流内的静默时间）。让模型把大文件分成几次较小的编辑来写，可以避开长时间的静默。

同样的静默也可能断开网关与 Kiro 之间的连接。保活帧只发给客户端；Kiro 前面的代理或 `STREAMING_READ_TIMEOUT` 仍可能关闭长时间没有数据的上游连接（在某个部署中，代理大约 120 秒后关闭了连接）。缓冲响应的代理还可能把所有内容压住，直到关闭前才一次性放出。当上游连接在响应开始后断开时，网关会计算断开时连接已经静默了多久（从请求发出的时刻算起；如果发生过上面那种一次性放出，放出之前的静默也计入），并检查当时哪个工具调用尚未完成。静默至少 60 秒时，错误信息会写明静默时长和工具名，并建议使用更小的工具调用，因为重试同一个请求通常会以同样方式失败，例如：

```text
The upstream connection was closed 125s after the request was sent. Before that,
no data arrived for 125s, while the model was writing the arguments of tool
'Write' (42 bytes received). ...
```

较短的中断仍使用通用消息，并附上连接详情。非流式请求在返回错误前仍会重发一次。在响应头到达之前就断开的连接保持通用的网络错误。

每种 API 都会在 `Upstream stream interrupted` 这一行日志中记录诊断。Anthropic 流和所有非流式响应还会把诊断返回给客户端。上游断开时，网关目前以 `data: [DONE]` 结束 OpenAI Chat 和 Responses 流，不在其中发送错误文字。如果网关运行在这样的代理之后，请让代理的运维人员调高对 `runtime.*.kiro.dev` 的上游读取超时。

## 上游返回 HTML 404，提示"模型可能不存在"

如果 Claude Code 等客户端报告某个模型不存在，而 `/v1/models` 明明列出了它，并且 `debug_logs/error_info.json` 显示的是 HTML 的 `404 Not Found`（例如来自 `openresty`），而不是 AWS 的 JSON 错误，说明您网络路径上的某个代理拒绝了请求路径。网关把生成请求发往标准的 `POST https://runtime.{region}.kiro.dev/`，操作名放在 `x-amz-target` 头中，与官方 Kiro 客户端一致。只有当您的网络确实要求旧的 REST 别名时，才覆盖它：

```env
KIRO_GENERATE_ASSISTANT_RESPONSE_PATH="/generateAssistantResponse"
```

不要为了解决这个问题绕过您网络对 `*.kiro.dev` 的 DNS：换一条出口路径可能看到不同的模型目录。

网关在每种 API 上都能识别这类中间层响应（响应体是标记语言，且没有 AWS 的 `x-amzn-requestid` 头），返回 HTTP `502` 并附上说明，而不是转发有误导性的 `404`。`429` 和 `5xx` 保持原状态码，客户端的重试行为不变；这类错误从不触发账户故障转移。非默认的 `KIRO_GENERATE_ASSISTANT_RESPONSE_PATH` 会在启动时记录一次。

## 连接问题

**错误："Name or service not known" 或 DNS 解析失败**

您所在的地区可能无法公开解析 Q API 端点。请使用 VPN 或代理：

```env
VPN_PROXY_URL=http://127.0.0.1:7890
```

详见 [VPN/代理支持](configuration.md#vpn代理支持)。

---

**错误：通过代理时出现 "503 Service Unavailable"**

Q API 端点只存在于特定区域。请尝试其他区域：

```env
KIRO_API_REGION="eu-central-1"  # 或 us-east-1
```

通常可以访问的区域：`us-east-1`、`eu-central-1`

---

**OIDC 正常但 Q API 失败**

您的 SSO 区域可能与 Q API 区域不同。网关会从凭据中自动检测，但您也可以手动覆盖：

```env
KIRO_API_REGION="eu-central-1"
```
