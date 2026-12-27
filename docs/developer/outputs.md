# Published outputs

One successful build replaces `out/` with Parquet tables, links to archived evidence and, when selected, a validated Beancount ledger. Consumers read the completed output, not a directory undergoing replacement. See the [quickstart](../user/quickstart.md#4-build-and-reconcile) for ledger selection and recovery.

## Analytical tables

Each table in `out/tables/` includes `entity_id`. Join on that key as well as the local identifier when combining workspaces. Empty tables retain their schema. Use the Parquet files directly rather than parsing the ledger or importing internal Python types.

| File | One row per | Relationships and meaning |
| --- | --- | --- |
| `accounts.parquet` | Declared account | `account_id` identifies the account independently of its display name, currency, date basis and ledger path. |
| `instruments.parquet` | Declared instrument | `instrument_id` identifies the instrument used as a `commodity_id`. Cash codes need not have instrument rows. |
| `transactions.parquet` | Resolved event | `txn_id`, effective `date`, available `date_posted` and `date_traded`, `kind`, `state`, text, booking `sequence` and selected `source_record_id` when present. |
| `postings.parquet` | Economic leg | `posting_id` belongs to `txn_id`. Position legs identify an account and position; boundary legs can carry a category. `amount` and `commodity_id` describe signed units, not monetary weight. |
| `lots.parquet` | Booked inventory change | `txn_id`, `posting_id` and `position_id` connect signed changes to their cause. `lot_id` identifies a lot or pool according to `inventory_kind`. |
| `disposals.parquet` | Realized disposal slice | `disposal_id` links the released cost and proceeds to `txn_id`, `posting_id`, `position_id` and `lot_id`. |
| `balances.parquet` | Source balance observation within the horizon | `source_ref`, account, commodity, date, basis, kind, amount and midnight flag. These are observations, not computed balances or pass/fail results. |
| `prices.parquet` | Source price observation within the horizon | `source_ref`, `date`, `commodity_id`, `quote_commodity_id` and `rate`. A price observation does not value a portfolio. |
| `documents.parquet` | Active attachment and target | `doc_id`, `sha256`, `kind`, `doc_date`, optional period and slug, `target_type`, `target_id`, `projected_path` and `original_name`. |

Only `transactions.state = 'recognized'` participates in balances and booking. Pending, cancelled and retracted events remain inspectable. `sequence` numbers booking steps from one and is null without a step. Civil dates are `DATE` values, not UTC instants. A midnight balance on the next day can describe the close of the requested day.

## Exact decimals and query arithmetic

Amounts, units and rates use `DECIMAL(38, 10)`. Values that exceed the precision or scale fail publication rather than being rounded. `postings.amount_scale` is the canonical amount's scale, not a count of trailing zeros in a source file. Use exact arithmetic downstream; SQL division can promote decimals to floating point.

`weight_amount` is the signed sum of the booked components for one posting in `weight_commodity`. Two shares with USD 20 principal and USD 2 capitalized fees have amount 2 and weight USD 22. Without a booked weight both fields are null. Multiple weight currencies on one posting cannot fit that pair and block publication; currencies on different postings need not match.

## Inventory and disposals

Sum signed `units`, `principal` and `capitalized_fees` changes within the appropriate position, lot or pool, and currency. Preserve unknown components: SQL `SUM` skips nulls. A posting consuming several lots still appears once in `postings`; joining it to slices and summing its amount would count it repeatedly. A pool has no individual acquisition date or broker lot label.

`cost_principal` and `cost_fees` report independently known released components, excluding basis retained by successors. `cost_total` requires both. `book_gain` is proceeds less total cost and disposal fees; a rebate reduces fees. Gain is null if any operand is unknown or `proceeds_currency` differs from the holding's `currency`. For corporate actions, disposal `units` measures the predecessor slice, not necessarily units sold.

## Documents and ledger

Resolve `projected_path` relative to `out/`. The same path names the symlink and any ledger reference. Source downloads also have symlinks but do not, by themselves, create attachment rows. One document can substantiate several targets; neither the digest nor the path uniquely identifies a link.

| `target_type` | `target_id` | Beancount representation |
| --- | --- | --- |
| `transaction` | `txn_id` | `document` metadata on the rendered transaction, numbered for multiple links |
| `account` | `account_id` | `document` directive on the primary ledger account |
| `entity` | `entity` | `custom "document"` directive |

The ledger renders recognized financial events with `txn_id` metadata, using booked lots and exact unit costs. It translates closing balances to beginning-of-day assertions. A configured `beancount.start` excludes earlier document links from the ledger, not from the table. Pooled inventory, quantity-only corporate actions, unknown carrying costs and non-terminating unit costs cannot be rendered faithfully. A selected ledger must validate alongside its staged files before any output is installed.
