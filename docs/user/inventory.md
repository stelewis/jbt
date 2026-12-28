# Book a corporate action or an average-cost holding

Declare corporate actions, instruments, and opening lots in `jbt.toml` using the account and instrument keys defined in `[accounts.<key>]` and `[instruments.<key>]`. Start with a configured brokerage account as in the [quickstart](quickstart.md#6-brokerage-lots-and-average-cost-pools).

## Declare a corporate action before a later sale

Add a `[[corporate_actions]]` entry in `jbt.toml` for the affected brokerage account. For example, a two-for-one split without cash consideration:

```toml
[[corporate_actions]]
id = "january-split"
account = "ibkr"
instrument = "example"
action = "split"
date = 2026-01-09
reason = "Apply the custodian's two-for-one notice before the next sale."
outputs = [
  { id = "retained", instrument = "example", numerator = "2", denominator = "1" }
]
```

The ratio describes **resulting units per predecessor unit**, not the additional units. Give each action and each of its outputs a stable `id`. Build through the sale date. If an opening lot contained two units with USD 20 principal and USD 2 capitalized fees, it now contains four units at the same total cost. A later FIFO sale of three units from that lot releases USD 15 principal and USD 1.50 of fees. The original acquisition and the imported sale remain as reported.

The event affects the named account's holding only, and its effective date applies on both the trade-date and posted bases. Corporate actions come from declarations, not imported action records, and do not count as provider movements for source reconciliation. Use dated evidence for the effective date; input order is not evidence that an action preceded a same-day trade.

### Other terms

- For a `reverse_split`, use the resulting ratio (for example `numerator = "1"`, `denominator = "5"`). If fractional units are cashed out, specify the output's `unit_increment` and the action's `cash` terms rather than silently rounding away a fraction.
- For a `spinoff`, `stock_dividend`, or `merger`, name each output `instrument` (declared in `[instruments.<key>]`). Include the retained parent as an output when it survives. Each output specifies basis allocation (`basis_fraction`, `basis_per_unit`, or `basis_total`) and optional `basis_currency` (defaulting to the account's operating currency; otherwise one of its declared `cash_currencies`) in addition to its ratio. A unit ratio is not a basis allocation. Bind a provider alias on a new successor instrument only if the provider actually uses it.
- For a `return_of_capital`, omit `outputs` (or leave it empty) and set `cash`, for example `cash = { currency = "USD", total = "20.00" }`. Cash terms can instead specify `per_unit`; for cash in lieu this is per fractional unit. `currency` defaults to the account's operating currency and must be declared on the account. The cash is booked to that currency's cash position. Use this form when the payment is recognized by the action itself, **not** to duplicate a separate imported settlement.

Corporate actions on cost holdings require individual booking (`inventory = "individual"`). Do not switch a longstanding pool to FIFO just to process an action.

A split can also change units on a quantity-only holding (`measurement = "quantity"`). For that holding, supply only `date`, `instrument` and `units` in each opening entry. Use cost measurement to retain lot details. A quantity-only split publishes to Parquet but is rejected by Beancount because the unit restatement has no cost counterpart.

For an ordinary ticker rename, add both tokens to the same instrument's `aliases`. Do not use aliases to represent a change in units or a ticker reused for a different instrument. Neither `symbol_change` nor `redenomination` is a supported action.

## Resolve individual lots

When a feed identifies a lot, its label must identify one available lot. If the feed supplies quantities for several lots, they must cover the reduction exactly. Invalid matches block booking even under FIFO or LIFO. Without broker evidence, `STRICT` blocks a choice between multiple lots. There is no manual lot or same-day ordering override.

## Pool acquisitions instead of choosing lots

To share cost across eligible acquisitions in one holding, set `inventory = "pooled"` and `method = "AVERAGE"` on its `[instruments.<key>]` entry in `jbt.toml`:

```toml
[instruments.example]
name = "Example Fund"
measurement = "cost"
method = "AVERAGE"
inventory = "pooled"
acquisition_fees = "capitalized"
```

The pool uses the account's operating currency as its book currency. All origins in one brokerage account and instrument enter the same pool; separate accounts do not share cost. Opening positions still need evidence via `opening_lots` on `[accounts.<key>]`. Pool contributions must already be in the pool's book currency: no exchange rate is inferred.

For example, two units with USD 20 principal and USD 2 capitalized fees plus a purchase of three units for USD 45 leave five pooled units. Selling three releases three fifths of each component, leaving USD 26 principal and USD 0.80 fees. `out/tables/lots.parquet` (with `inventory_kind = "pooled"` or `"individual"`) and `out/tables/disposals.parquet` record the pooled changes and realized disposals. Replay the published changes once; do not apply the split ratio or average again. Use tabular Parquet output for pools; Beancount explicitly rejects pooled inventory.
