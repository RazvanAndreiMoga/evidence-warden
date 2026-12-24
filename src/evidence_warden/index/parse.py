"""Parse Python files with tree-sitter into symbols and raw (unresolved) graph edges."""

import ast
import re
import threading
from dataclasses import dataclass, field
from pathlib import PurePosixPath

import tree_sitter_python
from tree_sitter import Language, Node, Parser

MAX_SIGNATURE = 400
MAX_DOCSTRING = 4000
_SPACES = re.compile(r"\s+")


@dataclass
class ParsedSymbol:
    kind: str  # module, class, function, method
    name: str
    qualname: str
    start_line: int  # 1-based, includes decorators
    end_line: int
    parent: int | None  # index in ParsedFile.symbols
    signature: str | None = None
    docstring: str | None = None
    header_end_line: int = 0  # last line of the `def`/`class` header
    body_start_line: int = 0  # first line of the body after the docstring


@dataclass(frozen=True)
class RawEdge:
    src: int  # index in ParsedFile.symbols
    kind: str  # imports, calls, inherits
    name: str  # as written; for imports, the absolute dotted target
    line: int


@dataclass
class ParsedFile:
    path: str
    module: str
    symbols: list[ParsedSymbol]
    edges: list[RawEdge]
    imports: dict[str, str] = field(default_factory=dict)
    """Local name → absolute dotted target, for every import in the file."""
    star_imports: list[str] = field(default_factory=list)
    """Modules imported with `from x import *`."""
    has_error: bool = False

    @property
    def is_package(self) -> bool:
        return PurePosixPath(self.path).stem == "__init__"


_local = threading.local()


def _parser() -> Parser:
    """One parser per thread: tree-sitter refuses a parser that another thread is using."""
    parser: Parser | None = getattr(_local, "parser", None)
    if parser is None:
        parser = _local.parser = Parser(Language(tree_sitter_python.language()))
    return parser


def module_name(path: str) -> str:
    """`src/dotenv/main.py` → `dotenv.main`; `httpx/__init__.py` → `httpx`."""
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts and parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    if len(parts) > 1 and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text else ""


def _line(node: Node) -> int:
    return node.start_point[0] + 1


def _end_line(node: Node) -> int:
    return node.end_point[0] + 1


def _docstring(body: Node | None) -> tuple[str | None, Node | None]:
    """The docstring and its statement node, if the block starts with a string literal."""
    if body is None:
        return None, None
    first = next((c for c in body.named_children if c.type != "comment"), None)
    if first is None or first.type != "expression_statement":
        return None, None
    literal = first.named_children[0] if first.named_children else None
    if literal is None or literal.type != "string":
        return None, None
    raw = _text(literal)
    try:
        value = ast.literal_eval(raw)
        doc = value if isinstance(value, str) else None
    except (ValueError, SyntaxError):
        doc = "".join(_text(c) for c in literal.children if c.type == "string_content")
    if doc is None:
        return None, None
    return _clean_docstring(doc), first


def _clean_docstring(doc: str) -> str:
    lines = doc.expandtabs().split("\n")
    indent = min((len(x) - len(x.lstrip()) for x in lines[1:] if x.strip()), default=0)
    cleaned = [lines[0].strip(), *(x[indent:].rstrip() for x in lines[1:])]
    return "\n".join(cleaned).strip()[:MAX_DOCSTRING]


def _signature(definition: Node, body: Node | None) -> str:
    source = definition.text or b""
    end = (body.start_byte - definition.start_byte) if body is not None else len(source)
    header = source[:end].decode("utf-8", "replace").rstrip().removesuffix(":")
    return _SPACES.sub(" ", header).strip()[:MAX_SIGNATURE]


def _resolve_relative(module: str, is_package: bool, dots: int, rest: str) -> str:
    package = module if is_package else module.rpartition(".")[0]
    parts = package.split(".") if package else []
    if dots > 1:
        parts = parts[: len(parts) - (dots - 1)] if dots - 1 <= len(parts) else []
    base = ".".join(parts)
    return ".".join(p for p in (base, rest) if p)


def _callee_name(node: Node) -> str | None:
    """`foo` → foo; `a.b.c` → a.b.c; `x().y` or `x[0].y` → ?.y; anything else → None."""
    if node.type == "identifier":
        return _text(node)
    if node.type == "attribute":
        obj, attr = node.child_by_field_name("object"), node.child_by_field_name("attribute")
        if obj is None or attr is None:
            return None
        base = _callee_name(obj) if obj.type in {"identifier", "attribute"} else "?"
        return f"{base or '?'}.{_text(attr)}"
    return None


class _Walker:
    def __init__(self, path: str, source: bytes) -> None:
        self.path = path
        self.source = source
        self.module = module_name(path)
        self.is_package = PurePosixPath(path).stem == "__init__"
        self.symbols: list[ParsedSymbol] = []
        self.edges: list[RawEdge] = []
        self.imports: dict[str, str] = {}
        self.star_imports: list[str] = []

    def run(self) -> ParsedFile:
        tree = _parser().parse(self.source)
        root = tree.root_node
        lines = max(1, self.source.count(b"\n") + (0 if self.source.endswith(b"\n") else 1))
        doc, _ = _docstring(root)
        self.symbols.append(
            ParsedSymbol(
                kind="module",
                name=self.module.rpartition(".")[2] or self.module,
                qualname=self.module,
                start_line=1,
                end_line=lines,
                parent=None,
                docstring=doc,
            )
        )
        self._visit_children(root, scope=0, in_class=False)
        return ParsedFile(
            self.path,
            self.module,
            self.symbols,
            self.edges,
            self.imports,
            self.star_imports,
            root.has_error,
        )

    def _visit_children(self, node: Node, scope: int, in_class: bool) -> None:
        for child in node.children:
            self._visit(child, scope, in_class)

    def _visit(self, node: Node, scope: int, in_class: bool) -> None:
        kind = node.type
        if kind == "decorated_definition":
            for decorator in node.children_by_field_name("decorator") or [
                c for c in node.children if c.type == "decorator"
            ]:
                self._visit_children(decorator, scope, in_class)
            definition = node.child_by_field_name("definition")
            if definition is not None:
                self._definition(definition, node, scope, in_class)
        elif kind in {"function_definition", "class_definition"}:
            self._definition(node, node, scope, in_class)
        elif kind in {"import_statement", "import_from_statement"}:
            self._import(node, scope)
        elif kind == "call":
            function = node.child_by_field_name("function")
            name = _callee_name(function) if function is not None else None
            if name:
                self.edges.append(RawEdge(scope, "calls", name, _line(node)))
            self._visit_children(node, scope, in_class)
        else:
            self._visit_children(node, scope, in_class)

    def _definition(self, node: Node, outer: Node, scope: int, in_class: bool) -> None:
        name = _text(node.child_by_field_name("name")) or "?"
        body = node.child_by_field_name("body")
        is_class = node.type == "class_definition"
        kind = "class" if is_class else ("method" if in_class else "function")
        doc, doc_node = _docstring(body)
        parent = self.symbols[scope]
        header_end = _line(body) - 1 if body is not None else _end_line(node)
        if body is not None and body.start_point[0] == node.start_point[0]:
            header_end = _line(node)  # one-line definition: `def f(): return 1`
        symbol = ParsedSymbol(
            kind=kind,
            name=name,
            qualname=f"{parent.qualname}.{name}" if parent.qualname else name,
            start_line=_line(outer),
            end_line=_end_line(outer),
            parent=scope,
            signature=_signature(node, body),
            docstring=doc,
            header_end_line=max(header_end, _line(node)),
            body_start_line=(_end_line(doc_node) + 1) if doc_node is not None else header_end + 1,
        )
        self.symbols.append(symbol)
        index = len(self.symbols) - 1
        if is_class:
            bases = node.child_by_field_name("superclasses")
            for base in bases.named_children if bases is not None else []:
                base_name = _callee_name(base)
                if base_name:
                    self.edges.append(RawEdge(index, "inherits", base_name, _line(base)))
        else:
            # Default values and annotations are evaluated in the enclosing scope.
            parameters = node.child_by_field_name("parameters")
            if parameters is not None:
                self._visit_children(parameters, scope, in_class)
        if body is not None:
            self._visit_children(body, index, in_class=is_class)

    def _import(self, node: Node, scope: int) -> None:
        line = _line(node)
        if node.type == "import_statement":
            for item in node.named_children:
                dotted: Node | None = item
                alias: Node | None = None
                if item.type == "aliased_import":
                    dotted, alias = (
                        item.child_by_field_name("name"),
                        item.child_by_field_name("alias"),
                    )
                target = _text(dotted)
                if not target:
                    continue
                local = _text(alias) if alias is not None else target.split(".")[0]
                self.imports[local] = target if alias is not None else local
                self.edges.append(RawEdge(scope, "imports", target, line))
            return

        module_node = node.child_by_field_name("module_name")
        if module_node is None:
            return
        if module_node.type == "relative_import":
            prefix = next((c for c in module_node.children if c.type == "import_prefix"), None)
            dots = len(_text(prefix)) if prefix is not None else 0
            rest = next((c for c in module_node.children if c.type == "dotted_name"), None)
            base = _resolve_relative(self.module, self.is_package, dots, _text(rest))
        else:
            base = _text(module_node)
        names = list(node.children_by_field_name("name"))
        if not names and any(c.type == "wildcard_import" for c in node.children):
            self.edges.append(RawEdge(scope, "imports", f"{base}.*", line))
            self.star_imports.append(base)
            return
        for item in names:
            dotted = item
            alias = None
            if item.type == "aliased_import":
                dotted, alias = item.child_by_field_name("name"), item.child_by_field_name("alias")
            name = _text(dotted)
            if not name:
                continue
            target = f"{base}.{name}" if base else name
            self.imports[_text(alias) if alias is not None else name] = target
            self.edges.append(RawEdge(scope, "imports", target, line))


def parse_python(path: str, text: str) -> ParsedFile:
    return _Walker(path, text.encode("utf-8")).run()
