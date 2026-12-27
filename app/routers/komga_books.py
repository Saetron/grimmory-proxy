import asyncio
from datetime import datetime, timezone
import io
import json
import logging
import mimetypes
import posixpath
import time
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Dict, List, Optional, Tuple, Union
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
import httpx
from PIL import Image

from app.clients.grimmory import grimmory_client
from app.config import settings
from app.database import Database
from app.models.internal import UserSession
from app.models.komga import BookDto, PageDto, PageableDto, build_pageable
from app.services.auth import AuthService
from app.services.cache import memory_cache, thumbnail_cache
from app.services.filter_utils import (
    extract_filter_params,
    require_library_access,
    resolve_effective_library_ids,
)
from app.services.image_compressor import detect_image_mime, image_compressor
from app.services.koreader_utils import (
    build_grimmory_progress_request,
    send_koreader_progress_sync,
)
from app.services.mapper import KomgaMapper, parse_raw_json
from app.services.page_calculator import PageCalculator
from app.services.reading_sessions import reading_session_tracker

logger = logging.getLogger("grimmory_proxy.komga_books")

_page_progress_locks: Dict[tuple, asyncio.Lock] = {}
_pending_upstream_progress: Dict[tuple, Dict[str, Any]] = {}
_upstream_progress_tasks: Dict[tuple, asyncio.Task] = {}
_upstream_progress_flush_events: Dict[tuple, asyncio.Event] = {}
_book_meta_cache: Dict[int, Tuple[float, Optional[int], int]] = {}
_BOOK_META_TTL_SECONDS = 300.0
_BOOK_META_MAX_ENTRIES = 500


def prune_page_progress_locks() -> int:
    removed = 0
    for key, lock in list(_page_progress_locks.items()):
        if not lock.locked():
            _page_progress_locks.pop(key, None)
            removed += 1
    for key, task in list(_upstream_progress_tasks.items()):
        if task.done():
            _upstream_progress_tasks.pop(key, None)
            if key not in _pending_upstream_progress:
                _upstream_progress_flush_events.pop(key, None)
            removed += 1
    for key in list(_upstream_progress_flush_events.keys()):
        if key not in _upstream_progress_tasks and key not in _pending_upstream_progress:
            _upstream_progress_flush_events.pop(key, None)
            removed += 1
    now = time.monotonic()
    for bid, (ts, _, _) in list(_book_meta_cache.items()):
        if now - ts >= _BOOK_META_TTL_SECONDS:
            _book_meta_cache.pop(bid, None)
            removed += 1
    return removed


async def _drain_upstream_page_progress(lock_key: tuple) -> None:
    """
    Drains coalesced page-turn progress updates for a single (user_id, book_id).
    Leading edge flushes immediately; subsequent rapid page turns coalesce into
    a single trailing update after `grimmory_progress_debounce_ms`. Completion
    wakes any active cooldown immediately.
    """
    try:
        while True:
            payload = _pending_upstream_progress.pop(lock_key, None)
            if payload is None:
                break
            b_id = payload["book_id"]
            completed = payload["completed"]
            eff_token = payload["token"]
            try:
                await grimmory_client.update_read_progress(payload["req"], token=eff_token)
                await grimmory_client.update_read_status(
                    [b_id], "READ" if completed else "READING", token=eff_token
                )
            except Exception as e:
                logger.debug(f"Error syncing page progress to Grimmory for book {b_id}: {e}")
            await send_koreader_progress_sync(
                payload["record"],
                b_id,
                payload["page"],
                payload["page_count"],
                payload["percentage"],
                eff_token,
            )

            if completed:
                continue

            debounce_ms = max(0, int(getattr(settings, "grimmory_progress_debounce_ms", 0) or 0))
            if debounce_ms > 0:
                ev = _upstream_progress_flush_events.get(lock_key)
                if ev is None:
                    ev = asyncio.Event()
                    _upstream_progress_flush_events[lock_key] = ev
                ev.clear()
                try:
                    await asyncio.wait_for(ev.wait(), timeout=debounce_ms / 1000.0)
                except asyncio.TimeoutError:
                    pass
    finally:
        cur_task = asyncio.current_task()
        if _upstream_progress_tasks.get(lock_key) is cur_task:
            _upstream_progress_tasks.pop(lock_key, None)
        if lock_key not in _pending_upstream_progress:
            _upstream_progress_flush_events.pop(lock_key, None)
        elif lock_key not in _upstream_progress_tasks:
            _upstream_progress_tasks[lock_key] = asyncio.create_task(_drain_upstream_page_progress(lock_key))


def _make_page_thumbnail(raw_bytes: bytes) -> bytes:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.thumbnail((300, 400))
        out = io.BytesIO()
        img.convert("RGB").save(out, format="JPEG", quality=80)
        return out.getvalue()


_EPUB_CACHE_MAX_BYTES = 25 * 1024 * 1024
_EPUB_CACHE_TTL_SECONDS = 60


async def _get_epub_bytes(book_id: int, token: Optional[str]) -> bytes:
    cache_key = f"epub_raw:{book_id}"
    cached = await memory_cache.get(cache_key)
    if cached is not None:
        return cached
    raw_bytes = await grimmory_client.download_book_bytes(book_id, token=token)
    if raw_bytes and len(raw_bytes) <= _EPUB_CACHE_MAX_BYTES:
        await memory_cache.set(cache_key, raw_bytes, custom_ttl=_EPUB_CACHE_TTL_SECONDS)
    return raw_bytes


def get_books_router(db: Database, page_calculator: PageCalculator) -> APIRouter:
    router = APIRouter(tags=["Komga Books"])

    async def _query_books(
        library_ids: Optional[List[int]] = None,
        series_ids: Optional[List[str]] = None,
        collection_ids: Optional[List[str]] = None,
        read_status: Optional[List[str]] = None,
        search: Optional[str] = None,
        genres: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        publishers: Optional[List[str]] = None,
        authors: Optional[List[Any]] = None,
        page: int = 0,
        size: int = 20,
        sort: Optional[Union[str, List[str]]] = None,
        unpaged: bool = False,
        user: Optional[UserSession] = None,
    ) -> PageableDto[BookDto]:
        is_fav_scoped = False
        target_series_ids = series_ids

        # Check for fav- prefixed series IDs
        if series_ids:
            clean_series_ids = []
            for s_id in series_ids:
                if s_id.startswith("fav-"):
                    parts = s_id.split("-", 2)
                    if len(parts) < 3 or not parts[1].isdigit() or not user or int(parts[1]) != user.user_id:
                        return build_pageable([], page, size, 0, unpaged=unpaged)
                    clean_series_ids.append(parts[2])
                    is_fav_scoped = True
                else:
                    clean_series_ids.append(s_id)
            target_series_ids = clean_series_ids

        # Check for Favorites collection in collection_ids
        if collection_ids:
            for cid in collection_ids:
                if cid.startswith("favorites-"):
                    if not user or cid != f"favorites-{user.user_id}":
                        return build_pageable([], page, size, 0, unpaged=unpaged)
                    is_fav_scoped = True

        filter_book_ids: Optional[List[int]] = None
        if is_fav_scoped:
            if not user:
                return build_pageable([], page, size, 0, unpaged=unpaged)
            fav_book_ids = await grimmory_client.get_user_favorite_book_ids(user.user_id, token=user.token)
            if not fav_book_ids:
                return build_pageable([], page, size, 0, unpaged=unpaged)
            filter_book_ids = fav_book_ids

        # Resolve series IDs to canonical database IDs if possible
        canonical_series_ids = None
        if target_series_ids:
            canonical_series_ids = []
            series_lib_ids = []
            for s_id in target_series_ids:
                series_rec = await db.find_series_by_id_or_slug(s_id)
                if series_rec:
                    if series_rec["id"] not in canonical_series_ids:
                        canonical_series_ids.append(series_rec["id"])
                    if series_rec.get("slug") and series_rec["slug"] not in canonical_series_ids:
                        canonical_series_ids.append(series_rec["slug"])
                    series_lib_ids.append(series_rec["library_id"])
                if s_id not in canonical_series_ids:
                    canonical_series_ids.append(s_id)

            # If user has library restrictions, check that requested series belongs to allowed libraries
            if user and not user.is_admin and user.assigned_library_ids:
                if series_lib_ids and not any(lid in user.assigned_library_ids for lid in series_lib_ids):
                    logger.warning(
                        f"User {user.username} blocked from series {target_series_ids} outside assigned libraries {user.assigned_library_ids}"
                    )
                    return build_pageable([], page, size, 0, unpaged=unpaged)

        effective_libs = None
        if user:
            effective_libs = resolve_effective_library_ids(user, library_ids or [])
            if effective_libs is not None and len(effective_libs) == 0:
                return build_pageable([], page, size, 0, unpaged=unpaged)
        elif library_ids:
            effective_libs = library_ids

        records, total = await db.get_books_list(
            library_ids=effective_libs,
            series_ids=canonical_series_ids,
            book_ids=filter_book_ids,
            read_status=read_status,
            search=search,
            genres=genres,
            tags=tags,
            publishers=publishers,
            authors=authors,
            offset=0 if unpaged else page * size,
            limit=size,
            sort=sort,
            unpaged=unpaged,
            user_id=user.user_id if user else None,
        )

        content = []
        for r in records:
            dto = KomgaMapper.to_book_dto(r)
            if is_fav_scoped and user:
                dto.seriesId = f"fav-{user.user_id}-{dto.seriesId}"
            content.append(dto)
        return build_pageable(content, page, size if not unpaged else total, total, unpaged=unpaged)

    @router.get("/api/v1/books", response_model=PageableDto[BookDto])
    async def get_all_books(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        sort: str = Query("number,asc"),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[BookDto]:
        filters = extract_filter_params(request)
        sort_list = request.query_params.getlist("sort")
        sort_arg = sort_list if sort_list else sort
        return await _query_books(
            library_ids=filters["library_ids"],
            series_ids=filters["series_ids"],
            collection_ids=filters.get("collection_ids"),
            read_status=filters["read_status"],
            search=filters["search"],
            genres=filters.get("genres"),
            tags=filters.get("tags"),
            publishers=filters.get("publishers"),
            authors=filters.get("authors"),
            page=page,
            size=size,
            sort=sort_arg,
            unpaged=filters["unpaged"],
            user=user,
        )

    @router.post("/api/v1/books/list", response_model=PageableDto[BookDto])
    async def list_books_post(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        sort: str = Query("number,asc"),
        body: Optional[Any] = None,
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[BookDto]:
        parsed_body = body
        if not isinstance(parsed_body, (dict, list)):
            try:
                parsed_body = await request.json()
            except Exception:
                parsed_body = None
        filters = extract_filter_params(request, parsed_body)
        logger.info(
            f"POST /api/v1/books/list: query_params={dict(request.query_params)}, "
            f"body={parsed_body}, extracted_filters={filters}"
        )
        sort_list = request.query_params.getlist("sort")
        sort_arg = sort_list if sort_list else sort
        return await _query_books(
            library_ids=filters["library_ids"],
            series_ids=filters["series_ids"],
            collection_ids=filters.get("collection_ids"),
            read_status=filters["read_status"],
            search=filters["search"],
            genres=filters.get("genres"),
            tags=filters.get("tags"),
            publishers=filters.get("publishers"),
            authors=filters.get("authors"),
            page=page,
            size=size,
            sort=sort_arg,
            unpaged=filters["unpaged"],
            user=user,
        )

    @router.get("/api/v1/books/ondeck", response_model=PageableDto[BookDto], operation_id="get_books_ondeck")
    async def get_books_ondeck(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[BookDto]:
        filters = extract_filter_params(request)
        effective_libs = resolve_effective_library_ids(user, filters["library_ids"])
        if effective_libs is not None and len(effective_libs) == 0:
            return build_pageable([], page, size, 0)
        records, total = await db.get_books_ondeck(
            library_ids=effective_libs,
            user_id=user.user_id if user else None,
            offset=page * size,
            limit=size,
        )
        content = [KomgaMapper.to_book_dto(r) for r in records]
        return build_pageable(content, page, size, total)

    @router.post("/api/v1/books/ondeck", response_model=PageableDto[BookDto], operation_id="get_books_ondeck_post")
    async def get_books_ondeck_post(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[BookDto]:
        return await get_books_ondeck(request, page, size, user)

    @router.get("/api/v1/books/latest", response_model=PageableDto[BookDto], operation_id="get_books_latest")
    async def get_books_latest(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[BookDto]:
        filters = extract_filter_params(request)
        effective_libs = resolve_effective_library_ids(user, filters["library_ids"])
        if effective_libs is not None and len(effective_libs) == 0:
            return build_pageable([], page, size, 0)
        records, total = await db.get_books_list(
            library_ids=effective_libs,
            offset=page * size,
            limit=size,
            sort_by="created",
            sort_dir="desc",
            user_id=user.user_id if user else None,
        )
        content = [KomgaMapper.to_book_dto(r) for r in records]
        return build_pageable(content, page, size, total)

    @router.post("/api/v1/books/latest", response_model=PageableDto[BookDto], operation_id="get_books_latest_post")
    async def get_books_latest_post(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[BookDto]:
        return await get_books_latest(request, page, size, user)

    @router.get("/api/v1/books/released", response_model=PageableDto[BookDto], operation_id="get_books_released")
    async def get_books_released(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[BookDto]:
        filters = extract_filter_params(request)
        effective_libs = resolve_effective_library_ids(user, filters["library_ids"])
        if effective_libs is not None and len(effective_libs) == 0:
            return build_pageable([], page, size, 0)
        records, total = await db.get_books_list(
            library_ids=effective_libs,
            offset=page * size,
            limit=size,
            sort_by="releasedate",
            sort_dir="desc",
            user_id=user.user_id if user else None,
        )
        content = [KomgaMapper.to_book_dto(r) for r in records]
        return build_pageable(content, page, size, total)

    @router.post("/api/v1/books/released", response_model=PageableDto[BookDto], operation_id="get_books_released_post")
    async def get_books_released_post(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[BookDto]:
        return await get_books_released(request, page, size, user)

    @router.get("/api/v1/books/{book_id}", response_model=BookDto)
    async def get_book_by_id(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> BookDto:
        record = await db.get_book_by_id(book_id, user_id=user.user_id if user else None)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")

        require_library_access(user, record.get("library_id"), detail="Book not found")

        return KomgaMapper.to_book_dto(record)

    @router.get("/api/v1/books/{book_id}/readlists")
    async def get_book_readlists(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> List[Dict[str, Any]]:
        record = await db.get_book_by_id(book_id, user_id=user.user_id if user else None)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, record.get("library_id"), detail="Book not found")
        return []

    @router.get("/api/v1/books/{book_id}/previous", response_model=BookDto)
    async def get_previous_book(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> BookDto:
        curr = await db.get_book_by_id(book_id)
        if not curr:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, curr.get("library_id"), detail="Book not found")

        prev_book = await db.get_adjacent_book(book_id, direction="previous", user_id=user.user_id if user else None)
        if not prev_book:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No previous book found")

        require_library_access(user, prev_book.get("library_id"), detail="No previous book found")

        return KomgaMapper.to_book_dto(prev_book)

    @router.get("/api/v1/books/{book_id}/next", response_model=BookDto)
    async def get_next_book(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> BookDto:
        curr = await db.get_book_by_id(book_id)
        if not curr:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, curr.get("library_id"), detail="Book not found")

        next_book = await db.get_adjacent_book(book_id, direction="next", user_id=user.user_id if user else None)
        if not next_book:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No next book found")

        require_library_access(user, next_book.get("library_id"), detail="No next book found")

        return KomgaMapper.to_book_dto(next_book)

    @router.get("/api/v1/books/{book_id}/thumbnail")
    async def get_book_thumbnail(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        record = await db.get_book_by_id(book_id)
        if record:
            require_library_access(user, record.get("library_id"), detail="Book not found")

        cached = thumbnail_cache.get_thumbnail("book", str(book_id))
        if cached:
            return Response(content=cached, media_type="image/jpeg")

        thumb = await grimmory_client.stream_thumbnail(book_id, token=user.token)
        if thumb:
            thumbnail_cache.save_thumbnail("book", str(book_id), thumb)
            return Response(content=thumb, media_type="image/jpeg")

        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book thumbnail not found")

    @router.get("/api/v1/books/{book_id}/pages", response_model=List[PageDto])
    async def get_book_pages(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> List[PageDto]:
        record = await db.get_book_by_id(book_id)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, record.get("library_id"), detail="Book not found")

        # Check cached page details in DB
        pages = await db.get_book_pages(book_id)
        if pages:
            return [
                PageDto(
                    number=p["page_number"],
                    fileName=p["file_name"],
                    mediaType=p["media_type"],
                    width=p["width"],
                    height=p["height"],
                    sizeBytes=p["size_bytes"],
                )
                for p in pages
            ]

        # Synthesize pages from page_count or calculate if missing
        page_count = record.get("page_count", 0)
        book_type = record.get("book_type", "EPUB")

        if page_count <= 0:
            try:
                calc_count, calc_pages = await page_calculator.inspect_book_pages(book_id, book_type)
                await db.update_book_page_count(book_id, calc_count)
                await db.upsert_book_pages(book_id, [p.model_dump() for p in calc_pages])
                return calc_pages
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (404, 410):
                    logger.warning(f"Book {book_id} was removed from Grimmory (HTTP {e.response.status_code}); marking deleted.")
                    await db.mark_book_deleted(book_id)
                    try:
                        sid = record.get("series_id")
                        await asyncio.to_thread(
                            thumbnail_cache.invalidate_books,
                            [book_id],
                            [sid] if sid else None,
                        )
                    except Exception as thumb_exc:
                        logger.debug(f"Thumbnail invalidation failed for deleted book {book_id}: {thumb_exc}")
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
                raise

        # Synthesize PageDto array
        page_dtos = [
            PageDto(
                number=i,
                fileName=f"page-{i:03d}.jpg",
                mediaType="image/jpeg",
                width=1200,
                height=1600,
            )
            for i in range(1, page_count + 1)
        ]
        await db.upsert_book_pages(book_id, [p.model_dump() for p in page_dtos])
        return page_dtos

    async def _record_page_read_progress(user_session: UserSession, b_id: int, p_num: int) -> None:
        lock_key = (user_session.user_id, b_id)
        if len(_page_progress_locks) > 256:
            prune_page_progress_locks()
        lock = _page_progress_locks.setdefault(lock_key, asyncio.Lock())
        try:
            async with lock:
                existing = await db.get_book_read_progress(user_session.user_id, b_id)
                if existing and existing.get("completed"):
                    return
                current_page = existing.get("page", 0) if existing else 0
                if current_page >= p_num:
                    return

                record = await db.get_book_by_id(b_id)
                known_page_count = (record.get("page_count", 0) or 0) if record else 0
                if known_page_count <= 0 and record and record.get("raw_json"):
                    raw_data = parse_raw_json(record["raw_json"])
                    if raw_data:
                        known_page_count = raw_data.get("metadata", {}).get("pageCount") or raw_data.get("pageCount") or 0
                if known_page_count <= 0:
                    pages = await db.get_book_pages(b_id)
                    if pages:
                        known_page_count = len(pages)
                        await db.update_book_page_count(b_id, known_page_count)

                page_count = known_page_count if known_page_count > 0 else 1
                completed = known_page_count > 0 and p_num >= known_page_count
                now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

                logger.info(
                    f"_record_page_read_progress book={b_id} user={user_session.username} "
                    f"page={p_num}/{known_page_count} completed={completed}"
                )
                await db.upsert_read_progress(
                    user_id=user_session.user_id,
                    book_id=b_id,
                    page=p_num,
                    completed=completed,
                    read_date=now_str,
                )

            perc = 100.0 if completed else (min(100.0, max(0.0, (p_num / page_count) * 100.0)) if page_count > 1 else 0.0)
            req = build_grimmory_progress_request(
                book_id=b_id,
                page=p_num,
                percentage=perc,
                completed=completed,
                timestamp=now_str,
            )
            eff_token = None if (settings.sync_username and user_session.username == settings.sync_username) else user_session.token

            reading_session_tracker.record_activity(
                user_id=user_session.user_id,
                username=user_session.username,
                token=user_session.token,
                book_id=b_id,
                book_type=(record.get("book_type") if record else None) or "CBX",
                progress=perc,
                completed=completed,
            )

            _pending_upstream_progress[lock_key] = {
                "book_id": b_id,
                "record": record,
                "page": p_num,
                "page_count": page_count,
                "percentage": perc,
                "completed": completed,
                "req": req,
                "token": eff_token,
            }
            ev = _upstream_progress_flush_events.setdefault(lock_key, asyncio.Event())
            if completed:
                ev.set()
            existing_task = _upstream_progress_tasks.get(lock_key)
            if existing_task is None or existing_task.done():
                _upstream_progress_tasks[lock_key] = asyncio.create_task(_drain_upstream_page_progress(lock_key))
        except Exception as e:
            logger.debug(f"Error recording page progress for book {b_id}: {e}")
        finally:
            if _page_progress_locks.get(lock_key) is lock and not lock.locked():
                _page_progress_locks.pop(lock_key, None)

    async def _get_cached_book_meta(book_id: int) -> Optional[Tuple[Optional[int], int]]:
        """Return (library_id, page_count) from short-TTL RAM cache or SQLite."""
        now = time.monotonic()
        cached_entry = _book_meta_cache.get(book_id)
        if cached_entry is not None and (now - cached_entry[0]) < _BOOK_META_TTL_SECONDS:
            return cached_entry[1], cached_entry[2]
        try:
            rec = await db.get_book_by_id(book_id)
        except Exception:
            return None
        if not rec:
            return None
        lib_id = rec.get("library_id")
        p_count = int(rec.get("page_count") or 0)
        if len(_book_meta_cache) >= _BOOK_META_MAX_ENTRIES:
            for bid, (ts, _, _) in list(_book_meta_cache.items()):
                if now - ts >= _BOOK_META_TTL_SECONDS:
                    _book_meta_cache.pop(bid, None)
            if len(_book_meta_cache) >= _BOOK_META_MAX_ENTRIES:
                _book_meta_cache.pop(next(iter(_book_meta_cache)), None)
        _book_meta_cache[book_id] = (now, lib_id, p_count)
        return lib_id, p_count

    async def _maybe_schedule_prefetch(
        book_id: int,
        page_number: int,
        token: Optional[str],
        convert: Optional[str],
        known_page_count: Optional[int] = None,
    ) -> None:
        if int(settings.image_prefetch_pages or 0) <= 0 or settings.image_cache_type.lower() != "memory":
            return
        if known_page_count is not None:
            p_count = known_page_count
        else:
            meta = await _get_cached_book_meta(book_id)
            p_count = meta[1] if meta is not None else 0
        image_compressor.schedule_prefetch(
            book_id=book_id,
            current_page=page_number,
            page_count=p_count,
            token=token,
            convert=convert,
        )

    async def _serve_book_page(
        book_id: int,
        page_number: int,
        user: UserSession,
        convert: Optional[str] = None,
        raw: bool = False,
    ) -> Response:
        if page_number < 1:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page image not found")

        known_page_count: Optional[int] = None
        if user and not user.is_admin and user.assigned_library_ids:
            meta = await _get_cached_book_meta(book_id)
            if meta is not None:
                require_library_access(user, meta[0], detail="Book not found")
                known_page_count = meta[1]

        if user:
            asyncio.create_task(_record_page_read_progress(user, book_id, page_number))

        user_token = user.token if user else None

        if not raw:
            result = await image_compressor.fetch_or_get_page(
                book_id=book_id,
                page_number=page_number,
                token=user_token,
                convert=convert,
                fetcher=grimmory_client.stream_page_image,
            )
            if result is not None:
                await _maybe_schedule_prefetch(book_id, page_number, user_token, convert, known_page_count)
                return Response(content=result[0], media_type=result[1])

            # Fallback to book thumbnail if page image not directly streamable
            img_bytes = thumbnail_cache.get_thumbnail("book", str(book_id))
            if not img_bytes:
                img_bytes = await grimmory_client.stream_thumbnail(book_id, token=user_token)
            if not img_bytes:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page image not found")

            img_bytes, content_type = await image_compressor.process_page_image(
                book_id=book_id,
                page_number=page_number,
                raw_bytes=img_bytes,
                convert=convert,
            )
            await _maybe_schedule_prefetch(book_id, page_number, user_token, convert, known_page_count)
            return Response(content=img_bytes, media_type=content_type)

        img_bytes = await grimmory_client.stream_page_image(book_id, page_number, token=user_token)
        if not img_bytes:
            # Fallback to book thumbnail if page image not directly streamable
            img_bytes = thumbnail_cache.get_thumbnail("book", str(book_id))
            if not img_bytes:
                img_bytes = await grimmory_client.stream_thumbnail(book_id, token=user_token)

        if not img_bytes:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page image not found")

        return Response(content=img_bytes, media_type=detect_image_mime(img_bytes))

    @router.get("/api/v1/books/{book_id}/pages/{page_number}")
    async def get_book_page_image(
        book_id: int,
        page_number: int,
        convert: Optional[str] = Query(None),
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        return await _serve_book_page(book_id, page_number, user, convert=convert, raw=False)

    @router.get("/api/v1/books/{book_id}/pages/{page_number}/raw")
    async def get_book_page_image_raw(
        book_id: int,
        page_number: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        return await _serve_book_page(book_id, page_number, user, raw=True)

    @router.get("/api/v1/books/{book_id}/pages/{page_number}/thumbnail")
    async def get_book_page_thumbnail(
        book_id: int,
        page_number: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        if not user.is_admin and user.assigned_library_ids:
            record = await db.get_book_by_id(book_id)
            if record:
                require_library_access(user, record.get("library_id"), detail="Book not found")

        cached = thumbnail_cache.get_thumbnail("page", f"{book_id}_{page_number}")
        if cached:
            return Response(content=cached, media_type="image/jpeg")

        img_bytes = await grimmory_client.stream_page_image(book_id, page_number, token=user.token)
        if not img_bytes:
            img_bytes = thumbnail_cache.get_thumbnail("book", str(book_id))
            if not img_bytes:
                img_bytes = await grimmory_client.stream_thumbnail(book_id, token=user.token)

        if not img_bytes:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page thumbnail not found")

        try:
            thumb_bytes = await asyncio.to_thread(_make_page_thumbnail, img_bytes)
            thumbnail_cache.save_thumbnail("page", f"{book_id}_{page_number}", thumb_bytes)
            return Response(content=thumb_bytes, media_type="image/jpeg")
        except Exception as e:
            logger.warning(f"Error generating thumbnail for page {page_number} of book {book_id}: {e}")
            thumbnail_cache.save_thumbnail("page", f"{book_id}_{page_number}", img_bytes)
            return Response(content=img_bytes, media_type="image/jpeg")

    @router.get("/api/v1/books/{book_id}/file")
    async def download_book_file(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> StreamingResponse:
        record = await db.get_book_by_id(book_id)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")

        require_library_access(user, record.get("library_id"), detail="Book not found")

        try:
            resp = await grimmory_client.download_book_stream(book_id, token=user.token)
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (404, 410):
                logger.warning(f"Book {book_id} was removed from Grimmory (HTTP {e.response.status_code}); marking deleted.")
                await db.mark_book_deleted(book_id)
                try:
                    sid = record.get("series_id")
                    await asyncio.to_thread(
                        thumbnail_cache.invalidate_books,
                        [book_id],
                        [sid] if sid else None,
                    )
                except Exception as thumb_exc:
                    logger.debug(f"Thumbnail invalidation failed for deleted book {book_id}: {thumb_exc}")
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
            raise

        media_type = resp.headers.get("Content-Type", "application/octet-stream")
        content_disposition = resp.headers.get("Content-Disposition", f'attachment; filename="{record.get("name", "book")}.epub"')

        async def _stream_and_close():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                if hasattr(resp, "aclose"):
                    await resp.aclose()

        return StreamingResponse(
            _stream_and_close(),
            media_type=media_type,
            headers={"Content-Disposition": content_disposition},
        )

    @router.get("/api/v1/books/{book_id}/manifest")
    @router.get("/api/v1/books/{book_id}/manifest/divina")
    async def get_book_manifest(
        book_id: int,
        request: Request,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Dict[str, Any]:
        record = await db.get_book_by_id(book_id)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, record.get("library_id"), detail="Book not found")

        book_dto = KomgaMapper.to_book_dto(record)
        pages = await get_book_pages(book_id, user)
        base_url = str(request.base_url).rstrip("/")
        return KomgaMapper.to_divina_manifest(book_dto, pages, base_url=base_url)

    @router.get("/api/v1/books/{book_id}/manifest/pdf")
    async def get_book_pdf_manifest(
        book_id: int,
        request: Request,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Dict[str, Any]:
        record = await db.get_book_by_id(book_id)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, record.get("library_id"), detail="Book not found")

        book_dto = KomgaMapper.to_book_dto(record)
        pages = await get_book_pages(book_id, user)
        base_url = str(request.base_url).rstrip("/")
        return KomgaMapper.to_webpub_manifest(book_dto, pages, base_url=base_url, profile="pdf")

    @router.get("/api/v1/books/{book_id}/manifest/epub")
    async def get_book_epub_manifest(
        book_id: int,
        request: Request,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Dict[str, Any]:
        record = await db.get_book_by_id(book_id)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, record.get("library_id"), detail="Book not found")

        book_dto = KomgaMapper.to_book_dto(record)
        base_url = str(request.base_url).rstrip("/")
        epub_reading_order: Optional[List[Dict[str, Any]]] = None
        epub_resources: Optional[List[Dict[str, Any]]] = None

        if book_dto.media.mediaType == "application/epub+zip":
            try:
                raw_bytes = await _get_epub_bytes(book_id, user.token)
                if raw_bytes:
                    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                        container_xml = zf.read("META-INF/container.xml")
                        c_root = ET.fromstring(container_xml)
                        rf = c_root.find(".//{*}rootfile")
                        opf_path = rf.attrib.get("full-path") if rf is not None else None
                        if opf_path and opf_path in zf.namelist():
                            opf_dir = posixpath.dirname(opf_path)
                            opf_root = ET.fromstring(zf.read(opf_path))
                            manifest_items: Dict[str, Tuple[str, str]] = {}
                            for item in opf_root.findall(".//{*}manifest/{*}item"):
                                item_id = item.attrib.get("id")
                                href = item.attrib.get("href")
                                mtype = item.attrib.get("media-type", "application/octet-stream")
                                if item_id and href:
                                    full_href = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else posixpath.normpath(href)
                                    manifest_items[item_id] = (full_href, mtype)
                            spine_ids = []
                            reading_order = []
                            for itemref in opf_root.findall(".//{*}spine/{*}itemref"):
                                idref = itemref.attrib.get("idref")
                                if idref and idref in manifest_items:
                                    spine_ids.append(idref)
                                    full_href, mtype = manifest_items[idref]
                                    reading_order.append({
                                        "href": f"{base_url}/api/v1/books/{book_id}/resource/{full_href}",
                                        "type": mtype,
                                    })
                            spine_set = set(spine_ids)
                            resources = [
                                {
                                    "href": f"{base_url}/api/v1/books/{book_id}/resource/{full_href}",
                                    "type": mtype,
                                }
                                for item_id, (full_href, mtype) in manifest_items.items()
                                if item_id not in spine_set
                            ]
                            if reading_order:
                                epub_reading_order = reading_order
                                epub_resources = resources
            except Exception as e:
                logger.debug(f"EPUB manifest extraction fallback for book {book_id}: {e}")

        pages = [] if epub_reading_order is not None else await get_book_pages(book_id, user)
        return KomgaMapper.to_webpub_manifest(
            book_dto,
            pages,
            base_url=base_url,
            profile="epub",
            epub_reading_order=epub_reading_order,
            epub_resources=epub_resources,
        )

    @router.get("/api/v1/books/{book_id}/positions")
    async def get_book_positions(
        book_id: int,
        request: Request,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Dict[str, Any]:
        record = await db.get_book_by_id(book_id)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, record.get("library_id"), detail="Book not found")

        book_dto = KomgaMapper.to_book_dto(record)
        pages = await get_book_pages(book_id, user)
        base_url = str(request.base_url).rstrip("/")
        return KomgaMapper.to_r2_positions(book_dto, pages, base_url=base_url)

    @router.get("/api/v1/books/{book_id}/resource/{resource:path}")
    async def get_book_resource(
        book_id: int,
        resource: str,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        record = await db.get_book_by_id(book_id)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, record.get("library_id"), detail="Book not found")

        clean_res = posixpath.normpath(resource.lstrip("/"))
        if clean_res.startswith(".."):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid resource path")

        raw_bytes = await _get_epub_bytes(book_id, user.token)
        if not raw_bytes:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book archive not found")

        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                if clean_res not in zf.namelist():
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")
                content = zf.read(clean_res)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")

        guessed_type, _ = mimetypes.guess_type(clean_res)
        if clean_res.endswith(".xhtml"):
            guessed_type = "application/xhtml+xml"
        return Response(content=content, media_type=guessed_type or "application/octet-stream")

    return router
