import asyncio
import hashlib
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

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
    def __init__(self, base_dir: str):
        self.base_dir = Path(base_dir)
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

    def _get_base_resolved(self) -> str:
        if self._resolved_for != self.base_dir:
            self._resolved_base = os.path.realpath(str(self.base_dir))
            self._resolved_for = self.base_dir
        return self._resolved_base

    def _get_path(self, item_type: str, item_id: str) -> Path:
        filename = f"{self._safe_component(item_type)}_{self._safe_component(item_id)}.jpg"
        base_path = self._get_base_resolved()
        full_path = os.path.join(base_path, filename)
        return Path(full_path)

    def get_thumbnail(self, item_type: str, item_id: str) -> Optional[bytes]:
        try:
            file_path = self._get_path(item_type, str(item_id))
            if os.path.isfile(file_path):
                return file_path.read_bytes()
        except Exception as e:
            logger.warning(f"Error reading cached thumbnail: {e}")
        return None

    def save_thumbnail(self, item_type: str, item_id: str, data: bytes) -> None:
        try:
            file_path = self._get_path(item_type, str(item_id))
            self.base_dir.mkdir(parents=True, exist_ok=True)
            is_new = not file_path.exists()
            file_path.write_bytes(data)
            if self._last_calc_time > 0 and is_new:
                self._cached_count += 1
                self._cached_bytes += len(data)
        except Exception as e:
            logger.warning(f"Error writing thumbnail to cache: {e}")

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


memory_cache = MemoryCache(ttl=settings.cache_ttl)
thumbnail_cache = DiskThumbnailCache(base_dir=settings.thumbnails_dir)
