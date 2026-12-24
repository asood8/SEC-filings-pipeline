# Measurements

Taken on the development laptop unless a line says otherwise. The timeline model's results are in
[ADR-0024](adr/0024-filing-timeline-model.md).

**Load test** (k6, `make loadtest`, on the development laptop with the whole stack running):
8,627 requests in 2¼ minutes, browsing rising to 100 requests/s plus 5 searches/s, with no errors.
Filing and company pages: median 4 ms, p95 18 ms; lists: p95 11 ms; 96% served from the Redis
cache. Searches: median 5 ms; the slowest 5% take about 2 s, because a search the cache hasn't
seen waits at most 2 s for the CPU-only embedding model before answering from keywords alone.

**Model benchmark** (`filings-benchmark`, llama3.2:3b on the laptop's CPU, all 22 local 8-Ks,
each labeled by hand with the facts a correct summary states and the claims the filing
contradicts): all 22 summarized, median 46 s, p95 109 s. The summaries state 86% of the labeled
facts. 5 of 22 make a claim the filing contradicts, such as "Oracle cancels Larry Ellison's plan"
(Ellison cancelled it himself) or a year-to-date growth rate given as the quarter's, and 2 contain
a number the filing doesn't (the grounding check flags those). A prompt with explicit rules against
those slips didn't reduce them ([ADR-0010](adr/0010-local-llm-in-compose-and-default-model.md)).

**Search quality** (`filings-search-eval`, 20 labeled queries over the local filings): hybrid
search (the default) ranks a relevant filing first for every query (mean reciprocal rank 1.00)
and finds 97% of the relevant filings in its top 10. Weighting Form 4s' semantic matches at half
cut their share of the top 5, for queries about other forms, from 54% to 30%. Keyword search's
mean reciprocal rank went from 0.83 to 0.94 once it learned other words for what summaries say
("CFO" for "Chief Financial Officer", "purchase" for "bought") and stopped matching Costco's
ticker COST for "costs"; "stock" for "shares" took "stock gift" from one of seven gifts to all
seven ([ADR-0011](adr/0011-search-and-public-api.md)).

**Query plans at volume** (`scripts/synthetic_data.py` and `scripts/measure_queries.py`, on
synthetic data for 500 companies over 10 years: 452,000 filings, 13 times what the watchlist
gathers in a decade): every page of the feed takes under 2 ms of SQL after an index fix (it used
to sort all filings: 249 ms), and filtered semantic search fills its pages (an 8-K filter returned
nothing at that volume). Keyword search for a word most documents contain still takes 1–2 s there
([runbook, "Capacity planning"](runbook.md#capacity-planning)).

**In production** (Oracle's free Arm VM, 2 cores), an 8-K's summary takes the local model about 5.5
minutes, against 46 seconds on the laptop. Form 4 summaries come from a template and have a queue of
their own, so they don't wait behind 8-Ks
([ADR-0017](adr/0017-kubernetes-manifests.md)). The load test hasn't been run against the VM.
