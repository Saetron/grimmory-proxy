import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from app.clients.grimmory import GrimmoryClient, grimmory_client
from app.config import Settings
from app.main import app, db
from app.models.internal import UserSession
from app.routers import komga_books
from app.services import auth as auth_module
from app.services.auth import AuthService
from app.services.cache import MemoryCache
from app.services.image_compressor import MemoryPageCache, image_compressor
from app.services.memory import configure_gc, get_process_rss_mb, release_memory


def test_memory_page_cache_prune_older_than(monkeypatch):
    now = 1000.0
    monkeypatch.setattr("app.services.image_compressor.time.monotonic", lambda: now)

    cache = MemoryPageCache(max_items=10, max_bytes=1024 * 1024)
    cache.set("old_key", b"1234", "image/webp")
    now = 1050.0
    cache.set("fresh_key", b"567890", "image/webp")

    # Access old_key? No, leave old_key idle for 120s and fresh_key idle for 70s
    now = 1120.0
    # Refresh fresh_key so its last_access becomes 1120.0
    assert cache.get("fresh_key") == (b"567890", "image/webp")

    now = 1150.0
    removed = cache.prune_older_than(100.0)
    assert removed == 1
    assert cache.get("old_key") is None
    assert cache.get("fresh_key") == (b"567890", "image/webp")
    assert cache.get_stats()["item_count"] == 1
    assert cache.get_stats()["total_bytes"] == len(b"567890")


@pytest.mark.asyncio
async def test_memory_cache_prune_expired_sync():
    cache = MemoryCache(ttl=60, max_items=10)
    await cache.set("expired_k", "old", custom_ttl=-5)
    await cache.set("live_k", "new", custom_ttl=60)

    removed = cache.prune_expired_sync()
    assert removed == 1
    assert await cache.get("expired_k") is None
    assert await cache.get("live_k") == "new"


def test_auth_prune_stale_state():
    now_dt = datetime.now(timezone.utc)
    expired = UserSession(
        user_id=9001,
        username="expired_u",
        token="tok_exp_gc",
        is_admin=False,
        expires_at=now_dt - timedelta(minutes=5),
    )
    active = UserSession(
        user_id=9002,
        username="active_u",
        token="tok_act_gc",
        is_admin=False,
        expires_at=now_dt + timedelta(hours=1),
    )

    try:
        auth_module._active_sessions[expired.token] = expired
        auth_module._active_sessions[active.token] = active
        auth_module._credential_tokens["cred_exp_gc"] = expired.token
        auth_module._credential_tokens["cred_act_gc"] = active.token
        auth_module._failed_logins["1.2.3.4|stale"] = [time.monotonic() - auth_module._LOGIN_WINDOW_SECONDS - 10]
        auth_module._failed_logins["1.2.3.4|recent"] = [time.monotonic()]
        auth_module._last_user_touch[9001] = time.time() - 7200.0
        auth_module._last_user_touch[9002] = time.time()

        removed = AuthService.prune_stale_state()
        assert removed >= 4
        assert expired.token not in auth_module._active_sessions
        assert active.token in auth_module._active_sessions
        assert "cred_exp_gc" not in auth_module._credential_tokens
        assert "cred_act_gc" in auth_module._credential_tokens
        assert "1.2.3.4|stale" not in auth_module._failed_logins
        assert "1.2.3.4|recent" in auth_module._failed_logins
        assert 9001 not in auth_module._last_user_touch
        assert 9002 in auth_module._last_user_touch
    finally:
        auth_module._active_sessions.pop(expired.token, None)
        auth_module._active_sessions.pop(active.token, None)
        auth_module._credential_tokens.pop("cred_exp_gc", None)
        auth_module._credential_tokens.pop("cred_act_gc", None)
        auth_module._failed_logins.pop("1.2.3.4|stale", None)
        auth_module._failed_logins.pop("1.2.3.4|recent", None)
        auth_module._last_user_touch.pop(9001, None)
        auth_module._last_user_touch.pop(9002, None)


def test_grimmory_client_prune_caches():
    client = GrimmoryClient("http://example.invalid")
    now = time.time()
    client._user_favorites_cache[1] = (now - 60.0, [10, 20])
    client._user_favorites_cache[2] = (now, [30])
    removed = client.prune_caches()
    assert removed == 1
    assert 1 not in client._user_favorites_cache
    assert 2 in client._user_favorites_cache


@pytest.mark.asyncio
async def test_prune_page_progress_locks():
    held_lock = asyncio.Lock()
    await held_lock.acquire()
    free_lock = asyncio.Lock()
    komga_books._page_progress_locks[(9901, 1)] = free_lock
    komga_books._page_progress_locks[(9902, 2)] = held_lock
    try:
        removed = komga_books.prune_page_progress_locks()
        assert removed >= 1
        assert (9901, 1) not in komga_books._page_progress_locks
        assert (9902, 2) in komga_books._page_progress_locks
    finally:
        held_lock.release()
        komga_books._page_progress_locks.pop((9901, 1), None)
        komga_books._page_progress_locks.pop((9902, 2), None)


def test_release_memory_telemetry_and_cache_modes():
    configure_gc()
    rss = get_process_rss_mb()
    assert rss is None or rss > 0

    image_compressor.clear_cache()
    image_compressor.memory_cache.set("gc_test_page", b"payload", "image/webp")

    # With clear_caches=False and large max_image_age_seconds, active page stays
    res_keep = release_memory(clear_caches=False, max_image_age_seconds=3600.0)
    assert isinstance(res_keep["collected"], int)
    assert "rss_before_mb" in res_keep and "rss_after_mb" in res_keep
    assert "pruned" in res_keep
    assert image_compressor.memory_cache.get("gc_test_page") is not None

    # With clear_caches=True, image cache is cleared
    res_clear = release_memory(clear_caches=True)
    assert res_clear["pruned"]["image_pages"] >= 1
    assert image_compressor.memory_cache.get("gc_test_page") is None


@pytest.mark.asyncio
async def test_download_book_file_closes_upstream_stream(monkeypatch):
    await db.connect()
    closed = False

    class _FakeStreamResp:
        headers = {
            "Content-Type": "application/epub+zip",
            "Content-Disposition": 'attachment; filename="test.epub"',
        }

        async def aiter_bytes(self):
            yield b"chunk1"
            yield b"chunk2"

        async def aclose(self):
            nonlocal closed
            closed = True

    async def _fake_get_book(book_id, user_id=None):
        return {"id": book_id, "library_id": 1, "name": "Test Book"}

    async def _fake_stream(book_id, token=None):
        return _FakeStreamResp()

    monkeypatch.setattr(db, "get_book_by_id", _fake_get_book)
    monkeypatch.setattr(grimmory_client, "download_book_stream", _fake_stream)

    user = UserSession(
        user_id=9050,
        username="stream_closer",
        token="tok_stream_closer",
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    AuthService.cache_session(user)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/v1/books/123/file", headers={"Authorization": "Bearer tok_stream_closer"})
            assert resp.status_code == 200
            assert resp.content == b"chunk1chunk2"
            assert closed is True
    finally:
        auth_module._active_sessions.pop(user.token, None)


def test_memory_gc_interval_setting_default_and_clamp(tmp_path, monkeypatch):
    cfg = tmp_path / "gc_cfg.json"
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    s = Settings()
    assert s.memory_gc_interval_minutes == 15

    s.save_config_file({"memory_gc_interval_minutes": -10})
    assert s.memory_gc_interval_minutes == 0

    s.save_config_file({"memory_gc_interval_minutes": 30})
    assert s.memory_gc_interval_minutes == 30


@pytest.mark.asyncio
async def test_iter_json_array_response_chunked_and_empty():
    import json
    from app.clients.grimmory import _iter_json_array_response

    class _FakeStreamingResponse:
        def __init__(self, payload: bytes, step: int = 7):
            self._payload = payload
            self._step = step
            self.closed = False

        async def aiter_text(self, chunk_size: int = 65536):
            text = self._payload.decode("utf-8")
            for i in range(0, len(text), self._step):
                yield text[i : i + self._step]

        async def aclose(self):
            self.closed = True

    items = [
        {"id": 1, "title": "Café [Vol. 1] \"Test\"", "nested": {"arr": [1, 2, 3]}},
        {"id": 2, "title": "日本語タイトル", "empty": {}},
    ]
    raw = json.dumps(items, ensure_ascii=False).encode("utf-8")
    resp = _FakeStreamingResponse(raw, step=7)
    got = [x async for x in _iter_json_array_response(resp, chunk_size=7)]
    assert got == items
    assert resp.closed is True

    empty_resp = _FakeStreamingResponse(b"   []  ", step=3)
    got_empty = [x async for x in _iter_json_array_response(empty_resp, chunk_size=3)]
    assert got_empty == []
    assert empty_resp.closed is True

    blank_resp = _FakeStreamingResponse(b"   ", step=2)
    got_blank = [x async for x in _iter_json_array_response(blank_resp, chunk_size=2)]
    assert got_blank == []
    assert blank_resp.closed is True


@pytest.mark.asyncio
async def test_grimmory_client_iter_books_and_401_retry(monkeypatch):
    import json
    import httpx
    from app.models.grimmory import GrimmoryLoginResponse

    requests_seen = []

    class _FakeStreamResp:
        def __init__(self, status_code: int, payload: str = ""):
            self.status_code = status_code
            self._payload = payload
            self.closed = False

        async def aiter_text(self, chunk_size: int = 65536):
            if self._payload:
                for i in range(0, len(self._payload), 11):
                    yield self._payload[i : i + 11]

        async def aclose(self):
            self.closed = True

        def raise_for_status(self):
            if self.status_code >= 400:
                req = httpx.Request("GET", "http://example.invalid/api/v1/books")
                resp = httpx.Response(self.status_code, request=req)
                raise httpx.HTTPStatusError("err", request=req, response=resp)

    client = GrimmoryClient("http://example.invalid")
    client._sync_token = "old_tok"
    client._sync_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

    responses = [
        _FakeStreamResp(401),
        _FakeStreamResp(200, json.dumps([{"id": 10}, {"id": 11}])),
        _FakeStreamResp(200, json.dumps([{"id": 20}])),
    ]

    async def _fake_send(req, stream=False):
        assert stream is True
        requests_seen.append((str(req.url.path), req.headers.get("Authorization")))
        return responses.pop(0)

    async def _fake_login(username, password, timeout=15.0):
        return GrimmoryLoginResponse(accessToken="new_tok", expires=7200)

    monkeypatch.setattr(client._http_client, "send", _fake_send)
    monkeypatch.setattr(client, "login", _fake_login)
    from app.config import settings
    monkeypatch.setattr(settings, "sync_username", "sync_u")
    monkeypatch.setattr(settings, "sync_password", "sync_p")

    all_items = [b async for b in client.iter_all_books()]
    assert all_items == [{"id": 10}, {"id": 11}]
    assert requests_seen[0] == ("/api/v1/books", "Bearer old_tok")
    assert requests_seen[1] == ("/api/v1/books", "Bearer new_tok")

    lib_items = [b async for b in client.iter_library_books(5)]
    assert lib_items == [{"id": 20}]
    assert requests_seen[2] == ("/api/v1/libraries/5/book", "Bearer new_tok")
    await client.close()


@pytest.mark.asyncio
async def test_user_sync_uses_streaming_when_unpatched_and_fallback_when_mocked(tmp_path):
    from unittest.mock import AsyncMock, patch
    from app.database import Database
    from app.services.user_sync import UserSyncService

    test_db = Database(str(tmp_path / "usync_stream.db"))
    await test_db.connect()
    svc = UserSyncService(test_db)
    admin_user = UserSession(
        user_id=1,
        username="admin",
        is_admin=True,
        token="tok",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    streamed = [{"id": 501, "readStatus": "READ", "metadata": {"pageCount": 120}}]

    async def _fake_iter_all(token=None):
        for item in streamed:
            yield item

    with (
        patch("app.services.user_sync.grimmory_client.iter_all_books", new=_fake_iter_all),
        patch("app.services.user_sync.grimmory_client.get_magic_shelves", new=AsyncMock(return_value=[])),
    ):
        count = await svc._sync_grimmory_read_states(admin_user)
    assert count == 1

    get_all_mock = AsyncMock(return_value=[{"id": 502, "readStatus": "READ", "metadata": {"pageCount": 80}}])
    iter_called = False

    async def _fail_if_iter(token=None):
        nonlocal iter_called
        iter_called = True
        if False:
            yield {}

    with (
        patch("app.services.user_sync.grimmory_client.get_all_books", new=get_all_mock),
        patch("app.services.user_sync.grimmory_client.iter_all_books", new=_fail_if_iter),
        patch("app.services.user_sync.grimmory_client.get_magic_shelves", new=AsyncMock(return_value=[])),
    ):
        count2 = await svc._sync_grimmory_read_states(admin_user)
    assert count2 == 1
    assert get_all_mock.await_count == 1
    assert iter_called is False
    await test_db.close()


@pytest.mark.asyncio
async def test_db_shrink_pool_close_idle_and_backup_helpers(tmp_path, monkeypatch):
    import json
    from app.database import Database
    from app.services.metadata_mapping import (
        _mappings_backup_status_cache,
        get_mappings_backup_status,
        save_mappings_file,
    )

    test_db = Database(str(tmp_path / "pool_close.db"))
    test_db.enable_pool(max_size=2)
    await test_db.connect()

    async with test_db.get_db() as conn:
        await (await conn.execute("SELECT 1")).fetchone()
    assert test_db.get_pool_stats()["idle"] == 1
    await test_db.shrink_pool_memory(close_idle=True)
    assert test_db.get_pool_stats()["idle"] == 0

    assert await test_db.has_mapping_backup_rows() is False
    await test_db.upsert_book_provider_mappings([(1, "bookwalker", "https://bookwalker.com/de123/")])
    assert await test_db.has_mapping_backup_rows() is True

    backup_file = tmp_path / "metadata_mappings.json"
    _mappings_backup_status_cache.clear()
    await save_mappings_file(test_db, backup_file)

    read_calls = 0
    orig_json_load = json.load

    def _counting_load(fh):
        nonlocal read_calls
        read_calls += 1
        return orig_json_load(fh)

    monkeypatch.setattr("app.services.metadata_mapping.json.load", _counting_load)
    st1 = get_mappings_backup_status(backup_file)
    st2 = get_mappings_backup_status(backup_file)
    assert st1["exists"] is True and st1["book_provider_mappings_count"] == 1
    assert st2["book_provider_mappings_count"] == 1
    assert read_calls == 1

    # Updating file invalidates mtime/size cache
    await test_db.upsert_book_provider_mappings([(2, "bookwalker", "https://bookwalker.com/de456/")])
    await save_mappings_file(test_db, backup_file)
    st3 = get_mappings_backup_status(backup_file)
    assert st3["book_provider_mappings_count"] == 2
    assert read_calls == 2
    await test_db.close()


def test_memory_breakdown_and_container_stats(tmp_path):
    from app.services.memory import get_container_memory_stats, get_process_memory_breakdown

    status_file = tmp_path / "status"
    status_file.write_text(
        "Name:\tpython\nVmRSS:\t414208 kB\nRssAnon:\t327680 kB\nRssFile:\t86528 kB\nRssShmem:\t0 kB\n",
        encoding="utf-8",
    )
    bd = get_process_memory_breakdown(str(status_file))
    assert bd == {"rss_mb": 404.5, "rss_anon_mb": 320.0, "rss_file_mb": 84.5, "rss_shmem_mb": 0.0}

    cg2 = tmp_path / "cg2"
    cg2.mkdir()
    (cg2 / "memory.current").write_text(str(1500 * 1024 * 1024), encoding="utf-8")
    (cg2 / "memory.stat").write_text(
        f"anon {350 * 1024 * 1024}\nfile {1100 * 1024 * 1024}\n"
        f"active_file {900 * 1024 * 1024}\ninactive_file {200 * 1024 * 1024}\n",
        encoding="utf-8",
    )
    s2 = get_container_memory_stats(cgroup_v2_dir=str(cg2), cgroup_v1_dir=str(tmp_path / "missing"))
    assert s2["docker_usage_mb"] == 1300.0
    assert s2["total_mb"] == 1500.0
    assert s2["file_cache_mb"] == 1100.0
    assert s2["active_file_mb"] == 900.0
    assert s2["inactive_file_mb"] == 200.0
    assert s2["anon_mb"] == 350.0

    cg1 = tmp_path / "cg1"
    cg1.mkdir()
    (cg1 / "memory.usage_in_bytes").write_text(str(1200 * 1024 * 1024), encoding="utf-8")
    (cg1 / "memory.stat").write_text(
        f"total_rss {300 * 1024 * 1024}\ntotal_cache {800 * 1024 * 1024}\n"
        f"total_active_file {600 * 1024 * 1024}\ntotal_inactive_file {200 * 1024 * 1024}\n",
        encoding="utf-8",
    )
    s1 = get_container_memory_stats(cgroup_v2_dir=str(tmp_path / "missing"), cgroup_v1_dir=str(cg1))
    assert s1["docker_usage_mb"] == 1000.0
    assert s1["file_cache_mb"] == 800.0
    assert s1["anon_mb"] == 300.0


def test_hanashi_prune_caches():
    from app.services.metadata_providers.hanashi import HanashiMediaProvider

    prov = HanashiMediaProvider()
    prov._sitemap_cache = [("series", "foo", "https://hanashi.media/series/foo")]
    prov._sitemap_cached_at = time.monotonic() - 3600.0
    assert prov.prune_caches() == 1
    assert prov._sitemap_cache == []
    assert prov.prune_caches() == 0
