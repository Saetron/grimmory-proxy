import asyncio
import json
import logging
import os
import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

import httpx

from app.clients.grimmory import grimmory_client
from app.config import (
    DEFAULT_TAXONOMY_CASE_MODES,
    VALID_TAXONOMY_CASE_MODES,
    normalize_taxonomy_case_modes,
    settings,
)
from app.database import Database
from app.services.mapper import (
    CONTENT_RATING_RANK,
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

logger = logging.getLogger("grimmory_proxy.metadata_rules")

VALID_TAXONOMY_FIELDS = ("author", "tag", "genre", "mood", "publisher", "language")
VALID_FIELDS = ("author", "tag", "genre", "mood", "publisher", "language", "description")
DYNAMIC_AUTHOR_MATCH_TYPES = ("matches_book_authors", "matches_any_author")
VALID_MATCH_TYPES = (
    "exact",
    "case_insensitive",
    "contains",
    "regex",
    "matches_book_authors",
    "matches_any_author",
    "not_exists",
)
VALID_ACTIONS = ("alias", "remove", "copy_to", "move_to", "add_to", "remove_from", "set_age_rating")
CONDITIONAL_ACTIONS = ("add_to", "remove_from", "set_age_rating")
VALID_AGE_RATING_MODES = ("max", "overwrite")

RETRYABLE_WRITEBACK_STATUS_CODES = frozenset({400, 408, 409, 423, 429, 500, 502, 503, 504})

AUTO_SORT_STRATEGIES: Dict[str, Dict[str, int]] = {
    "cleanup_first": {
        "remove": 0,
        "alias": 1,
        "move_to": 2,
        "copy_to": 3,
        "add_to": 4,
        "remove_from": 5,
        "set_age_rating": 6,
    },
    "enrich_first": {
        "alias": 0,
        "copy_to": 1,
        "move_to": 2,
        "add_to": 3,
        "remove_from": 4,
        "set_age_rating": 5,
        "remove": 6,
    },
}


def sort_rules_by_strategy(rules: List[Dict[str, Any]], strategy: str = "cleanup_first") -> List[Dict[str, Any]]:
    """Stably sorts metadata rules according to an execution strategy."""
    order_map = AUTO_SORT_STRATEGIES.get(strategy)
    if order_map is None:
        raise ValueError(f"strategy must be one of {tuple(AUTO_SORT_STRATEGIES.keys())}")
    indexed = list(enumerate(rules))
    indexed.sort(key=lambda pair: (order_map.get(str(pair[1].get("action") or "").lower(), 99), pair[0]))
    return [pair[1] for pair in indexed]


def _singularize_ascii_key(norm_alnum: str) -> Optional[str]:
    """Conservative English singular stem for detecting plural/singular duplicates."""
    if len(norm_alnum) < 4 or not norm_alnum.isascii():
        return None
    if len(norm_alnum) >= 5 and norm_alnum.endswith("ies"):
        return norm_alnum[:-3] + "y"
    if len(norm_alnum) >= 5 and norm_alnum.endswith(("ches", "shes", "xes", "zes")):
        return norm_alnum[:-2]
    if norm_alnum.endswith("s") and not norm_alnum.endswith(("ss", "us", "is")):
        return norm_alnum[:-1]
    return None


def find_taxonomy_duplicates(items: List[Dict[str, Any]], kind: str) -> List[Dict[str, Any]]:
    """
    Detects likely duplicate or near-duplicate taxonomy terms across casing,
    punctuation/spacing, singular/plural forms, and author name ordering.
    """
    collapsed: Dict[str, Dict[str, Any]] = {}
    for row in items:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        cnt = int(row.get("count") or 0)
        if name in collapsed:
            collapsed[name]["count"] += cnt
        else:
            collapsed[name] = {"name": name, "count": cnt}

    nodes = list(collapsed.values())
    n = len(nodes)
    if n < 2:
        return []

    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int, reasons_map: Dict[Tuple[int, int], str], reason: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra
            reasons_map[(min(a, b), max(a, b))] = reason

    punct_buckets: Dict[str, List[int]] = {}
    plural_buckets: Dict[str, List[int]] = {}
    author_buckets: Dict[Tuple[str, ...], List[int]] = {}
    pair_reasons: Dict[Tuple[int, int], str] = {}

    for idx, node in enumerate(nodes):
        raw_name = node["name"]
        norm_key = re.sub(r"[\W_]+", "", raw_name.lower(), flags=re.UNICODE)
        if norm_key:
            punct_buckets.setdefault(norm_key, []).append(idx)
            if kind != "author":
                stem = _singularize_ascii_key(norm_key) or norm_key
                plural_buckets.setdefault(stem, []).append(idx)
        if kind == "author":
            stripped = _AUTHOR_PREFIX_RE.sub("", raw_name).strip().lower()
            tokens = sorted(tok for tok in re.split(r"[\s,]+", stripped) if tok)
            if len(tokens) >= 2:
                author_buckets.setdefault(tuple(tokens), []).append(idx)

    for idxs in punct_buckets.values():
        if len(idxs) > 1:
            base = idxs[0]
            for other in idxs[1:]:
                _union(base, other, pair_reasons, "casing / punctuation / spacing")

    for idxs in plural_buckets.values():
        if len(idxs) > 1:
            base = idxs[0]
            for other in idxs[1:]:
                _union(base, other, pair_reasons, "singular / plural")

    for idxs in author_buckets.values():
        if len(idxs) > 1:
            base = idxs[0]
            for other in idxs[1:]:
                _union(base, other, pair_reasons, "author name order / prefix")

    components: Dict[int, List[int]] = {}
    for idx in range(n):
        components.setdefault(_find(idx), []).append(idx)

    groups: List[Dict[str, Any]] = []
    for root, member_idxs in components.items():
        if len(member_idxs) < 2:
            continue
        members = [nodes[i] for i in member_idxs]
        members_sorted = sorted(
            members,
            key=lambda m: (
                -int(m["count"]),
                -(1 if any(c.isupper() for c in m["name"]) else 0),
                -(1 if re.search(r"[-&\s]", m["name"]) else 0),
                -len(m["name"]),
                m["name"].lower(),
            ),
        )
        canonical = members_sorted[0]
        variants = members_sorted[1:]
        comp_reasons: Set[str] = set()
        idx_set = set(member_idxs)
        for (a, b), rsn in pair_reasons.items():
            if a in idx_set and b in idx_set:
                comp_reasons.add(rsn)
        if "author name order / prefix" in comp_reasons:
            reason_label = "author name order / prefix"
        elif "singular / plural" in comp_reasons and "casing / punctuation / spacing" in comp_reasons:
            reason_label = "casing, punctuation & plural"
        elif "singular / plural" in comp_reasons:
            reason_label = "singular / plural"
        else:
            reason_label = "casing / punctuation / spacing"

        groups.append({
            "reason": reason_label,
            "canonical": canonical["name"],
            "canonical_count": canonical["count"],
            "variants": [{"name": v["name"], "count": v["count"]} for v in variants],
            "total_books": sum(int(m["count"]) for m in members),
        })

    groups.sort(key=lambda g: (-int(g["total_books"]), g["canonical"].lower()))
    return groups


_RETRYABLE_DB_CONFLICT_MARKERS = (
    "snapshotisolation",
    "record has changed",
    "1020",
    "deadlock",
    "lock wait timeout",
    "try restarting transaction",
    "could not execute statement",
    "optimisticlock",
    "objectoptimisticlockingfailure",
)


def _is_retryable_writeback_error(exc: Exception) -> Tuple[bool, str]:
    """Classifies upstream Grimmory writeback exceptions as transient/retryable vs permanent."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        body_snippet = (exc.response.text or "").strip().replace("\n", " ")[:120]
        lower_body = body_snippet.lower()
        detail = f"HTTP {code}" + (f" ({body_snippet})" if body_snippet else "")
        is_db_conflict = code == 400 and any(m in lower_body for m in _RETRYABLE_DB_CONFLICT_MARKERS)
        return (code in RETRYABLE_WRITEBACK_STATUS_CODES or is_db_conflict), detail
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, TimeoutError)):
        return True, exc.__class__.__name__
    return False, str(exc)

_AUTHOR_PREFIX_RE = re.compile(r"^(?:author|artist|writer|creator|by)\s*:\s*", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")

_FIELD_PLURAL = {
    "author": "authors",
    "tag": "tags",
    "genre": "genres",
    "mood": "moods",
    "publisher": "publishers",
    "language": "languages",
}


def _split_target_values(target_value: Optional[str]) -> List[str]:
    """Splits a comma-separated target value string into deduplicated non-empty strings."""
    if not target_value:
        return []
    return _dedupe_strings([part.strip() for part in str(target_value).split(",")])


def validate_condition_payload(cond: Any) -> Dict[str, str]:
    """Validates and normalizes a single extra AND condition object on a metadata rule."""
    if not isinstance(cond, dict):
        raise ValueError("Each condition must be an object")

    sf = str(cond.get("source_field") or "").strip().lower()
    if sf not in VALID_FIELDS:
        raise ValueError(f"condition source_field must be one of {VALID_FIELDS}")

    mt = str(cond.get("match_type") or "case_insensitive").strip().lower()
    if mt not in VALID_MATCH_TYPES:
        raise ValueError(f"condition match_type must be one of {VALID_MATCH_TYPES}")

    if mt in DYNAMIC_AUTHOR_MATCH_TYPES and sf == "author":
        raise ValueError("Dynamic author match types cannot be used when condition source_field is 'author'")

    mp = str(cond.get("match_pattern") or "").strip()
    if not mp:
        if mt in (*DYNAMIC_AUTHOR_MATCH_TYPES, "not_exists"):
            mp = "*"
        else:
            raise ValueError("condition match_pattern cannot be empty")

    if mt == "regex":
        try:
            re.compile(mp, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid condition regular expression: {exc}") from exc

    return {
        "source_field": sf,
        "match_type": mt,
        "match_pattern": mp,
    }


def validate_rule_payload(data: Dict[str, Any], partial: bool = False) -> Dict[str, Any]:
    """
    Validates and normalizes a metadata rule payload.
    Raises ValueError with a descriptive message if invalid.
    """
    cleaned: Dict[str, Any] = {}

    if not partial or "name" in data:
        cleaned["name"] = str(data.get("name") or "").strip()

    if not partial or "enabled" in data:
        cleaned["enabled"] = bool(data.get("enabled", True))

    if "position" in data and data["position"] is not None:
        try:
            cleaned["position"] = int(data["position"])
        except (ValueError, TypeError) as exc:
            raise ValueError("position must be an integer") from exc

    if not partial or "source_field" in data:
        sf = str(data.get("source_field") or "").strip().lower()
        if sf not in VALID_FIELDS:
            raise ValueError(f"source_field must be one of {VALID_FIELDS}")
        cleaned["source_field"] = sf

    if not partial or "match_type" in data:
        mt = str(data.get("match_type") or "case_insensitive").strip().lower()
        if mt not in VALID_MATCH_TYPES:
            raise ValueError(f"match_type must be one of {VALID_MATCH_TYPES}")
        cleaned["match_type"] = mt

    if not partial or "match_pattern" in data:
        mp = str(data.get("match_pattern") or "").strip()
        if not mp:
            if cleaned.get("match_type") in (*DYNAMIC_AUTHOR_MATCH_TYPES, "not_exists"):
                mp = "*"
            else:
                raise ValueError("match_pattern cannot be empty")
        cleaned["match_pattern"] = mp

    if not partial or "action" in data:
        act = str(data.get("action") or "").strip().lower()
        if act not in VALID_ACTIONS:
            raise ValueError(f"action must be one of {VALID_ACTIONS}")
        cleaned["action"] = act

    if "target_field" in data:
        tf_raw = data.get("target_field")
        tf = str(tf_raw).strip().lower() if tf_raw else None
        if tf is not None and tf not in VALID_TAXONOMY_FIELDS:
            raise ValueError(f"target_field must be one of {VALID_TAXONOMY_FIELDS}")
        cleaned["target_field"] = tf
    elif not partial:
        cleaned["target_field"] = None

    if "target_value" in data:
        tv_raw = data.get("target_value")
        tv = str(tv_raw).strip() if tv_raw is not None else None
        cleaned["target_value"] = tv if tv else None
    elif not partial:
        cleaned["target_value"] = None

    if "age_rating" in data:
        ar_raw = data.get("age_rating")
        if ar_raw is None or ar_raw == "":
            cleaned["age_rating"] = None
        elif isinstance(ar_raw, bool):
            raise ValueError("age_rating must be a non-negative integer")
        else:
            try:
                ar_int = int(ar_raw)
            except (ValueError, TypeError) as exc:
                raise ValueError("age_rating must be a non-negative integer") from exc
            if ar_int < 0:
                raise ValueError("age_rating must be >= 0")
            cleaned["age_rating"] = ar_int
    elif not partial:
        cleaned["age_rating"] = None

    if "content_rating" in data:
        cr_raw = data.get("content_rating")
        if cr_raw is None or (isinstance(cr_raw, str) and not cr_raw.strip()):
            cleaned["content_rating"] = None
        elif isinstance(cr_raw, bool):
            raise ValueError(f"content_rating must be one of {VALID_CONTENT_RATINGS}")
        else:
            cr_norm = str(cr_raw).strip().upper()
            if cr_norm not in VALID_CONTENT_RATINGS:
                raise ValueError(f"content_rating must be one of {VALID_CONTENT_RATINGS}")
            cleaned["content_rating"] = cr_norm
    elif not partial:
        cleaned["content_rating"] = None

    if not partial or "age_rating_mode" in data:
        arm = str(data.get("age_rating_mode") or "max").strip().lower()
        if arm not in VALID_AGE_RATING_MODES:
            raise ValueError(f"age_rating_mode must be one of {VALID_AGE_RATING_MODES}")
        cleaned["age_rating_mode"] = arm

    if "library_id" in data:
        lib_raw = data.get("library_id")
        if lib_raw is None or lib_raw == "":
            cleaned["library_id"] = None
        else:
            try:
                cleaned["library_id"] = int(lib_raw)
            except (ValueError, TypeError) as exc:
                raise ValueError("library_id must be an integer or null") from exc
    elif not partial:
        cleaned["library_id"] = None

    if not partial or "stop_on_match" in data:
        cleaned["stop_on_match"] = bool(data.get("stop_on_match", False))

    if not partial or "conditions" in data:
        raw_conds = data.get("conditions")
        if raw_conds is None:
            cleaned["conditions"] = []
        elif not isinstance(raw_conds, list):
            raise ValueError("conditions must be a list")
        else:
            cleaned["conditions"] = [validate_condition_payload(c) for c in raw_conds]

    # Cross-field validation when action/match_type are present
    effective_mt = cleaned.get("match_type")
    effective_mp = cleaned.get("match_pattern")
    if effective_mt in DYNAMIC_AUTHOR_MATCH_TYPES and cleaned.get("source_field") == "author":
        raise ValueError("Dynamic author match types cannot be used when source_field is 'author'")
    if effective_mt == "regex" and effective_mp is not None:
        try:
            re.compile(effective_mp, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid regular expression: {exc}") from exc

    effective_act = cleaned.get("action")
    if effective_mt == "not_exists" and effective_act not in CONDITIONAL_ACTIONS:
        raise ValueError(
            "match_type 'not_exists' can only be used with conditional actions (add_to, remove_from, set_age_rating)"
        )
    if effective_act == "alias":
        if not partial and not cleaned.get("target_value"):
            raise ValueError("target_value is required for alias action")
        if "target_value" in cleaned and not cleaned["target_value"]:
            raise ValueError("target_value is required for alias action")
    elif effective_act in ("copy_to", "move_to"):
        if cleaned.get("source_field") == "description":
            raise ValueError(f"{effective_act} is not supported for description rules")
        if not partial and not cleaned.get("target_field"):
            raise ValueError(f"target_field is required for {effective_act} action")
        if cleaned.get("target_field") and cleaned.get("source_field") and cleaned["target_field"] == cleaned["source_field"]:
            raise ValueError("target_field must differ from source_field for copy_to/move_to")
    elif effective_act in ("add_to", "remove_from"):
        if not partial and not cleaned.get("target_field"):
            raise ValueError(f"target_field is required for {effective_act} action")
        if (not partial or "target_value" in cleaned) and not _split_target_values(cleaned.get("target_value")):
            raise ValueError(f"target_value is required for {effective_act} action")
    elif effective_act == "set_age_rating":
        if not partial and cleaned.get("age_rating") is None and cleaned.get("content_rating") is None:
            raise ValueError("age_rating or content_rating is required for set_age_rating action")

    return cleaned


def _compile_rule_regex(rule: Dict[str, Any]) -> Optional[re.Pattern]:
    if str(rule.get("match_type") or "").lower() != "regex":
        return None
    pattern = str(rule.get("match_pattern") or "")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return None


def _normalize_author_variants(name: str) -> Set[str]:
    raw = str(name or "").strip()
    if not raw:
        return set()
    stripped = _AUTHOR_PREFIX_RE.sub("", raw).strip()
    variants: Set[str] = set()
    for candidate in (raw, stripped):
        norm = _WHITESPACE_RE.sub(" ", candidate).strip().lower()
        if not norm:
            continue
        variants.add(norm)
        if "," in norm:
            parts = [p.strip() for p in norm.split(",")]
            if len(parts) == 2 and parts[0] and parts[1]:
                variants.add(f"{parts[1]} {parts[0]}")
    return variants


def build_author_variant_set(names: Iterable[str]) -> Set[str]:
    """Builds a normalized set of author name variants (case/whitespace/Last, First/prefixes)."""
    variants: Set[str] = set()
    for n in names:
        variants.update(_normalize_author_variants(n))
    return variants


def _value_matches_author_set(value: str, author_variants: Set[str]) -> bool:
    if not author_variants or not value:
        return False
    return bool(_normalize_author_variants(value) & author_variants)


def build_catalog_author_variants_by_lib(
    books_iter: Iterable[Tuple[int, Dict[str, Any]]],
) -> Dict[Optional[int], Set[str]]:
    """
    Precomputes normalized author variant sets globally (key `None`) and per `library_id`
    from an iterable of `(library_id, raw_book_dict)` tuples.
    """
    by_lib: Dict[Optional[int], Set[str]] = {None: set()}
    for lib_id, raw_book in books_iter:
        names = [a["name"] for a in extract_authors_data(raw_book) if a.get("name")]
        if not names:
            continue
        variants = build_author_variant_set(names)
        by_lib[None].update(variants)
        by_lib.setdefault(int(lib_id), set()).update(variants)
    return by_lib


def _match_and_substitute(
    value: str,
    match_type: str,
    pattern: str,
    compiled_re: Optional[re.Pattern],
    target_value: Optional[str],
    dynamic_author_variants: Optional[Set[str]] = None,
    pattern_lower: Optional[str] = None,
) -> Tuple[bool, str]:
    pat_lower = pattern_lower if pattern_lower is not None else pattern.lower()
    if match_type in DYNAMIC_AUTHOR_MATCH_TYPES:
        matched = bool(dynamic_author_variants and _value_matches_author_set(value, dynamic_author_variants))
    elif match_type == "exact":
        matched = value == pattern
    elif match_type == "contains":
        matched = pat_lower in value.lower()
    elif match_type == "regex":
        if compiled_re is None:
            return False, value
        matched = bool(compiled_re.search(value))
        if matched and target_value:
            try:
                return True, compiled_re.sub(target_value, value).strip()
            except re.error:
                return True, target_value
    else:
        # case_insensitive (default)
        matched = value.lower() == pat_lower

    if not matched:
        return False, value
    return True, (target_value if target_value else value)


def _dedupe_strings(items: List[str]) -> List[str]:
    result: List[str] = []
    seen = set()
    for item in items:
        s = str(item or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            result.append(s)
    return result


def _dedupe_authors(items: List[Dict[str, str]]) -> List[Dict[str, str]]:
    result: List[Dict[str, str]] = []
    seen = set()
    for item in items:
        name = str(item.get("name") or "").strip()
        role = str(item.get("role") or "writer").strip() or "writer"
        if name:
            key = (name.lower(), role.lower())
            if key not in seen:
                seen.add(key)
                result.append({"name": name, "role": role})
    return result


_CASE_FIELD_MAP: Tuple[Tuple[str, str], ...] = (
    ("tag", "tags"),
    ("genre", "genres"),
    ("mood", "moods"),
    ("publisher", "publisher"),
    ("language", "language"),
    ("author", "authors"),
)
_CAPITALIZE_FIRST_RE = re.compile(r"([A-Za-zÀ-ÖØ-öø-ÿ])")
_TITLE_WORD_RE = re.compile(r"(^|[\s\-/(\[])([A-Za-zÀ-ÖØ-öø-ÿ])")


def transform_taxonomy_case(value: str, mode: str) -> str:
    """Applies automatic casing normalization to a taxonomy string."""
    if not value:
        return value
    m = str(mode or "none").strip().lower()
    if m == "lowercase":
        return value.lower()
    if m == "uppercase":
        return value.upper()
    if m == "capitalize":
        return _CAPITALIZE_FIRST_RE.sub(lambda match: match.group(1).upper(), value.lower(), count=1)
    if m == "title":
        return _TITLE_WORD_RE.sub(lambda match: match.group(1) + match.group(2).upper(), value.lower())
    return value


def _extract_isbn10(raw_book: Dict[str, Any]) -> str:
    if not isinstance(raw_book, dict):
        return ""
    meta = raw_book.get("metadata") if isinstance(raw_book.get("metadata"), dict) else {}
    raw_val = meta.get("isbn10") or raw_book.get("isbn10") or ""
    return str(raw_val).strip()


def has_active_taxonomy_normalization(
    case_modes: Optional[Dict[str, str]] = None,
    merge_case_duplicates: Optional[bool] = None,
    clear_isbn10: Optional[bool] = None,
) -> bool:
    """Returns True if any automatic casing mode, case-duplicate merging, or ISBN-10 clearing is enabled."""
    eff_modes = normalize_taxonomy_case_modes(
        settings.metadata_taxonomy_case_modes if case_modes is None else case_modes
    )
    eff_merge = (
        bool(settings.metadata_merge_case_duplicates)
        if merge_case_duplicates is None
        else bool(merge_case_duplicates)
    )
    eff_clear_isbn10 = (
        bool(settings.metadata_clear_isbn10)
        if clear_isbn10 is None
        else bool(clear_isbn10)
    )
    return eff_merge or eff_clear_isbn10 or any(v != "none" for v in eff_modes.values())


def _raw_field_has_case_dups(raw_book: Dict[str, Any], field_names: Tuple[str, ...]) -> bool:
    if not isinstance(raw_book, dict):
        return False
    meta = raw_book.get("metadata") if isinstance(raw_book.get("metadata"), dict) else {}
    seen_lower: Set[str] = set()
    for key in field_names:
        for container in (meta, raw_book):
            source = container.get(key)
            candidates: List[Any] = []
            if isinstance(source, list):
                candidates = source
            elif isinstance(source, str) and source.strip():
                candidates = [p.strip() for p in re.split(r"[,;]", source) if p.strip()]
            for item in candidates:
                val = ""
                if isinstance(item, str):
                    val = item.strip()
                elif isinstance(item, dict) and item.get("name"):
                    val = str(item["name"]).strip()
                if not val:
                    continue
                low = val.lower()
                if low in seen_lower:
                    return True
                seen_lower.add(low)
    return False


def _has_raw_list_case_duplicates(raw_book: Dict[str, Any]) -> Set[str]:
    """Detects raw upstream list fields containing multiple entries colliding case-insensitively."""
    dup_fields: Set[str] = set()
    if _raw_field_has_case_dups(raw_book, ("tags", "tag", "keywords")):
        dup_fields.add("tags")
    if _raw_field_has_case_dups(raw_book, ("genres", "categories", "category", "genre")):
        dup_fields.add("genres")
    if _raw_field_has_case_dups(raw_book, ("moods", "mood")):
        dup_fields.add("moods")
    # Authors preserve role tuples (same name with writer vs artist is valid)
    if isinstance(raw_book, dict):
        meta = raw_book.get("metadata") if isinstance(raw_book.get("metadata"), dict) else {}
        seen_auth: Set[Tuple[str, str]] = set()
        found_auth_dup = False
        for key in ("authors", "author"):
            for container in (meta, raw_book):
                source = container.get(key)
                candidates: List[Any] = []
                if isinstance(source, list):
                    candidates = source
                elif isinstance(source, str) and source.strip():
                    candidates = [p.strip() for p in source.split(",") if p.strip()]
                elif isinstance(source, dict):
                    candidates = [source]
                for item in candidates:
                    name = ""
                    role = "writer"
                    if isinstance(item, str):
                        name = item.strip()
                    elif isinstance(item, dict):
                        name = str(item.get("name") or "").strip()
                        role = str(item.get("role") or "writer").strip() or "writer"
                    if not name:
                        continue
                    akey = (name.lower(), role.lower())
                    if akey in seen_auth:
                        found_auth_dup = True
                        break
                    seen_auth.add(akey)
                if found_auth_dup:
                    break
            if found_auth_dup:
                break
        if found_auth_dup:
            dup_fields.add("authors")
    return dup_fields


def _canonical_case_rank(variant: str, count: int, snap_key: str) -> Tuple[int, int, str]:
    is_mixed = any(c.isupper() for c in variant) and any(c.islower() for c in variant)
    is_lower = variant == variant.lower()
    if snap_key == "language":
        # Prefer standard lowercase language codes (e.g. 'en') on ties
        style_rank = 0 if is_lower else (1 if is_mixed else 2)
    else:
        # Prefer mixed-case (e.g. 'Fantasy') > lowercase > ALL-CAPS on ties
        style_rank = 0 if is_mixed else (1 if is_lower else 2)
    return (-count, style_rank, variant)


def _select_canonical_case_map(
    counts: Dict[str, Dict[str, Dict[str, int]]],
) -> Dict[str, Dict[str, str]]:
    result: Dict[str, Dict[str, str]] = {}
    for snap_key, by_lower in counts.items():
        field_map: Dict[str, str] = {}
        for low_key, variant_counts in by_lower.items():
            if len(variant_counts) < 2:
                continue
            best_variant = min(
                variant_counts.items(),
                key=lambda kv: _canonical_case_rank(kv[0], kv[1], snap_key),
            )[0]
            field_map[low_key] = best_variant
        if field_map:
            result[snap_key] = field_map
    return result


def accumulate_case_counts(
    counts: Dict[str, Dict[str, Dict[str, int]]],
    snap: Dict[str, Any],
    case_modes: Dict[str, str],
) -> None:
    """Accumulates dominant casing counts from a single book snapshot into `counts`."""
    if not isinstance(snap, dict):
        return
    for singular, snap_key in _CASE_FIELD_MAP:
        if case_modes.get(singular, "none") != "none":
            continue
        field_buckets = counts.setdefault(snap_key, {})
        if snap_key in ("publisher", "language"):
            val = str(snap.get(snap_key) or "").strip()
            if val:
                low = val.lower()
                vmap = field_buckets.setdefault(low, {})
                vmap[val] = vmap.get(val, 0) + 1
        elif snap_key == "authors":
            for auth in snap.get("authors") or ():
                val = str(auth.get("name") or "").strip() if isinstance(auth, dict) else str(auth or "").strip()
                if val:
                    low = val.lower()
                    vmap = field_buckets.setdefault(low, {})
                    vmap[val] = vmap.get(val, 0) + 1
        else:
            for raw_v in snap.get(snap_key) or ():
                val = str(raw_v or "").strip()
                if val:
                    low = val.lower()
                    vmap = field_buckets.setdefault(low, {})
                    vmap[val] = vmap.get(val, 0) + 1


def finalize_case_canonical_map(
    counts: Dict[str, Dict[str, Dict[str, int]]],
) -> Dict[str, Dict[str, str]]:
    """Finalizes streaming casing counts into a canonical lowercase->dominant map."""
    return _select_canonical_case_map(counts)


def build_case_canonical_map(
    snapshots: Iterable[Dict[str, Any]],
    case_modes: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, str]]:
    """
    Computes the dominant canonical casing per lowercase key across book snapshots
    for each taxonomy field whose explicit case mode is `'none'`.
    """
    eff_modes = normalize_taxonomy_case_modes(
        settings.metadata_taxonomy_case_modes if case_modes is None else case_modes
    )
    counts: Dict[str, Dict[str, Dict[str, int]]] = {}
    for snap in snapshots:
        accumulate_case_counts(counts, snap, eff_modes)
    return _select_canonical_case_map(counts)


def build_case_canonical_map_from_counts(
    counts_by_kind: Dict[str, List[Dict[str, Any]]],
    case_modes: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, str]]:
    """Builds canonical casing map from `Database.get_all_taxonomy_counts(kind)` rows."""
    eff_modes = normalize_taxonomy_case_modes(
        settings.metadata_taxonomy_case_modes if case_modes is None else case_modes
    )
    counts: Dict[str, Dict[str, Dict[str, int]]] = {}
    for singular, snap_key in _CASE_FIELD_MAP:
        if eff_modes.get(singular, "none") != "none":
            continue
        rows = counts_by_kind.get(singular) or []
        if not rows:
            continue
        field_buckets = counts.setdefault(snap_key, {})
        for row in rows:
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            cnt = int(row.get("count") or 0)
            low = name.lower()
            vmap = field_buckets.setdefault(low, {})
            vmap[name] = vmap.get(name, 0) + max(1, cnt)
    return _select_canonical_case_map(counts)


def _apply_normalization_to_state(
    state: Dict[str, Any],
    case_modes: Dict[str, str],
    case_canonical_map: Optional[Dict[str, Dict[str, str]]] = None,
) -> None:
    """Applies per-field casing transformation and/or canonical case-duplicate mapping in place."""
    cmap = case_canonical_map or {}
    for singular, snap_key in _CASE_FIELD_MAP:
        mode = case_modes.get(singular, "none")
        field_cmap = cmap.get(snap_key) if mode == "none" else None
        if mode == "none" and not field_cmap:
            continue

        if singular in ("publisher", "language"):
            cur_val = state.get(singular) or ""
            if cur_val:
                if mode != "none":
                    state[singular] = transform_taxonomy_case(cur_val, mode)
                elif field_cmap:
                    state[singular] = field_cmap.get(cur_val.lower(), cur_val)
        elif singular == "author":
            new_auths: List[Dict[str, str]] = []
            for item in state.get("author") or []:
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                if mode != "none":
                    new_name = transform_taxonomy_case(name, mode)
                elif field_cmap:
                    new_name = field_cmap.get(name.lower(), name)
                else:
                    new_name = name
                new_auths.append({"name": new_name, "role": item.get("role", "writer")})
            state["author"] = _dedupe_authors(new_auths)
        else:
            new_vals: List[str] = []
            for raw_v in state.get(singular) or []:
                val = str(raw_v or "").strip()
                if not val:
                    continue
                if mode != "none":
                    new_vals.append(transform_taxonomy_case(val, mode))
                elif field_cmap:
                    new_vals.append(field_cmap.get(val.lower(), val))
                else:
                    new_vals.append(val)
            state[singular] = _dedupe_strings(new_vals)


_DESC_NEWLINE_BREAK_RE = re.compile(
    r"(?:<br\s*/?>[ \t]*)*(?:\r\n|\r|\n)+(?:[ \t]*<br\s*/?>)*",
    re.IGNORECASE,
)


def format_description_for_grimmory(description: str) -> str:
    """Replaces newline sequences with `<br/><br/>` for Grimmory's HTML description renderer."""
    if not description:
        return ""
    text = str(description).strip()
    if not text:
        return ""
    return _DESC_NEWLINE_BREAK_RE.sub("<br/><br/>", text)


def build_grimmory_writeback_payload(
    upstream_raw: Dict[str, Any],
    before: Dict[str, Any],
    after: Dict[str, Any],
    force_fields: Optional[Set[str]] = None,
) -> Tuple[Dict[str, Any], Dict[str, bool]]:
    """
    Computes the minimal Grimmory `PUT /api/v1/books/{id}/metadata` payload and
    `clearFlags` for fields modified by rules (authors, tags, categories/genres,
    moods, description, ageRating).
    Returns ({}, {}) if no Grimmory-writable field changed.
    """
    payload_meta: Dict[str, Any] = {}
    clear_flags: Dict[str, bool] = {}
    forced = force_fields or set()

    before_auth_names = [a["name"] for a in before["authors"]]
    after_auth_names = [a["name"] for a in after["authors"]]
    if before_auth_names != after_auth_names or ("authors" in forced and after_auth_names):
        if after_auth_names:
            payload_meta["authors"] = after_auth_names
        else:
            payload_meta["authors"] = []
            clear_flags["authors"] = True

    if before["moods"] != after["moods"] or ("moods" in forced and after["moods"]):
        if after["moods"]:
            payload_meta["moods"] = list(after["moods"])
        else:
            payload_meta["moods"] = []
            clear_flags["moods"] = True

    if before["tags"] != after["tags"] or ("tags" in forced and after["tags"]):
        if after["tags"]:
            payload_meta["tags"] = list(after["tags"])
        else:
            payload_meta["tags"] = []
            clear_flags["tags"] = True

    # Upstream Grimmory BookMetadata stores genres in `categories`
    if before["genres"] != after["genres"] or ("genres" in forced and after["genres"]):
        if after["genres"]:
            payload_meta["categories"] = list(after["genres"])
        else:
            payload_meta["categories"] = []
            clear_flags["categories"] = True

    before_desc = before.get("description", "")
    after_desc = after.get("description", "")
    formatted_after = format_description_for_grimmory(after_desc) if after_desc else ""
    desc_changed = (before_desc != after_desc) and (before_desc != formatted_after)
    if desc_changed or ("description" in forced and before_desc != formatted_after):
        payload_meta["description"] = formatted_after
        if not formatted_after:
            clear_flags["description"] = True

    if before.get("publisher", "") != after.get("publisher", ""):
        new_pub = after.get("publisher", "")
        if new_pub:
            payload_meta["publisher"] = new_pub
        else:
            payload_meta["publisher"] = ""
            clear_flags["publisher"] = True

    if before.get("language", "") != after.get("language", ""):
        new_lang = after.get("language", "")
        if new_lang:
            payload_meta["language"] = new_lang
        else:
            payload_meta["language"] = ""
            clear_flags["language"] = True

    if before.get("age_rating") != after.get("age_rating"):
        if after.get("age_rating") is not None:
            payload_meta["ageRating"] = after["age_rating"]
        else:
            clear_flags["ageRating"] = True

    if before.get("content_rating") != after.get("content_rating"):
        if after.get("content_rating") is not None:
            payload_meta["contentRating"] = after["content_rating"]
        else:
            clear_flags["contentRating"] = True

    if before.get("isbn10", "") != after.get("isbn10", "") and not after.get("isbn10", ""):
        payload_meta["isbn10"] = ""
        clear_flags["isbn10"] = True

    return payload_meta, clear_flags


def merge_writeback_into_upstream(
    upstream_dict: Dict[str, Any],
    writeback_metadata: Dict[str, Any],
    writeback_clear_flags: Optional[Dict[str, bool]] = None,
) -> Dict[str, Any]:
    """Returns a copy of `upstream_dict` updated with fields pushed back to Grimmory."""
    updated_up = dict(upstream_dict) if isinstance(upstream_dict, dict) else {}
    orig_meta = updated_up.get("metadata")
    up_meta = dict(orig_meta) if isinstance(orig_meta, dict) else {}
    updated_up["metadata"] = up_meta
    for k, v in writeback_metadata.items():
        up_meta[k] = v
        if k in ("tags", "authors", "moods"):
            updated_up.pop(k, None)
        elif k == "categories":
            for stale_g in ("genres", "genre", "category"):
                up_meta.pop(stale_g, None)
            for top_g in ("categories", "category", "genres", "genre"):
                updated_up.pop(top_g, None)
        elif k == "ageRating":
            updated_up.pop("ageRating", None)
            updated_up.pop("age_rating", None)
        elif k == "contentRating":
            updated_up.pop("contentRating", None)
            updated_up.pop("content_rating", None)
        elif k == "description":
            up_meta.pop("summary", None)
            up_meta.pop("synopsis", None)
            for top_k in ("description", "summary", "synopsis"):
                updated_up.pop(top_k, None)
        elif k == "publisher":
            up_meta.pop("publishers", None)
            up_meta.pop("imprint", None)
            for top_p in ("publisher", "publishers", "imprint"):
                updated_up.pop(top_p, None)
        elif k == "language":
            updated_up.pop("language", None)
        elif k in ("isbn13", "isbn10", "publishedDate"):
            updated_up.pop(k, None)
    if writeback_clear_flags and writeback_clear_flags.get("ageRating"):
        up_meta.pop("ageRating", None)
        up_meta.pop("age_rating", None)
        updated_up.pop("ageRating", None)
        updated_up.pop("age_rating", None)
    if writeback_clear_flags and writeback_clear_flags.get("contentRating"):
        up_meta.pop("contentRating", None)
        up_meta.pop("content_rating", None)
        updated_up.pop("contentRating", None)
        updated_up.pop("content_rating", None)
    if writeback_clear_flags and writeback_clear_flags.get("publisher"):
        for pub_k in ("publisher", "publishers", "imprint"):
            up_meta.pop(pub_k, None)
            updated_up.pop(pub_k, None)
    if writeback_clear_flags and writeback_clear_flags.get("language"):
        up_meta.pop("language", None)
        updated_up.pop("language", None)
    if writeback_clear_flags and writeback_clear_flags.get("isbn10"):
        up_meta.pop("isbn10", None)
        updated_up.pop("isbn10", None)
    return updated_up


def _evaluate_description_rule(
    description: str,
    match_type: str,
    pattern: str,
    compiled_re: Optional[re.Pattern],
    action: str,
    target_value: Optional[str],
    dynamic_author_variants: Optional[Set[str]] = None,
    pattern_lower: Optional[str] = None,
) -> Tuple[bool, str]:
    """Evaluates a single rule line-by-line against a book description."""
    if not description:
        return False, description

    normalized = description.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    new_lines: List[str] = []
    matched_any = False
    pat_lower = pattern_lower if pattern_lower is not None else pattern.lower()

    for line in lines:
        if match_type in DYNAMIC_AUTHOR_MATCH_TYPES:
            matched = bool(dynamic_author_variants and _value_matches_author_set(line, dynamic_author_variants))
        elif match_type == "exact":
            matched = line.strip() == pattern
        elif match_type == "contains":
            matched = pat_lower in line.lower()
        elif match_type == "regex":
            matched = bool(compiled_re is not None and compiled_re.search(line))
        else:
            matched = line.strip().lower() == pat_lower

        if not matched:
            new_lines.append(line)
            continue

        matched_any = True
        if action == "remove":
            continue
        elif action == "alias":
            rep = target_value or ""
            if match_type == "regex" and compiled_re is not None:
                try:
                    new_lines.append(compiled_re.sub(rep, line))
                except re.error:
                    new_lines.append(rep)
            elif match_type == "contains":
                new_lines.append(re.sub(re.escape(pattern), lambda _: rep, line, flags=re.IGNORECASE))
            else:
                new_lines.append(rep)
        else:
            new_lines.append(line)

    if not matched_any or action not in ("remove", "alias"):
        return matched_any, description

    joined = "\n".join(new_lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined).strip()
    return True, joined


@dataclass(frozen=True, slots=True)
class CompiledCondition:
    """Pre-normalized extra AND condition compiled once for catalog batch evaluation."""

    source_field: str
    match_type: str
    pattern: str
    pattern_lower: str
    compiled_re: Optional[re.Pattern]


@dataclass(frozen=True, slots=True)
class CompiledRule:
    """Pre-normalized, pre-compiled representation of an enabled metadata rule."""

    rule_id: Optional[int]
    source_field: str
    match_type: str
    pattern: str
    pattern_lower: str
    action: str
    target_field: Optional[str]
    target_value: Optional[str]
    target_values: Tuple[str, ...]
    remove_set: FrozenSet[str]
    compiled_re: Optional[re.Pattern]
    age_rating: Optional[int]
    content_rating: Optional[str]
    age_rating_mode: str
    library_id: Optional[int]
    stop_on_match: bool
    conditions: Tuple[CompiledCondition, ...] = ()


def compile_rules(rules: Iterable[Dict[str, Any]]) -> List[CompiledRule]:
    """Compiles and normalizes active metadata rules once for reuse across a catalog batch."""
    compiled: List[CompiledRule] = []
    for rule in rules:
        if not rule.get("enabled", True):
            continue
        source_field = str(rule.get("source_field") or "").lower()
        match_type = str(rule.get("match_type") or "case_insensitive").lower()
        pattern = str(rule.get("match_pattern") or "")
        action = str(rule.get("action") or "").lower()

        if source_field not in VALID_FIELDS:
            continue
        if not pattern and match_type not in (*DYNAMIC_AUTHOR_MATCH_TYPES, "not_exists"):
            continue
        if match_type == "not_exists" and action not in CONDITIONAL_ACTIONS:
            continue

        target_field = str(rule.get("target_field") or "").lower() or None
        target_value = rule.get("target_value")
        target_values = tuple(_split_target_values(target_value)) if action in ("add_to", "remove_from") else ()
        remove_set = frozenset(v.lower() for v in target_values) if action == "remove_from" else frozenset()

        ar_raw = rule.get("age_rating")
        age_rating: Optional[int] = None
        if ar_raw is not None and not isinstance(ar_raw, bool) and ar_raw != "":
            try:
                age_rating = int(ar_raw)
            except (ValueError, TypeError):
                age_rating = None

        cr_raw = rule.get("content_rating")
        content_rating = str(cr_raw).strip().upper() if isinstance(cr_raw, str) and cr_raw.strip() else None

        lib_raw = rule.get("library_id")
        library_id = int(lib_raw) if lib_raw is not None else None
        rid_raw = rule.get("id")
        rule_id = int(rid_raw) if rid_raw is not None else None

        compiled_conds: List[CompiledCondition] = []
        raw_conds = rule.get("conditions") or ()
        if isinstance(raw_conds, list):
            for cond in raw_conds:
                if not isinstance(cond, dict):
                    continue
                c_sf = str(cond.get("source_field") or "").lower()
                c_mt = str(cond.get("match_type") or "case_insensitive").lower()
                c_mp = str(cond.get("match_pattern") or "")
                if c_sf not in VALID_FIELDS or c_mt not in VALID_MATCH_TYPES:
                    continue
                if c_mt in DYNAMIC_AUTHOR_MATCH_TYPES and c_sf == "author":
                    continue
                if not c_mp:
                    if c_mt in (*DYNAMIC_AUTHOR_MATCH_TYPES, "not_exists"):
                        c_mp = "*"
                    else:
                        continue
                compiled_conds.append(
                    CompiledCondition(
                        source_field=c_sf,
                        match_type=c_mt,
                        pattern=c_mp,
                        pattern_lower=c_mp.lower(),
                        compiled_re=_compile_rule_regex(cond),
                    )
                )

        compiled.append(
            CompiledRule(
                rule_id=rule_id,
                source_field=source_field,
                match_type=match_type,
                pattern=pattern,
                pattern_lower=pattern.lower(),
                action=action,
                target_field=target_field,
                target_value=target_value,
                target_values=target_values,
                remove_set=remove_set,
                compiled_re=_compile_rule_regex(rule),
                age_rating=age_rating,
                content_rating=content_rating,
                age_rating_mode=str(rule.get("age_rating_mode") or "max").lower(),
                library_id=library_id,
                stop_on_match=bool(rule.get("stop_on_match")),
                conditions=tuple(compiled_conds),
            )
        )
    return compiled


def rules_need_catalog_authors(compiled_rules: Iterable[CompiledRule]) -> bool:
    """Returns True if any rule or extra condition uses `matches_any_author`."""
    return any(
        cr.match_type == "matches_any_author"
        or any(c.match_type == "matches_any_author" for c in cr.conditions)
        for cr in compiled_rules
    )


def _evaluate_not_exists_fields(state: Dict[str, Any], source_field: str, pattern: str) -> bool:
    pat_check = pattern.strip()
    pat_lower = pat_check.lower()
    is_empty_check = pat_check in ("", "*")
    if source_field == "description":
        return (not state["description"].strip()) if is_empty_check else (pat_lower not in state["description"].lower())
    if source_field in ("publisher", "language"):
        val = state[source_field]
        return (not val.strip()) if is_empty_check else (val.strip().lower() != pat_lower)
    if source_field == "author":
        if is_empty_check:
            return len(state["author"]) == 0
        return not any(a["name"].strip().lower() == pat_lower for a in state["author"])
    if is_empty_check:
        return len(state[source_field]) == 0
    return not any(v.strip().lower() == pat_lower for v in state[source_field])


def _evaluate_not_exists(state: Dict[str, Any], crule: CompiledRule) -> bool:
    return _evaluate_not_exists_fields(state, crule.source_field, crule.pattern)


def _resolve_dynamic_author_variants(
    match_type: str,
    library_id: Optional[int],
    before_authors: List[Dict[str, str]],
    current_authors: List[Dict[str, str]],
    catalog_author_variants: Optional[Set[str]],
    catalog_authors_by_lib: Optional[Dict[Optional[int], Set[str]]],
) -> Optional[Set[str]]:
    if match_type == "matches_book_authors":
        author_names = [a["name"] for a in before_authors] + [a["name"] for a in current_authors]
        return build_author_variant_set(author_names)
    if match_type == "matches_any_author":
        if catalog_authors_by_lib is not None:
            return catalog_authors_by_lib.get(library_id, set())
        if catalog_author_variants is not None:
            return catalog_author_variants
        author_names = [a["name"] for a in before_authors] + [a["name"] for a in current_authors]
        return build_author_variant_set(author_names)
    return None


def _evaluate_condition_predicate(
    state: Dict[str, Any],
    cond: CompiledCondition,
    before_authors: List[Dict[str, str]],
    rule_library_id: Optional[int],
    catalog_author_variants: Optional[Set[str]],
    catalog_authors_by_lib: Optional[Dict[Optional[int], Set[str]]],
) -> bool:
    """Evaluates a single extra AND condition without mutating state."""
    if cond.match_type == "not_exists":
        return _evaluate_not_exists_fields(state, cond.source_field, cond.pattern)

    dyn_variants = _resolve_dynamic_author_variants(
        cond.match_type,
        rule_library_id,
        before_authors,
        state["author"],
        catalog_author_variants,
        catalog_authors_by_lib,
    )
    sf = cond.source_field
    if sf == "description":
        matched, _ = _evaluate_description_rule(
            state["description"],
            cond.match_type,
            cond.pattern,
            cond.compiled_re,
            "add_to",
            None,
            dynamic_author_variants=dyn_variants,
            pattern_lower=cond.pattern_lower,
        )
        return matched
    if sf in ("publisher", "language"):
        if not state[sf]:
            return False
        matched, _ = _match_and_substitute(
            state[sf],
            cond.match_type,
            cond.pattern,
            cond.compiled_re,
            None,
            dynamic_author_variants=dyn_variants,
            pattern_lower=cond.pattern_lower,
        )
        return matched
    if sf == "author":
        if cond.match_type in DYNAMIC_AUTHOR_MATCH_TYPES:
            return False
        return any(
            _match_and_substitute(
                a["name"],
                cond.match_type,
                cond.pattern,
                cond.compiled_re,
                None,
                pattern_lower=cond.pattern_lower,
            )[0]
            for a in state["author"]
        )
    return any(
        _match_and_substitute(
            v,
            cond.match_type,
            cond.pattern,
            cond.compiled_re,
            None,
            dynamic_author_variants=dyn_variants,
            pattern_lower=cond.pattern_lower,
        )[0]
        for v in state[sf]
    )


def _apply_conditional_action(state: Dict[str, Any], crule: CompiledRule) -> None:
    action = crule.action
    tf = crule.target_field
    if action == "add_to" and tf and crule.target_values:
        if tf == "author":
            for v in crule.target_values:
                state["author"].append({"name": v, "role": "writer"})
            state["author"] = _dedupe_authors(state["author"])
        elif tf in ("publisher", "language"):
            state[tf] = crule.target_values[0]
        elif tf in ("tag", "genre", "mood"):
            state[tf].extend(crule.target_values)
            state[tf] = _dedupe_strings(state[tf])
    elif action == "remove_from" and tf and crule.remove_set:
        if tf == "author":
            state["author"] = [a for a in state["author"] if a["name"].strip().lower() not in crule.remove_set]
        elif tf in ("publisher", "language"):
            if state[tf].strip().lower() in crule.remove_set:
                state[tf] = ""
        elif tf in ("tag", "genre", "mood"):
            state[tf] = [v for v in state[tf] if v.strip().lower() not in crule.remove_set]
    elif action == "set_age_rating":
        mode = crule.age_rating_mode
        if crule.age_rating is not None:
            if mode == "overwrite" or state["age_rating"] is None:
                state["age_rating"] = crule.age_rating
            else:
                state["age_rating"] = max(state["age_rating"], crule.age_rating)
        if crule.content_rating:
            if mode == "overwrite" or state["content_rating"] is None:
                state["content_rating"] = crule.content_rating
            else:
                state["content_rating"] = pick_higher_content_rating(state["content_rating"], crule.content_rating)


def _canonicalize_book_raw(
    raw_book: Dict[str, Any],
    before: Dict[str, Any],
    after: Dict[str, Any],
) -> Dict[str, Any]:
    """Returns a shallow-copied raw book dict with canonicalized rule-evaluated metadata."""
    transformed = dict(raw_book) if isinstance(raw_book, dict) else {}
    orig_meta = transformed.get("metadata")
    meta = dict(orig_meta) if isinstance(orig_meta, dict) else {}
    transformed["metadata"] = meta

    meta["authors"] = list(after["authors"])
    meta["tags"] = list(after["tags"])
    meta["genres"] = list(after["genres"])
    meta["moods"] = list(after["moods"])
    if after["publisher"]:
        meta["publisher"] = after["publisher"]
    else:
        meta.pop("publisher", None)
    meta.pop("publishers", None)
    meta.pop("imprint", None)

    if after["language"]:
        meta["language"] = after["language"]
    else:
        meta.pop("language", None)

    if after["description"] != before["description"]:
        meta["description"] = after["description"]
        for stale_desc_key in ("summary", "synopsis"):
            meta.pop(stale_desc_key, None)
        for stale_top_desc_key in ("description", "summary", "synopsis"):
            transformed.pop(stale_top_desc_key, None)

    if after["age_rating"] is not None:
        meta["ageRating"] = after["age_rating"]
    else:
        meta.pop("ageRating", None)
        meta.pop("age_rating", None)

    if after["content_rating"] is not None:
        meta["contentRating"] = after["content_rating"]
        meta.pop("content_rating", None)
    else:
        meta.pop("contentRating", None)
        meta.pop("content_rating", None)

    if before.get("isbn10", "") != after.get("isbn10", "") and not after.get("isbn10", ""):
        meta.pop("isbn10", None)
        transformed.pop("isbn10", None)

    for stale_meta_key in ("author", "tag", "keywords", "categories", "category", "genre", "mood"):
        meta.pop(stale_meta_key, None)
    for stale_top_key in (
        "authors", "author", "tags", "tag", "keywords", "categories", "category",
        "genres", "genre", "moods", "mood", "publisher", "publishers", "imprint", "language",
        "ageRating", "age_rating", "contentRating", "content_rating",
    ):
        transformed.pop(stale_top_key, None)
    return transformed


def evaluate_book_rules(
    raw_book: Dict[str, Any],
    library_id: int,
    rules: List[Dict[str, Any]],
    catalog_author_variants: Optional[Set[str]] = None,
    catalog_authors_by_lib: Optional[Dict[Optional[int], Set[str]]] = None,
    compiled_rules: Optional[List[CompiledRule]] = None,
    case_modes: Optional[Dict[str, str]] = None,
    case_canonical_map: Optional[Dict[str, Dict[str, str]]] = None,
    merge_case_duplicates: Optional[bool] = None,
    clear_isbn10: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Evaluates ordered metadata rules against a single book's raw metadata dictionary.
    Does not mutate `raw_book` in place; returns a transformed deep copy plus diff details.
    """
    before_authors = extract_authors_data(raw_book)
    before_tags = extract_tags(raw_book)
    before_genres = extract_genres(raw_book)
    before_moods = extract_moods(raw_book)
    before_publisher = extract_publisher(raw_book)
    before_language = extract_language(raw_book)
    before_description = extract_summary(raw_book)
    before_age = extract_age_rating(raw_book)
    before_content = extract_content_rating(raw_book)
    before_isbn10 = _extract_isbn10(raw_book)

    state: Dict[str, Any] = {
        "author": [dict(a) for a in before_authors],
        "tag": list(before_tags),
        "genre": list(before_genres),
        "mood": list(before_moods),
        "publisher": before_publisher,
        "language": before_language,
        "description": before_description,
        "age_rating": before_age,
        "content_rating": before_content,
    }
    matched_rule_ids: List[int] = []
    lib_id_int = int(library_id)
    active_rules = compiled_rules if compiled_rules is not None else compile_rules(rules)

    for crule in active_rules:
        if crule.library_id is not None and crule.library_id != lib_id_int:
            continue

        if crule.conditions and not all(
            _evaluate_condition_predicate(
                state,
                cond,
                before_authors,
                crule.library_id,
                catalog_author_variants,
                catalog_authors_by_lib,
            )
            for cond in crule.conditions
        ):
            continue

        dynamic_author_variants = _resolve_dynamic_author_variants(
            crule.match_type,
            crule.library_id,
            before_authors,
            state["author"],
            catalog_author_variants,
            catalog_authors_by_lib,
        )

        matched_this_rule = False
        sf = crule.source_field
        mt = crule.match_type
        action = crule.action
        tf = crule.target_field

        if mt == "not_exists":
            matched_this_rule = _evaluate_not_exists(state, crule)
        elif sf == "description":
            matched_this_rule, state["description"] = _evaluate_description_rule(
                state["description"],
                mt,
                crule.pattern,
                crule.compiled_re,
                action,
                crule.target_value,
                dynamic_author_variants=dynamic_author_variants,
                pattern_lower=crule.pattern_lower,
            )
        elif sf in ("publisher", "language"):
            if state[sf]:
                orig_val = state[sf]
                matched, substituted = _match_and_substitute(
                    orig_val,
                    mt,
                    crule.pattern,
                    crule.compiled_re,
                    crule.target_value,
                    dynamic_author_variants=dynamic_author_variants,
                    pattern_lower=crule.pattern_lower,
                )
                if matched:
                    matched_this_rule = True
                    if action == "alias" and substituted:
                        state[sf] = substituted
                    elif action == "remove":
                        state[sf] = ""
                    elif action in ("copy_to", "move_to"):
                        if action == "move_to":
                            state[sf] = ""
                        val_to_push = substituted or orig_val
                        if tf and val_to_push:
                            if tf == "author":
                                state["author"].append({"name": val_to_push, "role": "writer"})
                                state["author"] = _dedupe_authors(state["author"])
                            elif tf in ("publisher", "language"):
                                state[tf] = val_to_push
                            else:
                                state[tf].append(val_to_push)
                                state[tf] = _dedupe_strings(state[tf])
        elif sf == "author":
            if mt in DYNAMIC_AUTHOR_MATCH_TYPES:
                continue
            new_authors: List[Dict[str, str]] = []
            for item in state["author"]:
                matched, substituted = _match_and_substitute(
                    item["name"],
                    mt,
                    crule.pattern,
                    crule.compiled_re,
                    crule.target_value,
                    pattern_lower=crule.pattern_lower,
                )
                if not matched:
                    new_authors.append(item)
                    continue
                matched_this_rule = True
                if action == "alias":
                    if substituted:
                        new_authors.append({"name": substituted, "role": item.get("role", "writer")})
                elif action == "remove":
                    continue
                elif action in ("copy_to", "move_to"):
                    if action == "copy_to":
                        new_authors.append(item)
                    if tf and substituted:
                        if tf == "author":
                            new_authors.append({"name": substituted, "role": item.get("role", "writer")})
                        elif tf in ("publisher", "language"):
                            state[tf] = substituted
                        else:
                            state[tf].append(substituted)
                elif action in CONDITIONAL_ACTIONS:
                    new_authors.append(item)

            if matched_this_rule:
                state["author"] = _dedupe_authors(new_authors)
                if tf and tf not in ("author", "publisher", "language") and action in ("copy_to", "move_to"):
                    state[tf] = _dedupe_strings(state[tf])
        else:
            new_vals: List[str] = []
            for val in state[sf]:
                matched, substituted = _match_and_substitute(
                    val,
                    mt,
                    crule.pattern,
                    crule.compiled_re,
                    crule.target_value,
                    dynamic_author_variants=dynamic_author_variants,
                    pattern_lower=crule.pattern_lower,
                )
                if not matched:
                    new_vals.append(val)
                    continue
                matched_this_rule = True
                if action == "alias":
                    if substituted:
                        new_vals.append(substituted)
                elif action == "remove":
                    continue
                elif action in ("copy_to", "move_to"):
                    if action == "copy_to":
                        new_vals.append(val)
                    if tf and substituted:
                        if tf == "author":
                            state["author"].append({"name": substituted, "role": "writer"})
                        elif tf in ("publisher", "language"):
                            state[tf] = substituted
                        else:
                            state[tf].append(substituted)
                elif action in CONDITIONAL_ACTIONS:
                    new_vals.append(val)

            if matched_this_rule:
                state[sf] = _dedupe_strings(new_vals)
                if tf and action in ("copy_to", "move_to"):
                    if tf == "author":
                        state["author"] = _dedupe_authors(state["author"])
                    elif tf not in ("publisher", "language"):
                        state[tf] = _dedupe_strings(state[tf])

        if matched_this_rule:
            if action in CONDITIONAL_ACTIONS:
                _apply_conditional_action(state, crule)
            if crule.rule_id is not None:
                matched_rule_ids.append(crule.rule_id)
            if crule.stop_on_match:
                break

    eff_case_modes = normalize_taxonomy_case_modes(
        settings.metadata_taxonomy_case_modes if case_modes is None else case_modes
    )
    eff_merge_dups = (
        bool(settings.metadata_merge_case_duplicates)
        if merge_case_duplicates is None
        else bool(merge_case_duplicates)
    )
    _apply_normalization_to_state(state, eff_case_modes, case_canonical_map)

    eff_clear_isbn10 = (
        bool(settings.metadata_clear_isbn10)
        if clear_isbn10 is None
        else bool(clear_isbn10)
    )
    after_isbn10 = "" if eff_clear_isbn10 else before_isbn10

    before = {
        "authors": before_authors,
        "tags": before_tags,
        "genres": before_genres,
        "moods": before_moods,
        "publisher": before_publisher,
        "language": before_language,
        "description": before_description,
        "age_rating": before_age,
        "content_rating": before_content,
        "isbn10": before_isbn10,
    }
    after = {
        "authors": state["author"],
        "tags": state["tag"],
        "genres": state["genre"],
        "moods": state["mood"],
        "publisher": state["publisher"],
        "language": state["language"],
        "description": state["description"],
        "age_rating": state["age_rating"],
        "content_rating": state["content_rating"],
        "isbn10": after_isbn10,
    }
    raw_dup_fields = {
        f
        for f in _has_raw_list_case_duplicates(raw_book)
        if eff_merge_dups
        or eff_case_modes.get(
            {"tags": "tag", "genres": "genre", "moods": "mood", "authors": "author"}.get(f, ""), "none"
        ) != "none"
    }
    changed = (before != after) or bool(raw_dup_fields)
    transformed = _canonicalize_book_raw(raw_book, before, after)
    writeback_meta, writeback_clear_flags = build_grimmory_writeback_payload(
        raw_book, before, after, force_fields=raw_dup_fields
    )

    return {
        "before": before,
        "after": after,
        "transformed_raw": transformed,
        "changed": changed,
        "matched_rule_ids": matched_rule_ids,
        "writeback_metadata": writeback_meta,
        "writeback_clear_flags": writeback_clear_flags,
        "raw_dup_fields": raw_dup_fields,
    }


def apply_case_canonical_map_to_result(
    res: Dict[str, Any],
    raw_book: Dict[str, Any],
    case_canonical_map: Dict[str, Dict[str, str]],
    case_modes: Optional[Dict[str, str]] = None,
    merge_case_duplicates: bool = True,
) -> Dict[str, Any]:
    """Pass 2 helper applying dominant catalog casing to an `evaluate_book_rules` result."""
    if not case_canonical_map:
        return res
    eff_modes = normalize_taxonomy_case_modes(
        settings.metadata_taxonomy_case_modes if case_modes is None else case_modes
    )
    after = res["after"]
    state: Dict[str, Any] = {
        "author": [dict(a) for a in after["authors"]],
        "tag": list(after["tags"]),
        "genre": list(after["genres"]),
        "mood": list(after["moods"]),
        "publisher": after["publisher"],
        "language": after["language"],
    }
    _apply_normalization_to_state(state, eff_modes, case_canonical_map)
    new_after = {
        **after,
        "authors": state["author"],
        "tags": state["tag"],
        "genres": state["genre"],
        "moods": state["mood"],
        "publisher": state["publisher"],
        "language": state["language"],
    }
    if new_after == after:
        return res

    raw_dup_fields = res.get("raw_dup_fields")
    if raw_dup_fields is None and merge_case_duplicates:
        raw_dup_fields = _has_raw_list_case_duplicates(raw_book)
    before = res["before"]
    transformed = _canonicalize_book_raw(raw_book, before, new_after)
    wb_meta, wb_clear = build_grimmory_writeback_payload(
        raw_book, before, new_after, force_fields=raw_dup_fields
    )
    return {
        **res,
        "after": new_after,
        "changed": (before != new_after) or bool(raw_dup_fields),
        "transformed_raw": transformed,
        "writeback_metadata": wb_meta,
        "writeback_clear_flags": wb_clear,
    }


class _SeriesRuleAggregator:
    """Compact per-series accumulator that avoids retaining full book dicts in RAM."""

    __slots__ = (
        "authors",
        "authors_seen",
        "tags",
        "tags_seen",
        "genres",
        "genres_seen",
        "moods",
        "moods_seen",
        "publisher",
        "language",
        "summary",
        "max_age",
        "max_content",
    )

    def __init__(self) -> None:
        self.authors: List[Dict[str, str]] = []
        self.authors_seen: Set[Tuple[str, str]] = set()
        self.tags: List[str] = []
        self.tags_seen: Set[str] = set()
        self.genres: List[str] = []
        self.genres_seen: Set[str] = set()
        self.moods: List[str] = []
        self.moods_seen: Set[str] = set()
        self.publisher = ""
        self.language = ""
        self.summary = ""
        self.max_age: Optional[int] = None
        self.max_content: Optional[str] = None

    def add_snapshot(self, snap: Dict[str, Any]) -> None:
        for a in snap.get("authors") or ():
            name = str(a.get("name") or "").strip() if isinstance(a, dict) else str(a or "").strip()
            role = (str(a.get("role") or "writer").strip().lower() if isinstance(a, dict) else "writer") or "writer"
            if name:
                key = (name.lower(), role)
                if key not in self.authors_seen:
                    self.authors_seen.add(key)
                    self.authors.append({"name": name, "role": role})
        for t in snap.get("tags") or ():
            val = str(t or "").strip()
            if val:
                low = val.lower()
                if low not in self.tags_seen:
                    self.tags_seen.add(low)
                    self.tags.append(val)
        for g in snap.get("genres") or ():
            val = str(g or "").strip()
            if val:
                low = val.lower()
                if low not in self.genres_seen:
                    self.genres_seen.add(low)
                    self.genres.append(val)
        for m in snap.get("moods") or ():
            val = str(m or "").strip()
            if val:
                low = val.lower()
                if low not in self.moods_seen:
                    self.moods_seen.add(low)
                    self.moods.append(val)
        if not self.publisher:
            pub = str(snap.get("publisher") or "").strip()
            if pub:
                self.publisher = pub
        if not self.language:
            lang = str(snap.get("language") or "").strip()
            if lang:
                self.language = lang
        if not self.summary:
            desc = str(snap.get("description") or "").strip()
            if desc:
                self.summary = desc
        b_age = snap.get("age_rating")
        if b_age is not None:
            self.max_age = b_age if self.max_age is None else max(self.max_age, b_age)
        self.max_content = pick_higher_content_rating(self.max_content, snap.get("content_rating"))

    def build_payload(self, series_raw_str: Optional[str]) -> Tuple[str, Optional[int]]:
        s_raw = parse_raw_json(series_raw_str)
        s_raw["authors"] = self.authors
        s_raw["tags"] = self.tags
        s_raw["genres"] = self.genres
        s_raw["moods"] = self.moods
        s_raw["publisher"] = self.publisher
        if self.language:
            s_raw["language"] = self.language
        elif not s_raw.get("language"):
            s_raw["language"] = "en"
        s_raw["summary"] = self.summary
        if self.max_age is not None:
            s_raw["ageRating"] = self.max_age
        else:
            s_raw.pop("ageRating", None)
        if self.max_content is not None:
            s_raw["contentRating"] = self.max_content
        else:
            s_raw.pop("contentRating", None)
        return json.dumps(s_raw), self.max_age


def _reaggregate_series_payload(
    series_raw_str: Optional[str],
    book_payloads: List[Dict[str, Any]],
) -> Tuple[str, Optional[int]]:
    """
    Rebuilds aggregated authors, tags, genres, moods, publisher, and ratings on a series raw_json
    from its rule-evaluated books.
    """
    s_raw = parse_raw_json(series_raw_str)
    agg_authors: List[Dict[str, str]] = []
    agg_tags: List[str] = []
    agg_genres: List[str] = []
    agg_moods: List[str] = []
    agg_publisher = ""
    agg_language = ""
    agg_summary = ""
    max_age: Optional[int] = None
    max_content: Optional[str] = None

    for b_data in book_payloads:
        agg_authors.extend(extract_authors_data(b_data))
        agg_tags.extend(extract_tags(b_data))
        agg_genres.extend(extract_genres(b_data))
        agg_moods.extend(extract_moods(b_data))
        if not agg_publisher:
            b_pub = extract_publisher(b_data)
            if b_pub:
                agg_publisher = b_pub
        if not agg_language:
            b_lang = extract_language(b_data)
            if b_lang:
                agg_language = b_lang
        if not agg_summary:
            b_sum = extract_summary(b_data)
            if b_sum:
                agg_summary = b_sum
        b_age = extract_age_rating(b_data)
        if b_age is not None:
            max_age = b_age if max_age is None else max(max_age, b_age)
        max_content = pick_higher_content_rating(max_content, extract_content_rating(b_data))

    s_raw["authors"] = _dedupe_authors(agg_authors)
    s_raw["tags"] = _dedupe_strings(agg_tags)
    s_raw["genres"] = _dedupe_strings(agg_genres)
    s_raw["moods"] = _dedupe_strings(agg_moods)
    s_raw["publisher"] = agg_publisher
    if agg_language:
        s_raw["language"] = agg_language
    elif not s_raw.get("language"):
        s_raw["language"] = "en"
    s_raw["summary"] = agg_summary
    if max_age is not None:
        s_raw["ageRating"] = max_age
    else:
        s_raw.pop("ageRating", None)
    if max_content is not None:
        s_raw["contentRating"] = max_content
    else:
        s_raw.pop("contentRating", None)

    return json.dumps(s_raw), max_age


_CASE_CONSOLIDATE_FIELDS = ("tags", "categories", "moods", "authors")
_CASE_CONSOLIDATE_SCALAR_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("publisher", "publishers"),
    ("language", "languages"),
)
_GRIMMORY_FACET_CONSOLIDATE_MAP: Tuple[Tuple[str, str, str], ...] = (
    ("tag", "tag", "tags"),
    ("genre", "genre", "categories"),
    ("mood", "mood", "moods"),
    ("author", "author", "authors"),
    ("publisher", "publisher", "publishers"),
    ("language", "language", "languages"),
)


def _extract_response_str_list(raw_list: Any) -> List[str]:
    if not isinstance(raw_list, list):
        return []
    out: List[str] = []
    for item in raw_list:
        if isinstance(item, str):
            val = item.strip()
            if val:
                out.append(val)
        elif isinstance(item, dict) and item.get("name"):
            val = str(item["name"]).strip()
            if val:
                out.append(val)
    return out


def _detect_grimmory_case_mismatches(
    wb_meta: Dict[str, Any],
    resp_data: Any,
) -> List[Tuple[str, str, str]]:
    """
    Detects taxonomy values where Grimmory's PUT /metadata preserved an existing
    casing (case-insensitive DB uniqueness in MariaDB/MySQL) instead of storing
    the requested casing. Returns list of (metadata_type, old_val, desired_val).
    """
    if not isinstance(resp_data, dict):
        return []
    resp_meta = resp_data.get("metadata") if isinstance(resp_data.get("metadata"), dict) else resp_data
    mismatches: List[Tuple[str, str, str]] = []
    for field in _CASE_CONSOLIDATE_FIELDS:
        req_raw = wb_meta.get(field)
        if not isinstance(req_raw, list) or not req_raw:
            continue
        if field not in resp_meta or not isinstance(resp_meta.get(field), list):
            continue
        req_vals = _extract_response_str_list(req_raw)
        ret_vals = _extract_response_str_list(resp_meta.get(field))
        if not req_vals or not ret_vals:
            continue
        ret_exact = set(ret_vals)
        ret_by_lower: Dict[str, str] = {}
        for rv in ret_vals:
            ret_by_lower.setdefault(rv.lower(), rv)
        for req_v in req_vals:
            if req_v in ret_exact:
                continue
            existing_v = ret_by_lower.get(req_v.lower())
            if existing_v and existing_v != req_v:
                mismatches.append((field, existing_v, req_v))

    for req_key, meta_type in _CASE_CONSOLIDATE_SCALAR_FIELDS:
        req_raw = wb_meta.get(req_key)
        if not isinstance(req_raw, str):
            continue
        req_v = req_raw.strip()
        if not req_v:
            continue
        ret_raw = resp_meta.get(req_key)
        if not isinstance(ret_raw, str):
            continue
        ret_v = ret_raw.strip()
        if ret_v and ret_v.lower() == req_v.lower() and ret_v != req_v:
            mismatches.append((meta_type, ret_v, req_v))
    return mismatches


def _restore_failed_case_fields_in_upstream(
    new_upstream: Dict[str, Any],
    resp_meta: Dict[str, Any],
    failed_mismatches: List[Tuple[str, str, str]],
) -> Dict[str, Any]:
    """
    Returns a copy of `new_upstream` where fields that failed consolidation retain
    Grimmory's actual returned casing so `upstream_raw_json` is not poisoned and
    subsequent runs retry the rename.
    """
    fallback = dict(new_upstream)
    orig_meta = fallback.get("metadata")
    meta = dict(orig_meta) if isinstance(orig_meta, dict) else {}
    fallback["metadata"] = meta

    failed_types = {m_type for m_type, _, _ in failed_mismatches}
    for field in _CASE_CONSOLIDATE_FIELDS:
        if field in failed_types and isinstance(resp_meta.get(field), list):
            meta[field] = list(resp_meta[field])
    for req_key, meta_type in _CASE_CONSOLIDATE_SCALAR_FIELDS:
        if meta_type in failed_types and isinstance(resp_meta.get(req_key), str):
            meta[req_key] = resp_meta[req_key]
    return fallback


class MetadataRuleService:
    """Coordinates metadata rule previews, local re-apply, and optional Grimmory writeback."""

    def __init__(self, db: Database):
        self.db = db
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._schedule_event = asyncio.Event()
        self.status: Dict[str, Any] = {
            "is_running": False,
            "mode": "idle",
            "total_books": 0,
            "processed_books": 0,
            "modified_books": 0,
            "written_back_books": 0,
            "error_count": 0,
            "current_book": "-",
            "last_run_at": None,
            "next_run_at": None,
            "error_message": None,
            "logs": [],
        }

    def _log(self, msg: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        self.status["logs"].append(f"[{ts}] {msg}")
        if len(self.status["logs"]) > 200:
            self.status["logs"] = self.status["logs"][-200:]

    def clear_logs(self) -> None:
        self.status["logs"].clear()

    @property
    def is_running(self) -> bool:
        return bool(self._task is not None and not self._task.done())

    def get_status(self) -> Dict[str, Any]:
        snap = dict(self.status)
        snap["is_running"] = self.is_running or bool(self.status.get("is_running"))
        snap["interval_minutes"] = max(0, int(settings.metadata_rules_interval_minutes or 0))
        snap["logs"] = list(self.status["logs"])
        return snap

    def notify_schedule_changed(self) -> None:
        """Wakes up the background interval scheduler so a changed interval takes effect immediately."""
        self._schedule_event.set()

    async def start_background_loop(self) -> None:
        """Periodically executes enabled metadata rules according to METADATA_RULES_INTERVAL_MINUTES."""
        while True:
            try:
                self._schedule_event.clear()
                interval_minutes = max(0, int(settings.metadata_rules_interval_minutes or 0))
                if interval_minutes <= 0:
                    self.status["next_run_at"] = None
                    await self._schedule_event.wait()
                    continue

                self.status["next_run_at"] = (
                    datetime.now(timezone.utc) + timedelta(minutes=interval_minutes)
                ).isoformat()
                try:
                    await asyncio.wait_for(self._schedule_event.wait(), timeout=interval_minutes * 60)
                    # Woken early because schedule configuration changed
                    continue
                except asyncio.TimeoutError:
                    pass

                if max(0, int(settings.metadata_rules_interval_minutes or 0)) <= 0:
                    continue
                if self.is_running or self.status.get("is_running"):
                    logger.info("Scheduled metadata rules run skipped: a rule job is already running")
                    continue

                enabled_rules = await self.db.get_metadata_rules(enabled_only=True)
                if not enabled_rules and not has_active_taxonomy_normalization():
                    self._log("Scheduled metadata rules interval elapsed (no enabled rules or active normalization; skipping).")
                    continue

                writeback = bool(settings.metadata_rules_writeback_enabled)
                self._log(
                    f"Scheduled metadata rules interval elapsed ({interval_minutes} min); "
                    f"running (writeback={writeback})..."
                )
                await self.apply_all_rules(writeback=writeback, token=None)
            except asyncio.CancelledError:
                self.status["next_run_at"] = None
                logger.info("Background metadata rules scheduler cancelled")
                break
            except Exception as exc:
                logger.error(f"Error in background metadata rules scheduler: {exc}")
                await asyncio.sleep(30)

    async def preview_rules(
        self,
        rules_override: Optional[List[Dict[str, Any]]] = None,
        limit_samples: int = 50,
    ) -> Dict[str, Any]:
        from app.services.memory import release_memory

        rules = rules_override if rules_override is not None else await self.db.get_metadata_rules(enabled_only=True)
        compiled = compile_rules(rules)
        needs_catalog_authors = rules_need_catalog_authors(compiled)
        case_modes = normalize_taxonomy_case_modes(settings.metadata_taxonomy_case_modes)
        merge_case_dups = bool(settings.metadata_merge_case_duplicates)

        catalog_authors_by_lib: Optional[Dict[Optional[int], Set[str]]] = None
        if needs_catalog_authors:
            catalog_authors_by_lib = {}
            global_set: Set[str] = set()
            idx = 0
            async for row in self.db.iter_active_books_for_rules(batch_size=500):
                idx += 1
                lib_id = int(row.get("library_id") or 1)
                src = parse_raw_json(row.get("upstream_raw_json")) or parse_raw_json(row.get("raw_json"))
                lib_set = catalog_authors_by_lib.setdefault(lib_id, set())
                for auth in extract_authors_data(src):
                    variants = _normalize_author_variants(auth["name"])
                    lib_set.update(variants)
                    global_set.update(variants)
                if idx % 200 == 0:
                    await asyncio.sleep(0)
            catalog_authors_by_lib[None] = global_set

        # Pass 1 (streaming): compute only dominant casing map when merge_case_dups is enabled
        case_cmap: Optional[Dict[str, Dict[str, str]]] = None
        if merge_case_dups:
            counts: Dict[str, Dict[str, Dict[str, int]]] = {}
            idx = 0
            async for row in self.db.iter_active_books_for_rules(batch_size=500):
                idx += 1
                lib_id = int(row.get("library_id") or 1)
                src = parse_raw_json(row.get("upstream_raw_json")) or parse_raw_json(row.get("raw_json"))
                res = evaluate_book_rules(
                    src,
                    lib_id,
                    rules,
                    catalog_authors_by_lib=catalog_authors_by_lib,
                    compiled_rules=compiled,
                    case_modes=case_modes,
                    merge_case_duplicates=True,
                )
                accumulate_case_counts(counts, res["after"], case_modes)
                if idx % 200 == 0:
                    await asyncio.sleep(0)
            built = finalize_case_canonical_map(counts)
            case_cmap = built if built else None

        total_books = 0
        affected_books = 0
        writeback_eligible = 0
        changes_by_rule: Dict[int, int] = {}
        sample_diffs: List[Dict[str, Any]] = []
        max_samples = max(1, limit_samples)

        async for row in self.db.iter_active_books_for_rules(batch_size=500):
            total_books += 1
            lib_id = int(row.get("library_id") or 1)
            src = parse_raw_json(row.get("upstream_raw_json")) or parse_raw_json(row.get("raw_json"))
            res = evaluate_book_rules(
                src,
                lib_id,
                rules,
                catalog_authors_by_lib=catalog_authors_by_lib,
                compiled_rules=compiled,
                case_modes=case_modes,
                case_canonical_map=case_cmap,
                merge_case_duplicates=merge_case_dups,
            )
            for rid in res["matched_rule_ids"]:
                changes_by_rule[rid] = changes_by_rule.get(rid, 0) + 1

            if res["changed"]:
                affected_books += 1
                if res["writeback_metadata"] or res["writeback_clear_flags"]:
                    writeback_eligible += 1
                if len(sample_diffs) < max_samples:
                    wb_fields = sorted(set(res["writeback_metadata"].keys()) | set(res["writeback_clear_flags"].keys()))
                    after_preview = (
                        {**res["after"], "description": res["writeback_metadata"]["description"]}
                        if "description" in res["writeback_metadata"]
                        else res["after"]
                    )
                    sample_diffs.append({
                        "book_id": row["id"],
                        "book_name": row.get("name") or f"Book {row['id']}",
                        "library_id": lib_id,
                        "matched_rule_ids": res["matched_rule_ids"],
                        "before": res["before"],
                        "after": after_preview,
                        "writeback_fields": wb_fields,
                    })
            if total_books % 200 == 0:
                await asyncio.sleep(0)

        release_memory(clear_caches=False)
        return {
            "total_books": total_books,
            "affected_books": affected_books,
            "writeback_eligible_books": writeback_eligible,
            "changes_by_rule": {str(k): v for k, v in changes_by_rule.items()},
            "sample_diffs": sample_diffs,
        }

    async def _consolidate_case_renames(
        self,
        pending_renames: Dict[Tuple[str, str], Set[str]],
        token: Optional[str] = None,
        max_retries: int = 3,
        base_delay: float = 0.5,
        existing_exact_by_type: Optional[Dict[str, Set[str]]] = None,
    ) -> Tuple[int, int, Set[Tuple[str, str]]]:
        """
        Renames/merges case-only taxonomy entries in Grimmory.
        Uses a single-hop consolidate when `new_val` already exists as a distinct exact
        entry on Grimmory; otherwise uses a two-hop rename (old_val -> temp -> new_val)
        so case-insensitive DB collations update casing.
        Returns (succeeded_count, error_count, failed_keys).
        """
        total_attempts = 1 + max(0, int(max_retries))
        succeeded = 0
        errors = 0
        failed_keys: Set[Tuple[str, str]] = set()
        exact_map = existing_exact_by_type or {}

        async def _call_hop(meta_type: str, values_to_merge: List[str], target_values: List[str]) -> Tuple[bool, str]:
            for attempt in range(total_attempts):
                try:
                    await grimmory_client.consolidate_metadata(
                        metadata_type=meta_type,
                        values_to_merge=values_to_merge,
                        target_values=target_values,
                        token=token,
                    )
                    return True, ""
                except Exception as exc:
                    retryable, reason = _is_retryable_writeback_error(exc)
                    if retryable and (attempt + 1) < total_attempts:
                        delay = (
                            base_delay * (2 ** attempt) + random.uniform(0.0, base_delay * 0.25)
                            if base_delay > 0
                            else 0.0
                        )
                        await asyncio.sleep(delay)
                        continue
                    return False, reason
            return False, "retries exhausted"

        for (meta_type, old_val), target_set in sorted(pending_renames.items()):
            if len(target_set) != 1:
                logger.debug(
                    f"Skipping case consolidation for {meta_type} '{old_val}': conflicting targets {sorted(target_set)}"
                )
                continue
            new_val = next(iter(target_set))
            if old_val == new_val:
                continue

            if new_val in exact_map.get(meta_type, set()):
                ok, reason = await _call_hop(meta_type, [old_val], [new_val])
                if not ok:
                    errors += 1
                    failed_keys.add((meta_type, old_val))
                    msg = f"Case merge failed for {meta_type} '{old_val}' -> '{new_val}': {reason}"
                    logger.warning(msg)
                    self._log(f"ERROR {msg}")
                    continue
                succeeded += 1
                ok_msg = f"Merged Grimmory {meta_type} casing: '{old_val}' -> '{new_val}'"
                logger.info(ok_msg)
                self._log(ok_msg)
                continue

            temp_val = f"{new_val[:240]}__gpcase"
            ok1, reason1 = await _call_hop(meta_type, [old_val], [temp_val])
            if not ok1:
                errors += 1
                failed_keys.add((meta_type, old_val))
                msg = f"Case rename hop 1 failed for {meta_type} '{old_val}' -> '{temp_val}': {reason1}"
                logger.warning(msg)
                self._log(f"ERROR {msg}")
                continue
            ok2, reason2 = await _call_hop(meta_type, [temp_val], [new_val])
            if not ok2:
                errors += 1
                failed_keys.add((meta_type, old_val))
                msg = f"Case rename hop 2 failed for {meta_type} '{temp_val}' -> '{new_val}': {reason2}"
                logger.warning(msg)
                self._log(f"ERROR {msg}")
                continue
            succeeded += 1
            ok_msg = f"Consolidated Grimmory {meta_type} casing: '{old_val}' -> '{new_val}'"
            logger.info(ok_msg)
            self._log(ok_msg)

        return succeeded, errors, failed_keys

    async def _reconcile_grimmory_facet_casing(
        self,
        case_modes: Dict[str, str],
        merge_case_dups: bool,
        token: Optional[str] = None,
        max_retries: int = 3,
        base_delay: float = 0.5,
    ) -> Tuple[int, int]:
        """
        Queries Grimmory's live facets (`GET /api/v1/books/facets/{facetName}`) to find
        and consolidate any existing incorrectly-cased taxonomy entries directly on Grimmory,
        even when local `upstream_raw_json` already contains normalized values.
        Returns (consolidated_count, error_count).
        """
        pending_renames: Dict[Tuple[str, str], Set[str]] = {}
        existing_exact_by_type: Dict[str, Set[str]] = {}

        for singular, facet_name, meta_type in _GRIMMORY_FACET_CONSOLIDATE_MAP:
            mode = case_modes.get(singular, "none")
            if mode == "none" and not merge_case_dups:
                continue
            facet_items = await grimmory_client.get_book_facet(facet_name, token=token)
            if facet_items is None:
                continue
            existing_exact_by_type[meta_type] = {val for val, _ in facet_items}

            if mode != "none":
                for val, _cnt in facet_items:
                    desired = transform_taxonomy_case(val, mode)
                    if desired and desired != val:
                        pending_renames.setdefault((meta_type, val), set()).add(desired)
            else:
                snap_key = dict(_CASE_FIELD_MAP).get(singular, singular)
                by_lower: Dict[str, Dict[str, int]] = {}
                for val, cnt in facet_items:
                    low = val.lower()
                    vmap = by_lower.setdefault(low, {})
                    vmap[val] = vmap.get(val, 0) + max(1, int(cnt))
                cmap = _select_canonical_case_map({snap_key: by_lower}).get(snap_key, {})
                for val, _cnt in facet_items:
                    winner = cmap.get(val.lower())
                    if winner and winner != val:
                        pending_renames.setdefault((meta_type, val), set()).add(winner)

        if not pending_renames:
            return 0, 0

        self._log(
            f"Found {len(pending_renames)} live Grimmory taxonomy term(s) needing casing consolidation..."
        )
        cons_ok, cons_errs, _ = await self._consolidate_case_renames(
            pending_renames,
            token=token,
            max_retries=max_retries,
            base_delay=base_delay,
            existing_exact_by_type=existing_exact_by_type,
        )
        return cons_ok, cons_errs

    async def push_writebacks(
        self,
        items: List[Tuple[int, Dict[str, Any], Dict[str, bool], Dict[str, Any]]],
        token: Optional[str] = None,
        max_retries: int = 3,
        base_delay: float = 0.5,
    ) -> Tuple[int, int]:
        """
        Pushes rule-modified fields back to Grimmory with bounded concurrency and retries
        for transient server-busy errors (e.g. HTTP 400, 409, 429, 5xx, network/timeouts).
        Also detects when Grimmory preserves existing tag/category/mood/author/publisher/language
        casing (case-insensitive DB uniqueness) and applies consolidate renames before finalizing
        `upstream_raw_json`.
        `items` is a list of `(book_id, writeback_metadata, writeback_clear_flags, updated_upstream_dict)`.
        Returns `(written_count, error_count)`.
        """
        if not items:
            return 0, 0

        # Bound concurrent PUT /metadata requests to match global Grimmory write serialization
        concurrency = max(1, int(getattr(settings, "grimmory_write_concurrency", 1) or 1))
        sem = asyncio.Semaphore(concurrency)
        total_attempts = 1 + max(0, int(max_retries))
        written = 0
        errors = 0
        pending_case_renames: Dict[Tuple[str, str], Set[str]] = {}
        book_mismatches: List[Tuple[int, Dict[str, Any], Dict[str, Any], List[Tuple[str, str, str]]]] = []

        async def _push_one(
            book_id: int,
            wb_meta: Dict[str, Any],
            wb_clear: Dict[str, bool],
            new_upstream: Dict[str, Any],
        ) -> None:
            nonlocal written, errors
            async with sem:
                for attempt in range(total_attempts):
                    try:
                        resp_data = await grimmory_client.update_book_metadata(
                            book_id=book_id,
                            metadata=wb_meta,
                            token=token,
                            clear_flags=wb_clear or None,
                        )
                        mismatches = _detect_grimmory_case_mismatches(wb_meta, resp_data)
                        if mismatches:
                            for m_type, old_v, new_v in mismatches:
                                pending_case_renames.setdefault((m_type, old_v), set()).add(new_v)
                            resp_meta = (
                                resp_data.get("metadata")
                                if isinstance(resp_data, dict) and isinstance(resp_data.get("metadata"), dict)
                                else (resp_data if isinstance(resp_data, dict) else {})
                            )
                            book_mismatches.append((book_id, new_upstream, resp_meta, mismatches))
                        else:
                            await self.db.update_book_upstream_raw_json(book_id, json.dumps(new_upstream))
                        written += 1
                        self.status["written_back_books"] = written
                        if attempt > 0:
                            msg = (
                                f"Recovered writeback for book {book_id} "
                                f"on attempt {attempt + 1}/{total_attempts}"
                            )
                            logger.info(msg)
                            self._log(msg)
                        return
                    except Exception as exc:
                        retryable, reason = _is_retryable_writeback_error(exc)
                        if retryable and (attempt + 1) < total_attempts:
                            delay = (
                                base_delay * (2 ** attempt) + random.uniform(0.0, base_delay * 0.25)
                                if base_delay > 0
                                else 0.0
                            )
                            retry_msg = (
                                f"RETRY writeback book {book_id} "
                                f"(attempt {attempt + 1}/{total_attempts}, {reason}): "
                                f"waiting {delay:.2f}s..."
                            )
                            logger.info(retry_msg)
                            self._log(retry_msg)
                            await asyncio.sleep(delay)
                            continue

                        errors += 1
                        self.status["error_count"] = errors
                        logger.warning(f"Grimmory metadata writeback failed for book {book_id}: {reason}")
                        self._log(f"ERROR writeback book {book_id}: {reason}")
                        return

        await asyncio.gather(*[_push_one(*item) for item in items])
        failed_keys: Set[Tuple[str, str]] = set()
        if pending_case_renames:
            _, cons_errs, failed_keys = await self._consolidate_case_renames(
                pending_case_renames,
                token=token,
                max_retries=max_retries,
                base_delay=base_delay,
            )
            if cons_errs:
                errors += cons_errs
                self.status["error_count"] = errors

        for book_id, new_upstream, resp_meta, mismatches in book_mismatches:
            failed_for_book = [m for m in mismatches if (m[0], m[1]) in failed_keys]
            if failed_for_book:
                safe_upstream = _restore_failed_case_fields_in_upstream(
                    new_upstream, resp_meta, failed_for_book
                )
                await self.db.update_book_upstream_raw_json(book_id, json.dumps(safe_upstream))
            else:
                await self.db.update_book_upstream_raw_json(book_id, json.dumps(new_upstream))

        return written, errors

    async def apply_all_rules(self, writeback: bool = False, token: Optional[str] = None) -> Dict[str, Any]:
        async with self._lock:
            self.status.update({
                "is_running": True,
                "mode": "writeback" if writeback else "local",
                "total_books": 0,
                "processed_books": 0,
                "modified_books": 0,
                "written_back_books": 0,
                "error_count": 0,
                "current_book": "Loading rules & catalog...",
                "error_message": None,
            })
            self._log(
                f"Starting metadata rule application (mode={'Grimmory writeback' if writeback else 'proxy-side only'})..."
            )

            try:
                from app.services.memory import release_memory

                rules = await self.db.get_metadata_rules(enabled_only=True)
                compiled = compile_rules(rules)
                needs_catalog_authors = rules_need_catalog_authors(compiled)
                case_modes = normalize_taxonomy_case_modes(settings.metadata_taxonomy_case_modes)
                merge_case_dups = bool(settings.metadata_merge_case_duplicates)

                series_raw_map = await self.db.get_series_raw_map()

                catalog_authors_by_lib: Optional[Dict[Optional[int], Set[str]]] = None
                if needs_catalog_authors:
                    catalog_authors_by_lib = {}
                    global_set: Set[str] = set()
                    idx = 0
                    async for row in self.db.iter_active_books_for_rules(batch_size=500):
                        idx += 1
                        lib_id = int(row.get("library_id") or 1)
                        up_dict = parse_raw_json(row.get("upstream_raw_json") or row.get("raw_json") or "{}")
                        lib_set = catalog_authors_by_lib.setdefault(lib_id, set())
                        for auth in extract_authors_data(up_dict):
                            variants = _normalize_author_variants(auth["name"])
                            lib_set.update(variants)
                            global_set.update(variants)
                        if idx % 200 == 0:
                            await asyncio.sleep(0)
                    catalog_authors_by_lib[None] = global_set

                # Pass 1 (streaming): compute only dominant casing map when merge_case_dups is enabled
                case_cmap: Optional[Dict[str, Dict[str, str]]] = None
                if merge_case_dups:
                    counts: Dict[str, Dict[str, Dict[str, int]]] = {}
                    idx = 0
                    async for row in self.db.iter_active_books_for_rules(batch_size=500):
                        idx += 1
                        lib_id = int(row.get("library_id") or 1)
                        up_dict = parse_raw_json(row.get("upstream_raw_json") or row.get("raw_json") or "{}")
                        res = evaluate_book_rules(
                            up_dict,
                            lib_id,
                            rules,
                            catalog_authors_by_lib=catalog_authors_by_lib,
                            compiled_rules=compiled,
                            case_modes=case_modes,
                            merge_case_duplicates=True,
                        )
                        accumulate_case_counts(counts, res["after"], case_modes)
                        if idx % 200 == 0:
                            await asyncio.sleep(0)
                    built = finalize_case_canonical_map(counts)
                    case_cmap = built if built else None

                book_updates: List[Tuple[str, str, Optional[int], int]] = []
                series_aggs: Dict[str, _SeriesRuleAggregator] = {}
                writeback_queue: List[Tuple[int, Dict[str, Any], Dict[str, bool], Dict[str, Any]]] = []
                total_books = 0
                updated_books_count = 0
                modified_count = 0
                flushed_book_chunks = False

                async for row in self.db.iter_active_books_for_rules(batch_size=500):
                    total_books += 1
                    bid = int(row["id"])
                    lib_id = int(row.get("library_id") or 1)
                    sid = str(row["series_id"])
                    upstream_str = row.get("upstream_raw_json") or row.get("raw_json") or "{}"
                    upstream_dict = parse_raw_json(upstream_str)

                    if total_books % 50 == 1:
                        self.status["processed_books"] = total_books
                        self.status["current_book"] = row.get("name") or f"Book {bid}"

                    res = evaluate_book_rules(
                        upstream_dict,
                        lib_id,
                        rules,
                        catalog_authors_by_lib=catalog_authors_by_lib,
                        compiled_rules=compiled,
                        case_modes=case_modes,
                        case_canonical_map=case_cmap,
                        merge_case_duplicates=merge_case_dups,
                    )
                    if res["changed"]:
                        modified_count += 1
                    transformed = res["transformed_raw"]
                    transformed_str = json.dumps(transformed)
                    age_rating = res["after"]["age_rating"]

                    if (
                        row.get("raw_json") != transformed_str
                        or row.get("age_rating") != age_rating
                        or row.get("upstream_raw_json") != upstream_str
                    ):
                        book_updates.append((transformed_str, upstream_str, age_rating, bid))
                        updated_books_count += 1
                        if len(book_updates) >= 500:
                            await self.db.apply_book_rule_updates_batch_no_rebuild(book_updates)
                            book_updates.clear()
                            flushed_book_chunks = True

                    agg = series_aggs.get(sid)
                    if agg is None:
                        agg = _SeriesRuleAggregator()
                        series_aggs[sid] = agg
                    agg.add_snapshot(res["after"])

                    if writeback and (res["writeback_metadata"] or res["writeback_clear_flags"]):
                        updated_up = merge_writeback_into_upstream(
                            upstream_dict,
                            res["writeback_metadata"],
                            res["writeback_clear_flags"],
                        )
                        writeback_queue.append(
                            (bid, res["writeback_metadata"], res["writeback_clear_flags"], updated_up)
                        )

                    if total_books % 200 == 0:
                        await asyncio.sleep(0)

                self.status["total_books"] = total_books
                self.status["processed_books"] = total_books
                self.status["modified_books"] = modified_count

                series_updates: List[Tuple[str, Optional[int], str]] = []
                for sid, agg in series_aggs.items():
                    s_raw_str, row_series_age = series_raw_map.get(sid, (None, None))
                    new_s_raw_str, s_age = agg.build_payload(s_raw_str)
                    if new_s_raw_str != (s_raw_str or "") or s_age != row_series_age:
                        series_updates.append((new_s_raw_str, s_age, sid))

                norm_active = has_active_taxonomy_normalization(case_modes, merge_case_dups)
                if flushed_book_chunks or book_updates or series_updates:
                    self.status["current_book"] = "Saving updated metadata & rebuilding taxonomy tables..."
                    await self.db.apply_book_rule_updates(book_updates, series_updates)
                    self._log(
                        f"Applied rules locally across {total_books} books "
                        f"({modified_count} rule-modified, {updated_books_count} book rows & {len(series_updates)} series rows updated)"
                    )
                else:
                    if norm_active:
                        await self.db.rebuild_taxonomy_tables(from_books_raw=True)
                    self._log(f"Catalog already up to date across {total_books} books (0 local DB updates needed)")

                written = 0
                errors = 0
                if writeback and writeback_queue:
                    self.status["current_book"] = f"Writing {len(writeback_queue)} book(s) back to Grimmory..."
                    written, errors = await self.push_writebacks(writeback_queue, token=token)
                    self._log(
                        f"Grimmory writeback complete: {written} succeeded, {errors} failed"
                    )
                elif writeback:
                    self._log("No books required upstream Grimmory writeback.")

                if writeback and norm_active:
                    self.status["current_book"] = "Reconciling live Grimmory taxonomy casing..."
                    cons_ok, cons_errs = await self._reconcile_grimmory_facet_casing(
                        case_modes=case_modes,
                        merge_case_dups=merge_case_dups,
                        token=token,
                    )
                    if cons_errs:
                        errors += cons_errs
                        self.status["error_count"] = errors
                    if cons_ok or cons_errs:
                        self._log(
                            f"Grimmory facet casing reconciliation complete: {cons_ok} consolidated, {cons_errs} failed"
                        )

                writeback_queue.clear()
                series_aggs.clear()
                series_raw_map.clear()
                release_memory(clear_caches=False)

                now_iso = datetime.now(timezone.utc).isoformat()
                self.status["last_run_at"] = now_iso
                self.status["current_book"] = "Completed"
                self.status["is_running"] = False
                return {
                    "status": "completed",
                    "mode": "writeback" if writeback else "local",
                    "total_books": total_books,
                    "modified_books": modified_count,
                    "written_back_books": written,
                    "error_count": errors,
                }
            except Exception as exc:
                self.status["is_running"] = False
                self.status["error_message"] = str(exc)
                self.status["current_book"] = "Failed"
                self._log(f"ERROR: Rule application failed: {exc}")
                logger.error(f"Metadata rule application failed: {exc}", exc_info=True)
                raise

    def start_apply_job(self, writeback: bool = False, token: Optional[str] = None) -> Dict[str, Any]:
        if self.is_running or self.status.get("is_running"):
            return {"status": "already_running", "message": "Metadata rule job is already running."}

        async def _runner():
            try:
                await self.apply_all_rules(writeback=writeback, token=token)
            except Exception:
                pass

        self._task = asyncio.create_task(_runner())
        return {
            "status": "started",
            "mode": "writeback" if writeback else "local",
            "message": "Metadata rule job started.",
        }

    async def clear_isbn10_books(
        self,
        writeback: bool = True,
        library_id: Optional[int] = None,
        dry_run: bool = False,
        token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Clears `isbn10` from active books locally (preserving `isbn13` and all other fields)
        and optionally sends `clearFlags: {"isbn10": true}` to upstream Grimmory.
        """
        matched_books = 0
        sample_books: List[Dict[str, Any]] = []
        book_updates: List[Tuple[str, str, Optional[int], int]] = []
        writeback_queue: List[Tuple[int, Dict[str, Any], Dict[str, bool], Dict[str, Any]]] = []

        async for row in self.db.iter_active_books_for_rules(batch_size=500):
            row_lib_id = int(row.get("library_id") or 1)
            if library_id is not None and row_lib_id != int(library_id):
                continue
            raw_dict = parse_raw_json(row.get("raw_json") or "{}")
            up_str = row.get("upstream_raw_json") or row.get("raw_json") or "{}"
            up_dict = parse_raw_json(up_str)
            local_isbn10 = _extract_isbn10(raw_dict)
            up_isbn10 = _extract_isbn10(up_dict)
            if not local_isbn10 and not up_isbn10:
                continue

            bid = int(row["id"])
            matched_books += 1
            if len(sample_books) < 25:
                sample_books.append({
                    "book_id": bid,
                    "book_name": row.get("name") or f"Book {bid}",
                    "library_id": row_lib_id,
                    "isbn10": local_isbn10 or up_isbn10,
                })
            if dry_run:
                continue

            cleaned_raw = dict(raw_dict)
            orig_meta = cleaned_raw.get("metadata")
            if isinstance(orig_meta, dict):
                meta_copy = dict(orig_meta)
                meta_copy.pop("isbn10", None)
                cleaned_raw["metadata"] = meta_copy
            cleaned_raw.pop("isbn10", None)

            book_updates.append((json.dumps(cleaned_raw), up_str, extract_age_rating(cleaned_raw), bid))
            if writeback:
                updated_up = merge_writeback_into_upstream(
                    up_dict,
                    {"isbn10": ""},
                    {"isbn10": True},
                )
                writeback_queue.append((bid, {"isbn10": ""}, {"isbn10": True}, updated_up))

        if dry_run:
            return {
                "dry_run": True,
                "library_id": library_id,
                "matched_books": matched_books,
                "cleared_books": 0,
                "written_back_books": 0,
                "error_count": 0,
                "sample_books": sample_books,
            }

        if book_updates:
            await self.db.apply_book_rule_updates(book_updates, [])

        written = 0
        errors = 0
        if writeback and writeback_queue:
            written, errors = await self.push_writebacks(writeback_queue, token=token)

        from app.services.memory import release_memory

        release_memory(clear_caches=False)
        return {
            "dry_run": False,
            "library_id": library_id,
            "matched_books": matched_books,
            "cleared_books": len(book_updates),
            "written_back_books": written,
            "error_count": errors,
            "sample_books": sample_books,
        }


PORTABLE_RULE_KEYS = (
    "name", "enabled", "source_field", "match_type", "match_pattern",
    "conditions", "action", "target_field", "target_value", "age_rating",
    "content_rating", "age_rating_mode", "library_id", "stop_on_match",
)


def export_portable_rules(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{k: r.get(k) for k in PORTABLE_RULE_KEYS} for r in rules]


async def save_rules_file(db: Database, rules_path: Optional[Path] = None) -> Path:
    """Persist all metadata rules to metadata_rules.json atomically."""
    target = Path(rules_path) if rules_path is not None else settings.resolve_rules_path()
    rules = await db.get_metadata_rules(enabled_only=False)
    payload = {
        "version": settings.app_version,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "rules": export_portable_rules(rules),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, target)
    return target


async def restore_rules_file_if_empty(db: Database, rules_path: Optional[Path] = None) -> int:
    """
    If DB has rules and metadata_rules.json does not exist yet, seed the JSON file.
    If DB has 0 rules and metadata_rules.json exists, restore valid rules into SQLite.
    """
    target = Path(rules_path) if rules_path is not None else settings.resolve_rules_path()
    existing = await db.get_metadata_rules(enabled_only=False)
    if existing:
        if not target.exists():
            await save_rules_file(db, target)
        return 0

    if not target.exists():
        return 0

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"Failed to read metadata rules file {target}: {exc}")
        return 0

    raw_rules = raw.get("rules") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    if not isinstance(raw_rules, list) or not raw_rules:
        return 0

    valid_rules: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            continue
        try:
            valid_rules.append(validate_rule_payload(item, partial=False))
        except ValueError as exc:
            logger.warning(f"Skipping invalid rule #{idx + 1} in {target}: {exc}")

    if not valid_rules:
        return 0

    await db.replace_or_append_metadata_rules(valid_rules, mode="replace")
    logger.info(f"Restored {len(valid_rules)} metadata rule(s) from {target}")
    return len(valid_rules)
