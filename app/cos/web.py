"""Chief of Staff pages: the Desk, card buttons, the no-sign-in action page, Instructions, Profile, Strava."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import settings_store
from app.auth import require_user
from app.cos import cards, leader, links
from app.db import get_session, utcnow
from app.models import Card, Instruction, Subject

router = APIRouter()


def _m():
    from app import main

    return main


def desk_counts(session: Session) -> dict:
    open_n = session.scalar(select(func.count(Card.id)).where(Card.status == "open", Card.kind.in_(["urgent", "decision"]))) or 0
    worth = session.scalar(select(func.count(Card.id)).where(Card.status == "open", Card.kind == "fyi",
                                                             Card.created_at >= utcnow() - timedelta(days=14))) or 0
    snoozed = session.scalar(select(func.count(Subject.id)).where(Subject.state == "snoozed")) or 0
    return {"open": open_n, "worth": worth, "snoozed": snoozed}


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
        rows = list(session.scalars(select(Card).where(Card.status == "acted", Card.action_taken.in_(["done", "less", "task", "more"]),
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
    ctx["area_label"] = lambda a: cards.AREA_LABELS.get(a or "other", (a or "").title())
    ctx["updated"] = session.scalar(select(func.max(Card.created_at)))
    return _m().render(request, "desk.html", nav="desk", **ctx)


# --- buttons on the Desk (signed in) -----------------------------------------------------------------


def _start_work(background: BackgroundTasks, card: Card, verb: str, arg: str) -> str | None:
    """'task' and 'more' start something. Returns a page to go to, if the action needs one."""
    if verb == "task" and arg.startswith("trip:"):
        return f"/trips/{arg.split(':', 1)[1]}#tasks"
    if verb == "task" and arg.startswith("task:"):
        from app import trips

        background.add_task(_m().run_bg, trips.run_task, int(arg.split(":", 1)[1]))
    elif verb == "more":
        background.add_task(_m().run_bg, leader.tell_me_more, card.id)
    return None


@router.post("/cards/{card_id}/act")
def card_act(request: Request, background: BackgroundTasks, card_id: int, verb: str = Form(...), arg: str = Form(""),
             user=Depends(require_user), session: Session = Depends(get_session)):
    card = session.get(Card, card_id)
    if card is None or verb not in cards.VERBS:
        raise HTTPException(404)
    message = cards.apply_action(session, card, verb, arg)
    session.commit()
    goto = _start_work(background, card, verb, arg) if verb in ("task", "more") else None
    if goto:
        return RedirectResponse(goto, status_code=303)
    if verb in ("mute", "less"):  # the same page an email button opens, with the optional "why"
        return RedirectResponse(f"/a/{links.make_token(card.id, verb, arg)}/done", status_code=303)
    _m().flash(request, message)
    if verb not in ("undo", "unmute"):
        request.session["undo_card"] = card.id
    back = request.headers.get("referer") or "/"
    return RedirectResponse(back if back.startswith(str(request.base_url)) or back.startswith("/") else "/", status_code=303)


# --- buttons in emails (no sign-in; the signed link is the permission) ---------------------------------


DEFAULT_REASONS = ["Not my thing", "Bad timing", "Already handled"]


def _page(request: Request, **ctx) -> HTMLResponse:
    return _m().templates.TemplateResponse(request, "action.html", ctx)


def _load(session: Session, token: str):
    found = links.read_token(token)
    if found is None:
        return None, "", ""
    card_id, verb, arg = found
    return session.get(Card, card_id), verb, arg


def _label(card: Card, verb: str, arg: str) -> str:
    for a in card.actions or []:
        if a.get("verb") == verb and (a.get("arg") or "") == (arg or ""):
            return a.get("label") or verb
    return cards.ACTION_WORDS.get(verb, verb)


@router.get("/a/{token}", response_class=HTMLResponse)
def action_link(request: Request, token: str, session: Session = Depends(get_session)):
    # A GET never changes anything (mail scanners open links); the page submits itself in the browser.
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    if card.status == "acted" and card.action_taken == verb:
        return RedirectResponse(f"/a/{token}/done", status_code=303)
    return _page(request, state="pending", card=card, token=token, label=_label(card, verb, arg))


@router.post("/a/{token}")
def action_apply(request: Request, background: BackgroundTasks, token: str, session: Session = Depends(get_session)):
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    if not (card.status == "acted" and card.action_taken == verb):
        cards.apply_action(session, card, verb, arg)
        session.commit()
        goto = _start_work(background, card, verb, arg) if verb in ("task", "more") else None
        if goto:
            return RedirectResponse(goto, status_code=303)
    return RedirectResponse(f"/a/{token}/done", status_code=303)


@router.get("/a/{token}/done", response_class=HTMLResponse)
def action_done(request: Request, token: str, session: Session = Depends(get_session)):
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    ask = card.status == "acted" and card.action_taken in ("mute", "less") and not card.reason
    return _page(request, state="done", card=card, token=token, message=cards.confirmation(session, card),
                 can_undo=card.status == "acted", ask_reason=ask,
                 reasons=(card.how or {}).get("reasons") or DEFAULT_REASONS)


@router.post("/a/{token}/undo", response_class=HTMLResponse)
def action_undo(request: Request, token: str, session: Session = Depends(get_session)):
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    message = cards.apply_action(session, card, "undo")
    session.commit()
    return _page(request, state="done", card=card, token=token, message=message, can_undo=False, ask_reason=False)


@router.post("/a/{token}/reason", response_class=HTMLResponse)
def action_reason(request: Request, token: str, reason: str = Form(""), session: Session = Depends(get_session)):
    card, verb, arg = _load(session, token)
    if card is None:
        return _page(request, state="invalid", card=None)
    cards.record_reason(session, card, reason)
    session.commit()
    return _page(request, state="done", card=card, token=token, message=cards.confirmation(session, card),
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


# --- Chief of Staff controls on Settings --------------------------------------------------------------


@router.post("/cos/mode")
def cos_mode(request: Request, mode: str = Form(...), user=Depends(require_user), session: Session = Depends(get_session)):
    if mode in ("off", "shadow", "live"):
        settings_store.set(session, "cos_mode", mode)
        session.commit()
        _m().flash(request, {"off": "Chief of Staff is off.", "shadow": "Shadow mode: cards on the Desk, nothing emailed.",
                             "live": "Live: the Chief of Staff now emails you, and the old board and newsletter stop."}[mode])
    return RedirectResponse("/settings#cos", status_code=303)


@router.post("/cos/preview/{which}")
def cos_preview(request: Request, which: str, user=Depends(require_user), session: Session = Depends(get_session)):
    from app import emailer
    from app.cos import emails

    if which == "evening":
        made = emails.evening(session, send=False)
    elif which == "weekly":
        made = emails.weekly(session, send=False)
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
    return _m().render(request, "profile.html", nav="profile", profile=settings_store.get(session, "profile"),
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
