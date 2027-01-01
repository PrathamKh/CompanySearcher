# Integration and reuse decisions

The initial GitHub popularity shortlist favored [career-ops](https://github.com/career-ops-hq/career-ops).
Popularity is a moving measure, not evidence of a match to local-machine, licensing or safety needs.
No third-party application code, datasets or templates have been copied into this repository.

| Candidate | Evidence and choice |
|---|---|
| [Resume-Matcher](https://github.com/srbhr/Resume-Matcher/tree/main/apps/backend/app/services/ats_parse) | GitHub search located `checks.py` and `roundtrip.py`. Implemented our own direct text comparison and vocabulary measure, not a clone of that scoring system or its front end. |
| [career-ops](https://github.com/career-ops-hq/career-ops) | GitHub search located the fact-gate test and profile generation modules. Independently implemented extractive citations and reminders, without requiring an agentic coding CLI. |
| [jobsync](https://github.com/Gsync/jobsync/tree/main/src/lib/scraper) | GitHub search located the Greenhouse scraper and company data. Use configurable board slugs instead of importing thousands of potentially stale targets or enabling bulk crawling by default. |
| [JobSpy](https://github.com/speedyapply/JobSpy) | README and model definitions list regional support, not a promise of usable results. Local installation was blocked by the package proxy. No live queries to bot-banning boards were made. An optional dependency is not proof of working integrations. The browser path controls each individual request instead of invoking an unverified scraper. |
| [OpenClaw](https://github.com/openclaw/openclaw/blob/main/skills/weather/SKILL.md) | Front matter checked against the upstream skill example. Actual loading and delivery must be tested on the user's installation. |

Validate current licenses, NOTICE and attribution before any later copy or distribution. For a
new source use synthetic or redacted fixtures in tests; verify terms, permitted URLs, country
mapping, duplicate identity, result truncation and evidence of closure on the target network.
