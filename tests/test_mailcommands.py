from sqlalchemy import select

from app import mailcommands, reading, settings_store
from app.db import init_db, session_scope
from app.inbound import process_email
from app.models import InboundEmail, ReadingItem


def _row(s, to, frm, subject, text):
    row = InboundEmail(resend_id=f"t-{to}-{subject}-{len(text)}", from_addr=frm, to_addrs=[to], subject=subject, text=text)
    s.add(row)
    s.flush()
    return row


def test_own_words_strips_quotes():
    text = "What's the 9+1 deadline?\n\nOn Tue, Nov 17, 2026 at 6:00 AM Board Stuff <\nboard@lebel.io> wrote:\n> old stuff"
    assert mailcommands.own_words(text) == "What's the 9+1 deadline?"
    assert mailcommands.command_for(["Read <read+x@in.lebel.io>"]) == "read"
    assert mailcommands.command_for(["ask@in.lebel.io"]) == "ask"
    assert mailcommands.command_for(["feeds@in.lebel.io"]) == ""


def test_read_and_ask(monkeypatch):
    from app.cos import replies

    init_db()
    processed, answered = [], []
    monkeypatch.setattr(reading, "process", lambda s, rid: processed.append(rid))
    monkeypatch.setattr(replies, "handle", lambda s, row, text: answered.append(row.id) or "")
    with session_scope() as s:
        settings_store.set(s, "trusted_senders", ["friend@gmail.com"])
        # Untrusted sender: ignored.
        row = _row(s, "read@in.lebel.io", "Stranger <x@evil.example>", "hi", "https://example.com/a")
        process_email(s, row, {"text": row.text, "to": row.to_addrs, "subject": row.subject})
        assert row.status == "ignored" and not processed

        # Anything written above the link is the owner's note.
        row = _row(s, "read@in.lebel.io", "Friend <friend@gmail.com>", "Worth a look",
                   "Is this right about the mile?\nhttps://example.com/mile-story\n")
        process_email(s, row, {"text": row.text, "to": row.to_addrs, "subject": row.subject})
        item = s.get(ReadingItem, processed[0])
        assert item.url == "https://example.com/mile-story" and not item.discuss
        assert item.instructions == "Is this right about the mile?"

        # ask@ is the Reply-To on the Chief of Staff's emails: replies go to its reply handler.
        row = _row(s, mailcommands.ask_address(), "me@lebel.io", "Re: Our daily 1:1",
                   "Remind me next week.\n\nOn Tue, Nov 17, 2026, Board wrote:\n> quoted")
        process_email(s, row, {"text": row.text, "to": row.to_addrs, "subject": row.subject})
        assert answered == [row.id]
        settings_store.set(s, "trusted_senders", [])
        for r in s.scalars(select(ReadingItem).where(ReadingItem.id.in_(processed))):
            s.delete(r)
