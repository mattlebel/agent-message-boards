"""Trip plans you upload: a PDF, screenshots or pasted text, read into the trip's cities, stays and day-by-day lines.

Nothing goes on the trip until you check it (the check step) and tap Add, and Undo takes out everything that upload
added. A newer version of a plan is compared with what's on the trip: new lines are offered, changed ones show before
and after, lines the new plan dropped are kept, and lines you removed stay removed. Forwarded confirmations, booked
cards, ideas and lines you typed yourself are never changed.
"""

from __future__ import annotations

import base64
import logging
import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from types import SimpleNamespace

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import llm, settings_store, trips
from app.db import utcnow
from app.models import Trip, TripItem, TripStop, TripUpload

log = logging.getLogger(__name__)

MAX_BYTES = 20 * 1024 * 1024  # all files together; a request to Claude takes up to 32 MB
MAX_FILES = 10
MAX_TEXT = 200_000
READING_TIMEOUT = timedelta(minutes=10)  # still "reading" after this means the app restarted partway
NOTICE_FOR = timedelta(days=3)  # how long "Added ... Undo" stays on the trip page
OPEN_DAYS = 3  # the check step shows this many days open and folds the rest
KINDS = {"flight": "flight", "train": "train", "stay": "hotel", "plan": "plan"}  # a plan line's kind -> TripItem.kind
TAGS = {"flight": "FLIGHT", "train": "TRAIN", "stay": "STAY", "plan": ""}
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")


# --- reading the plan ------------------------------------------------------------------------------


class _Stop(llm.Lenient):
    city: str = ""
    first_night: str = Field(default="", description="YYYY-MM-DD: the first night there")
    last_night: str = Field(default="", description="YYYY-MM-DD: the last night there (the night before they leave)")
    stay: str = Field(default="", description="Where they sleep: the hotel's name, or the area if the plan names no hotel")


class _Line(llm.Lenient):
    date: str = Field(default="", description="YYYY-MM-DD")
    time: str = Field(default="", description="24-hour HH:MM if the plan gives a time, else empty")
    part_of_day: str = Field(default="", description="Only with no time: All day, Morning, Afternoon, Evening or Night")
    kind: str = Field(default="plan", description="flight, train, stay (checking in or out), or plan (anything else)")
    title: str = Field(default="", description="The line as the plan says it, short, with people's names kept")


class _Plan(llm.Lenient):
    name: str = Field(default="", description="A short name for the trip, e.g. 'Japan in January'")
    destination: str = Field(default="", description="The main places, e.g. 'Tokyo, Osaka, Hakone'")
    start_date: str = Field(default="", description="YYYY-MM-DD: the plan's first day, travel day included")
    end_date: str = Field(default="", description="YYYY-MM-DD: the plan's last day")
    travelers: list[str] = Field(default_factory=list, description="First names of everyone going, as the plan names them")
    stops: list[_Stop] = Field(default_factory=list)
    lines: list[_Line] = Field(default_factory=list)
    good_to_know: list[str] = Field(default_factory=list, description="The plan's general tips, one short line each")


SYSTEM = (
    "You copy a trip itinerary (a PDF, screenshots or pasted text) into a trip planner. Copy what the plan says. "
    "Never add, guess or improve anything; leave a field empty when the plan doesn't say.\n"
    "- stops: one per stretch of nights in one place, in order, with the first and last night there (from the night "
    "they arrive to the night before they leave) and where they stay.\n"
    "- lines: everything on a date, on that date: flights, trains, check-ins, tours, meals, plans. Plans often list "
    "the same flight or train twice (in a table, then again on its day): give it once, with its number, e.g. "
    "'Newark → Tokyo Narita (UA 79)'. Keep people's names on a line, e.g. 'Kelli: Ginza shopping day'. kind is "
    "flight, train, stay (checking in or out of a hotel) or plan.\n"
    "- Times as 24-hour HH:MM. A line with no time can have a part of the day: All day, Morning, Afternoon, Evening "
    "or Night.\n"
    "- Dates as YYYY-MM-DD. If the plan gives no year, use the next time those dates come after today.\n"
    "- good_to_know: the plan's general tips (weather, packing, money, transit cards), one short line each.\n"
    "Respond with JSON only."
)

SHAPE = ('JSON: {"name": "", "destination": "", "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD", "travelers": [], '
         '"stops": [{"city": "", "first_night": "YYYY-MM-DD", "last_night": "YYYY-MM-DD", "stay": ""}], '
         '"lines": [{"date": "YYYY-MM-DD", "time": "HH:MM", "part_of_day": "", "kind": "flight|train|stay|plan", '
         '"title": ""}], "good_to_know": []}')


def sniff(data: bytes) -> str | None:
    """The file's type from its first bytes: a PDF, an image Claude reads, plain text, or None."""
    if b"%PDF-" in data[:1024]:
        return "application/pdf"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return "text/plain"


def pdf_pages(data: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", data))


def blocks_for(files: list[tuple[str, bytes]]) -> list[dict]:
    """Content blocks for Claude: a document block per PDF, an image block per screenshot."""
    out = []
    for media, data in files:
        source = {"type": "base64", "media_type": media, "data": base64.standard_b64encode(data).decode()}
        out.append({"type": "document" if media == "application/pdf" else "image", "source": source})
    return out


def _prompt(trip: Trip | None, text: str, has_files: bool) -> str:
    lines = [f"Today is {trips.today():%A %Y-%m-%d}."]
    if trip is not None:
        end = trip.end_date or trip.start_date
        lines.append(f"The plan is for this trip: {trips.describe(trip)}"
                     + (f", {trip.start_date:%Y-%m-%d} to {end:%Y-%m-%d}" if trip.start_date else "")
                     + ". Give the plan's own dates, even if they differ.")
    else:
        lines.append("This plan starts a new trip: give it a short name and its main places as the destination.")
    if text.strip():
        lines.append("THE PLAN" + (" (also attached)" if has_files else "") + ":\n" + text[:MAX_TEXT])
    else:
        lines.append("The plan is attached.")
    lines.append(SHAPE)
    return "\n\n".join(lines)


def _fake_plan(trip: Trip | None) -> _Plan:
    """What fake mode (tests, local runs) reads from any plan."""
    start = trip.start_date if trip is not None and trip.start_date else trips.today() + timedelta(days=30)

    def d(n: int) -> str:
        return f"{start + timedelta(days=n):%Y-%m-%d}"

    return _Plan(name="Sample trip", destination="Lisbon", start_date=d(0), end_date=d(2), travelers=["Ann"],
                 stops=[_Stop(city="Lisbon", first_night=d(0), last_night=d(1), stay="Hotel in Baixa")],
                 lines=[_Line(date=d(0), time="09:00", kind="flight", title="Boston → Lisbon (TP 218)"),
                        _Line(date=d(1), part_of_day="All day", title="Ann: Sintra day trip")],
                 good_to_know=["Bring layers for the evenings."])


def _plain_error(e: Exception) -> str:
    msg = str(getattr(e, "message", "") or e)
    m = re.search(r"'message': '([^']+)'", msg)
    return f"I couldn't read it: {(m.group(1) if m else msg)[:200]}"


def read(session: Session, upload_id: int, files: list[tuple[str, bytes]], text: str = "") -> None:
    """Read an uploaded plan (in the background). The check step shows what it found."""
    up = session.get(TripUpload, upload_id)
    if up is None:
        return
    trip = session.get(Trip, up.trip_id) if up.trip_id else None
    plan, cost, error = {}, 0.0, ""
    try:
        res = llm.generate(purpose="trip_plan", role="reading", system=SYSTEM, user=_prompt(trip, text, bool(files)),
                           attachments=blocks_for(files), max_tokens=16000, effort="medium", schema=_Plan,
                           fake=lambda: _fake_plan(trip))
        cost = res.cost_usd
        plan = clean(res.parsed, settings_store.get(session, "owner_name") or "")
        if not plan["stops"] and not plan["lines"]:
            error = "I couldn't find any days, cities or times in it. Is it the trip's plan?"
    except llm.BudgetExceeded as e:
        error = f"Today's Claude budget is used up ({e}). Try again tomorrow, or raise the budget in Settings."
    except Exception as e:  # noqa: BLE001 - whatever went wrong, the upload must not stay "reading"
        log.exception("reading trip plan %s failed", upload_id)
        error = _plain_error(e)
    session.refresh(up)
    if up.status != "reading":
        return  # cancelled while it was reading
    up.plan, up.cost_usd, up.read_at = plan, cost, utcnow()
    up.status, up.error = ("error", error) if error else ("ready", "")
    session.commit()


# --- tidying what was read -------------------------------------------------------------------------


def _day(value: str | None) -> datetime | None:
    when = trips._parse_when(value or "")
    return trips._day0(when)


def _iso(d: datetime | None) -> str:
    return f"{d:%Y-%m-%d}" if d else ""


def _hhmm(value: str) -> str:
    """'19:30', '7:30 PM', '7pm' -> '19:30'; anything else (or midnight, which reads as no time) -> ''."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(?:([ap])\.?\s*m?\.?)?\s*", (value or "").lower())
    if not m or (m.group(2) is None and m.group(3) is None):
        return ""
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3) == "p" and h < 12:
        h += 12
    if m.group(3) == "a" and h == 12:
        h = 0
    if h > 23 or mi > 59 or (h, mi) == (0, 0):
        return ""
    return f"{h:02d}:{mi:02d}"


def _part(value: str) -> str:
    v = (value or "").strip().lower()
    if v in ("full day", "whole day", "all-day"):
        return "All day"
    return next((p for p in trips.PARTS_OF_DAY if p.lower() == v), "")


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower().replace("&", " and ")))


_CODE = re.compile(r"\b([A-Z][A-Z0-9]|[0-9][A-Z])\s?(\d{1,4})\b")


def _codes(text: str) -> set[str]:
    """Flight and train numbers in a line ('UA 79' -> 'UA79')."""
    return {a + b for a, b in _CODE.findall(text or "")}


def _similar(a: str, b: str) -> bool:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ca, cb = _codes(a), _codes(b)
    if ca and cb:
        return bool(ca & cb)
    if SequenceMatcher(None, na, nb).ratio() >= 0.85:
        return True
    ta, tb = set(na.split()), set(nb.split())
    return len(ta) > 1 and len(tb) > 1 and len(ta & tb) / len(ta | tb) >= 0.6


_PLAIN = {"to", "from", "the", "and", "a", "at", "of", "via", "train", "flight", "trains", "flights", "depart", "arrive"}


def _dupe(a: dict, b: dict) -> bool:
    """The same line listed twice in one plan (a train in the table and again on its day)."""
    if a["date"] != b["date"]:
        return False
    if a["kind"] in ("flight", "train") and a["kind"] == b["kind"]:
        # Same day, same kind: different flight numbers are different flights (a connection); otherwise the same
        # ride if the words are close, or they share its number or two real words.
        ca, cb = _codes(a["title"]), _codes(b["title"])
        if ca and cb:
            return bool(ca & cb)
        wa, wb = set(_norm(a["title"]).split()) - _PLAIN, set(_norm(b["title"]).split()) - _PLAIN
        numbers = {w for w in wa & wb if w.isdigit() and len(w) >= 2}
        return _similar(a["title"], b["title"]) or bool(numbers) or len(wa & wb) >= 2
    return _norm(a["title"]) == _norm(b["title"]) and (not a["time"] or not b["time"] or a["time"] == b["time"])


def _names(names: list[str]) -> str:
    """'Kelli, Kathy and you'."""
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def clean(p: _Plan, owner: str = "") -> dict:
    """What was read, tidied: real dates and times, kinds we know, each train and flight once."""
    stops = []
    for st in p.stops[:40]:
        first, last = _day(st.first_night), _day(st.last_night)
        if not st.city.strip() or first is None:
            continue
        stops.append({"city": " ".join(st.city.split())[:120], "first": _iso(first),
                      "last": _iso(last if last and last >= first else first), "stay": " ".join(st.stay.split())[:300]})
    stops.sort(key=lambda s: s["first"])

    lines: list[dict] = []
    for ln in p.lines[:300]:
        title = " ".join(ln.title.split())[:500]
        if not title:
            continue
        kind = ln.kind.strip().lower()
        row = {"date": _iso(_day(ln.date)), "time": _hhmm(ln.time), "part": "", "kind": kind if kind in KINDS else "plan",
               "title": title}
        row["part"] = "" if row["time"] else _part(ln.part_of_day)
        twin = next((i for i, other in enumerate(lines) if _dupe(row, other)), None)
        if twin is None:
            lines.append(row)
        elif row["time"] and not lines[twin]["time"]:
            lines[twin] = row  # keep the copy with the time
    order = {id(r): n for n, r in enumerate(lines)}
    lines.sort(key=lambda r: (r["date"] or "9999", not r["time"], r["time"], order[id(r)]))

    dated = [r["date"] for r in lines if r["date"]] + [s["first"] for s in stops]
    start = _day(p.start_date) or (_day(min(dated)) if dated else None)
    end = _day(p.end_date) or (_day(max([r["date"] for r in lines if r["date"]] + [s["last"] for s in stops] or [""])))
    if start and (end is None or end < start):
        end = start

    names: list[str] = []
    for n in p.travelers[:12]:
        n = " ".join(n.split())[:60]
        if n and n.lower() not in {x.lower() for x in names}:
            names.append(n)
    if owner and any(n.lower() == owner.lower() for n in names):
        names = [n for n in names if n.lower() != owner.lower()] + ["you"]
    tips = [" ".join(t.split())[:300] for t in p.good_to_know[:12] if t.strip()]
    return {"name": " ".join(p.name.split())[:200], "destination": " ".join(p.destination.split())[:300],
            "start": _iso(start), "end": _iso(end), "travelers": names, "stops": stops, "lines": lines, "notes": tips}


# --- the check step: what's new, changed, already there ---------------------------------------------


def _range(a: datetime | None, b: datetime | None) -> str:
    """'Jan 10–22', 'Jan 30–Feb 2'."""
    if not a:
        return ""
    b = b or a
    if a.date() == b.date():
        return f"{a:%b %-d}"
    return f"{a:%b %-d}–{b:%-d}" if (a.year, a.month) == (b.year, b.month) else f"{a:%b %-d}–{b:%b %-d}"


def _time_label(row: dict) -> str:
    if row["time"]:
        t = datetime.strptime(row["time"], "%H:%M")
        return f"{t:%-I:%M %p}"
    return row["part"]


def _when(row: dict) -> datetime | None:
    day = _day(row["date"])
    if day and row["time"]:
        h, m = (int(x) for x in row["time"].split(":"))
        return day.replace(hour=h, minute=m)
    return day


def _day_of(item: TripItem) -> str:
    return _iso(item.starts_at)


def _day_label(iso: str) -> str:
    d = _day(iso)
    return f"{d:%a %b %-d}" if d else "no day"


def _line_change(item: TripItem, row: dict) -> str:
    """What an earlier upload's line looks like now: 'Sat Jan 16 → Sun Jan 17 · 7:00 PM → 7:30 PM'."""
    bits = []
    if _day_of(item) != row["date"]:
        bits.append(f"{_day_label(_day_of(item))} → {_day_label(row['date'])}")
    old, new = trips.line_time(item), _time_label(row)
    if old != new:
        bits.append(f"{old or 'no time'} → {new or 'no time'}")
    if item.title != row["title"]:
        bits.append(f"was “{item.title}”")
    if item.kind != KINDS[row["kind"]] and len(bits) == 0:
        bits.append(f"{trips.KIND_LABELS.get(item.kind, item.kind)} → {trips.KIND_LABELS[KINDS[row['kind']]]}")
    return " · ".join(bits)


def _compare_lines(lines: list[dict], existing: list[TripItem]) -> tuple[list[dict], list[TripItem]]:
    rows = [dict(ln, i=i, status="new", change="", item_id=None, when=_time_label(ln), tag=TAGS[ln["kind"]],
                 day=_day_label(ln["date"])) for i, ln in enumerate(lines)]
    free = list(existing)

    def take(row: dict, item: TripItem) -> None:
        free.remove(item)
        row["item_id"] = item.id
        if item.dismissed:
            row["status"] = "removed"  # you took it off; it stays off
        elif item.source != "plan":
            row["status"] = "same"  # yours, a confirmation, or an idea you added: never changed
        else:
            row["change"] = _line_change(item, row)
            row["status"] = "changed" if row["change"] else "same"

    tests = (
        lambda r, it: _day_of(it) == r["date"] and _norm(it.title) == _norm(r["title"]),
        lambda r, it: _day_of(it) == r["date"] and _similar(it.title, r["title"]),
        lambda r, it: it.source == "plan" and _norm(it.title) == _norm(r["title"]),  # moved to another day
    )
    for test in tests:
        for row in rows:
            if row["item_id"] is None:
                item = next((it for it in free if test(row, it)), None)
                if item is not None:
                    take(row, item)
    return rows, [it for it in free if it.source == "plan" and not it.dismissed]


def _overlaps(row: dict, st) -> bool:
    if not st.start_date:
        return False
    first, last = _day(row["first"]), _day(row["last"])
    return first <= trips._day0(st.end_date or st.start_date) and trips._day0(st.start_date) <= last


def _stop_change(st: TripStop, row: dict) -> str:
    bits = []
    if _norm(st.city) != _norm(row["city"]):
        bits.append(f"was {st.city}")
    old = _range(st.start_date, st.end_date)
    new = _range(_day(row["first"]), _day(row["last"]))
    if old != new:
        bits.append(f"{old} → {new}")
    if (st.stay or "") != row["stay"]:
        bits.append(f"stay was “{st.stay}”" if st.stay else "adds the stay")
    return " · ".join(bits)


def _compare_stops(stops: list[dict], existing: list[TripStop]) -> tuple[list[dict], list[TripStop]]:
    rows = [dict(st, i=i, status="new", change="", stop_id=None, note="",
                 dates=_range(_day(st["first"]), _day(st["last"]))) for i, st in enumerate(stops)]
    free = list(existing)

    def take(row: dict, st: TripStop) -> None:
        free.remove(st)
        row["stop_id"] = st.id
        if st.source != "plan":
            row["status"] = "same"
        else:
            row["change"] = _stop_change(st, row)
            row["status"] = "changed" if row["change"] else "same"

    tests = (
        lambda r, st: _norm(st.city) == _norm(r["city"]) and _overlaps(r, st),
        lambda r, st: st.source == "plan" and _overlaps(r, st),
        lambda r, st: st.source == "plan" and _norm(st.city) == _norm(r["city"]),
    )
    for test in tests:
        for row in rows:
            if row["stop_id"] is None:
                st = next((s for s in free if test(row, s)), None)
                if st is not None:
                    take(row, st)
    for row in rows:
        if row["status"] == "new":
            mine = next((st for st in existing if st.source != "plan" and _overlaps(row, st)), None)
            if mine is not None:
                row["status"], row["note"] = "clash", f"Your {mine.city} stop has these nights"
    return rows, [st for st in free if st.source == "plan"]


def _existing_lines(session: Session, trip: Trip | None) -> list[TripItem]:
    if trip is None:
        return []
    return list(session.scalars(select(TripItem).where(TripItem.trip_id == trip.id, TripItem.kind.in_(trips.LINE_KINDS))
                                .order_by(TripItem.id)))


def add_label(newer: bool, stops: int, lines: int, updates: int) -> str:
    """The Add button: 'Add 6 stops and 38 lines', or for a newer plan 'Add 1, update 1'. (app.js mirrors this.)"""
    if newer:
        adds = stops + lines
        if adds and updates:
            return f"Add {adds}, update {updates}"
        return f"Add {adds}" if adds else (f"Update {updates}" if updates else "Add to the trip")
    parts = [f"{stops} stop{'s' if stops != 1 else ''}" if stops else "", f"{lines} line{'s' if lines != 1 else ''}" if lines else ""]
    said = " and ".join(p for p in parts if p)
    return f"Add {said}" if said else "Add to the trip"


def review(session: Session, up: TripUpload) -> dict:
    """Everything the check step shows: the plan's days, and how each line and stop compares with the trip."""
    plan = up.plan or {}
    trip = session.get(Trip, up.trip_id) if up.trip_id else None
    existing = _existing_lines(session, trip)
    ex_stops = trips.stops_for(session, trip) if trip is not None else []
    newer = any(i.source == "plan" for i in existing) or any(st.source == "plan" for st in ex_stops)
    stop_rows, kept_stops = _compare_stops(plan.get("stops", []), ex_stops)
    line_rows, kept_lines = _compare_lines(plan.get("lines", []), existing)
    start = _day(plan.get("start"))
    end = _day(plan.get("end")) or start

    # The plan's days, with where they'll be each night.
    pstops = [SimpleNamespace(city=r["city"], start_date=_day(r["first"]), end_date=_day(r["last"]), stay=r["stay"])
              for r in stop_rows if r["status"] != "clash"]
    days, d, n = [], start, 1
    shown = [r for r in line_rows if r["status"] != "removed"]
    while d and end and d <= end and n <= 60:
        here = trips.stop_on(pstops, d)
        days.append({"n": n, "date": d, "place": trips.place_on(pstops, d), "stay": here.stay if here else "",
                     "lines": [r for r in shown if r["date"] == _iso(d)]})
        d, n = d + timedelta(days=1), n + 1
    on_days = {_iso(x["date"]) for x in days}
    undated = [r for r in shown if r["date"] not in on_days]

    trip_start = trip.start_date if trip is not None else None
    trip_end = (trip.end_date or trip.start_date) if trip is not None else None
    dates_differ = bool(trip_start and start and (trip_start.date(), trip_end.date()) != (start.date(), end.date()))
    outside = sum(1 for r in line_rows if r["status"] in ("new", "changed") and r["date"]
                  and not (trip_start and trip_start.date() <= _day(r["date"]).date() <= trip_end.date())) if dates_differ else 0

    names = plan.get("travelers", [])
    others = [x for x in names if x != "you"]
    notes_lower = (trip.notes or "").lower() if trip is not None else ""
    who_new = bool(others) and not all(x.lower() in notes_lower for x in others)  # a new trip's notes are empty
    have_notes = {_norm(i.title) for i in session.scalars(select(TripItem).where(
        TripItem.trip_id == trip.id, TripItem.kind == "note"))} if trip is not None else set()
    notes = [t for t in plan.get("notes", []) if _norm(t) not in have_notes]

    def count(rows, status, kinds=None):
        return sum(1 for r in rows if r["status"] == status and (kinds is None or r["kind"] in kinds))

    counts = {
        "stops_new": count(stop_rows, "new"), "stops_changed": count(stop_rows, "changed"),
        "stops_clash": count(stop_rows, "clash"), "stops_same": count(stop_rows, "same"),
        "flights": count(line_rows, "new", ("flight",)), "trains": count(line_rows, "new", ("train",)),
        "plans": count(line_rows, "new", ("plan", "stay")), "lines_new": count(line_rows, "new"),
        "lines_changed": count(line_rows, "changed"), "lines_same": count(line_rows, "same"),
        "lines_removed": count(line_rows, "removed"),
    }
    return {
        "plan": plan, "trip": trip, "newer": newer, "start": start, "end": end, "plan_range": _range(start, end),
        "trip_range": _range(trip_start, trip_end), "dates_differ": dates_differ, "outside": outside,
        "set_dates": bool(trip is not None and not trip_start and start),
        "stops": stop_rows, "kept_stops": kept_stops, "lines": line_rows, "kept_lines": kept_lines,
        "days": days[:OPEN_DAYS], "folded": days[OPEN_DAYS:], "folded_lines": sum(len(x["lines"]) for x in days[OPEN_DAYS:]),
        "undated": undated, "travelers": _names(names), "who_new": who_new,
        "notes": notes, "counts": counts,
        "label": add_label(newer, counts["stops_new"], counts["lines_new"], counts["lines_changed"] + counts["stops_changed"]),
    }


# --- Add and Undo ----------------------------------------------------------------------------------


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n != 1 else ''}"


def add(session: Session, up: TripUpload, *, stops: set[int], lines: set[int], dates: str = "plan", who: bool = True,
        notes: bool = True, name: str = "", destination: str = "") -> tuple[Trip, str]:
    """Put the ticked stops and lines on the trip (making the trip first for a plan uploaded from the Trips list).
    Records what it did, so Undo can take out exactly that."""
    rv = review(session, up)
    plan, trip = up.plan or {}, rv["trip"]
    start, end = rv["start"], rv["end"]
    result: dict = {"created_trip": False, "stops": [], "items": [], "updated_items": [], "updated_stops": [],
                    "trip_before": None, "trip_after": None, "newer": rv["newer"]}
    if trip is None:
        trip = Trip(name=(name.strip() or plan.get("name") or "New trip")[:200],
                    destination=(destination.strip() or plan.get("destination") or "")[:300],
                    start_date=start, end_date=end or start, notes="")
        session.add(trip)
        session.flush()
        result["created_trip"] = True
    else:
        result["trip_before"] = {"start": _iso(trip.start_date), "end": _iso(trip.end_date), "notes": trip.notes}
        if start and (dates == "plan" or not trip.start_date):
            trip.start_date, trip.end_date = start, end or start
    if who and rv["who_new"]:
        said = f"Who's going: {rv['travelers']}."
        trip.notes = f"{trip.notes.rstrip()}\n{said}" if (trip.notes or "").strip() else said
    result["trip_after"] = {"start": _iso(trip.start_date), "end": _iso(trip.end_date), "notes": trip.notes}

    added_stops = updated = 0
    for r in rv["stops"]:
        if r["i"] not in stops:
            continue
        if r["status"] in ("new", "clash"):
            st = TripStop(trip_id=trip.id, city=r["city"], start_date=_day(r["first"]), end_date=_day(r["last"]),
                          stay=r["stay"], source="plan")
            session.add(st)
            session.flush()
            result["stops"].append(st.id)
            added_stops += 1
        elif r["status"] == "changed":
            st = session.get(TripStop, r["stop_id"])
            result["updated_stops"].append({"id": st.id, "city": st.city, "first": _iso(st.start_date),
                                            "last": _iso(st.end_date), "stay": st.stay})
            st.city, st.start_date, st.end_date, st.stay = r["city"], _day(r["first"]), _day(r["last"]), r["stay"]
            updated += 1

    added_lines = 0
    for r in rv["lines"]:
        if r["i"] not in lines:
            continue
        if r["status"] == "new":
            item = TripItem(trip_id=trip.id, kind=KINDS[r["kind"]], title=r["title"], starts_at=_when(r),
                            details=r["part"], source="plan")
            session.add(item)
            session.flush()
            result["items"].append(item.id)
            added_lines += 1
        elif r["status"] == "changed":
            item = session.get(TripItem, r["item_id"])
            result["updated_items"].append({"id": item.id, "kind": item.kind, "title": item.title, "details": item.details,
                                            "starts_at": item.starts_at.isoformat() if item.starts_at else None})
            item.kind, item.title, item.starts_at, item.details = KINDS[r["kind"]], r["title"], _when(r), r["part"]
            updated += 1

    if notes:
        for text in rv["notes"]:
            item = TripItem(trip_id=trip.id, kind="note", title=text, source="plan")
            session.add(item)
            session.flush()
            result["items"].append(item.id)

    said = " and ".join(x for x in (_plural(added_stops, "stop") if added_stops else "",
                                     _plural(added_lines, "line") if added_lines else "") if x)
    if said and updated:
        message = f"Added {said} and updated {updated}"
    elif said:
        message = f"Added {said}"
    elif updated:
        message = f"Updated {updated}"
    else:
        message = "Updated the trip"
    message += " from your newer plan." if rv["newer"] else " from your plan."
    result["message"] = message
    up.trip_id, up.status, up.added_at, up.result = trip.id, "added", utcnow(), result
    session.flush()
    return trip, message


def latest_added(session: Session, trip_id: int) -> TripUpload | None:
    return session.scalar(select(TripUpload).where(TripUpload.trip_id == trip_id, TripUpload.status == "added")
                          .order_by(TripUpload.id.desc()).limit(1))


def undo(session: Session, up: TripUpload) -> tuple[str, str]:
    """Take out everything this upload added and put back what it changed. Returns (message, where to go next)."""
    r = up.result or {}
    trip = session.get(Trip, up.trip_id) if up.trip_id else None
    if r.get("created_trip"):
        if trip is not None:
            trips.delete_trip(session, trip)  # the upload goes with it
        return (f"Undone. {trip.name if trip else 'The trip'} and everything from your plan are gone.", "/trips")
    for model, ids in ((TripItem, r.get("items")), (TripStop, r.get("stops"))):
        for row in session.scalars(select(model).where(model.id.in_(ids or [0]))):
            session.delete(row)
    for old in r.get("updated_items") or []:
        item = session.get(TripItem, old["id"])
        if item is not None:
            item.kind, item.title, item.details = old["kind"], old["title"], old["details"]
            item.starts_at = datetime.fromisoformat(old["starts_at"]) if old.get("starts_at") else None
    for old in r.get("updated_stops") or []:
        st = session.get(TripStop, old["id"])
        if st is not None:
            st.city, st.start_date, st.end_date, st.stay = old["city"], _day(old["first"]), _day(old["last"]), old["stay"]
    before, after = r.get("trip_before"), r.get("trip_after")
    if trip is not None and before and after:
        if (_iso(trip.start_date), _iso(trip.end_date)) == (after["start"], after["end"]):
            trip.start_date, trip.end_date = _day(before["start"]), _day(before["end"])
        if trip.notes == after["notes"]:
            trip.notes = before["notes"]
    up.status = "undone"
    session.flush()
    return "Undone. Everything that upload added is gone.", f"/trips/{up.trip_id}"


# --- where an upload shows up ------------------------------------------------------------------------


def settle(session: Session, up: TripUpload | None) -> TripUpload | None:
    """A read that's been going for too long was cut off by a restart: say so instead of 'reading' forever."""
    if up is not None and up.status == "reading" and up.created_at < utcnow() - READING_TIMEOUT:
        up.status, up.error = "error", "Reading it stopped partway. Upload it again."
        session.commit()
    return up


def notice(session: Session, trip_id: int) -> TripUpload | None:
    """The upload to mention on the trip page: one being read, one ready to check, one that failed, or one just added."""
    up = settle(session, session.scalar(select(TripUpload).where(
        TripUpload.trip_id == trip_id, TripUpload.status.in_(("reading", "ready", "error", "added")))
        .order_by(TripUpload.id.desc()).limit(1)))
    if up is None:
        return None
    if up.status == "added" and ((up.result or {}).get("hidden") or not up.added_at or up.added_at < utcnow() - NOTICE_FOR):
        return None
    if up.status == "error" and up.created_at < utcnow() - timedelta(days=2):
        return None
    return up


def waiting(session: Session) -> list[TripUpload]:
    """Plans uploaded from the Trips list that haven't become a trip yet."""
    rows = session.scalars(select(TripUpload).where(TripUpload.trip_id.is_(None),
                                                    TripUpload.status.in_(("reading", "ready", "error")),
                                                    TripUpload.created_at >= utcnow() - timedelta(days=7))
                           .order_by(TripUpload.id.desc()).limit(3))
    return [settle(session, up) for up in rows]


def summary(up: TripUpload) -> str:
    """'6 stops and 38 lines'."""
    plan = up.plan or {}
    bits = [_plural(len(plan.get("stops", [])), "stop") if plan.get("stops") else "",
            _plural(len(plan.get("lines", [])), "line") if plan.get("lines") else ""]
    return " and ".join(b for b in bits if b)
