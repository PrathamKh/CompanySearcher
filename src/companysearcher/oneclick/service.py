"""Versioned preparation, user review and a single guarded handoff to the browser."""

import hashlib
import json
import re
from collections.abc import Callable
from datetime import date
from difflib import unified_diff
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from sqlalchemy import text as sql_text
from sqlalchemy.exc import IntegrityError

from companysearcher.apply import browser
from companysearcher.config import applications_dir, get_settings
from companysearcher.connectors import policy
from companysearcher.domain import (
    ApplicationStatus,
    JobPosting,
    Notification,
    Profile,
    QAReport,
    SourceAccessMode,
)
from companysearcher.errors import CompanySearcherError, SourceBlockedError
from companysearcher.interfaces import LLMClient
from companysearcher.llm.runtime import local_client
from companysearcher.notify.channels import send
from companysearcher.pipeline.scan import EXPECTED, error_text, lock, recheck
from companysearcher.profile.ingest import validate
from companysearcher.qa.checks import check
from companysearcher.render.documents import render
from companysearcher.storage import repos
from companysearcher.storage.db import (
    ApplicationEventRow,
    ApplicationRow,
    DraftRow,
    PostingRow,
    SubmissionRow,
    select,
    session_scope,
)
from companysearcher.tailoring.compose import Scope, compose
from companysearcher.tracker import reports, service


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def load(pid: str) -> tuple[JobPosting, Profile]:
    job, profile = repos.get_posting(pid), repos.load_profile()
    if not job or job.status != "open":
        raise CompanySearcherError("Posting not found or closed.")
    if job.needs_description:
        raise CompanySearcherError(
            "This alert has no job description. Open it in Jobs and paste the full posting first."
        )
    if not profile:
        raise CompanySearcherError("Import a resume first.", "companysearcher ingest RESUME")
    validate(profile)
    return job, profile


def inputs(job: JobPosting, profile: Profile) -> str:
    snapshot = job.model_dump_json(exclude={"fetched_at", "also_listed", "raw_hash"})
    return digest((snapshot + profile.model_dump_json()).encode())


def prepare(
    pid: str, slots_only: bool = False, scope: Scope | None = None, client: LLMClient | None = None
) -> Path:
    job, profile = load(pid)
    with lock(job.id):
        app_id = service.track(pid, job.company, job.title)
        app = reports.get(app_id)
        if app.submitted_at or app.status not in (
            "discovered",
            "shortlisted",
            "drafted",
            "approved",
        ):
            raise CompanySearcherError("This application is not open for drafting.")
        if attempted(pid):
            raise CompanySearcherError("Submission already attempted. Check the portal manually.")
        recheck(job)
        with local_client(not slots_only, client) as model:
            draft = compose(profile, job, model, scope or get_settings().oneclick_scope)
            report = check(draft, job, profile, model)
        if blockers := [i.message for i in report.blockers if i.code != "grammar_unavailable"]:
            raise CompanySearcherError("QA stopped rendering: " + "; ".join(blockers))
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", f"{job.company}_{job.title}")[:56]
        folder = applications_dir() / f"{slug}_{date.today()}_{uuid4().hex[:10]}"
        identity = profile.identity
        answers = "\n".join(
            f"{k.title()}: {v}"
            for k, v in identity.model_dump().items()
            if v and k in ("name", "email", "phone", "city", "address", "country")
        )
        diff = []
        for name, lines in (("resume", draft.resume), ("letter0", draft.letter)):
            diff.extend(
                unified_diff(
                    profile.documents.get(name, "").splitlines(),
                    lines,
                    fromfile=name,
                    tofile="tailored",
                    lineterm="",
                )
            )
        with TemporaryDirectory(dir=applications_dir()) as temp:
            staging = Path(temp)
            render(draft, staging, report)
            for filename, text in {
                "draft.json": draft.model_dump_json(indent=2),
                "qa_report.json": report.model_dump_json(indent=2),
                "posting.json": job.model_dump_json(indent=2),
                "posting.md": f"{job.company} | {job.title}\n{job.url}\n\n{job.description_text}",
                "answers.md": answers + "\n\nOther screening questions require your input.",
                "changes.diff": "\n".join(diff),
            }.items():
                (staging / filename).write_text(text, encoding="utf-8")
            hashes = {p.name: digest(p.read_bytes()) for p in staging.iterdir()}
            staging.rename(folder)
        with session_scope() as s:
            s.add(
                DraftRow(
                    folder=str(folder),
                    posting_id=pid,
                    profile_hash=inputs(job, profile),
                    hashes=json.dumps(hashes),
                )
            )
        service.record_documents(app_id, str(folder), hashes)
        repos.put(f"pending:{app_id}", "[]")
        service.set_status(app_id, ApplicationStatus.drafted, f"Prepared {folder.name}")
        return folder


def verify(app: ApplicationRow, job: JobPosting, profile: Profile) -> Path:
    if not app.folder or app.submitted_at:
        raise CompanySearcherError("No eligible draft or application already submitted.")
    folder = Path(app.folder)
    with session_scope() as s:
        row = s.get(DraftRow, app.folder)
        if s.get(SubmissionRow, job.id):
            raise CompanySearcherError("Submission already attempted. Check the portal manually.")
    if (
        not row
        or row.posting_id != job.id
        or row.profile_hash != inputs(job, profile)
        or row.hashes != app.doc_hashes
    ):
        raise CompanySearcherError("Posting or profile changed. Prepare and review again.")
    for name, expected in json.loads(row.hashes).items():
        file = folder / name
        if not file.is_file() or digest(file.read_bytes()) != expected:
            raise CompanySearcherError(f"Missing or modified file: {name}. Prepare again.")
    report = QAReport.model_validate_json((folder / "qa_report.json").read_bytes())
    if any(i.code != "grammar_unavailable" for i in report.blockers):
        raise CompanySearcherError("QA blockers remain. Fix the source and prepare again.")
    return folder


def approve(app_id: int, version: str, proofread: bool) -> None:
    app = reports.get(app_id)
    job, profile = load(app.posting_id)
    with lock(job.id):
        app = reports.get(app_id)
        if app.status != "drafted" or not proofread:
            raise CompanySearcherError("Review both documents and confirm manual proofreading.")
        folder = verify(app, job, profile)
        if folder.name != version:
            raise CompanySearcherError("Draft changed since preview; reopen the review.")
        service.set_status(app.id, ApplicationStatus.approved, f"Manually reviewed {version}")


def pending(app_id: int) -> list[str]:
    return json.loads(repos.value(f"pending:{app_id}", "[]"))


def attempted(pid: str) -> bool:
    with session_scope() as s:
        return s.get(SubmissionRow, pid) is not None


def _manual(app: ApplicationRow, questions: list[str]) -> None:
    repos.put(f"pending:{app.id}", json.dumps(questions))
    service.audit(app.id, "Needs input: " + "; ".join(questions))
    send(
        Notification(
            kind="info",
            title=f"Manual review: {app.company} - {app.title}",
            body="\n".join(questions),
            payload={"posting_id": app.posting_id},
        )
    )


def apply(
    app_id: int, dry_run: bool, confirm: Callable[[str], bool], *, suggest: bool = False
) -> bool:
    app = reports.get(app_id)
    job, profile = load(app.posting_id)
    with lock(job.id):
        app = reports.get(app_id)
        if app.status != "approved":
            raise CompanySearcherError("Review and approve this version before applying.")
        folder = verify(app, job, profile)
        reserved = False
        prompt_count = 0

        def check_approval(current: ApplicationRow | None) -> None:
            if (
                not current
                or current.status != "approved"
                or current.submitted_at
                or current.folder != app.folder
                or current.doc_hashes != app.doc_hashes
            ):
                raise CompanySearcherError("Approval or permissions changed. Review again.")

        def check_version() -> None:
            current = reports.get(app_id)
            check_approval(current)
            if policy.access(job.source) != job.access_mode:
                raise CompanySearcherError("Approval or permissions changed. Review again.")
            verify(current, *load(job.id))

        def permission(prompt: str) -> bool:
            nonlocal prompt_count
            if dry_run or prompt_count >= 2:
                raise CompanySearcherError("Unexpected application confirmation.")
            step = "data entry" if not prompt_count else "submission"
            allowed = confirm(prompt)
            service.audit(
                app_id,
                f"User accepted {step}." if allowed else f"User declined {step}. No submission.",
            )
            if allowed:
                prompt_count += 1
                if prompt_count == 1:
                    check_version()
            return allowed

        def reserve():
            nonlocal reserved
            if dry_run or reserved or prompt_count != 2:
                raise CompanySearcherError("A live submission requires two confirmations.")
            check_version()
            try:
                with session_scope() as s:
                    # Serialize the final decision with concurrent tracker changes.
                    s.execute(sql_text("BEGIN IMMEDIATE"))
                    check_approval(s.get(ApplicationRow, app_id))
                    s.add(SubmissionRow(posting_id=job.id, folder=str(folder)))
                    s.add(
                        ApplicationEventRow(
                            application_id=app_id,
                            status="approved",
                            note="Final approval recorded. Browser submission reserved.",
                        )
                    )
            except IntegrityError as exc:
                raise CompanySearcherError("Submission already attempted.") from exc
            reserved = True

        try:
            browser.target(job)
            recheck(job)
            with local_client(suggest) as client:
                submitted = browser.assist(
                    job,
                    profile,
                    folder,
                    dry_run=dry_run,
                    confirm=permission,
                    reserve=reserve,
                    client=client,
                )
            if submitted:
                if dry_run or not reserved:
                    raise CompanySearcherError("No authorized submission recorded.")
                reports.mark_applied(app.id, "Browser confirmed receipt.")
            elif reserved:
                raise browser.NeedsInput(["The portal did not confirm submission."])
        except browser.NeedsInput as exc:
            questions = exc.questions
            if reserved:
                questions = ["Check receipt manually. Do not resubmit.", *questions]
            _manual(app, questions)
            if reserved:
                raise browser.NeedsInput(questions) from exc
            raise
        except SourceBlockedError as exc:
            if policy.access(job.source) != SourceAccessMode.notify_only:
                send(Notification(kind="source_downgraded", title=policy.downgrade(exc)))
            questions = ["Source blocked. Verify the portal manually.", exc.reason]
            if reserved:
                questions.insert(0, "Submission uncertain. Do not resubmit.")
            _manual(app, questions)
            if reserved:
                raise browser.NeedsInput(questions) from exc
            raise
        except (CompanySearcherError, OSError, ValueError) as exc:
            if reserved:
                questions = ["Submission uncertain. Check for a receipt; do not resubmit."]
                _manual(app, questions)
                raise browser.NeedsInput(questions) from exc
            else:
                service.audit(app_id, f"Browser stopped before submission: {type(exc).__name__}")
            raise
        repos.put(f"pending:{app_id}", "[]")
        if dry_run:
            service.audit(app_id, "Dry run completed. No data entered, uploaded or submitted.")
        return submitted


def batch(threshold: float, slots_only: bool = False) -> list[Path]:
    if not 0 <= threshold <= 1:
        raise ValueError("Score must be between 0 and 1.")
    with session_scope() as s:
        rows = s.exec(
            select(PostingRow).where(
                PostingRow.status == "open", PostingRow.score >= threshold, PostingRow.notified
            )
        ).all()
    skip = {
        a.posting_id
        for a in service.list_applications()
        if a.status not in ("discovered", "shortlisted")
    }
    completed = []
    failures = []
    for row in rows:
        if row.id in skip:
            continue
        try:
            completed.append(prepare(row.id, slots_only))
        except EXPECTED as exc:
            failures.append(f"{row.id}: {error_text(exc)}")
    if failures:
        summary = f"Prepared {len(completed)}; {len(failures)} failed. See the tracker and inbox."
        send(Notification(kind="run_failed", title=summary, body="\n".join(failures)))
        raise CompanySearcherError(summary)
    return completed
