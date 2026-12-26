#!/usr/bin/env python3
"""
Erumi Manga & Manhua Scraper Engine
Ported from https://github.com/jhudel26/Erumi-Android-App (MangaSourceManager & 6 sources).
Provides unified search, popular, latest, browse, details, chapters, and chapter pages.
"""

from __future__ import annotations

import copy
import html as _html
import json
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup, Tag

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Source priority matching MangaSourceManager.kt
SOURCE_PRIORITY = {
    "elftoon": 6,
    "asura": 5,
    "manhuaplus": 4,
    "flamecomics": 3,
    "manganato": 2,
    "manhuascan": 1,
}

# Single source of truth for domain matching, CDN hostnames, and Referer headers
_SOURCE_DOMAIN_RULES: List[Tuple[str, Tuple[str, ...], str]] = [
    ("manganato", ("2xstorage.com", "manganato.gg", "manganato.com", "chapmanganato.to", "readmanganato.com", "manganelo.com", "natomanga.com", "nelomanga.com"), "https://www.manganato.gg/"),
    ("manhuaplus", ("manhuaplus.org",), "https://manhuaplus.org/"),
    ("asura", ("asurascans.com", "asuracomic.net"), "https://asurascans.com/"),
    ("flamecomics", ("flamecomics.xyz", "flamescans.org"), "https://flamecomics.xyz/"),
    ("manhuascan", ("manhuascan.us", "manhuascan.io", "manhuaus.com"), "https://manhuascan.us/"),
    ("elftoon", ("elftoon.net",), "https://elftoon.net/"),
]

MANGA_CDN_HOSTNAMES = {
    domain for _, domains, _ in _SOURCE_DOMAIN_RULES for domain in domains
}


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _extract_hostname(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse((url or "").strip())
        if parsed.scheme.lower() not in ("http", "https"):
            return ""
        return (parsed.hostname or "").lower().rstrip(".")
    except Exception:
        return ""


_CACHE_LOCK = threading.RLock()
_CACHE: "OrderedDict[Tuple[Any, ...], Tuple[float, Any]]" = OrderedDict()
_CACHE_MAX = 400
LIST_TTL_SEC = 600
DETAIL_TTL_SEC = 900
PAGES_TTL_SEC = 3600


def _cache_get(key: Tuple[Any, ...], ttl: int) -> Optional[Any]:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if not entry:
            return None
        ts, val = entry
        if now - ts < ttl:
            _CACHE.move_to_end(key)
            return copy.deepcopy(val)
        _CACHE.pop(key, None)
    return None


def _cache_set(key: Tuple[Any, ...], val: Any) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        _CACHE[key] = (now, copy.deepcopy(val))
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)


def clear_manga_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()
    with _COOLDOWN_LOCK:
        _SOURCE_COOLDOWN.clear()


# Short circuit-breaker for unreachable / DNS-failed sources so Auto aggregation stays fast.
_COOLDOWN_LOCK = threading.Lock()
_SOURCE_COOLDOWN: Dict[str, float] = {}
_SOURCE_COOLDOWN_SEC = 300


def _is_source_cooling_down(source_id: str) -> bool:
    with _COOLDOWN_LOCK:
        until = _SOURCE_COOLDOWN.get(source_id, 0.0)
        if until <= time.monotonic():
            _SOURCE_COOLDOWN.pop(source_id, None)
            return False
        return True


def _mark_source_failed(source_id: str) -> None:
    with _COOLDOWN_LOCK:
        _SOURCE_COOLDOWN[source_id] = time.monotonic() + _SOURCE_COOLDOWN_SEC


def _clear_source_cooldown(source_id: str) -> None:
    with _COOLDOWN_LOCK:
        _SOURCE_COOLDOWN.pop(source_id, None)


def referer_for_image_url(url: str) -> Optional[str]:
    """Resolves required Referer header for manga/manhua CDN image URLs using hostname matching."""
    host = _extract_hostname(url)
    if not host:
        return None
    for _, domains, referer in _SOURCE_DOMAIN_RULES:
        if any(_host_matches(host, d) for d in domains):
            return referer
    return None


def _make_soup(html_text: str) -> BeautifulSoup:
    try:
        return BeautifulSoup(html_text, "lxml")
    except Exception:
        return BeautifulSoup(html_text, "html.parser")


def _absolutize(url: str, base_url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low.startswith(("javascript:", "data:", "file:", "vbscript:")):
        return ""
    if low.startswith("http://") or low.startswith("https://"):
        return raw.rstrip("/") if "?" not in raw and "#" not in raw else raw
    if raw.startswith("//"):
        full = "https:" + raw
        return full.rstrip("/") if "?" not in full and "#" not in full else full
    joined = urllib.parse.urljoin(base_url.rstrip("/") + "/", raw.lstrip("/"))
    return joined.rstrip("/") if "?" not in joined and "#" not in joined else joined


def _decode_next_image_url(url: str, base_url: str) -> str:
    if not url or "/_next/image" not in url:
        return url
    try:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        raw_target = (qs.get("url") or [""])[0]
        if raw_target:
            # parse_qs already URL-decodes once; avoid double-unquoting
            return _absolutize(raw_target, base_url)
    except Exception:
        pass
    return url


def _is_placeholder_img(raw: str) -> bool:
    low = (raw or "").strip().lower()
    return not low or low.startswith("data:") or low.endswith("loading.gif") or "placeholder" in low.split("?", 1)[0].rsplit("/", 1)[-1]


def _img_attr(el: Optional[Tag], base_url: str) -> str:
    if el is None:
        return ""
    candidates = [
        el.get("data-lazy-src"),
        el.get("data-src"),
        el.get("data-original"),
        el.get("src"),
    ]
    raw = ""
    for cand in candidates:
        if isinstance(cand, list):
            cand = cand[0] if cand else ""
        s = str(cand or "").strip()
        if s and not _is_placeholder_img(s):
            raw = s
            break
    if not raw:
        srcset = el.get("srcset") or el.get("data-srcset") or ""
        if isinstance(srcset, list):
            srcset = srcset[0] if srcset else ""
        srcset = str(srcset).strip()
        if srcset:
            # Split only on commas followed by whitespace + URL start (safe for Cloudflare image resize params)
            entries = re.split(r",\s+(?=https?://|/|//)", srcset)
            last_entry = entries[-1].strip() if entries else ""
            raw = last_entry.split()[0] if last_entry else ""
    if not raw or raw.lower().startswith(("data:", "javascript:", "file:")):
        return ""
    if raw.startswith(("http://", "https://")):
        abs_url = raw
    elif raw.startswith("//"):
        abs_url = "https:" + raw
    else:
        abs_url = urllib.parse.urljoin(base_url.rstrip("/") + "/", raw.lstrip("/"))
    return _decode_next_image_url(abs_url, base_url)


def _parse_chapter_number(text: str) -> Optional[float]:
    if not text:
        return None
    # Match URL paths like /chapter/42, /chapter-42.5, or text like "Chapter 42", "Ch. 12.5"
    m = re.search(r"(?i)(?:chapter|ch\.?)[\s/_-]*([0-9]+(?:\.[0-9]+)?)", text)
    if not m:
        # Only fall back to bare number if text is not a full URL (prevents grabbing slug numbers)
        if "://" not in text and "/" not in text:
            m = re.search(r"([0-9]+(?:\.[0-9]+)?)", text)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def _parse_status(text: Optional[str]) -> str:
    low = (text or "").strip().lower()
    if re.search(r"\bongoing\b", low):
        return "ONGOING"
    if re.search(r"\bcompleted?\b", low) and not re.search(r"\bincomplete\b", low):
        return "COMPLETED"
    if re.search(r"\b(on[\s-]hold|hiatus)\b", low):
        return "ON_HOLD"
    if re.search(r"\b(cancell?ed|dropped)\b", low):
        return "CANCELLED"
    return "UNKNOWN"


def _infer_content_type(genres: List[str], title: str, default: str = "MANHUA") -> str:
    blob = " ".join(genres + [title]).lower()
    if "manhwa" in blob or "webtoon" in blob:
        return "MANHWA"
    if "manhua" in blob:
        return "MANHUA"
    if "manga" in blob:
        return "MANGA"
    return default


def _is_page_image_url(url: str) -> bool:
    low = (url or "").lower()
    if not low or low.startswith(("data:", "javascript:", "file:")):
        return False
    path = low.split("?", 1)[0].split("#", 1)[0]
    if path.endswith(".svg"):
        return False
    # Check only filename/host keywords so comic slugs containing "avatar"/"logo"/"banner" aren't dropped
    filename = path.rsplit("/", 1)[-1]
    host = _extract_hostname(low)
    bad_files = ("loading_comments", "loading.gif", "logo", "avatar", "banner", "discord", "donate")
    if any(b in filename for b in bad_files):
        return False
    if any(b in host for b in ("discord", "gravatar")):
        return False
    return True


def _slugify_genre(genre: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", genre.strip().lower()).strip("-")


def _to_pages(urls: List[str]) -> List[Dict[str, Any]]:
    return [{"index": i, "imageUrl": u} for i, u in enumerate(urls)]


def _extract_og_meta(soup: BeautifulSoup, prop: str) -> str:
    el = soup.select_one(f"meta[property='{prop}']")
    return (el.get("content") or "").strip() if el else ""


def _clean_description(raw: Any) -> str:
    """Strip HTML tags and decode entities from scraped synopsis text."""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _html.unescape(text)
    if re.search(r"<[a-zA-Z/][^>]*>", text):
        text = BeautifulSoup(text, "html.parser").get_text(separator="\n")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n\n".join(ln for ln in lines if ln).strip()


class BaseMangaSource:
    id: str = ""
    name: str = ""
    base_url: str = ""
    genres: List[str] = []

    def __init__(self) -> None:
        self._local = threading.local()

    def _get_session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            })
            self._local.session = sess
        return sess

    def info_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "baseUrl": self.base_url,
            "priority": SOURCE_PRIORITY.get(self.id, 0),
        }

    def fetch_html(self, url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 12) -> str:
        hdrs = {"Referer": self.base_url + "/"}
        if headers:
            hdrs.update(headers)
        req_timeout = timeout if isinstance(timeout, tuple) else (5, timeout)
        try:
            resp = self._get_session().get(url, headers=hdrs, timeout=req_timeout, allow_redirects=True)
            resp.raise_for_status()
        except requests.exceptions.ConnectionError:
            _mark_source_failed(self.id)
            raise
        _clear_source_cooldown(self.id)
        # Default to UTF-8 when server omits charset (requests otherwise guesses ISO-8859-1)
        if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "latin-1"):
            resp.encoding = resp.apparent_encoding or "utf-8"
        return resp.text

    def get_popular(self, page: int = 1) -> Dict[str, Any]:
        raise NotImplementedError

    def get_latest(self, page: int = 1) -> Dict[str, Any]:
        raise NotImplementedError

    def search(self, query: str, page: int = 1) -> Dict[str, Any]:
        raise NotImplementedError

    def browse(self, page: int = 1, sort: str = "latest", genre: str = "", status: str = "") -> Dict[str, Any]:
        raise NotImplementedError

    def get_details(self, manga_url: str) -> Dict[str, Any]:
        raise NotImplementedError

    def get_chapters(self, manga_url: str) -> List[Dict[str, Any]]:
        absolute = _absolutize(manga_url, self.base_url)
        soup = _make_soup(self.fetch_html(absolute))
        return self._parse_chapters(soup, absolute)

    def _parse_chapters(self, soup: BeautifulSoup, manga_url: str) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def get_chapter_pages(self, chapter_url: str) -> List[Dict[str, Any]]:
        raise NotImplementedError


# ─────────────────────────────────────────────────────────────────────────────
# 1. ManhuaPlus (https://manhuaplus.org)
# ─────────────────────────────────────────────────────────────────────────────
class ManhuaPlusSource(BaseMangaSource):
    id = "manhuaplus"
    name = "ManhuaPlus"
    base_url = "https://manhuaplus.org"
    genres = [
        "Action", "Adventure", "Comedy", "Drama", "Fantasy", "Martial Arts",
        "Romance", "School Life", "Sci-Fi", "Slice of Life", "Supernatural",
        "Thriller", "Historical", "Mystery", "Horror", "Sports", "Isekai",
        "Harem", "Magic", "Full Color", "Long Strip",
    ]

    def get_popular(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(f"{self.base_url}/ranking/week/{page}")

    def get_latest(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(f"{self.base_url}/all-manga/{page}/?sort=last_update&status=0")

    def search(self, query: str, page: int = 1) -> Dict[str, Any]:
        trimmed = query.strip()
        if not trimmed:
            return self.get_popular(page)
        q = urllib.parse.quote_plus(trimmed)
        return self._fetch_list(f"{self.base_url}/search/{page}/?keyword={q}")

    def browse(self, page: int = 1, sort: str = "latest", genre: str = "", status: str = "") -> Dict[str, Any]:
        if genre.strip():
            slug = _slugify_genre(genre)
            return self._fetch_list(f"{self.base_url}/genres/{slug}/{page}")
        if sort in ("popular", "rating"):
            return self.get_popular(page)
        if sort == "alphabetical":
            return self._fetch_list(f"{self.base_url}/all-manga/{page}/?sort=name&status=0")
        if sort in ("newest", "recently_added"):
            return self._fetch_list(f"{self.base_url}/all-manga/{page}/?sort=new&status=0")
        return self.get_latest(page)

    def _fetch_list(self, url: str) -> Dict[str, Any]:
        html = self.fetch_html(url)
        soup = _make_soup(html)
        items: List[Dict[str, Any]] = []
        seen = set()
        for el in soup.select("div#main div.grid > div"):
            link = el.select_one(".text-center a")
            if not link:
                continue
            title = link.get_text(strip=True)
            href = _absolutize(link.get("href", ""), self.base_url)
            if not title or not href or href in seen:
                continue
            seen.add(href)
            cover = _img_attr(el.select_one("img"), self.base_url)
            latest_el = el.select_one("a[href*='/chapter-']")
            latest = latest_el.get_text(strip=True) if latest_el else None
            rating_el = el.select_one(".numscore, .score, .rating")
            rating = None
            if rating_el:
                m = re.search(r"[0-9]+(?:\.[0-9]+)?", rating_el.get_text())
                if m:
                    rating = float(m.group(0))
            items.append({
                "id": self._manga_id(href),
                "sourceId": self.id,
                "sourceName": self.name,
                "url": href,
                "title": title,
                "coverUrl": cover,
                "latestChapter": latest,
                "rating": rating,
                "contentType": "MANHUA",
            })
        has_next = soup.select_one(".blog-pager > span.pagecurrent + span a, .blog-pager a[rel='next'], .blog-pager a.next") is not None
        return {"items": items, "hasNextPage": has_next}

    def get_details(self, manga_url: str) -> Dict[str, Any]:
        absolute = _absolutize(manga_url, self.base_url)
        soup = _make_soup(self.fetch_html(absolute))
        title_el = soup.select_one(".a2 header h1") or soup.select_one("h1")
        title = title_el.get_text(strip=True) if title_el else "Untitled"
        cover = _img_attr(soup.select_one(".a1 > figure img"), self.base_url)
        if not cover:
            og_img = _extract_og_meta(soup, "og:image")
            cover = _absolutize(og_img, self.base_url) if og_img else ""
        desc_el = soup.select_one("div#syn-target")
        description = desc_el.get_text(strip=True) if desc_el else ""
        author_el = soup.select_one("div.y6x11p i.fas.fa-user + span.dt")
        author = author_el.get_text(strip=True) if author_el else ""
        if author.lower() == "updating":
            author = ""
        status_el = soup.select_one("div.y6x11p i.fas.fa-rss + span.dt")
        status_text = status_el.get_text(strip=True) if status_el else ""
        genres = [a.get_text(strip=True) for a in soup.select(".a2 div > a[rel=tag].label") if a.get_text(strip=True)]
        chapters = self._parse_chapters(soup, absolute)
        return {
            "id": self._manga_id(absolute),
            "sourceId": self.id,
            "sourceName": self.name,
            "url": absolute,
            "title": title,
            "coverUrl": cover,
            "description": _clean_description(description),
            "author": author,
            "status": _parse_status(status_text),
            "contentType": _infer_content_type(genres, title, "MANHUA"),
            "genres": genres,
            "latestChapter": chapters[0]["name"] if chapters else None,
            "chapterCount": len(chapters),
            "chapters": chapters,
        }

    def _parse_chapters(self, soup: BeautifulSoup, manga_url: str) -> List[Dict[str, Any]]:
        manga_id = self._manga_id(manga_url)
        out: List[Dict[str, Any]] = []
        seen = set()
        for li in soup.select("ul > li.chapter, li.chapter"):
            a = li.select_one("a")
            if not a:
                continue
            name = a.get_text(strip=True)
            href = _absolutize(a.get("href", ""), self.base_url)
            if not name or not href or href in seen:
                continue
            seen.add(href)
            ch_num = _parse_chapter_number(name)
            if ch_num is None:
                ch_num = _parse_chapter_number(href)
            out.append({
                "id": f"{self.id}:{urllib.parse.urlparse(href).path.strip('/')}",
                "mangaId": manga_id,
                "sourceId": self.id,
                "url": href,
                "name": name,
                "number": ch_num,
            })
        out.sort(key=lambda c: c["number"] if c["number"] is not None else -1.0, reverse=True)
        return out

    def get_chapter_pages(self, chapter_url: str) -> List[Dict[str, Any]]:
        absolute = _absolutize(chapter_url, self.base_url)
        html = self.fetch_html(absolute)
        m = re.search(r"(?:const|let|var)\s+CHAPTER_ID\s*=\s*['\"]?([0-9]+)['\"]?", html)
        if not m:
            raise RuntimeError("ManhuaPlus: CHAPTER_ID not found on page")
        chapter_id = m.group(1)
        ajax_url = f"{self.base_url}/ajax/image/list/chap/{chapter_id}"
        resp = self._get_session().get(
            ajax_url,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": absolute,
            },
            timeout=15,
        )
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError as e:
            raise RuntimeError(f"ManhuaPlus returned non-JSON response (possible challenge): {e}") from e
        if not data.get("status"):
            raise RuntimeError(data.get("msg") or "ManhuaPlus returned unsuccessful image list")
        frag = _make_soup(data.get("html") or "")
        seps = frag.select("div.separator")
        indexed = any(s.has_attr("data-index") for s in seps)
        urls: List[str] = []
        if indexed:
            pairs: List[Tuple[int, str]] = []
            for pos, s in enumerate(seps):
                a = s.select_one("a")
                href = _absolutize(a.get("href", ""), self.base_url) if a else ""
                if not href or not _is_page_image_url(href):
                    continue
                try:
                    idx = int(s.get("data-index", str(pos)))
                except ValueError:
                    idx = pos
                pairs.append((idx, href))
            pairs.sort(key=lambda x: x[0])
            urls = [u for _, u in pairs]
        else:
            for s in seps:
                a = s.select_one("a")
                href = _absolutize(a.get("href", ""), self.base_url) if a else ""
                if href and _is_page_image_url(href):
                    urls.append(href)
        if not urls:
            for img in frag.select("img"):
                u = _img_attr(img, self.base_url)
                if _is_page_image_url(u):
                    urls.append(u)
        return _to_pages(list(dict.fromkeys(urls)))

    def _manga_id(self, url: str) -> str:
        path = urllib.parse.urlparse(url).path.strip("/")
        slug = path.split("manga/", 1)[-1].split("/", 1)[0]
        return f"{self.id}:{slug}"


# ─────────────────────────────────────────────────────────────────────────────
# 2. ElfToon (https://elftoon.net)
# ─────────────────────────────────────────────────────────────────────────────
class ElfToonSource(BaseMangaSource):
    id = "elftoon"
    name = "Elf Toon"
    base_url = "https://elftoon.net"
    genres = [
        "Action", "Adventure", "Comedy", "Drama", "Fantasy", "Martial Arts",
        "Romance", "Sci-Fi", "Supernatural", "Isekai", "Reincarnation", "System",
    ]

    def _build_browse_url(self, page: int = 1, sort: str = "popular", genre: str = "", status: str = "") -> str:
        params = {"sort": sort, "page": str(max(1, page))}
        if genre:
            params["genre"] = genre.strip().lower().replace(" ", "-")
        if status:
            params["status"] = status.strip().lower()
        return f"{self.base_url}/series?{urllib.parse.urlencode(params)}"

    def get_popular(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(self._build_browse_url(page=page, sort="popular"))

    def get_latest(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(self._build_browse_url(page=page, sort="latest"))

    def search(self, query: str, page: int = 1) -> Dict[str, Any]:
        trimmed = query.strip()
        if not trimmed:
            return self.get_popular(page)
        qs = urllib.parse.urlencode({"q": trimmed, "page": str(max(1, page))})
        return self._fetch_list(f"{self.base_url}/series?{qs}")

    def browse(self, page: int = 1, sort: str = "latest", genre: str = "", status: str = "") -> Dict[str, Any]:
        sort_map = {
            "popular": "popular",
            "latest": "latest",
            "newest": "newest",
            "recently_added": "newest",
            "alphabetical": "title",
            "rating": "rating",
        }
        return self._fetch_list(
            self._build_browse_url(page=page, sort=sort_map.get(sort, "popular"), genre=genre, status=status)
        )

    def _fetch_list(self, url: str) -> Dict[str, Any]:
        soup = _make_soup(self.fetch_html(url))
        items: List[Dict[str, Any]] = []
        by_url: Dict[str, Dict[str, Any]] = {}
        for el in soup.select("[data-card-set-item], div[data-series-id], a[href*='/series/comic/']"):
            anchor = el if el.name == "a" else el.select_one("a[href*='/series/comic/']")
            if not anchor:
                continue
            raw_href = anchor.get("href", "")
            if "/series/comic/" not in raw_href or "/chapter/" in raw_href:
                continue
            clean_url = _absolutize(raw_href.split("?", 1)[0], self.base_url)
            img = el.select_one("img") or anchor.select_one("img")
            cover = _img_attr(img, self.base_url)
            if clean_url in by_url:
                if not by_url[clean_url].get("coverUrl") and cover:
                    by_url[clean_url]["coverUrl"] = cover
                continue
            title_el = el.select_one("h3, h2, [data-series-title]")
            title = (
                (title_el.get_text(strip=True) if title_el else "")
                or (img.get("alt", "").strip() if img else "")
                or anchor.get_text(strip=True)
            )
            if not title:
                continue
            latest_el = el.select_one("a[href*='/chapter/']")
            latest = latest_el.get_text(strip=True) if latest_el else None
            entry = {
                "id": self._manga_id(clean_url),
                "sourceId": self.id,
                "sourceName": self.name,
                "url": clean_url,
                "title": title,
                "coverUrl": cover,
                "latestChapter": latest,
                "contentType": "MANHUA",
            }
            by_url[clean_url] = entry
            items.append(entry)
        has_next = len(items) >= 20
        return {"items": items, "hasNextPage": has_next}

    def get_details(self, manga_url: str) -> Dict[str, Any]:
        absolute = _absolutize(manga_url, self.base_url)
        soup = _make_soup(self.fetch_html(absolute))
        title_el = soup.select_one("h1:not(.noscript-title)")
        title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            og_t = soup.select_one("meta[property='og:title']")
            title = (og_t.get("content", "").split(" | Elf Toon")[0].strip()) if og_t else "Untitled"
        slug = absolute.split("/series/comic/")[-1].split("/")[0].split("?")[0]
        covers = [
            _img_attr(img, self.base_url)
            for img in soup.select("img")
        ]
        covers = [c for c in covers if "/uploads/series/" in c and "logo" not in c.rsplit("/", 1)[-1].lower()]
        cover = next((c for c in covers if slug and f"/{slug}/" in c), covers[0] if covers else "")
        if not cover:
            og_img = _extract_og_meta(soup, "og:image")
            if og_img:
                cover = _decode_next_image_url(_absolutize(og_img, self.base_url), self.base_url)
        desc_el = soup.select_one("div[role=tabpanel] p, p.text-muted-foreground, div.prose")
        description = desc_el.get_text(strip=True) if desc_el else ""
        genres = list(dict.fromkeys(
            a.get_text(strip=True)
            for a in soup.select("a[href*='/series?genre='], a[href*='/genre/']")
            if a.get_text(strip=True)
        ))
        chapters = self._parse_chapters(soup, absolute)
        status_el = soup.select_one("[data-status], .status, .series-status, span:-soup-contains('Ongoing'), span:-soup-contains('Completed'), span:-soup-contains('Hiatus'), span:-soup-contains('Cancelled')")
        status_text = status_el.get_text(" ", strip=True) if status_el else ""
        return {
            "id": self._manga_id(absolute),
            "sourceId": self.id,
            "sourceName": self.name,
            "url": absolute,
            "title": title,
            "coverUrl": cover,
            "description": _clean_description(description),
            "status": _parse_status(status_text),
            "contentType": _infer_content_type(genres, title, "MANHUA"),
            "genres": genres,
            "latestChapter": chapters[0]["name"] if chapters else None,
            "chapterCount": len(chapters),
            "chapters": chapters,
        }

    def _parse_chapters(self, soup: BeautifulSoup, manga_url: str) -> List[Dict[str, Any]]:
        manga_id = self._manga_id(manga_url)
        out: List[Dict[str, Any]] = []
        seen = set()
        for a in soup.select("a[href*='/series/comic/'][href*='/chapter/']"):
            href = _absolutize(a.get("href", "").split("?", 1)[0], self.base_url)
            raw_name = a.get_text(strip=True)
            if not raw_name or raw_name.lower() == "start reading" or href in seen:
                continue
            seen.add(href)
            ch_num = _parse_chapter_number(href)
            if ch_num is None:
                ch_num = _parse_chapter_number(raw_name)
            if ch_num is not None and "chapter" not in raw_name.lower():
                fmt = str(int(ch_num)) if ch_num.is_integer() else str(ch_num)
                name = f"Chapter {fmt}"
            else:
                name = raw_name
            out.append({
                "id": f"{self.id}:{urllib.parse.urlparse(href).path.strip('/')}",
                "mangaId": manga_id,
                "sourceId": self.id,
                "url": href,
                "name": name,
                "number": ch_num,
            })
        out.sort(key=lambda c: c["number"] if c["number"] is not None else -1.0, reverse=True)
        return out

    def get_chapter_pages(self, chapter_url: str) -> List[Dict[str, Any]]:
        absolute = _absolutize(chapter_url, self.base_url)
        html = self.fetch_html(absolute)
        normalized_html = html.replace("\\/", "/")
        rsc_matches = re.findall(
            r"(/uploads/series/[^\"'\\<>\s]+/p[0-9]*-[^\"'\\<>\s]+\.(?:webp|jpg|jpeg|png|avif))",
            normalized_html,
            flags=re.IGNORECASE,
        )
        seen = set()
        pages: List[str] = []
        for path in rsc_matches:
            u = _absolutize(path, self.base_url)
            if u and u not in seen:
                seen.add(u)
                pages.append(u)
        if not pages:
            soup = _make_soup(html)
            for img in soup.select("img[src*='/uploads/series/'], img[data-src*='/uploads/series/'], img[srcset*='/uploads/series/']"):
                u = _img_attr(img, self.base_url)
                if _is_page_image_url(u) and u not in seen:
                    seen.add(u)
                    pages.append(u)
        return _to_pages(pages)

    def _manga_id(self, url: str) -> str:
        slug = url.split("/series/comic/")[-1].split("/")[0].split("?")[0]
        return f"{self.id}:{slug}"


# ─────────────────────────────────────────────────────────────────────────────
# 3. Asura Scans (https://asurascans.com)
# ─────────────────────────────────────────────────────────────────────────────
class AsuraScansSource(BaseMangaSource):
    id = "asura"
    name = "Asura Scans"
    base_url = "https://asurascans.com"
    genres = [
        "Action", "Adventure", "Comedy", "Drama", "Fantasy", "Martial Arts",
        "Mystery", "Psychological", "Romance", "School Life", "Sci-Fi", "Seinen",
        "Shounen", "Supernatural", "Tragedy", "Isekai", "Reincarnation", "System",
        "Regression", "Murim", "Magic", "Tower",
    ]

    def _normalize_url(self, url: str) -> str:
        """Rewrite legacy asuracomic.net URLs to asurascans.com (old domain redirects to homepage)."""
        raw = _absolutize(url, self.base_url)
        if not raw:
            return ""
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").lower()
        if host == "asuracomic.net" or host.endswith(".asuracomic.net"):
            return urllib.parse.urlunparse(parsed._replace(scheme="https", netloc="asurascans.com"))
        return raw

    def _fetch_asura_html(self, url: str, timeout: int = 15) -> str:
        target = self._normalize_url(url)
        sess = self._get_session()
        resp = sess.get(
            target,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=timeout,
            allow_redirects=True,
        )
        if resp.status_code == 403 and "just a moment" in (resp.text or "").lower():
            raise RuntimeError("Asura Scans is temporarily protected by Cloudflare verification. Please retry shortly or pick another source.")
        resp.raise_for_status()
        resp.encoding = "utf-8"
        return resp.text

    def get_popular(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(f"{self.base_url}/browse?sort=popular&page={page}")

    def get_latest(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(f"{self.base_url}/browse?sort=latest&page={page}")

    def search(self, query: str, page: int = 1) -> Dict[str, Any]:
        trimmed = query.strip()
        if not trimmed:
            return self.get_popular(page)
        qs = urllib.parse.urlencode({"search": trimmed, "page": str(page)})
        return self._fetch_list(f"{self.base_url}/browse?{qs}")

    def browse(self, page: int = 1, sort: str = "latest", genre: str = "", status: str = "") -> Dict[str, Any]:
        sort_map = {
            "popular": "popular",
            "rating": "rating",
            "latest": "latest",
            "newest": "newest",
            "recently_added": "newest",
            "alphabetical": "name",
        }
        params: Dict[str, str] = {"sort": sort_map.get(sort, "latest"), "page": str(page)}
        if genre.strip():
            params["genres"] = _slugify_genre(genre)
        if status.strip():
            st = status.strip().lower()
            if st in ("ongoing", "completed", "hiatus", "dropped"):
                params["status"] = st
        return self._fetch_list(f"{self.base_url}/browse?{urllib.parse.urlencode(params)}")

    def _fetch_list(self, url: str) -> Dict[str, Any]:
        soup = _make_soup(self._fetch_asura_html(url))
        items: List[Dict[str, Any]] = []
        seen = set()
        # Use .series-card exclusively so nav/banner links aren't duplicated
        cards = soup.select(".series-card")
        if not cards:
            cards = soup.select("div.group:has(a[href*='/comics/'])")
        for el in cards:
            anchor = el.select_one("a[href*='/comics/']")
            if not anchor:
                continue
            href = self._normalize_url(anchor.get("href", ""))
            if "/comics/" not in href or "/chapter/" in href or href in seen:
                continue
            title_el = el.select_one("h3, h2")
            img = el.select_one("img")
            title = (
                (title_el.get_text(strip=True) if title_el else "")
                or (img.get("alt", "").strip() if img else "")
            )
            if not title:
                continue
            seen.add(href)
            cover = _img_attr(img, self.base_url)
            lat_el = el.select_one("a[href*='/chapter/']")
            latest_ch = lat_el.get_text(" ", strip=True) if lat_el else None
            items.append({
                "id": self._manga_id(href),
                "sourceId": self.id,
                "sourceName": self.name,
                "url": href,
                "title": title,
                "coverUrl": cover,
                "latestChapter": latest_ch,
                "contentType": "MANHWA",
            })
        has_next = soup.select_one("a[rel='next'], a[aria-label*='Next' i]") is not None or len(items) >= 24
        return {"items": items, "hasNextPage": has_next}

    def get_details(self, manga_url: str) -> Dict[str, Any]:
        absolute = self._normalize_url(manga_url)
        soup = _make_soup(self._fetch_asura_html(absolute))
        title_el = soup.select_one("h1")
        title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            og_t = _extract_og_meta(soup, "og:title")
            title = og_t.split(" | Asura")[0].strip() if og_t else "Untitled"

        slug = urllib.parse.urlparse(absolute).path.strip("/").split("comics/")[-1].split("/")[0]
        slug_base = re.sub(r"-[a-f0-9]{6,}$", "", slug)

        # Prefer cover matching the current series slug (avoid related-series thumbnails)
        cover = ""
        cover_imgs = [_img_attr(img, self.base_url) for img in soup.select("img[src*='/covers/'], img[data-src*='/covers/']")]
        if slug_base:
            cover = next((c for c in cover_imgs if slug_base in c.lower()), "")
        if not cover and cover_imgs:
            cover = cover_imgs[0]
        if not cover:
            og_img = _extract_og_meta(soup, "og:image")
            cover = _absolutize(og_img, self.base_url) if og_img else ""

        meta_desc = soup.select_one("meta[name='description']")
        description = (meta_desc.get("content") or "").strip() if meta_desc else ""
        if not description:
            for p in soup.select("main p, p.text-sm"):
                txt = p.get_text(" ", strip=True)
                if len(txt) > 50 and "discord" not in txt.lower():
                    description = txt
                    break

        genres = list(dict.fromkeys(
            a.get_text(strip=True)
            for a in soup.select("a[href*='genre']")
            if a.get_text(strip=True) and len(a.get_text(strip=True)) <= 32
        ))

        status = "UNKNOWN"
        for el in soup.select("span, div, button"):
            if el.find(["span", "div", "a", "p"]):
                continue
            txt = el.get_text(strip=True).lower()
            if txt in ("ongoing", "completed", "hiatus", "dropped", "cancelled", "season end"):
                status = _parse_status("on hold" if txt == "season end" else txt)
                break

        chapters = self._parse_chapters(soup, absolute)
        return {
            "id": self._manga_id(absolute),
            "sourceId": self.id,
            "sourceName": self.name,
            "url": absolute,
            "title": title,
            "coverUrl": cover,
            "description": _clean_description(description),
            "status": status,
            "contentType": _infer_content_type(genres, title, "MANHWA"),
            "genres": genres,
            "latestChapter": chapters[0]["name"] if chapters else None,
            "chapterCount": len(chapters),
            "chapters": chapters,
        }

    def get_chapters(self, manga_url: str) -> List[Dict[str, Any]]:
        absolute = self._normalize_url(manga_url)
        soup = _make_soup(self._fetch_asura_html(absolute))
        return self._parse_chapters(soup, absolute)

    def _parse_chapters(self, soup: BeautifulSoup, manga_url: str) -> List[Dict[str, Any]]:
        manga_id = self._manga_id(manga_url)
        slug = urllib.parse.urlparse(manga_url).path.strip("/").split("comics/")[-1].split("/")[0].lower()
        out: List[Dict[str, Any]] = []
        seen = set()
        for a in soup.select("a[href*='/comics/'][href*='/chapter/']"):
            href = self._normalize_url(a.get("href", ""))
            # Ensure chapter belongs to THIS comic (exclude sidebar/trending links)
            if slug and f"/comics/{slug}/chapter/" not in href.lower():
                continue
            raw_name = a.get_text(" ", strip=True)
            if not raw_name or raw_name.lower() in ("first chapter", "latest chapter", "start reading"):
                continue
            if href in seen:
                continue
            seen.add(href)
            ch_num = _parse_chapter_number(href)
            if ch_num is None:
                ch_num = _parse_chapter_number(raw_name)
            fmt = (str(int(ch_num)) if ch_num.is_integer() else str(ch_num)) if ch_num is not None else ""
            name = (
                f"Chapter {fmt} - {raw_name}"
                if ch_num is not None and not raw_name.lower().startswith("chapter")
                else raw_name
            )
            out.append({
                "id": f"{self.id}:{urllib.parse.urlparse(href).path.strip('/')}",
                "mangaId": manga_id,
                "sourceId": self.id,
                "url": href,
                "name": name,
                "number": ch_num,
            })
        out.sort(key=lambda c: c["number"] if c["number"] is not None else -1.0, reverse=True)
        return out

    def get_chapter_pages(self, chapter_url: str) -> List[Dict[str, Any]]:
        import html as html_lib
        absolute = self._normalize_url(chapter_url)
        raw_html = self._fetch_asura_html(absolute)
        unescaped = html_lib.unescape(raw_html)

        # 1. Extract URLs from Astro ChapterReader JSON props (supports both /chapters/ and /chapters-merged/)
        pages: List[str] = []
        soup = _make_soup(raw_html)
        island = soup.select_one("astro-island[component-url*='ChapterReader']")
        if island and island.get("props"):
            try:
                props = json.loads(island.get("props"))
                def _walk(obj):
                    if isinstance(obj, str):
                        if obj.startswith("https://") and ("/chapters/" in obj or "/chapters-merged/" in obj) and _is_page_image_url(obj):
                            pages.append(obj)
                    elif isinstance(obj, list):
                        for item in obj:
                            _walk(item)
                    elif isinstance(obj, dict):
                        for v in obj.values():
                            _walk(v)
                _walk(props)
            except Exception:
                pass

        # 2. Regex scan for CDN chapter images in unescaped HTML
        if not pages:
            cdn_matches = re.findall(
                r"https://cdn\.asurascans\.com/asura-images/(?:chapters|chapters-merged)/[^\"'\\<>\s&]+\.(?:webp|jpg|jpeg|png|avif)",
                unescaped,
                flags=re.IGNORECASE,
            )
            pages = [u for u in cdn_matches if _is_page_image_url(u)]

        # 3. Fallback to chapter <img> tags
        if not pages:
            for img in soup.select("img[src*='/chapters'], img[data-src*='/chapters'], img[srcset*='/chapters']"):
                u = _img_attr(img, self.base_url)
                if _is_page_image_url(u):
                    pages.append(u)

        return _to_pages(list(dict.fromkeys(pages)))

    def _manga_id(self, url: str) -> str:
        slug = urllib.parse.urlparse(url).path.strip("/").split("comics/")[-1].split("/")[0]
        return f"{self.id}:{slug}"


# ─────────────────────────────────────────────────────────────────────────────
# 4. Flame Comics (https://flamecomics.xyz)
# ─────────────────────────────────────────────────────────────────────────────
class FlameComicsSource(BaseMangaSource):
    id = "flamecomics"
    name = "Flame Comics"
    base_url = "https://flamecomics.xyz"
    cdn_base = "https://cdn.flamecomics.xyz"
    genres = [
        "Action", "Adventure", "Cultivation", "Fantasy", "Martial Arts",
        "Magic", "Comedy", "Drama", "Shounen", "Supernatural",
    ]

    def _extract_next_data(self, html: str) -> Optional[Dict[str, Any]]:
        soup = _make_soup(html)
        script = soup.select_one("script#__NEXT_DATA__")
        if script and script.string:
            try:
                return json.loads(script.string)
            except Exception:
                pass
        match = re.search(
            r'<script\s+id="__NEXT_DATA__"\s+type="application/json">([^<]+)</script>',
            html,
        )
        if match:
            try:
                return json.loads(match.group(1))
            except Exception:
                return None
        return None

    def get_popular(self, page: int = 1) -> Dict[str, Any]:
        url = f"{self.base_url}/browse?order=popular"
        if page > 1:
            url = f"{url}&page={page}"
        return self._fetch_series_list(url)

    def get_latest(self, page: int = 1) -> Dict[str, Any]:
        url = f"{self.base_url}/browse?order=latest"
        if page > 1:
            url = f"{url}&page={page}"
        return self._fetch_series_list(url)

    def search(self, query: str, page: int = 1) -> Dict[str, Any]:
        trimmed = query.strip()
        if not trimmed:
            return self.get_popular(page)
        params: Dict[str, Any] = {"search": trimmed}
        if page > 1:
            params["page"] = str(page)
        return self._fetch_series_list(f"{self.base_url}/browse?{urllib.parse.urlencode(params)}")

    def get_by_genre(self, genre: str, page: int = 1) -> Dict[str, Any]:
        slug = _slugify_genre(genre)
        url = f"{self.base_url}/genre/{slug}"
        if page > 1:
            url = f"{url}?page={page}"
        return self._fetch_series_list(url)

    def browse(self, page: int = 1, sort: str = "latest", genre: str = "", status: str = "") -> Dict[str, Any]:
        if genre.strip():
            return self.get_by_genre(genre, page)
        order_map = {
            "popular": "popular",
            "rating": "popular",
            "latest": "latest",
            "newest": "new",
            "recently_added": "new",
            "alphabetical": "alphabetical",
        }
        order = order_map.get(sort, "latest")
        url = f"{self.base_url}/browse?order={order}"
        if page > 1:
            url = f"{url}&page={page}"
        return self._fetch_series_list(url)

    def _fetch_series_list(self, url: str) -> Dict[str, Any]:
        html = self.fetch_html(url)
        nd = self._extract_next_data(html) or {}
        props = nd.get("props") if isinstance(nd.get("props"), dict) else {}
        page_props = props.get("pageProps") if isinstance(props.get("pageProps"), dict) else {}
        series_list = page_props.get("series") or []
        items: List[Dict[str, Any]] = []
        for obj in series_list:
            if not isinstance(obj, dict):
                continue
            sid = str(obj.get("series_id") or "").strip()
            title = str(obj.get("title") or "").strip()
            if not sid or not title:
                continue
            cov_file = str(obj.get("cover") or "").strip()
            cover = (
                self._cdn_url(cov_file)
                if (cov_file.startswith(("http://", "https://", "//", "/")))
                else (f"{self.cdn_base}/uploads/images/series/{sid}/{cov_file}" if cov_file else "")
            )
            t_str = str(obj.get("type") or "").lower()
            ctype = _infer_content_type([t_str], title, "MANHUA")
            items.append({
                "id": f"{self.id}:{sid}",
                "sourceId": self.id,
                "sourceName": self.name,
                "url": f"{self.base_url}/series/{sid}",
                "title": title,
                "coverUrl": cover,
                "contentType": ctype,
            })
        has_next = bool(page_props.get("hasNextPage")) or len(items) >= 24
        return {"items": items, "hasNextPage": has_next}

    def _extract_series_id(self, url: str, series_obj: Optional[Dict[str, Any]] = None) -> str:
        if series_obj and series_obj.get("series_id") is not None:
            sid = str(series_obj.get("series_id")).strip()
            if sid:
                return sid
        if "/series/" in url:
            return url.split("/series/", 1)[1].split("/", 1)[0].split("?", 1)[0].strip()
        return url.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0].strip()

    def get_details(self, manga_url: str) -> Dict[str, Any]:
        absolute = _absolutize(manga_url, self.base_url)
        html = self.fetch_html(absolute)
        soup = _make_soup(html)
        nd = self._extract_next_data(html) or {}
        props = nd.get("props") if isinstance(nd.get("props"), dict) else {}
        page_props = props.get("pageProps") if isinstance(props.get("pageProps"), dict) else {}
        series_obj = page_props.get("series") if isinstance(page_props.get("series"), dict) else {}

        title = str(series_obj.get("title") or "").strip()
        if not title:
            h1 = soup.select_one("h1")
            title = h1.get_text(strip=True) if h1 else ""
        if not title:
            og_title = _extract_og_meta(soup, "og:title")
            if og_title:
                title = og_title.removesuffix(" - Flame Comics").strip()
        if not title:
            title = "Untitled"

        sid = self._extract_series_id(absolute, series_obj)
        cov_file = str(series_obj.get("cover") or "").strip()
        cover = (
            self._cdn_url(cov_file)
            if cov_file.startswith(("http://", "https://", "//", "/"))
            else (f"{self.cdn_base}/uploads/images/series/{sid}/{cov_file}" if cov_file else "")
        )
        if not cover:
            cover = _extract_og_meta(soup, "og:image")

        description = str(series_obj.get("description") or "").strip()
        if not description:
            meta_desc = soup.select_one("meta[name='description']")
            description = meta_desc.get("content", "").strip() if meta_desc and meta_desc.get("content") else ""

        authors = series_obj.get("author") or []
        if isinstance(authors, list):
            author = str(authors[0]).strip() if authors else ""
        else:
            author = str(authors).strip()

        tags = series_obj.get("tags") or []
        genres = [str(t) for t in tags if t] if isinstance(tags, list) else []

        # Flame Comics stores chapters at pageProps.chapters (top-level), NOT inside pageProps.series.
        chapters_array = page_props.get("chapters")
        if not isinstance(chapters_array, list):
            chapters_array = series_obj.get("chapters") if isinstance(series_obj.get("chapters"), list) else []
        chapters = self._parse_chapters(chapters_array, sid)

        t_str = str(series_obj.get("type") or "").lower()
        if "manhwa" in t_str:
            ctype = "MANHWA"
        elif "manga" in t_str:
            ctype = "MANGA"
        elif "manhua" in t_str:
            ctype = "MANHUA"
        else:
            ctype = _infer_content_type(genres, title, "MANHUA")

        return {
            "id": f"{self.id}:{sid}",
            "sourceId": self.id,
            "sourceName": self.name,
            "url": f"{self.base_url}/series/{sid}",
            "title": title,
            "coverUrl": cover,
            "description": _clean_description(description),
            "author": author,
            "status": _parse_status(series_obj.get("status")),
            "contentType": ctype,
            "genres": genres,
            "latestChapter": chapters[0]["name"] if chapters else None,
            "chapterCount": len(chapters),
            "chapters": chapters,
        }

    def get_chapters(self, manga_url: str) -> List[Dict[str, Any]]:
        absolute = _absolutize(manga_url, self.base_url)
        html = self.fetch_html(absolute)
        nd = self._extract_next_data(html)
        if not isinstance(nd, dict):
            raise RuntimeError(f"Could not find __NEXT_DATA__ for {absolute}")

        props = nd.get("props") if isinstance(nd.get("props"), dict) else {}
        page_props = props.get("pageProps")
        if not isinstance(page_props, dict):
            raise RuntimeError(f"Could not find pageProps in NEXT_DATA for {absolute}")

        series_obj = page_props.get("series") if isinstance(page_props.get("series"), dict) else {}
        # Chapters live at pageProps.chapters (top-level), NOT inside pageProps.series.
        chapters_array = page_props.get("chapters")
        if not isinstance(chapters_array, list):
            chapters_array = series_obj.get("chapters") if isinstance(series_obj.get("chapters"), list) else None
        if chapters_array is None:
            raise RuntimeError(f"Could not find chapters array in pageProps for {absolute}")

        sid = self._extract_series_id(absolute, series_obj)
        return self._parse_chapters(chapters_array, sid)

    def _parse_chapters(self, chapters_array: List[Any], sid: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        for obj in chapters_array:
            if not isinstance(obj, dict):
                continue
            ch_raw = "" if obj.get("chapter") is None else str(obj.get("chapter")).strip()
            ch_title = "" if obj.get("title") is None else str(obj.get("title")).strip()
            token = "" if obj.get("token") is None else str(obj.get("token")).strip()
            if not token:
                continue
            try:
                ch_num: Optional[float] = float(ch_raw) if ch_raw else None
            except ValueError:
                ch_num = None
            ch_str = (str(int(ch_num)) if ch_num.is_integer() else str(ch_num)) if ch_num is not None else ch_raw
            name = f"Chapter {ch_str}" + (f": {ch_title}" if ch_title else "")
            ch_url = f"{self.base_url}/series/{sid}/{token}"
            if ch_url in seen:
                continue
            seen.add(ch_url)
            out.append({
                "id": f"{self.id}:{sid}/{token}",
                "mangaId": f"{self.id}:{sid}",
                "sourceId": self.id,
                "url": ch_url,
                "name": name,
                "number": ch_num,
            })
        out.sort(key=lambda c: c["number"] if c["number"] is not None else -1.0, reverse=True)
        return out

    def _cdn_url(self, raw_url: str) -> str:
        u = raw_url.strip()
        if u.startswith("http://") or u.startswith("https://"):
            return u
        if u.startswith("//"):
            return "https:" + u
        if not u.startswith("/"):
            u = "/" + u
        return f"{self.cdn_base}{u}"

    def _find_chapter_obj(self, page_props: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if isinstance(page_props.get("chapter"), dict):
            return page_props["chapter"]
        data_obj = page_props.get("data")
        if isinstance(data_obj, dict) and isinstance(data_obj.get("chapter"), dict):
            return data_obj["chapter"]
        if isinstance(page_props.get("chapterData"), dict):
            return page_props["chapterData"]
        for key, val in page_props.items():
            if "chapter" in key.lower() and isinstance(val, dict):
                return val
        return None

    def get_chapter_pages(self, chapter_url: str) -> List[Dict[str, Any]]:
        absolute = _absolutize(chapter_url, self.base_url)
        html = self.fetch_html(absolute)
        nd = self._extract_next_data(html) or {}
        page_props = nd.get("props", {}).get("pageProps") if isinstance(nd.get("props"), dict) else {}
        if not isinstance(page_props, dict):
            page_props = {}

        ch_obj = self._find_chapter_obj(page_props) or {}
        sid = self._extract_series_id(absolute, ch_obj)
        token = str(ch_obj.get("token") or absolute.rstrip("/").rsplit("/", 1)[-1]).strip()

        pages: List[str] = []

        # 1. Primary format: chapter.images as object keyed by page index
        images_obj = ch_obj.get("images")
        if isinstance(images_obj, dict):
            def _sort_key(kv: Tuple[str, Any]) -> Tuple[int, Any]:
                k = str(kv[0])
                m_num = re.search(r"([0-9]+)$", k)
                return (0, int(m_num.group(1))) if m_num else (1, k)

            for _, val in sorted(images_obj.items(), key=_sort_key):
                fname = str(val.get("name")).strip() if isinstance(val, dict) and val.get("name") else ""
                if fname:
                    pages.append(f"{self.cdn_base}/uploads/images/series/{sid}/{token}/{fname}")

        # 2. Fallback: chapter.pages array of objects
        if not pages and isinstance(ch_obj.get("pages"), list):
            for page_el in ch_obj["pages"]:
                if not isinstance(page_el, dict):
                    continue
                url = page_el.get("url") or page_el.get("image_url") or page_el.get("src")
                if url and str(url).strip():
                    pages.append(self._cdn_url(str(url)))

        # 3. Fallback: chapter.page_urls array of strings
        if not pages and isinstance(ch_obj.get("page_urls"), list):
            for url_el in ch_obj["page_urls"]:
                if url_el and str(url_el).strip():
                    pages.append(self._cdn_url(str(url_el)))

        # 4. Fallback: chapter.images as array of objects
        if not pages and isinstance(images_obj, list):
            for img_el in images_obj:
                if not isinstance(img_el, dict):
                    continue
                raw_url = img_el.get("url") or img_el.get("src")
                if raw_url and str(raw_url).strip():
                    pages.append(self._cdn_url(str(raw_url)))
                elif img_el.get("name") and str(img_el.get("name")).strip():
                    fname = str(img_el["name"]).strip()
                    pages.append(f"{self.cdn_base}/uploads/images/series/{sid}/{token}/{fname}")

        # 5. Fallback: preload image links in HTML
        if not pages:
            pages = list(dict.fromkeys(
                re.findall(
                    r"https://cdn\.flamecomics\.xyz/uploads/images/series/[^\"'\s]+\.(?:jpg|jpeg|webp|png|avif)",
                    html,
                )
            ))

        if not pages:
            raise RuntimeError(f"No reader pages found for {absolute}")

        return [{"index": i, "imageUrl": u} for i, u in enumerate(pages)]


# ─────────────────────────────────────────────────────────────────────────────
# 5. Manganato (https://www.manganato.gg)
# ─────────────────────────────────────────────────────────────────────────────
class ManganatoSource(BaseMangaSource):
    id = "manganato"
    name = "Manganato"
    base_url = "https://www.manganato.gg"
    genres = [
        "Action", "Adventure", "Comedy", "Drama", "Fantasy", "Harem", "Historical",
        "Horror", "Isekai", "Josei", "Martial Arts", "Mystery", "Psychological",
        "Romance", "School Life", "Sci-Fi", "Seinen", "Shoujo", "Shounen",
        "Slice of Life", "Sports", "Supernatural", "Tragedy", "Webtoons",
    ]

    def get_popular(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(f"{self.base_url}/manga-list/hot-manga?page={page}")

    def get_latest(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(f"{self.base_url}/manga-list/latest-manga?page={page}")

    def search(self, query: str, page: int = 1) -> Dict[str, Any]:
        trimmed = query.strip()
        if not trimmed:
            return self.get_popular(page)
        formatted = re.sub(r"[^a-zA-Z0-9]+", "_", trimmed)
        try:
            return self._fetch_list(f"{self.base_url}/search/story/{formatted}?page={page}")
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 403:
                raise
            return self._search_catalog_fallback(trimmed, page)

    def _search_catalog_fallback(self, query: str, page: int) -> Dict[str, Any]:
        tokens = [t for t in query.lower().split() if t]
        base_page = (max(0, page - 1) * 2) + 1
        urls = [
            f"{self.base_url}/manga-list/hot-manga?page={base_page}",
            f"{self.base_url}/manga-list/latest-manga?page={base_page}",
        ]
        all_items: List[Dict[str, Any]] = []
        seen = set()
        for u in urls:
            try:
                res = self._fetch_list(u)
                for it in res["items"]:
                    if it["id"] not in seen:
                        seen.add(it["id"])
                        all_items.append(it)
            except Exception:
                continue
        matched = [it for it in all_items if all(tok in it["title"].lower() for tok in tokens)]
        return {"items": matched, "hasNextPage": page < 5 and bool(matched)}

    def browse(self, page: int = 1, sort: str = "latest", genre: str = "", status: str = "") -> Dict[str, Any]:
        if genre.strip():
            slug = _slugify_genre(genre)
            return self._fetch_list(f"{self.base_url}/genre/{slug}?page={page}")
        path = "hot-manga" if sort in ("popular", "rating") else ("new-manga" if sort in ("newest", "recently_added") else "latest-manga")
        return self._fetch_list(f"{self.base_url}/manga-list/{path}?page={page}")

    def _fetch_list(self, url: str) -> Dict[str, Any]:
        soup = _make_soup(self.fetch_html(url))
        items: List[Dict[str, Any]] = []
        seen = set()
        sel = ".list-comic-item-wrap, .list-story-item-wrap, .content-genres-item, .itemupdate, .search-story-item"
        for el in soup.select(sel):
            link = el.select_one("h3 a, a.list-story-item, a.cover, .genres-item-name, a.item-title, a[href*='/manga/']")
            if not link:
                continue
            href = _absolutize(link.get("href", ""), self.base_url)
            if "/manga/" not in href or "/chapter-" in href or href in seen:
                continue
            h3a = el.select_one("h3 a")
            title = (
                (h3a.get_text(strip=True) if h3a else "")
                or link.get("title", "").strip()
                or link.get_text(strip=True)
            )
            if not title:
                continue
            seen.add(href)
            cover = _img_attr(el.select_one("img"), self.base_url)
            lat_el = el.select_one(".list-story-item-wrap-chapter, a[href*='/chapter-']")
            items.append({
                "id": self._manga_id(href),
                "sourceId": self.id,
                "sourceName": self.name,
                "url": href,
                "title": title,
                "coverUrl": cover,
                "latestChapter": lat_el.get_text(strip=True) if lat_el else None,
                "contentType": "MANGA",
            })
        return {"items": items, "hasNextPage": len(items) >= 12}

    def get_details(self, manga_url: str) -> Dict[str, Any]:
        absolute = _absolutize(manga_url, self.base_url)
        soup = _make_soup(self.fetch_html(absolute))
        title_el = soup.select_one("ul.manga-info-text h1, .story-info-right h1, h1")
        title = title_el.get_text(strip=True) if title_el else "Untitled"
        og = soup.select_one("meta[property='og:image'], meta[name='twitter:image']")
        cover = og.get("content", "").strip() if og else ""
        if not cover or "default_nato" in cover or "logo" in cover:
            cover = _img_attr(soup.select_one(".manga-info-pic img, .story-info-left img, .panel-story-info img"), self.base_url)
        desc_el = soup.select_one("#contentBox, .panel-story-info-description, #panel-story-info-description")
        description = desc_el.get_text(strip=True).removeprefix("Description :").strip() if desc_el else ""
        genres = [a.get_text(strip=True) for a in soup.select("li.genres a, tr td.table-value a[href*='genre']") if a.get_text(strip=True)]
        chapters = self._parse_chapters(soup, absolute)
        return {
            "id": self._manga_id(absolute),
            "sourceId": self.id,
            "sourceName": self.name,
            "url": absolute,
            "title": title,
            "coverUrl": cover,
            "description": _clean_description(description),
            "status": "ONGOING",
            "contentType": _infer_content_type(genres, title, "MANGA"),
            "genres": genres,
            "latestChapter": chapters[0]["name"] if chapters else None,
            "chapterCount": len(chapters),
            "chapters": chapters,
        }

    def _fetch_chapters_api(self, manga_url: str) -> Optional[List[Dict[str, Any]]]:
        slug = urllib.parse.urlparse(manga_url).path.strip("/").split("manga/")[-1].split("/")[0]
        if not slug:
            return None
        try:
            resp = self._get_session().get(
                f"{self.base_url}/api/manga/{slug}/chapters",
                headers={"Accept": "application/json", "Referer": manga_url},
                timeout=12,
            )
            if not resp.ok:
                return None
            data = resp.json()
            inner = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else {}
            chapters_raw = inner.get("chapters")
            if not (isinstance(data, dict) and data.get("success") and isinstance(chapters_raw, list)):
                return None
            out: List[Dict[str, Any]] = []
            seen = set()
            for obj in chapters_raw:
                if not isinstance(obj, dict):
                    continue
                ch_slug = str(obj.get("chapter_slug") or "").strip()
                ch_name = str(obj.get("chapter_name") or "").strip()
                if not ch_slug or not ch_name:
                    continue
                ch_url = f"{self.base_url}/manga/{slug}/{ch_slug}"
                if ch_url in seen:
                    continue
                seen.add(ch_url)
                raw_num = obj.get("chapter_num")
                try:
                    ch_num: Optional[float] = float(raw_num) if raw_num is not None else _parse_chapter_number(ch_name)
                except (ValueError, TypeError):
                    ch_num = _parse_chapter_number(ch_name)
                out.append({
                    "id": f"{self.id}:{slug}/{ch_slug}",
                    "mangaId": f"{self.id}:{slug}",
                    "sourceId": self.id,
                    "url": ch_url,
                    "name": ch_name,
                    "number": ch_num,
                })
            if out:
                out.sort(key=lambda c: c["number"] if c["number"] is not None else -1.0, reverse=True)
                return out
        except Exception:
            pass
        return None

    def get_chapters(self, manga_url: str) -> List[Dict[str, Any]]:
        absolute = _absolutize(manga_url, self.base_url)
        # Try JSON API BEFORE fetching full HTML page
        api_chapters = self._fetch_chapters_api(absolute)
        if api_chapters:
            return api_chapters
        soup = _make_soup(self.fetch_html(absolute))
        return self._parse_chapters(soup, absolute)

    def _parse_chapters(self, soup: BeautifulSoup, manga_url: str) -> List[Dict[str, Any]]:
        api_chapters = self._fetch_chapters_api(manga_url)
        if api_chapters:
            return api_chapters
        manga_id = self._manga_id(manga_url)
        out: List[Dict[str, Any]] = []
        seen = set()
        for a in soup.select(".row-content-chapter a, .chapter-list a, ul.row-content-chapter li a"):
            href = _absolutize(a.get("href", ""), self.base_url)
            name = a.get_text(strip=True)
            if not name or not href or href in seen:
                continue
            seen.add(href)
            out.append({
                "id": f"{self.id}:{urllib.parse.urlparse(href).path.strip('/')}",
                "mangaId": manga_id,
                "sourceId": self.id,
                "url": href,
                "name": name,
                "number": _parse_chapter_number(name),
            })
        out.sort(key=lambda c: c["number"] if c["number"] is not None else -1.0, reverse=True)
        return out

    def get_chapter_pages(self, chapter_url: str) -> List[Dict[str, Any]]:
        absolute = _absolutize(chapter_url, self.base_url)
        soup = _make_soup(self.fetch_html(absolute))
        urls = [
            _img_attr(img, self.base_url)
            for img in soup.select(".container-chapter-reader img")
        ]
        urls = list(dict.fromkeys(u for u in urls if _is_page_image_url(u)))
        return _to_pages(urls)

    def _manga_id(self, url: str) -> str:
        slug = urllib.parse.urlparse(url).path.strip("/").split("manga/")[-1].split("/")[0]
        return f"{self.id}:{slug}"


# ─────────────────────────────────────────────────────────────────────────────
# 6. ManhuaScan (https://manhuascan.us)
# ─────────────────────────────────────────────────────────────────────────────
class ManhuaScanSource(BaseMangaSource):
    id = "manhuascan"
    name = "ManhuaScan"
    base_url = "https://manhuascan.us"
    genres = [
        "Action", "Adventure", "Comedy", "Cultivation", "Drama", "Fantasy",
        "Martial Arts", "Mystery", "Reincarnation", "Romance", "Sci-Fi",
        "Supernatural", "System", "Webtoons",
    ]

    def get_popular(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(f"{self.base_url}/popular?page={page}")

    def get_latest(self, page: int = 1) -> Dict[str, Any]:
        return self._fetch_list(f"{self.base_url}/latest?page={page}")

    def search(self, query: str, page: int = 1) -> Dict[str, Any]:
        trimmed = query.strip()
        if not trimmed:
            return self.get_popular(page)
        qs = urllib.parse.urlencode({"q": trimmed, "page": str(page)})
        return self._fetch_list(f"{self.base_url}/search?{qs}")

    def browse(self, page: int = 1, sort: str = "latest", genre: str = "", status: str = "") -> Dict[str, Any]:
        if genre.strip():
            slug = _slugify_genre(genre)
            return self._fetch_list(f"{self.base_url}/genre/{slug}?page={page}")
        path = "popular" if sort in ("popular", "rating") else ("new" if sort in ("newest", "recently_added") else ("alphabet" if sort == "alphabetical" else "latest"))
        return self._fetch_list(f"{self.base_url}/{path}?page={page}")

    def _fetch_list(self, url: str) -> Dict[str, Any]:
        soup = _make_soup(self.fetch_html(url))
        items: List[Dict[str, Any]] = []
        seen = set()
        for el in soup.select(".book-item, .thumb-item-flow, .list-truyen-item-wrap, .page-item-detail, .manga-item, .grid > div"):
            link = el.select_one("h3 a, .title a, a.thumb, a[href*='/manga/'], a[href*='/manhua/']")
            if not link:
                continue
            href = _absolutize(link.get("href", ""), self.base_url)
            if "/chapter-" in href or "/chapter/" in href:
                continue
            img = el.select_one("img")
            title = link.get_text(strip=True) or (img.get("alt", "").strip() if img else "")
            if not title or not href or href in seen:
                continue
            seen.add(href)
            cover = _img_attr(img, self.base_url)
            lat_el = el.select_one("a[href*='/chapter-'], .latest-chapter")
            items.append({
                "id": f"{self.id}:{urllib.parse.urlparse(href).path.strip('/')}",
                "sourceId": self.id,
                "sourceName": self.name,
                "url": href,
                "title": title,
                "coverUrl": cover,
                "latestChapter": lat_el.get_text(strip=True) if lat_el else None,
                "contentType": "MANHUA",
            })
        return {"items": items, "hasNextPage": len(items) >= 12}

    def get_details(self, manga_url: str) -> Dict[str, Any]:
        absolute = _absolutize(manga_url, self.base_url)
        soup = _make_soup(self.fetch_html(absolute))
        title_el = soup.select_one("h1, .detail-title, .book-title")
        title = title_el.get_text(strip=True) if title_el else (_extract_og_meta(soup, "og:title") or "Untitled")
        cover = _img_attr(soup.select_one(".book-cover img, .detail-thumb img, .summary_image img, .thumb img"), self.base_url)
        if not cover:
            og_img = _extract_og_meta(soup, "og:image")
            cover = _absolutize(og_img, self.base_url) if og_img else ""
        desc_el = soup.select_one(".description, .summary__content, #syn-target, .synopsis, p.content")
        description = desc_el.get_text(strip=True) if desc_el else ""
        genres = list(dict.fromkeys(
            a.get_text(strip=True)
            for a in soup.select(".genres-content a, a[href*='/genre/'], .genres a")
            if a.get_text(strip=True)
        ))
        status_el = soup.select_one(".status, .summary-content:-soup-contains('Ongoing'), .summary-content:-soup-contains('Completed')")
        status_text = status_el.get_text(" ", strip=True) if status_el else ""
        chapters = self._parse_chapters(soup, absolute)
        return {
            "id": f"{self.id}:{urllib.parse.urlparse(absolute).path.strip('/')}",
            "sourceId": self.id,
            "sourceName": self.name,
            "url": absolute,
            "title": title,
            "coverUrl": cover,
            "description": _clean_description(description),
            "status": _parse_status(status_text),
            "contentType": "MANHUA",
            "genres": genres,
            "latestChapter": chapters[0]["name"] if chapters else None,
            "chapterCount": len(chapters),
            "chapters": chapters,
        }

    def _parse_chapters(self, soup: BeautifulSoup, manga_url: str) -> List[Dict[str, Any]]:
        manga_id = f"{self.id}:{urllib.parse.urlparse(manga_url).path.strip('/')}"
        out: List[Dict[str, Any]] = []
        seen = set()
        for a in soup.select("ul.chapter-list li a, .list-chapters a, .wp-manga-chapter a"):
            href = _absolutize(a.get("href", ""), self.base_url)
            name = a.get_text(strip=True)
            if not name or not href or href in seen:
                continue
            seen.add(href)
            ch_num = _parse_chapter_number(name)
            if ch_num is None:
                ch_num = _parse_chapter_number(href)
            out.append({
                "id": f"{self.id}:{urllib.parse.urlparse(href).path.strip('/')}",
                "mangaId": manga_id,
                "sourceId": self.id,
                "url": href,
                "name": name,
                "number": ch_num,
            })
        out.sort(key=lambda c: c["number"] if c["number"] is not None else -1.0, reverse=True)
        return out

    def get_chapter_pages(self, chapter_url: str) -> List[Dict[str, Any]]:
        absolute = _absolutize(chapter_url, self.base_url)
        soup = _make_soup(self.fetch_html(absolute))
        urls = [
            _img_attr(img, self.base_url)
            for img in soup.select(".reading-content img, #chapter-images img, .container-chapter-reader img, .chapter-image img")
        ]
        urls = list(dict.fromkeys(u for u in urls if _is_page_image_url(u)))
        return _to_pages(urls)


# ─────────────────────────────────────────────────────────────────────────────
# Manager & Unified Public API
# ─────────────────────────────────────────────────────────────────────────────
_SOURCES: Dict[str, BaseMangaSource] = {
    "manhuaplus": ManhuaPlusSource(),
    "elftoon": ElfToonSource(),
    "asura": AsuraScansSource(),
    "flamecomics": FlameComicsSource(),
    "manganato": ManganatoSource(),
    "manhuascan": ManhuaScanSource(),
}


def _find_source_for_url(url: str) -> Optional[BaseMangaSource]:
    host = _extract_hostname(url)
    if not host:
        return None
    for src_id, domains, _ in _SOURCE_DOMAIN_RULES:
        if any(_host_matches(host, d) for d in domains):
            return _SOURCES.get(src_id)
    return None


def _resolve_source_for_url(url: str, source: str = "") -> BaseMangaSource:
    if source and source in _SOURCES:
        # Still reject URLs whose host does not belong to any known manga source (SSRF guard)
        matched = _find_source_for_url(url)
        if matched is None:
            raise ValueError(f"Unsupported manga source URL: {url}")
        return _SOURCES[source]
    matched = _find_source_for_url(url)
    if matched is None:
        raise ValueError(f"Unsupported manga source URL: {url}")
    return matched


def _interleave_or_sort(results_by_src: List[Tuple[str, List[Dict[str, Any]]]], query: str = "") -> List[Dict[str, Any]]:
    q_low = query.strip().lower()
    ordered = sorted(results_by_src, key=lambda pair: SOURCE_PRIORITY.get(pair[0], 0), reverse=True)
    merged: List[Dict[str, Any]] = []
    seen_titles = set()

    # True round-robin interleaving across sources so top results stay diverse
    max_len = max((len(items) for _, items in ordered), default=0)
    for idx in range(max_len):
        for _, items in ordered:
            if idx >= len(items):
                continue
            item = items[idx]
            raw_title = (item.get("title") or "").strip().lower()
            # Keep Unicode letters/digits so CJK/Korean titles are never dropped
            t_key = re.sub(r"[\W_]+", "", raw_title, flags=re.UNICODE)
            if not t_key or t_key in seen_titles:
                continue
            seen_titles.add(t_key)
            merged.append(item)

    if q_low:
        def _score(it: Dict[str, Any]) -> Tuple[int, int]:
            t = (it.get("title") or "").lower()
            exact = 2 if t == q_low else (1 if q_low in t else 0)
            prio = SOURCE_PRIORITY.get(it.get("sourceId", ""), 0)
            return (exact, prio)
        merged.sort(key=_score, reverse=True)
    return merged


def _aggregate(fn_name: str, *args: Any, query: str = "", **kwargs: Any) -> Dict[str, Any]:
    results_by_src: List[Tuple[str, List[Dict[str, Any]]]] = []
    has_next = False
    had_error = False
    active_sources = [(sid, src) for sid, src in _SOURCES.items() if not _is_source_cooling_down(sid)]
    if not active_sources:
        active_sources = list(_SOURCES.items())
    pool = ThreadPoolExecutor(max_workers=len(active_sources))
    try:
        future_map = {
            pool.submit(getattr(src, fn_name), *args, **kwargs): sid
            for sid, src in active_sources
        }
        try:
            for fut in as_completed(future_map, timeout=16):
                sid = future_map[fut]
                try:
                    res = fut.result()
                    items = res.get("items") or []
                    if items:
                        results_by_src.append((sid, items))
                    if res.get("hasNextPage"):
                        has_next = True
                except Exception:
                    had_error = True
                    continue
        except FuturesTimeoutError:
            had_error = True
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return {
        "items": _interleave_or_sort(results_by_src, query=query),
        "hasNextPage": has_next,
        "_partial": had_error,
    }


def _cached_fetch(key: Tuple[Any, ...], ttl: int, loader) -> Any:
    cached = _cache_get(key, ttl)
    if cached is not None:
        return cached
    res = loader()
    # Skip full-TTL caching of empty or partial/degraded list results
    if isinstance(res, dict):
        if res.get("items") and not res.get("_partial"):
            _cache_set(key, res)
    elif isinstance(res, list) and res:
        _cache_set(key, res)
    elif res:
        _cache_set(key, res)
    return res


def _normalize_source(source: str) -> str:
    s = (source or "auto").strip().lower()
    return s if s in _SOURCES else "auto"


def list_manga_sources() -> List[Dict[str, Any]]:
    return [{"id": "auto", "name": "All Sources (Auto)", "baseUrl": "", "priority": 99}] + [
        src.info_dict() for src in sorted(_SOURCES.values(), key=lambda s: SOURCE_PRIORITY.get(s.id, 0), reverse=True)
    ]


def get_manga_genres(source: str = "auto") -> List[str]:
    norm = _normalize_source(source)
    if norm != "auto":
        return list(_SOURCES[norm].genres)
    genres = set()
    for s in _SOURCES.values():
        genres.update(s.genres)
    return sorted(genres)


def get_manga_popular(source: str = "auto", page: int = 1) -> Dict[str, Any]:
    norm = _normalize_source(source)
    p = max(1, int(page or 1))
    return _cached_fetch(
        ("popular", norm, p),
        LIST_TTL_SEC,
        lambda: _aggregate("get_popular", p) if norm == "auto" else _SOURCES[norm].get_popular(p),
    )


def get_manga_latest(source: str = "auto", page: int = 1) -> Dict[str, Any]:
    norm = _normalize_source(source)
    p = max(1, int(page or 1))
    return _cached_fetch(
        ("latest", norm, p),
        LIST_TTL_SEC,
        lambda: _aggregate("get_latest", p) if norm == "auto" else _SOURCES[norm].get_latest(p),
    )


def search_manga(query: str, source: str = "auto", page: int = 1) -> Dict[str, Any]:
    norm = _normalize_source(source)
    p = max(1, int(page or 1))
    q_clean = (query or "").strip()
    return _cached_fetch(
        ("search", norm, q_clean.lower(), p),
        LIST_TTL_SEC,
        lambda: _aggregate("search", q_clean, p, query=q_clean) if norm == "auto" else _SOURCES[norm].search(q_clean, p),
    )


def browse_manga(source: str = "auto", page: int = 1, sort: str = "latest", genre: str = "", status: str = "") -> Dict[str, Any]:
    norm = _normalize_source(source)
    p = max(1, int(page or 1))
    sort_c = (sort or "latest").strip().lower()
    genre_c = (genre or "").strip()
    status_c = (status or "").strip()
    return _cached_fetch(
        ("browse", norm, p, sort_c, genre_c.lower(), status_c.lower()),
        LIST_TTL_SEC,
        lambda: (
            _aggregate("browse", p, sort=sort_c, genre=genre_c, status=status_c)
            if norm == "auto"
            else _SOURCES[norm].browse(p, sort=sort_c, genre=genre_c, status=status_c)
        ),
    )


def get_manga_details(url: str, source: str = "") -> Dict[str, Any]:
    norm_url = (url or "").strip().rstrip("/")
    src = _resolve_source_for_url(norm_url, (source or "").strip().lower())
    return _cached_fetch(
        ("details", src.id, norm_url),
        DETAIL_TTL_SEC,
        lambda: src.get_details(norm_url),
    )


def get_manga_chapters(url: str, source: str = "") -> List[Dict[str, Any]]:
    norm_url = (url or "").strip().rstrip("/")
    src = _resolve_source_for_url(norm_url, (source or "").strip().lower())
    return _cached_fetch(
        ("chapters", src.id, norm_url),
        DETAIL_TTL_SEC,
        lambda: src.get_chapters(norm_url),
    )


def get_manga_pages(chapter_url: str, source: str = "") -> List[Dict[str, Any]]:
    norm_url = (chapter_url or "").strip().rstrip("/")
    src = _resolve_source_for_url(norm_url, (source or "").strip().lower())
    return _cached_fetch(
        ("pages", src.id, norm_url),
        PAGES_TTL_SEC,
        lambda: src.get_chapter_pages(norm_url),
    )
