# Copyright 2026 Ashley R. Thomas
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
r"""Opening a history database made by a newer release (a schema version this
release does not know) stops before changing anything (F34).
"""

import sqlite3
from pathlib import Path

import pytest

from oakchet_backup.backup.db_api import DbAppApi
from oakchet_backup.backup.exception import BackupDatabaseSchemaError

TEST_NEWER_VERSION = "9.99"


def _make_history_at_version(path: Path, version: str):
    # Test data only.
    api = DbAppApi.create_new_db(
        new_db_file_path=str(path), backup_base_name="test-backup", storage_def_id="test-id"
    )
    api.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE backup_db SET version=?", (version,))
        conn.commit()
    finally:
        conn.close()


def _db_version(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT version FROM backup_db").fetchone()[0]
    finally:
        conn.close()


def test_open_newer_schema_fails_clearly_and_changes_nothing(tmp_path: Path):
    path = tmp_path / "test-backup.atbuinf"
    _make_history_at_version(path, TEST_NEWER_VERSION)
    content_before = path.read_bytes()

    with pytest.raises(BackupDatabaseSchemaError, match="newer release"):
        DbAppApi.open_db(path)

    # No numbered backup copy was made, and the history is unchanged.
    assert [p.name for p in tmp_path.iterdir()] == [path.name]
    assert path.read_bytes() == content_before
    assert _db_version(path) == TEST_NEWER_VERSION
