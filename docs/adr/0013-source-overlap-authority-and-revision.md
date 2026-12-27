---
id: 0013
title: "Source Overlap, Authority, and Revision"
status: accepted
date: 2026-10-10
tags: [identity, sources, authority, participation]
supersedes: null
superseded_by: null
---

## Context

Two downloads can describe the same purchase, two different purchases or a correction to a purchase. Neither arrival order nor equal amounts distinguish these cases.

## Decision

### Resolve explicit revisions before comparing facts

Use the [scoped source key and event component](0008-canonical-economic-identity.md) to group observations. Follow source-stated row replacements back to the original key, even if the original download is absent. Repeated copies of the same correction confirm it; branches and cycles block. A deletion retracts the event. A refund with its own key is a separate event and leaves the purchase intact.

Recognized observations take precedence over pending observations in the same family. Conflicting facts among the remaining candidates block rather than selecting by file order. Disappearance from a later window establishes neither cancellation nor deletion.

### Block unresolved overlap

Across downloads bound to one account, keys compare only within their source namespace. If either recognized row is keyless or the namespaces differ, check whether each row falls inside the other's movement interval. For identical source bytes, compare section and locator instead. An event already represented in a download cannot also account for a second row there.

An unresolved pair blocks publication. If only one row is keyed, the keyless row is ambiguous; otherwise both are. Retain the source occurrences for diagnosis.

## Consequences

Movement intervals can help detect overlap without proving statement completeness. Coverage and each extract's balance equation are independent checks. Neither an overlapping statement nor a change in its balance grants authority to supersede other evidence. [Statement replacement and competing feed authority](../developer/deferred-scope.md) require a concrete provider workflow.

## Alternatives considered

### Let the latest download win

Arrival order is custody, not financial authority, and makes replay depend on acquisition history rather than evidence.

### Replace whole envelopes

This discards parallel bases and out-of-scope movements, and can hide a genuine later reversal.

### Merge similar transactions automatically

Two purchases at the same shop on the same day can have identical amounts. Similarity cannot establish that one is a duplicate.

## Related

- [Canonical economic identity](0008-canonical-economic-identity.md)
- [Local vault custody, staged publication, and guarded corrections](0012-local-vault-and-guarded-corrections.md)
- [Target architecture](../design/target-architecture.md)
