"""The pipeline's metrics (brief §7), defined in one place so their names, units, and attributes
are easy to review.

Instruments are created here, at import time, through the OpenTelemetry API. Until
`telemetry.setup_telemetry` installs a meter provider they record nothing; with telemetry off they
never do. Values are exported over OTLP/HTTP every minute (see `telemetry`).

Attributes must have few possible values, because each combination becomes its own time series
(Grafana Cloud's free tier allows 10,000 active series; ADR-0016 has the estimate). Form types,
channels, outcomes, providers, topics, and partitions are fine. Accession numbers, tickers, CIKs,
URLs, email addresses, and webhook targets never are.

Counters that matter for alerts start at zero (`start_at_zero`) as soon as a process knows which
attribute values it will use. Prometheus computes increases from consecutive values, so a series
that first appears at 1 would hide its first event.

Prometheus names: dots become underscores, counters get `_total`, and a unit is appended, so
`filings.sec.rate_limit.wait` (seconds) is `filings_sec_rate_limit_wait_seconds`.

Short-lived jobs (discovery, replay) are different: each run is a new process with its own
`service.instance.id`, so its own series, and a run usually ends before its first periodic export.
Its series then hold one value, the run's total, exported on the way out. Prometheus's `rate()`
and `increase()` need at least two values per series, so the dashboards and alert rules
(deploy/grafana) add up a job's counters with `max_over_time` instead: each run's latest total.
"""

import threading
from collections.abc import Iterable, Mapping

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Counter, Observation
from opentelemetry.util.types import AttributeValue

from filings_common import telemetry

meter = metrics.get_meter("filings")

# Attributes besides the ones in `telemetry`.
ALERT_CHANNEL = "filings.alert.channel"
STATUS_CLASS = "filings.status_class"
R2_MEASURE = "filings.r2.measure"  # storage, class_a, class_b
# The tables whose rows a Postgres dump left out (comma-separated), absent when it has them all.
BACKUP_EXCLUDED_DATA = "filings.backup.excluded_data"


class LatestValues:
    """The latest measured values behind an observable gauge, by owner.

    The code that measures them (a consume loop) replaces its own values; the meter reads them
    all when it exports. An owner that stops removes its values, so their series end instead of
    repeating a stale value.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[object, list[Observation]] = {}

    def replace(
        self, owner: object, values: Iterable[tuple[float, Mapping[str, AttributeValue]]]
    ) -> None:
        observations = [Observation(value, dict(attributes)) for value, attributes in values]
        with self._lock:
            self._values[owner] = observations

    def remove(self, owner: object) -> None:
        with self._lock:
            self._values.pop(owner, None)

    def observe(self, options: CallbackOptions) -> Iterable[Observation]:
        with self._lock:
            return [o for observations in self._values.values() for o in observations]


def start_at_zero(counter: Counter, attribute_sets: Iterable[Mapping[str, AttributeValue]]) -> None:
    """Create `counter`'s series for each attribute set, at zero."""
    for attributes in attribute_sets:
        counter.add(0, dict(attributes))


def status_class(status_code: int) -> str:
    """`404` -> `4xx`: one series per class of HTTP status instead of one per status."""
    return f"{status_code // 100}xx"


# --- The process itself --------------------------------------------------------------------------


def _up(options: CallbackOptions) -> Iterable[Observation]:
    yield Observation(1)


# Every export then has a point, so a process that has measured nothing yet still reports (and
# "Pipeline service not reporting" sees it): the API, just after a restart, has measured nothing
# until its first request that isn't a health check.
PROCESS_UP = meter.create_observable_gauge(
    "filings.process.up",
    callbacks=[_up],
    unit="{process}",
    description="1 while the process runs, read at every export.",
)

# --- Pipeline throughput (by filings.form_type) ---------------------------------------------------

FILINGS_DISCOVERED = meter.create_counter(
    "filings.discovered",
    unit="{filing}",
    description="New filings recorded by discovery.",
)
FILINGS_PARSED = meter.create_counter(
    "filings.parsed",
    unit="{filing}",
    description="Filings parsed and announced for the first time (status discovered -> parsed).",
)
TIMELINE_SCORES = meter.create_counter(
    "filings.timeline.scores",
    unit="{filing}",
    description="Filings the parser scored with the timeline model, by outcome: scored, "
    "unscored (no earlier event in the company's timeline, or no event at all) or failed "
    "(the filing went on without a score).",
)
TIMELINE_FORECASTS = meter.create_counter(
    "filings.timeline.forecasts",
    unit="{company}",
    description="Watchlist companies the nightly job forecast with the timeline model, by "
    "outcome: forecast, no history (no events yet) or failed.",
)
FILINGS_READY = meter.create_counter(
    "filings.ready",
    unit="{filing}",
    description="Filings summarized and announced for the first time (status parsed -> ready).",
)

# --- Outbox relay ---------------------------------------------------------------------------------

OUTBOX_PUBLISHED = meter.create_counter(
    "filings.outbox.published",
    unit="{message}",
    description=(
        "Outbox events the relay published and marked published, by topic "
        "(messaging.destination.name)."
    ),
)

# --- Alerts ---------------------------------------------------------------------------------------

NOTIFICATIONS = meter.create_counter(
    "filings.notifications",
    unit="{notification}",
    description=(
        "Alert deliveries, by channel and outcome: sent, failed (for good), or retry (a transient "
        "failure; the alert is tried again)."
    ),
)
NOTIFICATION_OUTCOMES = ("sent", "failed", "retry")
NOTIFICATIONS_WAITING_VALUES = LatestValues()
NOTIFICATIONS_WAITING = meter.create_observable_gauge(
    "filings.notifications.waiting",
    callbacks=[NOTIFICATIONS_WAITING_VALUES.observe],
    unit="{notification}",
    description=(
        "Alerts still not delivered an hour after they were due, by channel: the service refuses "
        "them for now (a rejected mail login, an outage), or a daily email limit holds them."
    ),
)

# --- Kafka consumers (labelled with the semantic conventions' messaging.* attributes) -------------

DLQ_MESSAGES = meter.create_counter(
    "filings.dlq.messages",
    unit="{message}",
    description="Messages sent to a dead-letter topic (messaging.destination.name).",
)
DLQ_DEPTH_VALUES = LatestValues()
DLQ_DEPTH = meter.create_observable_gauge(
    "filings.dlq.depth",
    callbacks=[DLQ_DEPTH_VALUES.observe],
    unit="{message}",
    description=(
        "Messages kept in a dead-letter topic (messaging.destination.name), measured by its "
        "source topic's consumers. Nothing consumes dead-letter topics: they hold every dead "
        "letter until an operator trims them."
    ),
)
CONSUMER_MESSAGES = meter.create_counter(
    "filings.consumer.messages",
    unit="{message}",
    description=(
        "Messages a consumer group settled (handled, skipped as not its own, or dead-lettered), "
        "by group and topic: the sign of progress the stall alert looks for."
    ),
)
CONSUMER_LAG_VALUES = LatestValues()
CONSUMER_LAG = meter.create_observable_gauge(
    "filings.consumer.lag",
    callbacks=[CONSUMER_LAG_VALUES.observe],
    unit="{message}",
    description=(
        "Messages in a partition that its consumer group hasn't reached yet: the partition's "
        "high watermark minus the consumer's position."
    ),
)

# --- LLM summaries (labelled with gen_ai.provider.name) -------------------------------------------

LLM_DURATION = meter.create_histogram(
    "filings.llm.duration",
    unit="s",
    description=(
        "Time per LLM provider call, by provider and outcome (ok, invalid, error, rate_limited), "
        "including the validation of its answer."
    ),
    # Gemini answers in seconds; a small local model on CPU takes one to three minutes.
    explicit_bucket_boundaries_advisory=[0.5, 1, 2.5, 5, 10, 20, 30, 60, 90, 120, 180, 300],
)
LLM_FAILOVERS = meter.create_counter(
    "filings.llm.failovers",
    unit="{answer}",
    description=(
        "Answers from a fallback provider (gen_ai.provider.name), because the providers before it "
        "failed or were skipped with their circuit open."
    ),
)
LLM_BREAKER_OPENS = meter.create_counter(
    "filings.llm.circuit_breaker.opens",
    unit="{open}",
    description="Times a provider's circuit breaker opened, so it is skipped for a while.",
)

# --- SEC EDGAR (discovery is a short-lived job: one series per run) -------------------------------

SEC_RATE_LIMIT_WAIT = meter.create_histogram(
    "filings.sec.rate_limit.wait",
    unit="s",
    description="Time each SEC request attempt waited for the shared rate limiter.",
    # Zero is its own bucket: most requests shouldn't wait at all.
    explicit_bucket_boundaries_advisory=[0, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30],
)
SEC_RESPONSES = meter.create_counter(
    "filings.sec.responses",
    unit="{response}",
    description=(
        "SEC responses, retries included, by status class (2xx, 4xx, ...; error when no response "
        "arrived)."
    ),
)
SEC_THROTTLED = meter.create_counter(
    "filings.sec.throttled",
    unit="{response}",
    description="SEC 429 (Too Many Requests) responses: the rate limit is set too high.",
)

# --- The watchlist (filings-discovery load-companies, a daily job) ------------------------------

WATCHLIST_UNKNOWN_VALUES = LatestValues()
WATCHLIST_UNKNOWN_TICKERS = meter.create_observable_gauge(
    "filings.watchlist.unknown_tickers",
    callbacks=[WATCHLIST_UNKNOWN_VALUES.observe],
    unit="{ticker}",
    description=(
        "Watchlist tickers missing from SEC's ticker map at the daily company load: a typo, or a "
        "company that stopped trading or changed ticker. Counted once a day."
    ),
)

# --- R2's free tier (filings-r2-usage, a daily job) ---------------------------------------------

R2_FREE_TIER_VALUES = LatestValues()
R2_FREE_TIER_USED = meter.create_observable_gauge(
    "filings.r2.free_tier.used",
    callbacks=[R2_FREE_TIER_VALUES.observe],
    unit="{fraction}",
    description=(
        "Fraction of a monthly R2 free-tier allowance used (filings.r2.measure: storage, class_a, "
        "class_b); 1 is all of it, and more is billed. Measured once a day."
    ),
)

# --- MongoDB Atlas's free tier (filings-atlas-usage, a daily job) --------------------------------

ATLAS_FREE_TIER_VALUES = LatestValues()
ATLAS_FREE_TIER_USED = meter.create_observable_gauge(
    "filings.atlas.free_tier.used",
    callbacks=[ATLAS_FREE_TIER_VALUES.observe],
    unit="{fraction}",
    description=(
        "Fraction of the free MongoDB Atlas cluster's 512 MB used (data plus indexes, as Atlas "
        "counts it); at 1 Atlas refuses writes. Measured once a day."
    ),
)

# --- The Oracle account (filings-oci-inventory, a daily job) -------------------------------------

OCI_UNEXPECTED_VALUES = LatestValues()
OCI_UNEXPECTED = meter.create_observable_gauge(
    "filings.oci.resources.unexpected",
    callbacks=[OCI_UNEXPECTED_VALUES.observe],
    unit="{resource}",
    description=(
        "Resources in the Oracle account beyond what the project creates (another VM, a volume, "
        "a kind it doesn't use). Anything above 0 may cost money. Counted once a day."
    ),
)
OCI_GUARDRAILS_VALUES = LatestValues()
OCI_GUARDRAILS_MISSING = meter.create_observable_gauge(
    "filings.oci.guardrails.missing",
    callbacks=[OCI_GUARDRAILS_VALUES.observe],
    unit="{guardrail}",
    description=(
        "Spending guardrails of the Oracle account that are missing or weakened: the quota "
        "policy, the budget, a second region. Checked once a day."
    ),
)
OCI_SPEND_VALUES = LatestValues()
OCI_BUDGET_SPEND = meter.create_observable_gauge(
    "filings.oci.budget.spend",
    callbacks=[OCI_SPEND_VALUES.observe],
    unit="{currency}",
    description="What Oracle's budget says was spent this month; everything should be free.",
)

# --- Earnings-call transcripts (filings-discovery fetch-transcripts, a nightly job) --------------

TRANSCRIPTS_STORED = meter.create_counter(
    "filings.transcripts.stored",
    unit="{transcript}",
    description="Earnings-call transcripts fetched from a company's site and stored (ADR-0022).",
)
TRANSCRIPTS_OVERDUE_VALUES = LatestValues()
TRANSCRIPTS_OVERDUE = meter.create_observable_gauge(
    "filings.transcripts.overdue",
    callbacks=[TRANSCRIPTS_OVERDUE_VALUES.observe],
    unit="{company}",
    description=(
        "Companies with a transcript source whose latest earnings 8-K is old enough to have a "
        "transcript and still has none: the site moved its transcripts or changed their format. "
        "Measured once a night."
    ),
)

# --- Postgres backups (filings-backup-report, the last step of the nightly backup job) ----------

BACKUP_SIZE_VALUES = LatestValues()
BACKUP_SIZE = meter.create_observable_gauge(
    "filings.backup.size",
    callbacks=[BACKUP_SIZE_VALUES.observe],
    unit="By",
    description=(
        "Size of the Postgres dump the nightly backup just uploaded to R2. Reported only after the "
        "upload succeeded, so a missing night means a failed or skipped backup. Labeled with the "
        "tables whose rows the dump left out, so only dumps of the same tables are compared."
    ),
)


# Attribute sets, for code that records with them.


def form_type(value: str) -> dict[str, AttributeValue]:
    return {telemetry.FORM_TYPE: value}


def topic(name: str) -> dict[str, AttributeValue]:
    return {telemetry.MESSAGING_DESTINATION: name}
