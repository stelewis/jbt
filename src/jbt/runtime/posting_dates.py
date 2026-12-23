"""Date-role resolution for projected postings."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping


def posting_date_value(
    posting: Mapping[str, object], event: Mapping[str, object], role: str
) -> object:
    """Resolve a projected posting override without substituting date roles."""
    field = f"date_{role}"
    mode = posting.get(f"{field}_mode", "inherit")
    if mode == "value":
        return posting[field]
    return event.get(field) if mode == "inherit" else None


def movement_date_value(
    posting: Mapping[str, object], event: Mapping[str, object]
) -> object:
    """Use a trade date only when there is no posted date or override."""
    posted = posting_date_value(posting, event, "posted")
    if posted is not None or posting.get("date_posted_mode", "inherit") != "inherit":
        return posted
    return posting_date_value(posting, event, "traded")
