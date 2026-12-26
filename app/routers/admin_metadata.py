import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from app.config import settings
from app.database import Database
from app.routers.admin_webui import require_admin_session, templates
from app.services.auth import AuthService
from app.services.metadata_rules import (
    MetadataRuleService,
    export_portable_rules,
    find_taxonomy_duplicates,
    save_rules_file,
    sort_rules_by_strategy,
    validate_rule_payload,
)

logger = logging.getLogger("grimmory_proxy.admin_metadata")


class MetadataConfigRequest(BaseModel):
    metadata_rules_enabled: Optional[bool] = None
    metadata_rules_writeback_enabled: Optional[bool] = None
    metadata_rules_interval_minutes: Optional[int] = None
    metadata_taxonomy_case_modes: Optional[Dict[str, str]] = None
    metadata_merge_case_duplicates: Optional[bool] = None
    metadata_clear_isbn10: Optional[bool] = None


class ClearIsbn10Request(BaseModel):
    writeback: bool = True
    library_id: Optional[int] = None
    dry_run: bool = False


class MetadataRuleReorderRequest(BaseModel):
    rule_ids: List[int]


class MetadataRuleApplyRequest(BaseModel):
    writeback: bool = False
    confirm_writeback: bool = False
    sync: bool = False


class MetadataRulePreviewRequest(BaseModel):
    limit: int = 50
    rules: Optional[List[Dict[str, Any]]] = None


class MetadataRuleImportRequest(BaseModel):
    rules: List[Dict[str, Any]]
    mode: Literal["append", "replace"] = "append"


class MetadataRuleAutoSortRequest(BaseModel):
    strategy: Literal["cleanup_first", "enrich_first"] = "cleanup_first"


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
                "languages_count": 0,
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
                "meta_config": {
                    "metadata_rules_enabled": settings.metadata_rules_enabled,
                    "metadata_rules_writeback_enabled": settings.metadata_rules_writeback_enabled,
                    "metadata_rules_interval_minutes": settings.metadata_rules_interval_minutes,
                    "metadata_taxonomy_case_modes": settings.metadata_taxonomy_case_modes,
                    "metadata_merge_case_duplicates": settings.metadata_merge_case_duplicates,
                    "metadata_clear_isbn10": settings.metadata_clear_isbn10,
                },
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
                "metadata_taxonomy_case_modes": settings.metadata_taxonomy_case_modes,
                "metadata_merge_case_duplicates": settings.metadata_merge_case_duplicates,
                "metadata_clear_isbn10": settings.metadata_clear_isbn10,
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
        if payload.metadata_taxonomy_case_modes is not None:
            updates["metadata_taxonomy_case_modes"] = payload.metadata_taxonomy_case_modes
        if payload.metadata_merge_case_duplicates is not None:
            updates["metadata_merge_case_duplicates"] = bool(payload.metadata_merge_case_duplicates)
        if payload.metadata_clear_isbn10 is not None:
            updates["metadata_clear_isbn10"] = bool(payload.metadata_clear_isbn10)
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
                "metadata_taxonomy_case_modes": settings.metadata_taxonomy_case_modes,
                "metadata_merge_case_duplicates": settings.metadata_merge_case_duplicates,
                "metadata_clear_isbn10": settings.metadata_clear_isbn10,
            },
            "job_status": metadata_rule_service.get_status(),
        }

    @router.post("/admin/api/metadata/clear-isbn10")
    async def clear_isbn10_endpoint(
        request: Request,
        payload: Optional[ClearIsbn10Request] = None,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        req = payload or ClearIsbn10Request()
        token = None
        if req.writeback and not req.dry_run:
            token = user.token
            if not token or (settings.sync_username and user.username == settings.sync_username):
                token = None
        res = await metadata_rule_service.clear_isbn10_books(
            writeback=bool(req.writeback),
            library_id=req.library_id,
            dry_run=bool(req.dry_run),
            token=token,
        )
        if not req.dry_run:
            logger.info(
                f"Admin '{user.username}' cleared ISBN-10 on {res['cleared_books']} book(s) "
                f"(writeback={req.writeback}, written={res['written_back_books']}, errors={res['error_count']})"
            )
        return res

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
        if kind not in ("author", "tag", "genre", "mood", "publisher", "language"):
            raise HTTPException(status_code=400, detail="kind must be one of: author, tag, genre, mood, publisher, language")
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

    @router.get("/admin/api/metadata/duplicates")
    async def get_taxonomy_duplicates(
        request: Request,
        kind: str = Query("tag"),
        library_id: Optional[int] = Query(None),
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        if kind not in ("author", "tag", "genre", "mood", "publisher", "language"):
            raise HTTPException(status_code=400, detail="kind must be one of: author, tag, genre, mood, publisher, language")
        items = await db.get_all_taxonomy_counts(kind=kind, library_id=library_id)
        groups = find_taxonomy_duplicates(items, kind=kind)
        return {
            "kind": kind,
            "library_id": library_id,
            "total_groups": len(groups),
            "groups": groups,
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
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after create: {exc}")
        logger.info(f"Admin '{user.username}' created metadata rule #{rule['id']} ({rule['action']})")
        return {"rule": rule}

    @router.get("/admin/api/metadata/rules/export")
    async def export_metadata_rules(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        rules = await db.get_metadata_rules(enabled_only=False)
        return {
            "version": settings.app_version,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "rules": export_portable_rules(rules),
        }

    @router.post("/admin/api/metadata/rules/import")
    async def import_metadata_rules(
        request: Request,
        payload: MetadataRuleImportRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        validated_rules: List[Dict[str, Any]] = []
        for idx, raw_rule in enumerate(payload.rules):
            if not isinstance(raw_rule, dict):
                raise HTTPException(status_code=400, detail=f"Rule {idx + 1}: JSON object required")
            try:
                validated_rules.append(validate_rule_payload(raw_rule, partial=False))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Rule {idx + 1}: {exc}") from exc

        all_rules = await db.replace_or_append_metadata_rules(validated_rules, mode=payload.mode)
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after import: {exc}")
        logger.info(
            f"Admin '{user.username}' imported {len(validated_rules)} metadata rule(s) (mode={payload.mode})"
        )
        return {
            "imported_count": len(validated_rules),
            "mode": payload.mode,
            "rules": all_rules,
        }

    @router.post("/admin/api/metadata/rules/auto-sort")
    async def auto_sort_metadata_rules(
        request: Request,
        payload: MetadataRuleAutoSortRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        rules = await db.get_metadata_rules(enabled_only=False)
        sorted_rules = sort_rules_by_strategy(rules, strategy=payload.strategy)
        updated_rules = await db.reorder_metadata_rules([int(r["id"]) for r in sorted_rules])
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after auto-sort: {exc}")
        logger.info(f"Admin '{user.username}' auto-sorted metadata rules (strategy={payload.strategy})")
        return {
            "strategy": payload.strategy,
            "rules": updated_rules,
        }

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
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after update: {exc}")
        logger.info(f"Admin '{user.username}' updated metadata rule #{rule_id}")
        return {"rule": updated}

    @router.delete("/admin/api/metadata/rules/{rule_id}")
    async def delete_metadata_rule(rule_id: int, request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        deleted = await db.delete_metadata_rule(rule_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after delete: {exc}")
        logger.info(f"Admin '{user.username}' deleted metadata rule #{rule_id}")
        return {"success": True, "deleted_id": rule_id}

    @router.post("/admin/api/metadata/rules/reorder")
    async def reorder_metadata_rules(
        request: Request,
        payload: MetadataRuleReorderRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        rules = await db.reorder_metadata_rules(payload.rule_ids)
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after reorder: {exc}")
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
