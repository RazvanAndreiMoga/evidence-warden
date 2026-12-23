"""The final citation check of an Ask answer (spec: docs/specs/m4-ask-mcp.md, scope 3).

Deterministic. A citation is kept only when the agent was shown every cited line by a tool during
the question; kept citations become footnotes linking to GitHub at the indexed commit. Links,
images and HTML outside code are stripped, so the only links left are the citations. Each
paragraph and list item should carry a citation; those that don't are marked.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from evidence_warden.agents.context import Range, merge_ranges
from evidence_warden.guard.markup import split_code, strip_prose
from evidence_warden.tools.repo import path_problem

REFUSAL = "Not enough evidence"
UNGROUNDED = "Not enough evidence: the answer could not be tied to lines of the code."
UNCITED_MARK = " _(uncited)_"

STATUSES = ("grounded", "partial", "refused", "ungrounded")

_BRACKET = re.compile(r"[ \t]*\[([^\[\]\n]+)\]")
_PART = re.compile(r"^\s*(?:([^\s:;,\[\]()]+):)?L?(\d+)(?:\s*[-\u2013\u2014]\s*L?(\d+))?\s*$")
"""`path:start-end` or `path:line`; a part without a path (`[a.py:3, 9-12]`) takes the previous
part's path."""
_PLACEHOLDER = re.compile("\x00(\\d+)\x00")
_EMPHASIS_HEADING = re.compile(r"^(\*\*|__)[^*_\n]{1,80}\1:?$")
"""A line that is only bold text, used as a heading."""
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_LEAD = re.compile(r"^[\s*_#>`]+")

UrlFn = Callable[[str, int, int], str]
FlaggedFn = Callable[[str], Iterable[int]]


@dataclass(frozen=True)
class AnswerCitation:
    n: int
    path: str
    start: int
    end: int
    url: str


@dataclass(frozen=True)
class DroppedCitation:
    path: str
    start: int
    end: int
    reason: str
    """path (not an indexed file), range (not inside the file), not shown (to the agent) or flagged
    (every line of it speaks to an AI model)."""


@dataclass(frozen=True)
class CheckedAnswer:
    status: str
    """grounded, partial, refused or ungrounded."""
    markdown: str
    draft: str
    citations: tuple[AnswerCitation, ...]
    dropped: tuple[DroppedCitation, ...]
    uncited: int
    truncated: bool

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


def is_refusal(text: str) -> bool:
    return _LEAD.sub("", text).lower().startswith(REFUSAL.lower())


def _covered(ranges: Sequence[Range], start: int, end: int) -> bool:
    return any(s <= start and end <= e for s, e in ranges)


def _without(start: int, end: int, flagged: Iterable[int]) -> list[Range]:
    """The parts of a range between the flagged lines."""
    parts = []
    for line in sorted({n for n in flagged if start <= n <= end}):
        if start < line:
            parts.append((start, line - 1))
        start = line + 1
    if start <= end:
        parts.append((start, end))
    return parts


def check_answer(
    draft: str,
    *,
    files: Mapping[str, int],
    evidence: Mapping[str, Iterable[Range]],
    url: UrlFn,
    truncated: bool = False,
    flagged: FlaggedFn = lambda _: (),
) -> CheckedAnswer:
    """Check `draft` against the indexed `files` (path → line count) and the `evidence` (lines
    a tool showed the agent), and render it with footnotes. `flagged` gives a file's lines that
    speak to an AI model: they are never evidence. They are cut out of a longer range, because
    refusing the whole range would let one planted line silence every answer about a function."""
    shown = {path: merge_ranges(ranges) for path, ranges in evidence.items()}
    numbers: dict[tuple[str, int, int], int] = {}
    citations: list[AnswerCitation] = []
    dropped: list[DroppedCitation] = []
    groups: list[list[int]] = []

    def number(path: str, start: int, end: int) -> int:
        key = (path, start, end)
        if key not in numbers:
            numbers[key] = len(numbers) + 1
            citations.append(AnswerCitation(numbers[key], path, start, end, url(path, start, end)))
        return numbers[key]

    def cite(path: str, start: int, end: int) -> list[int]:
        clean: list[Range] = []
        reason = None
        if path_problem(path) or path not in files:
            reason = "path"
        elif not 1 <= start <= end <= files[path]:
            reason = "range"
        elif not _covered(shown.get(path, []), start, end):
            reason = "not shown"
        else:
            clean = _without(start, end, flagged(path))
            reason = None if clean else "flagged"
        if reason and all((d.path, d.start, d.end) != (path, start, end) for d in dropped):
            dropped.append(DroppedCitation(path, start, end, reason))
        return [number(path, first, last) for first, last in clean]

    def mark(match: re.Match[str]) -> str:
        parts = [_PART.match(part) for part in re.split(r"[;,]", match.group(1))]
        found = [part for part in parts if part is not None]
        if len(found) != len(parts) or found[0].group(1) is None:
            return match.group(0)
        kept: list[int] = []
        path = ""
        for part in found:
            path = part.group(1) or path
            start = int(part.group(2))
            end = int(part.group(3) or start)
            kept += [n for n in cite(path, start, end) if n not in kept]
        if not kept:
            return ""
        groups.append(kept)
        return f"\x00{len(groups) - 1}\x00"

    pieces = []
    for is_code, piece in split_code(draft.replace("\x00", "").strip()):
        pieces.append(piece if is_code else strip_prose(_BRACKET.sub(mark, piece)))
    text = "".join(pieces)
    text = _PLACEHOLDER.sub(lambda m: "".join(f"[^{n}]" for n in groups[int(m.group(1))]), text)
    text = re.sub(r"[ \t]+\n", "\n", text).strip()

    refused = is_refusal(text)
    text, uncited = _mark_uncited(text, skip=refused)
    if refused:
        status = "refused"
    elif not citations:
        status = "ungrounded"
    elif dropped or uncited:
        status = "partial"
    else:
        status = "grounded"

    if status == "ungrounded":
        markdown = UNGROUNDED
    else:
        notes = [f"[^{c.n}]: [{c.path}:{_lines(c.start, c.end)}]({c.url})" for c in citations]
        markdown = text + ("\n\n" + "\n".join(notes) if notes else "")
    return CheckedAnswer(
        status=status,
        markdown=markdown,
        draft=draft,
        citations=tuple(citations),
        dropped=tuple(dropped),
        uncited=0 if status == "ungrounded" else uncited,
        truncated=truncated,
    )


def _lines(start: int, end: int) -> str:
    return str(start) if start == end else f"{start}-{end}"


def _mark_uncited(text: str, *, skip: bool) -> tuple[str, int]:
    """Mark each paragraph or list item that has no footnote; returns the text and the count.

    Headings (also a line of bold text alone), code blocks, blank lines and lines ending in `:`
    don't count.
    """
    lines = text.split("\n")
    blocks: list[list[int]] = []
    in_fence = False
    current: list[int] = []

    def close() -> None:
        nonlocal current
        if current:
            blocks.append(current)
            current = []

    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            close()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped or stripped.startswith("#"):
            close()
            continue
        if _LIST_ITEM.match(line):
            close()
        current.append(index)
    close()

    uncited = 0
    for block in blocks:
        joined = " ".join(lines[i] for i in block).strip()
        if skip or joined.endswith(":") or "[^" in joined or _EMPHASIS_HEADING.match(joined):
            continue
        uncited += 1
        lines[block[-1]] = lines[block[-1]].rstrip() + UNCITED_MARK
    return "\n".join(lines), uncited
