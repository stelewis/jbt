"""Closed link participant roles and transaction link references."""

from collections import Counter
from typing import NamedTuple

from jbt.contracts.tables.snapshot import Snapshot, in_table


class _Role(NamedTuple):
    kinds: frozenset[str]
    minimum: int
    maximum: int | None


_TRANSACTION = frozenset({"transaction"})
_POSTING = frozenset({"posting"})
_ROLES = {
    "transfer": {
        "outgoing": _Role(_POSTING, 1, None),
        "incoming": _Role(_POSTING, 1, None),
    },
    "action_settlement": {
        "action": _Role(_TRANSACTION, 1, 1),
        "cash": _Role(_POSTING, 1, 1),
    },
    "document": {
        "subject": _Role(_TRANSACTION | _POSTING, 1, None),
        "evidence": _Role(frozenset({"blob"}), 1, None),
    },
    "lifecycle": {
        "predecessor": _Role(_TRANSACTION, 1, None),
        "successor": _Role(_TRANSACTION, 0, None),
        "cash": _Role(_POSTING, 0, None),
        "fee": _Role(_POSTING, 0, None),
    },
}
_MEMBER_TABLES = {"transaction": "transactions", "posting": "postings"}

_link_rule = in_table("links")
_event_rule = in_table("transactions")


def validate_link_members(kind: str, members: list[dict]) -> None:
    """Enforce exact participant roles and cardinalities without booking."""
    _link_rule(kind in _ROLES, "link_kind")
    roles = _ROLES[kind]
    counts = Counter()
    distinct = set()
    for member in members:
        role = member["role"]
        allowed = role in roles and member["kind"] in roles[role].kinds
        _link_rule(allowed, "link_member_role")
        counts[role] += 1
        identity = (member["kind"], member["id"])
        if kind in {"transfer", "document"}:
            _link_rule(identity not in distinct, "link_distinct_members")
        distinct.add(identity)
    for name, role in roles.items():
        _link_rule(
            counts[name] >= role.minimum
            and (role.maximum is None or counts[name] <= role.maximum),
            "link_cardinality",
        )
    if kind == "lifecycle":
        effect = any(counts[role] for role in ("successor", "cash", "fee"))
        _link_rule(effect, "lifecycle_effect")


def validate_links(snapshot: Snapshot) -> None:
    """Require every link to join existing members in coherent roles."""
    for row in snapshot.tables["links"]:
        if row["member_kind"] != "blob":
            members = snapshot.indexes[_MEMBER_TABLES[row["member_kind"]]]
            found = (row["entity_id"], row["member_id"]) in members
            _link_rule(found, "link_member_reference")
    groups = snapshot.grouped("links", "link_id")
    for rows in groups.values():
        kind, origin = rows[0]["link_kind"], rows[0]["origin"]
        if kind == "transfer":
            _link_rule(origin == "correction", "transfer_link_origin")
        _link_rule(
            all((r["link_kind"], r["origin"]) == (kind, origin) for r in rows),
            "link_shared_fields",
        )
        validate_link_members(
            kind,
            [
                {
                    "role": r["member_role"],
                    "kind": r["member_kind"],
                    "id": r["member_id"],
                }
                for r in rows
            ],
        )
    for row in snapshot.tables["transactions"]:
        for link in row["links"]:
            _event_rule((row["entity_id"], link) in groups, "transaction_link")
