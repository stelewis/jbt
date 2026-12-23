from typing import TYPE_CHECKING

from jbt.artifacts.integrity import decode_document
from jbt.runtime.project_files import read_project_file
from jbt.runtime.publish import publish_build

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.runtime.execution import ObservedExecution
    from jbt.runtime.publish import BuildReport


def build_fixture(
    root: Path,
    *,
    project: str,
    execution: ObservedExecution,
    comparison_baseline: str | None,
) -> BuildReport:
    """Supply a compiled synthetic project to the production build transaction."""
    return publish_build(
        root,
        resolve=lambda _select: decode_document(
            read_project_file(root, project), project
        ),
        execution=execution,
        comparison_baseline=comparison_baseline,
    )
