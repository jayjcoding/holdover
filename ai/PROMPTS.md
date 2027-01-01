# How I worked with AI

**Tools:** Claude Code with Claude Opus 5.6, at high effort. It wrote the code, the tests and the first
drafts of the documents. I made the decisions below. It also used web search for the senders' rules, a
real browser (Playwright) to walk through each screen, and graphify, a map of the code. And then I also
used GPT Astra 6.3 via Codex to go through the code and spot bugs to be fixed by Opus 5.6.

**How we split it:** a written plan before any code, then seven steps. Each ended with tests, a push, and
a list of what I had to decide or check. Prompts are pasted as I typed them, typos included.

## The prompt that shaped the product most

> 2. yes, this is approved but also need to know extent of damage since it will vary customer to
> customer and a ranking of high medium or low threat or issue.

The AI had suggested showing which customers were affected. A plain list was not enough: a customer who
paid and got nothing is not the same as one whose order changed. This became the High, Medium and Low
ratings, each with its reason, and it now decides what comes first on the incident page.

## A time the AI was wrong

> Yes because the deployment failed

I pasted Render's log under that line: `max clients reached in session mode - max clients are limited to
pool_size: 15`. All 300 tests had passed and the image built, so the AI could not see why the new version
never appeared. It had let one copy of the app take all 15 database connections, but during a deploy the
old and new copies run together. It repeated the failure on my machine with the same limit, cut each copy
to 7, and added a test for it.

The upgrade in that same deploy had a second mistake: it gave apps a temporary limit above their own. A
Codex review caught it, not the tests. So now an upgrade is tested on a database from before it.

Two earlier ones. This is me correcting where the app runs:

> Region on render is Oregon (US West) as was a webservice

The AI's setup notes assumed the app ran in Singapore. The database was in Ireland. All its tests passed
on my machine, but the check on the live site took 3.3 seconds to accept one event, and Shopify gives up
after 5. The AI traced it to the distance to the database but still had the app in the wrong place, and
I corrected it. With both in Oregon it takes about 0.4 seconds.

And this is me finding the repo in the wrong place:

> firstly change everything all git commits, […] They were supposed to be in
> jayjcoding

It had used whichever GitHub account was signed in, without asking me. It moved the repo with its
history intact, and saved a note so that later sessions use the right account.

## A prompt that failed, and how I rewrote it

> Go through this artifact once and plan in detail for a possible with all assumptions and all edge cases
> sought of in an elaborate plan. Will iterate on that before coding. Lanugage will be python.

I gave it only a link to the brief. It could not open the link, said so, and did not guess. I pasted the
whole brief as text instead, and got a plan with numbered assumptions and edge cases that I could
answer one by one.

## A decision I made against the AI's suggestion

> I think for protype render kept awake by pinger is ok and then we can add all it in what we would
> prefer toscsale.

It recommended paying for Fly.io, because a free server that sleeps is a risk for a product about not
losing events. I chose the free Render server with an outside checker that keeps it awake. For a prototype
that is enough, as long as the weakness is written down. It is, in the README and ARCHITECTURE.md.

## Rules, skills and setup

- **graphify**, a skill that keeps a map of the code. `CLAUDE.md` tells the AI to look there before
  searching files. I used it to keep long sessions from filling up with file contents.
- **PLAN.md** as shared memory. When a decision changed, the plan was changed in the same commit.
- **`tools/clean_sessions.py`** removes private details from the session logs before they are published.

## Mistakes that were caught

- One sender with an unreadable secret stopped deliveries to every app. A load test showed it.
- The plan treated every 4xx answer as "this event is bad" and gave up after 3 tries. A broken deploy
  answers 404 to everything, so that would have dropped a whole outage.
- Old events were first cleared by the database's size on disk, which does not shrink after deleting. It
  would have stayed on the shortest limit for ever.
- A Codex review found three faults the tests had missed: one app set to 50 requests at once could fill
  all 40 slots, made-up events could reach a real app, and the first page said "accepted by every app"
  when some events had not been sent. Each one now has a test that was first seen to fail.
