"""Logging to a rotating file and the rich console."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from rich.logging import RichHandler

from companysearcher.config import logs_dir


def setup_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if getattr(root, "_cs_configured", False):
        return
    root.setLevel(level)
    for name in ("httpx", "httpcore", "apscheduler"):
        logging.getLogger(name).setLevel(logging.WARNING)
    file_handler = RotatingFileHandler(
        logs_dir() / "companysearcher.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(file_handler)
    root.addHandler(RichHandler(rich_tracebacks=True, show_path=False))
    root._cs_configured = True  # type: ignore[attr-defined]
