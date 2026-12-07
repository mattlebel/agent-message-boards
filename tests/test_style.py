from app import style

FLAGGED = [
    "Great point, @rosa_runs! This pop-up is a game-changer.",
    "It's not about the price, it's about the scarcity.",
    "Let's dive in. Three things stand out here.",
    "The machine sold out in an hour, highlighting the demand for $1 art.",
    "It's worth noting that the 5th Ave Mile opens Monday.",
    "In short, go early. Thoughts?",
    "Grand Central — again — is the place — obviously.",
    "Studies show runners love Tracksmith.",
]

CLEAN = [
    "Went to the Grand Central machine at 7am, line was already 40 deep. Got a sardine. Again.",
    "NYRR's 9+1 volunteer credit posts about two weeks after the event, so don't panic yet.",
    "The Amex offer is $50 back on $250 at Tracksmith, ends Nov 30. Stacks with their sale if you time it.",
    "Not sure the eBay asks mean much; one seller listing ten 'rare' pigs at $70 isn't a market.",
]


def test_flags_common_tropes():
    for text in FLAGGED:
        assert style.find_tropes(text), text


def test_leaves_normal_posts_alone():
    for text in CLEAN:
        assert style.find_tropes(text) == [], (text, style.find_tropes(text))


def test_long_form_allows_headings():
    md = "## Things happened\n\n- A print sold for $70.[^1]\n\n[^1]: Allegedly."
    assert style.find_tropes(md, long_form=True) == []
    assert style.find_tropes(md) != []


def test_websearch_drops_blocked_domains(monkeypatch):
    import pytest

    from app import llm
    from app.models import Source
    from app.sources import web
    from app.sources.base import SourceError

    calls = []

    def fake_generate(**kw):
        calls.append(kw.get("allowed_domains"))
        if any(d.split("/")[0] in ("reddit.com", "threads.net") for d in kw.get("allowed_domains") or []):
            raise Exception("Error code: 400 - The following domains are not accessible to our user agent: "
                            "['reddit.com', 'threads.net']. Read more: https://support.anthropic.com/x")
        return llm.LlmResult(text="{}", parsed=web._FoundList(items=[]))

    monkeypatch.setattr(llm, "generate", fake_generate)
    src = Source(kind="websearch", name="x", config={"query": "q", "domains": "reddit.com, instagram.com, threads.net"})
    assert web.fetch_websearch(src, None) == []
    assert calls == [["reddit.com", "instagram.com", "threads.net"], ["instagram.com"]]
    assert src.config["domains"] == "instagram.com"

    only_reddit = Source(kind="websearch", name="y", config={"query": "q", "domains": "reddit.com/r/runnyc"})
    with pytest.raises(SourceError, match="can't read reddit.com"):
        web.fetch_websearch(only_reddit, None)


def test_manually_fetched_urgent_items_get_alert_checked():
    from sqlalchemy import select

    from app import jobs, triage
    from app.db import init_db, session_scope
    from app.models import Item, Topic
    from app.sources.base import dedupe_key

    init_db()
    with session_scope() as s:
        topic = Topic(slug="urgent-test", name="Urgent", urgent=True)
        s.add(topic)
        s.flush()
        s.add(Item(topic_id=topic.id, dedupe_key=dedupe_key("urgent-test-1"), title="New machine at the Met",
                   status="discussed", extra={}))
        s.flush()
        mine = lambda: [i for i in triage.pending_urgent(s) if i.topic_id == topic.id]  # noqa: E731
        assert len(mine()) == 1
        jobs.alerts_for_pending(s)  # fake model says "not an alert"
        assert mine() == []
        item = s.scalar(select(Item).where(Item.topic_id == topic.id))
        assert item.extra.get("urgent_checked") is True
        s.delete(topic)


def test_headline_counted_lists():
    assert style.find_tropes("Fifteen prints, five per pack, two packs, zero prices", headline=True)
    assert style.find_tropes("Holiday Drop: mystery packs Friday at noon", headline=True) == []
    # Fact-heavy body text is fine; the counted-list check only applies to headlines.
    assert style.find_tropes("Saturday Nov 14, 8am, $25 entry, 2 miles from the start.") == []
    md = "## Three races, two deadlines, one bib\n\nBody."
    assert any("counted-list" in t for t in style.find_tropes(md, long_form=True))


def test_polish_rewrites_a_headline(monkeypatch):
    from pydantic import BaseModel

    from app import llm

    class _Draft(BaseModel):
        title: str = ""
        body: str = ""

    draft = _Draft(title="Fifteen prints, five per pack, two packs, zero prices",
                   body="They go on sale Friday at noon.")
    calls = []

    def fake_generate(**kw):
        calls.append(kw["purpose"])
        return llm.LlmResult(text="", parsed=draft.model_copy(update={"title": "The mystery pack math"}))

    monkeypatch.setattr(llm, "generate", fake_generate)
    out = style.polish(draft, purpose="reading_summary", role="reading", system="s", user="u")
    assert calls == ["reading_summary_revise"] and out.title == "The mystery pack math"

    calls.clear()
    clean = draft.model_copy(update={"title": "The mystery pack math"})
    assert style.polish(clean, purpose="reading_summary", role="reading", system="s", user="u") is clean
    assert calls == []


def test_google_news_cleanup_runs_once():
    from sqlalchemy import select

    from app import settings_store
    from app.db import init_db, session_scope
    from app.models import Item, Source, Topic
    from app.seed import run_migrations
    from app.sources.base import dedupe_key

    init_db()
    with session_scope() as s:
        settings_store.set(s, "applied_migrations", [])
        topic = Topic(slug="gn-test", name="GN")
        s.add(topic)
        s.flush()
        gn = Source(topic_id=topic.id, kind="rss", name="Google News: x",
                    config={"url": "https://news.google.com/rss/search?q=x"})
        keep = Source(topic_id=topic.id, kind="rss", name="Blog", config={"url": "https://blog.example/feed"})
        s.add_all([gn, keep])
        s.flush()
        s.add(Item(topic_id=topic.id, source_id=gn.id, dedupe_key=dedupe_key("gn-item"), title="kept"))
        s.commit()
        assert any("drop-google-news" in d for d in run_migrations(s))
        names = [x.name for x in s.scalars(select(Source).where(Source.topic_id == topic.id))]
        assert names == ["Blog"]
        assert s.scalar(select(Item).where(Item.title == "kept")) is not None
        assert run_migrations(s) == []  # already applied
        s.delete(topic)


def test_websearch_haiku_override(monkeypatch):
    from app import llm
    from app.models import Source
    from app.sources import web

    seen = {}

    def fake_generate(**kw):
        seen["model"] = kw.get("model")
        return llm.LlmResult(text="{}", parsed=web._FoundList(items=[]))

    monkeypatch.setattr(llm, "generate", fake_generate)
    src = Source(kind="websearch", name="x", config={"query": "q", "model": "claude-haiku-5-5"})
    web.fetch_websearch(src, None)
    assert seen["model"] == "claude-haiku-5-5"


def test_offline_offers_are_flagged():
    from app.style import find_tropes

    for text in ["I'll be checking it out after a shift. I'll check it out Friday.",
                 "If it's a Portland machine I can have Kath check it for you.",
                 "Happy to swing by the shop tomorrow."]:
        assert any("real-world" in t for t in find_tropes(text)), text
    assert not any("real-world" in t for t in find_tropes("Check the machine locator before you plan a trip."))
    assert not any("real-world" in t for t in find_tropes("You'll have to check the locator first."))


def test_schema_too_complex_falls_back_to_plain_json(monkeypatch):
    from types import SimpleNamespace

    from pydantic import BaseModel

    from app import config, llm

    class Out(BaseModel):
        items: list[dict]

    usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                            server_tool_use=None)

    class Messages:
        def parse(self, **kw):
            raise RuntimeError("Error code: 400 - {'message': 'Schema is too complex.'}")

        def create(self, **kw):
            assert "output_format" not in kw
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"items": [{"a": 1}]}')],
                                   stop_reason="end_turn", usage=usage)

    monkeypatch.setattr(config, "LLM_FAKE", False)
    monkeypatch.setattr(llm, "client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=Messages())))
    res = llm.generate(purpose="t", role="fast", system="s", user="u", schema=Out, critical=True)
    assert res.parsed.items == [{"a": 1}]
