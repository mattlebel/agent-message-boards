"""Daily questions: a round of 5, 8 or 10 a day (8 to start) so the Chief of Staff can write rules, tune and add
topics, and learn about the owner. The 6am morning scan shows the first question; the board asks the rest one at a
time.

One Sonnet call writes the round (plus up to 4 extras for "Answer 4 more") from the rules, topics, profile, the
last day's cards and the reasons typed on them. Every answer records what it changed in `Question.changes`, so the
done screen lists it with Undo. Day one is a kick-off of 10 getting-to-know-you questions; Sunday's round ends with
one look back at the week. Unanswered questions wait on the Desk for a week; a skipped one comes back once, after
two weeks; "Don't ask about this" ends it.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import config, llm, settings_store
from app.db import utcnow
from app.models import Card, Instruction, Item, Question, Source, Subject, Topic

log = logging.getLogger(__name__)

PER_DAY = (5, 8, 10)
DEFAULT_PER_DAY = 8
KICKOFF = 10
MORE = 4
WAIT_DAYS = 7
SKIP_BACK_DAYS = 14
LOOK_BACK = "Anything I missed this week? Anything I should have left out?"
EFFECTS = ("rule_add", "rule_off", "rule_edit", "topic_add", "topic_off", "topic_edit", "profile_add", "mute")
SHOWN = ("waiting", "answered", "skipped", "never")


def today() -> str:
    return f"{datetime.now(config.TZ):%Y-%m-%d}"


def _day_before(day: str, days: int) -> str:
    return f"{datetime.strptime(day, '%Y-%m-%d') - timedelta(days=days):%Y-%m-%d}"


def per_day(session: Session) -> int:
    n = settings_store.get(session, "cos_questions_per_day")
    return n if n in PER_DAY else DEFAULT_PER_DAY


# --- signed links: an email button answers question 1, and the board opens without signing in ---------------


def _signer() -> URLSafeTimedSerializer:
    from app.share import _secret

    return URLSafeTimedSerializer(_secret(), salt="cos-questions")


def deck_url() -> str:
    return f"{config.BASE_URL}/questions?t={_signer().dumps({'deck': 1})}"


def deck_ok(token: str) -> bool:
    if not token:
        return False
    try:
        return _signer().loads(token, max_age=(WAIT_DAYS + 1) * 24 * 3600).get("deck") == 1
    except (BadSignature, AttributeError, TypeError, ValueError):
        return False


def deck_token() -> str:
    return _signer().dumps({"deck": 1})


def answer_url(question_id: int, option: int) -> str:
    return f"{config.BASE_URL}/qa/{_signer().dumps({'q': question_id, 'o': option})}"


def read_answer(token: str) -> tuple[int, int] | None:
    try:
        data = _signer().loads(token, max_age=30 * 24 * 3600)  # like card buttons; an old question just opens the board
        return int(data["q"]), int(data["o"])
    except (BadSignature, KeyError, TypeError, ValueError):
        return None


# --- writing the round ---------------------------------------------------------------------------------------


class _Effect(llm.Lenient):
    do: str = Field(default="", description="rule_add, rule_off, rule_edit, topic_add, topic_off, topic_edit, "
                                            "profile_add or mute")
    text: str = Field(default="", description="The rule, the topic's brief, or the profile line. In a many or words "
                                              "question, {picked} or {words} stands for the answer")
    area: str = ""
    rule_id: int = 0
    topic_id: int = 0
    name: str = Field(default="", description="topic_add and topic_edit: the topic's name")
    query: str = Field(default="", description="topic_add: what to search the web for, twice a day")
    prefix: str = Field(default="", description="mute: a subject key prefix from the subjects listed")
    say: str = Field(default="", description="What it changed, a few words: 'Rule off: Chicago 2027 is a priority race'")


class _Option(llm.Lenient):
    label: str = ""
    on: bool = Field(default=False, description="many: ticked to start with, because you already know it")
    effects: list[_Effect] = Field(default_factory=list)


class _Ask(llm.Lenient):
    kind: str = Field(default="one", description="one, many or words")
    area: str = ""
    why: str = Field(default="", description="Where it comes from, a few words: 'A clash in your rules'")
    text: str = ""
    options: list[_Option] = Field(default_factory=list)
    effects: list[_Effect] = Field(default_factory=list, description="many and words: what the answer does")
    hint: str = Field(default="", description="many and words: what the answer becomes, one short line")
    about: str = Field(default="", description="A few words naming what it's about, for 'Don't ask about this'")


class _Round(llm.Lenient):
    questions: list[_Ask] = Field(default_factory=list)
    extras: list[_Ask] = Field(default_factory=list)


SYSTEM = """You are the owner's chief of staff. Once a day you ask them a short round of questions, about three minutes
in all, so you can write better rules, tune the topics you watch, and know them better. Your answers to their answers
are concrete: each answer button says exactly what it changes (a rule added, turned off or reworded; a topic added,
paused or rebriefed; a line added to their profile), and they can undo it.

How to write a round:
- Most questions are one tap (kind "one"): 2 or 3 short answer labels (4 at most), the likeliest first. Labels are
  two to five words, the answer itself ("Not running it", "London only"), never "Yes"/"No" alone when a clearer
  label fits.
- Every answer that tells you something saves it, so the rest of the board learns it too: a profile_add line for a
  fact about them ("Flies economy, upgrades when possible."), or a rule when it's about what to show or skip
  ("Only flag Inciardi drops in Boston or NYC."). Only an answer that tells you nothing new ("Still waiting to
  hear") has no effects.
- Use "many" when they'd pick several from a list (programs they don't use, cities, races): 3 to 8 chips, with
  "on": true on the ones you already know. Its effects use {picked}, e.g. a rule "Skip offers and status matches for
  {picked}". Give a hint saying what it becomes.
- Use "words" only when no list fits (a goal time, a name). Its effects use {words}. Give a hint.
- "why" is the small line under the question: where it comes from ("A clash in your rules", "From a reason you
  gave", "Checking a call I made today", "Getting to know you", "A topic that may not fit any more").
- Plain, friendly, short: under 30 words a question. Call the owner "you". Quote their own words when you can.
- They never see rule or topic numbers: in the question, the labels and "say", name a rule by its words (your rule
  "Chicago 2027 is a priority race"), never "rule 8". The ids go only in rule_id and topic_id.
- Never ask what their profile, rules or trip notes already answer. Never repeat or rephrase a question already asked. Never ask
  about anything under "Don't ask about".
- Use rule and topic ids exactly as listed. rule_edit's text is the full new wording. topic_add needs a name, a brief
  (text) and a web search query. profile_add is one line about them, written as a fact ("No pets.").
- Write fewer rather than pad with weak ones."""

FOCUS_DAILY = """A mix for today:
- one or two checks on the last day's cards ("was this worth a card?", "does this kind of offer count for you?")
- one or two rule clean-ups: rules that clash, rules that could mean two things, rules that are out of date
- one topic, in turn: still useful, too much, too little, or a new topic worth adding
- one from the reasons they typed on cards, or a pattern in their taps
- a few to get to know them: gaps in the profile, upcoming trips and races"""

FOCUS_KICKOFF = """This is the first round: a kick-off to get to know them. Cover their goal races and times, who they
travel with and how, the points programs and cards they use (and don't), what's worth an urgent email, and what you
should never bring up. Mix one-tap, pick-several and a few words."""


def _context(session: Session) -> str:
    from app import races, trips
    from app.cos import cards, leader
    from app.wallet import profile_text

    rules = list(session.scalars(select(Instruction).order_by(Instruction.area, Instruction.id)))
    topics = list(session.scalars(select(Topic).order_by(Topic.id)))
    month = utcnow() - timedelta(days=30)
    reasons = list(session.scalars(select(Card).where(Card.reason != "", Card.acted_at >= month)
                                   .order_by(Card.acted_at.desc()).limit(25)))
    week = utcnow() - timedelta(days=7)
    taps: dict[str, dict[str, int]] = {}
    for verb, area in session.execute(select(Card.action_taken, Subject.area).join(Subject, Subject.id == Card.subject_id)
                                      .where(Card.status == "acted", Card.acted_at >= week)):
        word = cards.ACTION_WORDS.get(verb, verb).lower()
        taps.setdefault(area or "other", {}).setdefault(word, 0)
        taps[area or "other"][word] += 1
    new_cards = list(session.scalars(select(Card).where(Card.created_at >= utcnow() - timedelta(hours=24))
                                     .order_by(Card.created_at.desc()).limit(20)))
    asked = list(session.scalars(select(Question).where(Question.status.in_(SHOWN), Question.created_at >= utcnow() - timedelta(days=90))
                                 .order_by(Question.id.desc()).limit(80)))
    never = [q.about or q.text for q in asked if q.status == "never"]

    def said(q: Question) -> str:
        a = q.answer or {}
        return a.get("label") or ", ".join(a.get("picked") or []) or a.get("words") or ""

    lines = [
        "Profile:\n" + (profile_text(session).strip() or "(empty)"),
        "Rules (id, area, source, state):\n" + ("\n".join(
            f"[{r.id}] ({r.area or 'other'}, {r.source}{'' if r.active else ', off'}) {r.text}" for r in rules) or "(none)"),
        "Topics (id, state, priority, brief):\n" + ("\n".join(
            f"[{t.id}] {t.name} ({'on' if t.active else 'paused'}, priority {t.priority}): {(t.description or '')[:300]}"
            for t in topics) or "(none)"),
        "Reasons they typed on cards (last 30 days):\n" + ("\n".join(
            f"- {cards.ACTION_WORDS.get(c.action_taken, c.action_taken)} on \"{c.title}\": \"{c.reason}\"" for c in reasons)
            or "(none)"),
        "Their taps this week, by area:\n" + ("\n".join(
            f"- {area}: " + ", ".join(f"{n} {w}" for w, n in sorted(counts.items())) for area, counts in sorted(taps.items()))
            or "(none)"),
        "Cards from the last day:\n" + ("\n".join(f"- ({c.kind}, {c.status}) {c.title}" for c in new_cards) or "(none)"),
        "Trips: " + ("; ".join(trips.describe(t) + (f", notes: \"{' '.join(t.notes.split())[:300]}\"" if t.notes else "")
                               for t in trips.upcoming(session)) or "none"),
        "Races they're aiming at: " + ("; ".join(f"{r.name} ({r.status}{', ' + r.notes[:120] if r.notes else ''})"
                                                 for r in races.active_races(session)) or "none"),
        "Subjects on file (for mute prefixes):\n" + leader.subjects_context(session, 30),
        "Questions already asked (don't repeat or rephrase):\n" + ("\n".join(
            f"- [{q.status}] {q.text}" + (f" -> {said(q)}" if said(q) else "") for q in asked) or "(none)"),
        "Don't ask about:\n" + ("\n".join(f"- {x}" for x in never) or "(nothing yet)"),
    ]
    return "\n\n".join(lines)


def _fake_round() -> _Round:
    return _Round(questions=[
        _Ask(kind="one", area="races", why="Getting to know you", about="2027 goal race",
             text="Is a spring marathon in 2027 your main goal?", options=[
                 _Option(label="Yes, spring", effects=[_Effect(do="profile_add", text="Main 2027 goal: a spring marathon.",
                                                               say="Profile: spring marathon is the 2027 goal")]),
                 _Option(label="Fall instead", effects=[_Effect(do="profile_add", text="Main 2027 goal: a fall marathon.",
                                                                say="Profile: fall marathon is the 2027 goal")]),
                 _Option(label="No goal race yet")]),
        _Ask(kind="many", area="wallet", why="From reasons you gave", about="points programs",
             text="Which of these programs don't you use?",
             options=[_Option(label="Bilt", on=True), _Option(label="Choice"), _Option(label="Wyndham")],
             effects=[_Effect(do="rule_add", area="wallet", text="Skip offers and status matches for {picked}.",
                              say="New rule: skip {picked}")],
             hint="Becomes one rule: skip offers and status matches for these."),
        _Ask(kind="words", area="running", why="Getting to know you", about="goal time",
             text="What time are you after in your next marathon?",
             effects=[_Effect(do="profile_add", text="Marathon goal time: {words}.", say="Profile: goal time {words}")],
             hint="Goes in your profile."),
    ], extras=[
        _Ask(kind="one", area="travel", why="Getting to know you", about="travel companions",
             text="Who do you usually travel with?", options=[
                 _Option(label="With family", effects=[_Effect(do="profile_add", text="Usually travels with family.")]),
                 _Option(label="Mostly solo", effects=[_Effect(do="profile_add", text="Usually travels solo.")])]),
    ])


def _effects(raw: list[_Effect], rules: dict[int, str], topic_ids: set[int]) -> list[dict]:
    from app.cos.leader import AREAS

    out = []
    for e in raw:
        do = (e.do or "").strip()
        if do not in EFFECTS:
            continue
        d = {"do": do, "say": _no_ids((e.say or "").strip(), rules, quote=False)[:140]}
        text = (e.text or "").strip()[:500]
        if do in ("rule_off", "rule_edit"):
            if e.rule_id not in rules:
                continue
            d["rule_id"] = e.rule_id
        if do in ("topic_off", "topic_edit"):
            if e.topic_id not in topic_ids:
                continue
            d["topic_id"] = e.topic_id
        if do in ("rule_add", "rule_edit", "profile_add", "topic_add") and not text:
            continue
        if do in ("rule_add", "rule_edit", "profile_add", "topic_add", "topic_edit") and text:
            d["text"] = text
        if do == "rule_add":
            d["area"] = e.area if e.area in AREAS else "other"
        if do in ("topic_add", "topic_edit") and (e.name or "").strip():
            d["name"] = e.name.strip()[:200]
        if do == "topic_edit" and not (d.get("text") or d.get("name")):
            continue
        if do == "topic_add":
            if not d.get("name") or not (e.query or "").strip():
                continue
            d["query"] = e.query.strip()[:300]
        if do == "mute":
            prefix = (e.prefix or "").strip()
            if ":" not in prefix:
                continue
            d["prefix"] = prefix[:120]
        out.append(d)
    return out


RULE_REF = re.compile(r"\b([Rr])ule #?(\d+)\b(?![/\d])")


def _no_ids(s: str, rules: dict[int, str], quote: bool = True) -> str:
    """They never see rule numbers: 'Rule 22 says' becomes 'Your rule "..." says' (or just 'Rule' in a short line)."""
    def name(m: re.Match) -> str:
        rule = rules.get(int(m[2]))
        if not quote or not rule:
            return f"{m[1]}ule"
        return f"{'Y' if m[1] == 'R' else 'y'}our rule “{_short(rule, 60)}”"
    return RULE_REF.sub(name, s)


def _keep_answer(row: dict) -> None:
    """A one-tap question whose answers change nothing (a get-to-know-you question written without effects): each
    answer still goes in the profile, so the rest of the board learns it, not just the next round of questions."""
    if any(o["effects"] for o in row["options"]):
        return
    about = row["about"] if row["about"] != row["text"] else ""
    for o in row["options"]:
        head = (about[:1].upper() + about[1:]) if about else row["text"].rstrip("?")
        line = f"{head}: {o['label']}."
        o["effects"] = [{"do": "profile_add", "say": f"Profile: {_short(line)}", "text": line}]


def _clean(ask: _Ask, rules: dict[int, str], topic_ids: set[int]) -> dict | None:
    from app.cos.leader import AREAS

    kind = ask.kind if ask.kind in ("one", "many", "words") else "one"
    text = _no_ids((ask.text or "").strip(), rules)
    if not text:
        return None
    row = {"kind": kind, "area": ask.area if ask.area in AREAS else "other", "why": (ask.why or "").strip()[:200],
           "text": text[:600], "hint": (ask.hint or "").strip()[:300], "about": (ask.about or text).strip()[:200],
           "options": [], "effects": []}
    if kind == "one":
        row["options"] = [{"label": _no_ids(o.label.strip(), rules, quote=False)[:60],
                           "effects": _effects(o.effects, rules, topic_ids)}
                          for o in ask.options if (o.label or "").strip()][:4]
        if len(row["options"]) < 2:
            return None
        _keep_answer(row)
    else:
        row["effects"] = _effects(ask.effects, rules, topic_ids)
        if not row["effects"]:
            return None
        if kind == "many":
            row["options"] = [{"label": o.label.strip()[:60], "on": bool(o.on)} for o in ask.options if (o.label or "").strip()][:10]
            if len(row["options"]) < 2:
                return None
    return row


def _write(session: Session, n: int, kickoff: bool) -> tuple[list[dict], list[dict]]:
    words = f"up to {n} questions"
    focus = FOCUS_KICKOFF if kickoff else FOCUS_DAILY
    try:
        res = llm.generate(
            purpose="cos_questions", role="leader", system=SYSTEM,
            user=(f"{_context(session)}\n\n{focus}\n\nWrite {words} in \"questions\", the best first, and up to {MORE} "
                  "more good ones in \"extras\" for a day they want to answer more. The first question is a one-tap "
                  "question. JSON: {\"questions\": [{\"kind\": \"one\", \"area\": \"races\", \"why\": \"...\", \"text\": "
                  "\"...\", \"options\": [{\"label\": \"...\", \"on\": false, \"effects\": [{\"do\": \"rule_off\", "
                  "\"rule_id\": 3, \"say\": \"Rule off: ...\"}]}], \"effects\": [], \"hint\": \"\", \"about\": \"...\"}], "
                  "\"extras\": []}"),
            max_tokens=9000, effort="low", schema=_Round, critical=True, fake=_fake_round,
        )
    except (llm.LlmError, llm.BudgetExceeded) as e:
        log.warning("daily questions not written: %s", e)
        return [], []
    rules = dict(session.execute(select(Instruction.id, Instruction.text)).all())
    topic_ids = set(session.scalars(select(Topic.id)))
    asks = [r for r in (_clean(a, rules, topic_ids) for a in res.parsed.questions) if r][:n]
    extras = [r for r in (_clean(a, rules, topic_ids) for a in res.parsed.extras) if r][:MORE]
    ones = [i for i, a in enumerate(asks) if a["kind"] == "one"]
    if ones and ones[0]:  # the email shows the first question, so it has to be a tap
        asks.insert(0, asks.pop(ones[0]))
    return asks, extras


def _look_back() -> dict:
    return {"kind": "words", "area": "other", "why": "One look back at the week", "text": LOOK_BACK,
            "hint": "I'll turn it into a rule or a note in your profile.", "about": "the weekly look back",
            "options": [], "effects": [{"do": "interpret", "say": ""}]}


def expire(session: Session) -> None:
    cutoff = _day_before(today(), WAIT_DAYS)
    for q in session.scalars(select(Question).where(Question.status.in_(("waiting", "spare")), Question.day < cutoff)):
        q.status = "expired"


def ensure_round(session: Session, *, weekly: bool = False) -> list[Question]:
    """Today's round, written once (the morning scan, or a preview of it). Sunday's ends with a look back."""
    day = today()
    have = list(session.scalars(select(Question).where(Question.day == day, Question.status.in_(SHOWN))
                                .order_by(Question.position)))
    if have or session.scalar(select(func.count(Question.id)).where(Question.day == day, Question.status == "spare")):
        return have
    expire(session)
    kickoff = not session.scalar(select(func.count(Question.id)))
    n = KICKOFF if kickoff else per_day(session)
    back = list(session.scalars(select(Question).where(
        Question.status == "skipped", Question.skips == 1,
        Question.answered_at <= utcnow() - timedelta(days=SKIP_BACK_DAYS)).order_by(Question.id).limit(2)))
    want = n - len(back) - (1 if weekly else 0)
    asks, extras = _write(session, want, kickoff) if want > 0 else ([], [])
    rows: list[Question] = []
    for a in asks:
        rows.append(Question(day=day, status="waiting", **a))
    for q in back:  # a skipped question comes back once
        q.day, q.status = day, "waiting"
        rows.append(q)
    if weekly and (asks or back):
        rows.append(Question(day=day, status="waiting", **_look_back()))
    for i, q in enumerate(rows):
        q.position = i
        session.add(q)
    for i, a in enumerate(extras):
        session.add(Question(day=day, status="spare", position=100 + i, **a))
    session.commit()
    return rows


def more(session: Session) -> int:
    """Answer 4 more: the extras written with the latest round join it."""
    day = latest_day(session)
    spares = list(session.scalars(select(Question).where(Question.day == day, Question.status == "spare")
                                  .order_by(Question.position).limit(MORE))) if day else []
    top = session.scalar(select(func.max(Question.position)).where(Question.day == day, Question.status.in_(SHOWN))) or 0
    for i, q in enumerate(spares):
        q.status, q.position = "waiting", top + 1 + i
    session.commit()
    return len(spares)


# --- the board: one at a time ---------------------------------------------------------------------------------


def latest_day(session: Session) -> str | None:
    return session.scalar(select(func.max(Question.day)).where(Question.status.in_(SHOWN)))


def deck(session: Session) -> list[Question]:
    """The questions on the board now: the latest round, then anything older still waiting (up to a week)."""
    day = latest_day(session)
    if not day:
        return []
    cutoff = _day_before(today(), WAIT_DAYS)
    rows = list(session.scalars(select(Question).where(Question.status.in_(SHOWN), Question.day >= cutoff)
                                .order_by(Question.day.desc(), Question.position)))
    return ([q for q in rows if q.day == day]
            + sorted((q for q in rows if q.day != day and q.status == "waiting"), key=lambda q: (q.day, q.position)))


def waiting_count(session: Session) -> int:
    return sum(1 for q in deck(session) if q.status == "waiting")


def spares_left(session: Session) -> int:
    day = latest_day(session)
    return session.scalar(select(func.count(Question.id)).where(Question.day == day, Question.status == "spare")) or 0 if day else 0


def minutes(n: int) -> int:
    return max(1, round(n * 0.4))


def took(rows: list[Question]) -> str:
    """'8 answered in about 3 minutes'."""
    times = sorted(q.answered_at for q in rows if q.status == "answered" and q.answered_at)
    n = len(times)
    if not n:
        return "Nothing answered"
    head = f"{n} answered"
    span = (times[-1] - times[0]).total_seconds()
    if n == 1 or span > 3 * 3600:
        return head
    if span < 60:
        return f"{head} in under a minute"
    m = round(span / 60)
    return f"{head} in about {m} minute{'s' if m != 1 else ''}"


# --- answers -------------------------------------------------------------------------------------------------


def _join(labels: list[str]) -> str:
    if len(labels) <= 1:
        return "".join(labels)
    return ", ".join(labels[:-1]) + " and " + labels[-1]


def _short(text: str, n: int = 70) -> str:
    text = text.strip().rstrip(".")
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _slug(session: Session, name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "topic"
    slug, n = base, 2
    while session.scalar(select(Topic.id).where(Topic.slug == slug)):
        slug, n = f"{base}-{n}", n + 1
    return slug


class _Take(llm.Lenient):
    instruction: str = Field(default="", description="A standing rule their words mean, or empty")
    area: str = ""
    profile_line: str = Field(default="", description="A fact about them for the profile, or empty")


def _interpret(session: Session, words: str) -> list[dict]:
    """Sunday's look back: turn their words into a rule and/or a profile line."""
    from app.cos import cards

    try:
        res = llm.generate(
            purpose="cos_questions", role="leader", system=SYSTEM,
            user=(f"Rules now:\n{cards.rules_text(session) or '(none)'}\n\nYou asked: \"{LOOK_BACK}\"\nThey said: \"{words}\"\n\n"
                  "Turn it into at most one standing rule and at most one line for their profile (either can be empty). "
                  "JSON: {\"instruction\": \"\", \"area\": \"other\", \"profile_line\": \"\"}"),
            max_tokens=600, effort="low", schema=_Take, critical=True, fake=lambda: _Take(instruction=words),
        )
        take: _Take = res.parsed
    except (llm.LlmError, llm.BudgetExceeded):
        take = _Take(instruction=words)
    out = []
    if take.instruction.strip():
        out.append({"do": "rule_add", "text": take.instruction.strip()[:500], "area": take.area or "other", "say": ""})
    if take.profile_line.strip():
        out.append({"do": "profile_add", "text": take.profile_line.strip()[:300], "say": ""})
    return out


def _do(session: Session, q: Question, e: dict) -> dict | None:
    from app.cos.leader import AREAS

    do, say = e.get("do"), (e.get("say") or "").strip()
    if do == "rule_add":
        area = e.get("area") or q.area or "other"
        rule = Instruction(text=e["text"], area=area if area in AREAS else "other", source="question")
        session.add(rule)
        session.flush()
        return {"do": do, "id": rule.id, "say": say or f"New rule: {_short(rule.text)}"}
    if do == "rule_off":
        rule = session.get(Instruction, e.get("rule_id") or 0)
        if rule is None or not rule.active:
            return None
        rule.active = False
        return {"do": do, "id": rule.id, "say": say or f"Rule off: {_short(rule.text)}"}
    if do == "rule_edit":
        rule = session.get(Instruction, e.get("rule_id") or 0)
        if rule is None:
            return None
        old, rule.text = rule.text, e["text"]
        return {"do": do, "id": rule.id, "old": old, "say": say or f"Rule reworded: {_short(rule.text)}"}
    if do == "topic_off":
        topic = session.get(Topic, e.get("topic_id") or 0)
        if topic is None or not topic.active:
            return None
        topic.active = False
        return {"do": do, "id": topic.id, "say": say or f"Topic paused: {topic.name}"}
    if do == "topic_edit":
        topic = session.get(Topic, e.get("topic_id") or 0)
        if topic is None:
            return None
        old = {"name": topic.name, "description": topic.description}
        topic.name = e.get("name") or topic.name
        topic.description = e.get("text") or topic.description
        return {"do": do, "id": topic.id, "old": old, "say": say or f"Topic: {topic.name}"}
    if do == "topic_add":
        topic = Topic(slug=_slug(session, e["name"]), name=e["name"], description=e["text"], priority=3)
        topic.sources.append(Source(kind="websearch", name=f"Web search: {_short(e['query'], 60)}", config={"query": e["query"]}))
        session.add(topic)
        session.flush()
        return {"do": do, "id": topic.id, "say": say or f"New topic: {topic.name}"}
    if do == "profile_add":
        line = e["text"].strip()
        profile = settings_store.get(session, "profile") or ""
        if line.lower() in profile.lower():
            return None
        settings_store.set(session, "profile", (profile.rstrip() + "\n" + line).strip())
        return {"do": do, "line": line, "say": say or f"Profile: {_short(line)}"}
    if do == "mute":
        subs = list(session.scalars(select(Subject).where(Subject.key.like(f"{e['prefix']}%"), Subject.state != "muted")))
        if not subs:
            return None
        old = {str(s.id): s.state for s in subs}
        for s in subs:
            s.state = "muted"
        return {"do": do, "old": old, "say": say or f"Muted {len(subs)} subject{'s' if len(subs) != 1 else ''}"}
    return None


def _fill(e: dict, value: str) -> dict:
    out = dict(e)
    for k in ("text", "say", "name"):
        if out.get(k):
            out[k] = out[k].replace("{picked}", value).replace("{words}", value)
    return out


def answer(session: Session, q: Question, *, option: int | None = None, picked: list[str] | None = None,
           words: str = "") -> list[dict]:
    """Apply an answer. Returns what it changed (also saved on the question, for Undo)."""
    if q.status != "waiting":
        return q.changes or []
    effects: list[dict] = []
    if q.kind == "one":
        opts = q.options or []
        if option is None or not 0 <= option < len(opts):
            raise ValueError("no such answer")
        q.answer = {"label": opts[option]["label"]}
        effects = list(opts[option].get("effects") or [])
    elif q.kind == "many":
        labels = [o["label"] for o in q.options or []]
        chosen = [p for p in labels if p in set(picked or [])]
        q.answer = {"picked": chosen}
        if chosen:
            effects = [_fill(e, _join(chosen)) for e in q.effects or []]
    else:
        words = (words or "").strip()[:500]
        q.answer = {"words": words}
        if words:
            for e in q.effects or []:
                effects += _interpret(session, words) if e.get("do") == "interpret" else [_fill(e, words)]
    changes = [c for c in (_do(session, q, e) for e in effects) if c]
    q.status, q.changes, q.answered_at = "answered", changes, utcnow()
    return changes


def skip(session: Session, q: Question) -> None:
    if q.status == "waiting":
        q.status, q.skips, q.answered_at = "skipped", (q.skips or 0) + 1, utcnow()


def never(session: Session, q: Question) -> None:
    if q.status in ("waiting", "skipped"):
        q.status, q.answered_at = "never", utcnow()


def undo(session: Session, q: Question) -> None:
    """Put back everything the answer changed; the question waits again so it can be answered differently."""
    for ch in reversed(q.changes or []):
        do = ch.get("do")
        if do in ("rule_add", "rule_off", "rule_edit"):
            rule = session.get(Instruction, ch.get("id") or 0)
            if rule is None:
                continue
            if do == "rule_add":
                session.delete(rule)
            elif do == "rule_off":
                rule.active = True
            else:
                rule.text = ch.get("old") or rule.text
        elif do in ("topic_add", "topic_off", "topic_edit"):
            topic = session.get(Topic, ch.get("id") or 0)
            if topic is None:
                continue
            if do == "topic_add":
                if session.scalar(select(func.count(Item.id)).where(Item.topic_id == topic.id)):
                    topic.active = False  # it already found things: pause it rather than lose them
                else:
                    session.delete(topic)
            elif do == "topic_off":
                topic.active = True
            else:
                topic.name = (ch.get("old") or {}).get("name") or topic.name
                topic.description = (ch.get("old") or {}).get("description", topic.description)
        elif do == "profile_add":
            profile = settings_store.get(session, "profile") or ""
            lines = profile.split("\n")
            if ch.get("line") in lines:
                lines.remove(ch["line"])
                settings_store.set(session, "profile", "\n".join(lines).strip())
        elif do == "mute":
            for sid, state in (ch.get("old") or {}).items():
                subj = session.get(Subject, int(sid))
                if subj is not None and subj.state == "muted":
                    subj.state = state
    q.status, q.answer, q.changes, q.answered_at = "waiting", {}, [], None
    if q.day < _day_before(today(), WAIT_DAYS - 1):
        q.day = today()  # still on the board for a while


def from_questions(session: Session, kind: str, days: int = 60) -> dict:
    """What questions changed lately, for the "From a question" marks: topic ids or profile lines -> date."""
    out: dict = {}
    rows = session.scalars(select(Question).where(Question.status == "answered",
                                                  Question.answered_at >= utcnow() - timedelta(days=days)))
    for q in rows:
        for ch in q.changes or []:
            if kind == "topic" and ch.get("do", "").startswith("topic_"):
                out[ch.get("id")] = q.answered_at
            elif kind == "profile" and ch.get("do") == "profile_add":
                out[ch.get("line")] = q.answered_at
    return out
