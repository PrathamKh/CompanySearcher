# CompanySearcher

Personal Windows job scanner, application tracker and document assistant. Scanning, drafting
and submitting are separate actions. Scheduled work never submits an application.

## Quick start

Use Python 3.12 on the target laptop. In PowerShell from this directory:

```powershell
.\scripts\setup_windows.ps1 -Dev
.\.venv\Scripts\Activate.ps1
companysearcher doctor
companysearcher serve
```

Open **http://127.0.0.1:8765**. The server includes the scheduler. Keep it running.
Edge or Chrome is used when available. Otherwise the setup script installs Playwright Chromium.
The script does not install a model, Java or login tasks unless requested.

1. In **Profile**, import your resume (PDF with selectable text, DOCX, TXT or Markdown) and
   optionally a letter for style. Check categories and contact fields against the original,
   particularly mixed-column PDFs and dates. Lines marked **other** are omitted. In minimal mode,
   only letter paragraphs matching reviewed resume summaries or achievements are reused.
   Confirm the ledger before preparing anything.
   For a different language, review reusable translations of summaries and achievements.
2. In **Searches**, enter a name, choose a feed (e.g. Bundesagentur for Germany) or specify
   employer boards such as `greenhouse:stripe`. Set keywords, filters, alert score and local
   schedule, then **Save and scan now**. New dashboard searches use keyword-only matching by
   default. Uncheck that option to use your local model. Edit, pause or resume any saved search.
   The default is 08:00 daily. `0 */4 * * *` means every four hours. A board slug identifies
   an employer, not a country-wide search. Try a few employers before adding more.
3. Check **Inbox** and run history. **Prepare application** creates a new version with a
   resume and cover letter in PDF and DOCX, posting snapshot, answers, QA, source citations
   and a diff. Inspect both PDFs. A blocker is not a successful check. Missing LanguageTool
   requires manual proofreading; other blocking issues must be corrected before approval.
   Batch preparation continues after a failed job and lists individual errors in **Inbox**.
4. **Approve** freezes a reviewed version for the interactive form helper, not submission.
   For manual-only sites, open the posting, use the package and **Mark as applied** only
   after actually submitting. If a tracked job has since closed, you can still record a
   prior submission from **Tracker**. Record responses, interview rounds and contacts in the timeline.
5. Follow-up drafts appear after 7 days. Mark a follow-up done only after sending it yourself.
   No follow-up is emailed automatically. After two reminders and 14 more days of silence,
   a still-unanswered application becomes `ghosted`.

## CLI examples

```powershell
companysearcher ingest .\resume.docx --letter .\letter.txt
companysearcher profile --confirm
companysearcher search "python,backend" --source greenhouse:stripe --source lever:spotify --save "Backend" --cron "0 8 * * *"
companysearcher scan
companysearcher jobs
companysearcher prepare JOB_ID --scope standard
companysearcher applications
companysearcher review APPLICATION_ID --approve
companysearcher apply APPLICATION_ID
companysearcher apply APPLICATION_ID --live
companysearcher followups
companysearcher applications --export .\tracker.csv
```

`JOB_ID` is the `j-…` listing ID. `APPLICATION_ID` is a tracker number. `apply` is a dry run
unless `--live` is specified. Do not also mark a confirmed browser submission manually.
After an uncertain submission check the portal before taking any further action.
`applications --export .\report.html` produces an offline report. Use `preferences` to
inspect filters or `preferences .\preferences.json` to update them. An advanced search can
use `search --query-file .\search.json --save NAME` with a `SearchQuery` object, including
`titles`, `countries`, `remote`, `languages`, `max_age_days`, `threshold` and `auto_prepare`.

### Applying with review

Use the CLI helper only when the employer and portal permit automation. Public job-feed
access does **not** grant permission to fill or submit a form. Check the employer, job ID
and destination on the original listing first. No chat command or scheduled scan can submit.

1. `companysearcher apply APPLICATION_ID` rechecks the posting where supported and inspects
   the public form and robots rules over the network. It does not enter data, attach files
   or submit. Review the mapping and screenshot in the application folder or dashboard.
2. Add `--live` for a visible browser. Answer the **first prompt in the terminal** to
   fill reviewed contact details and attach matching documents (PDF preferred, DOCX when
   required). Optional `--suggest` asks the local model to classify ambiguous contact labels
   only. Check every proposed field, especially name order. Decline if anything is wrong.
3. Check the screenshot, then answer the **second terminal prompt** to submit once.
   A recognized receipt records the application and starts follow-ups. If confirmation is
   missing or the process was interrupted after reservation, repeat attempts are locked.
   Check the portal or your email; **do not submit again**. After independently confirming
   submission, use **Mark as applied** or `companysearcher status APPLICATION_ID submitted`.

The helper recognizes job-specific URLs on Greenhouse, Lever (including EU), Ashby,
SmartRecruiters and explicitly enabled Workday. It handles only compatible single-page
HTML forms with a job-specific, same-origin multipart POST. Many live portals use JavaScript,
redirects, login or multi-step forms. For these, required screening questions, CAPTCHA or
access restrictions, open the original listing yourself and use the reviewed files. Look for
**Needs your input** in the tracker. No guessed screening answers or automated sign-in.
Screenshots can contain contact information; keep the application folder private.

**Without a model:** choose keyword-only search and offline import, or pass `--offline` to
`search` and `ingest` and `--slots-only` to `prepare`. This does not disable the network
needed for job feeds. Default model-assisted scans skip and notify on failed preflight.
Use `add URL TITLE COMPANY .\posting.txt --location Berlin --country DE --language de`
after `companysearcher` to import a listing without fetching the URL.
For an already-exported JobSpy CSV with `job_url,title,company,description` and optionally
`location`, use `companysearcher import-jobs .\jobs.csv --country DE --language de`.

## Local tools and scheduling

- Keep your NVIDIA driver current (Blackwell-capable build, CUDA 12.8+ support).
  Run the existing local server or use `.\scripts\setup_windows.ps1 -InstallOllama`.
  Start Ollama, reopen PowerShell and pull **local** tags, for example
  `ollama pull qwen3:8b` and `ollama pull bge-m3`. Benchmark before choosing a larger model.
  Do not point a local endpoint at a cloud relay. Loopback is not proof the server is offline.
- To check grammar, install Java 21 (`.\scripts\setup_windows.ps1 -InstallJava`) and extract
  the [LanguageTool standalone distribution](https://languagetool.org/download/).
  Set `COMPANYSEARCHER_LANGUAGETOOL_DIR` to the folder containing `languagetool-commandline.jar`.
  Text is passed over stdin to Java, not to a hosted spell checker.
- Run `.\scripts\setup_windows.ps1 -Schedule` once to register login startup and a daily
  08:15 catch-up for this user. Remove **CompanySearcher dashboard** and **CompanySearcher catch-up**
  in Task Scheduler to undo. Do not run two instances against the same data directory.
- Use environment variables or a private `.env` in the launch directory. Settings include
  `COMPANYSEARCHER_HOME`, `COMPANYSEARCHER_PORT`, `COMPANYSEARCHER_LLM_BASE_URL`,
  `COMPANYSEARCHER_LLM_MODEL`, `COMPANYSEARCHER_EMBEDDING_MODEL`, `COMPANYSEARCHER_GGUF_PATH`,
  `COMPANYSEARCHER_SCAN_CRON`, `COMPANYSEARCHER_MATCH_THRESHOLD` (0–1),
  `COMPANYSEARCHER_FOLLOWUP_DAYS`, `COMPANYSEARCHER_MAX_FOLLOWUPS` (0–2) and
  `COMPANYSEARCHER_TOAST`. Restart the app after changes.
- Dashboard inbox is always on. To opt into the daily SMTP digest set
  `COMPANYSEARCHER_SMTP_HOST`, `COMPANYSEARCHER_SMTP_PORT` (default 587, STARTTLS),
  `COMPANYSEARCHER_SMTP_FROM`, `COMPANYSEARCHER_SMTP_TO` and optionally
  `COMPANYSEARCHER_SMTP_USER`; store the password via `companysearcher secret smtp_password`.
  This sends alert content, including job links and follow-up drafts, to the configured mailbox.
- To enable OpenClaw message notifications set `COMPANYSEARCHER_OPENCLAW_CHANNEL` and
  `COMPANYSEARCHER_OPENCLAW_TARGET`. Only the event kind and local dashboard link go to chat.
  For optional chat commands install [the skill](./openclaw_skill/companysearcher/SKILL.md)
  in your local OpenClaw skills directory. Use only a local OpenClaw provider and put the
  virtual environment's Scripts directory on its PATH. Verify compatibility on your installation.

## Sources and privacy

### LinkedIn, StepStone and other portals

**Job sources** offers manual search links for LinkedIn, StepStone, Indeed, Glassdoor and
Google Jobs. Type a role and location, click the relevant portal and set up its official
job alerts yourself. Employer-specific Workday listings are supported by URL import.
The app does not read your mailbox, log in, bypass restrictions or simulate a live search
on these portals. Choose one of these workflows:

- **One listing:** paste the original URL, role, company and actual description under
  **Job sources → Paste a posting**. Leave the language blank for the country default.
- **One-time import:** upload a UTF-8 CSV (comma or semicolon separated) or saved `.eml`
  under **Import alerts**. Each file is limited to 5 MB and 1,000 positions. CSV requires
  `job_url,title,company,description`; optional columns are `location,country,language`.
  The email reader supports a direct job link with its title and a `Company · Location`
  line. It ignores attachments and never follows links. Tracking redirects, unsupported
  cards and formats may not import. Choose **Jobs → Add description** on an imported email
  card to paste the full posting and choose a country before drafting. Reimporting the
  email will not overwrite that description. Use only trusted exports.
- **Periodic matching:** save exports directly in the private `alerts` folder shown under
  **Job sources**. Select the relevant portals under **Searches → Saved portal alerts**.
  Each scheduled run reads the files locally, matches the supplied jobs, links duplicates
  and notifies you of new matches. Email cards without a description can match on the title
  but are not auto-drafted. A country or language filter excludes cards with missing metadata.
  To replace an existing full description, import the corrected CSV directly or paste the
  posting again with the same role, employer and location. Move obsolete files out of the folder. Their removal
  does not close a tracked job. Verify availability on the portal before applying.

```powershell
companysearcher search "Python" --offline --source alerts:linkedin --source alerts:stepstone --save "Portal alerts"
```

Use `alerts:indeed`, `alerts:glassdoor`, `alerts:google` or `alerts:workday` for other
portals. These explicit `alerts:` sources always stay local regardless of browser permissions.
Use **Jobs** to filter results, **Inbox** for new matches and failures, and **Tracker**
to record outcomes, review follow-ups or export CSV. **Profile** has editable preference fields.

### Automatic public feeds

Use public API board slugs `greenhouse:…`, `lever:…`, `lever-eu:…` (European Lever host),
`ashby:…`, `smartrecruiters:…`, `bundesagentur` or `adzuna:de` (use `adzuna:gb` for the UK).
For Adzuna run `companysearcher secret adzuna_id`
and `companysearcher secret adzuna_key`. Never put credentials in a source URL.
Respect each provider's terms, rate limits and geographic coverage.
For Greenhouse, Lever and Ashby the scanner examines up to 500 ranked listings per board
before capping matches for scoring. Search results are not guaranteed exhaustive. Adzuna
does not provide an independent open-status check. Verify availability on the application page.
Bundesagentur scans enrich up to 20 summaries with posting details before filtering. Later
summaries may lack description text or language metadata. An unsuccessful individual model
score is reported without stopping the other matches. Successful local scores are reused
when the posting, profile, preferences, query and model routing are unchanged.

LinkedIn, Indeed, StepStone, Glassdoor, Google Jobs and Workday browser discovery default
to notify-only. Cross-links appear **only** from genuine alternative URLs on an allowed
feed or supplied by you. A job available exclusively behind a restricted wall will not
be discovered automatically. Browser access requires explicit permission for the provider
and an exact `provider:https://…` listing URL. Only static structured job data is read;
dynamic or gated pages may require paste. Blocks cause a cooldown, never evasion.

Personal data and documents are **unencrypted local files** under the user data directory
printed by `companysearcher init`. Use a private Windows account and disk encryption.
Credentials go into the OS keyring. External connections are still needed for job discovery,
installation, any opted-in messaging and applications. No automatic inference fallback to cloud.

## Updating an existing installation

Stop the running dashboard and back up the private directory printed by `companysearcher init`.
For a clone, check `git remote -v` and run `git pull --ff-only` on the branch tracking the
personal repository. For a source archive, extract it into a fresh directory instead. Follow
**Quick start** again, keeping your private settings and `COMPANYSEARCHER_HOME` unchanged.
Verify `companysearcher version` in the activated environment before restarting the dashboard.
Do not commit personal documents, exported alerts, the data directory, credentials or model files.

## Verification

```powershell
python -m pytest -q
python -m ruff check src tests scripts
python scripts\evaluate.py
python scripts\evaluate.py --local
```

The default evaluation uses synthetic data and a fake model. `--local` measures the installed
model on the same samples. Compare runs with different `COMPANYSEARCHER_LLM_MODEL` values.
Probe scores are not a guarantee of factual, grammatical or ATS correctness.
See [architecture and operating limits](./docs/ARCHITECTURE.md) and [reuse decisions](./docs/reuse-spike.md).
