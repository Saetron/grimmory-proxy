import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx
from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_search_title,
    compute_title_similarity,
)

logger = logging.getLogger("grimmory_proxy.providers.koakuma")

_KOAKUMA_SHORTHAND_RE = re.compile(r"^koakuma:([A-Za-z0-9_-]+)$", re.IGNORECASE)
_KOAKUMA_PATH_RE = re.compile(r"(?:^|/)(?:g|api/v1/galleries)/([A-Za-z0-9_-]+)(?:/|$)", re.IGNORECASE)
_QUERY_UNSAFE_RE = re.compile(r"[:\"'()\[\]{}]+")
_WHITESPACE_RE = re.compile(r"\s+")

_AUTHOR_NAMESPACES = ("artist", "group", "cosplayer")
_EXPLICIT_CATEGORY_SLUGS = frozenset({"manga", "doujinshi", "artistcg", "cosplay"})
_LANG_CODE_NORMALIZE = {
    "gb": "en",
    "us": "en",
    "jp": "ja",
    "cn": "zh",
    "tw": "zh",
    "hk": "zh",
    "kr": "ko",
    "ua": "uk",
    "br": "pt",
    "vn": "vi",
    "cz": "cs",
    "gr": "el",
    "se": "sv",
    "dk": "da",
    "il": "he",
    "sa": "ar",
    "rs": "sr",
    "si": "sl",
    "ee": "et",
    "al": "sq",
    "ge": "ka",
    "my": "ms",
}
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


class KoakumaProvider(BaseMetadataProvider):
    """Metadata provider using Koakuma's OpenAPI / JSON:API 1.1 endpoints (`/api/v1/galleries`)."""

    name = "koakuma"
    label = "Koakuma"
    url_prefixes = ("koakuma:",)
    domain_hint = "koakuma"
    supported_target_types = ("series", "book")
    default_enabled = False
    manual_search_order = 80
    supports_series_volume_mapping = False
    supports_weblink_autolink = True
    weblink_host_patterns = ("koakuma",)
    weblink_default_enabled = True
    weblink_label_hint = "(requires API key)"
    weblink_legacy_setting = "mapping_auto_link_koakuma_weblink"

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        min_request_interval: float = 0.35,
        min_search_interval: float = 3.1,
    ):
        self._base_url = base_url.rstrip("/") if base_url else None
        self._api_key = api_key
        self._client = http_client
        self._owns_client = http_client is None
        self._min_interval = min_request_interval
        self._min_search_interval = min_search_interval
        self._last_req_ts = 0.0
        self._last_search_ts = 0.0
        self._rate_lock: Optional[asyncio.Lock] = None
        self._search_lock: Optional[asyncio.Lock] = None

    def _resolve_base_url(self) -> str:
        if self._base_url is not None:
            return (self._base_url or "https://koakuma.moe").strip().rstrip("/")
        from app import config as _app_config

        raw = _app_config.settings.koakuma_url
        return (raw or "https://koakuma.moe").strip().rstrip("/")

    def _resolve_api_key(self) -> str:
        if self._api_key is not None:
            return str(self._api_key or "").strip()
        from app import config as _app_config

        return str(_app_config.settings.koakuma_api_key or "").strip()

    def _get_search_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._search_lock is None or getattr(self, "_search_lock_loop", None) is not loop:
            self._search_lock = asyncio.Lock()
            self._search_lock_loop = loop
        return self._search_lock

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=8.0),
                follow_redirects=True,
                headers={
                    "User-Agent": "grimmory-proxy/1.15 metadata-mapper",
                    "Accept": "application/vnd.api+json",
                },
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _is_koakuma_host(self, netloc: str) -> bool:
        host = (netloc or "").split(":")[0].lower()
        if not host:
            return False
        if host == "koakuma" or host.startswith("koakuma.") or ".koakuma." in host:
            return True
        configured_host = (urlparse(self._resolve_base_url()).netloc or "").split(":")[0].lower()
        return bool(configured_host and host == configured_host)

    def extract_gallery_id_from_url(self, url: str) -> Optional[str]:
        raw = str(url or "").strip()
        if not raw:
            return None
        m_short = _KOAKUMA_SHORTHAND_RE.match(raw)
        if m_short:
            return m_short.group(1)

        parsed = urlparse(raw)
        if not parsed.scheme and "/" in raw and "." in raw.split("/", 1)[0]:
            parsed = urlparse(f"https://{raw}")
        if parsed.scheme.lower() in ("http", "https") and self._is_koakuma_host(parsed.netloc):
            m_path = _KOAKUMA_PATH_RE.search(parsed.path or "")
            if m_path:
                return m_path.group(1)
        return None

    def normalize_gallery_url(self, url: str) -> Optional[str]:
        raw = str(url or "").strip()
        gid = self.extract_gallery_id_from_url(raw)
        if not gid:
            return None
        if _KOAKUMA_SHORTHAND_RE.match(raw):
            return f"{self._resolve_base_url()}/g/{gid}"
        parsed = urlparse(raw)
        if not parsed.scheme and "/" in raw and "." in raw.split("/", 1)[0]:
            parsed = urlparse(f"https://{raw}")
        scheme = parsed.scheme.lower() if parsed.scheme.lower() in ("http", "https") else "https"
        if parsed.netloc and self._is_koakuma_host(parsed.netloc):
            return f"{scheme}://{parsed.netloc}/g/{gid}"
        return f"{self._resolve_base_url()}/g/{gid}"

    def supports_url(self, url: str) -> bool:
        return self.extract_gallery_id_from_url(url) is not None

    def get_weblink_host_patterns(self) -> List[str]:
        patterns = ["koakuma"]
        base_host = (urlparse(self._resolve_base_url()).hostname or "").strip().lower()
        if base_host and "koakuma" not in base_host:
            patterns.append(base_host)
        return patterns

    def check_weblink_ready(self) -> tuple[bool, str, str]:
        if not self._resolve_api_key():
            return (False, "no_api_key", "KOAKUMA_API_KEY is not configured in Settings.")
        return (True, "", "")

    def normalize_weblink_url(self, url: str) -> Optional[str]:
        return self.normalize_gallery_url(url)

    def extract_weblink_external_id(self, url: str) -> Optional[str]:
        return self.extract_gallery_id_from_url(url)

    @staticmethod
    def _sanitize_search_query(query: str) -> str:
        cleaned = clean_search_title(query) or str(query or "").strip()
        cleaned = _QUERY_UNSAFE_RE.sub(" ", cleaned)
        return _WHITESPACE_RE.sub(" ", cleaned).strip()

    @staticmethod
    def _extract_error_info(resp: httpx.Response) -> tuple[str, List[str], Optional[int]]:
        detail_parts: List[str] = []
        problem_types: List[str] = []
        retry_hint: Optional[int] = None

        ra = resp.headers.get("Retry-After")
        if ra:
            try:
                retry_hint = int(float(ra.strip()))
            except (ValueError, TypeError):
                pass

        try:
            payload = resp.json() if resp.content else {}
        except Exception:
            payload = {}

        if isinstance(payload, dict) and isinstance(payload.get("errors"), list):
            for err in payload["errors"]:
                if not isinstance(err, dict):
                    continue
                d = str(err.get("detail") or err.get("title") or "").strip()
                if d:
                    detail_parts.append(d)
                links = err.get("links")
                if isinstance(links, dict) and links.get("type"):
                    problem_types.append(str(links["type"]).lower())
                meta = err.get("meta")
                if retry_hint is None and isinstance(meta, dict) and meta.get("retry") is not None:
                    try:
                        retry_hint = int(float(meta["retry"]))
                    except (ValueError, TypeError):
                        pass

        detail = "; ".join(detail_parts) or (resp.reason_phrase or f"HTTP {resp.status_code}")
        return detail, problem_types, retry_hint

    async def _request_json(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        is_search: bool = False,
        base_url_override: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        base_url = (base_url_override or self._resolve_base_url()).rstrip("/")
        url = f"{base_url}{path}"
        headers: Dict[str, str] = {"Accept": "application/vnd.api+json"}
        api_key = self._resolve_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        client = self._ensure_client()

        async def _send() -> httpx.Response:
            async with self._get_rate_lock():
                elapsed = time.monotonic() - self._last_req_ts
                if elapsed < self._min_interval:
                    await asyncio.sleep(self._min_interval - elapsed)
                resp = await client.get(url, params=params, headers=headers)
                self._last_req_ts = time.monotonic()
                return resp

        if is_search and self._min_search_interval > 0:
            async with self._get_search_lock():
                elapsed_s = time.monotonic() - self._last_search_ts
                if elapsed_s < self._min_search_interval:
                    await asyncio.sleep(self._min_search_interval - elapsed_s)
                resp = await _send()
                self._last_search_ts = time.monotonic()
        else:
            resp = await _send()

        if resp.status_code == 404:
            return None

        if resp.status_code >= 400:
            detail, problem_types, retry_hint = self._extract_error_info(resp)
            if resp.status_code == 401:
                raise RuntimeError("Koakuma API key is invalid, expired, or revoked (HTTP 401)")
            if resp.status_code == 403:
                if any("human-check" in pt for pt in problem_types):
                    raise RuntimeError(f"Koakuma requires human-check verification (HTTP 403): {detail}")
                if any("age-gate" in pt for pt in problem_types):
                    raise RuntimeError(f"Koakuma requires age-gate verification on your account (HTTP 403): {detail}")
                if any("insufficient-scope" in pt for pt in problem_types):
                    raise RuntimeError(f"Koakuma API key lacks required 'read' scope (HTTP 403): {detail}")
                raise RuntimeError(f"Koakuma access forbidden (HTTP 403): {detail}")
            if resp.status_code == 429:
                wait_msg = f" Retry after {retry_hint}s." if retry_hint is not None else ""
                raise RuntimeError(f"Koakuma rate limit exceeded (HTTP 429).{wait_msg}".strip())
            if resp.status_code == 503:
                wait_msg = f" Retry after {retry_hint}s." if retry_hint is not None else ""
                raise RuntimeError(f"Koakuma is currently in maintenance mode (HTTP 503).{wait_msg}".strip())
            raise RuntimeError(f"Koakuma API returned HTTP {resp.status_code}: {detail}")

        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _build_included_tags_map(document: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for item in document.get("included") or []:
            if isinstance(item, dict) and item.get("type") == "tags" and item.get("id") is not None:
                out[str(item["id"])] = item
        return out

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
            artists = [a.strip() for a in artist_part.split(",") if a.strip() and a.strip().lower() not in _NON_AUTHOR_BRACKET_TAGS]
            extracted = artists + ([group_part] if group_part and group_part.lower() not in _NON_AUTHOR_BRACKET_TAGS else [])
            if extracted:
                return _dedupe_ci(extracted)
        return _dedupe_ci([raw_bracket])

    def _parse_gallery_candidate(
        self,
        resource: Dict[str, Any],
        included_tags: Dict[str, Dict[str, Any]],
        base_url: str,
        confidence: float,
        has_api_key: bool,
    ) -> MetadataCandidate:
        gid = str(resource.get("id") or "")
        attrs = resource.get("attributes") if isinstance(resource.get("attributes"), dict) else {}
        title = str(attrs.get("title") or f"Koakuma Gallery #{gid}").strip()

        raw_rel_url = str(attrs.get("url") or f"/g/{gid}").strip()
        if raw_rel_url.startswith(("http://", "https://")):
            full_url = raw_rel_url
        else:
            if not raw_rel_url.startswith("/"):
                raw_rel_url = f"/{raw_rel_url}"
            full_url = f"{base_url}{raw_rel_url}"

        # Category -> genre + rating
        genres: List[str] = []
        content_rating: Optional[str] = None
        age_rating: Optional[int] = None
        cat = attrs.get("category") if isinstance(attrs.get("category"), dict) else {}
        cat_slug = str(cat.get("slug") or "").strip().lower()
        cat_name = str(cat.get("name") or "").strip()
        if cat_name and cat_slug != "private":
            genres.append(cat_name)
        if cat_slug in _EXPLICIT_CATEGORY_SLUGS:
            content_rating = "EXPLICIT"
            age_rating = 18

        # Language -> normalized ISO code / label
        lang_obj = attrs.get("language") if isinstance(attrs.get("language"), dict) else {}
        raw_lang_code = str(lang_obj.get("code") or "").strip().lower()
        language = _LANG_CODE_NORMALIZE.get(raw_lang_code, raw_lang_code)
        if not language:
            language = str(lang_obj.get("name") or "").strip()

        published_at = str(attrs.get("published_at") or "").strip()
        published_date = published_at[:10] if len(published_at) >= 10 else published_at

        # Relationships -> included tags split into authors vs descriptive tags
        rels = resource.get("relationships") if isinstance(resource.get("relationships"), dict) else {}
        tag_rel = rels.get("tags") if isinstance(rels.get("tags"), dict) else {}
        tag_refs = tag_rel.get("data") if isinstance(tag_rel.get("data"), list) else []

        authors_by_ns: Dict[str, List[str]] = {ns: [] for ns in _AUTHOR_NAMESPACES}
        tags: List[str] = []
        namespaced_tags: List[str] = []

        for ref in tag_refs:
            if not isinstance(ref, dict):
                continue
            tid = str(ref.get("id") or "")
            tag_res = included_tags.get(tid)
            if not tag_res:
                continue
            t_attrs = tag_res.get("attributes") if isinstance(tag_res.get("attributes"), dict) else {}
            t_name = str(t_attrs.get("name") or "").strip()
            t_ns = str(t_attrs.get("namespace") or "").strip().lower()
            if not t_name:
                continue
            namespaced_tags.append(f"{t_ns}:{t_name}" if t_ns else t_name)
            if t_ns in authors_by_ns:
                authors_by_ns[t_ns].append(t_name)
            else:
                tags.append(t_name)

        authors = _dedupe_ci(
            authors_by_ns["artist"] + authors_by_ns["group"] + authors_by_ns["cosplayer"]
        )
        if not authors:
            authors = self._extract_authors_from_title(title)
        tags = _dedupe_ci(tags)

        tags_hint = ""
        if not tags and not namespaced_tags:
            if not has_api_key:
                tags_hint = "Koakuma omitted gallery tags because no API key is configured in Settings."
            else:
                tags_hint = (
                    "Koakuma returned 0 tags — check 'Settings › Display › Tags per gallery' "
                    "on your Koakuma account (do not leave it on 'Followed only' or 'None')."
                )

        part_obj = attrs.get("partition") if isinstance(attrs.get("partition"), dict) else {}
        return MetadataCandidate(
            provider=self.name,
            external_id=gid,
            url=full_url,
            title=title,
            series_name=title,
            authors=authors,
            language=language,
            tags=tags,
            genres=_dedupe_ci(genres),
            published_date=published_date,
            age_rating=age_rating,
            content_rating=content_rating,
            confidence=confidence,
            match_type="book",
            extra={
                "pages": attrs.get("pages"),
                "category_slug": cat_slug,
                "partition": part_obj.get("slug") or part_obj.get("name") or "",
                "expunged": bool(attrs.get("expunged")),
                "namespaced_tags": namespaced_tags,
                "has_api_key": has_api_key,
                "tags_hint": tags_hint,
            },
        )

    async def search(
        self,
        query: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        sanitized = self._sanitize_search_query(query)
        cleaned = clean_search_title(query) or sanitized
        if not sanitized:
            return []

        page_size = min(max(limit * 2, 10), 48)
        doc = await self._request_json(
            "/api/v1/galleries",
            params={"include": "tags", "filter[q]": sanitized, "page[size]": page_size},
            is_search=True,
        )
        if not doc:
            return []

        raw_list = doc.get("data")
        if not isinstance(raw_list, list) or not raw_list:
            return []

        included_tags = self._build_included_tags_map(doc)
        base_url = self._resolve_base_url()
        has_key = bool(self._resolve_api_key())

        non_expunged = [
            g for g in raw_list
            if isinstance(g, dict) and not (g.get("attributes") or {}).get("expunged")
        ]
        pool = non_expunged or [g for g in raw_list if isinstance(g, dict)]

        candidates: List[MetadataCandidate] = []
        for res in pool:
            attrs = res.get("attributes") if isinstance(res.get("attributes"), dict) else {}
            g_title = str(attrs.get("title") or "").strip()
            sim = compute_title_similarity(cleaned, [g_title])
            if sim < 0.35:
                continue
            candidates.append(
                self._parse_gallery_candidate(
                    res,
                    included_tags=included_tags,
                    base_url=base_url,
                    confidence=sim,
                    has_api_key=has_key,
                )
            )

        candidates.sort(key=lambda c: (-c.confidence, c.title.lower()))
        return candidates[: max(1, limit)]

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        gid = self.extract_gallery_id_from_url(url)
        if not gid:
            return None

        base_url_override: Optional[str] = None
        norm_url = self.normalize_gallery_url(url) or str(url or "").strip()
        parsed = urlparse(norm_url)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc and self._is_koakuma_host(parsed.netloc):
            base_url_override = f"{parsed.scheme.lower()}://{parsed.netloc}".rstrip("/")

        doc = await self._request_json(
            f"/api/v1/galleries/{gid}",
            params={"include": "tags"},
            is_search=False,
            base_url_override=base_url_override,
        )
        if not doc:
            return None

        res = doc.get("data")
        if not isinstance(res, dict):
            return None

        included_tags = self._build_included_tags_map(doc)
        return self._parse_gallery_candidate(
            res,
            included_tags=included_tags,
            base_url=base_url_override or self._resolve_base_url(),
            confidence=1.0,
            has_api_key=bool(self._resolve_api_key()),
        )


def extract_koakuma_url_from_book_raw(raw: Any, provider: KoakumaProvider) -> Optional[str]:
    """
    Extracts and normalizes a Koakuma gallery URL from a Grimmory book's ComicInfo.xml
    Web Link (`metadata.comicMetadata.webLink`) or related web/external URL fields.
    """
    return provider.extract_weblink_url_from_book_raw(raw)
