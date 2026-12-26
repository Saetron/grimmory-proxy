import asyncio
from contextlib import asynccontextmanager
import logging
from pathlib import Path
import re
from urllib.parse import quote, urlparse
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.clients.grimmory import grimmory_client
from app.config import settings
from app.database import Database
from app.routers.admin_mapping import get_admin_mapping_router
from app.routers.admin_metadata import get_admin_metadata_router
from app.routers.admin_webui import get_admin_router
from app.routers.komga_auth import router as auth_router
from app.routers.komga_authors import get_authors_router
from app.routers.komga_books import get_books_router
from app.routers.komga_client_settings import get_client_settings_router
from app.routers.komga_collections import get_collections_router
from app.routers.komga_libraries import get_libraries_router
from app.routers.komga_metadata import get_metadata_router
from app.routers.komga_progress import get_progress_router
from app.routers.komga_series import get_series_router
from app.routers.koreader import get_koreader_router
from app.services.log_buffer import proxy_log_handler
from app.services.mapper import parse_raw_json
from app.services.metadata_mapping import MetadataMappingService
from app.services.metadata_rules import MetadataRuleService
from app.services.page_calculator import PageCalculator
from app.services.sync import SyncService
from app.services.user_sync import user_sync_service

# Configure logging
log_level = getattr(logging, settings.log_level.upper(), logging.INFO)
logging.basicConfig(
    level=log_level,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger().addHandler(proxy_log_handler)
logger = logging.getLogger("grimmory_proxy.main")

# Database & Core Services
db = Database(db_path=settings.database_path)
user_sync_service.set_db(db)
page_calculator = PageCalculator(db=db)
metadata_rule_service = MetadataRuleService(db=db)
metadata_mapping_service = MetadataMappingService(db=db, metadata_rule_service=metadata_rule_service)
sync_service = SyncService(
    db=db,
    page_calculator=page_calculator,
    metadata_rule_service=metadata_rule_service,
    metadata_mapping_service=metadata_mapping_service,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing Grimmory Proxy (Komga API Bridge)...")
    settings.ensure_directories()
    await db.connect()
    db.enable_pool(max_size=4)
    try:
        from app.services.metadata_rules import restore_rules_file_if_empty
        await restore_rules_file_if_empty(db)
    except Exception as exc:
        logger.warning(f"Metadata rules auto-restore skipped: {exc}")
    try:
        from app.services.metadata_mapping import restore_mappings_file_if_empty
        await restore_mappings_file_if_empty(db)
    except Exception as exc:
        logger.warning(f"Metadata mappings auto-restore skipped: {exc}")
    await db.cleanup_stale_page_calc_jobs()
    await db.reset_stale_fetching_mapping_items()
    try:
        from app.services.metadata_mapping import save_mappings_file
        existing_map = await db.export_mapping_backup()
        if existing_map["mapping_queue"] or existing_map["book_provider_mappings"]:
            await save_mappings_file(db)
    except Exception as exc:
        logger.warning(f"Shutdown mappings backup skipped: {exc}")
    await db.checkpoint("TRUNCATE")
    from app.services.memory import configure_gc, release_memory, start_memory_gc_loop
    configure_gc()
    release_memory()

    # Start background sync tasks
    sync_task = asyncio.create_task(sync_service.start_background_loop())
    user_sync_task = asyncio.create_task(user_sync_service.start_background_loop())
    metadata_rules_task = asyncio.create_task(metadata_rule_service.start_background_loop())
    mapping_db_update_task = asyncio.create_task(metadata_mapping_service.start_db_update_loop())
    mappings_backup_task = asyncio.create_task(metadata_mapping_service.start_mappings_backup_loop())
    memory_gc_task = asyncio.create_task(start_memory_gc_loop(db))

    yield

    logger.info("Shutting down Grimmory Proxy...")
    sync_task.cancel()
    user_sync_task.cancel()
    metadata_rules_task.cancel()
    mapping_db_update_task.cancel()
    mappings_backup_task.cancel()
    memory_gc_task.cancel()
    from app.services.reading_sessions import reading_session_tracker
    await reading_session_tracker.flush_all()
    try:
        from app.services.image_compressor import image_compressor
        image_compressor.cancel_prefetches()
    except Exception:
        pass
    try:
        from app.services.metadata_mapping import save_mappings_file
        existing_map = await db.export_mapping_backup()
        if existing_map["mapping_queue"] or existing_map["book_provider_mappings"]:
            await save_mappings_file(db)
    except Exception as exc:
        logger.warning(f"Shutdown mappings backup skipped: {exc}")
    await db.checkpoint("TRUNCATE")
    await metadata_mapping_service.close()
    await grimmory_client.close()
    await db.close()


app = FastAPI(
    title="Komga API",
    version="1.12.0",
    description="Komga-compatible API proxy translating to Grimmory backend with automatic novel/CBZ page counting and admin dashboard",
    lifespan=lifespan,
)

# CORS Middleware (allows web readers like Komic, Mihon, Tachiyomi, Kuro, etc.)
# Credentialed cross-origin requests are only enabled for an explicit origin allow-list;
# a wildcard origin with credentials would let any site act with the admin's cookie.
_cors_origins = settings.cors_origins_list
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials="*" not in _cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount Static Files
static_dir = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(
        static_dir / "favicon.svg",
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.middleware("http")
async def add_static_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    elif path.startswith("/api/v") and (
        response.status_code >= 400
        or "/read-progress" in path
        or "/progression" in path
        or "/manifest" in path
        or path.endswith("/pages")
        or (request.method != "GET" and "/books/list" not in path)
    ):
        logger.info(f"API {request.method} {path} -> {response.status_code}")
    return response

# Mount Routers
app.include_router(auth_router)
app.include_router(get_client_settings_router(db))
app.include_router(get_libraries_router(db))
app.include_router(get_series_router(db))
app.include_router(get_books_router(db, page_calculator))
app.include_router(get_progress_router(db))
app.include_router(get_collections_router(db))
app.include_router(get_authors_router(db))
app.include_router(get_metadata_router(db))
app.include_router(get_koreader_router(db))
app.include_router(
    get_admin_router(
        db,
        page_calculator,
        sync_service,
        user_sync_service,
        metadata_rule_service=metadata_rule_service,
        metadata_mapping_service=metadata_mapping_service,
    )
)
app.include_router(get_admin_metadata_router(db, metadata_rule_service))
app.include_router(get_admin_mapping_router(db, metadata_mapping_service))


def _safe_grimmory_redirect(path_suffix: str, query: str = "") -> RedirectResponse:
    """
    Safely redirects browser requests to Grimmory, verifying the redirect target host and scheme.
    """
    base_url = settings.public_grimmory_url.rstrip("/")
    clean_path = path_suffix.replace("\\", "").lstrip("/")
    target_url = f"{base_url}/{clean_path}" if clean_path else base_url
    if query:
        clean_query = quote(query.lstrip("?"), safe="=&-_.,~+/")
        target_url = f"{target_url}?{clean_query}"

    parsed = urlparse(target_url)
    allowed_host = urlparse(base_url).netloc
    if parsed.netloc and parsed.netloc == allowed_host and parsed.scheme in ("http", "https"):
        return RedirectResponse(
            url=target_url,
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )

    return RedirectResponse(
        url=f"{base_url}/",
        status_code=status.HTTP_307_TEMPORARY_REDIRECT,
    )


@app.get("/series/{series_id:path}", include_in_schema=False)
@app.get("/series", include_in_schema=False)
async def redirect_series(request: Request, series_id: str = ""):
    """
    Redirect series browser clicks directly to Grimmory web UI.
    Translates internal proxy series IDs to Grimmory's URL scheme (/series/:seriesName).
    """
    query = request.url.query
    clean_id = series_id.strip("/")
    if not clean_id:
        return _safe_grimmory_redirect("series", query)

    first_segment = clean_id.split("/")[0]

    # Resolve series record to obtain canonical seriesName recognized by Grimmory
    series = await db.get_series_by_id(first_segment)
    if not series:
        series = await db.find_series_by_id_or_slug(first_segment)

    if series and series.get("name"):
        # For constructed standalone/oneshot series (single book without an explicit Grimmory seriesName),
        # Grimmory has no /series/:seriesName page — redirect directly to /book/:bookId instead.
        series_books = await db.get_books_by_series(series["id"])
        if len(series_books) == 1:
            only_book = series_books[0]
            book_raw = parse_raw_json(only_book.get("raw_json"))
            explicit_series = (book_raw.get("metadata") or {}).get("seriesName")
            if not (explicit_series and str(explicit_series).strip()):
                return _safe_grimmory_redirect(f"book/{only_book['id']}", query)
        target_name = series["name"]
    else:
        # Fallback if metadata is not in DB: strip library id prefix and hex hash
        fallback = first_segment
        if "-" in fallback and fallback.split("-")[0].isdigit():
            fallback = fallback.split("-", 1)[1]
        fallback = re.sub(r"-[0-9a-f]{8}$", "", fallback)
        target_name = fallback

    encoded_name = quote(target_name, safe="")
    return _safe_grimmory_redirect(f"series/{encoded_name}", query)


@app.get("/book/{book_id:path}", include_in_schema=False)
@app.get("/books/{book_id:path}", include_in_schema=False)
@app.get("/book", include_in_schema=False)
@app.get("/books", include_in_schema=False)
async def redirect_book(request: Request, book_id: str = ""):
    """
    Redirect book browser clicks directly to Grimmory web UI.
    Grimmory routes book metadata center to /book/:bookId,
    and reading sessions to reader components (/cbx-reader/book/:id, /ebook-reader/book/:id, /pdf-reader/book/:id).
    """
    query = request.url.query
    clean_id = book_id.strip("/")
    if not clean_id:
        return _safe_grimmory_redirect("all-books", query)

    parts = clean_id.split("/")
    clean_book_id = quote(parts[0], safe="")
    is_reading = len(parts) > 1 and parts[1].lower() in ["read", "readium", "pages", "page"]

    if is_reading and clean_book_id.isdigit():
        book = await db.get_book_by_id(int(clean_book_id))
        btype = (book.get("book_type") if book else "EPUB") or "EPUB"
        btype = btype.upper()
        if btype in ["CBX", "CBZ"]:
            reader_route = f"cbx-reader/book/{clean_book_id}"
        elif btype == "PDF":
            reader_route = f"pdf-reader/book/{clean_book_id}"
        elif btype == "AUDIOBOOK":
            reader_route = f"audiobook-player/book/{clean_book_id}"
        else:
            reader_route = f"ebook-reader/book/{clean_book_id}"
        return _safe_grimmory_redirect(reader_route, query)

    return _safe_grimmory_redirect(f"book/{clean_book_id}", query)


@app.get("/library/{library_id:path}", include_in_schema=False)
@app.get("/libraries/{library_id:path}", include_in_schema=False)
@app.get("/library", include_in_schema=False)
@app.get("/libraries", include_in_schema=False)
async def redirect_library(request: Request, library_id: str = ""):
    """
    Redirect library browser clicks directly to Grimmory web UI.
    Grimmory routes library book browsing to /library/:libraryId/books.
    """
    query = request.url.query
    clean_id = library_id.strip("/")
    if not clean_id:
        return _safe_grimmory_redirect("all-books", query)

    clean_lib_id = quote(clean_id.split("/")[0], safe="")
    return _safe_grimmory_redirect(f"library/{clean_lib_id}/books", query)


@app.get("/shelf/{shelf_id:path}", include_in_schema=False)
@app.get("/shelves/{shelf_id:path}", include_in_schema=False)
@app.get("/collection/{collection_id:path}", include_in_schema=False)
@app.get("/collections/{collection_id:path}", include_in_schema=False)
async def redirect_shelf(request: Request, shelf_id: str = "", collection_id: str = ""):
    """
    Redirect shelf/collection clicks to Grimmory web UI (/shelf/:shelfId/books).
    """
    sid = shelf_id or collection_id
    query = request.url.query
    clean_id = sid.strip("/")
    if not clean_id:
        return _safe_grimmory_redirect("dashboard", query)
    first_part = quote(clean_id.split("/")[0], safe="")
    return _safe_grimmory_redirect(f"shelf/{first_part}/books", query)


@app.get("/author/{author_id:path}", include_in_schema=False)
@app.get("/authors/{author_id:path}", include_in_schema=False)
@app.get("/authors", include_in_schema=False)
async def redirect_author(request: Request, author_id: str = ""):
    """
    Redirect author clicks to Grimmory web UI (/author/:authorId or /authors).
    """
    query = request.url.query
    clean_id = author_id.strip("/")
    if not clean_id:
        return _safe_grimmory_redirect("authors", query)
    clean_author_id = quote(clean_id.split("/")[0], safe="")
    return _safe_grimmory_redirect(f"author/{clean_author_id}", query)


@app.get("/", include_in_schema=False)
async def root_redirect(request: Request):
    """
    If accessed by a browser, redirect to the Admin WebUI dashboard.
    Otherwise return Komga API info.
    """
    accept = request.headers.get("accept", "")
    if "text/html" in accept:
        return RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
    return {
        "app": "Grimmory Proxy",
        "description": "Grimmory to Komga API Bridge",
        "version": settings.app_version,
        "komga_version": "1.12.0",
        "status": "UP",
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=False)
