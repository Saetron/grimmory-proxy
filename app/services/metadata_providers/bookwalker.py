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

_BW_PATH_RE = re.compile(r"^/(volume|chapter|series)/([A-Z0-9]+)(?:/([^?#\s]+))?", re.IGNORECASE)
_LD_JSON_RE = re.compile(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_META_DESC_RE = re.compile(
    r"<meta[^>]+(?:name=[\"']description[\"'][^>]+content=[\"']([^\"']*)[\"']|content=[\"']([^\"']*)[\"'][^>]+name=[\"']description[\"'])",
    re.IGNORECASE,
)
_BROWSE_LINK_RE = re.compile(r"href=\"(/browse\?[^\"]+)\"[^>]*>(.*?)</a>", re.DOTALL | re.IGNORECASE)
_SERIES_LINK_RE = re.compile(r"href=\"(/series/([A-Z0-9]+)/[^\"?#]+)\"", re.IGNORECASE)
_LIST_SERIES_ANCHOR_RE = re.compile(r"<a\b([^>]*_listLink[^>]*)>", re.IGNORECASE)
_HREF_SERIES_RE = re.compile(r'href="(/series/([A-Z0-9]+)/[^"?#]+)"', re.IGNORECASE)
_ENTRY_LINK_RE = re.compile(r'href="(/(volume|chapter)/([A-Z0-9]+)/([^"?#]+))"', re.IGNORECASE)
_OPEN_TAG_RE = re.compile(r"<[a-z0-9]+\b[^>]*>", re.IGNORECASE)
_ARIA_LABEL_RE = re.compile(r'aria-label="([^"]+)"', re.IGNORECASE)
_NEXT_F_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[\d+,\s*("(?:[^"\\]|\\.)*")\]\)', re.DOTALL)
_RSC_CHILDREN_STR_RE = re.compile(r'"children"\s*:\s*("(?:[^"\\]|\\.)*")')
_ISBN_FALLBACK_RE = re.compile(r'"isbn"\s*:\s*"([0-9Xx\-]{10,17})"')
_WHITESPACE_RE = re.compile(r"\s+")
_NUM_HASH_RE = re.compile(r"#\s*(\d+(?:\.\d+)?)\b")
_NUM_SLUG_END_RE = re.compile(r"(?:^|-)(\d{1,5}(?:\.\d+)?)$")


def _normalize_isbn(raw: Any) -> str:
    cleaned = "".join(ch for ch in str(raw or "") if ch.isdigit() or ch in ("x", "X")).upper()
    if len(cleaned) in (10, 13):
        return cleaned
    return ""


def _clean_multiline_text(text: str) -> str:
    if not text:
        return ""
    unescaped = html_lib.unescape(str(text)).replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in unescaped.splitlines()]
    joined = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def _extract_rsc_expanded_description(html_text: str, meta_desc: str) -> str:
    clean_meta = _clean_multiline_text(strip_html_text(meta_desc)) if meta_desc else ""
    if not clean_meta:
        return ""
    norm_meta = _WHITESPACE_RE.sub(" ", clean_meta).strip()
    prefix = norm_meta[:40].lower()
    best_match = ""

    for raw_outer in _NEXT_F_PUSH_RE.findall(html_text):
        try:
            chunk = json.loads(raw_outer)
        except Exception:
            continue
        if not isinstance(chunk, str) or "children" not in chunk:
            continue
        for raw_inner in _RSC_CHILDREN_STR_RE.findall(chunk):
            try:
                val = json.loads(raw_inner)
            except Exception:
                continue
            if not isinstance(val, str) or len(val) < len(prefix):
                continue
            norm_val = _WHITESPACE_RE.sub(" ", val).strip()
            if norm_val.lower() == norm_meta.lower() or (len(prefix) >= 20 and norm_val.lower().startswith(prefix)):
                candidate = _clean_multiline_text(val)
                if "\n" in candidate:
                    return candidate
                if len(candidate) > len(best_match):
                    best_match = candidate

    return best_match or clean_meta


def _combine_descriptions(short_desc: str, long_desc: str) -> str:
    s_clean = _clean_multiline_text(strip_html_text(short_desc)) if short_desc else ""
    l_clean = _clean_multiline_text(long_desc) if long_desc else ""
    if not s_clean:
        return l_clean
    if not l_clean:
        return s_clean
    s_norm = _WHITESPACE_RE.sub(" ", s_clean).strip().lower()
    l_norm = _WHITESPACE_RE.sub(" ", l_clean).strip().lower()
    if s_norm in l_norm:
        return l_clean
    if l_norm in s_norm:
        return s_clean
    return f"{s_clean}\n\n{l_clean}"


def _extract_entry_number(label: str, slug: str = "") -> Optional[float]:
    m_hash = _NUM_HASH_RE.search(label or "")
    if m_hash:
        try:
            return float(m_hash.group(1))
        except ValueError:
            pass
    num = extract_volume_number(label or "")
    if num is not None:
        return num
    m_slug = _NUM_SLUG_END_RE.search((slug or "").strip("/"))
    if m_slug:
        try:
            return float(m_slug.group(1))
        except ValueError:
            pass
    return None


def _extract_parent_series_url(html_text: str) -> Optional[str]:
    for attrs in _LIST_SERIES_ANCHOR_RE.findall(html_text):
        m = _HREF_SERIES_RE.search(attrs)
        if m:
            return f"{BOOKWALKER_BASE_URL}{m.group(1)}"
    series_matches = _SERIES_LINK_RE.findall(html_text)
    return f"{BOOKWALKER_BASE_URL}{series_matches[0][0]}" if series_matches else None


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
    def _extract_browse_facets(html_text: str) -> Tuple[List[str], str, List[str], List[str]]:
        authors: List[str] = []
        publisher = ""
        tags: List[str] = []
        genres: List[str] = []
        for href, raw_label in _BROWSE_LINK_RE.findall(html_text):
            label = strip_html_text(raw_label)
            if not label:
                continue
            href_l = href.lower()
            if "filter.contributor" in href_l:
                authors.append(label)
            elif "filter.publisher" in href_l and not publisher:
                publisher = label
            elif "genres.include" in href_l or "filter.genre" in href_l:
                genres.append(label)
            elif "filter.tags.include" in href_l:
                tags.append(label)
        return _dedupe_ci(authors), publisher, _dedupe_ci(tags), _dedupe_ci(genres)

    @staticmethod
    def _extract_series_entries(html_text: str) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        seen_ids = set()

        card_matches = [
            m
            for m in _OPEN_TAG_RE.finditer(html_text)
            if 'data-track-category="series"' in m.group(0).lower()
            and 'data-track-tap="child"' in m.group(0).lower()
        ]
        if card_matches:
            for idx, cm in enumerate(card_matches):
                start = cm.start()
                end = card_matches[idx + 1].start() if idx + 1 < len(card_matches) else min(len(html_text), start + 2500)
                chunk = html_text[start:end]
                lm = _ENTRY_LINK_RE.search(chunk)
                if not lm:
                    continue
                rel_path, kind, ext_id, slug = lm.group(1), lm.group(2).lower(), lm.group(3), lm.group(4)
                if ext_id in seen_ids:
                    continue
                seen_ids.add(ext_id)
                am = _ARIA_LABEL_RE.search(chunk)
                label = html_lib.unescape(am.group(1)).strip() if am else ""
                if not label or label.lower() == "cover":
                    label = slug.replace("-", " ").title()
                entries.append({
                    "external_id": ext_id,
                    "kind": kind,
                    "url": f"{BOOKWALKER_BASE_URL}{rel_path}",
                    "label": label,
                    "number": _extract_entry_number(label, slug),
                })
        else:
            for rel_path, kind, ext_id, slug in _ENTRY_LINK_RE.findall(html_text):
                if ext_id in seen_ids:
                    continue
                seen_ids.add(ext_id)
                label = slug.replace("-", " ").title()
                entries.append({
                    "external_id": ext_id,
                    "kind": kind.lower(),
                    "url": f"{BOOKWALKER_BASE_URL}{rel_path}",
                    "label": label,
                    "number": _extract_entry_number(label, slug),
                })

        entries.sort(
            key=lambda e: (
                0 if e["kind"] == "volume" else 1,
                e["number"] if e["number"] is not None else 999999.0,
                e["label"].lower(),
            )
        )
        return entries

    def _parse_volume_html(self, html_text: str, url: str, kind: str = "volume") -> Optional[MetadataCandidate]:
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

        facet_authors, facet_pub, facet_tags, facet_genres = self._extract_browse_facets(html_text)
        series_url = _extract_parent_series_url(html_text)

        title = ""
        short_desc = ""
        language = "en"
        isbn = ""
        pub_date = ""
        ld_authors: List[str] = []
        publisher = facet_pub
        series_name: Optional[str] = None
        genres: List[str] = []

        if book_ld:
            title = html_lib.unescape(str(book_ld.get("name") or "")).strip()
            short_desc = str(book_ld.get("description") or "")
            language = str(book_ld.get("inLanguage") or "en").strip()
            isbn = _normalize_isbn(book_ld.get("isbn"))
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

        if not isbn:
            im = _ISBN_FALLBACK_RE.search(html_text)
            if im:
                isbn = _normalize_isbn(im.group(1))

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

        dm = _META_DESC_RE.search(html_text)
        raw_meta_desc = (dm.group(1) or dm.group(2) or "") if dm else ""
        expanded_desc = _extract_rsc_expanded_description(html_text, raw_meta_desc)
        desc = _combine_descriptions(short_desc, expanded_desc)

        if not title:
            return None

        url_info = self.parse_url_info(url)
        ext_id = url_info[1] if url_info else url
        slug = urlparse(url).path.rstrip("/").split("/")[-1]
        vol_num = _extract_entry_number(title, slug)
        authors = _dedupe_ci(ld_authors + facet_authors)

        extra: Dict[str, Any] = {"item_kind": kind}
        if series_url:
            extra["series_url"] = series_url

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
            genres=_dedupe_ci(genres + facet_genres),
            published_date=pub_date,
            isbn=isbn,
            confidence=1.0,
            match_type="book",
            extra=extra,
        )

    def _parse_series_html(self, html_text: str, url: str) -> Optional[MetadataCandidate]:
        blocks = self._extract_ld_json_blocks(html_text)
        series_name = ""
        short_desc = ""
        ld_authors: List[str] = []
        ld_publisher = ""
        ld_genres: List[str] = []
        for b in blocks:
            b_type = b.get("@type")
            types = b_type if isinstance(b_type, list) else [b_type]
            if "BookSeries" in types:
                if b.get("name") and not series_name:
                    series_name = html_lib.unescape(str(b["name"])).strip()
                if b.get("description") and not short_desc:
                    short_desc = str(b["description"])
                pub_obj = b.get("publisher")
                if isinstance(pub_obj, dict) and pub_obj.get("name"):
                    ld_publisher = html_lib.unescape(str(pub_obj["name"])).strip()
                raw_auth = b.get("author")
                auth_list = raw_auth if isinstance(raw_auth, list) else ([raw_auth] if raw_auth else [])
                for a in auth_list:
                    if isinstance(a, dict) and a.get("name"):
                        ld_authors.append(html_lib.unescape(str(a["name"])).strip())
                    elif isinstance(a, str) and a.strip():
                        ld_authors.append(html_lib.unescape(a).strip())
                raw_genre = b.get("genre")
                if isinstance(raw_genre, list):
                    ld_genres.extend(str(g).strip() for g in raw_genre if str(g or "").strip())
            elif "BreadcrumbList" in types:
                elems = b.get("itemListElement") or []
                if elems and not series_name:
                    last_name = html_lib.unescape(str(elems[-1].get("name") or "")).strip()
                    if last_name and last_name.lower() not in ("bookwalker", "series"):
                        series_name = last_name
                for item in elems:
                    bname = str(item.get("name") or "").strip()
                    if bname in ("Novels", "Light Novels"):
                        ld_genres.append("Light Novel")
                    elif bname in ("Manga", "Comics"):
                        ld_genres.append("Manga")

        if not series_name:
            tm = _TITLE_TAG_RE.search(html_text)
            if tm:
                series_name = html_lib.unescape(tm.group(1)).split("|")[0].strip()
        if not series_name:
            return None

        dm = _META_DESC_RE.search(html_text)
        raw_meta_desc = (dm.group(1) or dm.group(2) or "") if dm else ""
        expanded_desc = _extract_rsc_expanded_description(html_text, raw_meta_desc)
        desc = _combine_descriptions(short_desc, expanded_desc)

        facet_authors, facet_pub, tags, facet_genres = self._extract_browse_facets(html_text)
        authors = _dedupe_ci(ld_authors + facet_authors)
        publisher = facet_pub or ld_publisher

        entries = self._extract_series_entries(html_text)
        volume_urls = [e["url"] for e in entries]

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
            genres=_dedupe_ci(ld_genres + facet_genres),
            confidence=1.0,
            match_type="series",
            extra={"volume_urls": volume_urls, "entries": entries},
        )

    async def fetch_series_entries(self, series_url: str) -> Dict[str, Any]:
        """Fetches a BookWalker series page and returns its metadata candidate plus volume/chapter entries."""
        base_url = str(series_url or "").split("?")[0].rstrip("/")
        html_text = await self._fetch_html(base_url)
        ser_cand = self._parse_series_html(html_text, base_url)
        if not ser_cand:
            raise ValueError("Could not parse BookWalker series page")

        entries_by_id: Dict[str, Dict[str, Any]] = {
            e["external_id"]: e for e in ((ser_cand.extra or {}).get("entries") or [])
        }
        kinds_found = {e["kind"] for e in entries_by_id.values()}

        # Probe explicit tabs when the landing view didn't show both volumes and chapters
        tabs_to_probe: List[str] = []
        if "volume" not in kinds_found:
            tabs_to_probe.append("volumes")
        if "chapter" not in kinds_found:
            tabs_to_probe.append("chapters")

        for tab in tabs_to_probe:
            try:
                tab_html = await self._fetch_html(f"{base_url}?tab={tab}")
                for entry in self._extract_series_entries(tab_html):
                    entries_by_id.setdefault(entry["external_id"], entry)
            except Exception as exc:
                logger.debug(f"Could not probe BookWalker series tab '{tab}' for {base_url}: {exc}")

        entries = sorted(
            entries_by_id.values(),
            key=lambda e: (
                0 if e["kind"] == "volume" else 1,
                e["number"] if e["number"] is not None else 999999.0,
                e["label"].lower(),
            ),
        )
        ser_cand.extra["entries"] = entries
        ser_cand.extra["volume_urls"] = [e["url"] for e in entries]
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
        kind, _ = info
        html_text = await self._fetch_html(url)

        if kind in ("volume", "chapter"):
            vol_cand = self._parse_volume_html(html_text, url, kind=kind)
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
                        vol_cand.genres = _dedupe_ci(vol_cand.genres + ser_cand.genres)
                        if not vol_cand.publisher and ser_cand.publisher:
                            vol_cand.publisher = ser_cand.publisher
                        vol_cand.authors = _dedupe_ci(vol_cand.authors + ser_cand.authors)
                except Exception as exc:
                    logger.debug(f"Could not enrich BookWalker {kind} from series page {parent_series_url}: {exc}")
            return vol_cand

        ser_cand = self._parse_series_html(html_text, url)
        if not ser_cand:
            return None

        vol_urls = (ser_cand.extra or {}).get("volume_urls") or []
        if target_type == "book" and volume_number is not None and vol_urls:
            vol_int = int(volume_number) if float(volume_number).is_integer() else volume_number
            target_vol_url = None
            pat = re.compile(rf"(?:volume|vol|chapter|ch|-)0*{re.escape(str(vol_int))}(?:[/?#]|$)", re.IGNORECASE)
            for vu in vol_urls:
                if pat.search(vu):
                    target_vol_url = vu
                    break
            if target_vol_url:
                try:
                    v_info = self.parse_url_info(target_vol_url)
                    v_kind = v_info[0] if v_info else "volume"
                    v_html = await self._fetch_html(target_vol_url)
                    v_cand = self._parse_volume_html(v_html, target_vol_url, kind=v_kind)
                    if v_cand:
                        v_cand.series_name = ser_cand.series_name
                        v_cand.tags = _dedupe_ci(v_cand.tags + ser_cand.tags)
                        v_cand.genres = _dedupe_ci(v_cand.genres + ser_cand.genres)
                        if not v_cand.publisher:
                            v_cand.publisher = ser_cand.publisher
                        v_cand.authors = _dedupe_ci(v_cand.authors + ser_cand.authors)
                        return v_cand
                except Exception as exc:
                    logger.debug(f"Could not fetch BookWalker entry {target_vol_url}: {exc}")
        elif (not ser_cand.genres or not ser_cand.authors or not ser_cand.publisher) and vol_urls:
            # Grab genres (Light Novel / Manga), authors, and publisher from Volume/Chapter 1 when absent on series page
            try:
                v1_info = self.parse_url_info(vol_urls[0])
                v1_kind = v1_info[0] if v1_info else "volume"
                v1_html = await self._fetch_html(vol_urls[0])
                v1_cand = self._parse_volume_html(v1_html, vol_urls[0], kind=v1_kind)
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
