from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import emailer, llm, settings_store
from app.cos import cards, emails, links, replies
from app.db import init_db, session_scope
from app.main import app
from app.models import Card, Instruction, Newsletter, Question, Subject


def _wipe(s):
    for c in s.scalars(select(Card)):
        s.delete(c)
    for subj in s.scalars(select(Subject)):
        s.delete(subj)
    for r in s.scalars(select(Instruction)):
        s.delete(r)
    for n in s.scalars(select(Newsletter).where(Newsletter.kind.like("cos_%"))):
        s.delete(n)
    for q in s.scalars(select(Question)):
        s.delete(q)


def _seed(s):
    u = cards.propose(s, key="inciardi:city-point", title="Inciardi's holiday shop is open at City Point, Brooklyn",
                      kind="urgent", area="inciardi", body="Dec 1-20, daily 11am-7pm.", facts={"w": "1"},
                      how={"why": "Matches your alert rule.", "sources": ["https://www.instagram.com/p/x"],
                           "checks": ["Facts match the material", "! Not confirmed by the organizer"],
                           "reasons": ["Already have them", "Not my thing"]})
    d = cards.propose(s, key="races:chicago-lottery", title="Chicago 2027 lottery results expected Dec 8", kind="decision",
                      area="races", facts={"d": "2026-12-08"},
                      actions=[{"verb": "snooze", "label": "Remind me Dec 8", "arg": "2026-12-08"},
                               {"verb": "mute", "label": "Not in the lottery"}, {"verb": "done", "label": "Done"}])
    f = cards.propose(s, key="running:brooklyn-half", title="Brooklyn Half 2027: the drawing is Jan 13", kind="fyi",
                      area="running", how={"sources": ["https://www.nyrr.org/x"]})
    s.flush()
    return u, d, f


def test_desk_tabs_and_buttons():
    init_db()
    client = TestClient(app)
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        ids = (u.id, d.id, f.id)
    page = client.get("/")
    assert page.status_code == 200 and "Inciardi&#39;s holiday shop" in page.text and "Remind me Dec 8" in page.text
    assert "How I got here" in page.text and "Not confirmed by the organizer" in page.text and "instagram.com" in page.text
    worth = client.get("/?tab=worth")
    assert "Brooklyn Half 2027" in worth.text and "Less like this" in worth.text

    r = client.post(f"/cards/{ids[1]}/act", data={"verb": "snooze", "arg": "2026-12-08"}, headers={"referer": "/"})
    assert r.status_code == 200 and "I&#39;ll remind you Tue Dec 8" in r.text and "Undo" in r.text
    assert "Chicago 2027" in client.get("/?tab=snoozed").text

    r = client.post(f"/cards/{ids[0]}/act", data={"verb": "mute", "arg": ""})
    assert "Got it. Not for you." in r.text and "Already have them" in r.text  # card-specific reasons
    token = links.make_token(ids[0], "mute", "")
    client.post(f"/a/{token}/reason", data={"reason": "Already have them"})
    with session_scope() as s:
        rule = s.scalar(select(Instruction).where(Instruction.from_card_id == ids[0]))
        assert rule is not None and "Already have them" in rule.text and rule.source == "learned"
    assert "Inciardi" in client.get("/?tab=muted").text
    with session_scope() as s:
        _wipe(s)


def test_buttons_return_to_their_tab():
    init_db()
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        fid, did = f.id, d.id
    worth = client.get("/?tab=worth")
    assert 'name="back" value="/?tab=worth"' in worth.text  # every button on the tab carries it
    assert '<a class="t" href="https://www.nyrr.org/x" target="_blank"' in worth.text  # the title opens the article
    assert '<a class="ttl" href="https://www.instagram.com/p/x" target="_blank"' in client.get("/").text
    assert '<span class="ttl">Chicago 2027 lottery' in client.get("/").text  # no source, no link

    r = client.post(f"/cards/{fid}/act", data={"verb": "done", "back": "/?tab=worth"})
    assert r.status_code == 303 and r.headers["location"] == "/?tab=worth"
    page = client.get("/?tab=worth")
    assert "Undo" in page.text and 'name="back" value="/?tab=worth"' in page.text  # the flash Undo comes back here too
    r = client.post(f"/cards/{fid}/act", data={"verb": "undo", "back": "/?tab=worth"})
    assert r.headers["location"] == "/?tab=worth"

    # Less like this opens the "why" page; its Desk link and forms return to the tab
    r = client.post(f"/cards/{fid}/act", data={"verb": "less", "back": "/?tab=worth"})
    assert r.headers["location"].endswith("/done?back=%2F%3Ftab%3Dworth")
    why = client.get(r.headers["location"])
    assert 'href="/?tab=worth"' in why.text and 'name="back" value="/?tab=worth"' in why.text
    token = links.make_token(fid, "less", "")
    thanks = client.post(f"/a/{token}/reason", data={"reason": "Not my thing", "back": "/?tab=worth"})
    assert 'href="/?tab=worth"' in thanks.text

    # never another site
    for bad in ("https://example.com/", "//example.com/", "/\\example.com"):
        r = client.post(f"/cards/{did}/act", data={"verb": "snooze", "arg": "1d", "back": bad})
        assert r.headers["location"] == "/"
    email_page = client.get(f"/a/{links.make_token(did, 'snooze', '1d')}/done?back=https://example.com")
    assert 'href="/"' in email_page.text
    with session_scope() as s:
        _wipe(s)


def test_dismiss_is_not_done():
    from app.cos import leader

    init_db()
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        fid, did = f.id, d.id
    assert "Dismiss" in client.get("/?tab=worth").text and "Dismiss" in client.get("/").text  # in the ⋯ menus
    r = client.post(f"/cards/{fid}/act", data={"verb": "dismiss", "back": "/?tab=worth"})
    assert r.headers["location"] == "/?tab=worth"
    assert "Dismissed." in client.get("/?tab=worth").text
    client.post(f"/cards/{did}/act", data={"verb": "done"})
    done_tab = client.get("/?tab=done").text
    assert "Chicago 2027" in done_tab and "Brooklyn Half" not in done_tab
    with session_scope() as s:
        assert s.get(Card, fid).status == "acted" and s.get(Card, fid).action_taken == "dismiss"
        assert "[dismissed]: Brooklyn Half" in leader.subjects_context(s)
        subject, html = emails.weekly(s, send=False)
        assert "Chicago 2027" in html and "Brooklyn Half" not in html  # not in "Done this week"
        _wipe(s)


def test_desk_buttons_in_place():
    """The Desk's script gets JSON instead of a reload; More like this asks why in a box."""
    from app.cos import leader

    init_db()
    client = TestClient(app, follow_redirects=False)
    fetch = {"X-Requested-With": "fetch"}
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        uid, did, fid = u.id, d.id, f.id
    worth = client.get("/?tab=worth").text
    assert "Good. More like this" in worth and 'id="why"' in worth and 'data-n="worth"' in worth
    assert "Good. More like this" in client.get("/").text  # in the ⋯ menu on full cards too

    r = client.post(f"/cards/{did}/act", data={"verb": "done"}, headers=fetch)
    j = r.json()
    assert r.status_code == 200 and j["message"] == "Done." and j["undo"] and not j["ask"]
    assert j["counts"] == {"open": 1, "worth": 1, "snoozed": 0}
    j = client.post(f"/cards/{did}/act", data={"verb": "undo"}, headers=fetch).json()
    assert not j["undo"] and j["counts"]["open"] == 2

    j = client.post(f"/cards/{fid}/act", data={"verb": "good"}, headers=fetch).json()
    assert j["ask"] and j["reasons"] == cards.LIKE_REASONS and j["message"] == "Noted. More like this."
    assert j["title"].startswith("Brooklyn Half") and j["counts"]["worth"] == 0
    assert client.post(f"/cards/{fid}/reason", data={"reason": "This topic"}).json()["message"].startswith("Thanks")
    j = client.post(f"/cards/{uid}/act", data={"verb": "mute"}, headers=fetch).json()
    assert j["ask"] and j["reasons"] == ["Already have them", "Not my thing"]  # the leader's guesses for that card
    with session_scope() as s:
        assert "More like this: Brooklyn Half 2027: the drawing is Jan 13 [nyrr.org] (This topic)" in cards.rules_text(s)
        assert "[liked]: Brooklyn Half" in leader.subjects_context(s)
    assert "Brooklyn Half" in client.get("/?tab=done").text  # it counts as done

    # without the script: the same "why" page an email opens, with the More like this chips
    client.post(f"/cards/{fid}/act", data={"verb": "undo"})
    r = client.post(f"/cards/{fid}/act", data={"verb": "good", "back": "/?tab=worth"})
    page = client.get(r.headers["location"]).text
    assert "Noted. More like this." in page and "This source" in page
    with session_scope() as s:
        _wipe(s)


def test_email_button_page_needs_a_post():
    init_db()
    client = TestClient(app)
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        did = d.id
    token = links.make_token(did, "done")
    page = client.get(f"/a/{token}")
    assert page.status_code == 200 and "document.getElementById(\"act\").submit()" in page.text
    with session_scope() as s:
        assert s.get(Card, did).status == "open"  # a mail scanner's GET changes nothing
    done = client.post(f"/a/{token}")
    assert "Done." in done.text and "Undo" in done.text
    with session_scope() as s:
        assert s.get(Card, did).status == "acted"
    undone = client.post(f"/a/{token}/undo")
    assert "back on your desk" in undone.text
    assert "doesn" in client.get("/a/not-a-token").text
    with session_scope() as s:
        _wipe(s)


def test_emails_render_and_send(monkeypatch):
    init_db()
    sent = []
    monkeypatch.setattr(emailer, "send", lambda to, subject, html, text="", scheduled_at="", **kw: sent.append((subject, html, kw)) or "id")
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        assert emails.deliver_urgent(s) == 1 and u.sent_at is not None
        subject, html, kw = sent[-1]
        assert subject.startswith("Inciardi's holiday shop") and "/a/" in html and kw["reply_to"].startswith("ask@")
        assert emails.deliver_urgent(s) == 0
        nl = emails.daily(s)
        assert nl.subject.startswith("Our daily 1:1 · ") and d.sent_at is not None and "Chicago 2027" in sent[-1][1]
        assert "/a/" in sent[-1][1] and "questions for you" not in sent[-1][1]  # questions come in the morning
        settings_store.set(s, "strava_summary", "Training from Strava:\n- This week so far (Mon Nov 30-Thu Dec 3): 6.8 mi over 2 runs.\n"
                                                "- Last week (Mon Nov 23-Sun Nov 29): 8.7 mi over 2 runs.\n- The 4 weeks before that averaged 13.1 mi/week.")
        cards.apply_action(s, d, "done")
        from app.cos import questions

        questions.ensure_round(s)  # the morning's round, still waiting: the weekly 1:1 shows it too
        weekly = emails.weekly(s)
        html = sent[-1][1]
        assert weekly.subject == "Our weekly 1:1" and "Done this week" in html and "Chicago 2027" in html
        assert "6.8 mi over 2 runs" in html and "/qa/" in html and "worth knowing" in html
        settings_store.set(s, "strava_summary", "")
        _wipe(s)


def test_daily_one_on_one(monkeypatch):
    init_db()
    sent, prompts = [], []
    monkeypatch.setattr(emailer, "send", lambda to, subject, html, text="", scheduled_at="", **kw: sent.append((subject, html)) or "id")
    real = llm.generate

    def spy(**kw):
        if kw.get("purpose") == "cos_questions":
            prompts.append(kw["user"])
        return real(**kw)

    monkeypatch.setattr(llm, "generate", spy)
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        cards.apply_action(s, f, "snooze", "2d")  # a reminder (a datetime) among the race dates (dates)
        nl = emails.daily(s)
        subject, html = sent[-1]
        assert subject.startswith("Our daily 1:1 · ") and nl.kind == "cos_daily"
        assert "Decisions" in html and "Chicago 2027" in html and d.sent_at is not None
        assert "Tomorrow and next" in html and "Reminder: Brooklyn Half 2027" in html
        assert not prompts and "questions for you" not in html  # the questions come with the morning scan
        again_subject, again = emails.daily(s, send=False)
        assert "Still open" not in again and "Chicago 2027" in again  # already emailed: a one-line row now
        _wipe(s)


def test_morning_scan(monkeypatch):
    init_db()
    sent, prompts = [], []
    monkeypatch.setattr(emailer, "send", lambda to, subject, html, text="", scheduled_at="", **kw: sent.append((subject, html)) or "id")
    real = llm.generate

    def spy(**kw):
        if kw.get("purpose") == "cos_questions":
            prompts.append(kw["user"])
        return real(**kw)

    monkeypatch.setattr(llm, "generate", spy)
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        nl = emails.morning(s)
        subject, html = sent[-1]
        assert subject.startswith("Good morning: 1 decision, ") and subject.endswith(" questions, 1 thing worth knowing")
        assert nl.kind == "cos_morning"
        assert "Chicago 2027" in html and "Brooklyn Half 2027" in html and "nyrr.org" in html
        assert html.count("Dismiss") == 1 and "/a/" in html
        assert d.sent_at is not None and f.sent_at is not None
        assert len(prompts) == 1 and "kick-off" in prompts[-1]  # the first round ever gets to know you
        assert "questions for you" in html and "1 of " in html and "Yes, spring" in html
        assert html.index("Decisions") < html.index("questions for you") < html.index("Worth knowing")
        assert emails.morning(s) is None  # nothing new since: no email
        assert len(prompts) == 1  # the round is written once a day
        _wipe(s)


def test_weekly_answers():
    init_db()
    client = TestClient(app)
    with session_scope() as s:
        _wipe(s)
        cards.propose(s, key="races:chicago-2027:lottery", title="Chicago lottery", kind="decision", area="races")
    no = emails._Answer(label="No", effect="mute", instruction="Not entered in the Chicago 2027 lottery", area="races",
                        mute_prefix="races:chicago-2027")
    url = emails.answer_url("Are you entered in the Chicago 2027 lottery?", no)
    token = url.rsplit("/q/", 1)[1]
    assert "submit()" in client.get(f"/q/{token}").text
    assert "Noted" in client.post(f"/q/{token}").text
    with session_scope() as s:
        assert s.scalar(select(Subject).where(Subject.key == "races:chicago-2027:lottery")).state == "muted"
        assert s.scalar(select(Instruction).where(Instruction.text.like("Not entered%"))) is not None
    link = emails._Answer(label="Add a trip", effect="link", link="/trips")
    r = client.post("/q/" + emails.answer_url("Anything coming up?", link).rsplit("/q/", 1)[1], follow_redirects=False)
    assert r.headers["location"] == "/trips"
    with session_scope() as s:
        _wipe(s)


def test_reply_becomes_actions(monkeypatch):
    init_db()
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        did = d.id

        def fake_generate(**kw):
            assert "Their reply" in kw["user"] and f"[{did}]" in kw["user"]
            return SimpleNamespace(parsed=replies._Reading(
                actions=[replies._Act(card_id=did, verb="snooze", arg="2026-12-28")],
                instruction="Skip pop-ups outside Boston", area="inciardi"))

        monkeypatch.setattr(llm, "generate", fake_generate)
        row = SimpleNamespace(subject="Re: whatever", status="new", error="", items_created=0)
        replies.handle(s, row, "Remind me after Christmas, and skip pop-ups outside Boston.\n\nOn Tue, Board wrote:\n> old")
        assert s.get(Subject, d.subject_id).state == "snoozed"
        assert s.scalar(select(Instruction).where(Instruction.text == "Skip pop-ups outside Boston")) is not None
        assert row.status == "processed"
        _wipe(s)


def test_instructions_page():
    init_db()
    client = TestClient(app)
    with session_scope() as s:
        _wipe(s)
    client.post("/instructions", data={"text": "Only flag hotel deals in places I'm going", "area": "travel"})
    page = client.get("/instructions")
    assert "Only flag hotel deals" in page.text and "Travel" in page.text and "Yours" in page.text
    with session_scope() as s:
        rid = s.scalar(select(Instruction.id))
    client.post(f"/instructions/{rid}/toggle")
    with session_scope() as s:
        assert not s.get(Instruction, rid).active
    client.post(f"/instructions/{rid}/delete")
    with session_scope() as s:
        assert s.get(Instruction, rid) is None
    for path in ["/profile", "/strava", "/trips", "/settings", "/newsletters"]:
        assert client.get(path).status_code == 200, path


def test_no_amex_offer():
    """Don't have this offer: quiet for good, nothing learned, only on Amex Offer cards."""
    from app.cos import leader

    init_db()
    client = TestClient(app, follow_redirects=False)
    fetch = {"X-Requested-With": "fetch"}
    with session_scope() as s:
        _wipe(s)
        u, d, f = _seed(s)
        a = cards.propose(s, key="wallet:amex-offer-delta-250-back-dec-2026", kind="decision", area="wallet",
                          title="Amex Offer: Delta, spend $2,000, get $250 back", body="Ends Dec 31.",
                          actions=[{"verb": "done", "label": "Added to card"}])
        s.flush()
        aid = a.id
        assert cards.amex_offer_store(a, s.get(Subject, a.subject_id)) == "Delta"
        assert cards.amex_offer_store(d, s.get(Subject, d.subject_id)) is None
    token = links.make_token(aid, "nooffer")
    with session_scope() as s:
        subject, html = emails.daily(s, send=False)
        assert html.count(cards.NO_OFFER_LABEL.replace("'", "&#x27;")) == 1  # only on the Amex card
    desk = client.get("/").text
    assert desk.count("Don&#39;t have this offer") == 1 and "anything about Delta" in desk

    page = client.get(f"/a/{token}").text
    assert "Don&#39;t have this offer…" in page
    j = client.post(f"/cards/{aid}/act", data={"verb": "nooffer"}, headers=fetch).json()
    assert j["message"] == cards.NO_OFFER_MESSAGE and j["undo"] and not j["ask"]
    with session_scope() as s:
        c = s.get(Card, aid)
        assert c.action_taken == "nooffer" and s.get(Subject, c.subject_id).state == "muted"
        assert not list(s.scalars(select(Instruction)))  # nothing learned about Delta
        assert "Delta" not in cards.rules_text(s) and "[dismissed]: Amex" not in leader.subjects_context(s)
    assert "Not on your cards" in client.get("/?tab=muted").text  # listed under Not for you, with Undo
    j = client.post(f"/cards/{aid}/act", data={"verb": "undo"}, headers=fetch).json()
    with session_scope() as s:
        c = s.get(Card, aid)
        assert c.status == "open" and s.get(Subject, c.subject_id).state == "open"
        _wipe(s)
