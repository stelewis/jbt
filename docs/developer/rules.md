# Bank and card rules

`rules.toml` classifies balancing legs and enriches transaction text after identity resolution and before guarded corrections. Rules cannot change amounts, source observations, account bindings, identity or economic participation.

## Match the original facts

Each `[[rule]]` has a unique `id`, at least one predicate and a nonempty `set` table. All predicates must match the same balancing leg and its parent event. Rules run in declaration order over the whole history. Each sees the original values, not the results of earlier rules.

```toml
[[rule]]
id = "checking-coffee"
equals = { account = "checking", event_state = "recognized", amount = "5" }
contains = { description = "Coffee" }
set = { category = "meals", payee = "Cafe", tags = ["coffee"] }
```

The declared checking account pays 5. Its position decreases by 5, but the balancing leg is **positive** 5. The rule matches that leg, not a refund of 5. The `meals` category must be declared in `jbt.toml`.

| Match fields | Meaning |
| --- | --- |
| `description`, `payee`, `narration` | Original descriptive text. Matching is literal and case-sensitive, without trimming or Unicode normalization. |
| `event_kind`, `event_state`, `review_state` | Exact event, participation and review keys, such as `transaction`, `recognized` and `unreviewed`. |
| `date_posted`, `date_traded` | Corresponding civil transaction date, not a substitute date from another role. |
| `account` | The account when exactly one account owns the position legs. |
| `commodity`, `category`, `role` | The balancing leg's resolved commodity, original category and posting role. |
| `amount` | Signed balancing-leg units, supplied as an exact decimal string or integer, never a float. |

`equals` compares exact values, ignoring decimal scale. `in` accepts a nonempty list of values of the field's type. `contains` searches descriptive text only, not identifiers or regular expressions. Missing facts do not match supplied operands.

## Resolve competing assignments

The first matching assignment wins for each transaction's `payee`, `narration` and `review`, and separately for each balancing leg's `category`. Assigning the original value still claims that field. Supply `tags` in sorted order without duplicates. Matching rules contribute the union of their tags.

For example, if two rules match the original payee and assign different categories, the first category wins. Both can contribute tags. A third rule matching only the newly assigned payee does not match. `jbt show` lists each matched rule once in declaration order, including rules that won no fields.

Guarded corrections apply last. Scalar corrections override the corresponding rule values and correction tags add to existing tags. Changing a rule alone does not invalidate a guard on the original transaction. Use a reviewed split for a particular payment; standing splits and rule date ranges are [deferred](deferred-scope.md).
