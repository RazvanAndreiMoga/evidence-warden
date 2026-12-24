"""Write one page (spec: docs/specs/m2-write.md, scope 2-6).

The page graph is gather → draft → check → (repair → check, at most twice) → save. Each node is a
plain method that takes the state and returns an update, so it can be tested on its own.
"""

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from evidence_warden import llm
from evidence_warden.agents.context import BUDGET_CHARS, RepoView, SearchFn, gather
from evidence_warden.agents.messages import data_messages
from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import (
    Citation,
    DraftClaim,
    RepairedClaim,
    Section,
    WriterOutput,
)
from evidence_warden.agents.structured import CompleteFn, ModelChoice, RunSink, call_structured
from evidence_warden.guard.citations import LOCATION_CHECKS, CheckError, CheckResult, check_claim

DRAFT_MAX_TOKENS = 32_000
REPAIR_MAX_TOKENS = 16_000
MAX_REPAIR_ROUNDS = 2
MAX_CLAIMS = 30
FAILURE_EXAMPLES = 5
"""Failing draft claims kept in the page stats, to show what goes wrong."""


class EmptyContextError(RuntimeError):
    """The page's context pack is empty: there is nothing the writer could cite."""


@dataclass(frozen=True)
class ClaimState:
    id: str
    """`c1`, `c2`, … in draft order; repair rounds refer to claims by it."""
    section: str
    position: int
    text: str
    kind: str
    citations: tuple[Citation, ...]
    errors: tuple[CheckError, ...] = ()
    checked: bool = False
    repair_round: int = 0
    """0 if the claim passed at draft; otherwise the last round that changed it."""
    dropped: bool = False

    @property
    def valid(self) -> bool:
        return self.checked and not self.errors and not self.dropped

    @property
    def location_valid(self) -> bool:
        return self.checked and not any(e.check in LOCATION_CHECKS for e in self.errors)


@dataclass(frozen=True)
class PageResult:
    spec: PageSpec
    title: str
    claims: tuple[ClaimState, ...]
    """Every claim that was not dropped, valid or not, in page order."""
    stats: dict[str, Any]
    prompt_version: str

    def published(self) -> list[ClaimState]:
        return [c for c in self.claims if c.valid]


def cut_claims(sections: Sequence[Section], limit: int) -> list[tuple[str, DraftClaim]]:
    """The draft's claims as (heading, claim) in page order, at most `limit` of them.

    A draft past the limit loses claims from the end of each section in turn, not from the end of
    the page: every section keeps its first claims, so no part of the page's focus disappears.
    """
    ranked = [
        (rank, s, claim) for s, sec in enumerate(sections) for rank, claim in enumerate(sec.claims)
    ]
    kept = {(s, rank) for rank, s, _ in sorted(ranked, key=lambda r: (r[0], r[1]))[:limit]}
    return [(sections[s].heading, claim) for rank, s, claim in ranked if (s, rank) in kept]


class PageState(TypedDict, total=False):
    spec: PageSpec
    data: str
    title: str
    claims: list[ClaimState]
    round: int
    stats: dict[str, Any]
    result: PageResult


Saver = Callable[[PageResult], None]


def format_failures(claims: Sequence[ClaimState]) -> str:
    """The failing claims as the repair prompt shows them."""
    blocks = []
    for claim in claims:
        cites = "; ".join(f"{c.path} lines {c.start}-{c.end}" for c in claim.citations) or "none"
        reasons = "\n".join(f"  - {r}" for r in CheckResult(claim.errors).reasons())
        blocks.append(
            f"id: {claim.id}\nsection: {claim.section}\nkind: {claim.kind}\n"
            f"text: {claim.text}\ncitations: {cites}\nfailed:\n{reasons}"
        )
    return "\n\n".join(blocks)


def apply_repairs(
    claims: Sequence[ClaimState],
    repaired: Sequence[RepairedClaim],
    dropped: Sequence[str],
    round_: int,
) -> list[ClaimState]:
    """Replace or drop each failing claim the writer answered; other claims are unchanged."""
    fixes = {fix.id: fix for fix in repaired}
    drops = set(dropped)
    out = []
    for claim in claims:
        if claim.valid or claim.dropped:
            out.append(claim)
        elif claim.id in fixes:
            fix = fixes[claim.id]
            out.append(
                replace(
                    claim,
                    text=fix.text,
                    kind=fix.kind,
                    citations=tuple(fix.citations),
                    errors=(),
                    checked=False,
                    repair_round=round_,
                )
            )
        elif claim.id in drops:
            out.append(replace(claim, dropped=True, repair_round=round_))
        else:
            out.append(replace(claim, repair_round=round_))
    return out


@dataclass
class PageWriter:
    view: RepoView
    choice: ModelChoice
    sink: RunSink
    search: SearchFn | None = None
    complete: CompleteFn = llm.complete
    save_page: Saver | None = None
    budget: int = BUDGET_CHARS
    max_rounds: int = MAX_REPAIR_ROUNDS
    prompt_version: str = field(init=False)

    def __post_init__(self) -> None:
        self.prompt = load_prompt("writer")
        self.prompt_version = self.prompt.version

    # -- nodes ------------------------------------------------------------------------------------

    def gather(self, state: PageState) -> PageState:
        pack = gather(self.view, state["spec"].planned(), search=self.search, budget=self.budget)
        if not pack.paths():
            raise EmptyContextError(f"no excerpts found for {state['spec'].slug!r}")
        return {
            "data": pack.text(),
            "stats": {"pack_chars": pack.size, "pack_files": len(pack.paths())},
        }

    def _messages(self, spec: PageSpec, data: str, task: str) -> list[dict[str, Any]]:
        return data_messages(
            self.prompt.section("system"),
            data,
            source=f"{self.view.name}@{self.view.commit[:12]}",
            task=task,
            cache=True,
        )

    def draft(self, state: PageState) -> PageState:
        spec = state["spec"]
        task = self.prompt.render(
            "draft",
            kind=spec.kind,
            title=spec.title,
            repo=self.view.name,
            commit=self.view.commit[:12],
            focus=spec.focus,
            max_claims=MAX_CLAIMS,
        )
        draft = call_structured(
            WriterOutput,
            self._messages(spec, state["data"], task),
            choice=self.choice,
            kind="draft",
            prompt_version=self.prompt_version,
            page_slug=spec.slug,
            sink=self.sink,
            max_tokens=DRAFT_MAX_TOKENS,
            complete=self.complete,
        )
        kept = cut_claims(draft.sections, MAX_CLAIMS)
        claims = [
            ClaimState(
                id=f"c{n}",
                section=heading.strip(),
                position=n - 1,
                text=claim.text.strip(),
                kind=claim.kind,
                citations=tuple(claim.citations),
            )
            for n, (heading, claim) in enumerate(kept, start=1)
        ]
        stats = dict(state.get("stats", {}))
        stats["claims_drafted"] = len(claims)
        stats["over_limit"] = sum(len(s.claims) for s in draft.sections) - len(claims)
        return {
            "title": draft.title.strip() or spec.title,
            "claims": claims,
            "round": 0,
            "stats": stats,
        }

    def check(self, state: PageState) -> PageState:
        claims = [
            claim
            if claim.dropped or claim.checked
            else replace(
                claim,
                errors=check_claim(
                    claim.text,
                    claim.citations,
                    self.view.files,
                    self.view.enclosing_names,
                    self.view.flagged,
                ).errors,
                checked=True,
            )
            for claim in state["claims"]
        ]
        stats = dict(state.get("stats", {}))
        if state["round"] == 0:
            stats["valid_location_at_draft"] = sum(c.location_valid for c in claims)
            stats["valid_at_draft"] = sum(c.valid for c in claims)
            stats["draft_failures"] = dict(
                sorted(Counter(e.check for c in claims for e in c.errors).items())
            )
            stats["draft_failure_examples"] = [
                {
                    "text": c.text,
                    "citations": [x.model_dump() for x in c.citations],
                    "errors": [e.as_json() for e in c.errors],
                }
                for c in claims
                if c.errors
            ][:FAILURE_EXAMPLES]
        else:
            stats["valid_after_round"] = [
                *stats.get("valid_after_round", []),
                sum(c.valid for c in claims),
            ]
        return {"claims": claims, "stats": stats}

    def route(self, state: PageState) -> str:
        failing = any(not c.valid and not c.dropped for c in state["claims"])
        return "repair" if failing and state["round"] < self.max_rounds else "save"

    def repair(self, state: PageState) -> PageState:
        spec = state["spec"]
        round_ = state["round"] + 1
        failing = [c for c in state["claims"] if not c.valid and not c.dropped]
        task = self.prompt.render("repair", title=state["title"], failures=format_failures(failing))
        repairs = call_structured(
            WriterOutput,
            self._messages(spec, state["data"], task),
            choice=self.choice,
            kind="repair",
            prompt_version=self.prompt_version,
            page_slug=spec.slug,
            sink=self.sink,
            max_tokens=REPAIR_MAX_TOKENS,
            complete=self.complete,
        )
        claims = apply_repairs(state["claims"], repairs.repaired, repairs.dropped, round_)
        return {"claims": claims, "round": round_}

    def save(self, state: PageState) -> PageState:
        claims = tuple(c for c in state["claims"] if not c.dropped)
        stats = dict(state.get("stats", {}))
        stats["rounds"] = state["round"]
        stats["dropped"] = sum(c.dropped for c in state["claims"])
        stats["published"] = sum(c.valid for c in claims)
        stats["repaired"] = sum(c.valid and c.repair_round > 0 for c in claims)
        result = PageResult(state["spec"], state["title"], claims, stats, self.prompt_version)
        if self.save_page is not None:
            self.save_page(result)
        return {"result": result, "stats": stats}

    # -- graph ------------------------------------------------------------------------------------

    def graph(self) -> Any:
        g = StateGraph(PageState)
        g.add_node("gather", self.gather)
        g.add_node("draft", self.draft)
        g.add_node("check", self.check)
        g.add_node("repair", self.repair)
        g.add_node("save", self.save)
        g.add_edge(START, "gather")
        g.add_edge("gather", "draft")
        g.add_edge("draft", "check")
        g.add_conditional_edges("check", self.route, ["repair", "save"])
        g.add_edge("repair", "check")
        g.add_edge("save", END)
        return g.compile()

    def write(self, spec: PageSpec) -> PageResult:
        state = self.graph().invoke({"spec": spec})
        result = state["result"]
        if not isinstance(result, PageResult):
            raise TypeError("the page graph ended without a result")
        return result
