import pytest
import logging
from datetime import datetime, timezone, timedelta
from httpx import ASGITransport, AsyncClient

from app.main import app, db
from app.models.internal import UserSession
from app.services.auth import AuthService
from app.services.log_buffer import RingBufferLogHandler, proxy_log_handler


def test_ring_buffer_caps_at_200_lines():
    """Verify that RingBufferLogHandler retains at most 200 lines."""
    handler = RingBufferLogHandler(capacity=200)
    formatter = logging.Formatter("%(message)s")
    handler.setFormatter(formatter)

    test_logger = logging.getLogger("test_buffer_logger")
    test_logger.addHandler(handler)
    test_logger.setLevel(logging.INFO)

    for i in range(250):
        test_logger.info(f"Log line {i}")

    logs = handler.get_logs()
    assert len(logs) == 200
    assert "Log line 50" in logs[0]
    assert "Log line 249" in logs[-1]

    handler.clear()
    assert len(handler.get_logs()) == 0


@pytest.mark.asyncio
async def test_ui_rework_pages_and_book_search():
    """Verify all reworked UI pages and book search API."""
    await db.connect()
    user_id = 901
    user = UserSession(
        user_id=user_id,
        username="ui_tester_admin",
        token="tok_ui_tester",
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    AuthService.cache_session(user)
    headers = {"Authorization": "Bearer tok_ui_tester"}
    cookies = {"admin_session": "tok_ui_tester"}

    # Setup dummy library, series, and books
    await db.upsert_libraries([{"id": 901, "name": "Manga Archive", "paths": []}])
    await db.upsert_series_batch([
        {"id": "901-berserk", "library_id": 901, "name": "Berserk", "slug": "berserk", "books_count": 2},
        {"id": "901-stormlight", "library_id": 901, "name": "The Stormlight Archive", "slug": "stormlight", "books_count": 1},
    ])
    await db.upsert_books_batch([
        {"id": 90101, "series_id": "901-berserk", "library_id": 901, "name": "Berserk Vol 1", "number": 1.0, "page_count": 210, "book_type": "CBZ"},
        {"id": 90102, "series_id": "901-berserk", "library_id": 901, "name": "Berserk Vol 2", "number": 2.0, "page_count": 220, "book_type": "CBZ"},
        {"id": 90103, "series_id": "901-stormlight", "library_id": 901, "name": "The Way of Kings", "number": 1.0, "page_count": 1007, "book_type": "EPUB", "file_size_kb": 4096},
    ])
    await db.upsert_user(user_id=user_id, username="ui_tester_admin", token="tok_ui_tester", is_admin=True, assigned_libraries=[901])
    await db.upsert_read_progress(user_id=user_id, book_id=90101, page=210, completed=True, read_date="2026-11-15T12:00:00Z")
    await db.upsert_read_progress(user_id=user_id, book_id=90103, page=1007, completed=True, read_date="2026-12-10T18:30:00Z")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies=cookies) as client:
        # 1. Main Dashboard (/admin & /dashboard)
        resp_dash = await client.get("/admin")
        assert resp_dash.status_code == 200
        assert "Query Books on Proxy" in resp_dash.text
        assert "book-search-input" in resp_dash.text
        assert "Stream page 1 in browser" not in resp_dash.text
        assert "book-status" not in resp_dash.text
        assert "calculateSingleBookPages" in resp_dash.text
        assert "syncBookProgress" in resp_dash.text
        assert "Calc Pages" in resp_dash.text
        assert "Pull" in resp_dash.text
        assert "Push" in resp_dash.text

        # 2. Stats Page (/stats & /admin/stats) & Pages Engine (/pages & /admin/pages)
        resp_stats = await client.get("/stats")
        assert resp_stats.status_code == 200
        assert "Catalog &amp; Bridge Statistics" in resp_stats.text or "Catalog & Bridge Statistics" in resp_stats.text
        assert "Libraries Breakdown" in resp_stats.text
        assert "Metadata Completeness" in resp_stats.text
        assert "Top Taxonomy Highlights" in resp_stats.text
        assert "Reading Insights Over Time" in resp_stats.text
        assert "Largest Series" in resp_stats.text
        assert "Largest Books" in resp_stats.text
        assert "Calculate Missing Pages Only" not in resp_stats.text
        assert "Calculation Task Status" not in resp_stats.text

        resp_stats_api = await client.get("/admin/api/stats", headers=headers)
        assert resp_stats_api.status_code == 200
        stats_json = resp_stats_api.json()["stats"]
        assert "libraries_breakdown" in stats_json
        assert "metadata_completeness" in stats_json
        assert "reading_activity" in stats_json
        assert "top_taxonomy" in stats_json
        assert "age_rating_distribution" in stats_json
        assert "largest_books" in stats_json and len(stats_json["largest_books"]) >= 1
        assert "largest_series" in stats_json and len(stats_json["largest_series"]) >= 1
        assert "reading_timeline" in stats_json and len(stats_json["reading_timeline"]) >= 2
        assert "recently_finished" in stats_json and len(stats_json["recently_finished"]) >= 2
        assert stats_json["books_count"] >= 3

        resp_pages = await client.get("/pages")
        assert resp_pages.status_code == 200
        assert "Page Calculation Engine" in resp_pages.text
        assert "Problematic Files & Calculation Errors" in resp_pages.text

        # 3. Users Page (/users & /admin/users)
        resp_users = await client.get("/users")
        assert resp_users.status_code == 200
        assert "Connected Users & Readers" in resp_users.text
        assert "ui_tester_admin" in resp_users.text

        # 4. Logs Page (/logs & /admin/logs)
        resp_logs = await client.get("/logs")
        assert resp_logs.status_code == 200
        assert "Live System & Background Sync Logs" in resp_logs.text
        assert "200 lines" in resp_logs.text

        # 5. Book Search API (/admin/api/books/search) by book title, series name, and ID
        resp_search = await client.get("/admin/api/books/search?query=Berserk", headers=headers)
        assert resp_search.status_code == 200
        search_data = resp_search.json()
        assert search_data["total"] >= 2
        assert any(b["id"] == 90101 for b in search_data["books"])
        assert any(b["name"] == "Berserk Vol 1" for b in search_data["books"])

        resp_series_search = await client.get("/admin/api/books/search?query=Stormlight", headers=headers)
        assert resp_series_search.status_code == 200
        series_search_data = resp_series_search.json()
        assert series_search_data["total"] == 1
        assert series_search_data["books"][0]["id"] == 90103
        assert series_search_data["books"][0]["file_size"] == 4096

        resp_id_search = await client.get("/admin/api/books/search?query=90103", headers=headers)
        assert resp_id_search.status_code == 200
        assert resp_id_search.json()["total"] == 1
        assert resp_id_search.json()["books"][0]["name"] == "The Way of Kings"

        # 6. Logs API (/admin/api/logs and /admin/api/logs/clear)
        resp_api_logs = await client.get("/admin/api/logs", headers=headers)
        assert resp_api_logs.status_code == 200
        logs_data = resp_api_logs.json()
        assert "sync_logs" in logs_data
        assert "read_sync_logs" in logs_data
        assert "proxy_logs" in logs_data

        resp_clear_logs = await client.post("/admin/api/logs/clear", json={"type": "all"}, headers=headers)
        assert resp_clear_logs.status_code == 200
        assert resp_clear_logs.json()["success"] is True
        # 7. Single Book Page Calculation & Progress Sync Endpoints
        from unittest.mock import AsyncMock, patch

        with patch("app.main.page_calculator.calculate_and_save_book", new=AsyncMock(return_value="updated")):
            resp_calc = await client.post("/admin/api/books/90101/calculate-pages", headers=headers)
            assert resp_calc.status_code == 200
            assert resp_calc.json()["status"] == "success"
            assert resp_calc.json()["book_id"] == 90101

            # Via /admin/api/calculate-pages with book_id
            resp_calc_via_body = await client.post("/admin/api/calculate-pages", json={"book_id": 90101}, headers=headers)
            assert resp_calc_via_body.status_code == 200
            assert resp_calc_via_body.json()["status"] == "success"

        resp_calc_404 = await client.post("/admin/api/books/999999/calculate-pages", headers=headers)
        assert resp_calc_404.status_code == 404

        # Read Progress Push
        with patch("app.clients.grimmory.grimmory_client.update_read_progress", new=AsyncMock(return_value=True)), \
             patch("app.clients.grimmory.grimmory_client.update_read_status", new=AsyncMock(return_value=True)), \
             patch("app.clients.grimmory.grimmory_client.update_koreader_progress", new=AsyncMock(return_value=True)):
            resp_push = await client.post(
                "/admin/api/books/90101/progress/push",
                json={"completed": True, "page": 210},
                headers=headers,
            )
            assert resp_push.status_code == 200
            assert resp_push.json()["status"] == "success"
            assert resp_push.json()["completed"] is True
            assert resp_push.json()["action"] == "push"

        # Read Progress Pull
        mock_grimmory_book = {
            "id": 90101,
            "readStatus": "READING",
            "cbxProgress": {"page": 55, "percentage": 25.0, "lastRead": "2026-11-02T10:00:00Z"},
        }
        with patch("app.clients.grimmory.grimmory_client.get_book", new=AsyncMock(return_value=mock_grimmory_book)):
            resp_pull = await client.post("/admin/api/books/90101/progress/pull", headers=headers)
            assert resp_pull.status_code == 200
            assert resp_pull.json()["status"] == "success"
            assert resp_pull.json()["completed"] is False
            assert resp_pull.json()["page"] == 55
            assert resp_pull.json()["action"] == "pull"


@pytest.mark.asyncio
async def test_favicon_and_responsive_header():
    """Verify Grimmory SVG favicon routes and responsive header markup."""
    await db.connect()
    user = UserSession(
        user_id=902,
        username="header_tester_admin",
        token="tok_header_tester",
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    AuthService.cache_session(user)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies={"admin_session": "tok_header_tester"}) as client:
        resp_ico = await client.get("/favicon.ico")
        assert resp_ico.status_code == 200
        assert "image/svg+xml" in resp_ico.headers.get("content-type", "")
        assert "#FF2126" in resp_ico.text

        resp_svg = await client.get("/static/favicon.svg")
        assert resp_svg.status_code == 200
        assert "image/svg+xml" in resp_svg.headers.get("content-type", "")
        assert "#FF2126" in resp_svg.text

        resp_admin = await client.get("/admin")
        assert resp_admin.status_code == 200
        assert "/static/favicon.svg" in resp_admin.text
        assert 'aria-current="page"' in resp_admin.text
        assert 'id="app-sidebar"' in resp_admin.text
        assert 'id="sidebar-nav-menu"' in resp_admin.text
        assert 'id="sidebar-collapse-btn"' in resp_admin.text
        assert 'id="sidebar-mobile-open"' in resp_admin.text
        assert 'class="sidebar-footer"' in resp_admin.text

    async with AsyncClient(transport=transport, base_url="http://test") as anon_client:
        resp_login = await anon_client.get("/admin/login")
        assert resp_login.status_code == 200
        assert "/static/favicon.svg" in resp_login.text
        assert 'id="app-sidebar"' not in resp_login.text
        assert 'id="sidebar-nav-menu"' not in resp_login.text
        assert 'class="sidebar-footer"' not in resp_login.text


@pytest.mark.asyncio
async def test_unified_gui_structure_and_deduplication():
    """Verify unified dark color-scheme meta, tabbed pages, and removed duplicate controls."""
    await db.connect()
    user = UserSession(
        user_id=903,
        username="gui_unified_admin",
        token="tok_gui_unified",
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    AuthService.cache_session(user)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies={"admin_session": "tok_gui_unified"}) as client:
        resp_admin = await client.get("/admin")
        assert resp_admin.status_code == 200
        assert '<meta name="color-scheme" content="dark">' in resp_admin.text
        assert 'class="page-header"' in resp_admin.text
        assert 'class="filter-bar filter-bar-inline"' in resp_admin.text
        assert "Open Mapping" not in resp_admin.text

        resp_stats = await client.get("/stats")
        assert resp_stats.status_code == 200
        assert 'id="stats-section-tabs"' in resp_stats.text
        assert 'id="stats-panel-catalog"' in resp_stats.text
        assert 'id="stats-panel-reading"' in resp_stats.text
        assert 'id="stats-panel-system"' in resp_stats.text
        assert "Reader Image Cache:" not in resp_stats.text

        resp_pages = await client.get("/pages")
        assert resp_pages.status_code == 200
        assert "btn-calc-retry-failed" not in resp_pages.text
        assert "btn-retry-failed-top" in resp_pages.text

        resp_settings = await client.get("/settings")
        assert resp_settings.status_code == 200
        assert 'id="settings-section-tabs"' in resp_settings.text
        assert 'data-settings-panel="general"' in resp_settings.text
        assert 'data-settings-panel="metadata"' in resp_settings.text
        assert 'data-settings-panel="mapping"' in resp_settings.text
        assert 'class="sticky-save-bar"' in resp_settings.text
        assert 'id="metadata-rules-settings"' in resp_settings.text
        assert 'id="mapping-providers-settings"' in resp_settings.text

        resp_mapping = await client.get("/mapping")
        assert resp_mapping.status_code == 200
        assert 'class="policy-strip"' in resp_mapping.text
        assert "btn-save-mapping-prefs" not in resp_mapping.text
        assert "btn-mb-save-interval" not in resp_mapping.text
        assert "btn-bw-save-interval" not in resp_mapping.text
        assert "btn-ms-modal-cancel" not in resp_mapping.text

        resp_meta = await client.get("/metadata")
        assert resp_meta.status_code == 200
        assert "btn-save-normalization" not in resp_meta.text
        assert "meta-merge-case-dups" not in resp_meta.text
        assert "btn-clear-isbn10-grimmory" in resp_meta.text


@pytest.mark.asyncio
async def test_url_state_persistence_hooks_and_routes():
    """Verify shared UrlState helper and query-parameter deep links across Admin WebUI pages."""
    await db.connect()
    user = UserSession(
        user_id=904,
        username="url_state_admin",
        token="tok_url_state",
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    AuthService.cache_session(user)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies={"admin_session": "tok_url_state"}) as client:
        for url, expected in [
            ("/admin?q=Berserk&sort=name_asc&page=2", "syncDashboardUrl"),
            ("/stats?tab=system&tax=tags", "hydrateStatsFromUrl"),
            ("/logs?tab=proxy", "VALID_LOG_TABS"),
            ("/settings?tab=mapping", "hydrateSettingsFromUrl"),
            ("/metadata?tab=taxonomy&kind=genre&q=sci", "window.UrlState"),
            ("/mapping?mode=manual&type=book&q=test", "window.UrlState"),
        ]:
            resp = await client.get(url)
            assert resp.status_code == 200, url
            assert "window.UrlState" in resp.text, url
            assert expected in resp.text, url

    from pathlib import Path
    meta_js = Path("app/static/metadata.js").read_text(encoding="utf-8")
    map_js = Path("app/static/mapping.js").read_text(encoding="utf-8")
    assert "syncMetadataUrl" in meta_js and "hydrateMetadataFromUrl" in meta_js
    assert "syncMappingUrl" in map_js and "hydrateMappingFromUrl" in map_js
    assert "onclick=" not in meta_js.lower()
    assert "onclick=" not in map_js.lower()


@pytest.mark.asyncio
async def test_global_qol_activity_command_palette_toasts_and_mapping_triage():
    """Verify /admin/api/activity, command palette, activity pill, toasts, copy buttons, and mapping triage UI."""
    await db.connect()
    user = UserSession(
        user_id=905,
        username="qol_tester_admin",
        token="tok_qol_tester",
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    AuthService.cache_session(user)
    headers = {"Authorization": "Bearer tok_qol_tester"}
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as anon_client:
        unauth = await anon_client.get("/admin/api/activity")
        assert unauth.status_code == 401
        login = await anon_client.get("/admin/login")
        assert login.status_code == 200
        assert 'id="cmd-palette-modal"' not in login.text
        assert 'id="sidebar-activity-pill"' not in login.text

    async with AsyncClient(transport=transport, base_url="http://test", cookies={"admin_session": "tok_qol_tester"}) as client:
        act = await client.get("/admin/api/activity", headers=headers)
        assert act.status_code == 200
        act_data = act.json()
        assert "any_running" in act_data
        assert "active_jobs" in act_data
        assert set(act_data["jobs"].keys()) == {
            "catalog_sync",
            "read_sync",
            "page_calc",
            "metadata_rules",
            "mapping_worker",
            "mapping_apply",
        }

        dash = await client.get("/admin")
        assert dash.status_code == 200
        for marker in ("btn-cmd-palette", "cmd-palette-modal", "sidebar-activity-pill", "toast-container"):
            assert marker in dash.text, marker

        logs_page = await client.get("/logs")
        assert logs_page.status_code == 200
        assert 'id="btn-copy-logs"' in logs_page.text

        settings_page = await client.get("/settings")
        assert settings_page.status_code == 200
        assert 'id="btn-copy-raw-json"' in settings_page.text

        mapping_page = await client.get("/mapping")
        assert mapping_page.status_code == 200
        assert 'id="mapping-shortcuts-hint"' in mapping_page.text
        assert 'id="insp-diff-changed-only"' in mapping_page.text
        assert "onclick=" not in mapping_page.text.lower()


