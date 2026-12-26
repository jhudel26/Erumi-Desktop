# Erumi Desktop

Standalone native Windows desktop app (`ErumiDesktop.exe`) built with **pywebview (WebView2)**, bundling the Erumi web UI, Anime streaming & HLS proxy backend (`web_server.py`), and 6-source Manga/Manhua scraper (`manga_scraper.py`).

## Run from Source

```bat
pip install -r requirements.txt
start_desktop.bat
```

## Build `ErumiDesktop.exe`

```bat
build_desktop.bat
```

Output: `dist\ErumiDesktop.exe` (with `web\`, `favicon\`, and `erumi_config.json` synced alongside it).

## Build Windows Setup Installer

Requires **Inno Setup 6**:

```bat
build_desktop_installer.bat
```

Output: `installer_output\ErumiDesktop_Setup_v2.9.0.exe`.

## Project Files

- `desktop_app.py` — Native frameless WebView2 shell + JS-to-Python window controls
- `web_server.py` — Local & LAN HTTP API server, anime resolvers, HLS proxy
- `manga_scraper.py` — Multi-source manga/manhua scraper (ElfToon, Asura Scans, ManhuaPlus, Flame Comics, Manganato, ManhuaScan)
- `web/` — Frontend SPA, desktop sidebar shell, manga reader, HLS.js, Feather Icons
- `favicon/` — Window and installer icons
- `erumi_config.json` — Default server/playback/cache configuration
- `build_desktop.spec` / `build_desktop.bat` — PyInstaller build
- `erumi_desktop_installer.iss` / `build_desktop_installer.bat` — Inno Setup installer build
