"""The trip sheet: the trip as one row a day, the way you'd plan it in a spreadsheet.

Columns: Day, Where (the city you sleep in), Travel (flights, trains, cars, buses, ferries), Stay (the hotel, with
its link), Per night (what it costs, as typed: "$210", "¥68,000", "25k pts"), Plan (the day's timed lines) and Notes.

A hotel is entered once for the stay: it lives on the trip's stops (TripStop.stay, stay_url, stay_cost), and the
nights after the first say "night 2 of 4". "Only this night" splits a stop so one night can have its own hotel.
Travel and plan lines are TripItems on their day; notes are TripDay rows. Totals add up each currency on its own
(nothing is converted). The sheet flags gaps: a night with no hotel, and a change of city with no travel.

On a laptop each cell opens a small editor (static/app.js saves it in place); on a phone each day is a card that
opens the day as a form (/trips/<id>/day/<date>). Both post to the same place: save_day.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import trips
from app.db import utcnow
from app.models import Trip, TripDay, TripItem, TripStop

TRAVEL_CHOICES = [("flight", "Flight"), ("train", "Train"), ("car", "Car"), ("bus", "Bus"), ("ferry", "Ferry"),
                  ("travel", "Other")]
TRAVEL_TAGS = {"flight": "FLIGHT", "train": "TRAIN", "car": "CAR", "bus": "BUS", "ferry": "FERRY", "travel": "TRAVEL"}
COLUMNS = ("where", "travel", "stay", "cost", "plan", "notes")  # the cells you can edit, left to right
MAX_DAYS = 60


# --- cost a night: typed as you'd say it, totaled per currency ----------------------------------------------

_UNIT_WORDS = {
    "$": "$", "usd": "$", "dollar": "$", "dollars": "$",
    "¥": "¥", "yen": "¥", "jpy": "¥", "円": "¥",
    "€": "€", "eur": "€", "euro": "€", "euros": "€",
    "£": "£", "gbp": "£",
    "pts": "pts", "pt": "pts", "points": "pts", "point": "pts",
}
UNIT_ORDER = ("$", "¥", "€", "£", "pts")
_PART = re.compile(r"\s*(?P<pre>[$¥€£]|usd|jpy|eur|gbp)?\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<k>k)?\s*"
                   r"(?P<post>[$¥€£円]|yen|jpy|usd|dollars?|eur|euros?|gbp|pts?|points?)?\s*", re.I)


def parse_cost(text: str) -> list[tuple[float, str]] | None:
    """'$210' -> [(210, '$')]; '25k pts + $50' -> [(25000, 'pts'), (50, '$')]; a plain number is dollars.
    None when it isn't an amount ('free night certificate'): it's kept as typed and left out of the totals."""
    text = (text or "").strip()
    if not text:
        return None
    out = []
    for part in re.split(r"\s*\+\s*", text):
        m = _PART.fullmatch(part)
        if not m:
            return None
        pre = _UNIT_WORDS.get((m["pre"] or "").lower())
        post = _UNIT_WORDS.get((m["post"] or "").lower())
        if pre and post and pre != post:
            return None
        amount = float(m["num"].replace(",", "")) * (1000 if m["k"] else 1)
        out.append((amount, pre or post or "$"))
    return out


def format_amount(amount: float, unit: str) -> str:
    if unit == "pts":
        return f"{amount:,.0f} pts"
    if unit == "¥":
        return f"¥{amount:,.0f}"
    return f"{unit}{amount:,.0f}" if float(amount).is_integer() else f"{unit}{amount:,.2f}"


def tidy_cost(text: str) -> str:
    """What's stored and shown: '68000 yen' -> '¥68,000'; anything else as typed."""
    parts = parse_cost(text)
    if parts is None:
        return " ".join((text or "").split())[:80]
    return " + ".join(format_amount(a, u) for a, u in parts)[:80]


def times(cost: str, nights: int) -> str:
    """'$210' for 2 nights -> '$420'."""
    parts = parse_cost(cost)
    return " + ".join(format_amount(a * nights, u) for a, u in parts) if parts else ""


def add_totals(totals: dict[str, float], cost: str, nights: int) -> None:
    for amount, unit in parse_cost(cost) or []:
        totals[unit] = totals.get(unit, 0) + amount * nights


def totals_list(totals: dict[str, float]) -> list[str]:
    return [format_amount(totals[u], u) for u in UNIT_ORDER if totals.get(u)]


# --- the rows -------------------------------------------------------------------------------------------------


def _day0(dt: datetime | None) -> datetime | None:
    return trips._day0(dt)


def _key(st: TripStop) -> tuple:
    """Nights in a row with the same city and hotel are one stay ("night 2 of 4"), even across stops."""
    return (st.city.strip().lower(), (st.stay or "").strip(), (st.stay_url or "").strip(), (st.stay_cost or "").strip())


def date_range(a: datetime, b: datetime) -> str:
    """'Jan 12–15', 'Jan 30–Feb 2' or 'Jan 12'."""
    if a.date() == b.date():
        return f"{a:%b %-d}"
    return f"{a:%b %-d}–{b:%-d}" if a.month == b.month else f"{a:%b %-d}–{b:%b %-d}"


def trip_days(trip: Trip) -> list[datetime]:
    if not trip.start_date:
        return []
    start, end = _day0(trip.start_date), _day0(trip.end_date or trip.start_date)
    return [start + timedelta(days=i) for i in range(min((end - start).days + 1, MAX_DAYS))]


def _runs(days: list[datetime], stop_by_day: dict) -> dict:
    """Each day with a stop -> the run of nights it belongs to (consecutive days with the same city and hotel)."""
    run_of: dict = {}
    cur: list = []
    prev = None
    for d in days:
        st = stop_by_day.get(d)
        if st is None:
            cur, prev = [], None
            continue
        if prev is not None and _key(prev) == _key(st) and cur:
            cur.append(d)
        else:
            cur = [d]
        run_of[d] = cur
        prev = st
    return run_of


def _url(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if not re.match(r"https?://", value, re.I):
        value = "https://" + value.lstrip("/")
    return value[:2000]


def sheet(session: Session, trip: Trip) -> dict:
    """The trip as rows, with totals and the gaps to sort."""
    days = trip_days(trip)
    stops = trips.stops_for(session, trip)
    lines = trips.plan_lines(session, trip)
    notes = {_day0(d.day): d.notes for d in session.scalars(select(TripDay).where(TripDay.trip_id == trip.id))}
    stop_by_day = {d: trips.stop_on(stops, d) for d in days}
    run_of = _runs(days, stop_by_day)
    end = days[-1] if days else None
    rows, gaps = [], []
    totals: dict[str, float] = {}
    count = {"nights": 0, "need_hotel": 0, "with_hotel": 0, "legs": 0, "travel_gaps": 0, "plans": 0}
    for i, d in enumerate(days):
        st = stop_by_day[d]
        before = stop_by_day.get(d - timedelta(days=1)) if i else None
        day_lines = [r for r in lines if r.starts_at and _day0(r.starts_at) == d]
        travel = [r for r in day_lines if r.kind in trips.TRAVEL_KINDS]
        arrivals = [r for r in lines if r.kind in trips.TRAVEL_KINDS and r.ends_at and r.starts_at
                    and _day0(r.ends_at) == d and _day0(r.starts_at) != d]
        plan = [r for r in day_lines if r.kind not in trips.TRAVEL_KINDS and not (r.kind == "hotel" and st and st.stay)]
        row = {"date": d, "iso": f"{d:%Y-%m-%d}", "n": i + 1, "label": f"{d:%a %b %-d}",
               "place": trips.place_on(stops, d) if stops else "", "stop": st, "stay": None, "travel": travel,
               "arrivals": arrivals, "plan": plan, "notes": notes.get(d, ""), "gap_travel": "", "gap_stay": "",
               "night_note": "", "new_stay": False, "open_nights": []}
        # the stay
        night = d != end or st is not None
        if st is not None:
            run = run_of[d]
            k = run.index(d) + 1
            row["stay"] = {"name": st.stay, "url": st.stay_url, "cost": st.stay_cost, "k": k, "n": len(run),
                           "first": k == 1, "range": date_range(run[0], run[-1]), "city": st.city,
                           "total": times(st.stay_cost, len(run)) if k == 1 and len(run) > 1 else "",
                           "from_email": st.source == "email"}
            row["new_stay"] = k == 1
            if k == 1:
                add_totals(totals, st.stay_cost, len(run))
        if night:
            count["nights"] += 1
            if st is not None and st.stay:
                count["need_hotel"] += 1
                count["with_hotel"] += 1
            elif st is not None:
                count["need_hotel"] += 1
                row["gap_stay"] = "No hotel yet"
                gaps.append({"iso": row["iso"], "col": "stay", "text": f"{row['label']}, no hotel in {st.city}",
                             "short": f"hotel {d:%b %-d}"})
            elif any(r.kind == "flight" for r in travel):
                row["night_note"] = "On the plane"
            elif stops:
                count["need_hotel"] += 1
                row["gap_stay"] = "Where are you staying?"
                gaps.append({"iso": row["iso"], "col": "stay", "text": f"{row['label']}, nowhere to stay yet",
                             "short": f"hotel {d:%b %-d}"})
        else:
            row["night_note"] = "Last day"
        if st is None and night:  # nights in a row with no city: a new stop from here can cover them
            j = i
            while j < len(days) and stop_by_day[days[j]] is None and (days[j] != end):
                row["open_nights"].append(days[j])
                j += 1
            if not row["open_nights"]:
                row["open_nights"] = [d]
        # travel
        count["legs"] += len(travel)
        count["plans"] += len(plan)
        if stops and not travel and not arrivals:
            ask, text = "", ""
            moved_before = bool(rows and (rows[-1]["travel"] or rows[-1]["arrivals"]))  # left the day before
            if before is not None and st is not None and before.city.strip().lower() != st.city.strip().lower():
                ask, text = f"How are you getting to {st.city}?", f"no travel from {before.city} to {st.city}"
            elif before is None and st is not None and not moved_before:
                ask, text = f"How are you getting to {st.city}?", f"no travel to {st.city}"
            elif d == end and before is not None and st is None:
                ask, text = "How are you getting home?", "no travel home"
            if ask:
                row["gap_travel"] = ask
                count["travel_gaps"] += 1
                gaps.append({"iso": row["iso"], "col": "travel", "text": f"{row['label']}, {text}",
                             "short": f"travel {d:%b %-d}"})
        rows.append(row)
    gaps.sort(key=lambda g: (g["iso"], g["col"] != "travel"))
    return {"rows": rows, "gaps": gaps, "totals": totals_list(totals), "count": count, "days": len(days),
            "has_stops": bool(stops)}


def night_stay(session: Session, trip: Trip, day: datetime) -> dict | None:
    """Where you sleep on a night, for the evening email: the hotel (night k of n), or a flag when there's none.
    None when it isn't a night of the trip."""
    d = _day0(day)
    for r in sheet(session, trip)["rows"]:
        if r["date"] == d:
            if r["stay"] and r["stay"]["name"]:
                return {"name": r["stay"]["name"], "url": r["stay"]["url"], "k": r["stay"]["k"], "n": r["stay"]["n"],
                        "city": r["stay"]["city"], "flag": ""}
            if r["gap_stay"]:
                where = f" in {r['stop'].city}" if r["stop"] is not None else ""
                return {"name": "", "url": "", "k": 0, "n": 0, "city": r["stop"].city if r["stop"] else "",
                        "flag": f"No hotel yet{where}"}
            return None
    return None


# --- saving: a cell (laptop) or a whole day (phone) ---------------------------------------------------------------


class SheetError(ValueError):
    pass


def parse_day(trip: Trip, iso: str) -> datetime:
    try:
        d = datetime.strptime(iso, "%Y-%m-%d")
    except ValueError:
        raise SheetError("That isn't a day of this trip.")
    if d not in trip_days(trip):
        raise SheetError("That isn't a day of this trip.")
    return d


def _at(day: datetime, hhmm: str) -> datetime | None:
    try:
        t = datetime.strptime((hhmm or "").strip()[:5], "%H:%M")
    except ValueError:
        return None
    return day.replace(hour=t.hour, minute=t.minute)


def hhmm(dt: datetime | None) -> str:
    """For a time input: '13:00', or '' when no time is known."""
    if not dt or (dt.hour, dt.minute) == (0, 0):
        return ""
    return f"{dt:%H:%M}"


def _run_stops(stops: list[TripStop], st: TripStop) -> list[TripStop]:
    """The stops that make one stay with `st`: next to each other, same city and hotel."""
    ordered = [s for s in stops if s.start_date]
    if st not in ordered:
        return [st]
    i = ordered.index(st)
    run = [st]
    j = i - 1
    while j >= 0 and _key(ordered[j]) == _key(st) and _day0(ordered[j].end_date or ordered[j].start_date) + timedelta(days=1) == _day0(run[0].start_date):
        run.insert(0, ordered[j])
        j -= 1
    j = i + 1
    while j < len(ordered) and _key(ordered[j]) == _key(st) and _day0(run[-1].end_date or run[-1].start_date) + timedelta(days=1) == _day0(ordered[j].start_date):
        run.append(ordered[j])
        j += 1
    return run


def _copy_stop(st: TripStop, start: datetime, end: datetime) -> TripStop:
    return TripStop(trip_id=st.trip_id, city=st.city, start_date=start, end_date=end, stay=st.stay,
                    stay_url=st.stay_url, stay_cost=st.stay_cost, source=st.source)


def _save_stay(session: Session, trip: Trip, day: datetime, form) -> None:
    stops = trips.stops_for(session, trip)
    st = trips.stop_on(stops, day)
    clear = form.get("s_clear") == "1"
    values = {}
    if "s_city" in form and (form.get("s_city") or "").strip():
        values["city"] = form.get("s_city").strip()[:120]
    if "s_name" in form or clear:
        values["stay"] = "" if clear else (form.get("s_name") or "").strip()[:300]
    if "s_url" in form or clear:
        values["stay_url"] = "" if clear else _url(form.get("s_url"))
    if "s_cost" in form or clear:
        values["stay_cost"] = "" if clear else tidy_cost(form.get("s_cost") or "")
    if not values:
        return
    if st is None:
        if not values.get("city"):
            if any(values.get(k) for k in ("stay", "stay_url", "stay_cost")):
                raise SheetError("Which city is it in? Add the city with the hotel.")
            return
        last = day
        try:
            last = max(day, datetime.strptime((form.get("s_last") or "")[:10], "%Y-%m-%d"))
        except ValueError:
            pass
        last = min(last, trip_days(trip)[-1])
        for other in stops:  # never run into the next stop
            if other.start_date and day < _day0(other.start_date) <= last:
                last = _day0(other.start_date) - timedelta(days=1)
        session.add(TripStop(trip_id=trip.id, city=values["city"], start_date=day, end_date=last,
                             stay=values.get("stay", ""), stay_url=values.get("stay_url", ""),
                             stay_cost=values.get("stay_cost", ""), source="manual"))
        session.flush()
        return
    targets = _run_stops(stops, st)
    if form.get("s_scope") == "only" and (_day0(st.start_date) != day or _day0(st.end_date or st.start_date) != day
                                          or len(targets) > 1):
        first, last = _day0(st.start_date), _day0(st.end_date or st.start_date)
        if first < day:
            session.add(_copy_stop(st, first, day - timedelta(days=1)))
        if last > day:
            session.add(_copy_stop(st, day + timedelta(days=1), last))
        st.start_date, st.end_date = day, day
        targets = [st]
    for target in targets:
        if "stay" in values and values["stay"] != (target.stay or ""):
            target.source = "manual"
        for k, v in values.items():
            setattr(target, k, v)
    session.flush()


def _save_travel(session: Session, trip: Trip, day: datetime, form) -> None:
    try:
        n = min(int(form.get("t_count") or 0), 12)
    except ValueError:
        n = 0
    for i in range(n):
        f = lambda k: (form.get(f"t{i}_{k}") or "").strip()  # noqa: E731
        item = session.get(TripItem, int(f("id"))) if f("id").isdigit() else None
        if item is not None and item.trip_id != trip.id:
            item = None
        title = f("title")[:500]
        if item is not None and (f("remove") == "1" or not title):
            item.dismissed = True
            continue
        if not title:
            continue
        kind = f("kind") if f("kind") in trips.TRAVEL_KINDS else "travel"
        base = _day0(item.starts_at) if item is not None and item.starts_at else day
        starts = _at(base, f("time")) or base
        ends = _at(base, f("arrives"))
        if ends is not None and ends < starts:
            ends += timedelta(days=1)  # lands the next day
        if item is None:
            item = TripItem(trip_id=trip.id, source="manual")
            session.add(item)
        item.kind, item.title, item.starts_at, item.ends_at = kind, title, starts, ends
        item.url = _url(f("url")) if f("url") else ""
    session.flush()


def _save_plan(session: Session, trip: Trip, day: datetime, form) -> None:
    try:
        n = min(int(form.get("p_count") or 0), 30)
    except ValueError:
        n = 0
    for i in range(n):
        f = lambda k: (form.get(f"p{i}_{k}") or "").strip()  # noqa: E731
        item = session.get(TripItem, int(f("id"))) if f("id").isdigit() else None
        if item is not None and item.trip_id != trip.id:
            item = None
        title = f("title")[:500]
        if item is not None and not title:
            item.dismissed = True
            continue
        if not title:
            continue
        base = _day0(item.starts_at) if item is not None and item.starts_at else day
        when = _at(base, f("time")) or base
        if item is None:
            session.add(TripItem(trip_id=trip.id, kind="plan", title=title, starts_at=when, source="manual"))
        else:
            item.title, item.starts_at = title, when
    session.flush()


def _save_notes(session: Session, trip: Trip, day: datetime, text: str) -> None:
    row = session.scalar(select(TripDay).where(TripDay.trip_id == trip.id, TripDay.day == day))
    text = (text or "").strip()[:4000]
    if row is None:
        if not text:
            return
        row = TripDay(trip_id=trip.id, day=day)
        session.add(row)
    row.notes, row.updated_at = text, utcnow()
    session.flush()


def save_day(session: Session, trip: Trip, iso: str, form) -> datetime:
    """Save whatever the form holds for one day: travel (t*), the stay (s_*), the plan (p*), notes."""
    day = parse_day(trip, iso)
    if "t_count" in form:
        _save_travel(session, trip, day, form)
    if any(k in form for k in ("s_city", "s_name", "s_url", "s_cost", "s_clear")):
        _save_stay(session, trip, day, form)
    if "p_count" in form:
        _save_plan(session, trip, day, form)
    if "notes" in form:
        _save_notes(session, trip, day, form.get("notes") or "")
    return day


# --- download -------------------------------------------------------------------------------------------------


def _line_text(r: TripItem) -> str:
    t = trips.line_time(r)
    return (f"{t} " if t else "") + r.title


def csv_text(session: Session, trip: Trip) -> str:
    """One row a night, hotel and cost on every night (so a spreadsheet can sum the column)."""
    sh = sheet(session, trip)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Date", "Day", "Where", "Travel", "Stay", "Stay link", "Per night", "Plan", "Notes"])
    for r in sh["rows"]:
        stay = r["stay"] or {}
        travel = [f"{trips.KIND_LABELS.get(t.kind, t.kind)}: {_line_text(t)}" for t in r["travel"]]
        travel += [f"Arrives {trips.time_label(t.ends_at)}: {t.title}" for t in r["arrivals"]]
        w.writerow([r["iso"], r["n"], r["place"], "; ".join(travel), stay.get("name") or r["night_note"],
                    stay.get("url", ""), stay.get("cost", ""), "; ".join(_line_text(p) for p in r["plan"]),
                    r["notes"]])
    return out.getvalue()
