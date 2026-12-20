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
r"""list selects file names only, unless --check-data (F28). These tests do not
use the OS keyring: the backup encryption key is stored in the destination's
configuration.
"""

import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time

import pytest

from oakchet_backup.backup.backup_constants import (
    SELECTION_DETAIL_FULL,
    SELECTION_DETAIL_NAMES,
)
from oakchet_backup.backup.backup_dao import (
    BackupFileInformation,
    close_db_api,
    get_db_api,
)
from oakchet_backup.backup.backup_entities import BackupFileName

_TEST_FILES = {
    "test-file-1.txt": b"test data 1",
    "test-file-2.txt": b"test data 2",
    "sub/test-file-3.txt": b"test data 3",
}

# Logged only while finding which backup holds each unchanged file's data.
_BACKING_LOOKUP_DEBUG_TEXT = "_retrieve_most_recent:"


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
        return proc.returncode, proc.stdout + proc.stderr

    return source_dir, tmp_path / "test-dest", run_atbu


def _backup(run_atbu, source_dir: Path, dest_dir: Path, *extra_args):
    returncode, output = run_atbu(
        ["backup", str(source_dir), str(dest_dir), "--no-hints", *extra_args]
    )
    assert returncode == 0, output


def _make_three_backups(run_atbu, source_dir: Path, dest_dir: Path):
    """Backup 1 has all files; backup 2 changes one file and adds one; backup 3
    changes nothing. Later backups list unchanged files from earlier ones.
    """
    _backup(run_atbu, source_dir, dest_dir, "--full", "--unprotected-key")
    time.sleep(1.1)  # Backup names have one-second resolution.
    (source_dir / "test-file-2.txt").write_bytes(b"test data 2 changed")
    (source_dir / "test-file-4.txt").write_bytes(b"test data 4")
    _backup(run_atbu, source_dir, dest_dir, "--ih")
    time.sleep(1.1)
    _backup(run_atbu, source_dir, dest_dir, "--ih")


def _list(
    run_atbu, dest_dir: Path, *extra_args, backup_pat="*", files_pat="*"
) -> tuple[list[str], str]:
    """Returns the backup and file lines, and the whole output."""
    returncode, output = run_atbu(
        ["list", str(dest_dir), f"backup:{backup_pat}", f"files:{files_pat}", *extra_args]
    )
    assert returncode == 0, output
    lines = [
        line.rstrip()
        for line in output.splitlines()
        if re.match(r"^  test-dest-\d{8}-\d{6}|^    \S", line)
    ]
    return lines, output


def _file_lines_by_backup(lines: list[str]) -> list[list[str]]:
    result = []
    for line in lines:
        if line.startswith("    "):
            result[-1].append(Path(line.strip()).name)
        else:
            result.append([])
    return result


def _get_history_db_path(dest_dir: Path) -> Path:
    (db_path,) = list((dest_dir / ".oakchet" / "backup" / "history").glob("*.atbuinf"))
    return db_path


def _fail_oldest_test_file_4(dest_dir: Path):
    """Simulate a file that failed after it was hashed (e.g., its upload failed):
    its digest is recorded, but it is neither successful nor unchanged.
    """
    db_path = _get_history_db_path(dest_dir)
    with sqlite3.connect(db_path) as db:
        db.execute(
            """
UPDATE backup_file_info SET is_successful = 0, exception = 'test failure'
WHERE id = (
    SELECT bfi.id FROM backup_file_info bfi
    INNER JOIN path_values pv ON pv.id = bfi.path_value_id
    INNER JOIN specific_backups sb ON sb.id = bfi.specific_backup_id
    WHERE pv.path LIKE '%test-file-4.txt'
    ORDER BY sb.backup_start_time_utc ASC LIMIT 1
);
"""
        )
    db.close()


def test_list_names_only_matches_check_data(env):
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)

    names_only_lines, names_only_output = _list(run_atbu, dest_dir, "--loglevel", "DEBUG")
    checked_lines, checked_output = _list(
        run_atbu, dest_dir, "--check-data", "--loglevel", "DEBUG"
    )

    assert names_only_lines == checked_lines
    # Newest backup first.
    assert _file_lines_by_backup(names_only_lines) == [
        ["test-file-3.txt", "test-file-1.txt", "test-file-2.txt", "test-file-4.txt"],
        ["test-file-3.txt", "test-file-1.txt", "test-file-2.txt", "test-file-4.txt"],
        ["test-file-3.txt", "test-file-1.txt", "test-file-2.txt"],
    ], names_only_output
    assert _BACKING_LOOKUP_DEBUG_TEXT not in names_only_output
    assert _BACKING_LOOKUP_DEBUG_TEXT in checked_output


def test_names_detail_selects_same_files_as_full_detail(env):
    """SELECTION_DETAIL_NAMES selects the same files as SELECTION_DETAIL_FULL,
    as lightweight BackupFileName objects.
    """
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)
    db_api = get_db_api(db_file_path=str(_get_history_db_path(dest_dir)))
    try:
        sb_ids = [
            row[0] for row in db_api.db.execute("SELECT id FROM specific_backups;")
        ]
        assert len(sb_ids) == 3
        for sb_id in sb_ids:
            for fn_pat in ["*", "*test-file-2.txt"]:
                full = db_api.get_bfi_matching_fn_pat(
                    specific_backup_id=sb_id,
                    fn_pat=fn_pat,
                    cls_entity=BackupFileInformation,
                    detail=SELECTION_DETAIL_FULL,
                )
                names = db_api.get_bfi_matching_fn_pat(
                    specific_backup_id=sb_id,
                    fn_pat=fn_pat,
                    cls_entity=BackupFileInformation,
                    detail=SELECTION_DETAIL_NAMES,
                )
                assert names
                assert all(isinstance(n, BackupFileName) for n in names)
                assert [n.path for n in names] == [f.path for f in full]
                assert [n.nc_path_without_root for n in names] == [
                    f.nc_path_without_root for f in full
                ]
        with pytest.raises(ValueError, match="Unknown selection detail"):
            db_api.get_bfi_matching_fn_pat(
                specific_backup_id=sb_ids[0], fn_pat="*", detail="test-unknown"
            )
    finally:
        close_db_api()


def test_list_names_only_skips_failed_file(env):
    """A file recorded as failed in a backup is not listed for that backup."""
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)
    _fail_oldest_test_file_4(dest_dir)

    lines, output = _list(run_atbu, dest_dir)

    # test-file-4.txt failed in backup 2, so only backup 3 lists it (as unchanged
    # since backup 2).
    assert _file_lines_by_backup(lines) == [
        ["test-file-3.txt", "test-file-1.txt", "test-file-2.txt", "test-file-4.txt"],
        ["test-file-3.txt", "test-file-1.txt", "test-file-2.txt"],
        ["test-file-3.txt", "test-file-1.txt", "test-file-2.txt"],
    ], output


def test_file_first_selects_same_files_as_per_backup(env):
    """Searching file first selects the same files in each backup as searching
    each backup, including when a file failed and when only some backups are
    selected.
    """
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)
    _fail_oldest_test_file_4(dest_dir)
    db_api = get_db_api(db_file_path=str(_get_history_db_path(dest_dir)))
    try:
        sb_ids = [
            row[0] for row in db_api.db.execute("SELECT id FROM specific_backups;")
        ]
        assert len(sb_ids) == 3
        (test_file_1_path,) = {
            n.path
            for n in db_api.get_bfi_matching_fn_pat(
                specific_backup_id=sb_ids[0],
                fn_pat="*test-file-1.txt",
                detail=SELECTION_DETAIL_NAMES,
            )
        }
        for selected_sb_ids in [sb_ids, [sb_ids[0], sb_ids[2]]]:
            for fn_pat in [
                os.path.normcase(test_file_1_path),
                "*test-file-2.txt",
                "*test-file-4.txt",
                f"*{os.path.normcase('sub/')}*",
                "*test-file-?.txt",
                "*test-no-such-file*",
            ]:
                file_first = db_api.get_file_names_matching_fn_pat_file_first(
                    specific_backup_ids=selected_sb_ids,
                    fn_pat=fn_pat,
                    batch_size=1,  # Test batching.
                )
                assert sorted(file_first) == sorted(selected_sb_ids)
                for sb_id in selected_sb_ids:
                    per_backup = db_api.get_bfi_matching_fn_pat(
                        specific_backup_id=sb_id,
                        fn_pat=fn_pat,
                        detail=SELECTION_DETAIL_NAMES,
                    )
                    assert [
                        (n.bfi_id, n.sb_id, n.path) for n in file_first[sb_id]
                    ] == [(n.bfi_id, n.sb_id, n.path) for n in per_backup], fn_pat
        # test-file-4.txt is in backups 2 and 3, but failed in backup 2.
        file_first = db_api.get_file_names_matching_fn_pat_file_first(
            specific_backup_ids=sb_ids, fn_pat="*test-file-4.txt"
        )
        assert sum(len(names) for names in file_first.values()) == 1
        with pytest.raises(ValueError, match="other than"):
            db_api.get_file_names_matching_fn_pat_file_first(
                specific_backup_ids=sb_ids, fn_pat="*"
            )
    finally:
        close_db_api()


def test_list_file_first_matches_per_backup(env):
    """list searches file first when several backups are selected and the file
    pattern is not '*', with the same output as searching each backup.
    """
    source_dir, dest_dir, run_atbu = env
    _make_three_backups(run_atbu, source_dir, dest_dir)

    for files_pat in ["*test-file-2*", "*sub*"]:
        # Without -v: the one file-first search line is always shown.
        file_first_lines, file_first_output = _list(
            run_atbu, dest_dir, files_pat=files_pat
        )
        per_backup_lines, per_backup_output = _list(
            run_atbu, dest_dir, "-v", "--check-data", files_pat=files_pat
        )
        assert file_first_lines == per_backup_lines
        assert len(file_first_lines) == 6, file_first_output
        assert "Searching 3 backups for" in file_first_output
        assert "Searching in" not in file_first_output
        assert "Searching in" in per_backup_output
        assert "backups for" not in per_backup_output

    # A single backup is searched by itself.
    lines, output = _list(
        run_atbu, dest_dir, "-v", backup_pat="last", files_pat="*test-file-2*"
    )
    assert _file_lines_by_backup(lines) == [["test-file-2.txt"]], output
    assert "Searching in" in output
    assert "backups for" not in output
