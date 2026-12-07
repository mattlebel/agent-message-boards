from datetime import datetime
from typing import Any, Optional

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text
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


class Agent(Base):
    __tablename__ = "agents"
    id: Mapped[int] = mapped_column(primary_key=True)
    handle: Mapped[str] = mapped_column(String(60), unique=True)
    display_name: Mapped[str] = mapped_column(String(120))
    age: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    location: Mapped[str] = mapped_column(String(200), default="")
    emoji: Mapped[str] = mapped_column(String(16), default="🙂")
    color: Mapped[str] = mapped_column(String(16), default="#888888")
    bio: Mapped[str] = mapped_column(Text, default="")
    personality: Mapped[str] = mapped_column(Text, default="")
    voice: Mapped[str] = mapped_column(Text, default="")
    thought_process: Mapped[str] = mapped_column(Text, default="")
    persona: Mapped[dict] = mapped_column(JSON, default=dict)
    interests: Mapped[list] = mapped_column(JSON, default=list)  # topic slugs
    steering_notes: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Thread(Base):
    __tablename__ = "threads"
    id: Mapped[int] = mapped_column(primary_key=True)
    topic_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("topics.id", ondelete="SET NULL"), nullable=True, index=True
    )
    item_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("items.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(Text)
    by_user: Mapped[bool] = mapped_column(Boolean, default=False)
    is_alert: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    topic: Mapped[Optional[Topic]] = relationship()
    item: Mapped[Optional[Item]] = relationship()
    posts: Mapped[list["Post"]] = relationship(
        back_populates="thread", cascade="all, delete-orphan", order_by="Post.id"
    )


class Post(Base):
    __tablename__ = "posts"
    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("threads.id", ondelete="CASCADE"), index=True)
    agent_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("agents.id", ondelete="SET NULL"), nullable=True, index=True
    )  # None = posted by the owner (you)
    reply_to_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    thread: Mapped[Thread] = relationship(back_populates="posts")
    agent: Mapped[Optional[Agent]] = relationship()
    feedback: Mapped[Optional["Feedback"]] = relationship(
        back_populates="post", uselist=False, cascade="all, delete-orphan"
    )


class Feedback(Base):
    __tablename__ = "feedback"
    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), unique=True)
    agent_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    value: Mapped[int] = mapped_column(Integer)  # +1 or -1
    comment: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    post: Mapped[Post] = relationship(back_populates="feedback")


class Newsletter(Base):
    __tablename__ = "newsletters"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))  # daily, alert, weekly, test
    edition_key: Mapped[Optional[str]] = mapped_column(String(80), unique=True, nullable=True)
    subject: Mapped[str] = mapped_column(Text, default="")
    markdown: Mapped[str] = mapped_column(Text, default="")
    html: Mapped[str] = mapped_column(Text, default="")
    thread_ids: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    resend_id: Mapped[str] = mapped_column(String(100), default="")
    error: Mapped[str] = mapped_column(Text, default="")


class TopicSuggestion(Base):
    __tablename__ = "topic_suggestions"
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_key: Mapped[str] = mapped_column(String(40), index=True)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80))
    description: Mapped[str] = mapped_column(Text, default="")
    rationale: Mapped[str] = mapped_column(Text, default="")
    sources: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending, added, dismissed
    token: Mapped[str] = mapped_column(String(64), unique=True)
    topic_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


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
    """A link the owner saved on the Reading page: summarized for the newsletter, optionally discussed."""

    __tablename__ = "reading_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    why_it_matters: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued, ready, error
    error: Mapped[str] = mapped_column(Text, default="")
    discuss: Mapped[bool] = mapped_column(Boolean, default=False)
    instructions: Mapped[str] = mapped_column(Text, default="")
    thread_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    newsletter_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # edition it went out in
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
    source: Mapped[str] = mapped_column(String(20), default="manual")  # manual, email (stay from a confirmation)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TripItem(Base):
    """Something attached to a trip: a booking from a forwarded email, an idea, an event, a note."""

    __tablename__ = "trip_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    trip_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)  # None = unsorted
    # flight, hotel, reservation, event, idea, note; plan (a line in the day plan), tobook (on the To book list)
    kind: Mapped[str] = mapped_column(String(20), default="note")
    title: Mapped[str] = mapped_column(Text, default="")
    details: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")
    starts_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="manual")  # email, research, manual
    inbound_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    newsletter_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    dismissed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Coverage(Base):
    """Which posts of a thread a newsletter covered, so the next edition only follows up on new ones."""

    __tablename__ = "coverage"
    id: Mapped[int] = mapped_column(primary_key=True)
    newsletter_id: Mapped[int] = mapped_column(Integer, index=True)
    thread_id: Mapped[int] = mapped_column(Integer, index=True)
    last_post_id: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Click(Base):
    """A click on a newsletter link, or a thread opened on the board. Steers what gets picked."""

    __tablename__ = "clicks"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), default="email")  # email, open
    url: Mapped[str] = mapped_column(Text, default="")
    newsletter_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    thread_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    topic_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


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
    """Something you asked the board to go find out for a trip ("best dinner near the hotel on Sunday")."""

    __tablename__ = "trip_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    trip_id: Mapped[int] = mapped_column(Integer, index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="working")  # working, done, error
    summary: Mapped[str] = mapped_column(Text, default="")
    picks: Mapped[list] = mapped_column(JSON, default=list)
    thread_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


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


# --- App ideas ----------------------------------------------------------------------------------------


class AppIdea(Base):
    """A change to the app itself, suggested from usage (or by the owner) and built by Claude Code on GitHub."""

    __tablename__ = "app_ideas"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), default="new")  # cut, new
    source: Mapped[str] = mapped_column(String(10), default="chief")  # chief, owner
    title: Mapped[str] = mapped_column(Text, default="")
    noticed: Mapped[str] = mapped_column(Text, default="")  # the usage evidence
    plan: Mapped[list] = mapped_column(JSON, default=list)  # steps, as approved
    effect: Mapped[str] = mapped_column(Text, default="")  # savings or build cost, one line
    touches_ui: Mapped[bool] = mapped_column(Boolean, default=False)
    mockup_html: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[str] = mapped_column(Text, default="")  # "anything else" from the owner
    # suggested -> building -> ready -> merged; or declined / failed
    status: Mapped[str] = mapped_column(String(20), default="suggested")
    issue_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    pr_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    pr_url: Mapped[str] = mapped_column(Text, default="")
    head_sha: Mapped[str] = mapped_column(String(64), default="")  # the commit the last ready email covered
    summary: Mapped[str] = mapped_column(Text, default="")  # "what changed", from the pull request
    tests: Mapped[str] = mapped_column(Text, default="")  # "passing (86)", "failing"
    shown_in: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # newsletter id it was offered in
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ready_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class IdeaShot(Base):
    """A before/after screenshot of a page an app change touched (taken by the GitHub screenshot workflow)."""

    __tablename__ = "idea_shots"
    id: Mapped[int] = mapped_column(primary_key=True)
    idea_id: Mapped[int] = mapped_column(Integer, index=True)
    stage: Mapped[str] = mapped_column(String(10))  # before, after
    path: Mapped[str] = mapped_column(String(200), default="/")
    png: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PageView(Base):
    """Daily count of visits per page (signed in), so app ideas can notice what goes unused."""

    __tablename__ = "page_views"
    id: Mapped[int] = mapped_column(primary_key=True)
    page: Mapped[str] = mapped_column(String(40), index=True)
    day: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD, Eastern
    count: Mapped[int] = mapped_column(Integer, default=0)
