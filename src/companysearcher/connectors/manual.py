"""Read user-owned exports and saved job alerts, without opening links or attachments."""

import csv
import io
import re
from collections.abc import Iterator
from email import policy as mail_policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from companysearcher.config import alerts_dir
from companysearcher.connectors import policy
from companysearcher.connectors.feeds import clean_text, safe_url
from companysearcher.domain import JobPosting, SourceAccessMode

MAX_BYTES = 5_000_000
MAX_ROWS = 1000


def listing(
    url: str,
    title: str,
    company: str,
    location: str,
    description: str | None,
    country: str,
    language: str,
) -> JobPosting:
    title, company, location = map(clean_text, (title, company, location))
    text = clean_text(description) if description is not None else ""
    if not title or not company or (description is not None and not text):
        raise ValueError("Supply the role, company and posting text.")
    link = safe_url(url)
    return JobPosting.create(
        source=policy.listing_source(link),
        url=link,
        title=title,
        company=company,
        location=location.strip(),
        description_text=text,
        country=country.strip().upper(),
        language=language.strip().lower(),
        access_mode=SourceAccessMode.notify_only,
    )


def _csv(data: bytes, language: str, country: str) -> Iterator[JobPosting]:
    text = data.decode("utf-8-sig")
    header = text.partition("\n")[0]
    delimiter = ";" if header.count(";") > header.count(",") else ","
    rows = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    required = {"job_url", "title", "company", "description"}
    if not required.issubset(rows.fieldnames or []):
        raise ValueError(f"Missing required JobSpy CSV columns: {sorted(required)}")
    for row in rows:
        if None in row or not all(row.get(key) for key in required):
            raise ValueError(f"Incomplete job at CSV line {rows.line_num}.")
        try:
            yield listing(
                row["job_url"],
                row["title"],
                row["company"],
                row.get("location") or "",
                row["description"],
                row.get("country") or country,
                row.get("language") or language,
            )
        except ValueError as exc:
            raise ValueError(f"CSV line {rows.line_num}: {exc}") from exc


def _email(data: bytes, language: str, country: str) -> Iterator[JobPosting]:
    message = BytesParser(policy=mail_policy.default).parsebytes(data)
    body = message.get_body(preferencelist=("html", "plain"))
    if not body:
        raise ValueError("The job email contains no readable message body.")
    text = body.get_content()
    if body.get_content_type() == "text/html":
        soup = BeautifulSoup(text, "html.parser")
        for tag in soup.select("script, style, [hidden]"):
            tag.decompose()
        for link in soup.select("a[href]"):
            link.replace_with(f"\n{link.get_text(' ', strip=True)}\n{link['href']}\n")
        text = soup.get_text("\n", strip=True)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    seen = set()
    for index, line in enumerate(lines):
        if not line.startswith("https://"):
            continue
        link = safe_url(line)
        source = policy.listing_source(link)
        path = urlsplit(link).path
        if (
            source not in policy.PORTALS
            or link in seen
            or not re.search(
                r"/(?:comm/)?jobs?/view/|/stellenangebote--|/job/|/viewjob\b|/job-listing/|/jobs?/\d",
                path,
                re.I,
            )
        ):
            continue
        # Accept only a direct job link with a title and an explicit company line.
        title = lines[index - 1] if index else ""
        details = lines[index + 1] if index + 1 < len(lines) else ""
        if not title or title.startswith("http") or details.startswith("http"):
            continue
        fields = re.split(r"\s+[·•|]\s+", details, maxsplit=1)
        if len(fields) != 2 or not all(fields):
            continue
        company, place = fields
        if re.fullmatch(r"(?:apply|view job|jetzt bewerben|zum job)", title, re.I):
            continue
        seen.add(link)
        # A notification card identifies the job but isn't a job description.
        yield listing(link, title, company, place, None, country, language)


def parse_export(
    filename: str, data: bytes, language: str = "", country: str = ""
) -> list[JobPosting]:
    if len(data) > MAX_BYTES:
        raise ValueError("Each alert file must be 5 MB or smaller.")
    parser = {".csv": _csv, ".eml": _email}.get(Path(filename).suffix.lower())
    if not parser:
        raise ValueError("Choose a UTF-8 CSV export or a saved .eml job alert.")
    jobs = []
    try:
        for job in parser(data, language, country):
            if len(jobs) >= MAX_ROWS:
                raise ValueError(f"Split exports into at most {MAX_ROWS} jobs per file.")
            jobs.append(job)
    except (csv.Error, UnicodeError, LookupError) as exc:
        raise ValueError("Unreadable export. Check the file encoding and column format.") from exc
    if not jobs:
        raise ValueError("No recognizable job cards. Paste the job text and direct link instead.")
    return jobs


def read_alerts() -> tuple[list[JobPosting], list[str]]:
    jobs, errors = [], []
    for file in sorted(alerts_dir().iterdir()):
        if file.suffix.lower() not in (".csv", ".eml") or file.is_symlink() or not file.is_file():
            continue
        try:
            with file.open("rb") as stream:
                jobs.extend(parse_export(file.name, stream.read(MAX_BYTES + 1)))
        except (OSError, ValueError) as exc:
            errors.append(f"{file.name}: {exc}")
    jobs.sort(key=lambda job: job.needs_description)
    return jobs, errors


def import_csv(file: Path, language: str, country: str) -> Iterator[JobPosting]:
    from companysearcher.pipeline.scan import import_listing

    with file.open("rb") as stream:
        jobs = parse_export(file.name, stream.read(MAX_BYTES + 1), language, country)
    for job in jobs:
        yield import_listing(job)
