from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jbt.importers.ofx import importer

if TYPE_CHECKING:
    from jbt.observations.model import Extraction


@pytest.fixture
def extraction_documents() -> tuple[Extraction, ...]:
    directory = Path(__file__).parent / "jbt" / "importers" / "fixtures_synthetic"
    return tuple(
        importer.extract((directory / name).read_bytes())
        for name in ("prior.ofx", "main.ofx")
    )
