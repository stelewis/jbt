from dataclasses import dataclass

from jbt.domain.ids import SemanticKey
from jbt.domain.typed import Reader


@dataclass(frozen=True)
class _Point:
    record_id: str


@dataclass(frozen=True)
class _Manual:
    amount: int


@dataclass(frozen=True)
class _Term:
    key: SemanticKey
    note: SemanticKey | None
    choices: tuple[_Point | _Manual, ...]


def test_reader_renames_keys_and_discriminates_row_unions() -> None:
    reader = Reader(
        scalars={SemanticKey: SemanticKey},
        enclosing={},
        names={_Term: {"key": "posting_key"}},
    )

    term = reader.read(
        _Term,
        {
            "posting_key": "cash",
            "note": None,
            "choices": [{"amount": 1}, {"record_id": "a"}],
        },
    )

    assert term == _Term(SemanticKey("cash"), None, (_Manual(1), _Point("a")))
