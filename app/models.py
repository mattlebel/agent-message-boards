from datetime import datetime
from typing import Any, Optional

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, utcnow


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)


class Topic(Base):
    __tablename__ = "topics"
    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    # Plain-English brief: what matters, what to ignore. Agents and triage read this.
    description: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Urgent topics get checked often and send an alert email as soon as something drops.
    urgent: Mapped[bool] = mapped_column(Boolean, default=False)
    urgent_criteria: Mapped[str] = mapped_column(Text, default="")
    priority: Mapped[int] = mapped_column(Integer, default=3)  # 1 (low) .. 5 (high)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    sources: Mapped[list["Source"]] = relationship(
        back_populates="topic", cascade="all, delete-orphan", order_by="Source.id"
    )


class Source(Base):
    __tablename__ = "sources"
    id: Mapped[int] = mapped_column(primary_key=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(40))  # rss, page_watch, shopify, sitemap, youtube, ebay, websearch
    name: Mapped[str] = mapped_column(String(200), default="")
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # None = fetched in the twice-daily cycle only. A number = also checked that often.
    interval_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    state: Mapped[dict] = mapped_column(JSON, default=dict)
    last_fetched_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_ok_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    topic: Mapped[Topic] = relationship(back_populates="sources")


class Item(Base):
    """One piece of outside content: a blog entry, a forum post, a page change, an email."""

    __tablename__ = "items"
    id: Mapped[int] = mapped_column(primary_key=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("sources.id", ondelete="SET NULL"), nullable=True
    )
    dedupe_key: Mapped[str] = mapped_column(String(64), unique=True)
    url: Mapped[str] = mapped_column(Text, default="")
    title: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    author: Mapped[str] = mapped_column(String(200), default="")
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    extra: Mapped[dict] = mapped_column(JSON, default=dict)
    # new -> picked/skipped -> discussed. alerted = sent as an urgent alert.
    status: Mapped[str] = mapped_column(String(20), default="new", index=True)
    score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    triage_note: Mapped[str] = mapped_column(Text, default="")

    topic: Mapped[Topic] = relationship()


class Newsletter(Base):
    __tablename__ = "newsletters"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))  # cos_morning, cos_daily, cos_weekly, cos_urgent (older: daily, alert, weekly)
    edition_key: Mapped[Optional[str]] = mapped_column(String(80), unique=True, nullable=True)
    subject: Mapped[str] = mapped_column(Text, default="")
    markdown: Mapped[str] = mapped_column(Text, default="")
    html: Mapped[str] = mapped_column(Text, default="")
    thread_ids: Mapped[list] = mapped_column(JSON, default=list)  # the card ids an email carried (old name)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    resend_id: Mapped[str] = mapped_column(String(100), default="")
    error: Mapped[str] = mapped_column(Text, default="")


class HoodSnapshot(Base):
    """The app's own source on a Sunday, so the weekly "Under the hood" can show what changed since."""

    __tablename__ = "hood_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    taken_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    commit: Mapped[str] = mapped_column(String(64), default="")
    files: Mapped[dict] = mapped_column(JSON, default=dict)  # {"app/llm.py": "...source..."}


class LlmCall(Base):
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    purpose: Mapped[str] = mapped_column(String(60))
    model: Mapped[str] = mapped_column(String(60))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    web_searches: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str] = mapped_column(Text, default="")


class JobRun(Base):
    __tablename__ = "job_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    job: Mapped[str] = mapped_column(String(60), index=True)
    # Unique per scheduled slot (e.g. "newsletter:2026-10-18:am") so a slot runs once.
    key: Mapped[Optional[str]] = mapped_column(String(120), unique=True, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="running")
    detail: Mapped[str] = mapped_column(Text, default="")


class InboundEmail(Base):
    __tablename__ = "inbound_emails"
    id: Mapped[int] = mapped_column(primary_key=True)
    resend_id: Mapped[str] = mapped_column(String(100), unique=True)
    from_addr: Mapped[str] = mapped_column(Text, default="")
    to_addrs: Mapped[list] = mapped_column(JSON, default=list)
    subject: Mapped[str] = mapped_column(Text, default="")
    text: Mapped[str] = mapped_column(Text, default="")
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    topic_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="new")  # new, processed, ignored, error
    items_created: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")


class YoutubeChannel(Base):
    __tablename__ = "youtube_channels"
    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(64), unique=True)
    title: Mapped[str] = mapped_column(String(300), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    added_via: Mapped[str] = mapped_column(String(20), default="manual")  # oauth, csv, manual
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LoginToken(Base):
    """One-time emailed sign-in links. The link itself is signed; this row makes it single-use."""
    __tablename__ = "login_tokens"
    nonce: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class ReadingItem(Base):
    """A link the owner saved on the Reading page (or sent to read@): summarized, then a Worth knowing card."""

    __tablename__ = "reading_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    why_it_matters: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued, ready, error
    error: Mapped[str] = mapped_column(Text, default="")
    discuss: Mapped[bool] = mapped_column(Boolean, default=False)  # unused since the old board was retired
    instructions: Mapped[str] = mapped_column(Text, default="")  # the owner's note
    thread_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # unused (old board thread)
    newsletter_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # unused (old newsletter)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class WalletCard(Base):
    """A credit card the owner holds (or held recently), for card-offer eligibility."""

    __tablename__ = "wallet_cards"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    issuer: Mapped[str] = mapped_column(String(60), default="")
    opened: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)  # first of the month
    business: Mapped[bool] = mapped_column(Boolean, default=False)
    counts_524: Mapped[bool] = mapped_column(Boolean, default=True)
    closed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Trip(Base):
    """A planned trip: dates and destination; ideas, events and forwarded confirmations hang off it."""

    __tablename__ = "trips"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    destination: Mapped[str] = mapped_column(String(300), default="")
    start_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    end_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    flights: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    last_researched_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TripStop(Base):
    """One city on a trip's route: the nights there and where you stay ("Osaka, Jan 16-18, hotel in Namba")."""

    __tablename__ = "trip_stops"
    id: Mapped[int] = mapped_column(primary_key=True)
    trip_id: Mapped[int] = mapped_column(Integer, index=True)
    city: Mapped[str] = mapped_column(String(120), default="")
    start_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)  # first night
    end_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)  # last night
    stay: Mapped[str] = mapped_column(String(300), default="")
    stay_url: Mapped[str] = mapped_column(Text, default="")  # the hotel's page (the trip sheet's Stay link)
    stay_cost: Mapped[str] = mapped_column(String(80), default="")  # a night, as typed and tidied: "$210", "25,000 pts"
    source: Mapped[str] = mapped_column(String(20), default="manual")  # manual, email (stay from a confirmation)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TripItem(Base):
    """Something attached to a trip: a booking from a forwarded email, an idea, an event, a note."""

    __tablename__ = "trip_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    trip_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)  # None = unsorted
    # flight, hotel, reservation, event, idea, note; plan (a line in the day plan), tobook (on the To book list);
    # train, car, bus, ferry, travel (other travel) from the trip sheet or an uploaded plan
    kind: Mapped[str] = mapped_column(String(20), default="note")
    title: Mapped[str] = mapped_column(Text, default="")
    details: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")
    starts_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ends_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)  # travel: when it arrives
    source: Mapped[str] = mapped_column(String(20), default="manual")  # email, research, manual
    inbound_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    newsletter_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    dismissed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TripDay(Base):
    """A day's notes on the trip sheet ("Suica on phone. Narita Express to Shinjuku.")."""

    __tablename__ = "trip_days"
    id: Mapped[int] = mapped_column(primary_key=True)
    trip_id: Mapped[int] = mapped_column(Integer, index=True)
    day: Mapped[datetime] = mapped_column(DateTime)
    notes: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Race(Base):
    """A race you're aiming at (a major, a mile, anything). Its key dates hang off it as RaceDates."""

    __tablename__ = "races"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(20), default="other")  # major, mile, other
    race_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    location: Mapped[str] = mapped_column(String(200), default="")
    url: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="target")  # target, registered, done, dropped
    notes: Mapped[str] = mapped_column(Text, default="")  # what you're after: qualifying route, lottery, goal time
    research_notes: Mapped[str] = mapped_column(Text, default="")  # how entry works, from the last research
    last_researched_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RaceDate(Base):
    """A dated step for a race: registration or lottery window, draw, qualifying cutoff, the race itself."""

    __tablename__ = "race_dates"
    id: Mapped[int] = mapped_column(primary_key=True)
    race_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(30), default="other")  # opens, closes, draw, cutoff, race, other
    label: Mapped[str] = mapped_column(Text, default="")
    date: Mapped[datetime] = mapped_column(DateTime)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)  # announced officially vs. expected
    url: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(20), default="research")  # research, manual
    alerted: Mapped[str] = mapped_column(String(100), default="")  # comma list of alerts sent: week, day, today
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TripTask(Base):
    """Something you asked the board to find out for a trip ("best dinner near the hotel on Sunday")."""

    __tablename__ = "trip_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    trip_id: Mapped[int] = mapped_column(Integer, index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="working")  # working, done, error
    summary: Mapped[str] = mapped_column(Text, default="")
    picks: Mapped[list] = mapped_column(JSON, default=list)
    thread_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # unused (old board thread)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class TripUpload(Base):
    """A trip plan you uploaded (a PDF, screenshots or pasted text): what was read from it, and what Add put on the
    trip, so Undo can take exactly that out."""

    __tablename__ = "trip_uploads"
    id: Mapped[int] = mapped_column(primary_key=True)
    trip_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)  # None until Add makes the trip
    filename: Mapped[str] = mapped_column(String(300), default="")
    pages: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="reading")  # reading, ready, error, added, cancelled, undone
    error: Mapped[str] = mapped_column(Text, default="")
    plan: Mapped[dict] = mapped_column(JSON, default=dict)  # what was read: name, dates, stops, lines, travelers, notes
    result: Mapped[dict] = mapped_column(JSON, default=dict)  # what Add did: ids it made, values it changed
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    added_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


# --- Chief of Staff ---------------------------------------------------------------------------


class Subject(Base):
    """One thing the chief of staff tracks ("nyc-2027:nyrr-renewal", "inciardi:machine:30-rock").

    A subject gets at most one open card. It only gets a new card when its facts change, or when a
    snooze runs out, which is what keeps the same news from coming back every day."""

    __tablename__ = "cos_subjects"
    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(200), unique=True)
    title: Mapped[str] = mapped_column(Text, default="")
    area: Mapped[str] = mapped_column(String(40), default="")  # inciardi, races, trips, wallet, reading, ...
    state: Mapped[str] = mapped_column(String(20), default="open")  # open, done, snoozed, muted
    snooze_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    facts: Mapped[dict] = mapped_column(JSON, default=dict)
    facts_hash: Mapped[str] = mapped_column(String(64), default="")
    last_card_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Card(Base):
    """Something the chief of staff brings to the owner: urgent (sent now), decision (evening email when
    there are any) or fyi (Sunday). Buttons are actions; tapping one records what the owner decided."""

    __tablename__ = "cos_cards"
    id: Mapped[int] = mapped_column(primary_key=True)
    subject_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(20), default="decision")  # urgent, decision, fyi
    title: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    recommendation: Mapped[str] = mapped_column(Text, default="")
    case_for: Mapped[str] = mapped_column(Text, default="")  # only for real tradeoffs
    case_against: Mapped[str] = mapped_column(Text, default="")
    actions: Mapped[list] = mapped_column(JSON, default=list)  # [{"verb": "done", "label": "Done", "arg": ""}]
    how: Mapped[dict] = mapped_column(JSON, default=dict)  # {"facts": [...], "sources": [...], "checks": [...]}
    evidence: Mapped[list] = mapped_column(JSON, default=list)  # item ids that led to it
    image: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="open")  # open, acted, superseded, expired
    action_taken: Mapped[str] = mapped_column(String(60), default="")
    reason: Mapped[str] = mapped_column(String(200), default="")  # the optional "why" after an action
    undo: Mapped[dict] = mapped_column(JSON, default=dict)  # subject state before the last action
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    acted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Instruction(Base):
    """A standing instruction the chief of staff follows ("Never suggest trips for prints")."""

    __tablename__ = "cos_instructions"
    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    area: Mapped[str] = mapped_column(String(40), default="")
    source: Mapped[str] = mapped_column(String(20), default="manual")  # manual, learned
    from_card_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Question(Base):
    """One of the daily questions. A round is the questions with the same `day` (US Eastern date); the 7pm 1:1
    shows the first, and the board asks the rest one at a time. `changes` records what an answer did, for Undo."""

    __tablename__ = "cos_questions"
    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[str] = mapped_column(String(10), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(10), default="one")  # one (a tap), many (pick several), words
    area: Mapped[str] = mapped_column(String(40), default="")
    why: Mapped[str] = mapped_column(String(200), default="")  # the small line: "A clash in your rules"
    text: Mapped[str] = mapped_column(Text)
    options: Mapped[list] = mapped_column(JSON, default=list)  # [{label, on, effects}]
    effects: Mapped[list] = mapped_column(JSON, default=list)  # many/words: what the picks or words do
    hint: Mapped[str] = mapped_column(String(300), default="")
    about: Mapped[str] = mapped_column(String(200), default="")  # for "Don't ask about this"
    # waiting, answered, skipped, never (Don't ask about this), expired (a week unanswered), spare (Answer 4 more)
    status: Mapped[str] = mapped_column(String(12), default="waiting", index=True)
    answer: Mapped[dict] = mapped_column(JSON, default=dict)
    changes: Mapped[list] = mapped_column(JSON, default=list)
    skips: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    answered_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
