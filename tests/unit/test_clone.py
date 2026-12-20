"""Spec B1: repository and ref validation; fetching one commit from a git remote."""

from pathlib import Path

import pytest

from evidence_warden.index.clone import GitError, fetch, parse_repo, validate_ref
from support.gitrepo import file_url, make_repo, run_git


@pytest.mark.parametrize(
    "spec",
    [
        "encode/httpx",
        "https://github.com/encode/httpx",
        "https://github.com/encode/httpx.git",
        "https://github.com/encode/httpx/",
        " encode/httpx ",
    ],
)
def test_accepts_github_repositories(spec: str) -> None:
    repo = parse_repo(spec)
    assert repo.full_name == "encode/httpx"
    assert repo.url == "https://github.com/encode/httpx"


@pytest.mark.parametrize(
    "spec",
    [
        "http://github.com/encode/httpx",
        "https://gitlab.com/encode/httpx",
        "git@github.com:encode/httpx.git",
        "file:///tmp/repo",
        "encode/httpx/tree/master",
        "encode/..",
        "-oops/httpx",
        "encode",
        "",
    ],
)
def test_rejects_anything_else(spec: str) -> None:
    with pytest.raises(ValueError, match="not a public GitHub repository"):
        parse_repo(spec)


@pytest.mark.parametrize("ref", ["v1.2.4", "0.29.0", "main", "release/1.x", "a" * 40])
def test_accepts_refs(ref: str) -> None:
    assert validate_ref(ref) == ref


@pytest.mark.parametrize(
    "ref", ["--upload-pack=touch x", "-x", "a..b", "main.lock", "HEAD@{1}", "a b", "x//y", "", "x/"]
)
def test_rejects_refs_git_could_misread(ref: str) -> None:
    with pytest.raises(ValueError, match="not a valid git ref"):
        validate_ref(ref)


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    repo = make_repo(tmp_path / "remote", {"pkg/mod.py": "x = 1\r\ny = 2\r\n"})
    run_git(repo, "tag", "-a", "v1.0", "-m", "annotated tag")
    return repo


def test_fetches_an_annotated_tag_as_its_commit(remote: Path, tmp_path: Path) -> None:
    commit = run_git(remote, "rev-parse", "HEAD")
    git_dir = tmp_path / "cache" / "remote.git"
    assert fetch(file_url(remote), "v1.0", git_dir) == commit
    # The bare cache has no working tree: nothing from the repository is checked out.
    assert not (git_dir / "pkg").exists()


def test_fetches_by_sha_and_default_head(remote: Path, tmp_path: Path) -> None:
    commit = run_git(remote, "rev-parse", "HEAD")
    git_dir = tmp_path / "cache.git"
    assert fetch(file_url(remote), commit, git_dir) == commit
    assert fetch(file_url(remote), None, git_dir) == commit  # second fetch reuses the cache


def test_unknown_ref_is_a_git_error(remote: Path, tmp_path: Path) -> None:
    with pytest.raises(GitError, match="fetch failed"):
        fetch(file_url(remote), "no-such-tag", tmp_path / "cache.git")


def test_invalid_ref_never_reaches_git(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a valid git ref"):
        fetch("file:///nowhere", "--upload-pack=x", tmp_path / "cache.git")
    assert not (tmp_path / "cache.git").exists()
