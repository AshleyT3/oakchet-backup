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
r"""Backup core constants.
"""

from .constants import *

BACKUP_INFO_STORAGE_PREFIX = f"zz-backup-info"
# A history slice stored after each backup: the history of that one backup
# (see history_slices.py).
BACKUP_INFO_SLICE_STORAGE_PREFIX = f"zx-backup-info"

BACKUP_INFO_EXTENSION = f".{ATBU_ACRONYM}inf"
BACKUP_INFO_TEMP_EXTENSION = f".{ATBU_ACRONYM}inf.tmp"

BACKUP_INFO_MAJOR_VERSION = 0
BACKUP_INFO_MINOR_VERSION = 6
BACKUP_INFO_MAJOR_VERSION_STRING = (
    f"{BACKUP_INFO_MAJOR_VERSION}.{BACKUP_INFO_MINOR_VERSION:02}"
)
BACKUP_DATABASE_DEFAULT_NAME = f"{ATBU_ACRONUM_U} Backup Information"
BACKUP_INFO_BACKUPS_SECTION_NAME = "backups"
BACKUP_INFO_TIME_STAMP_FORMAT = "%Y%m%d-%H%M%S"
# Local copies of the history made before each save (see history_copies.py).
HISTORY_COPIES_TO_KEEP_DEFAULT = 10

BACKUP_OPERATION_NAME_BACKUP = "Backup"
BACKUP_OPERATION_NAME_RESTORE = "Restore"
BACKUP_OPERATION_NAME_VERIFY = "Verify"

# How much of each selected file to get. The same rows are selected at every
# level; only what is built from each row differs.
#   FULL: complete file information, including which backup holds the data of
#         an unchanged file (restore, verify, list --check-data).
#   NAMES: path, and whether the file was backed up or unchanged (list).
SELECTION_DETAIL_FULL = "full"
SELECTION_DETAIL_NAMES = "names"

BACKUP_PIPE_CMD_COMPRESSION_VIA_PIPE_ABORT = "CompViaPipe=False"
BACKUP_PIPE_CMD_COMPRESSION_VIA_PIPE_BEGIN = "CompViaPipe=True"

BACKUP_PIPELINE_STAGE_HASHING = 0
BACKUP_PIPELINE_STAGE_DECISIONS = 1
BACKUP_PIPELINE_STAGE_COMPRESSION = 2
BACKUP_PIPELINE_STAGE_BACKUP = 3
