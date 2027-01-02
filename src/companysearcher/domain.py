"""Shared data contract. Later modules may add fields but should not rename or remove them."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class SourceAccessMode(StrEnum):
    api = "api"
    scrape_opt_in = "scrape_opt_in"
    notify_only = "notify_only"


class RemoteMode(StrEnum):
    onsite = "onsite"
    hybrid = "hybrid"
    remote = "remote"
    unknown = "unknown"


class PostingStatus(StrEnum):
    open = "open"
    closed = "closed"
    unknown = "unknown"


class ApplicationStatus(StrEnum):
    discovered = "discovered"
    shortlisted = "shortlisted"
    drafted = "drafted"
    approved = "approved"
    submitted = "submitted"
    acknowledged = "acknowledged"
    interview = "interview"
    offer = "offer"
    rejected = "rejected"
    withdrawn = "withdrawn"
    ghosted = "ghosted"
    closed_posting = "closed_posting"


class LLMTask(StrEnum):
    extract = "extract"
    classify = "classify"
    draft = "draft"
    translate = "translate"
    proofread = "proofread"
    score = "score"
    embed = "embed"


class FactKind(StrEnum):
    employer = "employer"
    title = "title"
    date_range = "date_range"
    education = "education"
    skill = "skill"
    language = "language"
    certification = "certification"
    project = "project"
    achievement = "achievement"
    metric = "metric"
    contact = "contact"
    summary = "summary"
    other = "other"


class Severity(StrEnum):
    info = "info"
    warning = "warning"
    blocker = "blocker"


class CEFR(StrEnum):
    A1 = "A1"
    A2 = "A2"
    B1 = "B1"
    B2 = "B2"
    C1 = "C1"
    C2 = "C2"
    native = "native"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _norm(text: str | None) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", text).strip()


def make_posting_id(company: str, title: str, location: str | None) -> str:
    key = "|".join(_norm(p) for p in (company, title, location or ""))
    return "j-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def make_fact_id(kind: str, text: str) -> str:
    key = f"{kind}|{_norm(text)}"
    return "f-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


class AltListing(_Model):
    source: str
    url: str


class JobPosting(_Model):
    id: str
    source: str
    source_job_id: str | None = None
    url: str
    title: str
    company: str
    location: str | None = None
    country: str | None = None
    language: str | None = None
    description_text: str = ""
    employment_type: str | None = None
    remote: RemoteMode = RemoteMode.unknown
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    posted_at: datetime | None = None
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    reference_number: str | None = None
    contact_name: str | None = None
    contact_email: str | None = None
    requirements: list[str] = Field(default_factory=list)
    status: PostingStatus = PostingStatus.open
    also_listed: list[AltListing] = Field(default_factory=list)
    access_mode: SourceAccessMode | None = None
    raw_hash: str | None = None

    @property
    def needs_description(self) -> bool:
        return (
            self.access_mode == SourceAccessMode.notify_only and not self.description_text.strip()
        )

    @classmethod
    def create(cls, *, source: str, url: str, title: str, company: str, **kw: Any) -> JobPosting:
        pid = kw.pop("id", None) or make_posting_id(company, title, kw.get("location"))
        return cls(id=pid, source=source, url=url, title=title, company=company, **kw)


class SearchQuery(_Model):
    keywords: list[str] = Field(default_factory=list)
    titles: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    remote: RemoteMode | None = None
    max_age_days: int | None = None
    sources: list[str] = Field(default_factory=list)
    limit: int = Field(default=50, ge=1, le=500)
    threshold: float | None = Field(default=None, ge=0, le=1)
    auto_prepare: bool = False
    use_model: bool = True


class Fact(_Model):
    id: str
    kind: FactKind
    text: str
    data: dict[str, Any] = Field(default_factory=dict)
    source_doc: str | None = None
    source_span: tuple[int, int] | None = None
    language: str | None = None
    verified: bool = False

    @classmethod
    def create(cls, kind: FactKind, text: str, **kw: Any) -> Fact:
        return cls(id=make_fact_id(kind.value, text), kind=kind, text=text, **kw)


class WorkEntry(_Model):
    employer: str
    title: str
    start: str | None = None
    end: str | None = None
    location: str | None = None
    bullets: list[str] = Field(default_factory=list)
    fact_ids: list[str] = Field(default_factory=list)


class EducationEntry(_Model):
    institution: str
    degree: str | None = None
    field: str | None = None
    start: str | None = None
    end: str | None = None
    fact_ids: list[str] = Field(default_factory=list)


class LanguageSkill(_Model):
    language: str
    level: CEFR
    fact_ids: list[str] = Field(default_factory=list)


class Certification(_Model):
    name: str
    issuer: str | None = None
    date: str | None = None
    fact_ids: list[str] = Field(default_factory=list)


class Project(_Model):
    name: str
    description: str | None = None
    fact_ids: list[str] = Field(default_factory=list)


class Identity(_Model):
    name: str
    email: str | None = None
    phone: str | None = None
    address: str | None = None
    city: str | None = None
    country: str | None = None
    links: list[str] = Field(default_factory=list)
    date_of_birth: date | None = None
    photo_path: str | None = None


_NUM_RE = re.compile(r"\d[\d.,%]*")


class Profile(_Model):
    identity: Identity
    summary: str | None = None
    work_history: list[WorkEntry] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    languages: list[LanguageSkill] = Field(default_factory=list)
    certifications: list[Certification] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    facts: list[Fact] = Field(default_factory=list)
    style_profile: dict[str, Any] = Field(default_factory=dict)
    documents: dict[str, str] = Field(default_factory=dict)
    reviewed: bool = False

    def fact_index(self) -> dict[str, Fact]:
        return {f.id: f for f in self.facts}

    def all_entity_strings(self) -> set[str]:
        out: set[str] = set()
        for w in self.work_history:
            out |= {w.employer, w.title, w.start or "", w.end or ""}
            for b in w.bullets:
                out |= set(_NUM_RE.findall(b))
        for e in self.education:
            out |= {e.institution, e.degree or "", e.field or "", e.start or "", e.end or ""}
        out |= set(self.skills)
        out |= {c.name for c in self.certifications} | {c.issuer or "" for c in self.certifications}
        out |= {p.name for p in self.projects}
        out |= {s.language for s in self.languages}
        for f in self.facts:
            if f.kind in (
                FactKind.employer,
                FactKind.title,
                FactKind.date_range,
                FactKind.education,
                FactKind.certification,
                FactKind.skill,
            ):
                out.add(f.text)
            out |= set(_NUM_RE.findall(f.text))
        return {_norm(s) for s in out if s}


class Preferences(_Model):
    titles: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)
    remote: RemoteMode | None = None
    min_salary: float | None = None
    languages: list[str] = Field(default_factory=list)
    work_authorization: dict[str, bool] = Field(default_factory=dict)
    blocklist_companies: list[str] = Field(default_factory=list)
    blocklist_keywords: list[str] = Field(default_factory=list)


class MatchResult(_Model):
    job_id: str
    score: float = Field(ge=0, le=1)
    explanation: str = ""
    skill_coverage: float = Field(default=0.0, ge=0, le=1)
    gaps: list[str] = Field(default_factory=list)
    hard_filter_reasons: list[str] = Field(default_factory=list)


class Notification(_Model):
    kind: Literal[
        "new_jobs",
        "notify_only_job",
        "followup_due",
        "source_downgraded",
        "model_missing",
        "run_failed",
        "info",
    ]
    title: str
    body: str = ""
    url: str | None = None
    severity: Severity = Severity.info
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class QAIssue(_Model):
    code: str
    message: str
    severity: Severity = Severity.warning
    location: str | None = None


class QAReport(_Model):
    issues: list[QAIssue] = Field(default_factory=list)

    @property
    def blockers(self) -> list[QAIssue]:
        return [i for i in self.issues if i.severity == Severity.blocker]

    @property
    def passed(self) -> bool:
        return not self.blockers
