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
from oakchet_backup.backup.db_api import DbAppApi
from oakchet_backup.backup.exception import BackupInformationError
from oakchet_backup.backup.history_copies import get_timed_copies
from oakchet_backup.backup.history_slices import (
    HISTORY_SLICE_FORMAT_VERSION,
    create_history_slice,
    merge_history_slice,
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
        return proc.stdout + proc.stderr

    yield source_dir, tmp_path / "test-dest", run_atbu
    close_db_api()


def _make_three_backups(run_atbu, source_dir: Path, dest_dir: Path, *backup_args):
    """Backup 1 has files 1, 2 and 3. Backup 2 changes file 2 and adds file 4.
    Backup 3 adds a copy of file 1 (a duplicate) and changes nothing else, so
    each of its files has its data in backup 1 or 2. Each backup is given
    backup_args.
    """
    def backup(*extra_args):
        run_atbu(
            ["backup", str(source_dir), str(dest_dir), "--no-hints", *extra_args, *backup_args]
        )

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


@pytest.mark.parametrize("upload_full_history", [False, True])
def test_backup_stores_slice(env, upload_full_history):
    """Each backup stores its history slice, named by its start time. The full
    history is stored as well only with --upload-full-history.
    """
    source_dir, dest_dir, run_atbu = env
    backup_args = ["--upload-full-history"] if upload_full_history else []
    _make_three_backups(run_atbu, source_dir, dest_dir, *backup_args)
    backup_names = _get_backup_names(_get_history_path(dest_dir))
    stamps = [name[-len("YYYYMMDD-HHMMSS") :] for name in backup_names]

    for prefix, is_stored in [
        ("zx-backup-info", True),
        ("zz-backup-info", upload_full_history),
    ]:
        stored = sorted(p.name for p in dest_dir.glob(f"*/{prefix}-*.atbuinf"))
        expected = [f"{prefix}-{stamp}.atbuinf" for stamp in stamps]
        assert stored == (expected if is_stored else [])


def _get_history_content(db_path: Path, base_name: str = None) -> tuple[list, list]:
    """Everything in a history except row ids: its backups, and its file rows
    with their backup name, paths and digests. With base_name, backup names
    start with base_name instead of the history's backup name.
    """
    with sqlite3.connect(db_path) as db:
        (history_base_name,) = db.execute("SELECT name FROM backups;").fetchone()

        def rename(name: str) -> str:
            return name if base_name is None else base_name + name[len(history_base_name) :]

        backups = sorted(
            (rename(row[0]), *row[1:])
            for row in db.execute(
                "SELECT name, backup_start_time_utc, object_name_hash_salt, backup_type, "
                "host_name, source_paths FROM specific_backups;"
            )
        )
        rows = sorted(
            (rename(row[0]), *row[1:])
            for row in db.execute(
                """
SELECT sb.name, pv.path, pv.path_lc_digest, dpv.path, bfi.last_modified, bfi.last_accessed,
    bfi.lastmodified_stamp, bfi.size_in_bytes, bfi.is_successful, bfi.exception,
    bfi.ciphertext_hash, bfi.encryption_IV, bfi.storage_object_name,
    bfi.is_unchanged_since_last, bfi.is_backing_fi_digest, bfi.deduplication_option,
    (SELECT group_concat(dv.digest_type || ':' || hex(dv.digest), ',')
        FROM backup_file_digests bfd JOIN digest_values dv ON dv.id = bfd.digest_value_id
        WHERE bfd.backup_file_info_id = bfi.id)
FROM backup_file_info bfi
INNER JOIN specific_backups sb ON sb.id = bfi.specific_backup_id
INNER JOIN path_values pv ON pv.id = bfi.path_value_id
INNER JOIN path_values dpv ON dpv.id = bfi.discovery_path_value_id;
"""
            )
        )
    db.close()
    return backups, rows


def _create_empty_history(history_path: Path, path: Path, base_name: str = None) -> Path:
    """An empty history for the same destination as history_path."""
    with sqlite3.connect(history_path) as db:
        name, storage_def_id = db.execute("SELECT name, storage_def_id FROM backups;").fetchone()
    db.close()
    DbAppApi.create_new_db(
        new_db_file_path=path,
        backup_base_name=base_name or name,
        storage_def_id=storage_def_id,
    ).close()
    return path


@pytest.fixture(name="sliced")
def fixture_sliced(env):
    """Three backups, the full history, and a slice of each backup."""
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)
    history_path = _get_history_path(dest_dir)
    slice_paths = []
    for idx, name in enumerate(_get_backup_names(history_path)):
        slice_path = dest_dir.parent / f"test-slice-{idx + 1}.atbuinf"
        create_history_slice(history_path, name, slice_path)
        slice_paths.append(slice_path)
    close_db_api()
    return dest_dir, run_atbu, history_path, slice_paths


def test_merged_slices_equal_history(sliced):
    """Slices merged into an empty history, in any order, give the full
    history; merging a slice again adds nothing.
    """
    dest_dir, _, history_path, slice_paths = sliced
    b1, b2, b3 = _get_backup_names(history_path)
    expected = _get_history_content(history_path)
    for order in [[0, 1, 2], [2, 0, 1]]:
        target = _create_empty_history(
            history_path, dest_dir.parent / f"test-merged-{order[0]}.atbuinf"
        )
        results = [merge_history_slice(target, slice_paths[idx]) for idx in order]
        assert _get_history_content(target) == expected
        assert sum(r.file_rows_added for r in results) == len(expected[1])
        again = merge_history_slice(target, slice_paths[2])
        assert (again.backup_name, again.backups_added, again.file_rows_added) == (b3, [], 0)
        assert _get_history_content(target) == expected
    # In the order 3, 1, 2: slice 3 adds backups 1 and 2 with only the rows
    # backup 3 needs (2 each), then their own slices add the rest.
    assert [(r.backup_name, r.backups_added) for r in results] == [
        (b3, [b1, b2, b3]),
        (b1, []),
        (b2, []),
    ]
    assert [r.file_rows_added for r in results] == [5 + 2 + 2, 3 - 2, 4 - 2]


def test_slices_merged_into_older_full_copy(sliced):
    """The newer slices merged into a full history from after backup 1 (a
    local copy) give the full history; backup 1's own slice adds nothing.
    """
    _, _, history_path, slice_paths = sliced
    b1, _, _ = _get_backup_names(history_path)
    (after_b1,) = [p for p in get_timed_copies(history_path) if _get_backup_names(p) == [b1]]

    results = [merge_history_slice(after_b1, p) for p in slice_paths]

    assert [r.file_rows_added for r in results][0] == 0
    assert _get_history_content(after_b1) == _get_history_content(history_path)


def test_slices_merged_under_new_backup_name(sliced):
    """Backup names are mapped to the history's backup name, e.g., after the
    storage definition was imported under a new name.
    """
    dest_dir, _, history_path, slice_paths = sliced
    target = _create_empty_history(
        history_path, dest_dir.parent / "test-renamed.atbuinf", base_name="test-renamed"
    )

    results = [merge_history_slice(target, p) for p in slice_paths]

    assert all(r.backup_name.startswith("test-renamed-") for r in results)
    assert _get_history_content(target) == _get_history_content(
        history_path, base_name="test-renamed"
    )


def test_history_from_one_slice_restores(sliced):
    """A history recovered from backup 3's slice alone restores backup 3,
    whose data is mostly in backups 1 and 2.
    """
    dest_dir, run_atbu, history_path, slice_paths = sliced
    target = _create_empty_history(history_path, dest_dir.parent / "test-merged.atbuinf")
    merge_history_slice(target, slice_paths[2])
    close_db_api()
    history_path.rename(dest_dir.parent / "test-history-aside.atbuinf")
    shutil.copy2(target, history_path)
    restore_dir = dest_dir.parent / "test-restore"

    run_atbu(["restore", str(dest_dir), "backup:last", "files:*", str(restore_dir)])

    assert len([p for p in restore_dir.rglob("*") if p.is_file()]) == 5


def test_merge_refusals_leave_history_unchanged(sliced):
    dest_dir, _, history_path, slice_paths = sliced
    target = _create_empty_history(history_path, dest_dir.parent / "test-merged.atbuinf")
    merge_history_slice(target, slice_paths[0])
    before = target.read_bytes()

    # Another destination's slice.
    other = dest_dir.parent / "test-other-slice.atbuinf"
    shutil.copy2(slice_paths[1], other)
    with sqlite3.connect(other) as db:
        db.execute("UPDATE backups SET storage_def_id = 'test-other-destination-id';")
    db.close()
    with pytest.raises(BackupInformationError, match="another destination"):
        merge_history_slice(target, other)
    # A full history, not a slice.
    with pytest.raises(BackupInformationError, match="not a history slice"):
        merge_history_slice(target, history_path)
    # A damaged slice.
    damaged = dest_dir.parent / "test-damaged-slice.atbuinf"
    data = bytearray(slice_paths[1].read_bytes())
    data[len(data) // 2 : len(data) // 2 + 4096] = b"\xff" * 4096
    damaged.write_bytes(bytes(data))
    with pytest.raises(Exception):
        merge_history_slice(target, damaged)

    close_db_api()
    assert target.read_bytes() == before


@pytest.fixture(name="recover_env")
def fixture_recover_env(env):
    """Three backups, each storing the full history as well as its slice. The
    original history is kept aside, then the local history is deleted, as
    before a recover.
    """
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir, "--upload-full-history")
    history_path = _get_history_path(dest_dir)
    original = dest_dir.parent / "test-original-history.atbuinf"
    shutil.copy2(history_path, original)
    shutil.rmtree(history_path.parent)
    return dest_dir, run_atbu, history_path, original


def _get_stored(dest_dir: Path, prefix: str) -> list[Path]:
    return sorted(dest_dir.glob(f"*/{prefix}-*.atbuinf"))


def test_recover_merges_slices_after_newest_full_copy(recover_env):
    """With only backup 1's full history copy stored, recover merges the
    slices of backups 2 and 3, and the history is whole again.
    """
    dest_dir, run_atbu, history_path, original = recover_env
    for p in _get_stored(dest_dir, "zz-backup-info")[1:]:
        p.unlink()

    output = run_atbu(["recover", str(dest_dir), "--no-prompt"])

    assert "History slices merged: 2" in output, output
    assert "is partial" not in output, output
    assert _get_history_content(history_path) == _get_history_content(original)
    # No slices are left in the history folder.
    assert not list(history_path.parent.glob("**/zx-*"))


def test_recover_from_slices_only(recover_env):
    dest_dir, run_atbu, history_path, original = recover_env
    for p in _get_stored(dest_dir, "zz-backup-info"):
        p.unlink()

    output = run_atbu(["recover", str(dest_dir), "--no-prompt"])

    assert "No full backup history copy found" in output, output
    assert "History slices merged: 3" in output, output
    assert _get_history_content(history_path) == _get_history_content(original)


def test_recover_with_missing_slice(recover_env):
    """With no full copies and backup 2's slice missing, backup 2's history is
    partial (only the rows backup 3 needs), and backup 3 still restores.
    """
    dest_dir, run_atbu, history_path, original = recover_env
    for p in _get_stored(dest_dir, "zz-backup-info"):
        p.unlink()
    _get_stored(dest_dir, "zx-backup-info")[1].unlink()
    b1, b2, b3 = _get_backup_names(original)

    output = run_atbu(["recover", str(dest_dir), "--no-prompt"])

    assert "History slices merged: 2" in output, output
    assert f"The history of backup '{b2}' is partial" in output, output
    assert output.count("is partial") == 1, output
    assert _get_backup_names(history_path) == [b1, b2, b3]
    recovered_rows = _get_history_content(history_path)[1]
    original_rows = _get_history_content(original)[1]
    for name in [b1, b3]:
        assert [r for r in recovered_rows if r[0] == name] == [
            r for r in original_rows if r[0] == name
        ]
    assert sorted(Path(row[-4]).name for row in _get_file_rows(history_path, b2)) == [
        "test-file-2.txt",
        "test-file-4.txt",
    ]
    restore_dir = dest_dir.parent / "test-restore"
    run_atbu(["restore", str(dest_dir), "backup:last", "files:*", str(restore_dir)])
    assert len([p for p in restore_dir.rglob("*") if p.is_file()]) == 5


def _get_stamp(name: str) -> str:
    return Path(name).stem[-len("YYYYMMDD-HHMMSS") :]


def test_recover_restores_only_newest_full_copy(recover_env):
    dest_dir, run_atbu, history_path, original = recover_env
    full_copies = _get_stored(dest_dir, "zz-backup-info")
    assert len(full_copies) == 3

    output = run_atbu(["recover", str(dest_dir), "--no-prompt"])

    assert f"object name .... {full_copies[-1].name}" in output, output
    for p in full_copies[:-1]:
        assert p.name not in output, output
    for p in _get_stored(dest_dir, "zx-backup-info"):
        assert f"object name .... {p.name}" in output, output
    assert "History slices merged: 0" in output, output
    assert "is not in the recovered history" not in output, output
    assert len(list(history_path.parent.glob(f"{history_path.stem}-*.atbuinf"))) == 1
    assert _get_history_content(history_path) == _get_history_content(original)


def test_recover_skips_unreadable_full_copy(recover_env):
    """The newest full copy is damaged: the next older one is restored, and
    backup 3's slice is merged into it.
    """
    dest_dir, run_atbu, history_path, original = recover_env
    full_copies = _get_stored(dest_dir, "zz-backup-info")
    data = bytearray(full_copies[-1].read_bytes())
    data[len(data) // 2] ^= 0xFF  # Test data: one damaged byte.
    full_copies[-1].write_bytes(bytes(data))

    output = run_atbu(["recover", str(dest_dir), "--no-prompt"])

    assert f"'{full_copies[-1].name}' could not be restored or read" in output, output
    assert f"object name .... {full_copies[-2].name}" in output, output
    assert full_copies[0].name not in output, output
    assert "History slices merged: 1" in output, output
    assert _get_history_content(history_path) == _get_history_content(original)


def test_recover_warns_of_backup_missing_from_history(env):
    """Backup 3 is made with the history from before backup 2, so the newest
    full copy lacks backup 2. With backup 2's slice missing too (as for a
    backup made before slices existed), recover names backup 2 as missing.
    """
    source_dir, dest_dir, run_atbu = env

    def backup(*extra_args):
        run_atbu(
            [
                "backup", str(source_dir), str(dest_dir), "--no-hints",
                "--upload-full-history", *extra_args,
            ]
        )

    backup("--full", "--unprotected-key")
    history_path = _get_history_path(dest_dir)
    history_1 = dest_dir.parent / "test-history-1.atbuinf"
    shutil.copy2(history_path, history_1)
    time.sleep(1.1)
    (source_dir / "test-file-2.txt").write_bytes(b"test data 2 changed")
    backup("--ih")
    close_db_api()
    shutil.copy2(history_1, history_path)
    time.sleep(1.1)
    (source_dir / "test-file-4.txt").write_bytes(b"test data 4")
    backup("--ih")
    b1, b3 = _get_backup_names(history_path)
    full_copies = _get_stored(dest_dir, "zz-backup-info")
    b2_stamp = _get_stamp(full_copies[1].name)
    assert b2_stamp not in (_get_stamp(b1), _get_stamp(b3))
    _get_stored(dest_dir, "zx-backup-info")[1].unlink()
    close_db_api()
    shutil.rmtree(history_path.parent)

    output = run_atbu(["recover", str(dest_dir), "--no-prompt"])

    assert _get_backup_names(history_path) == [b1, b3]
    assert output.count("is not in the recovered history") == 1, output
    base_name = b1[: -len("-YYYYMMDD-HHMMSS")]
    assert (
        f"The backup '{base_name}-{b2_stamp}' is not in the recovered history. "
        f"Its stored history ({full_copies[1].name}) was not used"
    ) in output, output
