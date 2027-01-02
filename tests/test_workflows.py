from datetime import UTC, datetime, timedelta

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from companysearcher.api.dashboard import app
from companysearcher.connectors import policy
from companysearcher.domain import (
    AltListing,
    ApplicationStatus,
    JobPosting,
    PostingStatus,
    SearchQuery,
    SourceAccessMode,
)
from companysearcher.errors import CompanySearcherError, SourceBlockedError
from companysearcher.notify import channels
from companysearcher.pipeline.scan import lock, run
from companysearcher.profile.ingest import extract, review
from companysearcher.storage import repos
from companysearcher.tracker import service


class Feed:
    def __init__(self, source):
        self.name = source
        self.listed = True

    def search(self, query):
        if not self.listed:
            return []
        return [
            JobPosting.create(
                source=self.name,
                title="Dev",
                company="Acme",
                url="https://example.org/job",
                description_text="Python",
                also_listed=[AltListing(source="linkedin", url="https://www.linkedin.com/jobs/12")],
            )
        ]

    def is_open(self, job):
        return self.listed


def test_scan_dedupes_notifies_rechecks_and_closes(notifier):
    feed = Feed("greenhouse:x")
    query = SearchQuery(sources=[feed.name], use_model=False)
    kwargs = {"factory": lambda _: feed, "notify": notifier.send}
    first = run(query, **kwargs)
    assert first.new == 1 and first.found == 1 and not first.errors
    assert "Also listed on linkedin" in notifier.sent[0].body
    assert run(query, **kwargs).new == 0 and len(notifier.sent) == 1
    feed.listed = False
    assert run(query, **kwargs).found == 0
    assert len(repos.list_postings(PostingStatus.closed)) == 1
    assert service.list_applications()[0].status == "closed_posting"


def test_disabled_never_contacts_site_and_cooldown(notifier):
    q = SearchQuery(sources=["linkedin"], use_model=False)
    run(q, factory=lambda _: pytest.fail("unexpected fetch"), notify=notifier.send)
    policy.set_access("linkedin", True)

    def blocked(spec):
        raise SourceBlockedError(spec, "403")

    run(q, factory=blocked, notify=notifier.send)
    assert notifier.sent[-1].kind == "source_downgraded"
    assert policy.access("linkedin") == "notify_only"
    with pytest.raises(CompanySearcherError, match="Cooldown"):
        policy.set_access("linkedin", True)
    until = repos.get_source_state("linkedin").cooldown_until.replace(tzinfo=UTC)
    assert until > datetime.now(UTC) + timedelta(days=6)
    with pytest.raises(SourceBlockedError):
        policy.structured_jobs("linkedin", "https://linkedin.com/jobs", "<input type=password>")


def test_overlapping_run():
    with lock("scan"), pytest.raises(CompanySearcherError, match="already running"), lock("scan"):
        pytest.fail("concurrent scan")


def test_failed_score_is_retried_without_losing_other_jobs(fake_llm, notifier):
    from companysearcher.domain import LLMTask

    repos.save_profile(review(extract("Jane Example\nSkills: Python")))
    q = SearchQuery(sources=["greenhouse:acme"])

    class Jobs(Feed):
        def search(self, query):
            return [
                JobPosting.create(
                    source=self.name,
                    title=f"Developer {i}",
                    company="Acme",
                    description_text="Python",
                    url=f"https://example.org/{i}",
                )
                for i in range(3)
            ]

    good = '{"fit":1,"explanation":"match"}'
    fake_llm.queue(LLMTask.score, good, "invalid", good, good)

    def scan():
        return run(q, client=fake_llm, factory=Jobs, notify=notifier.send)

    first = scan()
    assert first.errors and first.found == 2 and len(fake_llm.calls) == 3
    assert scan().found == 3 and len(fake_llm.calls) == 4
    assert scan().new == 0 and len(fake_llm.calls) == 4


def test_closed_listing_can_record_past_submission():
    from companysearcher.tracker import reports

    job = JobPosting.create(
        source="manual", company="Example", title="Dev", url="https://example.org"
    )
    repos.upsert_posting(job)
    app_id = service.track(job.id, job.company, job.title)
    repos.mark_closed(job.id)
    reports.mark_applied(app_id)
    assert reports.get(app_id).next_followup_at
    assert repos.get_posting(job.id).status == "closed"


def test_followup_drafts_only(monkeypatch):
    app_id = service.track("manual", "Acme", "Dev")
    service.set_status(
        app_id, ApplicationStatus.submitted, now=datetime.now(UTC) - timedelta(days=8)
    )
    monkeypatch.setattr(channels, "send", repos.add_inbox)
    channels.reminders()
    channels.reminders()
    assert len(repos.list_inbox()) == 1
    assert "Acme" in repos.list_inbox()[0].body
    assert service.due_followups()[0].followups_sent == 0


def test_preflight_failure_is_recorded_before_any_source_access(monkeypatch, notifier):
    def missing():
        raise CompanySearcherError("Local server not available", "ollama serve")

    monkeypatch.setattr("companysearcher.llm.runtime.discover", missing)
    result = run(
        SearchQuery(sources=["greenhouse:example"]),
        factory=lambda _: pytest.fail("unexpected network access"),
        notify=notifier.send,
    )
    assert result.finished_at is not None and result.found == result.new == 0
    assert "ollama serve" in result.errors
    assert notifier.sent[0].kind == "model_missing"
    assert "ollama serve" in notifier.sent[0].body


def test_scheduled_local_model_prepares_for_review_only(monkeypatch, notifier, fake_llm):
    from companysearcher.domain import LLMTask
    from companysearcher.oneclick.service import load, verify
    from companysearcher.profile.ingest import read_text

    feed = Feed("greenhouse:example")
    profile = review(extract("Jane Example\njane@example.org\nSkills: Python, SQL"))
    repos.save_profile(profile)
    fake_llm.queue(LLMTask.score, '{"fit":1,"explanation":"Python in source"}')
    fake_llm.queue(LLMTask.draft, '{"skills":["' + profile.facts[2].id + '"]}')
    fake_llm.queue(LLMTask.proofread, '{"issues":[]}')
    monkeypatch.setattr("companysearcher.llm.runtime.discover", lambda: fake_llm)
    monkeypatch.setattr(policy, "source", lambda _: feed)
    query = SearchQuery(keywords=["Python"], sources=[feed.name], auto_prepare=True)
    result = run(query, "sample", factory=lambda _: feed, notify=notifier.send)
    assert result.errors == "" and result.new == 1
    app_row = service.list_applications()[0]
    assert app_row.status == "drafted" and not app_row.submitted_at
    folder = verify(app_row, *load(app_row.posting_id))
    resume = read_text(folder / "resume.pdf")
    assert "Python" in resume and "SQL" not in resume
    assert [call["task"] for call in fake_llm.calls] == [
        LLMTask.score,
        LLMTask.draft,
        LLMTask.proofread,
    ]


def test_dashboard_review_and_schedule():
    with TestClient(app, base_url="http://127.0.0.1") as c:
        home = c.get("/")
        assert home.status_code == 200
        csrf = BeautifulSoup(home.text, "html.parser").select_one("input[name=csrf]")["value"]
        assert (
            c.post(
                "/search",
                data={"csrf": "bad", "name": "x", "cron": "0 8 * * *", "sources": "lever:test"},
            ).status_code
            == 403
        )
        assert (
            c.post(
                "/search",
                data={
                    "csrf": csrf,
                    "name": "sample",
                    "cron": "0 8 * * *",
                    "sources": "lever:test",
                    "offline": True,
                },
            ).status_code
            == 200
        )
        assert app.state.scheduler.get_job("search:sample")
        assert repos.list_searches()[0][2].use_model is False
        assert c.post("/search/remove", data={"csrf": csrf, "name": "sample"}).status_code == 200
        assert not app.state.scheduler.get_job("search:sample")
        p = review(extract("Anna Test\nanna@example.org\nSkills: Python"))
        repos.save_profile(p)
        job = JobPosting.create(
            source="manual",
            url="https://example.org",
            title="Python",
            company="Example",
            country="US",
            language="en",
            access_mode=SourceAccessMode.notify_only,
        )
        repos.upsert_posting(job, 1)
        assert job.title in c.get("/").text
        missing = c.post(f"/prepare/{job.id}", data={"csrf": csrf, "slots_only": True})
        assert missing.status_code == 400 and "no job description" in missing.text
        completed = c.post(
            "/paste",
            data={
                "csrf": csrf,
                "url": job.url,
                "title": job.title,
                "company": job.company,
                "description": "Build Python applications.",
                "country": job.country,
                "language": job.language,
            },
        )
        assert completed.status_code == 200 and "Build Python applications." in completed.text
        view = c.post(f"/prepare/{job.id}", data={"csrf": csrf, "slots_only": True})
        assert view.status_code == 200 and "Approve this version" in view.text
        row = service.list_applications()[0]
        assert c.get(f"/documents/{row.id}/resume.pdf").content.startswith(b"%PDF")
        assert c.get(f"/documents/{row.id}/other.txt").status_code == 404
        assert (
            c.post(f"/track/{job.id}", data={"csrf": csrf, "state": "approved"}).status_code == 400
        )
        assert (
            c.post(f"/track/{job.id}", data={"csrf": csrf, "state": "submitted"}).status_code == 200
        )
        assert service.list_applications()[0].next_followup_at is not None
        assert (
            c.post(f"/track/{job.id}", data={"csrf": csrf, "state": "submitted"}).status_code == 400
        )
