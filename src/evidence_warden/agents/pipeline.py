"""`warden write`: plan the pages, then write them in parallel (spec, scope 9).

The flow is a LangGraph graph: plan → one `page` node per planned page (fan-out, at most
`concurrency` at a time) → end. A failing page is reported and the others continue.
"""

import operator
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from evidence_warden import llm
from evidence_warden.agents.context import RepoView, SearchFn
from evidence_warden.agents.planner import PageSpec, plan_pages
from evidence_warden.agents.store import WriteStore
from evidence_warden.agents.structured import CompleteFn, ModelChoice, RunRecord
from evidence_warden.agents.writer import PageResult, PageWriter


class WriteError(RuntimeError):
    """The write cannot start (for example, an unknown page slug)."""


@dataclass(frozen=True)
class PageOutcome:
    spec: PageSpec
    result: PageResult | None
    error: str | None = None


@dataclass
class WriteReport:
    write_id: str
    repo: str
    commit: str
    specs: list[PageSpec]
    outcomes: list[PageOutcome] = field(default_factory=list)
    records: list[RunRecord] = field(default_factory=list)

    def cost_usd(self, slug: str | None = None) -> float:
        """The cost of one page's calls, or of the whole write when `slug` is None."""
        return sum(r.cost_usd for r in self.records if slug is None or r.page_slug == slug)

    def failed(self) -> list[PageOutcome]:
        return [o for o in self.outcomes if o.result is None]


class _WriteState(TypedDict, total=False):
    specs: list[PageSpec]
    spec: PageSpec
    """The input of one `page` node, sent by the fan-out."""
    outcomes: Annotated[list[PageOutcome], operator.add]


def write_repository(
    view: RepoView,
    *,
    choice: ModelChoice,
    store: WriteStore,
    search: SearchFn | None = None,
    pages: Sequence[str] | None = None,
    plan_only: bool = False,
    concurrency: int = 2,
    complete: CompleteFn = llm.complete,
    write_id: str | None = None,
) -> WriteReport:
    """Plan and write the repository's pages.

    With `pages`, the latest stored plan is reused and only those slugs are written; without,
    a new plan is made, and pages whose slugs left the plan are deleted at the end.
    """
    write_id = write_id or uuid.uuid4().hex
    report = WriteReport(write_id, view.name, view.commit, [])
    lock = threading.Lock()

    def sink(record: RunRecord) -> None:
        with lock:
            report.records.append(record)
        store.record_run(write_id, view.repo_id, record)

    specs = _stored_specs(store, view, pages) if pages is not None else None

    page_writer = PageWriter(
        view,
        choice,
        sink,
        search=search,
        complete=complete,
        save_page=lambda result: store.save_page(view.repo_id, write_id, result, choice),
    )

    def plan(state: _WriteState) -> _WriteState:
        if specs is not None:
            return {"specs": specs}
        planned, version = plan_pages(view, choice=choice, sink=sink, complete=complete)
        store.save_plan(view.repo_id, write_id, planned, version)
        return {"specs": planned}

    def fan_out(state: _WriteState) -> Any:
        if plan_only or not state["specs"]:
            return END
        return [Send("page", {"spec": spec}) for spec in state["specs"]]

    def page(state: _WriteState) -> _WriteState:
        spec = state["spec"]
        try:
            return {"outcomes": [PageOutcome(spec, page_writer.write(spec))]}
        except Exception as exc:  # one page failing must not stop the others (spec)
            return {"outcomes": [PageOutcome(spec, None, f"{type(exc).__name__}: {exc}")]}

    graph = StateGraph(_WriteState)
    graph.add_node("plan", plan)
    graph.add_node("page", page)
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", fan_out, ["page", END])
    graph.add_edge("page", END)
    state = graph.compile().invoke({}, config={"max_concurrency": max(1, concurrency)})

    report.specs = list(state["specs"])
    order = {spec.slug: spec.position for spec in report.specs}
    report.outcomes = sorted(state.get("outcomes", []), key=lambda o: order[o.spec.slug])
    if pages is None and not plan_only:
        store.prune_pages(view.repo_id, keep=order)
    return report


def _stored_specs(store: WriteStore, view: RepoView, pages: Sequence[str]) -> list[PageSpec]:
    plan = store.latest_plan(view.repo_id)
    if plan is None:
        raise WriteError(f"{view.name} has no stored plan: run `warden write` without --pages")
    known = {spec.slug for spec in plan}
    unknown = [slug for slug in pages if slug not in known]
    if unknown:
        raise WriteError(
            f"unknown page slug(s) {', '.join(unknown)}; the plan has {', '.join(sorted(known))}"
        )
    wanted = set(pages)
    return [spec for spec in plan if spec.slug in wanted]
