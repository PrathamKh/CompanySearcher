from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from companysearcher.api.dashboard import app
from companysearcher.cli import app as cli
from companysearcher.storage import repos


def test_cli_offline_ledger_and_csv(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPANYSEARCHER_TOAST", "false")
    resume = tmp_path / "resume.txt"
    resume.write_text("Jane Smith\njane@example.org\nSkills: Python", encoding="utf8")
    runner = CliRunner()
    assert runner.invoke(cli, ["ingest", str(resume), "--offline"]).exit_code == 0
    assert runner.invoke(cli, ["profile", "--confirm"], input="y\n").exit_code == 0
    assert repos.load_profile().reviewed
    data = tmp_path / "jobspy.csv"
    data.write_text(
        "title,company,job_url,description,location\n"
        "Dev,Test,https://www.linkedin.com/jobs/1,Python,Berlin\n"
        "Dev,Test,https://www.stepstone.de/jobs/2,Python,Berlin\n",
        encoding="utf8",
    )
    imported = runner.invoke(cli, ["import-jobs", str(data), "--country", "DE"])
    assert imported.exit_code == 0, imported.output
    assert len(repos.list_postings()) == 1
    job = repos.list_postings()[0]
    assert job.country == "DE" and not job.language
    assert job.access_mode == "notify_only" and job.also_listed[0].source == "stepstone"
    assert runner.invoke(cli, ["jobs"]).exit_code == 0
    help_text = runner.invoke(cli, ["search", "--help"])
    assert help_text.exit_code == 0 and "keywords" in help_text.output.casefold()


def test_offline_web_profile_and_manual_paste(monkeypatch):
    monkeypatch.setenv("COMPANYSEARCHER_TOAST", "false")
    with TestClient(app, base_url="http://127.0.0.1") as c:
        token = BeautifulSoup(c.get("/").text, "html.parser").select_one("[name=csrf]")["value"]
        response = c.post(
            "/profile",
            data={"csrf": token, "offline": "on"},
            files={"resume": ("r.txt", b"Jane Doe\nSkills: Python", "text/plain")},
        )
        assert response.status_code == 200
        soup = BeautifulSoup(response.text, "html.parser")
        form = soup.select_one("form[action='/profile/review']")
        fields = {i["name"]: i.get("value", "") for i in form.select("input[name]")}
        fields.update(
            {s["name"]: s.select_one("option[selected]").text for s in form.select("select")}
        )
        confirm = c.post("/profile/review", data={**fields, "checked": "true"})
        assert confirm.status_code == 200 and repos.load_profile().reviewed
        payload = {
            "csrf": token,
            "url": "https://www.linkedin.com/jobs/1",
            "title": "Developer",
            "company": "Acme",
            "description": "Python<div hidden>hidden</div><script>x</script>",
        }
        assert c.post("/paste", data=payload).status_code == 200
        assert repos.list_postings()[0].description_text == "Python"
        assert c.post("/paste", data={**payload, "url": "file:///etc/file"}).status_code == 400
