import json
import pytest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from httpx import ASGITransport, AsyncClient

from app.config import Settings, settings
from app.main import app
from app.models.internal import UserSession
from app.services.auth import AuthService


def test_first_startup_creates_config_file_from_env(tmp_path, monkeypatch):
    """
    On first startup, when config.json does not exist:
    Settings loads environment variables/defaults, then creates and exports
    them into config.json.
    """
    test_cfg_path = tmp_path / "config.json"
    assert not test_cfg_path.exists()

    monkeypatch.setenv("CONFIG_PATH", str(test_cfg_path))
    monkeypatch.setenv("SYNC_INTERVAL_MINUTES", "42")
    monkeypatch.setenv("IMAGE_COMPRESSION_QUALITY", "92")

    # Instantiate Settings - triggers model_post_init and load_or_create_config_file
    s = Settings()
    assert s.sync_interval_minutes == 42
    assert s.image_compression_quality == 92

    # Verify config.json was created on first startup
    assert test_cfg_path.exists()
    content = json.loads(test_cfg_path.read_text(encoding="utf-8"))
    assert content["sync_interval_minutes"] == 42
    assert content["image_compression_quality"] == 92


def test_subsequent_startup_config_file_takes_precedence_over_env(tmp_path, monkeypatch):
    """
    On subsequent startups, when config.json exists:
    Values in config.json take precedence over environment variables.
    """
    test_cfg_path = tmp_path / "config.json"
    # Write pre-existing config.json
    existing_config = {
        "sync_interval_minutes": 15,
        "image_compression_enabled": True,
        "image_compression_format": "jpeg",
        "image_compression_quality": 65,
    }
    test_cfg_path.write_text(json.dumps(existing_config), encoding="utf-8")

    monkeypatch.setenv("CONFIG_PATH", str(test_cfg_path))
    # Environment variable contradicts the config file
    monkeypatch.setenv("SYNC_INTERVAL_MINUTES", "99")
    monkeypatch.setenv("IMAGE_COMPRESSION_QUALITY", "100")

    s = Settings()
    # Config file must take precedence!
    assert s.sync_interval_minutes == 15
    assert s.image_compression_enabled is True
    assert s.image_compression_format == "jpeg"
    assert s.image_compression_quality == 65


def test_save_config_file_updates_file_and_memory(tmp_path, monkeypatch):
    """Saving settings updates the in-memory settings object and writes to disk."""
    test_cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("CONFIG_PATH", str(test_cfg_path))

    s = Settings()
    s.save_config_file({
        "sync_interval_minutes": 25,
        "image_compression_max_dimension": 1600,
        "image_cache_type": "memory",
    })

    assert s.sync_interval_minutes == 25
    assert s.image_compression_max_dimension == 1600

    saved_data = json.loads(test_cfg_path.read_text(encoding="utf-8"))
    assert saved_data["sync_interval_minutes"] == 25
    assert saved_data["image_compression_max_dimension"] == 1600


@pytest.mark.asyncio
async def test_admin_settings_webui_and_api(tmp_path, monkeypatch):
    """Verify /settings WebUI route and /admin/api/settings endpoints."""
    test_cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("CONFIG_PATH", str(test_cfg_path))
    settings.config_path = str(test_cfg_path)
    settings.load_or_create_config_file()

    user = UserSession(
        user_id=777,
        username="admin_settings_tester",
        token="tok_settings_tester",
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    AuthService.cache_session(user)
    headers = {"Authorization": "Bearer tok_settings_tester"}
    cookies = {"admin_session": "tok_settings_tester"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies=cookies) as client:
        # 1. GET /settings HTML page
        resp_html = await client.get("/settings")
        assert resp_html.status_code == 200
        assert "Configuration & Bridge Settings" in resp_html.text
        assert "config.json" in resp_html.text

        # 2. GET /admin/api/settings API endpoint
        resp_api = await client.get("/admin/api/settings", headers=headers)
        assert resp_api.status_code == 200
        data = resp_api.json()
        assert data["success"] is True
        assert "sync_interval_minutes" in data["settings"]
        assert "raw_json" in data

        # 3. POST /admin/api/settings update
        from app.clients.grimmory import grimmory_client
        orig_url = settings.grimmory_url
        try:
            resp_post = await client.post(
                "/admin/api/settings",
                json={
                    "settings": {
                        "grimmory_url": "http://grimmory-updated:6060/",
                        "sync_interval_minutes": 18,
                        "image_compression_enabled": True,
                        "image_compression_quality": 88,
                    }
                },
                headers=headers,
            )
            assert resp_post.status_code == 200
            post_data = resp_post.json()
            assert post_data["success"] is True
            assert post_data["settings"]["sync_interval_minutes"] == 18
            assert post_data["settings"]["image_compression_quality"] == 88
            assert grimmory_client.base_url == "http://grimmory-updated:6060"
            assert str(grimmory_client._http_client.base_url).rstrip("/") == "http://grimmory-updated:6060"

            # Verify disk file was updated
            disk_data = json.loads(test_cfg_path.read_text(encoding="utf-8"))
            assert disk_data["sync_interval_minutes"] == 18
            assert disk_data["image_compression_quality"] == 88
        finally:
            settings.grimmory_url = orig_url
            grimmory_client.update_base_url(orig_url)


@pytest.mark.asyncio
async def test_settings_test_connection_endpoint(monkeypatch):
    """Verify POST /admin/api/settings/test-connection handles valid URL, auth failure, unreachable, and invalid input."""
    import app.routers.admin_webui as admin_webui_mod

    user = UserSession(
        user_id=778,
        username="admin_conn_tester",
        token="tok_conn_tester",
        is_admin=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    AuthService.cache_session(user)
    headers = {"Authorization": "Bearer tok_conn_tester"}
    cookies = {"admin_session": "tok_conn_tester"}

    async def fake_probe(target_url: str, username: str, password: str):
        if target_url == "http://grimmory-ok:8080" and username == "sync" and password == "secret":
            return {
                "success": True,
                "reachable": True,
                "authenticated": True,
                "latency_ms": 12.3,
                "libraries_count": 4,
                "status_code": 200,
                "message": "Connected & authenticated as 'sync' in 12.3 ms (4 libraries accessible).",
            }
        if target_url == "http://grimmory-ok:8080":
            return {
                "success": False,
                "reachable": True,
                "authenticated": False,
                "latency_ms": 9.1,
                "libraries_count": None,
                "status_code": 401,
                "message": "Server reachable, but authentication failed (HTTP 401).",
            }
        return {
            "success": False,
            "reachable": False,
            "authenticated": False,
            "latency_ms": 5001.0,
            "libraries_count": None,
            "status_code": None,
            "message": f"Could not connect to {target_url}: Connection refused",
        }

    monkeypatch.setattr(admin_webui_mod, "_probe_grimmory_connection", fake_probe)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies=cookies) as client:
        res_html = await client.get("/settings")
        assert res_html.status_code == 200
        assert 'id="btn-test-connection"' in res_html.text

        ok_res = await client.post(
            "/admin/api/settings/test-connection",
            json={"grimmory_url": "http://grimmory-ok:8080/", "sync_username": "sync", "sync_password": "secret"},
            headers=headers,
        )
        assert ok_res.status_code == 200
        assert ok_res.json()["success"] is True
        assert ok_res.json()["authenticated"] is True
        assert ok_res.json()["libraries_count"] == 4

        auth_fail = await client.post(
            "/admin/api/settings/test-connection",
            json={"grimmory_url": "http://grimmory-ok:8080", "sync_username": "sync", "sync_password": "wrong"},
            headers=headers,
        )
        assert auth_fail.status_code == 200
        assert auth_fail.json()["reachable"] is True
        assert auth_fail.json()["authenticated"] is False

        down_res = await client.post(
            "/admin/api/settings/test-connection",
            json={"grimmory_url": "http://grimmory-down:9999", "sync_username": "sync", "sync_password": "secret"},
            headers=headers,
        )
        assert down_res.status_code == 200
        assert down_res.json()["reachable"] is False

        bad_url = await client.post(
            "/admin/api/settings/test-connection",
            json={"grimmory_url": "not-a-valid-url"},
            headers=headers,
        )
        assert bad_url.status_code == 400

