"""The events of a company's filing timeline (ADR-0024): which filings count, and as what.

An event is a token (what happened) plus, for an insider filing, its marks (`marks.py`). One filing
can give several events: an 8-K gives one per item it reports.

What a timeline holds:

- The company's own filings about itself: annual and quarterly reports (and their amendments and
  late notices), proxy statements, registrations, listing and deregistration, private placements.
- Each 8-K item, except 9.01 (exhibits, attached to most 8-Ks); an 8-K reporting no other item is
  the token "8-K".
- Filings about a deal the company is part of, as buyer or target: merger communications (425),
  tender offers and the target's response, going-private schedules, a dissident's proxy material.
  A company's filing list doesn't say which side it is on, but either way it is in a deal.
- Forms 3, 4 and 5 whose issuer is the company (from SEC's insider data sets, so not the ones the
  company files as a holder of another company's shares). A Form 4's token is its headline trade.

What is left out:

- Schedules 13D and 13G: filed by holders, and a company's list mixes those about it with those
  it files about others (asset managers file thousands).
- Prospectus supplements (424B*) and free-writing prospectuses: banks file thousands of
  structured-note supplements a year.
- Letters and notices that are SEC's own or are published late: comment letters (UPLOAD,
  CORRESP, published weeks after their date), effectiveness notices, confidential treatment
  orders, no-action letters.
- Forms that only became electronic within the period (Form 144 in 2023, ARS in 2022), whose
  counts would jump for reasons that have nothing to do with the company.
- Fund, foreign-issuer and asset-backed forms, and routine annual paperwork (11-K, SD).
- Amendments and revisions of registration statements, proxy statements and tender offer
  schedules: the first filing marks the event.

Token ids are positions in `TOKENS`. Changing the list changes `VOCAB_VERSION`.
"""

from datetime import UTC, datetime

from filings_timeline.marks import Trade

VOCAB_VERSION = 1

# Annual and quarterly reports, by every name they've had since 2006.
_ANNUAL = {"10-K", "10-K405", "10-KSB", "10KSB", "10-KT", "10-KSB40", "10KSB40"}
_QUARTERLY = {"10-Q", "10-QSB", "10QSB", "10-QT"}
_ANNUAL_AMENDED = {f"{form}/A" for form in _ANNUAL}
_QUARTERLY_AMENDED = {f"{form}/A" for form in _QUARTERLY}

# form type on EDGAR -> token
_FORM_TOKENS: dict[str, str] = {
    **dict.fromkeys(_ANNUAL, "10-K"),
    **dict.fromkeys(_QUARTERLY, "10-Q"),
    **dict.fromkeys(_ANNUAL_AMENDED, "10-K/A"),
    **dict.fromkeys(_QUARTERLY_AMENDED, "10-Q/A"),
    "NT 10-K": "NT 10-K",  # notification of late filing
    "NTN 10K": "NT 10-K",
    "NT 10-Q": "NT 10-Q",
    "NTN 10Q": "NT 10-Q",
    "8-K/A": "8-K/A",
    # Proxy and information statements
    "DEF 14A": "DEF 14A",  # the annual meeting's proxy
    "PRE 14A": "PRE 14A",  # preliminary: filed when the meeting has more than routine business
    "DEFA14A": "DEFA14A",  # additional soliciting material
    "DEFM14A": "DEFM14A",  # merger proxy
    "PREM14A": "PREM14A",
    "DEFC14A": "DEFC14A",  # contested solicitation
    "PREC14A": "PREC14A",
    "DFAN14A": "DFAN14A",  # material from a dissident
    "PREN14A": "DFAN14A",  # a dissident's own proxy statement
    "DEFN14A": "DFAN14A",
    "PX14A6G": "PX14A6G",  # a shareholder's exempt solicitation (a "vote no" campaign)
    "DEF 14C": "DEF 14C",  # information statement (action without a vote)
    "PRE 14C": "PRE 14C",
    "DEFM14C": "DEFM14A",  # a merger approved by written consent instead of a vote
    "PREM14C": "PREM14A",
    # Deals
    "425": "425",  # business combination communications
    "SC TO-T": "SC TO-T",  # third-party tender offer
    "SC TO-I": "SC TO-I",  # the company's own tender offer (a buyback)
    "SC TO-C": "SC TO-C",  # communications before a tender offer starts
    "SC 14D9": "SC 14D9",  # the target's response to a tender offer
    "SC14D9C": "SC 14D9",
    "SC 13E3": "SC 13E3",  # going private
    # Registrations and offerings
    "S-1": "S-1",
    "S-11": "S-1",  # a REIT's registration
    "S-3": "S-3",
    "S-3ASR": "S-3ASR",
    "S-4": "S-4",
    "S-8": "S-8",
    "S-8 POS": "S-8 POS",
    "POS AM": "POS AM",
    "D": "D",  # private placement notice
    # Listing and deregistration
    "8-A12B": "8-A12B",
    "8-A12G": "8-A12G",
    "25-NSE": "25-NSE",  # the exchange delists a security
    "25": "25",  # the company delists a security
    "15-12B": "15-12B",  # deregistration
    "15-12G": "15-12G",
    "15-15D": "15-15D",
    # Insider filings without trades
    "3": "3",  # a new insider's first report
    "3/A": "3/A",
    "4/A": "4/A",
    "5": "5",  # annual report of trades not reported on Form 4
    "5/A": "5/A",
}

# 8-K items as numbered since August 2004 (9.01, exhibits, is left out).
ITEMS_8K = (
    *("1.01", "1.02", "1.03", "1.04", "1.05"),
    *("2.01", "2.02", "2.03", "2.04", "2.05", "2.06"),
    *("3.01", "3.02", "3.03"),
    *("4.01", "4.02"),
    *("5.01", "5.02", "5.03", "5.04", "5.05", "5.06", "5.07", "5.08"),
    *("6.01", "6.02", "6.03", "6.04", "6.05"),
    *("7.01", "8.01"),
)

FORM4_TOKENS = {trade: f"4 {trade.name.lower()}" for trade in Trade}

TOKENS: tuple[str, ...] = (
    *dict.fromkeys(_FORM_TOKENS.values()),
    "8-K",
    *(f"8-K {item}" for item in ITEMS_8K),
    *FORM4_TOKENS.values(),
)
TOKEN_IDS = {token: index for index, token in enumerate(TOKENS)}

INSIDER_FORMS = frozenset({"3", "3/A", "4", "4/A", "5", "5/A"})

# Filings every company makes on a schedule. The timeline model is judged on the others
# (ADR-0024's gate).
ROUTINE = frozenset({"10-K", "10-Q", "8-K 2.02", "DEF 14A"})

# Periodic reports: a company needs a few to be in the dataset at all.
PERIODIC_FORMS = frozenset(_ANNUAL | _QUARTERLY)

# Splits by time (ADR-0024): train before 2022, validate 2022-2023, test from 2024.
START = datetime(2006, 1, 1, tzinfo=UTC)  # the insider data sets begin with 2006
VALIDATION_START = datetime(2022, 1, 1, tzinfo=UTC)
TEST_START = datetime(2024, 1, 1, tzinfo=UTC)


# 8-Ks of a company that succeeded another (a new holding company, a reincorporation) report
# items like any other.
_8K_FORMS = frozenset({"8-K", "8-K12B", "8-K12G3"})


def filing_tokens(form: str, items: str = "") -> list[str]:
    """The tokens of a company's own filing; [] for a form the timeline leaves out. Forms 3, 4
    and 5 are tokens too, but a Form 4's token depends on its trades (`form4_token`)."""
    form = " ".join(form.upper().split())
    if form in _8K_FORMS:
        reported = [item.strip() for item in items.split(",")]
        tokens = [f"8-K {item}" for item in ITEMS_8K if item in reported]
        return tokens or ["8-K"]
    token = _FORM_TOKENS.get(form)
    return [token] if token else []


def form4_token(trade: Trade) -> str:
    return FORM4_TOKENS[trade]
