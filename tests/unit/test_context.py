"""C3: context packs are verbatim, numbered, gathered by page kind and kept within budget."""

import re
from collections.abc import Sequence

import pytest

from evidence_warden.agents.context import (
    GAP,
    LINE_CUT,
    MAX_LINE_CHARS,
    Pack,
    SearchHit,
    flow_symbols,
    gather,
    is_test_path,
    merge_ranges,
    module_docstring_range,
    most_subclassed,
    outline_ranges,
    page_files,
    render_excerpt,
    statement_range,
)
from evidence_warden.agents.schemas import PageKind, PlannedPage
from support.demo_repo import CORE, demo_view

VIEW = demo_view()

_LINE = re.compile(r"^ *(\d+)\| ?(.*)$")


def page(
    kind: PageKind, focus: str = "f", paths: Sequence[str] = (), symbols: Sequence[str] = ()
) -> PlannedPage:
    return PlannedPage(kind=kind, title="T", focus=focus, paths=list(paths), symbols=list(symbols))


def excerpts(pack: Pack) -> dict[str, dict[int, str]]:
    """Parse a pack's text back into path → {line number: text}."""
    out: dict[str, dict[int, str]] = {}
    current: dict[int, str] = {}
    for line in pack.text().split("\n"):
        if line.startswith("### "):
            current = out.setdefault(line[4:].rsplit(" (", 1)[0], {})
        elif match := _LINE.match(line):
            current[int(match.group(1))] = match.group(2)
    return out


def fake_search(*hits: SearchHit) -> "FakeSearch":
    return FakeSearch(list(hits))


class FakeSearch:
    def __init__(self, hits: list[SearchHit]) -> None:
        self.hits = hits
        self.queries: list[tuple[str, int]] = []

    def __call__(self, query: str, k: int) -> list[SearchHit]:
        self.queries.append((query, k))
        return self.hits[:k]


ALL_KINDS: list[PlannedPage] = [
    page("overview"),
    page("architecture"),
    page("module", paths=["src/demo"]),
    page("flow", symbols=["demo.core.Loader.run"]),
    page("configuration"),
    page("extension"),
    page("testing"),
]


# -- excerpts ------------------------------------------------------------------------------------


def test_an_excerpt_has_real_line_numbers_and_gap_marks() -> None:
    lines = [f"line {n}" for n in range(1, 11)]
    text = render_excerpt("a.py", lines, [(6, 6), (2, 3), (3, 3)])
    assert text.split("\n") == [
        "### a.py (10 lines)",
        GAP,
        " 2| line 2",
        " 3| line 3",
        GAP,
        " 6| line 6",
        GAP,
    ]


def test_a_whole_file_has_no_gap_marks() -> None:
    assert GAP not in render_excerpt("a.py", ["x", "", "y"], [(1, 3)])


def test_ranges_are_merged_and_clipped() -> None:
    assert merge_ranges([(5, 6), (1, 2), (3, 3), (10, 12)]) == [(1, 3), (5, 6), (10, 12)]
    text = render_excerpt("a.py", ["a", "b"], [(0, 9), (7, 8)])
    assert text.split("\n")[1:] == ["1| a", "2| b"]


def test_a_very_long_line_is_cut_and_says_so() -> None:
    text = render_excerpt("a.py", ["x" * (MAX_LINE_CHARS + 50)], [(1, 1)])
    assert text.endswith("x" * 10 + LINE_CUT)


@pytest.mark.parametrize("planned", ALL_KINDS, ids=lambda p: p.kind)
def test_every_numbered_line_is_verbatim(planned: PlannedPage) -> None:
    search = fake_search(SearchHit("src/demo/core.py", 10, 17, "class"))
    pack = gather(VIEW, planned, search=search)
    found = excerpts(pack)
    assert found, planned.kind
    for path, numbered in found.items():
        for number, text in numbered.items():
            assert VIEW.files[path][number - 1].rstrip() == text, (path, number)


# -- budget --------------------------------------------------------------------------------------


@pytest.mark.parametrize("budget", [120, 300, 700, 2_000])
@pytest.mark.parametrize("planned", ALL_KINDS, ids=lambda p: p.kind)
def test_the_budget_is_respected(planned: PlannedPage, budget: int) -> None:
    search = fake_search(SearchHit("src/demo/core.py", 1, 23, "header"))
    pack = gather(VIEW, planned, search=search, budget=budget)
    assert pack.size <= budget
    assert len(pack.text()) <= budget


def test_partial_adds_keep_the_leading_ranges_that_fit() -> None:
    lines = VIEW.files["src/demo/core.py"]
    fits = len(render_excerpt("src/demo/core.py", lines, [(1, 1), (10, 11)])) + 2
    pack = Pack(VIEW, budget=fits)
    assert not pack.add("src/demo/core.py", [(1, 1), (10, 11), (20, 23)])
    assert pack.ranges("src/demo/core.py") == [(1, 1), (10, 11)]
    assert not pack.add("src/demo/parse.py", [(1, 6)], partial=False)
    assert "src/demo/parse.py" not in pack.paths()


def test_unknown_paths_and_empty_ranges_add_nothing() -> None:
    pack = Pack(VIEW)
    assert not pack.add("missing.py", [(1, 2)])
    assert not pack.add("src/demo/core.py", [(500, 600)])
    assert pack.paths() == []
    assert pack.size == 0


# -- outlines ------------------------------------------------------------------------------------


def test_a_multiline_import_is_one_statement() -> None:
    lines = CORE.split("\n")
    assert statement_range(lines, 4) == (4, 7)
    assert statement_range(lines, 3) == (3, 3)


def test_module_docstrings_are_found() -> None:
    assert module_docstring_range(['"""One line."""', "x = 1"]) == (1, 1)
    assert module_docstring_range(["#!/usr/bin/env python", "", '"""', "Long.", '"""']) == (3, 5)
    assert module_docstring_range(["import os"]) is None


def test_an_outline_has_imports_headers_and_docstrings_but_no_bodies() -> None:
    ranges = outline_ranges(VIEW, "src/demo/core.py")
    covered = {n for start, end in ranges for n in range(start, end + 1)}
    assert {1, 3, 4, 5, 6, 7, 10, 11, 13, 16, 20, 21} <= covered
    assert not {14, 17, 22} & covered  # bodies


def test_an_outline_within_a_class_covers_only_that_class() -> None:
    ranges = outline_ranges(VIEW, "src/demo/plugins.py", within=(1, 5))
    assert ranges == [(1, 2), (4, 4)]


def test_a_text_file_outline_is_its_first_lines() -> None:
    assert outline_ranges(VIEW, "README.md") == [(1, 3)]


# -- page kinds ----------------------------------------------------------------------------------


def test_overview_reads_readme_project_file_package_init_and_main_modules() -> None:
    paths = gather(VIEW, page("overview")).paths()
    assert paths[:3] == ["README.md", "pyproject.toml", "src/demo/__init__.py"]
    assert "src/demo/core.py" in paths
    assert not any(is_test_path(p) for p in paths)


def test_architecture_outlines_every_source_module_and_no_tests() -> None:
    pack = gather(VIEW, page("architecture"))
    assert pack.paths() == VIEW.source_paths()
    # the whole multi-line import (lines 4-7) is in, so the import graph is visible
    assert any(s <= 4 and e >= 7 for s, e in pack.ranges("src/demo/core.py"))


def test_a_module_page_takes_its_files_whole_when_they_fit() -> None:
    pack = gather(VIEW, page("module", paths=["src/demo/core.py"]))
    assert pack.paths() == ["src/demo/core.py"]
    assert pack.ranges("src/demo/core.py") == [(1, len(VIEW.files["src/demo/core.py"]))]


def test_a_module_page_expands_directories() -> None:
    assert page_files(VIEW, ["./src/demo/"]) == [
        "src/demo/__init__.py",
        "src/demo/core.py",
        "src/demo/parse.py",
        "src/demo/plugins.py",
    ]


def test_a_module_page_over_budget_starts_with_outlines_then_search_hits() -> None:
    search = fake_search(
        SearchHit("src/demo/core.py", 20, 22, "function"),
        SearchHit("tests/test_core.py", 1, 5, "function"),  # not a page file: ignored
    )
    whole = len(render_excerpt("src/demo/core.py", VIEW.files["src/demo/core.py"], [(1, 23)]))
    pack = gather(
        VIEW,
        page("module", focus="loading", paths=["src/demo/core.py"]),
        search=search,
        budget=whole - 20,
    )
    assert pack.paths() == ["src/demo/core.py"]
    covered = {n for s, e in pack.ranges("src/demo/core.py") for n in range(s, e + 1)}
    assert {20, 21, 22} <= covered  # the search hit
    assert search.queries[0][0] == "loading"


def test_a_flow_follows_resolved_calls_two_hops() -> None:
    names = [s.qualname for s in flow_symbols(VIEW, ["demo.core.Loader.run"])]
    assert names == ["demo.core.Loader.run", "demo.parse.parse_line", "demo.parse.split"]
    assert [s.qualname for s in flow_symbols(VIEW, ["demo.core.Loader.run"], hops=1)] == names[:2]
    pack = gather(VIEW, page("flow", symbols=["demo.core.Loader.run"]))
    assert pack.paths() == ["src/demo/core.py", "src/demo/parse.py"]
    assert pack.ranges("src/demo/core.py") == [(16, 17)]


def test_configuration_uses_search_and_a_header_hit_means_the_outline() -> None:
    search = fake_search(
        SearchHit("pyproject.toml", 7, 8, "text"), SearchHit("src/demo/core.py", 1, 23, "header")
    )
    pack = gather(VIEW, page("configuration", focus="settings"), search=search)
    assert pack.paths() == ["pyproject.toml", "src/demo/core.py"]
    assert pack.ranges("pyproject.toml") == [(7, 8)]
    assert pack.ranges("src/demo/core.py") == outline_ranges(VIEW, "src/demo/core.py")


def test_without_search_configuration_is_empty() -> None:
    assert gather(VIEW, page("configuration")).paths() == []


def test_extension_outlines_the_most_subclassed_classes() -> None:
    assert [s.qualname for s in most_subclassed(VIEW)] == ["demo.plugins.Base"]
    pack = gather(VIEW, page("extension"))
    assert pack.ranges("src/demo/plugins.py") == [(1, 2), (4, 4)]


def test_testing_reads_conftest_pytest_settings_ci_and_test_outlines() -> None:
    pack = gather(VIEW, page("testing"))
    assert pack.paths() == [
        "tests/conftest.py",
        "pyproject.toml",
        ".github/workflows/test.yml",
        "tests/test_core.py",
    ]
    assert pack.ranges("tests/conftest.py") == [(1, 6)]
    assert pack.ranges("pyproject.toml") == [(4, 6)]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_a.py", True),
        ("src/pkg/test/helpers.py", True),
        ("test_x.py", True),
        ("pkg/thing_test.py", True),
        ("conftest.py", True),
        ("src/pkg/testing.py", False),
        ("src/pkg/contest.py", False),
    ],
)
def test_is_test_path(path: str, expected: bool) -> None:
    assert is_test_path(path) is expected


def test_enclosing_names_are_the_module_classes_and_functions_around_lines() -> None:
    assert VIEW.enclosing_names("src/demo/core.py", 17, 17) == {"core", "Loader", "run"}
    assert VIEW.enclosing_names("src/demo/core.py", 16, 22) == {"core"}
    assert VIEW.enclosing_names("README.md", 1, 1) == set()
