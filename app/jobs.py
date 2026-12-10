"""Scheduled work. Render runs `python -m app.jobs tick` every 15 minutes; tick decides what's due.

Manual runs: python -m app.jobs cycle | hot | triage | morning | daily | weekly | seed
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import config, inbound, ingest, llm, races, settings_store, strava, travel, triage, trips, wallet
from app.db import init_db, job_lock, session_scope, utcnow
from app.models import JobRun

log = logging.getLogger("jobs")


# --- the actual jobs ------------------------------------------------------------------


def alerts_for_pending(session: Session) -> int:
    """Alert-check every item in an urgent topic that hasn't been checked yet; real drops become urgent cards."""
    sent = 0
    for item, decision in triage.check_urgent(session, triage.pending_urgent(session)):
        if _cos(session, "urgent_from_alert", item, decision) is not None:
            sent += 1
    return sent


def alerts_after_manual_fetch() -> None:
    """Run from the web app after "Fetch now"; the next scheduled check covers it if a job is running."""
    with job_lock("tick") as got:
        if got:
            with session_scope() as s:
                alerts_for_pending(s)


def _cos(session: Session, fn: str, *args):
    """Hand something to the Chief of Staff. A failure there never stops fetching and scoring."""
    from app.cos import leader

    try:
        return getattr(leader, fn)(session, *args)
    except Exception:
        log.exception("chief of staff step %s failed", fn)
        session.rollback()
        return None


def hot(session: Session) -> str:
    new = ingest.run_ingest(session, hot_only=True)
    alerts = alerts_for_pending(session)
    return f"{len(new)} new items, {alerts} urgent"


def ebay_digests(session: Session) -> list:
    """Twice a day: the recent-sales and newest-listings posts for each eBay source."""
    from app.models import Source, Topic
    from app.sources import ebay

    made = []
    for src in session.scalars(select(Source).join(Topic).where(Source.kind == "ebay", Source.active, Topic.active)):
        if not src.last_ok_at:
            continue  # nothing tracked yet
        made += ingest.store_raw(session, src, ebay.build_digests(src))
    session.commit()
    return made


def cycle(session: Session) -> str:
    inbound.process_pending(session)
    strava.refresh_summary(session)  # recent training goes into the profile every prompt reads
    new = ingest.run_ingest(session)
    new += ebay_digests(session)
    alerts = alerts_for_pending(session)
    scored = triage.triage(session)
    filtered = wallet.check_offers(session)  # business and ineligible card offers never reach the Desk
    travel.classify_new(session)
    travel.backfill_new_regions(session)  # regions whose archive search hasn't worked yet
    trips.research_due_trips(session)  # ideas and events for upcoming trips
    races.research_due_races(session)  # registration windows, draws, cutoffs
    cos = _cos(session, "cycle")
    summary = f"{len(new)} new items, {alerts} urgent, {scored} scored, {filtered} card offers filtered"
    if cos is None:
        # Fetching and scoring are saved; failing the run makes the next tick try again (items the Chief of
        # Staff didn't get to stay unseen, so nothing is lost).
        raise RuntimeError(f"{summary}; the Chief of Staff step failed, so this run will be retried")
    return f"{summary}; {cos}, spent today ${llm.spent_today():.2f}"


def cos_morning(session: Session) -> str:
    from app.cos import emails as cos_emails

    nl = cos_emails.morning(session)
    return f"morning scan sent ({nl.id}): {nl.subject}" if nl else "nothing new overnight; no morning email"


def cos_daily(session: Session) -> str:
    from app.cos import emails as cos_emails

    nl = cos_emails.daily(session)
    return f"daily 1:1 sent ({nl.id}): {nl.subject}"


def cos_weekly(session: Session) -> str:
    from app.cos import emails as cos_emails

    nl = cos_emails.weekly(session)
    return f"weekly 1:1 sent ({nl.id})"


# --- bookkeeping ------------------------------------------------------------------------


def cos_hood(session: Session) -> str:
    """Under the hood: tonight's episode on how the board is built."""
    from app.cos import hood

    return hood.send(session)


def run_job(job: str, fn, *args, key: str | None = None) -> str | None:
    """Run fn(session, *args) with a JobRun record. With a key, each slot only runs once."""
    with session_scope() as s:
        if key:
            existing = s.scalar(select(JobRun).where(JobRun.key == key))
            if existing is not None:
                # A slot runs once, but a failed run gets retried (up to 3 attempts in all).
                if existing.status != "error":
                    return None
                failures = s.scalar(select(func.count(JobRun.id)).where(JobRun.key.like(f"{key}:failed:%"))) or 0
                if failures >= 2:
                    return None
                existing.key = f"{key}:failed:{existing.id}"
                s.flush()
        run = JobRun(job=job, key=key)
        s.add(run)
        try:
            s.flush()
        except IntegrityError:
            s.rollback()
            return None
        run_id = run.id
    detail, status = "", "ok"
    try:
        with session_scope() as s:
            detail = fn(s, *args) or ""
    except Exception as e:
        log.exception("job %s failed", job)
        detail, status = f"{type(e).__name__}: {e}", "error"
    with session_scope() as s:
        run = s.get(JobRun, run_id)
        run.status, run.detail, run.finished_at = status, detail[:4000], utcnow()
    log.info("job %s %s: %s", job, status, detail)
    if status == "error":
        _notify(job)
    return detail


def _notify(job: str) -> None:
    """Email the owner when a job has failed twice in a row (at most once per 12 hours per job)."""
    from app import ops

    try:
        with session_scope() as s:
            ops.notify_if_failing(s, job)
    except Exception:
        log.exception("failure notification failed")


def _at(day: datetime, hhmm: str) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def tick(now: datetime | None = None) -> None:
    now = now or datetime.now(config.TZ)
    with job_lock("tick") as got:
        if not got:
            log.info("another job is running; skipping this tick")
            return
        with session_scope() as s:
            if settings_store.get(s, "paused"):
                log.info("paused")
                return
            sched = settings_store.get(s, "schedule")
        day = now.strftime("%Y-%m-%d")

        for slot in ("am", "pm"):
            start = _at(now, sched[f"cycle_{slot}"])
            if start <= now < start + timedelta(hours=6):
                run_job("cycle", cycle, key=f"cycle:{day}:{slot}")

        # The schedule keys keep their old names: newsletter_am is the morning scan, newsletter_pm the daily 1:1.
        morning_at = _at(now, sched["newsletter_am"])
        if morning_at <= now < morning_at + timedelta(hours=3):
            run_job("cos_morning", cos_morning, key=f"cos-morning:{day}")

        sunday = now.weekday() == int(sched["weekly_weekday"])
        daily_at = _at(now, sched["newsletter_pm"])
        if not sunday and daily_at <= now < daily_at + timedelta(hours=3):  # Sunday has the weekly 1:1 instead
            run_job("cos_daily", cos_daily, key=f"cos-daily:{day}")

        weekly_at = _at(now, sched["weekly_time"])
        if sunday and weekly_at <= now < weekly_at + timedelta(hours=6):
            run_job("cos_weekly", cos_weekly, key=f"cos-weekly:{now:%G-W%V}")

        hood_at = _at(now, sched["hood"])
        if hood_at <= now < hood_at + timedelta(hours=3):
            run_job("cos_hood", cos_hood, key=f"cos-hood:{day}")

        run_hot_quietly()


def run_hot_quietly() -> None:
    """The 15-minute urgent check only shows up in the job log when something happened."""
    try:
        with session_scope() as s:
            new = ingest.run_ingest(s, hot_only=True)
            alerts = alerts_for_pending(s)
            from app.cos import emails as cos_emails

            cos_emails.deliver_urgent(s)
        detail, status = f"{len(new)} new items, {alerts} urgent", "ok"
        if not new and not alerts:
            return
    except Exception as e:
        log.exception("hot check failed")
        detail, status = f"{type(e).__name__}: {e}", "error"
    with session_scope() as s:
        s.add(JobRun(job="hot", status=status, detail=detail[:4000], finished_at=utcnow()))
    if status == "error":
        _notify("hot")


def run_named(name: str, *args) -> str | None:
    """Manual runs from the admin page or the command line."""
    with job_lock("tick") as got:
        if not got:
            return "Another job is running. Try again in a few minutes."
        if name == "cycle":
            return run_job("cycle", cycle)
        if name == "hot":
            return run_job("hot", hot)
        if name == "morning":
            return run_job("cos_morning", cos_morning)
        if name == "daily":
            return run_job("cos_daily", cos_daily)
        if name == "weekly":
            return run_job("cos_weekly", cos_weekly)
        if name == "hood":
            return run_job("cos_hood", cos_hood)
        if name == "triage":
            return run_job("triage", lambda s: f"{triage.triage(s)} scored")
        raise ValueError(f"unknown job {name}")


def main(argv: list[str]) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    from app.seed import run_migrations, seed

    with session_scope() as s:
        seed(s)
        run_migrations(s)
    cmd = argv[1] if len(argv) > 1 else "tick"
    if cmd == "tick":
        tick()
    elif cmd == "seed":
        pass
    else:
        print(run_named(cmd, *argv[2:]))


if __name__ == "__main__":
    main(sys.argv)
