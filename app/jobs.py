"""Scheduled work. Render runs `python -m app.jobs tick` every 15 minutes; tick decides what's due.

Manual runs: python -m app.jobs cycle | hot | newsletter am|pm | weekly | bootstrap | seed
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import (config, discussion, inbound, ingest, llm, newsletter, personas, settings_store, suggestions,
                 races, strava, travel, triage, trips, wallet)
from app.db import init_db, job_lock, session_scope, utcnow
from app.models import Agent, JobRun

log = logging.getLogger("jobs")


# --- the actual jobs ------------------------------------------------------------------


def alerts_for_pending(session: Session) -> int:
    """Alert-check every item in an urgent topic that hasn't been checked yet; email the real drops."""
    from app.models import Thread

    sent = 0
    for item, decision in triage.check_urgent(session, triage.pending_urgent(session)):
        if _live(session):  # the Chief of Staff sends its own urgent card instead of the old alert
            _cos(session, "urgent_from_alert", item, decision)
            sent += 1
            continue
        thread = session.scalar(select(Thread).where(Thread.item_id == item.id).limit(1))
        if thread is None:
            try:
                thread = discussion.alert_thread(session, item, decision)
            except Exception:
                log.exception("alert thread failed")
                session.rollback()
        newsletter.send_alert(session, item, decision, thread)
        _cos(session, "urgent_from_alert", item, decision)
        sent += 1
    return sent


def alerts_after_manual_fetch() -> None:
    """Run from the web app after "Fetch now"; the next scheduled check covers it if a job is running."""
    with job_lock("tick") as got:
        if got:
            with session_scope() as s:
                alerts_for_pending(s)


def _live(session: Session) -> bool:
    return settings_store.get(session, "cos_mode") == "live"


def _cos(session: Session, fn: str, *args):
    """Hand something to the Chief of Staff when it's on. Never lets it break the old pipeline."""
    from app.cos import leader

    if not leader.active(session):
        return None
    try:
        return getattr(leader, fn)(session, *args)
    except Exception:
        log.exception("chief of staff step %s failed", fn)
        session.rollback()
        return None


def hot(session: Session) -> str:
    new = ingest.run_ingest(session, hot_only=True)
    alerts = alerts_for_pending(session)
    return f"{len(new)} new items, {alerts} alerts"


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
    if not session.scalar(select(Agent.id).limit(1)):
        personas.bootstrap(session)
    inbound.process_pending(session)
    strava.refresh_summary(session)  # recent training goes into the profile every prompt reads
    new = ingest.run_ingest(session)
    new += ebay_digests(session)
    alerts = alerts_for_pending(session)
    scored = triage.triage(session)
    filtered = wallet.check_offers(session)  # business and ineligible card offers never reach the board
    travel.classify_new(session)
    travel.backfill_new_regions(session)  # regions whose archive search hasn't worked yet
    trips.research_due_trips(session)  # ideas and events for upcoming trips
    races.research_due_races(session)  # registration windows, draws, cutoffs
    live = _live(session)
    race_alerts = 0 if live else races.send_alerts(session)  # live: race dates become Chief of Staff cards
    picked, threads, revisited = [], [], 0
    if not live:  # the old board: retired once the Chief of Staff is live
        n = int(settings_store.get(session, "threads_per_cycle"))
        picked = triage.pick_for_discussion(session, n)
        threads = discussion.discuss(session, picked)
        revisited = discussion.revisit(session)
    cos = _cos(session, "cycle") or ""
    return (
        f"{len(new)} new items, {alerts} alerts, {scored} scored, {filtered} card offers filtered, "
        f"{len(picked)} picked, {race_alerts} race alerts, "
        f"{len(threads)} threads, {revisited} revisits{'; ' + cos if cos else ''}, spent today ${llm.spent_today():.2f}"
    )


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


def send_daily(session: Session, edition: str, deliver_at: datetime | None = None) -> str:
    nl = newsletter.build_daily(session, edition)
    if nl is None:
        return "nothing to send"
    scheduled = deliver_at if deliver_at and deliver_at > datetime.now(config.TZ) + timedelta(minutes=1) else None
    newsletter.send_newsletter(session, nl, scheduled_at=scheduled)
    note = getattr(nl, "fact_check_note", "")
    return (f"newsletter {nl.id}: {nl.subject}" + (f" (scheduled {scheduled:%H:%M})" if scheduled else "")
            + (f"; {note}" if note else ""))


def weekly(session: Session) -> str:
    from app.models import TopicSuggestion

    recent = session.scalar(select(func.count(TopicSuggestion.id))
                            .where(TopicSuggestion.created_at >= utcnow() - timedelta(hours=12))) or 0
    if recent:
        return "ideas already generated in the last 12 hours"  # e.g. a manual run; don't email twice
    rows = suggestions.generate(session)
    suggestions.send_weekly(session, rows)
    distilled = suggestions.distill_feedback(session)
    return f"{len(rows)} suggestions, {distilled} agents' notes updated"


# --- bookkeeping ------------------------------------------------------------------------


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
            live = settings_store.get(s, "cos_mode") == "live"
            editions = [] if live else [e for e in ("am", "pm") if e in (settings_store.get(s, "editions") or [])]
        day = now.strftime("%Y-%m-%d")

        for slot in ("am", "pm"):
            start = _at(now, sched[f"cycle_{slot}"])
            if start <= now < start + timedelta(hours=6):
                run_job("cycle", cycle, key=f"cycle:{day}:{slot}")

        for slot in editions:
            deliver = _at(now, sched[f"newsletter_{slot}"])
            # Build up to 20 minutes early and let Resend deliver on the minute.
            if deliver - timedelta(minutes=20) <= now < deliver + timedelta(hours=3):
                run_job("newsletter", send_daily, slot, deliver, key=f"newsletter:{day}:{slot}")

        if live:
            morning_at = _at(now, sched["newsletter_am"])
            if morning_at <= now < morning_at + timedelta(hours=3):
                run_job("cos_morning", cos_morning, key=f"cos-morning:{day}")

        if live and now.weekday() != int(sched["weekly_weekday"]):  # Sunday has the weekly 1:1 instead
            daily_at = _at(now, sched["newsletter_pm"])
            if daily_at <= now < daily_at + timedelta(hours=3):
                run_job("cos_daily", cos_daily, key=f"cos-daily:{day}")

        weekly_at = _at(now, sched["weekly_time"])
        if now.weekday() == int(sched["weekly_weekday"]) and weekly_at <= now < weekly_at + timedelta(hours=6):
            if live:
                run_job("cos_weekly", cos_weekly, key=f"cos-weekly:{now:%G-W%V}")
            else:
                run_job("weekly", weekly, key=f"weekly:{now:%G-W%V}")

        run_hot_quietly()


def run_hot_quietly() -> None:
    """The 15-minute urgent check only shows up in the job log when something happened."""
    try:
        with session_scope() as s:
            new = ingest.run_ingest(s, hot_only=True)
            alerts = alerts_for_pending(s)
            if _live(s):
                from app.cos import emails as cos_emails

                cos_emails.deliver_urgent(s)
            if settings_store.get(s, "app_ideas"):
                from app.cos import ideas as cos_ideas

                cos_ideas.sync(s)  # follow App idea builds on GitHub
        detail, status = f"{len(new)} new items, {alerts} alerts", "ok"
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
        if name == "newsletter":
            return run_job("newsletter", send_daily, args[0] if args else "pm")
        if name == "weekly":
            return run_job("weekly", weekly)
        if name == "bootstrap":
            return run_job("bootstrap", lambda s: f"{len(personas.bootstrap(s))} personas")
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
