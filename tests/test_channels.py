from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from companysearcher.domain import Notification, SearchQuery
from companysearcher.notify import channels
from companysearcher.scheduler import service as timer
from companysearcher.storage import repos
from companysearcher.storage.db import SavedSearchRow, select, session_scope
from companysearcher.storage.secrets import get_secret, set_secret


def test_digest_keyring_and_openclaw(monkeypatch):
    for key, value in {
        "SMTP_HOST": "example.org",
        "SMTP_FROM": "me@example.org",
        "SMTP_USER": "me",
        "SMTP_TO": "me@example.org",
        "TOAST": "false",
        "OPENCLAW_TARGET": "channel",
        "OPENCLAW_CHANNEL": "test",
    }.items():
        monkeypatch.setenv(f"COMPANYSEARCHER_{key}", value)
    saved = {}
    monkeypatch.setattr("keyring.set_password", lambda service, k, v: saved.update({k: v}))
    monkeypatch.setattr("keyring.get_password", lambda service, k: saved.get(k))
    set_secret("smtp_password", "test-only")
    assert get_secret("smtp_password") == "test-only"
    smtp, chat = MagicMock(), MagicMock()
    monkeypatch.setattr(channels.smtplib, "SMTP", smtp)
    monkeypatch.setattr(channels.shutil, "which", lambda _: "openclaw")
    monkeypatch.setattr(channels.subprocess, "run", chat)
    channels.send(Notification(kind="new_jobs", title="Employer", body="New posting"))
    assert len(repos.list_inbox()) == 1
    assert chat.call_count == 1 and "Employer" not in str(chat.call_args)
    channels.digest()
    channels.digest()
    server = smtp.return_value.__enter__.return_value
    assert server.starttls.call_count == 1 and server.login.call_count == 1
    assert server.send_message.call_count == 1
    assert "Employer" in server.send_message.call_args.args[0].get_content()


def test_catchup_only_due(monkeypatch):
    repos.save_search("older", SearchQuery(), "0 8 * * *")
    repos.save_search("newer", SearchQuery(), "0 8 * * *")
    now = datetime(2027, 3, 1, 12, tzinfo=UTC)
    with session_scope() as s:
        for row in s.exec(select(SavedSearchRow)):
            row.last_run = now - timedelta(hours=24 if row.name == "older" else 1)
    monkeypatch.setattr(timer, "utcnow", lambda: now)
    monkeypatch.setattr(timer, "get_localzone", lambda: UTC)
    names = []
    monkeypatch.setattr(timer, "execute", names.append)
    timer.catch_up()
    assert names == ["older"]
