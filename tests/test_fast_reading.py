"""Tests for fast manga reading optimizations: token single-flight, media pool, uncompressed/small caching, and prefetch coalescing."""

import asyncio
from datetime import datetime, timedelta, timezone
import io
from unittest.mock import AsyncMock

import httpx
from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest

from app.clients.grimmory import GrimmoryClient, grimmory_client
from app.config import settings
from app.main import app, db
from app.models.grimmory import GrimmoryLoginResponse, GrimmoryPermissions, GrimmoryUser
from app.models.internal import UserSession
from app.routers import komga_books
from app.services import auth as auth_module
from app.services.auth import AuthService
from app.services.image_compressor import image_compressor


def _make_jpeg(width: int = 80, height: int = 120, color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_no_token_refresh_stampede_on_expired_user_token_and_single_flight_sync(monkeypatch):
    monkeypatch.setattr(settings, "sync_username", "sync_admin")
    monkeypatch.setattr(settings, "sync_password", "secret")

    client = GrimmoryClient(base_url="http://mock-grimmory")
    login_calls = 0

    async def _fake_login(username, password, timeout=15.0):
        nonlocal login_calls
        login_calls += 1
        await asyncio.sleep(0.03)
        return GrimmoryLoginResponse(accessToken=f"fresh_sync_{login_calls}", expires=7200)

    client.login = AsyncMock(side_effect=_fake_login)
    # Start with a valid cached sync token
    client._sync_token = "cached_sync_ok"
    client._sync_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

    req = httpx.Request("GET", "http://mock-grimmory/api/v1/books/1")
    resp_401 = httpx.Response(401, request=req)
    resp_200 = httpx.Response(200, content=b"page_bytes", request=req)

    async def _fake_get(url, headers=None, **kwargs):
        auth_hdr = (headers or {}).get("Authorization", "")
        if auth_hdr == "Bearer expired_user_jwt":
            return resp_401
        if auth_hdr == "Bearer cached_sync_ok":
            return resp_200
        return resp_401

    mock_http = AsyncMock()
    mock_http.get = AsyncMock(side_effect=_fake_get)
    client._http_client = mock_http

    # 1. Five concurrent retry_always=True requests with an expired user JWT reuse cached _sync_token (0 logins)
    results = await asyncio.gather(
        *[client._request_with_auth("GET", "/api/v1/books/1", token="expired_user_jwt", retry_always=True) for _ in range(5)]
    )
    assert all(r[0].status_code == 200 and r[1] == "cached_sync_ok" for r in results)
    assert login_calls == 0

    # 2. Five concurrent 401s on the SAME expired _sync_token perform exactly ONE forced login (single-flight)
    async def _fake_get_sync_expired(url, headers=None, **kwargs):
        auth_hdr = (headers or {}).get("Authorization", "")
        if auth_hdr == "Bearer cached_sync_ok":
            return resp_401
        if auth_hdr == "Bearer fresh_sync_1":
            return resp_200
        return resp_401

    mock_http.get = AsyncMock(side_effect=_fake_get_sync_expired)

    results2 = await asyncio.gather(
        *[client._request_with_auth("GET", "/api/v1/books/1", token=None) for _ in range(5)]
    )
    assert all(r[0].status_code == 200 and r[1] == "fresh_sync_1" for r in results2)
    assert login_calls == 1

    await client.close()


@pytest.mark.asyncio
async def test_basic_auth_single_flight_deduplicates_concurrent_logins(monkeypatch):
    username = "singleflight_reader"
    password = "pw-singleflight"
    cache_key = AuthService._credential_key(username, password)
    auth_module._credential_tokens.pop(cache_key, None)

    login_calls = 0

    async def _fake_login(u, p, timeout=15.0):
        nonlocal login_calls
        login_calls += 1
        await asyncio.sleep(0.05)
        return GrimmoryLoginResponse(accessToken="tok_sf_1", expires=3600)

    async def _fake_me(tok, timeout=15.0):
        return GrimmoryUser(
            id=9901,
            username=username,
            name="SF Reader",
            permissions=GrimmoryPermissions(admin=False),
            assignedLibraries=[1],
        )

    monkeypatch.setattr(grimmory_client, "login", _fake_login)
    monkeypatch.setattr(grimmory_client, "get_current_user", _fake_me)
    monkeypatch.setattr(auth_module.user_sync_service, "save_user_data", AsyncMock())
    monkeypatch.setattr(auth_module.user_sync_service, "trigger_background_sync", lambda s: None)

    try:
        sessions = await asyncio.gather(
            *[AuthService.authenticate_credentials(username, password, client_ip="127.0.0.1") for _ in range(5)]
        )
        assert login_calls == 1
        assert all(s.token == "tok_sf_1" and s.user_id == 9901 for s in sessions)
    finally:
        auth_module._credential_tokens.pop(cache_key, None)
        auth_module._active_sessions.pop("tok_sf_1", None)


@pytest.mark.asyncio
async def test_uncompressed_mode_caches_and_prefetches_pages_in_ram(monkeypatch):
    await db.connect()
    image_compressor.clear_cache()
    komga_books._book_meta_cache.clear()

    orig_enabled = settings.image_compression_enabled
    orig_prefetch = settings.image_prefetch_pages
    orig_cache_type = settings.image_cache_type

    settings.image_compression_enabled = False
    settings.image_prefetch_pages = 2
    settings.image_cache_type = "memory"

    img_bytes = _make_jpeg()
    fetched = []

    async def _fake_stream(b_id, p_num, token=None):
        fetched.append(p_num)
        return img_bytes

    monkeypatch.setattr(grimmory_client, "stream_page_image", _fake_stream)
    monkeypatch.setattr(grimmory_client, "update_read_progress", AsyncMock(return_value=True))
    monkeypatch.setattr(grimmory_client, "update_read_status", AsyncMock(return_value=True))

    user = UserSession(
        user_id=9910,
        username="raw_cache_user",
        token="tok_raw_cache",
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    AuthService.cache_session(user)
    headers = {"Authorization": f"Bearer {user.token}"}

    try:
        await db.upsert_libraries([{"id": 99, "name": "RawLib", "paths": []}])
        await db.upsert_series_batch([{"id": "99-s", "library_id": 99, "name": "Raw Series", "slug": "raw-99", "books_count": 1}])
        await db.upsert_books_batch([{"id": 9901, "series_id": "99-s", "library_id": 99, "name": "Raw Vol 1", "number": 1.0, "page_count": 5}])

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r1 = await client.get("/api/v1/books/9901/pages/1", headers=headers)
            assert r1.status_code == 200
            assert r1.content == img_bytes

            if image_compressor._prefetch_tasks:
                await asyncio.gather(*list(image_compressor._prefetch_tasks), return_exceptions=True)

            assert sorted(set(fetched)) == [1, 2, 3]

            # Page 2 (prefetched) AND page 1 (raw-cached) must serve from RAM with 0 upstream calls
            fetched.clear()
            r2 = await client.get("/api/v1/books/9901/pages/2", headers=headers)
            r1_again = await client.get("/api/v1/books/9901/pages/1", headers=headers)
            assert r2.status_code == 200 and r2.content == img_bytes
            assert r1_again.status_code == 200 and r1_again.content == img_bytes
            assert 1 not in fetched and 2 not in fetched
    finally:
        image_compressor.clear_cache()
        komga_books._book_meta_cache.clear()
        settings.image_compression_enabled = orig_enabled
        settings.image_prefetch_pages = orig_prefetch
        settings.image_cache_type = orig_cache_type
        auth_module._active_sessions.pop(user.token, None)
        async with db.write_db() as wdb:
            await wdb.execute("DELETE FROM books WHERE id = 9901")
            await wdb.execute("DELETE FROM series WHERE id = '99-s'")
            await wdb.execute("DELETE FROM libraries WHERE id = 99")
            await wdb.commit()


@pytest.mark.asyncio
async def test_small_page_below_min_size_is_cached_when_compression_enabled(monkeypatch):
    image_compressor.clear_cache()
    orig_enabled = settings.image_compression_enabled
    orig_min = settings.image_compression_min_size_kb
    orig_cache_type = settings.image_cache_type
    orig_fmt = settings.image_compression_format

    settings.image_compression_enabled = True
    settings.image_compression_format = "webp"
    settings.image_compression_min_size_kb = 500  # much larger than test JPEG
    settings.image_cache_type = "memory"

    try:
        small_img = _make_jpeg(60, 80, color="green")
        assert len(small_img) < 500 * 1024

        calls = 0

        async def _fake_fetcher(b_id, p_num, token=None):
            nonlocal calls
            calls += 1
            return small_img

        res1 = await image_compressor.fetch_or_get_page(9902, 1, token="t", fetcher=_fake_fetcher)
        res2 = await image_compressor.fetch_or_get_page(9902, 1, token="t", fetcher=_fake_fetcher)
        assert res1 == (small_img, "image/jpeg")
        assert res2 == (small_img, "image/jpeg")
        assert calls == 1
    finally:
        image_compressor.clear_cache()
        settings.image_compression_enabled = orig_enabled
        settings.image_compression_format = orig_fmt
        settings.image_compression_min_size_kb = orig_min
        settings.image_cache_type = orig_cache_type


@pytest.mark.asyncio
async def test_foreground_request_coalesces_with_inflight_prefetch(monkeypatch):
    image_compressor.clear_cache()
    orig_enabled = settings.image_compression_enabled
    orig_prefetch = settings.image_prefetch_pages
    orig_cache_type = settings.image_cache_type

    settings.image_compression_enabled = False
    settings.image_prefetch_pages = 1
    settings.image_cache_type = "memory"

    img_page_2 = _make_jpeg(50, 70, color="yellow")
    started_p2 = asyncio.Event()
    release_p2 = asyncio.Event()
    calls_by_page = {}

    async def _slow_stream(b_id, p_num, token=None):
        calls_by_page[p_num] = calls_by_page.get(p_num, 0) + 1
        if p_num == 2:
            started_p2.set()
            await release_p2.wait()
        return img_page_2

    monkeypatch.setattr(grimmory_client, "stream_page_image", _slow_stream)

    try:
        image_compressor.schedule_prefetch(book_id=9903, current_page=1, page_count=5, token="t")
        await asyncio.wait_for(started_p2.wait(), timeout=1.0)

        # Foreground swipe to page 2 while prefetch is still in flight
        fg_task = asyncio.create_task(image_compressor.fetch_or_get_page(9903, 2, token="t"))
        await asyncio.sleep(0.03)
        release_p2.set()

        res = await asyncio.wait_for(fg_task, timeout=1.0)
        assert res == (img_page_2, "image/jpeg")
        assert calls_by_page[2] == 1
    finally:
        image_compressor.clear_cache()
        settings.image_compression_enabled = orig_enabled
        settings.image_prefetch_pages = orig_prefetch
        settings.image_cache_type = orig_cache_type


@pytest.mark.asyncio
async def test_api_key_uses_readonly_cache_and_invalidates_immediately_on_delete(monkeypatch):
    await db.connect()
    AuthService.invalidate_api_key_cache()

    user_id = 9920
    await db.upsert_user(user_id=user_id, username="apikey_fast_user", token="tok_ak_u", is_admin=True)
    key_info = await db.create_api_key(user_id=user_id, comment="FastReader")
    raw_key = key_info["key"]
    key_id = key_info["id"]

    db_lookup_calls = 0
    real_get_uid = db.get_user_id_by_api_key

    async def _counting_get_uid(k: str):
        nonlocal db_lookup_calls
        db_lookup_calls += 1
        return await real_get_uid(k)

    monkeypatch.setattr(db, "get_user_id_by_api_key", _counting_get_uid)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r1 = await client.get("/api/v2/users/me", headers={"X-API-Key": raw_key})
            r2 = await client.get("/api/v2/users/me", headers={"X-API-Key": raw_key})
            assert r1.status_code == 200 and r2.status_code == 200
            # Second request served from 60s in-memory API-key cache (0 extra SQLite lookups)
            assert db_lookup_calls == 1

            # Delete key -> must invalidate cache and return 401 immediately
            r_del = await client.delete(
                f"/api/v2/users/me/api-keys/{key_id}",
                headers={"X-API-Key": raw_key},
            )
            assert r_del.status_code == 204
            r_after = await client.get("/api/v2/users/me", headers={"X-API-Key": raw_key})
            assert r_after.status_code == 401
    finally:
        AuthService.invalidate_api_key_cache(user_id)
        async with db.write_db() as wdb:
            await wdb.execute("DELETE FROM api_keys WHERE user_id = ?", (user_id,))
            await wdb.execute("DELETE FROM users WHERE id = ?", (user_id,))
            await wdb.commit()


@pytest.mark.asyncio
async def test_cancelled_prefetch_falls_through_to_foreground_fetch(monkeypatch):
    image_compressor.clear_cache()
    orig_enabled = settings.image_compression_enabled
    orig_prefetch = settings.image_prefetch_pages
    orig_cache_type = settings.image_cache_type

    settings.image_compression_enabled = False
    settings.image_prefetch_pages = 1
    settings.image_cache_type = "memory"

    img_p2 = _make_jpeg(48, 64, color="orange")
    started = asyncio.Event()
    calls = 0

    async def _stream_cancel_once(b_id, p_num, token=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await asyncio.sleep(5.0)
        return img_p2

    monkeypatch.setattr(grimmory_client, "stream_page_image", _stream_cancel_once)

    try:
        image_compressor.schedule_prefetch(book_id=9904, current_page=1, page_count=5, token="t")
        await asyncio.wait_for(started.wait(), timeout=1.0)

        fg_task = asyncio.create_task(image_compressor.fetch_or_get_page(9904, 2, token="t"))
        await asyncio.sleep(0.02)
        # Cancel the in-flight prefetch task while the foreground caller is waiting on it
        for t in list(image_compressor._prefetch_tasks):
            t.cancel()

        res = await asyncio.wait_for(fg_task, timeout=1.0)
        assert res == (img_p2, "image/jpeg")
        assert calls == 2
    finally:
        image_compressor.clear_cache()
        settings.image_compression_enabled = orig_enabled
        settings.image_prefetch_pages = orig_prefetch
        settings.image_cache_type = orig_cache_type


@pytest.mark.asyncio
async def test_single_miss_count_and_oversized_page_does_not_evict_cache():
    from app.services.image_compressor import ImageCompressor, MemoryPageCache

    comp = ImageCompressor()
    comp.memory_cache = MemoryPageCache(max_items=10, max_bytes=1024)
    small = _make_jpeg(20, 20, color="blue")
    assert len(small) <= 1024

    orig_enabled = settings.image_compression_enabled
    orig_cache_type = settings.image_cache_type
    settings.image_compression_enabled = False
    settings.image_cache_type = "memory"

    try:
        # 1. Seed a valid cached entry and confirm an oversized item (> max_bytes) is rejected without eviction
        comp.memory_cache.set("keep_me", b"x" * 200, "image/jpeg")
        comp.memory_cache.set("too_big", b"y" * 1100, "image/jpeg")
        assert comp.memory_cache.has_key("keep_me")
        assert not comp.memory_cache.has_key("too_big")

        # 2. A single cache miss in fetch_or_get_page increments misses exactly once
        misses_before = comp.memory_cache.get_stats()["misses"]

        async def _fake_fetch(b_id, p_num, token=None):
            return small

        res = await comp.fetch_or_get_page(9905, 1, token="t", fetcher=_fake_fetch)
        assert res == (small, "image/jpeg")
        assert comp.memory_cache.get_stats()["misses"] == misses_before + 1
    finally:
        settings.image_compression_enabled = orig_enabled
        settings.image_cache_type = orig_cache_type


@pytest.mark.asyncio
async def test_stream_page_image_retries_transient_503(monkeypatch):
    monkeypatch.setattr(settings, "sync_username", "sync_admin")
    monkeypatch.setattr(settings, "sync_password", "secret")

    client = GrimmoryClient(base_url="http://mock-grimmory")
    client._sync_token = "valid_tok"
    client._sync_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

    req = httpx.Request("GET", "http://mock-grimmory/api/v1/media/book/1/cbx/pages/2")
    resp_503 = httpx.Response(503, headers={"Retry-After": "0"}, request=req)
    resp_200 = httpx.Response(200, content=b"recovered_page", request=req)

    mock_media = AsyncMock()
    mock_media.get = AsyncMock(side_effect=[resp_503, resp_200])
    client._media_http_client = mock_media

    try:
        data = await client.stream_page_image(1, 2, token="old_user_tok")
        assert data == b"recovered_page"
        assert mock_media.get.call_count == 2
    finally:
        await client.close()
