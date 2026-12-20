"""C4: the planner's outline, call, and plan normalisation."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

import litellm
import pytest

from evidence_warden.agents.context import RepoView
from evidence_warden.agents.planner import (
    LIMITS,
    PageSpec,
    normalise,
    plan_pages,
    repo_outline,
    slugify,
)
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import PageKind, PagePlan, PlannedPage
from evidence_warden.agents.structured import ModelChoice, RunRecord
from support.demo_repo import demo_view

VIEW = demo_view()


def planned(
    kind: PageKind,
    title: str = "T",
    paths: Sequence[str] = (),
    symbols: Sequence[str] = (),
) -> PlannedPage:
    return PlannedPage(
        kind=kind, title=title, focus="Focus.", paths=list(paths), symbols=list(symbols)
    )


def full_plan(*extra: PlannedPage) -> PagePlan:
    return PagePlan(
        pages=[
            planned("overview", "Overview"),
            planned("architecture", "Architecture"),
            planned("module", "Core", paths=["src/demo/core.py"]),
            planned("testing", "Testing"),
            *extra,
        ]
    )


def kinds(specs: Sequence[PageSpec]) -> list[str]:
    return [s.kind for s in specs]


def test_a_good_plan_keeps_its_pages_in_kind_order_with_positions() -> None:
    plan = PagePlan(
        pages=[
            planned("testing", "Testing"),
            planned("flow", "Running", symbols=["demo.core.Loader.run"]),
            planned("module", "Core", paths=["src/demo/core.py"]),
            planned("extension", "Plug-ins"),
            planned("overview", "Overview"),
            planned("configuration", "Settings"),
            planned("architecture", "Architecture"),
        ]
    )
    specs = normalise(plan, VIEW)
    assert kinds(specs) == [
        "overview",
        "architecture",
        "module",
        "flow",
        "configuration",
        "extension",
        "testing",
    ]
    assert [s.position for s in specs] == list(range(7))
    assert [s.slug for s in specs] == [
        "overview",
        "architecture",
        "core",
        "running",
        "configuration",
        "extension",
        "testing",
    ]


def test_unknown_and_test_paths_are_dropped_and_an_empty_module_page_goes() -> None:
    specs = normalise(
        full_plan(
            planned("module", "Mixed", paths=["src/demo/parse.py", "nope.py", "./src/demo/", ""]),
            planned("module", "Ghost", paths=["src/ghost"]),
            planned("module", "Tests", paths=["tests", "tests/test_core.py"]),
        ),
        VIEW,
    )
    modules = {s.title: s.paths for s in specs if s.kind == "module"}
    assert modules == {"Core": ["src/demo/core.py"], "Mixed": ["src/demo/parse.py", "src/demo"]}


def test_flow_symbols_are_resolved_or_dropped() -> None:
    specs = normalise(
        full_plan(
            planned("flow", "Loading", symbols=["demo.core.load", "Loader.run", "missing", "load"]),
            planned("flow", "Nothing", symbols=["nowhere.at_all"]),
        ),
        VIEW,
    )
    flows = [s for s in specs if s.kind == "flow"]
    assert [(f.title, f.symbols) for f in flows] == [
        ("Loading", ["demo.core.load", "demo.core.Loader.run"])
    ]


def test_a_short_name_resolves_only_when_it_is_unique() -> None:
    specs = normalise(full_plan(planned("flow", "X", symbols=["A", "B"])), VIEW)
    assert [s.symbols for s in specs if s.kind == "flow"] == [["demo.plugins.A", "demo.plugins.B"]]
    twice = {"x/a.py": "def go():\n    pass\n", "y/b.py": "def go():\n    pass\n"}
    other = RepoView.from_texts("o/n", "u", "c" * 40, twice)
    specs = normalise(PagePlan(pages=[planned("flow", symbols=["go"])]), other)
    assert "flow" not in kinds(specs)


def test_counts_are_capped() -> None:
    plan = PagePlan(
        pages=[planned("overview", f"O{n}") for n in range(3)]
        + [planned("module", f"M{n}", paths=["src/demo/core.py"]) for n in range(12)]
        + [planned("flow", f"F{n}", symbols=["demo.core.load"]) for n in range(5)]
        + [planned("configuration", f"C{n}") for n in range(2)]
    )
    specs = normalise(plan, VIEW)
    counts = {kind: kinds(specs).count(kind) for kind in LIMITS}
    assert counts == {
        "overview": 1,
        "architecture": 1,
        "module": 10,
        "flow": 3,
        "configuration": 1,
        "extension": 0,
        "testing": 1,
    }
    assert next(s for s in specs if s.kind == "overview").title == "O0"


def test_missing_required_pages_are_added_from_the_prompt_file() -> None:
    specs = normalise(PagePlan(pages=[planned("flow", "Run", symbols=["demo.core.load"])]), VIEW)
    assert kinds(specs) == ["overview", "architecture", "module", "flow", "testing"]
    module = specs[2]
    assert module.paths == ["src/demo"]
    prompt = load_prompt("planner")
    assert module.title == prompt.render("default_module", name="demo").split("\n")[0]
    assert specs[0].title == prompt.section("default_overview").split("\n")[0]
    for spec in specs:
        assert spec.focus


def test_slugs_are_unique_and_singletons_keep_their_kind_name() -> None:
    specs = normalise(
        full_plan(
            planned("module", "Core", paths=["src/demo/parse.py"]),
            planned("module", "Overview", paths=["src/demo/plugins.py"]),
            planned("module", "!!!", paths=["src/demo/__init__.py"]),
        ),
        VIEW,
    )
    slugs = [s.slug for s in specs]
    assert len(set(slugs)) == len(slugs)
    assert slugs[0] == "overview"
    assert {"core", "core-2", "overview-2", "module"} <= set(slugs)


def test_other_kinds_lose_paths_and_symbols() -> None:
    specs = normalise(
        PagePlan(pages=[planned("overview", paths=["src/demo"], symbols=["demo.core.load"])]), VIEW
    )
    assert specs[0].paths == []
    assert specs[0].symbols == []


@pytest.mark.parametrize(
    ("title", "slug"),
    [
        ("The `dotenv` CLI", "the-dotenv-cli"),
        ("  Ünïcode / Pages ", "n-code-pages"),
        ("x" * 80, "x" * 60),
    ],
)
def test_slugify(title: str, slug: str) -> None:
    assert slugify(title) == slug


def test_a_spec_round_trips_through_json_and_gives_the_planned_page() -> None:
    spec = normalise(full_plan(), VIEW)[2]
    assert PageSpec.model_validate(json.loads(spec.model_dump_json())) == spec
    assert spec.planned().paths == spec.paths


# -- outline -------------------------------------------------------------------------------------


def test_the_outline_shows_readme_files_names_tests_and_hubs() -> None:
    outline = repo_outline(VIEW)
    assert outline.startswith("# acme/demo at commit cccccccccccc")
    assert "Demo loads settings." in outline
    assert "- src/demo/core.py (22 lines): Core loading." in outline
    assert (
        "demo.core.Loader, demo.core.Loader.__init__, demo.core.Loader.run, demo.core.load"
        in outline
    )
    assert "- tests/: 2 files" in outline
    assert "- demo.plugins.Base: 2 subclasses" in outline
    assert "## Most-called functions" in outline
    assert "- tests/test_core.py" not in outline  # tests are counted, not listed


# -- the call ------------------------------------------------------------------------------------


def test_plan_pages_fences_the_outline_and_records_the_run() -> None:
    calls: list[dict[str, Any]] = []
    plan = full_plan().model_dump_json()

    def fake(alias: str, messages: Sequence[Mapping[str, Any]], **params: Any) -> Any:
        calls.append({"alias": alias, "messages": messages, **params})
        response = litellm.ModelResponse(
            choices=[{"index": 0, "message": {"role": "assistant", "content": plan}}]
        )
        response._hidden_params["response_cost"] = 0.01
        return response

    records: list[RunRecord] = []
    specs, version = plan_pages(
        VIEW, choice=ModelChoice("cheap", "m", "low"), sink=records.append, complete=fake
    )
    assert version == load_prompt("planner").version
    assert kinds(specs) == ["overview", "architecture", "module", "testing"]
    system, user = calls[0]["messages"]
    assert system["role"] == "system"
    data, task = user["content"]
    assert data["text"].count("<repository_data source=") == 1
    assert "cache_control" not in data
    assert "acme/demo" in task["text"]
    assert [(r.kind, r.page_slug, r.prompt_version, r.cost_usd) for r in records] == [
        ("plan", None, version, 0.01)
    ]
