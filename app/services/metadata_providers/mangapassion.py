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

logger = logging.getLogger("grimmory_proxy.providers.mangapassion")

_MP_API_BASE = "https://api.manga-passion.de"
_MP_WEB_BASE = "https://www.manga-passion.de"

_MP_SHORT_EDITION_RE = re.compile(r"^mangapassion:(?:edition:)?(\d+)$", re.IGNORECASE)
_MP_SHORT_VOLUME_RE = re.compile(r"^mangapassion:volume:(\d+)$", re.IGNORECASE)
_MP_EDITION_PATH_RE = re.compile(r"/editions/(\d+)(?:/|$|\?)", re.IGNORECASE)
_MP_VOLUME_PATH_RE = re.compile(r"/volumes/(\d+)(?:/|$|\?)", re.IGNORECASE)

_MP_LANGUAGE_MAP = {
    0: "de",
}
_MP_SOURCE_TYPE_MAP = {
    0: "Manga",
    1: "Light Novel",
    2: "Artbook",
}


def _clean_isbn(raw: Any) -> str:
    cleaned = "".join(ch for ch in str(raw or "") if ch.isdigit() or ch in ("x", "X")).upper()
    if len(cleaned) in (10, 13):
        return cleaned
    return ""


def _parse_mp_date(obj: Dict[str, Any]) -> str:
    raw_date = str(obj.get("date") or "").strip()
    if raw_date and re.match(r"^\d{4}-\d{2}-\d{2}", raw_date):
        ymd = raw_date[:10]
        try:
            year = int(ymd[:4])
            if 1000 < year < 2900:
                return ymd
        except ValueError:
            pass
    y = obj.get("year")
    if isinstance(y, int) and 1000 < y < 2900:
        m = obj.get("month")
        d = obj.get("day")
        if isinstance(m, int) and 1 <= m <= 12:
            if isinstance(d, int) and 1 <= d <= 31:
                return f"{y:04d}-{m:02d}-{d:02d}"
            return f"{y:04d}-{m:02d}"
        return f"{y:04d}"
    return ""


def _dedupe_ci(values: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in values:
        s = str(raw or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def _extract_source_metadata(sources: Any) -> Tuple[List[str], List[str], List[str], str, List[str]]:
    """
    Returns `(authors, genres, tags, series_type, alt_titles)` from Manga Passion `sources`.
    Tag types: 0 = demographics (tags), 1 = genres; types 2/3/4 (imprints/extras/print features) ignored.
    """
    if not isinstance(sources, list):
        return [], [], [], "", []

    authors: List[str] = []
    genres: List[str] = []
    tags: List[str] = []
    alt_titles: List[str] = []
    series_type = ""

    for src in sources:
        if not isinstance(src, dict):
            continue
        if not series_type:
            st_val = src.get("type")
            if isinstance(st_val, int) and st_val in _MP_SOURCE_TYPE_MAP:
                series_type = _MP_SOURCE_TYPE_MAP[st_val]
        for tk in ("romaji", "title"):
            tv = str(src.get(tk) or "").strip()
            if tv:
                alt_titles.append(tv)
        for c_rel in src.get("contributors") or []:
            if not isinstance(c_rel, dict):
                continue
            contrib = c_rel.get("contributor")
            if isinstance(contrib, dict) and contrib.get("name"):
                authors.append(str(contrib["name"]).strip())
        for t_obj in src.get("tags") or []:
            if not isinstance(t_obj, dict):
                continue
            t_name = str(t_obj.get("name") or "").strip()
            if not t_name:
                continue
            t_type = t_obj.get("type")
            if t_type == 1:
                genres.append(t_name)
            elif t_type == 0:
                tags.append(t_name)

    return _dedupe_ci(authors), _dedupe_ci(genres), _dedupe_ci(tags), series_type, _dedupe_ci(alt_titles)


def _map_age_and_content_rating(raw_age: Any, genres: List[str]) -> Tuple[Optional[int], Optional[str]]:
    age_rating: Optional[int] = None
    if isinstance(raw_age, int) and raw_age >= 0:
        age_rating = raw_age
    elif isinstance(raw_age, str) and raw_age.strip().isdigit():
        age_rating = int(raw_age.strip())

    content_rating: Optional[str] = None
    if age_rating is not None:
        if age_rating >= 18:
            content_rating = "ADULT"
        elif age_rating >= 16:
            content_rating = "MATURE"
        elif age_rating >= 12:
            content_rating = "TEEN"
        else:
            content_rating = "EVERYONE"

    if any(g.lower() == "hentai" for g in genres):
        content_rating = "ADULT"
        if age_rating is None or age_rating < 18:
            age_rating = 18

    return age_rating, content_rating


def _volume_matches_number(vol: Dict[str, Any], target_num: float) -> bool:
    num = vol.get("number")
    if num is None:
        return False
    try:
        start_n = float(num)
    except (TypeError, ValueError):
        return False
    if abs(start_n - target_num) < 0.01:
        return True
    last = vol.get("lastNumber")
    if last is not None:
        try:
            end_n = float(last)
            if start_n <= target_num <= end_n:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _format_volume_number_label(vol: Dict[str, Any]) -> str:
    num = vol.get("number")
    last = vol.get("lastNumber")
    if num is None:
        return ""
    try:
        s_val = float(num)
        s_txt = str(int(s_val)) if s_val.is_integer() else str(s_val)
    except (TypeError, ValueError):
        return str(num)
    if last is not None:
        try:
            e_val = float(last)
            e_txt = str(int(e_val)) if e_val.is_integer() else str(e_val)
            if e_txt != s_txt:
                return f"{s_txt}-{e_txt}"
        except (TypeError, ValueError):
            pass
    return s_txt


class MangaPassionProvider(BaseMetadataProvider):
    """Metadata provider for Manga Passion (`https://api.manga-passion.de`)."""

    name = "mangapassion"
    label = "Manga Passion"

    def __init__(
        self,
        http_client: Optional[httpx.AsyncClient] = None,
        min_request_interval: float = 0.2,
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

    def extract_ref_from_url(self, url: str) -> Optional[Tuple[str, int]]:
        raw = str(url or "").strip()
        if not raw:
            return None
        m_sv = _MP_SHORT_VOLUME_RE.match(raw)
        if m_sv:
            return ("volume", int(m_sv.group(1)))
        m_se = _MP_SHORT_EDITION_RE.match(raw)
        if m_se:
            return ("edition", int(m_se.group(1)))

        parsed = urlparse(raw)
        if parsed.scheme.lower() in ("http", "https"):
            host = (parsed.netloc or "").split(":")[0].lower()
            if host == "manga-passion.de" or host.endswith(".manga-passion.de"):
                path = parsed.path or ""
                m_v = _MP_VOLUME_PATH_RE.search(path)
                if m_v:
                    return ("volume", int(m_v.group(1)))
                m_e = _MP_EDITION_PATH_RE.search(path)
                if m_e:
                    return ("edition", int(m_e.group(1)))
        return None

    def supports_url(self, url: str) -> bool:
        return self.extract_ref_from_url(url) is not None

    async def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        client = self._ensure_client()
        url = f"{_MP_API_BASE}{path}"
        async with self._get_rate_lock():
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
            resp = await client.get(url, params=params)
            self._last_req_ts = time.monotonic()

        if resp.status_code == 404:
            return None
        if resp.status_code == 429:
            raise RuntimeError("Manga Passion rate limit exceeded (HTTP 429). Please retry shortly.")
        if resp.status_code >= 400:
            raise RuntimeError(f"Manga Passion API returned HTTP {resp.status_code}")
        return resp.json() if resp.content else None

    def _build_edition_candidate(
        self,
        ed: Dict[str, Any],
        target_type: str = "series",
        confidence: float = 0.0,
    ) -> Optional[MetadataCandidate]:
        ed_id = ed.get("id")
        ed_title = str(ed.get("title") or "").strip()
        if ed_id is None or not ed_title:
            return None

        authors, genres, tags, series_type, _ = _extract_source_metadata(ed.get("sources"))
        pubs = ed.get("publishers") or []
        publisher = ""
        if isinstance(pubs, list) and pubs and isinstance(pubs[0], dict):
            publisher = str(pubs[0].get("name") or "").strip()

        raw_lang = ed.get("language")
        language = _MP_LANGUAGE_MAP.get(raw_lang, "de") if isinstance(raw_lang, int) else "de"
        description = strip_html_text(str(ed.get("description") or ""))
        age_rating, content_rating = _map_age_and_content_rating(ed.get("ageRating"), genres)

        isbn = ""
        pub_date = ""
        all_in_one = ed.get("allInOne")
        if isinstance(all_in_one, dict):
            isbn = _clean_isbn(all_in_one.get("isbn13")) or _clean_isbn(all_in_one.get("isbn10"))
            pub_date = _parse_mp_date(all_in_one)
            if not description and all_in_one.get("description"):
                description = strip_html_text(str(all_in_one["description"]))

        extra: Dict[str, Any] = {}
        if series_type:
            extra["series_type"] = series_type
        num_vols = ed.get("numVolumes")
        if isinstance(num_vols, int) and num_vols > 0:
            extra["volume_count"] = num_vols

        return MetadataCandidate(
            provider=self.name,
            external_id=f"edition:{ed_id}",
            url=f"{_MP_WEB_BASE}/editions/{ed_id}",
            title=ed_title,
            series_name=ed_title,
            authors=authors,
            publisher=publisher,
            language=language,
            description=description,
            genres=genres,
            tags=tags,
            published_date=pub_date,
            isbn=isbn,
            age_rating=age_rating,
            content_rating=content_rating,
            confidence=confidence,
            match_type="series" if target_type == "series" else "book",
            extra=extra,
        )

    def _build_volume_candidate(
        self,
        vol: Dict[str, Any],
        edition: Optional[Dict[str, Any]] = None,
        confidence: float = 0.0,
    ) -> Optional[MetadataCandidate]:
        vol_id = vol.get("id")
        if vol_id is None:
            return None
        ed = edition if isinstance(edition, dict) else (vol.get("edition") if isinstance(vol.get("edition"), dict) else {})
        ed_title = str(ed.get("title") or "").strip()
        num_label = _format_volume_number_label(vol)
        vol_subtitle = str(vol.get("title") or "").strip()

        if ed_title and num_label:
            title = f"{ed_title} {num_label}"
            if vol_subtitle:
                title = f"{title}: {vol_subtitle}"
        elif ed_title:
            title = f"{ed_title}: {vol_subtitle}" if vol_subtitle else ed_title
        else:
            title = vol_subtitle or f"Volume {vol_id}"

        authors, genres, tags, series_type, _ = _extract_source_metadata(ed.get("sources"))
        pubs = ed.get("publishers") or []
        publisher = ""
        if isinstance(pubs, list) and pubs and isinstance(pubs[0], dict):
            publisher = str(pubs[0].get("name") or "").strip()

        raw_lang = ed.get("language")
        language = _MP_LANGUAGE_MAP.get(raw_lang, "de") if isinstance(raw_lang, int) else "de"
        description = strip_html_text(str(vol.get("description") or ed.get("description") or ""))
        raw_age = vol.get("ageRating") if vol.get("ageRating") is not None else ed.get("ageRating")
        age_rating, content_rating = _map_age_and_content_rating(raw_age, genres)
        isbn = _clean_isbn(vol.get("isbn13")) or _clean_isbn(vol.get("isbn10"))
        pub_date = _parse_mp_date(vol)

        vol_num_float: Optional[float] = None
        if vol.get("number") is not None:
            try:
                vol_num_float = float(vol["number"])
            except (TypeError, ValueError):
                vol_num_float = None

        extra: Dict[str, Any] = {"item_kind": "volume"}
        if series_type:
            extra["series_type"] = series_type

        return MetadataCandidate(
            provider=self.name,
            external_id=f"volume:{vol_id}",
            url=f"{_MP_WEB_BASE}/volumes/{vol_id}",
            title=title,
            series_name=ed_title or None,
            volume_number=vol_num_float,
            authors=authors,
            publisher=publisher,
            language=language,
            description=description,
            genres=genres,
            tags=tags,
            published_date=pub_date,
            isbn=isbn,
            age_rating=age_rating,
            content_rating=content_rating,
            confidence=confidence,
            match_type="book",
            extra=extra,
        )

    async def search(
        self,
        query: str,
        target_type: str = "book",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        cleaned_q = clean_search_title(query) or str(query or "").strip()
        if not cleaned_q:
            return []

        raw_list = await self._get_json(
            "/editions",
            params={"search": cleaned_q, "itemsPerPage": min(max(limit * 2, 10), 25)},
        )
        if not isinstance(raw_list, list) or not raw_list:
            return []

        scored_editions: List[Tuple[float, Dict[str, Any]]] = []
        for ed in raw_list:
            if not isinstance(ed, dict):
                continue
            ed_title = str(ed.get("title") or "").strip()
            _, _, _, _, alt_titles = _extract_source_metadata(ed.get("sources"))
            sim = compute_title_similarity(cleaned_q, [ed_title, *alt_titles])
            if sim < 0.25:
                continue
            scored_editions.append((sim, ed))

        scored_editions.sort(key=lambda pair: (-pair[0], str(pair[1].get("title") or "").lower()))

        candidates: List[MetadataCandidate] = []
        if target_type == "book" and volume_number is not None:
            for sim, ed in scored_editions[:3]:
                ed_id = ed.get("id")
                if ed_id is None:
                    continue
                try:
                    vols = await self._get_json(
                        f"/editions/{ed_id}/volumes",
                        params={"order[number]": "asc", "itemsPerPage": 200},
                    )
                except Exception:
                    vols = None
                if isinstance(vols, list):
                    for vol in vols:
                        if isinstance(vol, dict) and _volume_matches_number(vol, float(volume_number)):
                            cand = self._build_volume_candidate(
                                vol,
                                edition=ed,
                                confidence=min(0.99, round(sim + 0.03, 4)),
                            )
                            if cand:
                                candidates.append(cand)
                            break

        for sim, ed in scored_editions:
            cand = self._build_edition_candidate(ed, target_type=target_type, confidence=sim)
            if cand:
                candidates.append(cand)
            if len(candidates) >= max(1, limit) * 2:
                break

        candidates.sort(key=lambda c: (-c.confidence, c.title.lower()))
        return candidates[: max(1, limit)]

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

        if ref_kind == "volume":
            vol = await self._get_json(f"/volumes/{ref_id}")
            if not isinstance(vol, dict):
                return None
            return self._build_volume_candidate(vol, confidence=1.0)

        ed = await self._get_json(f"/editions/{ref_id}")
        if not isinstance(ed, dict):
            return None

        if target_type == "book" and volume_number is not None:
            try:
                vols = await self._get_json(
                    f"/editions/{ref_id}/volumes",
                    params={"order[number]": "asc", "itemsPerPage": 200},
                )
            except Exception:
                vols = None
            if isinstance(vols, list):
                for vol in vols:
                    if isinstance(vol, dict) and _volume_matches_number(vol, float(volume_number)):
                        vid = vol.get("id")
                        if vid is not None:
                            full_vol = await self._get_json(f"/volumes/{vid}")
                            if isinstance(full_vol, dict):
                                return self._build_volume_candidate(full_vol, edition=ed, confidence=1.0)
                        return self._build_volume_candidate(vol, edition=ed, confidence=1.0)

        return self._build_edition_candidate(ed, target_type=target_type, confidence=1.0)
