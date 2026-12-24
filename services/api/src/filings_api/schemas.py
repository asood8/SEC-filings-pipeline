"""Request and response models. They define the API contract and its OpenAPI documentation."""

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from filings_common.alert_filters import Form4Trades
from filings_common.db import Channel, FilingStatus
from filings_common.follows import MARKED_FROM
from filings_common.parsed import ITEM_TITLES, CallKind
from filings_common.unusual import thresholds_in_words

# The forms a subscription can choose to be alerted about: the ones the pipeline parses and
# summarizes. A form the pipeline learns later must be added here before anyone can pick it.
# "earnings-call" is earnings-call Q&A summaries (filings_common.alert_filters.CALL_QA, ADR-0022);
# no form types means every form, call Q&A included.
AlertFormType = Literal["4", "8-K", "earnings-call"]


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = Field(
        description="Pass as `cursor` to get the next page; null on the last page."
    )


class FollowingKind(BaseModel):
    """A kind of later filing that came after such filings clearly more, or less, often than
    usual."""

    filing: str = Field(
        description='One such filing, in words: "an 8-K on a change in control (item 5.01)".'
    )
    direction: Literal["more", "less"] = Field(description="More or less often than usual.")
    share: float = Field(
        ge=0, le=1, description="The share of the filings counted that were followed by one."
    )
    share_text: str = Field(description='As a whole percentage, or "under 1%".')
    usual: float = Field(
        ge=0, le=1, description="The share of large companies' 90-day stretches with one."
    )
    usual_text: str


class FollowsOut(BaseModel):
    """What came within 90 days after filings of the same kind at large US companies, counted in
    SEC's records (ADR-0024). It describes past filings by many companies: it isn't a forecast for
    this one, and it isn't investment advice."""

    filings: str = Field(description='The filings counted: "8-Ks reporting item 5.04 (...)".')
    cases: int = Field(
        description="How many were counted: each company's first of the kind in at least a year."
    )
    companies: int
    since: date
    until: date = Field(description="Exclusive.")
    horizon_days: int
    marked: bool = Field(
        description="Whether the first of `kinds` came more often than usual and in at least "
        f"{MARKED_FROM:.0%} of cases: what lists mark, and `/filings?followed=true` keeps."
    )
    kinds: list[FollowingKind] = Field(
        description="Those more often than usual first, each likeliest first. Empty when no kind "
        "of later filing stood out."
    )


class TimelineScoreOut(BaseModel):
    """How unusual a filing was for its company when it arrived, by the timeline model (ADR-0024):
    how rare its type was at that moment, given the company's earlier filings. It describes the
    filing's type and timing, not whether its news is good or bad. It isn't investment advice."""

    unusual: bool = Field(
        description=f"At or above its form's threshold: {thresholds_in_words()} (amendments as "
        "their form)."
    )
    percentile: float = Field(
        ge=0,
        le=1,
        description="The share of the company's earlier filings, read the same way, that were "
        "less unusual (each 8-K item counts as one).",
    )
    compared_with: int = Field(description="How many earlier filings it was compared with.")
    event: str = Field(
        description='The filing\'s most unusual event: "8-K 5.02" for an 8-K\'s item, "4 sell" for '
        "a Form 4 by its kind of trade."
    )
    expected_per_year: float = Field(
        description="How many events of that type a year the model expected at that moment."
    )
    reason: str = Field(
        description='The score in words: "An 8-K, item 3.02 (Unregistered Sales of Equity '
        "Securities): at that moment the model expected about one every 10 years, more unusual "
        "than 99% of the company's 127 filings before.\""
    )
    follows: FollowsOut | None = Field(
        description="For an unusual filing, what tended to come after filings of its event's "
        "kind. An 8-K that reports a bankruptcy, a change in control or a delisting notice counts "
        "as that. Null when it isn't unusual, or when such filings are too few, or too different "
        "from each other, to say."
    )


class FilingOut(BaseModel):
    accession_no: str
    cik: int
    ticker: str
    company_name: str
    form_type: str
    filed_at: date
    accepted_at: datetime | None
    status: FilingStatus
    headline: str | None = Field(description="The current summary's headline, once summarized.")
    sec_url: str = Field(
        description=(
            "The filing's primary document on sec.gov, as people read it: for a Form 4, SEC's "
            "rendered page rather than the raw XML."
        )
    )
    amends_accession_no: str | None = Field(
        description=(
            "An amendment's (4/A, 8-K/A) original Form 4 or 8-K, when it is among the collected "
            "filings and could be told apart from others. Null for other forms."
        )
    )
    amends_filed_at: date | None = Field(
        description=(
            "The filing date of the filing an amendment amends, as the amendment states it; null "
            "when it states none, and for other forms."
        )
    )
    timeline_score: TimelineScoreOut | None = Field(
        description="How unusual the filing was for its company when it arrived. Null when it "
        "isn't scored, or its company had too few earlier filings to compare it with."
    )


class SummaryOut(BaseModel):
    headline: str
    summary: str
    key_points: list[str]
    provider: str = Field(description='"template" for Form 4s; the LLM provider for 8-Ks.')
    model: str
    prompt_version: int
    created_at: datetime
    ungrounded_numbers: list[str] | None = Field(
        description=(
            "Numbers in an LLM summary that don't appear in the filing text, worth verifying. "
            "Empty when all were found; null when not checked (template summaries)."
        )
    )
    ungrounded_names: list[str] | None = Field(
        default=None,
        description=(
            "Capitalized words in an LLM summary that the filing text never uses, such as an "
            "invented name, worth verifying. Empty when all were found; null when not checked "
            "(template summaries, and summaries written before this check)."
        ),
    )


class Form4TransactionOut(BaseModel):
    """One line of a Form 4's transaction tables, as filed."""

    model_config = ConfigDict(from_attributes=True)

    line: int = Field(description="Position in the filing: stock lines first, then derivatives.")
    is_derivative: bool = Field(
        description="Options, RSUs, and other derivatives; false for stock."
    )
    security_title: str
    transaction_date: date | None
    code: str | None = Field(
        description=(
            "SEC transaction code: P open-market or private purchase, S sale, A grant or award, "
            "M exercise or conversion, F tax withholding, G gift, and others."
        )
    )
    shares: float | None
    price_per_share: float | None = Field(
        description="Null when the filing gives the price only in a footnote."
    )
    acquired_disposed: Literal["A", "D"] | None
    shares_owned_after: float | None
    direct_or_indirect: Literal["D", "I"] | None = Field(
        description="D: owned directly; I: indirectly, for example through a trust or a fund."
    )
    nature_of_ownership: str | None = Field(
        description='How an indirect holding is held, as filed: "By Spouse", "By Trust".'
    )
    superseded_by: str | None = Field(
        description=(
            "The Form 4/A that restates this line, correcting it or repeating it: insider totals "
            "count the amendment's line instead. Null while this line is current."
        )
    )


class ReportingOwnerOut(BaseModel):
    """A person or entity that filed a Form 4, and who they are to the issuer: the boxes ticked
    on the filing (several can be). The relationship fields are all null only for Form 4s saved
    before relationships were stored, until their key fields are rebuilt."""

    cik: int | None = Field(
        description=(
            "SEC's ID for the owner, the same on every filing. Null only for Form 4s saved before "
            "owner CIKs were stored, until their key fields are rebuilt."
        )
    )
    name: str = Field(description='As filed: "COOK TIMOTHY D", "BERKSHIRE HATHAWAY INC".')
    display_name: str = Field(
        description=(
            'For display: "Timothy D Cook"; an entity keeps its word order ("Berkshire Hathaway '
            "Inc\"). People's names are reordered by rule, so an unusual name can come out wrong; "
            "`name` is always as filed."
        )
    )
    relationship: str | None = Field(
        description=(
            'For display, short: "CEO", "Director", "10% owner", "Other", or several, the officer '
            'title first ("President and CEO, Director"). Common titles are abbreviated '
            '("Chief Financial Officer" is "CFO"). Null when the filing ticks no box, or the '
            "relationship isn't stored."
        )
    )
    is_director: bool | None
    is_officer: bool | None
    officer_title: str | None = Field(description="As filed, for an officer.")
    is_ten_percent_owner: bool | None = Field(description="Owns over 10% of a class of stock.")
    is_other: bool | None
    other_text: str | None = Field(description="As filed: what the other relationship is.")


class Form4Details(BaseModel):
    period_of_report: date
    issuer_cik: int = Field(description="Whose stock was traded; may differ from `cik`.")
    issuer_name: str
    issuer_ticker: str | None
    reporting_owners: list[ReportingOwnerOut] = Field(description="In the filing's order.")
    transaction_codes: list[str]
    is_10b5_1: bool | None
    transactions: list[Form4TransactionOut]


class ExhibitOut(BaseModel):
    type: str
    filename: str
    sec_url: str


class InvestorCallOut(BaseModel):
    kind: CallKind
    day: date = Field(description="The day of the call, as the filing gives it.")
    starts_at: datetime | None = Field(
        description="When it starts, only if the filing gives a time and a US time zone."
    )
    webcast_url: str | None = Field(
        description="Where the filing says to listen, usually the company's investor site."
    )


class UpcomingCall(InvestorCallOut):
    ticker: str
    company_name: str
    accession_no: str = Field(description="The 8-K that announced it.")


class UpcomingCalls(BaseModel):
    since: date = Field(description="Today in US Eastern time: calls from this day on.")
    until: date = Field(description="The last day included.")
    items: list[UpcomingCall] = Field(
        description=(
            "By day, then start time (calls without a time last that day), then ticker. One "
            "per company and day: when two 8-Ks announce the same call, the one with a start "
            "time, then the later one."
        )
    )


class CallExchangeOut(BaseModel):
    analyst: str
    firm: str
    question: str | None = Field(description="What the analyst asked; null when it failed.")
    answer: str | None = Field(description="What management said; null when it failed.")
    failed: bool = Field(
        default=False, description="No LLM could summarize this exchange; the others stand."
    )
    ungrounded_numbers: list[str] = Field(
        default_factory=list,
        description="Numbers in this summary that the exchange never states, worth verifying.",
    )


class CallSummaryOut(BaseModel):
    """An automated summary of an earnings call's Q&A, from the company's own transcript
    (ADR-0022). The transcript itself is never served: follow `source_url` to read it."""

    id: int = Field(description="The transcript's id, for GET /call-summaries/{id}.")
    ticker: str
    company_name: str
    call_date: date
    source_url: str = Field(description="The transcript on the company's own site.")
    headline: str
    summary: str
    key_points: list[str]
    exchanges: list[CallExchangeOut] = Field(description="In the order they were asked.")
    provider: str
    model: str
    prompt_version: int
    created_at: datetime
    ungrounded_numbers: list[str] = Field(
        description="Numbers in the takeaways that the transcript never states."
    )
    ungrounded_names: list[str] = Field(
        description="Capitalized words in the takeaways that the transcript never uses."
    )


class CallSummaries(BaseModel):
    items: list[CallSummaryOut] = Field(description="Newest call first.")


class FilingDetail(FilingOut):
    summary: SummaryOut | None
    form4: Form4Details | None
    items: list[str] | None = Field(description="8-K item numbers, e.g. 2.02 and 9.01.")
    investor_call: InvestorCallOut | None = Field(
        description="An upcoming call the 8-K announces, read from its text. The call itself, "
        "Q&A included, isn't in the filing."
    )
    exhibits: list[ExhibitOut]
    nearby: list[FilingOut] = Field(
        description="The same company's other filings within 14 days either side, newest first "
        "(the 10 nearest)."
    )
    amends: FilingOut | None = Field(
        description="For an amendment, the filing it amends (`amends_accession_no`), if found."
    )
    amended_by: list[FilingOut] = Field(
        description="Amendments of this filing, oldest first. A Form 4's lines they restate are "
        "marked `superseded_by`."
    )


class CompanyOut(BaseModel):
    cik: int
    ticker: str
    name: str
    exchange: str | None
    industry: str | None = Field(
        default=None,
        description="SEC's description of the company's SIC code, e.g. \"Electronic Computers\".",
    )
    on_watchlist: bool


class CompanyDetail(CompanyOut):
    recent_filings: list[FilingOut]


class TradeTotals(BaseModel):
    shares: float
    value: float = Field(description="Shares times price, over the trades with a reported price.")
    unpriced_shares: float = Field(
        description="Shares whose price the filing gives only in a footnote, so not in `value`."
    )


class OwnerActivity(BaseModel):
    reporting_owners: list[ReportingOwnerOut] = Field(
        description=(
            "Who filed: one row per set of owners (by CIK), named as on their latest filing. "
            "Joint filers (one Form 4, several owners) share a row, so their trades count once; "
            "an owner who also files alone has a row of their own as well."
        )
    )
    bought: TradeTotals
    sold: TradeTotals
    filings: int = Field(description="Form 4s reporting these trades.")
    latest_date: date = Field(description="The most recent trade's date.")


class InsiderActivity(BaseModel):
    ticker: str
    days: int
    since: date = Field(description="The earliest transaction date counted.")
    bought: TradeTotals = Field(description="Everyone's open-market or private purchases (P).")
    sold: TradeTotals = Field(description="Everyone's open-market or private sales (S).")
    bought_planned: TradeTotals = Field(
        description="The part of `bought` from filings that say the trades were made under a "
        "Rule 10b5-1 plan, set up in advance."
    )
    sold_planned: TradeTotals = Field(description="The part of `sold` under 10b5-1 plans.")
    filings: int
    owners: list[OwnerActivity] = Field(
        description="By value bought and sold, largest first; at most 50. Totals count everyone."
    )


TradeSide = Literal["buy", "sell"]


class IssuerOut(BaseModel):
    cik: int
    name: str = Field(description='Readable: "Lennar Corp" for EDGAR\'s "LENNAR CORP /NEW/".')
    ticker: str | None = Field(
        description=(
            "The company's ticker in SEC's ticker list, which `/companies/{ticker}` takes; null "
            "for a company that isn't in it."
        )
    )


class InsiderTrade(BaseModel):
    """One Form 4's open-market purchases, or its sales, of one company's stock."""

    accession_no: str
    filed_at: date
    transaction_date: date = Field(description="The date of the latest trade counted.")
    issuer: IssuerOut = Field(
        description="Whose stock was traded, which can differ from the company that filed."
    )
    reporting_owners: list[ReportingOwnerOut] = Field(
        description="In the filing's order. Joint filers share the row, so trades count once."
    )
    side: TradeSide
    shares: float
    value: float = Field(description="Shares times price, over the trades with a reported price.")
    average_price: float | None = Field(
        description="Value per priced share; null when the filing gives no price for any of them."
    )
    unpriced_shares: float = Field(
        description="Shares whose price the filing gives only in a footnote, so not in `value`."
    )
    is_10b5_1: bool | None = Field(
        description=(
            "Whether the filing says the trades were made under a Rule 10b5-1 plan: a trading "
            "plan set up in advance, which then trades on its own schedule. It covers the "
            "whole filing. Null when the filing doesn't say."
        )
    )
    direct_holdings_before: float | None = Field(
        default=None,
        description=(
            "Shares held directly before these trades: the last trade's shares owned after, "
            "plus the shares sold or minus those bought (other transactions in the filing aren't "
            "counted). 0 for a first purchase. Null when any of the trades is held indirectly "
            "(trusts, family), whose holdings can't be told apart, or a holding isn't given."
        ),
    )
    direct_holdings_after: float | None = Field(
        default=None, description="Shares held directly after the last of these trades."
    )


class InsiderTrades(BaseModel):
    side: TradeSide
    days: int
    include_planned: bool = Field(description="Whether 10b5-1 plan trades are included.")
    since: date = Field(description="The earliest transaction date counted.")
    items: list[InsiderTrade] = Field(
        description=(
            "By value, largest first; filings that give no price come last. Equal values: the "
            "latest trade first."
        )
    )


class SnippetPartOut(BaseModel):
    text: str
    match: bool = Field(description="One of the query's words, or a form of it.")


class SearchResultOut(FilingOut):
    score: float = Field(description="Higher is better; comparable within one response only.")
    snippet: list[SnippetPartOut] = Field(
        default_factory=list,
        description=(
            "The passage of the summary that best matches the query, in parts, the matching "
            "words marked. Plain text: show `match` parts highlighted. Empty for a filing not "
            "yet summarized."
        ),
    )


class SearchResponse(BaseModel):
    query: str
    mode: Literal["keyword", "semantic", "hybrid"] = Field(description="The mode actually used.")
    degraded: bool = Field(
        description="True when semantic or hybrid search was requested but fell back to keywords."
    )
    items: list[SearchResultOut]


class GoogleSignIn(BaseModel):
    credential: str = Field(
        min_length=1,
        max_length=8192,
        description="The ID token (a JWT) that Google's Sign in with Google button returns.",
    )


class UserOut(BaseModel):
    id: int
    email: str
    created_at: datetime
    is_admin: bool = Field(
        default=False, description="Reviews company suggestions (GET /admin/company-requests)."
    )
    email_alerts: bool = Field(
        default=True,
        description=(
            "Whether this site sends alerts by email. When false, new alerts can't use email "
            "(the site has no mail sender set up)."
        ),
    )


def _sorted_unique(forms: list[AlertFormType]) -> list[AlertFormType]:
    return sorted(set(forms))


FormTypes = Annotated[list[AlertFormType], AfterValidator(_sorted_unique)]
_FORM_TYPES_HELP = (
    "Alert only about these forms (earnings-call: a call's Q&A summary); empty means every form, "
    "call Q&A included."
)
_TARGET_HELP = (
    "A Discord or Slack webhook URL. For email, your account's address: the default, and the only "
    "one allowed."
)
_FORM4_TRADES_HELP = (
    "Form 4s only: alert about every one (all), only those reporting open-market buys or sells "
    "(open_market, SEC codes P and S), or only purchases (purchases). Other forms ignore it."
)
_FORM4_MIN_VALUE_HELP = (
    "Form 4s only: alert only when those open-market trades total at least this many US dollars "
    "(shares x price). A trade priced only in a footnote counts as meeting it. Null for no minimum."
)
Form4MinValue = Annotated[int, Field(ge=1, le=10**12)]
AlertQuery = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
_QUERY_HELP = (
    "Keyword alert: only filings whose summary matches this search, with the search's syntax "
    '("buyback", "resign OR retire", \'"credit facility"\', "-routine"). Without a ticker, any '
    "watchlist company's matching filings."
)


def _known_items(items: list[str]) -> list[str]:
    unknown = [item for item in items if item not in ITEM_TITLES]
    if unknown:
        raise ValueError(f"unknown 8-K item(s): {', '.join(unknown)} (e.g. 2.02 or 5.02)")
    return sorted(set(items))


Form8KItems = Annotated[
    list[Annotated[str, Field(max_length=5)]], Field(max_length=40), AfterValidator(_known_items)
]
_FORM8K_ITEMS_HELP = (
    "8-Ks only: alert only when the 8-K reports one of these items, e.g. 2.02 (results) or 5.02 "
    "(officer changes); empty means every 8-K. Other forms ignore it."
)
_UNUSUAL_ONLY_HELP = (
    "Only filings the timeline model found unusual for their company (`timeline_score.unusual` "
    "on filings), never earnings-call Q&A, which isn't scored. With no ticker and no query: "
    "every unusual filing on the watchlist."
)
NO_SUBJECT = "give a ticker, a query, or unusual_only (or a combination)"
NO_SUBJECTS = "give tickers, a query, or unusual_only (or a combination)"


class SubscriptionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticker: str | None = Field(
        default=None,
        min_length=1,
        max_length=20,
        examples=["AAPL"],
        description="The company. Optional with a `query` or `unusual_only`: without one, every "
        "watchlist company.",
    )
    query: AlertQuery | None = Field(default=None, description=_QUERY_HELP)
    form_types: FormTypes = Field(default_factory=list, description=_FORM_TYPES_HELP)
    form4_trades: Form4Trades = Field(default="all", description=_FORM4_TRADES_HELP)
    form4_min_value: Form4MinValue | None = Field(default=None, description=_FORM4_MIN_VALUE_HELP)
    form8k_items: Form8KItems = Field(default_factory=list, description=_FORM8K_ITEMS_HELP)
    unusual_only: bool = Field(default=False, description=_UNUSUAL_ONLY_HELP)
    channel: Channel
    target: str | None = Field(default=None, max_length=500, description=_TARGET_HELP)

    @model_validator(mode="after")
    def _has_a_subject(self) -> "SubscriptionCreate":
        if self.ticker is None and self.query is None and not self.unusual_only:
            raise ValueError(NO_SUBJECT)
        return self


class SubscriptionUpdate(BaseModel):
    """Omitted fields keep their current values."""

    model_config = ConfigDict(extra="forbid")

    form_types: FormTypes | None = Field(default=None, description=_FORM_TYPES_HELP)
    form4_trades: Form4Trades | None = Field(default=None, description=_FORM4_TRADES_HELP)
    form4_min_value: Form4MinValue | None = Field(
        default=None,
        description=_FORM4_MIN_VALUE_HELP + " To remove a minimum, send null explicitly.",
    )
    form8k_items: Form8KItems | None = Field(default=None, description=_FORM8K_ITEMS_HELP)
    unusual_only: bool | None = Field(default=None, description=_UNUSUAL_ONLY_HELP)
    channel: Channel | None = Field(
        default=None,
        description="A new channel needs a new `target`, except email, which uses your address.",
    )
    target: str | None = Field(default=None, max_length=500, description=_TARGET_HELP)


class ForecastCheck(BaseModel):
    """How this type's forecasts did on the years held out for the check (ADR-0024, phase 5)."""

    since: date | None
    until: date | None
    forecasts: int = Field(description="Company forecasts checked.")
    observed: int = Field(description="Of them, how many had a filing of the type within 90 days.")
    expected: float = Field(description="How many the forecasts expected, summed.")


class FilingForecast(BaseModel):
    """The chance of at least one filing of a rare type in the next 90 days, as the timeline model
    gives it from the company's filing timeline, calibrated. It describes filings, not what a
    company does or will do. It isn't investment advice."""

    type: str = Field(description='The filing type: "NT 10-K", "8-K 4.02".')
    filings: str = Field(description="The type in words, as filings.")
    chance: float = Field(ge=0, le=1)
    chance_text: str = Field(description='As a whole percentage, or "under 1%".')
    sentence: str = Field(
        description="The forecast in a sentence: such filings followed timelines like this one "
        "within 90 days in so many cases."
    )
    all_companies: float | None = Field(
        description="The share of all companies' 90-day stretches with such a filing."
    )
    all_companies_text: str | None
    industry: float | None = Field(
        description="The same share among companies in the company's SIC major group; null when "
        "the company has no SIC code."
    )
    industry_text: str | None
    earlier: float | None = Field(
        description="The chance about a month before (the response's `compared_with`); null "
        "without a forecast from then."
    )
    earlier_text: str | None
    trend: Literal["rising", "falling", "steady"] | None = Field(
        description="How the chance moved since then: rising or falling from a change of at least "
        "one percentage point and half its odds that is also clearly more than the simulation's "
        "own noise. Not good or bad by itself."
    )
    trend_shared: bool | None = Field(
        description="For a rising or falling chance, whether other watchlist companies' chances "
        "typically moved about as much the same way, as they do with the season; null for a "
        "steady one, or with too few companies to say."
    )
    checked: ForecastCheck | None


class CompanyForecast(BaseModel):
    ticker: str
    made_at: datetime | None = Field(
        description="When the newest forecast was made (each night); null when there is none."
    )
    horizon_days: int
    compared_with: date | None = Field(
        description="The day of the forecast `earlier` and `trend` compare with, about a month "
        "before; null when there is none."
    )
    industry_group: str | None = Field(
        description="The company's SIC major group, which the industry shares are for."
    )
    forecasts: list[FilingForecast] = Field(
        description="Only the types whose forecasts passed the check on the held-out years; "
        "empty until any has."
    )


class CompanyRef(BaseModel):
    cik: int
    ticker: str
    name: str


class DeliveryOut(BaseModel):
    status: Literal["pending", "sent", "failed"] = Field(
        description="pending: not delivered yet and will be retried; failed: rejected for good."
    )
    accession_no: str | None = Field(
        description="The filing the alert was about; null for an earnings call's Q&A."
    )
    call_id: int | None = Field(
        default=None,
        description="The earnings call whose Q&A the alert was about (GET /call-summaries/{id}).",
    )
    at: datetime = Field(description="When it was sent, or last attempted.")
    error: str | None = Field(
        description="Why the last attempt failed, e.g. a deleted webhook. Null once sent."
    )


class SubscriptionOut(BaseModel):
    id: int
    company: CompanyRef | None = Field(
        description="Null for a keyword or unusual-only alert on every watchlist company."
    )
    query: str | None = Field(description="A keyword alert's search; null for a plain one.")
    form_types: list[str] = Field(description="Empty means every form.")
    form4_trades: Form4Trades = Field(description=_FORM4_TRADES_HELP)
    form4_min_value: int | None = Field(description=_FORM4_MIN_VALUE_HELP)
    form8k_items: list[str] = Field(description=_FORM8K_ITEMS_HELP)
    unusual_only: bool = Field(description=_UNUSUAL_ONLY_HELP)
    channel: Channel
    target: str = Field(
        description=(
            "Webhook URLs are masked: they contain a secret token, shown only by its last 4 "
            "characters. Email addresses are shown in full."
        )
    )
    created_at: datetime
    last_delivery: DeliveryOut | None = Field(
        default=None, description="The most recent alert for this subscription, if any."
    )


class Destination(BaseModel):
    """Where alerts go. For a webhook, give its URL as `target`, or `target_from` to reuse the
    webhook of one of your existing subscriptions without pasting it again."""

    model_config = ConfigDict(extra="forbid")

    channel: Channel
    target: str | None = Field(default=None, max_length=500, description=_TARGET_HELP)
    target_from: int | None = Field(
        default=None,
        ge=1,
        le=2**63 - 1,
        description="The id of one of your subscriptions on the same channel, to copy its target.",
    )


class SubscriptionBatch(BaseModel):
    """Every combination of `tickers` and `destinations`, with the same settings; with a `query`
    or `unusual_only` and no tickers, one alert on every watchlist company per destination."""

    model_config = ConfigDict(extra="forbid")

    tickers: list[Annotated[str, Field(min_length=1, max_length=20)]] = Field(
        default_factory=list,
        max_length=25,
        examples=[["AAPL", "MSFT"]],
        description="Optional with a `query` or `unusual_only`: none means every watchlist "
        "company.",
    )
    query: AlertQuery | None = Field(default=None, description=_QUERY_HELP)
    form_types: FormTypes = Field(default_factory=list, description=_FORM_TYPES_HELP)
    form4_trades: Form4Trades = Field(default="all", description=_FORM4_TRADES_HELP)
    form4_min_value: Form4MinValue | None = Field(default=None, description=_FORM4_MIN_VALUE_HELP)
    form8k_items: Form8KItems = Field(default_factory=list, description=_FORM8K_ITEMS_HELP)
    unusual_only: bool = Field(default=False, description=_UNUSUAL_ONLY_HELP)
    destinations: list[Destination] = Field(min_length=1, max_length=5)

    @model_validator(mode="after")
    def _has_a_subject(self) -> "SubscriptionBatch":
        if not self.tickers and self.query is None and not self.unusual_only:
            raise ValueError(NO_SUBJECTS)
        return self


MAX_PREVIEW_DAYS = 365


class AlertPreviewQuery(BaseModel):
    """An alert's settings, as for `POST /subscriptions/batch` but without destinations."""

    model_config = ConfigDict(extra="forbid")

    tickers: list[Annotated[str, Field(min_length=1, max_length=20)]] = Field(
        default_factory=list,
        max_length=25,
        description="Optional with a `query` or `unusual_only`: none means every watchlist "
        "company.",
    )
    query: AlertQuery | None = Field(default=None, description=_QUERY_HELP)
    form_types: FormTypes = Field(default_factory=list, description=_FORM_TYPES_HELP)
    form4_trades: Form4Trades = Field(default="all", description=_FORM4_TRADES_HELP)
    form4_min_value: Form4MinValue | None = Field(default=None, description=_FORM4_MIN_VALUE_HELP)
    form8k_items: Form8KItems = Field(default_factory=list, description=_FORM8K_ITEMS_HELP)
    unusual_only: bool = Field(default=False, description=_UNUSUAL_ONLY_HELP)
    days: int = Field(
        default=90, ge=1, le=MAX_PREVIEW_DAYS, description="How far back, by filing date."
    )

    @model_validator(mode="after")
    def _has_a_subject(self) -> "AlertPreviewQuery":
        if not self.tickers and self.query is None and not self.unusual_only:
            raise ValueError(NO_SUBJECTS)
        return self


class CallPreviewOut(BaseModel):
    id: int = Field(description="The call's id, for GET /call-summaries/{id}.")
    ticker: str
    company_name: str
    call_date: date
    headline: str = Field(description="Its Q&A summary's headline.")


class AlertPreview(BaseModel):
    since: date = Field(description="The first filing (and call) date looked at.")
    matched: int = Field(description="How many filings since then would have sent the alert.")
    capped: bool = Field(
        description="Only the newest candidates were checked, so `matched` is a lower bound."
    )
    items: list[FilingOut] = Field(description="The newest of them, at most 10.")
    calls_matched: int = Field(
        description=(
            "How many earnings calls since then would have sent it, once their Q&A was "
            "summarized (ADR-0022): for an alert on companies, not a keyword or unusual-only "
            "alert, that takes every form or earnings-call."
        ),
    )
    calls: list[CallPreviewOut] = Field(description="The newest of those calls, at most 10.")


class SubscriptionBatchOut(BaseModel):
    created: list[SubscriptionOut]
    existing: list[SubscriptionOut] = Field(
        description="Combinations you were already subscribed to, left unchanged."
    )


# --- Company suggestions -------------------------------------------------------------------------


def _note(value: str | None) -> str | None:
    if value is None:
        return None
    note = " ".join(value.split())
    return note or None


RequestStatusName = Literal["open", "added", "declined"]


class CompanyRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticker: str = Field(min_length=1, max_length=20, description="e.g. NOW, or BRK.B.")
    note: Annotated[str | None, AfterValidator(_note)] = Field(
        default=None, max_length=500, description="Why it's worth following (optional)."
    )


class CompanyRequestOut(BaseModel):
    id: int
    company: CompanyRef
    note: str | None
    status: RequestStatusName = Field(
        description="open: not decided yet; added: on the watchlist now; declined: not added."
    )
    created_at: datetime
    decided_at: datetime | None


class RequestNoteOut(BaseModel):
    note: str
    by: str = Field(description="Who wrote it, the email partly masked.")
    at: datetime


class CompanySuggestionOut(BaseModel):
    """Every suggestion of one company, for the admin."""

    company: CompanyRef
    on_watchlist: bool
    requests: int = Field(description="How many people asked for it.")
    first_requested_at: datetime
    last_requested_at: datetime
    status: RequestStatusName
    notes: list[RequestNoteOut] = Field(description="The notes people left, newest first.")


class CompanyRequestDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: RequestStatusName = Field(
        description="added once it's on the watchlist, declined, or open to reconsider."
    )
