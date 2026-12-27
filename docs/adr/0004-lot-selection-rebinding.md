---
id: 0004
title: "Lot-Selection Correction Rebinding"
status: accepted
date: 2026-08-19
tags: [corrections, booking, lots, durability]
supersedes: null
superseded_by: null
---

## Context

Buying one share for 10 and another for 20 leaves two possible costs for a sale at 30. Choosing a different lot changes the gain from 20 to 10 without changing the cash movement. An earlier sale, transfer or split can change which lots are still available.

## Decision

Resolve transaction corrections first. Then check broker evidence against the inventory available at the reduction, using the [booking rules](0003-booking-and-lot-identity.md#selection-and-basis-methods). Never redirect an unavailable match to a plausible alternative.

[Manual lot selection is deferred](../developer/deferred-scope.md). If a separate confirmation eventually justifies an override, it must identify the reduction, position, origin, successor branch where relevant, and quantity. Recheck those facts against rebuilt inventory. A literal quantity does not automatically quadruple after a four-for-one split.

## Consequences

An unchanged disposal can fail after an upstream correction. This is preferable to silently assigning a different basis. A transaction guard alone cannot establish that a lot is still open.

## Alternatives considered

### Select by adjusted cost or acquisition date

Rejected: fees change cost, multiple lots share dates, and actions can transform both.

### Fall back to a declared method after a selection fails

Rejected: a default policy can consume a different origin from the one the broker identified.

## Related

- [Correction identity](0001-correction-identity.md)
- [Booking and lot identity](0003-booking-and-lot-identity.md)
- [Corporate actions](0005-corporate-actions.md)
