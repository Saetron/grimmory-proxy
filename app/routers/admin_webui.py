import asyncio
import json
import logging
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse
import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app.clients.grimmory import grimmory_client
from app.config import settings
from app.database import Database
from app.models.internal import PageCalcStatus, UserSession
from app.services.auth import AuthService
from app.services.cache import cleanup_stale_thumbnails, memory_cache, thumbnail_cache
from app.services.image_compressor import image_compressor
from app.services.log_buffer import proxy_log_handler
from app.services.page_calculator import PageCalculator
from app.services.sync import SyncService
from app.services.user_sync import UserSyncService
from app.services.mapper import _safe_float, _safe_int, format_iso_timestamp
from app.services.koreader_utils import build_grimmory_progress_request, schedule_koreader_progress_sync

logger = logging.getLogger("grimmory_proxy.admin_webui")

templates_dir = Path(__file__).parent.parent / "templates"
templates = Jinja2Templates(directory=str(templates_dir))
templates.env.globals["app_version"] = settings.app_version
templates.env.globals["grimmory_url"] = settings.grimmory_url
templates.env.globals["grimmory_public_url"] = settings.public_grimmory_url
from app.services.metadata_providers.registry import (
    get_provider_descriptors as _get_provider_descriptors,
    get_provider_labels as _get_provider_labels,
    get_provider_names as _get_provider_names,
)

templates.env.globals["provider_labels"] = _get_provider_labels()


class CalcPagesRequest(BaseModel):
    missing_only: bool = True
    retry_failed_only: bool = False
    book_id: Optional[int] = None


class BookProgressPushRequest(BaseModel):
    completed: Optional[bool] = None
    page: Optional[int] = None


class ImageCompressionConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    format: Optional[Literal["webp", "jpeg", "original"]] = None
    quality: Optional[int] = Field(None, ge=1, le=100)
    max_dimension: Optional[int] = Field(None, ge=0)
    min_size_kb: Optional[int] = Field(None, ge=0)
    cache_type: Optional[Literal["memory", "none", "disk"]] = None


class ThumbnailCleanupRequest(BaseModel):
    max_age_days: Optional[int] = Field(None, ge=0)
    dry_run: bool = False


class GrimmoryConnectionTestRequest(BaseModel):
    grimmory_url: Optional[str] = None
    sync_username: Optional[str] = None
    sync_password: Optional[str] = None


async def _probe_grimmory_connection(
    target_url: str,
    username: str,
    password: str,
) -> Dict[str, Any]:
    """Probes upstream Grimmory reachability and optional sync credentials."""
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            base_url=target_url,
            timeout=httpx.Timeout(8.0, connect=5.0),
        ) as client:
            if username and password:
                login_resp = await client.post(
                    "/api/v1/auth/login",
                    json={"username": username, "password": password},
                )
                latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
                if login_resp.status_code != 200:
                    if login_resp.status_code in (401, 403):
                        msg = f"Server reachable, but authentication failed (HTTP {login_resp.status_code})."
                    else:
                        msg = f"Server reachable, login returned HTTP {login_resp.status_code}."
                    return {
                        "success": False,
                        "reachable": True,
                        "authenticated": False,
                        "latency_ms": latency_ms,
                        "libraries_count": None,
                        "status_code": login_resp.status_code,
                        "message": msg,
                    }

                login_data = login_resp.json() if login_resp.content else {}
                token = login_data.get("accessToken") or login_data.get("token") or login_data.get("jwt")
                libraries_count: Optional[int] = None
                if token:
                    libs_resp = await client.get(
                        "/api/v1/libraries",
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                    )
                    if libs_resp.status_code == 200:
                        libs_data = libs_resp.json()
                        if isinstance(libs_data, list):
                            libraries_count = len(libs_data)
                latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
                lib_note = f" ({libraries_count} libraries accessible)" if libraries_count is not None else ""
                return {
                    "success": True,
                    "reachable": True,
                    "authenticated": True,
                    "latency_ms": latency_ms,
                    "libraries_count": libraries_count,
                    "status_code": 200,
                    "message": f"Connected & authenticated as '{username}' in {latency_ms} ms{lib_note}.",
                }

            probe_resp = await client.get("/api/v1/libraries", headers={"Accept": "application/json"})
            latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
            reachable = probe_resp.status_code < 500
            return {
                "success": reachable,
                "reachable": reachable,
                "authenticated": False,
                "latency_ms": latency_ms,
                "libraries_count": None,
                "status_code": probe_resp.status_code,
                "message": (
                    f"Grimmory is reachable ({latency_ms} ms, HTTP {probe_resp.status_code}). "
                    "Provide sync username & password to verify authentication."
                    if reachable
                    else f"Grimmory returned HTTP {probe_resp.status_code}."
                ),
            }
    except httpx.TimeoutException:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
        return {
            "success": False,
            "reachable": False,
            "authenticated": False,
            "latency_ms": latency_ms,
            "libraries_count": None,
            "status_code": None,
            "message": f"Connection to {target_url} timed out after {latency_ms} ms.",
        }
    except httpx.RequestError as exc:
        latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
        return {
            "success": False,
            "reachable": False,
            "authenticated": False,
            "latency_ms": latency_ms,
            "libraries_count": None,
            "status_code": None,
            "message": f"Could not connect to {target_url}: {exc}",
        }


async def require_admin_session(request: Request) -> UserSession:
    """
    Admin WebUI/API guard. Unlike the Komga API guards, it never sends a
    `WWW-Authenticate: Basic` challenge, so browsers don't show a native
    Basic-auth dialog on top of the WebUI login page. The dashboard JS
    redirects to /admin/login on 401 instead.
    """
    try:
        user = await AuthService.get_current_user_optional(request)
    except HTTPException as e:
        # Re-raise without the Basic challenge header (keeps 401/429 semantics)
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user

def get_admin_router(
    db: Database,
    page_calculator: PageCalculator,
    sync_service: SyncService,
    user_sync: Optional[UserSyncService] = None,
    metadata_rule_service: Optional[Any] = None,
    metadata_mapping_service: Optional[Any] = None,
) -> APIRouter:
    if user_sync is None:
        from app.services.user_sync import user_sync_service
        user_sync = user_sync_service

    router = APIRouter(tags=["Admin WebUI"])

    @router.get("/admin/login", response_class=HTMLResponse, include_in_schema=False)
    async def login_page(request: Request) -> Response:
        # If already logged in as admin, redirect to dashboard
        user = await AuthService.get_current_user_optional(request)
        if user and user.is_admin:
            return RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"user": None, "error": None, "app_version": settings.app_version},
        )

    @router.post("/admin/login", response_class=HTMLResponse, include_in_schema=False)
    async def login_post(
        request: Request,
        response: Response,
        username: str = Form(...),
        password: str = Form(...),
    ) -> Response:
        try:
            user = await AuthService.authenticate_credentials(
                username, password, client_ip=request.client.host if request.client else "unknown"
            )
            if not user.is_admin:
                return templates.TemplateResponse(
                    request=request,
                    name="login.html",
                    context={
                        "user": None,
                        "error": "Access Denied: Only Grimmory Administrators are permitted to access this management dashboard.",
                        "app_version": settings.app_version,
                    },
                    status_code=status.HTTP_403_FORBIDDEN,
                )

            redirect = RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
            redirect.set_cookie(
                key="admin_session",
                value=user.token,
                httponly=True,
                secure=settings.cookie_secure,
                samesite="lax",
                max_age=86400,
                path="/",
            )
            return redirect
        except (httpx.TimeoutException, TimeoutError) as e:
            logger.warning(f"Admin login timed out connecting to Grimmory upstream: {e}")
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={
                    "user": None,
                    "error": "Connection to Grimmory upstream server timed out. Please check that Grimmory is running and accessible.",
                    "app_version": settings.app_version,
                },
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            )
        except (httpx.ConnectError, httpx.NetworkError) as e:
            logger.warning(f"Admin login failed to connect to Grimmory upstream: {e}")
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={
                    "user": None,
                    "error": "Could not connect to Grimmory upstream server. Please check that GRIMMORY_URL is configured correctly.",
                    "app_version": settings.app_version,
                },
                status_code=status.HTTP_502_BAD_GATEWAY,
            )
        except HTTPException as e:
            logger.warning(f"Admin login failed: {e.detail}")
            is_throttled = e.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={
                    "user": None,
                    "error": e.detail if is_throttled else "Invalid Grimmory credentials or account not found.",
                    "app_version": settings.app_version,
                },
                status_code=e.status_code if is_throttled else status.HTTP_401_UNAUTHORIZED,
            )
        except Exception as e:
            logger.warning(f"Admin login failed: {e}")
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={
                    "user": None,
                    "error": "Invalid Grimmory credentials or account not found.",
                    "app_version": settings.app_version,
                },
                status_code=status.HTTP_401_UNAUTHORIZED,
            )

    @router.get("/admin/logout", include_in_schema=False)
    async def logout_admin(response: Response) -> Response:
        redirect = RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)
        for cookie_name in ["admin_session", "KOMGA-SESSION", "SESSION", "remember-me"]:
            redirect.delete_cookie(cookie_name, path="/")
        return redirect

    async def _resolve_calc_job_status() -> PageCalcStatus:
        calc_job_status = page_calculator.status.model_copy()
        calc_job_status.is_running = page_calculator.is_running
        calc_job_status.logs = list(page_calculator.logs)
        try:
            calc_job_status.recent_errors = await db.get_page_calc_errors(limit=50)
        except Exception:
            calc_job_status.recent_errors = []

        if not page_calculator.is_running and calc_job_status.job_id is None:
            try:
                latest_job = await db.get_latest_page_calc_job()
                if latest_job:
                    calc_job_status = PageCalcStatus(
                        job_id=latest_job["id"],
                        is_running=False,
                        total_books=latest_job.get("total_books", 0),
                        processed_books=latest_job.get("processed_books", 0),
                        updated_books=latest_job.get("updated_books", 0),
                        removed_books=latest_job.get("removed_books", 0),
                        error_count=latest_job.get("error_count", 0),
                        current_book=latest_job.get("current_book") or ("Completed" if latest_job["status"] == "completed" else "-"),
                        error_message=latest_job.get("error_message"),
                        status=latest_job.get("status", "idle"),
                        logs=list(page_calculator.logs),
                        recent_errors=calc_job_status.recent_errors,
                    )
            except Exception as e:
                logger.debug(f"Could not load latest calc job for dashboard: {e}")
        return calc_job_status

    @router.get("/admin", response_class=HTMLResponse, include_in_schema=False)
    @router.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
    async def dashboard_page(request: Request) -> Response:
        user = await AuthService.get_current_user_optional(request)
        if not user or not user.is_admin:
            return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

        try:
            stats = await asyncio.wait_for(db.get_stats(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error fetching stats for dashboard: {e}")
            stats = {
                "libraries_count": 0,
                "series_count": 0,
                "books_count": 0,
                "books_with_pages": 0,
                "books_missing_pages": 0,
                "users_count": 0,
                "formats_breakdown": {},
                "last_sync_time": None,
                "sync_status": "idle",
                "database_size_bytes": 0,
            }

        try:
            thumb_count, thumb_bytes = await asyncio.wait_for(
                asyncio.to_thread(thumbnail_cache.get_cache_size), timeout=5.0
            )
        except Exception as e:
            logger.warning(f"Error fetching thumbnail stats for dashboard: {e}")
            thumb_count, thumb_bytes = 0, 0

        try:
            users_list = await asyncio.wait_for(db.get_users_detailed(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error fetching users list for dashboard: {e}")
            users_list = []

        try:
            user_sync.status.total_synced_records = await asyncio.wait_for(
                db.get_total_read_progress_count(), timeout=5.0
            )
        except Exception as e:
            logger.debug(f"Error fetching total synced records for dashboard: {e}")

        calc_job_status = await _resolve_calc_job_status()

        try:
            libraries = await db.get_libraries()
        except Exception:
            libraries = []

        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "user": user,
                "active_page": "dashboard",
                "libraries": libraries,
                "users": users_list,
                "provider_labels": _get_provider_labels(),
                "stats": stats,
                "calc_job": calc_job_status,
                "sync_job": sync_service.status,
                "read_sync_job": user_sync.status,
                "thumbnail_count": thumb_count,
                "thumbnail_bytes": thumb_bytes,
                "grimmory_url": settings.grimmory_url,
                "grimmory_public_url": settings.public_grimmory_url,
                "sync_interval_minutes": settings.sync_interval_minutes,
                "user_sync_interval_minutes": settings.user_sync_interval_minutes,
                "app_version": settings.app_version,
                "image_compression": {
                    "enabled": settings.image_compression_enabled,
                    "format": settings.image_compression_format,
                    "quality": settings.image_compression_quality,
                    "max_dimension": settings.image_compression_max_dimension,
                    "min_size_kb": settings.image_compression_min_size_kb,
                    "cache_type": settings.image_cache_type,
                    "cache_stats": image_compressor.get_cache_stats(),
                },
            },
        )

    @router.get("/stats", response_class=HTMLResponse, include_in_schema=False)
    @router.get("/admin/stats", response_class=HTMLResponse, include_in_schema=False)
    async def stats_page(request: Request) -> Response:
        user = await AuthService.get_current_user_optional(request)
        if not user or not user.is_admin:
            return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

        try:
            stats = await asyncio.wait_for(db.get_detailed_stats(), timeout=8.0)
            try:
                stats["mapping_providers"] = await asyncio.wait_for(db.get_mapping_provider_stats(), timeout=10.0)
            except Exception as map_exc:
                logger.warning(f"Error fetching mapping provider stats: {map_exc!r}")
                stats["mapping_providers"] = {"providers": [], "total_series": 0, "total_books": 0}
        except Exception as e:
            logger.warning(f"Error fetching detailed stats for stats page: {e}")
            stats = {
                "libraries_count": 0,
                "series_count": 0,
                "books_count": 0,
                "books_with_pages": 0,
                "books_missing_pages": 0,
                "total_pages": 0,
                "total_file_size_kb": 0,
                "avg_pages_per_book": 0.0,
                "indexed_page_rows": 0,
                "deleted_books_count": 0,
                "page_calc_errors_count": 0,
                "formats_breakdown": {},
                "formats_detailed": [],
                "libraries_breakdown": [],
                "reading_activity": {
                    "total_records": 0,
                    "completed_books": 0,
                    "in_progress_books": 0,
                    "total_pages_read": 0,
                    "active_readers": 0,
                    "per_user": [],
                },
                "taxonomy_counts": {
                    "authors_count": 0,
                    "tags_count": 0,
                    "genres_count": 0,
                    "moods_count": 0,
                    "publishers_count": 0,
                    "languages_count": 0,
                    "rated_series_count": 0,
                    "rated_books_count": 0,
                    "rules_total": 0,
                    "rules_enabled": 0,
                },
                "metadata_completeness": [],
                "age_rating_distribution": [],
                "top_taxonomy": {"genres": [], "tags": [], "authors": [], "moods": [], "publishers": [], "languages": []},
                "largest_books": [],
                "largest_series": [],
                "reading_timeline": [],
                "recently_finished": [],
                "database_size_bytes": 0,
                "wal_size_bytes": 0,
                "total_storage_bytes": 0,
            }

        try:
            thumb_count, thumb_bytes = await asyncio.wait_for(
                asyncio.to_thread(thumbnail_cache.get_cache_size), timeout=5.0
            )
        except Exception:
            thumb_count, thumb_bytes = 0, 0

        from app.services.memory import get_memory_telemetry
        mem_telemetry = get_memory_telemetry(db)

        try:
            catalog_audit = await asyncio.wait_for(db.get_catalog_audit(limit=25), timeout=8.0)
        except Exception:
            catalog_audit = {"summary": {}, "samples": {}}

        return templates.TemplateResponse(
            request=request,
            name="stats.html",
            context={
                "user": user,
                "active_page": "stats",
                "stats": stats,
                "thumbnail_count": thumb_count,
                "provider_labels": _get_provider_labels(),
                "thumbnail_bytes": thumb_bytes,
                "memory_telemetry": mem_telemetry,
                "catalog_audit": catalog_audit,
                "image_compression": {
                    "enabled": settings.image_compression_enabled,
                    "format": settings.image_compression_format,
                    "quality": settings.image_compression_quality,
                    "cache_type": settings.image_cache_type,
                    "cache_stats": image_compressor.get_cache_stats(),
                },
                "app_version": settings.app_version,
                "grimmory_url": settings.grimmory_url,
                "grimmory_public_url": settings.public_grimmory_url,
            },
        )

    @router.get("/admin/api/stats")
    async def get_detailed_stats_endpoint(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        detailed_stats = await asyncio.wait_for(db.get_detailed_stats(), timeout=8.0)
        try:
            detailed_stats["mapping_providers"] = await asyncio.wait_for(db.get_mapping_provider_stats(), timeout=10.0)
        except Exception as map_exc:
            logger.warning(f"Error fetching mapping provider stats for stats API: {map_exc!r}")
            detailed_stats["mapping_providers"] = {"providers": [], "total_series": 0, "total_books": 0}
        try:
            thumb_count, thumb_bytes = await asyncio.wait_for(
                asyncio.to_thread(thumbnail_cache.get_cache_size), timeout=5.0
            )
        except Exception:
            thumb_count, thumb_bytes = 0, 0
        from app.services.memory import get_memory_telemetry
        mem_telemetry = get_memory_telemetry(db)
        try:
            catalog_audit = await asyncio.wait_for(db.get_catalog_audit(limit=25), timeout=8.0)
        except Exception:
            catalog_audit = {"summary": {}, "samples": {}}
        return {
            "stats": detailed_stats,
            "thumbnails": {"count": thumb_count, "bytes": thumb_bytes},
            "memory_telemetry": mem_telemetry,
            "catalog_audit": catalog_audit,
            "image_compression": {
                "enabled": settings.image_compression_enabled,
                "format": settings.image_compression_format,
                "quality": settings.image_compression_quality,
                "max_dimension": settings.image_compression_max_dimension,
                "min_size_kb": settings.image_compression_min_size_kb,
                "cache_type": settings.image_cache_type,
                "cache_stats": image_compressor.get_cache_stats(),
            },
        }

    @router.get("/admin/api/audit")
    async def get_catalog_audit_endpoint(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        return await db.get_catalog_audit(limit=limit)

    @router.post("/admin/api/audit/cleanup-orphans")
    async def cleanup_orphaned_mappings_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        removed = await db.cleanup_orphaned_book_mappings()
        logger.info(f"Admin '{user.username}' cleaned up {removed} orphaned book_provider_mappings row(s)")
        return {"success": True, "removed": removed}

    @router.get("/pages", response_class=HTMLResponse, include_in_schema=False)
    @router.get("/admin/pages", response_class=HTMLResponse, include_in_schema=False)
    async def pages_page(request: Request) -> Response:
        user = await AuthService.get_current_user_optional(request)
        if not user or not user.is_admin:
            return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

        try:
            stats = await asyncio.wait_for(db.get_stats(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error fetching stats for pages view: {e}")
            stats = {
                "libraries_count": 0, "series_count": 0, "books_count": 0,
                "books_with_pages": 0, "books_missing_pages": 0, "total_pages": 0,
                "formats_breakdown": {}, "database_size_bytes": 0, "wal_size_bytes": 0,
            }

        calc_job_status = await _resolve_calc_job_status()
        try:
            page_calc_errors = await db.get_page_calc_errors(limit=100)
        except Exception as e:
            logger.debug(f"Error loading page_calc_errors for pages view: {e}")
            page_calc_errors = []

        return templates.TemplateResponse(
            request=request,
            name="pages.html",
            context={
                "user": user,
                "active_page": "pages",
                "stats": stats,
                "calc_job": calc_job_status,
                "page_calc_errors": page_calc_errors,
                "app_version": settings.app_version,
                "grimmory_url": settings.grimmory_url,
                "grimmory_public_url": settings.public_grimmory_url,
            },
        )

    @router.get("/users", response_class=HTMLResponse, include_in_schema=False)
    @router.get("/admin/users", response_class=HTMLResponse, include_in_schema=False)
    async def users_page(request: Request) -> Response:
        user = await AuthService.get_current_user_optional(request)
        if not user or not user.is_admin:
            return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

        try:
            users_list = await asyncio.wait_for(db.get_users_detailed(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error fetching users list for users page: {e}")
            users_list = []

        return templates.TemplateResponse(
            request=request,
            name="users.html",
            context={
                "user": user,
                "active_page": "users",
                "users": users_list,
                "app_version": settings.app_version,
                "grimmory_url": settings.grimmory_url,
                "grimmory_public_url": settings.public_grimmory_url,
            },
        )

    @router.get("/logs", response_class=HTMLResponse, include_in_schema=False)
    @router.get("/admin/logs", response_class=HTMLResponse, include_in_schema=False)
    async def logs_page(request: Request) -> Response:
        user = await AuthService.get_current_user_optional(request)
        if not user or not user.is_admin:
            return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

        return templates.TemplateResponse(
            request=request,
            name="logs.html",
            context={
                "user": user,
                "active_page": "logs",
                "sync_logs": sync_service.status.logs[-200:],
                "read_sync_logs": user_sync.status.logs[-200:],
                "proxy_logs": proxy_log_handler.get_logs()[-200:],
                "page_calc_logs": page_calculator.logs[-200:],
                "metadata_rules_logs": (
                    metadata_rule_service.status["logs"][-200:]
                    if metadata_rule_service is not None
                    else []
                ),
                "app_version": settings.app_version,
                "grimmory_url": settings.grimmory_url,
                "grimmory_public_url": settings.public_grimmory_url,
            },
        )

    # ---------------- AJAX Endpoints for WebUI ----------------

    @router.get("/admin/api/activity")
    async def get_background_activity(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)

        calc_running = bool(page_calculator.is_running)
        calc_meta = ""
        if calc_running:
            try:
                calc_job = await _resolve_calc_job_status()
                if getattr(calc_job, "total_books", 0):
                    calc_meta = f"{calc_job.processed_books}/{calc_job.total_books}"
            except Exception:
                pass

        sync_running = bool(getattr(sync_service.status, "is_running", False))
        read_sync_running = bool(getattr(user_sync.status, "is_running", False))

        meta_status = metadata_rule_service.get_status() if metadata_rule_service else {}
        meta_running = bool(meta_status.get("is_running"))
        meta_meta = ""
        if meta_running and meta_status.get("total_books"):
            meta_meta = f"{meta_status.get('processed_books', 0)}/{meta_status.get('total_books', 0)}"

        map_worker_status = metadata_mapping_service.get_worker_status() if metadata_mapping_service else {}
        map_worker_running = bool(map_worker_status.get("is_running"))
        map_apply_status = metadata_mapping_service.get_apply_status() if metadata_mapping_service else {}
        map_apply_running = bool(map_apply_status.get("is_running"))

        active_jobs: List[Dict[str, str]] = []
        if sync_running:
            active_jobs.append({"id": "catalog_sync", "label": "Catalog Sync", "meta": "", "href": "/logs?tab=sync"})
        if read_sync_running:
            active_jobs.append({"id": "read_sync", "label": "Read Sync", "meta": "", "href": "/logs?tab=read-sync"})
        if calc_running:
            active_jobs.append({"id": "page_calc", "label": "Page Calc", "meta": calc_meta, "href": "/pages"})
        if meta_running:
            active_jobs.append({"id": "metadata_rules", "label": "Rules Apply", "meta": meta_meta, "href": "/metadata"})
        if map_worker_running:
            active_jobs.append({
                "id": "mapping_worker",
                "label": "Mapping Fetch",
                "meta": str(map_worker_status.get("current_item") or "")[:24],
                "href": "/mapping",
            })
        if map_apply_running:
            active_jobs.append({
                "id": "mapping_apply",
                "label": "Mapping Apply",
                "meta": str(map_apply_status.get("current_item") or "")[:24],
                "href": "/mapping",
            })

        return {
            "any_running": bool(active_jobs),
            "active_jobs": active_jobs,
            "jobs": {
                "catalog_sync": {"running": sync_running},
                "read_sync": {"running": read_sync_running},
                "page_calc": {"running": calc_running, "meta": calc_meta},
                "metadata_rules": {"running": meta_running, "meta": meta_meta},
                "mapping_worker": {"running": map_worker_running},
                "mapping_apply": {"running": map_apply_running},
            },
        }

    @router.get("/admin/api/status")
    async def get_dashboard_status(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        try:
            stats = await asyncio.wait_for(db.get_stats(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error fetching stats for dashboard API: {e}")
            stats = {}

        try:
            thumb_count, thumb_bytes = await asyncio.wait_for(
                asyncio.to_thread(thumbnail_cache.get_cache_size), timeout=5.0
            )
        except Exception as e:
            logger.warning(f"Error fetching thumbnail stats for dashboard API: {e}")
            thumb_count, thumb_bytes = 0, 0

        try:
            users_list = await asyncio.wait_for(db.get_users_detailed(), timeout=5.0)
        except Exception as e:
            logger.warning(f"Error fetching users list for dashboard API: {e}")
            users_list = []

        try:
            user_sync.status.total_synced_records = await asyncio.wait_for(
                db.get_total_read_progress_count(), timeout=5.0
            )
        except Exception as e:
            logger.debug(f"Error fetching total synced records for dashboard API: {e}")

        calc_job_status = await _resolve_calc_job_status()

        page_calc_errors = []
        try:
            page_calc_errors = await db.get_page_calc_errors(limit=50)
        except Exception as e:
            logger.debug(f"Error fetching page_calc_errors for status API: {e}")

        return {
            "stats": stats,
            "calc_job": calc_job_status.model_dump(),
            "page_calc_errors": page_calc_errors,
            "page_calc_logs": page_calculator.logs[-200:],
            "sync_job": sync_service.status.model_dump(),
            "read_sync_job": user_sync.status.model_dump(),
            "thumbnails": {"count": thumb_count, "bytes": thumb_bytes},
            "sync_running": sync_service.status.is_running,
            "read_sync_running": user_sync.status.is_running,
            "app_version": settings.app_version,
            "users": users_list,
            "image_compression": {
                "enabled": settings.image_compression_enabled,
                "format": settings.image_compression_format,
                "quality": settings.image_compression_quality,
                "max_dimension": settings.image_compression_max_dimension,
                "min_size_kb": settings.image_compression_min_size_kb,
                "cache_type": settings.image_cache_type,
                "cache_stats": image_compressor.get_cache_stats(),
            },
        }

    @router.post("/admin/api/calculate-pages")
    async def trigger_calculate_pages(
        payload: CalcPagesRequest,
        request: Request,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)

        if payload.book_id is not None:
            book = await db.get_book_by_id(payload.book_id, include_deleted=True)
            if not book:
                raise HTTPException(status_code=404, detail=f"Book {payload.book_id} not found")
            result = await page_calculator.calculate_and_save_book(book)
            updated = await db.get_book_by_id(payload.book_id, include_deleted=True)
            p_count = updated.get("page_count", 0) if updated else 0
            return {
                "status": "success" if result == "updated" else ("removed" if result == "removed" else "error"),
                "result": result,
                "book_id": payload.book_id,
                "page_count": p_count,
                "message": f"Successfully calculated {p_count} pages for book {payload.book_id}." if result == "updated" else f"Calculation result: {result}",
            }

        if page_calculator.is_running:
            return {"status": "already_running", "message": "A calculation job is already running"}

        if payload.retry_failed_only:
            failed_books = await db.get_books_with_page_calc_errors()
            if not failed_books:
                return {
                    "status": "no_work",
                    "message": "No problematic books with errors found to retry!",
                    "retry_failed_only": True,
                    "books_to_process": 0,
                }
            page_calculator.start_calculation_job(missing_only=False, retry_failed_only=True)
            return {"status": "started", "retry_failed_only": True, "books_to_process": len(failed_books)}

        if payload.missing_only:
            missing_books = await db.get_books_missing_pages()
            if not missing_books:
                return {
                    "status": "no_work",
                    "message": "All books already have page counts calculated! If you wish to recalculate existing pages, use 'Recalculate All Pages'.",
                    "missing_only": True,
                    "books_to_process": 0,
                }

        page_calculator.start_calculation_job(missing_only=payload.missing_only, retry_failed_only=False)
        return {"status": "started", "missing_only": payload.missing_only}

    @router.get("/admin/api/page-calc/errors")
    async def get_page_calc_errors_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        errors = await db.get_page_calc_errors(limit=200)
        return {"errors": errors, "total": len(errors)}

    @router.post("/admin/api/page-calc/errors/clear")
    async def clear_page_calc_errors_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        await db.clear_page_calc_errors()
        page_calculator.status.recent_errors = []
        return {"status": "cleared", "message": "Page calculation error history has been cleared."}

    @router.post("/admin/api/stop-calculation")
    async def stop_calculate_pages(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        await page_calculator.request_stop()
        return {"status": "stopped", "message": "Page calculation job stopped"}

    @router.post("/admin/api/sync")
    async def trigger_manual_sync(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        if sync_service.status.is_running:
            return {"status": "already_running", "message": "Sync is already in progress"}

        asyncio.create_task(sync_service.sync_all_metadata())
        return {"status": "started"}

    @router.post("/admin/api/sync/clear-logs")
    async def clear_sync_logs(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        sync_service.status.logs = []
        return {"status": "cleared"}

    @router.post("/admin/api/read-sync")
    async def trigger_manual_read_sync(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        if user_sync.status.is_running:
            return {"status": "already_running", "message": "Read sync is already in progress"}

        asyncio.create_task(user_sync.sync_all_active_users())
        return {"status": "started"}

    @router.post("/admin/api/read-sync/clear-logs")
    async def clear_read_sync_logs(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        user_sync.status.logs = []
        return {"status": "cleared"}

    @router.post("/admin/api/thumbnails/cleanup")
    async def cleanup_thumbnails_endpoint(
        request: Request,
        payload: Optional[ThumbnailCleanupRequest] = None,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        max_age = payload.max_age_days if payload is not None else None
        dry_run = bool(payload.dry_run) if payload is not None else False
        result = await cleanup_stale_thumbnails(
            db,
            max_age_days=max_age,
            skip_orphan_check_if_empty_db=False,
            dry_run=dry_run,
        )
        freed_mb = result["freed_bytes"] / (1024 * 1024)
        action = "Would remove" if dry_run else "Removed"
        msg = (
            f"{action} {result['removed']} stale thumbnail(s) "
            f"(orphaned: {result['orphaned']}, expired: {result['expired']}, "
            f"freed {freed_mb:.2f} MB)."
        )
        logger.info(f"Admin '{user.username}' ran thumbnail cleanup (dry_run={dry_run}): {result}")
        return {
            "success": True,
            **result,
            "thumbnails": {
                "count": result["remaining_count"],
                "bytes": result["remaining_bytes"],
            },
            "message": msg,
        }

    @router.post("/admin/api/thumbnails/clear")
    async def clear_thumbnails_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        result = await asyncio.to_thread(thumbnail_cache.clear_all)
        freed_mb = result["freed_bytes"] / (1024 * 1024)
        msg = f"Cleared {result['removed']} cached thumbnail(s) ({freed_mb:.2f} MB freed)."
        logger.info(f"Admin '{user.username}' cleared thumbnail cache: {result}")
        return {
            "success": True,
            **result,
            "thumbnails": {
                "count": result["remaining_count"],
                "bytes": result["remaining_bytes"],
            },
            "message": msg,
        }

    @router.post("/admin/api/optimize-storage")
    async def optimize_storage_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        try:
            await db.prune_expired_proxy_sessions()
        except Exception as e:
            logger.debug(f"Error pruning expired proxy sessions: {e}")

        thumb_cleanup: Dict[str, Any] = {}
        try:
            thumb_cleanup = await cleanup_stale_thumbnails(db, skip_orphan_check_if_empty_db=True)
        except Exception as e:
            logger.debug(f"Error cleaning stale thumbnails during optimize-storage: {e}")

        try:
            await db.checkpoint("TRUNCATE", close_idle_pool=True)
        except Exception as e:
            logger.warning(f"Error during manual WAL checkpoint: {e}")

        from app.services.memory import get_memory_telemetry, release_memory
        mem_result = release_memory()
        mem_telemetry = get_memory_telemetry(db)

        thumb_count = thumb_cleanup.get("remaining_count")
        thumb_bytes = thumb_cleanup.get("remaining_bytes")
        if thumb_count is None or thumb_bytes is None:
            try:
                thumb_count, thumb_bytes = await asyncio.to_thread(thumbnail_cache.get_cache_size)
            except Exception:
                thumb_count, thumb_bytes = 0, 0

        stats = await db.get_stats()
        return {
            "success": True,
            "message": "WAL checkpoint completed and memory reclaimed successfully.",
            "stats": stats,
            "memory": mem_result,
            "memory_telemetry": mem_telemetry,
            "thumbnails_cleaned": thumb_cleanup,
            "thumbnails": {"count": thumb_count, "bytes": thumb_bytes},
        }

    @router.post("/admin/api/purge-and-refresh")
    async def purge_and_refresh_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        # 1. Purge all read progress and R2 progression records from SQLite
        deleted_counts = await db.purge_all_read_progress()

        # 2. Reset user sync cooldowns and locks
        user_sync.clear_all_user_caches()
        user_sync.status.total_synced_records = 0

        # 3. Trigger fresh metadata sync and fresh read status sync (including sync user)
        async def _run_full_refresh():
            try:
                await sync_service.sync_all_metadata()
            except Exception as e:
                logger.error(f"Error during metadata sync in purge-and-refresh: {e}")
            try:
                await user_sync.sync_all_active_users()
            except Exception as e:
                logger.error(f"Error during user read progress sync in purge-and-refresh: {e}")

        asyncio.create_task(_run_full_refresh())

        logger.info(f"Admin '{user.username}' initiated Purge & Refresh from Grimmory: {deleted_counts}")
        return {
            "success": True,
            "message": "Local read progress purged. Fresh synchronization of catalog metadata and read progress from Grimmory (including sync user) has been started.",
            "deleted": deleted_counts,
        }

    # ---------------- User Management Endpoints ----------------

    @router.get("/admin/api/users")
    async def get_users_list_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        users_list = await db.get_users_detailed()
        return {"users": users_list, "total": len(users_list)}

    @router.post("/admin/api/users/{user_id}/purge")
    async def purge_user_endpoint(user_id: int, request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        is_self = (user.user_id == user_id)
        target_row = await db.get_user_by_id(user_id)
        if not target_row:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

        username = target_row.get("username", f"user-{user_id}")
        user_sync.purge_user_cache(user_id)

        if is_self:
            # Purge read progress and progression, but preserve the active admin user account and session token
            deleted_counts = await db.purge_user_read_progress(user_id)
            user_sync.status.total_synced_records = await db.get_total_read_progress_count()
            logger.info(f"Admin '{user.username}' purged own read progress (id={user_id}): {deleted_counts}")
            return {
                "success": True,
                "message": f"Read progress for '{username}' has been purged. Click 'Sync' to re-import fresh status from Grimmory.",
                "deleted": deleted_counts,
            }
        else:
            AuthService.purge_user_sessions(user_id, username=username)
            deleted_counts = await db.purge_user(user_id)
            user_sync.status.total_synced_records = await db.get_total_read_progress_count()
            logger.info(f"Admin '{user.username}' purged user '{username}' (id={user_id}): {deleted_counts}")
            return {
                "success": True,
                "message": f"User '{username}' and all associated read progress, settings, and cached sessions have been purged.",
                "deleted": deleted_counts,
            }

    @router.post("/admin/api/users/{user_id}/sync")
    async def sync_user_endpoint(user_id: int, request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)

        target_row = await db.get_user_by_id(user_id)
        if not target_row:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

        if not target_row.get("token"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"User '{target_row.get('username')}' has no saved authentication token to connect to Grimmory.",
            )

        assigned_libs = []
        try:
            assigned_libs = json.loads(target_row.get("assigned_libraries") or "[]")
        except Exception:
            pass

        target_session = UserSession(
            user_id=target_row["id"],
            username=target_row["username"],
            token=target_row["token"],
            is_admin=bool(target_row["is_admin"]),
            assigned_library_ids=assigned_libs,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
        )

        success = await user_sync.capture_and_sync_user(target_session, force=True)
        return {
            "success": success,
            "message": f"Read progress sync completed for user '{target_row['username']}'." if success else f"Read progress sync failed for user '{target_row['username']}'."
        }

    # ---------------- Reader Image Optimization Endpoints ----------------

    @router.post("/admin/api/image-compression")
    async def update_image_compression_endpoint(
        payload: ImageCompressionConfigRequest,
        request: Request,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)

        if payload.enabled is not None:
            settings.image_compression_enabled = payload.enabled
        if payload.format is not None:
            settings.image_compression_format = payload.format
        if payload.quality is not None:
            settings.image_compression_quality = payload.quality
        if payload.max_dimension is not None:
            settings.image_compression_max_dimension = payload.max_dimension
        if payload.min_size_kb is not None:
            settings.image_compression_min_size_kb = payload.min_size_kb
        if payload.cache_type is not None:
            settings.image_cache_type = payload.cache_type

        status_text = "enabled" if settings.image_compression_enabled else "disabled"
        logger.info(
            f"Admin '{user.username}' updated image compression config: "
            f"enabled={settings.image_compression_enabled}, format={settings.image_compression_format}, "
            f"quality={settings.image_compression_quality}, max_dimension={settings.image_compression_max_dimension}, "
            f"cache_type={settings.image_cache_type}"
        )
        return {
            "success": True,
            "message": f"Reader image compression is now {status_text}.",
            "image_compression": {
                "enabled": settings.image_compression_enabled,
                "format": settings.image_compression_format,
                "quality": settings.image_compression_quality,
                "max_dimension": settings.image_compression_max_dimension,
                "min_size_kb": settings.image_compression_min_size_kb,
                "cache_type": settings.image_cache_type,
                "cache_stats": image_compressor.get_cache_stats(),
            },
        }

    @router.post("/admin/api/image-compression/clear-cache")
    async def clear_image_compression_cache_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        image_compressor.clear_cache()
        logger.info(f"Admin '{user.username}' cleared image compression page cache.")
        return {
            "success": True,
            "message": "In-memory reader image cache cleared successfully.",
            "cache_stats": image_compressor.get_cache_stats(),
        }

    # ---------------- Configuration File & Settings Endpoints ----------------

    @router.get("/settings", response_class=HTMLResponse, include_in_schema=False)
    @router.get("/admin/settings", response_class=HTMLResponse, include_in_schema=False)
    async def settings_page(request: Request) -> Response:
        user = await AuthService.get_current_user_optional(request)
        if not user or not user.is_admin:
            return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

        cfg_dict = settings.to_config_dict()
        cfg_path = str(settings.resolve_config_path())
        raw_json_str = json.dumps(cfg_dict, indent=2)
        from app.services.metadata_mapping import get_mappings_backup_status

        libraries = await db.get_libraries()

        return templates.TemplateResponse(
            request=request,
            name="settings.html",
            context={
                "user": user,
                "active_page": "settings",
                "settings": cfg_dict,
                "config_path": cfg_path,
                "rules_path": str(settings.resolve_rules_path()),
                "mappings_path": str(settings.resolve_mappings_path()),
                "mappings_backup_status": get_mappings_backup_status(),
                "raw_json": raw_json_str,
                "libraries": libraries,
                "all_providers": list(_get_provider_names()),
                "provider_labels": _get_provider_labels(),
                "provider_descriptors": _get_provider_descriptors(),
                "metadata_job_status": metadata_rule_service.get_status() if metadata_rule_service is not None else None,
                "app_version": settings.app_version,
                "grimmory_url": settings.grimmory_url,
                "grimmory_public_url": settings.public_grimmory_url,
            },
        )

    @router.get("/admin/api/settings")
    async def get_settings_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        cfg_dict = settings.to_config_dict()
        cfg_path = str(settings.resolve_config_path())
        return {
            "success": True,
            "settings": cfg_dict,
            "config_path": cfg_path,
            "raw_json": json.dumps(cfg_dict, indent=2),
        }

    @router.post("/admin/api/settings")
    async def save_settings_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload")

        updates = body.get("settings", body)
        if not isinstance(updates, dict):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Settings payload must be a JSON object")

        old_grimmory_url = settings.grimmory_url
        old_sync_creds = (settings.sync_username, settings.sync_password)

        updated_dict = settings.save_config_file(updates)

        # Propagate dynamic changes to live singletons
        if settings.grimmory_url != old_grimmory_url:
            grimmory_client.update_base_url(settings.grimmory_url)
        elif (settings.sync_username, settings.sync_password) != old_sync_creds:
            grimmory_client._sync_token = None
            grimmory_client._sync_token_expires_at = None

        templates.env.globals["grimmory_url"] = settings.grimmory_url
        templates.env.globals["grimmory_public_url"] = settings.public_grimmory_url
        memory_cache.ttl = settings.cache_ttl
        new_thumb_dir = Path(settings.thumbnails_dir)
        if thumbnail_cache.base_dir != new_thumb_dir:
            thumbnail_cache.base_dir = new_thumb_dir
            thumbnail_cache._invalidate_size_cache()
        thumbnail_cache.max_age_days = max(0, int(settings.thumbnail_cache_max_age_days))
        image_compressor.memory_cache.max_items = settings.image_cache_memory_max_items
        image_compressor.disk_cache.base_dir = Path(settings.image_cache_disk_dir)
        image_compressor.clear_cache()

        log_level = getattr(logging, settings.log_level.upper(), None)
        if isinstance(log_level, int):
            logging.getLogger().setLevel(log_level)

        if metadata_rule_service is not None and "metadata_rules_interval_minutes" in updates:
            metadata_rule_service.notify_schedule_changed()
        if metadata_mapping_service is not None and (
            "mangabaka_update_interval_hours" in updates
            or "bookwalker_update_interval_hours" in updates
        ):
            metadata_mapping_service.notify_db_schedule_changed()
        if metadata_mapping_service is not None and "mappings_backup_interval_minutes" in updates:
            metadata_mapping_service.notify_mappings_backup_schedule_changed()

        logger.info(f"Admin '{user.username}' saved configuration to {settings.resolve_config_path()}")
        return {
            "success": True,
            "message": f"Configuration saved successfully to {settings.resolve_config_path()}.",
            "settings": updated_dict,
            "config_path": str(settings.resolve_config_path()),
            "metadata_job_status": metadata_rule_service.get_status() if metadata_rule_service is not None else None,
        }

    @router.post("/admin/api/settings/test-connection")
    async def test_grimmory_connection_endpoint(
        request: Request,
        payload: Optional[GrimmoryConnectionTestRequest] = None,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        raw_url = (payload.grimmory_url if payload and payload.grimmory_url is not None else settings.grimmory_url) or ""
        target_url = raw_url.strip().rstrip("/")
        parsed = urlparse(target_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="grimmory_url must be a valid http:// or https:// URL",
            )

        username = (
            payload.sync_username.strip()
            if payload and payload.sync_username is not None
            else (settings.sync_username or "").strip()
        )
        raw_pw = payload.sync_password if payload and payload.sync_password is not None else ""
        if raw_pw.strip():
            password = raw_pw
        elif username and username == (settings.sync_username or "").strip():
            password = settings.sync_password or ""
        else:
            password = ""

        return await _probe_grimmory_connection(target_url, username, password)

    # ---------------- Book Explorer & Logs API Endpoints ----------------

    @router.get("/admin/api/books/search")
    async def search_books_endpoint(
        request: Request,
        query: Optional[str] = Query(None),
        library_id: Optional[int] = Query(None),
        limit: int = Query(24, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)

        records, total = await db.get_books_list(
            library_id=library_id,
            search=query.strip() if query else None,
            offset=offset,
            limit=limit,
            sort_by="created",
            sort_dir="desc",
            user_id=user.user_id if user else None,
        )

        formatted_books = []
        for r in records:
            formatted_books.append({
                "id": r["id"],
                "name": r.get("name", ""),
                "series_id": r.get("series_id"),
                "series_name": r.get("series_name") or r.get("series_id", ""),
                "number": r.get("number", 0.0),
                "book_type": r.get("book_type") or "EPUB",
                "page_count": r.get("page_count", 0),
                "file_size": r.get("file_size_kb", 0) or r.get("file_size", 0),
                "library_id": r.get("library_id"),
                "user_completed": bool(r.get("user_completed")),
                "user_page": r.get("user_page", 0),
            })

        return {"books": formatted_books, "total": total, "limit": limit, "offset": offset}

    @router.get("/admin/api/series/search")
    async def search_series_endpoint(
        request: Request,
        query: Optional[str] = Query(None),
        library_id: Optional[int] = Query(None),
        sort: str = Query("latest_book_desc"),
        limit: int = Query(24, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ) -> Dict[str, Any]:
        import aiosqlite
        from app.services.mapper import (
            extract_authors_data,
            extract_language,
            extract_publisher,
            parse_raw_json,
        )

        series_sort_sql = {
            "latest_book_desc": "bs.latest_book_created DESC, bs.latest_book_id DESC, s.name COLLATE NOCASE ASC, s.id ASC",
            "latest_book_asc": "CASE WHEN bs.latest_book_created = '' THEN 1 ELSE 0 END ASC, bs.latest_book_created ASC, bs.latest_book_id ASC, s.name COLLATE NOCASE ASC, s.id ASC",
            "name_asc": "s.name COLLATE NOCASE ASC, s.id ASC",
            "name_desc": "s.name COLLATE NOCASE DESC, s.id DESC",
            "books_desc": "bs.active_books_count DESC, bs.latest_book_created DESC, s.name COLLATE NOCASE ASC, s.id ASC",
            "books_asc": "bs.active_books_count ASC, s.name COLLATE NOCASE ASC, s.id ASC",
            "release_desc": "CASE WHEN COALESCE(NULLIF(s.release_date, ''), bs.latest_release_date, '') = '' THEN 1 ELSE 0 END ASC, COALESCE(NULLIF(s.release_date, ''), bs.latest_release_date, '') DESC, s.name COLLATE NOCASE ASC, s.id ASC",
        }
        sort_key = (sort or "latest_book_desc").strip().lower()
        if sort_key not in series_sort_sql:
            sort_key = "latest_book_desc"
        order_by_sql = series_sort_sql[sort_key]

        await require_admin_session(request)
        base_clauses: List[str] = []
        params: List[Any] = []
        if library_id is not None:
            base_clauses.append("s.library_id = ?")
            params.append(int(library_id))

        q_clean = (query or "").strip()
        if q_clean:
            like = f"%{q_clean}%"
            if q_clean.isdigit():
                base_clauses.append(
                    "(s.name LIKE ? OR s.id = ? OR EXISTS ("
                    "SELECT 1 FROM books b WHERE b.series_id = s.id AND b.deleted = 0 "
                    "AND (b.name LIKE ? OR b.id = ?)))"
                )
                params.extend([like, q_clean, like, int(q_clean)])
            else:
                base_clauses.append(
                    "(s.name LIKE ? OR s.id = ? OR EXISTS ("
                    "SELECT 1 FROM books b WHERE b.series_id = s.id AND b.deleted = 0 "
                    "AND (b.name LIKE ? OR COALESCE(b.raw_json, '') LIKE ?)))"
                )
                params.extend([like, q_clean, like, like])

        count_clauses = [
            "EXISTS (SELECT 1 FROM books b WHERE b.series_id = s.id AND b.deleted = 0)"
        ] + base_clauses
        count_where_sql = f"WHERE {' AND '.join(count_clauses)}"
        data_where_sql = f"WHERE {' AND '.join(base_clauses)}" if base_clauses else ""

        async with db.get_db() as conn:
            conn.row_factory = aiosqlite.Row
            c_cur = await conn.execute(
                f"SELECT COUNT(*) FROM series s {count_where_sql}",
                params,
            )
            c_row = await c_cur.fetchone()
            total = int(c_row[0]) if c_row else 0

            d_cur = await conn.execute(
                f"""
                SELECT
                    s.id,
                    s.name,
                    s.library_id,
                    COALESCE(l.name, '') AS library_name,
                    s.raw_json,
                    bs.active_books_count,
                    bs.book_types_csv,
                    bs.latest_book_created
                FROM series s
                JOIN (
                    SELECT
                        series_id,
                        COUNT(*) AS active_books_count,
                        GROUP_CONCAT(DISTINCT UPPER(COALESCE(NULLIF(book_type, ''), 'EPUB'))) AS book_types_csv,
                        MAX(COALESCE(NULLIF(created, ''), NULLIF(last_modified, ''), '')) AS latest_book_created,
                        MAX(id) AS latest_book_id,
                        MAX(COALESCE(NULLIF(released, ''), '')) AS latest_release_date
                    FROM books
                    WHERE deleted = 0
                    GROUP BY series_id
                ) bs ON bs.series_id = s.id
                LEFT JOIN libraries l ON l.id = s.library_id
                {data_where_sql}
                ORDER BY {order_by_sql}
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            )
            rows = await d_cur.fetchall()

            sids = [str(r["id"]) for r in rows]
            bpm_series_map: Dict[str, str] = {}
            if sids:
                for i in range(0, len(sids), 500):
                    chunk = sids[i : i + 500]
                    ph = ",".join("?" for _ in chunk)
                    b_cur = await conn.execute(
                        f"""
                        SELECT b.series_id, bpm.provider, MIN(bpm.url) AS sample_url
                        FROM books b
                        JOIN book_provider_mappings bpm ON bpm.book_id = b.id
                        WHERE b.deleted = 0 AND b.series_id IN ({ph})
                        GROUP BY b.series_id, bpm.provider
                        """,
                        chunk,
                    )
                    for br in await b_cur.fetchall():
                        bpm_series_map[f"{br['series_id']}|{str(br['provider']).lower()}"] = str(br["sample_url"] or "")
                    t_cur = await conn.execute(
                        f"""
                        SELECT b.series_id, tpl.provider, MIN(tpl.url) AS sample_url
                        FROM books b
                        JOIN target_provider_links tpl
                          ON tpl.target_type = 'book' AND tpl.target_id = CAST(b.id AS TEXT)
                        WHERE b.deleted = 0 AND b.series_id IN ({ph})
                        GROUP BY b.series_id, tpl.provider
                        """,
                        chunk,
                    )
                    for tr in await t_cur.fetchall():
                        bpm_series_map.setdefault(
                            f"{tr['series_id']}|{str(tr['provider']).lower()}",
                            str(tr["sample_url"] or ""),
                        )

        from app.services.metadata_mapping import resolve_provider_order_for_library

        links_map = await db.get_target_provider_links_batch("series", sids, include_metadata=False)
        rank_cache: Dict[Optional[int], Dict[str, int]] = {}
        series_out: List[Dict[str, Any]] = []
        for r in rows:
            sid = str(r["id"])
            lib_id = r["library_id"]
            raw = parse_raw_json(r["raw_json"])
            authors = [a["name"] for a in extract_authors_data(raw) if a.get("name")][:3]
            mapped_providers: List[Dict[str, Any]] = []
            seen_provs = set()
            for lnk in links_map.get(sid, []):
                prov = str(lnk["provider"]).lower()
                if prov not in seen_provs:
                    seen_provs.add(prov)
                    mapped_providers.append({
                        "provider": prov,
                        "url": lnk["url"],
                        "match_source": lnk.get("match_source") or "manual",
                    })
            for key, sample_url in bpm_series_map.items():
                k_sid, k_prov = key.split("|", 1)
                if k_sid == sid and k_prov not in seen_provs:
                    seen_provs.add(k_prov)
                    mapped_providers.append({
                        "provider": k_prov,
                        "url": sample_url,
                        "match_source": "book_volume",
                    })
            if len(mapped_providers) > 1:
                rank = rank_cache.get(lib_id)
                if rank is None:
                    order = resolve_provider_order_for_library(lib_id)
                    rank = {p: i for i, p in enumerate(order)}
                    rank_cache[lib_id] = rank
                mapped_providers.sort(key=lambda m: (rank.get(m["provider"], 999), m["provider"]))

            btypes_raw = str(r["book_types_csv"] or "")
            book_types = [t.strip() for t in btypes_raw.split(",") if t.strip()]
            series_out.append({
                "id": sid,
                "name": r["name"] or sid,
                "library_id": lib_id,
                "library_name": r["library_name"] or "",
                "books_count": int(r["active_books_count"] or 0),
                "book_types": book_types,
                "authors": authors,
                "language": extract_language(raw),
                "publisher": extract_publisher(raw),
                "mapped_providers": mapped_providers,
                "latest_book_created": r["latest_book_created"] or "",
            })

        return {"series": series_out, "total": total, "limit": limit, "offset": offset, "sort": sort_key}

    @router.get("/admin/api/series/{series_id}/books")
    async def get_series_books_detail_endpoint(
        series_id: str,
        request: Request,
    ) -> Dict[str, Any]:
        from app.services.mapper import (
            extract_authors_data,
            extract_genres,
            extract_language,
            extract_publisher,
            extract_summary,
            extract_tags,
            parse_raw_json,
        )

        user = await require_admin_session(request)
        series = await db.get_series_by_id(series_id, user_id=user.user_id if user else None)
        if not series:
            series = await db.find_series_by_id_or_slug(series_id, user_id=user.user_id if user else None)
        if not series:
            raise HTTPException(status_code=404, detail=f"Series '{series_id}' not found")

        from app.services.metadata_mapping import resolve_provider_order_for_library

        sid = str(series["id"])
        s_lib_id = series.get("library_id")
        prov_order = resolve_provider_order_for_library(s_lib_id)
        prov_rank = {p: i for i, p in enumerate(prov_order)}
        s_raw = parse_raw_json(series.get("raw_json"))
        s_links = await db.get_target_provider_links("series", sid)
        series_links_out = [
            {
                "provider": str(lnk["provider"]).lower(),
                "url": lnk["url"],
                "match_source": lnk.get("match_source") or "manual",
                "scope": "series",
            }
            for lnk in s_links
        ]
        series_links_out.sort(key=lambda m: (prov_rank.get(m["provider"], 999), m["provider"]))

        books, _ = await db.get_books_list(
            series_id=sid,
            unpaged=True,
            sort_by="number",
            sort_dir="asc",
            user_id=user.user_id if user else None,
        )
        book_ids = [int(b["id"]) for b in books]
        book_links_map = await db.get_target_provider_links_batch(
            "book", [str(bid) for bid in book_ids], include_metadata=False
        )
        bpm_map = await db.get_book_provider_mappings_batch(book_ids)

        books_out: List[Dict[str, Any]] = []
        for b in books:
            bid = int(b["id"])
            raw = parse_raw_json(b.get("raw_json"))
            meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            isbn = str(
                meta.get("isbn13")
                or meta.get("isbn10")
                or meta.get("isbn")
                or raw.get("isbn13")
                or raw.get("isbn10")
                or raw.get("isbn")
                or ""
            ).replace("-", "").strip()

            merged_links: List[Dict[str, Any]] = []
            seen_provs = set()
            for lnk in book_links_map.get(str(bid), []):
                prov = str(lnk["provider"]).lower()
                if prov not in seen_provs:
                    seen_provs.add(prov)
                    merged_links.append({
                        "provider": prov,
                        "url": lnk["url"],
                        "scope": "book",
                    })
            for bm in bpm_map.get(bid, []):
                prov = str(bm["provider"]).lower()
                if prov not in seen_provs:
                    seen_provs.add(prov)
                    merged_links.append({
                        "provider": prov,
                        "url": bm["url"],
                        "scope": "book",
                    })
            for sl in series_links_out:
                if sl["provider"] not in seen_provs:
                    seen_provs.add(sl["provider"])
                    merged_links.append({
                        "provider": sl["provider"],
                        "url": sl["url"],
                        "scope": "series",
                    })
            if len(merged_links) > 1:
                merged_links.sort(key=lambda m: (prov_rank.get(m["provider"], 999), m["provider"]))

            books_out.append({
                "id": bid,
                "name": b.get("name", ""),
                "number": b.get("number", 0.0),
                "book_type": b.get("book_type") or "EPUB",
                "page_count": int(b.get("page_count") or 0),
                "language": extract_language(raw),
                "publisher": extract_publisher(raw),
                "published_date": str(
                    meta.get("publishedDate")
                    or meta.get("releaseDate")
                    or raw.get("publishedDate")
                    or b.get("released")
                    or ""
                )[:10],
                "isbn": isbn,
                "authors": [a["name"] for a in extract_authors_data(raw) if a.get("name")][:4],
                "genres": extract_genres(raw),
                "tags": extract_tags(raw),
                "has_description": bool(extract_summary(raw)),
                "user_completed": bool(b.get("user_completed")),
                "user_page": int(b.get("user_page") or 0),
                "links": merged_links,
            })

        return {
            "series": {
                "id": sid,
                "name": series.get("name") or sid,
                "library_id": series.get("library_id"),
                "books_count": len(books_out),
                "language": extract_language(s_raw),
                "publisher": extract_publisher(s_raw),
                "mapped_providers": series_links_out,
            },
            "books": books_out,
        }

    @router.post("/admin/api/books/{book_id}/calculate-pages")
    async def trigger_calculate_single_book_pages(
        book_id: int,
        request: Request,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)

        book = await db.get_book_by_id(book_id, include_deleted=True)
        if not book:
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")

        result = await page_calculator.calculate_and_save_book(book)
        updated = await db.get_book_by_id(book_id, include_deleted=True)
        p_count = updated.get("page_count", 0) if updated else 0

        if result == "updated":
            return {
                "status": "success",
                "result": result,
                "book_id": book_id,
                "page_count": p_count,
                "message": f"Successfully calculated {p_count} pages for book {book_id}.",
            }
        elif result == "removed":
            return {
                "status": "removed",
                "result": result,
                "book_id": book_id,
                "page_count": 0,
                "message": f"Book {book_id} was removed from Grimmory and marked as deleted.",
            }
        else:
            return {
                "status": "error",
                "result": result,
                "book_id": book_id,
                "page_count": p_count,
                "message": f"Failed to calculate pages for book {book_id}. See problematic files list for details.",
            }

    @router.post("/admin/api/books/{book_id}/progress/pull")
    async def pull_book_progress(
        book_id: int,
        request: Request,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)

        book = await db.get_book_by_id(book_id, include_deleted=False)
        if not book:
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")

        token = user.token
        if not token or (settings.sync_username and user.username == settings.sync_username):
            try:
                token = await grimmory_client.get_sync_token()
            except Exception:
                token = user.token

        try:
            b = await grimmory_client.get_book(book_id, token=token)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                raise HTTPException(status_code=404, detail=f"Book {book_id} not found in Grimmory")
            raise HTTPException(status_code=e.response.status_code, detail=f"Grimmory returned HTTP {e.response.status_code}")
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not connect to Grimmory: {e}")

        meta = b.get("metadata") or {}
        page_count = _safe_int(meta.get("pageCount") or b.get("page_count") or book.get("page_count"), 0)

        read_status = b.get("readStatus")
        date_finished = b.get("dateFinished")
        cbx = b.get("cbxProgress") if isinstance(b.get("cbxProgress"), dict) else None
        pdf = b.get("pdfProgress") if isinstance(b.get("pdfProgress"), dict) else None
        epub = b.get("epubProgress") if isinstance(b.get("epubProgress"), dict) else None
        rp = b.get("readProgress") if isinstance(b.get("readProgress"), dict) else None

        cbx_perc = _safe_float(cbx.get("percentage")) if cbx else 0.0
        cbx_page = _safe_int(cbx.get("page")) if cbx else 0
        pdf_perc = _safe_float(pdf.get("percentage")) if pdf else 0.0
        pdf_page = _safe_int(pdf.get("page")) if pdf else 0
        epub_perc = _safe_float(epub.get("percentage")) if epub else 0.0

        is_completed = False
        is_in_prog = False
        page = 1
        read_date = None

        if read_status == "READ" or date_finished:
            is_completed = True
            read_date = date_finished
        elif cbx and (cbx_perc >= 95.0 or (page_count > 0 and cbx_page >= page_count)):
            is_completed = True
            read_date = cbx.get("lastRead")
        elif pdf and (pdf_perc >= 95.0 or (page_count > 0 and pdf_page >= page_count)):
            is_completed = True
            read_date = pdf.get("lastRead")
        elif epub and epub_perc >= 95.0:
            is_completed = True
            read_date = epub.get("lastRead")
        elif rp and (rp.get("completed") or (page_count > 0 and _safe_int(rp.get("page")) >= page_count)):
            is_completed = True
            read_date = rp.get("readDate")

        if not is_completed:
            epub_page = max(1, round((epub_perc / 100.0) * page_count)) if epub_perc > 0 and page_count > 0 else 1
            if read_status in ("READING", "IN_PROGRESS"):
                is_in_prog = True
                read_date = (
                    (cbx.get("lastRead") if cbx else None)
                    or (pdf.get("lastRead") if pdf else None)
                    or (epub.get("lastRead") if epub else None)
                    or (rp.get("readDate") if rp else None)
                )
                page = cbx_page or pdf_page or (epub_page if epub_perc > 0 else 1)
            elif cbx_perc > 0 or cbx_page > 0:
                is_in_prog = True
                page = cbx_page or 1
                read_date = cbx.get("lastRead")
            elif pdf_perc > 0 or pdf_page > 0:
                is_in_prog = True
                page = pdf_page or 1
                read_date = pdf.get("lastRead")
            elif epub_perc > 0:
                is_in_prog = True
                page = epub_page
                read_date = epub.get("lastRead")
            elif rp:
                rp_page = _safe_int(rp.get("page"))
                if rp_page > 1 or (rp.get("completed") is False and rp.get("readDate")):
                    is_in_prog = True
                    page = rp_page or 1
                    read_date = rp.get("readDate")

        if is_completed:
            final_page = (
                page_count
                or (cbx_page if cbx_page > 0 else None)
                or (pdf_page if pdf_page > 0 else None)
                or (epub_page if epub_perc > 0 else None)
                or 1
            )
            iso_ts = format_iso_timestamp(read_date or b.get("last_modified") or b.get("addedOn"))
            await db.upsert_read_progress(
                user_id=user.user_id,
                book_id=book_id,
                page=final_page,
                completed=True,
                read_date=iso_ts,
            )
            return {
                "status": "success",
                "action": "pull",
                "book_id": book_id,
                "completed": True,
                "page": final_page,
                "message": f"Pulled read status (Completed, page {final_page}) from Grimmory.",
            }
        elif is_in_prog:
            iso_ts = format_iso_timestamp(read_date or b.get("last_modified") or b.get("addedOn"))
            await db.upsert_read_progress(
                user_id=user.user_id,
                book_id=book_id,
                page=page,
                completed=False,
                read_date=iso_ts,
            )
            return {
                "status": "success",
                "action": "pull",
                "book_id": book_id,
                "completed": False,
                "page": page,
                "message": f"Pulled reading progress (In Progress, page {page}) from Grimmory.",
            }
        else:
            await db.delete_read_progress(user_id=user.user_id, book_id=book_id)
            return {
                "status": "success",
                "action": "pull",
                "book_id": book_id,
                "completed": False,
                "page": 0,
                "message": "Grimmory reports unread; local progress cleared.",
            }

    @router.post("/admin/api/books/{book_id}/progress/push")
    async def push_book_progress(
        book_id: int,
        request: Request,
        payload: Optional[BookProgressPushRequest] = None,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)

        book = await db.get_book_by_id(book_id, include_deleted=False)
        if not book:
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")

        token = user.token
        if not token or (settings.sync_username and user.username == settings.sync_username):
            try:
                token = await grimmory_client.get_sync_token()
            except Exception:
                token = user.token

        if payload and (payload.completed is not None or payload.page is not None):
            cur_prog = await db.get_book_read_progress(user.user_id, book_id) or {}
            new_comp = payload.completed if payload.completed is not None else bool(cur_prog.get("completed"))
            new_page = payload.page if payload.page is not None else cur_prog.get("page", 1)
            now_iso = datetime.now(timezone.utc).isoformat()
            await db.upsert_read_progress(
                user_id=user.user_id,
                book_id=book_id,
                page=new_page,
                completed=new_comp,
                read_date=now_iso,
            )

        progress = await db.get_book_read_progress(user.user_id, book_id)

        try:
            if progress and (progress.get("completed") or progress.get("page", 0) > 0):
                page = progress.get("page", 1)
                completed = bool(progress.get("completed"))
                page_count = book.get("page_count", 0)
                percentage = 100.0 if completed else (round((page / max(1, page_count)) * 100.0, 2) if page_count > 0 else 0.0)
                timestamp = progress.get("read_date") or datetime.now(timezone.utc).isoformat()

                req = build_grimmory_progress_request(
                    book_id=book_id,
                    page=page,
                    percentage=percentage,
                    completed=completed,
                    timestamp=timestamp,
                )
                await grimmory_client.update_read_progress(req, token=token)
                await grimmory_client.update_read_status([book_id], "READ" if completed else "READING", token=token)
                schedule_koreader_progress_sync(book, book_id, page, page_count, percentage, token=token)

                return {
                    "status": "success",
                    "action": "push",
                    "book_id": book_id,
                    "completed": completed,
                    "page": page,
                    "message": f"Pushed read progress ({'Completed' if completed else f'page {page}'}) to Grimmory.",
                }
            else:
                await grimmory_client.update_read_status([book_id], "UNREAD", token=token)
                return {
                    "status": "success",
                    "action": "push",
                    "book_id": book_id,
                    "completed": False,
                    "page": 0,
                    "message": "Local status is unread; pushed UNREAD status to Grimmory.",
                }
        except httpx.HTTPStatusError as e:
            raise HTTPException(status_code=e.response.status_code, detail=f"Grimmory returned HTTP {e.response.status_code}")
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not push to Grimmory: {e}")

    @router.get("/admin/api/logs")
    async def get_logs_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        return {
            "sync_logs": sync_service.status.logs[-200:],
            "read_sync_logs": user_sync.status.logs[-200:],
            "proxy_logs": proxy_log_handler.get_logs()[-200:],
            "page_calc_logs": page_calculator.logs[-200:],
            "metadata_rules_logs": (
                metadata_rule_service.status["logs"][-200:]
                if metadata_rule_service is not None
                else []
            ),
        }

    @router.post("/admin/api/logs/clear")
    async def clear_logs_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass

        log_type = body.get("type", "all")
        if log_type in ("sync", "all"):
            sync_service.status.logs.clear()
        if log_type in ("read-sync", "read_sync", "all"):
            user_sync.status.logs.clear()
        if log_type in ("proxy", "all"):
            proxy_log_handler.clear()
        if log_type in ("page-calc", "page_calc", "all"):
            page_calculator.clear_logs()
        if log_type in ("metadata-rules", "metadata_rules", "all") and metadata_rule_service is not None:
            metadata_rule_service.clear_logs()

        logger.info(f"Admin '{user.username}' cleared log buffer ({log_type})")
        return {"success": True, "message": f"Logs cleared ({log_type})."}

    # ---------------- Notifications Test & Full Backup/Restore ----------------

    @router.post("/admin/api/notifications/test")
    async def test_notifications_endpoint(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        overrides: Dict[str, str] = {}
        try:
            body = await request.json()
            if isinstance(body, dict):
                for key in (
                    "notification_webhook_url",
                    "notification_discord_webhook_url",
                    "notification_ntfy_url",
                    "notification_pushover_token",
                    "notification_pushover_user",
                ):
                    if key in body and body[key] is not None:
                        overrides[key] = str(body[key])
        except Exception:
            pass
        from app.services.notifications import notification_service
        return await notification_service.send_notification(
            event="test",
            title="Grimmory Proxy Test Notification",
            message="Notifications are configured and working properly.",
            force=True,
            overrides=overrides or None,
        )

    @router.get("/admin/api/backup/export")
    async def export_backup_endpoint(
        request: Request,
        include_secrets: bool = Query(False),
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        from app.services.metadata_rules import export_portable_rules

        cfg_out = settings.to_config_dict()
        secret_fields = ("sync_password", "koakuma_api_key", "nhentai_api_key", "google_books_api_key", "notification_pushover_token")
        if not include_secrets:
            for sf in secret_fields:
                if cfg_out.get(sf):
                    cfg_out[sf] = ""

        rules = await db.get_metadata_rules(enabled_only=False)
        mapping_backup = await db.export_mapping_backup()
        return {
            "format": "grimmory-proxy-backup",
            "version": settings.app_version,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "include_secrets": bool(include_secrets),
            "settings": cfg_out,
            "metadata_rules": export_portable_rules(rules),
            "mapping_queue": mapping_backup["mapping_queue"],
            "book_provider_mappings": mapping_backup["book_provider_mappings"],
            "target_provider_links": mapping_backup.get("target_provider_links", []),
        }

    @router.post("/admin/api/backup/import")
    async def import_backup_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON backup payload")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Backup payload must be a JSON object")

        mode = str(body.get("mode") or "merge").strip().lower()
        if mode not in ("merge", "replace"):
            raise HTTPException(status_code=400, detail="mode must be 'merge' or 'replace'")

        restored: Dict[str, Any] = {
            "settings_updated": False,
            "metadata_rules": 0,
            "mapping_queue": 0,
            "book_provider_mappings": 0,
            "target_provider_links": 0,
        }

        if isinstance(body.get("settings"), dict):
            settings.save_config_file(body["settings"])
            restored["settings_updated"] = True
            if metadata_rule_service is not None:
                metadata_rule_service.notify_schedule_changed()
            if metadata_mapping_service is not None:
                metadata_mapping_service.notify_db_schedule_changed()

        if isinstance(body.get("metadata_rules"), list):
            from app.services.metadata_rules import save_rules_file, validate_rule_payload
            validated_rules: List[Dict[str, Any]] = []
            for idx, r in enumerate(body["metadata_rules"]):
                if not isinstance(r, dict):
                    raise HTTPException(status_code=400, detail=f"metadata_rules[{idx}]: object required")
                try:
                    validated_rules.append(validate_rule_payload(r, partial=False))
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=f"metadata_rules[{idx}]: {exc}") from exc
            rule_mode = "replace" if mode == "replace" else "append"
            await db.replace_or_append_metadata_rules(validated_rules, mode=rule_mode)
            try:
                await save_rules_file(db)
            except Exception as exc:
                logger.warning(f"Failed saving metadata_rules.json after backup import: {exc}")
            restored["metadata_rules"] = len(validated_rules)

        q_items = body.get("mapping_queue") if isinstance(body.get("mapping_queue"), list) else []
        b_maps = body.get("book_provider_mappings") if isinstance(body.get("book_provider_mappings"), list) else []
        t_links = body.get("target_provider_links") if isinstance(body.get("target_provider_links"), list) else None
        if q_items or b_maps or t_links or mode == "replace":
            if (
                isinstance(body.get("mapping_queue"), list)
                or isinstance(body.get("book_provider_mappings"), list)
                or isinstance(body.get("target_provider_links"), list)
            ):
                m_res = await db.import_mapping_backup(q_items, b_maps, mode=mode, target_links=t_links)
                restored["mapping_queue"] = m_res["mapping_queue"]
                restored["book_provider_mappings"] = m_res["book_provider_mappings"]
                restored["target_provider_links"] = m_res.get("target_provider_links", 0)

        logger.info(f"Admin '{user.username}' restored backup (mode={mode}): {restored}")
        return {
            "success": True,
            "mode": mode,
            "restored": restored,
            "message": f"Backup restored ({mode}): {restored['metadata_rules']} rule(s), {restored['mapping_queue']} queue item(s), {restored['book_provider_mappings']} book mapping(s).",
        }

    @router.get("/admin/api/backup/mappings/status")
    async def get_mappings_backup_status_endpoint(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        from app.services.metadata_mapping import get_mappings_backup_status
        return get_mappings_backup_status()

    @router.post("/admin/api/backup/mappings/save")
    async def save_mappings_backup_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        from app.services.metadata_mapping import get_mappings_backup_status, save_mappings_file
        info = await save_mappings_file(db)
        logger.info(f"Admin '{user.username}' saved mappings backup to {info['path']}")
        return {
            "success": True,
            **info,
            "status": get_mappings_backup_status(),
            "message": f"Saved {info['mapping_queue']} queue item(s) and {info['book_provider_mappings']} book mapping(s) to {info['path']}.",
        }

    @router.post("/admin/api/backup/mappings/restore")
    async def restore_mappings_backup_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        mode = "merge"
        try:
            body = await request.json()
            if isinstance(body, dict) and body.get("mode"):
                mode = str(body["mode"]).strip().lower()
        except Exception:
            pass
        from app.services.metadata_mapping import get_mappings_backup_status, restore_mappings_file
        try:
            res = await restore_mappings_file(db, mode=mode)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        restored = res["restored"]
        logger.info(f"Admin '{user.username}' restored mappings from {res['path']} (mode={mode}): {restored}")
        return {
            "success": True,
            **res,
            "status": get_mappings_backup_status(),
            "message": f"Restored {restored['mapping_queue']} queue item(s) and {restored['book_provider_mappings']} book mapping(s) ({mode}).",
        }

    return router
