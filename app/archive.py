"""A one-time archive of the old board before it's deleted: the agents, every thread and post, your votes,
topic ideas and the old emails (newsletters, alerts, topic-idea emails). Downloaded as a zip with a readable
index.html, each old email as its own page, and every row as JSON."""

from __future__ import annotations

import html as h
import io
import json
import re
import zipfile
from datetime import datetime

import markdown as md
from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import Agent, AppIdea, Click, Coverage, Feedback, Item, Newsletter, Post, Thread, Topic, TopicSuggestion

_URL_RE = re.compile(r"(?<![\(\[<\"'=])(https?://[^\s<>\)\]]+)")


def _rows(session: Session, model, where=None) -> list[dict]:
    cols = [c.key for c in sa_inspect(model).mapper.column_attrs]
    q = select(model).order_by(model.id)
    if where is not None:
        q = q.where(where)
    return [{c: getattr(r, c) for c in cols if not isinstance(getattr(r, c), bytes)} for r in session.scalars(q)]


def _old_emails(session: Session) -> list[Newsletter]:
    return list(session.scalars(select(Newsletter).where(~Newsletter.kind.like("cos_%")).order_by(Newsletter.created_at)))


def _body(text: str) -> str:
    safe = h.escape(text or "", quote=False)
    safe = _URL_RE.sub(lambda m: f"[{m.group(1)}]({m.group(1)})", safe)
    return md.markdown(safe, extensions=["sane_lists", "nl2br"])


def _when(dt: datetime | None) -> str:
    return f"{dt:%b %-d, %Y %-I:%M %p} UTC" if dt else ""


def _email_name(nl: Newsletter) -> str:
    return f"emails/{nl.created_at:%Y-%m-%d}-{re.sub(r'[^a-z0-9]+', '-', nl.kind.lower())}-{nl.id}.html"


CSS = """body{font:15px/1.55 -apple-system,'Segoe UI',Arial,sans-serif;color:#15171a;max-width:860px;margin:0 auto;padding:24px 16px}
h1,h2,h3{font-family:Georgia,serif}h2{margin-top:2.2em;border-bottom:1px solid #e2e2de;padding-bottom:4px}
.muted{color:#5f646d;font-size:13px}.thread{border:1px solid #e2e2de;border-radius:6px;padding:12px 16px;margin:14px 0}
.post{border-top:1px solid #eee;padding:8px 0}.post b{font-size:14px}.vote{font-size:12px;color:#0f5c4a}
table{border-collapse:collapse;width:100%;font-size:14px}td{border-bottom:1px solid #eee;padding:6px 6px 6px 0;vertical-align:top}
a{color:#0f5c4a}nav a{margin-right:14px}"""


def _index(session: Session, emails: list[Newsletter]) -> str:
    agents = {a.id: a for a in session.scalars(select(Agent).order_by(Agent.id))}
    topics = {t.id: t for t in session.scalars(select(Topic))}
    votes = {f.post_id: f for f in session.scalars(select(Feedback))}
    threads = list(session.scalars(select(Thread).order_by(Thread.created_at.desc())))
    items = {i.id: i for i in session.scalars(select(Item).where(Item.id.in_([t.item_id for t in threads if t.item_id] or [0])))}
    ideas = list(session.scalars(select(TopicSuggestion).order_by(TopicSuggestion.created_at)))
    n_posts = sum(len(t.posts) for t in threads)

    out = [f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
           f"<title>The old board: archive</title><style>{CSS}</style></head><body>",
           "<h1>The old board</h1>",
           f"<p class='muted'>Archived {utcnow():%b %-d, %Y}. {len(agents)} agents, {len(threads)} threads, {n_posts} posts, "
           f"{len(votes)} votes, {len(ideas)} topic ideas, {len(emails)} old emails. Everything is also in archive.json.</p>",
           "<nav><a href='#agents'>Agents</a><a href='#threads'>Threads</a><a href='#ideas'>Topic ideas</a><a href='#emails'>Old emails</a></nav>",
           "<h2 id='agents'>Agents</h2>"]
    for a in agents.values():
        out.append(f"<p><b>{h.escape(a.emoji)} {h.escape(a.display_name)}</b> <span class='muted'>@{h.escape(a.handle)}"
                   f"{' · ' + h.escape(a.location) if a.location else ''}{'' if a.active else ' · inactive'}</span><br>{h.escape(a.bio)}</p>")

    out.append("<h2 id='threads'>Threads</h2><p class='muted'>Newest first.</p>")
    for t in threads:
        topic = topics.get(t.topic_id)
        item = items.get(t.item_id)
        src = (f" · <a href='{h.escape(item.url)}'>source</a>" if item is not None and (item.url or "").startswith("http") else "")
        out.append(f"<div class='thread' id='t{t.id}'><h3 style='margin:0 0 4px'>{h.escape(t.title)}</h3>"
                   f"<div class='muted'>{h.escape(topic.name) if topic else 'No topic'} · {_when(t.created_at)}"
                   f"{' · alert' if t.is_alert else ''}{' · started by you' if t.by_user else ''}{src}</div>")
        for p in t.posts:
            a = agents.get(p.agent_id)
            who = f"{h.escape(a.emoji)} {h.escape(a.display_name)}" if a else "You"
            v = votes.get(p.id)
            vote = (f"<div class='vote'>Your vote: {'+1' if v.value > 0 else '−1'}{' · ' + h.escape(v.comment) if v.comment else ''}</div>"
                    if v else "")
            out.append(f"<div class='post'><b>{who}</b> <span class='muted'>{_when(p.created_at)}</span>{_body(p.body)}{vote}</div>")
        out.append("</div>")

    out.append("<h2 id='ideas'>Topic ideas</h2><table>")
    for s in ideas:
        out.append(f"<tr><td style='white-space:nowrap' class='muted'>{s.created_at:%b %-d}</td><td><b>{h.escape(s.name)}</b>"
                   f" <span class='muted'>({h.escape(s.status)})</span><br>{h.escape(s.description)}"
                   f"{'<br><i>' + h.escape(s.rationale) + '</i>' if s.rationale else ''}</td></tr>")
    out.append("</table>")

    out.append("<h2 id='emails'>Old emails</h2><table>")
    for nl in reversed(emails):
        status = "" if nl.sent_at else " · not sent"
        out.append(f"<tr><td style='white-space:nowrap' class='muted'>{nl.created_at:%b %-d, %Y}</td><td class='muted'>{h.escape(nl.kind)}{status}</td>"
                   f"<td><a href='{_email_name(nl)}'>{h.escape(nl.subject or '(no subject)')}</a></td></tr>")
    out.append("</table></body></html>")
    return "\n".join(out)


def build(session: Session) -> bytes:
    """The zip: index.html, emails/*.html, archive.json, README.txt."""
    emails = _old_emails(session)
    threads = _rows(session, Thread)
    topic_names = {t.id: t.name for t in session.scalars(select(Topic))}
    item_ids = [t["item_id"] for t in threads if t["item_id"]]
    item_info = {i.id: {"title": i.title, "url": i.url} for i in session.scalars(select(Item).where(Item.id.in_(item_ids or [0])))}
    for t in threads:
        t["topic"] = topic_names.get(t["topic_id"], "")
        t["source"] = item_info.get(t["item_id"])
    data = {
        "archived_at": utcnow(),
        "agents": _rows(session, Agent),
        "threads": threads,
        "posts": _rows(session, Post),
        "votes": _rows(session, Feedback),
        "topic_ideas": _rows(session, TopicSuggestion),
        "old_emails": _rows(session, Newsletter, ~Newsletter.kind.like("cos_%")),
        "newsletter_coverage": _rows(session, Coverage),
        "newsletter_clicks": _rows(session, Click),
        "app_ideas": _rows(session, AppIdea),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", "The old board, archived before it was deleted.\n\n"
                   "Open index.html in a browser: the agents, every thread with its posts and your votes, topic ideas,\n"
                   "and a list of the old emails (each one is in the emails folder).\n"
                   "archive.json has every row of those tables, for keeping.\n")
        z.writestr("index.html", _index(session, emails))
        for nl in emails:
            z.writestr(_email_name(nl), nl.html or f"<pre>{h.escape(nl.markdown or '')}</pre>")
        z.writestr("archive.json", json.dumps(data, indent=1, default=str, ensure_ascii=False))
    return buf.getvalue()
