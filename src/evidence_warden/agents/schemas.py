"""Structured outputs of the planner and the writer (spec: docs/specs/m2-write.md).

The schemas avoid features that some providers' structured outputs reject: every field is
required, extra fields are forbidden, there are no numeric or length constraints (the code
checks those), and nothing is nullable. An empty list stands for "none".
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

PageKind = Literal[
    "overview", "architecture", "module", "flow", "configuration", "extension", "testing"
]
ClaimKind = Literal["purpose", "behavior", "structure", "configuration", "usage"]

PAGE_KINDS: tuple[PageKind, ...] = (
    "overview",
    "architecture",
    "module",
    "flow",
    "configuration",
    "extension",
    "testing",
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PlannedPage(_Strict):
    kind: PageKind
    title: str
    focus: str
    """One sentence: what the page must explain."""
    paths: list[str]
    """Module pages: the files or directories the page covers."""
    symbols: list[str]
    """Flow pages: qualified names of the entry functions or methods."""


class PagePlan(_Strict):
    pages: list[PlannedPage]


class Citation(_Strict):
    path: str
    start: int
    end: int


class DraftClaim(_Strict):
    text: str
    kind: ClaimKind
    citations: list[Citation]


class Section(_Strict):
    heading: str
    claims: list[DraftClaim]


class RepairedClaim(_Strict):
    id: str
    text: str
    kind: ClaimKind
    citations: list[Citation]


class WriterOutput(_Strict):
    """What the writer returns, for a draft and for a repair alike.

    A draft fills `title` and `sections`; a repair fills `repaired` and `dropped`. One schema for
    both keeps the request prefix identical (the provider sends the output schema ahead of the
    prompt), so repair rounds read the draft's cached repository data.
    """

    title: str
    sections: list[Section]
    repaired: list[RepairedClaim]
    dropped: list[str]
    """Ids of claims the excerpts cannot support."""
