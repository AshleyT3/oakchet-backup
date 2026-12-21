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
r"""Local history copies: named by the time the history was saved, only the
newest kept, old numbered copies renamed once, pre-upgrade copies kept.
"""

from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from oakchet_backup.backup.history_copies import (
    create_history_copy,
    create_pre_upgrade_copy,
    get_history_copies_to_keep,
    get_timed_copies,
    set_history_copies_to_keep,
)

# Saved times for test copies: one day apart, from 2025-01-01 00:00:00 UTC.
_T0 = 1735689600
_DAY = 86400


def _stamp(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m%d-%H%M%S")


def _write(path: Path, data: bytes, t: float):
    path.write_bytes(data)
    os.utime(path, (t, t))


@pytest.fixture(name="history_path")
def fixture_history_path(tmp_path: Path):
    saved = get_history_copies_to_keep()
    history_path = tmp_path / "test-dest.atbuinf"
    yield history_path
    set_history_copies_to_keep(saved)


def test_numbered_copies_renamed_by_saved_time(history_path: Path):
    """Old numbered copies, with pockets left by hand-pruning and filled later
    (.001 is newer than .005), are renamed by their saved time.
    """
    set_history_copies_to_keep(100)
    _write(history_path.with_name("test-dest.atbuinf.000"), b"test copy a", _T0)
    _write(history_path.with_name("test-dest.atbuinf.005"), b"test copy b", _T0 + _DAY)
    _write(history_path.with_name("test-dest.atbuinf.001"), b"test copy c", _T0 + 2 * _DAY)
    _write(history_path, b"test history", _T0 + 3 * _DAY)

    copy_path = create_history_copy(history_path)

    assert [(p.name, p.read_bytes()) for p in get_timed_copies(history_path)] == [
        (f"test-dest.atbuinf.{_stamp(_T0)}", b"test copy a"),
        (f"test-dest.atbuinf.{_stamp(_T0 + _DAY)}", b"test copy b"),
        (f"test-dest.atbuinf.{_stamp(_T0 + 2 * _DAY)}", b"test copy c"),
        (f"test-dest.atbuinf.{_stamp(_T0 + 3 * _DAY)}", b"test history"),
    ]
    assert copy_path.name == f"test-dest.atbuinf.{_stamp(_T0 + 3 * _DAY)}"
    assert history_path.read_bytes() == b"test history"


def test_only_newest_copies_kept(history_path: Path):
    set_history_copies_to_keep(3)
    for i in range(6):
        _write(history_path, f"test history {i}".encode(), _T0 + i * _DAY)
        create_history_copy(history_path)

    assert [(p.name, p.read_bytes()) for p in get_timed_copies(history_path)] == [
        (f"test-dest.atbuinf.{_stamp(_T0 + i * _DAY)}", f"test history {i}".encode())
        for i in range(3, 6)
    ]


def test_old_numbered_copies_pruned_after_rename(history_path: Path):
    set_history_copies_to_keep(2)
    for i in range(5):
        _write(history_path.with_name(f"test-dest.atbuinf.{i:03}"), b"test copy", _T0 + i * _DAY)
    _write(history_path, b"test history", _T0 + 5 * _DAY)

    create_history_copy(history_path)

    assert sorted(p.name for p in history_path.parent.iterdir() if p != history_path) == [
        f"test-dest.atbuinf.{_stamp(_T0 + 4 * _DAY)}",
        f"test-dest.atbuinf.{_stamp(_T0 + 5 * _DAY)}",
    ]


def test_other_files_untouched(history_path: Path):
    """Pre-upgrade copies, other histories' copies and other files are never
    renamed or pruned.
    """
    set_history_copies_to_keep(1)
    _write(history_path, b"test history", _T0)
    pre_upgrade = create_pre_upgrade_copy(history_path, "0.05")
    others = {
        "test-dest.atbuinf.tmp": b"test temp",
        "test-dest-2.atbuinf.000": b"test other history copy",
        "test-dest-2.atbuinf.20250101-000000": b"test other history copy",
        "test-dest.atbuinf.20250101-00000": b"test not a copy",
    }
    for name, data in others.items():
        _write(history_path.with_name(name), data, _T0 - _DAY)

    for i in range(1, 4):
        _write(history_path, b"test history", _T0 + i * _DAY)
        create_history_copy(history_path)

    assert pre_upgrade.name == "test-dest.atbuinf.pre-upgrade-0.05"
    assert pre_upgrade.read_bytes() == b"test history"
    for name, data in others.items():
        assert history_path.with_name(name).read_bytes() == data
    assert [p.name for p in get_timed_copies(history_path)] == [
        f"test-dest.atbuinf.{_stamp(_T0 + 3 * _DAY)}"
    ]
    assert (
        create_pre_upgrade_copy(history_path, "0.05").name
        == "test-dest.atbuinf.pre-upgrade-0.05-1"
    )


def test_same_second_copies_keep_order(history_path: Path):
    set_history_copies_to_keep(2)
    _write(history_path.with_name("test-dest.atbuinf.000"), b"test copy a", _T0)
    _write(history_path.with_name("test-dest.atbuinf.001"), b"test copy b", _T0)
    _write(history_path, b"test history", _T0 + _DAY)

    create_history_copy(history_path)

    # Renamed in number order: .001 gets the "-1" name, newer than .000's.
    assert [(p.name, p.read_bytes()) for p in get_timed_copies(history_path)] == [
        (f"test-dest.atbuinf.{_stamp(_T0)}-1", b"test copy b"),
        (f"test-dest.atbuinf.{_stamp(_T0 + _DAY)}", b"test history"),
    ]


def test_keep_none(history_path: Path):
    set_history_copies_to_keep(2)
    for i in range(2):
        _write(history_path, b"test history", _T0 + i * _DAY)
        create_history_copy(history_path)
    set_history_copies_to_keep(0)
    _write(history_path, b"test history", _T0 + 2 * _DAY)

    assert create_history_copy(history_path) is None
    assert get_timed_copies(history_path) == []
    with pytest.raises(ValueError, match="invalid"):
        set_history_copies_to_keep(-1)


def test_no_history_yet(history_path: Path):
    assert create_history_copy(history_path) is None
    assert list(history_path.parent.iterdir()) == []


def test_backup_keep_history_copies_switch(tmp_path: Path):
    """--keep-history-copies limits the copies a backup keeps. This test does
    not use the OS keyring: the key is stored in the destination's
    configuration.
    """
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    dest_dir = tmp_path / "test-dest"
    env = dict(os.environ, USERPROFILE=str(home_dir), HOME=str(home_dir))
    atbu_path = shutil.which("oakchet-backup.exe") or shutil.which("oakchet-backup")
    assert atbu_path is not None

    def run_backup(*extra_args):
        proc = subprocess.run(
            [atbu_path, "backup", str(source_dir), str(dest_dir), "--no-hints", *extra_args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=300,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

    for i in range(4):
        (source_dir / f"test-file-{i}.txt").write_bytes(f"test data {i}".encode())
        if i == 0:
            run_backup("--full", "--unprotected-key")
        else:
            time.sleep(1.1)  # Backup names and copy names have one-second resolution.
            run_backup("--ih", "--keep-history-copies", "2")

    (history_path,) = list((dest_dir / ".oakchet" / "backup" / "history").glob("*.atbuinf"))
    assert len(get_timed_copies(history_path)) == 2
