from email.message import Message
from importlib import metadata
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from os import PathLike
    from pathlib import Path

    import pytest


class Distribution(metadata.Distribution):
    def __init__(
        self,
        name: str | None,
        version: str | None = "1.0",
        *,
        direct_url: str | None = None,
        entries: str | None = None,
    ) -> None:
        self.fields = Message()
        if name is not None:
            self.fields["Name"] = name
        if version is not None:
            self.fields["Version"] = version
        self.direct_url = direct_url
        self.entries = entries

    def read_text(self, filename: str) -> str | None:
        if filename == "METADATA":
            return "".join(f"{key}: {value}\n" for key, value in self.fields.items())
        if filename == "entry_points.txt":
            return self.entries
        assert filename == "direct_url.json"
        return self.direct_url

    def locate_file(self, path: str | PathLike[str]) -> Path:
        message = f"Unexpected producer file lookup: {path}"
        raise AssertionError(message)


def install_importers(
    monkeypatch: pytest.MonkeyPatch,
    loaders: Mapping[str, Callable[[], object]],
    *,
    package: str = "jbt",
    version: str = "0.1.0a1",
) -> Distribution:
    entries = "".join(f"{name} = example:importer\n" for name in loaders)
    owner = Distribution(package, version, entries=f"[jbt.importers]\n{entries}")
    monkeypatch.setattr(metadata, "distributions", lambda **_kwargs: [owner])
    monkeypatch.setattr(
        metadata.EntryPoint, "load", lambda entry: loaders[entry.name]()
    )
    return owner
