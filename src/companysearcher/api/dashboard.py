"""Local-only review surface. There is deliberately no web route that clicks submit."""

import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from companysearcher.apply.browser import target
from companysearcher.config import alerts_dir, get_settings
from companysearcher.connectors import manual, policy
from companysearcher.domain import (
    ApplicationStatus,
    FactKind,
    JobPosting,
    Notification,
    Preferences,
    QAReport,
    RemoteMode,
    SearchQuery,
)
from companysearcher.errors import CompanySearcherError
from companysearcher.llm.runtime import local_client
from companysearcher.oneclick import service as docs
from companysearcher.pipeline.scan import import_listing, paste, run
from companysearcher.profile.ingest import extract, read_text, review
from companysearcher.profile.translations import (
    Language,
    Translations,
    propose,
)
from companysearcher.profile.translations import approve as approve_language
from companysearcher.scheduler import service as scheduler
from companysearcher.storage import repos
from companysearcher.storage.db import (
    InboxRow,
    LocalValue,
    PostingRow,
    RunRow,
    SavedSearchRow,
    SubmissionRow,
    select,
    session_scope,
)
from companysearcher.tailoring.compose import Draft, Scope
from companysearcher.tracker import reports, service

ROOT = Path(__file__).parents[1] / "web"
templates = Jinja2Templates(directory=str(ROOT / "templates"))
token = secrets.token_urlsafe()


@asynccontextmanager
async def lifespan(app: FastAPI):
    with scheduler.running() as active:
        app.state.scheduler = active
        yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.middleware("http")
async def local_only(request: Request, call_next):
    if request.method != "GET":
        origin = request.headers.get("origin")
        if (origin and origin != str(request.base_url).rstrip("/")) or request.headers.get(
            "sec-fetch-site", "same-origin"
        ) not in ("same-origin", "none"):
            return PlainTextResponse("Open the local dashboard directly.", 403)
    response = await call_next(request)
    if response.status_code == 303 and request.headers.get("x-dashboard") == "1":
        response = JSONResponse({"location": response.headers["location"]})
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    # Native POSTs send Origin: null under no-referrer in Chromium.
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; form-action 'self'; frame-ancestors 'self'; base-uri 'none'"
    )
    return response


@app.exception_handler(CompanySearcherError)
@app.exception_handler(ValueError)
def handle(request: Request, exc: Exception):
    return PlainTextResponse(str(exc), 400)


@app.exception_handler(RequestValidationError)
def validation(request: Request, exc: RequestValidationError):
    return PlainTextResponse(
        "; ".join(f"{err['loc'][-1]}: {err['msg']}" for err in exc.errors()), 422
    )


def check(csrf: str):
    if not secrets.compare_digest(token, csrf):
        raise HTTPException(403, "Reload the dashboard")


def go(path="/"):
    return RedirectResponse(path, status_code=303)


def render(request: Request, name: str, **context) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request, name=name, context={"csrf": token, "config": get_settings(), **context}
    )


@app.get("/")
def home(request: Request):
    with session_scope() as s:
        jobs = s.exec(
            select(PostingRow)
            .where(PostingRow.status == "open")
            .order_by(PostingRow.score.desc(), PostingRow.first_seen.desc())
        ).all()
        runs = s.exec(select(RunRow).order_by(RunRow.id.desc()).limit(12)).all()
        attempted = set(s.exec(select(SubmissionRow.posting_id)).all())
        pending = {
            int(row.key.split(":")[1]): json.loads(row.value)
            for row in s.exec(select(LocalValue).where(LocalValue.key.startswith("pending:")))
        }
        alerts = [
            (r.id, r.read, Notification.model_validate_json(r.payload))
            for r in s.exec(select(InboxRow).order_by(InboxRow.read, InboxRow.id.desc()).limit(50))
        ]
        schedules = s.exec(select(SavedSearchRow).order_by(SavedSearchRow.id.desc())).all()
    searches = [(r, SearchQuery.model_validate_json(r.payload)) for r in schedules]
    edit = next(
        ((r, q) for r, q in searches if str(r.id) == request.query_params.get("edit")), None
    )
    selected = edit[1] if edit else SearchQuery(use_model=False)
    alert_sources = [f"alerts:{name}" for name in policy.PORTALS]
    board_names = ("bundesagentur", "adzuna:de", "adzuna:gb", "adzuna:fr", "adzuna:nl", "adzuna:us")
    extra_sources = [
        spec for spec in selected.sources if spec not in (*alert_sources, *board_names)
    ]
    times = {
        job.id[7:]: job.next_run_time
        for job in request.app.state.scheduler.get_jobs()
        if job.id.startswith("search:")
    }
    apps = service.list_applications()
    return render(
        request,
        "home.html",
        jobs=[(JobPosting.model_validate_json(r.payload), r.score) for r in jobs],
        apps=apps,
        attempted=attempted,
        submitted={a.posting_id for a in apps if a.submitted_at},
        pending=pending,
        runs=runs,
        alerts=alerts,
        profile=repos.load_profile(),
        searches=searches,
        edit=edit[0] if edit else None,
        query=selected,
        boards=board_names,
        extra_sources=extra_sources,
        times=times,
        portals=policy.PORTALS,
        alerts_dir=alerts_dir(),
        remote_modes=RemoteMode,
        run_result=next((r for r in runs if str(r.id) == request.query_params.get("run")), None),
        funnel=service.funnel(),
        due=[(a, reports.followup(a)) for a in service.due_followups()],
        prefs=repos.preferences(),
        modes={k: policy.access(k).value for k in sorted(policy.PUBLIC | policy.RESTRICTED.keys())},
        restricted=policy.RESTRICTED,
        categories=list(FactKind),
    )


@app.get("/api/status")
def status():
    from companysearcher.llm.runtime import diagnostics

    return {
        "diagnostics": diagnostics(),
        "tracked": service.funnel(),
        "saved": [n for n, _, _ in repos.list_searches()],
        "followups_due": len(service.due_followups()),
    }


@app.get("/api/jobs")
def jobs():
    with session_scope() as s:
        rows = s.exec(
            select(PostingRow).where(PostingRow.status == "open").order_by(PostingRow.score.desc())
        ).all()
    return [
        {
            "id": r.id,
            "score": r.score,
            "title": json.loads(r.payload)["title"],
            "company": json.loads(r.payload)["company"],
        }
        for r in rows
    ]


@app.post("/profile")
def ingest(
    csrf: str = Form(),
    resume: UploadFile = Form(),
    letter: UploadFile | None = Form(None),
    offline: bool = Form(False),
):
    check(csrf)
    with TemporaryDirectory() as tmp, local_client(not offline) as client:

        def read(upload: UploadFile) -> str:
            data = upload.file.read(10_000_001)
            if len(data) > 10_000_000:
                raise CompanySearcherError("Maximum document size: 10 MB.")
            file = Path(tmp) / ("input" + Path(upload.filename or "").suffix)
            file.write_bytes(data)
            return read_text(file)

        p = extract(
            read(resume),
            [read(letter)] if letter and letter.filename else [],
            client,
        )
    repos.save_profile(p)
    return go("/#profile")


@app.post("/profile/review")
async def confirm(request: Request, csrf: str = Form(), checked: bool = Form(False)):
    check(csrf)
    p = repos.load_profile()
    if not p or not checked:
        raise CompanySearcherError("Import and verify the source facts.")
    form = await request.form()
    if form.get("version") != docs.digest(p.model_dump_json().encode()):
        raise CompanySearcherError("Profile changed. Reopen review.")
    for attr in ("name", "email", "phone", "city"):
        value = str(form.get(attr, "")).strip()
        if attr == "name" and not value:
            raise ValueError("Name required.")
        setattr(p.identity, attr, value or None)
    repos.save_profile(review(p, {f.id: FactKind(form[f.id]) for f in p.facts}))
    return go("/#profile")


templates.env.globals["profile_version"] = lambda p: docs.digest(p.model_dump_json().encode())


@app.post("/translate")
def translate(request: Request, lang: Language = Form(), csrf: str = Form()):
    check(csrf)
    p = repos.load_profile()
    if not p:
        raise ValueError("Import your profile first.")
    with local_client() as client:
        result = propose(p, lang, client)
    key = secrets.token_hex(12)
    version = docs.digest(p.model_dump_json().encode())
    repos.put("translate:" + key, json.dumps([version, lang, result.model_dump()]))
    return render(
        request, "translate.html", lines=result.lines, index=p.fact_index(), key=key, lang=lang
    )


@app.post("/translate/confirm")
def confirm_translation(key: str = Form(), csrf: str = Form(), verified: bool = Form(False)):
    check(csrf)
    p = repos.load_profile()
    saved = repos.value("translate:" + key)
    if not verified or not saved or not p:
        raise ValueError("Check all proposed translations first.")
    version, lang, data = json.loads(saved)
    if version != docs.digest(p.model_dump_json().encode()):
        raise ValueError("Profile changed. Generate new translations.")
    approve_language(p, lang, Translations.model_validate(data))
    repos.save_profile(p)
    repos.put("translate:" + key, "")
    return go("/#profile")


def parts(text: str) -> list[str]:
    return [v.strip() for v in text.split(",") if v.strip()]


@app.post("/preferences")
def preferences(
    csrf: str = Form(),
    payload: str = Form(""),
    titles: str = Form(""),
    locations: str = Form(""),
    countries: str = Form(""),
    languages: str = Form(""),
    remote: str = Form(""),
    min_salary: str = Form(""),
    blocklist_companies: str = Form(""),
    blocklist_keywords: str = Form(""),
    authorized: str = Form(""),
    excluded: str = Form(""),
):
    check(csrf)
    if payload:
        value = Preferences.model_validate_json(payload)
    else:
        allow, deny = parts(authorized.upper()), parts(excluded.upper())
        if set(allow) & set(deny):
            raise ValueError("A country cannot be both authorized and excluded.")
        value = Preferences(
            titles=parts(titles),
            locations=parts(locations),
            countries=parts(countries.upper()),
            languages=parts(languages),
            remote=RemoteMode(remote) if remote else None,
            min_salary=float(min_salary) if min_salary else None,
            blocklist_companies=parts(blocklist_companies),
            blocklist_keywords=parts(blocklist_keywords),
            work_authorization={**dict.fromkeys(allow, True), **dict.fromkeys(deny, False)},
        )
    repos.put("preferences", value.model_dump_json())
    return go("/#profile")


@app.post("/search")
def save(
    request: Request,
    csrf: str = Form(),
    name: str = Form(),
    cron: str = Form(),
    sources: str = Form(""),
    provider: list[str] = Form([]),
    titles: str = Form(""),
    countries: str = Form(""),
    remote: str = Form(""),
    max_age_days: str = Form(""),
    limit: int = Form(50),
    keywords: str = Form(""),
    location: str = Form(""),
    languages: str = Form(""),
    threshold: float = Form(0.6),
    offline: bool = Form(False),
    auto_prepare: bool = Form(False),
    scan_now: bool = Form(False),
):
    check(csrf)

    specs = [policy.normalize_spec(spec) for spec in [*provider, *parts(sources)]]
    age = int(max_age_days) if max_age_days else None
    if age is not None and age < 1:
        raise ValueError("Enter a positive posting age or leave it blank.")
    q = SearchQuery(
        keywords=parts(keywords),
        titles=parts(titles),
        countries=parts(countries.upper()),
        remote=RemoteMode(remote) if remote else None,
        max_age_days=age,
        limit=limit,
        sources=list(dict.fromkeys(specs)),
        locations=parts(location),
        languages=parts(languages),
        threshold=threshold,
        use_model=not offline,
        auto_prepare=auto_prepare,
    )
    policy.validate_sources(q.sources)
    repos.save_search(name.strip(), q, cron)
    scheduler.sync(request.app.state.scheduler)
    if scan_now:
        result = run(q, name.strip())
        return go(f"/?run={result.id}#jobs")
    return go("/?saved=1#searches")


@app.post("/search/remove")
def remove(request: Request, csrf: str = Form(), name: str = Form()):
    check(csrf)
    with session_scope() as s:
        row = s.exec(select(SavedSearchRow).where(SavedSearchRow.name == name)).first()
        if row:
            row.enabled = False
    scheduler.sync(request.app.state.scheduler)
    return go("/#searches")


@app.post("/search/enable")
def enable(request: Request, csrf: str = Form(), name: str = Form()):
    check(csrf)
    with session_scope() as s:
        row = s.exec(select(SavedSearchRow).where(SavedSearchRow.name == name)).first()
        if not row:
            raise HTTPException(404, "Unknown search")
        policy.validate_sources(SearchQuery.model_validate_json(row.payload).sources)
        row.enabled = True
    scheduler.sync(request.app.state.scheduler)
    return go("/#searches")


@app.post("/scan")
def scan(csrf: str = Form(), name: str = Form()):
    check(csrf)
    query = next((q for n, _, q in repos.list_searches() if n == name), None)
    if not query:
        raise HTTPException(404, "Unknown search")
    result = run(query, name)
    return go(f"/?run={result.id}#jobs")


@app.post("/inbox/read")
def mark_read(csrf: str = Form(), item: int = Form()):
    check(csrf)
    with session_scope() as s:
        row = s.get(InboxRow, item)
        if not row:
            raise HTTPException(404, "Message not found.")
        row.read = True
    return go("/#inbox")


@app.get("/tracker.csv")
def export_tracker():
    with TemporaryDirectory() as root:
        file = Path(root) / "tracker.csv"
        reports.export(file)
        return Response(
            file.read_bytes(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="tracker.csv"'},
        )


@app.post("/import-jobs")
def import_jobs(
    csrf: str = Form(),
    export: UploadFile = Form(),
    country: str = Form(""),
    language: str = Form(""),
):
    check(csrf)
    jobs = manual.parse_export(
        export.filename or "", export.file.read(manual.MAX_BYTES + 1), language, country
    )
    ids = set()
    skipped = 0
    for job in jobs:
        existing = repos.get_posting(job.id)
        if existing and existing.status != "open":
            skipped += 1
            continue
        ids.add(import_listing(job).id)
    return go(f"/?imported={len(ids)}&skipped={skipped}#jobs")


@app.post("/access")
def access(csrf: str = Form(), source: str = Form(), enable: bool = Form(False)):
    check(csrf)
    policy.set_access(source, enable)
    return go("/#sources")


@app.post("/paste")
def add(
    csrf: str = Form(),
    url: str = Form(),
    company: str = Form(),
    title: str = Form(),
    description: str = Form(),
    location: str = Form(""),
    country: str = Form(""),
    language: str = Form(""),
):
    check(csrf)
    job = paste(url, title, company, location, description, country, language)
    return go("/jobs/" + job.id)


@app.get("/jobs/{pid}")
def detail(request: Request, pid: str):
    job = repos.get_posting(pid)
    if not job:
        raise HTTPException(404)
    current = next((a for a in service.list_applications() if a.posting_id == pid), None)
    try:
        target(job)
    except (CompanySearcherError, ValueError):
        can_assist = False
    else:
        can_assist = True
    profile = repos.load_profile()
    uncertain = bool(current and not current.submitted_at and docs.attempted(pid))
    fields = {}
    if current and current.folder:
        root = Path(current.folder)
        try:
            fields = {
                "draft": Draft.model_validate_json((root / "draft.json").read_bytes()),
                "report": QAReport.model_validate_json((root / "qa_report.json").read_bytes()),
                "version": root.name,
                "answers": (root / "answers.md").read_text(encoding="utf-8"),
                "diff": (root / "changes.diff").read_text(encoding="utf-8"),
                "pending": docs.pending(current.id) if not current.submitted_at else [],
                "previews": [name for name in BROWSER_ARTIFACTS if (root / name).is_file()],
            }
            if not current.submitted_at and not uncertain and job.status == "open":
                docs.verify(current, *docs.load(pid))
        except CompanySearcherError as exc:
            fields["review_error"] = str(exc)
        except (OSError, ValueError):
            fields = {
                "review_error": "Draft files missing or unreadable. Restore the application "
                "folder or prepare a new version if you have not applied."
            }
    return render(
        request,
        "job.html",
        job=job,
        current=current,
        uncertain=uncertain,
        can_assist=can_assist,
        ready=bool(profile and profile.reviewed),
        match=json.loads(repos.value(f"match:{pid}", "{}")),
        history=service.history(current.id) if current else [],
        **fields,
    )


@app.post("/prepare/{pid}")
def prepare(
    pid: str, csrf: str = Form(), slots_only: bool = Form(False), scope: Scope | None = Form(None)
):
    check(csrf)
    docs.prepare(pid, slots_only, scope)
    return go("/jobs/" + pid + "#review")


@app.post("/batch")
def batch(csrf: str = Form(), threshold: float = Form(), slots_only: bool = Form(False)):
    check(csrf)
    docs.batch(threshold, slots_only)
    return go("/#tracker")


BROWSER_ARTIFACTS = ("form-review.json", "dry-run.png", "pre-submit.png", "confirmation.png")


@app.get("/documents/{app_id}/{name}")
def file(app_id: int, name: str):
    row = reports.get(app_id)
    if (
        not row.folder
        or Path(name).name != name
        or (name not in json.loads(row.doc_hashes) and name not in BROWSER_ARTIFACTS)
    ):
        raise HTTPException(404)
    artifact = Path(row.folder) / name
    if not artifact.is_file() or artifact.is_symlink():
        raise HTTPException(404)
    return FileResponse(artifact)


@app.post("/approve/{app_id}")
def approve(app_id: int, csrf: str = Form(), version: str = Form(), proofread: bool = Form(False)):
    check(csrf)
    docs.approve(app_id, version, proofread)
    return go("/jobs/" + reports.get(app_id).posting_id)


@app.post("/track/{pid}")
def track(pid: str, csrf: str = Form(), state: ApplicationStatus = Form(), note: str = Form("")):
    check(csrf)
    job = repos.get_posting(pid)
    if not job or state in (ApplicationStatus.drafted, ApplicationStatus.approved):
        raise HTTPException(400)
    app_id = service.track(pid, job.company, job.title)
    if state == ApplicationStatus.submitted:
        reports.mark_applied(app_id, note or "Manual submission")
    else:
        service.set_status(app_id, state, note)
    return go("/jobs/" + pid + "#history")


@app.post("/followup/{app_id}")
def followup(app_id: int, csrf: str = Form()):
    check(csrf)
    service.mark_followup_done(app_id)
    return go("/#tracker")
