# From individual records to household reports

`jbt` builds one entity's economic record. A household report is a view of independent records, not another ledger to maintain. The examples below describe how to build that view downstream; `jbt build` does not consolidate workspaces.

## Which decisions belong where?

Ask whether every output needs the same decision to describe the same economic event. If so, make it once in `jbt`. If the answer can change with the audience, reporting scope or tax rules while the economic record stays the same, it belongs downstream.

| `jbt` builds and checks | Downstream analysis determines |
| --- | --- |
| Account and transaction identities, revisions and corrections | Which entities and accounts to include and which feeds describe the same account |
| Classification and transfer links within a workspace | Which payments between entities are internal to the report |
| Economic lot or pool allocations, fees, corporate actions and disposals | Ownership shares, tax attribution and any jurisdiction-specific matching |
| Position movements, balance reconciliation and observed prices | Net worth, FX conversion, performance and whether the evidence is sufficient for the report |

Use the [published Parquet tables](../developer/outputs.md), not a parsed ledger, internal Python types or another person's vault. Analysis can sum booked changes to find units held on a date. It must not choose the lots again. [ADR 0007](../adr/0007-derivation-placement.md) distinguishes reusable calculations from report-specific policy.

## One workspace per entity

Keep a separate [workspace](./project-topology.md) for each natural or legal person whose record you manage. A partner joining or leaving a household changes report membership, not the identity or history of either person. A tax filing group may include different people or cover different dates.

For example, link a payment from your checking account to your credit card in your workspace. If you pay your partner, each workspace records its own side. A household report covering both accounts can match the two sides and exclude the payment from external income and spending. A report covering only your account still shows money leaving it.

Keep membership, account mappings, transfer matches, ownership shares and reporting policies under version control with the analysis project. Record when they apply. Missing report inputs can block or qualify that report without invalidating an otherwise sound individual build.

## Joint accounts: which feed counts, and who owns what?

Alice and Bob both hold title to a savings account. Their statements each show USD 100 opening, USD 10 interest and USD 110 closing. Each may retain the evidence and reconcile the **full USD 110** independently.

| Question | Decision for this example |
| --- | --- |
| Which record supplies the figures? | Map both local accounts to the same bank account. Select Alice's feed for this period and balance basis. |
| What does the household count? | USD 110 of savings and USD 10 of interest, each counted once. Bob's copy is a check, not another asset. |
| What belongs to each person? | If the declared beneficial shares are 60/40, an ownership report attributes USD 66 to Alice and USD 44 to Bob. Neither statement balance changes. |
| Who reports the interest for tax? | Apply the relevant tax rules and declarations. Neither the selected feed nor joint title alone answers this. |

Select one authoritative feed per shared account, period and basis. Compare like with like: a posted balance and an available balance can legitimately differ. If Ben's statement instead shows USD 111 for the same closing date and basis, resolve the disagreement before consolidating. Choosing Alice's feed does not settle it. [ADR 0006](../adr/0006-multi-entity-consolidation.md) explains the decision; the [acceptance cases](./acceptance.md#shared-ownership-and-authority) cover transfers and changes of feed.

## Other reporting decisions

- **Cash flow.** Select recognized movements within an explicit account perimeter. Opening positions, internal transfers, non-cash book results and rounding legs are not spending or income. Group by currency unless an explicit conversion policy applies.
- **Valuation.** Align holdings, liabilities, prices and FX rates at compatible civil boundaries. State the staleness policy and surface missing prices instead of assigning zero value.
- **Performance.** Distinguish nominal gain from return. A money-weighted or time-weighted return needs a policy for external flows, acquisition fees and disposal fees.
- **Corporate actions.** Replay booked changes rather than applying a ratio twice. A split changes units without doubling value; a spinoff can allocate cost across instruments. Resolve [disposal unit semantics](../developer/deferred-scope.md) before treating a cash payment as a sale of the predecessor units.
- **Tax.** Jurisdictional models own elections, holding periods, wash sales and rematching. Establish that the published facts distinguish the required histories before implementing a rule; do not silently substitute economic booking for tax matching.

The [delivery plan](../plans/delivery.md) sequences these consumers. Extend the published contract only when the first dependent workflow demonstrates a missing distinction.
