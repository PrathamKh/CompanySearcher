"""Interactive, single-form ATS assistant. Never invoked by the scheduler."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page, Route, sync_playwright

from companysearcher.apply.fields import Control, Slot, plan
from companysearcher.config import browser_options
from companysearcher.connectors import policy
from companysearcher.connectors.feeds import parse_spec, safe_url
from companysearcher.domain import JobPosting, Profile, SourceAccessMode
from companysearcher.errors import CompanySearcherError, SourceBlockedError
from companysearcher.interfaces import LLMClient
from companysearcher.profile.ingest import validate

_HOSTS = {
    "greenhouse": {
        "boards.greenhouse.io",
        "job-boards.greenhouse.io",
        "job-boards.eu.greenhouse.io",
        "boards.eu.greenhouse.io",
    },
    "lever": {"jobs.lever.co"},
    "lever-eu": {"jobs.eu.lever.co"},
    "smartrecruiters": {"jobs.smartrecruiters.com", "careers.smartrecruiters.com"},
    "ashby": {"jobs.ashbyhq.com"},
}
_SUCCESS = re.compile(
    r"\b(?:thank you for (?:applying|your application)|application (?:has been |was )?"
    r"(?:received|submitted|sent)|we (?:have )?received your application|"
    r"vielen dank für ihre bewerbung|bewerbung (?:erfolgreich )?(?:versendet|eingegangen)|"
    r"merci pour votre candidature|candidature (?:a été )?(?:envoyée|reçue)|"
    r"bedankt voor (?:je|uw) sollicitatie)\b",
    re.I,
)
_FAILED = re.compile(
    r"\b(?:error|failed|failure|unsuccessful|incomplete|not (?:been )?(?:received|sent|"
    r"submitted)|could not|unable to|already applied|duplicate|try again|fehler|"
    r"fehlgeschlagen|nicht erfolgreich|erreur|échec|mislukt|fout)\b",
    re.I,
)
_BLOCK = re.compile(
    r"verify (?:that )?you are human|sign in to (?:apply|continue)|captcha|access denied|"
    r"\b(?:2fa|mfa|two.step verification|authentication required|login required)\b|"
    r"two.factor authentication|one.time (?:code|password)|anmelden, um|"
    r"connexion requise|log in to (?:apply|continue)",
    re.I,
)
_SUBMIT = re.compile(
    r"^(?:submit(?: my| your)?(?: application)?|send application|apply(?: now)?|"
    r"(?:jetzt )?bewerben|bewerbung (?:absenden|senden)|absenden|postuler|"
    r"envoyer(?: ma candidature)?|solliciteren|versturen|sollicitatie versturen)$",
    re.I,
)
_CONTROL = """el => ({
    label: (el.labels?.[0]?.innerText || el.getAttribute("aria-label") ||
        el.placeholder || el.name || el.id || el.getAttribute("data-automation-id") || "")
        .replace(/[\\x00-\\x1f\\x7f]/g," ").trim().slice(0,180),
    kind: el.type, name: el.name || el.id || "",
    required: el.required || el.getAttribute('aria-required') === "true" ||
              !!el.labels?.[0]?.innerText.includes('*'),
    accept: el.accept || "",
    populated: ['radio','checkbox'].includes(el.type) ? el.checked : Boolean(el.value)
})"""


class NeedsInput(CompanySearcherError):
    def __init__(self, questions: list[str]) -> None:
        self.questions = questions
        super().__init__("Manual input required: " + "; ".join(questions))


def target(job: JobPosting) -> str:
    """Bind the actual application URL to the API board, tenant and posting ID."""
    url = safe_url(job.url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (
        job.status != "open"
        or parts.scheme != "https"
        or parts.port not in (443, None)
        or job.access_mode in (None, SourceAccessMode.notify_only)
        or policy.access(job.source) != job.access_mode
    ):
        raise NeedsInput(["Source unavailable or manual-only. Open the posting yourself."])
    if job.source == "workday" and job.access_mode == SourceAccessMode.scrape_opt_in:
        policy.check_url("workday", url)
        if not re.fullmatch(r"[\w.-]+\.myworkdayjobs\.com", host) or "/job/" not in parts.path:
            raise NeedsInput(["Workday requires an employer-specific job page."])
        path = parts.path.rstrip("/")
        if not path.endswith("/apply"):
            path += "/apply"
    elif policy.provider(job.source) in _HOSTS:
        kind, slug = parse_spec(job.source)
        if job.access_mode != SourceAccessMode.api or host not in _HOSTS.get(kind, set()):
            raise NeedsInput(["This portal is not a supported public application host."])
        jid = job.source_job_id or ""
        if not slug or not re.fullmatch(r"[A-Za-z0-9_-]+", jid):
            raise NeedsInput(["Cannot verify the employer and posting ID."])
        prefix = f"/{slug}/"
        path = parts.path.rstrip("/")
        if kind == "greenhouse":
            valid = path == prefix + "jobs/" + jid
        elif kind == "smartrecruiters":
            valid = path == prefix + jid or (
                path.startswith(prefix + jid + "-") and "/" not in path[len(prefix) :]
            )
        else:
            suffix = "/application" if kind == "ashby" else "/apply"
            valid = path in (prefix + jid, prefix + jid + suffix)
            path = prefix + jid + suffix
        if not valid:
            raise NeedsInput(["The portal URL does not match the reviewed tenant or job ID."])
    else:
        raise NeedsInput(["This source requires a manual application."])
    if re.search(r"%2f|%5c|%2e|/\.\.?(/|$)", path, re.I):
        raise NeedsInput(["Ambiguous application path."])
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _check_action(url: str, action: str) -> None:
    page, post = urlsplit(url), urlsplit(action)
    path = page.path.removesuffix("/apply").removesuffix("/application")
    if (
        post[:2] != page[:2]
        or post.fragment
        or post.path.rstrip("/")
        not in {
            path,
            path + "/apply",
            path + "/application",
            path + "/submit",
            path + "/applications",
        }
    ):
        raise NeedsInput(["The submission destination does not match this posting."])


def _multipart(button: Locator, action: str, attachments: dict[str, Path]) -> tuple[str, bytes]:
    # Chromium omits file bytes from intercepted navigation requests. Preserve form
    # order and repeated keys, using only the reviewed paths, never a path from HTML.
    entries = button.evaluate("""button => Array.from(new FormData(button.form, button),
        ([key, value]) => [key, typeof value === 'string' ? value :
            {name: value.name, size: value.size}])""")
    remaining = attachments.copy()
    parts = []
    for key, value in entries:
        if isinstance(value, str):
            parts.append((key, (None, value)))
            continue
        if not value["name"] and value["size"] == 0:
            continue
        file = remaining.pop(key, None)
        if not file or value["name"] != file.name:
            raise NeedsInput(["Unexpected file field. Check the form manually."])
        data = file.read_bytes()
        if not data or value["size"] != len(data):
            raise NeedsInput([f"Could not verify attachment: {file.name}."])
        mime = (
            "application/pdf"
            if file.suffix == ".pdf"
            else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        parts.append((key, (file.name, data, mime)))
    if remaining:
        raise NeedsInput(["The portal omitted an attachment."])
    request = httpx.Request("POST", action, files=parts)
    return request.headers["content-type"], request.read()


@dataclass
class _Gate:
    """Allow one public document GET and, once reserved, exactly one form POST."""

    url: str
    action: str | None = None
    body: bytes | None = None
    content_type: str = ""
    opened: bool = False
    sent: bool = False
    status: int | None = None
    error: str | None = None

    def route(self, route: Route) -> None:
        req = route.request
        if not req.is_navigation_request() or req.frame.parent_frame is not None:
            route.abort()
            return
        if not self.opened and req.method == "GET" and req.url == self.url:
            self.opened = True
        elif self.body and not self.sent and req.method == "POST" and req.url == self.action:
            self.sent = True
        else:
            route.abort()
            return
        try:
            if self.sent:
                response = route.fetch(
                    post_data=self.body,
                    headers={
                        **req.headers,
                        "content-type": self.content_type,
                        "content-length": str(len(self.body)),
                    },
                    max_redirects=0,
                    timeout=20000,
                )
            else:
                response = route.fetch(max_redirects=0, timeout=20000)
            self.status = response.status
            if 300 <= response.status < 400:
                self.error = "Portal redirected. Check the application manually."
                route.fulfill(status=409, body="Redirect stopped")
                return
            route.fulfill(response=response)
        except PlaywrightError:
            self.error = "The portal did not return a usable response."
            route.abort()


def _check_page(page: Page, job: JobPosting, gate: _Gate) -> str:
    if gate.status in (401, 403, 429):
        raise SourceBlockedError(job.source, f"HTTP {gate.status}")
    if gate.error:
        raise NeedsInput([gate.error])
    if not gate.status or not 200 <= gate.status < 300:
        raise NeedsInput([f"Portal returned HTTP {gate.status}; verify manually."])
    text = page.locator("body").inner_text()
    if page.locator(
        'input[type=password],iframe[src*="captcha" i],[id*="captcha" i],'
        '[class*="captcha" i],input[autocomplete="one-time-code"],[data-sitekey]'
    ).count() or _BLOCK.search(text):
        raise SourceBlockedError(job.source, "Login, CAPTCHA or verification required")
    return text


def _inspect(page: Page) -> tuple[Locator, Locator, str, list[Locator], list[Control]]:
    forms = page.locator('form:has(input[type="file"])')
    if forms.count() != 1:
        raise NeedsInput(["Expected one application form with a document field."])
    form = forms.first
    buttons = form.locator("button:not([type]),button[type=submit],input[type=submit]")
    submitters = [
        el
        for el in buttons.all()
        if el.is_visible()
        and _SUBMIT.fullmatch(
            " ".join((el.inner_text() or el.get_attribute("value") or "").split())
        )
    ]
    if len(submitters) != 1:
        raise NeedsInput(["No unambiguous final submit button."])
    button = submitters[0]
    if any(
        button.get_attribute(attr) is not None
        for attr in (
            "formaction",
            "formtarget",
            "formmethod",
            "formenctype",
            "formnovalidate",
            "form",
        )
    ):
        raise NeedsInput(["Nonstandard submit override; complete the form manually."])
    if (
        (form.get_attribute("method") or "").lower() != "post"
        or (form.get_attribute("enctype") or "").lower() != "multipart/form-data"
        or (form.get_attribute("target") or "_self") != "_self"
    ):
        raise NeedsInput(["This portal requires a custom or multi-step application."])
    action = safe_url(urljoin(page.url, form.get_attribute("action") or page.url))
    _check_action(page.url, action)
    if page.locator("base,[form]").count():
        raise NeedsInput(["The application would leave the reviewed form or host."])
    fields = []
    controls = []
    for el in form.locator("input,textarea,select").all():
        if not el.is_enabled():
            continue
        kind = el.evaluate("el=>el.type")
        if kind in ("hidden", "submit", "button", "reset"):
            continue
        if not el.is_visible() and kind != "file":
            raise NeedsInput(["A form field is hidden."])
        item = Control.model_validate(el.evaluate(_CONTROL))
        if not el.get_attribute("name") or el.get_attribute("readonly") is not None:
            raise NeedsInput([f"Cannot safely fill {item.label or 'unnamed field'}."])
        fields.append(el)
        controls.append(item)
    return form, button, action, fields, controls


def _process(
    page: Page,
    job: JobPosting,
    profile: Profile,
    folder: Path,
    gate: _Gate,
    *,
    dry_run: bool,
    confirm: Callable[[str], bool],
    reserve: Callable[[], None],
    client: LLMClient | None,
) -> bool:
    page.set_default_timeout(10000)
    page.goto(gate.url, wait_until="domcontentloaded", timeout=30000)
    original = _check_page(page, job, gate)
    if _SUCCESS.search(original):
        raise NeedsInput(["This page already contains a receipt. Check before applying again."])
    form, button, action, fields, controls = _inspect(page)
    form.evaluate("el => el.inert = true")
    mapping = plan(controls, profile, client)
    (folder / "form-review.json").write_text(
        json.dumps(
            {
                "destination": urlsplit(action).hostname,
                "fields": [
                    {"label": t.label, "source": t.slot.value, "suggested": t.suggested}
                    for t in mapping.targets
                ],
                "needs_input": mapping.pending,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if mapping.pending:
        raise NeedsInput(mapping.pending)
    if action != page.url:
        policy.check_robots(job.source, action)
    summary = f"{job.company} | {job.title}\n{gate.url}\n{mapping.summary()}"
    if dry_run:
        page.screenshot(path=folder / "dry-run.png", full_page=True)
        return False
    if not confirm(f"{summary}\nVerify permission and mappings. Fill this form and attach files?"):
        return False
    form.evaluate("el => el.inert = false")
    attachments = {}
    for t in mapping.targets:
        el = fields[t.index]
        if t.slot in (Slot.resume, Slot.letter):
            key = controls[t.index].name
            if key in attachments:
                raise NeedsInput(["Two attachments share the same field name."])
            attachments[key] = folder / t.value
            el.set_input_files(folder / t.value)
        else:
            el.fill(t.value)
            if el.input_value() != t.value:
                raise NeedsInput([f"Portal altered {t.label}."])
    if not form.evaluate("el=>el.checkValidity()") or not button.is_enabled():
        raise NeedsInput(["The portal requires additional input or rejected a field."])
    form.evaluate("el => el.inert = true")
    preview = folder / "pre-submit.png"
    page.screenshot(path=preview, full_page=True)
    destination = action.partition("?")[0]
    if not confirm(f"{summary}\nReview {preview}.\nSubmit this application to {destination} now?"):
        return False
    _check_page(page, job, gate)
    if page.url != gate.url or form.evaluate("el=>el.action") != action:
        raise NeedsInput(["The destination changed after review."])
    content_type, body = _multipart(button, action, attachments)
    form.evaluate("el => el.inert = false")
    button.click(trial=True)
    reserve()
    gate.action = action
    gate.body = body
    gate.content_type = content_type
    with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
        button.click(timeout=30000)
    receipt = _check_page(page, job, gate)
    if (
        not gate.sent
        or not _SUCCESS.search(receipt)
        or _FAILED.search(receipt)
        or page.locator("form input[type=file]").count()
    ):
        raise NeedsInput(
            ["Submission not confirmed. Check the portal before taking further action."]
        )
    page.screenshot(path=folder / "confirmation.png", full_page=True)
    return True


def assist(
    job: JobPosting,
    profile: Profile,
    folder: Path,
    *,
    dry_run: bool = True,
    confirm: Callable[[str], bool],
    reserve: Callable[[], None],
    client: LLMClient | None = None,
) -> bool:
    validate(profile)
    gate = _Gate(target(job))
    try:
        policy.check_robots(job.source, gate.url)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**{"headless": dry_run, **browser_options()})
            try:
                context = browser.new_context(
                    java_script_enabled=False, service_workers="block", accept_downloads=False
                )
                context.route("**/*", gate.route)
                return _process(
                    context.new_page(),
                    job,
                    profile,
                    folder,
                    gate,
                    dry_run=dry_run,
                    confirm=confirm,
                    reserve=reserve,
                    client=client,
                )
            finally:
                browser.close()
    except (PlaywrightError, httpx.HTTPError) as exc:
        detail = (
            "Check the portal manually; submission is uncertain."
            if gate.sent
            else "Browser or robots check failed. Check the browser installation and portal."
        )
        raise CompanySearcherError(detail) from exc
