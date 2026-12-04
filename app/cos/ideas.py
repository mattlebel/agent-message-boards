"""App ideas: one suggested change to the app at the bottom of the evening and Sunday emails.

Ideas alternate between a cut (pages you don't open, sources that find nothing, things that cost money for
little) and something new built around what you actually use and track. "Build it" opens a GitHub issue that
Claude Code (the GitHub Action) turns into a pull request; the app follows it, waits for the tests and the
screenshot workflow, emails "Ready" with Merge / Request changes, and merges on your click.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import config, llm
from app.cos import github
from app.db import utcnow
from app.models import AppIdea, Card, IdeaShot, InboundEmail, Item, LlmCall, PageView, ReadingItem, Source, Subject, Topic

log = logging.getLogger(__name__)

SIDEBAR_PAGES = {"desk": "Desk", "trips": "Trips", "races": "Races", "wallet": "Wallet", "reading": "Reading list",
                 "topics": "Topics & sources", "youtube": "YouTube", "profile": "Profile", "instructions": "Instructions",
                 "strava": "Strava", "settings": "Settings", "newsletters": "Email log", "changes": "App changes"}


# --- usage ------------------------------------------------------------------------------------------------


def record_view(session: Session, page: str) -> None:
    if not page:
        return
    day = datetime.now(config.TZ).strftime("%Y-%m-%d")
    row = session.scalar(select(PageView).where(PageView.page == page, PageView.day == day))
    if row is None:
        session.add(PageView(page=page, day=day, count=1))
    else:
        row.count += 1
    session.commit()


def signals(session: Session) -> str:
    """Plain facts about how the app is used, for the idea writer."""
    now = utcnow()
    lines = []
    since35 = (datetime.now(config.TZ) - timedelta(days=35)).strftime("%Y-%m-%d")
    views = dict(session.execute(select(PageView.page, func.sum(PageView.count)).where(PageView.day >= since35)
                                 .group_by(PageView.page)).all())
    first_view = session.scalar(select(func.min(PageView.day)))
    if first_view:
        lines.append(f"Page visits since {first_view} (tracking started then): "
                     + ", ".join(f"{label} {views.get(key, 0)}" for key, label in SIDEBAR_PAGES.items()))

    since14 = now - timedelta(days=14)
    carded: set[int] = set()
    for ev in session.scalars(select(Card.evidence).where(Card.created_at >= since14)):
        carded.update(ev or [])
    src_lines = []
    for src in session.scalars(select(Source).join(Topic).where(Source.active, Topic.active)):
        ids = list(session.scalars(select(Item.id).where(Item.source_id == src.id, Item.fetched_at >= since14)))
        hit = sum(1 for i in ids if i in carded)
        src_lines.append(f"{src.topic.name} / {src.name} ({src.kind}{', every %d min' % src.interval_minutes if src.interval_minutes else ''}): "
                         f"{len(ids)} items, {hit} became cards" + (f", failing: {src.last_error[:60]}" if src.last_error else ""))
    lines.append("Sources, last 14 days:\n" + "\n".join(f"- {s}" for s in src_lines))

    since30 = now - timedelta(days=30)
    by_area: dict[str, Counter] = defaultdict(Counter)
    for card, area in session.execute(select(Card, Subject.area).join(Subject, Subject.id == Card.subject_id)
                                      .where(Card.created_at >= since30)):
        by_area[area or "other"]["cards"] += 1
        if card.action_taken:
            by_area[area or "other"][card.action_taken] += 1
    if by_area:
        lines.append("Cards and your taps by area, last 30 days: " + "; ".join(
            f"{a}: " + ", ".join(f"{k} {v}" for k, v in c.most_common()) for a, c in by_area.items()))

    reading = session.scalar(select(func.count(ReadingItem.id)).where(ReadingItem.created_at >= since30)) or 0
    read_at = session.scalar(select(func.count(InboundEmail.id)).where(InboundEmail.received_at >= since30)) or 0
    lines.append(f"Reading list links saved in 30 days: {reading}. Emails forwarded in: {read_at}.")
    costs = session.execute(select(LlmCall.purpose, func.sum(LlmCall.cost_usd)).where(LlmCall.ts >= now - timedelta(days=7))
                            .group_by(LlmCall.purpose).order_by(func.sum(LlmCall.cost_usd).desc()).limit(8)).all()
    if costs:
        lines.append("Claude spend by job, last 7 days: " + ", ".join(f"{p} ${c / 7:.2f}/day" for p, c in costs))
    return "\n\n".join(lines)


# --- writing ideas ---------------------------------------------------------------------------------------


class _Idea(llm.Lenient):
    kind: str = Field(default="new", description="cut or new")
    title: str = Field(default="", description="The change, as an imperative headline")
    noticed: str = Field(default="", description="One or two sentences: what in the usage data led to this")
    plan: list[str] = Field(default_factory=list, description="2-4 short steps describing exactly what would change")
    effect: str = Field(default="", description="One line: daily savings for a cut, and the one-time build cost (about $1-5)")
    touches_ui: bool = Field(default=False, description="True if a page or email would look different")
    mockup_html: str = Field(default="", description="If touches_ui: a small HTML sketch of the changed screen (see instructions)")


IDEA_RULES = """You suggest one change to the owner's personal app ("The Board": a Chief of Staff that turns news, races,
trips and deals into cards). Base it on the usage data, not on guesses.
A CUT removes or slows something that costs money or attention and isn't used: a page nobody opens, a source whose
items never become cards, a job that costs more than it's worth. Say what it saves.
A NEW idea builds on what the owner actually interacts with and tracks: the areas they tap most, the inputs they
keep up to date. Keep it small enough to build in one pull request.
Never repeat an idea already suggested (listed below), never suggest something the app already does, and never
suggest travel or anything that needs a new paid service. Plain words, no hype.
For mockup_html: plain HTML only, no scripts or styles, using these classes: <div class="dc"> card,
<span class="kick"> small label, <span class="ttl"> title, <span class="txt"> text, <div class="brow"> button row,
<span class="b pri"> main button, <span class="b"> button. Under 1500 characters."""


def _past(session: Session) -> str:
    rows = list(session.scalars(select(AppIdea).order_by(AppIdea.id.desc()).limit(40)))
    return "\n".join(f"- [{r.kind}, {r.status}] {r.title}" for r in rows) or "(none yet)"


def _write(session: Session, *, user_text: str, kind: str | None, source: str) -> AppIdea | None:
    from app.cos.leader import system_prompt

    want = (f"Write one {kind.upper()} idea." if kind else "Decide whether this is a cut or a new idea.")
    res = llm.generate(
        purpose="app_idea", role="leader", system=IDEA_RULES + "\n\n" + system_prompt(session).split("Writing rules:")[0],
        user=(f"USAGE DATA:\n{signals(session)}\n\nALREADY SUGGESTED:\n{_past(session)}\n\n{user_text}\n{want} JSON: "
              '{"kind": "cut|new", "title": "...", "noticed": "...", "plan": ["..."], "effect": "...", '
              '"touches_ui": false, "mockup_html": ""}'),
        max_tokens=2500, effort="medium", schema=_Idea, critical=True,
        fake=lambda: _Idea(kind=kind or "new", title=f"(fake) {'Remove' if kind == 'cut' else 'Add'} something",
                           noticed="(fake) usage", plan=["Step one", "Step two"], effect="Building it costs about $1 once."),
    )
    i: _Idea = res.parsed
    if not i.title.strip() or not i.plan:
        return None
    idea = AppIdea(kind=i.kind if i.kind in ("cut", "new") else (kind or "new"), source=source, title=i.title.strip()[:300],
                   noticed=i.noticed.strip(), plan=[p.strip()[:300] for p in i.plan if p.strip()][:6],
                   effect=i.effect.strip()[:300], touches_ui=bool(i.touches_ui),
                   mockup_html=_clean_mockup(i.mockup_html) if i.touches_ui else "")
    session.add(idea)
    session.commit()
    return idea


def _clean_mockup(html: str) -> str:
    """Belt and braces: the mockup is also shown in a sandboxed frame with scripts disabled."""
    html = re.sub(r"(?is)<\s*(script|style|iframe|object|embed|link|meta)[^>]*>.*?(<\s*/\s*\1\s*>|$)", "", html or "")
    html = re.sub(r"(?i)\son\w+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", html)
    return re.sub(r"(?i)javascript:", "", html)[:4000]


def next_kind(session: Session) -> str:
    last = session.scalar(select(AppIdea).where(AppIdea.source == "chief").order_by(AppIdea.id.desc()).limit(1))
    return "new" if last is not None and last.kind == "cut" else "cut"


def for_email(session: Session, newsletter_id: int | None = None) -> AppIdea | None:
    """The idea to offer in this email: an unoffered one from the last week, or a fresh one (alternating kinds)."""
    idea = session.scalar(select(AppIdea).where(AppIdea.status == "suggested", AppIdea.shown_in.is_(None),
                                                AppIdea.created_at >= utcnow() - timedelta(days=7))
                          .order_by(AppIdea.id.desc()).limit(1))
    if idea is None:
        try:
            idea = _write(session, user_text="", kind=next_kind(session), source="chief")
        except (llm.LlmError, llm.BudgetExceeded) as e:
            log.warning("no app idea this time: %s", e)
            return None
    if idea is not None and newsletter_id:
        idea.shown_in = newsletter_id
        session.commit()
    return idea


def from_owner(session: Session, text: str) -> AppIdea | None:
    return _write(session, user_text=f"THE OWNER'S OWN SUGGESTION (turn it into a plan, keep their intent):\n{text}",
                  kind=None, source="owner")


# --- signed links -------------------------------------------------------------------------------------------


def _signer() -> URLSafeTimedSerializer:
    from app.share import _secret

    return URLSafeTimedSerializer(_secret(), salt="app-idea")


def token(idea_id: int, action: str) -> str:
    return _signer().dumps({"i": int(idea_id), "a": action})


def read_token(tok: str) -> tuple[int, str] | None:
    try:
        data = _signer().loads(tok, max_age=45 * 24 * 3600)
        return int(data["i"]), str(data["a"])
    except (BadSignature, KeyError, TypeError, ValueError):
        return None


def url(idea_id: int, action: str, suffix: str = "") -> str:
    return f"{config.BASE_URL}/i/{token(idea_id, action)}{suffix}"


# --- building ------------------------------------------------------------------------------------------------


def issue_body(idea: AppIdea) -> str:
    plan = "\n".join(f"- {p}" for p in idea.plan)
    notes = f"\n\nNotes from the owner:\n{idea.notes}" if idea.notes.strip() else ""
    ui = ("\n- This changes what a page looks like: match the existing Memo look (app/static/memo.css, the Desk and card "
          "templates) and plain wording.") if idea.touches_ui else ""
    return f"""@claude please build this change to The Board.

## The change: {idea.title}
{plan}{notes}

## Why
{idea.noticed}

## How to work
- Read README.md first. Keep `python -m pytest -q` passing and add tests for what you change.
- Keep the change to what's described; don't touch secrets, deploy settings or unrelated code.{ui}
- Open a pull request against `main` with `Closes #<this issue's number>` in the description and a short "What changed" list in plain
  words. If any page changed, add a line like `Screens: /, /trips` naming the pages to screenshot.
"""


def start_build(session: Session, idea: AppIdea, plan: list[str] | None = None, notes: str = "") -> str:
    """Open the GitHub issue Claude Code builds from. Returns a line for the confirmation page."""
    if idea.status in ("building", "ready", "merged"):
        return "Already on it." if idea.status == "building" else ("It's ready to merge." if idea.status == "ready" else "Already shipped.")
    if plan is not None:
        idea.plan = [p.strip()[:300] for p in plan if p.strip()][:8] or idea.plan
    if notes.strip():
        idea.notes = notes.strip()[:2000]
    if not github.configured():
        idea.error = "GitHub isn't connected yet (GITHUB_TOKEN on Render)."
        session.commit()
        return "Saved, but GitHub isn't connected yet. Add GITHUB_TOKEN on Render and press Build it again."
    number, _ = github.create_issue(f"App change: {idea.title}", issue_body(idea), ["app-idea"])
    idea.issue_number, idea.status, idea.decided_at, idea.error = number, "building", utcnow(), ""
    session.commit()
    return "Building. You'll get a “Ready” email when Claude Code has built and tested it, usually within 20 minutes."


def decline(session: Session, idea: AppIdea) -> str:
    if idea.status == "suggested":
        idea.status, idea.decided_at = "declined", utcnow()
        session.commit()
    return "Okay. Not now."


def request_changes(session: Session, idea: AppIdea, note: str) -> str:
    if not idea.pr_number or not note.strip():
        return "Nothing to send yet."
    github.comment(idea.pr_number, f"@claude {note.strip()[:4000]}")
    idea.status = "building"
    session.commit()
    return "Sent to Claude. You'll get a new “Ready” email when it's updated."


def merge(session: Session, idea: AppIdea) -> str:
    if idea.status == "merged":
        return "Already merged."
    if not idea.pr_number:
        return "There's no pull request to merge yet."
    github.merge(idea.pr_number)
    idea.status = "merged"
    session.commit()
    return "Merged. It goes live on the app in a few minutes."


def _what_changed(body: str) -> str:
    """The "What changed" list from the pull request description, or its first lines."""
    m = re.search(r"(?is)what changed[:\s#]*\n(.+?)(\n#|\n\s*\n\S*screens:|\Z)", body or "")
    text = (m.group(1) if m else body or "").strip()
    return "\n".join(ln for ln in text.splitlines() if ln.strip() and not ln.lower().startswith(("closes #", "screens:")))[:1500]


def sync(session: Session) -> int:
    """Follow builds on GitHub. Called every 15 minutes. Returns how many ideas changed state."""
    if not github.configured():
        return 0
    changed = 0
    for idea in session.scalars(select(AppIdea).where(AppIdea.status.in_(["building", "ready"]))):
        try:
            changed += _sync_one(session, idea)
        except github.GitHubError as e:
            log.warning("app idea %s sync: %s", idea.id, e)
            idea.error = str(e)[:500]
            session.commit()
    return changed


def _sync_one(session: Session, idea: AppIdea) -> int:
    from app.cos import emails

    pr = github.find_pr(idea.issue_number) if idea.issue_number else None
    if pr is None and idea.decided_at and idea.decided_at < utcnow() - timedelta(minutes=10):
        pr = github.open_pr_from_branch(idea.issue_number, f"App change: {idea.title}")
    if pr is None:
        return 0
    idea.pr_number, idea.pr_url = pr["number"], pr.get("html_url", "")
    if pr.get("merged_at"):
        idea.status = "merged"
        session.commit()
        return 1
    sha = pr["head"]["sha"]
    if idea.status == "ready" and sha == idea.head_sha:
        return 0
    runs = github.runs_for(sha)
    tests, _ = github.run_state(runs, "tests.yml")
    wants_shots = idea.touches_ui or "screens:" in (pr.get("body") or "").lower()
    shots, shots_run = github.run_state(runs, "shots.yml") if wants_shots else ("success", None)
    if tests == "running" or shots == "running":
        idea.status = "building"
        session.commit()
        return 0
    if tests == "missing" and pr.get("created_at", "") > (utcnow() - timedelta(minutes=30)).isoformat():
        return 0  # the test workflow hasn't started yet
    idea.summary = _what_changed(pr.get("body") or "")
    idea.tests = {"success": "passing", "failure": "failing"}.get(tests, "didn't run")
    if shots_run is not None and shots == "success":
        for old in session.scalars(select(IdeaShot).where(IdeaShot.idea_id == idea.id)):
            session.delete(old)
        for name, png in sorted(github.artifact_pngs(shots_run["id"]).items()):
            stage = "before" if name.startswith("before") else "after"
            path = "/" + name.split("-", 1)[-1].removesuffix(".png").replace("_", "/").strip("/")
            session.add(IdeaShot(idea_id=idea.id, stage=stage, path=path, png=png))
    idea.status, idea.head_sha, idea.ready_at, idea.error = "ready", sha, utcnow(), ""
    session.commit()
    emails.ready(session, idea)
    return 1
