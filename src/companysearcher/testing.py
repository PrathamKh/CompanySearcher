"""Test doubles shared by all test suites."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from companysearcher.domain import LLMTask, Notification
from companysearcher.interfaces import LLMStatus

Response = str | BaseModel | Callable[[LLMTask, str, str], str | BaseModel]


class FakeLLM:
    can_embed = True

    def __init__(self, responses: dict[LLMTask, list[Response]] | None = None) -> None:
        self.responses: dict[LLMTask, list[Response]] = {
            k: list(v) for k, v in (responses or {}).items()
        }
        self.default: Response = ""
        self.calls: list[dict[str, Any]] = []
        self.dim = 16

    def queue(self, task: LLMTask, *responses: Response) -> None:
        self.responses.setdefault(task, []).extend(responses)

    def complete(
        self,
        task: LLMTask,
        system: str,
        user: str,
        *,
        schema: type[BaseModel] | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> str | BaseModel:
        self.calls.append({"task": task, "system": system, "user": user, "schema": schema})
        queue = self.responses.get(task)
        resp: Response = queue.pop(0) if queue else self.default
        if callable(resp):
            resp = resp(task, system, user)
        if schema is not None and isinstance(resp, str):
            return schema.model_validate_json(resp)
        return resp

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            digest = hashlib.sha256(t.casefold().encode("utf-8")).digest()
            out.append([(b - 128) / 128 for b in digest[: self.dim]])
        return out

    def healthcheck(self) -> LLMStatus:
        return LLMStatus(ok=True, runtime="fake", models=["fake"], message="fake")


class InMemoryNotifier:
    name = "memory"

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    def send(self, notification: Notification) -> None:
        self.sent.append(notification)
