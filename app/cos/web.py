"""Chief of Staff pages: the Desk, card buttons, the no-sign-in action page, Instructions, Profile, Strava."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import settings_store
from app.auth import require_user
from app.cos import cards, leader, links
from app.db import get_session, utcnow
from app.models import AppIdea, Card, IdeaShot, Instruction, Subject

router = APIRouter()


def _m():
    from app import main

    return main


def desk_counts(session: Session) -> dict:
    open_n = session.scalar(select(func.count(Card.id)).where(Card.status == "open", Card.kind.in_(["urgent", "decision"]))) or 0
    worth = session.scalar(select(func.count(Card.id)).where(Card.status == "open", Card.kind == "fyi",
                                                             Card.created_at >= utcnow() - timedelta(days=14))) or 0
    snoozed = session.scalar(select(func.count(Subject.id)).where(Subject.state == "snoozed")) or 0
    ready = session.scalar(select(func.count(AppIdea.id)).where(AppIdea.status == "ready")) or 0
    return {"open": open_n, "worth": worth, "snoozed": snoozed, "ready_changes": ready}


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
        from app import trips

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

    if which == "daily":
        made = emails.daily(session, send=False)
    elif which == "morning":
        made = emails.morning(session, send=False)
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


# --- App ideas (signed links from emails, and the App changes page) -------------------------------------------


def _idea_page(request: Request, **ctx) -> HTMLResponse:
    return _m().templates.TemplateResponse(request, "idea_page.html", ctx)


def _load_idea(session: Session, tok: str, *allowed: str):
    from app.cos import ideas

    found = ideas.read_token(tok)
    if found is None or found[1] not in allowed:
        return None
    return session.get(AppIdea, found[0])


IDEA_LABELS = {"build": "Starting the build", "decline": "Not now", "merge": "Merging"}


@router.get("/i/{tok}", response_class=HTMLResponse)
def idea_link(request: Request, tok: str, session: Session = Depends(get_session)):
    from app.cos import ideas

    found = ideas.read_token(tok)
    idea = session.get(AppIdea, found[0]) if found and found[1] in IDEA_LABELS else None
    if idea is None:
        return _idea_page(request, state="invalid", idea=None)
    return _idea_page(request, state="pending", idea=idea, token=tok, label=IDEA_LABELS[found[1]])


@router.post("/i/{tok}", response_class=HTMLResponse)
def idea_apply(request: Request, tok: str, session: Session = Depends(get_session)):
    from app.cos import github, ideas

    found = ideas.read_token(tok)
    idea = session.get(AppIdea, found[0]) if found and found[1] in IDEA_LABELS else None
    if idea is None:
        return _idea_page(request, state="invalid", idea=None)
    try:
        message = {"build": ideas.start_build, "decline": ideas.decline, "merge": ideas.merge}[found[1]](session, idea)
    except github.GitHubError as e:
        message = f"GitHub said no: {e}"
    return _idea_page(request, state="done", idea=idea, message=message)


@router.get("/i/{tok}/edit", response_class=HTMLResponse)
def idea_edit(request: Request, tok: str, session: Session = Depends(get_session)):
    idea = _load_idea(session, tok, "edit")
    if idea is None:
        return _idea_page(request, state="invalid", idea=None)
    if idea.status != "suggested":
        return _idea_page(request, state="done", idea=idea, message="This one is already underway.")
    return _idea_page(request, state="edit", idea=idea, token=tok)


@router.post("/i/{tok}/edit", response_class=HTMLResponse)
async def idea_edit_submit(request: Request, tok: str, session: Session = Depends(get_session)):
    from app.cos import github, ideas

    idea = _load_idea(session, tok, "edit")
    if idea is None:
        return _idea_page(request, state="invalid", idea=None)
    form = await request.form()
    keep = {int(k) for k in form.getlist("keep") if str(k).isdigit()}
    plan = [str(form.get(f"step_{i}") or "") for i in sorted(keep)]
    try:
        message = ideas.start_build(session, idea, plan=plan, notes=str(form.get("notes") or ""))
    except github.GitHubError as e:
        message = f"GitHub said no: {e}"
    return _idea_page(request, state="done", idea=idea, message=message)


@router.get("/i/{tok}/changes", response_class=HTMLResponse)
def idea_changes(request: Request, tok: str, session: Session = Depends(get_session)):
    idea = _load_idea(session, tok, "changes")
    if idea is None:
        return _idea_page(request, state="invalid", idea=None)
    return _idea_page(request, state="changes", idea=idea, token=tok)


@router.post("/i/{tok}/changes", response_class=HTMLResponse)
def idea_changes_submit(request: Request, tok: str, note: str = Form(""), session: Session = Depends(get_session)):
    from app.cos import github, ideas

    idea = _load_idea(session, tok, "changes")
    if idea is None:
        return _idea_page(request, state="invalid", idea=None)
    try:
        message = ideas.request_changes(session, idea, note)
    except github.GitHubError as e:
        message = f"GitHub said no: {e}"
    return _idea_page(request, state="done", idea=idea, message=message)


@router.get("/i/{tok}/mockup", response_class=HTMLResponse)
def idea_mockup(request: Request, tok: str, session: Session = Depends(get_session)):
    from app.cos import ideas

    idea = _load_idea(session, tok, "view")
    if idea is None or not idea.mockup_html:
        return _idea_page(request, state="invalid", idea=None)
    doc = ('<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="/static/memo.css"></head>'
           f'<body style="padding:14px;background:transparent">{idea.mockup_html}</body></html>')
    return _idea_page(request, state="mockup", idea=idea, mockup_doc=doc, build_token=ideas.token(idea.id, "build"),
                      edit_token=ideas.token(idea.id, "edit"), decline_token=ideas.token(idea.id, "decline"))


@router.get("/i/{tok}/shot/{shot_id}.png")
def idea_shot(tok: str, shot_id: int, session: Session = Depends(get_session)):
    from fastapi.responses import Response

    idea = _load_idea(session, tok, "view")
    shot = session.get(IdeaShot, shot_id) if idea else None
    if shot is None or shot.idea_id != idea.id:
        raise HTTPException(404)
    return Response(shot.png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/changes", response_class=HTMLResponse)
def changes_page(request: Request, user=Depends(require_user), session: Session = Depends(get_session)):
    from app.cos import github, ideas

    rows = list(session.scalars(select(AppIdea).order_by(AppIdea.id.desc()).limit(80)))
    order = {"ready": 0, "building": 1, "suggested": 2, "merged": 3, "failed": 4, "declined": 5}
    rows.sort(key=lambda r: (order.get(r.status, 9), -r.id))
    tokens = {r.id: {a: ideas.token(r.id, a) for a in ("view", "edit", "changes")} for r in rows}
    return _m().render(request, "changes.html", nav="changes", rows=rows, tokens=tokens, github_ready=github.configured())


@router.post("/changes/suggest")
def changes_suggest(request: Request, background: BackgroundTasks, text: str = Form(...), user=Depends(require_user)):
    from app.cos import ideas

    if text.strip():
        background.add_task(_m().run_bg, ideas.from_owner, text.strip()[:2000])
        _m().flash(request, "Writing it up as a plan. Refresh in a minute.")
    return RedirectResponse("/changes", status_code=303)


@router.post("/changes/{idea_id}/{action}")
def changes_act(request: Request, idea_id: int, action: str, user=Depends(require_user), session: Session = Depends(get_session)):
    from app.cos import github, ideas

    idea = session.get(AppIdea, idea_id)
    if idea is None or action not in ("build", "decline", "merge"):
        raise HTTPException(404)
    try:
        message = {"build": ideas.start_build, "decline": ideas.decline, "merge": ideas.merge}[action](session, idea)
    except github.GitHubError as e:
        message = f"GitHub said no: {e}"
    _m().flash(request, message)
    return RedirectResponse("/changes", status_code=303)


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
