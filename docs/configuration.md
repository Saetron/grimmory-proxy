# Configuration Guide

`grimmory-proxy` can be configured using environment variables, the persistent `config.json` configuration file, or directly via the Admin WebUI at `/settings`.

---

## Configuration Precedence

1. **First Boot**: When the proxy starts for the first time without an existing `config.json`, it generates `/app/data/config.json` using the values supplied by environment variables (or defaults).
2. **Subsequent Boots**: On all subsequent boots, values stored in `config.json` take precedence over environment variables.
3. **WebUI Runtime Management**: Administrators can modify settings live via the `/settings` interface without restarting the container.
4. **Automatic Sidecar Persistence**: Metadata rules are automatically saved to `metadata_rules.json` (`RULES_PATH`) on every change, and metadata mappings (`metadata_mapping_queue` and `book_provider_mappings`) are periodically saved to `metadata_mappings.json` (`MAPPINGS_PATH`) and auto-restored on startup if the database is empty.

---

## Environment Variables Reference

| Variable | Default | Description |
| :--- | :--- | :--- |
| `GRIMMORY_URL` | `http://localhost:8080` | URL of your upstream Grimmory instance (without trailing slash). |
| `GRIMMORY_PUBLIC_URL` | *(empty)* | Public browser-accessible URL of Grimmory (falls back to `GRIMMORY_URL` if empty). Use when `GRIMMORY_URL` is an internal Docker address like `http://grimmory:6060`. |
| `SYNC_USERNAME` | *(empty)* | Dedicated username for background sync (e.g. an admin account with access to all libraries). Strictly isolated from client reading sessions. |
| `SYNC_PASSWORD` | *(empty)* | Dedicated password for background sync. |
| `SYNC_INTERVAL_MINUTES` | `30` | Interval in minutes between background metadata sync cycles (`0` to disable). |
| `USER_SYNC_INTERVAL_MINUTES` | `5` | Interval in minutes between background user read progress sync cycles (`0` to disable). |
| `SYNC_ON_STARTUP` | `true` | Whether to trigger background metadata sync on application launch. |
| `SYNC_CONCURRENCY` | `6` | Concurrency limit for background series/book page inspection. |
| `SYNC_INCLUDE_AUDIOBOOKS` | `false` | Whether to include audiobook files during catalog sync (`false` skips audiobooks in Komga libraries). |
| `GRIMMORY_WRITE_CONCURRENCY` | `1` | Max concurrent mutating HTTP requests sent to Grimmory (`1` = strictly serialized to prevent MariaDB `SnapshotIsolationException` conflicts). Range: `1`–`8`. |
| `GRIMMORY_WRITE_DELAY_MS` | `50` | Minimum pause in milliseconds between consecutive upstream Grimmory write requests (`0` to disable). Range: `0`–`5000`. |
| `GRIMMORY_PROGRESS_DEBOUNCE_MS` | `1500` | Cooldown window in milliseconds to coalesce rapid page-turn progress updates before forwarding to Grimmory (first page turn and completion flush immediately). Range: `0`–`15000`. |
| `PAGE_CALC_WRITEBACK_ENABLED` | `true` | Whether background page calculation pushes computed `pageCount` back to Grimmory via `PUT /metadata`. Disable for proxy-only page counts with zero background DB writes. |
| `METADATA_RULES_ENABLED` | `true` | Apply configured metadata rules automatically during catalog sync. |
| `METADATA_RULES_WRITEBACK_ENABLED` | `false` | When enabled, write rule-modified authors, tags, genres (categories), moods, publishers, languages, descriptions, and age/content ratings back to Grimmory. |
| `METADATA_RULES_INTERVAL_MINUTES` | `0` | Interval in minutes for automatic periodic execution of enabled metadata rules (`0` to disable). |
| `METADATA_TAXONOMY_CASE_MODES` | *(JSON object)* | Per-field automatic casing normalization (`none`, `lowercase`, `capitalize`, `title`, or `uppercase`) for `tag`, `genre`, `mood`, `publisher`, `language`, and `author`. |
| `METADATA_MERGE_CASE_DUPLICATES` | `false` | Automatically merge identical taxonomy terms (tags, genres, moods, publishers, languages, and authors) differing only by capitalization using the dominant casing (or explicit casing mode above). |
| `METADATA_CLEAR_ISBN10` | `false` | Clear `isbn10` from books during metadata rule runs (removes `isbn10` locally and sends `clearFlags.isbn10 = true` to Grimmory on writeback while keeping `isbn13`). |
| `NOVEL_CHARS_PER_PAGE` | `1024` | Number of uncompressed characters per page for novels (Calibre ADE standard: `1024`). |
| `IMAGE_COMPRESSION_ENABLED` | `false` | Whether to transcode and compress reader page images on the fly. |
| `IMAGE_COMPRESSION_FORMAT` | `webp` | Target format for compressed reader pages (`webp`, `jpeg`, or `original`). |
| `IMAGE_COMPRESSION_QUALITY` | `80` | Quality setting (1–100) for on-the-fly compressed reader pages. |
| `IMAGE_COMPRESSION_MAX_DIMENSION` | `1920` | Maximum width or height in pixels for compressed pages (`0` to preserve original dimensions). |
| `IMAGE_COMPRESSION_MIN_SIZE_KB` | `400` | Minimum file size in KB before compression is applied (smaller pages are served as-is to save CPU). |
| `IMAGE_CACHE_TYPE` | `memory` | Cache backend for reader pages (`memory`, `none`, or `disk`; works for both compressed and original pages). `memory` uses zero SSD writes. |
| `IMAGE_CACHE_MEMORY_MAX_ITEMS` | `150` | Maximum number of pages retained in memory LRU cache (capped at `128 MiB` by default). |
| `IMAGE_CACHE_DISK_DIR` | `/app/data/page_cache` | Disk directory for cached pages when `IMAGE_CACHE_TYPE=disk`. |
| `IMAGE_PREFETCH_PAGES` | `3` | Number of upcoming reader pages to prefetch into RAM cache in the background (`0` to disable; max `8`). Works with compression on or off; prefetched pages do not record read progress. |
| `MEMORY_GC_INTERVAL_MINUTES` | `15` | Interval in minutes for periodic WAL checkpointing, idle cache pruning, gen-2 cyclic garbage collection, and heap trimming (`0` to disable). |
| `SQLITE_CACHE_SIZE` | `-8000` | SQLite page cache size limit in KiB (negative value specifies KiB; Docker image sets `-2000` for lower RAM usage). |
| `SQLITE_MMAP_SIZE` | `67108864` | SQLite memory-mapped I/O size limit in bytes (`0` to disable mmap; Docker image sets `0` to minimize RSS). |
| `SQLITE_WAL_AUTOCHECKPOINT` | `1000` | SQLite WAL autocheckpoint page threshold. |
| `NOTIFICATIONS_ENABLED` | `false` | Master toggle for outbound release and error notifications. |
| `NOTIFICATION_WEBHOOK_URL` | *(empty)* | Generic JSON webhook URL for notifications. |
| `NOTIFICATION_DISCORD_WEBHOOK_URL` | *(empty)* | Discord webhook URL for notifications. |
| `NOTIFICATION_NTFY_URL` | *(empty)* | ntfy topic URL (e.g. `https://ntfy.sh/your-topic`). |
| `NOTIFICATION_PUSHOVER_TOKEN` | *(empty)* | Pushover application API token. |
| `NOTIFICATION_PUSHOVER_USER` | *(empty)* | Pushover user or group key. |
| `NOTIFY_ON_NEW_RELEASES` | `true` | Notify when BOOK☆WALKER Missing Books refreshes discover new releases. |
| `NOTIFY_ON_SYNC_ERROR` | `true` | Notify when background catalog sync fails. |
| `NOTIFY_ON_PAGE_CALC_ERROR` | `false` | Notify when page calculation fails for a book. |
| `MANGABAKA_DB_PATH` | `./data/mangabaka.sqlite` | Path to the downloaded local MangaBaka v2 SQLite database used for offline series metadata lookups. |
| `MANGABAKA_UPDATE_INTERVAL_HOURS` | `24` | Interval in hours to check for MangaBaka local DB updates (`0` to disable). |
| `BOOKWALKER_DB_PATH` | `./data/bkwk-db.sqlite` | Path to the downloaded local BOOK☆WALKER daily SQLite database used for offline volume/chapter lookups and Missing Books tracking. |
| `BOOKWALKER_UPDATE_INTERVAL_HOURS` | `24` | Interval in hours to check for BOOK☆WALKER local DB updates (`0` to disable). |
| `KOAKUMA_URL` | `https://koakuma.si` | Base URL of the Koakuma instance (without trailing slash) used by the Koakuma metadata provider. |
| `KOAKUMA_API_KEY` | *(empty)* | Optional Koakuma personal API key (`read` scope) sent as `Authorization: Bearer ...`; on Koakuma, also set **Settings &rsaquo; Display &rsaquo; Tags per gallery** away from **Followed only** / **None** so API responses include gallery tags. |
| `NHENTAI_API_KEY` | *(empty)* | Optional nhentai API v2 key sent as `Authorization: Key ...` for higher rate limits. Public gallery lookups and searches work without a key. |
| `GOOGLE_BOOKS_API_KEY` | *(empty)* | Optional Google Books API key for higher search quotas on the Google Books provider. |
| `AMAZON_DOMAIN` | `amazon.com` | Default Amazon storefront domain used for title/ISBN searches (e.g. `amazon.com`, `amazon.de`, `amazon.co.uk`, `amazon.co.jp`). Direct product links work across all supported Amazon storefronts. |
| `MAPPING_LIBRARY_PROVIDERS` | `{}` | JSON map of `{library_id: [providers...]}` defining default metadata search providers per library. |
| `MAPPING_PROVIDER_PRIORITY` | `[]` | JSON array (or comma-separated list) of metadata providers in global precedence order (highest first) when multiple providers are mapped to the same series or book. When empty, falls back to `MAPPING_LIBRARY_PROVIDERS`, then default provider order. |
| `MAPPING_FIELD_PROVIDER_PRIORITY` | `{}` | JSON map of `{field: [provider1, provider2, ...]}` overriding `MAPPING_PROVIDER_PRIORITY` per field when multiple providers are mapped. |
| `MAPPING_PROVIDER_FIELD_MODES` | `{}` | JSON map of `{provider: {field: mode}}` overriding global `MAPPING_FIELD_MODES` per provider. |
| `MAPPING_AUTO_APPLY_MANUAL_URL` | `true` | Automatically apply pulled metadata (using field policies) when manually dropping or pasting a non-series provider URL. |
| `MAPPING_AUTO_LINK_WEBLINKS` | `{"koakuma": true, "nhentai": true}` | JSON map of `{provider: bool}` toggles for automatic ComicInfo Web Link linking across all Web Link-capable providers (stays synchronized with the legacy keys below). |
| `MAPPING_AUTO_LINK_KOAKUMA_WEBLINK` | `true` | Legacy toggle for automatically linking Koakuma ComicInfo Web Links after catalog syncs when `KOAKUMA_API_KEY` is configured. |
| `MAPPING_AUTO_LINK_NHENTAI_WEBLINK` | `true` | Legacy toggle for automatically linking nhentai ComicInfo Web Links after catalog syncs (uses nhentai API v2; no API key required). |
| `MAPPING_WRITEBACK_ENABLED` | `true` | Write approved/auto-applied mapping updates back to Grimmory (`false` keeps changes proxy-side only). |
| `MAPPING_APPLY_RULES` | `true` | Evaluate active Metadata Rules when applying external mapping matches. |
| `MAPPING_FIELD_MODES` | *(JSON object)* | Per-field merge/overwrite policy map (`merge`, `fill_missing`, `overwrite`, or `ignore`) for `authors`, `tags`, `genres`, `moods`, `publisher`, `language`, `description`, `age_rating`, `content_rating`, `published_date`, and `isbn`. |
| `MAPPINGS_BACKUP_INTERVAL_MINUTES` | `60` | Interval in minutes to periodically auto-save mapping queue and per-book provider mappings to `metadata_mappings.json` (`0` to disable). |
| `CORS_ALLOW_ORIGINS` | `*` | Comma-separated browser origins allowed by CORS. With `*` credentialed (cookie) cross-origin requests are disabled; list explicit origins to enable them. |
| `COOKIE_SECURE` | `false` | Set the `Secure` flag on `admin_session` and Komga session cookies (`KOMGA-SESSION`, `SESSION`, `remember-me`). Enable when served over HTTPS. |
| `DATABASE_PATH` | `/app/data/bridge.db` | Path to persistent SQLite cache database. |
| `CONFIG_PATH` | `/app/data/config.json` | Path to persistent configuration file. |
| `RULES_PATH` | *(beside `config.json`)* | Path to auto-saved `metadata_rules.json` file. |
| `MAPPINGS_PATH` | *(beside `config.json`)* | Path to periodic `metadata_mappings.json` backup file. |
| `THUMBNAILS_DIR` | `/app/data/thumbnails` | Path to disk cache for cover thumbnails. |
| `THUMBNAIL_CACHE_MAX_AGE_DAYS` | `30` | Maximum age in days for cached cover and page thumbnails before automatic expiration (`0` to disable age expiration; orphaned thumbnails are still cleaned). |
| `PORT` | `8080` | Port the proxy listens on inside the container. |
| `HOST` | `0.0.0.0` | Bind host address. |
| `CACHE_TTL` | `300` | TTL in seconds for in-memory page metadata caches. |
| `LOG_LEVEL` | `info` | Logging verbosity (`debug`, `info`, `warning`, `error`). |

---

## Upstream Grimmory Write Safety

MariaDB 11.6.2+ enables `innodb_snapshot_isolation = ON` by default, which can raise `SnapshotIsolationException` (error `1020`: *"Record has changed since last read in table 'book'"*) when two transactions overlap on the same book row (see upstream [grimmory#3165](https://github.com/grimmory-tools/grimmory/issues/3165)).

`grimmory-proxy` prevents self-inflicted conflicts automatically:
- **Global write serialization (`GRIMMORY_WRITE_CONCURRENCY=1`) & pacing (`GRIMMORY_WRITE_DELAY_MS=50`)**: All mutating upstream calls (`PUT /metadata`, `consolidate`, `progress`, `status`, `reset-progress`, `reading-sessions`, and KOReader progress) pass through a global semaphore and per-book lock.
- **Automatic conflict retries**: Transient DB/lock responses (`409`, `423`, `429`, `5xx`, timeouts, and `400` responses containing `SnapshotIsolation` / `1020` / deadlock markers) are retried with jittered exponential backoff.
- **Page-turn coalescing (`GRIMMORY_PROGRESS_DEBOUNCE_MS=1500`)**: The first page turn and book completion flush to Grimmory immediately, while rapid intermediate page flips coalesce into one trailing sync. Local SQLite always updates immediately.
- **Optional local-only page counts (`PAGE_CALC_WRITEBACK_ENABLED=false`)**: Keeps calculated `pageCount` values in the proxy SQLite DB without sending background `PUT /metadata` writes to Grimmory.

---

## Memory Management, Page Prefetch & Periodic GC

- **Periodic GC Loop (`MEMORY_GC_INTERVAL_MINUTES=15`)**: Runs a passive SQLite WAL checkpoint, shrinks idle SQLite pool memory, prunes expired/idle entries from in-memory caches and lock tables, triggers generation-2 cyclic garbage collection, and invokes glibc `malloc_trim(0)` on Linux. Live telemetry and a manual **Reclaim Memory** button are available on `/stats`.
- **Reader Page Prefetch (`IMAGE_PREFETCH_PAGES=3`)**: Prefetches up to 8 upcoming pages into `MemoryPageCache` while reading (with compression on or off, including pages below `IMAGE_COMPRESSION_MIN_SIZE_KB`) so page turns serve directly from RAM without hitting Grimmory. Concurrent foreground requests coalesce onto active prefetches via single-flight deduplication, and prefetched pages never update reading progress.
- **Docker Low-RAM Defaults**: The `Dockerfile` sets `MALLOC_ARENA_MAX=2`, `SQLITE_CACHE_SIZE=-2000`, and `SQLITE_MMAP_SIZE=0` to keep long-running container RSS compact.

---

## Automatic Backups & Notifications

- **`metadata_rules.json`**: Auto-saved atomically on every rule create, update, delete, reorder, import, or auto-sort, and auto-restored on startup when the rules table is empty.
- **`metadata_mappings.json`**: Periodically saved (`MAPPINGS_BACKUP_INTERVAL_MINUTES=60`) and on graceful shutdown; auto-restored on startup if the mapping tables are empty, with manual **Save / Restore** buttons in `/settings`.
- **Full Snapshot Export/Import**: Download or restore a complete JSON snapshot (settings, rules, queue, and per-book provider mappings) from `/settings` or `/admin/api/backup/{export,import}`. Secrets are redacted unless `?include_secrets=true`.
- **Notifications**: Configure generic JSON webhooks, Discord, ntfy, or Pushover in `/settings` to receive alerts on newly discovered BOOK☆WALKER releases, sync errors, or page calculation errors.

---

## Image Compression & Caching Tuning

When reader clients (Mihon, Panels, Komic, Kuro Reader) stream comic or manga pages, original images can be several megabytes each. `grimmory-proxy` can optimize them on the fly:

- **Zero SSD Wear (`IMAGE_CACHE_TYPE="memory"`)**: Maintains an in-memory LRU ring buffer in RAM. Ideal for SBCs, NAS devices, or servers where SSD write endurance is a priority.
- **Smart Dimension Resampling (`IMAGE_COMPRESSION_MAX_DIMENSION=1920`)**: Downscales ultra-high resolution scans (e.g. 4K/6K) to fit typical mobile and tablet screens using high-quality Lanczos resampling.
- **Skip Small Files (`IMAGE_COMPRESSION_MIN_SIZE_KB=400`)**: Prevents wasting CPU cycles compressing files that are already lightweight.

---

## SQLite Performance & Concurrency

The proxy uses SQLite with Write-Ahead Logging (`WAL` mode) and a shared connection pool:
- Centralized asynchronous write locks (`write_db()`) prevent `sqlite3.OperationalError: database is locked` errors during concurrent metadata syncing, read tracking, and page calculation.
- Automated WAL checkpoints (`PRAGMA wal_checkpoint(TRUNCATE)`) prevent unbounded `-wal` file growth.
- Storage optimization and memory reclamation can be triggered manually via `/stats` or `POST /admin/api/optimize-storage`.
