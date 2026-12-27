import asyncio
import copy
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence, Tuple

from app.config import (
    DEFAULT_MAPPING_FIELD_MODES,
    VALID_FIELD_MODES,
    VALID_MAPPING_PROVIDERS,
    normalize_mapping_field_modes,
    normalize_mapping_field_provider_priority,
    normalize_mapping_library_providers,
    normalize_mapping_provider_field_modes,
    normalize_mapping_provider_priority,
    settings,
)
from app.database import Database
from app.services.memory import advise_file_dontneed, release_memory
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
    AmazonProvider,
    BaseMetadataProvider,
    BookWalkerDumpManager,
    BookWalkerProvider,
    GoogleBooksProvider,
    HanashiMediaProvider,
    JNovelClubProvider,
    KoakumaProvider,
    MangaBakaDumpManager,
    MangaBakaProvider,
    MangaPassionProvider,
    MetadataCandidate,
    NhentaiProvider,
    OpenLibraryProvider,
    build_providers,
    compute_title_similarity,
    extract_volume_number,
    get_default_provider_names,
    get_provider_domain_hints,
    get_provider_labels,
    get_provider_names,
    get_provider_url_prefixes,
    get_weblink_autolink_provider_names,
)
from app.services.metadata_rules import (
    MetadataRuleService,
    VALID_TAXONOMY_FIELDS,
    _dedupe_authors,
    _dedupe_strings,
    _reaggregate_series_payload,
    build_case_canonical_map_from_counts,
    build_catalog_author_variants_by_lib,
    build_grimmory_writeback_payload,
    compile_rules,
    evaluate_book_rules,
    format_description_for_grimmory,
    has_active_taxonomy_normalization,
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
    "isbn",
)

DEFAULT_PROVIDERS = get_default_provider_names()
ALL_PROVIDERS = get_provider_names()


def _description_force_fields(
    final_snap: Dict[str, Any],
    merge_mode: str = "fill_missing",
    selected_fields: Optional[Iterable[str]] = None,
    field_modes: Optional[Dict[str, str]] = None,
) -> set:
    if selected_fields is not None and "description" not in set(selected_fields):
        return set()
    if isinstance(field_modes, dict):
        desc_mode = str(field_modes.get("description") or "").strip().lower()
        if desc_mode == "ignore":
            return set()
    desc_val = str(final_snap.get("description") or "")
    if "\n" in desc_val or "\r" in desc_val:
        return {"description"}
    return set()


MEDIA_TYPE_LABELS: Dict[str, str] = {
    "light_novel": "Light Novel",
    "manga": "Manga",
    "manhwa": "Manhwa",
    "manhua": "Manhua",
    "comic": "Comic",
    "doujinshi": "Doujinshi",
    "audiobook": "Audiobook",
    "artbook": "Artbook",
    "book": "Book",
}

_MEDIA_TYPE_ALIASES: Dict[str, str] = {
    "novel": "light_novel",
    "novels": "light_novel",
    "light novel": "light_novel",
    "light novels": "light_novel",
    "light_novel": "light_novel",
    "light-novel": "light_novel",
    "ln": "light_novel",
    "ranobe": "light_novel",
    "web novel": "light_novel",
    "web novel(s)": "light_novel",
    "manga": "manga",
    "mangas": "manga",
    "manhwa": "manhwa",
    "webtoon": "manhwa",
    "webtoons": "manhwa",
    "manhua": "manhua",
    "comic": "comic",
    "comics": "comic",
    "oel": "comic",
    "graphic novel": "comic",
    "graphic novels": "comic",
    "doujin": "doujinshi",
    "doujinshi": "doujinshi",
    "artistcg": "doujinshi",
    "cosplay": "doujinshi",
    "audiobook": "audiobook",
    "audiobooks": "audiobook",
    "audio book": "audiobook",
    "artbook": "artbook",
    "artbooks": "artbook",
    "art book": "artbook",
    "book": "book",
    "books": "book",
}

_LABEL_MEDIA_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:light\s*novels?|ranobe|web\s*novels?|ln)\b", re.IGNORECASE), "light_novel"),
    (re.compile(r"\b(?:manhwa|webtoons?)\b", re.IGNORECASE), "manhwa"),
    (re.compile(r"\bmanhua\b", re.IGNORECASE), "manhua"),
    (re.compile(r"\b(?:doujinshi|doujins?|hentai|koakuma|artist\s*cg)\b", re.IGNORECASE), "doujinshi"),
    (re.compile(r"\baudiobooks?\b", re.IGNORECASE), "audiobook"),
    (re.compile(r"\bart\s*books?\b", re.IGNORECASE), "artbook"),
    (re.compile(r"\b(?:comics?|graphic\s*novels?|oel)\b", re.IGNORECASE), "comic"),
    (re.compile(r"\bmangas?\b", re.IGNORECASE), "manga"),
)

_BRACKET_FORMAT_TAG_RE = re.compile(r"[\(\[]([^\)\]]+)[\)\]]")


def normalize_media_type_filter(raw: Optional[str]) -> str:
    """Normalizes a requested media-type filter value (`all`, `auto`, or canonical key)."""
    s = str(raw or "").strip().lower()
    if not s or s == "all":
        return "all"
    if s == "auto":
        return "auto"
    return _MEDIA_TYPE_ALIASES.get(s, "all")


def infer_media_type_from_label(text: Optional[str]) -> str:
    """Infers a canonical media type from a library/label string; returns '' for generic labels."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    for pat, mtype in _LABEL_MEDIA_PATTERNS:
        if pat.search(cleaned):
            return mtype
    return ""


def infer_media_type_from_context(
    library_name: Optional[str] = None,
    genres: Optional[Sequence[str]] = None,
    query: Optional[str] = None,
) -> str:
    """Infers media type from library name, unambiguous item genres, or explicit title format tags."""
    by_lib = infer_media_type_from_label(library_name)
    if by_lib:
        return by_lib

    if genres:
        found = set()
        for g in genres:
            gl = str(g or "").strip().lower()
            mapped = _MEDIA_TYPE_ALIASES.get(gl, "")
            if mapped and mapped != "book":
                found.add(mapped)
        if len(found) == 1:
            return next(iter(found))

    if query:
        for m in _BRACKET_FORMAT_TAG_RE.finditer(str(query)):
            inferred = infer_media_type_from_label(m.group(1))
            if inferred:
                return inferred

    return ""


def classify_candidate_media_type(cand: Any) -> str:
    """Classifies a MetadataCandidate (or serialized dict) into a canonical media-type key."""
    if cand is None:
        return ""
    if isinstance(cand, dict):
        extra = cand.get("extra") if isinstance(cand.get("extra"), dict) else {}
        genres = cand.get("genres") if isinstance(cand.get("genres"), list) else []
        title = str(cand.get("title") or "")
        provider = str(cand.get("provider") or "").lower()
    else:
        extra = getattr(cand, "extra", None) or {}
        if not isinstance(extra, dict):
            extra = {}
        genres = list(getattr(cand, "genres", None) or [])
        title = str(getattr(cand, "title", "") or "")
        provider = str(getattr(cand, "provider", "") or "").lower()

    raw_series_type = str(extra.get("series_type") or "").strip().lower()
    if raw_series_type in _MEDIA_TYPE_ALIASES:
        mapped = _MEDIA_TYPE_ALIASES[raw_series_type]
        if mapped != "book":
            return mapped

    cat_slug = str(extra.get("category_slug") or "").strip().lower()
    if cat_slug in ("doujinshi", "artistcg", "cosplay"):
        return "doujinshi"
    if cat_slug == "manga" and provider in ("koakuma", "nhentai"):
        return "doujinshi"

    for g in genres:
        gl = str(g or "").strip().lower()
        mapped = _MEDIA_TYPE_ALIASES.get(gl, "")
        if mapped and mapped != "book":
            return mapped

    for m in _BRACKET_FORMAT_TAG_RE.finditer(title):
        inferred = infer_media_type_from_label(m.group(1))
        if inferred:
            return inferred

    if raw_series_type == "book":
        return "book"
    return ""


def _normalize_isbn(raw: Any) -> str:
    cleaned = "".join(ch for ch in str(raw or "") if ch.isdigit() or ch in ("x", "X")).upper()
    if len(cleaned) in (10, 13):
        return cleaned
    return ""


_BW_FORMAT_PAREN_RE = re.compile(
    r"(?i)\s*(?:\((?:light novel|novel|manga|comic|digital|ebook)\)|\[(?:light novel|novel|manga|comic|digital|ebook)\])"
)
_BW_SIDE_STORY_RE = re.compile(
    r"(?i)\b(?:side\s+stor(?:y|ies)|short\s+stor(?:y|ies)|extra|special|fan\s*book|guide\s*book|"
    r"anthology|spin[\s\-]?off|gaiden|omake|bonus|interlude|ex|0\.5)\b"
)
_BW_NORM_VOL_RE = re.compile(r"(?i)\b(?:volume|vol\.?|band|bd\.?|tome|book|v)\s*0*(\d+(?:\.\d+)?)\b")
_BW_NORM_CH_RE = re.compile(r"(?i)(?:\b(?:chapter|ch\.?)\s*|#\s*)0*(\d+(?:\.\d+)?)\b")
_BW_NORM_PART_RE = re.compile(r"(?i)\b(?:part|pt\.?)\s*0*(\d+(?:\.\d+)?)\b")
_BW_HASH_NUM_RE = re.compile(r"#\s*(\d+(?:\.\d+)?)\b")
_BW_NON_ALNUM_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
_BW_WS_RE = re.compile(r"\s+")


def _strip_leading_zero_num(num_str: str) -> str:
    try:
        val = float(num_str)
        return str(int(val)) if val.is_integer() else f"{val:g}"
    except ValueError:
        return num_str


def _normalize_bw_volume_name(text: str) -> str:
    s = _BW_FORMAT_PAREN_RE.sub(" ", str(text or ""))
    s = _BW_NORM_VOL_RE.sub(lambda m: f" vol {_strip_leading_zero_num(m.group(1))} ", s)
    s = _BW_NORM_CH_RE.sub(lambda m: f" ch {_strip_leading_zero_num(m.group(1))} ", s)
    s = _BW_NORM_PART_RE.sub(lambda m: f" part {_strip_leading_zero_num(m.group(1))} ", s)
    s = _BW_NON_ALNUM_RE.sub(" ", s.lower())
    return _BW_WS_RE.sub(" ", s).strip()


def _is_side_story_or_extra(text: str) -> bool:
    return bool(_BW_SIDE_STORY_RE.search(str(text or "")))


def _extract_explicit_title_number(text: str) -> Optional[float]:
    raw = str(text or "")
    m_hash = _BW_HASH_NUM_RE.search(raw)
    if m_hash:
        try:
            return float(m_hash.group(1))
        except ValueError:
            pass
    return extract_volume_number(raw, fallback_number=None)


def _norm_bw_url(url: str) -> str:
    return str(url or "").strip().split("?")[0].rstrip("/").lower()


def _raw_isbn_has_dashes(raw_book: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(raw_book, dict):
        return False
    meta = raw_book.get("metadata") if isinstance(raw_book.get("metadata"), dict) else {}
    for val in (
        meta.get("isbn13"),
        meta.get("isbn10"),
        meta.get("isbn"),
        raw_book.get("isbn13"),
        raw_book.get("isbn10"),
        raw_book.get("isbn"),
    ):
        if val and "-" in str(val):
            return True
    return False


def _apply_extra_writeback_fields(
    wb_meta: Dict[str, Any],
    baseline_snap: Dict[str, Any],
    final_snap: Dict[str, Any],
    baseline_raw: Optional[Dict[str, Any]] = None,
) -> None:
    if final_snap["published_date"] != baseline_snap["published_date"] and final_snap["published_date"]:
        wb_meta["publishedDate"] = final_snap["published_date"]
    final_isbn = str(final_snap.get("isbn") or "").replace("-", "").strip()
    if final_isbn and (
        final_isbn != baseline_snap.get("isbn") or _raw_isbn_has_dashes(baseline_raw)
    ):
        wb_key = "isbn10" if len(final_isbn) == 10 else "isbn13"
        wb_meta[wb_key] = final_isbn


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
    raw_isbn = (
        meta.get("isbn13")
        or meta.get("isbn10")
        or meta.get("isbn")
        or raw_book.get("isbn13")
        or raw_book.get("isbn10")
        or raw_book.get("isbn")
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
        "isbn": _normalize_isbn(raw_isbn),
    }


def resolve_provider_order_for_library(
    library_id: Optional[int] = None,
    field: Optional[str] = None,
) -> List[str]:
    """
    Returns deterministic provider precedence order (highest priority first):
      1. Per-field override (`mapping_field_provider_priority[field]`), when `field` is given
      2. Global provider precedence (`mapping_provider_priority`)
      3. Per-library search providers (`mapping_library_providers[library_id]`)
      4. `ALL_PROVIDERS`
    """
    order: List[str] = []
    seen = set()

    def _extend(items: Iterable[str]) -> None:
        for p in items:
            low = str(p or "").strip().lower()
            if low and low not in seen:
                seen.add(low)
                order.append(low)

    if field:
        fk = str(field).strip().lower()
        field_prios = normalize_mapping_field_provider_priority(settings.mapping_field_provider_priority)
        _extend(field_prios.get(fk, []))

    _extend(normalize_mapping_provider_priority(settings.mapping_provider_priority))

    if library_id is not None:
        lib_map = normalize_mapping_library_providers(settings.mapping_library_providers)
        _extend(lib_map.get(str(library_id), []))

    _extend(get_provider_names())
    return order


def _value_matches_lower_candidates(
    field_name: str,
    cur_val: Any,
    lower_candidates: Sequence[Dict[str, Any]],
) -> bool:
    """
    Checks whether a non-empty baseline value already stored on a book equals the value
    from any lower-precedence provider candidate so a higher-precedence provider can
    supersede it under `fill_missing` without clobbering unrelated custom edits.
    """
    if not lower_candidates:
        return False

    if field_name in ("publisher", "language"):
        cur_s = str(cur_val or "").strip().lower()
        if not cur_s:
            return False
        for lc in lower_candidates:
            lv = str(lc.get(field_name) or "").strip().lower()
            if lv and lv == cur_s:
                return True
        return False

    if field_name == "description":
        cur_s = str(cur_val or "").strip()
        if not cur_s:
            return False
        for lc in lower_candidates:
            raw_desc = str(lc.get("description") or "").strip()
            if not raw_desc:
                continue
            if cur_s == raw_desc:
                return True
            fmt_desc = str(format_description_for_grimmory(raw_desc) or "").strip()
            if fmt_desc and cur_s == fmt_desc:
                return True
        return False

    if field_name == "published_date":
        cur_s = str(cur_val or "").strip()[:10]
        if not cur_s:
            return False
        for lc in lower_candidates:
            lv = str(lc.get("published_date") or "").strip()[:10]
            if lv and lv == cur_s:
                return True
        return False

    if field_name == "isbn":
        cur_s = _normalize_isbn(cur_val)
        if not cur_s:
            return False
        for lc in lower_candidates:
            lv = _normalize_isbn(lc.get("isbn"))
            if lv and lv == cur_s:
                return True
        return False

    if field_name == "age_rating":
        if cur_val is None:
            return False
        try:
            cur_i = int(cur_val)
        except (ValueError, TypeError):
            return False
        for lc in lower_candidates:
            raw_la = lc.get("age_rating")
            if raw_la is None:
                continue
            try:
                if int(raw_la) == cur_i:
                    return True
            except (ValueError, TypeError):
                continue
        return False

    if field_name == "content_rating":
        cur_s = str(cur_val or "").strip().upper()
        if not cur_s:
            return False
        for lc in lower_candidates:
            lv = str(lc.get("content_rating") or "").strip().upper()
            if lv and lv == cur_s:
                return True
        return False

    if field_name == "authors":
        cur_set = {
            str(a.get("name") if isinstance(a, dict) else a).strip().lower()
            for a in (cur_val or [])
            if str(a.get("name") if isinstance(a, dict) else a).strip()
        }
        if not cur_set:
            return False
        for lc in lower_candidates:
            lc_set = {
                str(a.get("name") if isinstance(a, dict) else a).strip().lower()
                for a in (lc.get("authors") or [])
                if str(a.get("name") if isinstance(a, dict) else a).strip()
            }
            if lc_set and lc_set == cur_set:
                return True
        return False

    if field_name in ("tags", "genres", "moods"):
        cur_set = {str(x).strip().lower() for x in (cur_val or []) if str(x or "").strip()}
        if not cur_set:
            return False
        for lc in lower_candidates:
            lc_set = {str(x).strip().lower() for x in (lc.get(field_name) or []) if str(x or "").strip()}
            if lc_set and lc_set == cur_set:
                return True
        return False

    return False


def _prepare_candidate_merge_entry(
    idx: int,
    candidate: Dict[str, Any],
    default_merge_mode: str,
    default_allowed_fields: Optional[set],
    default_field_modes: Optional[Dict[str, str]],
    provider_overrides_map: Dict[str, Dict[str, str]],
    opt: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, Any], str, Optional[set], Dict[str, str]]:
    eff_merge = default_merge_mode
    eff_allowed = default_allowed_fields
    eff_field_modes = default_field_modes
    if isinstance(opt, dict):
        if "merge_mode" in opt and opt["merge_mode"] in ("fill_missing", "merge", "overwrite"):
            eff_merge = opt["merge_mode"]
        if "selected_fields" in opt:
            sf = opt["selected_fields"]
            eff_allowed = set(sf) if sf is not None else None
        if "field_modes" in opt:
            eff_field_modes = opt["field_modes"]

    cand_provider = str((candidate or {}).get("provider") or "").strip().lower()
    prov_overrides = provider_overrides_map.get(cand_provider, {})
    norm_modes: Dict[str, str] = {}
    if isinstance(eff_field_modes, dict) or prov_overrides:
        merged_modes = dict(eff_field_modes) if isinstance(eff_field_modes, dict) else {}
        merged_modes.update(prov_overrides)
        for fk, fv in merged_modes.items():
            fks = str(fk).strip().lower()
            fvs = str(fv).strip().lower()
            if fks in MAPPING_FIELDS and fvs in VALID_FIELD_MODES:
                norm_modes[fks] = fvs
    return (idx, candidate, eff_merge, eff_allowed, norm_modes)


def _entry_mode_for(entry: Tuple[int, Dict[str, Any], str, Optional[set], Dict[str, str]], field_name: str) -> str:
    _, _, eff_merge, eff_allowed, norm_modes = entry
    if eff_allowed is not None and field_name not in eff_allowed:
        return "ignore"
    if field_name in norm_modes:
        return norm_modes[field_name]
    return eff_merge


def merge_candidates_into_book_raw(
    raw_book: Dict[str, Any],
    candidates: Sequence[Dict[str, Any]],
    merge_mode: str = "fill_missing",
    selected_fields: Optional[Iterable[str]] = None,
    field_modes: Optional[Dict[str, str]] = None,
    per_candidate_options: Optional[Sequence[Optional[Dict[str, Any]]]] = None,
    library_id: Optional[int] = None,
    field_provider_orders: Optional[Dict[str, Sequence[str]]] = None,
) -> Dict[str, Any]:
    """
    Pure helper that merges one or more normalized candidate payloads into a book's
    `raw_json` dict while respecting per-field and global provider precedence,
    per-provider field mode overrides, and claimed-field ownership.
    """
    if merge_mode not in ("fill_missing", "merge", "overwrite"):
        merge_mode = "fill_missing"

    updated = copy.deepcopy(raw_book) if isinstance(raw_book, dict) else {}
    if not candidates:
        return updated

    meta = updated.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
        updated["metadata"] = meta

    default_allowed = set(selected_fields) if selected_fields is not None else None
    provider_overrides_map = normalize_mapping_provider_field_modes(
        settings.mapping_provider_field_modes
    )
    field_prios = normalize_mapping_field_provider_priority(
        settings.mapping_field_provider_priority
    )
    global_prio = normalize_mapping_provider_priority(settings.mapping_provider_priority)
    lib_provs = (
        normalize_mapping_library_providers(settings.mapping_library_providers).get(str(library_id), [])
        if library_id is not None
        else []
    )

    entries: List[Tuple[int, Dict[str, Any], str, Optional[set], Dict[str, str]]] = []
    for idx, cand in enumerate(candidates):
        if not isinstance(cand, dict) or not cand:
            continue
        opt = (
            per_candidate_options[idx]
            if per_candidate_options is not None and idx < len(per_candidate_options)
            else None
        )
        entries.append(
            _prepare_candidate_merge_entry(
                idx=idx,
                candidate=cand,
                default_merge_mode=merge_mode,
                default_allowed_fields=default_allowed,
                default_field_modes=field_modes,
                provider_overrides_map=provider_overrides_map,
                opt=opt,
            )
        )
    if not entries:
        return updated

    def _ordered_entries_for(field_name: str) -> List[Tuple[int, Dict[str, Any], str, Optional[set], Dict[str, str]]]:
        explicit: List[str] = []
        seen = set()
        if isinstance(field_provider_orders, dict) and field_name in field_provider_orders:
            src_seq: Iterable[str] = field_provider_orders[field_name]
        else:
            src_seq = list(field_prios.get(field_name, [])) + list(global_prio) + list(lib_provs)
        for p in src_seq:
            low = str(p or "").strip().lower()
            if low and low not in seen:
                seen.add(low)
                explicit.append(low)
        if not explicit:
            return entries
        rank = {p: i for i, p in enumerate(explicit)}
        fallback_rank = len(explicit)
        return sorted(
            entries,
            key=lambda e: (rank.get(str(e[1].get("provider") or "").strip().lower(), fallback_rank), e[0]),
        )

    cur = _extract_book_snapshot(updated)

    # Authors (list of dicts)
    ordered_auth = _ordered_entries_for("authors")
    claimed = False
    for pos, entry in enumerate(ordered_auth):
        f_mode = _entry_mode_for(entry, "authors")
        if f_mode == "ignore":
            continue
        candidate = entry[1]
        cand_auths = _dedupe_authors([
            {"name": str(a.get("name") if isinstance(a, dict) else a).strip(), "role": "writer"}
            for a in (candidate.get("authors") or [])
            if str(a.get("name") if isinstance(a, dict) else a).strip()
        ])
        if not cand_auths:
            continue
        lower_cands = [e[1] for e in ordered_auth[pos + 1:]]
        if claimed:
            if f_mode == "merge":
                meta["authors"] = _dedupe_authors(cur["authors"] + cand_auths)
                updated.pop("authors", None)
                cur["authors"] = meta["authors"]
            continue
        cur_names = {str(a.get("name") or "").strip().lower() for a in cur["authors"] if str(a.get("name") or "").strip()}
        cand_names = {str(a.get("name") or "").strip().lower() for a in cand_auths if str(a.get("name") or "").strip()}
        if (
            f_mode == "overwrite"
            or not cur["authors"]
            or (f_mode == "fill_missing" and _value_matches_lower_candidates("authors", cur["authors"], lower_cands))
        ):
            meta["authors"] = cand_auths
            updated.pop("authors", None)
            cur["authors"] = cand_auths
            claimed = True
        elif f_mode == "merge":
            meta["authors"] = _dedupe_authors(cur["authors"] + cand_auths)
            updated.pop("authors", None)
            cur["authors"] = meta["authors"]
            claimed = True
        elif cur_names and cur_names == cand_names:
            claimed = True

    # String list taxonomy fields
    for field_name in ("tags", "genres", "moods"):
        ordered_f = _ordered_entries_for(field_name)
        claimed = False
        for pos, entry in enumerate(ordered_f):
            f_mode = _entry_mode_for(entry, field_name)
            if f_mode == "ignore":
                continue
            cand_list = _dedupe_strings([str(x) for x in (entry[1].get(field_name) or [])])
            if not cand_list:
                continue
            lower_cands = [e[1] for e in ordered_f[pos + 1:]]
            if claimed:
                if f_mode == "merge":
                    meta[field_name] = _dedupe_strings(cur[field_name] + cand_list)
                    if field_name == "genres":
                        for stale_g in ("categories", "category", "genre"):
                            meta.pop(stale_g, None)
                    updated.pop(field_name, None)
                    cur[field_name] = meta[field_name]
                continue
            cur_set = {str(x).strip().lower() for x in cur[field_name] if str(x or "").strip()}
            cand_set = {str(x).strip().lower() for x in cand_list if str(x or "").strip()}
            if (
                f_mode == "overwrite"
                or not cur[field_name]
                or (f_mode == "fill_missing" and _value_matches_lower_candidates(field_name, cur[field_name], lower_cands))
            ):
                meta[field_name] = cand_list
                if field_name == "genres":
                    for stale_g in ("categories", "category", "genre"):
                        meta.pop(stale_g, None)
                updated.pop(field_name, None)
                cur[field_name] = cand_list
                claimed = True
            elif f_mode == "merge":
                meta[field_name] = _dedupe_strings(cur[field_name] + cand_list)
                if field_name == "genres":
                    for stale_g in ("categories", "category", "genre"):
                        meta.pop(stale_g, None)
                updated.pop(field_name, None)
                cur[field_name] = meta[field_name]
                claimed = True
            elif cur_set and cur_set == cand_set:
                claimed = True

    # Scalar text fields
    ordered_pub = _ordered_entries_for("publisher")
    claimed = False
    for pos, entry in enumerate(ordered_pub):
        pub_mode = _entry_mode_for(entry, "publisher")
        if pub_mode == "ignore" or claimed:
            continue
        cand_pub = str(entry[1].get("publisher") or "").strip()
        if not cand_pub:
            continue
        lower_cands = [e[1] for e in ordered_pub[pos + 1:]]
        if (
            pub_mode == "overwrite"
            or not cur["publisher"]
            or (pub_mode == "fill_missing" and _value_matches_lower_candidates("publisher", cur["publisher"], lower_cands))
        ):
            meta["publisher"] = cand_pub
            meta.pop("publishers", None)
            meta.pop("imprint", None)
            cur["publisher"] = cand_pub
            claimed = True
        elif str(cur["publisher"]).strip().lower() == cand_pub.lower():
            claimed = True

    ordered_lang = _ordered_entries_for("language")
    claimed = False
    for pos, entry in enumerate(ordered_lang):
        lang_mode = _entry_mode_for(entry, "language")
        if lang_mode == "ignore" or claimed:
            continue
        cand_lang = str(entry[1].get("language") or "").strip()
        if not cand_lang:
            continue
        lower_cands = [e[1] for e in ordered_lang[pos + 1:]]
        if (
            lang_mode == "overwrite"
            or not cur["language"]
            or (lang_mode == "fill_missing" and _value_matches_lower_candidates("language", cur["language"], lower_cands))
        ):
            meta["language"] = cand_lang
            updated.pop("language", None)
            cur["language"] = cand_lang
            claimed = True
        elif str(cur["language"]).strip().lower() == cand_lang.lower():
            claimed = True

    ordered_desc = _ordered_entries_for("description")
    claimed = False
    for pos, entry in enumerate(ordered_desc):
        desc_mode = _entry_mode_for(entry, "description")
        if desc_mode == "ignore" or claimed:
            continue
        cand_desc = str(entry[1].get("description") or "").strip()
        if not cand_desc:
            continue
        lower_cands = [e[1] for e in ordered_desc[pos + 1:]]
        if (
            desc_mode == "overwrite"
            or not cur["description"]
            or (desc_mode == "fill_missing" and _value_matches_lower_candidates("description", cur["description"], lower_cands))
        ):
            meta["description"] = cand_desc
            meta.pop("summary", None)
            meta.pop("synopsis", None)
            for top_k in ("description", "summary", "synopsis"):
                updated.pop(top_k, None)
            cur["description"] = cand_desc
            claimed = True
        else:
            cur_d = str(cur["description"]).strip()
            fmt_d = str(format_description_for_grimmory(cand_desc) or "").strip()
            if cur_d == cand_desc or (fmt_d and cur_d == fmt_d):
                claimed = True

    ordered_date = _ordered_entries_for("published_date")
    claimed = False
    for pos, entry in enumerate(ordered_date):
        date_mode = _entry_mode_for(entry, "published_date")
        if date_mode == "ignore" or claimed:
            continue
        cand_date = str(entry[1].get("published_date") or "").strip()[:10]
        if not cand_date:
            continue
        lower_cands = [e[1] for e in ordered_date[pos + 1:]]
        if (
            date_mode == "overwrite"
            or not cur["published_date"]
            or (date_mode == "fill_missing" and _value_matches_lower_candidates("published_date", cur["published_date"], lower_cands))
        ):
            meta["publishedDate"] = cand_date
            if date_mode == "overwrite" or not meta.get("releaseDate") or _value_matches_lower_candidates("published_date", cur["published_date"], lower_cands):
                meta["releaseDate"] = cand_date
            cur["published_date"] = cand_date
            claimed = True
        elif str(cur["published_date"]).strip()[:10] == cand_date:
            claimed = True

    # Ratings
    ordered_age = _ordered_entries_for("age_rating")
    claimed = False
    for pos, entry in enumerate(ordered_age):
        age_mode = _entry_mode_for(entry, "age_rating")
        if age_mode == "ignore" or entry[1].get("age_rating") is None:
            continue
        try:
            cand_age = int(entry[1]["age_rating"])
        except (ValueError, TypeError):
            continue
        if cand_age < 0:
            continue
        lower_cands = [e[1] for e in ordered_age[pos + 1:]]
        if claimed:
            if age_mode == "merge" and cur["age_rating"] is not None:
                meta["ageRating"] = max(cur["age_rating"], cand_age)
                cur["age_rating"] = meta["ageRating"]
            continue
        if (
            age_mode == "overwrite"
            or cur["age_rating"] is None
            or (age_mode == "fill_missing" and _value_matches_lower_candidates("age_rating", cur["age_rating"], lower_cands))
        ):
            meta["ageRating"] = cand_age
            cur["age_rating"] = cand_age
            claimed = True
        elif age_mode == "merge":
            meta["ageRating"] = max(cur["age_rating"], cand_age)
            cur["age_rating"] = meta["ageRating"]
            claimed = True
        elif cur["age_rating"] == cand_age:
            claimed = True

    ordered_cr = _ordered_entries_for("content_rating")
    claimed = False
    for pos, entry in enumerate(ordered_cr):
        cr_mode = _entry_mode_for(entry, "content_rating")
        if cr_mode == "ignore" or not entry[1].get("content_rating"):
            continue
        cand_cr = str(entry[1]["content_rating"]).strip().upper()
        if cand_cr not in VALID_CONTENT_RATINGS:
            continue
        lower_cands = [e[1] for e in ordered_cr[pos + 1:]]
        if claimed:
            if cr_mode == "merge" and cur["content_rating"] is not None:
                meta["contentRating"] = pick_higher_content_rating(cur["content_rating"], cand_cr)
                cur["content_rating"] = meta["contentRating"]
            continue
        if (
            cr_mode == "overwrite"
            or cur["content_rating"] is None
            or (cr_mode == "fill_missing" and _value_matches_lower_candidates("content_rating", cur["content_rating"], lower_cands))
        ):
            meta["contentRating"] = cand_cr
            cur["content_rating"] = cand_cr
            claimed = True
        elif cr_mode == "merge":
            meta["contentRating"] = pick_higher_content_rating(cur["content_rating"], cand_cr)
            cur["content_rating"] = meta["contentRating"]
            claimed = True
        elif cur["content_rating"] == cand_cr:
            claimed = True

    # ISBN (respects ignore / fill_missing / overwrite; always removes dashes)
    ordered_isbn = _ordered_entries_for("isbn")
    claimed = False
    for pos, entry in enumerate(ordered_isbn):
        isbn_mode = _entry_mode_for(entry, "isbn")
        if isbn_mode == "ignore":
            continue
        cand_isbn = _normalize_isbn(entry[1].get("isbn"))
        raw_has_dash = _raw_isbn_has_dashes(updated)
        if claimed:
            if raw_has_dash:
                for ik in ("isbn13", "isbn10", "isbn"):
                    if meta.get(ik):
                        meta[ik] = str(meta[ik]).replace("-", "").strip()
                    if updated.get(ik):
                        updated[ik] = str(updated[ik]).replace("-", "").strip()
            continue
        lower_cands = [e[1] for e in ordered_isbn[pos + 1:]]
        if cand_isbn and (
            isbn_mode == "overwrite"
            or not cur["isbn"]
            or raw_has_dash
            or (isbn_mode == "fill_missing" and _value_matches_lower_candidates("isbn", cur["isbn"], lower_cands))
        ):
            if len(cand_isbn) == 13:
                meta["isbn13"] = cand_isbn
                if isbn_mode == "overwrite" or raw_has_dash or _value_matches_lower_candidates("isbn", cur["isbn"], lower_cands):
                    meta.pop("isbn10", None)
                    meta.pop("isbn", None)
            elif len(cand_isbn) == 10:
                meta["isbn10"] = cand_isbn
                if isbn_mode == "overwrite" or raw_has_dash or _value_matches_lower_candidates("isbn", cur["isbn"], lower_cands):
                    meta.pop("isbn13", None)
                    meta.pop("isbn", None)
            cur["isbn"] = cand_isbn
            claimed = True
        elif cand_isbn and cur["isbn"] == cand_isbn:
            claimed = True
        elif raw_has_dash:
            for ik in ("isbn13", "isbn10", "isbn"):
                if meta.get(ik):
                    meta[ik] = str(meta[ik]).replace("-", "").strip()
                if updated.get(ik):
                    updated[ik] = str(updated[ik]).replace("-", "").strip()

    return updated


def merge_candidate_into_book_raw(
    raw_book: Dict[str, Any],
    candidate: Dict[str, Any],
    merge_mode: str = "fill_missing",
    selected_fields: Optional[Iterable[str]] = None,
    field_modes: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Pure helper that merges a normalized candidate payload into a book's `raw_json` dict
    according to per-field `field_modes` (or fallback `merge_mode` + `selected_fields`).
    """
    return merge_candidates_into_book_raw(
        raw_book,
        [candidate],
        merge_mode=merge_mode,
        selected_fields=selected_fields,
        field_modes=field_modes,
    )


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
        bookwalker_manager: Optional[BookWalkerDumpManager] = None,
    ):
        self.db = db
        self.metadata_rule_service = metadata_rule_service
        self.mangabaka_manager = mangabaka_manager or MangaBakaDumpManager()
        self.bookwalker_manager = bookwalker_manager or BookWalkerDumpManager()
        self.providers: Dict[str, BaseMetadataProvider] = build_providers(
            mangabaka_manager=self.mangabaka_manager,
            bookwalker_manager=self.bookwalker_manager,
        )
        # Convenience attributes retained for direct access and test overrides.
        self.mangabaka_provider: MangaBakaProvider = self.providers["mangabaka"]  # type: ignore[assignment]
        self.jnovel_provider: JNovelClubProvider = self.providers["jnovel"]  # type: ignore[assignment]
        self.bookwalker_provider: BookWalkerProvider = self.providers["bookwalker"]  # type: ignore[assignment]
        self.koakuma_provider: KoakumaProvider = self.providers["koakuma"]  # type: ignore[assignment]
        self.nhentai_provider: NhentaiProvider = self.providers["nhentai"]  # type: ignore[assignment]
        self.hanashi_provider: HanashiMediaProvider = self.providers["hanashi"]  # type: ignore[assignment]
        self.mangapassion_provider: MangaPassionProvider = self.providers["mangapassion"]  # type: ignore[assignment]
        self.openlibrary_provider: OpenLibraryProvider = self.providers["openlibrary"]  # type: ignore[assignment]
        self.googlebooks_provider: GoogleBooksProvider = self.providers["googlebooks"]  # type: ignore[assignment]
        self.amazon_provider: AmazonProvider = self.providers["amazon"]  # type: ignore[assignment]
        self._worker_task: Optional[asyncio.Task] = None
        self._stop_requested = False
        self._apply_queue: List[Dict[str, Any]] = []
        self._apply_task: Optional[asyncio.Task] = None
        self._db_update_schedule_event = asyncio.Event()
        self._mappings_backup_event = asyncio.Event()
        self._bw_backfill_lock = asyncio.Lock()
        self._bw_backfill_db_sig: Optional[Tuple[str, int, int]] = None
        self._bw_backfill_checked: Dict[str, str] = {}
        self.worker_status: Dict[str, Any] = {
            "is_running": False,
            "current_item": "-",
            "processed_count": 0,
            "matched_count": 0,
            "error_count": 0,
            "logs": [],
        }
        self.apply_status: Dict[str, Any] = {
            "is_running": False,
            "current_label": None,
            "current_queue_id": None,
            "queued_count": 0,
            "completed_count": 0,
            "error_count": 0,
            "last_message": None,
            "last_error": None,
            "seq": 0,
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

    def get_apply_status(self) -> Dict[str, Any]:
        snap = dict(self.apply_status)
        snap["is_running"] = bool(self._apply_task is not None and not self._apply_task.done())
        snap["queued_count"] = len(self._apply_queue)
        return snap

    def _ensure_apply_worker(self) -> None:
        if self._apply_task is not None and not self._apply_task.done():
            return

        async def _apply_worker_loop() -> None:
            try:
                while self._apply_queue:
                    job = self._apply_queue.pop(0)
                    qid = int(job["queue_id"])
                    label = str(job["label"])
                    kind = str(job["kind"])
                    params = dict(job["params"])

                    self.apply_status["is_running"] = True
                    self.apply_status["current_label"] = label
                    self.apply_status["current_queue_id"] = qid
                    self.apply_status["queued_count"] = len(self._apply_queue)

                    try:
                        if kind == "bookwalker_series":
                            res = await self.apply_bookwalker_series_mapping(
                                queue_id=qid,
                                mappings=params["mappings"],
                                merge_mode=params.get("merge_mode", "fill_missing"),
                                selected_fields=params.get("selected_fields"),
                                field_modes=params.get("field_modes"),
                                apply_rules=bool(params.get("apply_rules", True)),
                                writeback=bool(params.get("writeback", True)),
                                token=None,
                            )
                        else:
                            res = await self.approve_item(
                                qid,
                                merge_mode=params.get("merge_mode", "fill_missing"),
                                selected_fields=params.get("selected_fields"),
                                field_modes=params.get("field_modes"),
                                apply_rules=bool(params.get("apply_rules", True)),
                                writeback=bool(params.get("writeback", True)),
                                token=None,
                            )

                        if res is None:
                            raise ValueError("Mapping queue item not found")

                        errs = int(res.get("error_count") or 0)
                        affected = int(res.get("affected_books") or 0)
                        wb_cnt = int(res.get("written_back_books") or 0)
                        self.apply_status["completed_count"] += 1
                        if errs:
                            self.apply_status["error_count"] += errs
                            self.apply_status["last_error"] = (
                                f'Applied "{label}" with {errs} error(s) '
                                f'({affected} book(s), {wb_cnt} written back).'
                            )
                            self.apply_status["last_message"] = self.apply_status["last_error"]
                        else:
                            self.apply_status["last_error"] = None
                            self.apply_status["last_message"] = (
                                f'Applied "{label}": {affected} book(s) '
                                f'({wb_cnt} written back).'
                            )
                        self.apply_status["seq"] += 1
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        reason = str(exc).strip() or type(exc).__name__
                        logger.warning(f"Background mapping apply failed for queue item {qid} ({label}): {reason}")
                        try:
                            await self.db.update_mapping_queue_item(
                                qid,
                                {"status": "error", "error_message": reason},
                            )
                        except Exception:
                            pass
                        self.apply_status["error_count"] += 1
                        self.apply_status["last_error"] = f'Failed "{label}": {reason}'
                        self.apply_status["last_message"] = self.apply_status["last_error"]
                        self.apply_status["seq"] += 1
            finally:
                self.apply_status["is_running"] = False
                self.apply_status["current_label"] = None
                self.apply_status["current_queue_id"] = None
                self.apply_status["queued_count"] = len(self._apply_queue)
                release_memory(clear_caches=False)

        self._apply_task = asyncio.create_task(_apply_worker_loop())

    async def enqueue_apply_job(
        self,
        queue_id: int,
        kind: Literal["approve", "bookwalker_series"],
        params: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        item = await self.db.get_mapping_queue_item(queue_id)
        if not item:
            return None
        if kind == "approve":
            proposed = item.get("proposed_metadata")
            if not isinstance(proposed, dict) or not proposed:
                raise ValueError("Cannot approve queue item without a selected metadata candidate")

        updated_item = await self.db.update_mapping_queue_item(
            queue_id,
            {"status": "applying", "error_message": None},
        )
        label = str(item.get("target_name") or item.get("series_name") or f"Item #{queue_id}")

        replaced = False
        for existing in self._apply_queue:
            if int(existing["queue_id"]) == int(queue_id):
                existing["kind"] = kind
                existing["params"] = dict(params)
                existing["label"] = label
                replaced = True
                break
        if not replaced:
            self._apply_queue.append({
                "queue_id": int(queue_id),
                "label": label,
                "kind": kind,
                "params": dict(params),
            })

        self.apply_status["queued_count"] = len(self._apply_queue)
        self._ensure_apply_worker()
        return {
            "queued": True,
            "item": updated_item,
            "apply_status": self.get_apply_status(),
        }

    def get_koakuma_status(self) -> Dict[str, Any]:
        return {
            "url": (settings.koakuma_url or "").strip(),
            "configured": bool((settings.koakuma_url or "").strip()),
            "has_api_key": bool((settings.koakuma_api_key or "").strip()),
        }

    def get_nhentai_status(self) -> Dict[str, Any]:
        return {
            "has_api_key": bool((settings.nhentai_api_key or "").strip()),
        }

    def get_googlebooks_status(self) -> Dict[str, Any]:
        return {
            "has_api_key": bool((settings.google_books_api_key or "").strip()),
        }

    def get_amazon_status(self) -> Dict[str, Any]:
        from app.services.metadata_providers.amazon import normalize_amazon_domain

        return {
            "domain": normalize_amazon_domain(getattr(settings, "amazon_domain", "amazon.com")),
        }

    def get_provider_health_summary(self) -> List[Dict[str, Any]]:
        mb = self.get_mangabaka_status()
        bw = self.get_bookwalker_status()
        koa = self.get_koakuma_status()
        nh = self.get_nhentai_status()
        gb = self.get_googlebooks_status()
        amz = self.get_amazon_status()
        return [
            {
                "provider": "mangabaka",
                "label": "MangaBaka",
                "state": "ok" if mb.get("installed") else "warn",
                "summary": f"DB {mb.get('dump_date')}" if mb.get("installed") and mb.get("dump_date") else ("Installed" if mb.get("installed") else "Not downloaded"),
                "href": "/mapping",
            },
            {
                "provider": "bookwalker",
                "label": "BOOK☆WALKER",
                "state": "ok" if bw.get("installed") else "warn",
                "summary": f"DB {bw.get('dump_date')}" if bw.get("installed") and bw.get("dump_date") else ("Installed" if bw.get("installed") else "Not downloaded"),
                "href": "/mapping",
            },
            {
                "provider": "koakuma",
                "label": "Koakuma",
                "state": "ok" if koa.get("has_api_key") else "neutral",
                "summary": "API Key Set" if koa.get("has_api_key") else "Add API Key",
                "href": "/settings#mapping-providers-settings",
            },
            {
                "provider": "nhentai",
                "label": "nhentai",
                "state": "ok",
                "summary": "API Key Set" if nh.get("has_api_key") else "Public API v2",
                "href": "/settings#mapping-providers-settings",
            },
            {
                "provider": "googlebooks",
                "label": "Google Books",
                "state": "ok" if gb.get("has_api_key") else "neutral",
                "summary": "API Key Set" if gb.get("has_api_key") else "Optional API Key",
                "href": "/settings#mapping-providers-settings",
            },
            {
                "provider": "amazon",
                "label": "Amazon",
                "state": "ok",
                "summary": amz.get("domain") or "amazon.com",
                "href": "/settings#mapping-providers-settings",
            },
        ]

    @staticmethod
    def get_library_providers(library_id: Optional[int]) -> Optional[List[str]]:
        if library_id is None:
            return None
        lib_map = normalize_mapping_library_providers(settings.mapping_library_providers)
        configured = lib_map.get(str(library_id))
        return list(configured) if configured else None

    def notify_db_schedule_changed(self) -> None:
        self._db_update_schedule_event.set()

    def notify_mappings_backup_schedule_changed(self) -> None:
        self._mappings_backup_event.set()

    async def start_mappings_backup_loop(self) -> None:
        """Periodically exports metadata mappings to metadata_mappings.json."""
        while True:
            try:
                self._mappings_backup_event.clear()
                interval_minutes = max(0, int(settings.mappings_backup_interval_minutes or 0))
                if interval_minutes <= 0:
                    try:
                        await asyncio.wait_for(self._mappings_backup_event.wait(), timeout=60.0)
                    except asyncio.TimeoutError:
                        pass
                    continue

                try:
                    await asyncio.wait_for(
                        self._mappings_backup_event.wait(),
                        timeout=interval_minutes * 60.0,
                    )
                    continue
                except asyncio.TimeoutError:
                    pass

                if max(0, int(settings.mappings_backup_interval_minutes or 0)) <= 0:
                    continue

                has_rows = await self.db.has_mapping_backup_rows()
                target = settings.resolve_mappings_path()
                if has_rows or target.exists():
                    info = await save_mappings_file(self.db, target)
                    logger.info(
                        f"Periodic mappings backup saved to {info['path']} "
                        f"({info['mapping_queue']} queue item(s), {info['book_provider_mappings']} book mapping(s))"
                    )
                else:
                    logger.debug("Periodic mappings backup skipped (no mappings in database yet)")
            except asyncio.CancelledError:
                logger.info("Periodic mappings backup loop cancelled")
                break
            except Exception as exc:
                logger.warning(f"Periodic mappings backup failed: {exc}")
                await asyncio.sleep(60)

    @staticmethod
    def _compute_next_check_info(
        base_status: Dict[str, Any],
        interval_hours: int,
    ) -> Tuple[int, Optional[str], Optional[float]]:
        eff_hours = max(0, int(interval_hours or 0))
        if eff_hours <= 0 or not base_status.get("installed"):
            return eff_hours, None, None
        now = datetime.now(timezone.utc)
        updated_raw = base_status.get("updated_at")
        last_dt: Optional[datetime] = None
        if isinstance(updated_raw, str) and updated_raw.strip():
            try:
                parsed = datetime.fromisoformat(updated_raw.strip().replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                last_dt = parsed.astimezone(timezone.utc)
            except Exception:
                last_dt = None
        if last_dt is None:
            next_dt = now + timedelta(hours=eff_hours)
        else:
            next_dt = last_dt + timedelta(hours=eff_hours)
        secs_until = (next_dt - now).total_seconds()
        return eff_hours, next_dt.isoformat(), secs_until

    def get_mangabaka_status(self) -> Dict[str, Any]:
        base = self.mangabaka_manager.get_status()
        hrs, next_iso, _ = self._compute_next_check_info(base, settings.mangabaka_update_interval_hours)
        return {**base, "update_interval_hours": hrs, "next_check_at": next_iso}

    def get_bookwalker_status(self) -> Dict[str, Any]:
        base = self.bookwalker_manager.get_status()
        hrs, next_iso, _ = self._compute_next_check_info(base, settings.bookwalker_update_interval_hours)
        return {**base, "update_interval_hours": hrs, "next_check_at": next_iso}

    async def start_db_update_loop(self) -> None:
        """
        Periodically checks MangaBaka and BOOK☆WALKER local SQLite dumps for updates
        according to MANGABAKA_UPDATE_INTERVAL_HOURS / BOOKWALKER_UPDATE_INTERVAL_HOURS
        (default 24h, 0 to disable). Only checks dumps that are already installed.
        """
        startup_grace = True
        while True:
            try:
                self._db_update_schedule_event.clear()
                mb_base = self.mangabaka_manager.get_status()
                bw_base = self.bookwalker_manager.get_status()
                _, _, mb_secs = self._compute_next_check_info(mb_base, settings.mangabaka_update_interval_hours)
                _, _, bw_secs = self._compute_next_check_info(bw_base, settings.bookwalker_update_interval_hours)

                due_candidates: List[float] = []
                if mb_secs is not None:
                    due_candidates.append(mb_secs)
                if bw_secs is not None:
                    due_candidates.append(bw_secs)

                if not due_candidates:
                    await self._db_update_schedule_event.wait()
                    startup_grace = False
                    continue

                wait_secs = min(due_candidates)
                if startup_grace and wait_secs < 60.0:
                    wait_secs = 60.0
                startup_grace = False

                if wait_secs > 0:
                    # Wake up periodically (max 1h) so sidecar changes are respected
                    timeout = min(wait_secs, 3600.0)
                    try:
                        await asyncio.wait_for(self._db_update_schedule_event.wait(), timeout=timeout)
                        continue
                    except asyncio.TimeoutError:
                        pass

                # Re-check which provider(s) are due now
                for name, mgr, interval_val in (
                    ("MangaBaka", self.mangabaka_manager, settings.mangabaka_update_interval_hours),
                    ("BOOK☆WALKER", self.bookwalker_manager, settings.bookwalker_update_interval_hours),
                ):
                    st_now = mgr.get_status()
                    _, _, secs_now = self._compute_next_check_info(st_now, interval_val)
                    if secs_now is None or secs_now > 5.0 or st_now.get("is_downloading"):
                        continue
                    try:
                        logger.info(f"Scheduled {name} local DB update check started (interval={interval_val}h)...")
                        await mgr.download_and_install(force=False)
                        if name == "BOOK☆WALKER":
                            try:
                                before_keys = await self.db.get_active_missing_book_keys()
                                await self.refresh_all_missing_books()
                                after_keys = await self.db.get_active_missing_book_keys()
                                new_keys = list(after_keys - before_keys)
                                if new_keys:
                                    new_items = await self.db.get_missing_books_by_keys(new_keys)
                                    if new_items:
                                        from app.services.notifications import notification_service
                                        await notification_service.notify_new_missing_releases(new_items)
                            except Exception as miss_err:
                                logger.debug(f"Post-update missing books refresh skipped: {miss_err}")
                        try:
                            await self.db.checkpoint("PASSIVE")
                        except Exception:
                            pass
                        release_memory(clear_caches=False)
                    except Exception as exc:
                        logger.warning(f"Scheduled {name} local DB update check failed: {exc}")
                        await asyncio.sleep(60)
            except asyncio.CancelledError:
                logger.info("Background local DB auto-update scheduler cancelled")
                break
            except Exception as exc:
                logger.error(f"Error in background local DB auto-update scheduler: {exc}")
                await asyncio.sleep(60)

    async def close(self) -> None:
        self.stop_worker()
        if self._apply_task is not None and not self._apply_task.done():
            self._apply_task.cancel()
        self.mangabaka_manager.cancel_download()
        self.bookwalker_manager.cancel_download()
        for prov in self.providers.values():
            await prov.close()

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
        explicit_provs = (
            self._normalize_providers(providers)
            if providers
            else None
        )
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
                row_lib_id = int(row.get("library_id") or 1)
                row_provs = explicit_provs or self.get_library_providers(row_lib_id) or list(DEFAULT_PROVIDERS)
                items_to_queue.append({
                    "target_type": "series",
                    "target_id": str(row["id"]),
                    "library_id": row_lib_id,
                    "target_name": str(row.get("name") or f"Series {row['id']}"),
                    "series_name": str(row.get("name") or ""),
                    "volume_number": None,
                    "providers": list(row_provs),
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
                row_lib_id = int(row.get("library_id") or 1)
                row_provs = explicit_provs or self.get_library_providers(row_lib_id) or list(DEFAULT_PROVIDERS)
                items_to_queue.append({
                    "target_type": "book",
                    "target_id": str(row["id"]),
                    "library_id": row_lib_id,
                    "target_name": b_name,
                    "series_name": str(row.get("series_name") or ""),
                    "volume_number": extract_volume_number(b_name, row.get("number")),
                    "providers": list(row_provs),
                })

        counts = await self.db.enqueue_mapping_items(items_to_queue, include_rejected=include_rejected)
        return {
            **counts,
            "target_type": target_type,
            "total_evaluated": len(rows),
        }

    @staticmethod
    def get_mapping_preferences() -> Dict[str, Any]:
        return {
            "mapping_auto_apply_manual_url": bool(settings.mapping_auto_apply_manual_url),
            "mapping_auto_link_weblinks": settings.get_weblink_autolink_map(),
            "mapping_auto_link_koakuma_weblink": bool(settings.mapping_auto_link_koakuma_weblink),
            "mapping_auto_link_nhentai_weblink": bool(settings.mapping_auto_link_nhentai_weblink),
            "mapping_auto_crossmatch_bookwalker_mangabaka": bool(settings.mapping_auto_crossmatch_bookwalker_mangabaka),
            "mapping_auto_apply_bookwalker_mangabaka_url": bool(settings.mapping_auto_apply_bookwalker_mangabaka_url),
            "mapping_writeback_enabled": bool(settings.mapping_writeback_enabled),
            "mapping_apply_rules": bool(settings.mapping_apply_rules),
            "mapping_field_modes": normalize_mapping_field_modes(settings.mapping_field_modes),
            "mapping_library_providers": normalize_mapping_library_providers(settings.mapping_library_providers),
            "mapping_provider_priority": normalize_mapping_provider_priority(settings.mapping_provider_priority),
            "mapping_field_provider_priority": normalize_mapping_field_provider_priority(settings.mapping_field_provider_priority),
            "mapping_provider_field_modes": normalize_mapping_provider_field_modes(settings.mapping_provider_field_modes),
            "mangabaka_update_interval_hours": max(0, int(settings.mangabaka_update_interval_hours or 0)),
            "bookwalker_update_interval_hours": max(0, int(settings.bookwalker_update_interval_hours or 0)),
        }

    def resolve_provider_order(self, library_id: Optional[int], field: Optional[str] = None) -> List[str]:
        """Returns deterministic provider priority order for `library_id` (and optional `field`)."""
        return resolve_provider_order_for_library(library_id, field=field)

    async def _build_ordered_merge_inputs(
        self,
        target_type: str,
        target_id: str,
        library_id: int,
        proposed: Dict[str, Any],
        merge_mode: str,
        selected_fields: Optional[Iterable[str]],
        field_modes: Optional[Dict[str, str]],
    ) -> Tuple[List[Dict[str, Any]], Optional[List[Optional[Dict[str, Any]]]]]:
        """
        Loads any other linked providers for `(target_type, target_id)` so previews and
        approvals respect per-field and global provider precedence when multiple providers
        are mapped. Returns `([proposed], None)` when no sibling links exist.
        """
        prop_prov = str((proposed or {}).get("provider") or "").strip().lower()
        links = await self.db.get_target_provider_links(str(target_type).strip().lower(), str(target_id).strip())
        siblings = [
            lnk
            for lnk in links
            if lnk.get("provider") != prop_prov
            and isinstance(lnk.get("proposed_metadata"), dict)
            and lnk["proposed_metadata"]
        ]
        if not siblings:
            return [proposed], None

        global_defaults = normalize_mapping_field_modes(settings.mapping_field_modes)
        caller_opt = {
            "merge_mode": merge_mode,
            "selected_fields": selected_fields,
            "field_modes": field_modes,
        }
        sibling_opt = {
            "merge_mode": "fill_missing",
            "selected_fields": None,
            "field_modes": global_defaults,
        }
        combined: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = [
            (prop_prov, proposed, caller_opt)
        ]
        for lnk in siblings:
            combined.append((str(lnk["provider"]).strip().lower(), lnk["proposed_metadata"], sibling_opt))

        order = self.resolve_provider_order(library_id)
        rank = {p: i for i, p in enumerate(order)}
        combined.sort(key=lambda t: (rank.get(t[0], 999), t[0]))
        return [t[1] for t in combined], [t[2] for t in combined]

    async def search_providers_direct(
        self,
        query: str,
        target_type: Literal["book", "series"] = "book",
        volume_number: Optional[float] = None,
        providers: Optional[Sequence[str]] = None,
        library_id: Optional[int] = None,
        limit: int = 15,
        media_type: Optional[str] = None,
        library_name: Optional[str] = None,
        genres: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        cleaned_query = str(query or "").strip()
        if not cleaned_query:
            raise ValueError("Search query cannot be empty")

        lib_provs = self.get_library_providers(library_id)
        default_provs = lib_provs or (["bookwalker"] if target_type == "book" else ["bookwalker", "mangabaka"])
        if providers:
            prov_names = [str(p).strip().lower() for p in providers if str(p).strip().lower() in self.providers]
            if not prov_names:
                prov_names = default_provs
        else:
            prov_names = default_provs

        effective_lib_name = str(library_name or "").strip()
        if not effective_lib_name and library_id is not None:
            try:
                libs = await self.db.get_libraries()
                for lib in libs:
                    if int(lib.get("id", -1)) == int(library_id):
                        effective_lib_name = str(lib.get("name") or "").strip()
                        break
            except Exception:
                pass

        detected_media_type = infer_media_type_from_context(
            library_name=effective_lib_name,
            genres=genres,
            query=cleaned_query,
        )
        requested_filter = normalize_media_type_filter(media_type)
        active_filter = (detected_media_type or "all") if requested_filter == "auto" else requested_filter

        warnings: List[str] = []
        if "bookwalker" in prov_names and not self.bookwalker_manager.is_available():
            warnings.append(
                "BOOK☆WALKER database is not downloaded yet. Download it above for faster searches."
            )
        if "mangabaka" in prov_names and not self.mangabaka_provider.is_available():
            warnings.append(
                "MangaBaka database is not downloaded yet. Download it above to search MangaBaka."
            )
        if "koakuma" in prov_names and not (settings.koakuma_api_key or "").strip():
            warnings.append(
                "Koakuma API key is not set in Settings — results may be missing tags."
            )
        if "googlebooks" in prov_names and not (settings.google_books_api_key or "").strip():
            warnings.append(
                "Google Books API key is not set in Settings — searches may be rate-limited."
            )

        fetch_limit = min(max(limit * 2, 20), 40) if active_filter != "all" else limit
        candidates: List[MetadataCandidate] = []
        for pname in prov_names:
            prov = self.providers.get(pname)
            if not prov:
                continue
            try:
                found = await prov.search(
                    cleaned_query,
                    target_type=target_type,
                    volume_number=volume_number,
                    limit=fetch_limit,
                )
                candidates.extend(found)
            except Exception as exc:
                warnings.append(f"{pname}: {exc}")
                logger.warning(f"Direct manual search failed for provider '{pname}' query='{cleaned_query}': {exc}")

        candidates.sort(key=lambda c: (-c.confidence, c.title.lower()))
        all_deduped: List[Dict[str, Any]] = []
        type_counts: Dict[str, int] = {}
        seen_keys = set()
        cap = max(1, min(limit * max(1, len(prov_names)), 40))
        for c in candidates:
            key = (c.provider, c.external_id)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            d = c.to_dict()
            mtype = classify_candidate_media_type(c)
            d["media_type"] = mtype
            if mtype:
                type_counts[mtype] = type_counts.get(mtype, 0) + 1
            all_deduped.append(d)

        if active_filter == "all":
            results = all_deduped[:cap]
            all_results = results
            hidden_count = 0
        else:
            matching = [d for d in all_deduped if d.get("media_type") == active_filter]
            others = [d for d in all_deduped if d.get("media_type") != active_filter]
            results = matching[:cap]
            all_results = (matching[:cap] + others[:cap])[: max(cap, 40)]
            hidden_count = len(others)

        return {
            "query": cleaned_query,
            "target_type": target_type,
            "providers": prov_names,
            "results": results,
            "all_results": all_results,
            "media_type": active_filter,
            "detected_media_type": detected_media_type,
            "hidden_count": hidden_count,
            "type_counts": type_counts,
            "warnings": warnings,
        }

    async def manual_match_by_url(
        self,
        target_type: Literal["series", "book"],
        target_id: str,
        url: str,
        auto_apply: Optional[bool] = None,
        token: Optional[str] = None,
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
                "providers": list(get_provider_names()),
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
                "providers": list(get_provider_names()),
            }

        q_item = await self.db.upsert_manual_mapping_item(item_payload)
        fetched = await self.fetch_item(int(q_item["id"]), custom_query=cleaned_url)
        if fetched is None:
            raise ValueError("Failed to load mapping queue item")

        sel_prov = str(fetched.get("selected_provider") or "").strip().lower()
        sel_url = str(fetched.get("selected_url") or "")
        sel_provider_obj = self.providers.get(sel_prov)
        sel_pm = fetched.get("proposed_metadata") if isinstance(fetched.get("proposed_metadata"), dict) else {}
        sel_extra = sel_pm.get("extra") if isinstance(sel_pm.get("extra"), dict) else {}
        is_bw_series = bool(
            fetched.get("target_type") == "series"
            and fetched.get("status") == "pending_review"
            and sel_provider_obj is not None
            and (
                sel_provider_obj.is_series_volume_mapping_url(sel_url)
                or (sel_provider_obj.supports_series_volume_mapping and bool(sel_extra.get("is_series_page")))
            )
        )
        if is_bw_series:
            return {
                "item": fetched,
                "auto_applied": False,
                "approval": None,
                "needs_bookwalker_series_mapping": True,
            }

        should_auto_apply = (
            bool(settings.mapping_auto_apply_manual_url) if auto_apply is None else bool(auto_apply)
        )
        if should_auto_apply and fetched.get("status") == "pending_review":
            approval = await self.approve_item(
                int(fetched["id"]),
                field_modes=normalize_mapping_field_modes(settings.mapping_field_modes),
                apply_rules=bool(settings.mapping_apply_rules),
                writeback=bool(settings.mapping_writeback_enabled),
                token=token,
            )
            if approval:
                return {
                    "item": approval["item"],
                    "auto_applied": True,
                    "approval": approval,
                    "needs_bookwalker_series_mapping": False,
                }

        return {
            "item": fetched,
            "auto_applied": False,
            "approval": None,
            "needs_bookwalker_series_mapping": False,
        }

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
        has_custom_query = isinstance(custom_query, str) and bool(custom_query.strip())
        raw_pm = item.get("proposed_metadata")
        is_weblink_fetch = (
            (not has_custom_query)
            and isinstance(raw_pm, dict)
            and bool(raw_pm.get("auto_weblink"))
            and bool(item.get("selected_url"))
        )
        is_isbn_fetch = (
            (not has_custom_query)
            and isinstance(raw_pm, dict)
            and bool(raw_pm.get("auto_isbn"))
            and bool(raw_pm.get("isbn"))
        )
        if is_weblink_fetch:
            query_text = str(item["selected_url"]).strip()
        elif is_isbn_fetch:
            query_text = str(raw_pm["isbn"]).strip()
        else:
            query_text = (
                custom_query.strip()
                if has_custom_query
                else (item.get("series_name") or item.get("target_name") or "")
            )
            if target_type == "book" and not has_custom_query:
                query_text = item.get("target_name") or query_text

        prov_names = self._normalize_providers(providers or item.get("providers"))
        candidates: List[MetadataCandidate] = []
        fetch_errors: List[str] = []

        try:
            is_direct_url = query_text.lower().startswith(get_provider_url_prefixes())
            if is_direct_url:
                matched_provider: Optional[BaseMetadataProvider] = None
                for prov in self.providers.values():
                    if prov.supports_url(query_text):
                        matched_provider = prov
                        break
                if matched_provider is None:
                    supported = ", ".join(get_provider_domain_hints())
                    raise ValueError(f"URL is not from a supported provider ({supported})")
                cand = await matched_provider.fetch_by_url(
                    query_text, target_type=target_type, volume_number=vol_num
                )
                if cand:
                    if is_weblink_fetch:
                        cand.extra = dict(cand.extra or {})
                        cand.extra["crossmatch_source"] = "weblink"
                        cand.extra["auto_weblink"] = True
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
                    is_auto_weblink = (
                        isinstance(item.get("proposed_metadata"), dict)
                        and bool(item["proposed_metadata"].get("auto_weblink"))
                    )
                    self.worker_status["current_item"] = item.get("target_name") or f"Item #{qid}"
                    res = await self.fetch_item(qid)
                    self.worker_status["processed_count"] += 1
                    if res and res.get("status") == "pending_review":
                        self.worker_status["matched_count"] += 1
                        self._log(
                            f"Matched '{item['target_name']}' -> {res.get('selected_provider')} "
                            f"({int((res.get('confidence') or 0) * 100)}%)"
                        )
                        if is_auto_weblink and bool(settings.mapping_auto_apply_manual_url):
                            prov_key = str(res.get("selected_provider") or item.get("selected_provider") or "").strip().lower()
                            prov_label = get_provider_labels().get(prov_key, prov_key or "Web Link")
                            try:
                                prefs = self.get_mapping_preferences()
                                await self.approve_item(
                                    qid,
                                    merge_mode="fill_missing",
                                    field_modes=prefs["mapping_field_modes"],
                                    apply_rules=bool(prefs["mapping_apply_rules"]),
                                    writeback=bool(prefs["mapping_writeback_enabled"]),
                                )
                                self._log(f"Auto-applied {prov_label} Web Link for '{item['target_name']}'")
                            except Exception as apply_exc:
                                self._log(f"ERROR auto-applying {prov_label} Web Link '{item['target_name']}': {apply_exc}")
                                logger.warning(f"Failed auto-applying {prov_label} Web Link item {qid}: {apply_exc}")
                    elif res and res.get("status") == "error":
                        self.worker_status["error_count"] += 1
                        err_msg = str(res.get("error_message") or "")
                        self._log(f"ERROR '{item['target_name']}': {err_msg}")
                        if is_auto_weblink and ("HTTP 401" in err_msg or "HTTP 403" in err_msg):
                            prov_key = str(res.get("selected_provider") or item.get("selected_provider") or "").strip().lower()
                            prov_label = get_provider_labels().get(prov_key, prov_key or "Web Link")
                            self._log(f"Stopping worker due to {prov_label} authentication/access error.")
                            logger.warning(f"Stopping mapping worker after {prov_label} auth error: {err_msg}")
                            break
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
                release_memory(clear_caches=False)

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

    async def _load_catalog_case_canonical_map(self, apply_rules: bool) -> Optional[Dict[str, Dict[str, str]]]:
        if not apply_rules or not settings.metadata_merge_case_duplicates:
            return None
        counts_by_kind: Dict[str, List[Dict[str, Any]]] = {}
        for kind in VALID_TAXONOMY_FIELDS:
            try:
                counts_by_kind[kind] = await self.db.get_all_taxonomy_counts(kind=kind)
            except Exception:
                counts_by_kind[kind] = []
        return build_case_canonical_map_from_counts(counts_by_kind)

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
        field_modes: Optional[Dict[str, str]] = None,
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

        ordered_cands, cand_opts = await self._build_ordered_merge_inputs(
            str(item["target_type"]),
            str(item["target_id"]),
            sample_lib_id,
            proposed,
            merge_mode=merge_mode,
            selected_fields=selected_fields,
            field_modes=field_modes,
        )
        merged_raw = merge_candidates_into_book_raw(
            sample_raw,
            ordered_cands,
            merge_mode=merge_mode,
            selected_fields=selected_fields,
            field_modes=field_modes,
            per_candidate_options=cand_opts,
            library_id=sample_lib_id,
        )

        rules, compiled, cat_authors = await self._compile_active_rules(
            apply_rules, [(sample_row, sample_lib_id, merged_raw)]
        )
        run_norm = apply_rules and has_active_taxonomy_normalization()
        case_map = await self._load_catalog_case_canonical_map(apply_rules) if run_norm else None
        matched_rule_ids: List[int] = []
        if compiled or run_norm:
            rule_res = evaluate_book_rules(
                merged_raw,
                sample_lib_id,
                rules,
                catalog_authors_by_lib=cat_authors,
                compiled_rules=compiled,
                case_canonical_map=case_map,
            )
            final_raw = rule_res["transformed_raw"]
            matched_rule_ids = rule_res["matched_rule_ids"]
        else:
            final_raw = merged_raw

        final_snap = _extract_book_snapshot(final_raw)
        desc_force = _description_force_fields(final_snap, merge_mode, selected_fields, field_modes)
        wb_meta, wb_clear = build_grimmory_writeback_payload(
            sample_raw, baseline_snap, final_snap, force_fields=desc_force
        )
        _apply_extra_writeback_fields(wb_meta, baseline_snap, final_snap, baseline_raw=sample_raw)

        preview_after = dict(final_snap)
        desc_ignored = (
            (selected_fields is not None and "description" not in set(selected_fields))
            or (
                isinstance(field_modes, dict)
                and str(field_modes.get("description") or "").strip().lower() == "ignore"
            )
        )
        if "description" in wb_meta:
            preview_after["description"] = wb_meta["description"]
        elif final_snap.get("description") and not desc_ignored:
            preview_after["description"] = format_description_for_grimmory(final_snap["description"])

        return {
            "queue_id": queue_id,
            "sample_book_id": int(sample_row["id"]),
            "sample_book_name": sample_row.get("name"),
            "affected_books_count": len(books),
            "before": baseline_snap,
            "after": preview_after,
            "matched_rule_ids": matched_rule_ids,
            "writeback_fields": sorted(set(wb_meta.keys()) | set(wb_clear.keys())),
        }

    async def approve_item(
        self,
        queue_id: int,
        merge_mode: str = "fill_missing",
        selected_fields: Optional[Iterable[str]] = None,
        field_modes: Optional[Dict[str, str]] = None,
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

        base_lib_id = int(books[0].get("library_id") or item.get("library_id") or 1)
        ordered_cands, cand_opts = await self._build_ordered_merge_inputs(
            str(item["target_type"]),
            str(item["target_id"]),
            base_lib_id,
            proposed,
            merge_mode=merge_mode,
            selected_fields=selected_fields,
            field_modes=field_modes,
        )

        parsed_targets: List[Tuple[Dict[str, Any], int, Dict[str, Any], Dict[str, Any]]] = []
        for row in books:
            lib_id = int(row.get("library_id") or 1)
            up_str = row.get("upstream_raw_json") or row.get("raw_json") or "{}"
            up_dict = parse_raw_json(up_str)
            merged_dict = merge_candidates_into_book_raw(
                up_dict,
                ordered_cands,
                merge_mode=merge_mode,
                selected_fields=selected_fields,
                field_modes=field_modes,
                per_candidate_options=cand_opts,
                library_id=lib_id,
            )
            parsed_targets.append((row, lib_id, up_dict, merged_dict))

        rules, compiled, cat_authors = await self._compile_active_rules(
            apply_rules, [(r, lib_id, m_d) for r, lib_id, _, m_d in parsed_targets]
        )
        run_norm = apply_rules and has_active_taxonomy_normalization()
        case_map = await self._load_catalog_case_canonical_map(apply_rules) if run_norm else None

        book_updates: List[Tuple[str, str, Optional[int], int]] = []
        series_books_map: Dict[str, Tuple[Optional[str], List[Dict[str, Any]]]] = {}
        writeback_queue: List[Tuple[int, Dict[str, Any], Dict[str, bool], Dict[str, Any]]] = []
        all_matched_rule_ids: List[int] = []
        seen_rids = set()

        for row, lib_id, baseline_dict, merged_dict in parsed_targets:
            bid = int(row["id"])
            sid = str(row["series_id"])
            baseline_snap = _extract_book_snapshot(baseline_dict)

            if compiled or run_norm:
                rule_res = evaluate_book_rules(
                    merged_dict,
                    lib_id,
                    rules,
                    catalog_authors_by_lib=cat_authors,
                    compiled_rules=compiled,
                    case_canonical_map=case_map,
                )
                final_raw = rule_res["transformed_raw"]
                for rid in rule_res["matched_rule_ids"]:
                    if rid not in seen_rids:
                        seen_rids.add(rid)
                        all_matched_rule_ids.append(rid)
            else:
                final_raw = merged_dict

            final_snap = _extract_book_snapshot(final_raw)
            desc_force = _description_force_fields(final_snap, merge_mode, selected_fields, field_modes)
            wb_meta, wb_clear = build_grimmory_writeback_payload(
                baseline_dict, baseline_snap, final_snap, force_fields=desc_force
            )
            _apply_extra_writeback_fields(wb_meta, baseline_snap, final_snap, baseline_raw=baseline_dict)

            if "description" in wb_meta:
                meta_obj = final_raw.setdefault("metadata", {})
                if isinstance(meta_obj, dict):
                    meta_obj["description"] = wb_meta["description"]
                    meta_obj.pop("summary", None)
                    meta_obj.pop("synopsis", None)
                for top_k in ("description", "summary", "synopsis"):
                    final_raw.pop(top_k, None)

            approved_up = merge_writeback_into_upstream(baseline_dict, wb_meta, wb_clear) if (wb_meta or wb_clear) else baseline_dict
            final_str = json.dumps(final_raw)
            age_rating = final_snap.get("age_rating")

            book_updates.append((final_str, row.get("upstream_raw_json") or row.get("raw_json") or "{}", age_rating, bid))
            if sid not in series_books_map:
                series_books_map[sid] = (row.get("series_raw_json"), [])
            series_books_map[sid][1].append(final_raw)

            if writeback and (wb_meta or wb_clear):
                writeback_queue.append((bid, wb_meta, wb_clear, approved_up))

        series_updates: List[Tuple[str, Optional[int], str]] = []
        for sid, (s_raw_str, b_payloads) in series_books_map.items():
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
        sel_prov = str(item.get("selected_provider") or "").strip().lower()
        sel_url = str(item.get("selected_url") or "").strip()
        if sel_prov and sel_url:
            try:
                raw_extra = (proposed.get("extra") or {}) if isinstance(proposed, dict) else {}
                xsrc = str(raw_extra.get("crossmatch_source") or "").strip()
                if xsrc == "url_match":
                    m_source = "auto_url"
                elif xsrc == "title_fallback":
                    m_source = "auto_title_fallback"
                elif xsrc == "weblink":
                    m_source = "auto_weblink"
                else:
                    m_source = "manual"
                await self.db.upsert_target_provider_link(
                    target_type=str(item["target_type"]),
                    target_id=str(item["target_id"]),
                    provider=sel_prov,
                    url=sel_url,
                    library_id=int(item.get("library_id") or 1),
                    external_id=item.get("selected_external_id"),
                    proposed_metadata=proposed,
                    confidence=float(item.get("confidence") or 1.0),
                    match_source=m_source,
                )
            except Exception as lnk_err:
                logger.debug(f"Could not persist target_provider_link for {item['target_type']}:{item['target_id']}: {lnk_err}")

        sel_prov_obj = self.providers.get(sel_prov)
        if (
            item.get("target_type") == "book"
            and sel_prov_obj is not None
            and sel_prov_obj.supports_series_volume_mapping
            and sel_url
        ):
            try:
                norm_book_url = sel_url.split("?")[0].rstrip("/")
                info = sel_prov_obj.parse_url_info(norm_book_url)
                if info and (info[0] in ("volume", "chapter") or (sel_prov == "amazon" and info[0] == "dp")):
                    await self.db.upsert_book_provider_mappings(
                        [(int(item["target_id"]), sel_prov, norm_book_url)]
                    )
            except Exception as map_err:
                logger.debug(f"Could not persist book mapping for book {item['target_id']}: {map_err}")
        if (
            item.get("target_type") == "series"
            and sel_prov == "bookwalker"
            and "/series/" in sel_url.lower()
        ):
            try:
                await self.backfill_bookwalker_book_mappings(series_ids=[str(item["target_id"])])
            except Exception as bf_err:
                logger.debug(f"Could not backfill BookWalker book mappings for series {item['target_id']}: {bf_err}")
            try:
                await self.refresh_missing_books_for_series(
                    series_id=str(item["target_id"]),
                    series_url=sel_url,
                    series_name=str(item.get("target_name") or item.get("series_name") or ""),
                    library_id=int(item.get("library_id") or 1),
                )
            except Exception as miss_err:
                logger.debug(f"Could not refresh missing books for series {item['target_id']}: {miss_err}")

        crossmatch_res: Optional[Dict[str, Any]] = None
        if bool(settings.mapping_auto_crossmatch_bookwalker_mangabaka) and sel_prov == "bookwalker" and sel_url:
            try:
                local_authors = list(proposed.get("authors") or []) if isinstance(proposed, dict) else []
                if not local_authors and parsed_targets:
                    snap0 = _extract_book_snapshot(parsed_targets[0][2])
                    local_authors = list(snap0.get("authors") or [])
                crossmatch_res = await self.crossmatch_mangabaka_from_bookwalker_target(
                    target_type=str(item["target_type"]),
                    target_id=str(item["target_id"]),
                    bw_url=sel_url,
                    library_id=int(item.get("library_id") or 1),
                    target_name=str(item.get("target_name") or ""),
                    series_name=item.get("series_name"),
                    volume_number=item.get("volume_number"),
                    authors=local_authors or None,
                    token=token,
                )
                if crossmatch_res.get("action") in ("queued_review", "auto_applied"):
                    updated_item = await self.db.get_mapping_queue_item(queue_id) or updated_item
            except Exception as cm_err:
                logger.debug(f"BOOK☆WALKER → MangaBaka cross-match skipped for {item['target_type']}:{item['target_id']}: {cm_err}")
        elif bool(settings.mapping_auto_crossmatch_bookwalker_mangabaka) and sel_prov == "mangabaka" and sel_url:
            try:
                crossmatch_res = await self.crossmatch_bookwalker_from_mangabaka_target(
                    target_type=str(item["target_type"]),
                    target_id=str(item["target_id"]),
                    mb_url=sel_url,
                    mb_external_id=item.get("selected_external_id"),
                    proposed_metadata=proposed if isinstance(proposed, dict) else None,
                    library_id=int(item.get("library_id") or 1),
                    target_name=str(item.get("target_name") or ""),
                    series_name=item.get("series_name"),
                    volume_number=item.get("volume_number"),
                    token=token,
                )
                if crossmatch_res.get("action") in ("queued_review", "auto_applied"):
                    updated_item = await self.db.get_mapping_queue_item(queue_id) or updated_item
            except Exception as cm_err:
                logger.debug(f"MangaBaka → BOOK☆WALKER cross-match skipped for {item['target_type']}:{item['target_id']}: {cm_err}")

        return {
            "status": "applied",
            "item": updated_item,
            "affected_books": len(book_updates),
            "written_back_books": written_back,
            "error_count": wb_errors,
            "matched_rule_ids": all_matched_rule_ids,
            "crossmatch": crossmatch_res,
        }

    @staticmethod
    def _match_book_to_bw_entry(
        book_name: str,
        book_number: Any,
        entries: List[Dict[str, Any]],
        single_book_in_series: bool = False,
        used_urls: Optional[set[str]] = None,
    ) -> str:
        if not entries:
            return ""
        vol_entries = [e for e in entries if e.get("kind") == "volume"]
        ch_entries = [e for e in entries if e.get("kind") == "chapter"]
        prefers_chapter = bool(re.search(r"(?i)\b(?:ch(?:apter)?\.?)\s*\d+|#\s*\d+", book_name))
        preferred_pool = (
            ch_entries
            if (prefers_chapter and ch_entries) or (not vol_entries and ch_entries)
            else vol_entries or ch_entries
        )

        norm_book = _normalize_bw_volume_name(book_name)
        book_is_side = _is_side_story_or_extra(book_name)
        book_title_num = _extract_explicit_title_number(book_name)
        b_num = book_title_num
        if b_num is None and not book_is_side and book_number is not None:
            try:
                fb = float(book_number)
                if fb > 0:
                    b_num = fb
            except (TypeError, ValueError):
                pass

        def _is_used(u: str) -> bool:
            return bool(used_urls) and _norm_bw_url(u) in used_urls

        def _entry_num(entry: Dict[str, Any]) -> Optional[float]:
            label = str(entry.get("label") or "")
            explicit = _extract_explicit_title_number(label)
            if explicit is not None:
                return explicit
            if _is_side_story_or_extra(label):
                return None
            raw_n = entry.get("number")
            if raw_n is None:
                return None
            try:
                return float(raw_n)
            except (TypeError, ValueError):
                return None

        # 1. Exact normalized volume/title match (e.g., "Vol. 07: Exordium" == "Volume 7 Exordium")
        if norm_book:
            exact_hits = [
                e for e in preferred_pool
                if e.get("url") and _normalize_bw_volume_name(str(e.get("label") or "")) == norm_book
            ]
            if exact_hits:
                exact_hits.sort(key=lambda e: (1 if _is_used(str(e.get("url") or "")) else 0))
                return str(exact_hits[0].get("url") or "")

        # 2. Number match with side-story parity + subtitle/title similarity ranking
        #    (distinguishes e.g. "Vol. 07: Exordium" vs "Vol. 07: Finale" and keeps
        #    side stories from stealing numbered volume slots).
        if b_num is not None:
            num_matches: List[Tuple[bool, float, float, Dict[str, Any]]] = []
            for entry in preferred_pool:
                e_url = str(entry.get("url") or "")
                if not e_url:
                    continue
                e_num = _entry_num(entry)
                if e_num is None or abs(e_num - b_num) >= 0.01:
                    continue
                e_label = str(entry.get("label") or "")
                e_norm = _normalize_bw_volume_name(e_label)
                e_is_side = _is_side_story_or_extra(e_label)
                same_parity = (e_is_side == book_is_side)
                norm_sim = compute_title_similarity(norm_book, [e_norm]) if (norm_book and e_norm) else 0.0
                raw_sim = compute_title_similarity(book_name, [e_label])
                num_matches.append((same_parity, norm_sim, raw_sim, entry))

            if num_matches:
                parity_pool = [m for m in num_matches if m[0]] or num_matches
                # Prefer a strictly better subtitle match first (e.g. Exordium vs Finale),
                # then prefer unused entries when similarity ties.
                parity_pool.sort(
                    key=lambda m: (
                        round(m[1], 4),
                        0 if _is_used(str(m[3].get("url") or "")) else 1,
                        round(m[2], 4),
                    ),
                    reverse=True,
                )
                return str(parity_pool[0][3].get("url") or "")

        # 3. Normalized title similarity fallback (handles unnumbered side stories, fanbooks, subtitled volumes)
        best_score = -1.0
        best_sim = 0.0
        best_url = ""
        for entry in preferred_pool:
            e_url = str(entry.get("url") or "")
            if not e_url:
                continue
            e_label = str(entry.get("label") or "")
            e_num = _entry_num(entry)
            if e_num is not None and b_num is not None and abs(e_num - b_num) >= 0.01:
                continue
            e_norm = _normalize_bw_volume_name(e_label)
            sim = max(
                compute_title_similarity(norm_book, [e_norm]) if (norm_book and e_norm) else 0.0,
                compute_title_similarity(book_name, [e_label]),
            )
            e_is_side = _is_side_story_or_extra(e_label)
            if e_is_side != book_is_side and sim < 0.80:
                continue
            if sim < 0.58:
                continue
            score = sim + (0.01 if not _is_used(e_url) else 0.0)
            if score > best_score:
                best_score = score
                best_sim = sim
                best_url = e_url
        if best_url and best_sim >= 0.58:
            return best_url

        # 4. Single-book one-shot fallback
        if single_book_in_series and len(preferred_pool) == 1:
            only = preferred_pool[0]
            only_num = _entry_num(only)
            if (b_num is None or abs(b_num - 1.0) < 0.01) and (only_num is None or abs(only_num - 1.0) < 0.01):
                return str(only.get("url") or "")
        return ""

    async def backfill_bookwalker_book_mappings(
        self,
        series_ids: Optional[Iterable[str]] = None,
    ) -> int:
        """
        Populate `book_provider_mappings` for applied BookWalker series that have no saved
        per-book rows yet, using only local data (BookWalker SQLite dump and stored
        `proposed_metadata.extra.entries`). Never performs live HTTP calls.
        """
        db_sig: Optional[Tuple[str, int, int]] = None
        if self.bookwalker_manager.is_available():
            try:
                p = self.bookwalker_manager.resolve_db_path()
                st = p.stat()
                db_sig = (str(p), int(st.st_mtime_ns), int(st.st_size))
            except OSError:
                db_sig = None

        explicit_sids = list(series_ids) if series_ids is not None else None

        async with self._bw_backfill_lock:
            if db_sig != self._bw_backfill_db_sig:
                self._bw_backfill_checked.clear()
                self._bw_backfill_db_sig = db_sig

            candidates = await self.db.get_bookwalker_series_needing_book_backfill(explicit_sids)
            if not candidates:
                return 0

            pending: List[Tuple[Dict[str, Any], str]] = []
            codes: List[str] = []
            for row in candidates:
                sid = str(row["series_id"])
                upd = str(row.get("updated_at") or "")
                if explicit_sids is None and self._bw_backfill_checked.get(sid) == upd:
                    continue
                info = self.bookwalker_provider.parse_url_info(str(row.get("selected_url") or ""))
                code = info[1].upper() if info and info[0] == "series" else ""
                pending.append((row, code))
                if code:
                    codes.append(code)

            if not pending:
                return 0

            local_entries_by_code: Dict[str, List[Dict[str, Any]]] = {}
            if codes and self.bookwalker_manager.is_available():
                local_entries_by_code = await asyncio.to_thread(
                    self.bookwalker_provider.get_local_series_entries_batch,
                    codes,
                )

            books_by_sid = await self.db.get_active_books_for_series_ids(
                [str(row["series_id"]) for row, _ in pending]
            )

            rows_to_upsert: List[Tuple[int, str, str]] = []
            for row, code in pending:
                sid = str(row["series_id"])
                upd = str(row.get("updated_at") or "")
                entries = local_entries_by_code.get(code) if code else None
                if not entries:
                    pm_raw = row.get("proposed_metadata_json")
                    if pm_raw:
                        try:
                            pm = json.loads(pm_raw) if isinstance(pm_raw, str) else pm_raw
                            if isinstance(pm, dict):
                                extra = pm.get("extra")
                                if isinstance(extra, dict) and isinstance(extra.get("entries"), list):
                                    entries = extra["entries"]
                        except Exception:
                            entries = None

                if entries:
                    s_books = books_by_sid.get(sid) or []
                    is_single = len(s_books) == 1
                    used_urls: set[str] = set()
                    for b in s_books:
                        matched_url = self._match_book_to_bw_entry(
                            str(b.get("name") or ""),
                            b.get("number"),
                            entries,
                            single_book_in_series=is_single,
                            used_urls=used_urls,
                        )
                        if not matched_url:
                            continue
                        norm_url = matched_url.strip().split("?")[0].rstrip("/")
                        used_urls.add(norm_url.lower())
                        info = self.bookwalker_provider.parse_url_info(norm_url)
                        if info and info[0] in ("volume", "chapter"):
                            rows_to_upsert.append((int(b["id"]), "bookwalker", norm_url))

                self._bw_backfill_checked[sid] = upd

            if rows_to_upsert:
                await self.db.upsert_book_provider_mappings(rows_to_upsert)
            return len(rows_to_upsert)

    async def get_bookwalker_series_mapping_plan(self, queue_id: int) -> Optional[Dict[str, Any]]:
        item = await self.db.get_mapping_queue_item(queue_id)
        if not item:
            return None
        if item.get("target_type") != "series":
            raise ValueError("Queue item is not a series match")
        series_url = ""
        series_prov = ""
        sel_p = str(item.get("selected_provider") or "").strip().lower()
        sel_p_obj = self.providers.get(sel_p)
        if sel_p_obj is not None and sel_p_obj.supports_series_volume_mapping:
            series_prov = sel_p
            series_url = str(item.get("selected_url") or "")
        else:
            links = await self.db.get_target_provider_links("series", str(item["target_id"]))
            for lnk in links:
                lp = str(lnk.get("provider") or "").strip().lower()
                lp_obj = self.providers.get(lp)
                if lp_obj is not None and lp_obj.supports_series_volume_mapping and lnk.get("url"):
                    series_prov = lp
                    series_url = str(lnk["url"])
                    break
        active_provider = self.providers.get(series_prov) if series_prov else None
        if not series_url or active_provider is None:
            raise ValueError("Queue item is not linked to a provider that supports series-to-volume mapping")
        info = active_provider.parse_url_info(series_url)
        if not info or (info[0] != "series" and not (series_prov == "amazon" and info[0] == "dp")):
            raise ValueError(f"Selected {series_prov} URL is not a series URL")

        books = await self.db.get_active_books_by_series_for_rules(str(item["target_id"]))
        ser_data = await active_provider.fetch_series_entries(series_url)
        entries = ser_data.get("entries") or []

        saved_map = await self.db.get_book_provider_mappings_for_series(str(item["target_id"]), series_prov)
        entry_url_by_norm: Dict[str, str] = {}
        for entry in entries:
            e_url = str(entry.get("url") or "").strip()
            if e_url:
                entry_url_by_norm[e_url.split("?")[0].rstrip("/").lower()] = e_url

        used_urls: set[str] = {
            u.strip().split("?")[0].rstrip("/").lower()
            for u in saved_map.values()
            if u
        }
        book_plans: List[Dict[str, Any]] = []
        is_single = len(books) == 1
        for b in books:
            bid = int(b["id"])
            b_name = str(b.get("name") or "")
            b_num = extract_volume_number(b_name, b.get("number"))
            saved_url = saved_map.get(bid)
            suggested_url = ""
            if saved_url:
                norm_saved = saved_url.strip().split("?")[0].rstrip("/").lower()
                suggested_url = entry_url_by_norm.get(norm_saved, "")
            if not suggested_url:
                suggested_url = self._match_book_to_bw_entry(
                    b_name,
                    b.get("number"),
                    entries,
                    single_book_in_series=is_single,
                    used_urls=used_urls,
                )
                if suggested_url:
                    used_urls.add(suggested_url.strip().split("?")[0].rstrip("/").lower())

            book_plans.append({
                "book_id": bid,
                "name": b_name,
                "number": b.get("number"),
                "extracted_number": b_num,
                "suggested_url": suggested_url,
            })

        return {
            "queue_id": queue_id,
            "provider": series_prov,
            "series_id": str(item["target_id"]),
            "series_name": str(item.get("target_name") or ""),
            "series_url": series_url,
            "books": book_plans,
            "entries": entries,
        }

    async def apply_bookwalker_series_mapping(
        self,
        queue_id: int,
        mappings: List[Dict[str, Any]],
        merge_mode: str = "fill_missing",
        field_modes: Optional[Dict[str, str]] = None,
        selected_fields: Optional[Iterable[str]] = None,
        apply_rules: bool = True,
        writeback: bool = True,
        token: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        item = await self.db.get_mapping_queue_item(queue_id)
        if not item:
            return None
        if item.get("target_type") != "series":
            raise ValueError("Queue item is not a series target")

        series_url_init = str(item.get("selected_url") or "")
        sel_prov_init = str(item.get("selected_provider") or "").strip().lower()
        active_provider: Optional[BaseMetadataProvider] = None
        series_prov = ""
        init_obj = self.providers.get(sel_prov_init)
        if init_obj is not None and init_obj.supports_series_volume_mapping:
            series_prov = sel_prov_init
            active_provider = init_obj
        else:
            for pname, pobj in self.providers.items():
                if pobj.supports_series_volume_mapping and pobj.supports_url(series_url_init):
                    series_prov = pname
                    active_provider = pobj
                    break
        if active_provider is None:
            series_prov = "bookwalker"
            active_provider = self.bookwalker_provider

        books = await self.db.get_active_books_by_series_for_rules(str(item["target_id"]))
        books_by_id = {int(b["id"]): b for b in books}
        series_fallback = item.get("proposed_metadata") if isinstance(item.get("proposed_metadata"), dict) else {}

        sid_target = str(item["target_id"])
        series_sibling_links: Dict[str, Dict[str, Any]] = {}
        try:
            for lnk in await self.db.get_target_provider_links("series", sid_target):
                lp = str(lnk.get("provider") or "").strip().lower()
                if lp and lp != series_prov and isinstance(lnk.get("proposed_metadata"), dict) and lnk["proposed_metadata"]:
                    series_sibling_links[lp] = lnk["proposed_metadata"]
        except Exception:
            series_sibling_links = {}

        target_b_ids = [
            str(entry.get("book_id"))
            for entry in mappings
            if entry.get("book_id") is not None
        ]
        book_sibling_links_map: Dict[str, List[Dict[str, Any]]] = {}
        if target_b_ids:
            try:
                book_sibling_links_map = await self.db.get_target_provider_links_batch(
                    "book", target_b_ids, include_metadata=True
                )
            except Exception:
                book_sibling_links_map = {}

        global_defaults_bw = normalize_mapping_field_modes(settings.mapping_field_modes)
        caller_opt_bw = {
            "merge_mode": merge_mode,
            "selected_fields": selected_fields,
            "field_modes": field_modes,
        }
        sibling_opt_bw = {
            "merge_mode": "fill_missing",
            "selected_fields": None,
            "field_modes": global_defaults_bw,
        }

        fetched_cache: Dict[str, Dict[str, Any]] = {}
        fetch_errors: List[str] = []
        parsed_targets: List[Tuple[Dict[str, Any], int, Dict[str, Any], Dict[str, Any]]] = []
        skipped_books = 0

        for entry in mappings:
            try:
                bid = int(entry.get("book_id"))
            except (TypeError, ValueError):
                skipped_books += 1
                continue
            row = books_by_id.get(bid)
            if not row:
                skipped_books += 1
                continue

            entry_url = str(entry.get("url") or "").strip()
            use_fallback = bool(entry.get("use_series_fallback"))
            cand_dict: Optional[Dict[str, Any]] = None

            if entry_url:
                info = active_provider.parse_url_info(entry_url)
                if not info or (info[0] not in ("volume", "chapter") and not (series_prov == "amazon" and info[0] == "dp")):
                    fetch_errors.append(f"Book {bid}: unsupported {series_prov} URL '{entry_url}'")
                    continue
                if entry_url in fetched_cache:
                    cand_dict = fetched_cache[entry_url]
                else:
                    try:
                        cand_obj = await active_provider.fetch_by_url(entry_url)
                        if cand_obj:
                            cand_dict = cand_obj.to_dict()
                            if series_fallback:
                                if not cand_dict.get("tags") and series_fallback.get("tags"):
                                    cand_dict["tags"] = list(series_fallback["tags"])
                                else:
                                    cand_dict["tags"] = _dedupe_strings(
                                        list(cand_dict.get("tags") or []) + list(series_fallback.get("tags") or [])
                                    )
                                cand_dict["genres"] = _dedupe_strings(
                                    list(cand_dict.get("genres") or []) + list(series_fallback.get("genres") or [])
                                )
                                if cand_dict.get("age_rating") is None and series_fallback.get("age_rating") is not None:
                                    cand_dict["age_rating"] = series_fallback["age_rating"]
                                if not cand_dict.get("content_rating") and series_fallback.get("content_rating"):
                                    cand_dict["content_rating"] = series_fallback["content_rating"]
                            fetched_cache[entry_url] = cand_dict
                        else:
                            fetch_errors.append(f"Book {bid}: no data returned for '{entry_url}'")
                    except Exception as exc:
                        fetch_errors.append(f"Book {bid}: {exc}")
            elif use_fallback and series_fallback:
                cand_dict = series_fallback
            else:
                skipped_books += 1
                continue

            if not cand_dict:
                continue

            lib_id = int(row.get("library_id") or 1)
            up_str = row.get("upstream_raw_json") or row.get("raw_json") or "{}"
            up_dict = parse_raw_json(up_str)

            sibling_by_prov: Dict[str, Dict[str, Any]] = dict(series_sibling_links)
            for blnk in book_sibling_links_map.get(str(bid), []):
                bp = str(blnk.get("provider") or "").strip().lower()
                if bp and bp != series_prov and isinstance(blnk.get("proposed_metadata"), dict) and blnk["proposed_metadata"]:
                    sibling_by_prov[bp] = blnk["proposed_metadata"]

            if sibling_by_prov:
                comb_cands: List[Dict[str, Any]] = [cand_dict] + list(sibling_by_prov.values())
                comb_opts: List[Dict[str, Any]] = [caller_opt_bw] + [sibling_opt_bw] * len(sibling_by_prov)
                merged_dict = merge_candidates_into_book_raw(
                    up_dict,
                    comb_cands,
                    merge_mode=merge_mode,
                    selected_fields=selected_fields,
                    field_modes=field_modes,
                    per_candidate_options=comb_opts,
                    library_id=lib_id,
                )
            else:
                merged_dict = merge_candidate_into_book_raw(
                    up_dict,
                    cand_dict,
                    merge_mode=merge_mode,
                    selected_fields=selected_fields,
                    field_modes=field_modes,
                )
            parsed_targets.append((row, lib_id, up_dict, merged_dict))

        rules, compiled, cat_authors = await self._compile_active_rules(
            apply_rules, [(r, lib_id, m_d) for r, lib_id, _, m_d in parsed_targets]
        )
        run_norm = apply_rules and has_active_taxonomy_normalization()
        case_map = await self._load_catalog_case_canonical_map(apply_rules) if run_norm else None

        book_updates: List[Tuple[str, str, Optional[int], int]] = []
        writeback_queue: List[Tuple[int, Dict[str, Any], Dict[str, bool], Dict[str, Any]]] = []
        all_matched_rule_ids: List[int] = []
        seen_rids = set()
        updated_by_id: Dict[int, Dict[str, Any]] = {}

        for row, lib_id, baseline_dict, merged_dict in parsed_targets:
            bid = int(row["id"])
            baseline_snap = _extract_book_snapshot(baseline_dict)
            if compiled or run_norm:
                rule_res = evaluate_book_rules(
                    merged_dict,
                    lib_id,
                    rules,
                    catalog_authors_by_lib=cat_authors,
                    compiled_rules=compiled,
                    case_canonical_map=case_map,
                )
                final_raw = rule_res["transformed_raw"]
                for rid in rule_res["matched_rule_ids"]:
                    if rid not in seen_rids:
                        seen_rids.add(rid)
                        all_matched_rule_ids.append(rid)
            else:
                final_raw = merged_dict

            final_snap = _extract_book_snapshot(final_raw)
            desc_force = _description_force_fields(final_snap, merge_mode, selected_fields, field_modes)
            wb_meta, wb_clear = build_grimmory_writeback_payload(
                baseline_dict, baseline_snap, final_snap, force_fields=desc_force
            )
            _apply_extra_writeback_fields(wb_meta, baseline_snap, final_snap, baseline_raw=baseline_dict)

            if "description" in wb_meta:
                meta_obj = final_raw.setdefault("metadata", {})
                if isinstance(meta_obj, dict):
                    meta_obj["description"] = wb_meta["description"]
                    meta_obj.pop("summary", None)
                    meta_obj.pop("synopsis", None)
                for top_k in ("description", "summary", "synopsis"):
                    final_raw.pop(top_k, None)

            approved_up = merge_writeback_into_upstream(baseline_dict, wb_meta, wb_clear) if (wb_meta or wb_clear) else baseline_dict

            updated_by_id[bid] = final_raw
            book_updates.append(
                (json.dumps(final_raw), row.get("upstream_raw_json") or row.get("raw_json") or "{}", final_snap.get("age_rating"), bid)
            )
            if writeback and (wb_meta or wb_clear):
                writeback_queue.append((bid, wb_meta, wb_clear, approved_up))

        sid = str(item["target_id"])
        combined_payloads = [
            updated_by_id.get(int(b["id"])) or parse_raw_json(b.get("raw_json"))
            for b in books
        ]
        s_raw_str = books[0].get("series_raw_json") if books else "{}"
        new_s_raw, s_age = _reaggregate_series_payload(s_raw_str, combined_payloads)
        series_updates = [(new_s_raw, s_age, sid)] if book_updates else []

        if book_updates or series_updates:
            await self.db.apply_book_rule_updates(book_updates, series_updates)

        written_back = 0
        wb_errors = 0
        if writeback and writeback_queue:
            written_back, wb_errors = await self.metadata_rule_service.push_writebacks(
                writeback_queue, token=token
            )

        total_errors = wb_errors + len(fetch_errors)
        err_msg = f"{wb_errors} writeback error(s), {len(fetch_errors)} fetch error(s)" if total_errors else None
        updated_item = await self.db.update_mapping_queue_item(
            queue_id,
            {
                "status": "applied" if book_updates or not fetch_errors else "error",
                "merge_mode": merge_mode,
                "error_message": err_msg,
            },
        )
        series_url = str(item.get("selected_url") or "")
        sel_prov = str(item.get("selected_provider") or "").strip().lower()
        if sel_prov and series_url and (book_updates or not fetch_errors):
            try:
                await self.db.upsert_target_provider_link(
                    target_type="series",
                    target_id=str(sid),
                    provider=sel_prov,
                    url=series_url,
                    library_id=int(item.get("library_id") or 1),
                    external_id=item.get("selected_external_id"),
                    proposed_metadata=item.get("proposed_metadata") if isinstance(item.get("proposed_metadata"), dict) else None,
                    confidence=float(item.get("confidence") or 1.0),
                    match_source=f"{sel_prov}_series" if active_provider.supports_series_volume_mapping else "manual",
                )
            except Exception as lnk_err:
                logger.debug(f"Could not persist series link for {sid}: {lnk_err}")
        if active_provider.supports_series_volume_mapping:
            try:
                upsert_rows: List[Tuple[int, str, str]] = []
                unmapped_book_ids: List[int] = []
                for m in mappings:
                    raw_bid = m.get("book_id")
                    if raw_bid is None:
                        continue
                    try:
                        bid_int = int(raw_bid)
                    except (TypeError, ValueError):
                        continue
                    m_url = str(m.get("url") or "").strip().split("?")[0].rstrip("/")
                    if m_url and (active_provider.parse_url_info(m_url) or ("",))[0] in ("volume", "chapter"):
                        upsert_rows.append((bid_int, sel_prov, m_url))
                    elif not m_url:
                        unmapped_book_ids.append(bid_int)
                if upsert_rows:
                    await self.db.upsert_book_provider_mappings(upsert_rows)
                if unmapped_book_ids:
                    await self.db.delete_book_provider_mappings(unmapped_book_ids, sel_prov)
            except Exception as map_err:
                logger.debug(f"Could not persist book mappings: {map_err}")
        if sel_prov == "bookwalker" and "/series/" in series_url.lower():
            try:
                mapped_urls = [str(m.get("url")).strip() for m in mappings if m.get("url")]
                await self.refresh_missing_books_for_series(
                    series_id=sid,
                    series_url=series_url,
                    series_name=str(item.get("target_name") or item.get("series_name") or ""),
                    library_id=int(item.get("library_id") or 1),
                    mapped_urls=mapped_urls or None,
                )
            except Exception as miss_err:
                logger.debug(f"Could not refresh missing books for BookWalker series {sid}: {miss_err}")

        crossmatch_res: Optional[Dict[str, Any]] = None
        if (
            bool(settings.mapping_auto_crossmatch_bookwalker_mangabaka)
            and sel_prov == "bookwalker"
            and "/series/" in series_url.lower()
            and (book_updates or not fetch_errors)
        ):
            try:
                prop = item.get("proposed_metadata") if isinstance(item.get("proposed_metadata"), dict) else {}
                authors = list(prop.get("authors") or [])
                crossmatch_res = await self.crossmatch_mangabaka_from_bookwalker_target(
                    target_type="series",
                    target_id=str(sid),
                    bw_url=series_url,
                    library_id=int(item.get("library_id") or 1),
                    target_name=str(item.get("target_name") or item.get("series_name") or ""),
                    series_name=item.get("series_name"),
                    authors=authors or None,
                    token=token,
                )
                if crossmatch_res.get("action") in ("queued_review", "auto_applied"):
                    updated_item = await self.db.get_mapping_queue_item(queue_id) or updated_item
            except Exception as cm_err:
                logger.debug(f"BOOK☆WALKER → MangaBaka cross-match skipped for series {sid}: {cm_err}")

        return {
            "status": updated_item["status"] if updated_item else "applied",
            "item": updated_item,
            "affected_books": len(book_updates),
            "written_back_books": written_back,
            "skipped_books": skipped_books,
            "error_count": total_errors,
            "fetch_errors": fetch_errors,
            "matched_rule_ids": all_matched_rule_ids,
            "crossmatch": crossmatch_res,
        }

    async def refresh_missing_books_for_series(
        self,
        series_id: str,
        series_url: str,
        series_name: str = "",
        library_id: int = 1,
        mapped_urls: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        sid = str(series_id)
        books = await self.db.get_active_books_by_series_for_rules(sid)
        if not books:
            await self.db.sync_missing_books_for_series(sid, library_id, series_name, "bookwalker", series_url, [])
            return {"series_id": sid, "missing_count": 0}

        bw_data = await self.bookwalker_provider.fetch_series_entries(series_url)
        entries = list(bw_data.get("entries") or [])
        if not entries:
            await self.db.sync_missing_books_for_series(sid, library_id, series_name, "bookwalker", series_url, [])
            return {"series_id": sid, "missing_count": 0}

        try:
            stored_urls = await self.db.get_book_provider_mapping_urls(sid, "bookwalker")
        except Exception:
            stored_urls = []
        if stored_urls:
            mapped_urls = list(mapped_urls or []) + stored_urls

        explicit_codes: set[str] = set()
        explicit_urls: set[str] = set()
        explicit_kinds: set[str] = set()
        if mapped_urls:
            for raw_u in mapped_urls:
                u = str(raw_u or "").strip().split("?")[0].rstrip("/")
                if not u:
                    continue
                explicit_urls.add(u.lower())
                info = self.bookwalker_provider.parse_url_info(u)
                if info:
                    explicit_kinds.add(info[0])
                    explicit_codes.add(info[1].upper())

        has_bw_vols = any(e.get("kind") == "volume" for e in entries)
        has_bw_chs = any(e.get("kind") == "chapter" for e in entries)
        if explicit_kinds:
            tracked_kinds = explicit_kinds
        else:
            chapter_named_count = sum(
                1 for b in books
                if re.search(r"(?i)\b(?:ch(?:apter)?\.?)\s*\d+|#\s*\d+", str(b.get("name") or ""))
                and not re.search(r"(?i)\bvol(?:ume)?\.?\s*\d+", str(b.get("name") or ""))
            )
            if has_bw_vols and not (chapter_named_count == len(books) and has_bw_chs):
                tracked_kinds = {"volume"}
            elif has_bw_chs:
                tracked_kinds = {"chapter"}
            else:
                tracked_kinds = {"volume", "chapter"}

        local_nums: List[float] = []
        local_names: List[str] = []
        for b in books:
            b_name = str(b.get("name") or "")
            local_names.append(b_name)
            b_num = extract_volume_number(b_name, b.get("number"))
            if b_num is not None:
                local_nums.append(float(b_num))

        missing_entries: List[Dict[str, Any]] = []
        for entry in entries:
            e_kind = str(entry.get("kind") or "volume").lower()
            if e_kind not in tracked_kinds:
                continue
            e_url = str(entry.get("url") or "").strip().split("?")[0].rstrip("/")
            e_code = str(entry.get("external_id") or "").strip().upper()
            if e_url.lower() in explicit_urls or (e_code and e_code in explicit_codes):
                continue

            e_num = entry.get("number")
            e_label = str(entry.get("label") or "")
            owned = False
            if e_num is not None:
                for l_num in local_nums:
                    if abs(float(e_num) - l_num) < 0.01:
                        owned = True
                        break
            if not owned and e_num is None and e_label and local_names:
                e_norm = re.sub(r"[^\w]+", " ", e_label.lower()).strip()
                for l_name in local_names:
                    l_norm = re.sub(r"[^\w]+", " ", l_name.lower()).strip()
                    if e_norm and l_norm and e_norm == l_norm:
                        owned = True
                        break
            if not owned:
                missing_entries.append(entry)

        eff_lib = int(library_id or (books[0].get("library_id") if books else 1) or 1)
        eff_name = series_name or str((bw_data.get("series_candidate").series_name if bw_data.get("series_candidate") else "") or sid)
        active_cnt = await self.db.sync_missing_books_for_series(
            sid, eff_lib, eff_name, "bookwalker", series_url, missing_entries
        )
        return {"series_id": sid, "missing_count": active_cnt}

    async def refresh_all_missing_books(self) -> Dict[str, Any]:
        mapped = await self.db.get_mapped_bookwalker_series()
        refreshed = 0
        errors: List[str] = []
        for row in mapped:
            try:
                await self.refresh_missing_books_for_series(
                    series_id=str(row["target_id"]),
                    series_url=str(row["selected_url"]),
                    series_name=str(row.get("target_name") or ""),
                    library_id=int(row.get("library_id") or 1),
                )
                refreshed += 1
            except Exception as exc:
                errors.append(f"{row.get('target_name') or row['target_id']}: {exc}")
        total_missing = await self.db.get_missing_series_books_count()
        release_memory(clear_caches=False)
        return {
            "refreshed_series": refreshed,
            "missing_count": total_missing,
            "errors": errors,
        }

    async def queue_new_books_for_mapped_bookwalker_series(self, book_ids: List[int]) -> Dict[str, Any]:
        """
        Queue newly synced books belonging to already-applied BOOK☆WALKER series into
        `metadata_mapping_queue` with status='pending_review' using local metadata only.
        Also refreshes Missing Books for each affected mapped series.
        """
        if not book_ids:
            return {"queued": 0, "refreshed_series": 0}

        new_books = await self.db.get_books_by_ids_for_mapping(book_ids)
        if not new_books:
            return {"queued": 0, "refreshed_series": 0}

        series_ids = sorted({str(b["series_id"]) for b in new_books if b.get("series_id")})
        mapped_series = await self.db.get_applied_bookwalker_series_by_ids(series_ids)
        if not mapped_series:
            return {"queued": 0, "refreshed_series": 0}

        codes_by_sid: Dict[str, str] = {}
        codes: List[str] = []
        for sid, srow in mapped_series.items():
            info = self.bookwalker_provider.parse_url_info(str(srow.get("selected_url") or ""))
            code = info[1].upper() if info and info[0] == "series" else ""
            if code:
                codes_by_sid[sid] = code
                codes.append(code)

        local_entries_by_code: Dict[str, List[Dict[str, Any]]] = {}
        if codes and self.bookwalker_manager.is_available():
            try:
                local_entries_by_code = await asyncio.to_thread(
                    self.bookwalker_provider.get_local_series_entries_batch,
                    codes,
                )
            except Exception as exc:
                logger.debug(f"Could not load local BOOK☆WALKER entries for new books: {exc}")

        queued = 0
        affected_sids: set[str] = set()
        for b in new_books:
            sid = str(b.get("series_id") or "")
            srow = mapped_series.get(sid)
            if not srow:
                continue
            affected_sids.add(sid)

            pm_dict: Dict[str, Any] = {}
            pm_raw = srow.get("proposed_metadata_json")
            if pm_raw:
                try:
                    parsed = json.loads(pm_raw) if isinstance(pm_raw, str) else pm_raw
                    if isinstance(parsed, dict):
                        pm_dict = parsed
                except Exception:
                    pm_dict = {}

            code = codes_by_sid.get(sid, "")
            entries = local_entries_by_code.get(code) if code else None
            if not entries:
                extra = pm_dict.get("extra") if isinstance(pm_dict, dict) else None
                if isinstance(extra, dict) and isinstance(extra.get("entries"), list):
                    entries = extra["entries"]
            if not entries:
                continue

            b_id = int(b["id"])
            b_name = str(b.get("name") or f"Book {b_id}")
            b_num = extract_volume_number(b_name, b.get("number"))
            matched_url = self._match_book_to_bw_entry(b_name, b.get("number"), entries)
            if not matched_url:
                continue

            norm_url = matched_url.strip().split("?")[0].rstrip("/")
            info = self.bookwalker_provider.parse_url_info(norm_url)
            if not info or info[0] not in ("volume", "chapter"):
                continue
            entry_kind, entry_code = info[0], info[1].upper()

            cand_dict: Optional[Dict[str, Any]] = None
            if self.bookwalker_manager.is_available():
                try:
                    cand_obj = await asyncio.to_thread(
                        self.bookwalker_provider._fetch_by_code_local_sync,
                        entry_kind,
                        entry_code,
                    )
                    if cand_obj is not None:
                        cand_dict = cand_obj.to_dict()
                except Exception as exc:
                    logger.debug(f"Local BOOK☆WALKER candidate lookup failed for {entry_code}: {exc}")

            if cand_dict is None:
                matched_entry = next(
                    (
                        e for e in entries
                        if str(e.get("url") or "").strip().split("?")[0].rstrip("/").lower() == norm_url.lower()
                    ),
                    {},
                )
                cand_dict = {
                    "provider": "bookwalker",
                    "external_id": entry_code,
                    "url": norm_url,
                    "title": str(matched_entry.get("label") or b_name),
                    "series_name": str(srow.get("target_name") or pm_dict.get("series_name") or ""),
                    "volume_number": matched_entry.get("number") if matched_entry.get("number") is not None else b_num,
                    "authors": list(pm_dict.get("authors") or []),
                    "publisher": str(pm_dict.get("publisher") or ""),
                    "language": str(pm_dict.get("language") or "en"),
                    "description": str(pm_dict.get("description") or ""),
                    "tags": list(pm_dict.get("tags") or []),
                    "genres": list(pm_dict.get("genres") or []),
                    "moods": list(pm_dict.get("moods") or []),
                    "published_date": str(matched_entry.get("published_date") or ""),
                    "isbn": str(matched_entry.get("isbn") or ""),
                    "confidence": 0.95,
                    "match_type": "book",
                    "extra": {"item_kind": entry_kind, "auto_queued_from_series": sid},
                }
            else:
                cand_dict["confidence"] = max(float(cand_dict.get("confidence") or 0.0), 0.95)
                extra = dict(cand_dict.get("extra") or {})
                extra["auto_queued_from_series"] = sid
                cand_dict["extra"] = extra

            q_item = await self.db.upsert_manual_mapping_item({
                "target_type": "book",
                "target_id": str(b_id),
                "library_id": int(b.get("library_id") or srow.get("library_id") or 1),
                "target_name": b_name,
                "series_name": str(srow.get("target_name") or ""),
                "volume_number": b_num,
                "providers": ["bookwalker"],
            })
            await self.db.update_mapping_queue_item(
                int(q_item["id"]),
                {
                    "status": "pending_review",
                    "candidates": [cand_dict],
                    "selected_provider": "bookwalker",
                    "selected_external_id": entry_code,
                    "selected_url": norm_url,
                    "confidence": float(cand_dict.get("confidence") or 0.95),
                    "proposed_metadata": cand_dict,
                    "error_message": None,
                },
            )
            queued += 1

        refreshed_series = 0
        for sid in sorted(affected_sids):
            srow = mapped_series[sid]
            try:
                await self.refresh_missing_books_for_series(
                    series_id=sid,
                    series_url=str(srow["selected_url"]),
                    series_name=str(srow.get("target_name") or ""),
                    library_id=int(srow.get("library_id") or 1),
                )
                refreshed_series += 1
            except Exception as miss_err:
                logger.debug(f"Could not refresh missing books for mapped series {sid}: {miss_err}")

        return {"queued": queued, "refreshed_series": refreshed_series}

    async def reapply_target_links(
        self,
        target_type: str,
        target_id: str,
        merge_mode: str = "fill_missing",
        selected_fields: Optional[Iterable[str]] = None,
        field_modes: Optional[Dict[str, str]] = None,
        apply_rules: bool = True,
        writeback: bool = True,
        token: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Deterministically re-merges ALL linked providers for `(target_type, target_id)` in
        the library's configured provider priority order, runs Metadata Rules once, and
        sends a single combined Grimmory writeback per book.
        """
        ttype = str(target_type).strip().lower()
        tid = str(target_id).strip()
        links = await self.db.get_target_provider_links(ttype, tid)
        usable = [lnk for lnk in links if isinstance(lnk.get("proposed_metadata"), dict) and lnk["proposed_metadata"]]
        if not usable:
            return None

        books = await self._load_target_books({"target_type": ttype, "target_id": tid})
        if not books:
            return None

        lib_id = int(books[0].get("library_id") or usable[0].get("library_id") or 1)
        order = self.resolve_provider_order(lib_id)
        rank = {p: i for i, p in enumerate(order)}
        usable.sort(key=lambda lnk: (rank.get(lnk["provider"], 999), lnk["provider"]))

        parsed_targets: List[Tuple[Dict[str, Any], int, Dict[str, Any], Dict[str, Any]]] = []
        usable_cands = [lnk["proposed_metadata"] for lnk in usable]
        for row in books:
            b_lib_id = int(row.get("library_id") or 1)
            up_str = row.get("upstream_raw_json") or row.get("raw_json") or "{}"
            up_dict = parse_raw_json(up_str)
            cur_dict = merge_candidates_into_book_raw(
                up_dict,
                usable_cands,
                merge_mode=merge_mode,
                selected_fields=selected_fields,
                field_modes=field_modes,
                library_id=b_lib_id,
            )
            parsed_targets.append((row, b_lib_id, up_dict, cur_dict))

        rules, compiled, cat_authors = await self._compile_active_rules(
            apply_rules, [(r, b_lib_id, m_d) for r, b_lib_id, _, m_d in parsed_targets]
        )
        run_norm = apply_rules and has_active_taxonomy_normalization()
        case_map = await self._load_catalog_case_canonical_map(apply_rules) if run_norm else None

        book_updates: List[Tuple[str, str, Optional[int], int]] = []
        series_books_map: Dict[str, Tuple[Optional[str], List[Dict[str, Any]]]] = {}
        writeback_queue: List[Tuple[int, Dict[str, Any], Dict[str, bool], Dict[str, Any]]] = []
        all_matched_rule_ids: List[int] = []
        seen_rids = set()

        for row, b_lib_id, baseline_dict, merged_dict in parsed_targets:
            bid = int(row["id"])
            sid = str(row["series_id"])
            baseline_snap = _extract_book_snapshot(baseline_dict)

            if compiled or run_norm:
                rule_res = evaluate_book_rules(
                    merged_dict,
                    b_lib_id,
                    rules,
                    catalog_authors_by_lib=cat_authors,
                    compiled_rules=compiled,
                    case_canonical_map=case_map,
                )
                final_raw = rule_res["transformed_raw"]
                for rid in rule_res["matched_rule_ids"]:
                    if rid not in seen_rids:
                        seen_rids.add(rid)
                        all_matched_rule_ids.append(rid)
            else:
                final_raw = merged_dict

            final_snap = _extract_book_snapshot(final_raw)
            desc_force = _description_force_fields(final_snap, merge_mode, selected_fields, field_modes)
            wb_meta, wb_clear = build_grimmory_writeback_payload(
                baseline_dict, baseline_snap, final_snap, force_fields=desc_force
            )
            _apply_extra_writeback_fields(wb_meta, baseline_snap, final_snap, baseline_raw=baseline_dict)

            if "description" in wb_meta:
                meta_obj = final_raw.setdefault("metadata", {})
                if isinstance(meta_obj, dict):
                    meta_obj["description"] = wb_meta["description"]
                    meta_obj.pop("summary", None)
                    meta_obj.pop("synopsis", None)
                for top_k in ("description", "summary", "synopsis"):
                    final_raw.pop(top_k, None)

            approved_up = merge_writeback_into_upstream(baseline_dict, wb_meta, wb_clear) if (wb_meta or wb_clear) else baseline_dict
            book_updates.append(
                (json.dumps(final_raw), row.get("upstream_raw_json") or row.get("raw_json") or "{}", final_snap.get("age_rating"), bid)
            )
            if sid not in series_books_map:
                series_books_map[sid] = (row.get("series_raw_json"), [])
            series_books_map[sid][1].append(final_raw)
            if writeback and (wb_meta or wb_clear):
                writeback_queue.append((bid, wb_meta, wb_clear, approved_up))

        series_updates: List[Tuple[str, Optional[int], str]] = []
        for sid, (s_raw_str, b_payloads) in series_books_map.items():
            if ttype == "book":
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

        return {
            "status": "applied",
            "target_type": ttype,
            "target_id": tid,
            "providers": [lnk["provider"] for lnk in usable],
            "affected_books": len(book_updates),
            "written_back_books": written_back,
            "error_count": wb_errors,
            "matched_rule_ids": all_matched_rule_ids,
        }

    async def reject_queue_item(self, queue_id: int) -> Optional[Dict[str, Any]]:
        """
        Rejects a queued candidate. If the target already has applied links in
        `target_provider_links`, restores the queue row to `applied` pointing to the
        highest-priority remaining link so existing mappings are never lost.
        """
        existing = await self.db.get_mapping_queue_item(queue_id)
        if not existing:
            return None
        links = await self.db.get_target_provider_links(
            str(existing["target_type"]), str(existing["target_id"])
        )
        if links:
            order = self.resolve_provider_order(int(existing.get("library_id") or 1))
            rank = {p: i for i, p in enumerate(order)}
            links.sort(key=lambda lnk: (rank.get(lnk["provider"], 999), lnk["provider"]))
            primary = links[0]
            restored = await self.db.update_mapping_queue_item(
                queue_id,
                {
                    "status": "applied",
                    "selected_provider": primary["provider"],
                    "selected_external_id": primary.get("external_id"),
                    "selected_url": primary["url"],
                    "confidence": float(primary.get("confidence") or 1.0),
                    "proposed_metadata": primary.get("proposed_metadata"),
                    "error_message": None,
                },
            )
            return {"item": restored, "restored_to_applied": True}

        item = await self.db.update_mapping_queue_item(
            queue_id, {"status": "rejected", "error_message": None}
        )
        return {"item": item, "restored_to_applied": False}

    async def unlink_provider(
        self,
        target_type: str,
        target_id: str,
        provider: str,
    ) -> Dict[str, Any]:
        """
        Removes a single provider link for `(target_type, target_id)` (plus BOOK☆WALKER
        volume/missing rows if unlinking BOOK☆WALKER) without altering existing book metadata.
        """
        ttype = str(target_type).strip().lower()
        tid = str(target_id).strip()
        prov = str(provider).strip().lower()
        if ttype not in ("series", "book") or not tid or not prov:
            raise ValueError("Invalid unlink arguments")

        removed_link = await self.db.delete_target_provider_link(ttype, tid, prov)
        removed_volumes = 0
        removed_missing = 0
        prov_obj = self.providers.get(prov)
        if prov_obj is not None and prov_obj.supports_series_volume_mapping:
            if ttype == "series":
                removed_volumes = await self.db.delete_book_provider_mappings_for_series(tid, prov)
                if prov == "bookwalker":
                    removed_missing = await self.db.delete_missing_books_for_series(tid, "bookwalker")
            else:
                try:
                    removed_volumes = await self.db.delete_book_provider_mappings([int(tid)], prov)
                except ValueError:
                    pass

        remaining = await self.db.get_target_provider_links(ttype, tid)
        q_item = await self.db.get_mapping_queue_item_by_target(ttype, tid)
        if q_item and str(q_item.get("selected_provider") or "").strip().lower() == prov:
            if remaining:
                order = self.resolve_provider_order(int(q_item.get("library_id") or 1))
                rank = {p: i for i, p in enumerate(order)}
                remaining.sort(key=lambda lnk: (rank.get(lnk["provider"], 999), lnk["provider"]))
                primary = remaining[0]
                await self.db.update_mapping_queue_item(
                    int(q_item["id"]),
                    {
                        "status": "applied",
                        "selected_provider": primary["provider"],
                        "selected_external_id": primary.get("external_id"),
                        "selected_url": primary["url"],
                        "confidence": float(primary.get("confidence") or 1.0),
                        "proposed_metadata": primary.get("proposed_metadata"),
                        "error_message": None,
                    },
                )
            else:
                await self.db.delete_mapping_queue_item(int(q_item["id"]))

        return {
            "success": True,
            "removed_link": removed_link,
            "removed_volumes": removed_volumes,
            "removed_missing": removed_missing,
            "remaining_providers": [lnk["provider"] for lnk in remaining],
        }

    async def crossmatch_bookwalker_from_mangabaka_target(
        self,
        target_type: str,
        target_id: str,
        mb_url: str,
        mb_external_id: Optional[str],
        proposed_metadata: Optional[Dict[str, Any]],
        library_id: int,
        target_name: str,
        series_name: Optional[str] = None,
        volume_number: Optional[float] = None,
        token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Cross-matches a MangaBaka target to BOOK☆WALKER offline using `series_links` URLs
        and the local `bkwk-db.sqlite` dump (never performs live HTTP requests).
        """
        if not self.bookwalker_provider.is_local_db_available():
            return {"action": "skipped", "reason": "bookwalker_db_unavailable"}

        ttype = str(target_type).strip().lower()
        tid = str(target_id).strip()
        existing_links = await self.db.get_target_provider_links(ttype, tid)
        if any(lnk["provider"] == "bookwalker" for lnk in existing_links):
            return {"action": "skipped", "reason": "already_linked"}

        raw_extra = (proposed_metadata.get("extra") or {}) if isinstance(proposed_metadata, dict) else {}
        candidate_urls: List[str] = []
        seen_urls: set[str] = set()
        for raw_link in raw_extra.get("links") or []:
            u = str(raw_link or "").strip()
            if u and u not in seen_urls and self.bookwalker_provider.parse_url_info(u):
                seen_urls.add(u)
                candidate_urls.append(u)

        if not candidate_urls:
            mb_id_num: Optional[int] = None
            ext_str = str(mb_external_id or "").strip()
            if ext_str.isdigit():
                mb_id_num = int(ext_str)
            else:
                from app.services.metadata_providers.mangabaka import _MB_URL_RE
                m = _MB_URL_RE.match(str(mb_url or "").strip())
                if m:
                    mb_id_num = int(m.group(1) or m.group(2))
            if mb_id_num is not None and self.mangabaka_provider.is_available():
                for u in await self.mangabaka_provider.get_bookwalker_urls_for_series_id(mb_id_num):
                    if u not in seen_urls and self.bookwalker_provider.parse_url_info(u):
                        seen_urls.add(u)
                        candidate_urls.append(u)

        if not candidate_urls:
            return {"action": "no_match"}

        cand: Optional[MetadataCandidate] = None
        for u in candidate_urls:
            info = self.bookwalker_provider.parse_url_info(u)
            if not info:
                continue
            found_cand = await asyncio.to_thread(
                self.bookwalker_provider._fetch_by_code_local_sync,
                info[0],
                info[1],
                ttype,
                volume_number,
            )
            if found_cand is not None:
                cand = found_cand
                break

        if cand is None:
            return {"action": "no_match"}

        cand.confidence = 1.0
        cand.extra = dict(cand.extra or {})
        cand.extra["crossmatch_source"] = "url_match"
        cand.extra["matched_mangabaka_url"] = str(mb_url or "").strip()

        q_item = await self.db.upsert_manual_mapping_item(
            {
                "target_type": ttype,
                "target_id": tid,
                "library_id": int(library_id or 1),
                "target_name": target_name,
                "series_name": series_name,
                "volume_number": volume_number,
                "providers": ["bookwalker"],
            }
        )
        q_item = await self.db.update_mapping_queue_item(
            int(q_item["id"]),
            {
                "status": "pending_review",
                "candidates": [cand.to_dict()],
                "selected_provider": "bookwalker",
                "selected_external_id": cand.external_id,
                "selected_url": cand.url,
                "confidence": cand.confidence,
                "proposed_metadata": cand.to_dict(),
                "error_message": None,
            },
        ) or q_item

        if bool(settings.mapping_auto_apply_bookwalker_mangabaka_url):
            prefs = self.get_mapping_preferences()
            await self.approve_item(
                int(q_item["id"]),
                merge_mode="fill_missing",
                field_modes=prefs["mapping_field_modes"],
                apply_rules=bool(prefs["mapping_apply_rules"]),
                writeback=bool(prefs["mapping_writeback_enabled"]),
                token=token,
            )
            return {
                "action": "auto_applied",
                "match_source": "auto_url",
                "queue_id": int(q_item["id"]),
                "url": cand.url,
                "confidence": cand.confidence,
            }

        return {
            "action": "queued_review",
            "match_source": "auto_url",
            "queue_id": int(q_item["id"]),
            "url": cand.url,
            "confidence": cand.confidence,
        }

    async def crossmatch_mangabaka_from_bookwalker_target(
        self,
        target_type: str,
        target_id: str,
        bw_url: str,
        library_id: int,
        target_name: str,
        series_name: Optional[str] = None,
        volume_number: Optional[float] = None,
        authors: Optional[List[str]] = None,
        token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Cross-matches a BOOK☆WALKER target to MangaBaka offline via `series_links` URL
        (with title+author fallback >= 0.85 queued for review).
        """
        if not self.mangabaka_provider.is_available():
            return {"action": "skipped", "reason": "mangabaka_db_unavailable"}

        ttype = str(target_type).strip().lower()
        tid = str(target_id).strip()
        existing_links = await self.db.get_target_provider_links(ttype, tid)
        if any(lnk["provider"] == "mangabaka" for lnk in existing_links):
            return {"action": "skipped", "reason": "already_linked"}

        lookup_bw_url = str(bw_url or "").strip()
        info = self.bookwalker_provider.parse_url_info(lookup_bw_url)
        if info and info[0] in ("volume", "chapter"):
            resolved = await asyncio.to_thread(
                self.bookwalker_provider.resolve_series_url_from_book_url_local,
                lookup_bw_url,
            )
            if resolved:
                lookup_bw_url = resolved

        fallback_title = str(series_name or target_name or "").strip() or None
        found = await self.mangabaka_provider.find_by_bookwalker_url(
            lookup_bw_url,
            fallback_title=fallback_title,
            fallback_authors=authors,
            min_fallback_confidence=0.85,
        )
        if not found:
            return {"action": "no_match"}

        cand, match_source = found
        q_item = await self.db.upsert_manual_mapping_item(
            {
                "target_type": ttype,
                "target_id": tid,
                "library_id": int(library_id or 1),
                "target_name": target_name,
                "series_name": series_name,
                "volume_number": volume_number,
                "providers": ["mangabaka"],
            }
        )
        q_item = await self.db.update_mapping_queue_item(
            int(q_item["id"]),
            {
                "status": "pending_review",
                "candidates": [cand.to_dict()],
                "selected_provider": "mangabaka",
                "selected_external_id": cand.external_id,
                "selected_url": cand.url,
                "confidence": cand.confidence,
                "proposed_metadata": cand.to_dict(),
                "error_message": None,
            },
        ) or q_item

        if match_source == "auto_url" and bool(settings.mapping_auto_apply_bookwalker_mangabaka_url):
            prefs = self.get_mapping_preferences()
            await self.approve_item(
                int(q_item["id"]),
                merge_mode="fill_missing",
                field_modes=prefs["mapping_field_modes"],
                apply_rules=bool(prefs["mapping_apply_rules"]),
                writeback=bool(prefs["mapping_writeback_enabled"]),
                token=token,
            )
            return {
                "action": "auto_applied",
                "match_source": match_source,
                "queue_id": int(q_item["id"]),
                "url": cand.url,
                "confidence": cand.confidence,
            }

        return {
            "action": "queued_review",
            "match_source": match_source,
            "queue_id": int(q_item["id"]),
            "url": cand.url,
            "confidence": cand.confidence,
        }

    async def crossmatch_all_bookwalker_to_mangabaka(
        self,
        token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Bulk cross-matches all BOOK☆WALKER-linked series and books against the local MangaBaka DB."""
        if not self.mangabaka_provider.is_available():
            raise ValueError("MangaBaka local SQLite database is not installed. Download it first.")

        bw_links = await self.db.get_target_provider_links_by_provider("bookwalker")
        seen_targets = {(lnk["target_type"], lnk["target_id"]) for lnk in bw_links}

        # Include legacy BOOK☆WALKER series rows that might not yet be in target_provider_links
        legacy_series = await self.db.get_mapped_bookwalker_series()
        targets: List[Dict[str, Any]] = list(bw_links)
        for ls in legacy_series:
            key = ("series", str(ls["target_id"]))
            if key not in seen_targets:
                seen_targets.add(key)
                targets.append(
                    {
                        "target_type": "series",
                        "target_id": str(ls["target_id"]),
                        "library_id": int(ls.get("library_id") or 1),
                        "url": str(ls.get("selected_url") or ""),
                        "proposed_metadata": None,
                        "target_name": ls.get("target_name") or str(ls["target_id"]),
                    }
                )

        url_matches = 0
        title_fallbacks = 0
        queued_review = 0
        auto_applied = 0
        skipped = 0
        no_match = 0

        for idx, row in enumerate(targets, start=1):
            ttype = row["target_type"]
            tid = str(row["target_id"])
            bw_url = str(row.get("url") or "").strip()
            if not bw_url:
                skipped += 1
                continue
            prop = row.get("proposed_metadata") if isinstance(row.get("proposed_metadata"), dict) else {}
            tname = str(row.get("target_name") or prop.get("series_name") or prop.get("title") or tid)
            sname = prop.get("series_name") or (tname if ttype == "series" else None)
            authors = list(prop.get("authors") or [])

            if not authors or tname == tid:
                books = await self._load_target_books({"target_type": ttype, "target_id": tid})
                if books:
                    b0 = books[0]
                    if tname == tid:
                        tname = str(b0.get("series_name") if ttype == "series" else b0.get("name") or tid)
                    if not sname:
                        sname = b0.get("series_name")
                    if not authors:
                        snap0 = _extract_book_snapshot(parse_raw_json(b0.get("raw_json")))
                        authors = list(snap0.get("authors") or [])

            res = await self.crossmatch_mangabaka_from_bookwalker_target(
                target_type=ttype,
                target_id=tid,
                bw_url=bw_url,
                library_id=int(row.get("library_id") or 1),
                target_name=tname,
                series_name=sname,
                authors=authors or None,
                token=token,
            )
            act = res.get("action")
            msrc = res.get("match_source")
            if act == "auto_applied":
                auto_applied += 1
                url_matches += 1
            elif act == "queued_review":
                queued_review += 1
                if msrc == "auto_url":
                    url_matches += 1
                elif msrc == "auto_title_fallback":
                    title_fallbacks += 1
            elif act == "skipped":
                skipped += 1
            else:
                no_match += 1

            if idx % 20 == 0:
                await asyncio.sleep(0)

        release_memory(clear_caches=False)
        return {
            "checked": len(targets),
            "url_matches": url_matches,
            "title_fallbacks": title_fallbacks,
            "queued_review": queued_review,
            "auto_applied": auto_applied,
            "skipped": skipped,
            "no_match": no_match,
        }

    async def queue_provider_weblink_books(
        self,
        provider: str,
        book_ids: Optional[List[int]] = None,
        auto_start_worker: bool = True,
        force: bool = False,
    ) -> Dict[str, Any]:
        """
        Scans Grimmory books for provider URLs stored in ComicInfo Web Link
        (`metadata.comicMetadata.webLink`) and queues unlinked books for fetch.
        Delegates host discovery, readiness checks, URL normalization, and ID
        extraction to the provider's `BaseMetadataProvider` Web Link hooks.
        """
        prov_key = str(provider or "").strip().lower()
        prov_inst = self.providers.get(prov_key)
        if prov_inst is None or not bool(getattr(prov_inst, "supports_weblink_autolink", False)):
            raise ValueError(f"Provider '{provider}' does not support ComicInfo Web Link auto-linking.")

        is_ready, reason_code, _msg = prov_inst.check_weblink_ready()
        if not is_ready:
            return {
                "provider": prov_key,
                "scanned": 0,
                "matched": 0,
                "queued": 0,
                "skipped_existing": 0,
                "worker_started": False,
                "skipped_reason": reason_code or "not_ready",
            }
        if not force and not settings.is_weblink_autolink_enabled(prov_key):
            return {
                "provider": prov_key,
                "scanned": 0,
                "matched": 0,
                "queued": 0,
                "skipped_existing": 0,
                "worker_started": False,
                "skipped_reason": "disabled",
            }

        host_patterns = prov_inst.get_weblink_host_patterns()
        rows = await self.db.get_books_with_provider_weblink_candidates(
            prov_key, host_patterns, book_ids=book_ids
        )
        matched = 0
        queued = 0
        skipped_existing = 0

        for row in rows:
            raw = parse_raw_json(row.get("raw_json"))
            weblink_url = prov_inst.extract_weblink_url_from_book_raw(raw)
            if not weblink_url:
                continue
            ext_id = prov_inst.extract_weblink_external_id(weblink_url) or weblink_url
            matched += 1

            bid_str = str(row["id"])
            existing_q = await self.db.get_mapping_queue_item_by_target("book", bid_str)
            if existing_q:
                ex_status = str(existing_q.get("status") or "")
                ex_prov = str(existing_q.get("selected_provider") or "").lower()
                ex_ext = str(existing_q.get("selected_external_id") or "")
                if ex_status in ("pending_fetch", "fetching", "pending_review") or (
                    ex_status == "rejected" and ex_prov == prov_key and ex_ext == str(ext_id)
                ):
                    skipped_existing += 1
                    continue

            q_item = await self.db.upsert_manual_mapping_item(
                {
                    "target_type": "book",
                    "target_id": bid_str,
                    "library_id": int(row.get("library_id") or 1),
                    "target_name": str(row.get("name") or f"Book {bid_str}"),
                    "series_name": row.get("series_name"),
                    "volume_number": row.get("number"),
                    "providers": [prov_key],
                }
            )
            await self.db.update_mapping_queue_item(
                int(q_item["id"]),
                {
                    "status": "pending_fetch",
                    "selected_provider": prov_key,
                    "selected_external_id": str(ext_id),
                    "selected_url": weblink_url,
                    "confidence": 1.0,
                    "proposed_metadata": {
                        "auto_weblink": True,
                        "provider": prov_key,
                        "url": weblink_url,
                    },
                    "error_message": None,
                },
            )
            queued += 1

        worker_started = False
        if queued > 0 and auto_start_worker:
            self.start_worker()
            worker_started = True

        return {
            "provider": prov_key,
            "scanned": len(rows),
            "matched": matched,
            "queued": queued,
            "skipped_existing": skipped_existing,
            "worker_started": worker_started,
        }

    async def queue_all_weblink_books(
        self,
        providers: Optional[List[str]] = None,
        book_ids: Optional[List[int]] = None,
        auto_start_worker: bool = True,
        force: bool = False,
    ) -> Dict[str, Any]:
        """
        Scans books across all registered (or specified) Web Link-capable providers
        and starts the background mapping worker once if any books were queued.
        """
        target_providers = (
            [str(p or "").strip().lower() for p in providers if str(p or "").strip()]
            if providers is not None
            else list(get_weblink_autolink_provider_names())
        )
        by_provider: Dict[str, Dict[str, Any]] = {}
        totals = {
            "scanned": 0,
            "matched": 0,
            "queued": 0,
            "skipped_existing": 0,
        }
        for pname in target_providers:
            res = await self.queue_provider_weblink_books(
                pname,
                book_ids=book_ids,
                auto_start_worker=False,
                force=force,
            )
            by_provider[pname] = res
            for k in totals:
                totals[k] += int(res.get(k) or 0)

        worker_started = False
        if totals["queued"] > 0 and auto_start_worker:
            self.start_worker()
            worker_started = True

        return {
            **totals,
            "worker_started": worker_started,
            "by_provider": by_provider,
        }

    async def queue_koakuma_weblink_books(
        self,
        book_ids: Optional[List[int]] = None,
        auto_start_worker: bool = True,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Backwards-compatible wrapper around `queue_provider_weblink_books('koakuma', ...)`."""
        return await self.queue_provider_weblink_books(
            "koakuma", book_ids=book_ids, auto_start_worker=auto_start_worker, force=force
        )

    async def queue_nhentai_weblink_books(
        self,
        book_ids: Optional[List[int]] = None,
        auto_start_worker: bool = True,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Backwards-compatible wrapper around `queue_provider_weblink_books('nhentai', ...)`."""
        return await self.queue_provider_weblink_books(
            "nhentai", book_ids=book_ids, auto_start_worker=auto_start_worker, force=force
        )

    @staticmethod
    def extract_book_isbn_from_raw(raw: Any) -> str:
        from app.services.metadata_providers.base import clean_isbn

        if not isinstance(raw, dict):
            return ""
        meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else raw
        if not isinstance(meta, dict):
            return ""
        for key in ("isbn13", "isbn10", "isbn"):
            val = clean_isbn(meta.get(key))
            if val:
                return val
        return ""

    async def queue_isbn_books(
        self,
        providers: Optional[List[str]] = None,
        library_id: Optional[int] = None,
        book_ids: Optional[List[int]] = None,
        auto_start_worker: bool = True,
        limit: int = 200,
    ) -> Dict[str, Any]:
        """
        Scans unlinked books that already have an ISBN-13/ISBN-10 in Grimmory metadata
        and queues them for ISBN lookup via Google Books, Open Library, and/or Amazon.
        """
        default_isbn_provs = [p for p in ("googlebooks", "openlibrary", "amazon") if p in self.providers]
        req_provs = self._normalize_providers(providers) if providers else default_isbn_provs
        if not req_provs:
            req_provs = default_isbn_provs

        rows = await self.db.get_books_with_isbn_candidates(
            req_provs,
            library_id=library_id,
            book_ids=book_ids,
            limit=limit,
        )
        matched = 0
        queued = 0
        skipped_existing = 0

        for row in rows:
            raw = parse_raw_json(row.get("raw_json"))
            isbn = self.extract_book_isbn_from_raw(raw)
            if not isbn:
                continue
            matched += 1

            bid_str = str(row["id"])
            existing_q = await self.db.get_mapping_queue_item_by_target("book", bid_str)
            if existing_q:
                ex_status = str(existing_q.get("status") or "")
                if ex_status in ("pending_fetch", "fetching", "pending_review"):
                    skipped_existing += 1
                    continue

            q_item = await self.db.upsert_manual_mapping_item(
                {
                    "target_type": "book",
                    "target_id": bid_str,
                    "library_id": int(row.get("library_id") or 1),
                    "target_name": str(row.get("name") or f"Book {bid_str}"),
                    "series_name": row.get("series_name"),
                    "volume_number": row.get("number"),
                    "providers": list(req_provs),
                }
            )
            await self.db.update_mapping_queue_item(
                int(q_item["id"]),
                {
                    "status": "pending_fetch",
                    "selected_provider": None,
                    "selected_external_id": None,
                    "selected_url": None,
                    "confidence": 0.0,
                    "proposed_metadata": {
                        "auto_isbn": True,
                        "isbn": isbn,
                    },
                    "error_message": None,
                },
            )
            queued += 1

        worker_started = False
        if queued > 0 and auto_start_worker:
            self.start_worker()
            worker_started = True

        return {
            "scanned": len(rows),
            "matched": matched,
            "queued": queued,
            "skipped_existing": skipped_existing,
            "providers": list(req_provs),
            "worker_started": worker_started,
        }

    async def reapply_queue(
        self,
        status: Optional[str] = None,
        merge_mode: Optional[str] = None,
        field_modes: Optional[Dict[str, str]] = None,
        apply_rules: Optional[bool] = None,
        writeback: Optional[bool] = None,
        token: Optional[str] = None,
    ) -> Dict[str, Any]:
        prefs = self.get_mapping_preferences()
        eff_merge = merge_mode if merge_mode in ("fill_missing", "merge", "overwrite") else "fill_missing"
        eff_modes = (
            normalize_mapping_field_modes(field_modes)
            if field_modes is not None
            else dict(prefs["mapping_field_modes"])
        )
        eff_rules = bool(prefs["mapping_apply_rules"]) if apply_rules is None else bool(apply_rules)
        eff_wb = bool(prefs["mapping_writeback_enabled"]) if writeback is None else bool(writeback)

        norm_status = (status or "").strip() or None
        items = await self.db.get_mapping_queue_items_by_status(norm_status)

        applied_items = 0
        affected_books = 0
        written_back_books = 0
        error_count = 0
        errors: List[str] = []
        to_requeue: List[int] = []

        for idx, item in enumerate(items, start=1):
            qid = int(item["id"])
            proposed = item.get("proposed_metadata")
            has_candidate = isinstance(proposed, dict) and bool(proposed)
            if has_candidate and norm_status != "pending_fetch":
                try:
                    links = await self.db.get_target_provider_links(
                        str(item["target_type"]), str(item["target_id"])
                    )
                    if len(links) > 1:
                        res = await self.reapply_target_links(
                            str(item["target_type"]),
                            str(item["target_id"]),
                            merge_mode=eff_merge,
                            field_modes=eff_modes,
                            apply_rules=eff_rules,
                            writeback=eff_wb,
                            token=token,
                        )
                    else:
                        res = await self.approve_item(
                            qid,
                            merge_mode=eff_merge,
                            field_modes=eff_modes,
                            apply_rules=eff_rules,
                            writeback=eff_wb,
                            token=token,
                        )
                    if res:
                        applied_items += 1
                        affected_books += int(res.get("affected_books") or 0)
                        written_back_books += int(res.get("written_back_books") or 0)
                        res_errs = int(res.get("error_count") or 0)
                        if res_errs:
                            error_count += res_errs
                            if len(errors) < 10:
                                errors.append(f"{item.get('target_name') or qid}: {res_errs} writeback error(s)")
                except Exception as exc:
                    error_count += 1
                    if len(errors) < 10:
                        errors.append(f"{item.get('target_name') or qid}: {exc}")
                    logger.warning(f"Bulk reapply failed for queue item {qid}: {exc}")
            else:
                to_requeue.append(qid)
            if idx % 20 == 0:
                await asyncio.sleep(0)

        requeued_items = 0
        if to_requeue:
            requeued_items = await self.db.requeue_mapping_items(to_requeue)
            self.start_worker()

        release_memory(clear_caches=False)
        return {
            "status_filter": norm_status or "all",
            "total_matched": len(items),
            "applied_items": applied_items,
            "requeued_items": requeued_items,
            "affected_books": affected_books,
            "written_back_books": written_back_books,
            "error_count": error_count,
            "errors": errors,
            "worker": self.get_worker_status(),
        }


_mappings_backup_status_cache: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}
_MAPPINGS_BACKUP_STATUS_CACHE_MAX = 8


async def save_mappings_file(
    db: Database,
    mappings_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Atomically write metadata_mapping_queue and book_provider_mappings to metadata_mappings.json."""
    target = Path(mappings_path) if mappings_path is not None else settings.resolve_mappings_path()
    data = await db.export_mapping_backup()
    updated_at = datetime.now(timezone.utc).isoformat()
    q_count = len(data["mapping_queue"])
    b_count = len(data["book_provider_mappings"])
    t_links = data.get("target_provider_links", [])
    l_count = len(t_links)
    payload = {
        "format": "grimmory-proxy-mappings",
        "version": settings.app_version,
        "updated_at": updated_at,
        "mapping_queue": data["mapping_queue"],
        "book_provider_mappings": data["book_provider_mappings"],
        "target_provider_links": t_links,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
    os.replace(tmp_path, target)
    advise_file_dontneed(target)
    _mappings_backup_status_cache.pop(str(target), None)
    del payload, data, t_links
    release_memory(clear_caches=False)
    return {
        "path": str(target),
        "updated_at": updated_at,
        "mapping_queue": q_count,
        "book_provider_mappings": b_count,
        "target_provider_links": l_count,
    }


async def restore_mappings_file(
    db: Database,
    mode: str = "merge",
    mappings_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Restore metadata mappings from metadata_mappings.json into SQLite."""
    eff_mode = str(mode or "merge").strip().lower()
    if eff_mode not in ("merge", "replace"):
        raise ValueError("mode must be 'merge' or 'replace'")
    target = Path(mappings_path) if mappings_path is not None else settings.resolve_mappings_path()
    if not target.exists():
        raise FileNotFoundError(f"Mappings backup file not found: {target}")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid JSON in mappings backup file {target}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("Mappings backup JSON must be an object")

    q_items = raw.get("mapping_queue") if isinstance(raw.get("mapping_queue"), list) else []
    b_maps = raw.get("book_provider_mappings") if isinstance(raw.get("book_provider_mappings"), list) else []
    t_links = raw.get("target_provider_links") if isinstance(raw.get("target_provider_links"), list) else None
    restored = await db.import_mapping_backup(q_items, b_maps, mode=eff_mode, target_links=t_links)
    return {
        "path": str(target),
        "mode": eff_mode,
        "restored": restored,
    }


async def restore_mappings_file_if_empty(
    db: Database,
    mappings_path: Optional[Path] = None,
) -> Dict[str, int]:
    """
    If DB has mappings and metadata_mappings.json does not exist yet, seed the file.
    If DB has zero mappings and metadata_mappings.json exists, restore automatically.
    """
    target = Path(mappings_path) if mappings_path is not None else settings.resolve_mappings_path()
    has_rows = await db.has_mapping_backup_rows()
    if has_rows:
        if not target.exists():
            await save_mappings_file(db, target)
        return {"mapping_queue": 0, "book_provider_mappings": 0, "target_provider_links": 0}

    if not target.exists():
        return {"mapping_queue": 0, "book_provider_mappings": 0, "target_provider_links": 0}

    try:
        res = await restore_mappings_file(db, mode="merge", mappings_path=target)
        counts = res["restored"]
        logger.info(
            f"Restored {counts['mapping_queue']} queue item(s) and "
            f"{counts['book_provider_mappings']} book mapping(s) from {target}"
        )
        return counts
    except Exception as exc:
        logger.warning(f"Failed to auto-restore metadata mappings from {target}: {exc}")
        return {"mapping_queue": 0, "book_provider_mappings": 0}


def get_mappings_backup_status(mappings_path: Optional[Path] = None) -> Dict[str, Any]:
    """Return metadata about the on-disk metadata_mappings.json snapshot (cached by mtime/size)."""
    target = Path(mappings_path) if mappings_path is not None else settings.resolve_mappings_path()
    cache_key = str(target)
    if not target.exists():
        _mappings_backup_status_cache.pop(cache_key, None)
        return {
            "path": cache_key,
            "exists": False,
            "size_bytes": 0,
            "updated_at": None,
            "mapping_queue_count": 0,
            "book_provider_mappings_count": 0,
        }
    size_bytes = 0
    mtime_ns = 0
    try:
        st = target.stat()
        size_bytes = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        cached = _mappings_backup_status_cache.get(cache_key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size_bytes:
            return dict(cached[2])
    except OSError:
        pass

    updated_at: Optional[str] = None
    q_cnt = 0
    b_cnt = 0
    try:
        with target.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            updated_at = raw.get("updated_at")
            if isinstance(raw.get("mapping_queue"), list):
                q_cnt = len(raw["mapping_queue"])
            if isinstance(raw.get("book_provider_mappings"), list):
                b_cnt = len(raw["book_provider_mappings"])
        del raw
        advise_file_dontneed(target)
    except Exception:
        pass

    result = {
        "path": cache_key,
        "exists": True,
        "size_bytes": size_bytes,
        "updated_at": updated_at,
        "mapping_queue_count": q_cnt,
        "book_provider_mappings_count": b_cnt,
    }
    if len(_mappings_backup_status_cache) >= _MAPPINGS_BACKUP_STATUS_CACHE_MAX:
        _mappings_backup_status_cache.pop(next(iter(_mappings_backup_status_cache)), None)
    _mappings_backup_status_cache[cache_key] = (mtime_ns, size_bytes, result)
    return dict(result)
