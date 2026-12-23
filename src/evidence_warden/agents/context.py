"""Context packs (spec: docs/specs/m2-write.md, scope 2): what the writer sees for one page.

Every excerpt is real file lines with their real line numbers, so anything the writer sees can be
cited; `⋮` marks lines left out. Gathering is deterministic apart from the optional hybrid search,
which is injected (`SearchFn`) so tests can replace it.
"""

from collections import Counter, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from evidence_warden.agents.schemas import PlannedPage
from evidence_warden.db.models import Edge, File, Symbol
from evidence_warden.guard.injection import flag_lines
from evidence_warden.index.files import split_lines
from evidence_warden.index.graph import build_graph
from evidence_warden.index.parse import ParsedFile, parse_python
from evidence_warden.index.search import find_repo

BUDGET_CHARS = 80_000
"""About 24K tokens of excerpts per page."""
GAP = "⋮"
MAX_LINE_CHARS = 400
LINE_CUT = " [line cut]"
TEXT_HEAD_LINES = 60
README_LINES = 150
PROJECT_FILE_LINES = 120
WHOLE_FILE_LINES = 300
SYMBOL_BODY_LINES = 150
LONG_HEADER_LINES = 6
DOCSTRING_LINES = 3
MODULE_DOCSTRING_LINES = 12
MAX_STATEMENT_LINES = 40
FLOW_HOPS = 2
SEARCH_HITS = 30
MODULE_SEARCH_HITS = 60
MAIN_MODULES = 12
BASE_CLASSES = 5
CI_FILE_LINES = 200

Range = tuple[int, int]
"""1-based, inclusive line range."""


@dataclass(frozen=True)
class SymbolInfo:
    id: int
    path: str
    kind: str
    name: str
    qualname: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class EdgeInfo:
    src: int
    dst: int | None
    kind: str
    line: int | None
    dst_name: str | None = None
    """The target as written in the code."""
    resolution: str | None = None
    """exact, name (unique-name fallback), or None when unresolved (M1)."""


@dataclass(frozen=True)
class SearchHit:
    path: str
    start_line: int
    end_line: int
    kind: str
    """The chunk kind; a `header` hit stands for its whole file."""


SearchFn = Callable[[str, int], Sequence[SearchHit]]


def is_test_path(path: str) -> bool:
    pure = PurePosixPath(path)
    return (
        any(part in {"tests", "test"} for part in pure.parts[:-1])
        or pure.name.startswith("test_")
        or pure.name.endswith("_test.py")
        or pure.name == "conftest.py"
    )


def is_python(path: str) -> bool:
    return path.endswith((".py", ".pyi"))


@dataclass
class RepoView:
    """The indexed repository as the agents need it: file lines, symbols and graph edges."""

    name: str
    url: str
    commit: str
    files: dict[str, list[str]]
    symbols: dict[int, SymbolInfo] = field(default_factory=dict)
    edges: list[EdgeInfo] = field(default_factory=list)
    repo_id: int | None = None
    _parsed: dict[str, ParsedFile] = field(default_factory=dict, repr=False)
    _by_path: dict[str, list[SymbolInfo]] = field(default_factory=dict, repr=False)
    _flagged: dict[str, frozenset[int]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        # Built once, here: page writers read it from several threads.
        for symbol in self.symbols.values():
            self._by_path.setdefault(symbol.path, []).append(symbol)

    def enclosing_names(self, path: str, start: int, end: int) -> set[str]:
        """Names of the module, classes and functions whose lines contain `start`-`end`."""
        return {
            s.name
            for s in self._by_path.get(path, [])
            if s.start_line <= start and end <= s.end_line
        }

    def flagged(self, path: str) -> frozenset[int]:
        """The file's lines that speak to an AI model: never evidence (m6, scope 3)."""
        if path not in self._flagged:
            self._flagged[path] = frozenset(flag_lines(self.files.get(path, [])))
        return self._flagged[path]

    def parsed(self, path: str) -> ParsedFile | None:
        """The file parsed again with tree-sitter (milliseconds), for exact header lines."""
        if not is_python(path) or path not in self.files:
            return None
        if path not in self._parsed:
            self._parsed[path] = parse_python(path, "\n".join(self.files[path]))
        return self._parsed[path]

    def by_qualname(self) -> dict[str, SymbolInfo]:
        return {s.qualname: s for s in sorted(self.symbols.values(), key=lambda s: -s.id)}

    def source_paths(self) -> list[str]:
        """Python files that are not tests, in path order."""
        return sorted(p for p in self.files if is_python(p) and not is_test_path(p))

    def calls_from(self, symbol_id: int) -> list[int]:
        return list(
            dict.fromkeys(
                e.dst
                for e in self.edges
                if e.kind == "calls" and e.src == symbol_id and e.dst is not None
            )
        )

    @classmethod
    def from_texts(cls, name: str, url: str, commit: str, texts: dict[str, str]) -> "RepoView":
        """Build a view without a database, the way `warden index` would (for tests)."""
        files = {path: split_lines(text) for path, text in texts.items()}
        parsed = [parse_python(p, t) for p, t in sorted(texts.items()) if is_python(p)]
        ids: dict[tuple[int, int], int] = {}
        symbols: dict[int, SymbolInfo] = {}
        for f, pf in enumerate(parsed):
            for s, sym in enumerate(pf.symbols):
                ids[(f, s)] = len(ids) + 1
                symbols[ids[(f, s)]] = SymbolInfo(
                    ids[(f, s)],
                    pf.path,
                    sym.kind,
                    sym.name,
                    sym.qualname,
                    sym.start_line,
                    sym.end_line,
                )
        edges = [
            EdgeInfo(
                ids[e.src],
                ids[e.dst] if e.dst is not None else None,
                e.kind,
                e.line,
                e.name,
                e.resolution,
            )
            for e in build_graph(parsed)
            if e.kind in {"calls", "inherits"}
        ]
        return cls(name, url, commit, files, symbols, edges)


def load_repo_view(engine: Engine, spec: str) -> RepoView:
    """The most recently indexed commit of `spec` (raises SearchError when it is not indexed)."""
    with Session(engine) as session:
        repo = find_repo(session, spec)
        files = {
            row.path: split_lines(row.content)
            for row in session.execute(
                select(File.path, File.content).where(File.repo_id == repo.id)
            )
        }
        symbols = {
            row.id: SymbolInfo(
                row.id, row.path, row.kind, row.name, row.qualname, row.start_line, row.end_line
            )
            for row in session.execute(
                select(
                    Symbol.id,
                    File.path,
                    Symbol.kind,
                    Symbol.name,
                    Symbol.qualname,
                    Symbol.start_line,
                    Symbol.end_line,
                )
                .join(File, File.id == Symbol.file_id)
                .where(Symbol.repo_id == repo.id)
            )
        }
        edges = [
            EdgeInfo(
                row.src_symbol_id,
                row.dst_symbol_id,
                row.kind,
                row.line,
                row.dst_name,
                row.resolution,
            )
            for row in session.execute(
                select(
                    Edge.src_symbol_id,
                    Edge.dst_symbol_id,
                    Edge.kind,
                    Edge.line,
                    Edge.dst_name,
                    Edge.resolution,
                ).where(Edge.repo_id == repo.id, Edge.kind.in_(("calls", "inherits")))
            )
        ]
        return RepoView(repo.name, repo.url, repo.commit_sha, files, symbols, edges, repo.id)


# -- excerpts ------------------------------------------------------------------------------------


def merge_ranges(ranges: Iterable[Range]) -> list[Range]:
    """Sorted, with overlapping and touching ranges joined."""
    merged: list[Range] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def clip(ranges: Iterable[Range], line_count: int) -> list[Range]:
    return [
        (max(1, s), min(line_count, e)) for s, e in ranges if s <= e and s <= line_count and e >= 1
    ]


def render_excerpt(path: str, lines: Sequence[str], ranges: Iterable[Range]) -> str:
    """`### path`, then each selected line as `number| text`, with `⋮` for left-out lines."""
    width = len(str(len(lines)))
    out = [f"### {path} ({len(lines)} lines)"]
    cursor = 1
    for start, end in merge_ranges(clip(ranges, len(lines))):
        if start > cursor:
            out.append(GAP)
        for number in range(start, end + 1):
            text = lines[number - 1]
            if len(text) > MAX_LINE_CHARS:
                text = text[:MAX_LINE_CHARS] + LINE_CUT
            out.append(f"{number:>{width}}| {text}".rstrip())
        cursor = end + 1
    if cursor <= len(lines):
        out.append(GAP)
    return "\n".join(out)


@dataclass
class Pack:
    """Excerpts for one page, kept within a character budget."""

    view: RepoView
    budget: int = BUDGET_CHARS
    _ranges: dict[str, list[Range]] = field(default_factory=dict)
    _sizes: dict[str, int] = field(default_factory=dict)

    @property
    def size(self) -> int:
        return sum(self._sizes.values())

    def paths(self) -> list[str]:
        return list(self._ranges)

    def ranges(self, path: str) -> list[Range]:
        return merge_ranges(self._ranges.get(path, []))

    def text(self) -> str:
        return "\n\n".join(self._render(path, self._ranges[path]) for path in self._ranges)

    def _render(self, path: str, ranges: Sequence[Range]) -> str:
        return render_excerpt(path, self.view.files[path], ranges)

    def _cost(self, path: str, ranges: Sequence[Range]) -> int:
        return len(self._render(path, ranges)) + 2  # the blank line between excerpts

    def add(self, path: str, ranges: Iterable[Range], *, partial: bool = True) -> bool:
        """Add `ranges` of `path`. If they do not all fit and `partial` is set, add the leading
        ranges that fit. Returns True when everything was added."""
        lines = self.view.files.get(path)
        if lines is None:
            return False
        wanted = clip(ranges, len(lines))
        if not wanted:
            return False
        current = self._ranges.get(path, [])
        if self._fits(path, current + wanted):
            self._commit(path, current + wanted)
            return True
        if partial:
            for one in wanted:
                if not self._fits(path, [*current, one]):
                    break
                current = [*current, one]
            if current:
                self._commit(path, current)
        return False

    def add_whole(self, path: str) -> bool:
        lines = self.view.files.get(path)
        return bool(lines) and self.add(path, [(1, len(lines or []))], partial=False)

    def _fits(self, path: str, ranges: Sequence[Range]) -> bool:
        return self.size - self._sizes.get(path, 0) + self._cost(path, ranges) <= self.budget

    def _commit(self, path: str, ranges: Sequence[Range]) -> None:
        self._ranges[path] = merge_ranges(ranges)
        self._sizes[path] = self._cost(path, self._ranges[path])


# -- outlines ------------------------------------------------------------------------------------


def statement_range(lines: Sequence[str], line: int) -> Range:
    """From `line` to the end of the statement that starts there (balanced brackets, `\\`)."""
    depth, end = 0, line
    for number in range(line, min(len(lines), line + MAX_STATEMENT_LINES - 1) + 1):
        code = lines[number - 1].split("#", 1)[0]
        depth += sum(code.count(c) for c in "([{") - sum(code.count(c) for c in ")]}")
        end = number
        if depth <= 0 and not code.rstrip().endswith("\\"):
            break
    return line, end


def module_docstring_range(lines: Sequence[str]) -> Range | None:
    for number, text in enumerate(lines, 1):
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            continue
        body = stripped.lstrip("rRuUbBfF")
        quote = body[:3] if body[:3] in {'"""', "'''"} else None
        if quote is None:
            return (number, number) if body[:1] in {'"', "'"} else None
        if body.count(quote) >= 2:
            return number, number
        for end in range(number + 1, len(lines) + 1):
            if quote in lines[end - 1]:
                return number, min(end, number + MODULE_DOCSTRING_LINES - 1)
        return number, min(len(lines), number + MODULE_DOCSTRING_LINES - 1)
    return None


def outline_ranges(view: RepoView, path: str, within: Range | None = None) -> list[Range]:
    """The file's skeleton: module docstring, module-level imports, and for every class and
    function not nested in a function, its header and the start of its docstring.

    Text files: their first lines.
    """
    lines = view.files.get(path, [])
    parsed = view.parsed(path)
    if parsed is None:
        return [(1, min(len(lines), TEXT_HEAD_LINES))] if lines else []
    ranges: list[Range] = []
    if within is None:
        doc = module_docstring_range(lines)
        if doc is not None:
            ranges.append(doc)
        ranges.extend(
            statement_range(lines, e.line)
            for e in parsed.edges
            if e.kind == "imports" and e.src == 0
        )
    for index, symbol in enumerate(parsed.symbols[1:], 1):
        if _inside_function(parsed, index):
            continue
        if within is not None and not within[0] <= symbol.start_line <= within[1]:
            continue
        start, end = symbol.start_line, symbol.header_end_line or symbol.start_line
        if end - start + 1 > LONG_HEADER_LINES:
            ranges.extend([(start, start + 2), (end, end)])
        else:
            ranges.append((start, end))
        if symbol.docstring and symbol.body_start_line > end + 1:
            ranges.append((end + 1, min(symbol.body_start_line - 1, end + DOCSTRING_LINES)))
    return merge_ranges(ranges)


def _inside_function(parsed: ParsedFile, index: int) -> bool:
    parent = parsed.symbols[index].parent
    while parent is not None:
        if parsed.symbols[parent].kind in {"function", "method"}:
            return True
        parent = parsed.symbols[parent].parent
    return False


def symbol_body(symbol: SymbolInfo) -> Range:
    return symbol.start_line, min(symbol.end_line, symbol.start_line + SYMBOL_BODY_LINES - 1)


# -- gathering by page kind ----------------------------------------------------------------------


def gather(
    view: RepoView,
    page: PlannedPage,
    *,
    search: SearchFn | None = None,
    budget: int = BUDGET_CHARS,
) -> Pack:
    """The context pack for one planned page (spec, scope 2)."""
    pack = Pack(view, budget)
    gatherer = {
        "overview": _overview,
        "architecture": _architecture,
        "module": _module,
        "flow": _flow,
        "configuration": _configuration,
        "extension": _extension,
        "testing": _testing,
    }[page.kind]
    gatherer(view, page, pack, search)
    return pack


def _root_file(view: RepoView, *names: str) -> str | None:
    lowered = {p.lower(): p for p in view.files if "/" not in p}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _head(pack: Pack, path: str | None, count: int) -> None:
    if path is not None:
        pack.add(path, [(1, count)])


def _add_outline(pack: Pack, path: str, within: Range | None = None) -> bool:
    return pack.add(path, outline_ranges(pack.view, path, within))


def _package_inits(view: RepoView) -> list[str]:
    inits = [p for p in view.source_paths() if PurePosixPath(p).name == "__init__.py"]
    if not inits:
        return []
    shallowest = min(len(PurePosixPath(p).parts) for p in inits)
    return [p for p in inits if len(PurePosixPath(p).parts) == shallowest]


def _main_modules(view: RepoView) -> list[str]:
    """Source modules with the most code, largest first."""
    return sorted(view.source_paths(), key=lambda p: (-len(view.files[p]), p))[:MAIN_MODULES]


def _overview(view: RepoView, page: PlannedPage, pack: Pack, search: SearchFn | None) -> None:
    _head(pack, _root_file(view, "README.md", "README.rst", "README.txt", "README"), README_LINES)
    _head(pack, _root_file(view, "pyproject.toml", "setup.cfg", "setup.py"), PROJECT_FILE_LINES)
    for init in _package_inits(view):
        if len(view.files[init]) > WHOLE_FILE_LINES or not pack.add_whole(init):
            _add_outline(pack, init)
    for path in _main_modules(view):
        _add_outline(pack, path)


def _architecture(view: RepoView, page: PlannedPage, pack: Pack, search: SearchFn | None) -> None:
    for path in view.source_paths():
        _add_outline(pack, path)


def page_files(view: RepoView, paths: Iterable[str]) -> list[str]:
    """Indexed files named by `paths`, where a path may be a file or a directory."""
    out: list[str] = []
    for raw in paths:
        wanted = raw.strip().removeprefix("./").rstrip("/")
        if not wanted:
            continue
        matches = sorted(p for p in view.files if p == wanted or p.startswith(wanted + "/"))
        out.extend(m for m in matches if m not in out)
    return out


def _search_ranges(view: RepoView, hits: Iterable[SearchHit]) -> list[tuple[str, list[Range]]]:
    out = []
    for hit in hits:
        if hit.path not in view.files:
            continue
        if hit.kind == "header":
            out.append((hit.path, outline_ranges(view, hit.path)))
        else:
            out.append((hit.path, [(hit.start_line, hit.end_line)]))
    return out


def _module(view: RepoView, page: PlannedPage, pack: Pack, search: SearchFn | None) -> None:
    files = page_files(view, page.paths)
    whole = Pack(view, pack.budget)
    if all(whole.add_whole(path) for path in files):
        for path in files:
            pack.add_whole(path)
        return
    for path in files:
        _add_outline(pack, path)
    for path in sorted(files, key=lambda p: len(view.files[p])):
        if len(view.files[path]) <= WHOLE_FILE_LINES:
            pack.add_whole(path)
    if search is not None:
        chosen = set(files)
        hits = [h for h in search(page.focus, MODULE_SEARCH_HITS) if h.path in chosen]
        for path, ranges in _search_ranges(view, hits):
            pack.add(path, ranges)
    for symbol in sorted(view.symbols.values(), key=lambda s: (s.path, s.start_line)):
        if symbol.path in files and symbol.kind in {"class", "function"}:
            pack.add(symbol.path, [symbol_body(symbol)])


def flow_symbols(view: RepoView, entries: Iterable[str], hops: int = FLOW_HOPS) -> list[SymbolInfo]:
    """The entry symbols and their resolved callees up to `hops` calls away, breadth first."""
    by_qualname = view.by_qualname()
    start = [by_qualname[q] for q in entries if q in by_qualname]
    seen = {s.id for s in start}
    order = list(start)
    queue = deque((s, 0) for s in start)
    while queue:
        symbol, depth = queue.popleft()
        if depth == hops:
            continue
        for callee_id in view.calls_from(symbol.id):
            callee = view.symbols.get(callee_id)
            if callee is None or callee.id in seen or callee.kind == "module":
                continue
            seen.add(callee.id)
            order.append(callee)
            queue.append((callee, depth + 1))
    return order


def _flow(view: RepoView, page: PlannedPage, pack: Pack, search: SearchFn | None) -> None:
    for symbol in flow_symbols(view, page.symbols):
        if symbol.kind == "class":
            _add_outline(pack, symbol.path, (symbol.start_line, symbol.end_line))
        else:
            pack.add(symbol.path, [symbol_body(symbol)])


def _configuration(view: RepoView, page: PlannedPage, pack: Pack, search: SearchFn | None) -> None:
    if search is not None:
        for path, ranges in _search_ranges(view, search(page.focus, SEARCH_HITS)):
            pack.add(path, ranges)


def most_subclassed(view: RepoView, limit: int = BASE_CLASSES) -> list[SymbolInfo]:
    counts = Counter(e.dst for e in view.edges if e.kind == "inherits" and e.dst is not None)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [view.symbols[sid] for sid, _ in ranked if sid in view.symbols][:limit]


def _extension(view: RepoView, page: PlannedPage, pack: Pack, search: SearchFn | None) -> None:
    for base in most_subclassed(view):
        _add_outline(pack, base.path, (base.start_line, base.end_line))
    _configuration(view, page, pack, search)


def pytest_settings_range(lines: Sequence[str]) -> Range | None:
    """The `[tool.pytest...]` table of a pyproject.toml, up to the next table."""
    for number, text in enumerate(lines, 1):
        if text.strip().startswith("[tool.pytest"):
            end = number
            for later in range(number + 1, len(lines) + 1):
                if lines[later - 1].lstrip().startswith("["):
                    break
                end = later
            return number, end
    return None


def _testing(view: RepoView, page: PlannedPage, pack: Pack, search: SearchFn | None) -> None:
    for path in sorted(p for p in view.files if PurePosixPath(p).name == "conftest.py"):
        if len(view.files[path]) > WHOLE_FILE_LINES or not pack.add_whole(path):
            _add_outline(pack, path)
    pyproject = _root_file(view, "pyproject.toml")
    if pyproject is not None:
        table = pytest_settings_range(view.files[pyproject])
        if table is not None:
            pack.add(pyproject, [table])
    for name in ("pytest.ini", "tox.ini", "noxfile.py", "setup.cfg"):
        _head(pack, _root_file(view, name), PROJECT_FILE_LINES)
    for path in sorted(p for p in view.files if p.startswith(".github/workflows/")):
        _head(pack, path, CI_FILE_LINES)
    for path in sorted(p for p in view.files if is_python(p) and is_test_path(p)):
        _add_outline(pack, path)
