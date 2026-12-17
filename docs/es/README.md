<div align="center">

# 👻 Kiro Gateway

**Gateway proxy para Kiro API (Amazon Q Developer / AWS CodeWhisperer)**

[🇬🇧 English](../../README.md) • [🇷🇺 Русский](../ru/README.md) • [🇨🇳 中文](../zh/README.md) • 🇪🇸 Español • [🇮🇩 Indonesia](../id/README.md) • [🇧🇷 Português](../pt/README.md) • [🇯🇵 日本語](../ja/README.md) • [🇰🇷 한국어](../ko/README.md)

Hecho con ❤️ por [@Jwadow](https://github.com/jwadow)

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)

*Usa modelos Claude de Kiro con Claude Code, OpenCode, OpenClaw, Claw Code, Codex app, Cursor, Cline, Roo Code, Kilo Code, Obsidian, OpenAI SDK, LangChain, Continue y otras herramientas compatibles con OpenAI o Anthropic*

[Modelos](#-modelos) • [Características](#-características) • [Inicio Rápido](#-inicio-rápido) • [Configuración](#%EF%B8%8F-configuración) • [Documentación](#-documentación)

</div>

---

## 🤖 Modelos

El gateway ofrece los modelos que tu suscripción de Kiro tiene disponibles en el IDE o la CLI; `GET /v1/models` los lista. La disponibilidad depende de tu plan y cambia con el tiempo. Cualquier formato de nombre funciona: `claude-sonnet-4-5`, `claude-sonnet-4.5` o `claude-sonnet-4-5-20250929`. Hay ejemplos de modelos en el [README en inglés](../../README.md#-models).

---

## ✨ Características

| Característica | Descripción |
|----------------|-------------|
| 🔌 **API compatible con OpenAI** | Funciona con cualquier herramienta compatible con OpenAI |
| 🔌 **API compatible con Anthropic** | Endpoint nativo `/v1/messages` |
| 🔀 **Soporte de Múltiples Cuentas** | Conmutación inteligente entre múltiples cuentas |
| 🌐 **Soporte de VPN/Proxy** | Proxy HTTP/SOCKS5 para redes restringidas |
| 🧠 **Pensamiento Extendido** | El razonamiento es exclusivo de nuestro proyecto |
| 👁️ **Soporte de Visión** | Envía imágenes al modelo |
| 🔍 **Búsqueda Web** | Busca información actualizada en internet |
| 🛠️ **Llamada de Herramientas** | Soporta llamada de funciones |
| 💬 **Historial completo de mensajes** | Pasa el contexto completo de la conversación |
| 📡 **Streaming** | Soporte completo de streaming SSE |
| 🔄 **Lógica de Reintentos** | Reintentos automáticos en errores (403, 429, 5xx) |
| 📋 **Lista extendida de modelos** | Incluyendo modelos versionados |
| 🔐 **Gestión inteligente de tokens** | Actualización automática antes de la expiración |

---

## 🚀 Inicio Rápido

**Elige tu método de implementación:**
- 🐍 **Python Nativo** - Control total, depuración fácil
- 🐳 **Docker** - Entorno aislado, implementación fácil → [ir a Docker](../en/docker.md)

### Prerrequisitos

- Python 3.10+ (Linux, macOS, Windows)
- Uno de los siguientes:
  - [Kiro IDE](https://kiro.dev/) con cuenta iniciada, O
  - [Kiro CLI](https://kiro.dev/cli/) con AWS SSO (AWS IAM Identity Center, OIDC) - Builder ID gratuito o cuenta empresarial

### Instalación

```bash
# Clona el repositorio (requiere Git)
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway

# O descarga el ZIP: Code → Download ZIP → extrae → abre la carpeta kiro-gateway

# Instala las dependencias
pip install -r requirements.txt

# Configura (ver sección Configuración)
cp .env.example .env    # Windows cmd: copy .env.example .env
# Copia y edita .env con tus credenciales

# Inicia el servidor
python main.py

# O con puerto personalizado (si 8000 está ocupado)
python main.py --port 9000
```

El servidor estará disponible en `http://localhost:8000`

> ⚠️ **Seguridad:** por defecto el gateway escucha en todas las interfaces (`0.0.0.0`) y el `PROXY_API_KEY` incorporado es público. Define tu propia clave larga y aleatoria, e inicia con `python main.py --host 127.0.0.1` si solo esta máquina debe acceder.

---

## ⚙️ Configuración

La configuración vive en `.env`; [`.env.example`](../../.env.example) lista cada opción con su valor por defecto. Además de `PROXY_API_KEY` necesitas una fuente de credenciales:

- **Opción 1: Archivo JSON de Credenciales (Kiro IDE / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/kiro-auth-token.json"`
- **Opción 2: Variables de Entorno (archivo .env)** — `REFRESH_TOKEN="..."`
- **Opción 3: Credenciales AWS SSO (kiro-cli / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/<file>.json"`
- **Opción 4: Base de datos SQLite de kiro-cli** — `KIRO_CLI_DB_FILE="~/.local/share/kiro-cli/data.sqlite3"`

Los formatos de archivo, las regiones, el uso de varias cuentas y el resto de opciones se describen en [Configuration](../en/configuration.md) y [Account System](../en/accounts.md) (en inglés).

---

## 📡 Referencia de API

### Endpoints

| Endpoint | Método | Descripción |
|----------|--------|-------------|
| `/` | GET, HEAD | Verificación de salud |
| `/health` | GET, HEAD | Verificación de salud detallada |
| `/v1/models` | GET | Lista modelos disponibles |
| `/v1/chat/completions` | POST | OpenAI Chat Completions API |
| `/v1/responses` | POST | OpenAI Responses API |
| `/v1/messages` | POST | Anthropic Messages API |
| `/v1/messages/count_tokens` | POST | Conteo de tokens de Anthropic |
| `/metrics` | GET | Métricas de Prometheus (con la plataforma de equipo activa, requiere el secreto de administrador) |

---

## 📚 Documentación

Guías detalladas (en inglés):

- [Configuration](../en/configuration.md)
- [Account System](../en/accounts.md)
- [Team Platform](../en/team-platform.md)
- [Docker Deployment](../en/docker.md)
- [Usage Examples](../en/usage-examples.md)
- [Troubleshooting](../en/troubleshooting.md)
- [Architecture](../en/ARCHITECTURE.md)

---

## 📜 Licencia

Este proyecto está licenciado bajo la **GNU Affero General Public License v3.0 (AGPL-3.0)**.

Esto significa:
- ✅ Puedes usar, modificar y distribuir este software
- ✅ Puedes usarlo con fines comerciales
- ⚠️ **Debes revelar el código fuente** cuando distribuyas el software
- ⚠️ **El uso en red es distribución** — si ejecutas una versión modificada en un servidor y permites que otros interactúen con ella, debes hacer el código fuente disponible para ellos
- ⚠️ Las modificaciones deben ser liberadas bajo la misma licencia

Consulta el archivo [LICENSE](../../LICENSE) para el texto completo de la licencia.

### ¿Por qué AGPL-3.0?

AGPL-3.0 asegura que las mejoras a este software beneficien a toda la comunidad. Si modificas este gateway y lo despliegas como un servicio, debes compartir tus mejoras con tus usuarios.

### Acuerdo de Licencia de Contribuidor (CLA)

Al enviar una contribución a este proyecto, aceptas los términos de nuestro [Acuerdo de Licencia de Contribuidor (CLA)](../../CLA.md). Esto asegura que:
- Tienes el derecho de enviar la contribución
- Otorgas al mantenedor derechos para usar y relicenciar tu contribución
- El proyecto permanece legalmente protegido

---

## ⚠️ Descargo de Responsabilidad

Este proyecto no está afiliado, respaldado ni patrocinado por Amazon Web Services (AWS), Anthropic o Kiro IDE. Úsalo bajo tu propio riesgo y en cumplimiento con los términos de servicio de las APIs subyacentes.

---

<div align="center">

**[⬆ Volver Arriba](#-kiro-gateway)**

</div>
