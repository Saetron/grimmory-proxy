import asyncio
import ctypes
import gc
import logging
import resource
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger("grimmory_proxy.memory")

_LIBC = None
if sys.platform.startswith("linux"):
    try:
        _LIBC = ctypes.CDLL("libc.so.6")
    except Exception:
        _LIBC = None

_last_gc_status: Dict[str, Any] = {
    "last_run_at": None,
    "collected": 0,
    "trimmed": False,
    "rss_before_mb": None,
    "rss_after_mb": None,
    "pruned": {},
}


def get_process_rss_mb() -> Optional[float]:
    """Return current process RSS in MiB (Linux /proc/self/status, fallback to ru_maxrss)."""
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return round(int(parts[1]) / 1024.0, 1)
        except Exception:
            pass
    try:
        max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
        return round(float(max_rss) / divisor, 1)
    except Exception:
        return None


def configure_gc() -> None:
    """Tune Python cyclic GC thresholds so gen-2 sweeps run more frequently."""
    try:
        gc.set_threshold(700, 10, 5)
    except Exception as e:
        logger.debug(f"gc.set_threshold error: {e}")


def prune_in_memory_caches(
    clear_image_cache: bool = False,
    max_image_age_seconds: Optional[float] = None,
) -> Dict[str, int]:
    """Prune expired/stale entries from in-memory caches and registries."""
    pruned: Dict[str, int] = {
        "image_pages": 0,
        "memory_cache": 0,
        "auth": 0,
        "favorites": 0,
        "progress_locks": 0,
    }

    try:
        from app.services.image_compressor import image_compressor

        if clear_image_cache:
            before = int(image_compressor.memory_cache.get_stats().get("item_count", 0))
            image_compressor.clear_cache()
            pruned["image_pages"] = before
        elif max_image_age_seconds is not None:
            pruned["image_pages"] = int(image_compressor.memory_cache.prune_older_than(max_image_age_seconds))
    except Exception as e:
        logger.debug(f"Error pruning image compression cache: {e}")

    try:
        from app.services.cache import memory_cache

        pruned["memory_cache"] = int(memory_cache.prune_expired_sync())
    except Exception as e:
        logger.debug(f"Error pruning memory_cache: {e}")

    try:
        from app.services.auth import AuthService

        pruned["auth"] = int(AuthService.prune_stale_state())
    except Exception as e:
        logger.debug(f"Error pruning auth state: {e}")

    try:
        from app.clients.grimmory import grimmory_client

        pruned["favorites"] = int(grimmory_client.prune_caches())
    except Exception as e:
        logger.debug(f"Error pruning favorites cache: {e}")

    try:
        from app.routers.komga_books import prune_page_progress_locks

        pruned["progress_locks"] = int(prune_page_progress_locks())
    except Exception as e:
        logger.debug(f"Error pruning page progress locks: {e}")

    return pruned


def release_memory(
    clear_caches: bool = True,
    max_image_age_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Prune stale/volatile in-memory caches, trigger full Python garbage collection,
    and instruct glibc malloc (on Linux / Docker containers) to release unused heap
    memory back to the operating system via malloc_trim(0).
    """
    rss_before_mb = get_process_rss_mb()
    pruned = prune_in_memory_caches(
        clear_image_cache=clear_caches,
        max_image_age_seconds=max_image_age_seconds,
    )

    collected = 0
    try:
        collected = gc.collect(2)
        if collected > 0:
            collected += gc.collect()
    except Exception as e:
        logger.debug(f"gc.collect(2) error: {e}")

    trimmed = False
    if _LIBC is not None:
        try:
            _LIBC.malloc_trim(0)
            trimmed = True
        except Exception as e:
            logger.debug(f"malloc_trim(0) error: {e}")

    rss_after_mb = get_process_rss_mb()
    result = {
        "collected": collected,
        "trimmed": trimmed,
        "rss_before_mb": rss_before_mb,
        "rss_after_mb": rss_after_mb,
        "pruned": pruned,
    }
    _last_gc_status.update({
        "last_run_at": datetime.now(timezone.utc).isoformat(),
        **result,
    })
    return result


def get_memory_telemetry(db: Any = None) -> Dict[str, Any]:
    """Return live RSS, GC state, last GC run telemetry, and in-memory cache sizes."""
    from app.config import settings

    img_stats: Dict[str, Any] = {"type": settings.image_cache_type, "item_count": 0, "total_bytes": 0, "hits": 0, "misses": 0}
    try:
        from app.services.image_compressor import image_compressor
        img_stats = image_compressor.get_cache_stats()
    except Exception:
        pass

    mem_cache_items = 0
    try:
        from app.services.cache import memory_cache
        mem_cache_items = len(memory_cache._cache)
    except Exception:
        pass

    active_sessions = 0
    try:
        from app.services import auth as auth_mod
        active_sessions = len(auth_mod._active_sessions)
    except Exception:
        pass

    progress_locks = 0
    try:
        from app.routers import komga_books
        progress_locks = len(komga_books._page_progress_locks)
    except Exception:
        pass

    db_pool: Dict[str, Any] = {"enabled": False, "idle": 0, "max_size": 0}
    if db is not None and hasattr(db, "get_pool_stats"):
        try:
            db_pool = db.get_pool_stats()
        except Exception:
            pass

    return {
        "rss_mb": get_process_rss_mb(),
        "gc_thresholds": list(gc.get_threshold()),
        "gc_counts": list(gc.get_count()),
        "gc_interval_minutes": int(settings.memory_gc_interval_minutes or 0),
        "last_gc": dict(_last_gc_status),
        "caches": {
            "image_cache": img_stats,
            "memory_cache_items": mem_cache_items,
            "active_sessions": active_sessions,
            "progress_locks": progress_locks,
            "db_pool": db_pool,
        },
    }


async def start_memory_gc_loop(db: Any) -> None:
    """
    Periodically checkpoint SQLite WAL (passive), prune stale in-memory caches,
    run full cyclic garbage collection, and trim glibc heap arenas.
    """
    from app.config import settings

    while True:
        try:
            interval_minutes = int(settings.memory_gc_interval_minutes or 0)
            if interval_minutes <= 0:
                await asyncio.sleep(60)
                continue

            await asyncio.sleep(interval_minutes * 60)
            current_interval = int(settings.memory_gc_interval_minutes or 0)
            if current_interval <= 0:
                continue

            try:
                await db.checkpoint("PASSIVE")
            except Exception as e:
                logger.debug(f"Periodic GC WAL checkpoint skipped: {e}")

            idle_age = max(300.0, float(current_interval * 60))
            result = release_memory(clear_caches=False, max_image_age_seconds=idle_age)
            rss_before = result.get("rss_before_mb")
            rss_after = result.get("rss_after_mb")
            collected = int(result.get("collected") or 0)
            pruned_total = sum((result.get("pruned") or {}).values())
            dropped = (
                (rss_before - rss_after)
                if (rss_before is not None and rss_after is not None)
                else 0.0
            )
            msg = (
                f"Periodic GC: collected={collected}, pruned={pruned_total} {result.get('pruned')}, "
                f"trimmed={result.get('trimmed')}, rss={rss_before}->{rss_after} MiB"
            )
            if dropped >= 5.0 or collected >= 100 or pruned_total > 0:
                logger.info(msg)
            else:
                logger.debug(msg)
        except asyncio.CancelledError:
            logger.info("Periodic memory GC loop cancelled")
            break
        except Exception as e:
            logger.warning(f"Error in periodic memory GC loop: {e}")
            await asyncio.sleep(60)
