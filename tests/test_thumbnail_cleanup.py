import hashlib
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.clients.grimmory import grimmory_client
from app.config import Settings, settings
from app.database import Database
from app.main import app, db
from app.models.internal import UserSession
from app.routers import admin_webui
from app.services import auth as auth_module
from app.services.auth import AuthService
from app.services.cache import DiskThumbnailCache, cleanup_stale_thumbnails, thumbnail_cache
from app.services.page_calculator import PageCalculator
from app.services.sync import SyncService


def _set_mtime(path: Path, ts: float) -> None:
    os.utime(path, (ts, ts))


def _make_session(user_id: int, token: str, *, is_admin: bool) -> UserSession:
    return UserSession(
        user_id=user_id,
        username=f"thumb_user_{user_id}",
        token=token,
        is_admin=is_admin,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def test_thumbnail_cache_page_filename_and_traversal_safety(tmp_path):
    cache = DiskThumbnailCache(str(tmp_path / "thumbs"))
    p = cache._get_path("page", "123_4")
    parts = p.name[:-4].split("_")
    assert len(parts) == 3
    assert parts[0] == hashlib.sha256(b"page").hexdigest()
    assert parts[1] == hashlib.sha256(b"123").hexdigest()
    assert parts[2] == hashlib.sha256(b"4").hexdigest()
    assert p.resolve().parent == (tmp_path / "thumbs").resolve()

    for evil in ["../../etc/passwd_1", "1_../../evil", "a/b_c/d", "名前_頁"]:
        evil_path = cache._get_path("page", evil).resolve()
        assert evil_path.parent == (tmp_path / "thumbs").resolve()
        assert evil_path.suffix == ".jpg"


def test_thumbnail_cache_on_read_expiration(tmp_path):
    cache = DiskThumbnailCache(str(tmp_path / "thumbs"), max_age_days=10)
    now = time.time()

    cache.save_thumbnail("book", "1", b"fresh_data")
    fresh_path = cache._get_path("book", "1")
    _set_mtime(fresh_path, now - 2 * 86400)
    assert cache.get_thumbnail("book", "1") == b"fresh_data"
    assert fresh_path.exists()

    cache.save_thumbnail("book", "2", b"stale_data")
    stale_path = cache._get_path("book", "2")
    _set_mtime(stale_path, now - 15 * 86400)
    assert cache.get_thumbnail("book", "2") is None
    assert not stale_path.exists()

    # max_age_days=0 disables expiration
    cache.save_thumbnail("book", "3", b"old_kept")
    old_path = cache._get_path("book", "3")
    _set_mtime(old_path, now - 400 * 86400)
    assert cache.get_thumbnail("book", "3", max_age_days=0) == b"old_kept"
    assert old_path.exists()


def test_thumbnail_cache_prune_stale_orphans_legacy_and_expiry(tmp_path):
    thumbs_dir = tmp_path / "thumbs"
    cache = DiskThumbnailCache(str(thumbs_dir), max_age_days=30)
    now = time.time()

    # Active book, series, page (fresh)
    cache.save_thumbnail("book", "10", b"b10")
    cache.save_thumbnail("series", "1-active", b"s1")
    cache.save_thumbnail("page", "10_1", b"p10_1")

    # Active book but expired by age
    cache.save_thumbnail("book", "11", b"b11_old")
    _set_mtime(cache._get_path("book", "11"), now - 45 * 86400)

    # Orphaned book, series, page
    cache.save_thumbnail("book", "99", b"b99_orphan")
    cache.save_thumbnail("series", "1-deleted", b"s_del")
    cache.save_thumbnail("page", "99_1", b"p99_1")

    # Legacy 2-segment page thumbnail
    legacy_page = thumbs_dir / f"{hashlib.sha256(b'page').hexdigest()}_{hashlib.sha256(b'10_2').hexdigest()}.jpg"
    legacy_page.write_bytes(b"legacy")

    # Unrecognized .jpg and non-.jpg file
    unknown_jpg = thumbs_dir / "mystery.jpg"
    unknown_jpg.write_bytes(b"mystery")
    keep_txt = thumbs_dir / "README.txt"
    keep_txt.write_bytes(b"keep")

    # Dry run does not delete anything
    dry = cache.prune_stale(
        valid_book_ids={10, 11},
        valid_series_ids={"1-active"},
        now=now,
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert dry["orphaned"] == 5
    assert dry["expired"] == 1
    assert dry["removed"] == 6
    assert dry["remaining_count"] == 3
    assert cache._get_path("book", "99").exists()
    assert cache._get_path("book", "11").exists()

    # Real run deletes orphaned + expired, leaves active fresh + non-.jpg
    res = cache.prune_stale(
        valid_book_ids={10, 11},
        valid_series_ids={"1-active"},
        now=now,
        dry_run=False,
    )
    assert res["dry_run"] is False
    assert res["orphaned"] == 5
    assert res["expired"] == 1
    assert res["removed"] == 6
    assert res["remaining_count"] == 3
    assert res["remaining_bytes"] == len(b"b10") + len(b"s1") + len(b"p10_1")
    assert res["freed_bytes"] > 0

    assert cache._get_path("book", "10").exists()
    assert cache._get_path("series", "1-active").exists()
    assert cache._get_path("page", "10_1").exists()
    assert keep_txt.exists()

    assert not cache._get_path("book", "11").exists()
    assert not cache._get_path("book", "99").exists()
    assert not cache._get_path("series", "1-deleted").exists()
    assert not cache._get_path("page", "99_1").exists()
    assert not legacy_page.exists()
    assert not unknown_jpg.exists()

    # max_age_days=0 keeps old valid entries while still removing orphans
    cache.save_thumbnail("book", "11", b"b11_very_old")
    _set_mtime(cache._get_path("book", "11"), now - 200 * 86400)
    res_no_age = cache.prune_stale(
        valid_book_ids={10, 11},
        valid_series_ids={"1-active"},
        max_age_days=0,
        now=now,
    )
    assert res_no_age["removed"] == 0
    assert cache._get_path("book", "11").exists()


def test_thumbnail_cache_invalidation_and_clear_all(tmp_path):
    thumbs_dir = tmp_path / "thumbs"
    cache = DiskThumbnailCache(str(thumbs_dir))
    now = time.time()

    cache.save_thumbnail("book", "1", b"one")
    cache.save_thumbnail("book", "2", b"two")
    cache.save_thumbnail("page", "1_1", b"p1_1")
    cache.save_thumbnail("page", "1_2", b"p1_2")
    cache.save_thumbnail("page", "2_1", b"p2_1")
    cache.save_thumbnail("series", "s-1", b"series1")

    # invalidate_if_older_than keeps newer file, removes older file
    _set_mtime(cache._get_path("book", "1"), now - 100)
    assert cache.invalidate_if_older_than("book", "1", now - 200) is False
    assert cache._get_path("book", "1").exists()
    assert cache.invalidate_if_older_than("book", "1", now - 50) is True
    assert not cache._get_path("book", "1").exists()

    # invalidate_books removes remaining pages for book 1 and series s-1, preserves book 2
    removed = cache.invalidate_books([1], ["s-1"])
    assert removed == 3
    assert not cache._get_path("page", "1_1").exists()
    assert not cache._get_path("page", "1_2").exists()
    assert not cache._get_path("series", "s-1").exists()
    assert cache._get_path("book", "2").exists()
    assert cache._get_path("page", "2_1").exists()

    # Save overwrite updates cached bytes accurately
    assert cache.get_cache_size() == (2, len(b"two") + len(b"p2_1"))
    cache.save_thumbnail("book", "2", b"two_longer")
    assert cache.get_cache_size() == (2, len(b"two_longer") + len(b"p2_1"))

    # clear_all removes all .jpg files and updates cached size
    cleared = cache.clear_all()
    assert cleared["removed"] == 2
    assert cleared["freed_bytes"] == len(b"two_longer") + len(b"p2_1")
    assert cleared["remaining_count"] == 0
    assert cleared["remaining_bytes"] == 0
    assert cache.get_cache_size() == (0, 0)


def test_thumbnail_max_age_setting_default_and_clamp(tmp_path, monkeypatch):
    cfg = tmp_path / "thumb_cfg.json"
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    s = Settings()
    assert s.thumbnail_cache_max_age_days == 30

    s.save_config_file({"thumbnail_cache_max_age_days": -5})
    assert s.thumbnail_cache_max_age_days == 0

    s.save_config_file({"thumbnail_cache_max_age_days": 14})
    assert s.thumbnail_cache_max_age_days == 14


@pytest.mark.asyncio
async def test_sync_cleans_orphans_and_invalidates_updated_covers(tmp_path, monkeypatch):
    test_db = Database(str(tmp_path / "sync_thumb.db"))
    await test_db.connect()
    thumbs_dir = tmp_path / "thumbs"
    monkeypatch.setattr(thumbnail_cache, "base_dir", thumbs_dir)
    monkeypatch.setattr(thumbnail_cache, "max_age_days", 30)
    thumbnail_cache._invalidate_size_cache()

    now = time.time()
    older_iso = datetime.fromtimestamp(now - 600, tz=timezone.utc).isoformat()
    newer_iso = datetime.fromtimestamp(now - 10, tz=timezone.utc).isoformat()

    raw_libs = [{"id": 1, "name": "Manga"}]
    raw_books_initial = [
        {
            "id": 101,
            "libraryId": 1,
            "metadata": {"title": "Vol 1", "seriesName": "Alpha", "seriesNumber": 1, "coverUpdatedOn": older_iso},
            "primaryFile": {"fileName": "v1.cbz", "bookType": "CBZ", "fileSizeKb": 100},
        },
        {
            "id": 102,
            "libraryId": 1,
            "metadata": {"title": "Vol 2", "seriesName": "Alpha", "seriesNumber": 2, "coverUpdatedOn": older_iso},
            "primaryFile": {"fileName": "v2.cbz", "bookType": "CBZ", "fileSizeKb": 100},
        },
    ]

    monkeypatch.setattr(grimmory_client, "get_libraries", AsyncMock(return_value=raw_libs))
    monkeypatch.setattr(grimmory_client, "get_library_books", AsyncMock(return_value=raw_books_initial))

    page_calc = PageCalculator(db=test_db)
    sync_svc = SyncService(db=test_db, page_calculator=page_calc)
    await sync_svc.sync_all_metadata()

    books_after_1, _ = await test_db.get_books_list(unpaged=True)
    assert len(books_after_1) == 2
    series_id = books_after_1[0]["series_id"]

    # Seed cached thumbnails (mtime between older_iso and newer_iso)
    thumbnail_cache.save_thumbnail("book", "101", b"old_101")
    thumbnail_cache.save_thumbnail("page", "101_1", b"page_101")
    thumbnail_cache.save_thumbnail("book", "102", b"old_102")
    thumbnail_cache.save_thumbnail("page", "102_1", b"page_102")
    thumbnail_cache.save_thumbnail("series", series_id, b"old_series")
    mid_ts = now - 300
    for item_type, item_id in [
        ("book", "101"),
        ("page", "101_1"),
        ("book", "102"),
        ("page", "102_1"),
        ("series", series_id),
    ]:
        _set_mtime(thumbnail_cache._get_path(item_type, item_id), mid_ts)

    # Second sync: book 101 coverUpdatedOn is newer; book 102 is removed
    raw_books_second = [
        {
            "id": 101,
            "libraryId": 1,
            "metadata": {"title": "Vol 1", "seriesName": "Alpha", "seriesNumber": 1, "coverUpdatedOn": newer_iso},
            "primaryFile": {"fileName": "v1.cbz", "bookType": "CBZ", "fileSizeKb": 100},
        },
    ]
    monkeypatch.setattr(grimmory_client, "get_library_books", AsyncMock(return_value=raw_books_second))
    await sync_svc.sync_all_metadata()

    assert not thumbnail_cache._get_path("book", "101").exists()
    assert not thumbnail_cache._get_path("series", series_id).exists()
    assert not thumbnail_cache._get_path("book", "102").exists()
    assert not thumbnail_cache._get_path("page", "102_1").exists()
    # Active book 101's page thumbnail remains valid
    assert thumbnail_cache._get_path("page", "101_1").exists()
    assert any("Cleaned" in line and "stale thumbnail" in line for line in sync_svc.status.logs)

    await test_db.close()


@pytest.mark.asyncio
async def test_admin_thumbnail_endpoints_and_ui(tmp_path, monkeypatch):
    await db.connect()
    thumbs_dir = tmp_path / "admin_thumbs"
    orig_dir = thumbnail_cache.base_dir
    orig_max_age = thumbnail_cache.max_age_days
    orig_setting_dir = settings.thumbnails_dir
    orig_setting_age = settings.thumbnail_cache_max_age_days
    orig_cfg_path = settings.config_path

    settings.config_path = str(tmp_path / "config.json")
    thumbnail_cache.base_dir = thumbs_dir
    thumbnail_cache.max_age_days = 30
    thumbnail_cache._invalidate_size_cache()

    admin_user = _make_session(9401, "tok_thumb_admin", is_admin=True)
    plain_user = _make_session(9402, "tok_thumb_user", is_admin=False)
    AuthService.cache_session(admin_user)
    AuthService.cache_session(plain_user)

    admin_headers = {"Authorization": f"Bearer {admin_user.token}"}
    plain_headers = {"Authorization": f"Bearer {plain_user.token}"}

    try:
        # Insert one active book + orphan thumbnail
        await db.upsert_libraries([{"id": 1, "name": "Lib"}])
        await db.upsert_series_batch([
            {"id": "1-s1", "library_id": 1, "name": "S1", "slug": "s1", "sort_title": "S1", "books_count": 1, "raw_json": {}}
        ])
        await db.upsert_books_batch([
            {
                "id": 777001,
                "series_id": "1-s1",
                "library_id": 1,
                "name": "Active Book",
                "number": 1,
                "book_type": "CBZ",
                "page_count": 10,
                "deleted": 0,
                "raw_json": {},
            }
        ])
        thumbnail_cache.save_thumbnail("book", "777001", b"keep_me")
        thumbnail_cache.save_thumbnail("book", "777999", b"orphan_me")

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Auth checks
            assert (await client.post("/admin/api/thumbnails/cleanup")).status_code == 401
            assert (await client.post("/admin/api/thumbnails/cleanup", headers=plain_headers)).status_code == 403
            assert (await client.post("/admin/api/thumbnails/clear")).status_code == 401
            assert (await client.post("/admin/api/thumbnails/clear", headers=plain_headers)).status_code == 403

            # Dry run cleanup
            r_dry = await client.post("/admin/api/thumbnails/cleanup", json={"dry_run": True}, headers=admin_headers)
            assert r_dry.status_code == 200
            d_dry = r_dry.json()
            assert d_dry["success"] is True and d_dry["dry_run"] is True
            assert d_dry["orphaned"] >= 1
            assert thumbnail_cache._get_path("book", "777999").exists()

            # Real cleanup removes orphan
            r_clean = await client.post("/admin/api/thumbnails/cleanup", json={}, headers=admin_headers)
            assert r_clean.status_code == 200
            d_clean = r_clean.json()
            assert d_clean["success"] is True and d_clean["removed"] >= 1
            assert not thumbnail_cache._get_path("book", "777999").exists()
            assert thumbnail_cache._get_path("book", "777001").exists()

            # optimize-storage includes thumbnail cleanup telemetry
            thumbnail_cache.save_thumbnail("book", "777888", b"orphan_opt")
            r_opt = await client.post("/admin/api/optimize-storage", headers=admin_headers)
            assert r_opt.status_code == 200
            d_opt = r_opt.json()
            assert "thumbnails_cleaned" in d_opt and "thumbnails" in d_opt
            assert not thumbnail_cache._get_path("book", "777888").exists()

            # settings propagation updates max_age_days
            r_set = await client.post(
                "/admin/api/settings",
                json={"settings": {"thumbnail_cache_max_age_days": 7, "thumbnails_dir": str(thumbs_dir)}},
                headers=admin_headers,
            )
            assert r_set.status_code == 200
            assert thumbnail_cache.max_age_days == 7

            # UI pages render new controls
            r_stats = await client.get("/stats", headers=admin_headers)
            assert r_stats.status_code == 200
            assert "btn-stats-clean-thumbnails" in r_stats.text
            assert "btn-stats-clear-thumbnails" in r_stats.text
            assert "stats-thumb-cache-val" in r_stats.text

            r_settings_page = await client.get("/settings", headers=admin_headers)
            assert r_settings_page.status_code == 200
            assert "thumbnail_cache_max_age_days" in r_settings_page.text
            assert "btn-settings-clean-thumbnails" in r_settings_page.text
            assert "btn-settings-clear-thumbnails" in r_settings_page.text

            # clear removes remaining valid thumbnail
            r_clear = await client.post("/admin/api/thumbnails/clear", headers=admin_headers)
            assert r_clear.status_code == 200
            d_clear = r_clear.json()
            assert d_clear["success"] is True and d_clear["removed"] == 1
            assert d_clear["thumbnails"] == {"count": 0, "bytes": 0}
            assert not thumbnail_cache._get_path("book", "777001").exists()
    finally:
        auth_module._active_sessions.pop(admin_user.token, None)
        auth_module._active_sessions.pop(plain_user.token, None)
        thumbnail_cache.base_dir = orig_dir
        thumbnail_cache.max_age_days = orig_max_age
        thumbnail_cache._invalidate_size_cache()
        settings.thumbnails_dir = orig_setting_dir
        settings.thumbnail_cache_max_age_days = orig_setting_age
        settings.config_path = orig_cfg_path


@pytest.mark.asyncio
async def test_series_thumbnail_caches_under_canonical_id(tmp_path, monkeypatch):
    await db.connect()
    orig_dir = thumbnail_cache.base_dir
    thumbnail_cache.base_dir = tmp_path / "canon_thumbs"
    thumbnail_cache._invalidate_size_cache()

    user = _make_session(9410, "tok_canon_series", is_admin=True)
    AuthService.cache_session(user)

    try:
        await db.upsert_libraries([{"id": 1, "name": "Lib"}])
        await db.upsert_series_batch([
            {"id": "1-canon", "library_id": 1, "name": "Canon", "slug": "canon", "sort_title": "Canon", "books_count": 1, "raw_json": {}}
        ])
        await db.upsert_books_batch([
            {
                "id": 777010,
                "series_id": "1-canon",
                "library_id": 1,
                "name": "Canon Vol 1",
                "number": 1,
                "book_type": "CBZ",
                "page_count": 10,
                "deleted": 0,
                "raw_json": {},
            }
        ])
        monkeypatch.setattr(grimmory_client, "stream_thumbnail", AsyncMock(return_value=b"jpeg_cover"))

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(
                "/api/v1/series/fav-9410-1-canon/thumbnail",
                headers={"Authorization": f"Bearer {user.token}"},
            )
            assert resp.status_code == 200
            assert resp.content == b"jpeg_cover"

        assert thumbnail_cache._get_path("series", "1-canon").exists()
        assert thumbnail_cache._get_path("book", "777010").exists()
        assert not thumbnail_cache._get_path("series", "fav-9410-1-canon").exists()
    finally:
        auth_module._active_sessions.pop(user.token, None)
        thumbnail_cache.base_dir = orig_dir
        thumbnail_cache._invalidate_size_cache()
