"""Subjects and cards: the memory that keeps the chief of staff from repeating itself.

Rules:
- A subject has at most one open card.
- A done or muted subject stays quiet unless its facts change (done) or forever (muted).
- A snoozed subject stays quiet until its snooze date, then gets one reminder card.
- Identical facts never produce a second card.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import Card, Instruction, Subject

KINDS = ("urgent", "decision", "fyi")

DEFAULT_ACTIONS = {
    "urgent": [{"verb": "done", "label": "Got it"}, {"verb": "snooze", "label": "Remind me Friday", "arg": "friday"},
               {"verb": "mute", "label": "Not for me"}],
    "decision": [{"verb": "done", "label": "Done"}, {"verb": "snooze", "label": "Remind me in 3 days", "arg": "3d"},
                 {"verb": "mute", "label": "Not for me"}],
    "fyi": [{"verb": "done", "label": "Thanks"}, {"verb": "less", "label": "Less like this"}],
}
QUIET_AFTER_NO_DAYS = 30  # a subject the owner dismissed or marked "less like this" stays quiet this long
VERBS = {"done", "dismiss", "good", "snooze", "mute", "less", "undo", "more", "task", "unmute", "plan", "tobook", "nooffer"}
# Taps that become a learned instruction, and ask for an optional "why" afterwards.
RULE_PREFIX = {"mute": "Not for me", "less": "Less like this", "good": "More like this"}
ASK_WHY = tuple(RULE_PREFIX)
LIKE_REASONS = ["This topic", "This source", "Useful for a trip"]


def subject_key(*parts: str) -> str:
    """'NYC 2027', 'NYRR renewal' -> 'nyc-2027:nyrr-renewal'."""
    return ":".join(re.sub(r"[^a-z0-9]+", "-", p.lower()).strip("-") for p in parts if p)[:200]


def facts_hash(facts: dict) -> str:
    return hashlib.sha256(json.dumps(facts or {}, sort_keys=True, default=str).encode()).hexdigest()


def get_subject(session: Session, key: str, title: str = "", area: str = "") -> Subject:
    subj = session.scalar(select(Subject).where(Subject.key == key))
    if subj is None:
        subj = Subject(key=key, title=title, area=area)
        session.add(subj)
        session.flush()
    return subj


def open_card(session: Session, subj: Subject) -> Card | None:
    return session.scalar(select(Card).where(Card.subject_id == subj.id, Card.status == "open")
                          .order_by(Card.id.desc()).limit(1))


def should_card(subj: Subject, new_hash: str, now: datetime) -> bool:
    """Whether new information about this subject earns a card."""
    if subj.state == "muted":
        return False
    changed = new_hash != subj.facts_hash
    if subj.state == "snoozed" and subj.snooze_until and subj.snooze_until > now:
        return False  # it comes back when the snooze runs out, not before
    if subj.state == "done":
        return changed
    return changed or not subj.last_card_id


def propose(session: Session, *, key: str, title: str, kind: str, body: str = "", area: str = "",
            facts: dict | None = None, actions: list | None = None, recommendation: str = "",
            case_for: str = "", case_against: str = "", how: dict | None = None, evidence: list | None = None,
            image: str = "", expires_at: datetime | None = None, now: datetime | None = None) -> Card | None:
    """Make a card for a subject if it's warranted. Returns the new card, or None if it would repeat."""
    now = now or utcnow()
    kind = kind if kind in KINDS else "decision"
    facts = facts or {}
    h = facts_hash(facts)
    subj = get_subject(session, key, title, area)
    if not should_card(subj, h, now):
        return None
    if subj.state == "done" and subj.last_card_id:
        # Reworded facts aren't news: after a Dismiss or Less like this, the subject stays quiet for a month.
        last = session.get(Card, subj.last_card_id)
        if (last is not None and last.action_taken in ("dismiss", "less") and last.acted_at
                and last.acted_at > now - timedelta(days=QUIET_AFTER_NO_DAYS)):
            return None
    previous = open_card(session, subj)
    if previous is not None:
        previous.status = "superseded"  # the new card carries the updated facts
    card = Card(subject_id=subj.id, kind=kind, title=title, body=body, recommendation=recommendation,
                case_for=case_for, case_against=case_against, actions=actions or DEFAULT_ACTIONS[kind],
                how=how or {}, evidence=evidence or [], image=image, expires_at=expires_at)
    session.add(card)
    session.flush()
    subj.title, subj.area = title or subj.title, area or subj.area
    subj.facts, subj.facts_hash, subj.last_card_id = facts, h, card.id
    subj.state, subj.snooze_until, subj.updated_at = "open", None, now
    return card


# --- button actions -------------------------------------------------------------------------------


def snooze_until(arg: str, now: datetime) -> datetime:
    """'3d', '1w', 'friday', '2026-12-28' -> when the subject comes back (9am that day, UTC-naive)."""
    arg = (arg or "3d").strip().lower()
    day = now.replace(hour=14, minute=0, second=0, microsecond=0)  # 9am Eastern, roughly
    m = re.fullmatch(r"(\d+)([dw])", arg)
    if m:
        n = int(m.group(1)) * (7 if m.group(2) == "w" else 1)
        return day + timedelta(days=n)
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    if arg in days:
        ahead = (days.index(arg) - now.weekday()) % 7 or 7
        return day + timedelta(days=ahead)
    try:
        return datetime.fromisoformat(arg[:10]).replace(hour=14)
    except ValueError:
        return day + timedelta(days=3)


def apply_action(session: Session, card: Card, verb: str, arg: str = "", now: datetime | None = None) -> str:
    """Record what the owner tapped. Returns the confirmation line for the page."""
    now = now or utcnow()
    if verb not in VERBS:
        raise ValueError(f"unknown action {verb!r}")
    subj = session.get(Subject, card.subject_id)
    if verb == "undo":
        before = card.undo or {}
        if not before:
            return "Nothing to undo."
        subj.state = before.get("state", "open")
        subj.snooze_until = datetime.fromisoformat(before["snooze_until"]) if before.get("snooze_until") else None
        if before.get("instruction_id"):
            rule = session.get(Instruction, before["instruction_id"])
            if rule is not None:
                rule.active = False
        if before.get("trip"):
            from app import trips

            trips.undo_idea(session, before["trip"])
        card.status, card.action_taken, card.acted_at, card.undo, card.reason = "open", "", None, {}, ""
        return "Undone." if before.get("trip") else "Undone. It's back on your desk."
    if verb == "unmute":
        subj.state = "done"  # quiet for these facts, but new facts can bring it back
        return "Unmuted. New developments on this will reach you again."
    card.undo = {"state": subj.state,
                 "snooze_until": subj.snooze_until.isoformat() if subj.snooze_until else None}
    card.status, card.action_taken, card.acted_at = "acted", verb, now
    if verb == "done":
        subj.state = "done"
        if card.kind != "fyi" and subj.key.startswith("trips:"):  # "Booked it": into the trip's day plan
            from app import trips

            extra = trips.booked(session, card)
            if extra:
                card.undo = {**card.undo, "trip": extra, "message": extra["message"]}
                return extra["message"]
        return "Done."
    if verb == "dismiss":  # cleared, not interested; never listed as done
        subj.state = "done"
        return "Dismissed."
    if verb in ("plan", "tobook"):  # a trip idea: into the day plan, or onto the To book list
        from app import trips

        subj.state = "done"
        message, extra = trips.card_verb(session, card, verb, arg)
        card.undo = {**card.undo, "trip": extra, "message": message}
        return message
    if verb == "nooffer":  # an Amex Offer that isn't on your cards: quiet for good, and nothing learned about the store
        subj.state = "muted"
        return NO_OFFER_MESSAGE
    if verb == "snooze":
        subj.state, subj.snooze_until = "snoozed", snooze_until(arg, now)
        return f"Okay. I'll remind you {subj.snooze_until:%a %b %-d}."
    if verb == "mute":
        subj.state = "muted"
        return "Got it. Not for you."
    if verb in ("less", "good"):
        subj.state = "done"  # "good" counts as done; both teach the leader through a standing instruction
        rule = Instruction(text=_rule_text(card, verb), area=subj.area, source="learned", from_card_id=card.id)
        session.add(rule)
        session.flush()
        card.undo = {**card.undo, "instruction_id": rule.id}  # reassigned so the JSON column saves it
        return "Noted. You'll see less like this." if verb == "less" else "Noted. More like this."
    # "more" and "task" start work (research, a trip task); the card stays acted until the result arrives.
    return "On it. You'll get a card when it's ready."


AREA_LABELS = {"inciardi": "Inciardi", "races": "Races", "running": "Running", "trips": "Trips", "travel": "Travel",
               "wallet": "Wallet", "deals": "Deals", "reading": "Reading list", "youtube": "YouTube", "other": ""}
ACTION_WORDS = {"done": "Done", "dismiss": "Dismissed", "good": "More like this", "plan": "Added to the plan",
                "tobook": "On the To book list", "snooze": "Snoozed", "mute": "Not for you", "less": "Less like this",
                "more": "Looking into it", "task": "Task started", "nooffer": "Not on your cards"}
NO_OFFER_LABEL = "Don't have this offer"
NO_OFFER_MESSAGE = "Got it. That offer isn't on your cards, so I won't bring it up again."


def amex_offer_store(card: Card, subj: Subject | None = None) -> str | None:
    """For an Amex Offer card (a store credit or bonus points you add to a card): the store's name, or "" if the title
    doesn't say. None for any other card, which gets no "Don't have this offer"."""
    key = (subj.key if subj is not None else "") or ""
    title = card.title or ""
    if not (re.search(r"\bamex offers?\b", title, re.I) or re.search(r"amex-offers?\b", key)):
        return None
    m = re.match(r"\s*amex offers?\s*:\s*([^,]+)", title, re.I)
    return m.group(1).strip() if m else ""


def confirmation(session: Session, card: Card) -> str:
    """The line shown after a button: matches what apply_action returned."""
    subj = session.get(Subject, card.subject_id)
    verb = card.action_taken
    if card.status == "open":
        return "It's back on your desk."
    if verb == "snooze" and subj.snooze_until:
        return f"Okay. I'll remind you {subj.snooze_until:%a %b %-d}."
    if verb in ("plan", "tobook") or (card.undo or {}).get("message"):
        return (card.undo or {}).get("message") or "Added to your plan."
    return {"done": "Done.", "dismiss": "Dismissed.", "good": "Noted. More like this.", "mute": "Got it. Not for you.", "less": "Noted. You'll see less like this.",
            "nooffer": NO_OFFER_MESSAGE,
            "more": "On it. You'll get a card when it's ready.", "task": "On it."}.get(verb, "Done.")


def _rule_text(card: Card, verb: str, reason: str = "") -> str:
    """'More like this: <title> [site] (reason)'. The site lets a reason like "This source" mean something."""
    src = next((s for s in ((card.how or {}).get("sources") or [])
                if isinstance(s, str) and s.startswith(("https://", "http://"))), "")
    host = (urlparse(src).hostname or "").removeprefix("www.") if src else ""
    return f"{RULE_PREFIX[verb]}: {card.title}" + (f" [{host}]" if host else "") + (f" ({reason})" if reason else "")


def record_reason(session: Session, card: Card, reason: str) -> None:
    """The optional "why" after Not for me / Less like this / More like this becomes part of a learned instruction."""
    reason = (reason or "").strip()[:200]
    if not reason:
        return
    card.reason = reason
    if card.status != "acted" or card.action_taken not in RULE_PREFIX:
        return
    subj = session.get(Subject, card.subject_id)
    rule_id = (card.undo or {}).get("instruction_id")
    rule = session.get(Instruction, rule_id) if rule_id else None
    if rule is not None:
        rule.text = _rule_text(card, card.action_taken, reason)
        return
    rule = Instruction(text=_rule_text(card, card.action_taken, reason), area=subj.area if subj else "",
                       source="learned", from_card_id=card.id)
    session.add(rule)
    session.flush()
    card.undo = {**(card.undo or {}), "instruction_id": rule.id}


def wake_snoozed(session: Session, now: datetime | None = None) -> list[Card]:
    """Snoozes that ran out get one reminder card each (a copy of the last card, marked as a reminder)."""
    now = now or utcnow()
    woken = []
    for subj in session.scalars(select(Subject).where(Subject.state == "snoozed", Subject.snooze_until <= now)):
        last = session.get(Card, subj.last_card_id) if subj.last_card_id else None
        if last is None:
            subj.state = "open"
            continue
        card = Card(subject_id=subj.id, kind="decision" if last.kind == "fyi" else last.kind,
                    title=f"Reminder: {last.title}", body=last.body, recommendation=last.recommendation,
                    actions=[a for a in last.actions if a.get("verb") != "snooze"]
                    + [{"verb": "snooze", "label": "Remind me in a week", "arg": "1w"}],
                    how=last.how, evidence=last.evidence, image=last.image, expires_at=last.expires_at)
        session.add(card)
        session.flush()
        subj.state, subj.snooze_until, subj.last_card_id, subj.updated_at = "open", None, card.id, now
        woken.append(card)
    return woken


def expire_old(session: Session, now: datetime | None = None) -> int:
    """Open cards past their expiry (a pop-up that closed, a deadline that passed) quietly expire."""
    now = now or utcnow()
    rows = list(session.scalars(select(Card).where(Card.status == "open", Card.expires_at.is_not(None),
                                                   Card.expires_at < now)))
    for card in rows:
        card.status = "expired"
    return len(rows)


def rules_text(session: Session) -> str:
    """Active standing instructions, for the leader's prompt."""
    rows = list(session.scalars(select(Instruction).where(Instruction.active).order_by(Instruction.area, Instruction.id)))
    return "\n".join(f"- {r.text}" + (f" ({r.area})" if r.area else "") for r in rows)
