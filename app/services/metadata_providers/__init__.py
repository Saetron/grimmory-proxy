from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_search_title,
    compute_title_similarity,
    extract_volume_number,
    strip_html_text,
)
from app.services.metadata_providers.bookwalker import BookWalkerDumpManager, BookWalkerProvider
from app.services.metadata_providers.jnovel import JNovelClubProvider
from app.services.metadata_providers.koakuma import KoakumaProvider
from app.services.metadata_providers.mangabaka import MangaBakaDumpManager, MangaBakaProvider

__all__ = [
    "BaseMetadataProvider",
    "BookWalkerDumpManager",
    "BookWalkerProvider",
    "JNovelClubProvider",
    "KoakumaProvider",
    "MangaBakaDumpManager",
    "MangaBakaProvider",
    "MetadataCandidate",
    "clean_search_title",
    "compute_title_similarity",
    "extract_volume_number",
    "strip_html_text",
]
