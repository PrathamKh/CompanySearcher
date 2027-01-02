"""Repository helpers over the SQLModel tables."""

from __future__ import annotations

from datetime import datetime

from apscheduler.triggers.cron import CronTrigger

from companysearcher.domain import (
    AltListing,
    JobPosting,
    Notification,
    PostingStatus,
    Preferences,
    Profile,
    SearchQuery,
    SourceAccessMode,
)
from companysearcher.storage.db import (
    InboxRow,
    LocalValue,
    PostingRow,
    ProfileRow,
    SavedSearchRow,
    SourceStateRow,
    select,
    session_scope,
    utcnow,
)


def value(key: str, default: str = "") -> str:
    with session_scope() as s:
        row = s.get(LocalValue, key)
        return row.value if row else default


def put(key: str, text: str) -> None:
    with session_scope() as s:
        s.merge(LocalValue(key=key, value=text))


def preferences() -> Preferences:
    return Preferences.model_validate_json(value("preferences", "{}"))


def save_profile(profile: Profile) -> None:
    with session_scope() as s:
        row = s.exec(select(ProfileRow)).first()
        if row is None:
            s.add(ProfileRow(payload=profile.model_dump_json()))
        else:
            row.payload = profile.model_dump_json()
            row.updated_at = utcnow()


def load_profile() -> Profile | None:
    with session_scope() as s:
        row = s.exec(select(ProfileRow)).first()
        return Profile.model_validate_json(row.payload) if row else None


def primary_posting(previous: JobPosting, posting: JobPosting) -> JobPosting:
    if previous.status != PostingStatus.open:
        return posting
    if posting.access_mode == SourceAccessMode.notify_only:
        if previous.access_mode != SourceAccessMode.notify_only or posting.needs_description:
            return previous
        if previous.needs_description:
            return posting
    if previous.source == posting.source or (
        posting.access_mode == SourceAccessMode.api and previous.access_mode != SourceAccessMode.api
    ):
        return posting
    return previous


def upsert_posting(posting: JobPosting, score: float | None = None) -> bool:
    """Store a posting. Returns True when it was not seen before."""
    with session_scope() as s:
        row = s.get(PostingRow, posting.id)
        if row is None:
            s.add(
                PostingRow(
                    id=posting.id,
                    source=posting.source,
                    status=posting.status.value,
                    score=score,
                    payload=posting.model_dump_json(),
                )
            )
            return True
        previous = JobPosting.model_validate_json(row.payload)
        main = primary_posting(previous, posting)
        other = previous if main is posting else posting
        links = [*previous.also_listed, *posting.also_listed]
        if main.source != other.source or (
            other.access_mode == SourceAccessMode.notify_only and other.url != main.url
        ):
            links.append(AltListing(source=other.source, url=other.url))
        main = main.model_copy(
            update={"also_listed": list({a.url: a for a in links if a.url != main.url}.values())}
        )
        if previous.status == PostingStatus.closed and main.status == PostingStatus.open:
            row.notified = False
        row.payload, row.status, row.source = main.model_dump_json(), main.status.value, main.source
        row.last_seen = utcnow()
        if score is not None:
            row.score = score
        return False


def get_posting(posting_id: str) -> JobPosting | None:
    with session_scope() as s:
        row = s.get(PostingRow, posting_id)
        return JobPosting.model_validate_json(row.payload) if row else None


def list_postings(status: PostingStatus | None = None) -> list[JobPosting]:
    with session_scope() as s:
        stmt = select(PostingRow)
        if status:
            stmt = stmt.where(PostingRow.status == status.value)
        return [JobPosting.model_validate_json(r.payload) for r in s.exec(stmt)]


def mark_closed(posting_id: str) -> None:
    with session_scope() as s:
        row = s.get(PostingRow, posting_id)
        if row:
            p = JobPosting.model_validate_json(row.payload)
            p.status = PostingStatus.closed
            row.status = "closed"
            row.payload = p.model_dump_json()


def mark_notified(posting_id: str) -> None:
    with session_scope() as s:
        row = s.get(PostingRow, posting_id)
        if row:
            row.notified = True


def save_search(name: str, query: SearchQuery, cron: str = "0 8 * * *") -> None:
    CronTrigger.from_crontab(cron)
    if not name.strip():
        raise ValueError("Specify a search name")
    with session_scope() as s:
        row = s.exec(select(SavedSearchRow).where(SavedSearchRow.name == name)).first()
        if row is None:
            s.add(SavedSearchRow(name=name, cron=cron, payload=query.model_dump_json()))
        else:
            row.cron, row.payload, row.enabled = cron, query.model_dump_json(), True


def list_searches() -> list[tuple[str, str, SearchQuery]]:
    with session_scope() as s:
        rows = s.exec(select(SavedSearchRow).where(SavedSearchRow.enabled)).all()
        return [(r.name, r.cron, SearchQuery.model_validate_json(r.payload)) for r in rows]


def get_source_state(source: str) -> SourceStateRow | None:
    with session_scope() as s:
        row = s.get(SourceStateRow, source)
        if row:
            s.expunge(row)
        return row


def set_source_state(
    source: str,
    mode: SourceAccessMode,
    cooldown_until: datetime | None = None,
    reason: str | None = None,
) -> None:
    with session_scope() as s:
        row = s.get(SourceStateRow, source)
        if row is None:
            s.add(
                SourceStateRow(
                    source=source,
                    access_mode=mode.value,
                    cooldown_until=cooldown_until,
                    reason=reason,
                )
            )
        else:
            row.access_mode = mode.value
            row.cooldown_until = cooldown_until
            row.reason = reason
            row.updated_at = utcnow()


def add_inbox(notification: Notification) -> None:
    with session_scope() as s:
        s.add(InboxRow(payload=notification.model_dump_json()))


def list_inbox(unread_only: bool = False) -> list[Notification]:
    with session_scope() as s:
        stmt = select(InboxRow)
        if unread_only:
            stmt = stmt.where(~InboxRow.read)
        return [Notification.model_validate_json(r.payload) for r in s.exec(stmt)]
