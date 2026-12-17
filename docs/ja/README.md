<div align="center">

# 👻 Kiro Gateway

**Kiro API (Amazon Q Developer / AWS CodeWhisperer) 用プロキシゲートウェイ**

[🇬🇧 English](../../README.md) • [🇷🇺 Русский](../ru/README.md) • [🇨🇳 中文](../zh/README.md) • [🇪🇸 Español](../es/README.md) • [🇮🇩 Indonesia](../id/README.md) • [🇧🇷 Português](../pt/README.md) • 🇯🇵 日本語 • [🇰🇷 한국어](../ko/README.md)

[@Jwadow](https://github.com/jwadow) が ❤️ を込めて作成

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)

*Kiro の Claude モデルを Claude Code、OpenCode、OpenClaw、Claw Code、Codex app、Cursor、Cline、Roo Code、Kilo Code、Obsidian、OpenAI SDK、LangChain、Continue などの OpenAI または Anthropic 互換ツールで使用*

[モデル](#-モデル) • [機能](#-機能) • [クイックスタート](#-クイックスタート) • [設定](#%EF%B8%8F-設定) • [ドキュメント](#-ドキュメント)

</div>

---

## 🤖 モデル

ゲートウェイは、ご利用の Kiro サブスクリプションで IDE や CLI から使えるモデルをそのまま提供します。一覧は `GET /v1/models` で取得できます。利用できるモデルはプランによって異なり、時期によっても変わります。モデル名は `claude-sonnet-4-5`、`claude-sonnet-4.5`、`claude-sonnet-4-5-20250929` のどの形式でも構いません。モデルの例は[英語版 README](../../README.md#-models) を参照してください。

---

## ✨ 機能

| 機能 | 説明 |
|------|------|
| 🔌 **OpenAI 互換 API** | OpenAI 互換のあらゆるツールで動作 |
| 🔌 **Anthropic 互換 API** | ネイティブ `/v1/messages` エンドポイント |
| 🔀 **マルチアカウントサポート** | 複数アカウント間のインテリジェントなフェイルオーバー |
| 🌐 **VPN/プロキシサポート** | 制限されたネットワーク向けの HTTP/SOCKS5 プロキシ |
| 🧠 **拡張思考** | 推論機能は本プロジェクト独自の機能 |
| 👁️ **ビジョンサポート** | モデルに画像を送信 |
| 🔍 **ウェブ検索** | インターネットから最新情報を検索 |
| 🛠️ **ツール呼び出し** | 関数呼び出しをサポート |
| 💬 **完全なメッセージ履歴** | 完全な会話コンテキストを渡す |
| 📡 **ストリーミング** | 完全な SSE ストリーミングサポート |
| 🔄 **リトライロジック** | エラー時の自動リトライ（403、429、5xx） |
| 📋 **拡張モデルリスト** | バージョン付きモデルを含む |
| 🔐 **スマートトークン管理** | 有効期限前に自動更新 |

---

## 🚀 クイックスタート

**デプロイ方法を選択してください:**
- 🐍 **ネイティブ Python** - 完全な制御、簡単なデバッグ
- 🐳 **Docker** - 隔離された環境、簡単なデプロイ → [Docker へジャンプ](../en/docker.md)

### 前提条件

- Python 3.10+ (Linux, macOS, Windows)
- 以下のいずれか：
  - ログイン済みアカウントの [Kiro IDE](https://kiro.dev/)、または
  - AWS SSO (AWS IAM Identity Center, OIDC) を使用した [Kiro CLI](https://kiro.dev/cli/) - 無料の Builder ID または企業アカウント

### インストール

```bash
# リポジトリをクローン（Git が必要）
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway

# または ZIP をダウンロード：Code → Download ZIP → 解凍 → kiro-gateway フォルダを開く

# 依存関係をインストール
pip install -r requirements.txt

# 設定（設定セクションを参照）
cp .env.example .env    # Windows cmd: copy .env.example .env
# .env をコピーして認証情報を編集

# サーバーを起動
python main.py

# またはカスタムポートで（8000 が使用中の場合）
python main.py --port 9000
```

サーバーは `http://localhost:8000` で利用可能になります

> ⚠️ **セキュリティ:** ゲートウェイは既定ですべてのインターフェース（`0.0.0.0`）で待ち受け、組み込みの `PROXY_API_KEY` は公開されています。長くランダムな独自のキーを設定し、このマシンからだけ使う場合は `python main.py --host 127.0.0.1` で起動してください。

---

## ⚙️ 設定

設定は `.env` に書きます。[`.env.example`](../../.env.example) にすべての項目と既定値が載っています。`PROXY_API_KEY` のほかに、認証情報のソースが 1 つ必要です:

- **オプション 1：JSON 認証情報ファイル (Kiro IDE / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/kiro-auth-token.json"`
- **オプション 2：環境変数（.env ファイル）** — `REFRESH_TOKEN="..."`
- **オプション 3：AWS SSO 認証情報 (kiro-cli / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/<file>.json"`
- **オプション 4：kiro-cli SQLite データベース** — `KIRO_CLI_DB_FILE="~/.local/share/kiro-cli/data.sqlite3"`

ファイル形式、リージョン、複数アカウントの利用、その他すべての設定は [Configuration](../en/configuration.md) と [Account System](../en/accounts.md)（英語）で説明しています。

---

## 📡 API リファレンス

### エンドポイント

| エンドポイント | メソッド | 説明 |
|---------------|---------|------|
| `/` | GET, HEAD | ヘルスチェック |
| `/health` | GET, HEAD | 詳細ヘルスチェック |
| `/v1/models` | GET | 利用可能なモデル一覧 |
| `/v1/chat/completions` | POST | OpenAI Chat Completions API |
| `/v1/responses` | POST | OpenAI Responses API |
| `/v1/messages` | POST | Anthropic Messages API |
| `/v1/messages/count_tokens` | POST | Anthropic トークンカウント |
| `/metrics` | GET | Prometheus メトリクス（チームプラットフォーム有効時は管理者シークレットが必要） |

---

## 📚 ドキュメント

詳しいガイド（英語）:

- [Configuration](../en/configuration.md)
- [Account System](../en/accounts.md)
- [Team Platform](../en/team-platform.md)
- [Docker Deployment](../en/docker.md)
- [Usage Examples](../en/usage-examples.md)
- [Troubleshooting](../en/troubleshooting.md)
- [Architecture](../en/ARCHITECTURE.md)

---

## 📜 ライセンス

このプロジェクトは **GNU Affero General Public License v3.0 (AGPL-3.0)** でライセンスされています。

これは以下を意味します：
- ✅ このソフトウェアを使用、変更、配布できます
- ✅ 商用目的で使用できます
- ⚠️ ソフトウェアを配布する際は**ソースコードを公開する必要があります**
- ⚠️ **ネットワーク使用は配布です** — 変更したバージョンをサーバーで実行し、他者がそれと対話できるようにする場合、ソースコードを彼らに提供する必要があります
- ⚠️ 変更は同じライセンスでリリースする必要があります

完全なライセンステキストは [LICENSE](../../LICENSE) ファイルを参照してください。

### なぜ AGPL-3.0？

AGPL-3.0 は、このソフトウェアへの改善がコミュニティ全体に利益をもたらすことを保証します。このゲートウェイを変更してサービスとしてデプロイする場合、改善をユーザーと共有する必要があります。

### コントリビューターライセンス契約 (CLA)

このプロジェクトへの貢献を提出することで、[コントリビューターライセンス契約 (CLA)](../../CLA.md) の条件に同意したことになります。これにより以下が保証されます：
- 貢献を提出する権利があること
- メンテナーに貢献を使用および再ライセンスする権利を付与すること
- プロジェクトが法的に保護されること

---

## ⚠️ 免責事項

このプロジェクトは Amazon Web Services (AWS)、Anthropic、または Kiro IDE と提携、承認、またはスポンサーされていません。自己責任で使用し、基盤となる API の利用規約に従ってください。

---

<div align="center">

**[⬆ トップに戻る](#-kiro-gateway)**

</div>
