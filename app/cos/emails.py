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
from app.models import Card, Item, Newsletter, Subject, Topic

INK, MUTED, LINE, CANVAS, ACCENT, URGENT = "#15171a", "#5f646d", "#e2e2de", "#f4f4f2", "#0f5c4a", "#a4271b"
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
    inner += f'<div style="font:500 13.5px/1.4 {SANS};margin-top:6px">{_desk_link(card, "How I got here")}</div>'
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


# --- app ideas ----------------------------------------------------------------------------------------------


def idea_html(idea) -> str:
    from app.cos import ideas

    kind = "Cut" if idea.kind == "cut" else "New"
    inner = _kick(f"App idea · {kind}" + (" · changes a screen" if idea.touches_ui else "")) + _title(idea.title)
    if idea.noticed:
        inner += (f'<div style="background:{CANVAS};border-radius:4px;padding:10px 12px;font:400 14px/1.5 {SANS};color:{INK};'
                  f'margin:0 0 12px"><b>What I noticed:</b> {_esc(idea.noticed)}</div>')
    if idea.plan:
        inner += _section("What would change") + "".join(
            f'<div style="font:400 14.5px/1.45 {SANS};color:{INK};margin:0 0 4px">•&nbsp; {_esc(p)}</div>' for p in idea.plan)
    if idea.touches_ui and idea.mockup_html:
        inner += (f'<div style="font:500 13.5px/1.4 {SANS};margin:10px 0 0"><a href="{_esc(ideas.url(idea.id, "view", "/mockup"))}" '
                  f'style="color:{ACCENT};text-decoration:underline">See the mockup</a></div>')
    if idea.effect:
        inner += f'<div style="font:400 13px/1.4 {SANS};color:{MUTED};margin:10px 0 12px">{_esc(idea.effect)}</div>'
    inner += (_button("Build it", ideas.url(idea.id, "build"), True, False)
              + _button("Build with changes", ideas.url(idea.id, "edit", "/edit"), False, False)
              + _button("Not now", ideas.url(idea.id, "decline"), False, False))
    return _box(inner)


def _with_idea(session: Session, inner: str, newsletter_id_hint: int | None = None):
    """Append this email's app idea (if App ideas is on and one can be written). Returns (inner, idea)."""
    from app import settings_store
    from app.cos import ideas

    if not settings_store.get(session, "app_ideas"):
        return inner, None
    idea = ideas.for_email(session)
    return (inner + idea_html(idea), idea) if idea is not None else (inner, None)


def ready(session: Session, idea, send: bool = True):
    """'Ready: <change>' with what changed, before/after screenshots, tests, Merge / Request changes."""
    from app.cos import ideas
    from app.models import IdeaShot

    subject = f"Ready: {idea.title}"[:150]
    inner = _kick("Ready to merge") + _title(idea.title)
    lines = [ln.strip().lstrip("-*• ").strip() for ln in (idea.summary or "").splitlines() if ln.strip()]
    if idea.notes.strip():
        lines.append(f"Your note: {idea.notes.strip()}")
    if lines:
        inner += _section("What changed") + "".join(
            f'<div style="font:400 14.5px/1.45 {SANS};color:{INK};margin:0 0 4px">•&nbsp; {_esc(ln)}</div>' for ln in lines[:10])
    shots = list(session.scalars(select(IdeaShot).where(IdeaShot.idea_id == idea.id).order_by(IdeaShot.path, IdeaShot.stage)))
    befores = {s.path: s for s in shots if s.stage == "before"}
    afters = {s.path: s for s in shots if s.stage == "after"}
    pairs = [(befores.get(p), afters[p]) for p in afters][:2]
    if pairs:
        inner += _section("Before and after")
        for b, a in pairs:
            cells = "".join(
                f'<td width="50%" style="padding:0 4px;vertical-align:top"><img src="{_esc(ideas.url(idea.id, "view", f"/shot/{s.id}.png"))}" '
                f'alt="{label} {s.path}" width="260" style="width:100%;height:auto;border:1px solid {LINE};border-radius:4px;display:block">'
                f'<div style="font:400 12px/1.4 {SANS};color:{MUTED};margin-top:4px">{label}: {_esc(s.path)}</div></td>'
                for s, label in ((b, "Before"), (a, "After")) if s is not None)
            inner += f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 10px"><tr>{cells}</tr></table>'
    tests = {"passing": "Tests passing.", "failing": "Tests are failing; you may want to request changes.",
             "didn't run": "The tests didn't run."}.get(idea.tests, "")
    inner += _p(f"{tests} It goes live on the app a few minutes after you merge.".strip())
    inner += (_button("Merge", ideas.url(idea.id, "merge"), True, False)
              + _button("Request changes", ideas.url(idea.id, "changes", "/changes"), False, False))
    if idea.pr_url:
        inner += f'<div style="font:500 13.5px/1.4 {SANS};margin-top:6px"><a href="{_esc(idea.pr_url)}" style="color:{ACCENT}">See it on GitHub</a></div>'
    footer = (f'Nothing ships until you press Merge. <a href="{config.BASE_URL}/changes" style="color:{ACCENT};'
              f'text-decoration:underline">App changes</a>')
    html = _wrap(subject, _box(inner), footer, "Built and tested; ready for you to merge.")
    if not send:
        return subject, html
    return _send(session, "cos_ready", f"cos-ready:{idea.id}:{idea.head_sha[:8]}", subject, html,
                 f"{idea.title}\n\n{idea.summary}\n\nMerge: {ideas.url(idea.id, 'merge')}", [])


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


def _today_context(session: Session) -> str:
    """What came in over the last day, so the daily questions can be about it."""
    since = utcnow() - timedelta(hours=24)
    new_cards = list(session.scalars(select(Card).where(Card.created_at >= since).order_by(Card.created_at.desc()).limit(15)))
    items = list(session.scalars(select(Item).join(Topic).where(Item.fetched_at >= since, Item.score >= 4)
                                 .order_by(Item.score.desc()).limit(15)))
    lines = [f"- card ({c.kind}): {c.title}" for c in new_cards] + [f"- item [{i.topic.name}]: {i.title}" for i in items]
    return "\n".join(lines) or "(nothing new today)"


def daily(session: Session, send: bool = True) -> Newsletter | tuple[str, str]:
    """The 7pm daily 1:1 (Mon–Sat): today's decisions, three one-tap questions, what's coming up, running."""
    now = utcnow()
    box = _trip_box(session, "tomorrow")
    new = [c for c in pending_decisions(session) if c.id not in box.ids]
    older = [c for c in session.scalars(select(Card).where(Card.status == "open", Card.kind.in_(["urgent", "decision"]),
                                                           Card.sent_at.is_not(None)).order_by(Card.created_at))
             if c.id not in box.ids][:4]
    qs = questions(session, 3, today=_today_context(session))
    dates = _dates(session, 7)
    if len(dates) < 2:  # a quiet week: show the next few further out
        dates = (dates + [d for d in _dates(session, 60) if d not in dates])[:4]
    done_today = session.scalar(select(func.count(Card.id)).where(
        Card.status == "acted", Card.action_taken.in_(["done", "good"]), Card.acted_at >= now - timedelta(hours=24))) or 0

    n_dec = len(new) + len(older) + box.n_book
    dec = f"{n_dec} decision{'s' if n_dec != 1 else ''}"
    q = f"{len(qs)} question{'s' if len(qs) != 1 else ''}"
    if n_dec and qs:
        sub = f"{dec}, {q}, and what's coming up."
    elif n_dec:
        sub = f"{dec} and what's coming up."
    elif qs:
        sub = f"No decisions today. {q} and what's coming up."
    else:
        sub = "A quiet day. Here's what's coming up."

    body = _title("Our daily 1:1", 26) + _p(sub, 14, MUTED) + box.html
    if new or older:
        body += _section("Decisions")
    body += "".join(card_html(session, c, stacked=False) for c in new)
    if older:
        body += _box((_p("Still open", 13, MUTED) if new else "") + _open_rows(older))
    body += _question_boxes(qs)
    info = ""
    if dates:
        info += _section("Tomorrow and next") + _date_rows(dates)
    run = _running_line(session)
    if run:
        info += _section("Running") + _p(run)
    if info:
        body += _box(info)
    body, idea = _with_idea(session, body)
    footer = (f"Done today: {done_today} · " if done_today else "") + "Reply to tell me anything. " + _desk_link()
    subject = f"Our daily 1:1 · {datetime.now(config.TZ):%a %b %-d}"
    html = _wrap(subject, body, footer, sub)
    if not send:
        return subject, html
    text = "\n".join([c.title for c in box.cards + new + older] + [x.text for x in qs] + [label for _, label in dates])
    nl = _send(session, "cos_daily", f"cos-daily:{datetime.now(config.TZ):%Y-%m-%d}", subject, html, text,
               [c for c in box.cards if c.sent_at is None] + new)
    _remember_questions(session, qs)
    if idea is not None:
        idea.shown_in = nl.id
        session.commit()
    return nl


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
    """The next trip within 45 days: what to book, new ideas ("Add to Fri Jan 15", "To book only") and, when there
    is one, the plan for today (morning) or tomorrow (evening). Its cards leave the other sections."""
    from app import trips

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
        note = (f"Idea for {datetime.strptime(day, '%Y-%m-%d'):%a %b %-d}" if day else "Idea · no day yet")
        buttons = "".join(_button(a.get("label", ""), links.action_url(c.id, a["verb"], a.get("arg") or ""), a is plan, False)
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
    plan_html = ""
    if lines or (start <= day <= end and here):
        label = ("Today" if when == "today" else "Tomorrow") + (f" · Day {(day - start).days + 1}" if start <= day <= end else "")
        label += f" · {here.city}" if here else ""
        items = "".join(
            f'<tr><td style="font:400 13px/1.45 {SANS};color:{MUTED};width:68px;vertical-align:top;white-space:nowrap">'
            f'{_esc(trips.time_label(r.starts_at))}</td><td style="font:400 14.5px/1.45 {SANS};color:{INK}">{_esc(r.title)}</td></tr>'
            for r in lines) or f'<tr><td style="font:400 14px/1.45 {SANS};color:{MUTED}">Nothing planned yet.</td></tr>'
        plan_html = (f'<div style="border-top:1px solid {LINE};padding-top:10px;margin-top:2px">'
                     f'<div style="font:600 11px/1.3 {SANS};letter-spacing:.09em;text-transform:uppercase;color:{MUTED};margin:0 0 6px">{_esc(label)}</div>'
                     f'<table role="presentation" cellpadding="0" cellspacing="0">{items}</table></div>')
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
    """The 6am morning scan: decisions as cards, then every new Worth knowing card as a line. Nothing new, no email."""
    box = _trip_box(session, "today")
    decisions = [c for c in pending_decisions(session) if c.id not in box.ids]
    fyis = [c for c in session.scalars(select(Card).where(Card.status == "open", Card.kind == "fyi", Card.sent_at.is_(None),
                                                          Card.created_at >= utcnow() - timedelta(days=3))
                                       .order_by(Card.created_at.desc())) if c.id not in box.ids]
    if not decisions and not fyis and not box.fresh:
        return None
    parts = []
    n_dec, n_fyi = len(decisions) + box.n_book, len(fyis) + box.n_ideas
    if n_dec:
        parts.append(f"{n_dec} decision{'s' if n_dec != 1 else ''}")
    if n_fyi:
        parts.append(f"{n_fyi} thing{'s' if n_fyi != 1 else ''} worth knowing")
    sub = (", ".join(parts) or "Your trip today") + "."
    body = _title(f"Good morning · {datetime.now(config.TZ):%a %b %-d}", 26) + _p(sub, 14, MUTED) + box.html
    if decisions:
        body += _section("Decisions") + "".join(card_html(session, c, stacked=False) for c in decisions)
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
    html = _wrap(subject, body, footer, "; ".join(c.title for c in (box.cards + decisions + fyis)[:3])[:110])
    if not send:
        return subject, html
    text = "\n".join([c.title for c in box.cards] + [c.title for c in decisions] + [c.title for c in fyis])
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


class _Question(llm.Lenient):
    text: str = ""
    answers: list[_Answer] = Field(default_factory=list)


class _Questions(llm.Lenient):
    questions: list[_Question] = Field(default_factory=list)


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


def questions(session: Session, n: int = 2, today: str | None = None) -> list[_Question]:
    """One-tap questions. Sunday's look ahead a month; the daily ones (`today` given) start from what came in today."""
    from app import trips
    from app.cos.leader import subjects_context, system_prompt

    plans = [trips.describe(t) for t in trips.upcoming(session)] or ["none"]
    asked = "\n".join(f"- {r.get('q', '')}" for r in (settings_store.get(session, "cos_recent_questions") or [])[-30:])
    words = {1: "one question", 2: "two questions", 3: "three questions"}.get(n, f"{n} questions")
    soon = trips.upcoming(session, within_days=45)
    if today is not None:
        focus = (f"What came in today:\n{today}\n\nWrite the {words} whose answers would most change what you bring the "
                 "owner. Prefer questions about things that came in today (does this kind of drop, offer, race or deal "
                 "count for them?), then a goal you're unsure of or a rule that may be stale.")
        if soon and n >= 2:
            focus += (f" Make one of them about {soon[0].name}: something whose answer changes what you find or book "
                      "for it (pace, food, who wants what on which day, what's worth booking). Its 'instruction' should "
                      "name the trip.")
    else:
        focus = (f"Write the {words} whose answers would most change what you bring the owner next month (a goal "
                 "you're unsure of, a trip you don't know about, a rule that may be stale).")
    try:
        res = llm.generate(
            purpose="cos_questions", role="leader", system=system_prompt(session),
            user=(f"Trips planned: {'; '.join(plans)}\nSubjects on file:\n{subjects_context(session, 40)}\n\n"
                  f"Questions already asked recently (don't repeat or rephrase them):\n{asked or '(none)'}\n\n"
                  f"{focus} Each has exactly two one-tap "
                  "answers. For each answer say what it does: 'instruction' (add a standing instruction, write it), 'mute' "
                  "(also mute subjects starting with a key prefix from the list), 'link' (open an app page: /trips, /races, "
                  "/wallet, /instructions) or 'none'. JSON: {\"questions\": [{\"text\": \"...\", \"answers\": [{\"label\": "
                  "\"Yes\", \"effect\": \"instruction\", \"instruction\": \"...\", \"area\": \"races\", \"mute_prefix\": \"\", "
                  "\"link\": \"\"}]}]}"),
            max_tokens=1500, effort="low", schema=_Questions, critical=True,
            fake=lambda: _Questions(questions=[_Question(text="Anything coming up I should know about?", answers=[
                _Answer(label="Nothing planned", effect="none"), _Answer(label="Add a trip", effect="link", link="/trips")])]),
        )
        return [q for q in res.parsed.questions if q.text and len(q.answers) >= 2][:n]
    except (llm.LlmError, llm.BudgetExceeded):
        return []


def _remember_questions(session: Session, qs: list[_Question]) -> None:
    """Sent questions, so the next ones don't repeat them."""
    if not qs:
        return
    recent = list(settings_store.get(session, "cos_recent_questions") or [])
    recent += [{"q": q.text[:300], "d": f"{datetime.now(config.TZ):%Y-%m-%d}"} for q in qs]
    settings_store.set(session, "cos_recent_questions", recent[-40:])
    session.commit()


def _question_boxes(qs: list[_Question]) -> str:
    lead_text = {1: "A question for you", 2: "Two questions for you", 3: "Three questions for you"}.get(len(qs), "Questions for you")
    out = ""
    for i, q in enumerate(qs):
        lead = f'<div style="font:400 13px/1.4 {SANS};color:{MUTED};margin:0 0 6px">{lead_text}</div>' if i == 0 else ""
        btns = "".join(_button(a.label, answer_url(q.text, a), j == 0, False) for j, a in enumerate(q.answers[:2]))
        out += _box(lead + _title(q.text, 18) + f'<div style="margin-top:4px">{btns}</div>')
    return out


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
    qs = questions(session)
    body += _question_boxes(qs)
    idea_block, idea = _with_idea(session, "")
    body += idea_block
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
    nl = _send(session, "cos_weekly", f"cos-weekly:{datetime.now(config.TZ):%G-W%V}", subject, html, text, [])
    _remember_questions(session, qs)
    if idea is not None:
        idea.shown_in = nl.id
        session.commit()
    return nl
