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
r"""BackupFile tests.
"""

import multiprocessing
import os
from pathlib import Path

import pytest

from atbu.mp_pipeline.mp_pipeline import PipeConnectionIO, PipeConnectionMessage

from oakchet_backup.backup.backup_constants import (
    BACKUP_OPERATION_NAME_BACKUP,
    BACKUP_PIPE_CMD_COMPRESSION_VIA_PIPE_BEGIN,
)
from oakchet_backup.backup.backup_core import (
    BackupFile,
    BackupPipelineWorkItem,
    BackupStorageWriter,
    StorageDefinition,
)
from oakchet_backup.backup.backup_dao import BackupFileInformation
from oakchet_backup.backup.constants import (
    CONFIG_INTERFACE_TYPE_FILESYSTEM,
    CONFIG_VALUE_NAME_CONTAINER,
    CONFIG_VALUE_NAME_INTERFACE_TYPE,
    CONFIG_VALUE_NAME_PROVIDER,
)
from oakchet_backup.backup.exception import BackupException
from oakchet_backup.backup.storage_interface.base import StorageInterfaceFactory
from oakchet_backup.backup.storage_interface.filesystem import (
    get_filesystem_storage_path,
)


class _TestNameReservations:
    # Stands in for BackupNameReservations, which needs a multiprocessing manager.
    def __init__(self):
        self.reserved_names = set()

    def reserve_name(self, name) -> bool:
        if name in self.reserved_names:
            return False
        self.reserved_names.add(name)
        return True

    def unreserve_name(self, name) -> bool:
        if name not in self.reserved_names:
            return False
        self.reserved_names.remove(name)
        return True


def _filesystem_storage_def(storage_dir: Path) -> StorageDefinition:
    return StorageDefinition(
        storage_def_name="test-storage",
        driver_factory=StorageInterfaceFactory(
            storage_def_dict={
                CONFIG_VALUE_NAME_INTERFACE_TYPE: CONFIG_INTERFACE_TYPE_FILESYSTEM,
                CONFIG_VALUE_NAME_PROVIDER: CONFIG_INTERFACE_TYPE_FILESYSTEM,
                CONFIG_VALUE_NAME_CONTAINER: str(storage_dir),
            }
        ),
        container_name=str(storage_dir),
    )


def test_backup_file_pipe_closed_mid_file_fails_and_stops_upload(tmp_path: Path):
    source_path = tmp_path / "test-file.bin"
    source_path.write_bytes(os.urandom(1024))
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir()
    storage_def = _filesystem_storage_def(storage_dir)
    file_info = BackupFileInformation(path=str(source_path))
    file_info.size_in_bytes = source_path.stat().st_size

    # The compression stage begins sending compressed data, then its process
    # stops before it sends its final data (see PipeConnectionIO.write_eof).
    conn_r, conn_w = multiprocessing.Pipe(duplex=False)
    pw = PipeConnectionIO(conn_w, is_write=True)
    pw.send_message(
        msg=PipeConnectionMessage(cmd=BACKUP_PIPE_CMD_COMPRESSION_VIA_PIPE_BEGIN)
    )
    pw.write(b"test data")
    conn_w.close()

    wi = BackupPipelineWorkItem(
        operation_name=BACKUP_OPERATION_NAME_BACKUP,
        file_info=file_info,
        is_qualified=True,
    )
    wi.pipe_conn = conn_r
    backup_file = BackupFile(
        file_info=file_info,
        storage_def=storage_def,
        object_name_hash_salt=os.urandom(32),
        object_name_reservations=_TestNameReservations(),
        is_dryrun=False,
    )
    try:
        result_fi, ex = backup_file.run(wi)

        assert ex is not None
        assert not result_fi.is_successful
        # The upload of the incomplete data stopped, with no object stored.
        assert backup_file.writer_future.done()
        assert backup_file.writer_future.exception() is not None
        assert [p for p in storage_dir.rglob("*") if p.is_file()] == []
    finally:
        # If the upload is still waiting for data, end it so the test can exit.
        if not backup_file.writer_future.done():
            backup_file.backup_queue_iterator.queue.put(bytes())
            backup_file.writer_future.result()


_TEST_FORCED_NAME = "zz-backup-info-20260101-000000.atbuinf"


def _forced_name_writer(tmp_path: Path, reservations) -> BackupStorageWriter:
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(exist_ok=True)
    return BackupStorageWriter(
        source_path=str(tmp_path / "test-history.atbuinf"),
        queue_iterator=None,  # Not reached: the name check comes first.
        storage_def=_filesystem_storage_def(storage_dir),
        object_name_hash_salt=os.urandom(32),
        object_name_reservations=reservations,
        force_object_name=_TEST_FORCED_NAME,
    )


def test_forced_object_name_already_in_storage_fails_clearly(tmp_path: Path):
    """A forced name (the history object) already in the destination stops
    with a clear error and leaves the existing object alone (B42). Before,
    the name retry loop raised NameError."""
    reservations = _TestNameReservations()
    writer = _forced_name_writer(tmp_path, reservations)
    existing = get_filesystem_storage_path(
        root=tmp_path / "storage", object_name=_TEST_FORCED_NAME
    )
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"test data: existing object")

    with pytest.raises(BackupException, match="already exists"):
        writer.run()

    assert existing.read_bytes() == b"test data: existing object"
    assert reservations.reserved_names == set()


def test_forced_object_name_reserved_by_sibling_fails_clearly(tmp_path: Path):
    """A forced name another upload in this backup has reserved stops with a
    clear error (B42)."""
    reservations = _TestNameReservations()
    reservations.reserve_name(_TEST_FORCED_NAME)
    writer = _forced_name_writer(tmp_path, reservations)

    with pytest.raises(BackupException, match="already reserved"):
        writer.run()

    # The sibling's reservation stays.
    assert reservations.reserved_names == {_TEST_FORCED_NAME}
