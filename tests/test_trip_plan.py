"""The trip page as days: stops, plan lines, idea buttons (Add to a day / To book only / Not for us), and the
trip box at the top of the morning and evening emails."""

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import trips
from app.cos import cards, emails
from app.db import init_db, session_scope, utcnow
from app.main import app
from app.models import Card, Instruction, Newsletter, Subject, Trip, TripItem, TripStop

FETCH = {"X-Requested-With": "fetch"}


def _wipe(s):
    for model in (Card, Subject, TripItem, TripStop, Trip):
        for obj in s.scalars(select(model)):
            s.delete(obj)
    for r in s.scalars(select(Instruction)):
        s.delete(r)
    for n in s.scalars(select(Newsletter).where(Newsletter.kind.like("cos_%"))):
        s.delete(n)


def _trip(s, start_in: int = 20, days: int = 5) -> Trip:
    start = trips.today() + timedelta(days=start_in)
    trip = Trip(name="Portugal test", destination="Lisbon, Porto", start_date=start, end_date=start + timedelta(days=days - 1))
    s.add(trip)
    s.flush()
    return trip


def _idea(s, trip, title, day=None, needs_booking=False, card=True):
    item = TripItem(trip_id=trip.id, kind="idea", title=title, starts_at=day, source="research",
                    details="Good for the group" + (f" · {trips.NEEDS_BOOKING}" if needs_booking else ""),
                    url="https://example.com/" + title.lower().replace(" ", "-"))
    s.add(item)
    s.flush()
    c = None
    if card:
        actions = ([{"verb": "plan", "label": "Add to trip", "arg": f"{day:%Y-%m-%d}" if day else ""}]
                   + ([{"verb": "tobook", "label": "To book only"}] if needs_booking else [])
                   + [{"verb": "mute", "label": "Not for us"}])
        c = cards.propose(s, key=cards.subject_key("trips", str(trip.id), title), area="trips", kind="fyi", title=title,
                          facts={"city": "Lisbon"}, actions=actions,
                          how={"sources": [item.url], "reasons": ["Not our thing"], "trip_item_id": item.id})
    return item, c


def test_stops_and_days():
    init_db()
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s)
        tid, start = trip.id, trip.start_date
    client.post(f"/trips/{tid}/stops", data={"city": "Lisbon", "start_date": f"{start:%Y-%m-%d}",
                                              "end_date": f"{start + timedelta(days=2):%Y-%m-%d}", "stay": "Alfama"})
    client.post(f"/trips/{tid}/stops", data={"city": "Porto", "start_date": f"{start + timedelta(days=3):%Y-%m-%d}",
                                              "end_date": f"{start + timedelta(days=4):%Y-%m-%d}"})
    client.post(f"/trips/{tid}/plan", data={"day": f"{start:%Y-%m-%d}", "time": "19:30", "title": "Dinner at a tasca"})
    client.post(f"/trips/{tid}/plan", data={"title": "Tile museum"})  # no day yet
    with session_scope() as s:
        trip = s.get(Trip, tid)
        stops = trips.stops_for(s, trip)
        assert [st.city for st in stops] == ["Lisbon", "Porto"] and trips.stop_dates(stops[0]).startswith(f"{start:%b %-d}–")
        # a hotel confirmation fills in the stay on the stop it falls in
        trips.stay_from_hotel(s, trip, trips._Booking(kind="hotel", title="Hotel Ribeira", starts_at=f"{start + timedelta(days=3):%Y-%m-%d}",
                                                      ends_at=f"{start + timedelta(days=5):%Y-%m-%d}", city="Porto"))
        days = trips.days(s, trip)
        assert [d["place"] for d in days] == ["Lisbon", "Lisbon", "Lisbon", "Lisbon → Porto", "Porto"]
        assert days[3]["stay"] == "Hotel Ribeira" and days[0]["stay"] == "Alfama"
        assert [(trips.time_label(r.starts_at), r.title) for r in days[0]["lines"]] == [("7:30 PM", "Dinner at a tasca")]
        museum = s.scalar(select(TripItem).where(TripItem.title == "Tile museum"))
        mid = museum.id
        assert "Lisbon" in trips.stops_text(stops) and museum.kind == "plan" and museum.starts_at is None

    page = client.get(f"/trips/{tid}").text  # opens on the sheet
    assert 'class="route"' in page and 'class="sheet"' in page and "Lisbon → Porto" in page and "Hotel Ribeira" in page
    assert "FROM EMAIL" in page and "Dinner at a tasca" in page and "1 plan line with no day yet" in page
    assert "Ask the board about this trip" in page and "Download CSV" in page
    page = client.get(f"/trips/{tid}?view=days").text
    assert "DAY 1" in page and "Lisbon → Porto" in page and "Dinner at a tasca" in page and "No day yet" in page
    client.post(f"/trip-items/{mid}/move", data={"day": f"{start + timedelta(days=1):%Y-%m-%d}"})
    with session_scope() as s:
        assert s.get(TripItem, mid).starts_at == start + timedelta(days=1)
    for tab in ("book", "ideas", "notes"):
        assert client.get(f"/trips/{tid}?tab={tab}").status_code == 200

    # removing a line works in place, with Undo
    j = client.post(f"/trip-items/{mid}/act", data={"verb": "dismiss"}, headers=FETCH).json()
    assert j["message"] == "Removed." and j["undo"]
    client.post(f"/trip-items/{mid}/act", data={"verb": "undo"}, headers=FETCH)
    with session_scope() as s:
        assert not s.get(TripItem, mid).dismissed
        _wipe(s)


def test_add_to_day_and_to_book():
    """'Add to <day>' puts an idea in the plan; one that needs booking also goes on To book with a reminder."""
    init_db()
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s)
        tid, day = trip.id, trip.start_date + timedelta(days=1)
        fado, fado_card = _idea(s, trip, "Fado night", day=day, needs_booking=True)
        tram, tram_card = _idea(s, trip, "Tram 28 early", day=day)
        pick, _ = _idea(s, trip, "Pastry crawl", card=False)  # a task pick: no card
        ids = fado.id, fado_card.id, tram.id, tram_card.id, pick.id
    fado_id, fado_cid, tram_id, tram_cid, pick_id = ids

    page = client.get(f"/trips/{tid}?view=days").text
    assert "IDEA FOR THIS DAY" in page and "Add to plan" in page and "To book only" in page
    assert "PORTUGAL TEST · PICK A DAY" in page and f'value="{day:%Y-%m-%d}"><input type="hidden" name="back"' in page
    assert f'<button type="submit" role="menuitem" class="sug" title="Fits this day best"><span>{day:%a %b %-d}</span>' in page
    assert f'action="/cards/{fado_cid}/act"' in page  # through the card, so Desk and email agree
    ideas = client.get(f"/trips/{tid}?tab=ideas").text
    assert "Add to plan" in ideas and f'action="/trip-items/{pick_id}/act"' in ideas

    # a plain idea: into the plan on its day
    j = client.post(f"/cards/{tram_cid}/act", data={"verb": "plan", "arg": f"{day:%Y-%m-%d}"}, headers=FETCH).json()
    assert j["message"] == f"Added to {day:%a %b %-d}." and j["undo"] and not j["ask"]
    assert j["line"] == {"day": f"{day:%Y-%m-%d}", "time": "", "title": "Tram 28 early", "tobook": False}

    # one that needs booking: in the plan and on To book, with a reminder in 3 days
    j = client.post(f"/cards/{fado_cid}/act", data={"verb": "plan", "arg": f"{day:%Y-%m-%d}"}, headers=FETCH).json()
    assert "on your To book list too" in j["message"] and j["line"]["tobook"]
    with session_scope() as s:
        trip = s.get(Trip, tid)
        assert s.get(TripItem, fado_id).kind == "plan" and s.get(TripItem, tram_id).kind == "plan"
        book = trips.to_book(s, trip)
        assert [c.title for c in book] == ["Book Fado night"]
        subj = s.get(Subject, book[0].subject_id)
        assert subj.state == "snoozed" and subj.snooze_until.date() == cards.snooze_until("3d", utcnow()).date()
        assert book[0].how["trip_item_id"] == fado_id
        assert [r.title for d in trips.days(s, trip) for r in d["lines"]] == ["Fado night", "Tram 28 early"]
        assert trips.ideas_for(s, trip)[0]["item"].id == pick_id  # the two added ones left Ideas
    assert "Book Fado night" in client.get(f"/trips/{tid}?tab=book").text

    # Undo takes it out of the plan and off To book
    j = client.post(f"/cards/{fado_cid}/act", data={"verb": "undo"}, headers=FETCH).json()
    assert j["message"] == "Undone."
    with session_scope() as s:
        assert s.get(TripItem, fado_id).kind == "idea" and s.get(TripItem, fado_id).starts_at == day
        assert trips.to_book(s, s.get(Trip, tid)) == []
        assert s.scalar(select(Subject).where(Subject.key.like(f"trips:{tid}:book:%"))) is None

    # To book only, on an idea without a card
    j = client.post(f"/trip-items/{pick_id}/act", data={"verb": "tobook"}, headers=FETCH).json()
    assert j["message"].startswith("On your To book list.") and j["line"]["title"] == "" and j["line"]["tobook"]
    with session_scope() as s:
        assert s.get(TripItem, pick_id).kind == "tobook" and [c.title for c in trips.to_book(s, s.get(Trip, tid))] == ["Book Pastry crawl"]
    client.post(f"/trip-items/{pick_id}/act", data={"verb": "undo"}, headers=FETCH)
    with session_scope() as s:
        assert s.get(TripItem, pick_id).kind == "idea" and trips.to_book(s, s.get(Trip, tid)) == []

    # Not for us on a carded idea asks why, like the Desk
    j = client.post(f"/cards/{fado_cid}/act", data={"verb": "mute"}, headers=FETCH).json()
    assert j["ask"] and j["reasons"] == ["Not our thing"]
    with session_scope() as s:
        assert fado_id not in [i["item"].id for i in trips.ideas_for(s, s.get(Trip, tid))]
        _wipe(s)


def test_booked_it_puts_it_in_the_plan_and_desk_row():
    init_db()
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s)
        day = trip.start_date + timedelta(days=2)
        item = TripItem(trip_id=trip.id, kind="event", title="Football match", starts_at=day.replace(hour=20), source="research")
        s.add(item)
        s.flush()
        dec = cards.propose(s, key=cards.subject_key("trips", str(trip.id), "Football match"), area="trips", kind="decision",
                            title="Book football tickets", facts={"book by": f"{trips.today() + timedelta(days=5):%Y-%m-%d}"},
                            actions=[{"verb": "done", "label": "Booked it"}, {"verb": "mute", "label": "Not for us"}],
                            how={"trip_item_id": item.id})
        _, idea = _idea(s, trip, "Sunset at a miradouro", day=trip.start_date)
        iid, did, idea_id = item.id, dec.id, idea.id
    j = client.post(f"/cards/{did}/act", data={"verb": "done"}, headers=FETCH).json()
    assert j["message"] == f"Booked. It's in your plan for {day:%a %b %-d}." and j["line"]["time"] == "8:00 PM"
    with session_scope() as s:
        assert s.get(TripItem, iid).kind == "plan"
        assert cards.confirmation(s, s.get(Card, did)) == j["message"]
    client.post(f"/cards/{did}/act", data={"verb": "undo"}, headers=FETCH)
    with session_scope() as s:
        assert s.get(TripItem, iid).kind == "event"

    # the Desk's Worth knowing row shows "Add to trip ▾", a menu of the trip's days, instead of Done
    worth = client.get("/?tab=worth").text
    first = trips.today() + timedelta(days=20)
    assert "Add to trip" in worth and "PORTUGAL TEST · PICK A DAY" in worth and "To book only" not in worth
    assert f'class="sug" title="Fits this day best"><span>{first:%a %b %-d}</span><small>Day 1</small>' in worth
    assert "No day yet" in worth and f'action="/cards/{idea_id}/act"' in worth
    with session_scope() as s:
        _wipe(s)


def test_trip_box_in_both_emails():
    init_db()
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s, start_in=1, days=4)  # starts tomorrow
        _idea(s, trip, "Ginjinha bar", day=trip.start_date, needs_booking=True)
        book = cards.propose(s, key=cards.subject_key("trips", str(trip.id), "Book a river cruise"), area="trips", kind="decision",
                             title="Book a river cruise", facts={"book by": "2027-01-02"},
                             actions=[{"verb": "done", "label": "Booked it"}, {"verb": "snooze", "label": "Remind me tomorrow", "arg": "1d"},
                                      {"verb": "mute", "label": "Not for us"}], how={"sources": ["https://example.com/cruise"]})
        other = cards.propose(s, key="races:test", area="races", kind="decision", title="Sign up for the 10K",
                              actions=[{"verb": "done", "label": "Done"}])
        s.add(TripItem(trip_id=trip.id, kind="flight", title="TP 218 BOS-LIS", starts_at=trip.start_date.replace(hour=7, minute=5)))
        s.commit()
        book_id, other_id = book.id, other.id

        subject, html = emails.daily(s, send=False)
        assert "Portugal test" in html and "tomorrow" in html and "Trip page" in html
        assert "Book a river cruise" in html and "book by Jan 2" in html and "Booked it" in html
        assert "Ginjinha bar" in html and "Add to trip" in html and "To book only" in html and "Not for us" in html
        assert f"Idea · fits {trip.start_date:%a %b %-d} · needs tickets" in html
        assert "Tomorrow · Day 1" in html and "7:05 AM" in html and "TP 218 BOS-LIS" in html
        assert html.index("Portugal test") < html.index("Sign up for the 10K")  # the box comes first
        assert html.count("Book a river cruise") == 1  # not repeated under Decisions

        nl = emails.morning(s, send=True)
        assert nl is not None and "Ginjinha bar" in nl.html and "Sign up for the 10K" in nl.html
        assert "Tomorrow" not in nl.html  # the morning shows today's plan, and the trip starts tomorrow
        assert s.get(Card, book_id).sent_at is not None and s.get(Card, other_id).sent_at is not None
        # nothing new and no plan for today: no morning email just for the box
        assert emails.morning(s, send=False) is None
        _wipe(s)


def test_older_trip_cards_find_their_item_by_title():
    """Cards made before they carried the item id still work: matched on the trip and title."""
    init_db()
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s)
        day = trip.start_date + timedelta(days=1)
        item, _ = _idea(s, trip, "Old market idea", day=day, card=False)
        c = cards.propose(s, key=cards.subject_key("trips", str(trip.id), "Old market idea"), area="trips", kind="fyi",
                          title="Old market idea", how={"sources": []})
        msg = cards.apply_action(s, c, "plan", f"{day:%Y-%m-%d}")
        assert msg == f"Added to {day:%a %b %-d}." and item.kind == "plan"
        dec = cards.propose(s, key=cards.subject_key("trips", str(trip.id), "Old event"), area="trips", kind="decision",
                            title="Old event", how={})
        ev = TripItem(trip_id=trip.id, kind="event", title="Old event", starts_at=day, source="research")
        s.add(ev)
        s.flush()
        assert cards.apply_action(s, dec, "done").startswith("Booked.") and ev.kind == "plan"
        _wipe(s)
