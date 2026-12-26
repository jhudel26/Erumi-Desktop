#!/usr/bin/env python3
"""
Erumi Web Server - High Performance Local & LAN API, Static Web Server & HLS Proxy for Yorumi Anime Streaming
"""

import http.server
import socketserver
import socket
import ipaddress
import urllib.parse
import urllib.request
import urllib.error
import subprocess
import threading
import shutil
import json
import os
import sys
import io
import re
import html
import base64
import math
import ssl
import time
import hmac
import secrets
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Optional, List, Dict, Any

# Ensure stdout and stderr exist even when compiled with console=False (pythonw / windowed mode)
if sys.stdout is None:
    sys.stdout = io.StringIO()
if sys.stderr is None:
    sys.stderr = io.StringIO()

try:
    import certifi
    _SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
except Exception:
    _SSL_CONTEXT = ssl.create_default_context()

try:
    import manga_scraper
except ImportError:
    manga_scraper = None


def _log(msg: str) -> None:
    if sys.stdout is not None:
        try:
            sys.stdout.write(f"[Erumi] {msg}\n")
            sys.stdout.flush()
        except Exception:
            pass


# Trusted CDN/streaming hostnames — matched by exact domain or subdomain only.
TRUSTED_CDN_HOSTNAMES = {
    "anidb.app",
    "anineko.com", "anineko.to",
    "allanime.day", "allanime.to", "allmanga.to",
    "mkissa.net", "mkissa.to",
    "anilist.co", "s4.anilist.co",
    "api.jikan.moe", "cdn.myanimelist.net",
    "api.themoviedb.org", "image.tmdb.org",
    "hianime.at",
    "zokoanime.video",
    "dramahot.top",
    "megaplay.buzz",
    "vivibebe.site", "ibyteimg.com",
    "mp4upload.com",
    "manhuaplus.org",
    "manganato.gg", "chapmanganato.to", "manganato.com", "readmanganato.com",
    "manganelo.com", "natomanga.com", "nelomanga.com", "2xstorage.com",
    "asuracomic.net", "asurascans.com",
    "flamecomics.xyz", "flamescans.org",
    "manhuascan.us", "manhuascan.io", "manhuaus.com",
    "elftoon.net",
}


def _host_matches_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _is_trusted_hostname(host: str) -> bool:
    return any(_host_matches_domain(host, d) for d in TRUSTED_CDN_HOSTNAMES)


def _is_blocked_ip(ip_obj: Any) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _is_lan_or_local_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        return ip_obj.is_loopback or ip_obj.is_private
    except ValueError:
        return False


def is_trusted_url(url: str, *, require_allowlist: bool = False) -> bool:
    """Validate an outbound HTTP(S) URL against SSRF vectors (DNS-resolved)."""
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host:
            return False

        # Never allow embedded credentials or obvious loopback hostnames
        if parsed.username or parsed.password:
            return False
        if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith(".localhost"):
            return False

        # Reject literal private/loopback/link-local IPs (incl. decimal/hex/IPv6-mapped)
        try:
            ip_lit = ipaddress.ip_address(host)
            return not _is_blocked_ip(ip_lit)
        except ValueError:
            pass

        trusted_host = _is_trusted_hostname(host)
        if require_allowlist and not trusted_host:
            return False
        if trusted_host:
            return True

        # Resolve DNS and block any private/loopback/reserved targets (stops DNS rebinding / nip.io)
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except socket.gaierror:
            return False
        if not infos:
            return False
        for info in infos:
            addr = info[4][0]
            try:
                if _is_blocked_ip(ipaddress.ip_address(addr)):
                    return False
            except ValueError:
                return False
        return True
    except Exception:
        return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect target with is_trusted_url() to stop redirect SSRF."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_trusted_url(newurl):
            raise urllib.error.URLError(f"Blocked untrusted redirect target: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_SAFE_OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=_SSL_CONTEXT),
    _SafeRedirectHandler(),
)


def _safe_urlopen(req, timeout: float = 10.0):
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    if not is_trusted_url(url):
        raise ValueError(f"Blocked untrusted URL: {url}")
    return _SAFE_OPENER.open(req, timeout=timeout)


def _is_allowed_origin(origin: str) -> bool:
    """Allow desktop WebView2, localhost, Capacitor, and private LAN app origins."""
    if not origin:
        return True  # Native HTTP clients / same-origin requests without Origin header
    o = origin.strip().lower()
    if o in ("null", "capacitor://localhost", "ionic://localhost"):
        return True
    try:
        parsed = urllib.parse.urlparse(o)
        host = (parsed.hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "::1"):
            return True
        if _is_lan_or_local_ip(host):
            return True
    except Exception:
        return False
    return False


# Thread-safe bounded LRU + TTL cache
_CACHE_LOCK = threading.RLock()
CLI_CACHE: "OrderedDict[tuple, Dict[str, Any]]" = OrderedDict()
CLI_CACHE_MAX = 1000


def _cache_enabled() -> bool:
    return bool(get_cached_config().get("cache", {}).get("enabled", True))


def _cache_ttl(kind: str, fallback: int) -> int:
    key_map = {
        "search": "search_ttl_seconds",
        "episodes": "episodes_ttl_seconds",
        "metadata": "metadata_ttl_seconds",
    }
    cfg_key = key_map.get(kind)
    if not cfg_key:
        return fallback
    try:
        val = int(get_cached_config().get("cache", {}).get(cfg_key, fallback))
        return max(10, val)
    except (TypeError, ValueError):
        return fallback


def get_cached_cli_output(key: tuple, ttl_sec: int) -> Optional[dict]:
    if not _cache_enabled():
        return None
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = CLI_CACHE.get(key)
        if entry is None:
            return None
        if now - entry["timestamp"] < ttl_sec:
            CLI_CACHE.move_to_end(key)
            return entry["data"]
        CLI_CACHE.pop(key, None)
    return None


def set_cached_cli_output(key: tuple, data: dict) -> None:
    if not _cache_enabled():
        return
    now = time.monotonic()
    with _CACHE_LOCK:
        CLI_CACHE[key] = {"timestamp": now, "data": data}
        CLI_CACHE.move_to_end(key)
        while len(CLI_CACHE) > CLI_CACHE_MAX:
            CLI_CACHE.popitem(last=False)


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def web_dir() -> Path:
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            meipass_web = Path(sys._MEIPASS) / "web"
            if meipass_web.exists():
                return meipass_web
        exe_web = Path(sys.executable).resolve().parent / "web"
        if exe_web.exists():
            return exe_web
        parent_web = Path(sys.executable).resolve().parent.parent / "web"
        if parent_web.exists():
            return parent_web
    return app_dir() / "web"


APP_DIR = app_dir()

DEFAULT_CONFIG = {
    "server": {
        "port": 3000,
        "auto_launch_browser": True,
        "bind_all_interfaces": True,
    },
    "playback": {
        "preferred_quality": "1080p",  # 1080p, 720p, auto
        "auto_next_episode": True,
        "default_mode": "sub",         # sub, dub
        "buffer_size_kb": 64,
        "auto_rotate_fullscreen": True,
    },
    "cache": {
        "enabled": True,
        "search_ttl_seconds": 3600,
        "episodes_ttl_seconds": 600,
        "metadata_ttl_seconds": 43200,
    },
    "images": {
        "sources": ["allanime", "tmdb", "anilist", "jikan"],
        "fallback_enabled": True,
    },
    "sync": {
        "enabled": True,
        "require_pairing_code": True,
        "pairing_code": "",
    },
}

_CONFIG_LOCK = threading.RLock()
_CONFIG_CACHE: Optional[dict] = None


def get_data_dir() -> Path:
    """Return a writable directory for persistent user data, config, and WebView2 profile."""
    if not getattr(sys, "frozen", False):
        return APP_DIR
    try:
        probe = APP_DIR / ".erumi_write_probe"
        probe.write_text("", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return APP_DIR
    except OSError:
        pass
    appdata = os.environ.get("APPDATA") or str(Path.home() / ".config")
    data_dir = Path(appdata) / "Erumi"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def _get_config_path() -> Path:
    return get_data_dir() / "erumi_config.json"


_USER_DATA_LOCK = threading.RLock()
_DEFAULT_USER_DATA: Dict[str, Any] = {
    "watchlist": [],
    "history": {},
    "manga_history": [],
    "manga_read_chapters": {},
    "manga_mode": "vertical",
    "sidebar_expanded": True,
    "last_sync_at": 0,
    "last_sync_device": "",
}


def _get_user_data_path() -> Path:
    return get_data_dir() / "erumi_user_data.json"


def load_user_data() -> Dict[str, Any]:
    with _USER_DATA_LOCK:
        path = _get_user_data_path()
        base = json.loads(json.dumps(_DEFAULT_USER_DATA))
        if not path.exists():
            return base
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return base
            if isinstance(data.get("watchlist"), list):
                base["watchlist"] = data["watchlist"]
            if isinstance(data.get("history"), dict):
                base["history"] = data["history"]
            if isinstance(data.get("manga_history"), list):
                base["manga_history"] = data["manga_history"]
            if isinstance(data.get("manga_read_chapters"), dict):
                base["manga_read_chapters"] = data["manga_read_chapters"]
            if data.get("manga_mode") in ("vertical", "single"):
                base["manga_mode"] = data["manga_mode"]
            if isinstance(data.get("sidebar_expanded"), bool):
                base["sidebar_expanded"] = data["sidebar_expanded"]
            if isinstance(data.get("last_sync_at"), (int, float)) and not isinstance(data.get("last_sync_at"), bool):
                base["last_sync_at"] = int(data["last_sync_at"])
            if isinstance(data.get("last_sync_device"), str):
                base["last_sync_device"] = data["last_sync_device"][:60]
            return base
        except Exception as e:
            _log(f"Failed to load user data ({e}); returning defaults.")
            return base


def save_user_data(partial: Dict[str, Any]) -> Dict[str, Any]:
    with _USER_DATA_LOCK:
        current = load_user_data()
        if isinstance(partial, dict):
            if isinstance(partial.get("watchlist"), list):
                current["watchlist"] = partial["watchlist"]
            if isinstance(partial.get("history"), dict):
                current["history"] = partial["history"]
            if isinstance(partial.get("manga_history"), list):
                current["manga_history"] = partial["manga_history"]
            if isinstance(partial.get("manga_read_chapters"), dict):
                current["manga_read_chapters"] = partial["manga_read_chapters"]
            if partial.get("manga_mode") in ("vertical", "single"):
                current["manga_mode"] = partial["manga_mode"]
            if isinstance(partial.get("sidebar_expanded"), bool):
                current["sidebar_expanded"] = partial["sidebar_expanded"]
            if isinstance(partial.get("last_sync_at"), (int, float)) and not isinstance(partial.get("last_sync_at"), bool):
                current["last_sync_at"] = int(partial["last_sync_at"])
            if isinstance(partial.get("last_sync_device"), str):
                current["last_sync_device"] = partial["last_sync_device"][:60]
        path = _get_user_data_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".erumi_ud_", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(current, f, ensure_ascii=False, indent=2)
                os.replace(tmp_path, path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        except Exception as e:
            _log(f"Failed to save user data: {e}")
        return current


_SYNC_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _is_loopback_client(client_ip: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(client_ip)
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        return ip_obj.is_loopback
    except ValueError:
        return False


def _generate_sync_code() -> str:
    return "".join(secrets.choice(_SYNC_CODE_ALPHABET) for _ in range(6))


def _ensure_sync_pairing_code() -> str:
    cfg = load_config()
    sync_cfg = cfg.setdefault("sync", {})
    code = str(sync_cfg.get("pairing_code") or "").strip().upper()
    if len(code) < 4:
        code = _generate_sync_code()
        sync_cfg["pairing_code"] = code
        save_config(cfg)
    return code


def _regenerate_sync_pairing_code() -> str:
    cfg = load_config()
    sync_cfg = cfg.setdefault("sync", {})
    code = _generate_sync_code()
    sync_cfg["pairing_code"] = code
    save_config(cfg)
    return code


def _verify_sync_code(provided: str) -> bool:
    cfg = get_cached_config()
    sync_cfg = cfg.get("sync", {})
    if not sync_cfg.get("enabled", True):
        return False
    if not sync_cfg.get("require_pairing_code", True):
        return True
    expected = _ensure_sync_pairing_code()
    cand = str(provided or "").strip().upper()
    if not cand:
        return False
    return hmac.compare_digest(cand, expected)


def _normalize_sync_title(title: Any) -> str:
    raw = str(title or "").strip().lower()
    raw = re.sub(r"[^a-z0-9]+", " ", raw)
    return raw.strip()


def _normalize_sync_url(url: Any) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    raw = raw.split("#", 1)[0].rstrip("/")
    try:
        parsed = urllib.parse.urlparse(raw)
        if not parsed.scheme or not parsed.netloc:
            return raw.lower()
        host = (parsed.hostname or "").lower()
        if host in ("asuracomic.net", "www.asuracomic.net", "asura.gg", "www.asurascans.com"):
            host = "asurascans.com"
        elif host in ("www.manganato.com", "chapmanganato.com", "chapmanganato.to", "www.natomanga.com"):
            host = "natomanga.com"
        port = f":{parsed.port}" if parsed.port and parsed.port not in (80, 443) else ""
        path = parsed.path.rstrip("/")
        query = f"?{parsed.query}" if parsed.query else ""
        return f"{parsed.scheme.lower()}://{host}{port}{path}{query}"
    except Exception:
        return raw.lower()


def _as_int(val: Any, default: int = 0) -> int:
    try:
        if isinstance(val, bool):
            return default
        f = float(val)
        return int(f) if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _as_float(val: Any, default: float = 0.0) -> float:
    try:
        if isinstance(val, bool):
            return default
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _as_opt_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        f = float(val)
        return int(f) if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _as_opt_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _merge_sync_payload(client_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministically merge Android/client canonical sync payload with Desktop erumi_user_data.json."""
    now_ms = int(time.time() * 1000)
    with _USER_DATA_LOCK:
        ud = load_user_data()

        # ── 1. Anime Library (keyed by normalizedTitle) ──
        anime_lib: Dict[str, Dict[str, Any]] = {}
        manga_lib: Dict[str, Dict[str, Any]] = {}

        def _upsert_anime_lib(entry: Dict[str, Any]) -> None:
            if not isinstance(entry, dict):
                return
            title = str(entry.get("title") or entry.get("name") or "").strip()
            norm = _normalize_sync_title(entry.get("normalizedTitle") or title)
            if not norm:
                return
            added_at = _as_int(entry.get("addedAt") or entry.get("savedAt"), 0)
            cur = anime_lib.get(norm)
            if cur is None:
                anime_lib[norm] = {
                    "animeId": str(entry.get("animeId") or entry.get("id") or "").strip(),
                    "title": title or norm,
                    "normalizedTitle": norm,
                    "poster": str(entry.get("poster") or entry.get("coverUrl") or "").strip() or None,
                    "banner": str(entry.get("banner") or "").strip() or None,
                    "releaseYear": _as_opt_int(entry.get("releaseYear") if entry.get("releaseYear") is not None else entry.get("year")),
                    "score": _as_opt_float(entry.get("score")),
                    "status": str(entry.get("status") or "").strip() or None,
                    "format": str(entry.get("format") or "").strip() or None,
                    "addedAt": added_at,
                    "mode": str(entry.get("mode") or "direct"),
                    "searchQuery": str(entry.get("searchQuery") or title),
                    "index": _as_int(entry.get("index"), 1) or 1,
                }
            else:
                if not cur["animeId"] and (entry.get("animeId") or entry.get("id")):
                    cur["animeId"] = str(entry.get("animeId") or entry.get("id")).strip()
                if not cur["poster"] and (entry.get("poster") or entry.get("coverUrl")):
                    cur["poster"] = str(entry.get("poster") or entry.get("coverUrl")).strip()
                if not cur["banner"] and entry.get("banner"):
                    cur["banner"] = str(entry.get("banner")).strip()
                if cur["releaseYear"] is None:
                    yr = _as_opt_int(entry.get("releaseYear") if entry.get("releaseYear") is not None else entry.get("year"))
                    if yr is not None:
                        cur["releaseYear"] = yr
                if cur["score"] is None:
                    sc = _as_opt_float(entry.get("score"))
                    if sc is not None:
                        cur["score"] = sc
                if not cur["status"] and entry.get("status"):
                    cur["status"] = str(entry.get("status")).strip()
                if not cur["format"] and entry.get("format"):
                    cur["format"] = str(entry.get("format")).strip()
                if added_at > cur["addedAt"]:
                    cur["addedAt"] = added_at

        def _manga_lib_key(entry: Dict[str, Any]) -> str:
            u = _normalize_sync_url(entry.get("url"))
            if u:
                return f"u:{u}"
            src = str(entry.get("sourceId") or "").strip().lower()
            t = _normalize_sync_title(entry.get("title"))
            if t:
                return f"t:{src}:{t}"
            mid = str(entry.get("mangaId") or entry.get("id") or "").strip().lower()
            return f"id:{mid}" if mid else ""

        def _upsert_manga_lib(entry: Dict[str, Any]) -> None:
            if not isinstance(entry, dict):
                return
            key = _manga_lib_key(entry)
            if not key:
                return
            norm_url = _normalize_sync_url(entry.get("url"))
            raw_url = str(entry.get("url") or "").strip()
            added_at = _as_int(entry.get("addedAt") or entry.get("savedAt"), 0)
            updated_at = _as_int(entry.get("updatedAt") or entry.get("savedAt") or added_at, 0)
            cur = manga_lib.get(key)
            if cur is None:
                manga_lib[key] = {
                    "mangaId": str(entry.get("mangaId") or entry.get("id") or "").strip(),
                    "sourceId": str(entry.get("sourceId") or "").strip(),
                    "sourceName": str(entry.get("sourceName") or entry.get("sourceId") or "").strip(),
                    "url": raw_url or norm_url,
                    "title": str(entry.get("title") or "").strip(),
                    "coverUrl": str(entry.get("coverUrl") or "").strip() or None,
                    "contentType": str(entry.get("contentType") or "MANHUA").strip().upper(),
                    "status": str(entry.get("status") or "READING").strip().upper(),
                    "latestChapter": str(entry.get("latestChapter") or "").strip() or None,
                    "addedAt": added_at,
                    "updatedAt": updated_at,
                }
            else:
                if not cur["mangaId"] and (entry.get("mangaId") or entry.get("id")):
                    cur["mangaId"] = str(entry.get("mangaId") or entry.get("id")).strip()
                if not cur["url"] and raw_url:
                    cur["url"] = raw_url
                if not cur["coverUrl"] and entry.get("coverUrl"):
                    cur["coverUrl"] = str(entry.get("coverUrl")).strip()
                if not cur["sourceId"] and entry.get("sourceId"):
                    cur["sourceId"] = str(entry.get("sourceId")).strip()
                if not cur["sourceName"] and entry.get("sourceName"):
                    cur["sourceName"] = str(entry.get("sourceName")).strip()
                if not cur["latestChapter"] and entry.get("latestChapter"):
                    cur["latestChapter"] = str(entry.get("latestChapter")).strip()
                if updated_at >= cur["updatedAt"]:
                    cur["updatedAt"] = updated_at
                    if entry.get("status"):
                        cur["status"] = str(entry.get("status")).strip().upper()
                if added_at > cur["addedAt"]:
                    cur["addedAt"] = added_at

        # Seed from Desktop watchlist
        for item in ud.get("watchlist", []):
            if not isinstance(item, dict):
                continue
            if str(item.get("kind") or "anime").lower() == "manga":
                _upsert_manga_lib(item)
            else:
                _upsert_anime_lib(item)

        # Merge client animeLibrary & mangaLibrary
        for item in client_payload.get("animeLibrary") or []:
            _upsert_anime_lib(item)
        for item in client_payload.get("mangaLibrary") or []:
            _upsert_manga_lib(item)

        # ── 2. Anime Watch History (keyed by (normalizedTitle, episodeNumber)) ──
        anime_hist: Dict[tuple, Dict[str, Any]] = {}

        def _upsert_anime_hist(entry: Dict[str, Any], from_desktop: bool) -> None:
            if not isinstance(entry, dict):
                return
            if from_desktop:
                anime_obj = entry.get("anime") if isinstance(entry.get("anime"), dict) else {}
                title = str(anime_obj.get("title") or anime_obj.get("name") or "").strip()
                ep_num = _as_int(entry.get("episodeNumber"), 0)
                pos_ms = max(0, _as_int(entry.get("currentTime"), 0) * 1000)
                dur_ms = max(0, _as_int(entry.get("duration"), 0) * 1000)
                pct = _as_int(entry.get("percent"), 0)
                if pct <= 0 and dur_ms > 0:
                    pct = min(100, int(round((pos_ms / dur_ms) * 100)))
                updated_at = _as_int(entry.get("updatedAt"), 0)
                anime_id = str(anime_obj.get("animeId") or anime_obj.get("id") or "").strip()
                poster = str(anime_obj.get("poster") or "").strip() or None
                mode = str(anime_obj.get("mode") or "direct")
                search_q = str(anime_obj.get("searchQuery") or title)
                year = _as_opt_int(anime_obj.get("year"))
                ep_idx = _as_int(entry.get("episodeIndex"), max(0, ep_num - 1))
            else:
                title = str(entry.get("animeTitle") or entry.get("title") or "").strip()
                ep_num = _as_int(entry.get("episodeNumber"), 0)
                pos_ms = max(0, _as_int(entry.get("positionMs"), 0))
                dur_ms = max(0, _as_int(entry.get("durationMs"), 0))
                pct = _as_int(entry.get("percent"), 0)
                if pct <= 0 and dur_ms > 0:
                    pct = min(100, int(round((pos_ms / dur_ms) * 100)))
                updated_at = _as_int(entry.get("updatedAt") or entry.get("watchedAt"), 0)
                anime_id = str(entry.get("animeId") or "").strip()
                poster = str(entry.get("poster") or "").strip() or None
                mode = str(entry.get("mode") or "direct")
                search_q = str(entry.get("searchQuery") or title)
                year = _as_opt_int(entry.get("releaseYear") if entry.get("releaseYear") is not None else entry.get("year"))
                ep_idx = _as_int(entry.get("episodeIndex"), max(0, ep_num - 1))

            norm = _normalize_sync_title(entry.get("normalizedTitle") or title)
            if not norm or ep_num <= 0:
                return
            k = (norm, ep_num)
            cur = anime_hist.get(k)
            cand = {
                "animeId": anime_id,
                "animeTitle": title or norm,
                "normalizedTitle": norm,
                "poster": poster,
                "releaseYear": year,
                "episodeNumber": ep_num,
                "episodeIndex": ep_idx,
                "positionMs": pos_ms,
                "durationMs": dur_ms,
                "percent": max(0, min(100, pct)),
                "updatedAt": updated_at,
                "mode": mode,
                "searchQuery": search_q,
            }
            if cur is None:
                anime_hist[k] = cand
            elif updated_at > cur["updatedAt"]:
                # Preserve non-empty metadata from older record if missing on newer
                if not cand["animeId"]:
                    cand["animeId"] = cur["animeId"]
                if not cand["poster"]:
                    cand["poster"] = cur["poster"]
                if cand["releaseYear"] is None:
                    cand["releaseYear"] = cur["releaseYear"]
                if cand["durationMs"] <= 0 and cur["durationMs"] > 0:
                    cand["durationMs"] = cur["durationMs"]
                anime_hist[k] = cand
            else:
                if not cur["animeId"] and cand["animeId"]:
                    cur["animeId"] = cand["animeId"]
                if not cur["poster"] and cand["poster"]:
                    cur["poster"] = cand["poster"]
                if cur["releaseYear"] is None and cand["releaseYear"] is not None:
                    cur["releaseYear"] = cand["releaseYear"]
                if cur["durationMs"] <= 0 and cand["durationMs"] > 0:
                    cur["durationMs"] = cand["durationMs"]

        for _, entry in ud.get("history", {}).items():
            _upsert_anime_hist(entry, from_desktop=True)
        for entry in client_payload.get("animeHistory") or []:
            _upsert_anime_hist(entry, from_desktop=False)

        # ── 3. Manga Reading History / Progress (keyed by normalized URL) ──
        manga_hist: Dict[str, Dict[str, Any]] = {}

        def _upsert_manga_hist(entry: Dict[str, Any]) -> None:
            if not isinstance(entry, dict):
                return
            key = _manga_lib_key(entry)
            if not key:
                return
            norm_url = _normalize_sync_url(entry.get("url"))
            raw_url = str(entry.get("url") or "").strip() or norm_url
            ch_url = str(entry.get("chapterUrl") or "").strip()
            ch_name = str(entry.get("chapterName") or "").strip()
            page_idx = max(0, _as_int(entry.get("pageIndex"), 0))
            page_count = max(0, _as_int(entry.get("pageCount") if entry.get("pageCount") is not None else entry.get("totalPages"), 0))
            scroll_ratio = _as_float(entry.get("scrollRatio"), -1.0)
            pct = _as_float(entry.get("percentage"), -1.0)
            if scroll_ratio < 0 and pct >= 0:
                scroll_ratio = max(0.0, min(1.0, pct / 100.0))
            elif scroll_ratio < 0:
                scroll_ratio = (page_idx / (page_count - 1)) if page_count > 1 else (1.0 if page_count == 1 else 0.0)
            else:
                scroll_ratio = max(0.0, min(1.0, scroll_ratio))
            if pct < 0:
                pct = round(scroll_ratio * 100.0, 2)
            page_offset_ratio = max(0.0, min(1.0, _as_float(entry.get("pageOffsetRatio"), 0.0)))
            updated_at = _as_int(entry.get("updatedAt") or entry.get("openedAt"), 0)
            cand = {
                "mangaId": str(entry.get("mangaId") or entry.get("id") or "").strip(),
                "sourceId": str(entry.get("sourceId") or "").strip(),
                "sourceName": str(entry.get("sourceName") or entry.get("sourceId") or "").strip(),
                "url": raw_url,
                "title": str(entry.get("title") or "").strip(),
                "coverUrl": str(entry.get("coverUrl") or "").strip() or None,
                "contentType": str(entry.get("contentType") or "MANHUA").strip().upper(),
                "chapterId": str(entry.get("chapterId") or "").strip(),
                "chapterUrl": ch_url,
                "chapterName": ch_name,
                "chapterNumber": _as_opt_float(entry.get("chapterNumber")),
                "pageIndex": page_idx,
                "pageOffsetRatio": page_offset_ratio,
                "pageCount": page_count,
                "scrollRatio": scroll_ratio,
                "percentage": max(0.0, min(100.0, pct)),
                "readingMode": str(entry.get("readingMode") or "vertical"),
                "updatedAt": updated_at,
            }
            cur = manga_hist.get(key)
            if cur is None:
                manga_hist[key] = cand
            elif updated_at > cur["updatedAt"]:
                # Preserve Desktop's exact vertical offset if same chapter & same page
                same_ch = _normalize_sync_url(cand["chapterUrl"]) == _normalize_sync_url(cur["chapterUrl"]) and bool(cand["chapterUrl"])
                if same_ch and cand["pageIndex"] == cur["pageIndex"] and cand["pageOffsetRatio"] == 0.0 and cur["pageOffsetRatio"] > 0.0:
                    cand["pageOffsetRatio"] = cur["pageOffsetRatio"]
                for field in ("mangaId", "sourceId", "sourceName", "url", "coverUrl", "chapterId"):
                    if not cand.get(field) and cur.get(field):
                        cand[field] = cur[field]
                if cand["chapterNumber"] is None and cur["chapterNumber"] is not None:
                    cand["chapterNumber"] = cur["chapterNumber"]
                manga_hist[key] = cand
            else:
                for field in ("mangaId", "sourceId", "sourceName", "url", "coverUrl", "chapterId"):
                    if not cur.get(field) and cand.get(field):
                        cur[field] = cand[field]
                if cur["chapterNumber"] is None and cand["chapterNumber"] is not None:
                    cur["chapterNumber"] = cand["chapterNumber"]

        for entry in ud.get("manga_history", []):
            _upsert_manga_hist(entry)
        for entry in client_payload.get("mangaHistory") or []:
            _upsert_manga_hist(entry)

        # ── 4. Manga Read Chapters (set union keyed by normalized manga URL) ──
        read_chapters_map: Dict[str, Dict[str, str]] = {}  # norm_manga_url -> { norm_ch_url: original_ch_url }

        def _merge_read_map(raw_map: Any) -> None:
            if not isinstance(raw_map, dict):
                return
            for m_url, ch_list in raw_map.items():
                norm_m = _normalize_sync_url(m_url)
                if not norm_m or not isinstance(ch_list, list):
                    continue
                bucket = read_chapters_map.setdefault(norm_m, {})
                for ch_url in ch_list:
                    norm_c = _normalize_sync_url(ch_url)
                    if norm_c and norm_c not in bucket:
                        bucket[norm_c] = str(ch_url).strip()

        _merge_read_map(ud.get("manga_read_chapters", {}))
        _merge_read_map(client_payload.get("mangaReadChapters", {}))

        # ── 5. Convert merged canonical state back to Desktop erumi_user_data.json ──
        merged_watchlist: List[Dict[str, Any]] = []
        for entry in sorted(anime_lib.values(), key=lambda x: x["addedAt"], reverse=True):
            merged_watchlist.append({
                "kind": "anime",
                "animeId": entry["animeId"] or None,
                "title": entry["title"],
                "name": entry["title"],
                "poster": entry["poster"],
                "banner": entry["banner"],
                "year": entry["releaseYear"],
                "score": entry["score"],
                "status": entry["status"],
                "format": entry["format"],
                "mode": entry["mode"],
                "index": entry["index"],
                "searchQuery": entry["searchQuery"],
                "savedAt": entry["addedAt"] or now_ms,
            })
        for entry in sorted(manga_lib.values(), key=lambda x: x["updatedAt"], reverse=True):
            merged_watchlist.append({
                "kind": "manga",
                "id": entry["mangaId"] or entry["url"],
                "url": entry["url"],
                "title": entry["title"],
                "coverUrl": entry["coverUrl"] or "",
                "sourceId": entry["sourceId"],
                "sourceName": entry["sourceName"],
                "contentType": entry["contentType"],
                "status": entry["status"],
                "latestChapter": entry["latestChapter"] or "",
                "savedAt": entry["updatedAt"] or entry["addedAt"] or now_ms,
            })

        merged_history_dict: Dict[str, Dict[str, Any]] = {}
        for entry in sorted(anime_hist.values(), key=lambda x: x["updatedAt"], reverse=True):
            hist_key = f"{entry['animeTitle']}_ep_{entry['episodeNumber']}"
            merged_history_dict[hist_key] = {
                "key": hist_key,
                "anime": {
                    "animeId": entry["animeId"] or None,
                    "title": entry["animeTitle"],
                    "name": entry["animeTitle"],
                    "poster": entry["poster"],
                    "year": entry["releaseYear"],
                    "index": 1,
                    "mode": entry["mode"],
                    "searchQuery": entry["searchQuery"],
                },
                "episodeNumber": entry["episodeNumber"],
                "episodeIndex": entry["episodeIndex"],
                "currentTime": entry["positionMs"] // 1000,
                "duration": entry["durationMs"] // 1000,
                "percent": entry["percent"],
                "updatedAt": entry["updatedAt"] or now_ms,
            }

        sorted_manga_hist = sorted(manga_hist.values(), key=lambda x: x["updatedAt"], reverse=True)[:200]
        merged_manga_history_desktop: List[Dict[str, Any]] = []
        for entry in sorted_manga_hist:
            merged_manga_history_desktop.append({
                "id": entry["mangaId"] or entry["url"],
                "url": entry["url"],
                "title": entry["title"],
                "coverUrl": entry["coverUrl"] or "",
                "sourceId": entry["sourceId"],
                "sourceName": entry["sourceName"],
                "contentType": entry["contentType"],
                "chapterId": entry["chapterId"] or "",
                "chapterUrl": entry["chapterUrl"],
                "chapterName": entry["chapterName"],
                "chapterNumber": entry["chapterNumber"],
                "pageIndex": entry["pageIndex"],
                "pageOffsetRatio": entry["pageOffsetRatio"],
                "totalPages": entry["pageCount"],
                "scrollRatio": entry["scrollRatio"],
                "readingMode": entry["readingMode"],
                "updatedAt": entry["updatedAt"] or now_ms,
            })

        merged_read_chapters = {m_url: sorted(bucket.values()) for m_url, bucket in read_chapters_map.items()}
        device_name = str(client_payload.get("deviceName") or "Android Device").strip()[:60]

        save_user_data({
            "watchlist": merged_watchlist,
            "history": merged_history_dict,
            "manga_history": merged_manga_history_desktop,
            "manga_read_chapters": merged_read_chapters,
            "last_sync_at": now_ms,
            "last_sync_device": device_name,
        })

        anime_lib_list = sorted(anime_lib.values(), key=lambda x: x["addedAt"], reverse=True)
        anime_hist_list = sorted(anime_hist.values(), key=lambda x: x["updatedAt"], reverse=True)
        manga_lib_list = sorted(manga_lib.values(), key=lambda x: x["updatedAt"], reverse=True)
        total_read_chapters = sum(len(v) for v in merged_read_chapters.values())

        return {
            "success": True,
            "syncVersion": 1,
            "mergedAt": now_ms,
            "stats": {
                "animeLibraryCount": len(anime_lib_list),
                "animeHistoryCount": len(anime_hist_list),
                "mangaLibraryCount": len(manga_lib_list),
                "mangaHistoryCount": len(sorted_manga_hist),
                "mangaReadChaptersCount": total_read_chapters,
            },
            "data": {
                "animeLibrary": anime_lib_list,
                "animeHistory": anime_hist_list,
                "mangaLibrary": manga_lib_list,
                "mangaHistory": sorted_manga_hist,
                "mangaReadChapters": merged_read_chapters,
            },
        }


def _merge_config(base: dict, override: dict) -> dict:
    cfg = json.loads(json.dumps(base))
    if not isinstance(override, dict):
        return cfg
    for section, values in override.items():
        if section not in cfg:
            continue
        if isinstance(values, dict) and isinstance(cfg[section], dict):
            for k, v in values.items():
                if k in cfg[section] or section == "images":
                    cfg[section][k] = v
    return cfg


def _validate_config_update(section: str, key: str, value: Any) -> bool:
    if section == "server":
        if key == "port":
            return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535
        if key in ("auto_launch_browser", "bind_all_interfaces"):
            return isinstance(value, bool)
    elif section == "playback":
        if key == "preferred_quality":
            return value in ("1080p", "720p", "480p", "auto")
        if key == "default_mode":
            return value in ("sub", "dub")
        if key in ("auto_next_episode", "auto_rotate_fullscreen"):
            return isinstance(value, bool)
        if key == "buffer_size_kb":
            return isinstance(value, int) and not isinstance(value, bool) and 16 <= value <= 4096
    elif section == "cache":
        if key == "enabled":
            return isinstance(value, bool)
        if key in ("search_ttl_seconds", "episodes_ttl_seconds", "metadata_ttl_seconds"):
            return isinstance(value, int) and not isinstance(value, bool) and 10 <= value <= 604800
    elif section == "images":
        if key == "sources":
            return isinstance(value, list) and all(isinstance(s, str) for s in value)
        if key == "fallback_enabled":
            return isinstance(value, bool)
        if key == "tmdb_api_key":
            return isinstance(value, str) and len(value) <= 128
    elif section == "sync":
        if key in ("enabled", "require_pairing_code"):
            return isinstance(value, bool)
        if key == "pairing_code":
            return isinstance(value, str) and len(value) <= 16
    return False


def load_config() -> dict:
    global _CONFIG_CACHE
    with _CONFIG_LOCK:
        config_path = _get_config_path()
        seed_path = APP_DIR / "erumi_config.json"
        if config_path.exists():
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                _CONFIG_CACHE = _merge_config(DEFAULT_CONFIG, data)
                return json.loads(json.dumps(_CONFIG_CACHE))
            except Exception as e:
                _log(f"Failed to parse {config_path} ({e}); using defaults without overwriting.")
                _CONFIG_CACHE = json.loads(json.dumps(DEFAULT_CONFIG))
                return json.loads(json.dumps(_CONFIG_CACHE))
        if seed_path.exists() and seed_path != config_path:
            try:
                with open(seed_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                cfg = _merge_config(DEFAULT_CONFIG, data)
                _CONFIG_CACHE = cfg
                save_config(cfg)
                return json.loads(json.dumps(cfg))
            except Exception:
                pass
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        _CONFIG_CACHE = cfg
        save_config(cfg)
        return json.loads(json.dumps(cfg))


def get_cached_config() -> dict:
    global _CONFIG_CACHE
    with _CONFIG_LOCK:
        if _CONFIG_CACHE is None:
            return load_config()
        return _CONFIG_CACHE


def save_config(cfg: dict) -> bool:
    global _CONFIG_CACHE
    with _CONFIG_LOCK:
        try:
            config_path = _get_config_path()
            config_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".erumi_cfg_", suffix=".tmp", dir=str(config_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2)
                os.replace(tmp_path, config_path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
            _CONFIG_CACHE = json.loads(json.dumps(cfg))
            return True
        except Exception as e:
            _log(f"Failed to save config: {e}")
            return False


def _get_tmdb_api_key() -> str:
    env_key = os.environ.get("TMDB_API_KEY", "").strip()
    if env_key:
        return env_key
    return str(get_cached_config().get("images", {}).get("tmdb_api_key") or "").strip()


UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
SERVER_VERSION = "v2.9.0"
CURRENT_PORT = 3000
SERVER_INSTANCE = None
ROMAN_MAP = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}


def get_local_ip() -> str:
    """Retrieve the host computer's Local Area Network (Wi-Fi) IP address."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(1.0)
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def hidden_subprocess_kwargs() -> dict:
    if sys.platform != "win32":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return {"creationflags": flags}


def resolve_mpv_path() -> Optional[str]:
    for path in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(path, "mpv.exe")
        if os.path.exists(candidate):
            return candidate
    candidates = [
        r"C:\Program Files\MPV Player\mpv.exe",
        r"C:\Program Files (x86)\MPV Player\mpv.exe",
        r"C:\Program Files\mpv\mpv.exe",
        r"C:\Program Files (x86)\mpv\mpv.exe",
        r"C:\Program Files\mpv.net\mpvnet.exe",
        r"C:\Program Files (x86)\mpv.net\mpvnet.exe",
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return shutil.which("mpv")


def strip_disguise_header(buf: bytes) -> bytes:
    """Strip leading 1x1 PNG disguise used by some HLS CDNs (vivibebe / ibyteimg)."""
    if len(buf) >= 8 and buf[:4] == b"\x89PNG":
        iend = buf.find(b"IEND")
        if iend >= 0 and iend + 8 <= len(buf):
            return buf[iend + 8 :]
    return buf


def default_referer_for(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if "dramahot.top" in host:
            return "https://zokoanime.video/"
        if "zokoanime.video" in host:
            return "https://hianime.at/"
        if "megaplay.buzz" in host:
            return "https://hianime.at/"
        if "vivibebe.site" in host or "ibyteimg.com" in host:
            return "https://vivibebe.site/"
        if "anidb.app" in host:
            return "https://anidb.app/"
        if "allmanga" in host:
            return "https://allmanga.to/"
        if "mp4upload" in host:
            return "https://www.mp4upload.com/"
        return f"{parsed.scheme}://{parsed.netloc}/"
    except Exception:
        return "https://allmanga.to/"


def rewrite_m3u8(content: str, base_url: str, referer: str) -> str:
    lines = content.splitlines()
    rewritten = []
    enc_r = urllib.parse.quote(referer, safe="")
    for line in lines:
        trimmed = line.strip()
        if not trimmed:
            rewritten.append(line)
        elif trimmed.startswith("#"):
            if "URI=" in line:
                def replace_uri(m):
                    quote_ch = m.group(1)
                    orig = m.group(2)
                    abs_u = urllib.parse.urljoin(base_url, orig)
                    enc_u = urllib.parse.quote(abs_u, safe="")
                    return f'URI={quote_ch}/api/proxy?url={enc_u}&referer={enc_r}{quote_ch}'
                line = re.sub(r'URI=(["\'])([^"\']+)\1', replace_uri, line)
            rewritten.append(line)
        else:
            abs_url = urllib.parse.urljoin(base_url, trimmed)
            encoded_url = urllib.parse.quote(abs_url, safe="")
            rewritten.append(f"/api/proxy?url={encoded_url}&referer={enc_r}")
    return "\n".join(rewritten)


ALLANIME_API_URL = "https://api.mkissa.net/api"
ALLANIME_REFERER = "https://mkissa.to"
ANINEKO_BASE = "https://anineko.to"


def normalize_title(value: Any) -> str:
    return re.sub(r'[^a-z0-9]+', ' ', str(value or '').lower()).strip()


def clean_search_query(query: str) -> str:
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9\s]', '', query.lower())).strip()


def score_search_result(query: str, result: Dict[str, Any]) -> int:
    q = normalize_title(query)
    titles = [
        normalize_title(result.get('title')),
        normalize_title(result.get('name')),
        normalize_title(result.get('englishName')),
    ]
    titles = [t for t in titles if t]
    score = 0
    exact_match = False
    q_info = parse_season_and_part(query)

    for title in titles:
        if title == q:
            exact_match = True
            score = max(score, 100_000)
        elif title.startswith(f"{q} "):
            score = max(score, 20_000)
        elif q in title:
            score = max(score, 5_000)

    # Apply season/part bonus or penalty once per result (not multiplied by alias count)
    t_info = parse_season_and_part(" ".join(titles))
    if q_info["season"] and t_info["season"]:
        score += 30_000 if q_info["season"] == t_info["season"] else -50_000
    if q_info["part"] and t_info["part"]:
        score += 30_000 if q_info["part"] == t_info["part"] else -50_000

    title_str = str(result.get('title') or '')
    is_special = bool(re.search(r'\b(movie|special|recap|ova|ona)\b', title_str, re.IGNORECASE))
    asks_special = bool(re.search(r'\b(movie|special|recap|ova|ona)\b', query, re.IGNORECASE))
    if is_special and not asks_special:
        score -= 200_000

    show_type = (result.get('type') or '').upper()
    show_status = (result.get('status') or '').upper()
    is_tv = show_type in ("TV", "TV_SHORT")
    is_airing_or_upcoming = show_status in ("RELEASING", "NOT_YET_RELEASED", "UPCOMING")
    if not asks_special and not exact_match and int(result.get('episodes') or 0) <= 1 and not (is_tv or is_airing_or_upcoming):
        score -= 200_000

    score += min(int(result.get('episodes') or 0), 1_000)
    return score


def map_show_edges(edges: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    results = []
    for edge in edges:
        available = edge.get("availableEpisodes") or {}
        episodes = max(
            available.get("sub") or 0,
            available.get("dub") or 0,
            available.get("raw") or 0,
            int(edge.get("episodeCount") or 0),
            0
        )
        season_obj = edge.get("season")
        year = None
        if isinstance(season_obj, dict):
            year = season_obj.get("year")

        title = edge.get("englishName") or edge.get("name")
        if not title:
            continue

        raw_thumb = edge.get("thumbnail")
        poster = raw_thumb if (raw_thumb and str(raw_thumb).startswith("http")) else None
        raw_banner = edge.get("banner")
        banner = raw_banner if (raw_banner and str(raw_banner).startswith("http")) else None

        results.append({
            "id": f"allanime-{edge.get('_id')}",
            "title": title,
            "name": edge.get("name"),
            "englishName": edge.get("englishName"),
            "session": f"allanime:{edge.get('_id')}",
            "episodes": episodes,
            "year": year,
            "type": edge.get("type"),
            "status": edge.get("status"),
            "genres": edge.get("genres") or [],
            "poster": poster,
            "banner": banner,
        })
    return results


def fetch_allanime_shows_gql(
    query_str: Optional[str] = None,
    sort_by: Optional[str] = None,
    limit: int = 40,
    page: int = 1,
    genres: Optional[List[str]] = None,
    year: Optional[int] = None,
    translation_type: str = "sub"
) -> List[Dict[str, Any]]:
    search_params: Dict[str, Any] = {"allowAdult": False, "allowUnknown": False}
    if query_str:
        search_params["query"] = clean_search_query(query_str)
    elif sort_by:
        search_params["sortBy"] = sort_by
        search_params["sortDirection"] = "DSC"

    if genres:
        search_params["genres"] = genres
    if year:
        search_params["year"] = year

    gql = """query ($search: SearchInput, $limit: Int, $page: Int, $translationType: VaildTranslationTypeEnumType, $countryOrigin: VaildCountryOriginEnumType) {
  shows(search: $search, limit: $limit, page: $page, translationType: $translationType, countryOrigin: $countryOrigin) {
    edges {
      _id
      name
      englishName
      type
      season
      availableEpisodes
      episodeCount
      status
      genres
      thumbnail
      banner
    }
  }
}"""

    req_data = json.dumps({
        "query": gql,
        "variables": {
            "search": search_params,
            "limit": limit,
            "page": page,
            "translationType": translation_type,
            "countryOrigin": "ALL",
        }
    }).encode("utf-8")

    req = urllib.request.Request(
        ALLANIME_API_URL,
        data=req_data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": UA,
            "Origin": ALLANIME_REFERER,
            "Referer": ALLANIME_REFERER,
        }
    )

    try:
        with _safe_urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            edges = data.get("data", {}).get("shows", {}).get("edges") or []
            return map_show_edges(edges)
    except Exception as e:
        _log(f"AllAnime GQL error: {e}")
        return []


def fetch_anilist_catalog(
    sort_by: str = "TRENDING_DESC",
    limit: int = 18,
    page: int = 1,
    search_query: Optional[str] = None,
    genre: Optional[str] = None,
    year: Optional[int] = None
) -> List[Dict[str, Any]]:
    query = """
    query ($page: Int, $perPage: Int, $sort: [MediaSort], $search: String, $genre: String, $seasonYear: Int) {
      Page (page: $page, perPage: $perPage) {
        media (sort: $sort, type: ANIME, isAdult: false, search: $search, genre: $genre, seasonYear: $seasonYear) {
          id
          title { romaji english userPreferred }
          status
          format
          episodes
          seasonYear
          coverImage { extraLarge large medium }
          bannerImage
          averageScore
          description(asHtml: false)
          genres
        }
      }
    }
    """
    variables: Dict[str, Any] = {
        "page": page,
        "perPage": limit,
        "sort": [sort_by] if sort_by else ["TRENDING_DESC"]
    }
    if search_query:
        variables["search"] = search_query
        variables["sort"] = ["SEARCH_MATCH"]
    if genre:
        variables["genre"] = genre
    if year:
        variables["seasonYear"] = year

    req_data = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    req = urllib.request.Request(
        "https://graphql.anilist.co",
        data=req_data,
        headers={"Content-Type": "application/json", "User-Agent": UA}
    )

    try:
        with _safe_urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            media_list = data.get("data", {}).get("Page", {}).get("media") or []
            results = []
            for i, m in enumerate(media_list):
                t_obj = m.get("title") or {}
                title = t_obj.get("english") or t_obj.get("userPreferred") or t_obj.get("romaji") or "Unknown"
                cover = m.get("coverImage") or {}
                poster = cover.get("extraLarge") or cover.get("large") or cover.get("medium")
                results.append({
                    "id": f"anilist-{m.get('id')}",
                    "title": title,
                    "name": t_obj.get("romaji") or title,
                    "englishName": t_obj.get("english") or title,
                    "session": f"anilist:{m.get('id')}",
                    "episodes": m.get("episodes"),
                    "year": m.get("seasonYear"),
                    "type": m.get("format") or "TV",
                    "status": (m.get("status") or "RELEASING").replace("_", " ").title(),
                    "genres": m.get("genres") or [],
                    "poster": poster,
                    "banner": m.get("bannerImage"),
                    "index": i + 1
                })
            return results
    except Exception as e:
        _log(f"AniList catalog fallback error: {e}")
        return []


def _index_results(raw_results: List[Dict[str, Any]], limit: Optional[int] = None, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    sliced = raw_results[:limit] if limit is not None else raw_results
    results = []
    for i, r in enumerate(sliced):
        r_copy = dict(r)
        r_copy["index"] = i + 1
        results.append(r_copy)
    data: Dict[str, Any] = {"type": "search_results", "results": results}
    if extra:
        data.update(extra)
    return {"success": True, "data": data}


def search_anime(query: str) -> Dict[str, Any]:
    raw_results = fetch_allanime_shows_gql(query_str=query, limit=40)
    if not raw_results:
        raw_results = fetch_allanime_shows_gql(query_str=query, limit=40, translation_type="dub")
    if not raw_results:
        raw_results = fetch_anilist_catalog(search_query=query, limit=40)

    ranked = sorted(raw_results, key=lambda x: score_search_result(query, x), reverse=True)
    return _index_results(ranked)


def get_latest_anime(limit: int = 18) -> Dict[str, Any]:
    raw_results = fetch_allanime_shows_gql(sort_by="Latest_Update", limit=limit)
    if not raw_results:
        raw_results = fetch_anilist_catalog(sort_by="UPDATED_AT_DESC", limit=limit)
    if not raw_results:
        raw_results = fetch_anilist_catalog(sort_by="TRENDING_DESC", limit=limit)

    return _index_results(raw_results, limit=limit)


def get_popular_anime(limit: int = 40) -> Dict[str, Any]:
    raw_results = fetch_allanime_shows_gql(sort_by="Trending", limit=limit)
    if not raw_results:
        raw_results = fetch_anilist_catalog(sort_by="TRENDING_DESC", limit=limit)
    if not raw_results:
        raw_results = fetch_anilist_catalog(sort_by="POPULARITY_DESC", limit=limit)

    return _index_results(raw_results, limit=limit)


def browse_anime(page: int = 1, limit: int = 48, genre: str = "", status: str = "", year: Optional[int] = None) -> Dict[str, Any]:
    sort_by = "Latest_Update" if (genre or year) else "Trending"
    genres_list = [genre.strip()] if genre.strip() else None
    raw_results = fetch_allanime_shows_gql(
        sort_by=sort_by,
        limit=limit,
        page=page,
        genres=genres_list,
        year=year
    )
    if not raw_results:
        raw_results = fetch_anilist_catalog(
            sort_by="TRENDING_DESC",
            limit=limit,
            page=page,
            genre=genre if genre else None,
            year=year
        )

    if status:
        filtered = [r for r in raw_results if str(r.get("status", "")).lower() == status.lower()]
    else:
        filtered = raw_results

    return _index_results(filtered, limit=limit, extra={"hasMore": len(raw_results) >= limit})


_HIANIME_LOCK = threading.RLock()
_HIANIME_EP_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
HIANIME_CACHE_TTL = 900  # 15 minutes TTL for episode cache
HIANIME_CACHE_MAX = 300


def _hianime_cache_get(aid: str) -> Optional[List[Dict[str, Any]]]:
    now = time.monotonic()
    with _HIANIME_LOCK:
        entry = _HIANIME_EP_CACHE.get(aid)
        if entry is None:
            return None
        if now - entry.get("timestamp", 0) < HIANIME_CACHE_TTL:
            _HIANIME_EP_CACHE.move_to_end(aid)
            return entry.get("episodes")
        _HIANIME_EP_CACHE.pop(aid, None)
    return None


def _hianime_cache_set(aid: str, episodes: List[Dict[str, Any]]) -> None:
    now = time.monotonic()
    with _HIANIME_LOCK:
        _HIANIME_EP_CACHE[aid] = {"timestamp": now, "episodes": episodes}
        _HIANIME_EP_CACHE.move_to_end(aid)
        while len(_HIANIME_EP_CACHE) > HIANIME_CACHE_MAX:
            _HIANIME_EP_CACHE.popitem(last=False)

def clean_title_for_hianime(t: str) -> str:
    t = re.sub(r'\((TV|Dub|Sub|Dubbed|Subbed|Uncensored|Batch|Raw|1080p|720p|480p)\)', '', t or '', flags=re.IGNORECASE)
    t = re.sub(r'\[(1080p|720p|480p|Batch|Dual Audio|Uncensored|Raw|Dub|Sub|ENG)\]', '', t, flags=re.IGNORECASE)
    t = t.replace('[', ' ').replace(']', ' ')
    t = re.sub(r'\s+', ' ', t)
    return t.strip()

def _clean_words(s: str) -> List[str]:
    # 'part' and 'season' are kept so multi-season/part anime aren't treated as identical
    stop_words = {'the', 'a', 'an', 'by', 'of', 'in', 'to', 'with', 'and', 'for', 'is', 'at', 'on', 'from', 'de', 'wa', 'no', 'wo', 'i', 'my', 'into', 'ill', 'll'}
    raw = re.findall(r'[a-zA-Z0-9]+', (s or '').lower())
    # Keep digits even if single-char (e.g. '2', '3', '4') so "Part 2" and "Part 3" are distinguishable
    return [w for w in raw if w not in stop_words and (len(w) > 1 or w.isdigit())]

def parse_season_and_part(title: str) -> Dict[str, Optional[int]]:
    s = (title or "").lower()
    season = None
    part = None

    # Check for season: "season 4", "s4", "4th season", "season iv", "season 2"
    m_season = re.search(r'\b(?:season|s)\s*([0-9]{1,2})\b', s)
    if m_season:
        val = int(m_season.group(1))
        season = val if val > 0 else None
    else:
        m_nth = re.search(r'\b([0-9]{1,2})(?:st|nd|rd|th)\s+season\b', s)
        if m_nth:
            val = int(m_nth.group(1))
            season = val if val > 0 else None
        else:
            m_roman = re.search(r'\bseason\s+(i|ii|iii|iv|v|vi|vii|viii|ix|x)\b', s)
            if m_roman:
                season = ROMAN_MAP.get(m_roman.group(1))

    # Specific unambiguous franchise subtitle mappings (avoid generic "new world" / "final season")
    if season is None:
        if "stone wars" in s:
            season = 2
        elif "dr. stone: new world" in s or "dr stone new world" in s:
            season = 3
        elif "science future" in s:
            season = 4
        elif "shibuya incident" in s:
            season = 2
        elif "yuukaku-hen" in s or "entertainment district" in s:
            season = 2
        elif "katanakaji no sato" in s or "swordsmith village" in s:
            season = 3
        elif "hashira geiko" in s or "hashira training" in s:
            season = 4
        elif "thousand-year blood war" in s or "sennen kessen-hen" in s:
            season = 2
        elif "attack on titan" in s and "final season" in s:
            season = 4

    # Check for part / cour: "part 2", "part 3", "cour 2", "part ii", "part iii"
    m_part = re.search(r'\b(?:part|cour)\s*([0-9]{1,2})\b', s)
    if m_part:
        val = int(m_part.group(1))
        part = val if val > 0 else None
    else:
        m_part_nth = re.search(r'\b([0-9]{1,2})(?:st|nd|rd|th)\s+(?:part|cour)\b', s)
        if m_part_nth:
            val = int(m_part_nth.group(1))
            part = val if val > 0 else None
        else:
            m_part_roman = re.search(r'\b(?:part|cour)\s+(i|ii|iii|iv|v|vi|vii|viii|ix|x)\b', s)
            if m_part_roman:
                part = ROMAN_MAP.get(m_part_roman.group(1))

    return {"season": season, "part": part}

def extract_subtitle_keywords(title: str) -> List[str]:
    """Extract distinctive subtitle words from title (words after : or -)."""
    s = (title or "").strip()
    subtitle_part = ""
    if ":" in s:
        subtitle_part = s.split(":", 1)[1]
    elif " - " in s:
        subtitle_part = s.split(" - ", 1)[1]
    
    if not subtitle_part:
        return []
    
    words = _clean_words(subtitle_part)
    meaningful = [w for w in words if w not in {"season", "part", "cour", "tv", "dub", "sub", "hd"} and not w.isdigit()]
    return meaningful

def _is_valid_title_match(query: str, candidate_name: str, candidate_slug: str) -> bool:
    """
    Strict validation to ensure the candidate actually represents the same anime,
    preventing long fantasy/light novel titles from matching random false positives,
    and ensuring Season / Part / Subtitle consistency.
    """
    q_lower = (query or '').lower().strip()
    c_lower = (candidate_name or '').lower().strip()
    c_slug = (candidate_slug or '').lower().strip()

    if not q_lower or not c_lower:
        return False

    # Season & Part consistency check
    q_info = parse_season_and_part(q_lower)
    c_info = parse_season_and_part(c_lower + " " + c_slug.replace('-', ' '))

    # If query specifically asked for Season X (where X > 1), candidate cannot be Season Y (Y != X)
    if q_info["season"] and c_info["season"] and q_info["season"] != c_info["season"]:
        return False

    # If query asked for Season > 1, candidate cannot be Season 1
    if q_info["season"] and q_info["season"] > 1 and c_info["season"] == 1:
        return False

    # If query specifically asked for Part X, candidate cannot be Part Y (Y != X)
    if q_info["part"] and c_info["part"] and q_info["part"] != c_info["part"]:
        return False

    # Subtitle keywords check (e.g. 'science future' vs bare 'dr stone')
    q_sub = extract_subtitle_keywords(q_lower)
    if q_sub:
        c_full_words = set(_clean_words(c_lower + ' ' + c_slug.replace('-', ' ')))
        if not (set(q_sub) & c_full_words):
            # Candidate does NOT contain the requested subtitle keywords
            return False

    if q_lower == c_lower or q_lower == c_slug:
        return True

    q_words = _clean_words(q_lower)
    c_words = _clean_words(c_lower + ' ' + c_slug.replace('-', ' '))

    if not q_words or not c_words:
        return False

    set_q = set(q_words)
    set_c = set(c_words)
    overlap = set_q & set_c

    # 1. Main prefix check (e.g. "Magic Repo Man" in "Magic Repo Man: Dumped by My Party...")
    q_prefix = q_lower.split(':')[0].split(' - ')[0].strip()
    prefix_words = _clean_words(q_prefix)
    if prefix_words:
        prefix_overlap = set(prefix_words) & set_c
        prefix_ratio = len(prefix_overlap) / len(prefix_words)
        if prefix_ratio < 0.5:
            return False

    # 2. Significant word overlap ratio (at least 35% of query words must appear in candidate)
    q_ratio = len(overlap) / len(set_q)
    if q_ratio < 0.35 and len(overlap) < 2:
        return False

    return True

def deobfuscate_otaku_blob(blob: str) -> str:
    raw = base64.b64decode(blob)
    key = b"otaku-embed-v1"
    out = bytearray()
    for i, b in enumerate(raw):
        out.append(b ^ key[i % len(key)])
    return out.decode("utf-8", errors="ignore")

def search_hianime(title: str) -> List[Dict[str, Any]]:
    clean_t = clean_title_for_hianime(title)
    if not clean_t:
        return []
    s_url = f"https://hianime.at/search?keyword={urllib.parse.quote(clean_t)}"
    req = urllib.request.Request(s_url, headers={"User-Agent": UA})
    try:
        with _safe_urlopen(req, timeout=8) as r:
            page_html = r.read().decode("utf-8", errors="replace")
        matches = re.findall(r'<h3 class="film-name">\s*<a href="[^"]*/([^"/]*)"\s*title="([^"]*)"', page_html)
        results = []
        for slug, name in matches:
            aid = slug.split("-")[-1]
            results.append({
                "slug": slug,
                "id": aid,
                "name": html.unescape(name).strip()
            })
        return results
    except Exception as e:
        _log(f"HiAnime search error: {e}")
        return []


def _select_best_hianime_match(clean_t: str, results: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    valid_results = [r for r in results if _is_valid_title_match(clean_t, r["name"], r.get("slug", ""))]
    if not valid_results:
        return None

    best = valid_results[0]
    best_score = -9999.0
    lower_q = clean_t.lower()
    q_info = parse_season_and_part(lower_q)
    q_sub = extract_subtitle_keywords(lower_q)

    for item in valid_results:
        name_l = item["name"].lower()
        slug_l = item["slug"].lower()
        slug_words = slug_l.replace("-", " ")
        sim = _title_similarity(lower_q, name_l) * 100.0
        c_info = parse_season_and_part(name_l + " " + slug_words)

        if name_l == lower_q:
            sim += 200.0
        elif name_l.startswith(lower_q[:max(1, len(lower_q) // 2)]):
            sim += 30.0
        elif lower_q in name_l:
            sim += 15.0

        if q_info["season"] and c_info["season"]:
            sim += 500.0 if q_info["season"] == c_info["season"] else -2500.0
        elif q_info["season"] and q_info["season"] > 1 and c_info["season"] == 1:
            sim -= 2500.0

        if q_info["part"] and c_info["part"]:
            sim += 500.0 if q_info["part"] == c_info["part"] else -2500.0

        if q_sub and (set(q_sub) & set(_clean_words(name_l + " " + slug_words))):
            sim += 200.0

        if re.search(r'\bmovie\b', slug_words) and not re.search(r'\bmovie\b', lower_q):
            sim -= 60.0
        if re.search(r'\bspecial\b', slug_words) and not re.search(r'\bspecial\b', lower_q):
            sim -= 50.0
        if re.search(r'\bova\b', slug_words) and not re.search(r'\bova\b', lower_q):
            sim -= 40.0
        if sim > best_score:
            best_score = sim
            best = item
    return best


def _fetch_hianime_episodes_by_id(aid: str) -> Optional[List[Dict[str, Any]]]:
    cached = _hianime_cache_get(aid)
    if cached is not None:
        return cached

    ep_url = f"https://hianime.at/api/theme/episode/list/{aid}"
    req = urllib.request.Request(ep_url, headers={
        "User-Agent": UA,
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://hianime.at/"
    })
    try:
        with _safe_urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        ep_html = data.get("html", "")

        ep_matches = re.findall(r'href="[^"]*\?ep=([0-9]+)"[^>]*data-number="([^"]+)"', ep_html, re.DOTALL)
        if not ep_matches:
            ep_matches = re.findall(r'data-number="([^"]+)"[^>]*href="[^"]*\?ep=([0-9]+)"', ep_html, re.DOTALL)
            ep_matches = [(m[1], m[0]) for m in ep_matches]

        if not ep_matches:
            return None

        episodes = [
            {
                "id": f"hianime:{aid}-ep-{eid}",
                "session": f"hianime:{aid}-ep-{eid}",
                "episodeNumber": num,
                "epId": eid
            }
            for eid, num in ep_matches
        ]
        _hianime_cache_set(aid, episodes)
        return episodes
    except Exception as e:
        _log(f"HiAnime episodes fetch error: {e}")
        return None


def fetch_hianime_episodes_list(title: str) -> Optional[List[Dict[str, Any]]]:
    clean_t = clean_title_for_hianime(title)
    results = search_hianime(clean_t)
    if not results:
        return None
    best = _select_best_hianime_match(clean_t, results)
    if not best:
        return None
    return _fetch_hianime_episodes_by_id(best["id"])

def _title_similarity(a: str, b: str) -> float:
    """
    Return a 0.0–1.0 similarity score between two title strings.
    Uses character bigrams (fast, no external libs needed).
    """
    a = a.lower().strip()
    b = b.lower().strip()
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    def bigrams(s):
        return [s[i:i+2] for i in range(len(s) - 1)]
    sa = set(bigrams(a))
    sb = set(bigrams(b))
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return 2.0 * len(sa & sb) / (len(sa) + len(sb))


def fetch_hianime_stream(title: str, episode: Any = 1, audio: str = "sub") -> Optional[Dict[str, Any]]:
    clean_t = clean_title_for_hianime(title)
    results = search_hianime(clean_t)
    if not results:
        return None

    best = _select_best_hianime_match(clean_t, results)
    if not best:
        return None

    aid = best["id"]
    eps = _fetch_hianime_episodes_by_id(aid)
    if not eps:
        return None
        
    target_ep_id = None
    ep_str = str(episode).strip()
    try:
        ep_float = float(ep_str)
    except ValueError:
        ep_float = None
        
    for ep in eps:
        n = str(ep["episodeNumber"]).strip()
        if n == ep_str:
            target_ep_id = ep["epId"]
            break
        if ep_float is not None:
            try:
                if float(n) == ep_float:
                    target_ep_id = ep["epId"]
                    break
            except ValueError:
                pass
                
    # If exact match failed, check cour/relative numbering offset
    if not target_ep_id:
        try:
            ep_int = int(ep_float) if ep_float is not None else int(ep_str)
            # Case 1: user requested 1-based relative index (e.g. Ep 1 of a cour whose episodes are numbered 13-24)
            if 1 <= ep_int <= len(eps):
                target_ep_id = eps[ep_int - 1]["epId"]
            else:
                # Case 2: user requested continuous episode 13, but provider numbered 1-12
                first_n = float(eps[0]["episodeNumber"]) if eps and eps[0].get("episodeNumber") else 1.0
                offset_idx = int(ep_int - first_n)
                if 0 <= offset_idx < len(eps):
                    target_ep_id = eps[offset_idx]["epId"]
        except Exception:
            pass

    if not target_ep_id:
        return None
        
    srv_url = f"https://hianime.at/api/theme/episode/servers?episodeId={target_ep_id}"
    req_srv = urllib.request.Request(srv_url, headers={
        "User-Agent": UA,
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://hianime.at/"
    })
    try:
        with _safe_urlopen(req_srv, timeout=8) as r:
            srv_data = json.loads(r.read().decode("utf-8", errors="replace"))
        srv_html = srv_data.get("html", "")
        
        servers = re.findall(
            r'class="[^"]*server-item[^"]*"[^>]*data-type="([^"]*)"[\s\S]*?data-server-name="([^"]*)"[\s\S]*?data-hash="([^"]*)"',
            srv_html,
            re.IGNORECASE
        )
        if not servers:
            servers = re.findall(
                r'data-type="([^"]*)"[\s\S]*?data-server-name="([^"]*)"[\s\S]*?data-hash="([^"]*)"',
                srv_html,
                re.IGNORECASE
            )
            
        pref_audio = "dub" if (audio or "").lower() == "dub" else "sub"
        matching_servers = [s for s in servers if s[0].lower() == pref_audio]
        if not matching_servers:
            matching_servers = servers
            
        # Prioritize ZokoAnime
        matching_servers.sort(key=lambda s: 0 if "zokoanime" in s[1].lower() else 1)
        
        for stype, sname, shash in matching_servers:
            try:
                padded = shash + "=" * (-len(shash) % 4)
                embed_url = base64.b64decode(padded).decode("utf-8", errors="ignore").strip()
                parsed_emb = urllib.parse.urlparse(embed_url)
                if parsed_emb.scheme not in ("http", "https") or not parsed_emb.netloc:
                    continue
                req_emb = urllib.request.Request(embed_url, headers={"User-Agent": UA, "Referer": "https://hianime.at/"})
                with _safe_urlopen(req_emb, timeout=8) as r:
                    emb_html = r.read().decode("utf-8", errors="replace")
                blob_m = re.search(r'window\.__P\s*=\s*"([^"]*)"', emb_html)
                if blob_m:
                    data = json.loads(deobfuscate_otaku_blob(blob_m.group(1)))
                    src = data.get("src")
                    if src and src.startswith(("http://", "https://")):
                        ref = f"{parsed_emb.scheme}://{parsed_emb.netloc}/"
                        return {
                            "provider": "hianime",
                            "server": sname,
                            "url": src,
                            "directUrl": src,
                            "quality": "Auto",
                            "audio": stype,
                            "isHls": True,
                            "referer": ref,
                            "subtitles": data.get("subtitles", [])
                        }
            except Exception:
                continue
    except Exception as e:
        _log(f"HiAnime stream error: {e}")
    return None


def get_anime_episodes(title: str = "", index: int = 1, mode: str = "search") -> Dict[str, Any]:
    show_match = None
    if title:
        res = search_anime(title)
        results = res.get("data", {}).get("results", [])
        if results:
            idx = 0 if (mode == "direct" or index == 1) else max(0, min(index - 1, len(results) - 1))
            show_match = results[idx]

    if not show_match:
        show_match = {
            "id": f"yorumi-{clean_search_query(title)}",
            "title": title or "Anime",
            "year": None,
            "episodes": 12
        }

    # Verified episode list from HiAnime (tries primary title, romaji catalog title, and safe prefixes)
    hi_eps = None
    candidate_titles = []
    base_title = title or show_match.get("title") or ""
    q_info = parse_season_and_part(base_title)
    q_subs = extract_subtitle_keywords(base_title)
    has_specific_season = (q_info["season"] and q_info["season"] > 1) or (q_info["part"] and q_info["part"] > 1) or bool(q_subs)

    for cand in [show_match.get("title"), title, show_match.get("name"), show_match.get("englishName")]:
        if cand and cand.strip() and cand.strip() not in candidate_titles:
            candidate_titles.append(cand.strip())
            
    # Add safe prefix variants only if they preserve the specific season / subtitle
    for cand in list(candidate_titles):
        if " - " in cand:
            pref = cand.split(" - ")[0].strip()
            if pref and pref not in candidate_titles:
                if not has_specific_season or any(w in pref.lower() for w in q_subs):
                    candidate_titles.append(pref)
        if ":" in cand:
            pref = cand.split(":")[0].strip()
            # Do NOT strip to bare franchise root if target is a specific sequel season/part!
            if not has_specific_season:
                if pref and pref not in candidate_titles:
                    candidate_titles.append(pref)

    for cand in candidate_titles:
        hi_eps = fetch_hianime_episodes_list(cand)
        if hi_eps and len(hi_eps) > 0:
            break

    if hi_eps and len(hi_eps) > 0:
        return {
            "success": True,
            "data": {
                "type": "episodes",
                "anime": {
                    "id": show_match.get("id"),
                    "title": show_match.get("title"),
                    "year": show_match.get("year"),
                    "episodes": len(hi_eps)
                },
                "episodes": hi_eps
            }
        }

    # If unreleased or 0 available episodes in catalog, do not fabricate fake episodes
    raw_ep_count = show_match.get("episodes")
    is_unreleased = (show_match.get("status") or "").upper() in ("NOT_YET_RELEASED", "UPCOMING")
    if is_unreleased or raw_ep_count == 0:
        return {
            "success": True,
            "data": {
                "type": "episodes",
                "anime": {
                    "id": show_match.get("id"),
                    "title": show_match.get("title"),
                    "year": show_match.get("year"),
                    "episodes": 0
                },
                "episodes": []
            }
        }

    total_episodes = raw_ep_count or 12
    episodes = [
        {
            "id": f"yorumi:{show_match.get('id')}-ep-{i}",
            "session": f"yorumi:{show_match.get('id')}-ep-{i}",
            "episodeNumber": i
        }
        for i in range(1, total_episodes + 1)
    ]

    return {
        "success": True,
        "data": {
            "type": "episodes",
            "anime": {
                "id": show_match.get("id"),
                "title": show_match.get("title"),
                "year": show_match.get("year"),
                "episodes": total_episodes
            },
            "episodes": episodes
        }
    }


def fetch_anineko_streams(title: str, episode: int, audio: str = "sub") -> List[Dict[str, Any]]:
    try:
        clean_t = clean_title_for_hianime(title)
        if not clean_t:
            return []
        search_url = f"{ANINEKO_BASE}/browser?keyword={urllib.parse.quote(clean_t)}"
        req = urllib.request.Request(search_url, headers={"User-Agent": UA})
        with _safe_urlopen(req, timeout=10) as resp:
            search_html = resp.read().decode("utf-8", errors="replace")

        results = []
        for m in re.finditer(r'<a\b[^>]*class=["\'][^"\']*nv-anime-thumb[^"\']*["\'][^>]*>[\s\S]*?</a>', search_html, re.IGNORECASE):
            tag_m = re.search(r'<a\b[^>]*>', m.group(0), re.IGNORECASE)
            tag = tag_m.group(0) if tag_m else ""
            href_m = re.search(r'href=["\']([^"\']+)["\']', tag, re.IGNORECASE)
            if not href_m:
                continue
            slug_m = re.search(r'/watch/([^/?#]+)', href_m.group(1))
            if not slug_m:
                continue
            slug = slug_m.group(1)
            title_m = re.search(r'<(?:h3|[^>]+class=["\'][^"\']*nv-anime-title[^"\']*["\'][^>]*)>([\s\S]*?)</(?:h3|[^>]+)>', m.group(0), re.IGNORECASE)
            r_title = html.unescape(re.sub(r'<[^>]*>', '', title_m.group(1)).strip()) if title_m else slug.replace('-', ' ')
            results.append({"slug": slug, "text": r_title})

        valid_results = [r for r in results if _is_valid_title_match(clean_t, r["text"], r["slug"])]
        if not valid_results:
            return []

        expected = re.sub(r'[^a-z0-9]+', '-', clean_t.lower()).strip('-')
        expected_no_the = re.sub(r'^the-', '', expected)
        lower_q = clean_t.lower()
        asks_movie = bool(re.search(r'\bmovie\b', lower_q))
        asks_ona = bool(re.search(r'\bona\b', lower_q))
        asks_ova = bool(re.search(r'\bova\b', lower_q))
        asks_special = bool(re.search(r'\bspecial\b', lower_q))
        best_slug = valid_results[0]["slug"]
        best_score = -999999
        q_info = parse_season_and_part(clean_t)
        q_subs = extract_subtitle_keywords(clean_t)

        for r in valid_results:
            score = 0
            slug = r["slug"].lower()
            slug_words = slug.replace("-", " ")
            slug_no_the = re.sub(r'^the-', '', slug)
            t = r["text"].lower()
            combined = t + " " + slug_words
            c_info = parse_season_and_part(combined)

            if slug == expected or slug_no_the == expected_no_the:
                score += 2500
            elif t == lower_q:
                score += 2000
            elif slug.startswith(expected) or expected.startswith(slug) or slug_no_the.startswith(expected_no_the):
                score += 1200
            elif lower_q in t or t in lower_q:
                score += 800

            if q_info["season"] and c_info["season"]:
                score += 1500 if q_info["season"] == c_info["season"] else -4000
            elif q_info["season"] and q_info["season"] > 1 and c_info["season"] == 1:
                score -= 4000

            if q_info["part"] and c_info["part"]:
                score += 1500 if q_info["part"] == c_info["part"] else -4000

            if q_subs and (set(q_subs) & set(_clean_words(combined))):
                score += 800

            if re.search(r'\b(tv|cc)\b', t):
                score += 300
            if not asks_movie and re.search(r'\bmovie\b', combined):
                score -= 700
            if not asks_ona and re.search(r'\bona\b', combined):
                score -= 600
            if not asks_ova and re.search(r'\bova\b', combined):
                score -= 600
            if not asks_special and re.search(r'\bspecial\b', combined):
                score -= 600

            if score > best_score:
                best_score = score
                best_slug = r["slug"]

        ep_slug = f"ep-{episode}"
        watch_url = f"{ANINEKO_BASE}/watch/{best_slug}/{ep_slug}"
        watch_req = urllib.request.Request(watch_url, headers={
            "User-Agent": UA,
            "Referer": f"{ANINEKO_BASE}/watch/{best_slug}"
        })
        with _safe_urlopen(watch_req, timeout=10) as wresp:
            watch_html = wresp.read().decode("utf-8", errors="replace")

        by_audio: Dict[str, List[str]] = {"sub": [], "dub": []}
        for panel in re.finditer(r'<div\b[^>]*class=["\'][^"\']*nv-server-grid[^"\']*["\'][^>]*data-id=["\']([^"\']+)["\'][^>]*>([\s\S]*?)(?=<div\b[^>]*class=["\'][^"\']*nv-server-grid|$)', watch_html, re.IGNORECASE):
            raw_audio = panel.group(1).lower()
            panel_audio = "dub" if "dub" in raw_audio else "sub"
            for btn in re.finditer(r'data-video=["\']([^"\']+)["\']', panel.group(2), re.IGNORECASE):
                by_audio[panel_audio].append(html.unescape(btn.group(1)))

        pref_audio = "dub" if (audio or "").lower() == "dub" else "sub"
        if by_audio.get(pref_audio):
            embeds = by_audio[pref_audio]
            actual_audio = pref_audio
        elif by_audio.get("sub"):
            embeds = by_audio["sub"]
            actual_audio = "sub"
        else:
            embeds = by_audio.get("dub") or []
            actual_audio = "dub"
        streams = []

        for i, embed in enumerate(embeds):
            try:
                embed_req = urllib.request.Request(embed, headers={
                    "User-Agent": UA,
                    "Referer": f"{ANINEKO_BASE}/"
                })
                with _safe_urlopen(embed_req, timeout=10) as eresp:
                    embed_html = eresp.read().decode("utf-8", errors="replace")

                patterns = [
                    r'const\s+src\s*=\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
                    r'file\s*:\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
                    r'["\'](https?://[^"\']+/master\.m3u8[^"\']*)["\']',
                    r'["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
                ]
                for p in patterns:
                    m = re.search(p, embed_html, re.IGNORECASE)
                    if m:
                        hls_url = html.unescape(m.group(1))
                        parsed_origin = urllib.parse.urlparse(embed)
                        origin = f"{parsed_origin.scheme}://{parsed_origin.netloc}/"
                        streams.append({
                            "provider": "anineko",
                            "server": f"Server {i+1}",
                            "url": hls_url,
                            "directUrl": hls_url,
                            "quality": "Auto",
                            "audio": actual_audio,
                            "isHls": True,
                            "referer": origin
                        })
                        break
            except Exception:
                continue

        return streams
    except Exception as e:
        _log(f"AniNeko stream fetch error: {e}")
        return []


def fetch_anidb_stream(title: str, episode: int = 1, audio: str = "sub") -> Optional[Dict[str, Any]]:
    try:
        clean_t = clean_title_for_hianime(title)
        if not clean_t:
            return None
        q = urllib.parse.quote(clean_t)
        search_url = f"https://anidb.app/search/suggestions?q={q}"
        req = urllib.request.Request(search_url, headers={"User-Agent": UA, "Referer": "https://anidb.app/"})
        with _safe_urlopen(req, timeout=8) as r:
            page = r.read().decode("utf-8", errors="replace")

        matches = re.findall(r'anime/([a-z0-9-]+)-(\d+)', page, re.IGNORECASE)
        if not matches:
            return None

        valid_matches = [(slug, aid) for slug, aid in matches if _is_valid_title_match(clean_t, slug.replace("-", " "), slug)]
        if not valid_matches:
            return None

        q_info = parse_season_and_part(clean_t)
        q_sub = extract_subtitle_keywords(clean_t)
        best_id = None
        best_score = -999999
        clean_target = clean_search_query(clean_t)

        for slug, aid in valid_matches:
            t_cand = slug.replace("-", " ")
            c_info = parse_season_and_part(t_cand)
            score = _title_similarity(clean_target, t_cand) * 100.0

            if q_info["season"] and c_info["season"]:
                score += 500 if q_info["season"] == c_info["season"] else -2000
            elif q_info["season"] and q_info["season"] > 1 and c_info["season"] == 1:
                score -= 2000

            if q_info["part"] and c_info["part"]:
                score += 500 if q_info["part"] == c_info["part"] else -2000

            if q_sub and (set(q_sub) & set(_clean_words(t_cand))):
                score += 300

            if score > best_score:
                best_score = score
                best_id = aid

        anime_id = best_id
        if not anime_id:
            return None
        ep_url = f"https://anidb.app/api/frontend/anime/{anime_id}/episodes"
        req_ep = urllib.request.Request(ep_url, headers={"User-Agent": UA, "Referer": "https://anidb.app/"})
        with _safe_urlopen(req_ep, timeout=8) as r:
            ep_data = json.loads(r.read().decode("utf-8", errors="replace"))

        ep_list = ep_data if isinstance(ep_data, list) else (ep_data.get("episodes") or ep_data.get("data") or [])
        target_ep = None
        for e in ep_list:
            if str(e.get("number")) == str(episode):
                target_ep = e
                break

        if not target_ep:
            try:
                ep_int = int(episode)
                if 1 <= ep_int <= len(ep_list):
                    target_ep = ep_list[ep_int - 1]
            except Exception:
                pass

        if not target_ep:
            return None

        ep_id = target_ep.get("id")
        lang_url = f"https://anidb.app/api/frontend/episode/{ep_id}/languages"
        req_lang = urllib.request.Request(lang_url, headers={"User-Agent": UA, "Referer": "https://anidb.app/"})
        with _safe_urlopen(req_lang, timeout=8) as r:
            lang_data = json.loads(r.read().decode("utf-8", errors="replace"))

        lang_list = lang_data if isinstance(lang_data, list) else (lang_data.get("languages") or lang_data.get("data") or [])
        pref_audio = "dub" if (audio or "").lower() == "dub" else "sub"
        pref = "eng" if pref_audio == "dub" else "jpn"
        target_lang = next((l for l in lang_list if l.get("code") == pref), (lang_list[0] if lang_list else None))
        if not target_lang or not target_lang.get("embed_url"):
            return None
        actual_audio = "dub" if target_lang.get("code") == "eng" else "sub"

        embed_u = target_lang["embed_url"]
        req_embed = urllib.request.Request(embed_u, headers={"User-Agent": UA, "Referer": "https://anidb.app/"})
        with _safe_urlopen(req_embed, timeout=8) as r:
            embed_page = r.read().decode("utf-8", errors="replace")

        m3u8_m = re.search(r'file:\s*[\'"]([^\'"]+)[\'"]', embed_page)
        if m3u8_m:
            stream_url = m3u8_m.group(1)
            return {
                "provider": "anidb",
                "server": "AniDB Server",
                "url": stream_url,
                "directUrl": stream_url,
                "quality": "1080p",
                "audio": actual_audio,
                "isHls": True,
                "referer": "https://anidb.app/"
            }
    except Exception as e:
        _log(f"AniDB fetch error: {type(e).__name__}: {e}")
        return None
    return None


def _stream_envelope(title: str, episode: Any, stream: Dict[str, Any]) -> Dict[str, Any]:
    ep_obj: Dict[str, Any] = {
        "episodeNumber": episode,
        "stream": stream,
        "url": stream["url"],
    }
    if "subtitles" in stream:
        ep_obj["subtitles"] = stream.get("subtitles", [])
    return {
        "success": True,
        "data": {
            "type": "streams",
            "anime": {"title": title},
            "episodes": [ep_obj],
        },
    }


def get_stream(title: str, episode: int = 1, audio: str = "sub") -> Dict[str, Any]:
    # Fix 9: Hard 40-second deadline — without this, the waterfall can run for 90-300+ seconds,
    # holding the browser's fetch open and keeping the loading spinner stuck forever.
    _deadline = time.time() + 40

    def _timed_out() -> bool:
        return time.time() > _deadline

    # 1. Check HiAnime Primary Engine (Fast, High Quality, Active)
    if not _timed_out():
        hi_stream = fetch_hianime_stream(title, episode, audio)
        if hi_stream:
            return _stream_envelope(title, episode, hi_stream)

    # 1b. Try title prefix with HiAnime only if safe
    q_info = parse_season_and_part(title)
    q_subs = extract_subtitle_keywords(title)
    has_specific_season = (q_info["season"] and q_info["season"] > 1) or (q_info["part"] and q_info["part"] > 1) or bool(q_subs)

    if not _timed_out() and (":" in title or " - " in title):
        prefix = None
        if " - " in title:
            cand_pref = title.split(" - ")[0].strip()
            if not has_specific_season or any(w in cand_pref.lower() for w in q_subs):
                prefix = cand_pref
        elif ":" in title and not has_specific_season:
            prefix = title.split(":")[0].strip()

        if prefix and prefix.lower() != title.lower():
            hi_stream = fetch_hianime_stream(prefix, episode, audio)
            if hi_stream:
                return _stream_envelope(title, episode, hi_stream)

    # 1c. Try alternate catalog titles with HiAnime
    if not _timed_out():
        search_res = search_anime(title)
        results = search_res.get("data", {}).get("results", [])
        if results:
            for item in results[:3]:
                if _timed_out():
                    break
                for alt_name in [item.get("name"), item.get("englishName"), item.get("title")]:
                    if _timed_out():
                        break
                    if alt_name and alt_name.lower() != title.lower():
                        # Ensure alternate name matches season/part requirements
                        alt_info = parse_season_and_part(alt_name)
                        if q_info["season"] and alt_info["season"] and q_info["season"] != alt_info["season"]:
                            continue
                        if q_info["part"] and alt_info["part"] and q_info["part"] != alt_info["part"]:
                            continue
                        hi_stream = fetch_hianime_stream(alt_name, episode, audio)
                        if hi_stream:
                            return _stream_envelope(title, episode, hi_stream)

    # 2. Check AniDB Fallback
    anidb_stream = None
    if not _timed_out():
        anidb_stream = fetch_anidb_stream(title, episode, audio)
    if anidb_stream:
        return _stream_envelope(title, episode, anidb_stream)

    # 3. Check AniNeko Fallback
    streams = []
    if not _timed_out():
        streams = fetch_anineko_streams(title, episode, audio)
    if not streams and ":" in title and not _timed_out() and not has_specific_season:
        prefix = title.split(":")[0].strip()
        if prefix:
            anidb_stream = fetch_anidb_stream(prefix, episode, audio)
            if anidb_stream:
                streams = [anidb_stream]
            elif not _timed_out():
                streams = fetch_anineko_streams(prefix, episode, audio)

    if not streams and " - " in title and not _timed_out():
        prefix = title.split(" - ")[0].strip()
        if prefix and (not has_specific_season or any(w in prefix.lower() for w in q_subs)):
            anidb_stream = fetch_anidb_stream(prefix, episode, audio)
            if anidb_stream:
                streams = [anidb_stream]
            elif not _timed_out():
                streams = fetch_anineko_streams(prefix, episode, audio)

    if streams:
        return _stream_envelope(title, episode, streams[0])

    if _timed_out():
        return {
            "success": False,
            "error": f"Stream resolution timed out for episode {episode}. Please try again."
        }

    return {
        "success": False,
        "error": f"No playable stream found for episode {episode} ({title})"
    }


def fetch_allanime_show_art(show_id: str) -> Dict[str, Any]:
    """Fetch poster/banner for a show directly from the AllAnime API."""
    show_id = (show_id or "").strip().replace("allanime:", "")
    if not show_id:
        return {}

    try:
        gql = """
        query ($search: SearchInput, $limit: Int, $page: Int, $translationType: VaildTranslationTypeEnumType, $countryOrigin: VaildCountryOriginEnumType) {
          shows(search: $search, limit: $limit, page: $page, translationType: $translationType, countryOrigin: $countryOrigin) {
            edges { _id thumbnail banner englishName name }
          }
        }
        """
        req_data = json.dumps({
            "query": gql,
            "variables": {
                "search": {"showIds": [show_id], "allowAdult": False, "allowUnknown": False},
                "limit": 1,
                "page": 1,
                "translationType": "sub",
                "countryOrigin": "ALL",
            },
        }).encode("utf-8")
        req = urllib.request.Request(
            ALLANIME_API_URL,
            data=req_data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": UA,
                "Origin": ALLANIME_REFERER,
            },
        )
        with _safe_urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            edges = data.get("data", {}).get("shows", {}).get("edges") or []
            if not edges:
                return {}
            edge = edges[0]
            raw_thumb = edge.get("thumbnail")
            poster = raw_thumb if (raw_thumb and str(raw_thumb).startswith("http")) else None
            return {
                "poster": poster,
                "banner": edge.get("banner"),
                "title": edge.get("englishName") or edge.get("name"),
            }
    except Exception as e:
        _log(f"AllAnime API error for showId {show_id}: {e}")
        return {}


def fetch_jikan_show_art(title: str) -> Dict[str, Any]:
    """Fetch poster/banner for a show from Jikan API (MyAnimeList wrapper)."""
    if not title:
        return {}

    try:
        search_url = f"https://api.jikan.moe/v4/anime?q={urllib.parse.quote(title)}&limit=1"
        req = urllib.request.Request(search_url, headers={"User-Agent": UA})
        with _safe_urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            results = data.get("data", [])
            if not results:
                return {}
            anime = results[0]
            images = anime.get("images", {})
            jpg = images.get("jpg", {})
            webp = images.get("webp", {})
            return {
                "poster": webp.get("large_image_url") or webp.get("image_url") or jpg.get("large_image_url") or jpg.get("image_url"),
                "banner": None,
                "title": anime.get("title") or anime.get("name"),
            }
    except Exception as e:
        _log(f"Jikan API error for title {title}: {e}")
        return {}


def _anilist_gql_post(query: str, variables: Optional[Dict[str, Any]] = None, timeout: float = 10.0) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    req = urllib.request.Request(
        "https://graphql.anilist.co",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": UA},
    )
    with _safe_urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _tmdb_search_tv(title: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
    api_key = _get_tmdb_api_key()
    if not api_key or not title:
        return None
    search_url = f"https://api.themoviedb.org/3/search/tv?api_key={urllib.parse.quote(api_key)}&query={urllib.parse.quote(title)}"
    req = urllib.request.Request(search_url, headers={"User-Agent": UA})
    with _safe_urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
        results = data.get("results", [])
        return results[0] if results else None


def fetch_anilist_show_art(title: str) -> Dict[str, Any]:
    """Fetch poster/banner for a show from AniList API."""
    if not title:
        return {}

    try:
        ani_query = """
        query ($search: String) {
          Media(search: $search, type: ANIME) {
            id
            coverImage { extraLarge large medium }
            bannerImage
            title { romaji english userPreferred }
          }
        }
        """
        data = _anilist_gql_post(ani_query, {"search": title}, timeout=12)
        media = data.get("data", {}).get("Media")
        if not media:
            return {}
        cover = media.get("coverImage") or {}
        title_data = media.get("title") or {}
        return {
            "poster": cover.get("extraLarge") or cover.get("large") or cover.get("medium"),
            "banner": media.get("bannerImage"),
            "title": title_data.get("english") or title_data.get("userPreferred") or title_data.get("romaji"),
        }
    except Exception as e:
        _log(f"AniList API error for title {title}: {e}")
        return {}


def fetch_tmdb_show_art(title: str) -> Dict[str, Any]:
    """Fetch poster/banner for a show from TMDB API (requires TMDB_API_KEY env or images.tmdb_api_key config)."""
    if not title:
        return {}
    try:
        show = _tmdb_search_tv(title, timeout=12)
        if not show:
            return {}
        poster_path = show.get("poster_path")
        backdrop_path = show.get("backdrop_path")
        if not poster_path:
            return {}
        return {
            "poster": f"https://image.tmdb.org/t/p/w500{poster_path}",
            "banner": f"https://image.tmdb.org/t/p/original{backdrop_path}" if backdrop_path else None,
            "title": show.get("name") or show.get("original_name"),
        }
    except Exception as e:
        _log(f"TMDB API error for title {title}: {e}")
        return {}


def _map_anilist_rec(rec: Dict[str, Any]) -> Dict[str, Any]:
    t = rec.get("title") or {}
    display_title = t.get("english") or t.get("userPreferred") or t.get("romaji") or "Unknown"
    cover = rec.get("coverImage") or {}
    return {
        "id": f"anilist-{rec['id']}",
        "title": display_title,
        "year": rec.get("seasonYear"),
        "episodes": rec.get("episodes"),
        "score": rec.get("averageScore"),
        "genres": rec.get("genres") or [],
        "format": rec.get("format"),
        "poster": cover.get("extraLarge") or cover.get("large"),
        "recommended": True,
    }


def fetch_anilist_recommendations(seed_titles: List[str]) -> List[Dict[str, Any]]:
    """Fetch anime recommendations from AniList based on seed titles (watch history) or trending anime."""
    seen_ids = set()
    results: List[Dict[str, Any]] = []

    clean_seeds = [t.strip() for t in seed_titles if t.strip()]

    if clean_seeds:
        ani_query = """
        query ($search: String) {
          Media(search: $search, type: ANIME, sort: SEARCH_MATCH) {
            id
            recommendations(page: 1, perPage: 8, sort: RATING_DESC) {
              nodes {
                mediaRecommendation {
                  id
                  title { romaji english userPreferred }
                  coverImage { large extraLarge }
                  averageScore
                  seasonYear
                  episodes
                  genres
                  format
                }
              }
            }
          }
        }
        """
        for title in clean_seeds:
            try:
                data = _anilist_gql_post(ani_query, {"search": title}, timeout=5)
                media = data.get("data", {}).get("Media")
                if not media:
                    continue
                for node in media.get("recommendations", {}).get("nodes", []):
                    rec = node.get("mediaRecommendation")
                    if not rec or rec.get("id") in seen_ids:
                        continue
                    seen_ids.add(rec["id"])
                    results.append(_map_anilist_rec(rec))
            except Exception:
                continue

    if len(results) < 6:
        trending_query = """
        query {
          Page(page: 1, perPage: 18) {
            media(sort: TRENDING_DESC, type: ANIME, isAdult: false) {
              id
              title { romaji english userPreferred }
              coverImage { large extraLarge }
              averageScore
              seasonYear
              episodes
              genres
              format
            }
          }
        }
        """
        try:
            data = _anilist_gql_post(trending_query, timeout=5)
            for rec in data.get("data", {}).get("Page", {}).get("media", []):
                if not rec or rec.get("id") in seen_ids:
                    continue
                seen_ids.add(rec["id"])
                results.append(_map_anilist_rec(rec))
        except Exception:
            pass

    return results[:24]


class ErumiHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(web_dir()), **kwargs)

    def _cors_origin(self) -> Optional[str]:
        origin = self.headers.get("Origin", "")
        if not origin:
            return None
        return origin if _is_allowed_origin(origin) else None

    def _send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_cors_headers(self):
        allowed = self._cors_origin()
        if allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Erumi-Sync-Code")

    def list_directory(self, path):
        # Disable directory listings for security
        self.send_error(404, "Not Found")
        return None

    def log_message(self, format, *args):
        try:
            path = getattr(self, "path", "")
            if "/api/proxy" not in path and sys.stdout is not None:
                sys.stdout.write(f"[{self.log_date_time_string()}] {self.command} {path}\n")
                sys.stdout.flush()
        except Exception:
            pass

    def end_headers(self):
        path = getattr(self, "path", "")
        self._send_security_headers()
        if path.startswith("/api/") or "/api/" in path:
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        super().end_headers()

    def send_json(self, data: Any, status: int = 200):
        body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_cors_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            pass

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "")
        if origin and not _is_allowed_origin(origin):
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_POST(self):
        origin = self.headers.get("Origin", "")
        if origin and not _is_allowed_origin(origin):
            self.send_json({"error": "Forbidden origin"}, status=403)
            return

        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path

        try:
            content_len = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json({"error": "Invalid Content-Length header"}, status=400)
            return
        max_body = 10 * 1024 * 1024 if path == "/api/sync" else (5 * 1024 * 1024 if path == "/api/user-data" else 1024 * 1024)
        if content_len < 0 or content_len > max_body:
            self.send_json({"error": "Invalid or oversized request body"}, status=413 if content_len > 0 else 400)
            return

        post_data = self.rfile.read(content_len) if content_len > 0 else b"{}"

        try:
            body_json = json.loads(post_data.decode("utf-8")) if post_data else {}
        except Exception:
            self.send_json({"error": "Invalid JSON body"}, status=400)
            return

        if path == "/api/sync/regenerate-code":
            client_ip = self.client_address[0] if self.client_address else ""
            if not _is_loopback_client(client_ip):
                self.send_json({"success": False, "error": "Local access only"}, status=403)
                return
            code = _regenerate_sync_pairing_code()
            self.send_json({"success": True, "pairingCode": code})
            return

        if path == "/api/sync":
            client_ip = self.client_address[0] if self.client_address else ""
            if client_ip and not _is_lan_or_local_ip(client_ip):
                self.send_json({"success": False, "error": "Sync is limited to local network devices"}, status=403)
                return
            if not isinstance(body_json, dict):
                self.send_json({"success": False, "error": "Expected JSON object"}, status=400)
                return
            cfg = load_config()
            if not cfg.get("sync", {}).get("enabled", True):
                self.send_json({"success": False, "error": "Desktop sync is disabled"}, status=403)
                return
            provided_code = self.headers.get("X-Erumi-Sync-Code") or body_json.get("pairingCode") or ""
            if not _verify_sync_code(provided_code):
                self.send_json({"success": False, "error": "Invalid pairing code"}, status=401)
                return
            try:
                result = _merge_sync_payload(body_json)
                self.send_json(result)
            except Exception as e:
                _log(f"Sync merge failed: {e}")
                self.send_json({"success": False, "error": f"Sync failed: {e}"}, status=500)
            return

        if path == "/api/user-data":
            if not isinstance(body_json, dict):
                self.send_json({"success": False, "error": "Expected JSON object"}, status=400)
                return
            updated = save_user_data(body_json)
            self.send_json({"success": True, "data": updated})
            return

        if path == "/api/settings":
            current_cfg = load_config()
            if isinstance(body_json, dict) and body_json:
                for section, values in body_json.items():
                    if section not in DEFAULT_CONFIG or not isinstance(values, dict):
                        continue
                    for k, v in values.items():
                        if _validate_config_update(section, k, v):
                            current_cfg[section][k] = v
                save_config(current_cfg)
            self.send_json({"success": True, "config": current_cfg})
            return

        if path == "/api/cache/clear":
            with _CACHE_LOCK:
                CLI_CACHE.clear()
            with _HIANIME_LOCK:
                _HIANIME_EP_CACHE.clear()
            if manga_scraper is not None and hasattr(manga_scraper, "clear_manga_cache"):
                manga_scraper.clear_manga_cache()
            self.send_json({"success": True, "message": "In-memory cache cleared successfully", "entries": 0})
            return

        self.send_json({"error": "Not Found"}, status=404)

    def _resolve_target_title(self, title: str, mode: str, index: int) -> str:
        if title or index < 1:
            return title
        if mode == "latest":
            l_res = get_latest_anime(18)
            items = l_res.get("data", {}).get("results", [])
            if items and 1 <= index <= len(items):
                return items[index - 1].get("title", "")
        elif mode == "popular":
            p_res = get_popular_anime(40)
            items = p_res.get("data", {}).get("results", [])
            if items and 1 <= index <= len(items):
                return items[index - 1].get("title", "")
        return ""

    @staticmethod
    def _parse_episode_param(episode_str: str):
        try:
            ep_f = float(episode_str) if episode_str else 1.0
            if not math.isfinite(ep_f) or ep_f < 0:
                return 1
            return int(ep_f) if ep_f == int(ep_f) else ep_f
        except (ValueError, TypeError, OverflowError):
            return 1

    def do_GET(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query = urllib.parse.parse_qs(parsed_url.query)

        # ── Stream Diagnostic Endpoint (only enabled when ERUMI_DEBUG=1) ──
        if path == "/api/debug-stream":
            if os.environ.get("ERUMI_DEBUG") != "1":
                self.send_json({"error": "Debug endpoint disabled"}, status=404)
                return
            title = query.get("query", [""])[0].strip()
            if not title:
                self.send_json({"error": "Missing 'query' parameter"}, status=400)
                return
            episode = self._parse_episode_param(query.get("episode", ["1"])[0].strip())
            audio = query.get("audio", ["sub"])[0].strip() or "sub"

            report: Dict[str, Any] = {
                "query": title,
                "episode": episode,
                "audio": audio,
                "hianime": {},
                "anidb": {},
                "anineko": {},
                "resolved": False,
                "stream_url": None,
                "proxy_test": {},
            }

            try:
                hi_stream = fetch_hianime_stream(title, episode, audio)
                report["hianime"] = {"success": bool(hi_stream), "url": hi_stream["url"] if hi_stream else None}
            except Exception as e:
                report["hianime"] = {"success": False, "error": f"{type(e).__name__}: {e}"}

            try:
                ad_stream = fetch_anidb_stream(title, episode, audio)
                report["anidb"] = {"success": bool(ad_stream), "url": ad_stream["url"] if ad_stream else None}
            except Exception as e:
                report["anidb"] = {"success": False, "error": f"{type(e).__name__}: {e}"}

            try:
                nk_streams = fetch_anineko_streams(title, episode, audio)
                report["anineko"] = {
                    "success": bool(nk_streams),
                    "count": len(nk_streams),
                    "first_url": nk_streams[0]["url"] if nk_streams else None
                }
            except Exception as e:
                report["anineko"] = {"success": False, "error": f"{type(e).__name__}: {e}"}

            self.send_json(report)
            return

        # ── LAN Sync Info & Local Config Endpoints ──
        if path == "/api/sync/info":
            cfg = load_config()
            sync_cfg = cfg.get("sync", {})
            ud = load_user_data()
            self.send_json({
                "success": True,
                "app": "ErumiDesktop",
                "version": SERVER_VERSION,
                "syncVersion": 1,
                "enabled": bool(sync_cfg.get("enabled", True)),
                "requirePairingCode": bool(sync_cfg.get("require_pairing_code", True)),
                "lastSyncAt": int(ud.get("last_sync_at", 0) or 0),
                "lastSyncDevice": str(ud.get("last_sync_device", "") or ""),
                "serverTime": int(time.time() * 1000),
            })
            return

        if path == "/api/sync/config":
            client_ip = self.client_address[0] if self.client_address else ""
            if not _is_loopback_client(client_ip):
                self.send_json({"success": False, "error": "Local access only"}, status=403)
                return
            cfg = load_config()
            sync_cfg = cfg.get("sync", {})
            ud = load_user_data()
            self.send_json({
                "success": True,
                "enabled": bool(sync_cfg.get("enabled", True)),
                "requirePairingCode": bool(sync_cfg.get("require_pairing_code", True)),
                "pairingCode": _ensure_sync_pairing_code(),
                "lastSyncAt": int(ud.get("last_sync_at", 0) or 0),
                "lastSyncDevice": str(ud.get("last_sync_device", "") or ""),
            })
            return

        # ── Persistent User Data Endpoint (Library, Anime & Manga History) ──
        if path == "/api/user-data":
            self.send_json({"success": True, "data": load_user_data()})
            return

        # ── Settings Endpoint ──
        if path == "/api/settings":
            cfg = load_config()
            with _CACHE_LOCK:
                cache_count = len(CLI_CACHE)
            self.send_json({
                "success": True,
                "config": cfg,
                "stats": {
                    "version": SERVER_VERSION,
                    "cli_cache_entries": cache_count,
                    "mpv_available": bool(resolve_mpv_path()),
                    "local_ip": get_local_ip(),
                    "port": CURRENT_PORT,
                    "web_dir": str(web_dir()),
                }
            })
            return

        # ── Network Info Endpoint ──
        if path == "/api/network-info":
            local_ip = get_local_ip()
            url = f"http://{local_ip}:{CURRENT_PORT}"
            self.send_json({
                "local_ip": local_ip,
                "port": CURRENT_PORT,
                "url": url,
                "qr_code_url": ""  # Avoid leaking LAN IP to third-party QR services
            })
            return

        # ── HLS & CORS Proxy Endpoint ──
        if path == "/api/proxy":
            target_url = query.get("url", [""])[0].strip()
            referer = query.get("referer", [""])[0].strip() or default_referer_for(target_url)
            if not target_url:
                self.send_json({"error": "Missing 'url' parameter"}, status=400)
                return

            if not is_trusted_url(target_url):
                self.send_json({"error": "Forbidden: Destination domain is not trusted"}, status=403)
                return

            # Strip CR/LF from referer to prevent header injection
            referer = referer.replace("\r", "").replace("\n", "")
            try:
                parsed = urllib.parse.urlparse(referer)
                origin = f"{parsed.scheme}://{parsed.netloc}" if (parsed.scheme and parsed.netloc) else ""
            except Exception:
                origin = ""

            proxy_headers = {
                "User-Agent": UA,
                "Referer": referer,
                "Accept": "*/*",
            }
            if origin:
                proxy_headers["Origin"] = origin

            client_range = self.headers.get("Range", "")
            if client_range:
                proxy_headers["Range"] = client_range

            req = urllib.request.Request(target_url, headers=proxy_headers)

            headers_sent = False
            try:
                with _safe_urlopen(req, timeout=60) as resp:
                    content_type = resp.headers.get("Content-Type", "")
                    target_path = urllib.parse.urlparse(target_url).path.lower()

                    is_playlist = (
                        "mpegurl" in content_type.lower()
                        or "m3u8" in content_type.lower()
                        or target_path.endswith(".m3u8")
                    )

                    if is_playlist:
                        max_playlist = 5 * 1024 * 1024  # 5 MB safety cap
                        body = resp.read(max_playlist + 1)
                        if len(body) > max_playlist:
                            self.send_json({"error": "Playlist too large"}, status=502)
                            return
                        try:
                            text = body.decode("utf-8", errors="replace")
                            rewritten_text = rewrite_m3u8(text, target_url, referer)
                            out_bytes = rewritten_text.encode("utf-8")
                        except Exception as m3u8_err:
                            _log(f"M3U8 rewrite error for {target_url}: {m3u8_err}")
                            self.send_json({"error": f"M3U8 rewrite failed: {m3u8_err}"}, status=500)
                            return

                        headers_sent = True
                        self.send_response(200)
                        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                        self.send_header("Content-Length", str(len(out_bytes)))
                        self._send_cors_headers()
                        self.end_headers()
                        try:
                            self.wfile.write(out_bytes)
                        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                            pass
                        return

                    # Binary stream segment (.ts video) or subtitle track (.vtt)
                    ct = content_type or "video/mp2t"
                    if target_path.endswith(".vtt") or "text/vtt" in ct.lower():
                        ct = "text/vtt; charset=utf-8"

                    # Memory-efficient chunked streaming with on-the-fly disguise header stripping
                    first_chunk = resp.read(64 * 1024)
                    stripped_chunk = strip_disguise_header(first_chunk)
                    diff = len(first_chunk) - len(stripped_chunk)
                    if diff > 0 and "image/png" in ct.lower():
                        ct = "video/mp2t"

                    content_length = resp.headers.get("Content-Length")
                    upstream_status = resp.status

                    headers_sent = True
                    self.send_response(upstream_status)
                    self.send_header("Content-Type", ct)
                    if content_length:
                        try:
                            adjusted_length = max(0, int(content_length) - diff)
                            self.send_header("Content-Length", str(adjusted_length))
                        except ValueError:
                            pass
                    # Only forward Content-Range when bytes were not stripped (otherwise range offsets mismatch)
                    content_range = resp.headers.get("Content-Range", "")
                    if content_range and diff == 0:
                        self.send_header("Content-Range", content_range)
                    self._send_cors_headers()
                    self.end_headers()

                    try:
                        if stripped_chunk:
                            self.wfile.write(stripped_chunk)
                            self.wfile.flush()
                        while True:
                            chunk = resp.read(64 * 1024)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                        pass
            except Exception as e:
                if not headers_sent:
                    self.send_json({"error": f"Proxy fetch failed: {e}"}, status=502)
            return

        # ── API Routes ──
        if path == "/api/status":
            mpv_path = resolve_mpv_path()
            local_ip = get_local_ip()
            self.send_json({
                "status": "ok",
                "version": SERVER_VERSION,
                "cli_ready": True,
                "mpv_available": bool(mpv_path),
                "mpv_path": mpv_path,
                "local_ip": local_ip,
                "lan_url": f"http://{local_ip}:{CURRENT_PORT}",
            })
            return

        if path == "/api/poster":
            show_id = query.get("showId", query.get("session", [""]))[0].strip()
            show_id = show_id.replace("allanime:", "")
            title = query.get("title", [""])[0].strip()

            if not show_id and not title:
                self.send_json({"error": "Missing 'showId' or 'title' query parameter"}, status=400)
                return

            cache_key = ("poster", show_id if show_id else title)
            cached = get_cached_cli_output(cache_key, _cache_ttl("metadata", 43200))
            if cached:
                self.send_json(cached)
                return

            config = get_cached_config()
            image_config = config.get("images", {})
            sources = image_config.get("sources", ["allanime", "anilist", "jikan"])
            fallback_enabled = image_config.get("fallback_enabled", True)

            art: Dict[str, Any] = {}
            attempted = False

            for source in sources:
                if source == "allanime" and show_id:
                    attempted = True
                    try:
                        art = fetch_allanime_show_art(show_id)
                        if art.get("poster"):
                            art["source"] = "allanime"
                            break
                    except Exception:
                        pass
                elif source == "anilist" and title:
                    attempted = True
                    try:
                        anilist_art = fetch_anilist_show_art(title)
                        if anilist_art.get("poster"):
                            art = anilist_art
                            art["source"] = "anilist"
                            break
                    except Exception:
                        pass
                elif source == "jikan" and title:
                    attempted = True
                    try:
                        jikan_art = fetch_jikan_show_art(title)
                        if jikan_art.get("poster"):
                            art = jikan_art
                            art["source"] = "jikan"
                            break
                    except Exception:
                        pass
                elif source == "tmdb" and title:
                    attempted = True
                    try:
                        tmdb_art = fetch_tmdb_show_art(title)
                        if tmdb_art.get("poster"):
                            art = tmdb_art
                            art["source"] = "tmdb"
                            break
                    except Exception:
                        pass
                if attempted and not fallback_enabled:
                    break

            res_body = {"success": True, "data": art}
            if art.get("poster"):
                set_cached_cli_output(cache_key, res_body)
            self.send_json(res_body)
            return

        if path == "/api/metadata":
            title = query.get("q", [""])[0].strip()
            year_str = query.get("year", [""])[0].strip()
            target_year = int(year_str) if year_str.isdigit() else None
            if not title:
                self.send_json({"error": "Missing 'q' query parameter"}, status=400)
                return

            cache_key = ("metadata", "v6", title.lower().strip(), str(target_year or ""))
            cached = get_cached_cli_output(cache_key, _cache_ttl("metadata", 43200))
            if cached:
                self.send_json(cached)
                return

            # Try AniList Page fuzzy search first
            ani_query = """
            query ($search: String) {
              Page(page: 1, perPage: 15) {
                media (search: $search, type: ANIME, sort: SEARCH_MATCH) {
                  id
                  title { romaji english userPreferred }
                  status
                  format
                  episodes
                  nextAiringEpisode {
                    episode
                    timeUntilAiring
                  }
                  seasonYear
                  coverImage {
                    extraLarge
                    large
                    medium
                  }
                  bannerImage
                  averageScore
                  description(asHtml: false)
                  genres
                  relations {
                    edges {
                      relationType
                      node {
                        id
                        title { romaji english }
                        episodes
                        format
                        seasonYear
                        status
                      }
                    }
                  }
                }
              }
            }
            """
            try:
                resp_data = _anilist_gql_post(ani_query, {"search": title}, timeout=10)
                if True:
                    media_list = resp_data.get("data", {}).get("Page", {}).get("media", [])
                    if media_list:
                        target_info = parse_season_and_part(title)

                        best_m = media_list[0]
                        best_score = -999

                        for m in media_list:
                            score = 0
                            t_eng = (m.get("title", {}).get("english") or "").lower()
                            t_rom = (m.get("title", {}).get("romaji") or "").lower()
                            c_info_eng = parse_season_and_part(t_eng)
                            c_info_rom = parse_season_and_part(t_rom)
                            c_season = c_info_eng["season"] or c_info_rom["season"] or 1
                            c_part = c_info_eng["part"] or c_info_rom["part"]

                            t_season = target_info["season"] or 1
                            if t_season == c_season:
                                score += 50
                            elif t_season > 1 and c_season == 1:
                                score -= 40
                            elif t_season == 1 and c_season > 1:
                                score -= 40
                            elif t_season != c_season:
                                score -= 60

                            if target_info["part"] and c_part:
                                if target_info["part"] == c_part:
                                    score += 40
                                else:
                                    score -= 60

                            m_year = m.get("seasonYear")
                            if target_year and m_year:
                                if target_year == m_year: score += 30
                                elif abs(target_year - m_year) <= 1: score += 15

                            if m.get("status") == "RELEASING" and t_season > 1:
                                score += 15
                            if "movie" in t_rom and "movie" not in title.lower():
                                score -= 30

                            if score > best_score:
                                best_score = score
                                best_m = m

                        # Fast Multi-Season Franchise Resolver (<0.6s)
                        try:
                            _VALID_FORMATS = ("TV", "TV_SHORT", "ONA", "MOVIE", "SPECIAL", "OVA", None)
                            _franchise_nodes = {}
                            _to_fetch_ids = set()

                            # 1. Seed from best_m direct relations
                            for _e in (best_m.get("relations", {}).get("edges") or []):
                                _rtype = _e.get("relationType")
                                _n = _e.get("node") or {}
                                _nid = _n.get("id")
                                _fmt = _n.get("format")
                                if _rtype in ("SEQUEL", "PREQUEL", "SIDE_STORY") and _nid and _fmt in _VALID_FORMATS:
                                    _franchise_nodes[_nid] = _n
                                    _to_fetch_ids.add(_nid)

                            # 2. Check relations of other media items in the 15 search results
                            for _om in media_list:
                                _omid = _om.get("id")
                                if _omid == best_m.get("id"):
                                    continue
                                if _om.get("format") in _VALID_FORMATS:
                                    _linked = False
                                    for _oe in (_om.get("relations", {}).get("edges") or []):
                                        _ornid = _oe.get("node", {}).get("id")
                                        if _ornid == best_m.get("id") or _ornid in _franchise_nodes:
                                            _linked = True
                                            break
                                    if _linked:
                                        _franchise_nodes[_omid] = _om
                                        for _oe in (_om.get("relations", {}).get("edges") or []):
                                            if _oe.get("relationType") in ("SEQUEL", "PREQUEL", "SIDE_STORY"):
                                                _oen = _oe.get("node") or {}
                                                _oen_id = _oen.get("id")
                                                if _oen_id and _oen_id != best_m.get("id") and _oen.get("format") in _VALID_FORMATS:
                                                    if _oen_id not in _franchise_nodes:
                                                        _franchise_nodes[_oen_id] = _oen
                                                        _to_fetch_ids.add(_oen_id)

                            # 3. Single batch query for any relation IDs not already in media_list
                            _existing_ids = {m.get("id") for m in media_list}
                            _unfetched = [nid for nid in _to_fetch_ids if nid not in _existing_ids]
                            _relation_types: Dict[Any, str] = {}
                            for _e in ((best_m.get("relations") or {}).get("edges") or []):
                                _rn = (_e.get("node") or {}).get("id")
                                if _rn and _e.get("relationType"):
                                    _relation_types[_rn] = _e["relationType"]
                            if _unfetched:
                                _batch_query = """
                                query ($ids: [Int]) {
                                  Page(page: 1, perPage: 25) {
                                    media(id_in: $ids) {
                                      id
                                      title { romaji english }
                                      episodes
                                      format
                                      seasonYear
                                      status
                                      relations {
                                        edges {
                                          relationType
                                          node {
                                            id
                                            title { romaji english }
                                            episodes
                                            format
                                            seasonYear
                                            status
                                          }
                                        }
                                      }
                                    }
                                  }
                                }
                                """
                                _b_data = _anilist_gql_post(_batch_query, {"ids": _unfetched[:25]}, timeout=6)
                                _b_medias = _b_data.get("data", {}).get("Page", {}).get("media", [])
                                for _bm in _b_medias:
                                    _bm_id = _bm.get("id")
                                    _franchise_nodes[_bm_id] = _bm
                                    for _be in ((_bm.get("relations") or {}).get("edges") or []):
                                        if _be.get("relationType") in ("SEQUEL", "PREQUEL", "SIDE_STORY"):
                                            _bn = _be.get("node") or {}
                                            _bn_id = _bn.get("id")
                                            if _bn_id and _bn_id != best_m.get("id") and _bn.get("format") in _VALID_FORMATS:
                                                if _bn_id not in _franchise_nodes:
                                                    _franchise_nodes[_bn_id] = _bn

                            # 4. Rebuild best_m["relations"]["edges"] preserving real relationType
                            _my_year = best_m.get("seasonYear") or 0
                            _final_edges = []
                            for _nid, _n in _franchise_nodes.items():
                                if _nid == best_m.get("id"):
                                    continue
                                _ny = _n.get("seasonYear") or 0
                                _rtype = _relation_types.get(_nid) or (
                                    "PREQUEL" if (_ny and _my_year and _ny < _my_year) else "SEQUEL"
                                )
                                _final_edges.append({
                                    "relationType": _rtype,
                                    "node": {
                                        "id": _nid,
                                        "title": _n.get("title", {}),
                                        "episodes": _n.get("episodes"),
                                        "format": _n.get("format"),
                                        "seasonYear": _n.get("seasonYear"),
                                        "status": _n.get("status")
                                    }
                                })
                            if _final_edges:
                                if not isinstance(best_m.get("relations"), dict):
                                    best_m["relations"] = {}
                                best_m["relations"]["edges"] = _final_edges
                        except Exception:
                            pass
                        # Fast Franchise Resolved

                        res_body = {"success": True, "data": best_m}
                        set_cached_cli_output(cache_key, res_body)
                        self.send_json(res_body)
                        return
            except Exception:
                # AniList failed or rate limited, try TMDB fallback
                pass

            # Fallback to TMDB (only if API key configured via TMDB_API_KEY env or config)
            try:
                api_key = _get_tmdb_api_key()
                if api_key:
                    show = _tmdb_search_tv(title, timeout=10)
                    if show and show.get("id"):
                        show_id = show["id"]
                        detail_url = f"https://api.themoviedb.org/3/tv/{show_id}?api_key={urllib.parse.quote(api_key)}"
                        detail_req = urllib.request.Request(detail_url, headers={"User-Agent": UA})
                        with _safe_urlopen(detail_req, timeout=10) as detail_resp:
                            detail_data = json.loads(detail_resp.read().decode("utf-8", errors="replace"))
                        vote_avg = detail_data.get("vote_average")
                        first_air = str(detail_data.get("first_air_date") or "")
                        season_year = int(first_air[:4]) if len(first_air) >= 4 and first_air[:4].isdigit() else None
                        poster_path = show.get("poster_path")
                        backdrop_path = show.get("backdrop_path")
                        tmdb_data = {
                            "id": show_id,
                            "title": {
                                "english": detail_data.get("name") or show.get("name") or title,
                                "romaji": detail_data.get("original_name") or show.get("original_name") or title,
                                "userPreferred": detail_data.get("name") or show.get("name") or title,
                            },
                            "status": detail_data.get("status", "Unknown"),
                            "format": "TV",
                            "seasonYear": season_year,
                            "episodes": detail_data.get("number_of_episodes"),
                            "nextAiringEpisode": None,
                            "coverImage": {
                                "extraLarge": f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None,
                                "large": f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None,
                                "medium": f"https://image.tmdb.org/t/p/w300{poster_path}" if poster_path else None,
                            },
                            "bannerImage": f"https://image.tmdb.org/t/p/original{backdrop_path}" if backdrop_path else None,
                            "averageScore": round(float(vote_avg) * 10) if isinstance(vote_avg, (int, float)) else None,
                            "description": detail_data.get("overview", ""),
                            "genres": [g.get("name") for g in (detail_data.get("genres") or []) if g.get("name")],
                            "relations": {"edges": []},
                        }
                        res_body = {"success": True, "data": tmdb_data}
                        set_cached_cli_output(cache_key, res_body)
                        self.send_json(res_body)
                        return
            except Exception as e:
                _log(f"TMDB fallback error: {e}")

            res_body = {"success": True, "data": None}
            self.send_json(res_body)
            return

        if path == "/api/search":
            q = query.get("q", [""])[0].strip()
            if not q:
                self.send_json({"error": "Missing 'q' query parameter"}, status=400)
                return
            cache_key = ("search", q.lower())
            cached = get_cached_cli_output(cache_key, _cache_ttl("search", 3600))
            if cached:
                self.send_json(cached)
                return
            res = search_anime(q)
            results = res.get("data", {}).get("results", []) if res.get("success") else []
            if results:
                set_cached_cli_output(cache_key, res)
            self.send_json(res)
            return

        if path == "/api/latest":
            limit_str = query.get("limit", ["18"])[0].strip()
            limit = max(1, min(100, int(limit_str))) if limit_str.isdigit() else 18
            cache_key = ("latest", str(limit))
            cached = get_cached_cli_output(cache_key, 600)
            if cached:
                self.send_json(cached)
                return
            res = get_latest_anime(limit=limit)
            if res.get("success"):
                set_cached_cli_output(cache_key, res)
            self.send_json(res)
            return

        if path == "/api/browse":
            page_str = query.get("page", ["1"])[0].strip()
            limit_str = query.get("limit", ["48"])[0].strip()
            page = max(1, int(page_str)) if page_str.isdigit() else 1
            limit = max(1, min(100, int(limit_str))) if limit_str.isdigit() else 48
            genre = query.get("genre", [""])[0].strip()
            status = query.get("status", [""])[0].strip()
            year_str = query.get("year", [""])[0].strip()
            year = int(year_str) if year_str.isdigit() else None
            cache_key = ("browse", genre, status, str(year), str(page), str(limit))
            cached = get_cached_cli_output(cache_key, 1800)
            if cached:
                self.send_json(cached)
                return
            res = browse_anime(page=page, limit=limit, genre=genre, status=status, year=year)
            if res.get("success"):
                set_cached_cli_output(cache_key, res)
            self.send_json(res)
            return

        if path == "/api/recommendations":
            titles_raw = query.get("titles", [""])[0].strip()
            seed_titles = [t.strip() for t in titles_raw.split("|") if t.strip()][:3]
            limit_raw = query.get("limit", ["14"])[0].strip()
            limit_int = max(1, min(50, int(limit_raw))) if limit_raw.isdigit() else 14
            cache_key = ("recommendations", "v3", "|".join(seed_titles), str(limit_int))
            cached = get_cached_cli_output(cache_key, 1800)
            if cached:
                self.send_json(cached)
                return

            recs = fetch_anilist_recommendations(seed_titles)
            if recs:
                res = {"success": True, "data": {"type": "search_results", "results": recs[:limit_int]}}
                set_cached_cli_output(cache_key, res)
                self.send_json(res)
                return

            res = get_popular_anime(limit=limit_int)
            if res.get("success"):
                set_cached_cli_output(cache_key, res)
            self.send_json(res)
            return

        if path == "/api/popular":
            cache_key = ("popular",)
            cached = get_cached_cli_output(cache_key, _cache_ttl("search", 3600))
            if cached:
                self.send_json(cached)
                return
            res = get_popular_anime(limit=40)
            if res.get("success"):
                set_cached_cli_output(cache_key, res)
            self.send_json(res)
            return

        if path == "/api/episodes":
            title = query.get("query", [""])[0].strip()
            mode = query.get("mode", [""])[0].strip()
            index_str = query.get("index", ["1"])[0].strip()
            index = max(1, int(index_str)) if index_str.isdigit() else 1

            if not title and not mode:
                self.send_json({"error": "Missing 'query' or 'mode' parameter"}, status=400)
                return

            cache_key = ("episodes", title, mode, str(index))
            cached = get_cached_cli_output(cache_key, _cache_ttl("episodes", 600))
            if cached:
                self.send_json(cached)
                return

            target_title = self._resolve_target_title(title, mode, index)
            # When title was resolved from latest/popular card index, search should pick result #1 (not result #index)
            search_index = 1 if (not title and target_title and mode in ("latest", "popular")) else index
            search_mode = "direct" if (not title and target_title and mode in ("latest", "popular")) else mode

            res = get_anime_episodes(title=target_title, index=search_index, mode=search_mode)
            if res.get("success"):
                set_cached_cli_output(cache_key, res)
            self.send_json(res)
            return

        if path == "/api/stream":
            title = query.get("query", [""])[0].strip()
            mode = query.get("mode", [""])[0].strip()
            index_str = query.get("index", ["1"])[0].strip()
            index = max(1, int(index_str)) if index_str.isdigit() else 1
            episode = self._parse_episode_param(query.get("episode", ["1"])[0].strip())
            audio = query.get("audio", ["sub"])[0].strip().lower()
            audio = "dub" if audio == "dub" else "sub"

            if not title and not mode:
                self.send_json({"error": "Missing 'query' or 'mode' parameter"}, status=400)
                return

            cache_key = ("stream", title, mode, str(index), str(episode), audio)
            cached = get_cached_cli_output(cache_key, 120)
            if cached:
                self.send_json(cached)
                return

            target_title = self._resolve_target_title(title, mode, index)
            if not target_title:
                self.send_json({"success": False, "error": "Could not resolve anime title"}, status=404)
                return

            res = get_stream(target_title, episode=episode, audio=audio)
            if res.get("success"):
                set_cached_cli_output(cache_key, res)
            self.send_json(res)
            return

        if path == "/api/play-mpv":
            origin = self.headers.get("Origin", "")
            if origin and not _is_allowed_origin(origin):
                self.send_json({"success": False, "error": "Forbidden origin"}, status=403)
                return

            title = query.get("query", [""])[0].strip()
            mode = query.get("mode", [""])[0].strip()
            index_str = query.get("index", ["1"])[0].strip()
            index = max(1, int(index_str)) if index_str.isdigit() else 1
            episode = self._parse_episode_param(query.get("episode", ["1"])[0].strip())
            audio = query.get("audio", ["sub"])[0].strip().lower()
            audio = "dub" if audio == "dub" else "sub"

            if not title and not mode:
                self.send_json({"error": "Missing 'query' or 'mode' parameter"}, status=400)
                return

            target_title = self._resolve_target_title(title, mode, index)
            if not target_title:
                self.send_json({"success": False, "error": "Could not resolve anime title"}, status=404)
                return

            res = get_stream(target_title, episode=episode, audio=audio)
            if res.get("success") and res.get("data", {}).get("episodes"):
                ep_obj = res["data"]["episodes"][0]
                stream_url = str(ep_obj.get("url") or "").strip()
                if not stream_url.startswith(("http://", "https://")) or not is_trusted_url(stream_url):
                    self.send_json({"success": False, "error": "Resolved stream URL is invalid or untrusted."}, status=502)
                    return
                stream_meta = ep_obj.get("stream") or {}
                referer = str(stream_meta.get("referer") or default_referer_for(stream_url)).replace("\r", "").replace("\n", "")
                if not referer.startswith(("http://", "https://")):
                    referer = default_referer_for(stream_url)
                safe_title = target_title.replace("\r", " ").replace("\n", " ").strip()
                mpv_path = resolve_mpv_path()
                if not mpv_path:
                    self.send_json({"success": False, "error": "MPV Player was not found on your PC."}, status=404)
                    return
                mpv_cmd = [
                    mpv_path,
                    f"--http-header-fields=Referer: {referer}",
                    f"--title={safe_title} - Episode {episode}",
                ]
                subtitles = stream_meta.get("subtitles") or ep_obj.get("subtitles") or []
                for sub in subtitles:
                    sub_src = str(sub.get("src") or "").strip()
                    if sub_src.startswith(("http://", "https://")) and is_trusted_url(sub_src):
                        mpv_cmd.append(f"--sub-file={sub_src}")
                # Use `--` so stream_url can never be parsed as an mpv option flag
                mpv_cmd.extend(["--", stream_url])

                try:
                    subprocess.Popen(
                        mpv_cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        **hidden_subprocess_kwargs()
                    )
                    self.send_json({"success": True, "message": f"Playing Episode {episode} in MPV with subtitles"})
                except Exception as e:
                    self.send_json({"success": False, "error": str(e)}, status=500)
            else:
                self.send_json({"success": False, "error": res.get("error", "Could not resolve stream")}, status=500)
            return

        # ── Manga & Manhua API Routes ──
        if path.startswith("/api/manga/"):
            if manga_scraper is None:
                self.send_json({"success": False, "error": "manga_scraper module not available"}, status=503)
                return

            if path == "/api/manga/image":
                img_url = query.get("url", [""])[0].strip()
                if not img_url or not is_trusted_url(img_url):
                    self.send_json({"error": "Invalid or untrusted image URL"}, status=403)
                    return
                ref = (query.get("referer", [""])[0].strip() or manga_scraper.referer_for_image_url(img_url) or "").replace("\r", "").replace("\n", "")
                hdrs = {"User-Agent": UA, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"}
                if ref and ref.startswith(("http://", "https://")):
                    hdrs["Referer"] = ref
                try:
                    max_img_bytes = 15 * 1024 * 1024  # 15 MB safety cap
                    req = urllib.request.Request(img_url, headers=hdrs)
                    with _safe_urlopen(req, timeout=25) as resp:
                        raw_ct = (resp.headers.get("Content-Type", "image/jpeg").split(";")[0]).strip().lower()
                        allowed_img_types = {
                            "image/jpeg", "image/jpg", "image/png", "image/webp",
                            "image/gif", "image/avif", "image/bmp", "image/x-icon",
                        }
                        if raw_ct not in allowed_img_types:
                            self.send_json({"error": f"Unsupported image content type: {raw_ct}"}, status=502)
                            return
                        data = resp.read(max_img_bytes + 1)
                        if len(data) > max_img_bytes:
                            self.send_json({"error": "Image exceeds size limit"}, status=502)
                            return
                    self.send_response(200)
                    self.send_header("Content-Type", raw_ct)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self._send_cors_headers()
                    self.end_headers()
                    try:
                        self.wfile.write(data)
                    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                        pass
                except Exception as e:
                    self.send_json({"error": f"Image proxy failed: {e}"}, status=502)
                return

            try:
                source = query.get("source", ["auto"])[0].strip() or "auto"
                page_str = query.get("page", ["1"])[0].strip()
                page = int(page_str) if page_str.isdigit() and int(page_str) > 0 else 1

                if path == "/api/manga/sources":
                    self.send_json({"success": True, "data": manga_scraper.list_manga_sources()})
                    return
                if path == "/api/manga/genres":
                    self.send_json({"success": True, "data": manga_scraper.get_manga_genres(source)})
                    return
                if path == "/api/manga/popular":
                    res = manga_scraper.get_manga_popular(source=source, page=page)
                    self.send_json({"success": True, "data": res})
                    return
                if path == "/api/manga/latest":
                    res = manga_scraper.get_manga_latest(source=source, page=page)
                    self.send_json({"success": True, "data": res})
                    return
                if path == "/api/manga/search":
                    q_str = query.get("q", [""])[0].strip()
                    res = manga_scraper.search_manga(q_str, source=source, page=page)
                    self.send_json({"success": True, "data": res})
                    return
                if path == "/api/manga/browse":
                    sort = query.get("sort", ["latest"])[0].strip() or "latest"
                    genre = query.get("genre", [""])[0].strip()
                    status_f = query.get("status", [""])[0].strip()
                    res = manga_scraper.browse_manga(source=source, page=page, sort=sort, genre=genre, status=status_f)
                    self.send_json({"success": True, "data": res})
                    return
                if path == "/api/manga/details":
                    manga_url = query.get("url", [""])[0].strip()
                    if not manga_url:
                        self.send_json({"success": False, "error": "Missing 'url' parameter"}, status=400)
                        return
                    res = manga_scraper.get_manga_details(manga_url, source=source)
                    self.send_json({"success": True, "data": res})
                    return
                if path == "/api/manga/chapters":
                    manga_url = query.get("url", [""])[0].strip()
                    if not manga_url:
                        self.send_json({"success": False, "error": "Missing 'url' parameter"}, status=400)
                        return
                    res = manga_scraper.get_manga_chapters(manga_url, source=source)
                    self.send_json({"success": True, "data": res})
                    return
                if path == "/api/manga/pages":
                    ch_url = query.get("url", [""])[0].strip()
                    if not ch_url:
                        self.send_json({"success": False, "error": "Missing 'url' parameter"}, status=400)
                        return
                    res = manga_scraper.get_manga_pages(ch_url, source=source)
                    self.send_json({"success": True, "data": res})
                    return
                self.send_json({"success": False, "error": f"Unknown manga endpoint: {path}"}, status=404)
                return
            except ValueError as e:
                self.send_json({"success": False, "error": str(e)}, status=400)
                return
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, status=500)
                return

        if path.startswith("/api/"):
            self.send_json({"error": f"Unknown API endpoint: {path}"}, status=404)
            return

        # ── Static Web Files ──
        return super().do_GET()


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _bind_host() -> str:
    return "" if get_cached_config().get("server", {}).get("bind_all_interfaces", True) else "127.0.0.1"


def start_server_in_background(port: Optional[int] = None):
    global CURRENT_PORT, SERVER_INSTANCE

    cfg = load_config()
    base_port = int(port if port is not None else cfg.get("server", {}).get("port", 3000))
    bind_host = _bind_host()
    web_dir().mkdir(parents=True, exist_ok=True)
    handler = ErumiHTTPRequestHandler

    for p in range(base_port, base_port + 10):
        try:
            httpd = ThreadedTCPServer((bind_host, p), handler)
            CURRENT_PORT = p
            SERVER_INSTANCE = httpd
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            return httpd
        except OSError:
            continue

    raise RuntimeError(f"Could not bind to any port between {base_port} and {base_port + 9}")


def stop_server():
    global SERVER_INSTANCE
    if SERVER_INSTANCE:
        try:
            SERVER_INSTANCE.shutdown()
            SERVER_INSTANCE.server_close()
        except Exception:
            pass
        SERVER_INSTANCE = None


def run_server(port: Optional[int] = None):
    global CURRENT_PORT
    cfg = load_config()
    target_port = int(port if port is not None else cfg.get("server", {}).get("port", 3000))
    CURRENT_PORT = target_port
    bind_host = _bind_host()

    web_dir().mkdir(parents=True, exist_ok=True)
    handler = ErumiHTTPRequestHandler
    local_ip = get_local_ip()

    with ThreadedTCPServer((bind_host, target_port), handler) as httpd:
        if sys.stdout is not None:
            try:
                print("==========================================================")
                print(f"  [Erumi] Anime Streaming Web Server {SERVER_VERSION} Running!")
                print(f"  Local PC URL:       http://localhost:{target_port}")
                if bind_host == "":
                    print(f"  Same Wi-Fi LAN URL: http://{local_ip}:{target_port}")
                    print("  (Open the Wi-Fi URL on your Phone, Tablet, or Smart TV)")
                print("  HLS CORS Proxy:     Enabled (/api/proxy)")
                print("  Press Ctrl+C to stop.")
                print("==========================================================")
            except Exception:
                pass
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    cli_port: Optional[int] = None
    if len(sys.argv) > 1:
        try:
            cli_port = int(sys.argv[1])
        except ValueError:
            pass
    run_server(cli_port)
