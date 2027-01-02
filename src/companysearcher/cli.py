"""Local command line interface."""

import json
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Annotated, Literal

import typer
import uvicorn

from companysearcher import __version__, config
from companysearcher.connectors import policy
from companysearcher.domain import ApplicationStatus, Preferences, SearchQuery
from companysearcher.llm.runtime import local_client
from companysearcher.logging_setup import setup_logging
from companysearcher.notify.channels import reminders
from companysearcher.oneclick import service as docs
from companysearcher.pipeline.scan import EXPECTED, error_text, paste, run
from companysearcher.profile.ingest import extract, read_text
from companysearcher.profile.ingest import review as confirm_profile
from companysearcher.scheduler.service import catch_up
from companysearcher.storage import repos
from companysearcher.storage.db import PostingRow, get_engine, select, session_scope
from companysearcher.storage.secrets import set_secret
from companysearcher.tracker import reports, service

app = typer.Typer(
    help="Local job scanner and application assistant.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)


def command(func: Callable):
    @wraps(func)
    def safe(*args, **kwargs):
        setup_logging()
        try:
            return func(*args, **kwargs)
        except EXPECTED as exc:
            typer.echo(str(exc) if isinstance(exc, ValueError) else error_text(exc), err=True)
            raise typer.Exit(1) from exc

    return app.command()(safe)


@app.command()
def version():
    typer.echo(__version__)


@command
def init():
    """Initialize local data storage."""
    get_engine()
    typer.echo(config.data_dir())


@command
def doctor():
    """Check inference, model routing, driver and local proofreading tools."""
    from companysearcher.llm.runtime import diagnostics

    typer.echo(diagnostics())
    cfg = config.get_settings()
    if (
        not cfg.languagetool_dir
        or not (cfg.languagetool_dir / "languagetool-commandline.jar").is_file()
    ):
        typer.echo(
            "Grammar unavailable: winget install EclipseAdoptium.Temurin.21.JRE; "
            "set COMPANYSEARCHER_LANGUAGETOOL_DIR to the extracted LanguageTool directory."
        )
    typer.echo(f"Browser: {config.browser_options().get('channel', 'Playwright Chromium')}")


@command
def secret(name: str):
    """Store smtp_password, adzuna_id or adzuna_key in the OS keyring."""
    set_secret(name, typer.prompt(name, hide_input=True))


@command
def ingest(
    resume: Path, letter: Annotated[list[Path] | None, typer.Option()] = None, offline: bool = False
):
    """Import a resume. --offline skips LLM classification."""
    with local_client(not offline) as client:
        p = extract(read_text(resume), [read_text(f) for f in letter or []], client)
    repos.save_profile(p)
    typer.echo(f"Imported {len(p.facts)} facts. Check them with companysearcher profile --confirm")


@command
def profile(confirm: bool = False):
    """Review the source ledger; use the dashboard to correct classifications."""
    p = repos.load_profile()
    if not p:
        raise typer.BadParameter("Import a resume first.")
    typer.echo(p.identity.model_dump_json(exclude_none=True))
    for f in p.facts:
        typer.echo(f"{f.id} {f.kind}: {f.text}")
    if confirm and typer.confirm("Are the contact details, facts and categories correct?"):
        repos.save_profile(confirm_profile(p))


@command
def preferences(file: Path | None = None):
    """Show preferences or set them from a JSON file."""
    if file:
        obj = Preferences.model_validate_json(file.read_bytes())
        repos.put("preferences", obj.model_dump_json())
    typer.echo(repos.preferences().model_dump_json(indent=2))


@command
def source(name: str, enable: bool = False, disable: bool = False):
    """Inspect or change a provider's access mode."""
    if enable and disable:
        raise typer.BadParameter("Choose one action.")
    if enable and name in policy.RESTRICTED:
        typer.confirm("Automation may violate site terms. Do you have permission?", abort=True)
    if enable or disable:
        policy.set_access(name, enable)
    typer.echo(policy.access(name))


@command
def search(
    keywords: Annotated[str, typer.Argument()] = "",
    source: Annotated[list[str] | None, typer.Option()] = None,
    location: str = "",
    language: str = "",
    country: str = "",
    save: str = "",
    cron: str = "",
    threshold: float | None = None,
    offline: bool = False,
    auto_prepare: bool = False,
    query_file: Path | None = None,
):
    """Search APIs with repeated --source vendor:slug. --save persists a schedule."""
    q = (
        SearchQuery.model_validate_json(query_file.read_bytes())
        if query_file
        else SearchQuery(
            keywords=split(keywords),
            locations=split(location),
            languages=split(language),
            countries=split(country),
            sources=source or [],
            threshold=threshold,
            use_model=not offline,
            auto_prepare=auto_prepare,
        )
    )
    q.sources = [policy.normalize_spec(spec) for spec in q.sources]
    policy.validate_sources(q.sources)
    if save:
        repos.save_search(save, q, cron or config.get_settings().scan_cron)
    result = run(q, save or "one-off")
    typer.echo(result.model_dump_json())
    jobs()
    if result.errors:
        raise typer.Exit(1)


def split(text: str) -> list[str]:
    return [s.strip() for s in text.split(",") if s.strip()]


@command
def scan(due: bool = False):
    """Run every saved search, or only missed schedules with --due."""
    if due:
        catch_up()
        return
    saved = repos.list_searches()
    if not saved:
        typer.echo("No saved searches. Use search --save NAME --source BOARD.")
    failed = False
    for name, _, q in saved:
        result = run(q, name)
        typer.echo(result.model_dump_json())
        failed |= bool(result.errors)
    reminders()
    if failed:
        raise typer.Exit(1)


@command
def jobs():
    """List open jobs ranked by score."""
    with session_scope() as s:
        rows = s.exec(
            select(PostingRow).where(PostingRow.status == "open").order_by(PostingRow.score.desc())
        ).all()
    for row in rows:
        p = repos.get_posting(row.id)
        typer.echo(f"{row.id} {row.score or 0:.0%} {p.company} | {p.title} | {p.url}")


@command
def add(
    url: str,
    title: str,
    company: str,
    description: Path,
    location: str = "",
    country: str = "",
    language: str = "",
):
    """Score a manually supplied listing without fetching its URL."""
    typer.echo(paste(url, title, company, location, read_text(description), country, language).id)


@command
def import_jobs(file: Path, language: str = "", country: str = ""):
    """Import a JobSpy CSV or saved .eml alert without fetching URLs."""
    from companysearcher.connectors.manual import import_csv

    for job in import_csv(file, language, country):
        typer.echo(f"{job.id} {job.title}")


@command
def prepare(
    job_id: str,
    slots_only: bool = False,
    scope: Literal["minimal", "standard", "extended"] | None = None,
):
    """Write a versioned manual package with PDF, DOCX, answers and QA."""
    typer.echo(docs.prepare(job_id, slots_only, scope))


@command
def batch(threshold: float = 0.8, slots_only: bool = False):
    """Prepare new notified jobs at or above the given score."""
    for folder in docs.batch(threshold, slots_only):
        typer.echo(folder)


@command
def review(app_id: int, approve: bool = False):
    """Show draft changes and QA. Optionally approve that version after manual review."""
    row = reports.get(app_id)
    if not row.folder:
        raise typer.BadParameter("No prepared documents.")
    folder = Path(row.folder)
    typer.echo(folder)
    for name in ["changes.diff", "qa_report.json"]:
        typer.echo((folder / name).read_text(encoding="utf-8"))
    if approve:
        typer.confirm("I checked both PDFs and proofread the facts and language.", abort=True)
        docs.approve(app_id, folder.name, True)


@command
def apply(app_id: int, live: bool = False, suggest: bool = False):
    """Inspect a form. --suggest uses local field hints. --live requires two confirmations."""
    submitted = docs.apply(
        app_id, not live, lambda msg: typer.confirm(msg, default=False), suggest=suggest
    )
    if not live:
        folder = Path(reports.get(app_id).folder)
        typer.echo(f"Dry run only. Review {folder / 'dry-run.png'}")
        typer.echo((folder / "form-review.json").read_text(encoding="utf-8"))
    else:
        typer.echo("Submission confirmed by the portal." if submitted else "Cancelled. Not sent.")


@command
def applications(export: Path | None = None):
    """Show application IDs and status; export to CSV or HTML."""
    if export:
        reports.export(export)
    for item in service.list_applications():
        typer.echo(f"{item.id} {item.status} {item.posting_id} {item.company} | {item.title}")
        if not item.submitted_at:
            if docs.attempted(item.posting_id):
                typer.echo("  Verify receipt. Do not resubmit.")
            for question in docs.pending(item.id):
                typer.echo(f"  Needs input: {question}")
    typer.echo(json.dumps(service.funnel()))


@command
def status(app_id: int, state: ApplicationStatus, note: str = ""):
    """Record a manual submission, response or interview note."""
    if state in {ApplicationStatus.approved, ApplicationStatus.drafted}:
        raise typer.BadParameter("Use prepare and review for document transitions.")
    if state == ApplicationStatus.submitted:
        typer.confirm("Have you confirmed that the application was submitted?", abort=True)
        reports.mark_applied(app_id, note or "Manual submission")
    else:
        service.set_status(app_id, state, note)


@command
def followups(done: int | None = None):
    """Review due drafts. --done ID records an already sent follow-up."""
    if done is not None:
        service.mark_followup_done(done)
    for item in service.due_followups():
        typer.echo(f"{item.id}: {reports.followup(item)}")


@command
def serve():
    """Start the dashboard and scheduler on loopback only."""
    uvicorn.run(
        "companysearcher.api.dashboard:app",
        host="127.0.0.1",
        port=config.get_settings().port,
        access_log=False,
    )
