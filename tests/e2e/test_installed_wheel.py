import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from tests.fixtures.synthetic_importer.synthetic_statements.adapter import (
    SECTION,
    Entry,
    Statement,
)

pytestmark = pytest.mark.e2e


def _install_tool(wheel: Path, plugin: Path, directory: Path) -> Path:
    uv = shutil.which("uv")
    assert uv is not None
    completed = subprocess.run(  # noqa: S603 - isolated ordinary tool provisioning
        [
            uv,
            "tool",
            "install",
            "--python",
            sys.executable,
            "--from",
            str(wheel),
            "--with",
            str(plugin),
            "jbt",
        ],
        cwd=directory,
        env={
            **os.environ,
            "UV_TOOL_DIR": str(directory / "tools"),
            "UV_TOOL_BIN_DIR": str(directory / "bin"),
        },
        capture_output=True,
        check=False,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr.decode()
    return directory / "bin/jbt"


def _build_importer(project: Path, directory: Path) -> Path:
    uv = shutil.which("uv")
    assert uv is not None
    completed = subprocess.run(  # noqa: S603 - package the synthetic importer
        [
            uv,
            "build",
            "--wheel",
            "--no-sources",
            "--out-dir",
            str(directory),
        ],
        cwd=project,
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    (wheel,) = directory.glob("*.whl")
    return wheel


def _cli(*arguments: str, executable: Path, cwd: Path) -> dict:
    completed = subprocess.run(  # noqa: S603 - installed CLI, synthetic test arguments
        [str(executable), *arguments],
        cwd=cwd,
        env={**os.environ, "PATH": ""},
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


@pytest.fixture(scope="session")
def installed_cli(
    tmp_path_factory: pytest.TempPathFactory, pytestconfig: pytest.Config
) -> Path:
    directory = tmp_path_factory.mktemp("installed-cli")
    repository = Path(__file__).resolve().parents[2]
    selected = pytestconfig.getoption("release_wheel")
    if not isinstance(selected, Path) or not selected.is_file():
        pytest.fail("Supply an existing wheel with --release-wheel")
    plugin = _build_importer(
        repository / "tests/fixtures/synthetic_importer", directory / "plugin"
    )
    return _install_tool(selected.resolve(), plugin, directory)


def test_installed_wheel_builds_with_packaged_and_external_importers(
    tmp_path: Path,
    project_document: dict,
    installed_cli: Path,
) -> None:
    repository = Path(__file__).resolve().parents[2]
    root = tmp_path / "project"
    root.mkdir()
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    statement = Statement(
        "2026-01-01",
        "2026-02-01",
        115,
        (
            Entry("credit", "2026-01-12", 20, "Invented income"),
            Entry("debit", "2026-01-20", -5, "Invented expense"),
        ),
        complete=True,
        replaces=None,
    )
    sources = (
        (
            "prior.ofx",
            "ofx",
            "bank-feed",
            (
                repository / "tests/jbt/importers/fixtures_synthetic/prior.ofx"
            ).read_bytes(),
        ),
        (
            "opening.json",
            "synthetic-statements",
            "synthetic-feed",
            Statement(
                "2025-12-31", "2026-01-01", 100, (), complete=True, replaces=None
            ).encode(),
        ),
        ("main.json", "synthetic-statements", "synthetic-feed", statement.encode()),
    )
    accessions = []
    for name, importer, scope, data in sources:
        path = inbox / name
        path.write_bytes(data)
        receipt = _cli(
            "acquire",
            "--root",
            str(root),
            str(path),
            "--retry-key",
            name,
            "--acquired-at",
            "2026-02-02T00:00:00Z",
            "--source-scope",
            scope,
            "--importer",
            importer,
            cwd=inbox,
            executable=installed_cli,
        )
        accessions.append(receipt["accession_id"])
    project_document["sources"] = accessions
    account = next(d for d in project_document["declarations"] if d["key"] == "bank")
    account["payload"]["bindings"].append(
        {
            "source_scope_id": "synthetic-feed",
            "source_section": SECTION,
            "source_position_key": None,
        }
    )
    project_path = root / "project.json"
    project_path.write_text(json.dumps(project_document))
    report = _cli(
        "build",
        "--root",
        str(root),
        "--project",
        "project.json",
        cwd=tmp_path,
        executable=installed_cli,
    )
    generation = root / report["generation"]
    execution = json.loads((generation / "execution.json").read_bytes())
    project = tomllib.loads((repository / "pyproject.toml").read_text(encoding="utf-8"))
    assert execution["producer"] == {
        "kind": "release",
        "name": "jbt",
        "version": project["project"]["version"],
        "source_commit": None,
    }
    builtin, external = execution["importers"]
    assert builtin["importer_id"] == "ofx"
    assert builtin["distribution"] == "jbt"
    assert builtin["kind"] == "release"
    assert external == {
        "importer_id": "synthetic-statements",
        "distribution": "jbt-synthetic-statements",
        "version": "1.2.3",
        "kind": "release",
        "profile": "synthetic-statements",
        "profile_version": 1,
        "contract_version": 1,
        "maximum_bytes": 16_384,
    }
