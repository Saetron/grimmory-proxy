import asyncio
import copy
import json
import logging
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence, Tuple

from app.config import settings
from app.database import Database
from app.services.mapper import (
    VALID_CONTENT_RATINGS,
    extract_age_rating,
    extract_authors_data,
    extract_content_rating,
    extract_genres,
    extract_language,
    extract_moods,
    extract_publisher,
    extract_summary,
    extract_tags,
    parse_raw_json,
    pick_higher_content_rating,
)
from app.services.metadata_providers import (
    BaseMetadataProvider,
    BookWalkerProvider,
    JNovelClubProvider,
    KoakumaProvider,
    MangaBakaDumpManager,
    MangaBakaProvider,
    MetadataCandidate,
    extract_volume_number,
)
from app.services.metadata_rules import (
    MetadataRuleService,
    _dedupe_authors,
    _dedupe_strings,
    _reaggregate_series_payload,
    build_catalog_author_variants_by_lib,
    build_grimmory_writeback_payload,
    compile_rules,
    evaluate_book_rules,
    merge_writeback_into_upstream,
    rules_need_catalog_authors,
)

logger = logging.getLogger("grimmory_proxy.metadata_mapping")

MAPPING_FIELDS = (
    "authors",
    "publisher",
    "language",
    "description",
    "tags",
    "genres",
    "moods",
    "age_rating",
    "content_rating",
    "published_date",
)

DEFAULT_PROVIDERS = ("mangabaka", "jnovel", "bookwalker")
ALL_PROVIDERS = ("mangabaka", "jnovel", "bookwalker", "koakuma")


def _extract_book_snapshot(raw_book: Dict[str, Any]) -> Dict[str, Any]:
    meta = raw_book.get("metadata") if isinstance(raw_book.get("metadata"), dict) else {}
    pub_date = (
        meta.get("publishedDate")
        or meta.get("releaseDate")
        or meta.get("released")
        or raw_book.get("publishedDate")
        or raw_book.get("releaseDate")
        or ""
    )
    return {
        "authors": extract_authors_data(raw_book),
        "tags": extract_tags(raw_book),
        "genres": extract_genres(raw_book),
        "moods": extract_moods(raw_book),
        "publisher": extract_publisher(raw_book),
        "language": extract_language(raw_book),
        "description": extract_summary(raw_book),
        "age_rating": extract_age_rating(raw_book),
        "content_rating": extract_content_rating(raw_book),
        "published_date": str(pub_date).strip()[:10] if pub_date else "",
    }


def merge_candidate_into_book_raw(
    raw_book: Dict[str, Any],
    candidate: Dict[str, Any],
    merge_mode: str = "fill_missing",
    selected_fields: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """
    Pure helper that merges a normalized candidate payload into a book's `raw_json` dict
    according to `merge_mode` (`fill_missing`, `merge`, or `overwrite`) and `selected_fields`.
    """
    if merge_mode not in ("fill_missing", "merge", "overwrite"):
        merge_mode = "fill_missing"

    allowed_fields = set(selected_fields) if selected_fields is not None else set(MAPPING_FIELDS)
    updated = copy.deepcopy(raw_book) if isinstance(raw_book, dict) else {}
    meta = updated.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
        updated["metadata"] = meta

    cur = _extract_book_snapshot(updated)

    # Authors (list of dicts)
    if "authors" in allowed_fields:
        cand_auths = [
            {"name": str(a).strip(), "role": "writer"}
            for a in (candidate.get("authors") or [])
            if str(a or "").strip()
        ]
        if cand_auths:
            if merge_mode == "overwrite":
                meta["authors"] = _dedupe_authors(cand_auths)
            elif merge_mode == "merge" or not cur["authors"]:
                meta["authors"] = _dedupe_authors(cur["authors"] + cand_auths)
            updated.pop("authors", None)

    # String list taxonomy fields
    for field_name in ("tags", "genres", "moods"):
        if field_name not in allowed_fields:
            continue
        cand_list = _dedupe_strings([str(x) for x in (candidate.get(field_name) or [])])
        if not cand_list:
            continue
        if merge_mode == "overwrite":
            meta[field_name] = cand_list
        elif merge_mode == "merge" or not cur[field_name]:
            meta[field_name] = _dedupe_strings(cur[field_name] + cand_list)
        if field_name == "genres":
            for stale_g in ("categories", "category", "genre"):
                meta.pop(stale_g, None)
        updated.pop(field_name, None)

    # Scalar text fields
    if "publisher" in allowed_fields:
        cand_pub = str(candidate.get("publisher") or "").strip()
        if cand_pub and (merge_mode in ("overwrite", "merge") or not cur["publisher"]):
            meta["publisher"] = cand_pub
            meta.pop("publishers", None)
            meta.pop("imprint", None)

    if "language" in allowed_fields:
        cand_lang = str(candidate.get("language") or "").strip()
        if cand_lang and (merge_mode in ("overwrite", "merge") or not cur["language"]):
            meta["language"] = cand_lang
            updated.pop("language", None)

    if "description" in allowed_fields:
        cand_desc = str(candidate.get("description") or "").strip()
        if cand_desc and (merge_mode in ("overwrite", "merge") or not cur["description"]):
            meta["description"] = cand_desc
            meta.pop("summary", None)
            meta.pop("synopsis", None)
            for top_k in ("description", "summary", "synopsis"):
                updated.pop(top_k, None)

    if "published_date" in allowed_fields:
        cand_date = str(candidate.get("published_date") or "").strip()[:10]
        if cand_date and (merge_mode in ("overwrite", "merge") or not cur["published_date"]):
            meta["publishedDate"] = cand_date
            if not meta.get("releaseDate"):
                meta["releaseDate"] = cand_date

    # Ratings
    if "age_rating" in allowed_fields and candidate.get("age_rating") is not None:
        try:
            cand_age = int(candidate["age_rating"])
            if cand_age >= 0:
                if merge_mode == "overwrite" or cur["age_rating"] is None:
                    meta["ageRating"] = cand_age
                elif merge_mode == "merge":
                    meta["ageRating"] = max(cur["age_rating"], cand_age)
        except (ValueError, TypeError):
            pass

    if "content_rating" in allowed_fields and candidate.get("content_rating"):
        cand_cr = str(candidate["content_rating"]).strip().upper()
        if cand_cr in VALID_CONTENT_RATINGS:
            if merge_mode == "overwrite" or cur["content_rating"] is None:
                meta["contentRating"] = cand_cr
            elif merge_mode == "merge":
                meta["contentRating"] = pick_higher_content_rating(cur["content_rating"], cand_cr)

    # Optional ISBN enrichment when candidate has one
    cand_isbn = str(candidate.get("isbn") or "").strip()
    if cand_isbn and (merge_mode == "overwrite" or not (meta.get("isbn13") or meta.get("isbn10") or meta.get("isbn"))):
        digits = "".join(ch for ch in cand_isbn if ch.isdigit())
        if len(digits) == 13:
            meta["isbn13"] = digits
        elif len(digits) == 10:
            meta["isbn10"] = digits
        else:
            meta["isbn"] = cand_isbn

    return updated


class MetadataMappingService:
    """
    Coordinates metadata lookup queues across MangaBaka (local DB), J-Novel Club, and BookWalker,
    human-in-the-loop candidate review, Metadata Rules application, and Grimmory writeback.
    """

    def __init__(
        self,
        db: Database,
        metadata_rule_service: MetadataRuleService,
        mangabaka_manager: Optional[MangaBakaDumpManager] = None,
    ):
        self.db = db
        self.metadata_rule_service = metadata_rule_service
        self.mangabaka_manager = mangabaka_manager or MangaBakaDumpManager()
        self.mangabaka_provider = MangaBakaProvider(dump_manager=self.mangabaka_manager)
        self.jnovel_provider = JNovelClubProvider()
        self.bookwalker_provider = BookWalkerProvider(mangabaka_provider=self.mangabaka_provider)
        self.koakuma_provider = KoakumaProvider()
        self.providers: Dict[str, BaseMetadataProvider] = {
            "mangabaka": self.mangabaka_provider,
            "jnovel": self.jnovel_provider,
            "bookwalker": self.bookwalker_provider,
            "koakuma": self.koakuma_provider,
        }
        self._worker_task: Optional[asyncio.Task] = None
        self._stop_requested = False
        self.worker_status: Dict[str, Any] = {
            "is_running": False,
            "current_item": "-",
            "processed_count": 0,
            "matched_count": 0,
            "error_count": 0,
            "logs": [],
        }

    def _log(self, msg: str) -> None:
        self.worker_status["logs"].append(msg)
        if len(self.worker_status["logs"]) > 200:
            self.worker_status["logs"] = self.worker_status["logs"][-200:]

    def get_worker_status(self) -> Dict[str, Any]:
        snap = dict(self.worker_status)
        snap["is_running"] = bool(self._worker_task is not None and not self._worker_task.done())
        snap["logs"] = list(self.worker_status["logs"])
        return snap

    def get_koakuma_status(self) -> Dict[str, Any]:
        return {
            "url": (settings.koakuma_url or "").strip(),
            "configured": bool((settings.koakuma_url or "").strip()),
            "has_api_key": bool((settings.koakuma_api_key or "").strip()),
        }

    async def close(self) -> None:
        self.stop_worker()
        self.mangabaka_manager.cancel_download()
        await self.jnovel_provider.close()
        await self.bookwalker_provider.close()
        await self.koakuma_provider.close()

    def _normalize_providers(self, providers: Optional[Sequence[str]]) -> List[str]:
        if not providers:
            return list(DEFAULT_PROVIDERS)
        cleaned = [str(p).strip().lower() for p in providers if str(p).strip().lower() in self.providers]
        return cleaned or list(DEFAULT_PROVIDERS)

    async def enqueue_from_catalog(
        self,
        target_type: Literal["series", "book"] = "series",
        library_id: Optional[int] = None,
        target_ids: Optional[List[str]] = None,
        missing_only: bool = True,
        providers: Optional[List[str]] = None,
        include_rejected: bool = False,
    ) -> Dict[str, Any]:
        norm_provs = self._normalize_providers(providers)
        items_to_queue: List[Dict[str, Any]] = []

        if target_type == "series":
            rows = await self.db.get_series_for_mapping_enqueue(library_id=library_id, target_ids=target_ids)
            for row in rows:
                s_raw = parse_raw_json(row.get("raw_json"))
                if missing_only and not target_ids:
                    has_desc = bool(extract_summary(s_raw))
                    has_tax = bool(extract_genres(s_raw) or extract_tags(s_raw))
                    if has_desc and has_tax:
                        continue
                items_to_queue.append({
                    "target_type": "series",
                    "target_id": str(row["id"]),
                    "library_id": int(row.get("library_id") or 1),
                    "target_name": str(row.get("name") or f"Series {row['id']}"),
                    "series_name": str(row.get("name") or ""),
                    "volume_number": None,
                    "providers": norm_provs,
                })
        else:
            rows = await self.db.get_books_for_mapping_enqueue(library_id=library_id, target_ids=target_ids)
            for row in rows:
                b_raw = parse_raw_json(row.get("raw_json"))
                if missing_only and not target_ids:
                    has_desc = bool(extract_summary(b_raw))
                    has_tax = bool(extract_genres(b_raw) or extract_tags(b_raw))
                    if has_desc and has_tax:
                        continue
                b_name = str(row.get("name") or f"Book {row['id']}")
                items_to_queue.append({
                    "target_type": "book",
                    "target_id": str(row["id"]),
                    "library_id": int(row.get("library_id") or 1),
                    "target_name": b_name,
                    "series_name": str(row.get("series_name") or ""),
                    "volume_number": extract_volume_number(b_name, row.get("number")),
                    "providers": norm_provs,
                })

        counts = await self.db.enqueue_mapping_items(items_to_queue, include_rejected=include_rejected)
        return {
            **counts,
            "target_type": target_type,
            "total_evaluated": len(rows),
        }

    async def manual_match_by_url(
        self,
        target_type: Literal["series", "book"],
        target_id: str,
        url: str,
    ) -> Dict[str, Any]:
        cleaned_url = str(url or "").strip()
        if not cleaned_url:
            raise ValueError("Please enter or drop a provider link or search query")

        tid = str(target_id).strip()
        if not tid:
            raise ValueError("Missing target_id")

        if target_type == "series":
            rows = await self.db.get_series_for_mapping_enqueue(target_ids=[tid])
            if not rows:
                raise ValueError(f"Series '{tid}' not found")
            row = rows[0]
            item_payload = {
                "target_type": "series",
                "target_id": tid,
                "library_id": int(row.get("library_id") or 1),
                "target_name": str(row.get("name") or f"Series {tid}"),
                "series_name": str(row.get("name") or ""),
                "volume_number": None,
                "providers": list(ALL_PROVIDERS),
            }
        else:
            rows = await self.db.get_books_for_mapping_enqueue(target_ids=[tid])
            if not rows:
                raise ValueError(f"Book '{tid}' not found")
            row = rows[0]
            b_name = str(row.get("name") or f"Book {row['id']}")
            item_payload = {
                "target_type": "book",
                "target_id": str(row["id"]),
                "library_id": int(row.get("library_id") or 1),
                "target_name": b_name,
                "series_name": str(row.get("series_name") or ""),
                "volume_number": extract_volume_number(b_name, row.get("number")),
                "providers": list(ALL_PROVIDERS),
            }

        q_item = await self.db.upsert_manual_mapping_item(item_payload)
        fetched = await self.fetch_item(int(q_item["id"]), custom_query=cleaned_url)
        if fetched is None:
            raise ValueError("Failed to load mapping queue item")
        return fetched

    async def fetch_item(
        self,
        queue_id: int,
        custom_query: Optional[str] = None,
        providers: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        item = await self.db.get_mapping_queue_item(queue_id)
        if not item:
            return None

        await self.db.update_mapping_queue_item(queue_id, {"status": "fetching", "error_message": None})

        target_type = str(item.get("target_type") or "series")
        vol_num = item.get("volume_number")
        query_text = (
            custom_query.strip()
            if isinstance(custom_query, str) and custom_query.strip()
            else (item.get("series_name") or item.get("target_name") or "")
        )
        if target_type == "book" and not (isinstance(custom_query, str) and custom_query.strip()):
            query_text = item.get("target_name") or query_text

        prov_names = self._normalize_providers(providers or item.get("providers"))
        candidates: List[MetadataCandidate] = []
        fetch_errors: List[str] = []

        try:
            is_direct_url = query_text.lower().startswith(("http://", "https://", "mangabaka:", "koakuma:"))
            if is_direct_url:
                matched_provider: Optional[BaseMetadataProvider] = None
                for pname in ALL_PROVIDERS:
                    prov = self.providers[pname]
                    if prov.supports_url(query_text):
                        matched_provider = prov
                        break
                if matched_provider is None:
                    raise ValueError(
                        "URL is not from a supported provider (bookwalker.com, j-novel.club, mangabaka.org, koakuma)"
                    )
                cand = await matched_provider.fetch_by_url(
                    query_text, target_type=target_type, volume_number=vol_num
                )
                if cand:
                    candidates.append(cand)
            else:
                for pname in prov_names:
                    prov = self.providers.get(pname)
                    if not prov:
                        continue
                    try:
                        found = await prov.search(
                            query_text, target_type=target_type, volume_number=vol_num, limit=4
                        )
                        candidates.extend(found)
                    except Exception as exc:
                        fetch_errors.append(f"{pname}: {exc}")
                        logger.warning(f"Metadata provider '{pname}' search failed for '{query_text}': {exc}")

            # Sort candidates by confidence DESC and deduplicate (provider, external_id)
            candidates.sort(key=lambda c: (-c.confidence, c.title.lower()))
            deduped: List[Dict[str, Any]] = []
            seen_keys = set()
            for c in candidates:
                k = (c.provider, c.external_id)
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                deduped.append(c.to_dict())
                if len(deduped) >= 8:
                    break

            if deduped:
                top = deduped[0]
                return await self.db.update_mapping_queue_item(
                    queue_id,
                    {
                        "status": "pending_review",
                        "candidates": deduped,
                        "selected_provider": top["provider"],
                        "selected_external_id": top["external_id"],
                        "selected_url": top["url"],
                        "confidence": top["confidence"],
                        "proposed_metadata": top,
                        "error_message": "; ".join(fetch_errors) if fetch_errors else None,
                    },
                )

            if fetch_errors and not is_direct_url:
                return await self.db.update_mapping_queue_item(
                    queue_id,
                    {
                        "status": "error",
                        "candidates": [],
                        "proposed_metadata": None,
                        "error_message": "; ".join(fetch_errors),
                    },
                )
            return await self.db.update_mapping_queue_item(
                queue_id,
                {
                    "status": "no_match",
                    "candidates": [],
                    "selected_provider": None,
                    "selected_external_id": None,
                    "selected_url": None,
                    "confidence": 0.0,
                    "proposed_metadata": None,
                    "error_message": None,
                },
            )
        except Exception as exc:
            logger.warning(f"Mapping fetch failed for queue item {queue_id}: {exc}")
            return await self.db.update_mapping_queue_item(
                queue_id,
                {"status": "error", "error_message": str(exc)},
            )

    def start_worker(self) -> Dict[str, Any]:
        if self._worker_task is not None and not self._worker_task.done():
            return {"status": "already_running", **self.get_worker_status()}
        self._stop_requested = False

        async def _worker_loop() -> None:
            self.worker_status.update({
                "is_running": True,
                "current_item": "Scanning queue...",
                "processed_count": 0,
                "matched_count": 0,
                "error_count": 0,
            })
            self._log("Started background metadata mapping fetch worker.")
            try:
                while not self._stop_requested:
                    item = await self.db.get_next_pending_mapping_item()
                    if not item:
                        break
                    qid = int(item["id"])
                    self.worker_status["current_item"] = item.get("target_name") or f"Item #{qid}"
                    res = await self.fetch_item(qid)
                    self.worker_status["processed_count"] += 1
                    if res and res.get("status") == "pending_review":
                        self.worker_status["matched_count"] += 1
                        self._log(
                            f"Matched '{item['target_name']}' -> {res.get('selected_provider')} "
                            f"({int((res.get('confidence') or 0) * 100)}%)"
                        )
                    elif res and res.get("status") == "error":
                        self.worker_status["error_count"] += 1
                        self._log(f"ERROR '{item['target_name']}': {res.get('error_message')}")
                    else:
                        self._log(f"No match found for '{item['target_name']}'")
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                self._log("Metadata mapping worker cancelled.")
                raise
            finally:
                self.worker_status["is_running"] = False
                self.worker_status["current_item"] = "Stopped" if self._stop_requested else "Idle"
                self._log("Metadata mapping fetch worker finished.")

        self._worker_task = asyncio.create_task(_worker_loop())
        return {"status": "started", **self.get_worker_status()}

    def stop_worker(self) -> Dict[str, Any]:
        self._stop_requested = True
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
        self.worker_status["is_running"] = False
        return {"status": "stopped", **self.get_worker_status()}

    async def select_candidate(self, queue_id: int, candidate_index: int) -> Optional[Dict[str, Any]]:
        item = await self.db.get_mapping_queue_item(queue_id)
        if not item:
            return None
        candidates = item.get("candidates") or []
        if candidate_index < 0 or candidate_index >= len(candidates):
            raise ValueError(f"candidate_index must be between 0 and {max(0, len(candidates) - 1)}")
        chosen = candidates[candidate_index]
        return await self.db.update_mapping_queue_item(
            queue_id,
            {
                "status": "pending_review",
                "selected_provider": chosen.get("provider"),
                "selected_external_id": chosen.get("external_id"),
                "selected_url": chosen.get("url"),
                "confidence": float(chosen.get("confidence") or 0.0),
                "proposed_metadata": chosen,
                "error_message": None,
            },
        )

    async def _load_target_books(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        if item.get("target_type") == "series":
            return await self.db.get_active_books_by_series_for_rules(str(item["target_id"]))
        book = await self.db.get_active_book_by_id_for_rules(int(item["target_id"]))
        return [book] if book else []

    async def _compile_active_rules(
        self,
        apply_rules: bool,
        target_books_dicts: List[Tuple[Dict[str, Any], int, Dict[str, Any]]],
    ) -> Tuple[List[Dict[str, Any]], List[Any], Optional[Dict[Optional[int], Any]]]:
        if not apply_rules:
            return [], [], None
        rules = await self.db.get_metadata_rules(enabled_only=True)
        if not rules:
            return [], [], None
        compiled = compile_rules(rules)
        catalog_authors_by_lib = None
        if rules_need_catalog_authors(compiled):
            catalog_authors_by_lib = build_catalog_author_variants_by_lib(
                (lib_id, raw_d) for _, lib_id, raw_d in target_books_dicts
            )
        return rules, compiled, catalog_authors_by_lib

    async def preview_approval(
        self,
        queue_id: int,
        merge_mode: str = "fill_missing",
        selected_fields: Optional[Iterable[str]] = None,
        apply_rules: bool = True,
    ) -> Optional[Dict[str, Any]]:
        item = await self.db.get_mapping_queue_item(queue_id)
        if not item:
            return None
        books = await self._load_target_books(item)
        if not books:
            return {
                "queue_id": queue_id,
                "affected_books_count": 0,
                "before": {},
                "after": {},
                "matched_rule_ids": [],
                "writeback_fields": [],
            }

        proposed = item.get("proposed_metadata") or {}
        sample_row = books[0]
        sample_lib_id = int(sample_row.get("library_id") or 1)
        sample_raw = parse_raw_json(sample_row.get("upstream_raw_json") or sample_row.get("raw_json"))
        baseline_snap = _extract_book_snapshot(sample_raw)

        merged_raw = merge_candidate_into_book_raw(
            sample_raw,
            proposed,
            merge_mode=merge_mode,
            selected_fields=selected_fields,
        )

        rules, compiled, cat_authors = await self._compile_active_rules(
            apply_rules, [(sample_row, sample_lib_id, merged_raw)]
        )
        matched_rule_ids: List[int] = []
        if compiled:
            rule_res = evaluate_book_rules(
                merged_raw,
                sample_lib_id,
                rules,
                catalog_authors_by_lib=cat_authors,
                compiled_rules=compiled,
            )
            final_raw = rule_res["transformed_raw"]
            matched_rule_ids = rule_res["matched_rule_ids"]
        else:
            final_raw = merged_raw

        final_snap = _extract_book_snapshot(final_raw)
        wb_meta, wb_clear = build_grimmory_writeback_payload(sample_raw, baseline_snap, final_snap)
        if final_snap["published_date"] != baseline_snap["published_date"] and final_snap["published_date"]:
            wb_meta["publishedDate"] = final_snap["published_date"]

        return {
            "queue_id": queue_id,
            "sample_book_id": int(sample_row["id"]),
            "sample_book_name": sample_row.get("name"),
            "affected_books_count": len(books),
            "before": baseline_snap,
            "after": final_snap,
            "matched_rule_ids": matched_rule_ids,
            "writeback_fields": sorted(set(wb_meta.keys()) | set(wb_clear.keys())),
        }

    async def approve_item(
        self,
        queue_id: int,
        merge_mode: str = "fill_missing",
        selected_fields: Optional[Iterable[str]] = None,
        apply_rules: bool = True,
        writeback: bool = True,
        token: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        item = await self.db.get_mapping_queue_item(queue_id)
        if not item:
            return None
        proposed = item.get("proposed_metadata")
        if not isinstance(proposed, dict) or not proposed:
            raise ValueError("Cannot approve queue item without a selected metadata candidate")

        books = await self._load_target_books(item)
        if not books:
            raise ValueError("No active target books found in catalog for this queue item")

        parsed_targets: List[Tuple[Dict[str, Any], int, Dict[str, Any], Dict[str, Any]]] = []
        for row in books:
            lib_id = int(row.get("library_id") or 1)
            up_str = row.get("upstream_raw_json") or row.get("raw_json") or "{}"
            up_dict = parse_raw_json(up_str)
            merged_dict = merge_candidate_into_book_raw(
                up_dict,
                proposed,
                merge_mode=merge_mode,
                selected_fields=selected_fields,
            )
            parsed_targets.append((row, lib_id, up_dict, merged_dict))

        rules, compiled, cat_authors = await self._compile_active_rules(
            apply_rules, [(r, lib_id, m_d) for r, lib_id, _, m_d in parsed_targets]
        )

        book_updates: List[Tuple[str, str, Optional[int], int]] = []
        series_books_map: Dict[str, Tuple[Optional[str], List[Dict[str, Any]]]] = {}
        writeback_queue: List[Tuple[int, Dict[str, Any], Dict[str, bool], Dict[str, Any]]] = []
        all_matched_rule_ids: List[int] = []
        seen_rids = set()

        for row, lib_id, baseline_dict, merged_dict in parsed_targets:
            bid = int(row["id"])
            sid = str(row["series_id"])
            baseline_snap = _extract_book_snapshot(baseline_dict)

            if compiled:
                rule_res = evaluate_book_rules(
                    merged_dict,
                    lib_id,
                    rules,
                    catalog_authors_by_lib=cat_authors,
                    compiled_rules=compiled,
                )
                final_raw = rule_res["transformed_raw"]
                for rid in rule_res["matched_rule_ids"]:
                    if rid not in seen_rids:
                        seen_rids.add(rid)
                        all_matched_rule_ids.append(rid)
            else:
                final_raw = merged_dict

            final_snap = _extract_book_snapshot(final_raw)
            wb_meta, wb_clear = build_grimmory_writeback_payload(
                baseline_dict, baseline_snap, final_snap
            )
            if final_snap["published_date"] != baseline_snap["published_date"] and final_snap["published_date"]:
                wb_meta["publishedDate"] = final_snap["published_date"]

            # Keep upstream_raw_json updated with approved baseline before writeback
            approved_up = merge_writeback_into_upstream(baseline_dict, wb_meta, wb_clear) if (wb_meta or wb_clear) else baseline_dict
            approved_up_str = json.dumps(approved_up)
            final_str = json.dumps(final_raw)
            age_rating = final_snap.get("age_rating")

            book_updates.append((final_str, row.get("upstream_raw_json") or row.get("raw_json") or "{}", age_rating, bid))
            if sid not in series_books_map:
                series_books_map[sid] = (row.get("series_raw_json"), [])
            series_books_map[sid][1].append(final_raw)

            if writeback and (wb_meta or wb_clear):
                writeback_queue.append((bid, wb_meta, wb_clear, approved_up))
            elif not writeback and (wb_meta or wb_clear):
                # Proxy-side local approval retains original upstream_raw_json while updating raw_json
                pass

        series_updates: List[Tuple[str, Optional[int], str]] = []
        for sid, (s_raw_str, b_payloads) in series_books_map.items():
            # Include any sibling books in the same series if target was a single book
            if item.get("target_type") == "book":
                all_sibs = await self.db.get_active_books_by_series_for_rules(sid)
                updated_by_id = {u[3]: json.loads(u[0]) for u in book_updates}
                combined_payloads = [
                    updated_by_id.get(int(sib["id"])) or parse_raw_json(sib.get("raw_json"))
                    for sib in all_sibs
                ]
                new_s_raw, s_age = _reaggregate_series_payload(s_raw_str, combined_payloads)
            else:
                new_s_raw, s_age = _reaggregate_series_payload(s_raw_str, b_payloads)
            series_updates.append((new_s_raw, s_age, sid))

        if book_updates or series_updates:
            await self.db.apply_book_rule_updates(book_updates, series_updates)

        written_back = 0
        wb_errors = 0
        if writeback and writeback_queue:
            written_back, wb_errors = await self.metadata_rule_service.push_writebacks(
                writeback_queue, token=token
            )

        updated_item = await self.db.update_mapping_queue_item(
            queue_id,
            {
                "status": "applied",
                "merge_mode": merge_mode,
                "selected_fields": list(selected_fields) if selected_fields is not None else list(MAPPING_FIELDS),
                "error_message": f"{wb_errors} writeback error(s)" if wb_errors else None,
            },
        )
        return {
            "status": "applied",
            "item": updated_item,
            "affected_books": len(book_updates),
            "written_back_books": written_back,
            "error_count": wb_errors,
            "matched_rule_ids": all_matched_rule_ids,
        }
