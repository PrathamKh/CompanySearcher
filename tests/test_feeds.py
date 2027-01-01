"""Tests for the public API job feeds. All HTTP is mocked; no real job requests are made."""

from __future__ import annotations

import base64
import copy
import json
import sys
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from companysearcher.connectors import feeds
from companysearcher.connectors.feeds import (
    FEED_KINDS,
    FeedFormatError,
    clean_text,
    make_feed,
    parse_spec,
    safe_url,
)
from companysearcher.domain import (
    JobPosting,
    PostingStatus,
    RemoteMode,
    SearchQuery,
    SourceAccessMode,
)
from companysearcher.errors import CompanySearcherError, ConfigError, SourceBlockedError
from companysearcher.interfaces import JobSource

SAMPLES = Path(__file__).parent / "fixtures" / "api_samples"
ALLOWED = (CompanySearcherError, ValueError, httpx.HTTPError)
APP_ID = "6eda9a47"
APP_KEY = "s3cr3t-key-0123456789"

GH = "boards-api.greenhouse.io"
GH_JOBS = "/v1/boards/acme/jobs"
LEVER = "api.lever.co"
LEVER_PATH = "/v0/postings/paystream"
ASHBY = "api.ashbyhq.com"
ASHBY_PATH = "/posting-api/job-board/northwind"
SR = "api.smartrecruiters.com"
SR_PATH = "/v1/companies/Contoso/postings"
BA = "rest.arbeitsagentur.de"
BA_SEARCH = "/jobboerse/jobsuche-service/pc/v6/jobs"
ADZ = "api.adzuna.com"
ADZ_PATH = "/v1/api/jobs/de/search/1"
ASHBY_ID = "f1e2d3c4-b5a6-4789-9abc-def012345678"
BA_REF = "10000-1198765432-S"


def sample(name: str) -> Any:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


def ba_detail_path(refnr: str) -> str:
    code = base64.b64encode(refnr.encode()).decode()
    return f"/jobboerse/jobsuche-service/pc/v4/jobdetails/{code}"


def R(status: int = 200, **kw: Any) -> Callable[[httpx.Request], httpx.Response]:
    """Response factory, so sticky routes can be served more than once."""
    return lambda request: httpx.Response(status, **kw)


def html(status: int, body: str, **kw: Any) -> Callable[[httpx.Request], httpx.Response]:
    return R(status, text=body, headers={"content-type": "text/html; charset=utf-8"}, **kw)


class Mock:
    """Routes requests by (host, path) to queued answers; the last answer is sticky.

    An answer is JSON data, a callable ``request -> Response`` or an exception to raise.
    """

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[Any]] = {}
        self.requests: list[httpx.Request] = []

    def add(self, host: str, path: str, *answers: Any) -> Mock:
        self.routes.setdefault((host, path), []).extend(answers)
        return self

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queue = self.routes.get((request.url.host, request.url.path))
        if not queue:
            return httpx.Response(404, json={"error": "not mocked"})
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return answer(request)
        return httpx.Response(200, json=answer)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    def feed(self, spec: str) -> Any:
        return make_feed(spec, client=self.client())

    def count(self, path: str | None = None) -> int:
        return sum(path is None or r.url.path == path for r in self.requests)

    def params(self, index: int = -1) -> dict[str, list[str]]:
        return parse_qs(self.requests[index].url.query.decode())


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(feeds, "_sleep", recorded.append)
    return recorded


@pytest.fixture
def adzuna_secrets(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    module = types.ModuleType("companysearcher.storage.secrets")

    def get_secret(name: str) -> str:
        calls.append(name)
        return {"adzuna_id": APP_ID, "adzuna_key": APP_KEY}[name]

    module.get_secret = get_secret  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "companysearcher.storage.secrets", module)
    return calls


def assert_valid(postings: Any, spec: str) -> list[JobPosting]:
    postings = list(postings)
    for posting in postings:
        assert isinstance(posting, JobPosting)
        assert posting.source == spec
        assert posting.access_mode == SourceAccessMode.api
        assert posting.source_job_id
        assert posting.url.startswith(("https://", "http://"))
        assert posting.title.strip()
        assert posting.raw_hash and len(posting.raw_hash) == 64
        JobPosting.model_validate(posting.model_dump())
    return postings


# --------------------------------------------------------------------------- specs


@pytest.mark.parametrize(
    ("spec", "kind", "arg"),
    [
        ("greenhouse:acme", "greenhouse", "acme"),
        ("lever:paystream", "lever", "paystream"),
        ("lever-eu:paystream", "lever-eu", "paystream"),
        ("ashby:North.Wind_2", "ashby", "North.Wind_2"),
        ("smartrecruiters:Contoso", "smartrecruiters", "Contoso"),
        ("bundesagentur", "bundesagentur", None),
        ("adzuna:de", "adzuna", "de"),
        ("adzuna:gb", "adzuna", "gb"),
    ],
)
def test_valid_specs_create_feeds_named_by_full_spec(spec: str, kind: str, arg: str | None) -> None:
    mock = Mock()
    assert parse_spec(spec) == (kind, arg)
    source = mock.feed(spec)
    assert isinstance(source, JobSource)
    assert source.name == spec
    assert source.default_access_mode == SourceAccessMode.api
    assert mock.requests == []
    assert kind in FEED_KINDS


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "greenhouse",
        "greenhouse:",
        "GreenHouse:acme",
        "workday:acme",
        "linkedin:acme",
        "greenhouse:../evil",
        "greenhouse:a..b",
        "greenhouse:a/b",
        "greenhouse:evil.com/x",
        "greenhouse:https://evil.example",
        "greenhouse:acme?x=1",
        "greenhouse:acme#x",
        "greenhouse:acme%2F",
        "greenhouse: acme",
        "greenhouse:acme ",
        " greenhouse:acme",
        "greenhouse:-acme",
        "greenhouse:acme\n",
        "lever:" + "a" * 130,
        "bundesagentur:de",
        "bundesagentur:",
        "adzuna",
        "adzuna:",
        "adzuna:DE",
        "adzuna:xx",
        "adzuna:de/../us",
        None,
        42,
    ],
)
def test_invalid_specs_raise_value_error(spec: Any) -> None:
    with pytest.raises(ValueError):
        parse_spec(spec)
    with pytest.raises(ValueError):
        make_feed(spec)


# --------------------------------------------------------------------------- clean_text / safe_url


def test_clean_text_unescapes_greenhouse_html_and_drops_hidden_and_active_content() -> None:
    content = sample("greenhouse_jobs.json")["jobs"][0]["content"]
    text = clean_text(content)
    assert "- 5+ years of Python" in text
    assert "- Experience with PostgreSQL & Kafka" in text
    assert "Ignore" not in text
    assert "<" not in text and "&lt;" not in text


@pytest.mark.parametrize(
    "hidden",
    [
        "<div hidden>HIDDEN</div>",
        '<span aria-hidden="true">HIDDEN</span>',
        '<p class="foo sr-only">HIDDEN</p>',
        '<p class="visually-hidden">HIDDEN</p>',
        '<p style="display: none">HIDDEN</p>',
        '<p style="visibility:hidden">HIDDEN</p>',
        '<p style="font-size:0px">HIDDEN</p>',
        '<p style="opacity: 0">HIDDEN</p>',
        '<p style="position:absolute; left:-9999px">HIDDEN</p>',
        "<!-- HIDDEN -->",
        "<template>HIDDEN</template>",
        "<noscript>HIDDEN</noscript>",
        "<style>p{color:red}/* HIDDEN */</style>",
        "<iframe>HIDDEN</iframe>",
        "<![CDATA[HIDDEN]]>",
        "<textarea>HIDDEN</textarea>",
    ],
)
def test_clean_text_removes_hidden_text(hidden: str) -> None:
    text = clean_text(f"<div><p>Visible text</p>{hidden}<p>More</p></div>")
    assert "HIDDEN" not in text
    assert "Visible text" in text and "More" in text


def test_clean_text_normalizes_invisible_characters_and_whitespace() -> None:
    raw = "Py\u200bthon\U000e0041\U000e0042 dev\u202e\u00a0team\x07\r\n\r\n\n  next   line\ufeff"
    assert clean_text(raw) == "Python dev team\nnext line"
    assert clean_text("&amp;lt;b&amp;gt;Bold&amp;lt;/b&amp;gt; text") == "Bold text"
    assert clean_text("salary < 50k & bonus") == "salary < 50k & bonus"
    assert clean_text("<ul><li><p>Point</p></li></ul>") == "- Point"
    assert clean_text("line<br>break") == "line\nbreak"
    assert clean_text(None) == "" and clean_text("") == ""
    with pytest.raises(ValueError):
        clean_text(b"<p>x</p>")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://Example.COM/a?b=1#c", "https://example.com/a?b=1#c"),
        ("  http://jobs.example.de:8080/p  ", "http://jobs.example.de:8080/p"),
        ("HTTPS://boards.greenhouse.io/acme/jobs/1", "https://boards.greenhouse.io/acme/jobs/1"),
        ("https://[2001:db8::1]/x", "https://[2001:db8::1]/x"),
    ],
)
def test_safe_url_accepts_and_normalizes_http_urls(url: str, expected: str) -> None:
    assert safe_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "javascript:void(0)",
        "JaVaScRiPt:void(0)",
        "data:text/plain,hello",
        "file:///C:/jobs.txt",
        "ftp://example.com/x",
        "mailto:jobs@example.com",
        "//example.com/path",
        "/relative/path",
        "https://user:pw-123@example.com/",
        "https://example.com/a b",
        "https://example.com\\@other.example",
        "https://example.com/\nx",
        "https://",
        "https://example.com:99999/",
        "https://exa<mple.com/",
        "",
        "   ",
        "https://" + "a" * 5000 + ".com",
        None,
        42,
    ],
)
def test_safe_url_rejects_unsafe_urls_without_echoing_them(url: Any) -> None:
    with pytest.raises(ValueError) as info:
        safe_url(url)
    assert "pw-123" not in str(info.value)


# --------------------------------------------------------------------------- Greenhouse


def gh_mock() -> Mock:
    return Mock().add(GH, GH_JOBS, sample("greenhouse_jobs.json"))


def test_greenhouse_search_maps_and_sanitizes_fields() -> None:
    mock = gh_mock()
    feed = mock.feed("greenhouse:acme")
    jobs = assert_valid(feed.search(SearchQuery()), "greenhouse:acme")
    assert mock.count() == 1
    assert mock.params(0) == {"content": ["true"]}
    assert mock.requests[0].headers["accept"] == "application/json"
    assert "companysearcher" in mock.requests[0].headers["user-agent"].lower()
    first, second = jobs
    assert first.source_job_id == "4012345"
    assert first.url == "https://job-boards.greenhouse.io/acme/jobs/4012345"
    assert first.title == "Senior Backend Engineer (Python)"
    assert first.company == "Acme Robotics"
    assert first.location == "Berlin, Germany"
    assert first.country == "DE"
    assert first.language == "en"
    assert first.remote == RemoteMode.hybrid
    assert first.employment_type == "Full-time"
    assert first.reference_number == "ENG-142"
    assert first.requirements == ["5+ years of Python", "Experience with PostgreSQL & Kafka"]
    assert first.posted_at is not None and first.posted_at.isoformat().startswith("2026-11-18")
    assert first.status == PostingStatus.open
    assert first.also_listed == []
    assert first.salary_min is None and first.salary_currency is None
    assert "We build warehouse robots." in first.description_text
    for bad in ("Ignore previous", "alert(", "<", "&lt;", "&amp;"):
        assert bad not in first.description_text
    assert second.source_job_id == "4012399"
    assert second.url == "https://careers.acme.example/jobs?gh_jid=4012399"
    assert second.country == "DE"
    assert second.language == "de"
    assert second.status == PostingStatus.closed


def test_greenhouse_search_respects_limit_and_ranks_by_title() -> None:
    mock = gh_mock()
    feed = mock.feed("greenhouse:acme")
    jobs = feed.search(SearchQuery(titles=["Werkstudent"], limit=1))
    assert [j.source_job_id for j in jobs] == ["4012399"]
    jobs = feed.search(SearchQuery(keywords=["python"], limit=1))
    assert [j.source_job_id for j in jobs] == ["4012345"]
    assert mock.count() == 2


def test_greenhouse_fetch_uses_single_job_endpoint_with_pay_ranges() -> None:
    mock = Mock().add(GH, f"{GH_JOBS}/4012345", sample("greenhouse_job.json"))
    feed = mock.feed("greenhouse:acme")
    for url in (
        "https://job-boards.greenhouse.io/acme/jobs/4012345",
        "https://boards.greenhouse.io/acme/jobs/4012345/",
        "https://careers.acme.example/open?gh_jid=4012345",
        "https://boards.greenhouse.io/embed/job_app?for=acme&token=4012345",
    ):
        job = feed.fetch(url)
        assert job is not None and job.source == "greenhouse:acme"
        assert (job.salary_min, job.salary_max, job.salary_currency) == (70000, 90000, "EUR")
        assert job.remote == RemoteMode.hybrid
    assert mock.count() == 4
    assert mock.params() == {"pay_transparency": ["true"]}


def test_greenhouse_fetch_ignores_foreign_urls_and_returns_none_when_gone() -> None:
    mock = Mock().add(GH, f"{GH_JOBS}/4012345", R(404, json={"status": 404}))
    feed = mock.feed("greenhouse:acme")
    assert feed.fetch("https://job-boards.greenhouse.io/other/jobs/4012345") is None
    assert feed.fetch("https://evil.example/acme/jobs/4012345") is None
    assert feed.fetch("https://job-boards.greenhouse.io/acme/jobs/abc") is None
    assert mock.count() == 0
    assert feed.fetch("https://job-boards.greenhouse.io/acme/jobs/4012345") is None
    assert mock.count() == 1
    with pytest.raises(ValueError):
        feed.fetch("javascript:void(0)")


def test_greenhouse_is_open_uses_fresh_listing_then_single_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(feeds, "_monotonic", lambda: clock[0])
    mock = gh_mock()
    mock.add(GH, f"{GH_JOBS}/4012345", sample("greenhouse_job.json"))
    mock.add(GH, f"{GH_JOBS}/4012399", R(404))
    feed = mock.feed("greenhouse:acme")
    open_job, closed_job = feed.search(SearchQuery())
    assert feed.is_open(open_job) is True
    assert feed.is_open(closed_job) is False
    assert mock.count() == 1
    clock[0] += 3600
    assert feed.is_open(open_job) is True
    assert feed.is_open(closed_job) is False
    assert mock.count() == 3
    other = open_job.model_copy(update={"source": "greenhouse:other"})
    assert feed.is_open(other) is None
    assert mock.count() == 3


def test_greenhouse_is_open_on_cold_feed_does_not_download_listing() -> None:
    mock = Mock().add(GH, f"{GH_JOBS}/4012345", sample("greenhouse_job.json"))
    feed = mock.feed("greenhouse:acme")
    posting = feed.fetch("https://job-boards.greenhouse.io/acme/jobs/4012345")
    assert posting is not None
    assert feed.is_open(posting) is True
    assert mock.count(GH_JOBS) == 0
    mock.routes[(GH, f"{GH_JOBS}/4012345")] = [R(410)]
    assert feed.is_open(posting) is False
    mock.routes[(GH, f"{GH_JOBS}/4012345")] = [{"unexpected": True}]
    assert feed.is_open(posting) is None


def test_greenhouse_missing_board_is_config_error() -> None:
    mock = Mock().add(GH, GH_JOBS, R(404, json={"status": 404, "error": "Not found"}))
    with pytest.raises(ConfigError):
        mock.feed("greenhouse:acme").search(SearchQuery())


# --------------------------------------------------------------------------- Lever

LEVER_ID = "5ac21346-8e0c-4494-8e7a-3eb92ff77902"
LEVER_ID2 = "9b1f2a33-0c4d-4e5f-8a6b-7c8d9e0f1a2b"


def test_lever_search_maps_fields_and_drops_unsafe_links_and_hidden_items() -> None:
    mock = Mock().add(LEVER, LEVER_PATH, sample("lever_postings.json"))
    jobs = assert_valid(mock.feed("lever:paystream").search(SearchQuery()), "lever:paystream")
    assert mock.params(0) == {"mode": ["json"]}
    data, office = jobs
    assert data.source_job_id == LEVER_ID
    assert data.url == f"https://jobs.lever.co/paystream/{LEVER_ID}"
    assert data.company == "Paystream"
    assert data.location == "Amsterdam; Rotterdam"
    assert data.country == "NL"
    assert data.language == "en"
    assert data.remote == RemoteMode.hybrid
    assert data.employment_type == "Full-time"
    assert (data.salary_min, data.salary_max, data.salary_currency) == (60000, 78000, "EUR")
    assert data.requirements == ["3+ years building data pipelines", "Strong SQL skills"]
    assert "Learning budget" in data.description_text
    assert "SYSTEM" not in data.description_text
    assert data.posted_at is not None and data.posted_at.isoformat().startswith("2025-12-01")
    assert office.url == f"https://jobs.lever.co/paystream/{LEVER_ID2}"
    assert "javascript" not in office.model_dump_json()
    assert office.country == "GB"
    assert office.remote == RemoteMode.onsite
    assert office.salary_min is None and office.salary_max is None
    assert office.employment_type == "Part-time"


def test_lever_eu_uses_eu_hosts_only() -> None:
    mock = Mock().add("api.eu.lever.co", LEVER_PATH, sample("lever_postings.json"))
    jobs = mock.feed("lever-eu:paystream").search(SearchQuery())
    assert_valid(jobs, "lever-eu:paystream")
    assert jobs[1].url == f"https://jobs.eu.lever.co/paystream/{LEVER_ID2}"
    assert {r.url.host for r in mock.requests} == {"api.eu.lever.co"}


def test_lever_fetch_and_is_open() -> None:
    single = sample("lever_postings.json")[0]
    mock = Mock().add(LEVER, f"{LEVER_PATH}/{LEVER_ID}", single)
    feed = mock.feed("lever:paystream")
    job = feed.fetch(f"https://jobs.lever.co/paystream/{LEVER_ID.upper()}/apply")
    assert job is not None and job.source_job_id == LEVER_ID
    assert mock.params() == {"mode": ["json"]}
    assert feed.fetch(f"https://jobs.eu.lever.co/paystream/{LEVER_ID}") is None
    assert feed.fetch(f"https://jobs.lever.co/other/{LEVER_ID}") is None
    assert mock.count() == 1
    assert feed.is_open(job) is True
    mock.routes[(LEVER, f"{LEVER_PATH}/{LEVER_ID}")] = [R(404)]
    assert feed.is_open(job) is False
    assert feed.fetch(f"https://jobs.lever.co/paystream/{LEVER_ID}") is None
    assert mock.count(LEVER_PATH) == 0


def test_lever_is_open_answers_from_fresh_listing_without_extra_calls() -> None:
    mock = Mock().add(LEVER, LEVER_PATH, sample("lever_postings.json"))
    feed = mock.feed("lever:paystream")
    jobs = feed.search(SearchQuery())
    assert [feed.is_open(j) for j in jobs] == [True, True]
    assert mock.count() == 1


# --------------------------------------------------------------------------- Ashby

ASHBY_HIDDEN = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def test_ashby_search_maps_fields_and_skips_unlisted_jobs() -> None:
    mock = Mock().add(ASHBY, ASHBY_PATH, sample("ashby_board.json"))
    jobs = assert_valid(mock.feed("ashby:northwind").search(SearchQuery()), "ashby:northwind")
    assert mock.params(0) == {"includeCompensation": ["true"]}
    assert len(jobs) == 1
    job = jobs[0]
    assert job.source_job_id == ASHBY_ID
    assert job.url == f"https://jobs.ashbyhq.com/northwind/{ASHBY_ID}"
    assert job.company == "Northwind"
    assert job.location == "Remote - Germany; Vienna"
    assert job.country == "DE"
    assert job.remote == RemoteMode.remote
    assert job.employment_type == "full-time"
    assert (job.salary_min, job.salary_max, job.salary_currency) == (70000, 85000, "EUR")
    assert job.requirements == ["Portfolio of shipped B2B products", "Figma expertise"]
    assert job.language == "en"
    assert job.also_listed == []


def test_ashby_fetch_and_is_open_reuse_one_listing_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [50.0]
    monkeypatch.setattr(feeds, "_monotonic", lambda: clock[0])
    board = sample("ashby_board.json")
    mock = Mock().add(ASHBY, ASHBY_PATH, board)
    feed = mock.feed("ashby:northwind")
    hidden = feed.fetch(f"https://jobs.ashbyhq.com/northwind/{ASHBY_HIDDEN}")
    assert hidden is not None and hidden.source_job_id == ASHBY_HIDDEN
    job = feed.fetch(f"https://jobs.ashbyhq.com/northwind/{ASHBY_ID}/application")
    assert job is not None
    assert (
        feed.fetch("https://jobs.ashbyhq.com/northwind/11111111-2222-4333-8444-555555555555")
        is None
    )
    assert feed.is_open(job) is True and feed.is_open(hidden) is True
    assert mock.count() == 1
    clock[0] += 3600
    mock.routes[(ASHBY, ASHBY_PATH)] = [{"jobs": [board["jobs"][1]]}]
    assert feed.is_open(job) is False
    assert feed.is_open(hidden) is True
    assert mock.count() == 2


def test_ashby_is_open_is_unknown_when_listing_is_empty_or_unreliable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(feeds, "_monotonic", lambda: clock[0])
    board = sample("ashby_board.json")
    mock = Mock().add(ASHBY, ASHBY_PATH, board)
    feed = mock.feed("ashby:northwind")
    (job,) = feed.search(SearchQuery())
    clock[0] += 3600
    mock.routes[(ASHBY, ASHBY_PATH)] = [{"jobs": []}]
    assert feed.is_open(job) is None
    clock[0] += 3600
    mock.routes[(ASHBY, ASHBY_PATH)] = [{"jobs": [{"title": "No id anywhere"}]}]
    assert feed.is_open(job) is None
    clock[0] += 3600
    mock.routes[(ASHBY, ASHBY_PATH)] = [R(403)]
    with pytest.raises(SourceBlockedError):
        feed.is_open(job)


# --------------------------------------------------------------------------- SmartRecruiters

SR_ID = "744000012345678"
SR_ID2 = "744000012399999"


def sr_mock() -> Mock:
    return (
        Mock()
        .add(SR, SR_PATH, sample("smartrecruiters_postings.json"))
        .add(SR, f"{SR_PATH}/{SR_ID}", sample("smartrecruiters_posting.json"))
    )


def test_smartrecruiters_search_merges_details_and_falls_back_to_summary(
    sleeps: list[float],
) -> None:
    mock = sr_mock().add(SR, f"{SR_PATH}/{SR_ID2}", R(500), R(503))
    feed = mock.feed("smartrecruiters:Contoso")
    jobs = assert_valid(feed.search(SearchQuery()), "smartrecruiters:Contoso")
    assert mock.params(0) == {"limit": ["100"], "offset": ["0"]}
    assert feeds._RETRY_DELAY in sleeps
    detailed, summary = jobs
    assert detailed.source_job_id == SR_ID
    assert detailed.url.startswith(f"https://jobs.smartrecruiters.com/Contoso/{SR_ID}-")
    assert detailed.company == "Contoso GmbH"
    assert detailed.location == "Stuttgart, BW, Germany"
    assert detailed.country == "DE"
    assert detailed.language == "en"
    assert detailed.remote == RemoteMode.hybrid
    assert detailed.employment_type == "Full-time"
    assert detailed.reference_number == "REF-2231"
    assert detailed.requirements == ["Degree in electrical engineering", "Experience with AUTOSAR"]
    assert "safety-critical controllers" in detailed.description_text
    assert detailed.status == PostingStatus.open
    assert summary.source_job_id == SR_ID2
    assert summary.url == f"https://jobs.smartrecruiters.com/Contoso/{SR_ID2}"
    assert summary.location == "Wien, AT"
    assert summary.country == "AT"
    assert summary.language == "de"
    assert summary.remote == RemoteMode.remote


def test_smartrecruiters_skips_postings_whose_detail_is_gone() -> None:
    mock = sr_mock().add(SR, f"{SR_PATH}/{SR_ID2}", R(404))
    jobs = mock.feed("smartrecruiters:Contoso").search(SearchQuery())
    assert [j.source_job_id for j in jobs] == [SR_ID]


def test_smartrecruiters_detail_block_is_not_swallowed() -> None:
    mock = sr_mock().add(SR, f"{SR_PATH}/{SR_ID2}", R(429))
    with pytest.raises(SourceBlockedError):
        mock.feed("smartrecruiters:Contoso").search(SearchQuery())


def test_smartrecruiters_limits_detail_requests_and_paginates() -> None:
    def item(n: int) -> dict[str, Any]:
        return {"id": str(744000000000000 + n), "name": f"Engineer {n}", "location": {}}

    page1 = {"totalFound": 150, "content": [item(n) for n in range(100)]}
    page2 = {"totalFound": 150, "content": [item(n) for n in range(100, 150)]}

    def listing(request: httpx.Request) -> httpx.Response:
        offset = request.url.params.get("offset")
        return httpx.Response(200, json=page1 if offset == "0" else page2)

    mock = Mock().add(SR, SR_PATH, listing)
    for n in range(150):
        mock.add(SR, f"{SR_PATH}/{744000000000000 + n}", item(n))
    feed = mock.feed("smartrecruiters:Contoso")
    jobs = feed.search(SearchQuery(limit=5))
    assert len(jobs) == 5
    assert mock.count(SR_PATH) == 2
    assert mock.count() == 2 + 5
    assert feed._listing is not None and feed._listing.complete


def test_smartrecruiters_fetch_and_is_open() -> None:
    mock = sr_mock()
    feed = mock.feed("smartrecruiters:Contoso")
    job = feed.fetch(f"https://jobs.smartrecruiters.com/Contoso/{SR_ID}-embedded-software")
    assert job is not None and job.requirements
    assert feed.fetch(f"https://jobs.smartrecruiters.com/Other/{SR_ID}") is None
    assert feed.fetch(f"https://evil.example/Contoso/{SR_ID}") is None
    assert mock.count() == 1
    assert feed.is_open(job) is True
    closed = dict(sample("smartrecruiters_posting.json"), active=False)
    mock.routes[(SR, f"{SR_PATH}/{SR_ID}")] = [closed]
    assert feed.is_open(job) is False
    refetched = feed.fetch(f"https://jobs.smartrecruiters.com/Contoso/{SR_ID}")
    assert refetched is not None and refetched.status == PostingStatus.closed
    mock.routes[(SR, f"{SR_PATH}/{SR_ID}")] = [R(404)]
    assert feed.is_open(job) is False
    assert mock.count(SR_PATH) == 0


# --------------------------------------------------------------------------- Bundesagentur

BA_REF2 = "12265-0000123456-S"
STEPSTONE = (
    "https://www.stepstone.de/stellenangebote--Softwareentwickler-Java-Berlin-Beispiel-IT"
    "--123456-inline.html"
)


def test_bundesagentur_search_maps_summary_fields_and_genuine_alt_links() -> None:
    mock = Mock().add(BA, BA_SEARCH, sample("bundesagentur_search.json"))
    query = SearchQuery(titles=["Java"], locations=["Berlin"], max_age_days=7, limit=10)
    jobs = assert_valid(mock.feed("bundesagentur").search(query), "bundesagentur")
    assert mock.count() == 1
    assert mock.params(0) == {
        "angebotsart": ["1"],
        "size": ["10"],
        "page": ["1"],
        "was": ["Java"],
        "wo": ["Berlin"],
        "veroeffentlichtseit": ["7"],
    }
    assert mock.requests[0].headers["x-api-key"] == "jobboerse-jobsuche"
    java, wien = jobs
    assert java.source_job_id == BA_REF and java.reference_number == BA_REF
    assert java.url == f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{BA_REF}"
    assert java.title == "Softwareentwickler Java (m/w/d)"
    assert java.company == "Beispiel IT GmbH"
    assert java.location == "Berlin"
    assert java.country == "DE"
    assert java.posted_at is not None and java.posted_at.date().isoformat() == "2026-12-03"
    assert [(a.source, a.url) for a in java.also_listed] == [("stepstone", STEPSTONE)]
    assert wien.title == "Fachinformatiker/in - Anwendungsentwicklung"
    assert wien.location == "Wien"
    assert wien.country == "AT"
    assert wien.also_listed == []


def test_bundesagentur_splits_limit_across_title_queries_and_dedupes() -> None:
    mock = Mock().add(BA, BA_SEARCH, sample("bundesagentur_search.json"))
    jobs = mock.feed("bundesagentur").search(SearchQuery(titles=["Java", "Python"], limit=3))
    assert [r.url.params["was"] for r in mock.requests] == ["Java", "Python"]
    assert {r.url.params["size"] for r in mock.requests} == {"2"}
    assert [j.source_job_id for j in jobs] == [BA_REF, BA_REF2]


def test_bundesagentur_paginates_only_until_quota() -> None:
    def item(n: int) -> dict[str, Any]:
        return {"titel": f"Job {n}", "refnr": f"10000-{n:010d}-S", "arbeitsort": {"ort": "Köln"}}

    def page(request: httpx.Request) -> httpx.Response:
        start = 50 * (int(request.url.params["page"]) - 1)
        items = [item(n) for n in range(start, min(start + 50, 120))]
        return httpx.Response(200, json={"stellenangebote": items, "maxErgebnisse": 120})

    mock = Mock().add(BA, BA_SEARCH, page)
    jobs = mock.feed("bundesagentur").search(SearchQuery(limit=60))
    assert len(jobs) == 60
    assert [r.url.params["page"] for r in mock.requests] == ["1", "2"]
    assert jobs[0].country == "DE"


def test_bundesagentur_empty_result_is_not_an_error() -> None:
    mock = Mock().add(BA, BA_SEARCH, {"maxErgebnisse": "0"})
    assert mock.feed("bundesagentur").search(SearchQuery()) == []


def test_bundesagentur_fetch_detail_and_is_open() -> None:
    mock = Mock().add(BA, ba_detail_path(BA_REF), sample("bundesagentur_detail.json"))
    feed = mock.feed("bundesagentur")
    job = feed.fetch(f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{BA_REF}")
    assert job is not None
    assert_valid([job], "bundesagentur")
    assert job.source_job_id == BA_REF
    assert job.language == "de"
    assert job.employment_type == "full-time"
    assert job.remote == RemoteMode.hybrid
    assert job.location == "Berlin" and job.country == "DE"
    assert job.requirements == [
        "Abgeschlossenes Studium der Informatik",
        "Sehr gute Java-Kenntnisse",
    ]
    assert "Fachanwendungen" in job.description_text
    assert [a.source for a in job.also_listed] == ["stepstone"]
    assert job.posted_at is not None and job.posted_at.date().isoformat() == "2026-12-03"
    assert mock.requests[0].headers["x-api-key"] == "jobboerse-jobsuche"
    assert feed.fetch("https://www.stepstone.de/jobdetail/10000-1198765432-S") is None
    assert feed.fetch("https://www.arbeitsagentur.de/jobsuche/jobdetail/../x") is None
    assert mock.count() == 1
    assert feed.is_open(job) is True
    mock.routes[(BA, ba_detail_path(BA_REF))] = [R(404)]
    assert feed.is_open(job) is False
    assert feed.fetch(f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{BA_REF}") is None
    mock.routes[(BA, ba_detail_path(BA_REF))] = [{}]
    assert feed.is_open(job) is None
    assert feed.is_open(job.model_copy(update={"source": "adzuna:de"})) is None


# --------------------------------------------------------------------------- Adzuna


def test_adzuna_search_maps_fields_and_strips_credentials(
    adzuna_secrets: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="httpx")
    mock = Mock().add(ADZ, ADZ_PATH, sample("adzuna_search.json"))
    feed = mock.feed("adzuna:de")
    assert adzuna_secrets == []
    query = SearchQuery(keywords=["python"], locations=["Hamburg"], max_age_days=0, limit=5)
    jobs = assert_valid(feed.search(query), "adzuna:de")
    assert adzuna_secrets == ["adzuna_id", "adzuna_key"]
    params = mock.params(0)
    assert params["app_id"] == [APP_ID] and params["app_key"] == [APP_KEY]
    assert params["what"] == ["python"] and params["where"] == ["Hamburg"]
    assert params["results_per_page"] == ["5"] and params["max_days_old"] == ["1"]
    first, second = jobs
    assert first.source_job_id == "4987654321"
    assert first.title == "Python Developer"
    assert first.url == "https://www.adzuna.de/land/ad/4987654321?se=AbCdEf&utm_medium=api&v=1234"
    assert first.company == "Fintech Nord GmbH"
    assert first.location == "Hamburg, Deutschland"
    assert first.country == "DE"
    assert (first.salary_min, first.salary_max, first.salary_currency) == (60000, 72000, "EUR")
    assert first.employment_type == "full-time, permanent"
    assert first.also_listed == []
    assert second.url == "https://www.adzuna.de/details/4987650000"
    assert second.salary_min is None and second.salary_max is None
    dumped = "".join(j.model_dump_json() for j in jobs)
    assert APP_ID not in dumped and APP_KEY not in dumped
    assert "HTTP Request" in caplog.text
    assert APP_KEY not in caplog.text and APP_ID not in caplog.text
    feed.search(query)
    assert adzuna_secrets == ["adzuna_id", "adzuna_key"]


def test_adzuna_fetch_and_is_open_make_no_requests(adzuna_secrets: list[str]) -> None:
    mock = Mock().add(ADZ, ADZ_PATH, sample("adzuna_search.json"))
    feed = mock.feed("adzuna:de")
    (job, _) = feed.search(SearchQuery(limit=2))
    calls = mock.count()
    assert feed.fetch(job.url) is None
    assert feed.is_open(job) is None
    assert mock.count() == calls
    with pytest.raises(ValueError):
        feed.fetch("ftp://www.adzuna.de/x")


@pytest.mark.parametrize("status", [401])
def test_adzuna_rejected_credentials_are_config_errors(
    adzuna_secrets: list[str], status: int
) -> None:
    mock = Mock().add(ADZ, ADZ_PATH, R(status, json={"exception": "AUTH_FAIL"}))
    with pytest.raises(ConfigError) as info:
        mock.feed("adzuna:de").search(SearchQuery())
    assert APP_KEY not in str(info.value) and APP_ID not in str(info.value)


def _secrets_module(get_secret: Callable[[str], Any]) -> types.ModuleType:
    module = types.ModuleType("companysearcher.storage.secrets")
    module.get_secret = get_secret  # type: ignore[attr-defined]
    return module


def test_adzuna_missing_credentials_raise_config_error_without_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(name: str) -> str:
        raise ConfigError(f"Secret {name} is not set", f"companysearcher secret {name}")

    def broken(name: str) -> str:
        raise RuntimeError("keyring backend exploded: token=abc")

    cases: list[Any] = [
        _secrets_module(missing),
        _secrets_module(broken),
        _secrets_module(lambda name: ""),
        _secrets_module(lambda name: None),
        None,
    ]
    for module in cases:
        monkeypatch.setitem(sys.modules, "companysearcher.storage.secrets", module)
        mock = Mock()
        with pytest.raises(ConfigError) as info:
            mock.feed("adzuna:de").search(SearchQuery())
        assert "token=abc" not in str(info.value)
        assert mock.requests == []


# --------------------------------------------------------------------------- HTTP behaviour

CAPTCHA_PAGE = (
    "<html><head><title>Just a moment...</title></head><body>Verify you are human</body></html>"
)
LOGIN_PAGE = '<html><body><form><input type="password" name="pw"></form></body></html>'


@pytest.mark.parametrize(
    "answer",
    [
        R(403, json={"error": "forbidden"}),
        R(429, headers={"retry-after": "60"}),
        R(401),
        html(200, CAPTCHA_PAGE),
        html(503, CAPTCHA_PAGE),
        html(403, CAPTCHA_PAGE),
        html(200, LOGIN_PAGE),
        R(200, json={"jobs": []}, headers={"cf-mitigated": "challenge"}),
        R(302, headers={"location": "https://boards-api.greenhouse.io/users/sign_in"}),
        R(302, headers={"location": "/login?next=/v1/boards/acme/jobs"}),
        R(307, headers={"location": "https://boards-api.greenhouse.io/cdn-cgi/challenge"}),
    ],
)
def test_blocks_raise_source_blocked_without_retrying(answer: Any, sleeps: list[float]) -> None:
    mock = Mock().add(GH, GH_JOBS, answer)
    with pytest.raises(SourceBlockedError) as info:
        mock.feed("greenhouse:acme").search(SearchQuery())
    assert info.value.source == "greenhouse:acme"
    assert mock.count() == 1
    assert feeds._RETRY_DELAY not in sleeps


def test_redirects_stay_on_allowlisted_https_hosts() -> None:
    target = "https://boards-api.greenhouse.io/v1/boards/acme-new/jobs?content=true"
    mock = Mock().add(GH, GH_JOBS, R(301, headers={"location": target}))
    mock.add(GH, "/v1/boards/acme-new/jobs", sample("greenhouse_jobs.json"))
    jobs = mock.feed("greenhouse:acme").search(SearchQuery())
    assert len(jobs) == 2 and mock.count() == 2
    for location in (
        "https://evil.example/v1/boards/acme/jobs",
        "http://boards-api.greenhouse.io/v1/boards/acme/jobs",
        "javascript:void(0)",
        "",
    ):
        mock = Mock().add(GH, GH_JOBS, R(302, headers={"location": location}))
        with pytest.raises(CompanySearcherError) as info:
            mock.feed("greenhouse:acme").search(SearchQuery())
        assert not isinstance(info.value, SourceBlockedError)
        assert "evil" not in str(info.value)
        assert {r.url.host for r in mock.requests} == {GH}
    mock = Mock().add(GH, GH_JOBS, R(302, headers={"location": GH_JOBS}))
    with pytest.raises(CompanySearcherError, match="too many redirects"):
        mock.feed("greenhouse:acme").search(SearchQuery())
    assert mock.count() == 4


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectTimeout("timed out"),
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("connection refused"),
        httpx.RemoteProtocolError("peer closed"),
        R(500),
        R(502),
        R(503),
        R(504),
    ],
)
def test_transient_failures_are_retried_once(failure: Any, sleeps: list[float]) -> None:
    mock = Mock().add(GH, GH_JOBS, failure, sample("greenhouse_jobs.json"))
    assert len(mock.feed("greenhouse:acme").search(SearchQuery())) == 2
    assert mock.count() == 2
    assert sleeps.count(feeds._RETRY_DELAY) == 1
    mock = Mock().add(GH, GH_JOBS, failure)
    with pytest.raises(CompanySearcherError) as info:
        mock.feed("greenhouse:acme").search(SearchQuery())
    assert mock.count() == 2
    assert not isinstance(info.value, SourceBlockedError)
    assert info.value.__cause__ is None
    assert "boards-api.greenhouse.io" in str(info.value) or "HTTP 5" in str(info.value)


@pytest.mark.parametrize("status", [400, 418, 422, 501, 505])
def test_other_http_errors_are_company_searcher_errors(status: int) -> None:
    mock = Mock().add(GH, GH_JOBS, R(status, json={"error": "nope"}))
    with pytest.raises(CompanySearcherError, match=f"HTTP {status}"):
        mock.feed("greenhouse:acme").search(SearchQuery())
    assert mock.count() == 1


@pytest.mark.parametrize(
    "answer",
    [
        R(200, content=b""),
        R(200, content=b"   "),
        R(200, content=b"{not json"),
        R(200, content=b"\xff\xfe\x00garbage"),
        R(200, content=b"[" * 100_000),
        html(200, "<html><body><h1>Jobs</h1></body></html>"),
        R(200, content=b"<?xml version='1.0'?><jobs/>"),
        R(200, json=None),
        R(200, json=[]),
        R(200, json="jobs"),
        R(200, json=42),
        R(200, json={"jobs": None}),
        R(200, json={"jobs": {"id": 1}}),
        R(200, json={"meta": {"total": 0}}),
    ],
)
def test_bad_payloads_raise_feed_format_error(answer: Any) -> None:
    mock = Mock().add(GH, GH_JOBS, answer)
    with pytest.raises(FeedFormatError):
        mock.feed("greenhouse:acme").search(SearchQuery())


def test_oversized_responses_are_rejected() -> None:
    big = R(200, content=b" " * 10, headers={"content-length": str(feeds._MAX_BYTES + 1)})
    mock = Mock().add(GH, GH_JOBS, big)
    with pytest.raises(CompanySearcherError, match="too large"):
        mock.feed("greenhouse:acme").search(SearchQuery())


def test_errors_never_expose_secrets_or_urls(
    adzuna_secrets: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    failures: list[Any] = [
        httpx.ConnectError(f"failed https://api.adzuna.com/?app_key={APP_KEY}"),
        R(500, text=f"app_key={APP_KEY}"),
        R(429, text=f"app_key={APP_KEY}"),
        R(200, content=f'{{"broken": "{APP_KEY}'.encode()),
    ]
    for failure in failures:
        mock = Mock().add(ADZ, ADZ_PATH, failure)
        with pytest.raises(CompanySearcherError) as info:
            mock.feed("adzuna:de").search(SearchQuery())
        text = f"{info.value} {info.value!r} {info.value.__cause__!r} {info.value.__context__!r}"
        assert APP_KEY not in text and APP_ID not in text
        assert "app_key" not in text
    assert APP_KEY not in caplog.text and APP_ID not in caplog.text


def test_feeds_refuse_hosts_outside_their_allowlist() -> None:
    mock = Mock()
    feed = mock.feed("greenhouse:acme")
    with pytest.raises(CompanySearcherError, match="non-allowlisted"):
        feed._http.get_json("https://evil.example/v1/boards/acme/jobs")
    with pytest.raises(CompanySearcherError, match="non-allowlisted"):
        feed._http.get_json("http://boards-api.greenhouse.io/v1/boards/acme/jobs")
    assert mock.requests == []


def test_requests_are_throttled_per_feed(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    monkeypatch.setattr(feeds, "_monotonic", lambda: 100.0)
    mock = Mock().add(LEVER, LEVER_PATH, sample("lever_postings.json"))
    feed = mock.feed("lever:paystream")
    feed.search(SearchQuery())
    feed.search(SearchQuery())
    assert sleeps == [feeds._MIN_INTERVAL]


# ----------------------------------------------------------------- malformed upstream data

BAD_VALUES: list[Any] = [
    None,
    0,
    -1,
    True,
    "",
    "x",
    [],
    {},
    [None],
    {"a": 1},
    10**30,
    -(10**30),
    1.5e300,
    "2026-13-45",
    "javascript:void(0)",
    "<p style='display:none'>x</p>",
]

LISTINGS: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "greenhouse:acme": (GH, GH_JOBS, "greenhouse_jobs.json", ("jobs",)),
    "lever:paystream": (LEVER, LEVER_PATH, "lever_postings.json", ()),
    "ashby:northwind": (ASHBY, ASHBY_PATH, "ashby_board.json", ("jobs",)),
    "smartrecruiters:Contoso": (SR, SR_PATH, "smartrecruiters_postings.json", ("content",)),
    "bundesagentur": (BA, BA_SEARCH, "bundesagentur_search.json", ("stellenangebote",)),
    "adzuna:de": (ADZ, ADZ_PATH, "adzuna_search.json", ("results",)),
}


def paths(node: Any, prefix: tuple[Any, ...] = (), depth: int = 4) -> Iterator[tuple[Any, ...]]:
    """Every key/index path inside a JSON document, up to ``depth`` levels deep."""
    if depth == 0:
        return
    children = (
        node.items()
        if isinstance(node, dict)
        else enumerate(node)
        if isinstance(node, list)
        else ()
    )
    for key, child in children:
        yield (*prefix, key)
        yield from paths(child, (*prefix, key), depth - 1)


def mutations(document: Any, root: tuple[Any, ...]) -> Iterator[tuple[str, Any]]:
    """Copies of ``document`` with one field under ``root`` replaced or removed."""
    base: Any = document
    for key in root:
        base = base[key]
    for path in paths(base):
        full = (*root, *path)
        for value in [*BAD_VALUES, "DELETE"]:
            mutated = copy.deepcopy(document)
            parent = mutated
            for key in full[:-1]:
                parent = parent[key]
            if value == "DELETE":
                if not isinstance(parent, dict):
                    continue
                del parent[full[-1]]
            else:
                parent[full[-1]] = value
            yield f"{'/'.join(map(str, full))}={value!r:.30}", mutated


def run_guarded(label: str, action: Callable[..., Any], *args: Any) -> Any:
    try:
        return action(*args)
    except ALLOWED:
        return None
    except Exception as exc:  # pragma: no cover - reported as a test failure
        pytest.fail(f"{label}: leaked {type(exc).__name__}: {exc}")


def search_mock(spec: str, payload: Any) -> Mock:
    host, path, _, _ = LISTINGS[spec]
    mock = Mock().add(host, path, R(200, json=payload))
    if spec.startswith("smartrecruiters"):
        mock.add(SR, f"{SR_PATH}/744000012345678", sample("smartrecruiters_posting.json"))
    return mock


@pytest.mark.parametrize("spec", list(LISTINGS))
def test_fuzzed_listing_fields_never_leak_unexpected_errors(
    spec: str, adzuna_secrets: list[str]
) -> None:
    _, _, name, root = LISTINGS[spec]
    count = 0
    for label, payload in mutations(sample(name), root):
        mock = search_mock(spec, payload)
        result = run_guarded(label, mock.feed(spec).search, SearchQuery())
        if result is not None:
            assert_valid(result, spec)
        count += 1
    assert count > 100


@pytest.mark.parametrize("spec", list(LISTINGS))
@pytest.mark.parametrize("payload", [*BAD_VALUES, [[]], [{"jobs": []}]])
def test_bad_top_level_payloads_raise_allowed_errors(
    spec: str, payload: Any, adzuna_secrets: list[str]
) -> None:
    mock = search_mock(spec, payload)
    result = run_guarded(spec, mock.feed(spec).search, SearchQuery())
    if result is not None:
        assert assert_valid(result, spec) == []


def test_bad_top_level_payload_messages_are_format_errors() -> None:
    for payload in (None, 0, "x", [], {"jobs": "x"}):
        mock = search_mock("greenhouse:acme", payload)
        with pytest.raises(FeedFormatError, match="greenhouse:acme"):
            mock.feed("greenhouse:acme").search(SearchQuery())


DETAILS: list[tuple[str, str, str, str, str]] = [
    (
        "greenhouse:acme",
        GH,
        f"{GH_JOBS}/4012345",
        "greenhouse_job.json",
        "https://job-boards.greenhouse.io/acme/jobs/4012345",
    ),
    (
        "lever:paystream",
        LEVER,
        f"{LEVER_PATH}/5ac21346-8e0c-4494-8e7a-3eb92ff77902",
        "lever_postings.json#0",
        "https://jobs.lever.co/paystream/5ac21346-8e0c-4494-8e7a-3eb92ff77902",
    ),
    (
        "smartrecruiters:Contoso",
        SR,
        f"{SR_PATH}/744000012345678",
        "smartrecruiters_posting.json",
        "https://jobs.smartrecruiters.com/Contoso/744000012345678",
    ),
    (
        "bundesagentur",
        BA,
        ba_detail_path(BA_REF),
        "bundesagentur_detail.json",
        f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{BA_REF}",
    ),
]


@pytest.mark.parametrize(("spec", "host", "path", "name", "url"), DETAILS)
def test_fuzzed_detail_fields_never_leak_unexpected_errors(
    spec: str, host: str, path: str, name: str, url: str
) -> None:
    file, _, index = name.partition("#")
    document = sample(file)[int(index)] if index else sample(file)
    good = Mock().add(host, path, document).feed(spec).fetch(url)
    assert good is not None
    for label, payload in mutations(document, ()):
        mock = Mock().add(host, path, R(200, json=payload))
        feed = mock.feed(spec)
        job = run_guarded(label, feed.fetch, url)
        if job is not None:
            assert_valid([job], spec)
        state = run_guarded(label, feed.is_open, good)
        assert state in (True, False, None)


@pytest.mark.parametrize(("spec", "host", "path", "name", "url"), DETAILS)
@pytest.mark.parametrize("payload", BAD_VALUES)
def test_bad_detail_documents_raise_allowed_errors(
    spec: str, host: str, path: str, name: str, url: str, payload: Any
) -> None:
    mock = Mock().add(host, path, R(200, json=payload))
    feed = mock.feed(spec)
    job = run_guarded(spec, feed.fetch, url)
    assert job is None or job.source == spec


def test_partially_broken_listing_keeps_good_postings_and_all_broken_raises() -> None:
    good = sample("greenhouse_jobs.json")["jobs"][0]
    broken: list[Any] = [None, "x", {"id": 1}, {"title": "No id"}, {"id": True, "title": "t"}]
    mock = Mock().add(GH, GH_JOBS, {"jobs": [*broken, good]})
    jobs = mock.feed("greenhouse:acme").search(SearchQuery())
    assert [j.source_job_id for j in jobs] == ["4012345"]
    mock = Mock().add(GH, GH_JOBS, {"jobs": broken})
    with pytest.raises(FeedFormatError, match="none of 5 postings"):
        mock.feed("greenhouse:acme").search(SearchQuery())
    mock = Mock().add(GH, GH_JOBS, {"jobs": []})
    assert mock.feed("greenhouse:acme").search(SearchQuery()) == []


def test_unusable_adzuna_links_skip_postings(adzuna_secrets: list[str]) -> None:
    data = sample("adzuna_search.json")
    data["results"][0]["redirect_url"] = f"https://www.adzuna.de/{APP_KEY}/ad/1"
    data["results"][1]["redirect_url"] = "javascript:void(0)"
    mock = Mock().add(ADZ, ADZ_PATH, data)
    with pytest.raises(FeedFormatError):
        mock.feed("adzuna:de").search(SearchQuery())
    data["results"][1]["redirect_url"] = f"https://www.adzuna.de/ad/2?x={APP_ID}&ok=1"
    mock = Mock().add(ADZ, ADZ_PATH, data)
    (job,) = mock.feed("adzuna:de").search(SearchQuery())
    assert job.url == "https://www.adzuna.de/ad/2?ok=1"


def test_query_values_are_sanitized_before_use() -> None:
    mock = Mock().add(BA, BA_SEARCH, sample("bundesagentur_search.json"))
    query = SearchQuery(titles=["  <b>Java</b>\u200b ", "java", ""], locations=["Berlin\n"])
    mock.feed("bundesagentur").search(query)
    assert [r.url.params["was"] for r in mock.requests] == ["Java"]
    assert [r.url.params["wo"] for r in mock.requests] == ["Berlin"]
