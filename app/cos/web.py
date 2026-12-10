"""Chief of Staff pages: the Desk, card buttons, the no-sign-in action page, Instructions, Profile, Strava."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import settings_store, trips
from app.auth import require_user
from app.cos import cards, leader, links
from app.db import get_session, utcnow
from app.models import Card, Instruction, Question, Subject

router = APIRouter()


def _m():
    from app import main

    return main


def desk_counts(session: Session) -> dict:
    open_n = session.scalar(select(func.count(Card.id)).where(Card.status == "open", Card.kind.in_(["urgent", "decision"]))) or 0
    worth = session.scalar(select(func.count(Card.id)).where(Card.status == "open", Card.kind == "fyi",
                                                             Card.created_at >= utcnow() - timedelta(days=14))) or 0
    snoozed = session.scalar(select(func.count(Subject.id)).where(Subject.state == "snoozed")) or 0
    from app.cos import questions

    return {"open": open_n, "worth": worth, "snoozed": snoozed, "questions": questions.waiting_count(session)}


def _subjects(session: Session, rows: list[Card]) -> dict[int, Subject]:
    ids = {c.subject_id for c in rows}
    return {s.id: s for s in session.scalars(select(Subject).where(Subject.id.in_(ids or {0})))}


@router.get("/", response_class=HTMLResponse)
def desk(request: Request, tab: str = "open", user=Depends(require_user), session: Session = Depends(get_session)):
    tab = tab if tab in ("open", "worth", "snoozed", "done", "muted") else "open"
    ctx: dict = {"tab": tab, "urgent": [], "decisions": [], "fyis": [], "rows": []}
    if tab == "open":
        rows = list(session.scalars(select(Card).where(Card.status == "open", Card.kind.in_(["urgent", "decision"]))
                                    .order_by(Card.created_at.desc())))
        ctx["urgent"] = [c for c in rows if c.kind == "urgent"]
        ctx["decisions"] = [c for c in rows if c.kind == "decision"]
    elif tab == "worth":
        rows = list(session.scalars(select(Card).where(Card.status == "open", Card.kind == "fyi",
                                                       Card.created_at >= utcnow() - timedelta(days=14))
                                    .order_by(Card.created_at.desc()).limit(60)))
        ctx["fyis"] = rows
    elif tab == "snoozed":
        subs = list(session.scalars(select(Subject).where(Subject.state == "snoozed").order_by(Subject.snooze_until)))
        rows = [session.get(Card, s.last_card_id) for s in subs if s.last_card_id]
        rows = [c for c in rows if c is not None]
    elif tab == "done":
        rows = list(session.scalars(select(Card).where(Card.status == "acted", Card.action_taken.in_(["done", "good", "plan", "tobook", "less", "task", "more"]),
                                                       Card.acted_at >= utcnow() - timedelta(days=30))
                                    .order_by(Card.acted_at.desc()).limit(60)))
    else:
        subs = list(session.scalars(select(Subject).where(Subject.state == "muted").order_by(Subject.updated_at.desc()).limit(60)))
        rows = [session.get(Card, s.last_card_id) for s in subs if s.last_card_id]
        rows = [c for c in rows if c is not None]
    if tab in ("snoozed", "done", "muted"):
        ctx["rows"] = rows
    everything = ctx["urgent"] + ctx["decisions"] + ctx["fyis"] + ctx["rows"]
    ctx["subjects"] = _subjects(session, everything)
    ctx["day_menus"] = trips.day_menus(session, everything)  # trip ideas: "Add to trip ▾" lists the trip's days
    ctx["area_label"] = lambda a: cards.AREA_LABELS.get(a or "other", (a or "").title())
    ctx["updated"] = session.scalar(select(func.max(Card.created_at)))
    return _m().render(request, "desk.html", nav="desk", **ctx)


# --- buttons on the Desk (signed in) -----------------------------------------------------------------


def _safe_back(value: str | None) -> str:
    """A page on this site to return to after a button (never another site)."""
    v = (value or "").strip()
    if v.startswith("/") and not v.startswith("//") and not any(ch in v for ch in "\\\r\n"):
        return v
    return ""


def _start_work(background: BackgroundTasks, card: Card, verb: str, arg: str) -> str | None:
    """'task' and 'more' start something. Returns a page to go to, if the action needs one."""
    if verb == "task" and arg.startswith("trip:"):
        return f"/trips/{arg.split(':', 1)[1]}#tasks"
    if verb == "task" and arg.startswith("task:"):
        background.add_task(_m().run_bg, trips.run_task, int(arg.split(":", 1)[1]))
    elif verb == "more":
        background.add_task(_m().run_bg, leader.tell_me_more, card.id)
    return None


def _in_place(request: Request) -> bool:
    """The Desk's script sent this and wants JSON back instead of a reload."""
    return request.headers.get("x-requested-with") == "fetch"


def _reasons(card: Card, verb: str) -> list[str]:
    """One-tap answers for the optional "why"."""
    if verb == "good":
        return cards.LIKE_REASONS
    return (card.how or {}).get("reasons") or DEFAULT_REASONS


@router.post("/cards/{card_id}/act")
def card_act(request: Request, background: BackgroundTasks, card_id: int, verb: str = Form(...), arg: str = Form(""),
             back: str = Form(""), user=Depends(require_user), session: Session = Depends(get_session)):
    card = session.get(Card, card_id)
    if card is None or verb not in cards.VERBS:
        raise HTTPException(404)
    message = cards.apply_action(session, card, verb, arg)
    session.commit()
    goto = _start_work(background, card, verb, arg) if verb in ("task", "more") else None
    if _in_place(request):  # the row leaves the page; a bar offers Undo, or the "why" box opens
        counts = desk_counts(session)
        return JSONResponse({"message": message, "goto": goto or "", "undo": verb not in ("undo", "unmute"),
                             "ask": verb in cards.ASK_WHY, "reasons": _reasons(card, verb) if verb in cards.ASK_WHY else [],
                             "title": card.title, "counts": {k: counts[k] for k in ("open", "worth", "snoozed")},
                             "line": (card.undo or {}).get("trip", {}).get("line") if verb in ("plan", "tobook", "done") else None})
    if goto:
        return RedirectResponse(goto, status_code=303)
    back = _safe_back(back)
    if verb in cards.ASK_WHY:  # the same page an email button opens, with the optional "why"
        token = links.make_token(card.id, verb, arg)
        return RedirectResponse(f"/a/{token}/done" + (f"?{urlencode({'back': back})}" if back else ""), status_code=303)
    _m().flash(request, message)
    if verb not in ("undo", "unmute"):
        request.session["undo_card"] = card.id
    if not back:  # an older page without the field: the browser sends no referrer here, so this is usually "/"
        ref = request.headers.get("referer") or ""
        back = ref if ref.startswith(str(request.base_url)) else "/"
    return RedirectResponse(back, status_code=303)


@router.post("/cards/{card_id}/reason")
def card_reason(card_id: int, reason: str = Form(""), user=Depends(require_user), session: Session = Depends(get_session)):
    """The "why" box on the Desk."""
    card = session.get(Card, card_id)
    if card is None:
        raise HTTPException(404)
    cards.record_reason(session, card, reason)
    session.commit()
    return JSONResponse({"message": "Thanks. I'll keep that in mind."})


# --- buttons in emails (no sign-in; the signed link is the permission) ---------------------------------


DEFAULT_REASONS = ["Not my thing", "Bad timing", "Already handled"]


def _page(request: Request, back: str = "", **ctx) -> HTMLResponse:
    ctx["back"] = _safe_back(back)  # the Desk tab a signed-in click came from; "Open the Desk" returns there
    return _m().templates.TemplateResponse(request, "action.html", ctx)


def _load(session: Session, token: str):
    found = links.read_token(token)
    if found is None:
        return None, "", ""
    card_id, verb, arg = found
    return session.get(Card, card_id), verb, arg


def _label(card: Card, verb: str, arg: str) -> str:
    if verb == "plan":  # a day picked on the "Which day?" page
        return f"Adding to {trips._parse_when(arg):%a %b %-d}" if arg and trips._parse_when(arg) else "Adding to the trip"
    for a in card.actions or []:
        if a.get("verb") == verb and (a.get("arg") or "") == (arg or ""):
            return a.get("label") or verb
    return cards.NO_OFFER_LABEL if verb == "nooffer" else cards.ACTION_WORDS.get(verb, verb)


def _pick_page(request: Request, session: Session, card: Card, token: str) -> HTMLResponse:
    """'Add to trip' from an email: the trip's days to pick from. Each day is its own signed plan link."""
    if card.status != "open":  # already added (or handled some other way): say so, with Undo
        return _page(request, state="done", card=card, token=token, message=cards.confirmation(session, card),
                     can_undo=card.status == "acted", ask_reason=False)
    trip = trips.trip_for_card(session, card)
    plan = next((a for a in card.actions or [] if a.get("verb") == "plan"), {})
    no = next((a for a in card.actions or [] if a.get("verb") in ("mute", "dismiss")), {"verb": "dismiss", "label": "Not for us"})
    days = trips.day_choices(session, trip) if trip is not None else []
    for d in days:
        d["token"] = links.make_token(card.id, "plan", d["date"])
    src = next((x for x in ((card.how or {}).get("sources") or []) if isinstance(x, str) and x.startswith("http")), "")
    return _page(request, state="pick", card=card, trip=trip, days=days, suggested=plan.get("arg") or "", source=src,
                 none_token=links.make_token(card.id, "plan", ""), no_token=links.make_token(card.id, no["verb"]),
                 no_label=no.get("label") or "Not for us")


@router.get("/a/{token}", response_class=HTMLResponse)
def action_link(request: Request, token: str, session: Session = Depends(get_session)):
    # A GET never changes anything (mail scanners open links); the page submits itself in the browser.
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    if verb == "pick":
        return _pick_page(request, session, card, token)
    if card.status == "acted" and card.action_taken == verb:
        return RedirectResponse(f"/a/{token}/done", status_code=303)
    return _page(request, state="pending", card=card, token=token, label=_label(card, verb, arg))


@router.post("/a/{token}")
def action_apply(request: Request, background: BackgroundTasks, token: str, session: Session = Depends(get_session)):
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    if verb == "pick":  # the "Which day?" page only shows; each day posts its own link
        return RedirectResponse(f"/a/{token}", status_code=303)
    if not (card.status == "acted" and card.action_taken == verb):
        cards.apply_action(session, card, verb, arg)
        session.commit()
        goto = _start_work(background, card, verb, arg) if verb in ("task", "more") else None
        if goto:
            return RedirectResponse(goto, status_code=303)
    return RedirectResponse(f"/a/{token}/done", status_code=303)


@router.get("/a/{token}/done", response_class=HTMLResponse)
def action_done(request: Request, token: str, back: str = "", session: Session = Depends(get_session)):
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    ask = card.status == "acted" and card.action_taken in cards.ASK_WHY and not card.reason
    return _page(request, back, state="done", card=card, token=token, message=cards.confirmation(session, card),
                 can_undo=card.status == "acted", ask_reason=ask, reasons=_reasons(card, card.action_taken))


@router.post("/a/{token}/undo", response_class=HTMLResponse)
def action_undo(request: Request, token: str, back: str = Form(""), session: Session = Depends(get_session)):
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    message = cards.apply_action(session, card, "undo")
    session.commit()
    return _page(request, back, state="done", card=card, token=token, message=message, can_undo=False, ask_reason=False)


@router.post("/a/{token}/reason", response_class=HTMLResponse)
def action_reason(request: Request, token: str, reason: str = Form(""), back: str = Form(""),
                  session: Session = Depends(get_session)):
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    cards.record_reason(session, card, reason)
    session.commit()
    return _page(request, back, state="done", card=card, token=token, message=cards.confirmation(session, card),
                 can_undo=card.status == "acted", ask_reason=False, thanks="Thanks. I'll keep that in mind.")


# --- answers to the weekly 1:1 questions (no sign-in; signed links) -------------------------------------


@router.get("/q/{token}", response_class=HTMLResponse)
def question_link(request: Request, token: str):
    from types import SimpleNamespace

    from app.cos import emails

    found = emails.read_answer(token)
    if found is None:
        return _page(request, state="invalid", card=None)
    question, answer = found
    return _m().templates.TemplateResponse(request, "action.html", {
        "state": "pending", "card": SimpleNamespace(title=question), "token": token, "label": answer.label,
        "post_to": f"/q/{token}"})


@router.post("/q/{token}")
def question_apply(request: Request, token: str, session: Session = Depends(get_session)):
    from types import SimpleNamespace

    from app.cos import emails

    found = emails.read_answer(token)
    if found is None:
        return _page(request, state="invalid", card=None)
    question, answer = found
    message, goto = emails.apply_answer(session, question, answer)
    if goto:
        return RedirectResponse(goto, status_code=303)
    return _page(request, state="done", card=SimpleNamespace(title=question), token=token, message=message,
                 can_undo=False, ask_reason=False)


# --- daily questions: one at a time on the board (signed in, or with the link from the email) --------------


def _deck_allowed(request: Request, t: str) -> bool:
    from app.auth import current_user
    from app.cos import questions

    return current_user(request) is not None or questions.deck_ok(t)


def _to_deck(t: str = "", last: int = 0) -> RedirectResponse:
    q = {k: v for k, v in (("t", t), ("last", last)) if v}
    return RedirectResponse("/questions" + (f"?{urlencode(q)}" if q else ""), status_code=303)


def _question(request: Request, session: Session, qid: int, t: str) -> Question:
    from app.auth import LoginRequired

    if not _deck_allowed(request, t):
        raise LoginRequired()
    q = session.get(Question, qid)
    if q is None:
        raise HTTPException(404)
    return q


@router.get("/questions", response_class=HTMLResponse)
def questions_page(request: Request, t: str = "", last: int = 0, session: Session = Depends(get_session)):
    from app.auth import LoginRequired
    from app.cos import questions

    if not _deck_allowed(request, t):
        raise LoginRequired()
    rows = questions.deck(session)
    current = next((q for q in rows if q.status == "waiting"), None)
    saved = session.get(Question, last) if last else None
    if saved is not None and saved.status != "answered":
        saved = None
    day = questions.latest_day(session)
    changed = [q for q in rows if q.status == "answered" and q.changes]
    return _m().render(request, "questions.html", nav="desk", tab="questions", rows=rows, current=current, saved=saved,
                       t=t, done=sum(1 for q in rows if q.status != "waiting"), spares=questions.spares_left(session),
                       took=questions.took(rows), changed=changed, is_today=day == questions.today(),
                       more_n=min(questions.MORE, questions.spares_left(session)), area_label=lambda a: cards.AREA_LABELS.get(a or "other") or "")


@router.post("/questions/{qid}/answer")
async def question_answer(request: Request, qid: int, session: Session = Depends(get_session)):
    from app.cos import questions

    form = await request.form()
    t = str(form.get("t") or "")
    q = _question(request, session, qid, t)
    try:
        option = int(form["option"]) if form.get("option") not in (None, "") else None
    except ValueError:
        option = None
    try:
        questions.answer(session, q, option=option, picked=[str(p) for p in form.getlist("picked")],
                         words=str(form.get("words") or ""))
    except ValueError:
        raise HTTPException(400)
    session.commit()
    return _to_deck(t, q.id)


@router.post("/questions/{qid}/{verb}")
def question_verb(request: Request, qid: int, verb: str, t: str = Form(""), session: Session = Depends(get_session)):
    from app.cos import questions

    q = _question(request, session, qid, t)
    if verb == "skip":
        questions.skip(session, q)
    elif verb == "never":
        questions.never(session, q)
    elif verb == "undo":
        questions.undo(session, q)
    else:
        raise HTTPException(404)
    session.commit()
    return _to_deck(t)


@router.post("/questions-more")
def questions_more(request: Request, t: str = Form(""), session: Session = Depends(get_session)):
    from app.auth import LoginRequired
    from app.cos import questions

    if not _deck_allowed(request, t):
        raise LoginRequired()
    questions.more(session)
    return _to_deck(t)


@router.get("/qa/{token}", response_class=HTMLResponse)
def question_email_link(request: Request, token: str, session: Session = Depends(get_session)):
    """An answer button in the email. A GET changes nothing (mail scanners open links); the page submits itself."""
    from types import SimpleNamespace

    from app.cos import questions

    found = questions.read_answer(token)
    q = session.get(Question, found[0]) if found else None
    if q is None or not 0 <= found[1] < len(q.options or []):
        return _page(request, state="invalid", card=None)
    if q.status != "waiting":
        return _to_deck(questions.deck_token(), q.id if q.status == "answered" else 0)
    return _m().templates.TemplateResponse(request, "action.html", {
        "state": "pending", "card": SimpleNamespace(title=q.text), "token": token, "label": q.options[found[1]]["label"],
        "post_to": f"/qa/{token}"})


@router.post("/qa/{token}")
def question_email_answer(request: Request, token: str, session: Session = Depends(get_session)):
    from app.cos import questions

    found = questions.read_answer(token)
    q = session.get(Question, found[0]) if found else None
    if q is None or not 0 <= found[1] < len(q.options or []):
        return _page(request, state="invalid", card=None)
    if q.status == "waiting":
        questions.answer(session, q, option=found[1])
        session.commit()
    return _to_deck(questions.deck_token(), q.id)


# --- email previews on Settings --------------------------------------------------------------


@router.post("/cos/preview/{which}")
def cos_preview(request: Request, which: str, user=Depends(require_user), session: Session = Depends(get_session)):
    from app import emailer
    from app.cos import emails

    if which == "daily":
        made = emails.daily(session, send=False)
    elif which == "morning":
        made = emails.morning(session, send=False)
    elif which == "weekly":
        made = emails.weekly(session, send=False)
    elif which == "hood":
        from app.cos import hood

        built = hood.build(session, preview=True)
        made = built[:2] if built else None
    else:
        card = session.scalar(select(Card).where(Card.kind == "urgent").order_by(Card.id.desc()).limit(1))
        made = emails.urgent(session, card, send=False) if card else None
    if not made:
        _m().flash(request, "Nothing to preview yet: no cards of that kind.")
        return RedirectResponse("/settings#cos", status_code=303)
    subject, html = made
    try:
        emailer.send(emailer.recipients(session), f"Preview: {subject}", html)
        _m().flash(request, f"Sent a preview of “{subject}”. Nothing was marked as sent.")
    except emailer.EmailError as e:
        _m().flash(request, f"Preview failed: {e}")
    return RedirectResponse("/settings#cos", status_code=303)


# --- Instructions -------------------------------------------------------------------------------------


@router.get("/instructions", response_class=HTMLResponse)
def instructions_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    rows = list(session.scalars(select(Instruction).order_by(Instruction.id)))
    order = [a for a in leader.AREAS if a != "other"] + ["other"]
    groups = []
    for area in order:
        items = [r for r in rows if (r.area or "other") == area]
        if items:
            groups.append((cards.AREA_LABELS.get(area) or "Everything else", items))
    unknown = [r for r in rows if (r.area or "other") not in order]
    if unknown:
        groups.append(("Everything else", unknown))
    active = sum(1 for r in rows if r.active)
    learned = sum(1 for r in rows if r.source == "learned" and r.active)
    return _m().render(request, "instructions.html", nav="instructions", groups=groups, active=active, learned=learned,
                       areas=[(a, cards.AREA_LABELS.get(a) or "Everything else") for a in order])


@router.post("/instructions")
def instructions_add(request: Request, text: str = Form(...), area: str = Form("other"),
                     user=Depends(require_user), session: Session = Depends(get_session)):
    if text.strip():
        session.add(Instruction(text=text.strip()[:500], area=area if area in leader.AREAS else "other", source="manual"))
        session.commit()
        _m().flash(request, "Added. Your Chief of Staff follows it from the next cycle.")
    return RedirectResponse("/instructions", status_code=303)


@router.post("/instructions/{rule_id}/toggle")
def instructions_toggle(rule_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    rule = session.get(Instruction, rule_id)
    if rule is not None:
        rule.active = not rule.active
        session.commit()
    return RedirectResponse("/instructions", status_code=303)


@router.post("/instructions/{rule_id}/delete")
def instructions_delete(request: Request, rule_id: int, user=Depends(require_user), session: Session = Depends(get_session)):
    rule = session.get(Instruction, rule_id)
    if rule is not None:
        session.delete(rule)
        session.commit()
        _m().flash(request, "Removed.")
    return RedirectResponse("/instructions", status_code=303)


# --- Profile and Strava (moved out of Settings into the Context group) -----------------------------------


@router.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    from app.cos import questions

    profile = settings_store.get(session, "profile") or ""
    added = [(line, when) for line, when in questions.from_questions(session, "profile").items() if line and line in profile]
    return _m().render(request, "profile.html", nav="profile", profile=profile, from_q=added,
                       owner_name=settings_store.get(session, "owner_name"))


@router.post("/profile")
def profile_save(request: Request, profile: str = Form(""), owner_name: str = Form(""),
                 user=Depends(require_user), session: Session = Depends(get_session)):
    settings_store.set(session, "profile", profile.strip())
    settings_store.set(session, "owner_name", owner_name.strip() or settings_store.DEFAULTS["owner_name"])
    session.commit()
    _m().flash(request, "Saved.")
    return RedirectResponse("/profile", status_code=303)


@router.get("/strava", response_class=HTMLResponse)
def strava_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    from app import strava

    info = {"configured": strava.configured(), "connected": strava.connected(session),
            "athlete": (settings_store.get(session, "strava") or {}).get("athlete", ""),
            "summary": settings_store.get(session, "strava_summary") or ""}
    return _m().render(request, "strava.html", nav="strava", strava=info)
