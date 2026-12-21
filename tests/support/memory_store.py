"""An in-memory WriteStore for tests of the write pipeline."""

from collections.abc import Iterable

from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.agents.writer import PageResult


class MemoryWriteStore:
    def __init__(self) -> None:
        self.runs: list[tuple[str, RunRecord]] = []
        self.plans: list[tuple[str, list[PageSpec], str]] = []
        self.pages: dict[str, tuple[str, PageResult]] = {}
        self.pruned: list[str] = []

    def record_run(self, write_id: str, repo_id: int | None, record: RunRecord) -> None:
        self.runs.append((write_id, record))

    def save_plan(
        self, repo_id: int | None, write_id: str, specs: list[PageSpec], prompt_version: str
    ) -> None:
        self.plans.append((write_id, specs, prompt_version))

    def latest_plan(self, repo_id: int | None) -> list[PageSpec] | None:
        return self.plans[-1][1] if self.plans else None

    def save_page(
        self, repo_id: int | None, write_id: str, result: PageResult, choice: ModelChoice
    ) -> None:
        self.pages[result.spec.slug] = (write_id, result)

    def prune_pages(self, repo_id: int | None, keep: Iterable[str]) -> int:
        kept = set(keep)
        gone = [slug for slug in self.pages if slug not in kept]
        for slug in gone:
            del self.pages[slug]
        self.pruned.extend(gone)
        return len(gone)
