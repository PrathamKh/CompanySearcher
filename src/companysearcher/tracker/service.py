"""Application tracker: status history and follow-up reminders."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from companysearcher.config import get_settings
from companysearcher.domain import ApplicationStatus
from companysearcher.errors import CompanySearcherError
from companysearcher.storage.db import (
    ApplicationEventRow,
    ApplicationRow,
    select,
    session_scope,
    utcnow,
)

_TERMINAL = {
    ApplicationStatus.rejected,
    ApplicationStatus.withdrawn,
    ApplicationStatus.ghosted,
    ApplicationStatus.closed_posting,
    ApplicationStatus.offer,
}
_FOLLOWUP_OPEN = {ApplicationStatus.submitted, ApplicationStatus.acknowledged}


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        from datetime import UTC

        return dt.replace(tzinfo=UTC)
    return dt


def track(
    posting_id: str,
    company: str,
    title: str,
    status: ApplicationStatus = ApplicationStatus.discovered,
) -> int:
    """Create the application if missing and return its id."""
    with session_scope() as s:
        row = s.exec(select(ApplicationRow).where(ApplicationRow.posting_id == posting_id)).first()
        if row is None:
            row = ApplicationRow(
                posting_id=posting_id, company=company, title=title, status=status.value
            )
            s.add(row)
            s.flush()
            s.add(ApplicationEventRow(application_id=row.id, status=status.value, note="created"))
        return row.id


def set_status(
    application_id: int,
    status: ApplicationStatus,
    note: str = "",
    now: datetime | None = None,
) -> None:
    now = now or utcnow()
    settings = get_settings()
    with session_scope() as s:
        row = s.get(ApplicationRow, application_id)
        if row is None:
            raise CompanySearcherError("Unknown application.")
        if status == ApplicationStatus.submitted and row.submitted_at:
            raise CompanySearcherError("Already recorded as submitted.")
        if row.submitted_at and status in {
            ApplicationStatus.discovered,
            ApplicationStatus.shortlisted,
            ApplicationStatus.drafted,
            ApplicationStatus.approved,
            ApplicationStatus.closed_posting,
        }:
            raise CompanySearcherError(
                "Cannot replace submitted materials or reset this application."
            )
        row.status = status.value
        row.updated_at = now
        if note:
            row.notes = (row.notes + "\n" + note).strip()
        if status == ApplicationStatus.submitted:
            row.submitted_at = now
            if settings.max_followups:
                row.next_followup_at = now + timedelta(days=settings.followup_days)
        elif status in _TERMINAL or status == ApplicationStatus.interview:
            row.next_followup_at = None
        s.add(
            ApplicationEventRow(
                application_id=application_id, at=now, status=status.value, note=note
            )
        )


def record_documents(application_id: int, folder: str, hashes: dict[str, str]) -> None:
    with session_scope() as s:
        row = s.get(ApplicationRow, application_id)
        if row:
            row.folder = folder
            row.doc_hashes = json.dumps(hashes)


def audit(application_id: int, note: str) -> None:
    with session_scope() as s:
        row = s.get(ApplicationRow, application_id)
        if not row:
            raise CompanySearcherError("Unknown application.")
        s.add(ApplicationEventRow(application_id=application_id, status=row.status, note=note))


def list_applications(status: ApplicationStatus | None = None) -> list[ApplicationRow]:
    with session_scope() as s:
        stmt = select(ApplicationRow)
        if status:
            stmt = stmt.where(ApplicationRow.status == status.value)
        rows = s.exec(stmt).all()
        for r in rows:
            s.expunge(r)
        return rows


def history(application_id: int) -> list[ApplicationEventRow]:
    with session_scope() as s:
        rows = s.exec(
            select(ApplicationEventRow)
            .where(ApplicationEventRow.application_id == application_id)
            .order_by(ApplicationEventRow.id)
        ).all()
        for r in rows:
            s.expunge(r)
        return rows


def due_followups(now: datetime | None = None) -> list[ApplicationRow]:
    now = now or utcnow()
    settings = get_settings()
    out = []
    for row in list_applications():
        if ApplicationStatus(row.status) not in _FOLLOWUP_OPEN:
            continue
        due = _aware(row.next_followup_at)
        if due and due <= now and row.followups_sent < settings.max_followups:
            out.append(row)
    return out


def mark_followup_done(application_id: int, now: datetime | None = None) -> None:
    now = now or utcnow()
    settings = get_settings()
    with session_scope() as s:
        row = s.get(ApplicationRow, application_id)
        if row is None:
            raise CompanySearcherError("Unknown application.")
        due = _aware(row.next_followup_at)
        if (
            row.status not in _FOLLOWUP_OPEN
            or not due
            or due > now
            or row.followups_sent >= settings.max_followups
        ):
            raise CompanySearcherError("There is no pending follow-up.")
        row.followups_sent += 1
        row.updated_at = now
        row.next_followup_at = (
            now + timedelta(days=settings.followup_days)
            if row.followups_sent < settings.max_followups
            else None
        )
        s.add(
            ApplicationEventRow(
                application_id=application_id,
                at=now,
                status=row.status,
                note=f"follow-up {row.followups_sent} done",
            )
        )


def mark_ghosted_if_stale(now: datetime | None = None, extra_days: int = 14) -> list[int]:
    """Applications whose follow-ups are exhausted and still silent become ghosted."""
    now = now or utcnow()
    settings = get_settings()
    ids = []
    for row in list_applications():
        if ApplicationStatus(row.status) not in _FOLLOWUP_OPEN:
            continue
        last = _aware(row.updated_at)
        if (
            row.followups_sent >= settings.max_followups
            and last
            and (now - last) > timedelta(days=extra_days)
        ):
            set_status(row.id, ApplicationStatus.ghosted, "no reply after follow-ups", now)
            ids.append(row.id)
    return ids


def funnel() -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in list_applications():
        counts[row.status] = counts.get(row.status, 0) + 1
    return counts
