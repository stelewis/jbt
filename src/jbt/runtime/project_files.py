"""Capture ordinary, quiescent files below a canonical record root."""

# Exception arguments are stable codes, not message formatting.
# ruff: noqa: EM101

from __future__ import annotations

import errno
import os
import stat
from typing import TYPE_CHECKING

from jbt.contracts.primitives import ContractError, require
from jbt.storage.filesystem import file_identity

if TYPE_CHECKING:
    from pathlib import Path

MAXIMUM_PROJECT_BYTES = 16 * 1024 * 1024


def canonical_root(root: Path) -> Path:
    """Canonicalize selected root ancestors, not retained descendants."""
    selected = root.absolute()
    require(not selected.is_symlink(), "symlink_root", "root")
    try:
        return selected.resolve()
    except (OSError, RuntimeError) as error:
        raise ContractError("symlink_root", "root") from error


def confined(root: Path, relative: str) -> Path:
    """Resolve only ordinary descendants without symlink traversal."""
    parts = relative.split("/")
    require(
        bool(relative)
        and not relative.startswith("/")
        and "\\" not in relative
        and ":" not in relative
        and all(part not in {"", ".", ".."} for part in parts),
        "relative_path_required",
        "inputs",
    )
    path = root.joinpath(*parts)
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as error:
        raise ContractError("symlink_path", "inputs") from error
    require(resolved == path.absolute(), "symlink_path", "inputs")
    return path


def read_project_file(root: Path, relative: str) -> bytes:
    """Capture an ordinary quiescent file once, with a bounded read."""
    confined(root, relative)
    parts = relative.split("/")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            os.close(directory)
            directory = child
        descriptor = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except OSError as error:
        os.close(directory)
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ContractError("symlink_path", "project") from error
        raise
    try:
        before = os.fstat(descriptor)
        require(
            stat.S_ISREG(before.st_mode) and before.st_size <= MAXIMUM_PROJECT_BYTES,
            "project_file_type_or_size",
            "project",
        )
        chunks = []
        remaining = MAXIMUM_PROJECT_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 64 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        result = b"".join(chunks)
        after = os.fstat(descriptor)
        live = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
        require(
            len(result) == before.st_size
            and file_identity(before) == file_identity(after) == file_identity(live),
            "project_changed_during_capture",
            "project",
        )
        return result
    finally:
        os.close(descriptor)
        os.close(directory)
