from app.services.metadata_providers.amazon import AmazonProvider
from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_search_title,
    compute_title_similarity,
    extract_volume_number,
    extract_weblink_tokens_from_book_raw,
    strip_html_text,
)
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
from app.services.metadata_providers.registry import (
    build_providers,
    get_default_provider_names,
    get_provider_descriptors,
    get_provider_domain_hints,
    get_provider_labels,
    get_provider_names,
    get_provider_url_prefixes,
    get_registered_provider_classes,
    get_series_volume_mapping_provider_names,
    get_weblink_autolink_provider_names,
    register_provider,
    unregister_provider,
)

__all__ = [
    "AmazonProvider",
    "BaseMetadataProvider",
    "BookWalkerDumpManager",
    "BookWalkerProvider",
    "GoogleBooksProvider",
    "HanashiMediaProvider",
    "JNovelClubProvider",
    "JncNinaProvider",
    "KoakumaProvider",
    "MangaBakaDumpManager",
    "MangaBakaProvider",
    "MangaPassionProvider",
    "MetadataCandidate",
    "NhentaiProvider",
    "OpenLibraryProvider",
    "build_providers",
    "clean_search_title",
    "compute_title_similarity",
    "extract_volume_number",
    "extract_weblink_tokens_from_book_raw",
    "get_default_provider_names",
    "get_provider_descriptors",
    "get_provider_domain_hints",
    "get_provider_labels",
    "get_provider_names",
    "get_provider_url_prefixes",
    "get_registered_provider_classes",
    "get_series_volume_mapping_provider_names",
    "get_weblink_autolink_provider_names",
    "register_provider",
    "strip_html_text",
    "unregister_provider",
]
