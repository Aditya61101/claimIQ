"""Compile bounded literal queries and execute SQL-scoped FTS5 ranking."""

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from time import monotonic
from unicodedata import category, normalize
from uuid import UUID

from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from claimiq.core.exceptions import ErrorCode
from claimiq.core.fts import TOKENIZER
from claimiq.policy_intelligence.retrieval_contracts import LexicalQuery
from claimiq.policy_intelligence.retrieval_types import PROJECTION_VERSIONS, QueryMode
from claimiq.policy_intelligence.source import digest
from claimiq.services.common import DomainError, invalid

MAX_RANKED_HITS = 100
MAX_RESPONSE_BYTES = 16 * 1024
BATCH_RESPONSE_BYTES = 24 * 1024


@dataclass(frozen=True, slots=True)
class CompiledQuery:
    expression: str
    identity: str
    terms: tuple[str, ...]


def compile_query(query: LexicalQuery, *, enriched: bool = False) -> CompiledQuery:
    text = normalize("NFC", query.text)
    if any(category(char) in {"Cc", "Cs"} for char in text):
        raise invalid("Queries must contain valid Unicode without control characters.")
    if max(len(query.text.encode("utf-8")), len(text.encode("utf-8"))) > 512:
        raise DomainError(ErrorCode.POLICY_QUERY_LIMIT, "Query byte limit.")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            f"CREATE VIRTUAL TABLE tokens USING fts5(body, tokenize='{TOKENIZER}')"
        )
        db.execute("CREATE VIRTUAL TABLE terms USING fts5vocab(tokens, instance)")
        db.execute("INSERT INTO tokens VALUES (?)", (text,))
        terms = tuple(
            term
            for (term,) in db.execute("SELECT term FROM terms ORDER BY offset LIMIT 17")
        )
    if not terms:
        raise invalid("A query must contain a searchable token.")
    if len(terms) > 16:
        raise DomainError(ErrorCode.POLICY_QUERY_LIMIT, "Query token limit.")

    def literal(value: str) -> str:
        return '"' + value.replace('"', '""') + '"'

    if query.mode is QueryMode.PHRASE:
        match = literal(" ".join(terms))
    elif query.mode is QueryMode.PREFIX:
        if len(terms) > 2 or any(len(term) < 4 or not term.isalnum() for term in terms):
            raise invalid(
                "PREFIX requires up to two alphanumeric tokens of length four."
            )
        match = " AND ".join(literal(term) + "*" for term in terms)
    else:
        joiner = " OR " if query.mode is QueryMode.ANY_TERMS else " AND "
        match = joiner.join(map(literal, terms))
    columns = "body source_labels host_terms" if enriched else "body source_labels"
    return CompiledQuery(
        expression=f"{{{columns}}} : ({match})",
        identity=digest([query.mode, text]),
        terms=terms,
    )


@contextmanager
def _query_budget(connection: Connection):
    driver = connection.connection.driver_connection
    deadline = monotonic() + 0.5
    remaining = 2_000

    def progress() -> int:
        nonlocal remaining
        remaining -= 1
        return int(remaining <= 0 or monotonic() >= deadline)

    driver.set_progress_handler(progress, 1_000)
    try:
        yield
    finally:
        driver.set_progress_handler(None, 0)


def rank(
    db: Connection,
    generations: tuple[UUID, ...],
    query: CompiledQuery,
    *,
    limit: int,
    offset: int,
) -> list[tuple[int, tuple[str, ...]]]:
    if not generations:
        return []
    scope = ", ".join("(?, ?)" for _ in generations)
    scope_parameters = tuple(
        item
        for order, generation in enumerate(generations)
        for item in (generation.hex, order)
    )
    statement = f"""
        WITH allowed_generations(id, pin_order) AS (VALUES {scope})
        SELECT c.row_key,
          highlight(policy_fts, 0, char(1), char(2)) != policy_fts.body,
          highlight(policy_fts, 1, char(1), char(2)) != policy_fts.source_labels,
          highlight(policy_fts, 2, char(1), char(2)) != policy_fts.host_terms
        FROM policy_fts
        JOIN policy_chunks AS c ON c.row_key = policy_fts.rowid
        JOIN allowed_generations AS a ON a.id = c.generation_id
        JOIN policy_chunk_generations AS g ON g.id = c.generation_id
        JOIN policy_chunk_index_state AS i ON i.generation_id = c.generation_id
        WHERE policy_fts MATCH ? AND g.state = 'FINALIZED'
          AND i.state = 'READY' AND i.projection_version IN (?, ?)
          AND i.generation_digest = g.generation_digest
        ORDER BY bm25(policy_fts, 1.0, 2.0, 0.15), a.pin_order, c.ordinal, c.id
        LIMIT ? OFFSET ?
    """
    try:
        with _query_budget(db):
            rows = db.exec_driver_sql(
                statement,
                (
                    *scope_parameters,
                    query.expression,
                    *PROJECTION_VERSIONS,
                    limit,
                    offset,
                ),
            ).all()
            channel_names = ("body", "source_labels", "host_terms")
            return [
                (
                    key,
                    tuple(
                        name
                        for name, matched in zip(channel_names, flags, strict=True)
                        if matched
                    ),
                )
                for key, *flags in rows
            ]
    except DBAPIError as exc:
        code = getattr(exc.orig, "sqlite_errorcode", 0) & 0xFF
        if code == sqlite3.SQLITE_INTERRUPT:
            raise DomainError(
                ErrorCode.POLICY_QUERY_LIMIT, "SQLite search budget."
            ) from exc
        if code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
            raise DomainError(
                ErrorCode.POLICY_INDEX_UNAVAILABLE, "FTS read failed."
            ) from exc
        raise
