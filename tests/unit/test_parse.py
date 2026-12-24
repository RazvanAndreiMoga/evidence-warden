"""Spec B4: tree-sitter parsing into symbols and raw edges."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from evidence_warden.index.parse import ParsedFile, module_name, parse_python

SOURCE = '''"""Module doc."""
import os.path as osp, json
from . import sibling
from ..base import Thing as T, other
from .helpers import *


@decorator(make(1))
class Client(Base, mixins.Extra, metaclass=Meta):
    """Client doc.

    Second paragraph.
    """

    timeout: float = field(default=5.0)

    @property
    async def send(self, url: str, retries: int = default_retries()) -> str:
        """Send it."""
        self._prepare(osp.join(url))

        def inner():
            return T()(url)

        return get_client().send(url)

    def close(self): return None


def helper(
    a,
    b,
):
    return json.dumps([a, b])
'''


@pytest.fixture(scope="module")
def parsed() -> ParsedFile:
    return parse_python("src/pkg/sub/client.py", SOURCE)


def by_name(parsed: ParsedFile) -> dict[str, int]:
    return {s.qualname.rpartition(".")[2]: i for i, s in enumerate(parsed.symbols)}


@pytest.mark.parametrize(
    ("path", "module"),
    [
        ("src/dotenv/main.py", "dotenv.main"),
        ("httpx/__init__.py", "httpx"),
        ("httpx/_transports/wsgi.py", "httpx._transports.wsgi"),
        ("tests/test_api.py", "tests.test_api"),
        ("setup.py", "setup"),
        ("__init__.py", "__init__"),
        ("pkg/stubs.pyi", "pkg.stubs"),
    ],
)
def test_module_names(path: str, module: str) -> None:
    assert module_name(path) == module


def test_symbols_kinds_and_qualnames(parsed: ParsedFile) -> None:
    assert [(s.kind, s.qualname) for s in parsed.symbols] == [
        ("module", "pkg.sub.client"),
        ("class", "pkg.sub.client.Client"),
        ("method", "pkg.sub.client.Client.send"),
        ("function", "pkg.sub.client.Client.send.inner"),
        ("method", "pkg.sub.client.Client.close"),
        ("function", "pkg.sub.client.helper"),
    ]
    names = by_name(parsed)
    assert parsed.symbols[names["send"]].parent == names["Client"]
    assert parsed.symbols[names["inner"]].parent == names["send"]


def test_line_ranges_include_decorators(parsed: ParsedFile) -> None:
    symbols = parsed.symbols
    names = by_name(parsed)
    lines = SOURCE.split("\n")
    client, send, close = symbols[names["Client"]], symbols[names["send"]], symbols[names["close"]]
    assert lines[client.start_line - 1].startswith("@decorator")
    assert lines[client.header_end_line - 1].startswith("class Client(")
    assert lines[client.end_line - 1].strip() == "def close(self): return None"
    assert lines[send.start_line - 1].strip() == "@property"
    assert lines[send.body_start_line - 1].strip().startswith("self._prepare")
    assert close.start_line == close.end_line == close.header_end_line
    assert symbols[0].end_line == len(lines) - 1  # the source ends with a newline


def test_signatures_and_docstrings(parsed: ParsedFile) -> None:
    symbols = parsed.symbols
    names = by_name(parsed)
    assert symbols[0].docstring == "Module doc."
    assert symbols[names["Client"]].docstring == "Client doc.\n\nSecond paragraph."
    assert symbols[names["Client"]].signature == "class Client(Base, mixins.Extra, metaclass=Meta)"
    assert symbols[names["send"]].signature == (
        "async def send(self, url: str, retries: int = default_retries()) -> str"
    )
    assert symbols[names["helper"]].signature == "def helper( a, b, )"
    assert symbols[names["helper"]].docstring is None


def test_imports_resolve_relative_to_the_package(parsed: ParsedFile) -> None:
    assert parsed.imports == {
        "osp": "os.path",
        "json": "json",
        "sibling": "pkg.sub.sibling",
        "T": "pkg.base.Thing",
        "other": "pkg.base.other",
    }
    assert parsed.star_imports == ["pkg.sub.helpers"]
    package = parse_python("pkg/__init__.py", "from .client import Client\nfrom . import util\n")
    assert package.imports == {"Client": "pkg.client.Client", "util": "pkg.util"}


def test_raw_edges(parsed: ParsedFile) -> None:
    names = by_name(parsed)
    edges = {(e.src, e.kind, e.name) for e in parsed.edges}
    assert (names["Client"], "inherits", "Base") in edges
    assert (names["Client"], "inherits", "mixins.Extra") in edges
    assert not any(e.name == "Meta" for e in parsed.edges)  # metaclass= is not a base
    assert (0, "calls", "decorator") in edges  # decorators run in the enclosing scope
    assert (0, "calls", "make") in edges
    assert (names["Client"], "calls", "field") in edges
    assert (names["Client"], "calls", "default_retries") in edges  # defaults too
    assert (names["send"], "calls", "self._prepare") in edges
    assert (names["send"], "calls", "osp.join") in edges
    assert (names["send"], "calls", "?.send") in edges  # get_client().send(...)
    assert (names["inner"], "calls", "T") in edges  # T()(url): only the inner call has a name
    assert (0, "imports", "pkg.sub.helpers.*") in edges


def test_syntax_errors_still_yield_the_valid_symbols() -> None:
    parsed = parse_python("bad.py", "def ok():\n    return 1\n\ndef broken(:\n    pass\n")
    assert parsed.has_error
    assert [s.name for s in parsed.symbols] == ["bad", "ok", "broken"]


def test_empty_file() -> None:
    parsed = parse_python("pkg/__init__.py", "")
    assert [(s.kind, s.qualname, s.start_line, s.end_line) for s in parsed.symbols] == [
        ("module", "pkg", 1, 1)
    ]


def test_files_can_be_parsed_from_several_threads_at_once() -> None:
    """One shared parser raised "the parser is already in use" (m5-evals)."""
    text = "\n".join(f"def f{n}():\n    return g{n}()\n" for n in range(2_000))
    with ThreadPoolExecutor(8) as pool:
        parsed = list(pool.map(lambda n: parse_python(f"m{n}.py", text), range(24)))
    assert {len(p.symbols) for p in parsed} == {2_001}
