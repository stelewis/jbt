"""Bounded OFX bank/card observations, without financial booking."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.domain.inventory import PostingRole
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState
from jbt.extraction import CONTRACT_VERSION
from jbt.importers.ofx_document import MAX_BYTES, parse
from jbt.observations.model import (
    BalanceAssertion,
    Correction,
    Extraction,
    Holding,
    Leg,
    MovementInterval,
    PointEvidence,
    Record,
    Section,
    SectionRef,
    SourceKey,
    StatusMapping,
    Transaction,
    ledger_dates,
    source_observation,
)
from jbt.observations.wire import encode_extraction

if TYPE_CHECKING:
    from jbt.extraction import ExtractionContext
    from jbt.importers.ofx_document import OfxSection, OfxTransaction
    from jbt.observations.model import Observation

_KEY_DOMAIN = "ofx-fitid"
_POSTED = "STMTTRN"
_PENDING = "STMTTRNP"


@dataclass(frozen=True, slots=True)
class _Account:
    """One section's identity, shared by its records."""

    ref: SectionRef
    currency: str

    def field(
        self, name: str, value: str | ExactDecimal, subject: str | None
    ) -> Observation:
        commodity = self.currency if isinstance(value, ExactDecimal) else None
        return source_observation(name, value, commodity=commodity, subject=subject)

    def note(
        self,
        locator: str,
        event: str,
        name: str,
        value: str | ExactDecimal,
        *,
        subject: str | None = None,
    ) -> Record:
        return Record(
            section=self.ref,
            locator=locator,
            event=event,
            payload=self.field(name, value, subject),
        )

    def transaction(self, row: OfxTransaction) -> list[Record]:
        key = SourceKey(_KEY_DOMAIN, row.external_id) if row.external_id else None
        status = _PENDING if row.pending else _POSTED
        correction = None
        if row.correction:
            target, action = row.correction
            correction = Correction(SourceKey(_KEY_DOMAIN, target), action)
        original = row.original_currency
        leg = Leg(
            "cash",
            PostingRole.CASH,
            self.ref.account,
            self.currency,
            row.amount,
            original_commodity=original[0] if original else None,
            fx_rate=original[1] if original else None,
            fx_base_commodity=original[0] if original else None,
            fx_quote_commodity=self.currency if original else None,
        )
        times = {stated.role: stated.value.time for stated in row.dates}
        fields: list[tuple[str, str, str | ExactDecimal | None]] = [
            ("", "status", status),
            ("/TRNTYPE", "trntype", row.trntype),
            ("/MEMO", "memo", row.memo),
            *((f"/{tag}", tag.lower(), value) for tag, value in row.information),
            *((f"/{d.tag}", d.tag.lower(), d.value.raw) for d in row.dates),
        ]
        if original:
            fields += [
                ("/ORIGCURRENCY/CURSYM", "origcurrency.cursym", original[0]),
                ("/ORIGCURRENCY/CURRATE", "origcurrency.currate", original[1]),
            ]
        transaction = Transaction(
            ledger_dates(times), times, row.name, row.name, status, (leg,)
        )
        records = [
            Record(
                section=self.ref,
                locator=row.locator,
                event="transaction",
                payload=transaction,
                external_id=row.external_id,
                source_key=key,
                correction=correction,
            )
        ]
        records.extend(
            Record(
                section=self.ref,
                locator=f"{row.locator}{suffix}",
                event="transaction",
                payload=self.field(f"source.{name}", value, row.locator),
                external_id=row.external_id,
                source_key=key,
            )
            for suffix, name, value in fields
            if value is not None
        )
        return records


def _section(section: OfxSection) -> tuple[Section, list[Record]]:
    account = _Account(
        SectionRef(section.section_id, section.account_id), section.currency
    )
    records = [r for row in section.transactions for r in account.transaction(row)]
    records.extend(
        account.note(
            f"{section.locator}/BANKACCTFROM/{tag}",
            "account",
            f"source.{tag.lower()}",
            value,
        )
        for tag, value in section.account_context
        if tag in {"BANKID", "ACCTTYPE"}
    )
    parts: list[MovementInterval | PointEvidence] = []
    if section.start is not None and section.end is not None:
        posted = tuple(r.locator for r in section.transactions if not r.pending)
        parts.append(
            MovementInterval(
                "posted", "posted", section.start, section.end, "unstated", posted
            )
        )
        records.extend(
            account.note(
                f"{section.locator}/BANKTRANLIST/{tag}",
                "interval",
                f"source.{tag.lower()}",
                time.raw,
            )
            for tag, time in (("DTSTART", section.start), ("DTEND", section.end))
        )
    ledger, available = section.ledger, section.available
    parts.append(
        PointEvidence(
            "settled",
            "balance_point",
            "settled_position",
            ledger.time,
            "unstated",
            (ledger.locator,),
        )
    )
    records.append(
        Record(
            section=account.ref,
            locator=ledger.locator,
            event="ledgerbal",
            payload=BalanceAssertion(
                kind="point",
                time=ledger.time.time,
                date=ledger.time.time.date,
                measurement="units",
                is_complete=False,
                basis="ofx-ledgerbal-point",
                scope_kind="account_net",
                quote_commodity=None,
                holdings=(Holding("ledgerbal", section.currency, ledger.amount),),
            ),
        )
    )
    records.append(
        account.note(
            f"{ledger.locator}/DTASOF",
            "settled",
            "source.settled.dtasof",
            ledger.time.raw,
            subject=ledger.locator,
        )
    )
    if available is not None:
        meaning = "available_credit" if section.card else "available_funds"
        parts.append(
            PointEvidence(
                "available",
                "available_balance",
                meaning,
                available.time,
                "unstated",
                (available.locator,),
            )
        )
        records.append(
            account.note(
                available.locator, "availbal", f"source.{meaning}", available.amount
            )
        )
        records.append(
            account.note(
                f"{available.locator}/DTASOF",
                "available",
                "source.available.dtasof",
                available.time.raw,
            )
        )
    if section.pending_as_of is not None:
        pending = tuple(r.locator for r in section.transactions if r.pending)
        parts.append(
            PointEvidence(
                "pending",
                "pending_snapshot",
                "pending",
                section.pending_as_of,
                "unstated",
                pending,
            )
        )
        records.append(
            account.note(
                f"{section.locator}/BANKTRANLISTP/DTASOF",
                "pending",
                "source.pending.dtasof",
                section.pending_as_of.raw,
            )
        )
    observed = Section(
        ref=account.ref,
        source_class="rolling",
        input_kind="bank_statement",
        institution=section.institution,
        stated_currency=section.currency,
        cash_currencies=frozenset({section.currency}),
        evidence=tuple(parts),
        account_context=section.account_context,
    )
    return observed, records


class OfxImporter:
    """Installed bounded bank/card adapter."""

    contract_version = CONTRACT_VERSION
    profile = "ofx-xml-bank-card"
    profile_version = 2
    maximum_bytes = MAX_BYTES

    def extract(self, data: bytes, context: ExtractionContext) -> dict:
        """Preserve exact source evidence for every stated account."""
        sections, records = [], []
        for stated in parse(data):
            section, section_records = _section(stated)
            sections.append(section)
            records.extend(section_records)
        statuses = tuple(
            StatusMapping("source.status", token, "transaction", state)
            for token, state in (
                (_POSTED, EventState.RECOGNIZED),
                (_PENDING, EventState.PENDING),
            )
        )
        return encode_extraction(
            context, Extraction(statuses, tuple(sections), tuple(records))
        )


importer = OfxImporter()
