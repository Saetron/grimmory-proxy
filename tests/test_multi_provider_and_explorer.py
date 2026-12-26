import json
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.database import Database
from app.models.internal import UserSession
from app.routers.admin_mapping import get_admin_mapping_router
from app.routers.admin_webui import get_admin_router
from app.services.metadata_mapping import (
    MetadataMappingService,
    restore_mappings_file,
    save_mappings_file,
)
from app.services.metadata_providers.bookwalker import BookWalkerDumpManager, BookWalkerProvider
from app.services.metadata_providers.mangabaka import MangaBakaDumpManager, MangaBakaProvider
from app.services.metadata_rules import MetadataRuleService


def _admin_user(user_id: int = 1) -> UserSession:
    return UserSession(
        user_id=user_id,
        username="admin",
        token="tok-admin",
        is_admin=True,
        assigned_library_ids=[],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def _create_mock_mangabaka_db(path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE series (
            id INTEGER PRIMARY KEY,
            type TEXT,
            status TEXT,
            content_rating TEXT,
            description TEXT,
            original_language TEXT,
            canonical_url TEXT,
            published_start_date TEXT,
            authors TEXT,
            artists TEXT
        );
        CREATE TABLE series_titles (
            series_id INTEGER,
            language TEXT,
            traits TEXT,
            title TEXT,
            is_primary INTEGER,
            position INTEGER
        );
        CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, is_genre INTEGER);
        CREATE TABLE series_tags (series_id INTEGER, tag_id INTEGER, is_spoiler INTEGER, position INTEGER);
        CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE series_publishers (series_id INTEGER, publisher_id INTEGER, language TEXT, position INTEGER);
        CREATE TABLE series_links (series_id INTEGER, url TEXT, name TEXT, position INTEGER);
        CREATE TABLE series_merged (id INTEGER PRIMARY KEY, merged_with INTEGER);

        INSERT INTO series VALUES (101, 'novel', 'releasing', 'suggestive', 'MB Desc 101', 'ja', 'https://mangabaka.org/novel/101', '2020-01-01', '["Taro Author"]', '["Artist One"]');
        INSERT INTO series_titles VALUES (101, 'en', NULL, 'Death''s Daughter and the Ebony Blade', 1, 0);
        INSERT INTO tags VALUES (1, 'Action', 1), (2, 'Dark Fantasy', 0);
        INSERT INTO series_tags VALUES (101, 1, 0, 0), (101, 2, 0, 1);
        INSERT INTO publishers VALUES (1, 'J-Novel Club');
        INSERT INTO series_publishers VALUES (101, 1, 'en', 0);
        INSERT INTO series_links VALUES (101, 'https://bookwalker.com/series/3XABC123/deaths-daughter/', 'BookWalker', 0);

        INSERT INTO series VALUES (202, 'manga', 'completed', 'safe', 'Merged target', 'ja', 'https://mangabaka.org/manga/202', '2019-05-01', '["Hanako Writer"]', '[]');
        INSERT INTO series_titles VALUES (202, 'en', NULL, 'Fallback Match Chronicles', 1, 0);
        INSERT INTO series_links VALUES (999, 'https://global.bookwalker.jp/series/777888/old-slug/', 'BookWalker JP', 0);
        INSERT INTO series_merged VALUES (999, 202);
        """
    )
    conn.execute("CREATE INDEX idx_mb_series_links_url ON series_links(url)")
    conn.commit()
    conn.close()


def _create_mock_bookwalker_db(path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE series (
            id TEXT PRIMARY KEY,
            display_title TEXT,
            title TEXT,
            description_short TEXT,
            description TEXT,
            type INTEGER
        );
        CREATE TABLE products (
            id TEXT PRIMARY KEY,
            series_id TEXT,
            content_id TEXT,
            level INTEGER,
            product_type INTEGER,
            add_on INTEGER,
            display_title TEXT,
            title TEXT,
            display_order INTEGER,
            on_sale_at TEXT,
            content_type INTEGER,
            label_id TEXT
        );
        CREATE TABLE tags (id TEXT PRIMARY KEY, name TEXT, namespace INTEGER, priority INTEGER);
        CREATE TABLE series_tags (series_id TEXT, tag_id TEXT);
        CREATE TABLE product_tags (product_id TEXT, tag_id TEXT);
        CREATE TABLE contributors (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE product_contributors (product_id TEXT, contributor_id TEXT, role INTEGER, name_override TEXT);
        CREATE TABLE publishers (id TEXT PRIMARY KEY, display_name TEXT);
        CREATE TABLE labels (id TEXT PRIMARY KEY, name TEXT, publisher_id TEXT);
        CREATE TABLE product_external_ids (product_id TEXT, source TEXT, type INTEGER, external_id TEXT);
        INSERT INTO series VALUES ('CNT_3XABC123', 'Death''s Daughter and the Ebony Blade', 'Death''s Daughter', '', 'BW desc', 2);
        INSERT INTO products VALUES ('P1', 'CNT_3XABC123', 'CNT_VOL001', 2, 1, 0, 'Death''s Daughter and the Ebony Blade: Volume 1', '', 1, '2021-01-01', 2, NULL);
        INSERT INTO products VALUES ('P10SS', 'CNT_3XABC123', 'CNT_SS001', 2, 1, 0, 'Death''s Daughter Short Stories', '', 10, '2023-01-01', 2, NULL);
        INSERT INTO products VALUES ('P10', 'CNT_3XABC123', 'CNT_VOL010', 2, 1, 0, 'Death''s Daughter and the Ebony Blade: Volume 10', '', 11, '2023-06-01', 2, NULL);
        """
    )
    conn.commit()
    conn.close()


def test_bookwalker_volume_matching_subtitles_and_side_stories(tmp_path):
    bw_db = tmp_path / "bkwk.sqlite"
    _create_mock_bookwalker_db(bw_db)
    bw_mgr = BookWalkerDumpManager(db_path=str(bw_db))
    bw_prov = BookWalkerProvider(dump_manager=bw_mgr)

    # 1. Local volume -> series URL resolution
    assert (
        bw_prov.resolve_series_url_from_book_url_local("https://bookwalker.com/volume/VOL010/deaths-daughter-10")
        == "https://bookwalker.com/series/3XABC123/"
    )

    # 2. _product_entry_dict must NOT fabricate number from display_order for unnumbered side stories
    entries = bw_prov.get_local_series_entries_batch(["3XABC123"])["3XABC123"]
    by_code = {e["external_id"]: e for e in entries}
    assert by_code["VOL001"]["number"] == 1.0
    assert by_code["SS001"]["number"] is None
    assert by_code["SS001"]["display_order"] == 10
    assert by_code["VOL010"]["number"] == 10.0
    assert by_code["VOL010"]["display_order"] == 11

    # 3. Vol. 01 -> Volume 1, Vol. 10 -> Volume 10 (NOT the side story at display_order=10)
    assert (
        MetadataMappingService._match_book_to_bw_entry(
            "Death's Daughter and the Ebony Blade, Vol. 01", 1, entries
        )
        == by_code["VOL001"]["url"]
    )
    assert (
        MetadataMappingService._match_book_to_bw_entry(
            "Death's Daughter and the Ebony Blade, Vol. 10", 10, entries
        )
        == by_code["VOL010"]["url"]
    )

    # 4. Exact screenshot case: Vol. 07: Exordium vs Vol. 07: Finale
    dd_entries = [
        {"kind": "volume", "label": "Death's Daughter and the Ebony Blade: Volume 7 Exordium", "number": 7.0, "url": "https://bookwalker.com/volume/EXORD7/exordium"},
        {"kind": "volume", "label": "Death's Daughter and the Ebony Blade: Volume 7 Finale", "number": 7.0, "url": "https://bookwalker.com/volume/FINAL7/finale"},
    ]
    used: set[str] = set()
    m_ex = MetadataMappingService._match_book_to_bw_entry(
        "Death's Daughter and the Ebony Blade, Vol. 07: Exordium", 7, dd_entries, used_urls=used
    )
    used.add(m_ex.lower())
    m_fin = MetadataMappingService._match_book_to_bw_entry(
        "Death's Daughter and the Ebony Blade, Vol. 07: Finale", 7, dd_entries, used_urls=used
    )
    assert m_ex == "https://bookwalker.com/volume/EXORD7/exordium"
    assert m_fin == "https://bookwalker.com/volume/FINAL7/finale"

    # 5. Legacy cached entry where side story wrongly has number=10.0 baked in
    legacy_entries = [
        {"kind": "volume", "label": "My Series Side Stories", "number": 10.0, "url": "https://bookwalker.com/volume/SS/side-stories"},
        {"kind": "volume", "label": "My Series: Volume 10", "number": 10.0, "url": "https://bookwalker.com/volume/V10/vol-10"},
    ]
    assert (
        MetadataMappingService._match_book_to_bw_entry("My Series, Vol. 10", 10, legacy_entries)
        == "https://bookwalker.com/volume/V10/vol-10"
    )
    assert (
        MetadataMappingService._match_book_to_bw_entry("My Series Side Stories", 11, legacy_entries)
        == "https://bookwalker.com/volume/SS/side-stories"
    )


@pytest.mark.asyncio
async def test_mangabaka_reverse_bookwalker_lookup_url_merged_and_fallback(tmp_path):
    mb_db = tmp_path / "mb.sqlite"
    _create_mock_mangabaka_db(mb_db)
    prov = MangaBakaProvider(dump_manager=MangaBakaDumpManager(db_path=str(mb_db)))

    # 1. Exact URL match (alphanumeric bookwalker.com code)
    res1 = await prov.find_by_bookwalker_url("https://bookwalker.com/series/3XABC123/")
    assert res1 is not None
    cand1, src1 = res1
    assert src1 == "auto_url"
    assert cand1.external_id == "101"
    assert cand1.confidence == 1.0
    assert cand1.extra["crossmatch_source"] == "url_match"

    # 2. global.bookwalker.jp URL + series_merged redirect (999 -> 202)
    res2 = await prov.find_by_bookwalker_url("https://global.bookwalker.jp/series/777888/")
    assert res2 is not None
    cand2, src2 = res2
    assert src2 == "auto_url"
    assert cand2.external_id == "202"

    # 3. Title + author fallback when URL is absent from series_links
    res3 = await prov.find_by_bookwalker_url(
        "https://bookwalker.com/series/UNKNOWN/",
        fallback_title="Fallback Match Chronicles",
        fallback_authors=["Hanako Writer"],
    )
    assert res3 is not None
    cand3, src3 = res3
    assert src3 == "auto_title_fallback"
    assert cand3.external_id == "202"

    # 4. Wrong author rejects mid-confidence fallback
    res4 = await prov.find_by_bookwalker_url(
        "https://bookwalker.com/series/UNKNOWN/",
        fallback_title="Fallback Match",
        fallback_authors=["Completely Different"],
        min_fallback_confidence=0.80,
    )
    assert res4 is None


@pytest.mark.asyncio
async def test_multi_provider_links_crossmatch_reject_unlink_and_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mapping_auto_apply_bookwalker_mangabaka_url", False)
    monkeypatch.setattr(settings, "mapping_library_providers", {"1": ["bookwalker", "mangabaka"]})
    monkeypatch.setattr(settings, "mapping_provider_field_modes", {"mangabaka": {"tags": "merge", "description": "ignore"}})

    db = Database(str(tmp_path / "mp.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-dd", "library_id": 1, "name": "Death's Daughter and the Ebony Blade", "slug": "dd", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 1001,
            "series_id": "1-dd",
            "library_id": 1,
            "name": "Death's Daughter and the Ebony Blade, Vol. 01",
            "number": 1.0,
            "book_type": "EPUB",
            "raw_json": json.dumps({"id": 1001, "metadata": {"title": "Vol 1", "authors": []}}),
        }
    ])

    mb_db = tmp_path / "mb.sqlite"
    bw_db = tmp_path / "bw.sqlite"
    _create_mock_mangabaka_db(mb_db)
    _create_mock_bookwalker_db(bw_db)

    rules_svc = MetadataRuleService(db)
    svc = MetadataMappingService(db, rules_svc)
    svc.mangabaka_manager = MangaBakaDumpManager(db_path=str(mb_db))
    svc.mangabaka_provider = MangaBakaProvider(dump_manager=svc.mangabaka_manager)
    svc.bookwalker_manager = BookWalkerDumpManager(db_path=str(bw_db))
    svc.bookwalker_provider = BookWalkerProvider(dump_manager=svc.bookwalker_manager)

    bw_proposed = {
        "provider": "bookwalker",
        "external_id": "3XABC123",
        "url": "https://bookwalker.com/series/3XABC123/",
        "title": "Death's Daughter and the Ebony Blade",
        "series_name": "Death's Daughter and the Ebony Blade",
        "authors": ["Taro Author"],
        "description": "BW Series Description",
        "tags": ["BW Tag"],
        "genres": ["Light Novel"],
        "confidence": 1.0,
    }
    q = await db.upsert_manual_mapping_item(
        {
            "target_type": "series",
            "target_id": "1-dd",
            "library_id": 1,
            "target_name": "Death's Daughter and the Ebony Blade",
            "providers": ["bookwalker"],
        }
    )
    q = await db.update_mapping_queue_item(
        int(q["id"]),
        {
            "status": "pending_review",
            "candidates": [bw_proposed],
            "selected_provider": "bookwalker",
            "selected_external_id": "3XABC123",
            "selected_url": "https://bookwalker.com/series/3XABC123/",
            "confidence": 1.0,
            "proposed_metadata": bw_proposed,
        },
    )

    wb_calls = []

    async def _fake_push(items, token=None):
        wb_calls.append(len(items))
        return len(items), 0

    with patch.object(rules_svc, "push_writebacks", side_effect=_fake_push):
        # 1. Approve BOOK☆WALKER -> saves link AND auto-queues MangaBaka cross-match into pending_review
        res = await svc.approve_item(int(q["id"]), merge_mode="fill_missing", apply_rules=False, writeback=True)
        assert res["status"] == "applied"
        assert res["crossmatch"]["action"] == "queued_review"
        assert res["crossmatch"]["match_source"] == "auto_url"

        # 2. Reject staged MangaBaka -> restores queue row to applied BOOK☆WALKER without losing link
        rej = await svc.reject_queue_item(int(q["id"]))
        assert rej["restored_to_applied"] is True
        assert rej["item"]["status"] == "applied"
        assert rej["item"]["selected_provider"] == "bookwalker"

        # 3. Re-run bulk cross-match with auto-apply enabled -> links MangaBaka alongside BOOK☆WALKER
        monkeypatch.setattr(settings, "mapping_auto_apply_bookwalker_mangabaka_url", True)
        cm = await svc.crossmatch_all_bookwalker_to_mangabaka()
        assert cm["auto_applied"] == 1

        links = await db.get_target_provider_links("series", "1-dd")
        assert sorted(lnk["provider"] for lnk in links) == ["bookwalker", "mangabaka"]

        # 4. Missing Books / new-volume auto-match still sees BOOK☆WALKER series link!
        bw_mapped = await db.get_mapped_bookwalker_series()
        assert any(r["target_id"] == "1-dd" for r in bw_mapped)

        # 5. Provider stats count both providers
        stats = await db.get_mapping_provider_stats()
        prov_map = {r["provider"]: r for r in stats["providers"]}
        assert prov_map["bookwalker"]["series"] == 1
        assert prov_map["mangabaka"]["series"] == 1

        # 6. Deterministic reapply merges both providers in library order with ONE writeback per book
        wb_calls.clear()
        reapp = await svc.reapply_target_links("series", "1-dd", merge_mode="fill_missing", apply_rules=False, writeback=True)
        assert reapp["providers"] == ["bookwalker", "mangabaka"]
        assert wb_calls == [1]

        # 7. Backup export & restore preserves target_provider_links
        backup_path = tmp_path / "metadata_mappings.json"
        saved = await save_mappings_file(db, backup_path)
        assert saved["target_provider_links"] == 2
        await db.delete_target_provider_link("series", "1-dd", "mangabaka")
        await restore_mappings_file(db, mode="merge", mappings_path=backup_path)
        links_after = await db.get_target_provider_links("series", "1-dd")
        assert sorted(lnk["provider"] for lnk in links_after) == ["bookwalker", "mangabaka"]

        # 8. Unlink BOOK☆WALKER removes its link + volume rows, leaves MangaBaka intact
        unl = await svc.unlink_provider("series", "1-dd", "bookwalker")
        assert unl["removed_link"] is True
        assert unl["remaining_providers"] == ["mangabaka"]

    await db.close()


@pytest.mark.asyncio
async def test_homepage_series_search_and_books_detail_modal_api(tmp_path):
    db = Database(str(tmp_path / "explorer.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Manga", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-s1", "library_id": 1, "name": "Explorer Series", "slug": "explorer", "books_count": 2},
    ])
    await db.upsert_books_batch([
        {
            "id": 10,
            "series_id": "1-s1",
            "library_id": 1,
            "name": "Explorer Vol. 01",
            "number": 1.0,
            "book_type": "CBZ",
            "page_count": 180,
            "raw_json": json.dumps({
                "id": 10,
                "metadata": {
                    "title": "Explorer Vol. 01",
                    "language": "en",
                    "publisher": "Yen Press",
                    "isbn13": "9781234567890",
                    "authors": [{"name": "Jane Doe", "role": "writer"}],
                    "genres": ["Fantasy"],
                    "tags": ["Magic"],
                    "description": "Nice book",
                },
            }),
        },
        {
            "id": 11,
            "series_id": "1-s1",
            "library_id": 1,
            "name": "Explorer Special",
            "number": 2.0,
            "book_type": "EPUB",
            "page_count": 120,
        },
    ])
    await db.upsert_target_provider_link(
        "series", "1-s1", "mangabaka", "https://mangabaka.org/manga/101", library_id=1
    )
    await db.upsert_book_provider_mappings([(10, "bookwalker", "https://bookwalker.com/volume/V1/exp-1")])

    app = FastAPI()
    app.include_router(get_admin_router(db, None, None, None))
    app.include_router(get_admin_mapping_router(db, MetadataMappingService(db, MetadataRuleService(db))))

    with patch("app.routers.admin_webui.require_admin_session", new=AsyncMock(return_value=_admin_user())):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_search = await client.get("/admin/api/series/search?query=Special")
            assert r_search.status_code == 200
            data = r_search.json()
            assert data["total"] == 1
            s = data["series"][0]
            assert s["id"] == "1-s1"
            assert sorted(p["provider"] for p in s["mapped_providers"]) == ["bookwalker", "mangabaka"]

            r_detail = await client.get("/admin/api/series/1-s1/books")
            assert r_detail.status_code == 200
            det = r_detail.json()
            assert len(det["books"]) == 2
            b10 = det["books"][0]
            assert b10["isbn"] == "9781234567890"
            assert b10["publisher"] == "Yen Press"
            links_by_prov = {l["provider"]: l for l in b10["links"]}
            assert links_by_prov["bookwalker"]["scope"] == "book"
            assert links_by_prov["mangabaka"]["scope"] == "series"

    await db.close()


@pytest.mark.asyncio
async def test_homepage_series_search_sorting_modes(tmp_path):
    db = Database(str(tmp_path / "sort.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Manga", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-a", "library_id": 1, "name": "Alpha Series", "slug": "alpha", "books_count": 1, "release_date": "2020-01-01"},
        {"id": "1-b", "library_id": 1, "name": "Bravo Series", "slug": "bravo", "books_count": 3, "release_date": "2024-06-01"},
        {"id": "1-c", "library_id": 1, "name": "Charlie Series", "slug": "charlie", "books_count": 2, "release_date": "2022-03-01"},
    ])
    await db.upsert_books_batch([
        # Alpha has an old book AND the newest added book -> should be FIRST under latest_book_desc
        {"id": 1, "series_id": "1-a", "library_id": 1, "name": "Alpha 1", "number": 1.0, "created": "2021-01-01T00:00:00Z"},
        {"id": 20, "series_id": "1-a", "library_id": 1, "name": "Alpha 2", "number": 2.0, "created": "2026-12-20T10:00:00Z"},
        # Bravo has 3 books, latest created matches Charlie's timestamp but lower id (15 < 18) -> Charlie beats Bravo on tie
        {"id": 2, "series_id": "1-b", "library_id": 1, "name": "Bravo 1", "number": 1.0, "created": "2025-05-01T00:00:00Z"},
        {"id": 3, "series_id": "1-b", "library_id": 1, "name": "Bravo 2", "number": 2.0, "created": "2025-05-02T00:00:00Z"},
        {"id": 15, "series_id": "1-b", "library_id": 1, "name": "Bravo 3", "number": 3.0, "created": "2026-12-10T10:00:00Z"},
        {"id": 18, "series_id": "1-c", "library_id": 1, "name": "Charlie 1", "number": 1.0, "created": "2026-12-10T10:00:00Z"},
    ])

    app = FastAPI()
    app.include_router(get_admin_router(db, None, None, None))

    with patch("app.routers.admin_webui.require_admin_session", new=AsyncMock(return_value=_admin_user())):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async def _ids(qs: str):
                r = await client.get(f"/admin/api/series/search{qs}")
                assert r.status_code == 200
                body = r.json()
                return [s["id"] for s in body["series"]], body["sort"]

            assert await _ids("") == (["1-a", "1-c", "1-b"], "latest_book_desc")
            assert await _ids("?sort=latest_book_asc") == (["1-b", "1-c", "1-a"], "latest_book_asc")
            assert await _ids("?sort=name_asc") == (["1-a", "1-b", "1-c"], "name_asc")
            assert await _ids("?sort=name_desc") == (["1-c", "1-b", "1-a"], "name_desc")
            assert await _ids("?sort=books_desc") == (["1-b", "1-a", "1-c"], "books_desc")
            assert await _ids("?sort=books_asc") == (["1-c", "1-a", "1-b"], "books_asc")
            assert await _ids("?sort=release_desc") == (["1-b", "1-c", "1-a"], "release_desc")
            assert await _ids("?sort=invalid_mode") == (["1-a", "1-c", "1-b"], "latest_book_desc")

    await db.close()


@pytest.mark.asyncio
async def test_series_search_migrates_legacy_books_without_release_date(tmp_path):
    legacy_db_path = tmp_path / "legacy_no_rel_date.db"
    raw = sqlite3.connect(str(legacy_db_path))
    raw.executescript(
        """
        CREATE TABLE libraries (id INTEGER PRIMARY KEY, name TEXT NOT NULL, root TEXT, organization_mode TEXT, raw_json TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE series (id TEXT PRIMARY KEY, library_id INTEGER NOT NULL, name TEXT NOT NULL, slug TEXT NOT NULL, sort_title TEXT, books_count INTEGER DEFAULT 0, created TEXT, last_modified TEXT, release_date TEXT, age_rating INTEGER, raw_json TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE books (id INTEGER PRIMARY KEY, series_id TEXT NOT NULL, library_id INTEGER NOT NULL, name TEXT NOT NULL, number REAL DEFAULT 1.0, book_type TEXT, file_path TEXT, file_size_kb INTEGER DEFAULT 0, page_count INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0, released TEXT, koreader_hash TEXT, created TEXT, last_modified TEXT, age_rating INTEGER, upstream_raw_json TEXT, raw_json TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        INSERT INTO libraries (id, name) VALUES (1, 'Manga');
        INSERT INTO series (id, library_id, name, slug, books_count) VALUES ('1-leg', 1, 'Legacy Series', 'legacy', 1);
        INSERT INTO books (id, series_id, library_id, name, number, deleted, released, created) VALUES (10, '1-leg', 1, 'Legacy Vol. 1', 1.0, 0, '2024-01-01', '2024-01-02T00:00:00Z');
        """
    )
    raw.commit()
    raw.close()

    db = Database(str(legacy_db_path))
    await db.connect()

    # Confirm migration added books.release_date
    async with db.get_db() as conn:
        cols = [r[1] for r in await (await conn.execute("PRAGMA table_info(books)")).fetchall()]
    assert "release_date" in cols

    app = FastAPI()
    app.include_router(get_admin_router(db, None, None, None))
    with patch("app.routers.admin_webui.require_admin_session", new=AsyncMock(return_value=_admin_user())):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/admin/api/series/search?sort=latest_book_desc")
            assert r.status_code == 200
            assert [s["id"] for s in r.json()["series"]] == ["1-leg"]
            r_rel = await client.get("/admin/api/series/search?sort=release_desc")
            assert r_rel.status_code == 200
            assert [s["id"] for s in r_rel.json()["series"]] == ["1-leg"]

    await db.close()


@pytest.mark.asyncio
async def test_bidirectional_auto_backlink_toggle(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mapping_auto_apply_bookwalker_mangabaka_url", False)

    db = Database(str(tmp_path / "backlink.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-s1", "library_id": 1, "name": "Death's Daughter and the Ebony Blade", "slug": "dd", "books_count": 1},
        {"id": "1-s2", "library_id": 1, "name": "Death's Daughter Copy", "slug": "dd2", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 2001,
            "series_id": "1-s1",
            "library_id": 1,
            "name": "Death's Daughter, Vol. 01",
            "number": 1.0,
            "book_type": "EPUB",
            "raw_json": json.dumps({"id": 2001, "metadata": {"title": "Vol 1", "authors": []}}),
        },
        {
            "id": 2002,
            "series_id": "1-s2",
            "library_id": 1,
            "name": "Death's Daughter Copy, Vol. 01",
            "number": 1.0,
            "book_type": "EPUB",
            "raw_json": json.dumps({"id": 2002, "metadata": {"title": "Vol 1", "authors": []}}),
        },
    ])

    mb_db = tmp_path / "mb.sqlite"
    bw_db = tmp_path / "bw.sqlite"
    _create_mock_mangabaka_db(mb_db)
    _create_mock_bookwalker_db(bw_db)

    rules_svc = MetadataRuleService(db)
    svc = MetadataMappingService(db, rules_svc)
    svc.mangabaka_manager = MangaBakaDumpManager(db_path=str(mb_db))
    svc.mangabaka_provider = MangaBakaProvider(dump_manager=svc.mangabaka_manager)
    svc.bookwalker_manager = BookWalkerDumpManager(db_path=str(bw_db))
    svc.bookwalker_provider = BookWalkerProvider(dump_manager=svc.bookwalker_manager)

    bw_proposed = {
        "provider": "bookwalker",
        "external_id": "3XABC123",
        "url": "https://bookwalker.com/series/3XABC123/",
        "title": "Death's Daughter and the Ebony Blade",
        "series_name": "Death's Daughter and the Ebony Blade",
        "authors": ["Taro Author"],
        "confidence": 1.0,
    }
    mb_proposed = {
        "provider": "mangabaka",
        "external_id": "101",
        "url": "https://mangabaka.org/novel/101",
        "title": "Death's Daughter and the Ebony Blade",
        "series_name": "Death's Daughter and the Ebony Blade",
        "authors": ["Taro Author"],
        "confidence": 1.0,
        "extra": {"links": ["https://bookwalker.com/series/3XABC123/deaths-daughter/"]},
    }

    async def _stage(sid: str, name: str, prov: str, ext_id: str, url: str, proposed: dict) -> int:
        q = await db.upsert_manual_mapping_item(
            {"target_type": "series", "target_id": sid, "library_id": 1, "target_name": name, "providers": [prov]}
        )
        await db.update_mapping_queue_item(
            int(q["id"]),
            {
                "status": "pending_review",
                "candidates": [proposed],
                "selected_provider": prov,
                "selected_external_id": ext_id,
                "selected_url": url,
                "confidence": 1.0,
                "proposed_metadata": proposed,
            },
        )
        return int(q["id"])

    # 1. Disabled: neither direction auto-backlinks
    monkeypatch.setattr(settings, "mapping_auto_crossmatch_bookwalker_mangabaka", False)
    q1 = await _stage("1-s1", "Death's Daughter", "bookwalker", "3XABC123", bw_proposed["url"], bw_proposed)
    res_bw_off = await svc.approve_item(q1, merge_mode="fill_missing", apply_rules=False, writeback=False)
    assert res_bw_off["crossmatch"] is None

    q2 = await _stage("1-s2", "Death's Daughter Copy", "mangabaka", "101", mb_proposed["url"], mb_proposed)
    res_mb_off = await svc.approve_item(q2, merge_mode="fill_missing", apply_rules=False, writeback=False)
    assert res_mb_off["crossmatch"] is None

    # 2. Enabled: MangaBaka -> BOOK☆WALKER queues BOOK☆WALKER offline, and approving it does not loop back
    monkeypatch.setattr(settings, "mapping_auto_crossmatch_bookwalker_mangabaka", True)
    q2_on = await _stage("1-s2", "Death's Daughter Copy", "mangabaka", "101", mb_proposed["url"], mb_proposed)
    res_mb_on = await svc.approve_item(q2_on, merge_mode="fill_missing", apply_rules=False, writeback=False)
    assert res_mb_on["crossmatch"] is not None
    assert res_mb_on["crossmatch"]["action"] == "queued_review"
    assert res_mb_on["crossmatch"]["match_source"] == "auto_url"

    bw_qid = int(res_mb_on["crossmatch"]["queue_id"])
    res_bw_followup = await svc.approve_item(bw_qid, merge_mode="fill_missing", apply_rules=False, writeback=False)
    assert res_bw_followup["crossmatch"]["action"] == "skipped"
    assert res_bw_followup["crossmatch"]["reason"] == "already_linked"

    # 3. Preferences API persists the new toggle
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(settings, "config_path", str(cfg_path))
    monkeypatch.setattr(settings, "mapping_auto_crossmatch_bookwalker_mangabaka", True)
    app = FastAPI()
    app.include_router(get_admin_mapping_router(db, svc))
    with patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.post(
                "/admin/api/mapping/preferences",
                json={"mapping_auto_crossmatch_bookwalker_mangabaka": False},
            )
            assert r.status_code == 200
            assert r.json()["mapping_preferences"]["mapping_auto_crossmatch_bookwalker_mangabaka"] is False
            assert json.loads(cfg_path.read_text())["mapping_auto_crossmatch_bookwalker_mangabaka"] is False

    await db.close()


def test_koakuma_weblink_extraction_and_normalization(monkeypatch):
    from app.services.metadata_providers.koakuma import KoakumaProvider, extract_koakuma_url_from_book_raw

    monkeypatch.setattr(settings, "koakuma_url", "https://koakuma.moe")
    prov = KoakumaProvider()

    assert prov.extract_gallery_id_from_url("koakuma.moe/g/92511") == "92511"
    assert prov.normalize_gallery_url("koakuma.moe/g/92511") == "https://koakuma.moe/g/92511"
    assert prov.normalize_gallery_url("https://koakuma.moe/g/92511/") == "https://koakuma.moe/g/92511"
    assert prov.normalize_gallery_url("koakuma:92511") == "https://koakuma.moe/g/92511"
    assert prov.normalize_gallery_url("https://example.com/g/92511") is None

    # comicMetadata.webLink with multiple URLs
    raw_multi = {
        "metadata": {
            "comicMetadata": {
                "webLink": "https://example.com/other, koakuma.moe/g/92511"
            }
        }
    }
    assert extract_koakuma_url_from_book_raw(raw_multi, prov) == "https://koakuma.moe/g/92511"

    # Custom koakuma_url host
    monkeypatch.setattr(settings, "koakuma_url", "https://mirror.example.org")
    custom_prov = KoakumaProvider()
    assert (
        extract_koakuma_url_from_book_raw(
            {"metadata": {"comicMetadata": {"webLink": "mirror.example.org/g/12345"}}},
            custom_prov,
        )
        == "https://mirror.example.org/g/12345"
    )
    assert extract_koakuma_url_from_book_raw({"metadata": {"comicMetadata": {"webLink": "https://other.org/book/1"}}}, custom_prov) is None


@pytest.mark.asyncio
async def test_koakuma_weblink_auto_link_and_api_endpoint(tmp_path, monkeypatch):
    from app.services.metadata_providers.base import MetadataCandidate

    db = Database(str(tmp_path / "koakuma_wl.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Doujin", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-k1", "library_id": 1, "name": "Sample Series", "slug": "sample", "books_count": 2},
    ])
    await db.upsert_books_batch([
        {
            "id": 5001,
            "series_id": "1-k1",
            "library_id": 1,
            "name": "Sample Book 1",
            "number": 1.0,
            "book_type": "CBZ",
            "raw_json": json.dumps({
                "id": 5001,
                "metadata": {
                    "title": "Sample Book 1",
                    "comicMetadata": {"webLink": "koakuma.moe/g/92511"},
                },
            }),
        },
        {
            "id": 5002,
            "series_id": "1-k1",
            "library_id": 1,
            "name": "Sample Book 2",
            "number": 2.0,
            "book_type": "CBZ",
            "raw_json": json.dumps({
                "id": 5002,
                "metadata": {
                    "title": "Sample Book 2",
                    "comicMetadata": {"webLink": "https://koakuma.moe/g/92512/"},
                },
            }),
        },
    ])

    rules_svc = MetadataRuleService(db)
    svc = MetadataMappingService(db, rules_svc)

    # 1. Without API key: skips cleanly
    monkeypatch.setattr(settings, "koakuma_api_key", "")
    monkeypatch.setattr(settings, "mapping_auto_link_koakuma_weblink", True)
    res_no_key = await svc.queue_koakuma_weblink_books(auto_start_worker=False)
    assert res_no_key["skipped_reason"] == "no_api_key"
    assert res_no_key["queued"] == 0

    # API endpoint returns 400 without API key
    app = FastAPI()
    app.include_router(get_admin_router(db, None, None, None))
    app.include_router(get_admin_mapping_router(db, svc))
    with (
        patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())),
        patch("app.routers.admin_webui.require_admin_session", new=AsyncMock(return_value=_admin_user())),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r400 = await client.post("/admin/api/mapping/scan-koakuma-weblinks")
            assert r400.status_code == 400

    # 2. With API key but toggle disabled: skips unless force=True
    monkeypatch.setattr(settings, "koakuma_api_key", "test-key-123")
    monkeypatch.setattr(settings, "mapping_auto_link_koakuma_weblink", False)
    res_disabled = await svc.queue_koakuma_weblink_books(auto_start_worker=False)
    assert res_disabled["skipped_reason"] == "disabled"
    assert res_disabled["queued"] == 0

    # 3. Enabled + API key: queues both, fetches via fetch_by_url, respects auto_apply & rejected
    monkeypatch.setattr(settings, "mapping_auto_link_koakuma_weblink", True)
    monkeypatch.setattr(settings, "mapping_auto_apply_manual_url", True)

    async def _fake_fetch(url, target_type="book", volume_number=None):
        gid = "92511" if "92511" in url else "92512"
        return MetadataCandidate(
            provider="koakuma",
            external_id=gid,
            url=f"https://koakuma.moe/g/{gid}",
            title=f"Gallery {gid}",
            authors=["Artist A"],
            tags=["tag1"],
            confidence=1.0,
            match_type="book",
        )

    res_q = await svc.queue_koakuma_weblink_books(auto_start_worker=False)
    assert res_q["matched"] == 2
    assert res_q["queued"] == 2

    q1 = await db.get_mapping_queue_item_by_target("book", "5001")
    q2 = await db.get_mapping_queue_item_by_target("book", "5002")
    assert q1 is not None and q1["status"] == "pending_fetch"
    assert q2 is not None and q2["status"] == "pending_fetch"

    # Reject q2 for 92512 -> subsequent scan must skip it
    await db.update_mapping_queue_item(int(q2["id"]), {"status": "rejected"})
    res_re = await svc.queue_koakuma_weblink_books(auto_start_worker=False)
    assert res_re["skipped_existing"] == 2
    assert res_re["queued"] == 0

    # Fetch q1 and approve (simulating auto-apply)
    with patch.object(svc.koakuma_provider, "fetch_by_url", side_effect=_fake_fetch):
        fetched = await svc.fetch_item(int(q1["id"]))
        assert fetched["status"] == "pending_review"
        assert fetched["proposed_metadata"]["extra"]["crossmatch_source"] == "weblink"
        approval = await svc.approve_item(int(q1["id"]), merge_mode="fill_missing", apply_rules=False, writeback=False)
        assert approval["status"] == "applied"

    links = await db.get_target_provider_links("book", "5001")
    assert len(links) == 1
    assert links[0]["provider"] == "koakuma"
    assert links[0]["match_source"] == "auto_weblink"

    # Homepage series search surfaces the book-level koakuma badge!
    with (
        patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())),
        patch("app.routers.admin_webui.require_admin_session", new=AsyncMock(return_value=_admin_user())),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            rs = await client.get("/admin/api/series/search")
            assert rs.status_code == 200
            provs = [p["provider"] for p in rs.json()["series"][0]["mapped_providers"]]
            assert "koakuma" in provs

            # Manual scan endpoint returns 200 with API key
            with patch.object(svc, "start_worker", return_value={"status": "started"}):
                r200 = await client.post("/admin/api/mapping/scan-koakuma-weblinks")
                assert r200.status_code == 200

    await db.close()


def test_media_type_inference_and_classification():
    from app.services.metadata_mapping import (
        classify_candidate_media_type,
        infer_media_type_from_context,
        infer_media_type_from_label,
    )
    from app.services.metadata_providers.base import MetadataCandidate

    assert infer_media_type_from_label("Light Novels") == "light_novel"
    assert infer_media_type_from_label("English LN") == "light_novel"
    assert infer_media_type_from_label("Manga") == "manga"
    assert infer_media_type_from_label("Webtoons") == "manhwa"
    assert infer_media_type_from_label("Doujinshi") == "doujinshi"
    assert infer_media_type_from_label("Books") == ""
    assert infer_media_type_from_label("My Library") == ""

    assert infer_media_type_from_context(library_name="Light Novels", genres=["Manga"]) == "light_novel"
    assert infer_media_type_from_context(library_name="Books", genres=["Fantasy", "Light Novel"]) == "light_novel"
    assert infer_media_type_from_context(library_name="Books", genres=["Light Novel", "Manga"]) == ""
    assert infer_media_type_from_context(library_name="Books", query="Overlord (Manga)") == "manga"

    c_ln = MetadataCandidate(provider="bookwalker", external_id="1", url="https://bookwalker.com/series/1", title="Foo", extra={"series_type": "Light Novel"})
    c_mg = MetadataCandidate(provider="mangabaka", external_id="2", url="https://mangabaka.org/manga/2", title="Foo", extra={"series_type": "manga"})
    c_dj = MetadataCandidate(provider="koakuma", external_id="3", url="https://koakuma.moe/g/3", title="Bar", extra={"category_slug": "doujinshi"})
    assert classify_candidate_media_type(c_ln) == "light_novel"
    assert classify_candidate_media_type(c_mg) == "manga"
    assert classify_candidate_media_type(c_dj) == "doujinshi"


@pytest.mark.asyncio
async def test_manual_search_auto_media_type_filtering(tmp_path):
    from app.services.metadata_providers.base import MetadataCandidate

    db = Database(str(tmp_path / "mtype_filter.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])

    rules_svc = MetadataRuleService(db)
    svc = MetadataMappingService(db, rules_svc)

    mixed_results = [
        MetadataCandidate(provider="bookwalker", external_id="LN1", url="https://bookwalker.com/series/LN1", title="Ascendance (Light Novel)", genres=["Light Novel"], confidence=0.95, extra={"series_type": "Light Novel"}),
        MetadataCandidate(provider="bookwalker", external_id="MG1", url="https://bookwalker.com/series/MG1", title="Ascendance (Manga)", genres=["Manga"], confidence=0.94, extra={"series_type": "Manga"}),
        MetadataCandidate(provider="bookwalker", external_id="LN2", url="https://bookwalker.com/series/LN2", title="Ascendance Side Story", genres=["Light Novel"], confidence=0.80, extra={"series_type": "Light Novel"}),
    ]

    app = FastAPI()
    app.include_router(get_admin_mapping_router(db, svc))

    with (
        patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())),
        patch.object(svc.providers["bookwalker"], "search", new=AsyncMock(return_value=mixed_results)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # auto detects "Light Novels" library -> filters to light_novel only
            r_auto = await client.post(
                "/admin/api/mapping/manual-search",
                json={
                    "target_type": "series",
                    "query": "Ascendance",
                    "library_id": 1,
                    "providers": ["bookwalker"],
                    "media_type": "auto",
                },
            )
            assert r_auto.status_code == 200
            body = r_auto.json()
            assert body["detected_media_type"] == "light_novel"
            assert body["media_type"] == "light_novel"
            assert [c["external_id"] for c in body["results"]] == ["LN1", "LN2"]
            assert body["hidden_count"] == 1
            assert body["type_counts"] == {"light_novel": 2, "manga": 1}
            assert len(body["all_results"]) == 3

            # explicit all (or omitted media_type) returns all results
            r_all = await client.post(
                "/admin/api/mapping/manual-search",
                json={
                    "target_type": "series",
                    "query": "Ascendance",
                    "library_id": 1,
                    "providers": ["bookwalker"],
                    "media_type": "all",
                },
            )
            assert r_all.status_code == 200
            assert len(r_all.json()["results"]) == 3

    await db.close()


@pytest.mark.asyncio
async def test_hanashi_provider_volume_mapping_and_isbn_dash_stripping(tmp_path):
    import httpx
    from app.services.mapper import KomgaMapper
    from app.services.metadata_mapping import _apply_extra_writeback_fields, merge_candidate_into_book_raw
    from app.services.metadata_providers.base import MetadataCandidate
    from app.services.metadata_providers.hanashi import HanashiMediaProvider

    # 1. URL parsing & shorthand
    prov = HanashiMediaProvider()
    assert prov.parse_url_info("https://hanashi.media/series/tsukimichi") == ("series", "tsukimichi")
    assert prov.parse_url_info("hanashi.media/ebooks/tsukimichi-vol-1") == ("volume", "tsukimichi-vol-1")
    assert prov.parse_url_info("hanashi:series:tsukimichi") == ("series", "tsukimichi")
    assert prov.parse_url_info("hanashi:ebook:tsukimichi-vol-1") == ("volume", "tsukimichi-vol-1")
    assert prov.parse_url_info("https://hanashi.media/ebooks/cover?id=123") is None

    # 2. Mock SvelteKit __data.json payloads (series + vol-1 + sitemap)
    series_data_json = {
        "type": "data",
        "nodes": [
            {"type": "data", "data": [{"loginURL": 1}, "https://example.com"]},
            {
                "type": "data",
                "data": [
                    {"initial": 1},
                    {"title": 2, "description": 3, "entries": 4, "seriesStatus": 5},
                    "Tsukimichi",
                    "Makoto Misumi synopsis",
                    [6, 13],
                    "ongoing",
                    {"order": 7, "vol": 7, "ebook": 8},
                    1,
                    {"at": 9, "title": 10, "release": 11, "authors": 12, "categories": 19, "nsfw": 20},
                    "tsukimichi-vol-1",
                    "Tsukimichi - Vol. 1",
                    ["Date", "2024-03-30T00:00:00.000Z"],
                    [18],
                    {"order": 14, "vol": 14, "ebook": 15},
                    2,
                    {"at": 16, "title": 17, "release": 11, "authors": 12, "categories": 19, "nsfw": 20},
                    "tsukimichi-vol-2",
                    "Tsukimichi - Vol. 2",
                    "Kei Azumi",
                    [21],
                    False,
                    "isekai",
                ],
            },
        ],
    }
    vol1_data_json = {
        "type": "data",
        "nodes": [
            {"type": "data", "data": [{"loginURL": 1}, "https://example.com"]},
            {
                "type": "data",
                "data": [
                    {"initial": 1},
                    {
                        "title": 2,
                        "isbn": 3,
                        "description": 4,
                        "language": 5,
                        "authors": 6,
                        "categories": 7,
                        "keywords": 8,
                        "release": 9,
                        "nsfw": 10,
                        "credits": 11,
                        "series": 12,
                    },
                    "Tsukimichi - Vol. 1",
                    "978-1-961788-14-5",
                    "Volume 1 description",
                    "en",
                    [13],
                    [14],
                    [15],
                    ["Date", "2024-03-30T00:00:00.000Z"],
                    False,
                    [16],
                    {"at": 17, "title": 18},
                    "Kei Azumi",
                    "isekai",
                    "magic",
                    {"contribution": 19, "contributor": 20},
                    "tsukimichi",
                    "Tsukimichi",
                    "illustrator",
                    "Mitsuaki Matsumoto",
                ],
            },
        ],
    }
    sitemap_xml = (
        '<?xml version="1.0"?><urlset>'
        "<url><loc>https://hanashi.media/series/tsukimichi</loc></url>"
        "<url><loc>https://hanashi.media/ebooks/tsukimichi-vol-1</loc></url>"
        "</urlset>"
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/series/tsukimichi/__data.json":
            return httpx.Response(200, json=series_data_json)
        if p == "/ebooks/tsukimichi-vol-1/__data.json":
            return httpx.Response(200, json=vol1_data_json)
        if p == "/sitemap.xml":
            return httpx.Response(200, text=sitemap_xml)
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), base_url="https://hanashi.media")
    prov = HanashiMediaProvider(http_client=mock_client, min_request_interval=0.0)

    # 3. Direct volume & series fetch strips dashes from ISBN
    vol_cand = await prov.fetch_by_url("https://hanashi.media/ebooks/tsukimichi-vol-1")
    assert vol_cand is not None
    assert vol_cand.isbn == "9781961788145"
    assert vol_cand.publisher == "Hanashi Media"
    assert "Kei Azumi" in vol_cand.authors and "Mitsuaki Matsumoto" in vol_cand.authors
    assert "Light Novel" in vol_cand.genres and "Isekai" in vol_cand.genres
    assert vol_cand.published_date == "2024-03-30"

    hits = await prov.search("Tsukimichi", target_type="series", limit=3)
    assert len(hits) == 1 and hits[0].external_id == "tsukimichi"

    # 4. Global ISBN dash stripping (MetadataCandidate + merge + writeback + Komga mapper)
    dashed_cand = MetadataCandidate(
        provider="hanashi",
        external_id="x",
        url="https://hanashi.media/ebooks/x",
        title="X",
        isbn="978-1-961788-14-5",
    )
    assert dashed_cand.isbn == "9781961788145"

    existing_dashed = {"id": 1, "metadata": {"title": "Old", "isbn13": "978-1-961788-14-5"}}
    merged = merge_candidate_into_book_raw(existing_dashed, dashed_cand.to_dict(), merge_mode="overwrite")
    assert merged["metadata"]["isbn13"] == "9781961788145"
    wb_meta = {}
    _apply_extra_writeback_fields(
        wb_meta,
        {"published_date": "", "isbn": "9781961788145"},
        {"published_date": "", "isbn": "9781961788145"},
        baseline_raw=existing_dashed,
    )
    assert wb_meta["isbn13"] == "9781961788145"

    mapped_dto = KomgaMapper.to_book_dto(
        {
            "id": 1,
            "series_id": "s1",
            "library_id": 1,
            "name": "Old",
            "raw_json": json.dumps(existing_dashed),
        }
    )
    assert mapped_dto.metadata.isbn == "9781961788145"

    # 5. End-to-end Hanashi series -> volume mapping plan & apply
    db = Database(str(tmp_path / "hanashi.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-tsu", "library_id": 1, "name": "Tsukimichi", "slug": "tsukimichi", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 7001,
            "series_id": "1-tsu",
            "library_id": 1,
            "name": "Tsukimichi, Vol. 01",
            "number": 1.0,
            "book_type": "EPUB",
            "raw_json": json.dumps({"id": 7001, "metadata": {"title": "Tsukimichi, Vol. 01"}}),
        }
    ])

    svc = MetadataMappingService(db, MetadataRuleService(db))
    svc.hanashi_provider = prov
    svc.providers["hanashi"] = prov

    mm = await svc.manual_match_by_url("series", "1-tsu", "https://hanashi.media/series/tsukimichi")
    assert mm["needs_bookwalker_series_mapping"] is True
    qid = int(mm["item"]["id"])

    plan = await svc.get_bookwalker_series_mapping_plan(qid)
    assert plan["provider"] == "hanashi"
    assert plan["books"][0]["suggested_url"] == "https://hanashi.media/ebooks/tsukimichi-vol-1"

    applied = await svc.apply_bookwalker_series_mapping(
        queue_id=qid,
        mappings=[{"book_id": 7001, "url": "https://hanashi.media/ebooks/tsukimichi-vol-1"}],
        merge_mode="fill_missing",
        apply_rules=False,
        writeback=False,
    )
    assert applied["status"] == "applied"
    saved_map = await db.get_book_provider_mappings_for_series("1-tsu", "hanashi")
    assert saved_map[7001] == "https://hanashi.media/ebooks/tsukimichi-vol-1"
    b7001 = await db.get_book_by_id(7001)
    assert json.loads(b7001["raw_json"])["metadata"]["isbn13"] == "9781961788145"

    await mock_client.aclose()
    await db.close()


@pytest.mark.asyncio
async def test_manual_catalog_publisher_filter(tmp_path):
    db = Database(str(tmp_path / "pub_filter.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-p1", "library_id": 1, "name": "Hanashi Title", "slug": "p1", "books_count": 1, "raw_json": json.dumps({"publisher": "Hanashi Media"})},
        {"id": "1-p2", "library_id": 1, "name": "JNC Title", "slug": "p2", "books_count": 1, "raw_json": json.dumps({"publisher": "J-Novel Club"})},
        {"id": "1-p3", "library_id": 1, "name": "No Pub Title", "slug": "p3", "books_count": 1, "raw_json": json.dumps({})},
    ])
    await db.upsert_books_batch([
        {"id": 1, "series_id": "1-p1", "library_id": 1, "name": "Hanashi Vol 1", "number": 1.0, "raw_json": json.dumps({"metadata": {"publisher": "Hanashi Media"}})},
        {"id": 2, "series_id": "1-p2", "library_id": 1, "name": "JNC Vol 1", "number": 1.0, "raw_json": json.dumps({"metadata": {"publisher": "J-Novel Club"}})},
        {"id": 3, "series_id": "1-p3", "library_id": 1, "name": "No Pub Vol 1", "number": 1.0, "raw_json": json.dumps({"metadata": {}})},
    ])

    app = FastAPI()
    svc = MetadataMappingService(db, MetadataRuleService(db))
    app.include_router(get_admin_mapping_router(db, svc))

    with patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_s = await client.get("/admin/api/mapping/catalog?target_type=series&publisher=Hanashi+Media")
            assert r_s.status_code == 200
            assert [i["target_id"] for i in r_s.json()["items"]] == ["1-p1"]

            r_sn = await client.get("/admin/api/mapping/catalog?target_type=series&publisher=__none__")
            assert r_sn.status_code == 200
            assert [i["target_id"] for i in r_sn.json()["items"]] == ["1-p3"]

            r_b = await client.get("/admin/api/mapping/catalog?target_type=book&publisher=J-Novel+Club")
            assert r_b.status_code == 200
            assert [i["target_id"] for i in r_b.json()["items"]] == ["2"]

            r_bn = await client.get("/admin/api/mapping/catalog?target_type=book&publisher=__none__")
            assert r_bn.status_code == 200
            assert [i["target_id"] for i in r_bn.json()["items"]] == ["3"]

    await db.close()


def test_provider_priority_normalizers_and_config_roundtrip(tmp_path, monkeypatch):
    from app.config import (
        Settings,
        normalize_mapping_field_provider_priority,
        normalize_mapping_provider_priority,
    )

    assert normalize_mapping_provider_priority(["BookWalker", "mangabaka", "bookwalker", "invalid"]) == [
        "bookwalker",
        "mangabaka",
    ]
    assert normalize_mapping_provider_priority('["hanashi", "jnovel", "bogus"]') == ["hanashi", "jnovel"]
    assert normalize_mapping_provider_priority("koakuma, mangabaka, koakuma, unknown") == ["koakuma", "mangabaka"]
    assert normalize_mapping_provider_priority("") == []
    assert normalize_mapping_provider_priority(None) == []

    assert normalize_mapping_field_provider_priority(
        {
            "Description": ["BookWalker", "hanashi", "bookwalker", "unknown"],
            "genres": "mangabaka, bookwalker",
            "publisher": "jnovel",
            "invalid_field": ["bookwalker"],
            "tags": [],
        }
    ) == {
        "description": ["bookwalker", "hanashi"],
        "genres": ["mangabaka", "bookwalker"],
        "publisher": ["jnovel"],
    }
    assert normalize_mapping_field_provider_priority('{"age_rating": ["mangabaka"]}') == {
        "age_rating": ["mangabaka"]
    }
    assert normalize_mapping_field_provider_priority("not-json") == {}

    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))
    monkeypatch.setenv("MAPPING_PROVIDER_PRIORITY", "bookwalker,mangabaka")
    monkeypatch.setenv("MAPPING_FIELD_PROVIDER_PRIORITY", '{"description":["hanashi","bookwalker"],"genres":["mangabaka"]}')
    s1 = Settings(config_path=str(cfg_file))
    assert s1.mapping_provider_priority == ["bookwalker", "mangabaka"]
    assert s1.mapping_field_provider_priority == {
        "description": ["hanashi", "bookwalker"],
        "genres": ["mangabaka"],
    }

    s1.save_config_file({
        "mapping_provider_priority": ["mangabaka", "bookwalker"],
        "mapping_field_provider_priority": {"publisher": ["jnovel"]},
    })
    s2 = Settings(config_path=str(cfg_file))
    assert s2.mapping_provider_priority == ["mangabaka", "bookwalker"]
    assert s2.mapping_field_provider_priority == {"publisher": ["jnovel"]}


def test_resolve_provider_order_and_per_field_merge_precedence(monkeypatch):
    from app.services.metadata_mapping import (
        merge_candidates_into_book_raw,
        resolve_provider_order_for_library,
    )

    monkeypatch.setattr(settings, "mapping_library_providers", {"1": ["jnovel", "openlibrary"]})
    monkeypatch.setattr(settings, "mapping_provider_priority", [])
    monkeypatch.setattr(settings, "mapping_field_provider_priority", {})
    monkeypatch.setattr(settings, "mapping_provider_field_modes", {})

    # Backwards-compatible fallback to mapping_library_providers when priority settings are empty
    assert resolve_provider_order_for_library(1)[:2] == ["jnovel", "openlibrary"]

    # Global priority overrides library search order
    monkeypatch.setattr(settings, "mapping_provider_priority", ["mangabaka", "bookwalker"])
    assert resolve_provider_order_for_library(1)[:4] == ["mangabaka", "bookwalker", "jnovel", "openlibrary"]

    # Per-field override beats global priority for that field only
    monkeypatch.setattr(
        settings,
        "mapping_field_provider_priority",
        {
            "description": ["bookwalker", "mangabaka"],
            "publisher": ["bookwalker"],
            "age_rating": ["mangabaka"],
        },
    )
    assert resolve_provider_order_for_library(1, field="description")[:2] == ["bookwalker", "mangabaka"]
    assert resolve_provider_order_for_library(1, field="genres")[:2] == ["mangabaka", "bookwalker"]

    bw = {
        "provider": "bookwalker",
        "description": "BW Desc",
        "publisher": "BW Press",
        "genres": ["BW Genre"],
        "tags": ["BW Tag"],
        "age_rating": 13,
        "content_rating": "TEEN",
    }
    mb = {
        "provider": "mangabaka",
        "description": "MB Desc",
        "publisher": "MB Press",
        "genres": ["MB Genre"],
        "tags": ["MB Tag"],
        "age_rating": 18,
        "content_rating": "MATURE",
        "isbn": "978-1-23456-789-7",
    }

    # Overwrite mode: different providers win different fields on the same book; lower fills gaps (isbn)
    merged_ow = merge_candidates_into_book_raw(
        {"metadata": {"title": "Book"}},
        [mb, bw],
        merge_mode="overwrite",
        field_modes={"tags": "merge"},
        library_id=1,
    )
    m = merged_ow["metadata"]
    assert m["description"] == "BW Desc"
    assert m["publisher"] == "BW Press"
    assert m["genres"] == ["MB Genre"]
    assert m["ageRating"] == 18
    assert m["contentRating"] == "MATURE"
    assert m["isbn13"] == "9781234567897"
    assert set(m["tags"]) == {"MB Tag", "BW Tag"}

    # Fill-missing mode: higher-precedence provider supersedes lower-precedence baseline value
    # while unrelated custom Grimmory edits remain protected
    baseline = {
        "metadata": {
            "description": "MB Desc",  # matches lower-precedence MB -> BW should supersede!
            "publisher": "My Custom Publisher",  # custom edit -> must NOT be clobbered!
            "genres": ["BW Genre"],  # matches lower-precedence BW -> MB should supersede!
        }
    }
    merged_fm = merge_candidates_into_book_raw(
        baseline,
        [mb, bw],
        merge_mode="fill_missing",
        library_id=1,
    )
    mfm = merged_fm["metadata"]
    assert mfm["description"] == "BW Desc"
    assert mfm["publisher"] == "My Custom Publisher"
    assert mfm["genres"] == ["MB Genre"]

    # Per-provider ignore lets the lower-precedence provider fill the ignored field
    monkeypatch.setattr(settings, "mapping_provider_field_modes", {"bookwalker": {"description": "ignore"}})
    merged_ign = merge_candidates_into_book_raw(
        {"metadata": {}},
        [bw, mb],
        merge_mode="overwrite",
        library_id=1,
    )
    assert merged_ign["metadata"]["description"] == "MB Desc"

    # Lower-precedence merge still appends tags & takes higher ageRating without wiping higher-precedence fields
    monkeypatch.setattr(
        settings,
        "mapping_provider_field_modes",
        {"bookwalker": {"tags": "merge"}, "mangabaka": {"age_rating": "merge"}},
    )
    monkeypatch.setattr(settings, "mapping_field_provider_priority", {"tags": ["mangabaka", "bookwalker"], "age_rating": ["bookwalker", "mangabaka"]})
    merged_mix = merge_candidates_into_book_raw(
        {"metadata": {}},
        [bw, mb],
        merge_mode="overwrite",
        library_id=1,
    )
    assert merged_mix["metadata"]["tags"] == ["MB Tag", "BW Tag"]
    assert merged_mix["metadata"]["ageRating"] == 18


@pytest.mark.asyncio
async def test_service_and_api_per_field_provider_precedence_and_badge_order(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mapping_auto_crossmatch_bookwalker_mangabaka", False)
    monkeypatch.setattr(settings, "mapping_provider_field_modes", {})
    monkeypatch.setattr(settings, "mapping_field_modes", {**settings.mapping_field_modes, "genres": "fill_missing", "tags": "merge"})
    monkeypatch.setattr(settings, "mapping_library_providers", {})
    monkeypatch.setattr(settings, "mapping_provider_priority", ["mangabaka", "bookwalker"])
    monkeypatch.setattr(
        settings,
        "mapping_field_provider_priority",
        {"description": ["bookwalker", "mangabaka"], "publisher": ["bookwalker", "mangabaka"]},
    )

    db = Database(str(tmp_path / "prio_e2e.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-prio", "library_id": 1, "name": "Precedence Chronicles", "slug": "prio", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 9001,
            "series_id": "1-prio",
            "library_id": 1,
            "name": "Precedence Chronicles Vol. 1",
            "number": 1.0,
            "book_type": "EPUB",
            "raw_json": json.dumps({"id": 9001, "metadata": {"title": "Vol 1"}}),
        }
    ])

    bw_meta = {
        "provider": "bookwalker",
        "external_id": "BW1",
        "url": "https://bookwalker.com/series/BW1/",
        "title": "Precedence Chronicles",
        "description": "BW Description",
        "publisher": "BW Publisher",
        "genres": ["BW Genre"],
        "tags": ["BW Tag"],
        "age_rating": 13,
        "confidence": 1.0,
    }
    mb_meta = {
        "provider": "mangabaka",
        "external_id": "123",
        "url": "https://mangabaka.org/manga/123",
        "title": "Precedence Chronicles",
        "description": "MB Description",
        "publisher": "MB Publisher",
        "genres": ["MB Genre"],
        "tags": ["MB Tag"],
        "age_rating": 17,
        "confidence": 1.0,
    }

    await db.upsert_target_provider_link(
        "series", "1-prio", "bookwalker", bw_meta["url"], library_id=1, proposed_metadata=bw_meta
    )

    rules_svc = MetadataRuleService(db)
    svc = MetadataMappingService(db, rules_svc)

    q = await db.upsert_manual_mapping_item({
        "target_type": "series",
        "target_id": "1-prio",
        "library_id": 1,
        "target_name": "Precedence Chronicles",
        "providers": ["mangabaka"],
    })
    q = await db.update_mapping_queue_item(
        int(q["id"]),
        {
            "status": "pending_review",
            "candidates": [mb_meta],
            "selected_provider": "mangabaka",
            "selected_external_id": "123",
            "selected_url": mb_meta["url"],
            "confidence": 1.0,
            "proposed_metadata": mb_meta,
        },
    )

    # Preview respects both per-field overrides (BW wins description/publisher) and global priority (MB wins genres/age_rating)
    prev = await svc.preview_approval(
        int(q["id"]), merge_mode="overwrite", field_modes={"tags": "merge"}, apply_rules=False
    )
    assert prev["after"]["description"] == "BW Description"
    assert prev["after"]["publisher"] == "BW Publisher"
    assert prev["after"]["genres"] == ["MB Genre"]
    assert prev["after"]["age_rating"] == 17
    assert set(prev["after"]["tags"]) == {"MB Tag", "BW Tag"}

    # Approve merges deterministically with both links
    app_res = await svc.approve_item(
        int(q["id"]), merge_mode="overwrite", field_modes={"tags": "merge"}, apply_rules=False, writeback=False
    )
    assert app_res["status"] == "applied"
    b = await db.get_book_by_id(9001)
    bm = json.loads(b["raw_json"])["metadata"]
    assert bm["description"] == "BW Description"
    assert bm["publisher"] == "BW Publisher"
    assert bm["genres"] == ["MB Genre"]
    assert bm["ageRating"] == 17
    assert set(bm["tags"]) == {"MB Tag", "BW Tag"}

    # Flip per-field precedence and reapply -> description swaps to MB, genres swaps to BW
    monkeypatch.setattr(settings, "mapping_field_provider_priority", {"description": ["mangabaka"], "genres": ["bookwalker"]})
    reapp = await svc.reapply_target_links(
        "series", "1-prio", merge_mode="overwrite", field_modes={"tags": "merge"}, apply_rules=False, writeback=False
    )
    assert reapp["providers"] == ["mangabaka", "bookwalker"]
    b2 = await db.get_book_by_id(9001)
    bm2 = json.loads(b2["raw_json"])["metadata"]
    assert bm2["description"] == "MB Description"
    assert bm2["genres"] == ["BW Genre"]
    assert bm2["publisher"] == "MB Publisher"

    # Rejecting/unlinking falls back to highest global precedence
    cfg_path = tmp_path / "cfg_api.json"
    orig_cfg = settings.config_path
    monkeypatch.setattr(settings, "config_path", str(cfg_path))
    app = FastAPI()
    app.include_router(get_admin_router(db, None, None, None))
    app.include_router(get_admin_mapping_router(db, svc))

    with (
        patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())),
        patch("app.routers.admin_webui.require_admin_session", new=AsyncMock(return_value=_admin_user())),
        patch("app.routers.admin_mapping.AuthService.get_current_user_optional", new=AsyncMock(return_value=_admin_user())),
        patch("app.routers.admin_webui.AuthService.get_current_user_optional", new=AsyncMock(return_value=_admin_user())),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Verify badge ordering follows global priority (mangabaka before bookwalker)
            cat_res = await client.get("/admin/api/mapping/catalog?target_type=series")
            assert cat_res.status_code == 200
            assert [lp["provider"] for lp in cat_res.json()["items"][0]["linked_providers"]] == ["mangabaka", "bookwalker"]

            srch_res = await client.get("/admin/api/series/search")
            assert srch_res.status_code == 200
            assert [mp["provider"] for mp in srch_res.json()["series"][0]["mapped_providers"]] == ["mangabaka", "bookwalker"]

            det_res = await client.get("/admin/api/series/1-prio/books")
            assert det_res.status_code == 200
            assert [mp["provider"] for mp in det_res.json()["series"]["mapped_providers"]] == ["mangabaka", "bookwalker"]
            assert [mp["provider"] for mp in det_res.json()["books"][0]["links"]] == ["mangabaka", "bookwalker"]

            # Save flipped global & per-field priority via API and verify badge order flips
            pref_res = await client.post(
                "/admin/api/mapping/preferences",
                json={
                    "mapping_provider_priority": ["bookwalker", "mangabaka"],
                    "mapping_field_provider_priority": {"description": ["hanashi", "bookwalker"]},
                },
            )
            assert pref_res.status_code == 200
            prefs = pref_res.json()["mapping_preferences"]
            assert prefs["mapping_provider_priority"] == ["bookwalker", "mangabaka"]
            assert prefs["mapping_field_provider_priority"] == {"description": ["hanashi", "bookwalker"]}

            cat_res2 = await client.get("/admin/api/mapping/catalog?target_type=series")
            assert [lp["provider"] for lp in cat_res2.json()["items"][0]["linked_providers"]] == ["bookwalker", "mangabaka"]

            srch_res2 = await client.get("/admin/api/series/search")
            assert [mp["provider"] for mp in srch_res2.json()["series"][0]["mapped_providers"]] == ["bookwalker", "mangabaka"]

            # Both admin pages render the new precedence UI controls
            map_html = await client.get("/mapping")
            assert map_html.status_code == 200
            assert "Provider Precedence (When Multiple Are Mapped)" in map_html.text
            assert "pref-field-provider-priority-table" in map_html.text
            assert "pref-provider-priority-list" in map_html.text

            set_html = await client.get("/admin/settings")
            assert set_html.status_code == 200
            assert "Provider Precedence (When Multiple Are Mapped)" in set_html.text
            assert "settings-field-provider-priority-table" in set_html.text
            assert "settings-provider-priority-list" in set_html.text

    monkeypatch.setattr(settings, "config_path", orig_cfg)
    await db.close()


@pytest.mark.asyncio
async def test_apply_bookwalker_series_mapping_respects_per_field_precedence(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mapping_auto_crossmatch_bookwalker_mangabaka", False)
    monkeypatch.setattr(settings, "mapping_provider_field_modes", {})
    monkeypatch.setattr(settings, "mapping_field_modes", {**settings.mapping_field_modes, "genres": "fill_missing", "tags": "merge"})
    monkeypatch.setattr(settings, "mapping_library_providers", {})
    monkeypatch.setattr(settings, "mapping_provider_priority", ["mangabaka", "bookwalker"])
    monkeypatch.setattr(
        settings,
        "mapping_field_provider_priority",
        {"description": ["bookwalker", "mangabaka"], "published_date": ["bookwalker", "mangabaka"]},
    )

    db = Database(str(tmp_path / "bw_series_prio.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-bws", "library_id": 1, "name": "Series Prio Test", "slug": "bws", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 8001,
            "series_id": "1-bws",
            "library_id": 1,
            "name": "Series Prio Test Vol. 1",
            "number": 1.0,
            "book_type": "EPUB",
            "raw_json": json.dumps({"id": 8001, "metadata": {"title": "Vol 1"}}),
        }
    ])

    mb_meta = {
        "provider": "mangabaka",
        "external_id": "777",
        "url": "https://mangabaka.org/manga/777",
        "title": "Series Prio Test",
        "description": "MB Desc",
        "publisher": "MB Pub",
        "genres": ["MB Genre"],
        "published_date": "2020-01-01",
    }
    await db.upsert_target_provider_link(
        "series", "1-bws", "mangabaka", mb_meta["url"], library_id=1, proposed_metadata=mb_meta
    )

    svc = MetadataMappingService(db, MetadataRuleService(db))
    q = await db.upsert_manual_mapping_item({
        "target_type": "series",
        "target_id": "1-bws",
        "library_id": 1,
        "target_name": "Series Prio Test",
        "providers": ["bookwalker"],
    })
    q = await db.update_mapping_queue_item(
        int(q["id"]),
        {
            "status": "pending_review",
            "selected_provider": "bookwalker",
            "selected_external_id": "S777",
            "selected_url": "https://bookwalker.com/series/S777/",
            "proposed_metadata": {"provider": "bookwalker", "tags": ["BW Series Tag"], "genres": ["BW Genre"]},
        },
    )

    from app.services.metadata_providers.base import MetadataCandidate

    fake_vol = MetadataCandidate(
        provider="bookwalker",
        external_id="V1",
        url="https://bookwalker.com/volume/V1/test",
        title="Series Prio Test Vol. 1",
        description="BW Vol Desc",
        publisher="BW Pub",
        genres=["BW Genre"],
        published_date="2024-06-15",
    )
    with patch.object(svc.bookwalker_provider, "fetch_by_url", new=AsyncMock(return_value=fake_vol)):
        res = await svc.apply_bookwalker_series_mapping(
            queue_id=int(q["id"]),
            mappings=[{"book_id": 8001, "url": "https://bookwalker.com/volume/V1/test"}],
            merge_mode="overwrite",
            apply_rules=False,
            writeback=False,
        )
    assert res["status"] == "applied"
    b = await db.get_book_by_id(8001)
    bm = json.loads(b["raw_json"])["metadata"]
    assert bm["description"] == "BW Vol Desc"
    assert bm["publishedDate"] == "2024-06-15"
    assert bm["publisher"] == "MB Pub"
    assert bm["genres"] == ["MB Genre"]

    await db.close()


@pytest.mark.asyncio
async def test_provider_registry_single_registration_extensibility(tmp_path):
    from app.config import (
        normalize_mapping_field_provider_priority,
        normalize_mapping_library_providers,
        normalize_mapping_provider_priority,
    )
    from app.services.metadata_providers import (
        BaseMetadataProvider,
        MetadataCandidate,
        get_default_provider_names,
        get_provider_descriptors,
        get_provider_labels,
        get_provider_names,
        get_series_volume_mapping_provider_names,
        register_provider,
        unregister_provider,
    )

    assert "hanashi" in get_provider_names()
    assert set(get_default_provider_names()) == {"mangabaka", "jnovel", "bookwalker"}
    assert get_provider_labels()["bookwalker"] == "BOOK☆WALKER"
    assert set(get_series_volume_mapping_provider_names()) == {"bookwalker", "hanashi", "jncnina", "amazon"}
    assert any(d["name"] == "hanashi" and d["supports_series_volume_mapping"] for d in get_provider_descriptors())

    closed_flag = {"closed": False}

    class DemoPressProvider(BaseMetadataProvider):
        name = "demopress"
        label = "Demo Press"
        url_prefixes = ("demopress:",)
        domain_hint = "demopress.example"
        supported_target_types = ("series", "book")
        default_enabled = False
        manual_search_order = 25
        supports_series_volume_mapping = True

        @staticmethod
        def parse_url_info(url: str):
            raw = str(url or "").strip().lower()
            if raw.startswith("demopress:series:") or "/series/" in raw:
                return ("series", raw.rsplit("/", 1)[-1].rsplit(":", 1)[-1])
            if raw.startswith("demopress:volume:") or "/volume/" in raw:
                return ("volume", raw.rsplit("/", 1)[-1].rsplit(":", 1)[-1])
            return None

        def supports_url(self, url: str) -> bool:
            low = str(url or "").strip().lower()
            return low.startswith("demopress:") or "demopress.example/" in low

        async def search(self, query: str, target_type: str = "series", volume_number=None, limit: int = 5):
            return [
                MetadataCandidate(
                    provider="demopress",
                    external_id="demo-1",
                    url="https://demopress.example/series/demo-1",
                    title=query,
                    series_name=query,
                    publisher="Demo Press",
                    confidence=0.95,
                )
            ]

        async def fetch_by_url(self, url: str, target_type: str = "series", volume_number=None):
            info = self.parse_url_info(url)
            if not info:
                return None
            kind, eid = info
            return MetadataCandidate(
                provider="demopress",
                external_id=eid,
                url=f"https://demopress.example/{kind}/{eid}",
                title="Demo Series" if kind == "series" else "Demo Vol. 1",
                series_name="Demo Series",
                publisher="Demo Press",
                isbn="" if kind == "series" else "978-1-55555-555-0",
                confidence=1.0,
                match_type=kind,
            )

        async def fetch_series_entries(self, series_url: str):
            return {
                "series_candidate": await self.fetch_by_url(series_url, target_type="series"),
                "entries": [
                    {
                        "kind": "volume",
                        "external_id": "v1",
                        "url": "https://demopress.example/volume/v1",
                        "label": "Demo Vol. 1",
                        "number": 1.0,
                    }
                ],
            }

        async def close(self) -> None:
            closed_flag["closed"] = True

    register_provider(DemoPressProvider)
    db = Database(str(tmp_path / "demo_registry.db"))
    try:
        assert "demopress" in get_provider_names()
        assert get_provider_labels()["demopress"] == "Demo Press"
        assert "demopress" in get_series_volume_mapping_provider_names()
        assert normalize_mapping_library_providers({"1": ["demopress", "bogus"]}) == {"1": ["demopress"]}
        assert normalize_mapping_provider_priority(["demopress", "bookwalker"]) == ["demopress", "bookwalker"]
        assert normalize_mapping_field_provider_priority({"isbn": ["demopress"]}) == {"isbn": ["demopress"]}

        await db.connect()
        await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
        await db.upsert_series_batch([
            {"id": "1-demo", "library_id": 1, "name": "Demo Series", "slug": "demo", "books_count": 1},
        ])
        await db.upsert_books_batch([
            {
                "id": 9901,
                "series_id": "1-demo",
                "library_id": 1,
                "name": "Demo Vol. 1",
                "number": 1.0,
                "book_type": "EPUB",
                "raw_json": json.dumps({"id": 9901, "metadata": {"title": "Demo Vol. 1"}}),
            }
        ])

        svc = MetadataMappingService(db, MetadataRuleService(db))
        assert "demopress" in svc.providers

        # Direct shorthand URL routes automatically through registry & triggers volume mapping
        mm = await svc.manual_match_by_url("series", "1-demo", "demopress:series:demo-1")
        assert mm["needs_bookwalker_series_mapping"] is True
        qid = int(mm["item"]["id"])

        plan = await svc.get_bookwalker_series_mapping_plan(qid)
        assert plan["provider"] == "demopress"
        assert plan["books"][0]["suggested_url"] == "https://demopress.example/volume/v1"

        applied = await svc.apply_bookwalker_series_mapping(
            queue_id=qid,
            mappings=[{"book_id": 9901, "url": "https://demopress.example/volume/v1"}],
            merge_mode="fill_missing",
            apply_rules=False,
            writeback=False,
        )
        assert applied["status"] == "applied"
        saved_map = await db.get_book_provider_mappings_for_series("1-demo", "demopress")
        assert saved_map[9901] == "https://demopress.example/volume/v1"

        # Unlink cleans up both series link and per-volume mappings generically
        unl = await svc.unlink_provider("series", "1-demo", "demopress")
        assert unl["removed_link"] is True
        assert unl["removed_volumes"] == 1

        # UI pages and status API pick up the registered provider dynamically
        app = FastAPI()
        app.include_router(get_admin_router(db, None, None, None))
        app.include_router(get_admin_mapping_router(db, svc))
        with (
            patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())),
            patch("app.routers.admin_webui.require_admin_session", new=AsyncMock(return_value=_admin_user())),
            patch("app.routers.admin_mapping.AuthService.get_current_user_optional", new=AsyncMock(return_value=_admin_user())),
            patch("app.routers.admin_webui.AuthService.get_current_user_optional", new=AsyncMock(return_value=_admin_user())),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                st = await client.get("/admin/api/mapping/status")
                assert st.status_code == 200
                st_data = st.json()
                assert "demopress" in st_data["all_providers"]
                assert st_data["provider_labels"]["demopress"] == "Demo Press"
                assert any(d["name"] == "demopress" for d in st_data["provider_descriptors"])

                for route in ("/mapping", "/admin/settings", "/stats"):
                    r = await client.get(route)
                    assert r.status_code == 200
                    assert "Demo Press" in r.text or route == "/stats"

        await svc.close()
        assert closed_flag["closed"] is True
    finally:
        unregister_provider("demopress")
        await db.close()


@pytest.mark.asyncio
async def test_jncnina_provider_series_volume_mapping_and_locale(tmp_path):
    import httpx
    from app.services.metadata_providers.base import clean_search_title, extract_volume_number
    from app.services.metadata_providers.jncnina import JncNinaProvider

    # Verify DE/FR volume helpers
    assert extract_volume_number("Makeine: Too Many Loosing Heroines!, Band 01") == 1.0
    assert extract_volume_number("Mushoku Tensei, Tome 3") == 3.0
    assert extract_volume_number("Serie Bd. 12") == 12.0
    assert clean_search_title("Makeine: Too Many Loosing Heroines!, Band 01") == "Makeine: Too Many Loosing Heroines!"
    assert clean_search_title("Mushoku Tensei Tome 3") == "Mushoku Tensei"

    # URL parsing (series, read, shorthand, locale)
    assert JncNinaProvider.parse_url_info(
        "https://jnc-nina.eu/de/series/makeine-too-many-loosing-heroines-light-novel"
    ) == ("series", "makeine-too-many-loosing-heroines-light-novel")
    assert JncNinaProvider.parse_url_info(
        "https://jnc-nina.eu/fr/series/mushoku-tensei-nouvelle-vie-nouvelle-chance"
    ) == ("series", "mushoku-tensei-nouvelle-vie-nouvelle-chance")
    assert JncNinaProvider.parse_url_info(
        "https://jnc-nina.eu/de/read/makeine-too-many-loosing-heroines-band-01"
    ) == ("volume", "makeine-too-many-loosing-heroines-band-01")
    assert JncNinaProvider.parse_url_info("jncnina:series:makeine-too-many-loosing-heroines-light-novel") == (
        "series",
        "makeine-too-many-loosing-heroines-light-novel",
    )
    assert JncNinaProvider.parse_url_info("jnc-nina:volume:makeine-too-many-loosing-heroines-band-01") == (
        "volume",
        "makeine-too-many-loosing-heroines-band-01",
    )

    makeine_series = {
        "id": "SER-JYR6KWA",
        "type": "NOVEL",
        "title": "Makeine: Too Many Loosing Heroines!",
        "shortTitle": "Makeine: Too Many Loosing Heroines! (Light Novel)",
        "originalTitle": "負けヒロインが多すぎる!",
        "slug": "makeine-too-many-loosing-heroines-light-novel",
        "description": "Ich, Kazuhiko Nukumizu, beobachtete die Verlierer-Heldinnen.",
        "tags": ["Shonen", "Anime", "Romance", "Drama", "RomCom", "Liebe", "Schule"],
        "ageRating": 12,
    }
    makeine_volumes = [
        {
            "id": "VOL-OUZVCJQ",
            "title": "Makeine: Too Many Loosing Heroines!, Band 01",
            "shortTitle": "Band 1",
            "slug": "makeine-too-many-loosing-heroines-band-01",
            "number": 1,
            "originalPublisher": "Dokico",
            "label": "Dokico",
            "publishing": "2026-12-21T23:00:00Z",
            "description": "Band 1 Beschreibung.",
            "creators": [
                {"name": "Andre Podzierski", "role": "TRANSLATOR"},
                {"name": "Takibi Amamori", "role": "AUTHOR"},
                {"name": "Imigimuru", "role": "ILLUSTRATOR"},
            ],
        },
        {
            "id": "VOL-BAND2",
            "title": "Makeine: Too Many Loosing Heroines!, Band 02",
            "shortTitle": "Band 2",
            "slug": "makeine-too-many-loosing-heroines-band-02",
            "number": 2,
            "originalPublisher": "Dokico",
            "label": "Dokico",
            "publishing": "2027-02-15T23:00:00Z",
            "description": "Band 2 Beschreibung.",
            "creators": [{"name": "Takibi Amamori", "role": "AUTHOR"}],
        },
    ]
    fr_series = {
        "id": "SER-73YN4BQ",
        "type": "NOVEL",
        "title": "Mushoku Tensei : Nouvelle vie, nouvelle chance",
        "shortTitle": "mushoku-tensei-fr",
        "slug": "mushoku-tensei-nouvelle-vie-nouvelle-chance",
        "description": "Un no-life de 34 ans...",
        "tags": ["isekai", "aventure", "Réincarnation"],
        "ageRating": 16,
    }
    fr_volumes = [
        {
            "id": "VOL-FR1",
            "title": "Mushoku Tensei Tome 1",
            "shortTitle": "Tome 1",
            "slug": "mushoku-tensei-nouvelle-vie-nouvelle-chance-tome-1",
            "number": 1,
            "label": "JNC Nina",
            "publishing": "2024-07-26T22:00:00Z",
            "creators": [{"name": "Rifujin na Magonote", "role": "AUTHOR"}],
        }
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/app/v2/series":
            q = (request.url.params.get("query") or "").lower()
            items = [fr_series] if "mushoku" in q else [makeine_series]
            return httpx.Response(200, json={"series": items})
        if path == "/app/v2/series/makeine-too-many-loosing-heroines-light-novel":
            return httpx.Response(200, json=makeine_series)
        if path == "/app/v2/series/makeine-too-many-loosing-heroines-light-novel/volumes":
            return httpx.Response(200, json={"volumes": makeine_volumes})
        if path == "/app/v2/volumes/makeine-too-many-loosing-heroines-band-01":
            return httpx.Response(200, json=makeine_volumes[0])
        if path == "/app/v2/series/mushoku-tensei-nouvelle-vie-nouvelle-chance/volumes":
            return httpx.Response(200, json={"volumes": fr_volumes})
        return httpx.Response(404, json={"error": "not found"})

    mock_client = httpx.AsyncClient(
        base_url="https://api.jnc-nina.eu",
        transport=httpx.MockTransport(_handler),
    )
    prov = JncNinaProvider(http_client=mock_client, min_request_interval=0.0)

    # Search German + French
    res_de = await prov.search("Makeine", target_type="series")
    assert len(res_de) == 1
    assert res_de[0].provider == "jncnina"
    assert res_de[0].language == "de"
    assert res_de[0].publisher == "Dokico"
    assert res_de[0].age_rating == 12
    assert res_de[0].genres == ["Light Novel"]
    assert res_de[0].authors == ["Takibi Amamori"]
    assert "RomCom" in res_de[0].tags

    res_fr = await prov.search("Mushoku Tensei", target_type="series")
    assert len(res_fr) == 1
    assert res_fr[0].language == "fr"
    assert res_fr[0].url == "https://jnc-nina.eu/fr/series/mushoku-tensei-nouvelle-vie-nouvelle-chance"

    # End-to-end volume mapping via MetadataMappingService
    db = Database(str(tmp_path / "jncnina.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-mk", "library_id": 1, "name": "Makeine: Too Many Loosing Heroines!", "slug": "mk", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 7701,
            "series_id": "1-mk",
            "library_id": 1,
            "name": "Makeine: Too Many Loosing Heroines!, Band 01",
            "number": 1.0,
            "book_type": "EPUB",
            "raw_json": json.dumps({"id": 7701, "metadata": {"title": "Makeine Band 01"}}),
        }
    ])

    svc = MetadataMappingService(db, MetadataRuleService(db))
    svc.providers["jncnina"] = prov

    mm = await svc.manual_match_by_url(
        "series",
        "1-mk",
        "https://jnc-nina.eu/de/series/makeine-too-many-loosing-heroines-light-novel",
    )
    assert mm["needs_bookwalker_series_mapping"] is True
    qid = int(mm["item"]["id"])

    plan = await svc.get_bookwalker_series_mapping_plan(qid)
    assert plan["provider"] == "jncnina"
    assert plan["books"][0]["suggested_url"] == "https://jnc-nina.eu/de/read/makeine-too-many-loosing-heroines-band-01"

    applied = await svc.apply_bookwalker_series_mapping(
        queue_id=qid,
        mappings=[{"book_id": 7701, "url": "https://jnc-nina.eu/de/read/makeine-too-many-loosing-heroines-band-01"}],
        merge_mode="fill_missing",
        apply_rules=False,
        writeback=False,
    )
    assert applied["status"] == "applied"
    saved_map = await db.get_book_provider_mappings_for_series("1-mk", "jncnina")
    assert saved_map[7701] == "https://jnc-nina.eu/de/read/makeine-too-many-loosing-heroines-band-01"
    b7701 = await db.get_book_by_id(7701)
    bm = json.loads(b7701["raw_json"])["metadata"]
    assert bm["publisher"] == "Dokico"
    assert bm["language"] == "de"
    assert bm["ageRating"] == 12
    assert bm["publishedDate"] == "2026-12-21"
    assert bm["description"] == "Band 1 Beschreibung."

    await mock_client.aclose()
    await db.close()


def test_nhentai_provider_registry_and_url_normalization():
    from app.services.metadata_providers.nhentai import NhentaiProvider, extract_nhentai_url_from_book_raw
    from app.services.metadata_providers.registry import get_default_provider_names, get_provider_names

    assert "nhentai" in get_provider_names()
    assert "nhentai" not in get_default_provider_names()

    prov = NhentaiProvider()
    assert prov.extract_gallery_id_from_url("https://nhentai.net/g/708907/") == "708907"
    assert prov.extract_gallery_id_from_url("http://www.nhentai.net/g/708907") == "708907"
    assert prov.extract_gallery_id_from_url("https://nhentai.net/g/708907/1/") == "708907"
    assert prov.extract_gallery_id_from_url("nhentai.net/g/708907/") == "708907"
    assert prov.extract_gallery_id_from_url("www.nhentai.net/g/708907") == "708907"
    assert prov.extract_gallery_id_from_url("nhentai:708907") == "708907"
    assert prov.extract_gallery_id_from_url("https://example.com/g/708907/") is None
    assert prov.extract_gallery_id_from_url("https://nhentai.net/tag/artbook/") is None

    assert prov.normalize_gallery_url("nhentai.net/g/708907") == "https://nhentai.net/g/708907/"
    assert prov.normalize_gallery_url("nhentai:708907") == "https://nhentai.net/g/708907/"
    assert prov.supports_url("https://nhentai.net/g/708907/") is True
    assert prov.supports_url("https://koakuma.moe/g/708907") is False

    # comicMetadata.webLink with multiple URLs
    assert (
        extract_nhentai_url_from_book_raw(
            {"metadata": {"comicMetadata": {"webLink": "https://example.com/other, nhentai.net/g/708907/"}}},
            prov,
        )
        == "https://nhentai.net/g/708907/"
    )
    # comicInfo.web fallback
    assert (
        extract_nhentai_url_from_book_raw(
            {"metadata": {"comicInfo": {"web": "https://www.nhentai.net/g/708907/12/"}}},
            prov,
        )
        == "https://nhentai.net/g/708907/"
    )
    # Non-matching URL
    assert (
        extract_nhentai_url_from_book_raw(
            {"metadata": {"comicMetadata": {"webLink": "https://koakuma.moe/g/92511"}}},
            prov,
        )
        is None
    )


@pytest.mark.asyncio
async def test_nhentai_provider_v2_fetch_and_search(monkeypatch):
    import httpx
    from app.services.metadata_mapping import classify_candidate_media_type
    from app.services.metadata_providers.nhentai import NhentaiProvider

    captured_headers = []
    captured_paths = []

    gallery_708907 = {
        "id": 708907,
        "media_id": "4430585",
        "title": {
            "english": "[Miyasaka Miyu] Douceur Ruban -Miyasaka Miyu Gashuu-",
            "japanese": "[宮坂みゆ] Douceur Ruban -宮坂みゆ画集-",
            "pretty": "Douceur Ruban -Miyasaka Miyu Gashuu-",
        },
        "scanlator": "TestScan",
        "upload_date": 1798201359,
        "num_pages": 125,
        "num_favorites": 101,
        "tags": [
            {"id": 6346, "type": "language", "name": "translated", "slug": "translated", "url": "/language/translated/", "count": 1},
            {"id": 6347, "type": "language", "name": "japanese", "slug": "japanese", "url": "/language/japanese/", "count": 1},
            {"id": 33173, "type": "category", "name": "manga", "slug": "manga", "url": "/category/manga/", "count": 1},
            {"id": 20905, "type": "tag", "name": "full color", "slug": "full-color", "url": "/tag/full-color/", "count": 1},
            {"id": 27378, "type": "tag", "name": "artbook", "slug": "artbook", "url": "/tag/artbook/", "count": 1},
            {"id": 999, "type": "parody", "name": "original", "slug": "original", "url": "/parody/original/", "count": 1},
            {"id": 19464, "type": "artist", "name": "miyasaka miyu", "slug": "miyasaka-miyu", "url": "/artist/miyasaka-miyu/", "count": 1},
            {"id": 2222, "type": "group", "name": "canvas garden", "slug": "canvas-garden", "url": "/group/canvas-garden/", "count": 1},
        ],
    }

    gallery_non_h = {
        "id": 999001,
        "media_id": "111222",
        "title": {"english": "[Circle X (Artist Y)] Safe Book", "japanese": "", "pretty": "Safe Book"},
        "upload_date": 1700000000,
        "num_pages": 24,
        "num_favorites": 5,
        "tags": [
            {"id": 1, "type": "category", "name": "non-h", "slug": "non-h", "url": "/category/non-h/", "count": 1},
            {"id": 2, "type": "language", "name": "english", "slug": "english", "url": "/language/english/", "count": 1},
        ],
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        captured_paths.append(request.url.path + (f"?{request.url.query.decode()}" if request.url.query else ""))
        if request.url.path == "/api/v2/galleries/708907":
            return httpx.Response(200, json=gallery_708907)
        if request.url.path == "/api/v2/galleries/999001":
            return httpx.Response(200, json=gallery_non_h)
        if request.url.path == "/api/v2/galleries/404":
            return httpx.Response(404, json={"error": "not found"})
        if request.url.path == "/api/v2/galleries/403":
            return httpx.Response(403, text="Forbidden")
        if request.url.path == "/api/v2/search":
            return httpx.Response(
                200,
                json={
                    "result": [
                        {
                            "id": 708907,
                            "media_id": "4430585",
                            "english_title": "[Miyasaka Miyu] Douceur Ruban -Miyasaka Miyu Gashuu-",
                            "japanese_title": "[宮坂みゆ] Douceur Ruban -宮坂みゆ画集-",
                            "thumbnail": "galleries/4430585/thumb.webp",
                            "thumbnail_width": 250,
                            "thumbnail_height": 354,
                            "num_pages": 125,
                            "num_favorites": 101,
                            "tag_ids": [6346, 19464],
                        }
                    ],
                    "num_pages": 1,
                    "per_page": 25,
                    "total": 1,
                },
            )
        return httpx.Response(404, json={"error": "unexpected"})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(settings, "nhentai_api_key", "")
    prov = NhentaiProvider(http_client=mock_client, min_request_interval=0.0)

    # Unauthenticated fetch works without Authorization header
    cand = await prov.fetch_by_url("https://nhentai.net/g/708907/", target_type="book")
    assert cand is not None
    assert cand.provider == "nhentai"
    assert cand.external_id == "708907"
    assert cand.url == "https://nhentai.net/g/708907/"
    assert cand.title == "[Miyasaka Miyu] Douceur Ruban -Miyasaka Miyu Gashuu-"
    assert cand.authors == ["miyasaka miyu", "canvas garden"]
    assert cand.language == "ja"
    assert cand.genres == ["Manga"]
    assert "full color" in cand.tags and "artbook" in cand.tags and "original" in cand.tags
    assert cand.age_rating == 18
    assert cand.content_rating == "EXPLICIT"
    assert cand.published_date == "2026-12-25"
    assert cand.extra["pages"] == 125
    assert cand.extra["media_id"] == "4430585"
    assert "authorization" not in captured_headers[-1]
    assert classify_candidate_media_type(cand) == "doujinshi"

    # Optional API key sends Authorization: Key <key> (NOT Bearer)
    monkeypatch.setattr(settings, "nhentai_api_key", "nh_secret_key")
    non_h = await prov.fetch_by_url("nhentai:999001", target_type="book")
    assert non_h is not None
    assert non_h.authors == ["Artist Y", "Circle X"]
    assert non_h.language == "en"
    assert non_h.genres == ["Non-H"]
    assert non_h.age_rating is None
    assert non_h.content_rating is None
    assert captured_headers[-1].get("authorization") == "Key nh_secret_key"

    # 404 returns None; 403 raises RuntimeError
    assert await prov.fetch_by_url("nhentai:404") is None
    with pytest.raises(RuntimeError, match="HTTP 403"):
        await prov.fetch_by_url("nhentai:403")

    # Numeric search shortcuts straight to gallery fetch
    id_results = await prov.search("708907")
    assert len(id_results) == 1
    assert id_results[0].external_id == "708907"

    # Title search hits /api/v2/search then enriches via /api/v2/galleries/{id}
    title_results = await prov.search("Douceur Ruban")
    assert len(title_results) == 1
    assert title_results[0].authors == ["miyasaka miyu", "canvas garden"]
    assert any(p.startswith("/api/v2/search?") for p in captured_paths)

    await mock_client.aclose()


@pytest.mark.asyncio
async def test_nhentai_weblink_auto_link_and_api_endpoint(tmp_path, monkeypatch):
    from app.services.metadata_providers.base import MetadataCandidate

    db = Database(str(tmp_path / "nhentai_wl.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Doujin", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-nh1", "library_id": 1, "name": "Sample NH Series", "slug": "sample-nh", "books_count": 2},
    ])
    await db.upsert_books_batch([
        {
            "id": 6001,
            "series_id": "1-nh1",
            "library_id": 1,
            "name": "Sample NH Book 1",
            "number": 1.0,
            "book_type": "CBZ",
            "raw_json": json.dumps({
                "id": 6001,
                "metadata": {
                    "title": "Sample NH Book 1",
                    "comicMetadata": {"webLink": "https://nhentai.net/g/708907/"},
                },
            }),
        },
        {
            "id": 6002,
            "series_id": "1-nh1",
            "library_id": 1,
            "name": "Sample NH Book 2",
            "number": 2.0,
            "book_type": "CBZ",
            "raw_json": json.dumps({
                "id": 6002,
                "metadata": {
                    "title": "Sample NH Book 2",
                    "comicInfo": {"web": "nhentai.net/g/708908"},
                },
            }),
        },
    ])

    rules_svc = MetadataRuleService(db)
    svc = MetadataMappingService(db, rules_svc)

    # 1. Works without API key!
    monkeypatch.setattr(settings, "nhentai_api_key", "")
    monkeypatch.setattr(settings, "mapping_auto_link_nhentai_weblink", False)
    res_disabled = await svc.queue_nhentai_weblink_books(auto_start_worker=False)
    assert res_disabled["skipped_reason"] == "disabled"
    assert res_disabled["queued"] == 0

    # 2. Enabled without API key: queues both
    monkeypatch.setattr(settings, "mapping_auto_link_nhentai_weblink", True)
    monkeypatch.setattr(settings, "mapping_auto_apply_manual_url", True)

    async def _fake_fetch(url, target_type="book", volume_number=None):
        gid = "708907" if "708907" in url else "708908"
        return MetadataCandidate(
            provider="nhentai",
            external_id=gid,
            url=f"https://nhentai.net/g/{gid}/",
            title=f"NH Gallery {gid}",
            authors=["miyasaka miyu"],
            tags=["artbook"],
            confidence=1.0,
            match_type="book",
        )

    res_q = await svc.queue_nhentai_weblink_books(auto_start_worker=False)
    assert res_q["matched"] == 2
    assert res_q["queued"] == 2

    q1 = await db.get_mapping_queue_item_by_target("book", "6001")
    q2 = await db.get_mapping_queue_item_by_target("book", "6002")
    assert q1 is not None and q1["status"] == "pending_fetch"
    assert q2 is not None and q2["status"] == "pending_fetch"

    # Reject q2 for 708908 -> subsequent scan skips it
    await db.update_mapping_queue_item(int(q2["id"]), {"status": "rejected"})
    res_re = await svc.queue_nhentai_weblink_books(auto_start_worker=False)
    assert res_re["skipped_existing"] == 2
    assert res_re["queued"] == 0

    # Fetch q1 and approve (simulating auto-apply)
    with patch.object(svc.nhentai_provider, "fetch_by_url", side_effect=_fake_fetch):
        fetched = await svc.fetch_item(int(q1["id"]))
        assert fetched["status"] == "pending_review"
        assert fetched["proposed_metadata"]["extra"]["crossmatch_source"] == "weblink"
        approval = await svc.approve_item(int(q1["id"]), merge_mode="fill_missing", apply_rules=False, writeback=False)
        assert approval["status"] == "applied"

    links = await db.get_target_provider_links("book", "6001")
    assert len(links) == 1
    assert links[0]["provider"] == "nhentai"
    assert links[0]["match_source"] == "auto_weblink"

    # API endpoints: scan-nhentai-weblinks returns 200 even without API key, and preferences toggle persists
    cfg_path = tmp_path / "cfg_nh.json"
    monkeypatch.setattr(settings, "config_path", str(cfg_path))
    app = FastAPI()
    app.include_router(get_admin_router(db, None, None, None))
    app.include_router(get_admin_mapping_router(db, svc))
    with (
        patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())),
        patch("app.routers.admin_webui.require_admin_session", new=AsyncMock(return_value=_admin_user())),
        patch.object(svc, "start_worker", return_value={"status": "started"}),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            rs = await client.get("/admin/api/series/search")
            assert rs.status_code == 200
            provs = [p["provider"] for p in rs.json()["series"][0]["mapped_providers"]]
            assert "nhentai" in provs

            r200 = await client.post("/admin/api/mapping/scan-nhentai-weblinks")
            assert r200.status_code == 200
            assert "counts" in r200.json()

            rp = await client.post(
                "/admin/api/mapping/preferences",
                json={"mapping_auto_link_nhentai_weblink": False},
            )
            assert rp.status_code == 200
            assert rp.json()["mapping_preferences"]["mapping_auto_link_nhentai_weblink"] is False
            assert json.loads(cfg_path.read_text())["mapping_auto_link_nhentai_weblink"] is False

    await db.close()


@pytest.mark.asyncio
async def test_generic_weblink_autolink_capability_and_scan_endpoint(tmp_path, monkeypatch):
    import re
    from app.services.metadata_providers.base import BaseMetadataProvider, MetadataCandidate
    from app.services.metadata_providers.registry import (
        get_weblink_autolink_provider_names,
        register_provider,
        unregister_provider,
    )

    class _DummyWeblinkProvider(BaseMetadataProvider):
        name = "dummywl"
        label = "Dummy WL"
        url_prefixes = ("dummywl:",)
        domain_hint = "dummywl.example"
        supports_weblink_autolink = True
        weblink_host_patterns = ("dummywl.example",)
        weblink_default_enabled = True
        weblink_legacy_setting = ""

        def supports_url(self, url: str) -> bool:
            return "dummywl.example/item/" in str(url)

        def normalize_weblink_url(self, url: str):
            m = re.search(r"dummywl\.example/item/(\d+)", str(url))
            return f"https://dummywl.example/item/{m.group(1)}" if m else None

        def extract_weblink_external_id(self, url: str):
            m = re.search(r"/item/(\d+)", str(url))
            return m.group(1) if m else None

        async def search(self, query, target_type="series", volume_number=None, limit=5):
            return []

        async def fetch_by_url(self, url, target_type="series", volume_number=None):
            eid = self.extract_weblink_external_id(url) or "0"
            return MetadataCandidate(
                provider=self.name,
                external_id=eid,
                url=url,
                title=f"Dummy {eid}",
                confidence=1.0,
                match_type="book",
            )

    register_provider(_DummyWeblinkProvider)
    try:
        assert "dummywl" in get_weblink_autolink_provider_names()
        wl_map = settings.get_weblink_autolink_map()
        assert wl_map["koakuma"] is bool(settings.mapping_auto_link_koakuma_weblink)
        assert wl_map["nhentai"] is bool(settings.mapping_auto_link_nhentai_weblink)
        assert wl_map["dummywl"] is True

        db = Database(str(tmp_path / "generic_wl.db"))
        await db.connect()
        await db.upsert_libraries([{"id": 1, "name": "Doujin", "paths": []}])
        await db.upsert_series_batch([
            {"id": "1-gwl", "library_id": 1, "name": "Generic WL Series", "slug": "gwl", "books_count": 3},
        ])
        await db.upsert_books_batch([
            {
                "id": 9101,
                "series_id": "1-gwl",
                "library_id": 1,
                "name": "Book Koakuma",
                "number": 1.0,
                "book_type": "CBZ",
                "raw_json": json.dumps({"metadata": {"comicMetadata": {"webLink": "https://koakuma.moe/g/11111"}}}),
            },
            {
                "id": 9102,
                "series_id": "1-gwl",
                "library_id": 1,
                "name": "Book nhentai",
                "number": 2.0,
                "book_type": "CBZ",
                "raw_json": json.dumps({"metadata": {"comicMetadata": {"webLink": "https://nhentai.net/g/708907/"}}}),
            },
            {
                "id": 9103,
                "series_id": "1-gwl",
                "library_id": 1,
                "name": "Book Dummy",
                "number": 3.0,
                "book_type": "CBZ",
                "raw_json": json.dumps({"metadata": {"comicMetadata": {"webLink": "dummywl.example/item/42"}}}),
            },
        ])

        cfg_path = tmp_path / "cfg_gwl.json"
        monkeypatch.setattr(settings, "config_path", str(cfg_path))
        monkeypatch.setattr(settings, "koakuma_api_key", "")
        monkeypatch.setattr(settings, "mapping_auto_link_koakuma_weblink", True)
        monkeypatch.setattr(settings, "mapping_auto_link_nhentai_weblink", True)
        monkeypatch.setattr(settings, "mapping_auto_link_weblinks", {})

        svc = MetadataMappingService(db, MetadataRuleService(db))
        app = FastAPI()
        app.include_router(get_admin_mapping_router(db, svc))

        with (
            patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())),
            patch.object(svc, "start_worker", return_value={"status": "started"}),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # Unified scan without Koakuma API key skips koakuma gracefully and queues nhentai + dummywl
                r_all = await client.post("/admin/api/mapping/scan-weblinks")
                assert r_all.status_code == 200
                body = r_all.json()
                assert body["by_provider"]["koakuma"]["skipped_reason"] == "no_api_key"
                assert body["by_provider"]["nhentai"]["queued"] == 1
                assert body["by_provider"]["dummywl"]["queued"] == 1
                assert body["queued"] == 2

                # Specific scan for unready koakuma returns 400
                r_koa_400 = await client.post("/admin/api/mapping/scan-weblinks", json={"provider": "koakuma"})
                assert r_koa_400.status_code == 400

                # Specific scan for unsupported provider returns 400
                r_bad_400 = await client.post("/admin/api/mapping/scan-weblinks", json={"provider": "mangabaka"})
                assert r_bad_400.status_code == 400

                # With Koakuma key set, specific scan succeeds
                monkeypatch.setattr(settings, "koakuma_api_key", "key-ok")
                r_koa_200 = await client.post("/admin/api/mapping/scan-weblinks", json={"provider": "koakuma"})
                assert r_koa_200.status_code == 200
                assert r_koa_200.json()["queued"] == 1

                # Generic preferences map updates both dynamic providers and legacy booleans
                r_pref = await client.post(
                    "/admin/api/mapping/preferences",
                    json={
                        "mapping_auto_link_weblinks": {
                            "koakuma": False,
                            "nhentai": True,
                            "dummywl": False,
                        }
                    },
                )
                assert r_pref.status_code == 200
                prefs = r_pref.json()["mapping_preferences"]
                assert prefs["mapping_auto_link_weblinks"]["koakuma"] is False
                assert prefs["mapping_auto_link_weblinks"]["nhentai"] is True
                assert prefs["mapping_auto_link_weblinks"]["dummywl"] is False
                assert prefs["mapping_auto_link_koakuma_weblink"] is False
                assert prefs["mapping_auto_link_nhentai_weblink"] is True
                saved_cfg = json.loads(cfg_path.read_text())
                assert saved_cfg["mapping_auto_link_weblinks"]["dummywl"] is False
                assert saved_cfg["mapping_auto_link_koakuma_weblink"] is False

        await db.close()
    finally:
        unregister_provider("dummywl")


@pytest.mark.asyncio
async def test_mapping_provider_stats_uses_book_pk_index_and_counts_all_providers(tmp_path):
    db = Database(str(tmp_path / "provider_stats_pk.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Library", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-s1", "library_id": 1, "name": "Series One", "slug": "s1", "books_count": 3},
        {"id": "1-s2", "library_id": 1, "name": "Series Two", "slug": "s2", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {"id": 101, "series_id": "1-s1", "library_id": 1, "name": "Book 101", "number": 1.0, "book_type": "CBZ"},
        {"id": 102, "series_id": "1-s1", "library_id": 1, "name": "Book 102", "number": 2.0, "book_type": "CBZ"},
        {"id": 103, "series_id": "1-s1", "library_id": 1, "name": "Book 103", "number": 3.0, "book_type": "EPUB"},
        {"id": 12, "series_id": "1-s2", "library_id": 1, "name": "Book 12", "number": 1.0, "book_type": "CBZ"},
    ])

    await db.upsert_target_provider_link("book", "101", "koakuma", "https://koakuma.moe/g/1", library_id=1)
    await db.upsert_target_provider_link("book", "102", "nhentai", "https://nhentai.net/g/708907/", library_id=1)
    # Guard against prefix-numeric non-canonical target_id matching book id 12
    await db.upsert_target_provider_link("book", "12abc", "nhentai", "https://nhentai.net/g/999/", library_id=1)
    await db.upsert_target_provider_link("series", "1-s1", "mangabaka", "https://mangabaka.org/1", library_id=1)
    await db.upsert_book_provider_mappings([
        (103, "jncnina", "https://jnc-nina.eu/de/read/b1")
    ])

    stats = await db.get_mapping_provider_stats()
    by_prov = {r["provider"]: r for r in stats["providers"]}
    assert by_prov["koakuma"]["books"] == 1
    assert by_prov["nhentai"]["books"] == 1  # "12abc" must NOT match book 12
    assert by_prov["jncnina"]["books"] == 1
    assert by_prov["mangabaka"]["series"] == 1
    assert by_prov["mangabaka"]["books"] == 3

    async with db.get_db() as conn:
        plan_rows = await (
            await conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT provider, COUNT(DISTINCT book_id) FROM (
                    SELECT LOWER(TRIM(tpl.provider)) AS provider, b.id AS book_id
                    FROM target_provider_links tpl
                    JOIN books b ON b.id = CAST(tpl.target_id AS INTEGER) AND CAST(b.id AS TEXT) = TRIM(tpl.target_id) AND b.deleted = 0
                    WHERE tpl.target_type = 'book' AND tpl.provider IS NOT NULL AND TRIM(tpl.provider) != ''
                    UNION ALL
                    SELECT LOWER(TRIM(q.selected_provider)) AS provider, b.id AS book_id
                    FROM metadata_mapping_queue q
                    JOIN books b ON b.id = CAST(q.target_id AS INTEGER) AND CAST(b.id AS TEXT) = TRIM(q.target_id) AND b.deleted = 0
                    WHERE q.target_type = 'book' AND q.status = 'applied'
                      AND q.selected_provider IS NOT NULL AND TRIM(q.selected_provider) != ''
                )
                GROUP BY provider
                """
            )
        ).fetchall()
        details = [str(r[3]) for r in plan_rows]
        assert sum("SEARCH b USING" in d and "rowid=?" in d for d in details) == 2
        assert not any("SCAN b" in d for d in details)

    await db.close()


def test_amazon_provider_registry_url_parsing_and_dates(monkeypatch):
    from app.services.metadata_providers.amazon import (
        AmazonProvider,
        _parse_localized_date,
        normalize_amazon_domain,
    )
    from app.services.metadata_providers.registry import get_default_provider_names, get_provider_names

    assert "amazon" in get_provider_names()
    assert "amazon" not in get_default_provider_names()

    monkeypatch.setattr(settings, "amazon_domain", "amazon.de")
    prov = AmazonProvider()

    assert prov.extract_domain_and_asin("https://www.amazon.de/dp/3987452773") == ("amazon.de", "3987452773")
    assert prov.extract_domain_and_asin("https://amazon.com/Spice-Wolf/dp/0759531048/ref=sr_1_1") == ("amazon.com", "0759531048")
    assert prov.extract_domain_and_asin("https://www.amazon.co.jp/gp/product/B09ABC1234") == ("amazon.co.jp", "B09ABC1234")
    assert prov.extract_domain_and_asin("amazon.de/dp/b0hx8vyw19") == ("amazon.de", "B0HX8VYW19")
    assert prov.extract_domain_and_asin("amazon:B0HX8VYW19") == ("amazon.de", "B0HX8VYW19")
    assert prov.extract_domain_and_asin("amazon.com:0759531048") == ("amazon.com", "0759531048")
    assert prov.extract_domain_and_asin("https://www.thalia.de/shop/home/artikeldetails/A1079026471") is None
    assert prov.extract_domain_and_asin("https://www.amazon.de/s?k=makeine") is None

    assert normalize_amazon_domain("https://www.amazon.de/") == "amazon.de"
    assert normalize_amazon_domain("invalid.example") == "amazon.com"

    assert _parse_localized_date("15. Dezember 2026") == "2026-12-15"
    assert _parse_localized_date("3. März 2025") == "2025-03-03"
    assert _parse_localized_date("1. Okt. 2024") == "2024-10-01"
    assert _parse_localized_date("December 15, 2009") == "2009-12-15"
    assert _parse_localized_date("15 décembre 2026") == "2026-12-15"
    assert _parse_localized_date("2026年12月15日") == "2026-12-15"
    assert _parse_localized_date("2026-08-05") == "2026-08-05"


@pytest.mark.asyncio
async def test_amazon_provider_fetch_search_and_bot_detection(monkeypatch):
    import httpx
    from app.services.metadata_providers.amazon import AmazonProvider

    de_print_html = """
    <html><body>
      <span id="productTitle">Makeine: Too Many Loosing Heroines! (Light Novel), Doppelband 01</span>
      <div id="bylineInfo">
        <span class="author notFaded"><a class="a-link-normal" href="/s">Dokico</a><span class="contribution"><span class="a-color-secondary">(Herausgeber)</span></span></span>
        <span class="author notFaded"><a class="a-link-normal" href="/s">Takibi Amamori</a><span class="contribution"><span class="a-color-secondary">(Autor)</span></span></span>
        <span class="author notFaded"><a class="a-link-normal" href="/s">IMIGIMURU</a><span class="contribution"><span class="a-color-secondary">(Illustrator)</span></span></span>
        <span class="author"><a class="a-link-normal" href="/s">Andre Podzierski</a><span class="contribution"><span class="a-color-secondary">(Übersetzer)</span></span></span>
      </div>
      <div id="rpi-attribute-book_details-series"><div class="rpi-attribute-value"><a href="/dp/B0FYHHB6KT">Makeine: Too Many Loosing Heroines!</a></div></div>
      <div id="rpi-attribute-book_details-publisher"><div class="rpi-attribute-value">Dokico</div></div>
      <div id="rpi-attribute-book_details-publication_date"><div class="rpi-attribute-value">15. Dezember 2026</div></div>
      <div id="rpi-attribute-language"><div class="rpi-attribute-value">Deutsch</div></div>
      <div id="rpi-attribute-book_details-fiona_pages"><div class="rpi-attribute-value">452 Seiten</div></div>
      <div id="rpi-attribute-book_details-isbn10"><div class="rpi-attribute-value">3987452773</div></div>
      <div id="rpi-attribute-book_details-isbn13"><div class="rpi-attribute-value">978-3987452772</div></div>
      <div id="wayfinding-breadcrumbs_feature_div"><ul><li><a href="#">Bücher</a></li><li><a href="#">Literatur &amp; Fiktion</a></li><li><a href="#">Light Novels</a></li></ul></div>
      <div id="bookDescription_feature_div"><div><p>Anna Yanami wird abserviert.</p></div></div>
    </body></html>
    """

    de_kindle_html = """
    <html><body>
      <span id="productTitle">Makeine: Too Many Loosing Heroines! (Light Novel), Band 02</span>
      <div id="bylineInfo">
        <span class="author notFaded"><a class="a-link-normal" href="/s">Takibi Amamori</a><span class="contribution"><span class="a-color-secondary">(Autor)</span></span></span>
      </div>
      <div id="detailBullets_feature_div"><ul>
        <li>ASIN : B0HX8VYW19</li>
        <li>Herausgeber : Dokico</li>
        <li>Erscheinungstermin : 22. Dezember 2026</li>
        <li>Sprache : Deutsch</li>
        <li>Seitenzahl der Print-Ausgabe : 314 Seiten</li>
        <li>ISBN-13 : 978-3987452802</li>
        <li>Lesealter : 14 Jahre und älter</li>
        <li>Buch 2 von 2 : Makeine: Too Many Loosing Heroines! (Light Novel)</li>
      </ul></div>
    </body></html>
    """

    us_print_html = """
    <html><body>
      <span id="productTitle">Spice and Wolf, Vol. 1 - light novel</span>
      <div id="bylineInfo">
        <span class="author notFaded"><a class="a-link-normal" href="/s">Isuna Hasekura</a><span class="contribution"><span class="a-color-secondary">(Author)</span></span></span>
        <span class="author notFaded"><a class="a-link-normal" href="/s">Ju Ayakura</a><span class="contribution"><span class="a-color-secondary">(Illustrator)</span></span></span>
      </div>
      <div id="rpi-attribute-book_details-publisher"><div class="rpi-attribute-value">Yen Press</div></div>
      <div id="rpi-attribute-book_details-publication_date"><div class="rpi-attribute-value">December 15, 2009</div></div>
      <div id="rpi-attribute-language"><div class="rpi-attribute-value">English</div></div>
      <div id="rpi-attribute-book_details-customer_recommended_age"><div class="rpi-attribute-value">15 years and up</div></div>
      <div id="rpi-attribute-book_details-isbn13"><div class="rpi-attribute-value">978-0759531048</div></div>
      <ul class="zg_hrsr"><li><a href="#">Historical Fantasy (Books)</a></li></ul>
    </body></html>
    """

    de_series_html = """
    <html><head><title>Makeine: Too Many Loosing Heroines! (Serie mit 1 Büchern) Kindle-Ausgabe</title></head><body>
      <div id="series-childAsin-item_1"><a id="itemBookTitle_1" href="/gp/product/3987452773">Makeine: Too Many Loosing Heroines! (Light Novel), Doppelband 01</a></div>
    </body></html>
    """

    de_search_html = """
    <html><body>
      <div data-component-type="s-search-result" data-asin="3987452773">
        <h2><a href="/dp/3987452773"><span>Makeine: Too Many Loosing Heroines! (Light Novel), Doppelband 01</span></a></h2>
      </div>
    </body></html>
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/dp/3987452773":
            return httpx.Response(200, text=de_print_html)
        if request.url.path == "/dp/B0HX8VYW19":
            return httpx.Response(200, text=de_kindle_html)
        if request.url.path == "/dp/0759531048":
            return httpx.Response(200, text=us_print_html)
        if request.url.path == "/dp/B0FYHHB6KT":
            return httpx.Response(200, text=de_series_html)
        if request.url.path == "/dp/0000000404":
            return httpx.Response(404, text="Not found")
        if request.url.path == "/dp/0000000503":
            return httpx.Response(503, text="<html>Robot Check validateCaptcha</html>")
        if request.url.path == "/s":
            return httpx.Response(200, text=de_search_html)
        return httpx.Response(404, text="Missing")

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(settings, "amazon_domain", "amazon.de")
    prov = AmazonProvider(http_client=mock_client, min_request_interval=0.0)

    # DE Print
    c_de = await prov.fetch_by_url("https://www.amazon.de/dp/3987452773")
    assert c_de is not None
    assert c_de.external_id == "amazon.de:3987452773"
    assert c_de.authors == ["Takibi Amamori", "IMIGIMURU"]
    assert c_de.publisher == "Dokico"
    assert c_de.language == "de"
    assert c_de.published_date == "2026-12-15"
    assert c_de.isbn == "9783987452772"
    assert c_de.genres == ["Light Novels"]
    assert c_de.series_name == "Makeine: Too Many Loosing Heroines!"
    assert "Anna Yanami" in c_de.description
    assert c_de.extra["pages"] == 452

    # DE Kindle (detailBullets fallback)
    c_kd = await prov.fetch_by_url("https://www.amazon.de/dp/B0HX8VYW19")
    assert c_kd is not None
    assert c_kd.publisher == "Dokico"
    assert c_kd.language == "de"
    assert c_kd.published_date == "2026-12-22"
    assert c_kd.isbn == "9783987452802"
    assert c_kd.age_rating == 14
    assert c_kd.extra["pages"] == 314

    # US Print
    c_us = await prov.fetch_by_url("https://www.amazon.com/dp/0759531048")
    assert c_us is not None
    assert c_us.authors == ["Isuna Hasekura", "Ju Ayakura"]
    assert c_us.publisher == "Yen Press"
    assert c_us.language == "en"
    assert c_us.published_date == "2009-12-15"
    assert c_us.age_rating == 15
    assert c_us.genres == ["Historical Fantasy"]

    # DE Series page
    c_ser = await prov.fetch_by_url("https://www.amazon.de/dp/B0FYHHB6KT")
    assert c_ser is not None
    assert c_ser.match_type == "series"
    assert c_ser.title == "Makeine: Too Many Loosing Heroines!"
    assert c_ser.extra["is_series_page"] is True
    assert c_ser.extra["child_count"] == 1

    # Search
    res = await prov.search("Makeine Too Many Loosing Heroines")
    assert len(res) == 1
    assert res[0].external_id == "amazon.de:3987452773"

    # 404 -> None, CAPTCHA -> RuntimeError
    assert await prov.fetch_by_url("amazon.de:0000000404") is None
    with pytest.raises(RuntimeError, match="anti-bot/CAPTCHA"):
        await prov.fetch_by_url("amazon.de:0000000503")

    await mock_client.aclose()


def test_standalone_provider_imports_and_release_script_dry_run():
    import subprocess
    import sys

    r_imp = subprocess.run(
        [sys.executable, "-c", "import app.services.metadata_providers"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_imp.returncode == 0, f"Circular/standalone import failed: {r_imp.stderr}"

    r_rel = subprocess.run(
        [sys.executable, "scripts/release.py", "1.14.11", "--date", "2026-12-27", "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_rel.returncode == 0, f"release.py dry-run failed: {r_rel.stderr}"
    assert "DRY RUN" in r_rel.stdout
    assert "VERSION: would update" in r_rel.stdout
    assert "docs/openapi.json: would update" in r_rel.stdout


@pytest.mark.asyncio
async def test_amazon_series_to_volume_mapping(tmp_path, monkeypatch):
    import httpx
    from app.services.metadata_providers.amazon import AmazonProvider

    series_html = """
    <html><head><title>Makeine: Too Many Loosing Heroines! (Serie mit 2 Büchern) Kindle-Ausgabe</title></head><body>
      <div id="series-childAsin-item_1"><a id="itemBookTitle_1" href="/gp/product/3987452773?ref=1">Makeine, Band 01</a></div>
      <div id="series-childAsin-item_2"><a id="itemBookTitle_2" href="/dp/B0HX8VYW19">Makeine, Band 02</a></div>
    </body></html>
    """
    vol1_html = """
    <html><body>
      <span id="productTitle">Makeine, Band 01</span>
      <div id="rpi-attribute-book_details-publisher"><div class="rpi-attribute-value">Dokico</div></div>
      <div id="rpi-attribute-language"><div class="rpi-attribute-value">Deutsch</div></div>
      <div id="rpi-attribute-book_details-isbn13"><div class="rpi-attribute-value">978-3987452772</div></div>
    </body></html>
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/dp/B0FYHHB6KT":
            return httpx.Response(200, text=series_html)
        if request.url.path == "/dp/3987452773":
            return httpx.Response(200, text=vol1_html)
        return httpx.Response(404, text="Not found")

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(settings, "amazon_domain", "amazon.de")
    prov = AmazonProvider(http_client=mock_client, min_request_interval=0.0)

    db = Database(str(tmp_path / "amz_svm.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-amz", "library_id": 1, "name": "Makeine", "slug": "makeine", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {"id": 8801, "series_id": "1-amz", "library_id": 1, "name": "Makeine Vol. 1", "number": 1.0, "book_type": "EPUB", "raw_json": json.dumps({"metadata": {"title": "Makeine Vol. 1"}})},
    ])

    svc = MetadataMappingService(db, MetadataRuleService(db))
    svc.providers["amazon"] = prov

    mm = await svc.manual_match_by_url("series", "1-amz", "https://www.amazon.de/dp/B0FYHHB6KT")
    assert mm["needs_bookwalker_series_mapping"] is True
    qid = int(mm["item"]["id"])

    plan = await svc.get_bookwalker_series_mapping_plan(qid)
    assert plan["provider"] == "amazon"
    assert plan["books"][0]["suggested_url"] == "https://www.amazon.de/dp/3987452773"

    applied = await svc.apply_bookwalker_series_mapping(
        queue_id=qid,
        mappings=[{"book_id": 8801, "url": "https://www.amazon.de/dp/3987452773"}],
        merge_mode="fill_missing",
        apply_rules=False,
        writeback=False,
    )
    assert applied["status"] == "applied"
    b8801 = await db.get_book_by_id(8801)
    assert json.loads(b8801["raw_json"])["metadata"]["publisher"] == "Dokico"

    await mock_client.aclose()
    await db.close()


@pytest.mark.asyncio
async def test_qol_url_tester_isbn_scan_bulk_actions_and_health_strip(tmp_path, monkeypatch):
    from app.services.metadata_providers.base import MetadataCandidate

    db = Database(str(tmp_path / "qol_all.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": []}])
    await db.upsert_series_batch([
        {"id": "1-q1", "library_id": 1, "name": "QoL Series 1", "slug": "q1", "books_count": 1},
        {"id": "1-q2", "library_id": 1, "name": "QoL Series 2", "slug": "q2", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 9301,
            "series_id": "1-q1",
            "library_id": 1,
            "name": "QoL Book 1",
            "number": 1.0,
            "book_type": "EPUB",
            "raw_json": json.dumps({"metadata": {"title": "QoL Book 1", "isbn13": "978-3987452772"}}),
        },
        {
            "id": 9302,
            "series_id": "1-q2",
            "library_id": 1,
            "name": "QoL Book 2",
            "number": 1.0,
            "book_type": "EPUB",
            "raw_json": json.dumps({"metadata": {"title": "QoL Book 2"}}),
        },
    ])

    svc = MetadataMappingService(db, MetadataRuleService(db))
    monkeypatch.setattr(settings, "amazon_domain", "amazon.de")

    app = FastAPI()
    app.include_router(get_admin_mapping_router(db, svc))

    async def _fake_amz_fetch(url, target_type="book", volume_number=None):
        return MetadataCandidate(
            provider="amazon",
            external_id="amazon.de:3987452773",
            url=url,
            title="Preview Title",
            authors=["Author One"],
            publisher="Dokico",
            isbn="9783987452772",
            confidence=1.0,
            match_type="book",
        )

    async def _fake_ol_search(query, target_type="book", volume_number=None, limit=4):
        return [
            MetadataCandidate(
                provider="openlibrary",
                external_id="OL123W",
                url="https://openlibrary.org/works/OL123W",
                title="ISBN Match Book",
                isbn=query,
                confidence=0.95,
                match_type="book",
            )
        ]

    with (
        patch("app.routers.admin_mapping.require_admin_session", new=AsyncMock(return_value=_admin_user())),
        patch.object(svc.providers["amazon"], "fetch_by_url", side_effect=_fake_amz_fetch),
        patch.object(svc.providers["openlibrary"], "search", side_effect=_fake_ol_search),
        patch.object(svc, "start_worker", return_value={"status": "started"}),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Provider health strip in status endpoint
            rst = await client.get("/admin/api/mapping/status")
            assert rst.status_code == 200
            health = {h["provider"]: h for h in rst.json()["provider_health"]}
            assert health["amazon"]["summary"] == "amazon.de"
            assert "nhentai" in health and "koakuma" in health and "mangabaka" in health

            # 2. Read-only URL tester (must NOT create queue rows)
            rt_bad = await client.post("/admin/api/mapping/test-url", json={"url": "https://unknown.example/x"})
            assert rt_bad.status_code == 400
            rt_ok = await client.post("/admin/api/mapping/test-url", json={"url": "https://www.amazon.de/dp/3987452773"})
            assert rt_ok.status_code == 200
            assert rt_ok.json()["matched"] is True
            assert rt_ok.json()["provider"] == "amazon"
            assert rt_ok.json()["candidate"]["publisher"] == "Dokico"
            assert (await db.get_mapping_queue_counts())["total"] == 0

            # 3. Auto-Match by ISBN scanner + fetch_item with auto_isbn
            ri = await client.post("/admin/api/mapping/scan-isbn", json={"providers": ["openlibrary"]})
            assert ri.status_code == 200
            assert ri.json()["matched"] == 1
            assert ri.json()["queued"] == 1
            q_isbn = await db.get_mapping_queue_item_by_target("book", "9301")
            assert q_isbn is not None
            fetched = await svc.fetch_item(int(q_isbn["id"]))
            assert fetched["status"] == "pending_review"
            assert fetched["selected_provider"] == "openlibrary"

            # 4. Manual Match Table bulk actions: queue, reapply, unlink
            r_bq = await client.post(
                "/admin/api/mapping/manual/bulk-action",
                json={
                    "action": "queue",
                    "items": [
                        {"target_type": "series", "target_id": "1-q1"},
                        {"target_type": "series", "target_id": "1-q2"},
                    ],
                    "providers": ["openlibrary"],
                },
            )
            assert r_bq.status_code == 200
            assert r_bq.json()["queued"] == 2

            await db.upsert_target_provider_link(
                "book",
                "9302",
                "amazon",
                "https://www.amazon.de/dp/3987452773",
                library_id=1,
                proposed_metadata={"provider": "amazon", "title": "QoL Book 2", "publisher": "Dokico"},
            )
            r_br = await client.post(
                "/admin/api/mapping/manual/bulk-action",
                json={
                    "action": "reapply",
                    "items": [{"target_type": "book", "target_id": "9302"}],
                    "writeback": False,
                },
            )
            assert r_br.status_code == 200
            assert r_br.json()["updated"] == 1

            r_bu = await client.post(
                "/admin/api/mapping/manual/bulk-action",
                json={
                    "action": "unlink",
                    "provider": "amazon",
                    "items": [{"target_type": "book", "target_id": "9302"}],
                },
            )
            assert r_bu.status_code == 200
            assert r_bu.json()["unlinked"] == 1
            assert await db.get_target_provider_links("book", "9302") == []

    await db.close()
