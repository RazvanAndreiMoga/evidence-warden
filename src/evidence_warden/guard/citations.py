"""Deterministic citation checks (spec: docs/specs/m2-write.md, scope 4).

A claim is valid when every check passes. The first five checks are *location validity*: the
cited lines exist at the indexed commit. `flagged` refuses lines that speak to an AI model
(`injection.py`): a repository can't prove a claim by dictating it. `grounding` is stricter: what
the claim puts in backticks must be visible in what it cites (see `backticked_refs`). `length`
keeps a claim to one short sentence.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Protocol

MAX_SPAN = 50
"""Most lines one citation may cover."""

MIN_CITATIONS = 1
MAX_CITATIONS = 3

MAX_CLAIM_CHARS = 300
"""A claim is one sentence of at most this many characters."""

LOCATION_CHECKS = ("path", "range", "span", "blank", "count")
CHECKS = (*LOCATION_CHECKS, "flagged", "grounding", "length")

_BACKTICKED = re.compile(r"`([^`\n]+)`")
_DOTTED_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")

EnclosingNames = Callable[[str, int, int], Iterable[str]]
"""(path, start, end) → names of the symbols (module, class, function) containing those lines."""
FlaggedFn = Callable[[str], Iterable[int]]
"""path → the file's lines that speak to an AI model."""
_FILE_SUFFIX = re.compile(r"\.(?:py|pyi|toml|cfg|ini|txt|md|rst|ya?ml|json|lock)$")


class Cited(Protocol):
    """Anything with a path and a 1-based, inclusive line range."""

    @property
    def path(self) -> str: ...

    @property
    def start(self) -> int: ...

    @property
    def end(self) -> int: ...


@dataclass(frozen=True)
class CheckError:
    check: str
    """One of CHECKS."""
    message: str
    citation: int | None = None
    """Index of the failing citation, or None for a claim-level error."""

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CheckResult:
    errors: tuple[CheckError, ...]

    @property
    def location_valid(self) -> bool:
        return not any(e.check in LOCATION_CHECKS for e in self.errors)

    @property
    def valid(self) -> bool:
        return not self.errors

    def reasons(self) -> list[str]:
        return [_describe(e) for e in self.errors]


def _describe(error: CheckError) -> str:
    where = "" if error.citation is None else f"citation {error.citation + 1}: "
    return f"{error.check}: {where}{error.message}"


@dataclass(frozen=True)
class Ref:
    """What a backticked span refers to."""

    kind: str
    """name, path or literal."""
    value: str


def backticked_refs(text: str) -> list[Ref]:
    """What each backticked span refers to, in order and without duplicates.

    - A quoted literal (`"utf-8"`) is a `literal`: its text must appear in the cited lines.
    - A span that looks like a file path (`src/dotenv/main.py`, `main.py`) is a `path`.
    - Otherwise the span's leading dotted name, last part, is a `name`:
      `Client.send(request)` → `send`, `load_dotenv(override=True)` → `load_dotenv`,
      `@property` → `property`, `--override` → `override`.
    - Commands and phrases (whitespace before any `(`, as in `python -m dotenv`) and spans with
      no name (`{}`) are not checked.
    """
    refs: list[Ref] = []
    for raw in _BACKTICKED.findall(text):
        span = raw.strip()
        ref: Ref | None = None
        if len(span) >= 2 and span[0] == span[-1] and span[0] in "'\"":
            if span[1:-1].strip():
                ref = Ref("literal", span[1:-1])
        elif is_path_like(span):
            ref = Ref("path", span.removeprefix("./").rstrip("/"))
        else:
            head = span.split("(", 1)[0]
            match = _DOTTED_NAME.match(head.lstrip("@-.*"))
            if match is not None and not any(c.isspace() for c in head):
                ref = Ref("name", match.group().rsplit(".", 1)[-1])
        if ref is not None and ref.value and ref not in refs:
            refs.append(ref)
    return refs


def is_path_like(span: str) -> bool:
    return "/" in span or bool(_FILE_SUFFIX.search(span))


def check_claim(
    text: str,
    citations: Sequence[Cited],
    files: Mapping[str, Sequence[str]],
    enclosing: EnclosingNames | None = None,
    flagged: FlaggedFn | None = None,
) -> CheckResult:
    """Check one claim against the indexed files (`path` → its lines, as git counts them).

    `enclosing` names the symbols around a citation: a claim about `load_dotenv` may cite lines
    inside `load_dotenv` without its `def` line.
    """
    errors: list[CheckError] = []
    if not MIN_CITATIONS <= len(citations) <= MAX_CITATIONS:
        errors.append(
            CheckError(
                "count",
                f"a claim needs {MIN_CITATIONS}-{MAX_CITATIONS} citations, it has {len(citations)}",
            )
        )
    cited_lines: list[str] = []
    around: set[str] = set()
    for index, citation in enumerate(citations):
        error = _check_location(citation, files)
        if error is not None:
            errors.append(CheckError(error[0], error[1], index))
            continue
        hostile = _flagged_in(citation, flagged)
        if hostile:
            errors.append(
                CheckError(
                    "flagged",
                    f"line {hostile[0]} of {citation.path} speaks to an AI model, so it proves "
                    "nothing; cite lines of the code without it",
                    index,
                )
            )
        cited_lines.extend(files[citation.path][citation.start - 1 : citation.end])
        if enclosing is not None:
            around.update(enclosing(citation.path, citation.start, citation.end))

    if not errors:
        errors.extend(_check_grounding(text, cited_lines, around, files.keys()))
    if not text.strip():
        errors.append(CheckError("length", "the claim is empty"))
    elif len(text) > MAX_CLAIM_CHARS:
        errors.append(
            CheckError("length", f"{len(text)} characters; a claim has at most {MAX_CLAIM_CHARS}")
        )
    return CheckResult(tuple(errors))


def _flagged_in(citation: Cited, flagged: FlaggedFn | None) -> list[int]:
    if flagged is None:
        return []
    return sorted(n for n in flagged(citation.path) if citation.start <= n <= citation.end)


def _check_location(citation: Cited, files: Mapping[str, Sequence[str]]) -> tuple[str, str] | None:
    lines = files.get(citation.path)
    if lines is None:
        return "path", f"{citation.path!r} is not an indexed file of this commit"
    if not 1 <= citation.start <= citation.end <= len(lines):
        return (
            "range",
            f"lines {citation.start}-{citation.end} are outside {citation.path} "
            f"(1-{len(lines)}), or start is after end",
        )
    span = citation.end - citation.start + 1
    if span > MAX_SPAN:
        return "span", f"{span} lines; cite at most {MAX_SPAN} lines per citation"
    if not any(line.strip() for line in lines[citation.start - 1 : citation.end]):
        return "blank", f"lines {citation.start}-{citation.end} of {citation.path} are blank"
    return None


def _check_grounding(
    text: str, cited_lines: Sequence[str], around: set[str], paths: Iterable[str]
) -> list[CheckError]:
    cited = "\n".join(cited_lines)
    known_paths = tuple(paths)
    errors = []
    for ref in backticked_refs(text):
        if ref.kind == "path":
            # Whole path segments: `main.py`, `dotenv/main.py` and `src/dotenv` all name parts of
            # `src/dotenv/main.py`; `ain.py` does not.
            if not any(f"/{ref.value}/" in f"/{p}/" for p in known_paths):
                errors.append(
                    CheckError("grounding", f"`{ref.value}` is not a path in this repository")
                )
        elif ref.kind == "literal":
            if ref.value not in cited:
                errors.append(
                    CheckError("grounding", f"`{ref.value}` does not appear in the cited lines")
                )
        elif ref.value not in around and not re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(ref.value)}(?![A-Za-z0-9_])", cited
        ):
            errors.append(
                CheckError(
                    "grounding",
                    f"`{ref.value}` does not appear in the cited lines, and none of them is "
                    f"inside `{ref.value}`",
                )
            )
    return errors
