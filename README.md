# Holdover

Holdover sits between the services that send you events (Stripe, Shopify, GitHub) and your apps.
It stores each event before answering, passes it on to every app that needs it, and holds events
for an app that is down until it is back.

**Status:** step 3 of 7. Events are received, checked, stored, passed on and retried. When an app
goes down its events are held, and released gradually once it is back. There are sample apps to try
this on. The full set of screens is designed
and can be looked at with made-up data. Connecting them to real events comes next. See [PLAN.md](PLAN.md).

## Run it

You need [uv](https://docs.astral.sh/uv/) and Docker.

```sh
docker compose up -d
export DATABASE_URL=postgresql://postgres:holdover@127.0.0.1:55432/holdover
export APP_SECRET=anything-for-local-use
uv run python -m holdover     # http://127.0.0.1:8000
uv run pytest
uv run python -m design       # every screen with made-up data: http://127.0.0.1:8200
```

| Variable | What it is |
|---|---|
| `DATABASE_URL` | Postgres address. On Supabase, use the **session pooler** |
| `APP_SECRET` | Encrypts signing secrets. If it changes, stored secrets can no longer be read |
| `BASE_URL` | Public address. Render supplies it as `RENDER_EXTERNAL_URL` |
| `PORT` | Defaults to 8000 |

## Deploy to Render

1. Create a free Supabase project and copy its session pooler address.
2. In Render, choose **New > Blueprint**, pick this repo, and paste the address as `DATABASE_URL`.
3. Point an outside uptime checker at `/healthz` every 5 minutes, so the free service stays awake.

## Known problems

- **While Holdover itself is down, it cannot store anything.** Stripe and Shopify send again later.
  GitHub does not, so those events need redelivering from GitHub's webhook page within 3 days.
  Render can restart a free service at any time.
- **An app can receive the same event twice**, for example if it times out after doing the work.
  `Holdover-Event-Id` stays the same on every try. Use it to ignore repeats.
- Order is not guaranteed.

Fonts: Schibsted Grotesk and JetBrains Mono, both under the SIL Open Font License.
