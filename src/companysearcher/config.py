"""Runtime settings and data directory helpers."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from platformdirs import user_data_dir
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="COMPANYSEARCHER_", env_file=".env", extra="ignore"
    )

    llm_base_url: str | None = None
    llm_model: str | None = None
    embedding_model: str | None = None
    gguf_path: str | None = None
    browser_channel: Literal["msedge", "chrome", "chromium"] | None = None
    default_language: str = "en"
    scan_cron: str = "0 8 * * *"
    followup_days: int = Field(default=7, ge=1)
    max_followups: int = Field(default=2, ge=0, le=2)
    match_threshold: float = Field(default=0.6, ge=0, le=1)
    oneclick_scope: Literal["minimal", "standard", "extended"] = "standard"
    source_cooldown_days: int = Field(default=7, ge=1)
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_from: str | None = None
    smtp_to: str | None = None
    openclaw_target: str | None = None
    openclaw_channel: str | None = None
    toast: bool = True
    port: int = Field(default=8765, ge=1024, le=65535)
    languagetool_dir: Path | None = None
    home: Path | None = None


def browser_options() -> dict[str, str]:
    if channel := get_settings().browser_channel:
        return {"channel": channel}
    if os.name == "nt":
        for key, path, name in (
            ("ProgramFiles(x86)", r"Microsoft\Edge\Application\msedge.exe", "msedge"),
            ("ProgramFiles", r"Google\Chrome\Application\chrome.exe", "chrome"),
        ):
            if (Path(os.environ.get(key, "")) / path).is_file():
                return {"channel": name}
    return {}


@lru_cache
def get_settings() -> Settings:
    return Settings()


def _ensure(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def data_dir() -> Path:
    base = get_settings().home or Path(user_data_dir("CompanySearcher", appauthor=False))
    return _ensure(base.expanduser().resolve())


def alerts_dir() -> Path:
    return _ensure(data_dir() / "alerts")


def db_path() -> Path:
    return data_dir() / "companysearcher.db"


def applications_dir() -> Path:
    return _ensure(data_dir() / "applications")


def logs_dir() -> Path:
    return _ensure(data_dir() / "logs")
