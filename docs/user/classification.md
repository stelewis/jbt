# Classify account activity

Add `categories` and `rules` to `policy.json` alongside `accounts`, then run `jbt build --root "$ROOT" --as-of 2026-01-31` with your reporting date. Both arrays are optional. A rule classifies the balancing side of a transaction: a checking debit of -5.00 has a boundary amount of +5.00. The account posting and the original evidence do not change.

For example, these policy fields send a matching debit to `groceries` and tag the transaction:

```json
{
  "categories": [
    {"id": "spending", "name": "Spending", "type": "expense"},
    {"id": "groceries", "name": "Groceries", "type": "expense", "parent": "spending"}
  ],
  "rules": [
    {
      "id": "market-debit",
      "matches": [
        {"field": "transactions.payee", "operator": "contains", "value": "Market"},
        {"field": "postings.amount", "operator": "equals", "value": "5.00"}
      ],
      "set": {"postings.category_id": "groceries", "transactions.tags": ["food"]}
    }
  ]
}
```

Give each category a stable `id`, a display `name`, and a `type` of `expense`, `income`, or `equity`. An optional `parent` names another category of the same type. `opening-equity` and `book-result` are reserved for generated entries.

Rules run in array order. Each has a unique `id`; optional `valid_from` (inclusive) and `valid_to` (exclusive) limit its effective dates. All `matches` must hold on the original transaction and boundary posting. Use `equals` for exact values, `in` for membership, and `contains` for literal, case-sensitive text. Use decimal strings for `postings.amount` and the stable account ID, not its name, for `postings.account_id`.

A fill's charges balance in their own postings, so `postings.posting_role` selects them across every importer. This rule files every commission, whatever its amount; `fee` and `tax_withheld` work the same way:

```json
{"id": "commissions", "matches": [{"field": "postings.posting_role", "operator": "equals", "value": "commission"}], "set": {"postings.category_id": "commission"}}
```

The first matching assignment to a scalar field wins; tags from all matching rules accumulate. See the [rule reference](../developer/rules.md) for transaction and posting fields, assignment types, and review evidence. Working rules can also match [IBKR's reported cash type](./ibkr-flex.md#cash-activity-and-classification).

After publication, `postings.category_id` identifies the category, and `summary.json` reports recognized boundary amounts by month, category, and commodity in `category_flows`. Unmatched activity stays uncategorized rather than receiving a default expense category. Editing policy changes subsequent builds, not a retained generation.
