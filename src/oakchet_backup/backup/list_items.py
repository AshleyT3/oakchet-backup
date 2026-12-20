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
r"""List various ATBU items: storage definitions, specific backups, files within.
"""
import logging
from tabulate import tabulate

from atbu.common.exception import InvalidStateError, LockError, exc_to_string
from .constants import CONFIG_SECTION_STORAGE_DEFINITION_SPECIFIER_PREFIX
from .backup_constants import SELECTION_DETAIL_FULL, SELECTION_DETAIL_NAMES
from .backup_selections import (
    SpecificBackupSelection,
    get_storage_defintions_from_sbs_list_list,
    user_specifiers_to_selections,
)
from .backup_core import StorageDefinition


NO_HOST_NAME_SHOWN = "-"

# File lines per log record. Each log record goes through the logging queue,
# so one record per line is slow for a large list (F28).
FILE_LINES_PER_LOG_RECORD = 1000


def _get_file_line_records(paths: list[str]) -> list[str]:
    """The file lines, joined into one string per log record."""
    return [
        "\n".join(f"    {path}" for path in paths[i : i + FILE_LINES_PER_LOG_RECORD])
        for i in range(0, len(paths), FILE_LINES_PER_LOG_RECORD)
    ]


def _get_backup_line_columns(
    sbs: SpecificBackupSelection, show_sources: int
) -> list[str]:
    """The backup name, then (unless show_sources is 0) the machine name and up
    to show_sources of the backup's sources (F29, F30).
    """
    columns = [sbs.specific_backup_name]
    if show_sources == 0:
        return columns
    sbi = sbs.specific_backup_info
    columns.append(sbi.host_name if sbi.host_name else NO_HOST_NAME_SHOWN)
    source_paths = sbi.get_display_source_paths()
    shown = [f"'{source_path}'" for source_path in source_paths[:show_sources]]
    not_shown_count = len(source_paths) - len(shown)
    if not_shown_count > 0:
        shown.append(f"(+{not_shown_count} more)")
    columns.append(" ".join(shown))
    return columns


def _get_backup_lines(
    sbs_list: list[SpecificBackupSelection], show_sources: int
) -> list[str]:
    """One line per backup, its columns lined up."""
    rows = [_get_backup_line_columns(sbs, show_sources) for sbs in sbs_list]
    if not rows:
        return []
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    lines = []
    for row in rows:
        padded = [column.ljust(width) for column, width in zip(row, widths)]
        lines.append("  ".join(padded + row[len(widths):]).rstrip())
    return lines


def handle_list(args):
    logging.debug(f"handle_list")

    specifiers: list[str] = args.specifiers
    if not specifiers:
        specifiers = [f"{CONFIG_SECTION_STORAGE_DEFINITION_SPECIFIER_PREFIX}:*"]

    sbs_list_list: list[list[SpecificBackupSelection]] = None
    try:
        sbs_list_list = user_specifiers_to_selections(
            specifiers=specifiers,
            no_selections_ok=True,
            detail=(
                SELECTION_DETAIL_FULL if args.check_data else SELECTION_DETAIL_NAMES
            ),
        )

        headers = [
            "Storage Definition",
            "Provider",
            "Container",
            "Interface",
            "Encrypted",
            "Persisted IV",
        ]
        records = []
        storage_def_list: list[
            StorageDefinition
        ] = get_storage_defintions_from_sbs_list_list(sbs_list_list=sbs_list_list)
        for storage_def in storage_def_list:
            storage_def_name = storage_def.storage_def_name
            records.append(
                [
                    storage_def_name,
                    storage_def.driver_factory.provider_name,
                    storage_def.container_name,
                    storage_def.driver_factory.interface_type,
                    storage_def.is_encryption_used,
                    storage_def.storage_persisted_encryption_IV,
                ]
            )
        logging.info(
            "\n" + tabulate(tabular_data=records, headers=headers, tablefmt="simple")
        )

        for sbs_list in sbs_list_list:  # pylint: disable=not-an-iterable
            storage_def_name = None
            sbs_list = [sbi for sbi in sbs_list if sbi.specific_backup_info is not None]
            backup_lines = _get_backup_lines(
                sbs_list=sbs_list, show_sources=args.show_sources
            )
            for sbi, backup_line in zip(sbs_list, backup_lines):
                if not storage_def_name:
                    storage_def_name = sbi.storage_def_name
                    logging.info(
                        f"Specific backups from storage definition '{storage_def_name}'"
                    )
                elif storage_def_name != sbi.storage_def_name:
                    raise InvalidStateError(
                        f"Expected entire list to belong to the same storage def "
                        f"'{storage_def_name}'"
                    )
                logging.info(f"  {backup_line}")
                list_fi_sorted = sorted(sbi.selected_fi.values(), key=lambda fi: fi.path)
                for record in _get_file_line_records([fi.path for fi in list_fi_sorted]):
                    logging.info(record)
    except LockError as ex:
        logging.debug(exc_to_string(ex=ex))
        logging.error(
            f"The backup '{ex.cause}' is already in use. "
            f"Please try again after the current operation is complete. "
            f"Use --loglevel DEBUG for more information."
        )
    finally:
        if sbs_list_list is not None:
            for sbs_list in sbs_list_list:
                for sbs in sbs_list:
                    sbs.sel_info.storage_def_process_lock.release()
