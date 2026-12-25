"""The timeline model's forecasts in words (ADR-0024, phase 5).

The nightly job (filings_timeline.nightly) saves each watchlist company's calibrated chances of
the rare filing types in `timeline_forecasts`, with the calibration in `timeline_forecast.json`
(here, so the API, which has no numpy, reads the same file). The API shows a company's forecast
on its page and nowhere else, under ADR-0024's rules:

- Only the types that passed the check on the test years (`passed`); none until it has run.
- Filings, never conduct: "8-Ks reporting item 4.02 (...) followed filing timelines like this
  one within 90 days in 2% of cases", never "X may restate its financials".
- Each chance beside its base rates (all companies, and the company's industry group) and the
  check's numbers for its type; small ones as "under 1%".
- Never in alerts, and no list of companies ranked by a forecast.

A chance also says whether it rose or fell since about a month before (`trend`), only when it
moved by more than one forecast differs from another of the same day.
"""

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from statistics import median
from typing import Any, Literal

from filings_common.parsed import ITEM_TITLES

CALIBRATION_FILE = "timeline_forecast.json"

# "A month before": the forecast made 28 to 35 days before the newest, the latest of them. When a
# company has none (new on the watchlist, or the job was down), the nightly job makes the one it
# would have made LOOK_BACK_DAYS before (filings_timeline.nightly).
EARLIER_DAYS = (28, 35)
LOOK_BACK_DAYS = 30

# How far a chance must move to be called rising or falling: a percentage point, half its odds, and
# TREND_ERRORS times the standard error of the difference. A forecast averages 32 simulated
# futures, so two made on one day differ: without the last condition a third of the moves in a
# month were no larger than that (ADR-0024, "Rising and falling forecasts").
TREND_ODDS = 1.5
TREND_POINTS = 0.01
TREND_ERRORS = 2.5
TYPICAL_FROM = 20  # companies, to say how their chances typically moved

Trend = Literal["rising", "falling", "steady"]

# The rare types the model forecasts (filings_timeline.forecast.TARGETS), as plural filings.
_FORMS = {
    "NT 10-K": "notices that an annual report will be late (NT 10-K)",
    "NT 10-Q": "notices that a quarterly report will be late (NT 10-Q)",
    "10-K/A": "amended annual reports (10-K/A)",
    "10-Q/A": "amended quarterly reports (10-Q/A)",
    "DEFC14A": "proxy statements for a contested vote (DEFC14A)",
    "DFAN14A": "proxy materials filed by someone other than the company's management (DFAN14A)",
    "PX14A6G": "notices of exempt solicitation, usually from shareholders (PX14A6G)",
    "15-12B": "notices ending the registration of exchange-listed securities (Form 15-12B)",
    "15-12G": "notices ending the registration of a class of securities (Form 15-12G)",
    "15-15D": "notices suspending the duty to file reports (Form 15-15D)",
    "25-NSE": "notices from an exchange removing securities from listing (Form 25-NSE)",
    "25": "notices removing securities from listing, filed by the company (Form 25)",
}

# SIC major groups (the code's first two digits), as OSHA's SIC Manual names them; the industry
# base rates are by major group.
SIC_MAJOR_GROUPS = {
    1: "Agricultural production, crops",
    2: "Agricultural production, livestock and animal specialties",
    7: "Agricultural services",
    8: "Forestry",
    9: "Fishing, hunting, and trapping",
    10: "Metal mining",
    12: "Coal mining",
    13: "Oil and gas extraction",
    14: "Mining and quarrying of nonmetallic minerals, except fuels",
    15: "Building construction general contractors and operative builders",
    16: "Heavy construction other than building construction contractors",
    17: "Construction special trade contractors",
    20: "Food and kindred products",
    21: "Tobacco products",
    22: "Textile mill products",
    23: "Apparel and other finished products made from fabrics and similar materials",
    24: "Lumber and wood products, except furniture",
    25: "Furniture and fixtures",
    26: "Paper and allied products",
    27: "Printing, publishing, and allied industries",
    28: "Chemicals and allied products",
    29: "Petroleum refining and related industries",
    30: "Rubber and miscellaneous plastics products",
    31: "Leather and leather products",
    32: "Stone, clay, glass, and concrete products",
    33: "Primary metal industries",
    34: "Fabricated metal products, except machinery and transportation equipment",
    35: "Industrial and commercial machinery and computer equipment",
    36: "Electronic and other electrical equipment and components, except computer equipment",
    37: "Transportation equipment",
    38: "Measuring, analyzing, and controlling instruments; photographic, medical and optical "
    "goods; watches and clocks",
    39: "Miscellaneous manufacturing industries",
    40: "Railroad transportation",
    41: "Local and suburban transit and interurban highway passenger transportation",
    42: "Motor freight transportation and warehousing",
    43: "United States Postal Service",
    44: "Water transportation",
    45: "Transportation by air",
    46: "Pipelines, except natural gas",
    47: "Transportation services",
    48: "Communications",
    49: "Electric, gas, and sanitary services",
    50: "Wholesale trade, durable goods",
    51: "Wholesale trade, non-durable goods",
    52: "Building materials, hardware, garden supply, and mobile home dealers",
    53: "General merchandise stores",
    54: "Food stores",
    55: "Automotive dealers and gasoline service stations",
    56: "Apparel and accessory stores",
    57: "Home furniture, furnishings, and equipment stores",
    58: "Eating and drinking places",
    59: "Miscellaneous retail",
    60: "Depository institutions",
    61: "Non-depository credit institutions",
    62: "Security and commodity brokers, dealers, exchanges, and services",
    63: "Insurance carriers",
    64: "Insurance agents, brokers, and service",
    65: "Real estate",
    67: "Holding and other investment offices",
    70: "Hotels, rooming houses, camps, and other lodging places",
    72: "Personal services",
    73: "Business services",
    75: "Automotive repair, services, and parking",
    76: "Miscellaneous repair services",
    78: "Motion pictures",
    79: "Amusement and recreation services",
    80: "Health services",
    81: "Legal services",
    82: "Educational services",
    83: "Social services",
    84: "Museums, art galleries, and botanical and zoological gardens",
    86: "Membership organizations",
    87: "Engineering, accounting, research, management, and related services",
    88: "Private households",
    89: "Miscellaneous services",
    91: "Executive, legislative, and general government, except finance",
    92: "Justice, public order, and safety",
    93: "Public finance, taxation, and monetary policy",
    94: "Administration of human resource programs",
    95: "Administration of environmental quality and housing programs",
    96: "Administration of economic programs",
    97: "National security and international affairs",
    99: "Nonclassifiable establishments",
}


@cache
def calibration() -> dict[str, Any]:
    """The calibration the nightly job uses; empty when there is none yet."""
    source = files("filings_common").joinpath(CALIBRATION_FILE)
    if not source.is_file():
        return {}
    data: dict[str, Any] = json.loads(source.read_text())
    return data


def shown_types(data: dict[str, Any] | None = None) -> tuple[str, ...]:
    """The types whose forecasts are shown: those that passed the check on the test years."""
    data = calibration() if data is None else data
    return tuple(data.get("passed", ()))


def filings(token: str) -> str:
    """The type as plural filings: "8-Ks reporting item 4.02 (Non-Reliance on ...)"."""
    if token.startswith("8-K "):
        item = token.removeprefix("8-K ")
        title = ITEM_TITLES.get(item)
        return f"8-Ks reporting item {item}" + (f" ({title})" if title else "")
    return _FORMS.get(token, f"Forms {token}")


def chance(probability: float) -> str:
    """A chance as a whole percentage; under 1% and over 99% as such."""
    if probability < 0.01:
        return "under 1%"
    if probability > 0.99:
        return "over 99%"
    return f"{int(probability * 100 + 0.5)}%"


def log_odds(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def trend(now: float, before: float, error_now: float, error_before: float) -> Trend:
    """Whether a chance moved clearly since an earlier forecast: by a percentage point or more,
    by half its odds or more (3% to 4.4%, or 30% to 39%), and by more than simulating other
    futures would move it (the two standard errors)."""
    moved = abs(now - before)
    if moved < max(TREND_POINTS, TREND_ERRORS * math.hypot(error_now, error_before)):
        return "steady"
    change = log_odds(now) - log_odds(before)
    if abs(change) < math.log(TREND_ODDS):
        return "steady"
    return "rising" if change > 0 else "falling"


def typical_moves(
    pairs: Iterable[tuple[Mapping[str, float], Mapping[str, float]]],
) -> dict[str, float]:
    """For each type, the median change of the log-odds over companies' (newest, a month before)
    chances: the season's, mostly. Empty for fewer than TYPICAL_FROM companies."""
    moves: dict[str, list[float]] = {}
    for now, before in pairs:
        for token in now.keys() & before.keys():
            moves.setdefault(token, []).append(log_odds(now[token]) - log_odds(before[token]))
    return {token: median(m) for token, m in moves.items() if len(m) >= TYPICAL_FROM}


def shared(now: float, before: float, typical: float) -> bool:
    """Whether a chance that rose or fell clearly did so much as other companies' chances did:
    without their typical move, less than TREND_ODDS is left of its own."""
    change = log_odds(now) - log_odds(before)
    own = change - typical if change > 0 else typical - change
    return own < math.log(TREND_ODDS)


def sentence(token: str, probability: float, horizon_days: int) -> str:
    described = filings(token)
    return (
        f"{described[0].upper()}{described[1:]} followed filing timelines like this one within "
        f"{horizon_days} days in {chance(probability)} of cases."
    )


def industry_group(sic: str | None) -> int | None:
    """The SIC major group of a code ("3571" -> 35); None without a usable code."""
    if not sic or not sic[:2].isdigit():
        return None
    return int(sic[:2])


@dataclass(frozen=True)
class TypeCheck:
    """How the forecasts of one type did on the test years."""

    since: str | None
    until: str | None
    forecasts: int
    observed: int
    expected: float


def type_check(token: str, data: dict[str, Any] | None = None) -> TypeCheck | None:
    data = calibration() if data is None else data
    row = next((r for r in data.get("test", ()) if r["type"] == token), None)
    if row is None:
        return None
    tested = data.get("tested_on", {})
    return TypeCheck(
        since=tested.get("since"),
        until=tested.get("until"),
        forecasts=int(row["forecasts"]),
        observed=int(row["observed"]),
        expected=float(row["expected"]),
    )


def base_rates(
    token: str, group: int | None, data: dict[str, Any] | None = None
) -> tuple[float | None, float | None]:
    """The share of all companies' 90-day stretches with at least one filing of the type, and
    of the industry group's (None when the group isn't in the calibration's counts)."""
    data = calibration() if data is None else data
    rates = data.get("display_base_rates", {})
    overall = rates.get("overall", {}).get(token)
    industry = rates.get("industry", {}).get(str(group), {}).get(token) if group else None
    return overall, industry
