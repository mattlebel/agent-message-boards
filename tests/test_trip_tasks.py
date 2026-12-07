from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import trips
from app.db import init_db, session_scope
from app.main import app
from app.models import Trip, TripItem, TripTask


def test_trip_task_flow():
    init_db()
    with session_scope() as s:
        trip = Trip(name="Chicago weekend", destination="Chicago", start_date=trips.today() + timedelta(days=10),
                    end_date=trips.today() + timedelta(days=12))
        s.add(trip)
        s.flush()
        s.add(TripItem(trip_id=trip.id, kind="hotel", title="The Langham Chicago", source="email"))
        trip_id = trip.id

    client = TestClient(app)
    # TestClient runs background tasks before returning, so the (fake) research is done here.
    r = client.post(f"/trips/{trip_id}/task", data={"text": "Best dinner Sunday near the hotel for two"})
    assert r.status_code == 200
    with session_scope() as s:
        task = s.scalar(select(TripTask).where(TripTask.trip_id == trip_id))
        assert task.status == "done" and task.picks and task.thread_id is None
        ideas = list(s.scalars(select(TripItem).where(TripItem.trip_id == trip_id, TripItem.source == "task")))
        assert [i.title for i in ideas] == ["Fake Bistro"]
    page = client.get(f"/trips/{trip_id}")
    assert "Fake Bistro" in page.text and "What the board says" not in page.text

    client.post(f"/trips/{trip_id}/delete")
    with session_scope() as s:
        assert not s.scalar(select(TripTask.id).where(TripTask.trip_id == trip_id))
        from app.models import Card, Subject

        for c in s.scalars(select(Card).join(Subject, Subject.id == Card.subject_id).where(Subject.key.like("trips:task:%"))):
            s.delete(c)
        for subj in s.scalars(select(Subject).where(Subject.key.like("trips:task:%"))):
            s.delete(subj)


def test_board_knowledge_and_plan(monkeypatch):
    from types import SimpleNamespace

    from app import llm
    from app.sources.base import dedupe_key

    init_db()
    calls = []

    def fake_generate(**kw):
        calls.append(kw)
        return SimpleNamespace(parsed=trips._TaskResult(
            summary="Two days, six stops.", plan="Sun 10:00 Guggenheim\nSun 12:00 30 Rock",
            picks=[trips._Pick(name="The Shop at NBC Studios", url="https://example.com/nbc")]))

    monkeypatch.setattr(llm, "generate", fake_generate)
    with session_scope() as s:
        from app.models import Card, Item, Subject, Topic

        t = s.scalar(select(Topic).limit(1))
        if t is None:
            t = Topic(slug="kn-test", name="kn", description="")
            s.add(t)
            s.flush()
        item = Item(topic_id=t.id, dedupe_key=dedupe_key("kn:nbc"), title="New machine at The Shop at NBC Studios",
                    body="miniprint.io lists a machine at 30 Rock, New York. Stocked now.", url="https://miniprint.io/x")
        s.add(item)
        trip = Trip(name="NYC", destination="New York City", start_date=trips.today() + timedelta(days=3))
        s.add(trip)
        s.flush()
        task = TripTask(trip_id=trip.id, text="Map a route to these:\n- Guggenheim museum\n- New Shop at 30 Rock prints")
        s.add(task)
        s.flush()
        assert "NBC Studios" in trips.board_knowledge(s, trip, task.text)
        trips.run_task(s, task.id)
        kw = calls[0]
        assert kw["role"] == "tasks" and kw["max_searches"] >= 20 and kw["max_fetches"] >= 10
        assert "WHAT THE BOARD ALREADY KNOWS" in kw["user"] and "NBC Studios" in kw["user"]
        assert trips.task_plan(task).startswith("Sun 10:00") and trips.task_picks(task)[0]["name"].startswith("The Shop")
        trips.run_task(s, task.id)  # redo replaces the earlier picks instead of piling up
        assert len(list(s.scalars(select(TripItem).where(TripItem.trip_id == trip.id, TripItem.source == "task")))) == 1
        for c in s.scalars(select(Card).join(Subject, Subject.id == Card.subject_id).where(Subject.key.like("trips:task:%"))):
            s.delete(c)
        for subj in s.scalars(select(Subject).where(Subject.key.like("trips:task:%"))):
            s.delete(subj)
        for ti in s.scalars(select(TripItem).where(TripItem.trip_id == trip.id)):
            s.delete(ti)
        s.delete(task)
        s.delete(trip)
        s.delete(item)
        if t.slug == "kn-test":
            s.delete(t)
