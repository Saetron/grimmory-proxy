import asyncio
from datetime import datetime, timezone
import logging
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app import config as _app_config
from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_search_title,
    compute_title_similarity,
)

logger = logging.getLogger("grimmory_proxy.providers.nhentai")

NHENTAI_BASE_URL = "https://nhentai.net"
_NHENTAI_HOSTS = frozenset({"nhentai.net", "www.nhentai.net"})
_NHENTAI_SHORTHAND_RE = re.compile(r"^nhentai:(\d+)$", re.IGNORECASE)
_GALLERY_PATH_RE = re.compile(r"^/g/(\d+)(?:/(?:\d+/?)?)?$", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")

_LANG_MODIFIER_NAMES = frozenset({"translated", "rewrite", "text cleaned", "speechless"})
_LANG_MAP = {
    "english": "en",
    "japanese": "ja",
    "chinese": "zh",
    "korean": "ko",
    "spanish": "es",
    "french": "fr",
    "german": "de",
    "russian": "ru",
    "italian": "it",
    "portuguese": "pt",
    "polish": "pl",
    "dutch": "nl",
    "turkish": "tr",
    "vietnamese": "vi",
    "thai": "th",
    "indonesian": "id",
    "arabic": "ar",
    "ukrainian": "uk",
    "czech": "cs",
    "hungarian": "hu",
    "swedish": "sv",
    "finnish": "fi",
    "norwegian": "no",
    "danish": "da",
    "greek": "el",
    "hebrew": "he",
    "romanian": "ro",
    "bulgarian": "bg",
    "tagalog": "tl",
    "malay": "ms",
}

_CATEGORY_LABELS = {
    "doujinshi": "Doujinshi",
    "manga": "Manga",
    "artistcg": "Artist CG",
    "gamecg": "Game CG",
    "western": "Western",
    "image set": "Image Set",
    "non-h": "Non-H",
    "cosplay": "Cosplay",
    "asian": "Asian",
    "misc": "Misc",
}
_NON_EXPLICIT_CATEGORIES = frozenset({"non-h"})

_LEADING_BRACKET_AUTHOR_RE = re.compile(r"^(?:\([^)]+\)\s*)*\[([^\]]+)\]")
_CIRCLE_ARTIST_RE = re.compile(r"^(.*?)\s*\(([^)]+)\)\s*$")
_NON_AUTHOR_BRACKET_TAGS = frozenset({
    "english",
    "japanese",
    "chinese",
    "korean",
    "digital",
    "decensored",
    "uncensored",
    "colorized",
    "full color",
    "ai generated",
    "ongoing",
    "complete",
    "wip",
    "translated",
})


def _dedupe_ci(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in items:
        s = str(raw or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


class NhentaiProvider(BaseMetadataProvider):
    """Metadata provider using nhentai's REST API v2 (`/api/v2/galleries/{id}`, `/api/v2/search`)."""

    name = "nhentai"
    label = "nhentai"
    url_prefixes = ("nhentai:",)
    domain_hint = "nhentai.net"
    supported_target_types = ("series", "book")
    default_enabled = False
    manual_search_order = 85
    supports_series_volume_mapping = False

    def __init__(
        self,
        api_key: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        min_request_interval: float = 0.5,
    ):
        self._api_key = api_key
        self._client = http_client
        self._owns_client = http_client is None
        self._min_interval = min_request_interval
        self._last_req_ts = 0.0
        self._rate_lock: Optional[asyncio.Lock] = None
        self._rate_lock_loop: Any = None

    def _resolve_api_key(self) -> str:
        raw = self._api_key if self._api_key is not None else _app_config.settings.nhentai_api_key
        return str(raw or "").strip()

    def _user_agent(self) -> str:
        ver = str(getattr(_app_config.settings, "app_version", "1.14.10") or "1.14.10").strip()
        return f"grimmory-proxy/{ver} (https://github.com/jbudz/grimmory-proxy)"

    def _get_rate_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._rate_lock is None or self._rate_lock_loop is not loop:
            self._rate_lock = asyncio.Lock()
            self._rate_lock_loop = loop
        return self._rate_lock

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=8.0),
                follow_redirects=True,
                headers={
                    "User-Agent": self._user_agent(),
                    "Accept": "application/json",
                },
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    @staticmethod
    def extract_gallery_id_from_url(url: str) -> Optional[str]:
        raw = str(url or "").strip()
        if not raw:
            return None
        m_short = _NHENTAI_SHORTHAND_RE.match(raw)
        if m_short:
            return m_short.group(1)

        parsed = urlparse(raw)
        if not parsed.scheme and "/" in raw and "." in raw.split("/", 1)[0]:
            parsed = urlparse(f"https://{raw}")
        if parsed.scheme.lower() in ("http", "https"):
            host = (parsed.netloc or "").split(":")[0].lower()
            if host in _NHENTAI_HOSTS:
                m_path = _GALLERY_PATH_RE.match(parsed.path or "")
                if m_path:
                    return m_path.group(1)
        return None

    @classmethod
    def normalize_gallery_url(cls, url: str) -> Optional[str]:
        gid = cls.extract_gallery_id_from_url(url)
        if not gid:
            return None
        return f"{NHENTAI_BASE_URL}/g/{gid}/"

    def supports_url(self, url: str) -> bool:
        return self.extract_gallery_id_from_url(url) is not None

    @staticmethod
    def _extract_authors_from_title(title: str) -> List[str]:
        m = _LEADING_BRACKET_AUTHOR_RE.match(str(title or "").strip())
        if not m:
            return []
        raw_bracket = m.group(1).strip()
        if not raw_bracket or raw_bracket.lower() in _NON_AUTHOR_BRACKET_TAGS:
            return []
        m_inner = _CIRCLE_ARTIST_RE.match(raw_bracket)
        if m_inner:
            group_part = m_inner.group(1).strip()
            artist_part = m_inner.group(2).strip()
            artists = [
                a.strip()
                for a in artist_part.split(",")
                if a.strip() and a.strip().lower() not in _NON_AUTHOR_BRACKET_TAGS
            ]
            extracted = artists + (
                [group_part] if group_part and group_part.lower() not in _NON_AUTHOR_BRACKET_TAGS else []
            )
            if extracted:
                return _dedupe_ci(extracted)
        return _dedupe_ci([raw_bracket])

    @staticmethod
    def _parse_retry_after(resp: httpx.Response) -> Optional[float]:
        ra = resp.headers.get("Retry-After")
        if not ra:
            return None
        try:
            return max(0.0, float(ra.strip()))
        except (ValueError, TypeError):
            return None

    async def _request_json(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        client = self._ensure_client()
        url = f"{NHENTAI_BASE_URL}{path}"
        headers: Dict[str, str] = {
            "User-Agent": self._user_agent(),
            "Accept": "application/json",
        }
        api_key = self._resolve_api_key()
        if api_key:
            headers["Authorization"] = f"Key {api_key}"

        max_attempts = 3
        for attempt in range(max_attempts):
            async with self._get_rate_lock():
                wait_for = self._min_interval - (time.monotonic() - self._last_req_ts)
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
                self._last_req_ts = time.monotonic()

            try:
                resp = await client.get(url, params=params, headers=headers)
            except httpx.HTTPError as exc:
                if attempt + 1 < max_attempts:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"nhentai request failed: {exc}") from exc

            if resp.status_code == 404:
                return None
            if resp.status_code in (401, 403):
                detail = (resp.text or "").strip()[:200] or resp.reason_phrase or f"HTTP {resp.status_code}"
                raise RuntimeError(f"nhentai HTTP {resp.status_code}: {detail}")
            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                if attempt + 1 < max_attempts:
                    retry_after = self._parse_retry_after(resp)
                    await asyncio.sleep(retry_after if retry_after is not None else min(4.0, 0.75 * (2 ** attempt)))
                    continue
                detail = (resp.text or "").strip()[:200] or resp.reason_phrase or f"HTTP {resp.status_code}"
                raise RuntimeError(f"nhentai HTTP {resp.status_code}: {detail}")
            if resp.status_code >= 400:
                detail = (resp.text or "").strip()[:200] or resp.reason_phrase or f"HTTP {resp.status_code}"
                raise RuntimeError(f"nhentai HTTP {resp.status_code}: {detail}")

            data = resp.json()
            return data if isinstance(data, dict) else None
        return None

    def _parse_gallery_detail(self, data: Dict[str, Any], confidence: float) -> MetadataCandidate:
        gid = str(data.get("id") or "").strip()
        title_obj = data.get("title") if isinstance(data.get("title"), dict) else {}
        eng_title = str(title_obj.get("english") or "").strip()
        pretty_title = str(title_obj.get("pretty") or "").strip()
        jp_title = str(title_obj.get("japanese") or "").strip()
        title = eng_title or pretty_title or jp_title or f"nhentai Gallery #{gid}"

        raw_tags = data.get("tags") if isinstance(data.get("tags"), list) else []
        artists: List[str] = []
        groups: List[str] = []
        desc_tags: List[str] = []
        genres: List[str] = []
        namespaced_tags: List[str] = []
        cat_slug = ""
        language = ""

        for t in raw_tags:
            if not isinstance(t, dict):
                continue
            t_type = str(t.get("type") or "").strip().lower()
            t_name = str(t.get("name") or "").strip()
            t_slug = str(t.get("slug") or "").strip().lower()
            if not t_name:
                continue
            namespaced_tags.append(f"{t_type}:{t_name}" if t_type else t_name)
            if t_type == "artist":
                artists.append(t_name)
            elif t_type == "group":
                groups.append(t_name)
            elif t_type in ("tag", "parody", "character"):
                desc_tags.append(t_name)
            elif t_type == "category":
                slug_key = t_slug or t_name.lower()
                if not cat_slug:
                    cat_slug = slug_key
                label = _CATEGORY_LABELS.get(slug_key) or _CATEGORY_LABELS.get(t_name.lower()) or t_name.title()
                genres.append(label)
            elif t_type == "language":
                lang_low = t_name.lower()
                if not language and lang_low not in _LANG_MODIFIER_NAMES:
                    language = _LANG_MAP.get(lang_low, lang_low)

        authors = _dedupe_ci(artists + groups)
        if not authors:
            authors = self._extract_authors_from_title(title)

        content_rating: Optional[str] = None
        age_rating: Optional[int] = None
        if cat_slug not in _NON_EXPLICIT_CATEGORIES:
            content_rating = "EXPLICIT"
            age_rating = 18

        published_date = ""
        upload_date = data.get("upload_date")
        if isinstance(upload_date, (int, float)) and upload_date > 0:
            published_date = datetime.fromtimestamp(upload_date, tz=timezone.utc).strftime("%Y-%m-%d")

        return MetadataCandidate(
            provider=self.name,
            external_id=gid,
            url=f"{NHENTAI_BASE_URL}/g/{gid}/",
            title=title,
            series_name=title,
            authors=authors,
            language=language,
            tags=_dedupe_ci(desc_tags),
            genres=_dedupe_ci(genres),
            published_date=published_date,
            age_rating=age_rating,
            content_rating=content_rating,
            confidence=confidence,
            match_type="book",
            extra={
                "pages": data.get("num_pages"),
                "media_id": str(data.get("media_id") or ""),
                "num_favorites": data.get("num_favorites"),
                "scanlator": str(data.get("scanlator") or ""),
                "category_slug": cat_slug,
                "japanese_title": jp_title,
                "pretty_title": pretty_title,
                "namespaced_tags": namespaced_tags,
                "has_api_key": bool(self._resolve_api_key()),
            },
        )

    def _parse_gallery_list_item(self, item: Dict[str, Any], confidence: float) -> MetadataCandidate:
        gid = str(item.get("id") or "").strip()
        eng_title = str(item.get("english_title") or "").strip()
        jp_title = str(item.get("japanese_title") or "").strip()
        title = eng_title or jp_title or f"nhentai Gallery #{gid}"
        return MetadataCandidate(
            provider=self.name,
            external_id=gid,
            url=f"{NHENTAI_BASE_URL}/g/{gid}/",
            title=title,
            series_name=title,
            authors=self._extract_authors_from_title(title),
            age_rating=18,
            content_rating="EXPLICIT",
            confidence=confidence,
            match_type="book",
            extra={
                "pages": item.get("num_pages"),
                "media_id": str(item.get("media_id") or ""),
                "num_favorites": item.get("num_favorites"),
                "japanese_title": jp_title,
                "has_api_key": bool(self._resolve_api_key()),
            },
        )

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        gid = self.extract_gallery_id_from_url(url)
        if not gid:
            return None
        doc = await self._request_json(f"/api/v2/galleries/{gid}")
        if not doc:
            return None
        return self._parse_gallery_detail(doc, confidence=1.0)

    async def search(
        self,
        query: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        raw_q = str(query or "").strip()
        if not raw_q:
            return []
        if raw_q.isdigit():
            cand = await self.fetch_by_url(
                f"nhentai:{raw_q}",
                target_type=target_type,
                volume_number=volume_number,
            )
            return [cand] if cand else []

        cleaned = clean_search_title(raw_q) or raw_q
        sanitized = _WHITESPACE_RE.sub(" ", cleaned).strip()
        if not sanitized:
            return []

        doc = await self._request_json(
            "/api/v2/search",
            params={"query": sanitized, "page": 1},
        )
        if not doc:
            return []

        raw_list = doc.get("result")
        if not isinstance(raw_list, list) or not raw_list:
            return []

        scored: List[tuple[float, str, Dict[str, Any]]] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            eng_title = str(item.get("english_title") or "").strip()
            jp_title = str(item.get("japanese_title") or "").strip()
            titles = [t for t in (eng_title, jp_title) if t]
            if not titles:
                continue
            sim = compute_title_similarity(cleaned, titles)
            if sim < 0.35:
                continue
            scored.append((sim, eng_title or jp_title, item))

        scored.sort(key=lambda tup: (-tup[0], tup[1].lower()))
        top_items = scored[: max(1, limit)]

        candidates: List[MetadataCandidate] = []
        for sim, _title, item in top_items:
            gid = str(item.get("id") or "").strip()
            detail: Optional[Dict[str, Any]] = None
            if gid:
                try:
                    detail = await self._request_json(f"/api/v2/galleries/{gid}")
                except Exception as exc:
                    logger.debug(f"nhentai detail fetch fallback for gallery {gid}: {exc}")
            if detail:
                candidates.append(self._parse_gallery_detail(detail, confidence=sim))
            else:
                candidates.append(self._parse_gallery_list_item(item, confidence=sim))
        return candidates


def extract_nhentai_url_from_book_raw(raw: Any, provider: NhentaiProvider) -> Optional[str]:
    """
    Extracts and normalizes an nhentai gallery URL from a Grimmory book's ComicInfo.xml
    Web Link (`metadata.comicMetadata.webLink`) or related web/external URL fields.
    """
    if not isinstance(raw, dict):
        return None
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else raw
    if not isinstance(meta, dict):
        return None
    comic_meta = meta.get("comicMetadata") if isinstance(meta.get("comicMetadata"), dict) else {}
    comic_info = meta.get("comicInfo") if isinstance(meta.get("comicInfo"), dict) else {}

    candidates = [
        comic_meta.get("webLink"),
        comic_info.get("web"),
        meta.get("webLink"),
        meta.get("web"),
        meta.get("externalUrl"),
    ]
    for raw_val in candidates:
        if not raw_val:
            continue
        text = str(raw_val).strip()
        if not text:
            continue
        for tok in re.split(r"[\s,;]+", text):
            cleaned = tok.strip("<>[]()'\"")
            if not cleaned:
                continue
            normalized = provider.normalize_gallery_url(cleaned)
            if normalized:
                return normalized
    return None
