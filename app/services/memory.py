import ctypes
import gc
import logging
import sys

logger = logging.getLogger("grimmory_proxy.memory")

_LIBC = None
if sys.platform.startswith("linux"):
    try:
        _LIBC = ctypes.CDLL("libc.so.6")
    except Exception:
        _LIBC = None


def release_memory(clear_caches: bool = True) -> None:
    """
    Triggers full Python garbage collection, optionally clears volatile in-memory image caches,
    and instructs the C memory allocator (glibc malloc on Linux / Docker containers)
    to release unused heap memory back to the operating system via malloc_trim(0).
    """
    if clear_caches:
        try:
            from app.services.image_compressor import image_compressor
            image_compressor.clear_cache()
        except Exception as e:
            logger.debug(f"Error clearing image compression cache during memory release: {e}")

    try:
        gc.collect(2)
    except Exception as e:
        logger.debug(f"gc.collect(2) error: {e}")

    if _LIBC is not None:
        try:
            _LIBC.malloc_trim(0)
        except Exception as e:
            logger.debug(f"malloc_trim(0) error: {e}")
