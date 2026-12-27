# Architecture

`jbt` turns archived source documents and Git-tracked TOML configuration, rules, and guarded corrections into reconciled financial records. A single deterministic pipeline produces both a standard Beancount ledger and 8 analytical Parquet tables.

## Package boundaries

Dependencies point strictly inward with zero cycles: `domain/` <- `observations/` + `importers/` <- `model/` + `checks/` <- `app/` (`config`, `vault`, `extract`, `corrections`, `transfers`, `manual`, `reconcile`, `build`) <- `sinks/` <- `app/` (`workflows`, `formatters`, `cli`). Core financial logic performs no I/O.

| Package | Owns |
| --- | --- |
| `domain/` | Exact bounded decimal/rational arithmetic and formatting, civil time, identity primitives, inventory/action/rule types |
| `observations/` and `importers/` (`extraction.py`) | Typed importer-independent observation model, source adapter protocol, and format adapters (`ofx`, `ibkr-flex`, `fidelity-history`, `vanguard-history`); adapters parse into typed `Extraction` records without classifying or booking |
| `model/` (`model/booking/`) and `checks/` | Identity resolution/merge, standing rules, economic ordering, individual lots (FIFO/LIFO/specific-ID), average-cost pools, transfers, corporate actions, and per-extract source, lifecycle, and coverage checks; pure Python, zero I/O |
| `sinks/` | Direct Beancount rendering and validation (`sinks/beancount.py`) and 8-table analytical Parquet export (`sinks/parquet.py`) |
| `app/` | Project TOML config (`config.py`), standing rules (`rules.py`), content-addressed vault and atomic I/O (`vault.py`), guarded corrections (`corrections.py`), guarded cash-transfer links (`transfers.py`), manual transactions (`manual.py`), observation extraction (`extract.py`), automatic balance reconciliation (`reconcile.py`), build orchestration (`build.py`), workspace workflows (`workflows.py`), terminal/JSON formatters (`formatters.py`), and thin `click` CLI (`cli.py`) |

## Build pipeline

```text
vault/<sha256> + sources.json + jbt.toml + rules.toml + manual.toml + corrections.json + transfers.json
  -> extract                     (importers -> observations -> Movement / SourceRevision / Claim / ObservedBalance / ObservedPrice)
  -> model.merge.merge           (deduplicate keyed feeds; apply source revisions; block keyless/cross-scope overlaps)
  -> model.enrichment.enrich     (evaluate rules.toml in declared order)
  -> app.corrections.apply       (apply guarded corrections.json & splits; flag stale/retracted targets)
  -> app.transfers.apply         (apply guarded conserving transfers.json; flag stale/retracted links)
  -> model.booking.engine.book   (proven economic order, lots/pools, corporate actions)
  -> app.reconcile + checks.source + checks.coverage (per-extract source checks, full-history model balance checks, and statement coverage-window checks)
  -> BuildResult                 (single typed in-process result)
       |-> sinks.beancount       (out/ledger.beancount, validated with Beancount)
       |-> sinks.parquet         (out/tables/*.parquet)
```

## Core invariants

- **Observations are immutable.** Raw files live in `vault/<sha256>` and are SHA-256 verified on every read. Rules and corrections never overwrite raw source evidence.
- **Occurrence vs. economic identity.** Keyed feeds (OFX `FITID`, IBKR `tradeID`) deduplicate across overlapping downloads; keyless CSVs (Fidelity, Vanguard) retain source-occurrence identity so identical purchases never silently collapse.
- **Exact arithmetic.** All quantities, prices, costs, and proceeds use `ExactDecimal` / `BoundedRational`—never binary floats.
- **Book once, project outward.** `model/booking/` performs all lot selection, average-cost pooling, fee allocation, and corporate-action transformations. Beancount renders already-booked weights and fails explicitly on unrepresentable shapes (uncategorized legs, pooled inventory, unknown basis, or non-terminating unit costs).
- **Two independent balance equations.** Check each extract's own movements against compatible opening and closing points. A manual entry cannot repair the extract. Separately, reconcile recognized position movements, including authored entries, against every applicable historical assertion on the account's date basis. A later match cannot clear an earlier mismatch.
- **Balance boundaries.** Opening and midnight points exclude that day's movements; date-only closing points include them. Equal amounts at one boundary count once, but conflicting amounts are checked separately. No applicable assertion means `unverified`. A mismatch or a movement that cannot be placed on the required basis fails the asserted balance and blocks publication.
- **Explicit statement coverage.** Accounts with a declared `coverage` schedule block publication when a due period is missing or gapped; partial activity CSVs never satisfy coverage.
- **Safe local custody.** Writers serialize on `.jbt.lock`. [Staged publication](../adr/0012-local-vault-and-guarded-corrections.md) protects the previous output during validation; interruption during replacement may require a rebuild.

## Analytical Parquet tables

`out/tables/` contains 8 DuckDB-ready tables using `DECIMAL(38, 10)` for exact numeric aggregation:

1. `accounts.parquet` — entity, account key, name, kind, currency, basis, timezone, Beancount path
2. `instruments.parquet` — entity, instrument key, name, kind, measurement, booking method, inventory mode
3. `transactions.parquet` — entity, `txn_id`, effective/posted/traded dates, kind, state, payee, narration, sequence, source record ID
4. `postings.parquet` — entity, `txn_id`, `posting_id`, leg key, kind, role, account, position, category, commodity, exact amount, monetary weight
5. `lots.parquet` — entity, `lot_id`, `txn_id`, `posting_id`, position, account, commodity, currency, acquired date, origin, broker lot, operation, units, principal, capitalized fees, `inventory_kind` (`individual` or `pooled`)
6. `disposals.parquet` — entity, `disposal_id`, `txn_id`, `lot_id`, account, commodity, acquired/disposed dates, units, principal/fee/total cost, proceeds, disposal fees, book gain
7. `balances.parquet` — entity, source ref, account, commodity, date, basis, kind, amount, midnight flag
8. `prices.parquet` — entity, source ref, date, commodity, quote commodity, rate
