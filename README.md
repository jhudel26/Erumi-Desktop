<div align="center">

<img width="192" height="192" alt="Erumi Desktop Icon" src="favicon/android-chrome-192x192.png" />


# ERUMI DESKTOP

**Standalone Native Windows Desktop App for Anime Streaming and Manga/Manhua Reading**

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![pywebview](https://img.shields.io/badge/pywebview-5.0%2B%20(WebView2)-0078D4?logo=microsoftedge&logoColor=white)](https://pywebview.flowrl.com/)
[![PyInstaller](https://img.shields.io/badge/PyInstaller-6.0%2B-3B82F6)](https://pyinstaller.org/)
[![Inno Setup](https://img.shields.io/badge/Inno%20Setup-6-0F766E)](https://jrsoftware.org/isinfo.php)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20(x64)-0078D4?logo=windows&logoColor=white)](https://www.microsoft.com/windows)
[![Version](https://img.shields.io/badge/Version-2.9.0-14B8A6)](https://github.com/jhudel26/Erumi-Desktop/releases)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

*Frameless WebView2 Shell · Multi-Source Engine · HLS Proxy · LAN Streaming & Device Sync*

</div>

---

## Disclaimer

> **Educational Purpose Only**
>
> This project does not host, store, or distribute any copyrighted media. All content is resolved in real time from publicly accessible third-party sources. This codebase is intended strictly for educational and research purposes, demonstrating native desktop shell packaging, local HTTP/HLS proxying, and multi-source aggregation.
>
> Users are solely responsible for ensuring their usage complies with applicable local laws and the terms of service of third-party websites.

---

## Key Features

| Feature | Description |
|---------|-------------|
| **Dual Experience** | Switch seamlessly between **Anime Streaming** and **Manga/Manhua Reading** from the collapsible left navigation rail. |
| **Native Desktop Shell** | Frameless **pywebview (WebView2)** window (`1360×850`, min `960×620`) with a custom slim titlebar, JS-to-Python window controls (minimize, maximize/restore, close), and persistent sidebar state. |
| **Cinema HLS Video Player** | Powered by **HLS.js** with Sub/Dub switching, **WebVTT** subtitle overlay, skip-intro button, playback progress resume, auto-next episode, range-based episode navigation, and full keyboard controls. |
| **External MPV Playback** | Optional one-click playback handoff to a locally installed **MPV** player via `/api/play-mpv`. |
| **Unified Manga Engine** | Aggregates **6 manga/manhua sources** in parallel with caching, genre/status browsing, search, details, chapter lists, and server-side image proxying with per-source `Referer` handling. |
| **Flexible Manga Reader** | Supports **Vertical Strip** and **Single Page** reading modes, scroll-position restoration, reading progress bar, read-chapter tracking, and cross-mode history sync. |
| **Anti-Hotlinking & Stream Proxy** | Built-in `/api/proxy` rewrites HLS `.m3u8` playlists, injects source-specific `Referer` headers, and strips prepended 1×1 PNG disguise headers (`\x89PNG...IEND`) from stream segments on the fly. |
| **LAN Streaming & QR Sync** | Serves the web UI over your local network with QR-code pairing and HMAC/pairing-code verified `/api/sync` to synchronize watchlist, library, and watch/read history with **Erumi Android**. |
| **Metadata & Recommendations** | Enriches show artwork and details across **AllAnime**, **TMDB**, **AniList**, and **Jikan (MAL)**, plus personalized recommendations and a 3D hero spotlight carousel. |
| **Security & Hardening** | DNS-resolved SSRF validation with a trusted CDN allowlist, blocked private/loopback outbound targets, safe redirect handling, loopback-only admin actions, request body limits, and standard security headers (`nosniff`, `SAMEORIGIN`, `no-referrer`). |
| **Local Persistence & PWA** | Stores configuration, WebView2 profile, and user data locally (app directory when writable, or `%APPDATA%\Erumi` when installed), paired with a service worker (`sw.js`) and offline fallback page. |

---

## Screenshots

<div align="center">

| Anime Home | Explore / Search | Video Player |
|:---:|:---:|:---:|
| ![Anime Home](Screenshots/home.png) | ![Explore / Search](Screenshots/search.png) | ![Video Player](Screenshots/watch.png) |

| My Library | Manga & Manhua | Manga Details |
|:---:|:---:|:---:|
| ![My Library](Screenshots/library.png) | ![Manga & Manhua](Screenshots/manga.png) | ![Manga Details](Screenshots/manga_details.png) |

| Manga Reader | Settings | Mobile / LAN Sync |
|:---:|:---:|:---:|
| ![Manga Reader](Screenshots/manga_reader.png) | ![Settings](Screenshots/settings.png) | ![Mobile / LAN Sync](Screenshots/lan_sync.png) |

| About |
|:---:|
| ![About](Screenshots/about.png) |

</div>

---

## Architecture

Erumi Desktop embeds a threaded local/LAN Python HTTP server inside a native frameless WebView2 desktop shell, serving a responsive single-page frontend alongside the anime resolver, HLS proxy, and multi-source manga scraper:

```text
+-----------------------------------------------------------------------+
|                   NATIVE DESKTOP SHELL (desktop_app.py)               |
|  - pywebview / Microsoft Edge WebView2 (frameless window)             |
|  - DesktopWindowApi JS-to-Python bridge (minimize / maximize / close) |
|  - Automatic free-port selection & persistent WebView2 storage        |
+-----------------------------------^-----------------------------------+
                                    |
+-----------------------------------v-----------------------------------+
|                   FRONTEND SPA (web/)                                 |
|  - erumi_desktop_shell.{js,css}  (Sidebar rail & custom titlebar)     |
|  - app.js / style.css            (Anime UI, HLS.js player, LAN sync)  |
|  - manga.js / manga.css          (Manga browser, details & reader)    |
|  - sw.js / offline.html          (PWA caching & offline fallback)     |
+-----------------------------------^-----------------------------------+
                                    | HTTP / JSON / Proxied HLS & Images
+-----------------------------------v-----------------------------------+
|                   BACKEND SERVER (web_server.py)                      |
|  - ThreadedTCPServer + ErumiHTTPRequestHandler (Local & LAN)          |
|  - SSRF-guarded outbound fetcher & HLS .m3u8 rewriter                 |
|  - PNG disguise-header stripper & Referer injection                   |
|  - Stream waterfall: HiAnime -> AniDB -> AniNeko (40s deadline)       |
|  - Artwork & catalog: AllAnime, AniList, TMDB, Jikan (MAL)            |
|  - TTL cache, config manager, user-data & QR pairing-code sync        |
+-----------------------------------^-----------------------------------+
                                    |
+-----------------------------------v-----------------------------------+
|                   MANGA ENGINE (manga_scraper.py)                     |
|  - BaseMangaSource + 6 source adapters with TTL response caching      |
|  - Parallel multi-source aggregation & normalized URL routing         |
|  - Elf Toon · Asura Scans · ManhuaPlus · Flame Comics · Manganato     |
|    · ManhuaScan                                                       |
+-----------------------------------------------------------------------+
```

### Project Structure

```text
ErumiDesktop/
├── desktop_app.py                # Native frameless WebView2 shell & window bridge
├── web_server.py                 # Local/LAN HTTP API, anime resolvers, HLS proxy & sync
├── manga_scraper.py              # Unified 6-source manga/manhua scraping engine
├── erumi_config.json             # Default server, playback, cache & image settings
├── requirements.txt              # Python runtime & packaging dependencies
├── start_desktop.bat             # Launch app directly from source
├── build_desktop.spec            # PyInstaller single-file build specification
├── build_desktop.bat             # Build ErumiDesktop.exe and sync assets to dist/
├── erumi_desktop_installer.iss   # Inno Setup 6 Windows installer script
├── build_desktop_installer.bat   # End-to-end EXE + Setup installer build script
├── favicon/                      # Window, tray, PWA & installer icons
└── web/
    ├── index.html                # Main SPA layout (browse, search, watch, manga, modals)
    ├── offline.html              # Offline fallback page served by the service worker
    ├── app.js                    # Anime app controller, HLS.js player, subtitles & sync
    ├── style.css                 # Teal Cinema dark theme & responsive layout
    ├── erumi_desktop_shell.js    # Collapsible sidebar rail & window control sync
    ├── erumi_desktop_shell.css   # Desktop rail, slim titlebar & window control styles
    ├── manga.js                  # Manga discover, details, library, history & reader
    ├── manga.css                 # Manga catalog & reader styling
    ├── hls.min.js                # Bundled HLS.js playback library
    ├── feather.min.js            # Bundled Feather Icons
    ├── qrcode.min.js             # Bundled qrcode-generator (v1.4.4) for LAN pairing
    ├── sw.js                     # Service worker for static asset caching
    └── site.webmanifest          # PWA manifest
```

---

## Data Sources

### Anime Catalog, Metadata & Streaming

| Source | Protocol | Role |
|--------|----------|------|
| **AllAnime** | GraphQL | Primary catalog, search, latest, popular, and show artwork |
| **AniList** | GraphQL | Metadata enrichment, artwork, fallback catalog, and recommendations |
| **HiAnime** | HTML/JSON + Otaku cipher | Primary stream resolver (Sub/Dub), episode lists, and WebVTT subtitles |
| **AniDB** | REST / Embed Scraper | Secondary stream resolution fallback |
| **AniNeko** | HTML Scraper | Tertiary stream resolution fallback |
| **TMDB** | REST API *(optional key)* | Optional TV artwork enrichment via `TMDB_API_KEY` or config |
| **Jikan (MAL)** | REST API | Fallback metadata and artwork enrichment |

> **Stream Resolution Waterfall:** `get_stream()` enforces a **40-second deadline** and resolves in priority order: **HiAnime** (exact title → safe title prefix → alternate catalog titles) → **AniDB** → **AniNeko** (with safe prefix fallbacks).

### Manga / Manhua Sources (Unified Multi-Source Engine)

When aggregating across sources, `manga_scraper.py` queries all 6 adapters with per-source TTL caching, normalizes URLs, and routes detail/chapter/page lookups directly to the matching provider:

| Source | ID | Format / Parser | Base URL |
|--------|----|-----------------|----------|
| **ManhuaPlus** | `manhuaplus` | HTML / BeautifulSoup | `https://manhuaplus.org` |
| **Elf Toon** | `elftoon` | Next.js / HTML (`/_next/image` decode) | `https://elftoon.net` |
| **Asura Scans** | `asura` | HTML (rewrites legacy `asuracomic.net`) | `https://asurascans.com` |
| **Flame Comics** | `flamecomics` | Next.js `__NEXT_DATA__` / CDN | `https://flamecomics.xyz` |
| **Manganato** | `manganato` | HTML / REST chapter API + catalog fallback | `https://www.manganato.gg` |
| **ManhuaScan** | `manhuascan` | HTML / BeautifulSoup | `https://manhuascan.us` |

---

## API Overview

The embedded HTTP server (`web_server.py`) exposes the following endpoints on `http://127.0.0.1:<port>` (and LAN when `bind_all_interfaces` is enabled):

| Group | Endpoints |
|-------|-----------|
| **System & Config** | `GET /api/status`, `GET /api/network-info`, `GET/POST /api/settings`, `POST /api/cache/clear`, `GET /api/debug-stream` |
| **Anime** | `GET /api/search`, `GET /api/latest`, `GET /api/popular`, `GET /api/browse`, `GET /api/episodes`, `GET /api/stream`, `GET /api/metadata`, `GET /api/poster`, `GET /api/recommendations`, `GET /api/play-mpv` |
| **Media Proxy** | `GET /api/proxy` (SSRF-validated HLS playlist rewriter & segment proxy), `GET /api/manga/image` (proxied manga page images) |
| **Manga** | `GET /api/manga/sources`, `GET /api/manga/genres`, `GET /api/manga/popular`, `GET /api/manga/latest`, `GET /api/manga/search`, `GET /api/manga/browse`, `GET /api/manga/details`, `GET /api/manga/chapters`, `GET /api/manga/pages` |
| **Sync & User Data** | `GET/POST /api/user-data`, `GET/POST /api/sync`, `GET /api/sync/info`, `GET /api/sync/config`, `POST /api/sync/regenerate-code` |

---

## Tech Stack

| Category | Library / Tool | Version |
|----------|---------------|---------|
| **Language** | Python | 3.10+ |
| **Desktop Shell** | pywebview (Edge WebView2) | ≥ 5.0.0 |
| **Windows Integration** | pywin32 | ≥ 306 |
| **Networking & TLS** | requests, certifi, stdlib `http.server` | ≥ 2.31.0 / ≥ 2024.0.0 |
| **HTML Parsing** | BeautifulSoup4, lxml | ≥ 4.12.0 / ≥ 5.0.0 |
| **Video Streaming** | HLS.js (bundled) + WebVTT / MPV | Bundled |
| **Frontend UI** | Vanilla HTML5 / CSS3 / ES6+ JS | Teal Cinema Edition |
| **Icons & QR** | Feather Icons, qrcode-generator | Bundled / 1.4.4 |
| **Packaging** | PyInstaller | ≥ 6.0.0 |
| **Installer** | Inno Setup | 6 |

---

## Getting Started

### Prerequisites

- **Windows 10 / 11 (x64)** with **Microsoft Edge WebView2 Runtime** (pre-installed on modern Windows)
- **Python 3.10+**
- **Inno Setup 6** *(optional — required only for building the Windows Setup installer)*
- **MPV Player** *(optional — required only for external MPV playback handoff)*

### Clone & Run from Source

```bash
git clone https://github.com/jhudel26/Erumi-Desktop.git
cd Erumi-Desktop

# Install dependencies
pip install -r requirements.txt

# Launch the desktop app
python desktop_app.py
# Or use the helper script on Windows:
start_desktop.bat
```

### Build Standalone Executable (`ErumiDesktop.exe`)

```bat
build_desktop.bat
```

Runs PyInstaller with `build_desktop.spec` and syncs `web/`, `favicon/`, and `erumi_config.json` into `dist/`.

Output: `dist\ErumiDesktop.exe`

### Build Windows Setup Installer

Requires **Inno Setup 6**:

```bat
build_desktop_installer.bat
```

Runs `build_desktop.bat` followed by `ISCC.exe` with `erumi_desktop_installer.iss`.

Output: `installer_output\ErumiDesktop_Setup_v2.9.0.exe`

### Configuration

Default settings live in `erumi_config.json`:

| Section | Keys | Default |
|---------|------|---------|
| `server` | `port`, `auto_launch_browser`, `bind_all_interfaces` | `3000`, `true`, `true` |
| `playback` | `preferred_quality`, `auto_next_episode`, `default_mode`, `buffer_size_kb`, `auto_rotate_fullscreen` | `"1080p"`, `true`, `"sub"`, `64`, `true` |
| `cache` | `enabled`, `search_ttl_seconds`, `episodes_ttl_seconds`, `metadata_ttl_seconds` | `true`, `3600`, `600`, `43200` |
| `images` | `sources`, `fallback_enabled` | `["allanime", "tmdb", "anilist", "jikan"]`, `true` |

- Optional TMDB enrichment can be enabled by setting the `TMDB_API_KEY` environment variable (or `images.tmdb_api_key` in `erumi_config.json`).
- When packaged as a frozen executable in a read-only install directory (such as `Program Files`), persistent user data, configuration overrides, and WebView2 storage automatically fall back to `%APPDATA%\Erumi`.

### Keyboard Shortcuts

| Key | Action |
|-----|--------|
| `/` | Open global search |
| `Esc` | Close active modal / exit watch view |
| `Space` / `K` | Play / pause video |
| `←` / `→` | Seek backward / forward 5 seconds |
| `F` | Toggle fullscreen |
| `M` | Mute / unmute audio |

---

## Release History

### Version 2.9.0
- Frameless **pywebview (WebView2)** native Windows desktop shell with custom titlebar controls, collapsible sidebar rail, and automatic free-port selection.
- Multi-source anime streaming engine with **HiAnime** primary resolution, **AniDB** and **AniNeko** fallbacks, 40-second resolution deadline, HLS.js player, WebVTT subtitle overlay, skip-intro, and MPV handoff.
- Unified **6-source Manga/Manhua** engine (**ManhuaPlus**, **Elf Toon**, **Asura Scans**, **Flame Comics**, **Manganato**, **ManhuaScan**) with vertical strip and single-page reader modes, scroll restoration, and image proxying.
- Built-in HLS proxy with `.m3u8` rewriting, `Referer` injection, PNG disguise-header stripping, and DNS-resolved SSRF protection.
- LAN streaming with QR-code pairing and pairing-code verified sync for **Erumi Android**, plus PyInstaller and Inno Setup 6 packaging.

---

## License

Distributed under the **MIT License**. See [LICENSE](LICENSE) for more information.

---

<div align="center">

Developed by [jhudel](https://jhudel.vercel.app/)

[![GitHub Stars](https://img.shields.io/github/stars/jhudel26/Erumi-Desktop?style=social)](https://github.com/jhudel26/Erumi-Desktop/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/jhudel26/Erumi-Desktop?style=social)](https://github.com/jhudel26/Erumi-Desktop/network/members)
[![GitHub Issues](https://img.shields.io/github/issues/jhudel26/Erumi-Desktop)](https://github.com/jhudel26/Erumi-Desktop/issues)

</div>
