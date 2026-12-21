# Copyright 2022-2024 Ashley R. Thomas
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
r"""History slices (F1): the history of one backup, standalone.

A slice is a history database (same schema) holding:

- the backup it is for, in full: its specific_backups row and all of its
  backup_file_info rows, with their paths and digests;
- partial copies of earlier backups: for each unchanged or duplicate file, the
  row holding the file's data (its backing row), found as restore finds it,
  with the specific_backups row of the backup it was captured in;
- a history_slice table naming the backup the slice is for.

So a slice can restore its backup on its own, without any other history.
Row ids are those of the history the slice was made from.

A slice is made to be stored and merged into a history, so it has the tables
but not the indexes of a history (about a third of its size).
"""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Union

from .backup_dao import get_db_api
from .db_api import DbAppApi
from .exception import BackupInformationError

HISTORY_SLICE_TABLE = "history_slice"
HISTORY_SLICE_FORMAT_VERSION = "1"


def _get_columns(db: sqlite3.Connection, table: str) -> str:
    return ", ".join(row[1] for row in db.execute(f"PRAGMA main.table_info({table});"))


def _copy_rows(db: sqlite3.Connection, table: str, where_expr: str, parameters=()):
    columns = _get_columns(db, table)
    db.execute(
        f"INSERT INTO main.{table} ({columns}) "
        f"SELECT {columns} FROM h.{table} WHERE {where_expr};",
        parameters,
    )


def create_history_slice(
    history_path: Union[str, Path],
    specific_backup_name: str,
    slice_path: Union[str, Path],
):
    """Create the slice of history_path for the backup specific_backup_name at
    slice_path, which must not exist.
    """
    history_path = Path(history_path)
    slice_path = Path(slice_path)
    if slice_path.exists():
        raise FileExistsError(f"The history slice must not exist: {slice_path}")

    db_api = get_db_api(db_file_path=history_path)
    row = db_api.db.execute(
        "SELECT id FROM specific_backups WHERE name = ?;", (specific_backup_name,)
    ).fetchone()
    if row is None:
        raise BackupInformationError(
            f"The backup '{specific_backup_name}' was not found in the history: {history_path}"
        )
    sb_id = row[0]
    # The backing rows as restore finds them.
    bfi_list = db_api.get_bfi_matching_fn_pat(specific_backup_id=sb_id, fn_pat="*")
    backing_bfi_ids = sorted(
        {bfi.backing_fi.bfi_id for bfi in bfi_list if bfi.backing_fi is not None}
    )
    _, backup_base_name = db_api.get_backups_root()
    storage_def_id = db_api.get_storage_def_id()

    DbAppApi.create_new_db(
        new_db_file_path=slice_path,
        backup_base_name=backup_base_name,
        storage_def_id=storage_def_id,
    ).close()

    try:
        db = sqlite3.connect(slice_path, autocommit=True)
        try:
            (backups_id,) = db.execute("SELECT id FROM backups;").fetchone()
            db.execute("ATTACH DATABASE ? AS h;", (str(history_path),))
            db.execute("BEGIN;")
            db.execute("CREATE TEMP TABLE slice_bfi_ids (id INTEGER PRIMARY KEY);")
            db.execute(
                "INSERT INTO slice_bfi_ids "
                "SELECT id FROM h.backup_file_info WHERE specific_backup_id = ?;",
                (sb_id,),
            )
            db.executemany(
                "INSERT OR IGNORE INTO slice_bfi_ids (id) VALUES (?);",
                [(bfi_id,) for bfi_id in backing_bfi_ids],
            )
            slice_bfi = "SELECT id FROM slice_bfi_ids"
            sb_columns = _get_columns(db, "specific_backups")
            db.execute(
                f"INSERT INTO main.specific_backups ({sb_columns}) "
                f"SELECT {sb_columns.replace('backups_id', '?')} FROM h.specific_backups "
                f"WHERE id = ? OR id IN "
                f"(SELECT specific_backup_id FROM h.backup_file_info WHERE id IN ({slice_bfi}));",
                (backups_id, sb_id),
            )
            _copy_rows(
                db,
                "path_values",
                f"id IN (SELECT path_value_id FROM h.backup_file_info WHERE id IN ({slice_bfi}) "
                f"UNION SELECT discovery_path_value_id FROM h.backup_file_info "
                f"WHERE id IN ({slice_bfi}))",
            )
            _copy_rows(
                db,
                "digest_values",
                f"id IN (SELECT digest_value_id FROM h.backup_file_digests "
                f"WHERE backup_file_info_id IN ({slice_bfi}))",
            )
            _copy_rows(db, "backup_file_info", f"id IN ({slice_bfi})")
            _copy_rows(db, "backup_file_digests", f"backup_file_info_id IN ({slice_bfi})")
            db.execute(
                f"CREATE TABLE {HISTORY_SLICE_TABLE} "
                f"(backup_name TEXT NOT NULL, format_version TEXT NOT NULL, created_utc TEXT);"
            )
            db.execute(
                f"INSERT INTO {HISTORY_SLICE_TABLE} VALUES (?, ?, ?);",
                (
                    specific_backup_name,
                    HISTORY_SLICE_FORMAT_VERSION,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            # Indexes made by the schema (SQLite's own, for UNIQUE and PRIMARY
            # KEY, have no SQL and cannot be dropped).
            index_names = db.execute(
                "SELECT name FROM main.sqlite_master WHERE type = 'index' AND sql IS NOT NULL;"
            ).fetchall()
            for (index_name,) in index_names:
                db.execute(f"DROP INDEX main.{index_name};")
            db.execute("COMMIT;")
            db.execute("DETACH DATABASE h;")
            db.execute("VACUUM;")
        finally:
            db.close()
    except:
        slice_path.unlink(missing_ok=True)
        raise
