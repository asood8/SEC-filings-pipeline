# Commands

| Command | What it does |
|---|---|
| `make setup` | First-time setup: `make sync` plus git hooks |
| `make sync` | Install all workspace packages and dev tools into `.venv`, with CPU-only PyTorch (the `ml` group, for training the timeline model; never in an image) |
| `make up` / `make down` | Start (and wait until healthy) / stop the local stack |
| `make ps` / `make logs` | Stack status / follow logs |
| `make llm-up` / `make llm-down` | Start (and pull the default LLM and embedding models) / stop the optional local LLM |
| `make migrate` | Apply database migrations (`uv run alembic revision --autogenerate -m "..."` creates one) |
| `make api` | Run the API locally with auto-reload |
| `make pipeline` | Run every pipeline stage locally, with discovery every 10 minutes |
| `make images` | Build the service container images (`make image-api` builds one) |
| `make lint` | ruff (lint + format check) and mypy |
| `make fmt` | Auto-fix lint issues and format code |
| `make test` | Run all tests |
| `make web-install` / `make web` | Install the website's dependencies / run it with hot reload on :3000 |
| `make web-check` | Lint, type-check, test, and build the website |
| `make web-types` | Regenerate the website's API types from the API's OpenAPI schema |
| `make tf-check` / `make tf-fmt` | Check the Terraform code (fmt, validate, tests on mock providers, free-tier allowlist) / format it |
| `make tf-init` / `make tf-plan` / `make tf-apply` | Production: connect to the state in R2, plan from `production.tfvars` into `production.tfplan`, apply exactly that plan ([infra/terraform/README.md](../infra/terraform/README.md#first-apply)) |
| `scripts/retry-vm-capacity.sh` | Retry creating the A1 VM through "Out of host capacity" every minute, at 2 OCPU/12 GB or 1/6 (`SIZES`), rotating availability domains and applying only plans that create the instance, then finish it (volume, attachment, Atlas access) and grow a smaller VM once a capacity report says there is room ([runbook](runbook.md#oracle-idle-reclamation-and-capacity-errors), ADR-0020) |
| `uv run filings-discovery fetch-transcripts` | Store new earnings-call transcripts from the companies' own sites (`config/transcript_sources.toml`, ADR-0022): robots.txt honored, a second between requests to one site, no SEC calls; a nightly job in production |
| `uv run filings-summarize-calls` | Summarize the stored transcripts' Q&A (each exchange, then the call's takeaways) with the configured LLMs, newest calls first; the nightly job's second step |
| `uv run filings-call-benchmark --model <name>` | Score the labeled earnings-call exchanges (`config/call_summary_eval.json`): latency, failures, fact recall, forbidden claims, grounding |
| `uv run filings-r2-usage` | Check R2's free tier with Cloudflare's own numbers (`CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_ANALYTICS_TOKEN`); a daily job in production |
| `make k8s-tools` / `make k8s-check` | Install kubectl, kubeconform, and kubeseal (checksums verified) / render and validate the Kubernetes manifests |
| `make obs-up` / `make obs-down` | Start / stop the optional local trace and metrics viewer (Grafana on :3001) |
| `make loadtest` | Load-test a running API with k6 (`make api-loadtest` runs the API with rate limits raised) |
| `make backup-drill` | Dump the local database, restore it into a throwaway database, and check every table matches |
| `make audit` | Check the locked Python and website dependencies for known vulnerabilities |
| `uv run filings-benchmark --model <name>` | Compare 8-K summarization across models: latency, failures, fact recall and forbidden claims (labeled 8-Ks), grounding |
| `uv run filings-search-eval` | Score keyword, semantic, and hybrid search against labeled queries (`config/search_eval.json`) |
| `uv run filings-replay discovered --accession <no>` | Reprocess one filing (also `--form-type`, `--status`, or `parsed`) |
| `uv run filings-rebuild-key-fields --form-type 4` | Rewrite parsed filings' Postgres key fields (Form 4 owner CIKs and transaction lines too) from their MongoDB payloads, after a key-field change; no SEC calls, no events |
| `uv run python scripts/synthetic_data.py --create --database-url <throwaway>` | Fill a throwaway database with years of synthetic, production-shaped data (resumes if interrupted; `--drop` deletes it) |
| `uv run python scripts/measure_queries.py --database-url <throwaway>` | Time and explain every regular query on it, flagging sequential scans of large tables |
| `uv run python scripts/rank_companies.py [--count 100] [--cache DIR]` | Rank the US companies not on the watchlist by 2025 revenue from their own SEC filings (XBRL frames, through the shared EDGAR client), listing the ones it leaves out and why |
| `uv run filings-timeline download` / `build` / `stats` | The timeline model's dataset (ADR-0024): fetch SEC's bulk files (the submissions archive and the quarterly insider data sets, about 2.4 GB, through the shared EDGAR client), build every company's filing timeline since 2006 from them, and write a report on it; everything under `~/.cache/filings/timeline` |
| `uv run filings-timeline baselines [--sample N] [--rescore]` | Fit the timeline model's classical baselines (rate, calendar, Hawkes) on 2006-2021 and score them on 2022-2023 and 2024 on (`models/baselines.md`, about 45 minutes): the bar the neural model has to clear; `--rescore` scores the saved models again without fitting |
| `uv run filings-timeline train [--sample N] [--validation-sample N] [--epochs N] [--device cpu\|cuda]` | Train the timeline model's neural network (ADR-0024, phase 2; needs the `ml` dependency group, which `make sync` installs) and score it on 2022-2023 with the baselines' code (`models/neural/neural.md`); the test years are left for the gate |
| `uv run filings-timeline gate [--model DIR]` | Score the chosen neural model on the test years (2024 on) against the gate's bar (ADR-0024): `gate.md` and `gate.json` beside the model, a line in `models/gate-log.jsonl`; exit status 0 passed, 1 failed, 2 not scored. Refuses a model scored there already: the test years judge each model once. Scoring only (2.5 minutes on a laptop's CPU), so it can run on the downloaded weights, or in the Kaggle notebook (`GATE`) |
| `uv run filings-timeline seed` | Write the watchlist companies' history into `company_events` in the database `DATABASE_URL` names (ADR-0024, "Phase 3: events in production"): the built dataset until its end, then the filing lists in the downloaded submissions archive. Run once per new insider data set; running it again adds nothing. Production: runbook "Timeline events: the seed" |
| `uv run filings-timeline-score [--days N] [--accession X] [--rescore]` | Score parsed filings with the timeline model (`TIMELINE_MODEL_DIR`; the parser image has it in `/opt/timeline-model`) into `timeline_scores`: those filed in the last N days (90) without a score, the ones parsed before scoring was on. No SEC calls, no events. Exit 1 if any failed. Run it from the laptop through a port-forward, not in the parser's pod (runbook, "Timeline events: the seed, and scores") |
| `uv run filings-timeline forecast-check [--window validation\|test] [--model DIR] [--companies N] [--workers N]` | Judge the timeline model's 90-day forecasts of rare filing types against what followed (ADR-0024, "Phase 5: forecasts"): on the validation years it fits each type's calibration and writes `models/forecasts/calibration.json` and `validation.md`; the test years (2024 on) judge that calibration once, with the owner's OK, adding which types passed (`test.md`, a line in `models/forecast-log.jsonl`; a further one needs `--again REASON`). About 1.5 hours on 8 cores for every company; laptop CPU, no training |
| `uv run filings-timeline follows` | Count what came within 90 days after each kind of filing at large companies, 2006 to 2023, and list what clearly differs from usual (ADR-0024, "What follows an unusual filing"): writes `models/follows/timeline_follows.json`, to copy into `libs/common/src/filings_common/`, and `follows.md`. About 20 seconds, no model |
| `uv run filings-timeline-forecast [--cik N] [--calibration FILE]` | The nightly forecasts (the timeline-forecast CronJob, parser image): each watchlist company's chance of each rare filing type in the next 90 days, from its `company_events`, calibrated by `filings_common/timeline_forecast.json`, into `timeline_forecasts` (one row a company a day; 30 days and each quarter's first kept). Refuses a calibration fitted for another model. Exit 1 if any company failed |
| `uv run filings-timeline package --owner <Kaggle username>` | Write the folders to upload to Kaggle for a training run on its GPUs (ADR-0024, "Phase 2: training on Kaggle"): the dataset, the Hawkes baseline and the package's wheel with SHA-256s, and the training notebook (`libs/timeline/kaggle/train.py`) |
| `uv run filings-admin grant <email>` | Make a signed-in account the admin who reviews company suggestions (`revoke` undoes it) |
| `uv run filings-oci-inventory` | List what exists in the Oracle account and check its spending guardrails with a read-only key (`OCI_INVENTORY_*`); a daily job in production |
| `make oci-status` / `make oci-stop` / `make oci-off` | The Oracle account's off switch, with your own key: what could be billed and what was spent; stop every VM; or delete every VM and volume after a typed confirmation |
| `uv run filings-healthcheck <process>` | The workers' liveness check (e.g. `filings-parser`): exits 1 if its loop stopped beating |
