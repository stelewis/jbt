# Build a Reconciled Financial Record

Start with downloaded evidence, choose where each account's history begins, and build through an explicit reporting date. Every build produces tabular data and a summary. You can also [request a Beancount ledger](#publish-a-beancount-ledger); reconciliation does not depend on rendering.

Use a local filesystem on macOS or Linux and Python 3.14 or later. Install the selected release with `uv tool install 'jbt==<release>'`. Provisioning can fetch packages; `jbt` processes files locally. Use new private roots and the linked synthetic downloads, not real financial records.

## Intake checking and card evidence

Save [prior.ofx](../../examples/checking-card/prior.ofx) and [main.ofx](../../examples/checking-card/main.ofx) in a local directory and run from there:

```bash
ROOT="$PWD/checking-card-record"
jbt init --root "$ROOT"
jbt account --root "$ROOT" add Checking --kind checking --currency USD
jbt account --root "$ROOT" add Card --kind card --currency USD
jbt intake --root "$ROOT" main.ofx --reference January --acquired-at 2026-02-02T00:00:00Z --source-scope bank-feed --importer ofx
```

Save the returned account IDs as shell variables `CHECKING` and `CARD`. For an OFX savings statement, create its destination with `--kind savings` instead of `--kind checking`. Account IDs stay the same if you rename an account with `jbt account --root "$ROOT" rename OLD NEW`. `init` does not overwrite an existing record; use an empty private directory or a new path, not a symlink.

The intake preview displays section numbers, masked account numbers, movements, pending counts and balance points. Confirm section 1 is checking and section 2 is the card before accepting:

```bash
FINGERPRINT="<fingerprint from the January preview>"
jbt accept --root "$ROOT" January --fingerprint "$FINGERPRINT" --bind 1 Checking --bind 2 Card
jbt intake --root "$ROOT" prior.ofx --reference Prior --acquired-at 2026-02-02T00:00:00Z --source-scope bank-feed --importer ofx --accept-known
```

Every section needs a named destination or `--exclude SECTION`. `--accept-known` only works when all sections already have confirmed bindings. If a replacement card has a new identifier, inspect and confirm its destination explicitly. Use a consistent scope for downloads from the same feed: transaction IDs compare only within one scope, so overlapping activity for one account from two scopes blocks publication until you [resolve the overlap](#resolve-overlapping-downloads). Account linking does not imply continuity of transaction IDs across different provider account identifiers.

Intake retains the original without moving it. Rerun the same request to retry an interrupted acquisition; a reference cannot be reused with changed bytes or acquisition metadata. After a stale preview or a parse failure, use `jbt inspect --root "$ROOT" January` against the retained receipt. To retain an opening confirmation or another supporting document without parsing it, use `--archive-only` instead of `--importer` and omit `--source-scope`. Archive-only receipts never supply imported movements.

## Choose openings and build

The January download has closing points but not independent openings. Adopt at January 1 using the preceding download's January 1 midnight ledger points. Do not infer openings by subtracting January's movements. In the following commands, `CHECKING` and `CARD` must hold the IDs from `account add`. The locators are the two values printed in the prior and January previews for these synthetic files.

```bash
CHECKING_POINT='ofx:OFX/BANKMSGSRSV1/STMTTRNRS[1]/STMTRS/LEDGERBAL'
CARD_POINT='ofx:OFX/CREDITCARDMSGSRSV1/CCSTMTTRNRS[1]/CCSTMTRS/LEDGERBAL'
cat > "$ROOT/policy.json" <<EOF
{
  "schema_version": 1,
  "accounts": [
    {"account": "$CHECKING", "civil_zone": "Etc/UTC", "basis": "posted"},
    {"account": "$CARD", "civil_zone": "Etc/UTC", "basis": "posted"}
  ]
}
EOF
cat > "$ROOT/facts.json" <<EOF
{
  "schema_version": 1,
  "facts": [
    {"kind": "adoption", "account": "$CHECKING", "start": "2026-01-01", "opening": [
      {"receipt": "Prior", "section": 1, "locator": "$CHECKING_POINT", "observation": "ledgerbal"}
    ]},
    {"kind": "adoption", "account": "$CARD", "start": "2026-01-01", "opening": [
      {"receipt": "Prior", "section": 2, "locator": "$CARD_POINT", "observation": "ledgerbal"}
    ]}
  ],
  "comparisons": [
    {"id": "checking-source", "kind": "source", "required": true, "account": "$CHECKING", "instrument": null,
     "start": "2026-01-01", "end": "2026-02-01",
     "opening": {"receipt": "Prior", "section": 1, "locator": "$CHECKING_POINT"},
     "closing": {"receipt": "January", "section": 1, "locator": "$CHECKING_POINT"},
     "movements": [{"receipt": "January", "section": 1, "part_key": "posted"}]},
    {"id": "checking-model", "kind": "model", "required": true, "account": "$CHECKING", "instrument": null,
     "start": "2026-01-01", "end": "2026-02-01",
     "opening": {"receipt": "Prior", "section": 1, "locator": "$CHECKING_POINT"},
     "closing": {"receipt": "January", "section": 1, "locator": "$CHECKING_POINT"},
     "movements": [{"receipt": "January", "section": 1, "part_key": "posted"}]},
    {"id": "card-source", "kind": "source", "required": true, "account": "$CARD", "instrument": null,
     "start": "2026-01-01", "end": "2026-02-01",
     "opening": {"receipt": "Prior", "section": 2, "locator": "$CARD_POINT"},
     "closing": {"receipt": "January", "section": 2, "locator": "$CARD_POINT"},
     "movements": [{"receipt": "January", "section": 2, "part_key": "posted"}]},
    {"id": "card-model", "kind": "model", "required": true, "account": "$CARD", "instrument": null,
     "start": "2026-01-01", "end": "2026-02-01",
     "opening": {"receipt": "Prior", "section": 2, "locator": "$CARD_POINT"},
     "closing": {"receipt": "January", "section": 2, "locator": "$CARD_POINT"},
     "movements": [{"receipt": "January", "section": 2, "part_key": "posted"}]}
  ]
}
EOF
jbt build --root "$ROOT" --as-of 2026-01-31
```

All four comparisons must pass before publication. Checking closes at `100 + 20 - 12 = 108` USD; the card closes at `0 + 15 - 9 = 6` USD. The separate pending card debit is visible but contributes neither to balances nor to the comparisons. A comparison covers a half-open date interval; the build horizon above includes January 31. Reconciliation checks arithmetic against selected evidence; it does not certify complete coverage. Rolling OFX search windows cannot fill a due statement gap. See the [OFX profile](../developer/ofx-profile.md) for wire and time limitations.

For later downloads, preview and accept each selection, then add any comparison you want to require. Unchanged scoped transaction IDs book once. See the [working input contract](../design/authoring-workflows.md#working-inputs-and-sealed-builds) for document ownership and [opening evidence](../design/authoring-workflows.md#openings-and-cost) for the archive-backed alternative.

## Adopt a brokerage

For activity CSVs, see the [Fidelity](./fidelity-history.md) and [Vanguard](./vanguard-history.md) profiles. The walkthrough below uses Flex reports that include both activity and balances.

Use a separate fresh root for [the opening download](../../examples/brokerage/flex-opening.xml) and [January activity](../../examples/brokerage/flex-activity.xml), or follow the [Flex export profile](./ibkr-flex.md) to prepare your own XML.

```bash
ROOT="$PWD/brokerage-record"
jbt init --root "$ROOT"
jbt account --root "$ROOT" add Brokerage --kind brokerage --currency USD
jbt instrument --root "$ROOT" add "Example equity"
jbt intake --root "$ROOT" flex-opening.xml --reference "Prior close" --acquired-at 2026-02-02T00:00:00Z --source-scope broker-feed --importer ibkr-flex
jbt instrument --root "$ROOT" bind "Example equity" --source-scope broker-feed --token conid:70001
FINGERPRINT="<fingerprint from the Prior close preview>"
jbt accept --root "$ROOT" "Prior close" --fingerprint "$FINGERPRINT" --bind 1 Brokerage
jbt intake --root "$ROOT" flex-activity.xml --reference Activity --acquired-at 2026-02-02T00:00:00Z --source-scope broker-feed --importer ibkr-flex --accept-known
```

Use the returned account and instrument IDs in `policy.json`. The account uses `civil_zone: "Etc/UTC"` for this example and `basis: "trade-date"`. Set `holdings` to `[{"instrument": "<instrument ID>", "measurement": "quantity"}]` to record units without cost tracking.

In `facts.json`, adopt `2026-01-05` using two opening entries from `Prior close`, both with section `1` and locator `flex:balance/closing`: observation `USD` opens 100 USD of cash; `conid:70001` opens two shares. Add a required `source` and `model` comparison for each of cash and shares using the same structure as the checking example, with distinct comparison IDs:

| Target | `instrument` | Opening point | Closing point |
| --- | --- | --- | --- |
| USD cash | `null` | `Activity`, `flex:balance/opening-cash` | `Activity`, `flex:balance/closing` |
| Shares | The returned instrument ID | `Prior close`, `flex:balance/closing` | `Activity`, `flex:balance/closing` |

Use section `1` for the points, `start: "2026-01-05"`, `end: "2026-01-13"` and `movements: [{"receipt": "Activity", "section": 1, "part_key": "activity"}]`. Build with `jbt build --root "$ROOT" --as-of 2026-01-31`. The report closes with 114 USD and two shares on the trade-date basis.

For individual cost, replace the quantity holding policy with `"measurement": "cost"`, `"method": "FIFO"`, `"acquisition_fees": "capitalized"` and `"rounding": {"scale": 8, "mode": "half_even"}` alongside the instrument ID. Retain the prior fill confirmation as archive-only and add the [separate opening-lot fact](../design/authoring-workflows.md#openings-and-cost) with that receipt reference. The invented fill is two shares acquired October 6, 2025, for USD 20 principal plus USD 2 commission. The prior closing quantity does not prove that cost. Without the lot, the opening units still exist, but a cost-tracked sale consuming unknown basis cannot publish.

## Publish a Beancount ledger

Add a `beancount` object to `policy.json` to require `ledger.beancount` in the same generation. The ledger needs a category on every balancing posting. The adopted brokerage with its individual-cost holding has one unclassified leg, the sale's USD 1 commission; this example rule selects commissions by their [posting role](./classification.md). Add these three fields to `policy.json` alongside `accounts`:

```json
{
  "categories": [{"id": "commission", "name": "Commission", "type": "expense"}],
  "rules": [
    {
      "id": "sale-commission",
      "matches": [{"field": "postings.posting_role", "operator": "equals", "value": "commission"}],
      "set": {"postings.category_id": "commission"}
    }
  ],
  "beancount": {
    "start": "2026-01-01",
    "date_role": "traded",
    "positions": [
      {"account": "<account ID>", "commodity": "USD", "path": "Assets:Broker:Cash"},
      {"account": "<account ID>", "commodity": "<instrument ID>", "path": "Assets:Broker:Shares"}
    ],
    "categories": {"opening-equity": "Equity:Opening", "book-result": "Income:Book-Result", "commission": "Expenses:Broker:Commission"}
  }
}
```

`start` opens directives in the projection; it is not the date the real account opened or a filter for earlier transactions. Choose a single `posted` or `traded` date role supported by every rendered transaction. Give each used position and category its own ledger path; mapping a category the record does not use blocks rendering. Currency codes render as stated; an instrument with only provider-scoped aliases renders under a stable, entity-qualified symbol instead of borrowing a ticker.

The ledger uses booked allocations, not Beancount's choice of lots. The opening lot's USD 20 principal and capitalized USD 2 commission carry a unit cost of USD 11. Reported balances used as adoption evidence stay in the tables; the adoption transaction establishes the ledger's opening balance. The build validates the ledger before publishing. Unclassified boundaries, pooled costs, nonterminating unit costs and assertions without a representable ledger date can block rendering. The previous generation remains current; omit `beancount` to publish only the tables and summary.

## Review and correct a record

Use the `attempt_digest` returned by a successful build or the `attempt=<digest>` in a blocked build's diagnostic. Review reads that attempt, not the current working inputs:

```bash
jbt review --root "$ROOT" --attempt "<attempt digest>"
jbt show "<record ID>" --root "$ROOT" --attempt "<attempt digest>"
jbt correct --root "$ROOT" --attempt "<attempt digest>" --target "<transaction ID>" --key purchase-note --set 'transactions.narration=Reviewed purchase' --reason "Checked the original download"
```

Rebuild with the desired `--as-of` and use the fresh attempt for another decision. The journal seals the reviewed facts and rejects stale attempts or changed guards rather than silently applying a decision to different evidence. Use `jbt decide --help` for structural decision operands and the [decision contract](../design/decision-bodies.md) for their meaning. A failed required comparison or unsupported selected revision leaves the last published generation current.

### Resolve overlapping downloads

A build blocked on repeated evidence names one transaction, for example `unresolved_overlap: <transaction ID>`. `jbt review` for that attempt adds `identity_candidates`: every record awaiting an identity decision and any record from another download with the same account and amounts within three days, likely matches adjacent:

```json
{"account": "Broker", "amounts": [{"amount": "3", "commodity": "Example equity"}, {"amount": "-45", "commodity": "USD"}], "date": "2026-01-05", "finding": "unresolved_overlap", "locator": "flex:Trades/1", "receipts": ["Activity"], "source_key": "9201", "source_record_id": "<source record ID>", "txn_id": "<transaction ID>"}
```

`receipts` and `locator` identify the retained evidence, and `source_key` is the provider's transaction ID, if any. `finding` is null for a record that only resembles a blocked one, such as the keyed record a keyless row repeats. When two rows are one transaction, assert it with their transaction IDs; prefixes of at least 12 characters work:

```bash
jbt decide --root "$ROOT" --attempt "<attempt digest>" --key same-buy --reason "One fill in both downloads" identity --mode key_family --canonical "<transaction ID>" --member "<other transaction ID>"
```

A transaction ID selects every source record claiming that transaction; a `source_record_id` selects one occurrence. `key_family` also matches later downloads by provider ID and needs a canonical record with a `source_key`; use `--mode occurrence` for rows without one, or to move only the named rows. Each decision needs a fresh attempt, so rebuild and repeat for the next pair until the build publishes.

## Verify from retained inputs

`build` returns the immutable generation path, descriptor digest and review details. To see how recognized position quantities changed, pass `--comparison-baseline <prior-descriptor-digest>` on a later build. Both builds need a summary for the same entity and matching account and commodity for shared positions. In `summary.json`, `changes` gives the before, after and signed difference; an absent position has a null amount and counts as zero in the difference. A holding on an adopted account with no opening has `opening_known: false`, and its amounts and difference are null rather than assumed. Without the option, before and difference are null.

Comparison needs only the prior `descriptor.json` and the `summary.json` it authenticates. To verify an entire generation, use the descriptor returned by its build, not the moving current pointer:

```bash
jbt verify --root "$ROOT" --baseline "<descriptor digest>"
```

Back up the complete root, including the editable record, policy and facts if you want to resume authoring. Verification uses the recorded published release, selected importer versions and compiled project; it does not restore working documents, scan the inbox, use today's date or update current. You can move the root; missing or changed retained evidence still fails verification. A successful replay establishes reproducibility, not independent financial truth. Development builds are useful for synthetic experiments but cannot stand in for the recorded release.
