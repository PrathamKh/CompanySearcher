import re
from pathlib import Path

import yaml
from pydantic import BaseModel

from companysearcher.domain import JobPosting
from companysearcher.errors import ConfigError
from companysearcher.matching.score import language

RULES = yaml.safe_load(Path(__file__).with_name("rules.yaml").read_text(encoding="utf8"))


class Layout(BaseModel):
    name: str
    language: str
    date: str
    pages: int
    paper: str
    accent: str
    reason: str
    order: list[str]
    headings: dict[str, str]
    wording: dict[str, str]


def choose(job: JobPosting) -> Layout:
    code = (job.country or "").upper()
    code = {"GB": "UK", "DEU": "DE", "USA": "US", "GBR": "UK"}.get(code, code)
    lang = language((job.language or "").split("-")[0])
    if code not in RULES["formats"]:
        code = {"fr": "FR", "de": "DE", "nl": "NL"}.get(lang, "EU")
    country = RULES["formats"][code]
    lang = lang or country["language"]
    if lang not in RULES["languages"]:
        raise ConfigError(f"Unsupported target language {lang}. Choose en, de, nl or fr.")
    rule = country.copy()
    why = f"{code}, {lang}; single column for {job.source.partition(':')[0]}."
    if re.search(r"\beuropass\b", job.description_text, re.I):
        rule = RULES["formats"]["EU"].copy()
        rule["date"] = country["date"]
        why = "Europass mentioned in posting; confirm whether an official export is required."
    elif re.search(r"\b(senior|lead|principal|director)\b", job.title, re.I):
        rule["pages"] = max(rule["pages"], 2)
        why += " Senior role: allow two pages."
    wording = RULES["languages"][lang].copy()
    order = RULES["order"].copy()
    headings = dict(zip(order, wording.pop("headings"), strict=True))
    if code in ("DE", "EU"):
        order.remove("skill")
        order.insert(3, "skill")
    rule["language"] = lang
    return Layout(**rule, order=order, headings=headings, wording=wording, reason=why)
