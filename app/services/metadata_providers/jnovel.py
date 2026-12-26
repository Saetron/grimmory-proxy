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
    clean_isbn,
    clean_search_title,
    compute_title_similarity,
    strip_html_text,
)

logger = logging.getLogger("grimmory_proxy.providers.jnovel")

JNOVEL_API_BASE = "https://labs.j-novel.club"
_ALLOWED_JNOVEL_HOSTS = frozenset({"j-novel.club", "www.j-novel.club"})
_JNOVEL_PATH_RE = re.compile(r"^/(?:series|s)/([^/?#]+)", re.IGNORECASE)

_JNOVEL_GENRE_MAP = {
    "NOVEL": "Light Novel",
    "MANGA": "Manga",
    "AUDIOBOOK": "Audiobook",
}


class JNovelClubProvider(BaseMetadataProvider):
    """Metadata provider using J-Novel Club's public `labs.j-novel.club` JSON API."""

    name = "jnovel"
    label = "J-Novel Club"
    url_prefixes = ()
    domain_hint = "j-novel.club"
    supported_target_types = ("series", "book")
    default_enabled = True
    manual_search_order = 50
    supports_series_volume_mapping = False

    def __init__(
        self,
        http_client: Optional[httpx.AsyncClient] = None,
        min_request_interval: float = 0.35,
    ):
        self._client = http_client
        self._owns_client = http_client is None
        self._min_interval = min_request_interval
        self._last_req_ts = 0.0
        self._rate_lock: Optional[asyncio.Lock] = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=JNOVEL_API_BASE,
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

    def supports_url(self, url: str) -> bool:
        return self.extract_slug_from_url(url) is not None

    @staticmethod
    def extract_slug_from_url(url: str) -> Optional[str]:
        raw = str(url or "").strip()
        if not raw:
            return None
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        if (parsed.hostname or "").lower() not in _ALLOWED_JNOVEL_HOSTS:
            return None
        m = _JNOVEL_PATH_RE.match(parsed.path or "")
        return m.group(1).strip() if m else None

    @staticmethod
    def _extract_creators(volumes: List[Dict[str, Any]], matched_vol: Optional[Dict[str, Any]]) -> List[str]:
        sources = ([matched_vol] if matched_vol else []) + volumes[:2]
        authors: List[str] = []
        illustrators: List[str] = []
        seen_a = set()
        seen_i = set()
        for vol in sources:
            if not isinstance(vol, dict):
                continue
            for cr in vol.get("creators") or []:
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

    def _build_candidate(
        self,
        series_obj: Dict[str, Any],
        volumes: List[Dict[str, Any]],
        target_type: str,
        volume_number: Optional[float],
        confidence: float,
    ) -> MetadataCandidate:
        slug = str(series_obj.get("slug") or series_obj.get("id") or "")
        series_title = str(series_obj.get("title") or series_obj.get("shortTitle") or slug).strip()
        matched_vol = self._match_volume(volumes, volume_number) if target_type == "book" else None
        ref_vol = matched_vol or (volumes[0] if volumes else None)

        authors = self._extract_creators(volumes, matched_vol)
        raw_desc = (
            (matched_vol.get("description") or matched_vol.get("shortDescription"))
            if matched_vol
            else None
        ) or series_obj.get("description") or series_obj.get("shortDescription") or ""
        desc = strip_html_text(str(raw_desc))

        tags = [str(t).strip() for t in (series_obj.get("tags") or []) if str(t or "").strip()]
        s_type = str(series_obj.get("type") or "").upper()
        genres = [_JNOVEL_GENRE_MAP[s_type]] if s_type in _JNOVEL_GENRE_MAP else []

        age_raw = series_obj.get("ageRating")
        age_rating: Optional[int] = None
        if age_raw is not None and not isinstance(age_raw, bool):
            try:
                parsed_age = int(age_raw)
                if parsed_age > 0:
                    age_rating = parsed_age
            except (ValueError, TypeError):
                pass

        label = str((ref_vol or {}).get("label") or "").strip()
        publisher = label or "J-Novel Club"

        pub_date = ""
        raw_pub = (matched_vol or series_obj).get("publishing") or series_obj.get("created") or ""
        if raw_pub:
            pub_date = str(raw_pub)[:10]

        if matched_vol:
            vol_short = str(matched_vol.get("shortTitle") or "").strip()
            vol_title = str(matched_vol.get("title") or series_title).strip()
            display_title = f"{vol_title} ({vol_short})" if vol_short and vol_short.lower() not in vol_title.lower() else vol_title
        else:
            display_title = series_title

        return MetadataCandidate(
            provider=self.name,
            external_id=str(series_obj.get("id") or slug),
            url=f"https://j-novel.club/series/{slug}",
            title=display_title,
            series_name=series_title,
            volume_number=float(matched_vol["number"]) if matched_vol and matched_vol.get("number") is not None else volume_number,
            authors=authors,
            publisher=publisher,
            language="en",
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
                "volume_count": len(volumes),
                "original_title": series_obj.get("originalTitle") or "",
            },
        )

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
            logger.warning(f"J-Novel Club search error for '{cleaned}': {exc}")
            return []

        raw_series = data.get("series") or []
        scored: List[tuple[float, Dict[str, Any]]] = []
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
            slug = str(s_obj.get("slug") or s_obj.get("id") or "")
            volumes: List[Dict[str, Any]] = []
            if slug:
                try:
                    v_data = await self._get_json(f"/app/v2/series/{slug}/volumes")
                    volumes = v_data.get("volumes") or []
                except Exception as v_err:
                    logger.debug(f"Could not fetch J-Novel Club volumes for {slug}: {v_err}")
            results.append(self._build_candidate(s_obj, volumes, target_type, volume_number, sim))
        return results

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        slug = self.extract_slug_from_url(url)
        if not slug:
            return None
        s_obj = await self._get_json(f"/app/v2/series/{slug}")
        if not s_obj or not s_obj.get("id"):
            return None
        volumes: List[Dict[str, Any]] = []
        try:
            v_data = await self._get_json(f"/app/v2/series/{slug}/volumes")
            volumes = v_data.get("volumes") or []
        except Exception as exc:
            logger.debug(f"Could not fetch J-Novel Club volumes for {slug}: {exc}")
        return self._build_candidate(s_obj, volumes, target_type, volume_number, 1.0)
