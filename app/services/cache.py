import asyncio
import hashlib
import logging
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple, Union

from app.config import settings

logger = logging.getLogger("grimmory_proxy.cache")

# Allowed characters for thumbnail cache file name components (no path separators or dots)
_SAFE_CACHE_NAME = re.compile(r"[A-Za-z0-9_\-]{1,200}")


class MemoryCache:
    def __init__(self, ttl: int = 300, max_items: int = 1000):
        self.ttl = ttl
        self.max_items = max_items
        self._cache: Dict[str, Tuple[float, Any]] = {}
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> Optional[Any]:
        async with self._lock:
            item = self._cache.get(key)
            if not item:
                return None
            expiry, val = item
            if time.time() > expiry:
                self._cache.pop(key, None)
                return None
            return val

    async def set(self, key: str, val: Any, custom_ttl: Optional[int] = None) -> None:
        async with self._lock:
            now = time.time()
            ttl = custom_ttl if custom_ttl is not None else self.ttl
            if len(self._cache) >= self.max_items:
                expired_keys = [k for k, (exp, _) in self._cache.items() if now > exp]
                for k in expired_keys:
                    self._cache.pop(k, None)
                while len(self._cache) >= self.max_items:
                    oldest_key = next(iter(self._cache))
                    self._cache.pop(oldest_key, None)
            self._cache[key] = (now + ttl, val)

    async def invalidate(self, key: str) -> None:
        async with self._lock:
            self._cache.pop(key, None)

    async def clear(self) -> None:
        async with self._lock:
            self._cache.clear()

    def prune_expired_sync(self) -> int:
        now = time.time()
        removed = 0
        for k, (exp, _) in list(self._cache.items()):
            if now > exp:
                self._cache.pop(k, None)
                removed += 1
        return removed


class DiskThumbnailCache:
    _TYPE_PREFIX_BOOK = hashlib.sha256(b"book").hexdigest() + "_"
    _TYPE_PREFIX_SERIES = hashlib.sha256(b"series").hexdigest() + "_"
    _TYPE_PREFIX_PAGE = hashlib.sha256(b"page").hexdigest() + "_"

    def __init__(self, base_dir: str, max_age_days: int = 30):
        self.base_dir = Path(base_dir)
        self.max_age_days = max(0, int(max_age_days))
        self._cached_count = 0
        self._cached_bytes = 0
        self._last_calc_time = 0.0
        self._resolved_for: Optional[Path] = None
        self._resolved_base: str = ""
        try:
            self.base_dir.mkdir(parents=True, exist_ok=True)
        except (PermissionError, OSError) as e:
            logger.debug(f"Could not pre-create thumbnail cache directory {self.base_dir}: {e}")

    @staticmethod
    def _safe_component(value: str) -> str:
        # Cryptographic hash prevents path traversal, eliminates special characters, and stops taint propagation
        return hashlib.sha256(str(value).encode("utf-8")).hexdigest()

    @classmethod
    def _filename(cls, item_type: str, item_id: str) -> str:
        id_str = str(item_id)
        if item_type == "page" and "_" in id_str:
            book_part, page_part = id_str.split("_", 1)
            return f"{cls._safe_component('page')}_{cls._safe_component(book_part)}_{cls._safe_component(page_part)}.jpg"
        return f"{cls._safe_component(item_type)}_{cls._safe_component(id_str)}.jpg"

    def _invalidate_size_cache(self) -> None:
        self._last_calc_time = 0.0

    def _get_base_resolved(self) -> str:
        if self._resolved_for != self.base_dir:
            self._resolved_base = os.path.realpath(str(self.base_dir))
            self._resolved_for = self.base_dir
            self._invalidate_size_cache()
        return self._resolved_base

    def _get_path(self, item_type: str, item_id: str) -> Path:
        filename = self._filename(item_type, str(item_id))
        base_path = self._get_base_resolved()
        full_path = os.path.join(base_path, filename)
        return Path(full_path)

    def get_mtime(self, item_type: str, item_id: str) -> Optional[float]:
        try:
            file_path = self._get_path(item_type, str(item_id))
            st = file_path.stat()
            if stat.S_ISREG(st.st_mode):
                return st.st_mtime
        except OSError:
            pass
        return None

    def get_thumbnail(
        self,
        item_type: str,
        item_id: str,
        max_age_days: Optional[int] = None,
    ) -> Optional[bytes]:
        try:
            file_path = self._get_path(item_type, str(item_id))
            try:
                st = file_path.stat()
            except OSError:
                return None
            if not stat.S_ISREG(st.st_mode):
                return None
            age_days = self.max_age_days if max_age_days is None else max(0, int(max_age_days))
            if age_days > 0 and (time.time() - st.st_mtime) > (age_days * 86400.0):
                try:
                    file_path.unlink()
                except OSError:
                    pass
                self._invalidate_size_cache()
                return None
            return file_path.read_bytes()
        except Exception as e:
            logger.warning(f"Error reading cached thumbnail: {e}")
        return None

    def save_thumbnail(self, item_type: str, item_id: str, data: bytes) -> None:
        try:
            file_path = self._get_path(item_type, str(item_id))
            self.base_dir.mkdir(parents=True, exist_ok=True)
            old_size: Optional[int] = None
            is_new = True
            if self._last_calc_time > 0:
                try:
                    old_size = file_path.stat().st_size
                    is_new = False
                except OSError:
                    old_size = None
                    is_new = True
            file_path.write_bytes(data)
            if self._last_calc_time > 0:
                if is_new:
                    self._cached_count += 1
                    self._cached_bytes += len(data)
                elif old_size is not None:
                    self._cached_bytes = max(0, self._cached_bytes + len(data) - old_size)
        except Exception as e:
            logger.warning(f"Error writing thumbnail to cache: {e}")

    def delete_thumbnail(self, item_type: str, item_id: str) -> bool:
        try:
            file_path = self._get_path(item_type, str(item_id))
            if os.path.isfile(file_path):
                file_path.unlink()
                self._invalidate_size_cache()
                return True
        except OSError as e:
            logger.debug(f"Error deleting cached thumbnail ({item_type}:{item_id}): {e}")
        return False

    def invalidate_if_older_than(self, item_type: str, item_id: str, min_timestamp: float) -> bool:
        try:
            file_path = self._get_path(item_type, str(item_id))
            try:
                st = file_path.stat()
            except OSError:
                return False
            if stat.S_ISREG(st.st_mode) and st.st_mtime < float(min_timestamp):
                file_path.unlink()
                self._invalidate_size_cache()
                return True
        except OSError as e:
            logger.debug(f"Error invalidating thumbnail ({item_type}:{item_id}): {e}")
        return False

    def invalidate_series(self, series_id: str) -> bool:
        return self.delete_thumbnail("series", str(series_id))

    def invalidate_books(
        self,
        book_ids: Iterable[Union[int, str]],
        series_ids: Optional[Iterable[str]] = None,
    ) -> int:
        removed = 0
        book_id_list = [str(bid) for bid in book_ids]
        for bid in book_id_list:
            if self.delete_thumbnail("book", bid):
                removed += 1
        if series_ids:
            for sid in series_ids:
                if sid and self.delete_thumbnail("series", str(sid)):
                    removed += 1
        if book_id_list and self.base_dir.exists():
            book_hashes = {self._safe_component(bid) for bid in book_id_list}
            try:
                base_resolved = self._get_base_resolved()
                with os.scandir(base_resolved) as entries:
                    for entry in entries:
                        if not (
                            entry.name.startswith(self._TYPE_PREFIX_PAGE)
                            and entry.name.endswith(".jpg")
                            and entry.is_file(follow_symlinks=False)
                        ):
                            continue
                        stem = entry.name[:-4]
                        parts = stem.split("_")
                        if len(parts) == 3 and parts[1] in book_hashes:
                            try:
                                os.unlink(entry.path)
                                removed += 1
                            except OSError as e:
                                logger.debug(f"Error deleting page thumbnail {entry.name}: {e}")
            except OSError as e:
                logger.debug(f"Error scanning page thumbnails for invalidation: {e}")
        if removed > 0:
            self._invalidate_size_cache()
        return removed

    def clear_all(self) -> Dict[str, Any]:
        removed = 0
        freed_bytes = 0
        remaining_count = 0
        remaining_bytes = 0
        if self.base_dir.exists():
            try:
                base_resolved = self._get_base_resolved()
                with os.scandir(base_resolved) as entries:
                    for entry in entries:
                        if not (entry.name.endswith(".jpg") and entry.is_file(follow_symlinks=False)):
                            continue
                        try:
                            size = entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            size = 0
                        try:
                            os.unlink(entry.path)
                            removed += 1
                            freed_bytes += size
                        except OSError as e:
                            logger.debug(f"Error deleting thumbnail {entry.name}: {e}")
                            remaining_count += 1
                            remaining_bytes += size
            except OSError as e:
                logger.warning(f"Error clearing thumbnail cache directory {self.base_dir}: {e}")
        self._cached_count = remaining_count
        self._cached_bytes = remaining_bytes
        self._last_calc_time = time.time()
        return {
            "removed": removed,
            "freed_bytes": freed_bytes,
            "remaining_count": remaining_count,
            "remaining_bytes": remaining_bytes,
        }

    def prune_stale(
        self,
        *,
        valid_book_ids: Optional[Iterable[Union[int, str]]] = None,
        valid_series_ids: Optional[Iterable[str]] = None,
        max_age_days: Optional[int] = None,
        now: Optional[float] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "removed": 0,
            "orphaned": 0,
            "expired": 0,
            "freed_bytes": 0,
            "remaining_count": 0,
            "remaining_bytes": 0,
            "dry_run": bool(dry_run),
        }
        if not self.base_dir.exists():
            return result

        now_ts = time.time() if now is None else float(now)
        eff_age_days = self.max_age_days if max_age_days is None else max(0, int(max_age_days))
        cutoff = (now_ts - eff_age_days * 86400.0) if eff_age_days > 0 else None

        valid_book_hashes = (
            {self._safe_component(str(bid)) for bid in valid_book_ids}
            if valid_book_ids is not None
            else None
        )
        valid_series_hashes = (
            {self._safe_component(str(sid)) for sid in valid_series_ids}
            if valid_series_ids is not None
            else None
        )

        removed = 0
        orphaned = 0
        expired = 0
        freed_bytes = 0
        remaining_count = 0
        remaining_bytes = 0

        try:
            base_resolved = self._get_base_resolved()
            with os.scandir(base_resolved) as entries:
                for entry in entries:
                    if not (entry.name.endswith(".jpg") and entry.is_file(follow_symlinks=False)):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                        size = st.st_size
                        mtime = st.st_mtime
                    except OSError:
                        continue

                    stem = entry.name[:-4]
                    reason: Optional[str] = None
                    if entry.name.startswith(self._TYPE_PREFIX_BOOK):
                        book_hash = stem[len(self._TYPE_PREFIX_BOOK):]
                        if valid_book_hashes is not None and book_hash not in valid_book_hashes:
                            reason = "orphaned"
                    elif entry.name.startswith(self._TYPE_PREFIX_SERIES):
                        series_hash = stem[len(self._TYPE_PREFIX_SERIES):]
                        if valid_series_hashes is not None and series_hash not in valid_series_hashes:
                            reason = "orphaned"
                    elif entry.name.startswith(self._TYPE_PREFIX_PAGE):
                        rest = stem[len(self._TYPE_PREFIX_PAGE):]
                        parts = rest.split("_")
                        if len(parts) == 2:
                            if valid_book_hashes is not None and parts[0] not in valid_book_hashes:
                                reason = "orphaned"
                        elif valid_book_hashes is not None:
                            # Legacy 2-segment page_<combined_hash>.jpg cannot be mapped back to a book_id
                            reason = "orphaned"
                    elif valid_book_hashes is not None and valid_series_hashes is not None:
                        reason = "orphaned"

                    if reason is None and cutoff is not None and mtime < cutoff:
                        reason = "expired"

                    if reason is not None:
                        if dry_run:
                            removed += 1
                            freed_bytes += size
                            if reason == "orphaned":
                                orphaned += 1
                            else:
                                expired += 1
                        else:
                            try:
                                os.unlink(entry.path)
                                removed += 1
                                freed_bytes += size
                                if reason == "orphaned":
                                    orphaned += 1
                                else:
                                    expired += 1
                            except OSError as e:
                                logger.debug(f"Error pruning stale thumbnail {entry.name}: {e}")
                                remaining_count += 1
                                remaining_bytes += size
                    else:
                        remaining_count += 1
                        remaining_bytes += size
        except OSError as e:
            logger.warning(f"Error pruning thumbnail cache directory {self.base_dir}: {e}")

        if not dry_run:
            self._cached_count = remaining_count
            self._cached_bytes = remaining_bytes
            self._last_calc_time = time.time()

        return {
            "removed": removed,
            "orphaned": orphaned,
            "expired": expired,
            "freed_bytes": freed_bytes,
            "remaining_count": remaining_count,
            "remaining_bytes": remaining_bytes,
            "dry_run": bool(dry_run),
        }

    def get_cache_size(self) -> Tuple[int, int]:
        """Returns (count of files, total bytes) cached with a 300-second TTL."""
        now = time.time()
        if self._last_calc_time > 0 and (now - self._last_calc_time) < 300.0:
            return self._cached_count, self._cached_bytes

        count = 0
        total_bytes = 0
        try:
            if self.base_dir.exists():
                with os.scandir(self.base_dir) as entries:
                    for entry in entries:
                        if entry.name.endswith(".jpg") and entry.is_file(follow_symlinks=False):
                            count += 1
                            try:
                                total_bytes += entry.stat().st_size
                            except OSError:
                                pass
        except Exception as e:
            logger.debug(f"Error calculating thumbnail cache size: {e}")

        self._cached_count = count
        self._cached_bytes = total_bytes
        self._last_calc_time = now
        return count, total_bytes


async def cleanup_stale_thumbnails(
    db: Any,
    cache: Optional[DiskThumbnailCache] = None,
    *,
    max_age_days: Optional[int] = None,
    skip_orphan_check_if_empty_db: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    target_cache = cache if cache is not None else thumbnail_cache
    active_book_ids, active_series_ids = await db.get_active_thumbnail_targets()
    if skip_orphan_check_if_empty_db and not active_book_ids:
        valid_books: Optional[Iterable[Union[int, str]]] = None
        valid_series: Optional[Iterable[str]] = None
    else:
        valid_books = active_book_ids
        valid_series = active_series_ids
    return await asyncio.to_thread(
        target_cache.prune_stale,
        valid_book_ids=valid_books,
        valid_series_ids=valid_series,
        max_age_days=max_age_days,
        dry_run=dry_run,
    )


memory_cache = MemoryCache(ttl=settings.cache_ttl)
thumbnail_cache = DiskThumbnailCache(
    base_dir=settings.thumbnails_dir,
    max_age_days=settings.thumbnail_cache_max_age_days,
)
