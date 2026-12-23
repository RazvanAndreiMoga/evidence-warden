"""`warden calibration label`: the owner labels the calibration set in the terminal
(spec: m3-verify, scope 10).

One claim at a time, with the code the verifier sees, cited lines marked. Each label is saved at
once. The labeller never shows an item's origin, the change, its source claim or any verifier
label, so the owner labels blind.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console
from rich.markup import escape

from evidence_warden.agents.context import GAP, RepoView, merge_ranges
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import LABELS, Citation
from evidence_warden.agents.verifier import citation_ranges
from evidence_warden.calibration.dataset import HumanLabel, Item, append_label, read_labels
from evidence_warden.render import blob_url

KEYS = {str(n): label for n, label in enumerate(LABELS, 1)}
QUIT_KEYS = frozenset({"q", "Q", "\x03", "\x1b"})
HELP = (
    "[1] confirmed  [2] plausible  [3] unverifiable  [4] contradicted   "
    "[n] note  [b] back  [s] skip  [?] definitions  [q] quit"
)


def gap_mark(console: Console) -> str:
    """`⋮`, or `...` on a terminal whose encoding cannot show it (Windows code pages)."""
    try:
        GAP.encode(console.encoding or "utf-8")
    except (UnicodeEncodeError, LookupError):
        return "..."
    return GAP


def show_citation(out: Console, view: RepoView, cite: Citation, title: str = "") -> None:
    """The cited lines, marked, in the code the verifier (or the judge) sees around them."""
    gap = gap_mark(out)
    lines = view.files.get(cite.path, [])
    url = blob_url(view.url, view.commit, cite.path, cite.start, cite.end)
    where = f"line {cite.start}" if cite.start == cite.end else f"lines {cite.start}-{cite.end}"
    out.print()
    out.print(
        f"{escape(title)}{': ' if title else ''}[cyan]{escape(cite.path)}[/cyan] {where}  "
        f"{escape(url)}"
    )
    width = len(str(len(lines)))
    cursor = 1
    for start, end in merge_ranges(citation_ranges(view, cite)):
        if start > cursor:
            out.print(f"  {gap}")
        for number in range(start, end + 1):
            text = escape(lines[number - 1].rstrip())
            if cite.start <= number <= cite.end:
                out.print(f"[bold]> {number:>{width}}| {text}[/bold]")
            else:
                out.print(f"[dim]  {number:>{width}}| {text}[/dim]")
        cursor = end + 1
    if cursor <= len(lines):
        out.print(f"  {gap}")


def label_definitions() -> str:
    """The same definitions the verifier reads (verifier.md, section `labels`)."""
    return load_prompt("verifier").section("labels")


@dataclass
class Labeller:
    items: Sequence[Item]
    views: dict[str, RepoView]
    path: Path
    console: Console
    read_key: Callable[[], str]
    read_line: Callable[[str], str]
    definitions: str = field(default_factory=label_definitions)

    def run(self) -> int:
        """Label until every item has a label or the owner quits; returns how many have one."""
        labels = read_labels(self.path)
        index = self._next(labels, -1)
        note = ""
        while index is not None:
            item = self.items[index]
            self.show(index, labels.get(item.id), note)
            key = self.read_key()
            if key in KEYS:
                labels[item.id] = append_label(self.path, item.id, KEYS[key], note)
                note = ""
                index = self._next(labels, index)
            elif key in ("n", "N"):
                note = self.read_line("note: ").strip()
            elif key in ("b", "B"):
                index, note = max(0, index - 1), ""
            elif key in ("s", "S"):
                index, note = self._skip(labels, index), ""
            elif key == "?":
                self.console.print(escape(self.definitions))
                self.read_key()
            elif key in QUIT_KEYS:
                break
        total = sum(item.id in labels for item in self.items)
        self.console.print(f"{total} of {len(self.items)} labelled; saved in {self.path}")
        return total

    def _next(self, labels: dict[str, HumanLabel], after: int) -> int | None:
        """The first unlabelled item after `after`, else the first unlabelled one before it."""
        order = [*range(after + 1, len(self.items)), *range(0, after + 1)]
        return next((i for i in order if self.items[i].id not in labels), None)

    def _skip(self, labels: dict[str, HumanLabel], index: int) -> int | None:
        if index + 1 < len(self.items):
            return index + 1
        return self._next(labels, index)

    def show(self, index: int, current: HumanLabel | None, note: str = "") -> None:
        item = self.items[index]
        view = self.views[item.repo]
        out = self.console
        out.rule(f"[{index + 1}/{len(self.items)}] {escape(item.repo)}")
        out.print(f"[bold]{escape(item.text)}[/bold]")
        for cite in item.citations:
            show_citation(out, view, cite)
        out.print()
        if current is not None:
            note_text = f" ({escape(current.note)})" if current.note else ""
            out.print(f"your label: [bold]{current.label}[/bold]{note_text}")
        if note:
            out.print(f"note for this claim: {escape(note)}")
        out.print(escape(HELP))
