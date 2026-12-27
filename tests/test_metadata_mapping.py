import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.clients.grimmory import grimmory_client
from app.config import settings
from app.database import Database
from app.main import app, db as app_db, metadata_mapping_service
from app.models.internal import UserSession
from app.services.auth import AuthService
from app.services.mapper import extract_language
from app.services.metadata_providers.bookwalker import BookWalkerDumpManager, BookWalkerProvider
from app.services.metadata_providers.jnovel import JNovelClubProvider
from app.services.metadata_providers.mangabaka import MangaBakaDumpManager, MangaBakaProvider
from app.services.metadata_rules import (
    _reaggregate_series_payload,
    build_grimmory_writeback_payload,
    evaluate_book_rules,
    validate_rule_payload,
)


def _admin_session(user_id: int = 9901, token: str = "tok_mapping_admin") -> UserSession:
    return UserSession(
        user_id=user_id,
        username="mapping_admin",
        token=token,
        is_admin=True,
        assigned_library_ids=[],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def _create_mock_mangabaka_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE series (
                id INTEGER PRIMARY KEY,
                type TEXT,
                status TEXT,
                content_rating TEXT,
                original_language TEXT,
                published_start_date TEXT,
                authors TEXT,
                artists TEXT,
                description TEXT,
                canonical_url TEXT
            );
            CREATE TABLE series_titles (
                series_id INTEGER,
                language TEXT,
                traits TEXT,
                title TEXT,
                is_primary INTEGER,
                position INTEGER
            );
            CREATE TABLE tags (
                id INTEGER PRIMARY KEY,
                name TEXT,
                is_genre INTEGER
            );
            CREATE TABLE series_tags (
                series_id INTEGER,
                tag_id INTEGER,
                is_spoiler INTEGER,
                position INTEGER
            );
            CREATE TABLE publishers (
                id INTEGER PRIMARY KEY,
                name TEXT
            );
            CREATE TABLE series_publishers (
                series_id INTEGER,
                publisher_id INTEGER,
                language TEXT,
                position INTEGER
            );
            CREATE TABLE series_links (
                series_id INTEGER,
                url TEXT,
                name TEXT,
                position INTEGER
            );
            CREATE TABLE series_merged (
                id INTEGER PRIMARY KEY,
                merged_with INTEGER
            );
            """
        )

        conn.execute(
            """
            INSERT INTO series VALUES (
                101, 'novel', 'releasing', 'suggestive', 'ja', '2022-05-01T00:00:00Z',
                '["Umikaze Minamino"]', '["Kaduho"]',
                '<p>A reincarnated martial artist takes on a cursed noblewoman role.</p>',
                'https://mangabaka.org/series/101'
            )
            """
        )
        conn.executemany(
            "INSERT INTO series_titles VALUES (?, ?, ?, ?, ?, ?)",
            [
                (101, "en", "[]", "Nia Liston: The Merciless Maiden", 1, 0),
                (101, "ja-Latn", "[]", "Kyoran Reijo Nia Liston", 0, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO tags VALUES (?, ?, ?)",
            [
                (1, "Fantasy", 1),
                (2, "Action", 1),
                (3, "Isekai", 0),
                (4, "Reincarnation", 0),
                (5, "Final Boss Secret", 0),
            ],
        )
        conn.executemany(
            "INSERT INTO series_tags VALUES (?, ?, ?, ?)",
            [
                (101, 1, 0, 0),
                (101, 2, 0, 1),
                (101, 3, 0, 2),
                (101, 4, 0, 3),
                (101, 5, 1, 4),  # Spoiler tag must be filtered out
            ],
        )
        conn.executemany(
            "INSERT INTO publishers VALUES (?, ?)",
            [
                (10, "Hobby Japan"),
                (11, "J-Novel Club"),
            ],
        )
        conn.executemany(
            "INSERT INTO series_publishers VALUES (?, ?, ?, ?)",
            [
                (101, 10, "ja", 0),
                (101, 11, "en", 1),
            ],
        )
        conn.execute(
            "INSERT INTO series_links VALUES (?, ?, ?, ?)",
            (101, "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden", "BookWalker", 0),
        )
        conn.execute("INSERT INTO series_merged VALUES (?, ?)", (999, 101))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_language_taxonomy_rules_sync_and_writeback(tmp_path):
    assert extract_language({"metadata": {"language": "jpn"}}) == "jpn"
    assert extract_language({"language": "EN"}) == "EN"
    assert extract_language({"metadata": {"language": "  "}}) == ""

    test_db = Database(db_path=str(tmp_path / "lang_test.db"))
    await test_db.connect()
    try:
        await test_db.upsert_libraries([{"id": 1, "name": "Light Novels", "paths": [{"path": "/ln"}]}])
        await test_db.upsert_series_batch([
            {
                "id": "500-epub",
                "library_id": 1,
                "name": "Lang Series",
                "slug": "lang-series",
                "raw_json": json.dumps({"id": "500-epub", "name": "Lang Series", "metadata": {"title": "Lang Series"}}),
            }
        ])
        await test_db.upsert_books_batch([
            {
                "id": 5001,
                "series_id": "500-epub",
                "library_id": 1,
                "name": "Lang Book 1",
                "number": 1.0,
                "raw_json": json.dumps({"id": 5001, "metadata": {"title": "Lang Book 1", "language": "jpn", "tags": ["light novel"]}}),
            },
            {
                "id": 5002,
                "series_id": "500-epub",
                "library_id": 1,
                "name": "Lang Book 2",
                "number": 2.0,
                "raw_json": json.dumps({"id": 5002, "metadata": {"title": "Lang Book 2", "language": "English"}}),
            },
            {
                "id": 5003,
                "series_id": "500-epub",
                "library_id": 1,
                "name": "Lang Book 3",
                "number": 3.0,
                "raw_json": json.dumps({"id": 5003, "metadata": {"title": "Lang Book 3", "language": "jpn"}}),
            },
        ])
        await test_db.rebuild_taxonomy_tables(from_books_raw=False)

        items, total = await test_db.get_taxonomy_items("language")
        assert total == 2
        by_name = {item["name"]: item["count"] for item in items}
        assert by_name["jpn"] == 2
        assert by_name["English"] == 1

        summary = await test_db.get_taxonomy_summary()
        assert summary["languages_count"] == 2

        stats = await test_db.get_detailed_stats()
        lang_comp = next(c for c in stats["metadata_completeness"] if c["key"] == "with_language")
        assert lang_comp["count"] == 3
        assert len(stats["top_taxonomy"]["languages"]) == 2
    finally:
        pass

    # Rules + series aggregation + writeback payload for language
    rules = [
        validate_rule_payload({
            "name": "Normalize jpn",
            "source_field": "language",
            "match_type": "case_insensitive",
            "match_pattern": "jpn",
            "action": "alias",
            "target_value": "Japanese",
        }),
        validate_rule_payload({
            "name": "Drop invalid lang",
            "source_field": "language",
            "match_type": "exact",
            "match_pattern": "xx",
            "action": "remove",
        }),
    ]
    res_jp = evaluate_book_rules(
        {"id": 1, "metadata": {"title": "A", "language": "jpn"}},
        library_id=1,
        rules=rules,
    )
    assert res_jp["changed"] is True
    assert res_jp["after"]["language"] == "Japanese"
    wb_meta, wb_clear = build_grimmory_writeback_payload(res_jp["transformed_raw"], res_jp["before"], res_jp["after"])
    assert wb_meta["language"] == "Japanese"
    assert "language" not in wb_clear

    res_clear = evaluate_book_rules(
        {"id": 2, "metadata": {"title": "B", "language": "xx"}},
        library_id=1,
        rules=rules,
    )
    assert res_clear["after"]["language"] == ""
    wb_meta2, wb_clear2 = build_grimmory_writeback_payload(res_clear["transformed_raw"], res_clear["before"], res_clear["after"])
    assert wb_clear2.get("language") is True
    assert wb_meta2.get("language") == ""

    s_json, _ = _reaggregate_series_payload("{}", [res_jp["transformed_raw"], {"metadata": {"language": "en"}}])
    s_parsed = json.loads(s_json)
    assert s_parsed["language"] == "Japanese"

    # Admin API check for ?kind=language
    await app_db.connect()
    AuthService.cache_session(_admin_session())
    admin_headers = {"Authorization": "Bearer tok_mapping_admin"}
    await app_db.upsert_libraries([{"id": 91, "name": "LangApiLib", "paths": [{"path": "/langapi"}]}])
    await app_db.upsert_series_batch([{"id": "910-epub", "library_id": 91, "name": "LangApiSeries", "slug": "lang-api-series", "raw_json": "{}"}])
    await app_db.upsert_books_batch([
        {"id": 9101, "series_id": "910-epub", "library_id": 91, "name": "B1", "number": 1.0, "raw_json": json.dumps({"id": 9101, "metadata": {"language": "English"}})},
        {"id": 9102, "series_id": "910-epub", "library_id": 91, "name": "B2", "number": 2.0, "raw_json": json.dumps({"id": 9102, "metadata": {"language": "english"}})},
    ])
    await app_db.rebuild_taxonomy_tables(from_books_raw=False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            t_resp = await client.get("/admin/api/metadata/taxonomy?kind=language&library_id=91", headers=admin_headers)
            assert t_resp.status_code == 200
            d_resp = await client.get("/admin/api/metadata/duplicates?kind=language&library_id=91", headers=admin_headers)
            assert d_resp.status_code == 200
            assert d_resp.json()["total_groups"] == 1
    finally:
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM books WHERE id IN (9101, 9102)")
            await wdb.execute("DELETE FROM series WHERE id = '910-epub'")
            await wdb.execute("DELETE FROM libraries WHERE id = 91")
            await wdb.commit()


@pytest.mark.asyncio
async def test_mangabaka_local_sqlite_provider(tmp_path):
    mb_db = tmp_path / "mangabaka.sqlite"
    _create_mock_mangabaka_db(mb_db)
    Path(f"{mb_db}.meta.json").write_text(
        json.dumps({"dump_date": "2026-12-14", "series_count": 1, "sha256": "abc"}),
        encoding="utf-8",
    )

    mgr = MangaBakaDumpManager(db_path=str(mb_db))
    st = mgr.get_status()
    assert st["installed"] is True
    assert st["dump_date"] == "2026-12-14"
    assert st["series_count"] == 1

    provider = MangaBakaProvider(dump_manager=mgr)
    results = await provider.search("Nia Liston: The Merciless Maiden Vol. 1")
    assert len(results) == 1
    cand = results[0]
    assert cand.external_id == "101"
    assert cand.title == "Nia Liston: The Merciless Maiden"
    assert cand.publisher == "J-Novel Club"
    assert cand.language == "ja"
    assert cand.content_rating == "TEEN"
    assert "Light Novel" in cand.genres and "Fantasy" in cand.genres and "Action" in cand.genres
    assert "Isekai" in cand.tags and "Reincarnation" in cand.tags
    assert "Final Boss Secret" not in cand.tags  # Spoiler excluded
    assert "Umikaze Minamino" in cand.authors and "Kaduho" in cand.authors

    # Merged URL lookup resolves cleanly to series 101
    merged_cand = await provider.fetch_by_url("https://mangabaka.org/series/999")
    assert merged_cand is not None
    assert merged_cand.external_id == "101"

    bw_links = await provider.find_bookwalker_links("Nia Liston")
    assert bw_links and "bookwalker.com/series/30TVF0GJSM1G" in bw_links[0][0]


@pytest.mark.asyncio
async def test_jnovel_and_bookwalker_providers():
    # 1. J-Novel Club MockTransport
    def jn_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("format") == "json"
        if request.url.path == "/app/v2/series":
            return httpx.Response(
                200,
                json={
                    "series": [
                        {
                            "id": "jn-series-1",
                            "slug": "putting-a-price-on-world-peace",
                            "title": "Putting a Price on World Peace",
                            "originalTitle": "Sekai Heiwa no Nedan",
                            "type": "NOVEL",
                            "description": "<p>Economics meets dragon diplomacy.</p>",
                            "tags": ["Fantasy", "Economics", "Adventure"],
                            "matureContent": False,
                            "publishing": "2026-01-15T00:00:00Z",
                        }
                    ]
                },
            )
        if request.url.path == "/app/v2/series/putting-a-price-on-world-peace":
            return httpx.Response(
                200,
                json={
                    "id": "jn-series-1",
                    "slug": "putting-a-price-on-world-peace",
                    "title": "Putting a Price on World Peace",
                    "type": "NOVEL",
                    "description": "<p>Economics meets dragon diplomacy.</p>",
                    "tags": ["Fantasy", "Economics", "Adventure"],
                },
            )
        if request.url.path == "/app/v2/series/putting-a-price-on-world-peace/volumes":
            return httpx.Response(
                200,
                json={
                    "volumes": [
                        {
                            "id": "vol-1",
                            "number": 1,
                            "title": "Putting a Price on World Peace Volume 1",
                            "shortTitle": "Volume 1",
                            "label": "J-Novel Heart",
                            "isbn": "9781718399999",
                            "publishing": "2026-02-01T00:00:00Z",
                            "creators": [
                                {"name": "Aoi Sato", "role": "AUTHOR"},
                                {"name": "Neko Artist", "role": "ILLUSTRATOR"},
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(base_url="https://labs.j-novel.club", transport=httpx.MockTransport(jn_handler)) as jn_http:
        jn_prov = JNovelClubProvider(http_client=jn_http, min_request_interval=0.0)
        searched = await jn_prov.search("Putting a Price on World Peace", target_type="book", volume_number=1)
        assert len(searched) == 1
        assert searched[0].publisher == "J-Novel Heart"
        assert searched[0].authors == ["Aoi Sato"]
        assert "Light Novel" in searched[0].genres
        assert "Economics" in searched[0].tags

        fetched = await jn_prov.fetch_by_url("https://j-novel.club/series/putting-a-price-on-world-peace")
        assert fetched is not None
        assert fetched.url == "https://j-novel.club/series/putting-a-price-on-world-peace"
        assert fetched.language == "en"

    # 2. BookWalker MockTransport (Volume + Series enrichment + Cloudflare 403 block)
    vol_html = """
    <html>
      <head>
        <script type="application/ld+json">
        {
          "@type": ["Book", "Product"],
          "name": "Nia Liston: The Merciless Maiden Volume 1",
          "description": "Volume 1 synopsis.",
          "inLanguage": "en",
          "isbn": "9781718351111",
          "datePublished": "2023-08-22T00:00:00Z",
          "brand": {"name": "J-Novel Club"},
          "author": [{"name": "Umikaze Minamino"}]
        }
        </script>
        <script type="application/ld+json">
        {"@type": "BreadcrumbList", "itemListElement": [{"name": "Novels"}]}
        </script>
      </head>
      <body>
        <a href="/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden">Nia Liston Series</a>
        <a href="/browse?filter.contributor=Umikaze+Minamino">Umikaze Minamino</a>
        <a href="/browse?filter.publisher=J-Novel+Club">J-Novel Club</a>
        <a href="/browse?filter.tags.include=Martial+Arts">Martial Arts</a>
      </body>
    </html>
    """
    series_html = """
    <html>
      <head>
        <title>Nia Liston: The Merciless Maiden | BOOK☆WALKER</title>
        <meta name="description" content="Series overview for Nia Liston." />
      </head>
      <body>
        <a href="/volume/23D2B0KW0X50/nia-liston-the-merciless-maiden-volume-1">Volume 1</a>
        <a href="/browse?filter.tags.include=Isekai">Isekai</a>
        <a href="/browse?filter.tags.include=Strong+Female+Lead">Strong Female Lead</a>
      </body>
    </html>
    """

    def bw_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "cf-blocked" in path:
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Just a moment... cf-turnstile")
        if path.startswith("/volume/23D2B0KW0X50"):
            return httpx.Response(200, text=vol_html)
        if path.startswith("/series/30TVF0GJSM1G"):
            return httpx.Response(200, text=series_html)
        return httpx.Response(404)

    async with httpx.AsyncClient(base_url="https://bookwalker.com", transport=httpx.MockTransport(bw_handler)) as bw_http:
        bw_prov = BookWalkerProvider(http_client=bw_http, min_request_interval=0.0)
        bw_vol = await bw_prov.fetch_by_url("https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-the-merciless-maiden-volume-1")
        assert bw_vol is not None
        assert "Light Novel" in bw_vol.genres
        assert "Martial Arts" in bw_vol.tags
        assert "Isekai" in bw_vol.tags
        assert bw_vol.publisher == "J-Novel Club"

        bw_series = await bw_prov.fetch_by_url("https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden?tab=volumes")
        assert bw_series is not None
        assert "Strong Female Lead" in bw_series.tags
        assert bw_series.authors == ["Umikaze Minamino"]

        with pytest.raises(RuntimeError, match="anti-bot challenge"):
            await bw_prov.fetch_by_url("https://bookwalker.com/volume/ABC999/cf-blocked")


@pytest.mark.asyncio
async def test_mapping_queue_series_spread_rules_and_writeback(tmp_path, monkeypatch):
    # Ensure UI assets contain no unsafe inline handlers
    html_text = Path("app/templates/mapping.html").read_text(encoding="utf-8")
    js_text = Path("app/static/mapping.js").read_text(encoding="utf-8")
    assert "onclick=" not in html_text.lower()
    assert "onclick=" not in js_text.lower()

    mb_db = tmp_path / "mb_queue.sqlite"
    _create_mock_mangabaka_db(mb_db)
    monkeypatch.setattr(settings, "mangabaka_db_path", str(mb_db))
    monkeypatch.setattr(metadata_mapping_service.mangabaka_manager, "db_path", str(mb_db))

    await app_db.connect()
    AuthService.cache_session(_admin_session())
    admin_headers = {"Authorization": "Bearer tok_mapping_admin"}

    # Seed library, 2-volume series with missing metadata, and a rule that transforms fetched tag
    await app_db.upsert_libraries([{"id": 92, "name": "MappingTestLib", "paths": [{"path": "/maplib"}]}])
    await app_db.upsert_series_batch([
        {
            "id": "920-epub",
            "library_id": 92,
            "name": "Nia Liston: The Merciless Maiden",
            "slug": "nia-liston-the-merciless-maiden",
            "raw_json": json.dumps({"id": "920-epub", "name": "Nia Liston: The Merciless Maiden", "metadata": {"title": "Nia Liston: The Merciless Maiden"}}),
        }
    ])
    await app_db.upsert_books_batch([
        {
            "id": 9201,
            "series_id": "920-epub",
            "library_id": 92,
            "name": "Nia Liston Vol 1",
            "number": 1.0,
            "raw_json": json.dumps({"id": 9201, "metadata": {"title": "Nia Liston Vol 1"}}),
        },
        {
            "id": 9202,
            "series_id": "920-epub",
            "library_id": 92,
            "name": "Nia Liston Vol 2",
            "number": 2.0,
            "raw_json": json.dumps({"id": 9202, "metadata": {"title": "Nia Liston Vol 2"}}),
        },
    ])

    rule_row = await app_db.create_metadata_rule(
        validate_rule_payload({
            "name": "Isekai -> Adventurous Mood",
            "enabled": True,
            "source_field": "tag",
            "match_type": "case_insensitive",
            "match_pattern": "isekai",
            "action": "add_to",
            "target_field": "mood",
            "target_value": "Adventurous",
        })
    )

    wb_calls = []

    async def fake_update_book_metadata(book_id, metadata, token=None, clear_flags=None):
        wb_calls.append({"book_id": book_id, "metadata": metadata, "clear_flags": clear_flags})
        return {"id": book_id, "metadata": metadata}

    monkeypatch.setattr(grimmory_client, "update_book_metadata", fake_update_book_metadata)

    queue_id = None
    extra_qid = None
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Auth check on HTML page
            anon_html = await client.get("/mapping", follow_redirects=False)
            assert anon_html.status_code == 302

            auth_html = await client.get("/mapping", headers=admin_headers)
            assert auth_html.status_code == 200
            assert "btn-enqueue-items" in auth_html.text
            assert "btn-approve-writeback" in auth_html.text

            # Enqueue series
            enq_res = await client.post(
                "/admin/api/mapping/enqueue",
                json={
                    "target_type": "series",
                    "library_id": 92,
                    "missing_only": True,
                    "providers": ["mangabaka"],
                    "auto_start": False,
                },
                headers=admin_headers,
            )
            assert enq_res.status_code == 200
            assert enq_res.json()["queued"] == 1

            q_res = await client.get("/admin/api/mapping/queue?status=pending_fetch&library_id=92", headers=admin_headers)
            assert q_res.status_code == 200
            items = q_res.json()["items"]
            assert len(items) == 1
            queue_id = items[0]["id"]

            # Search using local MangaBaka DB
            s_res = await client.post(
                f"/admin/api/mapping/queue/{queue_id}/search",
                json={"query": "Nia Liston", "providers": ["mangabaka"]},
                headers=admin_headers,
            )
            assert s_res.status_code == 200
            searched_item = s_res.json()["item"]
            assert searched_item["status"] == "pending_review"
            assert searched_item["selected_provider"] == "mangabaka"

            # Select candidate explicitly
            sel_res = await client.post(
                f"/admin/api/mapping/queue/{queue_id}/select",
                json={"candidate_index": 0},
                headers=admin_headers,
            )
            assert sel_res.status_code == 200

            # Preview approval -> should show spread across 2 volumes AND active Metadata Rule applied!
            prev_res = await client.get(
                f"/admin/api/mapping/queue/{queue_id}/preview?merge_mode=fill_missing&apply_rules=true",
                headers=admin_headers,
            )
            assert prev_res.status_code == 200
            prev = prev_res.json()
            assert prev["affected_books_count"] == 2
            assert rule_row["id"] in prev["matched_rule_ids"]
            assert "Adventurous" in prev["after"]["moods"]
            assert prev["after"]["language"] == "ja"
            assert prev["after"]["publisher"] == "J-Novel Club"

            # Approve & Write Back -> spreads metadata to both volumes in SQLite & Grimmory
            app_res = await client.post(
                f"/admin/api/mapping/queue/{queue_id}/approve",
                json={"merge_mode": "fill_missing", "apply_rules": True, "writeback": True},
                headers=admin_headers,
            )
            assert app_res.status_code == 200
            app_data = app_res.json()
            assert app_data["status"] == "applied"
            assert app_data["affected_books"] == 2
            assert app_data["written_back_books"] == 2
            assert {c["book_id"] for c in wb_calls} == {9201, 9202}

            for bid in (9201, 9202):
                book = await app_db.get_active_book_by_id_for_rules(bid)
                assert book is not None
                b_raw = json.loads(book["raw_json"])
                assert "Adventurous" in b_raw["metadata"]["moods"]
                assert b_raw["metadata"]["publisher"] == "J-Novel Club"
                assert b_raw["metadata"]["language"] == "ja"

            # Reject & Delete & Clear workflow on a book queue item
            enq_book = await client.post(
                "/admin/api/mapping/enqueue",
                json={"target_type": "book", "target_ids": ["9201"], "missing_only": False, "auto_start": False},
                headers=admin_headers,
            )
            assert enq_book.status_code == 200
            qb = await client.get("/admin/api/mapping/queue?status=pending_fetch&target_type=book&library_id=92", headers=admin_headers)
            extra_qid = qb.json()["items"][0]["id"]

            rej_res = await client.post(f"/admin/api/mapping/queue/{extra_qid}/reject", headers=admin_headers)
            assert rej_res.status_code == 200
            assert rej_res.json()["item"]["status"] == "rejected"

            clr_res = await client.post("/admin/api/mapping/queue/clear", json={"status": "rejected"}, headers=admin_headers)
            assert clr_res.status_code == 200
            assert clr_res.json()["removed"] >= 1
            extra_qid = None

            del_res = await client.delete(f"/admin/api/mapping/queue/{queue_id}", headers=admin_headers)
            assert del_res.status_code == 200
            queue_id = None
    finally:
        if queue_id is not None:
            await app_db.delete_mapping_queue_item(queue_id)
        if extra_qid is not None:
            await app_db.delete_mapping_queue_item(extra_qid)
        await app_db.delete_metadata_rule(rule_row["id"])
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM books WHERE id IN (9201, 9202)")
            await wdb.execute("DELETE FROM series WHERE id = '920-epub'")
            await wdb.execute("DELETE FROM libraries WHERE id = 92")
            await wdb.commit()


@pytest.mark.asyncio
async def test_koakuma_provider_search_fetch_tags_and_errors(tmp_path, monkeypatch):
    from app.services.metadata_providers.koakuma import KoakumaProvider

    captured_requests = []

    def koa_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        assert request.headers.get("accept") == "application/vnd.api+json"
        path = request.url.path

        if path == "/api/v1/galleries":
            q_val = request.url.params.get("filter[q]") or ""
            # Colon/bracket sanitization ensures search filter stays valid
            assert ":" not in q_val
            return httpx.Response(
                200,
                json={
                    "jsonapi": {"version": "1.1"},
                    "data": [
                        {
                            "type": "galleries",
                            "id": "7",
                            "attributes": {
                                "title": "Sweet Home Garden",
                                "url": "/g/7",
                                "cover": None,
                                "category": {"slug": "manga", "name": "Manga", "url": "/categories/manga"},
                                "partition": {"slug": "main", "name": "Main"},
                                "language": {"code": "jp", "name": "Japanese"},
                                "pages": 32,
                                "expunged": False,
                                "published_at": "2026-11-20T09:14:00Z",
                            },
                            "relationships": {
                                "tags": {
                                    "data": [
                                        {"type": "tags", "id": "1"},
                                        {"type": "tags", "id": "2"},
                                        {"type": "tags", "id": "3"},
                                        {"type": "tags", "id": "4"},
                                        {"type": "tags", "id": "5"},
                                    ]
                                }
                            },
                        },
                        {
                            "type": "galleries",
                            "id": "99",
                            "attributes": {
                                "title": "Sweet Home Garden Expunged",
                                "url": "/g/99",
                                "cover": None,
                                "category": {"slug": "manga", "name": "Manga", "url": "/categories/manga"},
                                "partition": {"slug": "main", "name": "Main"},
                                "language": {"code": "en", "name": "English"},
                                "pages": 12,
                                "expunged": True,
                                "published_at": "2026-10-01T00:00:00Z",
                            },
                        },
                    ],
                    "included": [
                        {"type": "tags", "id": "1", "attributes": {"name": "sato_aoi", "namespace": "artist", "url": "/tags/1"}},
                        {"type": "tags", "id": "2", "attributes": {"name": "studio_beta", "namespace": "group", "url": "/tags/2"}},
                        {"type": "tags", "id": "3", "attributes": {"name": "stockings", "namespace": "female", "url": "/tags/3"}},
                        {"type": "tags", "id": "4", "attributes": {"name": "glasses", "namespace": "male", "url": "/tags/4"}},
                        {"type": "tags", "id": "5", "attributes": {"name": "original", "namespace": "parody", "url": "/tags/5"}},
                    ],
                },
            )

        if path == "/api/v1/galleries/8":
            return httpx.Response(301, headers={"Location": "https://koakuma.si/api/v1/galleries/7"})

        if path == "/api/v1/galleries/7":
            return httpx.Response(
                200,
                json={
                    "jsonapi": {"version": "1.1"},
                    "data": {
                        "type": "galleries",
                        "id": "7",
                        "attributes": {
                            "title": "Sweet Home Garden",
                            "url": "/g/7",
                            "cover": None,
                            "category": {"slug": "non-h", "name": "Non-H", "url": "/categories/non-h"},
                            "partition": {"slug": "main", "name": "Main"},
                            "language": {"code": "en", "name": "English"},
                            "pages": 32,
                            "expunged": False,
                            "published_at": "2026-11-20T09:14:00Z",
                        },
                        "relationships": {"tags": {"data": [{"type": "tags", "id": "3"}]}},
                    },
                    "included": [
                        {"type": "tags", "id": "3", "attributes": {"name": "stockings", "namespace": "female", "url": "/tags/3"}}
                    ],
                },
            )

        if path == "/api/v1/galleries/8333":
            return httpx.Response(
                200,
                json={
                    "jsonapi": {"version": "1.1"},
                    "data": {
                        "type": "galleries",
                        "id": "8333",
                        "attributes": {
                            "title": "[Crew] !? Legendary Succubus App (Comic Bavel 2022-03)",
                            "url": "/g/8333",
                            "cover": None,
                            "category": {"slug": "manga", "name": "Manga", "url": "/categories/manga"},
                            "partition": {"slug": "koharu", "name": "Koharu"},
                            "language": {"code": "gb", "name": "English"},
                            "pages": 4,
                            "expunged": False,
                            "published_at": "2023-05-05T22:55:23Z",
                        },
                        "relationships": {"tags": {"data": []}},
                    },
                    "included": [],
                },
            )

        if path == "/api/v1/galleries/404":
            return httpx.Response(404, json={"errors": [{"status": "404", "detail": "Not found"}]})
        if path == "/api/v1/galleries/401":
            return httpx.Response(401, json={"errors": [{"status": "401", "detail": "Invalid key"}]})
        if path == "/api/v1/galleries/403-human":
            return httpx.Response(
                403,
                json={"errors": [{"status": "403", "detail": "Human check required", "links": {"type": "/api/v1/problems/human-check"}}]},
            )
        if path == "/api/v1/galleries/403-age":
            return httpx.Response(
                403,
                json={"errors": [{"status": "403", "detail": "Confirm 18+", "links": {"type": "https://koakuma.si/api/v1/problems/age-gate"}}]},
            )
        if path == "/api/v1/galleries/429":
            return httpx.Response(
                429,
                headers={"Retry-After": "12"},
                json={"errors": [{"status": "429", "detail": "Too many requests", "meta": {"retry": 12}}]},
            )
        if path == "/api/v1/galleries/503":
            return httpx.Response(503, headers={"Retry-After": "60"}, json={"errors": [{"status": "503", "detail": "Maintenance"}]})
        return httpx.Response(404)

    async with httpx.AsyncClient(follow_redirects=True, transport=httpx.MockTransport(koa_handler)) as koa_http:
        prov = KoakumaProvider(
            base_url="https://koakuma.si",
            api_key="koa_secret_key",
            http_client=koa_http,
            min_request_interval=0.0,
            min_search_interval=0.0,
        )

        # URL matching (standard, shorthand, and custom KOAKUMA_URL)
        assert prov.supports_url("https://koakuma.si/g/7")
        assert prov.supports_url("https://koakuma.si/api/v1/galleries/7")
        assert prov.supports_url("koakuma:7")
        assert not prov.supports_url("https://bookwalker.com/volume/ABC/xyz")

        # Search query with colon triggers sanitized search and filters out expunged gallery
        found = await prov.search("Sweet Home: Garden Vol. 1")
        assert len(found) == 1
        assert captured_requests[-1].headers.get("authorization") == "Bearer koa_secret_key"
        c = found[0]
        assert c.provider == "koakuma"
        assert c.external_id == "7"
        assert c.authors == ["sato_aoi", "studio_beta"]
        assert c.tags == ["stockings", "glasses", "original"]
        assert c.genres == ["Manga"]
        assert c.language == "ja"
        assert c.content_rating == "EXPLICIT"
        assert c.age_rating == 18
        assert c.published_date == "2026-11-20"
        assert c.url == "https://koakuma.si/g/7"

        # 301 merged gallery redirect + non-h leaves rating unset
        fetched_merged = await prov.fetch_by_url("koakuma:8")
        assert fetched_merged is not None
        assert fetched_merged.external_id == "7"
        assert fetched_merged.genres == ["Non-H"]
        assert fetched_merged.content_rating is None
        assert fetched_merged.age_rating is None

        # Explicit koakuma.moe URL routes to pasted host even when provider base_url differs,
        # normalizes flag code gb -> en, falls back to [Crew] author, and includes tags_hint
        moe_cand = await prov.fetch_by_url("https://koakuma.moe/g/8333")
        assert moe_cand is not None
        assert captured_requests[-1].url.host == "koakuma.moe"
        assert moe_cand.url == "https://koakuma.moe/g/8333"
        assert moe_cand.language == "en"
        assert moe_cand.authors == ["Crew"]
        assert moe_cand.tags == []
        assert "Tags per gallery" in moe_cand.extra.get("tags_hint", "")

        assert KoakumaProvider._extract_authors_from_title("(C101) [Circle A (Artist B)] Sample Title") == ["Artist B", "Circle A"]
        assert KoakumaProvider._extract_authors_from_title("[English] Plain Title") == []

        # Error states
        assert await prov.fetch_by_url("koakuma:404") is None
        with pytest.raises(RuntimeError, match="HTTP 401"):
            await prov.fetch_by_url("koakuma:401")
        with pytest.raises(RuntimeError, match="human-check"):
            await prov.fetch_by_url("koakuma:403-human")
        with pytest.raises(RuntimeError, match="age-gate"):
            await prov.fetch_by_url("koakuma:403-age")
        with pytest.raises(RuntimeError, match="Retry after 12s"):
            await prov.fetch_by_url("koakuma:429")
        with pytest.raises(RuntimeError, match="maintenance"):
            await prov.fetch_by_url("koakuma:503")

        # End-to-end queue search by pasted Koakuma URL + custom KOAKUMA_URL
        monkeypatch.setattr(settings, "koakuma_url", "https://mirror.example.org")
        monkeypatch.setattr(settings, "koakuma_api_key", "koa_secret_key")
        monkeypatch.setattr(settings, "config_path", str(tmp_path / "test_config.json"))
        saved = settings.save_config_file({"koakuma_url": "https://mirror.example.org/", "koakuma_api_key": ""})
        assert saved["koakuma_url"] == "https://mirror.example.org"
        assert saved["koakuma_api_key"] == "koa_secret_key"

        assert metadata_mapping_service.koakuma_provider.supports_url("https://mirror.example.org/g/7")

        await app_db.connect()
        AuthService.cache_session(_admin_session())
        admin_headers = {"Authorization": "Bearer tok_mapping_admin"}
        await app_db.upsert_libraries([{"id": 93, "name": "KoakumaLib", "paths": [{"path": "/koalib"}]}])
        await app_db.upsert_series_batch([
            {
                "id": "930-cbz",
                "library_id": 93,
                "name": "Sweet Home Garden",
                "slug": "sweet-home-garden",
                "raw_json": json.dumps({"id": "930-cbz", "name": "Sweet Home Garden", "metadata": {"title": "Sweet Home Garden"}}),
            }
        ])
        await app_db.upsert_books_batch([
            {
                "id": 9301,
                "series_id": "930-cbz",
                "library_id": 93,
                "name": "Sweet Home Garden",
                "number": 1.0,
                "raw_json": json.dumps({"id": 9301, "metadata": {"title": "Sweet Home Garden"}}),
            }
        ])

        monkeypatch.setattr(metadata_mapping_service.koakuma_provider, "_client", koa_http)
        monkeypatch.setattr(metadata_mapping_service.koakuma_provider, "_min_interval", 0.0)
        qid = None
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                enq = await client.post(
                    "/admin/api/mapping/enqueue",
                    json={"target_type": "book", "library_id": 93, "target_ids": ["9301"], "missing_only": False, "auto_start": False},
                    headers=admin_headers,
                )
                assert enq.status_code == 200
                qlist = await client.get("/admin/api/mapping/queue?library_id=93", headers=admin_headers)
                qid = qlist.json()["items"][0]["id"]

                # Paste custom-domain Koakuma URL directly into search
                sres = await client.post(
                    f"/admin/api/mapping/queue/{qid}/search",
                    json={"query": "https://mirror.example.org/g/7"},
                    headers=admin_headers,
                )
                assert sres.status_code == 200
                item = sres.json()["item"]
                assert item["selected_provider"] == "koakuma"
                assert item["status"] == "pending_review"
                assert "stockings" in item["proposed_metadata"]["tags"]

                prev = await client.get(f"/admin/api/mapping/queue/{qid}/preview?merge_mode=fill_missing", headers=admin_headers)
                assert prev.status_code == 200
                assert "stockings" in prev.json()["after"]["tags"]
        finally:
            if qid is not None:
                await app_db.delete_mapping_queue_item(qid)
            async with app_db.write_db() as wdb:
                await wdb.execute("DELETE FROM books WHERE id = 9301")
                await wdb.execute("DELETE FROM series WHERE id = '930-cbz'")
                await wdb.execute("DELETE FROM libraries WHERE id = 93")
                await wdb.commit()


@pytest.mark.asyncio
async def test_manual_match_catalog_and_link_drop(tmp_path, monkeypatch):
    html_text = Path("app/templates/mapping.html").read_text(encoding="utf-8")
    js_text = Path("app/static/mapping.js").read_text(encoding="utf-8")
    assert "onclick=" not in html_text.lower()
    assert "onclick=" not in js_text.lower()

    mb_db = tmp_path / "mb_manual.sqlite"
    _create_mock_mangabaka_db(mb_db)
    monkeypatch.setattr(settings, "mangabaka_db_path", str(mb_db))
    monkeypatch.setattr(metadata_mapping_service.mangabaka_manager, "db_path", str(mb_db))
    monkeypatch.setattr(settings, "koakuma_url", "https://koakuma.si")

    def koa_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/galleries/7":
            return httpx.Response(
                200,
                json={
                    "jsonapi": {"version": "1.1"},
                    "data": {
                        "type": "galleries",
                        "id": "7",
                        "attributes": {
                            "title": "Garden Short",
                            "url": "/g/7",
                            "cover": None,
                            "category": {"slug": "manga", "name": "Manga", "url": "/categories/manga"},
                            "partition": {"slug": "main", "name": "Main"},
                            "language": {"code": "jp", "name": "Japanese"},
                            "pages": 24,
                            "expunged": False,
                            "published_at": "2026-12-01T00:00:00Z",
                        },
                        "relationships": {"tags": {"data": [{"type": "tags", "id": "3"}]}},
                    },
                    "included": [
                        {"type": "tags", "id": "3", "attributes": {"name": "stockings", "namespace": "female", "url": "/tags/3"}}
                    ],
                },
            )
        return httpx.Response(404)

    await app_db.connect()
    AuthService.cache_session(_admin_session())
    admin_headers = {"Authorization": "Bearer tok_mapping_admin"}

    await app_db.upsert_libraries([{"id": 94, "name": "ManualMatchLib", "paths": [{"path": "/manual"}]}])
    await app_db.upsert_series_batch([
        {
            "id": "940-epub",
            "library_id": 94,
            "name": "Nia Liston Series",
            "slug": "nia-liston-series",
            "books_count": 2,
            "raw_json": json.dumps({"id": "940-epub", "name": "Nia Liston Series"}),
        },
        {
            "id": "941-cbz",
            "library_id": 94,
            "name": "Garden Short",
            "slug": "garden-short",
            "books_count": 1,
            "raw_json": json.dumps({"id": "941-cbz", "name": "Garden Short", "summary": "Complete summary", "tags": ["Manga"]}),
        },
    ])
    await app_db.upsert_books_batch([
        {
            "id": 9401,
            "series_id": "940-epub",
            "library_id": 94,
            "name": "Nia Liston Vol 1",
            "number": 1.0,
            "raw_json": json.dumps({"id": 9401, "metadata": {"title": "Nia Liston Vol 1"}}),
        },
        {
            "id": 9402,
            "series_id": "940-epub",
            "library_id": 94,
            "name": "Nia Liston Vol 2",
            "number": 2.0,
            "raw_json": json.dumps({"id": 9402, "metadata": {"title": "Nia Liston Vol 2", "description": "Has desc", "tags": ["Fantasy"]}}),
        },
        {
            "id": 9403,
            "series_id": "941-cbz",
            "library_id": 94,
            "name": "Garden Short",
            "number": 1.0,
            "raw_json": json.dumps({"id": 9403, "metadata": {"title": "Garden Short"}}),
        },
    ])
    await app_db.rebuild_taxonomy_tables(from_books_raw=False)

    created_qids = []
    async with httpx.AsyncClient(follow_redirects=True, transport=httpx.MockTransport(koa_handler)) as koa_http:
        monkeypatch.setattr(metadata_mapping_service.koakuma_provider, "_client", koa_http)
        monkeypatch.setattr(metadata_mapping_service.koakuma_provider, "_min_interval", 0.0)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1. Manual Match UI elements present
                page_res = await client.get("/mapping", headers=admin_headers)
                assert page_res.status_code == 200
                assert "mapping-panel-manual" in page_res.text
                assert "manual-match-tbody" in page_res.text

                # 2. Catalog browse (books): pagination, search, missing_only
                cat_all = await client.get("/admin/api/mapping/catalog?target_type=book&library_id=94&page=0&size=2", headers=admin_headers)
                assert cat_all.status_code == 200
                data_all = cat_all.json()
                assert data_all["total"] == 3
                assert len(data_all["items"]) == 2
                assert data_all["has_more"] is True

                cat_search = await client.get("/admin/api/mapping/catalog?target_type=book&library_id=94&search=Garden", headers=admin_headers)
                assert cat_search.status_code == 200
                assert cat_search.json()["total"] == 1
                assert cat_search.json()["items"][0]["target_id"] == "9403"

                cat_missing = await client.get("/admin/api/mapping/catalog?target_type=book&library_id=94&missing_only=true", headers=admin_headers)
                assert cat_missing.status_code == 200
                missing_ids = {row["target_id"] for row in cat_missing.json()["items"]}
                assert missing_ids == {"9401", "9403"}

                # 3. Series catalog browse
                cat_ser = await client.get("/admin/api/mapping/catalog?target_type=series&library_id=94&missing_only=true", headers=admin_headers)
                assert cat_ser.status_code == 200
                assert [r["target_id"] for r in cat_ser.json()["items"]] == ["940-epub"]

                # 4. Drop MangaBaka URL onto book 9401 (auto_apply=False keeps pending_review for test)
                mm1 = await client.post(
                    "/admin/api/mapping/manual-match",
                    json={"target_type": "book", "target_id": "9401", "url": "https://mangabaka.org/series/101", "auto_apply": False},
                    headers=admin_headers,
                )
                assert mm1.status_code == 200
                item1 = mm1.json()["item"]
                created_qids.append(item1["id"])
                assert item1["status"] == "pending_review"
                assert item1["selected_provider"] == "mangabaka"

                # 5. Drop Koakuma URL onto book 9403
                mm2 = await client.post(
                    "/admin/api/mapping/manual-match",
                    json={"target_type": "book", "target_id": "9403", "url": "https://koakuma.si/g/7", "auto_apply": False},
                    headers=admin_headers,
                )
                assert mm2.status_code == 200
                item2 = mm2.json()["item"]
                created_qids.append(item2["id"])
                assert item2["status"] == "pending_review"
                assert item2["selected_provider"] == "koakuma"
                assert "stockings" in item2["proposed_metadata"]["tags"]

                # 6. Catalog now reflects queue_id, queue_status, and unmapped_only filter excludes matched rows
                cat_unmapped = await client.get("/admin/api/mapping/catalog?target_type=book&library_id=94&unmapped_only=true", headers=admin_headers)
                assert cat_unmapped.status_code == 200
                assert [r["target_id"] for r in cat_unmapped.json()["items"]] == ["9402"]

                cat_mapped = await client.get("/admin/api/mapping/catalog?target_type=book&library_id=94&search=Nia%20Liston%20Vol%201", headers=admin_headers)
                assert cat_mapped.status_code == 200
                mapped_row = cat_mapped.json()["items"][0]
                assert mapped_row["queue_id"] == item1["id"]
                assert mapped_row["queue_status"] == "pending_review"
                assert mapped_row["selected_provider"] == "mangabaka"

                # 7. Re-dropping a different URL onto already-queued book reuses/updates queue item cleanly
                mm_upd = await client.post(
                    "/admin/api/mapping/manual-match",
                    json={"target_type": "book", "target_id": "9401", "url": "https://koakuma.si/g/7", "auto_apply": False},
                    headers=admin_headers,
                )
                assert mm_upd.status_code == 200
                assert mm_upd.json()["item"]["id"] == item1["id"]
                assert mm_upd.json()["item"]["selected_provider"] == "koakuma"

                # 8. Validation errors return HTTP 400
                bad_empty = await client.post(
                    "/admin/api/mapping/manual-match",
                    json={"target_type": "book", "target_id": "9401", "url": "   "},
                    headers=admin_headers,
                )
                assert bad_empty.status_code == 400

                bad_id = await client.post(
                    "/admin/api/mapping/manual-match",
                    json={"target_type": "book", "target_id": "99999999", "url": "https://koakuma.si/g/7"},
                    headers=admin_headers,
                )
                assert bad_id.status_code == 400
        finally:
            for qid in created_qids:
                await app_db.delete_mapping_queue_item(qid)
            async with app_db.write_db() as wdb:
                await wdb.execute("DELETE FROM books WHERE id IN (9401, 9402, 9403)")
                await wdb.execute("DELETE FROM series WHERE id IN ('940-epub', '941-cbz')")
                await wdb.execute("DELETE FROM libraries WHERE id = 94")
                await wdb.commit()


@pytest.mark.asyncio
async def test_provider_url_validation_rejects_spoofed_hosts(tmp_path):
    # 1. Provider URL matching rejects substring-in-path / suffix bypasses (CodeQL #17)
    bw = BookWalkerProvider()
    assert bw.supports_url("https://bookwalker.com/series/30TVF0GJSM1G/nia-liston")
    assert bw.supports_url("https://www.bookwalker.com/volume/23D2B0KW0X50/nia-liston")
    assert not bw.supports_url("https://evil.example/bookwalker.com/series/30TVF0GJSM1G")
    assert not bw.supports_url("https://evil-bookwalker.com/series/30TVF0GJSM1G")
    assert not bw.supports_url("javascript://bookwalker.com/series/30TVF0GJSM1G")
    with pytest.raises(ValueError, match="allowed BookWalker host"):
        await bw._fetch_html("https://evil.example/bookwalker.com/series/30TVF0GJSM1G")

    jn = JNovelClubProvider()
    assert jn.supports_url("https://j-novel.club/series/putting-a-price-on-world-peace")
    assert jn.supports_url("https://www.j-novel.club/s/putting-a-price-on-world-peace")
    assert not jn.supports_url("https://evil.example/j-novel.club/series/test")
    assert not jn.supports_url("https://evil-j-novel.club/series/test")

    # 2. MangaBaka find_bookwalker_links skips spoofed host links in series_links
    mb_db = tmp_path / "mb_sec.sqlite"
    _create_mock_mangabaka_db(mb_db)
    conn = sqlite3.connect(str(mb_db))
    try:
        conn.execute(
            "INSERT INTO series_links VALUES (?, ?, ?, ?)",
            (101, "https://evil.example/bookwalker.com/series/FAKE123", "Spoofed", 0),
        )
        conn.execute(
            "INSERT INTO series_links VALUES (?, ?, ?, ?)",
            (101, "https://evil-bookwalker.com/series/FAKE456", "Spoofed2", 0),
        )
        conn.commit()
    finally:
        conn.close()

    mgr = MangaBakaDumpManager(db_path=str(mb_db))
    mb_prov = MangaBakaProvider(dump_manager=mgr)
    bw_links = await mb_prov.find_bookwalker_links("Nia Liston", limit=5)
    assert [u for u, _ in bw_links] == [
        "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden"
    ]

    # 3. mapping.js removes raw DOM/DataTransfer fallback & uses toSafeHttpUrl (CodeQL #18, #19, #20)
    js_text = Path("app/static/mapping.js").read_text(encoding="utf-8")
    assert "qItem.selected_url || cleaned" not in js_text
    assert "function toSafeHttpUrl" in js_text
    assert "new URL(trimmed)" in js_text


@pytest.mark.asyncio
async def test_bookwalker_chapters_descriptions_isbn_policies_and_series_modal(tmp_path, monkeypatch):
    from app.services.metadata_mapping import merge_candidate_into_book_raw
    from app.services.metadata_providers.bookwalker import _combine_descriptions
    from app.services.metadata_rules import format_description_for_grimmory

    # 1. Verify UI has modal & links to Settings (no duplicated policy form) with zero inline onclick=
    html_text = Path("app/templates/mapping.html").read_text(encoding="utf-8")
    settings_html_text = Path("app/templates/settings.html").read_text(encoding="utf-8")
    js_text = Path("app/static/mapping.js").read_text(encoding="utf-8")
    assert "bw-series-modal" in html_text
    assert "/settings#mapping-providers-settings" in html_text
    assert "pref-mode-" not in html_text
    assert "mfm-{{ field }}" in settings_html_text
    assert "onclick=" not in html_text.lower()
    assert "onclick=" not in js_text.lower()

    # 2. Verify description combination & deduplication
    short_blurb = "The tale of running a weak government and full of unexpected surprises!"
    long_blurb = (
        "Wein, a young prince, is in charge of the politics in a weak country with no resources.\n"
        "Together with Ninym, he shows his brilliant skills.\n\n"
        '"Sell the country and get out of here"!\n'
        "The tale of running a weak government and full of unexpected surprises, begins here!"
    )
    combined = _combine_descriptions(short_blurb, long_blurb)
    assert combined == f"{short_blurb}\n\n{long_blurb}"
    assert _combine_descriptions("short blurb", "Intro short blurb outro") == "Intro short blurb outro"

    # 3. Verify merge_candidate_into_book_raw per-field policies
    base_book = {
        "id": 9501,
        "metadata": {
            "title": "Genius Prince #1",
            "description": "Existing description",
            "tags": ["ExistingTag"],
            "isbn10": "1234567890",
        },
    }
    cand = {
        "description": combined,
        "tags": ["Fantasy", "ExistingTag"],
        "isbn": "9798891402799",
    }
    ignored_isbn = merge_candidate_into_book_raw(
        base_book,
        cand,
        field_modes={"isbn": "ignore", "tags": "merge", "description": "fill_missing"},
    )
    assert ignored_isbn["metadata"]["isbn10"] == "1234567890"
    assert "isbn13" not in ignored_isbn["metadata"]
    assert ignored_isbn["metadata"]["tags"] == ["ExistingTag", "Fantasy"]
    assert ignored_isbn["metadata"]["description"] == "Existing description"

    overwritten = merge_candidate_into_book_raw(
        base_book,
        cand,
        field_modes={"isbn": "overwrite", "tags": "overwrite", "description": "overwrite"},
    )
    assert overwritten["metadata"]["isbn13"] == "9798891402799"
    assert "isbn10" not in overwritten["metadata"]
    assert overwritten["metadata"]["tags"] == ["Fantasy", "ExistingTag"]
    assert overwritten["metadata"]["description"] == combined

    # 4. Prepare mock BookWalker chapter & series HTML
    def _make_chapter_html(title: str, isbn: str, short_desc: str, full_desc: str) -> str:
        ld = json.dumps({
            "@context": "https://schema.org",
            "@type": ["Product", "Book"],
            "name": title,
            "isbn": isbn,
            "description": short_desc,
            "author": [{"@type": "Person", "name": "Toru Toba"}],
            "publisher": {"@type": "Organization", "name": "SB Creative"},
        })
        rsc_inner = json.dumps({"children": full_desc})
        rsc_push = json.dumps(f"1:{rsc_inner}")
        meta_flat = full_desc.replace("\n", " ").replace('"', "&quot;")
        return f"""
        <html><head>
          <title>{title} | BookWalker</title>
          <meta name="description" content="{meta_flat}" />
          <script type="application/ld+json">{ld}</script>
          <script>self.__next_f.push([1,{rsc_push}])</script>
        </head><body>
          <div class="carousel"><a href="/series/FAKE99999999/wrong-carousel-series">Wrong</a></div>
          <a class="_2TPMVq_listLink" href="/series/39TN8NRB18M0/the-genius-princes-guide">Series List</a>
          <a href="/browse?filter.tags.include=10">Comedy</a>
          <a href="/browse?filter.genre=2">Light Novel</a>
        </body></html>
        """

    ch1_url = "https://bookwalker.com/chapter/01KZMSPPP4BG/the-genius-princes-guide-to-raising-a-nation-out-of-debt-001"
    ch2_url = "https://bookwalker.com/chapter/02KZMSPPP4BH/the-genius-princes-guide-to-raising-a-nation-out-of-debt-002"
    ser_url = "https://bookwalker.com/series/39TN8NRB18M0/the-genius-princes-guide"
    ch1_html = _make_chapter_html(
        "The Genius Prince's Guide #1",
        "9798891402799",
        short_blurb,
        long_blurb,
    )
    ch2_html = _make_chapter_html(
        "The Genius Prince's Guide #2",
        "9798891402805",
        "Chapter 2 teaser!",
        "Wein schemes even harder in chapter 2.\n\nThings spiral out of control.",
    )
    series_html = """
    <html><head>
      <title>The Genius Prince's Guide | BookWalker</title>
      <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"BookSeries","name":"The Genius Prince's Guide","description":"Series overview","author":[{"@type":"Person","name":"Toru Toba"}],"publisher":{"@type":"Organization","name":"SB Creative"},"genre":["Fantasy"]}
      </script>
    </head><body>
      <a href="/chapter/02KZMSPPP4BH/the-genius-princes-guide-to-raising-a-nation-out-of-debt-002" data-track-category="series" data-track-tap="child" aria-label="Chapter 2">Ch 2</a>
      <a href="/chapter/01KZMSPPP4BG/the-genius-princes-guide-to-raising-a-nation-out-of-debt-001" data-track-category="series" data-track-tap="child" aria-label="Chapter 1">Ch 1</a>
      <a href="/volume/01VOLAAA1111/the-genius-princes-guide-vol-1" data-track-category="series" data-track-tap="child" aria-label="Volume 1">Vol 1</a>
      <a href="/browse?filter.tags.include=22">Politics</a>
    </body></html>
    """

    def bw_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/chapter/01KZMSPPP4BG"):
            return httpx.Response(200, text=ch1_html)
        if path.startswith("/chapter/02KZMSPPP4BH"):
            return httpx.Response(200, text=ch2_html)
        if path.startswith("/series/39TN8NRB18M0"):
            return httpx.Response(200, text=series_html)
        return httpx.Response(404)

    async with httpx.AsyncClient(follow_redirects=True, transport=httpx.MockTransport(bw_handler)) as bw_http:
        bw = BookWalkerProvider(http_client=bw_http, min_request_interval=0.0)
        assert bw.parse_url_info(ch1_url) == ("chapter", "01KZMSPPP4BG")

        cand1 = await bw.fetch_by_url(ch1_url)
        assert cand1 is not None
        assert cand1.isbn == "9798891402799"
        assert cand1.extra.get("series_url") == ser_url
        assert "FAKE99999999" not in str(cand1.extra.get("series_url"))
        assert cand1.description == combined

        entries_res = await bw.fetch_series_entries(ser_url)
        entries = entries_res["entries"]
        assert [(e["kind"], e["number"]) for e in entries] == [
            ("volume", 1.0),
            ("chapter", 1.0),
            ("chapter", 2.0),
        ]

        # 5. End-to-end API flow: preferences, manual auto-apply with ISBN ignored, and series confirmation modal
        cfg_file = tmp_path / "bw_cfg.json"
        monkeypatch.setattr(settings, "config_path", str(cfg_file))
        orig_auto = settings.mapping_auto_apply_manual_url
        orig_wb = settings.mapping_writeback_enabled
        orig_rules = settings.mapping_apply_rules
        orig_modes = dict(settings.mapping_field_modes or {})

        captured_writebacks = []

        async def _mock_update_meta(book_id, metadata, clear_flags=None, replace_mode="REPLACE_WHEN_PROVIDED", token=None):
            captured_writebacks.append((book_id, metadata, clear_flags))
            return {"ok": True}

        monkeypatch.setattr(metadata_mapping_service.bookwalker_provider, "_client", bw_http)
        monkeypatch.setattr(metadata_mapping_service.bookwalker_provider, "_min_interval", 0.0)
        monkeypatch.setattr(grimmory_client, "update_book_metadata", _mock_update_meta)

        await app_db.connect()
        AuthService.cache_session(_admin_session())
        admin_headers = {"Authorization": "Bearer tok_mapping_admin"}

        await app_db.upsert_libraries([{"id": 95, "name": "BWTestLib", "paths": [{"path": "/bw"}]}])
        await app_db.upsert_series_batch([
            {
                "id": "950-epub",
                "library_id": 95,
                "name": "The Genius Prince's Guide",
                "slug": "the-genius-princes-guide",
                "books_count": 2,
                "raw_json": json.dumps({"id": "950-epub", "name": "The Genius Prince's Guide"}),
            },
            {
                "id": "951-epub",
                "library_id": 95,
                "name": "Single Chapter Test",
                "slug": "single-chapter-test",
                "books_count": 1,
                "raw_json": json.dumps({"id": "951-epub", "name": "Single Chapter Test"}),
            },
        ])
        await app_db.upsert_books_batch([
            {
                "id": 9501,
                "series_id": "950-epub",
                "library_id": 95,
                "name": "The Genius Prince's Guide Chapter 1",
                "number": 1.0,
                "raw_json": json.dumps({"id": 9501, "metadata": {"title": "The Genius Prince's Guide Chapter 1", "tags": ["LocalKeep"]}}),
            },
            {
                "id": 9502,
                "series_id": "950-epub",
                "library_id": 95,
                "name": "The Genius Prince's Guide Chapter 2",
                "number": 2.0,
                "raw_json": json.dumps({"id": 9502, "metadata": {"title": "The Genius Prince's Guide Chapter 2"}}),
            },
            {
                "id": 9503,
                "series_id": "951-epub",
                "library_id": 95,
                "name": "Genius Prince #1",
                "number": 1.0,
                "raw_json": json.dumps({"id": 9503, "metadata": {"title": "Genius Prince #1", "tags": ["KeepMe"]}}),
            },
        ])

        created_qids = []
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # Verify rendered /mapping page contains BookWalker series modal & Settings link, and /settings has mfm-isbn
                page_res = await client.get("/mapping", headers=admin_headers)
                assert page_res.status_code == 200
                assert "bw-series-modal" in page_res.text
                assert "/settings#mapping-providers-settings" in page_res.text
                assert "pref-mode-isbn" not in page_res.text
                settings_res = await client.get("/settings", headers=admin_headers)
                assert settings_res.status_code == 200
                assert "mfm-isbn" in settings_res.text

                # Save default preferences: auto-apply ON, tags merge, isbn ignore
                pref_res = await client.post(
                    "/admin/api/mapping/preferences",
                    json={
                        "mapping_auto_apply_manual_url": True,
                        "mapping_writeback_enabled": True,
                        "mapping_apply_rules": True,
                        "mapping_field_modes": {"tags": "merge", "isbn": "ignore", "description": "fill_missing"},
                    },
                    headers=admin_headers,
                )
                assert pref_res.status_code == 200
                prefs = pref_res.json()["mapping_preferences"]
                assert prefs["mapping_auto_apply_manual_url"] is True
                assert prefs["mapping_field_modes"]["isbn"] == "ignore"
                assert prefs["mapping_field_modes"]["tags"] == "merge"

                status_res = await client.get("/admin/api/mapping/status", headers=admin_headers)
                assert status_res.status_code == 200
                assert status_res.json()["mapping_preferences"]["mapping_field_modes"]["isbn"] == "ignore"

                # Single book manual URL auto-applies with tags merged & ISBN ignored
                mm_book = await client.post(
                    "/admin/api/mapping/manual-match",
                    json={"target_type": "book", "target_id": "9503", "url": ch1_url, "auto_apply": True},
                    headers=admin_headers,
                )
                assert mm_book.status_code == 200
                mb_data = mm_book.json()
                created_qids.append(mb_data["item"]["id"])
                assert mb_data["auto_applied"] is True
                assert mb_data["item"]["status"] == "applied"
                wb_9503 = [w for w in captured_writebacks if w[0] == 9503]
                assert wb_9503, "Expected Grimmory writeback for auto-applied book 9503"
                assert "isbn13" not in wb_9503[-1][1]
                assert "KeepMe" in wb_9503[-1][1].get("tags", [])
                assert "Comedy" in wb_9503[-1][1].get("tags", [])
                assert wb_9503[-1][1].get("description") == format_description_for_grimmory(combined)
                assert "\n" not in wb_9503[-1][1].get("description", "")
                assert "<br/><br/>" in wb_9503[-1][1].get("description", "")

                # Series manual URL must NOT auto-spread — returns needs_bookwalker_series_mapping
                captured_writebacks.clear()
                mm_ser = await client.post(
                    "/admin/api/mapping/manual-match",
                    json={"target_type": "series", "target_id": "950-epub", "url": ser_url, "auto_apply": True},
                    headers=admin_headers,
                )
                assert mm_ser.status_code == 200
                ms_data = mm_ser.json()
                ser_qid = ms_data["item"]["id"]
                created_qids.append(ser_qid)
                assert ms_data["needs_bookwalker_series_mapping"] is True
                assert ms_data["auto_applied"] is False
                assert ms_data["item"]["status"] == "pending_review"
                assert captured_writebacks == []

                # Modal plan auto-matches Chapter 1 -> 9501 and Chapter 2 -> 9502
                plan_res = await client.get(f"/admin/api/mapping/queue/{ser_qid}/bookwalker-series-map", headers=admin_headers)
                assert plan_res.status_code == 200
                plan = plan_res.json()
                by_id = {b["book_id"]: b for b in plan["books"]}
                assert by_id[9501]["suggested_url"] == ch1_url
                assert by_id[9502]["suggested_url"] == ch2_url

                # Confirm modal apply pulls individual chapter metadata + ISBNs
                apply_res = await client.post(
                    f"/admin/api/mapping/queue/{ser_qid}/bookwalker-series-apply",
                    json={
                        "mappings": [
                            {"book_id": 9501, "url": ch1_url},
                            {"book_id": 9502, "url": ch2_url},
                        ],
                        "field_modes": {"isbn": "overwrite", "description": "overwrite", "tags": "merge"},
                        "apply_rules": True,
                        "writeback": True,
                    },
                    headers=admin_headers,
                )
                assert apply_res.status_code == 200
                applied_data = apply_res.json()
                assert applied_data["affected_books"] == 2
                assert applied_data["item"]["status"] == "applied"

                wb_map = {bid: meta for bid, meta, _ in captured_writebacks}
                assert wb_map[9501]["isbn13"] == "9798891402799"
                assert wb_map[9502]["isbn13"] == "9798891402805"
                assert wb_map[9501]["description"] == format_description_for_grimmory(combined)
                assert "\n" not in wb_map[9501]["description"]
                assert "Chapter 2 teaser!<br/><br/>Wein schemes even harder in chapter 2.<br/><br/>Things spiral out of control." in wb_map[9502]["description"]
                assert "LocalKeep" in wb_map[9501]["tags"]
                assert "Comedy" in wb_map[9501]["tags"]
        finally:
            settings.mapping_auto_apply_manual_url = orig_auto
            settings.mapping_writeback_enabled = orig_wb
            settings.mapping_apply_rules = orig_rules
            settings.mapping_field_modes = orig_modes
            for qid in created_qids:
                await app_db.delete_mapping_queue_item(qid)
            async with app_db.write_db() as wdb:
                await wdb.execute("DELETE FROM books WHERE id IN (9501, 9502, 9503)")
                await wdb.execute("DELETE FROM series WHERE id IN ('950-epub', '951-epub')")
                await wdb.execute("DELETE FROM libraries WHERE id = 95")
                await wdb.commit()


@pytest.mark.asyncio
async def test_mapping_queue_bulk_reapply_and_remove_all(tmp_path, monkeypatch):
    # 1. Verify UI buttons present with zero inline onclick=
    html_text = Path("app/templates/mapping.html").read_text(encoding="utf-8")
    js_text = Path("app/static/mapping.js").read_text(encoding="utf-8")
    assert "btn-queue-reapply-all" in html_text
    assert "btn-queue-remove-all" in html_text
    assert "onclick=" not in html_text.lower()
    assert "onclick=" not in js_text.lower()

    await app_db.connect()
    AuthService.cache_session(_admin_session())
    admin_headers = {"Authorization": "Bearer tok_mapping_admin"}

    orig_cfg_path = settings.config_path
    orig_wb = settings.mapping_writeback_enabled
    orig_rules = settings.mapping_apply_rules
    orig_modes = dict(settings.mapping_field_modes or {})
    monkeypatch.setattr(settings, "config_path", str(tmp_path / "bulk_cfg.json"))

    captured_wb = {}

    async def _mock_update_meta(book_id, metadata, clear_flags=None, replace_mode="REPLACE_WHEN_PROVIDED", token=None):
        captured_wb[int(book_id)] = metadata
        return {"ok": True}

    monkeypatch.setattr(grimmory_client, "update_book_metadata", _mock_update_meta)
    monkeypatch.setattr(metadata_mapping_service, "start_worker", lambda: {"status": "mocked", "is_running": False})

    await app_db.upsert_libraries([{"id": 96, "name": "BulkQueueLib", "paths": [{"path": "/bulk"}]}])
    await app_db.upsert_series_batch([
        {"id": "960-epub", "library_id": 96, "name": "Bulk Series", "slug": "bulk-series", "books_count": 3, "raw_json": json.dumps({"id": "960-epub", "name": "Bulk Series"})},
    ])
    await app_db.upsert_books_batch([
        {"id": 9601, "series_id": "960-epub", "library_id": 96, "name": "Bulk Book 1", "number": 1.0, "raw_json": json.dumps({"id": 9601, "metadata": {"title": "Bulk Book 1", "description": "Para 1\n\nPara 2"}})},
        {"id": 9602, "series_id": "960-epub", "library_id": 96, "name": "Bulk Book 2", "number": 2.0, "raw_json": json.dumps({"id": 9602, "metadata": {"title": "Bulk Book 2"}})},
        {"id": 9603, "series_id": "960-epub", "library_id": 96, "name": "Bulk Book 3", "number": 3.0, "raw_json": json.dumps({"id": 9603, "metadata": {"title": "Bulk Book 3"}})},
    ])

    created_qids = []
    try:
        q_applied = await app_db.upsert_manual_mapping_item({
            "target_type": "book", "target_id": "9601", "target_name": "Bulk Book 1", "library_id": 96,
            "series_name": "Bulk Series", "volume_number": 1.0, "providers": ["bookwalker"],
        })
        created_qids.append(q_applied["id"])
        await app_db.update_mapping_queue_item(q_applied["id"], {
            "status": "applied",
            "selected_provider": "bookwalker",
            "selected_url": "https://bookwalker.com/volume/B1/bulk-1",
            "proposed_metadata": {"tags": ["Fantasy"], "isbn": "9798891402799", "description": "Para 1\n\nPara 2"},
        })

        q_nomatch = await app_db.upsert_manual_mapping_item({
            "target_type": "book", "target_id": "9602", "target_name": "Bulk Book 2", "library_id": 96,
            "series_name": "Bulk Series", "volume_number": 2.0, "providers": ["bookwalker"],
        })
        created_qids.append(q_nomatch["id"])
        await app_db.update_mapping_queue_item(q_nomatch["id"], {"status": "no_match", "proposed_metadata": None})

        q_rejected = await app_db.upsert_manual_mapping_item({
            "target_type": "book", "target_id": "9603", "target_name": "Bulk Book 3", "library_id": 96,
            "series_name": "Bulk Series", "volume_number": 3.0, "providers": ["bookwalker"],
        })
        created_qids.append(q_rejected["id"])
        await app_db.update_mapping_queue_item(q_rejected["id"], {"status": "rejected", "proposed_metadata": None})

        settings.save_config_file({
            "mapping_writeback_enabled": True,
            "mapping_apply_rules": True,
            "mapping_field_modes": {"isbn": "overwrite", "tags": "merge"},
        })

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 2. Reapply All on 'applied' re-applies candidate with updated ISBN overwrite policy
            re_app = await client.post(
                "/admin/api/mapping/queue/reapply",
                json={"status": "applied"},
                headers=admin_headers,
            )
            assert re_app.status_code == 200
            re_data = re_app.json()
            assert re_data["applied_items"] == 1
            assert re_data["requeued_items"] == 0
            assert re_data["affected_books"] == 1
            assert captured_wb[9601]["isbn13"] == "9798891402799"
            assert "Fantasy" in captured_wb[9601]["tags"]
            assert captured_wb[9601]["description"] == "Para 1<br/><br/>Para 2"

            # 3. Reapply All on 'no_match' re-queues items back to 'pending_fetch'
            re_nm = await client.post(
                "/admin/api/mapping/queue/reapply",
                json={"status": "no_match"},
                headers=admin_headers,
            )
            assert re_nm.status_code == 200
            assert re_nm.json()["requeued_items"] == 1
            nm_after = await app_db.get_mapping_queue_item(q_nomatch["id"])
            assert nm_after["status"] == "pending_fetch"

            # 4. Queued tab list includes both 'pending_fetch' and 'fetching'
            await app_db.update_mapping_queue_item(q_nomatch["id"], {"status": "fetching"})
            q_list = await client.get("/admin/api/mapping/queue?status=pending_fetch", headers=admin_headers)
            assert q_list.status_code == 200
            assert any(i["id"] == q_nomatch["id"] for i in q_list.json()["items"])

            # 5. Remove All on 'rejected' removes only rejected item
            clr_rej = await client.post(
                "/admin/api/mapping/queue/clear",
                json={"status": "rejected"},
                headers=admin_headers,
            )
            assert clr_rej.status_code == 200
            assert clr_rej.json()["removed"] == 1
            assert await app_db.get_mapping_queue_item(q_rejected["id"]) is None
            assert await app_db.get_mapping_queue_item(q_applied["id"]) is not None

            # 6. Remove All on 'pending_fetch' also clears 'fetching' items
            clr_pf = await client.post(
                "/admin/api/mapping/queue/clear",
                json={"status": "pending_fetch"},
                headers=admin_headers,
            )
            assert clr_pf.status_code == 200
            assert clr_pf.json()["removed"] >= 1
            assert await app_db.get_mapping_queue_item(q_nomatch["id"]) is None
    finally:
        settings.config_path = orig_cfg_path
        settings.mapping_writeback_enabled = orig_wb
        settings.mapping_apply_rules = orig_rules
        settings.mapping_field_modes = orig_modes
        for qid in created_qids:
            await app_db.delete_mapping_queue_item(qid)
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM books WHERE id IN (9601, 9602, 9603)")
            await wdb.execute("DELETE FROM series WHERE id = '960-epub'")
            await wdb.execute("DELETE FROM libraries WHERE id = 96")
            await wdb.commit()


@pytest.mark.asyncio
async def test_bookwalker_series_genres_merge_and_review_br_formatting(tmp_path, monkeypatch):
    from app.services.metadata_rules import MetadataRuleService

    # 1. BookWalker facet parser separates genres.include / filter.genre from filter.tags.include
    series_html = """
    <html><head>
      <title>Nia Liston | BookWalker</title>
      <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"BookSeries","name":"Nia Liston","description":"Series teaser."}
      </script>
      <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"BreadcrumbList","itemListElement":[{"name":"Light Novels"}]}
      </script>
    </head><body>
      <a href="/browse?genres.include%5B%5D=TAG_1">Comedy</a>
      <a href="/browse?genres.include%5B%5D=TAG_2">Fantasy</a>
      <a href="/browse?filter.genre=TAG_3">Action</a>
      <a href="/browse?filter.tags.include%5B%5D=TAG_9">Female Lead</a>
      <a href="/volume/23D2B0KW0X50/nia-liston-volume-1" data-track-category="series" data-track-tap="child" aria-label="Volume 1">Vol 1</a>
    </body></html>
    """
    vol_rsc_push = json.dumps("1:" + json.dumps({"children": "Full blurb paragraph 1.\n\nFull blurb paragraph 2."}))
    vol_html = f"""
    <html><head>
      <title>Nia Liston Volume 1 | BookWalker</title>
      <meta name="description" content="Full blurb paragraph 1. Full blurb paragraph 2." />
      <script type="application/ld+json">
      {{"@context":"https://schema.org","@type":["Product","Book"],"name":"Nia Liston Volume 1","description":"Short teaser."}}
      </script>
      <script type="application/ld+json">
      {{"@context":"https://schema.org","@type":"BreadcrumbList","itemListElement":[{{"name":"Light Novels"}}]}}
      </script>
      <script>self.__next_f.push([1,{vol_rsc_push}])</script>
    </head><body>
      <a class="_2TPMVq_listLink" href="/series/30TVF0GJSM1G/nia-liston">Series</a>
      <a href="/browse?filter.tags.include%5B%5D=TAG_10">Reincarnation</a>
    </body></html>
    """

    def bw_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/series/30TVF0GJSM1G"):
            return httpx.Response(200, text=series_html)
        if request.url.path.startswith("/volume/23D2B0KW0X50"):
            return httpx.Response(200, text=vol_html)
        return httpx.Response(404)

    async with httpx.AsyncClient(follow_redirects=True, transport=httpx.MockTransport(bw_handler)) as bw_http:
        bw = BookWalkerProvider(http_client=bw_http, min_request_interval=0.0)

        # Series HTML extracts genres into genres (not tags)
        ser_cand = bw._parse_series_html(series_html, "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston")
        assert ser_cand is not None
        assert set(ser_cand.genres) == {"Light Novel", "Comedy", "Fantasy", "Action"}
        assert ser_cand.tags == ["Female Lead"]

        # fetch_by_url on volume merges parent series genres even when volume already has Light Novel
        vol_cand = await bw.fetch_by_url("https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-volume-1")
        assert vol_cand is not None
        assert {"Light Novel", "Comedy", "Fantasy", "Action"}.issubset(set(vol_cand.genres))
        assert set(vol_cand.tags) == {"Reincarnation", "Female Lead"}

        # End-to-end: series modal apply merges series genres into volume + preview/approve show & persist <br/><br/>
        monkeypatch.setattr(metadata_mapping_service.bookwalker_provider, "_client", bw_http)
        monkeypatch.setattr(metadata_mapping_service.bookwalker_provider, "_min_interval", 0.0)
        captured_wb = {}

        async def _mock_update_meta(book_id, metadata, clear_flags=None, replace_mode="REPLACE_WHEN_PROVIDED", token=None):
            captured_wb[book_id] = metadata
            return {"ok": True}

        monkeypatch.setattr(grimmory_client, "update_book_metadata", _mock_update_meta)

        await app_db.connect()
        AuthService.cache_session(_admin_session())
        admin_headers = {"Authorization": "Bearer tok_mapping_admin"}

        await app_db.upsert_libraries([{"id": 97, "name": "BWGenreLib", "paths": [{"path": "/bwg"}]}])
        await app_db.upsert_series_batch([{
            "id": "970-epub",
            "library_id": 97,
            "name": "Nia Liston",
            "slug": "nia-liston",
            "books_count": 2,
            "raw_json": json.dumps({"id": "970-epub", "name": "Nia Liston"}),
        }])
        await app_db.upsert_books_batch([
            {
                "id": 9701,
                "series_id": "970-epub",
                "library_id": 97,
                "name": "Nia Liston Vol 1",
                "number": 1.0,
                "raw_json": json.dumps({"id": 9701, "metadata": {"title": "Nia Liston Vol 1", "genres": ["LocalGenre"]}}),
            },
            {
                "id": 9702,
                "series_id": "970-epub",
                "library_id": 97,
                "name": "Nia Liston Vol 2",
                "number": 2.0,
                "raw_json": json.dumps({
                    "id": 9702,
                    "metadata": {
                        "title": "Nia Liston Vol 2",
                        "description": "Existing line 1\n\nExisting line 2",
                    },
                }),
            },
        ])

        created_qids = []
        try:
            q_ser = await app_db.upsert_manual_mapping_item({
                "target_type": "series",
                "target_id": "970-epub",
                "target_name": "Nia Liston",
                "library_id": 97,
                "series_name": "Nia Liston",
                "providers": ["bookwalker"],
            })
            created_qids.append(q_ser["id"])
            await app_db.update_mapping_queue_item(q_ser["id"], {
                "status": "pending_review",
                "selected_provider": "bookwalker",
                "selected_url": "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston",
                "proposed_metadata": ser_cand.to_dict(),
                "candidates": [ser_cand.to_dict()],
            })

            q_book_new = await app_db.upsert_manual_mapping_item({
                "target_type": "book",
                "target_id": "9701",
                "target_name": "Nia Liston Vol 1",
                "library_id": 97,
                "series_name": "Nia Liston",
                "providers": ["bookwalker"],
            })
            created_qids.append(q_book_new["id"])
            await app_db.update_mapping_queue_item(q_book_new["id"], {
                "status": "pending_review",
                "selected_provider": "bookwalker",
                "selected_url": "https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-volume-1",
                "proposed_metadata": vol_cand.to_dict(),
                "candidates": [vol_cand.to_dict()],
            })

            q_book_existing = await app_db.upsert_manual_mapping_item({
                "target_type": "book",
                "target_id": "9702",
                "target_name": "Nia Liston Vol 2",
                "library_id": 97,
                "series_name": "Nia Liston",
                "providers": ["bookwalker"],
            })
            created_qids.append(q_book_existing["id"])
            await app_db.update_mapping_queue_item(q_book_existing["id"], {
                "status": "pending_review",
                "selected_provider": "bookwalker",
                "selected_url": "https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-volume-1",
                "proposed_metadata": vol_cand.to_dict(),
                "candidates": [vol_cand.to_dict()],
            })

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 2. Preview shows <br/><br/> for new multiline description
                p1 = await client.get(
                    f"/admin/api/mapping/queue/{q_book_new['id']}/preview?merge_mode=fill_missing&apply_rules=false",
                    headers=admin_headers,
                )
                assert p1.status_code == 200
                assert p1.json()["after"]["description"] == "Short teaser.<br/><br/>Full blurb paragraph 1.<br/><br/>Full blurb paragraph 2."

                # 3. Preview also shows <br/><br/> when normalizing an existing multiline description under fill_missing
                p2 = await client.get(
                    f"/admin/api/mapping/queue/{q_book_existing['id']}/preview?merge_mode=fill_missing&apply_rules=false",
                    headers=admin_headers,
                )
                assert p2.status_code == 200
                assert p2.json()["after"]["description"] == "Existing line 1<br/><br/>Existing line 2"

                # 4. Approving book 9701 writes <br/><br/> to both local DB raw_json and Grimmory writeback
                ap = await client.post(
                    f"/admin/api/mapping/queue/{q_book_new['id']}/approve",
                    json={"merge_mode": "fill_missing", "field_modes": {"genres": "merge", "description": "fill_missing"}, "apply_rules": False, "writeback": True},
                    headers=admin_headers,
                )
                assert ap.status_code == 200
                expected_desc = "Short teaser.<br/><br/>Full blurb paragraph 1.<br/><br/>Full blurb paragraph 2."
                assert captured_wb[9701]["description"] == expected_desc
                b9701_row = await app_db.get_active_book_by_id_for_rules(9701)
                assert json.loads(b9701_row["raw_json"])["metadata"]["description"] == expected_desc

                # 5. Series apply merges series genres into volume even though volume already has Light Novel
                captured_wb.clear()
                bw_apply = await client.post(
                    f"/admin/api/mapping/queue/{q_ser['id']}/bookwalker-series-apply",
                    json={
                        "mappings": [{"book_id": 9702, "url": "https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-volume-1"}],
                        "field_modes": {"genres": "merge", "tags": "merge"},
                        "apply_rules": False,
                        "writeback": True,
                    },
                    headers=admin_headers,
                )
                assert bw_apply.status_code == 200
                assert {"Light Novel", "Comedy", "Fantasy", "Action"}.issubset(
                    set(captured_wb[9702]["categories"])
                )
                assert captured_wb[9702]["description"] == "Existing line 1<br/><br/>Existing line 2"
                b9702_row = await app_db.get_active_book_by_id_for_rules(9702)
                assert json.loads(b9702_row["raw_json"])["metadata"]["description"] == "Existing line 1<br/><br/>Existing line 2"

            # 6. Metadata Rules preview_rules also displays <br/><br/> in sample_diffs after description
            rule_svc = MetadataRuleService(app_db)
            rule_preview = await rule_svc.preview_rules(
                rules_override=[{
                    "id": 999,
                    "name": "Remove line",
                    "source_field": "description",
                    "match_type": "contains",
                    "match_pattern": "Existing line 2",
                    "action": "alias",
                    "target_value": "Updated line 2",
                    "enabled": True,
                }],
                limit_samples=50,
            )
            diff_9702 = next((d for d in rule_preview["sample_diffs"] if d["book_id"] == 9702), None)
            assert diff_9702 is not None
            assert diff_9702["after"]["description"] == "Existing line 1<br/><br/>Updated line 2"
        finally:
            for qid in created_qids:
                await app_db.delete_mapping_queue_item(qid)
            async with app_db.write_db() as wdb:
                await wdb.execute("DELETE FROM books WHERE id IN (9701, 9702)")
                await wdb.execute("DELETE FROM series WHERE id = '970-epub'")
                await wdb.execute("DELETE FROM libraries WHERE id = 97")
                await wdb.commit()


def _create_mock_bookwalker_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE export_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE publishers (id TEXT PRIMARY KEY, display_name TEXT NOT NULL, aliases TEXT NOT NULL, country TEXT NOT NULL);
            CREATE TABLE labels (id TEXT PRIMARY KEY, publisher_id TEXT NOT NULL, geoblock_id TEXT, name TEXT NOT NULL, aliases TEXT NOT NULL);
            CREATE TABLE series (
                id TEXT PRIMARY KEY,
                type INTEGER NOT NULL,
                title TEXT NOT NULL,
                alt_titles TEXT NOT NULL,
                subtitle TEXT NOT NULL,
                display_title TEXT NOT NULL,
                display_title_short TEXT NOT NULL,
                description TEXT NOT NULL,
                description_short TEXT NOT NULL,
                image_id TEXT,
                listed_at TEXT
            );
            CREATE TABLE products (
                id TEXT PRIMARY KEY,
                content_id TEXT NOT NULL,
                series_id TEXT NOT NULL,
                parent_content_id TEXT,
                level INTEGER NOT NULL,
                content_type INTEGER NOT NULL,
                product_type INTEGER NOT NULL,
                title TEXT NOT NULL,
                alt_titles TEXT NOT NULL,
                subtitle TEXT NOT NULL,
                display_title TEXT NOT NULL,
                display_title_short TEXT NOT NULL,
                description TEXT NOT NULL,
                description_short TEXT NOT NULL,
                image_id TEXT,
                display_order REAL,
                listed_at TEXT,
                label_id TEXT,
                geoblock_id TEXT,
                display_name TEXT,
                copyright TEXT,
                on_presale_at TEXT,
                on_sale_at TEXT,
                off_sale_at TEXT,
                add_on INTEGER DEFAULT 0,
                add_on_campaign_only INTEGER DEFAULT 0
            );
            CREATE TABLE tags (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                slug TEXT NOT NULL,
                description TEXT NOT NULL,
                namespace INTEGER NOT NULL,
                priority INTEGER NOT NULL
            );
            CREATE TABLE series_tags (series_id TEXT NOT NULL, tag_id TEXT NOT NULL, PRIMARY KEY (series_id, tag_id));
            CREATE TABLE product_tags (product_id TEXT NOT NULL, tag_id TEXT NOT NULL, PRIMARY KEY (product_id, tag_id));
            CREATE TABLE contributors (id TEXT PRIMARY KEY, name TEXT NOT NULL, name_alt TEXT NOT NULL);
            CREATE TABLE product_contributors (
                product_id TEXT NOT NULL,
                contributor_id TEXT NOT NULL,
                role INTEGER NOT NULL,
                name_override TEXT,
                PRIMARY KEY (product_id, contributor_id, role)
            );
            CREATE TABLE product_external_ids (
                id TEXT PRIMARY KEY,
                product_id TEXT NOT NULL,
                source TEXT NOT NULL,
                type INTEGER NOT NULL,
                external_id TEXT NOT NULL,
                external_id_original TEXT NOT NULL
            );
            """
        )

        conn.execute("INSERT INTO export_metadata VALUES ('schema_version', '4')")
        conn.execute("INSERT INTO export_metadata VALUES ('generated_at', '2026-12-22T00:00:00.101Z')")
        conn.executemany(
            "INSERT INTO publishers VALUES (?, ?, '[]', 'XX')",
            [
                ("PUB_JNC", "J-Novel Club"),
                ("PUB_YEN", "Yen Press"),
            ],
        )
        conn.executemany(
            "INSERT INTO labels VALUES (?, ?, NULL, ?, '[]')",
            [
                ("LAB_JNC", "PUB_JNC", "J-Novel Club"),
                ("LAB_YEN", "PUB_YEN", "Yen On"),
            ],
        )
        conn.executemany(
            "INSERT INTO tags VALUES (?, ?, '', '', ?, 0)",
            [
                ("T_FAN", "Fantasy", 1),
                ("T_ACT", "Action", 1),
                ("T_COM", "Comedy", 1),
                ("T_ISEKAI", "Isekai", 2),
                ("T_REINC", "Reincarnation", 2),
                ("T_ADULT", "adult", 3),
                ("T_SAFE", "safe", 3),
                ("T_BISAC", "FIC009000", 4),
            ],
        )
        conn.executemany(
            "INSERT INTO contributors VALUES (?, ?, '')",
            [
                ("C_UMI", "Umikaze Minamino"),
                ("C_KAD", "Kaduho"),
                ("C_TRANS", "Sample Translator"),
                ("C_TORU", "Toru Toba"),
                ("C_ADULT_AUTH", "Night Author"),
            ],
        )
        conn.executemany(
            "INSERT INTO series VALUES (?, ?, ?, ?, '', ?, '', ?, ?, NULL, '2025-01-01T00:00:00Z')",
            [
                (
                    "CNT_30TVF0GJSM1G",
                    2,
                    "Nia Liston: The Merciless Maiden",
                    '["Kyoran Reijo Nia Liston"]',
                    "Nia Liston: The Merciless Maiden",
                    "A great hero lies undefeated on her deathbed.",
                    "Most people dream of a peaceful end, but not Nia Liston.",
                ),
                (
                    "CNT_39TN8NRB18M0",
                    1,
                    "The Genius Prince's Guide to Raising a Nation Out of Debt",
                    '[]',
                    "The Genius Prince's Guide to Raising a Nation Out of Debt",
                    "Wein, a young prince, leads a weak kingdom.",
                    "The tale of running a weak government and full of unexpected surprises!",
                ),
                (
                    "CNT_AUDIO123",
                    4,
                    "Nia Liston Audiobook",
                    '[]',
                    "Nia Liston Audiobook",
                    "Audiobook edition should be excluded.",
                    "",
                ),
                (
                    "CNT_ADULT123",
                    1,
                    "Midnight Tales",
                    '[]',
                    "Midnight Tales",
                    "Mature anthology.",
                    "",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO series_tags VALUES (?, ?)",
            [
                ("CNT_30TVF0GJSM1G", "T_FAN"),
                ("CNT_30TVF0GJSM1G", "T_ACT"),
                ("CNT_30TVF0GJSM1G", "T_ISEKAI"),
                ("CNT_30TVF0GJSM1G", "T_SAFE"),
                ("CNT_30TVF0GJSM1G", "T_BISAC"),
                ("CNT_39TN8NRB18M0", "T_COM"),
                ("CNT_ADULT123", "T_ADULT"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO products VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, '[]', '', ?, '', ?, ?, NULL, ?, '2025-01-01T00:00:00Z',
                ?, NULL, ?, '', NULL, ?, NULL, 0, 0
            )
            """,
            [
                (
                    "PRD_NIA_1", "CNT_23D2B0KW0X50", "CNT_30TVF0GJSM1G", "CNT_30TVF0GJSM1G",
                    2, 2, 1, "Volume 1", "Nia Liston: The Merciless Maiden Volume 1",
                    "Volume 1 full synopsis.", "Volume 1 short teaser.", 1.0,
                    "LAB_JNC", "Nia Liston Volume 1", "2023-06-15T00:00:00.000Z",
                ),
                (
                    "PRD_NIA_2", "CNT_NIAVOL0002", "CNT_30TVF0GJSM1G", "CNT_30TVF0GJSM1G",
                    2, 2, 1, "Volume 2", "Nia Liston: The Merciless Maiden Volume 2",
                    "Volume 2 full synopsis.", "", 2.0,
                    "LAB_JNC", "Nia Liston Volume 2", "2023-10-15T00:00:00.000Z",
                ),
                (
                    "PRD_GP_CH1", "CNT_01KZMSPPP4BG", "CNT_39TN8NRB18M0", "CNT_39TN8NRB18M0",
                    3, 1, 1, "Chapter 1", "The Genius Prince's Guide to Raising a Nation Out of Debt #001",
                    "Wein, a young prince, is in charge of politics.",
                    "The tale of running a weak government and full of unexpected surprises!",
                    1.0, "LAB_YEN", "Genius Prince Ch 1", "2024-01-05T08:00:00.000Z",
                ),
                (
                    "PRD_AUDIO_1", "CNT_AUDIOVOL01", "CNT_AUDIO123", "CNT_AUDIO123",
                    2, 4, 2, "Audiobook 1", "Nia Liston Audiobook Vol 1",
                    "Should never be returned.", "", 1.0,
                    "LAB_JNC", "Nia Liston Audiobook", "2024-02-01T00:00:00.000Z",
                ),
                (
                    "PRD_ADULT_1", "CNT_ADULTVOL01", "CNT_ADULT123", "CNT_ADULT123",
                    2, 1, 1, "Volume 1", "Midnight Tales Volume 1",
                    "Adult content.", "", 1.0,
                    "LAB_YEN", "Midnight Tales Vol 1", "2024-03-01T00:00:00.000Z",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO product_tags VALUES (?, ?)",
            [
                ("PRD_NIA_1", "T_REINC"),
                ("PRD_NIA_1", "T_BISAC"),
                ("PRD_ADULT_1", "T_ADULT"),
            ],
        )
        conn.executemany(
            "INSERT INTO product_contributors VALUES (?, ?, ?, ?)",
            [
                ("PRD_NIA_1", "C_TRANS", 0, None),
                ("PRD_NIA_1", "C_UMI", 1, None),
                ("PRD_NIA_1", "C_KAD", 2, ""),
                ("PRD_GP_CH1", "C_TORU", 1, None),
                ("PRD_ADULT_1", "C_ADULT_AUTH", 1, None),
            ],
        )
        conn.executemany(
            "INSERT INTO product_external_ids VALUES (?, ?, 'product', ?, ?, '')",
            [
                ("E_NONISBN", "PRD_NIA_1", 2, "bwg_migration.12345"),
                ("E_STORE", "PRD_NIA_1", 3, "6810000004033"),  # Non-978/979 store id must be ignored
                ("E_ISBN13", "PRD_NIA_1", 3, "9781718399013"),
                ("E_ISBN7", "PRD_GP_CH1", 7, "9781975385163"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _compress_zst_bytes(raw_bytes: bytes) -> bytes:
    try:
        import zstandard

        return zstandard.ZstdCompressor().compress(raw_bytes)
    except ImportError:
        from compression import zstd

        return zstd.compress(raw_bytes)


@pytest.mark.asyncio
async def test_bookwalker_dump_manager_download_extract_and_etag_skip(tmp_path, monkeypatch):
    src_sqlite = tmp_path / "src_bkwk.sqlite"
    _create_mock_bookwalker_db(src_sqlite)
    zst_payload = _compress_zst_bytes(src_sqlite.read_bytes())

    state = {"etag": '"etag-v1"', "get_calls": 0, "head_calls": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            state["head_calls"] += 1
            return httpx.Response(200, headers={"etag": state["etag"], "last-modified": "Tue, 22 Dec 2026 00:01:14 GMT"})
        if request.method == "GET":
            state["get_calls"] += 1
            return httpx.Response(
                200,
                content=zst_payload,
                headers={
                    "etag": state["etag"],
                    "last-modified": "Tue, 22 Dec 2026 00:01:14 GMT",
                    "content-length": str(len(zst_payload)),
                },
            )
        return httpx.Response(405)

    transport = httpx.MockTransport(_handler)
    real_async_client = httpx.AsyncClient

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.services.metadata_providers.bookwalker.httpx.AsyncClient", _patched_client)

    target_db = tmp_path / "bkwk-db.sqlite"
    mgr = BookWalkerDumpManager(db_path=str(target_db), dump_url="https://static.bookwalker.com/data/bkwk-db.sqlite.zst")

    st1 = await mgr.download_and_install(force=False)
    assert st1["installed"] is True
    assert st1["stage"] == "ready"
    assert st1["dump_date"] == "2026-12-22"
    assert st1["series_count"] == 4
    assert st1["products_count"] == 5
    assert st1["etag"] == '"etag-v1"'
    assert state["get_calls"] == 1

    # Verify indexes were created
    conn = sqlite3.connect(str(target_db))
    try:
        idxs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert "idx_bw_series_title_nocase" in idxs
        assert "idx_bw_products_display_title_nocase" in idxs
    finally:
        conn.close()

    # Second run with matching ETag must skip GET download
    st2 = await mgr.download_and_install(force=False)
    assert st2["stage"] == "ready"
    assert state["head_calls"] == 1
    assert state["get_calls"] == 1

    # force=True must re-download even with identical ETag
    st3 = await mgr.download_and_install(force=True)
    assert st3["stage"] == "ready"
    assert state["get_calls"] == 2


@pytest.mark.asyncio
async def test_bookwalker_provider_local_sqlite_zero_http(tmp_path):
    db_file = tmp_path / "bkwk-db.sqlite"
    _create_mock_bookwalker_db(db_file)
    mgr = BookWalkerDumpManager(db_path=str(db_file))

    def _fail_http(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected HTTPS request when local BookWalker DB is installed: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_fail_http)) as client:
        prov = BookWalkerProvider(http_client=client, dump_manager=mgr)

        # Series search excludes audiobook (type=4) and BISAC tags (namespace=4)
        ser_hits = await prov.search("Nia Liston", target_type="series", limit=10)
        assert len(ser_hits) == 1
        nia_ser = ser_hits[0]
        assert nia_ser.external_id == "30TVF0GJSM1G"
        assert "Light Novel" in nia_ser.genres
        assert "Fantasy" in nia_ser.genres
        assert "Action" in nia_ser.genres
        assert "Isekai" in nia_ser.tags
        assert "FIC009000" not in nia_ser.tags
        assert "safe" not in nia_ser.tags
        assert nia_ser.publisher == "J-Novel Club"
        assert "Umikaze Minamino" in nia_ser.authors
        assert "Sample Translator" not in nia_ser.authors
        assert nia_ser.extra["volume_count"] == 2
        assert nia_ser.extra["source"] == "local_db"
        assert nia_ser.extra["series_type"] == "Light Novel"

        # Book search boosts matching volume number and excludes audiobook
        book_hits = await prov.search("Nia Liston", target_type="book", volume_number=2.0, limit=10)
        assert len(book_hits) >= 2
        assert book_hits[0].external_id == "NIAVOL0002"
        assert all("audiobook" not in h.title.lower() for h in book_hits)

        # Direct volume fetch preserves ISBN-13 (ignoring non-ISBN store IDs) and combines short + long description
        vol_cand = await prov.fetch_by_url(
            "https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-the-merciless-maiden-volume-1",
            target_type="book",
        )
        assert vol_cand is not None
        assert vol_cand.isbn == "9781718399013"
        assert vol_cand.description == "Volume 1 short teaser.\n\nVolume 1 full synopsis."
        assert vol_cand.published_date == "2023-06-15"
        assert "Reincarnation" in vol_cand.tags
        assert "Isekai" in vol_cand.tags
        assert "FIC009000" not in vol_cand.tags
        assert "Umikaze Minamino" in vol_cand.authors
        assert "Sample Translator" not in vol_cand.authors

        # Direct chapter fetch combines short + long description & reads ISBN from type=7
        ch_cand = await prov.fetch_by_url(
            "https://bookwalker.com/chapter/01KZMSPPP4BG/the-genius-princes-guide-to-raising-a-nation-out-of-debt-001",
            target_type="book",
        )
        assert ch_cand is not None
        assert ch_cand.isbn == "9781975385163"
        assert ch_cand.extra["item_kind"] == "chapter"
        assert "The tale of running a weak government" in ch_cand.description
        assert "\n\nWein, a young prince" in ch_cand.description
        assert "Comedy" in ch_cand.genres

        # Adult content flag maps to content_rating="ADULT"
        adult_cand = await prov.fetch_by_url("https://bookwalker.com/series/ADULT123/midnight-tales")
        assert adult_cand is not None
        assert adult_cand.content_rating == "ADULT"
        assert "adult" not in adult_cand.tags

        # Series entries listing works locally with zero HTTP requests
        entries_res = await prov.fetch_series_entries(
            "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden"
        )
        assert len(entries_res["entries"]) == 2
        assert entries_res["entries"][0]["kind"] == "volume"
        assert entries_res["entries"][0]["external_id"] == "23D2B0KW0X50"


@pytest.mark.asyncio
async def test_admin_api_bookwalker_download_and_manual_search(tmp_path, monkeypatch):
    admin = _admin_session()

    orig_bw_mgr = metadata_mapping_service.bookwalker_manager
    orig_bw_prov_mgr = metadata_mapping_service.bookwalker_provider.dump_manager
    orig_mb_mgr = metadata_mapping_service.mangabaka_manager
    orig_mb_prov_mgr = metadata_mapping_service.mangabaka_provider.dump_manager

    bw_db = tmp_path / "bkwk-db.sqlite"
    mb_db = tmp_path / "mangabaka.sqlite"
    _create_mock_bookwalker_db(bw_db)
    _create_mock_mangabaka_db(mb_db)

    missing_bw_mgr = BookWalkerDumpManager(db_path=str(tmp_path / "missing_bw.sqlite"))
    missing_mb_mgr = MangaBakaDumpManager(db_path=str(tmp_path / "missing_mb.sqlite"))
    local_bw_mgr = BookWalkerDumpManager(db_path=str(bw_db))
    local_mb_mgr = MangaBakaDumpManager(db_path=str(mb_db))

    download_called = {"force": None}

    def _fake_start_download(force: bool = False):
        download_called["force"] = force
        return {"status": "started", **missing_bw_mgr.get_status()}

    monkeypatch.setattr(missing_bw_mgr, "start_download", _fake_start_download)

    async def _get_admin(request):
        return admin

    monkeypatch.setattr("app.routers.admin_mapping.require_admin_session", _get_admin)

    try:
        metadata_mapping_service.bookwalker_manager = missing_bw_mgr
        metadata_mapping_service.bookwalker_provider.dump_manager = missing_bw_mgr
        metadata_mapping_service.mangabaka_manager = missing_mb_mgr
        metadata_mapping_service.mangabaka_provider.dump_manager = missing_mb_mgr

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            st_resp = await client.get("/admin/api/mapping/status")
            assert st_resp.status_code == 200
            st_json = st_resp.json()
            assert "bookwalker_status" in st_json
            assert st_json["bookwalker_status"]["installed"] is False

            dl_resp = await client.post("/admin/api/mapping/bookwalker/download", json={"force": True})
            assert dl_resp.status_code == 200
            assert dl_resp.json()["status"] == "started"
            assert download_called["force"] is True

            # Missing DB warning when searching book
            warn_book = await client.post(
                "/admin/api/mapping/manual-search",
                json={"target_type": "book", "query": "Nia Liston"},
            )
            assert warn_book.status_code == 200
            wb_json = warn_book.json()
            assert wb_json["providers"] == ["bookwalker"]
            assert any("BOOK☆WALKER" in w for w in wb_json["warnings"])

            # Swap in local DBs and verify book -> bookwalker only, series -> bookwalker + mangabaka
            metadata_mapping_service.bookwalker_manager = local_bw_mgr
            metadata_mapping_service.bookwalker_provider.dump_manager = local_bw_mgr
            metadata_mapping_service.mangabaka_manager = local_mb_mgr
            metadata_mapping_service.mangabaka_provider.dump_manager = local_mb_mgr

            book_res = await client.post(
                "/admin/api/mapping/manual-search",
                json={"target_type": "book", "query": "Nia Liston", "volume_number": 1.0},
            )
            assert book_res.status_code == 200
            br = book_res.json()
            assert br["providers"] == ["bookwalker"]
            assert br["warnings"] == []
            assert len(br["results"]) >= 1
            assert br["results"][0]["provider"] == "bookwalker"
            assert br["results"][0]["external_id"] == "23D2B0KW0X50"

            ser_res = await client.post(
                "/admin/api/mapping/manual-search",
                json={"target_type": "series", "query": "Nia Liston"},
            )
            assert ser_res.status_code == 200
            sr = ser_res.json()
            assert sr["providers"] == ["bookwalker", "mangabaka"]
            assert sr["warnings"] == []
            provs_found = {r["provider"] for r in sr["results"]}
            assert provs_found == {"bookwalker", "mangabaka"}
            by_prov = {r["provider"]: r for r in sr["results"]}
            assert by_prov["bookwalker"]["extra"]["series_type"] == "Light Novel"
            assert by_prov["mangabaka"]["extra"]["series_type"] == "novel"
    finally:
        metadata_mapping_service.bookwalker_manager = orig_bw_mgr
        metadata_mapping_service.bookwalker_provider.dump_manager = orig_bw_prov_mgr
        metadata_mapping_service.mangabaka_manager = orig_mb_mgr
        metadata_mapping_service.mangabaka_provider.dump_manager = orig_mb_prov_mgr


@pytest.mark.asyncio
async def test_db_auto_update_interval_settings_and_status(tmp_path, monkeypatch):
    admin = _admin_session()

    async def _get_admin(request):
        return admin

    monkeypatch.setattr("app.routers.admin_mapping.require_admin_session", _get_admin)

    orig_cfg_path = settings.config_path
    orig_mb_hrs = settings.mangabaka_update_interval_hours
    orig_bw_hrs = settings.bookwalker_update_interval_hours
    orig_bw_mgr = metadata_mapping_service.bookwalker_manager
    orig_mb_mgr = metadata_mapping_service.mangabaka_manager
    monkeypatch.setattr(settings, "config_path", str(tmp_path / "interval_cfg.json"))

    bw_db = tmp_path / "bkwk-db.sqlite"
    mb_db = tmp_path / "mangabaka.sqlite"
    _create_mock_bookwalker_db(bw_db)
    _create_mock_mangabaka_db(mb_db)
    updated_iso = datetime.now(timezone.utc).isoformat()
    Path(f"{bw_db}.meta.json").write_text(json.dumps({"updated_at": updated_iso}), encoding="utf-8")
    Path(f"{mb_db}.meta.json").write_text(json.dumps({"updated_at": updated_iso}), encoding="utf-8")

    try:
        metadata_mapping_service.bookwalker_manager = BookWalkerDumpManager(db_path=str(bw_db))
        metadata_mapping_service.mangabaka_manager = MangaBakaDumpManager(db_path=str(mb_db))

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            st0 = await client.get("/admin/api/mapping/status")
            assert st0.status_code == 200
            j0 = st0.json()
            assert j0["mangabaka_status"]["update_interval_hours"] == 24
            assert j0["bookwalker_status"]["update_interval_hours"] == 24
            assert j0["mangabaka_status"]["next_check_at"] is not None
            assert j0["bookwalker_status"]["next_check_at"] is not None

            pref_res = await client.post(
                "/admin/api/mapping/preferences",
                json={"mangabaka_update_interval_hours": 12, "bookwalker_update_interval_hours": 0},
            )
            assert pref_res.status_code == 200
            pj = pref_res.json()
            assert pj["mangabaka_status"]["update_interval_hours"] == 12
            assert pj["mangabaka_status"]["next_check_at"] is not None
            assert pj["bookwalker_status"]["update_interval_hours"] == 0
            assert pj["bookwalker_status"]["next_check_at"] is None
    finally:
        settings.config_path = orig_cfg_path
        settings.mangabaka_update_interval_hours = orig_mb_hrs
        settings.bookwalker_update_interval_hours = orig_bw_hrs
        metadata_mapping_service.bookwalker_manager = orig_bw_mgr
        metadata_mapping_service.mangabaka_manager = orig_mb_mgr


@pytest.mark.asyncio
async def test_missing_series_books_tracking_refresh_and_dismiss(tmp_path, monkeypatch):
    admin = _admin_session()

    async def _get_admin(request):
        return admin

    monkeypatch.setattr("app.routers.admin_mapping.require_admin_session", _get_admin)

    await app_db.connect()
    bw_db = tmp_path / "bkwk-db.sqlite"
    _create_mock_bookwalker_db(bw_db)
    local_bw_mgr = BookWalkerDumpManager(db_path=str(bw_db))

    orig_bw_mgr = metadata_mapping_service.bookwalker_manager
    orig_bw_prov_mgr = metadata_mapping_service.bookwalker_provider.dump_manager
    created_qid = None

    try:
        metadata_mapping_service.bookwalker_manager = local_bw_mgr
        metadata_mapping_service.bookwalker_provider.dump_manager = local_bw_mgr

        await app_db.upsert_libraries([{"id": 98, "name": "MissingTestLib", "paths": [{"path": "/miss"}]}])
        await app_db.upsert_series_batch([
            {
                "id": "980-epub",
                "library_id": 98,
                "name": "Nia Liston: The Merciless Maiden",
                "slug": "nia-liston-miss",
                "raw_json": json.dumps({"id": "980-epub", "name": "Nia Liston: The Merciless Maiden"}),
            }
        ])
        await app_db.upsert_books_batch([
            {
                "id": 9801,
                "series_id": "980-epub",
                "library_id": 98,
                "name": "Nia Liston: The Merciless Maiden Volume 1",
                "number": 1.0,
                "raw_json": json.dumps({"id": 9801, "metadata": {"title": "Nia Liston: The Merciless Maiden Volume 1"}}),
            }
        ])

        q_item = await app_db.upsert_manual_mapping_item({
            "target_type": "series",
            "target_id": "980-epub",
            "library_id": 98,
            "target_name": "Nia Liston: The Merciless Maiden",
            "series_name": "Nia Liston: The Merciless Maiden",
            "providers": ["bookwalker"],
        })
        created_qid = q_item["id"]
        await app_db.update_mapping_queue_item(created_qid, {
            "status": "pending_review",
            "selected_provider": "bookwalker",
            "selected_url": "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden",
            "proposed_metadata": {
                "provider": "bookwalker",
                "external_id": "30TVF0GJSM1G",
                "url": "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden",
                "title": "Nia Liston: The Merciless Maiden",
                "genres": ["Light Novel", "Fantasy"],
                "tags": ["Isekai"],
            },
        })

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            apply_res = await client.post(
                f"/admin/api/mapping/queue/{created_qid}/bookwalker-series-apply",
                json={
                    "mappings": [
                        {
                            "book_id": 9801,
                            "url": "https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-the-merciless-maiden-volume-1",
                        }
                    ],
                    "apply_rules": False,
                    "writeback": False,
                },
            )
            assert apply_res.status_code == 200
            assert apply_res.json()["missing_count"] == 1

            miss_res = await client.get("/admin/api/mapping/missing?library_id=98")
            assert miss_res.status_code == 200
            mj = miss_res.json()
            assert mj["total"] == 1
            vol2 = mj["items"][0]
            assert vol2["external_id"] == "NIAVOL0002"
            assert vol2["kind"] == "volume"
            assert vol2["url"].startswith("https://bookwalker.com/volume/NIAVOL0002/")
            assert vol2["published_date"] == "2023-10-15"

            # Dismiss & restore
            dis_res = await client.post(f"/admin/api/mapping/missing/{vol2['id']}/dismiss", json={"dismissed": True})
            assert dis_res.status_code == 200
            assert dis_res.json()["missing_count"] == 0

            res_res = await client.post(f"/admin/api/mapping/missing/{vol2['id']}/dismiss", json={"dismissed": False})
            assert res_res.status_code == 200
            assert res_res.json()["missing_count"] == 1

            # Add Volume 2 locally and refresh -> missing item disappears
            await app_db.upsert_books_batch([
                {
                    "id": 9802,
                    "series_id": "980-epub",
                    "library_id": 98,
                    "name": "Nia Liston: The Merciless Maiden Volume 2",
                    "number": 2.0,
                    "raw_json": json.dumps({"id": 9802, "metadata": {"title": "Nia Liston: The Merciless Maiden Volume 2"}}),
                }
            ])
            ref_res = await client.post("/admin/api/mapping/missing/refresh")
            assert ref_res.status_code == 200
            assert ref_res.json()["missing_count"] == 0
    finally:
        metadata_mapping_service.bookwalker_manager = orig_bw_mgr
        metadata_mapping_service.bookwalker_provider.dump_manager = orig_bw_prov_mgr
        if created_qid is not None:
            await app_db.delete_mapping_queue_item(created_qid)
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM missing_series_books WHERE series_id = '980-epub'")
            await wdb.execute("DELETE FROM books WHERE id IN (9801, 9802)")
            await wdb.execute("DELETE FROM series WHERE id = '980-epub'")
            await wdb.execute("DELETE FROM libraries WHERE id = 98")
            await wdb.commit()


@pytest.mark.asyncio
async def test_manual_search_koakuma_provider_and_missing_key_warning(monkeypatch):
    from app.services.metadata_providers.base import MetadataCandidate

    admin = _admin_session()

    async def _get_admin(request):
        return admin

    monkeypatch.setattr("app.routers.admin_mapping.require_admin_session", _get_admin)
    monkeypatch.setattr(settings, "koakuma_api_key", "")

    async def _mock_koakuma_search(query, target_type="book", volume_number=None, limit=15):
        return [
            MetadataCandidate(
                provider="koakuma",
                external_id="8333",
                url="https://koakuma.moe/g/8333",
                title="Test Gallery",
                confidence=0.92,
                match_type="book",
                tags=["comedy", "romance"],
            )
        ]

    monkeypatch.setattr(metadata_mapping_service.koakuma_provider, "search", _mock_koakuma_search)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/admin/api/mapping/manual-search",
            json={"target_type": "book", "query": "Test Gallery", "providers": ["koakuma"]},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["providers"] == ["koakuma"]
        assert any("Koakuma API key" in w for w in data["warnings"])
        assert len(data["results"]) == 1
        assert data["results"][0]["provider"] == "koakuma"
        assert data["results"][0]["external_id"] == "8333"


@pytest.mark.asyncio
async def test_missing_books_grouped_by_series_merged_deduped_and_bulk_dismiss(monkeypatch):
    admin = _admin_session()

    async def _get_admin(request):
        return admin

    monkeypatch.setattr("app.routers.admin_mapping.require_admin_session", _get_admin)

    await app_db.upsert_libraries([
        {"id": 97, "name": "Light Novels", "paths": [{"path": "/ln97"}]},
        {"id": 96, "name": "Epubs", "paths": [{"path": "/ep96"}]},
    ])
    await app_db.upsert_series_batch([
        {"id": "990-epub", "library_id": 97, "name": "Alpha Series", "slug": "alpha-epub", "books_count": 1, "raw_json": "{}"},
        {"id": "990-cbz", "library_id": 96, "name": "Alpha Series", "slug": "alpha-cbz", "books_count": 1, "raw_json": "{}"},
        {"id": "991-epub", "library_id": 97, "name": "Beta Series", "slug": "beta-epub", "books_count": 1, "raw_json": "{}"},
    ])
    await app_db.upsert_books_batch([
        {
            "id": 9901,
            "series_id": "990-epub",
            "library_id": 97,
            "name": "Alpha Series Vol 1",
            "number": 1.0,
            "raw_json": json.dumps({"id": 9901, "metadata": {"title": "Alpha Series Vol 1"}}),
        },
        {
            "id": 9902,
            "series_id": "990-cbz",
            "library_id": 96,
            "name": "Alpha Series Vol 1",
            "number": 1.0,
            "raw_json": json.dumps({"id": 9902, "metadata": {"title": "Alpha Series Vol 1"}}),
        },
        {
            "id": 9911,
            "series_id": "991-epub",
            "library_id": 97,
            "name": "Beta Series Vol 1",
            "number": 1.0,
            "raw_json": json.dumps({"id": 9911, "metadata": {"title": "Beta Series Vol 1"}}),
        },
    ])

    try:
        alpha_url = "https://bookwalker.com/series/ALPHA001/alpha-series"
        await app_db.sync_missing_books_for_series(
            series_id="990-epub",
            library_id=97,
            series_name="Alpha Series",
            provider="bookwalker",
            series_url=alpha_url,
            missing_entries=[
                {"external_id": "ALPHAV3", "kind": "volume", "title": "Alpha Series Vol 3", "number": 3.0, "url": "https://bookwalker.com/volume/ALPHAV3", "published_date": "2024-03-01"},
                {"external_id": "ALPHAV2", "kind": "volume", "title": "Alpha Series Vol 2", "number": 2.0, "url": "https://bookwalker.com/volume/ALPHAV2", "published_date": "2024-02-01"},
            ],
        )
        # Same BOOK☆WALKER series URL with query string + trailing slash on second local series
        await app_db.sync_missing_books_for_series(
            series_id="990-cbz",
            library_id=96,
            series_name="Alpha Series",
            provider="bookwalker",
            series_url=f"{alpha_url}/?tab=volumes",
            missing_entries=[
                {"external_id": "ALPHAV2", "kind": "volume", "title": "Alpha Series Vol 2", "number": 2.0, "url": "https://bookwalker.com/volume/ALPHAV2", "isbn": "9781234567890"},
            ],
        )
        await app_db.sync_missing_books_for_series(
            series_id="991-epub",
            library_id=97,
            series_name="Beta Series",
            provider="bookwalker",
            series_url="https://bookwalker.com/series/BETA001/beta-series",
            missing_entries=[
                {"external_id": "BETAV2", "kind": "volume", "title": "Beta Series Vol 2", "number": 2.0, "url": "https://bookwalker.com/volume/BETAV2"},
            ],
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            p0 = await client.get("/admin/api/mapping/missing?size=1&page=0&search=Series")
            assert p0.status_code == 200
            j0 = p0.json()
            assert j0["total_series"] == 2
            assert j0["total"] == 3
            assert len(j0["series_groups"]) == 1
            alpha = j0["series_groups"][0]
            assert alpha["series_name"] == "Alpha Series"
            assert sorted(alpha["series_ids"]) == ["990-cbz", "990-epub"]
            assert alpha["library_names"] == ["Epubs", "Light Novels"]
            assert alpha["missing_count"] == 2
            assert [it["external_id"] for it in alpha["items"]] == ["ALPHAV2", "ALPHAV3"]
            # ALPHAV2 merged both rows and retained metadata from both
            vol2 = alpha["items"][0]
            assert len(vol2["ids"]) == 2
            assert vol2["published_date"] == "2024-02-01"
            assert vol2["isbn"] == "9781234567890"

            p1 = await client.get("/admin/api/mapping/missing?size=1&page=1&search=Series")
            assert p1.status_code == 200
            j1 = p1.json()
            assert len(j1["series_groups"]) == 1
            assert j1["series_groups"][0]["series_name"] == "Beta Series"

            # Bulk dismiss all Alpha Series missing rows (including duplicate ALPHAV2 row IDs)
            all_alpha_ids = [rid for it in alpha["items"] for rid in it["ids"]]
            dis = await client.post(
                "/admin/api/mapping/missing/dismiss-bulk",
                json={"ids": all_alpha_ids, "dismissed": True},
            )
            assert dis.status_code == 200
            assert dis.json()["updated"] == 3

            after_dis = await client.get("/admin/api/mapping/missing?search=Series")
            assert after_dis.status_code == 200
            assert after_dis.json()["total_series"] == 1
            assert after_dis.json()["total"] == 1

            # Restore Alpha Series
            res = await client.post(
                "/admin/api/mapping/missing/dismiss-bulk",
                json={"ids": all_alpha_ids, "dismissed": False},
            )
            assert res.status_code == 200
            assert res.json()["updated"] == 3

            after_res = await client.get("/admin/api/mapping/missing?search=Series")
            assert after_res.status_code == 200
            assert after_res.json()["total_series"] == 2
            assert after_res.json()["total"] == 3
    finally:
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM missing_series_books WHERE series_id IN ('990-epub', '990-cbz', '991-epub')")
            await wdb.execute("DELETE FROM books WHERE id IN (9901, 9902, 9911)")
            await wdb.execute("DELETE FROM series WHERE id IN ('990-epub', '990-cbz', '991-epub')")
            await wdb.execute("DELETE FROM libraries WHERE id IN (96, 97)")
            await wdb.commit()


@pytest.mark.asyncio
async def test_library_provider_preferences_manual_search_and_enqueue(tmp_path, monkeypatch):
    from app.services.metadata_providers.base import MetadataCandidate

    admin = _admin_session()

    async def _get_admin(request):
        return admin

    monkeypatch.setattr("app.routers.admin_mapping.require_admin_session", _get_admin)
    monkeypatch.setattr(settings, "config_path", str(tmp_path / "lib_provs_cfg.json"))
    monkeypatch.setattr(settings, "google_books_api_key", "")
    orig_lib_provs = dict(settings.mapping_library_providers or {})

    await app_db.upsert_libraries([
        {"id": 95, "name": "Regular Novels", "paths": [{"path": "/novels95"}]},
    ])
    await app_db.upsert_series_batch([
        {"id": "950-epub", "library_id": 95, "name": "Dune", "slug": "dune-95", "books_count": 1, "raw_json": "{}"},
    ])
    await app_db.upsert_books_batch([
        {
            "id": 9501,
            "series_id": "950-epub",
            "library_id": 95,
            "name": "Dune",
            "raw_json": json.dumps({"id": 9501, "metadata": {"title": "Dune"}}),
        }
    ])

    async def _mock_ol_search(query, target_type="book", volume_number=None, limit=15):
        return [
            MetadataCandidate(
                provider="openlibrary",
                external_id="OL893414W",
                url="https://openlibrary.org/works/OL893414W",
                title="Dune",
                confidence=0.95,
                match_type="book",
            )
        ]

    async def _mock_gb_search(query, target_type="book", volume_number=None, limit=15):
        return [
            MetadataCandidate(
                provider="googlebooks",
                external_id="B1hSG45JCX4C",
                url="https://books.google.com/books?id=B1hSG45JCX4C",
                title="Dune",
                confidence=0.93,
                match_type="book",
            )
        ]

    monkeypatch.setattr(metadata_mapping_service.openlibrary_provider, "search", _mock_ol_search)
    monkeypatch.setattr(metadata_mapping_service.googlebooks_provider, "search", _mock_gb_search)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            pref_res = await client.post(
                "/admin/api/mapping/preferences",
                json={
                    "mapping_library_providers": {
                        "95": ["openlibrary", "googlebooks", "invalid_provider", "openlibrary"],
                    }
                },
            )
            assert pref_res.status_code == 200
            saved_map = pref_res.json()["mapping_preferences"]["mapping_library_providers"]
            assert saved_map["95"] == ["openlibrary", "googlebooks"]

            # Manual search with library_id and omitted providers uses library config automatically
            ms_res = await client.post(
                "/admin/api/mapping/manual-search",
                json={"target_type": "book", "query": "Dune", "library_id": 95},
            )
            assert ms_res.status_code == 200
            ms_json = ms_res.json()
            assert ms_json["providers"] == ["openlibrary", "googlebooks"]
            assert {r["provider"] for r in ms_json["results"]} == {"openlibrary", "googlebooks"}
            assert any("Google Books API key" in w for w in ms_json["warnings"])

            # Enqueue with omitted providers assigns library's configured providers
            enq_res = await client.post(
                "/admin/api/mapping/enqueue",
                json={
                    "target_type": "book",
                    "library_id": 95,
                    "missing_only": False,
                    "auto_start": False,
                },
            )
            assert enq_res.status_code == 200
            assert enq_res.json()["queued"] == 1

            items, _ = await app_db.get_mapping_queue(library_id=95, limit=10)
            assert len(items) == 1
            assert items[0]["providers"] == ["openlibrary", "googlebooks"]
    finally:
        monkeypatch.setattr(settings, "mapping_library_providers", orig_lib_provs)
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM metadata_mapping_queue WHERE library_id = 95")
            await wdb.execute("DELETE FROM books WHERE id = 9501")
            await wdb.execute("DELETE FROM series WHERE id = '950-epub'")
            await wdb.execute("DELETE FROM libraries WHERE id = 95")
            await wdb.commit()


@pytest.mark.asyncio
async def test_manual_catalog_language_filter_and_mangapassion_search(tmp_path, monkeypatch):
    from app.services.metadata_providers.base import MetadataCandidate

    admin = _admin_session()

    async def _get_admin(request):
        return admin

    monkeypatch.setattr("app.routers.admin_mapping.require_admin_session", _get_admin)
    monkeypatch.setattr(settings, "config_path", str(tmp_path / "mp_cfg.json"))
    orig_lib_provs = dict(settings.mapping_library_providers or {})

    await app_db.upsert_libraries([{"id": 94, "name": "Lang Filter Lib", "paths": [{"path": "/lf94"}]}])
    await app_db.upsert_series_batch([
        {"id": "940-de", "library_id": 94, "name": "German Manga", "slug": "de-manga", "books_count": 1, "raw_json": json.dumps({"language": "de"})},
        {"id": "941-en", "library_id": 94, "name": "English Novel", "slug": "en-novel", "books_count": 1, "raw_json": json.dumps({"language": "en"})},
        {"id": "942-none", "library_id": 94, "name": "No Lang Book", "slug": "no-lang", "books_count": 1, "raw_json": json.dumps({})},
    ])
    await app_db.upsert_books_batch([
        {"id": 9401, "series_id": "940-de", "library_id": 94, "name": "German Manga Vol 1", "raw_json": json.dumps({"id": 9401, "metadata": {"title": "German Manga Vol 1", "language": "de"}})},
        {"id": 9411, "series_id": "941-en", "library_id": 94, "name": "English Novel Vol 1", "raw_json": json.dumps({"id": 9411, "metadata": {"title": "English Novel Vol 1", "language": "en"}})},
        {"id": 9421, "series_id": "942-none", "library_id": 94, "name": "No Lang Book Vol 1", "raw_json": json.dumps({"id": 9421, "metadata": {"title": "No Lang Book Vol 1"}})},
    ])
    await app_db.rebuild_taxonomy_tables(from_books_raw=True)

    async def _mock_mp_search(query, target_type="book", volume_number=None, limit=15):
        return [
            MetadataCandidate(
                provider="mangapassion",
                external_id="edition:87",
                url="https://www.manga-passion.de/editions/87",
                title="One Piece",
                language="de",
                confidence=0.96,
                match_type="series",
                extra={"series_type": "Manga"},
            )
        ]

    monkeypatch.setattr(metadata_mapping_service.mangapassion_provider, "search", _mock_mp_search)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_de = await client.get("/admin/api/mapping/catalog?target_type=book&library_id=94&language=de")
            assert r_de.status_code == 200
            assert [it["target_id"] for it in r_de.json()["items"]] == ["9401"]

            r_en = await client.get("/admin/api/mapping/catalog?target_type=series&library_id=94&language=en")
            assert r_en.status_code == 200
            assert [it["target_id"] for it in r_en.json()["items"]] == ["941-en"]

            r_none = await client.get("/admin/api/mapping/catalog?target_type=book&library_id=94&language=__none__")
            assert r_none.status_code == 200
            assert [it["target_id"] for it in r_none.json()["items"]] == ["9421"]

            pref_res = await client.post(
                "/admin/api/mapping/preferences",
                json={"mapping_library_providers": {"94": ["mangapassion"]}},
            )
            assert pref_res.status_code == 200
            assert pref_res.json()["mapping_preferences"]["mapping_library_providers"]["94"] == ["mangapassion"]

            ms_res = await client.post(
                "/admin/api/mapping/manual-search",
                json={"target_type": "series", "query": "One Piece", "library_id": 94},
            )
            assert ms_res.status_code == 200
            assert ms_res.json()["providers"] == ["mangapassion"]
            assert ms_res.json()["results"][0]["provider"] == "mangapassion"
    finally:
        monkeypatch.setattr(settings, "mapping_library_providers", orig_lib_provs)
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM books WHERE id IN (9401, 9411, 9421)")
            await wdb.execute("DELETE FROM series WHERE id IN ('940-de', '941-en', '942-none')")
            await wdb.execute("DELETE FROM libraries WHERE id = 94")
            await wdb.commit()


@pytest.mark.asyncio
async def test_background_bookwalker_series_apply_transitions_applying_to_applied(tmp_path, monkeypatch):
    admin = _admin_session()

    async def _get_admin(request):
        return admin

    monkeypatch.setattr("app.routers.admin_mapping.require_admin_session", _get_admin)

    orig_bw_mgr = metadata_mapping_service.bookwalker_manager
    orig_bw_prov_mgr = metadata_mapping_service.bookwalker_provider.dump_manager
    bw_db = tmp_path / "bkwk-bg.sqlite"
    _create_mock_bookwalker_db(bw_db)
    local_bw_mgr = BookWalkerDumpManager(db_path=str(bw_db))
    metadata_mapping_service.bookwalker_manager = local_bw_mgr
    metadata_mapping_service.bookwalker_provider.dump_manager = local_bw_mgr

    created_qid = None
    try:
        await app_db.upsert_libraries([{"id": 93, "name": "BG Apply Lib", "paths": [{"path": "/bg93"}]}])
        await app_db.upsert_series_batch([
            {"id": "930-epub", "library_id": 93, "name": "Nia Liston: The Merciless Maiden", "slug": "nia-bg-93", "books_count": 1, "raw_json": "{}"},
        ])
        await app_db.upsert_books_batch([
            {
                "id": 9301,
                "series_id": "930-epub",
                "library_id": 93,
                "name": "Nia Liston: The Merciless Maiden Volume 1",
                "number": 1.0,
                "raw_json": json.dumps({"id": 9301, "metadata": {"title": "Nia Liston: The Merciless Maiden Volume 1"}}),
            }
        ])
        q_item = await app_db.upsert_manual_mapping_item({
            "target_type": "series",
            "target_id": "930-epub",
            "library_id": 93,
            "target_name": "Nia Liston: The Merciless Maiden",
            "series_name": "Nia Liston: The Merciless Maiden",
            "providers": ["bookwalker"],
        })
        created_qid = q_item["id"]
        await app_db.update_mapping_queue_item(created_qid, {
            "status": "pending_review",
            "selected_provider": "bookwalker",
            "selected_url": "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden",
            "proposed_metadata": {
                "provider": "bookwalker",
                "external_id": "30TVF0GJSM1G",
                "url": "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden",
                "title": "Nia Liston: The Merciless Maiden",
                "genres": ["Light Novel"],
            },
        })

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/admin/api/mapping/queue/{created_qid}/bookwalker-series-apply",
                json={
                    "mappings": [
                        {
                            "book_id": 9301,
                            "url": "https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-the-merciless-maiden-volume-1",
                        }
                    ],
                    "apply_rules": False,
                    "writeback": False,
                    "background": True,
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["queued"] is True
            assert body["item"]["status"] == "applying"
            assert body["counts"]["applying"] >= 1

            # Wait for server-side background worker to finish
            task = metadata_mapping_service._apply_task
            assert task is not None
            await task

            final_item = await app_db.get_mapping_queue_item(created_qid)
            assert final_item is not None
            assert final_item["status"] == "applied"
            assert metadata_mapping_service.get_apply_status()["completed_count"] >= 1
    finally:
        metadata_mapping_service.bookwalker_manager = orig_bw_mgr
        metadata_mapping_service.bookwalker_provider.dump_manager = orig_bw_prov_mgr
        if created_qid is not None:
            await app_db.delete_mapping_queue_item(created_qid)
        async with app_db.write_db() as wdb:
            await wdb.execute("DELETE FROM missing_series_books WHERE series_id = '930-epub'")
            await wdb.execute("DELETE FROM books WHERE id = 9301")
            await wdb.execute("DELETE FROM series WHERE id = '930-epub'")
            await wdb.execute("DELETE FROM libraries WHERE id = 93")
            await wdb.commit()


@pytest.mark.asyncio
async def test_reset_stale_fetching_also_resets_applying_to_pending_review():
    q_item = await app_db.upsert_manual_mapping_item({
        "target_type": "series",
        "target_id": "931-stale",
        "library_id": 1,
        "target_name": "Stale Applying Series",
        "series_name": "Stale Applying Series",
        "providers": ["bookwalker"],
    })
    qid = q_item["id"]
    try:
        await app_db.update_mapping_queue_item(qid, {"status": "applying"})
        reset_cnt = await app_db.reset_stale_fetching_mapping_items()
        assert reset_cnt >= 1
        refreshed = await app_db.get_mapping_queue_item(qid)
        assert refreshed is not None
        assert refreshed["status"] == "pending_review"
    finally:
        await app_db.delete_mapping_queue_item(qid)


@pytest.mark.asyncio
async def test_bookwalker_series_book_links_in_book_overview_and_backfill(tmp_path, monkeypatch):
    """
    Verifies that when a series is matched with BOOK☆WALKER:
    1. Applying via bookwalker-series-apply shows book-specific volume/chapter URLs in the
       Manual Match Table Books view (`GET /admin/api/mapping/catalog?target_type=book`),
       excludes mapped books from `unmapped_only=true`, keeps skipped books unmapped,
       prefers saved URLs in `bookwalker-series-map`, and clears stale URLs when skipped.
    2. Legacy applied BookWalker series with no `book_provider_mappings` rows are automatically
       backfilled locally (from the local BookWalker SQLite DB or stored `proposed_metadata.extra.entries`)
       with zero live HTTP calls.
    3. Direct book-level `manual-match` overrides the series-derived mapping in the Books overview.
    """
    bw_db_file = tmp_path / "bkwk_overview_test.sqlite"
    _create_mock_bookwalker_db(bw_db_file)
    temp_bw_mgr = BookWalkerDumpManager(db_path=str(bw_db_file))

    await app_db.connect()
    AuthService.cache_session(_admin_session())
    admin_headers = {"Authorization": "Bearer tok_mapping_admin"}

    orig_bw_mgr = metadata_mapping_service.bookwalker_manager
    orig_bw_prov_mgr = metadata_mapping_service.bookwalker_provider.dump_manager
    orig_db_sig = metadata_mapping_service._bw_backfill_db_sig
    orig_checked = dict(metadata_mapping_service._bw_backfill_checked)
    orig_wb = settings.mapping_writeback_enabled
    orig_rules = settings.mapping_apply_rules

    metadata_mapping_service.bookwalker_manager = temp_bw_mgr
    metadata_mapping_service.bookwalker_provider.dump_manager = temp_bw_mgr
    metadata_mapping_service._bw_backfill_db_sig = None
    metadata_mapping_service._bw_backfill_checked.clear()
    settings.mapping_writeback_enabled = False
    settings.mapping_apply_rules = False

    async def _forbid_http(*args, **kwargs):
        raise AssertionError("Book overview backfill must never make live HTTP calls")

    monkeypatch.setattr(metadata_mapping_service.bookwalker_provider, "fetch_series_entries", _forbid_http)

    created_qids = []
    lib_id = 98
    book_ids = [9801, 9802, 9803, 9804, 9805, 9806]
    series_ids = ["980-nia", "981-legacy-db", "982-legacy-entries"]

    try:
        await app_db.upsert_libraries([{"id": lib_id, "name": "BWOverviewLib", "paths": [{"path": "/bwov"}]}])
        await app_db.upsert_series_batch([
            {"id": "980-nia", "library_id": lib_id, "name": "Nia Liston: The Merciless Maiden", "slug": "nia-ov-98", "books_count": 3, "raw_json": "{}"},
            {"id": "981-legacy-db", "library_id": lib_id, "name": "Nia Liston Legacy DB", "slug": "nia-leg-db-98", "books_count": 2, "raw_json": "{}"},
            {"id": "982-legacy-entries", "library_id": lib_id, "name": "Fallback Series", "slug": "fb-leg-98", "books_count": 1, "raw_json": "{}"},
        ])
        await app_db.upsert_books_batch([
            {
                "id": 9801, "series_id": "980-nia", "library_id": lib_id,
                "name": "Nia Liston: The Merciless Maiden Volume 1", "number": 1.0,
                "raw_json": json.dumps({"id": 9801, "metadata": {"title": "Nia Liston: The Merciless Maiden Volume 1"}}),
            },
            {
                "id": 9802, "series_id": "980-nia", "library_id": lib_id,
                "name": "Nia Liston: The Merciless Maiden Volume 2", "number": 2.0,
                "raw_json": json.dumps({"id": 9802, "metadata": {"title": "Nia Liston: The Merciless Maiden Volume 2"}}),
            },
            {
                "id": 9803, "series_id": "980-nia", "library_id": lib_id,
                "name": "Nia Liston: Special Extra", "number": 99.0,
                "raw_json": json.dumps({"id": 9803, "metadata": {"title": "Nia Liston: Special Extra"}}),
            },
            {
                "id": 9804, "series_id": "981-legacy-db", "library_id": lib_id,
                "name": "Nia Liston Volume 1", "number": 1.0,
                "raw_json": json.dumps({"id": 9804, "metadata": {"title": "Nia Liston Volume 1"}}),
            },
            {
                "id": 9805, "series_id": "981-legacy-db", "library_id": lib_id,
                "name": "Nia Liston Volume 2", "number": 2.0,
                "raw_json": json.dumps({"id": 9805, "metadata": {"title": "Nia Liston Volume 2"}}),
            },
            {
                "id": 9806, "series_id": "982-legacy-entries", "library_id": lib_id,
                "name": "Fallback Series Vol 1", "number": 1.0,
                "raw_json": json.dumps({"id": 9806, "metadata": {"title": "Fallback Series Vol 1"}}),
            },
        ])

        ser_url = "https://bookwalker.com/series/30TVF0GJSM1G/nia-liston-the-merciless-maiden"
        vol1_url = "https://bookwalker.com/volume/23D2B0KW0X50/nia-liston-the-merciless-maiden-volume-1"
        vol2_url = "https://bookwalker.com/volume/NIAVOL0002/nia-liston-the-merciless-maiden-volume-2"
        fb_vol1_url = "https://bookwalker.com/volume/FBVOL0001/fallback-series-volume-1"

        # Series 1: applied via bookwalker-series-apply (9801->vol1, 9802->vol2, 9803 skipped)
        q1 = await app_db.upsert_manual_mapping_item({
            "target_type": "series", "target_id": "980-nia", "library_id": lib_id,
            "target_name": "Nia Liston: The Merciless Maiden", "series_name": "Nia Liston: The Merciless Maiden",
            "providers": ["bookwalker"],
        })
        created_qids.append(q1["id"])
        await app_db.update_mapping_queue_item(q1["id"], {
            "status": "pending_review", "selected_provider": "bookwalker", "selected_url": ser_url,
            "proposed_metadata": {"provider": "bookwalker", "external_id": "30TVF0GJSM1G", "url": ser_url, "title": "Nia Liston: The Merciless Maiden"},
        })

        # Series 2: legacy applied series with NO book_provider_mappings rows (backfilled from local BW DB)
        q2 = await app_db.upsert_manual_mapping_item({
            "target_type": "series", "target_id": "981-legacy-db", "library_id": lib_id,
            "target_name": "Nia Liston Legacy DB", "series_name": "Nia Liston Legacy DB",
            "providers": ["bookwalker"],
        })
        created_qids.append(q2["id"])
        await app_db.update_mapping_queue_item(q2["id"], {
            "status": "applied", "selected_provider": "bookwalker", "selected_url": ser_url,
            "proposed_metadata": {"provider": "bookwalker", "external_id": "30TVF0GJSM1G", "url": ser_url, "title": "Nia Liston: The Merciless Maiden"},
        })

        # Series 3: legacy applied series missing from local BW DB (backfilled from proposed_metadata.extra.entries)
        q3 = await app_db.upsert_manual_mapping_item({
            "target_type": "series", "target_id": "982-legacy-entries", "library_id": lib_id,
            "target_name": "Fallback Series", "series_name": "Fallback Series",
            "providers": ["bookwalker"],
        })
        created_qids.append(q3["id"])
        await app_db.update_mapping_queue_item(q3["id"], {
            "status": "applied", "selected_provider": "bookwalker",
            "selected_url": "https://bookwalker.com/series/NOEXIST123/fallback-series",
            "proposed_metadata": {
                "provider": "bookwalker", "external_id": "NOEXIST123",
                "url": "https://bookwalker.com/series/NOEXIST123/fallback-series",
                "title": "Fallback Series",
                "extra": {
                    "entries": [
                        {"external_id": "FBVOL0001", "kind": "volume", "url": fb_vol1_url, "label": "Fallback Series Volume 1", "number": 1.0}
                    ]
                },
            },
        })

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Apply Series 1 with explicit mappings (9801 deliberately mapped to vol2 to prove saved URL preference later)
            apply_res = await client.post(
                f"/admin/api/mapping/queue/{q1['id']}/bookwalker-series-apply",
                json={
                    "mappings": [
                        {"book_id": 9801, "url": vol2_url},
                        {"book_id": 9802, "url": vol1_url},
                        {"book_id": 9803, "url": None, "use_series_fallback": False},
                    ],
                    "apply_rules": False,
                    "writeback": False,
                },
                headers=admin_headers,
            )
            assert apply_res.status_code == 200

            # 2. Fetch Books overview — triggers local backfill for Series 2 & 3 without live HTTP
            cat_res = await client.get(f"/admin/api/mapping/catalog?target_type=book&library_id={lib_id}&size=50", headers=admin_headers)
            assert cat_res.status_code == 200
            by_id = {row["target_id"]: row for row in cat_res.json()["items"]}

            # Series 1 explicit mappings
            assert by_id["9801"]["selected_url"] == vol2_url
            assert by_id["9801"]["selected_provider"] == "bookwalker"
            assert by_id["9801"]["queue_status"] == "applied"
            assert by_id["9801"]["queue_id"] == q1["id"]
            assert by_id["9801"]["mapped_via_series"] is True

            assert by_id["9802"]["selected_url"] == vol1_url
            assert by_id["9802"]["mapped_via_series"] is True

            # Skipped book stays unmapped (not auto-filled by backfill)
            assert by_id["9803"]["selected_url"] is None
            assert by_id["9803"]["queue_status"] is None
            assert by_id["9803"]["mapped_via_series"] is False

            # Series 2 backfilled from local BW SQLite DB
            assert by_id["9804"]["selected_url"] == vol1_url
            assert by_id["9804"]["queue_id"] == q2["id"]
            assert by_id["9804"]["mapped_via_series"] is True
            assert by_id["9805"]["selected_url"] == vol2_url
            assert by_id["9805"]["mapped_via_series"] is True

            # Series 3 backfilled from proposed_metadata.extra.entries
            assert by_id["9806"]["selected_url"] == fb_vol1_url
            assert by_id["9806"]["queue_id"] == q3["id"]
            assert by_id["9806"]["mapped_via_series"] is True

            # unmapped_only excludes mapped books and keeps only 9803
            unmapped_res = await client.get(
                f"/admin/api/mapping/catalog?target_type=book&library_id={lib_id}&unmapped_only=true",
                headers=admin_headers,
            )
            assert unmapped_res.status_code == 200
            assert [r["target_id"] for r in unmapped_res.json()["items"]] == ["9803"]

            # Restore fetch_series_entries for plan endpoint check
            async def _fake_entries(url):
                return {
                    "entries": [
                        {"external_id": "23D2B0KW0X50", "kind": "volume", "url": vol1_url, "label": "Volume 1", "number": 1.0},
                        {"external_id": "NIAVOL0002", "kind": "volume", "url": vol2_url, "label": "Volume 2", "number": 2.0},
                    ]
                }

            monkeypatch.setattr(
                metadata_mapping_service.bookwalker_provider,
                "fetch_series_entries",
                _fake_entries,
            )
            plan_res = await client.get(f"/admin/api/mapping/queue/{q1['id']}/bookwalker-series-map", headers=admin_headers)
            assert plan_res.status_code == 200
            plan_by_id = {b["book_id"]: b for b in plan_res.json()["books"]}
            assert plan_by_id[9801]["suggested_url"] == vol2_url
            assert plan_by_id[9802]["suggested_url"] == vol1_url

            # Re-applying with 9802 skipped clears its stale book_provider_mappings row
            reapply_res = await client.post(
                f"/admin/api/mapping/queue/{q1['id']}/bookwalker-series-apply",
                json={
                    "mappings": [
                        {"book_id": 9801, "url": vol1_url},
                        {"book_id": 9802, "url": None, "use_series_fallback": False},
                    ],
                    "apply_rules": False,
                    "writeback": False,
                },
                headers=admin_headers,
            )
            assert reapply_res.status_code == 200
            saved_after = await app_db.get_book_provider_mappings_for_series("980-nia", "bookwalker")
            assert saved_after == {9801: vol1_url}

            # Direct book manual-match overrides series-derived mapping
            mm_res = await client.post(
                "/admin/api/mapping/manual-match",
                json={"target_type": "book", "target_id": "9804", "url": vol2_url, "auto_apply": True},
                headers=admin_headers,
            )
            assert mm_res.status_code == 200
            direct_qid = mm_res.json()["item"]["id"]
            created_qids.append(direct_qid)

            cat_after_override = await client.get(
                f"/admin/api/mapping/catalog?target_type=book&library_id={lib_id}&size=50",
                headers=admin_headers,
            )
            assert cat_after_override.status_code == 200
            ov_by_id = {row["target_id"]: row for row in cat_after_override.json()["items"]}
            assert ov_by_id["9804"]["selected_url"] == vol2_url
            assert ov_by_id["9804"]["queue_id"] == direct_qid
            assert ov_by_id["9804"]["mapped_via_series"] is False
    finally:
        metadata_mapping_service.bookwalker_manager = orig_bw_mgr
        metadata_mapping_service.bookwalker_provider.dump_manager = orig_bw_prov_mgr
        metadata_mapping_service._bw_backfill_db_sig = orig_db_sig
        metadata_mapping_service._bw_backfill_checked = orig_checked
        settings.mapping_writeback_enabled = orig_wb
        settings.mapping_apply_rules = orig_rules
        for qid in created_qids:
            await app_db.delete_mapping_queue_item(qid)
        async with app_db.write_db() as wdb:
            await wdb.execute(f"DELETE FROM book_provider_mappings WHERE book_id IN ({','.join(map(str, book_ids))})")
            await wdb.execute(f"DELETE FROM books WHERE id IN ({','.join(map(str, book_ids))})")
            await wdb.execute("DELETE FROM series WHERE id IN ('980-nia', '981-legacy-db', '982-legacy-entries')")
            await wdb.execute(f"DELETE FROM libraries WHERE id = {lib_id}")
            await wdb.commit()
