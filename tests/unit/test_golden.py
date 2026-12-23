"""m4-ask-mcp A7 and A13: the golden questions, checked without a database."""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from evidence_warden.golden import (
    GOLDEN_DIR,
    MIN_TOTAL,
    GoldenError,
    GoldenItem,
    golden_path,
    index_problems,
    item_problems,
    load_items,
    shape_problems,
)
from evidence_warden.index.pipeline import RepoConfig, load_repo_configs

SHA = "a" * 40  # pragma: allowlist secret
CONFIG = RepoConfig("acme/demo", "v1", SHA)


def raw(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": "demo-01",
        "repo": "acme/demo",
        "commit": SHA,
        "question": "What does load return?",
        "answerable": True,
        "reference_answer": "The result of `Loader.run`.",
        "files": ["src/demo/core.py"],
        "evidence": [{"path": "src/demo/core.py", "start": 20, "end": 22}],
        "source": "https://github.com/acme/demo/issues/7",
        "note": "",
    }
    return data | overrides


def make(**overrides: Any) -> GoldenItem:
    return GoldenItem.model_validate(raw(**overrides))


def many(count: int, unanswerable: int, prefix: str = "demo") -> list[GoldenItem]:
    items = [make(id=f"{prefix}-{n:02d}") for n in range(count - unanswerable)]
    items += [
        make(id=f"{prefix}-u{n}", answerable=False, files=[], evidence=[])
        for n in range(unanswerable)
    ]
    return items


@pytest.fixture(scope="module")
def saved() -> dict[str, list[GoldenItem]]:
    configs = load_repo_configs()
    return {c.name: load_items(golden_path(c.name)) for c in configs.values()}


def test_the_saved_set_has_the_right_shape_counts_and_pins(
    saved: dict[str, list[GoldenItem]],
) -> None:
    assert shape_problems(saved, load_repo_configs()) == []
    assert sum(len(items) for items in saved.values()) >= MIN_TOTAL
    assert {path.name for path in GOLDEN_DIR.glob("*.jsonl")} == {
        golden_path(name).name for name in saved
    }


def test_the_saved_set_states_its_answers_in_its_own_words(
    saved: dict[str, list[GoldenItem]],
) -> None:
    for items in saved.values():
        for item in items:
            assert item.question.endswith("?"), item.id
            assert len(item.reference_answer) >= 40, item.id
            if not item.answerable:
                assert item.reference_answer.startswith("Not answerable from the code"), item.id


def test_a_well_formed_item_has_no_problems() -> None:
    assert item_problems(make(), CONFIG) == []


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"repo": "acme/other"}, "repo is 'acme/other'"),
        ({"commit": "abc"}, "not a full SHA"),
        ({"commit": "b" * 40}, "is not the pin"),
        ({"source": "https://example.com/acme/demo/issues/7"}, "is not an issue or discussion"),
        ({"source": "https://github.com/acme/demo/pull/7"}, "is not an issue or discussion"),
        ({"source": "https://github.com/acme/demo/issues/"}, "is not an issue or discussion"),
        ({"files": ["src/demo/core.py", "src/demo/core.py"]}, "files are repeated"),
        ({"files": ["../core.py"], "evidence": []}, "`..`"),
        ({"files": [], "evidence": []}, "lists no files"),
        ({"evidence": []}, "has no evidence"),
        (
            {"evidence": [{"path": "src/demo/parse.py", "start": 1, "end": 2}]},
            "is not in a listed file",
        ),
        ({"answerable": False}, "unanswerable item lists files or evidence"),
    ],
)
def test_item_problems_are_named(overrides: dict[str, Any], problem: str) -> None:
    problems = item_problems(make(**overrides), CONFIG)
    assert any(problem in p for p in problems), problems
    assert all(p.startswith("demo-01: ") for p in problems)


def test_discussions_are_sources_too() -> None:
    item = make(source="https://github.com/acme/demo/discussions/12")
    assert item_problems(item, CONFIG) == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"id": "Demo 1"},
        {"question": ""},
        {"question": "x" * 501},
        {"reference_answer": ""},
        {"evidence": [{"path": "a.py", "start": 5, "end": 4}]},
        {"evidence": [{"path": "a.py", "start": 0, "end": 4}]},
        {"extra": "field"},
    ],
)
def test_malformed_items_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make(**overrides)


def test_counts_unanswerable_items_and_ids_are_checked() -> None:
    configs = {"acme/demo": CONFIG}
    assert shape_problems({"acme/demo": many(20, 3)}, configs) == ["20 items in all, fewer than 50"]
    problems = shape_problems({"acme/demo": many(14, 1)}, configs)
    assert "acme/demo: 14 items, not 15-20" in problems
    assert "acme/demo: 1 unanswerable items, not 2-3" in problems
    problems = shape_problems({"acme/demo": many(21, 4)}, configs)
    assert "acme/demo: 21 items, not 15-20" in problems
    assert "acme/demo: 4 unanswerable items, not 2-3" in problems
    twice = [*many(15, 2), make(id="demo-00")]
    assert "demo-00: the id is used twice" in shape_problems({"acme/demo": twice}, configs)
    assert "acme/elsewhere: not in evals/repos.toml" in shape_problems(
        {"acme/elsewhere": many(15, 2)}, configs
    )


def test_index_problems_name_the_commit_missing_files_and_short_files() -> None:
    items = [
        make(),
        make(
            id="demo-02",
            files=["src/demo/core.py", "src/demo/gone.py"],
            evidence=[{"path": "src/demo/core.py", "start": 40, "end": 45}],
        ),
    ]
    assert index_problems(items[:1], commit=SHA, line_counts={"src/demo/core.py": 30}) == []
    problems = index_problems(items, commit="c" * 40, line_counts={"src/demo/core.py": 30})
    assert problems == [
        f"demo-01: commit {SHA[:12]} is not the indexed {'c' * 12}",
        f"demo-02: commit {SHA[:12]} is not the indexed {'c' * 12}",
        "demo-02: src/demo/gone.py is not an indexed file",
        "demo-02: evidence src/demo/core.py:40-45 is past the end of the file (30 lines)",
    ]


def test_load_items_names_the_bad_line(tmp_path: Path) -> None:
    path = tmp_path / "demo.jsonl"
    path.write_text(json.dumps(raw()) + "\n\n{not json}\n", encoding="utf-8")
    with pytest.raises(GoldenError, match=r"demo\.jsonl:3"):
        load_items(path)
    path.write_text(json.dumps(raw()) + "\n" + json.dumps(raw(id="demo-02")) + "\n", "utf-8")
    assert [i.id for i in load_items(path)] == ["demo-01", "demo-02"]
    with pytest.raises(GoldenError, match="does not exist"):
        load_items(tmp_path / "missing.jsonl")


def test_golden_path_uses_the_repository_name() -> None:
    assert golden_path("theskumar/python-dotenv") == GOLDEN_DIR / "python-dotenv.jsonl"
    assert golden_path("fastapi/fastapi", Path("x")) == Path("x") / "fastapi.jsonl"
