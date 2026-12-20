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
r"""list logs file lines in batches, not one log record per line (F28).
"""

from oakchet_backup.backup.list_items import (
    FILE_LINES_PER_LOG_RECORD,
    _get_file_line_records,
)


def test_file_lines_are_batched_into_records():
    paths = [f"C:\\test-source\\test-file-{i:05}.txt" for i in range(2500)]

    records = _get_file_line_records(paths)

    assert FILE_LINES_PER_LOG_RECORD == 1000
    assert len(records) == 3
    assert [len(r.split("\n")) for r in records] == [1000, 1000, 500]
    # Joined back, the records are exactly the lines logged one per record before.
    assert "\n".join(records).split("\n") == [f"    {p}" for p in paths]


def test_no_files_no_records():
    assert _get_file_line_records([]) == []
