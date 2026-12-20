"""Choose which files of a commit to index, and read them from git's object store."""

import fnmatch
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from evidence_warden.index.clone import git

PYTHON_SUFFIXES = frozenset({".py", ".pyi"})
TEXT_SUFFIXES = frozenset({".md", ".rst", ".toml", ".cfg", ".ini", ".yaml", ".yml", ".txt"})
TEXT_NAMES = frozenset({"Makefile", "Dockerfile"})
MAX_BYTES = 300_000

EXCLUDED_DIRS = frozenset(
    {
        # documentation: kept aside for golden answers, never indexed (spec)
        "docs",
        "doc",
        "docs_src",
        "site",
        # build output, environments, vendored code, caches
        "build",
        "dist",
        ".venv",
        "venv",
        "node_modules",
        "vendor",
        "_vendor",
        "vendored",
        "third_party",
        "__pycache__",
        ".tox",
        ".nox",
        "htmlcov",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    sha: str
    size: int
    path: str


@dataclass
class Selection:
    kept: list[TreeEntry] = field(default_factory=list)
    skipped: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    def skip(self, reason: str, path: str) -> None:
        self.skipped[reason].append(path)


def list_tree(git_dir: Path, commit: str) -> list[TreeEntry]:
    """Every entry of the commit's tree (`git ls-tree -r --long`)."""
    out = git(git_dir, "ls-tree", "-r", "-z", "--long", "--full-tree", commit)
    entries = []
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, _, raw_path = record.partition(b"\t")
        mode, _kind, sha, size = meta.decode().split()
        entries.append(
            TreeEntry(
                mode, sha, int(size) if size != "-" else 0, raw_path.decode("utf-8", "replace")
            )
        )
    return entries


def language_of(path: str) -> str | None:
    pure = PurePosixPath(path)
    if pure.suffix in PYTHON_SUFFIXES:
        return "python"
    if pure.suffix in TEXT_SUFFIXES or pure.name in TEXT_NAMES:
        return "text"
    return None


def is_excluded(path: str, extra: Sequence[str] = ()) -> bool:
    dirs = PurePosixPath(path).parts[:-1]
    if any(d in EXCLUDED_DIRS or d.endswith(".egg-info") for d in dirs):
        return True
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in extra)


def select(entries: Iterable[TreeEntry], extra_excludes: Sequence[str] = ()) -> Selection:
    selection = Selection()
    for entry in entries:
        if entry.mode == "120000":
            selection.skip("symlink", entry.path)
        elif entry.mode == "160000":
            selection.skip("submodule", entry.path)
        elif is_excluded(entry.path, extra_excludes):
            selection.skip("excluded", entry.path)
        elif language_of(entry.path) is None:
            selection.skip("type", entry.path)
        elif entry.size > MAX_BYTES:
            selection.skip("too_large", entry.path)
        else:
            selection.kept.append(entry)
    return selection


def read_blobs(git_dir: Path, shas: Sequence[str]) -> dict[str, bytes]:
    """Read many blobs with one `git cat-file --batch` process."""
    if not shas:
        return {}
    out = git(git_dir, "cat-file", "--batch", input_bytes="".join(f"{s}\n" for s in shas).encode())
    blobs: dict[str, bytes] = {}
    pos = 0
    for _ in shas:
        header_end = out.index(b"\n", pos)
        sha, kind, size = out[pos:header_end].decode().split()
        if kind != "blob":
            raise ValueError(f"{sha} is a {kind}, not a blob")
        start = header_end + 1
        blobs[sha] = out[start : start + int(size)]
        pos = start + int(size) + 1  # the content is followed by a newline
    return blobs


def decode(data: bytes) -> str | None:
    """UTF-8 text with `\\n` line endings, or None for binary or non-UTF-8 content.

    Only `\\r\\n` is normalised. Lines are always split on `\\n` alone (never `str.splitlines`,
    which also breaks on form feeds and Unicode separators), so line numbers match GitHub's.
    """
    if b"\0" in data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text.removeprefix("\ufeff").replace("\r\n", "\n")


def split_lines(text: str) -> list[str]:
    """Lines as git counts them: split on `\\n`, without the empty string after a final newline."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines
