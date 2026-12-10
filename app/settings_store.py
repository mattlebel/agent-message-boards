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
    "models": {
        "leader": "claude-sonnet-5-5",  # the Chief of Staff: deciding what becomes a card, then checking it
        "fast": "claude-haiku-5-5",  # triage, classification, email parsing
        "search": "claude-sonnet-5-5",  # web-search sources
        "alerts": "claude-sonnet-5-5",  # deciding whether something is an urgent drop
        "reading": "claude-sonnet-5-5",  # summarizing links you save on the Reading page
        "tasks": "claude-opus-5-5",  # trip tasks you give the board (deep web research)
        "hood": "claude-opus-5-5",  # the nightly Under the hood email, written from the code
    },
    "daily_budget_usd": 3.0,
    # Times are US Eastern. newsletter_am / newsletter_pm keep their old names: the morning scan and the daily 1:1.
    "schedule": {
        "cycle_am": "05:00",
        "newsletter_am": "06:00",
        "cycle_pm": "18:00",
        "newsletter_pm": "19:00",
        "weekly_weekday": 6,  # the weekly 1:1; Monday=0 .. Sunday=6
        "weekly_time": "15:00",
        "hood": "20:00",  # Under the hood, every night
    },
    "recipients": [],  # empty = EMAIL_TO env var
    "trusted_senders": [],  # besides ALLOWED_EMAIL_DOMAIN: who may use read@ and ask@
    "style_guide": "",  # empty = built-in anti-"LLM speak" rules in app/style.py
    "paused": False,
    "applied_migrations": [],
    "youtube_unresolved": [],
    "card_rules": "",  # empty = built-in rules in app/wallet.py (editable on the Wallet page)
    "travel_regions": [],  # places to collect One Mile at a Time reviews for
    "travel_backfilled": [],  # regions whose OMAAT archive has been searched
    "share_secret": "",  # signs the buttons in emails; created automatically
    "strava": {},  # OAuth tokens after "Connect Strava" (never shown or exported)
    "strava_summary": "",  # recent training, refreshed each cycle
    "cos_questions_per_day": 8,  # the daily questions round: 5, 8 or 10
    "ops_alerts": {},  # {job: last time a failure email went out}
    "hood_start": "2026-12-11",  # night one of the 14-episode Under the hood series
    "hood_questions": [],  # replies to Under the hood, answered at the top of the next episode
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
