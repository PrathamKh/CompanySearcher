"""Discovery never invokes a form driver. One run owns the scan lock across processes."""

import logging
import random
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Error as BrowserError

from companysearcher.config import data_dir, get_settings
from companysearcher.connectors import policy
from companysearcher.connectors.feeds import clean_text, safe_url
from companysearcher.domain import (
    ApplicationStatus,
    JobPosting,
    MatchResult,
    Notification,
    PostingStatus,
    SearchQuery,
    SourceAccessMode,
)
from companysearcher.errors import CompanySearcherError, SourceBlockedError
from companysearcher.interfaces import JobSource, LLMClient
from companysearcher.llm.runtime import local_client
from companysearcher.matching.score import reasons, score
from companysearcher.notify.channels import send
from companysearcher.storage import repos
from companysearcher.storage.db import (
    ApplicationRow,
    PostingRow,
    RunRow,
    SavedSearchRow,
    select,
    session_scope,
    utcnow,
)
from companysearcher.tracker import service

EXPECTED = (CompanySearcherError, OSError, ValueError, httpx.HTTPError, BrowserError)


@contextmanager
def lock(name: str):
    import os

    with (data_dir() / f"{name}.lock").open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise CompanySearcherError(f"{name} already running.") from exc
        yield


def close(job: JobPosting) -> None:
    repos.mark_closed(job.id)
    with session_scope() as s:
        app = s.exec(select(ApplicationRow).where(ApplicationRow.posting_id == job.id)).first()
    if (
        app
        and not app.submitted_at
        and app.status in ("discovered", "shortlisted", "drafted", "approved")
    ):
        service.set_status(app.id, ApplicationStatus.closed_posting, "Listing closed")


def recheck(job: JobPosting) -> None:
    if job.status != PostingStatus.open:
        raise CompanySearcherError("Posting is closed or not confirmed open.")
    if (
        job.access_mode == SourceAccessMode.api
        and policy.access(job.source) == SourceAccessMode.api
    ):
        try:
            opened = policy.source(job.source).is_open(job)
        except SourceBlockedError as exc:
            send(Notification(kind="source_downgraded", title=policy.downgrade(exc)))
            raise
        if opened is False:
            close(job)
            raise CompanySearcherError("Posting is no longer accepting applications.")


def record(
    job: JobPosting,
    result: MatchResult,
    threshold: float,
    notify: Callable[[Notification], None] = send,
) -> bool:
    repos.upsert_posting(job, result.score)
    repos.put(f"match:{job.id}", result.model_dump_json())
    with session_scope() as s:
        row = s.get(PostingRow, job.id)
    if result.hard_filter_reasons or result.score < threshold or row.notified:
        return False
    main = JobPosting.model_validate_json(row.payload)
    app_id = service.track(main.id, main.company, main.title)
    with session_scope() as s:
        app = s.get(ApplicationRow, app_id)
    if app.submitted_at:
        return False
    if app.status == "closed_posting":
        service.set_status(app_id, ApplicationStatus.discovered, "API listed the vacancy again")
    links = "\n".join(f"Also listed on {a.source}: {a.url}" for a in main.also_listed)
    restricted = main.access_mode == SourceAccessMode.notify_only
    link = f"http://127.0.0.1:{get_settings().port}/jobs/{main.id}"
    notify(
        Notification(
            kind="notify_only_job" if restricted else "new_jobs",
            title=f"{result.score:.0%} | {main.title} — {main.company}",
            body=f"{result.explanation}\n{links}\nPrepare application: {link}",
            url=main.url,
            payload={"posting_id": main.id, "score": result.score},
        )
    )
    repos.mark_notified(main.id)
    return True


def paste(
    url: str,
    title: str,
    company: str,
    location: str,
    description: str,
    country: str,
    language: str,
    notify: Callable[[Notification], None] = send,
) -> JobPosting:
    title, company, description = map(clean_text, (title, company, description))
    if not all((title, company, description)):
        raise ValueError("Supply the role, company and posting text.")
    link = safe_url(url)
    host = urlsplit(link).hostname or ""
    name = next(
        (n for n, d in policy.RESTRICTED.items() if host == d or host.endswith("." + d)), "manual"
    )
    job = JobPosting.create(
        source=name,
        url=link,
        title=title,
        company=company,
        location=location.strip(),
        description_text=description,
        country=country.upper(),
        language=language.lower(),
        access_mode=SourceAccessMode.notify_only,
    )
    current = repos.get_posting(job.id)
    if current and current.status == PostingStatus.closed:
        raise CompanySearcherError("Posting previously closed. Verify it has reopened via the API.")
    result = score(job, SearchQuery(), repos.preferences(), repos.load_profile())
    threshold = get_settings().match_threshold
    sent = record(job, result, threshold, notify)
    if (
        current
        and not sent
        and not result.hard_filter_reasons
        and result.score >= threshold
        and link not in {current.url, *(a.url for a in current.also_listed)}
    ):
        notify(
            Notification(
                kind="notify_only_job",
                title=f"Also listed on {name}: {title}",
                url=link,
                payload={"posting_id": job.id},
            )
        )
    return job


def error_text(exc: Exception) -> str:
    if isinstance(exc, CompanySearcherError):
        return str(exc)
    return f"{type(exc).__name__}: check input, network and local tool availability."


def run(
    query: SearchQuery,
    name: str = "one-off",
    *,
    client: LLMClient | None = None,
    factory: Callable[[str], JobSource] = policy.source,
    notify: Callable[[Notification], None] = send,
) -> RunRow:
    with lock("scan"), ExitStack() as stack:
        return _scan(query, name, client, factory, notify, stack)


def _scan(query, name, client, factory, notify, stack: ExitStack) -> RunRow:
    job_run = RunRow(search_name=name)
    with session_scope() as s:
        s.add(job_run)
    errors = []
    profile, prefs = repos.load_profile(), repos.preferences()
    threshold = get_settings().match_threshold if query.threshold is None else query.threshold

    def report(text, kind="run_failed"):
        logging.error("Scan %s: %s", name, text)
        errors.append(text)
        notify(Notification(kind=kind, title=f"Scan: {name}", body=text))

    try:
        try:
            client = stack.enter_context(local_client(query.use_model, client))
        except CompanySearcherError as exc:
            report(str(exc), "model_missing")
            return job_run
        if not query.sources:
            report("No sources selected. Add a public board, e.g. greenhouse:stripe.")
        seen = {}
        for spec in dict.fromkeys(query.sources):
            if policy.access(spec) == SourceAccessMode.notify_only:
                notify(
                    Notification(
                        kind="info",
                        title=f"{policy.provider(spec)} is notify only",
                        body="Paste a listing or use a permitted API.",
                    )
                )
                continue
            try:
                feed = factory(spec)
                if factory is policy.source:
                    time.sleep(random.uniform(0.35, 1.1))
                # Board APIs already return the full listing. Filter locally before the score cap.
                board = policy.provider(spec) in {"greenhouse", "lever", "lever-eu", "ashby"}
                request = query.model_copy(update={"limit": 500}) if board else query
                jobs = list(feed.search(request))
                accepted = 0
                current_ids = {j.id for j in jobs}
                for old in repos.list_postings(PostingStatus.open):
                    if (
                        old.source == spec
                        and old.id not in current_ids
                        and old.access_mode == SourceAccessMode.api
                        and feed.is_open(old) is False
                    ):
                        close(old)
                for job in jobs:
                    if job.status == PostingStatus.closed:
                        current = repos.get_posting(job.id)
                        if (
                            current
                            and current.source == job.source
                            and (
                                not current.source_job_id
                                or current.source_job_id == job.source_job_id
                            )
                        ):
                            close(job)
                        continue
                    if (
                        job.status != PostingStatus.open
                        or accepted >= query.limit
                        or reasons(job, query, prefs, profile)
                    ):
                        continue
                    accepted += 1
                    job.access_mode = policy.access(spec)
                    result = score(job, query, prefs, profile, client)
                    repos.upsert_posting(job, result.score)
                    if job.id not in seen or seen[job.id].score < result.score:
                        seen[job.id] = result
            except SourceBlockedError as exc:
                report(policy.downgrade(exc), "source_downgraded")
            except EXPECTED as exc:
                report(f"{policy.provider(spec)}: {error_text(exc)}")
        job_run.found = len(seen)
        for result in sorted(seen.values(), key=lambda m: -m.score)[: query.limit]:
            job = repos.get_posting(result.job_id)
            if job and job.status == PostingStatus.open and record(job, result, threshold, notify):
                job_run.new += 1
                if query.auto_prepare:
                    from companysearcher.oneclick.service import prepare

                    try:
                        prepare(job.id, slots_only=not query.use_model, client=client)
                    except EXPECTED as exc:
                        report(f"{job.id}: {error_text(exc)}")
    finally:
        job_run.finished_at = utcnow()
        job_run.errors = "\n".join(errors)
        with session_scope() as s:
            s.merge(job_run)
            saved = s.exec(select(SavedSearchRow).where(SavedSearchRow.name == name)).first()
            if saved:
                saved.last_run = job_run.finished_at
    return job_run
