<div align="center">

# 👻 Kiro Gateway

**Kiro API (Amazon Q Developer / AWS CodeWhisperer) 프록시 게이트웨이**

[🇬🇧 English](../../README.md) • [🇷🇺 Русский](../ru/README.md) • [🇨🇳 中文](../zh/README.md) • [🇪🇸 Español](../es/README.md) • [🇮🇩 Indonesia](../id/README.md) • [🇧🇷 Português](../pt/README.md) • [🇯🇵 日本語](../ja/README.md) • 🇰🇷 한국어

[@Jwadow](https://github.com/jwadow)가 ❤️를 담아 제작

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)

*Kiro의 Claude 모델을 Claude Code, OpenCode, OpenClaw, Claw Code, Codex app, Cursor, Cline, Roo Code, Kilo Code, Obsidian, OpenAI SDK, LangChain, Continue 및 기타 OpenAI 또는 Anthropic 호환 도구와 함께 사용*

[모델](#-모델) • [기능](#-기능) • [빠른-시작](#-빠른-시작) • [설정](#%EF%B8%8F-설정) • [문서](#-문서)

</div>

---

## 🤖 모델

게이트웨이는 사용 중인 Kiro 구독에서 IDE 또는 CLI로 쓸 수 있는 모델을 그대로 제공하며, `GET /v1/models`로 목록을 볼 수 있습니다. 사용 가능한 모델은 요금제에 따라 다르고 시간이 지나면서 바뀝니다. 모델 이름은 `claude-sonnet-4-5`, `claude-sonnet-4.5`, `claude-sonnet-4-5-20250929` 등 어떤 형식이든 됩니다. 모델 예시는 [영어 README](../../README.md#-models)를 참고하세요.

---

## ✨ 기능

| 기능 | 설명 |
|------|------|
| 🔌 **OpenAI 호환 API** | OpenAI 호환 도구와 함께 작동 |
| 🔌 **Anthropic 호환 API** | 네이티브 `/v1/messages` 엔드포인트 |
| 🔀 **다중 계정 지원** | 여러 계정 간의 지능형 페일오버 |
| 🌐 **VPN/프록시 지원** | 제한된 네트워크용 HTTP/SOCKS5 프록시 |
| 🧠 **확장 사고** | 추론 기능은 우리 프로젝트만의 독점 기능 |
| 👁️ **비전 지원** | 모델에 이미지 전송 |
| 🔍 **웹 검색** | 인터넷에서 최신 정보 검색 |
| 🛠️ **도구 호출** | 함수 호출 지원 |
| 💬 **전체 메시지 기록** | 완전한 대화 컨텍스트 전달 |
| 📡 **스트리밍** | 완전한 SSE 스트리밍 지원 |
| 🔄 **재시도 로직** | 오류 시 자동 재시도 (403, 429, 5xx) |
| 📋 **확장 모델 목록** | 버전 모델 포함 |
| 🔐 **스마트 토큰 관리** | 만료 전 자동 갱신 |

---

## 🚀 빠른 시작

**배포 방법을 선택하세요:**
- 🐍 **네이티브 Python** - 완전한 제어, 쉬운 디버깅
- 🐳 **Docker** - 격리된 환경, 쉬운 배포 → [Docker로 이동](../en/docker.md)

### 사전 요구 사항

- Python 3.10+ (Linux, macOS, Windows)
- 다음 중 하나:
  - 로그인된 계정이 있는 [Kiro IDE](https://kiro.dev/), 또는
  - AWS SSO (AWS IAM Identity Center, OIDC)가 있는 [Kiro CLI](https://kiro.dev/cli/) - 무료 Builder ID 또는 기업 계정

### 설치

```bash
# 저장소 클론 (Git 필요)
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway

# 또는 ZIP 다운로드: Code → Download ZIP → 압축 해제 → kiro-gateway 폴더 열기

# 의존성 설치
pip install -r requirements.txt

# 설정 (설정 섹션 참조)
cp .env.example .env    # Windows cmd: copy .env.example .env
# .env를 복사하고 자격 증명으로 편집

# 서버 시작
python main.py

# 또는 사용자 정의 포트로 (8000이 사용 중인 경우)
python main.py --port 9000
```

서버는 `http://localhost:8000`에서 사용 가능합니다

> ⚠️ **보안:** 게이트웨이는 기본적으로 모든 인터페이스(`0.0.0.0`)에서 수신하며, 내장된 `PROXY_API_KEY`는 공개되어 있습니다. 길고 무작위인 자신만의 키를 설정하고, 이 컴퓨터에서만 사용할 경우 `python main.py --host 127.0.0.1`로 시작하세요.

---

## ⚙️ 설정

설정은 `.env`에 둡니다. [`.env.example`](../../.env.example)에 모든 옵션과 기본값이 나와 있습니다. `PROXY_API_KEY` 외에 자격 증명 소스가 하나 필요합니다:

- **옵션 1: JSON 자격 증명 파일 (Kiro IDE / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/kiro-auth-token.json"`
- **옵션 2: 환경 변수 (.env 파일)** — `REFRESH_TOKEN="..."`
- **옵션 3: AWS SSO 자격 증명 (kiro-cli / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/<file>.json"`
- **옵션 4: kiro-cli SQLite 데이터베이스** — `KIRO_CLI_DB_FILE="~/.local/share/kiro-cli/data.sqlite3"`

파일 형식, 리전, 여러 계정 사용 및 기타 모든 설정은 [Configuration](../en/configuration.md)과 [Account System](../en/accounts.md)(영어)에서 설명합니다.

---

## 📡 API 레퍼런스

### 엔드포인트

| 엔드포인트 | 메서드 | 설명 |
|-----------|--------|------|
| `/` | GET, HEAD | 헬스 체크 |
| `/health` | GET, HEAD | 상세 헬스 체크 |
| `/v1/models` | GET | 사용 가능한 모델 목록 |
| `/v1/chat/completions` | POST | OpenAI Chat Completions API |
| `/v1/responses` | POST | OpenAI Responses API |
| `/v1/messages` | POST | Anthropic Messages API |
| `/v1/messages/count_tokens` | POST | Anthropic 토큰 계산 |
| `/metrics` | GET | Prometheus 메트릭(팀 플랫폼 사용 시 관리자 시크릿 필요) |

---

## 📚 문서

자세한 가이드(영어):

- [Configuration](../en/configuration.md)
- [Account System](../en/accounts.md)
- [Team Platform](../en/team-platform.md)
- [Docker Deployment](../en/docker.md)
- [Usage Examples](../en/usage-examples.md)
- [Troubleshooting](../en/troubleshooting.md)
- [Architecture](../en/ARCHITECTURE.md)

---

## 📜 라이선스

이 프로젝트는 **GNU Affero General Public License v3.0 (AGPL-3.0)**으로 라이선스됩니다.

이것은 다음을 의미합니다:
- ✅ 이 소프트웨어를 사용, 수정, 배포할 수 있습니다
- ✅ 상업적 목적으로 사용할 수 있습니다
- ⚠️ 소프트웨어를 배포할 때 **소스 코드를 공개해야 합니다**
- ⚠️ **네트워크 사용은 배포입니다** — 수정된 버전을 서버에서 실행하고 다른 사람이 상호 작용할 수 있게 하면 소스 코드를 그들에게 제공해야 합니다
- ⚠️ 수정 사항은 동일한 라이선스로 릴리스해야 합니다

전체 라이선스 텍스트는 [LICENSE](../../LICENSE) 파일을 참조하세요.

### 왜 AGPL-3.0인가?

AGPL-3.0은 이 소프트웨어에 대한 개선이 전체 커뮤니티에 이익이 되도록 보장합니다. 이 게이트웨이를 수정하고 서비스로 배포하는 경우 사용자와 개선 사항을 공유해야 합니다.

### 기여자 라이선스 계약 (CLA)

이 프로젝트에 기여를 제출함으로써 [기여자 라이선스 계약 (CLA)](../../CLA.md)의 조건에 동의하게 됩니다. 이것은 다음을 보장합니다:
- 기여를 제출할 권리가 있음
- 메인테이너에게 기여를 사용하고 재라이선스할 권리를 부여함
- 프로젝트가 법적으로 보호됨

---

## ⚠️ 면책 조항

이 프로젝트는 Amazon Web Services (AWS), Anthropic 또는 Kiro IDE와 제휴, 승인 또는 후원되지 않습니다. 자신의 책임 하에 사용하고 기본 API의 서비스 약관을 준수하세요.

---

<div align="center">

**[⬆ 맨 위로](#-kiro-gateway)**

</div>
