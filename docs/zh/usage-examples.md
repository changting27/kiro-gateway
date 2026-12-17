# 使用示例

[← 返回 README](README.md)

示例使用 `http://localhost:8000` 和密钥 `my-super-secret-password-123`。请换成您网关的地址和您的
`PROXY_API_KEY`（开启[团队平台](team-platform.md)后，换成您个人的 `sk-kg-...` 密钥）。模型名来自
`GET /v1/models`；`claude-sonnet-4-5`、`claude-sonnet-4.5`、`claude-sonnet-4-5-20250929` 等写法都会被规范化。

## 接入客户端

把客户端的 base URL 指向网关，并把您的密钥当作 API key。

| 客户端类型 | Base URL | 密钥放在 |
|------------|----------|----------|
| OpenAI SDK 和兼容 OpenAI 的工具 | `http://localhost:8000/v1` | `api_key`（以 `Authorization: Bearer` 发送） |
| Anthropic SDK、Claude Code | `http://localhost:8000` | `api_key` / `ANTHROPIC_API_KEY`（以 `x-api-key` 发送；`Authorization: Bearer` 也可以） |
| Codex 等 Responses API 客户端 | `http://localhost:8000/v1` | 客户端配置中指定的环境变量 |

以 Claude Code 为例：

```bash
export ANTHROPIC_BASE_URL="http://localhost:8000"
export ANTHROPIC_API_KEY="my-super-secret-password-123"
claude
```

Codex 从 `~/.codex/config.toml` 读取自定义提供方：

```toml
model = "claude-sonnet-4.5"
model_provider = "kiro"

[model_providers.kiro]
name = "Kiro Gateway"
base_url = "http://localhost:8000/v1"
env_key = "KIRO_GATEWAY_API_KEY"
wire_api = "responses"
```

然后先执行 `export KIRO_GATEWAY_API_KEY="my-super-secret-password-123"`，再运行 `codex`。

## OpenAI Chat Completions

<details>
<summary>🔹 简单 cURL 请求</summary>

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [{"role": "user", "content": "你好！"}],
    "stream": true
  }'
```

> **注意：** 将 `my-super-secret-password-123` 替换为您在 `.env` 文件中设置的 `PROXY_API_KEY`。

</details>

<details>
<summary>🔹 流式请求</summary>

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [
      {"role": "system", "content": "你是一个有帮助的助手。"},
      {"role": "user", "content": "2+2 等于多少？"}
    ],
    "stream": true
  }'
```

</details>

<details>
<summary>🛠️ 带工具调用</summary>

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [{"role": "user", "content": "伦敦的天气怎么样？"}],
    "tools": [{
      "type": "function",
      "function": {
        "name": "get_weather",
        "description": "获取某个位置的天气",
        "parameters": {
          "type": "object",
          "properties": {
            "location": {"type": "string", "description": "城市名称"}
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
    api_key="my-super-secret-password-123"  # 您在 .env 中的 PROXY_API_KEY
)

response = client.chat.completions.create(
    model="claude-sonnet-4-5",
    messages=[
        {"role": "system", "content": "你是一个有帮助的助手。"},
        {"role": "user", "content": "你好！"}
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
    api_key="my-super-secret-password-123",  # 您在 .env 中的 PROXY_API_KEY
    model="claude-sonnet-4-5"
)

response = llm.invoke("你好，你好吗？")
print(response.content)
```

</details>

## OpenAI Responses

网关是无状态的：接受 `previous_response_id` 和 `store`，但不保存任何内容，所以每次请求都要在 `input`
中发送完整对话（Codex 就是这样做的）。

<details>
<summary>🔹 cURL 请求</summary>

```bash
curl http://localhost:8000/v1/responses \
  -H "Authorization: Bearer my-super-secret-password-123" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "instructions": "你是一个有帮助的助手。",
    "input": "你好！",
    "stream": true
  }'
```

</details>

<details>
<summary>🐍 Python OpenAI SDK</summary>

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="my-super-secret-password-123"  # 您在 .env 中的 PROXY_API_KEY
)

response = client.responses.create(
    model="claude-sonnet-4-5",
    input="你好！"
)
print(response.output_text)
```

</details>

## Anthropic Messages

<details>
<summary>🔹 简单 cURL 请求</summary>

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "你好！"}]
  }'
```

> **注意：** Anthropic API 使用 `x-api-key` 头而不是 `Authorization: Bearer`。两者都支持。

</details>

<details>
<summary>🔹 带系统提示</summary>

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "system": "你是一个有帮助的助手。",
    "messages": [{"role": "user", "content": "你好！"}]
  }'
```

> **注意：** 在 Anthropic API 中，`system` 是一个单独的字段，而不是消息。

</details>

<details>
<summary>📡 流式传输</summary>

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "max_tokens": 1024,
    "stream": true,
    "messages": [{"role": "user", "content": "你好！"}]
  }'
```

</details>

<details>
<summary>🐍 Python Anthropic SDK</summary>

```python
import anthropic

client = anthropic.Anthropic(
    api_key="my-super-secret-password-123",  # 您在 .env 中的 PROXY_API_KEY
    base_url="http://localhost:8000"
)

# 非流式
response = client.messages.create(
    model="claude-sonnet-4-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "你好！"}]
)
print(response.content[0].text)

# 流式
with client.messages.stream(
    model="claude-sonnet-4-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "你好！"}]
) as stream:
    for text in stream.text_stream:
        print(text, end="", flush=True)
```

</details>

<details>
<summary>🔢 计算 token 数</summary>

```bash
curl http://localhost:8000/v1/messages/count_tokens \
  -H "x-api-key: my-super-secret-password-123" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-5",
    "messages": [{"role": "user", "content": "你好！"}]
  }'
```

返回 `{"input_tokens": N}`。这个数由网关本地的分词器计算，是估计值。

</details>
