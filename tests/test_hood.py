from datetime import date, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import llm, settings_store
from app.cos import hood, replies
from app.db import session_scope
from app.main import app
from app.models import HoodSnapshot, Newsletter


def _clean(s):
    for model in (Newsletter, HoodSnapshot):
        for row in s.scalars(select(model).where(Newsletter.kind == "cos_hood") if model is Newsletter else select(model)):
            s.delete(row)
    settings_store.set(s, "hood_questions", [])
    settings_store.set(s, "hood_start", settings_store.DEFAULTS["hood_start"])
    s.commit()


def test_which_night_gets_which_episode():
    with session_scope() as s:
        settings_store.set(s, "hood_start", "2026-12-11")  # a Friday
        start = date(2026, 12, 11)
        assert hood.episode_for(s, start - timedelta(days=1)) is None
        assert hood.episode_for(s, start) == 1
        assert hood.episode_for(s, date(2026, 12, 24)) == 14
        assert hood.episode_for(s, date(2026, 12, 25)) is None  # the series is over: Sundays only now
        assert hood.episode_for(s, date(2026, 12, 27)) == 0 and hood.episode_for(s, date(2027, 1, 3)) == 0
        assert hood.essay_night(date(2026, 12, 13)) and not hood.essay_night(date(2026, 12, 14))
        assert all(f and hood._read(f) for _, files, *_ in hood.SYLLABUS for f in files)  # every file exists
        _clean(s)


def test_excerpts_are_checked_word_for_word():
    src = {"app/x.py": 'SYSTEM = ("You check a chief of staff\'s draft cards. Every fact must "\n'
                       '          "come from the material; nothing may break the rules.")\n'
                       "def run(x):\n    return x + 1\n"}
    assert hood.in_source("Every fact must come from the material", src, "app/x.py")  # across a string break
    assert hood.in_source("def run(x):\n    return x + 1", src)
    assert hood.in_source("You check a chief of staff's … nothing may break the rules.", src, "app/x.py")
    assert not hood.in_source("Every fact must come from the web", src, "app/x.py")
    assert not hood.in_source("", src)


def test_a_trace_night_is_written_checked_and_sent(monkeypatch):
    prompts = []
    real = llm.generate

    def spy(**kw):
        if kw.get("purpose") == "hood":
            prompts.append(kw["user"])
        return real(**kw)

    monkeypatch.setattr(llm, "generate", spy)
    with session_scope() as s:
        _clean(s)
        day = hood.today()
        if hood.essay_night(day):
            day = day + timedelta(days=1)
            monkeypatch.setattr(hood, "today", lambda: day)
        settings_store.set(s, "hood_start", day.isoformat())
        settings_store.set(s, "hood_questions", [{"q": "Why one big call for all the cards?", "at": "x"}])
        s.commit()

        done = hood.send(s)
        assert done.startswith("sent episode 1:") and "1 excerpt dropped" in done
        nl = s.scalar(select(Newsletter).where(Newsletter.kind == "cos_hood"))
        assert nl.subject.startswith("Under the hood 1/14: ") and nl.sent_at is not None
        assert "UNDER THE HOOD · 1 OF 14" in nl.html and "The design choice:" in nl.html
        assert "this line is not in any source file" not in nl.html  # the made-up quote was dropped
        assert "1 that didn&#x27;t match was left out" in nl.html
        assert "render.yaml" in nl.html and "app/nope.py" not in nl.html
        # the writer got the syllabus, the source, the numbers and the owner's question
        assert 'episode 1 of 14: "The map: what runs where"' in prompts[-1]
        assert "===== app/jobs.py =====" in prompts[-1] and "Claude calls, last 7 days" in prompts[-1]
        assert "Why one big call for all the cards?" in prompts[-1]
        assert settings_store.get(s, "hood_questions") == []  # answered
        assert s.scalar(select(HoodSnapshot)) is not None  # night one starts the "what changed" baseline
        _clean(s)


def test_a_sunday_essay_and_the_weekly_what_changed(monkeypatch):
    with session_scope() as s:
        _clean(s)
        sunday = date(2026, 12, 13)
        settings_store.set(s, "hood_start", "2026-12-11")
        subject, html, text, info = hood.build(s, day=sunday)
        assert subject.startswith("Under the hood 3/14: ") and info["n"] == 3
        assert "By the numbers" in html and "Try it:" in html and "The design choice" not in html
        assert "<pre" in html  # the real excerpt survives the check

        # after the series: Sundays show what changed since the last snapshot
        s.add(HoodSnapshot(files={"app/x.py": "a\nb\n", "app/gone.py": "x\n"}, commit="abc1234"))
        s.commit()
        monkeypatch.setattr(hood, "_tree", lambda: {"app/x.py": "a\nc\n", "app/new.py": "def f():\n    pass\n"})
        sources, summary = hood.changes(s)
        assert "app/x.py (changed, +1 -1)" in summary and "app/new.py (new" in summary and "app/gone.py (deleted" in summary
        assert "+c" in sources["diff of app/x.py"]
        later = date(2026, 12, 27)
        subject, html, *_ = hood.build(s, day=later)
        assert subject.startswith("Under the hood: what changed this week") and "WHAT CHANGED" in html

        monkeypatch.setattr(hood, "_tree", lambda: {"app/x.py": "a\nb\n", "app/gone.py": "x\n"})
        monkeypatch.setattr(hood, "today", lambda: later)
        assert hood.send(s) == "no code changes this week: nothing sent"
        _clean(s)


def test_a_reply_waits_for_the_next_episode():
    with session_scope() as s:
        _clean(s)
        s.add(Newsletter(kind="cos_hood", subject="Under the hood 2/14: One door to Claude", edition_key="hood-test"))
        s.commit()
        row = SimpleNamespace(subject="Re: Under the hood 2/14: One door to Claude", status="new", error="", items_created=0)
        done = replies.handle(s, row, "How does the budget check work?\n\nOn Fri, the Chief of Staff wrote:\n> old")
        assert done == "saved for the next Under the hood" and row.status == "processed"
        assert [q["q"] for q in settings_store.get(s, "hood_questions")] == ["How does the budget check work?"]
        _clean(s)


def test_settings_row_and_preview():
    client = TestClient(app)
    page = client.get("/settings").text
    assert 'name="sched_hood"' in page and "Preview: Under the hood" in page
    r = client.post("/cos/preview/hood", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings#cos"
    with session_scope() as s:
        assert s.scalar(select(Newsletter).where(Newsletter.kind == "cos_hood")) is None  # a preview isn't kept
        _clean(s)


def test_subject_prefix_times_and_cut_text(monkeypatch):
    from datetime import datetime

    from app.models import JobRun

    assert hood._et(datetime(2026, 12, 11, 11, 1)) == "Fri 6:01 AM"
    assert hood._cut("looked at 7 items, spent today $0.18", 32) == "looked at 7 items, spent today [cut]"
    monkeypatch.setattr(hood, "_fake", lambda n, essay, sources: hood._Episode(
        subject="Under the hood 1/14: The map, what runs where", title="T", closing="c"))
    with session_scope() as s:
        _clean(s)
        s.add(JobRun(job="cycle", key="hood-test-cycle", status="ok", detail="x " * 300, finished_at=datetime(2026, 12, 11, 12, 0)))
        s.commit()
        subject, *_ = hood.build(s, day=date(2026, 12, 11))
        assert subject == "Under the hood 1/14: The map, what runs where"  # not "Under the hood 1/14: Under the hood 1/14: ..."
        assert "(US Eastern)" in hood.numbers(s) and "[cut]" in hood.numbers(s)
        s.delete(s.scalar(select(JobRun).where(JobRun.key == "hood-test-cycle")))
        _clean(s)
