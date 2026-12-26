# AI Agent Context & Project Guide: grimmory-proxy

This document provides AI coding agents and LLM-assisted tools with essential context, architectural understanding, upstream API specifications, and operational workflows for maintaining and extending **grimmory-proxy**.

---

## 1. Project Mission & Core Purpose

`grimmory-proxy` is a specialized, high-performance bridge written in Python with FastAPI that translates between two book server ecosystems:
- **Upstream Server**: [Grimmory](https://grimmory.org/) (a modern e-book, comic, and audiobook server).
- **Client Protocol**: [Komga API v1.12.0](https://komga.org/) (the open standard supported by reader clients such as Mihon / Tachiyomi, Panels, Komic, Kuro Reader, Paperback, etc.).

Grimmory deprecated its native Komga endpoint. `grimmory-proxy` emulates the full Komga v1 API specification so third-party reader apps can connect to Grimmory transparently.

---

## 2. Upstream API Specifications & Documentation

When implementing, debugging, or verifying API behavior, refer to the following authoritative upstream specifications:

1. **Grimmory API Documentation**:
   - URL: [https://grimmory.org/api/](https://grimmory.org/api/)
   - Key Grimmory behaviors to keep in mind:
     - Authentication: JWT tokens via `POST /api/v1/auth/login`. Tokens expire after 2 hours.
     - Reading Position: `POST /api/v1/books/progress` with body payload containing `{"bookId": int, "progressValid": true, "cbxProgress": {"page": int, ...}, ...}`. Note that `progressValid: true` is strictly required.
     - Reading Status Flags: Grimmory manages reading badges (`READ`, `READING`, `UNREAD`) via a dedicated endpoint: `POST /api/v1/books/status` with `{"bookIds": [...], "status": "READ" | "READING" | "UNREAD"}`. Both position and status must be coordinated.
     - Book Metadata: `PUT /api/v1/books/{id}/metadata?replaceMode=REPLACE_WHEN_PROVIDED` to preserve existing tags and authors when writing back computed page counts.
     - Media Streaming: Format-specific routes (`/api/v1/media/book/{id}/cbx/pages/{page}`, `/api/v1/media/book/{id}/raw`, etc.).

2. **Komga OpenAPI Specification**:
   - URL: [https://raw.githubusercontent.com/gotson/komga/refs/heads/master/komga/docs/openapi.json](https://raw.githubusercontent.com/gotson/komga/refs/heads/master/komga/docs/openapi.json)
   - Key Komga expectations:
     - Auth: HTTP Basic Auth (`/api/v1/login`), session cookies, and `X-API-Key` headers.
     - Endpoints: `/api/v1/libraries`, `/api/v1/series`, `/api/v1/books`, `/api/v1/authors`, `/api/v1/collections`, `/api/v1/readlists`, `/api/v1/users/me`.
     - Sorting: Spring Data format (`sort=readProgress.readDate,desc`, `sort=metadata.numberSort,asc`, `sort=createdDate,desc`).
     - Pagination: Spring Data `Page<T>` structure (`content`, `pageable`, `totalElements`, `totalPages`, `size`, `number`, etc.).
     - Filtering: Supports both GET query parameters and Komga v1.12+ POST condition queries (`POST /api/v1/books/list`).
     - Reader Streaming: `GET /api/v1/books/{id}/pages/{pageNumber}` and Readium WebPub manifests (`/api/v1/books/{id}/progression`).

---

## 3. Architecture & Codebase Structure

```
grimmory-proxy/
├── .github/
│   └── workflows/
│       └── ci.yml              # Build, test, Docker publishing, and GitHub Release creation.
├── app/
│   ├── clients/
│   │   └── grimmory.py         # Async HTTP client interfacing with Grimmory REST endpoints.
│   │                           # Handles JWT auth, automatic token refresh, retries on 401/403,
│   │                           # and serialized/paced writes for MariaDB conflict protection.
│   ├── config.py               # Pydantic Settings (env vars + config.json persistence).
│   ├── database.py             # SQLite data access layer using aiosqlite (WAL mode).
│   │                           # Manages catalog, users, progress, rules, and mapping tables.
│   ├── main.py                 # FastAPI application lifecycle, startup tasks, and URL redirects.
│   ├── models/
│   │   ├── grimmory.py         # Pydantic schemas representing Grimmory responses and requests.
│   │   ├── internal.py         # Internal proxy models (UserSession, PageCalculationResult).
│   │   └── komga.py            # Pydantic schemas adhering to Komga OpenAPI DTOs.
│   ├── routers/
│   │   ├── admin_mapping.py    # Metadata mapping queue, preferences, and Web Link scan APIs.
│   │   ├── admin_metadata.py   # Metadata rules, taxonomy cleanup, and ISBN-10 clear APIs.
│   │   ├── admin_webui.py      # Admin dashboard (/admin), stats, settings, and backup APIs.
│   │   ├── komga_auth.py       # Komga auth emulation (/api/v1/login, /api/v1/users/me).
│   │   ├── komga_authors.py    # Komga authors endpoints.
│   │   ├── komga_books.py      # Komga books, pages, thumbnails, list/filter queries.
│   │   ├── komga_client_settings.py # Komga client setting sync endpoints.
│   │   ├── komga_collections.py# Shelves and collections mapping.
│   │   ├── komga_libraries.py  # Komga libraries endpoints.
│   │   ├── komga_metadata.py   # Komga metadata discovery endpoints (genres, tags, publishers).
│   │   ├── komga_progress.py   # Komga reading progress and Readium endpoints.
│   │   ├── komga_series.py     # Komga series endpoints.
│   │   └── koreader.py         # KOReader sync endpoint compatibility.
│   ├── services/
│   │   ├── auth.py             # Multi-user session caching and opaque cookie resolution.
│   │   ├── cache.py            # In-memory and disk TTL caching for images and pages.
│   │   ├── filter_utils.py     # Parses Komga filter/condition JSON bodies into DB queries.
│   │   ├── image_compressor.py # On-the-fly reader image transcoding/resampling + LRU cache.
│   │   ├── koreader_utils.py   # KOReader document hash / progress helpers.
│   │   ├── log_buffer.py       # In-memory ring buffer for /logs WebUI streaming.
│   │   ├── mapper.py           # Maps Grimmory DB rows into Komga DTOs.
│   │   ├── memory.py           # Periodic GC, cache pruning, and heap trimming helpers.
│   │   ├── metadata_mapping.py # Multi-provider mapping queue, precedence merge, Web Link scans.
│   │   ├── metadata_providers/ # Single-source-of-truth metadata provider layer:
│   │   │   ├── base.py         # BaseMetadataProvider, MetadataCandidate, capability hooks.
│   │   │   ├── registry.py     # Central provider registry (labels, prefixes, descriptors).
│   │   │   ├── mangabaka.py    # MangaBaka offline SQLite dump provider.
│   │   │   ├── jnovel.py       # J-Novel Club provider.
│   │   │   ├── bookwalker.py   # BOOK☆WALKER offline dump + series-volume mapping provider.
│   │   │   ├── hanashi.py      # Hanashi Media series/volume provider.
│   │   │   ├── jncnina.py      # JNC Nina (DE/FR) series/volume provider.
│   │   │   ├── mangapassion.py # Manga Passion provider.
│   │   │   ├── openlibrary.py  # Open Library provider.
│   │   │   ├── googlebooks.py  # Google Books provider.
│   │   │   ├── amazon.py       # Amazon book/Kindle/series provider (multi-storefront).
│   │   │   ├── koakuma.py      # Koakuma API + ComicInfo Web Link provider.
│   │   │   └── nhentai.py      # nhentai API v2 + ComicInfo Web Link provider.
│   │   ├── metadata_rules.py   # Automated metadata rules, casing dedup, ISBN-10 clearing.
│   │   ├── notifications.py    # Webhook / Discord / ntfy / Pushover notification sender.
│   │   ├── page_calculator.py  # Computes page counts (ADE heuristic for EPUB, 1:1 for CBZ/PDF).
│   │   ├── reading_sessions.py # Reading session tracking and Grimmory session sync.
│   │   ├── sync.py             # Background catalog sync and post-sync Web Link auto-linking.
│   │   └── user_sync.py        # Background multi-user reading progress synchronization.
│   ├── static/                 # Admin WebUI assets (app.js, mapping.js, metadata.js, style.css).
│   └── templates/              # Jinja2 templates for Admin WebUI.
├── docs/
│   ├── changelog.md            # Mirrored copy of CHANGELOG.md for documentation site.
│   ├── configuration.md        # Environment variables and tuning guide.
│   └── openapi.json            # Proxy OpenAPI schema (includes version field).
├── tests/                      # Pytest suite (229+ tests covering auth, API, mapping, rules).
├── CHANGELOG.md                # Full changelog documenting all versions and changes.
├── Dockerfile                  # Production container definition.
├── docker-compose.yml          # Local container compose configuration.
├── pytest.ini                  # Pytest configuration.
└── VERSION                     # Canonical application version string.
```

---

## 4. Key Implementation Patterns & Gotchas

### A. Multi-User Isolation
- Catalog metadata is synced globally using a background sync user (`SYNC_USERNAME` / `SYNC_PASSWORD`).
- Reading progress and `/api/v1/users/me` are strictly tied to the requesting user's identity (`UserSession`).
- Never leak `sync_username`'s read progress to anonymous or non-sync users querying catalog books. Progress mapping must always filter by `user_id`.

### B. Dual Read-Tracking in Reader Clients
- Standard clients issue explicit `PATCH /api/v1/books/{id}/read-progress`.
- Many mobile reader apps (Tachiyomi forks, Mihon, Panels) only stream image pages via `GET /api/v1/books/{id}/pages/{pageNumber}` without calling the PATCH endpoint.
- The proxy tracks reading positions asynchronously inside `get_book_page_image` in `komga_books.py` to ensure Grimmory progress stays up to date in real time.

### C. Grimmory Token Lifespan & 401 Retries
- Grimmory JWT tokens expire in 2 hours.
- When long-lived Komga clients authenticate via API keys, stored session tokens in the database may be expired.
- Any request made via `GrimmoryClient` handles HTTP 401 and 403 responses by attempting to renew credentials via `get_sync_token(force=True)` before failing. Background tasks pass `token=None` to ensure the global sync token is renewed and utilized.

### D. Metadata Aggregation & Reader Client Filtering
- Upstream Grimmory stores rich metadata (authors, publishers, genres, tags) primarily on book records.
- Komga clients (Komic, Panels, Mihon, Tachiyomi, Kuro Reader) query series-level metadata (`/api/v1/series`, `booksMetadata`, `/api/v1/genres`, `/api/v1/tags`, `/api/v1/publishers`, `/api/v2/publishers`).
- The proxy aggregates book-level authors, publishers, genres, and tags into series `raw_json` during sync and database startup migrations, enabling filtering across books and series.
- Clients like Komic filter by author using SearchCondition objects (`{"author": {"value": {"name": "...", "role": "..."}, "operator": "is"}}`) or query params (`?author=Name,role`). `filter_utils.py` and `database.py` normalize both structured author objects and comma-delimited strings with role awareness, matching series metadata and falling back to series books using uncorrelated subqueries (`series.id IN (SELECT b.series_id FROM books b WHERE ...)`) to prevent nested table-scan freezes on large libraries.
- Unfiltered author list queries (`/api/v1/authors`) use a fast path querying the indexed `authors` table directly, bypassing expensive CTE scans over 30,000+ book JSON records.

### E. Page Calculation Engine & Catalog Enrichment
- Page counts are computed using Calibre's ADE algorithm (1,024 uncompressed chars/page) for EPUBs and 1:1 image counts for CBZ/PDF archives.
- Calculated page counts and page dimension breakdowns are saved to SQLite (`update_book_page_count`, `upsert_book_pages`) *before* attempting upstream synchronization. Upstream updates to Grimmory via `PUT /api/v1/books/{id}/metadata?replaceMode=REPLACE_WHEN_PROVIDED` are treated as best-effort so transient network or Grimmory validation errors do not discard computed pages.
- Missing pages queries check both `(page_count IS NULL OR page_count <= 0)` and missing cached `book_pages` rows via `NOT EXISTS (SELECT 1 FROM book_pages bp WHERE bp.book_id = books.id)` to prevent SQL NULL issues and leverage primary key index probing.
- Worker Pool Concurrency: Page calculation executes via an `asyncio.Queue` worker pool constrained by `settings.sync_concurrency`, avoiding unmanaged task explosion on large libraries.
- Calculation Job Lifecycle & Cancellation: `PageCalculator.is_running` tracks the active `asyncio.Task` directly. `request_stop()` immediately cancels in-flight worker tasks, cancels the background task, resets `is_running = False`, and transitions the DB record to `stopped`. On startup, `cleanup_stale_page_calc_jobs()` marks orphaned jobs as `stopped` to prevent stale locks.
- Network Timeouts: Individual book downloads have a 60-second timeout and metadata updates have a 30-second timeout, preventing stuck connections from freezing background workers.
- Static assets (`app.js`, `style.css`) include cache-busting query strings (`?v={{ app_version }}`) and no-cache HTTP headers to prevent browsers from caching stale frontend code.
- When catalogs are already fully enriched (`0` books missing pages), the WebUI reports `no_work` with an in-page notification banner and updates the Calculation Task Status card (`UP TO DATE`) without silent failures or modal blocking.

### F. Series Identification & Slug Matching
- Standalone Books Disambiguation: For books without an upstream `metadata.seriesName`, the proxy derives the series name from `meta.title`. To prevent one-shots or standalone books by different authors from colliding into a single merged series in Komga, `" - {author_name}"` is automatically appended only when there would be a collision with another series (i.e. two or more series sharing the same base title in the library). If there is only one series with that title, the author name is not appended.
- Series identifiers in Komga requests can be numeric IDs (e.g. `123`), composite IDs (e.g. `90-pdf`), or slug-based strings (`series-pdf`).
- `Database.find_series_by_id_or_slug` handles prefixes like `series-` to maintain compatibility with reader clients.

### G. SQLite Concurrency (WAL Mode), Write Locking & Index-Safe Joins
- The database uses SQLite in WAL mode with `busy_timeout = 60000` ms and a centralized write lock (`self.write_db()` wrapping `self.write_lock`) to serialize all SQLite write transactions in-memory and prevent `sqlite3.OperationalError: database is locked` errors during concurrent catalog synchronization, read progress updates, and page calculation workers.
- Always use the provided helper methods (`write_db()` for writes, `get_db()` for read-only queries) in `app/database.py` rather than opening unmanaged connections.
- **Never wrap `books.id` in `CAST(b.id AS TEXT)`** when joining from text-keyed tables (`target_provider_links.target_id`, `metadata_mapping_queue.target_id`) — it defeats SQLite's `INTEGER PRIMARY KEY` / covering index (`idx_books_deleted`) and triggers full table scans that time out `/stats` on large libraries. Instead use `b.id = CAST(... AS INTEGER) AND CAST(b.id AS TEXT) = TRIM(...)` to keep index probing while still rejecting non-numeric/prefix-numeric IDs.

### H. Metadata Provider Registry, Multi-Provider Precedence & Web Link Auto-Linking
- **Single-Source-of-Truth Registry (`app/services/metadata_providers/registry.py`)**: Never hardcode provider lists, display labels, shorthand prefixes, or capability checks in `app/config.py`, routers, templates, or `app/static/mapping.js`. Declare them on the `BaseMetadataProvider` subclass and register it in `registry.py` (`get_provider_names`, `get_default_provider_names`, `get_provider_labels`, `get_provider_descriptors`, `get_weblink_autolink_provider_names`).
- **Circular Import Guard**: Because `app/config.py` queries `registry.py` for valid providers, providers must **not** run `from app.config import settings` at module top level; import `app.config` lazily inside methods (or via module reference where safe).
- **Web Link Auto-Linking Capability Hooks**: Providers that match Grimmory ComicInfo Web Links (`metadata.comicMetadata.webLink`, `comicInfo.web`, etc.) implement `supports_weblink_autolink = True`, `weblink_host_patterns`, `get_weblink_host_patterns()`, `check_weblink_ready()`, `normalize_weblink_url()`, and `extract_weblink_external_id()`. `MetadataMappingService.queue_provider_weblink_books()` / `queue_all_weblink_books()`, `POST /admin/api/mapping/scan-weblinks`, post-sync hooks in `sync.py`, and dynamic controls on `/mapping` and `/settings` consume these hooks automatically via `mapping_auto_link_weblinks` (kept bidirectionally synced with legacy per-provider booleans).
- **Multi-Provider Links & Precedence**: Series/books can link to multiple providers simultaneously via `target_provider_links`. Merging obeys `mapping_field_provider_priority` (per-field override) and `mapping_provider_priority` (global fallback). All ISBNs are normalized with dashes removed (`clean_isbn`).
- **Bot Protection**: If an upstream site enforces Cloudflare or CAPTCHAs (e.g. `thalia.de`, or Amazon challenge pages), do **not** bypass them — fail fast with a clear `RuntimeError`.

### I. Upstream Grimmory Write Serialization & Metadata Rules
- All mutating upstream calls in `GrimmoryClient` pass through a global write semaphore (`GRIMMORY_WRITE_CONCURRENCY=1`), per-book lock, minimum inter-write delay (`GRIMMORY_WRITE_DELAY_MS=50`), and jittered backoff retries to prevent MariaDB `SnapshotIsolationException` (error `1020`) conflicts. Rapid page flips coalesce via `GRIMMORY_PROGRESS_DEBOUNCE_MS=1500` (first turn and completion flush immediately).
- Clearing fields on Grimmory metadata writeback uses Grimmory's `clearFlags` payload (e.g. `clearFlags: {"isbn10": true}` for `METADATA_CLEAR_ISBN10` / `POST /admin/api/metadata/clear-isbn10`).

### J. Changelog, Version Tracking & GitHub Releases
- **Always Update `CHANGELOG.md` and `docs/changelog.md`**: Whenever implementing new features, fixing bugs, refactoring, modifying security configurations, or updating dependencies, keep both files identical and strictly aligned with [Keep a Changelog](https://keepachangelog.com/) (`Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`, `Security`, `Performance`, `Dependencies`).
- **Version Bumps**: Update `VERSION`, the badge in `README.md`, `docs/openapi.json` (`"version"`), and move `[Unreleased]` entries under `## [X.Y.Z] - YYYY-MM-DD` with compare/tag links in both `CHANGELOG.md` and `docs/changelog.md`. Update `docs/configuration.md` whenever adding or changing settings.
- **GitHub Releases Parity**: Keep GitHub Releases (`https://github.com/Saetron/grimmory-proxy/releases`) identical to `CHANGELOG.md` without stray trailing `---` separators or stale untagged drafts. `.github/workflows/ci.yml` strips trailing `---` and reference links automatically when generating `release_notes.md`. When editing existing releases with `gh release edit`, original `published_at` dates are preserved; when backfilling historical releases, pass `--latest=false` so the current release stays Latest.

---

## 5. Development & Testing Commands

To run the full test suite in the workspace:
```bash
.venv/bin/pytest
```

To run a specific test suite or test:
```bash
.venv/bin/pytest tests/test_api.py -k test_grimmory_read_status_and_page_progress_sync
```

To syntax-check WebUI JavaScript after frontend edits:
```bash
node --check app/static/mapping.js && node --check app/static/metadata.js && node --check app/static/app.js
```

When adding new features or fixing bugs:
1. Ensure all 229+ pytest unit and integration tests pass (and `node --check` passes for any edited JS/templates).
2. Check that upstream contract invariants with Grimmory (`https://grimmory.org/api/`) and Komga (`https://raw.githubusercontent.com/gotson/komga/refs/heads/master/komga/docs/openapi.json`) are respected.
3. **Always update `CHANGELOG.md` and `docs/changelog.md`** (plus `docs/configuration.md` for new settings) with every notable change, bugfix, security patch, or dependency update under the appropriate Keep a Changelog section.
4. Keep GitHub Releases aligned with `CHANGELOG.md` when releasing, then commit and push changes to the target branch (e.g., `main`).
