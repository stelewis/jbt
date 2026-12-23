"""Resolve a captured project and its extracts into semantic inputs."""

from dataclasses import replace
from typing import TYPE_CHECKING

from jbt.artifacts.projection import Rows
from jbt.runtime.authored import read_authored
from jbt.runtime.declarations import CategoryDeclaration
from jbt.runtime.openings import adoptions, opening_events, unseeded_cost_positions
from jbt.runtime.policies import booking_inputs, initial_inputs, resolution_policies
from jbt.runtime.projection import Prepared, declaration_rows
from jbt.runtime.sources import read_sources

if TYPE_CHECKING:
    from jbt.runtime.project import ExtractInput, Project


def prepare(project: Project, extracts: tuple[ExtractInput, ...]) -> Prepared:
    """Resolve the compiled project and extracted facts into semantic inputs."""
    policies = resolution_policies(project)
    inputs = initial_inputs(project, policies)
    adopted = adoptions(project)
    starts = {account: item.declaration.start_date for account, item in adopted.items()}
    rows = Rows(project.entity.value)
    dimensions = declaration_rows(rows, project.declarations, horizon=inputs.horizon)
    sources = read_sources(project, inputs, rows, extracts, adoption_starts=starts)
    authored = read_authored(project, inputs, rows, adoption_starts=starts)
    openings = opening_events(project, inputs, rows, adopted, sources.balances)
    interpreted = {movement.source_record for movement in sources.movements}
    booking = booking_inputs(project, dimensions)
    return Prepared(
        replace(
            inputs,
            movements=tuple(sources.movements),
            authored=(*authored.events, *openings.events),
            findings=(
                *policies.findings,
                *sources.findings,
                *authored.findings,
                *openings.findings,
            ),
            blocked=(
                *authored.blocked,
                *openings.blocked,
                *(
                    identity
                    for source_id, identity in sources.occurrences.items()
                    if source_id not in interpreted
                ),
            ),
            categories=tuple(
                item.identity
                for item in dimensions
                if isinstance(item, CategoryDeclaration)
            ),
            statements=tuple(sources.statements),
            source_revisions=tuple(sources.revisions),
            source_statement_revisions=tuple(sources.statement_revisions),
        ),
        rows,
        {**sources.transaction_fields, **authored.transaction_fields},
        replace(
            booking,
            locations=inputs.positions,
            unseeded_cost_positions=unseeded_cost_positions(
                adopted, booking, inputs.positions
            ),
            source_sequences=tuple(
                item for item in sources.sequences.values() if item is not None
            ),
            invalid_sequences=frozenset(
                record for record, item in sources.sequences.items() if item is None
            ),
        ),
    )
