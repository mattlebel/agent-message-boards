from datetime import datetime, timedelta

from sqlalchemy import select

from app.cos import cards, links
from app.db import init_db, session_scope
from app.models import Card, Instruction, Subject

NOW = datetime(2026, 12, 4, 15, 0)  # a Friday


def _cleanup(s, prefix):
    for subj in s.scalars(select(Subject).where(Subject.key.like(f"{prefix}%"))):
        for c in s.scalars(select(Card).where(Card.subject_id == subj.id)):
            s.delete(c)
        s.delete(subj)
    for r in s.scalars(select(Instruction).where(Instruction.text.like("%test-%"))):
        s.delete(r)


def test_same_facts_never_repeat():
    init_db()
    with session_scope() as s:
        key = cards.subject_key("test-nyc 2027", "NYRR renewal")
        assert key == "test-nyc-2027:nyrr-renewal"
        facts = {"deadline": "2026-12-31"}
        first = cards.propose(s, key=key, title="Renew NYRR by Dec 31", kind="decision", facts=facts, now=NOW)
        assert first is not None
        assert cards.propose(s, key=key, title="Renew NYRR by Dec 31", kind="decision", facts=facts, now=NOW) is None
        # New facts replace the open card instead of piling up.
        second = cards.propose(s, key=key, title="Renew NYRR by Jan 5", kind="decision",
                               facts={"deadline": "2027-01-05"}, now=NOW)
        assert second is not None and first.status == "superseded"
        _cleanup(s, "test-nyc")


def test_done_mute_snooze_and_undo():
    init_db()
    with session_scope() as s:
        key = cards.subject_key("test-inciardi", "30 rock")
        card = cards.propose(s, key=key, title="test-New machine at 30 Rock", kind="urgent", facts={"prints": 3}, now=NOW)

        assert cards.apply_action(s, card, "done", now=NOW) == "Done."
        assert cards.propose(s, key=key, title="x", kind="urgent", facts={"prints": 3}, now=NOW) is None
        changed = cards.propose(s, key=key, title="Two more prints", kind="urgent", facts={"prints": 5}, now=NOW)
        assert changed is not None  # done subjects come back only when the facts change

        assert cards.apply_action(s, changed, "mute", now=NOW) == "Got it. Not for you."
        assert cards.propose(s, key=key, title="x", kind="urgent", facts={"prints": 9}, now=NOW) is None
        assert cards.apply_action(s, changed, "undo", now=NOW).startswith("Undone")
        assert s.get(Subject, changed.subject_id).state == "open" and changed.status == "open"

        msg = cards.apply_action(s, changed, "snooze", "friday", now=NOW)
        assert msg == "Okay. I'll remind you Fri Dec 11."
        assert cards.propose(s, key=key, title="x", kind="urgent", facts={"prints": 11}, now=NOW) is None
        assert cards.wake_snoozed(s, now=NOW + timedelta(days=3)) == []
        woken = cards.wake_snoozed(s, now=NOW + timedelta(days=8))
        assert len(woken) == 1 and woken[0].title.startswith("Reminder:")
        assert any(a["arg"] == "1w" for a in woken[0].actions if a["verb"] == "snooze")
        _cleanup(s, "test-inciardi")


def test_less_like_this_makes_a_rule_and_undo_removes_it():
    init_db()
    with session_scope() as s:
        card = cards.propose(s, key="test-fyi:deal", title="test-Wirecutter deal on socks", kind="fyi", area="deals", now=NOW)
        cards.apply_action(s, card, "less", now=NOW)
        rule = s.scalar(select(Instruction).where(Instruction.from_card_id == card.id))
        assert rule.source == "learned" and rule.active and "socks" in cards.rules_text(s)
        cards.apply_action(s, card, "undo", now=NOW)
        assert not rule.active
        _cleanup(s, "test-fyi")


def test_expiry_and_snooze_parsing():
    assert cards.snooze_until("3d", NOW).date().isoformat() == "2026-12-07"
    assert cards.snooze_until("1w", NOW).date().isoformat() == "2026-12-11"
    assert cards.snooze_until("2026-12-28", NOW).date().isoformat() == "2026-12-28"
    init_db()
    with session_scope() as s:
        card = cards.propose(s, key="test-exp:popup", title="Pop-up", kind="urgent", expires_at=NOW - timedelta(hours=1))
        assert cards.expire_old(s, now=NOW) >= 1 and card.status == "expired"
        _cleanup(s, "test-exp")


def test_button_tokens():
    token = links.make_token(42, "snooze", "2026-12-28")
    assert links.read_token(token) == (42, "snooze", "2026-12-28")
    assert links.read_token(token + "x") is None
    assert links.action_url(7, "done").startswith("http://testserver/a/")


def test_dismissed_stays_quiet_for_a_month():
    init_db()
    with session_scope() as s:
        key = "test-quiet:brooklyn-half"
        first = cards.propose(s, key=key, title="Brooklyn Half claim window open", kind="fyi", facts={"a": "1"}, now=NOW)
        cards.apply_action(s, first, "dismiss", now=NOW)
        reworded = cards.propose(s, key=key, title="Brooklyn Half: apply by Jan 6", kind="decision", facts={"a": "2"},
                                 now=NOW + timedelta(days=1))
        assert reworded is None  # new wording of the same thing isn't news
        later = cards.propose(s, key=key, title="Brooklyn Half 2028 opens", kind="fyi", facts={"a": "3"},
                              now=NOW + timedelta(days=31))
        assert later is not None
        done_key = "test-quiet:chicago"
        c = cards.propose(s, key=done_key, title="Chicago results Dec 8", kind="decision", facts={"d": "1"}, now=NOW)
        cards.apply_action(s, c, "done", now=NOW)
        assert cards.propose(s, key=done_key, title="You're in: pay by Dec 15", kind="urgent", facts={"d": "2"},
                             now=NOW + timedelta(days=1)) is not None  # Done doesn't silence real news
        _cleanup(s, "test-quiet")


def test_more_like_this_and_why_survive_across_requests():
    """Each tap is its own request: the rule link must be saved, so a "why" edits it and Undo turns it off."""
    init_db()
    for verb, prefix in (("good", "More like this"), ("less", "Less like this")):
        with session_scope() as s:
            card = cards.propose(s, key=f"test-like:{verb}", title=f"test-Under Canvas joins Hyatt ({verb})", kind="fyi",
                                 area="travel", how={"sources": ["https://www.onemileatatime.com/news/x"]}, now=NOW)
            cards.apply_action(s, card, verb, now=NOW)
            cid = card.id
        with session_scope() as s:
            card = s.get(Card, cid)
            assert card.status == "acted" and s.get(Subject, card.subject_id).state == "done"
            assert card.undo.get("instruction_id")
            cards.record_reason(s, card, "This source")
        with session_scope() as s:
            rules = list(s.scalars(select(Instruction).where(Instruction.from_card_id == cid)))
            assert len(rules) == 1 and rules[0].active  # the why edited the rule; no second copy
            assert rules[0].text == f"{prefix}: test-Under Canvas joins Hyatt ({verb}) [onemileatatime.com] (This source)"
            cards.apply_action(s, s.get(Card, cid), "undo", now=NOW)
        with session_scope() as s:
            assert not s.scalar(select(Instruction).where(Instruction.from_card_id == cid)).active
            assert s.get(Card, cid).status == "open"
            _cleanup(s, "test-like")
