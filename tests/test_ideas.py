from fastapi.testclient import TestClient
from sqlalchemy import select

from app import config, emailer
from app.cos import emails, github, ideas
from app.db import init_db, session_scope
from app.main import app
from app.models import AppIdea, IdeaShot, Newsletter


def _wipe(s):
    for r in s.scalars(select(IdeaShot)):
        s.delete(r)
    for r in s.scalars(select(AppIdea)):
        s.delete(r)
    for n in s.scalars(select(Newsletter).where(Newsletter.kind.like("cos_%"))):
        s.delete(n)


def test_ideas_alternate_and_signals():
    init_db()
    with session_scope() as s:
        _wipe(s)
        ideas.record_view(s, "trips")
        assert "Trips 1" in ideas.signals(s) and "Sources, last 14 days" in ideas.signals(s)
        first = ideas.for_email(s, newsletter_id=101)
        assert first.kind == "cut" and first.shown_in == 101
        second = ideas.for_email(s, newsletter_id=102)
        assert second.kind == "new" and second.id != first.id
        assert "<script" not in ideas._clean_mockup('<div class="dc" onclick="x()">hi<script>alert(1)</script></div>')
        _wipe(s)


def test_build_follow_ready_merge(monkeypatch):
    init_db()
    calls = []
    sent = []
    monkeypatch.setattr(config, "GITHUB_TOKEN", "t")
    monkeypatch.setattr(github, "create_issue", lambda title, body, labels: calls.append(("issue", title, body, labels)) or (42, "u"))
    monkeypatch.setattr(github, "find_pr", lambda n: {"number": 7, "html_url": "https://github.com/x/pull/7", "merged_at": None,
                                                     "head": {"sha": "abc123"}, "created_at": "2026-12-04T00:00:00Z",
                                                     "body": "Closes #42\n\nWhat changed:\n- Added a Have it button\n- Skips prints you have\n\nScreens: /"})
    monkeypatch.setattr(github, "runs_for", lambda sha: [
        {"path": ".github/workflows/tests.yml", "status": "completed", "conclusion": "success", "run_started_at": "1", "id": 1},
        {"path": ".github/workflows/shots.yml", "status": "completed", "conclusion": "success", "run_started_at": "1", "id": 2}])
    monkeypatch.setattr(github, "artifact_pngs", lambda run_id, name="shots": {"before-.png": b"\x89PNGb", "after-.png": b"\x89PNGa"})
    monkeypatch.setattr(github, "merge", lambda n: calls.append(("merge", n)))
    monkeypatch.setattr(github, "comment", lambda n, body: calls.append(("comment", n, body)))
    monkeypatch.setattr(emailer, "send", lambda to, subject, html, text="", scheduled_at="", **kw: sent.append((subject, html)) or "id")
    with session_scope() as s:
        _wipe(s)
        idea = AppIdea(kind="new", title="Add a Have it button to Inciardi cards", noticed="You open every Inciardi card.",
                       plan=["Add the button", "Skip prints you have", "List your prints"], touches_ui=True,
                       mockup_html='<div class="dc"><span class="ttl">Mock</span></div>')
        s.add(idea)
        s.flush()
        msg = ideas.start_build(s, idea, plan=["Add the button", "Skip prints you have"], notes="Mark prints from the Desk too")
        assert msg.startswith("Building") and idea.status == "building" and idea.issue_number == 42
        body = calls[0][2]
        assert body.startswith("@claude") and "Skip prints you have" in body and "List your prints" not in body
        assert "Mark prints from the Desk too" in body and "Screens:" in body and calls[0][3] == ["app-idea"]

        assert ideas.sync(s) == 1
        assert idea.status == "ready" and idea.tests == "passing" and "Added a Have it button" in idea.summary
        assert len(list(s.scalars(select(IdeaShot).where(IdeaShot.idea_id == idea.id)))) == 2
        subject, html = sent[-1]
        assert subject.startswith("Ready: Add a Have it button") and "/shot/" in html and "Merge" in html
        assert "Your note: Mark prints from the Desk too" in html
        assert ideas.sync(s) == 0  # same commit: no second email

        assert ideas.request_changes(s, idea, "Put it second").startswith("Sent")
        assert calls[-1] == ("comment", 7, "@claude Put it second") and idea.status == "building"
        assert ideas.merge(s, idea).startswith("Merged") and ("merge", 7) in calls
        _wipe(s)


def test_idea_pages(monkeypatch):
    init_db()
    client = TestClient(app)
    monkeypatch.setattr(config, "GITHUB_TOKEN", "")
    with session_scope() as s:
        _wipe(s)
        idea = AppIdea(kind="cut", title="Stop the NYC running community search", noticed="9 items, none became a card.",
                       plan=["Remove that search", "Keep the NYRR search"], effect="Saves about $0.04 a day.",
                       touches_ui=True, mockup_html='<div class="dc"><span class="ttl">Mock</span></div>')
        s.add(idea)
        s.flush()
        iid = idea.id
        shot = IdeaShot(idea_id=iid, stage="after", path="/", png=b"\x89PNGx")
        s.add(shot)
        s.flush()
        sid = shot.id
        html = emails.idea_html(idea)
        assert "App idea · Cut" in html and "What I noticed" in html and "/i/" in html and "See the mockup" in html

    page = client.get(f"/i/{ideas.token(iid, 'build')}")
    assert "submit()" in page.text
    with session_scope() as s:
        assert s.get(AppIdea, iid).status == "suggested"  # a GET never acts
    done = client.post(f"/i/{ideas.token(iid, 'build')}")
    assert "GitHub isn" in done.text  # not connected: saved, nothing built

    edit = client.get(f"/i/{ideas.token(iid, 'edit')}/edit")
    assert "Remove that search" in edit.text and "uncheck or edit" in edit.text
    client.post(f"/i/{ideas.token(iid, 'edit')}/edit", data={"keep": ["1"], "step_0": "Remove that search", "step_1": "Keep it all",
                                                             "notes": "Also pause the topic"})
    with session_scope() as s:
        idea = s.get(AppIdea, iid)
        assert idea.plan == ["Keep it all"] and idea.notes == "Also pause the topic"

    mock = client.get(f"/i/{ideas.token(iid, 'view')}/mockup")
    assert "sandbox" in mock.text and "srcdoc" in mock.text
    png = client.get(f"/i/{ideas.token(iid, 'view')}/shot/{sid}.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    assert client.get(f"/i/{ideas.token(iid, 'build')}/shot/{sid}.png").status_code == 404  # wrong kind of link

    changes = client.get("/changes")
    assert changes.status_code == 200 and "Stop the NYC running community search" in changes.text and "isn't connected" in changes.text
    client.post(f"/changes/{iid}/decline")
    with session_scope() as s:
        assert s.get(AppIdea, iid).status == "declined"
        _wipe(s)


def test_archived_by_default(monkeypatch):
    from app import settings_store
    from app.cos import cards

    init_db()
    sent = []
    monkeypatch.setattr(emailer, "send", lambda to, subject, html, text="", scheduled_at="", **kw: sent.append(html) or "id")
    client = TestClient(app)
    with session_scope() as s:
        _wipe(s)
        assert settings_store.get(s, "app_ideas") is False
        cards.propose(s, key="test-archive:x", title="A decision", kind="decision", area="races")
        subject, html = emails.evening(s, send=False)
        assert "App idea" not in html
        assert not list(s.scalars(select(AppIdea)))  # nothing was written or offered
    assert "App changes" not in client.get("/").text  # hidden from the sidebar
    with session_scope() as s:
        settings_store.set(s, "app_ideas", True)
        subject, html = emails.evening(s, send=False)
        assert "App idea" in html
        settings_store.set(s, "app_ideas", False)
        from app.models import Card, Subject

        for c in s.scalars(select(Card)):
            s.delete(c)
        for subj in s.scalars(select(Subject)):
            s.delete(subj)
        _wipe(s)
