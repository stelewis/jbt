---
id: 0001
title: "Correction Identity Across Re-extraction"
status: accepted
date: 2026-08-19
tags: [identity, corrections, durability]
supersedes: null
superseded_by: null
---

## Context

Extracts can be rebuilt; a person's corrections cannot. A change to an importer must not silently move an override to another record or make it disappear. File offsets in generated extracts are unstable, while a hash of all extracted fields changes when an importer improves its parsing.

An account, date, and amount are not enough to identify a source record. Two files can contain the same payment, two identical payments can occur in one file, and a source-supplied ID can be reused. A key that merely *usually* distinguishes records is not safe for corrections. Nor is a successful build evidence that an old correction still means the same thing.

## Decision

### Source anchors and reviewed facts

A source occurrence is anchored by committed bytes, retained source namespace, section, and stable locator. The locator must distinguish repeated records, including records with identical financial fields; an importer must not fabricate a unique source ID or use its own extract row order as evidence of source order. A source ordinal is scoped to the artifact and follows source order, not sorting introduced by an importer. Source account context and genuinely source-supplied identifiers can help disambiguate, but reused institution IDs are not globally unique. [ADR 0008](0008-canonical-economic-identity.md) defines the separate canonical economic identity and its survival when supporting evidence changes.

Neither a declared commodity or rendered account name nor normalized payee, description, memo, or category is part of the source anchor. Reclassifying an instrument, renaming a rendered account, or fixing merchant whitespace must not re-identify the evidence. Two exports containing the same event still have distinct evidence anchors; a declared source-key family or reviewed identity decision establishes their correspondence and canonical anchor. Unresolved duplicate or overlapping financial events block publication rather than receiving invented identities.

Each record-targeted override (stored in Git-tracked, append-only override files under [ADR 0012](0012-local-vault-and-guarded-corrections.md)) carries its target identity and an expected-facts guard capturing the original source-derived facts the author reviewed. Before applying it, the build verifies both that the target resolves **exactly once** and that the expected facts still describe that target. A key hit with conflicting facts is as serious as a key miss: a key alone must never attach an old decision to a newly interpreted record. A description that happens to match another record is a diagnostic candidate, **not** permission to apply the override.

The reviewed facts include the relevant date, signed amount, commodity, and source description (plus any additional discriminants required by a specific override type). A sign-convention fix can leave an artifact locator unchanged while reversing the record's meaning: this must fail the expected-facts check, not pass because the key survived. Conversely, an absolute-amount match may help the reviewer find a candidate but cannot authorize a transfer of judgement.

### Guard evaluation

Guards evaluate against the target's pre-override source-derived facts so an assignment never invalidates its own guard merely because its rendered output differs from the source text. A missing target, an ambiguous target, or a changed expected fact fails the guard explicitly and surfaces the override as stale for operator review. Neither retirement redirects nor similar records repair a failed guard.

### Explicit rebinding and retained history

When parsing or source boundaries change, a failed guard blocks publication and surfaces a stale-override review item naming the override, target ID, and failure reason. The human chooses whether to record a new override or remove/supersede the stale entry in Git, producing a reviewable diff.

A build never rewrites or silently drops an override on disk. Generated extracts and outputs are rebuilt from retained inputs, not migrated. Standing configuration (`jbt.toml`) and rules (`rules.toml`) own ongoing policy; append-only override files (`corrections.json`, `transfers.json`) own record-targeted decisions.

## Consequences

Identity and matching need tests for repeated identical records, reused source IDs, overlapping artifacts, parsing changes, and changed reviewed facts despite a key hit. Some importer changes require manual review even when a candidate looks obvious. That cost is preferable to attaching a correction to a different financial event.

Correction durability depends on committed evidence and Git-versioned overrides, not on which builds happened to run first.

## Alternatives considered

### Keys from normalized extracted fields

Rejected: routine parsing changes orphan corrections, and a changed key can collide with another record.

### Automatic fallback to a match specification

Rejected: matching another record by similar facts silently transfers an irreplaceable human decision.

### Persisted first-seen surrogate IDs or generated-file positions

Rejected: these depend on build history or regenerate when the extract changes.

### Warn about an orphan and continue

Rejected: a successful build that silently reverts a reviewed financial decision defeats the purpose of preserving human overrides.

## Related

- [Booking and lot identity](0003-booking-and-lot-identity.md)
- [Lot-selection rebinding](0004-lot-selection-rebinding.md)
- [Local vault custody, atomic publication, and guarded corrections](0012-local-vault-and-guarded-corrections.md)
