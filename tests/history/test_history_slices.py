# Copyright 2022 Ashley R. Thomas
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
r"""History slices (F1): one backup's history, standalone. These tests do not
use the OS keyring: the backup encryption key is stored in the destination's
configuration.
"""

import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time

import pytest

from oakchet_backup.backup.backup_dao import close_db_api
from oakchet_backup.backup.exception import BackupInformationError
from oakchet_backup.backup.history_slices import (
    HISTORY_SLICE_FORMAT_VERSION,
    create_history_slice,
)

_TEST_FILES = {
    "test-file-1.txt": b"test data 1",
    "test-file-2.txt": b"test data 2",
    "sub/test-file-3.txt": b"test data 3",
}


@pytest.fixture(name="env")
def fixture_env(tmp_path: Path):
    source_dir = tmp_path / "source"
    for rel_path, data in _TEST_FILES.items():
        (source_dir / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (source_dir / rel_path).write_bytes(data)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    env = dict(os.environ, USERPROFILE=str(home_dir), HOME=str(home_dir))
    atbu_path = shutil.which("oakchet-backup.exe") or shutil.which("oakchet-backup")
    assert atbu_path is not None

    def run_atbu(args):
        proc = subprocess.run(
            [atbu_path, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=300,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

    yield source_dir, tmp_path / "test-dest", run_atbu
    close_db_api()


def _make_three_backups(run_atbu, source_dir: Path, dest_dir: Path):
    """Backup 1 has files 1, 2 and 3. Backup 2 changes file 2 and adds file 4.
    Backup 3 adds a copy of file 1 (a duplicate) and changes nothing else, so
    each of its files has its data in backup 1 or 2.
    """
    def backup(*extra_args):
        run_atbu(["backup", str(source_dir), str(dest_dir), "--no-hints", *extra_args])

    backup("--full", "--unprotected-key")
    time.sleep(1.1)  # Backup names have one-second resolution.
    (source_dir / "test-file-2.txt").write_bytes(b"test data 2 changed")
    (source_dir / "test-file-4.txt").write_bytes(b"test data 4")
    backup("--ih")
    time.sleep(1.1)
    shutil.copy2(source_dir / "test-file-1.txt", source_dir / "sub" / "test-file-1-copy.txt")
    backup("--ih")


def _get_history_path(dest_dir: Path) -> Path:
    (history_path,) = list((dest_dir / ".oakchet" / "backup" / "history").glob("*.atbuinf"))
    return history_path


def _get_backup_names(history_path: Path) -> list[str]:
    with sqlite3.connect(history_path) as db:
        names = [
            row[0]
            for row in db.execute(
                "SELECT name FROM specific_backups ORDER BY backup_start_time_utc;"
            )
        ]
    db.close()
    return names


def _get_file_rows(db_path: Path, backup_name: str) -> list[tuple]:
    """The backup's file rows, with their path and digest."""
    with sqlite3.connect(db_path) as db:
        rows = db.execute(
            """
SELECT bfi.*, pv.path, dpv.path, dv.digest_type, dv.digest
FROM backup_file_info bfi
INNER JOIN specific_backups sb ON sb.id = bfi.specific_backup_id
INNER JOIN path_values pv ON pv.id = bfi.path_value_id
INNER JOIN path_values dpv ON dpv.id = bfi.discovery_path_value_id
INNER JOIN backup_file_digests bfd ON bfd.backup_file_info_id = bfi.id
INNER JOIN digest_values dv ON dv.id = bfd.digest_value_id
WHERE sb.name = ?
ORDER BY bfi.id;
""",
            (backup_name,),
        ).fetchall()
    db.close()
    return rows


def test_slice_has_backup_and_backing_rows(env):
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)
    history_path = _get_history_path(dest_dir)
    b1, b2, b3 = _get_backup_names(history_path)
    slice_path = dest_dir.parent / "test-slice.atbuinf"

    create_history_slice(history_path, b3, slice_path)
    close_db_api()

    with sqlite3.connect(slice_path) as db:
        assert db.execute("SELECT * FROM history_slice;").fetchone()[:2] == (
            b3,
            HISTORY_SLICE_FORMAT_VERSION,
        )
        sb_columns = [r[1] for r in db.execute("PRAGMA table_info(specific_backups);")]
        # No schema indexes: a slice is stored, then merged into a history.
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL;"
        ).fetchall()
    db.close()
    assert _get_backup_names(slice_path) == [b1, b2, b3]
    # Backup 3 in full, the same rows as in the history.
    full_b3_rows = _get_file_rows(history_path, b3)
    assert len(full_b3_rows) == 5
    assert _get_file_rows(slice_path, b3) == full_b3_rows
    # Backups 1 and 2: only the rows holding the data of backup 3's files,
    # the same rows as in the history.
    for backup_name, expected_names in [
        (b1, ["test-file-1.txt", "test-file-3.txt"]),
        (b2, ["test-file-2.txt", "test-file-4.txt"]),
    ]:
        slice_rows = _get_file_rows(slice_path, backup_name)
        assert sorted(Path(row[-4]).name for row in slice_rows) == expected_names
        full_rows = {row[0]: row for row in _get_file_rows(history_path, backup_name)}
        assert all(full_rows[row[0]] == row for row in slice_rows)
    # The backup records are the same as in the history, except the parent id.
    with sqlite3.connect(history_path) as h, sqlite3.connect(slice_path) as s:
        sb_index = sb_columns.index("backups_id")
        for name in [b1, b2, b3]:
            query = "SELECT * FROM specific_backups WHERE name = ?;"
            h_row = list(h.execute(query, (name,)).fetchone())
            s_row = list(s.execute(query, (name,)).fetchone())
            del h_row[sb_index], s_row[sb_index]
            assert s_row == h_row
    h.close()
    s.close()


def test_slice_alone_restores_its_backup(env):
    """With the slice in place of the whole history, restore restores the
    backup's files, including those whose data is in earlier backups.
    """
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)
    history_path = _get_history_path(dest_dir)
    _, _, b3 = _get_backup_names(history_path)
    slice_path = dest_dir.parent / "test-slice.atbuinf"
    create_history_slice(history_path, b3, slice_path)
    close_db_api()
    history_path.rename(dest_dir.parent / "test-history-aside.atbuinf")
    shutil.copy2(slice_path, history_path)
    restore_dir = dest_dir.parent / "test-restore"

    run_atbu(["restore", str(dest_dir), "backup:last", "files:*", str(restore_dir)])

    restored = {p.name: p.read_bytes() for p in restore_dir.rglob("*") if p.is_file()}
    assert restored == {p.name: p.read_bytes() for p in source_dir.rglob("*") if p.is_file()}
    assert len(restored) == 5


def test_slice_of_first_backup_and_errors(env):
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)
    history_path = _get_history_path(dest_dir)
    b1, _, _ = _get_backup_names(history_path)
    slice_path = dest_dir.parent / "test-slice.atbuinf"

    create_history_slice(history_path, b1, slice_path)

    assert _get_backup_names(slice_path) == [b1]
    assert _get_file_rows(slice_path, b1) == _get_file_rows(history_path, b1)
    with pytest.raises(FileExistsError):
        create_history_slice(history_path, b1, slice_path)
    missing_path = dest_dir.parent / "test-slice-missing.atbuinf"
    with pytest.raises(BackupInformationError, match="was not found"):
        create_history_slice(history_path, "test-no-such-backup", missing_path)
    assert not missing_path.exists()


def test_backup_stores_slice(env):
    """Each backup stores its history slice, named by its start time, as well
    as the full history.
    """
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)
    backup_names = _get_backup_names(_get_history_path(dest_dir))
    stamps = [name[-len("YYYYMMDD-HHMMSS") :] for name in backup_names]

    for prefix in ["zx-backup-info", "zz-backup-info"]:
        stored = sorted(p.name for p in dest_dir.glob(f"*/{prefix}-*.atbuinf"))
        assert stored == [f"{prefix}-{stamp}.atbuinf" for stamp in stamps]
