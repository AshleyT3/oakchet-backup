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

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
from typing import Union

from .backup_dao import close_db_api_for_file, get_db_api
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


@dataclass
class SliceMergeResult:
    # The backup the slice is for, by its name in the history merged into.
    backup_name: str
    # Backups added to the history, by name, oldest first. A backup the slice
    # only has partial copies of is added with just those rows.
    backups_added: list[str] = field(default_factory=list)
    file_rows_added: int = 0


_SPECIFIC_BACKUP_SUFFIX_RE = re.compile(r"-\d{8}-\d{6}")


def _get_one_row(db: sqlite3.Connection, query: str, what: str) -> tuple:
    rows = db.execute(query).fetchall()
    if len(rows) != 1:
        raise BackupInformationError(f"Expected one {what}, but found {len(rows)}.")
    return rows[0]


def merge_history_slice(
    history_path: Union[str, Path],
    slice_path: Union[str, Path],
) -> SliceMergeResult:
    """Add to the history at history_path the rows of the slice at slice_path
    that the history does not have, so merging the same slice again changes
    nothing. A file row is identified by its backup's name, its path and its
    discovery path; rows already in the history are left as they are.

    The slice's backup names are mapped to the history's backup name (e.g., the
    history was recovered under a new storage definition name). A slice of
    another destination, by its stored destination ID, is refused. All or
    nothing: on any error, the history is unchanged.

    Both files may be upgraded to the current history schema first.
    """
    history_path = Path(history_path)
    slice_path = Path(slice_path)
    # Upgrade either file if needed, as opening any history does.
    for path in [history_path, slice_path]:
        close_db_api_for_file(db_file_path=path)
        DbAppApi.open_db(db_file_path=path).close()

    db = sqlite3.connect(history_path, autocommit=True)
    try:
        db.execute("ATTACH DATABASE ? AS s;", (str(slice_path),))
        (integrity,) = _get_one_row(db, "PRAGMA s.integrity_check;", "integrity check result")
        if integrity != "ok":
            raise BackupInformationError(f"The history slice is damaged: {integrity}")
        has_marker = db.execute(
            "SELECT 1 FROM s.sqlite_master WHERE type = 'table' AND name = ?;",
            (HISTORY_SLICE_TABLE,),
        ).fetchone()
        if not has_marker:
            raise BackupInformationError("The file is not a history slice.")
        slice_backup_name, format_version = _get_one_row(
            db,
            f"SELECT backup_name, format_version FROM s.{HISTORY_SLICE_TABLE};",
            "history slice description",
        )
        if format_version != HISTORY_SLICE_FORMAT_VERSION:
            raise BackupInformationError(
                f"The history slice format '{format_version}' is not known "
                f"(known: '{HISTORY_SLICE_FORMAT_VERSION}')."
            )
        (version,) = _get_one_row(db, "SELECT version FROM main.backup_db;", "history version")
        (slice_version,) = _get_one_row(db, "SELECT version FROM s.backup_db;", "slice version")
        if slice_version != version:
            raise BackupInformationError(
                f"The history slice's schema version {slice_version} differs from "
                f"the history's {version}."
            )
        backups_id, base_name, storage_def_id = _get_one_row(
            db, "SELECT id, name, storage_def_id FROM main.backups;", "backup in the history"
        )
        slice_base_name, slice_storage_def_id = _get_one_row(
            db, "SELECT name, storage_def_id FROM s.backups;", "backup in the history slice"
        )
        if storage_def_id and slice_storage_def_id and storage_def_id != slice_storage_def_id:
            raise BackupInformationError(
                f"The history slice belongs to another destination: its "
                f"destination ID is {slice_storage_def_id}, the history's is "
                f"{storage_def_id}."
            )

        def name_in_history(name: str) -> str:
            suffix = name[len(slice_base_name) :]
            if not name.startswith(slice_base_name) or not _SPECIFIC_BACKUP_SUFFIX_RE.fullmatch(
                suffix
            ):
                raise BackupInformationError(
                    f"The backup '{name}' in the history slice is not named "
                    f"'{slice_base_name}' followed by a timestamp."
                )
            return f"{base_name}{suffix}"

        result = SliceMergeResult(backup_name=name_in_history(slice_backup_name))

        db.execute("BEGIN;")
        # The slice's backups, by their names in the history.
        db.execute("CREATE TEMP TABLE sb_map (s_id INTEGER PRIMARY KEY, name TEXT NOT NULL);")
        db.executemany(
            "INSERT INTO sb_map VALUES (?, ?);",
            [
                (s_id, name_in_history(name))
                for s_id, name in db.execute(
                    "SELECT id, name FROM s.specific_backups ORDER BY backup_start_time_utc;"
                ).fetchall()
            ],
        )
        sb_columns = [
            c
            for c in _get_columns(db, "specific_backups").split(", ")
            if c not in ("id", "backups_id", "name")
        ]
        result.backups_added = [
            name
            for (name,) in db.execute(
                "SELECT m.name FROM sb_map m JOIN s.specific_backups ssb ON ssb.id = m.s_id "
                "WHERE m.name NOT IN (SELECT name FROM main.specific_backups) "
                "ORDER BY ssb.backup_start_time_utc;"
            ).fetchall()
        ]
        db.execute(
            f"INSERT INTO main.specific_backups (backups_id, name, {', '.join(sb_columns)}) "
            f"SELECT ?, m.name, {', '.join(f'ssb.{c}' for c in sb_columns)} "
            f"FROM sb_map m JOIN s.specific_backups ssb ON ssb.id = m.s_id "
            f"WHERE m.name NOT IN (SELECT name FROM main.specific_backups) "
            f"ORDER BY ssb.backup_start_time_utc;",
            (backups_id,),
        )
        db.execute(
            "INSERT INTO main.path_values (path, path_lc_digest) "
            "SELECT spv.path, spv.path_lc_digest FROM s.path_values spv "
            "WHERE NOT EXISTS (SELECT 1 FROM main.path_values pv WHERE pv.path = spv.path);"
        )
        db.execute(
            "INSERT INTO main.digest_values (digest_type, digest) "
            "SELECT sdv.digest_type, sdv.digest FROM s.digest_values sdv "
            "WHERE NOT EXISTS (SELECT 1 FROM main.digest_values dv "
            "WHERE dv.digest_type IS sdv.digest_type AND dv.digest = sdv.digest);"
        )
        # The slice's file rows the history does not have, with their backup
        # and path ids in the history, and their new ids.
        db.execute(
            """
CREATE TEMP TABLE bfi_new AS
SELECT sbfi.id AS s_id, sb.id AS sb_id, pv.id AS pv_id, dpv.id AS dpv_id
FROM s.backup_file_info sbfi
JOIN sb_map m ON m.s_id = sbfi.specific_backup_id
JOIN main.specific_backups sb ON sb.name = m.name
JOIN s.path_values spv ON spv.id = sbfi.path_value_id
JOIN main.path_values pv ON pv.path = spv.path
JOIN s.path_values sdpv ON sdpv.id = sbfi.discovery_path_value_id
JOIN main.path_values dpv ON dpv.path = sdpv.path
WHERE NOT EXISTS (
    SELECT 1 FROM main.backup_file_info bfi
    WHERE bfi.specific_backup_id = sb.id
        AND bfi.path_value_id = pv.id
        AND bfi.discovery_path_value_id = dpv.id
);
"""
        )
        (bfi_id_base,) = db.execute(
            "SELECT IFNULL(MAX(id), 0) FROM main.backup_file_info;"
        ).fetchone()
        db.execute(
            "CREATE TEMP TABLE bfi_map AS "
            "SELECT s_id, ? + ROW_NUMBER() OVER (ORDER BY s_id) AS id FROM bfi_new;",
            (bfi_id_base,),
        )
        bfi_columns = [
            c
            for c in _get_columns(db, "backup_file_info").split(", ")
            if c not in ("id", "specific_backup_id", "path_value_id", "discovery_path_value_id")
        ]
        c = db.execute(
            f"INSERT INTO main.backup_file_info "
            f"(id, specific_backup_id, path_value_id, discovery_path_value_id, "
            f"{', '.join(bfi_columns)}) "
            f"SELECT bm.id, n.sb_id, n.pv_id, n.dpv_id, "
            f"{', '.join(f'sbfi.{c}' for c in bfi_columns)} "
            f"FROM bfi_new n JOIN bfi_map bm ON bm.s_id = n.s_id "
            f"JOIN s.backup_file_info sbfi ON sbfi.id = n.s_id ORDER BY bm.id;"
        )
        result.file_rows_added = c.rowcount
        db.execute(
            "INSERT INTO main.backup_file_digests (backup_file_info_id, digest_value_id) "
            "SELECT bm.id, dv.id FROM bfi_map bm "
            "JOIN s.backup_file_digests sbfd ON sbfd.backup_file_info_id = bm.s_id "
            "JOIN s.digest_values sdv ON sdv.id = sbfd.digest_value_id "
            "JOIN main.digest_values dv "
            "ON dv.digest_type IS sdv.digest_type AND dv.digest = sdv.digest;"
        )
        db.execute("COMMIT;")
    except:
        if db.in_transaction:
            db.execute("ROLLBACK;")
        raise
    finally:
        db.close()
    return result
