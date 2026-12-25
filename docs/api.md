# The API

Live at `https://api.filingwire.app`, with interactive documentation at
[api.filingwire.app/docs](https://api.filingwire.app/docs); locally, `make api` serves it on
http://127.0.0.1:8000.

`GET /search?q=...` (hybrid by default; `mode=keyword|semantic`), `GET /filings` (both
take `form_type`, which includes the form's amendments, `cik`, and filing dates `since`/`until`;
`/filings` and the Atom feed also take an 8-K `item`, e.g. `5.02` for officer changes, and
`unusual=true` for the filings the timeline model found unusual for their company; every filing
carries its `timeline_score`, with the reason in words and, for an unusual one, `follows`: what
came after such filings at large companies more or less often than usual, ADR-0024; and
`followed=true` for only those marked ▲: unusual filings of a kind some other filing followed,
more often than usual, in at least 10% of cases),
`GET /filings/{accession_no}` (with a Form 4's transaction lines, the filing an amendment amends,
and the amendments of a filing), `GET /companies`,
`GET /companies/{ticker}`, `GET /companies/{ticker}/insider-activity?days=90` (insiders'
purchases and sales per owner, grouped by owner CIK), `GET /companies/{ticker}/forecast` (the
timeline model's nightly chances of rare filings in the next 90 days, beside their base rates and
whether each rose or fell in a month (`trend`; `trend_shared` when most companies' did too),
only for the types that passed their check on held-out years, ADR-0024), `GET /insider-trades?side=buy&days=30`
(the largest purchases or sales across companies, one row per Form 4; `include_planned=false`
leaves out 10b5-1 plan trades), and `GET /calls?days=60`
(the earnings calls and other investor events 8-Ks announce, also as an iCalendar feed to
subscribe to, `GET /calls.ics`; both take `ticker` for one company's), and
`GET /call-summaries?ticker=MSFT` / `GET /call-summaries/{id}` (automated summaries of past
earnings calls' Q&A, from the companies' own transcripts: takeaways, then each analyst's
question and management's answer, with a link to the transcript, ADR-0022), and
`GET`/`POST /unsubscribe?token=...` (email alerts' signed one-click unsubscribe, no sign-in).
`GET /feeds/filings.atom` (optionally `cik`, `form_type`, `item`, `unusual`, `followed`) is
the latest summarized filings as an Atom feed, for a feed reader. A Form 4's reporting
owners come with the name as filed and a readable one ("COOK TIMOTHY D" as "Timothy D Cook"),
and with who they are to the company: a short `relationship` ("Executive Chair, Director",
"EVP, CFO", "10% owner") and the filing's boxes and titles as filed (`is_director`,
`is_officer`, `officer_title`, `is_ten_percent_owner`, `is_other`, `other_text`). Lists use cursor
pagination, and responses are cached briefly and rate-limited per client through Redis. Signed
in: `POST /auth/google`, `POST /auth/logout`, `GET`/`DELETE /me`, and alert subscriptions at
`/subscriptions` (`POST /subscriptions/batch` adds several companies and destinations at once;
`GET /subscriptions/preview` lists the recent filings an alert's settings would have sent).
