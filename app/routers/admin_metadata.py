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
    diagnose_metadata_rules,
    export_portable_rules,
    find_auto_merge_target,
    find_taxonomy_duplicates,
    inspect_book_rules_trace,
    merge_metadata_rules,
    save_rules_file,
    sort_rules_by_strategy,
    split_merged_rule,
    validate_rule_payload,
)

logger = logging.getLogger("grimmory_proxy.admin_metadata")


async def _record_snapshot(db: Database, reason: str, force: bool = False) -> None:
    """Best-effort snapshot creation before destructive or bulk metadata rule changes."""
    try:
        current = await db.get_metadata_rules(enabled_only=False)
        if not current and not force:
            return
        await db.create_metadata_rule_snapshot(reason=reason, rules=current, max_keep=20)
    except Exception as exc:
        logger.warning(f"Failed to record metadata rule snapshot ({reason}): {exc}")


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
    library_id: Optional[int] = None
    rule_id: Optional[int] = None


class MetadataRuleDiagnosticsRequest(BaseModel):
    include_catalog_scan: bool = True


class MetadataRulePreviewRequest(BaseModel):
    limit: int = 50
    rules: Optional[List[Dict[str, Any]]] = None
    include_normalization: bool = True
    rule_id: Optional[int] = None
    search: Optional[str] = None


class MetadataRuleBulkRequest(BaseModel):
    action: Literal["enable", "disable", "delete", "set_library"]
    rule_ids: List[int]
    library_id: Optional[int] = None


class MetadataRuleImportRequest(BaseModel):
    rules: List[Dict[str, Any]]
    mode: Literal["append", "replace"] = "append"
    auto_merge: bool = False


class MetadataRuleMergeRequest(BaseModel):
    dry_run: bool = False
    merge_same_outcome: bool = True
    rule_ids: Optional[List[int]] = None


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

        auto_merge = bool(body.get("auto_merge", False))
        if auto_merge:
            existing_rules = await db.get_metadata_rules(enabled_only=False)
            match = find_auto_merge_target(existing_rules, cleaned)
            if match is not None:
                target_id = int(match["target_rule_id"])
                if match["kind"] == "duplicate":
                    existing_target = await db.get_metadata_rule(target_id)
                    if existing_target is not None:
                        return {
                            "rule": existing_target,
                            "merged": True,
                            "merge_kind": "duplicate",
                            "merged_into_rule_id": target_id,
                            "reason": match["reason"],
                        }
                else:
                    mr = match["merged_rule"]
                    updated = await db.update_metadata_rule(
                        target_id,
                        {
                            "name": mr["name"],
                            "match_type": mr["match_type"],
                            "match_pattern": mr["match_pattern"],
                        },
                    )
                    if updated is not None:
                        try:
                            await save_rules_file(db)
                        except Exception as exc:
                            logger.warning(f"Failed to auto-save metadata_rules.json after auto-merge create: {exc}")
                        logger.info(
                            f"Admin '{user.username}' auto-merged new metadata rule into #{target_id} "
                            f"({updated['match_pattern']})"
                        )
                        return {
                            "rule": updated,
                            "merged": True,
                            "merge_kind": "same_outcome",
                            "merged_into_rule_id": target_id,
                            "reason": match["reason"],
                        }

        rule = await db.create_metadata_rule(cleaned)
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after create: {exc}")
        logger.info(f"Admin '{user.username}' created metadata rule #{rule['id']} ({rule['action']})")
        return {"rule": rule, "merged": False}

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

        await _record_snapshot(db, f"Before importing {len(validated_rules)} rules ({payload.mode})", force=True)
        all_rules = await db.replace_or_append_metadata_rules(validated_rules, mode=payload.mode)
        merged_groups_count = 0
        removed_count = 0
        if payload.auto_merge:
            merge_res = merge_metadata_rules(all_rules, merge_same_outcome=True)
            if merge_res["merged_groups"]:
                all_rules = await db.apply_merged_metadata_rules(merge_res["merged_groups"])
                merged_groups_count = len(merge_res["merged_groups"])
                removed_count = int(merge_res["removed_count"])
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after import: {exc}")
        logger.info(
            f"Admin '{user.username}' imported {len(validated_rules)} metadata rule(s) "
            f"(mode={payload.mode}, auto_merge={payload.auto_merge}, merged_removed={removed_count})"
        )
        return {
            "imported_count": len(validated_rules),
            "mode": payload.mode,
            "merged_groups_count": merged_groups_count,
            "removed_count": removed_count,
            "rules": all_rules,
        }

    @router.post("/admin/api/metadata/rules/merge")
    async def merge_metadata_rules_endpoint(
        request: Request,
        payload: Optional[MetadataRuleMergeRequest] = None,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        req = payload or MetadataRuleMergeRequest()
        rules = await db.get_metadata_rules(enabled_only=False)
        target_ids = {int(rid) for rid in req.rule_ids} if req.rule_ids else None
        result = merge_metadata_rules(
            rules,
            merge_same_outcome=bool(req.merge_same_outcome),
            target_rule_ids=target_ids,
        )
        if req.dry_run:
            return {**result, "dry_run": True}

        updated_rules = rules
        if result["merged_groups"]:
            await _record_snapshot(db, "Before merging rules")
            updated_rules = await db.apply_merged_metadata_rules(result["merged_groups"])
            try:
                await save_rules_file(db)
            except Exception as exc:
                logger.warning(f"Failed to auto-save metadata_rules.json after merge: {exc}")
            logger.info(
                f"Admin '{user.username}' merged metadata rules "
                f"(groups={len(result['merged_groups'])}, removed={result['removed_count']}, "
                f"duplicates={result['duplicates_removed']}, same_outcome={result['same_outcome_merged']})"
            )
        return {**result, "dry_run": False, "rules": updated_rules}

    @router.post("/admin/api/metadata/rules/auto-sort")
    async def auto_sort_metadata_rules(
        request: Request,
        payload: MetadataRuleAutoSortRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        rules = await db.get_metadata_rules(enabled_only=False)
        await _record_snapshot(db, f"Before auto-sort ({payload.strategy})")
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

    @router.get("/admin/api/metadata/rules/history")
    async def list_metadata_rule_history(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        return {"snapshots": await db.list_metadata_rule_snapshots(limit=20)}

    @router.post("/admin/api/metadata/rules/history/{snapshot_id}/restore")
    async def restore_metadata_rule_history(snapshot_id: int, request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        snap = await db.get_metadata_rule_snapshot(snapshot_id)
        if not snap:
            raise HTTPException(status_code=404, detail=f"Snapshot {snapshot_id} not found")
        validated: List[Dict[str, Any]] = []
        for idx, raw_rule in enumerate(snap.get("rules") or []):
            if not isinstance(raw_rule, dict):
                continue
            try:
                validated.append(validate_rule_payload(raw_rule, partial=False))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Snapshot rule {idx + 1}: {exc}") from exc
        await _record_snapshot(db, f"Before restoring snapshot #{snapshot_id}", force=True)
        restored = await db.replace_or_append_metadata_rules(validated, mode="replace")
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after snapshot restore: {exc}")
        logger.info(f"Admin '{user.username}' restored metadata rules snapshot #{snapshot_id} ({len(restored)} rules)")
        return {
            "success": True,
            "snapshot_id": snapshot_id,
            "restored_count": len(restored),
            "rules": restored,
        }

    @router.post("/admin/api/metadata/rules/diagnostics")
    async def diagnostics_metadata_rules(
        request: Request,
        payload: Optional[MetadataRuleDiagnosticsRequest] = None,
    ) -> Dict[str, Any]:
        await require_admin_session(request)
        req = payload or MetadataRuleDiagnosticsRequest()
        rules = await db.get_metadata_rules(enabled_only=False)
        match_counts = await metadata_rule_service.count_rule_matches() if req.include_catalog_scan else None
        return diagnose_metadata_rules(rules, match_counts_by_rule=match_counts)

    @router.post("/admin/api/metadata/rules/{rule_id}/split")
    async def split_metadata_rule_endpoint(rule_id: int, request: Request) -> Dict[str, Any]:
        user = await require_admin_session(request)
        existing = await db.get_metadata_rule(rule_id)
        if not existing:
            raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
        split_rules = split_merged_rule(existing)
        if not split_rules:
            raise HTTPException(
                status_code=400,
                detail="Rule is not a splittable multi-branch regex rule.",
            )
        await _record_snapshot(db, f"Before splitting rule #{rule_id}")
        updated_rules = await db.replace_metadata_rule_with_many(rule_id, split_rules)
        if updated_rules is None:
            raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after split: {exc}")
        logger.info(f"Admin '{user.username}' split rule #{rule_id} into {len(split_rules)} rules")
        return {
            "success": True,
            "split_count": len(split_rules),
            "rules": updated_rules,
        }

    @router.get("/admin/api/metadata/inspect/{book_id}")
    async def inspect_book_metadata(book_id: int, request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        from app.services.mapper import parse_raw_json
        from app.services.metadata_rules import extract_authors_data, _normalize_author_variants, rules_need_catalog_authors, compile_rules

        book = await db.get_book_for_inspection(book_id)
        if not book:
            raise HTTPException(status_code=404, detail=f"Book {book_id} not found")
        rules = await db.get_metadata_rules(enabled_only=True)
        compiled = compile_rules(rules)
        catalog_authors_by_lib = None
        if rules_need_catalog_authors(compiled):
            catalog_authors_by_lib = {None: set()}
            async for row in db.iter_active_books_for_rules(batch_size=500):
                row_lib = int(row.get("library_id") or 1)
                up_d = parse_raw_json(row.get("upstream_raw_json") or row.get("raw_json") or "{}")
                lib_s = catalog_authors_by_lib.setdefault(row_lib, set())
                for auth in extract_authors_data(up_d):
                    v = _normalize_author_variants(auth["name"])
                    lib_s.update(v)
                    catalog_authors_by_lib[None].update(v)

        up_dict = parse_raw_json(book.get("upstream_raw_json") or book.get("raw_json") or "{}")
        cur_dict = parse_raw_json(book.get("raw_json") or "{}")
        lib_id = int(book.get("library_id") or 1)
        trace = inspect_book_rules_trace(
            up_dict,
            lib_id,
            rules,
            catalog_authors_by_lib=catalog_authors_by_lib,
        )
        book_links = await db.get_target_provider_links("book", str(book_id))
        series_links = await db.get_target_provider_links("series", str(book.get("series_id") or ""))
        return {
            "book": {
                "id": book["id"],
                "name": book.get("name") or f"Book {book['id']}",
                "series_id": book.get("series_id"),
                "series_name": book.get("series_name") or "",
                "library_id": lib_id,
                "library_name": book.get("library_name") or f"Library #{lib_id}",
                "number": book.get("number"),
                "book_type": book.get("book_type") or "",
                "page_count": book.get("page_count") or 0,
            },
            "upstream": up_dict,
            "current": cur_dict,
            "trace": trace,
            "provider_links": {
                "book": book_links,
                "series": series_links,
            },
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
        existing = await db.get_metadata_rule(rule_id)
        if not existing:
            raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
        await _record_snapshot(db, f"Before deleting rule #{rule_id}")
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

    @router.post("/admin/api/metadata/rules/bulk")
    async def bulk_metadata_rules(
        request: Request,
        payload: MetadataRuleBulkRequest,
    ) -> Dict[str, Any]:
        user = await require_admin_session(request)
        await _record_snapshot(db, f"Before bulk {payload.action} ({len(payload.rule_ids)} rules)")
        affected, updated_rules = await db.bulk_update_metadata_rules(
            payload.rule_ids,
            payload.action,
            library_id=payload.library_id,
        )
        try:
            await save_rules_file(db)
        except Exception as exc:
            logger.warning(f"Failed to auto-save metadata_rules.json after bulk {payload.action}: {exc}")
        logger.info(
            f"Admin '{user.username}' ran bulk metadata rule action '{payload.action}' "
            f"on {len(payload.rule_ids)} ID(s) (affected={affected})"
        )
        return {
            "success": True,
            "action": payload.action,
            "affected": affected,
            "rules": updated_rules,
        }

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
            include_normalization=bool(payload.include_normalization) if payload else True,
            rule_id_filter=payload.rule_id if payload else None,
            search=payload.search if payload else None,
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
        library_id = payload.library_id if payload else None
        rule_id = payload.rule_id if payload else None

        if rule_id is not None:
            existing_rule = await db.get_metadata_rule(int(rule_id))
            if not existing_rule:
                raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")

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
            return await metadata_rule_service.apply_all_rules(
                writeback=writeback,
                token=token,
                library_id=library_id,
                rule_id=rule_id,
            )
        return metadata_rule_service.start_apply_job(
            writeback=writeback,
            token=token,
            library_id=library_id,
            rule_id=rule_id,
        )

    @router.get("/admin/api/metadata/status")
    async def get_metadata_job_status(request: Request) -> Dict[str, Any]:
        await require_admin_session(request)
        return metadata_rule_service.get_status()

    return router
