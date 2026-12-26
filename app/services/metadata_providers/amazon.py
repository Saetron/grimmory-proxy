import asyncio
import html as _html
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.services.metadata_providers.base import (
    BaseMetadataProvider,
    MetadataCandidate,
    clean_isbn,
    clean_search_title,
    compute_title_similarity,
    extract_volume_number,
)

logger = logging.getLogger("grimmory_proxy.providers.amazon")

SUPPORTED_AMAZON_DOMAINS: Tuple[str, ...] = (
    "amazon.com",
    "amazon.de",
    "amazon.co.uk",
    "amazon.co.jp",
    "amazon.fr",
    "amazon.es",
    "amazon.it",
    "amazon.ca",
    "amazon.com.au",
    "amazon.nl",
    "amazon.se",
    "amazon.pl",
    "amazon.com.br",
)
_AMAZON_DOMAIN_SET = frozenset(SUPPORTED_AMAZON_DOMAINS)

_AMAZON_ACCEPT_LANG: Dict[str, str] = {
    "amazon.com": "en-US,en;q=0.9",
    "amazon.de": "de-DE,de;q=0.9,en;q=0.8",
    "amazon.co.uk": "en-GB,en;q=0.9",
    "amazon.co.jp": "ja-JP,ja;q=0.9,en;q=0.8",
    "amazon.fr": "fr-FR,fr;q=0.9,en;q=0.8",
    "amazon.es": "es-ES,es;q=0.9,en;q=0.8",
    "amazon.it": "it-IT,it;q=0.9,en;q=0.8",
    "amazon.ca": "en-CA,en;q=0.9,fr-CA;q=0.7",
    "amazon.com.au": "en-AU,en;q=0.9",
    "amazon.nl": "nl-NL,nl;q=0.9,en;q=0.8",
    "amazon.se": "sv-SE,sv;q=0.9,en;q=0.8",
    "amazon.pl": "pl-PL,pl;q=0.9,en;q=0.8",
    "amazon.com.br": "pt-BR,pt;q=0.9,en;q=0.8",
}

_SHORTHAND_RE = re.compile(
    r"^amazon(?:\.([a-z]{2,3}(?:\.[a-z]{2})?))?:([A-Za-z0-9]{10})$",
    re.IGNORECASE,
)
_ASIN_PATH_RE = re.compile(
    r"/(?:dp|gp/product|gp/aw/d|exec/obidos/ASIN)/([A-Za-z0-9]{10})(?:[/?#]|$)",
    re.IGNORECASE,
)
_ASIN_ONLY_RE = re.compile(r"^[A-Za-z0-9]{10}$")
_BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\ufeff]")
_WS_RE = re.compile(r"\s+")
_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"(?i)<\s*(?:br\s*/?|/p\s*|p\s*)>")

_BOT_MARKERS = ("validatecaptcha", "opfcaptcha", "robot check", "sorry! something went wrong")

_LANG_MAP = {
    "english": "en",
    "englisch": "en",
    "anglais": "en",
    "inglés": "en",
    "inglese": "en",
    "英語": "en",
    "german": "de",
    "deutsch": "de",
    "allemand": "de",
    "alemán": "de",
    "tedesco": "de",
    "ドイツ語": "de",
    "french": "fr",
    "français": "fr",
    "francais": "fr",
    "französisch": "fr",
    "francés": "fr",
    "francese": "fr",
    "フランス語": "fr",
    "japanese": "ja",
    "japanisch": "ja",
    "japonais": "ja",
    "japonés": "ja",
    "giapponese": "ja",
    "日本語": "ja",
    "spanish": "es",
    "spanisch": "es",
    "español": "es",
    "espanol": "es",
    "espagnol": "es",
    "italian": "it",
    "italienisch": "it",
    "italiano": "it",
    "italien": "it",
    "portuguese": "pt",
    "portugiesisch": "pt",
    "português": "pt",
    "portugues": "pt",
    "dutch": "nl",
    "nederlands": "nl",
    "niederländisch": "nl",
    "polish": "pl",
    "polski": "pl",
    "polnisch": "pl",
    "chinese": "zh",
    "chinesisch": "zh",
    "chinois": "zh",
    "korean": "ko",
    "koreanisch": "ko",
    "coréen": "ko",
}

_MONTH_MAP = {
    # English
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
    # German
    "januar": 1, "jänner": 1,
    "februar": 2,
    "märz": 3, "maerz": 3, "mrz": 3,
    "mai": 5,
    "juni": 6,
    "juli": 7,
    "oktober": 10, "okt": 10,
    "dezember": 12, "dez": 12,
    # French
    "janvier": 1, "janv": 1,
    "février": 2, "fevrier": 2, "févr": 2, "fevr": 2,
    "mars": 3,
    "avril": 4, "avr": 4,
    "juin": 6,
    "juillet": 7, "juil": 7,
    "août": 8, "aout": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "décembre": 12, "decembre": 12, "déc": 12,
    # Spanish
    "enero": 1, "ene": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4, "abr": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8, "ago": 8,
    "septiembre": 9, "setiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12, "dic": 12,
    # Italian
    "gennaio": 1, "gen": 1,
    "febbraio": 2,
    "mar": 3,
    "aprile": 4,
    "maggio": 5, "mag": 5,
    "giugno": 6, "giu": 6,
    "luglio": 7, "lug": 7,
    "settembre": 9, "set": 9,
    "ottobre": 10, "ott": 10,
    "dicembre": 12,
}

_EXCLUDED_BYLINE_ROLES = frozenset({
    "herausgeber",
    "publisher",
    "verlag",
    "übersetzer",
    "ubersetzer",
    "translator",
    "traducteur",
    "traductrice",
    "editor",
    "redakteur",
    "narrator",
    "sprecher",
    "vorwort",
    "foreword",
    "introduction",
    "nachwort",
    "afterword",
    "contributor",
})

_GENERIC_GENRE_ROOTS = frozenset({
    "books",
    "bücher",
    "kindle store",
    "kindle-shop",
    "kindle ebooks",
    "ebooks",
    "livres",
    "libros",
    "libri",
    "本",
    "literature & fiction",
    "literatur & fiktion",
    "unterhaltungsliteratur",
    "geschenkbücher",
    "gift books",
    "boeken",
    "bøger",
    "böcker",
})


def _clean_text(raw: str) -> str:
    txt = _html.unescape(_TAG_RE.sub(" ", raw or ""))
    txt = _BIDI_RE.sub("", txt)
    return _WS_RE.sub(" ", txt).strip()


def _clean_description(raw_html: str) -> str:
    txt = _BR_RE.sub("\n", raw_html or "")
    txt = _html.unescape(_TAG_RE.sub("", txt))
    txt = _BIDI_RE.sub("", txt)
    # Remove common Amazon expander button labels
    txt = re.sub(r"(?im)^\s*(?:read more|read less|mehr lesen|weniger anzeigen|voir plus|voir moins)\s*$", "", txt)
    lines = [_WS_RE.sub(" ", ln).strip() for ln in txt.replace("\r\n", "\n").splitlines()]
    joined = "\n".join(ln for ln in lines if ln != "")
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def _dedupe_ci(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in items:
        s = str(raw or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def normalize_amazon_domain(raw: Any) -> str:
    txt = str(raw or "").strip().lower()
    if not txt:
        return "amazon.com"
    if txt.startswith(("http://", "https://")):
        txt = (urlparse(txt).netloc or "").lower()
    txt = txt.split("/")[0].split(":")[0]
    for prefix in ("www.", "smile.", "m."):
        if txt.startswith(prefix):
            txt = txt[len(prefix):]
    return txt if txt in _AMAZON_DOMAIN_SET else "amazon.com"


def _parse_localized_date(raw: str) -> str:
    text = _BIDI_RE.sub("", str(raw or "")).strip()
    if not text:
        return ""
    # ISO: 2026-12-15 or 2026/12/15
    m_iso = re.search(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", text)
    if m_iso:
        y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # Japanese: 2026年12月15日
    m_jp = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m_jp:
        y, mo, d = int(m_jp.group(1)), int(m_jp.group(2)), int(m_jp.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # Day Month Year: 15. Dezember 2026 / 15 Dec 2026 / 1. Okt. 2024 / 15 décembre 2026
    m_dmy = re.search(r"\b(\d{1,2})\.?\s+(?:de\s+)?([A-Za-zÀ-ÿ]+)\.?\s+(?:de\s+)?(\d{4})\b", text)
    if m_dmy:
        d = int(m_dmy.group(1))
        mo = _MONTH_MAP.get(m_dmy.group(2).lower())
        y = int(m_dmy.group(3))
        if mo and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # Month Day, Year: December 15, 2009 / Jan. 5, 2025
    m_mdy = re.search(r"\b([A-Za-zÀ-ÿ]+)\.?\s+(\d{1,2}),?\s+(\d{4})\b", text)
    if m_mdy:
        mo = _MONTH_MAP.get(m_mdy.group(1).lower())
        d = int(m_mdy.group(2))
        y = int(m_mdy.group(3))
        if mo and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # Year only fallback
    m_y = re.search(r"\b((?:19|20)\d{2})\b", text)
    if m_y:
        return m_y.group(1)
    return ""


def _parse_age_rating(raw: str) -> Optional[int]:
    txt = _clean_text(raw)
    if not txt:
        return None
    m = re.search(r"(\d{1,2})\s*(?:\+|years?|jahre?|ans|años|anni|and up|und älter|et plus|-)", txt, re.I)
    if m:
        val = int(m.group(1))
        if 3 <= val <= 21:
            return val
    return None


def _clean_publisher(raw: str) -> str:
    txt = _clean_text(raw)
    # Strip trailing edition / parenthetical publication date e.g. "Yen Press (December 15, 2009)"
    txt = re.sub(r"\s*\([^)]*\)\s*$", "", txt).strip()
    txt = re.sub(r"\s*;\s*.*$", "", txt).strip()
    return txt


def _clean_genre_label(raw: str) -> str:
    txt = _clean_text(raw)
    txt = re.sub(r"\s*\((?:Books|Bücher|Kindle Store|Kindle-Shop|Livres|Libros|Libri)\)\s*$", "", txt, flags=re.I).strip()
    return txt


class AmazonProvider(BaseMetadataProvider):
    """Metadata provider for Amazon book & Kindle product/series pages across regional storefronts."""

    name = "amazon"
    label = "Amazon"
    url_prefixes = ("amazon:",)
    domain_hint = "amazon.com / amazon.de"
    supported_target_types = ("series", "book")
    default_enabled = False
    manual_search_order = 55
    supports_series_volume_mapping = True

    def __init__(
        self,
        default_domain: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        min_request_interval: float = 1.0,
    ):
        self._default_domain = normalize_amazon_domain(default_domain) if default_domain else None
        self._client = http_client
        self._owns_client = http_client is None
        self._min_interval = min_request_interval
        self._last_req_ts = 0.0
        self._rate_lock: Optional[asyncio.Lock] = None
        self._rate_lock_loop: Any = None

    def _resolve_domain(self) -> str:
        if self._default_domain:
            return self._default_domain
        from app import config as _app_config

        return normalize_amazon_domain(getattr(_app_config.settings, "amazon_domain", "amazon.com"))

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(18.0, connect=8.0),
                follow_redirects=True,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def extract_domain_and_asin(self, url: str) -> Optional[Tuple[str, str]]:
        raw = str(url or "").strip()
        if not raw:
            return None
        m_short = _SHORTHAND_RE.match(raw)
        if m_short:
            tld = (m_short.group(1) or "").lower()
            asin = m_short.group(2).upper()
            domain = f"amazon.{tld}" if tld else self._resolve_domain()
            if domain not in _AMAZON_DOMAIN_SET:
                return None
            return (domain, asin)

        parsed = urlparse(raw)
        if not parsed.scheme and "/" in raw and "." in raw.split("/", 1)[0]:
            parsed = urlparse(f"https://{raw}")
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        host = (parsed.netloc or "").split(":")[0].lower()
        for prefix in ("www.", "smile.", "m."):
            if host.startswith(prefix):
                host = host[len(prefix):]
        if host not in _AMAZON_DOMAIN_SET:
            return None
        m_asin = _ASIN_PATH_RE.search(parsed.path or "")
        if not m_asin:
            return None
        return (host, m_asin.group(1).upper())

    def supports_url(self, url: str) -> bool:
        return self.extract_domain_and_asin(url) is not None

    @staticmethod
    def parse_url_info(url: str) -> Optional[Tuple[str, str]]:
        raw = str(url or "").strip()
        if not raw:
            return None
        m_short = _SHORTHAND_RE.match(raw)
        if m_short:
            tld = (m_short.group(1) or "").lower()
            asin = m_short.group(2).upper()
            domain = f"amazon.{tld}" if tld else "amazon.com"
            if domain not in _AMAZON_DOMAIN_SET:
                return None
            return ("dp", f"{domain}:{asin}")
        parsed = urlparse(raw)
        if not parsed.scheme and "/" in raw and "." in raw.split("/", 1)[0]:
            parsed = urlparse(f"https://{raw}")
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        host = (parsed.netloc or "").split(":")[0].lower()
        for prefix in ("www.", "smile.", "m."):
            if host.startswith(prefix):
                host = host[len(prefix):]
        if host not in _AMAZON_DOMAIN_SET:
            return None
        m_asin = _ASIN_PATH_RE.search(parsed.path or "")
        if not m_asin:
            return None
        return ("dp", f"{host}:{m_asin.group(1).upper()}")

    def is_series_volume_mapping_url(self, url: str) -> bool:
        # Amazon uses /dp/<ASIN> for both single books and series pages;
        # series detection happens from parsed HTML (`extra["is_series_page"]`).
        return False

    @staticmethod
    def _extract_series_child_entries(html_text: str, domain: str) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        seen_asins = set()
        for m in re.finditer(r'itemBookTitle_(\d+)[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html_text, re.S | re.I):
            pos_str, raw_href, raw_title = m.group(1), _html.unescape(m.group(2)), m.group(3)
            item_title = _clean_text(raw_title)
            if not item_title:
                continue
            m_asin = _ASIN_PATH_RE.search(raw_href)
            if not m_asin:
                continue
            child_asin = m_asin.group(1).upper()
            if child_asin in seen_asins:
                continue
            seen_asins.add(child_asin)
            vol_num = extract_volume_number(item_title)
            if vol_num is None:
                try:
                    vol_num = float(pos_str)
                except ValueError:
                    vol_num = None
            entries.append({
                "title": item_title,
                "url": f"https://www.{domain}/dp/{child_asin}",
                "number": vol_num,
                "kind": "volume",
                "asin": child_asin,
            })
        return entries

    async def fetch_series_entries(self, series_url: str) -> Dict[str, Any]:
        parsed = self.extract_domain_and_asin(series_url)
        if not parsed:
            raise ValueError(f"Unsupported Amazon URL: {series_url}")
        domain, asin = parsed
        html_text = await self._fetch_html(f"https://www.{domain}/dp/{asin}", domain)
        if not html_text:
            raise ValueError(f"Amazon series page not found: {series_url}")
        cand = self._parse_series_html(html_text, domain, asin, confidence=1.0)
        if cand is None or not cand.extra.get("is_series_page"):
            raise ValueError(f"URL does not appear to be an Amazon series page: {series_url}")
        return {
            "series_title": cand.title,
            "series_url": cand.url,
            "entries": list(cand.extra.get("child_entries") or []),
        }

    @staticmethod
    def _is_bot_challenge(resp: httpx.Response) -> bool:
        low = (resp.text or "").lower()
        if any(marker in low for marker in _BOT_MARKERS):
            return True
        if resp.status_code == 503 and ("api-services-support@amazon" in low or "automated access" in low):
            return True
        return False

    async def _fetch_html(self, url: str, domain: str, params: Optional[Dict[str, str]] = None) -> Optional[str]:
        client = self._ensure_client()
        headers = {
            "Accept-Language": _AMAZON_ACCEPT_LANG.get(domain, "en-US,en;q=0.9"),
        }
        async with self._get_rate_lock():
            wait_for = self._min_interval - (time.monotonic() - self._last_req_ts)
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            self._last_req_ts = time.monotonic()

        try:
            resp = await client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Amazon request failed for {domain}: {exc}") from exc

        if resp.status_code == 404:
            return None
        if self._is_bot_challenge(resp):
            raise RuntimeError(f"Amazon ({domain}) returned an anti-bot/CAPTCHA challenge.")
        if resp.status_code >= 400:
            raise RuntimeError(f"Amazon ({domain}) HTTP {resp.status_code}")
        return resp.text

    @staticmethod
    def _extract_authors(html_text: str) -> List[str]:
        m_byline = re.search(r'<div[^>]*id="bylineInfo"[^>]*>(.*?)</div>', html_text, re.S | re.I)
        if not m_byline:
            return []
        block = m_byline.group(1)
        primary: List[str] = []
        fallback_all: List[str] = []
        for span in re.findall(r'<span[^>]*class="[^"]*\bauthor\b[^"]*"[^>]*>(.*?)</span>\s*</span>', block, re.S | re.I):
            m_name = re.search(r'<a[^>]*>(.*?)</a>', span, re.S | re.I)
            if not m_name:
                continue
            name = _clean_text(m_name.group(1))
            if not name or name.startswith("&"):
                continue
            m_role = re.search(r'class="[^"]*a-color-secondary[^"]*"[^>]*>\s*\(([^)]+)\)', span, re.S | re.I)
            role = _clean_text(m_role.group(1)).lower() if m_role else ""
            fallback_all.append(name)
            if role and any(excl in role for excl in _EXCLUDED_BYLINE_ROLES):
                continue
            primary.append(name)
        return _dedupe_ci(primary or fallback_all)

    @staticmethod
    def _extract_rpi_attributes(html_text: str) -> Dict[str, str]:
        attrs: Dict[str, str] = {}
        for m in re.finditer(r'id="rpi-attribute-([^"]+)"[^>]*>', html_text, re.I):
            key = m.group(1).strip().lower()
            chunk = html_text[m.end() : m.end() + 2500]
            m_next = re.search(r'id="rpi-attribute-', chunk, re.I)
            if m_next:
                chunk = chunk[: m_next.start()]
            m_val = re.search(r'class="[^"]*rpi-attribute-value[^"]*"[^>]*>(.*?)</div>', chunk, re.S | re.I)
            if not m_val:
                continue
            val = _clean_text(m_val.group(1))
            if val:
                attrs[key] = val
        return attrs

    @staticmethod
    def _extract_detail_bullets(html_text: str) -> Dict[str, str]:
        bullets: Dict[str, str] = {}
        m_det = re.search(r'id="detailBullets_feature_div"[^>]*>(.*?)</ul>', html_text, re.S | re.I)
        if not m_det:
            return bullets
        for li in re.findall(r'<li[^>]*>(.*?)</li>', m_det.group(1), re.S | re.I):
            txt = _clean_text(li)
            if ":" not in txt:
                continue
            k, v = txt.split(":", 1)
            ck = k.strip().lower()
            cv = v.strip()
            if ck and cv:
                bullets[ck] = cv
        return bullets

    @staticmethod
    def _extract_genres(html_text: str) -> List[str]:
        genres: List[str] = []
        m_bc = re.search(r'id="wayfinding-breadcrumbs_feature_div"[^>]*>(.*?)</div>', html_text, re.S | re.I)
        if m_bc:
            for raw in re.findall(r'<a[^>]*>(.*?)</a>', m_bc.group(1), re.S | re.I):
                label = _clean_genre_label(raw)
                if label and label.lower() not in _GENERIC_GENRE_ROOTS:
                    genres.append(label)
        m_hrsr = re.search(r'class="[^"]*\bzg_hrsr\b[^"]*"[^>]*>(.*?)</ul>', html_text, re.S | re.I)
        if m_hrsr:
            for raw in re.findall(r'<a[^>]*>(.*?)</a>', m_hrsr.group(1), re.S | re.I):
                label = _clean_genre_label(raw)
                if label and label.lower() not in _GENERIC_GENRE_ROOTS:
                    genres.append(label)
        return _dedupe_ci(genres)

    @staticmethod
    def _extract_description(html_text: str) -> str:
        m_desc = re.search(r'id="bookDescription_feature_div"[^>]*>(.*?)</div>\s*</div>', html_text, re.S | re.I)
        if not m_desc:
            return ""
        return _clean_description(m_desc.group(1))

    @staticmethod
    def _pick_bullet(bullets: Dict[str, str], keys: Tuple[str, ...]) -> str:
        for k, v in bullets.items():
            if any(token in k for token in keys):
                return v
        return ""

    def _parse_series_html(
        self,
        html_text: str,
        domain: str,
        asin: str,
        confidence: float,
    ) -> Optional[MetadataCandidate]:
        m_title = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S | re.I)
        raw_title = _clean_text(m_title.group(1)) if m_title else ""
        series_title = re.sub(r"\s*\([^)]*(?:Serie|Series|Book Series)[^)]*\).*$", "", raw_title, flags=re.I).strip()
        series_title = re.sub(r"\s*(?:Kindle[- ]?(?:Ausgabe|Edition)|:\s*Amazon\.[a-z.]+).*$", "", series_title, flags=re.I).strip()
        if not series_title:
            return None

        child_entries = self._extract_series_child_entries(html_text, domain)
        child_items = [e["title"] for e in child_entries]

        return MetadataCandidate(
            provider=self.name,
            external_id=f"{domain}:{asin}",
            url=f"https://www.{domain}/dp/{asin}",
            title=series_title,
            series_name=series_title,
            authors=self._extract_authors(html_text),
            description=self._extract_description(html_text),
            genres=self._extract_genres(html_text),
            confidence=confidence,
            match_type="series",
            extra={
                "domain": domain,
                "asin": asin,
                "is_series_page": True,
                "child_count": len(child_entries),
                "child_titles": child_items[:20],
                "child_entries": child_entries,
            },
        )

    def _parse_product_html(
        self,
        html_text: str,
        domain: str,
        asin: str,
        confidence: float,
        target_type: str = "book",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        m_title = re.search(r'id="productTitle"[^>]*>(.*?)</span>', html_text, re.S | re.I)
        if not m_title:
            if "series-childAsin-item_" in html_text or "itemBookTitle_" in html_text:
                return self._parse_series_html(html_text, domain, asin, confidence)
            return None

        title = _clean_text(m_title.group(1))
        if not title:
            return None

        rpi = self._extract_rpi_attributes(html_text)
        bullets = self._extract_detail_bullets(html_text)

        raw_pub = rpi.get("book_details-publisher") or self._pick_bullet(bullets, ("herausgeber", "publisher", "verlag", "éditeur", "editorial", "editore"))
        publisher = _clean_publisher(raw_pub)

        raw_date = rpi.get("book_details-publication_date") or self._pick_bullet(
            bullets, ("erscheinungstermin", "publication date", "date de publication", "fecha de publicación", "data di pubblicazione")
        )
        published_date = _parse_localized_date(raw_date)

        raw_lang = (rpi.get("language") or self._pick_bullet(bullets, ("sprache", "language", "langue", "idioma", "lingua"))).strip().lower()
        language = _LANG_MAP.get(raw_lang, raw_lang if len(raw_lang) in (2, 3) else "")

        raw_isbn13 = rpi.get("book_details-isbn13") or self._pick_bullet(bullets, ("isbn-13", "isbn13"))
        raw_isbn10 = rpi.get("book_details-isbn10") or self._pick_bullet(bullets, ("isbn-10", "isbn10"))
        isbn = clean_isbn(raw_isbn13) or clean_isbn(raw_isbn10)

        raw_age = (
            rpi.get("book_details-customer_recommended_age")
            or rpi.get("book_details-reading_age")
            or self._pick_bullet(bullets, ("lesealter", "reading age", "empfohlenes alter", "âge de lecture"))
        )
        age_rating = _parse_age_rating(raw_age)

        raw_pages = (
            rpi.get("book_details-fiona_pages")
            or rpi.get("book_details-ebook_pages")
            or self._pick_bullet(bullets, ("seitenzahl", "print length", "nombre de pages", "longitud de impresión"))
        )
        m_pages = re.search(r"(\d+)", raw_pages)
        pages = int(m_pages.group(1)) if m_pages else None

        series_name = rpi.get("book_details-series") or ""
        if not series_name:
            series_bullet = self._pick_bullet(bullets, ("buch ", "book ", "livre ", "libro "))
            if series_bullet:
                series_name = _clean_text(series_bullet)

        authors = self._extract_authors(html_text)
        genres = self._extract_genres(html_text)
        description = self._extract_description(html_text)
        vol_num = extract_volume_number(title, fallback_number=volume_number)

        return MetadataCandidate(
            provider=self.name,
            external_id=f"{domain}:{asin}",
            url=f"https://www.{domain}/dp/{asin}",
            title=title,
            series_name=series_name or clean_search_title(title) or title,
            volume_number=vol_num,
            authors=authors,
            publisher=publisher,
            language=language,
            description=description,
            genres=genres,
            published_date=published_date,
            isbn=isbn,
            age_rating=age_rating,
            confidence=confidence,
            match_type="series" if target_type == "series" and not vol_num else "book",
            extra={
                "domain": domain,
                "asin": asin,
                "pages": pages,
                "isbn10": clean_isbn(raw_isbn10),
                "isbn13": clean_isbn(raw_isbn13),
            },
        )

    async def fetch_by_url(
        self,
        url: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
    ) -> Optional[MetadataCandidate]:
        parsed = self.extract_domain_and_asin(url)
        if not parsed:
            return None
        domain, asin = parsed
        html_text = await self._fetch_html(f"https://www.{domain}/dp/{asin}", domain)
        if not html_text:
            return None
        return self._parse_product_html(
            html_text,
            domain=domain,
            asin=asin,
            confidence=1.0,
            target_type=target_type,
            volume_number=volume_number,
        )

    async def search(
        self,
        query: str,
        target_type: str = "series",
        volume_number: Optional[float] = None,
        limit: int = 5,
    ) -> List[MetadataCandidate]:
        raw_q = str(query or "").strip()
        if not raw_q:
            return []
        domain = self._resolve_domain()

        isbn_q = clean_isbn(raw_q)
        if len(isbn_q) == 10 or _ASIN_ONLY_RE.match(raw_q):
            target_asin = (isbn_q or raw_q).upper()
            cand = await self.fetch_by_url(
                f"https://www.{domain}/dp/{target_asin}",
                target_type=target_type,
                volume_number=volume_number,
            )
            if cand:
                return [cand]

        search_q = isbn_q if len(isbn_q) == 13 else (clean_search_title(raw_q) or raw_q)
        html_text = await self._fetch_html(
            f"https://www.{domain}/s",
            domain,
            params={"k": search_q, "i": "stripbooks"},
        )
        if not html_text:
            return []

        cleaned_for_score = clean_search_title(raw_q) or raw_q
        scored: List[Tuple[float, str, str]] = []
        seen_asins = set()

        for block in re.split(r'data-component-type="s-search-result"', html_text)[1:]:
            m_asin = re.search(r'data-asin="([A-Z0-9]{10})"', block)
            if not m_asin:
                continue
            asin = m_asin.group(1).upper()
            if asin in seen_asins:
                continue
            seen_asins.add(asin)

            m_title = re.search(r"<h2[^>]*>.*?<span[^>]*>(.*?)</span>.*?</h2>", block, re.S | re.I)
            if not m_title:
                continue
            title = _clean_text(m_title.group(1))
            if not title:
                continue

            if len(isbn_q) == 13:
                sim = 0.95
            else:
                sim = compute_title_similarity(cleaned_for_score, [title])
                if volume_number is not None:
                    cand_vol = extract_volume_number(title)
                    if cand_vol is not None and abs(cand_vol - float(volume_number)) < 0.01:
                        sim = min(1.0, round(sim + 0.08, 4))
                if sim < 0.35:
                    continue
            scored.append((sim, asin, title))

        scored.sort(key=lambda tup: (-tup[0], tup[2].lower()))
        top_items = scored[: max(1, limit)]

        candidates: List[MetadataCandidate] = []
        for sim, asin, title in top_items:
            detail: Optional[MetadataCandidate] = None
            try:
                detail_html = await self._fetch_html(f"https://www.{domain}/dp/{asin}", domain)
                if detail_html:
                    detail = self._parse_product_html(
                        detail_html,
                        domain=domain,
                        asin=asin,
                        confidence=sim,
                        target_type=target_type,
                        volume_number=volume_number,
                    )
            except Exception as exc:
                logger.debug(f"Amazon detail fetch fallback for {domain}:{asin}: {exc}")
            if detail:
                candidates.append(detail)
            else:
                candidates.append(
                    MetadataCandidate(
                        provider=self.name,
                        external_id=f"{domain}:{asin}",
                        url=f"https://www.{domain}/dp/{asin}",
                        title=title,
                        series_name=clean_search_title(title) or title,
                        volume_number=extract_volume_number(title),
                        confidence=sim,
                        match_type="book",
                        extra={"domain": domain, "asin": asin},
                    )
                )
        return candidates
