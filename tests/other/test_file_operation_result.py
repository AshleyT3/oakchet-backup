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
r"""File operation result tests.
"""

from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest

from oakchet_backup.backup.backup_constants import BACKUP_OPERATION_NAME_BACKUP
from oakchet_backup.backup.backup_core import (
    Backup,
    BackupAnomaly,
    BackupPipelineWorkItem,
    file_operation_future_result,
)
from oakchet_backup.backup.backup_dao import BackupFileInformation


def test_work_item_exception_fails_successful_file_info(tmp_path: Path):
    # A later stage marked the file successful (e.g., its upload completed), but
    # an earlier stage failed (e.g., its process stopped), adding an exception to
    # the work item only.
    file_info = BackupFileInformation(path=str(tmp_path / "test-file.txt"))
    file_info.is_successful = True
    wi = BackupPipelineWorkItem(
        operation_name=BACKUP_OPERATION_NAME_BACKUP,
        file_info=file_info,
        is_qualified=True,
    )
    wi.append_exception(RuntimeError("Test stage failure."))
    f = Future()
    f.set_result(wi)
    anomalies: list[BackupAnomaly] = []

    result_fi = file_operation_future_result(
        f=f,
        anomalies=anomalies,
        the_operation="Backup",
    )

    assert result_fi is file_info
    assert not result_fi.is_successful
    assert isinstance(result_fi.exception, RuntimeError)
    assert len(anomalies) == 1


def _create_history_db_backup(
    tmp_path: Path, upload_full_history: bool, is_slice_stored: bool
) -> tuple[Backup, list[BackupPipelineWorkItem], list[str]]:
    """A Backup with only the attributes used by _backup_history_db. Each
    submitted full history upload fails in its BackupFile stage, which records
    the exception in the file info and work item, not as a Future exception.
    The history slice (tested elsewhere) is only recorded.
    """
    submitted_wi: list[BackupPipelineWorkItem] = []

    def submit(wi: BackupPipelineWorkItem):
        submitted_wi.append(wi)
        wi.file_info.is_successful = False
        wi.file_info.exception = RuntimeError("Test upload failure.")
        wi.append_exception(wi.file_info.exception)
        f = Future()
        f.set_result(wi)
        return f

    slice_stamps: list[str] = []

    def store_history_slice(backup_start_time_stamp: str) -> bool:
        slice_stamps.append(backup_start_time_stamp)
        return is_slice_stored

    backup = Backup.__new__(Backup)
    backup.is_dryrun = False
    backup.anomalies = []
    backup._upload_full_history = upload_full_history
    backup._storage_def = SimpleNamespace(storage_persisted_backup_info=True)
    backup._backup_history = SimpleNamespace(
        primary_db_full_path=tmp_path / "test-history.atbuinf"
    )
    backup.final_results = SimpleNamespace(
        get_backup_start_time_stamp_utc=lambda: "20220101-000000"
    )
    backup._subprocess_pipeline = SimpleNamespace(submit=submit)
    backup._store_history_slice = store_history_slice
    return backup, submitted_wi, slice_stamps


def test_backup_history_db_failure_is_reported(tmp_path: Path):
    backup, submitted_wi, slice_stamps = _create_history_db_backup(
        tmp_path, upload_full_history=True, is_slice_stored=True
    )

    backup._backup_history_db()

    assert slice_stamps == ["20220101-000000"]
    assert len(submitted_wi) == 1
    assert submitted_wi[0].file_info.storage_object_name == (
        "zz-backup-info-20220101-000000.atbuinf"
    )
    assert len(backup.anomalies) == 1
    assert isinstance(backup.anomalies[0].exception, RuntimeError)


@pytest.mark.parametrize(
    "upload_full_history, is_slice_stored, is_full_history_stored",
    [
        (False, True, False),
        (False, False, True),
        (True, True, True),
        (True, False, True),
    ],
)
def test_full_history_stored_if_asked_or_slice_not_stored(
    tmp_path: Path, upload_full_history, is_slice_stored, is_full_history_stored
):
    backup, submitted_wi, slice_stamps = _create_history_db_backup(
        tmp_path, upload_full_history, is_slice_stored
    )

    backup._backup_history_db()

    assert slice_stamps == ["20220101-000000"]
    assert len(submitted_wi) == (1 if is_full_history_stored else 0)
