"""The web app: the Desk (app/cos/web.py), topics, trips, races, reading, the email log, settings."""

from __future__ import annotations

import csv
import html as html_lib
import io
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app import (config, emailer, ingest, jobs, llm, ops, races, reading, settings_store, strava, style, travel,
                 trip_plans, trip_sheet, trips, wallet, youtube)
from app.auth import (
    LoginRequired, can_send_link, current_user, email_allowed, make_login_token, peek_login_token,
    redeem_login_token, require_user, safe_next,
)
from app.db import get_session, init_db, session_scope, utcnow
from app.inbound import process_inbound, record_webhook_event
from app.models import (
    InboundEmail, Item, JobRun, LlmCall, Newsletter, Race, RaceDate, ReadingItem, Source, Topic, Trip, TripItem,
    TripStop, TripTask, TripUpload, WalletCard, YoutubeChannel,
)
from app.seed import run_migrations, seed
from app.sources import KINDS, LIST_FIELDS, NUMERIC_FIELDS

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("web")

@asynccontextmanager
async def lifespan(_app):
    init_db()
    with session_scope() as s:
        seed(s)
        run_migrations(s)
    yield


app = FastAPI(title="The Board", docs_url=None, redoc_url=None, lifespan=lifespan)

from app.cos.web import router as cos_router  # noqa: E402
from app.cos import cards as cos_cards  # noqa: E402
from app.cos import questions as cos_questions  # noqa: E402

app.include_router(cos_router)
app.add_middleware(
    SessionMiddleware,
    secret_key=config.SECRET_KEY,
    https_only=config.BASE_URL.startswith("https"),
    same_site="lax",
    max_age=60 * 60 * 24 * 30,
)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")


@app.exception_handler(LoginRequired)
async def _login_redirect(request: Request, exc: LoginRequired):
    return RedirectResponse(f"/login?next={quote(str(request.url.path))}", status_code=303)


# --- template helpers ---------------------------------------------------------------


def _et(dt, fmt="%b %-d, %-I:%M %p"):
    if dt is None:
        return ""
    from datetime import timezone

    return dt.replace(tzinfo=timezone.utc).astimezone(config.TZ).strftime(fmt)


def _ago(dt):
    if dt is None:
        return "never"
    secs = (utcnow() - dt).total_seconds()
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def _model_name(model_id: str) -> str:
    """claude-sonnet-5-5 -> Sonnet 5.5"""
    parts = (model_id or "").removeprefix("claude-").split("-")
    return f"{parts[0].title()} {'.'.join(parts[1:])}".strip() if parts and parts[0] else model_id


templates.env.filters["et"] = _et
templates.env.filters["ago"] = _ago
templates.env.filters["model_name"] = _model_name
templates.env.globals["config"] = config
templates.env.filters["amex_store"] = lambda card, subj=None: __import__("app.cos.cards", fromlist=["x"]).amex_offer_store(card, subj)
templates.env.filters["qday"] = lambda day: f"{datetime.strptime(day, '%Y-%m-%d'):%a %b %-d}" if day else ""
templates.env.filters["action_word"] = lambda verb: __import__("app.cos.cards", fromlist=["x"]).ACTION_WORDS.get(verb, verb or "")
templates.env.filters["urls"] = lambda text: re.findall(r"https?://[^\s<>\"')\]]+", text or "")[:3]
templates.env.filters["host"] = lambda url: (__import__("urllib.parse", fromlist=["x"]).urlparse(url or "").hostname or url or "").removeprefix("www.")


def _first_link(card) -> str:
    """The card's first web source, so its title can open the article."""
    for src in ((getattr(card, "how", None) or {}).get("sources") or []):
        if isinstance(src, str) and src.startswith(("https://", "http://")):
            return src
    return ""


templates.env.filters["link"] = _first_link


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("user", current_user(request))
    ctx.setdefault("flash", request.session.pop("flash", None))
    ctx.setdefault("undo_card", request.session.pop("undo_card", None) if ctx["flash"] else None)
    if ctx["user"]:
        from app.cos import web as cos_web

        with session_scope() as s:
            ctx.setdefault("desk_counts", cos_web.desk_counts(s))
    ctx.setdefault("nav", name.split(".")[0])
    ctx.setdefault("here", request.url.path + (f"?{request.url.query}" if request.url.query else ""))
    return templates.TemplateResponse(request, name, ctx)


def flash(request: Request, msg: str) -> None:
    request.session["flash"] = msg


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def run_bg(fn, *args) -> None:
    """Background work gets its own DB session."""
    try:
        with session_scope() as s:
            fn(s, *args)
    except Exception:
        log.exception("background task failed")


# --- auth -------------------------------------------------------------------------


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if current_user(request):
        return back(next)
    return render(request, "login.html", next=safe_next(next),
                  email_ready=bool(config.RESEND_API_KEY), sent=False)


@app.post("/auth/email", response_class=HTMLResponse)
def auth_email(request: Request, email: str = Form(...), next: str = Form("/"),
               session: Session = Depends(get_session)):
    email = email.strip().lower()
    nxt = safe_next(next)
    # Same answer whether or not the address is allowed, so the page doesn't reveal who can sign in.
    if email_allowed(email) and can_send_link(session, email):
        token = make_login_token(session, email, nxt)
        session.commit()
        link = f"{config.BASE_URL}/auth/email/verify?token={quote(token)}"
        body = (f'<p>Here is your link to sign in to The Board. It works once and expires in 15 minutes.</p>'
                f'<p><a href="{html_lib.escape(link)}">Sign in to The Board</a></p>')
        try:
            emailer.send([email], "Your sign-in link for The Board",
                         emailer.wrap("Sign in", body, "The Board", "If you didn't ask for this, you can ignore it."),
                         text=f"Sign in to The Board (works once, expires in 15 minutes):\n{link}\n")
        except emailer.EmailError:
            log.exception("couldn't send sign-in link")
    return render(request, "login.html", next=nxt,
                  email_ready=bool(config.RESEND_API_KEY), sent=True)


@app.get("/auth/email/verify", response_class=HTMLResponse)
def auth_email_verify(request: Request, token: str = "", session: Session = Depends(get_session)):
    # Shows a button instead of signing in on GET, so a mail app that pre-opens links can't use it up.
    return render(request, "login_confirm.html", token=token, email=peek_login_token(session, token))


@app.post("/auth/email/verify")
def auth_email_redeem(request: Request, token: str = Form(""), session: Session = Depends(get_session)):
    found = redeem_login_token(session, token)
    if not found:
        return render(request, "login_confirm.html", token="", email=None)
    email, nxt = found
    request.session.clear()
    request.session["user"] = {"email": email, "name": "", "picture": ""}
    return back(nxt)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return back("/login")


@app.get("/healthz")
def healthz():
    return PlainTextResponse("ok")


# --- topics & sources ------------------------------------------------------------------


@app.get("/topics", response_class=HTMLResponse)
def topics_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    topics = list(session.scalars(select(Topic).order_by(Topic.active.desc(), Topic.priority.desc(), Topic.name)))
    return render(request, "topics.html", topics=topics, from_q=cos_questions.from_questions(session, "topic"))


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "topic"


@app.post("/topics")
def create_topic(request: Request, name: str = Form(...), description: str = Form(""),
                 priority: int = Form(3), urgent: bool = Form(False), urgent_criteria: str = Form(""),
                 user=Depends(require_user), session: Session = Depends(get_session)):
    slug, n = slugify(name), 2
    base = slug
    while session.scalar(select(Topic.id).where(Topic.slug == slug)):
        slug, n = f"{base}-{n}", n + 1
    topic = Topic(slug=slug, name=name.strip(), description=description.strip(), priority=priority,
                  urgent=urgent, urgent_criteria=urgent_criteria.strip())
    session.add(topic)
    session.commit()
    flash(request, f"Added “{topic.name}”. Now add a source or two.")
    return back(f"/topics/{topic.id}")


@app.get("/topics/{topic_id}", response_class=HTMLResponse)
def topic_page(request: Request, topic_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    topic = session.get(Topic, topic_id)
    if topic is None:
        raise HTTPException(404)
    items = list(session.scalars(select(Item).where(Item.topic_id == topic.id).order_by(Item.id.desc()).limit(40)))
    return render(request, "topic.html", topic=topic, items=items, kinds=KINDS, nav="topics",
                  kinds_json=json.dumps(KINDS))


@app.post("/topics/{topic_id}")
def update_topic(request: Request, topic_id: int, name: str = Form(...), description: str = Form(""),
                 priority: int = Form(3), urgent: bool = Form(False), urgent_criteria: str = Form(""),
                 active: bool = Form(False), user=Depends(require_user), session: Session = Depends(get_session)):
    topic = session.get(Topic, topic_id)
    topic.name, topic.description, topic.priority = name.strip(), description.strip(), priority
    topic.urgent, topic.urgent_criteria, topic.active = urgent, urgent_criteria.strip(), active
    session.commit()
    flash(request, "Saved.")
    return back(f"/topics/{topic_id}")


@app.post("/topics/{topic_id}/toggle")
def toggle_topic(request: Request, topic_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    topic = session.get(Topic, topic_id)
    topic.active = not topic.active
    session.commit()
    flash(request, f"{'Resumed' if topic.active else 'Paused'} “{topic.name}”.")
    return back("/topics")


@app.post("/topics/{topic_id}/delete")
def delete_topic(request: Request, topic_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    topic = session.get(Topic, topic_id)
    if topic:
        session.delete(topic)
        session.commit()
        flash(request, f"Removed “{topic.name}”.")
    return back("/topics")


def _source_config_from_form(kind: str, form) -> dict:
    cfg = {}
    for field in KINDS[kind]["fields"]:
        val = (form.get(f"cfg_{field}") or "").strip()
        if not val:
            continue
        if field in NUMERIC_FIELDS:
            try:
                cfg[field] = float(val) if "." in val else int(val)
            except ValueError:
                continue
        elif field in LIST_FIELDS:
            cfg[field] = [v.strip() for v in val.split(",") if v.strip()]
        else:
            cfg[field] = val
    return cfg


@app.post("/topics/{topic_id}/sources")
async def add_source(request: Request, topic_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    form = await request.form()
    kind = form.get("kind")
    if kind not in KINDS:
        raise HTTPException(400, "unknown kind")
    interval = (form.get("interval_minutes") or "").strip()
    src = Source(topic_id=topic_id, kind=kind, name=(form.get("name") or KINDS[kind]["label"]).strip(),
                 config=_source_config_from_form(kind, form), interval_minutes=int(interval) if interval else None)
    session.add(src)
    session.commit()
    flash(request, "Source added. Use “Fetch now” to test it.")
    return back(f"/topics/{topic_id}")


@app.post("/sources/{source_id}/toggle")
def toggle_source(source_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    src = session.get(Source, source_id)
    src.active = not src.active
    session.commit()
    return back(f"/topics/{src.topic_id}")


@app.post("/sources/{source_id}/delete")
def delete_source(source_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    src = session.get(Source, source_id)
    topic_id = src.topic_id
    session.delete(src)
    session.commit()
    return back(f"/topics/{topic_id}")


@app.post("/sources/{source_id}/fetch")
def fetch_source(request: Request, background: BackgroundTasks, source_id: int, user=Depends(require_user),
                 session: Session = Depends(get_session)):
    src = session.get(Source, source_id)
    new = ingest.fetch_one(session, src)
    if new and src.topic.urgent:
        background.add_task(jobs.alerts_after_manual_fetch)
    if src.last_error:
        flash(request, f"Fetch failed: {src.last_error}")
    else:
        note = " (first run of a page/sitemap/shop watcher just saves a baseline)" if src.kind in (
            "page_watch", "sitemap", "shopify") and not new else ""
        flash(request, f"Fetched {src.name}: {len(new)} new items{note}.")
    return back(f"/topics/{src.topic_id}")


# --- email log -----------------------------------------------------------------------------


@app.get("/newsletters", response_class=HTMLResponse)
def newsletters_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    rows = list(session.scalars(select(Newsletter).order_by(Newsletter.id.desc()).limit(60)))
    return render(request, "newsletters.html", rows=rows)


@app.get("/newsletters/{nl_id}", response_class=HTMLResponse)
def newsletter_page(request: Request, nl_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    nl = session.get(Newsletter, nl_id)
    if nl is None:
        raise HTTPException(404)
    return render(request, "newsletter.html", nl=nl, nav="newsletters")


@app.get("/newsletters/{nl_id}/raw", response_class=HTMLResponse)
def newsletter_raw(nl_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    nl = session.get(Newsletter, nl_id)
    return HTMLResponse(nl.html if nl else "")


# --- reading list ------------------------------------------------------------------------


@app.get("/reading", response_class=HTMLResponse)
def reading_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    rows = list(session.scalars(select(ReadingItem).order_by(ReadingItem.id.desc()).limit(60)))
    return render(request, "reading.html", rows=rows)


@app.post("/reading")
def reading_add(request: Request, background: BackgroundTasks, links: str = Form(...),
                user=Depends(require_user), session: Session = Depends(get_session)):
    rows = reading.add_links(session, links)
    session.commit()
    for r in rows:
        background.add_task(run_bg, reading.process, r.id)
    if not rows:
        flash(request, "No links found. Paste full URLs starting with http:// or https://.")
    else:
        flash(request, f"Saved {len(rows)} link{'s' if len(rows) != 1 else ''}. Being summarized; refresh in a minute.")
    return back("/reading")


@app.post("/reading/{row_id}/retry")
def reading_retry(background: BackgroundTasks, row_id: int, user=Depends(require_user),
                  session: Session = Depends(get_session)):
    row = session.get(ReadingItem, row_id)
    if row and row.status == "error":
        row.status, row.error = "queued", ""
        session.commit()
        background.add_task(run_bg, reading.process, row.id)
    return back("/reading")


@app.post("/reading/{row_id}/delete")
def reading_delete(row_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    row = session.get(ReadingItem, row_id)
    if row:
        session.delete(row)
        session.commit()
    return back("/reading")


# --- wallet (card eligibility) --------------------------------------------------------------


@app.get("/wallet", response_class=HTMLResponse)
def wallet_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    cards = list(session.scalars(select(WalletCard).order_by(WalletCard.closed, WalletCard.opened.desc())))
    n, counting, next_drop = wallet.count_524(session)
    since = utcnow() - timedelta(days=14)
    filtered = [i for i in session.scalars(select(Item).where(Item.fetched_at >= since, Item.status == "skipped"))
                if (i.triage_note or "").startswith("Filtered:")][:30]
    return render(request, "wallet.html", cards=cards, n524=n, counting=counting, next_drop=next_drop,
                  rules=wallet.rules_text(session), issuers=wallet.ISSUERS, filtered=filtered,
                  opened_label=wallet.opened_label)


@app.post("/wallet")
def wallet_add(request: Request, name: str = Form(...), issuer: str = Form(""), opened: str = Form(""),
               business: bool = Form(False), counts_524: str = Form("auto"), user=Depends(require_user),
               session: Session = Depends(get_session)):
    from datetime import datetime as _dt

    when = None
    if re.fullmatch(r"\d{4}-\d{2}", opened.strip()):
        when = _dt.strptime(opened.strip() + "-01", "%Y-%m-%d")
    if counts_524 == "auto":
        # Personal cards count; business cards only from issuers that report them to personal credit.
        counts = (not business) or issuer in ("Capital One", "Discover")
    else:
        counts = counts_524 == "yes"
    session.add(WalletCard(name=name.strip()[:200], issuer=issuer, opened=when, business=business, counts_524=counts))
    session.commit()
    flash(request, f"Added {name.strip()}.")
    return back("/wallet")


@app.post("/wallet/rules")
def wallet_rules(request: Request, rules: str = Form(""), user=Depends(require_user),
                 session: Session = Depends(get_session)):
    text = rules.strip()
    settings_store.set(session, "card_rules", "" if text == wallet.DEFAULT_CARD_RULES.strip() else text)
    session.commit()
    flash(request, "Rules saved. They apply from the next cycle.")
    return back("/wallet")


@app.post("/wallet/{card_id}/toggle")
def wallet_toggle(card_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    card = session.get(WalletCard, card_id)
    if card:
        card.closed = not card.closed
        session.commit()
    return back("/wallet")


@app.post("/wallet/{card_id}/delete")
def wallet_delete(card_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    card = session.get(WalletCard, card_id)
    if card:
        session.delete(card)
        session.commit()
    return back("/wallet")


# --- trips (planned travel) ------------------------------------------------------------------


def _date(value: str):
    from datetime import datetime as _dt

    try:
        return _dt.strptime(value.strip(), "%Y-%m-%d") if value and value.strip() else None
    except ValueError:
        return None


@app.get("/trips", response_class=HTMLResponse)
def trips_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    all_trips = list(session.scalars(select(Trip).order_by(Trip.start_date)))
    upcoming = trips.upcoming(session)
    past = [t for t in all_trips if t not in upcoming]
    meta = {}
    for t in all_trips:
        items = trips.items_for(session, t)
        kinds = sorted({trips.KIND_LABELS[b.kind].lower() for b in items["bookings"]})
        n_tasks = len(trips.tasks_for(session, t))
        when = ""
        if t.start_date:
            end = t.end_date or t.start_date
            when = f"{t.start_date:%b %-d}" + (f"–{end:%-d}" if end.month == t.start_date.month and end != t.start_date
                                               else (f"–{end:%b %-d}" if end != t.start_date else ""))
        bits = [when, " and ".join(kinds) if kinds else "no bookings yet"]
        if n_tasks:
            bits.append(f"{n_tasks} task{'s' if n_tasks != 1 else ''}")
        meta[t.id] = " · ".join(b for b in bits if b)
    return render(request, "trips.html", upcoming=upcoming, past=past[::-1][:10], unsorted=trips.unsorted(session),
                  countdown=trips.countdown, when_label=trips.when_label, kind_labels=trips.KIND_LABELS, meta=meta,
                  waiting=trip_plans.waiting(session), plan_summary=trip_plans.summary)


def _research_bg(session: Session, trip_id: int) -> None:
    trip = session.get(Trip, trip_id)
    if trip and trips.research_due(trip):
        trips.research(session, trip)


# --- races ------------------------------------------------------------------------------


@app.get("/races", response_class=HTMLResponse)
def races_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    rows = list(session.scalars(select(Race)))
    order = {"registered": 0, "target": 1, "done": 2, "dropped": 3}
    rows.sort(key=lambda r: (order.get(r.status, 9), r.race_date or datetime.max))
    dates = {r.id: races.dates_for(session, r) for r in rows}
    return render(request, "races.html", races=rows, dates=dates, soon=races.upcoming_dates(session, 45),
                  kinds=races.KINDS, countdown=races.countdown, today=races.today())


def _race_research_bg(session: Session, race_id: int) -> None:
    race = session.get(Race, race_id)
    if race:
        races.research(session, race)


@app.post("/races")
def races_add(request: Request, background: BackgroundTasks, name: str = Form(...), kind: str = Form("other"),
              race_date: str = Form(""), location: str = Form(""), url: str = Form(""), notes: str = Form(""),
              user=Depends(require_user), session: Session = Depends(get_session)):
    race = Race(name=name.strip()[:200], kind=kind if kind in ("major", "mile", "other") else "other",
                race_date=_date(race_date), location=location.strip()[:200],
                url=url.strip() if url.strip().startswith("http") else "", notes=notes.strip())
    session.add(race)
    session.commit()
    background.add_task(run_bg, _race_research_bg, race.id)
    flash(request, f"Added {race.name}. Looking up its registration dates now; refresh in a minute.")
    return back(f"/races#race-{race.id}")


@app.post("/races/{race_id}")
def race_update(request: Request, race_id: int, status: str = Form("target"), notes: str = Form(""),
                race_date: str = Form(""), user=Depends(require_user), session: Session = Depends(get_session)):
    race = session.get(Race, race_id)
    if race is None:
        raise HTTPException(404)
    if status in ("target", "registered", "done", "dropped"):
        race.status = status
    race.notes = notes.strip()
    race.race_date = _date(race_date) or race.race_date
    session.commit()
    flash(request, "Saved.")
    return back(f"/races#race-{race_id}")


@app.post("/races/{race_id}/research")
def race_research_now(request: Request, background: BackgroundTasks, race_id: int, user=Depends(require_user)):
    background.add_task(run_bg, _race_research_bg, race_id)
    flash(request, "Researching. Refresh in a minute.")
    return back(f"/races#race-{race_id}")


@app.post("/races/{race_id}/dates")
def race_add_date(request: Request, race_id: int, date: str = Form(...), kind: str = Form("other"),
                  label: str = Form(""), url: str = Form(""), user=Depends(require_user),
                  session: Session = Depends(get_session)):
    when = _date(date)
    if when is None:
        flash(request, "That date didn't parse.")
        return back(f"/races#race-{race_id}")
    kind = kind if kind in races.KINDS else "other"
    session.add(RaceDate(race_id=race_id, kind=kind, label=label.strip()[:300] or races.KINDS[kind], date=when,
                         confirmed=True, url=url.strip() if url.strip().startswith("http") else "", source="manual"))
    session.commit()
    return back(f"/races#race-{race_id}")


@app.post("/race-dates/{date_id}/delete")
def race_date_delete(date_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    d = session.get(RaceDate, date_id)
    race_id = d.race_id if d else 0
    if d:
        session.delete(d)
        session.commit()
    return back(f"/races#race-{race_id}")


@app.post("/races/{race_id}/delete")
def race_delete(request: Request, race_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    race = session.get(Race, race_id)
    if race:
        for d in races.dates_for(session, race):
            session.delete(d)
        session.delete(race)
        session.commit()
        flash(request, f"Removed {race.name}.")
    return back("/races")


@app.post("/trips")
def trips_add(request: Request, background: BackgroundTasks, name: str = Form(...), destination: str = Form(""),
              start_date: str = Form(""), end_date: str = Form(""), flights: str = Form(""), notes: str = Form(""),
              user=Depends(require_user), session: Session = Depends(get_session)):
    trip = Trip(name=name.strip()[:200], destination=destination.strip()[:300], start_date=_date(start_date),
                end_date=_date(end_date) or _date(start_date), flights=flights.strip(), notes=notes.strip())
    session.add(trip)
    session.commit()
    background.add_task(run_bg, _research_bg, trip.id)
    flash(request, f"Added {trip.name}. Looking for ideas and events now; refresh in a minute or two.")
    return back(f"/trips/{trip.id}")


def _sheet_ctx(session: Session, trip: Trip) -> dict:
    """What the trip sheet partial (_trip_sheet.html) needs, for the page and for a cell saved in place."""
    return {"trip": trip, "sh": trip_sheet.sheet(session, trip), "ts": trip_sheet,
            "travel_choices": trip_sheet.TRAVEL_CHOICES, "tags": trip_sheet.TRAVEL_TAGS, "tag_kinds": trips.TAG_KINDS,
            "kind_labels": trips.KIND_LABELS, "time_label": trips.time_label, "line_time": trips.line_time}


@app.get("/trips/{trip_id}", response_class=HTMLResponse)
def trip_page(request: Request, trip_id: int, tab: str = "days", view: str = "sheet", user=Depends(require_user),
              session: Session = Depends(get_session)):
    from app.models import Subject

    trip = session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404)
    tab = tab if tab in ("days", "book", "ideas", "notes") else "days"
    view = "days" if view == "days" else "sheet"
    sheet_ctx = _sheet_ctx(session, trip) if tab == "days" and view == "sheet" else {}
    reviews = []
    if tab == "notes" and trip.destination:
        wanted = [trip.destination] + [p.strip() for p in trip.destination.split(",") if p.strip()]
        reviews = [i for i in session.scalars(select(Item)) if travel.is_omaat(i) and travel.matched_regions(i, wanted)][:12]
    stops = trips.stops_for(session, trip)
    book = trips.to_book(session, trip)
    day_list = trips.days(session, trip)
    on_days = {d["date"] for d in day_list}
    last = stops[-1].end_date if stops else None
    next_start = last + timedelta(days=1) if last else (trip.start_date if not stops else None)
    ctx = {k: sheet_ctx[k] for k in ("sh", "ts", "travel_choices", "tags") if k in sheet_ctx}
    return render(request, "trip.html", trip=trip, tab=tab, view=view, **ctx, pick_days=trips.day_choices(session, trip),
                  items=trips.items_for(session, trip), reviews=reviews,
                  stops=stops, next_start=next_start, here_stop=trips.stop_on(stops, trips.today()) if stops else None, days=day_list,
                  unplaced=[r for r in trips.plan_lines(session, trip) if trips._day0(r.starts_at) not in on_days],
                  ideas=trips.ideas_for(session, trip), to_book=book,
                  book_subjects={c.id: session.get(Subject, c.subject_id) for c in book},
                  tasks=trips.tasks_for(session, trip), task_plan=trips.task_plan, task_picks=trips.task_picks,
                  countdown=trips.countdown, when_label=trips.when_label, time_label=trips.time_label,
                  line_time=trips.line_time, stop_dates=trips.stop_dates, kind_labels=trips.KIND_LABELS,
                  booking_kinds=trips.BOOKING_KINDS, tag_kinds=trips.TAG_KINDS, needs_booking=trips.NEEDS_BOOKING,
                  plan_notice=trip_plans.notice(session, trip.id), plan_summary=trip_plans.summary,
                  had_plan=trip_plans.latest_added(session, trip.id) is not None,
                  area_label=lambda a: cos_cards.AREA_LABELS.get(a or "other", ""), nav="trips")


def _trip_back(trip_id: int, tab: str = "days") -> RedirectResponse:
    return back(f"/trips/{trip_id}" + (f"?tab={tab}" if tab != "days" else ""))


def _local_back(url: str, fallback: str) -> str:
    return url if url.startswith("/") and not url.startswith("//") else fallback


@app.get("/trips/{trip_id}/day/{iso}", response_class=HTMLResponse)
def trip_day_page(request: Request, trip_id: int, iso: str, user=Depends(require_user),
                  session: Session = Depends(get_session)):
    """One day of the sheet as a form: what a phone opens from the day's card."""
    trip = session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404)
    try:
        day = trip_sheet.parse_day(trip, iso)
    except trip_sheet.SheetError:
        raise HTTPException(404)
    ctx = _sheet_ctx(session, trip)
    rows = ctx["sh"]["rows"]
    i = next(n for n, r in enumerate(rows) if r["date"] == day)
    return render(request, "trip_day.html", **ctx, r=rows[i], prev=rows[i - 1] if i else None,
                  next=rows[i + 1] if i + 1 < len(rows) else None, nav="trips")


@app.post("/trips/{trip_id}/day/{iso}")
async def trip_day_save(request: Request, trip_id: int, iso: str, user=Depends(require_user),
                        session: Session = Depends(get_session)):
    """Save a cell of the sheet, or a whole day from the phone form. From app.js it answers with the sheet redrawn."""
    from fastapi.responses import JSONResponse

    trip = session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404)
    form = await request.form()
    fetch = request.headers.get("x-requested-with") == "fetch"
    fallback = f"/trips/{trip_id}#d-{iso}"
    try:
        day = trip_sheet.save_day(session, trip, iso, form)
    except trip_sheet.SheetError as e:
        session.rollback()
        if fetch:
            return JSONResponse({"error": str(e)}, status_code=400)
        flash(request, str(e))
        return back(f"/trips/{trip_id}/day/{iso}" if form.get("cell") == "day" else _local_back(form.get("back") or "", fallback))
    session.commit()
    message = f"Saved {day:%a %b %-d}."
    if fetch:
        html = templates.get_template("_trip_sheet.html").render(**_sheet_ctx(session, trip))
        return JSONResponse({"html": html, "message": message})
    flash(request, message)
    return back(_local_back(form.get("back") or "", fallback))


@app.get("/trips/{trip_id}/sheet.csv")
def trip_sheet_csv(trip_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    trip = session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404)
    name = re.sub(r"[^A-Za-z0-9]+", "-", trip.name).strip("-").lower() or "trip"
    return Response(trip_sheet.csv_text(session, trip), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


@app.post("/trips/{trip_id}/stops")
def trip_stop_add(trip_id: int, city: str = Form(...), start_date: str = Form(""), end_date: str = Form(""),
                  stay: str = Form(""), user=Depends(require_user), session: Session = Depends(get_session)):
    if session.get(Trip, trip_id) is None or not city.strip():
        raise HTTPException(400)
    session.add(TripStop(trip_id=trip_id, city=city.strip()[:120], start_date=_date(start_date),
                         end_date=_date(end_date) or _date(start_date), stay=stay.strip()[:300]))
    session.commit()
    return _trip_back(trip_id)


@app.post("/trip-stops/{stop_id}")
def trip_stop_edit(stop_id: int, city: str = Form(...), start_date: str = Form(""), end_date: str = Form(""),
                   stay: str = Form(""), user=Depends(require_user), session: Session = Depends(get_session)):
    stop = session.get(TripStop, stop_id)
    if stop is None:
        raise HTTPException(404)
    if stay.strip() != stop.stay:
        stop.source = "manual"
    stop.city, stop.stay = city.strip()[:120] or stop.city, stay.strip()[:300]
    stop.start_date, stop.end_date = _date(start_date), _date(end_date) or _date(start_date)
    session.commit()
    return _trip_back(stop.trip_id)


@app.post("/trip-stops/{stop_id}/delete")
def trip_stop_delete(stop_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    stop = session.get(TripStop, stop_id)
    if stop is None:
        raise HTTPException(404)
    session.delete(stop)
    session.commit()
    return _trip_back(stop.trip_id)


@app.post("/trips/{trip_id}/plan")
def trip_plan_add(trip_id: int, title: str = Form(...), day: str = Form(""), time: str = Form(""),
                  user=Depends(require_user), session: Session = Depends(get_session)):
    """A line in the day plan ("7:30 PM Conveyor-belt sushi")."""
    from datetime import datetime as _dt

    if session.get(Trip, trip_id) is None or not title.strip():
        raise HTTPException(400)
    when = _date(day)
    if when and time.strip():
        try:
            t = _dt.strptime(time.strip()[:5], "%H:%M")
            when = when.replace(hour=t.hour, minute=t.minute)
        except ValueError:
            pass
    session.add(TripItem(trip_id=trip_id, kind="plan", title=title.strip()[:500], starts_at=when, source="manual"))
    session.commit()
    return _trip_back(trip_id)


@app.post("/trip-items/{item_id}/move")
def trip_item_move(item_id: int, day: str = Form(""), user=Depends(require_user), session: Session = Depends(get_session)):
    item = session.get(TripItem, item_id)
    if item is None:
        raise HTTPException(404)
    new = _date(day)
    old = item.starts_at
    item.starts_at = new.replace(hour=old.hour, minute=old.minute) if new and old else new
    session.commit()
    return _trip_back(item.trip_id)


@app.post("/trip-items/{item_id}/act")
def trip_item_act(request: Request, item_id: int, verb: str = Form(...), arg: str = Form(""), back_to: str = Form("", alias="back"),
                  user=Depends(require_user), session: Session = Depends(get_session)):
    """Buttons on trip ideas that came without a card (task picks), and removing a line from the plan."""
    from fastapi.responses import JSONResponse

    from app.models import Subject

    item = session.get(TripItem, item_id)
    if item is None or verb not in ("plan", "tobook", "dismiss", "undo"):
        raise HTTPException(404)
    trip = session.get(Trip, item.trip_id)
    line = None
    if verb == "undo":
        if item.dismissed:
            item.dismissed = False
        elif item.kind in ("plan", "tobook") and item.source not in ("manual", "plan"):
            book = session.scalar(select(Subject).where(Subject.key == cos_cards.subject_key("trips", str(trip.id), "book", item.title)))
            trips.undo_idea(session, {"item_id": item.id, "kind": "idea",
                                      "starts_at": item.starts_at.isoformat() if item.starts_at else None,
                                      "book_card_id": book.last_card_id if book is not None else None})
        message = "Undone."
    elif verb == "dismiss":
        item.dismissed = True
        message = "Removed." if item.kind in trips.LINE_KINDS else "Got it. Not for you."
    else:
        message, undo = trips.act_on_idea(session, item, verb, trips._day0(_date(arg)) if arg else None)
        line = undo.get("line")
    session.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"message": message, "undo": verb != "undo", "ask": False, "reasons": [], "goto": "",
                             "title": item.title, "line": line})
    flash(request, message)
    return back(back_to if back_to.startswith("/") and not back_to.startswith("//") else f"/trips/{item.trip_id}")


@app.post("/trips/{trip_id}")
def trip_update(request: Request, trip_id: int, name: str = Form(...), destination: str = Form(""),
                start_date: str = Form(""), end_date: str = Form(""), flights: str = Form(""), notes: str = Form(""),
                user=Depends(require_user), session: Session = Depends(get_session)):
    trip = session.get(Trip, trip_id)
    trip.name, trip.destination = name.strip()[:200], destination.strip()[:300]
    trip.start_date, trip.end_date = _date(start_date), _date(end_date) or _date(start_date)
    trip.flights, trip.notes = flights.strip(), notes.strip()
    session.commit()
    flash(request, "Saved.")
    return back(f"/trips/{trip_id}")


@app.post("/trips/{trip_id}/research")
def trip_research_now(request: Request, background: BackgroundTasks, trip_id: int, user=Depends(require_user),
                      session: Session = Depends(get_session)):
    background.add_task(run_bg, lambda s: trips.research(s, s.get(Trip, trip_id)))
    flash(request, "Looking for ideas and events; refresh in a minute or two.")
    return back(f"/trips/{trip_id}")


@app.post("/trips/{trip_id}/task")
def trip_task(request: Request, background: BackgroundTasks, trip_id: int, text: str = Form(...),
              user=Depends(require_user), session: Session = Depends(get_session)):
    if session.get(Trip, trip_id) is None or not text.strip():
        raise HTTPException(400)
    task = TripTask(trip_id=trip_id, text=text.strip()[:4000])
    session.add(task)
    session.commit()
    background.add_task(run_bg, trips.run_task, task.id)
    flash(request, "The board is on it. Research takes a minute or two; this page refreshes itself.")
    return back(f"/trips/{trip_id}#tasks")


@app.post("/trip-tasks/{task_id}/retry")
def trip_task_retry(background: BackgroundTasks, task_id: int, user=Depends(require_user),
                    session: Session = Depends(get_session)):
    task = session.get(TripTask, task_id)
    if task is None:
        raise HTTPException(404)
    task.status, task.error = "working", ""
    session.commit()
    background.add_task(run_bg, trips.run_task, task.id)
    return back(f"/trips/{task.trip_id}#tasks")


@app.post("/trips/{trip_id}/note")
def trip_note(trip_id: int, title: str = Form(...), url: str = Form(""), user=Depends(require_user),
              session: Session = Depends(get_session)):
    session.add(TripItem(trip_id=trip_id, kind="note", title=title.strip()[:500],
                         url=url.strip() if url.strip().startswith("http") else "", source="manual"))
    session.commit()
    return back(f"/trips/{trip_id}")


@app.post("/trips/{trip_id}/delete")
def trip_delete(request: Request, trip_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    trip = session.get(Trip, trip_id)
    if trip:
        trips.delete_trip(session, trip)
        session.commit()
        flash(request, f"Deleted {trip.name}.")
    return back("/trips")


@app.post("/trip-items/{item_id}/assign")
def trip_item_assign(item_id: int, trip_id: int = Form(...), user=Depends(require_user),
                     session: Session = Depends(get_session)):
    item = session.get(TripItem, item_id)
    if item and session.get(Trip, trip_id):
        item.trip_id = trip_id
        session.commit()
    return back("/trips")


@app.post("/trip-items/{item_id}/dismiss")
def trip_item_dismiss(request: Request, item_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    item = session.get(TripItem, item_id)
    if item:
        item.dismissed = True
        session.commit()
    return back(request.headers.get("referer") or "/trips")


# --- trip plans you upload (app/trip_plans.py) -----------------------------------------------------------


async def _start_plan_upload(request: Request, background: BackgroundTasks, session: Session, trip_id: int | None,
                             files: list[UploadFile], text: str, back_to: str) -> RedirectResponse:
    """Check what was sent, then read it in the background and go to the check step (it waits there)."""
    parts, names, pages, size = [], [], 0, 0
    text = text.strip()
    for f in [f for f in files or [] if f is not None and f.filename][:trip_plans.MAX_FILES + 1]:
        data = await f.read()
        size += len(data)
        media = trip_plans.sniff(data)
        if media is None or (media == "text/plain" and not f.filename.lower().endswith((".txt", ".md", ".text", ".csv"))):
            flash(request, f"I can't read {f.filename}. Use a PDF, a screenshot (PNG or JPEG), or paste the plan's text.")
            return back(back_to)
        if media == "text/plain":
            text = (text + "\n\n" + data.decode("utf-8")).strip()
        else:
            parts.append((media, data))
            pages += trip_plans.pdf_pages(data) if media == "application/pdf" else 1
        names.append(f.filename)
    if len(names) > trip_plans.MAX_FILES:
        flash(request, f"That's more than {trip_plans.MAX_FILES} files. Send the plan as one PDF, or fewer screenshots.")
        return back(back_to)
    if size > trip_plans.MAX_BYTES:
        flash(request, "That's over 20 MB. Send a smaller PDF, or paste the plan's text.")
        return back(back_to)
    if not parts and not text:
        flash(request, "Choose the plan (a PDF or screenshot), or paste its text.")
        return back(back_to)
    up = TripUpload(trip_id=trip_id, filename=(", ".join(names) or "Pasted text")[:300], pages=pages)
    session.add(up)
    session.commit()
    background.add_task(run_bg, trip_plans.read, up.id, parts, text)
    return back(f"/trip-uploads/{up.id}")


@app.post("/trips/{trip_id}/plan-upload")
async def trip_plan_upload(request: Request, background: BackgroundTasks, trip_id: int,
                           files: list[UploadFile] = File(default=[]), text: str = Form(""),
                           user=Depends(require_user), session: Session = Depends(get_session)):
    if session.get(Trip, trip_id) is None:
        raise HTTPException(404)
    return await _start_plan_upload(request, background, session, trip_id, files, text, f"/trips/{trip_id}")


@app.post("/trip-uploads")
async def trips_plan_upload(request: Request, background: BackgroundTasks, files: list[UploadFile] = File(default=[]),
                            text: str = Form(""), user=Depends(require_user), session: Session = Depends(get_session)):
    """Start a trip from a plan: the check step makes the trip when you tap Add."""
    return await _start_plan_upload(request, background, session, None, files, text, "/trips")


def _upload(session: Session, upload_id: int) -> TripUpload:
    up = session.get(TripUpload, upload_id)
    if up is None:
        raise HTTPException(404)
    return up


@app.get("/trip-uploads/{upload_id}", response_class=HTMLResponse)
def trip_upload_page(request: Request, upload_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    up = trip_plans.settle(session, _upload(session, upload_id))
    trip = session.get(Trip, up.trip_id) if up.trip_id else None
    rv = trip_plans.review(session, up) if up.status == "ready" else None
    return render(request, "trip_upload.html", up=up, trip=trip, rv=rv, nav="trips", plan_summary=trip_plans.summary,
                  stop_dates=trips.stop_dates, line_time=trips.line_time)


@app.post("/trip-uploads/{upload_id}/add")
async def trip_upload_add(request: Request, background: BackgroundTasks, upload_id: int, user=Depends(require_user),
                          session: Session = Depends(get_session)):
    up = _upload(session, upload_id)
    if up.status != "ready":
        flash(request, "That plan was already added or cancelled.")
        return back(f"/trips/{up.trip_id}" if up.trip_id else "/trips")
    form = await request.form()

    def picked(name: str) -> set[int]:
        return {int(v) for v in form.getlist(name) if str(v).isdigit()}

    new_trip = up.trip_id is None
    trip, _message = trip_plans.add(session, up, stops=picked("stop"), lines=picked("line"),
                                   dates=str(form.get("dates") or "plan"), who=bool(form.get("who")),
                                   notes=bool(form.get("notes")), name=str(form.get("name") or ""),
                                   destination=str(form.get("destination") or ""))
    session.commit()
    if new_trip:
        background.add_task(run_bg, _research_bg, trip.id)
    return back(f"/trips/{trip.id}")  # the trip page says what was added, with Undo


@app.post("/trip-uploads/{upload_id}/undo")
def trip_upload_undo(request: Request, upload_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    up = _upload(session, upload_id)
    if up.status != "added":
        return back(f"/trips/{up.trip_id}" if up.trip_id else "/trips")
    latest = trip_plans.latest_added(session, up.trip_id)
    if latest is not None and latest.id != up.id:
        flash(request, "Only the latest plan you added can be undone.")
        return back(f"/trips/{up.trip_id}")
    message, goto = trip_plans.undo(session, up)
    session.commit()
    flash(request, message)
    return back(goto)


@app.post("/trip-uploads/{upload_id}/cancel")
def trip_upload_cancel(request: Request, upload_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    up = _upload(session, upload_id)
    if up.status in ("reading", "ready", "error"):
        up.status = "cancelled"
        session.commit()
        flash(request, "Cancelled. Nothing was added.")
    return back(f"/trips/{up.trip_id}" if up.trip_id else "/trips")


@app.post("/trip-uploads/{upload_id}/hide")
def trip_upload_hide(upload_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    up = _upload(session, upload_id)
    up.result = {**(up.result or {}), "hidden": True}
    session.commit()
    return back(f"/trips/{up.trip_id}" if up.trip_id else "/trips")


# --- travel (trip reports by region) --------------------------------------------------------


@app.get("/travel", response_class=HTMLResponse)
def travel_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    return render(request, "travel.html", regions=travel.regions(session), data=travel.page_data(session),
                  types=travel.TYPES)


@app.post("/travel")
def travel_save(request: Request, background: BackgroundTasks, regions: str = Form(""),
                user=Depends(require_user), session: Session = Depends(get_session)):
    wanted = list(dict.fromkeys(r.strip() for r in re.split(r"[\n,]+", regions) if r.strip()))[:30]
    settings_store.set(session, "travel_regions", wanted)
    session.commit()
    background.add_task(run_bg, lambda s: (travel.classify_new(s), travel.backfill_new_regions(s)))
    flash(request, "Saved. Searching One Mile at a Time for reviews from new regions; refresh in a minute or two.")
    return back("/travel")


# --- inbox (forwarded newsletters) --------------------------------------------------------


@app.get("/inbox", response_class=HTMLResponse)
def inbox_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    rows = list(session.scalars(select(InboundEmail).order_by(InboundEmail.id.desc()).limit(60)))
    topics = list(session.scalars(select(Topic).where(Topic.active).order_by(Topic.name)))
    topic_names = {t.id: t.name for t in session.scalars(select(Topic))}
    return render(request, "inbox.html", rows=rows, topics=topics, topic_names=topic_names)


@app.post("/webhooks/resend")
async def resend_webhook(request: Request, background: BackgroundTasks):
    payload = (await request.body()).decode("utf-8")
    if config.RESEND_WEBHOOK_SECRET:
        import resend

        try:
            event = resend.Webhooks.verify({
                "payload": payload,
                "headers": {
                    "id": request.headers.get("svix-id", ""),
                    "timestamp": request.headers.get("svix-timestamp", ""),
                    "signature": request.headers.get("svix-signature", ""),
                },
                "webhook_secret": config.RESEND_WEBHOOK_SECRET,
            })
        except ValueError as e:
            log.warning("bad webhook signature: %s", e)
            raise HTTPException(401, "bad signature")
    elif config.DEV_MODE:
        event = json.loads(payload)
    else:
        raise HTTPException(503, "RESEND_WEBHOOK_SECRET is not set")
    with session_scope() as s:
        row = record_webhook_event(s, dict(event))
        row_id = row.id if row is not None and row.status == "new" else None
    if row_id:
        background.add_task(run_bg, lambda s: process_inbound(s, s.get(InboundEmail, row_id)))
    return {"ok": True}


# --- YouTube subscriptions ----------------------------------------------------------------


@app.get("/youtube", response_class=HTMLResponse)
def youtube_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    channels = list(session.scalars(select(YoutubeChannel).order_by(YoutubeChannel.title)))
    return render(request, "youtube.html", channels=channels,
                  unresolved=settings_store.get(session, "youtube_unresolved") or [])


def _save_channels(session: Session, rows: list[tuple[str, str]], via: str) -> int:
    added = 0
    for cid, title in rows:
        if not cid.startswith("UC"):
            continue
        ch = session.scalar(select(YoutubeChannel).where(YoutubeChannel.channel_id == cid))
        if ch is None:
            session.add(YoutubeChannel(channel_id=cid, title=title[:300], added_via=via))
            added += 1
        elif title and not ch.title:
            ch.title = title[:300]
    session.commit()
    return added


@app.post("/youtube/csv")
async def youtube_csv(request: Request, file: UploadFile, user=Depends(require_user), session: Session = Depends(get_session)):
    text = (await file.read()).decode("utf-8", errors="replace")
    rows = []
    for rec in csv.DictReader(io.StringIO(text)):
        rec = {k.strip().lower(): (v or "").strip() for k, v in rec.items() if k}
        rows.append((rec.get("channel id", ""), rec.get("channel title", "")))
    added = _save_channels(session, rows, "csv")
    flash(request, f"Imported {added} channels from the CSV.")
    return back("/youtube")


@app.post("/youtube/add")
def youtube_add(request: Request, background: BackgroundTasks, value: str = Form(...),
                user=Depends(require_user), session: Session = Depends(get_session)):
    values = youtube.parse_channels(value)[:300]
    if not values:
        flash(request, "No channels found. Paste @handles, channel URLs or UC… ids.")
    elif len(values) == 1:
        added, missing = youtube.add_many(session, values)
        flash(request, "Channel added." if added else ("Already added." if not missing else
              f"Couldn't find {missing[0]} on YouTube. Check the spelling, or paste the channel URL."))
    else:
        background.add_task(run_bg, youtube.import_in_background, values)
        flash(request, f"Looking up {len(values)} channels. Refresh in a minute; any that couldn't be found "
                       "will be listed below.")
    return back("/youtube")


@app.post("/youtube/{ch_id}/delete")
def youtube_delete(ch_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    ch = session.get(YoutubeChannel, ch_id)
    if ch:
        session.delete(ch)
        session.commit()
    return back("/youtube")


# --- settings & jobs -----------------------------------------------------------------------

MODEL_CHOICES = list(llm.PRICES)
# The model for each job, named for what it does (Settings → How it writes and thinks).
MODEL_ROLES = [
    ("leader", "Chief of Staff", "Decides what becomes a card, then checks it"),
    ("fast", "Quick jobs", "Scoring, sorting emails, checking offers"),
    ("search", "Web research", "Races, trip reports, web sources"),
    ("alerts", "Urgent check", "Whether a drop is real and urgent"),
    ("reading", "Reading summaries", "Links you save"),
    ("tasks", "Trip tasks", "What you ask about a trip"),
]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    keys = ["models", "daily_budget_usd", "schedule", "recipients", "trusted_senders", "paused"]
    values = {k: settings_store.get(session, k) for k in keys}
    values["style_guide"] = style.guide(session)
    values["questions_per_day"] = cos_questions.per_day(session)
    week_ago = utcnow() - timedelta(days=7)
    by_purpose = list(session.execute(
        select(LlmCall.purpose, func.count(LlmCall.id), func.sum(LlmCall.cost_usd))
        .where(LlmCall.ts >= week_ago).group_by(LlmCall.purpose).order_by(func.sum(LlmCall.cost_usd).desc())
    ))
    by_day = {}
    for ts, cost in session.execute(select(LlmCall.ts, LlmCall.cost_usd).where(LlmCall.ts >= week_ago)):
        day = _et(ts, "%a %b %-d")
        by_day[day] = by_day.get(day, 0) + (cost or 0)
    runs = list(session.scalars(select(JobRun).order_by(JobRun.id.desc()).limit(25)))
    env = {
        "Anthropic API key": bool(config.ANTHROPIC_API_KEY),
        "Resend API key": bool(config.RESEND_API_KEY),
        "Resend webhook secret": bool(config.RESEND_WEBHOOK_SECRET),
        "Email sign-in links (Resend)": bool(config.RESEND_API_KEY),
        "eBay API": bool(config.EBAY_CLIENT_ID),
        "Strava app (STRAVA_CLIENT_ID / SECRET)": strava.configured(),
    }
    strava_info = {"configured": strava.configured(), "connected": strava.connected(session),
                   "athlete": (settings_store.get(session, "strava") or {}).get("athlete", ""),
                   "summary": settings_store.get(session, "strava_summary") or ""}
    return render(request, "settings.html", values=values, models=MODEL_CHOICES, roles=MODEL_ROLES,
                  by_purpose=by_purpose, by_day=by_day, runs=runs, env=env, spent=llm.spent_today(), strava=strava_info,
                  days=DAYS)


@app.get("/settings/backup.json")
def settings_backup(user=Depends(require_user), session: Session = Depends(get_session)):
    """Download everything set up by hand, as JSON (no secrets or tokens)."""
    data = json.dumps(ops.backup(session), indent=2, default=str)
    name = f"board-backup-{utcnow():%Y-%m-%d}.json"
    return Response(data, media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/strava/connect")
def strava_connect(user=Depends(require_user)):
    if not strava.configured():
        raise HTTPException(400, "Set STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET on Render first.")
    return RedirectResponse(strava.authorize_url(), status_code=303)


@app.get("/strava/callback")
def strava_callback(request: Request, code: str = "", scope: str = "", state: str = "", error: str = "",
                    user=Depends(require_user), session: Session = Depends(get_session)):
    if error or not code:
        flash(request, f"Strava wasn't connected ({error or 'no code'}).")
        return back("/strava")
    if not strava.state_ok(state):
        flash(request, "That Strava link expired. Try Connect again.")
        return back("/strava")
    try:
        strava.exchange_code(session, code, scope)
        summary = strava.refresh_summary(session)
    except Exception as e:  # show any failure on the page
        log.exception("Strava connect failed")
        flash(request, f"Strava: {e}")
        return back("/strava")
    flash(request, "Strava connected." + ("" if summary else " No runs in the last six weeks yet."))
    return back("/strava")


@app.post("/strava/disconnect")
def strava_disconnect(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    strava.disconnect(session)
    flash(request, "Strava disconnected and its tokens deleted.")
    return back("/strava")


@app.post("/strava/refresh")
def strava_refresh(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    flash(request, "Training summary refreshed." if strava.refresh_summary(session) else "No runs found.")
    return back("/strava")


@app.post("/settings")
async def save_settings(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    form = await request.form()
    guide_text = (form.get("style_guide") or "").strip()
    # Store blank when it matches the built-in rules, so future improvements to them still apply.
    settings_store.set(session, "style_guide",
                       "" if guide_text == style.DEFAULT_STYLE_GUIDE.strip() else guide_text)
    settings_store.set(session, "models", {
        role: form.get(f"model_{role}") for role in settings_store.DEFAULTS["models"]
        if form.get(f"model_{role}") in MODEL_CHOICES
    })
    try:
        settings_store.set(session, "daily_budget_usd", float(form.get("daily_budget_usd") or 3))
    except ValueError:
        flash(request, "Numbers please.")
        return back("/settings")
    schedule = {}
    for key in settings_store.DEFAULTS["schedule"]:
        val = (form.get(f"sched_{key}") or "").strip()
        if key == "weekly_weekday":
            schedule[key] = int(val or 6)
        elif re.fullmatch(r"\d{1,2}:\d{2}", val):
            schedule[key] = val.zfill(5)
    settings_store.set(session, "schedule", schedule)
    recips = [r.strip() for r in re.split(r"[,\s]+", form.get("recipients") or "") if "@" in r]
    settings_store.set(session, "recipients", recips)
    trusted = [r.strip().lower() for r in re.split(r"[,\s]+", form.get("trusted_senders") or "") if "@" in r]
    settings_store.set(session, "trusted_senders", trusted)
    settings_store.set(session, "paused", form.get("paused") == "on")
    if (form.get("questions_per_day") or "").isdigit() and int(form["questions_per_day"]) in (5, 8, 10):
        settings_store.set(session, "cos_questions_per_day", int(form["questions_per_day"]))
    session.commit()
    flash(request, "Settings saved.")
    return back("/settings")


@app.post("/jobs/{name}")
def run_job_now(request: Request, background: BackgroundTasks, name: str, user=Depends(require_user)):
    labels = {"cycle": "Checking everything (fetching, scoring, research and new cards)",
              "hot": "Checking urgent sources", "triage": "Scoring new items"}
    if name not in labels:
        raise HTTPException(404)
    background.add_task(jobs.run_named, name)
    flash(request, f"{labels[name]} in the background. Check back in a few minutes (see “Recent jobs” below).")
    return back(request.headers.get("referer") or "/settings")
