from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
import json
import logging
import os

logger = logging.getLogger("grimmory_proxy.config")

CONFIG_FIELDS: List[str] = [
    "grimmory_url",
    "grimmory_public_url",
    "sync_username",
    "sync_password",
    "sync_interval_minutes",
    "sync_on_startup",
    "sync_concurrency",
    "sync_include_audiobooks",
    "grimmory_write_concurrency",
    "grimmory_write_delay_ms",
    "grimmory_progress_debounce_ms",
    "page_calc_writeback_enabled",
    "user_sync_interval_minutes",
    "database_path",
    "thumbnails_dir",
    "thumbnail_cache_max_age_days",
    "sqlite_cache_size",
    "sqlite_mmap_size",
    "sqlite_wal_autocheckpoint",
    "memory_gc_interval_minutes",
    "port",
    "host",
    "cache_ttl",
    "log_level",
    "cors_allow_origins",
    "cookie_secure",
    "novel_chars_per_page",
    "image_compression_enabled",
    "image_compression_format",
    "image_compression_quality",
    "image_compression_max_dimension",
    "image_compression_min_size_kb",
    "image_cache_type",
    "image_cache_memory_max_items",
    "image_cache_disk_dir",
    "image_prefetch_pages",
    "notifications_enabled",
    "notification_webhook_url",
    "notification_discord_webhook_url",
    "notification_ntfy_url",
    "notification_pushover_token",
    "notification_pushover_user",
    "notify_on_new_releases",
    "notify_on_sync_error",
    "notify_on_page_calc_error",
    "metadata_rules_enabled",
    "metadata_rules_writeback_enabled",
    "metadata_rules_interval_minutes",
    "metadata_taxonomy_case_modes",
    "metadata_merge_case_duplicates",
    "metadata_clear_isbn10",
    "mangabaka_db_path",
    "mangabaka_update_interval_hours",
    "bookwalker_db_path",
    "bookwalker_update_interval_hours",
    "koakuma_url",
    "koakuma_api_key",
    "nhentai_api_key",
    "google_books_api_key",
    "amazon_domain",
    "mapping_library_providers",
    "mapping_provider_priority",
    "mapping_field_provider_priority",
    "mapping_provider_field_modes",
    "mapping_auto_apply_manual_url",
    "mapping_auto_link_weblinks",
    "mapping_auto_link_koakuma_weblink",
    "mapping_auto_link_nhentai_weblink",
    "mapping_auto_crossmatch_bookwalker_mangabaka",
    "mapping_auto_apply_bookwalker_mangabaka_url",
    "mapping_writeback_enabled",
    "mapping_apply_rules",
    "mapping_field_modes",
    "mappings_backup_interval_minutes",
]

VALID_FIELD_MODES = ("merge", "fill_missing", "overwrite", "ignore")


def _get_valid_mapping_providers() -> tuple:
    from app.services.metadata_providers.registry import get_provider_names

    return get_provider_names()


VALID_MAPPING_PROVIDERS = _get_valid_mapping_providers()

DEFAULT_MAPPING_FIELD_MODES: Dict[str, str] = {
    "authors": "fill_missing",
    "publisher": "fill_missing",
    "language": "fill_missing",
    "description": "fill_missing",
    "tags": "merge",
    "genres": "merge",
    "moods": "merge",
    "age_rating": "fill_missing",
    "content_rating": "fill_missing",
    "published_date": "fill_missing",
    "isbn": "fill_missing",
}


VALID_TAXONOMY_CASE_MODES = ("none", "lowercase", "capitalize", "title", "uppercase")

DEFAULT_TAXONOMY_CASE_MODES: Dict[str, str] = {
    "tag": "none",
    "genre": "none",
    "mood": "none",
    "publisher": "none",
    "language": "none",
    "author": "none",
}


def normalize_taxonomy_case_modes(raw: Any) -> Dict[str, str]:
    merged = dict(DEFAULT_TAXONOMY_CASE_MODES)
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            return merged
    if isinstance(data, dict):
        for k, v in data.items():
            key = str(k).strip().lower()
            val = str(v).strip().lower()
            if key in DEFAULT_TAXONOMY_CASE_MODES and val in VALID_TAXONOMY_CASE_MODES:
                merged[key] = val
    return merged


def normalize_mapping_field_modes(raw: Any) -> Dict[str, str]:
    merged = dict(DEFAULT_MAPPING_FIELD_MODES)
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            return merged
    if isinstance(data, dict):
        for k, v in data.items():
            key = str(k).strip().lower()
            val = str(v).strip().lower()
            if key in DEFAULT_MAPPING_FIELD_MODES and val in VALID_FIELD_MODES:
                merged[key] = val
    return merged


def normalize_mapping_provider_field_modes(raw: Any) -> Dict[str, Dict[str, str]]:
    """Sparse per-provider overrides of field modes: {provider: {field: mode}}."""
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            return {}
    result: Dict[str, Dict[str, str]] = {}
    if isinstance(data, dict):
        for prov, modes in data.items():
            if not isinstance(modes, dict):
                continue
            pk = str(prov).strip().lower()
            clean = {}
            for k, v in modes.items():
                key = str(k).strip().lower()
                val = str(v).strip().lower()
                if key in DEFAULT_MAPPING_FIELD_MODES and val in VALID_FIELD_MODES:
                    clean[key] = val
            if pk and clean:
                result[pk] = clean
    return result


def normalize_mapping_library_providers(raw: Any) -> Dict[str, List[str]]:
    result: Dict[str, List[str]] = {}
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            return result
    if isinstance(data, dict):
        valid_provs = _get_valid_mapping_providers()
        for lib_key, provs in data.items():
            k = str(lib_key).strip()
            if not k or not isinstance(provs, (list, tuple, set)):
                continue
            cleaned: List[str] = []
            seen = set()
            for p in provs:
                pv = str(p or "").strip().lower()
                if pv in valid_provs and pv not in seen:
                    seen.add(pv)
                    cleaned.append(pv)
            if cleaned:
                result[k] = cleaned
    return result


def normalize_mapping_provider_priority(raw: Any) -> List[str]:
    """Ordered list of preferred metadata providers (highest precedence first)."""
    if raw is None:
        return []
    data = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
            data = parsed if isinstance(parsed, (list, tuple, set)) else [stripped]
        except Exception:
            data = [part for part in stripped.split(",")]
    if not isinstance(data, (list, tuple, set)):
        return []
    valid_provs = _get_valid_mapping_providers()
    cleaned: List[str] = []
    seen = set()
    for p in data:
        pv = str(p or "").strip().lower()
        if pv in valid_provs and pv not in seen:
            seen.add(pv)
            cleaned.append(pv)
    return cleaned


def normalize_mapping_field_provider_priority(raw: Any) -> Dict[str, List[str]]:
    """Sparse per-field provider precedence overrides: {field: [provider1, provider2, ...]}."""
    if raw is None:
        return {}
    data = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        try:
            data = json.loads(stripped)
        except Exception:
            return {}
    result: Dict[str, List[str]] = {}
    if isinstance(data, dict):
        for field_key, provs in data.items():
            fk = str(field_key or "").strip().lower()
            if fk not in DEFAULT_MAPPING_FIELD_MODES:
                continue
            cleaned = normalize_mapping_provider_priority(provs)
            if cleaned:
                result[fk] = cleaned
    return result


def normalize_mapping_auto_link_weblinks(raw: Any) -> Dict[str, bool]:
    """Normalizes per-provider Web Link auto-linking booleans keyed by provider name."""
    from app.services.metadata_providers.registry import get_weblink_autolink_provider_names

    valid_provs = set(get_weblink_autolink_provider_names())
    if raw is None:
        return {}
    data = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        try:
            data = json.loads(stripped)
        except Exception:
            return {}
    result: Dict[str, bool] = {}
    if isinstance(data, dict):
        for prov_key, val in data.items():
            pk = str(prov_key or "").strip().lower()
            if pk not in valid_provs:
                continue
            if isinstance(val, str):
                result[pk] = val.strip().lower() in ("true", "1", "yes", "on")
            else:
                result[pk] = bool(val)
    return result


def _cast_setting_value(field_name: str, value: Any, current_val: Any) -> Any:
    if value is None:
        return current_val
    if isinstance(current_val, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes", "on")
        return bool(value)
    if isinstance(current_val, dict):
        if field_name == "mapping_field_modes":
            return normalize_mapping_field_modes(value)
        if field_name == "mapping_library_providers":
            return normalize_mapping_library_providers(value)
        if field_name == "mapping_field_provider_priority":
            return normalize_mapping_field_provider_priority(value)
        if field_name == "mapping_provider_field_modes":
            return normalize_mapping_provider_field_modes(value)
        if field_name == "mapping_auto_link_weblinks":
            return normalize_mapping_auto_link_weblinks(value)
        if field_name == "metadata_taxonomy_case_modes":
            return normalize_taxonomy_case_modes(value)
        if isinstance(value, str):
            try:
                parsed_dict = json.loads(value)
                return parsed_dict if isinstance(parsed_dict, dict) else current_val
            except Exception:
                return current_val
        return value if isinstance(value, dict) else current_val
    if isinstance(current_val, list):
        if field_name == "mapping_provider_priority":
            return normalize_mapping_provider_priority(value)
        if isinstance(value, str):
            try:
                parsed_list = json.loads(value)
                return list(parsed_list) if isinstance(parsed_list, list) else current_val
            except Exception:
                return current_val
        return list(value) if isinstance(value, (list, tuple)) else current_val
    if isinstance(current_val, int):
        try:
            parsed_int = int(value)
            if field_name in (
                "metadata_rules_interval_minutes",
                "mangabaka_update_interval_hours",
                "bookwalker_update_interval_hours",
                "memory_gc_interval_minutes",
                "mappings_backup_interval_minutes",
                "thumbnail_cache_max_age_days",
            ):
                return max(0, parsed_int)
            if field_name == "image_prefetch_pages":
                return max(0, min(8, parsed_int))
            return parsed_int
        except (ValueError, TypeError):
            return current_val
    if isinstance(current_val, float):
        try:
            return float(value)
        except (ValueError, TypeError):
            return current_val
    if isinstance(current_val, str):
        val_str = str(value)
        if field_name == "amazon_domain":
            from app.services.metadata_providers.amazon import normalize_amazon_domain

            return normalize_amazon_domain(val_str)
        if field_name in (
            "grimmory_url",
            "grimmory_public_url",
            "koakuma_url",
            "notification_webhook_url",
            "notification_discord_webhook_url",
            "notification_ntfy_url",
        ):
            val_str = val_str.rstrip("/")
        return val_str
    return value


def _load_version() -> str:
    # 1. Check environment variable override
    env_ver = os.environ.get("APP_VERSION", "").strip()
    if env_ver:
        return env_ver

    # 2. Check candidate paths for VERSION file
    candidates = [
        Path(__file__).resolve().parent.parent / "VERSION",  # /app/VERSION or repo/VERSION
        Path(__file__).resolve().parent / "VERSION",         # /app/app/VERSION
        Path.cwd() / "VERSION",                              # working directory
        Path("/app/VERSION"),                                # container default root
    ]
    for p in candidates:
        try:
            if p.exists() and p.is_file():
                content = p.read_text(encoding="utf-8").strip()
                if content:
                    return content
        except Exception:
            pass
    return "0.3"



class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_version: str = Field(
        default_factory=_load_version,
        description="Grimmory Proxy release version",
    )

    # Grimmory upstream connection
    grimmory_url: str = Field(
        default="http://localhost:8080",
        description="URL of your Grimmory instance (without trailing slash)",
    )
    grimmory_public_url: str = Field(
        default="",
        description="Public browser-accessible URL of your Grimmory instance (falls back to grimmory_url if empty)",
    )

    # Dedicated background sync credentials (strictly isolated from client reading sessions)
    sync_username: str = Field(
        default="",
        description="Dedicated username for background sync (e.g. admin account)",
    )
    sync_password: str = Field(
        default="",
        description="Dedicated password for background sync",
    )
    sync_interval_minutes: int = Field(
        default=30,
        description="Interval in minutes between background metadata sync cycles (0 to disable)",
    )
    sync_on_startup: bool = Field(
        default=True,
        description="Whether to trigger a background sync on startup",
    )
    sync_concurrency: int = Field(
        default=6,
        description="Concurrency limit for background series/book page inspection",
    )
    grimmory_write_concurrency: int = Field(
        default=1,
        ge=1,
        le=8,
        description="Max concurrent mutating HTTP requests sent to Grimmory (1 = strictly serialized to prevent MariaDB SnapshotIsolationException conflicts)",
    )
    grimmory_write_delay_ms: int = Field(
        default=50,
        ge=0,
        le=5000,
        description="Minimum pause in milliseconds between consecutive upstream Grimmory write requests (0 to disable)",
    )
    grimmory_progress_debounce_ms: int = Field(
        default=1500,
        ge=0,
        le=15000,
        description="Cooldown window in milliseconds to coalesce rapid page-turn progress updates before forwarding to Grimmory (first page turn and completion flush immediately)",
    )
    page_calc_writeback_enabled: bool = Field(
        default=True,
        description="Whether background page calculation pushes computed pageCount back to Grimmory via PUT /metadata (disable for proxy-only page counts with zero background DB writes)",
    )
    sync_include_audiobooks: bool = Field(
        default=False,
        description="Whether to include audiobook files during catalog sync (Komga readers typically do not support audiobooks)",
    )
    user_sync_interval_minutes: int = Field(
        default=5,
        description="Interval in minutes between background user read status sync cycles (0 to disable)",
    )

    # Metadata Taxonomy & Rule Engine
    metadata_rules_enabled: bool = Field(
        default=True,
        description="Apply configured metadata rules automatically during catalog sync",
    )
    metadata_rules_writeback_enabled: bool = Field(
        default=False,
        description="When enabled, write rule-modified authors, tags, genres, moods, publishers, descriptions, and age/content ratings back to Grimmory (default: false = proxy-side only)",
    )
    metadata_rules_interval_minutes: int = Field(
        default=0,
        description="Interval in minutes for automatic periodic execution of metadata rules (0 to disable)",
    )
    metadata_taxonomy_case_modes: Dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_TAXONOMY_CASE_MODES),
        description="Per-field automatic casing normalization ('none', 'lowercase', 'capitalize', 'title', 'uppercase')",
    )
    metadata_merge_case_duplicates: bool = Field(
        default=False,
        description="Automatically merge taxonomy terms (tags, genres, moods, publishers, languages, authors) that differ only by capitalization",
    )
    metadata_clear_isbn10: bool = Field(
        default=False,
        description="Clear ISBN-10 from books during metadata rule runs (removes isbn10 locally and clears it in Grimmory on writeback)",
    )
    mangabaka_db_path: str = Field(
        default="./data/mangabaka.sqlite",
        description="Path to local MangaBaka v2 SQLite dump",
    )
    mangabaka_update_interval_hours: int = Field(
        default=24,
        description="Interval in hours to automatically check for MangaBaka local DB updates (0 to disable)",
    )
    bookwalker_db_path: str = Field(
        default="./data/bkwk-db.sqlite",
        description="Path to local BOOK☆WALKER daily SQLite dump",
    )
    bookwalker_update_interval_hours: int = Field(
        default=24,
        description="Interval in hours to automatically check for BOOK☆WALKER local DB updates (0 to disable)",
    )
    koakuma_url: str = Field(
        default="https://koakuma.moe",
        description="Base URL of Koakuma instance (without trailing slash)",
    )
    koakuma_api_key: str = Field(
        default="",
        description="Optional Koakuma personal API key (Bearer token with read scope; required by Koakuma to return gallery tags)",
    )
    nhentai_api_key: str = Field(
        default="",
        description="Optional nhentai API v2 key (sent as Authorization: Key ... for higher rate limits)",
    )
    google_books_api_key: str = Field(
        default="",
        description="Optional Google Books API key for higher search rate limits",
    )
    amazon_domain: str = Field(
        default="amazon.com",
        description="Default Amazon storefront domain for searches (e.g. amazon.com, amazon.de, amazon.co.uk, amazon.co.jp)",
    )
    mapping_library_providers: Dict[str, List[str]] = Field(
        default_factory=dict,
        description="Per-library default metadata search providers keyed by library ID",
    )
    mapping_provider_priority: Annotated[List[str], NoDecode] = Field(
        default_factory=list,
        description="Default provider precedence order (highest first) when multiple providers are mapped to the same target; empty falls back to per-library search providers, then default provider order",
    )
    mapping_field_provider_priority: Annotated[Dict[str, List[str]], NoDecode] = Field(
        default_factory=dict,
        description="Per-field provider precedence overrides ({field: [provider1, provider2, ...]}) taking priority over mapping_provider_priority for those fields",
    )
    mapping_provider_field_modes: Dict[str, Dict[str, str]] = Field(
        default_factory=dict,
        description="Per-provider overrides of field merge/overwrite modes: {provider: {field: mode}}; unset fields use the global defaults",
    )
    mapping_auto_apply_manual_url: bool = Field(
        default=True,
        description="Automatically apply pulled metadata (using default field policies) when manually dropping or pasting a non-series provider URL",
    )
    mapping_auto_link_weblinks: Annotated[Dict[str, bool], NoDecode] = Field(
        default_factory=dict,
        description="Per-provider toggles for automatic ComicInfo Web Link linking ({provider: bool})",
    )
    mapping_auto_link_koakuma_weblink: bool = Field(
        default=True,
        description="Automatically link books whose Grimmory ComicInfo Web Link points to Koakuma when KOAKUMA_API_KEY is configured",
    )
    mapping_auto_link_nhentai_weblink: bool = Field(
        default=True,
        description="Automatically link books whose Grimmory ComicInfo Web Link points to nhentai",
    )
    mapping_auto_crossmatch_bookwalker_mangabaka: bool = Field(
        default=True,
        description="Automatically backlink/cross-match between BOOK☆WALKER and MangaBaka (both directions) when applying a mapping",
    )
    mapping_auto_apply_bookwalker_mangabaka_url: bool = Field(
        default=False,
        description="Automatically apply exact BOOK☆WALKER ↔ MangaBaka URL cross-matches instead of queueing them in Ready for Review",
    )
    mapping_writeback_enabled: bool = Field(
        default=True,
        description="When auto-applying or confirming mapping matches, write changes back to Grimmory (false = proxy-side only)",
    )
    mapping_apply_rules: bool = Field(
        default=True,
        description="Evaluate active Metadata Rules when applying external mapping matches",
    )
    mapping_field_modes: Dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_MAPPING_FIELD_MODES),
        description="Per-field mapping merge policy ('merge', 'fill_missing', 'overwrite', or 'ignore')",
    )
    mappings_backup_interval_minutes: int = Field(
        default=60,
        description="Interval in minutes between periodic automatic exports of metadata mappings to metadata_mappings.json (0 to disable)",
    )

    # Storage and paths
    database_path: str = Field(
        default="/app/data/bridge.db",
        description="Path to persistent SQLite cache database",
    )
    thumbnails_dir: str = Field(
        default="/app/data/thumbnails",
        description="Path to disk cache for cover thumbnails",
    )
    thumbnail_cache_max_age_days: int = Field(
        default=30,
        description="Maximum age in days for cached cover and page thumbnails before automatic expiration (0 to disable age expiration; orphaned thumbnails are still cleaned)",
    )
    sqlite_cache_size: int = Field(
        default=-2000,
        description="SQLite page cache size limit in KiB (negative value specifies size in KiB, default: -2000 = 2MB)",
    )
    sqlite_mmap_size: int = Field(
        default=0,
        description="SQLite mmap size limit in bytes (default: 0 to avoid pinning mmap pages in container RSS)",
    )
    sqlite_wal_autocheckpoint: int = Field(
        default=1000,
        description="SQLite WAL autocheckpoint page threshold (default: 1000 pages)",
    )
    memory_gc_interval_minutes: int = Field(
        default=15,
        description="Interval in minutes between periodic garbage collection, stale cache pruning, and heap trimming cycles (0 to disable)",
    )

    # Server configuration
    port: int = Field(
        default=8080,
        description="Port the proxy listens on inside the container",
    )
    host: str = Field(
        default="0.0.0.0",
        description="Bind host address",
    )
    cache_ttl: int = Field(
        default=300,
        description="TTL in seconds for in-memory page metadata caches",
    )
    log_level: Literal["debug", "info", "warning", "error"] = Field(
        default="info",
        description="Logging verbosity (debug, info, warning, error)",
    )

    # Web security
    cors_allow_origins: str = Field(
        default="*",
        description=(
            "Comma-separated list of browser origins allowed by CORS. '*' allows any origin "
            "but disables credentialed (cookie) cross-origin requests."
        ),
    )
    cookie_secure: bool = Field(
        default=False,
        description="Set the Secure flag on the admin session cookie (enable when served over HTTPS)",
    )

    # Calibre page calculation characters per page
    novel_chars_per_page: int = Field(
        default=1024,
        description="Number of text characters considered one page for novels (Calibre ADE standard: 1024)",
    )

    # Reader image compression & optimization
    image_compression_enabled: bool = Field(
        default=False,
        description="Whether to compress/optimize reader page images on the fly",
    )
    image_compression_format: Literal["webp", "jpeg", "original"] = Field(
        default="webp",
        description="Target format for compressed reader pages ('webp', 'jpeg', or 'original')",
    )
    image_compression_quality: int = Field(
        default=80,
        description="Quality setting (1-100) for on-the-fly compressed pages",
    )
    image_compression_max_dimension: int = Field(
        default=1920,
        description="Maximum width or height in pixels for compressed pages (0 to preserve original dimensions)",
    )
    image_compression_min_size_kb: int = Field(
        default=400,
        description="Minimum file size in KB before compression is applied (pages smaller than this are served as-is)",
    )
    image_cache_type: Literal["memory", "none", "disk"] = Field(
        default="memory",
        description="Cache backend for compressed pages ('memory', 'none', or 'disk')",
    )
    image_cache_memory_max_items: int = Field(
        default=150,
        description="Maximum number of compressed pages retained in memory LRU cache",
    )
    image_cache_disk_dir: str = Field(
        default="/app/data/page_cache",
        description="Disk directory for cached compressed pages when image_cache_type='disk'",
    )
    image_prefetch_pages: int = Field(
        default=3,
        description="Number of upcoming comic/book pages to prefetch into MemoryPageCache in background (0-8, 0 to disable; works with compression on or off)",
    )
    notifications_enabled: bool = Field(
        default=False,
        description="Enable outgoing notifications via Webhook, Discord, ntfy, or Pushover",
    )
    notification_webhook_url: str = Field(
        default="",
        description="Generic JSON webhook URL for release and error notifications",
    )
    notification_discord_webhook_url: str = Field(
        default="",
        description="Discord webhook URL for release and error notifications",
    )
    notification_ntfy_url: str = Field(
        default="",
        description="ntfy topic URL (e.g. https://ntfy.sh/my-topic) for notifications",
    )
    notification_pushover_token: str = Field(
        default="",
        description="Pushover application API token",
    )
    notification_pushover_user: str = Field(
        default="",
        description="Pushover user or group key",
    )
    notify_on_new_releases: bool = Field(
        default=True,
        description="Notify when BOOK☆WALKER updates reveal new missing volumes/chapters",
    )
    notify_on_sync_error: bool = Field(
        default=True,
        description="Notify when a catalog metadata sync fails",
    )
    notify_on_page_calc_error: bool = Field(
        default=False,
        description="Notify when a page calculation job completes with errors",
    )
    config_path: str = Field(
        default="",
        description="Path to persistent config.json file (defaults to data/config.json or alongside database_path)",
    )
    rules_path: str = Field(
        default="",
        description="Path to persistent metadata_rules.json file (defaults alongside config.json)",
    )
    mappings_path: str = Field(
        default="",
        description="Path to persistent metadata_mappings.json snapshot file (defaults alongside config.json)",
    )

    def resolve_rules_path(self) -> Path:
        """Resolve the active metadata_rules.json path."""
        if self.rules_path:
            return Path(self.rules_path)
        env_path = os.environ.get("RULES_PATH", "").strip()
        if env_path:
            return Path(env_path)
        return self.resolve_config_path().parent / "metadata_rules.json"

    def resolve_mappings_path(self) -> Path:
        """Resolve the active metadata_mappings.json path."""
        if self.mappings_path:
            return Path(self.mappings_path)
        env_path = os.environ.get("MAPPINGS_PATH", "").strip()
        if env_path:
            return Path(env_path)
        return self.resolve_config_path().parent / "metadata_mappings.json"

    def resolve_config_path(self) -> Path:
        """Resolve the active config.json path."""
        if self.config_path:
            return Path(self.config_path)
        env_path = os.environ.get("CONFIG_PATH", "").strip()
        if env_path:
            return Path(env_path)

        # 1. Try alongside database_path parent directory
        if self.database_path:
            try:
                db_parent = Path(self.database_path).parent
                db_parent.mkdir(parents=True, exist_ok=True)
                if db_parent.is_dir():
                    return db_parent / "config.json"
            except (PermissionError, OSError):
                pass

        # 2. Try container /app/data
        container_data = Path("/app/data")
        try:
            container_data.mkdir(parents=True, exist_ok=True)
            if container_data.is_dir():
                return container_data / "config.json"
        except (PermissionError, OSError):
            pass

        # 3. Local data directory fallback
        local_data = Path("data")
        try:
            local_data.mkdir(parents=True, exist_ok=True)
            return local_data / "config.json"
        except (PermissionError, OSError):
            return Path("config.json")

    def get_weblink_autolink_map(self) -> Dict[str, bool]:
        """Returns effective Web Link auto-linking booleans for all registered Web Link providers."""
        from app.services.metadata_providers.registry import get_registered_provider_classes

        stored = normalize_mapping_auto_link_weblinks(self.mapping_auto_link_weblinks)
        result: Dict[str, bool] = {}
        for cls in get_registered_provider_classes():
            if not bool(getattr(cls, "supports_weblink_autolink", False)):
                continue
            pname = str(getattr(cls, "name", "") or "").strip().lower()
            legacy_attr = str(getattr(cls, "weblink_legacy_setting", "") or "").strip()
            default_on = bool(getattr(cls, "weblink_default_enabled", True))
            if legacy_attr and hasattr(self, legacy_attr):
                result[pname] = bool(getattr(self, legacy_attr))
            elif pname in stored:
                result[pname] = bool(stored[pname])
            else:
                result[pname] = default_on
        return result

    def is_weblink_autolink_enabled(self, provider: str) -> bool:
        pkey = str(provider or "").strip().lower()
        return bool(self.get_weblink_autolink_map().get(pkey, False))

    def _sync_weblink_legacy_settings(self, *, prefer_map: bool = False) -> None:
        """Keeps `mapping_auto_link_weblinks` and legacy per-provider boolean fields in sync."""
        from app.services.metadata_providers.registry import get_registered_provider_classes

        stored = normalize_mapping_auto_link_weblinks(self.mapping_auto_link_weblinks)
        effective: Dict[str, bool] = {}
        for cls in get_registered_provider_classes():
            if not bool(getattr(cls, "supports_weblink_autolink", False)):
                continue
            pname = str(getattr(cls, "name", "") or "").strip().lower()
            legacy_attr = str(getattr(cls, "weblink_legacy_setting", "") or "").strip()
            default_on = bool(getattr(cls, "weblink_default_enabled", True))
            if prefer_map and pname in stored:
                val = bool(stored[pname])
                if legacy_attr and hasattr(self, legacy_attr):
                    setattr(self, legacy_attr, val)
            elif legacy_attr and hasattr(self, legacy_attr):
                val = bool(getattr(self, legacy_attr))
            elif pname in stored:
                val = bool(stored[pname])
            else:
                val = default_on
            effective[pname] = val
        self.mapping_auto_link_weblinks = effective

    def to_config_dict(self) -> Dict[str, Any]:
        """Export all configurable settings into a dictionary."""
        result = {}
        for field in CONFIG_FIELDS:
            result[field] = getattr(self, field, None)
        result["mapping_auto_link_weblinks"] = self.get_weblink_autolink_map()
        return result

    def load_or_create_config_file(self) -> Path:
        """
        Loads settings from config.json if it exists (takes precedence over env vars).
        If config.json does not exist (first startup), builds and creates config.json
        from the current environment variables and defaults.
        """
        cfg_path = self.resolve_config_path()
        if cfg_path.exists():
            try:
                content = cfg_path.read_text(encoding="utf-8")
                data = json.loads(content)
                if isinstance(data, dict):
                    needs_resave = False
                    has_map_in_file = "mapping_auto_link_weblinks" in data
                    for field in CONFIG_FIELDS:
                        if field in data:
                            curr_val = getattr(self, field, None)
                            casted_val = _cast_setting_value(field, data[field], curr_val)
                            setattr(self, field, casted_val)
                        else:
                            # Setting added in a newer version; merge into file
                            needs_resave = True
                    from app.services.metadata_providers.registry import get_registered_provider_classes

                    has_legacy_only = any(
                        bool(getattr(cls, "weblink_legacy_setting", ""))
                        and getattr(cls, "weblink_legacy_setting", "") in data
                        for cls in get_registered_provider_classes()
                        if bool(getattr(cls, "supports_weblink_autolink", False))
                    )
                    self._sync_weblink_legacy_settings(prefer_map=has_map_in_file and not has_legacy_only)
                    if needs_resave:
                        self.save_config_file()
                logger.info(f"Loaded configuration from {cfg_path} (precedes environment variables)")
            except Exception as e:
                logger.warning(f"Error loading config file from {cfg_path}: {e}")
        else:
            try:
                self._sync_weblink_legacy_settings(prefer_map=bool(self.mapping_auto_link_weblinks))
                self.save_config_file()
                logger.info(f"Created initial config file at {cfg_path} based on environment variables")
            except Exception as e:
                logger.warning(f"Error creating initial config file at {cfg_path}: {e}")
        return cfg_path

    def save_config_file(self, updates: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Updates in-memory settings and writes the updated dictionary to config.json.
        """
        if updates:
            from app.services.metadata_providers.registry import get_registered_provider_classes

            legacy_to_prov = {
                str(getattr(cls, "weblink_legacy_setting", "")).strip(): str(getattr(cls, "name", "")).strip().lower()
                for cls in get_registered_provider_classes()
                if bool(getattr(cls, "supports_weblink_autolink", False)) and getattr(cls, "weblink_legacy_setting", "")
            }
            explicit_legacy_provs = set()
            merged_map = self.get_weblink_autolink_map()
            map_updated = False

            for k, v in updates.items():
                if k not in CONFIG_FIELDS:
                    continue
                if k in ("sync_password", "koakuma_api_key", "nhentai_api_key", "google_books_api_key", "notification_pushover_token") and (v is None or v == ""):
                    continue  # Keep existing secret if blank
                if k == "mapping_auto_link_weblinks":
                    casted_map = normalize_mapping_auto_link_weblinks(v)
                    merged_map.update(casted_map)
                    map_updated = True
                    continue
                curr_val = getattr(self, k, None)
                casted = _cast_setting_value(k, v, curr_val)
                setattr(self, k, casted)
                if k in legacy_to_prov:
                    prov_name = legacy_to_prov[k]
                    merged_map[prov_name] = bool(casted)
                    explicit_legacy_provs.add(prov_name)

            if map_updated or explicit_legacy_provs:
                for cls in get_registered_provider_classes():
                    if not bool(getattr(cls, "supports_weblink_autolink", False)):
                        continue
                    pname = str(getattr(cls, "name", "") or "").strip().lower()
                    legacy_attr = str(getattr(cls, "weblink_legacy_setting", "") or "").strip()
                    if pname in explicit_legacy_provs:
                        continue
                    if map_updated and pname in merged_map and legacy_attr and hasattr(self, legacy_attr):
                        setattr(self, legacy_attr, bool(merged_map[pname]))
                self.mapping_auto_link_weblinks = merged_map
        else:
            self._sync_weblink_legacy_settings(prefer_map=False)

        cfg_path = self.resolve_config_path()
        try:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps(self.to_config_dict(), indent=2), encoding="utf-8")
        except Exception as e:
            logger.warning(f"Error saving config file to {cfg_path}: {e}")
        return self.to_config_dict()

    def model_post_init(self, __context: Any) -> None:
        super().model_post_init(__context)
        self.load_or_create_config_file()

    @property
    def cors_origins_list(self) -> List[str]:
        origins = [o.strip().rstrip("/") for o in self.cors_allow_origins.split(",") if o.strip()]
        return origins or ["*"]

    @property
    def public_grimmory_url(self) -> str:
        if self.grimmory_public_url:
            return self.grimmory_public_url.rstrip("/")
        return self.grimmory_url.rstrip("/")

    @field_validator("grimmory_url", "grimmory_public_url", "koakuma_url")
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/") if v else ""

    @field_validator("mapping_provider_priority", mode="before")
    @classmethod
    def validate_mapping_provider_priority(cls, v: Any) -> List[str]:
        return normalize_mapping_provider_priority(v)

    @field_validator("mapping_field_provider_priority", mode="before")
    @classmethod
    def validate_mapping_field_provider_priority(cls, v: Any) -> Dict[str, List[str]]:
        return normalize_mapping_field_provider_priority(v)

    def ensure_directories(self) -> None:
        """Ensure database parent directory and thumbnails directory exist."""
        try:
            db_path = Path(self.database_path)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            thumb_path = Path(self.thumbnails_dir)
            thumb_path.mkdir(parents=True, exist_ok=True)
        except (PermissionError, OSError):
            pass


settings = Settings()
