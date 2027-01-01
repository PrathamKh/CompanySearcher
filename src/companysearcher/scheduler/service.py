from contextlib import contextmanager
from datetime import UTC

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from tzlocal import get_localzone

from companysearcher.domain import Notification
from companysearcher.notify.channels import digest, reminders, send
from companysearcher.pipeline.scan import EXPECTED, error_text, lock, run
from companysearcher.storage import repos
from companysearcher.storage.db import SavedSearchRow, get_engine, select, session_scope, utcnow


def execute(name: str) -> None:
    for saved, _, query in repos.list_searches():
        if saved == name:
            try:
                run(query, name)
            except EXPECTED as exc:
                send(
                    Notification(
                        kind="run_failed", title=f"Scan failed: {name}", body=error_text(exc)
                    )
                )


def maintain() -> None:
    with lock("reminders"):
        reminders()
        digest()


def sync(scheduler: BackgroundScheduler) -> None:
    searches = {n: c for n, c, _ in repos.list_searches()}
    for job in scheduler.get_jobs():
        if job.id.startswith("search:") and job.id[7:] not in searches:
            scheduler.remove_job(job.id)
    for name, cron in searches.items():
        key = "search:" + name
        current = scheduler.get_job(key)
        if current and current.name == cron:
            continue
        trigger = CronTrigger.from_crontab(cron, timezone=get_localzone())
        scheduler.add_job(execute, trigger, id=key, name=cron, args=[name], replace_existing=True)


def catch_up() -> None:
    now = utcnow()
    with session_scope() as s:
        rows = s.exec(select(SavedSearchRow).where(SavedSearchRow.enabled)).all()
    for row in rows:
        start = (
            row.last_run.replace(tzinfo=UTC)
            if row.last_run
            else now.astimezone(get_localzone()).replace(hour=0, minute=0, second=0, microsecond=0)
        )
        trigger = CronTrigger.from_crontab(row.cron, timezone=get_localzone())
        due = trigger.get_next_fire_time(start if row.last_run else None, start)
        if due and due <= now:
            execute(row.name)
    maintain()


@contextmanager
def running():
    from apscheduler.executors.pool import ThreadPoolExecutor

    with lock("scheduler"):
        scheduler = BackgroundScheduler(
            jobstores={"default": SQLAlchemyJobStore(engine=get_engine())},
            executors={"default": ThreadPoolExecutor(1)},
            job_defaults={"coalesce": True, "misfire_grace_time": None, "max_instances": 1},
        )
        scheduler.start(paused=True)
        try:
            sync(scheduler)
            if not scheduler.get_job("maintenance"):
                scheduler.add_job(maintain, "cron", hour=18, minute=0, id="maintenance")
            scheduler.resume()
            yield scheduler
        finally:
            scheduler.shutdown()
