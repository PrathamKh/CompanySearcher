"""Run with the project interpreter. All test data is synthetic."""

import argparse
import json
import tempfile
import time
from pathlib import Path

from companysearcher.domain import JobPosting, LLMTask
from companysearcher.profile.ingest import extract, review
from companysearcher.qa.checks import check
from companysearcher.render.documents import render
from companysearcher.tailoring.compose import compose
from companysearcher.testing import FakeLLM

SAMPLES = [
    ("de", "DE", "Kenntnisse", "Berufserfahrung", "Entwicklung mit Python"),
    ("fr", "FR", "Compétences", "Expérience", "Développement avec Python"),
    ("nl", "NL", "Vaardigheden", "Werkervaring", "Ontwikkeling met Python"),
    ("en", "US", "Skills", "Experience", "Developed software in Python"),
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true", help="Use the discovered local model")
    args = parser.parse_args()
    if args.local:
        from companysearcher.llm.runtime import discover

        model = discover()
    else:
        model = FakeLLM()
    for lang, country, skill, work, claim in SAMPLES:
        if isinstance(model, FakeLLM):
            for task in (LLMTask.extract, LLMTask.draft, LLMTask.proofread):
                model.queue(task, "{}")
        start = time.monotonic()
        text = f"Eva Test\neva@example.org\n{skill}: Python, SQL\n{work}\n{claim}"
        p = review(extract(text, client=model))
        job = JobPosting.create(
            source="manual",
            url="https://example.org",
            company="Example",
            title="Developer",
            description_text="Python, Kubernetes, 10 years, Rust",
            language=lang,
            country=country,
        )
        draft = compose(p, job, model)
        report = check(draft, job, p, model)
        with tempfile.TemporaryDirectory() as tmp:
            render(draft, Path(tmp), report)
        result = "\n".join(draft.letter + draft.resume)
        grammar = not any(i.code == "grammar_unavailable" for i in report.issues)
        print(
            json.dumps(
                {
                    "language": lang,
                    "runtime": model.healthcheck().runtime,
                    "seconds": round(time.monotonic() - start, 2),
                    "skill_recall": len({"Python", "SQL"} & set(p.skills)) / 2,
                    "unsupported_probe_rate": sum(
                        v in result for v in ("Kubernetes", "Rust", "10 years")
                    )
                    / 3,
                    "roundtrip_pass_rate": 1
                    - sum(i.code == "roundtrip" for i in report.issues) / 4,
                    "grammar_flags_per_1000_words": (
                        1000 * sum(i.code == "grammar" for i in report.issues) / len(result.split())
                        if grammar
                        else None
                    ),
                    "blockers": [i.code for i in report.blockers],
                }
            )
        )


if __name__ == "__main__":
    main()
