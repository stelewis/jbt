# Downstream analysis

The [published outputs](../developer/outputs.md) are the boundary between the financial build and downstream models. Consumers use booked facts without rerunning booking, parsing the ledger or reading a private vault. A report's policy cannot change an entity's financial record.

## Consolidation and consumer declarations

Build each entity independently. A household or filing group defines its reporting perimeter, account correspondence and internal flows downstream. Shared legal title, beneficial ownership and tax attribution are separate relationships.

Under [ADR 0006](../adr/0006-multi-entity-consolidation.md), a consolidated consumer selects one authoritative feed per shared account, period and basis. Two feeds reporting the same deposit must not double the household balance. Selecting a feed cannot waive contradictory quantities, amounts or dates. Surface conflicts and missing coverage before consolidating.

## Analysis report semantics

- **Cash flow.** Select recognized movements within an explicit account perimeter. Opening positions, internal transfers, non-cash book results and rounding legs are not spending or income. Group by currency unless an explicit conversion policy applies.
- **Valuation.** Align holdings, liabilities, prices and FX rates at compatible civil boundaries. State the staleness policy and surface missing prices instead of assigning zero value.
- **Performance.** Distinguish nominal gain from return. A money-weighted or time-weighted return needs a policy for external flows, acquisition fees and disposal fees.
- **Corporate actions.** Replay booked changes rather than applying a ratio twice. A split changes units without doubling value; a spinoff can allocate cost across instruments. Resolve [disposal unit semantics](../developer/deferred-scope.md) before treating a cash payment as a sale of the predecessor units.
- **Tax.** Jurisdictional models own elections, holding periods, wash sales and rematching. Establish that the published facts distinguish the required histories before implementing a rule; do not silently substitute economic booking for tax matching.

The [delivery plan](../plans/delivery.md) sequences these consumers. Extend the published contract only when the first dependent workflow demonstrates a missing distinction.
