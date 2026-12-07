import io
import json
import zipfile

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import init_db, session_scope
from app.main import app
from app.models import Agent, Feedback, Newsletter, Post, Thread, Topic, TopicSuggestion


def test_old_board_archive_download():
    init_db()
    with session_scope() as s:
        topic = Topic(slug="archive-test", name="Archive test")
        s.add(topic)
        s.flush()
        agent = Agent(handle="arch_test", display_name="Archie Test", emoji="🦉", bio="Writes about <owls>.")
        s.add(agent)
        s.flush()
        thread = Thread(topic_id=topic.id, title="A thread about owls & larks")
        thread.posts.append(Post(agent_id=agent.id, body="Owls first. See https://example.com/owls"))
        thread.posts.append(Post(agent_id=None, body="I agree <b>strongly</b>"))
        s.add(thread)
        s.flush()
        s.add(Feedback(post_id=thread.posts[0].id, agent_id=agent.id, value=1, comment="good one"))
        s.add(TopicSuggestion(batch_key="b", name="Larks", slug="larks", token="arch-test-token"))
        s.add(Newsletter(kind="daily", edition_key="arch-test-daily", subject="Old evening column", html="<html>old</html>"))
        s.add(Newsletter(kind="cos_daily", edition_key="arch-test-cos", subject="Our daily 1:1", html="<html>new</html>"))
        s.flush()
        ids = thread.id, agent.id, topic.id

    r = TestClient(app).get("/settings/old-board-archive.zip")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert "old-board-archive-" in r.headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = z.namelist()
    assert {"README.txt", "index.html", "archive.json"} <= set(names)
    assert any(n.startswith("emails/") and "-daily-" in n for n in names) and not any("cos-daily" in n for n in names)
    index = z.read("index.html").decode()
    assert "A thread about owls &amp; larks" in index and "Archie Test" in index and "Your vote: +1 · good one" in index
    assert "&lt;b&gt;strongly&lt;/b&gt;" in index and "<b>strongly</b>" not in index  # post text is escaped
    assert '<a href="https://example.com/owls">' in index and "Old evening column" in index and "Our daily 1:1" not in index
    data = json.loads(z.read("archive.json"))
    assert any(t["title"] == "A thread about owls & larks" for t in data["threads"]) and data["posts"] and data["votes"]
    assert all(not e["kind"].startswith("cos_") for e in data["old_emails"]) and data["topic_ideas"]

    with session_scope() as s:
        s.delete(s.get(Thread, ids[0]))
        s.delete(s.get(Agent, ids[1]))
        s.flush()
        s.delete(s.get(Topic, ids[2]))
        for model, col, val in ((TopicSuggestion, TopicSuggestion.token, "arch-test-token"),
                                (Newsletter, Newsletter.edition_key, "arch-test-daily"), (Newsletter, Newsletter.edition_key, "arch-test-cos")):
            for row in s.scalars(select(model).where(col == val)):
                s.delete(row)
