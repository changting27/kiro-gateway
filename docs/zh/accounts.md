# 账户系统

[← 返回 README](README.md)

账户系统通过 `credentials.json` 管理一个或多个 Kiro 账户，并在它们之间故障转移。它是可选的：不开启时，网关只使用 `.env` 中配置的单个账户（见[配置](configuration.md)）。

## 为什么需要

如果您有多个 Kiro 账户，网关可以在一个账户暂时不可用时自动切换到另一个账户。

该系统也适用于单个账户 — 只是没有切换功能。

## 如何启用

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

## 在多个账户之间分摊流量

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

## 故障转移如何工作

当一个账户返回错误（429 速率限制、额度错误、账户受限或网络故障）时，网关会自动尝试列表中的下一个账户。如果一个账户连续多次失败，网关会暂时停止使用它，并定期检查它是否已恢复。

对于单个账户，故障转移不起作用 — 您会收到来自 Kiro API 的原始错误。

`credentials.json` 中 refresh token 相同的条目只加载一次：保留第一个，并用一条 WARNING 指出重复项。

完整的配置示例（包括每个账户的区域设置）请参见 [`credentials.json.example`](../../credentials.json.example)。

## 额度感知账户池

Kiro 在月度额度用完时返回 HTTP 400 且 reason 为 `OVERAGE_REQUEST_LIMIT_EXCEEDED`、`__type` 以
`ServiceQuotaExceededException` 结尾，或 HTTP 402 `MONTHLY_REQUEST_COUNT`。多账户模式下，网关随即尝试下一个账户，
并把出错的账户暂停使用：

| 状态 | 何时进入 | 何时再次使用 |
|------|----------|--------------|
| `healthy` | 正常 | 始终可用 |
| `exhausted` | 只读的 `getUsageLimits` 查询确认已达月度上限，且重置时间在未来 45 天以内 | 重置时间加上 `ACCOUNT_QUOTA_RESET_GRACE` 之后 |
| `blocked` | 收到额度错误，但上限未得到确认，或用量查询失败 | 每隔 `ACCOUNT_QUOTA_PROBE_INTERVAL` 放行一个真实请求试探 |

任何请求成功后，账户都回到 `healthy`。状态保存在 `state.json` 中，重启后仍然有效。

用量查询只尝试一次，不重试，也从不强制刷新令牌，所以查询失败不会改写凭据；任何失败（403、429、5xx、超时）都按
`blocked` 处理。没有可用账户且至少一个账户受额度限制时，客户端收到 HTTP 429，带 `Retry-After` 头，消息中写明最早的恢复时间。

```env
ACCOUNT_USAGE_POLL_INTERVAL=21600  # 后台轮询每个账户用量的间隔；0 表示关闭
ACCOUNT_QUOTA_PROBE_INTERVAL=3600  # 试探 blocked 账户的间隔秒数（最小 60）
ACCOUNT_QUOTA_RESET_GRACE=300      # exhausted 账户在重置时间后再多等的秒数
ACCOUNT_FAILOVER_MAX_SECONDS=120   # 单个请求故障转移的时间上限（最小 10）
```

单账户模式不变：额度错误以该 API 正常的错误格式返回上游错误。
