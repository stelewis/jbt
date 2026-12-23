"""Observe installed producer and runtime facts without provisioning or hashing code."""

import json
import platform
import re
from annotationlib import Format
from copy import deepcopy
from dataclasses import asdict, dataclass
from importlib import metadata
from inspect import signature
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from jbt.artifacts.documents import JsonDocument
from jbt.artifacts.integrity import byte_digest
from jbt.contracts.primitives import (
    ContractError,
    require,
    validate_identifier,
    validate_text,
)
from jbt.domain.canonical import encode_json
from jbt.domain.ids import SemanticKey
from jbt.extraction import (
    CONTRACT_VERSION,
    ExtractionContext,
    ExtractionError,
    Importer,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

_DIST_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_NAME = re.compile(_DIST_NAME)
_SEPARATORS = re.compile(r"[-_.]+")
_IMPORTER_GROUP = "jbt.importers"
_GROUP_HEADER = f"[{_IMPORTER_GROUP}]"
_EXTRA_NAMES = rf"{_DIST_NAME}(?:\s*,\s*{_DIST_NAME})*"
_ENTRY_TARGET = re.compile(
    rf"(?P<module>[\w.]+)(?:\s*:\s*(?P<attribute>[\w.]+))?"
    rf"(?:\s*\[\s*(?:{_EXTRA_NAMES})?\s*\])?"
)


@dataclass(frozen=True, slots=True)
class ObservedExecution:
    """Canonical execution observation and release replay eligibility."""

    _canonical: JsonDocument[dict]
    producer_digest: str
    is_release: bool
    producer_version: str

    @property
    def canonical(self) -> JsonDocument[dict]:
        """Return a detached document; modifying it cannot change the observation."""
        return deepcopy(self._canonical)

    @property
    def content(self) -> bytes:
        """Return retained bytes without constructing a document."""
        return self._canonical.content

    @property
    def digest(self) -> str:
        """Return the digest of the complete execution observation."""
        return self._canonical.digest


def decode_execution(payload: bytes) -> ObservedExecution:
    """Validate a closed canonical record of the selected software."""
    require(type(payload) is bytes, "execution_encoding", "execution")
    try:
        canonical = JsonDocument.read(
            payload, path="execution", schema_id="execution_record_schema"
        )
    except ValueError, RecursionError:
        code = "execution_record"
        raise ContractError(code, "execution") from None
    return _observed(canonical)


def _observed(canonical: JsonDocument[dict]) -> ObservedExecution:
    document = canonical.value
    producer = document["producer"]
    owners = {"jbt": (producer["version"], producer["kind"])}
    importers = document["importers"]
    identifiers = [item["importer_id"] for item in importers]
    require(
        identifiers == sorted(set(identifiers)),
        "importer_order_unique",
        "execution.importers",
    )
    for item in importers:
        owner = item["distribution"]
        identity = (item["version"], item["kind"])
        require(
            _NAME.fullmatch(owner) is not None
            and _SEPARATORS.sub("-", owner).lower() == owner
            and owners.setdefault(owner, identity) == identity,
            "importer_distribution",
            "execution.importers",
        )
    return ObservedExecution(
        canonical,
        byte_digest(
            encode_json(
                {key: producer[key] for key in ("kind", "name", "version")},
                integer_strings=False,
            )
        ),
        producer["kind"] == "release"
        and all(item["kind"] == "release" for item in document["importers"]),
        producer["version"],
    )


type _InstallKind = Literal["release", "development"]


@dataclass(frozen=True, slots=True)
class _InstalledDistribution:
    name: str
    version: str
    kind: _InstallKind
    source_commit: str | None


def _install_origin(
    direct_url: str | None, *, location: str, code: str
) -> tuple[_InstallKind, str | None]:
    if direct_url is None:
        return "release", None

    try:
        direct = json.loads(direct_url)
    except TypeError, ValueError, RecursionError:
        raise ContractError(code, location) from None
    require(type(direct) is dict, code, location)
    kinds = [key for key in ("archive_info", "dir_info", "vcs_info") if key in direct]
    require(len(kinds) == 1 and type(direct[kinds[0]]) is dict, code, location)
    if kinds[0] == "archive_info":
        return "release", None
    if kinds[0] == "dir_info":
        require(type(direct["dir_info"].get("editable", False)) is bool, code, location)
        return "development", None
    commit = direct["vcs_info"].get("commit_id")
    require(type(commit) is str and bool(commit), code, location)
    validate_text(commit, location)
    return "development", commit


def _unique_distribution(name: str, location: str) -> metadata.Distribution:
    matches = tuple(metadata.distributions(name=name))
    require(bool(matches), "distribution_missing", location)
    require(len(matches) == 1, "distribution_duplicate", location)
    return matches[0]


def _installed_identity(
    distribution: metadata.Distribution, *, location: str, origin_code: str
) -> _InstalledDistribution:
    try:
        fields = distribution.metadata
        names = fields.get_all("Name") or []
        versions = fields.get_all("Version") or []
        require(
            len(names) == len(versions) == 1
            and type(names[0]) is str
            and _NAME.fullmatch(names[0]) is not None
            and type(versions[0]) is str,
            "distribution_metadata",
            location,
        )
        validate_identifier(versions[0], location)
        kind, commit = _install_origin(
            distribution.read_text("direct_url.json"),
            location=location,
            code=origin_code,
        )
        return _InstalledDistribution(
            _SEPARATORS.sub("-", names[0]).lower(), versions[0], kind, commit
        )
    except ContractError:
        raise
    except OSError, TypeError, ValueError:
        code = "distribution_metadata"
        raise ContractError(code, location) from None


def observe_execution() -> ObservedExecution:
    """Capture the installed producer and runtime without importing packages."""
    producer = _installed_identity(
        _unique_distribution("jbt", "execution.producer"),
        location="execution.producer",
        origin_code="producer_metadata",
    )
    require(producer.name == "jbt", "producer_distribution", "execution.producer")
    return _observed(
        JsonDocument.encode(
            {
                "schema_version": 1,
                "producer": asdict(producer),
                "runtime": {
                    "implementation": platform.python_implementation(),
                    "version": platform.python_version(),
                    "platform": platform.system(),
                    "architecture": platform.machine(),
                },
                "importers": [],
            },
            schema_id="execution_record_schema",
        )
    )


@dataclass(frozen=True, slots=True)
class SelectedExecution:
    """Observed provenance paired with the adapters that established it."""

    record: ObservedExecution
    importers: Mapping[str, Importer]


def _requested_declarations(
    distribution: metadata.Distribution, names: set[str]
) -> Iterable[tuple[str, str]]:
    try:
        text = distribution.read_text("entry_points.txt")
    except UnicodeDecodeError as error:
        # A bad byte in an unrelated section does not affect a selected entry.
        text = error.object.decode("utf-8", errors="surrogateescape")
    header = ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.startswith("["):
            header = line if line[1:].partition("]")[0] == _IMPORTER_GROUP else ""
        elif header and line and not line.startswith(("#", ";")):
            name, separator, target = line.partition("=")
            name = name.rstrip()
            if not separator and name not in names:
                name = name.split(maxsplit=1)[0].partition(":")[0]
            if name in names:
                yield name, target.strip() if header == _GROUP_HEADER else ""


def _preflight(
    names: tuple[str, ...],
    *,
    producer: Mapping[str, object],
) -> dict[str, tuple[metadata.EntryPoint, _InstalledDistribution]]:
    requested = set(names)
    declarations: dict[str, list[tuple[metadata.Distribution, str]]] = {
        name: [] for name in sorted(requested)
    }
    if not declarations:
        return {}
    for name in declarations:
        SemanticKey(name)
    for distribution in metadata.distributions():
        for name, target in _requested_declarations(distribution, requested):
            declarations[name].append((distribution, target))

    selected = {}
    owners: dict[str, metadata.Distribution] = {}
    for name, matches in declarations.items():
        require(bool(matches), "importer_missing", name)
        require(len(matches) == 1, "importer_duplicate", name)
        distribution, target = matches[0]
        match = _ENTRY_TARGET.fullmatch(target)
        if match is None or any(
            not part.isidentifier()
            for value in (match["module"], match["attribute"])
            if value is not None
            for part in value.split(".")
        ):
            code = "importer_metadata"
            raise ContractError(code, name)
        owner = _installed_identity(
            distribution, location=name, origin_code="importer_metadata"
        )
        if owner.name not in owners:
            _unique_distribution(owner.name, name)
            owners[owner.name] = distribution
        else:
            require(owners[owner.name] is distribution, "distribution_duplicate", name)
        require(
            owner.name != "jbt"
            or (owner.version, owner.kind) == (producer["version"], producer["kind"]),
            "importer_distribution",
            name,
        )
        selected[name] = (metadata.EntryPoint(name, target, _IMPORTER_GROUP), owner)
    return selected


def select_importers(
    execution: ObservedExecution, names: tuple[str, ...]
) -> SelectedExecution:
    """Resolve every name from metadata before loading only selected adapters."""
    document = execution.canonical.value
    selected = _preflight(names, producer=document["producer"])
    plugins = {}
    records = []
    for name, (entry, owner) in selected.items():
        try:
            plugin = entry.load()
        except ImportError, AttributeError, ValueError, TypeError:
            code = "importer_load"
            raise ExtractionError(code, name) from None
        require(isinstance(plugin, Importer), "importer_protocol", name)
        require(callable(plugin.extract), "importer_protocol", name)
        try:
            signature(plugin.extract, annotation_format=Format.STRING).bind(
                b"", ExtractionContext("preflight", "0" * 64, name)
            )
        except TypeError, ValueError:
            code = "importer_protocol"
            raise ContractError(code, name) from None
        require(
            type(plugin.contract_version) is int
            and plugin.contract_version == CONTRACT_VERSION,
            "importer_contract_version",
            name,
        )
        require(
            type(plugin.profile) is str
            and bool(plugin.profile)
            and type(plugin.profile_version) is int
            and plugin.profile_version > 0
            and type(plugin.maximum_bytes) is int
            and plugin.maximum_bytes > 0,
            "importer_profile",
            name,
        )
        SemanticKey(plugin.profile)
        plugins[name] = plugin
        records.append(
            {
                "importer_id": name,
                "distribution": owner.name,
                "version": owner.version,
                "kind": owner.kind,
                "profile": plugin.profile,
                "profile_version": plugin.profile_version,
                "contract_version": plugin.contract_version,
                "maximum_bytes": plugin.maximum_bytes,
            }
        )
    if records == document["importers"]:
        return SelectedExecution(execution, MappingProxyType(plugins))
    document["importers"] = records
    return SelectedExecution(
        _observed(JsonDocument.encode(document, schema_id="execution_record_schema")),
        MappingProxyType(plugins),
    )
