"""Chief of Staff emails: urgent card (right away), evening decisions (7pm, only when there are any) and the
Sunday weekly 1:1. Inline-styled tables in the approved Memo look so they render in Gmail and Apple Mail.

Every email's Reply-To is ask@, so a reply goes back to the Chief of Staff (see replies.py).
"""

from __future__ import annotations

import html as h
import re
from urllib.parse import urlparse
from datetime import date, datetime, timedelta

from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import config, emailer, llm, settings_store
from app.cos import cards, links
from app.db import utcnow
from app.models import Card, Newsletter, Subject

INK, MUTED, LINE, CANVAS, ACCENT, URGENT = "#15171a", "#5f646d", "#e2e2de", "#f4f4f2", "#0f5c4a", "#a4271b"
CHG = "#8a6400"  # amber: something still to sort
SERIF = "Newsreader, Georgia, 'Times New Roman', serif"
SANS = "Inter, -apple-system, 'Segoe UI', Arial, sans-serif"


def _esc(s: str) -> str:
    return h.escape(s or "")


def _kick(text: str, urgent: bool = False) -> str:
    return (f'<div style="font:600 11px/1.3 {SANS};letter-spacing:.09em;text-transform:uppercase;'
            f'color:{URGENT if urgent else MUTED};margin:0 0 8px">{_esc(text)}</div>')


def _title(text: str, size: int = 23) -> str:
    return f'<div style="font:600 {size}px/1.25 {SERIF};color:{INK};margin:0 0 10px">{_esc(text)}</div>'


def _p(text: str, size: int = 15, color: str = INK) -> str:
    body = _esc(text).replace("\n", "<br>")
    return f'<div style="font:400 {size}px/1.5 {SANS};color:{color};margin:0 0 12px">{body}</div>'


def _button(label: str, url: str, primary: bool, full: bool) -> str:
    bg, fg, border = (ACCENT, "#ffffff", ACCENT) if primary else ("#ffffff", INK, LINE)
    pad = "12px 14px" if full else "8px 13px"
    disp = "block" if full else "inline-block"
    margin = "0 0 8px" if full else "0 8px 8px 0"
    return (f'<a href="{_esc(url)}" style="display:{disp};margin:{margin};padding:{pad};background:{bg};color:{fg};'
            f'border:1px solid {border};border-radius:4px;font:600 {15 if full else 14}px/1.2 {SANS};text-decoration:none;'
            f'text-align:center">{_esc(label)}</a>')


def _buttons(card: Card, full: bool) -> str:
    return "".join(_button(a.get("label", ""), links.action_url(card.id, a.get("verb", "done"), a.get("arg") or ""),
                           i == 0, full) for i, a in enumerate(card.actions or []))


def _desk_link(card: Card | None = None, label: str = "Open the Desk") -> str:
    url = f"{config.BASE_URL}/" + (f"#card-{card.id}" if card else "")
    return f'<a href="{_esc(url)}" style="color:{ACCENT};text-decoration:underline">{_esc(label)}</a>'


def _box(inner: str) -> str:
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#ffffff;'
            f'border:1px solid {LINE};border-radius:6px;margin:0 0 14px"><tr><td style="padding:20px">{inner}</td></tr></table>')


def card_html(session: Session, card: Card, stacked: bool) -> str:
    subj = session.get(Subject, card.subject_id)
    area = cards.AREA_LABELS.get(subj.area if subj else "", "")
    kind = {"urgent": "Urgent", "decision": "Decision", "fyi": "Worth knowing"}[card.kind]
    inner = _kick(f"{kind}" + (f" · {area}" if area else ""), card.kind == "urgent") + _title(card.title)
    if card.image and card.kind == "urgent":
        inner += (f'<img src="{_esc(card.image)}" alt="" width="536" style="width:100%;max-width:536px;height:auto;'
                  f'border-radius:4px;display:block;margin:0 0 12px">')
    if card.body:
        inner += _p(card.body)
    if card.case_for or card.case_against:
        inner += _p(f"The case for: {card.case_for}\nThe case against: {card.case_against}", 14)
    if card.recommendation:
        inner += (f'<div style="font:400 14.5px/1.5 {SANS};color:{INK};border-top:1px solid {LINE};padding-top:10px;'
                  f'margin:0 0 12px"><b style="color:{ACCENT}">My take:</b> {_esc(card.recommendation)}</div>')
    inner += f'<div style="margin:4px 0 2px">{_buttons(card, stacked)}</div>'
    extra = ""
    if card.status == "open" and cards.amex_offer_store(card, subj) is not None:  # tucked away, next to How I got here
        extra = (f' <span style="color:{MUTED}">·</span> <a href="{_esc(links.action_url(card.id, "nooffer"))}" '
                 f'style="color:{MUTED};text-decoration:underline">{_esc(cards.NO_OFFER_LABEL)}</a>')
    inner += f'<div style="font:500 13.5px/1.4 {SANS};margin-top:6px">{_desk_link(card, "How I got here")}{extra}</div>'
    return _box(inner)


def _wrap(subject: str, inner: str, footer: str, preheader: str = "") -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{_esc(subject)}</title></head>
<body style="margin:0;padding:0;background:{CANVAS}">
<span style="display:none;max-height:0;overflow:hidden;opacity:0">{_esc(preheader)}</span>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{CANVAS}"><tr><td align="center" style="padding:20px 12px">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="width:100%;max-width:600px"><tr><td>
{inner}
<div style="font:400 12.5px/1.5 {SANS};color:{MUTED};padding:4px 4px 0">{footer}</div>
</td></tr></table></td></tr></table></body></html>"""


def _send(session: Session, kind: str, key: str, subject: str, html: str, text: str, sent_cards: list[Card]) -> Newsletter:
    from app import mailcommands

    nl = Newsletter(kind=kind, edition_key=key, subject=subject, markdown=text, html=html,
                    thread_ids=[c.id for c in sent_cards])
    if session.scalar(select(Newsletter.id).where(Newsletter.edition_key == key)):
        nl.edition_key = f"{key}:{utcnow():%H%M%S}"
    session.add(nl)
    session.flush()
    try:
        nl.resend_id = emailer.send(emailer.recipients(session), subject, html, text, reply_to=mailcommands.ask_address())
        nl.sent_at = utcnow()
        for c in sent_cards:
            c.sent_at = nl.sent_at
    except emailer.EmailError as e:
        nl.error = str(e)[:2000]
    session.commit()
    return nl


# --- urgent ------------------------------------------------------------------------------------------


def urgent(session: Session, card: Card, send: bool = True) -> tuple[str, str]:
    subject = card.title[:150]
    footer = ('Reply to tell me anything: "remind me next week," "skip pop-ups outside Boston."<br>'
              f"You only hear from me when something needs you. {_desk_link()}")
    html = _wrap(subject, card_html(session, card, stacked=True), footer, card.body[:110])
    if send:
        _send(session, "cos_urgent", f"cos-urgent:{card.id}", subject, html, f"{card.title}\n\n{card.body}", [card])
    return subject, html


def deliver_urgent(session: Session) -> int:
    rows = list(session.scalars(select(Card).where(Card.kind == "urgent", Card.status == "open", Card.sent_at.is_(None))))
    for c in rows:
        urgent(session, c)
    return len(rows)


# --- evening decisions ------------------------------------------------------------------------------------


def pending_decisions(session: Session) -> list[Card]:
    return list(session.scalars(select(Card).where(Card.kind == "decision", Card.status == "open", Card.sent_at.is_(None))
                                .order_by(Card.created_at)))


def _open_rows(rows: list[Card]) -> str:
    """Open decisions already emailed once: one line each with its main button."""
    out = ""
    for c in rows:
        first = (c.actions or [{}])[0]
        out += (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 8px"><tr>'
                f'<td style="font:400 15px/1.4 {SANS};color:{INK};padding-right:10px">{_esc(c.title)}</td>'
                f'<td align="right" style="white-space:nowrap">{_button(first.get("label", "Open"), links.action_url(c.id, first.get("verb", "done"), first.get("arg") or ""), False, False)}</td>'
                f'</tr></table>')
    return out


def _dates(session: Session, days: int) -> list[tuple[date, str]]:
    """Race dates, trip starts and snooze reminders in the next `days` days, soonest first."""
    from app import races, trips
    from app.cos import leader

    now = utcnow()
    out: list[tuple[date, str]] = []
    for race, d in races.upcoming_dates(session, days):
        out.append((_as_date(d.date), f"{race.name}: {leader._short_label(d.label)[0]}" + ("" if d.confirmed else " (expected)")))
    for t in trips.upcoming(session, within_days=days):
        if t.start_date:
            out.append((_as_date(t.start_date), f"{t.name} starts"))
    for subj in session.scalars(select(Subject).where(Subject.state == "snoozed", Subject.snooze_until <= now + timedelta(days=days))):
        out.append((_as_date(subj.snooze_until), f"Reminder: {subj.title}"))
    return sorted(out, key=lambda x: x[0])


def _as_date(value) -> date:
    return value.date() if isinstance(value, datetime) else value


def _date_rows(dates: list[tuple[date, str]]) -> str:
    soon = datetime.now(config.TZ).date() + timedelta(days=7)
    return "".join(
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:0 0 6px"><tr>'
        f'<td style="font:600 15px/1.4 {SANS};color:{INK};width:74px;vertical-align:top">{d:%a %-d}</td>'
        f'<td style="font:400 15px/1.4 {SANS};color:{INK}">{_esc(label)}</td></tr></table>'
        if d <= soon else
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:0 0 6px"><tr>'
        f'<td style="font:600 15px/1.4 {SANS};color:{INK};width:74px;vertical-align:top">{d:%b %-d}</td>'
        f'<td style="font:400 15px/1.4 {SANS};color:{INK}">{_esc(label)}</td></tr></table>'
        for d, label in dates)


def daily(session: Session, send: bool = True) -> Newsletter | tuple[str, str]:
    """The 7pm daily 1:1 (Mon–Sat): today's decisions, what's coming up, running. (The questions come in the morning.)"""
    now = utcnow()
    box = _trip_box(session, "tomorrow")
    new = [c for c in pending_decisions(session) if c.id not in box.ids]
    older = [c for c in session.scalars(select(Card).where(Card.status == "open", Card.kind.in_(["urgent", "decision"]),
                                                           Card.sent_at.is_not(None)).order_by(Card.created_at))
             if c.id not in box.ids][:4]
    dates = _dates(session, 7)
    if len(dates) < 2:  # a quiet week: show the next few further out
        dates = (dates + [d for d in _dates(session, 60) if d not in dates])[:4]
    done_today = session.scalar(select(func.count(Card.id)).where(
        Card.status == "acted", Card.action_taken.in_(["done", "good"]), Card.acted_at >= now - timedelta(hours=24))) or 0

    n_dec = len(new) + len(older) + box.n_book
    dec = f"{n_dec} decision{'s' if n_dec != 1 else ''}"
    sub = f"{dec} and what's coming up." if n_dec else "A quiet day. Here's what's coming up."

    body = _title("Our daily 1:1", 26) + _p(sub, 14, MUTED) + box.html
    if new or older:
        body += _section("Decisions")
    body += "".join(card_html(session, c, stacked=False) for c in new)
    if older:
        body += _box((_p("Still open", 13, MUTED) if new else "") + _open_rows(older))
    info = ""
    if dates:
        info += _section("Tomorrow and next") + _date_rows(dates)
    run = _running_line(session)
    if run:
        info += _section("Running") + _p(run)
    if info:
        body += _box(info)
    footer = (f"Done today: {done_today} · " if done_today else "") + "Reply to tell me anything. " + _desk_link()
    subject = f"Our daily 1:1 · {datetime.now(config.TZ):%a %b %-d}"
    html = _wrap(subject, body, footer, sub)
    if not send:
        return subject, html
    text = "\n".join([c.title for c in box.cards + new + older] + [label for _, label in dates])
    return _send(session, "cos_daily", f"cos-daily:{datetime.now(config.TZ):%Y-%m-%d}", subject, html, text,
                 [c for c in box.cards if c.sent_at is None] + new)


# --- the trip box (top of the morning scan and the daily 1:1) ----------------------------------------------

TRIP_BOX_DAYS = 45
SOFT = "#eef4f1"


class _TripBox:
    def __init__(self, html: str = "", cards_in: list[Card] | None = None, fresh: bool = False, n_book: int = 0, n_ideas: int = 0):
        self.html, self.cards, self.fresh, self.n_book, self.n_ideas = html, cards_in or [], fresh, n_book, n_ideas

    @property
    def ids(self) -> set[int]:
        return {c.id for c in self.cards}


def _box_row(title: str, url: str, note: str, buttons: str) -> str:
    t = (f'<a href="{_esc(url)}" style="color:{INK};text-decoration:none">{_esc(title)}</a>' if url.startswith("http")
         else _esc(title))
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-top:1px solid {LINE}">'
            f'<tr><td style="padding:10px 0 4px">'
            f'<div style="font:600 15.5px/1.35 {SERIF};color:{INK}">{t}</div>'
            + (f'<div style="font:400 12.5px/1.4 {SANS};color:{MUTED};margin-top:2px">{_esc(note)}</div>' if note else "")
            + f'<div style="margin-top:8px">{buttons}</div></td></tr></table>')


def _small_link(label: str, url: str) -> str:
    return (f'<a href="{_esc(url)}" style="display:inline-block;margin:0 0 8px 2px;font:400 13px/1.2 {SANS};color:{MUTED};'
            f'text-decoration:underline;vertical-align:middle">{_esc(label)}</a>')


def _trip_box(session: Session, when: str) -> _TripBox:
    """The next trip within 45 days: what to book, new ideas ("Add to trip" opens a page to pick the day, "To book
    only") and, when there is one, the plan for today (morning) or tomorrow (evening, with tonight's hotel). Its
    cards leave the other sections."""
    from app import trip_sheet, trips
    from app.models import TripItem

    trip = next((t for t in trips.upcoming(session, within_days=TRIP_BOX_DAYS) if t.start_date), None)
    if trip is None:
        return _TripBox()
    by_key = trips.idea_cards(session, trip)
    open_cards = sorted((c for c in by_key.values() if c.status == "open"), key=lambda c: c.created_at)
    book = [c for c in open_cards if c.kind in ("urgent", "decision")]
    book = sorted(book, key=lambda c: c.sent_at is not None)[:2]  # new ones first
    ideas = [c for c in reversed(open_cards) if c.kind == "fyi" and c.sent_at is None][:3]
    ideas.sort(key=lambda c: next((a.get("arg") for a in c.actions or [] if a.get("verb") == "plan"), "") or "9999")

    rows = ""
    for c in book:
        subj = session.get(Subject, c.subject_id)
        by = trips._parse_when((subj.facts or {}).get("book by", "")) if subj else None
        note = "To book" + (f" · book by {by:%b %-d}" if by else "")
        acts = c.actions or [{"verb": "done", "label": "Booked it"}]
        buttons = _button(acts[0].get("label", "Booked it"), links.action_url(c.id, acts[0].get("verb", "done"), acts[0].get("arg") or ""), True, False)
        if len(acts) > 1:
            buttons += _small_link(acts[1].get("label", ""), links.action_url(c.id, acts[1].get("verb", ""), acts[1].get("arg") or ""))
        rows += _box_row(c.title, ((c.how or {}).get("sources") or [""])[0], note, buttons)
    for c in ideas:
        acts = c.actions or []
        plan = next((a for a in acts if a.get("verb") == "plan"), None)
        day = plan.get("arg") if plan else ""
        item = session.get(TripItem, (c.how or {}).get("trip_item_id") or 0)
        event = item is not None and item.kind == "event"
        on = f"{datetime.strptime(day, '%Y-%m-%d'):%a %b %-d}" if day else ""
        note = f"Event · {on}" if event and on else f"Idea · fits {on}" if on else "Idea · you pick the day on the board"
        if any(a.get("verb") == "tobook" for a in acts):
            note += " · needs tickets"
        # "Add to trip" opens a page of the trip's days (no sign-in); you pick the day there
        buttons = "".join(_button("Add to trip" if a is plan else a.get("label", ""),
                                  links.action_url(c.id, "pick" if a is plan else a["verb"], "" if a is plan else a.get("arg") or ""),
                                  a is plan, False)
                          for a in acts if a.get("verb") in ("plan", "tobook"))
        no = next((a for a in acts if a.get("verb") in ("mute", "dismiss")), {"verb": "dismiss", "label": "Not for us"})
        buttons = (buttons or _button("Thanks", links.action_url(c.id, "done"), True, False)) + _small_link(no["label"], links.action_url(c.id, no["verb"]))
        rows += _box_row(c.title, ((c.how or {}).get("sources") or [""])[0], note, buttons)

    # today's plan in the morning, tomorrow's in the evening: trains, check-ins, the booked dinner
    day = trips.today() + timedelta(days=0 if when == "today" else 1)
    lines = [r for r in trips.plan_lines(session, trip) if r.starts_at and trips._day0(r.starts_at) == day]
    start, end = trips._day0(trip.start_date), trips._day0(trip.end_date or trip.start_date)
    stops = trips.stops_for(session, trip)
    here = trips.stop_on(stops, day) if stops else None
    # the evening email: where you sleep tonight, from the trip sheet ("Hyatt Regency Tokyo · night 2 of 4")
    tonight = trip_sheet.night_stay(session, trip, trips.today()) if when == "tomorrow" else None
    tonight_html = ""
    if tonight:
        if tonight["name"]:
            name = (f'<a href="{_esc(tonight["url"])}" style="color:{INK};text-decoration:underline">{_esc(tonight["name"])}</a>'
                    if tonight["url"] else _esc(tonight["name"]))
            said = name + (f' <span style="color:{MUTED}">· night {tonight["k"]} of {tonight["n"]}</span>' if tonight["n"] > 1 else "")
        else:
            said = (f'<span style="color:{CHG}">{_esc(tonight["flag"])}</span> '
                    f'<a href="{_esc(config.BASE_URL)}/trips/{trip.id}/day/{trips.today():%Y-%m-%d}" style="color:{ACCENT}">Add it</a>')
        tonight_html = (f'<div style="border-top:1px solid {LINE};padding:10px 0;margin-top:2px;font:400 14.5px/1.45 {SANS};color:{INK}">'
                        f'<span style="font:600 11px/1.3 {SANS};letter-spacing:.09em;text-transform:uppercase;color:{MUTED}">Tonight</span>'
                        f'&nbsp; {said}</div>')
    plan_html = ""
    if lines or (start <= day <= end and here):
        label = ("Today" if when == "today" else "Tomorrow") + (f" · Day {(day - start).days + 1}" if start <= day <= end else "")
        label += f" · {here.city}" if here else ""
        items = "".join(
            f'<tr><td style="font:400 13px/1.45 {SANS};color:{MUTED};width:68px;vertical-align:top;white-space:nowrap">'
            f'{_esc(trips.line_time(r))}</td><td style="font:400 14.5px/1.45 {SANS};color:{INK}">{_esc(r.title)}</td></tr>'
            for r in lines) or f'<tr><td style="font:400 14px/1.45 {SANS};color:{MUTED}">Nothing planned yet.</td></tr>'
        plan_html = (f'<div style="border-top:1px solid {LINE};padding-top:10px;margin-top:2px">'
                     f'<div style="font:600 11px/1.3 {SANS};letter-spacing:.09em;text-transform:uppercase;color:{MUTED};margin:0 0 6px">{_esc(label)}</div>'
                     f'<table role="presentation" cellpadding="0" cellspacing="0">{items}</table></div>')
    plan_html = tonight_html + plan_html
    if not rows and not plan_html:
        return _TripBox()
    head = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 8px"><tr>'
            f'<td style="font:600 19px/1.25 {SERIF};color:{INK}">{_esc(trip.name)} <span style="color:{ACCENT}">·</span> {_esc(trips.countdown(trip))}</td>'
            f'<td align="right" style="white-space:nowrap"><a href="{_esc(config.BASE_URL)}/trips/{trip.id}" '
            f'style="font:600 13px/1.2 {SANS};color:{ACCENT};text-decoration:underline">Trip page</a></td></tr></table>')
    html = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{SOFT};'
            f'border:1.5px solid {ACCENT};border-radius:8px;margin:0 0 16px"><tr><td style="padding:16px 18px 10px">'
            f'{head}{rows}{plan_html}</td></tr></table>')
    in_box = book + ideas
    return _TripBox(html, in_box, fresh=bool(plan_html) or any(c.sent_at is None for c in in_box),
                    n_book=len(book), n_ideas=len(ideas))


# --- 6am morning scan ---------------------------------------------------------------------------------------


MORNING_LIST_MAX = 25


def _fyi_row(card: Card, area: str) -> str:
    src = ((card.how or {}).get("sources") or [""])[0]
    host = urlparse(src).netloc.removeprefix("www.") if src.startswith("http") else ""
    title = (f'<a href="{_esc(src)}" style="color:{INK};text-decoration:none">{_esc(card.title)}</a>' if host
             else _esc(card.title))
    meta = " · ".join(x for x in (area, host) if x)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-bottom:1px solid {LINE}">'
            f'<tr><td style="padding:10px 10px 10px 0;vertical-align:top">'
            f'<div style="font:600 16px/1.3 {SERIF};color:{INK}">{title}</div>'
            + (f'<div style="font:400 12.5px/1.4 {SANS};color:{MUTED};margin-top:2px">{_esc(meta)}</div>' if meta else "")
            + f'</td><td align="right" style="padding:10px 0;vertical-align:top;white-space:nowrap">'
            f'<a href="{_esc(links.action_url(card.id, "dismiss"))}" style="font:400 12.5px/1.4 {SANS};color:{MUTED};'
            f'text-decoration:underline">Dismiss</a></td></tr></table>')


def morning(session: Session, send: bool = True) -> Newsletter | tuple[str, str] | None:
    """The 6am morning scan: decisions as cards, today's questions, then every new Worth knowing card as a line.
    Nothing new, no email."""
    from app.cos import questions

    box = _trip_box(session, "today")
    decisions = [c for c in pending_decisions(session) if c.id not in box.ids]
    fyis = [c for c in session.scalars(select(Card).where(Card.status == "open", Card.kind == "fyi", Card.sent_at.is_(None),
                                                          Card.created_at >= utcnow() - timedelta(days=3))
                                       .order_by(Card.created_at.desc())) if c.id not in box.ids]
    questions.ensure_round(session, weekly=datetime.now(config.TZ).weekday() == 6)  # Sunday's ends with a look back
    qs = [q for q in questions.deck(session) if q.status == "waiting"]  # today's, then any still waiting from the week
    sent_today = session.scalar(select(func.count(Newsletter.id)).where(
        Newsletter.kind == "cos_morning", Newsletter.edition_key.like(f"cos-morning:{questions.today()}%")))
    new_qs = not sent_today and any(q.day == questions.today() for q in qs)  # today's round, not yet emailed
    if not decisions and not fyis and not box.fresh and not new_qs:
        return None
    parts = []
    n_dec, n_fyi = len(decisions) + box.n_book, len(fyis) + box.n_ideas
    if n_dec:
        parts.append(f"{n_dec} decision{'s' if n_dec != 1 else ''}")
    if qs:
        parts.append(f"{len(qs)} question{'s' if len(qs) != 1 else ''}")
    if n_fyi:
        parts.append(f"{n_fyi} thing{'s' if n_fyi != 1 else ''} worth knowing")
    sub = (", ".join(parts) or "Your trip today") + "."
    body = _title(f"Good morning · {datetime.now(config.TZ):%a %b %-d}", 26) + _p(sub, 14, MUTED) + box.html
    if decisions:
        body += _section("Decisions") + "".join(card_html(session, c, stacked=False) for c in decisions)
    body += _question_block(session)
    if fyis:
        shown = fyis[:MORNING_LIST_MAX]
        rows = "".join(_fyi_row(c, cards.AREA_LABELS.get((session.get(Subject, c.subject_id) or Subject()).area or "", ""))
                       for c in shown)
        more = len(fyis) - len(shown)
        if more:
            rows += _p(f"…and {more} more on the Desk.", 13, MUTED)
        body += _section("Worth knowing") + _box(rows)
    footer = _desk_link(None, "Open the Desk") + " · Reply to tell me anything."
    subject = f"Good morning: {sub[:-1]}"
    html = _wrap(subject, body, footer, ("; ".join(c.title for c in (box.cards + decisions + fyis)[:3]) or (qs[0].text if qs else ""))[:110])
    if not send:
        return subject, html
    text = "\n".join([c.title for c in box.cards] + [c.title for c in decisions] + [x.text for x in qs[:1]]
                     + [c.title for c in fyis])
    return _send(session, "cos_morning", f"cos-morning:{datetime.now(config.TZ):%Y-%m-%d}", subject, html, text,
                 [c for c in box.cards if c.sent_at is None] + decisions + fyis)


# --- Sunday weekly 1:1 --------------------------------------------------------------------------------------


class _Answer(llm.Lenient):
    label: str = ""
    effect: str = Field(default="none", description="instruction, mute, link or none")
    instruction: str = Field(default="", description="For instruction or mute: the standing instruction this answer means")
    area: str = ""
    mute_prefix: str = Field(default="", description="For mute: the subject key prefix to mute, from the subjects listed")
    link: str = Field(default="", description="For link: an app path like /trips or /races")


def _q_signer() -> URLSafeTimedSerializer:
    from app.share import _secret

    return URLSafeTimedSerializer(_secret(), salt="cos-question")


def answer_url(question: str, answer: _Answer) -> str:
    token = _q_signer().dumps({"q": question[:300], "a": answer.model_dump()})
    return f"{config.BASE_URL}/q/{token}"


def read_answer(token: str) -> tuple[str, _Answer] | None:
    try:
        data = _q_signer().loads(token, max_age=30 * 24 * 3600)
        return data["q"], _Answer(**data["a"])
    except (BadSignature, KeyError, TypeError, ValueError):
        return None


def apply_answer(session: Session, question: str, answer: _Answer) -> tuple[str, str | None]:
    """Returns (confirmation line, path to go to or None)."""
    from app.models import Instruction

    if answer.effect in ("instruction", "mute") and answer.instruction.strip():
        session.add(Instruction(text=answer.instruction.strip()[:500], area=answer.area or "other", source="learned"))
    if answer.effect == "mute" and answer.mute_prefix.strip():
        for subj in session.scalars(select(Subject).where(Subject.key.like(f"{answer.mute_prefix.strip()}%"))):
            subj.state = "muted"
    session.commit()
    if answer.effect == "link" and answer.link.startswith("/") and not answer.link.startswith("//"):
        return "Okay.", answer.link
    return ("Noted. I'll keep that in mind." if answer.effect != "none" else "Okay."), None


def _question_block(session: Session) -> str:
    """Today's questions: the first with its buttons; the rest open on the board, one at a time."""
    from app.cos import questions

    rows = questions.deck(session)
    waiting = [q for q in rows if q.status == "waiting"]
    if not waiting:
        return ""
    q, n = waiting[0], len(waiting)
    deck = questions.deck_url()
    head = f"{n} question{'s' if n != 1 else ''} for you · about {questions.minutes(n)} min"
    ask = (f'<div style="font:400 16px/1.45 {SANS};color:{INK};margin:0 0 10px"><b>{rows.index(q) + 1} of {len(rows)}.</b> '
           f'{_esc(q.text)}</div>')
    if q.kind == "one":
        btns = "".join(_button(o["label"], questions.answer_url(q.id, i), i == 0, False) for i, o in enumerate(q.options or []))
    else:
        btns = _button("Answer on the board", deck, True, False)
    link = f'<a href="{_esc(deck)}" style="color:{ACCENT};text-decoration:underline">start on the board ›</a>'
    fine = f"Answer it here and the other {n - 1} open on the board. Or {link}" if n > 1 else ""
    return _box(_section(head) + ask + f'<div style="margin-top:4px">{btns}</div>'
                + (f'<div style="font:400 13px/1.45 {SANS};color:{MUTED};margin-top:4px">{fine}</div>' if fine else ""))


def _running_line(session: Session) -> str:
    summary = settings_store.get(session, "strava_summary") or ""
    this = re.search(r"This week so far \([^)]*\): ([^\n]+?)\.\s*$", summary, re.M)
    last = re.search(r"Last week \([^)]*\): ([^\n]+?)\.\s*$", summary, re.M)
    avg = re.search(r"averaged ([\d.]+ mi/week)", summary)
    parts = []
    if this:
        parts.append(f"This week (Mon–Sun): {this.group(1)}.")
    if last:
        parts.append(f"Last week: {last.group(1)}.")
    if avg:
        parts.append(f"The four weeks before averaged {avg.group(1).replace('mi/week', 'mi a week')}.")
    return " ".join(parts)


def _section(label: str) -> str:
    return (f'<div style="font:600 11px/1.3 {SANS};letter-spacing:.09em;text-transform:uppercase;color:{MUTED};'
            f'margin:16px 0 8px">{_esc(label)}</div>')


def weekly(session: Session, send: bool = True) -> Newsletter | tuple[str, str]:
    now = utcnow()
    week = now - timedelta(days=7)
    done = list(session.scalars(select(Card).where(Card.status == "acted", Card.acted_at >= week,
                                                   Card.action_taken.in_(["done", "good", "mute", "less"])).order_by(Card.acted_at)))
    still = list(session.scalars(select(Card).where(Card.status == "open", Card.kind.in_(["urgent", "decision"]))
                                 .order_by(Card.created_at)))[:5]
    worth = list(session.scalars(select(Card).where(Card.status == "open", Card.kind == "fyi", Card.created_at >= week)
                                 .order_by(Card.created_at.desc())))

    dates = _dates(session, 8)

    inner = ""
    if done:
        phrase = {"done": "", "mute": "Skipped: ", "less": "Less of: "}
        inner += _section("Done this week") + "".join(
            f'<div style="font:400 15px/1.5 {SANS};color:{INK};margin:0 0 6px"><span style="color:{ACCENT};font-weight:700">✓</span>'
            f'&nbsp; {_esc(phrase.get(c.action_taken, "") + c.title)}</div>' for c in done[:8])
    if still:
        inner += _section("Still open") + _open_rows(still)
    if dates:
        inner += _section("Next week") + _date_rows(dates[:8])
    run = _running_line(session)
    if run:
        inner += _section("Running") + _p(run)
    body = _box(inner or _p("A quiet week. Nothing was decided and nothing is waiting."))
    body += _question_block(session)  # Sunday's round came with the morning scan; this shows what's still waiting
    footer = ""
    if worth:
        sample = ", ".join(c.title for c in worth[:2])
        n = len(worth)
        label = str(n) + (" thing" if n == 1 else " things") + " worth knowing"
        verb = "is" if n == 1 else "are"
        more = "…" if n > 2 else ""
        footer += _desk_link(None, label) + " " + verb + " on your Desk: " + _esc(sample) + more + ".<br>"
    footer += "Reply to tell me anything."
    subject = "Our weekly 1:1"
    html = _wrap(subject, body, footer, "What got done, what's open, and next week's dates.")
    if not send:
        return subject, html
    text = "\n".join([c.title for c in done] + [c.title for c in still] + [label for _, label in dates])
    return _send(session, "cos_weekly", f"cos-weekly:{datetime.now(config.TZ):%G-W%V}", subject, html, text, [])
