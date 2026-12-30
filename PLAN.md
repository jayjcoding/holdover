# Plan: the missing events

Status: written with Claude before any code. Later changes are marked *in italics*. What was really built is in [ARCHITECTURE.md](ARCHITECTURE.md).
Working name: **Holdover** (events are held over until your app is back). Rename freely.

How to review this: Section 2 records what is decided and what is still open. Assumptions are numbered `A1…`, edge cases `E1…`, so you can reply "A7 no, E12 cut".

---

## 1. The problem, and what we are building

**What went wrong for Riya.** Her server was the only place events could land. When it was down, whether an event survived depended on who sent it:

| Sender | Gives up waiting after | Retries by itself | Getting events back later |
|---|---|---|---|
| Stripe | not checked | Up to 3 days, exponential backoff | Dashboard resend up to 15 days, CLI and List Events API up to 30 days |
| Shopify | 5 s | 8 times over 4 hours. Then deletes subscriptions that were created through the Admin API | Community advice is to rebuild state from the API |
| GitHub | 10 s | **Never** | Manual or API redelivery, past 3 days only |

So a 20-minute outage probably heals itself for Stripe and Shopify, and permanently loses GitHub events unless someone notices within 3 days. Nothing tells her which case she is in.

**Her real question** is not "which HTTP requests failed?" It is: *who is affected, is it fixed, and do I need to do anything?*

**The product.** A service that sits between senders and her apps. It writes each event down before saying "received", delivers it to each app independently, holds events while an app is down, drains them when it returns, and reports the outage as one incident with affected customers instead of 300 failed rows.

**The promise, worded so that it is true:** *if we answered 200, the event is stored, and it will be delivered or you will be told.*

### What existing products get wrong (a view to test)
- They are organised around events, queues and connections. Riya thinks in outages and customers.
- Hookdeck's free plan keeps events for 3 days. An outage on Friday night is nearly gone by Monday.
- Late delivery can break signature checks (Section 6.4). I have not seen this explained prominently, but have not checked thoroughly.

Most comparison pages I found are written by Hookdeck or Svix about each other. **You should spend a little time in Hookdeck's free plan and Svix yourself** before PRODUCT.md. It asks for your view, and the follow-up call will test it.

---

## 2. Decisions

| # | Decision | Status |
|---|---|---|
| D1 | **Host: one free Render web service, kept awake by an outside pinger.** Section 6.6 has the limits, and what we would use at scale | Decided by you, against my Fly.io suggestion. A true example for PROMPTS.md |
| D2 | **Database: Supabase free Postgres.** Neon's monthly compute allowance would run out under an always-polling worker, and Render's free Postgres expires after 30 days | Assumed, since you did not object |
| D3 | **Extra feature: customer impact, with the extent of damage per customer and a High / Medium / Low rating** (Section 5) | Decided. The rating is your addition |
| D4 | **Sign-in: private workspace link, no accounts.** Proper sign-in later | Decided. I read "basic auth" as "keep it simple". Say so if you meant a username and password prompt |
| D5 | **Frontend: Jinja + HTMX + hand-written CSS** | Decided |
| D6 | **Alerts: in-app, browser push notifications, and a Slack/Discord webhook.** No email, because there is no domain | Decided. Push needs no domain of our own |
| D7 | **Look: healthy is plain ink, colour only when something waits or needs her** | Decided |
| D8 | Product name, public or private repo, and the date you received the brief | **Open** |

**On "beautify later":** the technology stays basic, but the design pass stays inside this build (step 3). Design is 25% of the score, and the brief marks down default-looking work.

---

## 3. Assumptions

**Product**
- A1. One user per workspace. No teams, roles or billing (the brief allows this).
- A2. Volume is a small shop: up to a few thousand events a day, bursts of 100 in 10 s. We test 1,000 in 10 s for headroom.
- A3. Riya can change the webhook URL in Stripe, Shopify and GitHub, and give us each signing secret.
- A4. Her apps receive events by public HTTPS POST. No private networks or tunnels.
- A5. An app's 2xx means it accepted the event. We cannot know if it then processed it properly, and the UI never claims so.
- A6. Events missed *before* she installs this are out of scope. We only protect what passes through us.

**Behaviour**
- A7. Delivery is **at least once**. Duplicates are possible and documented. Exactly-once over HTTP is not achievable without the receiver's help.
- A8. **Order is not guaranteed.** Stripe does not guarantee it either, and strict order would let one bad event block all others.
- A9. Body bytes are forwarded unchanged. No transformations.
- A10. *Changed in step 6.* Delivered events are kept 14 days and others 30. Keeping undelivered ones for ever would let one abandoned workspace fill a 500 MB database. They are never deleted early to make room: a full workspace refuses new events and says so.
- A11. *Changed in step 6.* Maximum body is 5 MB, not GitHub's 25. Ten large requests at once would not fit in 512 MB of memory, and a few hundred would fill the database.

**Assignment**
- A12. All data is made up. Sample customers use `example.com` addresses.
- A13. Building our own delivery engine on Postgres is "the core". We use no job-runner library, though the brief permits one.
- A14. The app must stay up 14 days after submission, so quotas must last that long unattended.
- A16. This is the only free service in its Render workspace. One always-on service uses up to 744 of the 750 free hours a month, so a second would get both suspended.
- A15. A reviewer may post 100 *identical, unsigned* bodies from a script. All 100 must be recorded (see E8).

---

## 4. Scope

**P0, must work end to end**
1. Receive, verify, store, fan out
2. Delivery worker: retries, timeouts, crash recovery, isolation between apps
3. App-down detection, holding, automatic drain
4. Event list, event detail with every attempt, search and filters
5. Recover one or many
6. Incidents, with one alert per incident by push or webhook, plus an all-clear
7. Customer impact with High / Medium / Low, and customer lookup
8. Sandbox: send samples, control two sample apps
9. Phone layout, keyboard use, loading, empty and error states

**P1, if P0 is solid**
- Dark mode (she may well read this at 3 a.m.)
- "Newer events exist for this order" warning before recovering
- Send past events to a newly added app
- Per-app event type filters
- Changing how serious a given event type is

**Cut, with reasons for PRODUCT.md**

| Idea | Why not now |
|---|---|
| Asking Stripe/Shopify "what did you send that we never saw?" | Most valuable next step, because it covers *our* downtime. Needs real API keys, so a reviewer could not try it |
| "This source has gone quiet" alert | Real value, but naive thresholds cry wolf for a small shop |
| AI root-cause summaries | Guessing during an outage costs trust. The facts are short enough to read |
| Payload transformations | Adds a new way to break events |
| Strict ordering | One bad event would block the rest |
| Local disk buffer for when our database is down | Second source of truth. We return 503 instead (E1) |
| Charts dashboard | No question Riya has is answered by one |

---

## 5. The extra feature: who was affected, and how badly

At arrival we read a few known fields per sender: customer email, name, order or payment ID, amount, currency.

- **On an incident:** customers listed worst first, each with the damage in one line.
- **As a search:** type the email address from the complaint and see that person's Stripe and Shopify events on one timeline, including when each reached each app.

**How it was chosen:** of the three things the brief says Riya does not know, two are asked for (which events, how to get them back). "How many customers are affected" is in the story but missing from the requirements.

### 5.1 Extent of damage, per customer
What is stuck, how much money is involved, which app is missing it, how late it is, and where it stands: *waiting*, *gave up*, or *arrived late*.

> **High** · Maya Iyer · Paid 84.00 USD at 02:14. Storefront still does not have it, 6 h 10 m later.
> **Medium** · Tom Reyes · Cancelled order #1038. Storefront has not been told.
> **Low** · Ana Silva · Paid 20.00 USD. Arrived 19 minutes late. Nothing to do.

### 5.2 High, Medium, Low

| Level | Rule |
|---|---|
| **High** | They paid, and an app has been without that event for over 15 minutes or we gave up on it. Also a refund or dispute we gave up on |
| **Medium** | An order change, cancellation, refund or failed payment has not arrived. Or a payment waiting under 15 minutes, or one that arrived over an hour late |
| **Low** | Everything has arrived, less than an hour late. Or the event names no customer, such as a code push |

- **Fixed rules, not AI or a score.** Each rating shows its reason, so she can disagree with it.
- **It describes harm now.** Ratings fall as events arrive. The incident also remembers its worst point: "Was High. Now sorted."
- **An incident takes its worst customer's level,** and shows the split: "3 High, 5 Medium, 4 Low".
- **Within a level:** gave up first, then longest wait. Money is shown but does not rank people, because amounts in different currencies cannot be compared and a small order still matters to its buyer.
- **Unknown event types are Medium,** labelled "we don't know this event type". Never quietly Low.
- **It also decides how loudly we alert** (Section 6.5).

### 5.3 Where it can mislead, so handled on purpose
- Some events have no customer (GitHub, some Stripe types). Say "at least 12 customers; 5 events name nobody".
- One purchase produces several events (payment intent, charge, checkout, Shopify order). **Never sum amounts across events.** Show amounts per payment, grouped by payment ID.
- Never add different currencies. Respect zero-decimal currencies such as JPY.
- Match people by lower-cased email only, never by name.
- Extraction failure must never block storing the event. It runs guarded, and a miss leaves the fields empty.
- "Arrived" means the app answered 2xx, not that the order was fulfilled (A5). The wording says "arrived", never "resolved".

---

## 6. System design

```
 Stripe ─┐                 ┌──────────── web ────────────┐
 Shopify ┼─ POST /in/{key} │ read bytes → verify → store │── 200 only after commit
 GitHub ─┘                 └──────────────┬──────────────┘
                                          │ one transaction:
                                          │ event + one delivery per app
                                          ▼
                                 ┌─── Postgres ───┐
                                 │ also the queue │
                                 └───────┬────────┘
                    ┌──────────── worker ┴───────────┐
                    │ lane: Storefront │ lane: Ledger│   separate limits
                    └────────┬─────────┴──────┬──────┘
                             ▼                ▼
                        app is down       app is fine
                        (events held)     (unaffected)
```

**Stack:** Python 3.13, FastAPI, psycopg 3 with plain SQL, httpx, Jinja + HTMX, uv, pytest against real Postgres in Docker, Playwright for a few end-to-end checks.
Plain SQL, because the correctness lives in a few queries that should be readable in the live call.
Postgres as the queue, because storing the event and queueing its deliveries can then be **one transaction**. With a separate queue, a crash between the two loses events.

### 6.1 Receiving
1. Look up the source by its unguessable URL key.
2. Read raw bytes with a size limit. Never re-serialise.
3. Verify the signature over those raw bytes.
4. In one transaction: insert the event, plus one delivery row per connected app.
5. Commit, **then** answer 200 with the event ID.

No outbound calls happen in this path, so we stay well under Shopify's 5 s.

### 6.2 Data model

| Table | Holds |
|---|---|
| `workspaces` | hashed access token, created, last seen |
| `sources` | kind (stripe, shopify, github, generic), URL key, encrypted secret, paused |
| `destinations` | name, URL, timeout, concurrency limit, health (`ok`/`down`/`paused`), down since, next check |
| `routes` | source → destination |
| `events` | source, sender's ID, type, received at, raw headers, raw body (`bytea`), customer/order/payment fields, duplicate count. Unique on (source, sender's ID) |
| `deliveries` | event × destination, state, attempt count, next attempt, lease token and expiry, incident. Unique on (event, destination) |
| `attempts` | one row per try: URL used, trigger (auto, check, manual), started, duration, outcome, status, response headers and body (first 16 KB) |
| `incidents` | destination or source, kind, first failure, opened, recovered, alerted, worst level reached |
| `recoveries` | a bulk action: filter used, count, progress, cancelled |
| `rejections` | requests we refused, reason, and body when quarantined |
| `alerts` | outbox: channel, message, state, tries |
| `push_subscriptions` | one per browser that allowed notifications |
| `heartbeats` | last sign of life from the worker |

Delivery states: `pending → sending → delivered`, or back to `pending`, or `gave_up`, or `cancelled`. "Held" is not a stored state. It means *pending while the app is down*, so the two cannot disagree.

### 6.3 Delivering
- **Lanes.** Each app has its own loop and concurrency limit (default 5). A slow app can fill only its own lane.
- **Claiming.** `SELECT … FOR UPDATE SKIP LOCKED`, set a lease, and write the attempt row as `started`, all committed *before* the HTTP call.
- **Finishing.** Update only if our lease token still matches. A late 2xx still marks the event delivered.
- **Reaper.** Expired leases go back to `pending`; the attempt is marked `interrupted, outcome unknown`.
- **Time.** Always the database clock, never the machine's.

**Classifying a result**

| Result | Meaning | Action |
|---|---|---|
| 2xx | Accepted | Done |
| Connection refused, DNS or TLS error, 5xx, 408, and any 4xx not listed below | App may be down. A broken deploy answers 404 to everything, an expired key 401 | Retry, count towards "down" |
| Timeout (10 s default, 30 s max, total not per read) | **Unknown**: the app may have processed it | Retry, count towards "down", say so in the UI |
| 429 or 503 with `Retry-After` | Asked to slow down | Wait as told, max 1 hour, halve concurrency |
| 400, 409, 413, 415, 422 | App is up but refuses *this event* | 3 tries, then tell her. Does not count towards "down" |
| 3xx | Wrong URL | Not followed, counts towards "down". "Your app redirected us to X. Update the URL" |

**Retry schedule** (with jitter): 10 s, 30 s, 1 m, 2 m, 5 m, 5 m, 5 m, 10 m, 15 m, 30 m, 1 h, 2 h, 4 h, 8 h. That is 15 tries over about 16 hours, then `gave_up` and an alert.

**When an app is down**
- *Trigger:* 5 failures in a row across at least 3 different events, with no success between. One poisonous event can never mark an app down.
- *While down:* stop sending everything. Try **one** held event every 30 s for 10 minutes, then every minute, easing to every 5 minutes. These checks do not use up the event's tries. Rotate which event is used, so a bad one cannot keep the lane shut.
- *On first success:* release all held events, oldest first, starting at 1 at a time and rising with each success. A recovering app is not flattened by its own backlog.

This makes a 20-minute outage recover within about a minute of the app's return, instead of waiting out each event's backoff.

### 6.4 Signatures on late delivery
Stripe signs a timestamp, and its libraries reject anything older than 5 minutes by default. If we hold an event for 20 minutes and forward the original header, **Riya's own code rejects it**, and recovery fails for a confusing reason.

- For Stripe sources we create a fresh `Stripe-Signature` with the same secret at each attempt, so her existing check passes unchanged. The original is kept and shown.
- Shopify and GitHub signatures cover only the body, so they pass through as is.
- We add `Holdover-Event-Id` (stable across tries, for de-duplication) and `Holdover-Attempt`.

### 6.5 Telling Riya
- One **incident** per app per outage, however many events it holds.
- Alert when an app has been down 10 minutes, or 5 if somebody has paid and is waiting (sandbox apps: 1 minute, stated on screen). *Changed while building: "5 if any customer is at High" could hardly ever happen, because a payment only becomes High after 15 minutes.* Also when any event gives up, or when a source's signatures start failing.
- **Push notifications** reach her laptop or phone with the site closed. We ask only after she taps "Notify me". On iPhone she must first add the site to her Home Screen, so we show those steps there.
- Lock-screen text has counts, never names: "Storefront is down. 3 customers at High. Events are safe."
- Short outages that heal send no alert, but stay on the home page as a finished incident.
- Always send an all-clear.
- Alerts are written in the same transaction as the incident and retried. If the channel fails, a banner says so.

### 6.6 Hosting: the prototype, and what we would run at scale

Web and worker stay **separate processes** with a small supervisor, inside one Render container. If the worker crashes, receiving continues and the worker is restarted. Splitting them later is a hosting change, not a rewrite.

**What the free setup costs us, stated in the README**
- Render sleeps a free service after 15 minutes without traffic and takes about a minute to wake. An outside pinger calls `/healthz` every 5 minutes, so it can miss two and still be fine.
- Render may restart free services at any time. Accepted events are safe in Postgres. Requests arriving during the gap get no 200, so Stripe and Shopify retry, **and GitHub events in that gap are lost**.
- Web and worker share 512 MB and a small slice of CPU (0.1, by Render's articles).

| Part | Prototype | At scale |
|---|---|---|
| Receiving | One free instance that can sleep | At least two always-on instances behind a load balancer |
| Worker | Same container | Own machines, lanes shared between them |
| Database | Supabase free, 500 MB | Paid Postgres with backups and a standby |
| Bodies | In rows | Object storage, events partitioned by day |
| Wake-up | Outside pinger | Not needed. The same check becomes uptime monitoring |
| Sign-in | Private link | Accounts and roles |
| Alerts | Push and webhook | Plus email from our own domain, and on-call tools |

---

## 7. Edge cases

**Receiving**
- E1. *Our database is down:* answer 503, never 200. Stripe and Shopify retry. **GitHub does not, so that event is lost to us.** Stated in the README and ARCHITECTURE.md.
- E2. *Crash after commit, before the 200:* the sender retries, the unique key catches it, one event is stored.
- E3. *Same event twice at the same instant:* `ON CONFLICT DO NOTHING`, answer 200, count it, show "received twice".
- E4. *Stripe:* de-duplicate on the event ID in the body.
- E5. *GitHub:* on `X-GitHub-Delivery`, which stays the same on redelivery.
- E6. *Shopify:* on `X-Shopify-Webhook-Id`. Shopify's pages disagree, but `Event-Id` is shared by every delivery from one merchant action, so using it could drop real events.
- E7. *Same ID, different body:* keep the first, record the second as a conflict, show it.
- E8. *Generic source with no ID:* **never** de-duplicate by body. Two identical bodies may be two real events.
- E9. *Wrong signature:* usually a rotated secret rather than an attack. Answer 401, keep up to 100 per source in quarantine, alert her. When she corrects the secret, re-check them and release those that pass. The age check uses arrival time.
- E10. *Missing signature:* same as E9. Generic sources may be unsigned, and are labelled so.
- E11. *Not JSON, broken UTF-8, empty, form-encoded, or gzip body:* store bytes, forward bytes, show as text or hex.
- E12. *Too large:* 413, recorded as refused with its size. Not silent.
- E13. *No app connected:* store it, label "not sent anywhere yet", offer to send once an app exists.
- E14. *Source paused:* keep recording, do not deliver. Pausing must not lose events.
- E15. *Unknown URL key:* 404. *GET on the URL:* a page saying the address works and expects POST.
- E16. *GitHub's first `ping`:* stored and shown as proof the connection works.
- E17. *Rate limit:* well above 100 in 10 s. Beyond it, 429, counted and visible.

**Delivering**
- E18. *Worker dies mid-request:* the lease expires, the event is sent again, and the attempt shows "outcome unknown". Possible duplicate, by design.
- E19. *Deploy during deliveries:* stop claiming, finish in-flight work, then exit.
- E20. *Old worker finishes after its lease moved:* token mismatch, so it cannot overwrite newer state.
- E21. *App accepts, but the reply is lost:* looks like a failure, so it is sent twice. Documented for her developers.
- E22. *App trickles its reply forever:* total deadline, not per-read.
- E23. *Huge reply:* read 16 KB, then close. The status still counts.
- E24. *App flaps:* releasing gradually limits harm. A repeat failure within 5 minutes reopens the same incident instead of alerting again.
- E25. *Only one or two events during an outage:* not enough to mark the app down, so normal retries apply. The 5-minute steps early in the schedule keep the delay short.
- E26. *URL changed while events wait:* the next try uses the new URL. Each attempt records the URL it used.
- E27. *App deleted with events waiting:* say how many, require confirmation, mark them cancelled, keep history.
- E28. *Worker is dead but web is alive:* banner "Delivery is stopped. Events are still being recorded", driven by the heartbeat. The outside pinger checks both.

**Recovering**
- E29. *Double click, or two tabs:* one-time key per action, so one recovery.
- E30. *Recovering an already delivered event:* allowed, but asks: "Storefront already accepted this. It will get it again."
- E31. *Bulk default:* only undelivered events, and only for the affected app. The healthy app gets nothing twice.
- E32. *New events match the filter while it runs:* the set is fixed when she confirms.
- E33. *Recovering while the app is still down:* say so. The events are queued and go when it returns.
- E34. *Hundreds at once:* use the lane's limits, show real progress, allow stopping the rest.
- E35. *Old event overwrites newer state:* warn when newer events exist for the same order (P1).

**Security**
- E36. *App URL points inside our network:* block private, loopback, link-local and host-internal addresses. Resolve once and connect to that exact IP, on every attempt. Push addresses must belong to known browser push services. No redirects.
- E37. *Our public demo used to flood someone:* per-workspace daily cap and per-app rate cap.
- E38. *HTML or scripts in payloads or replies:* always escaped, never rendered.
- E39. *Secrets:* encrypted in the database, masked in the UI, never logged. `Authorization` and cookie headers are masked on screen.
- E40. *Workspace link leaks through referrers:* exchange it for a cookie and redirect to a clean URL.

**Running it**
- E41. *Database fills (500 MB):* delete old delivered events first, warn at 70%. At a rough 10 KB per event all-in that is about 50,000 events.
- E42. *Host or database pauses an idle project:* Supabase pauses after a week of inactivity. The worker's constant queries should prevent it, to be verified.
- E43. *Database connection drops:* every worker loop reconnects with backoff. No loop may die silently.

**Interface**
- E44. *Nothing yet / nothing found / loading / our own error:* four different screens with different words.
- E45. *Thousands of rows:* keyset pagination. New arrivals appear as "14 new" instead of shifting the list under her finger.
- E46. *Very long payloads, names, URLs:* collapse, wrap, copy button. Large bodies load on request.
- E47. *Times:* local time with the zone shown, exact time on hover or tap.

**Rating and notifications**
- E48. *Timed-out payment event:* counts as not arrived, with "the app may have processed it".
- E49. *Reached one app but not another:* the worst app decides the level, and the line names it.
- E50. *One customer, several stuck events:* one row at their worst level, with the rest inside.
- E51. *Rating changes while she is reading:* the row updates in place and does not jump. Order refreshes when she reloads or asks.
- E52. *Notifications blocked or unsupported:* say so in plain words and offer the webhook.
- E53. *Browser subscription expired:* remove it, and show "This browser no longer gets alerts".
- E54. *Pinger stops:* the service sleeps. A gap in the worker's heartbeat is shown afterwards as "Holdover was asleep 03:10 to 03:41".

---

## 8. Screens and look

| Screen | First thing on it |
|---|---|
| **Now** (home) | One sentence. "Everything got through." or "Storefront is down. 37 events are safe and waiting. Nothing to do yet." |
| **Incident** | What happened, who was affected, is it over, one main button |
| **Events** | Search by email, order or event ID. Filter by app, source, state, time |
| **Event** | Path per app with every attempt and reply, then payload and headers |
| **Apps & sources** | Health, URL to paste, test button |
| **Try it** | Send 1, 100 or a mixed set. Set each sample app to work, fail, respond slowly, or be down for 2 minutes |

**Point of view: healthy is quiet.** Delivered events are plain ink, not green. Colour appears only when something is waiting (ochre) or needs her (vermilion), and always with a word and a shape. If the page has colour, look there.

**Signature element: the line.** Each app is a horizontal line through time, with a tick per delivery. An outage is a visible gap that fills in as held events drain. It is drawn only from real attempts. Seeing one line break while the other runs on also explains isolation without words.

**Type and tone:** a sturdy grotesque for the interface (candidate: Schibsted Grotesk), a mono for IDs and payloads only (candidate: JetBrains Mono). Cool pale background, near-black ink, hairline rules, no cards inside cards. Motion only when state changes, and off under reduced-motion.

**Words:** "Storefront didn't answer within 10 seconds. It may still have processed this event." Not "Delivery failed: ETIMEDOUT".

**Process:** build Now and Incident as static HTML first, in three states (calm, down, recovered), at phone and laptop size. You critique before anything is wired up. That is the best point to steer, and it is real material for "what did you change from the AI's first version?"

**Sandbox honesty:** samples are signed and posted through the public URL like real traffic. The sample apps show what *they* received, including duplicates, so a reviewer can check our claims from the other side.

---

## 9. Tests

| Would hurt most | Test |
|---|---|
| Losing an accepted event | 100 and 1,000 concurrent posts: count of 200s equals count of rows |
| Losing work in a crash | `kill -9` the worker mid-delivery, restart, everything is delivered |
| One app hurting another | App A hangs; app B's delivery times stay normal |
| Recovery | App down, 200 events, app up: all delivered, checks used no tries, concurrency ramps up |
| Poison event | One always-500 event: the app is never marked down, the others get through |
| Duplicates | Same Stripe ID 20 times at once gives 1 event; 100 identical generic bodies give 100 |
| Signatures | Known vectors per sender; a Stripe event delivered an hour late passes Stripe's own library |
| Bulk recovery | Double submit gives one run; the healthy app receives nothing |
| Database down | Ingest answers 503, never 200 |
| Wrong rating | One test per rule in 5.2, plus two apps, unknown types, mixed currencies and several events for one purchase |
| Asleep or restarted | Stop the whole container mid-delivery, start it, nothing accepted is lost |
| Network safety | Private IPs, DNS rebinding and redirects are all blocked |

Then the brief's four checks, run against the **deployed** URL, including by hand on a real phone.

---

## 10. Build order

Each step ends in something that works, and in real commits.

1. **Walking skeleton, deployed.** Receive → store → deliver to a sample app, live on Render with the pinger running. Hosting surprises surface first.
2. **Engine.** Retries, leases, reaper, lanes, down detection, drain. Tests from Section 9 alongside.
3. **Design pass.** Static Now and Incident screens. **Stop for your review.**
4. **Screens on real data.** Events, event detail, recovery, apps and sources, sandbox. *Done. Address blocking (E36) was moved here from step 6, because this is the step that lets strangers type in addresses. A count of refused requests per source covers the "notice it" half of E9; quarantine is still to come.*
5. **Incidents, customer impact with ratings, push and webhook alerts.** *Done.*
6. **Hardening.** Load test, crash test, phone, keyboard, empty and error states, address blocking. *Done, with limits, quarantine, clearing out old events, and replacing a private link added.*
7. **Submission.** README, demo video, sessions, Paxel.

**If time runs short, cut in this order:** P1 items, quarantine release (keep the alert), CSV copy, Discord. **Never cut:** High / Medium / Low, crash safety, isolation, attempt history, bulk recovery, the phone layout.

**Time.** Writing the code is the small part: roughly 150,000 tokens, or about 20 minutes of my output, plus test runs and deploys. Your 10–12 hours should go on design critique, trying to break it, competitor research, the documents and the video.

---

## 11. Risks

| Risk | Response |
|---|---|
| Free or cheap host limits differ from their docs | Step 1 deploys before anything else exists |
| 512 MB shared by web and worker is too small with 25 MB bodies | Measure in step 1. Lower the cap and say so |
| The free service sleeps or restarts while a reviewer is testing | Pinger, fast start-up, and the known gap written in the README |
| Marking an app down too eagerly or too late | Thresholds are constants in one file, with tests around them |
| Customer extraction is wrong for odd payloads | "At least" wording, and never blocks storage |
| The look ends up generic | Early static review, and a rule that every element must answer one of Riya's questions |
| You cannot explain the code in the live call | Small modules, plain SQL, and a walkthrough before you submit |

---

## 12. Submission notes that affect how we work now

- **This conversation is already part of the submission.** Sessions for this folder are in `~/.claude/projects/-Users-jayjashnani-rhythm/`. Keep all work on this project in this folder.
- **Clean the logs before committing.** `python3 tools/clean_sessions.py` writes a cleaned copy to `ai/sessions` and leaves the originals alone. Say in PROMPTS.md that Claude Code's bookkeeping entries were dropped and private terms replaced.
- **Use a personal email for commits in this repo.** The global git identity is the work one. It would be public in the history, and Paxel uploads it.
- **Paxel reads the original logs, not the cleaned copy.** Its script accepts another folder through `TRANSCRIPT_DIR`. Prepare and try that before the real run.
- **PRODUCT.md, ARCHITECTURE.md and PROMPTS.md should be in your words.** I can supply facts and check accuracy.
- **Note disagreements as they happen.** PROMPTS.md asks for a decision you made against the AI's suggestion. Overruling something in Section 2 or 3 is a natural, true example.
- Run `git init` before the first line of code, so the history is real.

**What breaks first at 100× (for ARCHITECTURE.md):** database storage, because bodies live in rows. Move bodies to object storage and partition events by day. Next, claiming work from one table: shard lanes across workers. Then a single web region.

---

## 13. Still to verify

- Supabase's connection options from Render. *Done: the session pooler, in the same region as the app.*
- Render's full free-instance limits page, and whether 0.1 CPU survives 100 events in 10 s. *Done: it does, on the live site.*
- Whether push works end to end on a real iPhone
- Whether Shopify's `Webhook-Id` really stays the same across automatic retries
- Stripe's delivery timeout
- What Hookdeck and Svix already offer for incidents and customer impact, before claiming to be different

## Sources

- Stripe: <https://docs.stripe.com/webhooks>
- Shopify: <https://shopify.dev/docs/apps/build/webhooks/troubleshoot>, <https://shopify.dev/docs/apps/build/webhooks/verify-deliveries>, <https://shopify.dev/docs/apps/build/webhooks/ignore-duplicates>
- GitHub: <https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries>, <https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks>, <https://docs.github.com/en/webhooks/webhook-events-and-payloads>
- Hosting: <https://render.com/articles/platforms-with-a-real-free-tier-for-developers-in-2026>, <https://render.com/docs/faq>, <https://render.com/pricing>, <https://neon.com/docs/introduction/plans.md>, <https://supabase.com/pricing>, <https://supabase.com/docs/guides/platform/compute-and-disk>
- Push: <https://webkit.org/blog/13878/web-push-for-web-apps-on-ios-and-ipados/>
- Paxel: <https://paxel.ycombinator.com/privacy>
- Existing products: <https://hookdeck.com/pricing>, <https://hookdeck.com/blog/recovery-surge-webhook-failure-mode.md>
