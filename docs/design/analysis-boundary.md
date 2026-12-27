# The Analysis Boundary and Tabular Contract

`jbt` publishes reconciled, booked financial facts as DuckDB-ready Parquet tables in `out/tables/`. Downstream analysis owns valuation, FX conversion, investment performance, jurisdictional tax matching, and multi-entity consolidation.

## Ownership and technology

The interface between `jbt` and downstream analytics is the published Parquet directory (`out/tables/`), not Python imports of internal `jbt` modules and not parsed Beancount text. A ledger projection can pick one display date, net fees, or reject pooled inventory; analytical consumers read authoritative booked facts directly from Parquet without rebooking or reopening `vault/`.

**Parquet is the sole tabular publication format.** Each atomic build publishes 8 unpartitioned, compressed Parquet tables (including typed empty tables when a section has no rows). DuckDB and similar engines query `out/tables/*.parquet` directly with no running database service or `jbt` installation required. Partitioning or additional database sinks require measured need rather than assumed scale.

## Shared type, identity, and numeric rules

Every table includes `entity_id`, scoping all local keys (`account_id`, `instrument_id`, `txn_id`, `posting_id`, `lot_id`, `disposal_id`) to one natural or legal person so multiple entity workspaces can be combined safely downstream without key collisions.

- **Identifiers vs. descriptive text:** IDs (`entity_id`, `account_id`, `txn_id`, `lot_id`, etc.) are stable canonical keys, never display names or row numbers. Payees, narrations, and source descriptions are descriptive text preserved independently of identity.
- **NULL vs. zero:** Unknown values stay SQL `NULL`. An unknown cost basis or a cross-currency disposal never silently becomes `0` cost or fabricated gain.
- **Civil dates:** Transaction, lot, balance, and price dates are Parquet `DATE` values preserving the source's civil date convention without inventing UTC timestamps.

### Exact decimals and query arithmetic

Core domain calculations use bounded exact arithmetic ([ADR 0011](../adr/0011-bounded-exact-arithmetic.md)) and never binary floats. Published Parquet numeric columns use `DECIMAL(38, 10)` with `amount_scale` preserved on postings so source precision remains inspectable.

Values exceeding `DECIMAL(38, 10)` precision or scale fail publication explicitly (`ParquetRenderError`) rather than truncating or rounding silently. Downstream SQL models should keep arithmetic in exact `DECIMAL` types, avoid implicit floating-point promotion, and apply explicit rounding only at declared reporting boundaries.

## Published tables (`out/tables/`)

`jbt build` atomically publishes 8 tables from a single typed `BuildResult`:

| Table | Grain | Key columns |
| --- | --- | --- |
| `accounts.parquet` | One row per declared account | `entity_id`, `account_id`, `name`, `kind`, `currency`, `basis`, `timezone`, `beancount_path` |
| `instruments.parquet` | One row per declared instrument | `entity_id`, `instrument_id`, `name`, `kind`, `measurement`, `method`, `inventory` |
| `transactions.parquet` | One row per resolved event | `entity_id`, `txn_id`, `date`, `date_posted`, `date_traded`, `kind`, `state`, `payee`, `narration`, `description`, `sequence`, `source_record_id` |
| `postings.parquet` | One row per economic leg | `entity_id`, `txn_id`, `posting_id`, `leg_key`, `kind`, `role`, `account_id`, `position_id`, `category_id`, `commodity_id`, `amount`, `amount_scale`, `weight_amount`, `weight_commodity` |
| `lots.parquet` | One row per booked inventory slice change | `entity_id`, `lot_id`, `txn_id`, `posting_id`, `position_id`, `account_id`, `commodity_id`, `currency`, `acquired_date`, `origin`, `broker_lot`, `operation`, `units`, `principal`, `capitalized_fees`, `inventory_kind` (`individual` or `pooled`) |
| `disposals.parquet` | One row per realized disposal slice | `entity_id`, `disposal_id`, `txn_id`, `posting_id`, `lot_id`, `position_id`, `account_id`, `commodity_id`, `currency`, `acquired_date`, `disposed_date`, `units`, `cost_principal`, `cost_fees`, `cost_total`, `proceeds`, `proceeds_currency`, `disposal_fees`, `book_gain` |
| `balances.parquet` | One row per source balance assertion (`<= as_of`) | `entity_id`, `source_ref`, `account_id`, `commodity_id`, `date`, `basis`, `kind`, `amount`, `is_midnight` |
| `prices.parquet` | One row per source price observation (`<= as_of`) | `entity_id`, `source_ref`, `date`, `commodity_id`, `quote_commodity_id`, `rate` |

Key invariants across these tables:

- Only `transactions.state = 'recognized'` events participate in balances, lots, and disposals; `pending`, `cancelled`, and `retracted` events remain inspectable in `transactions` and `postings`.
- `postings` stays at economic-leg grain (not one row per matched lot). `lots` and `disposals` carry the booked lot/pool slices and component breakdowns (`principal`, `capitalized_fees`, `disposal_fees`, `proceeds`).
- In `disposals`, `cost_principal` and `cost_fees` report the principal and capitalized fees released, excluding amounts retained by successor holdings. Each stays `NULL` only if unknown. Their sum, `cost_total`, is in the holding's currency and requires both components. `book_gain` is proceeds less total cost and disposal fees; it is `NULL` if any input is unknown or `proceeds_currency != currency`. A sale rebate reduces disposal fees. For corporate actions, `units` measures the predecessor lot, not necessarily units sold.
- `balances` and `prices` are filtered to the build's `as_of` horizon so historical `--as-of` builds never leak future observations.
- New tables or columns are added only when a concrete producing workflow and downstream consumer require them.

## Consolidation and consumer declarations

These principles govern future multi-entity analytics (household net worth, shared accounts, filing groups) without adding upstream build machinery:

- **One workspace per entity:** Each independently built workspace represents one natural or legal person. Household and filing-group views combine multiple entities' published Parquet directories downstream.
- **Feed authority vs. ownership:** Shared legal title, beneficial ownership shares, and tax attribution are separate relationships. Under [ADR 0006](../adr/0006-multi-entity-consolidation.md), a consolidated consumer declares an explicit authoritative feed per shared account, period, and basis so shared movements are never double-counted.
- **Conflicts block consolidation:** Authoritative feed selection resolves duplicate coverage; it never waives contradictory quantities, amounts, or dates between comparable feeds.
- **Consumer-owned policy:** Reporting perimeters, valuation/FX conventions, staleness limits, beneficial ownership shares, and jurisdictional tax elections live in versioned consumer declarations alongside the analysis project—never inferred silently from missing data.

## Analysis report semantics

Downstream SQL or dbt models built on `out/tables/` should respect five core financial distinctions:

- **Cash flow is not the sum of postings.** Double-entry postings sum to zero per transaction. Opening balances (`event_kind = 'opening'`), internal transfers (`category_id = 'transfer-clearing'`), and non-cash `book_result` / `rounding` legs are not spending or income. A cash-flow model defines its account perimeter, filters to `state = 'recognized'`, and groups by currency or applies a declared FX rate.
- **Valuation is an as-of calculation.** Holdings, debt, prices, FX rates, and civil-date boundaries must be compatible. Stale or missing prices must be surfaced explicitly rather than filled with zero.
- **Performance is not nominal gain.** Time-weighted or money-weighted return requires explicit treatment of external contributions, withdrawals, acquisition fees, and disposal fees.
- **Corporate actions have multiple consequences.** A split changes units without doubling value; a spinoff allocates basis across instruments. Consumers replay recorded lot/action changes rather than reapplying ratios or treating a ticker change as a disposal.
- **Tax matching is independent of economic booking.** Jurisdictional rules (such as wash sales, statutory holding periods, or alternative pooling/rematching elections) consume dated acquisitions, disposals, proceeds, and fees from `lots` and `disposals` and record their own tax adjustments downstream without mutating `jbt`'s economic record.

## Responsibility split

| Layer | Owns | Failure consequence |
| --- | --- | --- |
| `jbt` domain & checks | Extraction, identity merge, rules, guarded corrections/transfers, economic ordering, lot/pool booking, and automatic balance reconciliation (`ok` / `fail` / `unverified`) | Block build and surface actionable review items; never silently waive corrupt inputs or stale guards |
| `jbt` publication | Exact `DECIMAL(38, 10)` encoding, `as_of` filtering, Beancount zero-tolerance validation, and atomic `out/` swap | Reject unrepresentable values explicitly and leave the previous `out/` intact |
| Downstream analysis | Multi-entity consolidation, feed authority, ownership attribution, valuation/FX, performance, and jurisdictional tax models | Fail or qualify the report under its own declared completeness policy without modifying upstream records |

See [architecture](../developer/architecture.md) for the implemented pipeline and [target architecture](./target-architecture.md) for overall system boundaries.
