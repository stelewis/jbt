from __future__ import annotations

import json
import sys
from datetime import date
from typing import TYPE_CHECKING

import pytest

from jbt import cli
from jbt.artifacts.beancount.policy import BeancountProjectionError
from jbt.domain.decisions import IdentityMode
from jbt.domain.errors import IdentityError, NumericLimitError
from jbt.domain.quantity import FactKind
from jbt.runtime import execution, record
from jbt.runtime.review import commands, view
from jbt.runtime.review.requests import (
    DocumentLinkRequest,
    IdentityRequest,
    LifecycleLinkRequest,
    RevisionRequest,
    TransferRequest,
)
from jbt.storage.acquisition import read_receipt

if TYPE_CHECKING:
    from pathlib import Path


def arguments(monkeypatch: pytest.MonkeyPatch, *values: str) -> None:
    monkeypatch.setattr(sys, "argv", ["jbt", *values])


def test_help_has_only_local_financial_commands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments(monkeypatch, "--help")
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0
    text = capsys.readouterr().out
    assert "intake" in text
    assert "prepare" not in text
    assert "environment" not in text


@pytest.mark.parametrize(
    ("command", "options", "method", "expected"),
    [
        ("review", (), "show", {"identifier": None}),
        ("show", ("target",), "show", {"identifier": "target"}),
        (
            "decide",
            (
                "--key",
                "move",
                "--reason",
                "review",
                "transfer",
                "--outgoing",
                "a" * 64,
                "--outgoing",
                "b" * 64,
                "--commodity",
                "NZD",
            ),
            "decide",
            {
                "decision_key": "move",
                "reason": "review",
                "supersede": None,
                "request": TransferRequest(("a" * 64, "b" * 64), (), "NZD"),
            },
        ),
        (
            "decide",
            (
                "--key",
                "receipt",
                "--reason",
                "review",
                "document",
                "--target",
                "a" * 64,
                "--document",
                "b" * 64,
                "--document",
                "c" * 64,
            ),
            "decide",
            {
                "decision_key": "receipt",
                "reason": "review",
                "supersede": None,
                "request": DocumentLinkRequest("a" * 64, ("b" * 64, "c" * 64)),
            },
        ),
        (
            "decide",
            (
                "--key",
                "failed",
                "--reason",
                "review",
                "lifecycle",
                "--failed-attempt",
                "a" * 64,
                "--fee",
                "b" * 64,
            ),
            "decide",
            {
                "decision_key": "failed",
                "reason": "review",
                "supersede": None,
                "request": LifecycleLinkRequest("a" * 64, "b" * 64),
            },
        ),
        (
            "correct",
            ("--set", "transactions.narration=a=b"),
            "correct",
            {"field": "transactions.narration", "value": "a=b", "children": ()},
        ),
        (
            "correct",
            ("--clear", "transactions.payee"),
            "correct",
            {"field": "transactions.payee", "value": None, "children": ()},
        ),
        (
            "correct",
            ("--split", "one=2", "--split", "two=3"),
            "correct",
            {"field": None, "value": None, "children": ("one=2", "two=3")},
        ),
        (
            "retract",
            ("entry", "--reason", "review"),
            "retract",
            {"decision_key": "entry"},
        ),
        (
            "decide",
            (
                "--key",
                "identity",
                "--reason",
                "review",
                "identity",
                "--mode",
                "key_family",
                "--canonical",
                "a" * 64,
                "--member",
                "b" * 64,
            ),
            "decide",
            {
                "decision_key": "identity",
                "reason": "review",
                "supersede": None,
                "request": IdentityRequest(
                    IdentityMode.KEY_FAMILY, "a" * 64, ("b" * 64,)
                ),
            },
        ),
        (
            "decide",
            (
                "--key",
                "reissue",
                "--reason",
                "review",
                "statement-revision",
                "--replace",
                "a" * 64,
                "--with",
                "b" * 64,
                "--account",
                "bank",
                "--fact-kind",
                "movement",
                "--basis",
                "posted",
                "--start",
                "2026-01-01",
                "--end",
                "2026-02-01",
            ),
            "decide",
            {
                "decision_key": "reissue",
                "reason": "review",
                "supersede": None,
                "request": RevisionRequest(
                    ("a" * 64,),
                    ("b" * 64,),
                    "bank",
                    FactKind.MOVEMENT,
                    "posted",
                    date(2026, 1, 1),
                    date(2026, 2, 1),
                ),
            },
        ),
    ],
)
def test_review_commands_dispatch_without_building(  # noqa: PLR0913 - explicit CLI cases
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    command: str,
    options: tuple[str, ...],
    method: str,
    expected: dict,
) -> None:
    calls = []

    def dispatch(root: Path, **values: object) -> dict:
        assert root == tmp_path.resolve()
        calls.append(values)
        return {"entry": "recorded"}

    monkeypatch.setattr(view if method == "show" else commands, method, dispatch)
    monkeypatch.setattr(
        execution, "observe_execution", lambda: pytest.fail("observed execution")
    )
    common = ("--target", "target", "--key", "choice", "--reason", "review")
    arguments(
        monkeypatch,
        command,
        "--root",
        str(tmp_path),
        "--attempt",
        "attempt",
        *options,
        *(common if command == "correct" else ()),
    )
    assert cli.main() == 0
    assert len(calls) == 1
    assert calls[0] == {
        "attempt": "attempt",
        **(
            {"identifier": "target", "decision_key": "choice", "supersede": None}
            if command == "correct"
            else {}
        ),
        **({"reason": "review"} if command in {"correct", "retract"} else {}),
        **expected,
    }
    assert json.loads(capsys.readouterr().out) == {"entry": "recorded"}


def test_init_succeeds_after_build_rejects_an_empty_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "record"
    root.mkdir(mode=0o700)
    arguments(monkeypatch, "build", "--root", str(root), "--as-of", "2026-01-31")
    assert cli.main() == 1
    assert capsys.readouterr().err.strip() == "jbt: record_not_initialized: record.json"
    arguments(monkeypatch, "init", "--root", str(root))
    assert cli.main() == 0


def test_build_rejects_a_horizon_without_a_following_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments(monkeypatch, "build", "--root", str(tmp_path), "--as-of", "9999-12-31")
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 2
    assert "before 9999-12-31" in capsys.readouterr().err


def test_init_retries_after_journal_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "record"

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(record.Record, "save", interrupt)
        with pytest.raises(InterruptedError):
            record.init(root)
    head = root / "journal/head.json"
    assert not (root / "record.json").exists()
    (root / (".tmp-" + "0" * 32)).write_bytes(b"{")
    inode = head.stat().st_ino
    entity = record.init(root)
    assert record.init(root) == entity
    assert head.stat().st_ino == inode


def test_archive_intake_preserves_evidence_and_rejects_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "source.ofx"
    source.write_bytes(b"synthetic evidence")
    root = tmp_path / "project"
    arguments(monkeypatch, "init", "--root", str(root))
    assert cli.main() == 0
    capsys.readouterr()
    base = [
        "intake",
        "--root",
        str(root),
        str(source),
        "--reference",
        "first",
        "--acquired-at",
        "2026-02-02T00:00:00Z",
        "--archive-only",
    ]
    arguments(monkeypatch, *base)
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "reference": "first",
        "fingerprint": None,
        "sections": [],
    }
    receipt = read_receipt(root, "first")
    assert receipt.importer_id is None
    assert source.read_bytes() == b"synthetic evidence"
    assert (
        root / "objects" / receipt.object_digest
    ).read_bytes() == source.read_bytes()
    linked = tmp_path / "linked.ofx"
    linked.symlink_to(source)
    base[3] = str(linked)
    arguments(monkeypatch, *base)
    assert cli.main() == 1
    assert "local storage: path" in capsys.readouterr().err


@pytest.mark.parametrize(
    "failure",
    [
        IdentityError(constraint="canonical_key_required", location="entity_id"),
        NumericLimitError(constraint="stored_digits", location="number.coefficient"),
        BeancountProjectionError("category_root_mismatch", "income"),
    ],
)
def test_domain_and_sink_failures_emit_only_safe_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: ValueError,
) -> None:
    def reject(_arguments: object) -> None:
        raise failure

    monkeypatch.setattr(cli, "_run", reject)
    arguments(monkeypatch, "verify", "--root", ".", "--baseline", "a" * 64)
    assert cli.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"jbt: {failure}\n"
