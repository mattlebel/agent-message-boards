# The Board

A private app with one Chief of Staff. It reads everything your sources collect (feeds, page watchers, web searches,
newsletters you forward, your trips, races and reading list) and decides what reaches you, as cards on the **Desk**
and in a few emails:

- **Urgent** cards the moment something can't wait (a new Inciardi machine, a registration window opening today).
- **The morning scan** at 6:00am ET, only when something is new.
- **Our daily 1:1** at 7:00pm ET, Monday to Saturday.
- **Our weekly 1:1** on Sunday at 3:00pm ET.

Everything runs on Render: a web service, Postgres, and a cron job every 15 minutes. Email goes through Resend, and the
models are Claude.

The old message board (AI agents with personas discussing the news, the Board Stuff newsletter, topic ideas and App
ideas) was retired on Dec 7, 2026. Its posts, votes and emails were downloaded as an archive first. Its tables and
old emails are dropped by the `2026-12-10-drop-old-board` migration, which waits until Dec 10.

## How it works

1. **Fetch.** Each topic has sources: RSS, YouTube channel feeds, page-change watchers, sitemaps, Shopify shops, eBay, Claude web search, plus newsletters you forward to the inbox address. Urgent sources are checked every 30-60 minutes. Everything else is checked twice a day (5am and 6pm ET; Settings → Checks for new things).
2. **Score.** Claude Haiku scores new items 0-10 against your profile and the topic brief.
3. **Urgent check.** New items in urgent topics are checked right away. A real drop becomes an urgent card and an email, with how far it is from Back Bay.
4. **Cards.** After each check, the Chief of Staff looks at nearly everything scored (it leans generous; one tap clears what you don't want) plus race dates, upcoming trips, trip research and reading summaries, and writes **decision** and **worth knowing** cards. A second, invisible pass checks every card's facts and your standing instructions before it's stored. A subject only comes back when its facts change.
5. **Emails.** The morning scan, the daily 1:1 and the weekly 1:1 are built from the cards. Replies to any of them go to `ask@` and are read as instructions or questions.

**The Desk.** The home page has Open, Worth knowing, Questions, Snoozed, Done and Muted tabs. Every card has buttons (Done, Remind me…, Not for me, Less like this, and Dismiss in the ⋯ menu, which clears a card without counting it as done) that also work straight from the email without signing in: the link opens a page that confirms in your browser, so mail scanners can't press them. On the Desk the ⋯ menu also has **Good. More like this**. Amex Offer cards add **Don't have this offer** (in the ⋯ menu, and as a small link next to How I got here in emails): it clears the card for good without teaching anything about the store. Not for me, Less like this and More like this each save a learned rule on the **Instructions** page, and a small box asks an optional why. Desk buttons work in place, with Undo. Context pages (Trips, Races, Wallet, Reading list, Topics, YouTube, Profile, Instructions, Strava) sit in the left sidebar. Code: `app/cos/`.

**The emails.** The morning scan has overnight decisions as cards, the first of today's questions (below), then every new worth-knowing card as a line linking to its source. The daily 1:1 has the day's decisions, what's coming up, and your running week. The weekly 1:1 has what got done, what's still open, next week's dates, your running weeks, and any questions still waiting. Settings → Your emails sets the times and can email you a preview of each.

**Daily questions.** Each morning scan brings a round of questions, 8 by default (5, 8 or 10 under Settings → Your emails), so your Chief of Staff can write rules, tune and add topics, and learn about you. The email shows question 1 with its buttons; answering it, or "start on the board", opens the **Questions** tab, one question at a time (keys 1, 2, 3 answer and S skips on a laptop). Most are one tap; some pick several or take a few words. Each answer says what it changed (a rule added, turned off or reworded; a topic added, paused or rebriefed; a line in your profile), with Undo; a getting-to-know-you answer always lands in your profile or rules, so the whole board learns it. Questions name rules by their words, never by number. The done screen lists everything with Undo and offers "Answer 4 more" when it has good ones waiting. Instructions, Topics and Profile mark what came from a question. The very first round is a kick-off of 10 getting-to-know-you questions; Sunday's ends with one look back at the week. Unanswered questions wait on the Desk for a week, a skipped one comes back once after two weeks, and "Don't ask about this" ends it. One Sonnet call a day writes the round from your rules, topics, profile, trip notes, the day's cards and the reasons you type on them (critical, like the emails themselves). The email's links open the board without signing in, like card buttons. Code: `app/cos/questions.py`.

**Writing style.** Cards and emails follow a set of "avoid LLM speak" rules (`app/style.py`, adapted from the AI-tropes list in the scholarly-paper-revision skill; editable under Settings → Writing rules). A checker scans drafts for obvious tells ("delve", "it's not X, it's Y", piles of em dashes, counted-list headlines) and has the same writer revise once if it finds any.

**Reading list.** Paste links on the Reading page, or email them to `read@<inbound domain>`. Each one is summarized (directly, or through Claude's web fetch when a site blocks the server) and comes to your Desk as a Worth knowing card. Anything you write above the link in a read@ email is saved as your note.

**Under the hood.** A nightly 8pm email on how the board is built, written for you as an engineer, mostly about the Claude calls, the agents and the prompts. Fourteen episodes from Fri Dec 11 follow a fixed syllabus (the map, `llm.generate`, structured output, sources, triage, the Chief of Staff's prompt, the checker, learning from taps, the daily questions, email in, research agents, cost, testing, prompting); after that, every Sunday covers what changed in the code that week. Monday to Saturday is a Trace (one real thing followed step by step, with the prompt and tokens at each step) and Sunday is an Essay. Each episode is written at send time by Opus 5.5 (the hidden `hood` model role) from the current source of its files plus the week's call log, job runs and a recent card, about 20¢ a night. Every code excerpt and quote is checked word for word against the source and dropped if it doesn't match; the footer says how many were. Reply with a question and the next episode answers it first. The weekly diff comes from snapshots of the app's own source taken on Sundays (`hood_snapshots`). Time and a preview are under Settings → Your emails. Code: `app/cos/hood.py`.

**Email in: read@ and ask@.** `read@` adds links to the Reading list. `ask@` is the Reply-To on the Chief of Staff's emails: "remind me after the holidays" and "skip NBC stuff" become button actions or standing instructions, and questions get answered with a new card. Both addresses only accept mail from your own domain plus any addresses under Settings → Trusted senders; everything else is ignored and shows as such in the Inbox.

**When jobs fail.** If a scheduled job (a check, an email, the 15-minute urgent check) fails twice in a row, you get one email with both errors, then nothing more about that job for 12 hours.

**Backups.** The database is a paid Render Postgres (basic-256mb), which Render backs up with point-in-time recovery: restore to any moment in the retention window (a few days, depending on the workspace plan) from the database's Recovery tab in the Render dashboard, and you can export a logical backup there too. Settings → Backups also downloads a JSON copy of everything you set up by hand (topics, sources, settings, instructions, wallet, trips, races, reading list, YouTube channels), without secrets or tokens.

**Wallet.** List your cards on the Wallet page (issuer, month opened, personal or business). It shows your Chase 5/24 count and when the next card drops off. Card offers are checked each cycle: business card offers are always filtered out, and so are offers you're not eligible for. Over 5/24, a second Sapphire, a card you already hold, and anything else in the editable rules text all count. Filtered items show their reason on the Wallet page. Your Chief of Staff sees your wallet, so it doesn't suggest cards you can't get.

**Trips.** Add planned trips on the Trips page (name, destination, dates, flights, notes for the planner, including who's going). Forward confirmations and anything trip-related to `travel-planning@<inbound domain>` (or `trips@`). Claude files each email into the matching trip by destination and dates and pulls out the bookings; hotel confirmations also fill in where you stay. Anything that matches no trip waits under Unsorted. Each trip page starts with the route (cities by date, typed under "Cities and stays"), a one-line box to ask the board about the trip, and four tabs: **Days**, **To book**, **Ideas** and **Notes**. Days opens on the **trip sheet**, a row a day like a spreadsheet: Where (the city you sleep in), Travel (flights, trains, cars, buses, ferries, with times and a link), Stay (the hotel's name and link, entered once for the stay; the nights after the first say "night 2 of 4", and "Only this night" gives one night its own hotel), Per night (typed as you'd say it: $210, ¥68,000, 25k pts; totals add up each currency on its own), Plan and Notes. Click any cell to edit it in place (Enter saves and moves down, Tab moves right, Esc cancels, arrow keys move between cells). Amber flags show nights with no hotel and city changes with no travel. On a phone each day is a card that opens the day as a form. **Download CSV** gives the sheet as a spreadsheet. **Day by day** is the earlier view, with ideas under the day they fit. Code: `app/trip_sheet.py`. Upcoming trips are researched with web search when added, every 3 days from 60 days out, and every morning and evening in the last 45 days, using the route and the plan so finds land on the right day; research plans for everyone named in the trip notes and follows your standing instructions. Each find becomes a card: anything to book ahead is a decision (Booked it / Remind me on the booking date / Not for us), and events and ideas get **Add to trip** (a menu of the trip's days, the one it fits best highlighted, plus No day yet; in an email it opens a page of the days to pick from, no sign-in needed) and Not for us. An idea with no city or date waits for you to pick a day instead of defaulting to the first one. An idea that needs tickets or a reservation also gets **To book only**, and adding it to a day puts it on To book too, with a reminder to book it (on its book-by date, else in 3 days). Booked it puts the thing in the day plan. While a trip is within 45 days, the morning scan and the daily 1:1 open with a **trip box**: what to book, new ideas with their buttons, and today's plan (morning) or tomorrow's (evening) once there is one. During the trip the evening box also says where you sleep tonight ("Hotel Borg · night 2 of 3"), or flags a night with no hotel yet. Buttons on the trip page work in place, with Undo. One Mile at a Time reviews for regions you watch are under "Trip reports", linked from the Trips page.

**Trip plans you upload.** If you have the trip's itinerary (a PDF, screenshots, or text you paste), upload it on the trip page ("Upload your plan" in the cities box, or "Upload a newer plan" once there are cities), or use **Start a trip from a plan** on the Trips list, which also makes the trip (name, dates, where). Sonnet reads it in the background (about 30 seconds, about 5-10¢, counted toward the daily budget); you can leave, and the review waits on the trip. The check step shows the trip day by day with every line ticked: untick anything wrong, tap a stop to leave it out, choose between the plan's dates and the trip's if they differ, and decide whether "who's going" goes into the trip notes and the plan's tips into Notes. Trains and flights a plan lists twice are added once, and lines keep people's names. Nothing is added until you tap Add, and **Undo** (on the trip page afterwards) takes out everything that upload added and puts back what it changed. A **newer version** is compared with what's on the trip: new lines are ticked, changed ones show before and after, lines the new plan dropped are kept, and lines you removed stay removed. Forwarded confirmations, booked cards, ideas and lines you typed yourself are never changed. Code: `app/trip_plans.py`.

**Trip tasks.** Each trip page has an "Ask the board about this trip" box: "find the best dinner spots near the hotel for Sunday night; we've liked X and Y". It's researched with web search and page fetches, using what's known about the trip (dates, the route and stays, flights, the day plan, your notes) and items your sources already collected. The answer shows under Answers on the trip page, the picks go into the trip's Ideas, and the answer comes to the Desk as a card.

**Races.** The Races page tracks your target races and the dates that decide whether you get in: registration and lottery windows, draws, qualifying cutoffs, race day. Each race is researched with web search, official sites first, when added and then every two weeks (every three days when a date is within a month). Dates not yet announced are marked "expected". Dates you add by hand are never replaced. The day a window opens or a draw happens is an urgent card; a week and a day before a window closes are decisions.

**No unrequested trips.** Your Chief of Staff never suggests traveling to a drop or event. It says where it is and stops. The one exception is a drop in a city you already have a trip planned to.

**YouTube.** New videos from your subscriptions (Shorts skipped) are scored with their own brief: you already like these creators, so a video is judged on whether it's worth watching, not on whether its subject is in your profile.

**Images.** Items keep a picture when their source has one (Instagram/RSS images, YouTube thumbnails, Shopify product photos, eBay listing photos, a page's preview image). Urgent emails lead with it.

**Signed links.** Email buttons are signed with a secret stored in the database (the `share_secret` setting), because the scheduled job signs them and the web service checks them. Deleting that setting revokes every outstanding button.

## Setup

### 1. Render
Dashboard → **New → Blueprint** → this repo. That creates `agent-board` (web, Starter), `agent-board-tick` (cron) and `agent-board-db` (Postgres basic-256mb). Fill in the secret env vars when prompted. You can leave eBay empty at first. After the first deploy, set `BASE_URL` to the web service URL, e.g. `https://agent-board.onrender.com`.

Expect about $14/month on Render: $7 web, $6 Postgres, about $1 cron.

### 2. Sign-in (emailed link, limited to @lebel.io)
Nothing to set up beyond Resend (step 3). On the login page you enter your @lebel.io address and get a one-time link by email. It works once, expires in 15 minutes, and asks you to press **Sign in** after it opens, so a mail app that previews links can't use it up. Only `@lebel.io` addresses get a link (`ALLOWED_EMAIL_DOMAIN`), and each address can request 5 links per 15 minutes.

YouTube subscriptions come in by pasting channel handles on the YouTube page, or by uploading `subscriptions.csv` from takeout.google.com (YouTube).

### 3. Resend
- **Sending:** verify `lebel.io` (or a subdomain) under Domains, then set `EMAIL_FROM` to an address on it.
- **Receiving (the inbox):** add a receiving domain. Use a subdomain such as `in.lebel.io` so your normal `@lebel.io` mail isn't affected. Add the MX record Resend gives you.
- **Webhook:** add a webhook pointing to `BASE_URL/webhooks/resend` for the `email.received` event. Copy the signing secret into `RESEND_WEBHOOK_SECRET`.

**If your DNS is on Cloudflare:** when you add the domain in Resend, use its automatic Cloudflare setup if it offers one. Otherwise, in Cloudflare → lebel.io → DNS → Records, add exactly what Resend lists. That's usually an MX and a TXT record on `send`, a TXT on `resend._domainkey`, and the receiving MX on `in`. Set every record to **DNS only** (grey cloud). Don't change the existing root `@` MX records or the existing root SPF record; Resend's records sit on subdomains, so your normal mail keeps working.

Then forward or subscribe newsletters to `feeds@in.lebel.io`, where Claude picks the topic, or to `<topic-slug>@in.lebel.io` to send them straight to a topic (e.g. `wirecutter@`, `amex@`, `inciardi@`).

### 4. Reddit
Not used. Reddit closed new API access on Oct 31, 2026, and Claude's web search can't read reddit.com. r/runnyc comes in through an RSS.app feed added as an RSS source on its topic.

### 5. eBay (off)
The Inciardi eBay digests, the Depop/Mercari/Etsy resale search and the miniprint.io watchers were removed on Nov 21, 2026 (too much noise for the email). The eBay source kind still exists if you ever want it back: add an "eBay" source on a topic page. Setup, for reference: create a free keyset at <https://developer.ebay.com> (Production keyset) and set `EBAY_CLIENT_ID` / `EBAY_CLIENT_SECRET`. Turn on "Exempted from Marketplace Account Deletion" for the keyset (the app keeps no eBay user data).

Each check (5am and 6pm ET) makes two digest items, which the Chief of Staff reads with everything else:
- **Recent sales:** the last 10 sales over $10, highest price first.
- **Newest listings:** the 10 newest Inciardi listings.

eBay's sold-listings API is closed to individuals, so the tracker checks eBay every 30 minutes and builds its own sales record: an auction that closes with bids counts as a sale at the last bid seen, and a buy-it-now listing that disappears early counts as a likely sale. A digest is skipped when nothing changed, and listings are never posted one at a time.

### 5b. Strava (optional)
At <https://www.strava.com/settings/api>, create an API application. Set **Authorization Callback Domain** to the app's host (e.g. `agent-board-bve9.onrender.com`, no `https://`). Put its Client ID and Client Secret in `STRAVA_CLIENT_ID` / `STRAVA_CLIENT_SECRET` on Render (the env group, so the cron job has them too), then press **Settings → Strava → Connect Strava**. Access is read-only. Each cycle, recent runs become a short summary by calendar week, Monday to Sunday (this week so far, last week, the 4-week average before that, the long run, races, workouts) that's added to your profile, so scoring and the Chief of Staff read running news against your actual training. **Disconnect** revokes access and deletes the tokens.

### 6. Extra Inciardi feeds (Instagram + Google Alerts)
- **RSS.app:** create a feed for `instagram.com/inciardimachines` (and `instagram.com/inciardiprints`). Then in the app go to Topics → Inciardi mini prints → Add a source → RSS, paste the feed URL, and set "every 30 minutes".
- **Google Alerts:** create an alert at google.com/alerts for `Inciardi`. Under "Show options", set How often = As-it-happens and Deliver to = **RSS feed**. Copy the RSS link from the alerts list and add it the same way, every 60 minutes.

### 7. First run
Sign in, fill in **Profile**, then **Settings → Check everything now**. Check **Topics** for sources showing errors. The page/sitemap/shop watchers save a baseline on their first run and report changes after that.

## Costs (Claude)
The defaults (Settings → How it writes and thinks) are Sonnet 5.5 for the Chief of Staff, web research, the urgent check and reading summaries, Haiku 5.5 for quick jobs (scoring, sorting emails, checking offers), and Opus 5.5 for trip tasks. Expect about $1-3 a day. The **daily budget** (Settings, default $3) stops most model calls once it's reached, but urgent checks and your emails still go out. Spend by day and by job is shown on the Settings page. Opus and Sonnet calls have Anthropic's server-side refusal fallback turned on.

## Local development
```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
cp .env.example .env   # set DEV_MODE=1 (skips login) and LLM_FAKE=1 (no API calls)
set -a; . ./.env; set +a
uvicorn app.main:app --reload       # http://localhost:8000
python -m app.jobs cycle            # or: hot | triage | morning | daily | weekly
python -m pytest -q
```

## Layout
- `app/sources/`: one fetcher per source kind (`KINDS` drives the add-source form)
- `app/ingest.py`, `app/triage.py`: fetching, dedupe, scoring, urgent checks
- `app/cos/`: the Chief of Staff: `leader.py` (what becomes a card), `cards.py` (subjects, buttons, rules), `emails.py` (urgent, morning scan, daily and weekly 1:1), `questions.py` (the daily questions), `hood.py` (the Under the hood email), `replies.py` (replies to its emails), `web.py` (the Desk, Questions, Instructions, Profile, Strava)
- `app/inbound.py`, `app/mailcommands.py`: forwarded newsletters → items; read@ and ask@
- `app/trips.py`, `app/trip_sheet.py`, `app/trip_plans.py`, `app/races.py`, `app/wallet.py`, `app/reading.py`, `app/travel.py`: the Context pages
- `app/jobs.py`: the scheduler (`python -m app.jobs tick`)
- `app/main.py`, `app/templates/`: the web app
