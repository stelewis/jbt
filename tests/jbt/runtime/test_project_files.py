"""Bounded capture of working files below a canonical root."""

from typing import TYPE_CHECKING

import pytest

from jbt.contracts.primitives import ContractError
from jbt.runtime.project_files import (
    MAXIMUM_PROJECT_BYTES,
    canonical_root,
    confined,
    read_project_file,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    "relative",
    [
        "",
        "/absolute",
        "../outside",
        "folder/../outside",
        "folder//file",
        "./file",
        "folder/./file",
        "C:/file",
        "folder\\file",
        "folder/",
    ],
)
def test_rejects_noncanonical_relative_paths(tmp_path: Path, relative: str) -> None:
    with pytest.raises(ContractError, match="relative_path_required"):
        confined(tmp_path, relative)


def test_canonicalizes_root_alias_but_rejects_symlinked_root(
    tmp_path: Path,
) -> None:
    physical = tmp_path / "physical"
    physical.mkdir()
    selected = physical / "project"
    selected.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(physical, target_is_directory=True)
    assert canonical_root(alias / "project") == selected
    assert canonical_root(alias / "project" / ".") == selected
    with pytest.raises(ContractError, match="symlink_root"):
        canonical_root(alias)
    (selected / "project.json").write_bytes(b"{}")
    (selected / "linked.json").symlink_to(selected / "project.json")
    with pytest.raises(ContractError, match="symlink_path"):
        read_project_file(canonical_root(alias / "project"), "linked.json")


def test_refuses_symlinked_parent_and_file(tmp_path: Path) -> None:
    directory = tmp_path / "ordinary"
    directory.mkdir()
    (directory / "project.json").write_bytes(b"{}")
    (tmp_path / "alias").symlink_to(directory, target_is_directory=True)
    (tmp_path / "linked.json").symlink_to(directory / "project.json")
    (tmp_path / "loop").symlink_to("loop")
    for path in ("alias/project.json", "linked.json", "loop"):
        with pytest.raises(ContractError, match="symlink_path"):
            read_project_file(tmp_path, path)


def test_capture_requires_ordinary_bounded_file(tmp_path: Path) -> None:
    (tmp_path / "project.json").write_bytes(b"{}")
    assert read_project_file(tmp_path, "project.json") == b"{}"
    with pytest.raises(ContractError, match="relative_path_required"):
        read_project_file(tmp_path, str(tmp_path / "project.json"))
    (tmp_path / "project.json").write_bytes(b"x" * (MAXIMUM_PROJECT_BYTES + 1))
    with pytest.raises(ContractError, match="project_file_type_or_size"):
        read_project_file(tmp_path, "project.json")
    (tmp_path / "directory").mkdir()
    with pytest.raises(ContractError, match="project_file_type_or_size"):
        read_project_file(tmp_path, "directory")
