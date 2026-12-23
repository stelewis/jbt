from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.fixture
def ofx_source() -> Callable[[str], bytes]:
    def read(name: str) -> bytes:
        return (
            Path(__file__).parent / "fixtures_synthetic" / f"{name}.ofx"
        ).read_bytes()

    return read


@pytest.fixture
def bank_card(ofx_source: Callable[[str], bytes]) -> bytes:
    return ofx_source("bank-card")
