"""Independent retained attempt review and applicability consumer."""

import hashlib
import json
import re
import unicodedata
from itertools import product
from typing import TYPE_CHECKING, Any

from tests.integration.conformance.consumer_arithmetic import read_number
from tests.integration.conformance.decision_bodies import read_decision_body
from tests.integration.conformance.journal_reader import read_entry, read_journal
from tests.integration.conformance.reader import (
    ReaderError,
    canonical_bytes,
    read_parquet_tables,
    read_pinned_file,
)

if TYPE_CHECKING:
    from pathlib import Path

EVENT_FIELDS = {
    "accounts",
    "dates",
    "effective_date",
    "effective_role",
    "event_kind",
    "event_state",
    "source_identity",
    "legs",
}
LEG_FIELDS = {
    "accounts",
    "dates",
    "effective_date",
    "effective_role",
    "event_kind",
    "event_state",
    "source_identity",
    "parent",
    "leg",
}


def _require(valid: bool, message: str) -> None:  # noqa: FBT001
    if not valid:
        raise ReaderError(message)


def _identity_value(value: str | tuple) -> bytes:
    tag, payload = (
        (b"s", value.encode("utf-8"))
        if isinstance(value, str)
        else (b"l", b"".join(_identity_value(item) for item in value))
    )
    return tag + str(len(payload)).encode("ascii") + b":" + payload


def _identity_digest(domain: str, fields: tuple) -> str:
    payload = _identity_value(domain) + b"i1:1" + _identity_value(fields)
    return hashlib.sha256(
        b"JBT\x00l" + str(len(payload)).encode("ascii") + b":" + payload
    ).hexdigest()


def _event_id(entity: str, occurrence: dict) -> str:
    anchor = occurrence["anchor"]
    kind = anchor["kind"]
    names = {
        "acquired": ("blob_digest", "namespace", "section", "locator"),
        "authored": ("record_key",),
        "source_key": ("namespace", "section", "key_domain", "source_key"),
    }[kind]
    for name, value in (
        *((name, anchor[name]) for name in names),
        ("event_key", occurrence["event_key"]),
    ):
        _require(type(value) is str, "identity text required")
        if name == "blob_digest":
            _require(re.fullmatch(r"[0-9a-f]{64}", value) is not None, "SHA256 ID")
        else:
            _require(
                bool(value)
                and unicodedata.normalize("NFC", value) == value
                and not any(unicodedata.category(char) == "Cc" for char in value),
                "invalid NFC identifier",
            )
    if kind == "acquired":
        qualifier, separator, position = anchor["locator"].partition(":")
        _require(bool(qualifier and separator and position), "qualified source locator")
    return _identity_digest(
        "economic-identity",
        (
            ("entity", entity),
            ("kind", "event"),
            ("anchor", (kind, *(anchor[name] for name in names))),
            ("event_key", occurrence["event_key"]),
        ),
    )


def _leg_id(entity: str, parent: str, key: str) -> str:
    return _identity_digest(
        "semantic-child",
        (
            ("entity", entity),
            ("parent_kind", "event"),
            ("parent", parent),
            ("kind", "leg"),
            ("key", key),
        ),
    )


def _retained(root: Path, digest: str) -> bytes:
    payload = (root / "inputs" / digest).read_bytes()
    _require(hashlib.sha256(payload).hexdigest() == digest, "retained seal")
    return payload


def _document(payload: bytes) -> dict[str, Any]:
    value = json.loads(payload)
    _require(
        type(value) is dict
        and canonical_bytes(value, integer_strings=False) == payload,
        "canonical review document",
    )
    return value


def _review_report(root: Path, payload: bytes) -> dict:
    report = _document(payload)
    _require(
        set(report)
        == {
            "schema_version",
            "attempt_digest",
            "selection",
            "evidence_digest",
            "generation_digest",
            "checks",
            "failure",
        }
        and type(report["schema_version"]) is int
        and report["schema_version"] == 4,
        "closed review report",
    )
    digest = report.pop("evidence_digest")
    generation = report["generation_digest"]
    _require(
        (generation is not None) == (report["failure"] is None)
        and (
            generation is None
            or (
                isinstance(generation, str)
                and re.fullmatch(r"[0-9a-f]{64}", generation) is not None
                and digest is not None
            )
        ),
        "review disposition",
    )
    report["evidence"] = None
    if digest is not None:
        _require(
            isinstance(digest, str)
            and re.fullmatch(r"[0-9a-f]{64}", digest) is not None,
            "evidence digest",
        )
        payload = (root / "review-evidence" / digest).read_bytes()
        _require(hashlib.sha256(payload).hexdigest() == digest, "evidence seal")
        evidence = _document(payload)
        _require(
            set(evidence)
            == {
                "schema_version",
                "context",
                "findings",
                "determinations",
                "inventory_issues",
                "review",
            }
            and type(evidence["schema_version"]) is int
            and evidence["schema_version"] == 1
            and (evidence["context"] is None) == (generation is not None),
            "closed review evidence and disposition",
        )
        review = evidence["review"]
        _require(
            set(review) == {"tail", "receipts", "rules", "proposals"},
            "closed review evidence",
        )
        report["evidence"] = evidence
    return report


def attempt_tables(root: Path, report: dict, *names: str) -> dict[str, list[dict]]:
    """Read provisional review context or independently inspect pinned Parquet."""
    generation = report["generation_digest"]
    if generation is None:
        return {name: report["evidence"]["context"][name] for name in names}
    path = root / "generations" / generation
    descriptor = json.loads(read_pinned_file(path, "descriptor.json", generation))
    manifest = json.loads(
        read_pinned_file(path, "manifest.json", descriptor["manifest_digest"])
    )
    _require(
        [
            item["digest"]
            for item in manifest["inputs"]
            if item["role"] == "retained-input-snapshot" and item["kind"] == "inputs"
        ]
        == [report["selection"]["input_digest"]],
        "generation selection lineage",
    )
    digests = {item["path"]: item["byte_digest"] for item in descriptor["payloads"]}
    schema = json.loads(
        read_pinned_file(path, "tabular_schema.json", digests["tabular_schema.json"])
    )
    specifications = {
        spec["name"]: spec for spec in schema["tables"] if spec["name"] in names
    }
    for name in names:
        filename = f"{name}.parquet"
        read_pinned_file(path, filename, digests[filename])
    return read_parquet_tables(
        path.resolve(), {"tables": [specifications[name] for name in names]}
    )


def _occurrence(value: str) -> dict:
    raw = json.loads(value)
    _require(set(raw) == {"anchor", "event_key"}, "native occurrence closure")
    anchor = raw["anchor"]
    names = set(anchor)
    if names == {"record_key"}:
        kind = "authored"
    elif names == {"namespace", "section", "key_domain", "source_key"}:
        kind = "source_key"
    else:
        _require(
            names == {"namespace", "section", "blob_digest", "locator"},
            "native anchor closure",
        )
        kind = "acquired"
    decoded = {"kind": kind}
    for name, item in anchor.items():
        if name == "blob_digest":
            decoded[name] = item
        else:
            _require(set(item) == {"value"}, "typed anchor key")
            decoded[name] = item["value"]
    return {"anchor": decoded, "event_key": raw["event_key"]["value"]}


def _leg(value: str | dict, *, native: bool = False) -> dict:
    leg = json.loads(value) if isinstance(value, str) else value
    names = {
        "key",
        "kind",
        "role",
        "account",
        "position",
        "commodity",
        "amount",
        "dates",
        "source_leg",
        "transfer",
        "original_commodity",
        "fx_rate",
        "fx_base_commodity",
        "fx_quote_commodity",
    }
    _require(
        set(leg) == names | ({"balancing"} if native else set()),
        "economic leg closure, without rule output",
    )
    _require(leg["kind"] in {"position", "boundary"}, "leg kind")
    _require(
        leg["role"]
        in {
            "principal",
            "commission",
            "fee",
            "tax_withheld",
            "accrued_interest",
            "borrow_fee",
            "cash",
            "book_result",
            "rounding",
        },
        "leg economic role",
    )
    for name in (
        "source_leg",
        "transfer",
        "original_commodity",
        "fx_base_commodity",
        "fx_quote_commodity",
    ):
        value = leg[name]
        _require(
            value is None
            or (
                type(value) is str
                and bool(value)
                and unicodedata.normalize("NFC", value) == value
                and not any(unicodedata.category(char) == "Cc" for char in value)
            ),
            "nullable semantic leg ownership",
        )
    if native:
        _require(type(leg["balancing"]) is list, "paired balancing legs")
        balancing = [_leg(item) for item in leg["balancing"]]
        _require(
            all(item["source_leg"] == leg["key"] for item in balancing)
            and len({item["key"] for item in balancing}) == len(balancing),
            "source leg balancing ownership",
        )
    amount = leg["amount"]
    _require(set(amount) == {"coefficient", "scale"}, "amount closure")
    _require(
        read_number(amount["coefficient"], amount["scale"], None) is not None,
        "signed quantity",
    )
    if leg["fx_rate"] is not None:
        rate = leg["fx_rate"]
        _require(set(rate) == {"coefficient", "scale"}, "stated rate closure")
        _require(
            read_number(rate["coefficient"], rate["scale"], None) is not None,
            "stated exchange rate",
        )
    _require(len(leg["dates"]) == 5, "date-role closure")
    for choice in leg["dates"]:
        _require(set(choice) == {"date", "mode"}, "date mode closure")
        _require(choice["mode"] in {"value", "inherit", "unknown"}, "date mode")
        _require(
            (choice["mode"] == "value") == (choice["date"] is not None), "explicit date"
        )
    return leg


def _compound_fields(target: dict) -> dict:
    fields = target["fields"]
    _require(
        len(fields) == 1
        and fields[0]["name"] == "members"
        and fields[0]["kind"] == "string"
        and fields[0]["nullable"] is False,
        "compound profile",
    )
    members = json.loads(fields[0]["value"])
    _require(bool(members), "compound members")
    addresses = []
    for member in members:
        _require(set(member) == {"table", "key", "fields"}, "compound member shape")
        _require(
            member["table"]
            in {
                "review_sources",
                "review_statements",
                "review_events",
                "review_legs",
                "review_documents",
                "review_steps",
                "review_lot_selections",
            },
            "compound operand kind",
        )
        _fields({"entity_id": target["entity_id"], "active": True, **member})
        addresses.append([member["table"], member["key"]])
    _require(addresses == sorted(addresses), "sorted compound operands")
    _require(
        len({(table, tuple(key)) for table, key in addresses}) == len(addresses),
        "unique compound operands",
    )
    seal = hashlib.sha256(canonical_bytes(addresses, integer_strings=False)).hexdigest()
    _require(target["key"] == [seal], "compound address")
    return {"members": fields[0]["value"]}


def _document_fields(target: dict) -> dict:
    fields = target["fields"]
    _require(
        len(target["key"]) == 1
        and type(target["key"][0]) is str
        and re.fullmatch(r"[0-9a-f]{64}", target["key"][0]) is not None
        and target["active"] is True,
        "active archive blob address",
    )
    _require(
        fields
        == [
            {
                "name": "archive_only",
                "kind": "boolean",
                "nullable": False,
                "value": True,
            },
            {
                "name": "blob_digest",
                "kind": "string",
                "nullable": False,
                "value": target["key"][0],
            },
        ],
        "archive-only document profile",
    )
    return {field["name"]: field["value"] for field in fields}


def _booking_leg(leg: dict, *, cost: bool = False) -> None:
    fields = {"leg", "broker_lot", "matches", "components"}
    _require(
        set(leg) == (fields | {"position", "policy", "fee_policy"} if cost else fields),
        "booking leg profile",
    )
    _leg(leg["leg"])
    _require(
        leg["broker_lot"] is None
        or (isinstance(leg["broker_lot"], str) and bool(leg["broker_lot"])),
        "broker lot",
    )
    for match in leg["matches"]:
        _require(
            len(match) == 2
            and isinstance(match[0], str)
            and bool(match[0])
            and len(match[1]) == 2,
            "broker match shape",
        )
        units = read_number(match[1][0], match[1][1], None)
        _require(units is not None and units.coefficient > 0, "broker match units")
    for component in leg["components"]:
        _require(
            len(component) == 5
            and all(
                isinstance(component[index], str) and bool(component[index])
                for index in (0, 3)
            )
            and component[1]
            in {"principal", "commission", "fee", "tax_withheld", "accrued_interest"}
            and component[2] in {"total", "per_unit"}
            and len(component[4]) == 2
            and read_number(component[4][0], component[4][1], None) is not None,
            "stated booking component",
        )


def _booking_fields(target: dict) -> dict:
    fields = target["fields"]
    _require(
        [field["name"] for field in fields] == ["facts", "parent"]
        and all(
            set(field) == {"kind", "name", "nullable", "value"}
            and field["kind"] == "string"
            and field["nullable"] is False
            and isinstance(field["value"], str)
            for field in fields
        )
        and len(target["key"]) == 1
        and re.fullmatch(r"[0-9a-f]{64}", target["key"][0]) is not None
        and re.fullmatch(r"[0-9a-f]{64}", fields[1]["value"]) is not None,
        "booking review address",
    )
    values = {field["name"]: field["value"] for field in fields}
    facts = json.loads(values["facts"])
    if target["table"] == "review_steps":
        expected = {
            "operation",
            "state",
            "role",
            "date",
            "dates",
            "time",
            "sequence",
            "footprint",
            "positions",
            "legs",
        }
        if facts.get("operation") == "action":
            expected.add("action_terms")
        _require(
            set(facts) == expected and facts["state"] == "recognized",
            "step profile",
        )
        for leg in facts["legs"]:
            _booking_leg(leg)
    else:
        _require(
            set(facts)
            == {"step_id", "date", "cost", "custody", "automatic", "candidates"},
            "lot selection profile",
        )
        _booking_leg(facts["cost"], cost=True)
        _require(len(facts["custody"]) in {0, 2}, "custody operands")
        for leg in facts["custody"]:
            _booking_leg(leg, cost=True)
        lots = [item["lot_id"] for item in facts["candidates"]]
        _require(lots == sorted(set(lots)), "canonical candidate lot order")
    return values


def _fields(target: dict) -> dict:
    _require(
        set(target) == {"entity_id", "table", "key", "active", "fields"},
        "native target shape",
    )
    profiles = {
        "review_merge": _compound_fields,
        "review_documents": _document_fields,
        "review_steps": _booking_fields,
        "review_lot_selections": _booking_fields,
    }
    if target["table"] in profiles:
        return profiles[target["table"]](target)
    if target["table"] in {"review_sources", "review_statements"}:
        fields = target["fields"]
        _require(
            [field["name"] for field in fields] == ["facts", "membership"]
            and all(
                set(field) == {"kind", "name", "nullable", "value"}
                and field["kind"] == "string"
                and field["nullable"] is False
                for field in fields
            ),
            "native merge profile",
        )
        values = {field["name"]: json.loads(field["value"]) for field in fields}
        _require(
            len(target["key"]) == 1
            and re.fullmatch(r"[0-9a-f]{64}", target["key"][0]) is not None,
            "merge address",
        )
        facts, membership = values["facts"], values["membership"]
        if target["table"] == "review_sources":
            _require(
                set(facts)
                == {
                    "source_record",
                    "source_anchor",
                    "source_identity",
                    "state",
                    "effective_date",
                    "effective_role",
                    "dates",
                    "legs",
                }
                and set(membership) == {"canonical", "identity", "disposition"},
                "source reviewed-fact closure",
            )
            _require(facts["source_record"] == target["key"][0], "source guard address")
            canonical = _occurrence(
                canonical_bytes(membership["canonical"], integer_strings=False).decode()
            )
            _require(
                _event_id(target["entity_id"], canonical) == membership["identity"],
                "canonical membership identity",
            )
            anchor = _occurrence(
                canonical_bytes(
                    {
                        "anchor": facts["source_anchor"],
                        "event_key": facts["source_identity"]["event_key"],
                    },
                    integer_strings=False,
                ).decode()
            )["anchor"]
            source = _identity_digest(
                "source-record",
                tuple(
                    (name, anchor[name])
                    for name in ("blob_digest", "namespace", "section", "locator")
                ),
            )
            _require(source == facts["source_record"], "source occurrence anchor")
            _require(
                facts["state"] in {"pending", "recognized", "cancelled", "retracted"}
                and facts["effective_role"] in {"posted", "authorized", "initiated"}
                and membership["disposition"] in {"live", "eclipsed", "replaced"}
                and len(facts["dates"]) == 5,
                "source participation and date roles",
            )
            for leg in facts["legs"]:
                _leg(leg)
        else:
            _require(
                set(facts)
                == {"statement", "scope", "section", "blob_digest", "account", "parts"}
                and facts["statement"] == target["key"][0],
                "statement reviewed-fact closure",
            )
            for part in facts["parts"]:
                _require(
                    set(part)
                    == {
                        "key",
                        "fact_kind",
                        "basis",
                        "date_role",
                        "period",
                        "complete",
                        "point",
                        "source_records",
                        "movements",
                        "balances",
                    }
                    and part["fact_kind"] in {"movement", "balance"}
                    and type(part["complete"]) is bool,
                    "statement part closure",
                )
                for balance in part["balances"]:
                    _require(
                        set(balance)
                        == {
                            "source_record",
                            "key",
                            "account",
                            "position",
                            "commodity",
                            "amount",
                        }
                        and balance["source_record"] in part["source_records"]
                        and balance["account"] == facts["account"],
                        "statement balance evidence",
                    )
                    _require(
                        set(balance["amount"]) == {"coefficient", "scale"},
                        "canonical balance quantity",
                    )
            for replacement in membership:
                _require(
                    set(replacement)
                    == {
                        "replaced",
                        "replacement",
                        "account",
                        "fact_kind",
                        "basis",
                        "date_role",
                        "period",
                    },
                    "scoped statement disposition",
                )
        return values
    return _event_or_leg_fields(target)


def _event_or_leg_fields(target: dict) -> dict:
    _require(target["table"] in {"review_events", "review_legs"}, "native table")
    fields = target["fields"]
    result = {field["name"]: field["value"] for field in fields}
    expected = EVENT_FIELDS if target["table"] == "review_events" else LEG_FIELDS
    if (
        target["table"] == "review_events"
        and result.get("event_kind") == "corporate_action"
    ):
        expected = expected | {"action_terms"}
    _require(
        [field["name"] for field in fields] == sorted(expected),
        "contract-owned profile",
    )
    for field in fields:
        _require(set(field) == {"kind", "name", "nullable", "value"}, "typed profile")
        _require(
            field["kind"]
            == ("list" if field["name"] in {"accounts", "tags"} else "string"),
            "profile schema",
        )
        _require(
            field["nullable"] == (field["name"] in {"payee", "narration"}),
            "profile nullability",
        )
    _require(
        result["effective_role"]
        in {
            "authorized",
            "traded",
            "posted",
            "settled",
            "value",
            "initiated",
            "occurred",
        },
        "event effective role",
    )
    _require(len(json.loads(result["dates"])) == 5, "event date-role closure")
    event = _event_id(target["entity_id"], _occurrence(result["source_identity"]))
    if target["table"] == "review_events":
        _require(target["key"] == [event], "economic event identity")
        legs = [_leg(value) for value in json.loads(result["legs"])]
        _require(
            result["accounts"]
            == sorted({leg["account"] for leg in legs if leg["account"] is not None}),
            "reviewed account closure",
        )
    else:
        _require(result["parent"] == event, "leg parent closure")
        leg = _leg(result["leg"], native=True)
        _require(
            target["key"] == [_leg_id(target["entity_id"], event, leg["key"])],
            "stable semantic leg identity",
        )
    return result


def _projection(target: dict) -> str:
    _fields(target)
    fields = target["fields"]
    digest = hashlib.sha256(
        canonical_bytes(
            {
                "schema_version": 1,
                "columns": [
                    {key: field[key] for key in ("name", "kind", "nullable")}
                    for field in fields
                ],
            }
        )
    )
    digest.update(canonical_bytes([field["value"] for field in fields]))
    return digest.hexdigest()


def _address(target: dict) -> tuple:
    return target["entity_id"], target["table"], tuple(target["key"])


def _candidates(expected: dict, inventory: dict[tuple, list[dict]]) -> list[dict]:
    if expected["table"] != "review_merge":
        return inventory.get(_address(expected), [])
    members = json.loads(expected["fields"][0]["value"])
    groups = []
    for member in members:
        candidates = inventory.get(
            (expected["entity_id"], member["table"], tuple(member["key"])), []
        )
        if not candidates:
            return []
        groups.append(candidates)
    return [
        {
            **expected,
            "active": all(target["active"] for target in selected),
            "fields": [
                {
                    "kind": "string",
                    "name": "members",
                    "nullable": False,
                    "value": canonical_bytes(
                        [
                            {key: target[key] for key in ("table", "key", "fields")}
                            for target in selected
                        ],
                        integer_strings=False,
                    )
                    .decode()
                    .strip(),
                }
            ],
        }
        for selected in product(*groups)
    ]


def _body_operands(body: dict, target: dict) -> None:
    if body["kind"] in {"assign", "split"}:
        reference = body["target" if body["kind"] == "assign" else "parent"]
        table, name = (
            ("review_events", "event_id")
            if "event_id" in reference
            else ("review_legs", "leg_id")
        )
        _require(
            target["table"] == table and target["key"] == [reference[name]],
            "sealed body target binding",
        )
        return
    _require(target["table"] == "review_merge", "structural target")
    if body["kind"] == "identity":
        expected = [["review_sources", [value]] for value in body["members"]]
    elif body["kind"] == "statement_revision":
        expected = [
            ["review_statements", [value]]
            for value in (*body["replaced"], *body["replacement"])
        ]
    elif body["kind"] == "transfer":
        expected = [
            ["review_legs", [value]] for value in (*body["outgoing"], *body["incoming"])
        ]
    elif body["kind"] == "order":
        expected = [["review_steps", [body[field]]] for field in ("before", "after")]
    elif body["kind"] == "lot_selection":
        expected = [["review_lot_selections", [body["target"]]]]
    elif body["link_kind"] == "document":
        reference = body["target"]
        table, name = (
            ("review_events", "event_id")
            if "event_id" in reference
            else ("review_legs", "leg_id")
        )
        expected = [
            [table, [reference[name]]],
            *[["review_documents", [value]] for value in body["documents"]],
        ]
    else:
        expected = [
            ["review_events", [body[name]["event_id"]]] for name in ("attempt", "fee")
        ]
    operands = [
        [member["table"], member["key"]]
        for member in json.loads(target["fields"][0]["value"])
    ]
    _require(
        operands == sorted(expected),
        "sealed body operand binding",
    )


def review_boundary(review: dict, key: str | None) -> list[dict]:
    inventory: dict[tuple, list[dict]] = {}
    for target in review["tail"]:
        _fields(target)
        inventory.setdefault(_address(target), []).append(target)
    result = list(review["tail"])
    found = key is None
    keys = set()
    for receipt in reversed(review["receipts"]):
        _require(receipt["decision_key"] not in keys, "unique decision boundary")
        keys.add(receipt["decision_key"])
        addresses = set()
        for change in receipt["restore"]:
            _require(
                set(change) == {"entity_id", "table", "key", "candidates"},
                "closed reverse boundary change",
            )
            address = _address(change)
            restored = change["candidates"]
            for target in restored:
                _fields(target)
            _require(
                address not in addresses
                and all(_address(target) == address for target in restored)
                and restored != inventory.get(address, []),
                "unique target-specific boundary change",
            )
            addresses.add(address)
            if restored:
                inventory[address] = restored
            else:
                inventory.pop(address, None)
        _require(
            receipt["candidates"] == _candidates(receipt["expected"], inventory),
            "receipt matches reconstructed pre-entry boundary",
        )
        if receipt["decision_key"] == key:
            found = True
            result = [target for group in inventory.values() for target in group]
    _require(found, "original decision boundary")
    return result


def validate_receipt(receipt: dict) -> str:
    """Recompute the closed outcome from the retained pre-entry candidates."""
    expected = receipt["expected"]
    seal = _projection(expected)
    _require(seal == receipt["expected_digest"], "reviewed projection seal")
    candidates = receipt["candidates"]
    for candidate in candidates:
        _fields(candidate)
    matching = [
        candidate
        for candidate in candidates
        if _address(candidate) == _address(expected)
    ]
    _require(matching == candidates, "target-scoped pre-entry candidates")
    observed = None
    if not matching:
        outcome = "missing"
    elif len(matching) > 1:
        outcome = "ambiguous"
    else:
        observed = _projection(matching[0])
        outcome = (
            "inactive"
            if not matching[0]["active"]
            else "applied"
            if seal == observed
            else "changed"
        )
    _require(
        receipt["outcome"] == outcome and receipt["observed_digest"] == observed,
        "pre-entry guard receipt",
    )
    return outcome


def _body_chain(entries: list[bytes], bodies: dict[str, bytes]) -> None:
    variants: dict[tuple[str, str], tuple[str, str | None]] = {}
    for payload in entries:
        entry = read_entry(payload)
        if entry.payload_digest is None:
            continue
        wire = bodies[entry.payload_digest]
        body = read_decision_body(wire)
        document = _document(wire)
        _require(
            body.entity_id == entry.entity_id
            and body.kind == entry.kind
            and document["review"]["attempt_digest"] == entry.reviewed_attempt_digest,
            "decision header body binding",
        )
        variant = (body.kind, document.get("link_kind"))
        key = (entry.entity_id, entry.declaration_key)
        _require(
            key not in variants or variants[key] == variant,
            "same sealed body variant",
        )
        variants[key] = variant


def _order_edges(tables: dict, orders: list[tuple[dict, dict, dict]]) -> None:
    declarations = {
        row["document_locator"]: row
        for row in tables["declarations"]
        if row["declaration_kind"] == "order"
    }
    expected = {}
    for header, body, receipt in orders:
        row = declarations[f"journal:{header['sequence']}"]
        _require(json.loads(row["payload_json"]) == header, "order header binding")
        if receipt["outcome"] == "applied":
            expected[row["declaration_id"]] = (body["before"], body["after"])
    seen = set()
    for edge in tables["book_step_dependencies"]:
        if edge["constraint_kind"] != "decision":
            continue
        revision = edge["declaration_id"]
        _require(
            revision not in seen
            and expected.get(revision)
            == (edge["before_step_id"], edge["after_step_id"]),
            "order edge differs from reviewed endpoints",
        )
        seen.add(revision)
    _require(seen == expected.keys(), "missing applied order edge")


def read_attempt(root: Path, attempt: str) -> dict:
    """Read only selected immutable evidence, never later live journal state."""
    invocation = _document(_retained(root, attempt))
    _require(
        set(invocation) == {"schema_version", "input_digest", "nonce"}
        and invocation["schema_version"] == 2,
        "attempt witness",
    )
    selected = _document(_retained(root, invocation["input_digest"]))
    reference = _document((root / "attempts" / f"{attempt}.report").read_bytes())
    report = _review_report(root, _retained(root, reference["report_digest"]))
    _require(report["attempt_digest"] == attempt, "attempt lineage")
    _require(
        report["selection"]["input_digest"] == invocation["input_digest"],
        "input selection lineage",
    )
    if report["evidence"] is None:
        _require(report["failure"] is not None, "located failed attempt")
        return report
    journal = selected["journal"]
    _require(
        type(selected["schema_version"]) is int
        and selected["schema_version"] == 4
        and set(journal) == {"head", "headers", "bases", "uncommitted"},
        "captured input selection schema",
    )
    head = canonical_bytes(journal["head"], integer_strings=False)
    _require(
        canonical_bytes(report["selection"]["journal_head"], integer_strings=False)
        == head
        and report["selection"]["uncommitted_sequences"] == journal["uncommitted"],
        "report journal selection differs from captured inputs",
    )
    entries = [_retained(root, digest) for digest in journal["headers"]]
    bodies = {
        entry.payload_digest: _retained(root, entry.payload_digest)
        for payload in entries
        if (entry := read_entry(payload)).payload_digest is not None
    }
    history = read_journal(entries, head, bodies=bodies)
    _body_chain(entries, bodies)
    decoded_bodies = {digest: _document(payload) for digest, payload in bodies.items()}
    targets = {}
    for body in decoded_bodies.values():
        digest = body["review"]["basis_digest"]
        if digest not in targets:
            basis = _document(_retained(root, digest))
            _require(
                set(basis) == {"schema_version", "target"}
                and type(basis["schema_version"]) is int
                and basis["schema_version"] == 2,
                "sealed basis schema",
            )
            _fields(basis["target"])
            targets[digest] = basis["target"]
        target = targets[digest]
        _require(
            target["active"] and target["entity_id"] == body["entity_id"],
            "sealed basis target",
        )
        _body_operands(body, target)
    _require(journal["bases"] == sorted(targets), "captured basis inventory")
    receipts = report["evidence"]["review"]["receipts"]
    review_boundary(report["evidence"]["review"], None)
    ordered = [
        active
        for stage in (
            {"identity", "statement_revision"},
            {"assign", "split"},
            {"transfer", "link"},
            {"order", "lot_selection"},
        )
        for active in history.active
        if active.entry.kind in stage
    ]
    _require(
        [item["entry_digest"] for item in receipts]
        == [active.entry.digest for active in ordered],
        "first-record logical order",
    )
    orders = []
    for receipt, active in zip(receipts, ordered, strict=True):
        entry = active.entry
        assert entry.payload_digest is not None
        body = decoded_bodies[entry.payload_digest]
        _require(
            targets[body["review"]["basis_digest"]] == receipt["expected"],
            "receipt matches sealed basis",
        )
        _require(
            receipt["decision_key"] == entry.declaration_key,
            "receipt decision key binding",
        )
        validate_receipt(receipt)
        if body["kind"] == "order":
            orders.append((_document(entries[entry.sequence - 1]), body, receipt))
    if report["generation_digest"] is not None and orders:
        _order_edges(
            attempt_tables(root, report, "declarations", "book_step_dependencies"),
            orders,
        )
    return report
