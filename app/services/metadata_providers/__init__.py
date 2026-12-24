from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_search_title,
    compute_title_similarity,
    extract_volume_number,
    strip_html_text,
)
from app.services.metadata_providers.bookwalker import BookWalkerDumpManager, BookWalkerProvider
from app.services.metadata_providers.googlebooks import GoogleBooksProvider
from app.services.metadata_providers.hanashi import HanashiMediaProvider
from app.services.metadata_providers.jnovel import JNovelClubProvider
from app.services.metadata_providers.koakuma import KoakumaProvider
from app.services.metadata_providers.mangabaka import MangaBakaDumpManager, MangaBakaProvider
from app.services.metadata_providers.mangapassion import MangaPassionProvider
from app.services.metadata_providers.openlibrary import OpenLibraryProvider

__all__ = [
    "BaseMetadataProvider",
    "BookWalkerDumpManager",
    "BookWalkerProvider",
    "GoogleBooksProvider",
    "HanashiMediaProvider",
    "JNovelClubProvider",
    "KoakumaProvider",
    "MangaBakaDumpManager",
    "MangaBakaProvider",
    "MangaPassionProvider",
    "MetadataCandidate",
    "OpenLibraryProvider",
    "clean_search_title",
    "compute_title_similarity",
    "extract_volume_number",
    "strip_html_text",
]
