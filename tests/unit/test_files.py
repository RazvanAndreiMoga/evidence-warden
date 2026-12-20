"""Spec B2: which files are indexed, and reading them exactly as committed."""

from pathlib import Path

from evidence_warden.index.clone import fetch
from evidence_warden.index.files import (
    MAX_BYTES,
    TreeEntry,
    decode,
    list_tree,
    read_blobs,
    select,
    split_lines,
)
from support.gitrepo import add_tree_entry, file_url, make_repo


def entry(path: str, mode: str = "100644", size: int = 10) -> TreeEntry:
    return TreeEntry(mode, "0" * 40, size, path)


def test_selection_keeps_code_and_explanatory_text() -> None:
    kept = select(
        [
            entry("src/pkg/mod.py"),
            entry("pkg/stubs.pyi"),
            entry("README.md"),
            entry("pyproject.toml"),
            entry(".github/workflows/test.yml"),
            entry("Makefile"),
            entry("requirements.txt"),
        ]
    ).kept
    assert len(kept) == 7


def test_selection_skips_each_case_with_its_reason() -> None:
    selection = select(
        [
            entry("link.py", mode="120000"),
            entry("vendored-sub", mode="160000"),
            entry("docs/index.md"),
            entry("docs_src/tutorial/main.py"),
            entry("pkg/_vendor/six.py"),
            entry("pkg.egg-info/PKG-INFO.txt"),
            entry("logo.png"),
            entry("uv.lock"),
            entry("big.py", size=MAX_BYTES + 1),
            entry("tests/test_tutorial/test_a.py"),
        ],
        extra_excludes=["tests/test_tutorial/**"],
    )
    assert selection.kept == []
    assert dict(selection.skipped) == {
        "symlink": ["link.py"],
        "submodule": ["vendored-sub"],
        "excluded": [
            "docs/index.md",
            "docs_src/tutorial/main.py",
            "pkg/_vendor/six.py",
            "pkg.egg-info/PKG-INFO.txt",
            "tests/test_tutorial/test_a.py",
        ],
        "type": ["logo.png", "uv.lock"],
        "too_large": ["big.py"],
    }


def test_a_file_named_like_an_excluded_dir_is_kept() -> None:
    assert [e.path for e in select([entry("pkg/docs.py"), entry("build.py")]).kept] == [
        "pkg/docs.py",
        "build.py",
    ]


def test_tree_and_blobs_come_from_git_objects(tmp_path: Path) -> None:
    remote = make_repo(tmp_path / "remote", {"a.py": "x = 1\r\n", "dir/b.md": "# B\n"})
    commit = add_tree_entry(remote, "120000", "link.py", b"../../outside/secret.py")
    git_dir = tmp_path / "cache.git"
    fetch(file_url(remote), commit, git_dir)

    entries = {e.path: e for e in list_tree(git_dir, commit)}
    assert set(entries) == {"a.py", "dir/b.md", "link.py"}
    assert entries["link.py"].mode == "120000"
    assert [e.path for e in select(entries.values()).kept] == ["a.py", "dir/b.md"]

    blobs = read_blobs(git_dir, [entries["a.py"].sha, entries["dir/b.md"].sha])
    assert blobs[entries["a.py"].sha] == b"x = 1\r\n"  # exactly as committed, CRLF included
    assert blobs[entries["dir/b.md"].sha] == b"# B\n"


def test_decode_normalises_crlf_and_rejects_binary() -> None:
    assert decode(b"\xef\xbb\xbfa = 1\r\nb = 2\r\n") == "a = 1\nb = 2\n"
    assert decode(b"a\rb\n") == "a\rb\n"  # a lone CR is not a line break on GitHub either
    assert decode(b"\x89PNG\r\n\x1a\n\x00\x00") is None
    assert decode("café".encode("latin-1")) is None


def test_split_lines_counts_like_git() -> None:
    assert split_lines("a\nb\n") == ["a", "b"]
    assert split_lines("a\nb") == ["a", "b"]
    assert split_lines("a\x0cb\n") == ["a\x0cb"]  # str.splitlines would make this two lines
    assert split_lines("") == []
