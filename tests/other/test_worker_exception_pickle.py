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
r"""Exceptions returned from a worker process must reach the main process.
"""

from concurrent.futures import Future
from multiprocessing.reduction import ForkingPickler
from pathlib import Path

from azure.core.exceptions import AzureError
import pytest

from oakchet_backup.backup.backup_constants import BACKUP_OPERATION_NAME_BACKUP
from oakchet_backup.backup.backup_core import (
    BackupAnomaly,
    BackupPipelineWorkItem,
    file_operation_future_result,
    run_operation_stage,
)
from oakchet_backup.backup.backup_dao import BackupFileInformation
from oakchet_backup.backup.exception import WorkerProcessError


class _FailingOperationRunner:
    def __init__(self, ex: Exception):
        self.ex = ex

    def run(self, wi: BackupPipelineWorkItem):
        wi.file_info.exception = self.ex
        wi.file_info.is_successful = False
        return (wi.file_info, self.ex)


def _make_azure_error() -> AzureError:
    # AzureError keeps sys.exc_info() in attributes, so it must be created while
    # handling another exception (as the Azure SDK does) to hold a traceback.
    try:
        raise ValueError("Incorrect padding")
    except ValueError:
        return AzureError("Incorrect padding")


def _run_failing_stage(tmp_path: Path, ex: Exception) -> BackupPipelineWorkItem:
    wi = BackupPipelineWorkItem(
        operation_name=BACKUP_OPERATION_NAME_BACKUP,
        file_info=BackupFileInformation(path=str(tmp_path / "test-file.txt")),
        is_qualified=True,
        operation_runner=_FailingOperationRunner(ex),
    )
    return run_operation_stage(wi)


def test_unpicklable_worker_exception_reaches_main_process(tmp_path: Path):
    azure_error = _make_azure_error()
    with pytest.raises(TypeError, match="pickle"):
        ForkingPickler.dumps(azure_error)

    wi = _run_failing_stage(tmp_path, azure_error)

    # As the process pool sends the work item back to the main process.
    received_wi: BackupPipelineWorkItem = ForkingPickler.loads(
        ForkingPickler.dumps(wi)
    )

    assert isinstance(received_wi.file_info.exception, WorkerProcessError)
    assert str(received_wi.file_info.exception) == "AzureError: Incorrect padding"
    assert len(received_wi.exceptions) == 1
    assert isinstance(received_wi.exceptions[0], WorkerProcessError)

    f = Future()
    f.set_result(received_wi)
    anomalies: list[BackupAnomaly] = []
    result_fi = file_operation_future_result(
        f=f,
        anomalies=anomalies,
        the_operation="Backup",
    )
    assert not result_fi.is_successful
    assert len(anomalies) == 1
    assert "AzureError: Incorrect padding" in anomalies[0].message
    assert "pickle" not in anomalies[0].message


def test_picklable_worker_exception_is_kept(tmp_path: Path):
    ex = OSError("Test read failure.")

    wi = _run_failing_stage(tmp_path, ex)

    assert wi.file_info.exception is ex
    assert wi.exceptions == [ex]
