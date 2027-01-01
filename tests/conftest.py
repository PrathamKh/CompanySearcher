import pytest

from companysearcher import config
from companysearcher.testing import FakeLLM, InMemoryNotifier


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPANYSEARCHER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COMPANYSEARCHER_TOAST", "false")
    monkeypatch.setenv("COMPANYSEARCHER_OPENCLAW_TARGET", "")
    monkeypatch.setenv("COMPANYSEARCHER_SMTP_HOST", "")
    monkeypatch.setenv("COMPANYSEARCHER_LANGUAGETOOL_DIR", str(tmp_path / "not-installed"))
    config.get_settings.cache_clear()
    yield tmp_path / "home"
    config.get_settings.cache_clear()


@pytest.fixture
def fake_llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def notifier() -> InMemoryNotifier:
    return InMemoryNotifier()
