<div align="center">

# 👻 Kiro Gateway

**Gateway proxy untuk Kiro API (Amazon Q Developer / AWS CodeWhisperer)**

[🇬🇧 English](../../README.md) • [🇷🇺 Русский](../ru/README.md) • [🇨🇳 中文](../zh/README.md) • [🇪🇸 Español](../es/README.md) • 🇮🇩 Indonesia • [🇧🇷 Português](../pt/README.md) • [🇯🇵 日本語](../ja/README.md) • [🇰🇷 한국어](../ko/README.md)

Dibuat dengan ❤️ oleh [@Jwadow](https://github.com/jwadow)

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-green.svg)](https://fastapi.tiangolo.com/)

*Gunakan model Claude dari Kiro dengan Claude Code, OpenCode, OpenClaw, Claw Code, Codex app, Cursor, Cline, Roo Code, Kilo Code, Obsidian, OpenAI SDK, LangChain, Continue dan alat lain yang kompatibel dengan OpenAI atau Anthropic*

[Model](#-model) • [Fitur](#-fitur) • [Mulai Cepat](#-mulai-cepat) • [Konfigurasi](#%EF%B8%8F-konfigurasi) • [Dokumentasi](#-dokumentasi)

</div>

---

## 🤖 Model

Gateway menyediakan model apa pun yang tersedia di langganan Kiro Anda di IDE atau CLI; `GET /v1/models` menampilkan daftarnya. Ketersediaan bergantung pada paket Anda dan berubah seiring waktu. Format nama apa pun bisa dipakai: `claude-sonnet-4-5`, `claude-sonnet-4.5`, atau `claude-sonnet-4-5-20250929`. Contoh model ada di [README bahasa Inggris](../../README.md#-models).

---

## ✨ Fitur

| Fitur | Deskripsi |
|-------|-----------|
| 🔌 **API kompatibel OpenAI** | Bekerja dengan alat apa pun yang kompatibel dengan OpenAI |
| 🔌 **API kompatibel Anthropic** | Endpoint native `/v1/messages` |
| 🔀 **Dukungan Multi-Akun** | Perpindahan cerdas antar beberapa akun |
| 🌐 **Dukungan VPN/Proxy** | Proxy HTTP/SOCKS5 untuk jaringan terbatas |
| 🧠 **Pemikiran Diperluas** | Penalaran adalah eksklusif proyek kami |
| 👁️ **Dukungan Visi** | Kirim gambar ke model |
| 🔍 **Pencarian Web** | Cari informasi terkini di internet |
| 🛠️ **Pemanggilan Alat** | Mendukung pemanggilan fungsi |
| 💬 **Riwayat pesan lengkap** | Meneruskan konteks percakapan lengkap |
| 📡 **Streaming** | Dukungan streaming SSE penuh |
| 🔄 **Logika Retry** | Retry otomatis saat error (403, 429, 5xx) |
| 📋 **Daftar model diperluas** | Termasuk model berversi |
| 🔐 **Manajemen token cerdas** | Refresh otomatis sebelum kedaluwarsa |

---

## 🚀 Mulai Cepat

**Pilih metode deployment Anda:**
- 🐍 **Python Nativo** - Kontrol penuh, debugging mudah
- 🐳 **Docker** - Lingkungan terisolasi, deployment mudah → [lompat ke Docker](../en/docker.md)

### Prasyarat

- Python 3.10+ (Linux, macOS, Windows)
- Salah satu dari berikut:
  - [Kiro IDE](https://kiro.dev/) dengan akun yang sudah login, ATAU
  - [Kiro CLI](https://kiro.dev/cli/) dengan AWS SSO (AWS IAM Identity Center, OIDC) - Builder ID gratis atau akun perusahaan

### Instalasi

```bash
# Clone repositori (memerlukan Git)
git clone https://github.com/Jwadow/kiro-gateway.git
cd kiro-gateway

# Atau unduh ZIP: Code → Download ZIP → ekstrak → buka folder kiro-gateway

# Instal dependensi
pip install -r requirements.txt

# Konfigurasi (lihat bagian Konfigurasi)
cp .env.example .env    # Windows cmd: copy .env.example .env
# Salin dan edit .env dengan kredensial Anda

# Jalankan server
python main.py

# Atau dengan port kustom (jika 8000 sedang digunakan)
python main.py --port 9000
```

Server akan tersedia di `http://localhost:8000`

> ⚠️ **Keamanan:** secara default gateway mendengarkan di semua antarmuka (`0.0.0.0`), dan `PROXY_API_KEY` bawaan bersifat publik. Tetapkan kunci acak yang panjang milik Anda sendiri, dan jalankan `python main.py --host 127.0.0.1` jika hanya mesin ini yang perlu mengaksesnya.

---

## ⚙️ Konfigurasi

Pengaturan disimpan di `.env`; [`.env.example`](../../.env.example) mencantumkan setiap opsi beserta nilai default-nya. Selain `PROXY_API_KEY`, Anda memerlukan satu sumber kredensial:

- **Opsi 1: File JSON Kredensial (Kiro IDE / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/kiro-auth-token.json"`
- **Opsi 2: Variabel Lingkungan (file .env)** — `REFRESH_TOKEN="..."`
- **Opsi 3: Kredensial AWS SSO (kiro-cli / Enterprise)** — `KIRO_CREDS_FILE="~/.aws/sso/cache/<file>.json"`
- **Opsi 4: Database SQLite kiro-cli** — `KIRO_CLI_DB_FILE="~/.local/share/kiro-cli/data.sqlite3"`

Format file, region, penggunaan beberapa akun, dan semua pengaturan lainnya dijelaskan di [Configuration](../en/configuration.md) dan [Account System](../en/accounts.md) (dalam bahasa Inggris).

---

## 📡 Referensi API

### Endpoint

| Endpoint | Metode | Deskripsi |
|----------|--------|-----------|
| `/` | GET, HEAD | Health check |
| `/health` | GET, HEAD | Health check detail |
| `/v1/models` | GET | Daftar model yang tersedia |
| `/v1/chat/completions` | POST | OpenAI Chat Completions API |
| `/v1/responses` | POST | OpenAI Responses API |
| `/v1/messages` | POST | Anthropic Messages API |
| `/v1/messages/count_tokens` | POST | Penghitungan token Anthropic |
| `/metrics` | GET | Metrik Prometheus (dengan platform tim aktif, memerlukan rahasia admin) |

---

## 📚 Dokumentasi

Panduan lengkap (dalam bahasa Inggris):

- [Configuration](../en/configuration.md)
- [Account System](../en/accounts.md)
- [Team Platform](../en/team-platform.md)
- [Docker Deployment](../en/docker.md)
- [Usage Examples](../en/usage-examples.md)
- [Troubleshooting](../en/troubleshooting.md)
- [Architecture](../en/ARCHITECTURE.md)

---

## 📜 Lisensi

Proyek ini dilisensikan di bawah **GNU Affero General Public License v3.0 (AGPL-3.0)**.

Ini berarti:
- ✅ Anda dapat menggunakan, memodifikasi, dan mendistribusikan software ini
- ✅ Anda dapat menggunakannya untuk tujuan komersial
- ⚠️ **Anda harus mengungkapkan kode sumber** ketika Anda mendistribusikan software
- ⚠️ **Penggunaan jaringan adalah distribusi** — jika Anda menjalankan versi yang dimodifikasi di server dan membiarkan orang lain berinteraksi dengannya, Anda harus membuat kode sumber tersedia untuk mereka
- ⚠️ Modifikasi harus dirilis di bawah lisensi yang sama

Lihat file [LICENSE](../../LICENSE) untuk teks lisensi lengkap.

### Mengapa AGPL-3.0?

AGPL-3.0 memastikan bahwa perbaikan pada software ini menguntungkan seluruh komunitas. Jika Anda memodifikasi gateway ini dan menerapkannya sebagai layanan, Anda harus membagikan perbaikan Anda dengan pengguna Anda.

### Perjanjian Lisensi Kontributor (CLA)

Dengan mengirimkan kontribusi ke proyek ini, Anda menyetujui ketentuan [Perjanjian Lisensi Kontributor (CLA)](../../CLA.md) kami. Ini memastikan bahwa:
- Anda memiliki hak untuk mengirimkan kontribusi
- Anda memberikan hak kepada pengelola untuk menggunakan dan melisensi ulang kontribusi Anda
- Proyek tetap dilindungi secara hukum

---

## ⚠️ Penafian

Proyek ini tidak berafiliasi dengan, didukung oleh, atau disponsori oleh Amazon Web Services (AWS), Anthropic, atau Kiro IDE. Gunakan dengan risiko Anda sendiri dan sesuai dengan ketentuan layanan API yang mendasarinya.

---

<div align="center">

**[⬆ Kembali ke Atas](#-kiro-gateway)**

</div>
