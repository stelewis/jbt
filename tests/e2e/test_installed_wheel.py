import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from tests.fixtures.synthetic_importer.synthetic_statements.adapter import (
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


def test_installed_wheel_authors_and_replays_packaged_and_external_profiles(
    tmp_path: Path,
    installed_cli: Path,
) -> None:
    repository = Path(__file__).resolve().parents[2]
    root = tmp_path / "project"
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    def run(command: str, *arguments: str) -> dict:
        return _cli(
            command,
            "--root",
            str(root),
            *arguments,
            cwd=inbox,
            executable=installed_cli,
        )

    run("init")
    accounts = {
        name: run("account", "add", name, "--kind", kind, "--currency", "USD")["id"]
        for name, kind in (
            ("Checking", "checking"),
            ("Card", "card"),
            ("External checking", "checking"),
            ("Brokerage", "brokerage"),
        )
    }
    equity = run("instrument", "add", "Example equity")["id"]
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
    ofx = repository / "examples/checking-card"
    flex = repository / "examples/brokerage"
    sources = (
        (
            "prior.ofx",
            "ofx",
            "bank-feed",
            (ofx / "prior.ofx").read_bytes(),
            ("Checking", "Card"),
        ),
        (
            "main.ofx",
            "ofx",
            "bank-feed",
            (ofx / "main.ofx").read_bytes(),
            (),
        ),
        (
            "external.json",
            "synthetic-statements",
            "synthetic-feed",
            statement.encode(),
            ("External checking",),
        ),
        (
            "flex-opening.xml",
            "ibkr-flex",
            "broker-feed",
            (flex / "flex-opening.xml").read_bytes(),
            ("Brokerage",),
        ),
        (
            "flex-activity.xml",
            "ibkr-flex",
            "broker-feed",
            (flex / "flex-activity.xml").read_bytes(),
            (),
        ),
    )
    previews = {}
    for name, importer, scope, data, bindings in sources:
        path = inbox / name
        path.write_bytes(data)
        preview = run(
            "intake",
            str(path),
            "--reference",
            name,
            "--acquired-at",
            "2026-02-02T00:00:00Z",
            "--source-scope",
            scope,
            "--importer",
            importer,
            *(("--accept-known",) if not bindings else ()),
        )
        previews[name] = preview
        if name == "flex-opening.xml":
            (token,) = preview["sections"][0]["instruments"]
            run(
                "instrument",
                "bind",
                "Example equity",
                "--source-scope",
                scope,
                "--token",
                token,
            )
        if bindings:
            run(
                "accept",
                name,
                "--fingerprint",
                preview["fingerprint"],
                *(
                    arg
                    for number, account in enumerate(bindings, 1)
                    for arg in ("--bind", str(number), account)
                ),
            )
        path.unlink()

    def point(receipt: str, section: int, index: int, *, opening: bool = False) -> dict:
        row = previews[receipt]["sections"][section - 1]["points"][index]
        return {
            "receipt": receipt,
            "section": section,
            "locator": row["locator"],
            **({"observation": row["observation"]} if opening else {}),
        }

    policies = [
        {"account": identifier, "civil_zone": "Etc/UTC", "basis": "posted"}
        for name, identifier in accounts.items()
        if name != "Brokerage"
    ] + [
        {
            "account": accounts["Brokerage"],
            "civil_zone": "Etc/UTC",
            "basis": "trade-date",
            "holdings": [{"instrument": equity, "measurement": "quantity"}],
        },
    ]
    adoptions = [
        {
            "kind": "adoption",
            "account": accounts[name],
            "start": start,
            "opening": points,
        }
        for name, start, points in (
            ("Checking", "2026-01-01", [point("prior.ofx", 1, 0, opening=True)]),
            ("Card", "2026-01-01", [point("prior.ofx", 2, 0, opening=True)]),
            ("External checking", "2026-01-01", []),
            (
                "Brokerage",
                "2026-01-05",
                [point("flex-opening.xml", 1, index, opening=True) for index in (1, 2)],
            ),
        )
    ]
    interval = previews["flex-activity.xml"]["sections"][0]["movement_intervals"][0]
    assert (interval["start"], interval["end"]) == ("2026-01-05", "2026-01-13")
    comparisons = [
        {
            "id": f"{kind}-{target}",
            "kind": kind,
            "required": True,
            "account": accounts["Brokerage"],
            "instrument": instrument,
            "start": interval["start"],
            "end": interval["end"],
            "opening": opening,
            "closing": point("flex-activity.xml", 1, 1),
            "movements": [
                {
                    "receipt": "flex-activity.xml",
                    "section": 1,
                    "part_key": interval["part_key"],
                }
            ],
        }
        for kind in ("source", "model")
        for target, instrument, opening in (
            ("cash", None, point("flex-activity.xml", 1, 0)),
            ("shares", equity, point("flex-opening.xml", 1, 2)),
        )
    ]
    (root / "policy.json").write_text(
        json.dumps({"schema_version": 1, "accounts": policies})
    )
    (root / "facts.json").write_text(
        json.dumps(
            {"schema_version": 1, "facts": adoptions, "comparisons": comparisons}
        )
    )

    report = run("build", "--as-of", "2026-01-31")
    generation = root / report["generation"]
    execution = json.loads((generation / "execution.json").read_bytes())
    project = tomllib.loads((repository / "pyproject.toml").read_text(encoding="utf-8"))
    assert execution["producer"] == {
        "kind": "release",
        "name": "jbt",
        "version": project["project"]["version"],
        "source_commit": None,
    }
    flex_profile, ofx_profile, external = execution["importers"]
    assert [
        (profile["importer_id"], profile["distribution"], profile["kind"])
        for profile in (flex_profile, ofx_profile)
    ] == [("ibkr-flex", "jbt", "release"), ("ofx", "jbt", "release")]
    assert external == {
        "importer_id": "synthetic-statements",
        "distribution": "jbt-synthetic-statements",
        "version": "1.2.3",
        "kind": "release",
        "profile": "synthetic-statements",
        "profile_version": 1,
        "contract_version": 3,
        "maximum_bytes": 16_384,
    }
    for name in ("record.json", "policy.json", "facts.json"):
        (root / name).unlink()
    root = root.rename(tmp_path / "relocated")
    assert run("verify", "--baseline", report["descriptor_digest"])["equal"]
