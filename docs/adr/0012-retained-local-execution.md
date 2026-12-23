---
id: 0012
title: "Published Releases, Checked Replay, and Local Publication"
status: accepted
date: 2026-10-01
tags: [execution, recovery, publication]
supersedes: null
superseded_by: null
---

## Context

A user must be able to recover a financial build after losing the original working files and Python installation. Recovery needs the exact inputs, a known application release, and a saved result to check against. Reinstalling software alone does not prove that it produces the same financial result.

Publication also needs a clear commit point: readers must see one complete generation, never a mixture of old and new files. Missing evidence must cause failure, not disappear from a newly scanned inventory.

## Decision

### Separate software installation from financial processing

`uv` installs software; `jbt` captures inputs, computes results, publishes generations, and verifies replay. `jbt` never installs or repairs its environment. Provisioning may use the network; financial processing denies supported Python socket and DNS operations. An attempted operation prevents publication or verification success even if a component catches the denial. This is not a native-code sandbox.

The installed package name and published version identify the production producer. That requires [once-only release publication](../developer/standards/releases.md): different code must have a different version. Standard package metadata is sufficient under trusted provisioning; it does not authenticate an untrusted wheel or detect a rewritten installation. Source commits are optional provenance, not another producer identity.

Index and archive installs are release producers. Directory and VCS installs, editable or not, are development producers. Do not hash mutable source as producer identity. Installations and development source must remain unchanged during a command.

Record Python implementation/version and platform/architecture to explain the replay environment. Require unambiguous distribution names, versions and install kinds for the producer and selected importer owners. Resolve each requested entry point across installations before loading any adapter; discovery order and unrelated entry-point groups cannot decide the result. Compilation and execution use the same selected adapters, and the execution record identifies their extraction contracts.

### Retain the exact financial selection

Under one project-wide advisory writer lock, acquisition copies evidence without deleting the source, installs verified content-addressed bytes, and durably records the acquisition context. A retry key recovers the same request; a new accession records an intentional new acquisition.

The compiled project fixes the reporting horizon, declarations, configuration and receipt bindings. Replay uses that project, not the editable working files. For a published attempt, review and replay use the same input selection digest from the generation manifest.

Before computation, retain the compiled project, selected committed accessions, execution record, explicit comparison pin, and committed [decision-journal head](0013-decision-journal-and-review-basis.md#commit-a-durable-head-over-immutable-entries) with its headers, bodies and sealed bases. Recovery uses a consistent set for the selected point in time; replay opens the pinned inputs, not the live journal. The expected inventory is authoritative: missing or corrupt evidence, decisions, bases, or acquisition receipts cause failure. Financial roots retain inputs and results, not interpreters, packages, copied source, or the repository lock.

### Publish only complete immutable generations

Hold the project-wide writer lock from input capture through publication. Verify the output inventory and bindings and synchronize the complete immutable generation on the same filesystem. Seal the [review report](0013-decision-journal-and-review-basis.md#seal-the-basis-when-appending) against that installed descriptor before atomically replacing the current reference. A certified generation pins the financial input selection, not the invocation witness or report seal. Blocked attempts retain review context instead of publishing partial financial tables. Readers pin one descriptor and verify the retained bytes, inventory, and bindings.

The writer and pinned reader share a 64 MiB limit per generation file. A build that exceeds it fails before publication.

Before reference replacement, failure leaves the old generation selected; a complete installation can survive a failure to seal the report or activate the generation. After replacement but before the reference directory is synchronized, failure means uncertain acknowledgement: the new complete generation may be selected. It does not guarantee rollback. Preserve prior generations and irreplaceable evidence; builds do not garbage-collect them. This contract covers tested local filesystems, not arbitrary network mounts or hardware power loss.

### Make replay and comparison explicit

Verification takes an explicit descriptor pin and requires intact retained inputs, the same published producer and matching selected importer records. Development code cannot substitute, even with a matching version label.

Validate the baseline's bytes, inventory, and schemas, then rebuild from the pinned selection. Compare the validated candidate without writing snapshot files: [financial content](../design/analysis-boundary.md#build-metadata-and-evolution), configured deterministic ledger and summary outputs, and the scoped findings and active guard outcomes in `outcomes.json`. Guard digests and outcomes matter even when the final rows agree. Physical encodings and interactive review evidence do not.

Supported Python and platform differences are reported, not automatically rejected. Source-commit provenance is not a matching requirement. A located failure leaves baseline/current bytes unchanged. Success proves equality in the verifier's observed environment, not every future installation or independent financial correctness.

A summary comparison is explicitly absent or names a prior descriptor. Authenticate its `summary.json` directly against that descriptor and use its ending position quantities. Do not require its manifest, tables, ledger, or earlier comparison. Missing or incompatible comparison data fails; checking the entire prior generation is a separate `verify` operation. The comparison changes the summary, not financial determinations or financial-content identity.

## Consequences

- Recovery no longer needs the original inbox, working project file, checkout, package cache, or old installation. It still needs the saved financial recovery set and an available release that runs in a supported environment.
- Each build computes from captured inputs, even when the selection is unchanged.
- Independent financial checks remain necessary. The [cash proof](../developer/ofx-profile.md) reconciles separate source points but cannot certify complete account coverage.
- Exact historical dependency reconstruction is not promised. A demonstrated archival obligation would require a separate design and supply-chain review.

## Alternatives considered

### Copy a runnable environment or publish a downstream lock recipe

This adds platform, storage, and availability obligations without proving financial equality.

### Add source/build hashes as production identity

This does not enforce once-only publication or authenticate an installation. Hashing mutable development source cannot establish a stable execution.

### Publish files separately or copy across filesystems

A reader could see an incomplete or mixed generation.

### Substitute derived output or scan surviving inputs

This could hide lost evidence and change the expected recovery set.

### Persist derived stage results between commands

The measured rebuild after a reporting-date edit did not benefit, and identical repeats gained little. Revisit only when a representative edit and review workflow shows where persistent reuse materially reduces end-to-end time.

### Compare against current state or replay all prior baselines

The former introduces hidden history dependence; the latter adds unnecessary recursive recovery.

## Related

- [Implemented architecture](../developer/architecture.md)
- [Synthetic cash workflow](../user/quickstart.md)
