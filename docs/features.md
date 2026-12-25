# What Filingwire does

Each feature with what it did on real filings. The figures are from the runs named, most of them
on the development laptop before the launch on 2026-11-14.

On a live run against EDGAR, for the first watchlist of 35 large US companies (it now follows
499: the Fortune 100 companies that trade on a market, plus 7 more, and the next 400 largest US
companies by 2025 revenue, ranked from their own SEC filings by `scripts/rank_companies.py`):

- **Discovery** found 275 recent filings (255 Form 4 insider trades and 20 Form 8-K current
  reports). It respected SEC's fair-access rules: a declared User-Agent, and a rate limit shared
  across workers through Redis. Running it again creates no duplicates.
- **Parsing** turned every Form 4 into structured transactions and split every 8-K into its
  numbered items, plus the text of its EX-99 press releases. When an 8-K announces a call, its
  day, time, and webcast link are shown on the filing's page, in alerts, and on an Upcoming calls
  page with a calendar feed ("Q&A session: Oct 21, 2026, 5:30 pm ET, https://ir.tesla.com"):
  9 of the 22 8-Ks do, and all 9 were read correctly.
- **Earnings-call Q&A** is summarized from the transcripts 16 companies publish on their own
  sites (the only ones of the first 300 companies
  whose terms allow automated downloads; ADR-0022): each
  analyst's question and management's answer, then the call's takeaways, with a link to the
  transcript, and an alert to the company's subscribers. A nightly job fetches politely (robots.txt, a second between requests) and never
  republishes the transcript. On 6 hand-labeled exchanges the local model states 69% of the key
  facts, with no false claim and no number the transcript lacks.
- **Insider trades** are queryable line by line (646 transactions in 256 Form 4s), and each
  insider is shown with their role ("Amy Hood (EVP, CFO)"). A filing's page lists its trades,
  and a company's page totals 90 days of insider buying and selling by owner:
  Berkshire Hathaway and Warren Buffett bought 7.5 million Lennar shares for $595 million in four
  filings. The Insider trades page ranks the largest open-market purchases and sales across all
  companies: over 90 days, the largest sale was NVIDIA director Mark A Stevens's 1.37 million
  shares for $300 million. 39 of those 47 sale filings were made under 10b5-1 plans, set up
  months ahead; leaving them out keeps the 8 discretionary sales ($591 million). Each trade shows
  how much it changed the insider's direct holdings: Tim Cook's $63.8 million sale was 5.5% of
  his, two other Apple executives' were 25% and 30% of theirs.
- **Amended filings** (Form 4/A, 8-K/A) are collected and linked to the filing they correct, and a
  corrected trade counts once, as corrected, line by line: an amendment can restate everything,
  only the lines it fixes, or a trade the original left out (ADR-0021). Checked on the 20
  amendments the watchlist filed in the year to November 2026: every Form 4/A whose original
  SEC still lists gets the corrected figures, and 6 of the 7 8-K/As name their 8-K's date. An
  amendment's summary says what it amends and, for a Form 4/A, why, in the filer's words; it
  alerts whoever follows its form, unless it changes no reported trade.
- **Search** finds filings by keyword (Postgres full-text search) and by meaning (pgvector
  embeddings from a local model), combined into one ranking: "trading plan cancelled" finds
  Oracle's 8-K about Larry Ellison's plan, and "debt offering" finds Amazon's note offering.
  Each result shows the passage of its summary that matches, with the query's words marked.
  Search and the feed narrow by filing date and by what an 8-K reports (2.02 results: 6;
  5.02 officer changes: 6, among them Chevron's new CFO), and a query naming a company links its
  page.
- **Following along** without signing in: Atom feeds of the latest summaries (every filing, one
  company's, one form's, or one 8-K item's) for a feed reader or Slack's RSS app, and calendar
  feeds of announced investor calls (all, or one company's). A filing's page lists what the
  company filed in the two weeks around it (PepsiCo's results next to its directors' stock
  awards), and a company's page shows its next announced call and its SEC industry.
- **Summarization** wrote every summary: Form 4s with a deterministic template, 8-Ks with an LLM
  behind a failover chain (a local model, then Gemini's free tier). Stopping the local model
  mid-run moved the remaining work to Gemini automatically, and the local model took over again
  once it was back. A grounding check flags any number in an LLM summary that doesn't appear in
  the filing, and any name the filing never uses.
- **Alerts** reached a real Discord channel: on 2026-10-08 SEC accepted an Apple Form 4 at
  18:30:32 ET; discovery found it at 18:38:44 (it polls every 10 minutes), and the alert reached
  Discord at 18:39:05, 8½ minutes after acceptance. Replaying that filing from discovery and from
  summarization sent nothing more: one alert per subscription.
- **Alert settings.** Form 4 alerts can be narrowed to open-market trades or
  purchases, above a dollar value, so routine filings (tax withholding, awards) stay quiet, and
  8-K alerts to chosen items (earnings, officer changes, ...). Keyword alerts watch for words
  ("buyback", "resign OR retire") in one company's filings or every watchlist company's (not a
  newly added company's past month, which arrives at once). Before
  saving, a preview lists the recent filings the settings would have sent, matched exactly as the
  notifier matches (Apple alerts: 15 in 90 days, 8 with open-market trades only), and an alert
  says which of yours sent it when the filing alone doesn't.
- **Company suggestions**: signed-in visitors ask for companies the watchlist lacks (one each per
  company, 10 open at a time); the admin, made one with a command rather than a setting in this
  public repository, reviews them by demand and marks each added or declined, which the people
  who asked then see. ([ADR-0013](adr/0013-sign-in-and-sessions.md))
- **Unusual filings** are marked by a model of companies' filing timelines (ADR-0024): a small
  transformer trained on Kaggle's free GPUs on 6 million filing events from 15,970 companies
  (2006 to 2021), which beat a Hawkes-process baseline on the held-out years (2024 on). Each new filing gets a
  score with the reason in words ("at that moment the model expected about one every 10 years"),
  and the website, the API and alerts can keep to the unusual ones, for one company or the whole
  watchlist. An unusual filing also says what tended to come within 90 days after others like it
  at large companies, beside how often that usually comes ("a completed acquisition or sale: 24%
  of cases, 5% usually"), or that nothing in particular did. The latest filings can be kept to
  those with such a direction (▲).
- **Forecasts** of 20 rare filing types (late reports, auditor changes, delistings, ...) for the
  next 90 days come from the same model every night. A company's page lists them beside how often
  all companies, and those of its industry group, had one, and how the forecasts did on years the
  model never saw (ADR-0024, "Phase 5: forecasts"). ▲ and ▼ mark the chances that rose or fell
  clearly in a month, beyond the simulation's noise and beyond what the season does to every
  company's.

Example headlines from that run (public filings):

- *Douglas J Herrington sold 1,000 AMZN shares for $251.5K (avg $251.50/share)* (Form 4)
- *Berkshire Hathaway Inc and Warren E Buffett bought 2,668,508 shares of Class A Common Stock
  (LEN) for $206.7M* (Form 4)
- *Adobe Inc. Reports Record Q3 Fiscal Year 2026 Results and Raises Full Year Targets* (8-K, with
  its press release)
- *Tesla, Inc. Reports Third Quarter 2026 Production, Deliveries, and Deployments* (8-K)
