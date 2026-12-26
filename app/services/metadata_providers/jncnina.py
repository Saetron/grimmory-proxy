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
    clean_isbn,
    clean_search_title,
    compute_title_similarity,
    extract_volume_number,
    strip_html_text,
)

logger = logging.getLogger("grimmory_proxy.providers.jncnina")

JNCNINA_BASE_URL = "https://jnc-nina.eu"
JNCNINA_API_BASE = "https://api.jnc-nina.eu"
_ALLOWED_JNCNINA_HOSTS = frozenset({"jnc-nina.eu", "www.jnc-nina.eu"})

_JNCNINA_SHORTHAND_RE = re.compile(
    r"^jnc-?nina:(?:(series|volume|vol|read):)?([a-z0-9][a-z0-9\-_]*)$",
    re.IGNORECASE,
)
_JNCNINA_PATH_RE = re.compile(
    r"^/(?:(?P<locale>de|fr)/)?(?P<kind>series|s|read)/(?P<slug>[^/?#]+)",
    re.IGNORECASE,
)
_FR_MARKER_RE = re.compile(
    r"(?i)(?:\btome\s*\d|\(fr\)|-fr$|\b(?:nouvelle|princesse|aventure|r[ée]incarnation|guillotine|de\s+la|d'une|une|les|des)\b)"
)
_DE_MARKER_RE = re.compile(
    r"(?i)(?:\bband\s*\d|\(de\)|-de$|\b(?:die|der|das|ein|eine|und|liebe|schule|kampf|m[äa]dchen)\b)"
)

_JNCNINA_GENRE_MAP = {
    "NOVEL": "Light Novel",
    "MANGA": "Manga",
    "AUDIOBOOK": "Audiobook",
}


def _infer_locale(
    explicit_locale: Optional[str] = None,
    series_obj: Optional[Dict[str, Any]] = None,
    volumes: Optional[List[Dict[str, Any]]] = None,
) -> str:
    loc = str(explicit_locale or "").strip().lower()
    if loc in ("de", "fr"):
        return loc

    parts: List[str] = []
    if isinstance(series_obj, dict):
        for k in ("slug", "shortTitle", "title", "description"):
            v = series_obj.get(k)
            if v:
                parts.append(str(v))
        for t in series_obj.get("tags") or []:
            if t:
                parts.append(str(t))
    if volumes:
        for vol in volumes[:2]:
            if isinstance(vol, dict):
                for k in ("slug", "shortTitle", "title"):
                    v = vol.get(k)
                    if v:
                        parts.append(str(v))

    blob = " ".join(parts)
    if not blob:
        return "de"

    slug_low = str((series_obj or {}).get("slug") or "").lower()
    short_low = str((series_obj or {}).get("shortTitle") or "").lower()
    if slug_low.endswith("-fr") or "(fr)" in short_low or short_low.endswith("-fr"):
        return "fr"
    if slug_low.endswith("-de") or "(de)" in short_low or short_low.endswith("-de"):
        return "de"

    fr_hits = len(_FR_MARKER_RE.findall(blob))
    de_hits = len(_DE_MARKER_RE.findall(blob))
    if fr_hits > de_hits:
        return "fr"
    return "de"


def _extract_jncnina_creators(
    volumes: List[Dict[str, Any]],
    matched_vol: Optional[Dict[str, Any]],
) -> List[str]:
    sources = ([matched_vol] if matched_vol else []) + volumes[:2]
    authors: List[str] = []
    illustrators: List[str] = []
    seen_a = set()
    seen_i = set()
    for vol in sources:
        if not isinstance(vol, dict):
            continue
        for cr in vol.get("creators") or []:
            if not isinstance(cr, dict):
                continue
            name = str(cr.get("name") or "").strip()
            role = str(cr.get("role") or "").upper()
            if not name:
                continue
            if role in ("AUTHOR", "WRITER", "STORY"):
                if name.lower() not in seen_a:
                    seen_a.add(name.lower())
                    authors.append(name)
            elif role in ("ILLUSTRATOR", "ARTIST") and name.lower() not in seen_i:
                seen_i.add(name.lower())
                illustrators.append(name)
    return authors or illustrators


def _extract_jncnina_date(obj: Optional[Dict[str, Any]]) -> str:
    if not isinstance(obj, dict):
        return ""
    raw_pub = obj.get("publishing") or obj.get("physicalPublishing") or obj.get("created") or ""
    return str(raw_pub)[:10] if raw_pub else ""


def _parse_jncnina_url_full(url: str) -> Optional[Tuple[str, str, Optional[str]]]:
    """Returns `(kind, slug, explicit_locale)` where `kind` is `'series'` or `'volume'`."""
    raw = str(url or "").strip()
    if not raw:
        return None
    m_short = _JNCNINA_SHORTHAND_RE.match(raw)
    if m_short:
        raw_kind = (m_short.group(1) or "series").lower()
        slug = m_short.group(2).strip()
        kind = "volume" if raw_kind in ("volume", "vol", "read") else "series"
        return (kind, slug, None)

    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if (parsed.hostname or "").lower() not in _ALLOWED_JNCNINA_HOSTS:
        return None
    m = _JNCNINA_PATH_RE.match(parsed.path or "")
    if not m:
        return None
    locale = (m.group("locale") or "").lower() or None
    raw_kind = m.group("kind").lower()
    slug = m.group("slug").strip()
    kind = "volume" if raw_kind == "read" else "series"
    return (kind, slug, locale)


class JncNinaProvider(BaseMetadataProvider):
    """Metadata provider for JNC Nina (`jnc-nina.eu`, DE/FR) using `api.jnc-nina.eu/app/v2`."""

    name = "jncnina"
    label = "JNC Nina"
    url_prefixes = ("jncnina:", "jnc-nina:")
    domain_hint = "jnc-nina.eu"
    supported_target_types = ("series", "book")
    default_enabled = False
    manual_search_order = 25
    supports_series_volume_mapping = True

    def __init__(
        self,
        http_client: Optional[httpx.AsyncClient] = None,
        min_request_interval: float = 0.3,
    ):
        self._client = http_client
        self._owns_client = http_client is None
        self._min_interval = min_request_interval
        self._last_req_ts = 0.0
        self._rate_lock: Optional[asyncio.Lock] = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=JNCNINA_API_BASE,
                timeout=httpx.Timeout(15.0, connect=8.0),
                follow_redirects=True,
                headers={"User-Agent": "grimmory-proxy/1.15 metadata-mapper", "Accept": "application/json"},
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        query_params = dict(params or {})
        query_params["format"] = "json"
        client = self._ensure_client()
        async with self._get_rate_lock():
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
            resp = await client.get(path, params=query_params)
            self._last_req_ts = time.monotonic()
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    @staticmethod
    def parse_url_info(url: str) -> Optional[Tuple[str, str]]:
        parsed = _parse_jncnina_url_full(url)
        if not parsed:
            return None
        return (parsed[0], parsed[1])

    def supports_url(self, url: str) -> bool:
        return self.parse_url_info(url) is not None

    @staticmethod
    def _match_volume(volumes: List[Dict[str, Any]], volume_number: Optional[float]) -> Optional[Dict[str, Any]]:
        if volume_number is None or not volumes:
            return None
        for vol in volumes:
            try:
                vnum = vol.get("number")
                if vnum is not None and abs(float(vnum) - float(volume_number)) < 0.01:
                    return vol
            except (ValueError, TypeError):
                continue
        return None

    @staticmethod
    def _volume_number_value(vol: Dict[str, Any]) -> Optional[float]:
        raw_num = vol.get("number")
        if raw_num is not None:
            try:
                return float(raw_num)
            except (ValueError, TypeError):
                pass
        return extract_volume_number(str(vol.get("title") or vol.get("shortTitle") or ""))

    def _build_series_candidate(
        self,
        series_obj: Dict[str, Any],
        volumes: List[Dict[str, Any]],
        target_type: str,
        volume_number: Optional[float],
        confidence: float,
        explicit_locale: Optional[str] = None,
    ) -> MetadataCandidate:
        slug = str(series_obj.get("slug") or series_obj.get("id") or "").strip()
        series_title = str(series_obj.get("title") or series_obj.get("shortTitle") or slug).strip()
        matched_vol = self._match_volume(volumes, volume_number) if target_type == "book" else None
        ref_vol = matched_vol or (volumes[0] if volumes else None)
        locale = _infer_locale(explicit_locale, series_obj=series_obj, volumes=volumes)

        authors = _extract_jncnina_creators(volumes, matched_vol)
        raw_desc = (
            (matched_vol.get("description") or matched_vol.get("shortDescription"))
            if matched_vol
            else None
        ) or series_obj.get("description") or series_obj.get("shortDescription") or ""
        desc = strip_html_text(str(raw_desc))

        tags = [str(t).strip() for t in (series_obj.get("tags") or []) if str(t or "").strip()]
        s_type = str(series_obj.get("type") or "").upper()
        genres = [_JNCNINA_GENRE_MAP[s_type]] if s_type in _JNCNINA_GENRE_MAP else []

        age_raw = series_obj.get("ageRating")
        age_rating: Optional[int] = None
        if age_raw is not None and not isinstance(age_raw, bool):
            try:
                parsed_age = int(age_raw)
                if parsed_age > 0:
                    age_rating = parsed_age
            except (ValueError, TypeError):
                pass

        label = str((ref_vol or {}).get("label") or (ref_vol or {}).get("originalPublisher") or "").strip()
        publisher = label or "JNC Nina"
        pub_date = _extract_jncnina_date(matched_vol or ref_vol or series_obj)

        if matched_vol:
            vol_slug = str(matched_vol.get("slug") or "").strip()
            vol_short = str(matched_vol.get("shortTitle") or "").strip()
            vol_title = str(matched_vol.get("title") or series_title).strip()
            display_title = (
                f"{vol_title} ({vol_short})"
                if vol_short and vol_short.lower() not in vol_title.lower()
                else vol_title
            )
            url = f"{JNCNINA_BASE_URL}/{locale}/read/{vol_slug}" if vol_slug else f"{JNCNINA_BASE_URL}/{locale}/series/{slug}"
            ext_id = str(matched_vol.get("id") or vol_slug or series_obj.get("id") or slug)
            vnum_out = self._volume_number_value(matched_vol)
        else:
            display_title = series_title
            url = f"{JNCNINA_BASE_URL}/{locale}/series/{slug}"
            ext_id = str(series_obj.get("id") or slug)
            vnum_out = volume_number

        return MetadataCandidate(
            provider=self.name,
            external_id=ext_id,
            url=url,
            title=display_title,
            series_name=series_title,
            volume_number=vnum_out,
            authors=authors,
            publisher=publisher,
            language=locale,
            description=desc,
            tags=tags,
            genres=genres,
            published_date=pub_date,
            isbn=clean_isbn((matched_vol or {}).get("isbn")),
            age_rating=age_rating,
            confidence=confidence,
            match_type="book" if matched_vol else "series",
            extra={
                "slug": slug,
                "locale": locale,
                "series_type": s_type.lower() if s_type else "",
                "volume_count": len(volumes),
                "original_title": series_obj.get("originalTitle") or "",
            },
        )

    def _build_volume_candidate(
        self,
        vol_obj: Dict[str, Any],
        explicit_locale: Optional[str] = None,
    ) -> MetadataCandidate:
        vol_slug = str(vol_obj.get("slug") or vol_obj.get("id") or "").strip()
        vol_title = str(vol_obj.get("title") or vol_slug).strip()
        locale = _infer_locale(explicit_locale, volumes=[vol_obj])
        authors = _extract_jncnina_creators([vol_obj], vol_obj)
        desc = strip_html_text(str(vol_obj.get("description") or vol_obj.get("shortDescription") or ""))
        publisher = str(vol_obj.get("label") or vol_obj.get("originalPublisher") or "").strip() or "JNC Nina"
        vnum = self._volume_number_value(vol_obj)
        pub_date = _extract_jncnina_date(vol_obj)
        return MetadataCandidate(
            provider=self.name,
            external_id=str(vol_obj.get("id") or vol_slug),
            url=f"{JNCNINA_BASE_URL}/{locale}/read/{vol_slug}",
            title=vol_title,
            series_name=clean_search_title(vol_title) or vol_title,
            volume_number=vnum,
            authors=authors,
            publisher=publisher,
            language=locale,
            description=desc,
            published_date=pub_date,
            isbn=clean_isbn(vol_obj.get("isbn")),
            confidence=1.0,
            match_type="book",
            extra={
                "item_kind": "volume",
                "slug": vol_slug,
                "locale": locale,
                "original_title": vol_obj.get("originalTitle") or "",
            },
        )

    def _volume_entry_dict(self, vol_obj: Dict[str, Any], locale: str) -> Optional[Dict[str, Any]]:
        vol_slug = str(vol_obj.get("slug") or "").strip()
        if not vol_slug:
            return None
        label = str(vol_obj.get("title") or vol_obj.get("shortTitle") or vol_slug).strip()
        return {
            "kind": "volume",
            "external_id": str(vol_obj.get("id") or vol_slug),
            "url": f"{JNCNINA_BASE_URL}/{locale}/read/{vol_slug}",
            "label": label,
            "number": self._volume_number_value(vol_obj),
            "published_date": _extract_jncnina_date(vol_obj),
            "isbn": clean_isbn(vol_obj.get("isbn")),
        }

    async def search(
        self,
        query: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        cleaned = clean_search_title(query)
        if not cleaned:
            return []
        try:
            data = await self._get_json("/app/v2/series", {"query": cleaned, "limit": max(limit, 8)})
        except Exception as exc:
            logger.warning(f"JNC Nina search error for '{cleaned}': {exc}")
            return []

        raw_series = data.get("series") or []
        scored: List[Tuple[float, Dict[str, Any]]] = []
        for s in raw_series:
            titles = [
                str(t).strip()
                for t in (s.get("title"), s.get("shortTitle"), s.get("originalTitle"))
                if t
            ]
            sim = compute_title_similarity(cleaned, titles)
            if sim >= 0.35:
                scored.append((sim, s))

        scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("title") or "")))
        results: List[MetadataCandidate] = []
        for sim, s_obj in scored[: max(1, limit)]:
            slug = str(s_obj.get("slug") or s_obj.get("id") or "").strip()
            volumes: List[Dict[str, Any]] = []
            if slug:
                try:
                    v_data = await self._get_json(f"/app/v2/series/{slug}/volumes")
                    volumes = v_data.get("volumes") or []
                except Exception as v_err:
                    logger.debug(f"Could not fetch JNC Nina volumes for {slug}: {v_err}")
            results.append(self._build_series_candidate(s_obj, volumes, target_type, volume_number, sim))
        return results

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        parsed = _parse_jncnina_url_full(url)
        if not parsed:
            return None
        kind, slug, explicit_locale = parsed
        if kind == "volume":
            vol_obj = await self._get_json(f"/app/v2/volumes/{slug}")
            if not vol_obj or not (vol_obj.get("id") or vol_obj.get("slug")):
                return None
            return self._build_volume_candidate(vol_obj, explicit_locale=explicit_locale)

        s_obj = await self._get_json(f"/app/v2/series/{slug}")
        if not s_obj or not (s_obj.get("id") or s_obj.get("slug")):
            return None
        volumes: List[Dict[str, Any]] = []
        try:
            v_data = await self._get_json(f"/app/v2/series/{slug}/volumes")
            volumes = v_data.get("volumes") or []
        except Exception as exc:
            logger.debug(f"Could not fetch JNC Nina volumes for {slug}: {exc}")
        return self._build_series_candidate(
            s_obj,
            volumes,
            target_type,
            volume_number,
            1.0,
            explicit_locale=explicit_locale,
        )

    async def fetch_series_entries(self, series_url: str) -> Dict[str, Any]:
        parsed = _parse_jncnina_url_full(series_url)
        if not parsed or parsed[0] != "series":
            raise ValueError(f"Unsupported JNC Nina series URL: {series_url}")
        _, slug, explicit_locale = parsed

        s_obj = await self._get_json(f"/app/v2/series/{slug}")
        if not s_obj or not (s_obj.get("id") or s_obj.get("slug")):
            raise ValueError(f"JNC Nina series '{slug}' not found")
        v_data = await self._get_json(f"/app/v2/series/{slug}/volumes")
        volumes = list(v_data.get("volumes") or [])
        locale = _infer_locale(explicit_locale, series_obj=s_obj, volumes=volumes)
        series_cand = self._build_series_candidate(
            s_obj,
            volumes,
            target_type="series",
            volume_number=None,
            confidence=1.0,
            explicit_locale=locale,
        )

        entries: List[Dict[str, Any]] = []
        for vol in volumes:
            if not isinstance(vol, dict):
                continue
            entry = self._volume_entry_dict(vol, locale)
            if entry:
                entries.append(entry)
        entries.sort(key=lambda e: (e["number"] is None, e["number"] if e["number"] is not None else 0.0, e["label"].lower()))

        return {
            "series_candidate": series_cand,
            "entries": entries,
        }
