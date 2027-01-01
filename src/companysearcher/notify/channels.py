import logging
import shutil
import smtplib
import ssl
import subprocess
import sys
from datetime import date
from email.message import EmailMessage

from companysearcher.config import get_settings
from companysearcher.domain import Notification
from companysearcher.errors import CompanySearcherError
from companysearcher.storage import repos
from companysearcher.storage.db import InboxRow, select, session_scope
from companysearcher.storage.secrets import get_secret
from companysearcher.tracker.service import due_followups, mark_ghosted_if_stale


def failure(channel: str, exc: Exception) -> None:
    text = (
        f"{channel} failed: {exc if isinstance(exc, CompanySearcherError) else type(exc).__name__}"
    )
    logging.error(text)
    repos.add_inbox(Notification(kind="run_failed", title=text))


def send(alert: Notification) -> None:
    repos.add_inbox(alert)
    cfg = get_settings()
    link = f"http://127.0.0.1:{cfg.port}/"
    if pid := alert.payload.get("posting_id"):
        link += f"jobs/{pid}"
    if cfg.toast and sys.platform == "win32":
        try:
            from winotify import Notification as Toast

            toast = Toast(
                app_id="CompanySearcher",
                title=alert.kind.replace("_", " ").capitalize(),
                msg="Open the local inbox for details.",
                launch=link,
            )
            toast.show()
        except (OSError, ImportError, ValueError, subprocess.SubprocessError) as exc:
            failure("Windows toast", exc)
    if cfg.openclaw_target:
        try:
            exe = shutil.which("openclaw")
            if not exe or not cfg.openclaw_channel:
                raise CompanySearcherError(
                    "Install OpenClaw and set COMPANYSEARCHER_OPENCLAW_CHANNEL"
                )
            # Do not pass untrusted job text to a Windows command shim or a chat model.
            subprocess.run(
                [
                    exe,
                    "message",
                    "send",
                    "--channel",
                    cfg.openclaw_channel,
                    "--target",
                    cfg.openclaw_target,
                    "--message",
                    f"CompanySearcher: {alert.kind}. Review {link}",
                ],
                timeout=30,
                check=True,
                capture_output=True,
            )
        except (OSError, subprocess.SubprocessError, CompanySearcherError) as exc:
            failure("OpenClaw", exc)


def digest() -> None:
    cfg = get_settings()
    today = date.today().isoformat()
    if not cfg.smtp_host or repos.value("digest-day") == today:
        return
    with session_scope() as s:
        rows = s.exec(
            select(InboxRow)
            .where(InboxRow.id > int(repos.value("digest-id", "0")))
            .order_by(InboxRow.id)
        ).all()
    if not rows:
        return
    notes = [Notification.model_validate_json(row.payload) for row in rows]
    try:
        if not cfg.smtp_from or not cfg.smtp_to:
            raise CompanySearcherError("Set COMPANYSEARCHER_SMTP_FROM and COMPANYSEARCHER_SMTP_TO.")
        message = EmailMessage()
        message["From"], message["To"] = cfg.smtp_from, cfg.smtp_to
        message["Subject"] = f"CompanySearcher | {today}"
        message.set_content("\n\n".join(f"{n.title}\n{n.body}\n{n.url or ''}" for n in notes))
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20) as server:
            server.starttls(context=ssl.create_default_context())
            if cfg.smtp_user:
                server.login(cfg.smtp_user, get_secret("smtp_password"))
            server.send_message(message)
    except (OSError, ValueError, CompanySearcherError) as exc:
        failure("SMTP", exc)
        return
    repos.put("digest-id", str(rows[-1].id))
    repos.put("digest-day", today)


def reminders() -> None:
    from companysearcher.tracker.reports import followup

    for app in due_followups():
        key = f"reminder:{app.id}:{app.followups_sent}"
        if not repos.value(key):
            send(
                Notification(
                    kind="followup_due",
                    title=f"Follow up: {app.company} — {app.title}",
                    body=followup(app),
                    payload={"posting_id": app.posting_id},
                )
            )
            repos.put(key, "sent")
    mark_ghosted_if_stale()
