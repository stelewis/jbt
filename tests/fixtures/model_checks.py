"""Run the table-only model checks the way a build composes them."""

from typing import TYPE_CHECKING

from jbt.checks.model import model_checks
from jbt.runtime.table_checks import decode_model_evidence

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.checks.results import Check, CheckKind
    from jbt.domain.time import TimeRole
    from jbt.runtime.table_checks import Tables


def projected_model_checks(
    tables: Tables, selected: frozenset[CheckKind], basis_roles: Mapping[str, TimeRole]
) -> tuple[Check, ...]:
    return model_checks(decode_model_evidence(tables, basis_roles), selected)
