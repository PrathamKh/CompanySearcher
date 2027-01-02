from pydantic import BaseModel
from typer.testing import CliRunner

from companysearcher import __version__, config
from companysearcher.cli import app
from companysearcher.domain import (
    Fact,
    FactKind,
    Identity,
    JobPosting,
    LLMTask,
    Profile,
    QAIssue,
    QAReport,
    Severity,
    WorkEntry,
    make_posting_id,
)
from companysearcher.interfaces import LLMClient
from companysearcher.testing import FakeLLM


def test_posting_id_normalizes():
    a = make_posting_id("  Müller GmbH ", "Software  Engineer", "Berlin")
    b = make_posting_id("müller gmbh", "software engineer", "BERLIN")
    assert a == b
    assert a != make_posting_id("Müller GmbH", "Software Engineer", "Hamburg")


def test_posting_roundtrip():
    p = JobPosting.create(source="x", url="http://a", title="Dev", company="Acme", location="Bonn")
    assert JobPosting.model_validate_json(p.model_dump_json()) == p


def test_profile_entities():
    f = Fact.create(FactKind.metric, "Reduced costs by 30%")
    prof = Profile(
        identity=Identity(name="A"),
        work_history=[WorkEntry(employer="Acme", title="Dev", start="2020")],
        skills=["Python"],
        facts=[f],
    )
    ents = prof.all_entity_strings()
    assert {"acme", "dev", "python", "2020", "30%"} <= ents
    assert prof.fact_index()[f.id] is f


def test_qa_report():
    r = QAReport(issues=[QAIssue(code="a", message="m", severity=Severity.warning)])
    assert r.passed
    r.issues.append(QAIssue(code="b", message="m", severity=Severity.blocker))
    assert not r.passed


def test_fake_llm():
    class Out(BaseModel):
        x: int

    llm = FakeLLM()
    assert isinstance(llm, LLMClient)
    llm.queue(LLMTask.extract, '{"x": 1}')
    assert llm.complete(LLMTask.extract, "s", "u", schema=Out) == Out(x=1)
    assert llm.embed(["a"]) == llm.embed(["A"])
    assert len(llm.calls) == 1


def test_config_env(monkeypatch, home):
    monkeypatch.setenv("COMPANYSEARCHER_FOLLOWUP_DAYS", "3")
    config.get_settings.cache_clear()
    assert config.get_settings().followup_days == 3
    assert config.db_path().parent == home


def test_cli_version():
    res = CliRunner().invoke(app, ["version"])
    assert res.exit_code == 0
    assert res.output.strip() == __version__
