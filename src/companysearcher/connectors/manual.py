"""Manual listings never trigger an HTTP fetch."""

import csv
from collections.abc import Iterator
from pathlib import Path

from companysearcher.domain import JobPosting


def import_csv(file: Path, language: str, country: str) -> Iterator[JobPosting]:
    from companysearcher.pipeline.scan import paste

    with file.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        required = {"job_url", "title", "company", "description"}
        if not required.issubset(rows.fieldnames or []):
            raise ValueError(f"Missing required JobSpy CSV columns: {sorted(required)}")
        for row in rows:
            if not all(row.get(key) for key in required):
                raise ValueError(f"Incomplete job at CSV line {rows.line_num}.")
            yield paste(
                row["job_url"],
                row["title"],
                row["company"],
                row.get("location") or "",
                row["description"],
                country,
                language,
            )
