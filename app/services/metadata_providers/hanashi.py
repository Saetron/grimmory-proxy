import asyncio
import html
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_isbn,
    clean_search_title,
    compute_title_similarity,
    extract_volume_number,
    strip_html_text,
)

logger = logging.getLogger("grimmory_proxy.providers.hanashi")

HANASHI_BASE_URL = "https://hanashi.media"
_ALLOWED_HANASHI_HOSTS = frozenset({"hanashi.media", "www.hanashi.media"})
_HANASHI_PATH_RE = re.compile(r"^/(series|ebooks)/([a-z0-9][a-z0-9\-]*)(?:/|$|\?)", re.IGNORECASE)
_HANASHI_SHORT_RE = re.compile(
    r"^hanashi:(?:(series|ebook|volume):)?([a-z0-9][a-z0-9\-]*)$",
    re.IGNORECASE,
)
_SLUG_VOL_RE = re.compile(r"(?:^|-)vol(?:ume)?-(\d+(?:-\d+)?)(?:-|$)", re.IGNORECASE)
_LD_JSON_RE = re.compile(
    r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.DOTALL | re.IGNORECASE,
)
_CATEGORY_LINK_RE = re.compile(
    r'href="/explore\?category=([^"&]+)"',
    re.IGNORECASE,
)
_SITEMAP_LOC_RE = re.compile(
    r"<loc>(https?://hanashi\.media/(series|ebooks)/([a-z0-9][a-z0-9\-]*))</loc>",
    re.IGNORECASE,
)


def _dedupe_ci(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in items:
        s = str(raw or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def _title_case_slug(raw: str) -> str:
    s = str(raw or "").strip().replace("-", " ").replace("_", " ")
    if not s:
        return ""
    return " ".join(part.capitalize() if part.islower() else part for part in s.split())


def _extract_slug_volume_number(slug: str) -> Optional[float]:
    m = _SLUG_VOL_RE.search(str(slug or ""))
    if not m:
        return None
    try:
        return float(m.group(1).replace("-", "."))
    except ValueError:
        return None


def _decode_devalue_array(arr: List[Any]) -> Any:
    """Decodes SvelteKit `__data.json` devalue array payloads into regular Python objects."""
    if not isinstance(arr, list) or not arr:
        return None
    cache: Dict[int, Any] = {}
    resolving: set[int] = set()

    def _resolve(idx: int) -> Any:
        if idx < 0 or idx >= len(arr):
            return None
        if idx in cache:
            return cache[idx]
        if idx in resolving:
            return None
        resolving.add(idx)
        val = arr[idx]
        if isinstance(val, dict):
            out: Dict[str, Any] = {}
            cache[idx] = out
            for k, v in val.items():
                out[k] = _resolve(v) if isinstance(v, int) else v
            resolving.discard(idx)
            return out
        if isinstance(val, list):
            if len(val) == 2 and val[0] == "Date" and isinstance(val[1], str):
                cache[idx] = val[1]
                resolving.discard(idx)
                return val[1]
            out_list: List[Any] = []
            cache[idx] = out_list
            for item in val:
                out_list.append(_resolve(item) if isinstance(item, int) else item)
            resolving.discard(idx)
            return out_list
        cache[idx] = val
        resolving.discard(idx)
        return val

    return _resolve(0)


def _decode_sveltekit_initial(payload: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    nodes = payload.get("nodes")
    if not isinstance(nodes, list):
        return None
    for node in nodes:
        if not isinstance(node, dict):
            continue
        data_arr = node.get("data")
        if not isinstance(data_arr, list) or not data_arr:
            continue
        root = data_arr[0]
        if isinstance(root, dict) and "initial" in root:
            decoded = _decode_devalue_array(data_arr)
            if isinstance(decoded, dict) and isinstance(decoded.get("initial"), dict):
                return decoded["initial"]
    return None


def _detect_series_type(categories: List[str], title: str = "") -> str:
    cats_low = {str(c or "").strip().lower() for c in categories}
    if "manga" in cats_low or "(manga)" in title.lower():
        return "Manga"
    return "Light Novel"


class HanashiMediaProvider(BaseMetadataProvider):
    """Metadata provider for Hanashi Media (`hanashi.media`) via SvelteKit `__data.json` & JSON-LD fallback."""

    name = "hanashi"
    label = "Hanashi Media"
    url_prefixes = ("hanashi:",)
    domain_hint = "hanashi.media"
    supported_target_types = ("series", "book")
    default_enabled = False
    manual_search_order = 20
    supports_series_volume_mapping = True

    def __init__(
        self,
        http_client: Optional[httpx.AsyncClient] = None,
        min_request_interval: float = 0.25,
    ):
        self._client = http_client
        self._owns_client = http_client is None
        self._min_interval = min_request_interval
        self._last_req_ts = 0.0
        self._rate_lock: Optional[asyncio.Lock] = None
        self._sitemap_cache: List[Tuple[str, str, str]] = []
        self._sitemap_cached_at: float = 0.0
        self._sitemap_ttl_s: float = 1800.0

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=HANASHI_BASE_URL,
                timeout=httpx.Timeout(15.0, connect=8.0),
                follow_redirects=True,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                    ),
                    "Accept": "application/json,text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def prune_caches(self) -> int:
        if not self._sitemap_cache:
            return 0
        if (time.monotonic() - self._sitemap_cached_at) >= self._sitemap_ttl_s:
            count = len(self._sitemap_cache)
            self._sitemap_cache.clear()
            self._sitemap_cached_at = 0.0
            return count
        return 0

    @staticmethod
    def parse_url_info(url: str) -> Optional[Tuple[str, str]]:
        """Returns `('series' | 'volume', slug)` for a Hanashi Media URL or shorthand."""
        raw = str(url or "").strip()
        if not raw:
            return None
        m_short = _HANASHI_SHORT_RE.match(raw)
        if m_short:
            kind_raw = (m_short.group(1) or "series").lower()
            slug = m_short.group(2).lower()
            return ("volume" if kind_raw in ("ebook", "volume") else "series", slug)

        parsed = urlparse(raw)
        if not parsed.scheme and "/" in raw and "." in raw.split("/", 1)[0]:
            parsed = urlparse(f"https://{raw}")
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        if (parsed.hostname or "").lower() not in _ALLOWED_HANASHI_HOSTS:
            return None
        m = _HANASHI_PATH_RE.match(parsed.path or "")
        if not m:
            return None
        section = m.group(1).lower()
        slug = m.group(2).lower()
        if section == "ebooks" and slug in ("cover", "covers"):
            return None
        return ("volume" if section == "ebooks" else "series", slug)

    def supports_url(self, url: str) -> bool:
        return self.parse_url_info(url) is not None

    async def _rate_limited_get(self, path: str) -> httpx.Response:
        client = self._ensure_client()
        url = path if path.startswith(("http://", "https://")) else f"{HANASHI_BASE_URL}{path}"
        async with self._get_rate_lock():
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
            resp = await client.get(url)
            self._last_req_ts = time.monotonic()
            return resp

    def _build_ebook_candidate(
        self,
        initial: Dict[str, Any],
        slug: str,
        confidence: float = 1.0,
    ) -> MetadataCandidate:
        title = str(initial.get("title") or _title_case_slug(slug)).strip()
        series_obj = initial.get("series") if isinstance(initial.get("series"), dict) else {}
        series_slug = str(series_obj.get("at") or "").strip().lower()
        series_name = str(series_obj.get("title") or "").strip() or clean_search_title(title) or title

        vol_num: Optional[float] = None
        ctx = initial.get("seriesContext") if isinstance(initial.get("seriesContext"), dict) else {}
        for raw_n in (ctx.get("vol"), ctx.get("order"), initial.get("vol")):
            if raw_n is not None:
                try:
                    vol_num = float(raw_n)
                    break
                except (TypeError, ValueError):
                    pass
        if vol_num is None:
            vol_num = extract_volume_number(title) or _extract_slug_volume_number(slug)

        authors = [str(a).strip() for a in (initial.get("authors") or []) if str(a or "").strip()]
        credits = initial.get("credits") if isinstance(initial.get("credits"), list) else []
        for cr in credits:
            if not isinstance(cr, dict):
                continue
            role = str(cr.get("contribution") or "").strip().lower()
            contrib = str(cr.get("contributor") or "").strip()
            if contrib and role in ("author", "writer", "illustrator", "artist"):
                authors.append(contrib)
        authors = _dedupe_ci(authors)

        raw_cats = [_title_case_slug(c) for c in (initial.get("categories") or []) if str(c or "").strip()]
        series_type = _detect_series_type(raw_cats, title=title)
        genres = _dedupe_ci([series_type] + raw_cats)

        keywords = [_title_case_slug(k) for k in (initial.get("keywords") or []) if str(k or "").strip()]
        tags = _dedupe_ci(keywords)

        isbn = clean_isbn(initial.get("isbn"))
        pub_date = str(initial.get("release") or "").strip()[:10]
        lang = str(initial.get("language") or "en").strip().lower() or "en"
        desc = strip_html_text(str(initial.get("description") or ""))
        content_rating = "ADULT" if initial.get("nsfw") else None

        extra: Dict[str, Any] = {
            "item_kind": "volume",
            "series_type": series_type,
            "source": "hanashi_data_json",
        }
        if series_slug:
            extra["series_url"] = f"{HANASHI_BASE_URL}/series/{series_slug}"

        return MetadataCandidate(
            provider=self.name,
            external_id=slug,
            url=f"{HANASHI_BASE_URL}/ebooks/{slug}",
            title=title,
            series_name=series_name,
            volume_number=vol_num,
            authors=authors,
            publisher="Hanashi Media",
            language=lang,
            description=desc,
            tags=tags,
            genres=genres,
            published_date=pub_date,
            isbn=isbn,
            content_rating=content_rating,
            confidence=confidence,
            match_type="book",
            extra=extra,
        )

    def _build_series_candidate(
        self,
        initial: Dict[str, Any],
        slug: str,
        confidence: float = 1.0,
    ) -> Tuple[MetadataCandidate, List[Dict[str, Any]]]:
        title = str(initial.get("title") or _title_case_slug(slug)).strip()
        desc = strip_html_text(str(initial.get("description") or ""))

        raw_entries = initial.get("entries") if isinstance(initial.get("entries"), list) else []
        authors: List[str] = []
        raw_cats: List[str] = []
        nsfw_any = False
        entries: List[Dict[str, Any]] = []

        for idx, entry in enumerate(raw_entries, start=1):
            if not isinstance(entry, dict):
                continue
            eb = entry.get("ebook") if isinstance(entry.get("ebook"), dict) else {}
            eb_slug = str(eb.get("at") or "").strip().lower()
            if not eb_slug:
                continue
            eb_title = str(eb.get("title") or _title_case_slug(eb_slug)).strip()
            pub_date = str(eb.get("release") or entry.get("date") or "").strip()[:10]

            vol_num: Optional[float] = None
            for raw_n in (entry.get("vol"), entry.get("order")):
                if raw_n is not None:
                    try:
                        vol_num = float(raw_n)
                        break
                    except (TypeError, ValueError):
                        pass
            if vol_num is None:
                vol_num = extract_volume_number(eb_title) or _extract_slug_volume_number(eb_slug)

            if not authors:
                authors = [str(a).strip() for a in (eb.get("authors") or []) if str(a or "").strip()]
            for c in (eb.get("categories") or []):
                cs = _title_case_slug(c)
                if cs:
                    raw_cats.append(cs)
            if eb.get("nsfw"):
                nsfw_any = True

            entries.append({
                "external_id": eb_slug,
                "kind": "volume",
                "url": f"{HANASHI_BASE_URL}/ebooks/{eb_slug}",
                "label": eb_title,
                "number": vol_num,
                "display_order": idx,
                "published_date": pub_date,
                "isbn": clean_isbn(eb.get("isbn")),
            })

        entries.sort(
            key=lambda e: (
                e["number"] if e["number"] is not None else float(e.get("display_order") or 999999),
                e["label"].lower(),
            )
        )

        series_type = _detect_series_type(raw_cats, title=title)
        genres = _dedupe_ci([series_type] + raw_cats)
        first_pub = next((e["published_date"] for e in entries if e.get("published_date")), "")

        extra: Dict[str, Any] = {
            "series_type": series_type,
            "volume_count": len(entries),
            "entries": entries,
            "volume_urls": [e["url"] for e in entries],
            "source": "hanashi_data_json",
        }
        if initial.get("japaneseTitle"):
            extra["original_title"] = str(initial["japaneseTitle"]).strip()
        if initial.get("seriesStatus"):
            extra["status"] = str(initial["seriesStatus"]).strip()

        ser_cand = MetadataCandidate(
            provider=self.name,
            external_id=slug,
            url=f"{HANASHI_BASE_URL}/series/{slug}",
            title=title,
            series_name=title,
            authors=_dedupe_ci(authors),
            publisher="Hanashi Media",
            language="en",
            description=desc,
            genres=genres,
            published_date=first_pub,
            content_rating="ADULT" if nsfw_any else None,
            confidence=confidence,
            match_type="series",
            extra=extra,
        )
        return ser_cand, entries

    def _parse_html_fallback(
        self,
        html_text: str,
        kind: str,
        slug: str,
        confidence: float = 1.0,
    ) -> Tuple[Optional[MetadataCandidate], List[Dict[str, Any]]]:
        ld_obj: Optional[Dict[str, Any]] = None
        for raw_ld in _LD_JSON_RE.findall(html_text or ""):
            try:
                parsed = json.loads(raw_ld.strip())
                if isinstance(parsed, dict) and parsed.get("@type") in ("BookSeries", "Book"):
                    ld_obj = parsed
                    break
            except Exception:
                continue
        if not ld_obj:
            return None, []

        title = html.unescape(str(ld_obj.get("name") or _title_case_slug(slug))).strip()
        desc = strip_html_text(str(ld_obj.get("description") or ""))
        authors: List[str] = []
        raw_auth = ld_obj.get("author")
        if isinstance(raw_auth, list):
            for a in raw_auth:
                if isinstance(a, dict) and a.get("name"):
                    authors.append(str(a["name"]).strip())
                elif isinstance(a, str) and a.strip():
                    authors.append(a.strip())
        elif isinstance(raw_auth, dict) and raw_auth.get("name"):
            authors.append(str(raw_auth["name"]).strip())

        raw_cats = _dedupe_ci([_title_case_slug(c) for c in _CATEGORY_LINK_RE.findall(html_text or "")])
        series_type = _detect_series_type(raw_cats, title=title)
        genres = _dedupe_ci([series_type] + raw_cats)

        if kind == "volume" or ld_obj.get("@type") == "Book":
            isbn = clean_isbn(ld_obj.get("isbn"))
            pub_date = str(ld_obj.get("datePublished") or "").strip()[:10]
            lang = str(ld_obj.get("inLanguage") or "en").strip().lower() or "en"
            vol_num = extract_volume_number(title) or _extract_slug_volume_number(slug)
            cand = MetadataCandidate(
                provider=self.name,
                external_id=slug,
                url=f"{HANASHI_BASE_URL}/ebooks/{slug}",
                title=title,
                series_name=clean_search_title(title) or title,
                volume_number=vol_num,
                authors=_dedupe_ci(authors),
                publisher="Hanashi Media",
                language=lang,
                description=desc,
                genres=genres,
                published_date=pub_date,
                isbn=isbn,
                confidence=confidence,
                match_type="book",
                extra={"item_kind": "volume", "series_type": series_type, "source": "hanashi_html"},
            )
            return cand, []

        entries: List[Dict[str, Any]] = []
        for idx, part in enumerate(ld_obj.get("hasPart") or [], start=1):
            if not isinstance(part, dict):
                continue
            p_url = str(part.get("url") or "").strip()
            p_info = self.parse_url_info(p_url)
            if not p_info or p_info[0] != "volume":
                continue
            p_slug = p_info[1]
            p_name = html.unescape(str(part.get("name") or _title_case_slug(p_slug))).strip()
            p_num: Optional[float] = None
            if part.get("position") is not None:
                try:
                    p_num = float(part["position"])
                except (TypeError, ValueError):
                    pass
            if p_num is None:
                p_num = extract_volume_number(p_name) or _extract_slug_volume_number(p_slug)
            entries.append({
                "external_id": p_slug,
                "kind": "volume",
                "url": f"{HANASHI_BASE_URL}/ebooks/{p_slug}",
                "label": p_name,
                "number": p_num,
                "display_order": idx,
                "published_date": "",
                "isbn": "",
            })

        cand = MetadataCandidate(
            provider=self.name,
            external_id=slug,
            url=f"{HANASHI_BASE_URL}/series/{slug}",
            title=title,
            series_name=title,
            authors=_dedupe_ci(authors),
            publisher="Hanashi Media",
            language="en",
            description=desc,
            genres=genres,
            confidence=confidence,
            match_type="series",
            extra={
                "series_type": series_type,
                "volume_count": len(entries),
                "entries": entries,
                "volume_urls": [e["url"] for e in entries],
                "source": "hanashi_html",
            },
        )
        return cand, entries

    async def _fetch_page_data(
        self,
        kind: str,
        slug: str,
        confidence: float = 1.0,
    ) -> Tuple[Optional[MetadataCandidate], List[Dict[str, Any]]]:
        section = "ebooks" if kind == "volume" else "series"
        data_path = f"/{section}/{slug}/__data.json"
        try:
            resp = await self._rate_limited_get(data_path)
            if resp.status_code == 200:
                initial = _decode_sveltekit_initial(resp.json())
                if initial:
                    if kind == "volume":
                        return self._build_ebook_candidate(initial, slug, confidence=confidence), []
                    return self._build_series_candidate(initial, slug, confidence=confidence)
        except Exception as exc:
            logger.debug(f"Hanashi __data.json fetch failed for {data_path}: {exc}")

        html_resp = await self._rate_limited_get(f"/{section}/{slug}")
        if html_resp.status_code != 200:
            return None, []
        return self._parse_html_fallback(html_resp.text, kind=kind, slug=slug, confidence=confidence)

    async def fetch_series_entries(self, series_url: str) -> Dict[str, Any]:
        info = self.parse_url_info(series_url)
        if not info or info[0] != "series":
            raise ValueError(f"Not a Hanashi Media series URL: {series_url}")
        ser_cand, entries = await self._fetch_page_data("series", info[1], confidence=1.0)
        if ser_cand is None:
            raise ValueError(f"Could not load Hanashi Media series '{info[1]}'")
        return {"series_candidate": ser_cand, "entries": entries}

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        info = self.parse_url_info(url)
        if not info:
            return None
        kind, slug = info
        cand, entries = await self._fetch_page_data(kind, slug, confidence=1.0)
        if cand is None:
            return None

        if kind == "series" and target_type == "book" and volume_number is not None and entries:
            matched_entry = next(
                (
                    e for e in entries
                    if e.get("number") is not None and abs(float(e["number"]) - float(volume_number)) < 0.01
                ),
                None,
            )
            if matched_entry and matched_entry.get("url"):
                vol_cand = await self.fetch_by_url(matched_entry["url"], target_type="book")
                if vol_cand:
                    return vol_cand
        return cand

    async def _load_sitemap_entries(self) -> List[Tuple[str, str, str]]:
        now = time.monotonic()
        if self._sitemap_cache and (now - self._sitemap_cached_at) < self._sitemap_ttl_s:
            return self._sitemap_cache
        try:
            resp = await self._rate_limited_get("/sitemap.xml")
            if resp.status_code != 200:
                return self._sitemap_cache
            parsed: List[Tuple[str, str, str]] = []
            seen = set()
            for full_url, section, slug in _SITEMAP_LOC_RE.findall(resp.text or ""):
                kind = "volume" if section.lower() == "ebooks" else "series"
                s_low = slug.lower()
                if s_low in ("cover", "covers"):
                    continue
                key = (kind, s_low)
                if key in seen:
                    continue
                seen.add(key)
                parsed.append((kind, s_low, full_url))
            if parsed:
                self._sitemap_cache = parsed
                self._sitemap_cached_at = now
            return self._sitemap_cache
        except Exception as exc:
            logger.debug(f"Hanashi sitemap fetch failed: {exc}")
            return self._sitemap_cache

    async def search(
        self,
        query: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        cleaned = clean_search_title(query) or str(query or "").strip()
        if not cleaned:
            return []

        sitemap = await self._load_sitemap_entries()
        if not sitemap:
            return []

        preferred_kind = "volume" if target_type == "book" else "series"
        scored: List[Tuple[float, str, str, str]] = []
        for kind, slug, full_url in sitemap:
            if kind != preferred_kind:
                continue
            slug_title = slug.replace("-", " ")
            sim = compute_title_similarity(cleaned, [slug_title])
            if sim < 0.35:
                continue
            scored.append((sim, kind, slug, full_url))

        scored.sort(key=lambda x: (-x[0], x[2]))
        fetch_cap = min(max(1, limit), 5)
        results: List[MetadataCandidate] = []
        for sim, kind, slug, _ in scored[:fetch_cap]:
            try:
                cand, _ = await self._fetch_page_data(kind, slug, confidence=sim)
                if cand is not None:
                    results.append(cand)
            except Exception as exc:
                logger.debug(f"Hanashi search candidate fetch failed for {kind}/{slug}: {exc}")

        results.sort(key=lambda c: (-c.confidence, c.title.lower()))
        return results
