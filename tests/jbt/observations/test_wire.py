from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING

from jbt.contracts.extraction import ValidatedExtraction
from jbt.domain.actions import ActionKind
from jbt.domain.inventory import PostingRole
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState
from jbt.extraction import ExtractionContext
from jbt.observations.model import (
    ActionEffect,
    BalanceAssertion,
    BlobRevision,
    BrokerMatch,
    Component,
    CorporateAction,
    Correction,
    DateValue,
    Extraction,
    Holding,
    Leg,
    MovementInterval,
    Observation,
    ObservationSet,
    PointEvidence,
    Price,
    Record,
    Section,
    SectionRef,
    Settlement,
    SourceKey,
    StatedTime,
    StatusMapping,
    Transaction,
    UnsupportedContent,
    civil_date,
)
from jbt.observations.wire import BoundExtraction, decode_wire, encode_extraction

if TYPE_CHECKING:
    from jbt.observations.model import Payload

_DAY = civil_date(date(2026, 1, 2))
_ONE = ExactDecimal.parse("1")


def _record(name: str, payload: Payload) -> Record:
    return Record(
        section=SectionRef("section", None),
        locator=f"test:{name}",
        event="transaction",
        payload=payload,
    )


def test_every_schema_variant_is_expressible() -> None:
    leg = Leg(
        "cash",
        PostingRole.TAX_WITHHELD,
        None,
        "USD",
        _ONE,
        position_key="short",
        broker_lot_id="lot",
        price_per_unit=_ONE,
        price_commodity="USD",
        original_amount=_ONE,
        original_commodity="EUR",
        date_overrides={"settled": "2026-01-03", "posted": None},
        components=(Component("tax", "tax_withheld", _ONE, "USD", "per_unit"),),
        broker_matches=(BrokerMatch("lot", _ONE),),
    )
    records = (
        replace(
            _record(
                "movement",
                Transaction({"posted": "2026-01-02"}, {}, None, None, "done", (leg,)),
            ),
            external_id="1",
            source_key=SourceKey("ids", "1"),
            correction=Correction(SourceKey("ids", "0"), "replace"),
        ),
        _record(
            "balance",
            BalanceAssertion(
                kind="closing",
                time=_DAY,
                date="2026-01-02",
                measurement="value",
                is_complete=True,
                basis="posted",
                scope_kind="positions",
                quote_commodity="USD",
                holdings=(Holding("cash", "USD", _ONE),),
            ),
        ),
        _record("price", Price(_DAY, "2026-01-02", "Q", "USD", _ONE, None, "X")),
        _record(
            "action",
            CorporateAction(
                time=_DAY,
                action_kind=ActionKind.SPLIT,
                commodity="Q",
                effective_date="2026-01-02",
                announcement_date=None,
                record_date=None,
                payment_date=None,
                status=None,
                effects=(
                    ActionEffect(
                        key="split",
                        kind="units",
                        input_commodity="Q",
                        resulting_commodity="Q",
                        ratio_numerator=_ONE,
                        ratio_denominator=_ONE,
                        unit_increment=_ONE,
                    ),
                ),
                settlement=Settlement("ids", "1", "transaction", "cash"),
            ),
        ),
        _record(
            "note",
            Observation(
                "source_field",
                "source.due",
                DateValue("0000-02-29"),
                subject="test:movement",
            ),
        ),
    )
    ref = SectionRef("section", None)
    stated = StatedTime("20260102", _DAY)
    section = Section(
        ref=ref,
        source_class="document",
        input_kind="payslip",
        institution=None,
        stated_currency=None,
        cash_currencies=frozenset(),
        evidence=(
            MovementInterval("moves", "posted", stated, stated, "complete", ()),
            PointEvidence(
                "point", "balance_point", "settled_position", stated, "partial", ()
            ),
            ObservationSet("all", tuple(record.locator for record in records)),
        ),
        account_context=(("kind", "test"),),
        revisions=(BlobRevision("confirms", "a" * 64),),
    )
    context = ExtractionContext("feed", "b" * 64, "synthetic")
    extraction = Extraction(
        (StatusMapping("source.status", "done", "transaction", EventState.RECOGNIZED),),
        (section,),
        records,
        (UnsupportedContent(ref, "test:movement", "family", "reason"),),
    )
    wire = encode_extraction(context, extraction)
    ValidatedExtraction(wire)
    assert decode_wire(wire) == BoundExtraction(context, extraction)
    assert [record["kind"] for record in wire["records"]] == [
        "transaction",
        "assertion",
        "price",
        "corporate_action",
        "observation",
    ]
    movement = wire["records"][0]["payload"]["legs"][0]
    assert (movement["date_settled_mode"], movement["date_posted_mode"]) == (
        "value",
        "unknown",
    )
    assert (
        wire["records"][4]["payload"]["subject_source_record_id"]
        == wire["records"][0]["source_record_id"]
    )
