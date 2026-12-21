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
r"""Recover-related command line handlers.
"""

from concurrent.futures import Future
from concurrent import futures
from concurrent.futures import ALL_COMPLETED
import os
import logging
from pathlib import Path
import re
import shutil
from shutil import copy2
import tempfile

from atbu.common.exception import (
    ANOMALY_KIND_EXCEPTION,
    InvalidCommandLineArgument,
    exc_to_string,
)
from atbu.common.util_helpers import prompt_YN
from atbu.mp_pipeline.mp_global import (
    get_process_pool_exec_init_func,
    get_process_pool_exec_init_args,
    switch_to_non_queued_logging,
    reinitialize_logging,
)
from atbu.mp_pipeline.mp_pipeline import (
    MultiprocessingPipeline,
    SubprocessPipelineStage,
)

from .constants import TEMP_NAME_PREFIX
from .exception import (
    BackupInformationRecoveryFailed,
    StorageDefinitionNotFoundError,
)
from .config import (
    AtbuConfig,
)
from .restore import RestoreFile
from .backup_core import (
    BACKUP_INFO_SLICE_STORAGE_PREFIX,
    BACKUP_INFO_STORAGE_PREFIX,
    BACKUP_OPERATION_NAME_RESTORE,
    ANOMALY_KIND_UNEXPECTED_STATE,
    BACKUP_INFO_EXTENSION,
    BackupAnomaly,
    BackupFileInformation,
    StorageDefinition,
    file_operation_future_result,
    BackupPipelineWorkItem,
    is_qualified_for_operation,
    run_operation_stage,
)
from .backup_dao import close_db_api_for_file, rename_backup_information
from .db_api import DbAppApi
from .history_slices import merge_history_slice


def handle_restore_backup_info(
    storage_def_name: str,
    atbu_cfg: AtbuConfig,
    prompt_if_exists: bool = True,
):
    backup_info_dir = atbu_cfg.get_primary_backup_info_dir()
    storage_def_dict = atbu_cfg.get_storage_def_with_resolved_secrets_deep_copy(
        storage_def_name=storage_def_name
    )
    sd = StorageDefinition.storage_def_from_dict(
        storage_def_name=storage_def_name, storage_def_dict=storage_def_dict
    )
    existing_backup_info = atbu_cfg.get_primary_backup_info_file_paths(
        storage_def_name=storage_def_name
    )
    if prompt_if_exists and len(existing_backup_info) > 0:
        print(f"Found existing local backup info for {storage_def_name}:")
        for ebi in existing_backup_info:
            print(f"  {ebi}")
        print(
            f"""
The recover operation may need to overwrite some or all of the backup information files
listed above. If you are uncertain, you may want to backup those files before proceeding.
"""
        )
        a = prompt_YN(
            prompt_msg=f"You are about to overwrite local backup information.",
            prompt_question=f"Are you certain you want to overwrite local backup information? ",
            default_enter_ans="n",
        )
        if a != "y":
            print("The local backup information will not be overwritten.")
            print("The recovery will be aborted.")
            return

    anomalies: list[BackupAnomaly] = []
    # The temp directories are on the same drive as backup_info_dir, so that
    # each restored file can be moved into place (see RestoreFile).
    backup_info_dir.mkdir(parents=True, exist_ok=True)
    # History slices (F1) are restored here, then merged into the history.
    slices_dir = Path(
        tempfile.mkdtemp(prefix=f"{TEMP_NAME_PREFIX}recslices_", dir=backup_info_dir)
    )
    try:
        _recover_backup_info(
            sd=sd,
            backup_info_dir=backup_info_dir,
            slices_dir=slices_dir,
            anomalies=anomalies,
        )
    finally:
        shutil.rmtree(slices_dir, ignore_errors=True)


# <prefix>-<backup start time YYYYMMDD-HHMMSS>.atbuinf
_RE_STORED_HISTORY_STAMP = re.compile(
    rf"-(\d{{8}}-\d{{6}}){re.escape(BACKUP_INFO_EXTENSION)}$", re.IGNORECASE
)


def _get_stored_history_stamp(object_name: str) -> str:
    """The backup start time in a stored history object's name, or None."""
    m = _RE_STORED_HISTORY_STAMP.search(object_name)
    return m.group(1) if m else None


def _get_stored_history_objects(container, prefix: str) -> list:
    """The stored history objects with the prefix, oldest backup first. Objects
    whose name has no backup start time are left out.
    """
    objects = []
    for bio in container.list_objects(prefix=prefix):
        if _get_stored_history_stamp(bio.name) is None:
            logging.info(f"Skipping a stored object with no backup time: {bio.name}")
            continue
        objects.append(bio)
    return sorted(objects, key=lambda bio: _get_stored_history_stamp(bio.name))


def _recover_backup_info(
    sd: StorageDefinition,
    backup_info_dir: Path,
    slices_dir: Path,
    anomalies: list[BackupAnomaly],
):
    """Restore the newest stored full history copy and all stored history
    slices, then merge into the history the slices of the backups that copy
    does not have. An older full copy is restored only if the newer ones
    cannot be restored or read.
    """
    storage_def_name = sd.storage_def_name
    logging.info(f"Restoring backup information...")
    interface = sd.create_storage_interface()
    c = interface.get_container(container_name=sd.container_name)
    # Backup information is stored with a generic name. Only that name
    # is searched: other objects, such as backed up files, can have
    # names starting with the storage definition name.
    full_copies = _get_stored_history_objects(c, BACKUP_INFO_STORAGE_PREFIX)
    slices = _get_stored_history_objects(c, BACKUP_INFO_SLICE_STORAGE_PREFIX)

    restore_paths = {slices_dir / str(bio.name): bio for bio in slices}
    restored: list[Path] = []
    full_copy_path = None
    for bio in reversed(full_copies):
        # Upon recovery, replace the generic portion with the specific
        # storage definition name.
        restore_path = backup_info_dir / (
            storage_def_name + bio.name.lower()[len(BACKUP_INFO_STORAGE_PREFIX) :]
        )
        restore_paths[restore_path] = bio
        restored.extend(
            _restore_objects(
                sd=sd,
                backup_info_dir=backup_info_dir,
                restore_paths=restore_paths,
                anomalies=anomalies,
            )
        )
        restore_paths = {}
        if restore_path in restored and _prepare_full_copy(
            full_copy_path=restore_path, storage_def_name=storage_def_name
        ):
            full_copy_path = restore_path
            break
        logging.warning(
            f"WARNING: The full history copy '{bio.name}' could not be restored or "
            f"read. An older copy, if any, is tried next."
        )
    # With no full copies stored, the slices are not restored yet.
    restored.extend(
        _restore_objects(
            sd=sd,
            backup_info_dir=backup_info_dir,
            restore_paths=restore_paths,
            anomalies=anomalies,
        )
    )
    recovered_slices = [p for p in restored if p.parent == slices_dir]

    history_path = backup_info_dir / f"{storage_def_name}{BACKUP_INFO_EXTENSION}"
    if full_copy_path is not None:
        logging.info(f"Copying the most recent backup information...")
        logging.info(f"  {full_copy_path}")
        logging.info(f"...to...")
        logging.info(f"  {history_path}")
        copy2(src=full_copy_path, dst=history_path)
        logging.info(f"Most recent backup information restored.")
    elif recovered_slices:
        logging.info(f"No full backup history copy found, starting a new history:")
        logging.info(f"  {history_path}")
        DbAppApi.create_new_db(
            new_db_file_path=history_path,
            backup_base_name=storage_def_name,
            overwrite=True,
            storage_def_id=sd.storage_def_id,
        ).close()
    else:
        raise BackupInformationRecoveryFailed(
            f"No backup history was found in the backup storage of '{storage_def_name}'."
        )
    _merge_recovered_slices(history_path=history_path, slice_paths=recovered_slices)
    _warn_of_missing_backups(
        history_path=history_path,
        storage_def_name=storage_def_name,
        stored_names=[str(bio.name) for bio in full_copies + slices],
    )


def _restore_objects(
    sd: StorageDefinition,
    backup_info_dir: Path,
    restore_paths: dict,
    anomalies: list[BackupAnomaly],
) -> list[Path]:
    """Restore each stored object (restore_paths value) to its path (key).
    Returns the paths restored successfully.
    """
    if not restore_paths:
        return []
    restored: list[Path] = []
    sp: MultiprocessingPipeline = None
    try:
        with tempfile.TemporaryDirectory(
            prefix=f"{TEMP_NAME_PREFIX}rectmp_", dir=backup_info_dir
        ) as temp_dir:
            restore_file_list: list[RestoreFile] = []
            print("Building file information for storage objects...")
            for restore_path, bio in restore_paths.items():
                print(f"    object name .... {bio.name}")
                print(f"    restore name ... {restore_path.name}")
                fi_bi = BackupFileInformation(path=str(restore_path.parent / bio.name))
                fi_bi.implicit_refresh_allowed = False
                fi_bi.populate_from_header = True
                fi_bi.size_in_bytes = bio.size  # Use storage size until header read.
                fi_bi.restore_path_override = str(restore_path)
                fi_bi.storage_object_name = str(bio.name)
                restore_file_list.append(
                    RestoreFile(
                        file_info=fi_bi,
                        dest_root_location=str(restore_path.parent),
                        allow_overwrite=True,
                        storage_def=sd,
                        temp_dir=temp_dir,
                    )
                )
            sp = MultiprocessingPipeline(
                name="Recover",
                max_simultaneous_work_items=min(os.cpu_count() // 2, 15),
                stages=[
                    SubprocessPipelineStage(
                        fn_determiner=is_qualified_for_operation,
                        fn_worker=run_operation_stage,
                    )
                ],
                process_initfunc=get_process_pool_exec_init_func(),
                process_initargs=get_process_pool_exec_init_args(),
            )

            fut_list: list[Future] = []
            for restore_file in restore_file_list:
                future = sp.submit(
                    work_item=BackupPipelineWorkItem(
                        operation_name=BACKUP_OPERATION_NAME_RESTORE,
                        file_info=restore_file.file_info,
                        is_qualified=True,
                        operation_runner=restore_file,
                    )
                )
                fut_list.append(future)
            done, not_done = futures.wait(set(fut_list), return_when=ALL_COMPLETED)
            if len(done) != len(fut_list):
                msg = (
                    f"Expected len(fut_list) restores to be "
                    f"completed but got {len(done)} instead. "
                    f"Processing whatever is done but you should "
                    f"resolves this issue for proper recovery. "
                    f"done={len(done)} not_done={len(not_done)}"
                )
                logging.error(msg)
                anomalies.append(
                    BackupAnomaly(
                        kind=ANOMALY_KIND_UNEXPECTED_STATE,
                        message=msg,
                    )
                )
            for f in done:
                fi = file_operation_future_result(
                    f=f, anomalies=anomalies, the_operation="Recover backup info"
                )
                if fi is not None and fi.is_successful:
                    logging.info(f"Successfully restored {fi.path}")
                    restored.append(Path(fi.restore_path_override))
    except Exception as ex:
        msg = f"Unhandled exception: {exc_to_string(ex)}"
        logging.error(msg)
        anomalies.append(
            BackupAnomaly(
                kind=ANOMALY_KIND_EXCEPTION,
                exception=ex,
                message=msg,
            )
        )
    finally:
        if sp is not None:
            sp.shutdown()
            anomalies.extend(sp.anomalies)
    return restored


def _prepare_full_copy(full_copy_path: Path, storage_def_name: str) -> bool:
    """Rename the backup stored in a restored full history copy to the name the
    backup is now known by. Returns False if the copy cannot be read.
    """
    # The backup information may have been stored under another storage
    # definition name, such as before an import under a new name. Each file's
    # stored backup name must match the name the file is now known by.
    try:
        old_backup_base_name = rename_backup_information(
            db_file_path=full_copy_path,
            new_backup_base_name=storage_def_name,
        )
    except Exception as ex:
        logging.warning(
            f"WARNING: The full history copy '{full_copy_path}' could not be read: "
            f"{exc_to_string(ex)}"
        )
        return False
    if old_backup_base_name != storage_def_name:
        logging.info(
            f"Renamed the backup from '{old_backup_base_name}' "
            f"to '{storage_def_name}':"
        )
        logging.info(f"  {full_copy_path}")
    return True


def _get_backup_names(history_path: Path) -> list[str]:
    close_db_api_for_file(db_file_path=history_path)
    with DbAppApi.open_db(db_file_path=history_path) as db_api:
        return [
            row[0]
            for row in db_api.db.execute(
                "SELECT name FROM specific_backups ORDER BY backup_start_time_utc;"
            )
        ]


def _merge_recovered_slices(history_path: Path, slice_paths: list[Path]):
    """Merge the history slices of backups the history does not have yet.
    Backups in the history before merging are complete (a full history copy).
    """
    if not slice_paths:
        return
    complete_names = set(_get_backup_names(history_path))
    complete_stamps = {name[-len("YYYYMMDD-HHMMSS") :] for name in complete_names}
    merged = 0
    for slice_path in sorted(slice_paths, key=lambda p: p.name):
        # zx-backup-info-<backup start time>.atbuinf
        stamp = slice_path.name[: -len(BACKUP_INFO_EXTENSION)][-len("YYYYMMDD-HHMMSS") :]
        if stamp in complete_stamps:
            continue
        try:
            result = merge_history_slice(history_path=history_path, slice_path=slice_path)
        except Exception as ex:
            logging.warning(
                f"WARNING: The history slice '{slice_path.name}' could not be merged "
                f"and was skipped: {exc_to_string(ex)}"
            )
            continue
        complete_names.add(result.backup_name)
        merged += 1
    logging.info(f"History slices merged: {merged}")
    partial_names = [n for n in _get_backup_names(history_path) if n not in complete_names]
    for name in partial_names:
        logging.warning(
            f"WARNING: The history of backup '{name}' is partial: neither a full "
            f"history copy nor its own history slice was recovered. It has only "
            f"the files later backups need for restores."
        )


def _warn_of_missing_backups(
    history_path: Path, storage_def_name: str, stored_names: list[str]
):
    """Warn of each backup that has a stored history (a full history copy or a
    slice, named by the backup's start time) but is not in the recovered
    history. For example, a backup recorded in a different history than the
    one in the newest full copy, and stored before history slices existed.
    """
    history_stamps = {
        name[-len("YYYYMMDD-HHMMSS") :] for name in _get_backup_names(history_path)
    }
    missing: dict[str, list[str]] = {}
    for name in stored_names:
        stamp = _get_stored_history_stamp(name)
        if stamp not in history_stamps:
            missing.setdefault(stamp, []).append(name)
    for stamp, names in sorted(missing.items()):
        logging.warning(
            f"WARNING: The backup '{storage_def_name}-{stamp}' is not in the "
            f"recovered history. Its stored history ({', '.join(names)}) was not "
            f"used: recover uses the newest readable full history copy and the "
            f"history slices. Its backed up files are still in the backup storage."
        )


def handle_recover(args):

    switch_to_non_queued_logging()

    logging.debug(f"handle_recover")
    storage_def_name = None
    storage_def_config_filename = None
    for arg in args.storage_def_cred_cfg:
        if os.path.isfile(arg):
            if storage_def_config_filename is not None:
                raise InvalidCommandLineArgument(
                    f"Expecting one filename maximum but got two: "
                    f"1={storage_def_config_filename} 2={arg}"
                )
            storage_def_config_filename = arg
        else:
            if storage_def_name is not None:
                raise InvalidCommandLineArgument(
                    f"Expecting one storage definition name but got two: "
                    f"1={storage_def_name} 2={arg}"
                )
            storage_def_name = arg

    # A storage def name which is a folder is always a filesystem storage...
    if storage_def_name and os.path.isdir(storage_def_name):
        filesystem_dir = os.path.abspath(storage_def_name)
        atbu_cfg: AtbuConfig
        atbu_cfg, storage_def_name, _ = AtbuConfig.access_filesystem_storage_config(
            storage_location_path=filesystem_dir,
            resolve_storage_def_secrets=False,
            create_if_not_exist=True,
            prompt_to_create=args.prompt,
        )
        # If a config/cred backup file was supplied, import.
        if storage_def_config_filename is not None:
            storage_def_name = atbu_cfg.restore_storage_def(
                storage_def_new_name=None,
                backup_file_path=storage_def_config_filename,
                prompt_if_exists=args.prompt,
                is_force=args.force,
                is_local_destination=True,
            )
            if storage_def_name is None:
                raise BackupInformationRecoveryFailed(
                    f"Could not recover the configuration from {storage_def_config_filename}"
                )
        if not atbu_cfg.is_storage_def_exists(storage_def_name=storage_def_name):
            raise StorageDefinitionNotFoundError(
                f"The storage definition was not found: {storage_def_name}"
            )

        reinitialize_logging()

        # Restore backup information.
        handle_restore_backup_info(
            storage_def_name=storage_def_name,
            atbu_cfg=atbu_cfg,
            prompt_if_exists=args.prompt,
        )
    else:
        # Non-filesystem (cloud) case.
        if storage_def_name is None:
            atbu_stg_cfg = AtbuConfig.create_from_file(path=storage_def_config_filename)
            storage_def_name = atbu_stg_cfg.storage_def_name
            storage_def_name = storage_def_name.lower()
        atbu_cfg, _, _ = AtbuConfig.access_cloud_storage_config(
            storage_def_name=storage_def_name,
            must_exist=False,
            create_if_not_exist=True,
            storage_def_dict_not_exist_ok=True,
        )
        if storage_def_config_filename is not None:
            # Import config/cred file.
            storage_def_name = atbu_cfg.restore_storage_def(
                storage_def_new_name=storage_def_name,
                backup_file_path=storage_def_config_filename,
                prompt_if_exists=args.prompt,
                is_force=args.force,
            )
            if storage_def_name is None:
                raise BackupInformationRecoveryFailed(
                    f"Could not recover the configuration from {storage_def_config_filename}"
                )
        if not atbu_cfg.is_storage_def_exists(storage_def_name=storage_def_name):
            raise StorageDefinitionNotFoundError(
                f"The storage definition was not found: {storage_def_name}"
            )

        reinitialize_logging()

        handle_restore_backup_info(
            storage_def_name=storage_def_name,
            atbu_cfg=atbu_cfg,
            prompt_if_exists=args.prompt,
        )
    logging.info(f"Completed.")
