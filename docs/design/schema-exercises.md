# Schema Handoff Exercises

These synthetic exercises test whether an independent implementer can carry the [acceptance histories](./acceptance.md) through the [tables](./analysis-boundary.md) and [declaration payloads](./declarations.md). Use projections for contracts with a producing workflow. Future-only histories preserve equations, unresolved choices and counterexamples without specifying a production schema.

IDs below are readable aliases for generated IDs, all within entity `E`. Published rows use canonical IDs and exact revision digests. Table projections omit only unrelated descriptive/date/provenance columns, which the fixture must populate from its synthetic evidence. They do not define relaxed table schemas. Decimal notation in tables expands to normalized `N` with null source scale unless precision is explicitly stated. Every example uses recognized events unless specified otherwise; null and zero are never interchangeable.

## One brokerage account, several relationships

Account `broker` is the single statement/coverage boundary. It contains three positions, and category `fees` is separate:

| Table | ID | Required distinguishing values |
| --- | --- | --- |
| `accounts` | broker | institution Synthetic Broker; statements expected monthly; coverage start 2026-01-01; civil zone Etc/UTC |
| `positions` | shares | account broker; Q; claim against custodian X; cost/individual; general |
| `positions` | cash | account broker; USD; claim against X; quantity/quantity; general |
| `positions` | debt | account broker; USD; claim against lender Y; quantity/quantity; general |
| `categories` | fees | name Brokerage fees; type expense; parent null |
| `categories` | opening | name Opening equity; type equity; parent null |

An opening event initializes 10 Q with principal 50, cash +100 USD, and debt -40 USD. Its book weights are +50, +100, -40, and -110 opening equity in USD. The Q root has an opening allocation and evidence of original acquisition; quantity-only cash/debt have no cost lots. One subsequent event charges 3 USD:

| Posting | Kind | Account | Position | Category | Commodity | Amount | Role |
| --- | --- | --- | --- | --- | --- | --- | --- |
| fee-cash | position | broker | cash | null | USD | -3 | cash |
| fee-expense | boundary | null | null | fees | USD | +3 | fee |

The fee's weights are -3 consideration and +3 expense. A position assertion measures cash 97 and debt -40 separately; an account-net USD assertion measures 57 and says nothing about either gross relationship. Shares remain 10 Q; they cannot be added to 57 USD without a valuation. Render shares/cash under Assets, debt under Liabilities, and fees under Expenses without creating four institutional accounts.

Reject a boundary leg with `account_id=broker`, a position leg with a category, a position whose account differs from its posting, and a category used as an assertion account. Null fee category is an explicitly unclassified working record; a categorized report fails rather than silently classifying it.

## Pool contribution, consumption, and transfer

Use cost-measured pooled positions `AP` in account A and `BP` in B, both for Q. Pools P and P2 use USD. Root lots L1 and L2 retain original acquisition evidence and dates; all fees are known zero. The applicable booking policy is `AVERAGE`, and fee attribution is explicitly `pro_rata_units` with expensed acquisition treatment and two-decimal half-even rounding. Acquisition/entry operations are atomic: a temporary origin in AP is emptied into P in the same step.

| Step / sequence | Event | Operation | Posting amounts |
| --- | --- | --- | --- |
| s1 / 0 | buy1 | pool_entry | q1: +10 Q in AP; cash1: -100 USD |
| s2 / 1 | buy2 | pool_entry | q2: +20 Q in AP; cash2: -260 USD |
| s3 / 2 | sell | reduction | q3: -12 Q in AP; cash3: +180 USD; result3: -36 USD boundary book_result |
| s4 / 3 | move | transfer | q4a: -6 Q in AP; q4b: +6 Q in BP |

Cash legs refer to separate quantity-only USD positions. Result3 refers to an income category and is not a receipt. The exact allocation and change rows are:

| Allocation / kind / step | Change | Role | Posting | Position | Lot | Pool | Units delta | Principal delta |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| a1 / acquisition / s1 | c1 | target | q1 | AP | L1 | null | +10 | +100 |
| e1 / pool_entry / s1 | c2 | source | q1 | AP | L1 | null | -10 | -100 |
| e1 / pool_entry / s1 | c3 | target | q1 | AP | null | P | +10 | +100 |
| a2 / acquisition / s2 | c4 | target | q2 | AP | L2 | null | +20 | +260 |
| e2 / pool_entry / s2 | c5 | source | q2 | AP | L2 | null | -20 | -260 |
| e2 / pool_entry / s2 | c6 | target | q2 | AP | null | P | +20 | +260 |
| r / reduction / s3 | c7 | source | q3 | AP | null | P | -12 | -144 |
| t / transfer / s4 | c8 | source | q4a | AP | null | P | -6 | -72 |
| t / transfer / s4 | c9 | target | q4b | BP | null | P2 | +6 | +72 |

Every change has `capitalized_fee_delta=0` and `expensed_fee_delta=0`. Allocation `method_declaration_id` names the applicable policy revision and `action_id` is null. Each allocation has at most one source; each posting's change-unit sum equals its Q amount. L1 and L2 have zero held balances after their entry steps, but their contribution edges remain.

Disposal D has `allocation_id=r`, `proceeds_total=180`, `proceeds_commodity_id=USD`, `disposal_fees_total=0`, and the fee-policy revision. It has no acquisition-origin field. Selling 12 of 30 consumes `360 * 12 / 30 = 144`; the sale weights are -144 principal, +180 consideration, -36 book result. After the sale P is 18/216; after transfer P is 12/144 and P2 is 6/72. No disposal exists for t. A transfer link names q4a as outgoing and q4b as incoming; the allocation, not the link, supplies the basis.

An independent reader adds these deltas in step order and traverses e1/e2/t for contributor lineage. It cannot report that the sale consumed L1 rather than L2. Reject a source change naming both lot and pool, a fictitious root for P, a component mismatch at transfer, and a contributor left held at a completed pool-entry step. Independently rematching original acquisitions for tax remains possible without rewriting D.

## Participation, source status, and precedence

### Source statuses are observations, not review flags

The registry for source scope `card` maps tokens `AUTH` to pending and `POSTED` to recognized for event key `purchase`. Scope `chain` maps `FAILED` to cancelled for key `attempt` and `FEE_PAID` to recognized for key `fee`. All four tokens remain text observations:

| Observation | Target table/key | Field / kind / value type | Text | Source record |
| --- | --- | --- | --- | --- |
| o1 | transactions / `["purchase"]` | source.status / source_status / text | AUTH | sr-auth |
| o2 | transactions / `["purchase"]` | source.status / source_status / text | POSTED | sr-posted |
| o3 | transactions / `["attempt"]` | source.status / source_status / text | FAILED | sr-attempt |
| o4 | transactions / `["network-fee"]` | source.status / source_status / text | FEE_PAID | sr-fee |

Decimal/date payloads, commodity, and declaration evidence are null in these observation rows. An identity declaration retains sr-auth as the purchase anchor and admits sr-posted even if its external ID changed. Source authority selects recognized participation, with provenance to o2's source and mapping. The final purchase has one set of recognized financial legs, not both authorization and posting effects. Its pending-only earlier snapshot had inspectable legs with null step and no weights/allocations.

The failed attempt remains cancelled with no financial determinations. A separate recognized fee event credits a token position by -1 and debits an expense boundary by +1. Lifecycle link F contains transaction predecessor `attempt` and posting fee `paid-fee`; it needs no invented successful successor. Review state `ignored` cannot remove that fee.

An authoritative complete replacement retracting the purchase leaves its identity/evidence addressable but removes its steps on replay. A later reversal instead has a new recognized event, opposite movements, and a predecessor/successor lifecycle link; it does not erase the original. A disappearing partial rolling record proves neither outcome. Unknown token `POSTED?`, a status from the wrong source scope, or a recognized canonical state with only an unsupported mapping fails participation resolution, not silently defaults to pending.

### Noncommutative same-day operations

Start with L holding ten Q/principal 100 at step `opening`. A same-day split and purchase of five Q/principal 60 share the date 2026-03-02 but have no comparable source instant. A reviewed `order` journal entry chooses split before purchase. Its sealed body names the two step IDs (`before: split`, `after: buy`), their entity, and the retained review basis. The basis seals both recognized operations, including the reviewed action terms and purchase quantity, rather than a user-supplied mask or sequence rank.

The active journal revision supplies the declaration on the decision edge:

| Dependency before | After | Kind | Declaration |
| --- | --- | --- | --- |
| opening | split | causality | null |
| split | buy | decision | order-v1 |

Published sequences are opening 0, split 1, buy 2; split's `step_key` is `apply-split` and buy's is `acquire`. The split removes ten/adds twenty Q under the same root and unchanged principal; the new acquisition adds five. Result: 25 Q/principal 160. The opposite evidenced order gives 30 Q/principal 160. Missing order therefore fails; IDs or row indices cannot decide it. Adding buy→split creates a cycle and fails. A source-sequence edge is valid only with same-domain sequence observations and provenance. An unrelated independent cash event can use stable-ID tie-breaking after a recorded commutativity check; inserting it can change sequence indices, not step IDs.

## Deferred financial histories

These are hand calculations, not payload templates. Before implementing one, identify the source facts and the reader or decision that depends on the distinction. An absent price, contract term, fee allocation, or status is not zero. Unsupported economic activity is not a successful empty extract.

### Options and adjusted delivery

Open a long adjusted call for 2 USD, write a put for 3, and buy another call for 4. Opening cash is −3. The last call expires with no cash: the 4 of principal is consumed as a loss. Under a policy carrying premiums into delivered shares:

| Event | Cash and delivery | Result |
| --- | --- | --- |
| Exercise adjusted call | Pay 50 USD; receive ten shares and 1 USD | Ten shares carry `2 + 50 − 1 = 51` USD |
| Assignment of written put | Pay 50 USD; receive ten shares | Ten shares carry `50 − 3 = 47` USD |

All options close. Ending cash is −102 USD; twenty shares carry 98 USD, and expense from expiry is 4 USD. Reject a full close leaving part of the call premium behind, treating assignment as a second premium receipt, or delivering stock on expiry without exercise evidence. Premium capitalization is a policy choice. Rights, adjusted deliverables and exercise windows must come from the contract (expiry only, a stated start, or specific exercise dates); dates outside the contract cannot authorize exercise.

### Final settlement, collateral and funding

For one long linear contract with multiplier 10, entry at 100, final variation at 103 and close at 105 pay 30 then 20. The original 100 remains evidence but cannot be used to calculate another 50 on close. A withdrawal of 40 from collateral 200 leaves collateral 160 without changing profit. Under collateral-only variation, the same interim 30 leaves the reference at 100, close pays 50, and collateral return is separate. Reject a missing or inconsistent multiplier, a reset on collateral movement, or a stale reference. Linear prices need not be positive.

For four further contracts at 100, reset one at 101 (+10); the other three stay at 100. Move two of those three to another account without resetting or settling. Close all at 105 (+40, +50 and +100), then sell two at 105 and cover at 101 (+80): additional settlement 280, or 330 including the first history. Fees of 4 USD and 2 EUR attributed by units split 1 USD/0.5 EUR and 3 USD/1.5 EUR across the one/three portions. Do not invent a converted book amount or another fee expense. A separate 12 USD collateral contribution takes 160 to 172 without changing profit. Reject repricing on transfer even when subsequent closes use the same wrong price, or assigning a single reset price to the unsplit four units.

If one fill reverses long one to short one, only one unit closes; retain the opening short separately against the same source fill. If two contracts carry a 2 EUR acquisition fee, closing one under pro-rata attribution releases 1 EUR and leaves 1 EUR with the other. Neither changes the reference or creates a second expense.

For one inverse perpetual with multiplier 100, entry at 100 USD/BTC and final variation at 200 pay `100 × (1/100 − 1/200) = 0.5 BTC`. Funding −0.01 and +0.02 BTC changes cash, not contract units or reference. Venue liquidation at 125 settles `100 × (1/200 − 1/125) = −0.3 BTC`; trading result is +0.2 BTC. Releasing 0.25 of the original 1 BTC collateral leaves 0.75 collateral and 0.46 free BTC. There is no expiry. Do not use a zero denominator, substitute notional for cash, or net different collateral instruments.

Concurrent mark, index and last-trade quotes of 103, 102 and 104 are distinct. At multiplier 10, two contracts marked at 103 have marked notional 2,060, not book cost or profit. An index valuation uses 102; a required but absent settlement price makes that valuation unavailable.

### Claims and obligations

An ETF held as property is not an issuer claim on an ETN. A trust claim of 30 USD and a failed-exchange claim of 40 USD have different counterparties; neither is free cash. Buy a structured note for 100 and a convertible for 50. Only the issuer-confirmed barrier coupon of 5 is income: cash −145, one note at 100 and, after confirmed conversion, five shares at 50. Missing intraday observations do not prove a trigger or its absence. For an autocall threshold of 100 on June 30, an evidenced issuer redemption of 1,020 is distinct from a close above 100. Unknown condition, underlying, monitoring dates or payment forbid the dependent determination; text is not an executable pricing formula.

Borrow and sell two shares for 20, pay a borrow fee of 1 and substitute dividend of 2, and cover for 26: the −2 share obligation and principal −20 close; the loss is 6. Separately buy two shares at 20 financed by debt 15 and cash 5; liquidate one for 8. Loss is 2 and one share remains at 10. Refinancing closes the old 15 and opens 15 against the new lender, not an expense. Combined cash is −6, separate charges total 3 and losses total 8. A later unsplit payment of 5 establishes neither principal reduction nor interest expense.

### On-chain movements and identity

| Evidence | Independent outcome and counterexample |
| --- | --- |
| Start with 10 native units. Wrap 2, unwrap 1; deposit 2 native and 4 chain-A stablecoin units for one pool token; redeem it for 1.5 native and 5 stablecoin units. | Wrapped balance 1; pool units zero. Preserve the changed return ratio rather than inferring a reversal of the deposit or a taxable gain. |
| Bridge 3 of 10 chain-A stablecoin units for 3 chain-B units with the same symbol; spend 1 on chain B. | Including the pool, chain A ends at 8, chain B at 2. A bridge-message correspondence is not a same-instrument transfer or a fiat valuation. |
| A failed transfer pays 0.1 of a separate gas token from a balance of 2. One orphan-block receipt of 4 native units is replaced by a canonical receipt of 1; a later reversal removes 0.5. | Gas is 1.9; no failed principal moves. Native ends at `10 − 2 + 1 − 2 + 1.5 + 1 − 0.5 = 9`. Do not reclassify the gas as native, count the orphan, or erase the later reversal. |
| A stated rebase adds 1 to 10 units. A fork delivers 1 and an airdrop 2 with no cost evidence. | Rebased quantity 11; fork and airdrop principal and fees remain unknown, not zero. |
| Wallet A holds token IDs 1 and 2 of the same NFT contract. Move token 1 to B. | A holds token 2 only; B holds token 1. A shared chain and contract do not imply fungibility. |

### Outcome sets and strategy relationships

Split one USD into one each of three exhaustive outcomes. On evidenced resolution O1 pays one USD; O2 and O3 expire worthless. Ending cash change and all outcome units are zero. Omission of O3, addition of an unrelated instrument, or conflicting redemption terms invalidate a complete-set claim. Set membership alone neither creates a holding nor proves resolution.

Open ten Q for 100 USD; roll all ten into five R at 100, roll those into eight Q at 100, then close for 100. Each of three disposals releases principal 100 for proceeds 100; final holdings and net cash are zero. One open, two distinct rolls and one close describe this strategy but create no extra movement. Do not reuse a single event as two different trades, count two opens as one strategy opening, admit an evidence blob as a roll, or order the trades alphabetically by role.

## Numeric limits and rounding

| Input or operation | Exact expected outcome |
| --- | --- |
| `2^256 - 1` | 78-digit coefficient, scale 0, accepted and round-tripped without SQL int64 cast |
| A 96-digit coefficient of all nines at scale 38 | Accepted; 97 nines fails storage |
| `1e-38` / `1e-39` | First is coefficient 1/scale 38; second rejected, never rounded to zero |
| Stated `84.20`; stated `0.00` | `(842,1,2)` and `(0,0,2)` for coefficient/scale/source scale |
| `10^11 × 10^9` | Exactly `10^20`; reject `DECIMAL(38,18)` execution and use the bounded integer path |
| Four 96-digit all-nine coefficients multiplied | Product fits at most 384 digits; a fifth such factor is rejected before expansion |
| Three units with principal 10, then three one-unit reductions at scale 2/half-even | Consumed totals 3.33, 3.34, 3.33; remaining principal zero, not 0.01 |
| `1/3` | Retained rational until declared rounding; scale 2 gives 0.33, not an exact authoritative unit cost |
| ±1.005 and ±1.015 to scale 2/half-even | ±1.00 and ±1.02; no asymmetry for credits |
| 1 divided by zero; invalid negative zero coefficient; scale -1 | Typed validation/arithmetic failures |

For the sequential reductions, allocate from remaining total and units: 10/3 rounds 3.33, then 6.67/2 rounds 3.34, and the final slice takes 3.33. This is different from independently rounding the original unit average three times. Test both operand and intermediate rejection; individually valid operands do not guarantee an admitted expression. Published results must also fit the storage domain even if their intermediates fit.
