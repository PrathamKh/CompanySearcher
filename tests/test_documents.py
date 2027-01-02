import pytest

from companysearcher.domain import JobPosting, LLMTask, QAReport, SourceAccessMode
from companysearcher.errors import CompanySearcherError, GroundingViolation
from companysearcher.localization.formats import choose
from companysearcher.oneclick.service import approve, prepare, verify
from companysearcher.profile.ingest import extract, read_text, review
from companysearcher.profile.translations import (
    Line,
    Translations,
    propose,
)
from companysearcher.profile.translations import approve as approve_language
from companysearcher.storage import repos
from companysearcher.tailoring.compose import compose
from companysearcher.tracker import reports, service


@pytest.fixture
def pair():
    profile = review(
        extract(
            "Eva Müller\neva@example.org\nProfil\nEntwicklerin\n"
            "Kenntnisse: Python, SQL\nBerufserfahrung\nPython bei ACME 2022–2024",
            ["Dear OldEmployer,\nI know Ruby."],
        )
    )
    job = JobPosting.create(
        title="Developer",
        company="NewCo",
        country="DE",
        language="de",
        description_text="Python, Git, Ruby",
        source="manual",
        url="https://example.org",
        access_mode=SourceAccessMode.notify_only,
        reference_number="XY-10",
    )
    return job, profile


@pytest.mark.parametrize(
    ("country", "lang"),
    [("GB", "en"), ("US", "en"), ("FR", "fr"), ("DE", "de"), ("NL", "nl"), ("EU", "en")],
)
def test_locale(pair, country, lang):
    job, profile = pair
    job.country, job.language = country, None
    assert choose(job).language == lang
    assert "NewCo" in compose(profile, job).letter
    job.description_text += " Europass"
    assert choose(job).name.startswith("Europass")


@pytest.mark.parametrize(
    "output",
    ['{"skills":["invented"]}', '{"evidence":["missing"]}', '{"letter":"I have 10 years of Ruby"}'],
)
def test_fabrication_stops_before_render(pair, output, fake_llm):
    job, p = pair
    fake_llm.queue(LLMTask.draft, output)
    with pytest.raises(GroundingViolation):
        compose(p, job, fake_llm)


def test_roundtrip_and_freeze(pair):
    job, p = pair
    repos.upsert_posting(job)
    repos.save_profile(p)
    folder = prepare(job.id, slots_only=True)
    report = QAReport.model_validate_json((folder / "qa_report.json").read_bytes())
    assert [x.code for x in report.blockers] == ["grammar_unavailable"]
    for fmt in ("docx", "pdf"):
        letter = read_text(folder / f"cover_letter.{fmt}")
        assert "Ruby" not in letter and "OldEmployer" not in letter
        assert "XY-10" in letter and "Python" in letter and "NewCo" in letter
        assert "Müller" in read_text(folder / f"resume.{fmt}")
    app = service.list_applications()[0]
    with pytest.raises(CompanySearcherError):
        approve(app.id, "other-version", True)
    approve(app.id, folder.name, True)
    assert reports.get(app.id).status == "approved"
    (folder / "resume.pdf").write_bytes(b"changed")
    with pytest.raises(CompanySearcherError, match="modified"):
        verify(reports.get(app.id), job, p)


def test_translations_need_separate_review_and_preserve_entities(pair, fake_llm):
    job, p = pair
    job.language = "en"
    summary, history = [f for f in p.facts if f.kind in ("summary", "achievement")]
    translation = Translations(
        lines=[
            Line(id=summary.id, text="Developer"),
            Line(id=history.id, text="Python at ACME 2022–2024"),
        ]
    )
    fake_llm.queue(LLMTask.translate, translation)
    proposed = propose(p, "en", fake_llm)
    assert "Developer" not in compose(p, job).resume
    approve_language(p, "en", proposed)
    assert "Developer" in compose(p, job).resume
    for text in ("Python 2001–2024", "SQL 2022–2024"):
        proposed.lines[-1].text = text
        with pytest.raises(GroundingViolation):
            approve_language(p, "en", proposed)


def test_minimal_preserves_only_resume_backed_letter_paragraphs(pair):
    job, _ = pair
    p = review(
        extract(
            "Jane Doe\nMusterstraße 7\nGeburtsdatum: 01.01.1980\n"
            "IT-Kenntnisse: Python, SQL\nBerufserfahrung\nSoftware entwickelt\n"
            "Familienstand: ledig",
            ["OldCorp\n\nSoftware entwickelt\n\nExpert in Ruby."],
        )
    )
    draft = compose(p, job, scope="minimal")
    assert "Software entwickelt" in draft.letter and draft.citations["letter_evidence"]
    assert p.skills == ["Python", "SQL"]
    for text in ("Musterstraße", "Geburtsdatum", "Familienstand", "Ruby", "OldCorp"):
        assert text not in "\n".join(draft.resume + draft.letter)


def test_batch_continues_and_reports_failures(monkeypatch, tmp_path):
    from companysearcher.oneclick import service as docs

    for name in ("One", "Two"):
        job = JobPosting.create(
            company=name, title="Dev", url="https://example.org", source="manual"
        )
        repos.upsert_posting(job, 1)
        repos.mark_notified(job.id)
    seen = []

    def prepare_one(pid, slots_only):
        seen.append(pid)
        if len(seen) == 1:
            raise CompanySearcherError("Missing source")
        return tmp_path

    monkeypatch.setattr(docs, "prepare", prepare_one)
    with pytest.raises(CompanySearcherError, match="Prepared 1; 1 failed"):
        docs.batch(0.5, True)
    assert len(seen) == 2 and "Missing source" in repos.list_inbox()[0].body
