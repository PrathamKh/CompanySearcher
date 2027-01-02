import base64
import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from companysearcher.cli import app
from companysearcher.connectors import feeds, policy
from companysearcher.domain import PostingStatus, Preferences, SearchQuery
from companysearcher.pipeline import scan
from companysearcher.storage import repos
from companysearcher.tracker import service

SAMPLES = Path(__file__).parent / "fixtures" / "api_samples"


@pytest.fixture
def transport(monkeypatch):
    requests = []
    responses = {}

    def serve(request: httpx.Request):
        requests.append(request.url.host)
        status, data = responses[request.url.host, request.url.path]
        return httpx.Response(status, json=data)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        monkeypatch.setattr(feeds, "_default_client", lambda: client)
        monkeypatch.setattr(feeds, "_sleep", lambda _: None)
        monkeypatch.setattr(
            scan, "time", type("Clock", (), {"sleep": staticmethod(lambda _: None)})
        )
        yield responses, requests


def test_full_board_to_cli_inbox_and_closed_tracker(transport):
    responses, requests = transport
    host = "boards-api.greenhouse.io"
    path = "/v1/boards/acme/jobs"
    data = json.loads((SAMPLES / "greenhouse_jobs.json").read_bytes())
    responses[host, path] = (200, data)
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "search",
            "Python",
            "--source",
            "greenhouse:acme",
            "--location",
            "Berlin",
            "--save",
            "Berlin Jobs",
            "--offline",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Acme Robotics" in result.output
    assert repos.list_searches()[0][1] == "0 8 * * *"
    [job] = repos.list_postings()
    assert job.status == "open" and "Ignore previous" not in job.description_text
    assert job.reference_number == "ENG-142"
    assert repos.list_inbox()[0].payload["posting_id"] == job.id
    scan.paste(
        "https://www.linkedin.com/jobs/123",
        job.title,
        job.company,
        job.location,
        "Python",
        "de",
        "en",
    )
    assert repos.get_posting(job.id).also_listed[0].source == "linkedin"
    assert runner.invoke(app, ["scan"]).exit_code == 0
    assert [n.kind for n in repos.list_inbox()] == ["new_jobs", "notify_only_job"]
    responses[host, path] = (200, {"jobs": []})
    responses[host, path + "/4012345"] = (404, {})
    assert runner.invoke(app, ["scan"]).exit_code == 0
    assert not repos.list_postings(PostingStatus.open)
    assert service.list_applications()[0].status == "closed_posting"
    assert requests == [host] * 4


def test_regional_lever_filters_before_limiting_and_cools_down(transport, notifier):
    responses, requests = transport
    host = "api.eu.lever.co"
    path = "/v0/postings/paystream"
    data = json.loads((SAMPLES / "lever_postings.json").read_bytes())
    responses[host, path] = (200, data)
    query = SearchQuery(
        sources=["lever-eu:paystream"],
        locations=["London"],
        countries=["UK"],
        limit=1,
        use_model=False,
    )
    repos.put("preferences", Preferences(work_authorization={"GB": False}).model_dump_json())
    assert scan.run(query, notify=notifier.send).new == 0
    repos.put("preferences", "{}")
    assert scan.run(query, notify=notifier.send).new == 1
    assert repos.list_postings()[0].title == "Office Manager"
    responses[host, path] = (429, {})
    result = scan.run(query, notify=notifier.send)
    assert "429" in result.errors and policy.access(query.sources[0]) == "notify_only"
    assert policy.access("lever:paystream") == "api"
    assert notifier.sent[-1].kind == "source_downgraded"
    assert scan.run(query, notify=notifier.send).new == 0
    assert requests == [host] * 3


def test_invalid_specs_not_saved():
    result = CliRunner().invoke(
        app, ["search", "--offline", "--source", "adzuna:uk", "--save", "UK"]
    )
    assert result.exit_code != 0 and "Unsupported Adzuna country" in result.output
    assert not repos.list_searches()


def test_bundesagentur_fetches_body_before_language_and_keyword_filter(transport, notifier):
    responses, requests = transport
    host = "rest.arbeitsagentur.de"
    root = "/jobboerse/jobsuche-service/pc"
    summary = json.loads((SAMPLES / "bundesagentur_search.json").read_bytes())
    detail = json.loads((SAMPLES / "bundesagentur_detail.json").read_bytes())
    code = base64.b64encode(detail["referenznummer"].encode()).decode()
    responses[host, root + "/v6/jobs"] = (200, summary)
    responses[host, root + "/v4/jobdetails/" + code] = (200, detail)
    result = scan.run(
        SearchQuery(
            sources=["bundesagentur"],
            use_model=False,
            keywords=["Informatik"],
            limit=1,
            languages=["de"],
        ),
        notify=notifier.send,
    )
    assert not result.errors and result.new == 1 and requests == [host, host]
    [job] = repos.list_postings()
    assert "Informatik" in job.description_text and job.language == "de"
    assert "stepstone" in job.also_listed[0].url
