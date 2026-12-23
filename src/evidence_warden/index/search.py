"""Hybrid search: vector + full-text, merged by reciprocal rank fusion, plus graph expansion."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session, aliased

from evidence_warden.db.models import TSV_CONFIG, Chunk, Edge, File, Repo, Symbol
from evidence_warden.index.chunk import split_identifiers

CANDIDATES = 50
RRF_K = 60
EXPAND_TOP = 5
EXPAND_PER_HIT = 5
_OPERATORS = frozenset({"or", "and", "not"})

QueryEmbedder = Callable[[str], list[float]]


class SearchError(RuntimeError):
    pass


@dataclass(frozen=True)
class Hit:
    rank: int
    chunk_id: int
    path: str
    start_line: int
    end_line: int
    kind: str
    qualname: str | None
    symbol_id: int | None
    score: float
    vector_rank: int | None
    text_rank: int | None


@dataclass(frozen=True)
class Related:
    from_rank: int
    relation: str  # caller or callee
    path: str
    start_line: int
    end_line: int
    qualname: str


@dataclass
class SearchResult:
    repo: str
    commit: str
    hits: list[Hit]
    related: list[Related] = field(default_factory=list)

    def files(self) -> list[str]:
        """Distinct files in ranking order (each file ranked by its best chunk)."""
        return list(dict.fromkeys(hit.path for hit in self.hits))


def rrf(rankings: Sequence[Sequence[int]], k: int = RRF_K) -> list[tuple[int, float]]:
    """Reciprocal rank fusion: score(d) = Σ 1 / (k + rank), ranks starting at 1."""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, 1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


def to_websearch(query: str) -> str | None:
    """`websearch_to_tsquery` input that ORs every word: natural-language questions rarely share
    all their words with the code that answers them."""
    words = [w.lower() for w in split_identifiers(query).split()]
    words = list(dict.fromkeys(w for w in words if w not in _OPERATORS))
    return " or ".join(words) or None


def find_repo(session: Session, spec: str) -> Repo:
    """`owner/name` or a unique `name`; the most recently indexed commit."""
    wanted = spec.strip().removeprefix("https://github.com/").removesuffix(".git").lower()
    rows = session.scalars(select(Repo).order_by(Repo.indexed_at.desc(), Repo.id.desc())).all()
    exact = [r for r in rows if r.name.lower() == wanted]
    if exact:
        return exact[0]
    short = {r.name for r in rows if r.name.lower().split("/")[-1] == wanted}
    if len(short) == 1:
        return next(r for r in rows if r.name in short)
    if len(short) > 1:
        raise SearchError(f"{spec!r} is ambiguous: {', '.join(sorted(short))}")
    raise SearchError(f"{spec!r} is not indexed: run `warden index {spec}` first")


def search(
    engine: Engine,
    repo_spec: str,
    query: str,
    *,
    embed_query: QueryEmbedder,
    embed_model: str,
    k: int = 10,
    expand: bool = False,
) -> SearchResult:
    with Session(engine) as session, session.begin():
        repo = find_repo(session, repo_spec)
        if repo.embed_model != embed_model:
            raise SearchError(
                f"{repo.name} was embedded with {repo.embed_model}, the `embed` alias now serves "
                f"{embed_model}: index it again"
            )
        # Exact ordering with the repository filter applied inside the HNSW scan (pgvector 0.8).
        session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
        session.execute(text(f"SET LOCAL hnsw.ef_search = {max(100, CANDIDATES * 2)}"))

        vector = embed_query(query)
        by_vector = list(
            session.scalars(
                select(Chunk.id)
                .where(Chunk.repo_id == repo.id)
                .order_by(Chunk.embedding.cosine_distance(vector).desc())
                .limit(CANDIDATES)
            )
        )
        by_text: list[int] = []
        websearch = to_websearch(query)
        if websearch:
            tsquery = func.websearch_to_tsquery(TSV_CONFIG, websearch)
            by_text = list(
                session.scalars(
                    select(Chunk.id)
                    .where(Chunk.repo_id == repo.id, Chunk.tsv.op("@@")(tsquery))
                    .order_by(func.ts_rank_cd(Chunk.tsv, tsquery, 1).desc(), Chunk.id)
                    .limit(CANDIDATES)
                )
            )

        fused = rrf([by_vector, by_text])[:k]
        vector_rank = {cid: r for r, cid in enumerate(by_vector, 1)}
        text_rank = {cid: r for r, cid in enumerate(by_text, 1)}
        ids = [cid for cid, _ in fused]
        rows = {
            row.id: row
            for row in session.execute(
                select(
                    Chunk.id,
                    Chunk.start_line,
                    Chunk.end_line,
                    Chunk.kind,
                    Chunk.symbol_id,
                    File.path,
                    Symbol.qualname,
                )
                .join(File, File.id == Chunk.file_id)
                .outerjoin(Symbol, Symbol.id == Chunk.symbol_id)
                .where(Chunk.id.in_(ids))
            )
        }
        hits = [
            Hit(
                rank=rank,
                chunk_id=cid,
                path=rows[cid].path,
                start_line=rows[cid].start_line,
                end_line=rows[cid].end_line,
                kind=rows[cid].kind,
                qualname=rows[cid].qualname,
                symbol_id=rows[cid].symbol_id,
                score=round(score, 5),
                vector_rank=vector_rank.get(cid),
                text_rank=text_rank.get(cid),
            )
            for rank, (cid, score) in enumerate(fused, 1)
        ]
        result = SearchResult(repo.name, repo.commit_sha, hits)
        if expand:
            result.related = _expand(session, hits)
        return result


def _expand(session: Session, hits: Sequence[Hit]) -> list[Related]:
    """Callers and callees of the top hits' symbols, through resolved `calls` edges."""
    other = aliased(Symbol)
    related: list[Related] = []
    seen: set[tuple[int, str, int]] = set()
    for hit in hits[:EXPAND_TOP]:
        if hit.symbol_id is None:
            continue
        for relation, near, far in (
            ("caller", Edge.dst_symbol_id, Edge.src_symbol_id),
            ("callee", Edge.src_symbol_id, Edge.dst_symbol_id),
        ):
            rows = session.execute(
                select(other.id, other.qualname, other.start_line, other.end_line, File.path)
                .join(Edge, far == other.id)
                .join(File, File.id == other.file_id)
                .where(near == hit.symbol_id, Edge.kind == "calls", other.id != hit.symbol_id)
                .distinct()
                .order_by(other.qualname)
                .limit(EXPAND_PER_HIT)
            )
            for row in rows:
                key = (hit.rank, relation, row.id)
                if key not in seen:
                    seen.add(key)
                    related.append(
                        Related(
                            hit.rank, relation, row.path, row.start_line, row.end_line, row.qualname
                        )
                    )
    return related
