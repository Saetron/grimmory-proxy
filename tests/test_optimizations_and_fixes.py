import asyncio
import io
import zipfile
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from PIL import Image

from app.config import settings
from app.database import Database
from app.models.internal import UserSession
from app.routers.komga_auth import _set_session_cookies
from app.routers.komga_books import get_books_router
from app.routers.komga_collections import get_collections_router
from app.routers.komga_progress import get_progress_router
from app.routers.komga_series import get_series_router
from app.routers.koreader import get_koreader_router
from app.services.auth import AuthService
from app.services.cache import memory_cache
from app.services.metadata_providers.base import BaseMetadataProvider, clean_isbn
from app.services.page_calculator import PageCalculator


def _make_user(user_id: int, username: str, assigned_library_ids=None, is_admin: bool = False) -> UserSession:
    return UserSession(
        user_id=user_id,
        username=username,
        token=f"tok-{username}",
        is_admin=is_admin,
        assigned_library_ids=list(assigned_library_ids or []),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def _make_jpeg_bytes(size=(400, 600)) -> bytes:
    img = Image.new("RGB", size, color=(20, 80, 140))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_database_pool_shrink_memory_concurrency_and_path_switch(tmp_path):
    db1 = tmp_path / "pool1.db"
    db2 = tmp_path / "pool2.db"
    db = Database(str(db1))
    db.enable_pool(max_size=2)
    await db.connect()

    async def _query():
        async with db.get_db() as conn:
            cur = await conn.execute("SELECT 1")
            row = await cur.fetchone()
            assert row[0] == 1

    # Seed pool connections and run shrink_memory concurrently with queries
    await asyncio.gather(_query(), _query())
    await asyncio.gather(db.shrink_pool_memory(), _query(), _query(), db.shrink_pool_memory())
    assert db.get_pool_stats()["idle"] <= 2

    # Switching db_path on the same loop should close stale connections cleanly
    db.db_path = str(db2)
    await _query()
    assert db._pool_db_path == str(db2)
    await db.close()


@pytest.mark.asyncio
async def test_series_ids_filter_and_batch_favorites_count(tmp_path):
    db = Database(str(tmp_path / "series_batch.db"))
    await db.connect()
    await db.upsert_libraries([
        {"id": 1, "name": "Manga", "paths": []},
        {"id": 2, "name": "Novels", "paths": []},
    ])
    await db.upsert_series_batch([
        {"id": "1-s1", "library_id": 1, "name": "Alpha", "slug": "alpha", "books_count": 2},
        {"id": "1-s2", "library_id": 1, "name": "Beta", "slug": "beta", "books_count": 1},
        {"id": "2-s3", "library_id": 2, "name": "Gamma", "slug": "gamma", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {"id": 10, "series_id": "1-s1", "library_id": 1, "name": "Alpha 1", "number": 1.0, "book_type": "CBZ"},
        {"id": 11, "series_id": "1-s1", "library_id": 1, "name": "Alpha 2", "number": 2.0, "book_type": "CBZ"},
        {"id": 20, "series_id": "1-s2", "library_id": 1, "name": "Beta 1", "number": 1.0, "book_type": "CBZ"},
        {"id": 30, "series_id": "2-s3", "library_id": 2, "name": "Gamma 1", "number": 1.0, "book_type": "EPUB"},
    ])

    counts = await db.count_books_by_series_for_book_ids([10, 11, 30, 999])
    assert counts == {"1-s1": 2, "2-s3": 1}
    assert await db.count_books_by_series_for_book_ids([]) == {}

    restricted = _make_user(7, "reader", assigned_library_ids=[1])
    app = FastAPI()
    app.include_router(get_series_router(db))
    app.include_router(get_collections_router(db))
    app.dependency_overrides[AuthService.require_user] = lambda: restricted

    with TestClient(app) as client:
        r_get = client.get("/api/v1/series?series_id=1-s2")
        assert r_get.status_code == 200
        assert [s["id"] for s in r_get.json()["content"]] == ["1-s2"]

        r_post = client.post(
            "/api/v1/series/list",
            json={"condition": {"allOf": [{"seriesId": {"operator": "is", "value": "series-1-s1"}}]}},
        )
        assert r_post.status_code == 200
        assert [s["id"] for s in r_post.json()["content"]] == ["1-s1"]

        with patch("app.routers.komga_collections.grimmory_client.get_user_favorite_book_ids", new=AsyncMock(return_value=[10, 11])):
            r_coll = client.get("/api/v1/collections/favorites-7/series")
            assert r_coll.status_code == 200
            items = r_coll.json()["content"]
            assert len(items) == 1
            assert items[0]["booksCount"] == 2

    await db.close()


@pytest.mark.asyncio
async def test_library_isolation_across_progress_thumbnails_and_koreader(tmp_path):
    db = Database(str(tmp_path / "isolation.db"))
    await db.connect()
    await db.upsert_libraries([
        {"id": 1, "name": "Allowed", "paths": []},
        {"id": 2, "name": "Secret", "paths": []},
    ])
    await db.upsert_series_batch([
        {"id": "2-secret", "library_id": 2, "name": "Secret Series", "slug": "secret-series", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 99,
            "series_id": "2-secret",
            "library_id": 2,
            "name": "Secret Vol 1",
            "number": 1.0,
            "book_type": "CBZ",
            "page_count": 10,
            "koreader_hash": "deadbeef1234",
        },
    ])

    restricted = _make_user(2, "limited", assigned_library_ids=[1])
    app = FastAPI()
    app.include_router(get_series_router(db))
    app.include_router(get_books_router(db, PageCalculator(db)))
    app.include_router(get_progress_router(db))
    app.include_router(get_koreader_router(db))
    app.dependency_overrides[AuthService.require_user] = lambda: restricted

    with TestClient(app) as client:
        assert client.get("/api/v1/series/2-secret/thumbnail").status_code == 404
        assert client.get("/api/v1/books/99/thumbnail").status_code == 404
        assert client.get("/api/v1/books/99/pages").status_code == 404
        assert client.get("/api/v1/books/99/pages/1").status_code == 404
        assert client.get("/api/v1/books/99/pages/1/thumbnail").status_code == 404
        assert client.get("/api/v1/books/99/manifest").status_code == 404
        assert client.get("/api/v1/books/99/read-progress").status_code == 404
        assert client.patch("/api/v1/books/99/read-progress", json={"page": 2}).status_code == 404
        assert client.delete("/api/v1/books/99/read-progress").status_code == 404
        assert client.post("/api/v1/series/2-secret/read-progress", json={"completed": True}).status_code == 404
        assert client.delete("/api/v1/series/2-secret/read-progress").status_code == 404
        assert client.get("/api/v2/series/2-secret/read-progress/tachiyomi").status_code == 404
        assert client.put("/api/v2/series/2-secret/read-progress/tachiyomi", json={"lastBookNumberSortRead": 1}).status_code == 404
        assert client.get("/api/v1/books/99/progression").status_code == 404
        assert client.put("/api/v1/books/99/progression", json={"progression": 0.5}).status_code == 404
        assert client.delete("/api/v1/books/99/progression").status_code == 404
        assert client.get("/koreader/syncs/progress/deadbeef1234").status_code == 404
        assert client.put("/koreader/syncs/progress", json={"document": "deadbeef1234", "percentage": 0.5}).status_code == 404

    await db.close()


@pytest.mark.asyncio
async def test_download_series_file_streams_valid_zip(tmp_path):
    db = Database(str(tmp_path / "zip.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Manga", "paths": []}])
    await db.upsert_series_batch([{"id": "1-z", "library_id": 1, "name": "Zip Series", "slug": "zip-series", "books_count": 2}])
    await db.upsert_books_batch([
        {"id": 1, "series_id": "1-z", "library_id": 1, "name": "Vol 1", "number": 1.0, "book_type": "CBZ"},
        {"id": 2, "series_id": "1-z", "library_id": 1, "name": "Vol 2", "number": 2.0, "book_type": "EPUB"},
    ])

    class _FakeStreamResp:
        def __init__(self, payload: bytes):
            self._payload = payload
            self.closed = False

        async def aiter_bytes(self, chunk_size: int = 65536):
            yield self._payload[:4]
            yield self._payload[4:]

        async def aclose(self):
            self.closed = True

    resps = {1: _FakeStreamResp(b"cbz-data-1"), 2: _FakeStreamResp(b"epub-data-2")}
    admin = _make_user(1, "admin", is_admin=True)
    app = FastAPI()
    app.include_router(get_series_router(db))
    app.dependency_overrides[AuthService.require_user] = lambda: admin

    async def _fake_stream(book_id: int, token=None):
        return resps[book_id]

    with patch("app.routers.komga_series.grimmory_client.download_book_stream", side_effect=_fake_stream):
        with TestClient(app) as client:
            r = client.get("/api/v1/series/1-z/file")
            assert r.status_code == 200
            assert r.headers["content-type"] == "application/zip"
            with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                assert zf.namelist() == ["001 - Vol 1.cbz", "002 - Vol 2.epub"]
                assert zf.read("001 - Vol 1.cbz") == b"cbz-data-1"
                assert zf.read("002 - Vol 2.epub") == b"epub-data-2"

    assert all(resp.closed for resp in resps.values())
    await db.close()


@pytest.mark.asyncio
async def test_epub_bytes_cache_and_page_thumbnail_thread_offload(tmp_path):
    db = Database(str(tmp_path / "epub_thumb.db"))
    await db.connect()
    await memory_cache.clear()
    await db.upsert_libraries([{"id": 1, "name": "Books", "paths": []}])
    await db.upsert_series_batch([{"id": "1-e", "library_id": 1, "name": "Epub Series", "slug": "epub-s", "books_count": 1}])
    await db.upsert_books_batch([
        {"id": 42, "series_id": "1-e", "library_id": 1, "name": "Novel 1", "number": 1.0, "book_type": "EPUB", "page_count": 5},
    ])

    epub_buf = io.BytesIO()
    with zipfile.ZipFile(epub_buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
            '<manifest><item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="ch1"/></spine></package>',
        )
        zf.writestr("OEBPS/ch1.xhtml", "<html><body>Hello</body></html>")
    epub_bytes = epub_buf.getvalue()

    admin = _make_user(1, "admin", is_admin=True)
    app = FastAPI()
    app.include_router(get_books_router(db, PageCalculator(db)))
    app.dependency_overrides[AuthService.require_user] = lambda: admin

    mock_dl = AsyncMock(return_value=epub_bytes)
    with patch("app.routers.komga_books.grimmory_client.download_book_bytes", new=mock_dl), patch(
        "app.routers.komga_books.grimmory_client.stream_page_image",
        new=AsyncMock(return_value=_make_jpeg_bytes()),
    ):
        with TestClient(app) as client:
            r1 = client.get("/api/v1/books/42/manifest/epub")
            assert r1.status_code == 200
            r2 = client.get("/api/v1/books/42/resource/OEBPS/ch1.xhtml")
            assert r2.status_code == 200
            assert b"Hello" in r2.content
            assert mock_dl.await_count == 1

            r_thumb = client.get("/api/v1/books/42/pages/1/thumbnail")
            assert r_thumb.status_code == 200
            assert r_thumb.headers["content-type"] == "image/jpeg"

    await memory_cache.clear()
    await db.close()


def test_komga_session_cookies_respect_cookie_secure(monkeypatch):
    monkeypatch.setattr(settings, "cookie_secure", True)
    resp = Response()
    _set_session_cookies(resp, _make_user(1, "admin", is_admin=True))
    set_cookies = resp.headers.getlist("set-cookie")
    assert len(set_cookies) == 3
    for hdr in set_cookies:
        assert "Secure" in hdr
        assert "HttpOnly" in hdr


def test_base_provider_clean_isbn_and_loop_safe_rate_lock():
    assert clean_isbn("978-4-04-074541-1") == "9784040745411"
    assert clean_isbn("0-306-40615-x") == "030640615X"
    assert clean_isbn("12345") == ""

    class _DummyProvider(BaseMetadataProvider):
        name = "dummy"
        label = "Dummy"

        def supports_url(self, url: str) -> bool:
            return False

        async def search(self, query, target_type="series", volume_number=None, limit=5):
            return []

        async def fetch_by_url(self, url, target_type="series", volume_number=None):
            return None

    p = _DummyProvider()

    async def _grab_lock():
        lock = p._get_rate_lock()
        async with lock:
            return id(lock)

    id1 = asyncio.run(_grab_lock())
    id2 = asyncio.run(_grab_lock())
    assert id1 != id2
