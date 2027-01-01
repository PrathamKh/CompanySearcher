"""SQLite persistence (SQLModel). Rich domain objects are stored as JSON payloads."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import lru_cache

from sqlalchemy import Engine
from sqlmodel import Field, Session, SQLModel, create_engine, select

from companysearcher import config


def utcnow() -> datetime:
    return datetime.now(UTC)


class PostingRow(SQLModel, table=True):
    __tablename__ = "postings"
    id: str = Field(primary_key=True)
    source: str = Field(index=True)
    status: str = "open"
    first_seen: datetime = Field(default_factory=utcnow)
    last_seen: datetime = Field(default_factory=utcnow)
    score: float | None = None
    notified: bool = False
    payload: str


class ProfileRow(SQLModel, table=True):
    __tablename__ = "profiles"
    id: int | None = Field(default=None, primary_key=True)
    payload: str
    updated_at: datetime = Field(default_factory=utcnow)


class LocalValue(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: str


class DraftRow(SQLModel, table=True):
    folder: str = Field(primary_key=True)
    posting_id: str = Field(index=True)
    profile_hash: str
    hashes: str
    created_at: datetime = Field(default_factory=utcnow)


class SubmissionRow(SQLModel, table=True):
    posting_id: str = Field(primary_key=True)
    folder: str
    attempted_at: datetime = Field(default_factory=utcnow)


class SavedSearchRow(SQLModel, table=True):
    __tablename__ = "saved_searches"
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    cron: str = "0 8 * * *"
    enabled: bool = True
    payload: str
    last_run: datetime | None = None


class SourceStateRow(SQLModel, table=True):
    __tablename__ = "source_state"
    source: str = Field(primary_key=True)
    access_mode: str
    cooldown_until: datetime | None = None
    reason: str | None = None
    updated_at: datetime = Field(default_factory=utcnow)


class RunRow(SQLModel, table=True):
    __tablename__ = "runs"
    id: int | None = Field(default=None, primary_key=True)
    search_name: str = ""
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    found: int = 0
    new: int = 0
    errors: str = ""


class InboxRow(SQLModel, table=True):
    __tablename__ = "inbox"
    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)
    read: bool = False
    payload: str


class ApplicationRow(SQLModel, table=True):
    __tablename__ = "applications"
    id: int | None = Field(default=None, primary_key=True)
    posting_id: str = Field(index=True, unique=True)
    company: str = ""
    title: str = ""
    status: str = "discovered"
    submitted_at: datetime | None = None
    followups_sent: int = 0
    next_followup_at: datetime | None = None
    folder: str | None = None
    doc_hashes: str = "{}"
    notes: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ApplicationEventRow(SQLModel, table=True):
    __tablename__ = "application_events"
    id: int | None = Field(default=None, primary_key=True)
    application_id: int = Field(index=True)
    at: datetime = Field(default_factory=utcnow)
    status: str
    note: str = ""


@lru_cache
def _engine_for(path: str) -> Engine:
    engine = create_engine(
        f"sqlite:///{path}", connect_args={"check_same_thread": False, "timeout": 20}
    )
    SQLModel.metadata.create_all(engine)
    return engine


def get_engine() -> Engine:
    return _engine_for(str(config.db_path()))


@contextmanager
def session_scope() -> Iterator[Session]:
    with Session(get_engine(), expire_on_commit=False) as session:
        yield session
        session.commit()


__all__ = [
    "ApplicationEventRow",
    "ApplicationRow",
    "InboxRow",
    "PostingRow",
    "ProfileRow",
    "RunRow",
    "SavedSearchRow",
    "SourceStateRow",
    "get_engine",
    "select",
    "session_scope",
    "utcnow",
]
