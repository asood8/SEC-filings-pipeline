# Runbook

What to do when something happens to the production system: one k3s node on Oracle Cloud
(ADR-0017), the cloud resources around it (Terraform, ADR-0018), container images from GHCR
(ADR-0014), and telemetry in Grafana Cloud (ADR-0016). One section per situation; commands are
meant to be copied.

**The cluster and the accounts don't exist yet** (Phase 7). The commands follow the manifests in
`deploy/`; the `rpk` commands and the backup drill were tried against the local stack. The first
time something here turns out different in production, fix this file.

Background: [deploy/k8s/README.md](../deploy/k8s/README.md) (install, sealing secrets, one-off
commands, upgrades) and [infra/terraform/README.md](../infra/terraform/README.md) (accounts,
applying, reaching the cluster, Terraform state).

- [Before you start](#before-you-start)
- [Alert: No new filings in 24 hours](#alert-no-new-filings-in-24-hours)
- [Alert: Dead-letter topic not empty](#alert-dead-letter-topic-not-empty)
- [Alert: Alerts not going out](#alert-alerts-not-going-out)
- [Alert: Consumer stalled](#alert-consumer-stalled)
- [Alert: Pipeline service not reporting](#alert-pipeline-service-not-reporting)
- [Alert: R2 free tier half used](#alert-r2-free-tier-half-used)
- [Alert: R2 usage not measured](#alert-r2-usage-not-measured)
- [Alert: Atlas free tier half used](#alert-atlas-free-tier-half-used)
- [Alert: Atlas usage not measured](#alert-atlas-usage-not-measured)
- [Alert: Postgres backup missing](#alert-postgres-backup-missing)
- [Alert: Postgres backup shrank](#alert-postgres-backup-shrank)
- [Alert: Earnings-call transcript overdue](#alert-earnings-call-transcript-overdue)
- [Alert: Timeline scores failing](#alert-timeline-scores-failing)
- [Alert: Watchlist ticker unknown](#alert-watchlist-ticker-unknown)
- [Alert: Company list not loaded](#alert-company-list-not-loaded)
- [Dead letters: inspect, fix, replay, trim](#dead-letters-inspect-fix-replay-trim)
- [Deploys and rollbacks](#deploys-and-rollbacks)
- [Pausing Argo CD for hands-on work](#pausing-argo-cd-for-hands-on-work)
- [Rotating secrets](#rotating-secrets)
- [Email alerts: delivery and the daily limit](#email-alerts-delivery-and-the-daily-limit)
- [Dependency audit fails](#dependency-audit-fails)
- [Updating a GitHub Action](#updating-a-github-action)
- [Dependency update pull requests](#dependency-update-pull-requests)
- [Updating a container image](#updating-a-container-image)
- [Updating Swagger UI](#updating-swagger-ui)
- [SEC 429s and fair access](#sec-429s-and-fair-access)
- [Swapping the local LLM model](#swapping-the-local-llm-model)
- [Changing search ranking or the embedding model](#changing-search-ranking-or-the-embedding-model)
- [Amended filings: checking a link](#amended-filings-checking-a-link)
- [Earnings-call transcripts: checking and fixing a source](#earnings-call-transcripts-checking-and-fixing-a-source)
- [Company suggestions: the admin, and adding a company](#company-suggestions-the-admin-and-adding-a-company)
- [Timeline events: the seed, and scores](#timeline-events-the-seed-and-scores)
- [Once a year: k3s certificates](#once-a-year-k3s-certificates)
- [Oracle idle reclamation and capacity errors](#oracle-idle-reclamation-and-capacity-errors)
- [Backups and restores](#backups-and-restores)
- [Capacity planning](#capacity-planning)
- [The website's Content-Security-Policy](#the-websites-content-security-policy)

## Before you start

Open the SSH tunnel to the Kubernetes API (infra/terraform/README.md, "Reaching the cluster").
Everything below is `kubectl` from your machine; the namespace is `filings`.

```
kubectl -n filings get pods,cronjobs                 # what runs, restarts, last schedules
kubectl -n argocd get applications                   # SYNC STATUS and HEALTH of filings, sealed-secrets
kubectl top pods -n filings                          # CPU and memory now (k3s ships metrics-server)
kubectl -n filings logs deploy/summarizer --since=1h
kubectl -n filings logs deploy/parser --previous     # the last run of a crashed container
kubectl -n filings exec redpanda-0 -- rpk group describe parser summarizer notifier
kubectl -n filings exec -it postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

- **Pipeline commands** (`filings-replay`, `filings-index`, `filings-benchmark`) run in the
  summarizer's pod, which can reach Postgres, MongoDB, the LLM, and the embeddings server:
  `kubectl -n filings exec deploy/summarizer -- <command>`. Pods started any other way are shut
  out by the NetworkPolicies. A command shares the container's 256 Mi memory limit with the
  running summarizer, so run one at a time. `filings-rebuild-key-fields` ships with the parser
  instead: `kubectl -n filings exec deploy/parser -- filings-rebuild-key-fields --form-type 4`
  rewrites Form 4 key fields and transaction lines from MongoDB, for example after a migration
  adds a key-field table (it calls nothing at SEC and publishes nothing).
- **Logs** go to Grafana Cloud as well as stderr (since 2026-11-18, kept 14 days; ADR-0016):
  Explore, Loki, `{service_name="filings-summarizer"}` (or `filings-api`, `filings-notifier`, ...),
  narrowed with `|= "dead-lettering"` and the like. A line logged during a span links to its trace
  in Tempo; on stderr the same line ends with `trace_id=… span_id=…`. Not exported, so only in
  `kubectl -n filings logs` (current and previous run of each container): uvicorn's access log
  (one line per request; each request has a span instead) and lines past 120 a minute per process.
- **Dashboards:** "Filingwire: Pipeline" and "Filingwire: API", in the "Filingwire" folder.
- **Locally**, the same tools: `docker compose exec redpanda rpk ...`, `uv run filings-replay ...`.

## Alert: No new filings in 24 hours

Warning. Nothing was discovered (`stage=discovered`), or nothing reached a summary
(`stage=summarized`), in the last 24 hours. It is only checked from Tuesday 12:00 to Saturday
12:00 UTC, so every window covers SEC filing hours.

1. **A US federal holiday** (or the day after one) fires it: EDGAR takes no filings. Silence the
   alert in Grafana until the next business day.
2. **`discovered`:** discovery runs every 10 minutes as a CronJob.

   ```
   kubectl -n filings get cronjob discovery           # LAST SCHEDULE under 10 minutes ago, SUSPEND False
   kubectl -n filings get jobs --sort-by=.status.startTime | tail -3
   kubectl -n filings logs job/<newest discovery job>
   ```

   - SEC 403 or 429 errors: [SEC 429s and fair access](#sec-429s-and-fair-access).
   - A settings error about `SEC_CONTACT_EMAIL`: the `sec-edgar` Secret is missing or empty
     ([Rotating secrets](#rotating-secrets)).
   - Valkey connection errors: the shared SEC rate limiter lives there, and discovery stops rather
     than call SEC unthrottled. Check the valkey pod.
   - It runs but polls no companies: load the watchlist,
     `kubectl -n filings create job --from=cronjob/load-companies load-companies-now`.
3. **`summarized` only:** filings are found but stop after that. In order:
   - The outbox relay: `kubectl -n filings logs deploy/outbox-relay --since=1h`. Unpublished
     events (in psql): `SELECT count(*) FROM outbox WHERE published_at IS NULL;`
   - Consumer lag: `kubectl -n filings exec redpanda-0 -- rpk group describe parser summarizer`.
   - Dead letters: [Dead letters](#dead-letters-inspect-fix-replay-trim).

Form 4s are summarized without the LLM and are most filings, so an LLM outage alone rarely fires
this rule; the lag and dead-letter rules catch it.

## Alert: Dead-letter topic not empty

Warning, fires at once. A stage gave up on a message (its retries ran out, or the error was
permanent) and moved it to `<topic>.dlq`. Nothing reads those topics, so the alert keeps firing
until the topic is trimmed. Follow [Dead letters](#dead-letters-inspect-fix-replay-trim).

## Alert: Alerts not going out

Warning. Alerts to users on the named channel have been pending for over an hour. The notifier
tries them again by itself, up to an hour apart, for three days, and then marks them failed; fix
the cause within that time and nothing is lost.

```
kubectl -n filings logs deploy/notifier --since=2h | grep "not delivered yet\|waits"
kubectl -n filings exec -i postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT s.channel, n.last_error, count(*), min(n.created_at) AS oldest
FROM notifications n JOIN subscriptions s ON s.id = n.subscription_id
WHERE n.status = 'pending' GROUP BY 1, 2 ORDER BY 3 DESC;
SQL
```

- **email, "refused our login":** see [Email alerts](#email-alerts-delivery-and-the-daily-limit).
- **email, "daily email limit":** more alerts matched than the limits allow; they go out as the
  past day's emails age out.
- **discord or slack, 429 or 5xx on every alert:** an outage at the service (its status page says).
  On one alert only: that user's webhook; nothing to do.
- **Don't wait for the next attempt:**
  `UPDATE notifications SET retry_at = now() WHERE status = 'pending';`

## Alert: Consumer stalled

Warning. A consumer group has had messages waiting for two hours and settled none of them
(handled, skipped, or dead-lettered). A backlog alone doesn't fire it: an earnings day, a replay,
or a new company's backfill can keep the summarizer hours behind while it works through the queue
(the dashboard's "Messages handled per hour, by group" shows it moving). Until 2026-11-29 this was
"Consumer lag high" (over 100 messages for 15 minutes), which fired for every backlog.

```
kubectl -n filings exec redpanda-0 -- rpk group describe <group>   # LAG per partition, members
```

- **A replay is running.** A replay of 8-Ks goes through the local LLM at minutes per filing (up
  to about 5 on two laptop cores), so 100 8-Ks take hours, but each one settles: a replay fires
  this only if the LLM stops answering.
- **summarizer:** 8-Ks behind is normal after a busy day (minutes each with the local model);
  Form 4s have their own group, `summarizer-form4`, which should never be far behind, since a
  template summarizes them. If it is, look for embedding or database errors in the log. For 8-Ks,
  look for failovers and circuit-breaker messages in its log. Then the llm pod:
  `kubectl -n filings describe pod -l app.kubernetes.io/name=llm` (restarts, `OOMKilled`). If the
  local model is down and Gemini answers 429 (free daily quota used up), the backlog waits for one
  of them; nothing is lost. An llm pod killed every few 8-Ks, with memory rising after each one,
  is keeping past prompts in RAM: check its arguments still include `--cache-ram 0` (ADR-0017).
- **parser, notifier:** repeated retries in the log point at a dependency: MongoDB Atlas for the
  parser (see the IP note under [Oracle](#oracle-idle-reclamation-and-capacity-errors)), Postgres
  for the notifier (webhook and SMTP errors don't hold up its queue).
- **A stuck consumer:** the relay and the consumers keep a heartbeat, and their liveness probe
  (`filings-healthcheck <process>`) restarts one whose loop stops beating (ADR-0017). A process
  that is alive but making no progress can still be restarted by hand, which is always safe
  because redelivered messages are handled idempotently:
  `kubectl -n filings rollout restart deployment/<name>`.
  To see what the probe sees: `kubectl -n filings exec deploy/<name> -- filings-healthcheck <process>`.

## Alert: Pipeline service not reporting

Critical, fires at once. A long-running service (`filings-outbox-relay`, `-parser`,
`-summarizer`, `-notifier`, `-api`) sent metrics in the last day but not in the last 10 minutes.
Every process exports `filings.process.up` once a minute from its start (the dashboard's
"Services reporting"), so a quiet API counts too (before 2026-11-29 it didn't until its first real
request, and quiet deploys fired this).

- **All of them at once:** the telemetry path, not the services. Check the collector:
  `kubectl -n filings logs deploy/otel-collector --since=30m`. A 401 or 403 means the Grafana
  Cloud token was revoked or expired ([Rotating secrets](#rotating-secrets)).
- **One of them** (the deployment is the name without `filings-`):

  ```
  kubectl -n filings get pods -l app.kubernetes.io/name=<deployment>
  kubectl -n filings describe pod -l app.kubernetes.io/name=<deployment>   # Events at the bottom
  kubectl -n filings logs deploy/<deployment> --previous
  ```

  - `OOMKilled`: it outgrew its memory limit. The limits add up to the 9 GiB budget
    (ADR-0017, enforced by `tests/test_k8s_manifests.py`), so raising one means lowering another.
  - `ImagePullBackOff`: the tag in `deploy/k8s/overlays/production/images/kustomization.yaml`
    on the `production` branch doesn't exist in GHCR (or is `main`'s placeholder, after a plain
    commit was pushed there by hand), or the GHCR package isn't public.
  - `CrashLoopBackOff` right after start: usually a missing Secret or setting; the log says which.
- **Stopped on purpose:** it fires for up to a day. Silence it.

## Alert: R2 free tier half used

Warning. The daily `r2-usage` job found over half of a monthly R2 free allowance used: storage
(10 GB), Class A operations (1 million writes and lists in 30 days), or Class B (10 million
reads). R2 bills past the allowance and has no cap, so act before 100%.

```
kubectl -n filings logs job/$(kubectl -n filings get jobs -l app.kubernetes.io/name=r2-usage \
  -o jsonpath='{.items[-1:].metadata.name}')     # each allowance's numbers
```

- **Storage:** usually backups. Their bucket expires them after `backup_retention_days`
  (Terraform, 30 by default): lower it and apply. Raw filings grow with the watchlist, about
  20 MB a month at 99 companies.
- **Class A** (writes): normal use is a few thousand a month (one write per new filing and
  exhibit, one per nightly backup). Far more means something writes in a loop: check the
  discovery and backup jobs' logs and recent replays. Lists count too.
- **Class B** (reads): the parser reads each raw filing once; a replay of `discovered` reads
  them all again. Repeated replays add up.
- **An unknown operation type** in the log was counted as Class A, the safe side; if it is free
  in Cloudflare's price list, add it to `FREE` in `filings_common/r2_usage.py`.

## Alert: R2 usage not measured

Warning. The `r2-usage` job reported in the last week but not in the last 50 hours, so the alert
above can't fire. `kubectl -n filings get cronjob r2-usage` (last schedule) and the latest job's
log, as above. A 400 or 403 from Cloudflare's analytics API means the `cloudflare-analytics`
token was revoked or lost its Account Analytics: Read permission ([Rotating
secrets](#rotating-secrets)).

## Alert: Atlas free tier half used

Warning. The daily `atlas-usage` job (06:53 UTC) found over half of the free MongoDB Atlas
cluster's 512 MB used: data plus indexes, as Atlas counts it. Past 512 MB Atlas refuses writes,
and the parser dead-letters every new filing.

```
kubectl -n filings logs job/<the newest atlas-usage job>   # "MongoDB Atlas: 52.10% ... (266.8 MB of 512 MB ...)"
```

Documents expire after `DOCUMENT_RETENTION_DAYS`, so the use should level off at about that
many days of filings (see [Capacity planning](#capacity-planning)). If it keeps
growing past that, or the watchlist grew: lower `DOCUMENT_RETENTION_DAYS` in
deploy/k8s/base/config.env (MongoDB deletes the now-expired documents within minutes of the
parser's next start; they can be parsed again from R2 while R2 keeps them, `raw_retention_days`).
Freeing space shows in dbStats at once, so the next day's run clears the alert.

## Alert: Atlas usage not measured

Warning. The `atlas-usage` job reported in the last week but not in the last 50 hours, so the
alert above can't fire. `kubectl -n filings get cronjob atlas-usage` (last schedule) and the
latest job's log. "couldn't read MongoDB Atlas's usage: ServerSelectionTimeoutError" means Atlas
can't be reached from the VM: the same cause stops the parser (its IP access list, see
[Oracle](#oracle-idle-reclamation-and-capacity-errors), or an Atlas outage).

## Alert: Postgres backup missing

Warning. No nightly backup (03:30 UTC) has reported an upload to R2 for 28 hours. The job's
last step, `filings-backup-report`, runs only after the dump and the upload both succeeded, so
one of them failed, or the job didn't start. Older backups are still in the bucket (30 days).

```
kubectl -n filings get cronjob postgres-backup                   # LAST SCHEDULE
kubectl -n filings get jobs -l app.kubernetes.io/name=postgres-backup
kubectl -n filings describe job <the newest>                     # events: deadline, OOMKilled
kubectl -n filings logs job/<the newest> -c dump                 # pg_dump's error
kubectl -n filings logs job/<the newest> -c upload               # rclone's error
```

- **upload failed with 401 or 403:** the `r2-backups` token was revoked or lost access to the
  bucket ([Rotating secrets](#rotating-secrets)).
- **dump failed:** Postgres was down or the password changed; or the dump outgrew the job's
  2 GiB scratch volume (`sizeLimit` in deploy/k8s/base/postgres-backup.yaml). "Connection
  refused" in the dump's first second while Postgres runs normally is the network policy not yet
  admitting the new pod: the dump waits for `pg_isready` since 2026-11-18, when that failed every
  try (`kubectl -n filings get pod postgres-0` shows no restart in that case).
- **No job at all:** the node was down at 03:30 for over an hour (`startingDeadlineSeconds`).
- **report failed** while upload succeeded: the dump is in R2; the alert clears after the next
  night. The report's log says why.

Then [run a backup now](#backups-and-restores) and check that the alert clears.

## Alert: Postgres backup shrank

Critical. Last night's dump is under half the size of the largest in the past 8 days (among dumps
that leave out the same tables: the report labels each with its `--excluded-data`, so changing
what the dump leaves out doesn't fire it). The database only grows, so it probably lost data: a
volume recreated empty, a mistaken restore, or a dump of the wrong database. The backups from before the drop are the good ones, and the bucket's
lifecycle rule deletes each one 30 days after it was made: act before they expire.

```
kubectl -n filings exec postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -c "SELECT count(*) FROM filings" -c "SELECT count(*) FROM users"'
```

- **The counts look right:** something big was deleted on purpose (synthetic test data, a
  pruned table). The alert clears itself within 20 hours.
- **They don't:** stop anything that writes (scale the deployments to 0), keep a copy of the
  newest good dump outside the bucket, and restore from it (below).

## Alert: Earnings-call transcript overdue

Warning. A company with a transcript source (config/transcript_sources.toml, ADR-0022) filed an
earnings 8-K three weeks ago and no transcript of that call is stored. Companies post one within
days, so its source probably broke. Nothing else is affected: the 8-K and its summary are fine.

```
kubectl -n filings logs job/<the newest call-transcripts job> -c fetch   # "no transcript yet for ..."
```

Then follow [Earnings-call transcripts: checking and fixing a source](#earnings-call-transcripts-checking-and-fixing-a-source).
The alert clears the night after the transcript is stored, or once the 8-K is past the lookback
(120 days).

## Alert: Timeline scores failing

Warning. The parser couldn't score one or more filings with the timeline model in the last hour
(ADR-0024, "Phase 3: scores"). Those filings were parsed, summarized and alerted on as usual,
just without a score.

```
kubectl -n filings logs deploy/parser | grep "couldn't score"   # the error, with a traceback
```

A filing's company events that the model can't read (a new event type the vocabulary doesn't
have, say) fail every time; a database hiccup fails once. After fixing the cause, score the
missed filings again from the laptop, as in step 4 of
[Timeline events: the seed, and scores](#timeline-events-the-seed-and-scores), with `--days 7`
and without `--rescore`. The alert clears an hour after the last failure.

## Alert: Timeline forecasts failing

Warning. The nightly timeline-forecast job couldn't forecast one or more watchlist companies
(ADR-0024, "Phase 5: forecasts"). The others were forecast; the ones that failed keep their last
forecast, which the company page dates.

```
kubectl -n filings logs job/$(kubectl -n filings get jobs -l app.kubernetes.io/name=timeline-forecast \
  --sort-by=.metadata.creationTimestamp -o name | tail -1 | cut -d/ -f2) | grep "couldn't forecast"
```

The same causes as a failing score: an event type the model doesn't know fails every night; a
database hiccup fails once. After the fix, forecast the companies again by hand (see
[Timeline forecasts](#timeline-forecasts)). It clears 26 hours after the failed run.

## Alert: Timeline forecasts not made

Warning. The timeline-forecast job reported in the last week but forecast no company in the
last 50 hours: it didn't run, stopped before its first company (it refuses a calibration fitted
for another model: "the calibration was fitted for the model ..." in its log), or died before
its telemetry went out (out of memory, the 3-hour deadline). The company pages' forecasts are
getting older but stay up, dated.

```
kubectl -n filings get cronjob timeline-forecast
kubectl -n filings get jobs -l app.kubernetes.io/name=timeline-forecast
kubectl -n filings describe job <the newest>   # OOMKilled, DeadlineExceeded, image pull
```

An OOM kill means the 160 MiB limit is too tight for a company's events: see
[Timeline forecasts](#timeline-forecasts) for the memory it was measured at.

## Alert: Watchlist ticker unknown

Warning. The daily company load (`load-companies`, 05:17 UTC) found a ticker in
config/watchlist.toml that SEC's ticker map doesn't have. The rest of the list loaded as usual,
and a company already on the watchlist under that ticker stays on it, so discovery keeps polling
it until the file changes. Nothing is lost meanwhile.

```
kubectl -n filings logs job/<the newest load-companies job>   # "tickers not found in SEC's ticker map: ..."
```

Find out which of three it is (the company's page on sec.gov, or its latest 8-Ks):

- **It stopped trading** (taken private, merged away): its last 8-Ks say so (items 2.01 and
  3.01, a Form 25, a Form 15). Remove the ticker from the watchlist, with a line in the file's
  header. AES left this way on 2026-12-02.
- **It changed ticker:** put the new one in its place.
- **A typo** in a ticker just added: fix it.

The alert clears after the next daily load with the fixed file (or run `load-companies` by
hand: `kubectl -n filings create job --from=cronjob/load-companies load-companies-now`).

## Alert: Company list not loaded

Warning. The daily `load-companies` job hasn't finished a load in 50 hours (it records the
count above at the end of every load). Discovery still polls the companies it has; what waits
is SEC's new tickers and any watchlist change. Look at its runs:
`kubectl -n filings get jobs | grep load-companies`, then the failed one's log. SEC being down
for a day is the usual cause, and the next run catches up.

## Dead letters: inspect, fix, replay, trim

| Dead-letter topic | Stage that gave up | How to replay |
|---|---|---|
| `filings.discovered.dlq` | parser | `filings-replay discovered --accession <no>` |
| `filings.parsed.dlq` | summarizer | `filings-replay parsed --accession <no>` |
| `filings.ready.dlq` | notifier | Re-publish the dead letters themselves (step 4) |
| `calls.summarized.dlq` | notifier (earnings-call Q&A alerts) | Re-publish them to `calls.summarized`, as for `filings.ready` (step 4) |

1. **See what is there.** Each message's key is the filing's accession number (`call-<id>` for
   an earnings call's Q&A). Note each
   partition's HIGH-WATERMARK for step 6.

   ```
   kubectl -n filings exec redpanda-0 -- rpk topic describe filings.parsed.dlq -p
   kubectl -n filings exec redpanda-0 -- rpk topic consume filings.parsed.dlq --offset :end \
     --format '%p/%o %k %h{%k=%v  }\n'
   ```

   The headers say why: `dlq.error` (the exception, first 1,000 characters), `dlq.attempts`,
   `dlq.source` (original topic/partition/offset), and `traceparent`, whose second field is the
   trace ID. `--offset :end` reads what is there now and stops.
2. **Find the cause.** The consumer logged `dead-lettering <topic>@<offset> after <n> attempt(s)`
   with the error, and the trace in Tempo shows every attempt:
   `kubectl -n filings logs deploy/summarizer --since=24h | grep -A 3 dead-lettering`.
3. **Fix it:** deploy a code fix ([Deploys](#deploys-and-rollbacks)), correct the data, or, if it
   was an outage that has ended (LLM, Atlas, a webhook), nothing.
4. **Replay.** Replays write outbox rows, which the relay publishes; every consumer is idempotent,
   so a replay never duplicates a filing or an alert.

   ```
   kubectl -n filings exec deploy/summarizer -- filings-replay parsed \
     --accession 0000320193-26-000101 --accession 0000320193-26-000102
   ```

   `--form-type 8-K` replays a whole form type, and `--status` (discovered replays only) a status.
   **`filings.ready.dlq`** can't be replayed from Postgres: the summarizer announces a filing as
   ready only once. Re-publish the dead letters instead; the notifier sends only alerts that are
   still pending (ADR-0012):

   ```
   kubectl -n filings exec redpanda-0 -- rpk topic consume filings.ready.dlq --offset :end \
     --format '%k %v\n' > ready-dlq.txt
   # keep only the lines to deliver again ("<accession no> <event JSON>"), then:
   kubectl -n filings exec -i redpanda-0 -- rpk topic produce filings.ready --format '%k %v\n' \
     < ready-dlq.txt
   rm ready-dlq.txt
   ```

   They start new traces (their trace headers aren't copied). Alerts marked `failed` (a deleted
   webhook, a refused address) are permanent and are not sent again.
5. **Check.** In psql: `SELECT accession_no, status FROM filings WHERE accession_no IN ('...');`
   shows `ready` or `notified` once through. `rpk topic describe` again: no new dead letters.
6. **Trim** the topic, so the alert resolves (within a few minutes):

   ```
   kubectl -n filings exec redpanda-0 -- rpk topic describe filings.parsed.dlq -p   # same as in step 1?
   kubectl -n filings exec redpanda-0 -- rpk topic trim-prefix filings.parsed.dlq --offset end --no-confirm
   ```

   If a dead letter arrived after step 1, trim only what you handled, partition by partition, to
   the high watermarks you noted: `rpk topic trim-prefix filings.parsed.dlq -p 2 -o 5 --no-confirm`.

## Deploys and rollbacks

Argo CD keeps the cluster equal to `deploy/k8s/overlays/production` on the **`production`
branch**, polling every 3 minutes. Only the image workflow (`.github/workflows/images.yml`,
ADR-0019) moves that branch: for each push to `main` that changes the code or anything under
`deploy/`, once that commit's images are in GHCR and CI has passed on it, it pushes a **deploy
commit** (that commit of `main` with the image tags set) to `production`. A push to `main`
therefore goes live 5 to 20 minutes later, never before its images. Each sync runs the migrations
Job first (wave -1), then rolls out the rest.

```
kubectl -n argocd get application filings -w                                      # SYNC STATUS, HEALTH
kubectl -n argocd get application filings -o jsonpath='{.status.sync.revision}{"\n"}'   # the deploy commit it runs
kubectl -n argocd get application filings -o jsonpath='{.status.operationState.message}{"\n"}'
kubectl -n filings logs job/migrate                                               # last migration run
kubectl -n argocd annotate application filings argocd.argoproj.io/refresh=normal --overwrite   # check git now
git fetch origin && git log -1 origin/production   # "Source commit <SHA>": the commit of main it runs
```

The web UI shows the same with more detail: `kubectl -n argocd port-forward svc/argocd-server
8080:443` (deploy/k8s/README.md has the sign-in).

**A push that didn't deploy:** open its run under **Actions → Images**. CI failed or was cancelled
on that commit (the deploy job says so: re-run CI, then the deploy job); "Production already
deploys ..." (a newer commit is already out); or no run at all (the push changed nothing the
workflow watches, such as docs only). If the application reports that it can't find the
`production` branch, no deploy has run yet (a new repository or fork): run the workflow by hand
(**Actions → Images → Run workflow** on `main`), which creates it; don't push `main` there, since
its image tags are a placeholder.

**Roll back** one of two ways, then fix `main`:

1. **Deploy an older commit** (the usual way). **Actions → Images → Run workflow**, branch
   `main`, with `commit` set to the commit of `main` to go back to (a `Source commit` from an
   earlier deploy, or one from `git log`) and **rollback** ticked; or, with the GitHub CLI,
   `gh workflow run images.yml --ref main -f commit=<SHA> -f rollback=true`. Its images are
   normally still in GHCR, so nothing is built: the run checks CI's result on that commit (it must
   have passed) and pushes the deploy commit, in a few minutes. Let a queued Images run finish
   first: a run started by hand and a push's waiting run replace each other.
2. **Push an earlier deploy commit back** (no Actions involved; Argo CD picks it up within
   3 minutes):

   ```
   git fetch origin
   git reflog show origin/production    # deploy commits this clone has fetched, newest first
   git push --force origin <deploy commit>:refs/heads/production
   ```

   A deploy commit's SHA is also in the Images run that made it (its last notice, "deploy commit
   <SHA>"), and in Argo CD's history:
   `kubectl -n argocd get application filings -o jsonpath='{range .status.history[*]}{.revision}{"  "}{.deployedAt}{"\n"}{end}'`.
   If your clone doesn't have it, `git fetch origin <full SHA>` gets it while GitHub still keeps
   it. Push only deploy commits (their subject starts with "Deploy"): a plain commit of `main` has
   placeholder image tags, and nothing could start.

**Then fix `main`:** revert the change (`git revert <commit>`, several:
`git revert <oldest>^..<newest>`; `git push`) or fix it forward. Until then, the next push that
the workflow deploys brings the bad change back with it, and so does re-running the bad commit's
Images run. A revert on its own also rolls back, but if it changes code it waits for a full image
build (10 to 20 minutes).

Not `kubectl rollout undo`, `kubectl edit`, or `kubectl set image`: self-heal undoes them within
minutes. Argo CD's own History and Rollback refuses to run while automated sync is on, and would
leave git and the cluster disagreeing anyway.

**When the commit you roll back from added a migration,** the older code doesn't know the
database's revision, so after the rollback the migrations Job fails ("Can't locate revision") and
blocks the sync. Fix forward instead, or downgrade the schema first, while the new image still
runs, then roll back. A downgrade can drop data (a removed column), so
[run a backup](#backups-and-restores) first:

```
kubectl -n filings exec deploy/summarizer -- python -c \
  'from alembic import command; from filings_common.db import alembic_config as c; command.current(c())'
kubectl -n filings exec deploy/summarizer -- python -c \
  'from alembic import command; from filings_common.db import alembic_config as c; command.downgrade(c(), "-1")'
```

## Pausing Argo CD for hands-on work

Self-heal undoes manual changes to anything git sets, such as replica counts. To stop parts of the
system for a while (a restore, a long investigation), pause automated sync first:

```
kubectl -n argocd patch application filings --type merge -p '{"spec":{"syncPolicy":{"automated":null}}}'
```

Stop every writer, and the CronJobs that write:

```
kubectl -n filings scale deployment api outbox-relay parser summarizer notifier --replicas=0
kubectl -n filings patch cronjob discovery -p '{"spec":{"suspend":true}}'
kubectl -n filings patch cronjob load-companies -p '{"spec":{"suspend":true}}'
```

To resume, from a checkout of `main`, re-apply the Applications (they come from git, not from
Argo CD itself); Argo CD restores the replica counts. Git doesn't set `suspend`, so resume the
CronJobs yourself:

```
kubectl apply -k deploy/argocd
kubectl -n filings patch cronjob discovery -p '{"spec":{"suspend":false}}'
kubectl -n filings patch cronjob load-companies -p '{"spec":{"suspend":false}}'
```

## Email alerts: delivery and the daily limit

Email alerts go out through Oracle Cloud Email Delivery from `Filingwire <alerts@filingwire.app>`
(replies go to contact@), signed with DKIM (ADR-0012). Two limits keep it inside the free 100 a
day: the notifier sends at most `EMAIL_DAILY_LIMIT` (90) in any 24 hours, and at most
`EMAIL_DAILY_LIMIT_PER_USER` (20) to one account, and Oracle's quota stops at 95 a day. An email
past a limit waits, up to three days.

```
kubectl -n filings logs deploy/notifier --since=24h | grep -i "email\|smtp"
kubectl -n filings exec -i postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT n.status, n.last_error, count(*)
FROM notifications n JOIN subscriptions s ON s.id = n.subscription_id
WHERE s.channel = 'email' AND n.created_at > now() - interval '2 days'
GROUP BY 1, 2;
SQL
```

- **A limit was reached:** an account's alerts match more than 20 filings a day (a keyword alert on
  every company, in earnings season), or everyone's more than 90. The emails go out later; the
  Discord and Slack ones aren't held. Raising the total costs money past 100 a day.
- **SMTP 535 (authentication):** the credentials were revoked or rotated. The emails wait for
  three days ("Alerts not going out" fires after an hour). Make new ones for
  `filings-smtp` (infra/terraform/README.md, "Email alerts") and reseal the `smtp` Secret.
- **Mail lands in spam:** check the console's Email Delivery, Email Domains page shows DKIM
  active, and that `dig TXT filingwire.app` has one SPF record including
  `rp.oracleemaildelivery.com`.
- **Turn email off:** `EMAIL_BACKEND=log` and `API_EMAIL_ALERTS=false` in
  deploy/k8s/overlays/production/config.env.

## Rotating secrets

The general procedure, for any Secret:

1. **Make the new credential** at the provider, keeping the old one valid for now.
2. **Seal the whole Secret again** (deploy/k8s/README.md, "Sealing a secret"). For a Secret with
   one key, without a plain copy on disk or in your shell history:

   ```
   read -rs VALUE        # paste the value, then Enter
   printf %s "$VALUE" \
     | kubectl create secret generic gemini -n filings --dry-run=client -o yaml \
         --from-file=GEMINI_API_KEY=/dev/stdin \
     | kubeseal --cert deploy/k8s/overlays/production/sealed-secrets/cert.pem --format yaml \
     > deploy/k8s/overlays/production/sealed-secrets/gemini.yaml
   unset VALUE
   ```

3. **`make k8s-check`, commit, push.** Once CI passes on it, the image workflow deploys it to
   `production` ([Deploys](#deploys-and-rollbacks)), Argo CD applies the SealedSecret, and the
   controller updates the Secret.
4. **Restart what reads it,** once Argo CD has synced that deploy: pods read Secrets at startup.
   `kubectl -n filings rollout restart deployment/<name>`. CronJobs use the new value on their
   next run.
5. **Check it works, then revoke the old credential.**
6. **Local development** has its own copies in `.env`. Change them there too if they are the same
   credential, and never print `.env` lines (check a value with code that prints only whether it
   is set, or its length).

| Secret: keys | New value from | Restart | Notes |
|---|---|---|---|
| `gemini`: `GEMINI_API_KEY` | Google AI Studio, API keys | summarizer | Delete the old key in AI Studio afterwards. |
| `sec-edgar`: `SEC_CONTACT_EMAIL` | Your address (personal rather than secret) | none: discovery and load-companies are CronJobs | SEC sees it in every request's User-Agent. |
| `smtp`: `EMAIL_SMTP_USERNAME`, `EMAIL_SMTP_PASSWORD` | OCI console: your user, SMTP credentials (a user can have two at once) | notifier | Delete the old SMTP credential. |
| `r2-raw-filings`: endpoint, key ID, secret | Cloudflare R2, Manage API tokens: Object Read & Write on `filings-raw` only | parser (discovery: next run) | Delete the old token. |
| `r2-backups`: endpoint, key ID, secret | The same, on `filings-backups` only | none: a CronJob | [Run a backup now](#backups-and-restores) to prove it, then delete the old token. |
| `cloudflared`: `TUNNEL_TOKEN` | Cloudflare Zero Trust, Networks, Tunnels: refresh the tunnel's token; then `terraform apply -refresh-only` and pipe `terraform output -raw tunnel_token` into kubeseal (infra/terraform/README.md) | cloudflared | Connectors that start with the old token are refused, so roll out right away; check `https://api.<domain>/healthz`. |
| `grafana-cloud`: endpoint, instance ID, `GRAFANA_CLOUD_API_TOKEN` | Grafana Cloud portal, Access Policies: a new token on the collector's policy | otel-collector | Delete the old token; "Pipeline service not reporting" clears within minutes if it fired. |
| `cloudflare-analytics`: `CLOUDFLARE_ANALYTICS_TOKEN` | Cloudflare, My Profile, API Tokens: a new token with only Account Analytics: Read | r2-usage | Delete the old token; the next daily run uses the new one (or start one: `kubectl -n filings create job --from=cronjob/r2-usage r2-usage-now`). |
| `unsubscribe`: `UNSUBSCRIBE_SECRET` | `openssl rand -hex 32` | notifier, api | The unsubscribe links in emails already sent stop working (the API answers "not a valid link"); recipients can still remove alerts on the website. |
| `postgres`: `POSTGRES_USER`, `POSTGRES_PASSWORD` | `openssl rand -hex 32` (URL-safe) | every Deployment (below) | The Secret sets the password only when the database is created, so change it in Postgres too (below). |
| `mongodb`: `MONGODB_URL` | `terraform apply -replace=module.atlas.random_password.database_user`, then pipe `terraform output -raw mongodb_url` into kubeseal | parser, summarizer | The old password stops working at the apply: seal and push right after. |

Not in the cluster, rotated where they live: Terraform's own credentials (`CLOUDFLARE_API_TOKEN`,
`MONGODB_ATLAS_CLIENT_ID`/`_SECRET`, `GRAFANA_AUTH`, the OCI API key in `~/.oci`), and, if you
added a Discord contact point in Grafana Cloud (alerts otherwise go to the stack's default email
contact point; ADR-0018), its webhook: make a new webhook in Discord, update the contact point,
delete the old webhook.

**`GOOGLE_CLIENT_ID` is configuration, not a secret** (the website embeds it). To change it, set it
in `deploy/k8s/overlays/production/config.env` (the API restarts by itself: the ConfigMap's name
changes) and in Terraform's `google_client_id` (the website's build on Pages), and push and apply
together. Sessions already issued stay valid.

**The Postgres password,** in order: change it in the database, seal and push the new Secret, then
restart. Between the first and last step new connections fail, so do it in one go:

```
read -rs NEW_PASSWORD
kubectl -n filings exec -i postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d postgres -v ON_ERROR_STOP=1' <<EOF
ALTER ROLE CURRENT_USER PASSWORD '$NEW_PASSWORD';
EOF
# seal and push the postgres Secret with POSTGRES_PASSWORD=$NEW_PASSWORD, wait for the sync, then:
kubectl -n filings rollout restart deployment/api deployment/outbox-relay deployment/parser \
  deployment/summarizer deployment/notifier
unset NEW_PASSWORD
```

## Dependency audit fails

The "Dependency audit" workflow (`.github/workflows/audit.yml`, on every push to `main`, every
pull request, and weekly on Mondays; locally `make audit`, which the workflow runs) checks every
package version in `uv.lock` with pip-audit (PyPI's advisory data) and the website's runtime
packages with `npm audit` (high and critical only). A new advisory fails it even when nothing in
the repository changed. It is separate from CI, so a failure doesn't block deploys.

1. **See what it found:** `make audit` locally names the package, the advisory, and the fixed
   version.
2. **Python:** upgrade the package in the lock file, then check and commit `uv.lock`. For a
   package that only comes in through another one, the fix may need that one upgraded instead.

   ```
   uv lock --upgrade-package <name>
   uv sync && make lint test && make audit
   ```

   The fix reaches production with the next image tag ([Deploys](#deploys-and-rollbacks)).
3. **Website:** `npm --prefix web update <name>` (or `npm --prefix web audit fix`), then
   `make web-check`, and commit `web/package-lock.json`. A nested dependency whose parent hasn't
   caught up can be pinned to a patched version with `overrides` in `web/package.json`. The fix
   reaches users with the next website build.
4. **No fix yet, or it can't affect this project** (the vulnerable feature isn't used): say why
   in the commit and skip that one advisory with `--ignore-vuln <ID>` on the pip-audit command in
   the `Makefile`; remove it once a fix is out. `npm audit` can't skip a single advisory: replace
   or drop the package.

## Updating a GitHub Action

Every `uses:` in `.github/workflows/` names a commit SHA, with the version it was in a comment
([ADR-0019](adr/0019-image-ci-and-deploy.md#consequences)): a tag can be moved to other code, a
SHA can't. Dependabot proposes newer versions weekly (next section). To move one by hand, read
its release notes, then:

```
gh api repos/<owner>/<action>/commits/<tag> --jq .sha   # e.g. actions/checkout, v7.0.2
```

Replace the SHA in every workflow that uses the action, update the version comment, and open a
pull request: CI runs the changed workflows, and `actionlint` (pre-commit) checks their syntax.

## Dependency update pull requests

Dependabot opens them on Mondays ([ADR-0023](adr/0023-dependency-updates.md)): one grouped pull
request per ecosystem for minor and patch updates (Python, website, actions, Terraform providers),
and one for each major update. Each release is at least a week old. For each:

1. Read the release notes and changelog in its description, for anything that changes behavior
   the project relies on.
2. Wait for the required checks. A Python group runs every test; a website group, the website
   job (`make web-check`, and the API types check); an actions group, `actionlint` and the changed
   workflows themselves; a Terraform group, `make tf-check`.
3. Terraform providers: after merging, `make tf-plan` should show no change you didn't expect
   before the next apply.
4. Merge with `gh pr merge <n> --merge`. If a grouped update breaks one package, comment
   `@dependabot ignore <package> minor version` (or `major version`) and fix it separately, or
   pin it in `pyproject.toml` / `web/package.json` with a note why.

Comments Dependabot understands: `@dependabot rebase`, `@dependabot recreate`,
`@dependabot ignore this major version`, `@dependabot ignore this dependency`.

## Updating a container image

Images are pinned by hand, each in every place it appears; move them together in one pull
request, after reading the release notes:

- Postgres (`pgvector/pgvector`), Valkey, Redpanda: `docker-compose.yml` and `deploy/k8s/base/`
  (Postgres also in `postgres-backup.yaml`). A major Postgres version needs a dump and restore
  ([Backups and restores](#backups-and-restores)); Redpanda and MongoDB upgrades go one feature
  version at a time.
- MongoDB (`mongo`, local only; production is Atlas), Ollama, the local viewer (`grafana/otel-lgtm`):
  `docker-compose.yml`.
- Python and uv: the `ARG`s at the top of `docker/service.Dockerfile`. Python's minor version
  matches `.python-version` (3.12); CI installs the latest uv.

`docker compose config` and the manifest tests run in CI; build the images (`make images`) and
start the stack (`make up`) before merging.

## Updating Swagger UI

The API's `/docs` page loads Swagger UI from jsDelivr, pinned to one version with Subresource
Integrity hashes (`services/api/src/filings_api/docs_page.py`): the browser refuses a file whose
hash differs, so a changed file breaks the page (blank, with an integrity error in the console)
instead of running. Dependabot doesn't see this pin. To move it:

1. Pick a `swagger-ui-dist` release at least a week old (`npm view swagger-ui-dist time`).
2. Download its tarball from the npm registry and check it against the registry's
   `dist.integrity` (`npm view swagger-ui-dist@<version> dist`).
3. Hash `package/swagger-ui-bundle.js` and `package/swagger-ui.css` from the tarball:
   `openssl dgst -sha384 -binary <file> | base64 -w0`, and check that
   `https://cdn.jsdelivr.net/npm/swagger-ui-dist@<version>/<file>` gives the same hash.
4. Put the version and both hashes in `docs_page.py`, run the API (`make api`), and open
   http://127.0.0.1:8000/docs: the operations list must render, with no console errors.

## SEC 429s and fair access

SEC's rules for automated access: **at most 10 requests per second**, and a **User-Agent naming
the application and a contact email**. Going over brings 429s, then a block of the address (a 403
page about the request rate) that lifts after about 10 minutes under the limit.

How the pipeline keeps to them (ADR-0004, `filings_common.edgar`):

- Every SEC request goes through `EdgarClient`, with the User-Agent
  `Filingwire <SEC_CONTACT_EMAIL>`.
- One token bucket in Valkey (key `ratelimit:sec`) is shared by every process: 5 requests/s,
  burst 1 (`SEC_RATE_LIMIT_PER_SECOND`, `SEC_RATE_LIMIT_BURST`; the settings refuse more than
  10 and 5). If Valkey is down, discovery fails instead of going unthrottled.
- 429, 500, 502, 503, and 504 answers and connection errors are retried with exponential backoff,
  honoring `Retry-After`, up to 5 attempts (`SEC_MAX_ATTEMPTS`). A 403 is not retried.
- The load: one submissions request per watchlist company per run (99 every 10 minutes, about
  20 s at 5 per second), plus each new filing's documents.

When 429s show up (the "SEC 429s" and "SEC responses per hour" panels on the Pipeline dashboard,
or `SEC returned 429` in discovery's log):

1. **Look for another client.** Anything that calls SEC outside `EdgarClient` and the cluster's
   Valkey (a script, a second deployment, a run pointed at another Redis) doesn't share the bucket.
2. **Slow down:** set `SEC_RATE_LIMIT_PER_SECOND=2` in `deploy/k8s/overlays/production/config.env`
   and push. Once the image workflow has deployed it ([Deploys](#deploys-and-rollbacks)), the
   next discovery run uses it.
3. **While blocked (403s), pause discovery,** so new runs don't extend the block:
   `kubectl -n filings patch cronjob discovery -p '{"spec":{"suspend":true}}'`. Self-heal leaves
   it alone, since git doesn't set `suspend` (check SUSPEND in `kubectl -n filings get cronjob`).
   Resume with `"suspend":false` after 10 minutes or more.
4. **Nothing is lost:** discovery reads each company's recent filings list and skips only accession
   numbers it already has, so filings from the pause are picked up by the next run, as long as
   they are within its 30-day lookback (`DISCOVERY_LOOKBACK_DAYS`; raise it for one run after a
   longer pause).

Never raise the limit above SEC's maximum or drop the contact email. If SEC writes to the contact
address, answer.

## Swapping the local LLM model

The summarizer's local model is llama.cpp's server in the `llm` Deployment (ADR-0017); Gemini is
the fallback. `filings-benchmark` runs the collected 8-Ks through models with the production
prompt and schema, and reports per model the median and p95 time, failures (errors or answers that
don't fit the schema), fact recall and summaries with forbidden claims (scored against the labeled
8-Ks in `config/summary_eval.json`, ADR-0008), and how many summaries contain numbers the filing
doesn't. With `--out`, it saves every summary with what it missed and any forbidden claim, for
reading side by side; read the misses before trusting a difference of a filing or two.

The labels cover the 22 8-Ks in the local database (accession numbers) and 7 8-K/As (ADR-0021;
scored once they are collected), so the quality columns only mean something there: production
collects other 8-Ks, and on the VM they read `n/a`. Compare
quality locally, with the same model file if it is a different quantization (Ollama can load a
GGUF file through a Modelfile, `ollama create`), and speed on the VM.

1. **Compare quality locally first** (Ollama):

   ```
   make llm-up                                          # starts Ollama, pulls llama3.2:3b
   docker compose exec ollama ollama pull <candidate>
   uv run filings-benchmark --model llama3.2:3b --model <candidate> --out bench-local.json
   ```

   All 22 labeled 8-Ks take about 25 minutes per model on the laptop; `--accession <number>`
   (repeatable) runs chosen ones. `--gemini` adds Gemini as a reference (it uses the free daily
   quota); `--runs 3` repeats each. After a change to the labels, `--rescore bench-local.json`
   scores the saved summaries again without calling a model. A prompt change is measured the same
   way: run before and after, and keep it only if fact recall or forbidden claims improve without
   costing grounding, failures, or much time (bump `PROMPT_VERSION`, ADR-0007). Read the
   summaries behind an improvement too: an error reworded past its pattern scores as fixed. Add
   such errors to the labels and rescore both runs before deciding (ADR-0010).
2. **Point the `llm` Deployment at the new file** in `deploy/k8s/base/llm.yaml`: `MODEL_FILE`,
   `MODEL_URL` (pinned to a Hugging Face commit: `.../resolve/<commit>/<file>`), `MODEL_SHA256`
   (from the file's Hugging Face page), and the server's `--model` path and `--alias`. Set
   `LLM_MODEL` in `deploy/k8s/base/config.env` to the alias: it is stored with every summary.
   `make k8s-check`, commit, push. Once the image workflow has deployed it, Argo CD replaces the
   pod, and its init container downloads the model once into the 8 Gi volume. The old file stays
   there (room for three or four 2 GB models); it is under `/mnt/k3s-data/local-path/` on the VM.
3. **Measure on the VM,** whose cores are slower than a laptop's (ADR-0017 suggests trying a Q4_0
   file, which llama.cpp repacks for the A1's ARM cores):

   ```
   kubectl -n filings exec deploy/summarizer -- filings-benchmark --model <alias> --limit 10 --out /tmp/bench.json
   kubectl -n filings exec deploy/summarizer -- cat /tmp/bench.json > bench-<alias>.json
   kubectl top pod -n filings -l app.kubernetes.io/name=llm      # during the run: under the 3 Gi limit?
   ```

   llama.cpp's server answers with the one model it loaded, whatever `--model` says, so compare
   models one deployment at a time. The live summarizer shares the server's single slot: run the
   benchmark when the summarizer's lag is 0, or its times include waiting. A model that needs
   more memory needs the budget in ADR-0017 revisited.
4. **Keep it or revert the commit.** To re-summarize past 8-Ks with the new model:
   `kubectl -n filings exec deploy/summarizer -- filings-replay parsed --form-type 8-K` (minutes
   per filing; the summarizer is hours behind until it finishes). Record the comparison in an ADR: the model
   choice is an open decision in the brief (§12).

Locally, `LLM_MODEL` in `.env` selects the Ollama model the pipeline uses.

## Changing search ranking or the embedding model

`filings-search-eval` measures search quality (ADR-0011). It runs the labeled queries in
`config/search_eval.json` through keyword, semantic, and hybrid search with the API's code, and
prints recall@5, recall@10, MRR, and how much of the top 5 Form 4s take. Run it locally before
and after changing fusion, the search documents, or the embedding model. Keep the change if the
numbers improve and no query gets much worse.

```
make up && make llm-up                      # Postgres, and Ollama with nomic-embed-text
uv run filings-search-eval --per-query --json data/eval-before.json
# make the change; then uv run filings-index if it changes the search documents (keywords,
# fields) or the embedding model (set EMBEDDING_MODEL first)
uv run filings-search-eval --per-query --json data/eval-after.json
```

- **Safe next to the running pipeline:** it only reads (read-only transactions). It waits for a
  busy embedding model instead of falling back to keywords the way the API does.
- **No embedding model:** without `EMBEDDING_MODEL`, or with the model down, it measures keyword
  search only and says why.
- **Other databases:** the labels fit the local database of the October 2026 watchlist run, and
  the tool lists any labeled filings it can't find. Against another database (production has
  other filings), relabel first; the label file's `description` says how the labels were made.
- **Vector size:** an embedding model with another vector size needs a migration first
  (ADR-0011).

## Amended filings: checking a link

A Form 4/A or 8-K/A is linked to the filing it amends when the parser saves it, or when that
filing arrives later (ADR-0021). To see what an amendment was linked to, and which lines of the
original it replaced:

```
SELECT accession_no, form_type, filed_at, amends_filed_at, amends_accession_no
FROM filings WHERE form_type LIKE '%/A' ORDER BY filed_at DESC LIMIT 20;
SELECT accession_no, line, code, shares, price_per_share, superseded_by
FROM form4_transactions WHERE superseded_by = '<amendment accession>';
```

- **`amends_accession_no` is NULL but `amends_filed_at` is set:** no collected filing matched, or
  two could not be told apart. Check the company's filings on that date. If the original is older
  than discovery's lookback (30 days), it was never collected; one discovery run with
  `DISCOVERY_LOOKBACK_DAYS=365` collects the year's missing filings (thousands of SEC requests
  and, for 8-Ks, LLM summaries: expect hours), after which the parser links the amendment.
- **Relinking after a fix to the rules:** `filings-rebuild-key-fields --accession <amendment>`
  (in the parser's pod) links it again and recomputes the lines from MongoDB.
- **After the migration that added amendments** (777e3b230648), run
  `filings-rebuild-key-fields --form-type 4` once: matching lines needs
  `form4_transactions.nature_of_ownership`, which older rows lack.

## Earnings-call transcripts: checking and fixing a source

Each night the `call-transcripts` job reads the sources in config/transcript_sources.toml: a
listing page and a link pattern, or address templates filled from each earnings 8-K's date
(ADR-0022). What was stored:

```
SELECT c.ticker, t.call_date, t.words, t.exchanges, t.source_url
FROM call_transcripts t JOIN companies c USING (cik) ORDER BY t.call_date DESC LIMIT 20;
```

To find why a company has none, open its investor site in a browser and compare with its source:

- **The site moved its transcripts** (a new listing page, a new file name): fix the source's
  `listing`, `link` or `urls`. A template's variables are listed at the top of the file; check a
  template by filling it for a past call (`filings_discovery.transcripts.fill`) and comparing
  with the real address. Ship it in the next discovery image.
- **The job's log says "not a usable transcript":** the document was found but has under 1,000
  words or no Q&A the splitter recognizes (filings_common.transcripts). A new way of introducing
  questions needs a rule and a test there; then bump `SPLITTER_VERSION`.
- **"robots.txt disallows" or HTTP 403:** the site now refuses automated requests. Remove the
  source: the project only reads sites that allow it.
- **"only https on the default port is fetched" or "is not a public address":** the source (or a
  redirect from it) points at plain http, another port, or a private address, which the job
  refuses (ADR-0022). A site that moved to http needs a look before anything changes; an address
  inside the cluster or the VPC means the site or its DNS is misbehaving.
- **The terms changed:** before adding a company or when a site's terms change, read its terms
  of use. A site whose terms bar automated access or downloads is not a source (ADR-0022).

Run the job by hand after a fix:

```
kubectl -n filings create job --from=cronjob/call-transcripts call-transcripts-manual
```

The job's second step, `summarize`, writes the Q&A summaries (`call_summaries`): each exchange,
then the takeaways, newest calls first, for up to 3 hours a night. A call whose summary failed
(every provider down) or that the budget didn't reach is tried the next night; its log says
which. After changing the prompts in `filings_summarizer/calls.py`, bump `CALL_PROMPT_VERSION`
(every call is summarized again, newest first) and compare with `filings-call-benchmark` first:
read the summaries behind any score change, as for the 8-K benchmark.

## Company suggestions: the admin, and adding a company

Signed-in visitors suggest companies on the website's `/suggest` page (one suggestion per person
per company, 10 open at a time). The admin reviews them on `/admin/suggestions`: grouped by
company, most asked-for first, with the notes people left (their emails partly hidden).

**Becoming the admin.** Sign in on the website once (that creates the account), then:

```
kubectl -n filings exec deploy/api -- filings-admin grant you@example.com
kubectl -n filings exec deploy/api -- filings-admin revoke you@example.com   # undo
```

The address isn't stored anywhere in the repository; the flag is a column on the account
(`users.is_admin`), and nothing in the API can set it. Locally: `uv run filings-admin grant ...`.
Reload the website afterwards: "Review everyone's suggestions" appears on `/suggest`.

**Adding a suggested company.**

1. Add its ticker to `config/watchlist.toml` (keep the companies already there) in a pull
   request. Locally, `uv run filings-discovery load-companies` reports an unknown ticker.
2. Merge. The Images workflow bakes the watchlist into the discovery image and moves the
   `production` branch; Argo CD syncs it ([Deploys and rollbacks](#deploys-and-rollbacks)).
3. Load the new watchlist now instead of at 05:17 UTC:
   `kubectl -n filings create job --from=cronjob/load-companies load-companies-now`.
   The next discovery run collects the company's filings from the previous 30 days. Keyword
   alerts skip them (ADR-0012, "Old news"). Their 8-Ks wait for the summarizer like any others,
   about 4 to 5 minutes each on the VM, so adding many companies at once delays other 8-Ks'
   alerts until the backlog clears: about 10 hours for the 100 added on 2026-11-18 (estimated).
   `scripts/rank_companies.py` ranks candidates by revenue from their SEC filings.
4. On `/admin/suggestions`, press "Mark ... added". It's refused until the company is on the
   watchlist, since everyone who suggested it then reads "Added" with a link to its page.

Declining needs no change anywhere; "Reopen" puts a decided company back in the waiting list.
More companies mean more SEC requests per discovery run and more summaries on busy days: check
[Capacity planning](#capacity-planning) past about 100 companies.

## Timeline events: the seed, and scores

`company_events` is each watchlist company's filing timeline, the timeline model's input
(ADR-0024, "Phase 3: events in production"). Discovery adds the filings in each company's list
on every poll, and the parser adds each Form 4 and 4/A with its details. Their history comes
from a one-time seed, run from the laptop with the bulk downloads (`filings-timeline download`
and `build`, under `~/.cache/filings/timeline`).

To seed production, or seed again after a new insider data set:

1. Reach the cluster (infra/terraform/README.md, "Reaching the cluster"), then forward
   Postgres to the laptop: `kubectl -n filings port-forward svc/postgres 15432:5432`.
2. In another terminal, point `DATABASE_URL` at it with the production user and password
   (`POSTGRES_USER`, `POSTGRES_PASSWORD` in `~/.config/filings/production.env`; the database is
   `POSTGRES_DB` in the production config), without printing them, and run
   `uv run filings-timeline seed`. About 960,000 rows for 500 companies, a few minutes.
3. Fill the events of the Form 4s parsed before the table existed, from their stored payloads
   (no SEC calls, no events out):
   `kubectl -n filings exec deploy/parser -- filings-rebuild-key-fields --form-type 4`, then
   the same with `--form-type 4/A`.
4. Score the filings parsed before (no SEC calls, no events out), from the laptop through the
   same port-forward, with the model's files from its release (the ones the parser image pins;
   each score records the model's hash):

   ```
   gh release download timeline-model-1 -p config.json -p weights.npz -D ~/.cache/filings/timeline-model-1
   TIMELINE_MODEL_DIR=~/.cache/filings/timeline-model-1 OPENBLAS_NUM_THREADS=1 \
     uv run filings-timeline-score --days 90 --rescore
   ```

   `--rescore` replaces the scores the parser gave before the seed, from a timeline that was
   still nearly empty. Not inside the parser's pod: a second process holding the model there
   would pass the container's 256 MiB limit (the parser alone holds about 160 MiB). About 3.6
   filings a second through the port-forward: 5,177 filings took 24 minutes on 2026-12-17
   (5,153 scored, 24 without an earlier event, none failed).
5. Close SSH again (set `ssh_ingress_cidr` back to null and apply).

Check it:

```sql
SELECT source, count(*), max(at) FROM company_events GROUP BY 1;
SELECT count(DISTINCT cik) FROM company_events;
SELECT f.form_type, count(*), avg(s.percentile) FROM timeline_scores s JOIN filings f USING
  (accession_no) GROUP BY 1;
```

The parser scores each filing as it parses it. A score that fails is logged ("couldn't score
... with the timeline model") and counted in `filings_timeline_scores_total{filings_outcome="failed"}`;
the filing goes on without one. Find the cause in the parser's logs, fix it, and score the
missed ones again with `filings-timeline-score` (step 4, without `--rescore`).

Seeding after a new insider data set (the 2026q4 one, out in January 2027, fills the Forms 4
filed before each company's first backfill): download into another data directory, so the
dataset the model was trained and gated on stays as it was:
`uv run filings-timeline --data-dir ~/.cache/filings/timeline-2027q1 download`, then `build`
and `seed` with the same `--data-dir`.

## Timeline forecasts

Each night at 08:10 UTC the timeline-forecast CronJob (parser image) forecasts every watchlist
company's next 90 days from its `company_events`: the chance of at least one filing of each rare
type, after the calibration in `libs/common/src/filings_common/timeline_forecast.json` (ADR-0024,
"Phase 5: forecasts"). One row a company a day in `timeline_forecasts`, with the model's own
numbers beside the calibrated ones; the job keeps 35 days and every quarter's first day's. A
company without a forecast from 28 to 35 days before also gets one as of 30 days before
(`made_on` then, `made_at` now), which the company page's ▲ and ▼ compare with: such a night
takes twice as long, and it's normal after new companies, a new model, or nights without the job.
Only the types in the calibration's `passed` list (those that passed the one check on the test
years) are ever shown.

Forecast companies again by hand (replaces today's rows; the same numbers for the same day):

```
kubectl -n filings create job --from=cronjob/timeline-forecast timeline-forecast-manual
```

or for a few companies, from the laptop through the port-forward of
[Timeline events](#timeline-events-the-seed-and-scores):
`TIMELINE_MODEL_DIR=~/.cache/filings/timeline-model-1 OPENBLAS_NUM_THREADS=1 uv run
filings-timeline-forecast --cik 320193`.

Memory and time, measured on the laptop with the dev database (99 companies, 2026-12-19):
148 MiB at most with 32 samples drawn 8 at a time (`nightly.BATCH`; 32 at once reached 192 MiB,
past the job's 160 MiB limit); the heaviest of the other 400 watchlist companies, traced from the
bulk data, needs less than the heaviest dev one (Dell). 94 seconds for the 99 dev companies, the
heaviest filers, on an idle laptop: under 10 minutes for the watchlist; longer on the VM, where
the job shares the cores with the summarizer's model. If a company ever needs more memory, lower
`BATCH` before raising the limit: the VM's memory budget has about 150 MiB to spare
(tests/test_k8s_manifests.py).

A new model needs a new calibration: `filings-timeline forecast-check` on the validation years
with its weights, then the test years once (with the owner's OK, as for the gate), and the new
`timeline_forecast.json` in the same change as the model. The job refuses a calibration fitted for
another model.

## Once a year: k3s certificates

k3s's own certificates (the API server's, the kubelet's, the clients') are valid for a year, and
k3s renews the ones within 90 days of expiry only when it starts. The VM was created on
2026-11-14, so they expire around **2027-11-14**; once they do, the node can't talk to its own API
server and every pod stops being managed. Between mid-August and the start of November 2027 (and
every year after), restart k3s once:

```
# reopen SSH for your address first (infra/terraform/README.md, "Reaching the cluster")
ssh -i ~/.ssh/filings_oracle ubuntu@<vm ip> 'sudo systemctl restart k3s'
ssh -i ~/.ssh/filings_oracle ubuntu@<vm ip> \
  'sudo openssl x509 -enddate -noout -in /var/lib/rancher/k3s/server/tls/serving-kube-apiserver.crt'
```

The second line prints the new expiry, a year out. The restart takes the API server down for under
a minute; pods keep running. A VM reboot (Oracle maintenance) renews them the same way, and moves
the next deadline to a year after that. Then close SSH again.

## Oracle idle reclamation and capacity errors

**Idle reclamation.** Oracle may reclaim (stop) an Always Free instance whose CPU (95th
percentile), network, and memory use all stay under 20% for 7 days. While the workloads run, the
loaded models and the data stores should keep memory above 20% of 12 GB (their requests alone add
up to 4.5 GiB); the risk is a VM that is stopped, or whose workloads are down, for a week. At the
smaller size (1 OCPU, 6 GB; ADR-0020) there are no models, but the data stores still hold more
than 20% (Redpanda alone reserves 1 GiB).

- **Check:** the OCI console, Compute, Instances, the instance, Metrics; or `kubectl top node`.
  Memory utilization must have data there: Oracle sees memory only through the Oracle Cloud
  Agent's monitoring plugin, which Terraform enables. If the chart is empty after the first boot,
  the agent isn't running (`sudo snap services oracle-cloud-agent` on the VM), and the VM's
  safety margin is gone: CPU and network are usually under 20%.
- **Not a keep-alive job:** burning CPU to look busy would take the cores the LLM needs. Memory
  is the margin, and the "Pipeline service not reporting" alert says within minutes if the
  workloads that hold it stop, long before the 7 days.
- **Reclaimed or stopped:** start it from the console (or `oci compute instance action --action
  START --instance-id "$(terraform output -raw vm_instance_id)"` with the OCI CLI). k3s starts at
  boot and Argo CD resyncs; the boot and block volumes are kept.
- **If the public IP changed,** run `terraform apply`: it updates Atlas's IP access list. Until
  then the parser and summarizer can't reach MongoDB. (The tunnel doesn't depend on the IP.)
- **Atlas M0 pauses after 60 days without connections:** only if the cluster was down that long.
  Resume it in the Atlas UI.

**"Out of host capacity"** when creating or starting the instance: Oracle has no free A1 host in
that availability domain right now. The configuration is fine.

- Run `terraform apply` again later (everything else is already created), or for a new instance
  try another `oci_availability_domain_number` in regions that have several.
- Or let `scripts/retry-vm-capacity.sh` do both: every minute it plans only the instance
  (`-target`) in the next availability domain, checks the plan creates nothing else, and applies
  it, for up to 24 hours (`INTERVAL`, `MAX_HOURS`; throttling, by Oracle or by R2 where the
  state lives, waits `THROTTLE_WAIT` and tries again; so does the network failing while it
  plans, and it releases a plan lock it finds left on this machine by a plan that was cut off,
  with no terraform running). An attempt takes about 12 seconds and
  touches nothing else. Attempts alternate between the sizes in `SIZES` (default `"2:12 1:6"`,
  OCPU:GB, largest first): Oracle often has room for the smaller one sooner (ADR-0020). Once the
  instance exists it records the domain and size in `production.tfvars` and finishes the VM in
  two checked steps. First the still-empty data volume (moved to that domain if it was in
  another) and its attachment, which the VM's bootstrap waits up to 20 minutes for. Then Atlas's
  entry for its IP, which Atlas's API refuses while the laptop's IP isn't on the service
  account's API access list (a home IP changes now and then): the VM runs anyway, and the log
  says to add the IP and run `make tf-plan` and `make tf-apply`. Ashburn refused about 2,700
  attempts over three days in October 2026; the laptop must stay awake for it.
- **A VM with the smaller size grows in place.** The same script, started again or still
  running, asks Oracle for a compute capacity report every `GROW_INTERVAL` seconds (5 minutes)
  and resizes the VM to 2 OCPU and 12 GB only once Oracle answers `AVAILABLE`. A resize reboots
  the VM, so it is never retried blindly. Once it has grown, delete the `small-vm` line in
  `deploy/k8s/overlays/production/kustomization.yaml` in a pull request: the local LLM and
  semantic search come back with the next deploy.
- **Ask Oracle by hand** with the capacity report itself, from
  `infra/terraform/tools/capacity-report` (`terraform init`, then `terraform apply` with
  `-var` for `region`, `compartment_ocid`, `availability_domain`, `ocpus`, and `memory_gbs`; it
  creates nothing).
- Don't terminate or `-replace` a working VM casually: a new one needs capacity again.
- Upgrading the account to Pay As You Go gets priority for capacity, but it bills what exceeds
  the free allowance instead of refusing it. It is the user's decision, and only with the
  guardrails below in place.
- If capacity never comes, brief §11 lists the fallbacks.

## Guardrails against charges

The free Oracle account refuses whatever exceeds Always Free. Its 30-day trial and a Pay As You Go
upgrade don't: they bill it. Seven layers keep the project at $0 either way (ADR-0018):

1. Variable validations refuse paid settings in Terraform.
2. Preconditions keep boot + data within 200 GB.
3. `check-free-tier.sh` refuses resource types not known to be free.
4. The tests prove the first three work (all in `make tf-check` and CI).
5. A **quota policy**, `filings-always-free` in the root compartment, which Oracle enforces:
   - Ampere A1 only, at most 2 OCPU and 12 GB in the whole tenancy;
   - block storage at 200 GB and two volumes per availability domain, no backups or replicas;
   - 35 unused services at zero.
6. A **$1 monthly budget** that emails `oci_budget_alert_emails` at the first cent charged and
   when the month's forecast reaches $1. It stops nothing, and it is slow: Oracle evaluates it
   once a day, on costs about a day old.
7. **`scripts/retry-vm-capacity.sh` refuses to run** without the quota policy, and its plan
   checks let it create only the VM, finish only its volume, attachment, and Atlas entry, and
   grow only the VM in place.
8. **A daily inventory** (the `oci-inventory` CronJob, 07:23 UTC): it lists everything in the
   account with a read-only key and alerts through Grafana on anything the project doesn't
   create, on a missing or weakened quota policy or budget, on any spend, and on its own
   silence. The "Oracle account" panel shows its three numbers, all 0 when all is well.
9. **Storage pinned to the VM's availability domain** once the VM exists (below).
10. **The off switch**: `make oci-status`, `make oci-stop`, `make oci-off` (below).

What they leave open:
- Storage spread over several availability domains, until layer 9 is switched on: layer 2 and
  the inventory cover it meanwhile.
- Services without quotas, such as MySQL.
- Outbound data past 10 TB a month, far beyond this traffic.

**Before upgrading to Pay As You Go:**
- Governance & Administration, Quota Policies: `filings-always-free` exists, with its
  statements.
- Billing & Cost Management, Budgets: `filings-stay-free` exists, with both alert rules and the
  right email.
- Cost Analysis shows $0 for the month.
- `make tf-plan` shows no change to the quota policy or the budget.

**After upgrading:**
- Check Cost Analysis daily for a week (`make oci-status` prints the month's spend too).
- Never lift a quota to make something fit: anything that needs more costs money.

**Once the VM exists**, pin storage to its availability domain: set
`oci_pin_storage_to_availability_domain = true` in `production.tfvars`, then `make tf-plan`
(the quota policy changes in place: two statements gain `where request.ad = ...`) and apply.
If the VM is ever moved to another domain, set it to false first.

**If an alert or Oracle's email says something costs money** (Oracle reports spend, Oracle
account has unexpected resources, or the budget's email):

1. `make oci-status`: the VMs and volumes that exist, and the month's spend. Billing & Cost
   Management, Cost Analysis, grouped by service, shows what is charged.
2. If it is something the project doesn't create, delete that in the console. If you didn't
   create it, someone else did: change the Oracle password, and delete API keys you don't
   recognize (Identity, your user, API keys).
3. To stop the VM's own costs at once and keep its data: `make oci-stop`. Start it again from
   the console (Compute, Instances, Start); the cluster comes back by itself.
4. To remove everything that can be billed: `make oci-off`. It asks you to type "delete
   everything", then terminates every VM and deletes every volume. The production database
   goes with them; restore the last nightly backup afterwards
   ([Backups and restores](#backups-and-restores), "After a VM rebuild"). The network, the
   quota policy and the budget stay, and cost nothing. Terraform will plan to create the VM
   and volume again: apply only when you want them back.

**Alert: Oracle guardrail missing.** The job's log (`kubectl -n filings logs job/<newest
oci-inventory job>`) says which: the quota policy, the budget, or a second region. If you didn't
change it, treat the login as stolen (step 2). `make tf-plan` shows what to put back.

**Alert: Oracle account not checked.** The `oci-inventory` CronJob hasn't reported for 50 hours:
check its runs and logs (an expired or deleted key answers HTTP 401). The other three Oracle
alerts can't fire meanwhile, so run `make oci-status` by hand.

**A new kind of resource.** The first time the VM exists, the inventory may count a kind it
doesn't know (Oracle lists some of a VM's parts separately). If the log names a harmless one,
add it to `EXPECTED` in `libs/common/src/filings_common/oci_inventory.py`.

## Backups and restores

| Data | Where | Backup | If it is lost |
|---|---|---|---|
| Postgres: filings, summaries, search index, users, subscriptions, alerts sent | postgres-0's 10 Gi volume | Nightly `pg_dump --format=custom` at 03:30 UTC to R2: `filings-backups/postgres/filings-<UTC time>.dump`, kept 30 days (Terraform `backup_retention_days`, at most 90). Without the search embeddings' rows (`filing_embeddings`), which `filings-index` rebuilds | Restore (below), then rebuild the embeddings |
| MongoDB Atlas M0: parsed filings and call transcripts, kept half a year (`DOCUMENT_RETENTION_DAYS`) | Atlas | None (M0 has no backups) | Parse the last half year's filings again from the raw filings: `filings-replay discovered` (the parser reads R2, not SEC); transcripts are fetched again only within their 120-day lookback |
| Raw filings and exhibits, kept half a year (Terraform `raw_retention_days`) | R2 `filings-raw` | None beyond R2's own durability | Public on EDGAR, but no tool fetches them again today |
| Redpanda topics | redpanda-0's volume | None | The relay recreates topics; `filings-replay` republishes from Postgres |
| Valkey | Memory | None | Disposable (rate limits, cache) |
| Sealed Secrets key | kube-system | Exported by hand to a password manager (deploy/k8s/README.md) | Every secret must be sealed again |
| Terraform state | Your machine | Your own copy (infra/terraform/README.md, "State") | `terraform import` |

**Check last night's backup.** Two alerts watch it: [Postgres backup missing](#alert-postgres-backup-missing)
and [Postgres backup shrank](#alert-postgres-backup-shrank) (the dashboard's "Postgres backup size" panel
shows each night's size). To look by hand:

```
kubectl -n filings get cronjob postgres-backup                                       # LAST SCHEDULE
kubectl -n filings logs -l app.kubernetes.io/name=postgres-backup -c upload --tail=1    # "uploaded postgres/filings-....dump"
```

**Run a backup now** (before a risky change, or to test a new R2 token):

```
kubectl -n filings create job --from=cronjob/postgres-backup postgres-backup-manual
kubectl -n filings logs -f job/postgres-backup-manual -c upload
kubectl -n filings delete job postgres-backup-manual
```

**Restore drill.**

- **Locally: `make backup-drill`** (`scripts/backup-drill.sh`). It dumps the local database the way
  the CronJob does (`pg_dump --format=custom --exclude-table-data=filing_embeddings`, with the
  Postgres image's own tools), restores the dump into a new, throwaway database, and compares every
  table, by row count and by a checksum of its rows, with the snapshot the dump was taken from
  (`filing_embeddings` must come back empty). Then it drops the copy and deletes the dump. It only
  reads the source database; the copy is the only database it writes to. Last run, 2026-11-21:
  18 tables and 15,534 rows (834 filings) from a 23 MB database, a 0.64 MB dump (3.8 MB with the
  embeddings), dumped and restored in about a second each: passed.
- **In production,** after the first nightly backup and then every few months: steps 1 to 3 below,
  into `filings_restore`, compare counts with the live database (they differ only by what arrived
  since 03:30), then `DROP DATABASE filings_restore;`.

**Restore in production:**

1. **Get the dump:** the Cloudflare dashboard (R2, `filings-backups`, `postgres/`, the newest
   object, Download), or rclone with the backups token's keys (from your password manager):

   ```
   export RCLONE_CONFIG_R2_TYPE=s3 RCLONE_CONFIG_R2_PROVIDER=Cloudflare RCLONE_CONFIG_R2_NO_CHECK_BUCKET=true
   export RCLONE_CONFIG_R2_ENDPOINT="$(terraform -chdir=infra/terraform/envs/production output -raw r2_endpoint_url)"
   read -rs RCLONE_CONFIG_R2_ACCESS_KEY_ID && export RCLONE_CONFIG_R2_ACCESS_KEY_ID
   read -rs RCLONE_CONFIG_R2_SECRET_ACCESS_KEY && export RCLONE_CONFIG_R2_SECRET_ACCESS_KEY
   rclone lsl r2:filings-backups/postgres/ | sort -k 2,3 | tail -3
   rclone copyto r2:filings-backups/postgres/filings-<UTC time>.dump filings.dump
   ```

2. **Restore it into a new database** next to the live one; nothing stops:

   ```
   kubectl -n filings exec postgres-0 -- sh -c 'createdb -U "$POSTGRES_USER" -T template0 filings_restore'
   kubectl -n filings exec -i postgres-0 -- \
     sh -c 'pg_restore -U "$POSTGRES_USER" -d filings_restore --exit-on-error --single-transaction' \
     < filings.dump
   ```

3. **Look at it** (psql with `-d filings_restore`):

   ```
   SELECT version_num FROM alembic_version;              -- as in filings, unless a migration ran since
   SELECT status, count(*) FROM filings GROUP BY status;
   SELECT max(created_at) FROM filings;                  -- about the backup's time
   ```

4. **Swap it in** (a few minutes of downtime; read step 5 first): [pause Argo CD and stop the
   writers](#pausing-argo-cd-for-hands-on-work), then rename the databases, then resume:

   ```
   kubectl -n filings exec -i postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d postgres -v ON_ERROR_STOP=1' <<'SQL'
   SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'filings' AND pid <> pg_backend_pid();
   ALTER DATABASE filings RENAME TO filings_before_restore;
   ALTER DATABASE filings_restore RENAME TO filings;
   SQL
   ```

   The sync after resuming runs the migrations, which bring an older schema up to date.
5. **Afterwards:**
   - Filings that arrived after the backup are found again by the next discovery runs and go
     through the pipeline (within discovery's 30-day lookback: for an older backup, raise
     `DISCOVERY_LOOKBACK_DAYS` for a run). The records of alerts already sent for them were lost
     with the newer data, so their subscribers may get those alerts again (a day's worth, from
     last night's backup). To skip them instead, when the schema revisions matched in step 3,
     leave Argo CD paused after the rename and start everything but the notifier by hand
     (`kubectl -n filings scale deployment api outbox-relay parser summarizer --replicas=1`, and
     the CronJobs). Once the summarizer's lag is 0, skip what the notifier hasn't read, then
     resume Argo CD. This also skips alerts for filings that are new in that window.

     ```
     kubectl -n filings exec redpanda-0 -- rpk group seek notifier --to end --topics filings.ready
     ```

   - **Rebuild the search embeddings**, which the nightly dump leaves out (it keeps the table,
     not its rows). Until then keyword search works and semantic search finds only the filings
     embedded so far. It embeds every filing again, as fast as the embeddings server goes (8 to 30
     filings a minute on the A1 while the LLM was busy, 2026-11-14), and can be stopped and run
     again: it skips what is already embedded.

     ```
     kubectl -n filings exec deploy/summarizer -- filings-index
     ```

   - Keep `filings_before_restore` until you are satisfied, then drop it.
   - Delete `filings.dump` from your machine.

**After a VM rebuild** (`terraform apply -replace`, or a lost boot disk): the block volume
survives, but the new k3s creates new, empty volumes, so Postgres starts empty and the migrations
create an empty schema. Restore the sealing key first (deploy/k8s/README.md), then the latest
backup (steps 1 to 4). The old cluster's data directories are still on the block volume under
`/mnt/k3s-data/local-path/`, newer than the dump; copying one back is possible, but the dump is
the tested path.

## Capacity planning

Measured with the watchlist of **35 companies, about 3,500 filings a year** (mostly Form 4s;
about 7% are 8-Ks, which is roughly 250 a year). Since 2026-11-06 the watchlist had **99
companies**, so about 2.8 times every rate below: about 10,000 filings and 700 8-Ks a year; since
2026-11-18 it had **199**, about twice that again, since 2026-11-21 **300**, about 1.5 times that,
and since 2026-11-29 it has **500**, 5/3 of that again. Documents are kept half a year since
2026-11-29 (a year before).

| Store | Growth per year | Free limit | Room at this rate |
|---|---|---|---|
| MongoDB Atlas M0 (parsed filings, call transcripts) | ~85 MB a year at 99 companies (measured 2026-11-18), then flat: documents expire after half a year | 512 MB | Bounded at about half a year of documents: about 210 MB (42%) at 500 companies; measured daily by `atlas-usage` |
| R2: raw filings | ~1 GB a year at 99 companies (measured 2026-11-18), then flat: they expire after half a year | 10 GB, shared with backups | Bounded at about half a year of filings: about 2.5 GB at 500 companies |
| R2: backups | 30 kept dumps (below) | the same 10 GB | |
| Postgres | ~30 MB | 10 Gi volume | Centuries of disk; the data outgrows `shared_buffers` (192 MB) in about 6 years, which only costs speed |
| Redpanda | A few MB (events are about 200 bytes) | 10 Gi volume | Disk use is set by preallocated segments, not by the events: 32 MiB for each partition's active segment, about 0.7 GB for the 7 topics of 3 partitions (measured locally) |

- **Backups** are now what grows R2 without bound, since Postgres keeps everything. Production's
  dump was 6.2 MB on 2026-11-21 (1,372 filings), about 4.5 KB per filing, of which the search
  embeddings were 83% (a local dump: 3.8 MB with them, 0.64 MB without, 2026-11-21; they compress
  poorly, and indexes are rebuilt, not stored). Since 2026-11-21 the dump leaves their rows out
  (`filings-index` rebuilds them after a restore), which leaves under 1 KB per filing: at about
  7,500 filings a year per 100 companies, about 6 MB per dump for each year of history, so about
  0.2 GB of R2 a year per 100 companies with 30 kept. At 500 companies that is about 0.9 GB more
  each year, so with the raw filings (2.5 GB at half a year) the R2 usage alert, at half of the
  10 GB, fires after about three years. Then keep fewer dumps (`backup_retention_days`: 7 kept
  instead of 30 slows the growth fourfold).
- **More companies** scale these linearly. Per company and year, measured on production over a
  month that includes an earnings season (so on the high side): MongoDB ~0.85 MB, R2 raw ~10 MB;
  Postgres ~0.9 MB (measured locally). MongoDB and R2's raw filings hold half a year at most
  ([how long documents are kept](adr/0006-form-4-parsing-and-key-fields.md#how-long-the-working-copies-are-kept-added-2026-11-18)),
  so Atlas holds about 210 MB at 500 companies; past about 1,000, lower `DOCUMENT_RETENTION_DAYS`
  again (the Atlas alert fires at half).
- **SEC:** discovery's run takes about 7 s for 35 companies at 5 requests/s (about 20 s for 99,
  40 s for 199, about a minute for 300, under two for 500); within its 9-minute deadline one run
  could poll about 2,500 companies. A new company's first run also collects its last 30 days, so
  a run adding 200 companies hits the deadline and the next runs finish the backfill.
- **The local LLM:** up to about 5 minutes per 8-K on two laptop cores (the A1 is measured by the
  benchmark), so at most about 60 hours of both cores a year at 99 companies; re-summarizing a
  year of 8-Ks takes up to about 2.5 days.
- **Gemini** is only the fallback, so its free daily cap matters only during a long local-model
  outage or a replay with the local model down; the queue absorbs the wait.
- **Grafana Cloud:** about 400 to 1,500 active series of the 10,000 free (ADR-0016). Series grow
  with labels, API routes, and pod restarts, not with filings.
- **VM memory:** 8.97 of the 9 GiB budget, at limits (ADR-0017). A new workload means trimming
  another.

Where to look: the `atlas-usage` job's log, or the Atlas UI (Metrics, data size); `rclone size r2:filings-raw` and
`rclone size r2:filings-backups`; in psql, `SELECT pg_size_pretty(pg_database_size('filings'));`;
`kubectl -n filings exec redpanda-0 -- df -h /var/lib/redpanda/data`; Grafana Cloud's usage
dashboards.

If one nears its limit: lower `DOCUMENT_RETENTION_DAYS` (MongoDB; in deploy/k8s/base/config.env,
applied when the parser and the nightly transcript job next start, and MongoDB deletes the
now-expired documents within minutes) together with Terraform's `raw_retention_days` (R2);
`backup_retention_days` can be lowered; anything else is a design decision for an ADR.

### Query speed at volume (measured 2026-10-08)

Every query the system runs regularly, timed at **13 times the volume the 35-company watchlist
reaches in 10 years**: synthetic, production-shaped data for 500 watchlist companies over 10 years
(`scripts/synthetic_data.py`, 8.7 minutes to generate; 2.3 GB): 451,860 filings (93% Form 4s),
1.0 million Form 4 transaction lines, 452,000 summaries and search documents, the newest 50,000
filings embedded, 8,000 companies, 1,000 users with 5,700 subscriptions and 786,000 notifications,
and 462,000 outbox rows (a full replay two days before). `scripts/measure_queries.py` runs the
real code (API endpoints through FastAPI's test client, pipeline handlers in rolled-back
transactions) with production's planner settings, and explains each statement. Laptop numbers:
expect the A1's single Postgres CPU to be about 2 to 3 times slower.

| Query | API p50 / p95 ms | Slowest SQL ms | |
|---|---|---|---|
| Feed, any page or cursor, with or without a form filter | 7–8 / 8–9 | 0.5–1.3 | fixed: was 35–280 ms of SQL |
| Feed or page of one company | 8–9 / 9–16 | 0.4–1.8 | |
| Filing detail (Form 4 with lines, 8-K with exhibits) | 11–14 / 14–30 | 0.1 | |
| Companies: list, watchlist, `q=` | 7–14 / 8–15 | 0.7–7.4 | 8,000 rows, read whole; doesn't grow with history |
| Insider activity, busiest issuer (8,400 Form 4s), 90 or 365 days | 54 / 61–66 | 43 | fixed: was 87–116 ms; grows with the issuer's history |
| Insider trades, all companies: purchases 30 days / sales 90 / sales 365 days | 59 / 85 / 217 (p95 79 / 161 / 240) | 52 / 116 / 230 | grows with `days`; reads `form4_filings` whole, see below |
| Keyword search, a word most documents have (`sold`, `shares`) | 1,290–1,420 / 1,710–2,330 | 1,080–1,480 | **not fixed**, see below |
| Keyword search, selective (`dividend` on 8-Ks, a relaxed query) | 60–63 / 75–81 | 75–80 | |
| Keyword search, ticker of the busiest company / company filter | 128–172 / 158–206 | 77–154 | grows with the company's filings |
| Semantic search: none / company / 8-K filter | 13 / 17 / 247 (p95 14 / 21 / 270) | 1.5 / 11 / 240 | fixed: the 8-K filter returned nothing |
| Hybrid search: none / company / 8-K filter | 106 / 24 / 284 (p95 116 / 35 / 315) | 48 / 9 / 236 | |
| `/me`; `/subscriptions` of the most-subscribed user (25) | 5 / 10 (p95 6 / 11) | 0.3 | |
| Discovery: one run, 499 companies, nothing new | 1,800 / 1,890 | 0.6 | 456 statements; the time is parsing the fake SEC answers |
| Parser (Form 4); summarizer (Form 4 with embedding) | 11 / 19 (p95 13 / 24) | 3.8 | |
| Notifier: a Form 4 with 72 matching subscriptions | 255 / 321 | 0.2 | one transaction per alert, by design (ADR-0012) |
| Relay: a batch of 100; pruning a due batch / nothing due | 10 / 6 / 5 (p95 14 / 7 / 8) | 0.6 / 1.6 / 0.2 | fixed: nothing due read the whole outbox |
| Sign-in (start a session) | 5 / 7 | 0.2 | |

What was fixed (median `EXPLAIN ANALYZE`, before and after, on the same data):

- **Feed** (`GET /filings`): an index on `filings (filed_at, accession_no)`, the feed's order.
  Every page used to sort all filings, partly on disk: first page 249 → 0.4 ms, five years back
  121 → 0.4 ms, 8-Ks only 35 → 0.5 ms. A rare form type (none today) would still walk the index
  until it finds a page of them.
- **Insider activity**: a partial index on `form4_transactions (accession_no)` for the lines the
  endpoint totals (codes P and S, not derivative). The planner probes the issuer's filings' lines
  instead of scanning all 1 million: 79 → 30 ms (90 days) and 87 → 36 ms (365 days). It still
  reads every Form 4 of the issuer, so it grows with the issuer's history, not with `days`;
  bounding it needs a window condition in the query: `filings.filed_at`, as insider trades do,
  not `period_of_report`, which is a filing's earliest trade (a late Form 4 can report year-old
  lines next to last week's). The index's condition must stay the query's.
- **Semantic search with a filter**: pgvector's HNSW scan returns its `hnsw.ef_search` (40)
  nearest vectors and filters apply afterwards. So an 8-K filter returned **0 of 20** results
  (Form 4s filled the 40), and hybrid search got 40 semantic candidates instead of 50. Iterative
  scans (`hnsw.iterative_scan = strict_order`, set per transaction in `semantic_search`) keep going
  until the limit is met: 20 of 20, 50 of 50. The cost is up to `hnsw.max_scan_tuples` (20,000)
  vectors visited: 184–265 ms with these random vectors, where each form forms a tight cluster
  and the query sits nearer the Form 4s; hybrid's 8-K search got 45 of 50 before that cap. Real
  8-K queries sit nearer 8-Ks. Small tables don't use the index (the 278 live embeddings are
  compared exactly), so nothing changed there yet.
- **Outbox pruning**: asking for "the oldest rows published over 7 days ago" read the whole outbox
  whenever none were (after a replay, 460,000 rows for a week, hourly): 91 → 0.2 ms by looking
  only at the oldest batch, since rows are published in id order (ADR-0004).

Not fixed, for a decision when the watchlist grows:

- **Keyword search ranks every matching document.** Postgres computes `ts_rank_cd` for each match
  from the row itself (no index can rank), so the cost follows the number of matches: `sold`
  (171,000 matches) 1.1–1.7 s, `shares` (434,000) 1.3–2.3 s, including 40–170 ms of JIT
  compilation. Template Form 4s tie on rank, so these return the newest matches. On the 35-company
  watchlist after 10 years (35,000 documents) the worst word stays under about 0.3 s. The ticker
  check before a query (`_ticker_words`) also reads every match of a short lowercase word ("sold",
  "share", "chief"): 35–95 ms here. Options, if it matters: rank only the newest N matches
  (results change only when an older match outranks them), a RUM index (an extension the pgvector
  image lacks), or a search engine (ADR-0011 rejected one for this size).

  **At 99 companies** (measured 2026-11-06, when the watchlist grew to that): synthetic data for
  99 companies over 10 years (96,000 filings, 977 MB, 13 minutes to generate). The laptop was
  busy summarizing with the local model, which made simple queries about 2.3 times slower than in
  the run above (the feed 17–22 ms instead of 7–9), so these are on the high side. Keyword `sold`
  329 / 428 ms (p50 / p95), `shares` 244 / 264, the busiest company's ticker 273 / 294, a phrase
  within one company 394 / 425; semantic and hybrid search with an 8-K filter 444–506 ms (random
  vectors, as above); insider trades over 365 days 182 ms; everything else under 100 ms. On the A1,
  2 to 3 times slower, the worst word is about 0.3 to 1 s after 10 years, and the real database is
  a tenth of that size today. **Not changed**: revisit past about 250 companies, or sooner if the
  A1's own numbers (the API dashboard's p95) say so.
- **Insider trades read `form4_filings` whole** (added 2026-10-08, measured on synthetic data
  made the same way, with fewer embeddings and users, which it doesn't read). The filing-date
  condition finds the window's filings through the feed's index (3,400 for 30 days), but at the
  default `random_page_cost` of 4 the planner prefers a parallel scan of all 420,000
  `form4_filings` rows to 3,400 primary-key probes. With 1.1 (usual for SSDs) it probes: 30 days
  take 25–44 ms instead of about 50. Responses are cached for 60 s, and on the 35-company
  watchlist that table stays 13 times smaller, so this is left as is (and 1.1 isn't set: next
  section).
- **Per-company work grows with the company's history**: insider activity (above), and keyword
  search for its ticker or with its filter, which reads all its matching documents (a company
  with 9,400 filings: 77–154 ms).

**`random_page_cost`: production keeps Postgres's default of 4** (measured 2026-11-04). 1.1 is
the usual advice for SSDs and fully cached data, which production has. Measured with
`measure_queries.py --set random_page_cost=1.1` against the same database without it:

- **At the watchlist's real size** (35 companies over 10 years: 26,857 filings), no meaningful
  difference: every query stays under about 120 ms either way, and most move by less than the
  noise between runs. One got faster (keyword `shares`, 47 → 38 ms) and one slower (hybrid
  search for 8-Ks, 21 → 51 ms).
- **At 13 times that** (the database above), a trade: semantic and hybrid search, the discovery
  run, and session and subscription reads get about 40% faster (semantic search for 8-Ks
  401 → 231 ms; discovery 4.9 → 2.8 s), but keyword search for a very common word gets 2.7 times
  slower (`sold`: 1.3 → 3.5 s). That one is a plan flip on a near-tie: at 1.1 the planner sorts
  all 171,000 matches by rank first (spilling to disk), then looks up each one's filing date
  in the primary key, instead of a hash join and a top-20 sort in memory. The two plans' costs
  were 1.5% apart.

So nothing to gain at the size the system runs, and a regression at the size where it would
matter. Revisit with a watchlist past about 250 companies (99 were measured above, 2026-11-06),
together with keyword search's join:
its filters and its tie-break (form type, company, filing date) come from `filings`, so every
match is joined before the top 20 are picked. Copying those three columns, which never change
for a filing, into `filing_search` would let it pick the top 20 alone, with either setting.

To measure again (a throwaway database; never the `filings` one):

```
uv run python scripts/synthetic_data.py --create \
    --database-url postgresql+psycopg://filings:filings-local-dev@localhost:5432/synthetic_scale
uv run python scripts/measure_queries.py --plans-dir plans \
    --database-url postgresql+psycopg://filings:filings-local-dev@localhost:5432/synthetic_scale
uv run python scripts/synthetic_data.py --drop --database-url ...
```

The generator resumes where it stopped if interrupted (rerun the same command); `--companies`,
`--years`, `--embeddings`, and `--users` scale it. The measurement flags statements that scan a
large table sequentially, sort on disk, or spend time on JIT; `--only` picks scenarios.

## The website's Content-Security-Policy

The website enforces a CSP (`web/src/lib/securityHeaders.ts`, ADR-0015): pages may load scripts
only from the site and Google's sign-in, and call only the site, the API, and Google's sign-in.
A source missing from it shows in the browser console as `... violates the following Content
Security Policy directive`, and the browser blocks it: typically Google's sign-in button missing
or misdrawn after Google moves something.

1. **Find the blocked source.** Open the page with the console open, or check every page signed
   out with Windows Chrome headless from WSL (a throwaway profile; delete it afterwards):

   ```
   "/mnt/c/Program Files/Google/Chrome/Application/chrome.exe" --headless=new \
     --user-data-dir='C:\Users\<you>\AppData\Local\Temp\csp-check' --enable-logging=stderr \
     --v=0 --virtual-time-budget=15000 --dump-dom https://www.filingwire.app/alerts 2>&1 >/dev/null \
     | grep 'Content Security Policy'
   ```
2. **Fix it:** add that source to the narrowest directive in `contentSecurityPolicy` and deploy
   (Pages builds each push to main). If sign-in is broken and the fix needs time, rename the header
   to `Content-Security-Policy-Report-Only` for the meantime: browsers then only report.

Expected and fine: a violation for `static.cloudflareinsights.com/beacon.min.js` means the zone's
Cloudflare Web Analytics "automatic setup" is on and Cloudflare adds its beacon to every page. The
site promises no analytics (the Privacy page), so the policy blocks it; turning Web Analytics off
for filingwire.app in the Cloudflare dashboard stops the console message too.
