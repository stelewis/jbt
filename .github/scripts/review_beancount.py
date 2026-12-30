"""Review Beancount build constraints and published wheels without installing them."""

# ruff: noqa: INP001

import json
import re
import shutil
import subprocess  # nosec B404
import sys
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
lazy from collections.abc import Iterator


def _uv(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("uv")
    if not executable:
        message = "uv is required for the Beancount review"
        raise FileNotFoundError(message)
    return subprocess.run(  # noqa: S603  # nosec B603
        [executable, *args], input=stdin, text=True, capture_output=True, check=False
    )


def _compile(requirements: str, *options: str) -> subprocess.CompletedProcess[str]:
    return _uv(
        "pip",
        "compile",
        "--no-cache",
        "--no-build",
        "--no-deps",
        "--format",
        "pylock.toml",
        *options,
        "-",
        stdin=requirements,
    )


def review_tools(pins: list[str], requires_python: str) -> Iterator[str]:
    """Audit the exact build pins separately from the application lock."""
    tools: dict[str, str] = {}
    for pin in pins:
        if not re.fullmatch(r"[a-z0-9-]+==[0-9]+(?:\.[0-9]+)*", pin):
            message = f"Expected a pinned build tool, got {pin!r}"
            raise ValueError(message)
        name, version = pin.split("==")
        tools[name] = version
    with TemporaryDirectory() as directory:
        script = Path(directory) / "build-tools.py"
        script.write_text(
            "# /// script\n"
            f"# requires-python = {json.dumps(requires_python)}\n"
            f"# dependencies = {json.dumps(pins)}\n"
            "# ///\n",
            encoding="utf-8",
        )
        audit = _uv("audit", "--no-build", "--script", str(script))
        sys.stderr.write(audit.stderr + audit.stdout)
        if audit.returncode == 1:
            yield "Build-tool audit failed. Review the advisory details in the job log."
        else:
            audit.check_returncode()

    resolution = _compile(
        "\n".join(pin.replace("==", ">=") for pin in pins), "--universal"
    )
    sys.stderr.write(resolution.stderr)
    resolution.check_returncode()
    for package in tomllib.loads(resolution.stdout)["packages"]:
        name, latest = package["name"], package["version"]
        if latest != tools[name]:
            yield f"Build tool `{name}`: `{tools[name]}` -> `{latest}`. Refresh hashes."


def review_wheels(version: str, python: str) -> Iterator[str]:
    """Probe compatible published wheels, not locally built cached wheels."""
    for platform in (
        "x86_64-unknown-linux-gnu",
        "x86_64-apple-darwin",
        "aarch64-apple-darwin",
    ):
        probe = _compile(
            f"beancount>={version}\n",
            "--python-version",
            python,
            "--python-platform",
            platform,
        )
        if probe.returncode == 1 and (
            "no usable wheels" in probe.stderr
            or "no wheels with a matching" in probe.stderr
        ):
            continue
        if probe.returncode:
            sys.stderr.write(probe.stderr)
            probe.check_returncode()
        wheel = tomllib.loads(probe.stdout)["packages"][0]["version"]
        yield f"Beancount `{wheel}` has a Python {python} wheel for `{platform}`."


def main() -> None:
    """Produce one Markdown list for the run summary and tracking issue."""
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    pins = project["tool"]["uv"]["build-constraint-dependencies"]
    lock = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))
    version = next(p["version"] for p in lock["package"] if p["name"] == "beancount")
    python = Path(".python-version").read_text(encoding="utf-8").strip()
    findings = [
        *review_tools(
            [pin["requirement"] for pin in pins], project["project"]["requires-python"]
        ),
        *review_wheels(version, python),
    ]
    for finding in findings:
        sys.stdout.write(f"- {finding}\n")


if __name__ == "__main__":
    main()
