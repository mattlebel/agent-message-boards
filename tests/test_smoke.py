"""End-to-end smoke test with fake model output and no network."""

from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import config, jobs, settings_store, triage
from app.db import init_db, session_scope
from app.main import app
from app.models import InboundEmail, Item, JobRun, Newsletter, Setting, Topic
from app.seed import seed
from app.sources.base import dedupe_key


def _items(s, n_per_topic=3):
    for t in s.scalars(select(Topic)):
        for i in range(n_per_topic):
            s.add(Item(topic_id=t.id, dedupe_key=dedupe_key(f"t:{t.id}:{i}"), url=f"https://example.com/{t.slug}/{i}",
                       title=f"{t.name} news {i}", body="Something happened.", extra={"source_name": "test"}))
    s.commit()


def test_full_flow():
    from app.cos import leader

    init_db()
    with session_scope() as s:
        assert seed(s)
        assert s.scalar(select(func.count(Topic.id))) == 8
        _items(s)
        assert triage.triage(s) > 0
        assert leader.cycle(s).startswith("chief of staff: looked at")
        s.add(Newsletter(kind="cos_daily", subject="Our daily 1:1", html="<p>hi</p>"))

    client = TestClient(app)
    for path in ["/", "/topics", "/newsletters", "/inbox", "/youtube", "/settings", "/reading", "/trips", "/races",
                 "/wallet", "/instructions", "/profile", "/login", "/healthz"]:
        r = client.get(path)
        assert r.status_code == 200, path
    for gone in ["/board", "/agents", "/suggestions", "/changes", "/t/1", "/settings/old-board-archive.zip"]:
        assert client.get(gone, follow_redirects=False).status_code == 404, gone
    assert client.post("/cos/mode", data={"mode": "live"}, follow_redirects=False).status_code in (404, 405)

    with session_scope() as s:
        topic_page = s.scalar(select(Topic).limit(1))
        nl_id = s.scalar(select(Newsletter.id).where(Newsletter.subject == "Our daily 1:1").order_by(Newsletter.id.desc()).limit(1))
    assert client.get(f"/topics/{topic_page.id}").status_code == 200
    page = client.get(f"/newsletters/{nl_id}").text
    assert "Our daily 1:1" in page and "Threads:" not in page

    # New topic via the form.
    r = client.post("/topics", data={"name": "Track miles", "description": "Mile races", "priority": 4},
                    follow_redirects=False)
    assert r.status_code == 303
    with session_scope() as s:
        assert s.scalar(select(Topic).where(Topic.slug == "track-miles")) is not None

    # Add a source via the form.
    r = client.post(f"/topics/{topic_page.id}/sources",
                    data={"kind": "rss", "name": "Test feed", "cfg_url": "https://example.com/feed"},
                    follow_redirects=False)
    assert r.status_code == 303

    # Inbound email webhook (dev mode: unsigned).
    r = client.post("/webhooks/resend", json={
        "type": "email.received",
        "data": {"email_id": "em_1", "from": "Wirecutter <deals@nytimes.com>", "to": ["wirecutter@in.lebel.io"],
                 "subject": "Today's best deals", "text": "AirPods are $99 https://example.com/airpods"},
    })
    assert r.status_code == 200
    with session_scope() as s:
        em = s.scalar(select(InboundEmail).where(InboundEmail.resend_id == "em_1"))
        assert em.status == "processed", em.error
        assert s.get(Topic, em.topic_id).slug == "wirecutter"
        assert em.items_created == 1


def test_settings_page_and_save():
    init_db()
    client = TestClient(app)
    page = client.get("/settings").text
    for words in ("Check everything now", "Check urgent sources now", "Morning scan", "Daily 1:1", "Weekly 1:1",
                  "Checks for new things", "Preview: urgent card", "Writing rules", "Quick jobs", "Web research",
                  "Urgent check", "Reading summaries", "Trip tasks", "Pause everything", 'id="cos"'):
        assert words in page, words
    for gone in ("Write &amp; send", "newsletter_name", "Threads per cycle", "Topic ideas", "Shadow", "personas",
                 "/cos/mode", "edition_"):
        assert gone not in page, gone
    form = {"sched_newsletter_am": "06:15", "sched_newsletter_pm": "19:00", "sched_weekly_weekday": "6",
            "sched_weekly_time": "15:00", "sched_cycle_am": "05:00", "sched_cycle_pm": "18:00",
            "recipients": "a@example.com", "trusted_senders": "", "daily_budget_usd": "4.50",
            "model_leader": "claude-opus-5-5", "model_fast": "claude-haiku-5-5", "style_guide": ""}
    r = client.post("/settings", data=form, follow_redirects=False)
    assert r.status_code == 303
    with session_scope() as s:
        assert settings_store.get(s, "schedule")["newsletter_am"] == "06:15"
        assert settings_store.get(s, "models")["leader"] == "claude-opus-5-5"
        assert settings_store.get(s, "daily_budget_usd") == 4.5
        assert settings_store.get(s, "recipients") == ["a@example.com"]
        assert settings_store.get(s, "paused") is False
        settings_store.set(s, "schedule", settings_store.DEFAULTS["schedule"])
        settings_store.set(s, "models", {})
        settings_store.set(s, "daily_budget_usd", 3.0)
        settings_store.set(s, "recipients", [])
    # A preview goes through the same form and comes back to the emails section.
    r = client.post("/cos/preview/morning", data=form, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings#cos"


def test_old_board_settings_are_removed():
    from app.seed import _retire_old_board_settings

    init_db()
    with session_scope() as s:
        settings_store.set(s, "cos_mode", "live")
        settings_store.set(s, "threads_per_cycle", 4)
        settings_store.set(s, "models", {"posts": "claude-sonnet-5-5", "leader": "claude-opus-5-5"})
        s.flush()
        assert _retire_old_board_settings(s) == "removed 2 old board settings"
        assert s.get(Setting, "cos_mode") is None and s.get(Setting, "threads_per_cycle") is None
        assert settings_store.get(s, "models")["leader"] == "claude-opus-5-5"
        assert "posts" not in s.get(Setting, "models").value
        settings_store.set(s, "models", {})


def test_tick_schedule(monkeypatch):
    init_db()
    calls = []
    monkeypatch.setattr(jobs, "cycle", lambda s: calls.append("cycle") or "ok")
    monkeypatch.setattr(jobs, "cos_morning", lambda s: calls.append("morning") or "ok")
    monkeypatch.setattr(jobs, "cos_daily", lambda s: calls.append("daily") or "ok")
    monkeypatch.setattr(jobs, "cos_weekly", lambda s: calls.append("weekly") or "ok")
    monkeypatch.setattr(jobs, "run_hot_quietly", lambda: calls.append("hot"))
    with session_scope() as s:
        for r in s.scalars(select(JobRun)):
            s.delete(r)

    def at(y, mo, d, h, mi):
        return datetime(y, mo, d, h, mi, tzinfo=config.TZ)

    jobs.tick(at(2026, 10, 18, 5, 0))  # Sunday 5:00 ET: the morning check
    assert calls == ["cycle", "hot"]
    calls.clear()
    jobs.tick(at(2026, 10, 18, 5, 45))
    assert calls == ["hot"]
    calls.clear()
    jobs.tick(at(2026, 10, 18, 6, 0))  # the morning scan
    assert calls == ["morning", "hot"]
    calls.clear()
    jobs.tick(at(2026, 10, 18, 6, 15))  # already done
    assert calls == ["hot"]
    calls.clear()
    jobs.tick(at(2026, 10, 18, 15, 0))  # Sunday afternoon: the weekly 1:1
    assert calls == ["weekly", "hot"]
    calls.clear()
    jobs.tick(at(2026, 10, 18, 18, 0))
    jobs.tick(at(2026, 10, 18, 19, 0))  # no daily 1:1 on Sunday
    assert calls == ["cycle", "hot", "hot"]
    calls.clear()
    jobs.tick(at(2026, 10, 19, 19, 0))  # Monday 7pm: Monday's evening check (still in its window), then the daily 1:1
    assert calls == ["cycle", "daily", "hot"]
    calls.clear()
    with session_scope() as s:
        settings_store.set(s, "paused", True)
    jobs.tick(at(2026, 10, 20, 5, 0))
    assert calls == []
    with session_scope() as s:
        settings_store.set(s, "paused", False)


def test_structured_output_timeout_falls_back_to_plain_json(monkeypatch):
    """'Grammar compilation timed out' asks again for plain JSON instead of failing the step."""
    from types import SimpleNamespace

    from pydantic import BaseModel

    from app import llm

    class Answer(BaseModel):
        ok: bool = False

    def parse(**kw):
        raise Exception("Error code: 400 - {'message': 'Grammar compilation timed out'}")

    monkeypatch.setattr(config, "LLM_FAKE", False)
    monkeypatch.setattr(llm, "client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(parse=parse))))
    resp = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text='{"ok": true}')])
    monkeypatch.setattr(llm, "_create_with_pause_handling", lambda *a: (resp, 0.0))
    init_db()
    res = llm.generate(purpose="t", role="leader", system="s", user="u", schema=Answer, critical=True)
    assert res.parsed.ok is True


def test_cycle_retries_when_chief_of_staff_fails(monkeypatch):
    """A failed Chief of Staff step fails the run, so the next tick in the window runs it again."""
    init_db()
    for name in ("process_pending",):
        monkeypatch.setattr(jobs.inbound, name, lambda s: None)
    monkeypatch.setattr(jobs.strava, "refresh_summary", lambda s: None)
    monkeypatch.setattr(jobs.ingest, "run_ingest", lambda s, **k: [])
    monkeypatch.setattr(jobs, "ebay_digests", lambda s: [])
    monkeypatch.setattr(jobs, "alerts_for_pending", lambda s: 0)
    monkeypatch.setattr(jobs.triage, "triage", lambda s: 0)
    monkeypatch.setattr(jobs.wallet, "check_offers", lambda s: 0)
    for name in ("classify_new", "backfill_new_regions"):
        monkeypatch.setattr(jobs.travel, name, lambda s: None)
    monkeypatch.setattr(jobs.trips, "research_due_trips", lambda s: None)
    monkeypatch.setattr(jobs.races, "research_due_races", lambda s: None)
    results = [None, "chief of staff: looked at 3 items"]
    monkeypatch.setattr(jobs, "_cos", lambda s, fn, *a: results.pop(0))
    monkeypatch.setattr(jobs, "_notify", lambda job: None)
    with session_scope() as s:
        for r in s.scalars(select(JobRun)):
            s.delete(r)
    jobs.run_job("cycle", jobs.cycle, key="cycle:x:pm")
    jobs.run_job("cycle", jobs.cycle, key="cycle:x:pm")
    with session_scope() as s:
        runs = list(s.scalars(select(JobRun).order_by(JobRun.id)))
        assert [r.status for r in runs] == ["error", "ok"]
        assert "will be retried" in runs[0].detail and "chief of staff: looked at 3" in runs[1].detail


def test_old_board_tables_drop_on_dec_10(monkeypatch):
    """Before Dec 10 nothing happens and the migration waits; from Dec 10 the old tables and old emails go."""
    from datetime import date

    from sqlalchemy import inspect, text

    from app import seed as seed_mod
    from app.db import engine

    init_db()
    with session_scope() as s:
        s.execute(text("CREATE TABLE IF NOT EXISTS threads (id INTEGER PRIMARY KEY)"))
        s.add(Newsletter(kind="daily", subject="old board daily", html=""))
        s.add(Newsletter(kind="cos_daily", subject="our daily 1:1 (kept)", html=""))
        applied = [n for n in (settings_store.get(s, "applied_migrations") or []) if n != "2026-12-10-drop-old-board"]
        settings_store.set(s, "applied_migrations", applied)

    monkeypatch.setattr(seed_mod, "_local_today", lambda: date(2026, 12, 9))
    with session_scope() as s:
        assert not any("drop-old-board" in d for d in seed_mod.run_migrations(s))
        assert "2026-12-10-drop-old-board" not in settings_store.get(s, "applied_migrations")
    assert "threads" in inspect(engine).get_table_names()

    monkeypatch.setattr(seed_mod, "_local_today", lambda: date(2026, 12, 10))
    with session_scope() as s:
        assert any("drop-old-board" in d for d in seed_mod.run_migrations(s))
        kinds = {n.kind for n in s.scalars(select(Newsletter))}
        assert "daily" not in kinds and "cos_daily" in kinds
    assert "threads" not in inspect(engine).get_table_names()
