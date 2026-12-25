"""Redact secrets with detect-secrets before anything is stored or sent to an embedding API.

Each secret value becomes `[REDACTED]`, so line numbers never move. Allowlist pragmas in the
indexed repository are ignored: a secret-shaped string is redacted even if its author
allowlisted it.
"""

import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TextIO

from detect_secrets.core import scan
from detect_secrets.settings import default_settings

from evidence_warden.index.files import split_lines

MARK = "[REDACTED]"
_PEM_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")


@dataclass(frozen=True)
class Redaction:
    line: int
    type: str


def _open_text(path: str) -> TextIO:
    """`open` for detect-secrets, which would use the system's encoding. On Windows that is a code
    page: a file with an emoji fails to decode, counts as binary, and its secrets stay in.

    A file that can't be opened stops the run, because detect-secrets would only log it.
    """
    try:
        return open(path, encoding="utf-8")  # noqa: PTH123 (the caller closes it)
    except OSError as exc:
        raise RuntimeError(f"cannot look for secrets in {path}") from exc


vars(scan)["open"] = _open_text  # its module now finds this name before the builtin


def scan_name(path: str) -> str:
    """A safe file name with the same ending. `aux.py` is a device on some Windows versions."""
    name = _SAFE_NAME.sub("_", PurePosixPath(path).name) or "file"
    return f"_{name}" if PureWindowsPath(name).is_reserved() else name


class Redactor:
    """Use through `redactor()`: detect-secrets keeps its settings in a global."""

    def __init__(self, workdir: Path) -> None:
        self._workdir = workdir

    def redact(self, text: str, path: str) -> tuple[str, list[Redaction]]:
        # detect-secrets scans files, and picks parsers (YAML, INI) by file name, so the text
        # goes to a temp file with the same base name. The name is sanitised; the repo path is not
        # used as a filesystem path.
        tmp = self._workdir / scan_name(path)
        tmp.write_text(text, encoding="utf-8", newline="\n")
        try:
            findings = [(s.line_number, s.type, s.secret_value) for s in scan.scan_file(str(tmp))]
        finally:
            tmp.unlink(missing_ok=True)
        if not findings:
            return text, []

        lines = split_lines(text)
        redactions = []
        for number, kind, value in sorted(findings, key=lambda f: f[0]):
            index = number - 1
            if not 0 <= index < len(lines):
                continue
            if kind == "Private Key":
                # Only the BEGIN line is reported; the key body follows it.
                end = index
                while end < len(lines) - 1 and not _PEM_END.search(lines[end]):
                    end += 1
                for i in range(index, end + 1):
                    lines[i] = MARK
            elif value and value in lines[index]:
                lines[index] = lines[index].replace(value, MARK)
            else:
                lines[index] = MARK
            redactions.append(Redaction(number, kind))
        trailing = "\n" if text.endswith("\n") else ""
        return "\n".join(lines) + trailing, redactions


@contextmanager
def redactor() -> Iterator[Redactor]:
    with (
        default_settings() as settings,
        tempfile.TemporaryDirectory(prefix="warden-scan-") as workdir,
    ):
        settings.disable_filters("detect_secrets.filters.allowlist.is_line_allowlisted")
        yield Redactor(Path(workdir))
