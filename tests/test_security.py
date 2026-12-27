import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.models.internal import UserSession
from app.services import auth as auth_module
from app.services.auth import AuthService
from app.services.cache import DiskThumbnailCache

ROOT = Path(__file__).resolve().parent.parent


def _session(user_id: int, token: str, admin: bool = False) -> UserSession:
    return UserSession(
        user_id=user_id,
        username=f"user{user_id}",
        token=token,
        is_admin=admin,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def test_thumbnail_cache_path_cannot_escape_base_dir(tmp_path):
    cache = DiskThumbnailCache(str(tmp_path / "thumbs"))
    for evil in ["../../etc/passwd", "..\\..\\evil", "a/b", "x.y", "名前"]:
        path = cache._get_path("series", evil).resolve()
        assert path.parent == (tmp_path / "thumbs").resolve()
        assert path.suffix == ".jpg"
    cache.save_thumbnail("series", "../../escape", b"data")
    assert not (tmp_path / "escape.jpg").exists()
    assert cache.get_thumbnail("series", "../../escape") == b"data"


def test_credential_cache_key_does_not_contain_plaintext():
    key = AuthService._credential_key("alice", "hunter2")
    assert "hunter2" not in key and "alice" not in key
    assert key == AuthService._credential_key("alice", "hunter2")
    assert key != AuthService._credential_key("alice", "hunter3")
    # Separator ambiguity: ("a:b", "c") must differ from ("a", "b:c")
    assert AuthService._credential_key("a:b", "c") != AuthService._credential_key("a", "b:c")


def test_purge_user_sessions_removes_hashed_credentials():
    session = _session(9001, "tok_purge_9001")
    AuthService.cache_session(session)
    key = AuthService._credential_key("user9001", "pw")
    auth_module._credential_tokens[key] = session.token

    assert AuthService.purge_user_sessions(9001, username="user9001") == 1
    assert AuthService.get_cached_session("tok_purge_9001") is None
    assert key not in auth_module._credential_tokens


@pytest.mark.asyncio
async def test_failed_login_throttle(monkeypatch):
    async def fail_login(*args, **kwargs):
        raise RuntimeError("bad credentials")

    monkeypatch.setattr(auth_module.grimmory_client, "login", fail_login)
    auth_module._failed_logins.clear()

    for _ in range(auth_module._MAX_FAILED_LOGINS):
        with pytest.raises(HTTPException) as exc:
            await AuthService.authenticate_credentials("victim", "wrong", client_ip="1.2.3.4")
        assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        await AuthService.authenticate_credentials("victim", "wrong", client_ip="1.2.3.4")
    assert exc.value.status_code == 429

    # A different client IP is not locked out
    with pytest.raises(HTTPException) as exc:
        await AuthService.authenticate_credentials("victim", "wrong", client_ip="5.6.7.8")
    assert exc.value.status_code == 401
    auth_module._failed_logins.clear()


@pytest.mark.asyncio
async def test_cors_does_not_allow_credentials_for_arbitrary_origin():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(
            "/",
            headers={"Origin": "https://evil.example", "Cookie": "admin_session=abc"},
        )
    assert resp.headers.get("access-control-allow-credentials") != "true"


@pytest.mark.asyncio
async def test_admin_endpoints_require_admin():
    AuthService.cache_session(_session(9101, "tok_plain_user"))
    AuthService.cache_session(_session(9102, "tok_admin_user", admin=True))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        anon = await client.post("/admin/api/sync")
        assert anon.status_code in (401, 403)
        normal = await client.post("/admin/api/sync", headers={"Authorization": "Bearer tok_plain_user"})
        assert normal.status_code == 403
        users = await client.get("/admin/api/users", headers={"Authorization": "Bearer tok_admin_user"})
        assert users.status_code == 200


def test_no_inline_js_interpolation_of_usernames():
    """Usernames must never be interpolated into inline onclick handlers (XSS)."""
    for rel in ["app/templates/dashboard.html", "app/static/app.js"]:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert not re.search(r"onclick=\"[^\"]*username", text), rel


@pytest.mark.asyncio
async def test_admin_endpoints_never_send_basic_auth_challenge():
    """Browsers must not get a native Basic-auth popup on top of the WebUI login page."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        anon = await client.get("/admin/api/status")
        assert anon.status_code == 401
        assert "www-authenticate" not in anon.headers
        bad_basic = await client.get(
            "/admin/api/status", headers={"Authorization": "Basic bm9ib2R5Ondyb25n"}
        )
        assert "www-authenticate" not in bad_basic.headers
        bad_key = await client.get("/admin/api/status", headers={"X-API-Key": "nope"})
        assert bad_key.status_code == 401
        assert "www-authenticate" not in bad_key.headers


def test_app_js_prevents_login_refresh_loop():
    """Admin JS controller must guard against 401 redirect loops when already on the login page."""
    app_js = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
    assert "!window.location.pathname.startsWith(\"/admin/login\")" in app_js
    assert "initPolling" in app_js


def test_safe_redirect_prevents_open_redirect():
    from app.main import _safe_grimmory_redirect
    from app.config import settings

    resp = _safe_grimmory_redirect("///evil.example.com/steal")
    # Redirect URL must stay on the configured Grimmory host, never evil.example.com
    assert "evil.example.com" not in resp.headers["location"] or resp.headers["location"].startswith(settings.public_grimmory_url)


def test_cookie_sanitization_prevents_injection():
    import re
    from fastapi import Response
    from app.routers.komga_auth import _set_session_cookies
    from app.services.auth import _cookie_sessions

    # Malicious token attempting header splitting or bad chars
    malicious_session = _session(42, "bad\r\nSet-Cookie: evil=1")
    resp = Response()
    _set_session_cookies(resp, malicious_session)
    cookie_headers = resp.headers.getlist("set-cookie") if hasattr(resp.headers, "getlist") else [resp.headers.get("set-cookie", "")]
    assert len(cookie_headers) == 3

    issued_vals = set()
    for h in cookie_headers:
        assert "\r" not in h and "\n" not in h and "evil" not in h and "bad" not in h
        assert "HttpOnly" in h
        m = re.match(r"^(?:KOMGA-SESSION|SESSION|remember-me)=([^;]+);", h)
        assert m is not None
        val = m.group(1)
        assert re.fullmatch(r"[A-Za-z0-9_\-]{32,}", val)
        issued_vals.add(val)

    assert len(issued_vals) == 1
    opaque_id = next(iter(issued_vals))
    try:
        assert opaque_id in _cookie_sessions
        assert _cookie_sessions[opaque_id][0].user_id == 42
    finally:
        _cookie_sessions.pop(opaque_id, None)


@pytest.mark.asyncio
async def test_opaque_cookie_persists_in_sqlite_and_revokes_on_logout():
    import asyncio
    from app.main import app, db
    from app.services.auth import AuthService, _cookie_sessions, _hash_cookie_token

    await db.connect()
    await db.upsert_user(
        user_id=742,
        username="opaque_user",
        token="upstream_jwt_secret_value",
        is_admin=False,
        assigned_libraries=[],
    )
    user = _session(742, "upstream_jwt_secret_value")
    user.username = "opaque_user"
    AuthService.cache_session(user)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_me = await client.get(
                "/api/v1/users/me",
                headers={"Authorization": "Bearer upstream_jwt_secret_value"},
            )
            assert r_me.status_code == 200
            opaque_val = r_me.cookies.get("KOMGA-SESSION")
            assert opaque_val
            assert opaque_val != "upstream_jwt_secret_value"
            assert "upstream_jwt_secret_value" not in r_me.headers.get("set-cookie", "")

            await asyncio.sleep(0.05)
            # Clear in-memory cookie registry to simulate proxy restart
            _cookie_sessions.pop(opaque_val, None)
            assert await db.get_proxy_session_user_id(_hash_cookie_token(opaque_val)) == 742

            resolved = await AuthService.get_session_from_token(opaque_val)
            assert resolved is not None
            assert resolved.user_id == 742
            assert resolved.token == "upstream_jwt_secret_value"

            r_logout = await client.get("/api/logout", cookies={"KOMGA-SESSION": opaque_val})
            assert r_logout.status_code == 204
            await asyncio.sleep(0.05)
            assert opaque_val not in _cookie_sessions
            assert await db.get_proxy_session_user_id(_hash_cookie_token(opaque_val)) is None
    finally:
        await db.delete_proxy_sessions_for_user(742)
        AuthService.purge_user_sessions(742)


@pytest.mark.asyncio
async def test_bulk_manual_action_does_not_leak_exception_details(monkeypatch):
    from unittest.mock import AsyncMock
    from app.main import app, db, metadata_mapping_service
    from app.services.auth import AuthService

    await db.connect()
    admin = _session(743, "tok_bulk_sec_admin")
    admin.is_admin = True
    admin.username = "bulk_sec_admin"
    AuthService.cache_session(admin)

    secret_err = RuntimeError("sqlite3 OperationalError at /secret/internal/path/bridge.db")
    monkeypatch.setattr(metadata_mapping_service, "unlink_provider", AsyncMock(side_effect=secret_err))
    monkeypatch.setattr(metadata_mapping_service, "reapply_target_links", AsyncMock(side_effect=secret_err))

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            headers = {"Authorization": "Bearer tok_bulk_sec_admin"}
            payload_unlink = {
                "action": "unlink",
                "provider": "bookwalker",
                "items": [{"target_type": "series", "target_id": "1-sec-test"}],
            }
            r_unlink = await client.post("/admin/api/mapping/manual/bulk-action", json=payload_unlink, headers=headers)
            assert r_unlink.status_code == 200
            data_unlink = r_unlink.json()
            assert data_unlink["errors"] == ["series:1-sec-test: unlink failed"]
            assert "/secret/internal/path" not in r_unlink.text
            assert "sqlite3" not in r_unlink.text

            payload_reapply = {
                "action": "reapply",
                "items": [{"target_type": "series", "target_id": "1-sec-test"}],
            }
            r_reapply = await client.post("/admin/api/mapping/manual/bulk-action", json=payload_reapply, headers=headers)
            assert r_reapply.status_code == 200
            data_reapply = r_reapply.json()
            assert data_reapply["errors"] == ["series:1-sec-test: reapply failed"]
            assert "/secret/internal/path" not in r_reapply.text
            assert "sqlite3" not in r_reapply.text
    finally:
        AuthService.purge_user_sessions(743)


@pytest.mark.asyncio
async def test_api_key_throttle_uses_key_id_and_cache_uses_keyed_pbkdf2(tmp_path, monkeypatch):
    import asyncio
    from app.database import Database
    import app.services.auth as auth_mod
    from app.services.auth import AuthService, _api_key_sessions, _hash_api_key_cache_key

    test_db = Database(str(tmp_path / "api_key_sec.db"))
    await test_db.connect()
    await test_db.upsert_user(
        user_id=744,
        username="apikey_sec_user",
        token="tok_apikey_sec",
        is_admin=False,
        assigned_libraries=[],
    )
    created = await test_db.create_api_key(744, comment="sec-test")
    key_id = created["id"]
    raw_key = created["key"]

    uid = await test_db.get_user_id_by_api_key(raw_key)
    assert uid == 744
    await asyncio.sleep(0.05)

    assert list(test_db._api_key_last_touch.keys()) == [key_id]
    assert raw_key not in test_db._api_key_last_touch

    cache_key = _hash_api_key_cache_key(raw_key)
    assert cache_key == _hash_api_key_cache_key(raw_key)
    assert cache_key != raw_key
    assert len(cache_key) == 64
    assert all(c in "0123456789abcdef" for c in cache_key)
    assert _hash_api_key_cache_key(raw_key + "-other") != cache_key
    with monkeypatch.context() as mp:
        mp.setattr(auth_mod, "_API_KEY_CACHE_SALT", b"x" * 32)
        assert _hash_api_key_cache_key(raw_key) != cache_key

    sess = _session(744, "tok_apikey_sec")
    _api_key_sessions[cache_key] = (9e18, sess)
    try:
        from starlette.requests import Request
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/users/me",
            "headers": [(b"x-api-key", raw_key.encode("utf-8"))],
            "query_string": b"",
            "client": ("127.0.0.1", 12345),
        }
        resolved = await AuthService.get_current_user_optional(Request(scope))
        assert resolved is not None
        assert resolved.user_id == 744
    finally:
        _api_key_sessions.pop(cache_key, None)
        await test_db.close()


def test_metadata_rule_static_helpers_handle_literal_regex_without_compiling(monkeypatch):
    import app.services.metadata_rules as mr

    def _forbid_compile(_rule):
        raise AssertionError("_compile_rule_regex must not be called in static conflict/diagnostics helpers")

    monkeypatch.setattr(mr, "_compile_rule_regex", _forbid_compile)

    # Literal-branch merged regex shapes
    exact_merged = {"match_type": "regex", "match_pattern": r"^(?:Kodansha Comics|VIZ Media, LLC\.)$"}
    assert mr._rule_pattern_matches_value(exact_merged, "kodansha comics") is True
    assert mr._rule_pattern_matches_value(exact_merged, "VIZ Media, LLC.") is True
    assert mr._rule_pattern_matches_value(exact_merged, "Kodansha Press") is False
    assert mr._pattern_shadows_pattern(exact_merged, {"match_type": "case_insensitive", "match_pattern": "Kodansha Comics"}) is True
    assert mr._pattern_shadows_pattern(exact_merged, {"match_type": "contains", "match_pattern": "Kodansha Comics"}) is False
    assert mr._pattern_shadows_pattern(exact_merged, {"match_type": "exact", "match_pattern": "Other"}) is False

    contains_sub = {"match_type": "regex", "match_pattern": "(?:scanlat|watermark)"}
    assert mr._rule_pattern_matches_value(contains_sub, "Removed watermark here") is True
    assert mr._rule_pattern_matches_value(contains_sub, "Clean text") is False
    assert mr._pattern_shadows_pattern(contains_sub, {"match_type": "contains", "match_pattern": "WATERMARKED"}) is True
    assert mr._pattern_shadows_pattern(contains_sub, {"match_type": "case_insensitive", "match_pattern": "clean"}) is False

    contains_full = {"match_type": "regex", "match_pattern": "^.*(?:kodansha|kōdansha).*$"}
    assert mr._rule_pattern_matches_value(contains_full, "Published by Kōdansha Ltd.") is True
    assert mr._rule_pattern_matches_value(contains_full, "Shueisha") is False
    assert mr._pattern_shadows_pattern(contains_full, {"match_type": "contains", "match_pattern": "Kodansha USA"}) is True

    desc_line = {"match_type": "regex", "match_pattern": r"^\s*(?:line one|line two)\s*$"}
    assert mr._rule_pattern_matches_value(desc_line, "  Line One  ") is True
    assert mr._rule_pattern_matches_value(desc_line, "line one extra") is False
    assert mr._pattern_shadows_pattern(desc_line, {"match_type": "case_insensitive", "match_pattern": "Line Two"}) is True
    assert mr._pattern_shadows_pattern(desc_line, {"match_type": "contains", "match_pattern": "Line Two"}) is False

    # Ungrouped alternation and complex regexes are rejected by the literal parser
    ungrouped = {"match_type": "regex", "match_pattern": "^foo|bar$"}
    assert mr._extract_literal_regex_matcher("^foo|bar$") is None
    assert mr._rule_pattern_matches_value(ungrouped, "baz", conservative_on_complex_regex=True) is True
    assert mr._rule_pattern_matches_value(ungrouped, "baz", conservative_on_complex_regex=False) is False
    assert mr._pattern_shadows_pattern(ungrouped, {"match_type": "exact", "match_pattern": "foo"}) is False

    # ReDoS pattern never compiles or backtracks in static helpers
    redos_pattern = "^(a+)+$"
    evil_target = "a" * 35 + "!"
    rules = [
        {
            "id": 1,
            "name": "A",
            "enabled": True,
            "source_field": "tag",
            "match_type": "case_insensitive",
            "match_pattern": "alpha",
            "action": "alias",
            "target_field": None,
            "target_value": evil_target,
            "library_id": None,
            "stop_on_match": False,
            "conditions": [],
        },
        {
            "id": 2,
            "name": "ReDoS",
            "enabled": True,
            "source_field": "tag",
            "match_type": "regex",
            "match_pattern": redos_pattern,
            "action": "alias",
            "target_field": None,
            "target_value": "other",
            "library_id": None,
            "stop_on_match": True,
            "conditions": [],
        },
        {
            "id": 3,
            "name": "B",
            "enabled": True,
            "source_field": "tag",
            "match_type": "case_insensitive",
            "match_pattern": "beta",
            "action": "alias",
            "target_field": None,
            "target_value": evil_target,
            "library_id": None,
            "stop_on_match": False,
            "conditions": [],
        },
    ]
    assert mr.find_auto_merge_target(rules[:2], rules[2]) is None
    non_stop_rules = [{**rules[0]}, {**rules[1], "stop_on_match": False}, {**rules[2]}]
    assert mr.find_auto_merge_target(non_stop_rules[:2], non_stop_rules[2]) is None
    merge_res = mr.merge_metadata_rules(non_stop_rules, merge_same_outcome=True)
    assert merge_res["removed_count"] == 0
    diag = mr.diagnose_metadata_rules(rules)
    assert isinstance(diag["issues"], list)


@pytest.mark.asyncio
async def test_create_metadata_rule_auto_merge_does_not_execute_regex_injection(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, patch
    from fastapi import FastAPI
    from app.config import settings
    from app.database import Database
    from app.routers.admin_metadata import get_admin_metadata_router
    import app.services.metadata_rules as mr

    def _forbid_compile(_rule):
        raise AssertionError("_compile_rule_regex must not be called during rule creation/auto-merge")

    monkeypatch.setattr(mr, "_compile_rule_regex", _forbid_compile)
    monkeypatch.setattr(settings, "rules_path", str(tmp_path / "metadata_rules.json"))

    test_db = Database(str(tmp_path / "rules_redos.db"))
    await test_db.connect()
    svc = mr.MetadataRuleService(test_db)
    test_app = FastAPI()
    test_app.include_router(get_admin_metadata_router(test_db, svc))

    admin = _session(745, "tok_redos_admin", admin=True)
    evil_target = "a" * 35 + "!"
    try:
        with patch("app.routers.admin_metadata.require_admin_session", new=AsyncMock(return_value=admin)):
            async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
                r1 = await client.post("/admin/api/metadata/rules", json={
                    "name": "First",
                    "source_field": "tag",
                    "match_type": "case_insensitive",
                    "match_pattern": "alpha",
                    "action": "alias",
                    "target_value": evil_target,
                })
                assert r1.status_code == 201

                r2 = await client.post("/admin/api/metadata/rules", json={
                    "name": "Intervening ReDoS",
                    "source_field": "tag",
                    "match_type": "regex",
                    "match_pattern": "^(a+)+$",
                    "action": "alias",
                    "target_value": "rewritten",
                })
                assert r2.status_code == 201

                r3 = await client.post("/admin/api/metadata/rules", json={
                    "name": "Candidate",
                    "source_field": "tag",
                    "match_type": "case_insensitive",
                    "match_pattern": "beta",
                    "action": "alias",
                    "target_value": evil_target,
                    "auto_merge": True,
                })
                assert r3.status_code == 201
                assert r3.json()["merged"] is False
    finally:
        await test_db.close()
