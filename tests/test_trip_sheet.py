"""The trip sheet: a row a day (travel, stay with link and cost a night, plan, notes), saved a cell at a time or a day
at a time; the "Add to trip" day menu and the email's "Which day?" page; tonight's hotel in the evening email."""

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import seed, trip_sheet, trips
from app.cos import cards, emails, links
from app.db import session_scope
from app.main import app
from app.models import Card, Instruction, Newsletter, Subject, Trip, TripDay, TripItem, TripStop

FETCH = {"X-Requested-With": "fetch"}


def _wipe(s):
    for model in (Card, Subject, TripItem, TripStop, TripDay, Trip):
        for obj in s.scalars(select(model)):
            s.delete(obj)
    for r in s.scalars(select(Instruction)):
        s.delete(r)
    for n in s.scalars(select(Newsletter).where(Newsletter.kind.like("cos_%"))):
        s.delete(n)
    s.flush()


def _trip(s, start_in=20, days=6):
    start = trips.today() + timedelta(days=start_in)
    trip = Trip(name="Iceland test", destination="Iceland", start_date=start, end_date=start + timedelta(days=days - 1))
    s.add(trip)
    s.flush()
    return trip


def test_cost_is_typed_freely_and_totaled_per_currency():
    assert trip_sheet.parse_cost("$210") == [(210, "$")]
    assert trip_sheet.parse_cost("68000 yen") == [(68000, "¥")]
    assert trip_sheet.parse_cost("25k pts + $50") == [(25000, "pts"), (50, "$")]
    assert trip_sheet.parse_cost("189.50") == [(189.5, "$")]
    assert trip_sheet.parse_cost("free night certificate") is None
    assert trip_sheet.tidy_cost("68000 yen") == "¥68,000" and trip_sheet.tidy_cost("25,000 points") == "25,000 pts"
    assert trip_sheet.tidy_cost("€95") == "€95" and trip_sheet.tidy_cost("free night certificate") == "free night certificate"
    assert trip_sheet.times("$210", 3) == "$630" and trip_sheet.times("free night", 3) == ""
    totals = {}
    trip_sheet.add_totals(totals, "$210", 2)
    trip_sheet.add_totals(totals, "25,000 pts", 4)
    trip_sheet.add_totals(totals, "¥58,000", 1)
    trip_sheet.add_totals(totals, "free night", 1)
    assert trip_sheet.totals_list(totals) == ["$420", "¥58,000", "100,000 pts"]


def test_rows_stays_and_gaps():
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s)  # 6 days: day 1 flying out, nights 2-5 in two cities, day 6 home
        d = [trips._day0(trip.start_date) + timedelta(days=i) for i in range(6)]
        s.add_all([
            TripStop(trip_id=trip.id, city="Reykjavik", start_date=d[1], end_date=d[3], stay="Hotel Borg",
                     stay_url="https://example.com/borg", stay_cost="$240"),
            TripStop(trip_id=trip.id, city="Vik", start_date=d[4], end_date=d[4]),
            TripItem(trip_id=trip.id, kind="flight", title="FI 630 BOS-KEF", starts_at=d[0].replace(hour=20, minute=30),
                     ends_at=d[1].replace(hour=6, minute=15), source="email"),
            TripItem(trip_id=trip.id, kind="plan", title="Blue Lagoon", starts_at=d[2].replace(hour=10), source="manual"),
        ])
        s.add(TripDay(trip_id=trip.id, day=d[2], notes="Swimsuits.\nhttps://example.com/lagoon"))
        s.flush()
        sh = trip_sheet.sheet(s, trip)
        rows = sh["rows"]
        assert [r["place"] for r in rows][:5] == ["Travel to Reykjavik", "Reykjavik", "Reykjavik", "Reykjavik", "Reykjavik → Vik"]
        assert rows[0]["night_note"] == "On the plane" and not rows[0]["gap_stay"]
        assert rows[1]["arrivals"][0].title == "FI 630 BOS-KEF" and not rows[1]["gap_travel"]  # landing counts as travel
        stay = rows[1]["stay"]
        assert (stay["name"], stay["k"], stay["n"], stay["first"], stay["total"]) == ("Hotel Borg", 1, 3, True, "$720")
        assert rows[2]["stay"]["k"] == 2 and not rows[2]["stay"]["first"] and rows[2]["notes"].startswith("Swimsuits.")
        assert [p.title for p in rows[2]["plan"]] == ["Blue Lagoon"]
        assert rows[4]["gap_stay"] == "No hotel yet" and rows[4]["gap_travel"] == "How are you getting to Vik?"
        assert rows[5]["night_note"] == "Last day" and rows[5]["gap_travel"] == "How are you getting home?"
        assert [g["col"] for g in sh["gaps"]] == ["travel", "stay", "travel"]
        assert sh["gaps"][0]["text"].endswith("no travel from Reykjavik to Vik")
        assert sh["totals"] == ["$720"]
        assert sh["count"] == {"nights": 5, "need_hotel": 4, "with_hotel": 3, "legs": 1, "travel_gaps": 2, "plans": 1}
        # the evening email's "Tonight"
        assert trip_sheet.night_stay(s, trip, d[2]) == {"name": "Hotel Borg", "url": "https://example.com/borg", "k": 2,
                                                         "n": 3, "city": "Reykjavik", "flag": ""}
        assert trip_sheet.night_stay(s, trip, d[4])["flag"] == "No hotel yet in Vik"
        assert trip_sheet.night_stay(s, trip, d[0]) is None and trip_sheet.night_stay(s, trip, d[5]) is None
        csv = trip_sheet.csv_text(s, trip)
        assert csv.splitlines()[0] == "Date,Day,Where,Travel,Stay,Stay link,Per night,Plan,Notes"
        assert f"{d[2]:%Y-%m-%d},3,Reykjavik,,Hotel Borg,https://example.com/borg,$240,10:00 AM Blue Lagoon" in csv
        assert "Flight: 8:30 PM FI 630 BOS-KEF" in csv
        _wipe(s)


def test_saving_cells_and_days():
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s)
        tid = trip.id
        d = [trips._day0(trip.start_date) + timedelta(days=i) for i in range(6)]
        iso = [f"{x:%Y-%m-%d}" for x in d]

        # a city typed into an empty Where cell covers the nights picked
        trip_sheet.save_day(s, trip, iso[1], {"s_city": "Reykjavik", "s_last": iso[3]})
        (st,) = trips.stops_for(s, trip)
        assert (st.city, st.start_date, st.end_date, st.stay) == ("Reykjavik", d[1], d[3], "")
        # a hotel for the whole stay, cost tidied, link made a link
        trip_sheet.save_day(s, trip, iso[2], {"s_name": "Hotel Borg", "s_url": "example.com/borg", "s_cost": "240 dollars", "s_scope": "all"})
        assert (st.stay, st.stay_url, st.stay_cost) == ("Hotel Borg", "https://example.com/borg", "$240")
        # "Only this night" splits the stop so one night has its own hotel
        trip_sheet.save_day(s, trip, iso[2], {"s_name": "Ion Adventure", "s_cost": "$410", "s_url": "", "s_scope": "only"})
        stops = trips.stops_for(s, trip)
        assert [(x.start_date, x.end_date, x.stay) for x in stops] == [(d[1], d[1], "Hotel Borg"), (d[2], d[2], "Ion Adventure"),
                                                                     (d[3], d[3], "Hotel Borg")]
        rows = trip_sheet.sheet(s, trip)["rows"]
        assert rows[3]["stay"]["k"] == 1 and rows[3]["stay"]["n"] == 1  # broken up by the other hotel
        # a hotel without a city where there's no stop is an error
        try:
            trip_sheet.save_day(s, trip, iso[4], {"s_name": "Somewhere"})
            raise AssertionError("expected SheetError")
        except trip_sheet.SheetError as e:
            assert "Which city" in str(e)
        # never runs into the next stop
        s.add(TripStop(trip_id=tid, city="Vik", start_date=d[5], end_date=d[5]))
        s.flush()
        trip_sheet.save_day(s, trip, iso[4], {"s_city": "Hella", "s_last": iso[5]})
        assert [(x.city, x.end_date) for x in trips.stops_for(s, trip)][-2:] == [("Hella", d[4]), ("Vik", d[5])]

        # travel: a train that arrives after midnight lands the next day; a blank title removes it
        trip_sheet.save_day(s, trip, iso[4], {"t_count": "1", "t0_id": "", "t0_kind": "bus", "t0_title": "Strætó 51 to Hella",
                                              "t0_time": "22:10", "t0_arrives": "00:40", "t0_url": "bus.example/51"})
        bus = s.scalar(select(TripItem).where(TripItem.title == "Strætó 51 to Hella"))
        assert bus.kind == "bus" and bus.starts_at == d[4].replace(hour=22, minute=10) and bus.ends_at == d[5].replace(minute=40)
        assert bus.url == "https://bus.example/51" and bus.source == "manual"
        assert trip_sheet.sheet(s, trip)["rows"][5]["arrivals"] == [bus]
        trip_sheet.save_day(s, trip, iso[4], {"t_count": "1", "t0_id": str(bus.id), "t0_kind": "bus", "t0_title": ""})
        assert bus.dismissed

        # plan lines: add with a time, edit, clear to take off
        trip_sheet.save_day(s, trip, iso[1], {"p_count": "1", "p0_time": "19:30", "p0_title": "Dinner at Matur og Drykkur"})
        line = s.scalar(select(TripItem).where(TripItem.title == "Dinner at Matur og Drykkur"))
        assert line.kind == "plan" and line.starts_at == d[1].replace(hour=19, minute=30)
        trip_sheet.save_day(s, trip, iso[1], {"p_count": "2", "p0_id": str(line.id), "p0_time": "", "p0_title": "Dinner, Matur og Drykkur",
                                              "p1_time": "", "p1_title": ""})
        assert line.title == "Dinner, Matur og Drykkur" and line.starts_at == d[1]
        trip_sheet.save_day(s, trip, iso[1], {"p_count": "1", "p0_id": str(line.id), "p0_title": ""})
        assert line.dismissed

        # notes
        trip_sheet.save_day(s, trip, iso[0], {"notes": "  Window seats  "})
        assert trip_sheet.sheet(s, trip)["rows"][0]["notes"] == "Window seats"
        trip_sheet.save_day(s, trip, iso[0], {"notes": ""})
        assert trip_sheet.sheet(s, trip)["rows"][0]["notes"] == ""

        # not a day of the trip
        try:
            trip_sheet.save_day(s, trip, f"{d[0] - timedelta(days=1):%Y-%m-%d}", {"notes": "x"})
            raise AssertionError("expected SheetError")
        except trip_sheet.SheetError:
            pass
        _wipe(s)


def test_sheet_pages_and_routes():
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s)
        tid = trip.id
        d = [trips._day0(trip.start_date) + timedelta(days=i) for i in range(6)]
        s.add(TripStop(trip_id=tid, city="Reykjavik", start_date=d[1], end_date=d[4], stay="Hotel Borg", stay_cost="25k pts"))
    iso = [f"{x:%Y-%m-%d}" for x in d]

    page = client.get(f"/trips/{tid}").text
    assert 'class="sheet"' in page and "Click any cell to edit" in page and "Hotel Borg" in page
    assert "night 2 of 4" in page and "100,000 pts for 4" in page and f'id="c-{iso[2]}-notes"' in page
    assert "How are you getting to Reykjavik?" in page and 'class="dcard"' in page  # the phone cards too
    assert f'href="/trips/{tid}/sheet.csv"' in page and 'aria-current="page">Sheet' in page

    # a cell saved in place answers with the sheet redrawn
    j = client.post(f"/trips/{tid}/day/{iso[2]}", data={"cell": "notes", "notes": "Book the Golden Circle tour"}, headers=FETCH).json()
    assert j["message"] == f"Saved {d[2]:%a %b %-d}." and "Book the Golden Circle tour" in j["html"] and j["html"].startswith('{#') is False
    assert "data-sheet" in j["html"]
    # an error stays in the cell
    r = client.post(f"/trips/{tid}/day/{iso[5]}", data={"cell": "stay", "s_name": "Somewhere", "s_url": "", "s_cost": ""}, headers=FETCH)
    assert r.status_code == 400 and "Which city" in r.json()["error"]
    # without the script: posts and comes back to the row
    r = client.post(f"/trips/{tid}/day/{iso[3]}", data={"cell": "plan", "p_count": "1", "p0_title": "Sky Lagoon", "back": f"/trips/{tid}"})
    assert r.status_code == 303 and r.headers["location"] == f"/trips/{tid}"
    r = client.post(f"/trips/{tid}/day/{iso[3]}", data={"cell": "notes", "notes": "x", "back": "https://evil.example/"})
    assert r.headers["location"] == f"/trips/{tid}#d-{iso[3]}"

    # the phone's day form
    day = client.get(f"/trips/{tid}/day/{iso[3]}").text
    assert "Sky Lagoon" in day and "Hotel Borg" in day and 'name="t_count" value="1"' in day and "Only tonight" in day
    assert f"/trips/{tid}/day/{iso[2]}" in day and f"/trips/{tid}/day/{iso[4]}" in day  # previous and next day
    r = client.post(f"/trips/{tid}/day/{iso[3]}", data={
        "cell": "day", "back": f"/trips/{tid}#m-{iso[3]}", "t_count": "1", "t0_id": "", "t0_kind": "car", "t0_title": "Pick up the rental car",
        "t0_time": "09:00", "s_city": "Reykjavik", "s_name": "Hotel Borg", "s_url": "", "s_cost": "25k pts", "s_scope": "all",
        "p_count": "2", "p0_id": "", "p0_title": "", "p1_title": "", "notes": "Gas card"})
    assert r.status_code == 303 and r.headers["location"] == f"/trips/{tid}#m-{iso[3]}"
    assert client.get(f"/trips/{tid}/day/2001-01-01").status_code == 404
    with session_scope() as s:
        car = s.scalar(select(TripItem).where(TripItem.title == "Pick up the rental car"))
        assert car.kind == "car" and trip_sheet.sheet(s, s.get(Trip, tid))["rows"][3]["notes"] == "Gas card"

    csv = client.get(f"/trips/{tid}/sheet.csv")
    assert csv.headers["content-type"].startswith("text/csv") and 'filename="iceland-test.csv"' in csv.headers["content-disposition"]
    assert "Pick up the rental car" in csv.text and "25,000 pts" in csv.text

    days = client.get(f"/trips/{tid}?view=days").text
    assert 'aria-current="page">Day by day' in days and 'class="sheet"' not in days and "CAR" in days
    with session_scope() as s:
        _wipe(s)


def test_tonight_in_the_evening_email():
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s, start_in=-1, days=4)  # started yesterday
        d0 = trips._day0(trip.start_date)
        s.add(TripStop(trip_id=trip.id, city="Reykjavik", start_date=d0, end_date=d0 + timedelta(days=2), stay="Hotel Borg",
                       stay_url="https://example.com/borg"))
        s.flush()
        _, html = emails.daily(s, send=False)
        assert "Tonight" in html and "Hotel Borg" in html and "night 2 of 3" in html and 'href="https://example.com/borg"' in html
        stop = trips.stops_for(s, trip)[0]
        stop.stay = ""
        s.flush()
        _, html = emails.daily(s, send=False)
        assert "No hotel yet in Reykjavik" in html and f"/trips/{trip.id}/day/{trips.today():%Y-%m-%d}" in html
        _, html = emails.morning(s, send=False) or ("", "")
        assert "Tonight" not in html
        _wipe(s)


def test_add_to_trip_from_an_email_picks_the_day():
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s, days=3)
        item = TripItem(trip_id=trip.id, kind="idea", title="Sky Lagoon", source="research", details="Good for the group")
        s.add(item)
        s.flush()
        card = cards.propose(s, key=cards.subject_key("trips", str(trip.id), "Sky Lagoon"), area="trips", kind="fyi",
                             title="Sky Lagoon", actions=[{"verb": "plan", "label": "Add to trip", "arg": ""},
                                                          {"verb": "mute", "label": "Not for us"}],
                             how={"sources": ["https://example.com/sky"], "trip_item_id": item.id})
        cid, iid, start = card.id, item.id, trips._day0(trip.start_date)
        _, html = emails.daily(s, send=False)
        assert "Idea · you pick the day on the board" in html and links.make_token(cid, "pick") in html

    pick = links.make_token(cid, "pick")
    page = client.get(f"/a/{pick}").text
    assert "Add to Iceland test" in page and "Which day?" in page and f"{start:%a %b %-d}" in page and "No day yet" in page
    assert "Open the trip page" in page and "Not for us" in page and "example.com" in page
    assert client.post(f"/a/{pick}").headers["location"] == f"/a/{pick}"  # the page itself changes nothing
    with session_scope() as s:
        assert s.get(Card, cid).status == "open"
    day2 = start + timedelta(days=1)
    r = client.post(f"/a/{links.make_token(cid, 'plan', f'{day2:%Y-%m-%d}')}")
    assert r.status_code == 303
    done = client.get(r.headers["location"]).text
    assert f"Added to {day2:%a %b %-d}." in done and "Undo" in done
    with session_scope() as s:
        assert s.get(TripItem, iid).kind == "plan" and s.get(TripItem, iid).starts_at == day2
    # the email's button again: it says what happened, with Undo
    again = client.get(f"/a/{pick}").text
    assert f"Added to {day2:%a %b %-d}." in again and "Undo" in again and "Which day?" not in again
    with session_scope() as s:
        _wipe(s)


def test_undated_ideas_lose_the_made_up_day():
    with session_scope() as s:
        _wipe(s)
        trip = _trip(s)
        start = trips._day0(trip.start_date)
        guessed = TripItem(trip_id=trip.id, kind="idea", title="Northern lights tour", starts_at=start, source="research")
        event = TripItem(trip_id=trip.id, kind="event", title="Concert at Harpa", starts_at=start, source="research")
        s.add_all([guessed, event])
        s.flush()
        card = cards.propose(s, key=cards.subject_key("trips", str(trip.id), "Northern lights tour"), area="trips", kind="fyi",
                             title="Northern lights tour", how={"trip_item_id": guessed.id},
                             actions=[{"verb": "plan", "label": f"Add to {start:%a %b %-d}", "arg": f"{start:%Y-%m-%d}"},
                                      {"verb": "mute", "label": "Not for us"}])
        result = seed._undated_trip_ideas(s)
        assert result.startswith("1 ideas lost a made-up day; ")
        assert guessed.starts_at is None and event.starts_at == start  # an event's date is real
        assert card.actions[0] == {"verb": "plan", "label": "Add to trip", "arg": ""}
        assert trips.day_menus(s, [card])[card.id]["suggested"] == ""
        _wipe(s)
