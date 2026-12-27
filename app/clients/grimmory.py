import asyncio
import json
import logging
import random
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
import httpx

from app.config import settings
from app.models.grimmory import (
    GrimmoryLoginResponse,
    GrimmoryReadProgressRequest,
    GrimmoryUser,
)

logger = logging.getLogger("grimmory_proxy.grimmory_client")

_RETRYABLE_WRITE_STATUS_CODES = {409, 423, 429, 500, 502, 503, 504}
_DB_CONFLICT_MARKERS = (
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


def _is_transient_write_conflict(
    resp: Optional[httpx.Response] = None,
    exc: Optional[Exception] = None,
) -> Tuple[bool, str]:
    """Classifies upstream Grimmory write responses/errors as transient DB/lock conflicts."""
    if exc is not None:
        if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, TimeoutError)):
            reason = str(exc).strip() or type(exc).__name__
            return True, reason
        return False, str(exc).strip() or type(exc).__name__

    if resp is None:
        return False, "no response"

    code = resp.status_code
    if code in _RETRYABLE_WRITE_STATUS_CODES:
        snippet = (resp.text or "").strip().replace("\n", " ")[:120]
        lower = snippet.lower()
        if any(marker in lower for marker in _DB_CONFLICT_MARKERS):
            return True, f"HTTP {code} DB conflict ({snippet})"
        return True, f"HTTP {code}" + (f" ({snippet})" if snippet else "")

    if code == 400:
        body_text = (resp.text or "").strip().replace("\n", " ")
        lower = body_text.lower()
        if any(marker in lower for marker in _DB_CONFLICT_MARKERS):
            return True, f"HTTP 400 DB conflict ({body_text[:120]})"

    return False, f"HTTP {code}"


async def _iter_json_array_response(
    resp: httpx.Response,
    chunk_size: int = 65536,
) -> AsyncIterator[Any]:
    """
    Incrementally parse and yield elements from a streaming top-level JSON array
    HTTP response without buffering the entire body or parsed list in RAM.
    """
    decoder = json.JSONDecoder()
    buf = ""
    pos = 0
    started = False
    eof = False
    text_iter = resp.aiter_text(chunk_size=chunk_size)

    try:
        while True:
            # Skip whitespace
            while pos < len(buf) and buf[pos] in " \t\r\n":
                pos += 1

            if pos >= len(buf):
                if eof:
                    return
                if pos > 0:
                    buf = ""
                    pos = 0
                try:
                    chunk = await text_iter.__anext__()
                except StopAsyncIteration:
                    eof = True
                    return
                if chunk:
                    buf += chunk
                continue

            if not started:
                if buf[pos] != "[":
                    return
                started = True
                pos += 1
                continue

            ch = buf[pos]
            if ch == "]":
                return
            if ch == ",":
                pos += 1
                continue

            try:
                item, end_pos = decoder.raw_decode(buf, pos)
            except json.JSONDecodeError:
                if eof:
                    raise
                if pos > 65536:
                    buf = buf[pos:]
                    pos = 0
                try:
                    chunk = await text_iter.__anext__()
                except StopAsyncIteration:
                    eof = True
                    continue
                if chunk:
                    buf += chunk
                continue

            pos = end_pos
            if pos > 65536:
                buf = buf[pos:]
                pos = 0
            yield item
    finally:
        if hasattr(resp, "aclose"):
            await resp.aclose()


class GrimmoryClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self._sync_token: Optional[str] = None
        self._sync_token_expires_at: Optional[datetime] = None
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop = None
        self._write_sem: Optional[asyncio.Semaphore] = None
        self._write_sem_key: Optional[Tuple[Any, int]] = None
        self._book_write_locks: Dict[int, asyncio.Lock] = {}
        self._book_write_locks_loop = None
        self._last_write_end_ts: float = 0.0
        self._user_favorites_cache: Dict[int, Tuple[float, List[int]]] = {}
        self._http_client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=30.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        )
        self._media_http_client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(connect=10.0, read=25.0, write=15.0, pool=15.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=20),
        )

    async def close(self) -> None:
        try:
            await self._http_client.aclose()
        finally:
            await self._media_http_client.aclose()

    def update_base_url(self, new_url: str) -> None:
        """Updates the target Grimmory base URL and resets cached sync authentication."""
        cleaned = new_url.rstrip("/")
        self.base_url = cleaned
        self._http_client.base_url = httpx.URL(cleaned)
        self._media_http_client.base_url = httpx.URL(cleaned)
        self._sync_token = None
        self._sync_token_expires_at = None
        self._user_favorites_cache.clear()

    # ---------------- Authentication ----------------

    async def login(self, username: str, password: str, timeout: float = 15.0) -> GrimmoryLoginResponse:
        url = "/api/v1/auth/login"
        resp = await self._http_client.post(
            url,
            json={"username": username, "password": password},
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
        )
        if resp.status_code != 200:
            logger.warning(f"Grimmory login failed for {username}: {resp.status_code} {resp.text}")
            resp.raise_for_status()
        data = resp.json()
        return GrimmoryLoginResponse(**data)

    async def get_current_user(self, token: str, timeout: float = 15.0) -> GrimmoryUser:
        resp = await self._http_client.get(
            "/api/v1/users/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
        )
        resp.raise_for_status()
        return GrimmoryUser(**resp.json())

    @property
    def lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._lock is None or self._lock_loop != loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def get_sync_token(
        self,
        force: bool = False,
        max_retries: int = 2,
        base_delay: float = 2.0,
        failed_token: Optional[str] = None,
    ) -> str:
        """Get or refresh dedicated sync account token with single-flight protection and retry."""
        async with self.lock:
            now = datetime.now(timezone.utc)
            has_fresh_token = (
                self._sync_token
                and self._sync_token_expires_at
                and (self._sync_token_expires_at - now).total_seconds() > 120
            )
            if has_fresh_token and (not force or (failed_token is not None and self._sync_token != failed_token)):
                return self._sync_token

            if not settings.sync_username or not settings.sync_password:
                raise ValueError("SYNC_USERNAME and SYNC_PASSWORD must be configured for background sync operations")

            total_attempts = 1 + max(0, int(max_retries))
            last_exc: Optional[Exception] = None
            for attempt in range(total_attempts):
                try:
                    login_res = await self.login(
                        settings.sync_username,
                        settings.sync_password,
                        timeout=30.0,
                    )
                    self._sync_token = login_res.accessToken
                    self._sync_token_expires_at = datetime.now(timezone.utc) + timedelta(seconds=login_res.expires)
                    logger.info("Renewed dedicated sync token for Grimmory")
                    return self._sync_token
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    last_exc = exc
                    if (attempt + 1) < total_attempts:
                        delay = base_delay * (2 ** attempt)
                        reason = str(exc).strip() or type(exc).__name__
                        logger.warning(
                            f"Grimmory sync login attempt {attempt + 1}/{total_attempts} failed ({reason}); "
                            f"retrying in {delay:.1f}s..."
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    raise
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in (502, 503, 504) and (attempt + 1) < total_attempts:
                        last_exc = exc
                        delay = base_delay * (2 ** attempt)
                        logger.warning(
                            f"Grimmory sync login attempt {attempt + 1}/{total_attempts} failed "
                            f"(HTTP {exc.response.status_code}); retrying in {delay:.1f}s..."
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("Failed to renew Grimmory sync token")

    def _is_sync_token(self, token: Optional[str]) -> bool:
        if token is None:
            return True
        if self._sync_token and token == self._sync_token:
            return True
        return False

    def _headers(self, token: Optional[str]) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _refresh_token_after_auth_failure(self, failed_token: Optional[str]) -> Tuple[str, bool]:
        """Return (replacement_token, used_cached_sync_token) after a 401/403 response."""
        if failed_token and failed_token != self._sync_token:
            candidate = await self.get_sync_token(force=False)
            if candidate and candidate != failed_token:
                return candidate, True
        refreshed = await self.get_sync_token(force=True, failed_token=failed_token)
        return refreshed, False

    async def _request_with_auth(
        self,
        method: str,
        url: str,
        token: Optional[str] = None,
        retry_always: bool = False,
        http_client: Optional[httpx.AsyncClient] = None,
        retry_delay: float = 1.5,
        retry_transient_status: bool = False,
        **kwargs: Any,
    ) -> Tuple[httpx.Response, str]:
        is_sync = self._is_sync_token(token)
        auth_token = token or await self.get_sync_token()
        client = http_client or self._http_client
        http_fn = getattr(client, method.lower())
        is_get = method.upper() == "GET"
        try:
            resp = await http_fn(url, headers=self._headers(auth_token), **kwargs)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            if not is_get:
                raise
            reason = str(exc).strip() or type(exc).__name__
            logger.debug(f"Grimmory GET {url} failed ({reason}); retrying once...")
            await asyncio.sleep(retry_delay)
            resp = await http_fn(url, headers=self._headers(auth_token), **kwargs)
        if is_get and retry_transient_status and resp.status_code in (429, 502, 503, 504):
            wait_s = retry_delay
            retry_after = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
            if retry_after:
                try:
                    wait_s = min(2.0, max(0.0, float(retry_after)))
                except (TypeError, ValueError):
                    pass
            logger.debug(f"Grimmory GET {url} returned HTTP {resp.status_code}; retrying once in {wait_s:.2f}s...")
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            resp = await http_fn(url, headers=self._headers(auth_token), **kwargs)
        if resp.status_code in (401, 403) and (retry_always or is_sync):
            new_token, used_cached = await self._refresh_token_after_auth_failure(auth_token)
            resp = await http_fn(url, headers=self._headers(new_token), **kwargs)
            auth_token = new_token
            if resp.status_code in (401, 403) and used_cached:
                auth_token = await self.get_sync_token(force=True, failed_token=new_token)
                resp = await http_fn(url, headers=self._headers(auth_token), **kwargs)
        return resp, auth_token

    async def _stream_get_with_auth(
        self,
        url: str,
        token: Optional[str] = None,
        retry_always: bool = False,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> Tuple[httpx.Response, str]:
        is_sync = self._is_sync_token(token)
        auth_token = token or await self.get_sync_token()
        client = http_client or self._http_client
        req = client.build_request("GET", url, headers=self._headers(auth_token))
        resp = await client.send(req, stream=True)
        if resp.status_code in (401, 403) and (retry_always or is_sync):
            await resp.aclose()
            new_token, used_cached = await self._refresh_token_after_auth_failure(auth_token)
            req = client.build_request("GET", url, headers=self._headers(new_token))
            resp = await client.send(req, stream=True)
            auth_token = new_token
            if resp.status_code in (401, 403) and used_cached:
                await resp.aclose()
                auth_token = await self.get_sync_token(force=True, failed_token=new_token)
                req = client.build_request("GET", url, headers=self._headers(auth_token))
                resp = await client.send(req, stream=True)
        return resp, auth_token

    # ---------------- Upstream Queries ----------------

    async def get_libraries(self, token: Optional[str] = None) -> List[Dict[str, Any]]:
        resp, _ = await self._request_with_auth("GET", "/api/v1/libraries", token=token)
        resp.raise_for_status()
        return resp.json()

    async def get_library_books(self, library_id: int, token: Optional[str] = None) -> List[Dict[str, Any]]:
        resp, _ = await self._request_with_auth("GET", f"/api/v1/libraries/{library_id}/book", token=token)
        if resp.status_code == 200:
            return resp.json()
        return []

    async def iter_library_books(
        self,
        library_id: int,
        token: Optional[str] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        resp, _ = await self._stream_get_with_auth(f"/api/v1/libraries/{library_id}/book", token=token)
        if resp.status_code != 200:
            if hasattr(resp, "aclose"):
                await resp.aclose()
            return
        async for item in _iter_json_array_response(resp):
            if isinstance(item, dict):
                yield item

    async def get_all_books(self, token: Optional[str] = None) -> List[Dict[str, Any]]:
        is_sync = self._is_sync_token(token)
        resp, _ = await self._request_with_auth("GET", "/api/v1/books", token=token)
        if resp.status_code == 200:
            return resp.json()
        if not is_sync and resp.status_code in (401, 403):
            return []
        resp.raise_for_status()
        return resp.json()

    async def iter_all_books(self, token: Optional[str] = None) -> AsyncIterator[Dict[str, Any]]:
        is_sync = self._is_sync_token(token)
        resp, _ = await self._stream_get_with_auth("/api/v1/books", token=token)
        if resp.status_code != 200:
            try:
                if not is_sync and resp.status_code in (401, 403):
                    return
                resp.raise_for_status()
                return
            finally:
                if hasattr(resp, "aclose"):
                    await resp.aclose()
        async for item in _iter_json_array_response(resp):
            if isinstance(item, dict):
                yield item

    async def get_book(self, book_id: int, token: Optional[str] = None) -> Dict[str, Any]:
        resp, _ = await self._request_with_auth("GET", f"/api/v1/books/{book_id}", token=token, retry_always=True)
        resp.raise_for_status()
        return resp.json()

    async def get_cbx_pages(self, book_id: int, token: Optional[str] = None) -> List[int]:
        resp, _ = await self._request_with_auth("GET", f"/api/v1/cbx/{book_id}/pages", token=token, retry_always=True)
        if resp.status_code == 200:
            return resp.json()
        return []

    async def get_pdf_pages(self, book_id: int, token: Optional[str] = None) -> List[int]:
        resp, _ = await self._request_with_auth("GET", f"/api/v1/pdf/{book_id}/pages", token=token, retry_always=True)
        if resp.status_code == 200:
            return resp.json()
        return []

    async def get_magic_shelves(self, token: Optional[str] = None) -> List[Dict[str, Any]]:
        resp, _ = await self._request_with_auth("GET", "/api/v1/magic-shelves", token=token)
        if resp.status_code == 200:
            return resp.json()
        return []

    async def get_shelves(self, token: Optional[str] = None) -> List[Dict[str, Any]]:
        resp, _ = await self._request_with_auth("GET", "/api/v1/shelves", token=token)
        if resp.status_code == 200:
            return resp.json()
        return []

    async def get_shelf_books(self, shelf_id: Any, token: Optional[str] = None) -> List[Dict[str, Any]]:
        resp, _ = await self._request_with_auth("GET", f"/api/v1/shelves/{shelf_id}/books", token=token)
        if resp.status_code == 200:
            return resp.json()
        return []

    async def get_user_favorite_book_ids(
        self, user_id: int, token: Optional[str] = None, force: bool = False
    ) -> List[int]:
        now = time.time()
        if not force and user_id in self._user_favorites_cache:
            cache_ts, cached_ids = self._user_favorites_cache[user_id]
            if now - cache_ts < 30.0:
                return list(cached_ids)

        if not token:
            return []

        def _extract_ids(items: Any) -> List[int]:
            ids: List[int] = []
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, int):
                        ids.append(it)
                    elif isinstance(it, str) and it.isdigit():
                        ids.append(int(it))
                    elif isinstance(it, dict):
                        b_id = it.get("id") or it.get("bookId")
                        if b_id is not None:
                            try:
                                ids.append(int(b_id))
                            except (ValueError, TypeError):
                                pass
            return ids

        async def _find_in_shelves(shelves_list: List[Dict[str, Any]]) -> Tuple[bool, List[int]]:
            for s in shelves_list:
                if str(s.get("name", "")).strip().lower() == "favorites":
                    books = s.get("books") or s.get("items") or s.get("bookIds")
                    if books:
                        return True, _extract_ids(books)
                    if "id" in s:
                        shelf_books = await self.get_shelf_books(s["id"], token=token)
                        return True, _extract_ids(shelf_books)
                    return True, []
            return False, []

        fav_ids: List[int] = []
        found_shelf = False

        # 1. Check /api/v1/shelves
        try:
            shelves = await self.get_shelves(token=token)
            found_shelf, fav_ids = await _find_in_shelves(shelves)
        except Exception as e:
            logger.debug(f"Error checking Grimmory shelves for user {user_id}: {e}")

        # 2. Fallback to /api/v1/magic-shelves
        if not found_shelf or not fav_ids:
            try:
                magic_shelves = await self.get_magic_shelves(token=token)
                _, extracted = await _find_in_shelves(magic_shelves)
                if extracted:
                    fav_ids = extracted
            except Exception as e:
                logger.debug(f"Error checking Grimmory magic-shelves for user {user_id}: {e}")

        # Deduplicate while preserving order
        deduped = list(dict.fromkeys(fav_ids))
        self._user_favorites_cache[user_id] = (now, deduped)
        return deduped

    def clear_user_favorites_cache(self, user_id: Optional[int] = None) -> None:
        if user_id is not None:
            self._user_favorites_cache.pop(user_id, None)
        else:
            self._user_favorites_cache.clear()

    def prune_caches(self) -> int:
        now = time.time()
        removed = 0
        for uid, (cache_ts, _) in list(self._user_favorites_cache.items()):
            if now - cache_ts >= 30.0:
                self._user_favorites_cache.pop(uid, None)
                removed += 1
        for bid, lock in list(self._book_write_locks.items()):
            if not lock.locked():
                self._book_write_locks.pop(bid, None)
                removed += 1
        return removed

    def _get_write_semaphore(self) -> asyncio.Semaphore:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        limit = max(1, int(getattr(settings, "grimmory_write_concurrency", 1) or 1))
        key = (loop, limit)
        if self._write_sem is None or self._write_sem_key != key:
            self._write_sem = asyncio.Semaphore(limit)
            self._write_sem_key = key
        return self._write_sem

    def _get_book_write_lock(self, book_id: int) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._book_write_locks_loop is not loop:
            self._book_write_locks.clear()
            self._book_write_locks_loop = loop
        if len(self._book_write_locks) > 256:
            for bid, lck in list(self._book_write_locks.items()):
                if bid != book_id and not lck.locked():
                    self._book_write_locks.pop(bid, None)
        return self._book_write_locks.setdefault(book_id, asyncio.Lock())

    @asynccontextmanager
    async def _acquire_book_lock(self, book_id: Optional[int]) -> AsyncIterator[None]:
        if book_id is None:
            yield
            return
        lock = self._get_book_write_lock(book_id)
        async with lock:
            try:
                yield
            finally:
                if self._book_write_locks.get(book_id) is lock and not lock.locked():
                    self._book_write_locks.pop(book_id, None)

    async def _write_with_retry(
        self,
        method: str,
        url: str,
        *,
        token: Optional[str] = None,
        retry_always: bool = False,
        book_id: Optional[int] = None,
        max_retries: int = 2,
        base_delay: float = 0.35,
        pace: bool = True,
        **kwargs: Any,
    ) -> Tuple[httpx.Response, str]:
        """
        Executes a mutating HTTP request against Grimmory through the global write
        semaphore (and optional per-book lock), pacing consecutive writes and retrying
        transient MariaDB SnapshotIsolation / lock / timeout conflicts with jittered backoff.
        """
        total_attempts = 1 + max(0, int(max_retries))
        delay_ms = max(0, int(getattr(settings, "grimmory_write_delay_ms", 0) or 0))
        min_gap_s = delay_ms / 1000.0

        async with self._acquire_book_lock(book_id):
            for attempt in range(total_attempts):
                sem = self._get_write_semaphore()
                resp: Optional[httpx.Response] = None
                auth_token = ""
                caught_exc: Optional[Exception] = None
                async with sem:
                    if pace and min_gap_s > 0 and self._last_write_end_ts > 0:
                        elapsed = time.monotonic() - self._last_write_end_ts
                        remaining = min_gap_s - elapsed
                        if remaining > 0:
                            await asyncio.sleep(remaining)
                    try:
                        resp, auth_token = await self._request_with_auth(
                            method,
                            url,
                            token=token,
                            retry_always=retry_always,
                            **kwargs,
                        )
                    except Exception as exc:
                        caught_exc = exc
                    finally:
                        self._last_write_end_ts = time.monotonic()

                if caught_exc is not None:
                    retryable, reason = _is_transient_write_conflict(exc=caught_exc)
                    if retryable and (attempt + 1) < total_attempts:
                        delay = (
                            base_delay * (2 ** attempt) + random.uniform(0.0, base_delay * 0.25)
                            if base_delay > 0
                            else 0.0
                        )
                        logger.warning(
                            f"Grimmory write conflict on {method} {url} ({reason}), "
                            f"attempt {attempt + 1}/{total_attempts}; retrying in {delay:.2f}s"
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    raise caught_exc

                assert resp is not None
                if resp.status_code < 400:
                    return resp, auth_token

                retryable, reason = _is_transient_write_conflict(resp=resp)
                if retryable and (attempt + 1) < total_attempts:
                    delay = (
                        base_delay * (2 ** attempt) + random.uniform(0.0, base_delay * 0.25)
                        if base_delay > 0
                        else 0.0
                    )
                    logger.warning(
                        f"Grimmory write conflict on {method} {url} ({reason}), "
                        f"attempt {attempt + 1}/{total_attempts}; retrying in {delay:.2f}s"
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue

                return resp, auth_token

        raise RuntimeError(f"Exhausted write retries for {method} {url}")

    # ---------------- Streaming & Media ----------------

    async def stream_thumbnail(self, book_id: int, token: Optional[str] = None) -> Optional[bytes]:
        """Fetch thumbnail bytes from Grimmory via the dedicated media HTTP pool."""
        eff_token = None if (settings.sync_username and settings.sync_password) else token
        for path in [f"/api/v1/media/book/{book_id}/thumbnail", f"/api/v1/media/book/{book_id}/cover"]:
            try:
                resp, _ = await self._request_with_auth(
                    "GET",
                    path,
                    token=eff_token,
                    retry_always=True,
                    http_client=self._media_http_client,
                    retry_delay=0.3,
                    retry_transient_status=True,
                )
                if resp.status_code == 200 and resp.content:
                    return resp.content
            except Exception as e:
                logger.debug(f"Failed fetching thumbnail at {path}: {e}")
        return None

    async def stream_page_image(self, book_id: int, page_number: int, token: Optional[str] = None) -> Optional[bytes]:
        eff_token = None if (settings.sync_username and settings.sync_password) else token
        path = f"/api/v1/media/book/{book_id}/cbx/pages/{page_number}"
        resp, _ = await self._request_with_auth(
            "GET",
            path,
            token=eff_token,
            retry_always=True,
            http_client=self._media_http_client,
            retry_delay=0.3,
            retry_transient_status=True,
        )
        if resp.status_code == 200:
            return resp.content
        return None

    async def download_book_stream(self, book_id: int, token: Optional[str] = None) -> httpx.Response:
        auth_token = token or await self.get_sync_token()
        req = self._http_client.build_request("GET", f"/api/v1/books/{book_id}/download", headers=self._headers(auth_token))
        resp = await self._http_client.send(req, stream=True)
        if resp.status_code in (401, 403):
            await resp.aclose()
            new_token, used_cached = await self._refresh_token_after_auth_failure(auth_token)
            req = self._http_client.build_request("GET", f"/api/v1/books/{book_id}/download", headers=self._headers(new_token))
            resp = await self._http_client.send(req, stream=True)
            if resp.status_code in (401, 403) and used_cached:
                await resp.aclose()
                auth_token = await self.get_sync_token(force=True, failed_token=new_token)
                req = self._http_client.build_request("GET", f"/api/v1/books/{book_id}/download", headers=self._headers(auth_token))
                resp = await self._http_client.send(req, stream=True)
        resp.raise_for_status()
        return resp

    async def download_book_bytes(self, book_id: int, token: Optional[str] = None) -> bytes:
        resp, _ = await self._request_with_auth("GET", f"/api/v1/books/{book_id}/download", token=token, retry_always=True)
        resp.raise_for_status()
        return resp.content

    # ---------------- Metadata & Progress Updates ----------------

    async def update_book_metadata(
        self,
        book_id: int,
        metadata: Dict[str, Any],
        token: Optional[str] = None,
        clear_flags: Optional[Dict[str, bool]] = None,
    ) -> Dict[str, Any]:
        """Write metadata back to Grimmory preserving all other fields."""
        url = f"/api/v1/books/{book_id}/metadata?replaceMode=REPLACE_WHEN_PROVIDED"
        payload: Dict[str, Any] = {"metadata": metadata}
        if clear_flags:
            payload["clearFlags"] = clear_flags
        resp, _ = await self._write_with_retry(
            "PUT",
            url,
            token=token,
            retry_always=True,
            book_id=book_id,
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()

    async def get_book_facet(
        self,
        facet_name: str,
        token: Optional[str] = None,
    ) -> Optional[List[Tuple[str, int]]]:
        """
        Queries Grimmory's GET /api/v1/books/facets/{facetName} endpoint and returns
        exact `(value, count)` pairs for live taxonomy entries.
        Returns None when unsupported, unreachable, or non-200.
        """
        try:
            resp, _ = await self._request_with_auth(
                "GET",
                f"/api/v1/books/facets/{facet_name}",
                token=token,
                retry_always=True,
            )
        except Exception as exc:
            logger.debug(f"Grimmory get_book_facet('{facet_name}') failed: {exc}")
            return None

        if resp.status_code != 200:
            logger.debug(
                f"Grimmory get_book_facet('{facet_name}') returned HTTP {resp.status_code}"
            )
            return None

        try:
            data = resp.json()
        except Exception as exc:
            logger.debug(f"Grimmory get_book_facet('{facet_name}') invalid JSON: {exc}")
            return None

        if not isinstance(data, dict):
            return None

        counts: Dict[str, int] = {}
        facets = data.get("facets")
        if isinstance(facets, list):
            for facet in facets:
                if not isinstance(facet, dict):
                    continue
                links = facet.get("links")
                if not isinstance(links, list):
                    continue
                for link in links:
                    if not isinstance(link, dict):
                        continue
                    val = str(link.get("value") or link.get("title") or "").strip()
                    if not val:
                        continue
                    props = link.get("properties") if isinstance(link.get("properties"), dict) else {}
                    raw_cnt = props.get("numberOfItems")
                    try:
                        cnt = max(1, int(raw_cnt)) if raw_cnt is not None else 1
                    except (TypeError, ValueError):
                        cnt = 1
                    counts[val] = counts.get(val, 0) + cnt
        return list(counts.items())

    async def consolidate_metadata(
        self,
        metadata_type: str,
        values_to_merge: List[str],
        target_values: List[str],
        token: Optional[str] = None,
    ) -> None:
        """
        Consolidates/renames taxonomy values upstream in Grimmory via
        POST /api/v1/books/metadata/manage/consolidate.
        """
        payload: Dict[str, Any] = {
            "metadataType": metadata_type,
            "targetValues": list(target_values),
            "valuesToMerge": list(values_to_merge),
            "selectAll": False,
            "selectionValid": True,
        }
        resp, _ = await self._write_with_retry(
            "POST",
            "/api/v1/books/metadata/manage/consolidate",
            token=token,
            retry_always=True,
            json=payload,
        )
        resp.raise_for_status()

    async def update_read_progress(self, progress_req: GrimmoryReadProgressRequest, token: Optional[str] = None) -> bool:
        """Update read progress for the specific authenticated user."""
        payload = progress_req.model_dump(exclude_none=True)
        resp, _ = await self._write_with_retry(
            "POST",
            "/api/v1/books/progress",
            token=token,
            book_id=progress_req.bookId,
            json=payload,
        )
        if resp.status_code not in (200, 204):
            logger.warning(f"Grimmory update_read_progress failed ({resp.status_code}): {resp.text[:200]}")
            return False
        return True

    async def update_read_status(self, book_ids: List[int], status: str, token: Optional[str] = None) -> bool:
        """Update read status ('READ', 'READING', 'UNREAD') for one or more books on Grimmory."""
        if not book_ids:
            return True
        payload = {"bookIds": book_ids, "status": status}
        resp, _ = await self._write_with_retry(
            "POST",
            "/api/v1/books/status",
            token=token,
            book_id=book_ids[0] if len(book_ids) == 1 else None,
            json=payload,
        )
        if resp.status_code not in (200, 204):
            logger.warning(f"Grimmory update_read_status({status}) failed ({resp.status_code}): {resp.text[:200]}")
            return False
        return True

    async def reset_read_progress(self, book_ids: List[int], token: Optional[str] = None) -> bool:
        """Reset read progress and status for the specific authenticated user."""
        if not book_ids:
            return True
        single_book_id = book_ids[0] if len(book_ids) == 1 else None
        resp, auth_token = await self._write_with_retry(
            "POST",
            "/api/v1/books/reset-progress?type=BOOKLORE",
            token=token,
            book_id=single_book_id,
            json=book_ids,
        )
        reset_ok = resp.status_code in (200, 204)
        if not reset_ok:
            logger.warning(f"Grimmory reset-progress failed ({resp.status_code}) for books {book_ids}: {resp.text[:200]}")
        # Also reset KOReader progress if present (best-effort)
        try:
            await self._write_with_retry(
                "POST",
                "/api/v1/books/reset-progress?type=KOREADER",
                token=auth_token,
                book_id=single_book_id,
                json=book_ids,
            )
        except Exception:
            pass
        # Ensure read status on Grimmory is also set to UNREAD
        status_ok = False
        try:
            status_ok = await self.update_read_status(book_ids, "UNREAD", token=auth_token)
        except Exception as e:
            logger.warning(f"Failed to reset read status to UNREAD for books {book_ids}: {e}")
        return reset_ok and status_ok

    async def create_reading_session(
        self,
        book_id: int,
        start_time: str,
        end_time: str,
        duration_seconds: int,
        book_type: str = "CBX",
        start_progress: float = 0.0,
        end_progress: float = 0.0,
        token: Optional[str] = None,
    ) -> bool:
        """Log a reading session for the authenticated user on Grimmory."""
        payload = {
            "bookId": book_id,
            "bookType": book_type,
            "startTime": start_time,
            "endTime": end_time,
            "durationSeconds": max(1, int(duration_seconds)),
            "startProgress": round(float(start_progress), 2),
            "endProgress": round(float(end_progress), 2),
            "progressDelta": round(float(end_progress) - float(start_progress), 2),
        }
        resp, _ = await self._write_with_retry(
            "POST",
            "/api/v1/reading-sessions",
            token=token,
            book_id=book_id,
            json=payload,
        )
        if resp.status_code not in (200, 201, 204):
            logger.warning(f"Grimmory create_reading_session failed ({resp.status_code}): {resp.text[:200]}")
            return False
        return True

    async def update_koreader_progress(
        self,
        document_hash: str,
        progress: str,
        percentage: float,
        token: Optional[str] = None,
        device: str = "grimmory-proxy",
        device_id: str = "grimmory-proxy",
    ) -> bool:
        """Update KOReader progress on Grimmory (best effort)."""
        payload = {
            "document": document_hash,
            "progress": progress,
            "percentage": percentage,
            "device": device,
            "device_id": device_id,
        }
        try:
            resp, _ = await self._write_with_retry(
                "PUT",
                "/api/koreader/syncs/progress",
                token=token,
                json=payload,
            )
            return resp.status_code in [200, 204]
        except Exception as e:
            logger.debug(f"Failed to update KOReader progress on Grimmory for {document_hash}: {e}")
            return False

    async def get_koreader_progress(
        self, document_hash: str, token: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Fetch KOReader progress from Grimmory for a given document hash."""
        try:
            resp, _ = await self._request_with_auth(
                "GET", f"/api/koreader/syncs/progress/{document_hash}", token=token
            )
            if resp.status_code == 200:
                return resp.json()
            return None
        except Exception as e:
            logger.debug(f"Failed to fetch KOReader progress from Grimmory for {document_hash}: {e}")
            return None


# Global Grimmory client instance
grimmory_client = GrimmoryClient(base_url=settings.grimmory_url)
