# 团队平台

[← 返回 README](README.md)

团队平台让一个网关服务多个人。每位成员有自己的 API 密钥、每月额度和并发上限。管理员页面用来管理成员和 Kiro 账户，每位成员也有查看自己用量的页面。该功能默认关闭；`PLATFORM_ENABLED=false` 时，下面描述的内容都不会生效。

## 如何启用

团队平台依赖[账户系统](accounts.md)。在 `.env` 中添加：

```env
ACCOUNT_SYSTEM=true
PLATFORM_ENABLED=true
PLATFORM_ADMIN_SECRET="至少16个字符的随机长字符串"
PROXY_API_KEY="your-own-gateway-password"
# PLATFORM_DATA_DIR=""   # 可选，见"数据存放位置"
```

请用 `python main.py` 启动网关。直接运行 `uvicorn main:app` 会跳过下面的 TLS 和服务检查，开启平台后不要这样启动。

以下情况启动会失败并给出提示：`ACCOUNT_SYSTEM` 未开启、管理员密钥短于 16 个字符或与 `PROXY_API_KEY` 相同、`PROXY_API_KEY` 仍是内置默认值。开启平台后，`/docs`、`/redoc` 和 `/openapi.json` 会关闭，访问 `/metrics` 需要 `Authorization: Bearer <PLATFORM_ADMIN_SECRET>` 或管理员会话。

## 首次登录

1. 打开 `http://127.0.0.1:8000/admin`，用 `PLATFORM_ADMIN_SECRET` 登录。
2. 您原有的 `PROXY_API_KEY` 会保留，成为管理员成员自己的 API 密钥，现有客户端无需改动。管理员成员的并发上限是最高值 64；新成员默认使用 `PLATFORM_DEFAULT_CONCURRENCY`（默认 `24`）。该设置的取值范围是 1 到 64：小于 1 按 1 处理，大于 64 时启动会失败并给出提示。
3. 用密钥登录的成员只能看到成员页面。管理员页面始终需要管理员密钥。

开启平台后，`credentials.json` 只在第一次启动时导入一次。此后以平台数据库为准：之后对 `credentials.json` 的修改会被忽略，网关会输出一行 INFO 日志说明这一点。账户请在管理员页面管理。网关允许在没有任何账户时启动，方便您在页面上添加第一个账户；添加之前会持续输出 WARNING。

## 邀请成员

在管理员页面创建成员（名称、每月额度、并发数），然后复制邀请链接。链接只能使用一次，24 小时后过期。成员打开链接后，会看到自己的密钥（`sk-kg-...`），密钥只显示这一次，同时自动登录到自己的用量页面。成员之后可以在该页面重置自己的密钥；管理员也可以吊销成员的所有密钥、停用成员，或为当月追加额度。

成员把自己的密钥当作 API key 使用，方式与[使用示例](usage-examples.md)中的 `PROXY_API_KEY` 完全相同。密钥只以哈希形式保存，任何人都无法读回。

## 添加账户

在管理员页面，可以用三种方式添加 Kiro 账户：

- **本机 kiro-cli 数据库。** 填写网关所在主机上 kiro-cli SQLite 文件的路径。这类账户归管理员所有。
- **AWS 设备登录。** 网关发起 AWS 设备登录，并显示验证码和链接。需要设置 `PLATFORM_SSO_START_URL`、`PLATFORM_SSO_REGION` 和 `PLATFORM_PROFILE_ARN`（三项要么全设，要么都不设）：

  ```env
  PLATFORM_SSO_START_URL="https://example-org.awsapps.com/start"
  PLATFORM_SSO_REGION="us-east-1"
  PLATFORM_PROFILE_ARN="arn:aws:codewhisperer:us-east-1:111122223333:profile/EXAMPLE"
  ```

  不支持 Builder ID 的起始地址。
- **所有者邀请。** 选择一位成员并创建邀请。成员打开链接后自己登录 AWS，由此创建一个归该成员所有的账户。所有者可以暂停或恢复该账户，并查看其他人用了多少。账户名称对所有者不可见，他们的页面按加入日期标识每个账户。

管理员可以对每个账户设置：暂停、限制其他成员每月可使用的额度上限，以及允许或禁止 overage。overage 默认允许。禁止后，只有最近一次用量查询确认 Kiro 端 overage 已关闭时，才会使用该账户；用量查询失败或状态未知时不会使用。每次启动时，网关会先重新查询这些账户的用量，然后才开始处理请求。查询逐个进行，两次之间间隔 8 到 20 秒，所以每多一个这样的账户，启动最多会多花约 30 秒（每次查询最多等 10 秒，加上两次查询之间的间隔）。开始查询前会先输出一行 INFO 日志，给出最长耗时：`Refreshing usage of N overage-restricted account(s) before serving; this takes up to ~S s`。`ACCOUNT_USAGE_POLL_INTERVAL`（默认 `21600` 秒）决定网关多快能发现您在 Kiro 端所做的更改；需要更快发现时，请在 `.env` 中调小它。

刷新令牌已被吊销（`invalid_grant`）的账户会标记为"需要重新授权"并被跳过。页面会在存储的重新授权日期前 14 天提醒。对于管理员所有的账户，请用 kiro-cli 重新登录，然后点击"重新检查"；由网关登录的账户可以直接在页面上重新授权。

## 额度、限制与两种 429

一个月指 UTC 日历月，在每月 1 日 00:00 UTC 重置。请求计入它开始时所在的月份。额度按 Kiro 计量的 credits 计算，客户端中途取消的流式请求也包含在内。

成员的请求可能因两个不同原因被 429 拒绝，此外还有账户系统的"账户池耗尽"429：

| 429 消息 | 原因 | `Retry-After` |
|----------|------|---------------|
| `Monthly credit allowance used up (...)` | 成员已用完额度和追加额度 | 距下次重置的秒数 |
| `Too many concurrent requests for this key (limit N)` | 成员达到并发上限（默认 `PLATFORM_DEFAULT_CONCURRENCY=24`） | `1` |
| 所有账户都受配额限制或不可用 | 账户池没有可用账户 | 最早恢复的时间 |

网关不会修改请求内容，只负责放行或拒绝。

## 对外提供服务

设置 `PLATFORM_TEAM_MODE=true` 或 `PLATFORM_ALLOW_PLAIN_HTTP=true`，或 `SERVER_HOST` 不是回环地址（默认的 `0.0.0.0` 也算）时，团队模式生效。团队模式下，必须满足以下之一，网关才会启动：

- **由网关自己提供 TLS。** 同时设置 `SSL_CERTFILE` 和 `SSL_KEYFILE`，且都指向已存在的文件。团队模式下只设置其中一个时，启动会失败并给出提示。不在团队模式，或未开启平台时，只设置其中一个会输出一条 WARNING，服务器以明文 HTTP 运行。
- **前面有 TLS 反向代理。** 设置 `PLATFORM_ALLOW_PLAIN_HTTP=true`。代理必须原样转发 `Host` 头，否则浏览器的写操作会通不过 Origin 检查。把 `FORWARDED_ALLOW_IPS` 设为代理的地址，例如 `FORWARDED_ALLOW_IPS=203.0.113.10`。网关会拒绝 `FORWARDED_ALLOW_IPS=*`，因为这样 uvicorn 会信任客户端自己提供的 `X-Forwarded-For`。同时请设置 [`PLATFORM_ALLOWED_HOSTS`](#允许的主机名)。

  网关运行在 Docker 中、代理运行在 Docker 宿主机上时，连接是从 Docker 网络的网关地址到达网关的，所以要填这个地址。在 Docker 默认的 bridge 网络上，它通常是 `172.17.0.1`：

  ```env
  FORWARDED_ALLOW_IPS=172.17.0.1
  ```

  运行 `docker network inspect bridge`，在 `IPAM.Config` 下的 `Gateway` 字段里可以看到您的实际地址。本仓库的 `docker-compose.yml` 使用自己的网络，请改为运行 `docker network inspect kiro-gateway-network`。如果代理也运行在同一网络的容器里，请填写那个容器的地址。

  反向代理和网关在同一台主机上时，同样算团队模式：只要设置了 `PLATFORM_ALLOW_PLAIN_HTTP=true`，即使 `SERVER_HOST` 是回环地址，团队模式也会生效。请把网关绑定在只有代理能访问到的地址上，代理在同一台主机时就是 `SERVER_HOST=127.0.0.1`。否则其他机器可以绕过代理的 TLS，直接访问网关的明文 HTTP 端口。

只在本机使用平台、前面没有代理时，设置 `SERVER_HOST=127.0.0.1`，并保持 `PLATFORM_ALLOW_PLAIN_HTTP` 关闭。

调试日志会把请求体写到磁盘，所以团队模式下每次启动都是关闭的，不管 `DEBUG_MODE` 写了什么（会有一条 WARNING 说明已忽略）。管理员可以在"设置"里打开它，到下次重启为止，打开期间页面顶部会显示红色横幅。

## 允许的主机名

网页界面（`/admin`、`/me`、`/login`、`/invite`、`/join`、`/api/...`、`/static/...`）和 `/metrics` 只响应允许的主机名。这是为了防止 DNS 重绑定：恶意网页把自己的域名解析到您网关的地址上，浏览器就会把网关当成那个网页所在站点的一部分。`/v1/...` API 和 `/health` 从不检查。

- **不在团队模式时**，允许的主机名是 `localhost`、`127.0.0.1`、`[::1]` 和 `SERVER_HOST`（此时它是回环地址），再加上 `PLATFORM_ALLOWED_HOSTS` 里列出的名称。无需设置。
- **团队模式下**，请列出大家打开网关时使用的主机名，用逗号分隔，不带协议和路径：

  ```env
  PLATFORM_ALLOWED_HOSTS="gateway.example.com"
  ```

  条目里的端口和请求 `Host` 头里的端口都会被忽略，回环名称始终允许。某个条目不是主机名时，启动会失败并给出提示。
- **团队模式下列表为空时**，不做这项检查，启动时会输出一条 WARNING。网关在 TLS 反向代理后面时也属于团队模式，所以同样要设置这个列表。

`Host` 头不在列表里的请求会收到 HTTP 421，错误为 `bad_host`。用未列出的 IP 地址直接打开网关也是如此，例如 `https://203.0.113.10/admin`。如果大家需要这样打开网关，请把该地址加入列表。

## 升级说明

- 升级到此版本后第一次启动时，所有管理员网页会话都会退出登录一次，因为保存的管理员密钥指纹换了格式。请用 `PLATFORM_ADMIN_SECRET` 重新登录。成员会话不受影响。
- `platform.db` 中的管理员密钥指纹现在是加盐的 scrypt 哈希，拿到数据库副本的人每猜一次密钥都要做一次 scrypt 计算。升级前生成的每日快照里仍是旧的 HMAC-SHA256 指纹，用它验证猜测很快；这些快照最多要过 `PLATFORM_SNAPSHOT_KEEP` 天才会被轮换掉。如果您在意这一点，请删除 `snapshots/` 中的这些快照，或者更换 `PLATFORM_ADMIN_SECRET`。
- 未开启平台时，使用原生 web search 的 Anthropic 请求如果找不到已初始化的账户，现在会返回 HTTP 503，以及正常的 Anthropic 错误体（`api_error`，`No initialized accounts available`）。以前这种情况会抛出未处理的异常（纯文本的 HTTP 500）。没有已初始化的账户时网关仍然不会启动，所以客户端通常遇不到这种情况。开启平台时，如果成员的请求已被放行，但没有任何已初始化的账户可用，也会返回同样的 503。不可用的原因包括：账户已暂停、需要重新授权、账户的共享额度已用完（且该成员不是它的所有者），或者禁止了 overage 而用量查询尚未确认 overage 已关闭。
- `PLATFORM_DEFAULT_CONCURRENCY` 的默认值改为 `24`（原来是 `3`），新安装时创建的管理员成员并发上限为 64。已有成员保持原来的上限，包括旧版本以 `3` 创建的管理员成员。如需调高，请在"成员"页面修改。
- 未开启平台且 `PROXY_API_KEY=""` 时，以前请求头 `Authorization: Bearer `（空密钥）也能通过，现在会返回 401。请把 `PROXY_API_KEY` 设为非空值，并在客户端里使用它。
- 平台启动过一次之后再修改 `PROXY_API_KEY`，管理员成员的密钥仍是旧值，使用新值的客户端会收到 401（启动时会有一条 WARNING 提示）。请在"成员"页面重新邀请管理员成员，打开链接拿到新密钥，再更新这些客户端。

## 数据存放位置

`PLATFORM_DATA_DIR` 下存放 `platform.db`、每日快照，以及由网关登录的账户。默认位置是 `~/.local/state/kiro-gateway/platform`；设置了 `LOCALAPPDATA` 时（Windows）为 `%LOCALAPPDATA%\kiro-gateway\platform`。数据库每天写一次快照，保留最近 7 份（`PLATFORM_SNAPSHOT_KEEP`，设为 `0` 则不保留）。逐请求的用量记录保留 90 天（`PLATFORM_USAGE_RETENTION_DAYS`）。请把该目录（至少 `snapshots/`）纳入日常备份。

每次启动时，网关会在开始处理请求之前清理 `<data_dir>/accounts/`：删除数据库中没有任何账户引用的账户目录（例如中断的设备登录或删除失败后留下的目录），以及仍在使用的目录里超过一小时的临时令牌文件。它只处理以网关自己的命名方式（32 个十六进制字符）命名的目录，也不会碰 `<data_dir>/accounts/` 以外的任何内容。它从不跟随符号链接或 Windows 目录联接（junction）：出现在账户目录或临时文件位置上的链接会原样保留。如果某个在用账户的文件路径无法解析，这次清理不会删除任何目录。清理结果会以一行 INFO 日志给出数量。

## 安全说明

- 成员密钥只以哈希形式保存，只在签发或重置时显示一次。
- 由网关登录的账户的令牌以未加密形式保存在 `<data_dir>/accounts/` 下，文件权限为 `0600`。请像对待其他凭据文件一样保护该目录。
- 邀请和加入令牌会从日志中脱敏，异常堆栈不会打印变量值。日志中成员以名称和密钥末 4 位标识。
- 网页会话空闲 12 小时或最长 7 天后失效。写操作会检查 Origin 头和 CSRF 令牌。登录失败每个 IP 每分钟最多 5 次。
- 修改 `PLATFORM_ADMIN_SECRET` 后，下次启动时所有管理员会话都会退出登录，成员会话不受影响。
- 开启平台后，CORS 不再允许携带凭据，其他来源的网页无法发送会话 cookie。API 客户端通过请求头发送密钥，不受影响。
