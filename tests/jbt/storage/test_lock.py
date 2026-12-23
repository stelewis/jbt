import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from jbt.storage.acquisition import acquire
from jbt.storage.errors import StorageCode, StorageError
from jbt.storage.lock import writer_lock
from jbt.storage.retained import put_retained

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("replacement", ["missing", "file", "symlink"])
def test_replaced_lock_file_invalidates_held_writer(
    tmp_path: Path, replacement: str
) -> None:
    with writer_lock(tmp_path) as lock:
        path = tmp_path / ".writer.lock"
        path.unlink()
        if replacement == "file":
            path.write_bytes(b"replacement")
        elif replacement == "symlink":
            target = tmp_path / "replacement"
            target.write_bytes(b"replacement")
            path.symlink_to(target)
        with pytest.raises(StorageError) as error:
            put_retained(tmp_path, b"must not install", lock=lock)
        assert error.value.code is StorageCode.LOCK_REQUIRED
        assert not (tmp_path / "inputs").exists()


def test_subprocess_writer_refusal_and_token_lifetime(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    source = tmp_path / "input"
    source.write_bytes(b"abc")
    code = (
        "from pathlib import Path; "
        "from jbt.storage.lock import writer_lock; "
        "from jbt.storage.errors import StorageError, StorageCode; "
        "import sys; "
        "root=Path(sys.argv[1]); "
        "try_code=''; "
        "exec('try:\\n with writer_lock(root): pass\\n"
        "except StorageError as error:\\n assert error.code is StorageCode.LOCKED\\n"
        'else:\\n raise AssertionError("lock acquired")\')'
    )
    with writer_lock(root) as lock:
        result = subprocess.run(  # noqa: S603 - fixed interpreter and script
            [sys.executable, "-c", code, str(root)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
    with pytest.raises(StorageError) as error:
        acquire(
            root,
            source,
            retry_key="key",
            acquired_at="time",
            lock=lock,
            source_scope_id=None,
            importer_id=None,
        )
    assert error.value.code is StorageCode.LOCK_REQUIRED
