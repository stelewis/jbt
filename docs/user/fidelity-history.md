# Fidelity account history CSV

In Fidelity's web account, open **Activity & Orders → History**, choose the account and date range, and download the CSV. Use `jbt intake --importer fidelity-history` with the unchanged download; see the [synthetic example](../../examples/brokerage/fidelity-history.csv) for the header with separate `Account Number` and `Currency` columns.

## Supported rows

Ordinary `Cash` buys and sells, cash dividends and interest, direct deposits, direct debits and outgoing electronic funds transfers use the row's explicit `Currency`. A reported `Settlement Date` is retained; `Run Date` remains the trade date. A native CAD purchase spends CAD; it does not imply a USD conversion. The supported header has no separate fee denomination. Exchange currency must be empty and exchange quantity, exchange rate and accrued interest must be zero or blank. [Fidelity international trading](https://www.fidelity.com/stock-trading/faqs-international) distinguishes local-currency settlement from linked FX and permits only long cash orders. International ticker suffixes such as `:CA` remain part of the alias.

A domestic USD `YOU SOLD SHORT SALE …` or `YOU BOUGHT SHORT COVER …` row with `Type` of `Short` or `Margin` identifies a sale of borrowed shares or a cover. The side is not inferred from a negative quantity or from the word `Margin` alone. Other margin activity, FX, options, reinvested dividends, revisions, other headers and unrecognized action spellings are outside this profile. Do not remove rows to make a download fit.

## Accepting history

1. Use `trade-date` basis and bind the preview's scoped `ticker:` aliases. Confirm additional cash denominations and any short holding's counterparty using the [portfolio policy](./ibkr-flex.md#declaring-a-portfolio). A short cannot share a working holding with long shares of the same instrument in the same account.
2. Select a separately supported [archive-backed opening](../design/authoring-workflows.md#openings-and-cost) for every holding and cash position. Use `{"currency":"CAD","amount":"100","evidence":"Opening"}` for documented CAD 100. History supplies movements on `Run Date`, not cash or holding balances, and the Positions CSV is not imported.
3. Use non-overlapping downloads. The CSV has no transaction IDs; unresolved overlap blocks publication rather than guessing which rows repeat. The dates of exported rows do not prove complete coverage.
