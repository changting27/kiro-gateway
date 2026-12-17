<div align="center">

# 👻 Kiro Gateway

**Gateway proxy para Kiro API (Amazon Q Developer / AWS CodeWhisperer)**

[🇬🇧 English](../../README.md) • [🇷🇺 Русский](../ru/README.md) • [🇨🇳 中文](../zh/README.md) • [🇪🇸 Español](../es/README.md) • [🇮🇩 Indonesia](../id/README.md) • 🇧🇷 Português • [🇯🇵 日本語](../ja/README.md) • [🇰🇷 한국어](../ko/README.md)

Feito com ❤️ por [@Jwadow](https://github.com/jwadow)

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)

*Use modelos Claude do Kiro com Claude Code, OpenCode, OpenClaw, Claw Code, Codex app, Cursor, Cline, Roo Code, Kilo Code, Obsidian, OpenAI SDK, LangChain, Continue e outras ferramentas compatíveis com OpenAI ou Anthropic*

[Modelos](#-modelos) • [Recursos](#-recursos) • [Início Rápido](#-início-rápido) • [Configuração](#%EF%B8%8F-configuração) • [Documentação](#-documentação)

</div>

---

## 🤖 Modelos

O gateway oferece os modelos que sua assinatura do Kiro disponibiliza no IDE ou na CLI; `GET /v1/models` lista esses modelos. A disponibilidade depende do seu plano e muda com o tempo. Qualquer formato de nome funciona: `claude-sonnet-4-5`, `claude-sonnet-4.5` ou `claude-sonnet-4-5-20250929`. Há exemplos de modelos no [README em inglês](../../README.md#-models).

---

## ✨ Recursos

| Recurso | Descrição |
|---------|-----------|
| 🔌 **API compatível com OpenAI** | Funciona com qualquer ferramenta compatível com OpenAI |
| 🔌 **API compatível com Anthropic** | Endpoint nativo `/v1/messages` |
| 🔀 **Suporte a Múltiplas Contas** | Alternância inteligente entre múltiplas contas |
| 🌐 **Suporte a VPN/Proxy** | Proxy HTTP/SOCKS5 para redes restritas |
| 🧠 **Pensamento Estendido** | Raciocínio é exclusivo do nosso projeto |
| 👁️ **Suporte a Visão** | Envie imagens para o modelo |
| 🔍 **Busca na Web** | Busque informações atualizadas na internet |
| 🛠️ **Chamada de Ferramentas** | Suporta chamada de funções |
| 💬 **Histórico completo de mensagens** | Passa o contexto completo da conversa |
| 📡 **Streaming** | Suporte completo a streaming SSE |
| 🔄 **Lógica de Retry** | Retentativas automáticas em erros (403, 429, 5xx) |
| 📋 **Lista estendida de modelos** | Incluindo modelos versionados |
| 🔐 **Gerenciamento inteligente de tokens** | Atualização automática antes da expiração |

---

## 🚀 Início Rápido

**Escolha seu método de implantação:**
- 🐍 **Python Nativo** - Controle total, depuração fácil
- 🐳 **Docker** - Ambiente isolado, implantação fácil → [ir para Docker](../en/docker.md)

### Pré-requisitos

- Python 3.10+ (Linux, macOS, Windows)
- Um dos seguintes:
  - [Kiro IDE](https://kiro.dev/) com conta logada, OU
  - [Kiro CLI](https://kiro.dev/cli/) com AWS SSO (AWS IAM Identity Center, OIDC) - Builder ID gratuito ou conta corporativa

### Instalação

```bash
# Clone o repositório (requer Git)
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway

# Ou baixe o ZIP: Code → Download ZIP → extraia → abra a pasta kiro-gateway

# Instale as dependências
pip install -r requirements.txt

# Configure (veja a seção Configuração)
cp .env.example .env    # Windows cmd: copy .env.example .env
# Copie e edite o .env com suas credenciais

# Inicie o servidor
python main.py

# Ou com porta personalizada (se 8000 estiver ocupada)
python main.py --port 9000
```

O servidor estará disponível em `http://localhost:8000`

> ⚠️ **Segurança:** por padrão o gateway escuta em todas as interfaces (`0.0.0.0`), e o `PROXY_API_KEY` embutido é público. Defina sua própria chave longa e aleatória, e inicie com `python main.py --host 127.0.0.1` se apenas esta máquina precisar acessá-lo.

---

## ⚙️ Configuração

As configurações ficam em `.env`; [`.env.example`](../../.env.example) lista cada opção com seu valor padrão. Além de `PROXY_API_KEY`, você precisa de uma fonte de credenciais:

- **Opção 1: Arquivo JSON de Credenciais (Kiro IDE / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/kiro-auth-token.json"`
- **Opção 2: Variáveis de Ambiente (arquivo .env)** — `REFRESH_TOKEN="..."`
- **Opção 3: Credenciais AWS SSO (kiro-cli / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/<file>.json"`
- **Opção 4: Banco de dados SQLite do kiro-cli** — `KIRO_CLI_DB_FILE="~/.local/share/kiro-cli/data.sqlite3"`

Formatos de arquivo, regiões, uso de várias contas e todas as outras configurações estão descritos em [Configuration](../en/configuration.md) e [Account System](../en/accounts.md) (em inglês).

---

## 📡 Referência da API

### Endpoints

| Endpoint | Método | Descrição |
|----------|--------|-----------|
| `/` | GET, HEAD | Verificação de saúde |
| `/health` | GET, HEAD | Verificação de saúde detalhada |
| `/v1/models` | GET | Lista modelos disponíveis |
| `/v1/chat/completions` | POST | OpenAI Chat Completions API |
| `/v1/responses` | POST | OpenAI Responses API |
| `/v1/messages` | POST | Anthropic Messages API |
| `/v1/messages/count_tokens` | POST | Contagem de tokens da Anthropic |
| `/metrics` | GET | Métricas do Prometheus (com a plataforma de equipe ativa, exige o segredo de administrador) |

---

## 📚 Documentação

Guias detalhados (em inglês):

- [Configuration](../en/configuration.md)
- [Account System](../en/accounts.md)
- [Team Platform](../en/team-platform.md)
- [Docker Deployment](../en/docker.md)
- [Usage Examples](../en/usage-examples.md)
- [Troubleshooting](../en/troubleshooting.md)
- [Architecture](../en/ARCHITECTURE.md)

---

## 📜 Licença

Este projeto está licenciado sob a **GNU Affero General Public License v3.0 (AGPL-3.0)**.

Isso significa:
- ✅ Você pode usar, modificar e distribuir este software
- ✅ Você pode usá-lo para fins comerciais
- ⚠️ **Você deve divulgar o código-fonte** quando distribuir o software
- ⚠️ **Uso em rede é distribuição** — se você executar uma versão modificada em um servidor e permitir que outros interajam com ela, você deve disponibilizar o código-fonte para eles
- ⚠️ Modificações devem ser lançadas sob a mesma licença

Veja o arquivo [LICENSE](../../LICENSE) para o texto completo da licença.

### Por que AGPL-3.0?

AGPL-3.0 garante que melhorias neste software beneficiem toda a comunidade. Se você modificar este gateway e implantá-lo como um serviço, você deve compartilhar suas melhorias com seus usuários.

### Acordo de Licença de Contribuidor (CLA)

Ao enviar uma contribuição para este projeto, você concorda com os termos do nosso [Acordo de Licença de Contribuidor (CLA)](../../CLA.md). Isso garante que:
- Você tem o direito de enviar a contribuição
- Você concede ao mantenedor direitos de usar e relicenciar sua contribuição
- O projeto permanece legalmente protegido

---

## ⚠️ Aviso Legal

Este projeto não é afiliado, endossado ou patrocinado pela Amazon Web Services (AWS), Anthropic ou Kiro IDE. Use por sua conta e risco e em conformidade com os termos de serviço das APIs subjacentes.

---

<div align="center">

**[⬆ Voltar ao Topo](#-kiro-gateway)**

</div>
