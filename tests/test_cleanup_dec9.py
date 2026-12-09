"""Dec 9 clean-up: three dead things deleted with no replacement, and a reply format the API rejects is skipped."""

from types import SimpleNamespace

from sqlalchemy import select

from app import llm, seed, settings_store
from app.cos import leader
from app.db import session_scope
from app.models import Instruction, Source, Topic


def test_remove_dead_sources():
    with session_scope() as s:
        amtrak = Topic(slug="amtrak-downeaster-and-northeast-regional-fare-sales", name="Amtrak fare sales", active=False)
        existing = s.scalar(select(Topic).where(Topic.slug == "wirecutter"))
        wire = existing or Topic(slug="wirecutter", name="Wirecutter deals")
        s.add_all([amtrak, wire])
        s.flush()
        s.add_all([Source(topic_id=amtrak.id, kind="page_watch", name="Amtrak Downeaster deals", config={}),
                   Source(topic_id=wire.id, kind="websearch", name="Wirecutter deals search", config={}, active=False),
                   Source(topic_id=wire.id, kind="rss", name="test-keep me", config={}),
                   Instruction(text="Send me these emails daily.", active=False),
                   Instruction(text="test-keep this rule")])
        s.flush()
        out = seed._remove_dead_sources(s)
        assert out == ('removed the Amtrak fare sales topic, the Wirecutter deals search, '
                       'the "Send me these emails daily" rule')
        s.flush()
        assert s.scalar(select(Topic).where(Topic.slug == amtrak.slug)) is None
        assert s.scalar(select(Source).where(Source.name.in_(["Amtrak Downeaster deals", "Wirecutter deals search"]))) is None
        assert s.scalar(select(Source).where(Source.name == "test-keep me")) is not None
        assert [r.text for r in s.scalars(select(Instruction).where(Instruction.text.like("%daily%")))] == []
        assert s.scalar(select(Instruction).where(Instruction.text == "test-keep this rule")) is not None
        assert llm._schema_key(leader._Proposals) in settings_store.get(s, llm.PLAIN_JSON_SETTING)
        assert seed._remove_dead_sources(s) == "nothing to remove"
        for src in s.scalars(select(Source).where(Source.name == "test-keep me")):
            s.delete(src)
        if existing is None:  # other tests expect an empty database to seed
            s.delete(wire)
        for r in s.scalars(select(Instruction).where(Instruction.text == "test-keep this rule")):
            s.delete(r)
        settings_store.set(s, llm.PLAIN_JSON_SETTING, [])


def test_rejected_format_goes_straight_to_plain_json(monkeypatch):
    """The first "Schema is too complex" is remembered; the next call doesn't try structured outputs again."""
    calls = []

    class _Fmt(llm.Lenient):
        answer: str = ""

    usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                            server_tool_use=None)
    reply = SimpleNamespace(content=[SimpleNamespace(type="text", text='{"answer": "ok"}')], usage=usage,
                            stop_reason="end_turn")

    class _Api:
        def parse(self, **kw):
            calls.append("parse")
            raise RuntimeError("Error code: 400 - Schema is too complex.")

        def create(self, **kw):
            calls.append("create")
            return reply

    monkeypatch.setattr(llm.config, "LLM_FAKE", False)
    monkeypatch.setattr(llm, "client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=_Api())))
    with session_scope() as s:
        settings_store.set(s, llm.PLAIN_JSON_SETTING, [])
    for _ in range(2):
        r = llm.generate(purpose="test_fmt", role="fast", system="s", user="u", schema=_Fmt, critical=True)
        assert r.parsed.answer == "ok"
    assert calls == ["parse", "create", "create"]
    with session_scope() as s:
        assert settings_store.get(s, llm.PLAIN_JSON_SETTING) == [llm._schema_key(_Fmt)]
        settings_store.set(s, llm.PLAIN_JSON_SETTING, [])
