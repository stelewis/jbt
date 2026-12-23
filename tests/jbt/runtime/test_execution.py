import json
import sys
from hashlib import sha256
from importlib import metadata
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from tests.fixtures.installed_importers import Distribution, install_importers
from tests.fixtures.synthetic_importer.synthetic_statements.adapter import importer

from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json
from jbt.runtime.execution import (
    ObservedExecution,
    decode_execution,
    observe_execution,
    select_importers,
)

if TYPE_CHECKING:
    from pathlib import Path

_REAL_ENTRY_LOAD = metadata.EntryPoint.load


@pytest.mark.parametrize(
    ("names", "entries", "error"),
    [
        (("a", "missing"), ("a = plugin:adapter",), "importer_missing: missing"),
        (("a",), ("a = plugin:adapter", "a = plugin:second"), "importer_duplicate: a"),
        (("a", "z"), ("a = plugin:adapter", "z = ..bad"), "importer_metadata: z"),
        (("a", "z"), ("a = plugin:adapter", "z"), "importer_metadata: z"),
        (
            ("a", "z"),
            ("a = plugin:adapter", "[jbt.importers", "z = plugin:other"),
            "importer_metadata: z",
        ),
    ],
)
def test_all_names_resolve_before_any_plugin_load(
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
    names: tuple[str, ...],
    entries: tuple[str, ...],
    error: str,
) -> None:
    owner = install_importers(
        monkeypatch, {"a": lambda: pytest.fail("loaded before preflight finished")}
    )
    owner.entries = "\n".join(("[jbt.importers]", *entries))
    with pytest.raises(ContractError, match=rf"^{error}$"):
        select_importers(release_execution, names)


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("duplicate", "distribution_duplicate"),
        ("missing_version", "distribution_metadata"),
        ("ambiguous_origin", "importer_metadata"),
        ("changed_producer", "importer_distribution"),
    ],
)
def test_selected_owner_metadata_must_be_unambiguous_before_load(
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    code: str,
) -> None:
    owner = install_importers(
        monkeypatch,
        {"example": lambda: pytest.fail("invalid owner loaded")},
        package="jbt" if fault == "changed_producer" else "Example",
        version="1",
    )
    if fault == "duplicate":
        monkeypatch.setattr(
            metadata, "distributions", lambda **_: [owner, Distribution("example")]
        )
    elif fault == "missing_version":
        del owner.fields["Version"]
    elif fault == "ambiguous_origin":
        owner.direct_url = '{"archive_info":{},"dir_info":{}}'
    with pytest.raises(ContractError, match=f"^{code}: example$"):
        select_importers(release_execution, ("example",))


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"extract": None}, "importer_protocol"),
        ({"extract": dict}, "importer_protocol"),
        ({"contract_version": 1}, "importer_contract_version"),
        ({"contract_version": True}, "importer_contract_version"),
        ({"profile_version": 0}, "importer_profile"),
        ({"profile_version": -1}, "importer_profile"),
        ({"profile_version": True}, "importer_profile"),
        ({"maximum_bytes": 0}, "importer_profile"),
    ],
)
def test_rejects_unsupported_plugin_contract(
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
    change: dict,
    code: str,
) -> None:
    plugin = SimpleNamespace(
        **{
            "contract_version": 3,
            "profile": "synthetic",
            "profile_version": 1,
            "maximum_bytes": 1,
            "extract": lambda _data, _context: {},
            **change,
        }
    )
    install_importers(monkeypatch, {"synthetic": lambda: plugin})
    with pytest.raises(ContractError, match=code):
        select_importers(release_execution, ("synthetic",))


def test_preflight_validates_call_shape_without_evaluating_plugin_annotations(
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "synthetic-statements"
    install_importers(
        monkeypatch,
        {name: lambda: importer},
        package="jbt-synthetic-statements",
        version="1.2.3",
    )
    selected = select_importers(release_execution, (name,))
    execution = selected.record
    assert selected.importers == {name: importer}
    assert execution.is_release
    assert execution.canonical.value["importers"][0]["distribution"] == (
        "jbt-synthetic-statements"
    )


def test_unselected_plugins_never_load_and_owner_controls_replay_eligibility(
    release_execution: ObservedExecution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = SimpleNamespace(
        contract_version=3,
        profile="synthetic",
        profile_version=2,
        maximum_bytes=1,
        extract=lambda _data, _context: {},
    )
    owner = install_importers(
        monkeypatch,
        {"synthetic": lambda: plugin, "unused": lambda: pytest.fail("unused loaded")},
        package="Plugin",
        version="1.0",
    )
    selection = select_importers(release_execution, ("synthetic",))
    release = selection.record
    assert selection.importers == {"synthetic": plugin}
    assert release.is_release
    assert release.canonical.value["importers"][0]["distribution"] == "plugin"
    assert release.canonical.value["importers"][0]["profile_version"] == 2
    for direct_url in (
        '{"dir_info":{"editable":false}}',
        '{"vcs_info":{"commit_id":"invented-commit"}}',
    ):
        owner.direct_url = direct_url
        development = select_importers(release_execution, ("synthetic",)).record
        assert not development.is_release
        assert development.canonical.digest != release.canonical.digest
        assert development.producer_digest == release.producer_digest


@pytest.fixture
def release_producer() -> dict:
    return {
        "kind": "release",
        "name": "jbt",
        "version": "1.0",
        "source_commit": None,
    }


def test_unrelated_broken_and_duplicate_installations_do_not_change_execution(
    release_producer: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metadata, "distributions", metadata.Distribution.discover)
    monkeypatch.setattr(metadata.EntryPoint, "load", _REAL_ENTRY_LOAD)
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    producer = tmp_path / "jbt-1.0.dist-info"
    producer.mkdir()
    (producer / "METADATA").write_text("Name: JBT\nVersion: 1.0\n")
    (producer / "entry_points.txt").write_text(
        "[jbt.importers]\nexample = tests.fixtures.synthetic_importer."
        "synthetic_statements.adapter:importer\n"
        "[other.plugins]\nunparseable line\n"
    )
    monkeypatch.setenv("PATH", "")
    observed = observe_execution()
    selected = select_importers(observed, ("example",))
    for version in ("1", "2"):
        unused = tmp_path / f"unused-{version}.dist-info"
        unused.mkdir()
        (unused / "entry_points.txt").write_bytes(
            b"[other.plugins]\nexample\nbroken = \xff\n"
        )
    assert observe_execution() == observed
    assert select_importers(observed, ("example",)) == selected
    assert observed.is_release
    assert observed.producer_version == "1.0"
    assert observed.canonical.value["producer"] == release_producer
    assert b'"schema_version":1' in observed.canonical.content
    assert observed.canonical.digest == sha256(observed.canonical.content).hexdigest()
    assert (
        observed.producer_digest
        == sha256(
            encode_json(
                {"kind": "release", "name": "jbt", "version": "1.0"},
                integer_strings=False,
            )
        ).hexdigest()
    )
    assert (
        decode_execution(observed.canonical.content).canonical.value
        == observed.canonical.value
    )


def test_discovery_finds_hidden_owners_before_stdlib_deduplication(
    release_execution: ObservedExecution,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metadata, "distributions", metadata.Distribution.discover)
    paths = [tmp_path / name for name in ("provider", "shadow", "competitor")]
    for path, package, version, exports in (
        (paths[0], "provider", "1", True),
        (paths[1], "competitor", "1", False),
        (paths[2], "competitor", "2", True),
    ):
        distribution = path / f"{package}-{version}.dist-info"
        distribution.mkdir(parents=True)
        (distribution / "METADATA").write_text(f"Name: {package}\nVersion: {version}\n")
        if exports:
            (distribution / "entry_points.txt").write_text(
                "[jbt.importers]\nexample = somewhere:importer\n"
            )
    monkeypatch.setattr(
        metadata.EntryPoint, "load", lambda _: pytest.fail("loaded ambiguous entry")
    )
    for order in (paths, list(reversed(paths))):
        monkeypatch.setattr(sys, "path", [str(path) for path in order])
        with pytest.raises(ContractError, match=r"^importer_duplicate: example$"):
            select_importers(release_execution, ("example",))


def test_missing_core_metadata_is_a_located_selected_owner_failure(
    release_execution: ObservedExecution,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    distribution = tmp_path / "example-1.dist-info"
    distribution.mkdir()
    (distribution / "entry_points.txt").write_text(
        "[jbt.importers]\nexample = somewhere:importer\n"
    )
    monkeypatch.setattr(metadata, "distributions", metadata.Distribution.discover)
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    monkeypatch.setattr(
        metadata.EntryPoint, "load", lambda _: pytest.fail("loaded incomplete owner")
    )
    with pytest.raises(ContractError, match=r"^distribution_metadata: example$"):
        select_importers(release_execution, ("example",))


def test_execution_documents_are_detached_from_selection_facts(
    release_execution: ObservedExecution, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_importers(monkeypatch, {"synthetic": lambda: importer})
    selected = select_importers(release_execution, ("synthetic",))
    original = selected.record
    detached = original.canonical.value
    detached["producer"]["version"] = "elsewhere"
    detached["runtime"]["platform"] = "elsewhere"
    detached["importers"][0]["kind"] = "development"
    detached["importers"].clear()
    assert original == decode_execution(original.content)
    assert original.digest == sha256(original.content).hexdigest()
    assert original.is_release
    assert original.producer_version == "0.1.0a1"
    assert select_importers(original, ("synthetic",)) == selected


def test_ordinary_wheel_install_is_release_without_a_stamp(
    release_producer: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    direct_url = json.dumps(
        {
            "url": "file:///private-location/jbt-1.0-py3-none-any.whl",
            "archive_info": {"hashes": {"sha256": "a" * 64}},
        }
    )
    monkeypatch.setattr(
        metadata,
        "distributions",
        lambda **_: [Distribution("jbt", direct_url=direct_url)],
    )
    observed = observe_execution()
    assert observed.is_release
    assert observed.canonical.value["producer"] == release_producer
    assert b"private-location" not in observed.canonical.content
    assert b"archive_info" not in observed.canonical.content


@pytest.mark.parametrize(
    ("information", "commit"),
    [
        ({"dir_info": {"editable": True}}, None),
        ({"dir_info": {"editable": False}}, None),
        ({"dir_info": {}}, None),
        ({"vcs_info": {"vcs": "git", "commit_id": "a" * 40}}, "a" * 40),
    ],
)
def test_source_installs_are_development(
    release_producer: dict,
    monkeypatch: pytest.MonkeyPatch,
    information: dict,
    commit: str | None,
) -> None:
    direct_url = json.dumps({"url": "file:///private-source", **information})
    monkeypatch.setattr(
        metadata,
        "distributions",
        lambda **_: [Distribution("jbt", direct_url=direct_url)],
    )
    observed = observe_execution()
    assert not observed.is_release
    assert observed.canonical.value["producer"] == {
        **release_producer,
        "kind": "development",
        "source_commit": commit,
    }
    assert b"private-source" not in observed.canonical.content


def test_development_observation_does_not_identify_mutable_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    distribution = Distribution(
        "jbt",
        direct_url=json.dumps(
            {"url": "file:///first-checkout", "dir_info": {"editable": True}}
        ),
    )
    monkeypatch.setattr(metadata, "distributions", lambda **_: [distribution])
    first = observe_execution()
    distribution.direct_url = json.dumps(
        {"url": "file:///other-checkout", "dir_info": {"editable": True}}
    )
    second = observe_execution()
    assert not second.is_release
    assert first == second


@pytest.mark.parametrize(
    "direct_url",
    [
        "private invalid metadata",
        "[]",
        "{}",
        '{"dir_info":[]}',
        '{"archive_info":null}',
        '{"dir_info":{},"archive_info":{}}',
        '{"dir_info":{"editable":"true"}}',
        '{"dir_info":{"editable":0}}',
        '{"vcs_info":{}}',
        '{"vcs_info":{"commit_id":null}}',
        '{"vcs_info":{"commit_id":""}}',
        '{"vcs_info":{"commit_id":42}}',
    ],
)
def test_bad_direct_install_metadata_fails_safely(
    monkeypatch: pytest.MonkeyPatch, direct_url: str
) -> None:
    monkeypatch.setattr(
        metadata,
        "distributions",
        lambda **_: [Distribution("jbt", direct_url=direct_url)],
    )
    with pytest.raises(ContractError) as error:
        observe_execution()
    assert str(error.value) == "producer_metadata: execution.producer"


@pytest.mark.parametrize(
    ("names", "versions", "code"),
    [
        ([None], ["1"], "distribution_metadata"),
        (["jbt"], [None], "distribution_metadata"),
        (["wrong"], ["1"], "producer_distribution"),
        (["jbt", "JBT"], ["1.0", "1.0"], "distribution_duplicate"),
        ([], [], "distribution_missing"),
    ],
)
def test_bad_producer_metadata_fails_safely(
    monkeypatch: pytest.MonkeyPatch,
    names: list[str | None],
    versions: list[str | None],
    code: str,
) -> None:
    distributions = [
        Distribution(name, version)
        for name, version in zip(names, versions, strict=True)
    ]
    monkeypatch.setattr(metadata, "distributions", lambda **_: distributions)
    with pytest.raises(ContractError) as error:
        observe_execution()
    assert error.value.code == code


@pytest.mark.parametrize("field", ["Name", "Version"])
def test_duplicate_metadata_headers_fail(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    distribution = Distribution("jbt")
    distribution.fields[field] = distribution.fields[field]
    monkeypatch.setattr(metadata, "distributions", lambda **_: [distribution])
    with pytest.raises(ContractError, match="distribution_metadata"):
        observe_execution()


def test_runtime_changes_observation_not_producer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metadata, "distributions", lambda **_: [Distribution("jbt")])
    first = observe_execution()
    monkeypatch.setattr("jbt.runtime.execution.platform.system", lambda: "OtherOS")
    second = observe_execution()
    assert first.canonical.digest != second.canonical.digest
    assert first.producer_digest == second.producer_digest


def test_release_version_is_identity_and_source_commit_is_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metadata, "distributions", lambda **_: [Distribution("jbt")])
    document = observe_execution().canonical.value
    observations = []
    for commit in ("a" * 40, "c" * 40, None):
        document["producer"]["source_commit"] = commit
        observations.append(
            decode_execution(encode_json(document, integer_strings=False))
        )
    assert len({observed.canonical.digest for observed in observations}) == 3
    assert len({observed.producer_digest for observed in observations}) == 1
    assert all(observed.is_release for observed in observations)
    monkeypatch.setattr(
        metadata, "distributions", lambda **_: [Distribution("jbt", "2.0")]
    )
    assert observe_execution().producer_digest != observations[0].producer_digest


@pytest.mark.parametrize(
    ("owners", "code"),
    [
        ([("a", "jbt", "different")], "importer_distribution"),
        ([("a", "My_Plugin", "1")], "importer_distribution"),
        ([("a", "pkg", "1"), ("b", "pkg", "2")], "importer_distribution"),
        ([("b", "pkg", "1"), ("a", "pkg", "1")], "importer_order_unique"),
        ([("a", "pkg", "1"), ("a", "pkg", "1")], "importer_order_unique"),
    ],
)
def test_retained_importers_have_sorted_unique_ids_and_consistent_owners(
    release_execution: ObservedExecution, owners: list[tuple[str, str, str]], code: str
) -> None:
    document = release_execution.canonical.value
    document["importers"] = [
        {
            "importer_id": identifier,
            "distribution": owner,
            "version": version,
            "kind": "release",
            "profile": "example",
            "profile_version": 1,
            "contract_version": 3,
            "maximum_bytes": 1,
        }
        for identifier, owner, version in owners
    ]
    with pytest.raises(ContractError, match=code):
        decode_execution(encode_json(document, integer_strings=False))


def test_decode_rejects_noncanonical_and_duplicate_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metadata, "distributions", lambda **_: [Distribution("jbt")])
    observed = observe_execution()
    for payload in (
        observed.canonical.content.rstrip(b"\n"),
        json.dumps(observed.canonical.value).encode(),
        observed.canonical.content.replace(
            b'"schema_version":1', b'"schema_version":1,"schema_version":1'
        ),
        observed.canonical.content.replace(
            b'"schema_version":1', b'"schema_version":true'
        ),
        b"\xff",
        b"{}",
    ):
        with pytest.raises(ContractError):
            decode_execution(payload)
