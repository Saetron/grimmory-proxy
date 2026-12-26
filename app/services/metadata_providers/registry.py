"""Single-source-of-truth registry for metadata providers and their capabilities."""

from typing import Any, Dict, List, Optional, Tuple, Type

from app.services.metadata_providers.amazon import AmazonProvider
from app.services.metadata_providers.base import BaseMetadataProvider
from app.services.metadata_providers.bookwalker import BookWalkerDumpManager, BookWalkerProvider
from app.services.metadata_providers.googlebooks import GoogleBooksProvider
from app.services.metadata_providers.hanashi import HanashiMediaProvider
from app.services.metadata_providers.jncnina import JncNinaProvider
from app.services.metadata_providers.jnovel import JNovelClubProvider
from app.services.metadata_providers.koakuma import KoakumaProvider
from app.services.metadata_providers.mangabaka import MangaBakaDumpManager, MangaBakaProvider
from app.services.metadata_providers.mangapassion import MangaPassionProvider
from app.services.metadata_providers.nhentai import NhentaiProvider
from app.services.metadata_providers.openlibrary import OpenLibraryProvider

_PROVIDER_REGISTRY: Dict[str, Type[BaseMetadataProvider]] = {}


def register_provider(provider_cls: Type[BaseMetadataProvider]) -> Type[BaseMetadataProvider]:
    """Registers a `BaseMetadataProvider` subclass in canonical order."""
    key = str(getattr(provider_cls, "name", "") or "").strip().lower()
    if not key:
        raise ValueError(f"Metadata provider class {provider_cls!r} must define a non-empty `name`")
    _PROVIDER_REGISTRY[key] = provider_cls
    return provider_cls


def unregister_provider(name: str) -> Optional[Type[BaseMetadataProvider]]:
    """Removes a provider from the registry by name (primarily for test teardown)."""
    key = str(name or "").strip().lower()
    return _PROVIDER_REGISTRY.pop(key, None)


# Built-in providers registered in canonical display/fallback order.
for _builtin_cls in (
    MangaBakaProvider,
    JNovelClubProvider,
    BookWalkerProvider,
    HanashiMediaProvider,
    JncNinaProvider,
    MangaPassionProvider,
    OpenLibraryProvider,
    GoogleBooksProvider,
    AmazonProvider,
    KoakumaProvider,
    NhentaiProvider,
):
    register_provider(_builtin_cls)


def get_registered_provider_classes() -> Tuple[Type[BaseMetadataProvider], ...]:
    return tuple(_PROVIDER_REGISTRY.values())


def get_provider_names() -> Tuple[str, ...]:
    return tuple(_PROVIDER_REGISTRY.keys())


def get_default_provider_names() -> Tuple[str, ...]:
    return tuple(k for k, cls in _PROVIDER_REGISTRY.items() if bool(getattr(cls, "default_enabled", False)))


def get_provider_labels() -> Dict[str, str]:
    return {k: str(getattr(cls, "label", "") or k) for k, cls in _PROVIDER_REGISTRY.items()}


def get_provider_url_prefixes() -> Tuple[str, ...]:
    prefixes: List[str] = ["http://", "https://"]
    seen = {"http://", "https://"}
    for cls in _PROVIDER_REGISTRY.values():
        for raw_prefix in getattr(cls, "url_prefixes", ()) or ():
            p = str(raw_prefix or "").strip().lower()
            if p and p not in seen:
                seen.add(p)
                prefixes.append(p)
    return tuple(prefixes)


def get_provider_domain_hints() -> Tuple[str, ...]:
    hints: List[str] = []
    seen = set()
    for cls in _PROVIDER_REGISTRY.values():
        hint = str(getattr(cls, "domain_hint", "") or "").strip()
        if hint and hint.lower() not in seen:
            seen.add(hint.lower())
            hints.append(hint)
    return tuple(hints)


def get_series_volume_mapping_provider_names() -> Tuple[str, ...]:
    return tuple(
        k for k, cls in _PROVIDER_REGISTRY.items() if bool(getattr(cls, "supports_series_volume_mapping", False))
    )


def get_weblink_autolink_provider_names() -> Tuple[str, ...]:
    return tuple(
        k for k, cls in _PROVIDER_REGISTRY.items() if bool(getattr(cls, "supports_weblink_autolink", False))
    )


def get_provider_descriptors() -> List[Dict[str, Any]]:
    return [cls.descriptor() for cls in _PROVIDER_REGISTRY.values()]


def build_providers(
    mangabaka_manager: Optional[MangaBakaDumpManager] = None,
    bookwalker_manager: Optional[BookWalkerDumpManager] = None,
) -> Dict[str, BaseMetadataProvider]:
    """Instantiates every registered metadata provider using shared dump managers where needed."""
    instances: Dict[str, BaseMetadataProvider] = {}
    mb_inst: Optional[MangaBakaProvider] = None

    if "mangabaka" in _PROVIDER_REGISTRY:
        mb_cls = _PROVIDER_REGISTRY["mangabaka"]
        if mb_cls is MangaBakaProvider or issubclass(mb_cls, MangaBakaProvider):
            mb_inst = mb_cls(dump_manager=mangabaka_manager)
        else:
            mb_inst = mb_cls()  # type: ignore[assignment]
        instances["mangabaka"] = mb_inst

    for key, cls in _PROVIDER_REGISTRY.items():
        if key in instances:
            continue
        if key == "bookwalker" and (cls is BookWalkerProvider or issubclass(cls, BookWalkerProvider)):
            instances[key] = cls(
                mangabaka_provider=mb_inst,
                dump_manager=bookwalker_manager,
            )
        else:
            instances[key] = cls()

    return instances
