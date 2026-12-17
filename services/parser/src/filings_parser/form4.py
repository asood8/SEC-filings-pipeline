"""Form 4 parser: statements of changes in beneficial ownership (insider trades).

A Form 4 is an XML `ownershipDocument` (SEC's EDGAR Ownership XML Technical Specification). Most
fields hold their data in a `<value>` child, and any field may instead, or as well, cite footnotes
with `<footnoteId id="F1"/>`. A price can be given only in a footnote, for example. So every value
is optional, and each row keeps the IDs of the footnotes it cites.

Parsing uses the standard library: Python's bundled expat rejects entity-expansion attacks, and
ElementTree never fetches external entities.
"""

import xml.etree.ElementTree as ET
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from filings_common.db import CompanyEvent, EventSource, Filing, Form4Filing, Form4Transaction
from filings_common.parsed import (
    Form4,
    Holding,
    Issuer,
    ReportingOwner,
    Signature,
    Transaction,
)
from filings_parser import amendments
from filings_parser.documents import RawExhibit
from filings_timeline import events
from filings_timeline import marks as m

# Still 1 after amendments added `date_of_original_submission`: it is None for every Form 4, so
# payloads stored before read the same. Still 1 after `timeliness` (2026-12-17): a payload stored
# before reads as unflagged, so a timeline event rebuilt from it is late only by its dates. SEC's
# flag is set on 0.09% of 2026's Form 4s; a reparse (filings-replay discovered) recovers it.
PARSER_VERSION = 1


class Form4ParseError(ValueError):
    pass


def _text(element: ET.Element | None, path: str) -> str | None:
    if element is None:
        return None
    found = element.find(path)
    if found is None:
        return None
    text = "".join(found.itertext()).strip()
    return text or None


def _value(element: ET.Element, path: str) -> str | None:
    return _text(element, f"{path}/value")


def _number(element: ET.Element, path: str) -> float | None:
    text = _value(element, path)
    return float(text.replace(",", "")) if text else None


def _date(element: ET.Element, path: str) -> date | None:
    text = _value(element, path)
    # xs:date may carry a timezone suffix (2026-09-10-05:00); the calendar date is what matters.
    return date.fromisoformat(text[:10]) if text else None


def _flag(element: ET.Element | None, path: str) -> bool | None:
    text = _text(element, path)
    if text is None:
        return None
    lowered = text.lower()
    if lowered in ("1", "true"):
        return True
    if lowered in ("0", "false"):
        return False
    raise Form4ParseError(f"not a boolean in <{path}>: {text!r}")


def _footnote_ids(element: ET.Element) -> list[str]:
    ids = (f.get("id") for f in element.iter("footnoteId"))
    return list(dict.fromkeys(i for i in ids if i))


def _required(value: str | None, what: str) -> str:
    if value is None:
        raise Form4ParseError(f"missing {what}")
    return value


def _position_fields(row: ET.Element, *, derivative: bool) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "derivative": derivative,
        "security_title": _required(_value(row, "securityTitle"), "securityTitle"),
        "shares_owned_after": _number(
            row, "postTransactionAmounts/sharesOwnedFollowingTransaction"
        ),
        "direct_or_indirect": _value(row, "ownershipNature/directOrIndirectOwnership"),
        "nature_of_ownership": _value(row, "ownershipNature/natureOfOwnership"),
        "footnote_ids": _footnote_ids(row),
    }
    if derivative:
        fields |= {
            "exercise_price": _number(row, "conversionOrExercisePrice"),
            "exercise_date": _date(row, "exerciseDate"),
            "expiration_date": _date(row, "expirationDate"),
            "underlying_title": _value(row, "underlyingSecurity/underlyingSecurityTitle"),
            "underlying_shares": _number(row, "underlyingSecurity/underlyingSecurityShares"),
        }
    return fields


def _transaction(row: ET.Element, *, derivative: bool) -> Transaction:
    return Transaction(
        **_position_fields(row, derivative=derivative),
        transaction_date=_date(row, "transactionDate"),
        code=_text(row, "transactionCoding/transactionCode"),
        equity_swap=_flag(row, "transactionCoding/equitySwapInvolved"),
        shares=_number(row, "transactionAmounts/transactionShares"),
        price_per_share=_number(row, "transactionAmounts/transactionPricePerShare"),
        acquired_disposed=_value(row, "transactionAmounts/transactionAcquiredDisposedCode"),
        timeliness=_timeliness(row),
    )


def _timeliness(row: ET.Element) -> str | None:
    value = (_value(row, "transactionTimeliness") or "").strip().upper()
    return value if value in ("E", "L") else None


def _owner(element: ET.Element) -> ReportingOwner:
    relationship = element.find("reportingOwnerRelationship")
    return ReportingOwner(
        cik=int(_required(_text(element, "reportingOwnerId/rptOwnerCik"), "rptOwnerCik")),
        name=_required(_text(element, "reportingOwnerId/rptOwnerName"), "rptOwnerName"),
        is_director=_flag(relationship, "isDirector") or False,
        is_officer=_flag(relationship, "isOfficer") or False,
        is_ten_percent_owner=_flag(relationship, "isTenPercentOwner") or False,
        is_other=_flag(relationship, "isOther") or False,
        officer_title=_text(relationship, "officerTitle"),
        other_text=_text(relationship, "otherText"),
    )


def parse_form4(raw: bytes) -> Form4:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise Form4ParseError(f"not well-formed XML: {exc}") from exc
    if root.tag != "ownershipDocument":
        raise Form4ParseError(f"expected <ownershipDocument>, got <{root.tag}>")

    owners = [_owner(o) for o in root.findall("reportingOwner")]
    if not owners:
        raise Form4ParseError("no reportingOwner")
    period = _required(_text(root, "periodOfReport"), "periodOfReport")
    original = _text(root, "dateOfOriginalSubmission")
    signatures = [
        Signature(
            name=_required(_text(s, "signatureName"), "signatureName"),
            date=date.fromisoformat(d[:10]) if (d := _text(s, "signatureDate")) else None,
        )
        for s in root.findall("ownerSignature")
    ]
    return Form4(
        document_type=_required(_text(root, "documentType"), "documentType"),
        period_of_report=date.fromisoformat(period[:10]),
        date_of_original_submission=date.fromisoformat(original[:10]) if original else None,
        issuer=Issuer(
            cik=int(_required(_text(root, "issuer/issuerCik"), "issuerCik")),
            name=_required(_text(root, "issuer/issuerName"), "issuerName"),
            trading_symbol=_text(root, "issuer/issuerTradingSymbol"),
        ),
        reporting_owners=owners,
        aff10b5_one=_flag(root, "aff10b5One"),
        transactions=[
            *(
                _transaction(t, derivative=False)
                for t in root.findall("nonDerivativeTable/nonDerivativeTransaction")
            ),
            *(
                _transaction(t, derivative=True)
                for t in root.findall("derivativeTable/derivativeTransaction")
            ),
        ],
        holdings=[
            *(
                Holding(**_position_fields(h, derivative=False))
                for h in root.findall("nonDerivativeTable/nonDerivativeHolding")
            ),
            *(
                Holding(**_position_fields(h, derivative=True))
                for h in root.findall("derivativeTable/derivativeHolding")
            ),
        ],
        footnotes={
            f.get("id", ""): "".join(f.itertext()).strip()
            for f in root.findall("footnotes/footnote")
        },
        remarks=_text(root, "remarks"),
        signatures=signatures,
    )


def parse(raw: bytes, exhibits: Sequence[RawExhibit] = ()) -> dict[str, Any]:
    """The JSON-ready payload stored in MongoDB. Form 4s have no exhibits worth parsing."""
    return parse_form4(raw).model_dump(mode="json")


def transaction_rows(accession_no: str, form: Form4) -> list[dict[str, Any]]:
    """The filing's `form4_transactions` rows, numbered from 1 in payload order."""
    return [
        {
            "accession_no": accession_no,
            "line": line,
            "is_derivative": t.derivative,
            "security_title": t.security_title,
            "transaction_date": t.transaction_date,
            "code": t.code,
            "shares": t.shares,
            "price_per_share": t.price_per_share,
            "acquired_disposed": t.acquired_disposed,
            "shares_owned_after": t.shares_owned_after,
            "direct_or_indirect": t.direct_or_indirect,
            "nature_of_ownership": t.nature_of_ownership,
        }
        for line, t in enumerate(form.transactions, start=1)
    ]


def save_key_fields(session: Session, accession_no: str, payload: dict[str, Any]) -> None:
    """Write the queryable parts of a Form 4 or 4/A to Postgres: upsert its `form4_filings` row,
    rewrite its `form4_transactions` lines, then link amendments and mark the lines they
    restate (filings_parser.amendments). Running it again leaves exactly the same rows."""
    form = Form4.model_validate(payload)
    # First, so an original and its amendment saved at once take turns (amendments module).
    amendments.lock_company(session, "4", form.issuer.cik)
    values = {
        "period_of_report": form.period_of_report,
        "issuer_cik": form.issuer.cik,
        "issuer_name": form.issuer.name,
        "issuer_ticker": form.issuer.trading_symbol,
        "reporting_owners": [o.name for o in form.reporting_owners],
        "reporting_owner_ciks": [o.cik for o in form.reporting_owners],
        "reporting_owner_relationships": [
            o.relationship().model_dump(mode="json") for o in form.reporting_owners
        ],
        "transaction_codes": sorted({t.code for t in form.transactions if t.code}),
        "is_10b5_1": form.aff10b5_one,
    }
    stmt = pg_insert(Form4Filing).values(accession_no=accession_no, **values)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[Form4Filing.accession_no],
            set_={**values, "updated_at": sa.func.now()},
        )
    )
    # The lines are replaced as a set, not upserted one by one, so a reparse that finds fewer
    # lines leaves none behind. The upsert above holds the form4_filings row's lock until the
    # transaction ends, so two handlers rewriting the same filing at once take turns.
    session.execute(
        sa.delete(Form4Transaction).where(Form4Transaction.accession_no == accession_no)
    )
    if rows := transaction_rows(accession_no, form):
        session.execute(sa.insert(Form4Transaction), rows)
    # Rewritten lines lost their marks, and the filing may be (or have) an amendment.
    amendments.form4_saved(session, accession_no, form.date_of_original_submission)
    record_event(session, accession_no, form)


def timeline_event(form: Form4, filed: date) -> events.InsiderEvent:
    """The filing's event in its issuer's timeline (ADR-0024, phase 3), by the rules the
    timeline dataset applied to SEC's insider data sets (filings_timeline.events)."""
    lines = [
        m.Line(
            code=t.code or "",
            derivative=t.derivative,
            shares=_as_in_data_sets(t.shares),
            price=_as_in_data_sets(t.price_per_share),
            owned_after=_as_in_data_sets(t.shares_owned_after),
            direct=t.direct_or_indirect != "I",
            transaction_date=t.transaction_date,
            late=t.timeliness == "L",
        )
        for t in form.transactions
    ]
    owners = [
        m.Owner(
            ",".join(
                box
                for box, checked in (
                    ("Director", o.is_director),
                    ("Officer", o.is_officer),
                    ("TenPercentOwner", o.is_ten_percent_owner),
                    ("Other", o.is_other),
                )
                if checked
            ),
            o.officer_title or "",
        )
        for o in form.reporting_owners
    ]
    return events.insider_event(
        form.document_type,
        lines,
        owners,
        filed=filed,
        checkbox=form.aff10b5_one,
        texts=[*form.footnotes.values(), form.remarks or ""],
    )


def _as_in_data_sets(value: float | None) -> float | None:
    """SEC's insider data sets, which the timeline model was trained on, round figures half up
    to two places: 23,660.235 shares at $42.265 is $999,999.83 in the document but $1,000,113
    there, and the trade's size bucket differs. From the number's shortest decimal form, so
    42.265 rounds to 42.27 as SEC's does, not to the binary float's 42.26."""
    if value is None:
        return None
    return float(Decimal(repr(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def record_event(session: Session, accession_no: str, form: Form4) -> None:
    """Replace the filing's event in its issuer's timeline: a reparse can find another headline
    trade, and so another token."""
    filing = session.get(Filing, accession_no)
    if filing is None:
        return
    event = timeline_event(form, filing.filed_at)
    if filing.accepted_at is not None:
        at, timed_by_date = filing.accepted_at, False
    else:
        at, timed_by_date = events.acceptance("", filing.filed_at)
    session.execute(
        sa.delete(CompanyEvent).where(
            CompanyEvent.accession_no == accession_no, CompanyEvent.source == EventSource.FORM4
        )
    )
    values = {"at": at, "timed_by_date": timed_by_date, **event.mark_values()}
    stmt = pg_insert(CompanyEvent).values(
        cik=form.issuer.cik,
        accession_no=accession_no,
        token=event.token,
        source=EventSource.FORM4,
        **values,
    )
    # A seeded row for the same filing (the dataset's) gives way to the parsed one.
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[CompanyEvent.cik, CompanyEvent.accession_no, CompanyEvent.token],
            set_={**values, "source": EventSource.FORM4},
        )
    )
