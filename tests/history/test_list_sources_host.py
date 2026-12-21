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
r"""list backup:* shows each backup's machine name (F30) and sources (F29).
These tests do not use the OS keyring: the backup encryption key is stored in
the destination's configuration.
"""

import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess

import pytest

# Test data only. The sources are given as c, a, b on the command line. Each
# rule puts a different one first: command-line order source-c, most files
# source-b, alphabetical source-a.
_TEST_FILES = {
    "source-a/test-file-0.txt": b"test data 0",
    "source-b/test-file-1.txt": b"test data 1",
    "source-b/test-file-2.txt": b"test data 2",
    "source-b/test-file-3.txt": b"test data 3",
    "source-c/test-file-4.txt": b"test data 4",
}

_TEST_HOST_NAME = "test-host-1"


@pytest.fixture(name="env")
def fixture_env(tmp_path: Path):
    for rel_path, data in _TEST_FILES.items():
        (tmp_path / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel_path).write_bytes(data)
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

    sources = [tmp_path / "source-a", tmp_path / "source-b", tmp_path / "source-c"]
    dest_dir = tmp_path / "test-dest"
    return sources, dest_dir, run_atbu


def _backup(run_atbu, sources, dest_dir, *extra_args):
    source_a, source_b, source_c = sources
    returncode, output = run_atbu(
        [
            "backup",
            str(source_c),
            str(source_a),
            str(source_b),
            str(dest_dir),
            "--full",
            "--unprotected-key",
            "--no-hints",
            *extra_args,
        ]
    )
    assert returncode == 0, output


def _list_backup_lines(run_atbu, dest_dir, *extra_args) -> list[str]:
    returncode, output = run_atbu(["list", str(dest_dir), "backup:*", *extra_args])
    assert returncode == 0, output
    lines = [
        line.strip()
        for line in output.splitlines()
        if re.match(r"^\s+test-dest-\d{8}-\d{6}", line)
    ]
    assert lines, output
    return lines


def _q(path: Path) -> str:
    return re.escape(f"'{path}'")


def test_list_shows_host_name_and_sources_in_command_line_order(env):
    sources, dest_dir, run_atbu = env
    source_a, source_b, source_c = sources
    _backup(run_atbu, sources, dest_dir, "--host-name", _TEST_HOST_NAME)

    (line,) = _list_backup_lines(run_atbu, dest_dir)
    assert re.fullmatch(
        rf"test-dest-\d{{8}}-\d{{6}}  {_TEST_HOST_NAME}  {_q(source_c)} \(\+2 more\)",
        line,
    ), line

    (line,) = _list_backup_lines(run_atbu, dest_dir, "--show-sources", "3")
    assert re.fullmatch(
        rf"test-dest-\d{{8}}-\d{{6}}  {_TEST_HOST_NAME}  {_q(source_c)} {_q(source_a)} {_q(source_b)}",
        line,
    ), line

    (line,) = _list_backup_lines(run_atbu, dest_dir, "--show-sources", "0")
    assert re.fullmatch(r"test-dest-\d{8}-\d{6}", line), line


def test_list_shows_this_machine_name_by_default(env):
    sources, dest_dir, run_atbu = env
    source_a, source_b, source_c = sources
    _backup(run_atbu, sources, dest_dir)

    (line,) = _list_backup_lines(run_atbu, dest_dir)
    assert line.split("  ")[1] == socket.gethostname(), line


def test_list_shows_dash_with_no_host_name(env):
    sources, dest_dir, run_atbu = env
    source_a, source_b, source_c = sources
    _backup(run_atbu, sources, dest_dir, "--no-host-name")

    (line,) = _list_backup_lines(run_atbu, dest_dir)
    assert re.fullmatch(
        rf"test-dest-\d{{8}}-\d{{6}}  -  {_q(source_c)} \(\+2 more\)", line
    ), line


def test_backup_refuses_empty_host_name(env):
    sources, dest_dir, run_atbu = env
    source_a, source_b, source_c = sources
    returncode, output = run_atbu(
        [
            "backup",
            str(source_a),
            str(dest_dir),
            "--full",
            "--unprotected-key",
            "--no-hints",
            "--host-name",
            " ",
        ]
    )
    assert returncode != 0, output
    assert "--host-name label cannot be empty" in output, output
    assert not dest_dir.exists()


def _get_history_db_path(dest_dir: Path) -> Path:
    (db_path,) = list((dest_dir / ".oakchet" / "backup" / "history").glob("*.atbuinf"))
    return db_path


def test_list_upgrades_older_history_and_shows_source_with_most_files(env):
    """A history from before host and sources were saved (schema 0.05): after
    the upgrade, list shows no machine name and puts the source with the most
    files first.
    """
    sources, dest_dir, run_atbu = env
    source_a, source_b, source_c = sources
    _backup(run_atbu, sources, dest_dir, "--host-name", _TEST_HOST_NAME)
    db_path = _get_history_db_path(dest_dir)
    with sqlite3.connect(db_path) as db:
        db.execute("ALTER TABLE specific_backups DROP COLUMN host_name;")
        db.execute("ALTER TABLE specific_backups DROP COLUMN source_paths;")
        db.execute("UPDATE backup_db SET version = '0.05';")
    db.close()
    files_before = set(db_path.parent.iterdir())

    (line,) = _list_backup_lines(run_atbu, dest_dir, "--show-sources", "3")

    # source-b has the most files; source-a and source-c tie, alphabetical.
    assert re.fullmatch(
        rf"test-dest-\d{{8}}-\d{{6}}  -  {_q(source_b)} {_q(source_a)} {_q(source_c)}",
        line,
    ), line
    with sqlite3.connect(db_path) as db:
        (version,) = db.execute("SELECT version FROM backup_db;").fetchone()
    db.close()
    assert version == "0.06"
    # The copy made before the upgrade.
    assert [p.name for p in set(db_path.parent.iterdir()) - files_before] == [
        f"{db_path.name}.pre-upgrade-0.05"
    ]
