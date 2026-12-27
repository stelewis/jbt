"""Outcomes shared by source, coverage and lifecycle checks."""

from enum import StrEnum


class CheckStatus(StrEnum):
    """Unavailable comparisons are distinct from matching or conflicting facts."""

    PASS = "pass"  # noqa: S105 # nosec B105
    FAIL = "fail"
    NOT_EVALUABLE = "not_evaluable"
