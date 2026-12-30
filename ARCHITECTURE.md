# Architecture

One promise shapes everything: **if we answered 200, the event is stored, and it will be delivered or
you will be told.**

```mermaid
%%{init: {"theme": "neutral"}}%%
flowchart TD
  S["Stripe, Shopify, GitHub"] -->|"POST /in/key"| W["Web: check size and signature"]
  W -->|"one transaction"| P[("Postgres: the event, and one delivery per app")]
  P -->|"committed"| OK["Answer 200"]
  P -->|"claim, with a lease"| K["Worker"]
  K -->|"up to 5 at once"| A["Storefront"]
  K -->|"up to 5 at once"| B["Ledger"]
  A -->|"2xx"| D["Delivered"]
  A -->|"error or timeout"| R["Try again: 15 tries over 16 hours"]
  A -->|"5 failures in a row, over 3 events"| H["Down: hold its events, check with one"]
  R -->|"no tries left"| G["Tell Riya"]
  H -->|"a check gets through"| K
```

Python, FastAPI, Postgres and plain SQL. **Postgres is also the queue**, so an event and its
deliveries are saved together. With a separate queue, a crash between the two could lose an event.
Web and worker are separate processes in one container: if the worker dies, receiving carries on.

## Data model

| Table | One row is |
|---|---|
| `sources`, `destinations`, `routes` | a sender, an app, and which feeds which. An app's health is kept here too |
| `events` | what arrived: exact bytes, headers, customer. Unique by sender and the sender's own ID |
| `deliveries` | one event on its way to one app: `pending`, `sending`, `delivered`, `gave_up` or `cancelled` |
| `attempts` | one request we made, and what came back |
| `incidents` | one outage of one app |
| `alerts`, `alert_sends` | a message to Riya, saved with the thing that caused it, then sent with retries |

"Held" is not a state. It means *pending while the app is down*, so the two can never disagree.

## If we crash in the middle of a delivery

Before each request, the worker commits a lease and an attempt marked as started. If it dies, the
lease runs out, the attempt is marked "interrupted, outcome unknown", and the event goes out again,
about 30 seconds later by default. A test kills the worker in mid-delivery and checks that nothing is
lost.

If the web process dies before the commit, the sender got no 200. Stripe and Shopify send again.
**GitHub does not**, so Holdover shows on its first page when it was off.

## Can an app receive the same event twice?

Yes. If an app does the work but its answer is lost, we cannot tell, so we send again. A repeat can be
handled and a loss cannot. Every request has a `Holdover-Event-Id` header that never changes. The
developer should save that ID **in the same transaction as the work**, with a unique index, and answer
200 if it is already there.

Repeats from the sender are caught on arrival. We go by the sender's ID and never by content, because
two identical bodies can be two real events.

## Stopping one slow app from delaying the others

- Each app has its own slots, 5 unless changed and 10 at most. A slow app can fill only its own.
- The worker has 40 slots in all, and the last 16 are only for apps with nothing in the air. A workspace
  can have 10 apps, so its slow ones can never use up the slot a healthy one needs.
- A request is cut off after 10 seconds. An app that keeps timing out is marked down and then gets
  one request at a time.
- An app that says no to one event (400, 409, 413, 415 or 422) is up. That event stops after 3 tries, and
  the rest carry on.

The weak spot: workspaces share those slots, so 16 or more slow apps across several of them could still
hold up everyone for a few seconds, until they are marked down.

Made-up events from **Try it** have senders of their own, which feed only the sample apps. A real app
can never get one, even if everything is sent again.

## What breaks first at 100 times the traffic

I assume a few thousand events a day now, so a few hundred thousand.

1. **Storage.** In a test, 100,000 small events with two apps took 264 MB, so the free 500 MB would
   last a day or so. Move bodies to object storage, and split `events` and `attempts` by day, so
   that old days can be dropped instead of deleted.
2. **The one worker.** Claims already skip locked rows, so more workers can run side by side, but the
   40 slots must become a fair share for each workspace. Limits kept in the web process's memory
   would move to a shared store.
3. **The one web server.** Two or more that never sleep, behind a load balancer, with a standby
   database. This matters even without the traffic, because it closes the GitHub gap above.
