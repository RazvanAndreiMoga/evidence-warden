"""`warden index`: fetch → select → redact → parse → graph → chunk → embed → store."""

import time
import tomllib
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from sqlalchemy import Engine

from evidence_warden.db.session import require_schema
from evidence_warden.guard.injection import flag_lines
from evidence_warden.index import chunk as chunking
from evidence_warden.index.clone import RepoId, fetch, git_dir_for, parse_repo
from evidence_warden.index.embed import CachedEmbedder, EmbedStats
from evidence_warden.index.files import decode, list_tree, read_blobs, select, split_lines
from evidence_warden.index.graph import build_graph
from evidence_warden.index.parse import ParsedFile, parse_python
from evidence_warden.index.redact import redactor
from evidence_warden.index.store import IndexedFile, write_index

DEMO_REPOS = Path("evals/repos.toml")


@dataclass(frozen=True)
class RepoConfig:
    name: str
    ref: str | None = None
    commit: str | None = None
    exclude: tuple[str, ...] = ()


def load_repo_configs(path: Path = DEMO_REPOS) -> dict[str, RepoConfig]:
    if not path.exists():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return {
        entry["name"].lower(): RepoConfig(
            entry["name"], entry.get("ref"), entry.get("commit"), tuple(entry.get("exclude", ()))
        )
        for entry in data.get("repo", [])
    }


@dataclass
class IndexSummary:
    repo: str
    commit: str
    files: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    parse_errors: int = 0
    symbols: int = 0
    edges: int = 0
    calls: int = 0
    calls_resolved: int = 0
    chunks: int = 0
    redactions: int = 0
    flagged: list[str] = field(default_factory=list)
    """`path:line (kind)` of the lines that speak to an AI model (m6, scope 3)."""
    embed: EmbedStats = field(default_factory=EmbedStats)
    seconds: float = 0.0

    def as_stats(self) -> dict[str, Any]:
        return asdict(self)


def index_repository(
    spec: str,
    *,
    engine: Engine,
    embedder: CachedEmbedder,
    commit: str | None = None,
    extra_excludes: Sequence[str] = (),
    cache_dir: Path = Path(".cache"),
    configs: dict[str, RepoConfig] | None = None,
    remote: str | None = None,
) -> IndexSummary:
    """Index `spec` (owner/name or a GitHub URL) and replace any index of the same commit.

    `remote` overrides where git fetches from (tests use a local file:// repository).
    """
    started = time.monotonic()
    repo: RepoId = parse_repo(spec)
    require_schema(engine)
    config = (configs if configs is not None else load_repo_configs()).get(repo.full_name.lower())
    ref = commit or (config.commit if config else None)
    excludes = [*(config.exclude if config else ()), *extra_excludes]

    git_dir = git_dir_for(repo, cache_dir)
    sha = fetch(remote or f"{repo.url}.git", ref, git_dir)
    summary = IndexSummary(repo.full_name, sha, embed=embedder.stats)

    selection = select(list_tree(git_dir, sha), excludes)
    blobs = read_blobs(git_dir, [entry.sha for entry in selection.kept])
    indexed: list[IndexedFile] = []
    parsed_files: list[ParsedFile] = []
    with redactor() as secrets:
        for entry in selection.kept:
            raw_text = decode(blobs[entry.sha])
            if raw_text is None:
                selection.skip("binary_or_not_utf8", entry.path)
                continue
            content, redactions = secrets.redact(raw_text, entry.path)
            language = "python" if entry.path.endswith((".py", ".pyi")) else "text"
            parsed = parse_python(entry.path, content) if language == "python" else None
            indexed.append(
                IndexedFile(
                    path=entry.path,
                    sha=entry.sha,
                    language=language,
                    content=content,
                    loc=len(split_lines(content)),
                    redactions=len(redactions),
                    parsed=parsed,
                    chunks=[],
                )
            )
            if parsed is not None:
                parsed_files.append(parsed)

    # Graph edges refer to (file index, symbol index) over the Python files only; remap them to
    # positions in `indexed`, which also holds text files.
    python_positions = [i for i, f in enumerate(indexed) if f.parsed is not None]
    edges = [
        replace(
            e,
            src=(python_positions[e.src[0]], e.src[1]),
            dst=(python_positions[e.dst[0]], e.dst[1]) if e.dst is not None else None,
        )
        for e in build_graph(parsed_files)
    ]

    inputs: list[str] = []
    for f in indexed:
        f.chunks = (
            chunking.chunk_python(f.path, f.content, f.parsed)
            if f.parsed is not None
            else chunking.chunk_text(f.content)
        )
        for c in f.chunks:
            qualname = (
                f.parsed.symbols[c.symbol].qualname if f.parsed and c.symbol is not None else None
            )
            inputs.append(chunking.embed_input(f.path, c, qualname))
    vectors = embedder.embed(inputs, "document")

    calls = [e for e in edges if e.kind == "calls"]
    summary.files = len(indexed)
    summary.skipped = {reason: len(paths) for reason, paths in sorted(selection.skipped.items())}
    summary.parse_errors = sum(1 for f in indexed if f.parsed and f.parsed.has_error)
    summary.symbols = sum(len(f.parsed.symbols) for f in indexed if f.parsed)
    summary.edges = len(edges)
    summary.calls = len(calls)
    summary.calls_resolved = sum(1 for e in calls if e.dst is not None)
    summary.chunks = len(inputs)
    summary.redactions = sum(f.redactions for f in indexed)
    summary.flagged = [
        f"{f.path}:{number} ({kind})"
        for f in indexed
        for number, kind in sorted(flag_lines(split_lines(f.content)).items())
    ]
    summary.seconds = round(time.monotonic() - started, 1)

    write_index(
        engine,
        url=repo.url,
        name=repo.full_name,
        ref=commit or (config.ref if config else None),
        commit=sha,
        embed_model=embedder.model,
        files=indexed,
        edges=edges,
        vectors=vectors,
        stats=summary.as_stats(),
    )
    summary.seconds = round(time.monotonic() - started, 1)
    return summary
