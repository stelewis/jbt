"""Verify that the triggering release is immutable and matches the project."""

# ruff: noqa: INP001

import argparse
import json
import tomllib
from pathlib import Path


def check_publication(
    version: str, tag: str, release: object, *, release_id: int
) -> None:
    """Bind the triggering release to its documented REST API state."""
    if (
        type(release) is not dict
        or type(release_id) is not int
        or release_id <= 0
        or type(release.get("id")) is not int
        or release.get("id") != release_id
        or release.get("tag_name") != tag
    ):
        message = "Release API response does not match the triggering release"
        raise ValueError(message)
    if release.get("draft") is not False:
        message = "Publication requires a published GitHub release"
        raise ValueError(message)
    if release.get("immutable") is not True:
        message = "Publication requires an immutable GitHub release"
        raise ValueError(message)
    if tag != f"v{version}":
        message = f"Release tag {tag!r} must be 'v{version}'"
        raise ValueError(message)


def main() -> None:
    """Check release metadata against the checked-out project."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--id", type=int, required=True)
    arguments = parser.parse_args()
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    check_publication(
        project["project"]["version"],
        arguments.tag,
        json.loads(arguments.metadata.read_bytes()),
        release_id=arguments.id,
    )


if __name__ == "__main__":
    main()
