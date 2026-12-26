from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import html
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

_VOL_CLEAN_RE = re.compile(
    r"(?i)(?:[\s,:\-–—]+(?:vol(?:ume)?\.?|v\.?|band|bd\.?|tome|part|pt\.?|book|ch(?:apter)?\.?|#)\s*\d+(?:\.\d+)?|\s*\((?:light novel|novel|manga|comic|digital|ebook)\)|\s*\[(?:light novel|novel|manga|comic|digital|ebook)\])+$"
)
_VOL_NUM_RE = re.compile(
    r"(?i)(?:vol(?:ume)?\.?|v\.?|band|bd\.?|tome|part|pt\.?|book|#)\s*(\d+(?:\.\d+)?)\b"
)
_TRAILING_NUM_RE = re.compile(r"(?:^|\s)(\d{1,3}(?:\.\d+)?)\s*$")
_NON_ALNUM_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_BR_TAG_RE = re.compile(r"(?i)<\s*(?:br\s*/?|/p\s*|p\s*)>")
_PURE_ISBN_RE = re.compile(r"^[0-9]{9}[0-9Xx]$|^(?:978|979)[0-9]{10}$")
_WEBLINK_SPLIT_RE = re.compile(r"[\s,;]+")


def extract_weblink_tokens_from_book_raw(raw: Any) -> List[str]:
    """
    Extracts cleaned URL/identifier tokens from a Grimmory book's ComicInfo.xml
    Web Link (`metadata.comicMetadata.webLink`) or related web/external URL fields.
    """
    if not isinstance(raw, dict):
        return []
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else raw
    if not isinstance(meta, dict):
        return []
    comic_meta = meta.get("comicMetadata") if isinstance(meta.get("comicMetadata"), dict) else {}
    comic_info = meta.get("comicInfo") if isinstance(meta.get("comicInfo"), dict) else {}

    candidates = (
        comic_meta.get("webLink"),
        comic_info.get("web"),
        meta.get("webLink"),
        meta.get("web"),
        meta.get("externalUrl"),
    )
    tokens: List[str] = []
    for raw_val in candidates:
        if not raw_val:
            continue
        text = str(raw_val).strip()
        if not text:
            continue
        for tok in _WEBLINK_SPLIT_RE.split(text):
            cleaned = tok.strip("<>[]()'\"")
            if cleaned:
                tokens.append(cleaned)
    return tokens


def clean_isbn(raw: Any) -> str:
    """Extracts and validates an ISBN-10 or ISBN-13 string; returns empty string if invalid."""
    cleaned = "".join(ch for ch in str(raw or "") if ch.isdigit() or ch in ("x", "X")).upper()
    if _PURE_ISBN_RE.match(cleaned):
        return cleaned
    return ""


def strip_html_text(text: str) -> str:
    """Normalizes HTML snippets/entities to clean plain text."""
    if not text:
        return ""
    cleaned = _BR_TAG_RE.sub("\n", str(text))
    cleaned = _TAG_STRIP_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.replace("\r\n", "\n").splitlines()]
    joined = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def clean_search_title(raw_title: str) -> str:
    """Strips trailing volume markers and format tags for cleaner upstream searches."""
    cur = str(raw_title or "").strip()
    if not cur:
        return ""
    prev = None
    while cur and cur != prev:
        prev = cur
        cur = _VOL_CLEAN_RE.sub("", cur).strip(" -–—:,")
    return _WHITESPACE_RE.sub(" ", cur).strip() or str(raw_title).strip()


_FORMAT_TAG_RE = re.compile(
    r"(?i)\s*(?:\((?:light novel|novel|manga|comic|digital|ebook)\)|\[(?:light novel|novel|manga|comic|digital|ebook)\])\s*$"
)


def extract_volume_number(raw_title: str, fallback_number: Optional[float] = None) -> Optional[float]:
    """Extracts a volume number from title text, falling back to DB `number` when sensible."""
    text = str(raw_title or "")
    matches = _VOL_NUM_RE.findall(text)
    if matches:
        try:
            return float(matches[-1])
        except ValueError:
            pass
    stripped = _FORMAT_TAG_RE.sub("", text).strip()
    m_trail = _TRAILING_NUM_RE.search(stripped)
    if m_trail:
        try:
            return float(m_trail.group(1))
        except ValueError:
            pass
    if fallback_number is not None and fallback_number > 0:
        return float(fallback_number)
    return None


def _normalize_match_text(text: str) -> str:
    lowered = _NON_ALNUM_RE.sub(" ", str(text or "").lower())
    return _WHITESPACE_RE.sub(" ", lowered).strip()


def compute_title_similarity(query: str, titles: Iterable[str]) -> float:
    """Computes normalized 0.0-1.0 title similarity blending SequenceMatcher and token overlap."""
    q_norm = _normalize_match_text(clean_search_title(query) or query)
    q_raw_norm = _normalize_match_text(query)
    if not q_norm and not q_raw_norm:
        return 0.0

    best = 0.0
    q_tokens = set(q_norm.split())
    for raw_cand in titles:
        c_norm = _normalize_match_text(raw_cand)
        if not c_norm:
            continue
        if c_norm == q_norm or c_norm == q_raw_norm:
            return 1.0
        seq_ratio = max(
            SequenceMatcher(None, q_norm, c_norm).ratio() if q_norm else 0.0,
            SequenceMatcher(None, q_raw_norm, c_norm).ratio() if q_raw_norm else 0.0,
        )
        c_tokens = set(c_norm.split())
        if q_tokens and c_tokens:
            jaccard = len(q_tokens & c_tokens) / len(q_tokens | c_tokens)
            contain_bonus = 0.9 if (q_tokens <= c_tokens or c_tokens <= q_tokens) else 0.0
        else:
            jaccard = 0.0
            contain_bonus = 0.0
        score = max(seq_ratio * 0.65 + jaccard * 0.35, min(0.95, contain_bonus * 0.5 + seq_ratio * 0.5))
        if score > best:
            best = score
    return round(min(1.0, max(0.0, best)), 4)


@dataclass
class MetadataCandidate:
    """Normalized metadata proposal returned by an upstream metadata provider."""

    provider: str
    external_id: str
    url: str
    title: str
    series_name: Optional[str] = None
    volume_number: Optional[float] = None
    authors: List[str] = field(default_factory=list)
    publisher: str = ""
    language: str = ""
    description: str = ""
    tags: List[str] = field(default_factory=list)
    genres: List[str] = field(default_factory=list)
    moods: List[str] = field(default_factory=list)
    published_date: str = ""
    isbn: str = ""
    age_rating: Optional[int] = None
    content_rating: Optional[str] = None
    confidence: float = 0.0
    match_type: str = "series"
    extra: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.isbn:
            self.isbn = clean_isbn(self.isbn) or str(self.isbn).replace("-", "").strip()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "external_id": self.external_id,
            "url": self.url,
            "title": self.title,
            "series_name": self.series_name,
            "volume_number": self.volume_number,
            "authors": list(self.authors),
            "publisher": self.publisher,
            "language": self.language,
            "description": self.description,
            "tags": list(self.tags),
            "genres": list(self.genres),
            "moods": list(self.moods),
            "published_date": self.published_date,
            "isbn": self.isbn,
            "age_rating": self.age_rating,
            "content_rating": self.content_rating,
            "confidence": self.confidence,
            "match_type": self.match_type,
            "extra": dict(self.extra) if self.extra else {},
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MetadataCandidate":
        return cls(
            provider=str(data.get("provider") or ""),
            external_id=str(data.get("external_id") or ""),
            url=str(data.get("url") or ""),
            title=str(data.get("title") or ""),
            series_name=data.get("series_name"),
            volume_number=data.get("volume_number"),
            authors=list(data.get("authors") or []),
            publisher=str(data.get("publisher") or ""),
            language=str(data.get("language") or ""),
            description=str(data.get("description") or ""),
            tags=list(data.get("tags") or []),
            genres=list(data.get("genres") or []),
            moods=list(data.get("moods") or []),
            published_date=str(data.get("published_date") or ""),
            isbn=str(data.get("isbn") or ""),
            age_rating=data.get("age_rating"),
            content_rating=data.get("content_rating"),
            confidence=float(data.get("confidence") or 0.0),
            match_type=str(data.get("match_type") or "series"),
            extra=dict(data.get("extra") or {}),
        )


class BaseMetadataProvider(ABC):
    """Abstract interface implemented by every metadata mapping site provider."""

    name: str = ""
    label: str = ""
    url_prefixes: Tuple[str, ...] = ()
    domain_hint: str = ""
    supported_target_types: Tuple[str, ...] = ("series", "book")
    default_enabled: bool = False
    manual_search_order: int = 100
    supports_series_volume_mapping: bool = False
    supports_weblink_autolink: bool = False
    weblink_host_patterns: Tuple[str, ...] = ()
    weblink_default_enabled: bool = True
    weblink_label_hint: str = ""
    weblink_legacy_setting: str = ""

    def _get_rate_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        lock = getattr(self, "_rate_lock", None)
        if lock is None or getattr(self, "_rate_lock_loop", None) is not loop:
            lock = asyncio.Lock()
            self._rate_lock = lock
            self._rate_lock_loop = loop
        return lock

    async def close(self) -> None:
        """Optional async cleanup hook invoked on service shutdown."""
        return None

    @staticmethod
    def parse_url_info(url: str) -> Optional[Tuple[str, str]]:
        """Optional helper returning `(kind, external_id)` for volume-mappable providers."""
        return None

    async def fetch_series_entries(self, series_url: str) -> Dict[str, Any]:
        """Optional helper returning series metadata + volume/chapter entries."""
        raise NotImplementedError(
            f"Provider '{self.name}' does not support series-to-volume mapping"
        )

    def is_series_volume_mapping_url(self, url: str) -> bool:
        """Returns True when `url` is a series URL supported for per-volume mapping."""
        if not self.supports_series_volume_mapping or not url:
            return False
        info = self.parse_url_info(str(url))
        if info is not None:
            return info[0] == "series"
        return "/series/" in str(url).lower()

    def get_weblink_host_patterns(self) -> List[str]:
        """Returns SQL LIKE host/substring patterns used to pre-filter ComicInfo Web Link candidates."""
        return [str(p).strip() for p in (self.weblink_host_patterns or ()) if str(p).strip()]

    def check_weblink_ready(self) -> Tuple[bool, str, str]:
        """Returns `(is_ready, reason_code, human_message)` for Web Link auto-linking."""
        return (True, "", "")

    def normalize_weblink_url(self, url: str) -> Optional[str]:
        """Normalizes a candidate Web Link token into a canonical provider URL, or None if unmatched."""
        raw = str(url or "").strip()
        return raw if raw and self.supports_url(raw) else None

    def extract_weblink_external_id(self, url: str) -> Optional[str]:
        """Extracts the provider's external ID from a normalized Web Link URL, if applicable."""
        return None

    def extract_weblink_url_from_book_raw(self, raw: Any) -> Optional[str]:
        """Extracts and normalizes the first matching provider URL from a book's raw metadata."""
        for cleaned in extract_weblink_tokens_from_book_raw(raw):
            norm = self.normalize_weblink_url(cleaned)
            if norm:
                return norm
        return None

    @classmethod
    def descriptor(cls) -> Dict[str, Any]:
        """Serializable metadata describing this provider's UI label and capabilities."""
        return {
            "name": cls.name,
            "label": cls.label or cls.name,
            "url_prefixes": list(cls.url_prefixes),
            "domain_hint": cls.domain_hint,
            "supported_target_types": list(cls.supported_target_types),
            "default_enabled": bool(cls.default_enabled),
            "manual_search_order": int(cls.manual_search_order),
            "supports_series_volume_mapping": bool(cls.supports_series_volume_mapping),
            "supports_weblink_autolink": bool(cls.supports_weblink_autolink),
            "weblink_default_enabled": bool(cls.weblink_default_enabled),
            "weblink_label_hint": str(cls.weblink_label_hint or ""),
        }

    @abstractmethod
    def supports_url(self, url: str) -> bool:
        """Returns True if this provider can directly fetch `url`."""

    @abstractmethod
    async def search(
        self,
        query: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        """Searches the provider and returns candidates ordered by confidence DESC."""

    @abstractmethod
    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        """Fetches full metadata from a provider URL."""
