# Architecture

`jbt` turns retained source observations and authored facts into reconciled financial records. The local build books bank/card movements, individual lots, cost pools, transfers, and corporate actions on one financial timeline. Parquet is the shared record; summary and Beancount outputs are projections, not alternative booking engines.

The [target architecture](../design/target-architecture.md) describes the full system. See [delivery](../plans/delivery.md) for what comes next and [deferred scope](deferred-scope.md) for unsupported workflows.

## Code boundaries

| Boundary | Owns |
| --- | --- |
| `domain` | Exact arithmetic, civil time, identity, financial values, and decision guards |
| `extraction` and `importers` | The source observation protocol and format adapters; extraction does not classify, deduplicate, or book |
| `observations` | The typed, importer-independent source observation model and its single extraction wire codec |
| `model` | Evidence authority, rules and decisions, economic ordering, and quantity and cost booking; no I/O. Value records sit below the merge, enrichment, and decision stages; `model.booking` replays their result |
| `checks.source` and `checks.model` | Independent source and model equations; do not import `model` |
| `contracts` and `artifacts` | Declaration and table contracts, row projection, snapshot validation and reading, and output rendering |
| `storage` | Local writer exclusion, retained objects, journal and attempt custody, and atomic publication |
| `runtime` and CLI | Adapt boundary values and run the fixed graph from input capture to publication or verification |

Use the owning module, not a package re-export. Keep financial choices in the model; projection may serialize determinations and add source provenance, but must not reinterpret them. The independent consumer uses the published contract and does not import `jbt`.

Runtime decodes each boundary once. Project reading turns every declaration into its typed variant, and each extract into typed observations; consumers never reread payload dictionaries. `runtime.resolution.prepare` composes declared policy, source evidence, authored facts and openings into model inputs, and projection publishes the resolved result.

An importer's entry-point name identifies one source export: `<provider>-<export>` (`fidelity-history`, `ibkr-flex`), or the format alone when it is provider-neutral (`ofx`). A provider may later supply other exports with different semantics, and receipts and sealed builds record the name, so a bare provider name would force a breaking rename.

## Resolve evidence and book

Build and replay run the same graph from captured inputs: extraction → source checks → model → table validation → model checks → enabled outputs → sealing. Within the model, identity and source revisions precede rules and corrections; transfer and evidence links precede booking.

- **Evidence is not identity.** An accession records how bytes arrived. An occurrence identifies an observation within that evidence. An economic key can join compatible observations without making download time or authority part of the economic identity. Unresolved conflicting evidence blocks. See [source overlap and revision](../adr/0014-source-overlap-authority-and-revision.md) and the [OFX profile](ofx-profile.md).
- **Policy is explicit.** Bind sections to accounts, resolve dated symbols and positions, and select effective declarations. The [declaration contract](../design/declarations.md) owns authored inputs; [coverage](coverage.md) owns civil time, account lifetimes, and coverage claims.
- **Order is evidence, not iteration.** Booking uses effective time, comparable source order, causal dependencies, or reviewed precedence. Unordered steps can proceed only when the model can prove they are safe to commute. Inventory-sensitive ambiguity blocks rather than picking an arbitrary order.
- **Book once.** `model.booking` commits a step only when its movements, inventory allocations, and monetary weights agree. Lots retain origin and remaining components; pools consume aggregate carrying values without selecting origins. Corporate actions transform holdings at the effective step, and transfers carry cost without realization. The [analysis boundary](../design/analysis-boundary.md) owns exact values and published semantics; the [decision body contract](../design/decision-bodies.md) owns reviewable booking operands.

Source checks reconcile points and movements within a single covering extract; calculated movements and unions of downloads are not substitutes. Model checks read projected tables instead of model internals. Outputs that require a check are enabled only by a passing finding, not merely by running the check.

## Review a blocked build

Review and decision commands take an explicit attempt. A blocked interpretation remains inspectable without publishing partial results, and decisions seal the facts the user reviewed rather than rerunning the project. See [pinned review and journal custody](../adr/0013-decision-journal-and-review-basis.md) and the [command workflow](../user/quickstart.md#review-and-correct-a-record).

## Publish and verify

The writer lock covers capture through publication. A reader pins one exact file inventory; a writer installs and synchronizes a complete generation before atomically replacing the current reference. A failure before replacement leaves current unchanged. A failure after replacement but before durability acknowledgement can leave the new complete generation selected. Evidence and prior generations are retained.

`verify` checks an explicit generation by rebuilding from its pinned inputs with the recorded published producer and importer identities. It compares financial meaning, decision applicability, and configured deterministic outputs, not Parquet or review-report bytes. A summary comparison pin supplies data only, not a recursive replay dependency. See [publication and checked replay](../adr/0012-retained-local-execution.md) for the execution and recovery contract.

The Parquet writer and pinned reader validate the table contract at their respective boundaries. Beancount renders already-booked weights; it rejects unsupported shapes such as pooled inventory or lots it cannot represent exactly rather than picking lots, rounding away cost, or inserting a balancing plug. See the [release standards](standards/releases.md) for installed execution and publication of packages.

## Contract conformance

Use independently calculated histories to test financial transformations, and the independent reader to prove what can be reconstructed from published rows without rebooking. A hand-authored specimen can prove representation, not processor behavior. Use a full workflow for custody, publication, and replay claims that a direct test cannot establish; the [testing standards](standards/tests.md) define that split.
