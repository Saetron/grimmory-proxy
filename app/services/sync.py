import asyncio
import hashlib
import json
import logging
import re
import time
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple
import aiosqlite

from app.clients.grimmory import GrimmoryClient, grimmory_client
from app.config import settings
from app.database import Database
from app.models.internal import SyncStatus
from app.services.cache import cleanup_stale_thumbnails, thumbnail_cache
from app.services.mapper import (
    extract_age_rating,
    extract_authors_data,
    extract_content_rating,
    extract_genres,
    extract_language,
    extract_moods,
    extract_publisher,
    extract_summary,
    extract_tags,
    pick_higher_content_rating,
)
from app.services.memory import release_memory
from app.services.metadata_rules import (
    accumulate_case_counts,
    build_catalog_author_variants_by_lib,
    compile_rules,
    evaluate_book_rules,
    finalize_case_canonical_map,
    has_active_taxonomy_normalization,
    merge_writeback_into_upstream,
    rules_need_catalog_authors,
)
from app.services.page_calculator import PageCalculator

if TYPE_CHECKING:
    from app.services.metadata_mapping import MetadataMappingService
    from app.services.metadata_rules import MetadataRuleService

logger = logging.getLogger("grimmory_proxy.sync")

SLUG_PATTERN = re.compile(r"[^a-z0-9]+")
AUDIOBOOK_EXTENSIONS = (".m4b", ".mp3", ".m4a", ".ogg", ".flac", ".aac", ".opus")


def _is_client_method_overridden(method_name: str) -> bool:
    attr = getattr(grimmory_client, method_name, None)
    cls_attr = getattr(GrimmoryClient, method_name, None)
    if attr is None or cls_attr is None:
        return False
    return getattr(attr, "__func__", None) is not cls_attr


def _extract_cover_updated_ts(book: Dict[str, Any]) -> Optional[float]:
    meta = book.get("metadata") or {}
    raw_ts = (
        meta.get("coverUpdatedOn")
        or book.get("coverUpdatedOn")
        or meta.get("coverUpdatedAt")
        or book.get("coverUpdatedAt")
    )
    if not raw_ts:
        return None
    if isinstance(raw_ts, (int, float)):
        ts = float(raw_ts)
    else:
        s = str(raw_ts).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
    # Ignore implausibly far-future timestamps (clock skew protection)
    if ts > time.time() + 300.0:
        return None
    return ts


def _merge_ci_strings(target: List[str], additions: List[str]) -> None:
    """Append items from additions into target, deduplicating case-insensitively."""
    existing = {item.lower() for item in target}
    for item in additions:
        low = item.lower()
        if low not in existing:
            existing.add(low)
            target.append(item)


def _merge_series_metadata(
    s_raw: Dict[str, Any],
    b_authors: List[Dict[str, Any]],
    b_genres: List[str],
    b_tags: List[str],
    b_moods: List[str],
    b_publisher: Optional[str],
    b_summary: Optional[str],
    released_str: Optional[str],
    has_explicit_series: bool,
    series_total_val: Optional[int],
    b_age_rating: Optional[int] = None,
    b_content_rating: Optional[str] = None,
    seen_sets: Optional[Dict[str, Set[Any]]] = None,
) -> None:
    """Merge book-level metadata into an existing aggregated series raw_json dict."""
    if has_explicit_series:
        s_raw["hasExplicitSeries"] = True
    s_raw["standaloneBookId"] = None
    if series_total_val and (not s_raw.get("seriesTotal") or series_total_val > s_raw["seriesTotal"]):
        s_raw["seriesTotal"] = series_total_val

    if seen_sets is not None:
        existing_auths = seen_sets["authors"]
        for a in b_authors:
            key = (a["name"].lower(), a.get("role", "writer").lower())
            if key not in existing_auths:
                existing_auths.add(key)
                s_raw["authors"].append(a)
        for field_name, additions in (("genres", b_genres), ("tags", b_tags), ("moods", b_moods)):
            target = s_raw.setdefault(field_name, [])
            seen = seen_sets[field_name]
            for item in additions:
                low = item.lower()
                if low not in seen:
                    seen.add(low)
                    target.append(item)
    else:
        existing_auths = {(a["name"].lower(), a.get("role", "writer").lower()) for a in s_raw.get("authors", [])}
        for a in b_authors:
            key = (a["name"].lower(), a.get("role", "writer").lower())
            if key not in existing_auths:
                existing_auths.add(key)
                s_raw["authors"].append(a)
        _merge_ci_strings(s_raw.setdefault("genres", []), b_genres)
        _merge_ci_strings(s_raw.setdefault("tags", []), b_tags)
        _merge_ci_strings(s_raw.setdefault("moods", []), b_moods)

    if not s_raw.get("publisher") and b_publisher:
        s_raw["publisher"] = b_publisher
    if not s_raw.get("summary") and b_summary:
        s_raw["summary"] = b_summary
    if released_str and (not s_raw.get("releaseDate") or released_str < s_raw["releaseDate"]):
        s_raw["releaseDate"] = released_str
    if b_age_rating is not None:
        cur_age = s_raw.get("ageRating")
        if cur_age is None or b_age_rating > cur_age:
            s_raw["ageRating"] = b_age_rating
    if b_content_rating is not None:
        picked = pick_higher_content_rating(s_raw.get("contentRating"), b_content_rating)
        if picked is not None:
            s_raw["contentRating"] = picked


def _extract_library_id(book: Dict[str, Any]) -> int:
    """Extracts the library ID from a raw Grimmory book payload, defaulting to 1."""
    lib_obj = book.get("library")
    meta_obj = book.get("metadata")
    raw_id = (
        book.get("libraryId")
        or (lib_obj.get("id") if isinstance(lib_obj, dict) else None)
        or (meta_obj.get("libraryId") if isinstance(meta_obj, dict) else None)
        or 1
    )
    return int(raw_id)


def _is_audiobook(book: Dict[str, Any]) -> bool:
    """Return True if a Grimmory book record represents an audiobook."""
    if str(book.get("bookType") or "").upper() == "AUDIOBOOK":
        return True
    pfile = book.get("primaryFile") or {}
    if str(pfile.get("bookType") or "").upper() == "AUDIOBOOK":
        return True
    file_path = str(pfile.get("filePath") or pfile.get("fileName") or "").lower()
    return file_path.endswith(AUDIOBOOK_EXTENSIONS)


def generate_series_slug(name: str) -> str:
    normalized = unicodedata.normalize("NFKD", name)
    cleaned = SLUG_PATTERN.sub("-", normalized.lower()).strip("-")
    name_hash = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    if cleaned:
        return f"{cleaned[:50]}-{name_hash}"
    return f"s-{name_hash}"


def get_primary_author_name(b_authors: List[Dict[str, Any]]) -> Optional[str]:
    """Helper to extract primary writer/author name for book series attribution."""
    if not b_authors:
        return None
    writer = next((a["name"] for a in b_authors if a.get("role") == "writer"), None)
    name = writer or b_authors[0].get("name")
    return str(name).strip() if name and str(name).strip() else None


def detect_series_collisions(books_raw: List[Dict[str, Any]]) -> Set[Tuple[int, str]]:
    """
    Identifies (library_id, base_title_lower) pairs that have a series naming collision.
    A collision occurs in a library when:
    - An explicit series and one or more standalone books share the same base title, OR
    - Multiple standalone series by different authors (or author vs no-author) share the same base title.
    """
    candidate_series_per_lib: Dict[Tuple[int, str], Set[Tuple[str, Optional[str]]]] = defaultdict(set)

    for b in books_raw:
        meta = b.get("metadata") or {}
        pfile = b.get("primaryFile") or {}
        lib_id = _extract_library_id(b)
        raw_series_name = meta.get("seriesName")
        has_explicit_series = bool(raw_series_name and str(raw_series_name).strip())

        if has_explicit_series:
            series_title = str(raw_series_name).strip()
            title_key = series_title.lower()
            candidate_series_per_lib[(lib_id, title_key)].add(("explicit", title_key))
        else:
            base_title = meta.get("title") or pfile.get("fileName") or "Unknown Series"
            base_title = str(base_title).strip()
            title_key = base_title.lower()
            b_authors = extract_authors_data(b)
            primary_author = get_primary_author_name(b_authors)
            auth_key = primary_author.lower() if primary_author else None
            candidate_series_per_lib[(lib_id, title_key)].add(("oneshot", auth_key))

    return {
        key for key, series_set in candidate_series_per_lib.items() if len(series_set) > 1
    }


class SyncService:
    def __init__(
        self,
        db: Database,
        page_calculator: PageCalculator,
        metadata_rule_service: Optional["MetadataRuleService"] = None,
        metadata_mapping_service: Optional["MetadataMappingService"] = None,
    ):
        self.db = db
        self.page_calculator = page_calculator
        self.metadata_rule_service = metadata_rule_service
        self.metadata_mapping_service = metadata_mapping_service
        self.status = SyncStatus()
        self._background_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    def _log(self, message: str) -> None:
        timestamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
        log_line = f"[{timestamp}] {message}"
        self.status.logs.append(log_line)
        if len(self.status.logs) > 200:
            self.status.logs = self.status.logs[-200:]

    async def sync_all_metadata(self) -> SyncStatus:
        """
        Executes a complete metadata sync from Grimmory into SQLite cache.
        """
        async with self._lock:
            if self.status.is_running:
                logger.warning("Sync is already running")
                return self.status

            self.status.is_running = True
            self.status.current_phase = "starting"
            self.status.error_message = None

        try:
            self._log("Starting Grimmory metadata synchronization cycle...")
            # Check if this is initial startup / empty database
            initial_stats = await self.db.get_stats()
            was_database_empty = initial_stats["books_count"] == 0

            logger.info("Starting Grimmory metadata synchronization cycle...")
            await self.db.set_state("sync_status", "running")

            # 1. Fetch & Store Libraries
            self.status.current_phase = "fetching_libraries"
            libraries = await grimmory_client.get_libraries()
            await self.db.upsert_libraries(libraries)
            self._log(f"Synchronized {len(libraries)} libraries from Grimmory")
            logger.info(f"Synchronized {len(libraries)} libraries from Grimmory")

            # 2. Fetch & ingest books sequentially per library (streaming JSON to cap peak RAM)
            self.status.current_phase = "fetching_books"
            excluded_count = 0
            total_fetched_books = 0
            include_audio = bool(settings.sync_include_audiobooks)
            lib_ids = [lib.get("id") for lib in libraries if lib.get("id") is not None]
            use_lib_override = _is_client_method_overridden("get_library_books")
            use_all_override = _is_client_method_overridden("get_all_books")

            active_db_ids = await self.db.get_active_book_ids()
            active_db_set = set(active_db_ids)
            current_remote_book_ids: Set[int] = set()
            seen_book_ids: Set[int] = set()

            writeback_queue: List[Tuple[int, Dict[str, Any], Dict[str, bool], Dict[str, Any]]] = []
            new_books_missing_pages: List[int] = []
            newly_added_book_ids: List[int] = []
            cover_updated_books: Dict[int, Tuple[float, str]] = {}
            changed_series_ids: Set[str] = set()
            total_upserted_books = 0
            total_upserted_series = 0

            enabled_rules = (
                await self.db.get_metadata_rules(enabled_only=True)
                if settings.metadata_rules_enabled
                else []
            )
            norm_active = has_active_taxonomy_normalization()
            rules_active = bool(enabled_rules or (settings.metadata_rules_enabled and norm_active))
            compiled_rules = compile_rules(enabled_rules) if rules_active else []
            needs_catalog_authors = rules_need_catalog_authors(compiled_rules) if rules_active else False
            case_modes = settings.metadata_taxonomy_case_modes if rules_active else {}
            merge_case_dups = bool(settings.metadata_merge_case_duplicates) if rules_active else False
            can_stream_per_library = bool(lib_ids) and not (rules_active and (merge_case_dups or needs_catalog_authors))

            async def _ingest_books_batch(
                books_batch: List[Any],
                *,
                catalog_authors_by_lib: Optional[Dict[Optional[int], Set[str]]] = None,
                case_cmap: Optional[Dict[str, Dict[str, str]]] = None,
            ) -> None:
                nonlocal total_upserted_books, total_upserted_series
                if not books_batch:
                    return

                series_dict: Dict[str, Dict[str, Any]] = {}
                series_seen_sets: Dict[str, Dict[str, Set[Any]]] = {}
                pending_series_stubs: List[Dict[str, Any]] = []
                book_records: List[Dict[str, Any]] = []
                changed_upstream_snapshots: Dict[int, str] = {}

                if rules_active:
                    for idx in range(len(books_batch)):
                        raw_b = books_batch[idx]
                        bid = int(raw_b["id"])
                        lib_id = _extract_library_id(raw_b)
                        rule_res = evaluate_book_rules(
                            raw_b,
                            lib_id,
                            enabled_rules,
                            catalog_authors_by_lib=catalog_authors_by_lib,
                            compiled_rules=compiled_rules,
                            case_modes=case_modes,
                            case_canonical_map=case_cmap,
                            merge_case_duplicates=merge_case_dups,
                        )
                        if rule_res["changed"]:
                            changed_upstream_snapshots[bid] = json.dumps(raw_b)
                        if settings.metadata_rules_writeback_enabled and (
                            rule_res["writeback_metadata"] or rule_res["writeback_clear_flags"]
                        ):
                            updated_up = merge_writeback_into_upstream(
                                raw_b,
                                rule_res["writeback_metadata"],
                                rule_res["writeback_clear_flags"],
                            )
                            writeback_queue.append(
                                (bid, rule_res["writeback_metadata"], rule_res["writeback_clear_flags"], updated_up)
                            )
                        books_batch[idx] = rule_res["transformed_raw"]

                colliding_series_keys = detect_series_collisions(books_batch)

                for idx in range(len(books_batch)):
                    b = books_batch[idx]
                    books_batch[idx] = None
                    meta = b.get("metadata") or {}
                    pfile = b.get("primaryFile") or {}
                    lib_id = _extract_library_id(b)

                    b_authors = extract_authors_data(b)
                    b_publisher = extract_publisher(b)
                    b_genres = extract_genres(b)
                    b_tags = extract_tags(b)
                    b_moods = extract_moods(b)
                    b_age_rating = extract_age_rating(b)
                    b_content_rating = extract_content_rating(b)
                    b_summary = extract_summary(b)
                    b_lang = extract_language(b) or "en"

                    raw_series_name = meta.get("seriesName")
                    has_explicit_series = bool(raw_series_name and str(raw_series_name).strip())

                    if has_explicit_series:
                        series_name = str(raw_series_name).strip()
                    else:
                        base_title = meta.get("title") or pfile.get("fileName") or "Unknown Series"
                        base_title = str(base_title).strip()
                        title_key = base_title.lower()
                        has_collision = (lib_id, title_key) in colliding_series_keys
                        author_name = get_primary_author_name(b_authors)

                        if has_collision and author_name:
                            if not base_title.endswith(f" - {author_name}"):
                                series_name = f"{base_title} - {author_name}"
                            else:
                                series_name = base_title
                        else:
                            series_name = base_title

                    series_slug = generate_series_slug(series_name)
                    series_id = f"{lib_id}-{series_slug}"

                    raw_released = (
                        meta.get("released")
                        or b.get("released")
                        or meta.get("releaseDate")
                        or b.get("releaseDate")
                        or meta.get("publishedDate")
                    )
                    released_str = str(raw_released).strip() if raw_released else None

                    raw_series_total = meta.get("seriesTotal")
                    try:
                        series_total_val = int(raw_series_total) if raw_series_total is not None else None
                        if series_total_val is not None and series_total_val <= 0:
                            series_total_val = None
                    except (ValueError, TypeError):
                        series_total_val = None

                    if series_id not in series_dict:
                        s_raw_init: Dict[str, Any] = {
                            "name": series_name,
                            "libraryId": lib_id,
                            "slug": series_slug,
                            "publisher": b_publisher,
                            "genres": list(b_genres),
                            "tags": list(b_tags),
                            "moods": list(b_moods),
                            "authors": list(b_authors),
                            "summary": b_summary,
                            "releaseDate": released_str,
                            "language": b_lang,
                            "hasExplicitSeries": has_explicit_series,
                            "standaloneBookId": b["id"] if not has_explicit_series else None,
                            "seriesTotal": series_total_val,
                        }
                        if b_age_rating is not None:
                            s_raw_init["ageRating"] = b_age_rating
                        if b_content_rating is not None:
                            s_raw_init["contentRating"] = b_content_rating
                        s_entry = {
                            "id": series_id,
                            "library_id": lib_id,
                            "name": series_name,
                            "slug": series_slug,
                            "sort_title": series_name,
                            "books_count": 0,
                            "age_rating": b_age_rating,
                            "created": b.get("addedOn"),
                            "last_modified": b.get("addedOn"),
                            "raw_json": s_raw_init,
                        }
                        series_dict[series_id] = s_entry
                        series_seen_sets[series_id] = {
                            "authors": {(a["name"].lower(), a.get("role", "writer").lower()) for a in b_authors},
                            "genres": {g.lower() for g in b_genres},
                            "tags": {t.lower() for t in b_tags},
                            "moods": {m.lower() for m in b_moods},
                        }
                        pending_series_stubs.append({
                            "id": series_id,
                            "library_id": lib_id,
                            "name": series_name,
                            "slug": series_slug,
                            "sort_title": series_name,
                            "books_count": 0,
                            "age_rating": b_age_rating,
                            "created": b.get("addedOn"),
                            "last_modified": b.get("addedOn"),
                            "raw_json": "{}",
                        })
                    else:
                        _merge_series_metadata(
                            series_dict[series_id]["raw_json"],
                            b_authors,
                            b_genres,
                            b_tags,
                            b_moods,
                            b_publisher,
                            b_summary,
                            released_str,
                            has_explicit_series,
                            series_total_val,
                            b_age_rating=b_age_rating,
                            b_content_rating=b_content_rating,
                            seen_sets=series_seen_sets[series_id],
                        )
                        series_dict[series_id]["age_rating"] = series_dict[series_id]["raw_json"].get("ageRating")

                    series_dict[series_id]["books_count"] += 1

                    bid_int = int(b["id"])
                    cover_ts = _extract_cover_updated_ts(b)
                    if cover_ts is not None:
                        cover_updated_books[bid_int] = (cover_ts, series_id)
                    p_count = meta.get("pageCount") or 0
                    is_del = 1 if b.get("deleted") else 0
                    if bid_int not in active_db_set and not is_del:
                        newly_added_book_ids.append(bid_int)
                        changed_series_ids.add(series_id)
                        if p_count <= 0:
                            new_books_missing_pages.append(bid_int)

                    book_records.append({
                        "id": b["id"],
                        "series_id": series_id,
                        "library_id": lib_id,
                        "name": meta.get("title") or pfile.get("fileName") or f"Book {b['id']}",
                        "number": meta.get("seriesNumber") or 1.0,
                        "book_type": pfile.get("bookType", "EPUB"),
                        "file_path": pfile.get("filePath"),
                        "file_size_kb": pfile.get("fileSizeKb", 0),
                        "page_count": p_count,
                        "deleted": is_del,
                        "released": released_str,
                        "created": b.get("addedOn"),
                        "last_modified": b.get("addedOn"),
                        "age_rating": b_age_rating,
                        "upstream_raw_json": changed_upstream_snapshots.pop(bid_int, None),
                        "raw_json": b,
                    })

                    if len(book_records) >= 500:
                        if pending_series_stubs:
                            await self.db.upsert_series_batch(pending_series_stubs)
                            pending_series_stubs.clear()
                        await self.db.upsert_books_batch(book_records)
                        total_upserted_books += len(book_records)
                        book_records.clear()

                books_batch.clear()
                changed_upstream_snapshots.clear()
                series_seen_sets.clear()
                pending_series_stubs.clear()

                for s in series_dict.values():
                    s_raw = s["raw_json"]
                    b_count = s.get("books_count", 0)
                    s_total = s_raw.get("seriesTotal")
                    is_standalone = (not s_raw.get("hasExplicitSeries", True)) and b_count == 1
                    is_complete_series = bool(s_total and s_total > 0 and b_count == s_total)
                    s_raw["status"] = "ENDED" if (is_standalone or is_complete_series) else "ONGOING"

                batch_series_count = len(series_dict)
                await self.db.upsert_series_batch(list(series_dict.values()))
                series_dict.clear()
                total_upserted_series += batch_series_count

                if book_records:
                    await self.db.upsert_books_batch(book_records)
                    total_upserted_books += len(book_records)
                    book_records.clear()

            async def _iter_lib(lid: Any):
                if use_lib_override:
                    for item in await grimmory_client.get_library_books(lid):
                        yield item
                else:
                    async for item in grimmory_client.iter_library_books(lid):
                        yield item

            async def _iter_all():
                if use_all_override:
                    for item in await grimmory_client.get_all_books():
                        yield item
                else:
                    async for item in grimmory_client.iter_all_books():
                        yield item

            if can_stream_per_library:
                for lid in lib_ids:
                    lib_map: Dict[int, Dict[str, Any]] = {}
                    try:
                        async for b in _iter_lib(lid):
                            if not include_audio and _is_audiobook(b):
                                excluded_count += 1
                                continue
                            b["libraryId"] = lid
                            bid = int(b["id"])
                            if bid in seen_book_ids:
                                continue
                            lib_map[bid] = b
                    except Exception as exc:
                        logger.debug(f"get_library_books({lid}): {exc}")
                        continue
                    if lib_map:
                        for bid, b in lib_map.items():
                            seen_book_ids.add(bid)
                            if not b.get("deleted"):
                                current_remote_book_ids.add(bid)
                        total_fetched_books += len(lib_map)
                        self.status.current_phase = "processing_series_and_books"
                        await _ingest_books_batch(list(lib_map.values()))
                        lib_map.clear()
                        release_memory(clear_caches=False)
                        self.status.current_phase = "fetching_books"

                if total_fetched_books == 0:
                    all_books_map: Dict[int, Dict[str, Any]] = {}
                    async for b in _iter_all():
                        if not include_audio and _is_audiobook(b):
                            excluded_count += 1
                            continue
                        bid = int(b["id"])
                        all_books_map[bid] = b
                    if all_books_map:
                        for bid, b in all_books_map.items():
                            if not b.get("deleted"):
                                current_remote_book_ids.add(bid)
                        total_fetched_books = len(all_books_map)
                        self.status.current_phase = "processing_series_and_books"
                        books_raw = list(all_books_map.values())
                        all_books_map.clear()
                        await _ingest_books_batch(books_raw)
                        books_raw.clear()
            else:
                all_books_map = {}
                for lid in lib_ids:
                    try:
                        async for b in _iter_lib(lid):
                            if not include_audio and _is_audiobook(b):
                                excluded_count += 1
                                continue
                            b["libraryId"] = lid
                            all_books_map[int(b["id"])] = b
                    except Exception as exc:
                        logger.debug(f"get_library_books({lid}): {exc}")
                        continue

                if not all_books_map:
                    async for b in _iter_all():
                        if not include_audio and _is_audiobook(b):
                            excluded_count += 1
                            continue
                        all_books_map[int(b["id"])] = b

                books_raw: List[Any] = list(all_books_map.values())
                all_books_map.clear()
                total_fetched_books = len(books_raw)
                for b in books_raw:
                    if not b.get("deleted"):
                        current_remote_book_ids.add(int(b["id"]))

                self.status.current_phase = "processing_series_and_books"
                catalog_authors_by_lib = (
                    build_catalog_author_variants_by_lib(
                        (_extract_library_id(raw_b), raw_b)
                        for raw_b in books_raw
                    )
                    if needs_catalog_authors
                    else None
                )
                case_cmap: Optional[Dict[str, Dict[str, str]]] = None
                if merge_case_dups:
                    counts: Dict[str, Dict[str, Dict[str, int]]] = {}
                    for raw_b in books_raw:
                        lib_id = _extract_library_id(raw_b)
                        rule_res = evaluate_book_rules(
                            raw_b,
                            lib_id,
                            enabled_rules,
                            catalog_authors_by_lib=catalog_authors_by_lib,
                            compiled_rules=compiled_rules,
                            case_modes=case_modes,
                            merge_case_duplicates=True,
                        )
                        accumulate_case_counts(counts, rule_res["after"], case_modes)
                    built = finalize_case_canonical_map(counts)
                    case_cmap = built if built else None

                await _ingest_books_batch(
                    books_raw,
                    catalog_authors_by_lib=catalog_authors_by_lib,
                    case_cmap=case_cmap,
                )
                books_raw.clear()

            self._log(f"Fetched {total_fetched_books} total books from Grimmory")
            logger.info(f"Fetched {total_fetched_books} total books from Grimmory")
            if excluded_count:
                self._log(f"Excluded {excluded_count} audiobooks from Komga catalog")
                logger.info(f"Excluded {excluded_count} audiobooks from Komga catalog")

            # Detect and handle books removed upstream on Grimmory
            removed_ids = [bid for bid in active_db_ids if bid not in current_remote_book_ids]
            if removed_ids:
                try:
                    removed_series_ids = await self.db.get_series_ids_for_books(removed_ids)
                    changed_series_ids.update(removed_series_ids)
                except Exception as exc:
                    logger.debug(f"Could not fetch series IDs for removed books: {exc}")
                marked = await self.db.mark_books_deleted(removed_ids)
                self._log(f"Detected and marked {marked} removed books as deleted")
                logger.info(f"Detected and marked {marked} removed books as deleted from database")

            self._log(f"Upserted {total_upserted_series} series into database")
            logger.info(f"Upserted {total_upserted_series} series into database")
            self._log(f"Upserted {total_upserted_books} books into database")
            logger.info(f"Upserted {total_upserted_books} books into database")

            # Prune any empty series
            await self.db.cleanup_empty_series()

            # Invalidate updated covers / changed series and clean up stale/orphaned thumbnails
            try:
                def _invalidate_changed_thumbs() -> int:
                    invalidated = 0
                    for bid, (cover_ts, sid) in cover_updated_books.items():
                        if thumbnail_cache.invalidate_if_older_than("book", str(bid), cover_ts):
                            invalidated += 1
                            if sid and thumbnail_cache.invalidate_if_older_than("series", sid, cover_ts):
                                invalidated += 1
                    if not was_database_empty and changed_series_ids:
                        for sid in changed_series_ids:
                            if sid and thumbnail_cache.invalidate_series(sid):
                                invalidated += 1
                    return invalidated

                invalidated_count = await asyncio.to_thread(_invalidate_changed_thumbs)
                prune_res = await cleanup_stale_thumbnails(
                    self.db,
                    skip_orphan_check_if_empty_db=(total_fetched_books == 0 and not removed_ids),
                )
                total_cleaned = invalidated_count + int(prune_res.get("removed", 0))
                if total_cleaned > 0:
                    freed_kb = prune_res.get("freed_bytes", 0) / 1024.0
                    msg = (
                        f"Cleaned {total_cleaned} stale thumbnail(s) "
                        f"(orphaned={prune_res.get('orphaned', 0)}, expired={prune_res.get('expired', 0)}, "
                        f"invalidated={invalidated_count}, freed={freed_kb:.1f} KB)"
                    )
                    self._log(msg)
                    logger.info(msg)
            except Exception as exc:
                logger.warning(f"Thumbnail cleanup during sync failed: {exc}")

            # Rebuild normalized taxonomy summary counts (authors, tags, genres, moods)
            await self.db.rebuild_taxonomy_tables(from_books_raw=False)

            # Queue newly arrived books in already-mapped BOOK☆WALKER series for review
            if not was_database_empty and newly_added_book_ids and self.metadata_mapping_service is not None:
                try:
                    auto_q = await self.metadata_mapping_service.queue_new_books_for_mapped_bookwalker_series(
                        newly_added_book_ids
                    )
                    if auto_q.get("queued", 0) > 0:
                        self._log(
                            f"Queued {auto_q['queued']} new book(s) from mapped BOOK☆WALKER series into Ready for Review"
                        )
                        logger.info(
                            f"Queued {auto_q['queued']} new book(s) from mapped BOOK☆WALKER series into Ready for Review"
                        )
                except Exception as exc:
                    logger.warning(f"New-volume BOOK☆WALKER auto-match queueing failed: {exc}")

            # Queue unlinked books whose Grimmory ComicInfo Web Link matches any Web Link-capable provider
            if self.metadata_mapping_service is not None:
                try:
                    from app.services.metadata_providers.registry import get_provider_labels

                    wl_res = await self.metadata_mapping_service.queue_all_weblink_books(
                        auto_start_worker=True
                    )
                    labels = get_provider_labels()
                    for prov_key, prov_res in (wl_res.get("by_provider") or {}).items():
                        q_cnt = int(prov_res.get("queued") or 0)
                        if q_cnt > 0:
                            label = labels.get(prov_key, prov_key)
                            msg = f"Queued {q_cnt} book(s) with {label} Web Links for auto-linking"
                            self._log(msg)
                            logger.info(msg)
                except Exception as exc:
                    logger.warning(f"ComicInfo Web Link auto-linking scan failed: {exc}")

            # Optional Grimmory metadata writeback when enabled
            if settings.metadata_rules_writeback_enabled and (
                writeback_queue
                or (settings.metadata_rules_enabled and has_active_taxonomy_normalization())
            ):
                from app.services.metadata_rules import (
                    MetadataRuleService,
                    normalize_taxonomy_case_modes,
                )

                wb_svc = self.metadata_rule_service or MetadataRuleService(self.db)
                if writeback_queue:
                    written, wb_errs = await wb_svc.push_writebacks(writeback_queue)
                    self._log(f"Grimmory metadata writeback: {written} updated, {wb_errs} failed")
                    logger.info(f"Grimmory metadata writeback: {written} updated, {wb_errs} failed")
                if settings.metadata_rules_enabled and has_active_taxonomy_normalization():
                    try:
                        cons_ok, cons_errs = await wb_svc._reconcile_grimmory_facet_casing(
                            case_modes=normalize_taxonomy_case_modes(settings.metadata_taxonomy_case_modes),
                            merge_case_dups=bool(settings.metadata_merge_case_duplicates),
                        )
                        if cons_ok or cons_errs:
                            self._log(
                                f"Grimmory facet casing reconciliation: {cons_ok} consolidated, {cons_errs} failed"
                            )
                            logger.info(
                                f"Grimmory facet casing reconciliation: {cons_ok} consolidated, {cons_errs} failed"
                            )
                    except Exception as exc:
                        logger.warning(f"Grimmory facet casing reconciliation during sync failed: {exc}")
            writeback_queue.clear()

            # Record sync timestamp
            now_str = datetime.now(timezone.utc).isoformat()
            await self.db.set_state("last_sync_time", now_str)
            await self.db.set_state("sync_status", "idle")

            self.status.is_running = False
            self.status.last_sync_time = now_str
            self.status.current_phase = "completed"

            self._log("Metadata sync cycle successfully completed!")
            logger.info("Metadata sync cycle successfully completed")

            # Checkpoint WAL to flush pages to disk and release in-memory arrays to OS
            try:
                await self.db.checkpoint("TRUNCATE")
            except Exception:
                pass

            release_memory()

            # If this was initial startup with an empty database, or new books arrived without page counts,
            # trigger automatic background page calculation.
            if was_database_empty and settings.sync_on_startup:
                self._log("First startup with empty database detected: triggering background page calculation...")
                logger.info("First startup with empty database detected: triggering background page calculation for all missing pages...")
                self.page_calculator.start_calculation_job(missing_only=True)
            elif new_books_missing_pages and not self.page_calculator.is_running:
                self._log(
                    f"Detected {len(new_books_missing_pages)} new book(s) without page counts: "
                    "triggering background page calculation..."
                )
                logger.info(
                    f"Detected {len(new_books_missing_pages)} new book(s) without page counts: "
                    "triggering background page calculation..."
                )
                self.page_calculator.start_calculation_job(missing_only=True)

        except Exception as e:
            err_msg = str(e).strip() or type(e).__name__
            self._log(f"ERROR: Sync cycle failed: {err_msg}")
            logger.error(f"Sync cycle failed: {err_msg}", exc_info=True)
            self.status.is_running = False
            self.status.error_message = err_msg
            self.status.current_phase = "failed"
            await self.db.set_state("sync_status", "idle")
            try:
                from app.services.notifications import notification_service
                await notification_service.notify_sync_error(err_msg)
            except Exception:
                pass
        finally:
            release_memory()

        return self.status

    async def start_background_loop(self) -> None:
        """
        Starts the periodic synchronization loop according to SYNC_INTERVAL_MINUTES.
        """
        if settings.sync_on_startup:
            logger.info("Triggering initial sync on startup...")
            await self.sync_all_metadata()

        if settings.sync_interval_minutes <= 0:
            logger.info("Periodic sync is currently disabled (SYNC_INTERVAL_MINUTES=0)")
        else:
            logger.info(f"Starting background sync scheduler with interval of {settings.sync_interval_minutes} minutes")

        while True:
            try:
                interval_minutes = settings.sync_interval_minutes
                if interval_minutes <= 0:
                    await asyncio.sleep(60)
                    continue
                await asyncio.sleep(interval_minutes * 60)
                if settings.sync_interval_minutes <= 0:
                    continue
                logger.info("Periodic sync interval elapsed, triggering sync...")
                await self.sync_all_metadata()
            except asyncio.CancelledError:
                logger.info("Background sync task cancelled")
                break
            except Exception as e:
                logger.error(f"Error in background sync loop: {e}")
                await asyncio.sleep(30)
