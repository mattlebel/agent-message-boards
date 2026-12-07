"""The Chief of Staff: decides what reaches the owner, as urgent, decision or FYI cards.

Each cycle it looks at:
- new scored items from every source (one batched call decides decision / FYI / drop and writes the card),
- race dates (registration opening, closing, draws), trips a week out, finished trip tasks, reading summaries,
- urgent drops the alert check confirmed (called from the alert job).

A second, invisible pass checks each card against its material and the standing instructions before it's
saved. cards.propose() then drops anything that would repeat a subject the owner has already seen.

Modes (setting "cos_mode"): off; shadow (cards are made and kept on the Desk, nothing is emailed, the old
board and newsletter keep running); live (cards are delivered; the board and newsletter stop).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config, images, llm, settings_store, style
from app.cos import cards
from app.db import utcnow
from app.models import Card, Item, Subject, Topic

log = logging.getLogger(__name__)

AREAS = ["inciardi", "races", "running", "trips", "travel", "wallet", "deals", "reading", "youtube", "other"]


def mode(session: Session) -> str:
    value = settings_store.get(session, "cos_mode") or "off"
    return value if value in ("off", "shadow", "live") else "off"


def active(session: Session) -> bool:
    return mode(session) != "off"


# --- context for the leader ------------------------------------------------------------------------


def _today() -> datetime:
    return datetime.now(config.TZ).replace(tzinfo=None)


def subjects_context(session: Session, limit: int = 60) -> str:
    """Recent subjects and their state, so the leader reuses a subject instead of starting a new one."""
    rows = list(session.scalars(select(Subject).order_by(Subject.updated_at.desc()).limit(limit)))
    if not rows:
        return "(none yet)"
    ids = [s.last_card_id for s in rows if s.state == "done" and s.last_card_id]
    taps = dict(session.execute(select(Card.id, Card.action_taken).where(Card.id.in_(ids or [0]),
                                                                          Card.action_taken.in_(["dismiss", "good"]))).all())
    label = {"dismiss": "dismissed", "good": "liked"}
    return "\n".join(f"- {s.key} [{label.get(taps.get(s.last_card_id), s.state)}]: {s.title}" for s in rows)


def system_prompt(session: Session) -> str:
    from app import trips
    from app.wallet import profile_text

    plans = [trips.describe(t) for t in trips.upcoming(session)]
    rules = cards.rules_text(session)
    return f"""You are the owner's chief of staff. You read everything their board collected and decide what reaches them.
The owner has asked for MORE to decide and more to know. They clear what they don't want with one tap (Dismiss,
Less like this), so err toward making a card: leaving out something they'd have wanted costs more than a card they
dismiss.

A DECISION card is anything the owner could act on: add, buy, book, register, enter, claim, transfer, redeem, renew,
or a clear yes/no about a plan or a preference. A deadline helps but isn't required; a real choice is enough.
A decision names the specific thing: the merchant and amount, the race and its window, the product and price.
"Check your offers" or "see what's new" is not a card.
Typical decisions: an Amex Offer or Chase Offer (a merchant credit like "$200 back at Marriott") from an issuer whose
cards they hold (title it as the offer, with "Check your Amex Offers" in the body and a done_label like "Added it");
a points sale, transfer bonus or award discount for a program they hold or could use ("Buy Avios at a 70% bonus?");
a hotel or airline promo that touches their status or cards; a race drawing, claim window or registration in the
next few months for a race they care about; a print drop, collaboration or pop-up they could buy from; a deal on
gear or products they follow; a deadline on something they own.
An FYI card ("worth knowing") needs nothing: news that touches their interests, a race field announcement, elite
racing they follow, a review of a place they watch, a notable video. FYIs sit on the Desk, not in email: nearly every
item that touches their profile deserves one, including points, miles, airline and hotel news.
DROP only: exact repeats of things already on their desk, anything stale or past, offers for cards they can't get or
don't hold (their wallet says which), and items with nothing to do with their profile.
The owner wants to see a lot. From a normal batch of 30 items, expect roughly 5-12 decisions and 15-25 FYIs;
when unsure, make the card.

Writing: plain and short, like a sharp chief of staff. The title says the point. The body is one or two sentences of
facts from the material. Only add "recommendation" when you have a clear one-line call. Use case_for/case_against only
for a real tradeoff, a few times a month at most. Never speculate, never invent facts, dates, prices or people.
Never suggest the owner travel somewhere for a drop or event; only trips they already planned count. {style.SELF_EDIT}

Areas: inciardi (prints, machines, pop-ups); races (registration, drawings, deadlines for races they target);
running (running news, elite racing like Millrose, gear, clubs); trips (their planned trips); travel (airlines,
hotels, points sales, lounges); wallet (card offers and Amex/Chase offers); deals (shopping deals); reading;
youtube; other only when nothing fits.

"why" is one line about the owner's interests or plans (e.g. "You hold the Bonvoy cards this offer targets").
Never mention your rules or instructions in any card text.
"reasons" are 2-3 short reasons the owner might say no, used as one-tap answers after "Not for me"
(e.g. "No Marriott stays coming", "Already added it", "Not my thing").

Subjects: each card is about one subject (area + a short stable name, e.g. "races" + "nyrr renewal 2026").
If a subject below already covers it, reuse that exact name. [dismissed] means the owner cleared it as not
interesting: don't card it again, and give similar items less weight. [liked] means they asked for more like it. Put the facts that matter in "facts" (deadline, price,
location, dates); a subject only comes back to the owner when those facts change.

About the owner:
{profile_text(session)}

Trips they have planned: {'; '.join(plans) or 'none'}

Standing instructions (always follow):
{rules or '(none yet)'}

Writing rules:
{style.guide(session)}"""


# --- item cards ------------------------------------------------------------------------------------------


class _Proposal(llm.Lenient):
    item_ids: list[int] = Field(default_factory=list)
    verdict: str = Field(default="drop", description="decision, fyi or drop")
    area: str = Field(default="other", description="One of: " + ", ".join(AREAS))
    subject: str = Field(default="", description="Short stable name for the thing, e.g. 'nyrr renewal 2026'")
    title: str = ""
    body: str = ""
    recommendation: str = ""
    case_for: str = ""
    case_against: str = ""
    expires: str = Field(default="", description="YYYY-MM-DD after which the card no longer matters, if any")
    remind_on: str = Field(default="", description="YYYY-MM-DD a reminder would be useful, if any")
    facts: dict = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)
    why: str = Field(default="", description="One line: why this matters to this owner in particular")
    done_label: str = Field(default="", description="Label for the main button, e.g. 'Added it', 'Got it', 'Registered'")
    mute_label: str = Field(default="", description="Label for the not-for-me button, e.g. 'Not in the lottery'")
    reasons: list[str] = Field(default_factory=list, description="2-3 short reasons the owner might DECLINE, e.g. 'No Marriott stays coming'")


class _Proposals(llm.Lenient):
    cards: list[_Proposal] = Field(default_factory=list)


class _Check(llm.Lenient):
    index: int = 0
    ok: bool = True
    problem: str = ""
    title: str = ""
    body: str = ""
    recommendation: str = ""


class _Checks(llm.Lenient):
    checks: list[_Check] = Field(default_factory=list)


FYI_CAP_PER_AREA = 12  # per run; Dec 7: opened wide at the owner's request (was 4), close it later if it's too much
CANDIDATE_FLOOR = 1  # score out of 10; Dec 7: opened wide (was 3): nearly everything scored reaches the leader


def candidates(session: Session, limit: int = 120) -> list[Item]:
    """Scored items from the last 3 days the chief of staff hasn't looked at yet."""
    from app.triage import threshold_for

    since = utcnow() - timedelta(days=3)
    rows = list(session.scalars(
        select(Item).join(Topic)
        .where(Item.fetched_at >= since, Item.score.is_not(None), Topic.active,
               Item.status.in_(["scored", "picked", "discussed", "alerted"]))
        .order_by(Item.score.desc())
    ))
    out = []
    for it in rows:
        if (it.extra or {}).get("cos_seen"):
            continue
        if it.score < min(threshold_for(session, it.topic) - 1, CANDIDATE_FLOOR):  # the leader sorts the rest
            continue
        out.append(it)
    return out[:limit]


def _day(value: str, hour: int = 23) -> datetime | None:
    try:
        return datetime.strptime((value or "")[:10], "%Y-%m-%d").replace(hour=hour)
    except ValueError:
        return None


def _actions(kind: str, p: _Proposal) -> list[dict]:
    acts = [dict(a) for a in cards.DEFAULT_ACTIONS[kind]]
    for a in acts:
        if a["verb"] == "done" and p.done_label.strip():
            a["label"] = p.done_label.strip()[:40]
        if a["verb"] == "mute" and p.mute_label.strip():
            a["label"] = p.mute_label.strip()[:40]
            if "less like" in a["label"].lower():
                a["verb"] = "less"  # the label promises a lesson, not a mute
    remind = _day(p.remind_on, hour=9)
    if kind == "decision" and remind and remind.date() > _today().date():
        acts = [a for a in acts if a["verb"] != "snooze"]
        # A dated reminder is the natural first move for "results come out on the 8th" cards.
        acts.insert(0, {"verb": "snooze", "label": f"Remind me {remind:%b %-d}", "arg": remind.strftime("%Y-%m-%d")})
    return acts


def check(session: Session, proposals: list[_Proposal], material: str) -> list[tuple[_Proposal, list[str]]]:
    """The invisible second pass: facts against the material, cards against the standing instructions."""
    if not proposals:
        return []
    listing = "\n\n".join(
        f"[{i}] ({p.verdict}) {p.title}\n{p.body}\nRecommendation: {p.recommendation or '-'}\nFacts: {p.facts}"
        for i, p in enumerate(proposals))
    try:
        res = llm.generate(
            purpose="cos_check", role="factcheck",
            system=("You check a chief of staff's draft cards before the owner sees them. For each card: every fact must "
                    "come from the material; nothing may break the standing instructions; nothing may suggest travel "
                    "the owner hasn't planned. If a card has a fixable problem, return corrected title/body/"
                    "recommendation. If it can't be fixed, set ok to false.\n\nStanding instructions:\n"
                    + (cards.rules_text(session) or "(none)")),
            user=(f"MATERIAL:\n{material}\n\nDRAFT CARDS:\n{listing}\n\nJSON: "
                  '{"checks": [{"index": 0, "ok": true, "problem": "", "title": "", "body": "", "recommendation": ""}]}'),
            max_tokens=8000, effort="low", schema=_Checks, critical=True, fake=lambda: _Checks(),
        )
        verdicts = {c.index: c for c in res.parsed.checks}
    except (llm.LlmError, llm.BudgetExceeded) as e:
        log.warning("card check skipped: %s", e)
        verdicts = {}
    out = []
    for i, p in enumerate(proposals):
        v = verdicts.get(i)
        if v is not None and not v.ok:
            log.info("card dropped by check: %s (%s)", p.title, v.problem)
            continue
        notes = ["Facts match the material", "Fits your instructions"]
        if any(w in (p.body + " " + " ".join(map(str, (p.facts or {}).values()))).lower()
               for w in ("expected", "reported", "not confirmed", "unconfirmed")):
            notes.append("! Not confirmed by the organizer")
        if v is not None and (v.title or v.body or v.recommendation):
            p.title, p.body = v.title or p.title, v.body or p.body
            p.recommendation = v.recommendation or p.recommendation
            notes.append("Corrected before sending: " + (v.problem or "wording"))
        out.append((p, notes))
    return out


def item_cards(session: Session) -> list[Card]:
    from app.triage import item_brief

    made: list[Card] = []
    fyis_by_area: dict[str, int] = {}
    items = candidates(session)
    for start in range(0, len(items), 30):
        chunk = items[start:start + 30]
        by_id = {i.id: i for i in chunk}
        material = "\n\n".join(f"[{i.topic.name}] " + item_brief(i, 900) for i in chunk)
        user = (f"Today is {_today():%A %B %d, %Y}.\n\nSubjects already on file:\n{subjects_context(session)}\n\n"
                f"NEW ITEMS:\n\n{material}\n\nReturn a card for each item worth one (several items about the same thing "
                "share one card; list all their ids). Leave out items that deserve nothing. JSON: "
                '{"cards": [{"item_ids": [1], "verdict": "decision|fyi", "area": "...", "subject": "...", "title": "...", '
                '"body": "...", "recommendation": "", "case_for": "", "case_against": "", "expires": "", "remind_on": "", '
                '"facts": {"key": "value"}, "sources": ["url"], "why": "...", "done_label": "", "mute_label": "", '
                '"reasons": ["..."]}]}')
        try:
            res = llm.generate(purpose="cos_leader", role="leader", system=system_prompt(session), user=user,
                               max_tokens=12000, effort="medium", schema=_Proposals, critical=False,
                               fake=lambda c=chunk: _Proposals(cards=[_Proposal(
                                   item_ids=[c[0].id], verdict="fyi", area="other", subject=c[0].title[:60],
                                   title=c[0].title[:120], body="(fake) " + (c[0].body or "")[:120])]))
        except llm.BudgetExceeded:
            log.warning("budget reached; chief of staff stops for today")
            break
        proposals = [p for p in res.parsed.cards if p.verdict in ("decision", "fyi") and p.title.strip()]
        for p, notes in check(session, proposals, material):
            ids = [i for i in p.item_ids if i in by_id]
            first = by_id[ids[0]] if ids else None
            area = p.area if p.area in AREAS else "other"
            if p.verdict == "fyi":
                if fyis_by_area.get(area, 0) >= FYI_CAP_PER_AREA:
                    log.info("FYI over the %s cap: %s", area, p.title)
                    continue
                fyis_by_area[area] = fyis_by_area.get(area, 0) + 1
            card = cards.propose(
                session, key=cards.subject_key(area, p.subject or p.title), title=p.title.strip()[:300],
                kind=p.verdict, body=p.body.strip(), area=area, facts={str(k): str(v) for k, v in (p.facts or {}).items()},
                actions=_actions(p.verdict, p), recommendation=p.recommendation.strip(),
                case_for=p.case_for.strip(), case_against=p.case_against.strip(),
                how={"why": p.why, "facts": [f"{k}: {v}" for k, v in (p.facts or {}).items()],
                     "sources": list(dict.fromkeys([s for s in p.sources if str(s).startswith("http")]
                                                   + [by_id[i].url for i in ids if by_id[i].url]))[:6],
                     "checks": notes, "reasons": [r.strip()[:40] for r in p.reasons if r.strip()][:3]},
                evidence=ids, image=images.for_item(first) if first else "", expires_at=_day(p.expires),
            )
            if card is not None:
                made.append(card)
        for it in chunk:
            it.extra = {**(it.extra or {}), "cos_seen": True}
        session.commit()
    return made


# --- cards from the structured parts of the app (no model call needed) ----------------------------------


def urgent_from_alert(session: Session, item: Item, decision) -> Card | None:
    card = _urgent_from_alert(session, item, decision)
    if card is not None and mode(session) == "live":
        from app.cos import emails

        emails.urgent(session, card)
    return card


def _urgent_from_alert(session: Session, item: Item, decision) -> Card | None:
    """A drop the alert check confirmed becomes an urgent card."""
    topic = session.get(Topic, item.topic_id)
    where = (decision.where or "").strip()
    body = " ".join(x for x in (decision.what, f"Where: {where}." if where else "", f"When: {decision.when}." if decision.when else "") if x)
    card = cards.propose(
        session, key=cards.subject_key(topic.slug if topic else "alert", where or item.title[:80]),
        title=(decision.headline or item.title)[:300], kind="urgent", body=body, area="inciardi" if topic and "inciardi" in topic.slug else "other",
        facts={"what": decision.what or item.title, "where": where, "when": decision.when or ""},
        how={"why": f"It matches your alert rule for {topic.name if topic else 'this topic'}.",
             "facts": [x for x in (decision.what, where, decision.when) if x],
             "sources": [item.url] if item.url else [], "checks": ["Confirmed as new by the alert check"]},
        evidence=[item.id], image=images.for_item(item),
    )
    session.commit()
    return card


def _short_label(label: str, limit: int = 60) -> tuple[str, str]:
    """'Lottery results emailed. Selected runners must pay by…' -> ('Lottery results emailed', 'Selected runners…').
    Race research writes long notes into date labels; titles get the first clause, the body gets the rest."""
    import re

    label = (label or "").strip()
    m = re.match(r"(.+?)(?:\.\s+|\s+\(|;\s+|$)(.*)", label, re.S)
    first, rest = (m.group(1).strip(), m.group(2).strip()) if m else (label, "")
    if len(first) > limit:
        cut = first[:limit].rsplit(" ", 1)[0]
        rest = (first[len(cut):].strip() + " " + rest).strip()
        first = cut + "…"
    return first.rstrip(".,;:"), rest.lstrip("(").rstrip(")")


def race_cards(session: Session) -> list[Card]:
    """Registration windows, draws and cutoffs, at the same moments the race alerts use."""
    from app import races

    made = []
    today = races.today()
    for race, d in races.upcoming_dates(session, 8):
        days = (d.date - today).days
        kind = d.kind
        if kind == "other" and any(w in (d.label or "").lower() for w in ("deadline", "pay by", "payment", "closes")):
            kind = "closes"  # "payment deadline if selected" behaves like a closing window
        for which in races.ALERTS.get(kind, ()):
            due = {"today": days == 0, "day": days == 1, "week": 2 <= days <= 7}[which]
            if not due:
                continue
            when = {"today": "today", "day": "tomorrow", "week": f"{d.date:%a %b %-d}"}[which]
            label = d.label or races.KINDS.get(d.kind, "Date")
            short, rest = _short_label(label)
            body = " ".join(x for x in (rest, (race.research_notes or "")[:300]) if x).strip()
            card = cards.propose(
                session, key=cards.subject_key("races", race.name, d.kind, d.date.strftime("%Y-%m-%d")),
                title=f"{race.name}: {short} {when}", kind="urgent" if which == "today" else "decision", area="races",
                body=body + ("" if d.confirmed else " The date is expected, not yet announced."),
                facts={"date": d.date.strftime("%Y-%m-%d"), "stage": which, "confirmed": str(d.confirmed)},
                actions=[{"verb": "done", "label": "Done"}, {"verb": "snooze", "label": "Remind me tomorrow", "arg": "1d"},
                         {"verb": "mute", "label": "Skip this race"}],
                how={"why": f"{race.name} is on your Races page ({race.status}).",
                     "facts": [f"{short}: {d.date:%A %B %-d, %Y}"], "sources": [x for x in (d.url, race.url) if x],
                     "checks": ["Date from the race's official page" if d.confirmed else "! Not confirmed by the organizer"]},
                expires_at=d.date + timedelta(days=1),
            )
            if card is not None:
                made.append(card)
    session.commit()
    return made


def trip_cards(session: Session) -> list[Card]:
    """A trip a week out gets one card with what's booked and what's still open."""
    from app import trips

    made = []
    today = trips.today()
    for trip in trips.upcoming(session, within_days=7):
        if not trip.start_date or trip.start_date <= today:
            continue
        items = trips.items_for(session, trip)
        booked = ", ".join(f"{trips.KIND_LABELS[b.kind].lower()}: {b.title}" for b in items["bookings"][:4]) or "nothing booked yet"
        days = (trip.start_date - today).days
        card = cards.propose(
            session, key=cards.subject_key("trips", str(trip.id), "week out"), area="trips", kind="decision",
            title=f"{trip.name} is {days} day{'s' if days != 1 else ''} out",
            body=f"Booked: {booked}." + (f" Your notes: {trip.notes}" if trip.notes else ""),
            facts={"start": trip.start_date.strftime("%Y-%m-%d")},
            actions=[{"verb": "done", "label": "Looks good"}, {"verb": "task", "label": "Give it a task", "arg": f"trip:{trip.id}"},
                     {"verb": "snooze", "label": "Remind me in 3 days", "arg": "3d"}],
            how={"why": "Trips get one check-in a week before they start.", "facts": [trips.describe(trip)],
                 "sources": [], "checks": ["Bookings from your forwarded confirmations"]},
            expires_at=trip.start_date,
        )
        if card is not None:
            made.append(card)
    session.commit()
    return made


TRIP_REASONS = ["Already booked", "Not our thing", "No room in the plan"]


def trip_finds(session: Session, trip, found: list, rows: list | None = None) -> list[Card]:
    """Trip research finds become cards, checked like any other: things to book ahead are decisions
    (Booked it / Remind me / Not for us); events and ideas go to Worth knowing with "Add to <day>", plus
    "To book only" when they need booking, and "Not for us"."""
    from app import trips

    today = _today()
    rows = rows or [None] * len(found)
    item_by_title = {r.title: r for r in rows if r is not None}
    proposals = []
    for f in found:
        decision = f.kind == "book"
        facts = {k: v for k, v in (("when", f.when), ("book by", f.book_by), ("booking", f.booking_note),
                                   ("city", f.city), ("for", f.for_whom)) if v}
        body = " ".join(x.strip() for x in (f.why, f.booking_note if decision else "",
                                            f"For {f.for_whom}." if f.for_whom else "") if x and x.strip())
        proposals.append(_Proposal(verdict="decision" if decision else "fyi", area="trips", subject=f.title,
                                   title=f.title, body=body, facts=facts, why=f.why,
                                   sources=[f.url] if f.url.startswith("http") else [], remind_on=f.book_by))
    material = (trips._trip_context(session, trip) + "\n\nRESEARCH FOUND TODAY (web search):\n"
                + "\n".join(f"- {f.kind}: {f.title}. {f.why} " + " ".join(f"{k}: {v}." for k, v in (
                    ("when", f.when), ("book by", f.book_by), ("booking", f.booking_note), ("city", f.city),
                    ("for", f.for_whom), ("link", f.url)) if v) for f in found))
    made = []
    for p, notes in check(session, proposals, material):
        decision = p.verdict == "decision"
        happens = _day((p.facts or {}).get("when", ""))
        item = item_by_title.get(p.subject[:500])
        if decision:
            remind = _day(p.remind_on, hour=9)
            later = ({"verb": "snooze", "label": f"Remind me {remind:%b %-d}", "arg": remind.strftime("%Y-%m-%d")}
                     if remind and remind.date() > today.date() else {"verb": "snooze", "label": "Remind me tomorrow", "arg": "1d"})
            actions = [{"verb": "done", "label": "Booked it"}, later, {"verb": "mute", "label": "Not for us"}]
        elif item is not None:
            day = item.starts_at
            actions = ([{"verb": "plan", "label": f"Add to {day:%a %b %-d}" if day else "Add to plan",
                         "arg": f"{day:%Y-%m-%d}" if day else ""}]
                       + ([{"verb": "tobook", "label": "To book only"}] if trips.NEEDS_BOOKING in (item.details or "") else [])
                       + [{"verb": "mute", "label": "Not for us"}])
        else:
            actions = None  # Thanks / Less like this
        card = cards.propose(
            session, key=cards.subject_key("trips", str(trip.id), p.subject or p.title), title=p.title.strip()[:300],
            kind=p.verdict, body=p.body.strip(), area="trips", facts={str(k): str(v) for k, v in (p.facts or {}).items()},
            actions=actions,
            how={"why": p.why or f"Research for {trip.name}.", "facts": [f"{k}: {v}" for k, v in (p.facts or {}).items()]
                 + [trips.describe(trip)], "sources": p.sources[:3], "checks": notes + ["Researched with web search"],
                 "reasons": TRIP_REASONS, "trip_item_id": item.id if item is not None else None},
            expires_at=happens or (trip.start_date if decision else (trip.end_date or trip.start_date)),
        )
        if card is not None:
            made.append(card)
    session.commit()
    return made


def task_card(session: Session, task, trip) -> Card | None:
    """A finished trip task comes back as a card with its picks."""
    from app import trips

    picks = trips.task_picks(task)
    body = task.summary + ("\n\n" + "\n".join(f"- {p.get('name')}" + (f" ({p.get('where')})" if p.get("where") else "")
                                             for p in picks[:6]) if picks else "")
    card = cards.propose(
        session, key=cards.subject_key("trips", "task", str(task.id)), area="trips", kind="decision",
        title=f"{trip.name}: {task.text.splitlines()[0][:120]}", body=body.strip(),
        facts={"summary": task.summary[:300], "picks": ", ".join(p.get("name", "") for p in picks)},
        actions=[{"verb": "done", "label": "Looks good"}, {"verb": "task", "label": "Redo", "arg": f"task:{task.id}"},
                 {"verb": "more", "label": "Tell me more"}],
        how={"why": "You asked for this on the trip page.", "facts": [p.get("why", "") for p in picks[:4] if p.get("why")],
             "sources": [p.get("url") for p in picks if p.get("url")][:6], "checks": ["Researched with web search"]},
    )
    session.commit()
    return card


def reading_card(session: Session, row) -> Card | None:
    """A summarized reading-list link is an FYI for Sunday."""
    card = cards.propose(
        session, key=cards.subject_key("reading", str(row.id)), area="reading", kind="fyi",
        title=row.title or row.url, body=row.summary, facts={"url": row.url},
        how={"why": row.why_it_matters or "You saved it to read.", "facts": [], "sources": [row.url], "checks": []},
    )
    session.commit()
    return card


class _More(llm.Lenient):
    title: str = ""
    body: str = ""
    facts: dict = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)


def tell_me_more(session: Session, card_id: int) -> Card | None:
    """"Tell me more": research the card with web search and bring back a fuller card on the same subject."""
    card = session.get(Card, card_id)
    if card is None:
        return None
    subj = session.get(Subject, card.subject_id)
    res = llm.generate(
        purpose="cos_more", role="leader", system=system_prompt(session),
        user=(f"The owner tapped 'Tell me more' on this card:\n{card.title}\n{card.body}\nSources: {(card.how or {}).get('sources')}\n\n"
              "Use web search to find what they'd want to know next: the specifics, the dates, what it means for them. "
              'Return JSON: {"title": "...", "body": "3-5 plain sentences", "facts": {"k": "v"}, "sources": ["url"]}'),
        max_tokens=3000, effort="medium", schema=_More, web_search=True, max_searches=5, critical=True,
        fake=lambda: _More(title=f"More on: {card.title}", body="(fake) More detail.", facts={"more": "1"}),
    )
    more = res.parsed
    new = cards.propose(
        session, key=subj.key, title=(more.title or card.title)[:300], kind="decision" if card.kind != "fyi" else "fyi",
        body=more.body, area=subj.area, facts={**(subj.facts or {}), **{str(k): str(v) for k, v in more.facts.items()},
                                               "more": str(card.id)},
        how={"why": "You asked me to look into it.", "facts": [f"{k}: {v}" for k, v in more.facts.items()],
             "sources": [x for x in more.sources if str(x).startswith("http")][:6], "checks": ["Researched with web search"]},
        evidence=card.evidence, image=card.image)
    session.commit()
    return new


# --- the cycle step ---------------------------------------------------------------------------------------


def cycle(session: Session) -> str:
    """Run from jobs.cycle when the chief of staff is on."""
    woken = cards.wake_snoozed(session)
    expired = cards.expire_old(session)
    session.commit()
    looked_at = len(candidates(session))
    made = race_cards(session) + trip_cards(session) + item_cards(session)
    if mode(session) == "live":
        from app.cos import emails

        emails.deliver_urgent(session)
    counts = {k: sum(1 for c in made if c.kind == k) for k in cards.KINDS}
    return (f"chief of staff ({mode(session)}): looked at {looked_at} items; {counts['urgent']} urgent, "
            f"{counts['decision']} decisions, {counts['fyi']} FYI, {len(woken)} reminders, {expired} expired")
