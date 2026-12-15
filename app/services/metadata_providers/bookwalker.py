import asyncio
import html as html_lib
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    extract_volume_number,
    strip_html_text,
)

if TYPE_CHECKING:
    from app.services.metadata_providers.mangabaka import MangaBakaProvider

logger = logging.getLogger("grimmory_proxy.providers.bookwalker")

BOOKWALKER_BASE_URL = "https://bookwalker.com"
_ALLOWED_BOOKWALKER_HOSTS = frozenset({"bookwalker.com", "www.bookwalker.com"})

_BW_PATH_RE = re.compile(r"^/(volume|series)/([A-Z0-9]+)(?:/([^?#\s]+))?", re.IGNORECASE)
_LD_JSON_RE = re.compile(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_META_DESC_RE = re.compile(
    r"<meta[^>]+(?:name=[\"']description[\"'][^>]+content=[\"']([^\"']*)[\"']|content=[\"']([^\"']*)[\"'][^>]+name=[\"']description[\"'])",
    re.IGNORECASE,
)
_BROWSE_LINK_RE = re.compile(r"href=\"(/browse\?[^\"]+)\"[^>]*>(.*?)</a>", re.DOTALL | re.IGNORECASE)
_SERIES_LINK_RE = re.compile(r"href=\"(/series/([A-Z0-9]+)/[^\"]+)\"", re.IGNORECASE)
_VOLUME_LINK_RE = re.compile(r"href=\"(/volume/([A-Z0-9]+)/[^\"]+)\"", re.IGNORECASE)


def _dedupe_ci(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in items:
        s = str(raw or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


class BookWalkerProvider(BaseMetadataProvider):
    """Metadata provider for BookWalker Global (`bookwalker.com`) volume and series pages."""

    name = "bookwalker"
    label = "BookWalker"

    def __init__(
        self,
        http_client: Optional[httpx.AsyncClient] = None,
        mangabaka_provider: Optional["MangaBakaProvider"] = None,
        min_request_interval: float = 0.5,
    ):
        self._client = http_client
        self._owns_client = http_client is None
        self._mangabaka = mangabaka_provider
        self._min_interval = min_request_interval
        self._last_req_ts = 0.0
        self._rate_lock: Optional[asyncio.Lock] = None

    def _get_lock(self) -> asyncio.Lock:
        if self._rate_lock is None:
            self._rate_lock = asyncio.Lock()
        return self._rate_lock

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=BOOKWALKER_BASE_URL,
                timeout=httpx.Timeout(15.0, connect=8.0),
                follow_redirects=True,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def supports_url(self, url: str) -> bool:
        return self.parse_url_info(url) is not None

    @staticmethod
    def parse_url_info(url: str) -> Optional[Tuple[str, str]]:
        raw = str(url or "").strip()
        if not raw:
            return None
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        if (parsed.hostname or "").lower() not in _ALLOWED_BOOKWALKER_HOSTS:
            return None
        m = _BW_PATH_RE.match(parsed.path or "")
        if not m:
            return None
        return m.group(1).lower(), m.group(2)

    async def _fetch_html(self, url_or_path: str) -> str:
        client = self._ensure_client()
        raw = str(url_or_path or "").strip()
        if raw.lower().startswith(("http://", "https://")):
            parsed = urlparse(raw)
            if (
                parsed.scheme.lower() not in ("http", "https")
                or (parsed.hostname or "").lower() not in _ALLOWED_BOOKWALKER_HOSTS
            ):
                raise ValueError("URL host is not an allowed BookWalker host")
            path_part = parsed.path or "/"
            target = f"{BOOKWALKER_BASE_URL}{path_part}"
            if parsed.query:
                target = f"{target}?{parsed.query}"
        else:
            path_part = raw if raw.startswith("/") else f"/{raw}"
            target = f"{BOOKWALKER_BASE_URL}{path_part}"
        async with self._get_lock():
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
            resp = await client.get(target)
            self._last_req_ts = time.monotonic()

        body = resp.text or ""
        if (
            resp.status_code == 403
            and ("cf-mitigated" in {k.lower() for k in resp.headers.keys()} or "Just a moment" in body or "cf-turnstile" in body)
        ):
            raise RuntimeError("BookWalker returned an anti-bot challenge for this URL")
        resp.raise_for_status()
        if "Just a moment" in body and "cf-turnstile" in body:
            raise RuntimeError("BookWalker returned an anti-bot challenge for this URL")
        return body

    @staticmethod
    def _extract_ld_json_blocks(html_text: str) -> List[Dict[str, Any]]:
        blocks: List[Dict[str, Any]] = []
        for raw_block in _LD_JSON_RE.findall(html_text):
            try:
                parsed = json.loads(raw_block.strip())
                if isinstance(parsed, dict):
                    blocks.append(parsed)
                elif isinstance(parsed, list):
                    blocks.extend(x for x in parsed if isinstance(x, dict))
            except Exception:
                continue
        return blocks

    @staticmethod
    def _extract_browse_facets(html_text: str) -> Tuple[List[str], str, List[str]]:
        authors: List[str] = []
        publisher = ""
        tags: List[str] = []
        for href, raw_label in _BROWSE_LINK_RE.findall(html_text):
            label = strip_html_text(raw_label)
            if not label:
                continue
            href_l = href.lower()
            if "filter.contributor" in href_l:
                authors.append(label)
            elif "filter.publisher" in href_l and not publisher:
                publisher = label
            elif "filter.tags.include" in href_l or "filter.genre" in href_l:
                tags.append(label)
        return _dedupe_ci(authors), publisher, _dedupe_ci(tags)

    def _parse_volume_html(self, html_text: str, url: str) -> Optional[MetadataCandidate]:
        blocks = self._extract_ld_json_blocks(html_text)
        book_ld: Optional[Dict[str, Any]] = None
        breadcrumb_ld: Optional[Dict[str, Any]] = None
        for b in blocks:
            b_type = b.get("@type")
            types = b_type if isinstance(b_type, list) else [b_type]
            if any(t in ("Book", "Product") for t in types):
                book_ld = b
            elif "BreadcrumbList" in types:
                breadcrumb_ld = b

        facet_authors, facet_pub, facet_tags = self._extract_browse_facets(html_text)
        series_matches = _SERIES_LINK_RE.findall(html_text)
        series_url = f"{BOOKWALKER_BASE_URL}{series_matches[0][0]}" if series_matches else None

        title = ""
        desc = ""
        language = "en"
        isbn = ""
        pub_date = ""
        ld_authors: List[str] = []
        publisher = facet_pub
        series_name: Optional[str] = None
        genres: List[str] = []

        if book_ld:
            title = html_lib.unescape(str(book_ld.get("name") or "")).strip()
            desc = strip_html_text(str(book_ld.get("description") or ""))
            language = str(book_ld.get("inLanguage") or "en").strip()
            isbn = str(book_ld.get("isbn") or "").strip()
            raw_dp = str(book_ld.get("datePublished") or "")
            if raw_dp:
                pub_date = raw_dp[:10]
            brand = book_ld.get("brand")
            if isinstance(brand, dict) and brand.get("name") and not publisher:
                publisher = html_lib.unescape(str(brand["name"])).strip()
            raw_auth = book_ld.get("author")
            auth_list = raw_auth if isinstance(raw_auth, list) else ([raw_auth] if raw_auth else [])
            for a in auth_list:
                if isinstance(a, dict) and a.get("name"):
                    ld_authors.append(html_lib.unescape(str(a["name"])).strip())
                elif isinstance(a, str) and a.strip():
                    ld_authors.append(html_lib.unescape(a).strip())

        if breadcrumb_ld:
            for item in breadcrumb_ld.get("itemListElement") or []:
                bname = str(item.get("name") or "").strip()
                if bname in ("Novels", "Light Novels"):
                    genres.append("Light Novel")
                elif bname in ("Manga", "Comics"):
                    genres.append("Manga")

        if not title:
            tm = _TITLE_TAG_RE.search(html_text)
            if tm:
                title = html_lib.unescape(tm.group(1)).split("|")[0].strip()
        if not desc:
            dm = _META_DESC_RE.search(html_text)
            if dm:
                desc = strip_html_text(dm.group(1) or dm.group(2) or "")

        if not title:
            return None

        url_info = self.parse_url_info(url)
        ext_id = url_info[1] if url_info else url
        vol_num = extract_volume_number(title)
        authors = _dedupe_ci(ld_authors + facet_authors)

        return MetadataCandidate(
            provider=self.name,
            external_id=ext_id,
            url=url,
            title=title,
            series_name=series_name,
            volume_number=vol_num,
            authors=authors,
            publisher=publisher,
            language=language,
            description=desc,
            tags=facet_tags,
            genres=_dedupe_ci(genres),
            published_date=pub_date,
            isbn=isbn,
            confidence=1.0,
            match_type="book",
            extra={"series_url": series_url} if series_url else {},
        )

    def _parse_series_html(self, html_text: str, url: str) -> Optional[MetadataCandidate]:
        blocks = self._extract_ld_json_blocks(html_text)
        series_name = ""
        for b in blocks:
            if b.get("@type") == "BreadcrumbList":
                elems = b.get("itemListElement") or []
                if elems:
                    last_name = html_lib.unescape(str(elems[-1].get("name") or "")).strip()
                    if last_name and last_name.lower() not in ("bookwalker", "series"):
                        series_name = last_name
                        break
        if not series_name:
            tm = _TITLE_TAG_RE.search(html_text)
            if tm:
                series_name = html_lib.unescape(tm.group(1)).split("|")[0].strip()
        if not series_name:
            return None

        dm = _META_DESC_RE.search(html_text)
        desc = strip_html_text((dm.group(1) or dm.group(2)) if dm else "")
        authors, publisher, tags = self._extract_browse_facets(html_text)

        volume_urls: List[str] = []
        seen_vols = set()
        for rel_path, _ in _VOLUME_LINK_RE.findall(html_text):
            full = f"{BOOKWALKER_BASE_URL}{rel_path.split('?')[0]}"
            if full not in seen_vols:
                seen_vols.add(full)
                volume_urls.append(full)

        url_info = self.parse_url_info(url)
        ext_id = url_info[1] if url_info else url

        return MetadataCandidate(
            provider=self.name,
            external_id=ext_id,
            url=url.split("?")[0],
            title=series_name,
            series_name=series_name,
            authors=authors,
            publisher=publisher,
            language="en",
            description=desc,
            tags=tags,
            confidence=1.0,
            match_type="series",
            extra={"volume_urls": volume_urls},
        )

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        info = self.parse_url_info(url)
        if not info:
            return None
        kind, _ = info
        html_text = await self._fetch_html(url)

        if kind == "volume":
            vol_cand = self._parse_volume_html(html_text, url)
            if not vol_cand:
                return None
            parent_series_url = (vol_cand.extra or {}).get("series_url")
            if parent_series_url:
                try:
                    ser_html = await self._fetch_html(parent_series_url)
                    ser_cand = self._parse_series_html(ser_html, parent_series_url)
                    if ser_cand:
                        vol_cand.series_name = ser_cand.series_name or vol_cand.series_name
                        vol_cand.tags = _dedupe_ci(vol_cand.tags + ser_cand.tags)
                        if not vol_cand.publisher and ser_cand.publisher:
                            vol_cand.publisher = ser_cand.publisher
                        vol_cand.authors = _dedupe_ci(vol_cand.authors + ser_cand.authors)
                except Exception as exc:
                    logger.debug(f"Could not enrich BookWalker volume from series page {parent_series_url}: {exc}")
            return vol_cand

        ser_cand = self._parse_series_html(html_text, url)
        if not ser_cand:
            return None

        vol_urls = (ser_cand.extra or {}).get("volume_urls") or []
        if target_type == "book" and volume_number is not None and vol_urls:
            vol_int = int(volume_number) if float(volume_number).is_integer() else volume_number
            target_vol_url = None
            pat = re.compile(rf"(?:volume|vol)[- ]?0*{re.escape(str(vol_int))}(?:[/?#]|$)", re.IGNORECASE)
            for vu in vol_urls:
                if pat.search(vu):
                    target_vol_url = vu
                    break
            if target_vol_url:
                try:
                    v_html = await self._fetch_html(target_vol_url)
                    v_cand = self._parse_volume_html(v_html, target_vol_url)
                    if v_cand:
                        v_cand.series_name = ser_cand.series_name
                        v_cand.tags = _dedupe_ci(v_cand.tags + ser_cand.tags)
                        if not v_cand.publisher:
                            v_cand.publisher = ser_cand.publisher
                        v_cand.authors = _dedupe_ci(v_cand.authors + ser_cand.authors)
                        return v_cand
                except Exception as exc:
                    logger.debug(f"Could not fetch BookWalker volume {target_vol_url}: {exc}")
        elif (not ser_cand.genres or not ser_cand.authors or not ser_cand.publisher) and vol_urls:
            # Grab genres (Light Novel / Manga), authors, and publisher from Volume 1 when absent on series page
            try:
                v1_html = await self._fetch_html(vol_urls[0])
                v1_cand = self._parse_volume_html(v1_html, vol_urls[0])
                if v1_cand:
                    if not ser_cand.genres and v1_cand.genres:
                        ser_cand.genres = v1_cand.genres
                    if not ser_cand.authors and v1_cand.authors:
                        ser_cand.authors = v1_cand.authors
                    if not ser_cand.publisher and v1_cand.publisher:
                        ser_cand.publisher = v1_cand.publisher
                    if v1_cand.tags:
                        ser_cand.tags = _dedupe_ci(ser_cand.tags + v1_cand.tags)
            except Exception:
                pass

        return ser_cand

    async def search(
        self,
        query: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        """
        Discovers BookWalker URLs via the local MangaBaka links table (avoiding
        Cloudflare-challenged browse pages) and fetches metadata directly.
        """
        if self._mangabaka is None or not self._mangabaka.is_available():
            return []
        bw_links = await self._mangabaka.find_bookwalker_links(query, limit=limit)
        if not bw_links:
            return []

        results: List[MetadataCandidate] = []
        for link_url, score in bw_links:
            if not self.supports_url(link_url):
                continue
            try:
                cand = await self.fetch_by_url(link_url, target_type=target_type, volume_number=volume_number)
                if cand:
                    cand.confidence = score
                    results.append(cand)
            except Exception as exc:
                logger.debug(f"BookWalker discovery fetch skipped for {link_url}: {exc}")
        return results
