import pytest

from companysearcher.domain import FactKind, JobPosting, LLMTask, Preferences, SearchQuery
from companysearcher.errors import GroundingViolation
from companysearcher.matching.score import score
from companysearcher.profile.ingest import extract, review, validate

TEXT = (
    "Anna Test\nanna@example.org\nSkills: SQL, Python\n"
    "Languages: German B2, English C1\nEducation\nBSc"
)


def test_exact_source_slices_and_ledger_review(fake_llm):
    fake_llm.queue(LLMTask.extract, '{"sections":{}}')
    p = extract(TEXT, ["I know Rust"], fake_llm)
    with pytest.raises(GroundingViolation):
        validate(p)
    assert p.skills == ["SQL", "Python"]
    assert p.identity.email == "anna@example.org"
    assert len(p.languages) == 2
    assert p.education[0].institution == "BSc"
    review(p, {p.facts[-1].id: FactKind.certification})
    for fact in p.facts:
        a, b = fact.source_span
        assert TEXT[a:b] == fact.text
    p.facts[2].text = "Rust"
    with pytest.raises(GroundingViolation):
        validate(p)


def test_bad_refs(fake_llm):
    fake_llm.queue(LLMTask.extract, '{"sections":{"fake":"skill"}}')
    with pytest.raises(GroundingViolation):
        extract(TEXT, client=fake_llm)


def test_repeated_job_titles_keep_their_source_positions(fake_llm):
    import json

    from companysearcher.domain import make_fact_id
    from companysearcher.qa.checks import check
    from companysearcher.tailoring.compose import compose

    text = (
        "Anna Test\n+49 123 456789\nExperience\nAcme\nEngineer\n2015-2018\n"
        "Example\nEngineer\n2021-2024"
    )
    first = make_fact_id("achievement", "Engineer")
    fake_llm.queue(
        LLMTask.extract,
        json.dumps({"work": [{"employer": make_fact_id("achievement", "Acme"), "title": first}]}),
    )
    p = review(extract(text, client=fake_llm))
    titles = [f for f in p.facts if f.text == "Engineer"]
    assert [f.source_span[0] for f in titles] == [text.index("Engineer"), text.rindex("Engineer")]
    assert len(p.fact_index()) == len(p.facts)
    assert p.identity.phone == "+49 123 456789"
    assert p.work_history[0].title == "Engineer"
    job = JobPosting.create(source="manual", title="Dev", company="Test", url="https://example.org")
    draft = compose(p, job)
    assert draft.resume[-6:] == text.splitlines()[-6:]
    assert any(i.code == "chronology" for i in check(draft, job, p).issues)


def test_matching_requirements(fake_llm):
    job = JobPosting.create(
        source="test",
        title="Dev",
        company="X",
        url="https://example.org",
        location="Berlin",
        country="DE",
        language="de",
        description_text="German C1, Python",
    )
    p = review(extract(TEXT))
    q = SearchQuery(keywords=["Python"], languages=["German"])
    assert "de C1 required" in score(job, q, Preferences(), p).hard_filter_reasons
    job.description_text = "Deutsch B2 Python"
    assert score(job, q, Preferences(work_authorization={"DE": False}), p).score == 0
    fake_llm.queue(LLMTask.score, '{"fit":0.9,"explanation":"Good","gaps":["AWS"]}')
    match = score(job, q, Preferences(), p, fake_llm)
    assert match.score >= 0.7 and "AWS" in match.gaps and "Python" in match.explanation


@pytest.mark.parametrize(
    "source,expected",
    [
        ("Deutsch: Muttersprache", "native"),
        ("Nederlands - moedertaal", "native"),
        ("Français : langue maternelle", "native"),
        ("English - Fluent (C1)", "C1"),
        ("Deutsch fließend (B2)", "B2"),
    ],
)
def test_explicit_language_levels(source, expected):
    [item] = extract("Jane Smith\nLanguages: " + source).languages
    assert item.level == expected
    assert item.language == source.split(":")[0].split()[0]


def test_keywords_are_alternatives_and_unknown_language_requires_review():
    profile = review(extract("Jane Smith\nSkills: Python\nSprachen: Deutsch fließend"))
    job = JobPosting.create(
        source="manual",
        url="https://example.org",
        company="Example",
        title="Developer",
        description_text="Python, Deutsch C1",
    )
    q = SearchQuery(keywords=["Python"])
    first = score(job, q, Preferences(), profile)
    assert not first.hard_filter_reasons and "Verify de C1 proficiency" in first.gaps
    q.keywords += ["Java", "Werkstudent", "SQL"]
    assert score(job, q, Preferences(), profile).score == first.score
    job.description_text = "Forklift driver"
    assert score(job, SearchQuery(), Preferences(), profile).score < 0.6
