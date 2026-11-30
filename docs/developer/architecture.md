# Architecture

`jbt` turns retained source observations and authored facts into reconciled financial records. The local build books bank/card movements, individual lots, cost pools, transfers, and corporate actions on one financial timeline. Parquet is the shared record; summary and Beancount outputs are projections, not alternative booking engines.

The [target architecture](../design/target-architecture.md) describes the full system. See [delivery](../plans/delivery.md) for what comes next and [deferred scope](deferred-scope.md) for unsupported workflows.

## Code boundaries

| Boundary | Owns |
| --- | --- |
| `domain` | Exact arithmetic, civil time, identity, financial values, and decision guards |
| `extraction` and `importers` | The source observation protocol and format adapters; extraction does not classify, deduplicate, or book |
| `model` | Evidence authority, rules and decisions, economic ordering, and quantity and cost booking; no I/O |
| `checks.quantity` | Independent source and model equations; does not import `model` |
| `contracts` and `artifacts` | Declaration and table contracts, row projection, snapshot validation and reading, and output rendering |
| `storage` | Local writer exclusion, retained objects, journal and attempt custody, and atomic publication |
| `runtime` and CLI | Adapt boundary values and run the fixed graph from input capture to publication or verification |

Use the owning module, not a package re-export. Keep financial choices in the model; projection may serialize determinations and add source provenance, but must not reinterpret them. The independent consumer uses the published contract and does not import `jbt`.

## Resolve evidence and book

The build runs extraction → source checks → model → table validation → model checks → enabled outputs → sealing. Within the model, identity and source revisions precede rules and corrections; transfer and evidence links precede booking.

- **Evidence is not identity.** An accession records how bytes arrived. An occurrence identifies an observation within that evidence. An economic key can join compatible observations without making download time or authority part of the economic identity. Unresolved conflicting evidence blocks. See [source overlap and revision](../adr/0014-source-overlap-authority-and-revision.md) and the [OFX profile](ofx-profile.md).
- **Policy is explicit.** Bind sections to accounts, resolve dated symbols and positions, and select effective declarations. The [declaration contract](../design/declarations.md) owns authored inputs; [coverage](coverage.md) owns civil time, account lifetimes, and coverage claims.
- **Order is evidence, not iteration.** Booking uses effective time, comparable source order, causal dependencies, or reviewed precedence. Unordered steps can proceed only when the model can prove they are safe to commute. Inventory-sensitive ambiguity blocks rather than picking an arbitrary order.
- **Book once.** `model.booking` commits a step only when its movements, inventory allocations, and monetary weights agree. Lots retain origin and remaining components; pools consume aggregate carrying values without selecting origins. Corporate actions transform holdings at the effective step, and transfers carry cost without realization. The [analysis boundary](../design/analysis-boundary.md) owns exact values and published semantics; the [decision body contract](../design/decision-bodies.md) owns reviewable booking operands.

Source checks reconcile points and movement evidence within a single covering extract; calculated movements and unions of downloads are not substitutes. Model checks read projected tables instead of model internals. Missing evidence is not a successful check. Output policies name the required checks, independent of whether a stage ran.

## Review a blocked build

Each build pins its expected source objects, authored bytes, execution facts, comparison baseline, and committed journal. The retained attempt names that selection and, when available, a sealed review model. A failed build can expose review candidates without publishing partial financial tables.

Review and decision commands take an explicit attempt. Append checks the attempt's head under the writer lock and seals the reviewed facts from that attempt, not a freshly resolved project. Supersession stays at the original logical position; each guard is evaluated against pre-entry state, not final output. Existing decisions replay from their sealed bases without old reports. See [pinned review and journal custody](../adr/0013-decision-journal-and-review-basis.md) and the [command workflow](../user/quickstart.md#review-and-correct-a-record).

## Publish and verify

The writer lock covers capture through publication. A reader pins one exact file inventory; a writer installs and synchronizes a complete generation before atomically replacing the current reference. A failure before replacement leaves current unchanged. A failure after replacement but before durability acknowledgement can leave the new complete generation selected. Evidence and prior generations are retained.

`verify` checks an explicit generation using its pinned inputs, the recorded published producer and importer identities, and no persistent cache. It compares financial meaning, decision applicability, and configured deterministic outputs, not Parquet or review-report bytes. A summary comparison pin supplies data only, not a recursive replay dependency. A warm cache cannot replace missing financial evidence. Development installs bypass persistent cache. See [publication and checked replay](../adr/0012-retained-local-execution.md) for the execution and recovery contract.

The Parquet writer and pinned reader validate the table contract at their respective boundaries. Beancount renders already-booked weights; it rejects unsupported shapes such as pooled inventory or lots it cannot represent exactly rather than picking lots, rounding away cost, or inserting a balancing plug. See the [release standards](standards/releases.md) for installed execution and publication of packages.

## Contract conformance

Use independently calculated histories to test financial transformations, and the independent reader to prove what can be reconstructed from published rows without rebooking. A hand-authored specimen can prove representation, not processor behavior. Use a full workflow for custody, publication, and replay claims that a direct test cannot establish; the [testing standards](standards/tests.md) define that split.
