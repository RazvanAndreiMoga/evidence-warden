"""Build small git repositories for tests, without touching the developer's git config."""

import os
import subprocess
from pathlib import Path

_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


def run_git(repo: Path, *args: str, input_bytes: bytes | None = None) -> str:
    env = {**os.environ, **_ENV, "HOME": str(repo.parent), "USERPROFILE": str(repo.parent)}
    done = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        input=input_bytes,
        capture_output=True,
        env=env,
        check=True,
    )
    return done.stdout.decode().strip()


def make_repo(path: Path, files: dict[str, bytes | str]) -> Path:
    """A repository with one commit holding `files`; fetchable by SHA through file://."""
    path.mkdir(parents=True, exist_ok=True)
    run_git(path, "init", "--quiet", "--initial-branch=main")
    for key, value in {
        "core.autocrlf": "false",
        "uploadpack.allowAnySHA1InWant": "true",
        "commit.gpgsign": "false",
        "tag.gpgsign": "false",
    }.items():
        run_git(path, "config", key, value)
    commit_files(path, files, "initial")
    return path


def commit_files(repo: Path, files: dict[str, bytes | str], message: str) -> str:
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode())
    run_git(repo, "add", "--all")
    run_git(repo, "commit", "--quiet", "-m", message)
    return run_git(repo, "rev-parse", "HEAD")


def add_tree_entry(repo: Path, mode: str, path: str, content: bytes) -> str:
    """Commit an entry with an arbitrary mode (e.g. a 120000 symlink) on any OS."""
    sha = run_git(repo, "hash-object", "-w", "--stdin", input_bytes=content)
    run_git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
    run_git(repo, "commit", "--quiet", "-m", f"add {path}")
    return run_git(repo, "rev-parse", "HEAD")


def file_url(path: Path) -> str:
    return path.resolve().as_uri()
