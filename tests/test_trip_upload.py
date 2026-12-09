"""Uploading a trip plan: read it, check it day by day, add what's ticked, Undo; a newer plan is compared with what's
on the trip (new, changed, kept, removed stays removed); a plan uploaded from the Trips list makes the trip."""

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import llm, trip_plans, trips
from app.db import init_db, session_scope, utcnow
from app.main import app
from app.models import Card, Subject, Trip, TripItem, TripStop, TripUpload


def _wipe(s):
    for model in (Card, Subject, TripItem, TripStop, TripUpload, Trip):
        for obj in s.scalars(select(model)):
            s.delete(obj)


def _d(start, n):
    return f"{start + timedelta(days=n):%Y-%m-%d}"


def _plan(start, newer=False):
    """A made-up plan (names and places are samples). The table lists the train twice; it's added once."""
    lines = [
        trip_plans._Line(date=_d(start, 0), time="07:15", kind="flight", title="Boston → Lisbon (TP 218)"),
        trip_plans._Line(date=_d(start, 0), kind="flight", title="TP 218 Boston-Lisbon"),  # the flights table
        trip_plans._Line(date=_d(start, 1), time="08:05", kind="flight", title="Lisbon → Funchal (TP 1689)"),
        trip_plans._Line(date=_d(start, 1), time="11:30", kind="flight", title="Funchal → Lisbon (TP 1690)"),
        trip_plans._Line(date=_d(start, 1), time="16:00", kind="stay", title="Check in, Baixa"),
        trip_plans._Line(date=_d(start, 1), time="7:30 PM", title="Ann: dinner at the market"),
        trip_plans._Line(date=_d(start, 2), part_of_day="all day", title="Sintra day trip"),
        trip_plans._Line(date=_d(start, 3), time="09:10", kind="train", title="Train to Porto (Alfa Pendular 131)"),
        trip_plans._Line(date=_d(start, 3), time="", kind="train", title="Lisbon → Porto, Alfa Pendular 131"),
        trip_plans._Line(date=_d(start, 4), time="19:00" if not newer else "19:30", title="Port tasting in Gaia"),
    ]
    if newer:
        lines = [ln for ln in lines if ln.title != "Sintra day trip"]  # dropped from the new plan: kept on the trip
        lines.append(trip_plans._Line(date=_d(start, 4), time="12:00", title="Francesinha lunch"))
    return trip_plans._Plan(
        name="Portugal in spring", destination="Lisbon, Porto", start_date=_d(start, 0), end_date=_d(start, 5),
        travelers=["Ann", "Bo", "Matt"],
        stops=[trip_plans._Stop(city="Lisbon", first_night=_d(start, 0), last_night=_d(start, 2), stay="Hotel in Baixa"),
               trip_plans._Stop(city="Porto", first_night=_d(start, 3), last_night=_d(start, 4), stay="Ribeira flat")],
        lines=lines, good_to_know=["Bring layers for the evenings.", "Get a Viva Viagem card."])


def _use(monkeypatch, plan):
    monkeypatch.setattr(trip_plans, "_fake_plan", lambda trip: plan)


def test_reading_tidies_the_plan():
    start = trips.today() + timedelta(days=30)
    p = trip_plans.clean(_plan(start), owner="Matt")
    assert p["travelers"] == ["Ann", "Bo", "you"]
    titles = [ln["title"] for ln in p["lines"]]
    assert sum("Alfa Pendular 131" in t for t in titles) == 1  # the train listed twice is added once
    assert sum("TP 218" in t for t in titles) == 1 and sum("Funchal" in t for t in titles) == 2  # a connection isn't
    train = next(ln for ln in p["lines"] if ln["kind"] == "train")
    assert train["time"] == "09:10"  # the copy with the time is kept
    dinner = next(ln for ln in p["lines"] if ln["title"].startswith("Ann:"))
    assert dinner["time"] == "19:30"  # 12-hour times become 24-hour
    sintra = next(ln for ln in p["lines"] if ln["title"] == "Sintra day trip")
    assert (sintra["time"], sintra["part"]) == ("", "All day")
    assert trip_plans.sniff(b"%PDF-1.7 ...") == "application/pdf"
    assert trip_plans.sniff(b"\x89PNG\r\n\x1a\n....") == "image/png"
    assert trip_plans.sniff(b"\xff\xfe\x00bad") is None
    blocks = trip_plans.blocks_for([("application/pdf", b"%PDF-1.7"), ("image/png", b"png")])
    assert [b["type"] for b in blocks] == ["document", "image"]
    assert blocks[0]["source"]["media_type"] == "application/pdf"


def test_attachments_go_before_the_text(monkeypatch):
    sent = {}

    class _Resp:
        stop_reason = "end_turn"
        usage = None
        content = []
        parsed_output = None

    class _Messages:
        def create(self, **kwargs):
            sent.update(kwargs)
            return _Resp()

    class _Client:
        class beta:  # noqa: N801
            messages = _Messages()

    monkeypatch.setattr(llm.config, "LLM_FAKE", False)
    monkeypatch.setattr(llm, "client", lambda: _Client())
    monkeypatch.setattr(llm, "cost_of", lambda *a, **k: 0.0)
    monkeypatch.setattr(llm, "_record", lambda *a, **k: None)
    llm.generate(purpose="t", role="reading", system="s", user="read this", critical=True,
                 attachments=trip_plans.blocks_for([("application/pdf", b"%PDF-1.7")]))
    content = sent["messages"][0]["content"]
    assert content[0]["type"] == "document" and content[-1] == {"type": "text", "text": "read this"}


def test_upload_check_add_and_undo(monkeypatch):
    init_db()
    client = TestClient(app, follow_redirects=False)
    start = trips.today() + timedelta(days=30)
    with session_scope() as s:
        _wipe(s)
        trip = Trip(name="Portugal", destination="Portugal", start_date=start + timedelta(days=1),
                    end_date=start + timedelta(days=6), notes="We like long lunches.")
        s.add(trip)
        s.flush()
        tid = trip.id
        s.add(TripItem(trip_id=tid, kind="plan", title="My own tapas night", starts_at=start + timedelta(days=2, hours=21),
                       source="manual"))
    _use(monkeypatch, _plan(start))

    # Nothing to read, or a file it can't read
    r = client.post(f"/trips/{tid}/plan-upload", data={"text": ""})
    assert r.headers["location"] == f"/trips/{tid}"
    r = client.post(f"/trips/{tid}/plan-upload", files={"files": ("plan.docx", b"PK\x03\x04\xff\xfe", "application/octet-stream")})
    assert r.headers["location"] == f"/trips/{tid}"

    # Reading happens in the background (TestClient runs it before returning); the check step waits for it
    r = client.post(f"/trips/{tid}/plan-upload", files={"files": ("Portugal.pdf", b"%PDF-1.7 /Type /Page /Type /Page", "application/pdf")})
    assert r.status_code == 303 and r.headers["location"].startswith("/trip-uploads/")
    uid = int(r.headers["location"].rsplit("/", 1)[1])
    with session_scope() as s:
        up = s.get(TripUpload, uid)
        assert up.status == "ready" and up.pages == 2 and up.filename == "Portugal.pdf"
    page = client.get(f"/trip-uploads/{uid}").text
    assert "Check your plan" in page and "Sintra day trip" in page and "TRAIN" in page
    assert "Your plan says" in page and "Use " in page  # the dates differ
    assert "Who's going: Ann, Bo and you" in page
    assert "Add 2 stops and 8 lines" in page
    assert "Check and add" in client.get(f"/trips/{tid}").text  # it waits on the trip page too

    # Untick the dinner; use the plan's dates
    with session_scope() as s:
        rv = trip_plans.review(s, s.get(TripUpload, uid))
        dinner = next(r["i"] for r in rv["lines"] if r["title"].startswith("Ann:"))
        keep = [str(r["i"]) for r in rv["lines"] if r["i"] != dinner]
    r = client.post(f"/trip-uploads/{uid}/add", data={"stop": ["0", "1"], "line": keep, "dates": "plan", "who": "1", "notes": "1"})
    assert r.headers["location"] == f"/trips/{tid}"
    with session_scope() as s:
        trip = s.get(Trip, tid)
        assert trip.start_date == start and trip.end_date == start + timedelta(days=5)
        assert "Who's going: Ann, Bo and you." in trip.notes and trip.notes.startswith("We like long lunches.")
        stops = trips.stops_for(s, trip)
        assert [(st.city, st.source) for st in stops] == [("Lisbon", "plan"), ("Porto", "plan")]
        lines = {i.title: i for i in s.scalars(select(TripItem).where(TripItem.trip_id == tid, TripItem.source == "plan"))}
        assert "Ann: dinner at the market" not in lines
        assert lines["Train to Porto (Alfa Pendular 131)"].kind == "train"
        assert lines["Boston → Lisbon (TP 218)"].kind == "flight" and lines["Check in, Baixa"].kind == "hotel"
        assert trips.line_time(lines["Sintra day trip"]) == "All day"
        assert lines["Bring layers for the evenings."].kind == "note"
    page = client.get(f"/trips/{tid}").text
    assert "Added 2 stops and 7 lines from your plan." in page and "Undo" in page
    assert "TRAIN" in page and "All day" in page and "Upload a newer plan" in page

    # Undo takes out exactly what it added and puts the dates and notes back
    client.post(f"/trip-uploads/{uid}/undo")
    with session_scope() as s:
        trip = s.get(Trip, tid)
        assert trip.start_date == start + timedelta(days=1) and trip.notes == "We like long lunches."
        assert not trips.stops_for(s, trip)
        left = [i.title for i in s.scalars(select(TripItem).where(TripItem.trip_id == tid))]
        assert left == ["My own tapas night"]


def test_newer_plan_is_compared(monkeypatch):
    init_db()
    client = TestClient(app, follow_redirects=False)
    start = trips.today() + timedelta(days=30)
    with session_scope() as s:
        _wipe(s)
        trip = Trip(name="Portugal", destination="Portugal", start_date=start, end_date=start + timedelta(days=5))
        s.add(trip)
        s.flush()
        tid = trip.id
    _use(monkeypatch, _plan(start))
    uid = int(client.post(f"/trips/{tid}/plan-upload", data={"text": "the plan"}).headers["location"].rsplit("/", 1)[1])
    with session_scope() as s:
        rv = trip_plans.review(s, s.get(TripUpload, uid))
        everything = {"stop": [str(r["i"]) for r in rv["stops"]], "line": [str(r["i"]) for r in rv["lines"]], "who": "1"}
    client.post(f"/trip-uploads/{uid}/add", data=everything)
    with session_scope() as s:
        flight = s.scalar(select(TripItem).where(TripItem.title == "Boston → Lisbon (TP 218)"))
        flight.dismissed = True  # you took the flight off the trip
        s.add(TripItem(trip_id=tid, kind="plan", title="Fado night", starts_at=start + timedelta(days=4, hours=21), source="manual"))

    _use(monkeypatch, _plan(start, newer=True))
    r = client.post(f"/trips/{tid}/plan-upload", files={"files": ("v2.txt", b"the newer plan", "text/plain")})
    uid2 = int(r.headers["location"].rsplit("/", 1)[1])
    page = client.get(f"/trip-uploads/{uid2}").text
    assert "Check your newer plan" in page
    assert "Francesinha lunch" in page and "NEW" in page
    assert "CHANGED" in page and "7:00 PM → 7:30 PM" in page
    assert "Sintra day trip" in page and "NOT IN NEW PLAN · KEPT" in page
    assert "ALREADY THERE" in page and "STAY REMOVED" in page
    assert "Add 1, update 1" in page
    with session_scope() as s:
        rv = trip_plans.review(s, s.get(TripUpload, uid2))
        assert not rv["who_new"]  # already in the trip notes
        ticked = [str(r["i"]) for r in rv["lines"] if r["status"] in ("new", "changed")]
    client.post(f"/trip-uploads/{uid2}/add", data={"line": ticked})
    with session_scope() as s:
        tasting = s.scalar(select(TripItem).where(TripItem.title == "Port tasting in Gaia"))
        assert (tasting.starts_at.hour, tasting.starts_at.minute) == (19, 30)
        assert s.scalar(select(TripItem).where(TripItem.title == "Sintra day trip")).dismissed is False  # kept
        assert s.scalar(select(TripItem).where(TripItem.title == "Boston → Lisbon (TP 218)")).dismissed is True  # stays removed
        assert s.scalar(select(TripItem).where(TripItem.title == "Fado night")).source == "manual"
        assert s.scalar(select(TripItem).where(TripItem.title == "Francesinha lunch")) is not None
    assert "Added 1 line and updated 1 from your newer plan." in client.get(f"/trips/{tid}").text

    # Only the latest added plan can be undone; undoing it puts the old time back
    client.post(f"/trip-uploads/{uid}/undo")
    with session_scope() as s:
        assert s.get(TripUpload, uid).status == "added"
    client.post(f"/trip-uploads/{uid2}/undo")
    with session_scope() as s:
        tasting = s.scalar(select(TripItem).where(TripItem.title == "Port tasting in Gaia"))
        assert tasting.starts_at.hour == 19 and tasting.starts_at.minute == 0
        assert s.scalar(select(TripItem).where(TripItem.title == "Francesinha lunch")) is None


def test_start_a_trip_from_a_plan(monkeypatch):
    init_db()
    client = TestClient(app, follow_redirects=False)
    start = trips.today() + timedelta(days=40)
    with session_scope() as s:
        _wipe(s)
    _use(monkeypatch, _plan(start))
    assert "Start a trip from a plan" in client.get("/trips").text
    r = client.post("/trip-uploads", files={"files": ("shot.png", b"\x89PNG\r\n\x1a\nxxxx", "image/png")})
    uid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "is ready to check" in client.get("/trips").text
    page = client.get(f"/trip-uploads/{uid}").text
    assert 'name="name" value="Portugal in spring"' in page and "Your plan says" not in page
    with session_scope() as s:
        rv = trip_plans.review(s, s.get(TripUpload, uid))
        data = {"stop": [str(r["i"]) for r in rv["stops"]], "line": [str(r["i"]) for r in rv["lines"]],
                "name": "Portugal with Ann", "destination": "Lisbon, Porto", "who": "1"}
    r = client.post(f"/trip-uploads/{uid}/add", data=data)
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    with session_scope() as s:
        trip = s.get(Trip, tid)
        assert trip.name == "Portugal with Ann" and trip.start_date == start and trip.end_date == start + timedelta(days=5)
        assert len(trips.stops_for(s, trip)) == 2
    r = client.post(f"/trip-uploads/{uid}/undo")
    assert r.headers["location"] == "/trips"
    with session_scope() as s:
        assert s.get(Trip, tid) is None
        assert not list(s.scalars(select(TripItem).where(TripItem.trip_id == tid)))


def test_cancel_and_cut_off_reads(monkeypatch):
    init_db()
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        up = TripUpload(trip_id=None, filename="old.pdf", status="reading",
                        created_at=utcnow() - timedelta(hours=1))
        s.add(up)
        s.flush()
        uid = up.id
    page = client.get(f"/trip-uploads/{uid}").text
    assert "stopped partway" in page and "Try again" in page
    client.post(f"/trip-uploads/{uid}/cancel")
    with session_scope() as s:
        assert s.get(TripUpload, uid).status == "cancelled"
