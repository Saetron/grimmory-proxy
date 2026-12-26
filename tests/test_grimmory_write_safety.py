import asyncio
import io
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.clients.grimmory import GrimmoryClient, _is_transient_write_conflict
from app.config import settings
from app.database import Database
from app.models.grimmory import GrimmoryCbxProgress, GrimmoryReadProgressRequest
from app.models.internal import UserSession
from app.routers import komga_books
from app.routers.komga_books import get_books_router
from app.routers.komga_progress import _sync_series_books_read_to_grimmory
from app.services.auth import AuthService
from app.services.metadata_rules import MetadataRuleService
from app.services.page_calculator import PageCalculator


def test_is_transient_write_conflict_classification():
    req = httpx.Request("PUT", "http://grimmory/api/v1/books/1/metadata")

    r_snap = httpx.Response(
        500,
        text="org.hibernate.exception.SnapshotIsolationException: Record has changed since last read in table 'book'",
        request=req,
    )
    ok, reason = _is_transient_write_conflict(resp=r_snap)
    assert ok is True
    assert "DB conflict" in reason

    r_400_lock = httpx.Response(
        400,
        text="Deadlock found when trying to get lock; try restarting transaction",
        request=req,
    )
    assert _is_transient_write_conflict(resp=r_400_lock)[0] is True

    r_409 = httpx.Response(409, text="Conflict", request=req)
    assert _is_transient_write_conflict(resp=r_409)[0] is True

    r_400_bad = httpx.Response(400, text="Invalid ISBN format", request=req)
    assert _is_transient_write_conflict(resp=r_400_bad)[0] is False

    r_404 = httpx.Response(404, text="Book not found", request=req)
    assert _is_transient_write_conflict(resp=r_404)[0] is False

    assert _is_transient_write_conflict(exc=httpx.ReadTimeout("timed out"))[0] is True


@pytest.mark.asyncio
async def test_grimmory_client_serializes_concurrent_writes(monkeypatch):
    monkeypatch.setattr(settings, "grimmory_write_concurrency", 1)
    monkeypatch.setattr(settings, "grimmory_write_delay_ms", 0)

    client = GrimmoryClient("http://grimmory.local")
    in_flight = 0
    max_in_flight = 0

    async def _fake_req(method, url, token=None, retry_always=False, **kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return httpx.Response(200, json={"ok": True}, request=httpx.Request(method, f"http://grimmory.local{url}")), "tok"

    monkeypatch.setattr(client, "_request_with_auth", _fake_req)
    try:
        req1 = GrimmoryReadProgressRequest(
            bookId=1,
            cbxProgress=GrimmoryCbxProgress(page=2, percentage=20.0, lastRead="2026-12-24T00:00:00Z"),
            progressValid=True,
        )
        await asyncio.gather(
            client.update_book_metadata(1, {"title": "A"}, token="tok"),
            client.update_book_metadata(2, {"title": "B"}, token="tok"),
            client.update_read_progress(req1, token="tok"),
            client.update_read_status([1], "READING", token="tok"),
        )
        assert max_in_flight == 1
        assert client.prune_caches() >= 0
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_grimmory_client_retries_snapshot_isolation_and_not_validation_400(monkeypatch):
    monkeypatch.setattr(settings, "grimmory_write_concurrency", 1)
    monkeypatch.setattr(settings, "grimmory_write_delay_ms", 0)

    client = GrimmoryClient("http://grimmory.local")
    req = httpx.Request("PUT", "http://grimmory.local/api/v1/books/7/metadata")
    responses = [
        httpx.Response(
            500,
            text="SnapshotIsolationException: (conn=9) Record has changed since last read in table 'book'",
            request=req,
        ),
        httpx.Response(409, text="Optimistic locking failure", request=req),
        httpx.Response(200, json={"id": 7, "title": "Saved"}, request=req),
    ]
    calls = 0

    async def _fake_req(method, url, token=None, retry_always=False, **kwargs):
        nonlocal calls
        resp = responses[calls]
        calls += 1
        return resp, "tok"

    monkeypatch.setattr(client, "_request_with_auth", _fake_req)
    try:
        res = await client._write_with_retry(
            "PUT", "/api/v1/books/7/metadata", token="tok", book_id=7, max_retries=2, base_delay=0.01
        )
        assert res[0].status_code == 200
        assert calls == 3

        # Plain 400 validation error must NOT retry
        calls = 0
        responses[:] = [httpx.Response(400, text="Invalid pageCount", request=req)]
        resp_bad, _ = await client._write_with_retry(
            "PUT", "/api/v1/books/7/metadata", token="tok", book_id=7, max_retries=2, base_delay=0.01
        )
        assert resp_bad.status_code == 400
        assert calls == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_series_mark_read_runs_progress_before_status_sequentially(monkeypatch):
    events = []

    async def _fake_progress(req, token=None):
        events.append(f"progress-start-{req.bookId}")
        await asyncio.sleep(0.01)
        events.append(f"progress-end-{req.bookId}")
        return True

    async def _fake_status(book_ids, status, token=None):
        events.append(f"status-start-{status}")
        await asyncio.sleep(0.005)
        events.append(f"status-end-{status}")
        return True

    with patch("app.routers.komga_progress.grimmory_client.update_read_progress", side_effect=_fake_progress), \
         patch("app.routers.komga_progress.grimmory_client.update_read_status", side_effect=_fake_status):
        await _sync_series_books_read_to_grimmory(
            "tok",
            [{"id": 10, "page_count": 20}, {"id": 11, "page_count": 30}],
            "2026-12-24T00:00:00Z",
        )

    assert events == [
        "progress-start-10",
        "progress-end-10",
        "progress-start-11",
        "progress-end-11",
        "status-start-READ",
        "status-end-READ",
    ]


@pytest.mark.asyncio
async def test_rapid_page_turns_coalesce_leading_and_trailing_with_immediate_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "grimmory_progress_debounce_ms", 400)
    monkeypatch.setattr(settings, "image_prefetch_pages", 0)

    async def _wait_until(predicate, timeout: float = 2.0, interval: float = 0.01) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() >= deadline:
                raise AssertionError(f"Condition not met within {timeout}s")
            await asyncio.sleep(interval)

    db = Database(str(tmp_path / "coalesce.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Manga", "paths": []}])
    await db.upsert_series_batch([{"id": "1-c", "library_id": 1, "name": "Coalesce Series", "slug": "c", "books_count": 1}])
    await db.upsert_books_batch([
        {"id": 500, "series_id": "1-c", "library_id": 1, "name": "Vol 1", "number": 1.0, "book_type": "CBZ", "page_count": 10},
    ])

    img_buf = io.BytesIO()
    Image.new("RGB", (32, 32), color="blue").save(img_buf, format="JPEG")
    img_bytes = img_buf.getvalue()

    synced_pages = []
    synced_statuses = []

    async def _fake_prog(req, token=None):
        synced_pages.append(req.cbxProgress.page)
        return True

    async def _fake_status(book_ids, status, token=None):
        synced_statuses.append(status)
        return True

    user = UserSession(
        user_id=55,
        username="reader55",
        token="tok55",
        is_admin=True,
        assigned_library_ids=[],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    app = FastAPI()
    app.include_router(get_books_router(db, PageCalculator(db)))
    app.dependency_overrides[AuthService.require_user] = lambda: user

    komga_books._pending_upstream_progress.clear()
    komga_books._upstream_progress_tasks.clear()
    komga_books._upstream_progress_flush_events.clear()

    with patch("app.routers.komga_books.grimmory_client.stream_page_image", new=AsyncMock(return_value=img_bytes)), \
         patch("app.routers.komga_books.grimmory_client.update_read_progress", side_effect=_fake_prog), \
         patch("app.routers.komga_books.grimmory_client.update_read_status", side_effect=_fake_status), \
         patch("app.services.koreader_utils.grimmory_client.update_koreader_progress", new=AsyncMock(return_value=True)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # First page flushes immediately (leading edge)
            assert (await client.get("/api/v1/books/500/pages/1")).status_code == 200
            await _wait_until(lambda: synced_pages == [1])
            assert synced_pages == [1]

            # Rapid turns 2, 3, 4 within debounce window coalesce into trailing sync for page 4
            for p in (2, 3, 4):
                assert (await client.get(f"/api/v1/books/500/pages/{p}")).status_code == 200
            await _wait_until(lambda: len(synced_pages) >= 2)
            await asyncio.sleep(0.05)
            assert synced_pages == [1, 4]

            # Local DB always has the latest page immediately; page 10 (completed) wakes cooldown
            assert (await client.get("/api/v1/books/500/pages/5")).status_code == 200
            await _wait_until(lambda: (55, 500) in komga_books._pending_upstream_progress or len(synced_pages) >= 3)
            assert (await client.get("/api/v1/books/500/pages/10")).status_code == 200
            await _wait_until(
                lambda: bool(synced_pages)
                and synced_pages[-1] == 10
                and bool(synced_statuses)
                and synced_statuses[-1] == "READ"
            )
            assert synced_pages[-1] == 10
            assert synced_statuses[-1] == "READ"

    for task in list(komga_books._upstream_progress_tasks.values()):
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    await db.close()


@pytest.mark.asyncio
async def test_page_calculator_respects_writeback_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "page_calc_writeback_enabled", False)

    db = Database(str(tmp_path / "pc_nowb.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Manga", "paths": []}])
    await db.upsert_series_batch([{"id": "1-p", "library_id": 1, "name": "P", "slug": "p", "books_count": 1}])
    await db.upsert_books_batch([{"id": 77, "series_id": "1-p", "library_id": 1, "name": "B", "number": 1.0, "book_type": "CBZ", "page_count": 0}])

    pc = PageCalculator(db)
    with patch.object(pc, "inspect_book_pages", new=AsyncMock(return_value=(12, []))), \
         patch("app.services.page_calculator.grimmory_client.update_book_metadata", new=AsyncMock()) as mock_wb:
        res = await pc.calculate_and_save_book({"id": 77, "name": "B", "book_type": "CBZ"})
        assert res == "updated"
        assert mock_wb.await_count == 0
        book = await db.get_book_by_id(77)
        assert book["page_count"] == 12

    await db.close()


@pytest.mark.asyncio
async def test_metadata_rules_push_writebacks_honors_write_concurrency(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "grimmory_write_concurrency", 1)

    db = Database(str(tmp_path / "mr_conc.db"))
    await db.connect()
    svc = MetadataRuleService(db)

    in_flight = 0
    max_in_flight = 0

    async def _fake_update(book_id, metadata, token=None, clear_flags=None):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.015)
        in_flight -= 1
        return {"id": book_id, "metadata": metadata}

    items = [
        (1, {"title": "One"}, {}, {"id": 1, "metadata": {"title": "One"}}),
        (2, {"title": "Two"}, {}, {"id": 2, "metadata": {"title": "Two"}}),
        (3, {"title": "Three"}, {}, {"id": 3, "metadata": {"title": "Three"}}),
    ]
    with patch("app.services.metadata_rules.grimmory_client.update_book_metadata", side_effect=_fake_update), \
         patch.object(db, "update_book_upstream_raw_json", new=AsyncMock()):
        written, errs = await svc.push_writebacks(items, token="tok", base_delay=0.0)
        assert written == 3
        assert errs == 0
        assert max_in_flight == 1

    await db.close()
