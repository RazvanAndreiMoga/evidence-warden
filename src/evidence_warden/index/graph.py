"""Resolve raw edges across a repository into a code graph. Best-effort by design (spec, B5).

Resolution order for a call or base-class name:
1. `self.x` / `cls.x` inside a class: the class's own member, then its base classes;
2. a definition in an enclosing function or the module;
3. an import alias in the file, following package re-exports;
4. the unique-name fallback: the one class or function in the repository with that short name.
Rules 1-3 are labelled `exact`, rule 4 `name`. Anything else stays unresolved.
"""

import builtins
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from evidence_warden.index.parse import ParsedFile, ParsedSymbol

SymbolRef = tuple[int, int]
"""(file index, symbol index) into the list of ParsedFiles."""

_BUILTINS = frozenset(dir(builtins))
_MAX_HOPS = 6


@dataclass(frozen=True)
class GraphEdge:
    src: SymbolRef
    dst: SymbolRef | None
    name: str
    kind: str  # contains, imports, calls, inherits
    line: int | None
    resolution: str | None  # exact, name, None


class _Resolver:
    def __init__(self, files: Sequence[ParsedFile]) -> None:
        self.files = files
        self.by_qualname: dict[str, SymbolRef] = {}
        self.by_name: dict[str, list[SymbolRef]] = defaultdict(list)
        self.module_file: dict[str, int] = {}
        for f, parsed in enumerate(files):
            self.module_file.setdefault(parsed.module, f)
            for s, symbol in enumerate(parsed.symbols):
                self.by_qualname.setdefault(symbol.qualname, (f, s))
                if symbol.kind != "module":
                    self.by_name[symbol.name].append((f, s))
        self.bases: dict[SymbolRef, list[SymbolRef]] = defaultdict(list)

    def symbol(self, ref: SymbolRef) -> ParsedSymbol:
        return self.files[ref[0]].symbols[ref[1]]

    def dotted(self, target: str, hops: int = 0) -> SymbolRef | None:
        """Find an absolute dotted name, following re-exports in packages: `from x import y`
        and `from x import *`."""
        if target in self.by_qualname:
            return self.by_qualname[target]
        if hops >= _MAX_HOPS:
            return None
        parts = target.split(".")
        for cut in range(len(parts) - 1, 0, -1):
            module = ".".join(parts[:cut])
            f = self.module_file.get(module)
            if f is None:
                continue
            rest = parts[cut + 1 :]
            alias = self.files[f].imports.get(parts[cut])
            if alias is not None and alias != target:
                return self.dotted(".".join([alias, *rest]), hops + 1)
            for star in self.files[f].star_imports:
                found = self.dotted(".".join([star, parts[cut], *rest]), hops + 1)
                if found is not None:
                    return found
            return None
        return None

    def member(
        self, cls: SymbolRef, attr: str, seen: set[SymbolRef] | None = None
    ) -> SymbolRef | None:
        seen = seen or set()
        if cls in seen or len(seen) > _MAX_HOPS:
            return None
        seen.add(cls)
        found = self.by_qualname.get(f"{self.symbol(cls).qualname}.{attr}")
        if found is not None:
            return found
        for base in self.bases.get(cls, []):
            found = self.member(base, attr, seen)
            if found is not None:
                return found
        return None

    def enclosing_class(self, f: int, s: int) -> SymbolRef | None:
        symbols = self.files[f].symbols
        index: int | None = s
        while index is not None:
            if symbols[index].kind == "class":
                return (f, index)
            index = symbols[index].parent
        return None

    def name(
        self, f: int, s: int, name: str, kinds: frozenset[str]
    ) -> tuple[SymbolRef | None, str | None]:
        parsed = self.files[f]
        parts = name.split(".")
        first = parts[0]

        if first in {"self", "cls"} and len(parts) == 2:
            cls = self.enclosing_class(f, s)
            if cls is not None:
                found = self.member(cls, parts[1])
                if found is not None:
                    return found, "exact"

        if first not in {"self", "cls", "?"}:
            # Enclosing functions, then the module. Class bodies are not visible from methods.
            index: int | None = s
            while index is not None:
                scope = parsed.symbols[index]
                if scope.kind != "class" or index == s:
                    found = self.by_qualname.get(f"{scope.qualname}.{name}")
                    if found is not None:
                        return found, "exact"
                index = scope.parent
            if first in parsed.imports:
                found = self.dotted(".".join([parsed.imports[first], *parts[1:]]))
                if found is not None:
                    return found, "exact"
                return None, None  # imported from outside the repository
            if first in _BUILTINS:  # len(), str.join(), dict.fromkeys() ...
                return None, None

        candidates = [r for r in self.by_name.get(parts[-1], []) if self.symbol(r).kind in kinds]
        if len(candidates) == 1:
            return candidates[0], "name"
        return None, None


_CALLABLE = frozenset({"class", "function", "method"})
_CLASS = frozenset({"class"})


def build_graph(files: Sequence[ParsedFile]) -> list[GraphEdge]:
    resolver = _Resolver(files)
    edges: list[GraphEdge] = []

    for f, parsed in enumerate(files):
        for s, symbol in enumerate(parsed.symbols):
            if symbol.parent is not None:
                edges.append(
                    GraphEdge(
                        (f, symbol.parent), (f, s), symbol.qualname, "contains", None, "exact"
                    )
                )

    # Base classes first: `self.x` resolution walks them.
    for f, parsed in enumerate(files):
        for raw in parsed.edges:
            if raw.kind != "inherits":
                continue
            dst, how = resolver.name(f, raw.src, raw.name, _CLASS)
            if dst is not None:
                resolver.bases[(f, raw.src)].append(dst)
            edges.append(GraphEdge((f, raw.src), dst, raw.name, "inherits", raw.line, how))

    for f, parsed in enumerate(files):
        for raw in parsed.edges:
            if raw.kind == "imports":
                dst = None if raw.name.endswith(".*") else resolver.dotted(raw.name)
                edges.append(
                    GraphEdge(
                        (f, raw.src), dst, raw.name, "imports", raw.line, "exact" if dst else None
                    )
                )
            elif raw.kind == "calls":
                dst, how = resolver.name(f, raw.src, raw.name, _CALLABLE)
                edges.append(GraphEdge((f, raw.src), dst, raw.name, "calls", raw.line, how))
    return edges
