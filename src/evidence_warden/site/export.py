"""The site's data as static JSON files (spec: docs/specs/m7-ui-deploy.md, scope 1).

The pages change only when the database is loaded again, so the web page reads them as files:
reading works while the API and the database sleep. Only published sentences are exported, and
model-written text loses its links and HTML, as in the Markdown pages (render.py).
"""

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from evidence_warden.db.models import File, Repo
from evidence_warden.evals.results import CATALOGUE, SUITES, Results, Spec, show
from evidence_warden.index.files import split_lines
from evidence_warden.render import (
    Cite,
    RenderClaim,
    RenderPage,
    RenderRepo,
    blob_url,
    load_pages,
    one_line,
)

DEFAULT_OUT = Path("ui/public/data")
MAX_CITED_LINES = 60
UNCHECKED = "unchecked"

EXAMPLES_PER_REPO = 3
EXAMPLE_CHARS = range(60, 150)
EXAMPLE_LINES = range(4, 13)
"""A sentence for the home page is short, and so is the code that proves it."""


@dataclass(frozen=True)
class SiteRepo:
    repo: RenderRepo
    ref: str | None
    indexed: str
    """The day the repository was indexed."""
    pages: Sequence[RenderPage]
    files: Mapping[str, str]
    """The text of every cited file, after redaction."""


def label_of(claim: RenderClaim) -> str:
    return claim.status or UNCHECKED


def page_json(site: SiteRepo, page: RenderPage) -> dict[str, Any]:
    numbers: dict[Cite, int] = {}
    sections: dict[str, list[dict[str, Any]]] = {}
    claims = sorted((c for c in page.claims if c.published), key=lambda c: c.position)
    for claim in claims:
        cites = [numbers.setdefault(cite, len(numbers) + 1) for cite in claim.citations]
        sections.setdefault(claim.section, []).append(
            {
                "id": f"s{claim.position}",
                "text": one_line(claim.text),
                "label": label_of(claim),
                "reason": one_line(claim.reason) if claim.reason else None,
                "cites": list(dict.fromkeys(cites)),
            }
        )
    return {
        "repo": site.repo.name,
        "commit": site.repo.commit,
        "slug": page.slug,
        "title": one_line(page.title),
        "kind": page.kind,
        "writer": page.writer_model,
        "verifiers": sorted({c.verifier_model for c in claims if c.verifier_model}),
        "sections": [{"heading": one_line(h), "sentences": s} for h, s in sections.items()],
        "cites": [{"n": n, **_cite_json(site, cite)} for cite, n in numbers.items()],
    }


def _cite_json(site: SiteRepo, cite: Cite) -> dict[str, Any]:
    path, start, end = cite
    lines = split_lines(site.files[path])[start - 1 : end]
    return {
        "path": path,
        "start": start,
        "end": end,
        "url": blob_url(site.repo.url, site.repo.commit, path, start, end),
        "lines": lines[:MAX_CITED_LINES],
        "omitted": max(0, len(lines) - MAX_CITED_LINES),
    }


def _labels(claims: Sequence[RenderClaim]) -> dict[str, int]:
    return dict(Counter(label_of(c) for c in claims if c.published))


def index_json(sites: Sequence[SiteRepo]) -> dict[str, Any]:
    return {
        "repos": [
            {
                "name": site.repo.name,
                "url": site.repo.url,
                "commit": site.repo.commit,
                "ref": site.ref,
                "indexed": site.indexed,
                "labels": _labels([c for p in site.pages for c in p.claims]),
                "pages": [
                    {
                        "slug": page.slug,
                        "title": one_line(page.title),
                        "kind": page.kind,
                        "labels": _labels(page.claims),
                    }
                    for page in sorted(site.pages, key=lambda p: (p.position, p.slug))
                ],
            }
            for site in sites
        ],
        "examples": examples(sites),
    }


def examples(sites: Sequence[SiteRepo]) -> list[dict[str, Any]]:
    """Confirmed sentences for the home page, one repository after the other.

    Each has a single citation, whose lines fit under the sentence, and comes from its own page.
    """
    per_repo = []
    for site in sites:
        found = []
        for page in sorted(site.pages, key=lambda p: (p.position, p.slug)):
            fitting = (c for c in page.claims if _is_example(c))
            claim = min(fitting, key=lambda c: c.position, default=None)
            if claim is not None:
                found.append(
                    {
                        "repo": site.repo.name,
                        "slug": page.slug,
                        "id": f"s{claim.position}",
                        "page": one_line(page.title),
                        "text": one_line(claim.text),
                        "reason": one_line(claim.reason or ""),
                        "cite": _cite_json(site, claim.citations[0]),
                    }
                )
        per_repo.append(found[:EXAMPLES_PER_REPO])
    return [repo[i] for i in range(EXAMPLES_PER_REPO) for repo in per_repo if i < len(repo)]


def _is_example(claim: RenderClaim) -> bool:
    if not claim.published or claim.status != "confirmed" or len(claim.citations) != 1:
        return False
    [(path, start, end)] = claim.citations
    return (
        path.endswith(".py")
        and end - start + 1 in EXAMPLE_LINES
        and len(claim.text) in EXAMPLE_CHARS
        and "`" in claim.text
    )


def results_json(results: Results) -> dict[str, Any]:
    """The published numbers as they are shown: the wording and the format of results.py."""
    found = {(m.suite, m.name, m.repo): m for r in results.values() for m in r.metrics}
    repos = sorted({m.repo for r in results.values() for m in r.metrics if m.repo})
    suites = []
    for suite, title in SUITES.items():
        rows = []
        for spec in (s for s in CATALOGUE if s.suite == suite):
            overall = found.get((suite, spec.name, None))
            if overall is None:
                continue
            interval = None
            if overall.low is not None and overall.high is not None and overall.low < overall.high:
                interval = [show(overall.low, spec.unit), show(overall.high, spec.unit)]
            by_repo = {
                repo: show(m.value, spec.unit)
                for repo in repos
                if (m := found.get((suite, spec.name, repo))) is not None
            }
            rows.append(
                {
                    "name": spec.name,
                    "label": spec.label,
                    "headline": spec.headline,
                    "value": show(overall.value, spec.unit),
                    "interval": interval,
                    "n": overall.n,
                    "goal": _goal_json(spec, overall.value),
                    "repos": by_repo,
                }
            )
        if rows:
            date = results[suite].date
            suites.append({"name": suite, "title": title, "date": date, "rows": rows})
    return {"suites": suites}


def _goal_json(spec: Spec, value: float) -> dict[str, Any] | None:
    if spec.goal is None:
        return None
    return {
        "at_least": spec.goal.at_least,
        "value": show(spec.goal.value, spec.unit),
        "met": spec.goal.met(value),
    }


# -- the database ----------------------------------------------------------------------------------


def load_site_repos(engine: Engine, names: Sequence[str] | None = None) -> list[SiteRepo]:
    """Every repository that has pages (or `names`), in the order they were indexed."""
    with Session(engine) as session:
        rows = session.scalars(select(Repo).order_by(Repo.id)).all()
        sites = []
        for row in rows:
            if names and row.name not in names:
                continue
            repo, pages = load_pages(engine, row.name)
            if not pages:
                continue
            cited = {
                cite[0] for p in pages for c in p.claims if c.published for cite in c.citations
            }
            files = session.execute(
                select(File.path, File.content).where(File.repo_id == row.id, File.path.in_(cited))
            )
            sites.append(
                SiteRepo(
                    repo,
                    row.ref,
                    row.indexed_at.date().isoformat(),
                    pages,
                    {f.path: f.content for f in files},
                )
            )
        return sites


def write_site(sites: Sequence[SiteRepo], results: Results, out: Path = DEFAULT_OUT) -> list[Path]:
    """Write the JSON files, replacing the ones of an earlier export."""
    for old in out.glob("**/*.json"):
        old.unlink()
    written = [
        _write(out / "index.json", index_json(sites)),
        _write(out / "results.json", results_json(results)),
    ]
    for site in sites:
        folder = out.joinpath(*site.repo.name.split("/"))
        written += [_write(folder / f"{p.slug}.json", page_json(site, p)) for p in site.pages]
    return written


def _write(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
    return path
