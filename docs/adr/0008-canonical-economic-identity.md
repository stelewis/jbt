---
id: 0008
title: "Canonical Economic Identity from Retained Anchors"
status: accepted
date: 2026-09-28
tags: [identity, merge, corrections]
supersedes: null
superseded_by: null
---

## Context

A source occurrence identifies evidence, not the event it describes. Hashing all confirming observations changes an event's identity when another statement arrives. Selecting the smallest current anchor has the same defect; remembering the first generated ID makes clean reconstruction depend on build history.

## Decision

Economic identity has one retained anchor, independent of which source supplies authoritative facts. An importer-declared source key defaults to an economic anchor of retained source namespace, source-account section, key domain, and source key. The key domain documents uniqueness within that section. An acquired occurrence anchor instead contains source blob identity, retained source namespace, source-account section, and format-qualified source locator. These anchors identify different things: repeated downloads can contain distinct acquired occurrences of one source-keyed event. Keyless events default to acquired occurrence anchors. An authored anchor is a stable authored-record ID, not its revision digest.

The namespace identifies a reviewed source binding context independently of model account names and accession attempts; the same bytes can have distinct genuine contexts, while repeated acquisition in one context does not multiply occurrences. Sections use stated account context, not response order or the resolved model account. A stable event key distinguishes economic components from the same anchor, such as a failed attempt and its paid fee. Canonical IDs are domain-separated SHA-256 hashes of the entity ID, record kind, anchor tuple, and event key under the versioned identity schema. Source-key anchor framing is `("source_key", source scope, section, key domain, key)`, distinct from acquired and authored framing. Descriptions, amounts, current dates, display names, and observation-set membership never enter the tuple.


Compatible observations with the same scoped key and event key support one event. Distinct keys remain distinct even when all other facts are identical. An [explicit source revision](0013-source-overlap-authority-and-revision.md) preserves the original anchor. For example, if the bank replaces A with B and then B with C, the event still has A's identity but carries C's facts. A correction expecting A's original amount must still pass its guard.

Leg IDs derive from the canonical event and a stable semantic leg key. A source discriminator distinguishes repeated roles; generated child keys derive from the parent and an explicit rule/correction output key. Neither serialization indexes nor matched-lot order identify legs. Lot roots derive from the canonical acquisition/opening leg and its stable origin key; successor branches additionally name the determining event and output role. Changes to these discriminants require explicit identity review.

Position and pool IDs are explicitly authored stable identifiers. Their published rows must name the same ID as their owning declaration payload. Renaming a declaration key or display label does not re-identify the holding or pool; changing the declared ID is an explicit identity change, not an automatic consequence of hashing revised content. Authors can refer to these IDs without precomputing generated model values. Event, leg, and lot identities retain their canonical derivation rules.

## Consequences

The same retained inputs reproduce the same identity without a first-seen database. Changing importer key or locator semantics can invalidate existing corrections. Do not redirect them by similarity. [Manual merges and occurrence splits](../developer/deferred-scope.md) need evidence beyond the conflicting downloads.

## Alternatives considered

### Hash all members or choose their minimum

Adding evidence can re-identify an unchanged event.

### Persist generated first-seen IDs

This introduces hidden input and build-order dependence.

### Require membership decisions for every keyed download

This asks a person to confirm what the source already establishes on every download. Scoped keys retain identity without treating conflicting facts as resolved.

### Require authors to precompute position and pool hashes

This makes ordinary declarations depend on generated identifiers before their references can be authored. Explicit declared IDs provide the same stable referential boundary without coupling authoring to the identity encoder or treating declaration-key changes as holding changes.

## Related

- [Correction identity](0001-correction-identity.md)
- [Event participation and replay](0009-event-participation-and-replay.md)
