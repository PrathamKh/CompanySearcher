"""Public job-board API feeds: Greenhouse, Lever, Ashby, SmartRecruiters, Bundesagentur, Adzuna.

Only documented public JSON APIs are used; nothing in this module scrapes HTML job sites.
Feeds are created with :func:`make_feed` from a spec such as ``greenhouse:acme`` and report
that exact spec as ``feed.name`` and as ``JobPosting.source``. Every failure surfaces as a
:class:`CompanySearcherError` subclass (``SourceBlockedError``, ``ConfigError``,
``FeedFormatError``) or ``ValueError`` for invalid caller input.
"""

from __future__ import annotations

import base64
import hashlib
import html as htmllib
import itertools
import json
import logging
import math
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from bs4.element import PreformattedString, Tag

from companysearcher import __version__
from companysearcher.domain import (
    AltListing,
    JobPosting,
    PostingStatus,
    RemoteMode,
    SearchQuery,
    SourceAccessMode,
)
from companysearcher.errors import CompanySearcherError, ConfigError, SourceBlockedError
from companysearcher.interfaces import JobSource

__all__ = [
    "ADZUNA_COUNTRIES",
    "FEED_KINDS",
    "AdzunaFeed",
    "AshbyFeed",
    "BundesagenturFeed",
    "FeedFormatError",
    "GreenhouseFeed",
    "LeverFeed",
    "SmartRecruitersFeed",
    "clean_text",
    "make_feed",
    "parse_spec",
    "safe_url",
]

log = logging.getLogger(__name__)

FEED_KINDS = (
    "greenhouse",
    "lever",
    "lever-eu",
    "ashby",
    "smartrecruiters",
    "bundesagentur",
    "adzuna",
)
ADZUNA_COUNTRIES: dict[str, str] = {
    "at": "EUR",
    "au": "AUD",
    "be": "EUR",
    "br": "BRL",
    "ca": "CAD",
    "ch": "CHF",
    "de": "EUR",
    "es": "EUR",
    "fr": "EUR",
    "gb": "GBP",
    "in": "INR",
    "it": "EUR",
    "mx": "MXN",
    "nl": "EUR",
    "nz": "NZD",
    "pl": "PLN",
    "sg": "SGD",
    "us": "USD",
    "za": "ZAR",
}

_USER_AGENT = f"CompanySearcher/{__version__} (local personal job-search assistant)"
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
_MAX_BYTES = 50 * 1024 * 1024
_MIN_INTERVAL = 0.25
_RETRY_DELAY = 1.5
_MAX_REDIRECTS = 3
_RETRY_STATUSES = frozenset({500, 502, 503, 504})
_LISTING_TTL = 600.0
_MAX_DESCRIPTION = 60_000
_MAX_REQUIREMENTS = 40

# Indirection so tests can skip real waiting.
_sleep: Callable[[float], Any] = time.sleep
_monotonic: Callable[[], float] = time.monotonic


class FeedFormatError(CompanySearcherError):
    """The upstream API answered, but not in the documented shape."""


class _Malformed(ValueError):
    """Raised by parsers for missing or unusable required upstream fields."""


# --------------------------------------------------------------------------- text helpers

_ESCAPED_TAG = re.compile(r"&(?:amp;)*lt;/?[a-z][a-z0-9]*", re.I)
_DROP_TAGS = (
    "script",
    "style",
    "noscript",
    "template",
    "iframe",
    "frame",
    "frameset",
    "object",
    "embed",
    "applet",
    "svg",
    "math",
    "canvas",
    "head",
    "title",
    "meta",
    "link",
    "base",
    "form",
    "input",
    "button",
    "select",
    "option",
    "textarea",
    "audio",
    "video",
    "picture",
    "img",
)
_BLOCK_TAGS = frozenset(
    [
        "address",
        "article",
        "aside",
        "blockquote",
        "caption",
        "dd",
        "details",
        "dialog",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hgroup",
        "hr",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "tbody",
        "thead",
        "tfoot",
        "tr",
        "ul",
    ]
)
_HIDDEN_CLASSES = frozenset(
    {
        "hidden",
        "hide",
        "is-hidden",
        "u-hidden",
        "sr-only",
        "visually-hidden",
        "visuallyhidden",
        "screen-reader-text",
        "screenreader-only",
        "d-none",
        "invisible",
    }
)
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none"
    r"|visibility\s*:\s*(?:hidden|collapse)"
    r"|font-size\s*:\s*0(?![.\d]*[1-9])"
    r"|opacity\s*:\s*0(?:\.0*)?(?![.\d]*[1-9])"
    r"|(?:max-)?(?:height|width)\s*:\s*0(?![.\d]*[1-9])"
    r"|(?:left|top|right|text-indent)\s*:\s*-\d{3,}"
    r"|clip\s*:\s*rect\(\s*0",
    re.I,
)
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufffb\U000e0000-\U000e0fff]"
)
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_SPACES = re.compile("[ \t\f\v\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+")


def _is_hidden(tag: Tag) -> bool:
    attrs = tag.attrs or {}
    if "hidden" in attrs:
        return True
    if str(attrs.get("aria-hidden", "")).strip().lower() == "true":
        return True
    style = attrs.get("style")
    if isinstance(style, str) and _HIDDEN_STYLE.search(style):
        return True
    classes = attrs.get("class") or []
    if isinstance(classes, str):
        classes = classes.split()
    return any(str(c).lower() in _HIDDEN_CLASSES for c in classes)


def _sanitized_soup(markup: str) -> BeautifulSoup:
    """Parse HTML and remove comments, active content and visually hidden elements."""
    for _ in range(3):
        if not _ESCAPED_TAG.search(markup):
            break
        markup = htmllib.unescape(markup)
    soup = BeautifulSoup(markup, "html.parser")
    for node in soup.find_all(string=lambda s: isinstance(s, PreformattedString)):
        node.extract()
    for tag in soup.find_all(_DROP_TAGS):
        if not tag.decomposed:
            tag.decompose()
    for tag in soup.find_all(True):
        if not tag.decomposed and _is_hidden(tag):
            tag.decompose()
    return soup


def _soup_text(soup: BeautifulSoup | Tag) -> str:
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(True):
        if tag.name == "li":
            tag.insert_before("\n- ")
            tag.insert_after("\n")
        elif tag.name in _BLOCK_TAGS:
            tag.insert_before("\n")
            tag.insert_after("\n")
        elif tag.name in ("td", "th"):
            tag.insert_after(" ")
    return soup.get_text()


def _normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u2028", "\n")
    text = text.replace("\u2029", "\n").replace("\x85", "\n")
    text = _CONTROL.sub("", _INVISIBLE.sub("", text))
    lines: list[str] = []
    bullet = False
    for raw in text.split("\n"):
        line = _SPACES.sub(" ", raw).strip()
        if not line:
            continue
        if line in ("-", "\u2022", "*"):
            bullet = True
            continue
        if bullet and not line.startswith("- "):
            line = "- " + line
        bullet = False
        lines.append(line)
    return "\n".join(lines)


def clean_text(html: str | None) -> str:
    """Convert (possibly entity-escaped) HTML to plain text without hidden or active content."""
    if html is None:
        return ""
    if not isinstance(html, str):
        raise ValueError("clean_text() expects a string")
    if not html:
        return ""
    text = html
    if "<" in text or "&" in text:
        text = _soup_text(_sanitized_soup(text))
    return _normalize_text(text)


def _one_line(value: Any, limit: int = 300) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        return None
    text = " ".join(clean_text(value).split())
    return text[:limit].rstrip() or None


_URL_BAD_CHARS = re.compile(r"[\s\x00-\x1f\x7f\\]")
_HOST_RE = re.compile(r"[\w.\-:]+")


def safe_url(url: str) -> str:
    """Return a normalized absolute http(s) URL or raise ``ValueError``.

    Error messages never echo the URL because it might carry tokens.
    """
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    url = url.strip()
    if not url:
        raise ValueError("URL is empty")
    if len(url) > 4096:
        raise ValueError("URL is too long")
    if _URL_BAD_CHARS.search(url):
        raise ValueError("URL contains whitespace, control characters or backslashes")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError("URL is malformed") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("Only http and https URLs are allowed")
    if "@" in parts.netloc:
        raise ValueError("URL must not contain credentials")
    host = parts.hostname
    if not host or not _HOST_RE.fullmatch(host) or host.strip(".") == "":
        raise ValueError("URL has no valid host")
    if port is not None and not 0 < port < 65536:
        raise ValueError("URL has an invalid port")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))


# --------------------------------------------------------------------------- value helpers

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _ident(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if _ID_RE.fullmatch(value) else None


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip().replace(",", "").replace("_", "")
        if not re.fullmatch(r"-?\d{1,15}(?:\.\d{1,6})?", text):
            return None
        value = float(text)
    if not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return value is True or (isinstance(value, int | float) and value == 1)


def _parse_dt(value: Any) -> datetime | None:
    """Parse ISO-8601 strings or epoch seconds/milliseconds; anything odd becomes ``None``."""
    if value is None or isinstance(value, bool):
        return None
    result: datetime | None = None
    if isinstance(value, str) and re.fullmatch(r"\d{9,14}", value.strip()):
        value = int(value.strip())
    if isinstance(value, int | float):
        if not math.isfinite(value):
            return None
        seconds = value / 1000 if abs(value) > 1e11 else value
        if not 0 < seconds < 4_102_444_800:
            return None
        try:
            result = datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 40:
            return None
        if text[-1:] in ("Z", "z"):
            text = text[:-1] + "+00:00"
        try:
            result = datetime.fromisoformat(text)
        except ValueError:
            try:
                day = date.fromisoformat(text[:10])
            except ValueError:
                return None
            result = datetime(day.year, day.month, day.day, tzinfo=UTC)
        if result.tzinfo is None:
            result = result.replace(tzinfo=UTC)
    if result is None or not 1990 <= result.year <= 2100:
        return None
    return result


def _clean_terms(values: Any, limit: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in _as_list(values):
        term = _one_line(value, 100)
        if term and term.casefold() not in seen:
            seen.add(term.casefold())
            out.append(term)
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- language

_lang_lock = threading.Lock()
_LANG_TAG = re.compile(r"([A-Za-z]{2,3})(?:[-_][A-Za-z0-9]{1,8})*")


def _api_language(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("code")
    if not isinstance(value, str):
        return None
    match = _LANG_TAG.fullmatch(value.strip())
    return match.group(1).lower() if match else None


def _detect_language(text: str) -> str | None:
    sample = text[:5000]
    if sum(ch.isalpha() for ch in sample) < 30:
        return None
    try:
        from langdetect import DetectorFactory, detect_langs
    except ImportError:  # pragma: no cover - optional dependency
        return None
    with _lang_lock:
        DetectorFactory.seed = 0
        try:
            candidates = detect_langs(sample)
        except Exception:  # langdetect raises its own exception types on odd input
            return None
    if not candidates or candidates[0].prob < 0.6:
        return None
    return str(candidates[0].lang).split("-")[0].lower() or None


# --------------------------------------------------------------------------- remote / salary

_HEAD_HYBRID = re.compile(r"\bhybrid(?:e|es|er)?\b", re.I)
_HEAD_REMOTE = re.compile(
    r"\bremote\b|\bhome[ -]?office\b|\bwork from home\b|\bwfh\b|\bfernarbeit\b|\banywhere\b"
    r"|\btelearbeit\b|\bt\u00e9l\u00e9travail\b",
    re.I,
)
_HEAD_ONSITE = re.compile(r"\bon[- ]?site\b|\bin[- ]office\b|\bvor ort\b", re.I)
_DESC_HYBRID = re.compile(
    r"\bhybrid(?:e|es|er)?[ -](?:work|working|model|role|position|setup|schedule|arbeiten"
    r"|arbeitsmodell|arbeitsplatz)\b|\bteilweise (?:im )?home[ -]?office\b",
    re.I,
)
_DESC_REMOTE = re.compile(
    r"\b(?:fully|100\s?%|completely|entirely)[ -]remote\b|\bremote[- ]first\b"
    r"|\bthis (?:is a|role is|position is|job is) (?:fully )?remote\b"
    r"|\b100\s?% (?:home[ -]?office|mobiles arbeiten)\b",
    re.I,
)


def _infer_remote(title: str, location: str | None, description: str) -> RemoteMode:
    head = f"{title} {location or ''}"
    if _HEAD_HYBRID.search(head):
        return RemoteMode.hybrid
    if _HEAD_REMOTE.search(head):
        return RemoteMode.remote
    if _HEAD_ONSITE.search(head):
        return RemoteMode.onsite
    if description:
        if _DESC_HYBRID.search(description):
            return RemoteMode.hybrid
        if _DESC_REMOTE.search(description):
            return RemoteMode.remote
    return RemoteMode.unknown


def _workplace(value: Any) -> RemoteMode | None:
    if not isinstance(value, str):
        return None
    key = re.sub(r"[^a-z]", "", value.lower())
    return {
        "remote": RemoteMode.remote,
        "hybrid": RemoteMode.hybrid,
        "onsite": RemoteMode.onsite,
        "inoffice": RemoteMode.onsite,
        "office": RemoteMode.onsite,
    }.get(key)


Salary = tuple[float | None, float | None, str | None]
_NO_SALARY: Salary = (None, None, None)


def _period_factor(period: Any) -> int | None:
    if period is None:
        return 1
    if not isinstance(period, str):
        return None
    text = period.strip().lower()
    if any(k in text for k in ("hour", "day", "daily", "stund", "tag")):
        return None
    if "month" in text or "monat" in text:
        return 12
    if "week" in text or "woche" in text:
        return 52
    if not text or any(k in text for k in ("year", "annual", "jahr", "yearly")):
        return 1
    return None


def _salary(low: Any, high: Any, currency: Any, period: Any = None) -> Salary:
    """Annualized salary range; hourly/daily or currency-less ranges are dropped."""
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency.strip()):
        return _NO_SALARY
    factor = _period_factor(period)
    if factor is None:
        return _NO_SALARY
    lo, hi = _num(low), _num(high)
    lo = lo if lo is not None and 0 < lo < 1e9 else None
    hi = hi if hi is not None and 0 < hi < 1e9 else None
    if lo is None and hi is None:
        return _NO_SALARY
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    lo = round(lo * factor, 2) if lo is not None else None
    hi = round(hi * factor, 2) if hi is not None else None
    return lo, hi, currency.strip().upper()


# --------------------------------------------------------------------------- countries

_ALPHA3 = {
    "usa": "US",
    "gbr": "GB",
    "deu": "DE",
    "aut": "AT",
    "che": "CH",
    "fra": "FR",
    "nld": "NL",
    "bel": "BE",
    "lux": "LU",
    "esp": "ES",
    "ita": "IT",
    "prt": "PT",
    "pol": "PL",
    "cze": "CZ",
    "irl": "IE",
    "dnk": "DK",
    "swe": "SE",
    "nor": "NO",
    "fin": "FI",
    "can": "CA",
    "aus": "AU",
    "nzl": "NZ",
    "ind": "IN",
    "sgp": "SG",
    "are": "AE",
    "isr": "IL",
}


def _table(spec: str) -> dict[str, str]:
    table: dict[str, str] = {}
    for group in spec.split(";"):
        code, _, names = group.strip().partition("=")
        for name in names.split(","):
            if name.strip():
                table[name.strip()] = code.strip()
    return table


# Keys are accent-free and casefolded (see _key).
_COUNTRY_NAMES = _table(
    "DE=germany,deutschland,allemagne,duitsland,alemania,germania,bundesrepublik deutschland;"
    "AT=austria,osterreich,oesterreich,autriche,oostenrijk;"
    "CH=switzerland,schweiz,suisse,svizzera,zwitserland;"
    "NL=netherlands,the netherlands,nederland,niederlande,pays-bas,holland;"
    "BE=belgium,belgien,belgique,belgie;LU=luxembourg,luxemburg;"
    "FR=france,frankreich,frankrijk;"
    "GB=united kingdom,uk,great britain,england,scotland,wales,northern ireland,"
    "grossbritannien,vereinigtes konigreich,royaume-uni,verenigd koninkrijk;"
    "IE=ireland,irland,ierland,irlande;ES=spain,spanien,espagne,espana,spanje;"
    "IT=italy,italien,italie,italia;PT=portugal;PL=poland,polen,pologne,polska;"
    "CZ=czech republic,czechia,tschechien;DK=denmark,danemark;SE=sweden,schweden,suede;"
    "NO=norway,norwegen;FI=finland,finnland;EE=estonia,estland;LT=lithuania,litauen;"
    "LV=latvia,lettland;RO=romania,rumanien;HU=hungary,ungarn;GR=greece,griechenland;"
    "HR=croatia,kroatien;SK=slovakia,slowakei;SI=slovenia,slowenien;BG=bulgaria,bulgarien;"
    "RS=serbia,serbien;UA=ukraine;TR=turkey,turkiye,turkei;"
    "US=united states,united states of america,usa,vereinigte staaten;"
    "CA=canada,kanada;MX=mexico,mexiko;BR=brazil,brasilien,brasil;AR=argentina;"
    "AU=australia,australien;NZ=new zealand,neuseeland;IN=india,indien;"
    "SG=singapore,singapur;JP=japan;CN=china;KR=south korea;IL=israel;"
    "AE=united arab emirates,uae,vereinigte arabische emirate;ZA=south africa,sudafrika"
)
_CITIES = _table(
    "DE=berlin,hamburg,munich,munchen,muenchen,cologne,koln,koeln,frankfurt,"
    "frankfurt am main,stuttgart,dusseldorf,duesseldorf,leipzig,dresden,hannover,nuremberg,"
    "nurnberg,nuernberg,bremen,essen,dortmund,bonn,karlsruhe,mannheim,heidelberg,aachen,"
    "freiburg,augsburg,regensburg,ingolstadt,wolfsburg,potsdam,munster,muenster,kiel,"
    "darmstadt,wiesbaden,mainz,erlangen,jena,ulm,bielefeld;"
    "AT=vienna,wien,graz,linz,salzburg,innsbruck;"
    "CH=zurich,zuerich,geneva,geneve,genf,basel,bern,lausanne,zug,lugano;"
    "NL=amsterdam,rotterdam,utrecht,eindhoven,the hague,den haag,groningen,delft;"
    "BE=brussels,bruxelles,brussel,antwerp,antwerpen,ghent,gent;"
    "FR=paris,lyon,marseille,toulouse,lille,nantes,bordeaux;"
    "GB=london,manchester,edinburgh,glasgow,bristol,leeds,liverpool;IE=dublin,cork;"
    "ES=madrid,barcelona,valencia,sevilla,malaga;IT=milan,milano,rome,roma,turin,torino;"
    "PT=lisbon,lisboa,porto;PL=warsaw,warszawa,krakow,wroclaw,gdansk,poznan;"
    "CZ=prague,praha,brno;DK=copenhagen,kobenhavn,aarhus;SE=stockholm,gothenburg,malmo;"
    "NO=oslo;FI=helsinki;EE=tallinn;RO=bucharest;HU=budapest;LU=luxembourg city;"
    "US=new york,new york city,nyc,san francisco,seattle,boston,chicago,los angeles,"
    "denver,atlanta,san jose,washington dc;CA=toronto,vancouver,montreal;"
    "AU=sydney,melbourne;IN=bangalore,bengaluru,mumbai,hyderabad,pune;SG=singapore;"
    "IL=tel aviv;AE=dubai;JP=tokyo"
)
_LOCATION_SPLIT = re.compile(r"\s*(?:[,;/|()\[\]\u2013\u2014]|\s-\s|\s\+\s)\s*")


def _key(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return " ".join(text.replace(".", " ").split())


def _country_code(value: Any) -> str | None:
    """Structured country field: ISO alpha-2/alpha-3 code or a country name."""
    if isinstance(value, dict):
        value = value.get("code") or value.get("name")
    if not isinstance(value, str):
        return None
    text = value.strip()
    if re.fullmatch(r"[A-Za-z]{2}", text):
        code = text.upper()
        return "GB" if code == "UK" else code
    key = _key(text)
    return _ALPHA3.get(key) or _COUNTRY_NAMES.get(key)


def _country_from_text(*texts: Any) -> str | None:
    """Best-effort country from free-text locations; bare 2-letter tokens are ignored."""
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        for token in reversed(_LOCATION_SPLIT.split(text[:500])):
            words = _key(token).split()
            if not words:
                continue
            for cand in (" ".join(words), " ".join(words[-2:]), words[-1], words[0]):
                hit = _COUNTRY_NAMES.get(cand) or _CITIES.get(cand)
                if hit:
                    return hit
    return None


# --------------------------------------------------------------------------- links

_KNOWN_BOARDS = (
    ("linkedin.", "linkedin"),
    ("stepstone.", "stepstone"),
    ("indeed.", "indeed"),
    ("xing.", "xing"),
    ("glassdoor.", "glassdoor"),
    ("monster.", "monster"),
    ("kununu.", "kununu"),
    ("jobware.", "jobware"),
    ("stellenanzeigen.de", "stellenanzeigen"),
    ("greenhouse.io", "greenhouse"),
    ("lever.co", "lever"),
    ("ashbyhq.com", "ashby"),
    ("smartrecruiters.com", "smartrecruiters"),
    ("myworkdayjobs.com", "workday"),
    ("personio.", "personio"),
    ("arbeitsagentur.de", "bundesagentur"),
)


def _host_in(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _alt_listing(url: Any, posting_url: str, exclude: Iterable[str] = ()) -> AltListing | None:
    """A genuine direct link to the same job elsewhere (never tracking/search pages)."""
    if not isinstance(url, str):
        return None
    try:
        link = safe_url(url)
    except ValueError:
        return None
    parts = urlsplit(link)
    host = parts.hostname or ""
    if parts.path in ("", "/") or host == urlsplit(posting_url).hostname:
        return None
    if _host_in(host, exclude):
        return None
    label = next((name for frag, name in _KNOWN_BOARDS if frag in host), host.removeprefix("www."))
    return AltListing(source=label, url=link)


_REQ_HEAD = re.compile(
    r"requirement|qualification|what you(?:'ll)? (?:bring|need|have)|you (?:have|bring|are)"
    r"|your profile|about you|must[- ]have|skills|experience|ihr profil|dein profil|profil"
    r"|anforderung|was (?:du|sie) mitbring|qualifikation|kenntnisse|voraussetzung"
    r"|votre profil|exigences|wat (?:jij|je) meebrengt|functie-eisen",
    re.I,
)
_HEADINGS = ["h1", "h2", "h3", "h4", "h5", "h6", "strong", "b", "p"]


def _li_items(markup: str, *, require_heading: bool) -> list[str]:
    """List items from HTML; optionally only from lists headed like a requirements section."""
    if not isinstance(markup, str) or "<" not in markup and "&lt;" not in markup:
        return []
    soup = _sanitized_soup(markup)
    items: list[str] = []
    for lst in soup.find_all(["ul", "ol"]):
        if lst.find_parent("li") is not None:
            continue
        if require_heading:
            head = lst.find_previous(_HEADINGS)
            label = " ".join(head.get_text(" ").split())[:120] if head is not None else ""
            if not label or not _REQ_HEAD.search(label):
                continue
        for li in lst.find_all("li", recursive=False):
            text = _one_line(_normalize_text(li.get_text(" ")).replace("\n", " "), 500)
            if text and text not in items:
                items.append(text)
            if len(items) >= _MAX_REQUIREMENTS:
                return items
    return items


# --------------------------------------------------------------------------- specs

_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")


def _preview(text: str) -> str:
    return repr(text[:40] + ("..." if len(text) > 40 else ""))


def parse_spec(spec: str) -> tuple[str, str | None]:
    """Validate a feed spec and return ``(kind, argument)``; raises ``ValueError``."""
    if not isinstance(spec, str) or not spec:
        raise ValueError("Feed spec must be a non-empty string such as 'greenhouse:acme'")
    if len(spec) > 128:
        raise ValueError("Feed spec is too long")
    kind, sep, arg = spec.partition(":")
    if kind not in FEED_KINDS:
        raise ValueError(
            f"Unknown feed kind {_preview(kind)}; expected one of: {', '.join(FEED_KINDS)}"
        )
    if kind == "bundesagentur":
        if sep:
            raise ValueError("The 'bundesagentur' feed takes no argument")
        return kind, None
    if not arg:
        raise ValueError(
            f"Feed spec must look like '{kind}:<{'country' if kind == 'adzuna' else 'slug'}>'"
        )
    if kind == "adzuna":
        if arg not in ADZUNA_COUNTRIES:
            raise ValueError(
                f"Unsupported Adzuna country {_preview(arg)}; use one of: "
                + ", ".join(ADZUNA_COUNTRIES)
            )
        return kind, arg
    if not _SLUG_RE.fullmatch(arg) or ".." in arg:
        raise ValueError(
            f"Invalid board slug {_preview(arg)}: use letters, digits, '.', '_' or '-' only"
        )
    return kind, arg


# --------------------------------------------------------------------------- HTTP

_CAPTCHA_MARKERS = (
    "captcha",
    "cf-chl",
    "challenge-platform",
    "cf-browser-verification",
    "verify you are human",
    "are you a robot",
    "are you human",
    "unusual traffic",
    "datadome",
    "perimeterx",
    "px-captcha",
    "attention required",
    "access denied",
    "request blocked",
)
_LOGIN_MARKERS = (
    'type="password"',
    "type='password'",
    "type=password",
    "please sign in",
    "please log in",
    "sign in to continue",
    "log in to continue",
    "login required",
    "bitte melden sie sich an",
)
_LOGIN_PATH = re.compile(r"/(?:log[-_]?in|sign[-_]?in|sso|oauth2?|auth|anmelden)\b", re.I)
_CAPTCHA_PATH = re.compile(r"captcha|challenge|/cdn-cgi/", re.I)

_client_lock = threading.Lock()
_shared_client: httpx.Client | None = None


def _default_client() -> httpx.Client:
    global _shared_client
    with _client_lock:
        if _shared_client is None or _shared_client.is_closed:
            _shared_client = httpx.Client(
                timeout=_TIMEOUT, headers={"User-Agent": _USER_AGENT}, follow_redirects=False
            )
        return _shared_client


class _Http:
    """Small JSON GET helper: host allowlist, throttling, one retry, block detection.

    Messages never include URLs, query parameters or upstream exception text, so API keys
    cannot leak into errors or logs.
    """

    def __init__(
        self,
        source: str,
        hosts: Iterable[str],
        client: httpx.Client | None = None,
        *,
        headers: dict[str, str] | None = None,
        unauthorized_is_config: bool = False,
    ) -> None:
        self.source = source
        self.hosts = frozenset(hosts)
        self._client = client
        self.headers = {"Accept": "application/json", "User-Agent": _USER_AGENT}
        self.headers.update(headers or {})
        self.unauthorized_is_config = unauthorized_is_config
        self._lock = threading.Lock()
        self._last: float | None = None

    def _check_url(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme != "https" or (parts.hostname or "") not in self.hosts:
            raise CompanySearcherError(
                f"{self.source}: refusing to contact a non-allowlisted host."
            )
        return parts.hostname or ""

    def _throttle(self) -> None:
        with self._lock:
            if self._last is not None:
                wait = _MIN_INTERVAL - (_monotonic() - self._last)
                if wait > 0:
                    _sleep(wait)
            self._last = _monotonic()

    def _send(self, url: str, params: dict[str, str] | None) -> tuple[httpx.Response, bytes]:
        client = self._client or _default_client()
        with client.stream(
            "GET", url, params=params, headers=self.headers, follow_redirects=False
        ) as resp:
            declared = resp.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > _MAX_BYTES:
                raise CompanySearcherError(f"{self.source}: API response is too large.")
            size = 0
            chunks: list[bytes] = []
            for chunk in resp.iter_bytes():
                size += len(chunk)
                if size > _MAX_BYTES:
                    raise CompanySearcherError(f"{self.source}: API response is too large.")
                chunks.append(chunk)
        return resp, b"".join(chunks)

    def _redirect(self, current: str, location: str) -> str:
        try:
            target = safe_url(urljoin(current, location))
        except ValueError:
            raise CompanySearcherError(f"{self.source}: API sent an invalid redirect.") from None
        parts = urlsplit(target)
        host = parts.hostname or ""
        if _LOGIN_PATH.search(parts.path) or _CAPTCHA_PATH.search(parts.path):
            raise SourceBlockedError(self.source, "redirected to a login or challenge page")
        if host not in self.hosts or parts.scheme != "https":
            raise CompanySearcherError(f"{self.source}: API redirected to an unexpected host.")
        return target

    def get_json(
        self, url: str, params: dict[str, str] | None = None, *, not_found_ok: bool = False
    ) -> Any:
        """GET JSON. Returns ``None`` for 404/410 when ``not_found_ok``."""
        host = self._check_url(url)
        retried = False
        redirects = 0
        while True:
            self._throttle()
            # Errors are raised outside the except blocks so that no upstream exception
            # (whose text may contain the request URL and its API key) is chained.
            failure: str | None = None
            try:
                resp, body = self._send(url, params)
            except httpx.TransportError as exc:
                kind = "timed out" if isinstance(exc, httpx.TimeoutException) else "failed"
                failure = f"{kind} ({type(exc).__name__})"
                transient = not retried
            except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError) as exc:
                failure = f"failed ({type(exc).__name__})"
                transient = False
            if failure is not None:
                if transient:
                    retried = True
                    _sleep(_RETRY_DELAY)
                    continue
                raise CompanySearcherError(f"{self.source}: request to {host} {failure}.")
            status = resp.status_code
            if status in (301, 302, 303, 307, 308):
                redirects += 1
                if redirects > _MAX_REDIRECTS:
                    raise CompanySearcherError(f"{self.source}: too many redirects.")
                url = self._redirect(str(resp.url), resp.headers.get("location", ""))
                params = None
                continue
            self._raise_for_block(resp, body)
            if status == 401:
                if self.unauthorized_is_config:
                    raise ConfigError(
                        f"{self.source}: the API rejected the configured credentials (HTTP 401)."
                    )
                raise SourceBlockedError(self.source, "HTTP 401 (authorization required)")
            if status in (403, 429):
                why = "rate limited" if status == 429 else "access forbidden"
                raise SourceBlockedError(self.source, f"HTTP {status} ({why})")
            if status in (404, 410):
                if not_found_ok:
                    return None
                raise ConfigError(
                    f"{self.source}: board or endpoint not found (HTTP {status}); "
                    "check the feed spec."
                )
            if status in _RETRY_STATUSES and not retried:
                retried = True
                _sleep(_RETRY_DELAY)
                continue
            if not 200 <= status < 300:
                raise CompanySearcherError(f"{self.source}: API returned HTTP {status}.")
            return self._decode(resp, body)

    def _raise_for_block(self, resp: httpx.Response, body: bytes) -> None:
        if resp.headers.get("cf-mitigated", "").strip().lower() == "challenge":
            raise SourceBlockedError(self.source, "bot challenge (CAPTCHA) returned by the API")
        if not _looks_html(resp, body):
            return
        head = body[:131072].decode("utf-8", "replace").lower()
        if any(m in head for m in _CAPTCHA_MARKERS):
            raise SourceBlockedError(self.source, "bot challenge (CAPTCHA) returned by the API")
        if any(m in head for m in _LOGIN_MARKERS):
            raise SourceBlockedError(self.source, "login wall returned instead of API data")

    def _decode(self, resp: httpx.Response, body: bytes) -> Any:
        if _looks_html(resp, body):
            raise FeedFormatError(f"{self.source}: API returned HTML instead of JSON.")
        if not body.strip():
            raise FeedFormatError(f"{self.source}: API returned an empty response.")
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            pass
        raise FeedFormatError(f"{self.source}: API returned invalid JSON.")


def _looks_html(resp: httpx.Response, body: bytes) -> bool:
    ctype = resp.headers.get("content-type", "").lower()
    if "html" in ctype or "xml" in ctype:
        return True
    return body[:512].lstrip()[:1] == b"<"


# --------------------------------------------------------------------------- feed base


def _limit(query: SearchQuery) -> int:
    try:
        return max(0, min(500, int(query.limit)))
    except (TypeError, ValueError):
        return 50


def _sha(*parts: Any) -> str:
    blob = json.dumps(parts, ensure_ascii=False, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class _Feed:
    kind = ""
    hosts: tuple[str, ...] = ()
    alt_exclude: tuple[str, ...] = ()
    default_access_mode = SourceAccessMode.api

    def __init__(self, spec: str, arg: str | None, *, client: httpx.Client | None = None) -> None:
        self.name = spec
        self.arg = arg
        self._http = _Http(spec, self.hosts, client, **self._http_options())

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r})"

    def _http_options(self) -> dict[str, Any]:
        return {}

    def _default_company(self) -> str:
        return "Unknown employer"

    def _format_error(self, what: str) -> FeedFormatError:
        return FeedFormatError(f"{self.name}: unexpected API response ({what}).")

    def _guard(self, parse: Callable[[Any], JobPosting | None], raw: Any) -> JobPosting | None:
        try:
            return parse(raw)
        except CompanySearcherError:
            raise
        except (
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
            ValueError,
            OverflowError,
            RecursionError,
        ) as exc:
            raise FeedFormatError(
                f"{self.name}: malformed posting in API response ({type(exc).__name__})."
            ) from exc

    def _build_many(
        self,
        items: Iterable[Any],
        parse: Callable[[Any], JobPosting | None],
        limit: int | None = None,
    ) -> list[JobPosting]:
        out: list[JobPosting] = []
        attempted = failed = 0
        for raw in items:
            if limit is not None and len(out) >= limit:
                break
            attempted += 1
            try:
                posting = self._guard(parse, raw)
            except FeedFormatError as exc:
                failed += 1
                log.warning("%s", exc)
                continue
            if posting is not None:
                out.append(posting)
        if attempted and failed == attempted:
            raise FeedFormatError(
                f"{self.name}: none of {attempted} postings could be parsed; "
                "the API format may have changed."
            )
        return out

    def _posting(
        self,
        *,
        job_id: Any,
        title: Any,
        urls: Iterable[Any] = (),
        fallback_url: str | None = None,
        company: Any = None,
        location: Any = None,
        country: str | None = None,
        language: Any = None,
        description: str = "",
        employment_type: Any = None,
        remote: RemoteMode | None = None,
        salary: Salary = _NO_SALARY,
        posted_at: datetime | None = None,
        reference_number: Any = None,
        requirements: Iterable[Any] = (),
        alt_urls: Iterable[Any] = (),
        status: PostingStatus = PostingStatus.open,
    ) -> JobPosting:
        jid = _ident(job_id)
        if jid is None:
            raise _Malformed("missing or invalid job id")
        title_text = _one_line(title, 300)
        if not title_text:
            raise _Malformed("missing title")
        url = None
        for cand in urls:
            try:
                url = safe_url(cand)
                break
            except ValueError:
                continue
        if url is None:
            if fallback_url is None:
                raise _Malformed("missing job URL")
            url = safe_url(fallback_url)
        company_text = _one_line(company, 200) or self._default_company()
        loc = _one_line(location, 300)
        desc = description[:_MAX_DESCRIPTION] if isinstance(description, str) else ""
        lang = _api_language(language) or _detect_language(
            desc if len(desc) >= 200 else f"{title_text}\n{desc}"
        )
        mode = remote if remote not in (None, RemoteMode.unknown) else None
        mode = mode or _infer_remote(title_text, loc, desc)
        reqs: list[str] = []
        for item in requirements:
            text = _one_line(item, 500)
            if text and text not in reqs:
                reqs.append(text)
            if len(reqs) >= _MAX_REQUIREMENTS:
                break
        alts: list[AltListing] = []
        for cand in alt_urls:
            alt = _alt_listing(cand, url, self.alt_exclude)
            if alt is not None and all(a.url != alt.url for a in alts):
                alts.append(alt)
        low, high, currency = salary
        employment = _one_line(employment_type, 80)
        ref = _one_line(reference_number, 100)
        country = country or _country_from_text(loc)
        return JobPosting.create(
            source=self.name,
            url=url,
            title=title_text,
            company=company_text,
            source_job_id=jid,
            location=loc,
            country=country,
            language=lang,
            description_text=desc,
            employment_type=employment,
            remote=mode,
            salary_min=low,
            salary_max=high,
            salary_currency=currency,
            posted_at=posted_at,
            reference_number=ref,
            requirements=reqs,
            status=status,
            also_listed=alts,
            access_mode=SourceAccessMode.api,
            raw_hash=_sha(
                self.name,
                jid,
                url,
                title_text,
                company_text,
                loc,
                desc,
                employment,
                str(mode),
                low,
                high,
                currency,
                ref,
                reqs,
                str(status),
            ),
        )


def _rank(items: list[Any], query: SearchQuery, title_of: Callable[[Any], str]) -> list[Any]:
    """Stable ordering hint only: postings whose titles mention query terms come first."""
    titles = [t.casefold() for t in _clean_terms(query.titles, 20)]
    keywords = [k.casefold() for k in _clean_terms(query.keywords, 40)]
    if not titles and not keywords:
        return list(items)

    def score(item: Any) -> int:
        text = title_of(item).casefold()
        return -(3 * sum(t in text for t in titles) + sum(k in text for k in keywords))

    return sorted(items, key=score)


@dataclass
class _Listing:
    items: list[Any]
    ids: dict[str, Any]
    complete: bool
    at: float


class _BoardFeed(_Feed):
    """Company job boards whose public API returns the board's full listing."""

    title_key = "title"

    def __init__(self, spec: str, arg: str | None, *, client: httpx.Client | None = None) -> None:
        super().__init__(spec, arg, client=client)
        self.slug = arg or ""
        self._listing: _Listing | None = None

    def _default_company(self) -> str:
        words = re.split(r"[-_.]+", self.slug)
        return " ".join(w[:1].upper() + w[1:] for w in words if w) or "Unknown employer"

    # subclasses implement
    def _fetch_listing(self) -> tuple[list[Any], bool]:
        raise NotImplementedError

    def _item_id(self, raw: Any) -> str | None:
        return _ident(_as_dict(raw).get("id"))

    def _parse(self, raw: Any) -> JobPosting:
        raise NotImplementedError

    def _job_id_from_url(self, url: str) -> str | None:
        raise NotImplementedError

    def _fetch_one(self, job_id: str) -> JobPosting | None:
        raise NotImplementedError

    def _check_one(self, job_id: str) -> bool | None:
        raise NotImplementedError

    def _item_open(self, raw: Any) -> bool | None:
        return True

    def _title_of(self, raw: Any) -> str:
        value = _as_dict(raw).get(self.title_key)
        return value if isinstance(value, str) else ""

    def _refresh(self) -> _Listing:
        items, complete = self._fetch_listing()
        ids = [self._item_id(raw) for raw in items]
        listing = _Listing(
            items=items,
            ids={i: raw for i, raw in zip(ids, items, strict=True) if i},
            complete=complete and all(ids),
            at=_monotonic(),
        )
        self._listing = listing
        return listing

    def _cached(self) -> _Listing | None:
        listing = self._listing
        if listing is not None and _monotonic() - listing.at < _LISTING_TTL:
            return listing
        return None

    def _searchable(self, items: list[Any]) -> list[Any]:
        return items

    def search(self, query: SearchQuery) -> list[JobPosting]:
        listing = self._refresh()
        ranked = _rank(self._searchable(listing.items), query, self._title_of)
        return self._build_many(ranked, self._parse, _limit(query))

    def fetch(self, url: str) -> JobPosting | None:
        job_id = self._job_id_from_url(safe_url(url))
        return self._fetch_one(job_id) if job_id else None

    def is_open(self, posting: JobPosting) -> bool | None:
        if posting.source != self.name:
            return None
        job_id = _ident(posting.source_job_id)
        if job_id is None:
            try:
                job_id = self._job_id_from_url(safe_url(posting.url))
            except ValueError:
                return None
        if not job_id:
            return None
        listing = self._cached()
        if listing is not None and job_id in listing.ids:
            return self._item_open(listing.ids[job_id])
        return self._check_one(job_id)

    def _slug_matches(self, value: str) -> bool:
        return value.casefold() == self.slug.casefold()


def _q(value: str) -> str:
    return quote(value, safe="")


def _require_dict(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _Malformed("posting is not an object")
    return raw


def _first(*values: Any, limit: int = 300) -> str | None:
    for value in values:
        text = _one_line(value, limit)
        if text:
            return text
    return None


def _first_str(*values: Any) -> str | None:
    return next((v for v in values if isinstance(v, str) and v.strip()), None)


def _lookup(table: dict[str, str], value: Any) -> str | None:
    return table.get(value) if isinstance(value, str) else None


_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_DIGITS = re.compile(r"[0-9]{1,20}")
_PAY_PERIOD = re.compile(
    r"\b(?:hour|hourly|day|daily|month|monthly|week|weekly)\b|stunde|monat|woche", re.I
)


# --------------------------------------------------------------------------- Greenhouse

_GH_BOARD_HOSTS = frozenset(
    {
        "job-boards.greenhouse.io",
        "boards.greenhouse.io",
        "job-boards.eu.greenhouse.io",
        "boards.eu.greenhouse.io",
    }
)


class GreenhouseFeed(_BoardFeed):
    """Greenhouse Job Board API (``boards-api.greenhouse.io``)."""

    kind = "greenhouse"
    hosts = ("boards-api.greenhouse.io",)
    alt_exclude = ("greenhouse.io",)

    def _api(self, *parts: str) -> str:
        path = "/".join(_q(p) for p in (self.slug, *parts))
        return f"https://boards-api.greenhouse.io/v1/boards/{path}"

    def _fetch_listing(self) -> tuple[list[Any], bool]:
        data = _as_dict(self._http.get_json(self._api("jobs"), {"content": "true"}))
        jobs = data.get("jobs")
        if not isinstance(jobs, list):
            raise self._format_error("missing 'jobs' list")
        total = _as_dict(data.get("meta")).get("total")
        known = isinstance(total, int) and not isinstance(total, bool)
        return jobs, not known or total <= len(jobs)

    def _item_open(self, raw: Any) -> bool | None:
        deadline = _parse_dt(_as_dict(raw).get("application_deadline"))
        return not (deadline is not None and deadline < datetime.now(UTC))

    @staticmethod
    def _metadata(job: dict[str, Any]) -> tuple[str | None, RemoteMode | None]:
        employment: str | None = None
        mode: RemoteMode | None = None
        for entry in _as_list(job.get("metadata")):
            entry = _as_dict(entry)
            name, value = entry.get("name"), entry.get("value")
            if isinstance(value, list):
                value = next((v for v in value if isinstance(v, str)), None)
            if not isinstance(name, str) or not isinstance(value, str):
                continue
            key = name.lower()
            if any(k in key for k in ("employment", "job type", "commitment")):
                employment = employment or value
            elif any(k in key for k in ("remote", "workplace", "work type", "location type")):
                found = _workplace(value)
                if found is None and "remote" in key and value.strip().lower() in ("yes", "true"):
                    found = RemoteMode.remote
                mode = mode or found
        return employment, mode

    @staticmethod
    def _pay(job: dict[str, Any]) -> Salary:
        for entry in _as_list(job.get("pay_input_ranges")):
            entry = _as_dict(entry)
            label = " ".join(
                v for v in (entry.get("title"), entry.get("blurb")) if isinstance(v, str)
            )
            low, high = _num(entry.get("min_cents")), _num(entry.get("max_cents"))
            salary = _salary(
                low / 100 if low is not None else None,
                high / 100 if high is not None else None,
                entry.get("currency_type"),
                label if _PAY_PERIOD.search(label) else None,
            )
            if salary != _NO_SALARY:
                return salary
        return _NO_SALARY

    def _parse(self, raw: Any) -> JobPosting:
        job = _require_dict(raw)
        jid = _ident(job.get("id"))
        offices = [_as_dict(o) for o in _as_list(job.get("offices"))]
        office_places = [_first(o.get("location"), o.get("name")) for o in offices]
        location = _first(_as_dict(job.get("location")).get("name"), *office_places)
        content = job.get("content") if isinstance(job.get("content"), str) else ""
        employment, mode = self._metadata(job)
        return self._posting(
            job_id=jid,
            title=job.get("title"),
            urls=[job.get("absolute_url")],
            fallback_url=f"https://job-boards.greenhouse.io/{_q(self.slug)}/jobs/{jid}"
            if jid
            else None,
            company=job.get("company_name"),
            location=location,
            country=_country_from_text(location, *office_places),
            language=job.get("language"),
            description=clean_text(content),
            employment_type=employment,
            remote=mode,
            salary=self._pay(job),
            posted_at=_parse_dt(job.get("first_published")) or _parse_dt(job.get("updated_at")),
            reference_number=job.get("requisition_id"),
            requirements=_li_items(content, require_heading=True),
            status=PostingStatus.open if self._item_open(job) else PostingStatus.closed,
        )

    def _job_id_from_url(self, url: str) -> str | None:
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        gh_jid = query.get("gh_jid", "")
        if _DIGITS.fullmatch(gh_jid):
            return gh_jid
        if (parts.hostname or "") not in _GH_BOARD_HOSTS:
            return None
        match = re.fullmatch(r"/([^/]+)/jobs/([0-9]{1,20})/?", parts.path)
        if match and self._slug_matches(match.group(1)):
            return match.group(2)
        token = query.get("token", "")
        if (
            parts.path.rstrip("/") == "/embed/job_app"
            and self._slug_matches(query.get("for", ""))
            and _DIGITS.fullmatch(token)
        ):
            return token
        return None

    def _single(self, job_id: str, params: dict[str, str] | None = None) -> dict[str, Any] | None:
        data = self._http.get_json(self._api("jobs", job_id), params, not_found_ok=True)
        if data is not None and not isinstance(data, dict):
            raise self._format_error("job is not an object")
        return data

    def _fetch_one(self, job_id: str) -> JobPosting | None:
        data = self._single(job_id, {"pay_transparency": "true"})
        return None if data is None else self._guard(self._parse, data)

    def _check_one(self, job_id: str) -> bool | None:
        data = self._single(job_id)
        if data is None:
            return False
        if _ident(data.get("id")) is None and not _one_line(data.get("title")):
            return None
        return self._item_open(data)


# --------------------------------------------------------------------------- Lever


class LeverFeed(_BoardFeed):
    """Lever Postings API (``api.lever.co``; ``lever-eu:<site>`` uses ``api.eu.lever.co``)."""

    kind = "lever"
    title_key = "text"
    alt_exclude = ("lever.co",)

    def __init__(self, spec: str, arg: str | None, *, client: httpx.Client | None = None) -> None:
        self.eu = spec.startswith("lever-eu:")
        self.hosts = ("api.eu.lever.co",) if self.eu else ("api.lever.co",)
        self.jobs_host = "jobs.eu.lever.co" if self.eu else "jobs.lever.co"
        super().__init__(spec, arg, client=client)

    def _api(self, *parts: str) -> str:
        path = "/".join(_q(p) for p in (self.slug, *parts))
        return f"https://{self.hosts[0]}/v0/postings/{path}"

    def _fetch_listing(self) -> tuple[list[Any], bool]:
        data = self._http.get_json(self._api(), {"mode": "json"})
        if not isinstance(data, list):
            raise self._format_error("expected a list of postings")
        return data, True

    def _parse(self, raw: Any) -> JobPosting:
        job = _require_dict(raw)
        jid = _ident(job.get("id"))
        cats = _as_dict(job.get("categories"))
        places = [cats.get("location"), *_as_list(cats.get("allLocations"))]
        unique = list(dict.fromkeys(p for p in (_one_line(x) for x in places) if p))
        parts: list[str] = []
        description = _first_str(job.get("description"), job.get("descriptionPlain"))
        if description:
            parts.append(clean_text(description))
        requirements: list[str] = []
        for entry in _as_list(job.get("lists")):
            entry = _as_dict(entry)
            heading = _one_line(entry.get("text"), 200)
            content = entry.get("content")
            if not isinstance(content, str):
                continue
            parts.append("\n".join(x for x in (heading, clean_text(f"<ul>{content}</ul>")) if x))
            if heading and _REQ_HEAD.search(heading):
                requirements += _li_items(f"<ul>{content}</ul>", require_heading=False)
        additional = _first_str(job.get("additional"), job.get("additionalPlain"))
        if additional:
            parts.append(clean_text(additional))
        pay = _as_dict(job.get("salaryRange"))
        return self._posting(
            job_id=jid,
            title=job.get("text"),
            urls=[job.get("hostedUrl"), job.get("applyUrl")],
            fallback_url=f"https://{self.jobs_host}/{_q(self.slug)}/{_q(jid)}" if jid else None,
            location="; ".join(unique) or None,
            country=_country_code(job.get("country")) or _country_from_text(*unique),
            description="\n".join(p for p in parts if p),
            employment_type=cats.get("commitment"),
            remote=_workplace(job.get("workplaceType")),
            salary=_salary(
                pay.get("min"), pay.get("max"), pay.get("currency"), pay.get("interval")
            ),
            posted_at=_parse_dt(job.get("createdAt")),
            requirements=requirements,
        )

    def _job_id_from_url(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.hostname != self.jobs_host:
            return None
        match = re.fullmatch(rf"/([^/]+)/({_UUID})(?:/apply)?/?", parts.path)
        if match and self._slug_matches(match.group(1)):
            return match.group(2).lower()
        return None

    def _single(self, job_id: str) -> dict[str, Any] | None:
        data = self._http.get_json(self._api(job_id), {"mode": "json"}, not_found_ok=True)
        if data is not None and not isinstance(data, dict):
            raise self._format_error("posting is not an object")
        return data

    def _fetch_one(self, job_id: str) -> JobPosting | None:
        data = self._single(job_id)
        return None if data is None else self._guard(self._parse, data)

    def _check_one(self, job_id: str) -> bool | None:
        data = self._single(job_id)
        if data is None:
            return False
        return True if _ident(data.get("id")) or _one_line(data.get("text")) else None


# --------------------------------------------------------------------------- Ashby

_ASHBY_EMPLOYMENT = {
    "FullTime": "full-time",
    "PartTime": "part-time",
    "Intern": "internship",
    "Contract": "contract",
    "Temporary": "temporary",
}


def _ashby_country(address: Any) -> str | None:
    address = _as_dict(address)
    postal = _as_dict(address.get("postalAddress")) or address
    return _country_code(postal.get("addressCountry"))


class AshbyFeed(_BoardFeed):
    """Ashby public job posting API (``api.ashbyhq.com/posting-api``).

    Ashby has no single-posting endpoint, so ``fetch``/``is_open`` reuse the board listing
    (cached for a few minutes) instead of issuing one request per posting.
    """

    kind = "ashby"
    hosts = ("api.ashbyhq.com",)
    alt_exclude = ("ashbyhq.com",)

    def _fetch_listing(self) -> tuple[list[Any], bool]:
        data = _as_dict(
            self._http.get_json(
                f"https://api.ashbyhq.com/posting-api/job-board/{_q(self.slug)}",
                {"includeCompensation": "true"},
            )
        )
        jobs = data.get("jobs")
        if not isinstance(jobs, list):
            raise self._format_error("missing 'jobs' list")
        return jobs, True

    def _item_id(self, raw: Any) -> str | None:
        job = _as_dict(raw)
        job_id = _ident(job.get("id"))
        if job_id:
            return job_id
        for key in ("jobUrl", "applyUrl"):
            value = job.get(key)
            match = re.search(_UUID, value) if isinstance(value, str) else None
            if match:
                return match.group(0).lower()
        return None

    def _searchable(self, items: list[Any]) -> list[Any]:
        return [item for item in items if _as_dict(item).get("isListed") is not False]

    @staticmethod
    def _compensation(job: dict[str, Any]) -> Salary:
        comp = _as_dict(job.get("compensation"))
        components = list(_as_list(comp.get("summaryComponents")))
        for tier in _as_list(comp.get("compensationTiers")):
            components += _as_list(_as_dict(tier).get("components"))
        for component in components:
            component = _as_dict(component)
            if str(component.get("compensationType", "")).lower() != "salary":
                continue
            salary = _salary(
                component.get("minValue"),
                component.get("maxValue"),
                component.get("currencyCode"),
                component.get("interval"),
            )
            if salary != _NO_SALARY:
                return salary
        return _NO_SALARY

    def _parse(self, raw: Any) -> JobPosting:
        job = _require_dict(raw)
        jid = self._item_id(job)
        secondary = [_as_dict(s) for s in _as_list(job.get("secondaryLocations"))]
        places = [job.get("location"), *(s.get("location") for s in secondary)]
        unique = list(dict.fromkeys(p for p in (_one_line(x) for x in places) if p))
        country = _ashby_country(job.get("address")) or next(
            (c for c in (_ashby_country(s.get("address")) for s in secondary) if c), None
        )
        html_desc = (
            job.get("descriptionHtml") if isinstance(job.get("descriptionHtml"), str) else ""
        )
        text = html_desc or _first_str(job.get("descriptionPlain")) or ""
        kind = job.get("employmentType")
        return self._posting(
            job_id=jid,
            title=job.get("title"),
            urls=[job.get("jobUrl"), job.get("applyUrl")],
            fallback_url=f"https://jobs.ashbyhq.com/{_q(self.slug)}/{_q(jid)}" if jid else None,
            location="; ".join(unique) or None,
            country=country or _country_from_text(*unique),
            description=clean_text(text),
            employment_type=_lookup(_ASHBY_EMPLOYMENT, kind) or kind,
            remote=_workplace(job.get("workplaceType")),
            salary=self._compensation(job),
            posted_at=_parse_dt(job.get("publishedAt")),
            requirements=_li_items(html_desc, require_heading=True),
        )

    def _job_id_from_url(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.hostname != "jobs.ashbyhq.com":
            return None
        match = re.fullmatch(rf"/([^/]+)/({_UUID})(?:/application)?/?", parts.path)
        if match and self._slug_matches(match.group(1)):
            return match.group(2).lower()
        return None

    def _fetch_one(self, job_id: str) -> JobPosting | None:
        listing = self._cached() or self._refresh()
        raw = listing.ids.get(job_id)
        return None if raw is None else self._guard(self._parse, raw)

    def _check_one(self, job_id: str) -> bool | None:
        listing = self._cached() or self._refresh()
        if job_id in listing.ids:
            return self._item_open(listing.ids[job_id])
        if listing.complete and listing.ids:
            return False
        return None


# --------------------------------------------------------------------------- SmartRecruiters


class SmartRecruitersFeed(_BoardFeed):
    """SmartRecruiters public Posting API (``api.smartrecruiters.com/v1/companies``)."""

    kind = "smartrecruiters"
    hosts = ("api.smartrecruiters.com",)
    alt_exclude = ("smartrecruiters.com",)
    title_key = "name"
    page_size = 100
    max_pages = 10
    extra_details = 10

    def __init__(self, spec: str, arg: str | None, *, client: httpx.Client | None = None) -> None:
        super().__init__(spec, arg, client=client)
        self._detail_budget = 0

    def _api(self, *parts: str) -> str:
        path = "/".join(_q(p) for p in (self.slug, "postings", *parts))
        return f"https://api.smartrecruiters.com/v1/companies/{path}"

    def _fetch_listing(self) -> tuple[list[Any], bool]:
        items: list[Any] = []
        total: int | None = None
        for page in range(self.max_pages):
            params = {"limit": str(self.page_size), "offset": str(page * self.page_size)}
            data = _as_dict(self._http.get_json(self._api(), params))
            content = data.get("content")
            if not isinstance(content, list):
                raise self._format_error("missing 'content' list")
            items += content
            found = data.get("totalFound")
            ok = isinstance(found, int) and not isinstance(found, bool) and found >= 0
            total = found if ok else None
            if len(content) < self.page_size or (total is not None and len(items) >= total):
                break
        return items, total is not None and len(items) >= total

    def _single(self, job_id: str) -> dict[str, Any] | None:
        data = self._http.get_json(self._api(job_id), not_found_ok=True)
        if data is not None and not isinstance(data, dict):
            raise self._format_error("posting is not an object")
        return data

    def search(self, query: SearchQuery) -> list[JobPosting]:
        listing = self._refresh()
        limit = _limit(query)
        self._detail_budget = limit + self.extra_details
        ranked = _rank(listing.items, query, self._title_of)
        return self._build_many(ranked, self._parse_with_detail, limit)

    def _parse_with_detail(self, raw: Any) -> JobPosting | None:
        summary = _require_dict(raw)
        job_id = _ident(summary.get("id"))
        if job_id is None:
            raise _Malformed("missing id")
        merged = summary
        if self._detail_budget > 0:
            self._detail_budget -= 1
            try:
                detail = self._single(job_id)
            except SourceBlockedError:
                raise
            except CompanySearcherError as exc:
                log.warning("%s: posting details unavailable (%s)", self.name, type(exc).__name__)
                detail = {}
            if detail is None:
                return None
            merged = {**summary, **{k: v for k, v in detail.items() if v is not None}}
        return self._parse(merged)

    def _parse(self, raw: Any) -> JobPosting:
        job = _require_dict(raw)
        jid = _ident(job.get("id"))
        loc = _as_dict(job.get("location"))
        country = _country_code(loc.get("country"))
        city, region = _one_line(loc.get("city")), _one_line(loc.get("region"))
        location = _one_line(loc.get("fullLocation")) or (
            ", ".join(dict.fromkeys(x for x in (city, region, country) if x)) or None
        )
        sections = _as_dict(_as_dict(job.get("jobAd")).get("sections"))
        parts: list[str] = []
        requirements: list[str] = []
        for key in (
            "companyDescription",
            "jobDescription",
            "qualifications",
            "additionalInformation",
        ):
            section = _as_dict(sections.get(key))
            text = section.get("text")
            if not isinstance(text, str):
                continue
            heading = _one_line(section.get("title"), 200)
            parts.append("\n".join(x for x in (heading, clean_text(text)) if x))
            if key == "qualifications":
                requirements = _li_items(text, require_heading=False)
        description = "\n".join(p for p in parts if p)
        if loc.get("hybrid") is True:
            mode: RemoteMode | None = RemoteMode.hybrid
        elif loc.get("remote") is True:
            mode = RemoteMode.remote
        elif loc.get("remote") is False:
            # "remote: false" only says "not fully remote"; keep hybrid hints from the text.
            inferred = _infer_remote(_one_line(job.get("name")) or "", location, description)
            mode = RemoteMode.onsite if inferred == RemoteMode.unknown else inferred
        else:
            mode = None
        return self._posting(
            job_id=jid,
            title=job.get("name"),
            urls=[job.get("postingUrl"), job.get("applyUrl")],
            fallback_url=f"https://jobs.smartrecruiters.com/{_q(self.slug)}/{_q(jid)}"
            if jid
            else None,
            company=_as_dict(job.get("company")).get("name"),
            location=location,
            country=country or _country_from_text(location),
            language=job.get("language"),
            description=description,
            employment_type=_as_dict(job.get("typeOfEmployment")).get("label"),
            remote=mode,
            posted_at=_parse_dt(job.get("releasedDate")),
            reference_number=job.get("refNumber"),
            requirements=requirements,
            status=PostingStatus.closed if job.get("active") is False else PostingStatus.open,
        )

    def _job_id_from_url(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.hostname not in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com"):
            return None
        match = re.fullmatch(r"/([^/]+)/([0-9]{6,20})(?:-[^/]*)?/?", parts.path)
        if match and self._slug_matches(match.group(1)):
            return match.group(2)
        return None

    def _fetch_one(self, job_id: str) -> JobPosting | None:
        data = self._single(job_id)
        return None if data is None else self._guard(self._parse, data)

    def _check_one(self, job_id: str) -> bool | None:
        data = self._single(job_id)
        if data is None or data.get("active") is False:
            return False
        return True if _ident(data.get("id")) or _one_line(data.get("name")) else None


# --------------------------------------------------------------------------- aggregators


def _search_pairs(query: SearchQuery) -> list[tuple[str | None, str | None]]:
    terms: list[str | None] = [*(_clean_terms(query.titles, 5) or _clean_terms(query.keywords, 5))]
    places: list[str | None] = [*_clean_terms(query.locations, 3)]
    return [(t, p) for t in (terms or [None]) for p in (places or [None])]


def _interleave(groups: list[list[JobPosting]], limit: int) -> list[JobPosting]:
    out: list[JobPosting] = []
    seen: set[str] = set()
    for row in itertools.zip_longest(*groups):
        for posting in row:
            if posting is None:
                continue
            key = posting.source_job_id or posting.url
            if key in seen:
                continue
            seen.add(key)
            out.append(posting)
            if len(out) >= limit:
                return out
    return out


def _max_age(query: SearchQuery) -> int | None:
    value = query.max_age_days
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    return max(0, min(100, value))


# --------------------------------------------------------------------------- Bundesagentur

_BA_REFNR = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{4,59}")
_BA_EMPLOYMENT = {
    "VOLLZEIT": "full-time",
    "TEILZEIT": "part-time",
    "MINIJOB": "mini-job",
    "SCHICHT_NACHTARBEIT_WOCHENENDE": "shift work",
}
_BA_PUBLIC_HOSTS = ("www.arbeitsagentur.de", "arbeitsagentur.de")


class BundesagenturFeed(_Feed):
    """Bundesagentur fuer Arbeit Jobsuche API (public client id, no personal credentials)."""

    kind = "bundesagentur"
    hosts = ("rest.arbeitsagentur.de",)
    alt_exclude = ("arbeitsagentur.de",)
    base = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
    max_pages = 5

    def _http_options(self) -> dict[str, Any]:
        return {"headers": {"X-API-Key": "jobboerse-jobsuche"}}

    @staticmethod
    def _refnr(value: Any) -> str | None:
        ref = _ident(value)
        return ref if ref and _BA_REFNR.fullmatch(ref) else None

    @staticmethod
    def _public_url(refnr: str | None) -> str | None:
        return f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{_q(refnr)}" if refnr else None

    @staticmethod
    def _place(place: dict[str, Any]) -> str | None:
        parts = (_one_line(place.get("ort")), _one_line(place.get("region")))
        return ", ".join(dict.fromkeys(p for p in parts if p)) or None

    @staticmethod
    def _country(place: dict[str, Any], location: str | None) -> str | None:
        land = place.get("land")
        found = _country_code(land) or _country_from_text(location)
        return found or ("DE" if land in (None, "") else None)

    def search(self, query: SearchQuery) -> list[JobPosting]:
        limit = _limit(query)
        if limit == 0:
            return []
        pairs = _search_pairs(query)
        quota = math.ceil(limit / len(pairs))
        groups = [self._search_pair(was, wo, quota, _max_age(query)) for was, wo in pairs]
        return _interleave(groups, limit)

    def _search_pair(
        self, was: str | None, wo: str | None, quota: int, max_age: int | None
    ) -> list[JobPosting]:
        size = max(1, min(50, quota))
        params = {"angebotsart": "1", "size": str(size)}
        if was:
            params["was"] = was
        if wo:
            params["wo"] = wo
        if max_age is not None:
            params["veroeffentlichtseit"] = str(max_age)
        raw: list[Any] = []
        for page in range(1, self.max_pages + 1):
            data = self._http.get_json(f"{self.base}/pc/v6/jobs", {**params, "page": str(page)})
            if not isinstance(data, dict):
                raise self._format_error("search result is not an object")
            items = data.get("stellenangebote")
            items = [] if items is None else items
            if not isinstance(items, list):
                raise self._format_error("'stellenangebote' is not a list")
            raw += items
            total = _num(data.get("maxErgebnisse"))
            if (
                len(items) < size
                or len(raw) >= quota
                or (total is not None and page * size >= total)
            ):
                break
        return self._build_many(raw, self._parse_summary, quota)

    def _parse_summary(self, raw: Any) -> JobPosting:
        item = _require_dict(raw)
        refnr = self._refnr(item.get("refnr")) or self._refnr(item.get("referenznummer"))
        place = _as_dict(item.get("arbeitsort"))
        location = self._place(place)
        return self._posting(
            job_id=refnr,
            title=_first(item.get("titel"), item.get("beruf")),
            fallback_url=self._public_url(refnr),
            company=item.get("arbeitgeber"),
            location=location,
            country=self._country(place, location),
            posted_at=_parse_dt(item.get("aktuelleVeroeffentlichungsdatum"))
            or _parse_dt(item.get("modifikationsTimestamp")),
            reference_number=refnr,
            alt_urls=[item.get("externeUrl")],
        )

    def _detail(self, refnr: str) -> dict[str, Any] | None:
        code = quote(base64.b64encode(refnr.encode("ascii")).decode("ascii"), safe="=")
        data = self._http.get_json(f"{self.base}/pc/v4/jobdetails/{code}", not_found_ok=True)
        if data is not None and not isinstance(data, dict):
            raise self._format_error("job details are not an object")
        return data

    def _parse_detail(self, raw: Any, requested: str) -> JobPosting:
        job = _require_dict(raw)
        refnr = self._refnr(job.get("referenznummer")) or self._refnr(job.get("refnr")) or requested
        places = [_as_dict(p) for p in _as_list(job.get("arbeitsorte"))]
        place = places[0] if places else _as_dict(job.get("arbeitsort"))
        location = self._place(place)
        models = [m for m in _as_list(job.get("arbeitszeitmodelle")) if isinstance(m, str)]
        employment = ", ".join(
            dict.fromkeys(_BA_EMPLOYMENT[m] for m in models if m in _BA_EMPLOYMENT)
        )
        body = _first_str(job.get("stellenangebotsBeschreibung"), job.get("stellenbeschreibung"))
        return self._posting(
            job_id=refnr,
            title=_first(job.get("stellenangebotsTitel"), job.get("titel"), job.get("beruf")),
            fallback_url=self._public_url(refnr),
            company=_first(job.get("arbeitgeber"), job.get("firma")),
            location=location,
            country=self._country(place, location),
            description=clean_text(body) if body else "",
            employment_type=employment or None,
            remote=RemoteMode.hybrid if "HEIM_TELEARBEIT" in models else None,
            posted_at=_parse_dt(job.get("aktuelleVeroeffentlichungsdatum"))
            or _parse_dt(job.get("ersteVeroeffentlichungsdatum")),
            reference_number=refnr,
            requirements=_li_items(body or "", require_heading=True),
            alt_urls=[job.get("allianzpartnerUrl"), job.get("externeUrl")],
        )

    def _refnr_from_url(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.hostname not in _BA_PUBLIC_HOSTS:
            return None
        match = re.fullmatch(r"/jobsuche/jobdetail/([^/]+)/?", parts.path)
        return self._refnr(match.group(1)) if match else None

    def fetch(self, url: str) -> JobPosting | None:
        refnr = self._refnr_from_url(safe_url(url))
        if refnr is None:
            return None
        data = self._detail(refnr)
        if data is None:
            return None
        return self._guard(lambda raw: self._parse_detail(raw, refnr), data)

    def is_open(self, posting: JobPosting) -> bool | None:
        if posting.source != self.name:
            return None
        refnr = self._refnr(posting.source_job_id) or self._refnr(posting.reference_number)
        if refnr is None:
            return None
        data = self._detail(refnr)
        if data is None:
            return False
        title = _first(data.get("stellenangebotsTitel"), data.get("titel"), data.get("beruf"))
        ref = self._refnr(data.get("referenznummer")) or self._refnr(data.get("refnr"))
        return True if title or ref else None


# --------------------------------------------------------------------------- Adzuna

_ADZUNA_TIME = {"full_time": "full-time", "part_time": "part-time"}
_ADZUNA_TYPE = {"permanent": "permanent", "contract": "contract"}
_SECRET_PARAMS = frozenset({"app_id", "app_key"})
_SECRET_QUERY = re.compile(r"((?:^|[?&])app_(?:id|key)=)[^&#\s\"']*", re.I)


class _RedactQuerySecrets(logging.Filter):
    """Mask Adzuna credentials in httpx's ``HTTP Request: GET <url>`` log lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and any("app_" in str(a) for a in args):
            record.args = tuple(
                _SECRET_QUERY.sub(r"\1***", str(a)) if "app_" in str(a) else a for a in args
            )
        if isinstance(record.msg, str) and "app_" in record.msg:
            record.msg = _SECRET_QUERY.sub(r"\1***", record.msg)
        return True


_httpx_log = logging.getLogger("httpx")
if not any(isinstance(f, _RedactQuerySecrets) for f in _httpx_log.filters):
    _httpx_log.addFilter(_RedactQuerySecrets())


class AdzunaFeed(_Feed):
    """Adzuna search API. Needs the ``adzuna_id``/``adzuna_key`` secrets.

    Adzuna returns tracking redirect links and no stable public per-job endpoint, so
    ``fetch`` and ``is_open`` honestly return ``None`` instead of guessing.
    """

    kind = "adzuna"
    hosts = ("api.adzuna.com",)
    max_pages = 5

    def __init__(self, spec: str, arg: str | None, *, client: httpx.Client | None = None) -> None:
        super().__init__(spec, arg, client=client)
        self.country_code = (arg or "").lower()
        self.currency = ADZUNA_COUNTRIES.get(self.country_code)
        self._creds: tuple[str, str] | None = None

    def _http_options(self) -> dict[str, Any]:
        return {"unauthorized_is_config": True}

    def _credentials(self) -> tuple[str, str]:
        if self._creds is not None:
            return self._creds
        try:
            from companysearcher.storage.secrets import get_secret
        except ImportError:
            raise ConfigError(
                "Adzuna credentials are unavailable: the secrets store could not be loaded."
            ) from None
        try:
            app_id, app_key = get_secret("adzuna_id"), get_secret("adzuna_key")
        except ConfigError:
            raise
        except Exception:
            raise ConfigError(
                "Adzuna credentials could not be read from the secrets store."
            ) from None
        if not all(isinstance(v, str) and v.strip() for v in (app_id, app_key)):
            raise ConfigError(
                "Adzuna needs the 'adzuna_id' and 'adzuna_key' secrets.",
                "companysearcher secret adzuna_id",
            )
        self._creds = (app_id.strip(), app_key.strip())
        return self._creds

    def search(self, query: SearchQuery) -> list[JobPosting]:
        limit = _limit(query)
        if limit == 0:
            return []
        creds = self._credentials()
        pairs = _search_pairs(query)
        quota = math.ceil(limit / len(pairs))
        groups = [self._search_pair(w, p, quota, _max_age(query), creds) for w, p in pairs]
        return _interleave(groups, limit)

    def _search_pair(
        self,
        what: str | None,
        where: str | None,
        quota: int,
        max_age: int | None,
        creds: tuple[str, str],
    ) -> list[JobPosting]:
        size = max(1, min(50, quota))
        params = {
            "app_id": creds[0],
            "app_key": creds[1],
            "results_per_page": str(size),
            "sort_by": "date",
            "content-type": "application/json",
        }
        if what:
            params["what"] = what
        if where:
            params["where"] = where
        if max_age is not None:
            params["max_days_old"] = str(max(1, max_age))
        raw: list[Any] = []
        for page in range(1, self.max_pages + 1):
            url = f"https://api.adzuna.com/v1/api/jobs/{self.country_code}/search/{page}"
            data = self._http.get_json(url, params)
            if not isinstance(data, dict):
                raise self._format_error("search result is not an object")
            results = data.get("results")
            if not isinstance(results, list):
                raise self._format_error("missing 'results' list")
            raw += results
            total = _num(data.get("count"))
            if (
                len(results) < size
                or len(raw) >= quota
                or (total is not None and len(raw) >= total)
            ):
                break
        return self._build_many(raw, self._parse, quota)

    def _public_link(self, value: Any) -> str | None:
        """Adzuna redirect link with credentials and credential-bearing parameters removed."""
        if not isinstance(value, str):
            return None
        try:
            url = safe_url(value)
        except ValueError:
            return None
        secrets = [s for s in (self._creds or ()) if s]
        parts = urlsplit(url)
        kept = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in _SECRET_PARAMS and not any(s in k or s in v for s in secrets)
        ]
        clean = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), ""))
        if any(s in clean or s in unquote(clean) for s in secrets):
            return None
        return clean

    def _parse(self, raw: Any) -> JobPosting:
        job = _require_dict(raw)
        link = self._public_link(job.get("redirect_url"))
        if link is None:
            raise _Malformed("missing or unusable redirect_url")
        place = _as_dict(job.get("location"))
        predicted = _truthy(job.get("salary_is_predicted"))
        salary = (
            _NO_SALARY
            if predicted
            else _salary(job.get("salary_min"), job.get("salary_max"), self.currency)
        )
        terms = (
            _lookup(_ADZUNA_TIME, job.get("contract_time")),
            _lookup(_ADZUNA_TYPE, job.get("contract_type")),
        )
        description = job.get("description") if isinstance(job.get("description"), str) else ""
        return self._posting(
            job_id=job.get("id"),
            title=job.get("title"),
            urls=[link],
            company=_as_dict(job.get("company")).get("display_name"),
            location=place.get("display_name"),
            country=self.country_code.upper(),
            description=clean_text(description),
            employment_type=", ".join(t for t in terms if t) or None,
            salary=salary,
            posted_at=_parse_dt(job.get("created")),
        )

    def fetch(self, url: str) -> JobPosting | None:
        safe_url(url)
        return None

    def is_open(self, posting: JobPosting) -> bool | None:
        return None


# --------------------------------------------------------------------------- factory

_FEEDS: dict[str, type[_Feed]] = {
    "greenhouse": GreenhouseFeed,
    "lever": LeverFeed,
    "lever-eu": LeverFeed,
    "ashby": AshbyFeed,
    "smartrecruiters": SmartRecruitersFeed,
    "bundesagentur": BundesagenturFeed,
    "adzuna": AdzunaFeed,
}


def make_feed(spec: str, *, client: httpx.Client | None = None) -> JobSource:
    """Create a public API feed from a spec such as ``greenhouse:acme`` or ``adzuna:de``.

    Raises ``ValueError`` for malformed specs; no network access happens here.
    """
    kind, arg = parse_spec(spec)
    feed: JobSource = _FEEDS[kind](spec, arg, client=client)
    return feed
