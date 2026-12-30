# Holdover

Holdover sits between the services that send you events (Stripe, Shopify, GitHub) and your apps.
It stores each event before answering, passes it on to every app that needs it, and holds events
for an app that is down until it is back.

**Status:** step 5 of 7. Events are received, checked, stored, passed on and retried. When an app
goes down its events are held, and released gradually once it is back. Each outage is kept as an
incident that shows which customers were affected and how badly (High, Medium or Low, with the
reason). Alerts go to your browser, Slack, Discord or any webhook. Still to come: limits for a
public demo, and clearing out old events.

See [PLAN.md](PLAN.md).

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

## Deploy to Render

1. Create a free Supabase project in **West US (Oregon)**, the region `render.yaml` uses, and copy
   its session pooler address. Keep the two together: with the database in Ireland, accepting an
   event took over 3 seconds, and Shopify gives up after 5.
2. In Render, choose **New > Blueprint**, pick this repo, and paste the address as `DATABASE_URL`.
3. Point an outside uptime checker at `/healthz` every 5 minutes, so the free service stays awake.

## Connecting your own app

- Add it in **Setup**, and paste the addresses shown there into Stripe, Shopify and GitHub. Save each
  sender's signing secret, or its events are refused. Setup shows how many were.
- Your app gets the sender's own body and headers, so its signature checks keep working. Stripe
  signatures are made afresh with the same secret, because Stripe's libraries reject old ones.
- **The same event can arrive twice**, for example if your app answers too late. Every request has a
  `Holdover-Event-Id` header that stays the same, so your app can skip ones it has seen.
- Private and internal addresses are refused.

## Alerts

Turn them on in **Setup > Alerts**. You are told once per outage, and again when it is over:

- an app has been down for 10 minutes, or 5 if a customer has paid and is waiting (1 for the sample
  apps, so you can try it)
- events need you, because an app did not accept them
- a sender's signature stopped matching, so its events are being refused

Outages that end sooner send nothing, but are kept under **Incidents**. Messages have counts and app
names, never customers, because they show on locked screens. An iPhone needs Holdover added to its
Home Screen first, and Setup shows how.

## Known problems

- **While Holdover itself is down, it cannot store anything.** Stripe and Shopify send again later.
  GitHub does not, so those events need redelivering from GitHub's webhook page within 3 days.
  Render can restart a free service at any time.
- **An app can receive the same event twice**, for example if it times out after doing the work.
  `Holdover-Event-Id` stays the same on every try. Use it to ignore repeats.
- Order is not guaranteed.

Fonts: Schibsted Grotesk and JetBrains Mono, both under the SIL Open Font License.
