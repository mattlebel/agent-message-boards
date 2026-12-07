"""Reading page: save links, summarize, and each one becomes a Worth knowing card."""

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import reading
from app.db import init_db, session_scope
from app.main import app
from app.models import Card, ReadingItem, Subject
from app.sources.base import SourceError


def test_parse_links_keeps_public_urls_only():
    text = "read https://example.com/a and http://localhost:8000/x, http://10.0.0.5/y https://example.com/a"
    assert reading.parse_links(text) == ["https://example.com/a"]


def test_save_summarize_and_card(monkeypatch):
    init_db()
    article = "The 2027 NYC Marathon lottery opens in January. " * 40
    monkeypatch.setattr(reading, "_fetch", lambda url: ("Lottery dates announced", article))

    client = TestClient(app)
    page = client.get("/reading").text.split('<main class="content">', 1)[1]
    assert "Worth knowing card" in page and "agent" not in page.lower() and "newsletter" not in page.lower()
    assert "discuss" not in page
    r = client.post("/reading", data={"links": "https://example.com/nyc-lottery"}, follow_redirects=False)
    assert r.status_code == 303

    # A blocked site falls back to Claude's web fetch.
    def blocked(url):
        raise SourceError("HTTP 403")
    monkeypatch.setattr(reading, "_fetch", blocked)
    client.post("/reading", data={"links": "https://example.com/paywalled"}, follow_redirects=False)

    with session_scope() as s:
        rows = list(s.scalars(select(ReadingItem).order_by(ReadingItem.id)))
        assert [x.status for x in rows] == ["ready", "ready"], [x.error for x in rows]
        first = rows[0]
        assert first.title == "Lottery dates announced" and first.thread_id is None
        subj = s.scalar(select(Subject).where(Subject.key == f"reading:{first.id}"))
        card = s.get(Card, subj.last_card_id)
        assert card.kind == "fyi" and card.title == "Lottery dates announced"

        # Leave the shared test database as we found it.
        for model in (Card, Subject, ReadingItem):
            for obj in s.scalars(select(model)):
                s.delete(obj)
