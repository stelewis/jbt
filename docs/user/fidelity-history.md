# Fidelity account history CSV

In Fidelity's web account, open **Activity & Orders → History**, choose the account and date range, and download the CSV. Use `jbt import --importer fidelity-history` with the unchanged download; see the [synthetic example](../../examples/brokerage/fidelity-history.csv) for the header with separate `Account Number` and `Currency` columns.

## Supported rows

Ordinary `Cash` buys and sells, cash dividends and interest, direct deposits, direct debits and outgoing electronic funds transfers use the row's explicit `Currency`. A reported `Settlement Date` is retained; `Run Date` remains the trade date. A native CAD purchase spends CAD; it does not imply a USD conversion. The supported header has no separate fee denomination. Exchange currency must be empty and exchange quantity, exchange rate and accrued interest must be zero or blank. [Fidelity international trading](https://www.fidelity.com/stock-trading/faqs-international) distinguishes local-currency settlement from linked FX and permits only long cash orders. International ticker suffixes such as `:CA` remain part of the alias.

A domestic USD `YOU SOLD SHORT SALE …` or `YOU BOUGHT SHORT COVER …` row with `Type` of `Short` or `Margin` identifies a sale of borrowed shares or a cover. The side is not inferred from a negative quantity or from the word `Margin` alone. Other margin activity, FX, options, reinvested dividends, revisions, other headers and unrecognized action spellings are outside this profile. Do not remove rows to make a download fit.

## Accepting history

1. Set `basis = "trade_date"` on the brokerage account in `jbt.toml` and map the scoped `ticker:` aliases on `[instruments.<key>]`. List any additional cash denominations in `cash_currencies` as described in [declaring a portfolio](./ibkr-flex.md#declaring-a-portfolio). A short cannot share a working holding with long shares of the same instrument in the same account.
2. Declare separately supported [openings and opening lots](./quickstart.md#6-brokerage-lots-and-average-cost-pools) in `jbt.toml` for every holding and cash position, for example `opening = { date = 2026-01-01, amount = "100", currency = "CAD" }`. History supplies movements on `Run Date`, not cash or holding balances, and the Positions CSV is not imported.
3. Use non-overlapping downloads. The CSV has no transaction IDs; unresolved overlap blocks publication rather than guessing which rows repeat. The dates of exported rows do not prove complete coverage.
