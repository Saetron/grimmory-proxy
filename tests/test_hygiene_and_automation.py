import asyncio
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.clients.grimmory import grimmory_client
from app.config import settings
from app.database import Database
from app.main import app, db as app_db, metadata_mapping_service
from app.models.internal import UserSession
from app.services import auth as auth_module
from app.services.auth import AuthService
from app.services.image_compressor import image_compressor
from app.services.metadata_providers.bookwalker import BookWalkerDumpManager
from app.services.metadata_rules import restore_rules_file_if_empty, save_rules_file
from app.services.notifications import NotificationService


def _admin_session(uid: int = 8801, token: str = "tok_hygiene_admin") -> UserSession:
    return UserSession(
        user_id=uid,
        username="hygiene_admin",
        token=token,
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def _make_jpeg(w: int = 800, h: int = 1200, color: str = "navy") -> bytes:
    img = Image.new("RGB", (w, h), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_sqlite_connection_pool_reuse_shrink_and_close(tmp_path):
    test_db = Database(db_path=str(tmp_path / "pool_test.db"))
    await test_db.connect()
    test_db.enable_pool(max_size=2)
    try:
        assert test_db.get_pool_stats() == {"enabled": True, "idle": 0, "max_size": 2}
        await test_db.upsert_libraries([{"id": 1, "name": "PoolLib", "paths": []}])
        assert test_db.get_pool_stats()["idle"] == 1

        # Concurrent reads reuse/cap pool cleanly
        results = await asyncio.gather(*(test_db.get_libraries() for _ in range(5)))
        assert all(len(r) == 1 and r[0]["name"] == "PoolLib" for r in results)
        assert test_db.get_pool_stats()["idle"] <= 2

        await test_db.shrink_pool_memory()
    finally:
        await test_db.close()
    assert test_db.get_pool_stats()["enabled"] is False
    assert test_db.get_pool_stats()["idle"] == 0


@pytest.mark.asyncio
async def test_metadata_rules_auto_save_and_restore(tmp_path, monkeypatch):
    rules_file = tmp_path / "metadata_rules.json"
    monkeypatch.setattr(settings, "rules_path", str(rules_file))

    local_db = Database(db_path=str(tmp_path / "rules_auto.db"))
    await local_db.connect()

    # 1. Seed rule & save JSON
    created = await local_db.create_metadata_rule({
        "name": "Lowercase sci-fi",
        "enabled": True,
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "sci-fi",
        "action": "alias",
        "target_value": "science fiction",
    })
    assert created["id"] > 0
    assert not rules_file.exists()

    # Calling restore when DB has rules seeds JSON file without altering DB
    restored_seed = await restore_rules_file_if_empty(local_db, rules_file)
    assert restored_seed == 0
    assert rules_file.exists()
    data = json.loads(rules_file.read_text(encoding="utf-8"))
    assert len(data["rules"]) == 1
    assert data["rules"][0]["name"] == "Lowercase sci-fi"

    # 2. Fresh empty DB auto-restores rules from JSON
    fresh_db = Database(db_path=str(tmp_path / "rules_fresh.db"))
    await fresh_db.connect()
    assert len(await fresh_db.get_metadata_rules()) == 0
    restored = await restore_rules_file_if_empty(fresh_db, rules_file)
    assert restored == 1
    fresh_rules = await fresh_db.get_metadata_rules()
    assert len(fresh_rules) == 1
    assert fresh_rules[0]["target_value"] == "science fiction"

    # 3. API mutations auto-persist to metadata_rules.json
    await app_db.connect()
    user = _admin_session()
    AuthService.cache_session(user)
    headers = {"Authorization": f"Bearer {user.token}"}
    created_ids = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_post = await client.post(
                "/admin/api/metadata/rules",
                json={
                    "name": "AutoSaved Rule",
                    "source_field": "tag",
                    "match_type": "exact",
                    "match_pattern": "autosave_test_src",
                    "action": "alias",
                    "target_value": "autosave_test_dst",
                },
                headers=headers,
            )
            assert r_post.status_code == 201
            rid = r_post.json()["rule"]["id"]
            created_ids.append(rid)

            saved_after_create = json.loads(rules_file.read_text(encoding="utf-8"))
            assert any(r["name"] == "AutoSaved Rule" for r in saved_after_create["rules"])

            r_del = await client.delete(f"/admin/api/metadata/rules/{rid}", headers=headers)
            assert r_del.status_code == 200
            created_ids.remove(rid)
            saved_after_del = json.loads(rules_file.read_text(encoding="utf-8"))
            assert not any(r["name"] == "AutoSaved Rule" for r in saved_after_del["rules"])
    finally:
        for rid in created_ids:
            await app_db.delete_metadata_rule(rid)
        auth_module._active_sessions.pop(user.token, None)


@pytest.mark.asyncio
async def test_page_prefetch_caches_next_pages_without_recording_progress(monkeypatch):
    await app_db.connect()
    image_compressor.clear_cache()

    orig_enabled = settings.image_compression_enabled
    orig_fmt = settings.image_compression_format
    orig_min = settings.image_compression_min_size_kb
    orig_prefetch = settings.image_prefetch_pages
    orig_cache_type = settings.image_cache_type

    settings.image_compression_enabled = True
    settings.image_compression_format = "webp"
    settings.image_compression_min_size_kb = 1
    settings.image_prefetch_pages = 2
    settings.image_cache_type = "memory"

    fetched_pages = []
    recorded_pages = []
    sample_img = _make_jpeg()

    async def _fake_stream_page(b_id, p_num, token=None):
        fetched_pages.append(p_num)
        return sample_img

    async def _fake_upsert_progress(user_id, book_id, page, completed, read_date=None):
        recorded_pages.append(page)

    monkeypatch.setattr(grimmory_client, "stream_page_image", _fake_stream_page)
    monkeypatch.setattr(app_db, "upsert_read_progress", _fake_upsert_progress)
    monkeypatch.setattr(grimmory_client, "update_read_progress", lambda *a, **kw: asyncio.sleep(0, result=True))
    monkeypatch.setattr(grimmory_client, "update_read_status", lambda *a, **kw: asyncio.sleep(0, result=True))

    user = _admin_session(uid=8810, token="tok_prefetch_test")
    AuthService.cache_session(user)
    headers = {"Authorization": f"Bearer {user.token}"}

    try:
        await app_db.upsert_libraries([{"id": 88, "name": "PrefetchLib", "paths": []}])
        await app_db.upsert_series_batch([{"id": "88-ser", "library_id": 88, "name": "Prefetch Series", "slug": "prefetch-88", "books_count": 1}])
        await app_db.upsert_books_batch([{"id": 8801, "series_id": "88-ser", "library_id": 88, "name": "Prefetch Vol 1", "number": 1.0, "page_count": 5}])

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r1 = await client.get("/api/v1/books/8801/pages/1", headers=headers)
            assert r1.status_code == 200
            assert r1.headers["content-type"] == "image/webp"

            # Wait for background prefetch tasks (pages 2 and 3)
            if image_compressor._prefetch_tasks:
                await asyncio.gather(*list(image_compressor._prefetch_tasks), return_exceptions=True)

            assert sorted(set(fetched_pages)) == [1, 2, 3]
            assert 2 not in recorded_pages and 3 not in recorded_pages

            # Requesting page 2 hits RAM cache directly without calling stream_page_image again
            fetched_pages.clear()
            r2 = await client.get("/api/v1/books/8801/pages/2", headers=headers)
            assert r2.status_code == 200
            assert 2 not in fetched_pages
    finally:
        image_compressor.clear_cache()
        settings.image_compression_enabled = orig_enabled
        settings.image_compression_format = orig_fmt
        settings.image_compression_min_size_kb = orig_min
        settings.image_prefetch_pages = orig_prefetch
        settings.image_cache_type = orig_cache_type
        auth_module._active_sessions.pop(user.token, None)
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM books WHERE id = 8801")
            await wdb.execute("DELETE FROM series WHERE id = '88-ser'")
            await wdb.execute("DELETE FROM libraries WHERE id = 88")
            await wdb.commit()


@pytest.mark.asyncio
async def test_new_volume_auto_match_queues_ready_for_review(tmp_path):
    from tests.test_metadata_mapping import _create_mock_bookwalker_db

    bw_db_file = tmp_path / "bkwk_autovol.sqlite"
    _create_mock_bookwalker_db(bw_db_file)
    temp_bw_mgr = BookWalkerDumpManager(db_path=str(bw_db_file))

    await app_db.connect()
    orig_bw_mgr = metadata_mapping_service.bookwalker_manager
    orig_bw_prov_mgr = metadata_mapping_service.bookwalker_provider.dump_manager
    metadata_mapping_service.bookwalker_manager = temp_bw_mgr
    metadata_mapping_service.bookwalker_provider.dump_manager = temp_bw_mgr

    created_qids = []
    lib_id = 89
    ser_id = "890-nia"
    ser_url = "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden"
    vol2_url = "https://bookwalker.com/volume/NIAVOL0002/nia-liston-the-merciless-maiden-volume-2"

    try:
        await app_db.upsert_libraries([{"id": lib_id, "name": "AutoVolLib", "paths": []}])
        await app_db.upsert_series_batch([{"id": ser_id, "library_id": lib_id, "name": "Nia Liston: The Merciless Maiden", "slug": "nia-890", "books_count": 2}])
        await app_db.upsert_books_batch([
            {"id": 8901, "series_id": ser_id, "library_id": lib_id, "name": "Nia Liston Volume 1", "number": 1.0, "raw_json": "{}"},
            {"id": 8902, "series_id": ser_id, "library_id": lib_id, "name": "Nia Liston Volume 2", "number": 2.0, "raw_json": "{}"},
        ])
        q_ser = await app_db.upsert_manual_mapping_item({
            "target_type": "series", "target_id": ser_id, "library_id": lib_id,
            "target_name": "Nia Liston: The Merciless Maiden", "series_name": "Nia Liston: The Merciless Maiden",
            "providers": ["bookwalker"],
        })
        created_qids.append(q_ser["id"])
        await app_db.update_mapping_queue_item(q_ser["id"], {
            "status": "applied", "selected_provider": "bookwalker", "selected_url": ser_url,
            "proposed_metadata": {"provider": "bookwalker", "external_id": "30TVF0GJSM1G", "url": ser_url, "title": "Nia Liston: The Merciless Maiden"},
        })
        # Book 8901 is already mapped; only 8902 should be queued as pending_review
        await app_db.upsert_book_provider_mappings([
            (8901, "bookwalker", "https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-the-merciless-maiden-volume-1")
        ])

        res = await metadata_mapping_service.queue_new_books_for_mapped_bookwalker_series([8901, 8902])
        assert res["queued"] == 1
        assert res["refreshed_series"] == 1

        q_items, _ = await app_db.get_mapping_queue(status="pending_review", target_type="book", library_id=lib_id)
        item_8902 = next((it for it in q_items if it["target_id"] == "8902"), None)
        assert item_8902 is not None
        created_qids.append(item_8902["id"])
        assert item_8902["selected_provider"] == "bookwalker"
        assert item_8902["selected_url"] == vol2_url
        assert item_8902["proposed_metadata"]["title"] == "Nia Liston: The Merciless Maiden Volume 2"
    finally:
        metadata_mapping_service.bookwalker_manager = orig_bw_mgr
        metadata_mapping_service.bookwalker_provider.dump_manager = orig_bw_prov_mgr
        for qid in created_qids:
            await app_db.delete_mapping_queue_item(qid)
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM missing_series_books WHERE series_id = ?", (ser_id,))
            await wdb.execute("DELETE FROM book_provider_mappings WHERE book_id IN (8901, 8902)")
            await wdb.execute("DELETE FROM books WHERE id IN (8901, 8902)")
            await wdb.execute("DELETE FROM series WHERE id = ?", (ser_id,))
            await wdb.execute("DELETE FROM libraries WHERE id = ?", (lib_id,))
            await wdb.commit()


@pytest.mark.asyncio
async def test_catalog_audit_orphans_backup_and_stats_ui(tmp_path, monkeypatch):
    await app_db.connect()
    monkeypatch.setattr(settings, "config_path", str(tmp_path / "bk_config.json"))
    monkeypatch.setattr(settings, "rules_path", str(tmp_path / "bk_rules.json"))

    user = _admin_session(uid=8820, token="tok_audit_bk")
    AuthService.cache_session(user)
    headers = {"Authorization": f"Bearer {user.token}"}
    cookies = {"admin_session": user.token}

    try:
        await app_db.upsert_libraries([{"id": 87, "name": "AuditLib1", "paths": []}, {"id": 86, "name": "AuditLib2", "paths": []}])
        await app_db.upsert_series_batch([
            {"id": "87-dup", "library_id": 87, "name": "Dup Series", "slug": "dup-87", "books_count": 2},
            {"id": "86-dup", "library_id": 86, "name": "Dup Series", "slug": "dup-86", "books_count": 1},
        ])
        await app_db.upsert_books_batch([
            {"id": 8701, "series_id": "87-dup", "library_id": 87, "name": "Dup Vol 1", "number": 1.0, "raw_json": json.dumps({"metadata": {"language": "en"}})},
            {"id": 8702, "series_id": "87-dup", "library_id": 87, "name": "Dup Vol 2", "number": 2.0, "raw_json": json.dumps({"metadata": {"language": "ja"}})},
            {"id": 8601, "series_id": "86-dup", "library_id": 86, "name": "Dup Vol 1", "number": 1.0, "raw_json": json.dumps({"metadata": {"language": "en"}})},
        ])
        await app_db.rebuild_taxonomy_tables(from_books_raw=True)
        # Insert an orphaned book_provider_mappings row referencing non-existent book_id
        await app_db.upsert_book_provider_mappings([(9999991, "bookwalker", "https://bookwalker.com/volume/ORPHAN1/orphan")])

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", cookies=cookies) as client:
            # 1. Audit endpoint detects mixed languages, duplicates, and orphan mapping
            audit_res = await client.get("/admin/api/audit", headers=headers)
            assert audit_res.status_code == 200
            audit = audit_res.json()
            assert audit["summary"]["orphaned_book_mappings"] >= 1
            assert any(s["series_id"] == "87-dup" for s in audit["samples"]["mixed_language_series"])
            assert any(d["name"] == "Dup Series" for d in audit["samples"]["duplicate_series_names"])

            # 2. Cleanup orphans removes the stale row
            clean_res = await client.post("/admin/api/audit/cleanup-orphans", headers=headers)
            assert clean_res.status_code == 200
            assert clean_res.json()["removed"] >= 1

            # 3. Stats HTML & API include memory telemetry and catalog audit
            stats_api = await client.get("/admin/api/stats", headers=headers)
            assert stats_api.status_code == 200
            s_json = stats_api.json()
            assert "memory_telemetry" in s_json and "caches" in s_json["memory_telemetry"]
            assert "catalog_audit" in s_json

            stats_html = await client.get("/stats")
            assert stats_html.status_code == 200
            assert "Memory, GC &amp; Runtime Caches" in stats_html.text
            assert "Catalog Hygiene &amp; Metadata Audit" in stats_html.text

            settings_html = await client.get("/settings")
            assert settings_html.status_code == 200
            assert "image_prefetch_pages" in settings_html.text
            assert "memory_gc_interval_minutes" in settings_html.text
            assert "notifications-settings" in settings_html.text
            assert "backup-restore-settings" in settings_html.text

            # 4. Backup export redacts secrets by default and round-trips via import
            orig_pw = settings.sync_password
            settings.sync_password = "super_secret_value"
            try:
                exp = await client.get("/admin/api/backup/export", headers=headers)
                assert exp.status_code == 200
                bk = exp.json()
                assert bk["format"] == "grimmory-proxy-backup"
                assert bk["settings"]["sync_password"] == ""
                assert "metadata_rules" in bk and "mapping_queue" in bk and "book_provider_mappings" in bk

                bk["metadata_rules"] = [{
                    "name": "BackupImportedRule",
                    "source_field": "tag",
                    "match_type": "exact",
                    "match_pattern": "bk_src",
                    "action": "alias",
                    "target_value": "bk_dst",
                }]
                bk["book_provider_mappings"] = [{"book_id": 8701, "provider": "bookwalker", "url": "https://bookwalker.com/volume/BKTEST1/bk"}]
                bk["mode"] = "merge"
                imp = await client.post("/admin/api/backup/import", json=bk, headers=headers)
                assert imp.status_code == 200
                assert imp.json()["restored"]["metadata_rules"] == 1
                assert imp.json()["restored"]["book_provider_mappings"] == 1
                # Secret preserved when blank during restore
                assert settings.sync_password == "super_secret_value"
            finally:
                settings.sync_password = orig_pw
                for r in await app_db.get_metadata_rules():
                    if r.get("name") == "BackupImportedRule":
                        await app_db.delete_metadata_rule(r["id"])
    finally:
        auth_module._active_sessions.pop(user.token, None)
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM book_provider_mappings WHERE book_id IN (8701, 9999991)")
            await wdb.execute("DELETE FROM books WHERE id IN (8701, 8702, 8601)")
            await wdb.execute("DELETE FROM series WHERE id IN ('87-dup', '86-dup')")
            await wdb.execute("DELETE FROM libraries WHERE id IN (87, 86)")
            await wdb.commit()


@pytest.mark.asyncio
async def test_notification_service_dispatch_all_channels(monkeypatch):
    posted = []

    class _FakeResp:
        status_code = 200

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            posted.append((url, kwargs))
            return _FakeResp()

    monkeypatch.setattr("app.services.notifications.httpx.AsyncClient", _FakeClient)
    svc = NotificationService()
    res = await svc.send_notification(
        event="new_releases",
        title="2 New Releases",
        message="• Series A Vol 3",
        force=True,
        overrides={
            "notification_webhook_url": "https://example.com/hook",
            "notification_discord_webhook_url": "https://discord.com/api/webhooks/1/abc",
            "notification_ntfy_url": "https://ntfy.sh/test-topic",
            "notification_pushover_token": "ptok",
            "notification_pushover_user": "puser",
        },
    )
    assert res["sent"] == 4
    urls = {u for u, _ in posted}
    assert "https://example.com/hook" in urls
    assert "https://discord.com/api/webhooks/1/abc" in urls
    assert "https://ntfy.sh/test-topic" in urls
    assert "https://api.pushover.net/1/messages.json" in urls


@pytest.mark.asyncio
async def test_periodic_mappings_backup_file_save_restore_and_apis(tmp_path, monkeypatch):
    from app.config import Settings
    from app.services.metadata_mapping import (
        get_mappings_backup_status,
        restore_mappings_file_if_empty,
        save_mappings_file,
    )

    # 1. Config default & clamping
    cfg_file = tmp_path / "map_bk_cfg.json"
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))
    s = Settings()
    assert s.mappings_backup_interval_minutes == 60
    s.save_config_file({"mappings_backup_interval_minutes": -5})
    assert s.mappings_backup_interval_minutes == 0

    # 2. Seed DB, auto-save via restore_mappings_file_if_empty, and restore into fresh DB
    mappings_file = tmp_path / "metadata_mappings.json"
    db_src = Database(db_path=str(tmp_path / "map_src.db"))
    await db_src.connect()
    await db_src.upsert_manual_mapping_item({
        "target_type": "series",
        "target_id": "55-ser",
        "library_id": 1,
        "target_name": "Saved Series",
        "series_name": "Saved Series",
        "providers": ["bookwalker"],
    })
    await db_src.upsert_book_provider_mappings([
        (5501, "bookwalker", "https://bookwalker.com/volume/SAVED1/saved-vol-1")
    ])
    assert not mappings_file.exists()
    await restore_mappings_file_if_empty(db_src, mappings_file)
    assert mappings_file.exists()

    st = get_mappings_backup_status(mappings_file)
    assert st["exists"] is True
    assert st["mapping_queue_count"] == 1
    assert st["book_provider_mappings_count"] == 1

    db_dst = Database(db_path=str(tmp_path / "map_dst.db"))
    await db_dst.connect()
    restored_counts = await restore_mappings_file_if_empty(db_dst, mappings_file)
    assert restored_counts == {"mapping_queue": 1, "book_provider_mappings": 1, "target_provider_links": 0}

    # 3. API endpoints: status, save, restore (404 when missing, merge & replace when present)
    await app_db.connect()
    api_map_file = tmp_path / "api_mappings.json"
    monkeypatch.setattr(settings, "mappings_path", str(api_map_file))

    user = _admin_session(uid=8830, token="tok_map_bk_api")
    AuthService.cache_session(user)
    headers = {"Authorization": f"Bearer {user.token}"}
    cookies = {"admin_session": user.token}
    created_qids = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", cookies=cookies) as client:
            r404 = await client.post("/admin/api/backup/mappings/restore", json={"mode": "merge"}, headers=headers)
            assert r404.status_code == 404

            q = await app_db.upsert_manual_mapping_item({
                "target_type": "book",
                "target_id": "88301",
                "library_id": 1,
                "target_name": "API Backup Book",
                "providers": ["bookwalker"],
            })
            created_qids.append(q["id"])
            await app_db.upsert_book_provider_mappings([
                (88301, "bookwalker", "https://bookwalker.com/volume/APIBK1/api-book")
            ])

            r_save = await client.post("/admin/api/backup/mappings/save", headers=headers)
            assert r_save.status_code == 200
            assert r_save.json()["success"] is True
            assert api_map_file.exists()

            r_status = await client.get("/admin/api/backup/mappings/status", headers=headers)
            assert r_status.status_code == 200
            assert r_status.json()["exists"] is True
            assert r_status.json()["book_provider_mappings_count"] >= 1

            # Delete the row then restore from server file
            await app_db.delete_book_provider_mappings([88301], "bookwalker")
            r_restore = await client.post("/admin/api/backup/mappings/restore", json={"mode": "merge"}, headers=headers)
            assert r_restore.status_code == 200
            assert r_restore.json()["restored"]["book_provider_mappings"] >= 1

            # Settings HTML shows new controls
            r_settings = await client.get("/settings")
            assert r_settings.status_code == 200
            assert "mappings_backup_interval_minutes" in r_settings.text
            assert "btn-mappings-save-now" in r_settings.text
            assert "btn-mappings-restore-file" in r_settings.text
    finally:
        for qid in created_qids:
            await app_db.delete_mapping_queue_item(qid)
        await app_db.delete_book_provider_mappings([88301], "bookwalker")
        auth_module._active_sessions.pop(user.token, None)
