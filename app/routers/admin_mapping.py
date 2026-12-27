"""Admin WebUI & JSON API router for Metadata Mapping Queue & Provider Management."""

import json
import logging
from typing import Any, Dict, List, Literal, Optional
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.config import settings
from app.database import Database
from app.routers.admin_webui import require_admin_session, templates
from app.services.auth import AuthService
from app.services.metadata_mapping import MAPPING_FIELDS, MetadataMappingService
from app.services.metadata_providers.registry import (
    get_default_provider_names,
    get_provider_descriptors,
    get_provider_domain_hints,
    get_provider_labels,
    get_provider_names,
)

logger = logging.getLogger("grimmory-proxy.admin_mapping")


class MangaBakaDownloadRequest(BaseModel):
    force: bool = False


class BookWalkerDownloadRequest(BaseModel):
    force: bool = False


class CatalogManualSearchRequest(BaseModel):
    target_type: Literal["book", "series"] = "book"
    query: str
    volume_number: Optional[float] = None
    library_id: Optional[int] = None
    library_name: Optional[str] = None
    genres: Optional[List[str]] = None
    media_type: Optional[str] = None
    providers: Optional[List[str]] = None
    limit: int = Field(default=15, ge=1, le=30)


class EnqueueMappingRequest(BaseModel):
    target_type: Literal["series", "book"] = "series"
    library_id: Optional[int] = None
    target_ids: Optional[List[str]] = None
    missing_only: bool = True
    providers: Optional[List[str]] = None
    include_rejected: bool = False
    auto_start: bool = True


class ManualSearchRequest(BaseModel):
    query: str = ""
    providers: Optional[List[str]] = None


class SelectCandidateRequest(BaseModel):
    candidate_index: int = Field(ge=0)


class ApproveMappingRequest(BaseModel):
    merge_mode: Literal["fill_missing", "merge", "overwrite"] = "fill_missing"
    selected_fields: Optional[List[str]] = None
    field_modes: Optional[Dict[str, str]] = None
    apply_rules: bool = True
    writeback: bool = True
    background: bool = False


class ClearQueueRequest(BaseModel):
    status: Optional[str] = None


class ReapplyQueueRequest(BaseModel):
    status: Optional[str] = None
    merge_mode: Optional[Literal["fill_missing", "merge", "overwrite"]] = None
    field_modes: Optional[Dict[str, str]] = None
    apply_rules: Optional[bool] = None
    writeback: Optional[bool] = None


class ManualMatchRequest(BaseModel):
    target_type: Literal["book", "series"] = "book"
    target_id: str
    url: str
    auto_apply: Optional[bool] = None


class MappingPreferencesRequest(BaseModel):
    mapping_auto_apply_manual_url: Optional[bool] = None
    mapping_auto_link_weblinks: Optional[Dict[str, bool]] = None
    mapping_auto_link_koakuma_weblink: Optional[bool] = None
    mapping_auto_link_nhentai_weblink: Optional[bool] = None
    mapping_auto_crossmatch_bookwalker_mangabaka: Optional[bool] = None
    mapping_auto_apply_bookwalker_mangabaka_url: Optional[bool] = None
    mapping_writeback_enabled: Optional[bool] = None
    mapping_apply_rules: Optional[bool] = None
    mapping_field_modes: Optional[Dict[str, str]] = None
    mapping_library_providers: Optional[Dict[str, List[str]]] = None
    mapping_provider_priority: Optional[List[str]] = None
    mapping_field_provider_priority: Optional[Dict[str, List[str]]] = None
    mapping_provider_field_modes: Optional[Dict[str, Dict[str, str]]] = None
    mangabaka_update_interval_hours: Optional[int] = None
    bookwalker_update_interval_hours: Optional[int] = None


class ScanWeblinksRequest(BaseModel):
    provider: Optional[str] = None


class TestProviderUrlRequest(BaseModel):
    url: str
    target_type: Literal["series", "book"] = "book"


class ScanIsbnRequest(BaseModel):
    providers: Optional[List[str]] = None
    library_id: Optional[int] = None
    limit: int = 200


class ManualBulkActionRequest(BaseModel):
    action: Literal["reapply", "unlink", "queue"]
    items: List[Dict[str, str]] = Field(default_factory=list)
    provider: Optional[str] = None
    providers: Optional[List[str]] = None
    writeback: Optional[bool] = None


class UnlinkProviderRequest(BaseModel):
    target_type: Literal["series", "book"]
    target_id: str
    provider: str


class ReapplyTargetLinksRequest(BaseModel):
    target_type: Literal["series", "book"]
    target_id: str
    merge_mode: Literal["fill_missing", "merge", "overwrite"] = "fill_missing"
    field_modes: Optional[Dict[str, str]] = None
    apply_rules: bool = True
    writeback: bool = True


class DismissMissingBookRequest(BaseModel):
    dismissed: bool = True


class MissingBooksBulkDismissRequest(BaseModel):
    ids: List[int] = Field(default_factory=list)
    dismissed: bool = True


class BookWalkerSeriesEntryMapping(BaseModel):
    book_id: int
    url: Optional[str] = None
    use_series_fallback: bool = False


class BookWalkerSeriesApplyRequest(BaseModel):
    mappings: List[BookWalkerSeriesEntryMapping]
    merge_mode: Literal["fill_missing", "merge", "overwrite"] = "fill_missing"
    selected_fields: Optional[List[str]] = None
    field_modes: Optional[Dict[str, str]] = None
    apply_rules: bool = True
    writeback: bool = True
    background: bool = False


def get_admin_mapping_router(
    db: Database,
    mapping_service: MetadataMappingService,
) -> APIRouter:
    router = APIRouter(tags=["Admin Metadata Mapping"])

    @router.get("/mapping", response_class=HTMLResponse, include_in_schema=False)
    @router.get("/admin/mapping", response_class=HTMLResponse, include_in_schema=False)
    async def mapping_page(request: Request) -> Response:
        user = await AuthService.get_current_user_optional(request)
        if not user:
            return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)

        try:
            libraries = await db.get_libraries()
        except Exception:
            libraries = []

        try:
            counts = await db.get_mapping_queue_counts()
        except Exception:
            counts = {}

        try:
            missing_count = await db.get_missing_series_books_count()
        except Exception:
            missing_count = 0

        try:
            lang_rows = await db.get_all_taxonomy_counts(kind="language")
            seen_langs = {}
            for r in lang_rows:
                name = str(r.get("name") or "").strip()
                if name and name.lower() not in seen_langs:
                    seen_langs[name.lower()] = name
            languages = sorted(seen_langs.values(), key=str.lower)
        except Exception:
            languages = []

        try:
            pub_rows = await db.get_all_taxonomy_counts(kind="publisher")
            seen_pubs = {}
            for r in pub_rows:
                name = str(r.get("name") or "").strip()
                if name and name.lower() not in seen_pubs:
                    seen_pubs[name.lower()] = name
            publishers = sorted(seen_pubs.values(), key=str.lower)
        except Exception:
            publishers = []

        return templates.TemplateResponse(
            request=request,
            name="mapping.html",
            context={
                "user": user,
                "active_page": "mapping",
                "app_version": settings.app_version,
                "libraries": libraries,
                "languages": languages,
                "publishers": publishers,
                "counts": counts,
                "missing_count": missing_count,
                "mangabaka_status": mapping_service.get_mangabaka_status(),
                "bookwalker_status": mapping_service.get_bookwalker_status(),
                "koakuma_status": mapping_service.get_koakuma_status(),
                "nhentai_status": mapping_service.get_nhentai_status(),
                "googlebooks_status": mapping_service.get_googlebooks_status(),
                "amazon_status": mapping_service.get_amazon_status(),
                "provider_health": mapping_service.get_provider_health_summary(),
                "worker_status": mapping_service.get_worker_status(),
                "apply_status": mapping_service.get_apply_status(),
                "all_providers": list(get_provider_names()),
                "default_providers": list(get_default_provider_names()),
                "provider_labels": get_provider_labels(),
                "provider_descriptors": get_provider_descriptors(),
                "mapping_fields": list(MAPPING_FIELDS),
                "mapping_preferences": mapping_service.get_mapping_preferences(),
            },
        )

    @router.get("/admin/api/mapping/status")
    async def get_mapping_status(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        counts = await db.get_mapping_queue_counts()
        missing_count = await db.get_missing_series_books_count()
        return {
            "counts": counts,
            "missing_count": missing_count,
            "mangabaka_status": mapping_service.get_mangabaka_status(),
            "bookwalker_status": mapping_service.get_bookwalker_status(),
            "koakuma_status": mapping_service.get_koakuma_status(),
            "nhentai_status": mapping_service.get_nhentai_status(),
            "googlebooks_status": mapping_service.get_googlebooks_status(),
            "amazon_status": mapping_service.get_amazon_status(),
            "provider_health": mapping_service.get_provider_health_summary(),
            "worker_status": mapping_service.get_worker_status(),
            "apply_status": mapping_service.get_apply_status(),
            "all_providers": list(get_provider_names()),
            "default_providers": list(get_default_provider_names()),
            "provider_labels": get_provider_labels(),
            "provider_descriptors": get_provider_descriptors(),
            "mapping_fields": list(MAPPING_FIELDS),
            "mapping_preferences": mapping_service.get_mapping_preferences(),
        }

    @router.post("/admin/api/mapping/preferences")
    async def update_mapping_preferences(
        request: Request,
        body: MappingPreferencesRequest,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        updates: Dict[str, Any] = {}
        if body.mapping_auto_apply_manual_url is not None:
            updates["mapping_auto_apply_manual_url"] = body.mapping_auto_apply_manual_url
        if body.mapping_auto_link_weblinks is not None:
            updates["mapping_auto_link_weblinks"] = body.mapping_auto_link_weblinks
        if body.mapping_auto_link_koakuma_weblink is not None:
            updates["mapping_auto_link_koakuma_weblink"] = body.mapping_auto_link_koakuma_weblink
        if body.mapping_auto_link_nhentai_weblink is not None:
            updates["mapping_auto_link_nhentai_weblink"] = body.mapping_auto_link_nhentai_weblink
        if body.mapping_auto_crossmatch_bookwalker_mangabaka is not None:
            updates["mapping_auto_crossmatch_bookwalker_mangabaka"] = body.mapping_auto_crossmatch_bookwalker_mangabaka
        if body.mapping_auto_apply_bookwalker_mangabaka_url is not None:
            updates["mapping_auto_apply_bookwalker_mangabaka_url"] = body.mapping_auto_apply_bookwalker_mangabaka_url
        if body.mapping_writeback_enabled is not None:
            updates["mapping_writeback_enabled"] = body.mapping_writeback_enabled
        if body.mapping_apply_rules is not None:
            updates["mapping_apply_rules"] = body.mapping_apply_rules
        if body.mapping_field_modes is not None:
            updates["mapping_field_modes"] = body.mapping_field_modes
        if body.mapping_provider_field_modes is not None:
            updates["mapping_provider_field_modes"] = body.mapping_provider_field_modes
        if body.mapping_library_providers is not None:
            updates["mapping_library_providers"] = body.mapping_library_providers
        if body.mapping_provider_priority is not None:
            updates["mapping_provider_priority"] = body.mapping_provider_priority
        if body.mapping_field_provider_priority is not None:
            updates["mapping_field_provider_priority"] = body.mapping_field_provider_priority
        if body.mangabaka_update_interval_hours is not None:
            if body.mangabaka_update_interval_hours < 0:
                raise HTTPException(status_code=400, detail="mangabaka_update_interval_hours must be >= 0")
            updates["mangabaka_update_interval_hours"] = int(body.mangabaka_update_interval_hours)
        if body.bookwalker_update_interval_hours is not None:
            if body.bookwalker_update_interval_hours < 0:
                raise HTTPException(status_code=400, detail="bookwalker_update_interval_hours must be >= 0")
            updates["bookwalker_update_interval_hours"] = int(body.bookwalker_update_interval_hours)
        if updates:
            settings.save_config_file(updates)
            if "mangabaka_update_interval_hours" in updates or "bookwalker_update_interval_hours" in updates:
                mapping_service.notify_db_schedule_changed()
        return {
            "success": True,
            "mapping_preferences": mapping_service.get_mapping_preferences(),
            "mangabaka_status": mapping_service.get_mangabaka_status(),
            "bookwalker_status": mapping_service.get_bookwalker_status(),
        }

    @router.post("/admin/api/mapping/mangabaka/download")
    async def download_mangabaka_dump(
        request: Request,
        body: Optional[MangaBakaDownloadRequest] = None,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        force = body.force if body else False
        result = mapping_service.mangabaka_manager.start_download(force=force)
        return {
            **result,
            "mangabaka_status": mapping_service.get_mangabaka_status(),
        }

    @router.post("/admin/api/mapping/bookwalker/download")
    async def download_bookwalker_dump(
        request: Request,
        body: Optional[BookWalkerDownloadRequest] = None,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        force = body.force if body else False
        result = mapping_service.bookwalker_manager.start_download(force=force)
        return {
            **result,
            "bookwalker_status": mapping_service.get_bookwalker_status(),
        }

    @router.post("/admin/api/mapping/enqueue")
    async def enqueue_mapping_items(
        request: Request,
        body: EnqueueMappingRequest,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        try:
            res = await mapping_service.enqueue_from_catalog(
                target_type=body.target_type,
                library_id=body.library_id,
                target_ids=body.target_ids,
                missing_only=body.missing_only,
                providers=body.providers,
                include_rejected=body.include_rejected,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        counts = await db.get_mapping_queue_counts()
        worker_result = None
        if body.auto_start and (res.get("queued", 0) > 0 or counts.get("pending_fetch", 0) > 0):
            worker_result = mapping_service.start_worker()

        return {
            **res,
            "counts": counts,
            "worker": worker_result or mapping_service.get_worker_status(),
        }

    @router.post("/admin/api/mapping/worker/start")
    async def start_mapping_worker(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        return mapping_service.start_worker()

    @router.post("/admin/api/mapping/worker/stop")
    async def stop_mapping_worker(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        return mapping_service.stop_worker()

    @router.get("/admin/api/mapping/queue")
    async def list_mapping_queue(
        request: Request,
        status_filter: Optional[str] = Query(default=None, alias="status"),
        target_type: Optional[str] = Query(default=None),
        library_id: Optional[int] = Query(default=None),
        provider: Optional[str] = Query(default=None),
        page: int = Query(default=0, ge=0),
        size: int = Query(default=50, ge=1, le=200),
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        items, total = await db.get_mapping_queue(
            status=status_filter or None,
            target_type=target_type or None,
            library_id=library_id,
            provider=(provider or "").strip().lower() or None,
            limit=size,
            offset=page * size,
        )
        counts = await db.get_mapping_queue_counts()
        return {
            "items": items,
            "total": total,
            "page": page,
            "size": size,
            "counts": counts,
        }

    @router.get("/admin/api/mapping/queue/{queue_id}/preview")
    async def preview_mapping_item(
        queue_id: int,
        request: Request,
        merge_mode: Literal["fill_missing", "merge", "overwrite"] = Query(default="fill_missing"),
        fields: Optional[str] = Query(default=None),
        field_modes: Optional[str] = Query(default=None),
        apply_rules: bool = Query(default=True),
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        selected_fields = [f.strip() for f in fields.split(",") if f.strip()] if fields is not None and fields.strip() else None
        if fields is not None and not fields.strip():
            selected_fields = []
        parsed_modes: Optional[Dict[str, str]] = None
        if field_modes:
            try:
                loaded = json.loads(field_modes)
                if isinstance(loaded, dict):
                    parsed_modes = {str(k): str(v) for k, v in loaded.items()}
            except Exception as exc:
                raise HTTPException(status_code=400, detail="Invalid field_modes JSON") from exc
        try:
            preview = await mapping_service.preview_approval(
                queue_id,
                merge_mode=merge_mode,
                selected_fields=selected_fields,
                field_modes=parsed_modes,
                apply_rules=apply_rules,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if preview is None:
            raise HTTPException(status_code=404, detail="Mapping queue item not found")
        return preview

    @router.post("/admin/api/mapping/queue/{queue_id}/search")
    async def search_mapping_item(
        queue_id: int,
        request: Request,
        body: ManualSearchRequest,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        try:
            item = await mapping_service.fetch_item(
                queue_id,
                custom_query=body.query,
                providers=body.providers,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="Mapping queue item not found")
        counts = await db.get_mapping_queue_counts()
        return {"item": item, "counts": counts}

    @router.post("/admin/api/mapping/queue/{queue_id}/select")
    async def select_mapping_candidate(
        queue_id: int,
        request: Request,
        body: SelectCandidateRequest,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        try:
            item = await mapping_service.select_candidate(queue_id, body.candidate_index)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="Mapping queue item not found")
        counts = await db.get_mapping_queue_counts()
        return {"item": item, "counts": counts}

    @router.post("/admin/api/mapping/queue/{queue_id}/approve")
    async def approve_mapping_item(
        queue_id: int,
        request: Request,
        body: Optional[ApproveMappingRequest] = None,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        req = body or ApproveMappingRequest()
        try:
            if req.background:
                result = await mapping_service.enqueue_apply_job(
                    queue_id=queue_id,
                    kind="approve",
                    params={
                        "merge_mode": req.merge_mode,
                        "selected_fields": req.selected_fields,
                        "field_modes": req.field_modes,
                        "apply_rules": req.apply_rules,
                        "writeback": req.writeback,
                    },
                )
            else:
                result = await mapping_service.approve_item(
                    queue_id,
                    merge_mode=req.merge_mode,
                    selected_fields=req.selected_fields,
                    field_modes=req.field_modes,
                    apply_rules=req.apply_rules,
                    writeback=req.writeback,
                    token=getattr(user, "token", None),
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="Mapping queue item not found")
        counts = await db.get_mapping_queue_counts()
        missing_count = await db.get_missing_series_books_count()
        return {**result, "counts": counts, "missing_count": missing_count}

    @router.post("/admin/api/mapping/queue/{queue_id}/reject")
    async def reject_mapping_item(queue_id: int, request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        res = await mapping_service.reject_queue_item(queue_id)
        if res is None:
            raise HTTPException(status_code=404, detail="Mapping queue item not found")
        counts = await db.get_mapping_queue_counts()
        return {**res, "counts": counts}

    @router.post("/admin/api/mapping/links/unlink")
    async def unlink_provider_link(
        request: Request,
        body: UnlinkProviderRequest,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        try:
            res = await mapping_service.unlink_provider(
                target_type=body.target_type,
                target_id=body.target_id,
                provider=body.provider,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        counts = await db.get_mapping_queue_counts()
        missing_count = await db.get_missing_series_books_count()
        return {**res, "counts": counts, "missing_count": missing_count}

    @router.post("/admin/api/mapping/links/reapply")
    async def reapply_provider_links(
        request: Request,
        body: ReapplyTargetLinksRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        try:
            res = await mapping_service.reapply_target_links(
                target_type=body.target_type,
                target_id=body.target_id,
                merge_mode=body.merge_mode,
                field_modes=body.field_modes,
                apply_rules=body.apply_rules,
                writeback=body.writeback,
                token=getattr(user, "token", None),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if res is None:
            raise HTTPException(status_code=404, detail="No linked providers with cached metadata found for target")
        return res

    @router.post("/admin/api/mapping/crossmatch-bookwalker-mangabaka")
    async def crossmatch_bookwalker_mangabaka_endpoint(request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        try:
            res = await mapping_service.crossmatch_all_bookwalker_to_mangabaka(
                token=getattr(user, "token", None),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        counts = await db.get_mapping_queue_counts()
        return {**res, "counts": counts}

    async def _run_weblink_scan_for_provider(prov_key: str) -> Dict[str, Any]:
        key = str(prov_key or "").strip().lower()
        prov_inst = mapping_service.providers.get(key)
        if prov_inst is None or not bool(getattr(prov_inst, "supports_weblink_autolink", False)):
            raise HTTPException(
                status_code=400,
                detail=f"Provider '{prov_key}' does not support ComicInfo Web Link auto-linking.",
            )
        is_ready, _reason, msg = prov_inst.check_weblink_ready()
        if not is_ready:
            raise HTTPException(status_code=400, detail=msg or f"Provider '{key}' is not ready for Web Link scanning.")
        res = await mapping_service.queue_provider_weblink_books(key, auto_start_worker=True, force=True)
        counts = await db.get_mapping_queue_counts()
        return {**res, "counts": counts, "worker_status": mapping_service.get_worker_status()}

    @router.post("/admin/api/mapping/scan-weblinks")
    async def scan_weblinks_endpoint(
        request: Request,
        body: Optional[ScanWeblinksRequest] = None,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        req_prov = str(body.provider).strip().lower() if body and body.provider else ""
        if req_prov:
            return await _run_weblink_scan_for_provider(req_prov)
        res = await mapping_service.queue_all_weblink_books(auto_start_worker=True, force=True)
        counts = await db.get_mapping_queue_counts()
        return {**res, "counts": counts, "worker_status": mapping_service.get_worker_status()}

    @router.post("/admin/api/mapping/scan-koakuma-weblinks")
    async def scan_koakuma_weblinks_endpoint(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        return await _run_weblink_scan_for_provider("koakuma")

    @router.post("/admin/api/mapping/scan-nhentai-weblinks")
    async def scan_nhentai_weblinks_endpoint(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        return await _run_weblink_scan_for_provider("nhentai")

    @router.post("/admin/api/mapping/test-url")
    async def test_provider_url_endpoint(
        request: Request,
        body: TestProviderUrlRequest,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        raw_url = str(body.url or "").strip()
        if not raw_url:
            raise HTTPException(status_code=400, detail="Please provide a provider URL.")
        matched_prov = None
        for prov in mapping_service.providers.values():
            if prov.supports_url(raw_url):
                matched_prov = prov
                break
        if matched_prov is None:
            hints = ", ".join(get_provider_domain_hints())
            raise HTTPException(status_code=400, detail=f"URL is not from a supported provider ({hints}).")
        try:
            cand = await matched_prov.fetch_by_url(raw_url, target_type=body.target_type)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"{matched_prov.label}: {exc}") from exc
        if cand is None:
            return {
                "matched": False,
                "provider": matched_prov.name,
                "provider_label": matched_prov.label or matched_prov.name,
                "candidate": None,
                "is_series_volume_mapping": False,
            }
        extra = cand.extra if isinstance(cand.extra, dict) else {}
        is_svm = bool(
            matched_prov.is_series_volume_mapping_url(cand.url or raw_url)
            or (matched_prov.supports_series_volume_mapping and bool(extra.get("is_series_page")))
        )
        return {
            "matched": True,
            "provider": matched_prov.name,
            "provider_label": matched_prov.label or matched_prov.name,
            "candidate": cand.to_dict(),
            "is_series_volume_mapping": is_svm,
        }

    @router.post("/admin/api/mapping/scan-isbn")
    async def scan_isbn_endpoint(
        request: Request,
        body: Optional[ScanIsbnRequest] = None,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        req = body or ScanIsbnRequest()
        res = await mapping_service.queue_isbn_books(
            providers=req.providers,
            library_id=req.library_id,
            auto_start_worker=True,
            limit=req.limit,
        )
        counts = await db.get_mapping_queue_counts()
        return {**res, "counts": counts, "worker_status": mapping_service.get_worker_status()}

    @router.post("/admin/api/mapping/manual/bulk-action")
    async def manual_bulk_action_endpoint(
        request: Request,
        body: ManualBulkActionRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        clean_items: List[Dict[str, str]] = []
        seen = set()
        for raw_it in body.items or []:
            ttype = str(raw_it.get("target_type") or "").strip().lower()
            tid = str(raw_it.get("target_id") or "").strip()
            if ttype not in ("series", "book") or not tid or (ttype, tid) in seen:
                continue
            seen.add((ttype, tid))
            clean_items.append({"target_type": ttype, "target_id": tid})
        if not clean_items:
            raise HTTPException(status_code=400, detail="No valid items selected.")

        prefs = mapping_service.get_mapping_preferences()
        eff_wb = bool(prefs["mapping_writeback_enabled"]) if body.writeback is None else bool(body.writeback)
        token = getattr(user, "token", None)

        if body.action == "unlink":
            prov_key = str(body.provider or "").strip().lower()
            if not prov_key:
                raise HTTPException(status_code=400, detail="provider is required for bulk unlink.")
            unlinked = 0
            skipped = 0
            errors: List[str] = []
            for it in clean_items:
                try:
                    res = await mapping_service.unlink_provider(
                        target_type=it["target_type"],  # type: ignore[arg-type]
                        target_id=it["target_id"],
                        provider=prov_key,
                    )
                    if res.get("removed_link") or res.get("removed_volumes") or res.get("removed_missing"):
                        unlinked += 1
                    else:
                        skipped += 1
                except Exception as exc:
                    logger.warning(
                        f"Bulk unlink failed for {it['target_type']}:{it['target_id']} (provider={prov_key}): {exc}"
                    )
                    errors.append(f"{it['target_type']}:{it['target_id']}: unlink failed")
            counts = await db.get_mapping_queue_counts()
            missing_count = await db.get_missing_series_books_count()
            return {
                "action": "unlink",
                "provider": prov_key,
                "processed": len(clean_items),
                "unlinked": unlinked,
                "skipped": skipped,
                "errors": errors,
                "counts": counts,
                "missing_count": missing_count,
            }

        if body.action == "reapply":
            updated = 0
            skipped = 0
            errors = []
            for it in clean_items:
                try:
                    res = await mapping_service.reapply_target_links(
                        target_type=it["target_type"],  # type: ignore[arg-type]
                        target_id=it["target_id"],
                        merge_mode="fill_missing",
                        field_modes=prefs["mapping_field_modes"],
                        apply_rules=bool(prefs["mapping_apply_rules"]),
                        writeback=eff_wb,
                        token=token,
                    )
                    if res is None:
                        skipped += 1
                    else:
                        updated += 1
                except Exception as exc:
                    logger.warning(
                        f"Bulk reapply failed for {it['target_type']}:{it['target_id']}: {exc}"
                    )
                    errors.append(f"{it['target_type']}:{it['target_id']}: reapply failed")
            counts = await db.get_mapping_queue_counts()
            missing_count = await db.get_missing_series_books_count()
            return {
                "action": "reapply",
                "processed": len(clean_items),
                "updated": updated,
                "skipped": skipped,
                "errors": errors,
                "counts": counts,
                "missing_count": missing_count,
            }

        # body.action == "queue"
        series_ids = [it["target_id"] for it in clean_items if it["target_type"] == "series"]
        book_ids = [it["target_id"] for it in clean_items if it["target_type"] == "book"]
        queued = 0
        skipped = 0
        if series_ids:
            rs = await mapping_service.enqueue_from_catalog(
                target_type="series",
                target_ids=series_ids,
                providers=body.providers,
                missing_only=False,
                include_rejected=True,
            )
            queued += int(rs.get("queued") or 0)
            skipped += int(rs.get("skipped") or 0)
        if book_ids:
            rb = await mapping_service.enqueue_from_catalog(
                target_type="book",
                target_ids=book_ids,
                providers=body.providers,
                missing_only=False,
                include_rejected=True,
            )
            queued += int(rb.get("queued") or 0)
            skipped += int(rb.get("skipped") or 0)
        counts = await db.get_mapping_queue_counts()
        missing_count = await db.get_missing_series_books_count()
        return {
            "action": "queue",
            "processed": len(clean_items),
            "queued": queued,
            "skipped": skipped,
            "errors": [],
            "counts": counts,
            "missing_count": missing_count,
        }

    @router.delete("/admin/api/mapping/queue/{queue_id}")
    async def delete_mapping_item(queue_id: int, request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        deleted = await db.delete_mapping_queue_item(queue_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Mapping queue item not found")
        counts = await db.get_mapping_queue_counts()
        return {"deleted": True, "counts": counts}

    @router.post("/admin/api/mapping/queue/clear")
    async def clear_mapping_queue(
        request: Request,
        body: Optional[ClearQueueRequest] = None,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        status_filter = body.status if body else None
        if status_filter in (None, "", "pending_fetch"):
            mapping_service.stop_worker()
        removed = await db.clear_mapping_queue(status=status_filter or None)
        counts = await db.get_mapping_queue_counts()
        return {"removed": removed, "counts": counts, "worker": mapping_service.get_worker_status()}

    @router.post("/admin/api/mapping/queue/reapply")
    async def reapply_mapping_queue(
        request: Request,
        body: Optional[ReapplyQueueRequest] = None,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        req = body or ReapplyQueueRequest()
        try:
            res = await mapping_service.reapply_queue(
                status=req.status or None,
                merge_mode=req.merge_mode,
                field_modes=req.field_modes,
                apply_rules=req.apply_rules,
                writeback=req.writeback,
                token=getattr(user, "token", None),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        counts = await db.get_mapping_queue_counts()
        return {**res, "counts": counts}

    @router.get("/admin/api/mapping/catalog")
    async def list_catalog_for_manual_match(
        request: Request,
        target_type: Literal["book", "series"] = Query(default="series"),
        library_id: Optional[int] = Query(default=None),
        language: Optional[str] = Query(default=None),
        publisher: Optional[str] = Query(default=None),
        search: Optional[str] = Query(default=None),
        missing_only: bool = Query(default=False),
        unmapped_only: bool = Query(default=False),
        page: int = Query(default=0, ge=0),
        size: int = Query(default=50, ge=1, le=200),
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        if target_type == "book":
            try:
                await mapping_service.backfill_bookwalker_book_mappings()
            except Exception as bf_err:
                logger.debug(f"BookWalker book mapping backfill skipped: {bf_err}")
        items, total = await db.get_catalog_for_manual_match(
            target_type=target_type,
            library_id=library_id,
            language=language or None,
            publisher=publisher or None,
            search=search,
            missing_only=missing_only,
            unmapped_only=unmapped_only,
            offset=page * size,
            limit=size,
        )
        rank_cache: Dict[Optional[int], Dict[str, int]] = {}
        for item in items:
            linked = item.get("linked_providers")
            if isinstance(linked, list) and len(linked) > 1:
                lid = item.get("library_id")
                rank = rank_cache.get(lid)
                if rank is None:
                    order = mapping_service.resolve_provider_order(lid)
                    rank = {p: i for i, p in enumerate(order)}
                    rank_cache[lid] = rank
                linked.sort(key=lambda lnk: (rank.get(str(lnk.get("provider") or "").lower(), 999), str(lnk.get("provider") or "").lower()))
        return {
            "items": items,
            "total": total,
            "page": page,
            "size": size,
            "has_more": (page + 1) * size < total,
        }

    @router.post("/admin/api/mapping/manual-search")
    async def manual_search_providers(
        request: Request,
        body: CatalogManualSearchRequest,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        try:
            return await mapping_service.search_providers_direct(
                query=body.query,
                target_type=body.target_type,
                volume_number=body.volume_number,
                providers=body.providers,
                library_id=body.library_id,
                library_name=body.library_name,
                genres=body.genres,
                media_type=body.media_type,
                limit=body.limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/admin/api/mapping/manual-match")
    async def manual_match_mapping_item(
        request: Request,
        body: ManualMatchRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        try:
            res = await mapping_service.manual_match_by_url(
                target_type=body.target_type,
                target_id=body.target_id,
                url=body.url,
                auto_apply=body.auto_apply,
                token=getattr(user, "token", None),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        counts = await db.get_mapping_queue_counts()
        missing_count = await db.get_missing_series_books_count()
        return {**res, "counts": counts, "missing_count": missing_count}

    @router.get("/admin/api/mapping/missing")
    async def list_missing_series_books(
        request: Request,
        library_id: Optional[int] = Query(default=None),
        search: Optional[str] = Query(default=None),
        kind: Optional[str] = Query(default=None),
        include_dismissed: bool = Query(default=False),
        page: int = Query(default=0, ge=0),
        size: int = Query(default=25, ge=1, le=200),
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        paged_groups, paged_items, total_items, total_series = await db.get_missing_series_books_grouped(
            library_id=library_id,
            search=search,
            kind=kind or None,
            include_dismissed=include_dismissed,
            offset=page * size,
            limit=size,
        )
        missing_count = await db.get_missing_series_books_count()
        return {
            "items": paged_items,
            "series_groups": paged_groups,
            "total": total_items,
            "total_series": total_series,
            "page": page,
            "size": size,
            "missing_count": missing_count,
        }

    @router.post("/admin/api/mapping/missing/refresh")
    async def refresh_missing_series_books(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        return await mapping_service.refresh_all_missing_books()

    @router.post("/admin/api/mapping/missing/dismiss-bulk")
    async def dismiss_missing_series_books_bulk(
        request: Request,
        body: MissingBooksBulkDismissRequest,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        updated = await db.set_missing_books_dismissed_bulk(body.ids, bool(body.dismissed))
        missing_count = await db.get_missing_series_books_count()
        return {
            "success": True,
            "updated": updated,
            "dismissed": bool(body.dismissed),
            "missing_count": missing_count,
        }

    @router.post("/admin/api/mapping/missing/{missing_id}/dismiss")
    async def dismiss_missing_series_book(
        missing_id: int,
        request: Request,
        body: Optional[DismissMissingBookRequest] = None,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        dismissed = bool(body.dismissed) if body else True
        ok = await db.set_missing_book_dismissed(missing_id, dismissed)
        if not ok:
            raise HTTPException(status_code=404, detail="Missing book entry not found")
        missing_count = await db.get_missing_series_books_count()
        return {"success": True, "id": missing_id, "dismissed": dismissed, "missing_count": missing_count}

    @router.get("/admin/api/mapping/queue/{queue_id}/bookwalker-series-map")
    async def get_bookwalker_series_map(queue_id: int, request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        try:
            plan = await mapping_service.get_bookwalker_series_mapping_plan(queue_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to load BookWalker series entries: {exc}") from exc
        if plan is None:
            raise HTTPException(status_code=404, detail="Mapping queue item not found")
        return plan

    @router.post("/admin/api/mapping/queue/{queue_id}/bookwalker-series-apply")
    async def apply_bookwalker_series_map(
        queue_id: int,
        request: Request,
        body: BookWalkerSeriesApplyRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        try:
            if body.background:
                result = await mapping_service.enqueue_apply_job(
                    queue_id=queue_id,
                    kind="bookwalker_series",
                    params={
                        "mappings": [m.model_dump() for m in body.mappings],
                        "merge_mode": body.merge_mode,
                        "selected_fields": body.selected_fields,
                        "field_modes": body.field_modes,
                        "apply_rules": body.apply_rules,
                        "writeback": body.writeback,
                    },
                )
            else:
                result = await mapping_service.apply_bookwalker_series_mapping(
                    queue_id=queue_id,
                    mappings=[m.model_dump() for m in body.mappings],
                    merge_mode=body.merge_mode,
                    selected_fields=body.selected_fields,
                    field_modes=body.field_modes,
                    apply_rules=body.apply_rules,
                    writeback=body.writeback,
                    token=getattr(user, "token", None),
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="Mapping queue item not found")
        counts = await db.get_mapping_queue_counts()
        missing_count = await db.get_missing_series_books_count()
        return {**result, "counts": counts, "missing_count": missing_count}

    return router
