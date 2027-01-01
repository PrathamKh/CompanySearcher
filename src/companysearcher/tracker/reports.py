import csv
import io
import json
from html import escape
from pathlib import Path

from companysearcher.domain import ApplicationStatus, JobPosting
from companysearcher.errors import CompanySearcherError
from companysearcher.storage import repos
from companysearcher.storage.db import ApplicationRow, session_scope
from companysearcher.tracker.service import due_followups, funnel, list_applications, set_status


def get(app_id: int) -> ApplicationRow:
    with session_scope() as s:
        app = s.get(ApplicationRow, app_id)
        if not app:
            raise CompanySearcherError("Unknown application")
        return app


def mark_applied(app_id: int, note: str = "Marked applied manually") -> None:
    app = get(app_id)
    if app.submitted_at:
        raise CompanySearcherError("Already recorded as submitted.")
    job = repos.get_posting(app.posting_id)
    if not job or job.status != "open":
        raise CompanySearcherError("This posting is not open.")
    repos.put(f"submitted:{app.id}", job.model_dump_json())
    set_status(app_id, ApplicationStatus.submitted, note)


def followup(app: ApplicationRow) -> str:
    snapshot = repos.value(f"submitted:{app.id}")
    lang = JobPosting.model_validate_json(snapshot).language if snapshot else "en"
    templates = {
        "en": "Hello,\n\nCould you please share an update on my application "
        "for {role} at {company}?\n\nThank you.",
        "fr": "Bonjour,\n\nPourriez-vous me donner des nouvelles de ma candidature "
        "au poste de {role} chez {company} ?\n\nMerci.",
        "de": "Guten Tag,\n\nkönnten Sie mir bitte den Stand meiner Bewerbung "
        "für die Stelle „{role}“ bei {company} mitteilen?\n\nVielen Dank.",
        "nl": "Goedendag,\n\nKunt u mij informeren over mijn sollicitatie voor "
        "{role} bij {company}?\n\nHartelijk dank.",
    }
    return templates.get(lang, templates["en"]).format(role=app.title, company=app.company)


def export(path: Path) -> None:
    due = {a.id for a in due_followups()}
    table = [["ID", "Company", "Role", "Status", "Submitted UTC", "Follow-ups", "Overdue", "Notes"]]
    for a in list_applications():
        table.append(
            [
                str(a.id),
                a.company,
                a.title,
                a.status,
                str(a.submitted_at or ""),
                str(a.followups_sent),
                str(a.id in due),
                a.notes,
            ]
        )
    if path.suffix.lower() == ".csv":
        buf = io.StringIO(newline="")
        writer = csv.writer(buf)
        for row in table:
            writer.writerow(
                ["'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s for s in row]
            )
        path.write_text(buf.getvalue(), encoding="utf-8-sig", newline="")
    elif path.suffix.lower() == ".html":
        body = "".join(
            "<tr>" + "".join(f"<td>{escape(f)}</td>" for f in row) + "</tr>" for row in table
        )
        path.write_text(
            '<meta charset="utf-8"><h1>Applications</h1><p>'
            + escape(json.dumps(funnel()))
            + f"</p><table>{body}</table>",
            encoding="utf-8",
        )
    else:
        raise CompanySearcherError("Choose .csv or .html")
