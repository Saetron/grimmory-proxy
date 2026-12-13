import logging
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from app.config import settings
from app.database import Database
from app.routers.admin_webui import require_admin_session, templates
from app.services.auth import AuthService
from app.services.metadata_rules import MetadataRuleService, validate_rule_payload

logger = logging.getLogger("grimmory_proxy.admin_metadata")


class MetadataConfigRequest(BaseModel):
    metadata_rules_enabled: Optional[bool] = None
    metadata_rules_writeback_enabled: Optional[bool] = None
    metadata_rules_interval_minutes: Optional[int] = None


class MetadataRuleReorderRequest(BaseModel):
    rule_ids: List[int]


class MetadataRuleApplyRequest(BaseModel):
    writeback: bool = False
    confirm_writeback: bool = False
    sync: bool = False


class MetadataRulePreviewRequest(BaseModel):
    limit: int = 50
    rules: Optional[List[Dict[str, Any]]] = None


def get_admin_metadata_router(
    db: Database,
    metadata_rule_service: MetadataRuleService,
) -> APIRouter:
    router = APIRouter(tags=["Admin Metadata"])

    @router.get("/metadata", response_class=HTMLResponse, include_in_schema=False)
    @router.get("/admin/metadata", response_class=HTMLResponse, include_in_schema=False)
    async def metadata_page(request: Request) -> Response:
        user = await AuthService.get_current_user_optional(request)
        if not user or not user.is_admin:
            return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

        try:
            summary = await db.get_taxonomy_summary()
        except Exception as exc:
            logger.warning(f"Error loading taxonomy summary: {exc}")
            summary = {
                "authors_count": 0,
                "tags_count": 0,
                "genres_count": 0,
                "moods_count": 0,
                "publishers_count": 0,
                "rated_series_count": 0,
                "rated_books_count": 0,
                "rules_total": 0,
                "rules_enabled": 0,
            }

        try:
            rules = await db.get_metadata_rules(enabled_only=False)
        except Exception:
            rules = []

        try:
            libraries = await db.get_libraries()
        except Exception:
            libraries = []

        return templates.TemplateResponse(
            request=request,
            name="metadata.html",
            context={
                "user": user,
                "active_page": "metadata",
                "libraries": libraries,
                "summary": summary,
                "rules": rules,
                "job_status": metadata_rule_service.get_status(),
                "metadata_rules_enabled": settings.metadata_rules_enabled,
                "metadata_rules_writeback_enabled": settings.metadata_rules_writeback_enabled,
                "metadata_rules_interval_minutes": settings.metadata_rules_interval_minutes,
                "app_version": settings.app_version,
                "grimmory_url": settings.grimmory_url,
                "grimmory_public_url": settings.public_grimmory_url,
            },
        )

    @router.get("/admin/api/metadata/summary")
    async def get_metadata_summary(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        summary = await db.get_taxonomy_summary()
        return {
            "summary": summary,
            "config": {
                "metadata_rules_enabled": settings.metadata_rules_enabled,
                "metadata_rules_writeback_enabled": settings.metadata_rules_writeback_enabled,
                "metadata_rules_interval_minutes": settings.metadata_rules_interval_minutes,
            },
            "job_status": metadata_rule_service.get_status(),
        }

    @router.post("/admin/api/metadata/config")
    async def update_metadata_config(
        request: Request,
        payload: MetadataConfigRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        updates: Dict[str, Any] = {}
        if payload.metadata_rules_enabled is not None:
            updates["metadata_rules_enabled"] = payload.metadata_rules_enabled
        if payload.metadata_rules_writeback_enabled is not None:
            updates["metadata_rules_writeback_enabled"] = payload.metadata_rules_writeback_enabled
        if payload.metadata_rules_interval_minutes is not None:
            if payload.metadata_rules_interval_minutes < 0:
                raise HTTPException(
                    status_code=400,
                    detail="metadata_rules_interval_minutes must be >= 0",
                )
            updates["metadata_rules_interval_minutes"] = int(payload.metadata_rules_interval_minutes)
        if updates:
            settings.save_config_file(updates)
            if "metadata_rules_interval_minutes" in updates:
                metadata_rule_service.notify_schedule_changed()
            logger.info(f"Admin '{user.username}' updated metadata rules config: {updates}")
        return {
            "success": True,
            "config": {
                "metadata_rules_enabled": settings.metadata_rules_enabled,
                "metadata_rules_writeback_enabled": settings.metadata_rules_writeback_enabled,
                "metadata_rules_interval_minutes": settings.metadata_rules_interval_minutes,
            },
            "job_status": metadata_rule_service.get_status(),
        }

    @router.get("/admin/api/metadata/taxonomy")
    async def get_taxonomy_items(
        request: Request,
        kind: str = Query("tag"),
        library_id: Optional[int] = Query(None),
        search: Optional[str] = Query(None),
        sort: str = Query("count_desc"),
        page: int = Query(0, ge=0),
        size: int = Query(50, ge=1, le=200),
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        if kind not in ("author", "tag", "genre", "mood", "publisher"):
            raise HTTPException(status_code=400, detail="kind must be one of: author, tag, genre, mood, publisher")
        if sort not in ("count_desc", "name_asc"):
            sort = "count_desc"
        items, total = await db.get_taxonomy_items(
            kind=kind,
            library_id=library_id,
            search=search,
            sort=sort,
            offset=page * size,
            limit=size,
        )
        return {
            "kind": kind,
            "items": items,
            "total": total,
            "page": page,
            "size": size,
        }

    @router.get("/admin/api/metadata/rules")
    async def list_metadata_rules(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        rules = await db.get_metadata_rules(enabled_only=False)
        return {"rules": rules}

    @router.post("/admin/api/metadata/rules", status_code=status.HTTP_201_CREATED)
    async def create_metadata_rule(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON object required")
        try:
            cleaned = validate_rule_payload(body, partial=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        rule = await db.create_metadata_rule(cleaned)
        logger.info(f"Admin '{user.username}' created metadata rule #{rule['id']} ({rule['action']})")
        return {"rule": rule}

    @router.put("/admin/api/metadata/rules/{rule_id}")
    async def update_metadata_rule(rule_id: int, request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        existing = await db.get_metadata_rule(rule_id)
        if not existing:
            raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON object required")

        merged = dict(existing)
        merged.update(body)
        try:
            cleaned = validate_rule_payload(merged, partial=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        updated = await db.update_metadata_rule(rule_id, cleaned)
        logger.info(f"Admin '{user.username}' updated metadata rule #{rule_id}")
        return {"rule": updated}

    @router.delete("/admin/api/metadata/rules/{rule_id}")
    async def delete_metadata_rule(rule_id: int, request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        deleted = await db.delete_metadata_rule(rule_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
        logger.info(f"Admin '{user.username}' deleted metadata rule #{rule_id}")
        return {"success": True, "deleted_id": rule_id}

    @router.post("/admin/api/metadata/rules/reorder")
    async def reorder_metadata_rules(
        request: Request,
        payload: MetadataRuleReorderRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        rules = await db.reorder_metadata_rules(payload.rule_ids)
        logger.info(f"Admin '{user.username}' reordered metadata rules: {payload.rule_ids}")
        return {"rules": rules}

    @router.post("/admin/api/metadata/rules/preview")
    async def preview_metadata_rules(
        request: Request,
        payload: Optional[MetadataRulePreviewRequest] = None,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        limit = min(100, max(1, payload.limit if payload else 50))
        rules_override = None
        if payload and payload.rules is not None:
            validated: List[Dict[str, Any]] = []
            for idx, r in enumerate(payload.rules):
                try:
                    vr = validate_rule_payload(r, partial=False)
                    vr["id"] = r.get("id", idx + 1)
                    validated.append(vr)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=f"Rule {idx + 1}: {exc}") from exc
            rules_override = validated

        return await metadata_rule_service.preview_rules(
            rules_override=rules_override,
            limit_samples=limit,
        )

    @router.post("/admin/api/metadata/rules/apply")
    async def apply_metadata_rules(
        request: Request,
        payload: Optional[MetadataRuleApplyRequest] = None,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        writeback = bool(payload.writeback) if payload else False
        confirm_writeback = bool(payload.confirm_writeback) if payload else False
        run_sync = bool(payload.sync) if payload else False

        if writeback and not settings.metadata_rules_writeback_enabled and not confirm_writeback:
            raise HTTPException(
                status_code=400,
                detail="Grimmory writeback is disabled (proxy-side only mode). Enable writeback or pass confirm_writeback=true.",
            )

        token = None
        if writeback:
            token = user.token
            if not token or (settings.sync_username and user.username == settings.sync_username):
                token = None

        if run_sync:
            return await metadata_rule_service.apply_all_rules(writeback=writeback, token=token)
        return metadata_rule_service.start_apply_job(writeback=writeback, token=token)

    @router.get("/admin/api/metadata/status")
    async def get_metadata_job_status(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        return metadata_rule_service.get_status()

    return router
