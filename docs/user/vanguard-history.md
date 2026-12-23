# Vanguard brokerage history CSV

In Vanguard's US investor site, download a spreadsheet-compatible CSV from **Transaction history**. Use `jbt intake --importer vanguard-history` on the unchanged file. The [synthetic example](../../examples/brokerage/vanguard-history.csv) shows the transaction table and the optional holdings table that can precede it.

- Imports USD cash-account buys and sells, cash distributions and interest, funds received, withdrawals, and reinvestment rows with explicitly reported cash debits. Unsupported rows, including settlement-fund sweeps, margin, and corrections, reject the download; do not remove rows to make it fit.
- Set the account basis to `trade-date` and confirm the account and scoped `ticker:` bindings in the preview. Use non-overlapping date ranges: the CSV supplies no transaction IDs, and unresolved overlap blocks publication.
- The holdings table has no reliable as-of date and does not supply opening or closing balances. Use separate [opening evidence](../design/authoring-workflows.md#openings-and-cost); the observed activity dates do not prove complete coverage.
