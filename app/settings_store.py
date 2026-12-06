"""App settings editable from the admin Settings page (stored in the DB)."""

import copy
from typing import Any

from sqlalchemy.orm import Session

from app.models import Setting

DEFAULT_PROFILE = """\
I live in Back Bay, Boston, and work as Chief of Staff at a permanent carbon capture company.
I love running. I'm 9+1 qualified for the 2026 and 2027 TCS New York City Marathons and I'm running both.
I've finished 3 of the 6 World Marathon Majors; Chicago, London and Boston are left.
I love mile races and I'm more competitive at the mile than at longer distances.
For run clubs I care about very local Back Bay stuff (e.g. the Dick's Sporting Goods run club,
Tracksmith group runs on Newbury Street), not every club in Greater Boston.
I collect Inciardi mini prints. I want to know about new machines, limited-time machines and pop-ups
the moment they're announced. Don't suggest trips to go get prints; I decide that myself. A drop in a
city I already have a trip planned to is worth pointing out.
I like travel (points, miles, premium cabins, hotel deals) and card offers (AmEx).
"""

DEFAULTS: dict[str, Any] = {
    "profile": DEFAULT_PROFILE,
    "owner_name": "Matt",
    "newsletter_name": "Board Stuff",
    "models": {
        "posts": "claude-sonnet-5-5",  # agent posts and replies
        "newsletter": "claude-opus-5-5",  # the daily essay
        "personas": "claude-opus-5-5",  # one-time persona creation
        "suggestions": "claude-opus-5-5",  # weekly topic ideas (uses web search)
        "fast": "claude-haiku-5-5",  # triage, classification, email parsing
        "search": "claude-sonnet-5-5",  # web-search sources
        "alerts": "claude-sonnet-5-5",  # deciding whether something is an urgent drop
        "reading": "claude-sonnet-5-5",  # summarizing links you save on the Reading page
        "editor": "claude-sonnet-5-5",  # the Zinsser / wayfinding editing pass on the newsletter
        "factcheck": "claude-sonnet-5-5",  # checks the newsletter's claims against its material
        "tasks": "claude-opus-5-5",  # trip tasks you give the board (deep web research)
        "leader": "claude-sonnet-5-5",  # the Chief of Staff deciding what becomes a card
    },
    "daily_budget_usd": 3.0,
    "threads_per_cycle": 4,
    "max_threads_per_topic": 2,  # per cycle; alerts and eBay digests don't count
    "max_newsletter_threads_per_topic": 2,
    "min_replies": 0,
    "max_replies": 2,
    # Times are US Eastern.
    "schedule": {
        "cycle_am": "05:00",
        "newsletter_am": "06:00",
        "cycle_pm": "18:00",
        "newsletter_pm": "19:00",
        "weekly_weekday": 6,  # Monday=0 .. Sunday=6
        "weekly_time": "15:00",
    },
    "editions": ["pm"],  # which daily newsletters go out: "am" (6am brief) and/or "pm" (7pm column)
    "recipients": [],  # empty = EMAIL_TO env var
    "trusted_senders": [],  # besides ALLOWED_EMAIL_DOMAIN: who may use read@ and ask@
    "style_guide": "",  # empty = built-in anti-"LLM speak" rules in app/style.py
    "paused": False,
    "applied_migrations": [],
    "youtube_unresolved": [],
    "topic_thresholds": {"youtube": 5, "travel": 8},  # minimum score for a thread; topics not listed use 7
    "card_rules": "",  # empty = built-in rules in app/wallet.py (editable on the Wallet page)
    "travel_regions": [],  # places to collect One Mile at a Time reviews for
    "travel_backfilled": [],  # regions whose OMAAT archive has been searched
    "share_secret": "",  # signs the 24-hour email links; created automatically
    "strava": {},  # OAuth tokens after "Connect Strava" (never shown or exported)
    "strava_summary": "",  # recent training, refreshed each cycle
    "app_ideas": False,
    "cos_recent_questions": [],  # questions already sent, so new ones don't repeat them  # archived Dec 5, 2026: App ideas in emails + GitHub builds (code kept; set True to revive)
    "cos_mode": "shadow",  # Chief of Staff: off, shadow (cards on the Desk only, no email) or live
    "ops_alerts": {},  # {job: last time a failure email went out}
}


def get(session: Session, key: str) -> Any:
    row = session.get(Setting, key)
    if row is None:
        return copy.deepcopy(DEFAULTS.get(key))
    value = row.value
    default = DEFAULTS.get(key)
    if isinstance(default, dict) and isinstance(value, dict):
        merged = copy.deepcopy(default)
        merged.update(value)
        return merged
    return value


def set(session: Session, key: str, value: Any) -> None:  # noqa: A001
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
    session.flush()


def model_for(session: Session, role: str) -> str:
    return get(session, "models").get(role) or DEFAULTS["models"][role]
