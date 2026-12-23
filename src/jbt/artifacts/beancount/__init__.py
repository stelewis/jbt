"""Scoped, exact Beancount projection; never a booking implementation.

Input is an already validated table record set with ISO date strings,
not Parquet. Only individual cost and quantity positions are supported,
with one book step per event. Explicit split and merger allocations can
replace a lot's unit cost without recalculating an action ratio. Unknown
basis, pooled inventory, nonterminating unit costs, negative
posting prices, intraday/complete assertions, and differing effective
posting dates fail.
Numbers and conservative accumulation bounds must fit 28 decimal digits.
No tolerance, padding, inferred amount, or implicit lot selection repairs
an unrepresentable projection.
"""
