import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path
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

logger = logging.getLogger("grimmory_proxy.providers.mangabaka")

MANGABAKA_MANIFEST_URL = "https://api.mangabaka.org/v2/database/manifest.json"
MANGABAKA_DB_BASE_URL = "https://api.mangabaka.org/v2/database/"

_MB_CONTENT_RATING_MAP = {
    "safe": "EVERYONE",
    "suggestive": "TEEN",
    "erotica": "ADULT",
    "pornographic": "EXPLICIT",
}

_MB_TYPE_GENRE_MAP = {
    "manga": "Manga",
    "novel": "Light Novel",
    "manhwa": "Manhwa",
    "manhua": "Manhua",
    "oel": "OEL",
}

_MB_URL_RE = re.compile(
    r"(?:https?://(?:www\.)?mangabaka\.org/(?:manga|novel|manhwa|manhua|oel|other|series)/(\d+)|^mangabaka:(\d+)$)",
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


class MangaBakaDumpManager:
    """Manages downloading, SHA-256 verifying, extracting, and tracking the local MangaBaka v2 SQLite dump."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path:
            self.db_path = db_path
        else:
            from app import config as _app_config

            self.db_path = _app_config.settings.mangabaka_db_path
        self._task: Optional[asyncio.Task] = None
        self.status: Dict[str, Any] = {
            "is_downloading": False,
            "stage": "idle",
            "progress_pct": 0.0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "dump_date": None,
            "series_count": 0,
            "error_message": None,
        }

    def resolve_db_path(self) -> Path:
        if self.db_path:
            return Path(self.db_path)
        from app import config as _app_config

        return Path(_app_config.settings.mangabaka_db_path)

    def _sidecar_path(self) -> Path:
        p = self.resolve_db_path()
        return Path(f"{p}.meta.json")

    def get_status(self) -> Dict[str, Any]:
        db_file = self.resolve_db_path()
        sidecar = self._sidecar_path()
        installed = db_file.exists() and db_file.is_file()
        file_size = db_file.stat().st_size if installed else 0

        meta: Dict[str, Any] = {}
        if sidecar.exists():
            try:
                meta = json.loads(sidecar.read_text(encoding="utf-8"))
            except Exception:
                meta = {}

        is_running = bool(self._task is not None and not self._task.done())
        return {
            **self.status,
            "is_downloading": is_running or bool(self.status.get("is_downloading")),
            "installed": installed,
            "db_path": str(db_file),
            "file_size_bytes": file_size,
            "dump_date": self.status.get("dump_date") or meta.get("dump_date"),
            "series_count": int(self.status.get("series_count") or meta.get("series_count") or 0),
            "sha256": meta.get("sha256"),
            "updated_at": meta.get("updated_at"),
        }

    async def download_and_install(self, force: bool = False) -> Dict[str, Any]:
        db_file = self.resolve_db_path()
        db_file.parent.mkdir(parents=True, exist_ok=True)
        sidecar = self._sidecar_path()

        self.status.update({
            "is_downloading": True,
            "stage": "checking",
            "progress_pct": 0.0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "error_message": None,
        })

        tmp_zip = Path(f"{db_file}.download.zip")
        tmp_sqlite = Path(f"{db_file}.extract.tmp")

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0), follow_redirects=True) as client:
                m_resp = await client.get(MANGABAKA_MANIFEST_URL)
                m_resp.raise_for_status()
                manifest = m_resp.json()

                days = manifest.get("days") or []
                latest_day = None
                zip_entry = None
                for day in days:
                    for f in day.get("files") or []:
                        if f.get("format") == "zip":
                            latest_day = day
                            zip_entry = f
                            break
                    if zip_entry:
                        break
                if not latest_day or not zip_entry:
                    raise RuntimeError("MangaBaka manifest does not contain a zip database dump entry")

                dump_date = str(latest_day.get("date") or "")
                series_count = int(latest_day.get("series_count") or 0)
                expected_sha = str(zip_entry.get("sha256") or "").lower()
                total_bytes = int(zip_entry.get("size") or 0)
                file_name = str(zip_entry["file"])
                dl_url = f"{MANGABAKA_DB_BASE_URL}{file_name}"

                if not force and db_file.exists() and sidecar.exists():
                    try:
                        prev_meta = json.loads(sidecar.read_text(encoding="utf-8"))
                        if prev_meta.get("sha256") == expected_sha and expected_sha:
                            self.status.update({
                                "is_downloading": False,
                                "stage": "ready",
                                "progress_pct": 100.0,
                                "dump_date": dump_date,
                                "series_count": series_count,
                            })
                            return self.get_status()
                    except Exception:
                        pass

                self.status.update({
                    "stage": "downloading",
                    "dump_date": dump_date,
                    "series_count": series_count,
                    "total_bytes": total_bytes,
                })

                hasher = hashlib.sha256()
                downloaded = 0
                async with client.stream("GET", dl_url) as stream:
                    stream.raise_for_status()
                    hdr_len = int(stream.headers.get("content-length") or 0)
                    if hdr_len > 0:
                        total_bytes = hdr_len
                        self.status["total_bytes"] = total_bytes

                    with tmp_zip.open("wb") as out_f:
                        async for chunk in stream.aiter_bytes(chunk_size=1024 * 256):
                            out_f.write(chunk)
                            hasher.update(chunk)
                            downloaded += len(chunk)
                            self.status["downloaded_bytes"] = downloaded
                            if total_bytes > 0:
                                self.status["progress_pct"] = round(min(99.0, (downloaded / total_bytes) * 100.0), 1)

            self.status["stage"] = "verifying"
            actual_sha = hasher.hexdigest().lower()
            if expected_sha and actual_sha != expected_sha:
                raise RuntimeError(
                    f"SHA-256 verification failed for MangaBaka dump (expected {expected_sha[:12]}, got {actual_sha[:12]})"
                )

            self.status["stage"] = "extracting"
            extracted_count = await asyncio.to_thread(
                self._extract_and_index_sqlite, tmp_zip, tmp_sqlite, series_count
            )
            os.replace(tmp_sqlite, db_file)

            meta_out = {
                "dump_date": dump_date,
                "sha256": actual_sha,
                "series_count": extracted_count,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            sidecar.write_text(json.dumps(meta_out, indent=2), encoding="utf-8")

            self.status.update({
                "is_downloading": False,
                "stage": "ready",
                "progress_pct": 100.0,
                "series_count": extracted_count,
                "dump_date": dump_date,
            })
            logger.info(f"Installed MangaBaka v2 SQLite dump ({dump_date}, {extracted_count} series) at {db_file}")
            return self.get_status()
        except asyncio.CancelledError:
            self.status.update({"is_downloading": False, "stage": "idle", "error_message": "Cancelled"})
            raise
        except Exception as exc:
            logger.error(f"MangaBaka dump download failed: {exc}", exc_info=True)
            self.status.update({"is_downloading": False, "stage": "error", "error_message": str(exc)})
            raise
        finally:
            for artifact in (tmp_zip, tmp_sqlite):
                try:
                    if artifact.exists():
                        artifact.unlink()
                except OSError:
                    pass
            try:
                from app.services.memory import release_memory
                release_memory(clear_caches=False)
            except Exception:
                pass

    @staticmethod
    def _extract_and_index_sqlite(zip_path: Path, out_sqlite_path: Path, fallback_count: int) -> int:
        with zipfile.ZipFile(zip_path, "r") as zf:
            sqlite_members = [m for m in zf.namelist() if m.lower().endswith((".sqlite", ".db")) and not m.endswith("/")]
            if not sqlite_members:
                raise RuntimeError("No .sqlite file found inside MangaBaka archive")
            member = sqlite_members[0]
            with zf.open(member, "r") as src, out_sqlite_path.open("wb") as dst:
                while True:
                    buf = src.read(1024 * 1024)
                    if not buf:
                        break
                    dst.write(buf)

        conn = sqlite3.connect(str(out_sqlite_path))
        try:
            conn.execute("PRAGMA cache_size = -2000")
            conn.execute("PRAGMA mmap_size = 0")
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_series_titles_title_nocase ON series_titles(title COLLATE NOCASE)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_series_links_url ON series_links(url)")
                conn.commit()
            except sqlite3.Error as idx_err:
                logger.debug(f"MangaBaka index creation note: {idx_err}")
            cur = conn.execute("SELECT COUNT(*) FROM series")
            row = cur.fetchone()
            return int(row[0]) if row and row[0] else fallback_count
        finally:
            try:
                conn.execute("PRAGMA shrink_memory")
            except sqlite3.Error:
                pass
            conn.close()
            try:
                from app.services.memory import advise_file_dontneed
                advise_file_dontneed(out_sqlite_path)
            except Exception:
                pass

    def start_download(self, force: bool = False) -> Dict[str, Any]:
        if self._task is not None and not self._task.done():
            return {"status": "already_running", **self.get_status()}

        async def _runner():
            try:
                await self.download_and_install(force=force)
            except Exception:
                pass

        self._task = asyncio.create_task(_runner())
        return {"status": "started", **self.get_status()}

    def cancel_download(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()


class MangaBakaProvider(BaseMetadataProvider):
    """Offline-capable MangaBaka v2 local SQLite provider."""

    name = "mangabaka"
    label = "MangaBaka"
    url_prefixes = ("mangabaka:",)
    domain_hint = "mangabaka.org"
    supported_target_types = ("series",)
    default_enabled = True
    manual_search_order = 30
    supports_series_volume_mapping = False

    def __init__(self, dump_manager: Optional[MangaBakaDumpManager] = None):
        self.dump_manager = dump_manager or MangaBakaDumpManager()

    def _db_path(self) -> Path:
        return self.dump_manager.resolve_db_path()

    def is_available(self) -> bool:
        p = self._db_path()
        return p.exists() and p.is_file()

    def supports_url(self, url: str) -> bool:
        return bool(_MB_URL_RE.search(str(url or "").strip()))

    @staticmethod
    def extract_series_id_from_url(url: str) -> Optional[int]:
        m = _MB_URL_RE.search(str(url or "").strip())
        if not m:
            return None
        val = m.group(1) or m.group(2)
        return int(val) if val else None

    def _connect_ro(self) -> sqlite3.Connection:
        p = self._db_path()
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA cache_size = -2000")
        conn.execute("PRAGMA mmap_size = 0")
        return conn

    @staticmethod
    def _parse_json_str_list(raw: Any) -> List[str]:
        if not raw:
            return []
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return []
        if not isinstance(data, list):
            return []
        out: List[str] = []
        for entry in data:
            if isinstance(entry, str) and entry.strip():
                out.append(entry.strip())
            elif isinstance(entry, dict) and entry.get("name"):
                out.append(str(entry["name"]).strip())
        return out

    def _load_series_candidate_sync(
        self,
        conn: sqlite3.Connection,
        series_id: int,
        query_for_score: Optional[str] = None,
    ) -> Optional[MetadataCandidate]:
        row = conn.execute("SELECT * FROM series WHERE id = ?", (series_id,)).fetchone()
        if not row:
            return None

        title_rows = conn.execute(
            "SELECT language, traits, title, is_primary FROM series_titles WHERE series_id = ? ORDER BY position ASC",
            (series_id,),
        ).fetchall()
        all_titles = [str(r["title"]).strip() for r in title_rows if r["title"]]

        chosen_title = ""
        for r in title_rows:
            if str(r["language"] or "").lower().startswith("en") and int(r["is_primary"] or 0) == 1:
                chosen_title = str(r["title"]).strip()
                break
        if not chosen_title:
            for r in title_rows:
                if str(r["language"] or "").lower().startswith("en"):
                    chosen_title = str(r["title"]).strip()
                    break
        if not chosen_title and all_titles:
            chosen_title = all_titles[0]
        if not chosen_title:
            chosen_title = f"MangaBaka Series #{series_id}"

        authors = _dedupe_ci(
            self._parse_json_str_list(row["authors"]) + self._parse_json_str_list(row["artists"])
        )

        # Tags & Genres
        tag_rows = conn.execute(
            """
            SELECT t.name, t.is_genre
            FROM series_tags st
            JOIN tags t ON t.id = st.tag_id
            WHERE st.series_id = ? AND COALESCE(st.is_spoiler, 0) = 0
            ORDER BY st.position ASC
            """,
            (series_id,),
        ).fetchall()
        genres: List[str] = []
        tags: List[str] = []
        type_genre = _MB_TYPE_GENRE_MAP.get(str(row["type"] or "").lower())
        if type_genre:
            genres.append(type_genre)
        for tr in tag_rows:
            tname = str(tr["name"] or "").strip()
            if not tname:
                continue
            if int(tr["is_genre"] or 0) == 1:
                genres.append(tname)
            else:
                tags.append(tname)
        genres = _dedupe_ci(genres)
        tags = _dedupe_ci(tags)

        # Publishers (prefer English publisher for translated editions, fallback first)
        pub_rows = conn.execute(
            """
            SELECT p.name, sp.language
            FROM series_publishers sp
            JOIN publishers p ON p.id = sp.publisher_id
            WHERE sp.series_id = ?
            ORDER BY sp.position ASC
            """,
            (series_id,),
        ).fetchall()
        publisher = ""
        for pr in pub_rows:
            if str(pr["language"] or "").lower().startswith("en") and pr["name"]:
                publisher = str(pr["name"]).strip()
                break
        if not publisher and pub_rows and pub_rows[0]["name"]:
            publisher = str(pub_rows[0]["name"]).strip()

        # External links
        link_rows = conn.execute(
            "SELECT url, name FROM series_links WHERE series_id = ? ORDER BY position ASC",
            (series_id,),
        ).fetchall()
        links = [str(lr["url"]).strip() for lr in link_rows if lr["url"]]

        confidence = compute_title_similarity(query_for_score, all_titles) if query_for_score else 1.0
        content_rating = _MB_CONTENT_RATING_MAP.get(str(row["content_rating"] or "").lower())
        desc = strip_html_text(str(row["description"] or ""))
        orig_lang = str(row["original_language"] or "").strip()
        canonical_url = str(row["canonical_url"] or f"https://mangabaka.org/series/{series_id}")
        pub_date = str(row["published_start_date"] or "")[:10]

        return MetadataCandidate(
            provider=self.name,
            external_id=str(series_id),
            url=canonical_url,
            title=chosen_title,
            series_name=chosen_title,
            authors=authors,
            publisher=publisher,
            language=orig_lang,
            description=desc,
            tags=tags,
            genres=genres,
            published_date=pub_date,
            content_rating=content_rating,
            confidence=confidence,
            match_type="series",
            extra={
                "series_type": str(row["type"] or ""),
                "status": str(row["status"] or ""),
                "links": links,
                "alternate_titles": all_titles[:10],
            },
        )

    def _search_sync(self, query: str, limit: int) -> List[MetadataCandidate]:
        if not self.is_available():
            return []
        cleaned = clean_search_title(query)
        if not cleaned:
            return []

        conn = self._connect_ro()
        try:
            series_ids: List[int] = []
            seen: set[int] = set()

            def _collect(sql: str, params: Tuple[Any, ...]) -> None:
                for r in conn.execute(sql, params).fetchall():
                    sid = int(r[0])
                    if sid not in seen:
                        seen.add(sid)
                        series_ids.append(sid)

            # 1. Exact NOCASE match
            _collect("SELECT series_id FROM series_titles WHERE title = ? COLLATE NOCASE LIMIT 30", (cleaned,))
            # 2. Prefix match
            if len(series_ids) < 25:
                _collect("SELECT series_id FROM series_titles WHERE title LIKE ? LIMIT 40", (f"{cleaned}%",))
            # 3. Substring match
            if len(series_ids) < 25:
                _collect("SELECT series_id FROM series_titles WHERE title LIKE ? LIMIT 50", (f"%{cleaned}%",))
            # 4. Fallback longest-tokens AND match when substring yields little
            if not series_ids:
                tokens = sorted({tok for tok in re.split(r"[^\w]+", cleaned) if len(tok) >= 3}, key=len, reverse=True)[:3]
                if tokens:
                    where = " AND ".join("title LIKE ?" for _ in tokens)
                    params = tuple(f"%{t}%" for t in tokens)
                    _collect(f"SELECT series_id FROM series_titles WHERE {where} LIMIT 40", params)

            candidates: List[MetadataCandidate] = []
            for sid in series_ids:
                cand = self._load_series_candidate_sync(conn, sid, query_for_score=cleaned)
                if cand and cand.confidence >= 0.35:
                    candidates.append(cand)

            candidates.sort(key=lambda c: (-c.confidence, c.title.lower()))
            return candidates[: max(1, limit)]
        finally:
            conn.close()

    async def search(
        self,
        query: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        return await asyncio.to_thread(self._search_sync, query, limit)

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        if not self.is_available():
            return None
        sid = self.extract_series_id_from_url(url)
        if sid is None:
            return None

        def _load() -> Optional[MetadataCandidate]:
            conn = self._connect_ro()
            try:
                resolved_id = sid
                merged_row = conn.execute("SELECT merged_with FROM series_merged WHERE id = ?", (sid,)).fetchone()
                if merged_row and merged_row["merged_with"]:
                    resolved_id = int(merged_row["merged_with"])
                return self._load_series_candidate_sync(conn, resolved_id, query_for_score=None)
            finally:
                conn.close()

        return await asyncio.to_thread(_load)

    async def find_bookwalker_links(self, query: str, limit: int = 3) -> List[Tuple[str, float]]:
        """Finds BookWalker URLs linked in the local MangaBaka DB for series matching `query`."""
        if not self.is_available():
            return []

        def _query() -> List[Tuple[str, float]]:
            candidates = self._search_sync(query, limit=max(5, limit * 2))
            urls: List[Tuple[str, float]] = []
            seen = set()
            for cand in candidates:
                for link in (cand.extra or {}).get("links") or []:
                    parsed = urlparse(str(link or "").strip())
                    host = (parsed.hostname or "").lower()
                    if (
                        parsed.scheme in ("http", "https")
                        and (host == "bookwalker.com" or host.endswith(".bookwalker.com"))
                        and link not in seen
                    ):
                        seen.add(link)
                        urls.append((link, cand.confidence))
                        if len(urls) >= limit:
                            return urls
            return urls

        return await asyncio.to_thread(_query)

    @staticmethod
    def _extract_bookwalker_series_code(bw_url: str) -> Optional[str]:
        raw = str(bw_url or "").strip()
        if not raw:
            return None
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        if host not in ("bookwalker.com", "www.bookwalker.com", "global.bookwalker.jp"):
            return None
        m = re.match(r"^/series/([A-Za-z0-9]+)(?:/|$)", parsed.path or "")
        return m.group(1) if m else None

    @staticmethod
    def _authors_overlap(local_authors: Optional[List[str]], cand_authors: Optional[List[str]]) -> bool:
        if not local_authors or not cand_authors:
            return True

        def _norm_tokens(names: List[str]) -> set[str]:
            toks: set[str] = set()
            for n in names:
                for t in re.split(r"[^\w]+", str(n or "").lower()):
                    if len(t) >= 2:
                        toks.add(t)
            return toks

        l_toks = _norm_tokens(local_authors)
        c_toks = _norm_tokens(cand_authors)
        if not l_toks or not c_toks:
            return True
        return bool(l_toks & c_toks)

    def _find_by_bookwalker_url_sync(
        self,
        bw_url: str,
        fallback_title: Optional[str] = None,
        fallback_authors: Optional[List[str]] = None,
        min_fallback_confidence: float = 0.85,
    ) -> Optional[Tuple[MetadataCandidate, str]]:
        if not self.is_available():
            return None

        code = self._extract_bookwalker_series_code(bw_url)
        conn = self._connect_ro()
        try:
            if code:
                code_variants = list(dict.fromkeys([code, code.upper(), code.lower()]))
                exact_urls: List[str] = []
                like_patterns: List[str] = []
                for c in code_variants:
                    for base in ("https://bookwalker.com/series/", "https://global.bookwalker.jp/series/"):
                        exact_urls.append(f"{base}{c}")
                        exact_urls.append(f"{base}{c}/")
                        like_patterns.append(f"{base}{c}/%")

                ph = ",".join("?" for _ in exact_urls)
                row = conn.execute(
                    f"SELECT series_id FROM series_links WHERE url IN ({ph}) LIMIT 1",
                    tuple(exact_urls),
                ).fetchone()
                if not row:
                    like_where = " OR ".join("url LIKE ?" for _ in like_patterns)
                    row = conn.execute(
                        f"SELECT series_id FROM series_links WHERE {like_where} LIMIT 1",
                        tuple(like_patterns),
                    ).fetchone()
                if row and row["series_id"] is not None:
                    resolved_id = int(row["series_id"])
                    try:
                        merged = conn.execute(
                            "SELECT merged_with FROM series_merged WHERE id = ?",
                            (resolved_id,),
                        ).fetchone()
                        if merged and merged["merged_with"]:
                            resolved_id = int(merged["merged_with"])
                    except sqlite3.Error:
                        pass
                    cand = self._load_series_candidate_sync(conn, resolved_id, query_for_score=None)
                    if cand is not None:
                        cand.confidence = 1.0
                        cand.extra = dict(cand.extra or {})
                        cand.extra["crossmatch_source"] = "url_match"
                        cand.extra["matched_bookwalker_url"] = str(bw_url).strip()
                        return cand, "auto_url"
        finally:
            conn.close()

        if fallback_title and str(fallback_title).strip():
            cands = self._search_sync(str(fallback_title).strip(), limit=5)
            for cand in cands:
                if cand.confidence < min_fallback_confidence:
                    continue
                if cand.confidence < 0.96 and not self._authors_overlap(fallback_authors, cand.authors):
                    continue
                cand.extra = dict(cand.extra or {})
                cand.extra["crossmatch_source"] = "title_fallback"
                cand.extra["matched_bookwalker_url"] = str(bw_url).strip()
                return cand, "auto_title_fallback"
        return None

    def _get_bookwalker_urls_for_series_id_sync(self, series_id: int) -> List[str]:
        if not self.is_available():
            return []
        conn = self._connect_ro()
        try:
            resolved_id = int(series_id)
            candidate_ids = [resolved_id]
            try:
                merged = conn.execute(
                    "SELECT merged_with FROM series_merged WHERE id = ?",
                    (resolved_id,),
                ).fetchone()
                if merged and merged["merged_with"]:
                    mw = int(merged["merged_with"])
                    if mw not in candidate_ids:
                        candidate_ids.insert(0, mw)
            except sqlite3.Error:
                pass
            urls: List[str] = []
            seen: set[str] = set()
            for cid in candidate_ids:
                rows = conn.execute(
                    "SELECT url FROM series_links WHERE series_id = ? ORDER BY position ASC",
                    (cid,),
                ).fetchall()
                for row in rows:
                    raw = str(row["url"] or "").strip()
                    if not raw or raw in seen:
                        continue
                    parsed = urlparse(raw)
                    host = (parsed.hostname or "").lower()
                    if parsed.scheme.lower() in ("http", "https") and host in (
                        "bookwalker.com",
                        "www.bookwalker.com",
                        "global.bookwalker.jp",
                    ):
                        seen.add(raw)
                        urls.append(raw)
            return urls
        finally:
            conn.close()

    async def get_bookwalker_urls_for_series_id(self, series_id: int) -> List[str]:
        """Returns deduplicated BOOK☆WALKER URLs linked to a MangaBaka series ID."""
        return await asyncio.to_thread(self._get_bookwalker_urls_for_series_id_sync, series_id)

    async def find_by_bookwalker_url(
        self,
        bw_url: str,
        fallback_title: Optional[str] = None,
        fallback_authors: Optional[List[str]] = None,
        min_fallback_confidence: float = 0.85,
    ) -> Optional[Tuple[MetadataCandidate, str]]:
        """Finds a MangaBaka series by BOOK☆WALKER series URL, with optional title+author fallback."""
        return await asyncio.to_thread(
            self._find_by_bookwalker_url_sync,
            bw_url,
            fallback_title,
            fallback_authors,
            min_fallback_confidence,
        )
