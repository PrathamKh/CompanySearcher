# CompanySearcher architecture

The CLI and FastAPI dashboard share a single SQLite store. SQLite contains the current
profile and source texts, per-source policy, saved searches, postings, latest scores, notification
inbox, job runs, document versions, tracker events and submission reservations. Files are stored
under `applications/` within the configured home. Back up that entire private directory together.

**Discovery.** APScheduler persists local-time cron triggers and coalesces missed runs. A process
lock prevents competing scans. Daily digests and follow-up maintenance run at 18:00 local time.
The Windows fallback checks missed schedules rather than rerunning every saved search.
Public APIs and permission-gated static browser sources normalize into `JobPosting`. A normalized
company/title/location key links exact cross-listings; this can merge near-identical roles and
does not detect every spelling variant. A removal from a partial result set is not evidence
of closure. Rechecks require an explicit negative source result. Manual postings cannot be
independently rechecked; verify them on the actual portal. Never infer a restricted URL.
Portal alert sources read user-saved CSV or email files in the private `alerts` directory.
They do not fetch job links or contact mail providers. The dashboard also accepts direct
uploads for one-time processing. Imported listings remain notify-only; linking one to an
existing public API posting does not grant automation rights on the imported URL.
Saved email cards have no description until completed by the user or a matching CSV. They
can trigger notifications but cannot be drafted. Older alerts cannot erase a completed card.

**Matching.** Search and personal filters run before ranking. Missing hard-filter fields can
exclude a listing. Language-level parsing recognizes explicit CEFR requirements; ambiguous
requirements, visa eligibility, currency and salary periods must be verified manually. The
model can recommend fit and gaps but cannot authorize applications or add facts. A keyword-only
mode is explicit, not an implicit fallback after a model error. Bundesagentur requests are
limited to 20 detail lookups per source per scan. Hard filters run on every scan; successful
local scores are cached by model routing, posting content, profile, preferences and query.
Per-job failures are reported and do not prevent scoring the rest of a source.

**Documents.** Only the original resume supplies candidate facts. Reviewed categories and exact
character offsets link each fact to that text. Letters supply style hints and the original for
diffing; stale employer names and qualifications from letters are not copied. The local model
selects typed IDs, not arbitrary experience sentences. Translations are separate proposals:
the user must check equivalent meaning, and changed quantities or locked entities are rejected.
The original wording remains where a translation is unavailable. This prioritizes provenance
over fluent but unverifiable generated paragraphs.

Minimal changes the slots and profile/skills and reuses old letter paragraphs only when they
match reviewed resume summaries or achievements verbatim. Standard includes job-matched letter content.
Extended allows selection of experience lines. The format registry picks page size, headings,
order and conventions, including a Europass-style layout (not an official Europass export).
The app rebuilds text-based layouts instead of trying to preserve arbitrary binary DOCX/PDF
layout. Personal attributes such as birth date and photographs are not inserted by the template;
unclassified lines are omitted and flagged in QA. Review all categories and check mixed lines
for personal information before confirming. Explicit language levels and native-language labels
inform filtering; unclear proficiency is surfaced for verification, not promoted to a CEFR level.

**Review.** Deterministic checks and the local proofreader report issues; no model edits locked
facts to correct a typo. The PDF renderer has no network access. Text is read back from both
PDF and DOCX. Page overflow gets a bounded compact-layout retry. Missing grammar checks are
explicit, not proof of correctness. Changes to the profile, job or prepared files invalidate
the reviewed version. There is no HTTP submit route. The CLI requires an approved version
and interactive confirmation for live work. A persistent reservation prevents blind retries
after an uncertain submission. Unknown or restricted forms require a manual application.

**Form assistance.** The CLI binds a public API listing to its ATS hostname, employer slug
and job ID, or checks an explicitly permitted Workday job URL. The browser uses a fresh
context with page scripts and service workers disabled. It checks the form and action
against robots rules. Only the initial public page and one reserved same-origin, job-specific
multipart POST are allowed through the browser route. Redirects are not followed. The
browser's successful form controls are serialized with the reviewed files because Chromium
can omit file bytes from intercepted requests. No application data is sent during preview.

Optional local classification can suggest typed contact mappings, not answers or actions.
Unresolved required fields are stored for manual review. A live user first consents to
entry, then reviews a screenshot and confirms submission. Approval, version, input and
document checks run again before transmission. SQLite stores a unique attempt and audit
event before the click. An ambiguous result, disconnect or crash leaves the attempt in
place; reconciliation is manual. Confirmed submissions alone start reminders. Tests use
synthetic HTML, a loopback portal and real Chromium-compatible browser, not employer accounts.

The dashboard is for one trusted user on loopback. Do not expose it via a port forward, reverse
proxy, or shared host. Review links and verify recipients before uploading anything. The app
does not validate the legitimacy of employers or guarantee a posting is still accepting applications.
