"""Spec B5: resolving calls, imports and base classes across a repository."""

import pytest

from evidence_warden.index.graph import GraphEdge, build_graph
from evidence_warden.index.parse import ParsedFile, parse_python

FILES = {
    "src/pkg/__init__.py": "from .client import Client\nfrom .helpers import *\n",
    "src/pkg/helpers.py": (
        "__all__ = ['build_url']\n"
        "def build_url(base, path):\n"
        "    return join(base, path)\n"
        "def join(a, b):\n"
        "    return a + b\n"
    ),
    "src/pkg/base.py": (
        "class Base:\n"
        "    def send(self, request):\n"
        "        return request\n"
        "    def close(self):\n"
        "        pass\n"
    ),
    "src/pkg/client.py": (
        "from .base import Base as B\n"
        "from . import helpers\n"
        "import pkg.helpers as h\n"
        "import requests\n"
        "class Client(B):\n"
        "    def get(self, url):\n"
        "        request = helpers.build_url('x', url)\n"
        "        h.join('a', 'b')\n"
        "        requests.get(url)\n"
        "        len(url)\n"
        "        str.join(',', [])\n"
        "        def local():\n"
        "            return 1\n"
        "        local()\n"
        "        return self.send(request)\n"
        "    def close(self):\n"
        "        self.cleanup()\n"
        "        return unique_name_only()\n"
        "    def stream(self):\n"
        "        response = self.get('x')\n"
        "        return response.ambiguous()\n"
    ),
    "src/pkg/other.py": (
        "def unique_name_only():\n"
        "    pass\n"
        "class A:\n"
        "    def ambiguous(self): pass\n"
        "class C:\n"
        "    def ambiguous(self): pass\n"
    ),
    "tests/test_client.py": (
        "import pkg\ndef test_get():\n    pkg.Client().get('/')\n    pkg.build_url('a', 'b')\n"
    ),
}


@pytest.fixture(scope="module")
def graph() -> tuple[list[ParsedFile], list[GraphEdge]]:
    files = [parse_python(path, text) for path, text in FILES.items()]
    return files, build_graph(files)


def qualname(files: list[ParsedFile], ref: tuple[int, int] | None) -> str | None:
    return files[ref[0]].symbols[ref[1]].qualname if ref is not None else None


def edges_of(
    graph: tuple[list[ParsedFile], list[GraphEdge]], src: str, kind: str
) -> dict[str, tuple[str | None, str | None]]:
    """name as written → (resolved qualname, resolution) for edges leaving `src`."""
    files, edges = graph
    return {
        e.name: (qualname(files, e.dst), e.resolution)
        for e in edges
        if e.kind == kind and qualname(files, e.src) == src
    }


def test_contains_edges_follow_nesting(graph: tuple[list[ParsedFile], list[GraphEdge]]) -> None:
    contains = edges_of(graph, "pkg.client.Client", "contains")
    assert set(contains) == {
        "pkg.client.Client.get",
        "pkg.client.Client.close",
        "pkg.client.Client.stream",
    }


def test_inherits_through_an_import_alias(graph: tuple[list[ParsedFile], list[GraphEdge]]) -> None:
    assert edges_of(graph, "pkg.client.Client", "inherits") == {"B": ("pkg.base.Base", "exact")}


def test_import_edges(graph: tuple[list[ParsedFile], list[GraphEdge]]) -> None:
    imports = edges_of(graph, "pkg.client", "imports")
    assert imports["pkg.base.Base"] == ("pkg.base.Base", "exact")
    assert imports["pkg.helpers"] == ("pkg.helpers", "exact")
    assert imports["requests"] == (None, None)  # outside the repository


def test_call_resolution_rules(graph: tuple[list[ParsedFile], list[GraphEdge]]) -> None:
    get = edges_of(graph, "pkg.client.Client.get", "calls")
    assert get["helpers.build_url"] == ("pkg.helpers.build_url", "exact")  # module alias
    assert get["h.join"] == ("pkg.helpers.join", "exact")  # `import x.y as h`
    assert get["local"] == ("pkg.client.Client.get.local", "exact")  # enclosing function
    assert get["self.send"] == ("pkg.base.Base.send", "exact")  # inherited method
    assert get["requests.get"] == (None, None)  # external library
    assert get["len"] == (None, None)  # builtin
    assert get["str.join"] == (None, None)  # builtin type, not pkg.helpers.join


def test_self_prefers_the_class_over_its_base(
    graph: tuple[list[ParsedFile], list[GraphEdge]],
) -> None:
    stream = edges_of(graph, "pkg.client.Client.stream", "calls")
    assert stream["self.get"] == ("pkg.client.Client.get", "exact")
    assert stream["response.ambiguous"] == (None, None)  # two candidates: stays unresolved


def test_unique_name_fallback_is_labelled(graph: tuple[list[ParsedFile], list[GraphEdge]]) -> None:
    close = edges_of(graph, "pkg.client.Client.close", "calls")
    assert close["unique_name_only"] == ("pkg.other.unique_name_only", "name")
    assert close["self.cleanup"] == (None, None)  # no such member anywhere


def test_package_reexports_and_star_imports(
    graph: tuple[list[ParsedFile], list[GraphEdge]],
) -> None:
    calls = edges_of(graph, "tests.test_client.test_get", "calls")
    assert calls["pkg.Client"] == ("pkg.client.Client", "exact")  # from .client import Client
    assert calls["pkg.build_url"] == ("pkg.helpers.build_url", "exact")  # from .helpers import *
    assert calls["?.get"] == ("pkg.client.Client.get", "name")
