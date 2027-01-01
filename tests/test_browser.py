"""Playwright posts only to a disposable loopback fixture, never to an employer."""

import json
from datetime import timedelta
from email import policy as email_policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from companysearcher.api.dashboard import app
from companysearcher.apply import browser
from companysearcher.apply.fields import Control, plan
from companysearcher.cli import app as cli
from companysearcher.connectors import policy
from companysearcher.domain import ApplicationStatus, JobPosting, LLMTask, SourceAccessMode
from companysearcher.errors import CompanySearcherError, SourceBlockedError
from companysearcher.oneclick import service as docs
from companysearcher.profile.ingest import extract, review
from companysearcher.storage import repos
from companysearcher.storage.db import SubmissionRow, session_scope
from companysearcher.tracker import reports, service

FORM = """<!doctype html><title>Test</title>
<form action="/opening/submit" method="post" enctype="multipart/form-data">
  <label>First name *<input required name="first"></label>
  <label>Last name<input required name="last"></label>
  <input name="email" aria-label="Email" type="email" required>
  <label>Resume/CV<input required type="file" name="cv" accept=".pdf"></label>
  <label>Cover letter<input type="file" name="letter" accept=".docx"></label>
  <button type="submit">Submit application</button>
</form>"""


@pytest.fixture
def candidate():
    return review(extract("Jane Example\njane@example.org\nSkills: Python, SQL"))


@pytest.fixture
def job():
    return JobPosting.create(
        source="greenhouse:acme",
        source_job_id="123",
        access_mode=SourceAccessMode.api,
        url="https://job-boards.greenhouse.io/acme/jobs/123",
        title="Developer",
        company="Acme",
        description_text="Python",
        country="US",
    )


@pytest.fixture
def portal(monkeypatch):
    class Portal(BaseHTTPRequestHandler):
        posts = []
        gets = []
        types = []
        get_status = 200
        post_status = 200
        body = FORM
        reply = "Thank you for applying!"

        def respond(self, html, status):
            self.send_response(status)
            if status == 307:
                self.send_header("Location", "/redirected")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode())

        def do_GET(self):
            self.gets.append(self.path)
            self.respond(self.body, self.get_status)

        def do_POST(self):
            self.types.append(self.headers["Content-Type"])
            self.posts.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.respond(self.reply, self.post_status)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Portal) as server:
        url = f"http://127.0.0.1:{server.server_port}/opening"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setattr(browser, "target", lambda job: url)
            options = browser.browser_options()
            monkeypatch.setattr(browser, "browser_options", lambda: {**options, "headless": True})
            monkeypatch.setattr(policy, "check_robots", lambda *args: None)
            monkeypatch.setattr(docs, "recheck", lambda _: None)
            yield Portal
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def approved(job, candidate, portal):
    repos.save_profile(candidate)
    repos.upsert_posting(job)
    folder = docs.prepare(job.id, slots_only=True)
    [row] = service.list_applications()
    docs.approve(row.id, folder.name, True)
    return reports.get(row.id)


@pytest.mark.parametrize(
    ("spec", "host", "path", "ending"),
    [
        ("greenhouse:acme", "job-boards.greenhouse.io", "acme/jobs/123", "/123"),
        ("lever:acme", "jobs.lever.co", "acme/123", "/123/apply"),
        ("lever-eu:acme", "jobs.eu.lever.co", "acme/123", "/123/apply"),
        ("ashby:acme", "jobs.ashbyhq.com", "acme/123", "/123/application"),
        ("smartrecruiters:acme", "jobs.smartrecruiters.com", "acme/123-dev", "/123-dev"),
    ],
)
def test_verified_ats_destination(job, spec, host, path, ending):
    job.source = spec
    job.url = f"https://{host}/{path}?utm_source=example"
    assert browser.target(job).endswith(ending)
    job.source_job_id = "999"
    with pytest.raises(browser.NeedsInput):
        browser.target(job)
    job.url = f"https://{host}.example.org/{path}"
    with pytest.raises(browser.NeedsInput):
        browser.target(job)


def test_workday_requires_explicit_permission_and_public_job_url(job):
    job.source = "workday"
    job.access_mode = SourceAccessMode.scrape_opt_in
    job.url = "https://acme.wd5.myworkdayjobs.com/careers/job/Berlin/Dev_123"
    with pytest.raises(browser.NeedsInput):
        browser.target(job)
    policy.set_access("workday", True)
    assert browser.target(job) == job.url + "/apply"
    job.access_mode = SourceAccessMode.notify_only
    with pytest.raises((ValueError, browser.NeedsInput)):
        browser.target(job)


def test_robot_disallow_prevents_browser(monkeypatch, job, candidate, tmp_path):
    monkeypatch.setattr(
        httpx, "get", lambda *a, **k: httpx.Response(200, text="User-agent: *\nDisallow: /acme/")
    )
    monkeypatch.setattr(browser, "sync_playwright", lambda: pytest.fail("browser opened"))
    with pytest.raises(SourceBlockedError, match="robots.txt"):
        browser.assist(job, candidate, tmp_path, confirm=lambda _: True, reserve=lambda: None)


def test_classifier_only_maps_candidate_slots(candidate, fake_llm):
    controls = [
        Control(label="Contact address", kind="email", name="applicant", required=True),
        Control(label="Resume", kind="file", name="resume", required=True),
        Control(label="Visa sponsorship", kind="text", name="q1", required=True),
    ]
    fake_llm.queue(LLMTask.classify, '{"fields":[{"index":0,"slot":"email"}]}')
    result = plan(controls, candidate, fake_llm)
    assert result.targets[0].suggested and result.targets[0].value == candidate.identity.email
    assert result.pending == ["Visa sponsorship"]
    assert candidate.identity.email not in fake_llm.calls[0]["user"]
    fake_llm.queue(LLMTask.classify, '{"fields":[{"index":2,"slot":"email"}]}')
    with pytest.raises(CompanySearcherError, match="Invalid form index"):
        plan(controls, candidate, fake_llm)
    fake_llm.queue(LLMTask.classify, '{"fields":[{"index":0,"slot":"city"}]}')
    with pytest.raises(CompanySearcherError, match="conflicts"):
        plan(controls, candidate, fake_llm)


def test_never_infer_screening_answers(candidate, fake_llm):
    labels = [
        "Salary",
        "Sponsorship",
        "Years of experience",
        "Age",
        "Citizenship",
        "Manager email",
        "Consent",
        "Current employer name",
    ]
    controls = [Control(label=label, kind="text", name="q", required=True) for label in labels]
    result = plan(controls, candidate, fake_llm)
    assert not fake_llm.calls and not result.targets
    assert result.pending[: len(labels)] == labels


def test_real_form_dry_run_decline_then_submit_once(approved, portal):
    folder = Path(approved.folder)
    runner = CliRunner()
    dry = runner.invoke(cli, ["apply", str(approved.id)])
    assert dry.exit_code == 0, dry.output
    assert "Dry run only" in dry.output
    assert portal.gets == ["/opening"] and not portal.posts
    assert (folder / "dry-run.png").stat().st_size > 500
    assert not (folder / "pre-submit.png").exists()
    summary = json.loads((folder / "form-review.json").read_bytes())
    assert [f["source"] for f in summary["fields"]] == [
        "first_name",
        "last_name",
        "email",
        "resume",
        "cover_letter",
    ]
    assert not docs.apply(approved.id, False, lambda _: False)
    answers = iter([True, False])
    assert not docs.apply(approved.id, False, lambda _: next(answers))
    assert (folder / "pre-submit.png").is_file() and not portal.posts
    with session_scope() as s:
        assert s.get(SubmissionRow, approved.posting_id) is None
    confirmations = []

    def allow(message):
        confirmations.append(message)
        return True

    assert docs.apply(approved.id, False, allow)
    assert len(confirmations) == 2 and "pre-submit.png" in confirmations[-1]
    [(path, body)] = portal.posts
    assert path == "/opening/submit" and b"jane@example.org" in body
    parsed = BytesParser(policy=email_policy.default).parsebytes(
        f"Content-Type: {portal.types[0]}\r\n\r\n".encode() + body
    )
    files = {
        p.get_filename(): p.get_payload(decode=True)
        for p in parsed.iter_parts()
        if p.get_filename()
    }
    fields = {
        p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
        for p in parsed.iter_parts()
        if not p.get_filename()
    }
    assert fields == {"first": b"Jane", "last": b"Example", "email": b"jane@example.org"}
    assert files == {
        name: (folder / name).read_bytes() for name in ("resume.pdf", "cover_letter.docx")
    }
    assert (folder / "confirmation.png").is_file()
    tracked = reports.get(approved.id)
    assert tracked.status == "submitted"
    assert tracked.next_followup_at == tracked.submitted_at + timedelta(days=7)
    with pytest.raises(CompanySearcherError):
        docs.apply(approved.id, False, allow)
    assert len(portal.posts) == 1
    assert any("reserved" in e.note for e in service.history(approved.id))


def test_unknown_questions_go_to_dashboard_and_block_upload(approved, portal):
    portal.body = FORM.replace(
        "<button", '<label>Sponsorship?<input required name="q1"></label><button'
    )
    with pytest.raises(browser.NeedsInput, match="Sponsorship"):
        docs.apply(approved.id, False, lambda _: pytest.fail("should not ask"))
    assert not portal.posts and docs.pending(approved.id) == ["Sponsorship?"]
    assert reports.get(approved.id).status == "approved"
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert "Needs your input" in c.get("/").text
        assert "Sponsorship?" in c.get("/jobs/" + approved.posting_id).text
        assert c.get(f"/documents/{approved.id}/form-review.json").status_code == 200


def test_no_receipt_is_not_success_and_retries_are_locked(approved, portal):
    portal.reply = "Thank you for applying. Error: your application was not received."
    with pytest.raises(browser.NeedsInput, match="not confirmed"):
        docs.apply(approved.id, False, lambda _: True)
    assert not reports.get(approved.id).submitted_at
    with pytest.raises(CompanySearcherError, match="already attempted"):
        docs.apply(approved.id, False, lambda _: True)
    with pytest.raises(CompanySearcherError, match="already attempted"):
        docs.prepare(approved.posting_id, slots_only=True)
    assert len(portal.posts) == 1
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert "Verify receipt" in c.get("/").text
        detail = c.get("/jobs/" + approved.posting_id).text
        assert "Do not resubmit" in detail and "--live" not in detail
    reports.mark_applied(approved.id, "Verified receipt manually.")
    assert reports.get(approved.id).next_followup_at


def test_redirect_cannot_replay_the_submission(approved, portal):
    portal.post_status = 307
    with pytest.raises(browser.NeedsInput, match="Do not resubmit"):
        docs.apply(approved.id, False, lambda _: True)
    assert [p for p, _ in portal.posts] == ["/opening/submit"]
    assert not reports.get(approved.id).submitted_at


@pytest.mark.parametrize("status", [403, 429])
def test_blocked_form_downgrades_source(status, approved, portal):
    portal.get_status = status
    with pytest.raises(SourceBlockedError, match=str(status)):
        docs.apply(approved.id, False, lambda _: pytest.fail("Blocked before data entry"))
    assert policy.access("greenhouse:acme") == SourceAccessMode.notify_only
    assert not portal.posts and not docs.attempted(approved.posting_id)


def test_changed_attachment_at_final_confirmation(approved, portal):
    def change(message):
        if "Submit this application" in message:
            file = Path(approved.folder) / "resume.pdf"
            data = file.read_bytes()
            file.write_bytes(b"X" + data[1:])
        return True

    with pytest.raises(CompanySearcherError, match="modified"):
        docs.apply(approved.id, False, change)
    assert not docs.attempted(approved.posting_id) and not portal.posts


def test_browser_cannot_reserve_without_both_prompts(approved, portal, monkeypatch):
    def bypass(*args, **kwargs):
        kwargs["confirm"]("Fill?")
        kwargs["reserve"]()
        return True

    monkeypatch.setattr(browser, "assist", bypass)
    with pytest.raises(CompanySearcherError, match="two confirmations"):
        docs.apply(approved.id, False, lambda _: True)
    assert not docs.attempted(approved.posting_id) and not portal.posts


def test_approval_revoked_while_reviewing(approved, portal):
    def withdraw(message):
        if "Submit this application" in message:
            service.set_status(approved.id, ApplicationStatus.withdrawn)
        return True

    with pytest.raises(CompanySearcherError, match="permissions changed"):
        docs.apply(approved.id, False, withdraw)
    assert not portal.posts


@pytest.mark.parametrize(
    ("markup", "error"),
    [
        ("<input type=password>", SourceBlockedError),
        ("<div>Verify you are human</div>", SourceBlockedError),
        ("<div>2FA required</div>", SourceBlockedError),
        (FORM.replace("/opening/submit", "https://example.org/opening/submit"), browser.NeedsInput),
        (FORM.replace("/opening/submit", "/another/job/submit"), browser.NeedsInput),
        (FORM.replace("<button", '<button formaction="/other"'), browser.NeedsInput),
        (FORM.replace("Submit application", "Next"), browser.NeedsInput),
    ],
)
def test_unsupported_forms_do_not_submit(markup, error, portal, job, candidate, tmp_path):
    portal.body = markup
    with pytest.raises(error):
        browser.assist(
            job,
            candidate,
            tmp_path,
            dry_run=False,
            confirm=lambda _: pytest.fail("No disclosure allowed"),
            reserve=lambda: pytest.fail("Unexpected reservation"),
        )
    assert not portal.posts
