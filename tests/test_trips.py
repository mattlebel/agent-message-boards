from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import llm, trips
from app.db import init_db, session_scope, utcnow
from app.main import app
from app.models import InboundEmail, Trip, TripItem


def _cleanup(s):
    for model in (TripItem, Trip, InboundEmail):
        for obj in s.scalars(select(model)):
            s.delete(obj)


def test_trip_address_detection():
    assert trips.is_trip_address(["travel-planning@in.lebel.io"])
    assert trips.is_trip_address(["Matt <trips+japan@in.lebel.io>"])
    assert not trips.is_trip_address(["travel@in.lebel.io", "feeds@in.lebel.io"])


def test_research_timing():
    today = trips.today()
    far = Trip(name="far", start_date=today + timedelta(days=90))
    later = Trip(name="later", start_date=today + timedelta(days=50), last_researched_at=utcnow() - timedelta(days=1))
    soon = Trip(name="soon", start_date=today + timedelta(days=30), last_researched_at=utcnow() - timedelta(hours=11))
    just = Trip(name="just", start_date=today + timedelta(days=30), last_researched_at=utcnow() - timedelta(hours=3))
    past = Trip(name="past", start_date=today - timedelta(days=10), end_date=today - timedelta(days=3))
    assert not trips.research_due(far)
    assert not trips.research_due(later)  # every 3 days from 60 days out
    assert trips.research_due(soon)  # morning and evening in the last 45 days
    assert not trips.research_due(just)
    assert not trips.research_due(past)
    assert trips.research_due(Trip(name="new", start_date=today + timedelta(days=30)))


def test_trips_end_to_end(monkeypatch):
    init_db()
    client = TestClient(app)
    start = (trips.today() + timedelta(days=5)).strftime("%Y-%m-%d")
    end = (trips.today() + timedelta(days=12)).strftime("%Y-%m-%d")
    r = client.post("/trips", data={"name": "Japan in March", "destination": "Tokyo, Kyoto", "start_date": start,
                                    "end_date": end, "flights": "JL7 BOS-NRT"}, follow_redirects=False)
    assert r.status_code == 303
    with session_scope() as s:
        trip = s.scalar(select(Trip).where(Trip.name == "Japan in March"))
        assert trip.last_researched_at is not None  # researched right away

        # A forwarded confirmation lands in the matching trip...
        def sorted_into_trip(**kw):
            return llm.LlmResult(text="", parsed=trips._Sorted(trip_id=trip.id, items=[
                trips._Booking(kind="hotel", title="Park Hyatt Kyoto, 3 nights", starts_at=start,
                               details="Conf ABC123")]))
        monkeypatch.setattr(llm, "generate", sorted_into_trip)
        r = client.post("/webhooks/resend", json={"type": "email.received", "data": {
            "email_id": "trip-1", "from": "Matt", "to": ["travel-planning@in.lebel.io"],
            "subject": "Fwd: Your stay at Park Hyatt Kyoto", "text": "Confirmation ABC123"}})
        assert r.status_code == 200

        # ...and one that fits no trip goes to Unsorted.
        monkeypatch.setattr(llm, "generate", lambda **kw: llm.LlmResult(text="", parsed=trips._Sorted(
            trip_id=0, items=[trips._Booking(kind="flight", title="AA100 JFK-LHR")])))
        client.post("/webhooks/resend", json={"type": "email.received", "data": {
            "email_id": "trip-2", "from": "Matt", "to": ["trips@in.lebel.io"], "subject": "Fwd: London flight",
            "text": "AA100"}})
        monkeypatch.undo()

    with session_scope() as s:
        trip = s.scalar(select(Trip).where(Trip.name == "Japan in March"))
        items = trips.items_for(s, trip)
        assert [b.title for b in items["bookings"]] == ["Park Hyatt Kyoto, 3 nights"]
        loose = trips.unsorted(s)
        assert [u.title for u in loose] == ["AA100 JFK-LHR"]
        loose_id, trip_id = loose[0].id, trip.id
        s.add(TripItem(trip_id=trip.id, kind="event", title="Kyoto Marathon expo", starts_at=trip.start_date,
                       source="research"))

    assert client.get("/trips").status_code == 200
    page = client.get(f"/trips/{trip_id}")  # the sheet: bookings on their days; ideas wait on the Ideas tab
    assert page.status_code == 200 and "Park Hyatt Kyoto" in page.text and "Kyoto Marathon expo" not in page.text
    top = page.text.split('class="sheet"')[0]  # the forwarding address sits under the dates, above the plan
    assert 'Forward bookings to <span><b>travel-planning@in.lebel.io</b>' in top and 'data-copy="travel-planning@in.lebel.io"' in top
    page = client.get(f"/trips/{trip_id}?view=days")
    assert page.status_code == 200 and "Park Hyatt Kyoto" in page.text and "Kyoto Marathon expo" in page.text
    client.post(f"/trip-items/{loose_id}/assign", data={"trip_id": trip_id}, follow_redirects=False)

    with session_scope() as s:
        assert s.get(TripItem, loose_id).trip_id == trip_id
        _cleanup(s)


def test_trip_finds_become_cards(monkeypatch):
    """Research plans for everyone on the trip; things to book ahead become decisions, the rest Worth knowing."""
    from app.cos import leader
    from app.models import Card, Instruction, Subject

    init_db()
    prompts = []

    def fake(**kw):
        prompts.append(kw)
        if kw["purpose"] == "trip_research":
            return llm.LlmResult(text="", parsed=trips._FoundList(items=[
                trips._Found(kind="book", title="Book sumo tickets for a Tokyo day", when="2027-01-12",
                             book_by=(trips.today() + timedelta(days=4)).strftime("%Y-%m-%d"),
                             booking_note="Sold on the official site; weekend seats go first.", city="Tokyo",
                             for_whom="all three", url="https://sumo.example/tickets", why="The tournament overlaps your Tokyo days."),
                trips._Found(kind="idea", title="Kuromon Market for lunch", city="Osaka", for_whom="all three",
                             url="https://kuromon.example", why="Easy walk from Namba."),
                trips._Found(kind="idea", title="Robot show (closed in 2020)", url="https://x.example", why="Fun."),
            ]))
        if kw["purpose"] == "cos_check":  # the check drops the one that can't be true
            return llm.LlmResult(text="", parsed=leader._Checks(checks=[leader._Check(index=2, ok=False, problem="closed")]))
        raise AssertionError(kw["purpose"])

    monkeypatch.setattr(llm, "generate", fake)
    with session_scope() as s:
        s.add(Instruction(text="test-Skip anything with long lines", area="trips"))
        trip = Trip(name="Japan test", destination="Tokyo, Osaka", start_date=trips.today() + timedelta(days=30),
                    end_date=trips.today() + timedelta(days=42), notes="Going with two friends.")
        s.add(trip)
        s.flush()
        assert trips.research(s, trip) == 3  # all three saved on the trip page
        research = prompts[0]
        assert "plan for the whole group" in research["system"] and "test-Skip anything with long lines" in research["system"]
        assert "Going with two friends." in research["user"] and "book ahead" in research["user"]

        rows = list(s.scalars(select(Card).join(Subject, Subject.id == Card.subject_id)
                              .where(Subject.key.like(f"trips:{trip.id}:%")).order_by(Card.id)))
        assert [(c.kind, c.title) for c in rows] == [("decision", "Book sumo tickets for a Tokyo day"),
                                                     ("fyi", "Kuromon Market for lunch")]
        book, idea = rows
        assert [a["label"] for a in book.actions][0] == "Booked it" and book.actions[2]["label"] == "Not for us"
        assert book.actions[1]["label"].startswith("Remind me ") and book.actions[1]["arg"] == book.how["facts"][1].split(": ")[1]
        assert "For all three." in book.body and book.how["sources"] == ["https://sumo.example/tickets"]
        assert book.how["reasons"] == leader.TRIP_REASONS and book.expires_at.strftime("%Y-%m-%d") == "2027-01-12"
        assert idea.actions == [{"verb": "plan", "label": "Add to trip", "arg": ""}, {"verb": "mute", "label": "Not for us"}]
        assert idea.expires_at == trip.end_date and idea.how["trip_item_id"] and book.how["trip_item_id"]

        # the next run doesn't repeat what's already on the trip
        assert trips.research(s, trip) == 0
        for c in rows:
            s.delete(c)
        for subj in s.scalars(select(Subject).where(Subject.key.like(f"trips:{trip.id}:%"))):
            s.delete(subj)
        for r in s.scalars(select(Instruction).where(Instruction.text.like("test-%"))):
            s.delete(r)
        _cleanup(s)


def test_task_answer_is_a_card(monkeypatch):
    from app.models import Card, Subject, TripTask

    init_db()
    with session_scope() as s:
        trip = Trip(name="Live trip", destination="Osaka", start_date=trips.today() + timedelta(days=20))
        s.add(trip)
        s.flush()
        trip_id = trip.id
    client = TestClient(app)
    try:
        client.post(f"/trips/{trip_id}/task", data={"text": "Best ramen near Namba"})
        with session_scope() as s:
            task = s.scalar(select(TripTask).where(TripTask.trip_id == trip_id))
            assert task.status == "done" and task.thread_id is None and task.picks
            card = s.scalar(select(Card).join(Subject, Subject.id == Card.subject_id)
                            .where(Subject.key == f"trips:task:{task.id}").order_by(Card.id.desc()).limit(1))
            assert card is not None and card.title.startswith("Live trip: Best ramen")
        page = client.get(f"/trips/{trip_id}").text
        assert "What the board says" not in page and "the answer comes to your Desk as a card" in page
    finally:
        with session_scope() as s:
            for c in s.scalars(select(Card).join(Subject, Subject.id == Card.subject_id).where(Subject.key.like("trips:task:%"))):
                s.delete(c)
            for subj in s.scalars(select(Subject).where(Subject.key.like("trips:task:%"))):
                s.delete(subj)
            for t in s.scalars(select(TripTask)):
                s.delete(t)
            _cleanup(s)


def test_trip_finds_restart_migration():
    from app.seed import _trip_finds_restart

    init_db()
    with session_scope() as s:
        future = Trip(name="Future", start_date=trips.today() + timedelta(days=30), last_researched_at=utcnow())
        done = Trip(name="Done", start_date=trips.today() - timedelta(days=20), end_date=trips.today() - timedelta(days=15))
        s.add_all([future, done])
        s.flush()
        s.add_all([TripItem(trip_id=future.id, kind="idea", title="old find", source="research"),
                   TripItem(trip_id=future.id, kind="hotel", title="Park Hyatt", source="email"),
                   TripItem(trip_id=future.id, kind="idea", title="from a task", source="task"),
                   TripItem(trip_id=done.id, kind="idea", title="past find", source="research")])
        s.flush()
        assert _trip_finds_restart(s).startswith("1 earlier")
        s.flush()
        left = sorted(t.title for t in s.scalars(select(TripItem)))
        assert left == ["Park Hyatt", "from a task", "past find"] and future.last_researched_at is None
        _cleanup(s)


def test_forwarded_flights_keep_landing_times_and_paid_tickets_go_on_their_day(monkeypatch):
    init_db()
    client = TestClient(app)
    day1 = trips.today() + timedelta(days=5)
    d = lambda n, hm="": (day1 + timedelta(days=n)).strftime("%Y-%m-%d") + (f"T{hm}" if hm else "")
    with session_scope() as s:
        trip = Trip(name="Test trip", destination="Tokyo", start_date=day1, end_date=day1 + timedelta(days=6))
        s.add(trip)
        s.flush()
        trip_id = trip.id
        found = [trips._Booking(kind="flight", title="ZZ12 BOS-NRT", starts_at=d(0, "10:55"), ends_at=d(1, "15:15")),
                 trips._Booking(kind="flight", title="ZZ13 HND-BOS", starts_at=d(5, "16:25"), ends_at=d(5, "15:10")),
                 trips._Booking(kind="flight", title="ZZ14 BOS-JFK", starts_at=d(0, "07:00"), ends_at=d(0)),  # no time
                 trips._Booking(kind="event", booked=True, title="Theme park 1-Day Pass x2", starts_at=d(2),
                                details="Reservation Q12345678, paid"),
                 trips._Booking(kind="event", title="Lantern festival", starts_at=d(3))]
        monkeypatch.setattr(llm, "generate", lambda **kw: llm.LlmResult(text="", parsed=trips._Sorted(
            trip_id=trip_id, items=found)))
        row = InboundEmail(resend_id="t-land", from_addr="a", to_addrs=["trips@in.lebel.io"], subject="Fwd: test")
        s.add(row)
        s.flush()
        assert trips.process_email(s, row, "itinerary") == 5
        monkeypatch.undo()
        got = {i.title: i for i in s.scalars(select(TripItem).where(TripItem.trip_id == trip_id))}
        assert got["ZZ12 BOS-NRT"].ends_at == day1 + timedelta(days=1, hours=15, minutes=15)
        assert got["ZZ13 HND-BOS"].ends_at is not None  # across the date line it lands "before" it leaves
        assert got["ZZ14 BOS-JFK"].ends_at is None  # a date with no time isn't a landing time
        assert got["Theme park 1-Day Pass x2"].kind == "reservation" and got["Lantern festival"].kind == "event"

    page = client.get(f"/trips/{trip_id}").text  # the sheet: when it lands, on the day and the day after
    assert "10:55 AM → 3:15 PM next day" in page and "Arrives 3:15 PM" in page and "4:25 PM → 3:10 PM" in page
    sheet = page.split('class="sheet"')[1]
    assert "Theme park 1-Day Pass x2" in sheet and "Lantern festival" not in sheet
    with session_scope() as s:
        _cleanup(s)


def test_landing_backfill_and_ticket_migration(monkeypatch):
    from app.seed import _email_tickets_on_their_days, _flight_landings

    init_db()
    day1 = trips.today() + timedelta(days=5)
    with session_scope() as s:
        trip = Trip(name="Test trip", destination="Tokyo", start_date=day1, end_date=day1 + timedelta(days=6))
        row = InboundEmail(resend_id="t-back", from_addr="a", to_addrs=["trips@in.lebel.io"], subject="Fwd: eTicket",
                           text="ZZ12 10:55 AM 03:15 PM")
        s.add_all([trip, row])
        s.flush()
        leg = TripItem(trip_id=trip.id, kind="flight", title="ZZ12 BOS-NRT", source="email", inbound_id=row.id,
                       starts_at=day1 + timedelta(hours=10, minutes=55))
        paid = TripItem(trip_id=trip.id, kind="event", title="Museum tickets", details="Reservation A0012345, 2 adults",
                        source="email", starts_at=day1)
        found = TripItem(trip_id=trip.id, kind="event", title="Night market", source="research", details="Reservation X9999")
        unbooked = TripItem(trip_id=trip.id, kind="event", title="Parade", source="email", details="Starts at noon")
        s.add_all([leg, paid, found, unbooked])
        s.flush()
        calls = []

        def reread(**kw):
            calls.append(kw["purpose"])
            return llm.LlmResult(text="", parsed=trips._Sorted(trip_id=trip.id, items=[trips._Booking(
                kind="flight", title="ZZ12 BOS-NRT", starts_at=f"{day1:%Y-%m-%d}T10:55",
                ends_at=f"{day1 + timedelta(days=1):%Y-%m-%d}T15:15")]))
        monkeypatch.setattr(llm, "generate", reread)
        assert _flight_landings(s) == "1 flight now shows when it lands" and calls == ["trip_email"]
        assert leg.ends_at == day1 + timedelta(days=1, hours=15, minutes=15)
        assert _flight_landings(s) == "0 flights now show when they land" and len(calls) == 1  # nothing left to read

        def broken(**kw):
            raise RuntimeError("down")
        leg.ends_at = None
        monkeypatch.setattr(llm, "generate", broken)
        assert _flight_landings(s) is None  # not marked done: it tries again next start
        monkeypatch.undo()

        assert _email_tickets_on_their_days(s) == "1 booked event moved onto its day"
        assert (paid.kind, found.kind, unbooked.kind) == ("reservation", "event", "event")
        _cleanup(s)
