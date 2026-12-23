from copy import deepcopy
from datetime import date

import pytest
from tests.jbt.model.test_resolution import history

from jbt.domain.ids import SemanticKey
from jbt.domain.time import Precision, SourceTimeObservation
from jbt.runtime.declarations import AccountDeclaration
from jbt.runtime.policies import source_civil_context
from jbt.runtime.project import read_project


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ("04:50:00", ("bank", date(2026, 1, 31))),
        ("05:00:00", ("bank-later", date(2026, 2, 1))),
    ],
)
def test_source_context_selects_revision_by_converted_not_source_day(
    clock: str,
    expected: tuple[str, date],
) -> None:
    value, _ = history()
    earlier = next(d for d in value["declarations"] if d["key"] == "bank")
    earlier["payload"]["civil_zone"] = "America/New_York"
    later = deepcopy(earlier)
    earlier["valid_to"] = later["valid_from"] = "2026-02-01"
    later["key"] = later["payload"]["account_id"] = "bank-later"
    value["declarations"].append(later)
    project = read_project(value)
    binding = earlier["payload"]["bindings"][0]
    source = SourceTimeObservation("2026-02-01", clock, 0, None, Precision.SECOND, None)
    scope = SemanticKey(binding["source_scope_id"])
    section = SemanticKey(binding["source_section"])
    account, zone, converted = source_civil_context(
        project.of(AccountDeclaration), scope=scope, section=section, time=source
    )
    assert (account.value, converted.date) == expected
    assert zone == "America/New_York"
