import asyncio
import hashlib
import html as html_lib
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_search_title,
    compute_title_similarity,
    extract_volume_number,
    strip_html_text,
)

if TYPE_CHECKING:
    from app.services.metadata_providers.mangabaka import MangaBakaProvider

logger = logging.getLogger("grimmory_proxy.providers.bookwalker")

BOOKWALKER_BASE_URL = "https://bookwalker.com"
BOOKWALKER_DB_DUMP_URL = "https://static.bookwalker.com/data/bkwk-db.sqlite.zst"
_ALLOWED_BOOKWALKER_HOSTS = frozenset({"bookwalker.com", "www.bookwalker.com"})
_BW_TYPE_GENRE_MAP = {1: "Manga", 2: "Light Novel", 3: "Manga"}
_SLUG_RE = re.compile(r"[^a-z0-9]+")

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


def _normalize_valid_isbn(raw: Any) -> str:
    cleaned = _normalize_isbn(raw)
    if len(cleaned) == 13 and cleaned.startswith(("978", "979")) and cleaned.isdigit():
        return cleaned
    if len(cleaned) == 10 and cleaned[:9].isdigit() and (cleaned[9].isdigit() or cleaned[9] == "X"):
        return cleaned
    return ""


def _slugify(text: str) -> str:
    return _SLUG_RE.sub("-", str(text or "").lower()).strip("-")


def _build_bw_url(kind: str, code: str, title: str = "") -> str:
    clean_code = str(code or "").strip().removeprefix("CNT_")
    slug = _slugify(title)
    if slug:
        return f"{BOOKWALKER_BASE_URL}/{kind}/{clean_code}/{slug}"
    return f"{BOOKWALKER_BASE_URL}/{kind}/{clean_code}"


def _parse_json_str_list(raw: Any) -> List[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [str(x).strip() for x in data if str(x or "").strip()]


def _decompress_zst_file(src_path: Path, dst_path: Path) -> None:
    try:
        import zstandard

        dctx = zstandard.ZstdDecompressor()
        with src_path.open("rb") as fi, dst_path.open("wb") as fo:
            dctx.copy_stream(fi, fo)
        return
    except ImportError:
        pass

    try:
        from compression import zstd

        with zstd.open(src_path, "rb") as fi, dst_path.open("wb") as fo:
            while buf := fi.read(1024 * 1024):
                fo.write(buf)
        return
    except ImportError as exc:
        raise RuntimeError(
            "No zstd decompressor available. Install the 'zstandard' package to extract BookWalker DB dumps."
        ) from exc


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


class BookWalkerDumpManager:
    """Manages downloading, ETag-checking, zstd-extracting, indexing, and tracking the local BookWalker SQLite dump."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        dump_url: str = BOOKWALKER_DB_DUMP_URL,
    ):
        if db_path:
            self.db_path = db_path
        else:
            from app import config as _app_config

            self.db_path = _app_config.settings.bookwalker_db_path
        self.dump_url = dump_url
        self._task: Optional[asyncio.Task] = None
        self.status: Dict[str, Any] = {
            "is_downloading": False,
            "stage": "idle",
            "progress_pct": 0.0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "dump_date": None,
            "series_count": 0,
            "products_count": 0,
            "error_message": None,
        }

    def resolve_db_path(self) -> Path:
        if self.db_path:
            return Path(self.db_path)
        from app import config as _app_config

        return Path(_app_config.settings.bookwalker_db_path)

    def is_available(self) -> bool:
        p = self.resolve_db_path()
        return p.exists() and p.is_file()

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
            "products_count": int(self.status.get("products_count") or meta.get("products_count") or 0),
            "etag": meta.get("etag"),
            "last_modified": meta.get("last_modified"),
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

        tmp_zst = Path(f"{db_file}.download.zst")
        tmp_sqlite = Path(f"{db_file}.extract.tmp")

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=15.0), follow_redirects=True) as client:
                remote_etag = ""
                remote_last_mod = ""
                total_bytes = 0

                if not force and db_file.exists() and sidecar.exists():
                    try:
                        prev_meta = json.loads(sidecar.read_text(encoding="utf-8"))
                        head_resp = await client.head(self.dump_url)
                        if head_resp.status_code < 400:
                            remote_etag = (head_resp.headers.get("etag") or "").strip()
                            remote_last_mod = (head_resp.headers.get("last-modified") or "").strip()
                            prev_etag = (prev_meta.get("etag") or "").strip()
                            prev_lm = (prev_meta.get("last_modified") or "").strip()
                            etag_match = bool(remote_etag and prev_etag and remote_etag == prev_etag)
                            lm_match = bool(not remote_etag and remote_last_mod and prev_lm and remote_last_mod == prev_lm)
                            if etag_match or lm_match:
                                self.status.update({
                                    "is_downloading": False,
                                    "stage": "ready",
                                    "progress_pct": 100.0,
                                    "dump_date": prev_meta.get("dump_date"),
                                    "series_count": int(prev_meta.get("series_count") or 0),
                                    "products_count": int(prev_meta.get("products_count") or 0),
                                })
                                return self.get_status()
                    except Exception as head_err:
                        logger.debug(f"BookWalker HEAD check skipped: {head_err}")

                self.status["stage"] = "downloading"
                hasher = hashlib.sha256()
                downloaded = 0
                async with client.stream("GET", self.dump_url) as stream:
                    stream.raise_for_status()
                    remote_etag = (stream.headers.get("etag") or remote_etag).strip()
                    remote_last_mod = (stream.headers.get("last-modified") or remote_last_mod).strip()
                    hdr_len = int(stream.headers.get("content-length") or 0)
                    if hdr_len > 0:
                        total_bytes = hdr_len
                        self.status["total_bytes"] = total_bytes

                    with tmp_zst.open("wb") as out_f:
                        async for chunk in stream.aiter_bytes(chunk_size=1024 * 256):
                            out_f.write(chunk)
                            hasher.update(chunk)
                            downloaded += len(chunk)
                            self.status["downloaded_bytes"] = downloaded
                            if total_bytes > 0:
                                self.status["progress_pct"] = round(min(90.0, (downloaded / total_bytes) * 90.0), 1)

            actual_sha = hasher.hexdigest().lower()
            self.status.update({"stage": "extracting", "progress_pct": 92.0})
            dump_date, series_count, products_count = await asyncio.to_thread(
                self._extract_and_index_sqlite, tmp_zst, tmp_sqlite, remote_last_mod
            )
            os.replace(tmp_sqlite, db_file)

            meta_out = {
                "dump_date": dump_date,
                "etag": remote_etag or None,
                "last_modified": remote_last_mod or None,
                "sha256": actual_sha,
                "series_count": series_count,
                "products_count": products_count,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            sidecar.write_text(json.dumps(meta_out, indent=2), encoding="utf-8")

            self.status.update({
                "is_downloading": False,
                "stage": "ready",
                "progress_pct": 100.0,
                "dump_date": dump_date,
                "series_count": series_count,
                "products_count": products_count,
            })
            logger.info(
                f"Installed BookWalker SQLite dump ({dump_date}, {series_count} series, "
                f"{products_count} products) at {db_file}"
            )
            return self.get_status()
        except asyncio.CancelledError:
            self.status.update({"is_downloading": False, "stage": "idle", "error_message": "Cancelled"})
            raise
        except Exception as exc:
            logger.error(f"BookWalker dump download failed: {exc}", exc_info=True)
            self.status.update({"is_downloading": False, "stage": "error", "error_message": str(exc)})
            raise
        finally:
            for artifact in (tmp_zst, tmp_sqlite):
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
    def _extract_and_index_sqlite(
        zst_path: Path,
        out_sqlite_path: Path,
        last_modified_header: str = "",
    ) -> Tuple[str, int, int]:
        _decompress_zst_file(zst_path, out_sqlite_path)

        conn = sqlite3.connect(str(out_sqlite_path))
        try:
            conn.execute("PRAGMA cache_size = -2000")
            conn.execute("PRAGMA mmap_size = 0")
            index_statements = (
                "CREATE INDEX IF NOT EXISTS idx_bw_series_title_nocase ON series(title COLLATE NOCASE)",
                "CREATE INDEX IF NOT EXISTS idx_bw_series_display_title_nocase ON series(display_title COLLATE NOCASE)",
                "CREATE INDEX IF NOT EXISTS idx_bw_products_display_title_nocase ON products(display_title COLLATE NOCASE)",
                "CREATE INDEX IF NOT EXISTS idx_bw_products_title_nocase ON products(title COLLATE NOCASE)",
                "CREATE INDEX IF NOT EXISTS idx_bw_products_series_order ON products(series_id, level, display_order)",
                "CREATE INDEX IF NOT EXISTS idx_bw_product_tags_product ON product_tags(product_id)",
                "CREATE INDEX IF NOT EXISTS idx_bw_series_tags_series ON series_tags(series_id)",
                "CREATE INDEX IF NOT EXISTS idx_bw_product_contributors_product ON product_contributors(product_id)",
            )
            for stmt in index_statements:
                try:
                    conn.execute(stmt)
                except sqlite3.Error as idx_err:
                    logger.debug(f"BookWalker index creation note: {idx_err}")
            conn.commit()

            dump_date = ""
            try:
                row = conn.execute("SELECT value FROM export_metadata WHERE key = 'generated_at'").fetchone()
                if row and row[0]:
                    dump_date = str(row[0]).strip()[:10]
            except sqlite3.Error:
                pass
            if not dump_date and last_modified_header:
                dump_date = last_modified_header[:16]
            if not dump_date:
                dump_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

            s_row = conn.execute("SELECT COUNT(*) FROM series").fetchone()
            p_row = conn.execute("SELECT COUNT(*) FROM products").fetchone()
            series_count = int(s_row[0]) if s_row and s_row[0] else 0
            products_count = int(p_row[0]) if p_row and p_row[0] else 0
            return dump_date, series_count, products_count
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


class BookWalkerProvider(BaseMetadataProvider):
    """Metadata provider for BookWalker Global (`bookwalker.com`) backed by the local SQLite dump with HTTP fallback."""

    name = "bookwalker"
    label = "BOOK☆WALKER"
    url_prefixes = ()
    domain_hint = "bookwalker.com"
    supported_target_types = ("series", "book")
    default_enabled = True
    manual_search_order = 10
    supports_series_volume_mapping = True

    def __init__(
        self,
        http_client: Optional[httpx.AsyncClient] = None,
        mangabaka_provider: Optional["MangaBakaProvider"] = None,
        dump_manager: Optional[BookWalkerDumpManager] = None,
        min_request_interval: float = 0.5,
    ):
        self._client = http_client
        self._owns_client = http_client is None
        self._mangabaka = mangabaka_provider
        self.dump_manager = dump_manager
        self._min_interval = min_request_interval
        self._last_req_ts = 0.0
        self._rate_lock: Optional[asyncio.Lock] = None

    def is_local_db_available(self) -> bool:
        return bool(self.dump_manager is not None and self.dump_manager.is_available())

    def _connect_ro(self) -> sqlite3.Connection:
        assert self.dump_manager is not None
        p = self.dump_manager.resolve_db_path()
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA cache_size = -2000")
        conn.execute("PRAGMA mmap_size = 0")
        return conn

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
        async with self._get_rate_lock():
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

        merged_genres = _dedupe_ci(genres + facet_genres)
        inferred_type = "Light Novel" if "Light Novel" in merged_genres else ("Manga" if "Manga" in merged_genres else "")
        extra: Dict[str, Any] = {"item_kind": kind}
        if inferred_type:
            extra["series_type"] = inferred_type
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
            genres=merged_genres,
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

        merged_ser_genres = _dedupe_ci(ld_genres + facet_genres)
        inferred_ser_type = "Light Novel" if "Light Novel" in merged_ser_genres else ("Manga" if "Manga" in merged_ser_genres else "")
        ser_extra: Dict[str, Any] = {"volume_urls": volume_urls, "entries": entries}
        if inferred_ser_type:
            ser_extra["series_type"] = inferred_ser_type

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
            genres=merged_ser_genres,
            confidence=1.0,
            match_type="series",
            extra=ser_extra,
        )

    @staticmethod
    def _load_tags_for_series(conn: sqlite3.Connection, series_id: str) -> Tuple[List[str], List[str], Optional[str]]:
        rows = conn.execute(
            """
            SELECT t.name, t.namespace
            FROM series_tags st
            JOIN tags t ON t.id = st.tag_id
            WHERE st.series_id = ?
            ORDER BY t.namespace ASC, t.priority DESC, t.name ASC
            """,
            (series_id,),
        ).fetchall()
        genres: List[str] = []
        tags: List[str] = []
        content_rating: Optional[str] = None
        for r in rows:
            ns = int(r["namespace"] or 0)
            name = str(r["name"] or "").strip()
            if not name:
                continue
            if ns == 1:
                genres.append(name)
            elif ns == 2:
                tags.append(name)
            elif ns == 3 and name.lower() == "adult":
                content_rating = "ADULT"
        return _dedupe_ci(genres), _dedupe_ci(tags), content_rating

    @staticmethod
    def _load_tags_for_product(conn: sqlite3.Connection, product_id: str) -> Tuple[List[str], List[str], Optional[str]]:
        rows = conn.execute(
            """
            SELECT t.name, t.namespace
            FROM product_tags pt
            JOIN tags t ON t.id = pt.tag_id
            WHERE pt.product_id = ?
            ORDER BY t.namespace ASC, t.priority DESC, t.name ASC
            """,
            (product_id,),
        ).fetchall()
        genres: List[str] = []
        tags: List[str] = []
        content_rating: Optional[str] = None
        for r in rows:
            ns = int(r["namespace"] or 0)
            name = str(r["name"] or "").strip()
            if not name:
                continue
            if ns == 1:
                genres.append(name)
            elif ns == 2:
                tags.append(name)
            elif ns == 3 and name.lower() == "adult":
                content_rating = "ADULT"
        return _dedupe_ci(genres), _dedupe_ci(tags), content_rating

    @staticmethod
    def _load_contributors_for_product(conn: sqlite3.Connection, product_id: str) -> List[str]:
        rows = conn.execute(
            """
            SELECT pc.role, COALESCE(NULLIF(TRIM(pc.name_override), ''), c.name) AS contrib_name
            FROM product_contributors pc
            JOIN contributors c ON c.id = pc.contributor_id
            WHERE pc.product_id = ?
            ORDER BY
                CASE WHEN pc.role = 1 THEN 0 WHEN pc.role = 2 THEN 1 ELSE 2 END,
                contrib_name COLLATE NOCASE ASC
            """,
            (product_id,),
        ).fetchall()
        primary = [str(r["contrib_name"]).strip() for r in rows if int(r["role"] or 0) not in (0, 7) and r["contrib_name"]]
        if primary:
            return _dedupe_ci(primary)
        return _dedupe_ci([str(r["contrib_name"]).strip() for r in rows if r["contrib_name"]])

    @staticmethod
    def _load_publisher_for_label(conn: sqlite3.Connection, label_id: Optional[str]) -> str:
        if not label_id:
            return ""
        row = conn.execute(
            """
            SELECT p.display_name AS pub_name, l.name AS label_name
            FROM labels l
            LEFT JOIN publishers p ON p.id = l.publisher_id
            WHERE l.id = ?
            """,
            (label_id,),
        ).fetchone()
        if not row:
            return ""
        return str(row["pub_name"] or row["label_name"] or "").strip()

    @staticmethod
    def _load_isbn_for_product(conn: sqlite3.Connection, product_id: str) -> str:
        rows = conn.execute(
            """
            SELECT external_id, type
            FROM product_external_ids
            WHERE product_id = ? AND source = 'product' AND type IN (3, 7)
            ORDER BY CASE WHEN type = 3 THEN 0 ELSE 1 END
            """,
            (product_id,),
        ).fetchall()
        for r in rows:
            isbn = _normalize_valid_isbn(r["external_id"])
            if isbn:
                return isbn
        return ""

    @staticmethod
    def _product_entry_dict(
        product_row: sqlite3.Row,
        conn: Optional[sqlite3.Connection] = None,
    ) -> Dict[str, Any]:
        kind = "chapter" if int(product_row["level"] or 2) == 3 else "volume"
        code = str(product_row["content_id"] or "").removeprefix("CNT_")
        label = str(product_row["display_title"] or product_row["title"] or code).strip()
        # Keep `number` strictly parsed from the title/label so unnumbered side stories
        # or extras do not inherit a positional `display_order` that collides with real volumes.
        num = _extract_entry_number(label)
        display_order: Optional[int] = None
        if product_row["display_order"] is not None:
            try:
                display_order = int(product_row["display_order"])
            except (TypeError, ValueError):
                display_order = None
        entry: Dict[str, Any] = {
            "external_id": code,
            "kind": kind,
            "url": _build_bw_url(kind, code, label),
            "label": label,
            "number": num,
            "display_order": display_order,
            "published_date": str(product_row["on_sale_at"] or "")[:10],
        }
        if conn is not None:
            entry["isbn"] = BookWalkerProvider._load_isbn_for_product(conn, str(product_row["id"]))
        return entry

    def _build_product_candidate_sync(
        self,
        conn: sqlite3.Connection,
        product_row: sqlite3.Row,
        series_row: Optional[sqlite3.Row] = None,
        confidence: float = 1.0,
    ) -> MetadataCandidate:
        sid = str(product_row["series_id"] or "")
        if series_row is None and sid:
            series_row = conn.execute("SELECT * FROM series WHERE id = ?", (sid,)).fetchone()

        kind = "chapter" if int(product_row["level"] or 2) == 3 else "volume"
        code = str(product_row["content_id"] or "").removeprefix("CNT_")
        title = str(product_row["display_title"] or product_row["title"] or "").strip()
        series_name = str(series_row["display_title"] or series_row["title"] or "").strip() if series_row else None
        url = _build_bw_url(kind, code, title)

        p_genres, p_tags, p_cr = self._load_tags_for_product(conn, str(product_row["id"]))
        s_genres: List[str] = []
        s_tags: List[str] = []
        s_cr: Optional[str] = None
        if series_row is not None:
            s_genres, s_tags, s_cr = self._load_tags_for_series(conn, str(series_row["id"]))

        fmt_genres: List[str] = []
        fmt = _BW_TYPE_GENRE_MAP.get(int(product_row["content_type"] or 0))
        if not fmt and series_row is not None:
            fmt = _BW_TYPE_GENRE_MAP.get(int(series_row["type"] or 0))
        if fmt:
            fmt_genres.append(fmt)

        desc = _combine_descriptions(
            str(product_row["description_short"] or ""),
            str(product_row["description"] or ""),
        )
        if not desc and series_row is not None:
            desc = _combine_descriptions(
                str(series_row["description_short"] or ""),
                str(series_row["description"] or ""),
            )

        authors = self._load_contributors_for_product(conn, str(product_row["id"]))
        publisher = self._load_publisher_for_label(conn, product_row["label_id"])
        isbn = self._load_isbn_for_product(conn, str(product_row["id"]))
        pub_date = str(product_row["on_sale_at"] or "")[:10]

        vol_num = _extract_entry_number(title)
        if vol_num is None and product_row["display_order"] is not None:
            try:
                disp = float(product_row["display_order"])
                if disp > 0:
                    vol_num = disp
            except (TypeError, ValueError):
                pass

        extra: Dict[str, Any] = {
            "item_kind": kind,
            "source": "local_db",
            "series_type": fmt or "",
        }
        if series_row is not None:
            extra["series_url"] = _build_bw_url("series", str(series_row["id"]), series_name or "")

        return MetadataCandidate(
            provider=self.name,
            external_id=code,
            url=url,
            title=title,
            series_name=series_name,
            volume_number=vol_num,
            authors=authors,
            publisher=publisher,
            language="en",
            description=desc,
            tags=_dedupe_ci(p_tags + s_tags),
            genres=_dedupe_ci(fmt_genres + p_genres + s_genres),
            published_date=pub_date,
            isbn=isbn,
            content_rating=p_cr or s_cr,
            confidence=confidence,
            match_type="book",
            extra=extra,
        )

    def _build_series_candidate_sync(
        self,
        conn: sqlite3.Connection,
        series_row: sqlite3.Row,
        confidence: float = 1.0,
        include_entries: bool = False,
    ) -> MetadataCandidate:
        sid = str(series_row["id"])
        code = sid.removeprefix("CNT_")
        title = str(series_row["display_title"] or series_row["title"] or "").strip()
        url = _build_bw_url("series", code, title)
        desc = _combine_descriptions(
            str(series_row["description_short"] or ""),
            str(series_row["description"] or ""),
        )

        s_genres, s_tags, s_cr = self._load_tags_for_series(conn, sid)
        fmt_genres: List[str] = []
        fmt = _BW_TYPE_GENRE_MAP.get(int(series_row["type"] or 0))
        if fmt:
            fmt_genres.append(fmt)

        child_rows = conn.execute(
            """
            SELECT *
            FROM products
            WHERE series_id = ? AND product_type != 2 AND COALESCE(add_on, 0) = 0
            ORDER BY level ASC, display_order ASC
            """,
            (sid,),
        ).fetchall()

        volume_count = sum(1 for r in child_rows if int(r["level"] or 2) == 2)
        chapter_count = sum(1 for r in child_rows if int(r["level"] or 2) == 3)

        authors: List[str] = []
        publisher = ""
        p_genres: List[str] = []
        p_tags: List[str] = []
        p_cr: Optional[str] = None
        for idx, cr in enumerate(child_rows[:3]):
            if not authors:
                authors = self._load_contributors_for_product(conn, str(cr["id"]))
            if not publisher:
                publisher = self._load_publisher_for_label(conn, cr["label_id"])
            if idx == 0:
                p_genres, p_tags, p_cr = self._load_tags_for_product(conn, str(cr["id"]))
            if authors and publisher and idx >= 0:
                break

        extra: Dict[str, Any] = {
            "volume_count": volume_count,
            "chapter_count": chapter_count,
            "source": "local_db",
            "series_type": fmt or "",
        }
        if include_entries:
            entries = sorted(
                (self._product_entry_dict(cr, conn=conn) for cr in child_rows),
                key=lambda e: (
                    0 if e["kind"] == "volume" else 1,
                    e["number"] if e["number"] is not None else (e.get("display_order") if e.get("display_order") is not None else 999999.0),
                    e["label"].lower(),
                ),
            )
            extra["entries"] = entries
            extra["volume_urls"] = [e["url"] for e in entries]

        return MetadataCandidate(
            provider=self.name,
            external_id=code,
            url=url,
            title=title,
            series_name=title,
            authors=authors,
            publisher=publisher,
            language="en",
            description=desc,
            tags=_dedupe_ci(s_tags + p_tags),
            genres=_dedupe_ci(fmt_genres + s_genres + p_genres),
            content_rating=s_cr or p_cr,
            confidence=confidence,
            match_type="series",
            extra=extra,
        )

    def get_local_series_entries_batch(self, codes: Iterable[str]) -> Dict[str, List[Dict[str, Any]]]:
        """Batch-load volume/chapter entries for BookWalker series codes from the local SQLite dump."""
        if not self.dump_manager.is_available():
            return {}
        clean_codes: List[str] = []
        seen = set()
        for raw in codes:
            c = str(raw or "").strip().upper().removeprefix("CNT_")
            if c and c not in seen:
                seen.add(c)
                clean_codes.append(c)
        if not clean_codes:
            return {}

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        conn = self._connect_ro()
        try:
            full_ids = [f"CNT_{c}" for c in clean_codes]
            for i in range(0, len(full_ids), 500):
                chunk = full_ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT series_id, content_id, level, display_title, title, display_order, on_sale_at
                    FROM products
                    WHERE series_id IN ({placeholders}) AND product_type != 2 AND COALESCE(add_on, 0) = 0
                    ORDER BY series_id ASC, level ASC, display_order ASC
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    code_key = str(row["series_id"] or "").removeprefix("CNT_").upper()
                    grouped.setdefault(code_key, []).append(self._product_entry_dict(row, conn=None))
        finally:
            conn.close()

        for entry_list in grouped.values():
            entry_list.sort(
                key=lambda e: (
                    0 if e["kind"] == "volume" else 1,
                    e["number"] if e["number"] is not None else (e.get("display_order") if e.get("display_order") is not None else 999999.0),
                    e["label"].lower(),
                )
            )
        return grouped

    def resolve_series_url_from_book_url_local(self, book_url: str) -> Optional[str]:
        """Resolves a BOOK☆WALKER volume/chapter URL to its parent series URL using local bkwk-db.sqlite."""
        if not self.is_local_db_available():
            return None
        info = self.parse_url_info(book_url)
        if not info:
            return None
        kind, code = info
        if kind == "series":
            return f"https://bookwalker.com/series/{code.upper()}/"
        if kind not in ("volume", "chapter"):
            return None
        clean_code = code.strip().upper().removeprefix("CNT_")
        full_id = f"CNT_{clean_code}"
        conn = self._connect_ro()
        try:
            row = conn.execute(
                "SELECT series_id FROM products WHERE content_id IN (?, ?) LIMIT 1",
                (full_id, clean_code),
            ).fetchone()
            if row and row["series_id"]:
                series_code = str(row["series_id"]).strip().upper().removeprefix("CNT_")
                if series_code:
                    return f"https://bookwalker.com/series/{series_code}/"
            return None
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def _fetch_series_entries_local_sync(self, code: str) -> Optional[Dict[str, Any]]:
        conn = self._connect_ro()
        try:
            clean_code = code.strip().upper()
            full_id = clean_code if clean_code.startswith("CNT_") else f"CNT_{clean_code}"
            series_row = conn.execute("SELECT * FROM series WHERE id = ?", (full_id,)).fetchone()
            if not series_row:
                return None
            ser_cand = self._build_series_candidate_sync(conn, series_row, confidence=1.0, include_entries=True)
            return {
                "series_candidate": ser_cand,
                "entries": list((ser_cand.extra or {}).get("entries") or []),
            }
        finally:
            conn.close()

    def _fetch_by_code_local_sync(
        self,
        kind: str,
        code: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        conn = self._connect_ro()
        try:
            clean_code = code.strip().upper()
            full_id = clean_code if clean_code.startswith("CNT_") else f"CNT_{clean_code}"
            if kind in ("volume", "chapter"):
                prod_row = conn.execute("SELECT * FROM products WHERE content_id = ?", (full_id,)).fetchone()
                if not prod_row:
                    return None
                return self._build_product_candidate_sync(conn, prod_row, confidence=1.0)

            series_row = conn.execute("SELECT * FROM series WHERE id = ?", (full_id,)).fetchone()
            if not series_row:
                return None

            if target_type == "book" and volume_number is not None:
                child_rows = conn.execute(
                    """
                    SELECT *
                    FROM products
                    WHERE series_id = ? AND product_type != 2 AND COALESCE(add_on, 0) = 0
                    ORDER BY level ASC, display_order ASC
                    """,
                    (full_id,),
                ).fetchall()
                for cr in child_rows:
                    entry = self._product_entry_dict(cr)
                    if entry["number"] is not None and abs(float(entry["number"]) - float(volume_number)) < 0.01:
                        return self._build_product_candidate_sync(conn, cr, series_row=series_row, confidence=1.0)

            return self._build_series_candidate_sync(conn, series_row, confidence=1.0, include_entries=True)
        finally:
            conn.close()

    def _search_local_sync(
        self,
        query: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
        limit: int = 10,
    ) -> List[MetadataCandidate]:
        raw_q = str(query or "").strip()
        cleaned = clean_search_title(raw_q)
        if not cleaned:
            return []
        max_results = max(1, limit)

        conn = self._connect_ro()
        try:
            if target_type == "series":
                series_rows_by_id: Dict[str, sqlite3.Row] = {}

                def _collect_series(sql: str, params: Tuple[Any, ...]) -> None:
                    for r in conn.execute(sql, params).fetchall():
                        sid = str(r["id"])
                        if sid not in series_rows_by_id:
                            series_rows_by_id[sid] = r

                _collect_series(
                    "SELECT * FROM series WHERE type != 4 AND (title = ? COLLATE NOCASE OR display_title = ? COLLATE NOCASE) LIMIT 30",
                    (cleaned, cleaned),
                )
                if len(series_rows_by_id) < 30:
                    _collect_series(
                        "SELECT * FROM series WHERE type != 4 AND (title LIKE ? OR display_title LIKE ?) LIMIT 40",
                        (f"{cleaned}%", f"{cleaned}%"),
                    )
                if len(series_rows_by_id) < 30:
                    _collect_series(
                        "SELECT * FROM series WHERE type != 4 AND (title LIKE ? OR display_title LIKE ? OR alt_titles LIKE ?) LIMIT 50",
                        (f"%{cleaned}%", f"%{cleaned}%", f"%{cleaned}%"),
                    )
                if not series_rows_by_id:
                    tokens = sorted(
                        {tok for tok in re.split(r"[^\w]+", cleaned) if len(tok) >= 3},
                        key=len,
                        reverse=True,
                    )[:3]
                    if tokens:
                        where = " AND ".join("(title LIKE ? OR display_title LIKE ? OR alt_titles LIKE ?)" for _ in tokens)
                        params = tuple(f"%{t}%" for t in tokens for _ in range(3))
                        _collect_series(f"SELECT * FROM series WHERE type != 4 AND {where} LIMIT 40", params)

                scored_series: List[Tuple[float, sqlite3.Row]] = []
                for sr in series_rows_by_id.values():
                    titles = [
                        str(sr["title"] or ""),
                        str(sr["display_title"] or ""),
                        *_parse_json_str_list(sr["alt_titles"]),
                    ]
                    sim = compute_title_similarity(cleaned, titles)
                    if sim >= 0.30:
                        scored_series.append((sim, sr))
                scored_series.sort(key=lambda pair: (-pair[0], str(pair[1]["display_title"] or pair[1]["title"] or "").lower()))

                return [
                    self._build_series_candidate_sync(conn, sr, confidence=sim, include_entries=False)
                    for sim, sr in scored_series[:max_results]
                ]

            # target_type == "book": search products directly + via top matching series
            inferred_vol = volume_number if volume_number is not None else extract_volume_number(raw_q)
            prod_rows_by_id: Dict[str, sqlite3.Row] = {}
            series_cache: Dict[str, sqlite3.Row] = {}

            def _collect_prods(sql: str, params: Tuple[Any, ...]) -> None:
                for r in conn.execute(sql, params).fetchall():
                    pid = str(r["id"])
                    if pid not in prod_rows_by_id:
                        prod_rows_by_id[pid] = r

            base_where = "product_type != 2 AND content_type != 4 AND COALESCE(add_on, 0) = 0"
            _collect_prods(
                f"SELECT * FROM products WHERE {base_where} AND (display_title = ? COLLATE NOCASE OR title = ? COLLATE NOCASE) LIMIT 30",
                (raw_q, raw_q),
            )
            if len(prod_rows_by_id) < 35:
                _collect_prods(
                    f"SELECT * FROM products WHERE {base_where} AND (display_title LIKE ? OR title LIKE ?) LIMIT 40",
                    (f"{cleaned}%", f"{cleaned}%"),
                )
            if len(prod_rows_by_id) < 35:
                _collect_prods(
                    f"SELECT * FROM products WHERE {base_where} AND (display_title LIKE ? OR title LIKE ?) LIMIT 50",
                    (f"%{cleaned}%", f"%{cleaned}%"),
                )

            # Also pull child products from top matching series (handles alt titles / clean series names)
            matched_series = conn.execute(
                """
                SELECT * FROM series
                WHERE type != 4 AND (title LIKE ? OR display_title LIKE ? OR alt_titles LIKE ?)
                LIMIT 10
                """,
                (f"%{cleaned}%", f"%{cleaned}%", f"%{cleaned}%"),
            ).fetchall()
            if not matched_series and not prod_rows_by_id:
                tokens = sorted(
                    {tok for tok in re.split(r"[^\w]+", cleaned) if len(tok) >= 3},
                    key=len,
                    reverse=True,
                )[:3]
                if tokens:
                    where = " AND ".join("(title LIKE ? OR display_title LIKE ? OR alt_titles LIKE ?)" for _ in tokens)
                    params = tuple(f"%{t}%" for t in tokens for _ in range(3))
                    matched_series = conn.execute(f"SELECT * FROM series WHERE type != 4 AND {where} LIMIT 8", params).fetchall()
                    p_where = " AND ".join("(display_title LIKE ? OR title LIKE ?)" for _ in tokens)
                    p_params = tuple(f"%{t}%" for t in tokens for _ in range(2))
                    _collect_prods(f"SELECT * FROM products WHERE {base_where} AND {p_where} LIMIT 40", p_params)

            for sr in matched_series:
                sid = str(sr["id"])
                series_cache[sid] = sr
                children = conn.execute(
                    f"SELECT * FROM products WHERE series_id = ? AND {base_where} ORDER BY level ASC, display_order ASC LIMIT 25",
                    (sid,),
                ).fetchall()
                if inferred_vol is not None:
                    exact_hits = []
                    other_hits = []
                    for cr in children:
                        entry = self._product_entry_dict(cr)
                        if entry["number"] is not None and abs(float(entry["number"]) - float(inferred_vol)) < 0.01:
                            exact_hits.append(cr)
                        else:
                            other_hits.append(cr)
                    for cr in (exact_hits + other_hits[:8]):
                        prod_rows_by_id.setdefault(str(cr["id"]), cr)
                else:
                    for cr in children[:8]:
                        prod_rows_by_id.setdefault(str(cr["id"]), cr)

            if not prod_rows_by_id:
                return []

            missing_sids = {
                str(pr["series_id"]) for pr in prod_rows_by_id.values()
                if pr["series_id"] and str(pr["series_id"]) not in series_cache
            }
            if missing_sids:
                placeholders = ",".join("?" for _ in missing_sids)
                for sr in conn.execute(f"SELECT * FROM series WHERE id IN ({placeholders})", tuple(missing_sids)).fetchall():
                    series_cache[str(sr["id"])] = sr

            scored_prods: List[Tuple[float, int, float, str, sqlite3.Row, Optional[sqlite3.Row]]] = []
            for pr in prod_rows_by_id.values():
                sr = series_cache.get(str(pr["series_id"] or ""))
                s_title = str(sr["display_title"] or sr["title"] or "").strip() if sr else ""
                p_disp = str(pr["display_title"] or "").strip()
                p_title = str(pr["title"] or "").strip()
                alt_list = _parse_json_str_list(sr["alt_titles"]) if sr else []

                score_titles = [t for t in (p_disp, f"{s_title} {p_title}".strip(), s_title, *alt_list) if t]
                sim = compute_title_similarity(raw_q, score_titles)
                sim_clean = compute_title_similarity(cleaned, [s_title, p_disp, *alt_list]) if s_title or p_disp else 0.0
                base_score = max(sim, sim_clean)
                if base_score < 0.25:
                    continue

                entry = self._product_entry_dict(pr)
                p_num = entry["number"]
                if inferred_vol is not None and p_num is not None:
                    if abs(float(p_num) - float(inferred_vol)) < 0.01:
                        base_score = min(1.0, base_score + 0.08)
                    else:
                        base_score = max(0.0, base_score - 0.06)

                kind_rank = 0 if entry["kind"] == "volume" else 1
                num_sort = float(p_num) if p_num is not None else 999999.0
                scored_prods.append((round(base_score, 4), kind_rank, num_sort, p_disp.lower(), pr, sr))

            scored_prods.sort(key=lambda item: (-item[0], item[1], item[2], item[3]))
            return [
                self._build_product_candidate_sync(conn, pr, series_row=sr, confidence=score)
                for score, _, _, _, pr, sr in scored_prods[:max_results]
            ]
        finally:
            conn.close()

    async def fetch_series_entries(self, series_url: str) -> Dict[str, Any]:
        """Fetches a BookWalker series listing from local SQLite dump (zero HTTP) or falls back to live page scraping."""
        info = self.parse_url_info(series_url)
        if info and self.is_local_db_available():
            local_res = await asyncio.to_thread(self._fetch_series_entries_local_sync, info[1])
            if local_res is not None:
                return local_res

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
        kind, code = info

        if self.is_local_db_available():
            local_cand = await asyncio.to_thread(
                self._fetch_by_code_local_sync, kind, code, target_type, volume_number
            )
            if local_cand is not None:
                return local_cand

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
        Searches the local BookWalker SQLite dump (zero HTTPS calls) when installed;
        otherwise discovers BookWalker URLs via the local MangaBaka links table.
        """
        if self.is_local_db_available():
            return await asyncio.to_thread(
                self._search_local_sync, query, target_type, volume_number, limit
            )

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
