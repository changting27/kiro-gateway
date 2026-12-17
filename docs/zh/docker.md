# Docker 部署

[← 返回 README](README.md)

## 快速开始

```bash
# 1. 克隆并配置
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway
cp .env.example .env
# 使用您的凭据编辑 .env

# 2. 使用 docker-compose 运行
docker-compose up -d

# 3. 检查状态
docker-compose logs -f
curl http://localhost:8000/health
```

## Docker Run（不使用 Compose）

<details>
<summary>🔹 使用环境变量</summary>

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
<summary>🔹 使用凭据文件</summary>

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
<summary>🔹 使用 .env 文件</summary>

```bash
docker run -d -p 8000:8000 --env-file .env --name kiro-gateway ghcr.io/jwadow/kiro-gateway:latest
```

</details>

## Docker Compose 配置

编辑 `docker-compose.yml` 并为您的操作系统取消注释卷挂载：

```yaml
volumes:
  # Kiro IDE 凭据（选择您的操作系统）
  - ~/.aws/sso/cache:/home/kiro/.aws/sso/cache:ro              # Linux/macOS
  # - ${USERPROFILE}/.aws/sso/cache:/home/kiro/.aws/sso/cache:ro  # Windows

  # kiro-cli 数据库（选择您的操作系统）
  - ~/.local/share/kiro-cli:/home/kiro/.local/share/kiro-cli  # Linux/macOS
  # - ${USERPROFILE}/.local/share/kiro-cli:/home/kiro/.local/share/kiro-cli  # Windows

  # 调试日志（可选）
  - ./debug_logs:/app/debug_logs
```

kiro-cli 数据库是以可写方式挂载的，因为网关会把刷新后的令牌写回数据库。如果由宿主机上的 kiro-cli 自己管理令牌，
请设置 `SQLITE_READONLY=true`。

## 在 Docker 中运行团队平台

[团队平台](team-platform.md)把数据库和由网关登录的账户存放在 `PLATFORM_DATA_DIR` 下。容器用户没有家目录，
仓库自带的 `docker-compose.yml` 也没有为这些数据挂载卷，所以请显式设置这个目录并把它放到卷上，否则重建容器后数据会丢失：

```yaml
environment:
  - PLATFORM_DATA_DIR=/data/platform
volumes:
  - ./platform-data:/data/platform
```

请先创建 `./platform-data`，并把它的属主设为容器用户，因为网关启动时会把该目录权限设为 `0700`：
`docker-compose run --rm --entrypoint id kiro-gateway` 会打印该用户的 UID，然后执行 `sudo chown <uid> ./platform-data`。
容器监听 `0.0.0.0`，平台因此处于团队模式，需要 TLS 或 TLS 反向代理，见[对外提供服务](team-platform.md#对外提供服务)。

## 管理命令

```bash
docker-compose logs -f      # 查看日志
docker-compose restart      # 重启
docker-compose down         # 停止
docker-compose pull && docker-compose up -d  # 更新
```

<details>
<summary>🔧 从源代码构建</summary>

```bash
docker build -t kiro-gateway .
docker run -d -p 8000:8000 --env-file .env kiro-gateway
```

</details>
