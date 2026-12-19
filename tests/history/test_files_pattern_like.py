# Copyright 2026 Ashley R. Thomas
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
r"""files: pattern matching where paths are case-insensitive (Windows), where
the pattern becomes an SQL LIKE pattern.
"""

import sqlite3

import pytest

from oakchet_backup.backup import db_api

TEST_PATHS = [
    r"dir\my_file.txt",
    r"dir\myXfile.txt",
    r"dir\50%off.txt",
    r"dir\50Xoff.txt",
    r"dir\MY_FILE.TXT",
]


def _matching_paths(fn_pat: str) -> set[str]:
    where_expr, expr_pattern = db_api._fn_pat_to_sql_where_expr("path", 0, fn_pat)
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE t (path TEXT)")
        db.executemany("INSERT INTO t VALUES (?)", [(p,) for p in TEST_PATHS])
        rows = db.execute(
            f"SELECT path FROM t WHERE {where_expr}", (expr_pattern,)
        ).fetchall()
    return {r[0] for r in rows}


@pytest.fixture(autouse=True)
def case_insensitive_paths(monkeypatch):
    monkeypatch.setattr(db_api, "is_platform_path_case_sensitive", lambda: False)


@pytest.mark.parametrize(
    "fn_pat,expected",
    [
        # A literal '_' or '%' matches only itself (B40).
        (r"*my_file*", {r"dir\MY_FILE.TXT", r"dir\my_file.txt"}),
        (r"*50%off*", {r"dir\50%off.txt"}),
        # '*' and '?' are still wildcards.
        (r"*my?file*", {r"dir\MY_FILE.TXT", r"dir\my_file.txt", r"dir\myXfile.txt"}),
        (r"dir\*off.txt", {r"dir\50%off.txt", r"dir\50Xoff.txt"}),
    ],
)
def test_like_pattern_literal_underscore_and_percent(fn_pat, expected):
    assert _matching_paths(fn_pat) == expected
