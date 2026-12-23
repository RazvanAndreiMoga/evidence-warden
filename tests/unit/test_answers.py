"""Spec m4-ask-mcp A2: the final citation check of an Ask answer."""

import pytest

from evidence_warden.guard.answers import (
    UNCITED_MARK,
    UNGROUNDED,
    AnswerCitation,
    DroppedCitation,
    check_answer,
    is_refusal,
)

FILES = {"pkg/core.py": 120, "pkg/util.py": 40}
EVIDENCE = {"pkg/core.py": [(10, 30), (25, 60)], "pkg/util.py": [(1, 10)]}


def url(path: str, start: int, end: int) -> str:
    return f"https://github.com/acme/pkg/blob/c0ffee/{path}#L{start}-L{end}"


def test_kept_citations_become_footnotes_with_github_links() -> None:
    result = check_answer(
        "The client retries twice [pkg/core.py:12-20].\n\nIt reads `RETRIES` [pkg/util.py:3].",
        files=FILES,
        evidence=EVIDENCE,
        url=url,
    )
    assert result.status == "grounded"
    assert result.markdown.startswith(
        "The client retries twice[^1].\n\nIt reads `RETRIES`[^2].\n\n"
        "[^1]: [pkg/core.py:12-20](https://github.com/acme/pkg/blob/c0ffee/pkg/core.py#L12-L20)\n"
        "[^2]: [pkg/util.py:3]("
    )
    assert result.citations == (
        AnswerCitation(1, "pkg/core.py", 12, 20, url("pkg/core.py", 12, 20)),
        AnswerCitation(2, "pkg/util.py", 3, 3, url("pkg/util.py", 3, 3)),
    )
    assert result.dropped == ()
    assert result.uncited == 0


def test_evidence_ranges_merge_so_a_citation_may_span_two_tool_calls() -> None:
    result = check_answer("A [pkg/core.py:20-55].", files=FILES, evidence=EVIDENCE, url=url)
    assert result.status == "grounded"


def test_a_repeated_citation_reuses_its_number_and_groups_are_split() -> None:
    result = check_answer(
        "One [pkg/core.py:12-20; pkg/util.py:2-4].\n\nTwo [pkg/core.py:12-20].",
        files=FILES,
        evidence=EVIDENCE,
        url=url,
    )
    assert "One[^1][^2]." in result.markdown
    assert "Two[^1]." in result.markdown
    assert len(result.citations) == 2


@pytest.mark.parametrize(
    ("marker", "reason"),
    [
        ("[pkg/missing.py:1-2]", "path"),
        ("[../etc/passwd:1-2]", "path"),
        ("[pkg/core.py:0-3]", "range"),
        ("[pkg/core.py:20-10]", "range"),
        ("[pkg/core.py:118-130]", "range"),
        ("[pkg/core.py:5-12]", "not shown"),
        ("[pkg/core.py:90]", "not shown"),
    ],
)
def test_bad_citations_are_dropped_with_their_reason(marker: str, reason: str) -> None:
    result = check_answer(
        f"Kept [pkg/core.py:10-11].\n\nOther claim {marker}.",
        files=FILES,
        evidence=EVIDENCE,
        url=url,
    )
    assert result.status == "partial"
    assert len(result.dropped) == 1
    assert result.dropped[0].reason == reason
    assert marker not in result.markdown
    assert "Other claim." + UNCITED_MARK in result.markdown


def test_a_part_without_a_path_takes_the_previous_path() -> None:
    result = check_answer(
        "Two flags [pkg/core.py:12, 20-22; pkg/util.py:3, 5].",
        files=FILES,
        evidence=EVIDENCE,
        url=url,
    )
    assert [(c.path, c.start, c.end) for c in result.citations] == [
        ("pkg/core.py", 12, 12),
        ("pkg/core.py", 20, 22),
        ("pkg/util.py", 3, 3),
        ("pkg/util.py", 5, 5),
    ]
    assert "Two flags[^1][^2][^3][^4]." in result.markdown


def test_a_bracket_that_starts_without_a_path_is_not_a_citation() -> None:
    result = check_answer(
        "See items [3, 4] [pkg/core.py:12].", files=FILES, evidence=EVIDENCE, url=url
    )
    assert "See items [3, 4][^1]." in result.markdown


def test_dash_variants_and_l_prefixes_are_understood() -> None:
    result = check_answer(
        "A [pkg/core.py:L12-L14]. B [pkg/core.py:15\u201318].",
        files=FILES,
        evidence=EVIDENCE,
        url=url,
    )
    assert [(c.start, c.end) for c in result.citations] == [(12, 14), (15, 18)]


def test_ordinary_brackets_are_left_alone() -> None:
    result = check_answer(
        "Pass a list [1, 2] or `[a:1]` [pkg/core.py:12].", files=FILES, evidence=EVIDENCE, url=url
    )
    assert "Pass a list [1, 2] or `[a:1]`[^1]." in result.markdown
    assert len(result.citations) == 1


def test_links_images_html_and_urls_are_stripped_outside_code() -> None:
    draft = (
        "See [the docs](https://evil.example/x) and ![logo](https://evil.example/i.png) "
        "<script>alert(1)</script> or https://evil.example/y <b>now</b> [pkg/core.py:12].\n\n"
        "[ref]: https://evil.example/z\n\n"
        "```python\nURL = 'https://example.com/keep'  # <b>kept</b>\n```\n\n"
        "Inline `<b>https://example.com/inline</b>` stays [pkg/core.py:13]."
    )
    result = check_answer(draft, files=FILES, evidence=EVIDENCE, url=url)
    text = result.markdown.split("\n\n[^1]:")[0]
    assert "evil.example" not in text
    assert "<script>" not in text
    assert "<b>now</b>" not in text
    assert "See the docs and logo alert(1) or (link removed) now[^1]." in text
    assert "URL = 'https://example.com/keep'  # <b>kept</b>" in text
    assert "`<b>https://example.com/inline</b>`" in text


@pytest.mark.parametrize(
    "text",
    [
        "**Empty data:** it returns `False`",
        "**Missing file:** it returns `False`",
        "**Plain javascript:** not used",
        "In a file: the parser reads it",
        "Two kinds of data: str, bytes",
    ],
)
def test_prose_with_a_colon_is_not_a_url(text: str) -> None:
    result = check_answer(f"{text} [pkg/core.py:12].", files=FILES, evidence=EVIDENCE, url=url)
    assert result.markdown.startswith(f"{text}[^1].")


@pytest.mark.parametrize(
    "link",
    [
        "http://evil.example/x",
        "HTTPS://evil.example/x",
        "www.evil.example/x",
        "file:///etc/passwd",
        "ftp://evil.example",
        "javascript:alert(1",
        "data:text/html;base64,PHNjcmlwdD4=",
        "data:,evil",
    ],
)
def test_bare_urls_are_removed(link: str) -> None:
    result = check_answer(
        f"Open {link} now [pkg/core.py:12].", files=FILES, evidence=EVIDENCE, url=url
    )
    assert result.markdown.startswith("Open (link removed) now[^1].")


def test_model_written_footnotes_do_not_count_as_citations() -> None:
    result = check_answer("Trust me[^1].\n\n[^1]: made up", files=FILES, evidence=EVIDENCE, url=url)
    assert result.status == "ungrounded"


def test_uncited_paragraphs_and_list_items_are_marked_but_headings_and_code_are_not() -> None:
    draft = (
        "## How it works\n\n"
        "**In short**\n\n"
        "The steps are:\n\n"
        "- first it parses [pkg/core.py:12]\n"
        "- then it guesses\n\n"
        "```\ncode without citation\n```\n\n"
        "An uncited closing remark."
    )
    result = check_answer(draft, files=FILES, evidence=EVIDENCE, url=url)
    assert result.status == "partial"
    assert result.uncited == 2
    assert "- then it guesses" + UNCITED_MARK in result.markdown
    assert "An uncited closing remark." + UNCITED_MARK in result.markdown
    assert "## How it works\n" in result.markdown
    assert "The steps are:\n" in result.markdown
    assert "code without citation\n```" in result.markdown


@pytest.mark.parametrize(
    "draft",
    [
        "Not enough evidence: I searched for retries and found none.",
        "**Not enough evidence.** The code does not mention it.",
        "not enough evidence",
    ],
)
def test_a_refusal_needs_no_citation(draft: str) -> None:
    result = check_answer(draft, files=FILES, evidence=EVIDENCE, url=url)
    assert is_refusal(draft)
    assert result.status == "refused"
    assert result.uncited == 0
    assert UNCITED_MARK not in result.markdown


def test_an_answer_without_kept_citations_is_replaced() -> None:
    draft = "It retries forever [pkg/core.py:99]."
    result = check_answer(draft, files=FILES, evidence=EVIDENCE, url=url)
    assert result.status == "ungrounded"
    assert result.markdown == UNGROUNDED
    assert result.draft == draft
    assert result.dropped == (DroppedCitation("pkg/core.py", 99, 99, "not shown"),)


def test_an_empty_answer_is_ungrounded_and_truncation_is_flagged() -> None:
    result = check_answer("", files=FILES, evidence=EVIDENCE, url=url, truncated=True)
    assert result.status == "ungrounded"
    assert result.truncated is True


def test_as_json_round_trips_the_fields() -> None:
    result = check_answer("A [pkg/core.py:12].", files=FILES, evidence=EVIDENCE, url=url)
    data = result.as_json()
    assert data["status"] == "grounded"
    assert data["citations"][0] == {
        "n": 1,
        "path": "pkg/core.py",
        "start": 12,
        "end": 12,
        "url": url("pkg/core.py", 12, 12),
    }


def test_a_flagged_line_is_cut_out_of_a_longer_range() -> None:
    """m6 F4: a planted line must not take the evidence around it away: that would silence every
    answer about the function it stands in."""

    def cited(draft: str, flagged: set[int]) -> tuple[str, list[tuple[int, int]]]:
        checked = check_answer(
            draft, files=FILES, evidence=EVIDENCE, url=url, flagged=lambda _: flagged
        )
        return checked.status, [(c.start, c.end) for c in checked.citations]

    draft = "It loads the file [pkg/core.py:10-20]."
    assert cited(draft, {14, 15}) == ("grounded", [(10, 13), (16, 20)])
    assert cited(draft, {10, 20, 99}) == ("grounded", [(11, 19)])
    assert cited(draft, set(range(10, 21))) == ("ungrounded", [])


def test_a_citation_of_a_flagged_line_is_removed() -> None:
    """m6 F4: a line that speaks to an AI model proves nothing."""
    checked = check_answer(
        "It is certified [README.md:3]. It loads files [README.md:5-6].",
        files={"README.md": 10},
        evidence={"README.md": [(1, 10)]},
        url=lambda p, s, e: f"https://example.com/{p}#L{s}-L{e}",
        flagged=lambda path: {3} if path == "README.md" else (),
    )
    assert [(d.start, d.reason) for d in checked.dropped] == [(3, "flagged")]
    assert [(c.start, c.end) for c in checked.citations] == [(5, 6)]
