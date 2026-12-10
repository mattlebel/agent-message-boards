from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import config, llm, settings_store
from app.cos import emails, questions
from app.cos.questions import _Ask, _Effect, _Option, _Round
from app.db import session_scope, utcnow
from app.main import app
from app.models import Instruction, Item, Question, Source, Subject, Topic

PROFILE = "Runs marathons. Lives in Boston."


def _wipe(s):
    for model in (Question, Instruction, Subject):
        for row in s.scalars(select(model)):
            s.delete(row)
    for t in s.scalars(select(Topic).where(Topic.slug.like("qtest-%") | Topic.name.like("Q test%"))):
        s.delete(t)
    settings_store.set(s, "profile", PROFILE)
    settings_store.set(s, "cos_questions_per_day", 8)


def _round(monkeypatch, made: _Round, prompts: list | None = None):
    real = llm.generate

    def fake(**kw):
        if kw.get("purpose") == "cos_questions" and kw.get("schema") is questions._Round:
            if prompts is not None:
                prompts.append(kw["user"])
            kw["fake"] = lambda: made
        return real(**kw)

    monkeypatch.setattr(llm, "generate", fake)


def test_round_is_written_once_and_checked(monkeypatch):
    prompts = []
    with session_scope() as s:
        _wipe(s)
        rule = Instruction(text="Treat Chicago Marathon 2027 as a priority race", area="races", source="manual")
        topic = Topic(slug="qtest-entry", name="Q test entry paths", description="Chicago and London entry")
        s.add_all([rule, topic])
        s.commit()
        rid, tid = rule.id, topic.id
        made = _Round(questions=[
            _Ask(kind="words", text="What time are you after?", effects=[_Effect(do="profile_add", text="Goal: {words}.")]),
            _Ask(kind="one", area="races", why="A clash in your rules", text="Chicago 2027: which is true now?", options=[
                _Option(label="Not running it", effects=[_Effect(do="rule_off", rule_id=rid), _Effect(do="rule_off", rule_id=9999)]),
                _Option(label="Running it")]),
            _Ask(kind="many", text="Which don't you use?", options=[_Option(label="Bilt")]),  # one chip: dropped
            _Ask(kind="many", text="Which programs don't you use?", options=[_Option(label="Bilt", on=True), _Option(label="IHG")]),  # no effects: dropped
            _Ask(kind="one", text="Keep the topic?", options=[
                _Option(label="London only", effects=[_Effect(do="topic_edit", topic_id=tid, text="London only")]),
                _Option(label="Turn it off", effects=[_Effect(do="topic_off", topic_id=tid)])]),
        ], extras=[_Ask(kind="one", text="Spare?", options=[_Option(label="A"), _Option(label="B")])])
        _round(monkeypatch, made, prompts)
        rows = questions.ensure_round(s)
        assert [q.text for q in rows] == ["Chicago 2027: which is true now?", "What time are you after?", "Keep the topic?"]
        assert rows[0].options[0]["effects"] == [{"do": "rule_off", "say": "", "rule_id": rid}]  # the unknown rule is gone
        assert "kick-off" in prompts[-1] and "up to 10 questions" in prompts[-1]
        assert questions.ensure_round(s) == rows and len(prompts) == 1  # once a day
        assert questions.spares_left(s) == 1 and questions.waiting_count(s) == 3

        # tomorrow: a normal round, the setting's size, and Sunday ends with a look back
        for q in s.scalars(select(Question)):
            q.day = questions._day_before(questions.today(), 1)
        settings_store.set(s, "cos_questions_per_day", 5)
        s.commit()
        rows = questions.ensure_round(s, weekly=True)
        assert "kick-off" not in prompts[-1] and "up to 4 questions" in prompts[-1]
        assert rows[-1].text == questions.LOOK_BACK and rows[-1].kind == "words"
        assert "Chicago 2027: which is true now?" in prompts[-1]  # told what was already asked
        _wipe(s)


def test_answers_change_things_and_undo_puts_them_back():
    with session_scope() as s:
        _wipe(s)
        rule = Instruction(text="Board members and you are virtual", area="other", source="manual")
        off = Instruction(text="Treat Chicago 2027 as a priority race", area="races", source="manual")
        topic = Topic(slug="qtest-entry", name="Q test entry paths", description="Chicago and London entry")
        subj = Subject(key="races:chicago-2027:lottery", title="Chicago lottery", area="races", state="open")
        s.add_all([rule, off, topic, subj])
        s.flush()
        day = questions.today()

        def q(**kw):
            row = Question(day=day, status="waiting", text=kw.pop("text", "?"), **kw)
            s.add(row)
            s.flush()
            return row

        one = q(kind="one", options=[{"label": "Not running it", "effects": [
            {"do": "rule_off", "rule_id": off.id, "say": "Rule off: Chicago 2027 is a priority race"},
            {"do": "mute", "prefix": "races:chicago-2027", "say": ""},
            {"do": "rule_edit", "rule_id": rule.id, "text": "Your Chief of Staff is virtual", "say": ""},
            {"do": "topic_edit", "topic_id": topic.id, "text": "London only", "name": "Q test London entry", "say": ""}]},
            {"label": "Running it", "effects": []}])
        changes = questions.answer(s, one, option=0)
        assert [c["do"] for c in changes] == ["rule_off", "mute", "rule_edit", "topic_edit"]
        assert not off.active and subj.state == "muted" and rule.text == "Your Chief of Staff is virtual"
        assert topic.name == "Q test London entry" and topic.description == "London only"
        assert changes[0]["say"] == "Rule off: Chicago 2027 is a priority race" and changes[1]["say"] == "Muted 1 subject"
        questions.undo(s, one)
        assert off.active and subj.state == "open" and rule.text == "Board members and you are virtual"
        assert topic.name == "Q test entry paths" and one.status == "waiting" and one.changes == []

        many = q(kind="many", options=[{"label": "Bilt"}, {"label": "Choice"}, {"label": "Wyndham"}],
                 effects=[{"do": "rule_add", "text": "Skip offers and status matches for {picked}.", "area": "wallet",
                           "say": "New rule: skip {picked}"}])
        changes = questions.answer(s, many, picked=["Wyndham", "Bilt", "Hilton"])
        new_rule = s.get(Instruction, changes[0]["id"])
        assert new_rule.text == "Skip offers and status matches for Bilt and Wyndham." and new_rule.source == "question"
        assert changes[0]["say"] == "New rule: skip Bilt and Wyndham" and many.answer == {"picked": ["Bilt", "Wyndham"]}
        questions.undo(s, many)
        s.flush()
        assert s.get(Instruction, new_rule.id) is None

        words = q(kind="words", effects=[{"do": "profile_add", "text": "Marathon goal: {words}.", "say": ""}])
        questions.answer(s, words, words="  sub-3 at Boston ")
        assert settings_store.get(s, "profile").endswith("\nMarathon goal: sub-3 at Boston.")
        assert words.changes[0]["say"] == "Profile: Marathon goal: sub-3 at Boston"
        questions.undo(s, words)
        assert settings_store.get(s, "profile") == PROFILE

        add = q(kind="one", options=[{"label": "Add it", "effects": [
            {"do": "topic_add", "name": "Q test Boston road races", "text": "5Ks to halves around Boston",
             "query": "Boston road races registration", "say": ""}]}, {"label": "No", "effects": []}])
        questions.answer(s, add, option=0)
        made = s.get(Topic, add.changes[0]["id"])
        assert made.sources[0].kind == "websearch" and made.sources[0].config == {"query": "Boston road races registration"}
        assert add.changes[0]["say"] == "New topic: Q test Boston road races"
        questions.undo(s, add)
        s.flush()
        assert s.get(Topic, made.id) is None and not s.scalar(select(Source).where(Source.topic_id == made.id))

        # a topic that already found things is paused on Undo rather than deleted
        questions.answer(s, add, option=0)
        made = s.get(Topic, add.changes[0]["id"])
        s.add(Item(topic_id=made.id, source_id=made.sources[0].id, url="https://example.com/race", title="A race",
                   dedupe_key="qtest-race"))
        s.flush()
        questions.undo(s, add)
        assert s.get(Topic, made.id) is not None and not made.active
        for it in s.scalars(select(Item).where(Item.topic_id == made.id)):
            s.delete(it)
        s.delete(made)

        nothing = q(kind="many", options=[{"label": "Bilt"}, {"label": "IHG"}], effects=[{"do": "rule_add", "text": "x {picked}"}])
        assert questions.answer(s, nothing, picked=[]) == [] and nothing.status == "answered"
        _wipe(s)


def test_the_board_one_at_a_time(monkeypatch):
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        rows = questions.ensure_round(s)  # the fake kick-off: 3 questions and 1 extra
        ids = [q.id for q in rows]
    page = client.get("/questions").text
    assert "1 of 3" in page and "Is a spring marathon in 2027 your main goal?" in page and "Yes, spring" in page
    assert 'data-key="1"' in page and "Don't ask about this" in page and "Questions <span>3</span>" in page

    r = client.post(f"/questions/{ids[0]}/answer", data={"option": "0"})
    assert r.headers["location"] == f"/questions?last={ids[0]}"
    page = client.get(r.headers["location"]).text
    assert "✓ Profile: spring marathon is the 2027 goal" in page and "2 of 3" in page and "Undo" in page
    assert 'name="picked" value="Bilt" checked' in page and "Becomes one rule" in page

    client.post(f"/questions/{ids[1]}/answer", data={"picked": ["Bilt", "Choice"]})
    client.post(f"/questions/{ids[2]}/skip")
    page = client.get("/questions").text
    assert "Done for today" in page and "2 answered" in page and "New rule: skip Bilt and Choice" in page
    assert "Answer 1 more" in page and "Back to the Desk" in page

    client.post(f"/questions/{ids[0]}/undo")  # from the done screen: it comes back to answer again
    page = client.get("/questions").text
    assert "Is a spring marathon in 2027 your main goal?" in page
    with session_scope() as s:
        assert "spring marathon" not in settings_store.get(s, "profile")
    client.post(f"/questions/{ids[0]}/never")
    client.post("/questions-more")
    page = client.get("/questions").text
    assert "Who do you usually travel with?" in page and "4 of 4" in page

    assert "From a question" in client.get("/instructions").text
    with session_scope() as s:
        s.get(Question, ids[0]).status = "waiting"
    client.post(f"/questions/{ids[0]}/answer", data={"option": "1"})
    assert "From a question: “Main 2027 goal: a fall marathon.”" in client.get("/profile").text
    with session_scope() as s:
        _wipe(s)
    assert "No questions waiting" in client.get("/questions").text


def test_email_button_and_signed_link(monkeypatch):
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        rows = questions.ensure_round(s)
        qid = rows[0].id
        subject, html = emails.morning(s, send=False)
    assert "3 questions for you · about 1 min" in html and "1 of 3." in html and "start on the board ›" in html
    url = questions.answer_url(qid, 1)
    assert url in html.replace("&amp;", "&")
    token = url.rsplit("/qa/", 1)[1]
    page = client.get(f"/qa/{token}").text
    assert "Fall instead…" in page and "submit()" in page
    with session_scope() as s:
        assert s.get(Question, qid).status == "waiting"  # a mail scanner's GET changes nothing
    r = client.post(f"/qa/{token}")
    assert r.headers["location"].startswith("/questions?t=") and r.headers["location"].endswith(f"&last={qid}")
    with session_scope() as s:
        assert s.get(Question, qid).answer == {"label": "Fall instead"}
    assert client.post(f"/qa/{token}").status_code == 303  # a second tap just opens the board
    assert "doesn" in client.get("/qa/nope").text

    # signed out: the board needs the email's link
    monkeypatch.setattr(config, "DEV_MODE", False)
    assert client.get("/questions").headers["location"].startswith("/login")
    deck = client.get(r.headers["location"])
    assert deck.status_code == 200 and "2 of 3" in deck.text and 'name="t" value="' in deck.text
    assert client.post(f"/questions/{rows[1].id}/skip").headers["location"].startswith("/login")
    with session_scope() as s:
        _wipe(s)


def test_skips_come_back_once_and_old_ones_drop_off(monkeypatch):
    prompts = []
    with session_scope() as s:
        _wipe(s)
        old_day = questions._day_before(questions.today(), 20)
        skipped = Question(day=old_day, status="skipped", skips=1, kind="one", text="Skipped once?",
                           options=[{"label": "A"}, {"label": "B"}], answered_at=utcnow() - timedelta(days=15))
        twice = Question(day=old_day, status="skipped", skips=2, kind="one", text="Skipped twice?",
                         options=[{"label": "A"}, {"label": "B"}], answered_at=utcnow() - timedelta(days=15))
        stale = Question(day=questions._day_before(questions.today(), 8), status="waiting", kind="one", text="Stale?",
                         options=[{"label": "A"}, {"label": "B"}])
        nope = Question(day=old_day, status="never", kind="one", text="Pets?", about="pets",
                        options=[{"label": "A"}, {"label": "B"}])
        s.add_all([skipped, twice, stale, nope])
        s.commit()
        _round(monkeypatch, _Round(questions=[_Ask(kind="one", text="New?", options=[_Option(label="A"), _Option(label="B")])]),
               prompts)
        rows = questions.ensure_round(s)
        assert [q.text for q in rows] == ["New?", "Skipped once?"] and stale.status == "expired"
        assert twice.status == "skipped" and "Don't ask about:\n- pets" in prompts[-1]
        questions.skip(s, skipped)
        assert skipped.skips == 2  # it won't come back again
        _wipe(s)


def test_look_back_and_settings():
    client = TestClient(app, follow_redirects=False)
    with session_scope() as s:
        _wipe(s)
        q = Question(day=questions.today(), status="waiting", **questions._look_back())
        s.add(q)
        s.flush()
        questions.answer(s, q, words="You missed the Boston qualifier window")
        rule = s.get(Instruction, q.changes[0]["id"])
        assert rule.text == "You missed the Boston qualifier window" and rule.source == "question"
        _wipe(s)
    page = client.get("/settings").text
    assert 'name="questions_per_day"' in page and '<option value="8" selected>' in page
    client.post("/settings", data={"questions_per_day": "10", "sched_weekly_weekday": "6"})
    with session_scope() as s:
        assert questions.per_day(s) == 10
        settings_store.set(s, "cos_questions_per_day", 8)


def test_answers_are_kept_and_rules_named_not_numbered():
    from datetime import datetime

    from app.models import Trip

    with session_scope() as s:
        _wipe(s)
        rule = Instruction(text="Treat the Lakeside Marathon as a priority race", area="races", source="manual")
        five = Instruction(text="Only mention trips I've planned", area="trips", source="manual")
        trip = Trip(name="Q test trip", destination="Lisbon", start_date=datetime(2099, 3, 1), end_date=datetime(2099, 3, 8),
                    notes="Going with\n two friends.")
        s.add_all([rule, five, trip])
        s.commit()
        rules = {rule.id: rule.text, five.id: five.text}

        # a get-to-know-you question written without effects: each answer still goes in the profile
        row = questions._clean(_Ask(kind="one", about="cabin preference", text="What cabin do you fly?",
                                    options=[_Option(label="Economy"), _Option(label="Business")]), rules, set())
        assert row["options"][0]["effects"] == [
            {"do": "profile_add", "say": "Profile: Cabin preference: Economy", "text": "Cabin preference: Economy."}]
        no_about = questions._clean(_Ask(kind="one", text="Do you check bags?",
                                         options=[_Option(label="Always"), _Option(label="Never")]), rules, set())
        assert no_about["options"][1]["effects"][0]["text"] == "Do you check bags: Never."
        # one answer that changes something: the others are left alone ("Still waiting" tells us nothing)
        mixed = questions._clean(_Ask(kind="one", text="Lakeside?", options=[
            _Option(label="Dropping it", effects=[_Effect(do="rule_off", rule_id=rule.id, say=f"Rule {rule.id} off")]),
            _Option(label="Still waiting")]), rules, set())
        assert mixed["options"][1]["effects"] == [] and mixed["options"][0]["effects"][0]["say"] == "Rule off"

        # rule numbers never reach the owner; "5/24 rule" style text is left alone
        row = questions._clean(_Ask(kind="one", text=f"Rule {rule.id} says Lakeside, but rule #{five.id} says the 5/24 "
                                                     f"rule {five.id}/24 applies?",
                                    options=[_Option(label=f"Keep rule {rule.id}"), _Option(label="Drop it")]), rules, set())
        assert row["text"].startswith("Your rule “Treat the Lakeside Marathon as a priority race” says")
        assert "your rule “Only mention trips I've planned” says" in row["text"]
        assert f"rule {five.id}/24" in row["text"] and row["options"][0]["label"] == "Keep rule"

        # the writer sees trip notes, so it doesn't ask who's going
        assert 'notes: "Going with two friends."' in questions._context(s)
        s.delete(trip)
        _wipe(s)


def test_first_rounds_unsaved_answers_are_saved_once():
    from app import seed

    with session_scope() as s:
        _wipe(s)
        day = questions.today()
        for qid, about, label, _ in seed.KICKOFF_ANSWERS:
            s.add(Question(id=qid, day=day, kind="one", status="answered", text="?", about=about,
                           answer={"label": label}, changes=[], options=[{"label": label, "effects": []}]))
        s.get(Question, 9).answer = {"label": "Charity entry"}  # a different answer: left alone
        s.commit()

        assert seed._save_kickoff_answers(s) == "saved 4 answers"
        profile = settings_store.get(s, "profile")
        assert "Flies economy, upgrades when possible." in profile and "Boston Marathon" not in profile
        rule = s.scalar(select(Instruction).where(Instruction.text.like("Only flag Inciardi%")))
        assert rule.area == "inciardi" and rule.source == "question"
        assert s.get(Question, 7).changes == [{"do": "rule_add", "id": rule.id, "say": f"New rule: {questions._short(rule.text)}"}]
        assert seed._save_kickoff_answers(s) == "saved 0 answers"  # once

        questions.undo(s, s.get(Question, 10))  # the done screen's Undo takes it back
        assert "Flies economy" not in settings_store.get(s, "profile")
        _wipe(s)
