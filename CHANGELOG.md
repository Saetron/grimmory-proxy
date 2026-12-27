# Changelog

All notable changes to **grimmory-proxy** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Added
- **Stale Thumbnail Cache Cleanup & Invalidation (`app/services/cache.py`, `app/config.py`, `app/database.py`, `app/services/sync.py`, `app/services/memory.py`, `app/services/page_calculator.py`, `app/routers/komga_books.py`, `app/routers/komga_series.py`, `app/routers/admin_webui.py`, `app/templates/stats.html`, `app/templates/settings.html`)**:
  - Added `DiskThumbnailCache.prune_stale()`, `clear_all()`, `delete_thumbnail()`, `invalidate_if_older_than()`, `invalidate_series()`, `invalidate_books()`, and `cleanup_stale_thumbnails()` along with SHA-256 3-segment page thumbnail filenames (`page_<book_hash>_<page_hash>.jpg`) so orphaned book, series, and page thumbnails (plus legacy 2-segment page files) can be pruned safely in a single scan.
  - Added `THUMBNAIL_CACHE_MAX_AGE_DAYS` (`thumbnail_cache_max_age_days`, default `30`, `0` to disable age expiration) with on-read TTL expiration in `DiskThumbnailCache.get_thumbnail()` and live propagation from `POST /admin/api/settings`.
  - Integrated automatic cover/series invalidation and stale thumbnail cleanup into catalog sync (including `coverUpdatedOn`/`coverUpdatedAt` freshness checks and series membership changes), book 404/410 deletion paths, periodic memory GC (hourly), and `POST /admin/api/optimize-storage`, and switched `GET /api/v1/series/{series_id}/thumbnail` to cache under canonical series IDs.
  - Added `POST /admin/api/thumbnails/cleanup` (with `max_age_days` and `dry_run`) and `POST /admin/api/thumbnails/clear` endpoints plus **Clean Stale Thumbnails** / **Clear All Thumbnails** controls on `/stats` and `/settings`.

### Security
- **Metadata Rule Conflict & Diagnostics Regex Handling (`app/services/metadata_rules.py`)**: Replaced regex compilation/execution inside static rule conflict detection (`_rule_pattern_matches_value`) and diagnostics (`_pattern_shadows_pattern`) with a pure-string literal-branch matcher (`_extract_literal_regex_matcher` / `_match_literal_regex`) so user-supplied regex patterns from rule creation/auto-merge and diagnostics are never executed via `re.search` during static analysis. Non-literal regexes are treated conservatively during conflict checks (preventing unsafe rule reordering) and skipped in non-fatal diagnostic checks (CodeQL #27).
- **Security Test API-Key Hashing (`tests/test_security.py`)**: Removed plain SHA-256 hashing of the generated API key in `test_api_key_throttle_uses_key_id_and_cache_uses_keyed_pbkdf2`, verifying keyed salting via salt rotation and throttle keying by `api_keys.id` instead (CodeQL #26).

---

## [1.15.0] - 2026-12-27

### Added
- **Auto-Sync Changelog GitHub Action (`.github/workflows/sync-changelog.yml`)**: Added a workflow that automatically copies root `CHANGELOG.md` to `docs/changelog.md` and commits the update whenever `CHANGELOG.md` changes on `main` (or via manual `workflow_dispatch`), skipping commits when files are already identical.
- **QoL Suite Across Metadata, Mapping & Global WebUI (`app/database.py`, `app/services/metadata_rules.py`, `app/routers/admin_metadata.py`, `app/routers/admin_webui.py`, `app/templates/*.html`, `app/static/*.js`, `app/static/style.css`)**:
  - **Metadata Rules & Taxonomy**: Added a chip-based regex term editor (`#regex-chips-editor`) with **Split into Separate Rules** (`POST /admin/api/metadata/rules/{id}/split`), Taxonomy Browser bulk selection to build combined regex rules in one click, Rule Health & Diagnostics (`POST /admin/api/metadata/rules/diagnostics` for circular/chained aliases, shadowed `stop_on_match` rules, mergeable rules, and 0-match rules with one-click disable), automatic rule history snapshots & undo restore (`GET /admin/api/metadata/rules/history`, `POST /admin/api/metadata/rules/history/{id}/restore`), and scoped single-rule / per-library apply (`rule_id` and `library_id` on `POST /admin/api/metadata/rules/apply`).
  - **Mapping & Book Inspector**: Added keyboard-driven approval queue triage (`J`/`K`/arrows, `A` approve, `Shift+A` proxy-only, `R` reject, `S` skip, `/` search, `?` help), a **Changed only** toggle with selective per-field Apply checkboxes and visual `+`/`−` list diffs in the Change Preview table, and a **Book Inspector** tab (`/metadata?tab=inspector`, `GET /admin/api/metadata/inspect/{book_id}`) displaying upstream vs. proxy metadata, ordered rule traces, and linked external providers.
  - **Global Admin WebUI**: Added a live sidebar background activity indicator (`GET /admin/api/activity`), a `Cmd/Ctrl+K` Command Palette with live book search, floating corner toast notifications (`window.showToast`), and one-click copy buttons for regex patterns, `/logs`, and `/settings` raw `config.json` (`window.copyToClipboard`).
- **Auto-Merging of Duplicate & Same-Outcome Metadata Rules (`app/services/metadata_rules.py`, `app/database.py`, `app/routers/admin_metadata.py`, `app/templates/metadata.html`, `app/static/metadata.js`, `app/static/style.css`)**:
  - Added a semantic-preserving rule merging engine (`merge_metadata_rules`, `find_auto_merge_target`) that removes exact duplicates and combines compatible same-outcome rules (e.g. `Kodansha Comics` + `Kodansha Manga` → `^(?:Kodansha Comics|Kodansha Manga)$`) while guarding against intervening order conflicts, case-sensitive `exact` rules, differing scopes/conditions, and regex backreferences.
  - Added `POST /admin/api/metadata/rules/merge` (with `dry_run`, `merge_same_outcome`, and optional `rule_ids` subset support) backed by atomic SQLite updates (`apply_merged_metadata_rules`) that preserve surviving rule IDs and re-index positions.
  - Added opt-in `auto_merge` support to `POST /admin/api/metadata/rules` (default `false` for API backwards compatibility) and `POST /admin/api/metadata/rules/import`.
  - Added **Merge Rules** (with live mergeable count badge), **Merge Selected** in the bulk bar, a **Merge Preview** modal (`#rule-merge-modal`), and an **Auto-merge into existing rule** checkbox (checked by default) when creating new rules or Duplicate Finder alias rules.
- **Metadata Rules QoL Suite (`app/database.py`, `app/services/metadata_rules.py`, `app/routers/admin_metadata.py`, `app/templates/metadata.html`, `app/static/metadata.js`, `app/static/style.css`)**:
  - Switched the Rules tab to a full-width ordered pipeline with URL-persisted search/filter toolbar (`rq`, `rsource`, `raction`, `rlib`, `rstatus`), human-readable library badges, dimmed disabled rows, active-edit highlighting, and preview match-count badges.
  - Added bulk rule actions (`POST /admin/api/metadata/rules/bulk`) for enabling, disabling, assigning library scope, and deleting multiple selected rules at once.
  - Added click-to-jump order position editing plus `⤒` / `⤓` (Top / Bottom) quick-move controls alongside drag-and-drop (auto-disabled while filtered).
  - Moved the Create/Edit/Clone rule form into a modal editor (`#rule-editor-modal`) shared across tabs so Taxonomy Browser quick-create rules keep your scroll position in place.
  - Added live inline regex validation, catalog autocomplete datalists (`<datalist>`) on pattern, target, and `AND` condition inputs, a multi-term regex builder (Exact / Contains), a starter templates dropdown, and a **Test This Rule** single-rule dry-run (`include_normalization: false`).
  - Moved Dry-Run Preview into a modal (`#preview-modal`) with **Filter by Rule** (showing per-rule match counts) and book title/ID search (`rule_id` and `search` filters on `POST /admin/api/metadata/rules/preview`).
- **URL-Persisted Tabs, Filters, Searches & Pagination (`app/templates/base.html`, `app/templates/dashboard.html`, `app/templates/stats.html`, `app/templates/logs.html`, `app/templates/settings.html`, `app/static/metadata.js`, `app/static/mapping.js`)**:
  - Added a shared `window.UrlState` helper in `base.html` to read, write, and validate query parameters with `history.pushState`/`replaceState` and `popstate` hydration.
  - Persisted active tabs, search queries, library/provider/language/publisher/kind/status filters, sort orders, checkboxes, pagination, and selected queue items in the URL across Dashboard, Stats, Metadata (Rules / Taxonomy Browser / Duplicate Finder), Mapping (Approval Queue / Manual Match Table / Missing Books), Logs, and Settings (alongside existing `#section` hash deep-linking).

### Changed
- **Responsive Collapsible Sidebar Navigation (`app/templates/base.html`, `app/static/style.css`)**:
  - Replaced the top navigation bar with a sticky left sidebar featuring grouped sections (`Catalog`, `Metadata`, `System`), a desktop icon-rail collapse toggle persisted via `localStorage` with a pre-paint script to prevent flash, and a subtle active-route left accent bar safe in Forced Colors Mode.
  - Added a mobile/tablet (`<= 960px`) sticky topbar and swipeable slide-in navigation drawer backed by native `popover="manual"`, CSS scroll snap, `IntersectionObserver`, scroll-driven backdrop fade, and full non-Popover/`scroll-initial-target` fallbacks, while keeping `/admin/login` on a minimal centered shell.
- **Unified Admin WebUI Design System & Tabbed Layouts (`app/static/style.css`, `app/templates/*.html`)**:
  - Added `<meta name="color-scheme" content="dark">`, `color-scheme: dark`, `accent-color`, missing `@keyframes spin`, missing `.btn-warning-ghost` / `.role-badge` aliases, `--color-surface` for sticky table headers, and unified `:focus-visible` outlines.
  - Standardized `.page-shell`, `.page-header`, `.filter-bar`, `.disclosure-card`, `.tab-bar` / `.tab-btn` (with bottom active indicator safe in Forced Colors Mode), `.ui-modal-*`, `.series-explorer-*`, `.code-path`, and `.sticky-save-bar` across all Admin WebUI pages, removing inconsistent inline `max-width` overrides and stray indigo accent colors.
  - Organized `/stats` into 3 tabs (`Catalog`, `Reading`, `System & Audit`) and `/settings` into 6 tabs (`Connection & Sync`, `Image & Cache`, `Metadata Rules`, `Mapping & Providers`, `Notifications`, `Backup & Raw JSON`) with hash deep-linking (`#metadata-rules-settings`, `#mapping-providers-settings`, etc.) and automatic tab switching on invalid form fields.
  - Collapsed `/mapping` offline databases into a compact disclosure card (auto-open only when missing) and converted `/logs` category filters to the shared tab bar.

### Fixed
- **Form Control & Select Dropdown Styling (`app/static/style.css`, `app/templates/dashboard.html`)**: Unified `.form-control`, `select.form-control` (custom SVG chevron with `appearance: none`), and `.btn` heights (`--control-height: 2.375rem`, `--control-height-sm: 2rem`) so search inputs, dropdowns, and buttons align cleanly without squished native macOS selects.

### Removed
- **Redundant Settings Forms & Duplicate Controls (`app/templates/mapping.html`, `app/templates/metadata.html`, `app/templates/pages.html`, `app/templates/stats.html`, `app/templates/dashboard.html`, `app/templates/settings.html`)**:
  - Removed the duplicated mapping policy/precedence/per-library form and offline DB auto-update interval inputs from `/mapping` (now managed canonically in `/settings#mapping-providers-settings`, with a compact read-only policy strip on `/mapping`).
  - Removed the duplicated casing/normalization settings form from `/metadata` (now managed canonically in `/settings#metadata-rules-settings`), keeping the one-shot ISBN-10 cleanup tool on `/metadata`.
  - Removed the duplicate `Retry Failed Files` button from Page Calculation Controls on `/pages`, the duplicate `Close` button in the `/mapping` search modal footer, the duplicate `Reader Image Cache` row in `/stats`, and redundant cross-page nav buttons duplicated in the top navigation bar.

### Security
- **Bulk Manual Action Error Handling (`app/routers/admin_mapping.py`)**: Logged exception details server-side and returned generic error messages for bulk `unlink` and `reapply` failures to prevent exposing internal paths or trace details in HTTP responses (CodeQL #22, #23).
- **API-Key Hashing & Throttle Keying (`app/services/auth.py`, `app/database.py`)**: Replaced plain SHA-256 reuse on API keys with a dedicated keyed PBKDF2 cache-key helper (`_hash_api_key_cache_key`) for in-memory session caching, and updated `Database.get_user_id_by_api_key()` / `_touch_api_key_last_used()` to throttle and update `last_used_at` by `api_keys.id` instead of hashing or retaining the raw API key (CodeQL #24, #25).

---

## [1.14.13] - 2026-12-27

### Changed
- **Container Memory Allocator (`Dockerfile`)**: Switched the production container image to `libjemalloc2` (`PYTHONMALLOC=malloc`, `LD_PRELOAD=/usr/local/lib/libjemalloc.so.2`, `MALLOC_CONF="background_thread:true,dirty_decay_ms:5000,muzzy_decay_ms:5000,narenas:2"`) to eliminate CPython `pymalloc` 256 KiB arena pinning where RSS stays elevated after large syncs despite `gc.collect(2)` and `malloc_trim(0)`.

### Performance
- **Streaming Catalog & User Read-Progress Sync (`app/clients/grimmory.py`, `app/services/sync.py`, `app/services/user_sync.py`)**:
  - Added incremental JSON array streaming (`_iter_json_array_response`, `iter_all_books`, `iter_library_books`) using `httpx` streaming responses and `json.JSONDecoder.raw_decode()` so large `/api/v1/books` payloads are no longer buffered in full as bytes + text + parsed list (~3× RAM spike).
  - Updated `SyncService.sync_all_metadata()` to ingest and release one library at a time when no cross-library global rule pass (`merge_case_duplicates` or `matches_any_author`) is active.
  - Updated `UserSyncService` to release memory with `clear_caches=False` so periodic read-progress syncs no longer wipe active reader page caches.
- **SQLite Pool & Mapping Backup Efficiency (`app/database.py`, `app/services/metadata_mapping.py`, `app/main.py`)**:
  - Reduced per-connection SQLite `cached_statements` from 128 to 32, changed `PRAGMA temp_store` from `MEMORY` to `DEFAULT`, and added `shrink_pool_memory(close_idle=True)` / `checkpoint(..., close_idle_pool=True)` for periodic GC and manual memory reclaim.
  - Added lightweight `Database.has_mapping_backup_rows()` to avoid loading full mapping backups twice on startup, shutdown, backup loops, and empty-DB restore checks.
  - Stream-wrote `metadata_mappings.json` directly with `json.dump()` instead of building a giant string in RAM, cached `get_mappings_backup_status()` by `(mtime_ns, size)`, and issued `posix_fadvise(POSIX_FADV_DONTNEED)` on cold bulk files (`metadata_mappings.json`, newly extracted `mangabaka.sqlite` and `bookwalker.sqlite`).
- **Enhanced Memory & Container Telemetry (`app/services/memory.py`, `app/routers/admin_webui.py`, `app/templates/stats.html`)**:
  - Added jemalloc `mallctl("arena.4096.purge" / "arena.4096.decay")` purging with automatic glibc `malloc_trim(0)` fallback.
  - Added `/proc/self/status` `RssAnon`/`RssFile` breakdown, cgroup v2/v1 container memory vs kernel file cache reporting, allocator label, and cookie/API-key session counts on `/stats` so Docker/Unraid container totals (including OS-reclaimable file cache) are clearly distinguished from actual Python process RSS.

### Fixed
- **Expired Proxy Sessions & Provider Sitemap Pruning (`app/services/memory.py`, `app/main.py`, `app/services/metadata_providers/hanashi.py`)**: Scheduled `db.prune_expired_proxy_sessions()` at startup, during periodic GC, and on manual memory reclaim, and added `HanashiMediaProvider.prune_caches()` invoked during cache pruning cycles.

### Removed
- **Age Rating Preset Pills (`app/templates/metadata.html`, `app/static/metadata.js`, `app/static/style.css`)**: Removed the `0+`–`18+` quick-preset pill buttons from the Metadata Rules rating editor.

### Fixed
- **Metadata Rules Condition Row Layout (`app/static/style.css`)**: Switched Additional Conditions (`AND`) rows in the Metadata Rules editor to a container-aware 2-row card layout so the pattern input spans full readable width in the narrow editor sidebar (expanding back to a single row when wide enough).

---

## [1.14.12] - 2026-12-26

### Added
- **GHCR Container Cleanup Workflow (`.github/workflows/cleanup-packages.yml`, `scripts/cleanup_ghcr.py`)**: Added a weekly and manual (`workflow_dispatch`, default `dry_run: true`) workflow that keeps `latest` plus the newest `keep_tags` releases (default `5`), inspects kept multi-arch OCI indexes / BuildKit attestations to protect referenced child manifests, skips untagged deletions as a fail-safe if manifest inspection fails, and writes a summary to `GITHUB_STEP_SUMMARY`.

### Changed
- **CI & Release Workflows (`.github/workflows/ci.yml`, `.github/workflows/tests.yml`)**: Updated `Build & Release` to read the target release version directly from `VERSION` and enabled concurrency cancellation for superseded `Tests & Consistency Checks` runs.

### Performance
- **Fast Reader Page Streaming & Caching**:
  - Isolated reader page and thumbnail streaming onto a dedicated `httpx.AsyncClient` pool (`read=25s`, fast `0.3s` retry on network errors and transient `429`/`502`/`503`/`504` responses) so background catalog syncs and archive downloads cannot stall page turns.
  - Enabled `MemoryPageCache` (`128 MiB` cap, skipping single entries `> max_bytes`) and background prefetch (`IMAGE_PREFETCH_PAGES`, default `3`, max `8`, concurrency `3`) even when image compression is disabled or pages fall below `IMAGE_COMPRESSION_MIN_SIZE_KB`.
  - Added single-flight request deduplication (`ImageCompressor.fetch_or_get_page()`) so rapid page flips coalesce onto active prefetches (falling through cleanly if a prefetch is cancelled or fails), plus a 5-minute in-memory book metadata cache for non-admin library access checks and prefetch scheduling.
- **Lock-Free API-Key Auth & Caching**: Moved `Database.get_user_id_by_api_key()` off `write_lock` onto the read pool with 60s-throttled background `last_used_at` updates, and added a 60s hashed in-memory API-key session cache invalidated immediately on key deletion or user purge.

### Fixed
- **Top Header Pills & Responsive Navigation (`app/templates/base.html`, `app/static/style.css`)**: Replaced the wrapped two-line `KOMGA BRIDGE` brand badge and multi-row navigation links with a clean stacked brand subtitle, uniform single-line header pills (`Grimmory UI`, username, `Sign Out`), and a single-row `<nav>` with `aria-current="page"` that automatically collapses into a native popover menu when horizontal space is tight.
- **Grimmory SVG Favicon (`app/static/favicon.svg`, `app/main.py`, `app/templates/base.html`)**: Added the official Grimmory SVG icon served at both `/static/favicon.svg` and `/favicon.ico` (with `no-cache` headers) so browsers no longer fall back to cached Komga favicons.
- **Token-Refresh Stampede on Expired JWTs**: Prevented concurrent `401`/`403` responses on expired user cookie or API-key tokens from triggering repeated forced Grimmory logins; media reads proactively use the auto-renewed sync token when configured (after Komga library access checks pass), concurrent sync-token refreshes share a single login, and Basic Auth logins are deduplicated per credential.
- **Disk Page Cache Lookup**: Fixed `DiskPageCache.has_key()` referencing non-existent attributes and guarded against invalid page numbers (`< 1`) before hitting Grimmory.

### Dependencies
- Bumped `actions/setup-node` from `4` to `7` in `.github/workflows/tests.yml` (#99).

---

## [1.14.11] - 2026-12-26

### Added
- **Automatic PR & Push CI (`.github/workflows/tests.yml`)**: Added a dedicated workflow on `push` and `pull_request` (`main`, `dev`) running `pytest`, `node --check` on WebUI scripts, changelog/version/OpenAPI parity checks, and standalone metadata provider import verification.
- **Release Helper Script (`scripts/release.py`)**: Added `python scripts/release.py <version> [--date YYYY-MM-DD] [--dry-run]` to atomically update `VERSION`, `README.md`, `SECURITY.md`, `docs/openapi.json`, `CHANGELOG.md`, and `docs/changelog.md`.
- **Amazon Series-to-Volume Mapping**: Enabled `supports_series_volume_mapping` on `AmazonProvider` (`fetch_series_entries()`, structured `child_entries`) so Amazon series pages (`/dp/<ASIN>`) open cleanly in the interactive Series-to-Volume mapping modal.
- **Read-Only "Test Provider URL" Inspector (`/mapping`, `POST /admin/api/mapping/test-url`)**: Added a collapsible preview panel to test any supported provider URL and inspect the parsed `MetadataCandidate` (plus raw JSON) without queueing items or writing to the database.
- **Auto-Match by ISBN Scanner (`/mapping`, `POST /admin/api/mapping/scan-isbn`)**: Added `Database.get_books_with_isbn_candidates()`, `MetadataMappingService.queue_isbn_books()`, and an **Auto-Match by ISBN** button that scans unlinked books with existing `isbn13`/`isbn10` values and queues lookups across Google Books, Open Library, and Amazon.
- **Manual Match Table Bulk Selection Actions (`/mapping`, `POST /admin/api/mapping/manual/bulk-action`)**: Added row checkboxes, select-all, and a contextual bulk toolbar supporting **Bulk Reapply**, **Bulk Queue**, and **Bulk Unlink** for selected series/books.
- **Provider Health & Config Status Strip (`/mapping`)**: Added `#provider-health-strip` (via `get_provider_health_summary()`) showing live status pills for MangaBaka, BOOK☆WALKER, Koakuma, nhentai, Google Books, and Amazon storefront domain.

### Changed
- **Grouped Dependabot Updates (`.github/dependabot.yml`)**: Consolidated duplicate `pip` configs (`/` and `/docs`) and grouped both `pip` and `github-actions` updates into single weekly PRs.
- **SemVer Patch Bump Fix (`.github/workflows/ci.yml`)**: Fixed automatic bumping when `version_override` is empty to increment the patch segment for 3-part versions (e.g. `1.14.10` → `1.14.11`) and keep `docs/openapi.json` updated.
- **Standalone Provider Imports**: Moved `from app import config as _app_config` inside methods across `bookwalker.py`, `koakuma.py`, `googlebooks.py`, `mangabaka.py`, and `nhentai.py` (matching `amazon.py`) so `app.services.metadata_providers` imports cleanly without circular import errors.

### Fixed
- **CI Release Notes Extraction (`.github/workflows/ci.yml`)**: Stripped trailing `---` horizontal rules and reference links when generating `release_notes.md` from `CHANGELOG.md` so automated GitHub Releases match changelog sections cleanly.

---

## [1.14.10] - 2026-12-26

### Added
- **Amazon Metadata Provider (`amazon`)**: Added support for Amazon book, Kindle, and series pages across regional storefronts (`amazon.com`, `amazon.de`, `amazon.co.uk`, `amazon.co.jp`, `amazon.fr`, `amazon.es`, `amazon.it`, `amazon.ca`, `amazon.com.au`, `amazon.nl`, `amazon.se`, `amazon.pl`, `amazon.com.br`) using `/dp/<ASIN>`, `/gp/product/<ASIN>`, and `amazon:<ASIN>` / `amazon.de:<ASIN>` shorthands. Extracts titles, authors (filtering publishers/translators/editors), publishers, localized publication dates (DE/EN/FR/ES/IT/JP/ISO), languages, ISBN-13/ISBN-10, reading/recommended age ratings, page counts, descriptions, genres, and series names. Adds `AMAZON_DOMAIN` (default `amazon.com`) setting on `/settings` and surfaces clear errors if Amazon serves an anti-bot/CAPTCHA challenge.
- **nhentai Metadata Provider (`nhentai`) & ComicInfo Web Link Auto-Linking**: Added full support for `nhentai.net` galleries via nhentai's REST API v2 (`/api/v2/galleries/{id}`, `/api/v2/search`) supporting gallery URLs (e.g. `https://nhentai.net/g/708907/`), page URLs, schemeless links, and `nhentai:<id>` shorthands. Extracts titles, artists/groups (with bracket fallback), tags/parodies/characters, categories/genres, languages, upload dates, page counts, and ratings, with optional `NHENTAI_API_KEY` (`Authorization: Key ...`) support for higher rate limits. Mirrors Koakuma's ComicInfo Web Link auto-linking workflow (`MAPPING_AUTO_LINK_NHENTAI_WEBLINK`, default `true`, works without an API key) with automatic post-sync queueing, **Link nhentai Web Links** button (`POST /admin/api/mapping/scan-nhentai-weblinks`), and policy controls on `/mapping` and `/settings`.
- **JNC Nina Metadata Provider (`jncnina`)**: Added full support for `jnc-nina.eu` (German & French) series pages (`/de/series/<slug>`, `/fr/series/<slug>`) and volume reader pages (`/de/read/<slug>`, `/fr/read/<slug>`), plus `jncnina:` / `jnc-nina:` shorthands via `api.jnc-nina.eu/app/v2`. Supports interactive series-to-volume mapping (`Band` / `Bd.` / `Tome` recognition), creators, publisher/imprint (e.g. `Dokico`), inferred language (`de`/`fr`), descriptions, tags, genres, age ratings, release dates, and ISBNs, registered directly through the central provider registry.
- **Clear ISBN-10 Option & Bulk Action (`/metadata` & `/settings`)**: Added `METADATA_CLEAR_ISBN10` (default `false`) to automatically clear `isbn10` during metadata rule runs (while keeping `isbn13`), plus an **ISBN-10 Cleanup** section in `/metadata` with live book count, library filter, **Clear ISBN-10 (Proxy Only)**, and **Clear ISBN-10 in Grimmory** (`POST /admin/api/metadata/clear-isbn10`) sending `clearFlags: {"isbn10": true}` to Grimmory.

### Changed
- **Generic ComicInfo Web Link Auto-Linking Refactor**: Consolidated provider-specific Koakuma and nhentai Web Link auto-linking logic into capability hooks on `BaseMetadataProvider` (`supports_weblink_autolink`, `weblink_host_patterns`, `weblink_default_enabled`, `weblink_label_hint`, `weblink_legacy_setting`, `get_weblink_host_patterns()`, `check_weblink_ready()`, `normalize_weblink_url()`, `extract_weblink_external_id()`, `extract_weblink_url_from_book_raw()`).
  - Added `mapping_auto_link_weblinks` (`MAPPING_AUTO_LINK_WEBLINKS`) config map bidirectionally synchronized with legacy `mapping_auto_link_koakuma_weblink` / `mapping_auto_link_nhentai_weblink` fields.
  - Replaced duplicated `queue_*_weblink_books()` bodies and post-sync blocks with `queue_provider_weblink_books()` / `queue_all_weblink_books()` (retaining legacy wrapper methods).
  - Added unified `POST /admin/api/mapping/scan-weblinks` endpoint (retaining `/scan-koakuma-weblinks` and `/scan-nhentai-weblinks`) and replaced per-provider scan buttons and policy toggles on `/mapping` and `/settings` with registry-driven dynamic controls.
- **Centralized Metadata Provider Registry (`app/services/metadata_providers/registry.py`)**: Consolidated all provider registration, display labels, shorthand URL prefixes, supported target types, default-enabled flags, manual-search ordering, and series-to-volume mapping capabilities onto `BaseMetadataProvider` and a single central registry (`register_provider`, `get_provider_names`, `get_default_provider_names`, `get_provider_labels`, `get_provider_descriptors`, `build_providers`).
  - Removed hardcoded provider lists and label dictionaries from `app/config.py`, `app/services/metadata_mapping.py`, `app/routers/admin_mapping.py`, `app/routers/admin_webui.py`, `app/static/mapping.js`, and all 4 admin templates (`mapping.html`, `settings.html`, `dashboard.html`, `stats.html`).
  - Replaced hardcoded `("bookwalker", "hanashi")` series-volume-mapping checks with `supports_series_volume_mapping` / `is_series_volume_mapping_url()` capability hooks and updated `MetadataMappingService.close()` to iterate registered provider instances.
  - Switched the 4 providers that referenced `app.config.settings` (`bookwalker`, `googlebooks`, `koakuma`, `mangabaka`) to module-level config lookups to prevent circular imports when config normalizers query the registry.

### Fixed
- **`/stats` Showing "No mapped items yet" on Large Libraries**: Fixed `Database.get_mapping_provider_stats()` book-level joins (`CAST(b.id AS TEXT) = CAST(... AS TEXT)`) which defeated SQLite's `books.id` `INTEGER PRIMARY KEY` index, causing full table scans per mapped book and hitting the 5-second timeout fallback. Changed joins to `b.id = CAST(... AS INTEGER) AND CAST(b.id AS TEXT) = TRIM(...)` (reducing query time from seconds to single-digit milliseconds while still rejecting non-numeric IDs), raised the `/admin/stats` and `/admin/api/stats` timeout to `10s`, and logged `{map_exc!r}` on error.

### Dependencies
- Updated `fastapi` requirement from `>=0.168.1` to `>=0.168.4` (#98).
- Updated `python-multipart` requirement from `>=0.0.34` to `>=0.0.37` (#97).
- Updated `pypdf` requirement from `>=7.4.0` to `>=7.4.2` (#94).
- Updated `zstandard` requirement from `>=0.23.0` to `>=0.26.0` (#93).
- Updated `zensical` requirement in `docs/requirements.txt` from `>=0.1.6` to `>=0.1.7` (#95, #96).

---

## [1.14.9] - 2026-12-24

### Added
- **Per-Field & Global Metadata Provider Precedence (`MAPPING_FIELD_PROVIDER_PRIORITY`, `MAPPING_PROVIDER_PRIORITY`)**: Added configurable per-field preferred provider overrides (with a global fallback order) when multiple metadata providers are mapped to the same series or book.
  - Added `mapping_field_provider_priority` (`{field: [provider1, provider2, ...]}`) and `mapping_provider_priority` (`[provider1, provider2, ...]`) with env-var/JSON/CSV normalization and `config.json` persistence (`app/config.py`).
  - Added `resolve_provider_order_for_library(library_id, field=...)` and `merge_candidates_into_book_raw()` (`app/services/metadata_mapping.py`) with claimed-field ownership so higher-precedence providers win per field, lower-precedence providers cannot overwrite higher-precedence values (while still filling gaps or merging list/rating fields), and higher-precedence providers supersede lower-precedence values even under `fill_missing` without clobbering unrelated custom Grimmory edits.
  - Wired multi-provider precedence into `preview_approval()`, `approve_item()`, `reapply_target_links()`, and `apply_bookwalker_series_mapping()`, plus deterministic badge ordering across `GET /admin/api/mapping/catalog`, `GET /admin/api/series/search`, and `GET /admin/api/series/{series_id}/books`.
  - Added **Per-Field Preferred Providers** controls (ordered pills with `←`/`→`/`×`, add dropdown, and clear) and a drag-and-drop / arrow-reorderable **Global Fallback Provider Order** list on both `/mapping` and `/settings`, plus an inline **Reapply** button for multi-linked rows in the Manual Match Table.
- **Hanashi Media Metadata Provider (`hanashi`)**: Added full support for `hanashi.media` series pages (`/series/<slug>`) and ebook/volume pages (`/ebooks/<slug>`), plus `hanashi:` shorthands. Decodes SvelteKit `__data.json` payloads (with HTML/JSON-LD fallback) and sitemap search, reuses the interactive series-to-volume mapping modal to map individual Hanashi volumes (`book_provider_mappings`), pulls per-volume ISBNs, descriptions, release dates, authors/illustrators, categories/tags, and publisher (`Hanashi Media`), and cleans up volume rows on unlink.
- **Publisher Filter in Manual Match Table (`/mapping`)**: Added a **Publisher** dropdown (`#manual-publisher-select`) mirroring the Language filter, supporting exact case-insensitive publisher matching and `No Publisher Set` (`__none__`) across both **Series** and **Books** views (`GET /admin/api/mapping/catalog?publisher=`).
- **Intelligent Media-Type Filtering in Manual Match Search Modal**: `POST /admin/api/mapping/manual-search` now infers the target media type from the library name (e.g. `Light Novels` → `Light Novel`, `Manga` → `Manga`, `Webtoons` → `Manhwa`, `Doujinshi` → `Doujinshi`), unambiguous item genres, or explicit title format tags (`(Light Novel)`, `(Manga)`). `#manual-search-modal` automatically filters results to the detected type (over-fetching when filtered) and displays instant client-side type filter pills (**All**, **Light Novel**, **Manga**, etc.) plus a **Show All Types** button when no matches exist for the active filter.
- **Auto-Link Koakuma from Grimmory ComicInfo Web Link**: Books whose Grimmory ComicInfo.xml **Web Link** (`metadata.comicMetadata.webLink`) contains a Koakuma URL (e.g. `koakuma.moe/g/92511`, `https://koakuma.moe/g/92511`, or custom `KOAKUMA_URL` host) are now automatically queued and fetched via Koakuma's API after catalog syncs whenever `KOAKUMA_API_KEY` is configured (`MAPPING_AUTO_LINK_KOAKUMA_WEBLINK`, default `true`). Honors `mapping_auto_apply_manual_url` (auto-applies with `match_source="auto_weblink"`, or leaves in **Ready for Review** with a **Web Link** badge), stops on `HTTP 401`/`403` auth errors, adds a **Link Koakuma Web Links** button (`POST /admin/api/mapping/scan-koakuma-weblinks`) on `/mapping`, and surfaces book-level `target_provider_links` badges on the homepage series cards.
- **Homepage Series Sort Controls (`Query Books on Proxy`)**: Restored newest-added-books-first ordering by default (`sort=latest_book_desc`) on `GET /admin/api/series/search` and added a persistent sort dropdown on the dashboard supporting **Newest Books Added**, **Oldest Books Added**, **Name (A → Z / Z → A)**, **Most / Fewest Volumes**, and **Newest Release Date**.
- **Bidirectional BOOK☆WALKER ↔ MangaBaka Auto-Backlink Toggle**: Added `MAPPING_AUTO_CROSSMATCH_BOOKWALKER_MANGABAKA` (default `true`) to enable or disable automatic offline cross-matching/backlinking in both directions (BOOK☆WALKER → MangaBaka and MangaBaka → BOOK☆WALKER) on `/mapping` and `/settings`. When enabled, applying a MangaBaka match with a BOOK☆WALKER link also queues (or auto-applies, when `MAPPING_AUTO_APPLY_BOOKWALKER_MANGABAKA_URL` is enabled) the matching local BOOK☆WALKER entry offline.
- **Multi-Provider Metadata Links (`target_provider_links`)**: Series and individual books can now link to multiple metadata providers simultaneously (e.g., BOOK☆WALKER + MangaBaka) without overwriting each other. Existing applied queue mappings are automatically backfilled on startup, provider stats count multi-provider coverage, and both `metadata_mappings.json` and Full Backup snapshots export/restore all links.
- **Deterministic Multi-Provider Reapply & Safe Reject/Unlink**: Reapplying a multi-linked target merges providers in the library's configured order (`mapping_library_providers`) using each provider's `mapping_provider_field_modes`, runs Metadata Rules once, and sends a single combined Grimmory writeback per book. Rejecting a staged second provider restores the queue row to `applied` without losing existing links; unlinking removes only that provider (plus BOOK☆WALKER volume/missing rows when unlinking BOOK☆WALKER).
- **Automatic & Bulk BOOK☆WALKER → MangaBaka Cross-Matching**: Added offline reverse lookup (`MangaBakaProvider.find_by_bookwalker_url()`) querying `series_links` across `bookwalker.com` and `global.bookwalker.jp` (including `series_merged` redirects and local volume-to-series resolution) with title+author fallback (`confidence >= 0.85`). Runs automatically after BOOK☆WALKER applies and via the **Cross-Match MangaBaka** button in `/mapping` (`POST /admin/api/mapping/crossmatch-bookwalker-mangabaka`), queueing matches into **Ready for Review** by default with an optional `MAPPING_AUTO_APPLY_BOOKWALKER_MANGABAKA_URL` toggle for exact URL matches.
- **Series-Based Homepage Explorer (`Query Books on Proxy`)**: Updated the dashboard explorer to browse series cards with mapped provider badges (`GET /admin/api/series/search`). Clicking any series opens a **Series Books & Metadata** modal (`GET /admin/api/series/{series_id}/books`) showing each volume's metadata, book-level vs series-level provider links, and `Calc Pages` / `Pull` / `Push` / `JSON` actions.
- **Upstream Grimmory Write Serialization & Conflict Protection**: Added configurable settings (`GRIMMORY_WRITE_CONCURRENCY=1`, `GRIMMORY_WRITE_DELAY_MS=50`, `GRIMMORY_PROGRESS_DEBOUNCE_MS=1500`, `PAGE_CALC_WRITEBACK_ENABLED=true`) in `app/config.py`, `Dockerfile`, and `/settings` to prevent overlapping MariaDB transactions and `SnapshotIsolationException` (error `1020`) conflicts when editing metadata in Grimmory (see upstream `grimmory-tools/grimmory#3165` / `#3415`).

### Changed
- **Global ISBN Dash Stripping**: Normalized ISBNs across `MetadataCandidate`, J-Novel Club, Hanashi Media, metadata merging/writebacks (`_apply_extra_writeback_fields` also strips dashes from existing Grimmory ISBNs on apply/overwrite), Komga DTO mapping (`app/services/mapper.py`), and the homepage Series Books modal so all ISBNs have dashes (`-`) removed.

### Fixed
- **Homepage Series Search `no such column: release_date` on Upgraded DBs**: Removed the unused `books.release_date` reference from `GET /admin/api/series/search` (using `books.released` consistently) and added the missing `ALTER TABLE books ADD COLUMN release_date TEXT` startup migration in `app/database.py` so older SQLite databases stay aligned with `SCHEMA_SQL`.
- **BOOK☆WALKER Volume & Subtitle Matching**: Stopped fabricating volume `number` from positional `display_order` in `BookWalkerProvider._product_entry_dict()` so unnumbered side stories/extras cannot steal numbered volume slots (e.g. side story at slot 10 shifting Vol. 10 to slot 11). Upgraded `_match_book_to_bw_entry()` with normalized volume-name matching (`Vol. 01` ↔ `Volume 1`, `Vol. 10` ↔ `Volume 10`), side-story parity separation, subtitle similarity ranking (correctly separating pairs like `Vol. 07: Exordium` vs `Vol. 07: Finale`), and duplicate-URL avoidance across books in a series.
- **Grimmory Database Lockups / `SnapshotIsolationException` Contention**:
  - Routed all mutating Grimmory API calls in `GrimmoryClient` (`update_book_metadata`, `consolidate_metadata`, `update_read_progress`, `update_read_status`, `reset_read_progress`, `create_reading_session`, `update_koreader_progress`) through a global write semaphore, per-book lock, minimum inter-write pause, and automatic jittered backoff retries on transient DB/lock conflicts (`409`, `423`, `429`, `5xx`, and `400` responses containing `SnapshotIsolation` / error `1020` / deadlock markers).
  - Eliminated concurrent progress/status/KOReader writes on the same book by sequencing `update_read_progress` → `update_read_status` → `send_koreader_progress_sync()` in `komga_progress.py` and `komga_books.py`, and replacing `asyncio.gather()` in `_sync_series_books_read_to_grimmory()` with sequential updates followed by a single status update.
  - Added leading+trailing-edge coalescing for rapid page-turn upstream progress syncs in `komga_books.py` (local SQLite still updates immediately; first page turn and book completion flush with zero delay).
  - Aligned `MetadataRuleService.push_writebacks()` concurrency with `grimmory_write_concurrency` and recognized MariaDB `SnapshotIsolationException` / deadlock markers in `_is_retryable_writeback_error()`.
  - Gated background `pageCount` metadata writebacks in `PageCalculator` behind `page_calc_writeback_enabled`.

### Security
- **Opaque Komga Session Cookies (CodeQL `py/cookie-injection` #21)**: Replaced echoing upstream `user.token` into `KOMGA-SESSION`, `SESSION`, and `remember-me` cookies in `app/routers/komga_auth.py` with opaque server-generated IDs (`secrets.token_urlsafe(32)`), tracked in memory and persisted as SHA-256 hashes in the new SQLite `proxy_sessions` table. Logout (`/api/logout`) and session purges revoke cookies from both memory and SQLite.

---

## [1.14.8] - 2026-12-23

### Added
- **Periodic Metadata Mappings Backup & Restore (`metadata_mappings.json`)**: Added `MAPPINGS_BACKUP_INTERVAL_MINUTES` (default `60`, `0` to disable) and `MAPPINGS_PATH` (defaults alongside `config.json` and `metadata_rules.json`). A background loop (plus graceful shutdown hook) atomically saves `metadata_mapping_queue` and `book_provider_mappings` to `metadata_mappings.json`, startup auto-restores when the database has no mappings yet, and `/settings` adds **Save Mappings Now** and **Restore Mappings File** controls backed by `GET /admin/api/backup/mappings/status`, `POST /admin/api/backup/mappings/save`, and `POST /admin/api/backup/mappings/restore`.
- **New-Volume Auto-Match Queueing (`Ready for Review`)**: During catalog syncs (on non-empty databases), newly discovered books belonging to already-applied BOOK☆WALKER series are automatically matched locally against the BOOK☆WALKER dump (or stored series entries), queued into `metadata_mapping_queue` with `status='pending_review'`, and Missing Books is refreshed for each affected series (`MetadataMappingService.queue_new_books_for_mapped_bookwalker_series()`).
- **Reader Page Prefetch (`IMAGE_PREFETCH_PAGES`, default `2`)**: Added background prefetching of the next 1–5 pages into `MemoryPageCache` (`ImageCompressor.schedule_prefetch()`) without recording read progress for prefetched pages, plus a direct RAM cache fast path in `_serve_book_page()` so cached/prefetched pages skip Grimmory fetches entirely.
- **Automatic Metadata Rules JSON Persistence (`metadata_rules.json`)**: Metadata rules are now atomically auto-saved to `metadata_rules.json` (alongside `config.json`, configurable via `RULES_PATH`) on every create, update, delete, reorder, import, and auto-sort, and auto-restored on startup when the database rules table is empty (`save_rules_file()`, `restore_rules_file_if_empty()`).
- **Shared SQLite Connection Pool**: Added an opt-in reusable SQLite connection pool on `Database` (`enable_pool(max_size=4)`, `shrink_pool_memory()`, `close()`, `get_pool_stats()`), enabled in app lifespan to reduce per-query thread creation and arena churn.
- **Memory, GC & Runtime Cache Telemetry on `/stats`**: Added a live **Memory, GC & Runtime Caches** card to `/stats` (and `memory_telemetry` in `GET /admin/api/stats`) with process RSS, GC interval, last GC summary, page cache hit/miss stats, active sessions, DB pool state, and an inline **Reclaim Memory** button. Exposed `IMAGE_PREFETCH_PAGES` and `MEMORY_GC_INTERVAL_MINUTES` in `/settings`.
- **Catalog Hygiene & Metadata Audit**: Added `GET /admin/api/audit`, `POST /admin/api/audit/cleanup-orphans`, and a **Catalog Hygiene & Metadata Audit** panel on `/stats` surfacing missing descriptions/tags/genres/ISBNs, mixed-language series, duplicate series names, and orphaned `book_provider_mappings` with one-click orphan cleanup.
- **Release & Error Notifications (Webhook / Discord / ntfy / Pushover)**: Added `NotificationService` (`app/services/notifications.py`), settings in `/settings#notifications-settings`, and `POST /admin/api/notifications/test` to send alerts on newly discovered BOOK☆WALKER Missing Books releases, sync errors, and page calculation errors.
- **Full Backup & Restore Snapshot**: Added `GET /admin/api/backup/export` (redacting secrets by default unless `?include_secrets=true`), `POST /admin/api/backup/import` (merge/replace), and a **Full Backup & Restore** section in `/settings` covering settings, metadata rules, mapping queue items, and saved per-book provider mappings.
- **Periodic Garbage Collection & Memory Reclamation (`MEMORY_GC_INTERVAL_MINUTES`)**: Added a background memory GC loop (default every 15 minutes, `0` to disable, configured in `app/config.py` and `Dockerfile`) that runs a passive SQLite WAL checkpoint, prunes expired/idle entries from in-memory caches and registries (`MemoryPageCache` idle pages, `MemoryCache`, `AuthService` expired sessions/throttle/touch maps, `GrimmoryClient` favorites cache, and `komga_books` page-progress locks), runs full generation-2 cyclic garbage collection (with tuned thresholds `(700, 10, 5)`), and invokes glibc `malloc_trim(0)` on Linux. `POST /admin/api/optimize-storage` now also returns a `memory` telemetry summary.
- **Per-Provider Overwrite Policies (`/mapping` and Settings tab)**: New `mapping_provider_field_modes` setting (`{provider: {field: mode}}`) lets every metadata provider override the global Fill / Merge / Overwrite / Ignore policy per field. Unset fields fall back to the global defaults. Enforced centrally in `merge_candidate_into_book_raw()` by the candidate's provider, configurable in a new provider×field grid in the mapping defaults panel.
- **Mapping by Provider Stats**: `/stats` has a new "Metadata Mapping by Provider" section showing applied series/book mappings (plus pending-review counts) per provider (`Database.get_mapping_provider_stats()`, also exposed in `GET /admin/api/stats` as `mapping_providers`).
- **Provider Filter for Mapping Queue**: `GET /admin/api/mapping/queue?provider=` and a provider dropdown in the Approval Queue; bulk Reapply/Remove All are disabled while a provider filter is active.

### Changed
- **Provider Mapping Book Counts**: Provider mapping stats now count every book covered by a provider (books of series mapped to it, individually mapped books, and saved per-volume BookWalker mappings), de-duplicated per book, instead of only individual book queue items.
- **Manual Match Default View**: Manual Match Table now defaults to the **Series** view.
- **Shared Library Access & Metadata Provider Helpers**: Consolidated library-access checks into `has_library_access()` / `require_library_access()` (`app/services/filter_utils.py`), ISBN normalization into `clean_isbn()`, and event-loop-safe rate limiting into `BaseMetadataProvider._get_rate_lock()` (`app/services/metadata_providers/base.py`, plus loop-safe `_get_search_lock()` in `KoakumaProvider`).
- **Router Streaming, Caching & Query Optimizations**:
  - `GET /api/v1/series/{series_id}/file` now streams multi-volume ZIP archives via `SpooledTemporaryFile` (16 MB threshold) and `grimmory_client.download_book_stream()` instead of buffering entire series in RAM.
  - Replaced sequential N+1 `count_books_in_series()` loops in Favorites series endpoints (`komga_series.py`, `komga_collections.py`) with a batched `Database.count_books_by_series_for_book_ids()` query.
  - Added `b.raw_json LIKE ?` pre-filters for `tags`, `genres`, and `publishers` queries in `Database.get_books_list()` to skip JSON parsing on non-matching rows.
  - Offloaded Pillow page thumbnail generation (`get_book_page_thumbnail`) and fallback KOReader partial-MD5 disk hashing (`schedule_koreader_progress_sync`) to worker threads via `asyncio.to_thread()`.
  - Added short-lived (60s, ≤25 MB) `memory_cache` reuse for EPUB archive bytes across `/manifest/epub` and `/resource/{path}`.

### Fixed
- **SQLite Pool Concurrency Race & Path-Switch Leak**: `Database.shrink_pool_memory()` now pops idle connections before running `PRAGMA shrink_memory` and returns them safely afterward, preventing concurrent `get_db()` reuse of the same connection. Changing `db_path` on the same event loop now closes stale pooled connections instead of dropping them.
- **`series_id` Filter Dropped on Series Endpoints**: `GET /api/v1/series` and `POST /api/v1/series/list` now forward `series_ids` to `Database.get_series_list()` / `_build_series_where_clause()` (including `series-` prefix and slug matching).
- **Multi-User Library-Access Isolation Gaps**: Enforced `require_library_access()` on series/book thumbnails, book pages/manifests, book/series read-progress endpoints, R2 progression endpoints, and KOReader sync endpoints. `PUT /koreader/syncs/progress` now also uses the auto-renewing sync token when called by the configured sync user.
- **Komga Session Cookie `Secure` Flag**: `_set_session_cookies()` in `app/routers/komga_auth.py` now honors `settings.cookie_secure` on `KOMGA-SESSION`, `SESSION`, and `remember-me` cookies.
- **Duplicate Language Chip in Manual Match Table**: Removed the duplicate `row.language` pill in `app/static/mapping.js`.
- **Book-Specific BOOK☆WALKER Links in Book Overview**: Books belonging to a BOOK☆WALKER-matched series now display their book-specific volume/chapter URL, applied status, **Source** link, and **Review Series** action in the Manual Match Table **Books (All Volumes)** view (`GET /admin/api/mapping/catalog?target_type=book`). Existing applied BOOK☆WALKER series that predate `book_provider_mappings` are automatically backfilled locally from the BOOK☆WALKER SQLite dump or stored `proposed_metadata.extra.entries` (with zero live HTTP calls). Direct book-level matches continue to override series-derived links, **Unmapped only** excludes series-mapped books, and re-opening/re-applying the BookWalker series modal honors saved URLs and clears stale mappings when a book is skipped.
- **Missing Books Ignored Manual Volume Mappings**: Per-book BookWalker volume/chapter mappings chosen in the manual search modal are now persisted (`book_provider_mappings` table) and used by `refresh_missing_books_for_series()` (including full refreshes), so oddly named books mapped by hand are no longer listed as missing.
- **Long-Running Memory & Resource Leaks**: Closed upstream `httpx.Response` streams via `aclose()` after `GET /api/v1/books/{id}/file` finishes streaming, evicted unlocked per-user/book `_page_progress_locks` entries after use, capped SQLite cache/mmap usage in MangaBaka and BOOK☆WALKER dump indexing and read connections (`PRAGMA cache_size = -2000`, `PRAGMA mmap_size = 0`, `PRAGMA shrink_memory`), and triggered `release_memory(clear_caches=False)` after dump installs and heavy metadata mapping jobs.

---

## [1.14.7] - 2026-12-22

### Added
- **Koakuma Option in Manual Match Search Modal (`/mapping`)**:
  - Added **Koakuma (live)** as an opt-in (unchecked by default) source checkbox in `#manual-search-modal` for both books and series (`app/static/mapping.js`), keeping local DB searches instant while allowing users to query Koakuma live on demand.
  - Added a helpful warning in `MetadataMappingService.search_providers_direct()` when Koakuma is selected without `KOAKUMA_API_KEY` configured in Settings (`app/services/metadata_mapping.py`).
- **Grouped Missing Books Series View (`/mapping`)**:
  - Grouped missing volumes and chapters by series in `GET /admin/api/mapping/missing` (`Database.get_missing_series_books_grouped()`), merging local series that share the same normalized BOOK☆WALKER `series_url` (or `series_name` fallback) and deduplicating overlapping entries by `(provider, external_id)` while preserving all underlying row IDs.
  - Paginated Missing Books by series group and aligned `get_missing_series_books_count()` to count deduplicated active entries so the tab badge matches the panel total.
  - Added `POST /admin/api/mapping/missing/dismiss-bulk` and `Database.set_missing_books_dismissed_bulk()` for dismissing/restoring an entire series or deduplicated item in one action.
  - Replaced the flat Missing Books table with collapsible per-series cards (`app/templates/mapping.html`, `app/static/mapping.js`, `app/static/style.css`) featuring library badges, missing count pills, compact volume/chapter range summaries, **Expand All / Collapse All**, **Series Page**, and **Dismiss / Restore Series** actions.
- **Open Library & Google Books Providers for Normal Books**:
  - Added `OpenLibraryProvider` (`app/services/metadata_providers/openlibrary.py`) supporting title/ISBN search, direct URL/shorthand lookup (`openlibrary.org/works/...`, `/books/...`, `/isbn/...`, `openlibrary:...`), subject noise filtering, genre/tag splitting, and 3-letter-to-2-letter language normalization.
  - Added `GoogleBooksProvider` (`app/services/metadata_providers/googlebooks.py`) supporting title/ISBN search, direct URL/shorthand lookup (`books.google.*`, `google.com/books/edition/...`, `googlebooks:...`), category splitting, mature content rating mapping, optional `GOOGLE_BOOKS_API_KEY` support in Settings, and clear HTTP 429 rate-limit messages.
- **Per-Library Metadata Search Providers**:
  - Added `MAPPING_LIBRARY_PROVIDERS` setting (`app/config.py`, `normalize_mapping_library_providers()`) allowing admins to assign default metadata search providers per library in both `/settings#mapping-providers-settings` and `/mapping`.
  - Automatically applies each library's configured providers when enqueueing items with omitted `providers`, changing the Queue Builder library dropdown, and opening or querying the Manual Match Search Modal.
- **Language Filter in Manual Match Table (`/mapping`)**:
  - Added `language` query filtering (`GET /admin/api/mapping/catalog?language=...`, including `__none__` for books/series without a language) backed by `Database.get_catalog_for_manual_match()`.
  - Added a **Language** dropdown populated from catalog languages and compact language pills in Manual Match Table rows (`app/templates/mapping.html`, `app/static/mapping.js`, `app/routers/admin_mapping.py`).
- **Manga Passion Provider (`api.manga-passion.de`)**:
  - Added `MangaPassionProvider` (`app/services/metadata_providers/mangapassion.py`) supporting German manga, light novel, and artbook edition/volume lookups via `https://api.manga-passion.de` and direct URL/shorthand matching (`manga-passion.de/editions/...`, `/volumes/...`, `mangapassion:...`).
  - Maps `source.type` to `series_type`, demographic tags (`type=0`) to `tags`, genre tags (`type=1`) to `genres` (filtering imprints/extras/print features), age/content ratings, ISBN-13/10, and strips sentinel `2999-12-31` release dates.

### Changed
- **Admin UI Copy Cleanup & Unification**:
  - Removed technical/internal jargon (`zero-HTTPS`, `SQLite v2 dump`, `bkwk-db.sqlite.zst`, `Bearer token`, `read scope`, `scalars`, `HTTP 429`, `post-rules`) from user-facing labels, hints, and search warnings across `/mapping`, `/metadata`, `/settings`, `/pages`, and `/admin`.
  - Unified provider branding (`BOOK☆WALKER`), pagination labels (`Previous` / `Next`), action phrasing (`Proxy Only` vs `Write Back to Grimmory`), and page container width (`1280px` on `/metadata` to match `/mapping`).

### Fixed
- **Grimmory Sync Login Timeout Retries & Readable Error Logging**:
  - Increased the sync login timeout in `GrimmoryClient.get_sync_token()` (`app/clients/grimmory.py`) from `15s` to `30s` and added retries with exponential backoff for transient timeouts, network errors, and HTTP `502`/`503`/`504` responses (without retrying `401`/`403` auth errors).
  - Added a single retry on transient timeout/network errors for idempotent `GET` requests in `GrimmoryClient._request_with_auth()`.
  - Updated `SyncService.sync_all_metadata()` (`app/services/sync.py`) to log the exception class name (e.g., `ReadTimeout`) when `str(exc)` is empty instead of `Sync cycle failed: `.
- **Server-Side Background Apply Queue for Metadata Mapping**:
  - Added a persistent server-side background apply worker in `MetadataMappingService` (`enqueue_apply_job`, `get_apply_status`, `background=true` on `/approve` and `/bookwalker-series-apply`) and a new `applying` queue status (counted under **Queued** and reset to `pending_review` on restart via `reset_stale_fetching_mapping_items()`).
  - Eliminates items remaining stuck in **Ready for Review** when multi-volume Grimmory writebacks run past a page refresh or reverse-proxy timeout, keeping the live progress banner visible across reloads.
- **Existing Tag / Taxonomy Lowercase & Casing Normalization on Grimmory**:
  - Added `GrimmoryClient.get_book_facet()` (`GET /api/v1/books/facets/{facetName}`) and `MetadataRuleService._reconcile_grimmory_facet_casing()` so `Apply & Write Back` and scheduled syncs directly detect and consolidate wrongly-cased live Grimmory `tags`, `genres`/`categories`, `moods`, `authors`, `publishers`, and `languages` — even when local `books.upstream_raw_json` already holds normalized values.
  - Added single-hop consolidation when the desired casing already exists as a distinct exact facet entry alongside the old casing, retaining two-hop rename (`old -> temp -> new`) for case-insensitive DB collations.
  - Extended `_detect_grimmory_case_mismatches()` to cover scalar `publisher` and `language` fields (`publishers`, `languages`).
  - Updated `MetadataRuleService.push_writebacks()` to propagate consolidation errors into `error_count` and defer persisting `books.upstream_raw_json` for mismatched books until consolidation completes (restoring Grimmory's actual returned casing if consolidation fails so subsequent runs retry cleanly).
  - Ensured `rebuild_taxonomy_tables(from_books_raw=True)` runs during `apply_all_rules()` when normalization is active even if `books.raw_json` had zero row diffs.

---

## [1.14.6] - 2026-12-22

### Added
- **BOOK☆WALKER Daily SQLite Database Dump Integration (`bkwk-db.sqlite.zst`)**:
  - Added `BookWalkerDumpManager` (`app/services/metadata_providers/bookwalker.py`) to download, ETag/`Last-Modified`-check, zstd-decompress, index, and atomically install `https://static.bookwalker.com/data/bkwk-db.sqlite.zst` locally (configured via `BOOKWALKER_DB_PATH`, default `./data/bkwk-db.sqlite`, editable in `/settings#mapping-providers-settings`).
  - Added `zstandard>=0.23.0` to `requirements.txt` for Python 3.12 Docker decompression with Python 3.14 stdlib `compression.zstd` fallback.
  - Updated `BookWalkerProvider` to perform `search()`, `fetch_by_url()`, and `fetch_series_entries()` directly against the local SQLite dump with zero HTTPS requests when installed (filtering audiobooks, add-ons, and BISAC namespace-4 tags; mapping namespace-1 genres, namespace-2 tags, namespace-3 `adult` to `content_rating="ADULT"`, primary non-translator contributors, combined short + long descriptions, and valid ISBN-13/ISBN-10 values), falling back gracefully to live HTTP when the local DB is absent or an entry is missing.
  - Added `POST /admin/api/mapping/bookwalker/download`, exposed `bookwalker_status` in `/mapping` and `GET /admin/api/mapping/status`, and added a **BOOK☆WALKER Local Database** status/download card next to MangaBaka on `/mapping`.
- **Manual Match Table Search Modal (`/mapping`)**:
  - Added `POST /admin/api/mapping/manual-search` (`MetadataMappingService.search_providers_direct()`) searching BOOK☆WALKER for books and BOOK☆WALKER + MangaBaka for series.
  - Added a **Search** button on every row of the Manual Match Table and the `#manual-search-modal` dialog (`app/templates/mapping.html`, `app/static/mapping.js`, `app/static/style.css`) with pre-filled title search, source toggles, confidence/kind/ISBN/tag badges, safe external links, and one-click **Select & Match** integration (automatically opening `#bw-series-modal` when selecting a BOOK☆WALKER series).
- **Scheduled Auto-Updates for MangaBaka & BOOK☆WALKER Local Databases**:
  - Added `MANGABAKA_UPDATE_INTERVAL_HOURS` and `BOOKWALKER_UPDATE_INTERVAL_HOURS` (default `24`, `0` to disable) in `app/config.py`, `/settings#mapping-providers-settings`, and inline controls on both local database cards in `/mapping`.
  - Added background scheduler `MetadataMappingService.start_db_update_loop()` (started in `app/main.py` lifespan) that automatically checks installed local DB dumps for updates and refreshes Missing Books after a BOOK☆WALKER dump update.
- **Missing Books Tab on `/mapping`**:
  - Added `missing_series_books` SQLite table and helpers (`app/database.py`), enriched BOOK☆WALKER series entries with `published_date` and `isbn`, and added `GET /admin/api/mapping/missing`, `POST /admin/api/mapping/missing/refresh`, and `POST /admin/api/mapping/missing/{id}/dismiss`.
  - Mapped BOOK☆WALKER series automatically compare their volume/chapter listing against local books and list unowned items in the new **Missing** tab with direct BOOK☆WALKER links, library/type/search filters, and dismiss/restore controls.
- **Series Type Badges & Background Queue in Mapping Modals**:
  - Exposed `series_type` (`Light Novel`, `Manga`, etc.) on BOOK☆WALKER local SQLite and HTML-scraped candidates (`app/services/metadata_providers/bookwalker.py`) and rendered a highlighted series type pill in the Manual Match Search Modal for both BOOK☆WALKER and MangaBaka results (`app/static/mapping.js`, `app/static/style.css`).
  - Updated `#bw-series-modal` confirmation (`Confirm & Fetch Mapped Books` and `Apply Series Text Only`) to close immediately and process sequentially via a live background apply queue (`#mapping-bg-jobs-bar`) so users can queue up multiple series mappings without blocking (`app/templates/mapping.html`, `app/static/mapping.js`, `app/static/style.css`).

### Fixed
- **Existing Tag / Taxonomy Casing Normalization Writeback in Grimmory**:
  - Added `GrimmoryClient.consolidate_metadata()` (`POST /api/v1/books/metadata/manage/consolidate`) and automatic two-step case-safe rename detection (`old -> temp -> new`) in `MetadataRuleService.push_writebacks()` when Grimmory's case-insensitive MariaDB collation preserves an existing tag/category/mood/author casing on `PUT /api/v1/books/{id}/metadata`.
  - Updated `/metadata` dry-run previews (`app/static/metadata.js`) to display `Normalization` instead of an empty `Matched rules:` pill when a book is changed solely by casing/duplicate normalization.

### Performance
- **Python Memory & Allocator Optimization**:
  - Lowered default `SQLITE_CACHE_SIZE` from `-8000` (8 MB) to `-2000` (2 MB) and `SQLITE_MMAP_SIZE` from `67108864` (64 MB) to `0` so short-lived `aiosqlite` connections do not pin mmap pages in container RSS (`app/config.py`, `Dockerfile`).
  - Added Linux glibc tuning env defaults (`MALLOC_ARENA_MAX=2`, `MALLOC_TRIM_THRESHOLD_=131072`, `MALLOC_MMAP_THRESHOLD_=131072`) in `Dockerfile`, cached `libc.so.6` with full `gc.collect(2)` and optional `clear_caches` in `app/services/memory.py`, and executed `PRAGMA shrink_memory` inside `Database.checkpoint()` (`app/database.py`).
  - Added a 64 MB byte cap (`max_bytes`) alongside `max_items` in `MemoryPageCache` so large comic pages cannot balloon RAM (`app/services/image_compressor.py`).
  - Replaced `copy.deepcopy()` calls in `_canonicalize_book_raw()` and `merge_writeback_into_upstream()` with fast two-level shallow copies (`app/services/metadata_rules.py`).
  - Added streaming `Database.iter_active_books_for_rules()`, `Database.get_series_raw_map()`, `Database.apply_book_rule_updates_batch_no_rebuild()`, `_SeriesRuleAggregator`, and streaming case-count accumulation to eliminate full-catalog duplication during `MetadataRuleService.preview_rules()` and `apply_all_rules()` (`app/database.py`, `app/services/metadata_rules.py`).
  - Converted `SyncService.sync_all_metadata()` to fetch libraries sequentially (filtering audiobooks immediately), evaluate rules in-place (only snapshotting `upstream_raw_json` for changed books), deduplicate series metadata in O(1) using per-series sets, and flush books in 500-row chunks (`app/services/sync.py`).
  - Converted `UserSyncService` fallback library fetching to sequential calls, cleared fetched book lists immediately after slimming, and delayed startup user read-sync until initial catalog sync completes (`app/services/user_sync.py`).

---

## [1.14.5] - 2026-12-22

### Added
- **Per-Queue Bulk Actions (`Reapply All` & `Remove All`) on `/mapping`**:
  - Added **Reapply All** and **Remove All** buttons to every metadata mapping queue tab (`Ready for Review`, `Queued`, `No Match`, `Applied`, `Rejected`, `Errors`, `All`) backed by `POST /admin/api/mapping/queue/reapply` and enhanced `POST /admin/api/mapping/queue/clear` (`app/database.py`, `app/services/metadata_mapping.py`, `app/routers/admin_mapping.py`, `app/templates/mapping.html`, `app/static/mapping.js`).
  - `Reapply All` re-applies items with matched candidates using current default policies and rules (or re-queues unmatched items for fetching); `Remove All` cleanly stops the worker when clearing queued items and matches both `pending_fetch` and `fetching` rows so the list always matches the badge count.
- **Automatic Taxonomy Casing & Case-Only Duplicate Merging**:
  - Added `METADATA_TAXONOMY_CASE_MODES` (`none`, `lowercase`, `capitalize`, `title`, `uppercase` per field across `tag`, `genre`, `mood`, `publisher`, `language`, `author`) and `METADATA_MERGE_CASE_DUPLICATES` (`app/config.py`, `app/routers/admin_metadata.py`, `/metadata`, `/settings#metadata-rules-settings`).
  - Integrated post-rule casing transformation and two-pass case-only duplicate merging across `MetadataRuleService` previews/runs/scheduled runs (`app/services/metadata_rules.py`), `SyncService` (`app/services/sync.py`), and `MetadataMappingService` (`app/services/metadata_mapping.py`), including detection and Grimmory writeback of same-book raw case duplicates (e.g. `["Drama", "drama"]`).
- **BOOK☆WALKER Chapter Support & ISBN Mapping**:
  - Added `/chapter/{id}/{slug}` URL parsing and metadata extraction alongside `/volume/...` and `/series/...` in `BookWalkerProvider` (`app/services/metadata_providers/bookwalker.py`), with parent series link discovery prioritizing the real `_listLink` anchor instead of recommendation carousels.
  - Added `isbn` extraction (ISBN-13/ISBN-10) from BOOK☆WALKER pages and integrated `isbn` across `MAPPING_FIELDS`, the `/mapping` diff preview, merge helpers, and Grimmory writeback payloads (`isbn13`/`isbn10`, popping top-level stale keys in `merge_writeback_into_upstream`).
- **Configurable Per-Field Overwrite Policies & Manual URL Auto-Apply**:
  - Added persistent settings `MAPPING_AUTO_APPLY_MANUAL_URL`, `MAPPING_WRITEBACK_ENABLED`, `MAPPING_APPLY_RULES`, and `MAPPING_FIELD_MODES` (`app/config.py`, `/settings#mapping-providers-settings`, `/mapping` preferences card, and `POST /admin/api/mapping/preferences`) supporting per-field policies (`ignore`, `fill_missing`, `overwrite`, plus `merge` for list/rating fields), including ignoring ISBNs.
  - Manual URL drops/pastes on non-series targets now auto-apply immediately according to the saved defaults when enabled (`auto_apply` toggle in `/mapping` Manual Match toolbar and `POST /admin/api/mapping/manual-match`).
- **BOOK☆WALKER Series Volume/Chapter Confirmation Modal**:
  - Added `GET /admin/api/mapping/queue/{queue_id}/bookwalker-series-map`, `POST /admin/api/mapping/queue/{queue_id}/bookwalker-series-apply`, and the `#bw-series-modal` confirmation dialog on `/mapping` (`app/templates/mapping.html`, `app/static/mapping.js`, `app/static/style.css`). When mapping a BOOK☆WALKER `/series/...` URL to a local series, users confirm or adjust suggested volume/chapter URLs per local book (or skip / apply series fallback) so each volume/chapter pulls its own metadata instead of overwriting every book with series text.

### Fixed
- **BOOK☆WALKER Series Genre Extraction & Merging**:
  - Fixed `BookWalkerProvider._extract_browse_facets()` classifying `/browse?genres.include%5B%5D=...` and `filter.genre` links under `tags` instead of `genres`, and replaced `if not genres:` checks in `BookWalkerProvider.fetch_by_url()` and `MetadataMappingService.apply_bookwalker_series_mapping()` with deduplicated merging so series genres (e.g. `Comedy`, `Fantasy`, `Action`) are always applied to volumes/chapters even when breadcrumbs already provide `Light Novel`/`Manga` (`app/services/metadata_providers/bookwalker.py`, `app/services/metadata_mapping.py`).
  - Ensured `confirmBookWalkerSeriesMapping()` in `app/static/mapping.js` fills in `DEFAULT_FIELD_MODES` (defaulting `genres` to `merge`) when saved preferences omit a field.
- **Grimmory HTML Description Line Breaks in Review Preview & Persistence**:
  - Updated `MetadataMappingService.preview_approval()`, `MetadataRuleService.preview_rules()`, `approve_item()`, and `apply_bookwalker_series_mapping()` to format and persist `<br/><br/>` line breaks consistently across review previews, local `raw_json`, and Grimmory writebacks (`app/services/metadata_mapping.py`, `app/services/metadata_rules.py`).
  - Updated the `/mapping` Approval Inspector diff renderer (`app/static/mapping.js`) to preserve whitespace (`pre-wrap`) with a higher 2,000-character preview limit and scroll container for descriptions.
- **Grimmory HTML Description Line Breaks**:
  - Converted newline sequences in descriptions to `<br/><br/>` on Grimmory writeback (`format_description_for_grimmory()` in `app/services/metadata_rules.py` and `app/services/metadata_mapping.py`), including upgrading existing `\n` descriptions when reapplying queue items, while keeping plain newlines inside local diffs/rules.
- **BOOK☆WALKER Combined Description Extraction**:
  - Fixed `BookWalkerProvider` truncating either the short teaser blurb or the expanded "Read more" description (`_extract_rsc_expanded_description`, `_combine_descriptions`): now extracts the multiline expanded description from Next.js RSC `self.__next_f.push(...)` chunks (falling back to `<meta name="description">`) and combines both the short JSON-LD teaser and expanded text separated by `\n\n` when neither contains the other.

### Dependencies
- Merged Dependabot PRs:
  - `#90`: Updated `fastapi` requirement from `>=0.166.0` to `>=0.168.1`.
  - `#91`: Updated `pypdf` requirement from `>=7.3.1` to `>=7.4.0`.
  - `#92`: Updated `uvicorn[standard]` requirement from `>=0.56.0` to `>=0.58.0`.

---

## [1.14.4] - 2026-12-15

### Added
- **Manual Match Scroll Table (`/mapping`)**:
  - Added a **Manual Match Table** view tab on `/mapping` (`GET /admin/api/mapping/catalog`, `POST /admin/api/mapping/manual-match`, `Database.get_catalog_for_manual_match()`, `Database.upsert_manual_mapping_item()`, `MetadataMappingService.manual_match_by_url()`) letting administrators scroll/infinite-scroll through all books or series, filter by library/search/missing-metadata/unmapped status, drag-and-drop or paste any MangaBaka, J-Novel Club, BOOK☆WALKER, or Koakuma link directly onto a row to auto-fetch metadata, and jump directly to the Approval Inspector.
- **External Metadata Mapping Queue & Provider Integrations**:
  - Added a dedicated `/mapping` (`/admin/mapping`) Admin WebUI and `/admin/api/mapping/*` management API (`app/routers/admin_mapping.py`, `app/services/metadata_mapping.py`, `app/templates/mapping.html`, `app/static/mapping.js`) to queue series or individual books (`metadata_mapping_queue`), inspect candidate matches or paste direct provider URLs, preview live before/after diffs with active Metadata Rules applied, and approve metadata locally or write back to Grimmory.
  - Added **Series-to-Volume Metadata Spreading**: approving a series-level match automatically merges and spreads approved metadata across every active volume in the series (both locally in SQLite and via Grimmory book metadata writebacks), leaving cover images untouched.
  - Added **MangaBaka Local SQLite v2 Provider** (`app/services/metadata_providers/mangabaka.py`) with `MangaBakaDumpManager` for downloading, SHA-256 verifying, extracting, and indexing MangaBaka daily SQLite v2 dumps (`MANGABAKA_DB_PATH` / `./data/mangabaka.sqlite`), including spoiler tag filtering, `content_rating` mapping, `original_language`, and BOOK☆WALKER link discovery.
  - Added **J-Novel Club Provider** (`app/services/metadata_providers/jnovel.py`) using `labs.j-novel.club` JSON APIs (`?format=json`) for series and volume search/fetch, creator role attribution, tags, and release dates.
  - Added **BOOK☆WALKER Provider** (`app/services/metadata_providers/bookwalker.py`) supporting `/volume/...` and `/series/...` URL scraping (JSON-LD metadata, browse facet tags/authors/publisher, and parent series enrichment) with clean failure reporting on Cloudflare anti-bot challenges.
  - Added **Koakuma Provider** (`app/services/metadata_providers/koakuma.py`) supporting Koakuma JSON:API 1.1 endpoints (`/api/v1/galleries`, `/api/v1/galleries/{id}`), configurable base URL (`KOAKUMA_URL`) and Bearer API key (`KOAKUMA_API_KEY`, required by Koakuma for gallery tags), tag namespace splitting (`artist`/`group`/`cosplayer` &rarr; authors, descriptive namespaces &rarr; tags), category rating/genre mapping, language normalization, search query sanitization, and rate-limit compliance.
- **Language Taxonomy Support**:
  - Added normalized `languages` and `book_languages` SQLite tables (`app/database.py`), `extract_language()` (`app/services/mapper.py`), and `language` support across Metadata Rules (`alias`, `remove`, `move_to`, `copy_to`, `add_to`, `remove_from`, multi-condition `AND`, and Grimmory writeback + `clearFlags`), `/metadata` KPIs / Taxonomy Browser / Duplicate Finder, and `/stats` completeness & Top Taxonomy highlights.

### Changed
- Added `MANGABAKA_DB_PATH`, `KOAKUMA_URL`, and `KOAKUMA_API_KEY` configuration settings (`app/config.py`, `/settings#mapping-providers-settings`) and updated `docs/configuration.md` and `docs/endpoints.md`.

### Fixed
- **Koakuma Origin Routing, Language Code Normalization & Title Author Fallback**:
  - Updated default `KOAKUMA_URL` (`app/config.py`, `app/templates/settings.html`, `docs/configuration.md`) from `https://koakuma.si` to `https://koakuma.moe`, and updated `KoakumaProvider.fetch_by_url()` (`app/services/metadata_providers/koakuma.py`) to query the pasted `koakuma.*` origin directly even if `KOAKUMA_URL` is configured to another mirror.
  - Mapped Koakuma flag language codes (`gb`/`us` &rarr; `en`, `jp` &rarr; `ja`, `cn`/`tw`/`hk` &rarr; `zh`, `kr` &rarr; `ko`, etc.), added leading-bracket creator extraction fallback (`[Author]` / `[Circle (Artist)]`) when Koakuma omits tag relationships, and surfaced `extra.tags_hint` in `/mapping` (`app/static/mapping.js`) and `/settings` reminding users to adjust **Settings &rsaquo; Display &rsaquo; Tags per gallery** on Koakuma when 0 tags are returned.
- **GitHub Pages Docs Deployment Artifact Race**:
  - Split `.github/workflows/docs.yml` into separate `build` and `deploy` (`needs: build`) jobs so `actions/deploy-pages@v5` reliably finds the `github-pages` artifact uploaded by `actions/upload-pages-artifact@v5`.

### Security
- **CodeQL URL & DOM Taint Remediation (`#17`, `#18`, `#19`, `#20`)**:
  - Replaced substring matching in `MangaBakaProvider.find_bookwalker_links()` (`app/services/metadata_providers/mangabaka.py`) and hardened `BookWalkerProvider` (`app/services/metadata_providers/bookwalker.py`) and `JNovelClubProvider` (`app/services/metadata_providers/jnovel.py`) with strict `urllib.parse.urlparse()` scheme (`http`/`https`) and allowlisted hostname checks to block spoofed-host URL bypasses and SSRF vectors.
  - Updated `app/static/mapping.js` to never fall back to raw untrusted dropped/pasted strings in `row.selected_url` (`qItem.selected_url || null`) and to canonicalize all `Source` anchor `href` attributes through `toSafeHttpUrl()` using `new URL(...)`.

---

## [1.14.3] - 2026-12-14

### Added
- **Rule Clone, JSON Import/Export, Auto-Sort & Duplicate Finder**:
  - Added one-click **Clone** buttons on metadata rule rows (`app/static/metadata.js`), portable JSON pipeline backup/restore (`GET /admin/api/metadata/rules/export`, `POST /admin/api/metadata/rules/import`), and automatic rule pipeline ordering (`POST /admin/api/metadata/rules/auto-sort` supporting `cleanup_first` and `enrich_first` strategies in `app/services/metadata_rules.py`).
  - Added a **Duplicate Finder** tab on `/metadata` (`GET /admin/api/metadata/duplicates`, `find_taxonomy_duplicates`) detecting casing, punctuation/spacing, singular/plural, and `"Last, First"` author variants with one-click alias rule creation.
- **Expanded `/stats` Insights & `/settings` Connection Tester**:
  - Added **Reading Insights Over Time** (last 12 active months timeline + **Recently Finished Books**) and **Largest Series** / **Largest Books** leaderboards to `/stats` (`Database.get_detailed_stats()`).
  - Added a **Test Connection** button on `/settings` (`POST /admin/api/settings/test-connection`) verifying upstream Grimmory reachability, latency, sync credentials, and library access before saving.
- **Native Multi-Condition `AND` Metadata Rules**:
  - Extended metadata rules (`metadata_rules.conditions_json`, `CompiledCondition`, `validate_condition_payload`) with an ordered list of **Additional Conditions (`AND`)**, allowing a single rule to require multiple tags, genres, moods, publishers, authors, or descriptions simultaneously (including `not_exists` and `matches_any_author` / `matches_book_authors`, e.g. `tag: vanilla` AND `tag: comedy` → `add_to mood: wholesome`).
  - Added the interactive **Additional Conditions (`AND`)** condition builder to the rule editor and multi-condition summary badges to the ordered rules table on `/metadata`.
- **Dedicated `/pages` Engine View & Expanded `/stats` Analytics**:
  - Moved the **Page Calculation Engine** controls, enrichment progress bar, live task monitor, and **Problematic Files & Calculation Errors** table onto its own dedicated `/pages` (`/admin/pages`) navigation tab (`app/templates/pages.html`).
  - Expanded `/stats` (`/admin/stats` and `GET /admin/api/stats`) with rich SQL-backed analytics (`Database.get_detailed_stats()`): 6-card KPI summary, **Libraries Breakdown** with per-library page coverage, detailed **Format Distribution**, **Bridge Storage, Cache & Health** (SQLite/WAL, thumbnails, RAM image cache, indexed `book_pages`), **Metadata Completeness** bars, **Age Rating Distribution**, **Reading Progress by User**, and interactive **Top Taxonomy Highlights** across genres, tags, authors, moods, and publishers.
- **Conditional Metadata Rules (`add_to`, `remove_from`, `not_exists`)**:
  - Added conditional actions `add_to` (*If Matched → Add Value(s) to Field*) and `remove_from` (*If Matched → Remove Value(s) from Field*) supporting comma-separated multi-value additions/removals, same-field additions, description-triggered conditionals, and non-destructive matching.
  - Added `not_exists` (*Does Not Exist / Missing*) match type to trigger conditional rules (`add_to`, `remove_from`, `set_age_rating`) when a specific value is absent or a field is empty (`*`), plus a `+ Add` quick-rule button in `/metadata` Taxonomy Browser.

### Changed
- **Consolidated Metadata Rule Settings into `/settings`**:
  - Moved **Auto-Apply During Catalog Sync**, **Modification Scope** (Proxy-Side Only vs. Grimmory Writeback), and **Scheduled Rule Interval (Minutes)** into a dedicated **Metadata Rules, Writeback & Schedule** section (`#metadata-rules-settings`) on `/settings`, keeping `/metadata` focused on rule authoring, live execution status, and taxonomy browsing with a quick link to `/settings#metadata-rules-settings`.
- **Admin UI Consistency & Docs Setup**:
  - Added a **Metadata Rules** log stream tab to `/logs` (`GET /admin/api/logs`, `POST /admin/api/logs/clear`), compacted the 6-card KPI grid and truncated oversized action pills cleanly on `/metadata`, and aligned `docs/configuration.md`, `docs/endpoints.md`, `README.md`, and `docker-compose.stack.example.yml` with the latest metadata rule settings and endpoints.

### Fixed
- **Grimmory Writeback Retry Resilience on Busy/400 Responses**:
  - Updated `MetadataRuleService.push_writebacks()` (`app/services/metadata_rules.py`) to cap writeback write concurrency (`<= 3`) and automatically retry transient/server-busy failures (HTTP `400`, `408`, `409`, `423`, `429`, `5xx`, and network/timeout errors) up to 3 retries with jittered exponential backoff before recording an error.

### Performance
- **Compiled Rule Evaluation & Diff-Only Persistence**:
  - Precompiled active rules into immutable `CompiledRule` objects (`compile_rules`) once per batch across `MetadataRuleService.preview_rules`, `apply_all_rules`, and `SyncService`, eliminated redundant upstream JSON parsing, avoided unnecessary SQLite writes and taxonomy rebuilds when no book or series rows changed, consolidated duplicate `pick_higher_content_rating` and `_extract_library_id` helpers, and deduplicated startup taxonomy backfills.

---

## [1.14.2] - 2026-12-13

### Added
- **Automatic Removal of Author Names from Tags**:
  - Added dynamic author match types (`matches_book_authors` and `matches_any_author`) to `MetadataRuleService` (`app/services/metadata_rules.py`) and `SyncService`, matching case-insensitively across whitespace, `"Last, First"` ↔ `"First Last"` ordering, and common prefixes (`author:`, `artist:`, `writer:`, `creator:`, `by:`).
  - Added **Matches Book's Authors**, **Matches Any Catalog Author**, and a one-click **Strip Author Tags** action to `/metadata` (`app/templates/metadata.html`, `app/static/metadata.js`).
- **Grimmory Content Rating Mapping**:
  - Extended `set_age_rating` metadata rules, DB schema (`metadata_rules.content_rating` migration), `MetadataRuleService`, `SyncService` series aggregation, and `/metadata` Admin UI so rules can map **Content Rating** (`EVERYONE`, `TEEN`, `MATURE`, `ADULT`, `EXPLICIT`) alongside or independently of numeric **Age Rating** (`0+`) with `max` / `overwrite` modes, preview diffs, and Grimmory `contentRating` writeback (`clearFlags` supported).
- **Publisher Field Support in Taxonomy & Metadata Rules**:
  - Added `publishers` and `book_publishers` normalized taxonomy tables (with automatic `publishers_table_backfilled_v1` backfill migration), Publisher KPI summary card, and **Publishers** tab in the `/metadata` Taxonomy Browser (`GET /admin/api/metadata/taxonomy?kind=publisher`).
  - Added `publisher` as a source and target field in `MetadataRuleService` (`alias`, `remove`, `copy_to`, `move_to`, `set_age_rating`), series `publisher` re-aggregation, Preview diffs, and Grimmory `metadata.publisher` writeback (`clearFlags.publisher` supported).
- **Scheduled Metadata Rule Execution Interval**:
  - Added `metadata_rules_interval_minutes` (`0` = disabled) configuration setting (`app/config.py`), a `MetadataRuleService.start_background_loop()` scheduler started in FastAPI lifespan (`app/main.py`), and live schedule controls on `/metadata` and `/settings`.

### Fixed
- **Metadata Rules Table Layout & Button Wrapping**:
  - Fixed `.chip-pill` border radius, whitespace wrapping, and table cell padding in `app/static/style.css` and `app/static/metadata.js` so multi-word badges (such as `Remove Lines` and `description · exact (ci)`) render cleanly instead of forming tall ovals, and kept the `↑` `↓` `Edit` `Del` row controls aligned on a single line.

---

## [1.14.1] - 2026-12-13

### Fixed
- **Grimmory `categories` → Komga `genres` Mapping & Writeback**:
  - Updated `extract_genres`, `extract_tags`, `Database.get_all_genres`, and `Database.get_books_list` so Grimmory's `metadata.categories` field maps to `genres` (and is no longer misclassified under `tags`), with a `taxonomy_tables_backfilled_v2` startup migration to rebuild `genres`, `tags`, and series metadata on existing databases.
  - Updated Grimmory metadata writeback (`build_grimmory_writeback_payload` and `merge_writeback_into_upstream`) to write genre updates back to `categories` and include `ageRating` (with matching `clearFlags`).

---

## [1.14.0] - 2026-12-13

### Added
- **Taxonomy Tables, Metadata Rules Engine & Optional Grimmory Writeback**:
  - Added normalized SQLite taxonomy summary and book-link tables (`tags`, `genres`, `moods`, `book_authors`, `book_tags`, `book_genres`, `book_moods`), `metadata_rules` storage, `upstream_raw_json` snapshots for non-destructive local re-application, and `age_rating` columns on `books` and `series` with automatic startup backfill.
  - Added `MetadataRuleService` (`app/services/metadata_rules.py`) supporting user-ordered rule evaluation (`alias`/`regex` with capture groups, `remove`, `copy_to`, `move_to`, `set_age_rating` with `max`/`overwrite` modes, line-by-line `description` removal/rewriting/age-rating matching, per-library scoping, and `stop_on_match`) integrated into `SyncService.sync_all_metadata`.
  - Added `METADATA_RULES_ENABLED` and `METADATA_RULES_WRITEBACK_ENABLED` settings (defaulting to proxy-side only) with optional Grimmory writeback via `GrimmoryClient.update_book_metadata` (`replaceMode=REPLACE_WHEN_PROVIDED` + `clearFlags`).
  - Wired `GET /api/v1/age-ratings`, `GET /api/v2/age-ratings`, and `ageRating` filtering on `/api/v1/series`, `/api/v1/series/list`, and alphabetical-group endpoints.
  - Added full Admin WebUI at `/metadata` (`/admin/metadata`) with a Taxonomy Browser (`Authors`, `Tags`, `Genres`, `Moods`), drag-and-drop / arrow rule reordering, dry-run diff preview, proxy-only vs. Grimmory writeback controls, and live progress tracking.

### Dependencies
- Merged open Dependabot PRs updating `fastapi` (`>=0.166.0`), `uvicorn` (`>=0.56.0`), `pydantic` (`>=2.14.4`), `pydantic-settings` (`>=2.16.4`), `httpx` (`>=0.29.0`), `pypdf` (`>=7.3.1`), `python-multipart` (`>=0.0.34`), `pytest-asyncio` (`>=1.5.0`), and `zensical` (`>=0.1.6`).

---

## [1.13.0] - 2026-11-15

### Added
- **Client & Reader API Parity**:
  - Added `GET /api/v1/books/{book_id}/pages/{page_number}/raw` for untranscoded original page streaming while still tracking read progress.
  - Added `GET /api/v1/books/{book_id}/readlists` for client book-detail compatibility.
  - Added `POST /api/v1/series/list/alphabetical-groups` sharing [`Database._build_series_where_clause`](file:///Users/jbudz/Documents/grimmory-proxy/app/database.py) with `POST /api/v1/series/list`.
  - Added referential metadata endpoints: `GET /api/v1/languages`, `GET /api/v2/languages`, `GET /api/v1/age-ratings`, `GET /api/v2/age-ratings`, `GET /api/v1/sharing-labels`, `GET /api/v2/sharing-labels`, and `GET /api/v2/series/release-years`.
- **Grimmory Reading Sessions**:
  - Added [`ReadingSessionTracker`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/reading_sessions.py) and `GrimmoryClient.create_reading_session` (`POST /api/v1/reading-sessions`) to aggregate page turns and progress updates into Grimmory reading sessions (flushing after 120s of inactivity, on book switch, on completion, and on shutdown).
- **Automatic Page Calculation for New Books**:
  - Updated [`SyncService.sync_all_metadata`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/sync.py) to automatically trigger `PageCalculator.start_calculation_job(missing_only=True)` whenever a sync cycle detects newly added books with missing/zero page counts (not just on initial empty-DB startup).
- **WebPub Manifests, EPUB Resources & Series Archive Downloads**:
  - Added `GET /api/v1/books/{book_id}/manifest/epub`, `GET /api/v1/books/{book_id}/manifest/pdf`, `GET /api/v1/books/{book_id}/positions`, and `GET /api/v1/books/{book_id}/resource/{resource}` for Readium WebPub EPUB/PDF readers.
  - Added `GET /api/v1/series/{series_id}/file` to stream a ZIP archive of all books in a series.
  - Regenerated [docs/openapi.json](file:///Users/jbudz/Documents/grimmory-proxy/docs/openapi.json) to reflect all newly added endpoints.
- **Series Status Computation & Filtering (`ONGOING` / `ENDED`)**:
  - Computed `status` on series during [`SyncService.sync_all_metadata`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/sync.py) (`ENDED` for standalone books and series where `books_count == seriesTotal`; `ONGOING` otherwise).
  - Added `series_status` extraction in [`extract_filter_params`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/filter_utils.py) (`seriesStatus` in `POST /api/v1/series/list` and `POST /api/v1/series/list/alphabetical-groups`, plus `status` in `GET /api/v1/series` and `GET /api/v1/series/alphabetical-groups`) and SQL filtering in [`Database._build_series_where_clause`](file:///Users/jbudz/Documents/grimmory-proxy/app/database.py).
- **Audiobook Filtering (`SYNC_INCLUDE_AUDIOBOOKS`)**:
  - Excluded audiobooks (`bookType == "AUDIOBOOK"` or `.m4b`/`.mp3`/`.m4a`/`.ogg`/`.flac`/`.aac`/`.opus` files) during [`SyncService.sync_all_metadata`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/sync.py) by default (`sync_include_audiobooks=False` in [`Settings`](file:///Users/jbudz/Documents/grimmory-proxy/app/config.py)), automatically marking any previously synced audiobooks as deleted and pruning empty series.

### Changed
- **Sync & Progress Code Cleanup**:
  - Extracted [`_derive_remote_read_state`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/user_sync.py) and fixed `_sync_grimmory_read_states` return typing (`-> int`) in [app/services/user_sync.py](file:///Users/jbudz/Documents/grimmory-proxy/app/services/user_sync.py).
  - Extracted [`_merge_ci_strings`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/sync.py) and [`_merge_series_metadata`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/sync.py), removed unused `author_names` tracking, and hoisted `release_memory` imports in [app/services/sync.py](file:///Users/jbudz/Documents/grimmory-proxy/app/services/sync.py).

### Fixed
- **Constructed Standalone Series Redirects**:
  - Updated [`redirect_series`](file:///Users/jbudz/Documents/grimmory-proxy/app/main.py) (`GET /series/{series_id}`) and [`KomgaMapper.to_series_dto`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/mapper.py) (`links`) so constructed oneshot/standalone series (single book without an explicit Grimmory `seriesName`) redirect to `/book/{bookId}` instead of a non-existent `/series/{seriesName}` page in Grimmory.
- **Komic & Reader Resume Location Preservation**:
  - Fixed `PageDto` serialization so `width`, `height`, `sizeBytes`, and `size` are always non-null (`int`/`str`), resolving Swift `Codable` decoding failures (`GET /api/v1/books/{book_id}/pages`) in KMReader and Komic.
  - Fixed `_resolve_book_page_count` and `_record_page_read_progress` so books with an unknown (`0` or `NULL`) page count are no longer defaulted to 1 page and prematurely marked `completed=True` on page 1 or mid-book, preventing Komic from jumping back to the start when reopening a book.
  - Synchronized `GET /api/v1/books/{book_id}/progression` (Readium R2 progression) with `read_progress` so readers querying `/progression` receive the latest reading location even when progress was recorded via `PATCH /api/v1/books/{book_id}/read-progress` or page streaming, or when `read_progress` is newer than a previously stored R2 progression.
  - Updated `ReadProgressDto.created` and `ReadProgressDto.lastModified` in `KomgaMapper.to_book_dto` and `GET /api/v1/books/{book_id}/read-progress` to reflect `read_date` rather than the book's file modification timestamp.
  - Protected `UserSyncService` from overwriting active local progress (`page > 1`) with `page = 1` when Grimmory reports `READING` without a specific page or `read_date`.
  - Fixed stale `user.token` 401 failures when marking books or series as unread/read via `X-API-Key` or cached sessions: upstream progress updates and resets for the configured sync user now use the auto-renewing sync token (`token=None`), and non-2xx responses from Grimmory `reset-progress` / `status` / `progress` endpoints are logged at `WARNING` level.
  - Fixed `GrimmoryClient.reset_read_progress` using invalid `type=ALL` (which caused HTTP 500 on Grimmory and allowed `UserSyncService` to re-import old progress); now uses `type=BOOKLORE` (and `type=KOREADER`) alongside `status=UNREAD`.
  - Updated `GrimmoryClient.create_reading_session` to include `bookType`, `startProgress`, `endProgress`, and `progressDelta` so `POST /api/v1/reading-sessions` satisfies Grimmory's schema constraints.
- **Series List Sorting (`POST /api/v1/series/list` & `GET /api/v1/series`)**:
  - Added support in `Database.get_series_list` for `booksMetadata.releaseDate` / `releaseDate`, `readDate` / `readProgress.readDate` (scoped to `user_id`), and `random` (`RANDOM()`) sorting instead of falling back to `sort_title`, with `NULLS LAST` ordering for undated/unread series.
  - Added an indexed `series.release_date` column (with startup backfill) and replaced correlated `readDate` subqueries with a single aggregated `LEFT JOIN` for fast sorting on large libraries.

### Performance
- **User Progress Sync Optimization**:
  - Updated [`UserSyncService._sync_grimmory_read_states`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/user_sync.py) to fetch `GET /api/v1/books` once for unrestricted users (falling back to concurrent per-library fetches only when needed or for library-restricted users) and retain only read-progress fields in memory via [`_slim_book_progress`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/user_sync.py).
- **Catalog Sync Peak RAM & Concurrency**:
  - Updated [`SyncService.sync_all_metadata`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/sync.py) to fetch libraries concurrently (semaphore of 4), skip redundant `get_all_books()` calls when libraries succeed, and eagerly clear intermediate `all_books_map`, `books_raw`, and `series_dict` buffers.
- **Thumbnail & Memory Cache Overhead**:
  - Updated [`DiskThumbnailCache`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/cache.py) to cache the resolved base directory path instead of calling `os.path.realpath()` 3 times per hit, and added `max_items` + expired-key eviction to [`MemoryCache`](file:///Users/jbudz/Documents/grimmory-proxy/app/services/cache.py).
- **Database Indexes & Query Deduplication**:
  - Added composite SQLite indexes (`idx_books_deleted_series`, `idx_books_deleted_library`, `idx_books_released`, `idx_series_library_sort`, `idx_series_created`, `idx_series_last_modified`, `idx_read_progress_user_date`) in [app/database.py](app/database.py).
  - Extracted shared `_SERIES_PROGRESS_COLS` projection, unified `unpaged` vs paged query execution in `get_series_list` and `get_books_list`, and skipped redundant `SELECT COUNT(*)` queries when `unpaged=True`.

### Dependencies
- Merged open Dependabot PRs updating `fastapi` (`>=0.162.4`), `pydantic` (`>=2.14.3`), `pypdf` (`>=7.0.1`), and `zensical` (`>=0.1.1`).

---

## [1.12.2] - 2026-11-02

### Fixed
- **Client Settings Payload Type Coercion**: Enabled flexible scalar and JSON object coercion in `ClientSettingUserUpdateDto`, `ClientSettingGlobalUpdateDto`, and `ClientSettingDto` (handling numeric values like theme indexes, booleans, nulls, and nested dicts), resolving HTTP 422 Unprocessable Entity errors and connection flickering in clients like MangaBox.

---

## [1.12.1] - 2026-11-02

### Added
- **Dependabot Documentation Tracking**: Created `docs/requirements.txt` and configured `.github/dependabot.yml` to automatically monitor and update Zensical and documentation dependencies.
- **Interactive OpenAPI Reference & Static Export**: Added `docs/openapi.json` (exporting all 129+ Komga and Admin WebUI endpoints), `docs/scalar.html` (interactive search and exploration via Scalar API Reference), and `docs/api-reference.md` integrated directly into the Zensical documentation site.
- **Full-Stack Deployment & Reverse Proxy Guide**: Added `docs/deployment.md` and `docker-compose.stack.example.yml` detailing production multi-container setup with Grimmory, alongside ready-to-use Caddy, Nginx (with streaming buffer optimizations), and Traefik reverse proxy configurations.
- **Reader Client Setup Documentation**: Added comprehensive setup guides in `docs/clients.md` covering Mihon/Tachiyomi, Panels (iOS), Komic (Android/Flutter), Paperback, and Kuro Reader with connection troubleshooting and feature compatibility matrix.
- **Automated GitHub Release Publishing**: Added step in `.github/workflows/ci.yml` to automatically create or update GitHub Releases with notes extracted from `CHANGELOG.md` whenever a release build workflow finishes.

### Fixed
- **Komga LibraryDto ScanInterval Enum Parity**: Fixed default and returned `scanInterval` in `LibraryDto` from `EVERY_6_HOURS` to `EVERY_6H`, conforming strictly to the Komga OpenAPI specification and preventing `JsonConvertException` enum deserialization failures in clients using `snd.komga.client.library.ScanInterval` (such as Komf and Komelia).
- **FastAPI Duplicate Operation IDs**: Explicitly defined distinct `operation_id` values and dedicated handlers for dual-method GET/POST endpoints (`/api/logout`, `/api/v1/books/ondeck`, `/api/v1/books/latest`, `/api/v1/books/released`), resolving duplicate OpenAPI operation warnings.

### Dependencies
- Bumped `pydantic` from `>=2.14.1` to `>=2.14.2` addressing security advisories GHSA-qpmf-fgh3-ff25 and GHSA-3r8g-cqwr-jr29.
- Bumped `actions/upload-pages-artifact` from `4` to `5` in `.github/workflows/docs.yml`.
- Bumped `actions/deploy-pages` from `4` to `5` in `.github/workflows/docs.yml`.

---

## [1.12] - 2026-11-02

### Added
- **Single-Book Page Calculation & Read Progress Sync Controls**:
  - Added option to trigger page calculation for a specific book on-demand (`POST /admin/api/books/{book_id}/calculate-pages` and `POST /admin/api/calculate-pages` with `book_id`).
  - Added option to push local reading progress for an individual book directly to Grimmory (`POST /admin/api/books/{book_id}/progress/push`).
  - Added option to pull upstream reading progress from Grimmory for an individual book (`POST /admin/api/books/{book_id}/progress/pull`).
- **Page Calculation Error Tracking & Book File Validation**:
  - **Persistent Problematic Files Table (`page_calc_errors`)**:
    - Automatically records calculation and inspection failures (e.g., corrupt CBZ/EPUB archives, unreadable PDFs, zero-byte downloads, or timeouts) with book ID, title, series name, library ID, format, exact file path on disk, and specific error reason.
    - Prevents false-positive page counts (no longer defaults corrupted archives or zero-byte files to 1 page).
    - Automatically deletes resolved error records when a book is successfully recalculated and enriched.
  - **WebUI Problematic Book Files Inspection Panel (`/stats`)**:
    - Added dedicated "Problematic Files & Calculation Errors" panel in the Statistics & Page Engine page with instant issue badges.
    - Displays detailed table including direct link to book, series name, format, disk file path in `<code>` block, failure reason, and occurrence timestamp.
    - Added "Retry Failed Files" action to run targeted page calculation exclusively on books with recorded errors (`POST /admin/api/calculate-pages` with `retry_failed_only: true`).
    - Added "Clear Error History" action (`POST /admin/api/page-calc/errors/clear`) to reset error history.
  - **Live Page Calculation Streaming Logs (`/logs`)**:
    - Added dedicated "Page Calculation & Errors" tab in the live logs viewer, backed by an in-memory ring buffer capped at 200 lines.
    - Streams inspection events, calculation successes, timeouts, and highlighted error messages in real time.
    - Exposed programmatic endpoints `GET /admin/api/page-calc/errors` and `POST /admin/api/logs/clear` for page calculation logs.
- **Full WebUI Rework & Modular Page Architecture**:
  - **Clean Status & Book Query Explorer Dashboard (`/admin`, `/dashboard`)**:
    - Redesigned the primary landing dashboard to focus on overall health/sync status and an interactive book search explorer.
    - Added instant, debounced book querying by title, series, or ID (`GET /admin/api/books/search`) with library filtering, cover previews, and direct read links.
  - **Dedicated Statistics & Page Engine Page (`/stats`)**:
    - Moved overall KPI cards, format distribution breakdown, storage analytics, and page calculation triggers to a dedicated `/stats` interface.
  - **Dedicated Connected Users Page (`/users`)**:
    - Relocated connected reader clients and user read tracking management to a dedicated `/users` page.
  - **Dedicated Live Logs Viewer (`/logs`)**:
    - Created dedicated `/logs` stream viewer with tabbed categories: Proxy Application Logs, Catalog Metadata Sync Logs, and User Read Sync Logs.
    - Capped log streams to the last 200 lines via ring buffer memory management (`RingBufferLogHandler`), preventing memory bloat.
    - Added instant tab switching, auto-scroll toggle, auto-polling, and one-click log clearing (`POST /admin/api/logs/clear`).
- **Persistent Configuration File (`config.json`) with WebUI Settings Management**:
  - **First Startup Initialization**: On first launch, the proxy automatically generates a persistent `config.json` populated from environment variables and defaults.
  - **File Precedence**: On all subsequent startups, `config.json` takes precedence over environment variables, allowing persistent in-app configuration.
  - **New WebUI Settings Menu (`/settings`)**:
    - Added dedicated `/settings` page in the admin interface accessible from the header navigation.
    - Categorized configuration controls for Grimmory upstream connection, sync intervals, reader image compression, and storage.
    - Live raw JSON viewer and editor for `config.json` with syntax validation.
    - Exposed `GET /admin/api/settings` and `POST /admin/api/settings` for programmatic configuration management.
    - Dynamic runtime updates for sync loops, Grimmory URL, and reader caches without restarting the container.
- **On-The-Fly Reader Image Compression & Optimization**:
  - Added async `ImageCompressor` service utilizing Pillow with non-blocking execution via `asyncio.to_thread`.
  - Transcodes large comic/book page images to WebP or JPEG on demand, reducing transfer bandwidth and page loading latency for reader clients (Komic, Panels, Mihon, Tachiyomi, Kuro Reader).
  - **Zero SSD Writes (In-Memory LRU Cache)**:
    - Implemented `MemoryPageCache` (default `IMAGE_CACHE_TYPE="memory"`, max 150 pages) caching recently accessed compressed pages strictly in RAM.
    - Page flips and back-and-forth reading hit RAM cache (<1ms) without inflicting write wear on SSD storage.
  - **Smart Image Guard & Dimension Downscaling**:
    - Optional `IMAGE_COMPRESSION_MAX_DIMENSION` (default 1920px) preserving aspect ratio using high-quality Lanczos resampling.
    - `IMAGE_COMPRESSION_MIN_SIZE_KB` threshold (default 400KB) bypassing pages that are already lightweight to conserve CPU.
    - Guard against negative compression (serves original if re-encoding yields larger file size).
    - Robust color mode handling (CMYK conversion to RGB, alpha channel flattened against white background for JPEG).
  - **Full Komga Protocol Parity**:
    - Supports client-driven conversion via `GET /api/v1/books/{id}/pages/{pageNumber}?convert=webp` (or `jpeg`, `png`) regardless of whether global compression is enabled.
  - **Admin WebUI Dashboard Controls**:
    - Added Reader Compression status and In-Memory Page Cache metrics to the admin dashboard.
    - Added `POST /admin/api/image-compression` to toggle compression and update quality/format at runtime.
    - Added `POST /admin/api/image-compression/clear-cache` to immediately flush the in-memory page cache.
    - Hooked cache eviction into `release_memory()` to free RAM during storage optimization.

### Changed
- **Repository Documentation Restructure**:
  - Streamlined root README.md into a focused overview and quickstart guide.
  - Extracted exhaustive documentation into dedicated files under docs/: docs/configuration.md (environment variables and tuning), docs/endpoints.md (Komga, Admin WebUI, and browser redirect routes), and docs/development.md (architecture, page calculation engine, testing, and CI/CD workflows).
- **Book Query Explorer Streamlining**:
  - Removed redundant "Read" button from book cards in the WebUI Book Query Explorer.
  - Completely removed user reading progress badges (`Read`, `p. X`, `Unread`) from the admin dashboard to keep the interface focused strictly on catalog management and administrative operations.
- **Refactored Read Progress & KOReader Synchronization**:
  - Consolidated `GrimmoryReadProgressRequest` payload construction (`build_grimmory_progress_request`) and asynchronous KOReader progress forwarding (`schedule_koreader_progress_sync`) in `app/services/koreader_utils.py`, eliminating duplicated synchronization logic across `komga_progress.py`, `komga_books.py`, and `koreader.py`.
  - Extracted shared `_resolve_series_or_404` and `_clear_book_progress` helpers in `app/routers/komga_progress.py`.
  - Unified `KNOWN_AUTHOR_ROLES` constant definition in `app/services/filter_utils.py` and reused `parse_raw_json` across services.

### Fixed
- **Dashboard Action Buttons (`Sync Catalog` & `Refresh All`)**: Fixed missing JavaScript handler bindings (`triggerMetadataSync` and `triggerPurgeAndRefresh`) in `app/static/app.js` that prevented the top status bar buttons on `/admin` from triggering metadata synchronization or catalog purge-and-refresh.
- **Live Runtime Settings Propagation (`POST /admin/api/settings`)**:
  - Added `GrimmoryClient.update_base_url()` so updating `grimmory_url` at runtime also updates the underlying `httpx.AsyncClient.base_url` and invalidates `_sync_token` and `_sync_token_expires_at`.
  - Updated `SyncService.start_background_loop` and `UserSyncService.start_background_loop` to evaluate `sync_interval_minutes` and `user_sync_interval_minutes` dynamically on each iteration instead of exiting permanently when initialized to `0`.
  - Propagated live updates for `cache_ttl`, `thumbnails_dir`, `image_cache_memory_max_items`, `image_cache_disk_dir`, Jinja2 template globals, and root logger level when saving settings.
- **Book Explorer Search by Series Name & Book ID**: Fixed `Database.get_books_list` search filtering to match series name (`s.name LIKE ?`) and exact numeric book ID (`b.id = ?`) in addition to book title, and fixed `file_size_kb` field mapping in `GET /admin/api/books/search`.
- **Series Metadata Backfill Author Upsert**: Fixed `ON CONFLICT(library_id, name, role)` target in `Database.connect()` series metadata backfill migration to match the composite primary key of the `authors` table.
- **Test Suite HTTPX Cookie Deprecation Warnings**: Updated `AsyncClient` instantiations in test suites to pass `cookies` at client initialization rather than per-request, eliminating all `DeprecationWarning` emissions.

### Dependencies
- Bumped `fastapi` from `>=0.158.1` to `>=0.162.0`.
- Bumped `pydantic-settings` from `>=2.16.1` to `>=2.16.2`.
- Bumped `pypdf` from `>=6.21.2` to `>=6.21.4`.
- Bumped `pytest` from `>=9.1.1` to `>=9.2.0`.
- Bumped `pytest-asyncio` from `>=1.4.0` to `>=1.4.1`.

---

## [1.11] - 2026-10-27

### Fixed & Performance
- **Infinite Loading on Author Page in Komic & Mobile Readers**:
  - **Decoupled Correlated Series Author Subquery**: Replaced correlated subquery (`AND b.library_id = series.library_id`) in `Database.get_series_list` with an uncorrelated subquery leveraging bound library ID parameters (`b.library_id IN (...)`). This eliminates nested full-table book scans for every series in large libraries.
  - **Short-Circuit String Guard on Author Metadata**: Added `raw_json LIKE ?` substring pre-filtering before running `json_each` in `_build_book_author_clause` and `get_series_list`. Books and series without the author name now skip JSON parsing entirely, reducing query evaluation time from tens of seconds to single-digit milliseconds.
  - **Library-Scoped Indexed Authors Fast Path**:
    - Migrated `authors` table schema to composite primary key `(library_id, name, role)` with indices `idx_authors_lib_name` and `idx_authors_name`.
    - Added automated startup schema migration and backfill from existing books.
    - Updated `Database.get_authors_list` and `Database.get_author_names_list` to utilize the indexed `authors` table even when filtering by `library_id`, eliminating expensive `WITH extracted_authors` CTE scans across all books.
    - Updated `upsert_books_batch` to populate `(library_id, name, role)` for all synced books.
  - **Role Filtering Support in v1 Author Endpoints**: Added `role` query parameter support in `/api/v1/authors` and `/api/v1/authors/names`.
  - **Restricted Library Boundary Check**: Added boundary check in `komga_series.py` (`get_series_books`) when a restricted user has no access to the requested library.
- **Database Startup Migration on Existing Volumes**: Fixed an issue where `SCHEMA_SQL` attempted to create index `idx_authors_lib_name ON authors(library_id, name)` before the automated table migration could add the column on existing pre-v1.11 databases, causing `sqlite3.OperationalError: no such column: library_id`. Deferred index creation to the automated schema migration runner.

### Dependencies
- Bumped `fastapi` from `>=0.143.1` to `>=0.158.1`.
- Bumped `pydantic-settings` from `>=2.16.0` to `>=2.16.1`.
- Bumped `pillow` from `>=12.3.0` to `>=13.0.0`.
- Bumped `pypdf` from `>=6.20.1` to `>=6.21.2`.

---

## [1.10] - 2026-10-23

### Added
- **KOReader Sync Integration**:
  - Implemented KOReader sync endpoints (`/koreader/users/auth`, `/api/koreader/users/auth`, `/koreader/syncs/progress`, `/api/koreader/syncs/progress/{book_hash}`).
  - Added partial MD5 hash calculation (`compute_koreader_hash`) sampling 1024-byte chunks across 12 seek positions per KOReader standard, supporting both file paths and binary streams.
  - Added `koreader_hash` column and index on `books` with automated database schema migration.
  - Bi-directional sync: Komga client read progress updates (`PATCH /api/v1/books/{id}/read-progress`, `/progression`, and streaming pages) now synchronize downstream to Grimmory's `/api/koreader/syncs/progress` endpoint.
- **Admin Purge & Refresh from Grimmory**:
  - Replaced the "Optimize Storage & RAM" button in the Admin WebUI dashboard with a "Purge & Refresh from Grimmory" action.
  - Added `POST /admin/api/purge-and-refresh` endpoint to clear cached catalog data, authors, and read progress (including the sync user) and trigger an immediate fresh synchronization from Grimmory.
  - Allowed self-purge for active admin sessions (`POST /admin/api/users/{id}/purge`) to purge personal read progress without invalidating the active session or returning HTTP 400.

### Fixed
- **Database Startup Migration Crash on Existing Volumes**: Fixed an issue where `SCHEMA_SQL` attempted to create an index on `books(koreader_hash)` before the table migration could add the column on existing v1.9 databases, causing `sqlite3.OperationalError: no such column: koreader_hash`. Moved index creation to the automated schema migration runner.
- **Total Synced Records Counter Accumulation**: Fixed an issue in `UserSyncService` where `total_synced_records` continuously accumulated counts across background intervals instead of querying the actual distinct count of read progress records in SQLite, which caused inflated values (e.g. 352,010).
- **Library Isolation for Author Pages in Komic & Mobile Readers**:
  - Enforced strict library filtering in `komga_books.py` (`effective_libs` retained even when `canonical_series_ids` is present) and `komga_series.py` (`get_series_books`).
  - Added library query parameter support in `/api/v1/authors` and `/api/v1/authors/names`.
  - Scoped series author subqueries in `Database.get_series_list` to require `b.library_id = series.library_id`, ensuring author pages in Komic strictly show books and series belonging to the currently selected library.

---

## [1.9] - 2026-10-20

### Added
- **Cleanup Packages CI Workflow**: Automated maintenance workflow (`.github/workflows/cleanup-packages.yml`) to clean up untagged or stale container images from GitHub Container Registry (GHCR).

### Changed & Refactored
- **Documentation Overhaul**: Updated `README.md` with comprehensive coverage of Komga v1/v2 endpoints, virtual favorites collections, book adjacency, SQLite memory & WAL configuration options, local development guide, and CI package cleanup workflows.
- **Client Auth Retry & Shelf Book Extraction**: Centralized JWT renewal and error-handling logic in `GrimmoryClient._request_with_token_retry`, and extracted shelf book processing into `get_shelf_books`.
- **Router Deduplication**: Deduplicated filter condition parsing (`extract_filter_conditions`), progress page resolution, and status queries across `komga_books`, `komga_series`, `komga_authors`, `komga_metadata`, `komga_collections`, and `komga_progress`.
- **Mapper & Sync Helper Deduplication**: Streamlined helper methods between catalog synchronization, reading progress synchronization, and Komga DTO transformation.

### Performance
- **Database Query & Indexing Optimization**:
  - Added composite indexes on `read_progress (user_id, last_modified)` and `books (library_id, series_id)`.
  - Centralized SQLite write retry wrappers and deduplicated transactional write blocks in `Database.write_db`.
  - Implemented batch queries for book progress and metadata lookups.
- **Page Calculation**: Optimized queue processing and thumbnail existence checks to reduce disk I/O overhead.

---

## [1.8] - 2026-10-19

### Added
- **Memory Management & Reclamation Service**: Introduced `MemoryService` to explicitly invoke Python garbage collection and release fragmented heap memory back to the OS.
- **Proactive SQLite WAL Checkpointing**: Automated periodic and post-sync SQLite WAL truncate checkpoints (`PRAGMA wal_checkpoint(TRUNCATE)`) to prevent unbounded `-wal` file growth and high memory mapping footprints.
- **Admin WebUI Memory Metrics**: Added live process RSS memory stats and an on-demand memory reclamation action in the Admin WebUI dashboard.

### Dependencies
- Updated `fastapi` from `>=0.142.3` to `>=0.143.1`.
- Updated `pydantic` from `>=2.13.5` to `>=2.14.1`.
- Updated `pydantic-settings` from `>=2.5.2` to `>=2.16.0`.
- Updated `pypdf` from `>=6.19.0` to `>=6.20.1`.

---

## [1.7] - 2026-10-14

### Added
- **Conditional Standalone Series Author Disambiguation**: Appends ` - {author}` to standalone series titles *only* when two or more standalone books in the library share an identical title by different authors. Preserves clean, uncluttered series titles when no collision exists.
- **Series Collision Test Suite**: Added comprehensive unit test coverage (`tests/test_series_collision.py`) verifying single vs duplicate standalone series title behaviors.

---

## [1.6] - 2026-10-14

### Fixed
- **User Read Isolation & Sync Token Leak**: Fixed an issue where reader progress sync could fall back to the global sync user credentials, ensuring reading stats and tokens remain strictly scoped to individual authenticated users.
- **Typing Import**: Fixed missing `Set` import from `typing` in `app/database.py`.

---

## [1.5] - 2026-10-12

### Added
- **Grimmory Favorites Collection Emulation**: Emulates Grimmory's native "Favorites" shelf as a user-gated virtual collection in Komga (`/api/v1/collections`, `/api/v1/collections/{id}`, `/api/v1/collections/{id}/series`, `/api/v1/collections/{id}/books`).
- **Dynamic User-Specific Collections**: Restricted favorite collections and their contents to the requesting user session so users only see their own favorite titles.

---

## [1.4] - 2026-10-12

### Fixed
- **Database Write Serialization**: Enforced in-memory write serialization (`write_lock`) in `Database.write_db` to completely eradicate SQLite `database is locked` concurrency conflicts between background catalog sync, page calculation, and reading updates.
- **Author Query Performance**: Fast-path author queries directly against the indexed `authors` table in SQLite, eliminating expensive JSON CTE scans across 30,000+ book records on `/api/v1/authors`.
- **Standalone Series Disambiguation**: Initial implementation of author-based disambiguation for standalone books lacking upstream series names.

---

## [1.3] - 2026-10-12

### Added
- **Responsive Page Calculation Cancellation**: Added `PageCalculator.request_stop()` to immediately cancel in-flight worker tasks, reset calculation flags, and transition database job status to `stopped`.
- **Stale Job Lock Recovery**: Added `Database.cleanup_stale_page_calc_jobs()` on application startup to mark orphaned or interrupted jobs as `stopped`.

### Fixed
- **Network Timeouts on Page Calculation**: Added strict 60s timeouts for book downloads and 30s timeouts for upstream Grimmory metadata updates to prevent worker pool starvation.
- **WebUI Progress Feedback**: Real-time reactive updates and cancel action handling in the Admin WebUI calculation dashboard.

---

## [1.2] - 2026-10-12

### Added
- **Structured Author Condition Queries**: Added support for Komga v1.12+ structured author condition objects (`{"author": {"value": {"name": "...", "role": "..."}, "operator": "is"}}`) in POST search/filter requests.
- **Role-Aware Author Filtering**: Supported comma-delimited author strings with role filters (e.g. `?author=Name,role`).

### Performance
- **Uncorrelated Subquery Optimization**: Rewrote author series queries to use `series.id IN (SELECT b.series_id FROM books b WHERE ...)` to avoid expensive nested table-scan freezes on large catalogs.

---

## [1.1] - 2026-10-12

### Fixed
- **WebUI Reactivity & Status Feedback**: Updated page calculation status card to report `UP TO DATE` with an informational banner when 0 books need calculation, avoiding modal blocking and silent failures.
- **Static Asset Cache-Busting**: Added `?v={{ app_version }}` query parameters to static asset links and enforced `Cache-Control: no-cache` headers on static routes to prevent browsers from serving stale CSS and JS.
- **Missing Pages Query**: Refined SQLite query to inspect both `(page_count IS NULL OR page_count <= 0)` and `NOT EXISTS (SELECT 1 FROM book_pages WHERE book_id = books.id)` to leverage primary key index probing.

---

## [1.0] - 2026-10-12

### Added
- **Komga Metadata Discovery Endpoints**:
  - Implemented `/api/v1/authors` with role and search filtering.
  - Implemented `/api/v1/publishers` and `/api/v2/publishers`.
  - Implemented `/api/v1/genres`.
  - Implemented `/api/v1/tags` (book and series tags).
- **Metadata Aggregation**: Aggregated book-level authors, publishers, genres, and tags into series metadata during catalog sync and startup database migrations.
- **Series & Book Metadata Filtering**: Integrated multi-tag, genre, publisher, and author filters into GET and POST `/api/v1/series` and `/api/v1/books` endpoints.

### Fixed
- **Automatic Token Renewal**: Enhanced `GrimmoryClient` to intercept HTTP 401/403 responses and automatically renew the 2-hour JWT token across all client methods before failing.

---

## [0.9] - 2026-10-11

### Fixed
- **Admin Login & Dashboard 504 Gateway Timeouts**: Made admin verification and dashboard metric computations non-blocking and resilient against slow upstream network responses.

---

## [0.8] - 2026-10-11

### Security
- **CodeQL Scanning Fixes**: Resolved all security warnings flagged by GitHub CodeQL static analysis.
- **Path Traversal Protection**: Sanitized thumbnail and image cache file access to prevent directory traversal exploits.
- **Open Redirect Hardening**: Validated and constrained URL redirect targets in Grimmory frontend mapping routes.
- **Session & CORS Hardening**: Tightened admin session cookie flags (`HttpOnly`, `SameSite=Lax`) and restricted credentialed CORS origins.

---

## [0.7] - 2026-10-10

### Added
- **Dual Read Progress & Badge Synchronization**: Synchronizes both reading badges (`READ`, `READING`, `UNREAD`) via `POST /api/v1/books/status` and page positions via `POST /api/v1/books/progress` to maintain consistency in Grimmory.
- **Stream-Based Read Tracking**: Asynchronously records reading positions when reader clients (e.g. Mihon, Panels) stream pages via `GET /api/v1/books/{id}/pages/{pageNumber}` without issuing explicit `PATCH` requests.
- **AI Agent Context Guide**: Added `AGENTS.md` specifying architecture, upstream API invariants, and workflows.

---

## [0.6] - 2026-10-10

### Fixed
- **WebUI Login Loop**: Fixed an infinite redirect/refresh loop on the Admin WebUI login page.

### Dependencies
- Updated `jinja2` to `>=3.1.6`.
- Updated `pytest` to `>=9.1.1`.
- Updated `python-multipart`.

---

## [0.5] - 2026-10-10

### Fixed
- **WebUI Authentication Prompt**: Stopped sending HTTP Basic Auth `WWW-Authenticate` challenge headers on Admin WebUI routes to prevent native browser login popups from masking the custom login UI.

### Dependencies & CI
- Updated `fastapi` (`>=0.142.3`), `uvicorn` (`>=0.54.0`), `pydantic` (`>=2.13.5`), `aiosqlite` (`>=0.22.1`), `pypdf` (`>=6.19.0`), `pillow` (`>=12.3.0`), `httpx` (`>=0.28.1`), and `pytest-asyncio` (`>=1.4.0`).
- Upgraded GitHub Actions workflows to `actions/checkout@v7`, `actions/setup-python@v7`, `docker/build-push-action@v7`, and `docker/metadata-action@v6`.

---

## [0.4] - 2026-10-10

### Added
- **Connected Users & Reader Management**: Added connected user tracking to the Admin WebUI with library access lists, active reading progress counts, online badges, and user cache purge controls.

### Security
- **Non-Root Docker Container**: Updated `Dockerfile` to create and run as an unprivileged `appuser`.
- **Credential Hashing & Brute-Force Throttling**: Hashed cached user credentials with PBKDF2/SHA256, implemented login rate-limiting, and bounded in-memory session caches.

### Fixed
- **Database Locking in SQLite**: Configured SQLite WAL mode (`PRAGMA journal_mode=WAL`), set `busy_timeout = 60000`, and added transactional chunking with retry logic.
- **Version Display**: Injected `VERSION` into the Docker build via `APP_VERSION` build argument to fix version rendering in the Admin WebUI.

---

## [0.3] - 2026-10-10

### Added
- **Book Adjacency Endpoints**: Implemented `/api/v1/books/{id}/previous` and `/api/v1/books/{id}/next` to enable seamless chapter-to-chapter transitions in reader clients.
- **Automatic Read Completion**: Automatically transitions book reading status to completed when a user reaches the last page of a book.

---

## [0.2] - 2026-10-10

### Added
- **Grimmory Frontend URL Scheme Redirects**: Browser requests to proxy routes (`/series/{id}`, `/book/{id}`, `/library/{id}`, `/book/{id}/read`, `/shelf/{id}`, `/author/{id}`) automatically redirect to Grimmory's Angular web UI.
- **Grimmory-Themed WebUI Redesign**: Complete redesign of Admin WebUI matching Grimmory branding, obsidian dark palette, and typography.
- **Series Read Progress Endpoints**: Implemented `/api/v1/series/{id}/read-progress`.
- **Multi-Column Sorting**: Supported Spring Data multi-column sorting (e.g. `readProgress.readDate,desc`, `metadata.numberSort,asc`).
- **Unreleased Book Filtering**: Excluded future/unreleased books from Komga new releases queries.

---

## [0.1] - 2026-10-07

### Added
- **Komga v1.12.0 API Emulation**: Full emulation of the Komga API specification for Grimmory servers:
  - Authentication (HTTP Basic Auth, session cookies, `X-API-Key` headers, `/api/v1/users/me`).
  - Libraries (`/api/v1/libraries`), Series (`/api/v1/series`), and Books (`/api/v1/books`).
  - Media streaming for CBZ, CBR, CBX, PDF, and EPUB formats.
  - Readium WebPub manifests (`/progression`) and KMreader compatibility.
  - Server-Sent Events (SSE) notification stream.
- **Page Calculation Engine**:
  - Novels (EPUB/MOBI/AZW/FB2): Calibre ADE heuristic (1,024 uncompressed characters per page).
  - Comics & Manga (CBZ/CBR/CBX): 1:1 image page counting.
  - PDF: Native page count extraction via `pypdf`.
  - Upstream Grimmory metadata write-back with `replaceMode=REPLACE_WHEN_PROVIDED`.
- **Database & Architecture**:
  - Asynchronous SQLite architecture via `aiosqlite`.
  - Grimmory HTTP client with JWT authentication and auto-token management.
  - Background catalog synchronization worker for libraries, series, and books.
  - Background user read progress synchronization worker.
  - Multi-user isolation guaranteeing private read tracking and user profiles.
- **Admin Management WebUI**:
  - Admin dashboard at `/admin` for catalog statistics and cache inspection.
  - Manual triggers for catalog sync, page calculation, and cache purging.
- **Containerization & CI**:
  - Docker container packaging and multi-platform publishing (`amd64`, `arm64`).
  - Comprehensive unit and integration test suite with pytest.

---

[Unreleased]: https://github.com/Saetron/grimmory-proxy/compare/v1.15.0...HEAD
[1.15.0]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.15.0
[1.14.13]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.13
[1.14.12]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.12
[1.14.11]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.11
[1.14.10]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.10
[1.14.9]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.9
[1.14.8]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.8
[1.14.7]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.7
[1.14.6]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.6
[1.14.5]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.5
[1.14.4]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.4
[1.14.3]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.3
[1.14.2]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.2
[1.14.1]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.1
[1.14.0]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.14.0
[1.13.0]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.13.0
[1.12.2]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.12.2
[1.12.1]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.12.1
[1.12]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.12
[1.11]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.11
[1.10]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.10
[1.9]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.9
[1.8]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.8
[1.7]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.7
[1.6]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.6
[1.5]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.5
[1.4]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.4
[1.3]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.3
[1.2]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.2
[1.1]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.1
[1.0]: https://github.com/Saetron/grimmory-proxy/releases/tag/v1.0
[0.9]: https://github.com/Saetron/grimmory-proxy/releases/tag/v0.9
[0.8]: https://github.com/Saetron/grimmory-proxy/releases/tag/v0.8
[0.7]: https://github.com/Saetron/grimmory-proxy/releases/tag/v0.7
[0.6]: https://github.com/Saetron/grimmory-proxy/releases/tag/v0.6
[0.5]: https://github.com/Saetron/grimmory-proxy/releases/tag/v0.5
[0.4]: https://github.com/Saetron/grimmory-proxy/releases/tag/v0.4
[0.3]: https://github.com/Saetron/grimmory-proxy/releases/tag/v0.3
[0.2]: https://github.com/Saetron/grimmory-proxy/releases/tag/v0.2
[0.1]: https://github.com/Saetron/grimmory-proxy/releases/tag/v0.1
