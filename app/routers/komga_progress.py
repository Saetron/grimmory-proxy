import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status

from app.clients.grimmory import grimmory_client
from app.config import settings
from app.database import Database
from app.models.internal import UserSession
from app.models.komga import (
    ReadProgressDto,
    ReadProgressUpdateDto,
    TachiyomiReadProgressV2Dto,
    TachiyomiReadProgressUpdateV2Dto,
)
from app.services.auth import AuthService
from app.services.filter_utils import require_library_access
from app.services.koreader_utils import (
    build_grimmory_progress_request,
    send_koreader_progress_sync,
)
from app.services.mapper import KomgaMapper, parse_raw_json
from app.services.reading_sessions import reading_session_tracker

logger = logging.getLogger("grimmory_proxy.komga_progress")


def _effective_user_token(user: UserSession) -> Optional[str]:
    """Use auto-renewing sync token when the acting user is the configured sync user."""
    if settings.sync_username and user.username == settings.sync_username:
        return None
    return user.token


async def _reset_book_progress_on_grimmory(book_ids: List[int], token: Optional[str], username: str) -> None:
    try:
        success = await grimmory_client.reset_read_progress(book_ids, token=token)
        if not success:
            logger.warning(f"Failed to reset progress on Grimmory for books {book_ids} and user {username}")
    except Exception as e:
        logger.warning(f"Error resetting progress on Grimmory for books {book_ids}: {e}")


async def _sync_book_progress_to_grimmory(
    req: Any,
    book_id: int,
    completed: bool,
    token: Optional[str],
    username: str,
    koreader_sync: Optional[Tuple[Optional[Dict[str, Any]], int, int, float]] = None,
) -> None:
    try:
        success = await grimmory_client.update_read_progress(req, token=token)
        await grimmory_client.update_read_status([book_id], "READ" if completed else "READING", token=token)
        if not success:
            logger.warning(f"Failed to update progress on Grimmory for book {book_id} and user {username}")
    except Exception as e:
        logger.warning(f"Error calling Grimmory update_read_progress for book {book_id}: {e}")
    if koreader_sync is not None:
        rec, page_num, page_count, percentage = koreader_sync
        await send_koreader_progress_sync(rec, book_id, page_num, page_count, percentage, token)


async def _sync_series_books_read_to_grimmory(
    token: Optional[str], books: List[Dict[str, Any]], date_finished: str
) -> None:
    """Sequentially updates progress for each book, then sets READ status once to avoid DB snapshot conflicts."""
    book_ids = [b["id"] for b in books]
    for b in books:
        p_count = b.get("page_count", 0) or 1
        req = build_grimmory_progress_request(
            book_id=b["id"],
            page=p_count,
            percentage=100.0,
            completed=True,
            timestamp=date_finished,
        )
        try:
            await grimmory_client.update_read_progress(req, token=token)
        except Exception as e:
            logger.debug(f"Background series read progress sync failed for book {b['id']}: {e}")
    if book_ids:
        try:
            await grimmory_client.update_read_status(book_ids, "READ", token=token)
        except Exception as e:
            logger.debug(f"Background series read status sync encountered error: {e}")


def get_progress_router(db: Database) -> APIRouter:
    router = APIRouter(tags=["Komga Reading Progress"])

    async def _resolve_book_page_count(book_id: int, record: Optional[Dict[str, Any]]) -> int:
        page_count = (record.get("page_count", 0) or 0) if record else 0
        if page_count <= 0 and record and record.get("raw_json"):
            raw_data = parse_raw_json(record["raw_json"])
            if raw_data:
                page_count = raw_data.get("metadata", {}).get("pageCount") or raw_data.get("pageCount") or 0
        if page_count <= 0:
            pages = await db.get_book_pages(book_id)
            if pages:
                page_count = len(pages)
                await db.update_book_page_count(book_id, page_count)
        return page_count if page_count > 0 else 0

    async def _resolve_series_or_404(
        series_id: str,
        user: Optional[UserSession] = None,
        user_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        series = await db.get_series_by_id(series_id, user_id=user_id)
        if not series:
            series = await db.find_series_by_id_or_slug(series_id, user_id=user_id)
        if not series:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")
        if user is not None:
            require_library_access(user, series.get("library_id"), detail="Series not found")
        return series

    async def _clear_book_progress(user: UserSession, book_id: int) -> None:
        logger.info(f"_clear_book_progress book={book_id} user={user.username}")
        await db.delete_read_progress(user_id=user.user_id, book_id=book_id)
        await db.delete_r2_progression(user_id=user.user_id, book_id=book_id)
        asyncio.create_task(_reset_book_progress_on_grimmory([book_id], _effective_user_token(user), user.username))
        await asyncio.sleep(0)

    # ---------------- Standard Komga Book Read Progress ----------------

    @router.get("/api/v1/books/{book_id}/read-progress", response_model=ReadProgressDto)
    async def get_read_progress(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> ReadProgressDto:
        if not user.is_admin and user.assigned_library_ids:
            rec_check = await db.get_book_by_id(book_id)
            if rec_check:
                require_library_access(user, rec_check.get("library_id"), detail="Book not found")

        # Check local database read progress first
        local_prog = await db.get_book_read_progress(user.user_id, book_id)
        if local_prog:
            rp_date = local_prog["read_date"]
            return ReadProgressDto(
                page=local_prog["page"],
                completed=bool(local_prog["completed"]),
                readDate=rp_date,
                created=rp_date,
                lastModified=rp_date,
            )

        # Fetch book from Grimmory with this user's authentication context
        try:
            grimm_book = await grimmory_client.get_book(book_id, token=user.token)
            record = await db.get_book_by_id(book_id) or {"id": book_id}
            record["raw_json"] = grimm_book
            dto = KomgaMapper.to_book_dto(record)
            if dto.readProgress:
                return dto.readProgress
        except Exception as e:
            logger.debug(f"Error fetching live progress for book {book_id}: {e}")

        # Return default unread progress
        return ReadProgressDto(page=1, completed=False)

    @router.patch("/api/v1/books/{book_id}/read-progress", status_code=status.HTTP_204_NO_CONTENT)
    @router.post("/api/v1/books/{book_id}/read-progress", status_code=status.HTTP_204_NO_CONTENT)
    @router.put("/api/v1/books/{book_id}/read-progress", status_code=status.HTTP_204_NO_CONTENT)
    async def update_read_progress(
        book_id: int,
        update_dto: Optional[ReadProgressUpdateDto] = Body(None),
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        dto = update_dto if update_dto is not None else ReadProgressUpdateDto(completed=True)
        record = await db.get_book_by_id(book_id)
        if record:
            require_library_access(user, record.get("library_id"), detail="Book not found")
        known_page_count = await _resolve_book_page_count(book_id, record)
        page_count = known_page_count if known_page_count > 0 else 1

        # Check if marking unread
        if dto.completed is False and (dto.page is None or dto.page <= 0):
            await _clear_book_progress(user, book_id)
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        # Determine completion and page position according to Komga & reader application behavior
        if dto.completed is True:
            completed = True
            page_num = dto.page if dto.page is not None else page_count
            percentage = 100.0
        else:
            page_num = dto.page if dto.page is not None else 1
            if known_page_count > 1:
                percentage = min(100.0, max(0.0, (page_num / known_page_count) * 100.0))
            elif known_page_count == 1:
                percentage = 100.0 if (page_num >= 1 and dto.completed is None) else 0.0
            else:
                percentage = 0.0

            # Reaching or passing the last page in reader applications (like Komic) automatically marks as read.
            # Never auto-complete when page_count is unknown (0), otherwise mid-book pages get marked READ.
            if known_page_count > 1:
                is_at_end = page_num >= known_page_count or percentage >= 95.0
            elif known_page_count == 1:
                is_at_end = page_num >= 1 and dto.completed is None
            else:
                is_at_end = False

            if dto.completed is False and page_num <= 1:
                # Explicit unread / rewind to start
                completed = False
            elif is_at_end:
                completed = True
            elif dto.completed is not None:
                completed = bool(dto.completed)
            else:
                completed = False

        if completed:
            percentage = 100.0
            if known_page_count > 1:
                page_num = known_page_count

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Save to proxy database immediately for instant responsiveness on home screen
        logger.info(
            f"update_read_progress book={book_id} user={user.username} "
            f"dto=({dto.page}, {dto.completed}) -> page={page_num}/{known_page_count} completed={completed}"
        )
        await db.upsert_read_progress(
            user_id=user.user_id,
            book_id=book_id,
            page=page_num,
            completed=completed,
            read_date=now_str,
        )

        req = build_grimmory_progress_request(
            book_id=book_id,
            page=page_num,
            percentage=percentage,
            completed=completed,
            timestamp=now_str,
        )

        asyncio.create_task(
            _sync_book_progress_to_grimmory(
                req,
                book_id,
                completed,
                _effective_user_token(user),
                user.username,
                koreader_sync=(record, page_num, page_count, percentage),
            )
        )
        await asyncio.sleep(0)

        reading_session_tracker.record_activity(
            user_id=user.user_id,
            username=user.username,
            token=user.token,
            book_id=book_id,
            book_type=(record.get("book_type") if record else None) or "CBX",
            progress=percentage,
            completed=completed,
        )

        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.delete("/api/v1/books/{book_id}/read-progress", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_read_progress(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        if not user.is_admin and user.assigned_library_ids:
            record = await db.get_book_by_id(book_id)
            if record:
                require_library_access(user, record.get("library_id"), detail="Book not found")
        await _clear_book_progress(user, book_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # ---------------- Series Read Progress Endpoints ----------------

    @router.post("/api/v1/series/{series_id}/read-progress", status_code=status.HTTP_204_NO_CONTENT)
    @router.put("/api/v1/series/{series_id}/read-progress", status_code=status.HTTP_204_NO_CONTENT)
    @router.patch("/api/v1/series/{series_id}/read-progress", status_code=status.HTTP_204_NO_CONTENT)
    async def mark_series_read_progress(
        series_id: str,
        update_dto: Optional[ReadProgressUpdateDto] = Body(None),
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        """
        Mark all books for a series as read (or unread if completed=False).
        """
        series = await _resolve_series_or_404(series_id, user=user)

        books = await db.get_books_by_series(series["id"])
        if not books:
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        if update_dto and update_dto.completed is False:
            # Explicit unread requested via PUT/PATCH
            book_ids = [b["id"] for b in books]
            await db.delete_read_progress_batch(user.user_id, book_ids)
            await db.delete_r2_progression_batch(user.user_id, book_ids)
            asyncio.create_task(_reset_book_progress_on_grimmory(book_ids, _effective_user_token(user), user.username))
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        # Mark all books in series as read
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        progress_records = []
        for b in books:
            p_count = b.get("page_count", 0) or 1
            progress_records.append({
                "user_id": user.user_id,
                "book_id": b["id"],
                "page": p_count,
                "completed": True,
                "read_date": now_str,
            })

        await db.upsert_read_progress_batch(progress_records)

        # Concurrently sync all books in series to Grimmory in background
        asyncio.create_task(_sync_series_books_read_to_grimmory(_effective_user_token(user), books, now_str))

        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.delete("/api/v1/series/{series_id}/read-progress", status_code=status.HTTP_204_NO_CONTENT)
    async def mark_series_as_unread(
        series_id: str,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        """
        Mark all books in a series as unread.
        """
        series = await _resolve_series_or_404(series_id, user=user)

        books = await db.get_books_by_series(series["id"])
        if not books:
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        book_ids = [b["id"] for b in books]
        await db.delete_read_progress_batch(user.user_id, book_ids)
        await db.delete_r2_progression_batch(user.user_id, book_ids)

        asyncio.create_task(_reset_book_progress_on_grimmory(book_ids, _effective_user_token(user), user.username))
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # ---------------- Mihon / Tachiyomi Series Read Progress ----------------

    @router.get("/api/v2/series/{series_id}/read-progress/tachiyomi", response_model=TachiyomiReadProgressV2Dto)
    @router.get("/api/v1/series/{series_id}/read-progress/tachiyomi", response_model=TachiyomiReadProgressV2Dto)
    async def get_tachiyomi_series_progress(
        series_id: str,
        user: UserSession = Depends(AuthService.require_user),
    ) -> TachiyomiReadProgressV2Dto:
        series = await _resolve_series_or_404(series_id, user=user, user_id=user.user_id)

        books = await db.get_books_by_series(series["id"])
        books_count = len(books)
        read_count = series.get("books_read_count", 0) or 0
        in_prog_count = series.get("books_in_progress_count", 0) or 0
        unread_count = max(0, books_count - read_count - in_prog_count)

        numbers = [float(b.get("number", 0)) for b in books]
        max_num = max(numbers) if numbers else 0.0

        return TachiyomiReadProgressV2Dto(
            booksCount=books_count,
            booksInProgressCount=in_prog_count,
            booksReadCount=read_count,
            booksUnreadCount=unread_count,
            lastReadContinuousNumberSort=float(read_count),
            maxNumberSort=max_num,
        )

    @router.put("/api/v2/series/{series_id}/read-progress/tachiyomi", status_code=status.HTTP_204_NO_CONTENT)
    @router.put("/api/v1/series/{series_id}/read-progress/tachiyomi", status_code=status.HTTP_204_NO_CONTENT)
    async def update_tachiyomi_series_progress(
        series_id: str,
        update_dto: TachiyomiReadProgressUpdateV2Dto,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        series = await _resolve_series_or_404(series_id, user=user)

        books = await db.get_books_by_series(series["id"])
        if not books:
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        read_records = []
        read_books = []
        unread_ids = []

        for b in books:
            b_num = float(b.get("number", 0))
            if b_num <= update_dto.lastBookNumberSortRead:
                p_count = b.get("page_count", 0) or 1
                read_records.append({
                    "user_id": user.user_id,
                    "book_id": b["id"],
                    "page": p_count,
                    "completed": True,
                    "read_date": now_str,
                })
                read_books.append(b)
            else:
                unread_ids.append(b["id"])

        if read_records:
            await db.upsert_read_progress_batch(read_records)
            asyncio.create_task(_sync_series_books_read_to_grimmory(_effective_user_token(user), read_books, now_str))

        if unread_ids:
            await db.delete_read_progress_batch(user.user_id, unread_ids)
            await db.delete_r2_progression_batch(user.user_id, unread_ids)
            asyncio.create_task(_reset_book_progress_on_grimmory(unread_ids, _effective_user_token(user), user.username))

        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # ---------------- Readium (R2) Progression Endpoints ----------------

    @router.get("/api/v1/books/{book_id}/progression")
    async def get_book_progression(
        book_id: int,
        request: Request,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        """
        Retrieves Readium (R2) progression JSON for a book.
        Returns 200 with stored JSON, or 204 No Content if not found.
        """
        record = await db.get_book_by_id(book_id)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, record.get("library_id"), detail="Book not found")

        prog = await db.get_r2_progression(user.user_id, book_id)
        local_prog = await db.get_book_read_progress(user.user_id, book_id)

        if prog:
            use_stored_r2 = True
            if local_prog:
                r2_modified = str(prog.get("modified") or "")
                r2_loc = prog.get("locator") if isinstance(prog.get("locator"), dict) else prog
                r2_locations = r2_loc.get("locations") if isinstance(r2_loc.get("locations"), dict) else {}
                r2_pos = r2_locations.get("position") or r2_locations.get("page") or prog.get("page")
                local_date = str(local_prog.get("read_date") or "")
                local_page = int(local_prog.get("page") or 1)
                if local_date and r2_modified and local_date > r2_modified and r2_pos != local_page:
                    use_stored_r2 = False
            if use_stored_r2:
                logger.info(f"get_book_progression book={book_id} user={user.username} -> stored R2")
                return Response(
                    content=json.dumps(prog),
                    media_type="application/json",
                    status_code=status.HTTP_200_OK,
                )

        if local_prog:
            known_page_count = await _resolve_book_page_count(book_id, record)
            page = max(1, int(local_prog.get("page") or 1))
            is_completed = bool(local_prog.get("completed"))
            if is_completed:
                total_prog = 1.0
            elif known_page_count > 1:
                total_prog = min(1.0, max(0.0, page / known_page_count))
            else:
                total_prog = 0.0
            modified = local_prog.get("read_date") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            base_url = str(request.base_url).rstrip("/")
            synthesized = {
                "modified": modified,
                "device": {"id": "grimmory-proxy", "name": "grimmory-proxy"},
                "locator": {
                    "href": f"{base_url}/api/v1/books/{book_id}/pages/{page}",
                    "type": "image/jpeg",
                    "locations": {
                        "progression": total_prog,
                        "totalProgression": total_prog,
                        "position": page,
                    },
                },
            }
            logger.info(f"get_book_progression book={book_id} user={user.username} -> synthesized page={page}")
            return Response(
                content=json.dumps(synthesized),
                media_type="application/json",
                status_code=status.HTTP_200_OK,
            )

        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.put("/api/v1/books/{book_id}/progression", status_code=status.HTTP_204_NO_CONTENT)
    async def update_book_progression(
        book_id: int,
        payload: Dict[str, Any] = Body(...),
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        """
        Saves Readium (R2) progression JSON from reader applications (Komic, etc.)
        and synchronizes progress back to Grimmory.
        """
        record = await db.get_book_by_id(book_id)
        if not record:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
        require_library_access(user, record.get("library_id"), detail="Book not found")

        known_page_count = await _resolve_book_page_count(book_id, record)
        page_count = known_page_count if known_page_count > 0 else 1

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Extract Readium locator information
        locator = payload.get("locator") if isinstance(payload.get("locator"), dict) else payload
        locations = locator.get("locations") if isinstance(locator.get("locations"), dict) else {}

        href = locator.get("href")
        cfi = locations.get("cfi") or (locations.get("fragment") if isinstance(locations.get("fragment"), str) else None)

        # Determine progression percentage and page position
        total_prog = locations.get("totalProgression")
        prog_val = locations.get("progression") if total_prog is None else total_prog
        if prog_val is None:
            prog_val = payload.get("progression")

        if prog_val is not None:
            try:
                prog_f = float(prog_val)
                percentage = min(100.0, max(0.0, (prog_f * 100.0) if prog_f <= 1.0 else prog_f))
            except (ValueError, TypeError):
                percentage = 0.0
        else:
            percentage = 0.0

        pos_val = locations.get("position") or locations.get("page") or payload.get("page")
        if pos_val is not None:
            try:
                page_num = max(1, int(pos_val))
                if percentage == 0.0 and page_count > 1:
                    percentage = min(100.0, max(0.0, (page_num / page_count) * 100.0))
            except (ValueError, TypeError):
                page_num = max(1, min(page_count, round((percentage / 100.0) * page_count))) if page_count > 1 else 1
        elif prog_val is not None:
            page_num = max(1, min(page_count, round((percentage / 100.0) * page_count))) if page_count > 1 else 1
        else:
            page_num = 1

        is_explicit_completed = bool(payload.get("completed")) or bool(locations.get("completed"))
        if is_explicit_completed:
            completed = True
        elif page_count > 1:
            completed = percentage >= 95.0 or page_num >= page_count
        else:
            completed = percentage >= 95.0 and prog_val is not None

        if completed:
            percentage = 100.0
            page_num = page_count if page_count > 1 else page_num

        modified = payload.get("modified") or now_str
        payload["modified"] = modified

        # 1. Store R2 progression JSON for seamless round-trip
        await db.upsert_r2_progression(
            user_id=user.user_id,
            book_id=book_id,
            progression_json=json.dumps(payload),
        )

        # 2. Store in local read_progress table for home screens / on-deck
        await db.upsert_read_progress(
            user_id=user.user_id,
            book_id=book_id,
            page=page_num,
            completed=completed,
            read_date=modified,
        )

        # 3. Synchronize to Grimmory backend
        req = build_grimmory_progress_request(
            book_id=book_id,
            page=page_num,
            percentage=percentage,
            completed=completed,
            timestamp=modified,
            href=href,
            cfi=cfi,
        )
        asyncio.create_task(
            _sync_book_progress_to_grimmory(
                req,
                book_id,
                completed,
                _effective_user_token(user),
                user.username,
                koreader_sync=(record, page_num, page_count, percentage),
            )
        )
        await asyncio.sleep(0)

        reading_session_tracker.record_activity(
            user_id=user.user_id,
            username=user.username,
            token=user.token,
            book_id=book_id,
            book_type=(record.get("book_type") if record else None) or "CBX",
            progress=percentage,
            completed=completed,
        )

        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.delete("/api/v1/books/{book_id}/progression", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_book_progression(
        book_id: int,
        user: UserSession = Depends(AuthService.require_user),
    ) -> Response:
        if not user.is_admin and user.assigned_library_ids:
            record = await db.get_book_by_id(book_id)
            if record:
                require_library_access(user, record.get("library_id"), detail="Book not found")
        await _clear_book_progress(user, book_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
