"""C7: rendering pages to Markdown with footnoted citations."""

from dataclasses import replace
from pathlib import Path

from evidence_warden.render import (
    RenderClaim,
    RenderPage,
    RenderRepo,
    blob_url,
    render_index,
    render_page,
    write_pages,
)

SHA = "a565c2cc41599c48eabc6b7b7f5b826d43c5a6d7"  # pragma: allowlist secret
REPO = RenderRepo("theskumar/python-dotenv", "https://github.com/theskumar/python-dotenv", SHA)
MAIN = "src/dotenv/main.py"


def rc(
    position: int,
    text: str,
    *cites: tuple[str, int, int],
    section: str = "Loading",
    valid: bool = True,
) -> RenderClaim:
    return RenderClaim(section, position, text, tuple(cites), valid)


PAGE = RenderPage(
    slug="loading",
    title="Loading files",
    kind="module",
    position=2,
    writer_model="anthropic/claude-sonnet-5-5",
    claims=(
        rc(0, "`load_dotenv` reads a file.", (MAIN, 10, 14)),
        rc(1, "It can override variables.", (MAIN, 10, 14), (MAIN, 30, 30)),
        rc(2, "This claim failed its checks.", (MAIN, 99, 120), valid=False),
        rc(3, "The CLI wraps it.", ("src/dotenv/cli.py", 5, 9), section="Command line"),
    ),
)


def test_footnotes_link_to_github_at_the_commit_with_line_anchors() -> None:
    text = render_page(REPO, PAGE)
    base = f"https://github.com/theskumar/python-dotenv/blob/{SHA}"
    assert f"[^1]: [src/dotenv/main.py lines 10-14]({base}/src/dotenv/main.py#L10-L14)" in text
    assert f"[^2]: [src/dotenv/main.py line 30]({base}/src/dotenv/main.py#L30)" in text
    assert f"[^3]: [src/dotenv/cli.py lines 5-9]({base}/src/dotenv/cli.py#L5-L9)" in text


def test_a_repeated_citation_shares_its_footnote() -> None:
    text = render_page(REPO, PAGE)
    assert "`load_dotenv` reads a file.[^1] It can override variables.[^1][^2]" in text
    assert text.count("[^1]:") == 1


def test_invalid_claims_are_left_out() -> None:
    text = render_page(REPO, PAGE)
    assert "failed its checks" not in text
    assert "#L99" not in text


def test_the_ai_generated_label_comes_first_and_names_model_and_commit() -> None:
    lines = render_page(REPO, PAGE).split("\n")
    assert lines[0] == "# Loading files"
    assert lines[2].startswith("> **AI-generated.**")
    assert "`anthropic/claude-sonnet-5-5`" in lines[2]
    assert f"`{SHA[:12]}`" in lines[2]


def test_sections_keep_claim_order_and_drop_empty_ones() -> None:
    text = render_page(REPO, PAGE)
    assert text.index("## Loading") < text.index("## Command line")
    only_invalid = RenderPage(
        "x", "X", "module", 0, "m", (rc(0, "No.", (MAIN, 1, 2), valid=False),)
    )
    assert "##" not in render_page(REPO, only_invalid)


def test_claim_text_is_kept_on_one_line() -> None:
    page = RenderPage("x", "X", "module", 0, "m", (rc(0, "Two\nlines.", (MAIN, 1, 2)),))
    assert "Two lines.[^1]" in render_page(REPO, page)


def test_nothing_the_model_wrote_can_be_clicked() -> None:
    """m6: the footnotes are the only links of a page."""
    page = replace(
        PAGE,
        title="Loading [files](https://evil.example/t)",
        claims=(
            rc(
                0,
                "See https://evil.example/x and ![x](https://evil.example/p.png) <b>now</b>.",
                (MAIN, 1, 2),
                section="Links <script>",
            ),
            rc(1, "`get('https://api.example/v1')` calls it.", (MAIN, 3, 4)),
        ),
    )
    text = render_page(REPO, page)
    assert "evil.example" not in text
    assert "<" not in text
    assert "See (link removed) and x now.[^1]" in text
    assert "`get('https://api.example/v1')` calls it." in text


def test_blob_urls_quote_paths_and_drop_dot_git() -> None:
    url = blob_url("https://github.com/o/n.git", "abc", "docs dir/a#b.py", 3, 3)
    assert url == "https://github.com/o/n/blob/abc/docs%20dir/a%23b.py#L3"


def test_the_index_lists_pages_in_order_with_published_counts() -> None:
    first = RenderPage("overview", "Overview", "overview", 0, "m", (rc(0, "Hi.", (MAIN, 1, 1)),))
    text = render_index(REPO, [PAGE, first])
    assert text.index("[Overview](overview.md) (overview, 1 claims)") < text.index(
        "[Loading files](loading.md) (module, 3 claims)"
    )
    assert "**AI-generated.**" in text


def test_write_pages_replaces_old_markdown(tmp_path: Path) -> None:
    folder = tmp_path / "theskumar" / "python-dotenv"
    folder.mkdir(parents=True)
    (folder / "stale.md").write_text("old", encoding="utf-8")
    written = write_pages(REPO, [PAGE], tmp_path)
    assert [p.name for p in written] == ["index.md", "loading.md"]
    assert sorted(p.name for p in folder.iterdir()) == ["index.md", "loading.md"]
    assert (folder / "loading.md").read_bytes().count(b"\r\n") == 0


# -- m3-verify C4: badges ------------------------------------------------------------------------

VERIFIER = "openrouter/openai/gpt-6.2-sol"


def vc(position: int, text: str, status: str | None, *, line: int = 10) -> RenderClaim:
    return RenderClaim(
        "Loading",
        position,
        text,
        ((MAIN, line, line),),
        True,
        status=status,
        verifier_model=VERIFIER if status else None,
    )


VERIFIED = RenderPage(
    slug="verified",
    title="Verified",
    kind="module",
    position=1,
    writer_model="anthropic/claude-sonnet-5-5",
    claims=(
        vc(0, "One.", "confirmed"),
        vc(1, "Two.", "plausible", line=11),
        vc(2, "Three.", "unverifiable", line=12),
        vc(3, "Four is false.", "contradicted", line=13),
        vc(4, "Five.", None, line=14),
    ),
)


def test_each_published_claim_ends_with_its_badge_after_its_footnotes() -> None:
    text = render_page(REPO, VERIFIED)
    assert "One.[^1] ✅ Two.[^2] 🟡 Three.[^3] ⚪ Five.[^4] ⏳" in text


def test_contradicted_claims_are_never_rendered() -> None:
    text = render_page(REPO, VERIFIED)
    assert "Four is false." not in text
    assert "#L13" not in text


def test_the_label_names_the_verifier_and_explains_the_badges() -> None:
    text = render_page(REPO, VERIFIED)
    assert f"a second AI model (`{VERIFIER}`) checked each sentence" in text
    assert "✅ confirmed by the cited lines" in text
    assert "Sentences the check found false are left out." in text


def test_a_page_without_verified_claims_keeps_the_unverified_wording_and_no_badges() -> None:
    text = render_page(REPO, PAGE)
    assert "second AI model" not in text
    assert "⏳" not in text
    assert "The links were checked automatically" in text


def test_the_index_counts_confirmed_claims_once_pages_are_verified() -> None:
    text = render_index(REPO, [VERIFIED])
    assert "- [Verified](verified.md) (module, 4 claims, 1 confirmed)" in text
    assert VERIFIER in text
