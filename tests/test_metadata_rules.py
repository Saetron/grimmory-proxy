import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

import pytest
from httpx import ASGITransport, AsyncClient

from app.clients.grimmory import grimmory_client
from app.config import settings
from app.database import Database
from app.main import app, db as app_db
from app.models.internal import UserSession
from app.services.auth import AuthService
from app.services.metadata_rules import (
    MetadataRuleService,
    evaluate_book_rules,
    validate_rule_payload,
)
from app.services.page_calculator import PageCalculator
from app.services.sync import SyncService


def _admin_session(user_id: int = 8801, token: str = "tok_meta_admin") -> UserSession:
    return UserSession(
        user_id=user_id,
        username="meta_admin",
        token=token,
        is_admin=True,
        assigned_library_ids=[],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def _user_session(user_id: int = 8802, token: str = "tok_meta_user") -> UserSession:
    return UserSession(
        user_id=user_id,
        username="meta_user",
        token=token,
        is_admin=False,
        assigned_library_ids=[],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def test_validate_rule_payload_checks():
    with pytest.raises(ValueError):
        validate_rule_payload({"source_field": "tag", "match_type": "regex", "match_pattern": "[unclosed", "action": "remove"})
    with pytest.raises(ValueError):
        validate_rule_payload({"source_field": "tag", "match_type": "exact", "match_pattern": "x", "action": "alias"})
    with pytest.raises(ValueError):
        validate_rule_payload({"source_field": "tag", "match_type": "exact", "match_pattern": "x", "action": "move_to", "target_field": "tag"})
    with pytest.raises(ValueError):
        validate_rule_payload({"source_field": "tag", "match_type": "exact", "match_pattern": "x", "action": "set_age_rating"})

    ok = validate_rule_payload({
        "name": "Regex Author Flip",
        "source_field": "author",
        "match_type": "regex",
        "match_pattern": r"^([^,]+),\s*(.+)$",
        "action": "alias",
        "target_value": r"\2 \1",
    })
    assert ok["source_field"] == "author"
    assert ok["match_type"] == "regex"


def test_evaluate_book_rules_actions_and_user_defined_order():
    raw_book = {
        "id": 10,
        "metadata": {
            "title": "Test Book",
            "authors": [{"name": "Tolkien, J.R.R.", "role": "writer"}],
            "tags": ["Sci-Fi", "nsfw", "calibre", "Dark Fantasy"],
            "genres": ["Fantasy"],
            "moods": ["tense", "gritty"],
        },
    }

    # Order A: set_age_rating BEFORE removing "nsfw" -> ageRating=18 AND nsfw removed
    rules_order_a = [
        {"id": 1, "enabled": True, "source_field": "author", "match_type": "regex", "match_pattern": r"^([^,]+),\s*(.+)$", "action": "alias", "target_value": r"\2 \1"},
        {"id": 2, "enabled": True, "source_field": "tag", "match_type": "case_insensitive", "match_pattern": "sci-fi", "action": "alias", "target_value": "Science Fiction"},
        {"id": 3, "enabled": True, "source_field": "tag", "match_type": "case_insensitive", "match_pattern": "nsfw", "action": "set_age_rating", "age_rating": 18, "age_rating_mode": "max"},
        {"id": 4, "enabled": True, "source_field": "tag", "match_type": "case_insensitive", "match_pattern": "nsfw", "action": "remove"},
        {"id": 5, "enabled": True, "source_field": "tag", "match_type": "exact", "match_pattern": "calibre", "action": "remove"},
        {"id": 6, "enabled": True, "source_field": "tag", "match_type": "case_insensitive", "match_pattern": "Dark Fantasy", "action": "move_to", "target_field": "genre"},
        {"id": 7, "enabled": True, "source_field": "mood", "match_type": "contains", "match_pattern": "grit", "action": "copy_to", "target_field": "tag", "target_value": "Gritty Tone"},
    ]

    res_a = evaluate_book_rules(raw_book, library_id=1, rules=rules_order_a)
    assert res_a["changed"] is True
    assert res_a["after"]["authors"] == [{"name": "J.R.R. Tolkien", "role": "writer"}]
    assert res_a["after"]["tags"] == ["Science Fiction", "Gritty Tone"]
    assert res_a["after"]["genres"] == ["Fantasy", "Dark Fantasy"]
    assert res_a["after"]["moods"] == ["tense", "gritty"]
    assert res_a["after"]["age_rating"] == 18
    assert res_a["matched_rule_ids"] == [1, 2, 3, 4, 5, 6, 7]

    # Order B: remove "nsfw" BEFORE set_age_rating -> nsfw removed, ageRating stays None
    rules_order_b = [rules_order_a[3], rules_order_a[2]]
    res_b = evaluate_book_rules(raw_book, library_id=1, rules=rules_order_b)
    assert "nsfw" not in res_b["after"]["tags"]
    assert res_b["after"]["age_rating"] is None


def test_evaluate_book_rules_library_scope_stop_on_match_and_age_modes():
    raw_book = {
        "id": 11,
        "metadata": {
            "tags": ["16+", "12+"],
            "genres": ["Action"],
        },
    }
    rules = [
        {"id": 1, "enabled": True, "library_id": 99, "source_field": "tag", "match_type": "exact", "match_pattern": "16+", "action": "remove"},
        {"id": 2, "enabled": True, "library_id": None, "source_field": "tag", "match_type": "exact", "match_pattern": "16+", "action": "set_age_rating", "age_rating": 16, "age_rating_mode": "max"},
        {"id": 3, "enabled": True, "library_id": None, "source_field": "tag", "match_type": "exact", "match_pattern": "12+", "action": "set_age_rating", "age_rating": 12, "age_rating_mode": "max", "stop_on_match": True},
        {"id": 4, "enabled": True, "library_id": None, "source_field": "genre", "match_type": "exact", "match_pattern": "Action", "action": "remove"},
    ]
    res = evaluate_book_rules(raw_book, library_id=1, rules=rules)
    # Rule 1 skipped due to library_id=99, rule 2 sets 16, rule 3 keeps 16 (max) & stops, rule 4 never runs
    assert res["after"]["age_rating"] == 16
    assert "16+" in res["after"]["tags"]
    assert res["after"]["genres"] == ["Action"]

    # Overwrite mode lowers 16 to 12
    rules_overwrite = [rules[1], {**rules[2], "age_rating_mode": "overwrite", "stop_on_match": False}]
    res_ov = evaluate_book_rules(raw_book, library_id=1, rules=rules_overwrite)
    assert res_ov["after"]["age_rating"] == 12


@pytest.mark.asyncio
async def test_taxonomy_tables_backfill_and_reapply_reversibility(tmp_path):
    db_file = tmp_path / "tax_backfill.db"
    # Simulate an existing DB prior to taxonomy tables backfill
    conn = sqlite3.connect(str(db_file))
    conn.executescript("""
        CREATE TABLE libraries (id INTEGER PRIMARY KEY, name TEXT NOT NULL, root TEXT, organization_mode TEXT, raw_json TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE series (id TEXT PRIMARY KEY, library_id INTEGER NOT NULL, name TEXT NOT NULL, slug TEXT NOT NULL, sort_title TEXT, books_count INTEGER DEFAULT 0, created TEXT, last_modified TEXT, release_date TEXT, raw_json TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE books (id INTEGER PRIMARY KEY, series_id TEXT NOT NULL, library_id INTEGER NOT NULL, name TEXT NOT NULL, number REAL DEFAULT 1.0, book_type TEXT, file_path TEXT, file_size_kb INTEGER DEFAULT 0, page_count INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0, released TEXT, koreader_hash TEXT, created TEXT, last_modified TEXT, release_date TEXT, raw_json TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    """)
    conn.execute("INSERT INTO libraries (id, name) VALUES (1, 'Manga')")
    conn.execute("INSERT INTO series (id, library_id, name, slug, books_count, raw_json) VALUES ('1-s', 1, 'Demo Series', 's', 1, '{}')")
    raw_b = json.dumps({
        "id": 100,
        "metadata": {
            "title": "Demo Vol 1",
            "authors": [{"name": "Author A", "role": "writer"}],
            "tags": ["Sci-Fi", "trash-tag"],
            "genres": ["Action"],
            "moods": ["intense"],
        },
    })
    conn.execute("INSERT INTO books (id, series_id, library_id, name, raw_json) VALUES (100, '1-s', 1, 'Demo Vol 1', ?)", (raw_b,))
    conn.commit()
    conn.close()

    db = Database(str(db_file))
    await db.connect()

    summary = await db.get_taxonomy_summary()
    assert summary["authors_count"] == 1
    assert summary["tags_count"] == 2
    assert summary["genres_count"] == 1
    assert summary["moods_count"] == 1

    # Add rules, apply locally
    r1 = await db.create_metadata_rule({
        "name": "Alias Sci-Fi",
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "sci-fi",
        "action": "alias",
        "target_value": "Science Fiction",
    })
    r2 = await db.create_metadata_rule({
        "name": "Remove trash",
        "source_field": "tag",
        "match_type": "exact",
        "match_pattern": "trash-tag",
        "action": "remove",
    })

    svc = MetadataRuleService(db)
    res = await svc.apply_all_rules(writeback=False)
    assert res["modified_books"] == 1

    tags, total_tags = await db.get_taxonomy_items("tag")
    assert total_tags == 1
    assert tags[0]["name"] == "Science Fiction"

    # Delete rules and re-apply locally -> cleanly restores original upstream tags!
    await db.delete_metadata_rule(r1["id"])
    await db.delete_metadata_rule(r2["id"])
    await svc.apply_all_rules(writeback=False)

    tags_restored, total_restored = await db.get_taxonomy_items("tag")
    assert total_restored == 2
    assert {t["name"] for t in tags_restored} == {"Sci-Fi", "trash-tag"}


@pytest.mark.asyncio
async def test_sync_integration_proxy_only_vs_grimmory_writeback_and_age_rating_api(tmp_path, monkeypatch):
    db_file = tmp_path / "sync_rules.db"
    db = Database(str(db_file))
    await db.connect()

    # Create user-ordered rules: age rating before removal of '18+'
    await db.create_metadata_rule({
        "name": "Rate 18+",
        "position": 0,
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "18+",
        "action": "set_age_rating",
        "age_rating": 18,
        "age_rating_mode": "max",
    })
    await db.create_metadata_rule({
        "name": "Strip 18+ tag",
        "position": 1,
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "18+",
        "action": "remove",
    })
    await db.create_metadata_rule({
        "name": "Mood dark -> tag Dark",
        "position": 2,
        "source_field": "mood",
        "match_type": "case_insensitive",
        "match_pattern": "dark",
        "action": "copy_to",
        "target_field": "tag",
        "target_value": "Dark",
    })

    remote_books = [
        {
            "id": 501,
            "libraryId": 1,
            "addedOn": "2026-01-01T00:00:00Z",
            "primaryFile": {"bookType": "CBZ", "fileName": "berserk-1.cbz", "fileSizeKb": 1024},
            "metadata": {
                "title": "Berserk Vol 1",
                "seriesName": "Berserk",
                "seriesNumber": 1,
                "pageCount": 200,
                "authors": [{"name": "Kentaro Miura", "role": "writer"}],
                "tags": ["18+", "Seinen"],
                "genres": ["Action"],
                "moods": ["dark"],
            },
        }
    ]

    writeback_calls = []

    async def fake_get_libraries():
        return [{"id": 1, "name": "Comics", "paths": [{"path": "/comics"}]}]

    async def fake_get_library_books(lib_id):
        return [json.loads(json.dumps(b)) for b in remote_books]

    async def fake_update_book_metadata(book_id, metadata, token=None, clear_flags=None):
        writeback_calls.append({"book_id": book_id, "metadata": metadata, "clear_flags": clear_flags})
        return {"id": book_id, "metadata": metadata}

    monkeypatch.setattr(grimmory_client, "get_libraries", fake_get_libraries)
    monkeypatch.setattr(grimmory_client, "get_library_books", fake_get_library_books)
    monkeypatch.setattr(grimmory_client, "update_book_metadata", fake_update_book_metadata)
    monkeypatch.setattr(settings, "metadata_rules_enabled", True)
    monkeypatch.setattr(settings, "metadata_rules_writeback_enabled", False)

    rule_svc = MetadataRuleService(db)
    sync_svc = SyncService(db, PageCalculator(db), metadata_rule_service=rule_svc)

    # 1. Proxy-side only sync: zero writebacks to Grimmory
    await sync_svc.sync_all_metadata()
    assert len(writeback_calls) == 0

    series_list, total = await db.get_series_list(age_ratings=[18])
    assert total == 1
    assert series_list[0]["name"] == "Berserk"
    assert series_list[0]["age_rating"] == 18

    ratings = await db.get_all_age_ratings()
    assert ratings == [18]

    tags_list, _ = await db.get_taxonomy_items("tag")
    assert {t["name"] for t in tags_list} == {"Seinen", "Dark"}

    # 2. Enable writeback and run apply_all_rules(writeback=True)
    await rule_svc.apply_all_rules(writeback=True)
    assert len(writeback_calls) == 1
    assert writeback_calls[0]["book_id"] == 501
    assert writeback_calls[0]["metadata"]["tags"] == ["Seinen", "Dark"]


@pytest.mark.asyncio
async def test_admin_metadata_api_and_komga_age_rating_endpoints(monkeypatch):
    await app_db.connect()
    AuthService.cache_session(_admin_session())
    AuthService.cache_session(_user_session())
    admin_headers = {"Authorization": "Bearer tok_meta_admin"}
    user_headers = {"Authorization": "Bearer tok_meta_user"}

    lib_id = 777
    await app_db.upsert_libraries([{"id": lib_id, "name": "Rule Test Lib", "paths": []}])
    await app_db.upsert_series_batch([{
        "id": "777-test-series",
        "library_id": lib_id,
        "name": "Rule Test Series",
        "slug": "test-series",
        "books_count": 1,
        "raw_json": json.dumps({"name": "Rule Test Series", "tags": ["adult"], "genres": ["Drama"]}),
    }])
    await app_db.upsert_books_batch([{
        "id": 77701,
        "series_id": "777-test-series",
        "library_id": lib_id,
        "name": "Rule Test Book",
        "number": 1.0,
        "page_count": 50,
        "raw_json": json.dumps({
            "id": 77701,
            "metadata": {
                "title": "Rule Test Book",
                "authors": ["Test Author"],
                "tags": ["adult"],
                "genres": ["Drama"],
                "moods": ["somber"],
            },
        }),
    }])
    await app_db.rebuild_taxonomy_tables(from_books_raw=False)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Security checks
        anon = await client.get("/admin/api/metadata/rules")
        assert anon.status_code == 401
        assert "www-authenticate" not in anon.headers
        non_admin = await client.get("/admin/api/metadata/rules", headers=user_headers)
        assert non_admin.status_code == 403

        # HTML page renders for admin
        page_res = await client.get("/metadata", headers={"Cookie": "admin_session=tok_meta_admin"})
        assert page_res.status_code == 200
        assert "Taxonomy &amp; Metadata Rules" in page_res.text

        # Invalid regex rejected with 400
        bad_res = await client.post(
            "/admin/api/metadata/rules",
            headers=admin_headers,
            json={"source_field": "tag", "match_type": "regex", "match_pattern": "(unclosed", "action": "remove"},
        )
        assert bad_res.status_code == 400

        # Create two rules and verify reorder changes evaluation outcome
        r_rate = await client.post(
            "/admin/api/metadata/rules",
            headers=admin_headers,
            json={
                "name": "Adult -> 18+",
                "source_field": "tag",
                "match_type": "case_insensitive",
                "match_pattern": "adult",
                "action": "set_age_rating",
                "age_rating": 18,
            },
        )
        assert r_rate.status_code == 201
        r_rate_id = r_rate.json()["rule"]["id"]

        r_rm = await client.post(
            "/admin/api/metadata/rules",
            headers=admin_headers,
            json={
                "name": "Remove adult tag",
                "source_field": "tag",
                "match_type": "case_insensitive",
                "match_pattern": "adult",
                "action": "remove",
            },
        )
        assert r_rm.status_code == 201
        r_rm_id = r_rm.json()["rule"]["id"]

        # Preview dry run
        prev = await client.post("/admin/api/metadata/rules/preview", headers=admin_headers, json={"limit": 10})
        assert prev.status_code == 200
        assert prev.json()["affected_books"] >= 1

        # Apply sync locally (proxy-only)
        app_res = await client.post(
            "/admin/api/metadata/rules/apply",
            headers=admin_headers,
            json={"writeback": False, "sync": True},
        )
        assert app_res.status_code == 200
        assert app_res.json()["mode"] == "local"

        # Komga age-rating endpoints and series filter now return 18!
        ar_v1 = await client.get(f"/api/v1/age-ratings?library_id={lib_id}", headers=admin_headers)
        assert ar_v1.status_code == 200
        assert "18" in ar_v1.json()

        ar_v2 = await client.get(f"/api/v2/age-ratings?library_id={lib_id}", headers=admin_headers)
        assert ar_v2.status_code == 200
        assert 18 in ar_v2.json()["content"]

        s_filter = await client.post(
            "/api/v1/series/list",
            headers=admin_headers,
            json={"condition": {"allOf": [{"libraryId": {"operator": "is", "value": str(lib_id)}}, {"ageRating": {"operator": "is", "value": 18}}]}},
        )
        assert s_filter.status_code == 200
        assert any(s["id"] == "777-test-series" for s in s_filter.json()["content"])

        # Reorder: put remove BEFORE rate, re-apply -> age_rating cleared on 777-test-series
        reord = await client.post(
            "/admin/api/metadata/rules/reorder",
            headers=admin_headers,
            json={"rule_ids": [r_rm_id, r_rate_id]},
        )
        assert reord.status_code == 200
        ordered_ids = [r["id"] for r in reord.json()["rules"]]
        assert ordered_ids.index(r_rm_id) < ordered_ids.index(r_rate_id)

        await client.post(
            "/admin/api/metadata/rules/apply",
            headers=admin_headers,
            json={"writeback": False, "sync": True},
        )
        s_after = await client.get("/api/v1/series/777-test-series", headers=admin_headers)
        assert s_after.status_code == 200
        assert s_after.json()["metadata"]["ageRating"] is None

        # Writeback guard when writeback disabled and confirm_writeback=False
        monkeypatch.setattr(settings, "metadata_rules_writeback_enabled", False)
        blocked_wb = await client.post(
            "/admin/api/metadata/rules/apply",
            headers=admin_headers,
            json={"writeback": True, "confirm_writeback": False},
        )
        assert blocked_wb.status_code == 400

        # Taxonomy endpoint returns mood
        tax_moods = await client.get(f"/admin/api/metadata/taxonomy?kind=mood&library_id={lib_id}", headers=admin_headers)
        assert tax_moods.status_code == 200
        assert any(m["name"] == "somber" for m in tax_moods.json()["items"])

        # Cleanup created rules
        await client.delete(f"/admin/api/metadata/rules/{r_rate_id}", headers=admin_headers)
        await client.delete(f"/admin/api/metadata/rules/{r_rm_id}", headers=admin_headers)


def test_metadata_ui_xss_safety():
    """Ensure metadata.html and metadata.js do not use inline onclick string interpolation."""
    root = Path(__file__).resolve().parent.parent
    for rel in ("app/templates/metadata.html", "app/static/metadata.js"):
        txt = (root / rel).read_text(encoding="utf-8")
        assert "onclick=" not in txt, rel


def test_description_line_removal_rewrite_and_ordering():
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "description",
            "match_type": "contains",
            "match_pattern": "Source:",
            "action": "move_to",
            "target_field": "tag",
        })
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "x",
            "action": "copy_to",
            "target_field": "description",
        })

    raw_book = {
        "id": 200,
        "metadata": {
            "title": "Sample Manga",
            "description": (
                "An epic adventure begins.\r\n\r\n\r\n"
                "Warning: Contains mature themes (18+)\r\n"
                "Source: MangaUpdates\r\n"
                "  [Scanlated by ExampleGroup]  \r\n"
                "Status: Ongoing"
            ),
        },
    }

    rules_rate_then_remove = [
        {"id": 1, "enabled": True, "source_field": "description", "match_type": "contains", "match_pattern": "18+", "action": "set_age_rating", "age_rating": 18},
        {"id": 2, "enabled": True, "source_field": "description", "match_type": "contains", "match_pattern": "18+", "action": "remove"},
        {"id": 3, "enabled": True, "source_field": "description", "match_type": "contains", "match_pattern": "Source:", "action": "remove"},
        {"id": 4, "enabled": True, "source_field": "description", "match_type": "regex", "match_pattern": r"^\s*\[Scanlated by .*\]\s*$", "action": "remove"},
        {"id": 5, "enabled": True, "source_field": "description", "match_type": "regex", "match_pattern": r"^Status:\s*(.+)$", "action": "alias", "target_value": r"Publication: \1"},
    ]

    res = evaluate_book_rules(raw_book, library_id=1, rules=rules_rate_then_remove)
    assert res["changed"] is True
    assert res["after"]["age_rating"] == 18
    assert res["after"]["description"] == "An epic adventure begins.\n\nPublication: Ongoing"
    assert res["writeback_metadata"] == {
        "description": "An epic adventure begins.<br/><br/>Publication: Ongoing",
        "ageRating": 18,
    }
    assert res["writeback_clear_flags"] == {}

    from app.services.metadata_rules import format_description_for_grimmory
    assert format_description_for_grimmory("Line 1\nLine 2") == "Line 1<br/><br/>Line 2"
    assert format_description_for_grimmory("Para 1\n\nPara 2") == "Para 1<br/><br/>Para 2"
    assert format_description_for_grimmory("Win 1\r\nWin 2") == "Win 1<br/><br/>Win 2"
    assert format_description_for_grimmory("A<br/>\nB") == "A<br/><br/>B"
    assert format_description_for_grimmory("Already<br/><br/>Formatted") == "Already<br/><br/>Formatted"

    # Reversed order (remove before set_age_rating) -> line removed, age rating not set
    res_rev = evaluate_book_rules(raw_book, library_id=1, rules=[rules_rate_then_remove[1], rules_rate_then_remove[0]])
    assert res_rev["after"]["age_rating"] is None
    assert "Warning:" not in res_rev["after"]["description"]

    # Emptying description triggers clearFlags.description = True
    single_line_book = {"id": 201, "metadata": {"description": "Source: Only Line"}}
    res_empty = evaluate_book_rules(
        single_line_book,
        library_id=1,
        rules=[{"id": 10, "enabled": True, "source_field": "description", "match_type": "exact", "match_pattern": "Source: Only Line", "action": "remove"}],
    )
    assert res_empty["after"]["description"] == ""
    assert res_empty["writeback_metadata"] == {"description": ""}
    assert res_empty["writeback_clear_flags"] == {"description": True}


@pytest.mark.asyncio
async def test_description_rules_series_summary_reapply_reversibility_and_writeback(tmp_path, monkeypatch):
    db_file = tmp_path / "desc_rules.db"
    db = Database(str(db_file))
    await db.connect()

    await db.upsert_libraries([{"id": 1, "name": "Novels", "paths": []}])
    await db.upsert_series_batch([{
        "id": "1-novel",
        "library_id": 1,
        "name": "Test Novel",
        "slug": "test-novel",
        "books_count": 1,
        "raw_json": json.dumps({"name": "Test Novel", "summary": "Line 1\nTrash Footer"}),
    }])
    await db.upsert_books_batch([{
        "id": 901,
        "series_id": "1-novel",
        "library_id": 1,
        "name": "Test Novel Vol. 1",
        "number": 1.0,
        "page_count": 100,
        "raw_json": json.dumps({
            "id": 901,
            "metadata": {
                "title": "Test Novel Vol. 1",
                "description": "Line 1\nTrash Footer",
            },
        }),
    }])

    rule = await db.create_metadata_rule({
        "name": "Remove Trash Footer",
        "source_field": "description",
        "match_type": "case_insensitive",
        "match_pattern": "trash footer",
        "action": "remove",
    })

    writeback_calls = []

    async def fake_update_book_metadata(book_id, metadata, token=None, clear_flags=None):
        writeback_calls.append({"book_id": book_id, "metadata": metadata, "clear_flags": clear_flags})
        return {"id": book_id, "metadata": metadata}

    monkeypatch.setattr(grimmory_client, "update_book_metadata", fake_update_book_metadata)

    svc = MetadataRuleService(db)

    # 1. Proxy-side only apply: updates book & series summary locally, no Grimmory call
    await svc.apply_all_rules(writeback=False)
    assert len(writeback_calls) == 0
    s_row = await db.get_series_by_id("1-novel")
    assert json.loads(s_row["raw_json"])["summary"] == "Line 1"

    # 2. Delete rule & re-apply locally: restores original upstream description
    await db.delete_metadata_rule(rule["id"])
    await svc.apply_all_rules(writeback=False)
    s_restored = await db.get_series_by_id("1-novel")
    assert json.loads(s_restored["raw_json"])["summary"] == "Line 1\nTrash Footer"

    # 3. Re-create rule & apply with writeback=True: pushes description to Grimmory
    await db.create_metadata_rule({
        "name": "Remove Trash Footer",
        "source_field": "description",
        "match_type": "contains",
        "match_pattern": "Trash Footer",
        "action": "remove",
    })
    await svc.apply_all_rules(writeback=True)
    assert len(writeback_calls) == 1
    assert writeback_calls[0]["book_id"] == 901
    assert writeback_calls[0]["metadata"] == {"description": "Line 1"}


@pytest.mark.asyncio
async def test_grimmory_categories_map_to_genres_and_writeback_categories_and_age_rating(tmp_path, monkeypatch):
    db_file = tmp_path / "categories_upgrade.db"
    # Create an existing v1.14.0 database that already had taxonomy_tables_backfilled_v1
    # where upstream Grimmory `metadata.categories` were misclassified as tags and genres were empty.
    conn = sqlite3.connect(str(db_file))
    conn.executescript("""
        CREATE TABLE libraries (id INTEGER PRIMARY KEY, name TEXT NOT NULL, root TEXT, organization_mode TEXT, raw_json TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE series (id TEXT PRIMARY KEY, library_id INTEGER NOT NULL, name TEXT NOT NULL, slug TEXT NOT NULL, sort_title TEXT, books_count INTEGER DEFAULT 0, created TEXT, last_modified TEXT, release_date TEXT, age_rating INTEGER, raw_json TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE books (id INTEGER PRIMARY KEY, series_id TEXT NOT NULL, library_id INTEGER NOT NULL, name TEXT NOT NULL, number REAL DEFAULT 1.0, book_type TEXT, file_path TEXT, file_size_kb INTEGER DEFAULT 0, page_count INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0, released TEXT, koreader_hash TEXT, created TEXT, last_modified TEXT, release_date TEXT, age_rating INTEGER, upstream_raw_json TEXT, raw_json TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE sync_state (key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE tags (library_id INTEGER NOT NULL DEFAULT 1, name TEXT NOT NULL, count INTEGER DEFAULT 1, PRIMARY KEY (library_id, name));
        CREATE TABLE genres (library_id INTEGER NOT NULL DEFAULT 1, name TEXT NOT NULL, count INTEGER DEFAULT 1, PRIMARY KEY (library_id, name));
        CREATE TABLE book_tags (book_id INTEGER NOT NULL, library_id INTEGER NOT NULL, name TEXT NOT NULL, PRIMARY KEY (book_id, name));
        CREATE TABLE book_genres (book_id INTEGER NOT NULL, library_id INTEGER NOT NULL, name TEXT NOT NULL, PRIMARY KEY (book_id, name));
    """)
    conn.execute("INSERT INTO libraries (id, name) VALUES (1, 'Books')")
    conn.execute("INSERT INTO sync_state (key, value) VALUES ('taxonomy_tables_backfilled_v1', 'true')")
    conn.execute(
        "INSERT INTO series (id, library_id, name, slug, books_count, raw_json) VALUES ('1-cat', 1, 'Cat Series', 'cat-series', 1, ?)",
        (json.dumps({"name": "Cat Series", "genres": [], "tags": ["Sci-Fi", "MustRead"]}),),
    )
    grimmory_book = {
        "id": 401,
        "metadata": {
            "title": "Dune",
            "authors": ["Frank Herbert"],
            "categories": ["Sci-Fi", "Fantasy"],
            "tags": ["MustRead"],
            "moods": ["epic"],
        },
    }
    conn.execute(
        "INSERT INTO books (id, series_id, library_id, name, raw_json) VALUES (401, '1-cat', 1, 'Dune', ?)",
        (json.dumps(grimmory_book),),
    )
    conn.execute("INSERT INTO book_tags (book_id, library_id, name) VALUES (401, 1, 'Sci-Fi'), (401, 1, 'MustRead')")
    conn.execute("INSERT INTO tags (library_id, name, count) VALUES (1, 'Sci-Fi', 1), (1, 'MustRead', 1)")
    conn.commit()
    conn.close()

    # Connecting triggers taxonomy_tables_backfilled_v2 automatically
    db = Database(str(db_file))
    await db.connect()

    genres, total_g = await db.get_taxonomy_items("genre")
    assert total_g == 2
    assert {g["name"] for g in genres} == {"Sci-Fi", "Fantasy"}

    tags, total_t = await db.get_taxonomy_items("tag")
    assert total_t == 1
    assert [t["name"] for t in tags] == ["MustRead"]

    all_genres = await db.get_all_genres()
    assert set(all_genres) == {"Fantasy", "Sci-Fi"}

    books_by_genre, total_bg = await db.get_books_list(genres=["Sci-Fi"])
    assert total_bg == 1
    assert books_by_genre[0]["id"] == 401

    s_row = await db.get_series_by_id("1-cat")
    s_json = json.loads(s_row["raw_json"])
    assert set(s_json["genres"]) == {"Sci-Fi", "Fantasy"}
    assert s_json["tags"] == ["MustRead"]

    # Genre alias + ageRating rules write back `categories` and `ageRating` to Grimmory
    await db.create_metadata_rule({
        "name": "Alias Sci-Fi Genre",
        "source_field": "genre",
        "match_type": "case_insensitive",
        "match_pattern": "sci-fi",
        "action": "alias",
        "target_value": "Science Fiction",
    })
    await db.create_metadata_rule({
        "name": "MustRead -> 16+",
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "mustread",
        "action": "set_age_rating",
        "age_rating": 16,
    })

    writeback_calls = []

    async def fake_update_book_metadata(book_id, metadata, token=None, clear_flags=None):
        writeback_calls.append({"book_id": book_id, "metadata": metadata, "clear_flags": clear_flags})
        return {"id": book_id, "metadata": metadata}

    monkeypatch.setattr(grimmory_client, "update_book_metadata", fake_update_book_metadata)
    svc = MetadataRuleService(db)
    await svc.apply_all_rules(writeback=True)

    assert len(writeback_calls) == 1
    assert writeback_calls[0]["book_id"] == 401
    assert writeback_calls[0]["metadata"] == {
        "categories": ["Science Fiction", "Fantasy"],
        "ageRating": 16,
    }
    assert writeback_calls[0]["clear_flags"] is None

    # Removing all genres sets categories=[] and clearFlags.categories=True
    empty_res = evaluate_book_rules(
        {"id": 402, "metadata": {"categories": ["TempGenre"]}},
        library_id=1,
        rules=[{"id": 99, "enabled": True, "source_field": "genre", "match_type": "exact", "match_pattern": "TempGenre", "action": "remove"}],
    )
    assert empty_res["after"]["genres"] == []
    assert empty_res["writeback_metadata"] == {"categories": []}
    assert empty_res["writeback_clear_flags"] == {"categories": True}


def test_remove_author_names_from_tags_book_authors_and_variants():
    # Dynamic author match types cannot target source_field='author'
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "author",
            "match_type": "matches_book_authors",
            "action": "remove",
        })
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "author",
            "match_type": "matches_any_author",
            "action": "remove",
        })

    # match_pattern can be omitted for dynamic author match types
    valid_rule = validate_rule_payload({
        "name": "Strip author tags",
        "source_field": "tag",
        "match_type": "matches_book_authors",
        "action": "remove",
    })
    assert valid_rule["match_pattern"] == "*"

    raw_book = {
        "id": 801,
        "metadata": {
            "title": "Author Tag Test",
            "authors": [
                {"name": "Oda, Eiichiro", "role": "writer"},
                {"name": "Takeshi Maekawa", "role": "assistant"},
            ],
            "tags": [
                "Eiichiro Oda",
                "oda, eiichiro",
                "author: Eiichiro Oda",
                "artist: Takeshi Maekawa",
                "by: Maekawa, Takeshi",
                "Pirates",
                "Shonen",
            ],
        },
    }

    # Also verify running after an earlier author-alias rule works against both pre- and post-alias names
    rules = [
        {
            "id": 1,
            "enabled": True,
            "source_field": "author",
            "match_type": "case_insensitive",
            "match_pattern": "Oda, Eiichiro",
            "action": "alias",
            "target_value": "Eiichiro Oda",
        },
        {
            "id": 2,
            "enabled": True,
            "source_field": "tag",
            "match_type": "matches_book_authors",
            "match_pattern": "*",
            "action": "remove",
        },
    ]
    res = evaluate_book_rules(raw_book, library_id=1, rules=rules)
    assert res["after"]["authors"] == [
        {"name": "Eiichiro Oda", "role": "writer"},
        {"name": "Takeshi Maekawa", "role": "assistant"},
    ]
    assert res["after"]["tags"] == ["Pirates", "Shonen"]


@pytest.mark.asyncio
async def test_remove_author_names_from_tags_catalog_wide_and_writeback(tmp_path, monkeypatch):
    db_file = tmp_path / "author_tags.db"
    db = Database(str(db_file))
    await db.connect()

    # Create catalog-wide rule scoped to library 1
    rule = await db.create_metadata_rule({
        "name": "Strip Any Catalog Author From Tags",
        "source_field": "tag",
        "match_type": "matches_any_author",
        "match_pattern": "*",
        "action": "remove",
        "library_id": 1,
    })
    assert rule["match_type"] == "matches_any_author"

    remote_books = [
        {
            "id": 910,
            "libraryId": 1,
            "addedOn": "2026-01-01T00:00:00Z",
            "primaryFile": {"bookType": "CBZ", "fileName": "a.cbz", "fileSizeKb": 100},
            "metadata": {
                "title": "Book A",
                "seriesName": "Series A",
                "pageCount": 50,
                "authors": [{"name": "Kentaro Miura", "role": "writer"}],
                "tags": ["Dark Fantasy"],
            },
        },
        {
            "id": 911,
            "libraryId": 1,
            "addedOn": "2026-01-01T00:00:00Z",
            "primaryFile": {"bookType": "CBZ", "fileName": "b.cbz", "fileSizeKb": 100},
            "metadata": {
                "title": "Book B",
                "seriesName": "Series B",
                "pageCount": 50,
                "authors": [{"name": "Naoki Urasawa", "role": "writer"}],
                # Includes Book A's author as a tag + own author with prefix + valid tag
                "tags": ["Kentaro Miura", "author: Naoki Urasawa", "Mystery"],
            },
        },
        {
            "id": 912,
            "libraryId": 2,
            "addedOn": "2026-01-01T00:00:00Z",
            "primaryFile": {"bookType": "CBZ", "fileName": "c.cbz", "fileSizeKb": 100},
            "metadata": {
                "title": "Book C (Lib 2)",
                "seriesName": "Series C",
                "pageCount": 50,
                "authors": [{"name": "Other Author", "role": "writer"}],
                # Should NOT be touched because rule library_id=1
                "tags": ["Kentaro Miura", "Sci-Fi"],
            },
        },
    ]

    writeback_calls = []

    async def fake_get_libraries():
        return [
            {"id": 1, "name": "Lib 1", "paths": [{"path": "/lib1"}]},
            {"id": 2, "name": "Lib 2", "paths": [{"path": "/lib2"}]},
        ]

    async def fake_get_library_books(lib_id):
        return [json.loads(json.dumps(b)) for b in remote_books if b["libraryId"] == lib_id]

    async def fake_update_book_metadata(book_id, metadata, token=None, clear_flags=None):
        writeback_calls.append({"book_id": book_id, "metadata": metadata, "clear_flags": clear_flags})
        return {"id": book_id, "metadata": metadata}

    monkeypatch.setattr(grimmory_client, "get_libraries", fake_get_libraries)
    monkeypatch.setattr(grimmory_client, "get_library_books", fake_get_library_books)
    monkeypatch.setattr(grimmory_client, "update_book_metadata", fake_update_book_metadata)
    monkeypatch.setattr(settings, "metadata_rules_enabled", True)
    monkeypatch.setattr(settings, "metadata_rules_writeback_enabled", False)

    rule_svc = MetadataRuleService(db)
    sync_svc = SyncService(db, PageCalculator(db), metadata_rule_service=rule_svc)

    # Proxy-only sync strips Book A's & Book B's authors from Book B's tags, leaves Lib 2 untouched
    await sync_svc.sync_all_metadata()
    assert len(writeback_calls) == 0

    b911 = await db.get_book_by_id(911)
    assert json.loads(b911["raw_json"])["metadata"]["tags"] == ["Mystery"]
    b912 = await db.get_book_by_id(912)
    assert json.loads(b912["raw_json"])["metadata"]["tags"] == ["Kentaro Miura", "Sci-Fi"]

    # Dry-run preview and writeback push cleaned tags to Grimmory for Book 911
    prev = await rule_svc.preview_rules()
    assert prev["affected_books"] == 1
    assert prev["sample_diffs"][0]["book_id"] == 911

    await rule_svc.apply_all_rules(writeback=True)
    assert len(writeback_calls) == 1
    assert writeback_calls[0]["book_id"] == 911
    assert writeback_calls[0]["metadata"] == {"tags": ["Mystery"]}

    # Admin API accepts matches_book_authors without match_pattern
    await app_db.connect()
    AuthService.cache_session(_admin_session())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/admin/api/metadata/rules",
            headers={"Authorization": "Bearer tok_meta_admin"},
            json={
                "name": "API Strip Author Tags",
                "source_field": "tag",
                "match_type": "matches_book_authors",
                "action": "remove",
            },
        )
        assert res.status_code == 201
        created = res.json()["rule"]
        assert created["match_pattern"] == "*"
        await client.delete(
            f"/admin/api/metadata/rules/{created['id']}",
            headers={"Authorization": "Bearer tok_meta_admin"},
        )


def test_content_rating_validation_evaluation_and_modes():
    # Missing both age_rating and content_rating fails for set_age_rating
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "x",
            "action": "set_age_rating",
        })

    # Invalid content_rating value raises ValueError
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "x",
            "action": "set_age_rating",
            "content_rating": "R18",
        })

    # Content-only rule normalizes enum to uppercase
    content_only = validate_rule_payload({
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "mature",
        "action": "set_age_rating",
        "content_rating": " mature ",
    })
    assert content_only["age_rating"] is None
    assert content_only["content_rating"] == "MATURE"

    # Combined age + content rule validates cleanly
    both = validate_rule_payload({
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "nsfw",
        "action": "set_age_rating",
        "age_rating": 18,
        "content_rating": "explicit",
        "age_rating_mode": "max",
    })
    assert both["age_rating"] == 18
    assert both["content_rating"] == "EXPLICIT"

    raw_book = {
        "id": 500,
        "metadata": {
            "title": "Content Rating Book",
            "tags": ["teen", "explicit", "family"],
        },
    }

    # Mode 'max' preserves highest rank (EXPLICIT > TEEN > EVERYONE)
    rules_max = [
        {
            "id": 1,
            "enabled": True,
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "explicit",
            "action": "set_age_rating",
            "age_rating": 18,
            "content_rating": "EXPLICIT",
            "age_rating_mode": "max",
        },
        {
            "id": 2,
            "enabled": True,
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "teen",
            "action": "set_age_rating",
            "age_rating": 13,
            "content_rating": "TEEN",
            "age_rating_mode": "max",
        },
    ]
    res_max = evaluate_book_rules(raw_book, library_id=1, rules=rules_max)
    assert res_max["after"]["age_rating"] == 18
    assert res_max["after"]["content_rating"] == "EXPLICIT"
    assert res_max["transformed_raw"]["metadata"]["contentRating"] == "EXPLICIT"
    assert res_max["writeback_metadata"] == {"ageRating": 18, "contentRating": "EXPLICIT"}

    # Mode 'overwrite' replaces with later rule's contentRating and preserves/overwrites age_rating
    rules_overwrite = [
        rules_max[0],
        {
            "id": 3,
            "enabled": True,
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "family",
            "action": "set_age_rating",
            "content_rating": "EVERYONE",
            "age_rating_mode": "overwrite",
        },
    ]
    res_ov = evaluate_book_rules(raw_book, library_id=1, rules=rules_overwrite)
    assert res_ov["after"]["content_rating"] == "EVERYONE"
    assert res_ov["after"]["age_rating"] == 18

    # Clearing contentRating vs no-change
    res_unchanged = evaluate_book_rules(
        {"id": 501, "metadata": {"title": "PreRated", "ageRating": 16, "contentRating": "MATURE", "tags": ["plain"]}},
        library_id=1,
        rules=[],
    )
    assert res_unchanged["after"]["content_rating"] == "MATURE"
    assert res_unchanged["changed"] is False
    assert res_unchanged["writeback_metadata"] == {}
    assert res_unchanged["writeback_clear_flags"] == {}


@pytest.mark.asyncio
async def test_content_rating_db_migration_sync_series_aggregation_and_writeback(tmp_path, monkeypatch):
    # Create a legacy metadata_rules table without content_rating column to test migration
    db_file = tmp_path / "legacy_content_rating.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        CREATE TABLE metadata_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            position INTEGER NOT NULL DEFAULT 0,
            source_field TEXT NOT NULL,
            match_type TEXT NOT NULL DEFAULT 'case_insensitive',
            match_pattern TEXT NOT NULL,
            action TEXT NOT NULL,
            target_field TEXT,
            target_value TEXT,
            age_rating INTEGER,
            age_rating_mode TEXT NOT NULL DEFAULT 'max',
            library_id INTEGER,
            stop_on_match INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.commit()
    conn.close()

    db = Database(str(db_file))
    await db.connect()

    # Migration should allow storing both combined and content-only rules
    r1 = await db.create_metadata_rule({
        "name": "Explicit Tag -> 18+ / EXPLICIT",
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "nsfw",
        "action": "set_age_rating",
        "age_rating": 18,
        "content_rating": "EXPLICIT",
    })
    assert r1["content_rating"] == "EXPLICIT"

    r2 = await db.create_metadata_rule({
        "name": "Teen Tag -> TEEN",
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "teen",
        "action": "set_age_rating",
        "content_rating": "TEEN",
    })
    assert r2["content_rating"] == "TEEN"
    assert r2["age_rating"] is None

    updated_r2 = await db.update_metadata_rule(r2["id"], {"content_rating": "MATURE"})
    assert updated_r2["content_rating"] == "MATURE"

    remote_books = [
        {
            "id": 950,
            "libraryId": 1,
            "addedOn": "2026-01-01T00:00:00Z",
            "primaryFile": {"bookType": "CBZ", "fileName": "vol1.cbz", "fileSizeKb": 100},
            "metadata": {
                "title": "Vol 1",
                "seriesName": "Rated Series",
                "seriesNumber": 1,
                "pageCount": 40,
                "tags": ["teen"],
            },
        },
        {
            "id": 951,
            "libraryId": 1,
            "addedOn": "2026-01-01T00:00:00Z",
            "primaryFile": {"bookType": "CBZ", "fileName": "vol2.cbz", "fileSizeKb": 100},
            "metadata": {
                "title": "Vol 2",
                "seriesName": "Rated Series",
                "seriesNumber": 2,
                "pageCount": 40,
                "tags": ["nsfw"],
            },
        },
    ]
    writeback_calls = []

    async def fake_get_libraries():
        return [{"id": 1, "name": "Lib 1", "paths": [{"path": "/lib1"}]}]

    async def fake_get_library_books(lib_id):
        return [json.loads(json.dumps(b)) for b in remote_books]

    async def fake_update_book_metadata(book_id, metadata, token=None, clear_flags=None):
        writeback_calls.append({"book_id": book_id, "metadata": metadata, "clear_flags": clear_flags})
        return {"id": book_id, "metadata": metadata}

    monkeypatch.setattr(grimmory_client, "get_libraries", fake_get_libraries)
    monkeypatch.setattr(grimmory_client, "get_library_books", fake_get_library_books)
    monkeypatch.setattr(grimmory_client, "update_book_metadata", fake_update_book_metadata)
    monkeypatch.setattr(settings, "metadata_rules_enabled", True)
    monkeypatch.setattr(settings, "metadata_rules_writeback_enabled", False)

    rule_svc = MetadataRuleService(db)
    sync_svc = SyncService(db, PageCalculator(db), metadata_rule_service=rule_svc)
    await sync_svc.sync_all_metadata()
    assert len(writeback_calls) == 0

    # Check both books and series aggregation after proxy-only sync
    b950 = await db.get_book_by_id(950)
    b951 = await db.get_book_by_id(951)
    assert json.loads(b950["raw_json"])["metadata"]["contentRating"] == "MATURE"
    assert json.loads(b951["raw_json"])["metadata"]["ageRating"] == 18
    assert json.loads(b951["raw_json"])["metadata"]["contentRating"] == "EXPLICIT"

    series_list, _ = await db.get_series_list(library_id=1)
    assert len(series_list) == 1
    s_raw = json.loads(series_list[0]["raw_json"])
    assert s_raw["ageRating"] == 18
    assert s_raw["contentRating"] == "EXPLICIT"

    # Preview reports content_rating diffs against upstream_raw_json
    prev = await rule_svc.preview_rules()
    assert prev["affected_books"] == 2
    diff_by_id = {d["book_id"]: d for d in prev["sample_diffs"]}
    assert diff_by_id[950]["after"]["content_rating"] == "MATURE"
    assert diff_by_id[951]["after"]["content_rating"] == "EXPLICIT"
    assert diff_by_id[951]["after"]["age_rating"] == 18

    # Apply with writeback pushes both MATURE (book 950) and EXPLICIT + ageRating=18 (book 951)
    await rule_svc.apply_all_rules(writeback=True)
    wb_by_id = {c["book_id"]: c["metadata"] for c in writeback_calls}
    assert wb_by_id[950] == {"contentRating": "MATURE"}
    assert wb_by_id[951] == {"ageRating": 18, "contentRating": "EXPLICIT"}

    series_after, _ = await db.get_series_list(library_id=1)
    assert json.loads(series_after[0]["raw_json"])["contentRating"] == "EXPLICIT"

    await app_db.connect()
    AuthService.cache_session(_admin_session())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(
            "/admin/api/metadata/rules",
            headers={"Authorization": "Bearer tok_meta_admin"},
            json={
                "name": "API Content Rating",
                "source_field": "genre",
                "match_type": "case_insensitive",
                "match_pattern": "ecchi",
                "action": "set_age_rating",
                "content_rating": "ADULT",
                "age_rating_mode": "max",
            },
        )
        assert res.status_code == 201
        created = res.json()["rule"]
        assert created["content_rating"] == "ADULT"
        assert created["age_rating"] is None
        await client.delete(
            f"/admin/api/metadata/rules/{created['id']}",
            headers={"Authorization": "Bearer tok_meta_admin"},
        )


@pytest.mark.asyncio
async def test_publisher_rules_alias_remove_move_rating_and_writeback(tmp_path, monkeypatch):
    from app.services.metadata_rules import merge_writeback_into_upstream

    # Validate publisher as source_field and target_field
    pub_alias_rule = validate_rule_payload({
        "source_field": "publisher",
        "match_type": "case_insensitive",
        "match_pattern": "viz media llc",
        "action": "alias",
        "target_value": "VIZ Media",
    })
    assert pub_alias_rule["source_field"] == "publisher"

    raw_book = {
        "id": 960,
        "metadata": {
            "title": "Publisher Test Book",
            "publisher": "Viz Media LLC",
            "tags": ["imprint: Shonen Jump"],
        },
    }
    rules = [
        {**pub_alias_rule, "id": 1},
        {
            "id": 2,
            "enabled": True,
            "source_field": "publisher",
            "match_type": "exact",
            "match_pattern": "VIZ Media",
            "action": "copy_to",
            "target_field": "tag",
        },
        {
            "id": 3,
            "enabled": True,
            "source_field": "publisher",
            "match_type": "exact",
            "match_pattern": "VIZ Media",
            "action": "set_age_rating",
            "age_rating": 13,
            "content_rating": "TEEN",
        },
        {
            "id": 4,
            "enabled": True,
            "source_field": "tag",
            "match_type": "regex",
            "match_pattern": r"^imprint:\s*(.+)$",
            "action": "move_to",
            "target_field": "publisher",
            "target_value": r"\1",
        },
    ]
    res = evaluate_book_rules(raw_book, library_id=1, rules=rules)
    assert res["before"]["publisher"] == "Viz Media LLC"
    assert res["after"]["publisher"] == "Shonen Jump"
    assert res["after"]["tags"] == ["VIZ Media"]
    assert res["after"]["age_rating"] == 13
    assert res["after"]["content_rating"] == "TEEN"
    assert res["transformed_raw"]["metadata"]["publisher"] == "Shonen Jump"
    assert res["writeback_metadata"]["publisher"] == "Shonen Jump"

    # Removing publisher clears it and sets clearFlags.publisher
    rm_res = evaluate_book_rules(
        {"id": 961, "metadata": {"title": "Remove Pub", "publisher": "BadPub", "imprint": "BadImprint"}},
        library_id=1,
        rules=[{
            "id": 5,
            "enabled": True,
            "source_field": "publisher",
            "match_type": "exact",
            "match_pattern": "BadPub",
            "action": "remove",
        }],
    )
    assert rm_res["after"]["publisher"] == ""
    assert rm_res["writeback_metadata"] == {"publisher": ""}
    assert rm_res["writeback_clear_flags"] == {"publisher": True}
    merged_up = merge_writeback_into_upstream(
        {"id": 961, "publisher": "BadPub", "metadata": {"publisher": "BadPub", "imprint": "BadImprint"}},
        rm_res["writeback_metadata"],
        rm_res["writeback_clear_flags"],
    )
    assert "publisher" not in merged_up
    assert "publisher" not in merged_up["metadata"]
    assert "imprint" not in merged_up["metadata"]

    # DB taxonomy tables + backfill + SyncService + writeback + Admin API taxonomy endpoint
    db_file = tmp_path / "publishers_test.db"
    db = Database(str(db_file))
    await db.connect()

    await db.create_metadata_rule({
        "name": "Normalize Kodansha",
        "source_field": "publisher",
        "match_type": "case_insensitive",
        "match_pattern": "kodansha usa",
        "action": "alias",
        "target_value": "Kodansha",
    })

    remote_books = [
        {
            "id": 970,
            "libraryId": 1,
            "addedOn": "2026-01-01T00:00:00Z",
            "primaryFile": {"bookType": "CBZ", "fileName": "k1.cbz", "fileSizeKb": 100},
            "metadata": {
                "title": "K Book 1",
                "seriesName": "K Series",
                "seriesNumber": 1,
                "pageCount": 50,
                "publisher": "Kodansha USA",
                "tags": ["action"],
            },
        }
    ]
    writeback_calls = []

    async def fake_get_libraries():
        return [{"id": 1, "name": "Manga", "paths": [{"path": "/manga"}]}]

    async def fake_get_library_books(lib_id):
        return [json.loads(json.dumps(b)) for b in remote_books]

    async def fake_update_book_metadata(book_id, metadata, token=None, clear_flags=None):
        writeback_calls.append({"book_id": book_id, "metadata": metadata, "clear_flags": clear_flags})
        return {"id": book_id, "metadata": metadata}

    monkeypatch.setattr(grimmory_client, "get_libraries", fake_get_libraries)
    monkeypatch.setattr(grimmory_client, "get_library_books", fake_get_library_books)
    monkeypatch.setattr(grimmory_client, "update_book_metadata", fake_update_book_metadata)
    monkeypatch.setattr(settings, "metadata_rules_enabled", True)
    monkeypatch.setattr(settings, "metadata_rules_writeback_enabled", True)

    rule_svc = MetadataRuleService(db)
    sync_svc = SyncService(db, PageCalculator(db), metadata_rule_service=rule_svc)
    await sync_svc.sync_all_metadata()

    assert len(writeback_calls) == 1
    assert writeback_calls[0]["book_id"] == 970
    assert writeback_calls[0]["metadata"] == {"publisher": "Kodansha"}

    series_list, _ = await db.get_series_list(library_id=1)
    assert json.loads(series_list[0]["raw_json"])["publisher"] == "Kodansha"

    summary = await db.get_taxonomy_summary()
    assert summary["publishers_count"] == 1
    pub_items, pub_total = await db.get_taxonomy_items(kind="publisher", library_id=1)
    assert pub_total == 1
    assert pub_items == [{"name": "Kodansha", "count": 1}]

    # Verify backfill flag & re-apply preserves series publisher
    await rule_svc.apply_all_rules(writeback=False)
    series_reapplied, _ = await db.get_series_list(library_id=1)
    assert json.loads(series_reapplied[0]["raw_json"])["publisher"] == "Kodansha"

    # Admin API taxonomy endpoint accepts kind=publisher
    await app_db.connect()
    await app_db.upsert_libraries([{"id": 1, "name": "Manga", "paths": [{"path": "/manga"}]}])
    await app_db.upsert_series_batch([{
        "id": "1-pub-series",
        "library_id": 1,
        "name": "Pub Series",
        "slug": "pub-series",
        "sort_title": "Pub Series",
        "books_count": 1,
        "raw_json": {"publisher": "Dark Horse"},
    }])
    await app_db.upsert_books_batch([{
        "id": 971,
        "series_id": "1-pub-series",
        "library_id": 1,
        "name": "DH Book",
        "metadata": {"publisher": "Dark Horse"},
        "raw_json": {"id": 971, "metadata": {"title": "DH Book", "publisher": "Dark Horse"}},
    }])
    await app_db.rebuild_taxonomy_tables(from_books_raw=False)

    AuthService.cache_session(_admin_session())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        tax_res = await client.get("/admin/api/metadata/taxonomy?kind=publisher", headers={"Authorization": "Bearer tok_meta_admin"})
        assert tax_res.status_code == 200
        assert any(item["name"] == "Dark Horse" for item in tax_res.json()["items"])


@pytest.mark.asyncio
async def test_metadata_rules_scheduled_interval_config_and_loop(tmp_path, monkeypatch):
    orig_interval = settings.metadata_rules_interval_minutes
    orig_writeback = settings.metadata_rules_writeback_enabled
    orig_enabled = settings.metadata_rules_enabled

    await app_db.connect()
    AuthService.cache_session(_admin_session())
    transport = ASGITransport(app=app)

    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            bad = await client.post(
                "/admin/api/metadata/config",
                headers={"Authorization": "Bearer tok_meta_admin"},
                json={"metadata_rules_interval_minutes": -5},
            )
            assert bad.status_code == 400

            good = await client.post(
                "/admin/api/metadata/config",
                headers={"Authorization": "Bearer tok_meta_admin"},
                json={"metadata_rules_interval_minutes": 15, "metadata_rules_writeback_enabled": False},
            )
            assert good.status_code == 200
            body = good.json()
            assert body["config"]["metadata_rules_interval_minutes"] == 15
            assert body["job_status"]["interval_minutes"] == 15

            reset_res = await client.post(
                "/admin/api/metadata/config",
                headers={"Authorization": "Bearer tok_meta_admin"},
                json={"metadata_rules_interval_minutes": 0},
            )
            assert reset_res.status_code == 200
            assert reset_res.json()["config"]["metadata_rules_interval_minutes"] == 0

        # Background loop scheduling & execution test
        db = Database(str(tmp_path / "sched.db"))
        await db.connect()
        svc = MetadataRuleService(db)

        apply_calls = []
        tick_event = asyncio.Event()

        async def fake_apply_all_rules(writeback=False, token=None):
            apply_calls.append({"writeback": writeback, "token": token})
            tick_event.set()
            return {"status": "completed"}

        monkeypatch.setattr(svc, "apply_all_rules", fake_apply_all_rules)

        # Simulate timeout on wait_for once enabled, otherwise block on event wait
        import app.services.metadata_rules as mr_mod
        real_wait_for = mr_mod.asyncio.wait_for
        trigger_timeout = False

        async def fake_wait_for(aw, timeout):
            nonlocal trigger_timeout
            if trigger_timeout and timeout >= 60:
                trigger_timeout = False
                # Close coroutine to avoid unawaited coroutine warning before raising TimeoutError
                aw.close()
                raise asyncio.TimeoutError()
            return await real_wait_for(aw, timeout=timeout)

        monkeypatch.setattr(mr_mod.asyncio, "wait_for", fake_wait_for)

        settings.metadata_rules_interval_minutes = 0
        settings.metadata_rules_writeback_enabled = True
        loop_task = asyncio.create_task(svc.start_background_loop())
        try:
            await asyncio.sleep(0.02)
            assert svc.get_status()["next_run_at"] is None
            assert len(apply_calls) == 0

            # Enable schedule with no rules -> interval tick skips cleanly
            trigger_timeout = True
            settings.metadata_rules_interval_minutes = 10
            svc.notify_schedule_changed()
            await asyncio.sleep(0.05)
            assert len(apply_calls) == 0
            assert svc.get_status()["interval_minutes"] == 10
            assert svc.get_status()["next_run_at"] is not None

            # Add an enabled rule and fire interval tick -> invokes apply_all_rules with writeback=True, token=None
            await db.create_metadata_rule({
                "name": "Sched Rule",
                "source_field": "tag",
                "match_type": "exact",
                "match_pattern": "foo",
                "action": "remove",
            })
            trigger_timeout = True
            svc.notify_schedule_changed()
            await real_wait_for(tick_event.wait(), timeout=2.0)

            assert len(apply_calls) == 1
            assert apply_calls[0] == {"writeback": True, "token": None}
        finally:
            loop_task.cancel()
            try:
                await loop_task
            except asyncio.CancelledError:
                pass
    finally:
        settings.save_config_file({
            "metadata_rules_interval_minutes": orig_interval,
            "metadata_rules_writeback_enabled": orig_writeback,
            "metadata_rules_enabled": orig_enabled,
        })


@pytest.mark.asyncio
async def test_conditional_add_to_remove_from_and_not_exists_rules():
    # Validation: add_to / remove_from require target_field and non-empty target_value
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "isekai",
            "action": "add_to",
            "target_value": "Fantasy",
        })
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "isekai",
            "action": "add_to",
            "target_field": "genre",
            "target_value": " , ",
        })
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "nsfw",
            "action": "remove_from",
            "target_field": "tag",
        })

    # not_exists rejected on mutating source actions (alias, remove, move_to, copy_to)
    for bad_action in ("alias", "remove", "move_to", "copy_to"):
        with pytest.raises(ValueError):
            validate_rule_payload({
                "source_field": "tag",
                "match_type": "not_exists",
                "match_pattern": "nsfw",
                "action": bad_action,
                "target_field": "genre" if bad_action in ("move_to", "copy_to") else None,
                "target_value": "SFW",
            })

    # not_exists allows blank match_pattern (defaults to '*'), same-field, and description source
    r_missing = validate_rule_payload({
        "source_field": "genre",
        "match_type": "not_exists",
        "action": "add_to",
        "target_field": "genre",
        "target_value": "Uncategorized",
    })
    assert r_missing["match_pattern"] == "*"

    r_same_field = validate_rule_payload({
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "isekai",
        "action": "add_to",
        "target_field": "tag",
        "target_value": "Portal Fantasy",
    })
    assert r_same_field["target_field"] == "tag"

    r_desc_cond = validate_rule_payload({
        "source_field": "description",
        "match_type": "contains",
        "match_pattern": "Full Color",
        "action": "add_to",
        "target_field": "genre",
        "target_value": "Full Color",
    })
    assert r_desc_cond["source_field"] == "description"

    # Evaluate: tag X -> add Genre Y1, Y2 + same-field + description + remove_from + target publisher/author
    raw_book = {
        "id": 980,
        "metadata": {
            "title": "Conditional Test Book",
            "tags": ["Isekai", "Official"],
            "genres": ["Doujinshi"],
            "publisher": "TempPub",
            "description": "An adventure in Full Color edition.",
            "authors": [{"name": "Existing Author", "role": "writer"}],
        },
    }
    rules = [
        {
            "id": 1,
            "enabled": True,
            "source_field": "tag",
            "match_type": "case_insensitive",
            "match_pattern": "isekai",
            "action": "add_to",
            "target_field": "genre",
            "target_value": "Fantasy, Adventure, fantasy",
        },
        {**r_same_field, "id": 2},
        {**r_desc_cond, "id": 3},
        {
            "id": 4,
            "enabled": True,
            "source_field": "genre",
            "match_type": "case_insensitive",
            "match_pattern": "doujinshi",
            "action": "remove_from",
            "target_field": "tag",
            "target_value": "official, missing_tag",
        },
        {
            "id": 5,
            "enabled": True,
            "source_field": "genre",
            "match_type": "exact",
            "match_pattern": "Doujinshi",
            "action": "remove_from",
            "target_field": "publisher",
            "target_value": "temppub",
        },
        {
            "id": 6,
            "enabled": True,
            "source_field": "tag",
            "match_type": "case_insensitive",
            "match_pattern": "isekai",
            "action": "add_to",
            "target_field": "publisher",
            "target_value": "Kadokawa",
        },
        {
            "id": 7,
            "enabled": True,
            "source_field": "tag",
            "match_type": "case_insensitive",
            "match_pattern": "isekai",
            "action": "add_to",
            "target_field": "author",
            "target_value": "Bonus Writer",
        },
        {
            "id": 8,
            "enabled": True,
            "source_field": "tag",
            "match_type": "not_exists",
            "match_pattern": "nsfw",
            "action": "add_to",
            "target_field": "tag",
            "target_value": "SFW",
        },
    ]

    res = evaluate_book_rules(raw_book, library_id=1, rules=rules)
    assert res["after"]["tags"] == ["Isekai", "Portal Fantasy", "SFW"]
    assert res["after"]["genres"] == ["Doujinshi", "Fantasy", "Adventure", "Full Color"]
    assert res["after"]["publisher"] == "Kadokawa"
    assert res["after"]["description"] == "An adventure in Full Color edition."
    assert res["after"]["authors"] == [
        {"name": "Existing Author", "role": "writer"},
        {"name": "Bonus Writer", "role": "writer"},
    ]
    assert res["writeback_metadata"] == {
        "authors": ["Existing Author", "Bonus Writer"],
        "tags": ["Isekai", "Portal Fantasy", "SFW"],
        "categories": ["Doujinshi", "Fantasy", "Adventure", "Full Color"],
        "publisher": "Kadokawa",
    }

    # Empty genre check via not_exists='*' + rule ordering (add_to before remove tag)
    empty_genre_book = {
        "id": 981,
        "metadata": {
            "title": "Ordering + Missing Genre",
            "tags": ["temp-isekai"],
            "categories": [],
        },
    }
    ordered_rules = [
        {**r_missing, "id": 10},
        {
            "id": 11,
            "enabled": True,
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "temp-isekai",
            "action": "add_to",
            "target_field": "genre",
            "target_value": "Isekai",
        },
        {
            "id": 12,
            "enabled": True,
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "temp-isekai",
            "action": "remove",
        },
    ]
    ord_res = evaluate_book_rules(empty_genre_book, library_id=1, rules=ordered_rules)
    assert ord_res["after"]["genres"] == ["Uncategorized", "Isekai"]
    assert ord_res["after"]["tags"] == []
    assert ord_res["writeback_metadata"] == {"tags": [], "categories": ["Uncategorized", "Isekai"]}
    assert ord_res["writeback_clear_flags"] == {"tags": True}

    # Admin API round-trip creating conditional add_to & not_exists rules
    await app_db.connect()
    AuthService.cache_session(_admin_session())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        c1 = await client.post(
            "/admin/api/metadata/rules",
            headers={"Authorization": "Bearer tok_meta_admin"},
            json={
                "name": "Tag X -> Genre Y",
                "source_field": "tag",
                "match_type": "case_insensitive",
                "match_pattern": "tag-x",
                "action": "add_to",
                "target_field": "genre",
                "target_value": "Genre Y",
            },
        )
        assert c1.status_code == 201
        r1 = c1.json()["rule"]
        assert r1["action"] == "add_to"
        assert r1["target_field"] == "genre"
        assert r1["target_value"] == "Genre Y"

        c2 = await client.post(
            "/admin/api/metadata/rules",
            headers={"Authorization": "Bearer tok_meta_admin"},
            json={
                "name": "Missing Genre -> Uncategorized",
                "source_field": "genre",
                "match_type": "not_exists",
                "action": "add_to",
                "target_field": "genre",
                "target_value": "Uncategorized",
            },
        )
        assert c2.status_code == 201
        r2 = c2.json()["rule"]
        assert r2["match_type"] == "not_exists"
        assert r2["match_pattern"] == "*"

        await client.delete(f"/admin/api/metadata/rules/{r1['id']}", headers={"Authorization": "Bearer tok_meta_admin"})
        await client.delete(f"/admin/api/metadata/rules/{r2['id']}", headers={"Authorization": "Bearer tok_meta_admin"})


@pytest.mark.asyncio
async def test_compiled_rules_parity_and_diff_skip_optimization(tmp_path, monkeypatch):
    from app.services.metadata_rules import compile_rules

    db_file = tmp_path / "opt_rules.db"
    db = Database(str(db_file))
    await db.connect()

    await db.upsert_libraries([{"id": 1, "name": "Lib 1", "paths": [{"path": "/lib1"}]}])
    await db.upsert_series_batch([{
        "id": "1-opt-series",
        "library_id": 1,
        "name": "Opt Series",
        "slug": "opt-series",
        "sort_title": "Opt Series",
        "books_count": 1,
        "raw_json": {"name": "Opt Series"},
    }])
    raw_book = {
        "id": 990,
        "metadata": {
            "title": "Opt Book",
            "tags": ["sci-fi"],
            "categories": [],
        },
    }
    await db.upsert_books_batch([{
        "id": 990,
        "series_id": "1-opt-series",
        "library_id": 1,
        "name": "Opt Book",
        "raw_json": raw_book,
    }])

    rules = [
        await db.create_metadata_rule({
            "name": "SciFi Alias",
            "source_field": "tag",
            "match_type": "case_insensitive",
            "match_pattern": "sci-fi",
            "action": "alias",
            "target_value": "Science Fiction",
        }),
        await db.create_metadata_rule({
            "name": "Add Speculative Genre",
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "Science Fiction",
            "action": "add_to",
            "target_field": "genre",
            "target_value": "Speculative Fiction",
        }),
    ]

    # Verify compile_rules + evaluate_book_rules parity against uncompiled evaluation
    compiled = compile_rules(rules)
    uncompiled_res = evaluate_book_rules(raw_book, library_id=1, rules=rules)
    compiled_res = evaluate_book_rules(raw_book, library_id=1, rules=[], compiled_rules=compiled)
    assert compiled_res == uncompiled_res

    db_write_calls = []
    orig_apply_updates = db.apply_book_rule_updates

    async def spy_apply_updates(book_updates, series_updates):
        db_write_calls.append((len(book_updates), len(series_updates)))
        return await orig_apply_updates(book_updates, series_updates)

    monkeypatch.setattr(db, "apply_book_rule_updates", spy_apply_updates)

    svc = MetadataRuleService(db)
    # 1st run updates DB
    await svc.apply_all_rules(writeback=False)
    assert len(db_write_calls) == 1
    assert db_write_calls[0] == (1, 1)

    # 2nd run with identical rules skips DB write completely
    await svc.apply_all_rules(writeback=False)
    assert len(db_write_calls) == 1
    assert any("0 local DB updates needed" in line for line in svc.status["logs"])

    # Deleting rules still reverts raw_json back to upstream on re-apply!
    await db.delete_metadata_rule(rules[0]["id"])
    await db.delete_metadata_rule(rules[1]["id"])
    await svc.apply_all_rules(writeback=False)
    assert len(db_write_calls) == 2

    reverted = await db.get_book_by_id(990)
    reverted_meta = json.loads(reverted["raw_json"])["metadata"]
    assert reverted_meta["tags"] == ["sci-fi"]
    assert reverted_meta["genres"] == []


@pytest.mark.asyncio
async def test_unified_logs_include_metadata_rules():
    from app.main import metadata_rule_service as app_meta_svc

    await app_db.connect()
    AuthService.cache_session(_admin_session())
    app_meta_svc._log("Metadata rules test log line")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        page_res = await client.get("/logs", headers={"Authorization": "Bearer tok_meta_admin"})
        assert page_res.status_code == 200
        assert "tab-btn-metadata-rules" in page_res.text
        assert "Metadata rules test log line" in page_res.text

        api_res = await client.get("/admin/api/logs", headers={"Authorization": "Bearer tok_meta_admin"})
        assert api_res.status_code == 200
        assert "metadata_rules_logs" in api_res.json()
        assert any("Metadata rules test log line" in line for line in api_res.json()["metadata_rules_logs"])

        clr_res = await client.post(
            "/admin/api/logs/clear",
            headers={"Authorization": "Bearer tok_meta_admin"},
            json={"type": "metadata-rules"},
        )
        assert clr_res.status_code == 200

        after_clr = await client.get("/admin/api/logs", headers={"Authorization": "Bearer tok_meta_admin"})
        assert after_clr.json()["metadata_rules_logs"] == []


@pytest.mark.asyncio
async def test_multi_condition_and_rules(tmp_path):
    from app.services.metadata_rules import (
        build_catalog_author_variants_by_lib,
        compile_rules,
        evaluate_book_rules,
        rules_need_catalog_authors,
        validate_condition_payload,
        validate_rule_payload,
    )

    # Validation checks on condition payloads
    valid_c = validate_condition_payload({
        "source_field": "Tag",
        "match_type": "Case_Insensitive",
        "match_pattern": "comedy",
    })
    assert valid_c == {"source_field": "tag", "match_type": "case_insensitive", "match_pattern": "comedy"}

    with pytest.raises(ValueError):
        validate_condition_payload({"source_field": "invalid_field", "match_pattern": "x"})
    with pytest.raises(ValueError):
        validate_condition_payload({"source_field": "tag", "match_type": "regex", "match_pattern": "[unclosed"})
    with pytest.raises(ValueError):
        validate_condition_payload({"source_field": "author", "match_type": "matches_book_authors"})
    with pytest.raises(ValueError):
        validate_condition_payload({"source_field": "tag", "match_type": "exact", "match_pattern": ""})
    with pytest.raises(ValueError):
        validate_rule_payload({
            "source_field": "tag",
            "match_type": "exact",
            "match_pattern": "vanilla",
            "action": "add_to",
            "target_field": "mood",
            "target_value": "wholesome",
            "conditions": "not-a-list",
        })

    # 1. User's primary scenario: tag == vanilla AND tag == comedy -> add mood: wholesome
    rule_vanilla_comedy = {
        **validate_rule_payload({
            "name": "Vanilla + Comedy -> Wholesome",
            "source_field": "tag",
            "match_type": "case_insensitive",
            "match_pattern": "vanilla",
            "conditions": [
                {"source_field": "tag", "match_type": "case_insensitive", "match_pattern": "comedy"},
            ],
            "action": "add_to",
            "target_field": "mood",
            "target_value": "wholesome",
        }),
        "id": 1,
    }

    book_both = {"id": 1, "metadata": {"tags": ["Vanilla", "Comedy"], "genres": [], "moods": []}}
    book_only_vanilla = {"id": 2, "metadata": {"tags": ["Vanilla"], "genres": [], "moods": []}}
    book_only_comedy = {"id": 3, "metadata": {"tags": ["Comedy"], "genres": [], "moods": []}}

    res_both = evaluate_book_rules(book_both, library_id=1, rules=[rule_vanilla_comedy])
    assert res_both["changed"] is True
    assert res_both["after"]["moods"] == ["wholesome"]
    assert res_both["matched_rule_ids"] == [1]

    res_v = evaluate_book_rules(book_only_vanilla, library_id=1, rules=[rule_vanilla_comedy])
    assert res_v["changed"] is False
    assert res_v["after"]["moods"] == []
    assert res_v["matched_rule_ids"] == []

    res_c = evaluate_book_rules(book_only_comedy, library_id=1, rules=[rule_vanilla_comedy])
    assert res_c["changed"] is False
    assert res_c["after"]["moods"] == []

    # 2. 3-condition rule: tag == vanilla AND tag == comedy AND tag not_exists tragedy
    rule_no_tragedy = validate_rule_payload({
        "id": 2,
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "vanilla",
        "conditions": [
            {"source_field": "tag", "match_type": "case_insensitive", "match_pattern": "comedy"},
            {"source_field": "tag", "match_type": "not_exists", "match_pattern": "tragedy"},
        ],
        "action": "add_to",
        "target_field": "mood",
        "target_value": "wholesome",
    })
    book_tragedy = {"id": 4, "metadata": {"tags": ["vanilla", "comedy", "tragedy"], "genres": [], "moods": []}}
    assert evaluate_book_rules(book_both, 1, [rule_no_tragedy])["after"]["moods"] == ["wholesome"]
    assert evaluate_book_rules(book_tragedy, 1, [rule_no_tragedy])["after"]["moods"] == []

    # 3. Cross-field guarded alias: tag == short AND genre == Manga -> alias One-Shot
    rule_guarded_alias = validate_rule_payload({
        "id": 3,
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "short",
        "conditions": [
            {"source_field": "genre", "match_type": "case_insensitive", "match_pattern": "Manga"},
        ],
        "action": "alias",
        "target_value": "One-Shot",
    })
    manga_short = {"id": 5, "metadata": {"tags": ["short"], "genres": ["Manga"], "moods": []}}
    novel_short = {"id": 6, "metadata": {"tags": ["short"], "genres": ["Novel"], "moods": []}}
    assert evaluate_book_rules(manga_short, 1, [rule_guarded_alias])["after"]["tags"] == ["One-Shot"]
    assert evaluate_book_rules(novel_short, 1, [rule_guarded_alias])["after"]["tags"] == ["short"]

    # 4. Extra condition using matches_any_author must trigger rules_need_catalog_authors
    rule_any_author_cond = validate_rule_payload({
        "id": 4,
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "anthology",
        "conditions": [
            {"source_field": "tag", "match_type": "matches_any_author"},
        ],
        "action": "add_to",
        "target_field": "mood",
        "target_value": "creator-featured",
    })
    compiled_auth = compile_rules([rule_any_author_cond])
    assert rules_need_catalog_authors(compiled_auth) is True
    catalog_map = build_catalog_author_variants_by_lib([
        (1, {"metadata": {"authors": ["Jane Doe"]}}),
    ])
    book_creator_tag = {"id": 7, "metadata": {"authors": [], "tags": ["anthology", "Jane Doe"], "genres": [], "moods": []}}
    book_plain_tag = {"id": 8, "metadata": {"authors": [], "tags": ["anthology", "mystery"], "genres": [], "moods": []}}
    assert evaluate_book_rules(
        book_creator_tag, 1, [], catalog_authors_by_lib=catalog_map, compiled_rules=compiled_auth
    )["after"]["moods"] == ["creator-featured"]
    assert evaluate_book_rules(
        book_plain_tag, 1, [], catalog_authors_by_lib=catalog_map, compiled_rules=compiled_auth
    )["after"]["moods"] == []

    # 5. DB persistence & API round-trip + settings consolidation checks
    db = Database(str(tmp_path / "multi_cond.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Manga", "paths": [{"path": "/manga"}]}])
    await db.upsert_series_batch([{
        "id": "s1",
        "library_id": 1,
        "name": "Romantic Comedy",
        "slug": "romantic-comedy",
        "sort_title": "Romantic Comedy",
        "books_count": 2,
        "created": "2026-01-01T00:00:00Z",
        "last_modified": "2026-01-01T00:00:00Z",
        "raw_json": json.dumps({"authors": [], "tags": [], "genres": [], "moods": []}),
    }])
    for bid, title, tags in ((101, "Sweet Vol 1", ["vanilla", "comedy"]), (102, "Just Vanilla", ["vanilla"])):
        raw = {"id": bid, "libraryId": 1, "metadata": {"title": title, "tags": tags, "categories": [], "moods": []}}
        await db.upsert_books_batch([{
            "id": bid,
            "series_id": "s1",
            "library_id": 1,
            "name": title,
            "number": float(bid),
            "book_type": "CBZ",
            "file_path": f"/manga/{bid}.cbz",
            "file_size_kb": 100,
            "page_count": 20,
            "upstream_raw_json": json.dumps(raw),
            "raw_json": json.dumps(raw),
        }])
    await db.rebuild_taxonomy_tables()

    created = await db.create_metadata_rule({
        "name": "Vanilla + Comedy -> Wholesome",
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "vanilla",
        "conditions": [
            {"source_field": "tag", "match_type": "case_insensitive", "match_pattern": "comedy"},
        ],
        "action": "add_to",
        "target_field": "mood",
        "target_value": "wholesome",
    })
    assert created["conditions"] == [
        {"source_field": "tag", "match_type": "case_insensitive", "match_pattern": "comedy"}
    ]
    fetched = await db.get_metadata_rule(created["id"])
    assert fetched["conditions"] == created["conditions"]

    svc = MetadataRuleService(db)
    preview = await svc.preview_rules()
    assert preview["affected_books"] == 1
    assert preview["sample_diffs"][0]["book_id"] == 101

    apply_res = await svc.apply_all_rules(writeback=False)
    assert apply_res["modified_books"] == 1

    updated = await db.update_metadata_rule(created["id"], {
        "conditions": [
            {"source_field": "tag", "match_type": "case_insensitive", "match_pattern": "comedy"},
            {"source_field": "tag", "match_type": "not_exists", "match_pattern": "tragedy"},
        ]
    })
    assert len(updated["conditions"]) == 2

    # Verify Admin WebUI endpoints: /settings holds metadata config, /metadata links to it & supports conditions API
    await app_db.connect()
    AuthService.cache_session(_admin_session())
    admin_headers = {"Authorization": "Bearer tok_meta_admin"}
    admin_cookies = {"admin_session": "tok_meta_admin"}
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies=admin_cookies) as client:
        api_create = await client.post(
            "/admin/api/metadata/rules",
            headers=admin_headers,
            json={
                "name": "API Vanilla Comedy",
                "source_field": "tag",
                "match_type": "case_insensitive",
                "match_pattern": "vanilla",
                "conditions": [
                    {"source_field": "tag", "match_type": "case_insensitive", "match_pattern": "comedy"},
                ],
                "action": "add_to",
                "target_field": "mood",
                "target_value": "wholesome",
            },
        )
        assert api_create.status_code == 201
        api_rule = api_create.json()["rule"]
        assert api_rule["conditions"] == [
            {"source_field": "tag", "match_type": "case_insensitive", "match_pattern": "comedy"}
        ]
        await client.delete(f"/admin/api/metadata/rules/{api_rule['id']}", headers=admin_headers)

        res_meta = await client.get("/metadata")
        assert res_meta.status_code == 200
        assert "/settings#metadata-rules-settings" in res_meta.text
        assert "cfg-rules-interval" not in res_meta.text
        assert "btn-save-meta-config" not in res_meta.text
        assert "btn-add-condition" in res_meta.text

        res_settings = await client.get("/settings")
        assert res_settings.status_code == 200
        assert 'id="metadata-rules-settings"' in res_settings.text
        assert 'name="metadata_rules_enabled"' in res_settings.text
        assert 'name="metadata_rules_writeback_enabled"' in res_settings.text
        assert 'name="metadata_rules_interval_minutes"' in res_settings.text


@pytest.mark.asyncio
async def test_writeback_retries_on_http_400_and_busy_errors(tmp_path, monkeypatch):
    import httpx
    from app.clients.grimmory import grimmory_client

    db = Database(str(tmp_path / "retry_wb.db"))
    await db.connect()
    await db.upsert_libraries([{"id": 1, "name": "Comics", "paths": [{"path": "/comics"}]}])
    await db.upsert_series_batch([{
        "id": "s1",
        "library_id": 1,
        "name": "Test Series",
        "slug": "test-series",
        "sort_title": "Test Series",
        "books_count": 3,
        "created": "2026-01-01T00:00:00Z",
        "last_modified": "2026-01-01T00:00:00Z",
        "raw_json": "{}",
    }])
    for bid in (10, 11, 12):
        raw = {"id": bid, "libraryId": 1, "metadata": {"title": f"Book {bid}", "tags": ["a"], "moods": []}}
        await db.upsert_books_batch([{
            "id": bid,
            "series_id": "s1",
            "library_id": 1,
            "name": f"Book {bid}",
            "number": float(bid),
            "book_type": "CBZ",
            "file_path": f"/comics/{bid}.cbz",
            "file_size_kb": 100,
            "page_count": 20,
            "upstream_raw_json": json.dumps(raw),
            "raw_json": json.dumps(raw),
        }])

    svc = MetadataRuleService(db)
    attempts: Dict[int, int] = {}

    async def fake_update_book_metadata(book_id, metadata, token=None, clear_flags=None):
        attempts[book_id] = attempts.get(book_id, 0) + 1
        req = httpx.Request("PUT", f"http://grimmory/api/v1/books/{book_id}/metadata")
        if book_id == 10 and attempts[book_id] < 3:
            resp = httpx.Response(400, json={"error": "Server busy"}, request=req)
            raise httpx.HTTPStatusError("400 Bad Request", request=req, response=resp)
        if book_id == 11:
            # Non-retryable 404 fails immediately without retry
            resp = httpx.Response(404, json={"error": "Not Found"}, request=req)
            raise httpx.HTTPStatusError("404 Not Found", request=req, response=resp)
        if book_id == 12:
            # Exhaust all retries with 400
            resp = httpx.Response(400, json={"error": "Still busy"}, request=req)
            raise httpx.HTTPStatusError("400 Bad Request", request=req, response=resp)
        return {"id": book_id, "metadata": metadata}

    monkeypatch.setattr(grimmory_client, "update_book_metadata", fake_update_book_metadata)

    items = [
        (10, {"moods": ["wholesome"]}, {}, {"id": 10, "metadata": {"moods": ["wholesome"]}}),
        (11, {"moods": ["wholesome"]}, {}, {"id": 11, "metadata": {"moods": ["wholesome"]}}),
        (12, {"moods": ["wholesome"]}, {}, {"id": 12, "metadata": {"moods": ["wholesome"]}}),
    ]
    written, errors = await svc.push_writebacks(items, token=None, max_retries=2, base_delay=0.0)
    assert written == 1
    assert errors == 2
    assert attempts[10] == 3  # 2 transient 400s + 1 recovery
    assert attempts[11] == 1  # 404 did not retry
    assert attempts[12] == 3  # 400 retried up to max attempts (1 + 2)
    assert any("RETRY writeback book 10" in line and "HTTP 400" in line for line in svc.status["logs"])
    assert any("Recovered writeback for book 10" in line for line in svc.status["logs"])
    assert any("ERROR writeback book 12" in line and "HTTP 400" in line for line in svc.status["logs"])


@pytest.mark.asyncio
async def test_rules_auto_sort_import_export_and_duplicate_finder(tmp_path):
    from app.services.metadata_rules import find_taxonomy_duplicates, sort_rules_by_strategy

    # 1. Pure unit checks for auto-sort strategies
    raw_list = [
        {"id": 1, "action": "set_age_rating"},
        {"id": 2, "action": "alias"},
        {"id": 3, "action": "remove"},
        {"id": 4, "action": "add_to"},
        {"id": 5, "action": "move_to"},
    ]
    cleanup_sorted = sort_rules_by_strategy(raw_list, "cleanup_first")
    assert [r["id"] for r in cleanup_sorted] == [3, 2, 5, 4, 1]

    enrich_sorted = sort_rules_by_strategy(raw_list, "enrich_first")
    assert [r["id"] for r in enrich_sorted] == [2, 5, 4, 1, 3]

    # 2. Pure unit checks for duplicate detector
    tag_dups = find_taxonomy_duplicates(
        [
            {"name": "Sci-Fi", "count": 42},
            {"name": "SciFi", "count": 7},
            {"name": "sci_fi", "count": 3},
            {"name": "vampires", "count": 15},
            {"name": "Vampire", "count": 5},
            {"name": "Fantasy", "count": 100},
        ],
        kind="tag",
    )
    assert len(tag_dups) == 2
    scifi_grp = next(g for g in tag_dups if g["canonical"] == "Sci-Fi")
    assert [v["name"] for v in scifi_grp["variants"]] == ["SciFi", "sci_fi"]
    vamp_grp = next(g for g in tag_dups if g["canonical"] == "vampires")
    assert [v["name"] for v in vamp_grp["variants"]] == ["Vampire"]

    author_dups = find_taxonomy_duplicates(
        [
            {"name": "John Smith", "count": 12},
            {"name": "Smith, John", "count": 4},
            {"name": "Jane Doe", "count": 8},
        ],
        kind="author",
    )
    assert len(author_dups) == 1
    assert author_dups[0]["canonical"] == "John Smith"
    assert [v["name"] for v in author_dups[0]["variants"]] == ["Smith, John"]

    # 3. API integration checks on app_db
    await app_db.connect()
    await app_db.upsert_libraries([{"id": 77, "name": "DupLib", "paths": [{"path": "/duplib"}]}])
    await app_db.upsert_series_batch([{
        "id": "77-s1",
        "library_id": 77,
        "name": "Dup Series",
        "slug": "dup-series",
        "books_count": 2,
        "raw_json": "{}",
    }])
    await app_db.upsert_books_batch([
        {
            "id": 7701,
            "series_id": "77-s1",
            "library_id": 77,
            "name": "Book A",
            "number": 1.0,
            "book_type": "CBZ",
            "upstream_raw_json": json.dumps({"id": 7701, "libraryId": 77, "metadata": {"tags": ["Sci-Fi", "Vampire"]}}),
            "raw_json": json.dumps({"id": 7701, "libraryId": 77, "metadata": {"tags": ["Sci-Fi", "Vampire"]}}),
        },
        {
            "id": 7702,
            "series_id": "77-s1",
            "library_id": 77,
            "name": "Book B",
            "number": 2.0,
            "book_type": "CBZ",
            "upstream_raw_json": json.dumps({"id": 7702, "libraryId": 77, "metadata": {"tags": ["SciFi", "vampires"]}}),
            "raw_json": json.dumps({"id": 7702, "libraryId": 77, "metadata": {"tags": ["SciFi", "vampires"]}}),
        },
    ])
    await app_db.rebuild_taxonomy_tables()

    AuthService.cache_session(_admin_session())
    admin_headers = {"Authorization": "Bearer tok_meta_admin"}
    admin_cookies = {"admin_session": "tok_meta_admin"}
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies=admin_cookies) as client:
        # GET /admin/api/metadata/duplicates
        dup_res = await client.get("/admin/api/metadata/duplicates?kind=tag&library_id=77", headers=admin_headers)
        assert dup_res.status_code == 200
        dup_data = dup_res.json()
        assert dup_data["total_groups"] >= 2

        # POST /admin/api/metadata/rules/import (replace mode, then invalid rejection, then append)
        import_payload = {
            "mode": "replace",
            "rules": [
                {
                    "name": "Set rating",
                    "source_field": "tag",
                    "match_type": "case_insensitive",
                    "match_pattern": "adult",
                    "action": "set_age_rating",
                    "age_rating": 18,
                },
                {
                    "name": "Strip bad tag",
                    "source_field": "tag",
                    "match_type": "case_insensitive",
                    "match_pattern": "spam",
                    "action": "remove",
                },
                {
                    "name": "Alias SciFi",
                    "source_field": "tag",
                    "match_type": "case_insensitive",
                    "match_pattern": "SciFi",
                    "action": "alias",
                    "target_value": "Sci-Fi",
                },
            ],
        }
        imp_res = await client.post("/admin/api/metadata/rules/import", json=import_payload, headers=admin_headers)
        assert imp_res.status_code == 200
        assert imp_res.json()["imported_count"] == 3

        # Invalid rule fails with 400 without modifying existing 3 rules
        bad_imp = await client.post(
            "/admin/api/metadata/rules/import",
            json={"mode": "replace", "rules": [{"source_field": "bad", "match_pattern": "x", "action": "remove"}]},
            headers=admin_headers,
        )
        assert bad_imp.status_code == 400

        # Auto-sort cleanup_first: remove -> alias -> set_age_rating
        sort_res = await client.post(
            "/admin/api/metadata/rules/auto-sort",
            json={"strategy": "cleanup_first"},
            headers=admin_headers,
        )
        assert sort_res.status_code == 200
        sorted_actions = [r["action"] for r in sort_res.json()["rules"]]
        assert sorted_actions == ["remove", "alias", "set_age_rating"]

        # Export JSON contains portable fields cleanly
        exp_res = await client.get("/admin/api/metadata/rules/export", headers=admin_headers)
        assert exp_res.status_code == 200
        exp_rules = exp_res.json()["rules"]
        assert len(exp_rules) == 3
        assert [r["action"] for r in exp_rules] == ["remove", "alias", "set_age_rating"]

        # Append mode works too
        app_res = await client.post(
            "/admin/api/metadata/rules/import",
            json={"mode": "append", "rules": [exp_rules[0]]},
            headers=admin_headers,
        )
        assert app_res.status_code == 200
        assert len(app_res.json()["rules"]) == 4

        # Verify /metadata renders new controls
        res_html = await client.get("/metadata")
        assert res_html.status_code == 200
        assert "btn-autosort-rules" in res_html.text
        assert "btn-export-rules" in res_html.text
        assert "btn-import-rules" in res_html.text
        assert "tab-panel-duplicates" in res_html.text

        # Clean up imported rules
        for r in app_res.json()["rules"]:
            await client.delete(f"/admin/api/metadata/rules/{r['id']}", headers=admin_headers)


@pytest.mark.asyncio
async def test_taxonomy_auto_casing_and_case_duplicate_merging(tmp_path, monkeypatch):
    from app.services.metadata_rules import transform_taxonomy_case

    # 1. Pure casing transform checks
    assert transform_taxonomy_case("Sci-Fi Action", "none") == "Sci-Fi Action"
    assert transform_taxonomy_case("Sci-Fi Action", "lowercase") == "sci-fi action"
    assert transform_taxonomy_case("Sci-Fi Action", "uppercase") == "SCI-FI ACTION"
    assert transform_taxonomy_case("sci-fi action", "capitalize") == "Sci-fi action"
    assert transform_taxonomy_case("18+ nsfw tag", "capitalize") == "18+ Nsfw tag"
    assert transform_taxonomy_case("sci-fi", "title") == "Sci-Fi"
    assert transform_taxonomy_case("the prince's guide", "title") == "The Prince's Guide"
    assert transform_taxonomy_case("boys' love", "title") == "Boys' Love"

    # 2. Check UI templates & JS have zero inline onclick=
    html_text = Path("app/templates/metadata.html").read_text(encoding="utf-8")
    js_text = Path("app/static/metadata.js").read_text(encoding="utf-8")
    assert "onclick=" not in html_text.lower()
    assert "onclick=" not in js_text.lower()

    # 3. Evaluate single book with per-field casing AFTER custom rule
    raw_book = {
        "id": 7701,
        "metadata": {
            "title": "Case Rule Book",
            "tags": ["RAW_TAG", "MixedTag", "mixedtag"],
            "genres": ["SCI-FI"],
            "moods": ["CHILL"],
            "publisher": "kodansha comics",
            "language": "EN",
            "authors": [{"name": "toru toba", "role": "writer"}],
        },
    }
    res = evaluate_book_rules(
        raw_book,
        1,
        [
            {
                "id": 1,
                "enabled": True,
                "source_field": "tag",
                "match_type": "case_insensitive",
                "match_pattern": "raw_tag",
                "action": "alias",
                "target_value": "Aliased Tag",
            }
        ],
        case_modes={
            "tag": "lowercase",
            "genre": "title",
            "mood": "capitalize",
            "publisher": "title",
            "language": "lowercase",
            "author": "title",
        },
        merge_case_duplicates=True,
    )
    assert res["changed"] is True
    assert res["after"]["tags"] == ["aliased tag", "mixedtag"]
    assert res["after"]["genres"] == ["Sci-Fi"]
    assert res["after"]["moods"] == ["Chill"]
    assert res["after"]["publisher"] == "Kodansha Comics"
    assert res["after"]["language"] == "en"
    assert res["after"]["authors"] == [{"name": "Toru Toba", "role": "writer"}]
    assert res["writeback_metadata"]["tags"] == ["aliased tag", "mixedtag"]
    assert res["writeback_metadata"]["categories"] == ["Sci-Fi"]
    assert res["writeback_metadata"]["moods"] == ["Chill"]
    assert res["writeback_metadata"]["publisher"] == "Kodansha Comics"
    assert res["writeback_metadata"]["language"] == "en"
    assert res["writeback_metadata"]["authors"] == ["Toru Toba"]

    # 4. Cross-book case-only duplicate merging & same-book raw duplicate writeback
    test_db = Database(str(tmp_path / "case_merge.db"))
    await test_db.connect()
    svc = MetadataRuleService(test_db)

    orig_cfg_path = settings.config_path
    orig_enabled = settings.metadata_rules_enabled
    orig_wb = settings.metadata_rules_writeback_enabled
    orig_modes = dict(settings.metadata_taxonomy_case_modes or {})
    orig_merge = settings.metadata_merge_case_duplicates
    monkeypatch.setattr(settings, "config_path", str(tmp_path / "case_cfg.json"))

    captured_wb = {}

    async def _mock_update_meta(book_id, metadata, clear_flags=None, replace_mode="REPLACE_WHEN_PROVIDED", token=None):
        captured_wb[int(book_id)] = metadata
        return {"ok": True}

    monkeypatch.setattr(grimmory_client, "update_book_metadata", _mock_update_meta)

    try:
        await test_db.upsert_libraries([{"id": 1, "name": "NormLib", "paths": [{"path": "/norm"}]}])
        await test_db.upsert_series_batch([
            {"id": "1-norm", "library_id": 1, "name": "Norm Series", "slug": "norm-series", "books_count": 4, "raw_json": json.dumps({"id": "1-norm", "name": "Norm Series"})},
        ])
        books_seed = [
            (101, {"id": 101, "metadata": {"title": "B1", "tags": ["Fantasy", "Drama", "drama"], "genres": ["Action"], "moods": ["Cozy"], "publisher": "Yen Press", "language": "en", "authors": [{"name": "Jane Doe", "role": "writer"}]}}),
            (102, {"id": 102, "metadata": {"title": "B2", "tags": ["Fantasy"], "genres": ["Action"], "moods": ["Cozy"], "publisher": "Yen Press", "language": "en", "authors": [{"name": "Jane Doe", "role": "writer"}]}}),
            (103, {"id": 103, "metadata": {"title": "B3", "tags": ["fantasy"], "genres": ["action"], "moods": ["cozy"], "publisher": "yen press", "language": "EN", "authors": [{"name": "jane doe", "role": "writer"}]}}),
            (104, {"id": 104, "metadata": {"title": "B4", "tags": ["FANTASY"], "genres": ["ACTION"], "moods": ["COZY"], "publisher": "YEN PRESS", "language": "En", "authors": [{"name": "JANE DOE", "role": "writer"}]}}),
        ]
        await test_db.upsert_books_batch([
            {
                "id": bid,
                "series_id": "1-norm",
                "library_id": 1,
                "name": raw["metadata"]["title"],
                "number": float(idx),
                "upstream_raw_json": json.dumps(raw),
                "raw_json": json.dumps(raw),
            }
            for idx, (bid, raw) in enumerate(books_seed, start=1)
        ])

        settings.save_config_file({
            "metadata_rules_enabled": True,
            "metadata_rules_writeback_enabled": True,
            "metadata_taxonomy_case_modes": {k: "none" for k in ("tag", "genre", "mood", "publisher", "language", "author")},
            "metadata_merge_case_duplicates": True,
        })

        preview = await svc.preview_rules()
        # 101 (same-book Drama/drama), 103 (lowercase variants), 104 (UPPERCASE variants)
        assert preview["affected_books"] == 3
        assert preview["writeback_eligible_books"] == 3

        run_res = await svc.apply_all_rules(writeback=True, token="tok")
        assert run_res["modified_books"] == 3
        assert run_res["written_back_books"] == 3
        assert run_res["error_count"] == 0

        # Book 101 wrote back deduped tags even though extract_tags already collapsed them on read
        assert captured_wb[101]["tags"] == ["Fantasy", "Drama"]
        # Books 103 & 104 unified to dominant casing ("Fantasy", "Action", "Cozy", "Yen Press", "en", "Jane Doe")
        for bid in (103, 104):
            assert captured_wb[bid]["tags"] == ["Fantasy"]
            assert captured_wb[bid]["categories"] == ["Action"]
            assert captured_wb[bid]["moods"] == ["Cozy"]
            assert captured_wb[bid]["publisher"] == "Yen Press"
            assert captured_wb[bid]["language"] == "en"
            assert captured_wb[bid]["authors"] == ["Jane Doe"]

        # 5. SyncService applies casing normalization even with ZERO custom metadata rules
        sync_db = Database(str(tmp_path / "sync_norm.db"))
        await sync_db.connect()
        sync_svc = SyncService(sync_db, PageCalculator(sync_db))
        sync_wb = {}

        async def _mock_sync_get_libs():
            return [{"id": 1, "name": "SyncNorm", "paths": [{"path": "/s"}]}]

        async def _mock_sync_get_books(lib_id):
            return [
                {"id": 201, "libraryId": 1, "metadata": {"title": "S1", "tags": ["Isekai", "MAGIC"], "genres": ["FANTASY"]}, "primaryFile": {"filePath": "/s/s1.epub", "bookType": "EPUB", "pageCount": 10}},
                {"id": 202, "libraryId": 1, "metadata": {"title": "S2", "tags": ["isekai"], "genres": ["fantasy"]}, "primaryFile": {"filePath": "/s/s2.epub", "bookType": "EPUB", "pageCount": 10}},
            ]

        async def _mock_sync_update_meta(book_id, metadata, clear_flags=None, replace_mode="REPLACE_WHEN_PROVIDED", token=None):
            sync_wb[int(book_id)] = metadata
            return {"ok": True}

        monkeypatch.setattr(grimmory_client, "get_libraries", _mock_sync_get_libs)
        monkeypatch.setattr(grimmory_client, "get_library_books", _mock_sync_get_books)
        monkeypatch.setattr(grimmory_client, "update_book_metadata", _mock_sync_update_meta)

        settings.save_config_file({
            "metadata_rules_enabled": True,
            "metadata_rules_writeback_enabled": True,
            "metadata_taxonomy_case_modes": {"tag": "lowercase", "genre": "capitalize", "mood": "none", "publisher": "none", "language": "none", "author": "none"},
            "metadata_merge_case_duplicates": True,
        })
        await sync_svc.sync_all_metadata()
        b201 = await sync_db.get_book_by_id(201)
        b202 = await sync_db.get_book_by_id(202)
        assert json.loads(b201["raw_json"])["metadata"]["tags"] == ["isekai", "magic"]
        assert json.loads(b201["raw_json"])["metadata"]["genres"] == ["Fantasy"]
        assert json.loads(b202["raw_json"])["metadata"]["tags"] == ["isekai"]
        assert json.loads(b202["raw_json"])["metadata"]["genres"] == ["Fantasy"]
        assert sync_wb[201]["tags"] == ["isekai", "magic"]
        assert sync_wb[202]["categories"] == ["Fantasy"]

        # 6. Admin API round-trip & /metadata + /settings render
        await app_db.connect()
        AuthService.cache_session(_admin_session())
        admin_headers = {"Authorization": "Bearer tok_meta_admin"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            cfg_res = await client.post(
                "/admin/api/metadata/config",
                json={
                    "metadata_merge_case_duplicates": True,
                    "metadata_taxonomy_case_modes": {"tag": "lowercase", "genre": "title"},
                },
                headers=admin_headers,
            )
            assert cfg_res.status_code == 200
            cfg_data = cfg_res.json()["config"]
            assert cfg_data["metadata_merge_case_duplicates"] is True
            assert cfg_data["metadata_taxonomy_case_modes"]["tag"] == "lowercase"
            assert cfg_data["metadata_taxonomy_case_modes"]["genre"] == "title"
            assert cfg_data["metadata_taxonomy_case_modes"]["mood"] == "none"

            sum_res = await client.get("/admin/api/metadata/summary", headers=admin_headers)
            assert sum_res.status_code == 200
            assert sum_res.json()["config"]["metadata_merge_case_duplicates"] is True

            meta_page = await client.get("/metadata", headers=admin_headers)
            assert meta_page.status_code == 200
            assert "/settings#metadata-rules-settings" in meta_page.text
            assert "meta-merge-case-dups" not in meta_page.text
            assert "btn-save-normalization" not in meta_page.text

            settings_page = await client.get("/settings", headers=admin_headers)
            assert settings_page.status_code == 200
            assert "metadata_merge_case_duplicates" in settings_page.text
            assert "metadata_clear_isbn10" in settings_page.text
            assert "mcm-tag" in settings_page.text
    finally:
        settings.config_path = orig_cfg_path
        settings.metadata_rules_enabled = orig_enabled
        settings.metadata_rules_writeback_enabled = orig_wb
        settings.metadata_taxonomy_case_modes = orig_modes
        settings.metadata_merge_case_duplicates = orig_merge


def test_memory_page_cache_byte_cap_eviction():
    from app.services.image_compressor import MemoryPageCache

    cache = MemoryPageCache(max_items=50, max_bytes=1024)
    cache.set("k1", b"a" * 600, "image/webp")
    cache.set("k2", b"b" * 600, "image/webp")
    # k1 must be evicted so total bytes stays <= 1024
    assert cache.get("k1") is None
    assert cache.get("k2") is not None
    stats = cache.get_stats()
    assert stats["total_bytes"] == 600
    assert stats["max_bytes"] == 1024


def test_canonicalize_book_raw_does_not_mutate_input():
    from app.services.metadata_rules import _canonicalize_book_raw

    orig_tags = ["old-tag"]
    raw = {
        "id": 1,
        "metadata": {
            "title": "Sample",
            "tags": orig_tags,
            "authors": [{"name": "Alice", "role": "writer"}],
            "genres": ["Drama"],
            "moods": [],
            "description": "Line 1",
        },
    }
    before = {
        "authors": [{"name": "Alice", "role": "writer"}],
        "tags": ["old-tag"],
        "genres": ["Drama"],
        "moods": [],
        "publisher": "",
        "language": "",
        "description": "Line 1",
        "age_rating": None,
        "content_rating": None,
    }
    after = {
        **before,
        "tags": ["new-tag"],
        "description": "Line 1\n\nLine 2",
    }

    transformed = _canonicalize_book_raw(raw, before, after)
    assert raw["metadata"]["tags"] == ["old-tag"]
    assert raw["metadata"]["description"] == "Line 1"
    assert transformed["metadata"]["tags"] == ["new-tag"]
    assert transformed["metadata"]["description"] == "Line 1\n\nLine 2"


@pytest.mark.asyncio
async def test_push_writebacks_consolidates_case_only_renames_when_grimmory_preserves_old_case(tmp_path, monkeypatch):
    test_db = Database(str(tmp_path / "case_consolidate.db"))
    await test_db.connect()
    svc = MetadataRuleService(test_db)

    await test_db.upsert_libraries([{"id": 1, "name": "Lib1", "paths": [{"path": "/lib1"}]}])
    await test_db.upsert_series_batch([
        {"id": "1-cc", "library_id": 1, "name": "CC Series", "slug": "cc-series", "books_count": 1, "raw_json": "{}"},
    ])
    raw_book = {"id": 501, "metadata": {"title": "Book 1", "tags": ["Fantasy", "Action"], "categories": ["Light Novel"]}}
    await test_db.upsert_books_batch([
        {"id": 501, "series_id": "1-cc", "library_id": 1, "name": "Book 1", "raw_json": json.dumps(raw_book)},
    ])

    consolidate_calls = []

    async def _mock_update_meta(book_id, metadata, clear_flags=None, replace_mode="REPLACE_WHEN_PROVIDED", token=None):
        # Simulate Grimmory/MariaDB preserving existing uppercase tag/category rows
        return {
            "id": book_id,
            "metadata": {
                "tags": ["Fantasy", "Action"],
                "categories": ["Light Novel"],
            },
        }

    async def _mock_consolidate(metadata_type, values_to_merge, target_values, token=None):
        consolidate_calls.append((metadata_type, list(values_to_merge), list(target_values)))

    monkeypatch.setattr(grimmory_client, "update_book_metadata", _mock_update_meta)
    monkeypatch.setattr(grimmory_client, "consolidate_metadata", _mock_consolidate)

    written, errs = await svc.push_writebacks(
        [(501, {"tags": ["fantasy", "action"], "categories": ["light novel"]}, {}, raw_book)],
        token="tok",
        base_delay=0.0,
    )
    assert written == 1
    assert errs == 0
    assert ("tags", ["Fantasy"], ["fantasy__gpcase"]) in consolidate_calls
    assert ("tags", ["fantasy__gpcase"], ["fantasy"]) in consolidate_calls
    assert ("tags", ["Action"], ["action__gpcase"]) in consolidate_calls
    assert ("tags", ["action__gpcase"], ["action"]) in consolidate_calls
    assert ("categories", ["Light Novel"], ["light novel__gpcase"]) in consolidate_calls
    assert ("categories", ["light novel__gpcase"], ["light novel"]) in consolidate_calls
    # Verify hop 1 precedes hop 2 for each renamed term
    assert consolidate_calls.index(("tags", ["Fantasy"], ["fantasy__gpcase"])) < consolidate_calls.index(
        ("tags", ["fantasy__gpcase"], ["fantasy"])
    )


def test_detect_grimmory_case_mismatches_scalar_publisher_and_language():
    from app.services.metadata_rules import _detect_grimmory_case_mismatches

    mismatches = _detect_grimmory_case_mismatches(
        {"publisher": "yen press", "language": "en"},
        {"metadata": {"publisher": "Yen Press", "language": "EN"}},
    )
    assert ("publishers", "Yen Press", "yen press") in mismatches
    assert ("languages", "EN", "en") in mismatches


@pytest.mark.asyncio
async def test_push_writebacks_propagates_consolidation_error_and_preserves_upstream_casing(tmp_path, monkeypatch):
    test_db = Database(str(tmp_path / "case_consolidate_err.db"))
    await test_db.connect()
    svc = MetadataRuleService(test_db)

    await test_db.upsert_libraries([{"id": 1, "name": "Lib1", "paths": [{"path": "/lib1"}]}])
    await test_db.upsert_series_batch([
        {"id": "1-cc2", "library_id": 1, "name": "CC2 Series", "slug": "cc2-series", "books_count": 1, "raw_json": "{}"},
    ])
    orig_book = {"id": 502, "metadata": {"title": "Book 2", "tags": ["Fantasy"], "categories": ["Light Novel"]}}
    desired_up = {"id": 502, "metadata": {"title": "Book 2", "tags": ["fantasy"], "categories": ["light novel"]}}
    await test_db.upsert_books_batch([
        {"id": 502, "series_id": "1-cc2", "library_id": 1, "name": "Book 2", "raw_json": json.dumps(orig_book)},
    ])

    async def _mock_update_meta(book_id, metadata, clear_flags=None, replace_mode="REPLACE_WHEN_PROVIDED", token=None):
        return {
            "id": book_id,
            "metadata": {
                "tags": ["Fantasy"],
                "categories": ["light novel"],
            },
        }

    async def _mock_consolidate(metadata_type, values_to_merge, target_values, token=None):
        raise RuntimeError("boom consolidate")

    monkeypatch.setattr(grimmory_client, "update_book_metadata", _mock_update_meta)
    monkeypatch.setattr(grimmory_client, "consolidate_metadata", _mock_consolidate)

    written, errs = await svc.push_writebacks(
        [(502, {"tags": ["fantasy"], "categories": ["light novel"]}, {}, desired_up)],
        token="tok",
        base_delay=0.0,
    )
    assert written == 1
    assert errs == 1
    assert svc.status["error_count"] == 1

    async with test_db.get_db() as conn:
        cur = await conn.execute("SELECT upstream_raw_json FROM books WHERE id = 502")
        row = await cur.fetchone()
    saved_up = json.loads(row[0])
    # Failed field keeps Grimmory's actual returned casing so next run retries
    assert saved_up["metadata"]["tags"] == ["Fantasy"]
    # Non-failed field keeps updated casing
    assert saved_up["metadata"]["categories"] == ["light novel"]


@pytest.mark.asyncio
async def test_apply_all_rules_reconciles_live_grimmory_facets_even_with_stale_lowercase_upstream(tmp_path, monkeypatch):
    test_db = Database(str(tmp_path / "facet_reconcile.db"))
    await test_db.connect()
    svc = MetadataRuleService(test_db)

    await test_db.upsert_libraries([{"id": 1, "name": "Lib1", "paths": [{"path": "/lib1"}]}])
    await test_db.upsert_series_batch([
        {"id": "1-fr", "library_id": 1, "name": "FR Series", "slug": "fr-series", "books_count": 1, "raw_json": "{}"},
    ])
    # Simulate poisoned upstream_raw_json that already has lowercase tags while Grimmory still has uppercase
    already_lower = {"id": 601, "metadata": {"title": "Book FR", "tags": ["fantasy", "action"]}}
    await test_db.upsert_books_batch([
        {
            "id": 601,
            "series_id": "1-fr",
            "library_id": 1,
            "name": "Book FR",
            "raw_json": json.dumps(already_lower),
        },
    ])
    async with test_db.write_db() as conn:
        await conn.execute(
            "UPDATE books SET upstream_raw_json = ? WHERE id = 601",
            (json.dumps(already_lower),),
        )
        await conn.commit()

    monkeypatch.setattr(
        settings,
        "metadata_taxonomy_case_modes",
        {
            "tag": "lowercase",
            "genre": "none",
            "mood": "none",
            "publisher": "none",
            "language": "none",
            "author": "none",
        },
    )
    monkeypatch.setattr(settings, "metadata_merge_case_duplicates", True)

    async def _mock_get_facet(facet_name, token=None):
        if facet_name == "tag":
            # "Fantasy" has no exact lowercase sibling -> 2-hop rename
            # "Action" coexists with exact "action" -> single-hop merge
            return [("Fantasy", 5), ("Action", 2), ("action", 3)]
        return []

    consolidate_calls = []

    async def _mock_consolidate(metadata_type, values_to_merge, target_values, token=None):
        consolidate_calls.append((metadata_type, list(values_to_merge), list(target_values)))

    monkeypatch.setattr(grimmory_client, "get_book_facet", _mock_get_facet)
    monkeypatch.setattr(grimmory_client, "consolidate_metadata", _mock_consolidate)

    res = await svc.apply_all_rules(writeback=True, token="tok")
    assert res["status"] == "completed"
    assert res["written_back_books"] == 0
    assert res["error_count"] == 0

    # Two-hop rename for "Fantasy" -> "fantasy"
    assert ("tags", ["Fantasy"], ["fantasy__gpcase"]) in consolidate_calls
    assert ("tags", ["fantasy__gpcase"], ["fantasy"]) in consolidate_calls
    assert consolidate_calls.index(("tags", ["Fantasy"], ["fantasy__gpcase"])) < consolidate_calls.index(
        ("tags", ["fantasy__gpcase"], ["fantasy"])
    )
    # Single-hop merge for "Action" -> "action" because exact "action" already exists
    assert ("tags", ["Action"], ["action"]) in consolidate_calls
    assert ("tags", ["Action"], ["action__gpcase"]) not in consolidate_calls


@pytest.mark.asyncio
async def test_clear_isbn10_rule_engine_service_and_api(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, patch
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from unittest.mock import AsyncMock, patch

    from app.routers.admin_metadata import get_admin_metadata_router
    from app.services.metadata_rules import evaluate_book_rules, merge_writeback_into_upstream

    monkeypatch.setattr(settings, "metadata_clear_isbn10", False)

    # 1. Pure rule evaluation with clear_isbn10=True keeps isbn13 and emits clearFlags.isbn10
    raw = {
        "id": 101,
        "metadata": {
            "title": "Sample Book",
            "isbn10": "123456789X",
            "isbn13": "9781234567897",
            "publisher": "Test Press",
        },
    }
    res_keep = evaluate_book_rules(raw, 1, [], clear_isbn10=False)
    assert res_keep["changed"] is False
    assert res_keep["before"]["isbn10"] == "123456789X"
    assert res_keep["after"]["isbn10"] == "123456789X"
    assert "isbn10" not in res_keep["writeback_clear_flags"]

    res_clear = evaluate_book_rules(raw, 1, [], clear_isbn10=True)
    assert res_clear["changed"] is True
    assert res_clear["after"]["isbn10"] == ""
    assert "isbn10" not in res_clear["transformed_raw"]["metadata"]
    assert res_clear["transformed_raw"]["metadata"]["isbn13"] == "9781234567897"
    assert res_clear["writeback_metadata"] == {"isbn10": ""}
    assert res_clear["writeback_clear_flags"] == {"isbn10": True}

    updated_up = merge_writeback_into_upstream(
        raw, res_clear["writeback_metadata"], res_clear["writeback_clear_flags"]
    )
    assert "isbn10" not in updated_up["metadata"]
    assert updated_up["metadata"]["isbn13"] == "9781234567897"

    # 2. End-to-end DB + service + HTTP API tests
    db = Database(str(tmp_path / "isbn10.db"))
    await db.connect()
    await db.upsert_libraries([
        {"id": 1, "name": "Lib One", "paths": []},
        {"id": 2, "name": "Lib Two", "paths": []},
    ])
    await db.upsert_series_batch([
        {"id": "1-s1", "library_id": 1, "name": "S1", "slug": "s1", "books_count": 1},
        {"id": "2-s2", "library_id": 2, "name": "S2", "slug": "s2", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 11,
            "series_id": "1-s1",
            "library_id": 1,
            "name": "Book 11",
            "raw_json": json.dumps({"id": 11, "metadata": {"isbn10": "1111111111", "isbn13": "9781111111111"}}),
            "upstream_raw_json": json.dumps({"id": 11, "metadata": {"isbn10": "1111111111", "isbn13": "9781111111111"}}),
        },
        {
            "id": 22,
            "series_id": "2-s2",
            "library_id": 2,
            "name": "Book 22",
            "raw_json": json.dumps({"id": 22, "metadata": {"isbn10": "2222222222", "isbn13": "9782222222222"}}),
            "upstream_raw_json": json.dumps({"id": 22, "metadata": {"isbn10": "2222222222", "isbn13": "9782222222222"}}),
        },
    ])

    summary = await db.get_taxonomy_summary()
    assert summary["isbn10_books_count"] == 2

    svc = MetadataRuleService(db)
    dry = await svc.clear_isbn10_books(writeback=True, library_id=1, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["matched_books"] == 1
    assert dry["cleared_books"] == 0

    wb_calls = []

    async def _fake_update(book_id, metadata, token=None, clear_flags=None):
        wb_calls.append((book_id, metadata, clear_flags))
        return {"id": book_id, "metadata": {"isbn10": None}}

    monkeypatch.setattr(grimmory_client, "update_book_metadata", _fake_update)

    from datetime import datetime, timedelta, timezone
    from app.models.internal import UserSession

    app = FastAPI()
    app.include_router(get_admin_metadata_router(db, svc))
    admin = UserSession(
        user_id=1,
        username="admin",
        token="tok-admin",
        is_admin=True,
        assigned_library_ids=[],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    with (
        patch("app.routers.admin_metadata.require_admin_session", new=AsyncMock(return_value=admin)),
        patch("app.routers.admin_metadata.AuthService.get_current_user_optional", new=AsyncMock(return_value=admin)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Verify /metadata renders one-shot ISBN-10 cleanup controls (setting lives in /settings)
            html = await client.get("/metadata")
            assert html.status_code == 200
            assert "btn-clear-isbn10-local" in html.text
            assert "btn-clear-isbn10-grimmory" in html.text
            assert "meta-clear-isbn10" not in html.text or "meta-clear-isbn10-lib" in html.text

            # Proxy-only clear on library 1 leaves library 2 untouched and skips upstream writeback
            r_local = await client.post(
                "/admin/api/metadata/clear-isbn10",
                json={"writeback": False, "library_id": 1},
            )
            assert r_local.status_code == 200
            assert r_local.json()["cleared_books"] == 1
            assert wb_calls == []
            b11 = await db.get_book_by_id(11)
            b11_meta = json.loads(b11["raw_json"])["metadata"]
            assert "isbn10" not in b11_meta
            assert b11_meta["isbn13"] == "9781111111111"

            # Grimmory writeback clear on library 2 calls clearFlags={"isbn10": True}
            r_wb = await client.post(
                "/admin/api/metadata/clear-isbn10",
                json={"writeback": True, "library_id": 2},
            )
            assert r_wb.status_code == 200
            assert r_wb.json()["cleared_books"] == 1
            assert r_wb.json()["written_back_books"] == 1
            assert wb_calls == [(22, {"isbn10": ""}, {"isbn10": True})]
            b22 = await db.get_book_by_id(22)
            assert "isbn10" not in json.loads(b22["raw_json"])["metadata"]
            assert "isbn10" not in json.loads(b22["upstream_raw_json"])["metadata"]

            summary_after = await db.get_taxonomy_summary()
            assert summary_after["isbn10_books_count"] == 0

            # Toggle persistent config flag
            orig_cfg = settings.config_path
            monkeypatch.setattr(settings, "config_path", str(tmp_path / "cfg_isbn10.json"))
            cfg_res = await client.post(
                "/admin/api/metadata/config",
                json={"metadata_clear_isbn10": True},
            )
            assert cfg_res.status_code == 200
            assert cfg_res.json()["config"]["metadata_clear_isbn10"] is True
            monkeypatch.setattr(settings, "config_path", orig_cfg)

    await db.close()


@pytest.mark.asyncio
async def test_metadata_rules_bulk_actions_filtered_preview_and_qol_ui(tmp_path, monkeypatch):
    """Verify bulk rule actions, preview include_normalization/rule_id/search filters, and QoL UI markup."""
    from unittest.mock import AsyncMock, patch
    from fastapi import FastAPI
    from app.routers.admin_metadata import get_admin_metadata_router
    from app.services.metadata_rules import MetadataRuleService

    db = Database(str(tmp_path / "rules_qol.db"))
    await db.connect()
    await db.upsert_libraries([
        {"id": 1, "name": "Manga", "paths": [{"path": "/manga"}]},
        {"id": 2, "name": "Novels", "paths": [{"path": "/novels"}]},
    ])
    await db.upsert_series_batch([
        {"id": "1-m", "library_id": 1, "name": "Alpha Series", "slug": "alpha", "books_count": 1},
        {"id": "2-n", "library_id": 2, "name": "Beta Series", "slug": "beta", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 101,
            "series_id": "1-m",
            "library_id": 1,
            "name": "Alpha Vol 1",
            "number": 1.0,
            "raw_json": json.dumps({"id": 101, "metadata": {"title": "Alpha Vol 1", "tags": ["SciFi"], "isbn10": "1111111111"}}),
            "upstream_raw_json": json.dumps({"id": 101, "metadata": {"title": "Alpha Vol 1", "tags": ["SciFi"], "isbn10": "1111111111"}}),
        },
        {
            "id": 202,
            "series_id": "2-n",
            "library_id": 2,
            "name": "Beta Vol 1",
            "number": 1.0,
            "raw_json": json.dumps({"id": 202, "metadata": {"title": "Beta Vol 1", "tags": ["Fantasy"]}}),
            "upstream_raw_json": json.dumps({"id": 202, "metadata": {"title": "Beta Vol 1", "tags": ["Fantasy"]}}),
        },
    ])

    r1 = await db.create_metadata_rule({
        "name": "Expand SciFi",
        "enabled": True,
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "SciFi",
        "action": "alias",
        "target_value": "Science Fiction",
    })
    r2 = await db.create_metadata_rule({
        "name": "Tag Fantasy",
        "enabled": True,
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "Fantasy",
        "action": "move_to",
        "target_field": "genre",
    })

    rules_file = tmp_path / "metadata_rules.json"
    monkeypatch.setattr(settings, "rules_path", str(rules_file))
    monkeypatch.setattr(settings, "metadata_clear_isbn10", True)
    monkeypatch.setattr(settings, "metadata_taxonomy_case_modes", {"tag": "lowercase"})

    svc = MetadataRuleService(db)
    app = FastAPI()
    app.include_router(get_admin_metadata_router(db, svc))

    admin = UserSession(
        user_id=1,
        username="admin",
        token="tok-admin",
        is_admin=True,
        assigned_library_ids=[],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    with (
        patch("app.routers.admin_metadata.require_admin_session", new=AsyncMock(return_value=admin)),
        patch("app.routers.admin_metadata.AuthService.get_current_user_optional", new=AsyncMock(return_value=admin)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Verify QoL controls render and zero inline onclick=
            page_res = await client.get("/metadata")
            assert page_res.status_code == 200
            for marker in (
                "rules-search-input",
                "rules-bulk-bar",
                "rule-editor-modal",
                "btn-test-single-rule",
                "rule-template-select",
                "multi-term-builder-box",
                "preview-modal",
                "preview-filter-rule",
                "meta-source-datalist",
            ):
                assert marker in page_res.text, marker
            assert "onclick=" not in page_res.text.lower()
            js_text = Path("app/static/metadata.js").read_text(encoding="utf-8")
            assert "onclick=" not in js_text.lower()

            # 2. Preview with include_normalization=False excludes global casing/ISBN-10 noise
            draft_res = await client.post(
                "/admin/api/metadata/rules/preview",
                json={
                    "rules": [r1],
                    "limit": 10,
                    "include_normalization": False,
                },
            )
            assert draft_res.status_code == 200
            draft = draft_res.json()
            assert draft["affected_books"] == 1
            assert draft["sample_diffs"][0]["book_id"] == 101
            assert draft["sample_diffs"][0]["after"]["tags"] == ["Science Fiction"]
            assert draft["sample_diffs"][0]["after"]["isbn10"] == "1111111111"

            # 3. Preview with rule_id and search filters
            filt_res = await client.post(
                "/admin/api/metadata/rules/preview",
                json={"limit": 10, "rule_id": r2["id"], "search": "Beta"},
            )
            assert filt_res.status_code == 200
            filt = filt_res.json()
            assert filt["affected_books"] == 2
            assert filt["filtered_affected_books"] == 1
            assert [d["book_id"] for d in filt["sample_diffs"]] == [202]

            # 4. Bulk disable, set_library, enable, delete
            b_dis = await client.post(
                "/admin/api/metadata/rules/bulk",
                json={"action": "disable", "rule_ids": [r1["id"], r2["id"]]},
            )
            assert b_dis.status_code == 200
            assert b_dis.json()["affected"] == 2
            assert all(not r["enabled"] for r in b_dis.json()["rules"])

            b_lib = await client.post(
                "/admin/api/metadata/rules/bulk",
                json={"action": "set_library", "rule_ids": [r1["id"]], "library_id": 2},
            )
            assert b_lib.status_code == 200
            updated_r1 = next(r for r in b_lib.json()["rules"] if r["id"] == r1["id"])
            assert updated_r1["library_id"] == 2

            b_en = await client.post(
                "/admin/api/metadata/rules/bulk",
                json={"action": "enable", "rule_ids": [r1["id"]]},
            )
            assert b_en.status_code == 200
            assert next(r for r in b_en.json()["rules"] if r["id"] == r1["id"])["enabled"] is True

            b_del = await client.post(
                "/admin/api/metadata/rules/bulk",
                json={"action": "delete", "rule_ids": [r1["id"], r2["id"]]},
            )
            assert b_del.status_code == 200
            assert b_del.json()["affected"] == 2
            assert b_del.json()["rules"] == []
            assert rules_file.exists()

    await db.close()


def test_merge_metadata_rules_engine_and_evaluation_parity():
    """Verify safe rule merging semantics, conflict guards, idempotency, and evaluation parity."""
    from app.services.metadata_rules import merge_metadata_rules

    def _rule(rid, **kwargs):
        base = {
            "id": rid,
            "name": f"Rule {rid}",
            "enabled": True,
            "source_field": "publisher",
            "match_type": "case_insensitive",
            "match_pattern": "foo",
            "action": "alias",
            "target_field": None,
            "target_value": "Kodansha USA",
            "age_rating": None,
            "content_rating": None,
            "age_rating_mode": "max",
            "library_id": None,
            "stop_on_match": False,
            "conditions": [],
        }
        base.update(kwargs)
        return base

    # 1. Core alias merge + chaining + redundant branch + unrelated intervening rule
    rules = [
        _rule(1, match_pattern="Kodansha Comics", target_value="Kodansha USA"),
        _rule(2, match_pattern="VIZ", target_value="VIZ Media"),
        _rule(3, match_pattern="Kodansha Manga", target_value="Kodansha USA"),
        _rule(4, match_pattern="Kodansha US", target_value="Kodansha USA"),
        _rule(5, match_pattern="kodansha comics", target_value="Kodansha USA"),
    ]
    res = merge_metadata_rules(rules, merge_same_outcome=True)
    assert res["original_count"] == 5
    assert res["merged_count"] == 2
    assert res["removed_count"] == 3
    merged_k = res["rules"][0]
    assert merged_k["id"] == 1
    assert merged_k["match_type"] == "regex"
    assert merged_k["match_pattern"] == "^(?:Kodansha Comics|Kodansha Manga|Kodansha US)$"
    assert "Kodansha Comics / Kodansha Manga / Kodansha US" in merged_k["name"]
    assert res["rules"][1]["id"] == 2

    # Idempotency
    res2 = merge_metadata_rules(res["rules"], merge_same_outcome=True)
    assert res2["merged_groups"] == []
    assert res2["removed_count"] == 0

    # Evaluation parity before vs after merge
    sample_books = [
        {"id": 1, "metadata": {"title": "A", "publisher": "Kodansha Comics"}},
        {"id": 2, "metadata": {"title": "B", "publisher": "kodansha manga"}},
        {"id": 3, "metadata": {"title": "C", "publisher": "Kodansha US"}},
        {"id": 4, "metadata": {"title": "D", "publisher": "Kodansha Comics Press"}},
        {"id": 5, "metadata": {"title": "E", "publisher": "VIZ"}},
    ]
    for book in sample_books:
        before = evaluate_book_rules(book, 1, rules, case_modes={}, merge_case_duplicates=False, clear_isbn10=False)
        after = evaluate_book_rules(book, 1, res["rules"], case_modes={}, merge_case_duplicates=False, clear_isbn10=False)
        assert before["after"] == after["after"]

    # 2. Chaining into an already-merged regex + redundant literal absorbed
    existing_regex = [
        _rule(10, match_type="regex", match_pattern="^(?:Kodansha Comics|Kodansha Manga)$"),
        _rule(11, match_pattern="Kodansha Comics"),
        _rule(12, match_pattern="Kodansha US"),
    ]
    chained = merge_metadata_rules(existing_regex)
    assert chained["merged_count"] == 1
    assert chained["rules"][0]["match_pattern"] == "^(?:Kodansha Comics|Kodansha Manga|Kodansha US)$"

    # 3. Regex metacharacter escaping
    escaped_res = merge_metadata_rules([
        _rule(20, source_field="tag", match_pattern="18+", action="set_age_rating", target_value=None, age_rating=18),
        _rule(21, source_field="tag", match_pattern="(Adult)", action="set_age_rating", target_value=None, age_rating=18),
        _rule(22, source_field="tag", match_pattern="VIZ Media, LLC.", action="set_age_rating", target_value=None, age_rating=18),
    ])
    assert escaped_res["merged_count"] == 1
    assert escaped_res["rules"][0]["match_pattern"] == r"^(?:18\+|\(Adult\)|VIZ Media, LLC\.)$"
    for tag_val in ("18+", "(Adult)", "VIZ Media, LLC."):
        ev = evaluate_book_rules(
            {"id": 1, "metadata": {"tags": [tag_val]}},
            1,
            escaped_res["rules"],
            case_modes={},
            merge_case_duplicates=False,
            clear_isbn10=False,
        )
        assert ev["after"]["age_rating"] == 18

    # 4. Exact duplicate removal (exact, not_exists, matches_book_authors)
    dup_res = merge_metadata_rules([
        _rule(30, source_field="tag", match_type="exact", match_pattern="NSFW", action="remove", target_value=None),
        _rule(31, source_field="tag", match_type="exact", match_pattern="NSFW", action="remove", target_value=None),
        _rule(32, source_field="language", match_type="not_exists", match_pattern="*", action="add_to", target_field="language", target_value="en"),
        _rule(33, source_field="language", match_type="not_exists", match_pattern="*", action="add_to", target_field="language", target_value="en"),
        _rule(34, source_field="tag", match_type="matches_book_authors", match_pattern="*", action="remove", target_value=None),
        _rule(35, source_field="tag", match_type="matches_book_authors", match_pattern="*", action="remove", target_value=None),
    ])
    assert dup_res["merged_count"] == 3
    assert dup_res["duplicates_removed"] == 3

    # 5. Non-merging safety guards
    non_merge_cases = [
        # Different library_id
        [_rule(40, match_pattern="A", library_id=1), _rule(41, match_pattern="B", library_id=2)],
        # Different enabled
        [_rule(42, match_pattern="A", enabled=True), _rule(43, match_pattern="B", enabled=False)],
        # Different stop_on_match
        [_rule(44, match_pattern="A", stop_on_match=True), _rule(45, match_pattern="B", stop_on_match=False)],
        # Different conditions
        [
            _rule(46, match_pattern="A", conditions=[{"source_field": "tag", "match_type": "case_insensitive", "match_pattern": "manga"}]),
            _rule(47, match_pattern="B", conditions=[]),
        ],
        # Different target_value
        [_rule(48, match_pattern="A", target_value="X"), _rule(49, match_pattern="B", target_value="Y")],
        # Distinct case-sensitive exact rules
        [_rule(50, match_type="exact", match_pattern="Foo"), _rule(51, match_type="exact", match_pattern="Bar")],
        # Backslash in target_value
        [_rule(52, match_pattern="A", target_value=r"Pub\1"), _rule(53, match_pattern="B", target_value=r"Pub\1")],
        # Ungrouped alternation regex ^foo|bar$
        [_rule(54, match_type="regex", match_pattern="^foo|bar$"), _rule(55, match_pattern="baz")],
        # Intervening conflict: a -> x, x -> y, b -> x
        [
            _rule(56, source_field="tag", match_pattern="a", target_value="x"),
            _rule(57, source_field="tag", match_pattern="x", target_value="y"),
            _rule(58, source_field="tag", match_pattern="b", target_value="x"),
        ],
    ]
    for case in non_merge_cases:
        out = merge_metadata_rules(case, merge_same_outcome=True)
        assert out["removed_count"] == 0, case

    # 6. contains & description merging + parity
    contains_rm = merge_metadata_rules([
        _rule(60, source_field="tag", match_type="contains", match_pattern="scanlat", action="remove", target_value=None),
        _rule(61, source_field="tag", match_type="contains", match_pattern="watermark", action="remove", target_value=None),
    ])
    assert contains_rm["rules"][0]["match_pattern"] == "(?:scanlat|watermark)"

    contains_alias = merge_metadata_rules([
        _rule(62, source_field="publisher", match_type="contains", match_pattern="kodansha", action="alias", target_value="Kodansha USA"),
        _rule(63, source_field="publisher", match_type="contains", match_pattern="kōdansha", action="alias", target_value="Kodansha USA"),
    ])
    assert contains_alias["rules"][0]["match_pattern"] == "^.*(?:kodansha|kōdansha).*$"
    ca_book = {"id": 1, "metadata": {"publisher": "Published by Kodansha Ltd."}}
    assert (
        evaluate_book_rules(ca_book, 1, contains_alias["rules"], case_modes={}, merge_case_duplicates=False, clear_isbn10=False)["after"]["publisher"]
        == "Kodansha USA"
    )

    desc_rules = [
        _rule(64, source_field="description", match_type="case_insensitive", match_pattern="line one", action="remove", target_value=None),
        _rule(65, source_field="description", match_type="case_insensitive", match_pattern="line two", action="remove", target_value=None),
    ]
    desc_merged = merge_metadata_rules(desc_rules)
    assert desc_merged["rules"][0]["match_pattern"] == r"^\s*(?:line one|line two)\s*$"
    d_book = {"id": 1, "metadata": {"description": "  Line One  \nKeep me\nLINE TWO"}}
    assert (
        evaluate_book_rules(d_book, 1, desc_rules, case_modes={}, merge_case_duplicates=False, clear_isbn10=False)["after"]
        == evaluate_book_rules(d_book, 1, desc_merged["rules"], case_modes={}, merge_case_duplicates=False, clear_isbn10=False)["after"]
    )

    # 7. Subset target_rule_ids only merges eligible IDs
    subset_res = merge_metadata_rules(
        [
            _rule(70, match_pattern="Kodansha Comics"),
            _rule(71, match_pattern="Kodansha Manga"),
            _rule(72, match_pattern="Kodansha US"),
        ],
        target_rule_ids={71, 72},
    )
    assert subset_res["merged_count"] == 2
    assert subset_res["rules"][0]["id"] == 70
    assert subset_res["rules"][1]["id"] == 71
    assert subset_res["rules"][1]["match_pattern"] == "^(?:Kodansha Manga|Kodansha US)$"


@pytest.mark.asyncio
async def test_metadata_rules_merge_api_auto_merge_and_ui(tmp_path, monkeypatch):
    """Verify /rules/merge dry_run & apply, auto_merge on create/import, and UI markup invariants."""
    from unittest.mock import AsyncMock, patch
    from fastapi import FastAPI
    from app.routers.admin_metadata import get_admin_metadata_router
    from app.services.metadata_rules import MetadataRuleService

    db = Database(str(tmp_path / "rules_merge.db"))
    await db.connect()

    rules_file = tmp_path / "metadata_rules.json"
    monkeypatch.setattr(settings, "rules_path", str(rules_file))

    svc = MetadataRuleService(db)
    app = FastAPI()
    app.include_router(get_admin_metadata_router(db, svc))

    admin = UserSession(
        user_id=1,
        username="admin",
        token="tok-admin",
        is_admin=True,
        assigned_library_ids=[],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    with (
        patch("app.routers.admin_metadata.require_admin_session", new=AsyncMock(return_value=admin)),
        patch("app.routers.admin_metadata.AuthService.get_current_user_optional", new=AsyncMock(return_value=admin)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # UI markers + zero inline onclick=
            page = await client.get("/metadata")
            assert page.status_code == 200
            for marker in ("btn-merge-rules", "btn-rules-bulk-merge", "rule-merge-modal", "rule-auto-merge"):
                assert marker in page.text, marker
            assert "onclick=" not in page.text.lower()
            assert "onclick=" not in Path("app/static/metadata.js").read_text(encoding="utf-8").lower()

            # Backwards-compatible create (auto_merge defaults to False)
            c1 = await client.post("/admin/api/metadata/rules", json={
                "name": "K1",
                "source_field": "publisher",
                "match_type": "case_insensitive",
                "match_pattern": "Kodansha Comics",
                "action": "alias",
                "target_value": "Kodansha USA",
            })
            assert c1.status_code == 201
            assert c1.json()["merged"] is False
            r1_id = c1.json()["rule"]["id"]

            c2 = await client.post("/admin/api/metadata/rules", json={
                "name": "K2",
                "source_field": "publisher",
                "match_type": "case_insensitive",
                "match_pattern": "Kodansha Manga",
                "action": "alias",
                "target_value": "Kodansha USA",
            })
            assert c2.status_code == 201
            r2_id = c2.json()["rule"]["id"]
            assert r2_id != r1_id

            c3 = await client.post("/admin/api/metadata/rules", json={
                "name": "K3",
                "source_field": "publisher",
                "match_type": "case_insensitive",
                "match_pattern": "Kodansha US",
                "action": "alias",
                "target_value": "Kodansha USA",
            })
            r3_id = c3.json()["rule"]["id"]

            # Dry-run merge does not mutate DB
            dry = await client.post("/admin/api/metadata/rules/merge", json={"dry_run": True})
            assert dry.status_code == 200
            assert dry.json()["removed_count"] == 2
            assert len(await db.get_metadata_rules()) == 3

            # Subset merge only merges r2 and r3
            sub = await client.post("/admin/api/metadata/rules/merge", json={
                "dry_run": False,
                "rule_ids": [r2_id, r3_id],
            })
            assert sub.status_code == 200
            assert sub.json()["removed_count"] == 1
            after_sub = await db.get_metadata_rules()
            assert [r["id"] for r in after_sub] == [r1_id, r2_id]
            assert after_sub[1]["match_pattern"] == "^(?:Kodansha Manga|Kodansha US)$"

            # Full merge preserves r1_id and writes rules file
            full = await client.post("/admin/api/metadata/rules/merge", json={"dry_run": False})
            assert full.status_code == 200
            assert full.json()["removed_count"] == 1
            after_full = await db.get_metadata_rules()
            assert len(after_full) == 1
            assert after_full[0]["id"] == r1_id
            assert after_full[0]["match_pattern"] == "^(?:Kodansha Comics|Kodansha Manga|Kodansha US)$"
            assert rules_file.exists()

            # Create with auto_merge=True merges into surviving rule or skips exact duplicate
            dup_c = await client.post("/admin/api/metadata/rules", json={
                "name": "Dup",
                "source_field": "publisher",
                "match_type": "case_insensitive",
                "match_pattern": "Kodansha Comics",
                "action": "alias",
                "target_value": "Kodansha USA",
                "auto_merge": True,
            })
            assert dup_c.status_code == 201
            assert dup_c.json()["merged"] is True
            assert dup_c.json()["merge_kind"] == "duplicate"
            assert dup_c.json()["rule"]["id"] == r1_id

            merge_c = await client.post("/admin/api/metadata/rules", json={
                "name": "K4",
                "source_field": "publisher",
                "match_type": "case_insensitive",
                "match_pattern": "Kodansha Europe",
                "action": "alias",
                "target_value": "Kodansha USA",
                "auto_merge": True,
            })
            assert merge_c.status_code == 201
            assert merge_c.json()["merged"] is True
            assert merge_c.json()["merge_kind"] == "same_outcome"
            assert merge_c.json()["rule"]["id"] == r1_id
            assert merge_c.json()["rule"]["match_pattern"] == "^(?:Kodansha Comics|Kodansha Manga|Kodansha US|Kodansha Europe)$"

            # Import with auto_merge=True merges imported rules automatically
            imp = await client.post("/admin/api/metadata/rules/import", json={
                "mode": "append",
                "auto_merge": True,
                "rules": [
                    {
                        "name": "Imp 1",
                        "source_field": "publisher",
                        "match_type": "case_insensitive",
                        "match_pattern": "Kodansha JP",
                        "action": "alias",
                        "target_value": "Kodansha USA",
                    },
                    {
                        "name": "Imp 2",
                        "source_field": "publisher",
                        "match_type": "case_insensitive",
                        "match_pattern": "Kodansha Digital",
                        "action": "alias",
                        "target_value": "Kodansha USA",
                    },
                ],
            })
            assert imp.status_code == 200
            assert imp.json()["removed_count"] == 2
            assert len(imp.json()["rules"]) == 1
            assert "Kodansha JP|Kodansha Digital" in imp.json()["rules"][0]["match_pattern"]

    await db.close()


def test_split_merged_rule_and_diagnostics_unit():
    """Verify split_merged_rule() and diagnose_metadata_rules() static/dead-rule checks."""
    from app.services.metadata_rules import diagnose_metadata_rules, split_merged_rule

    merged = {
        "id": 1,
        "name": "K",
        "enabled": True,
        "source_field": "publisher",
        "match_type": "regex",
        "match_pattern": r"^(?:Kodansha Comics|VIZ Media, LLC\.)$",
        "action": "alias",
        "target_field": None,
        "target_value": "Merged Pub",
        "age_rating": None,
        "content_rating": None,
        "age_rating_mode": "max",
        "library_id": None,
        "stop_on_match": False,
        "conditions": [],
    }
    split_out = split_merged_rule(merged)
    assert split_out is not None
    assert len(split_out) == 2
    assert split_out[0]["match_type"] == "case_insensitive"
    assert split_out[0]["match_pattern"] == "Kodansha Comics"
    assert split_out[1]["match_type"] == "case_insensitive"
    assert split_out[1]["match_pattern"] == "VIZ Media, LLC."

    assert split_merged_rule({**merged, "match_type": "case_insensitive", "match_pattern": "Solo"}) is None

    diag = diagnose_metadata_rules(
        [
            {"id": 1, "name": "A->B", "enabled": True, "source_field": "tag", "match_type": "case_insensitive", "match_pattern": "A", "action": "alias", "target_value": "B", "stop_on_match": False, "library_id": None},
            {"id": 2, "name": "B->A", "enabled": True, "source_field": "tag", "match_type": "case_insensitive", "match_pattern": "B", "action": "alias", "target_value": "A", "stop_on_match": False, "library_id": None},
            {"id": 3, "name": "Stop", "enabled": True, "source_field": "tag", "match_type": "contains", "match_pattern": "nsfw", "action": "set_age_rating", "age_rating": 18, "stop_on_match": True, "library_id": None},
            {"id": 4, "name": "Shadowed", "enabled": True, "source_field": "tag", "match_type": "case_insensitive", "match_pattern": "nsfw_art", "action": "remove", "stop_on_match": False, "library_id": None},
            {"id": 5, "name": "Dead", "enabled": True, "source_field": "tag", "match_type": "case_insensitive", "match_pattern": "nonexistent", "action": "remove", "stop_on_match": False, "library_id": None},
        ],
        match_counts_by_rule={1: 3, 2: 2, 3: 5, 4: 0, 5: 0},
    )
    kinds = {i["kind"] for i in diag["issues"]}
    assert "circular_alias" in kinds
    assert "shadowed_rule" in kinds
    assert "zero_matches" in kinds
    assert diag["summary"]["zero_match_rule_ids"] == [4, 5]


@pytest.mark.asyncio
async def test_metadata_qol_split_history_diagnostics_inspector_and_scoped_apply(tmp_path, monkeypatch):
    """Verify split, history/restore, diagnostics, book inspector, scoped apply, and UI markers."""
    from unittest.mock import AsyncMock, patch
    from fastapi import FastAPI
    from app.routers.admin_metadata import get_admin_metadata_router
    from app.services.metadata_rules import MetadataRuleService

    db = Database(str(tmp_path / "rules_qol_extra.db"))
    await db.connect()
    await db.upsert_libraries([
        {"id": 1, "name": "Manga", "paths": [{"path": "/manga"}]},
        {"id": 2, "name": "Novels", "paths": [{"path": "/novels"}]},
    ])
    await db.upsert_series_batch([
        {"id": "1-a", "library_id": 1, "name": "Series A", "slug": "series-a", "books_count": 1},
        {"id": "2-b", "library_id": 2, "name": "Series B", "slug": "series-b", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {
            "id": 11,
            "series_id": "1-a",
            "library_id": 1,
            "name": "Book A1",
            "number": 1.0,
            "raw_json": json.dumps({"id": 11, "metadata": {"title": "Book A1", "tags": ["scifi"], "publisher": "Kodansha Comics"}}),
            "upstream_raw_json": json.dumps({"id": 11, "metadata": {"title": "Book A1", "tags": ["scifi"], "publisher": "Kodansha Comics"}}),
        },
        {
            "id": 22,
            "series_id": "2-b",
            "library_id": 2,
            "name": "Book B1",
            "number": 1.0,
            "raw_json": json.dumps({"id": 22, "metadata": {"title": "Book B1", "tags": ["scifi"], "publisher": "Kodansha Manga"}}),
            "upstream_raw_json": json.dumps({"id": 22, "metadata": {"title": "Book B1", "tags": ["scifi"], "publisher": "Kodansha Manga"}}),
        },
    ])
    await db.upsert_target_provider_link(
        target_type="book",
        target_id="11",
        provider="mangabaka",
        external_id="mb-11",
        url="https://mangabaka.org/11",
        confidence=0.98,
        proposed_metadata={},
    )

    monkeypatch.setattr(settings, "rules_path", str(tmp_path / "metadata_rules.json"))
    monkeypatch.setattr(settings, "metadata_clear_isbn10", False)
    monkeypatch.setattr(settings, "metadata_merge_case_duplicates", False)
    monkeypatch.setattr(settings, "metadata_taxonomy_case_modes", {})

    r_merged = await db.create_metadata_rule({
        "name": "Kodansha Merged",
        "enabled": True,
        "source_field": "publisher",
        "match_type": "regex",
        "match_pattern": "^(?:Kodansha Comics|Kodansha Manga)$",
        "action": "alias",
        "target_value": "Kodansha USA",
    })
    r_tag = await db.create_metadata_rule({
        "name": "SciFi Tag",
        "enabled": True,
        "source_field": "tag",
        "match_type": "case_insensitive",
        "match_pattern": "scifi",
        "action": "alias",
        "target_value": "Science Fiction",
    })

    svc = MetadataRuleService(db)
    app = FastAPI()
    app.include_router(get_admin_metadata_router(db, svc))
    admin = UserSession(
        user_id=1,
        username="admin",
        token="tok-admin",
        is_admin=True,
        assigned_library_ids=[],
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    with (
        patch("app.routers.admin_metadata.require_admin_session", new=AsyncMock(return_value=admin)),
        patch("app.routers.admin_metadata.AuthService.get_current_user_optional", new=AsyncMock(return_value=admin)),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. UI markers + zero inline onclick=
            page = await client.get("/metadata")
            assert page.status_code == 200
            for marker in (
                "meta-apply-library",
                "btn-rule-diagnostics",
                "btn-rule-history",
                "tax-bulk-bar",
                "tab-panel-inspector",
                "regex-chips-editor",
                "btn-split-rule",
                "rule-diagnostics-modal",
                "rule-history-modal",
            ):
                assert marker in page.text, marker
            assert "onclick=" not in page.text.lower()
            assert "onclick=" not in Path("app/static/metadata.js").read_text(encoding="utf-8").lower()

            # 2. Scoped apply by library_id only updates library 1
            sc = await client.post("/admin/api/metadata/rules/apply", json={"writeback": False, "sync": True, "library_id": 1})
            assert sc.status_code == 200
            assert sc.json()["total_books"] == 1
            b11 = await db.get_book_for_inspection(11)
            b22 = await db.get_book_for_inspection(22)
            assert json.loads(b11["raw_json"])["metadata"]["publisher"] == "Kodansha USA"
            assert json.loads(b22["raw_json"])["metadata"]["publisher"] == "Kodansha Manga"

            # 3. Book inspector returns step-by-step trace & linked external providers
            insp = await client.get("/admin/api/metadata/inspect/11")
            assert insp.status_code == 200
            insp_data = insp.json()
            assert insp_data["book"]["id"] == 11
            assert len(insp_data["trace"]["steps"]) == 2
            assert insp_data["provider_links"]["book"][0]["provider"] == "mangabaka"

            # 4. Split merged rule records a snapshot and produces 2 rules at the same position
            sp = await client.post(f"/admin/api/metadata/rules/{r_merged['id']}/split")
            assert sp.status_code == 200
            assert sp.json()["split_count"] == 2
            assert len(sp.json()["rules"]) == 3
            assert sp.json()["rules"][0]["match_pattern"] == "Kodansha Comics"
            assert sp.json()["rules"][1]["match_pattern"] == "Kodansha Manga"

            # 5. History lists snapshot & restore rolls back cleanly
            hist = await client.get("/admin/api/metadata/rules/history")
            assert hist.status_code == 200
            snaps = hist.json()["snapshots"]
            assert len(snaps) >= 1
            snap_id = snaps[0]["id"]
            rest = await client.post(f"/admin/api/metadata/rules/history/{snap_id}/restore")
            assert rest.status_code == 200
            assert rest.json()["restored_count"] == 2

            # 6. Diagnostics detects zero-match rule
            await db.create_metadata_rule({
                "name": "Unused",
                "enabled": True,
                "source_field": "tag",
                "match_type": "case_insensitive",
                "match_pattern": "never-exists",
                "action": "remove",
            })
            diag = await client.post("/admin/api/metadata/rules/diagnostics", json={"include_catalog_scan": True})
            assert diag.status_code == 200
            assert len(diag.json()["summary"]["zero_match_rule_ids"]) == 1

            # 7. Scoped apply by rule_id updates book 22 without breaking other rules
            restored_tag_id = next(r["id"] for r in rest.json()["rules"] if r["match_pattern"] == "scifi")
            sr = await client.post("/admin/api/metadata/rules/apply", json={"writeback": False, "sync": True, "rule_id": restored_tag_id})
            assert sr.status_code == 200
            b22_after = await db.get_book_for_inspection(22)
            assert json.loads(b22_after["raw_json"])["metadata"]["tags"] == ["Science Fiction"]
            assert json.loads(b22_after["raw_json"])["metadata"]["publisher"] == "Kodansha USA"

    await db.close()









