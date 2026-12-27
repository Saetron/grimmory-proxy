import io
import json
import logging
import tempfile
import zipfile
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from app.clients.grimmory import grimmory_client
from app.database import Database
from app.models.internal import UserSession
from app.models.komga import BookDto, CollectionDto, PageableDto, SeriesDto, build_pageable
from app.services.auth import AuthService
from app.services.cache import thumbnail_cache
from app.services.filter_utils import (
    extract_filter_params,
    parse_library_ids_param,
    require_library_access,
    resolve_effective_library_ids,
)
from app.services.mapper import KomgaMapper

logger = logging.getLogger("grimmory_proxy.komga_series")


def get_series_router(db: Database) -> APIRouter:
    router = APIRouter(tags=["Komga Series"])

    async def _query_series(
        library_ids: Optional[List[int]] = None,
        series_ids: Optional[List[str]] = None,
        collection_ids: Optional[List[str]] = None,
        search: Optional[str] = None,
        genres: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        publishers: Optional[List[str]] = None,
        authors: Optional[List[Any]] = None,
        series_status: Optional[List[str]] = None,
        age_ratings: Optional[List[int]] = None,
        page: int = 0,
        size: int = 20,
        sort: str = "title,asc",
        unpaged: bool = False,
        user: Optional[UserSession] = None,
    ) -> PageableDto[SeriesDto]:
        sort_by, sort_dir = "name", "asc"
        if sort:
            parts = sort.split(",")
            sort_by = parts[0]
            if len(parts) > 1:
                sort_dir = parts[1]

        # Enforce user library restrictions
        effective_libs = None
        if user:
            effective_libs = resolve_effective_library_ids(user, library_ids or [])
            if effective_libs is not None and len(effective_libs) == 0:
                return build_pageable([], page, size, 0, unpaged=unpaged)
        elif library_ids:
            effective_libs = library_ids

        # Handle Favorites collection filtering
        if collection_ids:
            for cid in collection_ids:
                if cid.startswith("favorites-"):
                    if not user or cid != f"favorites-{user.user_id}":
                        return build_pageable([], page, size, 0, unpaged=unpaged)
                    fav_book_ids = await grimmory_client.get_user_favorite_book_ids(
                        user.user_id, token=user.token
                    )
                    if not fav_book_ids:
                        return build_pageable([], page, size, 0, unpaged=unpaged)
                    series_list = await db.get_series_for_books(
                        fav_book_ids,
                        library_ids=effective_libs,
                        user_id=user.user_id,
                    )
                    if not series_list:
                        return build_pageable([], page, size, 0, unpaged=unpaged)

                    fav_counts = await db.count_books_by_series_for_book_ids(fav_book_ids)
                    series_dtos: List[SeriesDto] = []
                    for s in series_list:
                        if search and search.lower() not in s["name"].lower():
                            continue
                        dto = KomgaMapper.to_series_dto(s)
                        dto.id = f"fav-{user.user_id}-{s['id']}"
                        dto.booksCount = fav_counts.get(s["id"], 0)
                        series_dtos.append(dto)

                    total = len(series_dtos)
                    slice_items = series_dtos if unpaged else series_dtos[page * size : (page + 1) * size]
                    return build_pageable(slice_items, page, size if not unpaged else total, total, unpaged=unpaged)

        records, total = await db.get_series_list(
            library_ids=effective_libs,
            series_ids=series_ids,
            search=search,
            genres=genres,
            tags=tags,
            publishers=publishers,
            authors=authors,
            series_status=series_status,
            age_ratings=age_ratings,
            offset=0 if unpaged else page * size,
            limit=size,
            sort_by=sort_by,
            sort_dir=sort_dir,
            unpaged=unpaged,
            user_id=user.user_id if user else None,
        )

        content = [KomgaMapper.to_series_dto(r) for r in records]
        return build_pageable(content, page, size if not unpaged else total, total, unpaged=unpaged)

    @router.get("/api/v1/series", response_model=PageableDto[SeriesDto])
    async def get_all_series(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        sort: str = Query("title,asc"),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[SeriesDto]:
        filters = extract_filter_params(request)
        return await _query_series(
            library_ids=filters["library_ids"],
            series_ids=filters.get("series_ids"),
            collection_ids=filters.get("collection_ids"),
            search=filters["search"],
            genres=filters.get("genres"),
            tags=filters.get("tags"),
            publishers=filters.get("publishers"),
            authors=filters.get("authors"),
            series_status=filters.get("series_status"),
            age_ratings=filters.get("age_ratings"),
            page=page,
            size=size,
            sort=sort,
            unpaged=filters["unpaged"],
            user=user,
        )

    @router.post("/api/v1/series/list", response_model=PageableDto[SeriesDto])
    async def list_series_post(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        sort: str = Query("title,asc"),
        body: Optional[Any] = None,
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[SeriesDto]:
        parsed_body = body
        if not isinstance(parsed_body, (dict, list)):
            try:
                parsed_body = await request.json()
            except Exception:
                parsed_body = None
        filters = extract_filter_params(request, parsed_body)
        logger.info(
            f"POST /api/v1/series/list: query_params={dict(request.query_params)}, "
            f"body={parsed_body}, extracted_filters={filters}"
        )
        return await _query_series(
            library_ids=filters["library_ids"],
            series_ids=filters.get("series_ids"),
            collection_ids=filters.get("collection_ids"),
            search=filters["search"],
            genres=filters.get("genres"),
            tags=filters.get("tags"),
            publishers=filters.get("publishers"),
            authors=filters.get("authors"),
            series_status=filters.get("series_status"),
            age_ratings=filters.get("age_ratings"),
            page=page,
            size=size,
            sort=sort,
            unpaged=filters["unpaged"],
            user=user,
        )

    @router.get("/api/v1/series/latest", response_model=PageableDto[SeriesDto])
    async def get_series_latest(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[SeriesDto]:
        filters = extract_filter_params(request)
        return await _query_series(
            library_ids=filters["library_ids"],
            search=filters["search"],
            genres=filters.get("genres"),
            tags=filters.get("tags"),
            publishers=filters.get("publishers"),
            authors=filters.get("authors"),
            series_status=filters.get("series_status"),
            age_ratings=filters.get("age_ratings"),
            page=page,
            size=size,
            sort="lastmodified,desc",
            unpaged=filters["unpaged"],
            user=user,
        )

    @router.get("/api/v1/series/new", response_model=PageableDto[SeriesDto])
    async def get_series_new(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[SeriesDto]:
        filters = extract_filter_params(request)
        return await _query_series(
            library_ids=filters["library_ids"],
            search=filters["search"],
            genres=filters.get("genres"),
            tags=filters.get("tags"),
            publishers=filters.get("publishers"),
            authors=filters.get("authors"),
            series_status=filters.get("series_status"),
            age_ratings=filters.get("age_ratings"),
            page=page,
            size=size,
            sort="created,desc",
            unpaged=filters["unpaged"],
            user=user,
        )

    @router.get("/api/v1/series/updated", response_model=PageableDto[SeriesDto])
    async def get_series_updated(
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[SeriesDto]:
        filters = extract_filter_params(request)
        return await _query_series(
            library_ids=filters["library_ids"],
            search=filters["search"],
            genres=filters.get("genres"),
            tags=filters.get("tags"),
            publishers=filters.get("publishers"),
            authors=filters.get("authors"),
            series_status=filters.get("series_status"),
            age_ratings=filters.get("age_ratings"),
            page=page,
            size=size,
            sort="lastmodified,desc",
            unpaged=filters["unpaged"],
            user=user,
        )

    @router.get("/api/v1/series/alphabetical-groups")
    async def get_series_alphabetical_groups(
        request: Request,
        user: UserSession = Depends(AuthService.require_user),
    ) -> List[Dict[str, Any]]:
        filters = extract_filter_params(request)
        effective_libs = resolve_effective_library_ids(user, filters["library_ids"])
        if effective_libs is not None and len(effective_libs) == 0:
            return []
        return await db.get_series_alphabetical_groups(
            library_ids=effective_libs,
            search=filters["search"],
            genres=filters.get("genres"),
            tags=filters.get("tags"),
            publishers=filters.get("publishers"),
            authors=filters.get("authors"),
            series_status=filters.get("series_status"),
            age_ratings=filters.get("age_ratings"),
        )

    @router.post("/api/v1/series/list/alphabetical-groups")
    async def post_series_alphabetical_groups(
        request: Request,
        body: Optional[Any] = None,
        user: UserSession = Depends(AuthService.require_user),
    ) -> List[Dict[str, Any]]:
        parsed_body = body
        if not isinstance(parsed_body, (dict, list)):
            try:
                parsed_body = await request.json()
            except Exception:
                parsed_body = None
        filters = extract_filter_params(request, parsed_body)
        effective_libs = resolve_effective_library_ids(user, filters["library_ids"])
        if effective_libs is not None and len(effective_libs) == 0:
            return []
        return await db.get_series_alphabetical_groups(
            library_ids=effective_libs,
            search=filters["search"],
            genres=filters.get("genres"),
            tags=filters.get("tags"),
            publishers=filters.get("publishers"),
            authors=filters.get("authors"),
            series_status=filters.get("series_status"),
            age_ratings=filters.get("age_ratings"),
        )

    @router.get("/api/v1/series/genres")
    async def get_series_genres(
        user: UserSession = Depends(AuthService.require_user),
    ) -> List[str]:
        effective_libs = resolve_effective_library_ids(user, [])
        if effective_libs is not None and len(effective_libs) == 0:
            return []
        return await db.get_all_genres(library_ids=effective_libs)

    @router.get("/api/v1/series/release-dates")
    async def get_series_release_dates(
        user: UserSession = Depends(AuthService.require_user),
    ) -> List[str]:
        return []

    @router.get("/api/v1/series/{series_id}", response_model=SeriesDto)
    async def get_series_by_id(
        series_id: str,
        user: UserSession = Depends(AuthService.require_user),
    ) -> SeriesDto:
        uid = user.user_id if user else None
        # Handle fav-{uid}-{canonical_id} prefixed series
        if series_id.startswith("fav-"):
            parts = series_id.split("-", 2)
            if len(parts) < 3 or not parts[1].isdigit() or int(parts[1]) != user.user_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")
            canonical_id = parts[2]
            record = await db.get_series_by_id(canonical_id, user_id=uid)
            if not record:
                record = await db.find_series_by_id_or_slug(canonical_id, user_id=uid)
            if not record:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")
            require_library_access(user, record.get("library_id"), detail="Series not found")

            fav_book_ids = await grimmory_client.get_user_favorite_book_ids(user.user_id, token=user.token)
            fav_count = await db.count_books_in_series(record["id"], book_ids=fav_book_ids)
            dto = KomgaMapper.to_series_dto(record)
            dto.id = series_id
            dto.booksCount = fav_count
            return dto

        record = await db.get_series_by_id(series_id, user_id=uid)
        if not record:
            record = await db.find_series_by_id_or_slug(series_id, user_id=uid)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")

        require_library_access(user, record.get("library_id"), detail="Series not found")

        return KomgaMapper.to_series_dto(record)

    @router.get("/api/v1/series/{series_id}/collections", response_model=List[CollectionDto])
    async def get_series_collections(
        series_id: str,
        user: UserSession = Depends(AuthService.require_user),
    ) -> List[CollectionDto]:
        target_series_id = series_id
        if series_id.startswith("fav-"):
            parts = series_id.split("-", 2)
            if len(parts) < 3 or not parts[1].isdigit() or int(parts[1]) != user.user_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")
            target_series_id = parts[2]

        series = await db.get_series_by_id(target_series_id)
        if not series:
            series = await db.find_series_by_id_or_slug(target_series_id)
        if not series:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")

        require_library_access(user, series.get("library_id"), detail="Series not found")

        fav_book_ids = await grimmory_client.get_user_favorite_book_ids(user.user_id, token=user.token)
        fav_count = await db.count_books_in_series(series["id"], book_ids=fav_book_ids)
        if fav_count > 0:
            return [
                CollectionDto(
                    id=f"favorites-{user.user_id}",
                    name=f"Favorites - {user.username}",
                    ordered=False,
                    seriesIds=[f"fav-{user.user_id}-{series['id']}"],
                    createdDate="2026-01-01T00:00:00Z",
                    lastModifiedDate="2026-01-01T00:00:00Z",
                    filtered=False,
                )
            ]

        return []

    @router.get("/api/v1/series/{series_id}/books", response_model=PageableDto[BookDto])
    async def get_series_books(
        series_id: str,
        request: Request,
        page: int = Query(0, ge=0),
        size: int = Query(20, ge=1),
        sort: str = Query("number,asc"),
        unpaged: bool = Query(False),
        user: UserSession = Depends(AuthService.require_user),
    ) -> PageableDto[BookDto]:
        is_unpaged = unpaged or request.query_params.get("unpaged", "").lower() in ("true", "1")

        is_fav_scoped = False
        target_series_id = series_id
        if series_id.startswith("fav-"):
            parts = series_id.split("-", 2)
            if len(parts) < 3 or not parts[1].isdigit() or int(parts[1]) != user.user_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")
            target_series_id = parts[2]
            is_fav_scoped = True
        else:
            coll_id = request.query_params.get("collection_id") or request.query_params.get("collection")
            if coll_id and coll_id.startswith("favorites-"):
                if coll_id != f"favorites-{user.user_id}":
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")
                is_fav_scoped = True

        series = await db.get_series_by_id(target_series_id)
        if not series:
            series = await db.find_series_by_id_or_slug(target_series_id)
        if not series:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")

        require_library_access(user, series.get("library_id"), detail="Series not found")

        sort_col, sort_dir = "number", "asc"
        if sort:
            parts = sort.split(",")
            sort_col = parts[0].replace("metadata.", "").strip()
            if len(parts) > 1:
                sort_dir = parts[1].strip()

        filter_book_ids: Optional[List[int]] = None
        if is_fav_scoped:
            fav_book_ids = await grimmory_client.get_user_favorite_book_ids(user.user_id, token=user.token)
            if not fav_book_ids:
                return build_pageable([], page, size, 0, unpaged=is_unpaged)
            filter_book_ids = fav_book_ids

        req_libs = parse_library_ids_param(request=request)
        effective_libs = resolve_effective_library_ids(user, req_libs or [series["library_id"]])
        if effective_libs is not None and len(effective_libs) == 0:
            return build_pageable([], page, size, 0, unpaged=is_unpaged)

        records, total = await db.get_books_list(
            series_id=series["id"],
            library_ids=effective_libs or [series["library_id"]],
            book_ids=filter_book_ids,
            offset=0 if is_unpaged else page * size,
            limit=size,
            sort_by=sort_col,
            sort_dir=sort_dir,
            unpaged=is_unpaged,
            user_id=user.user_id if user else None,
        )

        content = []
        for r in records:
            dto = KomgaMapper.to_book_dto(r)
            if is_fav_scoped:
                dto.seriesId = f"fav-{user.user_id}-{series['id']}"
            content.append(dto)

        return build_pageable(content, page, size if not is_unpaged else total, total, unpaged=is_unpaged)

    @router.get("/api/v1/series/{series_id}/thumbnail")
    async def get_series_thumbnail(
        series_id: str,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        target_series_id = series_id
        if series_id.startswith("fav-"):
            parts = series_id.split("-", 2)
            if len(parts) < 3 or not parts[1].isdigit() or int(parts[1]) != user.user_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series thumbnail not found")
            target_series_id = parts[2]

        series = await db.find_series_by_id_or_slug(target_series_id)
        if series:
            require_library_access(user, series.get("library_id"), detail="Series not found")

        canonical_series_id = str(series["id"]) if series else target_series_id

        # Check disk cache first (canonical series ID, falling back to requested alias)
        cached = thumbnail_cache.get_thumbnail("series", canonical_series_id)
        if not cached and series_id != canonical_series_id:
            cached = thumbnail_cache.get_thumbnail("series", series_id)
        if cached:
            return Response(content=cached, media_type="image/jpeg")

        # Find first book in series
        books, _ = await db.get_books_list(series_id=canonical_series_id, limit=1)
        if not books:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series thumbnail not found")

        first_book_id = books[0]["id"]
        book_thumb = thumbnail_cache.get_thumbnail("book", str(first_book_id))
        if not book_thumb:
            book_thumb = await grimmory_client.stream_thumbnail(first_book_id, token=user.token)
            if book_thumb:
                thumbnail_cache.save_thumbnail("book", str(first_book_id), book_thumb)

        if book_thumb:
            thumbnail_cache.save_thumbnail("series", canonical_series_id, book_thumb)
            return Response(content=book_thumb, media_type="image/jpeg")

        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series thumbnail not found")

    @router.get("/api/v1/series/{series_id}/file")
    async def download_series_file(
        series_id: str,
        user: UserSession = Depends(AuthService.require_user),
    ) -> StreamingResponse:
        series = await db.get_series_by_id(series_id, user_id=user.user_id)
        if not series:
            series = await db.find_series_by_id_or_slug(series_id, user_id=user.user_id)
        if not series:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")
        require_library_access(user, series.get("library_id"), detail="Series not found")

        books = await db.get_books_by_series(series["id"])
        if not books:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No books in series")

        spooled = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
        try:
            with zipfile.ZipFile(spooled, "w", compression=zipfile.ZIP_STORED) as zf:
                for idx, b in enumerate(books, start=1):
                    resp = await grimmory_client.download_book_stream(b["id"], token=user.token)
                    try:
                        b_type = (b.get("book_type") or "").upper()
                        ext = "epub" if b_type == "EPUB" else ("pdf" if b_type == "PDF" else "cbz")
                        safe_name = str(b.get("name") or f"book-{b['id']}").replace("/", "_").replace("\\", "_")
                        with zf.open(f"{idx:03d} - {safe_name}.{ext}", "w") as entry:
                            async for chunk in resp.aiter_bytes(chunk_size=65536):
                                if chunk:
                                    entry.write(chunk)
                    finally:
                        if hasattr(resp, "aclose"):
                            await resp.aclose()
            spooled.seek(0)
        except Exception:
            spooled.close()
            raise

        async def _stream_spooled():
            try:
                while True:
                    chunk = spooled.read(65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                spooled.close()

        series_name = str(series.get("name") or series["id"]).replace('"', "").replace("/", "_")
        return StreamingResponse(
            _stream_spooled(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{series_name}.zip"'},
        )

    return router
