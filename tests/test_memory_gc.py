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
