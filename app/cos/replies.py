"""Replies to Chief of Staff emails (they go to ask@): "remind me after the holidays", "skip NBC stuff",
"why does this matter?". The reply is read against the cards in the email it answers and becomes button
actions, a standing instruction, or a question the Chief of Staff answers with a new card."""

from __future__ import annotations

import logging
import re

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import llm
from app.cos import cards
from app.models import Card, Instruction, Newsletter

log = logging.getLogger(__name__)


class _Act(llm.Lenient):
    card_id: int = 0
    verb: str = Field(default="", description="done, snooze, mute, less, or nooffer (an Amex Offer that isn't on their cards)")
    arg: str = Field(default="", description="For snooze: YYYY-MM-DD, or 3d / 1w")


class _Reading(llm.Lenient):
    actions: list[_Act] = Field(default_factory=list)
    instruction: str = Field(default="", description="A standing instruction the reply asks for, in the owner's words")
    area: str = "other"
    question: str = Field(default="", description="A question the owner asked, if any")


def _base(subject: str) -> str:
    return re.sub(r"^\s*((re|fwd?|aw)\s*:\s*)+", "", subject or "", flags=re.I).strip()


def _replies_to(session: Session, subject: str, kind: str) -> bool:
    base = _base(subject)
    return bool(base) and session.scalar(select(Newsletter.id).where(Newsletter.subject == base, Newsletter.kind == kind)
                                         .limit(1)) is not None


def _cards_for(session: Session, subject: str) -> list[Card]:
    base = _base(subject)
    nl = session.scalar(select(Newsletter).where(Newsletter.subject == base, Newsletter.kind.like("cos_%"))
                        .order_by(Newsletter.id.desc()).limit(1)) if base else None
    ids = list(nl.thread_ids or []) if nl else []
    rows = [session.get(Card, i) for i in ids]
    rows = [c for c in rows if c is not None]
    if not rows:  # a reply to the 1:1 or a fresh email: consider everything open
        rows = list(session.scalars(select(Card).where(Card.status == "open").order_by(Card.created_at.desc()).limit(20)))
    return rows


def handle(session: Session, row, text: str) -> str:
    from app.cos import emails, leader
    from app.mailcommands import own_words

    words = own_words(text)
    if not words:
        row.status, row.error = "ignored", "empty reply"
        return ""
    if _replies_to(session, row.subject, "cos_hood"):  # a question for Under the hood: answered in the next episode
        from app.cos import hood

        hood.save_question(session, words)
        row.status = "processed"
        session.commit()
        return "saved for the next Under the hood"
    candidates = _cards_for(session, row.subject)
    listing = "\n".join(f"[{c.id}] {c.title}" for c in candidates) or "(none)"
    res = llm.generate(
        purpose="cos_reply", role="leader", system=leader.system_prompt(session),
        user=(f"The owner replied to your email (subject: {row.subject}).\n\nCards in that email:\n{listing}\n\n"
              f"Their reply:\n{words}\n\nTurn it into button actions on those cards, a standing instruction if they "
              "asked for one, and/or the question they asked. JSON: {\"actions\": [{\"card_id\": 1, \"verb\": \"snooze\", "
              "\"arg\": \"2026-12-28\"}], \"instruction\": \"\", \"area\": \"other\", \"question\": \"\"}"),
        max_tokens=1200, effort="low", schema=_Reading, critical=True, fake=lambda: _Reading(),
    )
    reading: _Reading = res.parsed
    valid = {c.id: c for c in candidates}
    done = []
    for a in reading.actions:
        if a.card_id in valid and a.verb in ("done", "dismiss", "snooze", "mute", "less", "nooffer") and valid[a.card_id].status == "open":
            done.append(cards.apply_action(session, valid[a.card_id], a.verb, a.arg))
    if reading.instruction.strip():
        session.add(Instruction(text=reading.instruction.strip()[:500], area=reading.area or "other", source="manual"))
        done.append("instruction added")
    session.commit()
    if reading.question.strip():
        card = answer_question(session, reading.question.strip())
        if card is not None:
            emails.urgent(session, card)
            done.append("question answered")
    row.items_created = len(done)
    row.status = "processed"
    return "; ".join(done)


class _Answer(llm.Lenient):
    title: str = ""
    body: str = ""
    sources: list[str] = Field(default_factory=list)


def answer_question(session: Session, question: str) -> Card | None:
    from app.cos import leader

    res = llm.generate(
        purpose="cos_answer", role="leader", system=leader.system_prompt(session),
        user=(f"The owner asked: {question}\n\nAnswer it directly and briefly, using web search when it needs facts. "
              'JSON: {"title": "the answer in one line", "body": "2-5 plain sentences", "sources": ["url"]}'),
        max_tokens=2500, effort="medium", schema=_Answer, web_search=True, max_searches=5, critical=True,
        fake=lambda: _Answer(title="(fake) The answer", body="(fake) Because."),
    )
    a = res.parsed
    card = cards.propose(
        session, key=cards.subject_key("question", question[:80]), title=(a.title or question)[:300], kind="decision",
        body=a.body, area="other", facts={"q": question[:200]},
        actions=[{"verb": "done", "label": "Thanks"}, {"verb": "more", "label": "Tell me more"}],
        how={"why": "You asked by replying to an email.", "facts": [], "sources": [s for s in a.sources if str(s).startswith("http")][:6],
             "checks": ["Researched with web search"]})
    session.commit()
    return card
