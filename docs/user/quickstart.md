# Quickstart

`jbt` turns archived bank and brokerage downloads, TOML configuration, rules, and guarded manual corrections into analytical Parquet tables and an optional Beancount ledger.

## 1. Initialize a workspace

Choose a private directory outside the software checkout. Use one workspace per natural or legal person and give each a distinct, stable `--entity` value. For [household reporting](../design/analysis-boundary.md), keep the individual records separate even when two people share an account.

```bash
ROOT="$PWD/my-finances"
jbt init --root "$ROOT" --entity alice
```

`jbt init` creates:

- `jbt.toml` — accounts, opening balances/lots, instruments, and categories (Git-tracked)
- `rules.toml` — ordered classification and enrichment rules (Git-tracked)
- `corrections.json` — append-only guarded manual corrections (Git-tracked)
- `sources.json` — manifest of imported files and remembered account bindings (Git-tracked)
- `.gitignore` — keeps `vault/`, `out/`, and lock/staging files out of Git
- `vault/` — immutable content-addressed archive of original downloads (pass `jbt init --vault <dir>` or set `vault = "~/..."` in `jbt.toml` to store it outside the workspace)

## 2. Configure accounts and rules

Edit `jbt.toml` to declare your accounts and categories. For the synthetic OFX files in `examples/checking-card/`:

```toml
entity = "alice"
default_currency = "USD"
timezone = "Etc/UTC"

[accounts.checking]
name = "Checking"
kind = "checking"
currency = "USD"
beancount = "Assets:Bank:Checking"
opening = { date = 2026-01-01, amount = "100.00" }
coverage = { cadence = "monthly", lag_days = 5 }

[accounts.card]
name = "Card"
kind = "card"
currency = "USD"
beancount = "Liabilities:Card"
opening = { date = 2026-01-01, amount = "0.00" }
# For billing-cycle cards, use:
# coverage = { cadence = "monthly_cycle", start = 2026-01-16, cycle_end_day = 15, tolerance_days = 2, lag_days = 5 }

[categories]
income = { type = "income", beancount = "Income:General" }
expenses = { type = "expense", beancount = "Expenses:General" }
```

Add standing rules in `rules.toml`:

```toml
[[rule]]
id = "income"
contains = { description = "Invented income" }
set = { category = "income" }

[[rule]]
id = "expenses"
contains = { description = "Invented expense" }
set = { category = "expenses" }
```

## 3. Import raw downloads

`jbt import` auto-detects the format (`ofx`, `ibkr-flex`, `fidelity-history`, `vanguard-history`), archives the original bytes in `vault/<sha256>`, derives a canonical reference (`<account>/<YYYY-MM-DD>..<YYYY-MM-DD>`), and prompts once to bind any new account sections. Subsequent imports from the same account bind automatically.

For the synthetic example, run this command from the software checkout with `ROOT` still pointing to your private workspace:

```bash
jbt import --root "$ROOT" examples/checking-card/main.ofx examples/checking-card/prior.ofx
```

For recurring monthly or interim downloads, pass `jbt init --inbox ~/Downloads` (or set `inbox = "~/Downloads"` in `jbt.toml`), then run `jbt import` with no path arguments:

```bash
jbt import --root "$ROOT" --dry-run          # preview new vs already-archived files
jbt import --root "$ROOT" --clean            # import and delete verified-archived files from inbox
```

Use `--clean` only on finished downloads. Import and attachment cleanup check the archive and the current original after recording the entry. If the original changed, it stays in place; inspect it before retrying. Keep the inbox and vault outside `out/`.

Every archived file must resolve all of its sections and bind at least one declared account. In interactive mode, choose `skip` to leave another entity's or undeclared account's file untouched in `~/Downloads`, or `ignore` to exclude an unwanted section inside a multi-account file you are importing. Directory scans with `--no-prompt` automatically skip unbound files and unrecognized clutter, and `--clean` never deletes skipped or errored files. For non-interactive scripts, pass `--bind 1=checking --bind 2=card --no-prompt`.

## 4. Build and reconcile

```bash
jbt build --root "$ROOT" --as-of 2026-01-31 --beancount
```

Pass `--as-of` to check for missing statements through a particular day. Otherwise the build uses the latest movement, authored event, balance, price, document or last day covered by a qualifying statement, not today's date. With no dated evidence, the build is undated (`as_of: null` in JSON); coverage or account closure requires an explicit date in that case.

`jbt build` checks each extract's own movements against its opening and closing balances, then reconciles the model against historical assertions (`PASS`, `FAIL`, or `UNVERIFIED` when a feed supplies no balance points). A due gap in a declared `coverage` schedule blocks publication. The account basis must match the dates the source supplies: a trade date cannot stand in for a posting date. Pending OFX transactions remain visible by initiation date without affecting balances. If a status is unmapped or a symbol is ambiguous, resolve the importer mapping or instrument aliases before publishing.

Every successful build writes [analytical tables](../developer/outputs.md) in `out/tables/` and links to archived evidence in `out/documents/`. To find a receipt, look up its transaction ID in `documents.parquet` and open the `projected_path` relative to `out/`.

`--beancount` requires a valid `out/ledger.beancount`. Without the flag, `jbt` selects the ledger automatically if you have at least one account, every account has a ledger path and no recognized transaction is unclassified. A selected ledger that cannot represent the record blocks publication; there is no silent fallback. For a Parquet-only project, omit the flag and leave an account's `beancount` path unset.

Read `out/` after a successful build. A blocked build or failed validation leaves the previous results in place, so their presence does not mean the latest build succeeded. If replacement is interrupted, `out/` may be missing. Rerun the same build command; there is no need to import the files again.

## 5. Review, inspect, fix, link transfers, attach documents, and add manual entries

Use IDs or unambiguous suffixes from review. The split example assumes you have declared `groceries` and `household` categories and selected a transaction with a balancing amount of 25. The manual entry assumes a declared `cash` account.

```bash
jbt review --root "$ROOT"
jbt show <txn-id-or-suffix> --root "$ROOT"
jbt fix <txn-id-or-suffix> --root "$ROOT" --category expenses --narration "Grocery run" --reason "Checked receipt"
jbt fix <txn-id-or-suffix> --root "$ROOT" --split groceries=18.00 --split household=7.00 --reason "Split receipt"
jbt link <outgoing-id> <incoming-id> --root "$ROOT" --reason "Credit card payment"
jbt attach ~/Downloads/receipt.pdf --root "$ROOT" --txn <txn-id-or-suffix> --kind receipt --slug groceries --clean
jbt attach ~/Downloads/1099.pdf --root "$ROOT" --account checking --date 2026-03-31 --kind tax --slug 1099-int --clean
jbt add --root "$ROOT" --date 2026-01-10 --account cash --amount -4.50 --category expenses --payee "Corner Cafe" --narration "Coffee"
```

For a source conflict, pass the blocked ID from `review` to `show` to locate the downloads, sections and rows involved. Resolve the conflict before editing the transaction.

Use `fix` for transactions. Categories and splits apply to balancing legs present before booking, not calculated gains or losses. Edit opening balances and corporate actions in `jbt.toml`.

Use `link` only for two recognized cash transactions with equal and opposite amounts in the same currency. Wait for pending payments to post. A transfer link takes precedence over standing classification rules, but cannot coexist with a category or split correction on either payment. Remove the conflicting decision before recording the other. You can still correct the payee or narration.

Every fix, transfer link and transaction attachment records the reviewed account, date, amount, commodity and description. For example, moving an entry in `manual.toml` from checking to savings keeps its transaction ID but makes the old link stale. Review the affected entry in `corrections.json`, `transfers.json` or `documents.json` before publishing.

An earlier `--as-of` build leaves later transactions' fixes and document links aside. A receipt dated before the payment can still appear against an account if you attached it to both. Until both payments in a transfer are in scope, the first payment keeps its own classification rather than using transfer clearing.

Declare accounts, cash currencies and categories before using them. If a command reports an unknown field or duplicate ID, correct the named input; appending an edit will not discard the invalid field or choose between conflicting records.

## 6. Brokerage lots and average-cost pools

Declare instruments and optional opening cost lots in `jbt.toml`:

```toml
[accounts.ibkr]
name = "IBKR Brokerage"
kind = "brokerage"
currency = "USD"
basis = "trade_date"
beancount = "Assets:Broker:Cash"
beancount_holdings = { example = "Assets:Broker:Shares" }
opening = { date = 2026-01-05, amount = "100.00" }
opening_lots = [
  { date = 2026-01-05, acquired = 2025-10-06, instrument = "example", units = "2", principal = "20.00", fees = "2.00", currency = "USD" }
]

[instruments.example]
name = "Example Equity"
measurement = "cost"
method = "FIFO"           # or "LIFO", "STRICT", or "AVERAGE" with inventory = "pooled"
inventory = "individual"  # or "pooled"
acquisition_fees = "capitalized"
beancount = "EXAMPLE"
aliases = [{ scope = "ibkr-flex", token = "conid:70001" }]
```

Beancount renders exact lot cost specs (`{11 USD, 2025-10-06}`) and explicitly rejects pooled inventory or non-terminating unit costs rather than fabricating lots or rounding away basis.

## 7. Query with DuckDB

Run this query from the directory containing `my-finances`:

```sql
SELECT account_id, commodity_id, SUM(amount) AS balance
FROM read_parquet('my-finances/out/tables/postings.parquet') p
JOIN read_parquet('my-finances/out/tables/transactions.parquet') t USING (entity_id, txn_id)
WHERE p.kind = 'position' AND t.state = 'recognized'
GROUP BY account_id, commodity_id;
```

See the provider guides for format specifics: [IBKR Flex](./ibkr-flex.md), [Fidelity history](./fidelity-history.md), [Vanguard history](./vanguard-history.md), and [OFX profile](../developer/ofx-profile.md).
