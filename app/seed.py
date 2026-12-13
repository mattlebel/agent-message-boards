"""Starting topics and sources. Runs once (only when there are no topics yet)."""

import logging
import re
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Source, Topic

TOPICS = [
    {
        "slug": "inciardi",
        "name": "Inciardi mini prints",
        "priority": 5,
        "urgent": True,
        "description": (
            "Inciardi Prints: Ana Inciardi's $1 linocut mini print vending machines (studio in Portland, ME). "
            "Care about: new machine locations, limited-time machines, pop-ups, special editions and collabs, "
            "and which prints are rare / exclusive / out of circulation (OOC). Leave out resale listings and prices. "
            "Exclusives usually come from collabs and venues (e.g. Only NY's 8-print set, the Whitney's limited "
            "edition, the Richard Scarry series, seasonal runs). @inciardimachines on Instagram tracks locations. "
            "Ignore rehashed press about the origin story."
        ),
        "urgent_criteria": (
            "A NEW machine location, a limited-time or temporary machine, a pop-up, or a special/limited "
            "edition that was just announced or just went live, anywhere. Say where it is as a plain fact; "
            "never suggest the owner travel to it. A machine that is closing "
            "soon is also worth an alert."
        ),
        "sources": [
            {"kind": "page_watch", "name": "inciardiprints.com home", "config": {"url": "https://inciardiprints.com/"}, "interval_minutes": 30},
            {"kind": "sitemap", "name": "inciardiprints.com new pages", "config": {"url": "https://inciardiprints.com/sitemap.xml"}, "interval_minutes": 60},
            {"kind": "shopify", "name": "Inciardi shop products", "config": {"url": "https://inciardiprints.com"}, "interval_minutes": 60},
        ],
    },
    {
        "slug": "runnyc",
        "name": "r/runnyc",
        "priority": 4,
        "description": (
            "The r/runnyc subreddit, read through an RSS.app feed (Reddit closed its API and blocks Claude's "
            "web search): NYC running community chatter. Care about NYRR race talk, 9+1, NYC Marathon "
            "prep and logistics, run clubs, routes, gear, and funny or heated threads."
        ),
        # Add the RSS.app feed for r/runnyc on the topic page (it's tied to your RSS.app account).
        "sources": [],
    },
    {
        "slug": "nyc-running",
        "name": "NYRR & NYC running",
        "priority": 4,
        "description": (
            "New York Road Runners and the NYC running scene: race announcements and registration windows, "
            "NYC Marathon news (the owner is running 2026 on Nov 1 and 2027), 9+1 rules, mile races "
            "(e.g. the 5th Avenue Mile, NYRR track miles), results and community news."
        ),
        "sources": [
            {"kind": "websearch", "name": "NYRR news and race registration", "interval_minutes": 720, "config": {
                "model": "claude-haiku-5-5",
                "query": "New York Road Runners (NYRR) news: race announcements, registration openings, NYC Marathon updates", "days": 3}},
            {"kind": "websearch", "name": "NYC running community", "interval_minutes": 1440, "config": {
                "model": "claude-haiku-5-5",
                "query": "NYC running community news: run clubs, mile races, track meets, road races in New York City", "days": 4}},
        ],
    },
    {
        "slug": "boston-running",
        "name": "Back Bay running: clubs, group runs, races",
        "priority": 4,
        "description": (
            "Very local Boston running around Back Bay: Tracksmith group runs on Newbury Street, the Dick's "
            "Sporting Goods run club, Boylston Street shops' runs, BAA races (and Boston Marathon qualifying/"
            "registration since Boston is one of the owner's remaining majors), mile races around Boston. "
            "Skip clubs far from Back Bay unless it's a big event."
        ),
        "sources": [
            {"kind": "websearch", "name": "BAA and Boston races", "interval_minutes": 4320, "config": {
                "model": "claude-haiku-5-5",
                "query": "Boston Athletic Association (BAA) news, Boston Marathon registration and qualifying, mile races in Boston", "days": 4}},
        ],
    },
    {
        "slug": "wirecutter",
        "name": "Wirecutter deals",
        "priority": 3,
        "description": (
            "Deals recommended by NYT Wirecutter: only real discounts on things Wirecutter actually recommends. "
            "Running gear, travel gear and home stuff are most interesting. Tip: forward the Wirecutter deals "
            "newsletter to wirecutter@ the inbox domain."
        ),
        "sources": [],  # its deals arrive by forwarded newsletter (wirecutter@)
    },
    {
        "slug": "amex",
        "name": "AmEx Offers",
        "priority": 3,
        "description": (
            "New American Express Offers (statement credits and bonus points at merchants), plus AmEx card news "
            "and limited-time card bonuses. Care about offers with real value, especially travel, dining in "
            "Boston/NYC, and running/fitness brands. Note expiration dates."
        ),
        "sources": [
            {"kind": "rss", "name": "Doctor of Credit (AmEx)", "config": {
                "url": "https://www.doctorofcredit.com/feed/", "include": "amex|american express"}},
            {"kind": "rss", "name": "Frequent Miler (AmEx)", "config": {
                "url": "https://frequentmiler.com/feed/", "include": "amex|american express"}},
        ],
    },
    {
        "slug": "travel",
        "name": "Travel (One Mile at a Time)",
        "priority": 3,
        "description": (
            "Travel news from the One Mile at a Time blog: airline and hotel loyalty, premium cabins, lounges, "
            "deals, points strategy. Especially relevant: routes from BOS, trips to Chicago and London "
            "(marathon majors the owner still needs), and anything useful for race travel."
        ),
        "sources": [
            {"kind": "rss", "name": "One Mile at a Time", "config": {"url": "https://onemileatatime.com/feed/"}},
        ],
    },
    {
        "slug": "youtube",
        "name": "YouTube: new from my subscriptions",
        "priority": 2,
        "description": (
            "New videos from channels the owner subscribes to. Summarize what's new and worth watching; "
            "skip shorts and filler."
        ),
        "sources": [
            {"kind": "youtube", "name": "My subscriptions", "config": {"use_subscriptions": True}},
        ],
    },
]


def seed(session: Session) -> bool:
    if session.scalar(select(Topic.id).limit(1)):
        return False
    for t in TOPICS:
        topic = Topic(
            slug=t["slug"], name=t["name"], description=t["description"], priority=t.get("priority", 3),
            urgent=t.get("urgent", False), urgent_criteria=t.get("urgent_criteria", ""),
        )
        session.add(topic)
        session.flush()
        for src in t["sources"]:
            session.add(Source(
                topic_id=topic.id, kind=src["kind"], name=src["name"], config=src["config"],
                interval_minutes=src.get("interval_minutes"), active=src.get("active", True),
            ))
    session.commit()
    return True


# --- one-time changes to an existing database --------------------------------------------
# Each runs once; its name is recorded in the "applied_migrations" setting.


def _drop_google_news(session: Session) -> str:
    """Google News answers Render's servers with HTTP 503, so those feeds never work."""
    rows = [src for src in session.scalars(select(Source).where(Source.kind == "rss"))
            if "news.google.com" in str((src.config or {}).get("url", ""))]
    for src in rows:
        session.delete(src)  # items it already fetched stay (their source link is cleared)
    return f"removed {len(rows)} Google News sources"


def _haiku_for_running_searches(session: Session) -> str:
    """The twice-daily running web searches run on Haiku (Opus stays on the newsletter)."""
    rows = list(session.scalars(
        select(Source).join(Topic)
        .where(Source.kind == "websearch", Topic.slug.in_(["nyc-running", "boston-running"]))
    ))
    for src in rows:
        src.config = {**(src.config or {}), "model": "claude-haiku-5-5"}
    return f"{len(rows)} running searches now use Haiku"


def _ebay_digests(session: Session) -> str:
    """eBay switches from one post per listing to two digests a day (recent sales, newest listings)."""
    from app.models import Item

    srcs = list(session.scalars(select(Source).where(Source.kind == "ebay")))
    for src in srcs:
        src.config = {"query": (src.config or {}).get("query") or "inciardi print", "min_sale_price": 10}
        src.interval_minutes = 30
        src.state = {}
        if src.name == "eBay market tracker":
            src.name = "eBay sales and new listings"
    skipped = 0
    for item in session.scalars(select(Item).where(Item.status.in_(["new", "scored", "picked"]))):
        if (item.extra or {}).get("source_kind") == "ebay":
            item.status = "skipped"
            skipped += 1
    return f"{len(srcs)} eBay sources switched to digests, {skipped} single-listing items skipped"


def _videos_to_newsletter(session: Session) -> str:
    """Subscription videos stop going through scoring; recent ones queue for the YouTube section."""
    from datetime import timedelta

    from app.db import utcnow
    from app.models import Item

    since = utcnow() - timedelta(days=3)
    moved = 0
    for item in session.scalars(select(Item).where(Item.status.in_(["new", "scored"]), Item.fetched_at >= since)):
        if (item.extra or {}).get("source_kind") == "youtube" and "/shorts/" not in (item.url or ""):
            item.status = "video"
            moved += 1
    return f"{moved} recent videos queued for the newsletter"


def _rescore_videos(session: Session) -> str:
    """Recent subscription videos get scored again with the YouTube brief and the lower threshold."""
    from datetime import timedelta

    from app.db import utcnow
    from app.models import Item

    since = utcnow() - timedelta(days=3)
    n = 0
    for item in session.scalars(select(Item).where(Item.status.in_(["video", "scored"]), Item.fetched_at >= since)):
        if (item.extra or {}).get("source_kind") == "youtube" and "/shorts/" not in (item.url or ""):
            item.status, item.score, item.triage_note = "new", None, ""
            n += 1
    return f"{n} videos queued for rescoring"


def _retry_travel_backfill(session: Session) -> str:
    """OMAAT's search feed returns 404, so regions marked as searched found nothing. Search again."""
    from app import settings_store

    settings_store.set(session, "travel_backfilled", [])
    return "travel regions queued for a new archive search"


def _drop_reddit_sources(session: Session) -> str:
    """The Reddit fetcher is gone; remove Reddit-kind sources and the disabled reddit.com web search."""
    rows = [src for src in session.scalars(select(Source))
            if src.kind == "reddit"
            or (src.kind == "websearch" and not src.active and "reddit.com" in str((src.config or {}).get("domains", "")))]
    for src in rows:
        session.delete(src)
    return f"removed {len(rows)} Reddit sources"


def _default_races(session: Session) -> str:
    """Start the Races page with the remaining majors, NYC 2027 and mile races."""
    from app import races

    return f"added {races.seed_defaults(session)} races"


def _no_trip_suggestions(session: Session) -> str:
    """The owner doesn't want trips suggested for drops. Rewrite the profile line and the Inciardi alert
    rule that invited it (only if they still read the way they were seeded)."""
    import re

    from app import settings_store

    done = []
    profile = settings_store.get(session, "profile") or ""
    new = re.sub(r"I'll travel the same week if it's within a 2-3 hour flight or a\s+4-5 hour train ride or drive "
                 r"from Boston\.",
                 "Don't suggest trips to go get prints; I decide that myself. A drop in a\ncity I already have a "
                 "trip planned to is worth pointing out.", profile)
    if new != profile:
        settings_store.set(session, "profile", new)
        done.append("profile")
    topic = session.scalar(select(Topic).where(Topic.slug == "inciardi"))
    if topic is not None and "reachable from Boston" in (topic.urgent_criteria or ""):
        topic.urgent_criteria = re.sub(
            r"Alert especially when it's reachable from Boston.*?Southeast coast\)\.",
            "Say where it is as a plain fact; never suggest the owner travel to it.",
            topic.urgent_criteria, flags=re.S)
        topic.urgent_criteria = topic.urgent_criteria.replace("just went live. Say", "just went live, anywhere. Say")
        done.append("Inciardi alert rule")
    return "rewrote " + (", ".join(done) or "nothing (already edited)")


def _drop_listings_and_miniprint(session: Session) -> str:
    """The owner no longer wants eBay/resale listings or miniprint.io lookups. Remove those sources, skip
    their unprocessed items, and take resale out of the Inciardi brief."""
    import re

    from app.models import Item

    def unwanted(src: Source) -> bool:
        cfg = str(src.config or {})
        return (src.kind == "ebay" or "miniprint.io" in cfg
                or (src.kind == "websearch" and "depop.com" in str((src.config or {}).get("domains", ""))))

    rows = [s for s in session.scalars(select(Source)) if unwanted(s)]
    ids = {s.id for s in rows}
    skipped = 0
    for item in session.scalars(select(Item).where(Item.status.in_(["new", "scored", "picked"]))):
        extra = item.extra or {}
        if item.source_id in ids or extra.get("source_kind") == "ebay" or "miniprint.io" in (item.url or ""):
            item.status = "skipped"
            skipped += 1
    for src in rows:
        session.delete(src)
    topic = session.scalar(select(Topic).where(Topic.slug == "inciardi"))
    if topic is not None:
        topic.description = topic.description.replace(
            ", and resale prices on eBay and Depop.", ". Leave out resale listings and prices.")
        topic.urgent_criteria = re.sub(r"\s*An eBay 'first sighting'.*?catalogued\)\.", "",
                                       topic.urgent_criteria or "", flags=re.S)
    return f"removed {len(rows)} sources ({', '.join(s.name for s in rows)}), skipped {skipped} items"


def _instagram_every_30(session: Session) -> str:
    """Drops are announced on Instagram, so the alert topics' RSS.app feeds get checked every 30 minutes
    (the 15-minute alert check only covers sources with an interval)."""
    rows = [src for src in session.scalars(select(Source).join(Topic).where(Source.kind == "rss", Topic.urgent))
            if "rss.app" in str((src.config or {}).get("url", "")) and not src.interval_minutes]
    for src in rows:
        src.interval_minutes = 30
    return f"{len(rows)} feeds now checked every 30 minutes"


EMPTY_SEARCHES = [
    "Venue announcements and pop-ups", "Collector chatter (Reddit, Instagram, TikTok)",
    "Collector chatter (Instagram, TikTok)", "Back Bay group runs", "Amtrak Northeast sale", "Open mile races Boston",
    "Chicago 2027 drawing results and charity entries",
    "London Marathon charity, tour-operator places and ballot dates", "Boston pro indoor meet 2027 tickets",
]
RARE_SEARCHES = ["BAA and Boston races", "Millrose Games Wanamaker Mile 2027 field and tickets"]


def _drop_empty_searches(session: Session) -> str:
    """Web searches that never returned a result go; two that rarely do drop to every 3 days on Haiku.
    Topics left with no active source are paused (they can be resumed from Topics)."""
    removed, slowed, paused = [], [], []
    touched: set[int] = set()
    for src in list(session.scalars(select(Source).where(Source.kind == "websearch"))):
        if src.name in EMPTY_SEARCHES:
            touched.add(src.topic_id)
            removed.append(src.name)
            session.delete(src)
        elif src.name in RARE_SEARCHES:
            src.interval_minutes = 4320
            src.config = {**(src.config or {}), "model": "claude-haiku-5-5"}
            slowed.append(src.name)
    session.flush()
    for topic in session.scalars(select(Topic).where(Topic.id.in_(touched or {0}))):
        if not any(s.active for s in topic.sources) and topic.active:
            topic.active = False
            paused.append(topic.name)
    return (f"removed {len(removed)} searches; every 3 days on Haiku: {', '.join(slowed) or 'none'}; "
            f"paused: {', '.join(paused) or 'none'}")


STARTING_INSTRUCTIONS = [
    ("inciardi", "Never suggest traveling to a machine or pop-up. Say where it is and stop."),
    ("inciardi", "No eBay listings, resale prices or miniprint.io lookups."),
    ("races", "One reminder per deadline, plus any snooze I set."),
    ("wallet", "Skip business card offers and anything that breaks Chase 5/24 or the one-Sapphire rule."),
    ("trips", "Only mention trips I've planned. Never plan a trip unless I ask."),
    ("running", "\"This week\" and \"last week\" mean calendar weeks, Monday to Sunday."),
    ("other", "You are virtual: never offer real-world errands or invent people."),
]


def _starting_instructions(session: Session) -> str:
    """The Chief of Staff starts out knowing the feedback already given to the board."""
    from app.models import Instruction

    if session.scalar(select(Instruction.id).limit(1)):
        return "instructions already exist"
    for area, text in STARTING_INSTRUCTIONS:
        session.add(Instruction(text=text, area=area, source="manual"))
    return f"added {len(STARTING_INSTRUCTIONS)} instructions"


def _drop_blocked_pages(session: Session) -> str:
    """The B.A.A. Invitational Mile page and the Wirecutter deals page refuse the server (HTTP 403).
    Wirecutter now comes in through its deals newsletter, forwarded to the topic's address."""
    rows = [s for s in session.scalars(select(Source)) if s.name in ("B.A.A. Invitational Mile", "Wirecutter deals page")]
    for src in rows:
        session.delete(src)
    return f"removed {len(rows)} blocked page sources"


def _daily_note_done(session: Session) -> str:
    """Dec 6, 2026: the owner's reply "send me these daily" was saved as an instruction, which can't schedule
    anything. The daily 1:1 now does it, so the note is switched off (kept, so it can be turned back on)."""
    from sqlalchemy import func, select

    from app.models import Instruction

    n = 0
    for rule in session.scalars(select(Instruction).where(func.lower(Instruction.text).like("send me these emails daily%"))):
        rule.active = False
        n += 1
    return f"{n} note(s) switched off"


def _loosen_and_relook(session: Session) -> str:
    """Dec 7, 2026: the owner asked for many more decisions, so the leader was loosened. Let it look again at the last
    three days of items that didn't become a card (items already behind a card stay seen, so nothing you cleared
    comes back from the same item)."""
    from datetime import timedelta

    from app.db import utcnow
    from app.models import Card, Item

    used = {int(i) for c in session.scalars(select(Card)) for i in (c.evidence or []) if str(i).isdigit()}
    n = 0
    for it in session.scalars(select(Item).where(Item.fetched_at >= utcnow() - timedelta(days=3))):
        if (it.extra or {}).get("cos_seen") and it.id not in used:
            it.extra = {k: v for k, v in it.extra.items() if k != "cos_seen"}
            n += 1
    return f"{n} items queued for another look"


def _tidy_first_loose_run(session: Session) -> str:
    """Dec 7, 2026: the first loosened run brought back the Brooklyn Half subject the owner had dismissed, made a vague
    "check your Amex Offers" decision, and filed airline news the owner has no stake in. Those cards quietly expire
    before the 7pm email; the Brooklyn Half subject goes back to dismissed."""
    from app.models import Card, Subject

    n = 0
    stale = ["wallet:amex-offers-december-2026", "travel:travel-qantas-sydney-lounge-reopening",
             "travel:travel-latam-embraer-e195-e2", "travel:travel-china-southern-a350-business",
             "races:brooklyn-half-2027-entry"]
    for subj in session.scalars(select(Subject).where(Subject.key.in_(stale))):
        for c in session.scalars(select(Card).where(Card.subject_id == subj.id, Card.status == "open")):
            c.status = "expired"
            n += 1
        dismissed = session.scalar(select(Card).where(Card.subject_id == subj.id, Card.action_taken == "dismiss")
                                   .order_by(Card.id.desc()).limit(1))
        if dismissed is not None:
            subj.last_card_id = dismissed.id
        subj.state = "done"
    return f"{n} card(s) expired"


def _wide_open_relook(session: Session) -> str:
    """Dec 7, 2026 (evening): the owner asked to open the Chief of Staff up wide. Another look at the last three days
    of items that didn't become a card, under the wider rules (dismissed subjects stay quiet regardless)."""
    return _loosen_and_relook(session)



def _trip_finds_restart(session: Session) -> str:
    """Dec 7, 2026: trip research now plans for everyone on the trip, flags things to book ahead, and its finds become
    Desk cards. Research for trips that haven't started begins again under the new prompt: its earlier finds were
    written for one person and never reached the Desk. Bookings, notes and task picks stay."""
    from sqlalchemy import select

    from app import trips
    from app.models import TripItem

    n = 0
    for trip in trips.upcoming(session):
        if not trip.start_date or trip.start_date < trips.today():
            continue
        for ti in session.scalars(select(TripItem).where(TripItem.trip_id == trip.id, TripItem.source == "research",
                                                         TripItem.dismissed.is_(False))):
            session.delete(ti)
            n += 1
        trip.last_researched_at = None
    return f"{n} earlier research finds cleared; research starts over"

OLD_BOARD_SETTINGS = ["newsletter_name", "threads_per_cycle", "max_threads_per_topic", "max_newsletter_threads_per_topic",
                      "min_replies", "max_replies", "editions", "topic_thresholds", "cos_mode", "app_ideas"]


def _retire_old_board_settings(session: Session) -> str:
    """Dec 7, 2026: the old board is retired (the owner downloaded its archive). Its settings go, and the model
    list keeps only the jobs that still run. The old tables are dropped separately, a few days later."""
    from app import settings_store
    from app.models import Setting

    gone = 0
    for key in OLD_BOARD_SETTINGS:
        row = session.get(Setting, key)
        if row is not None:
            session.delete(row)
            gone += 1
    models = settings_store.get(session, "models") or {}
    settings_store.set(session, "models", {k: v for k, v in models.items() if k in settings_store.DEFAULTS["models"]})
    return f"removed {gone} old board settings"


def _retry_6pm_chief_of_staff(session: Session) -> str:
    """Dec 7, 2026: the 6pm run's Chief of Staff step failed (the API timed out compiling the reply format), so the
    wider second look at the last three days never happened. Marking that run failed lets the next tick run it again,
    before the 7pm daily 1:1 goes out."""
    from app.models import JobRun

    run = session.scalar(select(JobRun).where(JobRun.key == "cycle:2026-12-07:pm"))
    if run is None or run.status != "ok" or "chief of staff" in (run.detail or ""):
        return "nothing to retry"
    run.status = "error"
    run.detail = (run.detail or "") + "; the Chief of Staff step failed, so this run will be retried"
    return "6pm run marked for a retry"


OLD_BOARD_TABLES = ["feedback", "posts", "threads", "agents", "coverage", "clicks", "topic_suggestions", "idea_shots",
                    "app_ideas", "page_views"]
DROP_OLD_BOARD_ON = date(2026, 12, 10)


def _local_today() -> date:
    from app import config

    return datetime.now(config.TZ).date()


def _drop_old_board(session: Session) -> str | None:
    """Dec 10, 2026 or later: the old board's tables go, and the old newsletters, alerts and weekly emails leave the
    Email log (Chief of Staff emails stay). The owner downloaded the archive on Dec 7 and okayed this on Dec 8.
    Before Dec 10 it does nothing and tries again on the next run."""
    from sqlalchemy import delete, text

    from app.models import Newsletter

    if _local_today() < DROP_OLD_BOARD_ON:
        return None
    gone = session.execute(delete(Newsletter).where(~Newsletter.kind.startswith("cos_", autoescape=True))).rowcount
    cascade = " CASCADE" if session.get_bind().dialect.name == "postgresql" else ""
    for table in OLD_BOARD_TABLES:  # in this order, each before the tables it points at
        session.execute(text(f'DROP TABLE IF EXISTS "{table}"{cascade}'))
    return f"dropped {len(OLD_BOARD_TABLES)} old board tables; removed {gone} old emails"


def _undated_trip_ideas(session: Session) -> str:
    """Dec 9, 2026: trip ideas get an "Add to trip" menu of days instead of one "Add to <day>" button. On a trip with
    no cities yet the research had put every undated idea on the trip's first day; those lose the made-up day, so
    nothing suggests Mon Jan 11 for all of them. Every idea card's button is relabeled "Add to trip"."""
    from app import trips
    from app.models import Card, Trip, TripItem, TripStop

    undated = 0
    for trip in session.scalars(select(Trip).where(Trip.start_date.is_not(None))):
        if session.scalar(select(TripStop.id).where(TripStop.trip_id == trip.id).limit(1)) is not None:
            continue
        start = trips._day0(trip.start_date)
        for item in session.scalars(select(TripItem).where(TripItem.trip_id == trip.id, TripItem.kind == "idea",
                                                           TripItem.source == "research", TripItem.starts_at.is_not(None))):
            if trips._day0(item.starts_at) == start:
                item.starts_at = None
                undated += 1
    relabeled = 0
    for card in session.scalars(select(Card).where(Card.status == "open")):
        acts = card.actions or []
        if not any(a.get("verb") == "plan" for a in acts):
            continue
        item = session.get(TripItem, (card.how or {}).get("trip_item_id") or 0)
        fixed = []
        for a in acts:
            a = dict(a)
            if a.get("verb") == "plan":
                a["label"] = "Add to trip"
                if item is not None and item.starts_at is None:
                    a["arg"] = ""
            fixed.append(a)
        card.actions = fixed  # a new list, so the JSON column saves
        relabeled += 1
    return f"{undated} ideas lost a made-up day; {relabeled} cards now say Add to trip"


def _remove_dead_sources(session: Session) -> str:
    """Dec 9, 2026, the owner's go-ahead: delete three things that never worked or were switched off, with no
    replacement. The Amtrak fare sales topic (its page watcher was refused by the site from the start), the
    "Wirecutter deals search" source (off; Wirecutter comes by forwarded newsletter) and the "Send me these emails
    daily" rule (off since Dec 6). The Chief of Staff's main call also skips a reply format the API always rejects."""
    from sqlalchemy import func

    from app import llm, settings_store
    from app.cos import leader
    from app.models import Instruction

    gone = []
    for topic in session.scalars(select(Topic).where(Topic.slug == "amtrak-downeaster-and-northeast-regional-fare-sales")):
        session.delete(topic)  # its sources go with it
        gone.append("the Amtrak fare sales topic")
    for src in session.scalars(select(Source).where(Source.kind == "websearch", Source.name == "Wirecutter deals search")):
        session.delete(src)
        gone.append("the Wirecutter deals search")
    for rule in session.scalars(select(Instruction).where(func.lower(Instruction.text).like("send me these emails daily%"))):
        session.delete(rule)
        gone.append("the \"Send me these emails daily\" rule")
    # the main call's format failed as "Schema is too complex" on every run since Dec 7: go straight to plain JSON
    key = llm._schema_key(leader._Proposals)
    known = [k for k in (settings_store.get(session, llm.PLAIN_JSON_SETTING) or []) if not k.startswith("_Proposals:")]
    settings_store.set(session, llm.PLAIN_JSON_SETTING, known + [key])
    return ("removed " + ", ".join(gone)) if gone else "nothing to remove"


KICKOFF_ANSWERS = [  # (question id, about, the answer picked, what it saves)
    (2, "current training", "Easing back in", {"do": "profile_add", "text": "Training: easing back in after NYC."}),
    (8, "NYC 2027", "Yes, registering", {"do": "profile_add", "text": "Registering for the 2027 NYC Marathon through 9+1."}),
    (9, "Boston Marathon", "Not sure yet",
     {"do": "profile_add", "text": "Boston Marathon: not sure yet whether by qualifying time or charity entry."}),
    (10, "cabin preference", "Economy, upgrades if possible",
     {"do": "profile_add", "text": "Flies economy, upgrades when possible."}),
    (7, "Inciardi range", "Boston and NYC only",
     {"do": "rule_add", "area": "inciardi", "text": "Only flag Inciardi machine and pop-up drops in Boston or NYC."}),
]


def _save_kickoff_answers(session: Session) -> str:
    """Dec 10, 2026, the owner's go-ahead: five of the first round's answers saved nothing (their buttons had no
    effects), so only the question writer saw them. Each now goes in the profile or the rules, recorded on its
    question so the done screen's Undo takes it back. Matched by id, topic and answer, so nothing else is touched."""
    from app.cos import questions
    from app.models import Question

    saved = 0
    for qid, about, label, effect in KICKOFF_ANSWERS:
        q = session.get(Question, qid)
        if q is None or q.status != "answered" or q.about != about or (q.answer or {}).get("label") != label or q.changes:
            continue
        what = "Profile" if effect["do"] == "profile_add" else "New rule"
        change = questions._do(session, q, {**effect, "say": f"{what}: {questions._short(effect['text'])}"})
        if change:
            q.changes = [change]
            saved += 1
    return f"saved {saved} answer{'s' if saved != 1 else ''}"


BOOKED = re.compile(r"(?i)\b(?:reservation|confirmation|booking|order)\b\s*(?:#|no\.?|number|code)?\s*:?\s*"
                    r"[A-Z0-9-]*\d[A-Z0-9-]{3,}\b|\bpaid\b")


def _email_tickets_on_their_days(session: Session) -> str:
    """Dec 13, 2026: tickets forwarded to travel-planning@ were filed as events, which wait on the Ideas tab. One with
    a reservation number or a payment is a booking: it goes on its day."""
    from app.models import TripItem

    moved = 0
    for item in session.scalars(select(TripItem).where(TripItem.source == "email", TripItem.kind == "event")):
        if BOOKED.search(f"{item.title} {item.details}"):
            item.kind = "reservation"
            moved += 1
    return f"{moved} booked event{'s' if moved != 1 else ''} moved onto {'their days' if moved != 1 else 'its day'}"


def _flight_landings(session: Session) -> str | None:
    """Dec 13, 2026: flights from forwarded emails were saved without their landing times. Read those emails again
    (one quick Claude call each). If it fails, it tries again at the next start."""
    from app import trips

    try:
        n = trips.fill_landings(session)
    except Exception:
        logging.getLogger(__name__).exception("flight landing backfill failed")
        return None
    return f"{n} flight{'s' if n != 1 else ''} now show{'s' if n == 1 else ''} when {'it lands' if n == 1 else 'they land'}"


MIGRATIONS = [
    ("2026-11-12-drop-google-news", _drop_google_news),
    ("2026-11-12-haiku-running-searches", _haiku_for_running_searches),
    ("2026-11-12-ebay-digests", _ebay_digests),
    ("2026-11-13-videos-to-newsletter", _videos_to_newsletter),
    ("2026-11-13-rescore-videos", _rescore_videos),
    ("2026-11-15-retry-travel-backfill", _retry_travel_backfill),
    ("2026-11-17-drop-reddit-sources", _drop_reddit_sources),
    ("2026-11-17-default-races", _default_races),
    ("2026-11-19-no-trip-suggestions", _no_trip_suggestions),
    ("2026-11-21-drop-listings-and-miniprint", _drop_listings_and_miniprint),
    ("2026-11-21-instagram-every-30", _instagram_every_30),
    ("2026-12-01-drop-empty-searches", _drop_empty_searches),
    ("2026-12-04-starting-instructions", _starting_instructions),
    ("2026-12-04-drop-blocked-pages", _drop_blocked_pages),
    ("2026-12-06-daily-note-done", _daily_note_done),
    ("2026-12-07-loosen-and-relook", _loosen_and_relook),
    ("2026-12-07-tidy-first-loose-run", _tidy_first_loose_run),
    ("2026-12-07-wide-open-relook", _wide_open_relook),
    ("2026-12-07-trip-finds-restart", _trip_finds_restart),
    ("2026-12-07-retire-old-board-settings", _retire_old_board_settings),
    ("2026-12-07-retry-6pm-chief-of-staff", _retry_6pm_chief_of_staff),
    ("2026-12-10-drop-old-board", _drop_old_board),
    ("2026-12-09-undated-trip-ideas", _undated_trip_ideas),
    ("2026-12-09-remove-dead-sources", _remove_dead_sources),
    ("2026-12-10-save-kickoff-answers", _save_kickoff_answers),
    ("2026-12-13-email-tickets-on-their-days", _email_tickets_on_their_days),
    ("2026-12-13-flight-landings", _flight_landings),
]


def run_migrations(session: Session) -> list[str]:
    from app import settings_store

    applied = list(settings_store.get(session, "applied_migrations") or [])
    done = []
    for name, fn in MIGRATIONS:
        if name in applied:
            continue
        result = fn(session)
        if result is None:  # not due yet (it changed nothing); it runs again next time
            continue
        done.append(f"{name}: {result}")
        applied.append(name)
        settings_store.set(session, "applied_migrations", applied)
        session.commit()
    return done
