---
title: jbt phased delivery
date_created: 2026-08-19
---

# Delivery Plan

Implement the full system, building on the [implemented architecture](../developer/architecture.md). The [target architecture](../design/target-architecture.md) and [analytical contract](../design/analysis-boundary.md) define the full system; [acceptance cases](../design/acceptance.md) define expected behavior.

The [deferred-scope register](../developer/deferred-scope.md) records unsupported capabilities and the evidence needed to reconsider them.

## Design now, implement in stages

Use worked examples to preserve financial requirements and unresolved choices. Introduce a shared representation when a producing workflow or its next consumer needs the distinction.

## Gate for each processor slice

Before implementing a processor, select small conformance examples covering its meaningful positive, negative, and boundary cases and resolve the expected transformations under the [contract-first workflow](../developer/standards/tests.md#contract-first-slices). Reuse existing evidence rather than multiplying equivalent scenarios. If evidence exposes a missing fact or flawed representation, revise the owning contract and independent expectations together rather than preserving it through a shim.

A slice exits when its processor produces those expected results, with representative integration proof through the affected boundaries. Test transformations directly; do not publish or replay every fixture merely to assert financial meaning. Reuse conformance fixtures as independently calculated expectations, not self-generated snapshots. Representation proof does not certify an unimplemented processor; unsupported families must fail explicitly.

## 2. Complete ingestion and the correction workflow

**Complete.** Interpreter qualification remains the separate release-readiness gate below.

- Resolve overlapping-source authority, revisions, pending/posted states, multi-account files, bank and card statements, account and instrument aliases, account and event lifecycle, coverage, and authored records.
- Extend rules beyond category assignment, with complete evaluation and typed field policies. Add the guarded correction journal, rendered-ID correction workflow, and replayable lineage.
- Implement internal cash-transfer (including card payment) and evidence links. Extend summary review status and uncategorized-work reporting to these workflows.
- Add exact decimal/time boundary cases and bound each importer. Exercise a synthetic external importer in a provisioned environment; require unique entry-point resolution, conformance, supported installed interpreter provenance, and strict version-pinned replay.

**Exit:** repeated evidence does not duplicate events; distinct identical purchases remain distinct; revised sources and changed correction targets produce the required review. Source and model checks run independently. Coverage uses the recorded horizon. Users can fix an output through its ID without editing generated files.

### Interpreter qualification: separate release-readiness gate

Keep the importer interface experimental until upgrades can be qualified against a pinned generation. Implement this workflow after the ingestion model and correction workflow supply real comparison outputs, not as a prerequisite to Step 2. Compare the same retained financial inputs under the candidate interpreter set, report financial and review changes, and retain explicit acceptance. Missing or incomparable evidence is never an empty successful diff, and acceptance never waives financial invariants or missing recovery inputs. Provenance and strict replay establish what ran; they do not approve a reinterpretation of reviewed history.

## 3. Implement inventory and corporate actions

The [inventory guide](../user/inventory.md) covers the working paths for cost booking and documented corporate actions. Model support does not imply provider evidence: the [IBKR](../user/ibkr-flex.md) and [Fidelity](../user/fidelity-history.md) profiles define what each feed supplies. The [deferred-scope register](../developer/deferred-scope.md) owns the remaining boundaries.

## 4. Complete contract and on-chain event families

Start from the [worked contract and on-chain histories](../design/schema-exercises.md#deferred-financial-histories). Implement source-stated exercise, assignment, expiry, funding, settlement, and liquidation with the first consuming formats and workflows. Add contract terms where a processor needs them. Include margin liabilities, collateral, short obligations, and settlement references without netting away their separate effects.

Implement the on-chain families in the acceptance inventory: separately paid network fees, failed transfers, wrapping/bridging, rebases, forks, pool-token changes, and evidence revisions. Preserve source-described instrument identity and keep jurisdictional characterization downstream.

**Exit:** for supported workflows, contract settlement is counted once, collateral remains independently reconcilable, and lifecycle events conserve their declared components. Calculations requiring unstated market paths remain downstream.

## 5. Build reference analysis and consolidation

Promote the independent reader checks into reference staging and deterministic intermediates against published Parquet snapshots. Add declaration resolution and tests at the same time as the first dependent model. Replay recorded allocations and reference changes; do not repeat upstream booking. Use the analytical contract's arithmetic, lineage, and snapshot rules without importing pipeline types.

Implement multi-entity correspondence, shared-account authority intervals, invested-feed continuity, ownership attribution, and internal-flow treatment. Add valuation, FX, and performance models with explicit policies and missing-data outcomes.

**Exit:** independently calculated single-entity and consolidated examples pass. Mixed snapshots, broken references, ambiguous authority, financial disagreements, and unavailable valuation inputs produce the defined failures. Separate entity records still build independently.

## 6. Add jurisdictional models and delivery breadth

Develop jurisdiction/year-specific models against authoritative requirements and representative private examples. Preserve alternative matching or pooling and record elections and other required declarations. Publish reusable jurisdiction packages only after the canonical [jurisdiction-package release gate](../design/project-topology.md#jurisdiction-package-release-gate); private development does not wait for package-release evidence.

Add further source formats, OCR, the deferred hledger sink and beangulp compatibility adapter, legacy-adoption conveniences, and suggestion tools through the existing boundaries. Their implementations follow demand; their inputs, determinism requirements, and fidelity limits are already part of the architecture. Optional integrations preserve the product-wide no-automatic-network contract.

**Exit:** each released capability passes its acceptance cases, and all public fixtures remain synthetic. Packaging changes preserve artifact contracts and independent records.

## Verification throughout

Exercise restoration from retained inputs, corrupt or missing evidence, concurrent writers, interrupted publication, and producer changes at their owning boundaries. When changes may affect rebuild scaling, measure time and peak memory with a representative synthetic workload. Keep performance measurements separate from the release gate; improvements must preserve financial results and complete-snapshot publication.

Supported durable input changes use explicit, reviewed conversion; rebuild derived data. Keep current-correctness tests separate from historical replay, with independently calculated expectations for the current contract.
