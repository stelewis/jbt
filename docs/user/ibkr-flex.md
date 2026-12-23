# Interactive Brokers Activity Flex XML

Use the [Client Portal's manual Flex Query download](https://www.ibkrguides.com/clientportal/performanceandstatements/runflex.htm). Create an **Activity Flex Query** in **XML** for one account, not an account group or consolidated report. Include **Cash Report**, **Trades**, and **Open Positions**, even for periods with no executions or positions. For funding, dividends or withholding, include **Cash Transactions** and their Cash Report totals. Keep the original file unchanged and intake it with `--importer ibkr-flex`. This workflow does not use a Web Service token.

The minimum fields below are XML attribute names. See the [synthetic portfolio example](#declaring-a-portfolio) for both trade and cash rows.

| Section and detail | Required fields and settings |
| --- | --- |
| Activity report | `FlexQueryResponse` with `type="AF"`, one `FlexStatement`, and its `accountId`, `fromDate`, `toDate`. The report end date is inclusive. |
| [Cash Report](https://www.ibkrguides.com/reportingreference/reportguide/cash%20reportfq.htm) | One `CashReportCurrency` per native denomination with `accountId`, `currency`, `fromDate`, `toDate`, `startingCash`, `endingCash`. Select trade-date cash, not settled cash. Select `dividends`, `withholdingTax`, and funding totals: `depositWithdrawals` or signed `deposits` and `withdrawals`. If both forms are available, select both: net funding alone cannot reveal offsetting missing flows. `BASE_SUMMARY` is a translated total, not a native balance. |
| [Cash Transactions](https://www.ibkrguides.com/reportingreference/reportguide/cash%20transactionsfq.htm), **Detail** | `accountId`, `currency`, `transactionID`, `dateTime`, `amount`, `type`. Select Description, Code, and security references for review. Each row needs its own transaction ID, not the related Trade ID. A report without any supported cash activity may omit this section. |
| [Trades](https://www.ibkrguides.com/reportingreference/reportguide/tradesfq.htm), **Executions** | `accountId`, `currency`, `assetCategory`, `levelOfDetail`, `conid`, `tradeID`, `tradeDate`, `transactionType`, `buySell`, `quantity`, `proceeds`, `netCash`, `ibCommission`, `ibCommissionCurrency`, `taxes`. Select `openCloseIndicator`, Code/Notes (`notes`), Original Trade ID (`origTradeID`), Original Trade Date (`origTradeDate`), and Original Trade Price (`origTradePrice`). For ordinary fills, the indicator or notes must supply one unambiguous `O` or `C`. If exported, `multiplier` must be one. |
| [Open Positions](https://www.ibkrguides.com/reportingreference/reportguide/open%20positionsfq.htm), **Summary** | `accountId`, `currency`, `assetCategory`, `levelOfDetail`, `conid`, `reportDate`, `side`, `position`. One signed quantity per contract at close: nonnegative `Long` or negative `Short`. Optional `costBasisMoney` stays a broker observation in the row currency, not booked cost. |

Use `YYYYMMDD` or `YYYY-MM-DD` for dates. Cash activity uses the civil date from `dateTime` both as the posting date and as the date in the trade-date cash roll-forward. A time such as `20260106;103000` is retained as stated, not used to infer execution order or settlement.

The profile accepts ordinary stock (`STK`) executions (`ExchTrade`) with proceeds, commission and net cash in the same reported currency and zero trade taxes. Buy/open and sell/close are long; sell/open and buy/close are short. Mixed opening/closing fills, FX trades, cross-currency commissions, other traded asset classes, corporate actions, dividend reinvestment, payments in lieu and interest are outside the profile. A negative cash balance does not establish a separate margin loan, interest or collateral. Do not remove rows or cash components to make a report fit. The limit is 1 MiB, 500 native Cash Report rows and 500 combined execution, cash transaction and position rows.

## Cash activity and classification

The supported cash types are `Deposits & Withdrawals`, `Dividends`, and `Withholding Tax`. Each row is a signed movement in its own currency. Dividends and withholding are neither netted nor matched, and a dividend's security reference does not create a holding or require an instrument binding. The profile rejects explicit cash adjustments, reversals and reinvestment.

Cash Report subtotals must agree with the detail in the same currency, and each currency's starting cash plus its imported trades and cash rows must equal its ending cash. A difference, such as FX or corporate-action cash inside the trade totals, rejects the download. Reports with unsupported revisions skip the roll-forward because they already block publication. Subtotals never create postings; the reported opening and closing points remain independent evidence.

Classify the balancing leg through working policy if needed. For example, match `{"field":"source.ibkr_cash_type","operator":"equals","value":"Dividends"}` and assign `"postings.category_id"` to your dividend category. Use the same field with `Withholding Tax` for tax. There is no automatic income classification for funding and no automatic match to another account.

## Declaring a portfolio

Keep the account's operating currency and list **additional** cash codes on its `policy.json` entry, for example `"cash_currencies": ["EUR"]` for a USD account. Bind each `conid:` token in the preview to its instrument, never to its cash currency or display ticker. For a quantity-measured short, set `{"instrument":"<instrument ID>","measurement":"quantity","side":"short","counterparty":"broker"}` only if you can establish that the account's broker is your counterparty for the obligation. The short marker is not evidence of the lender. If the lender differs or is unknown, or the same instrument has both long and short sides across selected history for this account, do not use this working profile. Short obligations do not create cost lots or establish realized gain.

The [synthetic opening](../../examples/brokerage/flex-portfolio-opening.xml) starts with USD 100, EUR −30 and three borrowed shares. The [activity report](../../examples/brokerage/flex-portfolio-activity.xml) adds USD 40 and withdraws USD 5, leaving USD 135. An EUR 12 gross dividend, EUR 2.50 withholding and EUR 20 cover leave EUR −40.50 and two shares owed.

Select evidence for each opening position. For a native cash comparison, use `"currency":"EUR"` (or the corresponding code) **instead of** `"instrument"` and select the same report's opening, closing and `activity` movement part. For shares, use an instrument target and a compatible prior closing holdings point. An omitted holding is unknown, not zero.

## Cancellation and correction limits

The adapter treats the following as **unsupported revisions** rather than ordinary executions:

- The `Ca` or `Co` token in [Notes/Codes](https://www.ibkrguides.com/reportingreference/reportguide/codes.htm). The ordinary closing-trade code `C` is not a revision.
- `BUY (Ca.)` or `SELL (Ca.)` in `buySell`, or `TradeCancel` or `TradeCorrect` in `transactionType`, even when no other revision field is present.
- A nonempty, nonzero `origTradeID`, `origTradeDate` or `origTradePrice`, even when the row otherwise looks ordinary.

The row and reported markers remain evidence. A valid original trade ID and an unambiguous cancellation or correction marker can identify a target for review; they do not prove a complete cancellation/replacement pair. Conflicting or partial markers are not repaired. No combination is applied as a revision in this profile. Keep the revision fields in the query: missing optional fields cannot distinguish an ordinary execution from a report that hid its revision indicators.

A selected report with an unsupported revision blocks publication. Inspect the retained attempt and compare it with the original report; do not hand-enter a replacement to bypass it. A coincident date or amount, a display ticker, and a settlement target are not proof of identity, actual settlement, or ordering.

See the [brokerage walkthrough](./quickstart.md#adopt-a-brokerage) for adoption, comparisons and independent long-lot evidence.
