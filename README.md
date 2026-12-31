# Filingwire: SEC filings, summarized and scored as they arrive

[![CI](https://github.com/asood8/SEC-filings-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/asood8/SEC-filings-pipeline/actions/workflows/ci.yml)

**Live at [www.filingwire.app](https://www.filingwire.app)** ·
[API docs](https://api.filingwire.app/docs) ·
[How it's built](#architecture) ·
[Design decisions](docs/adr/README.md)

Filingwire watches the SEC for new filings from 499 of the largest US public companies. It
summarizes each one in plain English, marks the ones that are unusual for that company, and alerts
people on Discord, Slack, or email. It has run in production since November 14, 2026, on free tiers
only: the hosting bill is $0 a month.

![A filing's page: Intercontinental Exchange completes its acquisition of MarketAxess, with the summary, an "Unusual" badge, and why the model found it unusual](docs/images/filing-page.png)

## Highlights

- **An event-driven pipeline in production.** Six services, built around Kafka topics
  (Redpanda), run on Kubernetes (k3s) on one free Arm server. A merge to `main` is tested, built, and deployed by
  GitHub Actions and Argo CD; Terraform defines everything outside the cluster. More than 5,500
  filings had been through it by December 24, 2026.
- **A transformer trained on 6 million filing events.** It learns when companies file what, marks each
  new filing that breaks its company's pattern, and says why in words. It also forecasts 20 rare
  filing types, such as late reports and auditor changes, for the next 90 days.
  [Results below](#the-timeline-model).
- **Summaries from a self-hosted LLM, measured.** On 22 hand-labeled 8-Ks, Llama 3.2 3B states 86% of
  the key facts. A check flags numbers and names the filing doesn't contain. It can't catch every
  mistake: 5 of the 22 summaries make a claim the filing contradicts, so every page links the
  original. [Measurements](docs/measurements.md)
- **Built to be operated.** One trace follows a filing through every service. There are 20 alert
  rules, nightly backups, a [runbook](docs/runbook.md), more than 1,800 automated tests, and
  [24 design records](docs/adr/README.md) that say why each part exists.

Also on the site: hybrid keyword and semantic search, insider buying and selling, upcoming earnings
calls, Q&A summaries of past ones, and Atom and calendar feeds. [Every feature](docs/features.md)

**Stack:** Python, FastAPI, Pydantic, and SQLAlchemy; Redpanda (Kafka API); Postgres with pgvector,
MongoDB Atlas, Valkey, and Cloudflare R2; PyTorch for training and NumPy for inference; llama.cpp
with Gemini as a fallback; React, TypeScript, and Vite; k3s, Terraform, Argo CD, GitHub Actions,
Cloudflare Tunnel, and OpenTelemetry with Grafana Cloud.

> Summaries are generated automatically and may contain errors. Nothing here is investment advice;
> always check the original filing, linked from every record.

## Architecture

```mermaid
flowchart LR
  SEC[("SEC EDGAR")] -->|"rate-limited fetch"| D["discovery"]
  D -->|"raw documents"| R2[("Cloudflare R2")]
  D -->|"filing + outbox event"| PG[("Postgres")]
  PG --> RELAY["outbox relay"]
  RELAY --> T1{{"filings.discovered"}}
  T1 --> P["parser"]
  TM["timeline model<br>(NumPy)"] --> P
  P --> M[("MongoDB")]
  P --> T2{{"filings.parsed"}}
  T2 --> S["summarizer"]
  S <--> LLM["llama.cpp or<br>Gemini fallback"]
  S --> T3{{"filings.ready"}}
  T3 --> N["notifier"]
  N --> CH["Discord, Slack, email"]
  TM --> F["nightly forecasts"]
  F --> PG
  WEB["React site"] --> API["FastAPI"]
  API --> PG
```

Each stage is a separate service. Some design choices worth a look:

- **Transactional outbox.** Every event is written in the same database transaction as the change
  it announces, so a crash can't lose an event or emit a phantom one.
  ([ADR-0004](docs/adr/0004-service-runtime-libraries-and-patterns.md))
- **Idempotency on the accession number.** Redeliveries and full replays never duplicate filings
  or announcements. ([ADR-0007](docs/adr/0007-8k-items-summaries-and-replay.md))
- **One SEC rate limit for all workers.** A token bucket in Redis, updated by an atomic Lua
  script. ([ADR-0004](docs/adr/0004-service-runtime-libraries-and-patterns.md))
- **LLM failover with circuit breakers**, plus a deterministic grounding check on every LLM
  summary. ([ADR-0008](docs/adr/0008-llm-providers-failover-and-exhibits.md),
  [ADR-0009](docs/adr/0009-grounding-check-for-llm-summaries.md))
- **One alert per subscription and filing**: a notification row for each pair, delivered under a
  row lock, so redeliveries and full replays never alert twice (a crash between sending an alert
  and recording it is the one gap); webhook targets are restricted to official Discord and Slack
  URLs. ([ADR-0012](docs/adr/0012-notifier-and-exactly-once-alerts.md))
- **Sign-in without handling passwords**: Google's ID token is verified against Google's
  published keys, then exchanged for the API's own HttpOnly session cookie; only a hash of each
  session token is stored. ([ADR-0013](docs/adr/0013-sign-in-and-sessions.md))
- **One trace per filing**: the outbox stores each event's trace context and Kafka headers carry
  it, so a single OpenTelemetry trace follows a filing from discovery through every service to
  its alert. ([ADR-0016](docs/adr/0016-observability.md))
- **Hybrid search in Postgres**: full-text and vector results merged with reciprocal rank
  fusion, degrading to keywords when the embedding model is down.
  ([ADR-0011](docs/adr/0011-search-and-public-api.md))
- **Security reviewed**: request bodies capped before they are read, mail sent over verified
  TLS, model text escaped in every channel and feed, sessions hashed and CSRF-checked, every
  GitHub Action pinned to a commit, and pods that run as non-root with read-only filesystems, no
  capabilities, and network policies. ([ADR-0013](docs/adr/0013-sign-in-and-sessions.md),
  [ADR-0012](docs/adr/0012-notifier-and-exactly-once-alerts.md),
  [ADR-0019](docs/adr/0019-image-ci-and-deploy.md),
  [ADR-0017](docs/adr/0017-kubernetes-manifests.md))

Every component's reason for existing is recorded in the
[architecture decision records](docs/adr/README.md).

## The timeline model

A company's filings form a pattern: quarterly reports, yearly insider awards, the odd
surprise. The model is a small transformer (1.1 million parameters) that reads a company's recent
filings and gives the rate at which each kind of filing should come next. A filing that arrives when
its rate is very low is unusual for that company.

It was trained on 6 million filing events from 15,970 companies (2006 to 2021), on Kaggle's free
GPUs. The bar it had to clear was written down before it was scored on the test years (2024 on), once:

| On the test years (lower is better) | Neural model | Hawkes process, the best baseline | Bar |
|---|---:|---:|---:|
| Loss per non-routine filing (negative log-likelihood) | 0.77 | 1.72 | 1.67 |
| The same, once an hour has passed without a filing | 5.38 | 6.14 | 6.14 |
| Calibration error | 0.087 | 0.123 | 0.133 |

For its forecasts, the model simulates each company's next 90 days 32 times. Of 21 rare filing types,
20 passed a check on 68,958 forecasts from the test years: they beat the industry's average rate on
every one of the 20, with an AUC between 0.73 and 0.95. Only those 20 are shown. The weakest is the
amended quarterly report (10-Q/A): the model expected 862 and 559 came.

![Apple's forecast table: six rare filing types with their chance for Apple as a bar and a number, for all companies and for its industry group, and an arrow on the one whose chance fell clearly in a month](docs/images/forecasts.png)

In production there is no PyTorch: a NumPy forward pass, matched to PyTorch's by a test, scores each
filing as it is parsed, within the parser's 256 MiB of memory. The model sees each filing's type,
timing, and a few details, such as an insider trade's size. It has never seen a stock price, and it
doesn't say whether news is good or bad.
[ADR-0024](docs/adr/0024-filing-timeline-model.md) has the full record, including what didn't work.

## Quickstart

Prerequisites: Docker with Compose v2, [uv](https://docs.astral.sh/uv/), and `make`, plus
[Node.js 24](https://nodejs.org/) for the website. On Windows, work inside WSL2.

```sh
make setup   # install Python 3.12, all packages, dev tools, and git hooks
make up      # start Postgres, Redpanda, Valkey, MongoDB (creates .env on first run)
make test    # run the tests (integration tests need the stack from `make up`)
make down    # stop the stack (data is kept)
```

### Running the pipeline locally

SEC requires every automated request to identify its sender. Before running anything that
contacts SEC, set **your own** contact email as `SEC_CONTACT_EMAIL` in `.env`.

```sh
make up && make migrate                    # stack + database schema
uv run filings-discovery load-companies    # SEC ticker map -> companies; flags config/watchlist.toml
uv run filings-discovery run               # new filings -> object store + Postgres + outbox
uv run filings-outbox-relay                # outbox -> Redpanda topics (runs until Ctrl+C)
uv run filings-parser                      # filings.discovered -> MongoDB + filings.parsed
uv run filings-summarizer                  # filings.parsed -> summaries + filings.ready
uv run filings-notifier                    # filings.ready -> Discord / Slack / email alerts
uv run filings-index                       # build the search index (embeddings need EMBEDDING_MODEL)
make api                                   # http://127.0.0.1:8000, interactive docs at /docs
make web-install && make web               # the website on http://localhost:3000
```

Or run every stage at once, with discovery every 10 minutes: `make pipeline` (Ctrl+C stops it).

To watch traces, metrics, and logs: `make obs-up`, set
`OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` in `.env` (see `.env.example`), restart the
services, and open http://localhost:3001 (dashboards "Filingwire: Pipeline" and "Filingwire: API";
traces under Explore, Tempo; logs under Explore, Loki). With the endpoint
unset, telemetry is off and costs nothing.

Sign-in needs a Google OAuth client ID (Google Cloud console, APIs & Services, Credentials: a
"Web application" client with `http://localhost` and `http://localhost:3000` as authorized
JavaScript origins; no secret needed) in `.env` as `GOOGLE_CLIENT_ID`. Open the website as
`localhost`, not `127.0.0.1`, so the session cookie is shared with the API.

8-K summaries need an LLM: set `GEMINI_API_KEY` (free from Google AI Studio, no billing needed)
and/or a local model. `make llm-up` runs Ollama in Docker and pulls `llama3.2:3b` and the
`nomic-embed-text:v1.5` embedding model; then set `LLM_MODEL=llama3.2:3b` and
`EMBEDDING_MODEL=nomic-embed-text:v1.5`. Form 4 summaries need neither. Other tools (all of them: [docs/commands.md](docs/commands.md)):

```sh
uv run filings-discovery fetch-exhibits    # download EX-99 exhibits for 8-Ks found before exhibits
uv run filings-replay parsed --form-type 4 # re-summarize history (also: discovered, to reparse)
uv run filings-rebuild-key-fields --form-type 4  # refill Form 4 key fields from MongoDB
```

The API's endpoints are described in [docs/api.md](docs/api.md).

## Local services

All bound to `127.0.0.1`. Credentials are throwaway local values in `.env`.

| Service | Address | Production counterpart |
|---|---|---|
| Postgres 18 + pgvector | `localhost:5432` | same image on k3s |
| Redpanda (Kafka API) | `127.0.0.1:19092` | same image on k3s |
| Valkey | `localhost:6379` | same image on k3s |
| MongoDB 8.0 | `localhost:27017` | MongoDB Atlas M0 |
| Ollama (optional, `make llm-up`) | `localhost:11434` | llama.cpp server on k3s |
| Grafana + Tempo + Prometheus (optional, `make obs-up`) | `localhost:3001` | Grafana Cloud |

Details and memory budget: [ADR-0003](docs/adr/0003-local-development-stack.md).

## Repository layout

```
libs/common/          shared code (filings_common): settings, events, EDGAR client, rate limiter,
                      object store, database models + migrations, outbox relay, consume loop
libs/timeline/        the timeline model's dataset, baselines and evaluation (filings_timeline, ADR-0024)
services/             one package per pipeline stage: discovery, parser, summarizer, notifier, api
config/               watchlist.toml: the companies discovery follows
web/                  the website: Vite + React + TypeScript, static files for Cloudflare Pages
tests/fixtures/       real EDGAR documents used by the parser tests, and slices of SEC's bulk data
docs/PROJECT_BRIEF.md spec, architecture, and build plan
docs/*.md             features, measurements, the API, every command
docs/adr/             architecture decision records
docs/runbook.md       operating the production system: alerts, deploys, secrets, backups
docker/               the Dockerfile for the service images
scripts/              helpers for `make pipeline`, `backup-drill`, `k8s-tools`, and `k8s-check`;
                      synthetic data and query measurements at volume; ranking companies to add
deploy/               Kubernetes manifests (Kustomize, Sealed Secrets, Argo CD), and Grafana
                      dashboards and alert rules
.github/workflows/    CI, image builds and deploys, the dependency audit (dependabot.yml: weekly updates)
infra/terraform/      the cloud resources outside the cluster, for $0 a month (see its README)
loadtest/             the k6 load test of the API
docker-compose.yml    local backing services
```

## Status

Live and maintained. The [build plan](docs/PROJECT_BRIEF.md#8-build-plan) has nine phases. What is left
is in the hardening phase: a load test against the production server (the
[laptop's](docs/measurements.md) is done), a comparison of small language models on it, and a restore
drill from a production backup.

## License

[MIT](LICENSE). Filing content in `tests/fixtures/` comes from SEC EDGAR, which is public.
