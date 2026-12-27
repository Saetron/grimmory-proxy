import asyncio
import ctypes
import gc
import logging
import os
from pathlib import Path
import resource
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple, Union

logger = logging.getLogger("grimmory_proxy.memory")

_MALLCTL_ARENAS_ALL = 4096

_LIBC = None
_MALLCTL = None
if sys.platform.startswith("linux"):
    try:
        _LIBC = ctypes.CDLL("libc.so.6")
    except Exception:
        _LIBC = None
    try:
        _proc = ctypes.CDLL(None)
        _mallctl_fn = getattr(_proc, "mallctl", None)
        if _mallctl_fn is not None:
            _mallctl_fn.argtypes = [
                ctypes.c_char_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
            ]
            _mallctl_fn.restype = ctypes.c_int
            _MALLCTL = _mallctl_fn
    except Exception:
        _MALLCTL = None

_last_gc_status: Dict[str, Any] = {
    "last_run_at": None,
    "collected": 0,
    "trimmed": False,
    "allocator": "system",
    "rss_before_mb": None,
    "rss_after_mb": None,
    "pruned": {},
}


def detect_allocator() -> str:
    """Return the active native allocator name ('jemalloc', 'glibc', or 'system')."""
    if _MALLCTL is not None:
        return "jemalloc"
    if _LIBC is not None:
        return "glibc"
    return "system"


def _purge_allocator_memory() -> Tuple[bool, str]:
    """Purge free arenas back to the OS via jemalloc mallctl or glibc malloc_trim."""
    if _MALLCTL is not None:
        try:
            rc = _MALLCTL(f"arena.{_MALLCTL_ARENAS_ALL}.purge".encode("ascii"), None, None, None, 0)
            try:
                _MALLCTL(f"arena.{_MALLCTL_ARENAS_ALL}.decay".encode("ascii"), None, None, None, 0)
            except Exception:
                pass
            if rc == 0:
                return True, "jemalloc"
        except Exception as e:
            logger.debug(f"jemalloc mallctl purge error: {e}")

    if _LIBC is not None:
        try:
            _LIBC.malloc_trim(0)
            return True, "glibc"
        except Exception as e:
            logger.debug(f"malloc_trim(0) error: {e}")

    return False, "system"


def advise_file_dontneed(path: Union[str, Path]) -> bool:
    """Hint to the Linux kernel to drop cold page cache entries for `path`."""
    if not sys.platform.startswith("linux"):
        return False
    if not hasattr(os, "posix_fadvise") or not hasattr(os, "POSIX_FADV_DONTNEED"):
        return False
    p = Path(path)
    if not p.is_file():
        return False
    fd: Optional[int] = None
    try:
        fd = os.open(str(p), os.O_RDONLY)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        return True
    except Exception as e:
        logger.debug(f"posix_fadvise(DONTNEED) skipped for {p}: {e}")
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_kv_int_file(path: Path) -> Dict[str, int]:
    data: Dict[str, int] = {}
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            parts = line.split()
            if len(parts) >= 2:
                try:
                    data[parts[0].rstrip(":")] = int(parts[1])
                except ValueError:
                    continue
    return data


def get_process_memory_breakdown(status_path: str = "/proc/self/status") -> Dict[str, Optional[float]]:
    """Return VmRSS, RssAnon, RssFile, and RssShmem in MiB parsed from /proc/self/status."""
    if sys.platform.startswith("linux") or status_path != "/proc/self/status":
        p = Path(status_path)
        if p.is_file():
            try:
                kv = _read_kv_int_file(p)
                def _mib(key: str) -> Optional[float]:
                    val = kv.get(key)
                    return round(val / 1024.0, 1) if val is not None else None
                return {
                    "rss_mb": _mib("VmRSS"),
                    "rss_anon_mb": _mib("RssAnon"),
                    "rss_file_mb": _mib("RssFile"),
                    "rss_shmem_mb": _mib("RssShmem"),
                }
            except Exception:
                pass
    return {
        "rss_mb": get_process_rss_mb(),
        "rss_anon_mb": None,
        "rss_file_mb": None,
        "rss_shmem_mb": None,
    }


def get_container_memory_stats(
    cgroup_v2_dir: str = "/sys/fs/cgroup",
    cgroup_v1_dir: str = "/sys/fs/cgroup/memory",
) -> Dict[str, Optional[float]]:
    """Return container cgroup memory breakdown in MiB (supports cgroup v2 and v1)."""
    empty: Dict[str, Optional[float]] = {
        "docker_usage_mb": None,
        "total_mb": None,
        "file_cache_mb": None,
        "active_file_mb": None,
        "inactive_file_mb": None,
        "anon_mb": None,
    }
    mb = 1048576.0

    v2_root = Path(cgroup_v2_dir)
    v2_cur = v2_root / "memory.current"
    v2_stat = v2_root / "memory.stat"
    if v2_cur.is_file() and v2_stat.is_file():
        try:
            current = int(v2_cur.read_text(encoding="utf-8").strip())
            st = _read_kv_int_file(v2_stat)
            inactive_file = st.get("inactive_file", 0)
            active_file = st.get("active_file", 0)
            file_cache = st.get("file", active_file + inactive_file)
            anon = st.get("anon", 0)
            return {
                "docker_usage_mb": round(max(0, current - inactive_file) / mb, 1),
                "total_mb": round(current / mb, 1),
                "file_cache_mb": round(file_cache / mb, 1),
                "active_file_mb": round(active_file / mb, 1),
                "inactive_file_mb": round(inactive_file / mb, 1),
                "anon_mb": round(anon / mb, 1),
            }
        except Exception:
            pass

    v1_root = Path(cgroup_v1_dir)
    v1_cur = v1_root / "memory.usage_in_bytes"
    v1_stat = v1_root / "memory.stat"
    if v1_cur.is_file() and v1_stat.is_file():
        try:
            current = int(v1_cur.read_text(encoding="utf-8").strip())
            st = _read_kv_int_file(v1_stat)
            inactive_file = st.get("total_inactive_file", st.get("inactive_file", 0))
            active_file = st.get("total_active_file", st.get("active_file", 0))
            file_cache = st.get("total_cache", st.get("cache", active_file + inactive_file))
            anon = st.get("total_rss", st.get("rss", 0))
            return {
                "docker_usage_mb": round(max(0, current - inactive_file) / mb, 1),
                "total_mb": round(current / mb, 1),
                "file_cache_mb": round(file_cache / mb, 1),
                "active_file_mb": round(active_file / mb, 1),
                "inactive_file_mb": round(inactive_file / mb, 1),
                "anon_mb": round(anon / mb, 1),
            }
        except Exception:
            pass

    return empty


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
        "providers": 0,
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

    try:
        main_mod = sys.modules.get("app.main")
        mapping_svc = getattr(main_mod, "metadata_mapping_service", None) if main_mod is not None else None
        if mapping_svc is not None and hasattr(mapping_svc, "providers"):
            prov_pruned = 0
            for prov in mapping_svc.providers.values():
                prune_fn = getattr(prov, "prune_caches", None)
                if callable(prune_fn):
                    prov_pruned += int(prune_fn() or 0)
            pruned["providers"] = prov_pruned
    except Exception as e:
        logger.debug(f"Error pruning metadata provider caches: {e}")

    return pruned


def release_memory(
    clear_caches: bool = True,
    max_image_age_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Prune stale/volatile in-memory caches, trigger full Python garbage collection,
    and instruct the active allocator (jemalloc mallctl purge/decay or glibc malloc_trim)
    to release unused heap memory back to the operating system.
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

    trimmed, allocator = _purge_allocator_memory()

    rss_after_mb = get_process_rss_mb()
    result = {
        "collected": collected,
        "trimmed": trimmed,
        "allocator": allocator,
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
    """Return live RSS, allocator/cgroup breakdown, GC telemetry, and in-memory cache sizes."""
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
    cookie_sessions = 0
    api_key_sessions = 0
    try:
        from app.services import auth as auth_mod
        active_sessions = len(auth_mod._active_sessions)
        cookie_sessions = len(auth_mod._cookie_sessions)
        api_key_sessions = len(auth_mod._api_key_sessions)
    except Exception:
        pass

    progress_locks = 0
    book_meta_cache = 0
    try:
        from app.routers import komga_books
        progress_locks = len(komga_books._page_progress_locks)
        book_meta_cache = len(komga_books._book_meta_cache)
    except Exception:
        pass

    db_pool: Dict[str, Any] = {"enabled": False, "idle": 0, "max_size": 0}
    if db is not None and hasattr(db, "get_pool_stats"):
        try:
            db_pool = db.get_pool_stats()
        except Exception:
            pass

    breakdown = get_process_memory_breakdown()
    container = get_container_memory_stats()

    return {
        "rss_mb": breakdown["rss_mb"],
        "rss_anon_mb": breakdown["rss_anon_mb"],
        "rss_file_mb": breakdown["rss_file_mb"],
        "allocator": detect_allocator(),
        "container": container,
        "gc_thresholds": list(gc.get_threshold()),
        "gc_counts": list(gc.get_count()),
        "gc_interval_minutes": int(settings.memory_gc_interval_minutes or 0),
        "last_gc": dict(_last_gc_status),
        "caches": {
            "image_cache": img_stats,
            "memory_cache_items": mem_cache_items,
            "active_sessions": active_sessions,
            "cookie_sessions": cookie_sessions,
            "api_key_sessions": api_key_sessions,
            "progress_locks": progress_locks,
            "book_meta_cache": book_meta_cache,
            "db_pool": db_pool,
        },
    }


_last_thumbnail_cleanup_monotonic: float = 0.0
_THUMBNAIL_CLEANUP_INTERVAL_SECONDS: float = 3600.0


async def start_memory_gc_loop(db: Any) -> None:
    """
    Periodically checkpoint SQLite WAL (passive), prune stale in-memory caches,
    run full cyclic garbage collection, and trim glibc heap arenas.
    """
    global _last_thumbnail_cleanup_monotonic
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
                await db.prune_expired_proxy_sessions()
            except Exception as e:
                logger.debug(f"Periodic GC proxy session prune skipped: {e}")

            if (time.monotonic() - _last_thumbnail_cleanup_monotonic) >= _THUMBNAIL_CLEANUP_INTERVAL_SECONDS:
                try:
                    from app.services.cache import cleanup_stale_thumbnails

                    thumb_res = await cleanup_stale_thumbnails(db, skip_orphan_check_if_empty_db=True)
                    _last_thumbnail_cleanup_monotonic = time.monotonic()
                    if int(thumb_res.get("removed", 0)) > 0:
                        logger.info(
                            f"Periodic GC thumbnail cleanup: removed={thumb_res.get('removed', 0)} "
                            f"(orphaned={thumb_res.get('orphaned', 0)}, expired={thumb_res.get('expired', 0)}, "
                            f"freed={thumb_res.get('freed_bytes', 0) / 1024.0:.1f} KB)"
                        )
                except Exception as e:
                    logger.debug(f"Periodic GC thumbnail cleanup skipped: {e}")

            try:
                await db.checkpoint("PASSIVE", close_idle_pool=True)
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
