"""Plan the pages of a repository (spec: docs/specs/m2-write.md, scope 1).

One structured `writer` call proposes pages from an outline of the repository; `normalise` then
makes the plan safe to execute: unknown paths and symbols are dropped, counts are capped, missing
required pages are added and slugs are made unique.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict

from evidence_warden import llm
from evidence_warden.agents.context import (
    RepoView,
    is_test_path,
    most_subclassed,
    page_files,
)
from evidence_warden.agents.messages import data_messages
from evidence_warden.agents.prompts import Prompt, load_prompt
from evidence_warden.agents.schemas import PAGE_KINDS, PageKind, PagePlan, PlannedPage
from evidence_warden.agents.structured import (
    CompleteFn,
    ModelChoice,
    RunSink,
    call_structured,
)

PLAN_MAX_TOKENS = 16_000

LIMITS: dict[PageKind, tuple[int, int]] = {
    "overview": (1, 1),
    "architecture": (1, 1),
    "module": (1, 10),
    "flow": (0, 3),
    "configuration": (0, 1),
    "extension": (0, 1),
    "testing": (1, 1),
}
SINGLETONS: frozenset[str] = frozenset(k for k, (_, most) in LIMITS.items() if most == 1)

OUTLINE_README_LINES = 80
OUTLINE_NAMES_PER_FILE = 25
OUTLINE_MAX_CHARS = 60_000
OUTLINE_TOP = 15
MAX_SLUG = 60


class PageSpec(BaseModel):
    """A page as the writer executes it: a normalised planned page with its slug and position."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slug: str
    position: int
    kind: PageKind
    title: str
    focus: str
    paths: list[str]
    symbols: list[str]

    def planned(self) -> PlannedPage:
        return PlannedPage(
            kind=self.kind,
            title=self.title,
            focus=self.focus,
            paths=self.paths,
            symbols=self.symbols,
        )


# -- the outline the planner reads ---------------------------------------------------------------


def _is_private(part: str) -> bool:
    return part.startswith("_") and not (part.startswith("__") and part.endswith("__"))


def _public_first(names: Iterable[str]) -> list[str]:
    """Names in source order, with private ones (`_x`, `_Cls.x`) moved to the end."""
    ordered = list(dict.fromkeys(names))
    return sorted(ordered, key=lambda q: any(_is_private(p) for p in q.split(".")[-2:]))


def repo_outline(view: RepoView) -> str:
    """What the planner sees: README, files with docstrings and names, call and class hubs."""
    out = [f"# {view.name} at commit {view.commit[:12]}"]

    readme = next(
        (p for p in sorted(view.files) if "/" not in p and p.lower().startswith("readme")), None
    )
    if readme is not None:
        out += ["", f"## {readme} (first {OUTLINE_README_LINES} lines)"]
        out += view.files[readme][:OUTLINE_README_LINES]

    out += ["", "## Source files (path, lines, module docstring, classes and functions)"]
    names_by_path: dict[str, list[str]] = defaultdict(list)
    for symbol in sorted(view.symbols.values(), key=lambda s: (s.path, s.start_line)):
        if symbol.kind != "module" and "<" not in symbol.qualname:
            names_by_path[symbol.path].append(symbol.qualname)
    for path in view.source_paths():
        parsed = view.parsed(path)
        doc = (parsed.symbols[0].docstring or "").split("\n")[0] if parsed else ""
        out.append(f"- {path} ({len(view.files[path])} lines){': ' + doc if doc else ''}")
        names = _public_first(_outline_names(view, path, names_by_path[path]))
        shown = names[:OUTLINE_NAMES_PER_FILE]
        if shown:
            more = len(names) - len(shown)
            out.append("    " + ", ".join(shown) + (f", and {more} more" if more else ""))

    tests = sorted(p for p in view.files if is_test_path(p))
    if tests:
        dirs = Counter(str(PurePosixPath(p).parent) for p in tests)
        out += ["", "## Test files"]
        out += [f"- {d}/: {n} files" for d, n in sorted(dirs.items())]

    others = sorted(p for p in view.files if not p.endswith((".py", ".pyi")))
    if others:
        out += ["", "## Other files", ", ".join(others)]

    called = Counter(
        e.dst
        for e in view.edges
        if e.kind == "calls"
        and e.dst is not None
        and e.src in view.symbols
        and not is_test_path(view.symbols[e.src].path)
    )
    if called:
        out += ["", "## Most-called functions and classes (call sites outside tests)"]
        for sid, count in sorted(called.items(), key=lambda item: (-item[1], item[0]))[
            :OUTLINE_TOP
        ]:
            if sid in view.symbols:
                out.append(f"- {view.symbols[sid].qualname}: {count}")

    bases = most_subclassed(view, OUTLINE_TOP)
    if bases:
        out += ["", "## Most-subclassed classes"]
        counts = Counter(e.dst for e in view.edges if e.kind == "inherits")
        out += [f"- {b.qualname}: {counts[b.id]} subclasses" for b in bases]

    text = "\n".join(out)
    if len(text) > OUTLINE_MAX_CHARS:
        text = text[:OUTLINE_MAX_CHARS] + "\n[outline cut to fit]"
    return text


def _outline_names(view: RepoView, path: str, qualnames: list[str]) -> list[str]:
    """Classes, functions and methods, without functions nested in functions."""
    parsed = view.parsed(path)
    if parsed is None:
        return qualnames
    keep = set()
    for symbol in parsed.symbols[1:]:
        parent = parsed.symbols[symbol.parent] if symbol.parent is not None else None
        if parent is None or parent.kind == "module":
            keep.add(symbol.qualname)
        elif parent.kind == "class":
            grand = parsed.symbols[parent.parent] if parent.parent is not None else None
            if grand is not None and grand.kind == "module":
                keep.add(symbol.qualname)
    return [q for q in qualnames if q in keep]


# -- normalisation -------------------------------------------------------------------------------


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:MAX_SLUG].rstrip("-")


def _default(prompt: Prompt, kind: PageKind, **values: str) -> PlannedPage:
    """A required page the plan left out, worded by the planner prompt file."""
    title, _, focus = prompt.render(f"default_{kind}", **values).partition("\n")
    return PlannedPage(kind=kind, title=title.strip(), focus=focus.strip(), paths=[], symbols=[])


def _main_package(view: RepoView) -> tuple[str, str] | None:
    """(name, path) of the package or module with the most source lines."""
    sizes: Counter[str] = Counter()
    for path in view.source_paths():
        parts = PurePosixPath(path).parts
        start = 1 if parts[0] == "src" and len(parts) > 1 else 0
        top = "/".join(parts[: start + 1])
        sizes[top] += len(view.files[path])
    if not sizes:
        return None
    top, _ = max(sizes.items(), key=lambda item: (item[1], item[0]))
    return PurePosixPath(top).stem, top


def _resolve_symbol(name: str, qualnames: set[str], short: dict[str, list[str]]) -> str | None:
    """`name` as a known qualified name, or the one qualified name that ends with it."""
    if name in qualnames:
        return name
    candidates = short.get(name.rsplit(".", 1)[-1], [])
    matches = [q for q in candidates if q.endswith("." + name) or q == name]
    return matches[0] if len(matches) == 1 else None


def normalise(plan: PagePlan, view: RepoView, prompt: Prompt | None = None) -> list[PageSpec]:
    prompt = prompt or load_prompt("planner")
    qualnames = {s.qualname for s in view.symbols.values() if s.kind != "module"}
    short: dict[str, list[str]] = defaultdict(list)
    for q in qualnames:
        short[q.rsplit(".", 1)[-1]].append(q)

    by_kind: dict[str, list[PlannedPage]] = defaultdict(list)
    for page in plan.pages:
        if page.kind == "module":
            paths = [
                p
                for p in dict.fromkeys(x.strip().removeprefix("./").rstrip("/") for x in page.paths)
                if p and any(not is_test_path(f) for f in page_files(view, [p]))
            ]
            if not paths:
                continue
            page = page.model_copy(update={"paths": paths, "symbols": []})
        elif page.kind == "flow":
            symbols = [
                q
                for q in dict.fromkeys(
                    _resolve_symbol(s.strip(), qualnames, short) for s in page.symbols
                )
                if q is not None
            ]
            if not symbols:
                continue
            page = page.model_copy(update={"paths": [], "symbols": symbols})
        else:
            page = page.model_copy(update={"paths": [], "symbols": []})
        by_kind[page.kind].append(page)

    if not by_kind["module"]:
        main = _main_package(view)
        if main is not None:
            by_kind["module"].append(
                _default(prompt, "module", name=main[0]).model_copy(update={"paths": [main[1]]})
            )
    required: tuple[PageKind, ...] = ("overview", "architecture", "testing")
    for kind in required:
        if not by_kind[kind]:
            by_kind[kind].append(_default(prompt, kind))

    ordered = [p for kind in PAGE_KINDS for p in by_kind[kind][: LIMITS[kind][1]]]
    taken: set[str] = set()
    specs = []
    for position, page in enumerate(ordered):
        base = page.kind if page.kind in SINGLETONS else (slugify(page.title) or page.kind)
        slug, n = base, 2
        while slug in taken or (slug in SINGLETONS and page.kind != slug):
            slug, n = f"{base}-{n}", n + 1
        taken.add(slug)
        specs.append(PageSpec(slug=slug, position=position, **page.model_dump()))
    return specs


# -- the call ------------------------------------------------------------------------------------


def plan_pages(
    view: RepoView,
    *,
    choice: ModelChoice,
    sink: RunSink,
    complete: CompleteFn = llm.complete,
) -> tuple[list[PageSpec], str]:
    """The normalised plan and the planner prompt's version."""
    prompt = load_prompt("planner")
    messages = data_messages(
        prompt.section("system"),
        repo_outline(view),
        source=f"{view.name}@{view.commit[:12]}",
        task=prompt.render("task", repo=view.name, commit=view.commit[:12]),
        cache=False,
    )
    plan = call_structured(
        PagePlan,
        messages,
        choice=choice,
        kind="plan",
        prompt_version=prompt.version,
        page_slug=None,
        sink=sink,
        max_tokens=PLAN_MAX_TOKENS,
        complete=complete,
    )
    return normalise(plan, view, prompt), prompt.version
