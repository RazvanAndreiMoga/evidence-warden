"""C1: deterministic citation checks."""

from dataclasses import dataclass

import pytest

from evidence_warden.guard.citations import (
    MAX_CLAIM_CHARS,
    MAX_SPAN,
    CheckResult,
    backticked_refs,
    check_claim,
)


@dataclass(frozen=True)
class Cite:
    path: str
    start: int
    end: int


FILES = {
    "src/dotenv/main.py": [
        "import os",
        "",
        "",
        "def load_dotenv(dotenv_path=None, override=False):",
        '    """Load the .env file into os.environ."""',
        "    return DotEnv(dotenv_path).set_as_environment_variables(override)",
        *[f"# filler {n}" for n in range(60)],
    ],
    "pyproject.toml": ["[project]", 'name = "python-dotenv"'],
}


def checks(result: CheckResult) -> list[str]:
    return [e.check for e in result.errors]


def test_a_good_claim_passes_every_check() -> None:
    result = check_claim(
        "`load_dotenv` loads the `.env` file into `os.environ`.",
        [Cite("src/dotenv/main.py", 4, 6)],
        FILES,
    )
    assert result.errors == ()
    assert result.valid
    assert result.location_valid


@pytest.mark.parametrize(
    ("citation", "check", "words"),
    [
        (Cite("src/dotenv/cli.py", 1, 2), "path", "not an indexed file"),
        (Cite("src/dotenv/main.py", 0, 2), "range", "outside"),
        (Cite("src/dotenv/main.py", 5, 4), "range", "start is after end"),
        (Cite("src/dotenv/main.py", 60, 67), "range", "(1-66)"),
        (Cite("src/dotenv/main.py", 6, 6 + MAX_SPAN), "span", "51 lines"),
        (Cite("src/dotenv/main.py", 2, 3), "blank", "are blank"),
    ],
)
def test_each_location_rule_rejects_a_bad_citation_with_its_reason(
    citation: Cite, check: str, words: str
) -> None:
    result = check_claim("It loads variables.", [citation], FILES)
    assert checks(result) == [check]
    assert result.errors[0].citation == 0
    assert words in result.errors[0].message
    assert not result.location_valid
    assert not result.valid
    assert result.reasons()[0].startswith(f"{check}: citation 1: ")


def test_a_span_of_exactly_the_limit_is_allowed() -> None:
    result = check_claim("Filler.", [Cite("src/dotenv/main.py", 6, 5 + MAX_SPAN)], FILES)
    assert result.valid


@pytest.mark.parametrize("count", [0, 4])
def test_count_needs_one_to_three_citations(count: int) -> None:
    result = check_claim("It loads.", [Cite("src/dotenv/main.py", 4, 4)] * count, FILES)
    assert "count" in checks(result)
    assert not result.location_valid
    assert result.errors[0].citation is None


def test_grounding_failure_keeps_location_validity() -> None:
    result = check_claim(
        "`find_dotenv` searches parents.", [Cite("src/dotenv/main.py", 4, 6)], FILES
    )
    assert checks(result) == ["grounding"]
    assert result.location_valid
    assert not result.valid
    assert "`find_dotenv` does not appear" in result.errors[0].message


def test_grounding_matches_whole_words_only() -> None:
    # `load` is a prefix of `load_dotenv` but not a word in the cited lines.
    result = check_claim("`load` reads files.", [Cite("src/dotenv/main.py", 4, 4)], FILES)
    assert checks(result) == ["grounding"]


def test_grounding_uses_the_union_of_all_citations() -> None:
    result = check_claim(
        "`load_dotenv` ships in the `python-dotenv` distribution.",
        [Cite("src/dotenv/main.py", 4, 4), Cite("pyproject.toml", 1, 2)],
        FILES,
    )
    assert result.valid


def test_grounding_is_skipped_when_location_fails() -> None:
    result = check_claim("`nothing_here`.", [Cite("missing.py", 1, 1)], FILES)
    assert checks(result) == ["path"]


@pytest.mark.parametrize(
    ("text", "refs"),
    [
        ("`Client.send` sends.", [("name", "send")]),
        ("`load_dotenv(override=True)` overrides.", [("name", "load_dotenv")]),
        ("`load_dotenv(path, override=True)` too.", [("name", "load_dotenv")]),
        ("`httpx.Client.send(request)` and `send`.", [("name", "send")]),
        ("`os.environ['X']`", [("name", "environ")]),
        ("`--override` flag", [("name", "override")]),
        ("`.env` file", [("name", "env")]),
        ("`@property` decorator", [("name", "property")]),
        ("`{}` and `...` hold no name", []),
        ("`python -m dotenv` and `--format json` are commands", []),
        ("`\"utf-8\"` and `''` literals", [("literal", "utf-8")]),
        (
            "`src/dotenv/main.py` and `./src/` and `pyproject.toml`",
            [("path", "src/dotenv/main.py"), ("path", "src"), ("path", "pyproject.toml")],
        ),
        ("no backticks at all", []),
    ],
)
def test_backticked_refs(text: str, refs: list[tuple[str, str]]) -> None:
    assert [(r.kind, r.value) for r in backticked_refs(text)] == refs


def test_a_name_is_grounded_by_a_symbol_around_the_cited_lines() -> None:
    def enclosing(path: str, start: int, end: int) -> set[str]:
        return {"main", "load_dotenv"} if (path, start) == ("src/dotenv/main.py", 5) else set()

    inside = [Cite("src/dotenv/main.py", 5, 6)]  # the body, without the `def` line
    claim = "`load_dotenv` calls `set_as_environment_variables`."
    assert check_claim(claim, inside, FILES, enclosing).valid
    assert checks(check_claim(claim, inside, FILES)) == ["grounding"]
    wrong = check_claim("`dotenv_values` loads.", inside, FILES, enclosing)
    assert checks(wrong) == ["grounding"]
    assert "none of them is inside `dotenv_values`" in wrong.errors[0].message


def test_a_literal_must_appear_verbatim() -> None:
    cite = [Cite("pyproject.toml", 1, 2)]
    assert check_claim('The name is `"python-dotenv"`.', cite, FILES).valid
    assert checks(check_claim('The name is `"python_dotenv"`.', cite, FILES)) == ["grounding"]


@pytest.mark.parametrize("path", ["src/dotenv/main.py", "dotenv/main.py", "main.py", "src/dotenv"])
def test_backticked_paths_are_grounded_by_the_repository(path: str) -> None:
    result = check_claim(f"`{path}` holds it.", [Cite("src/dotenv/main.py", 4, 4)], FILES)
    assert result.valid


def test_a_backticked_path_that_does_not_exist_fails_grounding() -> None:
    result = check_claim("`ain.py` holds it.", [Cite("src/dotenv/main.py", 4, 4)], FILES)
    assert checks(result) == ["grounding"]
    assert "not a path" in result.errors[0].message


def test_errors_serialise_to_json() -> None:
    result = check_claim("x", [Cite("missing.py", 1, 1)], FILES)
    assert result.errors[0].as_json() == {
        "check": "path",
        "message": "'missing.py' is not an indexed file of this commit",
        "citation": 0,
    }


def test_length_rejects_long_and_empty_claims_but_keeps_location_validity() -> None:
    cite = [Cite("src/dotenv/main.py", 4, 4)]
    assert check_claim("x" * MAX_CLAIM_CHARS, cite, FILES).valid
    long = check_claim("x" * (MAX_CLAIM_CHARS + 1), cite, FILES)
    assert checks(long) == ["length"]
    assert long.location_valid
    assert not long.valid
    assert checks(check_claim("  ", cite, FILES)) == ["length"]
