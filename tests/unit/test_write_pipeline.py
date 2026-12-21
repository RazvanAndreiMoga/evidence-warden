"""C5 (continued): the plan → pages flow, with a fake model and an in-memory store."""

import json
import threading
from collections.abc import Mapping, Sequence
from typing import Any

import litellm
import pytest

from evidence_warden.agents.pipeline import WriteError, write_repository
from evidence_warden.agents.structured import ModelChoice
from support.demo_repo import demo_view
from support.memory_store import MemoryWriteStore

VIEW = demo_view()
CHOICE = ModelChoice("cheap", "test/model", "low")


def planned(kind: str, title: str, *paths: str) -> dict[str, Any]:
    return {"kind": kind, "title": title, "focus": "F.", "paths": list(paths), "symbols": []}


PLAN = json.dumps(
    {
        "pages": [
            planned("overview", "Overview"),
            planned("architecture", "Architecture"),
            planned("module", "Core", "src/demo/core.py"),
            planned("module", "Plug-ins", "src/demo/plugins.py"),
            planned("testing", "Testing"),
        ]
    }
)
DRAFT = json.dumps(
    {
        "title": "A page",
        "sections": [
            {
                "heading": "Loading",
                "claims": [
                    {
                        "text": "`load` returns the result of `Loader.run`.",
                        "kind": "behavior",
                        "citations": [{"path": "src/demo/core.py", "start": 20, "end": 22}],
                    }
                ],
            }
        ],
        "repaired": [],
        "dropped": [],
    }
)


class FakeModel:
    """Plans with PLAN and drafts every page with DRAFT; fails pages whose title is in `fail`."""

    def __init__(self, fail: Sequence[str] = ()) -> None:
        self.fail = set(fail)
        self.schemas: list[str] = []
        self.lock = threading.Lock()

    def __call__(
        self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any
    ) -> litellm.ModelResponse:
        name = params["response_format"]["json_schema"]["name"]
        task = messages[-1]["content"][-1]["text"]
        with self.lock:
            self.schemas.append(name)
        if name == "WriterOutput" and any(f'"{title}"' in task for title in self.fail):
            raise RuntimeError("provider exploded")
        content = PLAN if name == "PagePlan" else DRAFT
        response = litellm.ModelResponse(
            choices=[{"index": 0, "message": {"role": "assistant", "content": content}}]
        )
        response._hidden_params["response_cost"] = 0.25
        return response


def test_a_full_write_plans_writes_every_page_and_prunes_old_ones() -> None:
    store = MemoryWriteStore()
    store.pages["old-page"] = ("earlier", None)  # type: ignore[assignment]
    model = FakeModel()
    report = write_repository(VIEW, choice=CHOICE, store=store, complete=model, concurrency=3)
    slugs = ["overview", "architecture", "core", "plug-ins", "testing"]
    assert [o.spec.slug for o in report.outcomes] == slugs
    assert report.failed() == []
    assert model.schemas.count("PagePlan") == 1
    assert model.schemas.count("WriterOutput") == 5
    assert sorted(store.pages) == sorted(slugs)
    assert store.pruned == ["old-page"]
    assert [write for write, _, _ in store.plans] == [report.write_id]
    assert {write for write, _ in store.runs} == {report.write_id}
    assert report.cost_usd() == pytest.approx(6 * 0.25)
    assert report.cost_usd("core") == pytest.approx(0.25)


def test_a_failing_page_is_reported_and_the_others_continue() -> None:
    store = MemoryWriteStore()
    report = write_repository(VIEW, choice=CHOICE, store=store, complete=FakeModel(fail=["Core"]))
    (failed,) = report.failed()
    assert failed.spec.slug == "core"
    assert failed.error == "RuntimeError: provider exploded"
    assert "core" not in store.pages
    assert len(store.pages) == 4
    failed_runs = [r for _, r in store.runs if r.page_slug == "core"]
    assert [r.ok for r in failed_runs] == [False]  # the failed call is on record


def test_plan_only_stores_the_plan_and_writes_nothing() -> None:
    store = MemoryWriteStore()
    model = FakeModel()
    report = write_repository(VIEW, choice=CHOICE, store=store, complete=model, plan_only=True)
    assert model.schemas == ["PagePlan"]
    assert len(report.specs) == 5
    assert report.outcomes == []
    assert store.pages == {}
    assert store.pruned == []


def test_pages_reuse_the_latest_plan_without_planning_again() -> None:
    store = MemoryWriteStore()
    write_repository(VIEW, choice=CHOICE, store=store, complete=FakeModel(), plan_only=True)
    model = FakeModel()
    report = write_repository(
        VIEW, choice=CHOICE, store=store, complete=model, pages=["testing", "core"]
    )
    assert model.schemas == ["WriterOutput", "WriterOutput"]
    assert [o.spec.slug for o in report.outcomes] == ["core", "testing"]
    assert store.pruned == []


def test_unknown_slugs_fail_before_any_model_call() -> None:
    store = MemoryWriteStore()
    write_repository(VIEW, choice=CHOICE, store=store, complete=FakeModel(), plan_only=True)
    model = FakeModel()
    with pytest.raises(WriteError, match="unknown page slug"):
        write_repository(VIEW, choice=CHOICE, store=store, complete=model, pages=["nope"])
    assert model.schemas == []


def test_pages_without_a_stored_plan_fail_before_any_model_call() -> None:
    model = FakeModel()
    with pytest.raises(WriteError, match="no stored plan"):
        write_repository(
            VIEW, choice=CHOICE, store=MemoryWriteStore(), complete=model, pages=["core"]
        )
    assert model.schemas == []
