# Telegram Drive Server

A self-hosted, always-on rewrite of [Telegram Drive](https://github.com/caamer20/Telegram-Drive) in Python.
It turns your Telegram account into cloud storage with no size limit. You use it from a browser, mount it over WebDAV,
or automate it through a REST API. Everything runs in one Docker container.

- **Storage model kept from the original.** Saved Messages and channels named `… [TD]` are folders, and every
  document or photo message is a file. Folders you create here appear in the desktop app, and the reverse.
- **Encryption works with the desktop app byte for byte.** The format is TDENC2 (XChaCha20-Poly1305 with
  Argon2id/HKDF key slots), with TDVLT2 vaults and TDREC2 recovery bundles. The test suite checks the
  implementation against the original project's cross-platform test vectors.
- **There are no ads, no telemetry, no update checks and no supporter prompts.**

## Quick start

```bash
mkdir tgdrive && cd tgdrive
curl -O https://raw.githubusercontent.com/<you>/telegram-drive-server/main/docker-compose.yml   # or copy it from this repo
docker compose up -d --build
```

Then open `http://<host>:8080`:

1. Create the administrator password. You can instead set `TGDRIVE_ADMIN_PASSWORD`.
2. Paste an **API ID / API hash** from <https://my.telegram.org> → *API development tools*. You can instead set
   `TGDRIVE_API_ID` and `TGDRIVE_API_HASH`.
3. Sign in to Telegram with your phone number and the login code (and the 2FA password if you have one), or scan a QR
   code from the Telegram app on your phone.

The server keeps the session in `/data` and reconnects on its own after restarts and network drops.

## Volumes

| Path    | Contents |
|---------|----------|
| `/data` | SQLite index (`tgdrive.db`), Telegram session (`telegram.session`), vault (`vault.tdvault`), thumbnail cache, upload staging. **Back this up. The session file gives full access to your Telegram account.** |
| `/sync` | The only part of the host filesystem the server touches. Used by Folder Sync, *Upload → From server disk*, and *Save to server*. |

The container runs as UID/GID 1000. Make both directories writable by that user.

## Configuration

Every setting is an environment variable with the `TGDRIVE_` prefix. Most of them can also be changed in the web UI.

| Variable | Default | Purpose |
|----------|---------|---------|
| `TGDRIVE_API_ID`, `TGDRIVE_API_HASH` | — | Telegram API credentials. If unset, the UI asks for them. |
| `TGDRIVE_ADMIN_PASSWORD` | — | Fixes the admin password. If unset, it is created on first run and stored as an Argon2 hash. |
| `TGDRIVE_PUBLIC_URL` | request host | Base URL used in share links, WebDAV and API hints. |
| `TGDRIVE_SECURE_COOKIES` | `false` | Set to `true` when the server is served over HTTPS. |
| `TGDRIVE_TRUST_PROXY_HEADERS` | `false` | Honour `X-Forwarded-For`/`-Proto` from your reverse proxy. Needed for correct rate limiting. |
| `TGDRIVE_SESSION_TTL_HOURS` | `168` | Lifetime of a browser sign-in. |
| `TGDRIVE_MAX_CONCURRENT_UPLOADS` / `_DOWNLOADS` | `3` | Initial transfer concurrency. Can be changed in Settings → Transfers. |
| `TGDRIVE_UPLOAD_PART_KB` | `512` | MTProto upload part size. |
| `TGDRIVE_THUMBNAIL_CACHE_MB` | `256` | Size limit of the on-disk thumbnail cache. |
| `TGDRIVE_STAGING_MIN_FREE_MB` | `256` | Refuse new uploads when free space on `/data` would drop below this. |
| `TGDRIVE_LOG_LEVEL` | `INFO` | Log level. |
| `TGDRIVE_DATA_DIR`, `TGDRIVE_SYNC_ROOT`, `TGDRIVE_HOST`, `TGDRIVE_PORT` | `/data`, `/sync`, `0.0.0.0`, `8080` | Paths and listen address. |

### Reverse proxy (recommended)

Caddy example:

```
drive.example.com {
    reverse_proxy tgdrive:8080
    request_body {
        max_size 10GB
    }
}
```

Then set `TGDRIVE_PUBLIC_URL=https://drive.example.com`, `TGDRIVE_SECURE_COOKIES=true` and
`TGDRIVE_TRUST_PROXY_HEADERS=true`. The proxy must also forward WebSocket upgrades on `/ws`; Caddy and Traefik do this
by default. With nginx, add the usual `Upgrade`/`Connection` headers, set `proxy_request_buffering off;` and
`client_max_body_size 0;` so chunked uploads and WebDAV PUTs stream through.

## Features

### Web UI
- Drive view with grid and list layouts, multi-select (click, shift-click, Ctrl/⌘-A), right-click menus, drag files onto
  a sidebar folder to move them, and filters by type.
- Full-text search across every folder (SQLite FTS5).
- **Uploads are resumable.** The browser sends 8 MB chunks, so a dropped connection resumes where it stopped. Drag
  and drop works for files and whole folders. You can also *upload from a URL* (the server fetches the file, with SSRF
  protection) and *upload from server disk*.
- Preview for images (including HEIC/TIFF, converted on the server), video and audio with seeking and *continue
  watching*, PDF, text and code, and archives (list contents and extract single entries from zip/7z/rar/tar).
- Folders: create, rename, delete, hide, group into collapsible groups, invite links, public or private, adopt existing
  channels.
- Recent files, favorites, a Videos shelf, trash with a configurable grace period, duplicate and empty-folder finder,
  storage and bandwidth charts, and an activity log.
- Transfer center with pause, resume, retry and cancel, plus pause-all. Telegram FLOOD_WAIT puts a job into a cooldown
  instead of failing it. Jobs wait for the network or the vault and resume on their own.
- Light, dark and system themes. Responsive down to phone width.

### Encryption (vault)
- Create a vault, then upload with **Vault**, **File passphrase** or **Vault + passphrase** protection. Encryption
  happens on the server before any byte reaches Telegram. File names are encrypted too: Telegram only sees
  `tdrive_<random>.tdenc`.
- Encrypted files decrypt on the fly for preview, range requests (video seeking) and ZIP downloads while the vault is
  unlocked. The vault auto-locks after a configurable idle time.
- Recovery bundles (`.tdrec`) can be exported and imported, and are interchangeable with the desktop app.

### Folder Sync
Three-tree reconciliation (local, remote, last-synced) ported from the original engine:
- Upload-only (default), download-only or two-way.
- Conflicts are **never** resolved automatically. You choose *keep server*, *keep Telegram* or *keep both*.
- Deletions only propagate when you opt in, and a mass-deletion guard aborts any run that would delete more than half
  of the synced files.
- Downloads are written to a temp file and renamed atomically, with precondition checks so a file that changed during
  the run is never overwritten.
- Optional vault encryption per pair. Ignore patterns. A dry-run preview before you activate a pair.

### Sharing
Public links for single files, with optional password (Argon2), expiry and download limit. The share page previews
images, video and audio and streams with range support. Links can be revoked at any time.

### WebDAV
Off by default. Turn it on in **Settings → Integrations** to mount the drive at `https://host/dav/` in Finder, Explorer,
rclone, Infuse and other clients. It uses HTTP Basic auth with a generated password, and an optional write mode for
upload, rename, move and delete.

### REST API
`/api/v1`, authenticated with an `X-API-Key` header. Keys can be **full** or **read-only**. Endpoints cover health,
listing and search, file metadata, ranged download, thumbnails, media info, upload, delete, copy, rename and move, bulk
operations, folders, and storage statistics. Interactive OpenAPI docs are at `/api/v1/docs`.

```bash
curl -H "X-API-Key: tgd_…" https://drive.example.com/api/v1/files?search=invoice
curl -H "X-API-Key: tgd_…" -F file=@report.pdf -F folder_id=0 https://drive.example.com/api/v1/files/upload
```

### Network
Telegram traffic can go through SOCKS5, SOCKS4, HTTP or **MTProxy**. You can set upload and download speed limits and
a weekly transfer quota.

## What changed compared with the desktop app

| | |
|---|---|
| **Kept** (ported from Rust) | Folder model and `[TD]` channel discovery, file operations (rename by caption, move, copy, delete), TDENC2/TDVLT2/TDREC2 crypto, transfer queue states, backoff and FLOOD_WAIT cooldowns, strict upload order, three-tree sync planner with all of its safety rules, playback resume, thumbnails, bandwidth limits and quota, proxy support, archive browsing, local REST API surface. |
| **Improved** | Live MTProto update handlers instead of polling. Parallel part uploads (SaveBigFilePart). Resumable browser uploads. Persistent transfer queue that survives restarts. SQLite FTS search across all folders. Server-side HEIC conversion. |
| **Added** | Multi-device browser UI with admin login, trash, public share links, WebDAV, multiple scoped API keys, upload from URL and from server disk, save to server, duplicate finder, activity log, MTProxy, Docker image with health check. |
| **Removed** | Android, Android TV and the desktop shell (tray, autostart, window state, native dialogs). Auto-updater. Ads, supporter and donation prompts. Crash reporting and telemetry. On-device HLS transcoding (browsers stream MP4/WebM directly with range requests). UI localization (English only for now). Cross-device settings sync and offline packs. |

## Security notes

- The web UI uses an Argon2id-hashed admin password and a signed, HttpOnly, SameSite=Lax session cookie. Every
  state-changing request also needs a custom `X-TGD` header (CSRF defence). Failed sign-ins are rate limited per IP.
  Changing the password signs out every other session.
- The server keeps the vault master key in memory only while the vault is unlocked. File passphrases are never written
  to disk.
- Responses carry a strict Content-Security-Policy. User-uploaded HTML, SVG and JS are served as `text/plain` so they
  cannot run as scripts in the UI's origin. The Vue runtime template compiler needs `'unsafe-eval'` in `script-src`;
  no other script sources are allowed.
- Upload-from-URL refuses private and loopback addresses unless you allow them, and re-checks every redirect.
- Anyone who has the `/data` volume has your Telegram session. Keep it private and back it up encrypted.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
TGDRIVE_DATA_DIR=./data TGDRIVE_SYNC_ROOT=./sync python -m tgdrive
```

The frontend is plain ES modules with a vendored Vue 3 build (`tgdrive/static`). There is no Node toolchain and no
build step.

Project layout:

```
tgdrive/
  app.py            FastAPI app, middleware, mounts (UI, /api/v1, /dav, /s, /ws)
  core.py           service wiring, preferences, housekeeping
  telegram/         Telethon client, auth flows, folders, uploads/downloads
  crypto/           TDENC2 envelopes, vault and recovery containers
  inventory.py      live index of folders/files from MTProto updates
  files.py          file operations, encrypted reads, thumbnails, ZIP streaming
  transfers.py      persistent transfer queue and scheduler
  sync/             planner (pure) and engine (I/O)
  webdav.py         WsgiDAV provider
  sharing.py        public links
  api/              UI API, REST v1, public share pages
  static/           browser UI
```
