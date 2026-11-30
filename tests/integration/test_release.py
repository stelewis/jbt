import runpy

import pytest

_RELEASE: dict[str, object] = {
    "id": 7,
    "tag_name": "v1.0",
    "immutable": True,
    "draft": False,
}


def _check(version: str, release: dict[str, object]) -> None:
    check_publication = runpy.run_path(".github/scripts/check_publication.py")[
        "check_publication"
    ]
    check_publication(version, "v1.0", release, release_id=7)


def test_published_immutable_release_matches_project() -> None:
    _check("1.0", _RELEASE)


@pytest.mark.parametrize(
    ("release", "version", "error"),
    [
        ({**_RELEASE, "id": 8}, "1.0", "triggering release"),
        ({**_RELEASE, "tag_name": "v2.0"}, "1.0", "triggering release"),
        ({**_RELEASE, "draft": True}, "1.0", "published GitHub release"),
        ({**_RELEASE, "immutable": False}, "1.0", "immutable GitHub release"),
        ({**_RELEASE, "immutable": 1}, "1.0", "immutable GitHub release"),
        (_RELEASE, "2.0", "Release tag"),
    ],
)
def test_publication_refuses_unqualified_release(
    release: dict[str, object], version: str, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        _check(version, release)
