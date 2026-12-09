"""Runtime check for the SQLite features used by the policy index."""

import sqlite3
from contextlib import closing

from claimiq.core.exceptions import FTS5PrerequisiteError

TOKENIZER = "unicode61 remove_diacritics 2"


def require_fts5() -> None:
    try:
        with closing(sqlite3.connect(":memory:")) as database:
            database.execute(
                f"CREATE VIRTUAL TABLE probe USING fts5(body, tokenize='{TOKENIZER}')"
            )
            database.execute("INSERT INTO probe VALUES (?)", ("café policy",))
            hit = database.execute(
                "SELECT bm25(probe) FROM probe WHERE probe MATCH ?", ('"cafe"',)
            ).fetchone()
            layout = database.execute(
                "SELECT type FROM pragma_table_list WHERE name = 'probe'"
            ).fetchone()
            if hit is None or layout != ("virtual",):
                raise FTS5PrerequisiteError()
    except sqlite3.Error as exc:
        raise FTS5PrerequisiteError() from exc
