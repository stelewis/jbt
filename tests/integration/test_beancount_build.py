"""Beancount build review outcomes that affect the scheduled issue."""

import runpy
import subprocess  # nosec B404
from unittest.mock import patch

import pytest


def test_first_wheel_prompts_review_but_lookup_errors_fail() -> None:
    review = runpy.run_path(".github/scripts/review_beancount.py")["review_wheels"]
    missing = subprocess.CompletedProcess(["uv"], 1, "", "has no usable wheels")
    incompatible = subprocess.CompletedProcess(
        ["uv"], 1, "", "has no wheels with a matching Python ABI tag"
    )
    found = subprocess.CompletedProcess(
        ["uv"], 0, '[[packages]]\nname="beancount"\nversion="3.3.0"', ""
    )
    failed = subprocess.CompletedProcess(["uv"], 1, "", "failed to fetch index")
    with patch.object(
        subprocess, "run", side_effect=[missing, found, incompatible, failed]
    ):
        (notice,) = review("3.2.3", "3.15")
        assert "3.3.0" in notice
        assert "x86_64-apple-darwin" in notice
        with pytest.raises(subprocess.CalledProcessError):
            list(review("3.2.3", "3.15"))


def test_build_advisory_and_upgrade_both_reach_report() -> None:
    review = runpy.run_path(".github/scripts/review_beancount.py")["review_tools"]
    audit = subprocess.CompletedProcess(["uv"], 1, "advisory", "")
    latest = subprocess.CompletedProcess(
        ["uv"], 0, '[[packages]]\nname="meson"\nversion="1.10.0"', ""
    )
    with patch.object(subprocess, "run", side_effect=[audit, latest]):
        warning, update = review(["meson==1.9.0"], ">=3.15")
    assert "audit failed" in warning
    assert "1.9.0" in update
    assert "1.10.0" in update
