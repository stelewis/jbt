---
title: Project authoring workflows
date_created: 2026-11-30
---

# Project authoring workflows

Evidence can be accepted before it supports an opening or a calculation. Adoption establishes where the model begins; publication establishes what the selected inputs can support. Neither changes what the provider reported. The [quickstart](../user/quickstart.md) shows the checking, card and brokerage workflows.

## Working inputs and sealed builds

The working record has three JSON documents. Commands and direct editing use the same inputs; the build lowers them to sealed execution declarations, not another live authoring format.

| Input | Authority |
| --- | --- |
| `record.json` | Command-managed record, account and instrument IDs, display names, confirmed bindings and scoped aliases, and accepted receipt sections. Names, tickers and paths are not identity keys. Custody owns the original bytes, provenance and importer or archive-only choice. |
| `policy.json` | Account basis, cash denominations, coverage, holding measurement and booking policy. Optional [categories and standing rules](../user/classification.md) classify boundary postings. Optional [Beancount mappings](../user/quickstart.md#publish-a-beancount-ledger) change the requested output, not the booked record. |
| `facts.json` | Adoption, opening lots, documented corporate actions and requested comparisons. Evidence references name retained receipts and preview coordinates, not inbox paths. The correction journal owns guarded decisions about particular records. |

Intake retains bytes before extraction. Acceptance resolves each previewed section to a named account or explicit exclusion. Under one writer lock it verifies the preview against the extract, bindings and accepted sections, then saves bindings and receipt selection together. Explicit intake can accept already confirmed bindings. A failed parse or archive-only choice leaves recoverable bytes without expanding the build. Selection is per receipt and section for both model and source checks, even when two receipts share a provider section.

Each build fixes its reporting horizon, accepted sections and declarations. Later edits affect a new build, not the inputs to historical verification. Back up the working documents to resume authoring; replay preserves their financial meaning, not their editable form.

## Openings and cost

An adoption boundary is not the account's actual opening date or the start of expected coverage. Use the independent reported point at the boundary, before the first included movement. An observed opening names `receipt`, `section`, `locator` and `observation`; the amount comes from the extract. A manual opening can instead use `{"instrument": null, "amount": "0.00", "evidence": "Opening confirmation"}` with an archive-only receipt. Use `null` for cash or the stable instrument ID for a holding. This seeds the model, not the source comparison.

An opening lot must independently support cost and agree with the opened units. The example is an entry in `facts`, using the IDs returned by the account and instrument commands:

```json
{
  "kind": "opening_lot",
  "id": "prior-fill",
  "account": "<brokerage account ID>",
  "instrument": "<instrument ID>",
  "acquired": "2025-10-06",
  "units": "2",
  "currency": "USD",
  "principal": "20.00",
  "fees": [{"kind": "commission", "amount": "2.00"}],
  "evidence": "prior-fill-confirmation"
}
```

An observed quantity can be used without declaring cost. For a cost-tracked position, missing lot evidence leaves basis unknown; a reduction requiring it blocks publication. Do not substitute market value, zero, or a broker's aggregate cost for lot evidence. See [corporate actions and pooled holdings](../user/inventory.md) for recording a notice and choosing a pool's book currency. Use the broker importer for executions: a documented action is not a way to enter a replacement for an unsupported source row.

## Independent reconciliation

A comparison names its `id`, `kind` (`source` or `model`), `required`, `account`, target, and half-open `start` and `end`. Use `instrument` for a holding, `instrument: null` for operating cash, or `currency` instead of `instrument` for a specified cash denomination. Points name `receipt`, `section` and `locator`; movements select a `part_key` or explicit locators. For bundled brokerage reports, select the closing report's movement part. Any selected cash opening must come from the same report; a compatible prior close can supply a holdings opening.

The source check uses reported points and source membership; the model check uses projected postings on the same basis. A model check can use a proven model opening when no independent opening point is pinned. Missing evidence makes a dependent comparison unavailable, not zero. Neither a balance inferred from closing less movements nor a rolling download's search window proves independent opening evidence or complete coverage. See the [Flex profile](../user/ibkr-flex.md) for its specific basis, missing-close and revision rules.

A required comparison must pass regardless of rendering. Review backlog, due coverage and reconciliation are separate statuses. Unsupported selected revisions, ambiguous economic order, invalid arithmetic and inapplicable corrections block publication rather than changing the last valid generation.
