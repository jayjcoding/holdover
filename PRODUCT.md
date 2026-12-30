# Product

## Riya's real problem

Her server was the only place an event could land. When it was down, what happened next depended on
who sent the event, and nobody told her which case she was in:

| | Waits for an answer | Tries again | After that |
|---|---|---|---|
| Stripe | – | for up to 3 days | Resend by hand, or from the API for 30 days |
| Shopify | 5 seconds | 8 times in 4 hours | Can delete the subscription |
| GitHub | 10 seconds | **never** | Redeliver by hand, for 3 days |

The lost events are only half of it. The other half is not knowing. She found out from a customer, and
then could not say who else was hit. So the most important thing she needs is a quick, honest answer
to one question: **who is affected, is it fixed, and do I have to do anything?**

## How people solve this today

Most write a handler with a queue behind it, plus a script that asks Stripe what was missed. That works
until the handler itself is down, and every new sender needs another script.

Hookdeck, Svix and Convoy sit in between, as Holdover does. From their public docs, they handle
retries and replays well. Where I disagree is what they are organised around: requests, connections
and endpoints. After an outage, that gives you a long list of failed rows. Riya thinks in outages and
customers. So Holdover shows **one incident, with the people it hurt, worst first**.

Two smaller differences:

- **Late events still pass her own checks.** Stripe's libraries reject a signature older than five
  minutes, so an event held for twenty would be refused by her own code. Holdover signs it afresh.
- **An app that is down is left alone.** We hold its events and test it with one at a time, then
  release the rest gradually, so its own backlog does not knock it over again.

## What I added

**Customer impact.** The brief says Riya doesn't know three things: which events she missed, how many
customers are affected, and how to get the events back. The list of requirements covers the first and
the last. I built the one in the middle.

Each incident lists its customers with a rating and the reason for it. *High* means they paid, and an
app still does not know after 15 minutes. The rules are fixed and written on the page, so she can
disagree with them. Searching for a customer's email shows everything about that person, for when they
write in.

**Ideas I rejected**

| Idea | Why not |
|---|---|
| AI summary of the cause | A wrong guess during an outage costs trust. The facts are short enough to read |
| Charts dashboard | It answers no question she has |
| Strict ordering | One bad event would hold up all the others |
| Editing events on the way through | One more way to break them |
| "This sender has gone quiet" alert | At a small shop, quiet is often normal, so it would cry wolf |

## Look and feel

Calm, because she may be reading it at 3 a.m. **Healthy is plain ink.** Colour appears only when
something is waiting (ochre) or needs her (red), always with words. If there is colour on the page,
look there. Each app is drawn as a line, so you can see one break while the other carries on.

The AI's first version put everything on one page: the status, the sample apps and a table of events.
It worked, but it treated them all as equally important. I asked for every feature to be easy to find
and for usability to win over beauty. That became five places, one sentence at the top of the first
page, and one main button. I also asked for the damage to be rated for each customer, because a
flat list of names does not tell you whom to call first.

## What next

1. **Ask Stripe and Shopify what they sent that we never saw.** This covers the one gap left: when
   Holdover itself is down. It needs real API keys, so a reviewer could not have tried it.
2. **Accounts**, in place of a private link, so that three engineers can each sign in.
3. **Email alerts**, once there is a domain to send from.

I would know it worked if most incidents ended with nobody doing anything, if Riya always heard about
an outage before a customer did, and if "who was affected?" took under a minute to answer.
