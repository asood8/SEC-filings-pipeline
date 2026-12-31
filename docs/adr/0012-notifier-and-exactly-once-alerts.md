# ADR-0012: Notifier and exactly-once alerts

- **Status:** Accepted
- **Date:** 2026-10-06

## Context

The notifier consumes `filings.ready` and alerts subscribers through Discord, Slack, or email. The
brief requires retries, a dead-letter queue, and "one alert per subscription, even after a replay".

Three facts shape the design:

- **Deliveries can repeat.** Kafka delivers at least once, and replays re-read history on purpose.
- **Webhooks have no idempotency keys.** A webhook call can't be safely repeated.
- **Targets come from users.** A subscription's target is a URL or address the user typed, so the
  notifier must never be steerable to arbitrary hosts.

Sign-in and subscription management (the API side of Phase 4) are decided separately.

## Decision

- **A `notifications` row per (subscription, filing)**, with a unique constraint. It is the record
  of whether that alert was delivered: `pending`, `sent`, or `failed`, plus the attempt count and
  the last error.
- **Deliver under a row lock, only if pending.** Each alert is inserted (ignoring conflicts), then
  locked with `SELECT ... FOR UPDATE`. It is sent only if still pending, and its status is
  committed in the same transaction. Redeliveries, replays, and concurrent notifier replicas
  therefore never alert a subscription twice about one filing.
- **Classify failures:**
  - **Permanent:** a 4xx from a webhook (deleted or invalid), a refused email recipient, an
    unexpected redirect, or an invalid target. The alert is marked `failed` and never retried.
  - **Transient:** a 429, a 5xx, network errors, or temporary SMTP errors. The alert stays
    `pending` and is tried again for three days (since 2026-12-31; "Retries and email limits",
    below).
- **Status:** a filing moves `ready → notified` once every alert is sent, failed, or waiting.
- **Matching:** a subscription matches the filing's company or, for a Form 4, the issuer whose
  stock was traded (following Lennar catches Berkshire's Form 4 about buying Lennar). Its
  `form_types` must include the filing's form; empty means all.
- **Only new filings** (added 2026-10-06): a subscription matches only filings discovered after it
  was created. Without this, replaying `filings.ready` would send a newer subscription an alert
  for every past filing, since it has no notification rows for them yet.
- **Target safety:**
  - Webhook URLs must match official Discord or Slack webhook patterns over https, and redirects
    are never followed. User input can't make the notifier request internal addresses, such as the
    cloud metadata endpoint (SSRF).
  - Discord's `allowed_mentions` is empty, so summary text can't ping `@everyone`.
  - Slack text is escaped.
  - Email addresses that could inject headers are rejected.
- **Email backends:** SMTP with STARTTLS, which Oracle Cloud Email Delivery offers on the free tier
  (`EMAIL_BACKEND=smtp`), or `log` for development. STARTTLS checks the server's certificate and
  name (fixed 2026-10-22: Python's `smtplib` checks neither unless given a context, so anyone on
  the network path could have read the SMTP password). The log backend writes the email to the log
  instead of sending it, so no mail-catcher service is needed. It masks the recipient
  (`a***@example.com`; added 2026-10-07) and names the filing's accession number: logs are kept
  and may be shipped elsewhere, where users' addresses don't belong, and the first letter, the
  domain, and the filing are enough to follow an alert.

### Form 4 filters (added 2026-10-22)

Most Form 4s report routine events (shares withheld for taxes, stock awards, option exercises,
gifts), so an alert on every one is mostly noise. A subscription can narrow its Form 4 alerts:

- `form4_trades`: `all` (the default, and every existing subscription), `open_market` (the
  filing reports a stock purchase or sale, SEC codes P and S, the same lines the insider pages
  total), or `purchases` (code P).
- `form4_min_value`: only when those trades total at least this many US dollars (shares x
  price). With `all`, a minimum still needs open-market trades, the only ones with a market
  value.

The rule lives in `filings_common.alert_filters` and runs in the notifier after the usual
company and form-type match; other forms ignore both settings. A price given only in a footnote
is unknown, and such a trade counts as meeting the minimum: missing a large trade is worse than
one extra alert. The filters change who is alerted about a filing, not how often, so the
exactly-once rule above still holds (migration 478b6b568519 adds the columns with check
constraints).

### 8-K item filters (added 2026-10-22)

An 8-K can report anything from earnings (2.02) to a bylaw change (5.03). A subscription can
list the items it wants (`form8k_items`); an 8-K is alerted when it reports any of them, and the
empty list (the default, and every existing subscription) means every 8-K. The API accepts any
item in SEC's list; the website offers the 15 that say what happened, leaving out 9.01
(financial statements and exhibits), which comes with most 8-Ks. Migration be5a237b919d.

### Keyword alerts (added 2026-10-22)

A subscription can carry a `query`: it is alerted only about filings whose search document (the
summary, as `filing_search` indexes it) matches, with the search's syntax (`websearch_to_tsquery`:
quotes, OR, -word; "buybacks" matches "buyback"). Its company becomes optional: without one, any
watchlist company's matching filings. The notifier adds one condition to its subscription query,
an `EXISTS` on the filing's search document, which the summarizer writes before it announces the
filing. Every subscription still needs a subject (a company, a query, or both: check
`ck_subscriptions_subject`), and the unique constraint now includes the query with NULLs equal
(`NULLS NOT DISTINCT`), so the same keyword alert can't be added twice. A query of only stop
words ("the") is refused, since it would never match. Exactly-once delivery is unchanged: it is
per subscription and filing, whatever selected them. Migration a77c95f05ece.

**Old news (added 2026-11-18).** A keyword alert follows every company, including one that has
just joined the watchlist, and discovery collects a new company's previous 30 days at once: 100
companies added on 2026-11-18 would have sent every keyword alert a month of old filings. So a
keyword alert skips a filing discovered more than 3 days after its filing date
(`KEYWORD_ALERT_MAX_DELAY_DAYS`; 3 covers a weekend, and normal discovery takes minutes). Alerts
on a company are unchanged: they can't predate the company joining the watchlist, and after an
outage their subscribers still get what they missed. The alert preview doesn't apply the rule; it
shows what an alert matches, which for a new company's past month is a fair answer.

### Previewing an alert (added 2026-10-22)

With filters and keywords, it is hard to guess what an alert will send. `GET
/subscriptions/preview` takes an alert's settings (those of `POST /subscriptions/batch`, without
destinations) and answers with the summarized filings of the last `days` (default 90) it would
have alerted about: how many, and the newest ten. The website's alert form has a "Preview the
last 90 days" button; any change to the form clears the preview, so it never describes other
settings. It matches as the notifier does: a company's alerts include Form 4s others file with it
as the issuer, keywords go through the same `websearch_to_tsquery` on the search document, and
the Form 4 and 8-K filters are the same `filings_common.alert_filters` functions, so a preview
can't drift from what is sent. It reads at most the newest 1,000 candidates (`capped` says when
there were more, making the count a lower bound), needs sign-in like every alert route, and saves
nothing. On the dev data: Apple alerts would have sent 15 filings in 90 days, open-market trades
only 8, and open-market trades of $10 million or more (Apple and NVIDIA) 4.

### Saying why an alert was sent (added 2026-10-22)

An alert names the company that filed, which is all a plain company alert needs. Otherwise the
reason isn't visible: a keyword alert, a filtered one, or a Form 4 filed by someone else about
the company followed (a Berkshire Hathaway Form 4 reaching a Lennar alert). Then the alert ends
with the subscription in words (`alert_filters.alert_reason`), for this filing's form only:
"Your alert: LEN", "Your alert: AAPL · Form 4: open-market trades only, $1,000,000 or more",
"Your alert: “buyback” (any watchlist company)". Discord puts it in the footer, Slack in the
context line, and email above the disclaimer. It is computed per subscription at delivery, so
the shared alert content is unchanged and exactly-once delivery is untouched.

### Amendments (added 2026-11-04)

A Form 4/A or 8-K/A alerts the subscriptions its form would: a subscription to Form 4s gets Form
4/As, with its Form 4 filters applied to the amendment's lines, and the reason names the form's
filters. A Form 4/A that restates its original's trades unchanged alerts nobody. The preview
matches the same way. Details in ADR-0021.

### Earnings-call Q&A alerts (added 2026-11-04)

A call's first Q&A summary (ADR-0022) is announced on `calls.summarized`: the nightly job writes
the event to the outbox in the summary's transaction, the relay publishes it, and the notifier
consumes that topic too (one loop, a handler per topic). It alerts every subscription that
follows the company and takes earnings-call Q&A (`earnings-call` among its form types, the
alert form's "Earnings call Q&A" box, or no form types: the user chose "every form type" to
include them, 2026-11-04), created before the summary was written. Keyword alerts match filings' search documents, so they aren't alerted. A
later summary of the call (a new prompt version) isn't announced again.

`notifications` holds either a filing (`accession_no`) or a call (`transcript_id`), one per
subscription each (migration 361ec3434211), so the once-only rule is the same. The alert's title
starts "Earnings call Q&A:", it gives the call's day instead of a form and a filing date, and it
links the transcript on the company's site; a link to the website's call page needs the public
domain.

The alert preview (`GET /subscriptions/preview`) lists the summarized calls of the period too
(`calls_matched`, `calls`), matched the same way.

### Links to the website (added 2026-11-05)

With `ALERTS_SITE_URL` set (the website's address, once the domain exists), an alert's title
links the website's page for it, the filing's or the call's Q&A, and the original is linked
beside it: "Original filing" (sec.gov) or "Full transcript" (the company's site), as a Discord
field, a Slack context link, and a line of the email. Unset, as before the domain, alerts link
the original only.

### One-click unsubscribe from email alerts (added 2026-11-05)

Each email alert carries a link that stops it without signing in: a token naming the
subscription and signed with `UNSUBSCRIBE_SECRET` (HMAC-SHA256, filings_common.unsubscribe),
which the notifier adds and the API checks. Two links, the same token:

- the `List-Unsubscribe` header, `https://api.<domain>/unsubscribe?token=...`, with
  `List-Unsubscribe-Post: List-Unsubscribe=One-Click` (RFC 8058): mail apps show an Unsubscribe
  button that POSTs there;
- a "Stop these alerts" link in the body, to the website's `/unsubscribe` page, which shows which
  alert it is (the address masked: the link can be forwarded) and stops it on a button press.
  A GET never changes anything, so mail scanners that follow links can't unsubscribe anyone.

Email only: a Discord or Slack alert goes to a channel others can read, and a link there would
let any of them stop the owner's alert. Tokens don't expire; changing the secret voids them.
Without the secret (or `ALERTS_API_URL`), emails carry no links and `/unsubscribe` answers 404.
The token works as a credential, so it never appears in the API's traces or (since 2026-11-18) in
uvicorn's access log: both show `token=REDACTED` (ADR-0016, Privacy).

### No email alerts until there is a mail sender (added 2026-11-29)

Production's notifier logs emails instead of sending them (`EMAIL_BACKEND=log`): no mail service
is set up. An email alert would never arrive, and nothing would say so. `API_EMAIL_ALERTS=false`
(production's config) makes the API refuse new email alerts (422) and tells the website through
`GET /me` (`email_alerts`), which then leaves the email box out of the alert form. Existing email
alerts are kept. Turning email on is the two settings together: `EMAIL_BACKEND=smtp` with its
Secret, and `API_EMAIL_ALERTS=true`.

### Sending email: OCI Email Delivery (added 2026-11-30)

The sender is Oracle Cloud's Email Delivery, in the account that already runs the VM: SMTP with
STARTTLS, which the notifier speaks, free up to 100 emails a day and 3,000 a month (Oracle's price
list). The account is Pay As You Go, so more would be billed; the quota policy caps the tenancy
at 95 a day (`max-emails-day`, which Oracle's Limits API lists as quota-capable), so a flood of
alerts fails instead, and the daily inventory check requires that statement. Terraform
(`email_alerts`, modules/oci/email.tf) sets up:

- the domain and its DKIM key (`filingwire-iad-20261130._domainkey`, a CNAME to Oracle's key),
  and one approved sender, `Filingwire <alerts@filingwire.app>`, replies to which go to the
  site's contact address (`EMAIL_REPLY_TO`: alerts@ takes no mail);
- a user that can only send (a group allowed `use email-family`, and of the user's
  capabilities only SMTP credentials), whose credentials are made by hand in the console, so the
  password never enters Terraform's state;
- the DNS: the domain's one SPF record, which Cloudflare Email Routing made for contact@ and
  Terraform now owns (imported), lists both senders; DMARC `p=none`.

Messages also carry `Date` and `Message-ID`, which `EmailMessage` leaves out and spam filters
count. Turning email on is then the notifier's `EMAIL_BACKEND=smtp` with the `smtp` Secret, and
`API_EMAIL_ALERTS=true`.

Alternatives: Cloudflare Email Routing only forwards mail to verified addresses; a separate email
service (Resend, Brevo, Amazon SES) would be a new account and credentials for the same free
volume.

Turned on 2026-11-30. Oracle accepted the quota statement but reports no usage for
`max-emails-day` (its resource-availability API returns nothing for that limit, while it does for
the others), so its enforcement couldn't be checked. The notifier keeps its own limit too:
`EMAIL_DAILY_LIMIT` (90) emails in any 24 hours.

### Retries and email limits (added 2026-12-31)

Until now a delivery that failed was retried by the consume loop, which handled the whole event
again: three attempts over three seconds, then the dead-letter topic. That covers a blip, not an
outage. Now the notification row itself is what gets retried:

- **A transient failure** sets `notifications.retry_at` (migration c3a7e15d9b20): one minute after
  the first failure, doubling to an hour. Between messages, every 30 seconds, the consume loop
  delivers what is due (`filings_notifier.retries`), through the same row lock, so an alert still
  goes out once. After **three days** it is old news and marked failed. The event is done either
  way, so one broken webhook can't hold up the topic.
- **Errors on our side are transient:** a refused mail login or sender address, or an error no
  channel expected. Only a target that refuses the alert fails it for good (a deleted webhook, a
  5xx for that recipient or message).
- **What still reaches the consume loop's retries** is the database being away; the notifier makes
  seven attempts, a little over a minute, which outlasts Postgres restarting.
- **Emails are counted in their own table**, `email_sends` (an account number and a time, no
  address, deleted after two days), because deleting an alert or account deletes its
  notifications but doesn't unsend the emails. An email cut off while it was sent counts too.
- **A limit per account**, `EMAIL_DAILY_LIMIT_PER_USER` (20), sits under the site's 90. Past
  either, the email **waits** like a failed one instead of being lost.
- **"Alerts not going out"** fires when any alert has waited over an hour
  (`filings.notifications.waiting`, by channel).

A second thread or a CronJob could do the retries too. The hook between messages needs neither
another container nor locking between the two, and a pass is short (20 alerts, none started after
a minute) next to the five minutes the broker allows between polls.

Alert text is untrusted, since filings are, so Discord's `[words](address)` links are broken up: they
would show one thing and open another. Slack's text is cut to its 3,000-character limit.

### Unusual filings only (added 2026-12-18)

An alert can take `unusual_only`: only the filings the timeline model found unusual for their
company (`filings_common.unusual`, ADR-0024, "Phase 4: unusual filings"). It is one more filter,
beside the form types and the Form 4 and 8-K settings, so it combines with a company, a keyword
query, or neither: with no company and no query, it is an alert on **every unusual filing on the
watchlist**, which the subject check (`cik IS NOT NULL OR query IS NOT NULL OR unusual_only`,
migration fabb8b5920d8) now allows. Such an alert follows every company, so, like a keyword alert,
it skips filings discovered more than three days after they were filed: a company joining the
watchlist brings a month of old filings. The unique key is unchanged, so a company's plain alert
and an unusual-only one to the same target are one subscription; the setting is changed in place.
An alert on every company with no query can't drop the setting (422): it would be about
everything.

- **The score** is the one the parser saved, read in the notifier when the filing is ready, by
  the same rule as the API and website (`is_unusual`). A filing without a score, or without a
  percentile, is never unusual.
- **Earnings-call Q&A** isn't scored, so an unusual-only alert never sends it.
- **Every alert about an unusual filing says why**, whatever its filters: a Discord field, a
  Slack line and an email paragraph, "Unusual for AAPL: An 8-K, item 3.02 (...): at that moment the
  model expected about one every 10 years, more unusual than 99% of the company's 127 filings
  before." An unusual-only alert's footer also names the filter ("Your alert: any watchlist company ·
  unusual filings only").
- **The preview** applies it in SQL, so its candidate cap counts unusual filings, and shows no
  calls.

## Alternatives considered

- **Dedupe in Redis.** It's lost on eviction or restart, and can't show what was delivered. The
  database row is durable and auditable.
- **Claim with a `sending` status instead of a row lock.** That needs a reaper for alerts stuck in
  `sending` after a crash. The lock is released automatically if the process dies.
- **A mail-catcher container (Mailpit) for development.** One more service for little gain; the
  log backend shows the same thing.

## Consequences

- **Live check on real data.** With a test subscription to Apple, the notifier processed all 275
  `filings.ready` events in 4 seconds and logged exactly 14 alerts, one per Apple filing. After
  rewinding its consumer group to the start (a full replay), it sent zero new alerts.
- **One remaining duplicate window.** A crash after a successful send but before the commit can
  resend that one alert on redelivery. Webhook APIs offer no idempotency keys, so that window can't
  be closed; it is as small as a single HTTP call.
- **Lock duration.** A row lock is held during one HTTP call (10 s timeout) or SMTP send (20 s).
  That's fine at this volume.
- **Still to come in Phase 4:** sign-in (Google OIDC) and the subscription API, which must apply the
  same target validation when subscriptions are created. (Both done on 2026-10-06: sign-in is
  ADR-0013, and the subscriptions API validates targets with the notifier's own checks,
  `filings_common.targets`.)
