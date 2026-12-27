---
title: jbt phased delivery
date_created: 2026-08-19
---

# Delivery Plan

Build on the [implemented architecture](../developer/architecture.md) and [published outputs](../developer/outputs.md). The [target architecture](../design/target-architecture.md) and [acceptance cases](../design/acceptance.md) describe intended behavior beyond the current workflows.

The [deferred-scope register](../developer/deferred-scope.md) records unsupported capabilities and the evidence needed to reconsider them.

## Design now, implement in stages

Use worked examples to preserve financial requirements and unresolved choices. Introduce a shared representation when a producing workflow or its next consumer needs the distinction.

## Gate for each processor slice

Before implementing a processor, select small conformance examples covering its meaningful positive, negative, and boundary cases and resolve the expected transformations under the [contract-first workflow](../developer/standards/tests.md#contract-first-slices). Reuse existing evidence rather than multiplying equivalent scenarios. If evidence exposes a missing fact or flawed representation, revise the owning contract and independent expectations together rather than preserving it through a shim.

A slice exits when its processor produces those expected results, with representative integration proof through the affected boundaries. Test transformations directly; do not publish or replay every fixture merely to assert financial meaning. Reuse conformance fixtures as independently calculated expectations, not self-generated snapshots. Representation proof does not certify an unimplemented processor; unsupported families must fail explicitly.

## Baseline through step 3

The [local workflow](../user/quickstart.md) and [inventory guide](../user/inventory.md) cover ingestion, guarded edits, reconciliation, booking and corporate actions. Exercise these against real workflows before extending the model. Distinguish what booking can represent from what each provider actually supplies.

## 4. Complete contract and on-chain event families

Start from the [worked contract and on-chain histories](../design/schema-exercises.md#deferred-financial-histories). Implement source-stated exercise, assignment, expiry, funding, settlement, and liquidation with the first consuming formats and workflows. Add contract terms where a processor needs them. Include margin liabilities, collateral, short obligations, and settlement references without netting away their separate effects.

Implement the on-chain families in the acceptance inventory: separately paid network fees, failed transfers, wrapping/bridging, rebases, forks, pool-token changes, and evidence revisions. Preserve source-described instrument identity and keep jurisdictional characterization downstream.

**Exit:** for supported workflows, contract settlement is counted once, collateral remains independently reconcilable, and lifecycle events conserve their declared components. Calculations requiring unstated market paths remain downstream.

## 5. Build reference analysis and consolidation

Build the first [downstream models](../design/analysis-boundary.md) against published Parquet outputs. Add declarations, lineage and checks alongside the first consumer that needs them. Use recorded changes rather than repeating booking or importing pipeline types.

Implement multi-entity correspondence, shared-account authority intervals, invested-feed continuity, ownership attribution, and internal-flow treatment. Add valuation, FX, and performance models with explicit policies and missing-data outcomes. Resolve [deferred corporate-action disposal units](../developer/deferred-scope.md) with the first dependent analysis.

**Exit:** independently calculated single-entity and consolidated examples pass. Mixed snapshots, broken references, ambiguous authority, financial disagreements, and unavailable valuation inputs produce the defined failures. Separate entity records still build independently.

## 6. Add jurisdictional models and delivery breadth

Develop jurisdiction/year-specific models against authoritative requirements and representative private examples. Preserve alternative matching or pooling and record elections and other required declarations. Publish reusable jurisdiction packages only after the canonical [jurisdiction-package release gate](../design/project-topology.md#jurisdiction-package-release-gate); private development does not wait for package-release evidence.

Add further source formats, OCR, the deferred hledger sink and beangulp compatibility adapter, legacy-adoption conveniences, and suggestion tools through the existing boundaries. Their implementations follow demand; their inputs, determinism requirements, and fidelity limits are already part of the architecture. Optional integrations preserve the product-wide no-automatic-network contract.

**Exit:** each released capability passes its acceptance cases, and all public fixtures remain synthetic. Packaging changes preserve artifact contracts and independent records.

## Verification throughout

Exercise restoration from retained inputs, corrupt or missing evidence, concurrent writers, interrupted publication, and producer changes at their owning boundaries. When changes may affect rebuild scaling, measure time and peak memory with a representative synthetic workload. Keep performance measurements separate from the release gate; improvements must preserve financial results and complete-snapshot publication.

Supported durable input changes use explicit, reviewed conversion; rebuild derived data. Keep current-correctness tests separate from historical replay, with independently calculated expectations for the current contract.
