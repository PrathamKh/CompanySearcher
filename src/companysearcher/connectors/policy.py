"""Access decisions are persistent, including blocks encountered during rechecks."""

import json
import logging
import re
import time
from datetime import UTC, timedelta
from random import uniform
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from companysearcher.config import browser_options, data_dir, get_settings
from companysearcher.connectors.feeds import FEED_KINDS, clean_text, make_feed, parse_spec, safe_url
from companysearcher.domain import JobPosting, SearchQuery
from companysearcher.domain import SourceAccessMode as Mode
from companysearcher.errors import ConfigError, SourceBlockedError
from companysearcher.storage import repos
from companysearcher.storage.db import utcnow

PUBLIC = frozenset(FEED_KINDS)
RESTRICTED = {
    "linkedin": "linkedin.com",
    "indeed": "indeed.com",
    "stepstone": "stepstone.de",
    "glassdoor": "glassdoor.com",
    "google": "google.com",
    "workday": "myworkdayjobs.com",
}
PORTALS = {
    "linkedin": "LinkedIn",
    "stepstone": "StepStone",
    "indeed": "Indeed",
    "glassdoor": "Glassdoor",
    "google": "Google Jobs",
    "workday": "Workday",
}


def listing_source(url: str) -> str:
    """Classify user-supplied links, never grant browser permissions from this list."""
    host = urlsplit(safe_url(url)).hostname or ""
    for name, base in RESTRICTED.items():
        domains = [base]
        if name in ("stepstone", "indeed", "glassdoor", "google"):
            domains += [
                f"{name}.{suffix}" for suffix in ("de", "fr", "nl", "co.uk", "at", "be", "com")
            ]
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return name
    return "manual"


def normalize_spec(spec: str) -> str:
    name, sep, arg = spec.strip().partition(":")
    name = name.strip().casefold()
    if name in ("alerts", "adzuna"):
        arg = arg.casefold()
    return name + sep + arg.strip()


def local_alerts(spec: str) -> bool:
    return spec.startswith("alerts:") or (spec in RESTRICTED and access(spec) == Mode.notify_only)


def provider(spec: str) -> str:
    return spec.partition(":")[0].lower()


def access(spec: str) -> Mode:
    base = provider(spec)
    state = repos.get_source_state(base)
    if state and state.cooldown_until:
        if state.cooldown_until.replace(tzinfo=UTC) > utcnow():
            return Mode.notify_only
        restored = Mode.api if base in PUBLIC else Mode.notify_only
        repos.set_source_state(base, restored)
        return restored
    if state:
        return Mode(state.access_mode)
    return Mode.api if base in PUBLIC else Mode.notify_only


def set_access(name: str, enabled: bool) -> None:
    if name not in PUBLIC | RESTRICTED.keys():
        raise ConfigError("Unknown provider")
    row = repos.get_source_state(name)
    if row and row.cooldown_until and row.cooldown_until.replace(tzinfo=UTC) > utcnow():
        raise ConfigError(f"Cooldown active until {row.cooldown_until} UTC: {row.reason}")
    mode = Mode.api if name in PUBLIC else Mode.scrape_opt_in
    repos.set_source_state(name, mode if enabled else Mode.notify_only)


def downgrade(exc: SourceBlockedError) -> str:
    until = utcnow() + timedelta(days=get_settings().source_cooldown_days)
    repos.set_source_state(provider(exc.source), Mode.notify_only, until, exc.reason)
    message = f"{exc}. Notify only until {until:%Y-%m-%d %H:%M} UTC."
    logging.warning(message)
    return message


def check_url(name: str, url: str) -> None:
    u = urlsplit(safe_url(url))
    host = u.hostname or ""
    domain = RESTRICTED[name]
    if (
        u.scheme != "https"
        or u.username
        or u.password
        or u.port not in (None, 443)
        or (host != domain and not host.endswith("." + domain))
    ):
        raise ConfigError(f"Supply an https://{domain} search URL for {name}.")


def validate_sources(specs: list[str]) -> None:
    if not specs:
        raise ConfigError("Select at least one search source.")
    for spec in specs:
        base, _, url = spec.partition(":")
        if base == "alerts":
            if url not in PORTALS:
                raise ConfigError("Choose alerts:linkedin, alerts:stepstone or another portal.")
        elif base in RESTRICTED:
            if url:
                check_url(base, url)
            elif access(base) == Mode.scrape_opt_in:
                raise ConfigError(f"Specify {base}:https://... for permitted browser access.")
        else:
            parse_spec(spec)


def robots(name: str, url: str) -> None:
    check_url(name, url)
    check_robots(name, url)


def check_robots(name: str, url: str) -> None:
    """Check a URL after the caller has verified its provider and host."""
    response = httpx.get(urljoin(url, "/robots.txt"), timeout=10, follow_redirects=False)
    if response.status_code == 404:
        return
    if response.status_code != 200 or "<html" in response.text.lower():
        raise SourceBlockedError(name, f"robots.txt unavailable ({response.status_code})")
    rules = RobotFileParser()
    rules.parse(response.text.splitlines())
    if not rules.can_fetch("CompanySearcher", url):
        raise SourceBlockedError(name, "robots.txt disallows this URL")
    if delay := rules.crawl_delay("CompanySearcher"):
        time.sleep(delay)


def structured_jobs(name: str, url: str, html: str) -> list[JobPosting]:
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one(
        'input[type=password], iframe[src*="captcha"], [id*="captcha"]'
    ) or re.search(
        r"verify (?:that )?you are human|two.factor authentication|sign in to continue|captcha",
        soup.get_text(" ", strip=True),
        re.I,
    ):
        raise SourceBlockedError(name, "Login, CAPTCHA or verification required")
    jobs = []
    for tag in soup.select('script[type="application/ld+json"]'):
        try:
            obj = json.loads(tag.get_text())
        except json.JSONDecodeError:
            logging.warning("Invalid structured data at %s", name)
            continue
        queue = obj if isinstance(obj, list) else [obj]
        while queue:
            row = queue.pop()
            if not isinstance(row, dict):
                continue
            for key in ("@graph", "itemListElement", "item"):
                items = row.get(key, [])
                queue.extend(items if isinstance(items, list) else [items])
            if row.get("@type") != "JobPosting":
                continue
            link = row.get("url") or url
            if not isinstance(link, str):
                raise ConfigError(f"{name}: malformed structured posting URL")
            target = urljoin(url, link)
            check_url(name, target)
            location = row.get("jobLocation") or {}
            if isinstance(location, list):
                location = location[0]
            address = location.get("address", {}) if isinstance(location, dict) else {}
            if not isinstance(address, dict):
                address = {}
            organization = row.get("hiringOrganization")
            company = organization.get("name") if isinstance(organization, dict) else None
            if company and row.get("title"):
                jobs.append(
                    JobPosting.create(
                        source=name,
                        url=target,
                        title=clean_text(row["title"]),
                        company=clean_text(company),
                        location=address.get("addressLocality"),
                        country=address.get("addressCountry")
                        if isinstance(address.get("addressCountry"), str)
                        else None,
                        description_text=clean_text(row.get("description", "")),
                        access_mode=Mode.scrape_opt_in,
                    )
                )
    return jobs


class BrowserFeed:
    default_access_mode = Mode.notify_only

    def __init__(self, spec: str):
        self.name, _, self.url = spec.partition(":")
        check_url(self.name, self.url)

    def search(self, query: SearchQuery) -> list[JobPosting]:
        if access(self.name) != Mode.scrape_opt_in:
            raise ConfigError("Browser access is disabled.")
        robots(self.name, self.url)
        time.sleep(uniform(2, 4))
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                data_dir() / "browsers" / self.name,
                **browser_options(),
                headless=False,
                service_workers="block",
                java_script_enabled=False,
            )
            try:
                page = context.new_page()
                page.route(
                    "**/*",
                    lambda route: (
                        route.continue_()
                        if route.request.url == self.url and route.request.is_navigation_request()
                        else route.abort()
                    ),
                )
                response = page.goto(self.url, wait_until="domcontentloaded")
                if not response or response.status != 200 or page.url != self.url:
                    raise SourceBlockedError(self.name, "Blocked or redirected")
                jobs = structured_jobs(self.name, self.url, page.content())
                if not jobs:
                    raise SourceBlockedError(
                        self.name, "No visible structured postings; import manually"
                    )
                return jobs[: query.limit]
            finally:
                context.close()

    def is_open(self, posting: JobPosting) -> None:
        return None

    def fetch(self, url: str) -> None:
        raise ConfigError("Use manual import for individual URLs.")


def source(spec: str):
    if access(spec) == Mode.notify_only:
        raise ConfigError(f"{provider(spec)}: notify only; use paste or an allowed API.")
    if provider(spec) in RESTRICTED:
        return BrowserFeed(spec)
    return make_feed(spec)
