from app import emailer, images
from app.db import init_db, session_scope
from app.models import Item, Topic
from app.sources.base import dedupe_key
from app.triage import AlertDecision


def test_image_extraction():
    page = '<html><head><meta property="og:image" content="/img/drop.jpg"></head><body></body></html>'
    assert images.from_html(page, "https://inciardiprints.com/news") == "https://inciardiprints.com/img/drop.jpg"
    entry = {"media_content": [{"url": "https://scontent.cdninstagram.com/p.jpg", "type": "image/jpeg"}]}
    assert images.from_feed_entry(entry) == "https://scontent.cdninstagram.com/p.jpg"
    entry = {"summary": '<p>New machine!</p><img src="https://rss.app/img/x.jpg">'}
    assert images.from_feed_entry(entry) == "https://rss.app/img/x.jpg"
    assert images.from_feed_entry({"summary": '<img src="http://insecure.example/x.jpg">'}) == ""


def test_urgent_email_leads_with_picture(monkeypatch):
    from app.cos import leader

    init_db()
    sent = []
    monkeypatch.setattr(emailer, "send", lambda to, subject, html, text="", scheduled_at="", **kw: sent.append(html) or "id")
    with session_scope() as s:
        topic = Topic(slug="img-alert", name="Inciardi")
        s.add(topic)
        s.flush()
        item = Item(topic_id=topic.id, dedupe_key=dedupe_key("img-alert-1"), title="Holiday Drop",
                    url="", extra={"image": "https://scontent.cdninstagram.com/drop.jpg"})
        s.add(item)
        s.flush()
        card = leader.urgent_from_alert(s, item, AlertDecision(id=item.id, is_alert=True, headline="Holiday Drop"))
        assert card is not None and card.kind == "urgent"
        s.delete(topic)
    assert "<img" in sent[0] and "drop.jpg" in sent[0]


def test_topic_edit_has_no_thread_threshold():
    from fastapi.testclient import TestClient

    from app.main import app

    init_db()
    client = TestClient(app)
    with session_scope() as s:
        topic = Topic(slug="edit-test", name="Edit test")
        s.add(topic)
        s.flush()
        topic_id = topic.id
    r = client.post(f"/topics/{topic_id}", data={"name": "Renamed", "description": "Look for drops.", "priority": "4",
                                                 "urgent": "true", "urgent_criteria": "New machines", "active": "true"},
                    follow_redirects=False)
    assert r.status_code == 303
    page = client.get(f"/topics/{topic_id}").text
    assert "Thread threshold" not in page and "Agents who care" not in page
    assert "What should your Chief of Staff look for?" in page and "What counts as urgent" in page
    with session_scope() as s:
        t = s.get(Topic, topic_id)
        assert (t.name, t.priority, t.urgent, t.urgent_criteria) == ("Renamed", 4, True, "New machines")
        s.delete(t)
