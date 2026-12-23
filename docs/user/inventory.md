# Book a corporate action or an average-cost holding

Use `facts.json` for a dated event and `policy.json` for the standing cost method. Both use the account and instrument IDs returned by `jbt account add` and `jbt instrument add`. You do not need a lot ID, pool ID or declaration revision. Start with an adopted brokerage account as in the [quickstart](quickstart.md).

## Apply a notice before a later sale

Archive the actual notice with `jbt intake --archive-only` and give it a receipt reference. Add one entry to the `facts` array for the affected account. For example, a notice saying that each existing unit becomes two, without cash consideration, supports:

```json
{
  "kind": "corporate_action",
  "id": "january-split",
  "account": "<brokerage account ID>",
  "instrument": "<fund instrument ID>",
  "action": "split",
  "effective": "2026-01-09",
  "reason": "Apply the custodian's two-for-one notice before the next sale.",
  "evidence": "January split notice",
  "outputs": [
    {"id": "retained", "instrument": "<fund instrument ID>", "numerator": "2", "denominator": "1"}
  ]
}
```

The ratio describes **resulting units per predecessor unit**, not the additional units. Give each action and each of its outputs a stable label. Build through the sale date. If an opening lot contained two units with USD 20 principal and USD 2 capitalized fees, it now contains four units at the same total cost. A later FIFO sale of three units from that lot releases USD 15 principal and USD 1.50 of fees. The original acquisition and the imported sale remain as reported.

The event affects the named account's holding only, and its effective date applies on both the trade-date and posted bases. It is not a provider movement for source reconciliation. Do not enter the action again if it was already imported. Use dated evidence for the effective date; input order is not evidence that an action preceded a same-day trade.

### Other terms

- For a `reverse_split`, use the resulting ratio (for example `1` over `5`). If fractional units are cashed out, specify the output's `unit_increment` and the action's `cash` terms, rather than silently rounding away a fraction.
- For a `spinoff`, `stock_dividend` or `merger`, name each output instrument. Include the retained parent as an output when it survives. Each output specifies `basis_fraction` (for example `"0.75"`) and `basis_currency` (for example `"EUR"`) in addition to its ratio. The currency must be declared in the account and agree with the predecessor's actual book currency. A unit ratio is not a basis allocation. Register a previously unseen successor as an instrument with a holding policy; bind a provider alias only if the provider actually uses it.
- For a `return_of_capital`, use an empty `outputs` array and `cash`, for example `{"currency":"EUR","total":"20.00"}`. Cash terms can instead specify `per_unit`; for cash in lieu this is per fractional unit. The cash is booked to that currency's cash position. Use this form when the payment is recognized by the action itself, **not** to duplicate a separate imported settlement. This interface does not link a separately reported payment to a receivable.

Corporate actions on cost holdings require individual booking. A split can also change units on a quantity-only holding; that does not establish its basis. The working interface does not author symbol-history changes, currency redenomination or actions against a pool. Do not switch a longstanding pool to FIFO just to process an action.

## Pool acquisitions instead of choosing lots

To share cost across eligible acquisitions in one holding, use this entry in the account's `holdings` array:

```json
{
  "instrument": "<fund instrument ID>",
  "measurement": "cost",
  "method": "AVERAGE",
  "book_currency": "USD",
  "acquisition_fees": "capitalized",
  "rounding": {"scale": 2, "mode": "half_even"}
}
```

The book currency must be the account's operating currency or one of its declared `cash_currencies`. All origins in this account and instrument enter the same pool; separate accounts do not share cost. The opening still needs evidence: use the opening quantity and individual opening lots supported by the actual acquisition records. A lot may use an account's declared non-operating currency. Pool contributions must already be in the pool's book currency: this working form provides no conversion quote, and an exchange rate is not inferred.

For example, two units with USD 20 principal and USD 2 capitalized fees plus a purchase of three units for USD 45 leave five pooled units. Selling three releases three fifths of each component, leaving USD 26 principal and USD 0.80 fees. `inventory_pools`, `inventory_changes` and `disposals` in the published tables distinguish the contributed lots from the pool that supplied the sale. Replay the published changes once; do not apply the split ratio or average again. Use tabular output for pools, not Beancount.
