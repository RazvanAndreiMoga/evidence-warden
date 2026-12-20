"""Write an index to Postgres in one transaction, and the database-backed embedding cache."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine, delete, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from evidence_warden.db.models import Chunk, Edge, EmbeddingCache, File, Repo, Symbol
from evidence_warden.index.chunk import ChunkDraft, search_text
from evidence_warden.index.graph import GraphEdge
from evidence_warden.index.parse import ParsedFile
from evidence_warden.llm import InputType

_KEY_BATCH = 1000


class DbEmbeddingStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def get_many(self, keys: Sequence[str]) -> Mapping[str, list[float]]:
        found: dict[str, list[float]] = {}
        with Session(self.engine) as session:
            for i in range(0, len(keys), _KEY_BATCH):
                rows = session.execute(
                    select(EmbeddingCache.key, EmbeddingCache.embedding).where(
                        EmbeddingCache.key.in_(keys[i : i + _KEY_BATCH])
                    )
                )
                found.update({key: list(vector) for key, vector in rows})
        return found

    def put_many(self, rows: Sequence[tuple[str, str, InputType, list[float]]]) -> None:
        if not rows:
            return
        values = [{"key": k, "model": m, "input_type": t, "embedding": v} for k, m, t, v in rows]
        with Session(self.engine) as session, session.begin():
            session.execute(pg_insert(EmbeddingCache).on_conflict_do_nothing(), values)


@dataclass
class IndexedFile:
    path: str
    sha: str
    language: str  # python or text
    content: str  # after redaction
    loc: int
    redactions: int
    parsed: ParsedFile | None
    chunks: list[ChunkDraft]


# One fixed statement per table, so no SQL is built from strings.
_NEXT_IDS = {
    table: text(
        f"SELECT nextval(pg_get_serial_sequence('{table}', 'id')) "  # noqa: S608
        "FROM generate_series(1, :n)"
    )
    for table in ("files", "symbols")
}


def _allocate_ids(session: Session, table: str, count: int) -> list[int]:
    if count == 0:
        return []
    return [row[0] for row in session.execute(_NEXT_IDS[table], {"n": count})]


def write_index(
    engine: Engine,
    *,
    url: str,
    name: str,
    ref: str | None,
    commit: str,
    embed_model: str,
    files: Sequence[IndexedFile],
    edges: Sequence[GraphEdge],
    vectors: Sequence[list[float]],
    stats: dict[str, Any],
) -> int:
    """Replace the index of `url` at `commit`. `vectors` follow the files' chunks in order."""
    chunk_count = sum(len(f.chunks) for f in files)
    if len(vectors) != chunk_count:
        raise ValueError(f"{len(vectors)} vectors for {chunk_count} chunks")
    with Session(engine) as session, session.begin():
        session.execute(delete(Repo).where(Repo.url == url, Repo.commit_sha == commit))
        repo = Repo(
            url=url, name=name, ref=ref, commit_sha=commit, embed_model=embed_model, stats=stats
        )
        session.add(repo)
        session.flush()

        file_ids = _allocate_ids(session, "files", len(files))
        symbol_count = sum(len(f.parsed.symbols) if f.parsed else 0 for f in files)
        symbol_ids = iter(_allocate_ids(session, "symbols", symbol_count))
        # symbol id per (file index, symbol index), as graph edges refer to them
        sid: dict[tuple[int, int], int] = {}
        for f, indexed in enumerate(files):
            for s in range(len(indexed.parsed.symbols) if indexed.parsed else 0):
                sid[(f, s)] = next(symbol_ids)

        session.execute(
            insert(File),
            [
                {
                    "id": file_ids[f],
                    "repo_id": repo.id,
                    "path": x.path,
                    "sha": x.sha,
                    "language": x.language,
                    "loc": x.loc,
                    "content": x.content,
                    "redactions": x.redactions,
                    "parse_error": bool(x.parsed and x.parsed.has_error),
                }
                for f, x in enumerate(files)
            ],
        )
        symbol_rows = [
            {
                "id": sid[(f, s)],
                "repo_id": repo.id,
                "file_id": file_ids[f],
                "parent_id": sid[(f, symbol.parent)] if symbol.parent is not None else None,
                "kind": symbol.kind,
                "name": symbol.name,
                "qualname": symbol.qualname,
                "start_line": symbol.start_line,
                "end_line": symbol.end_line,
                "signature": symbol.signature,
                "docstring": symbol.docstring,
            }
            for f, x in enumerate(files)
            if x.parsed
            for s, symbol in enumerate(x.parsed.symbols)
        ]
        if symbol_rows:
            session.execute(insert(Symbol), symbol_rows)
        edge_rows = [
            {
                "repo_id": repo.id,
                "src_symbol_id": sid[e.src],
                "dst_symbol_id": sid[e.dst] if e.dst is not None else None,
                "dst_name": e.name,
                "kind": e.kind,
                "line": e.line,
                "resolution": e.resolution,
            }
            for e in edges
        ]
        if edge_rows:
            session.execute(insert(Edge), edge_rows)

        vector_iter = iter(vectors)
        chunk_rows = []
        for f, x in enumerate(files):
            for chunk in x.chunks:
                symbol = (
                    x.parsed.symbols[chunk.symbol]
                    if x.parsed and chunk.symbol is not None
                    else None
                )
                chunk_rows.append(
                    {
                        "repo_id": repo.id,
                        "file_id": file_ids[f],
                        "symbol_id": sid[(f, chunk.symbol)]
                        if symbol is not None and chunk.symbol is not None
                        else None,
                        "kind": chunk.kind,
                        "start_line": chunk.start_line,
                        "end_line": chunk.end_line,
                        "text": chunk.text,
                        "search_text": search_text(
                            x.path, symbol.qualname if symbol else None, chunk.text
                        ),
                        "embedding": next(vector_iter),
                    }
                )
        if chunk_rows:
            session.execute(insert(Chunk), chunk_rows)
        return repo.id
