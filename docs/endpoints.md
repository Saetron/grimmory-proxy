# Supported API Endpoints & Routes

`grimmory-proxy` provides full emulation of the **Komga API v1.12.0** specification, dedicated Admin WebUI endpoints, and browser URL redirects back into Grimmory.

---

## 1. Komga API Emulation

### Auth & System
- `GET /actuator/info` - Komga build telemetry and version report.
- `GET /api/v1/users/me` - Authenticated user profile and assigned library permissions.
- `GET /api/v2/users/me` - Komga v2 user endpoint.
- `POST /api/v2/users/me/api-keys` - List and manage user API keys.
- `GET /api/v1/login/set-cookie` - Session cookie establishment.
- `GET /api/logout`, `POST /api/logout` - Session invalidation.
- `GET /sse/v1/events` - Server-Sent Events notification stream.

### Client Settings
- `GET /api/v1/client-settings/global/list` - Global client settings list.
- `GET /api/v1/client-settings/global/{name}` - Retrieve specific global client setting.
- `PATCH /api/v1/client-settings/global` - Update global client setting.
- `GET /api/v1/client-settings/user/list` - User-scoped client settings list.
- `GET /api/v1/client-settings/user/{name}` - Retrieve user-scoped client setting.
- `PATCH /api/v1/client-settings/user` - Update user-scoped client setting.

### Libraries
- `GET /api/v1/libraries` - List all accessible libraries (filtered per user permissions).
- `GET /api/v1/libraries/{id}` - Retrieve details for a specific library.

### Series
- `GET /api/v1/series`, `POST /api/v1/series/list` - Paginated series with search, library filtering, condition filtering, and multi-column sorting.
- `GET /api/v1/series/{id}` - Specific series details.
- `GET /api/v1/series/{id}/books` - Paginated books belonging to a series.
- `GET /api/v1/series/{id}/thumbnail` - Cover thumbnail streaming for a series.
- `GET /api/v1/series/latest` - Recently updated series.
- `GET /api/v1/series/new` - Recently added series.
- `GET /api/v1/series/updated` - Series with recent modifications.
- `GET /api/v1/series/alphabetical-groups` - Series counts grouped alphabetically.
- `GET /api/v1/series/genres` - Available series genres.
- `GET /api/v1/series/release-dates` - Available release dates.
- `POST /api/v1/series/{id}/read-progress` - Mark entire series as read.
- `DELETE /api/v1/series/{id}/read-progress` - Mark entire series as unread.
- `PUT /api/v2/series/{id}/read-progress/tachiyomi` - Tachiyomi series progress update.

### Books
- `GET /api/v1/books`, `POST /api/v1/books/list` - Paginated books query with multi-column sorting and condition filters.
- `GET /api/v1/books/ondeck`, `POST /api/v1/books/ondeck` - Continue reading list for the authenticated user.
- `GET /api/v1/books/latest`, `POST /api/v1/books/latest` - Recently added books.
- `GET /api/v1/books/released`, `POST /api/v1/books/released` - Books ordered by release date (ignores books without release dates).
- `GET /api/v1/books/{id}` - Enriched book details with accurate page count and user read progress.
- `GET /api/v1/books/{id}/previous` - Navigate to the preceding book in the series.
- `GET /api/v1/books/{id}/next` - Navigate to the subsequent book in the series.
- `GET /api/v1/books/{id}/thumbnail` - Cover thumbnail streaming with disk caching.
- `GET /api/v1/books/{id}/pages` - Synthesized `PageDto` array with dimension metadata.
- `GET /api/v1/books/{id}/pages/{pageNumber}` - Direct page image streaming with asynchronous read-tracking.
- `GET /api/v1/books/{id}/pages/{pageNumber}/thumbnail` - Scaled thumbnail for an individual page.
- `GET /api/v1/books/{id}/file` - Direct binary book file download.
- `GET /api/v1/books/{id}/manifest`, `GET /api/v1/books/{id}/manifest/divina` - Readium WebPub / Divina manifest.

### Reading Progress
- `GET /api/v1/books/{id}/read-progress` - Current reading progress for the authenticated user.
- `PATCH /api/v1/books/{id}/read-progress` - Update page progress or mark completed on Grimmory.
- `DELETE /api/v1/books/{id}/read-progress` - Reset reading progress on Grimmory.
- `PUT /api/v1/books/{id}/progression/r2` - Readium R2 locator progression update.

### Collections & Shelves
- `GET /api/v1/collections` - Collections mapped from Grimmory Shelves, Magic Shelves, and user Favorites.
- `GET /api/v1/collections/{id}` - Specific collection details.
- `GET /api/v1/collections/{id}/series` - Paginated series in a collection.
- `GET /api/v1/collections/{id}/books` - Paginated books in a collection.
- `GET /api/v1/collections/{id}/thumbnail` - Collection cover thumbnail.
- `GET /api/v1/readlists` - Read lists.

### Authors & Metadata Discovery
- `GET /api/v1/authors`, `GET /api/v2/authors` - Authors directory with role and library filtering.
- `GET /api/v1/authors/names` - List of all author names.
- `GET /api/v1/genres`, `GET /api/v2/genres` - Available genres with library filtering.
- `GET /api/v1/publishers`, `GET /api/v2/publishers` - Available publishers.
- `GET /api/v1/age-ratings`, `GET /api/v2/age-ratings` - Available age ratings with library filtering.
- `GET /api/v1/tags`, `GET /api/v2/tags` - Combined book and series tags.
- `GET /api/v1/tags/book` - Book-specific tags.
- `GET /api/v1/tags/series` - Series-specific tags.

---

## 2. Browser Redirects to Grimmory Frontend

Opening proxy links directly in a web browser redirects cleanly into Grimmory's Angular frontend:

- `GET /series/{id}` &rarr; `{public_grimmory_url}/series/{seriesName}`
- `GET /library/{id}` &rarr; `{public_grimmory_url}/library/{libraryId}/books`
- `GET /book/{id}` &rarr; `{public_grimmory_url}/book/{bookId}`
- `GET /book/{id}/read` &rarr; Format reader (`/cbx-reader/book/{id}`, `/ebook-reader/book/{id}`, `/pdf-reader/book/{id}`)
- `GET /collection/{id}` / `/shelf/{id}` &rarr; `{public_grimmory_url}/shelf/{shelfId}/books`
- `GET /author/{id}` &rarr; `{public_grimmory_url}/author/{authorId}`

---

## 3. Admin WebUI & Management API

Accessible to authenticated **Grimmory Administrators**:

### Web Pages
- `GET /admin/login`, `POST /admin/login` - Secure administrator sign-in page.
- `GET /admin`, `GET /dashboard` - Dashboard with sync status, operational health, and interactive book query explorer.
- `GET /stats` - Comprehensive catalog KPIs, per-library breakdown, format & age-rating distribution, metadata completeness, user reading analytics & timeline, largest books/series, storage/cache health, and top taxonomy highlights.
- `GET /pages`, `GET /admin/pages` - Dedicated Page Calculation Engine controls, live job status, and problematic files / calculation error inspection.
- `GET /metadata`, `GET /admin/metadata` - Taxonomy Browser and user-ordered Metadata Rules editor (including multi-condition `AND` rules) with dry-run preview and optional Grimmory writeback.
- `GET /mapping`, `GET /admin/mapping` - External Metadata Mapping Queue & Approval WebUI (MangaBaka local DB, J-Novel Club, BOOK☆WALKER, Koakuma) with series-to-volume spreading and post-rules live diff preview.
- `GET /users` - Connected reader users directory with library access, reading progress statistics, and sync/purge actions.
- `GET /logs` - Multi-stream terminal logs (metadata sync, user read sync, proxy server, page calculation, metadata rules) capped at 200 lines.
- `GET /settings` - Persistent configuration manager for upstream connection, image optimization, sync intervals, metadata rule mode/writeback/schedule, and raw JSON inspection.

### API Endpoints
- `GET /admin/api/stats` - Retrieve detailed catalog, library, format, metadata completeness, age-rating, reading activity, storage, and top taxonomy analytics.
- `GET /admin/api/books/search` - Search and inspect books available in the proxy cache.
- `POST /admin/api/books/{book_id}/calculate-pages` - Calculate pages for a single book on demand.
- `POST /admin/api/books/{book_id}/progress/pull` - Pull upstream read progress from Grimmory for a single book.
- `POST /admin/api/books/{book_id}/progress/push` - Push local read progress to Grimmory for a single book.
- `POST /admin/api/calculate-pages` - Trigger bulk page calculation (`missing_only`, `retry_failed_only`, or single `book_id`).
- `POST /admin/api/stop-calculation` - Gracefully abort active calculation job.
- `GET /admin/api/page-calc/errors` - List recorded book calculation errors and problematic file paths.
- `POST /admin/api/page-calc/errors/clear` - Clear recorded page calculation errors history.
- `GET /admin/api/settings`, `POST /admin/api/settings` - Retrieve or update runtime persistent configuration.
- `POST /admin/api/settings/test-connection` - Verify upstream Grimmory reachability, latency, authentication, and accessible library count.
- `GET /admin/api/users` - List connected reader users with library access and reading progress statistics.
- `POST /admin/api/users/{id}/purge` - Permanently purge a user and delete all their cached read progress.
- `POST /admin/api/users/{id}/sync` - Force an immediate on-demand Grimmory read progress sync for a specific user.
- `POST /admin/api/sync` - Trigger on-demand metadata sync.
- `POST /admin/api/sync/clear-logs` - Clear metadata sync log history.
- `POST /admin/api/read-sync` - Trigger on-demand user read progress sync.
- `POST /admin/api/read-sync/clear-logs` - Clear read progress sync log history.
- `POST /admin/api/optimize-storage` - Trigger an immediate SQLite WAL checkpoint (`TRUNCATE`) and reclaim Python heap memory.
- `GET /admin/api/logs` - Fetch the last 200 lines across log streams.
- `POST /admin/api/logs/clear` - Clear selected log buffer stream (`sync`, `read-sync`, `proxy`, `page-calc`, `metadata-rules`, or `all`).
- `GET /admin/api/metadata/summary` - Retrieve normalized taxonomy KPIs, metadata rules configuration, and job/schedule status.
- `POST /admin/api/metadata/config` - Update sync auto-apply, Grimmory writeback mode, scheduled rule execution interval (`metadata_rules_interval_minutes`), automatic per-field casing normalization (`metadata_taxonomy_case_modes`), and automatic case-only duplicate merging (`metadata_merge_case_duplicates`).
- `GET /admin/api/metadata/taxonomy` - Query paginated normalized taxonomy items (`author`, `tag`, `genre`, `mood`, `publisher`, `language`).
- `GET /admin/api/metadata/duplicates` - Scan taxonomy entries for casing, punctuation, spacing, singular/plural, and author name-order duplicates.
- `GET /admin/api/metadata/rules`, `POST /admin/api/metadata/rules` - List or create ordered metadata rewrite, removal, conditional add/remove, description, or age/content-rating rules.
- `GET /admin/api/metadata/rules/export`, `POST /admin/api/metadata/rules/import` - Export or import portable JSON metadata rule pipelines (`append` or `replace`).
- `POST /admin/api/metadata/rules/auto-sort` - Automatically sort metadata rules by execution strategy (`cleanup_first` or `enrich_first`).
- `PUT /admin/api/metadata/rules/{rule_id}`, `DELETE /admin/api/metadata/rules/{rule_id}` - Update or delete a metadata rule.
- `POST /admin/api/metadata/rules/reorder` - Persist user-defined top-to-bottom rule evaluation order.
- `POST /admin/api/metadata/rules/preview` - Run a dry-run preview showing affected books and field diffs.
- `POST /admin/api/metadata/rules/apply` - Execute metadata rules locally (proxy-only) or with upstream Grimmory writeback.
- `GET /admin/api/metadata/status` - Inspect active or last metadata rule job progress and logs.
- `GET /admin/api/mapping/status` - Retrieve queue counts, MangaBaka local SQLite status, mapping preferences, and mapping fetch worker status.
- `POST /admin/api/mapping/preferences` - Update default mapping behavior (`mapping_auto_apply_manual_url`, `mapping_writeback_enabled`, `mapping_apply_rules`, and per-field `mapping_field_modes` including `isbn`: `ignore` / `fill_missing` / `overwrite`).
- `POST /admin/api/mapping/mangabaka/download` - Trigger background download/verification/indexing of the latest MangaBaka v2 SQLite dump.
- `POST /admin/api/mapping/enqueue` - Enqueue series or individual books (optionally filtered to items missing metadata) for external provider lookup.
- `POST /admin/api/mapping/worker/start`, `POST /admin/api/mapping/worker/stop` - Start or stop the background mapping fetch worker.
- `GET /admin/api/mapping/queue` - List paginated mapping queue items filtered by status, target type, or library.
- `GET /admin/api/mapping/queue/{queue_id}/preview` - Compute live before/after diff preview across selected fields (accepting `merge_mode`, `fields`, `field_modes` JSON, and `apply_rules`) with active Metadata Rules evaluated.
- `POST /admin/api/mapping/queue/{queue_id}/search`, `POST /admin/api/mapping/queue/{queue_id}/select` - Manually search or fetch a pasted provider URL and switch between matched candidates.
- `POST /admin/api/mapping/queue/{queue_id}/approve`, `POST /admin/api/mapping/queue/{queue_id}/reject` - Approve (accepting `merge_mode`, `selected_fields`, `field_modes`, `apply_rules`, and `writeback`; spreading series metadata across all volumes) or reject a queued item.
- `GET /admin/api/mapping/queue/{queue_id}/bookwalker-series-map` - Fetch BOOK☆WALKER series volume/chapter entries and return suggested per-book mappings for confirmation in the modal.
- `POST /admin/api/mapping/queue/{queue_id}/bookwalker-series-apply` - Apply confirmed per-book BOOK☆WALKER volume/chapter URLs (or series fallback) pulling each volume/chapter's own metadata according to `field_modes` and writeback/rules options.
- `POST /admin/api/mapping/queue/reapply` - Bulk re-apply all items in a queue tab (re-applying matched candidates with current saved policies/rules or re-queuing unmatched items for fetching).
- `DELETE /admin/api/mapping/queue/{queue_id}`, `POST /admin/api/mapping/queue/clear` - Remove a single queue item or clear all items in a queue tab (including stopping the worker and clearing both `pending_fetch` and `fetching` rows for `Queued`).
- `GET /admin/api/mapping/catalog` - Browse paginated books or series (`target_type`, `library_id`, `search`, `missing_only`, `unmapped_only`) with current metadata summary and queue status for the Manual Match Table.
- `POST /admin/api/mapping/manual-match` - Upsert a queue item for a book or series, fetch metadata from a dropped/pasted provider URL (`bookwalker`, `jnovel`, `mangabaka`, or `koakuma`), auto-apply non-series targets when `auto_apply` is enabled, and flag BOOK☆WALKER series URLs with `needs_bookwalker_series_mapping: true`.
