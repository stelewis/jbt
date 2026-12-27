# Architecture

`jbt` rebuilds one entity's financial record from archived evidence and human decisions. Review and publication use the same result. Neither a previous ledger nor a previous table is an input to the next build.

## From evidence to booked events

1. **Capture.** Batch import identifies account sections, records bindings and archives the original bytes. A digest verifies bytes, not financial identity. [ADR 0012](../adr/0012-local-vault-and-guarded-corrections.md) defines custody, guarded edits and publication.
2. **Interpret.** Load the project's declarations and complete manifests. Check each referenced vault object and translate source observations using the account's date basis and declared commodity aliases. Missing or ambiguous evidence must not become a recognized movement by default. Authored openings, manual transactions and corporate actions supply events independently of imported observations.
3. **Resolve.** Merge overlapping evidence and apply source-stated revisions. A keyed transaction can occur in several downloads; identical keyless purchases need not be duplicates. [Unresolved overlap](../adr/0013-source-overlap-authority-and-revision.md) blocks publication. Apply [standing rules](rules.md), guarded corrections and conserving cash-transfer links in that order. A changed target is a review item, not a new match.
4. **Book.** Determine economic order, lot or pool allocations, fees, monetary weights and released basis once. Do not break consequential ambiguity by input order. Inventory changes and disposals remain distinct from the economic legs that caused them.
5. **Check and publish.** Evaluate the independent checks below. Review can inspect blocked results; only an eligible result can replace the [published outputs](outputs.md). Sinks translate names, dates and exact amounts without choosing lots or inventing missing values.

The application owns filesystem access, dependency wiring and the translation between durable declarations and financial inputs. Importers describe evidence without household policy. The financial model and checks operate on typed values without I/O. Keep format-specific decisions at the edges.

## Independent checks

**Source equation.** Compare each extract's own movements with compatible opening and closing observations. Without a prior point there may be insufficient evidence to check the equation. A manual entry cannot repair a broken export.

**Financial record.** Compare recognized position movements, including authored entries, against every applicable historical balance on the account's basis. Opening and midnight points exclude that day's movements; date-only closing points include them. Equal amounts at one boundary count once, but conflicting assertions remain separate. A later match never clears an earlier mismatch. No applicable assertion means `unverified`; a mismatch or a movement that cannot be placed on the required basis blocks the asserted balance.

**Coverage and lifecycle.** A correct balance does not prove every statement arrived. Check due periods against qualifying movement intervals and recognized activity against the account lifetime. [Coverage](coverage.md) defines the boundaries and evidence requirements.
