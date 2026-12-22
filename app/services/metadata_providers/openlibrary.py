import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_search_title,
    compute_title_similarity,
    strip_html_text,
)

logger = logging.getLogger("grimmory_proxy.providers.openlibrary")

_OL_BASE = "https://openlibrary.org"
_OL_SHORTHAND_WORK_RE = re.compile(r"^openlibrary:(OL\d+W)$", re.IGNORECASE)
_OL_SHORTHAND_EDITION_RE = re.compile(r"^openlibrary:(OL\d+M)$", re.IGNORECASE)
_OL_SHORTHAND_ISBN_RE = re.compile(r"^openlibrary:([0-9Xx\- ]{10,17})$", re.IGNORECASE)
_OL_WORK_PATH_RE = re.compile(r"/works/(OL\d+W)(?:/|$|\.)", re.IGNORECASE)
_OL_BOOK_PATH_RE = re.compile(r"/books/(OL\d+M)(?:/|$|\.)", re.IGNORECASE)
_OL_ISBN_PATH_RE = re.compile(r"/isbn/([0-9Xx\-]{10,17})(?:/|$|\.)", re.IGNORECASE)
_PURE_ISBN_RE = re.compile(r"^[0-9]{9}[0-9Xx]$|^(?:978|979)[0-9]{10}$")

_OL_SEARCH_FIELDS = (
    "key,title,subtitle,author_name,publisher,first_publish_year,"
    "isbn,language,subject,edition_key,number_of_pages_median"
)

_LANG_3_TO_2 = {
    "eng": "en",
    "ger": "de",
    "deu": "de",
    "fre": "fr",
    "fra": "fr",
    "spa": "es",
    "ita": "it",
    "jpn": "ja",
    "kor": "ko",
    "chi": "zh",
    "zho": "zh",
    "por": "pt",
    "rus": "ru",
    "dut": "nl",
    "nld": "nl",
    "pol": "pl",
    "swe": "sv",
    "nor": "no",
    "dan": "da",
    "fin": "fi",
    "ces": "cs",
    "cze": "cs",
    "hun": "hu",
    "ron": "ro",
    "rum": "ro",
    "tur": "tr",
    "ukr": "uk",
    "ell": "el",
    "gre": "el",
    "heb": "he",
    "ara": "ar",
    "hin": "hi",
    "vie": "vi",
    "ind": "id",
    "cat": "ca",
    "hrv": "hr",
    "srp": "sr",
    "slk": "sk",
    "slo": "sk",
    "slv": "sl",
    "bul": "bg",
}

_KNOWN_GENRES = {
    "fiction": "Fiction",
    "science fiction": "Science Fiction",
    "fantasy": "Fantasy",
    "fantasy fiction": "Fantasy",
    "mystery": "Mystery",
    "thriller": "Thriller",
    "thrillers": "Thriller",
    "romance": "Romance",
    "horror": "Horror",
    "history": "History",
    "biography": "Biography",
    "autobiography": "Biography",
    "nonfiction": "Nonfiction",
    "non-fiction": "Nonfiction",
    "young adult": "Young Adult",
    "children's": "Children's",
    "children": "Children's",
    "philosophy": "Philosophy",
    "science": "Science",
    "self-help": "Self-Help",
    "classics": "Classics",
    "poetry": "Poetry",
    "adventure": "Adventure",
    "crime": "Crime",
    "drama": "Drama",
    "humor": "Humor",
    "historical fiction": "Historical Fiction",
}

_NOISE_SUBJECT_SUBSTRINGS = (
    "accessible book",
    "protected daisy",
    "in library",
    "overdrive",
    "large type books",
    "open library staff picks",
    "reading level",
    "lending library",
    "internet archive wishlist",
    "long now manual for civilization",
    "new york times reviewed",
    "new york times bestseller",
    "nyt:",
    "award:",
)


def _clean_isbn(raw: str) -> str:
    cleaned = "".join(ch for ch in str(raw or "") if ch.isdigit() or ch in ("x", "X")).upper()
    if _PURE_ISBN_RE.match(cleaned):
        return cleaned
    return ""


def _pick_best_isbn(raw_list: Any) -> str:
    if not isinstance(raw_list, list):
        return _clean_isbn(str(raw_list or ""))
    isbn13 = ""
    isbn10 = ""
    for item in raw_list:
        cand = _clean_isbn(str(item or ""))
        if not cand:
            continue
        if len(cand) == 13 and not isbn13:
            isbn13 = cand
            break
        if len(cand) == 10 and not isbn10:
            isbn10 = cand
    return isbn13 or isbn10


def _normalize_ol_language(raw_langs: Any) -> str:
    if not raw_langs:
        return ""
    items: List[str] = []
    if isinstance(raw_langs, str):
        items = [raw_langs]
    elif isinstance(raw_langs, list):
        for entry in raw_langs:
            if isinstance(entry, str):
                items.append(entry)
            elif isinstance(entry, dict) and entry.get("key"):
                items.append(str(entry["key"]).rsplit("/", 1)[-1])
    mapped: List[str] = []
    for code in items:
        c = str(code or "").strip().lower().rsplit("/", 1)[-1]
        if len(c) == 2 and c.isalpha():
            mapped.append(c)
        elif c in _LANG_3_TO_2:
            mapped.append(_LANG_3_TO_2[c])
    if "en" in mapped:
        return "en"
    return mapped[0] if mapped else ""


def _split_ol_subjects(subjects: Any) -> Tuple[List[str], List[str]]:
    if not isinstance(subjects, list):
        return [], []
    genres: List[str] = []
    tags: List[str] = []
    seen_genres = set()
    seen_tags = set()
    for raw in subjects:
        s = str(raw or "").strip()
        if not s or len(s) > 50 or ":" in s or "=" in s:
            continue
        low = s.lower()
        if any(noise in low for noise in _NOISE_SUBJECT_SUBSTRINGS):
            continue
        if low in _KNOWN_GENRES:
            g = _KNOWN_GENRES[low]
            if g.lower() not in seen_genres:
                seen_genres.add(g.lower())
                genres.append(g)
        else:
            if low not in seen_tags:
                seen_tags.add(low)
                tags.append(s)
        if len(tags) >= 20 and len(genres) >= 6:
            break
    return genres[:6], tags[:20]


def _extract_ol_description(raw_desc: Any) -> str:
    if isinstance(raw_desc, str):
        return strip_html_text(raw_desc)
    if isinstance(raw_desc, dict):
        val = raw_desc.get("value")
        if isinstance(val, str):
            return strip_html_text(val)
    return ""


class OpenLibraryProvider(BaseMetadataProvider):
    """Metadata provider using Open Library's public JSON API (`https://openlibrary.org`)."""

    name = "openlibrary"
    label = "Open Library"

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

    def extract_ref_from_url(self, url: str) -> Optional[Tuple[str, str]]:
        raw = str(url or "").strip()
        if not raw:
            return None
        m_sw = _OL_SHORTHAND_WORK_RE.match(raw)
        if m_sw:
            return ("work", m_sw.group(1).upper())
        m_se = _OL_SHORTHAND_EDITION_RE.match(raw)
        if m_se:
            return ("edition", m_se.group(1).upper())
        m_si = _OL_SHORTHAND_ISBN_RE.match(raw)
        if m_si:
            isbn = _clean_isbn(m_si.group(1))
            if isbn:
                return ("isbn", isbn)

        parsed = urlparse(raw)
        if parsed.scheme.lower() in ("http", "https"):
            host = (parsed.netloc or "").split(":")[0].lower()
            if host == "openlibrary.org" or host.endswith(".openlibrary.org"):
                path = parsed.path or ""
                m_w = _OL_WORK_PATH_RE.search(path)
                if m_w:
                    return ("work", m_w.group(1).upper())
                m_b = _OL_BOOK_PATH_RE.search(path)
                if m_b:
                    return ("edition", m_b.group(1).upper())
                m_i = _OL_ISBN_PATH_RE.search(path)
                if m_i:
                    isbn = _clean_isbn(m_i.group(1))
                    if isbn:
                        return ("isbn", isbn)
        return None

    def supports_url(self, url: str) -> bool:
        return self.extract_ref_from_url(url) is not None

    async def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        client = self._ensure_client()
        url = f"{_OL_BASE}{path}"
        async with self._get_rate_lock():
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
            resp = await client.get(url, params=params)
            self._last_req_ts = time.monotonic()

        if resp.status_code == 404:
            return None
        if resp.status_code == 429:
            raise RuntimeError("Open Library rate limit exceeded (HTTP 429). Please retry shortly.")
        if resp.status_code >= 400:
            raise RuntimeError(f"Open Library returned HTTP {resp.status_code}")
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else None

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
            params: Dict[str, Any] = {
                "isbn": isbn_query,
                "limit": max(1, min(limit, 20)),
                "fields": _OL_SEARCH_FIELDS,
            }
            cleaned_q = isbn_query
        else:
            cleaned_q = clean_search_title(raw_q) or raw_q
            params = {
                "q": cleaned_q,
                "limit": max(1, min(max(limit * 2, 10), 25)),
                "fields": _OL_SEARCH_FIELDS,
            }

        data = await self._get_json("/search.json", params=params)
        if not data:
            return []
        docs = data.get("docs")
        if not isinstance(docs, list) or not docs:
            return []

        candidates: List[MetadataCandidate] = []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            key = str(doc.get("key") or "").strip()
            if not key:
                continue
            work_id = key.rsplit("/", 1)[-1]
            title = str(doc.get("title") or "").strip()
            subtitle = str(doc.get("subtitle") or "").strip()
            full_title = f"{title}: {subtitle}" if subtitle and subtitle.lower() not in title.lower() else title
            if not title:
                continue

            if isbn_query:
                score = 0.98
            else:
                score = compute_title_similarity(cleaned_q, [title, full_title])
                if score < 0.25:
                    continue

            authors = [str(a).strip() for a in (doc.get("author_name") or []) if str(a or "").strip()]
            publishers = [str(p).strip() for p in (doc.get("publisher") or []) if str(p or "").strip()]
            publisher = publishers[0] if publishers else ""
            year = doc.get("first_publish_year")
            pub_date = str(year) if year else ""
            isbn = isbn_query or _pick_best_isbn(doc.get("isbn"))
            lang = _normalize_ol_language(doc.get("language"))
            genres, tags = _split_ol_subjects(doc.get("subject"))

            candidates.append(
                MetadataCandidate(
                    provider=self.name,
                    external_id=work_id,
                    url=f"{_OL_BASE}/works/{work_id}",
                    title=full_title,
                    series_name=title if target_type == "series" else None,
                    authors=authors[:10],
                    publisher=publisher,
                    language=lang,
                    published_date=pub_date,
                    isbn=isbn,
                    genres=genres,
                    tags=tags,
                    confidence=score,
                    match_type="series" if target_type == "series" else "book",
                    extra={"series_type": "Book"},
                )
            )

        candidates.sort(key=lambda c: (-c.confidence, c.title.lower()))
        return candidates[: max(1, limit)]

    async def _resolve_author_names(self, work_data: Dict[str, Any]) -> List[str]:
        raw_authors = work_data.get("authors")
        if not isinstance(raw_authors, list):
            return []
        names: List[str] = []
        for entry in raw_authors[:5]:
            if not isinstance(entry, dict):
                continue
            auth_ref = entry.get("author")
            auth_key = auth_ref.get("key") if isinstance(auth_ref, dict) else entry.get("key")
            if not isinstance(auth_key, str) or not auth_key.startswith("/authors/"):
                continue
            try:
                auth_doc = await self._get_json(f"{auth_key}.json")
            except Exception:
                auth_doc = None
            if isinstance(auth_doc, dict) and auth_doc.get("name"):
                names.append(str(auth_doc["name"]).strip())
        return names

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "book",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        ref = self.extract_ref_from_url(url)
        if not ref:
            return None
        ref_kind, ref_id = ref

        edition_data: Optional[Dict[str, Any]] = None
        work_data: Optional[Dict[str, Any]] = None
        work_id = ""
        canonical_url = f"{_OL_BASE}/works/{ref_id}" if ref_kind == "work" else str(url).strip()

        if ref_kind == "isbn":
            edition_data = await self._get_json(f"/isbn/{ref_id}.json")
            canonical_url = f"{_OL_BASE}/isbn/{ref_id}"
        elif ref_kind == "edition":
            edition_data = await self._get_json(f"/books/{ref_id}.json")
            canonical_url = f"{_OL_BASE}/books/{ref_id}"
        else:
            work_id = ref_id
            work_data = await self._get_json(f"/works/{work_id}.json")

        if edition_data and isinstance(edition_data.get("works"), list):
            first_w = edition_data["works"][0]
            if isinstance(first_w, dict) and isinstance(first_w.get("key"), str):
                work_id = first_w["key"].rsplit("/", 1)[-1]
                try:
                    work_data = await self._get_json(f"/works/{work_id}.json")
                except Exception:
                    work_data = None

        if not work_data and not edition_data:
            return None

        base_title = str(
            (edition_data or {}).get("title") or (work_data or {}).get("title") or ""
        ).strip()
        subtitle = str(
            (edition_data or {}).get("subtitle") or (work_data or {}).get("subtitle") or ""
        ).strip()
        full_title = (
            f"{base_title}: {subtitle}"
            if subtitle and subtitle.lower() not in base_title.lower()
            else base_title
        )
        if not full_title:
            return None

        description = _extract_ol_description((work_data or {}).get("description")) or _extract_ol_description(
            (edition_data or {}).get("description")
        )
        subjects = (work_data or {}).get("subjects") or (edition_data or {}).get("subjects") or []
        genres, tags = _split_ol_subjects(subjects)

        publisher = ""
        pub_date = ""
        isbn = ""
        lang = ""

        if edition_data:
            pubs = edition_data.get("publishers") or []
            if isinstance(pubs, list) and pubs:
                publisher = str(pubs[0] or "").strip()
            pub_date = str(edition_data.get("publish_date") or "").strip()
            isbn = _pick_best_isbn(
                list(edition_data.get("isbn_13") or []) + list(edition_data.get("isbn_10") or [])
            )
            lang = _normalize_ol_language(edition_data.get("languages"))

        if work_data and not pub_date:
            pub_date = str(work_data.get("first_publish_date") or "").strip()

        if work_id and (not publisher or not isbn or not lang):
            try:
                ed_resp = await self._get_json(f"/works/{work_id}/editions.json", params={"limit": 5})
            except Exception:
                ed_resp = None
            entries = (ed_resp or {}).get("entries") if isinstance(ed_resp, dict) else None
            if isinstance(entries, list):
                for ed in entries:
                    if not isinstance(ed, dict):
                        continue
                    if not publisher:
                        pubs = ed.get("publishers") or []
                        if isinstance(pubs, list) and pubs:
                            publisher = str(pubs[0] or "").strip()
                    if not isbn:
                        isbn = _pick_best_isbn(
                            list(ed.get("isbn_13") or []) + list(ed.get("isbn_10") or [])
                        )
                    if not lang:
                        lang = _normalize_ol_language(ed.get("languages"))
                    if not pub_date and ed.get("publish_date"):
                        pub_date = str(ed["publish_date"]).strip()
                    if publisher and isbn and lang:
                        break

        authors = await self._resolve_author_names(work_data) if work_data else []
        if not authors and edition_data and isinstance(edition_data.get("by_statement"), str):
            by_stmt = edition_data["by_statement"].strip()
            if by_stmt:
                authors = [by_stmt]

        ext_id = work_id or ref_id
        if work_id and ref_kind == "work":
            canonical_url = f"{_OL_BASE}/works/{work_id}"

        return MetadataCandidate(
            provider=self.name,
            external_id=ext_id,
            url=canonical_url,
            title=full_title,
            series_name=base_title if target_type == "series" else None,
            authors=authors,
            publisher=publisher,
            language=lang,
            description=description,
            genres=genres,
            tags=tags,
            published_date=pub_date[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", pub_date) else pub_date,
            isbn=isbn,
            confidence=1.0,
            match_type="series" if target_type == "series" else "book",
            extra={"series_type": "Book"},
        )
