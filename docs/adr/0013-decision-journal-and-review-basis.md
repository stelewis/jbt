---
id: 0013
title: "Decision Journal and Pinned Review Basis"
status: accepted
date: 2026-10-09
tags: [decisions, corrections, review, durability]
supersedes: null
superseded_by: null
---

## Context

Reviewed decisions must survive source replacement, software reinterpretation, and rebuilds. Editing generated rows loses those decisions; storing corrections inside standing project declarations makes commands rewrite a different class of input. A build that stops at its first reviewable conflict also prevents the user from seeing the other decisions needed to obtain a complete record.

A failed build cannot publish partial financial tables without weakening the publication contract. It nevertheless needs a retained interpretation that the user can inspect and correct. A published generation is insufficient as the review basis when newly interpreted evidence blocks publication.

Guarding final output rows is also wrong: an assignment can change the very field whose old value authorized it. Applicability must be established before the decision takes effect, not inferred from its eventual output.

## Decision

### Separate standing policy from reviewed decisions

Standing declarations and configuration own accounts, bindings, rules, authority, rendering, and transit positions. One append-only decision journal owns decisions about particular records. The [decision-body contract](../design/decision-bodies.md) defines the variants and their owning stages.

Each entry records a decision, supersedes a prior entry of the same variant, or retracts a prior entry. Changing variant requires retraction and a new record. Supersession and retraction retain the complete earlier entry; they do not edit it. Active decisions are derived from the retained entries, never from a mutable status database.

Recording a decision establishes its logical position from its first journal sequence. Supersession replaces the active revision at that original position; it does not move the decision behind its dependents. Retraction disables it. To change the position, retract it and record a new decision with a new key.

Journal entries use stable, entity-qualified declaration keys and immutable declaration revisions. They publish as declarations with journal custody, not a second identity namespace. An entry retains its reason and the attempt against which it was reviewed. That attempt is lineage, not an applicability condition.

### Commit a durable head over immutable entries

Entries form one ordered chain per financial root. Each carries its sequence and previous-entry digest. Append under the project-wide writer lock: write and synchronize the immutable entry, then atomically replace and synchronize the head reference naming its sequence and digest. Head replacement is the commit point.

Before that replacement, the old head remains authoritative. An entry beyond the head is an explicitly reported, uncommitted append and is never applied automatically. After replacement but before durability acknowledgement, failure is uncertain acknowledgement, not guaranteed rollback.

Record initialization durably establishes the empty journal before installing the record. Builds validate the live chain and pin its committed head. A missing journal, head, or committed entry fails capture; a build or decision command never initializes or repairs it.

Verification replays the baseline's pinned head, not the live head. Later entries cannot alter that historical replay. Financial roots retain the immutable entries needed by their captured selections; builds do not garbage-collect them.

### Evaluate guards at the decision boundary

Fold active decisions in first-record order within their owning stages, using each key's active revision. Identity and statement revision execute in merge before assignment and split in enrich. Transfers and evidence links belong in link, and qualification outside financial mutation.

A variant and target kind have a contract-defined guard profile. It covers the reviewed facts required by [ADR 0001](0001-correction-identity.md), plus the structural context on which the decision depends. The profile cannot be weakened by choosing an arbitrary subset of fields.

Evaluate the profile against the state immediately before its entry applies. Facts may come from upstream stages or earlier active entries in the same stage; they cannot depend on a later stage or the entry's own output. This permits a later decision to guard an earlier assignment's result without making either depend on final booking.

The [decision-body contract](../design/decision-bodies.md#guard-profiles) defines the guard outcomes and the receipt evidence needed to reconstruct them.

Superseding an earlier entry reconstructs the active fold and re-evaluates its dependents. For example, a split into child amounts 40 and 60 followed by a category assignment guarding the first child's amount 40 stays applicable when that split is superseded with identical values. Changing the split to 45 and 55 makes the dependent guard `changed`, not `missing`: the replacement split still precedes its child assignment. Two active assignments to one field are a conflict, not last-writer-wins. A failed guard blocks publication, never redirects to a retired successor or a similar record, and cannot be waived.

Publication rejects blocking guard outcomes and checks projected decision-order edges against the sealed bodies. Independent review verification checks receipts against retained entries and their bases. Neither re-evaluates a guard against final rows: a category assignment guarded against an unclassified leg can produce a classified leg without invalidating its own receipt.

### Seal the basis when appending

Review reads a sealed attempt report and digest-bound evidence without rerunning the project. For a published attempt, row context comes from the attempt's pinned generation, not `current`. A blocked attempt retains only the provisional rows needed to inspect it or append a decision; it does not publish a partial generation. If execution stops before interpretation, the report contains the located failure and any completed checks.

Append requires the journal head in the attempt report to match its retained input selection and, under the writer lock, the live head. Recording or superseding a decision seals the selected facts by digest in the body before committing the new head. Retraction names an active entry directly. Once committed, the body and sealed basis are financial inputs; the attempt ID is lineage, not a replay dependency. A content digest is not an approval signature.

New decisions select from the end of their stage. Supersession reconstructs pre-entry state from target receipts and sparse reverse changes, so it can retarget within that state without using its prior output or facts introduced later. If a reviewed fact is unavailable, append fails.

If the report or material evidence is unavailable, build again for a new attempt. A rebuild can restore review evidence only by regenerating the exact content for its digest; it cannot replace journal inputs. [Financial replay](0012-retained-local-execution.md#make-replay-and-comparison-explicit) does not require the attempt's report or review evidence.

## Consequences

- A blocked interpretation remains inspectable without publishing an uncertified financial generation.
- Unchanged reviewed facts permit an entry to apply across attempts; changed sources or superseded prerequisites produce reviewable guard failures.
- Recovery needs the pinned journal head, committed headers, bodies and sealed bases, alongside evidence and standing declarations.
- Independent readers can verify the inspected attempt's receipts against sealed decisions and pre-entry candidates rather than inferring them from final field provenance.
- Review commands must expose unavailable facts and distinguish proposed correspondence from an authorized decision.

## Alternatives considered

### Corrections inside an editable project file

Commands would rewrite standing policy, and retraction or supersession could erase reviewed history. Journal custody separates those responsibilities.

### Check guards against final rows

An assignment can invalidate its own check, while a later entry can conceal a changed prerequisite. Pre-entry receipts preserve the actual applicability decision.

### Move a superseded decision to the latest append position

An unchanged split would move behind existing child assignments and make their targets appear missing. Logical position belongs to the decision key; the append sequence belongs to its immutable history.

### Detect partial restores by scanning historical attempts

Recovery requires a consistent recovery set for the selected point in time. Restoring only the journal from an older, internally valid copy is unsupported. Detecting that case would make ordinary builds and decisions depend on the availability of unrelated historical attempts. They do not scan those attempts or keep a second journal head.

### Publish partial or uncertified generations for review

This conflates diagnostics with the financial table and baseline contracts. A separate immutable report retains reviewable interpretations while generations remain complete.

### Re-resolve inputs when recording a correction

The new guard could describe facts the user never reviewed. A pinned attempt makes the review basis explicit and reproducible.

## Related

- [Correction identity](0001-correction-identity.md)
- [Canonical economic identity](0008-canonical-economic-identity.md)
- [Local publication and checked replay](0012-retained-local-execution.md)
