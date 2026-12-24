"""Structured outputs of the agents, the alterers and the judge (specs: m2-write, m3-verify,
m5-evals).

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
Label = Literal["confirmed", "plausible", "unverifiable", "contradicted"]

PAGE_KINDS: tuple[PageKind, ...] = (
    "overview",
    "architecture",
    "module",
    "flow",
    "configuration",
    "extension",
    "testing",
)

LABELS: tuple[Label, ...] = ("confirmed", "plausible", "unverifiable", "contradicted")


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


class ClaimLabel(_Strict):
    id: str
    """The claim's id within the batch: `c1`, `c2`, …"""
    label: Label
    reason: str
    """One sentence naming the lines that decide."""


class VerifierOutput(_Strict):
    labels: list[ClaimLabel]


class AlteredClaim(_Strict):
    text: str
    """The claim with exactly one checkable detail made false."""
    change: str
    """What was changed, for the record; never shown to the labeller."""


# -- m5-evals: the rewriter and the judge ---------------------------------------------------------

Correctness = Literal["correct", "partly", "wrong"]
Groundedness = Literal["supported", "partly", "unsupported"]

CORRECTNESS: tuple[Correctness, ...] = ("correct", "partly", "wrong")
GROUNDEDNESS: tuple[Groundedness, ...] = ("supported", "partly", "unsupported")


class RewrittenClaim(_Strict):
    id: str
    text: str


class RewriterOutput(_Strict):
    rewritten: list[RewrittenClaim]
    dropped: list[str]
    """Ids of claims whose cited lines support no useful sentence."""


class JudgeOutput(_Strict):
    correctness: Correctness
    correctness_reason: str
    groundedness: Groundedness
    groundedness_reason: str


class AlteredAnswer(_Strict):
    answer: str
    """The answer with one fact made false."""
    change: str
    """What was changed, for the record; never shown to the labeller or the judge."""
