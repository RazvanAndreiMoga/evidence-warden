"""C7: rendering pages to Markdown with footnoted citations."""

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
