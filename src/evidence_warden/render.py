"""Render pages to Markdown with footnoted citations and badges (m2-write scope 7, m3-verify 7).

Only claims whose citations passed the checks are rendered, and never a claim the verifier found
contradicted. Each claim is followed by footnotes that link to the cited lines on GitHub at the
pinned commit (a citation used twice on a page shares one footnote), then by its verification
badge. Every page starts with a label saying it is AI-generated (EU AI Act, Article 50).
The footnotes are the only links: any link, image or HTML in the model's own words is removed.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from evidence_warden.db.models import Claim, Page
from evidence_warden.guard.markup import strip_links
from evidence_warden.index.search import find_repo

DEFAULT_OUT = Path("data/pages")

Cite = tuple[str, int, int]

BADGES: dict[str | None, str] = {
    "confirmed": "✅",
    "plausible": "🟡",
    "unverifiable": "⚪",
    None: "⏳",
}
LEGEND = (
    "✅ confirmed by the cited lines · 🟡 plausible: the cited lines show part of it · "
    "⚪ unverifiable from the cited lines · ⏳ not checked yet. "
    "Sentences the check found false are left out."
)


@dataclass(frozen=True)
class RenderClaim:
    section: str
    position: int
    text: str
    citations: tuple[Cite, ...]
    valid: bool
    status: str | None = None
    verifier_model: str | None = None
    reason: str | None = None

    @property
    def published(self) -> bool:
        return self.valid and self.status != "contradicted"


@dataclass(frozen=True)
class RenderPage:
    slug: str
    title: str
    kind: str
    position: int
    writer_model: str
    claims: tuple[RenderClaim, ...]


@dataclass(frozen=True)
class RenderRepo:
    name: str
    url: str
    commit: str


def blob_url(repo_url: str, commit: str, path: str, start: int, end: int) -> str:
    base = repo_url.removesuffix(".git").rstrip("/")
    anchor = f"#L{start}" if start == end else f"#L{start}-L{end}"
    return f"{base}/blob/{commit}/{quote(path)}{anchor}"


def label(repo: RenderRepo, writer_model: str, verifier_models: Sequence[str] = ()) -> str:
    source = (
        f"> **AI-generated.** An AI model (`{writer_model}`) wrote this page from "
        f"[{repo.name}]({repo.url.removesuffix('.git')}) at commit `{repo.commit[:12]}`. "
    )
    if not verifier_models:
        return source + (
            "Each sentence links to the lines of code it is based on. The links were checked "
            "automatically; the sentences have not been reviewed by a person."
        )
    verifiers = ", ".join(f"`{m}`" for m in verifier_models)
    return source + (
        "Each sentence links to the lines of code it is based on, and a second AI model "
        f"({verifiers}) checked each sentence against those lines. The sentences have not been "
        f"reviewed by a person.\n>\n> {LEGEND}"
    )


def _verifier_models(claims: Sequence[RenderClaim]) -> list[str]:
    return sorted({c.verifier_model for c in claims if c.published and c.verifier_model})


def one_line(text: str) -> str:
    """Model-written text as one line, with nothing in it that a reader could click."""
    return re.sub(r"\s+", " ", strip_links(text)).strip()


def _line_label(cite: Cite) -> str:
    path, start, end = cite
    return f"{path} line {start}" if start == end else f"{path} lines {start}-{end}"


def render_page(repo: RenderRepo, page: RenderPage) -> str:
    verifiers = _verifier_models(page.claims)
    out = [f"# {one_line(page.title)}", "", label(repo, page.writer_model, verifiers)]
    footnotes: dict[Cite, int] = {}
    sections: dict[str, list[str]] = {}
    for claim in sorted(page.claims, key=lambda c: c.position):
        if not claim.published:
            continue
        refs = []
        for cite in claim.citations:
            number = footnotes.setdefault(cite, len(footnotes) + 1)
            refs.append(f"[^{number}]")
        badge = f" {BADGES[claim.status]}" if verifiers else ""
        sections.setdefault(claim.section, []).append(one_line(claim.text) + "".join(refs) + badge)
    for heading, sentences in sections.items():
        out += ["", f"## {one_line(heading)}", "", " ".join(sentences)]
    if footnotes:
        out.append("")
        for cite, number in footnotes.items():
            url = blob_url(repo.url, repo.commit, *cite)
            out.append(f"[^{number}]: [{_line_label(cite)}]({url})")
    return "\n".join(out) + "\n"


def render_index(repo: RenderRepo, pages: Sequence[RenderPage]) -> str:
    models = sorted({p.writer_model for p in pages}) or ["none"]
    verifiers = _verifier_models([c for p in pages for c in p.claims])
    out = [f"# {repo.name}", "", label(repo, ", ".join(models), verifiers), ""]
    for page in sorted(pages, key=lambda p: p.position):
        published = [c for c in page.claims if c.published]
        counts = f"{len(published)} claims"
        if verifiers:
            confirmed = sum(c.status == "confirmed" for c in published)
            counts += f", {confirmed} confirmed"
        out.append(f"- [{one_line(page.title)}]({page.slug}.md) ({page.kind}, {counts})")
    return "\n".join(out) + "\n"


def load_pages(engine: Engine, spec: str) -> tuple[RenderRepo, list[RenderPage]]:
    with Session(engine) as session:
        repo = find_repo(session, spec)
        rows = session.scalars(
            select(Page).where(Page.repo_id == repo.id).order_by(Page.position, Page.slug)
        ).all()
        pages = []
        for row in rows:
            claims = session.scalars(
                select(Claim).where(Claim.page_id == row.id).order_by(Claim.position)
            ).all()
            pages.append(
                RenderPage(
                    slug=row.slug,
                    title=row.title,
                    kind=row.kind,
                    position=row.position,
                    writer_model=row.writer_model,
                    claims=tuple(
                        RenderClaim(
                            section=c.section,
                            position=c.position,
                            text=c.text,
                            citations=tuple(
                                (str(x["path"]), int(x["start"]), int(x["end"]))
                                for x in c.citations
                            ),
                            valid=c.citation_valid,
                            status=c.status,
                            verifier_model=c.verifier_model,
                            reason=c.reason,
                        )
                        for c in claims
                    ),
                )
            )
        return RenderRepo(repo.name, repo.url, repo.commit_sha), pages


def write_pages(
    repo: RenderRepo, pages: Sequence[RenderPage], out: Path = DEFAULT_OUT
) -> list[Path]:
    """Write `<out>/<owner>/<name>/<slug>.md` and `index.md`, replacing earlier Markdown there."""
    folder = out.joinpath(*repo.name.split("/"))
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.md"):
        old.unlink()
    written = []
    for page in pages:
        path = folder / f"{page.slug}.md"
        path.write_text(render_page(repo, page), encoding="utf-8", newline="\n")
        written.append(path)
    index = folder / "index.md"
    index.write_text(render_index(repo, pages), encoding="utf-8", newline="\n")
    return [index, *written]
