"""`warden judge label`: the owner labels the judge set in the terminal (spec: m5-evals, scope 4).

Blind to the answer's origin. Two keys per answer, first `correctness`, then `groundedness`; the
pair is saved at once.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console
from rich.markup import escape

from evidence_warden.agents.context import RepoView
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import CORRECTNESS, GROUNDEDNESS
from evidence_warden.calibration.labeller import QUIT_KEYS, show_citation
from evidence_warden.evals.judge_set import (
    AnswerLabel,
    JudgeItem,
    append_answer_label,
    read_answer_labels,
)

OTHER_KEYS = "[n] note  [b] back  [s] skip  [?] definitions  [q] quit"


def _keys(names: Sequence[str]) -> str:
    return "  ".join(f"[{n}] {name}" for n, name in enumerate(names, 1))


@dataclass
class AnswerLabeller:
    items: Sequence[JudgeItem]
    views: dict[str, RepoView]
    path: Path
    console: Console
    read_key: Callable[[], str]
    read_line: Callable[[str], str]

    def run(self) -> int:
        """Label until every answer has both labels or the owner quits; returns how many do."""
        labels = read_answer_labels(self.path)
        index = self._next(labels, -1)
        note = correctness = ""
        while index is not None:
            item = self.items[index]
            names: Sequence[str] = GROUNDEDNESS if correctness else CORRECTNESS
            if not correctness:
                self.show(index, labels.get(item.id))
            step = "do the cited lines show it?" if correctness else "is it right?"
            self.console.print(
                f"\n[bold]{step}[/bold]  {escape(_keys(names))}   {escape(OTHER_KEYS)}"
            )
            key = self.read_key()
            choice = names[int(key) - 1] if key in {str(n + 1) for n in range(len(names))} else ""
            if choice and not correctness:
                correctness = choice
                self.console.print(f"  correctness: {choice}")
            elif choice:
                labels[item.id] = append_answer_label(self.path, item.id, correctness, choice, note)
                note = correctness = ""
                index = self._next(labels, index)
            elif key in ("n", "N"):
                note = self.read_line("note: ").strip()
            elif key in ("b", "B"):
                # Back from the second question returns to the first; from the first, one answer.
                index, note = (index if correctness else max(0, index - 1)), ""
                correctness = ""
            elif key in ("s", "S"):
                index = index + 1 if index + 1 < len(self.items) else self._next(labels, index)
                note = correctness = ""
            elif key == "?":
                prompt = load_prompt("judge")
                for name in ("correctness", "groundedness"):
                    self.console.print(f"[bold]{name}[/bold]\n{escape(prompt.section(name))}")
            elif key in QUIT_KEYS:
                break
        total = sum(item.id in labels for item in self.items)
        self.console.print(f"{total} of {len(self.items)} labelled; saved in {self.path}")
        return total

    def _next(self, labels: dict[str, AnswerLabel], after: int) -> int | None:
        order = [*range(after + 1, len(self.items)), *range(0, after + 1)]
        return next((i for i in order if self.items[i].id not in labels), None)

    def show(self, index: int, current: AnswerLabel | None) -> None:
        item = self.items[index]
        view = self.views[item.repo]
        out = self.console
        out.rule(f"[{index + 1}/{len(self.items)}] {escape(item.repo)}")
        for number, cite in enumerate(item.citations, 1):
            show_citation(out, view, cite, title=f"code {number}")
        out.rule("question")
        out.print(f"[bold]{escape(item.question)}[/bold]")
        out.rule("reference answer")
        out.print(escape(item.reference_answer))
        out.rule("the answer to label")
        out.print(escape(item.answer))
        if current is not None:
            note = f" ({escape(current.note)})" if current.note else ""
            out.print(
                f"\nyour labels: [bold]{current.correctness}, {current.groundedness}[/bold]{note}"
            )
