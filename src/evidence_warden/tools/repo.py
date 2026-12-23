"""The shared read-only tools (spec: docs/specs/m4-ask-mcp.md, scope 1).

The Ask agent and the MCP server call the same tools. They are bound to one indexed repository
and read only what the index stored at its commit, through a `RepoView`: file text from the
database, never the file system, so no path can leave the repository.

Each tool returns text, fenced as untrusted repository data, and the line ranges whose text it
showed: the evidence an answer may cite. Errors come back as text starting with `error:`.
"""

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from evidence_warden.agents.context import (
    GAP,
    LINE_CUT,
    MAX_LINE_CHARS,
    EdgeInfo,
    Range,
    RepoView,
    SymbolInfo,
    merge_ranges,
    render_excerpt,
)
from evidence_warden.guard.fence import fence
from evidence_warden.index.search import Hit
from evidence_warden.render import BADGES, RenderClaim, RenderPage

READ_MAX_LINES = 200
"""Most lines `read_lines` returns, and the longest symbol `get_symbol` shows whole."""
OUTPUT_CHARS = 16_000
"""Most characters of one tool's output (before the fence)."""
SEARCH_K = 8
SEARCH_MAX_K = 20
HIT_LINES = 30
LOCATION_CHARS = 120
"""Room kept in search output for each later hit's location line."""
SYMBOL_HEAD_LINES = 40
CANDIDATES = 10
CALL_LIST = 30
CLAIMS_LIMIT = 20
CLAIMS_MAX = 50
SUGGESTIONS = 5
STATUSES = ("confirmed", "plausible", "unverifiable", "unverified")

Shown = tuple[str, int, int]
"""(path, start, end): lines whose text a tool showed, 1-based and inclusive."""

SearchFn = Callable[[str, int], Sequence[Hit]]
"""(query, k) → hybrid search hits (M1)."""
PagesFn = Callable[[], Sequence[RenderPage]]
"""The repository's current pages with their claims (M2, M3)."""

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class ToolOutput:
    text: str
    shown: tuple[Shown, ...] = ()
    error: bool = False


class _ToolError(Exception):
    pass


def path_problem(path: str) -> str | None:
    """Why `path` can't name a file of the repository, or None if its form is fine."""
    if not path.strip():
        return "the path is empty"
    if _CONTROL.search(path):
        return "the path contains control characters"
    if "\\" in path:
        return "use forward slashes: paths are relative to the repository root, like `pkg/mod.py`"
    if path.startswith("/") or _DRIVE.match(path):
        return "absolute paths are not allowed: give the path from the repository root"
    if any(part in ("", ".", "..") for part in path.split("/")):
        return "`.`, `..` and empty path segments are not allowed"
    return None


def _cut(text: str) -> str:
    return text[:MAX_LINE_CHARS] + LINE_CUT if len(text) > MAX_LINE_CHARS else text


class RepoTools:
    """The seven tools of scope 1, bound to one repository."""

    def __init__(self, view: RepoView, *, search: SearchFn, pages: PagesFn) -> None:
        self.view = view
        self._search = search
        self._pages = pages
        self._by_qualname: dict[str, list[SymbolInfo]] = {}
        for symbol in sorted(view.symbols.values(), key=lambda s: (s.path, s.start_line, s.id)):
            self._by_qualname.setdefault(symbol.qualname, []).append(symbol)

    @property
    def label(self) -> str:
        return f"{self.view.name} @ {self.view.commit[:12]}"

    # -- tools ---------------------------------------------------------------------------------

    def search_code(self, query: str, k: int = SEARCH_K) -> ToolOutput:
        return self._run("search_code", lambda: self._search_code(query, k))

    def get_symbol(self, qualname: str) -> ToolOutput:
        return self._run("get_symbol", lambda: self._get_symbol(qualname))

    def callers(self, qualname: str) -> ToolOutput:
        return self._run("callers", lambda: self._calls(qualname, callers=True))

    def callees(self, qualname: str) -> ToolOutput:
        return self._run("callees", lambda: self._calls(qualname, callers=False))

    def read_lines(self, path: str, start: int, end: int) -> ToolOutput:
        return self._run("read_lines", lambda: self._read_lines(path, start, end))

    def get_claims(
        self,
        path: str | None = None,
        symbol: str | None = None,
        status: str | None = None,
        page: str | None = None,
        limit: int = CLAIMS_LIMIT,
    ) -> ToolOutput:
        return self._run("get_claims", lambda: self._get_claims(path, symbol, status, page, limit))

    def list_pages(self) -> ToolOutput:
        return self._run("list_pages", self._list_pages)

    # -- plumbing ------------------------------------------------------------------------------

    def _run(self, tool: str, body: Callable[[], tuple[str, list[Shown]]]) -> ToolOutput:
        try:
            text, shown = body()
        except _ToolError as exc:
            return ToolOutput(f"error: {exc}", error=True)
        return ToolOutput(fence(text, source=f"{self.view.name}:{tool}"), tuple(shown))

    def _excerpt(self, path: str, start: int, end: int, budget: int) -> tuple[str, int]:
        """Lines `start`-`end` of `path`, numbered, stopping early to stay within `budget`
        characters (at least one line is shown). Returns the text and the last line shown."""
        lines = self.view.files[path]
        width = len(str(len(lines)))
        out = [f"### {path} ({len(lines)} lines)"]
        if start > 1:
            out.append(GAP)
        size = sum(len(part) + 1 for part in out)
        last = start - 1
        for number in range(start, end + 1):
            row = f"{number:>{width}}| {_cut(lines[number - 1])}".rstrip()
            if number > start and size + len(row) + 1 > budget:
                break
            out.append(row)
            size += len(row) + 1
            last = number
        if last < len(lines):
            out.append(GAP)
        return "\n".join(out), last

    def _resolve(self, qualname: str) -> tuple[SymbolInfo, list[SymbolInfo]]:
        """The symbol named `qualname` (or uniquely ending in it), and its other definitions."""
        wanted = qualname.strip()
        if not wanted:
            raise _ToolError("the symbol name is empty")
        exact = self._by_qualname.get(wanted)
        if exact:
            return exact[0], exact[1:]
        suffix = "." + wanted
        names = sorted(q for q in self._by_qualname if q.endswith(suffix))
        if len(names) == 1:
            found = self._by_qualname[names[0]]
            return found[0], found[1:]
        if names:
            shown = ", ".join(names[:CANDIDATES])
            more = f" and {len(names) - CANDIDATES} more" if len(names) > CANDIDATES else ""
            raise _ToolError(f"{wanted!r} matches several symbols: {shown}{more}; give one of them")
        raise _ToolError(f"no symbol named {wanted!r}; try search_code to find it")

    def _members(self, symbol: SymbolInfo) -> list[SymbolInfo]:
        prefix = symbol.qualname + "."
        return sorted(
            (
                s
                for s in self.view.symbols.values()
                if s.path == symbol.path
                and s.qualname.startswith(prefix)
                and "." not in s.qualname[len(prefix) :]
            ),
            key=lambda s: s.start_line,
        )

    # -- bodies --------------------------------------------------------------------------------

    def _search_code(self, query: str, k: int) -> tuple[str, list[Shown]]:
        if not query.strip():
            raise _ToolError("the query is empty")
        k = max(1, min(k, SEARCH_MAX_K))
        try:
            hits = list(self._search(query, k))
        except Exception as exc:  # the embedding call or the database; tell the model, go on
            raise _ToolError(f"search failed: {type(exc).__name__}: {exc}") from exc
        if not hits:
            return f"search_code {query!r} in {self.label}: no matches", []
        out = [f"search_code {query!r} in {self.label}: {len(hits)} hits, best first"]
        shown: list[Shown] = []
        for index, hit in enumerate(hits):
            where = f"[{hit.rank}] {hit.path}:{hit.start_line}-{hit.end_line}  {hit.kind}"
            if hit.qualname:
                where += f"  {hit.qualname}"
            used = len("\n\n".join(out))
            # Keep room for a location line for each hit after this one.
            remaining = OUTPUT_CHARS - used - len(where) - LOCATION_CHARS * (len(hits) - index)
            lines = self.view.files.get(hit.path)
            if lines is None or remaining < 200:
                note = "" if lines is None else "  (code not shown: output budget)"
                if used + len(where) + len(note) + 2 > OUTPUT_CHARS:
                    out.append(f"({len(hits) - index} more hits not listed: output budget)")
                    break
                out.append(where + note)
                continue
            start = max(1, hit.start_line)
            end = min(hit.end_line, len(lines), start + HIT_LINES - 1)
            hint = f"(lines {end + 1}-{hit.end_line} of this hit not shown: read_lines)"
            excerpt, last = self._excerpt(hit.path, start, end, remaining - len(hint) - 2)
            block = [where, excerpt]
            if last < min(hit.end_line, len(lines)):
                block.append(
                    f"(lines {last + 1}-{min(hit.end_line, len(lines))} of this hit not shown: "
                    "read_lines)"
                )
            out.append("\n".join(block))
            shown.append((hit.path, start, last))
        return "\n\n".join(out), shown

    def _get_symbol(self, qualname: str) -> tuple[str, list[Shown]]:
        symbol, others = self._resolve(qualname)
        lines = self.view.files.get(symbol.path, [])
        end = min(symbol.end_line, len(lines))
        size = end - symbol.start_line + 1
        out = [f"{symbol.kind} {symbol.qualname}", f"{symbol.path}:{symbol.start_line}-{end}"]
        out[-1] += f" ({size} lines)"
        if others:
            where = ", ".join(f"{s.path}:{s.start_line}-{s.end_line}" for s in others)
            out.append(f"also defined at {where}")
        head_end = end if size <= READ_MAX_LINES else symbol.start_line + SYMBOL_HEAD_LINES - 1
        excerpt, last = self._excerpt(symbol.path, symbol.start_line, head_end, OUTPUT_CHARS - 2000)
        out.append(excerpt)
        if last < end:
            out.append(f"(lines {last + 1}-{end} not shown: read_lines, or get_symbol a member)")
            members = self._members(symbol)
            if members:
                out.append("members:")
                out.extend(
                    f"- {m.kind} {m.qualname}  {m.path}:{m.start_line}-{m.end_line}"
                    for m in members[: CALL_LIST * 2]
                )
        return "\n".join(out), [(symbol.path, symbol.start_line, last)]

    def _calls(self, qualname: str, *, callers: bool) -> tuple[str, list[Shown]]:
        symbol, _ = self._resolve(qualname)
        edges = [
            e
            for e in self.view.edges
            if e.kind == "calls" and (e.dst == symbol.id if callers else e.src == symbol.id)
        ]

        def place(e: EdgeInfo) -> tuple[str, int]:
            path = self.view.symbols[e.src].path if e.src in self.view.symbols else symbol.path
            return path, e.line or 0

        edges.sort(key=lambda e: (*place(e), e.dst_name or ""))
        relation = "callers of" if callers else "calls made by"
        out = [
            f"{relation} {symbol.qualname} ({symbol.path}:{symbol.start_line}-{symbol.end_line}): "
            f"{len(edges)}. Call resolution is best-effort, so the list may be incomplete; "
            '"by name" marks calls matched on a unique name.'
        ]
        if not edges:
            return out[0], []
        lines_by_path: dict[str, list[tuple[int, int]]] = {}
        for number, e in enumerate(edges[:CALL_LIST], 1):
            path, line = place(e)
            if callers:
                other = self.view.symbols.get(e.src)
                name = other.qualname if other else "?"
            elif e.dst is not None and e.dst in self.view.symbols:
                target = self.view.symbols[e.dst]
                name = f"{target.qualname} ({target.path}:{target.start_line}-{target.end_line})"
            else:
                name = f"{e.dst_name or '?'} (not resolved)"
            how = " by name" if e.resolution == "name" else ""
            at = f", line {line}" if line else ""
            out.append(f"{number}. {name}{how}{at}")
            if line and path in self.view.files:
                lines_by_path.setdefault(path, []).append((line, line))
        if len(edges) > CALL_LIST:
            out.append(f"({len(edges) - CALL_LIST} more not listed)")
        shown: list[Shown] = []
        for path, ranges in lines_by_path.items():
            out.append(render_excerpt(path, self.view.files[path], ranges))
            shown.extend((path, start, end) for start, end in ranges)
        return "\n".join(out), shown

    def _read_lines(self, path: str, start: int, end: int) -> tuple[str, list[Shown]]:
        problem = path_problem(path)
        if problem:
            raise _ToolError(problem)
        lines = self.view.files.get(path)
        if lines is None:
            name = PurePosixPath(path).name
            similar = sorted(p for p in self.view.files if PurePosixPath(p).name == name)
            hint = f"; files with that name: {', '.join(similar[:SUGGESTIONS])}" if similar else ""
            raise _ToolError(f"{path} is not an indexed file of {self.view.name}{hint}")
        if not lines:
            raise _ToolError(f"{path} is empty")
        start = max(1, start)
        if end < start:
            raise _ToolError(f"end ({end}) is before start ({start})")
        if start > len(lines):
            raise _ToolError(f"{path} has {len(lines)} lines; start is {start}")
        wanted_end = min(end, len(lines))
        stop = min(wanted_end, start + READ_MAX_LINES - 1)
        header = f"{path}:{start}-{stop} of {self.label}"
        excerpt, last = self._excerpt(path, start, stop, OUTPUT_CHARS - len(header) - 200)
        out = [header, excerpt]
        if last < wanted_end:
            limit = "200 lines" if last == stop else "16,000 characters"
            out.append(
                f"(cut at line {last} to stay within {limit}; continue with "
                f"read_lines({path!r}, {last + 1}, {wanted_end}))"
            )
        return "\n".join(out), [(path, start, last)]

    def _get_claims(
        self,
        path: str | None,
        symbol: str | None,
        status: str | None,
        page: str | None,
        limit: int,
    ) -> tuple[str, list[Shown]]:
        if status is not None and status not in STATUSES:
            raise _ToolError(f"status must be one of {', '.join(STATUSES)}")
        if path is not None:
            problem = path_problem(path)
            if problem:
                raise _ToolError(problem)
            if path not in self.view.files:
                raise _ToolError(f"{path} is not an indexed file of {self.view.name}")
        target = self._resolve(symbol)[0] if symbol is not None else None
        limit = max(1, min(limit, CLAIMS_MAX))
        pages = list(self._pages())
        if page is not None and page not in {p.slug for p in pages}:
            raise _ToolError(f"no page {page!r}; list_pages gives the slugs")

        def wanted(claim: RenderClaim) -> bool:
            if not claim.published:
                return False
            if status is not None and (claim.status or "unverified") != status:
                return False
            if path is not None and all(c[0] != path for c in claim.citations):
                return False
            return target is None or any(
                c[0] == target.path and c[1] <= target.end_line and c[2] >= target.start_line
                for c in claim.citations
            )

        matches = [
            (p.slug, c)
            for p in sorted(pages, key=lambda p: (p.position, p.slug))
            if page is None or p.slug == page
            for c in sorted(p.claims, key=lambda c: c.position)
            if wanted(c)
        ]
        out = [
            f"{len(matches)} published claims of {self.label} match. Claims are sentences of the "
            "documentation pages, each checked by a second model against the lines it cites; "
            "read those lines before citing them."
        ]
        used = len(out[0])
        listed = 0
        for slug, claim in matches[:limit]:
            cites = ", ".join(f"{p}:{s}-{e}" for p, s, e in claim.citations)
            badge = f"{BADGES.get(claim.status, '⏳')} {claim.status or 'unverified'}"
            entry = f"{listed + 1}. {badge} · page {slug} · {cites}"
            entry += f"\n   {' '.join(claim.text.split())}"
            if used + len(entry) > OUTPUT_CHARS:
                break
            out.append(entry)
            used += len(entry) + 1
            listed += 1
        if listed < len(matches):
            out.append(f"({len(matches) - listed} more: narrow the filter or raise the limit)")
        return "\n".join(out), []

    def _list_pages(self) -> tuple[str, list[Shown]]:
        pages = sorted(self._pages(), key=lambda p: (p.position, p.slug))
        if not pages:
            return f"{self.label} has no documentation pages yet", []
        out = [f"{len(pages)} documentation pages of {self.label}:"]
        for p in pages:
            published = [c for c in p.claims if c.published]
            confirmed = sum(c.status == "confirmed" for c in published)
            title = " ".join(p.title.split())
            out.append(
                f"- {p.slug}: {title!r} ({p.kind}; {len(published)} published claims, "
                f"{confirmed} confirmed)"
            )
        return "\n".join(out), []


def merge_shown(shown: Iterable[Shown]) -> dict[str, list[Range]]:
    """Evidence per path, as merged line ranges."""
    by_path: dict[str, list[Range]] = {}
    for path, start, end in shown:
        by_path.setdefault(path, []).append((start, end))
    return {path: merge_ranges(ranges) for path, ranges in by_path.items()}
