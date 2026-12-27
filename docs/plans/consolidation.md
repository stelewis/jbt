---
title: Consolidate the local financial build
date_created: 2026-12-27
---

# Implementation plan: consolidate the local financial build

Before extending [delivery](delivery.md) beyond inventory, make the current import, correct, rebuild and inspect workflow easier to trust and change. Protect original evidence and human decisions, calculate financial results once and keep generated outputs replaceable. Remove code whose only consumer was a retired workflow. Do not build missing features to justify existing code or turn every design aspiration into a release requirement.

## Architecture and design

Work from a concrete question: **what could a person lose, misstate or be unable to explain in a supported workflow?** For each slice, trace one input through its actual consumer, work out the smallest distinguishing example independently, then change the owner and its callers together. If the example only concerns a future workflow, keep the requirement in [deferred scope](../developer/deferred-scope.md) or a worked example, not a parallel implementation.

Use `d8b0637` as a history checkpoint, not a deletion rule. It replaced the old application shell but retained much of the financial core. Look for consumers removed with that shell. For work introduced at or after the checkpoint, identify the user need and why it fell short: missing evidence, duplicated calculation, incomplete wiring or an unnecessary promise. Finish the smallest useful path or defer it. Neither age, a passing test nor an architecture document establishes support.

Keep exact arithmetic, distinct observation and event identities, guarded decisions, independent source and model checks, economic ordering and inventory conservation. Preserve offline operation, explicit importer selection, digest verification and writer serialization. No new framework, dependency, stored intermediate or compatibility path is presumed necessary.

## Tasks

Deliver the slices below in order, each independently reviewable. Change tests and documentation with their owner rather than leaving cleanup to the end. A decision about one booking option need not block the other slices.

### 1. Keep disposal arithmetic exact through publication — Completed

The [Parquet writer](../../src/jbt/sinks/parquet.py) repeats part of booking after converting values to context-sensitive decimals. The demonstrated error is small, but the result depends on the process precision rather than the financial inputs. Removing that second calculation is worthwhile even if the discrepancy never affects a household total.

- Use existing exact operations for released principal, capitalized fees, total cost and same-currency gain. Reuse what [booking](../../src/jbt/model/booking/actions.py) already knows about retained successors. Carry only the missing facts on the disposal; derive the rest once without a new ledger or allocation model.
- Convert at the Arrow boundary. Keep unknown basis and inapplicable gains null, and reject genuinely unrepresentable values. Do not change global precision, widen the schema or settle the deferred question of corporate-action disposal units.

**Exit:** a one-unit FIFO purchase for `1000000000000000000.0000000001` sold for `1000000000000000001` without fees retains its cost and gain `0.9999999999` through the disposal column round trip. Reuse ordinary sale, pool and cash consideration examples to check that retained basis is not released twice.

### 2. Make extraction faithful to the evidence — Completed

- In [extraction](../../src/jbt/app/extract.py), distinguish an absent optional status from an unknown supplied status. Require a supported participation mapping. Account explicitly for unsupported economic payloads and unusable dates with source and locator; do not drop financial rows or reject intentionally informational observations.
- Use one [commodity resolution policy](../../src/jbt/model/binding.py) for movements, balances and prices. Preserve source tokens until resolution. Do not choose a winner by declaration order.
- Resolve the [build horizon](../user/quickstart.md#4-build-and-reconcile) from an explicit date or dated evidence. Keep a fresh project usable without consulting the clock; require an explicit date only where a date-dependent decision needs one.

**Exit:** a trade date alone cannot certify a posted balance. An unmapped status cannot create a recognized movement. A conflicting scoped alias cannot yield different holdings and prices. Exercise these cases directly at the boundary, checking the built-in profiles before removing any fallback.

### 3. Protect durable inputs and right-size publication — Completed

Treat [custody and publication](../adr/0012-local-vault-and-guarded-corrections.md) differently. Losing the only copy of a statement or silently changing an edit is serious. Having to rerun a local build after interruption is normally acceptable.

- Keep verified vault reads, locked writes and safe manifest replacement. For opt-in cleanup, require verified custody and a committed entry, and refuse to delete a changed original. Keep dry runs non-destructive and diagnostics useful without dumping private records.
- Keep staged, validated output and one publication eligibility decision. A blocked build or a staging failure must leave the previous output alone. Report replacement failures and restore the previous directory where possible. Never publish a partially rendered set in place.
- **Do not add crash recovery or uninterrupted reader access.** The two renames can briefly leave `out/` absent; a hard interruption may require rebuilding. Read outputs after a successful build, not while replacing them. Correct the stronger promise in the ADR and affected guidance. Revisit only if a real reader must run concurrently or rebuilding becomes an unacceptable recovery action.

**Exit:** use small filesystem cases for a changed original, failed staging with an existing output, and a successful subsequent rebuild. Check writer exclusion at the lock boundary if not already proved. No process-kill matrix, generation store or reader protocol.

### 4. Remove the retired merge and review paths

Start with [merge](../../src/jbt/model/merge.py), [correspondence](../../src/jbt/model/correspondence.py) and [authority](../../src/jbt/model/authority.py). Keep source-stated row replacement and deletion, pending participation, conflict detection, overlap blocking and correction identity. Remove unsupported statement authority, whole-statement supersession, reviewed family redirects, occurrence splits and identity retirement, including repeated graph calculations and tests specific to them. Keep statement intervals used for coverage and source checks.

Two old review views illustrate the boundary. Both fed the decision workflow removed at `d8b0637`; their remaining callers are tests. Remove them unless tracing a current command or published field demonstrates a real dependency.

| View | Question it answered | What must survive |
| --- | --- | --- |
| `occurrence_evidence` | Two downloads contain the same purchase. Which individual row would I select to dispute the match, even if no event resolved? | Each source occurrence remains identifiable. A supported duplicate counts once; conflicting facts block and remain diagnosable. Normal transaction inspection does not need a second merge. |
| `statement_evidence` | A bank reissued January's entire statement. Which earlier envelope did the operator declare replaced, and for what scope? | Retain both files. Honor explicit row corrections; do not infer deletion from an omitted row or silently prefer the newer file. |

**Exit:** use existing examples to distinguish one repeated keyed purchase from two identical distinct purchases, replacement from reversal, and a stale correction from a valid one. Confirm unresolved overlaps still block. Do not recreate the removed algorithms in fixtures.

### 5. Decide booking exceptions separately

Trace each [booking](../../src/jbt/model/booking/engine.py) branch from importer or authored input to a result. Separate the ability to **notice ambiguity** from a facility for **telling the engine how to resolve it**. Keep the former. The following defaults apply unless a concrete history establishes the need before pruning.

| Case | Example and decision |
| --- | --- |
| Manually selecting lots | Buy one share at 10 and one at 20; sell one at 30. Choosing the second changes gain from 20 to 10. Keep supported broker matches, labels, automatic policies and strict ambiguity failures. Remove the unused manual selection path unless an actual confirmation identifies a lot the feed omits and the operator needs to record that choice. |
| Manually ordering same-day events | With no opening holding, a buy before a sale may be valid; a sale first may not be. Keep source sequence, causality and blocking when order matters. Remove unused override inputs unless separate evidence establishes an order the feed cannot express. Never use file order as proof. |
| Symbol change | A fund changes ticker from OLD to NEW without changing the holding. Keep aliases for the same instrument; remove the separate unsupported action. Revisit if OLD is later reused for another security and a real history needs dated identity resolution. |
| Redenomination | A conversion of 1,000 old units into one new unit changes quantities, not just spelling. Remove the unsupported conversion branch, not the split arithmetic it shares. Revisit with a notice specifying the ratio and the treatment of basis and fractions. |

**Exit:** supported lots, pools, transfers and [declared actions](../user/inventory.md) still conserve units and cost components. Unsupported declarations still fail clearly. If a real case emerges, preserve the necessary invariant and decide its smallest end-to-end contract before adding authoring syntax; do not reinstate a general decision journal.

### 6. Reconcile the actual financial record

Replace the [projected evidence adapter](../../src/jbt/app/reconcile.py) and general [check dispatcher](../../src/jbt/checks/model.py) with a pure calculation over recognized movements and applicable balance assertions. Remove unused reader-style occurrence, classification and transfer checks, not the active merge, classification or transfer rules.

Group movements by the required position, commodity and date basis. Evaluate successive boundaries with exact running totals rather than scanning all postings for every assertion. Preserve result ordering, source references, duplicate or conflicting assertions, and opening versus closing boundaries. Distinguish disagreement from insufficient evidence; missing required facts must not become a pass. Keep each extract's independent equation separate.

**Exit:** an intermediate mismatch still fails when the final balance agrees; an account without assertions reports `unverified`; a manual entry cannot conceal a broken source equation. Compare elapsed time and peak memory on the same synthetic multi-year history before and after, outside the test gate.

### 7. Simplify edits and application boundaries

1. **Durable inputs.** Apply closed-key validation consistently to supported TOML and JSON records. Reject duplicate IDs, invalid references and conflicting choices at the owning boundary. A misspelled coverage key must not silently disable checking; an unknown edit field must not vanish on append. Keep changed historical targets reviewable as stale, not malformed.
2. **Guarded edits.** Give correction and transfer expected facts one parser and serializer. Require the cost-tracked instrument policy explicitly. Under the writer lock, use one loaded collection for the build, unique ID allocation and write. Pass only changed events to resolution. Keep the two financial operations distinct.
3. **Coordination.** Separate batch import from unrelated [workflows](../../src/jbt/app/workflows.py). Move authored event and policy construction out of [build orchestration](../../src/jbt/app/build.py) where a cohesive owner exists. Keep the CLI thin; do not split modules just to shorten files.

**Exit:** malformed edits leave durable inputs unchanged, valid edits survive rebuilding and stale links remain visible. Reuse the import, correction and transfer histories; test individual parsing failures without a full build.

### 8. Share output preparation and finish consolidation

- Plan document names and collisions once for symlinks, Beancount and Parquet. Build lookup maps once per consuming render. Encode Arrow tables in turn rather than retaining all tables alongside the encoded bytes. Consider direct file streaming only if measurements justify it.
- Test projection-only cases such as null costs and cross-currency gains with small typed inputs. Keep representative DuckDB, Beancount, document projection and installed importer histories where they establish interoperability that smaller tests cannot.
- Prune competing specifications. Put operator actions and recovery in user guidance, implemented output semantics in one developer reference, and decision rationale in ADRs. Remove repeated table counts, module inventories and dated implementation claims rather than updating every copy. Ensure the document links table and conditional ledger output are discoverable. Keep future examples in design and revisit criteria in deferred scope.

**Exit:** all outputs agree on document paths, financial values and references. Check the affected guides against the normal workflow and remove this plan once enduring decisions have owners.

## Verification

Follow the [contract-first workflow](../developer/standards/tests.md#contract-first-slices). Prefer an existing independent expectation. Add a small regression only when it distinguishes an enduring failure; remove tests of retired paths in the same slice. No line-count, test-count or timing target.

Run `uv run --locked pytest -q <affected tests>` per slice. At integration boundaries run `uv run --locked pytest -q`, report elapsed time and explain material changes. Run `uv run --locked ruff format --check && uv run --locked ruff check && uv check --locked` for code changes and the scoped documentation hooks for edited pages. Run installed acceptance only when the installed boundary changes. Report unavailable checks separately from passes.
