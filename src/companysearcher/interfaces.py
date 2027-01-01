"""Protocols that module boundaries depend on."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from companysearcher.domain import (
    JobPosting,
    LLMTask,
    Notification,
    SearchQuery,
    SourceAccessMode,
)


class LLMStatus(BaseModel):
    ok: bool
    runtime: str | None = None
    base_url: str | None = None
    models: list[str] = []
    message: str = ""


@runtime_checkable
class LLMClient(Protocol):
    def complete(
        self,
        task: LLMTask,
        system: str,
        user: str,
        *,
        schema: type[BaseModel] | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> str | BaseModel: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...

    def healthcheck(self) -> LLMStatus: ...


@runtime_checkable
class JobSource(Protocol):
    name: str
    default_access_mode: SourceAccessMode

    def search(self, query: SearchQuery) -> Iterable[JobPosting]: ...

    def fetch(self, url: str) -> JobPosting | None: ...

    def is_open(self, posting: JobPosting) -> bool | None: ...


@runtime_checkable
class Notifier(Protocol):
    name: str

    def send(self, notification: Notification) -> None: ...
