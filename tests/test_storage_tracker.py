from datetime import UTC, datetime, timedelta

from companysearcher.domain import (
    AltListing,
    ApplicationStatus,
    JobPosting,
    Notification,
    PostingStatus,
    SearchQuery,
    SourceAccessMode,
)
from companysearcher.storage import repos
from companysearcher.tracker import service as tracker


def _job(source="a", url="http://a/1", company="Acme", title="Dev", loc="Berlin"):
    return JobPosting.create(source=source, url=url, title=title, company=company, location=loc)


def test_upsert_dedupe_and_cross_match():
    assert repos.upsert_posting(_job()) is True
    other = _job(source="linkedin", url="http://li/1")
    assert repos.upsert_posting(other) is False
    stored = repos.get_posting(other.id)
    assert stored.also_listed == [AltListing(source="linkedin", url="http://li/1")]
    repos.upsert_posting(other)
    assert len(repos.get_posting(other.id).also_listed) == 1


def test_mark_closed_and_filter():
    j = _job()
    repos.upsert_posting(j)
    repos.mark_closed(j.id)
    assert repos.list_postings(PostingStatus.open) == []
    assert len(repos.list_postings(PostingStatus.closed)) == 1


def test_profile_search_inbox_source_state():
    from companysearcher.domain import Identity, Profile

    repos.save_profile(Profile(identity=Identity(name="X")))
    repos.save_profile(Profile(identity=Identity(name="Y")))
    assert repos.load_profile().identity.name == "Y"
    repos.save_search("s", SearchQuery(keywords=["python"]), "0 9 * * *")
    assert repos.list_searches()[0][1] == "0 9 * * *"
    repos.add_inbox(Notification(kind="info", title="t"))
    assert len(repos.list_inbox(unread_only=True)) == 1
    repos.set_source_state("linkedin", SourceAccessMode.notify_only, reason="403")
    assert repos.get_source_state("linkedin").reason == "403"


def test_tracker_followup_cycle():
    t0 = datetime(2027, 1, 1, tzinfo=UTC)
    app_id = tracker.track("j-1", "Acme", "Dev")
    tracker.set_status(app_id, ApplicationStatus.submitted, now=t0)
    assert tracker.due_followups(t0 + timedelta(days=6)) == []
    due = tracker.due_followups(t0 + timedelta(days=7))
    assert [d.id for d in due] == [app_id]
    tracker.mark_followup_done(app_id, t0 + timedelta(days=7))
    tracker.mark_followup_done(app_id, t0 + timedelta(days=14))
    assert tracker.due_followups(t0 + timedelta(days=30)) == []
    assert tracker.mark_ghosted_if_stale(t0 + timedelta(days=40)) == [app_id]
    assert tracker.funnel() == {"ghosted": 1}
    assert [h.status for h in tracker.history(app_id)][0] == "discovered"


def test_interview_stops_followups():
    t0 = datetime(2027, 1, 1, tzinfo=UTC)
    app_id = tracker.track("j-2", "B", "Dev")
    tracker.set_status(app_id, ApplicationStatus.submitted, now=t0)
    tracker.set_status(app_id, ApplicationStatus.interview, now=t0)
    assert tracker.due_followups(t0 + timedelta(days=30)) == []
