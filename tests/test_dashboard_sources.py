"""Exercise the real local dashboard with synthetic alerts, never opening a job portal."""

import socket
import time
from email.message import EmailMessage
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from companysearcher import config
from companysearcher.api.dashboard import app
from companysearcher.connectors import manual, policy
from companysearcher.domain import LLMTask, SearchQuery
from companysearcher.errors import CompanySearcherError
from companysearcher.oneclick import service as docs
from companysearcher.pipeline.scan import import_listing, run
from companysearcher.profile.ingest import extract, review
from companysearcher.storage import repos

CSV = (
    b"job_url,title,company,description,location,country,language\n"
    b"https://www.linkedin.com/jobs/view/21,Developer,Sample,Python,Berlin,DE,de\n"
    b"https://www.stepstone.de/stellenangebote--22,Engineer,Example,Python,Berlin,DE,de\n"
)


@pytest.mark.parametrize("html", [True, False])
def test_email_alerts_use_only_supplied_job_links(html):
    msg = EmailMessage()
    title = "Python Developer"
    link = "https://www.linkedin.com/comm/jobs/view/42"
    if html:
        msg.set_content(
            f'<a href="{link}">{title}</a><div>Acme · Hamburg</div>'
            '<a href="https://www.linkedin.com/preferences">Unsubscribe</a>'
            '<img src="https://example.org/pixel">',
            subtype="html",
        )
    else:
        msg.set_content(f"{title}\n{link}\nAcme · Hamburg\n")
    [job] = manual.parse_export("alert.eml", msg.as_bytes())
    assert (job.title, job.company, job.location) == (title, "Acme", "Hamburg")
    assert job.url == link and job.access_mode == "notify_only"
    assert job.needs_description and not job.description_text


def test_email_alerts_require_description_and_cannot_erase_it(notifier, monkeypatch):
    msg = EmailMessage()
    msg.set_content("Developer\nhttps://www.linkedin.com/jobs/view/21\nSample · Berlin\n")
    folder = config.alerts_dir()
    (folder / "email.eml").write_bytes(msg.as_bytes())
    q = SearchQuery(sources=["alerts:linkedin"], use_model=False, auto_prepare=True)
    monkeypatch.setattr(docs, "prepare", lambda *a, **kw: pytest.fail("Drafted from a card"))
    first = run(q, notify=notifier.send)
    assert first.new == 1 and not first.errors
    [card] = repos.list_postings()
    with pytest.raises(CompanySearcherError, match="no job description"):
        docs.load(card.id)
    (folder / "postings.csv").write_bytes(CSV)
    q.keywords = ["Python"]
    assert run(q, notify=notifier.send).found == 1
    [full] = repos.list_postings()
    assert full.description_text == "Python" and full.country == "DE"
    import_listing(card, notifier.send)
    (folder / "postings.csv").unlink()
    assert run(q, notify=notifier.send).found == 1
    assert repos.get_posting(full.id) == full
    assert len(notifier.sent) == 1


def test_scheduled_portals_are_local_and_filtered(notifier):
    folder = config.alerts_dir()
    (folder / "export.csv").write_bytes(CSV)
    policy.set_access("linkedin", True)
    q = SearchQuery(
        sources=["alerts:linkedin", "StepStone"],
        keywords=["Python"],
        languages=["de"],
        use_model=False,
    )

    def never_fetch(_):
        pytest.fail("An alert import attempted network access")

    first = run(q, factory=never_fetch, notify=notifier.send)
    assert first.found == first.new == 2 and not first.errors
    assert {job.source for job in repos.list_postings()} == {"linkedin", "stepstone"}
    assert all(n.kind == "notify_only_job" for n in notifier.sent)
    assert run(q, factory=never_fetch, notify=notifier.send).new == 0
    assert len(notifier.sent) == 2
    q.locations = ["London"]
    assert run(q, factory=never_fetch, notify=notifier.send).found == 0
    q.locations = []
    q.sources = ["alerts:stepstone"]
    assert run(q, factory=never_fetch, notify=notifier.send).found == 1
    repos.mark_closed(next(j.id for j in repos.list_postings() if j.source == "stepstone"))
    assert run(q, factory=never_fetch, notify=notifier.send).found == 0


def test_alert_errors_and_invalid_exports_are_actionable(notifier):
    with pytest.raises(ValueError, match="No recognizable"):
        manual.parse_export("bad.eml", b"Subject: hi\n\nNo listing")
    with pytest.raises(ValueError, match="5 MB"):
        manual.parse_export("oversize.csv", b"x" * (manual.MAX_BYTES + 1))
    assert policy.listing_source("https://www.stepstone.de.example.org/jobs/12") == "manual"
    assert policy.listing_source("https://de.indeed.com/viewjob?jk=42") == "indeed"
    with pytest.raises(ValueError, match="CSV line"):
        manual.parse_export("invalid.csv", CSV + b"bad,,,,,,\n")
    (config.alerts_dir() / "bad.csv").write_bytes(b"empty")
    result = run(SearchQuery(sources=["LinkedIn"], use_model=False), notify=notifier.send)
    assert "bad.csv" in result.errors and "LinkedIn: no saved alerts" in result.errors
    assert not repos.list_postings()


def test_new_alerts_do_not_get_stuck_behind_old_exports(notifier):
    folder = config.alerts_dir()
    (folder / "first.csv").write_bytes(CSV)
    q = SearchQuery(sources=["alerts:linkedin"], limit=1, use_model=False)
    assert run(q, notify=notifier.send).new == 1
    (folder / "second.csv").write_bytes(CSV.replace(b"Sample", b"Another").replace(b"21", b"31"))
    assert run(q, notify=notifier.send).new == 1
    assert len(repos.list_postings()) == 2


def test_foreign_origins_still_rejected():
    with TestClient(app, base_url="http://127.0.0.1") as client:
        home = client.get("/")
        assert home.headers["referrer-policy"] == "same-origin"
        token = BeautifulSoup(home.text, "html.parser").select_one("[name=csrf]")["value"]
        for origin in ("null", "https://example.org"):
            assert (
                client.post(
                    "/preferences",
                    headers={"origin": origin},
                    data={"csrf": token, "titles": "Developer"},
                ).status_code
                == 403
            )
        assert not repos.preferences().titles


def test_dashboard_edit_pause_resume_preferences_and_exports():
    with TestClient(app, base_url="http://127.0.0.1") as client:
        csrf = BeautifulSoup(client.get("/").text, "html.parser").select_one("[name=csrf]")["value"]
        data = {
            "csrf": csrf,
            "name": "Berlin",
            "cron": "0 8 * * *",
            "sources": "LinkedIn, StepStone",
            "offline": "on",
            "threshold": "0",
            "titles": "Developer, Engineer",
            "limit": "20",
        }
        assert client.post("/search", data=data).status_code == 200
        [(_, _, query)] = repos.list_searches()
        assert query.sources == ["linkedin", "stepstone"] and query.limit == 20
        text = client.get("/?edit=1").text
        assert "Developer, Engineer" in text and "Update and enable" in text
        for action, enabled in [("remove", False), ("enable", True)]:
            assert client.post("/search/" + action, data=data).status_code == 200
            assert bool(repos.list_searches()) == enabled
            assert bool(app.state.scheduler.get_job("search:Berlin")) == enabled
        assert (
            client.post(
                "/preferences",
                data={
                    "csrf": csrf,
                    "authorized": "DE",
                    "excluded": "US",
                    "locations": "Berlin",
                    "blocklist_keywords": "sales",
                },
            ).status_code
            == 200
        )
        assert repos.preferences().work_authorization == {"DE": True, "US": False}
        assert (
            client.post(
                "/import-jobs", data={"csrf": "bad"}, files={"export": ("a.csv", CSV)}
            ).status_code
            == 403
        )
        bad = client.post(
            "/import-jobs", data={"csrf": csrf}, files={"export": ("a.csv", CSV + b"x,,,,,,\n")}
        )
        assert bad.status_code == 400 and not repos.list_postings()
        result = client.post("/import-jobs", data={"csrf": csrf}, files={"export": ("a.csv", CSV)})
        assert "Imported or updated 2" in result.text
        assert "Sample" in client.get("/tracker.csv").text
        assert client.post("/inbox/read", data={"item": 1, "csrf": csrf}).status_code == 200
        assert len(repos.list_inbox(unread_only=True)) == 1


@pytest.fixture
def dashboard():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                log_level="warning",
                ws="none",
                timeout_graceful_shutdown=2,
                timeout_keep_alive=1,
            )
        )
        worker = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert server.started
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive()


def test_real_browser_portals_scan_filter_and_profile(dashboard, fake_llm, monkeypatch):
    (config.alerts_dir() / "alerts.csv").write_bytes(CSV)
    errors = []
    external = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, **config.browser_options())
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 850})
            page.on("pageerror", lambda e: errors.append(str(e)))

            def only_local(route):
                if route.request.url.startswith(dashboard + "/"):
                    route.continue_()
                else:
                    external.append(route.request.url)
                    route.abort()

            page.route("**/*", only_local)
            page.goto(dashboard)
            expect(page.locator(".panel:visible")).to_have_count(1)
            page.get_by_role("link", name="Job sources", exact=True).click()
            page.locator("#portal-role").fill("Python & C++")
            page.locator("#portal-place").fill("Berlin")
            href = page.locator("[data-portal=linkedin]").get_attribute("href")
            assert parse_qs(urlsplit(href).query) == {
                "keywords": ["Python & C++"],
                "location": ["Berlin"],
            }
            assert "in-berlin" in page.locator("[data-portal=stepstone]").get_attribute("href")
            page.locator("[data-tab=searches]").click()
            page.locator("#editor [name=name]").fill("Berlin")
            page.locator("#editor [name=keywords]").fill("Python")
            page.get_by_role("button", name="Save schedule").click()
            expect(page.get_by_role("alert")).to_contain_text("Select at least one")
            expect(page.locator("#editor [name=name]")).to_have_value("Berlin")
            for key in ("linkedin", "stepstone"):
                page.locator(f'input[value="alerts:{key}"]').check()
            page.get_by_role("button", name="Save schedule").click()
            page.get_by_role("button", name="Scan now", exact=True).click()
            expect(page.locator("#jobs .success")).to_contain_text("2 matches")
            expect(page.locator(".position:visible")).to_have_count(2)
            page.locator("#job-source").select_option("linkedin")
            expect(page.locator(".position:visible")).to_have_count(1)
            page.locator("#job-filter").fill("not a match")
            expect(page.locator("#no-results")).to_be_visible()
            page.locator("[data-tab=searches]").click()
            page.get_by_role("button", name="Pause", exact=True).click()
            page.get_by_role("button", name="Resume", exact=True).click()
            expect(page.get_by_role("button", name="Pause", exact=True)).to_be_visible()
            page.get_by_role("link", name="Edit", exact=True).click()
            expect(page.locator("#editor [name=name]")).to_have_attribute("readonly", "")
            page.locator("#editor [name=keywords]").fill("Python, TypeScript")
            page.get_by_role("button", name="Save and scan now").click()
            expect(page.locator("#jobs .success")).to_contain_text("2 matches · 0 new alerts")
            assert repos.list_searches()[0][2].keywords == ["Python", "TypeScript"]
            page.locator("[data-tab=sources]").click()
            msg = EmailMessage()
            msg.set_content(
                "Architect\nhttps://www.stepstone.de/stellenangebote--42\nAcme · Bonn\n"
            )
            page.locator("input[name=export]").set_input_files(
                {"name": "offer.eml", "mimeType": "message/rfc822", "buffer": msg.as_bytes()}
            )
            page.get_by_role("button", name="Import positions").click()
            page.get_by_role("link", name="Add description").click()
            page.get_by_label("Country code").fill("DE")
            page.get_by_label("Full job description").fill("Python and SQL development")
            page.get_by_role("button", name="Save description and rescore").click()
            expect(page.get_by_text("Posting text", exact=True)).to_be_visible()
            saved = repos.get_posting(page.url.split("/")[-1])
            assert not saved.needs_description and saved.country == "DE" and not saved.language
            assert saved.description_text == "Python and SQL development"
            page.locator("[data-tab=jobs]").click()
            expect(page.locator(".position:visible")).to_have_count(3)
            page.set_viewport_size({"width": 375, "height": 740})
            for tab in ("jobs", "searches", "sources", "tracker", "inbox", "profile"):
                page.locator(f"[data-tab={tab}]").click()
                expect(page.locator("#" + tab)).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), tab
            page.locator("input[name=resume]").set_input_files(
                {
                    "name": "sample.txt",
                    "mimeType": "text/plain",
                    "buffer": b"Jane Smith\njane@example.org\nSkills: Python",
                }
            )
            page.get_by_role("button", name="Import profile").click()
            page.locator("[name=checked]").check()
            page.get_by_role("button", name="Confirm profile").click()
            expect(page.locator("#profile")).to_contain_text("Verified")
            profile = review(
                extract("Jane Smith\njane@example.org\nProfile\nDeveloper\nSkills: Python")
            )
            repos.save_profile(profile)
            fake_llm.queue(
                LLMTask.translate,
                '{"lines":[{"id":"' + profile.facts[2].id + '","text":"Entwicklerin"}]}',
            )
            monkeypatch.setattr("companysearcher.llm.runtime.discover", lambda: fake_llm)
            with page.expect_response(
                lambda response: response.url.endswith("/translate")
            ) as translated:
                page.get_by_role("button", name="Propose translations locally").click()
            assert translated.value.status == 200
            expect(page.get_by_role("heading", name="Review translations")).to_be_visible()
            page.locator("input[name=verified]").check()
            page.get_by_role("button", name="Approve translations").click()
            expect(page.locator("#profile")).to_contain_text("Verified")
            page.locator("[data-tab=jobs]").click()
            page.get_by_role("link", name="Developer", exact=True).click()
            page.get_by_role("button", name="Slots only").click()
            expect(page.locator("#review")).to_contain_text("Approve this version", timeout=30000)
            page.locator("input[name=proofread]").check()
            page.get_by_role("button", name="Approve this version").click()
            expect(page.locator("#review")).to_contain_text("Manual application only")
            page.locator("#history input[type=checkbox]").check()
            page.get_by_role("button", name="Mark as applied").click()
            expect(page.locator("#review")).to_contain_text("submitted")
            page.locator("[data-tab=tracker]").click()
            expect(page.locator("#tracker")).to_contain_text("Next follow-up")
            page.close()
            assert not errors
            assert not external
        finally:
            browser.close()
