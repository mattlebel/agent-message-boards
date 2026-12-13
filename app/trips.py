"""Planned trips: forwarded confirmations sorted into the right trip, plus researched ideas and events.

Forward anything trip-related to travel-planning@<inbound domain> (or trips@). Claude matches it to a
trip by destination and dates and pulls out the bookings. Unmatched emails wait in "Unsorted".
Upcoming trips get researched (web search) when added, then every few days, and twice a day in the last
45 days. Each find becomes a card: things to book ahead are decisions, ideas and events go to Worth knowing
(so they reach the morning scan and the daily 1:1).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config, llm, style
from app.db import utcnow
from app.models import Trip, TripItem, TripStop

log = logging.getLogger(__name__)

ADDRESSES = {"travel-planning", "trips", "trip"}
BOOKING_KINDS = ("flight", "hotel", "reservation")
TRAVEL_KINDS = ("flight", "train", "car", "bus", "ferry", "travel")  # the trip sheet's Travel column ("travel" = other)
# what shows as a line on a day; trains come from an uploaded plan, the rest of the travel from the trip sheet
LINE_KINDS = BOOKING_KINDS + ("train", "plan", "car", "bus", "ferry", "travel")
TAG_KINDS = BOOKING_KINDS + TRAVEL_KINDS  # lines that show their kind ("FLIGHT", "TRAIN")
KIND_LABELS = {"flight": "Flight", "hotel": "Stay", "reservation": "Booking", "train": "Train", "event": "Event",
               "idea": "Idea", "note": "Note", "plan": "Plan", "tobook": "To book", "car": "Car", "bus": "Bus",
               "ferry": "Ferry", "travel": "Travel"}
PARTS_OF_DAY = ("All day", "Morning", "Afternoon", "Evening", "Night")  # an uploaded line with no time keeps one
NEEDS_BOOKING = "Needs booking"  # in an idea's details: adding it to the plan also puts it on To book


def is_trip_address(addresses: list[str]) -> bool:
    for addr in addresses:
        local = str(addr).split("<")[-1].split("@")[0].lower().strip()
        local = local.split("+", 1)[0]
        if local in ADDRESSES:
            return True
    return False


def today() -> datetime:
    return datetime.now(config.TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)


def upcoming(session: Session, within_days: int | None = None) -> list[Trip]:
    """Trips that haven't ended, soonest first (optionally only those starting within N days)."""
    now = today()
    rows = [t for t in session.scalars(select(Trip)) if (t.end_date or t.start_date or now) >= now]
    if within_days is not None:
        rows = [t for t in rows if t.start_date and t.start_date <= now + timedelta(days=within_days)]
    return sorted(rows, key=lambda t: t.start_date or datetime.max)


def describe(trip: Trip) -> str:
    when = ""
    if trip.start_date:
        when = f"{trip.start_date:%b %-d}" + (f" to {trip.end_date:%b %-d, %Y}" if trip.end_date else f", {trip.start_date:%Y}")
    return f"{trip.name} ({trip.destination}{', ' + when if when else ''})"


def when_label(dt: datetime | None) -> str:
    """'Tue Mar 3, 10:55', or just 'Tue Mar 3' when no time is known."""
    if not dt:
        return ""
    return f"{dt:%a %b %-d}" + (f", {dt:%H:%M}" if (dt.hour, dt.minute) != (0, 0) else "")


def countdown(trip: Trip) -> str:
    if not trip.start_date:
        return ""
    days = (trip.start_date - today()).days
    if days > 1:
        return f"in {days} days"
    if days == 1:
        return "tomorrow"
    if days == 0:
        return "today"
    return "under way" if trip.end_date and trip.end_date >= today() else "done"


# --- forwarded emails --------------------------------------------------------------------------


class _Booking(llm.Lenient):
    kind: str = Field(default="note", description=(
        "flight, hotel, reservation (anything booked or paid for: restaurant, tickets, passes, tours), "
        "event (a dated happening not booked yet), idea or note"))
    booked: bool = Field(default=False, description=(
        "True when the email shows it is booked or paid for: a confirmation or reservation number, tickets, a receipt"))
    title: str = Field(default="", description="Short, e.g. 'JL7 BOS-NRT' or 'Park Hyatt Kyoto, 3 nights'")
    starts_at: str = Field(default="", description="ISO date or date-time it happens or departs, local to the place, if known")
    ends_at: str = Field(default="", description=(
        "For flights: when it lands, as an ISO date-time local to where it lands (often the next day). "
        "For hotels: the check-out date"))
    city: str = Field(default="", description="For hotels: the city, e.g. 'Osaka'")
    details: str = Field(default="", description="The useful specifics in one or two lines: times, confirmation code, address")
    url: str = ""


class _Sorted(llm.Lenient):
    trip_id: int = Field(default=0, description="The matching trip's id, or 0 if it fits none")
    items: list[_Booking] = Field(default_factory=list)


def _read_email(row, text: str, trips: list[Trip]) -> _Sorted:
    listing = "\n".join(f"- id {t.id}: {describe(t)}" for t in trips) or "(no trips yet)"
    return llm.generate(
        purpose="trip_email", role="fast",
        system=("You file travel emails (confirmations, itineraries, tickets, ideas) into the right planned trip "
                "by destination and dates, and pull out what matters. Skip marketing filler."),
        user=f"Planned trips:\n{listing}\n\nEmail subject: {row.subject}\nFrom: {row.from_addr}\n\n{text[:20000]}",
        max_tokens=3000, effort="low", schema=_Sorted, critical=True,
        fake=lambda: _Sorted(trip_id=trips[0].id if trips else 0,
                             items=[_Booking(kind="note", title=row.subject or "Forwarded email")]),
    ).parsed


def _kind(b: _Booking) -> str:
    kind = b.kind if b.kind in ("flight", "hotel", "reservation", "event", "idea", "note") else "note"
    return "reservation" if b.booked and kind in ("event", "idea", "note") else kind  # paid tickets go on their day


def _lands(b: _Booking, departs: datetime | None) -> datetime | None:
    """A flight's landing time, local to where it lands. Across the date line it can read earlier than the
    departure (HND 4:25 PM to EWR 3:15 PM the same day), so only a time more than a day off is dropped."""
    lands = _parse_when(b.ends_at)
    if lands is None or (lands.hour, lands.minute) == (0, 0):
        return None
    if departs is not None and not timedelta(days=-1) <= lands - departs <= timedelta(days=2):
        return None
    return lands


def process_email(session: Session, row, text: str) -> int:
    """File a forwarded email into a trip. Returns how many items were added."""
    trips = upcoming(session)
    sorted_ = _read_email(row, text, trips)
    trip_id = sorted_.trip_id if any(t.id == sorted_.trip_id for t in trips) else None
    added = 0
    for b in sorted_.items[:12]:
        kind, starts = _kind(b), _parse_when(b.starts_at)
        session.add(TripItem(
            trip_id=trip_id, kind=kind, title=b.title[:500] or row.subject,
            details=b.details[:2000], url=b.url if b.url.startswith("http") else "",
            starts_at=starts, ends_at=_lands(b, starts) if kind == "flight" else None,
            source="email", inbound_id=row.id,
        ))
        if kind == "hotel" and trip_id:
            stay_from_hotel(session, session.get(Trip, trip_id), b)
        added += 1
    session.flush()
    return added


def _flight_no(title: str) -> str:
    return (title or "").split(" ")[0].upper()


def fill_landings(session: Session) -> int:
    """Flights filed from a forwarded email before landing times were kept: read each email again for them."""
    from app.models import InboundEmail

    missing: dict[int, list[TripItem]] = {}
    for item in session.scalars(select(TripItem).where(TripItem.source == "email", TripItem.kind == "flight",
                                                       TripItem.ends_at.is_(None), TripItem.inbound_id.is_not(None))):
        missing.setdefault(item.inbound_id, []).append(item)
    filled = 0
    for inbound_id, flights in missing.items():
        row = session.get(InboundEmail, inbound_id)
        if row is None or not row.text:
            continue
        found = [b for b in _read_email(row, row.text, upcoming(session)).items if _kind(b) == "flight"]
        for item in flights:
            b = next((b for b in found if _flight_no(b.title) == _flight_no(item.title)), None) or next(
                (b for b in found if _parse_when(b.starts_at) == item.starts_at), None)
            lands = _lands(b, item.starts_at) if b else None
            if lands:
                item.ends_at = lands
                filled += 1
    session.flush()
    return filled


def stay_from_hotel(session: Session, trip: Trip, b: _Booking) -> TripStop | None:
    """A hotel confirmation fills in where you stay: on the stop it falls in, or as a new stop."""
    start = _parse_when(b.starts_at)
    if trip is None or start is None:
        return None
    night = start.replace(hour=0, minute=0, second=0, microsecond=0)
    out = _parse_when(b.ends_at)
    last = (out.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)) if out else night
    stop = stop_on(stops_for(session, trip), night)
    if stop is None:
        if not b.city.strip():
            return None
        stop = TripStop(trip_id=trip.id, city=b.city.strip()[:120], start_date=night, end_date=max(last, night))
        session.add(stop)
    stop.stay, stop.source = (b.title or "")[:300], "email"
    session.flush()
    return stop


def _parse_when(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "")[:19]).replace(tzinfo=None)
    except ValueError:
        try:
            return datetime.fromisoformat(value.strip()[:10])
        except ValueError:
            return None


# --- research: ideas and events -----------------------------------------------------------------


class _Found(llm.Lenient):
    kind: str = Field(default="idea", description="book (must be booked or bought ahead), event (dated, during the trip) or idea")
    title: str = Field(default="", description="Short card title; for 'book', name the action, e.g. 'Book sumo tickets for a Tokyo day'")
    when: str = Field(default="", description="ISO date it happens, if dated")
    book_by: str = Field(default="", description="For 'book': YYYY-MM-DD to book by (when it sells out, or when booking opens)")
    booking_note: str = Field(default="", description="For 'book': when and where booking opens or closes, from the official page")
    city: str = ""
    for_whom: str = Field(default="", description="Who it suits, e.g. 'all three', 'Kelli and Kathy', 'the owner, solo'")
    url: str = ""
    why: str = Field(default="", description="One plain line on why it fits these travelers")
    needs_booking: bool = Field(default=False, description="For an idea or event: needs a reservation or tickets ahead")


class _FoundList(llm.Lenient):
    items: list[_Found] = Field(default_factory=list)


def research_due(trip: Trip, now: datetime | None = None) -> bool:
    """Every 3 days from 60 days out; in the last 45 days, every cycle (morning and evening) so both emails have
    something new about the trip."""
    now = now or utcnow()
    if not trip.start_date or (trip.end_date or trip.start_date) < today():
        return False
    days_out = (trip.start_date - today()).days
    if days_out > 60:
        return False
    gap = timedelta(hours=10) if days_out <= 45 else timedelta(days=3)
    return trip.last_researched_at is None or trip.last_researched_at <= now - gap + timedelta(hours=1)


TRAVELERS_NOTE = ("The profile below is the owner's. The trip notes say who else is going: plan for the whole group, "
                   "and say who each thing suits. Things only the owner would want (runs, races) are fine, as solo "
                   "outings that fit around the plan.")


def research(session: Session, trip: Trip) -> int:
    """Up to 8 new finds for the trip: things to book ahead, dated events, ideas. With the Chief of Staff on, each
    becomes a card."""
    from app.cos import cards as cos_cards
    from app.wallet import profile_text

    known = [i.title for i in session.scalars(select(TripItem).where(TripItem.trip_id == trip.id))]
    end = trip.end_date or trip.start_date
    rules = cos_cards.rules_text(session)
    booked = items_for(session, trip)["bookings"]
    stops = stops_for(session, trip)
    res = llm.generate(
        purpose="trip_research", role="search",
        system=("You plan an upcoming trip, like a sharp concierge. Use web search. Events must actually happen during "
                "the trip's dates; ideas must fit the travelers and the season. Facts only, with real links. For anything "
                "that has to be booked or bought ahead (tickets that sell out, timed entry, popular restaurants, "
                "ryokan, tours), find when booking opens or closes on the official page. Never put people's names in "
                "search queries. " + style.SELF_EDIT + " Respond with JSON only.\n\n" + TRAVELERS_NOTE
                + "\n\nAbout the owner:\n" + profile_text(session)
                + (f"\n\nThe owner's standing instructions:\n{rules}" if rules else "")),
        user=(f"Trip: {describe(trip)}. Dates: {trip.start_date:%Y-%m-%d} to {end:%Y-%m-%d}. "
              f"Today is {today():%A %Y-%m-%d}.\n"
              + (f"Trip notes (who's going, the plan): {trip.notes}\n" if trip.notes else "")
              + (f"Route, city by night: {stops_text(stops)}. Put each idea in the city where they'll be, and set "
                 "'when' to the day it fits best.\n" if stops else "")
              + (f"Already in the day plan: {plan_text(session, trip, 40)}\n" if plan_text(session, trip, 1) else "")
              + (f"Booked so far: {'; '.join(b.title for b in booked[:12])}\n" if booked else "")
              + (f"Already on the list (don't repeat): {'; '.join(known[:60])}\n" if known else "")
              + "Find up to 8 new things. Lead with anything to book ahead whose window is open or opens before the "
                "trip (kind 'book', with book_by and booking_note). Then events during those dates (festivals, "
                "exhibitions, sports, seasonal things) and ideas that fit the group (food, neighborhoods, shops, day "
                "trips, a run for the owner). "
                'JSON: {"items": [{"kind": "book|event|idea", "title": "...", "when": "YYYY-MM-DD", "book_by": "", '
                '"booking_note": "", "city": "", "for_whom": "", "url": "...", "why": "...", "needs_booking": false}]}'),
        max_tokens=5000, effort="low", schema=_FoundList, web_search=True, max_searches=6, critical=True,
        fake=lambda: _FoundList(items=[]),
    )
    seen = {t.lower() for t in known}
    found: list[_Found] = []
    rows: list[TripItem] = []
    for f in res.parsed.items[:8]:
        if not f.title or f.title.lower() in seen:
            continue
        details = " · ".join(x for x in (f.why, f"Book by {f.book_by}" if f.book_by else "", f.booking_note,
                                         f.city, f"For {f.for_whom}" if f.for_whom else "",
                                         NEEDS_BOOKING if f.needs_booking and f.kind != "book" else "") if x)
        row = TripItem(trip_id=trip.id, kind="event" if f.kind == "event" or (f.kind == "book" and f.when) else "idea",
                       title=f.title[:500], details=details[:1000], url=f.url if f.url.startswith("http") else "",
                       starts_at=fit_day(trip, stops, _idea_when(f, stops), f.city), source="research")
        session.add(row)
        rows.append(row)
        seen.add(f.title.lower())
        found.append(f)
    trip.last_researched_at = utcnow()
    session.commit()
    if found:
        from app.jobs import _cos

        _cos(session, "trip_finds", trip, found, rows)
    return len(found)


def _idea_when(f: _Found, stops: list[TripStop]) -> datetime | None:
    """The day a find happens. An undated idea on a trip with no cities yet has no day (the model tends to put the
    trip's first day); it waits under "Add to trip" for you to pick one."""
    if f.kind == "idea" and not stops:
        return None
    return _parse_when(f.when)


def research_due_trips(session: Session) -> int:
    n = 0
    for trip in upcoming(session):
        if research_due(trip):
            try:
                n += research(session, trip)
            except (llm.LlmError, llm.BudgetExceeded):
                log.exception("trip research failed for %s", trip.id)
                session.rollback()
    return n


# --- pages --------------------------------------------------------------------------------------


def items_for(session: Session, trip: Trip) -> dict[str, list[TripItem]]:
    rows = list(session.scalars(select(TripItem).where(TripItem.trip_id == trip.id, TripItem.dismissed.is_(False))))
    bookings = sorted([r for r in rows if r.kind in BOOKING_KINDS], key=lambda r: r.starts_at or datetime.max)
    events = sorted([r for r in rows if r.kind == "event"], key=lambda r: r.starts_at or datetime.max)
    ideas = [r for r in rows if r.kind == "idea"]
    notes = [r for r in rows if r.kind == "note"]
    return {"bookings": bookings, "events": events, "ideas": ideas, "notes": notes}


# --- the route, the day plan, and what to do with an idea ---------------------------------------------


def _day0(dt: datetime | None) -> datetime | None:
    return dt.replace(hour=0, minute=0, second=0, microsecond=0) if dt else None


def stops_for(session: Session, trip: Trip) -> list[TripStop]:
    return sorted(session.scalars(select(TripStop).where(TripStop.trip_id == trip.id)),
                  key=lambda st: (st.start_date or datetime.max, st.id))


def stop_dates(stop: TripStop) -> str:
    """'Jan 11-12' or 'Jan 15' (the nights there)."""
    if not stop.start_date:
        return ""
    end = stop.end_date or stop.start_date
    if end.date() == stop.start_date.date():
        return f"{stop.start_date:%b %-d}"
    return f"{stop.start_date:%b %-d}–{end:%-d}" if end.month == stop.start_date.month else f"{stop.start_date:%b %-d}–{end:%b %-d}"


def stop_on(stops: list[TripStop], day: datetime) -> TripStop | None:
    d = day.date()
    for st in stops:
        if st.start_date and st.start_date.date() <= d <= (st.end_date or st.start_date).date():
            return st
    return None


def stops_text(stops: list[TripStop]) -> str:
    return "; ".join(f"{stop_dates(st)} {st.city}" + (f" ({st.stay})" if st.stay else "") for st in stops)


def fit_day(trip: Trip, stops: list[TripStop], when: datetime | None, city: str = "") -> datetime | None:
    """The day an idea fits: its own date if it's during the trip, else the first night in its city."""
    start, end = _day0(trip.start_date), _day0(trip.end_date or trip.start_date)
    if when and start and start <= _day0(when) <= end:
        return when
    c = (city or "").lower()
    for st in stops:
        if c and st.start_date and (st.city.lower() in c or c in st.city.lower()):
            return st.start_date
    return None


def plan_lines(session: Session, trip: Trip) -> list[TripItem]:
    """Bookings and plan lines, by time; a line with no time sorts after the timed ones that day."""
    rows = session.scalars(select(TripItem).where(TripItem.trip_id == trip.id, TripItem.dismissed.is_(False),
                                                  TripItem.kind.in_(LINE_KINDS)))
    return sorted(rows, key=lambda r: (r.starts_at is None, _day0(r.starts_at) or datetime.max,
                                       (r.starts_at.hour, r.starts_at.minute) == (0, 0) if r.starts_at else True,
                                       r.starts_at or datetime.max, r.id))


def plan_text(session: Session, trip: Trip, limit: int) -> str:
    rows = [r for r in plan_lines(session, trip) if r.starts_at][:limit]
    return "; ".join(f"{when_label(r.starts_at)} {r.title}" for r in rows)


def time_label(dt: datetime | None) -> str:
    """'7:30 PM', or '' when no time is known."""
    if not dt or (dt.hour, dt.minute) == (0, 0):
        return ""
    return f"{dt:%-I:%M %p}"


def line_time(item: TripItem) -> str:
    """A line's time, or the part of the day an uploaded plan gave it ('All day')."""
    return time_label(item.starts_at) or (item.details if item.source == "plan" and item.details in PARTS_OF_DAY else "")


def place_on(stops: list[TripStop], d: datetime) -> str:
    """Where you are on a day: 'Tokyo', 'Osaka → Hakone', 'Leaving Tokyo', or 'Travel to Tokyo' before the first night."""
    here, before = stop_on(stops, d), stop_on(stops, d - timedelta(days=1))
    if here and before and before.city != here.city:
        return f"{before.city} → {here.city}"
    if here:
        return here.city
    if before:
        return f"Leaving {before.city}"
    first = next((st for st in stops if st.start_date), None)
    if first and d.date() < first.start_date.date():
        return f"Travel to {first.city}"
    return ""


def idea_cards(session: Session, trip: Trip) -> dict:
    """This trip's cards by subject key (latest card per subject)."""
    from app.models import Card, Subject

    subs = list(session.scalars(select(Subject).where(Subject.key.like(f"trips:{trip.id}:%"))))
    by_id = {c.id: c for c in session.scalars(select(Card).where(Card.id.in_([s.last_card_id for s in subs if s.last_card_id] or [0])))}
    return {s.key: by_id[s.last_card_id] for s in subs if s.last_card_id in by_id}


def ideas_for(session: Session, trip: Trip) -> list[dict]:
    """Ideas and events not yet in the plan, each with the card it came with (if any) and the day it fits."""
    from app.cos import cards as cos_cards

    by_key = idea_cards(session, trip)
    start, end = _day0(trip.start_date), _day0(trip.end_date or trip.start_date)
    out = []
    for item in session.scalars(select(TripItem).where(TripItem.trip_id == trip.id, TripItem.dismissed.is_(False),
                                                       TripItem.kind.in_(["idea", "event"])).order_by(TripItem.id.desc())):
        card = by_key.get(cos_cards.subject_key("trips", str(trip.id), item.title))
        if card is not None and (card.kind != "fyi" or card.action_taken in ("mute", "dismiss", "less", "plan", "tobook")):
            continue  # a booking decision lives on To book; a declined idea is gone
        day = _day0(item.starts_at) if item.starts_at and start and start <= _day0(item.starts_at) <= end else None
        out.append({"item": item, "card": card if card is not None and card.status == "open" else None, "day": day,
                    "needs_booking": NEEDS_BOOKING in (item.details or ""),
                    "label": "Add to plan"})
    return out


def trip_for_card(session: Session, card) -> Trip | None:
    """The trip a trip card is about: through its trip item, or its subject key ('trips:<trip id>:...')."""
    from app.models import Subject

    item = session.get(TripItem, (card.how or {}).get("trip_item_id") or 0)
    if item is not None and item.trip_id:
        return session.get(Trip, item.trip_id)
    subj = session.get(Subject, card.subject_id)
    m = re.match(r"trips:(\d+):", subj.key if subj is not None else "")
    return session.get(Trip, int(m.group(1))) if m else None


def day_choices(session: Session, trip: Trip) -> list[dict]:
    """The trip's days for an "Add to trip" menu: 'Mon Jan 11', 'Day 1 · Tokyo'."""
    if not trip.start_date:
        return []
    stops = stops_for(session, trip)
    start, end = _day0(trip.start_date), _day0(trip.end_date or trip.start_date)
    out, d, n = [], start, 1
    while d <= end and n <= 60:
        place = place_on(stops, d) if stops else ""
        out.append({"date": f"{d:%Y-%m-%d}", "label": f"{d:%a %b %-d}", "sub": f"Day {n}" + (f" · {place}" if place else "")})
        d, n = d + timedelta(days=1), n + 1
    return out


def day_menus(session: Session, cards_: list) -> dict[int, dict]:
    """For trip idea cards (they have a "plan" button): the trip and its days, for the "Add to trip" menu."""
    out: dict[int, dict] = {}
    days_by_trip: dict[int, list[dict]] = {}
    for c in cards_:
        plan = next((a for a in c.actions or [] if a.get("verb") == "plan"), None)
        if plan is None or c.status != "open":
            continue
        trip = trip_for_card(session, c)
        if trip is None or not trip.start_date:
            continue
        if trip.id not in days_by_trip:
            days_by_trip[trip.id] = day_choices(session, trip)
        out[c.id] = {"trip": trip, "days": days_by_trip[trip.id], "suggested": plan.get("arg") or ""}
    return out


def to_book(session: Session, trip: Trip) -> list:
    """The To book list: booking decisions for this trip, open or waiting on a reminder."""
    from app.models import Subject

    rows = []
    for key, card in idea_cards(session, trip).items():
        subj = session.get(Subject, card.subject_id)
        if card.kind in ("decision", "urgent") and (card.status == "open" or (subj and subj.state == "snoozed")):
            if key.startswith(f"trips:{trip.id}:task") or key.endswith("week-out"):
                continue
            rows.append(card)
    return sorted(rows, key=lambda c: c.created_at)


def days(session: Session, trip: Trip) -> list[dict]:
    """The trip as days: where you are, what's booked and planned, and ideas that fit that day."""
    if not trip.start_date:
        return []
    start, end = _day0(trip.start_date), _day0(trip.end_date or trip.start_date)
    stops = stops_for(session, trip)
    lines = plan_lines(session, trip)
    ideas = ideas_for(session, trip)
    out = []
    d, n = start, 1
    while d <= end and n <= 60:
        here = stop_on(stops, d)
        out.append({"n": n, "date": d, "place": place_on(stops, d), "stay": here.stay if here else "",
                    "lines": [r for r in lines if r.starts_at and _day0(r.starts_at) == d],
                    "ideas": [i for i in ideas if i["day"] == d]})
        d, n = d + timedelta(days=1), n + 1
    return out


def remind_date(book_by: str = "") -> datetime:
    """When to remind about booking: the book-by date if it's ahead, else in 3 days (9am Eastern, as snoozes are)."""
    from app.cos import cards as cos_cards

    now = utcnow()
    when = _parse_when(book_by)
    if when and when.date() > now.date():
        return when.replace(hour=14, minute=0, second=0, microsecond=0)
    return cos_cards.snooze_until("3d", now)


def booking_reminder(session: Session, trip: Trip, item: TripItem, book_by: str = ""):
    """Put an idea on To book: a booking decision that waits for its reminder before it reaches the Desk."""
    from app.cos import cards as cos_cards
    from app.models import Subject

    remind = remind_date(book_by)
    day = f"Planned for {item.starts_at:%a %b %-d}. " if item.kind == "plan" and item.starts_at else ""
    why = (item.details or "").split(" · ")[0] if item.details else ""
    card = cos_cards.propose(
        session, key=cos_cards.subject_key("trips", str(trip.id), "book", item.title), area="trips", kind="decision",
        title=f"Book {item.title}"[:300], body=(day + why).strip(),
        facts={"trip": trip.name, "item": str(item.id), "day": f"{item.starts_at:%Y-%m-%d}" if item.starts_at else ""},
        actions=[{"verb": "done", "label": "Booked it"}, {"verb": "snooze", "label": "Remind me in 3 days", "arg": "3d"},
                 {"verb": "mute", "label": "Not for us"}],
        how={"why": f"You put it on the To book list for {trip.name}.", "facts": [describe(trip)],
             "sources": [item.url] if item.url else [], "checks": [], "reasons": ["Already booked", "Changed our plans"],
             "trip_item_id": item.id},
        expires_at=item.starts_at or trip.start_date,
    )
    if card is None:
        return None, remind
    subj = session.get(Subject, card.subject_id)
    card.status, card.action_taken, card.acted_at = "acted", "snooze", utcnow()  # on the list now, on the Desk when it's time
    card.undo = {"state": "open", "snooze_until": None}
    subj.state, subj.snooze_until = "snoozed", remind
    session.flush()
    return card, remind


def act_on_idea(session: Session, item: TripItem, verb: str, day: datetime | None = None, book_by: str = "") -> tuple[str, dict]:
    """'Add to <day>' (plan) or 'To book only' (tobook). Returns the confirmation and what Undo needs."""
    trip = session.get(Trip, item.trip_id)
    undo = {"item_id": item.id, "kind": item.kind, "starts_at": item.starts_at.isoformat() if item.starts_at else None}
    if verb == "plan":
        keep_time = item.starts_at and day and _day0(item.starts_at) == day
        item.kind, item.starts_at = "plan", (item.starts_at if keep_time else day)
        msg = f"Added to {day:%a %b %-d}." if day else "Added to your plan. Pick a day for it on the trip page."
        if NEEDS_BOOKING in (item.details or ""):
            card, remind = booking_reminder(session, trip, item, book_by)
            if card is not None:
                undo["book_card_id"] = card.id
                msg += f" It's on your To book list too; I'll remind you to book it {remind:%b %-d}."
    else:
        item.kind = "tobook"
        card, remind = booking_reminder(session, trip, item, book_by)
        if card is not None:
            undo["book_card_id"] = card.id
        msg = f"On your To book list. I'll remind you to book it {remind:%b %-d}."
    session.flush()
    undo["line"] = {"day": f"{item.starts_at:%Y-%m-%d}" if item.kind == "plan" and item.starts_at else "",
                    "time": time_label(item.starts_at) if item.kind == "plan" else "", "title": item.title,
                    "tobook": bool(undo.get("book_card_id"))}
    if item.kind != "plan":
        undo["line"]["title"] = ""  # nothing to show on a day
    return msg, undo


def booked(session: Session, card) -> dict | None:
    """'Booked it' on a trip booking card: the thing goes into the day plan. Returns what Undo needs."""
    from app.models import Subject

    item = (session.get(TripItem, (card.how or {}).get("trip_item_id") or 0)
            or _item_for_key(session, session.get(Subject, card.subject_id), card.title.removeprefix("Reminder: ")))
    trip = session.get(Trip, item.trip_id) if item is not None else None
    if item is None or trip is None or item.dismissed:
        return None
    undo = {"item_id": item.id, "kind": item.kind, "starts_at": item.starts_at.isoformat() if item.starts_at else None}
    item.kind = "plan"
    start, end = _day0(trip.start_date), _day0(trip.end_date or trip.start_date)
    on_trip = bool(item.starts_at and start and start <= _day0(item.starts_at) <= end)
    undo["message"] = (f"Booked. It's in your plan for {item.starts_at:%a %b %-d}." if on_trip
                       else "Booked. It's in your plan; pick a day for it on the trip page.")
    undo["line"] = {"day": f"{item.starts_at:%Y-%m-%d}" if on_trip else "", "time": time_label(item.starts_at) if on_trip else "",
                    "title": item.title, "tobook": False}
    session.flush()
    return undo


def undo_idea(session: Session, undo: dict) -> None:
    """Put an idea back as it was, and take its booking reminder off the list."""
    from app.models import Card, Subject

    item = session.get(TripItem, undo.get("item_id") or 0)
    if item is not None:
        item.kind = undo.get("kind") or "idea"
        item.starts_at = datetime.fromisoformat(undo["starts_at"]) if undo.get("starts_at") else None
        item.dismissed = False
    book = session.get(Card, undo.get("book_card_id") or 0)
    if book is not None:
        subj = session.get(Subject, book.subject_id)
        for c in session.scalars(select(Card).where(Card.subject_id == book.subject_id)):
            session.delete(c)
        if subj is not None:
            session.delete(subj)
    session.flush()


def _item_for_key(session: Session, subj, title: str) -> TripItem | None:
    """The trip item a card is about, for cards made before they carried its id ('trips:<trip id>:<title>')."""
    m = re.match(r"trips:(\d+):", subj.key if subj is not None else "")
    if not m:
        return None
    return session.scalar(select(TripItem).where(TripItem.trip_id == int(m.group(1)), TripItem.title == title[:500],
                                                 TripItem.dismissed.is_(False)).limit(1))


def card_verb(session: Session, card, verb: str, arg: str) -> tuple[str, dict]:
    """A plan / tobook tap on a trip idea's card (Desk, trip page or email)."""
    from app.models import Subject

    subj = session.get(Subject, card.subject_id)
    item = session.get(TripItem, (card.how or {}).get("trip_item_id") or 0) or _item_for_key(session, subj, card.title)
    if item is None:
        return "Done.", {}
    day = _day0(_parse_when(arg)) if arg else None
    return act_on_idea(session, item, verb, day, ((subj.facts if subj else None) or {}).get("book by", ""))


def delete_trip(session: Session, trip: Trip) -> None:
    """A trip and everything on it: items, tasks, stops, day notes, uploaded plans."""
    from app.models import TripDay, TripTask, TripUpload

    for model in (TripItem, TripTask, TripStop, TripDay, TripUpload):
        for row in session.scalars(select(model).where(model.trip_id == trip.id)):
            session.delete(row)
    session.delete(trip)
    session.flush()


def unsorted(session: Session) -> list[TripItem]:
    return list(session.scalars(select(TripItem).where(TripItem.trip_id.is_(None), TripItem.dismissed.is_(False))
                                .order_by(TripItem.id.desc())))


# --- tasks: "go find out X for this trip" -----------------------------------------------------------

class _Pick(llm.Lenient):
    name: str = ""
    kind: str = Field(default="idea", description="idea, or event if it happens at a set time")
    why: str = Field(default="", description="One or two plain sentences: why it fits this request and these people")
    where: str = Field(default="", description="Neighborhood or address, and how far from where they're staying if known")
    when: str = Field(default="", description="YYYY-MM-DD for an event, or opening hours that matter for the request")
    url: str = Field(default="", description="Official site or booking page")


class _TaskResult(llm.Lenient):
    summary: str = Field(default="", description="2-4 plain sentences answering the request directly: the top pick and why")
    plan: str = Field(default="", description=(
        "For a route, schedule or itinerary request: the plan as short lines, one stop per line, in order, "
        "with day and rough time (e.g. 'Sun 10:00 Guggenheim (walk-in, quick)'). Empty for a simple pick list."))
    picks: list[_Pick] = Field(default_factory=list)


def _trip_context(session: Session, trip: Trip) -> str:
    end = trip.end_date or trip.start_date
    lines = [f"Trip: {describe(trip)}."]
    if trip.start_date:
        lines.append(f"Dates: {trip.start_date:%A %Y-%m-%d} to {end:%A %Y-%m-%d}.")
    items = items_for(session, trip)
    if trip.flights:
        lines.append(f"Flights: {trip.flights}")
    for b in items["bookings"]:
        lines.append(f"{KIND_LABELS[b.kind]}: {b.title}" + (f" ({when_label(b.starts_at)})" if b.starts_at else "")
                     + (f". {b.details}" if b.details else ""))
    stops = stops_for(session, trip)
    if stops:
        lines.append(f"Route, city by night: {stops_text(stops)}")
    plan = plan_text(session, trip, 60)
    if plan:
        lines.append(f"Day plan: {plan}")
    from app.models import TripDay

    day_notes = [f"{d.day:%a %b %-d}: {' '.join(d.notes.split())}" for d in session.scalars(
        select(TripDay).where(TripDay.trip_id == trip.id).order_by(TripDay.day)) if d.notes.strip()]
    if day_notes:
        lines.append("The owner's notes by day: " + "; ".join(day_notes)[:3000])
    if trip.notes:
        lines.append(f"The owner's notes for this trip: {trip.notes}")
    return "\n".join(lines)


_STOP = {"Find", "Map", "Ideally", "Near", "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
         "Saturday", "Want", "Something", "Make", "Plan", "Look", "What", "Which", "Where", "When", "With", "That",
         "This", "There", "They", "Some", "Also", "Then", "Just", "Like", "Please", "Help", "Give"}
_ALIASES = {"new york": ["new york", "nyc", "manhattan", "brooklyn", "queens", "bronx"],
            "boston": ["boston", "cambridge", "back bay"], "chicago": ["chicago"], "london": ["london"]}


def _search_terms(trip: Trip, text: str) -> list[str]:
    terms: list[str] = []
    dest = (trip.destination or "").lower()
    for key, names in _ALIASES.items():
        if key in dest:
            terms += names
    terms += [p.strip() for p in dest.split(",") if len(p.strip()) > 3]
    import re

    for words in re.findall(r"(?:[A-Z][\w'&]+(?:\s+(?:are|of|the|at)?\s*[A-Z0-9][\w'&]+)*)", f"{text}\n{trip.notes}"):
        if words.split()[0] not in _STOP and len(words) > 3:
            terms.append(words.lower())
    return list(dict.fromkeys(terms))[:30]


def board_knowledge(session: Session, trip: Trip, text: str, limit: int = 25) -> str:
    """What the board already collected that bears on this trip (e.g. machine locations, events there)."""
    from app.models import Item
    from app.triage import item_brief

    terms = _search_terms(trip, text)
    if not terms:
        return ""
    since = utcnow() - timedelta(days=60)
    hits = []
    for it in session.scalars(select(Item).where(Item.fetched_at >= since)):
        hay = f"{it.title}\n{it.body}".lower()
        n = sum(1 for t in terms if t in hay)
        if n:
            hits.append((n, it.score or 0, it.fetched_at, it))
    hits.sort(key=lambda h: (h[0], h[1], h[2]), reverse=True)
    return "\n\n".join(item_brief(h[3], 500) for h in hits[:limit])


def task_plan(task) -> str:
    """The itinerary, for route/schedule tasks (kept as the first entry of picks)."""
    return next((p["plan"] for p in task.picks or [] if "plan" in p), "")


def task_picks(task) -> list[dict]:
    return [p for p in task.picks or [] if "plan" not in p]


def task_material(task) -> str:
    lines = [task.summary, ""]
    if task_plan(task):
        lines += ["Plan:", task_plan(task), ""]
    for p in task_picks(task):
        lines.append(f"- {p.get('name')}" + (f" ({p.get('where')})" if p.get("where") else "")
                     + (f", {p.get('when')}" if p.get("when") else "") + f": {p.get('why', '')}"
                     + (f" {p.get('url')}" if p.get("url") else ""))
    return "\n".join(lines).strip()


def run_task(session: Session, task_id: int) -> None:
    """Research the task with web search, save the picks to the trip; the answer comes to the Desk as a card."""
    from app.models import TripTask
    from app.wallet import profile_text

    task = session.get(TripTask, task_id)
    trip = session.get(Trip, task.trip_id) if task else None
    if task is None or trip is None:
        return
    # A redo replaces the earlier answer's picks on the trip.
    old = {p.get("name") for p in task_picks(task)}
    if old:
        for ti in session.scalars(select(TripItem).where(TripItem.trip_id == trip.id, TripItem.source == "task",
                                                         TripItem.title.in_(old))):
            session.delete(ti)
    task.thread_id = None  # old answers had a board thread; the board is gone
    task.summary, task.picks = "", []
    task.status, task.error = "working", ""
    session.commit()
    system = ("You do research and planning for an upcoming trip, like a sharp concierge. Use web search "
              "a lot, and fetch the pages that settle the details: official sites, Resy/OpenTable listings, "
              "museum and venue pages, recent news. Check what the request depends on (open on that day, the hours, "
              "price range, lines and purchase limits, distance from where they're staying) for this year's dates. "
              "Recommend only places and events you found. Give real links. Never put people's names in search "
              "queries. Facts only; no hype. Don't describe your research or its limits; if one detail that matters "
              "couldn't be confirmed, say so in a few words inside that pick (e.g. 'confirm Sunday hours'). "
              + style.SELF_EDIT + " Respond with JSON only.\n\n" + TRAVELERS_NOTE
              + "\n\nAbout the owner:\n" + profile_text(session))
    known = board_knowledge(session, trip, task.text)
    user = (f"{_trip_context(session, trip)}\n\nToday is {today():%A %Y-%m-%d}.\n\n"
            + (f"WHAT THE BOARD ALREADY KNOWS (recent items it collected; use these facts and links, and check "
               f"them against current pages):\n{known}\n\n" if known else "")
            + f"THE REQUEST:\n{task.text}\n\n"
            "For a list of options, give the best 3-6. For a route or schedule, cover every stop they listed and "
            "put the order in plan. "
            'JSON: {"summary": "...", "plan": "...", "picks": [{"name": "...", "kind": "idea|event", "why": "...", '
            '"where": "...", "when": "...", "url": "..."}]}')
    try:
        res = llm.generate(
            purpose="trip_task", role="tasks", system=system, user=user, max_tokens=12000, effort="high",
            schema=_TaskResult, web_search=True, max_searches=20, web_fetch=True, max_fetches=12, critical=True,
            fake=lambda: _TaskResult(summary="(fake) Two good options near the hotel.",
                                     picks=[_Pick(name="Fake Bistro", why="Like the places you listed.",
                                                  url="https://example.com/bistro")]),
        )
        result = style.polish(res.parsed, purpose="trip_task", role="tasks", system=system, user=user,
                              critical=True, max_tokens=12000)
    except (llm.LlmError, llm.BudgetExceeded) as e:
        log.exception("trip task %s failed", task_id)
        session.rollback()
        task = session.get(TripTask, task_id)
        task.status, task.error, task.finished_at = "error", str(e)[:500], utcnow()
        session.commit()
        return

    task.summary = result.summary
    task.picks = [p.model_dump() for p in result.picks[:10] if p.name]
    if result.plan.strip():
        task.picks = [{"plan": result.plan.strip()}] + task.picks  # stored with the picks (no extra column)
    for p in result.picks[:10]:
        if not p.name:
            continue
        session.add(TripItem(trip_id=trip.id, kind="event" if p.kind == "event" else "idea", title=p.name[:500],
                             details=" · ".join(x for x in (p.where, p.why) if x)[:1000],
                             url=p.url if p.url.startswith("http") else "", starts_at=_parse_when(p.when),
                             source="task"))
    task.status, task.finished_at = "done", utcnow()
    session.commit()
    from app.jobs import _cos

    _cos(session, "task_card", task, trip)


def tasks_for(session: Session, trip: Trip) -> list:
    from app.models import TripTask

    return list(session.scalars(select(TripTask).where(TripTask.trip_id == trip.id).order_by(TripTask.id.desc())))
