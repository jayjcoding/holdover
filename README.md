# Holdover

When your server is down, the events sent to it can be lost. Holdover sits between the services that
send you events (Stripe, Shopify, GitHub) and your apps. It stores each event before answering, passes
it on to every app that needs it, and holds events for an app that is down until it is back.

**Live: https://holdover.onrender.com** · no sign-up, made-up data only

![The first page during an outage: Storefront is down, 30 events are safe](docs/now.png)

It also tells you who is affected, worst first:

![An incident, with a rating and a reason for each customer](docs/incident.png)

- [PRODUCT.md](PRODUCT.md): the problem, what I added, and what I left out
- [ARCHITECTURE.md](ARCHITECTURE.md): how an event travels, and what happens when things break
- [PLAN.md](PLAN.md): the plan from before the code, with later changes marked
- [ai/PROMPTS.md](ai/PROMPTS.md): how I worked with AI

## Try it in three minutes

1. Open the site and choose **Open a workspace**. It comes with two sample apps, Storefront and Ledger.
2. In **Try it**, set Storefront to **Fails** and send 100 events. Ledger gets all of them.
3. Open **Now**. Storefront is marked down, and its events are held.
4. Set Storefront to **Works**. Its events go out by themselves within about 30 seconds.
5. Set it to **Turns events away** and send 10 more. After three tries, in about a minute, they need
   you. Set it back to **Works**, then open **Events** and send them again.

To come back later, or on your phone, save the private link from **Setup > Access**.

## Run it

You need [uv](https://docs.astral.sh/uv/) and Docker.

```sh
docker compose up -d
export DATABASE_URL=postgresql://postgres:holdover@127.0.0.1:55432/holdover
export APP_SECRET=anything-for-local-use
uv run python -m holdover     # http://127.0.0.1:8000
uv run pytest
```

| Variable | What it is |
|---|---|
| `DATABASE_URL` | Postgres address. On Supabase, use the **session pooler** |
| `APP_SECRET` | Encrypts signing secrets. If it changes, stored secrets can no longer be read |
| `BASE_URL` | Public address. Render supplies it as `RENDER_EXTERNAL_URL` |
| `PORT` | Defaults to 8000 |

The tests need the database from `docker compose` and take about 20 seconds. They cover what would hurt
most: losing an accepted event, a worker killed in mid-delivery, one app slowing down another, and
sending twice.

## Deploy to Render

1. Create a free Supabase project in **West US (Oregon)**, the region `render.yaml` uses, and copy
   its session pooler address. That plan allows 15 connections, and Holdover uses up to 7, because two
   versions run side by side during a deploy. Keep app and database together: with the database in
   Ireland, accepting an event took over 3 seconds, and Shopify gives up after 5.
2. In Render, choose **New > Blueprint**, pick this repo, and paste the address as `DATABASE_URL`.
3. Point an outside uptime checker at `/healthz` every 5 minutes, so the free service stays awake.

## Connecting your own app

- Add it in **Setup**, and paste the addresses shown there into Stripe, Shopify and GitHub. Save each
  sender's signing secret, or its events are refused. The first 100 refused are kept aside, and those
  that match are let in once you save the right secret.
- Your app gets the sender's own body and headers, so its signature checks keep working. Stripe
  signatures are made afresh with the same secret, because Stripe's libraries reject old ones.
- **The same event can arrive twice**, for example if your app answers too late. Every request has a
  `Holdover-Event-Id` header that stays the same, so your app can skip ones it has seen.
- Private and internal addresses are refused.
- Made-up events from **Try it** go only to the sample apps, never to yours.

## Alerts

Turn them on in **Setup > Alerts**. You are told once per outage, and again when it is over:

- an app has been down for 10 minutes, or 5 if a customer has paid and is waiting (1 for the sample
  apps, so you can try it)
- events need you, because an app did not accept them
- a sender's signature stopped matching, so its events are being refused

Outages that end sooner send nothing, but are kept under **Incidents**. Messages have counts and app
names, never customers, because they show on locked screens. An iPhone needs Holdover added to its
Home Screen first, and Setup shows how.

## What is kept, and the limits

This runs on a free server with a 500 MB database, so nothing is kept for ever. The numbers are at
the top of `cleaning.py` and `limits.py`.

| | |
|---|---|
| An event every app has | 14 days (3 if the whole database is nearly full) |
| An event that is waiting or needs you | 30 days, and never deleted early to make room |
| A workspace nobody has opened, once empty | 60 days |
| Each workspace | 20,000 events or 50 MB, then the oldest delivered go first |
| One event | 5 MB. GitHub can send up to 25 MB, and those are refused |
| Each sender address | 2,000 events at once, then 20 a second |
| Requests to one app at once | 5, or up to 10 if you change it in Setup |
| Requests to your own apps | 5,000 a day. The rest are held until the limit lifts |

Whatever is turned away gets an error, so that the sender tries again, and Setup counts it.

There are no accounts. A workspace opens with a private link, which you can replace in **Setup >
Access** if somebody else gets hold of it.

## Known problems

- **While Holdover itself is down, it cannot store anything.** Stripe and Shopify send again later.
  GitHub does not, so those events need redelivering from GitHub's webhook page within 3 days.
  Render can restart a free service at any time. Gaps longer than 90 seconds are shown on the first
  page for a day.
- **The free server sleeps after 15 minutes without visitors**, and takes about a minute to wake. An
  outside checker keeps it awake. If that stops, so does delivery, until someone visits.
- **Render stops free services that send more than 5 GB in a month**, until the next month. Queries to
  Supabase count. An idle Holdover sends about 0.1 GB a day, and heavy use adds to that. Adding a card
  to Render makes it charge for the extra instead of stopping.
- **An app can receive the same event twice**, for example if it times out after doing the work.
  `Holdover-Event-Id` stays the same on every try. Use it to ignore repeats.
- **Order is not guaranteed.** One bad event would otherwise hold up all the others.
- **All workspaces share 40 delivery slots.** Slow apps in one workspace cannot block its healthy ones,
  but 16 or more across several workspaces could slow everyone for a few seconds.
- Browser notifications follow the standard and are tested against its published example, but have not
  been confirmed on a real iPhone.

## Assumptions

- Riya can change the webhook address in each service, and has each signing secret.
- Her apps can be reached over public HTTPS. An answer of 2xx means the app has the event. We cannot
  know whether it then did the right thing with it, so we say "arrived" and never "fixed".
- A small shop sends up to a few thousand events a day, in bursts.
- One private link per workspace is enough for now, since the brief leaves out teams and roles.
- Customers are matched by email address only, never by name.

## Code map

| | |
|---|---|
| `web.py`, `receiving.py`, `senders.py` | Take an event in, check it, store it |
| `worker.py`, `delivery.py`, `health.py` | Pass it on, retry, notice when an app is down |
| `incidents.py`, `impact.py`, `subject.py` | Outages, who was affected, how badly |
| `recovery.py`, `alerts.py`, `push.py` | Send again, tell somebody |
| `cleaning.py`, `limits.py`, `outbound.py` | Clear out old events, limits, no private addresses |
| `screens.py`, `setup.py`, `sandbox.py`, `templates/` | The pages |

Time spent: about 7 to 8 hours.

Fonts: Schibsted Grotesk and JetBrains Mono, both under the SIL Open Font License.
