"""One entity's rows: sink names, lifetimes, dates and lineage."""

import json
import re
from hashlib import sha256
from typing import TYPE_CHECKING, Literal

from jbt.artifacts.beancount.policy import reject, require
from jbt.artifacts.beancount.rows import known_date, metadata, quoted, string
from jbt.artifacts.projection import capitalized_postings

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import date

    from jbt.artifacts.beancount.policy import BeancountPolicy
    from jbt.artifacts.beancount.rows import Row, Tables

type NameKind = Literal["position", "category", "commodity"]

_ACCOUNT = re.compile(
    r"(Assets|Liabilities|Equity|Income|Expenses)(:[A-Z][A-Za-z0-9-]*)+"
)
_SYMBOL = re.compile(r"[A-Z][A-Z0-9'._-]*[A-Z0-9]\Z|[A-Z]\Z")
_CATEGORY_ROOTS = {"income": "Income", "expense": "Expenses", "equity": "Equity"}


def _generated_symbol(entity_id: str, commodity_id: str) -> str:
    return "J" + sha256(quoted([entity_id, commodity_id]).encode()).hexdigest().upper()


def posting_kind(posting: Row) -> Literal["position", "category"]:
    """Return which declared name a posting refers to."""
    return "position" if posting["leg_kind"] == "position" else "category"


class Ledger:
    """The entity's projected rows and every name the sink uses."""

    def __init__(self, tables: Tables, policy: BeancountPolicy) -> None:
        """Scope rows to the entity and reject unusable names."""
        self.policy = policy
        self.tables = {
            name: tuple(row for row in rows if row["entity_id"] == policy.entity_id)
            for name, rows in tables.items()
        }
        self.positions = self.index("positions", "position_id")
        self.lots = self.index("lots", "lot_id")
        self.allocations = self.index("inventory_allocations", "allocation_id")
        self.capitalized_postings = capitalized_postings(self.rows("fee_allocations"))
        self.accounts = dict(policy.position_accounts)
        self.categories = dict(policy.category_accounts)
        self.symbols = {
            identity: policy.commodity_symbols.get(
                identity, _generated_symbol(policy.entity_id, identity)
            )
            for identity in self.index("commodities", "commodity_id")
        }
        self._validate_names()

    def rows(self, name: str) -> tuple[Row, ...]:
        """Return a table's rows; absent tables are empty."""
        return self.tables.get(name, ())

    def index(self, name: str, key: str) -> dict[str, Row]:
        """Key a table by one identity column."""
        return {string(row, key): row for row in self.rows(name)}

    def related(self, name: str, key: str, value: object) -> tuple[Row, ...]:
        """Return rows referring to one value."""
        return tuple(row for row in self.rows(name) if row[key] == value)

    def _validate_names(self) -> None:
        entity = self.policy.entity_id
        paths = [*self.accounts.values(), *self.categories.values()]
        require(
            all(_ACCOUNT.fullmatch(path) for path in paths),
            "invalid_account_path",
            entity,
        )
        require(len(set(paths)) == len(paths), "account_path_collision", entity)
        symbols = self.symbols.values()
        require(all(map(_SYMBOL.fullmatch, symbols)), "invalid_symbol", entity)
        require(len(set(symbols)) == len(symbols), "symbol_collision", entity)
        for category in self.rows("categories"):
            category_id = string(category, "category_id")
            root = _CATEGORY_ROOTS[string(category, "category_type")]
            require(
                category_id not in self.categories
                or self.categories[category_id].startswith(root + ":"),
                "category_root_mismatch",
                category_id,
            )

    def renders(self, posting: Row) -> bool:
        """Capitalized fee postings are carried within inventory cost."""
        return posting["posting_id"] not in self.capitalized_postings

    def account(self, posting: Row) -> str:
        """Return the declared account of a posting."""
        kind = posting_kind(posting)
        names = self.accounts if kind == "position" else self.categories
        identity = posting.get(f"{kind}_id")
        if kind == "category" and identity is None:
            reject("unclassified_boundary", string(posting, "posting_id"))
        if identity not in names:
            reject("unmapped_posting", string(posting, "posting_id"))
        return names[string(posting, f"{kind}_id")]

    def event_date(self, transaction: Row) -> date:
        """Return the transaction's date on the selected basis."""
        return known_date(transaction, f"date_{self.policy.date_role}")

    def posting_date(self, transaction: Row, posting: Row) -> date:
        """Resolve a posting override without substituting date roles."""
        field = f"date_{self.policy.date_role}"
        mode = posting[f"{field}_mode"]
        if mode == "value":
            return known_date(posting, field)
        if mode != "inherit":
            reject("unknown_posting_date", string(posting, "posting_id"))
        return known_date(transaction, field)

    def check_lifetime(self, kind: NameKind, identity: str, when: date) -> None:
        """Require a declared lifetime covering a directive date."""
        lifetimes = {
            "position": self.policy.position_lifetimes,
            "category": self.policy.category_lifetimes,
            "commodity": self.policy.commodity_lifetimes,
        }[kind]
        require(identity in lifetimes, "directive_lifetime_required", identity)
        lifetime = lifetimes[identity]
        require(
            lifetime.opened <= when
            and (lifetime.closed is None or when <= lifetime.closed),
            "outside_directive_lifetime",
            identity,
        )

    def evidence(
        self,
        kind: str,
        identity: str,
        indent: str = "  ",
        *,
        metadata_key: str = "evidence",
    ) -> list[str]:
        """List the evidence supporting one record."""
        references = sorted(
            f"{row['evidence_kind']}:{row['evidence_id']}"
            for row in self.rows("provenance")
            if row["record_kind"] == kind
            and json.loads(string(row, "record_id"))
            == [self.policy.entity_id, identity]
        )
        return (
            [f"{indent}jbt_{metadata_key}: {quoted(quoted(references))}"]
            if references
            else []
        )

    def action_effects(
        self, targets: Sequence[tuple[str, str]], indent: str = "    "
    ) -> list[str]:
        """List the action effects applied to any target."""
        effects = sorted(
            {
                string(row, "effect_id")
                for row in self.rows("action_applications")
                if (row["target_kind"], row["target_id"]) in targets
            }
        )
        return (
            metadata(
                {"action_effect_ids": quoted(effects)}, ("action_effect_ids",), indent
            )
            if effects
            else []
        )

    def links(
        self, identity: str, kind: str = "transaction", indent: str = "  "
    ) -> list[str]:
        """List link memberships and linked document blobs."""
        members = sorted(
            [
                string(row, "link_id"),
                string(row, "link_kind"),
                string(row, "member_role"),
            ]
            for row in self.rows("links")
            if row["member_kind"] == kind and row["member_id"] == identity
        )
        documents = {member[0] for member in members if member[1] == "document"}
        digests = sorted(
            {
                string(row, "member_id")
                for row in self.rows("links")
                if row["link_id"] in documents
                and row["member_role"] == "evidence"
                and row["member_kind"] == "blob"
            }
        )
        lines = []
        if members:
            lines += metadata(
                {"link_members": quoted(members)}, ("link_members",), indent
            )
        if digests:
            lines += metadata(
                {"document_blob_digests": quoted(digests)},
                ("document_blob_digests",),
                indent,
            )
        return lines

    def action(self, txn_id: str, event_date: date) -> list[str]:
        """Describe the corporate action a transaction records, if any."""
        actions = self.related("corporate_actions", "txn_id", txn_id)
        if not actions:
            return []
        require(
            len(actions) == 1
            and known_date(actions[0], "effective_date") == event_date,
            "action_date_mismatch",
            txn_id,
        )
        action_id = string(actions[0], "action_id")
        effects = self.related("corporate_action_effects", "action_id", action_id)
        lines = [
            *metadata(actions[0], ("action_id", "action_kind")),
            *self.evidence("corporate_actions", action_id),
        ]
        if effects:
            effect_ids = sorted(string(row, "effect_id") for row in effects)
            lines += metadata(
                {"action_effect_ids": quoted(effect_ids)}, ("action_effect_ids",)
            )
        if actions[0]["action_kind"] == "symbol_change":
            symbols = self.index("commodity_symbols", "symbol_id")
            aliases = [
                symbols[string(effect, "symbol_id")]
                for effect in effects
                if effect.get("symbol_id") is not None
            ]
            lines += metadata(
                {
                    "symbol_ids": quoted(
                        sorted(string(row, "symbol_id") for row in aliases)
                    ),
                    "symbols": quoted(sorted(string(row, "symbol") for row in aliases)),
                },
                ("symbol_ids", "symbols"),
            )
        return lines
