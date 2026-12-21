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
r"""Local copies of a backup history file, made before it is changed.

Before each save, the history file is copied to
<history file name>.<YYYYMMDD-HHMMSS>, the UTC time the history was last
saved (the history file's modified time). Names sort in time order. Only the
newest copies are kept (see set_history_copies_to_keep).

Before a schema upgrade, the history file is copied to
<history file name>.pre-upgrade-<old schema version>. Such copies are never
pruned.

Earlier versions named copies <history file name>.NNN, using the first unused
number. Those are renamed once to the time-named form, by their modified time,
which for a copy is when the copied history was saved.
"""

from datetime import datetime, timezone
import logging
from pathlib import Path
import re
from shutil import copy2
from typing import Union

from .backup_constants import (
    BACKUP_INFO_TIME_STAMP_FORMAT,
    HISTORY_COPIES_TO_KEEP_DEFAULT,
)

_NUMBERED_COPY_SUFFIX_RE = re.compile(r"\.(\d{3,})")
_TIMED_COPY_SUFFIX_RE = re.compile(r"\.(\d{8}-\d{6})(?:-(\d+))?")

_history_copies_to_keep = HISTORY_COPIES_TO_KEEP_DEFAULT


def set_history_copies_to_keep(copies_to_keep: int):
    global _history_copies_to_keep
    if copies_to_keep < 0:
        raise ValueError(f"The number of history copies to keep is invalid: {copies_to_keep}")
    _history_copies_to_keep = copies_to_keep


def get_history_copies_to_keep() -> int:
    return _history_copies_to_keep


def _get_saved_time_stamp(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime(
        BACKUP_INFO_TIME_STAMP_FORMAT
    )


def _get_unused_copy_path(history_path: Path, suffix: str) -> Path:
    candidate = history_path.with_name(f"{history_path.name}.{suffix}")
    n = 1
    while candidate.exists():
        candidate = history_path.with_name(f"{history_path.name}.{suffix}-{n}")
        n += 1
    return candidate


def _get_copies(history_path: Path, suffix_re: re.Pattern) -> list[tuple[Path, re.Match]]:
    result = []
    prefix = history_path.name
    for p in history_path.parent.iterdir():
        if not p.name.startswith(prefix) or not p.is_file():
            continue
        m = suffix_re.fullmatch(p.name[len(prefix) :])
        if m:
            result.append((p, m))
    return result


def _rename_numbered_copies(history_path: Path):
    numbered = _get_copies(history_path, _NUMBERED_COPY_SUFFIX_RE)
    # In number order, so copies saved in the same second keep their order.
    numbered.sort(key=lambda pm: int(pm[1].group(1)))
    for p, _ in numbered:
        new_path = _get_unused_copy_path(history_path, _get_saved_time_stamp(p))
        p.rename(new_path)
        logging.info(
            f"Renamed history copy '{p.name}' to '{new_path.name}'.",
            extra={"verbosity": 1},
        )


def get_timed_copies(history_path: Union[str, Path]) -> list[Path]:
    """The time-named copies of history_path, oldest first."""
    history_path = Path(history_path)
    timed = _get_copies(history_path, _TIMED_COPY_SUFFIX_RE)
    timed.sort(key=lambda pm: (pm[1].group(1), int(pm[1].group(2) or 0)))
    return [p for p, _ in timed]


def create_history_copy(history_path: Union[str, Path]) -> Union[Path, None]:
    """Copy history_path before it is changed, then delete all but the newest
    get_history_copies_to_keep() copies. Returns the new copy's path, or None
    if history_path does not exist yet or no copies are kept.
    """
    history_path = Path(history_path)
    if not history_path.exists():
        return None
    _rename_numbered_copies(history_path)
    copy_path = None
    copies_to_keep = get_history_copies_to_keep()
    if copies_to_keep > 0:
        copy_path = _get_unused_copy_path(history_path, _get_saved_time_stamp(history_path))
        copy2(src=history_path, dst=copy_path)
    timed_copies = get_timed_copies(history_path)
    for p in timed_copies[: max(0, len(timed_copies) - copies_to_keep)]:
        p.unlink()
        logging.info(f"Deleted old history copy '{p.name}'.", extra={"verbosity": 1})
    return copy_path


def create_pre_upgrade_copy(history_path: Union[str, Path], schema_version: str) -> Path:
    """Copy history_path before its schema is upgraded from schema_version.
    These copies are never pruned.
    """
    history_path = Path(history_path)
    copy_path = _get_unused_copy_path(history_path, f"pre-upgrade-{schema_version}")
    copy2(src=history_path, dst=copy_path)
    return copy_path
