"""Fetch a public GitHub repository at one commit, without checking it out.

Files are later read from git's object store (`files.py`), so the working tree, line-ending
conversion, symlinks and path tricks can't change what gets indexed.
"""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

_GITHUB = re.compile(
    r"^(?:https://github\.com/)?"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"(?P<name>[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$"
)
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+-]{0,199}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
GIT_TIMEOUT_S = 600


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class RepoId:
    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.full_name}"


def parse_repo(spec: str) -> RepoId:
    """Accept `owner/name` or `https://github.com/owner/name[.git]`; reject anything else."""
    match = _GITHUB.match(spec.strip())
    if not match or match["name"] in {".", ".."}:
        raise ValueError(f"not a public GitHub repository: {spec!r} (use owner/name)")
    return RepoId(match["owner"], match["name"])


def validate_ref(ref: str) -> str:
    """A tag, branch or commit SHA. Refuses anything git could read as an option or range."""
    if not _REF.match(ref) or ".." in ref or ref.endswith((".lock", "/")) or "//" in ref:
        raise ValueError(f"not a valid git ref: {ref!r}")
    return ref


def is_sha(ref: str) -> bool:
    return bool(_SHA.match(ref))


def git(git_dir: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "LC_ALL": "C"}
    try:
        done = subprocess.run(  # noqa: S603 - fixed binary, arguments validated above
            ["git", "--git-dir", str(git_dir), *args],  # noqa: S607
            input=input_bytes,
            capture_output=True,
            env=env,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {args[0]} timed out after {GIT_TIMEOUT_S}s") from exc
    if done.returncode != 0:
        message = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GitError(f"git {args[0]} failed: {message[-1] if message else done.returncode}")
    return done.stdout


def fetch(remote: str, ref: str | None, git_dir: Path) -> str:
    """Shallow-fetch `ref` (default: the remote's HEAD) into a bare repository; return the commit.

    Annotated tags resolve to the commit they point to. A SHA ref must come back unchanged.
    """
    if ref is not None:
        validate_ref(ref)
    if not (git_dir / "HEAD").exists():
        git_dir.mkdir(parents=True, exist_ok=True)
        git(git_dir, "init", "--bare", "--quiet")
    git(git_dir, "fetch", "--depth", "1", "--no-tags", "--quiet", "--", remote, ref or "HEAD")
    commit = git(git_dir, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
    if ref is not None and is_sha(ref) and commit != ref:
        raise GitError(f"fetched {commit}, expected {ref}")
    return commit


def git_dir_for(repo: RepoId, cache_dir: Path) -> Path:
    return cache_dir / "repos" / repo.owner / f"{repo.name}.git"
