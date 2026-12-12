"""Under the hood: a nightly email on how the board is built, written for the owner as a software engineer.

Fourteen nights from a fixed syllabus (setting hood_start), then a weekly "what changed" every Sunday. Monday to
Saturday is a Trace (one real thing followed through the code, step by step); Sunday is an Essay. Each episode is
written at send time by the "hood" model (Opus) from the current source of that episode's files plus the call log,
job runs and a recent card, so it stays true as the code changes. Every code excerpt and quote is checked word for
word against the source and dropped if it isn't there. Replies (to ask@) are saved and answered first next time.
"""

from __future__ import annotations

import difflib
import html as h
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from pydantic import Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app import config, llm, settings_store, style
from app.db import utcnow
from app.models import Card, HoodSnapshot, Instruction, Item, JobRun, LlmCall, Question, Subject

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
SOURCE_BUDGET = 160_000  # characters of source per episode (about 40K tokens)
DIFF_BUDGET = 120_000
KEEP_SNAPSHOTS = 4

# (title, files, what to cover, the real thing a Trace follows)
SYLLABUS: list[tuple[str, list[str], str, str]] = [
    ("The map: what runs where", ["render.yaml", "app/jobs.py", "app/ingest.py", "app/models.py"],
     "The web service and the cron job on Render sharing one Postgres; the 15-minute tick and the slots it runs "
     "(checks, morning scan, 1:1s, this email); the path from a source to an item to a card to an email; every place "
     "Claude is called (the call log by purpose) and what each cost last week.",
     "Follow yesterday through the job runs: each tick that did something, in order, and what it called."),
    ("One door to Claude", ["app/llm.py", "app/settings_store.py"],
     "llm.generate as the single choke point: roles to models (Haiku for quick jobs, Sonnet for the Chief of Staff, "
     "Opus for trip tasks and this email), the cost ledger in llm_calls, the daily budget and critical calls, the "
     "system prompt's cache_control, effort, server-side fallbacks, and fake mode for tests.",
     "Follow one real call from the call log through generate(), from the role to the recorded cost."),
    ('Structured output, and "Schema is too complex"', ["app/llm.py", "app/cos/questions.py"],
     "How every call gets a validated Pydantic object: schemas passed to messages.parse, the Lenient base class, "
     "extract_json, the Haiku repair pass, and the plain-JSON fallback remembered by schema name and hash after the "
     "API rejected the Chief of Staff's schema on every run from Dec 7.",
     "Follow the daily questions' call on Dec 10, when the API turned the schema down and the fallback took over."),
    ("Getting the world in", ["app/sources/base.py", "app/sources/__init__.py", "app/sources/feeds.py",
                              "app/sources/web.py", "app/ingest.py"],
     "Source kinds (feeds, page watches, sitemaps, Shopify, web searches), dedupe keys, and web-search sources that "
     "are themselves Claude calls with server-side web_search and web_fetch tools, including how a paused turn is "
     "resumed.",
     "Follow one web-search source run: the prompt, the searches, the paused turn if any, and the items it made."),
    ("Triage on Haiku", ["app/triage.py"],
     "The cheap first pass: the brief built for each item, batching, judging against topic briefs and the profile, "
     "what gets dropped, and the urgent path (urgent_check, then alert_text) that emails right away.",
     "Follow one item from this week through triage: its brief, the batch it was in, its score and note."),
    ("The Chief of Staff's main prompt, line by line", ["app/cos/leader.py", "app/cos/cards.py"],
     "The leader's system prompt read closely: why it says to err toward making a card, decision vs FYI, how "
     "subjects and their facts stop repeats, what is in the system prompt vs the user turn, and the proposal schema.",
     "Follow last night's main call: what went into it, what came back, and which proposals became cards."),
    ("The invisible second pass", ["app/cos/leader.py", "app/cos/cards.py"],
     "The checker: draft cards against the source material and the standing rules, fix or drop, the notes in How "
     "I got here, and generator plus verifier as a pattern, with what the second call costs.",
     "Follow one real card from the last two days: the material, the draft, the check, the card, the owner's tap."),
    ("How it learns from your taps", ["app/cos/cards.py", "app/cos/web.py"],
     "Not for me, Less like this and More like this become rules; the reasons offered as one-tap answers; mute and "
     "snooze on subjects; how the rules get back into every prompt, and where they can clash.",
     "Follow one tap from this week to the rule it wrote and the prompts that rule now appears in."),
    ("Daily questions: a tiny language for what an answer changes", ["app/cos/questions.py"],
     "Effects the model proposes (rule_add, rule_off, rule_edit, topic_add, profile_add, mute), validated against "
     "real ids, applied, recorded for Undo; the round's context; and the Dec 10 fixes (answers that saved nothing, "
     "rule numbers in questions, trip notes the writer couldn't see).",
     "Follow one question from this week: how it was written, its effects, the answer and the change it made."),
    ("Email in, and text you can't trust", ["app/inbound.py", "app/mailcommands.py", "app/cos/replies.py"],
     "read@ and ask@, routing and extraction on Haiku, trusted senders, keeping a forwarded email from giving "
     "orders, and replies turned into button actions, standing instructions or a researched answer.",
     "Follow one email in from the last weeks, from the webhook to what it changed."),
    ("Research agents: trips and races", ["app/trips.py", "app/trip_plans.py", "app/races.py"],
     "Calls that search the web several times (caps on searches, allowed domains), turning findings into cards, "
     "PDF trip plans sent as document input, and what keeps research from planning trips the owner didn't ask for.",
     "Follow one trip research run from the call log: the prompt, the searches, the findings and the cards."),
    ("Where the money goes", ["app/llm.py", "app/cos/leader.py"],
     "A week's bill by call site from the call log; the prompt cache: why the main call barely hits (the system "
     "prompt carries profile, rules and subjects that change between runs, and runs are hours apart while the cache "
     "lives minutes) while web search hits within its own loop; which levers would matter at ten times the volume.",
     "Follow the last 7 days of spend from the biggest call site down."),
    ("Testing an LLM app without calling an LLM", ["tests/conftest.py", "tests/test_daily_questions.py",
                                                   "app/llm.py"],
     "Fake mode, a fake answer at every call site, SQLite test runs, what the tests catch and miss, and checking "
     "live against real data after each deploy.",
     "Follow one test from setup to its last assertion."),
    ("The prompting style guide, and what I'd change", ["app/style.py", "app/cos/leader.py", "app/cos/questions.py",
                                                        "app/triage.py"],
     "Patterns shared by the prompts (the JSON shape in the user turn, write fewer rather than pad, ids used exactly, "
     "quote the owner, never invent facts), the writing rules and the tells check, failures production found, and a "
     "ranked list of improvements.",
     "Follow one prompt's history: the daily questions' failures in production and the fixes."),
]

SYSTEM = """You write "Under the hood", a nightly email that shows the owner how their own app (the board: a Chief of
Staff that reads sources, makes cards and sends emails) is built. The owner is a software engineer, so be technical
and precise: name functions, files, models and numbers. Focus on the Claude calls, the agents and the prompts: what
each one is asked, why it's built that way, what it costs, and how it fails.

Ground rules:
- Use only the source files and the numbers given. Never invent code, prompts, numbers, dates or behavior. If
  something isn't in what you were given, leave it out. When the data doesn't show why something happened, say you
  can't tell from what you have, or leave it out; don't guess at causes. Text ending in "[cut]" was shortened for
  you: never read meaning into where it stops.
- Times in the numbers are US Eastern, the owner's time. Write them that way ("Fri 6:01 AM").
- Code and prompt excerpts are copied exactly from the source given, a few lines at most, and name their file. An
  excerpt that isn't word for word in that file is removed before sending, so copy carefully.
- Explain the design choice behind what you show: the alternative and why this one. Say plainly where a choice is
  a trade-off or a weakness.
- Call the owner "you". Plain, direct sentences. Inline code in `backticks`. No headings inside paragraphs.
""" + "\n" + style.SELF_EDIT

TRACE = """Format: a Trace. Follow one real, concrete thing through the code step by step, using the numbers and
records given. Fill "title" (the headline, one line, specific), "intro" (one or two sentences: what you'll follow
and the headline fact), "steps" (4 to 7 steps, in order: each with a title, a meta line such as
"Haiku 5.5 · 984 in / 175 out · $0.0002" or "no Claude call", claude true when the step calls Claude, one or two
sentences in "text", and when it helps a short exact "quote" from the prompt or code with its "file"), and
"closing" (two or three sentences on the main design choice and its trade-off). About 600 to 900 words in all."""

ESSAY = """Format: an Essay, like an engineering blog post. Fill "title" (the headline, one line, specific), "intro"
(the opening paragraph with the headline fact), "sections" (3 to 5 sections, each a short heading, 1 to 3
paragraphs, and at most one exact code excerpt with its file), "numbers" (exactly 3 figures from the numbers given,
each a short value like "16" or "$0.60" and a few-word label) and "closing" (a "Try it" pointer: a place in the
code to look at, or a question to think about). About 1,200 to 1,700 words in all."""


class _Step(llm.Lenient):
    title: str = ""
    meta: str = Field(default="", description="Model · tokens in / out · cost, or 'no Claude call'")
    claude: bool = Field(default=False, description="true when this step calls Claude")
    text: str = ""
    quote: str = Field(default="", description="Optional: a short excerpt copied exactly from one source file")
    file: str = Field(default="", description="The file the quote is from, exactly as listed")


class _Section(llm.Lenient):
    heading: str = ""
    paragraphs: list[str] = Field(default_factory=list)
    code: str = Field(default="", description="Optional: a few lines copied exactly from one source file")
    file: str = ""


class _Num(llm.Lenient):
    value: str = ""
    label: str = ""


class _Reply(llm.Lenient):
    question: str = ""
    answer: str = ""


class _Episode(llm.Lenient):
    subject: str = Field(default="", description="The episode's name for the email subject, under 60 characters, "
                                                 "without 'Under the hood' or a number")
    title: str = ""
    intro: str = ""
    answers: list[_Reply] = Field(default_factory=list, description="One answer per question the owner sent")
    steps: list[_Step] = Field(default_factory=list)
    sections: list[_Section] = Field(default_factory=list)
    numbers: list[_Num] = Field(default_factory=list)
    closing: str = ""
    files: list[str] = Field(default_factory=list, description="The files the episode is about, as listed")


# --- which episode ------------------------------------------------------------------------------------------


def today() -> date:
    return datetime.now(config.TZ).date()


def episode_for(session: Session, day: date) -> int | None:
    """1..14 during the series, 0 for a Sunday "what changed" after it, None for no email that night."""
    try:
        start = date.fromisoformat(settings_store.get(session, "hood_start"))
    except (TypeError, ValueError):
        return None
    n = (day - start).days + 1
    if 1 <= n <= len(SYLLABUS):
        return n
    if n > len(SYLLABUS) and day.weekday() == 6:
        return 0
    return None


def essay_night(day: date) -> bool:
    return day.weekday() == 6


# --- what the writer reads ----------------------------------------------------------------------------------


def _read(path: str) -> str:
    p = (ROOT / path).resolve()
    if ROOT not in p.parents or not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def sources_for(files: list[str]) -> dict[str, str]:
    out, left = {}, SOURCE_BUDGET
    for f in files:
        text = _read(f)
        if not text:
            continue
        if len(text) > left:
            text = text[:max(left, 0)] + "\n# ... (cut here: the rest of the file was too long to include)\n"
        out[f] = text
        left -= len(text)
        if left <= 0:
            break
    return out


def _et(ts: datetime | None) -> str:
    """A stored UTC time as the owner reads it: "Fri 6:01 AM"."""
    if ts is None:
        return "?"
    return ts.replace(tzinfo=timezone.utc).astimezone(config.TZ).strftime("%a %-I:%M %p")


def _cut(text: str | None, n: int) -> str:
    """Shortened on a word, marked, so a cut number never reads as a real one ("$0" from "$0.18")."""
    text = text or ""
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + " [cut]"


def numbers(session: Session) -> str:
    """The week's call log by purpose, yesterday's job runs and calls, and one recent card with its trail."""
    week = utcnow() - timedelta(days=7)
    rows = session.execute(
        select(LlmCall.purpose, LlmCall.model, func.count(LlmCall.id), func.sum(LlmCall.cost_usd),
               func.avg(LlmCall.input_tokens), func.avg(LlmCall.output_tokens), func.avg(LlmCall.cache_read_tokens),
               func.sum(LlmCall.web_searches), func.sum(case((LlmCall.ok.is_(False), 1), else_=0)))
        .where(LlmCall.ts >= week).group_by(LlmCall.purpose, LlmCall.model)
        .order_by(func.sum(LlmCall.cost_usd).desc())).all()
    total = sum(r[3] or 0 for r in rows)
    lines = [f"Claude calls, last 7 days (total ${total:.2f}): purpose, model, calls, failed, avg input / output / "
             "cache-read tokens, web searches, cost"]
    lines += [f"- {p}, {m}, {n} calls, {int(bad or 0)} failed, {int(i or 0)} / {int(o or 0)} / {int(c or 0)}, "
              f"{int(ws or 0)} searches, ${cost or 0:.3f}" for p, m, n, cost, i, o, c, ws, bad in rows]
    day = utcnow() - timedelta(hours=26)
    runs = list(session.scalars(select(JobRun).where(JobRun.started_at >= day).order_by(JobRun.started_at)))
    lines.append("\nJob runs, last 26 hours (US Eastern): job, started, status, detail")
    lines += [f"- {r.job}, {_et(r.started_at)}, {r.status}, {_cut(r.detail, 400)}" for r in runs] or ["- (none)"]
    calls = list(session.scalars(select(LlmCall).where(LlmCall.ts >= day).order_by(LlmCall.ts).limit(60)))
    lines.append("\nEach Claude call, last 26 hours (US Eastern): time, purpose, model, input / output / cache-read tokens, "
                 "searches, cost, error")
    lines += [f"- {_et(c.ts)}, {c.purpose}, {c.model}, {c.input_tokens} / {c.output_tokens} / "
              f"{c.cache_read_tokens}, {c.web_searches}, ${c.cost_usd:.4f}{', ERROR ' + _cut(c.error, 160) if not c.ok else ''}"
              for c in calls] or ["- (none)"]
    lines.append("\n" + _recent_card(session))
    rules = list(session.scalars(select(Instruction).where(Instruction.created_at >= week).order_by(Instruction.id)))
    lines.append("\nRules added this week (source: manual, learned from a tap, or from a question):")
    lines += [f"- [{r.source}] {_cut(r.text, 200)}" for r in rules] or ["- (none)"]
    qs = list(session.scalars(select(Question).where(Question.created_at >= week).order_by(Question.id).limit(20)))
    lines.append("\nDaily questions this week: kind, status, text, answer, what it changed")
    lines += [f"- {q.kind}, {q.status}, {_cut(q.text, 200)} -> {q.answer or {}} -> "
              f"{[c.get('say') for c in (q.changes or [])]}" for q in qs] or ["- (none)"]
    return "\n".join(lines)


def _recent_card(session: Session) -> str:
    since = utcnow() - timedelta(hours=48)
    card = session.scalar(select(Card).where(Card.created_at >= since, Card.kind == "decision", Card.status == "acted")
                          .order_by(Card.created_at.desc()).limit(1)) \
        or session.scalar(select(Card).where(Card.created_at >= since).order_by(Card.created_at.desc()).limit(1))
    if card is None:
        return "A recent card: (none in the last two days)"
    subj = session.get(Subject, card.subject_id)
    items = [session.get(Item, i) for i in (card.evidence or [])[:3]]
    trail = [f"  - item {it.id}: {_cut(it.title, 160)} ({it.url[:160]}), score {it.score}, triage note: {_cut(it.triage_note, 240)}"
             for it in items if it is not None]
    return "\n".join([
        f"A recent card (id {card.id}, {card.kind}, made {_et(card.created_at)} US Eastern):",
        f"  title: {card.title}", f"  body: {_cut(card.body, 400)}",
        f"  subject: {subj.key if subj else '?'} (state {subj.state if subj else '?'})",
        f"  buttons: {[a.get('label') for a in card.actions or []]}",
        f"  How I got here: {card.how}",
        f"  owner's tap: {card.action_taken or 'none yet'}{' (reason: ' + card.reason + ')' if card.reason else ''}",
        "  the items it came from:", *(trail or ["  - (none recorded)"])])


# --- checking excerpts against the source ---------------------------------------------------------------


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text or "")).lower()


def in_source(excerpt: str, sources: dict[str, str], file: str = "") -> bool:
    """Every part of the excerpt (split at an ellipsis) is a run of words in the named file, or any file given."""
    parts = [p for p in re.split(r"…|\.\.\.", excerpt or "") if _words(p)]
    if not parts:
        return False
    texts = [sources[file]] if file in sources else list(sources.values())
    haystacks = [_words(t) for t in texts]
    return all(any(_words(p) in hay for hay in haystacks) for p in parts)


def check(ep: _Episode, sources: dict[str, str]) -> int:
    """Drop excerpts that aren't word for word in the source. Returns how many were dropped."""
    dropped = 0
    for s in ep.steps:
        if s.quote.strip() and not in_source(s.quote, sources, s.file):
            log.info("hood: dropped a quote not in the source: %s", s.quote[:120])
            s.quote, dropped = "", dropped + 1
    for sec in ep.sections:
        if sec.code.strip() and not in_source(sec.code, sources, sec.file):
            log.info("hood: dropped code not in the source: %s", sec.code[:120])
            sec.code, dropped = "", dropped + 1
    ep.files = [f for f in ep.files if f in sources or _read(f)][:6]
    return dropped


# --- the weekly "what changed" ------------------------------------------------------------------------------

SNAPSHOT_GLOBS = ["app/**/*.py", "app/templates/**/*.html", "app/static/*.js", "tests/*.py", "README.md",
                  "render.yaml", "requirements.txt"]


def _tree() -> dict[str, str]:
    out = {}
    for pattern in SNAPSHOT_GLOBS:
        for p in sorted(ROOT.glob(pattern)):
            rel = p.relative_to(ROOT).as_posix()
            if "__pycache__" not in rel and rel not in out:
                out[rel] = _read(rel)
    return out


def snapshot(session: Session) -> HoodSnapshot:
    snap = HoodSnapshot(commit=os.environ.get("RENDER_GIT_COMMIT", "")[:64], files=_tree())
    session.add(snap)
    session.flush()
    old = list(session.scalars(select(HoodSnapshot).order_by(HoodSnapshot.taken_at.desc()).offset(KEEP_SNAPSHOTS)))
    for row in old:
        session.delete(row)
    return snap


def changes(session: Session) -> tuple[dict[str, str], str] | None:
    """Unified diffs since the last snapshot, as (sources for the writer, a summary line), or None if nothing."""
    base = session.scalar(select(HoodSnapshot).order_by(HoodSnapshot.taken_at.desc()).limit(1))
    if base is None:
        return None
    now = _tree()
    before = base.files or {}
    diffs, stats, left = {}, [], DIFF_BUDGET
    for path in sorted(set(now) | set(before)):
        a, b = before.get(path), now.get(path)
        if a == b:
            continue
        lines = list(difflib.unified_diff((a or "").splitlines(), (b or "").splitlines(),
                                          f"a/{path}", f"b/{path}", n=3, lineterm=""))
        added = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---"))
        stats.append(f"{path} ({'new' if a is None else 'deleted' if b is None else 'changed'}, +{added} -{removed})")
        text = "\n".join(lines)
        if left <= 0:
            continue
        if len(text) > min(left, 30_000):
            text = text[:min(left, 30_000)] + "\n... (diff cut here)"
        diffs[f"diff of {path}"] = text
        left -= len(text)
    if not stats:
        return None
    since = base.taken_at
    summary = (f"Changes since {since:%a %b %-d} ({len(stats)} files"
               f"{', commit ' + base.commit[:7] + ' then' if base.commit else ''}):\n" + "\n".join(f"- {s}" for s in stats))
    # the current version of each changed Python file, so excerpts can be checked and quoted from it
    current = {p: now[p] for p in now if p.endswith(".py") and f"diff of {p}" in diffs and now[p]}
    return {**diffs, **sources_for(list(current))}, summary


# --- writing and sending -----------------------------------------------------------------------------------


def _source_block(sources: dict[str, str]) -> str:
    return "\n\n".join(f"===== {name} =====\n{text}" for name, text in sources.items())


def write(session: Session, n: int, day: date, questions: list[dict]) -> tuple[_Episode, dict[str, str], float, int, str]:
    """Write episode n (0 = what changed this week). Returns the episode, its sources, cost, dropped excerpts, kicker."""
    essay = essay_night(day)
    if n:
        title, files, cover, follow = SYLLABUS[n - 1]
        sources = sources_for(files)
        brief = (f"Tonight is episode {n} of {len(SYLLABUS)}: \"{title}\".\nCover: {cover}\n"
                 + ("" if essay else f"The real thing to follow: {follow}\n")
                 + "Earlier episodes: " + "; ".join(t for t, *_ in SYLLABUS[:n - 1]) + "\n"
                 + "Coming next: " + "; ".join(t for t, *_ in SYLLABUS[n:n + 2]))
        kicker = f"UNDER THE HOOD · {n} OF {len(SYLLABUS)}"
    else:
        found = changes(session)
        if found is None:
            raise NothingToSend("no code changes since the last snapshot")
        sources, summary = found
        brief = ("Tonight is the weekly \"what changed\" episode. Explain what changed in the code this week and why "
                 "it matters, most important first, from the diffs and the current files given; group small changes. "
                 f"Focus on anything touching Claude calls, prompts and agents.\n{summary}")
        kicker = "UNDER THE HOOD · WHAT CHANGED"
    asked = ""
    if questions:
        asked = ("\n\nThe owner replied with these questions. Answer each one first, in \"answers\", from the code "
                 "given or what you can say for sure; if the code needed isn't here, say which file to look at.\n"
                 + "\n".join(f"- {q['q']}" for q in questions))
    user = (f"{brief}\n\n{ESSAY if essay else TRACE}{asked}\n\nNumbers from the app:\n{numbers(session)}\n\n"
            f"Source files:\n{_source_block(sources)}\n\n"
            'JSON: {"subject": "", "title": "", "intro": "", "answers": [{"question": "", "answer": ""}], '
            '"steps": [{"title": "", "meta": "", "claude": true, "text": "", "quote": "", "file": ""}], '
            '"sections": [{"heading": "", "paragraphs": [""], "code": "", "file": ""}], '
            '"numbers": [{"value": "", "label": ""}], "closing": "", "files": [""]}')
    res = llm.generate(purpose="hood", role="hood", system=SYSTEM, user=user, max_tokens=9000, effort="medium",
                       schema=_Episode, critical=True, fake=lambda: _fake(n, essay, sources))
    ep: _Episode = res.parsed
    dropped = check(ep, sources)
    return ep, sources, res.cost_usd, dropped, kicker


class NothingToSend(Exception):
    pass


def _fake(n: int, essay: bool, sources: dict[str, str]) -> _Episode:
    first = next(iter(sources), "")
    line = next((ln.strip() for ln in sources.get(first, "").splitlines() if len(ln.strip()) > 20), "")
    return _Episode(
        subject="(fake) An episode", title="(fake) How it works", intro="(fake) Tonight: one thing, followed.",
        steps=[] if essay else [_Step(title="Collected", meta="no Claude call", text="It arrives.", quote=line, file=first),
                                _Step(title="Judged", meta="Haiku 5.5", claude=True, text="It's scored.",
                                      quote="this line is not in any source file", file=first)],
        sections=[_Section(heading="The guard", paragraphs=["Why `generate` matters."], code=line, file=first)] if essay else [],
        numbers=[_Num(value="16", label="calls")] if essay else [],
        closing="(fake) The trade-off.", files=[first, "app/nope.py"])


def minutes(ep: _Episode) -> int:
    words = " ".join([ep.title, ep.intro, ep.closing] + [s.text + " " + s.quote for s in ep.steps]
                     + [" ".join(s.paragraphs) + " " + s.code for s in ep.sections]
                     + [a.answer for a in ep.answers]).split()
    return max(3, round(len(words) / 200))


def build(session: Session, *, day: date | None = None, preview: bool = False) -> tuple[str, str, str, dict] | None:
    """(subject, html, text, info) for the night's episode, or None when there's none. A preview of a night with no
    episode shows the next one."""
    day = day or today()
    n = episode_for(session, day)
    if n is None and preview:
        for k in range(1, 8):
            if episode_for(session, day + timedelta(days=k)) is not None:
                day = day + timedelta(days=k)
                n = episode_for(session, day)
                break
    if n is None:
        return None
    questions = list(settings_store.get(session, "hood_questions") or [])
    try:
        ep, sources, cost, dropped, kicker = write(session, n, day, questions)
    except NothingToSend:
        return None
    essay = essay_night(day)
    name = re.sub(r"^\s*under the hood\b[^:]*:\s*", "", (ep.subject or ep.title).strip(), flags=re.I)[:80]
    subject = f"Under the hood {n}/{len(SYLLABUS)}: {name}" if n else f"Under the hood: what changed this week, {name}"
    kicker = f"{kicker} · {minutes(ep)} MIN"
    model = settings_store.model_for(session, "hood")
    foot = (f"Written by {_model_name(model)} from the code{' at ' + os.environ['RENDER_GIT_COMMIT'][:7] if os.environ.get('RENDER_GIT_COMMIT') else ''}"
            f" for ${cost:.2f}. Every excerpt was checked against the source"
            + (f" ({dropped} that didn't match {'was' if dropped == 1 else 'were'} left out)." if dropped else ".")
            + " Reply with a question and the next episode answers it first.")
    html_body = render_html(ep, kicker, essay)
    text = render_text(ep, kicker, essay)
    info = {"n": n, "day": day.isoformat(), "questions": len(questions), "dropped": dropped, "cost": cost}
    from app.cos import emails

    return subject, emails._wrap(subject, html_body, _esc(foot), preheader=ep.intro[:140]), text + "\n\n" + foot, info


def _model_name(model: str) -> str:
    m = re.match(r"claude-(\w+)-(\d+)-(\d+)", model or "")
    return f"{m[1].title()} {m[2]}.{m[3]}" if m else "Claude"


def send(session: Session) -> str:
    """The nightly job: write tonight's episode and send it."""
    from app.cos import emails

    day = today()
    made = build(session, day=day)
    if made is None:
        if episode_for(session, day) == 0:
            snapshot(session)
            session.commit()
            return "no code changes this week: nothing sent"
        return "no episode tonight"
    subject, html_body, text, info = made
    nl = emails._send(session, "cos_hood", f"cos-hood:{day.isoformat()}", subject, html_body, text, [])
    if nl.error:
        raise RuntimeError(f"Under the hood not sent: {nl.error[:300]}")
    if info["questions"]:
        settings_store.set(session, "hood_questions", (settings_store.get(session, "hood_questions") or [])[info["questions"]:])
    if info["n"] in (0, 1) or essay_night(day):
        snapshot(session)  # Sundays (and night one) mark the start of the next week's "what changed"
    session.commit()
    return (f"sent episode {info['n'] or 'what changed'}: {subject} (${info['cost']:.2f}"
            f"{', ' + str(info['dropped']) + (' excerpt' if info['dropped'] == 1 else ' excerpts') + ' dropped' if info['dropped'] else ''})")


def save_question(session: Session, words: str) -> None:
    """A reply to Under the hood: answered at the top of the next episode."""
    qs = list(settings_store.get(session, "hood_questions") or [])
    qs.append({"q": words.strip()[:1500], "at": utcnow().isoformat(timespec="minutes")})
    settings_store.set(session, "hood_questions", qs[-5:])


# --- rendering ---------------------------------------------------------------------------------------------


def _esc(s: str) -> str:
    return h.escape(s or "", quote=True)


def _inline(s: str) -> str:
    """Escaped text with `code` spans."""
    parts = re.split(r"`([^`]+)`", s or "")
    out = []
    for i, p in enumerate(parts):
        if i % 2:
            out.append(f'<code style="font:12.5px Menlo,Consolas,monospace;background:#f1f1ee;border-radius:3px;'
                       f'padding:0 3px">{_esc(p)}</code>')
        else:
            out.append(_esc(p))
    return "".join(out)


def render_html(ep: _Episode, kicker: str, essay: bool) -> str:
    from app.cos.emails import ACCENT, INK, LINE, MUTED, SANS, SERIF

    p = f"font:400 15px/1.6 {SANS};color:{INK};margin:0 0 12px"
    pre = (f"font:12.5px/1.5 Menlo,Consolas,monospace;color:{INK};background:#f6f6f3;border:1px solid {LINE};"
           "border-radius:4px;padding:10px 12px;margin:4px 0 14px;white-space:pre-wrap;word-break:break-word")
    box = f"background:#eef4f1;border-radius:4px;padding:11px 13px;font:400 14px/1.55 {SANS};color:{INK};margin:14px 0 0"
    out = [f'<div style="font:600 11.5px {SANS};color:{ACCENT};letter-spacing:.02em;margin:0 0 8px">{_esc(kicker)}</div>',
           f'<h1 style="font:600 26px/1.2 {SERIF};color:{INK};margin:0 0 12px">{_esc(ep.title)}</h1>']
    if ep.intro:
        out.append(f'<p style="{p}">{_inline(ep.intro)}</p>')
    if ep.answers:
        qa = "".join(f'<p style="margin:0 0 4px;font:600 14px/1.45 {SANS};color:{INK}">You asked: {_esc(a.question)}</p>'
                     f'<p style="margin:0 0 10px;font:400 14px/1.55 {SANS};color:{INK}">{_inline(a.answer)}</p>'
                     for a in ep.answers if a.answer)
        out.append(f'<div style="border-left:3px solid {ACCENT};padding:2px 0 2px 12px;margin:0 0 16px">{qa}</div>')
    if essay:
        for sec in ep.sections:
            if sec.heading:
                out.append(f'<h2 style="font:600 18px/1.3 {SERIF};color:{INK};margin:18px 0 6px">{_esc(sec.heading)}</h2>')
            out += [f'<p style="{p}">{_inline(par)}</p>' for par in sec.paragraphs if par.strip()]
            if sec.code.strip():
                out.append(f'<pre style="{pre}">{_esc(sec.code.strip(chr(10)))}</pre>'
                           f'<div style="font:400 12px {SANS};color:{MUTED};margin:-10px 0 14px">{_esc(sec.file)}</div>')
        nums = [x for x in ep.numbers if x.value][:3]
        if nums:
            cells = "".join(f'<td valign="top" style="padding:0 8px 0 0;width:33%"><div style="font:600 20px {SANS};'
                            f'color:{INK};white-space:nowrap">{_esc(x.value)}</div><div style="font:400 12px/1.35 {SANS};'
                            f'color:{MUTED}">{_esc(x.label)}</div></td>' for x in nums)
            out.append(f'<div style="border-top:2px solid {INK};padding-top:8px;margin:16px 0 4px"><div style="font:600 '
                       f'12.5px {SANS};color:{INK};margin-bottom:6px">By the numbers</div><table role="presentation" '
                       f'width="100%" cellpadding="0" cellspacing="0"><tr>{cells}</tr></table></div>')
        if ep.closing:
            out.append(f'<div style="{box}"><b>Try it:</b> {_inline(ep.closing)}</div>')
    else:
        rows = []
        for i, s in enumerate(ep.steps, 1):
            dot = (f"background:{ACCENT};color:#ffffff" if s.claude else f"background:#ffffff;color:{ACCENT};"
                   f"border:2px solid {ACCENT};line-height:18px;width:18px;height:18px")
            quote = (f'<div style="font:400 12.5px/1.5 Menlo,Consolas,monospace;color:{INK};border-left:2px solid {LINE};'
                     f'padding-left:8px;margin-top:5px;white-space:pre-wrap;word-break:break-word">{_esc(s.quote)}</div>'
                     f'<div style="font:400 11.5px {SANS};color:{MUTED};padding-left:10px">{_esc(s.file)}</div>'
                     if s.quote.strip() else "")
            rows.append(
                f'<tr><td valign="top" width="30" style="padding:0 0 14px 0"><div style="width:22px;height:22px;'
                f'border-radius:11px;text-align:center;font:600 12px/22px {SANS};{dot}">{i}</div></td>'
                f'<td valign="top" style="padding:0 0 14px 10px;border-left:2px solid #cfe0da">'
                f'<div style="font:600 15px/1.35 {SANS};color:{INK}">{_esc(s.title)}</div>'
                f'<div style="font:400 12.5px/1.4 {SANS};color:{MUTED};margin:1px 0 4px">{_esc(s.meta)}</div>'
                f'<div style="font:400 14.5px/1.55 {SANS};color:{INK}">{_inline(s.text)}</div>{quote}</td></tr>')
        out.append(f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:6px 0 4px">'
                   f'{"".join(rows)}</table>')
        if ep.closing:
            out.append(f'<div style="{box}"><b>The design choice:</b> {_inline(ep.closing)}</div>')
    if ep.files:
        out.append(f'<div style="font:400 12px {SANS};color:{MUTED};margin-top:14px">Files: {_esc(" · ".join(ep.files))}</div>')
    return (f'<div style="background:#ffffff;border:1px solid {LINE};border-radius:6px;padding:22px 22px 18px;'
            f'margin:0 0 12px">{"".join(out)}</div>')


def render_text(ep: _Episode, kicker: str, essay: bool) -> str:
    out = [kicker, "", ep.title, "", ep.intro]
    for a in ep.answers:
        if a.answer:
            out += ["", f"You asked: {a.question}", a.answer]
    if essay:
        for sec in ep.sections:
            out += ["", sec.heading.upper(), *sec.paragraphs]
            if sec.code.strip():
                out += ["", sec.code.strip("\n"), f"({sec.file})"]
        if ep.numbers:
            out += ["", "By the numbers: " + "; ".join(f"{x.value} {x.label}" for x in ep.numbers[:3])]
        if ep.closing:
            out += ["", f"Try it: {ep.closing}"]
    else:
        for i, s in enumerate(ep.steps, 1):
            out += ["", f"{i}. {s.title} ({s.meta})", s.text]
            if s.quote.strip():
                out += [f"   {s.quote.strip()}", f"   ({s.file})"]
        if ep.closing:
            out += ["", f"The design choice: {ep.closing}"]
    if ep.files:
        out += ["", "Files: " + " · ".join(ep.files)]
    return "\n".join(out)
