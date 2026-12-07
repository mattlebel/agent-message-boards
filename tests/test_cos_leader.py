from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import select

from app import llm, races, settings_store, trips
from app.cos import cards, leader
from app.db import init_db, session_scope, utcnow
from app.models import Card, Item, Race, RaceDate, Subject, Topic, Trip, TripItem
from app.sources.base import dedupe_key
from app.triage import AlertDecision


def _wipe_cos(s):
    for c in s.scalars(select(Card)):
        s.delete(c)
    for subj in s.scalars(select(Subject)):
        s.delete(subj)


def _topic(s):
    t = s.scalar(select(Topic).where(Topic.slug == "cos-test"))
    if t is None:
        t = Topic(slug="cos-test", name="COS test", description="test")
        s.add(t)
        s.flush()
    return t


def test_item_cards_check_and_dedupe(monkeypatch):
    init_db()
    with session_scope() as s:
        _wipe_cos(s)
        t = _topic(s)
        it = Item(topic_id=t.id, dedupe_key=dedupe_key(f"cos:{utcnow()}"), title="NYRR membership renewal deadline Dec 31",
                  body="Members must renew by Dec 31 to keep 9+1 credit.", url="https://example.com/nyrr",
                  status="scored", score=8.5)
        junk = Item(topic_id=t.id, dedupe_key=dedupe_key(f"cos2:{utcnow()}"), title="Old news", status="scored", score=8.0)
        s.add_all([it, junk])
        s.flush()
        calls = []

        def fake_generate(**kw):
            calls.append(kw["purpose"])
            if kw["purpose"] == "cos_leader":
                assert "Standing instructions" in kw["system"] and "NEW ITEMS" in kw["user"]
                return SimpleNamespace(parsed=leader._Proposals(cards=[
                    leader._Proposal(item_ids=[it.id], verdict="decision", area="races", subject="nyrr renewal 2026",
                                     title="Renew your NYRR membership by Dec 31", body="Keeps your 9+1 credit.",
                                     remind_on="2099-12-28", facts={"deadline": "2026-12-31"}, why="You're 9+1 for 2027."),
                    leader._Proposal(item_ids=[junk.id], verdict="fyi", area="other", subject="junk", title="Junk card"),
                ]))
            return SimpleNamespace(parsed=leader._Checks(checks=[leader._Check(index=1, ok=False, problem="not in material")]))

        monkeypatch.setattr(llm, "generate", fake_generate)
        made = leader.item_cards(s)
        assert [c.title for c in made] == ["Renew your NYRR membership by Dec 31"]  # the check dropped the junk card
        card = made[0]
        assert card.kind == "decision" and card.evidence == [it.id]
        assert any(a.get("arg") == "2099-12-28" for a in card.actions)
        assert "https://example.com/nyrr" in card.how["sources"] and card.how["checks"]
        assert calls == ["cos_leader", "cos_check"]
        assert leader.item_cards(s) == []  # items are marked seen; nothing runs again
        for x in (it, junk):
            s.delete(x)
        s.flush()
        s.delete(t)
        _wipe_cos(s)


def test_structured_cards():
    init_db()
    with session_scope() as s:
        _wipe_cos(s)
        today = races.today()
        race = Race(name="Test Marathon 2027", kind="major", research_notes="Lottery entry.")
        s.add(race)
        s.flush()
        s.add(RaceDate(race_id=race.id, kind="opens", label="Lottery opens", date=today, confirmed=True))
        trip = Trip(name="Chicago weekend", destination="Chicago", start_date=trips.today() + timedelta(days=5))
        s.add(trip)
        s.flush()
        s.add(TripItem(trip_id=trip.id, kind="hotel", title="The Langham", source="email"))
        s.flush()

        rc = leader.race_cards(s)
        assert len(rc) == 1 and rc[0].kind == "urgent" and "Lottery opens today" in rc[0].title
        assert leader.race_cards(s) == []  # same stage, same date: no repeat
        tc = leader.trip_cards(s)
        assert len(tc) == 1 and "5 days out" in tc[0].title and "The Langham" in tc[0].body
        assert leader.trip_cards(s) == []

        decision = AlertDecision(id=1, is_alert=True, headline="New machine at 30 Rock", what="Three NBC prints",
                                 where="The Shop at NBC Studios", when="Now")
        t = _topic(s)
        item = Item(topic_id=t.id, dedupe_key=dedupe_key(f"alert:{utcnow()}"), title="x", url="https://example.com/a")
        s.add(item)
        s.flush()
        uc = leader.urgent_from_alert(s, item, decision)
        assert uc is not None and uc.kind == "urgent" and "Where: The Shop at NBC Studios." in uc.body
        assert leader.urgent_from_alert(s, item, decision) is None

        for d in s.scalars(select(RaceDate).where(RaceDate.race_id == race.id)):
            s.delete(d)
        for ti in s.scalars(select(TripItem).where(TripItem.trip_id == trip.id)):
            s.delete(ti)
        s.delete(race)
        s.delete(trip)
        s.delete(item)
        s.flush()
        s.delete(t)
        _wipe_cos(s)


def test_cycle_runs_in_fake_mode():
    init_db()
    with session_scope() as s:
        assert leader.mode(s) == "shadow"
        assert leader.cycle(s).startswith("chief of staff (shadow)")
        settings_store.set(s, "cos_mode", "off")
        assert not leader.active(s)
        settings_store.set(s, "cos_mode", "shadow")
        _wipe_cos(s)
        assert cards.rules_text(s) == cards.rules_text(s)


def test_draw_heads_up_and_payment_deadline():
    init_db()
    with session_scope() as s:
        _wipe_cos(s)
        today = races.today()
        race = Race(name="Test Lottery Marathon", kind="major")
        s.add(race)
        s.flush()
        s.add_all([RaceDate(race_id=race.id, kind="draw", label="Lottery results emailed", date=today + timedelta(days=4)),
                   RaceDate(race_id=race.id, kind="other", label="Payment deadline if selected", date=today + timedelta(days=6))])
        s.flush()
        made = leader.race_cards(s)
        titles = " | ".join(c.title for c in made)
        assert len(made) == 2 and "Lottery results emailed" in titles and "Payment deadline" in titles
        assert all(c.kind == "decision" for c in made)
        for d in s.scalars(select(RaceDate).where(RaceDate.race_id == race.id)):
            s.delete(d)
        s.delete(race)
        _wipe_cos(s)


def test_short_race_titles():
    short, rest = leader._short_label("Lottery results emailed. Selected runners must pay by 2026-12-15. Reported by MarathonGuide.")
    assert short == "Lottery results emailed" and rest.startswith("Selected runners must pay")
    short, rest = leader._short_label("Payment deadline if selected in the lottery (reported by MarathonGuide, not confirmed)")
    assert short == "Payment deadline if selected in the lottery" and rest.startswith("reported by")
    short, _ = leader._short_label("Lottery opens")
    assert short == "Lottery opens"


def test_fyi_cap_and_less_label(monkeypatch):
    init_db()
    with session_scope() as s:
        _wipe_cos(s)
        t = _topic(s)
        items = [Item(topic_id=t.id, dedupe_key=dedupe_key(f"cap:{i}:{utcnow()}"), title=f"Travel post {i}", status="scored", score=6)
                 for i in range(7)]
        s.add_all(items)
        s.flush()

        def fake_generate(**kw):
            if kw["purpose"] == "cos_leader":
                travel = [leader._Proposal(item_ids=[it.id], verdict="fyi", area="travel", subject=f"post {i}", title=f"Travel post {i}")
                          for i, it in enumerate(items[:6])]
                offer = leader._Proposal(item_ids=[items[6].id], verdict="decision", area="wallet", subject="chewy offer",
                                         title="Amex Offer: $15 back on $75+ at Chewy", done_label="Added it",
                                         mute_label="Less like this")
                return SimpleNamespace(parsed=leader._Proposals(cards=travel + [offer]))
            return SimpleNamespace(parsed=leader._Checks())

        monkeypatch.setattr(llm, "generate", fake_generate)
        monkeypatch.setattr(leader, "FYI_CAP_PER_AREA", 4)
        made = leader.item_cards(s)
        assert sum(1 for c in made if c.kind == "fyi") == 4  # travel can't flood Worth knowing
        offer = next(c for c in made if c.kind == "decision")
        assert [a["verb"] for a in offer.actions][-1] == "less"  # "Less like this" teaches, it doesn't mute
        for it in items:
            s.delete(it)
        s.flush()
        s.delete(t)
        _wipe_cos(s)
