import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import httpx

from app.config import settings
from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_search_title,
    compute_title_similarity,
    strip_html_text,
)

logger = logging.getLogger("grimmory_proxy.providers.googlebooks")

_GB_API_BASE = "https://www.googleapis.com/books/v1/volumes"
_GB_SHORTHAND_RE = re.compile(r"^googlebooks:([A-Za-z0-9_-]+)$", re.IGNORECASE)
_GB_EDITION_PATH_RE = re.compile(r"/books/edition/[^/]+/([A-Za-z0-9_-]+)(?:/|$)", re.IGNORECASE)
_GB_API_PATH_RE = re.compile(r"/books/v1/volumes/([A-Za-z0-9_-]+)(?:/|$)", re.IGNORECASE)
_GB_HOST_RE = re.compile(r"^(?:books|www)\.google\.[a-z.]+$", re.IGNORECASE)
_PURE_ISBN_RE = re.compile(r"^[0-9]{9}[0-9Xx]$|^(?:978|979)[0-9]{10}$")


def _clean_isbn(raw: str) -> str:
    cleaned = "".join(ch for ch in str(raw or "") if ch.isdigit() or ch in ("x", "X")).upper()
    if _PURE_ISBN_RE.match(cleaned):
        return cleaned
    return ""


def _pick_industry_isbn(identifiers: Any) -> str:
    if not isinstance(identifiers, list):
        return ""
    isbn13 = ""
    isbn10 = ""
    for entry in identifiers:
        if not isinstance(entry, dict):
            continue
        id_type = str(entry.get("type") or "").upper()
        val = _clean_isbn(str(entry.get("identifier") or ""))
        if not val:
            continue
        if id_type == "ISBN_13" or (len(val) == 13 and not isbn13):
            isbn13 = val
        elif id_type == "ISBN_10" or (len(val) == 10 and not isbn10):
            isbn10 = val
    return isbn13 or isbn10


def _split_gb_categories(categories: Any) -> Tuple[List[str], List[str]]:
    if not isinstance(categories, list):
        return [], []
    genres: List[str] = []
    tags: List[str] = []
    seen_genres = set()
    seen_tags = set()
    for raw in categories:
        if not raw:
            continue
        segments = [seg.strip() for seg in re.split(r"[/&]+", str(raw)) if seg.strip()]
        if not segments:
            continue
        top = segments[0]
        if top.lower() != "general" and top.lower() not in seen_genres:
            seen_genres.add(top.lower())
            genres.append(top)
        for sub in segments[1:]:
            if sub.lower() in ("general", top.lower()):
                continue
            if sub.lower() not in seen_tags and sub.lower() not in seen_genres:
                seen_tags.add(sub.lower())
                tags.append(sub)
    return genres[:8], tags[:20]


class GoogleBooksProvider(BaseMetadataProvider):
    """Metadata provider using the Google Books Volumes API (`googleapis.com/books/v1/volumes`)."""

    name = "googlebooks"
    label = "Google Books"

    def __init__(
        self,
        api_key: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        min_request_interval: float = 0.25,
    ):
        self._api_key = api_key
        self._client = http_client
        self._owns_client = http_client is None
        self._min_interval = min_request_interval
        self._last_req_ts = 0.0
        self._rate_lock: Optional[asyncio.Lock] = None

    def _resolve_api_key(self) -> str:
        raw = self._api_key if self._api_key is not None else settings.google_books_api_key
        return str(raw or "").strip()

    def _get_rate_lock(self) -> asyncio.Lock:
        if self._rate_lock is None:
            self._rate_lock = asyncio.Lock()
        return self._rate_lock

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=8.0),
                follow_redirects=True,
                headers={
                    "User-Agent": "grimmory-proxy/1.15 metadata-mapper",
                    "Accept": "application/json",
                },
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def extract_volume_id_from_url(self, url: str) -> Optional[str]:
        raw = str(url or "").strip()
        if not raw:
            return None
        m_short = _GB_SHORTHAND_RE.match(raw)
        if m_short:
            return m_short.group(1)

        parsed = urlparse(raw)
        if parsed.scheme.lower() in ("http", "https"):
            host = (parsed.netloc or "").split(":")[0].lower()
            path = parsed.path or ""
            if host == "www.googleapis.com":
                m_api = _GB_API_PATH_RE.search(path)
                if m_api:
                    return m_api.group(1)
            if _GB_HOST_RE.match(host):
                qs = parse_qs(parsed.query or "")
                ids = qs.get("id")
                if ids and ids[0].strip():
                    return ids[0].strip()
                m_ed = _GB_EDITION_PATH_RE.search(path)
                if m_ed:
                    return m_ed.group(1)
        return None

    def supports_url(self, url: str) -> bool:
        return self.extract_volume_id_from_url(url) is not None

    async def _get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        req_params: Dict[str, Any] = dict(params or {})
        api_key = self._resolve_api_key()
        if api_key:
            req_params["key"] = api_key

        client = self._ensure_client()
        async with self._get_rate_lock():
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
            resp = await client.get(url, params=req_params)
            self._last_req_ts = time.monotonic()

        if resp.status_code == 404:
            return None
        if resp.status_code == 429:
            raise RuntimeError(
                "Google Books rate limit exceeded (HTTP 429). Add a free Google Books API key in Settings for higher quota."
            )
        if resp.status_code == 403:
            raise RuntimeError(
                "Google Books rejected the request (HTTP 403). Check your Google Books API key and quota in Settings."
            )
        if resp.status_code >= 400:
            detail = ""
            try:
                payload = resp.json()
                if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                    detail = str(payload["error"].get("message") or "").strip()
            except Exception:
                detail = ""
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(f"Google Books API returned HTTP {resp.status_code}{suffix}")

        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else None

    def _parse_volume(
        self,
        item: Dict[str, Any],
        target_type: str = "book",
        confidence: float = 0.0,
    ) -> Optional[MetadataCandidate]:
        vol_id = str(item.get("id") or "").strip()
        vi = item.get("volumeInfo")
        if not vol_id or not isinstance(vi, dict):
            return None
        title = str(vi.get("title") or "").strip()
        if not title:
            return None
        subtitle = str(vi.get("subtitle") or "").strip()
        full_title = (
            f"{title}: {subtitle}"
            if subtitle and subtitle.lower() not in title.lower()
            else title
        )
        authors = [str(a).strip() for a in (vi.get("authors") or []) if str(a or "").strip()]
        publisher = str(vi.get("publisher") or "").strip()
        pub_date = str(vi.get("publishedDate") or "").strip()
        description = strip_html_text(str(vi.get("description") or ""))
        language = str(vi.get("language") or "").strip().lower()
        isbn = _pick_industry_isbn(vi.get("industryIdentifiers"))
        genres, tags = _split_gb_categories(vi.get("categories"))

        maturity = str(vi.get("maturityRating") or "").upper()
        content_rating = "ADULT" if maturity == "MATURE" else None
        age_rating = 18 if maturity == "MATURE" else None

        url = str(
            vi.get("infoLink")
            or vi.get("canonicalVolumeLink")
            or f"https://books.google.com/books?id={vol_id}"
        ).strip()

        return MetadataCandidate(
            provider=self.name,
            external_id=vol_id,
            url=url,
            title=full_title,
            series_name=title if target_type == "series" else None,
            authors=authors,
            publisher=publisher,
            language=language,
            description=description,
            genres=genres,
            tags=tags,
            published_date=pub_date[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", pub_date) else pub_date,
            isbn=isbn,
            age_rating=age_rating,
            content_rating=content_rating,
            confidence=confidence,
            match_type="series" if target_type == "series" else "book",
            extra={"series_type": "Book"},
        )

    async def search(
        self,
        query: str,
        target_type: str = "book",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        raw_q = str(query or "").strip()
        if not raw_q:
            return []

        isbn_query = _clean_isbn(raw_q)
        if isbn_query:
            q_param = f"isbn:{isbn_query}"
            cleaned_q = isbn_query
        else:
            cleaned_q = clean_search_title(raw_q) or raw_q
            q_param = cleaned_q

        data = await self._get_json(
            _GB_API_BASE,
            params={"q": q_param, "maxResults": min(max(limit * 2, 10), 20)},
        )
        if not data:
            return []
        items = data.get("items")
        if not isinstance(items, list) or not items:
            return []

        candidates: List[MetadataCandidate] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            vi = item.get("volumeInfo")
            if not isinstance(vi, dict):
                continue
            title = str(vi.get("title") or "").strip()
            subtitle = str(vi.get("subtitle") or "").strip()
            full_title = (
                f"{title}: {subtitle}"
                if subtitle and subtitle.lower() not in title.lower()
                else title
            )
            if isbn_query:
                score = 0.98
            else:
                score = compute_title_similarity(cleaned_q, [title, full_title])
                if score < 0.25:
                    continue
            cand = self._parse_volume(item, target_type=target_type, confidence=score)
            if cand:
                candidates.append(cand)

        candidates.sort(key=lambda c: (-c.confidence, c.title.lower()))
        return candidates[: max(1, limit)]

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "book",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        vol_id = self.extract_volume_id_from_url(url)
        if not vol_id:
            return None
        item = await self._get_json(f"{_GB_API_BASE}/{vol_id}")
        if not item:
            return None
        return self._parse_volume(item, target_type=target_type, confidence=1.0)
