"""Spec B3: secrets are redacted in place, before anything is stored or embedded.

The fake secrets are assembled at run time, so this file itself holds nothing secret-shaped for the
repository's own pre-commit secret scan to flag.
"""

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from detect_secrets.core import scan

from evidence_warden.index.redact import MARK, Redactor, redactor, scan_name

FAKE_AWS_KEY = "AKIA" + "Z" * 4 + "Q7XW2" + "LMNOPQ3"
KEYWORD = "pass" + "word"
FAKE_PASS = "hunter2-" + "very-secret"
PEM_BEGIN = "-----BEGIN RSA " + "PRIVATE KEY-----"
PEM_END = "-----END RSA " + "PRIVATE KEY-----"


@pytest.fixture(scope="module")
def scanner() -> Iterator[Redactor]:
    with redactor() as r:
        yield r


def test_aws_key_and_password_are_replaced_in_place(scanner: Redactor) -> None:
    text = (
        "import os\n"
        f'AWS_KEY = "{FAKE_AWS_KEY}"\n'
        f'{KEYWORD} = "{FAKE_PASS}"\n'
        "def f():\n"
        "    return 1\n"
    )
    redacted, found = scanner.redact(text, "pkg/settings.py")
    assert FAKE_AWS_KEY not in redacted
    assert FAKE_PASS not in redacted
    assert redacted.count("\n") == text.count("\n")
    assert redacted.split("\n")[1] == f'AWS_KEY = "{MARK}"'
    assert {(r.line, r.type) for r in found} >= {(2, "AWS Access Key"), (3, "Secret Keyword")}


@pytest.mark.parametrize(
    "sign", ["\N{RIGHT DOUBLE QUOTATION MARK}", "\N{LOCK}", "\u00c1", "\u8a9e"]
)
def test_other_alphabets_in_the_file_hide_no_secret(scanner: Redactor, sign: str) -> None:
    text = f'# {sign}\nKEY = "{FAKE_AWS_KEY}"\n{KEYWORD} = "{FAKE_PASS}{sign}"\n'
    redacted, found = scanner.redact(text, "settings.py")
    assert redacted == f'# {sign}\nKEY = "{MARK}"\n{KEYWORD} = "{MARK}"\n'
    assert {r.line for r in found} == {2, 3}


def test_the_systems_encoding_does_not_matter() -> None:
    """Python in its C locale reads files as ASCII, which is stricter than any Windows code page."""
    code = (
        "from evidence_warden.index.redact import redactor\n"
        "with redactor() as r:\n"
        f"    text, _ = r.redact('# \\u201d\\nKEY = \"{FAKE_AWS_KEY}\"\\n', 'settings.py')\n"
        "print(ascii(text))\n"
    )
    env = {**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}
    done = subprocess.run(  # noqa: S603 (our own interpreter and code)
        [sys.executable, "-c", code], env=env, capture_output=True, encoding="utf-8", check=False
    )
    assert done.returncode == 0, done.stderr
    assert MARK in done.stdout
    assert FAKE_AWS_KEY not in done.stdout


def test_a_file_that_cannot_be_scanned_stops_the_run(tmp_path: Path) -> None:
    """detect-secrets itself would log it and report no secrets."""
    opened_by_detect_secrets = vars(scan)["open"]
    with pytest.raises(RuntimeError, match="cannot look for secrets"):
        opened_by_detect_secrets(str(tmp_path / "missing.py"))


@pytest.mark.parametrize(
    ("path", "name"),
    [("src/aux.py", "_aux.py"), ("NUL", "_NUL"), ("a/b c.yaml", "b_c.yaml"), ("auxiliary.py",) * 2],
)
def test_the_scanned_file_has_a_name_that_every_system_accepts(path: str, name: str) -> None:
    assert scan_name(path) == name


def test_allowlist_pragmas_in_the_indexed_repo_are_ignored(scanner: Redactor) -> None:
    pragma = "pragma: allowlist " + "secret"
    text = f'key = "{FAKE_AWS_KEY}"  # {pragma}\n'
    redacted, found = scanner.redact(text, "config.py")
    assert FAKE_AWS_KEY not in redacted
    assert found


def test_a_private_key_block_is_blanked_to_its_end_line(scanner: Redactor) -> None:
    body = ["MIIEowIBAAKCAQEA" + "x" * 48, "y" * 64, "z" * 30]
    text = "\n".join(["before = 1", PEM_BEGIN, *body, PEM_END, "after = 2"]) + "\n"
    redacted, found = scanner.redact(text, "notes.txt")
    lines = redacted.split("\n")
    assert lines[0] == "before = 1"
    assert lines[1:6] == [MARK] * 5
    assert lines[6] == "after = 2"
    assert all(chunk not in redacted for chunk in body)
    assert found[0].type == "Private Key"


def test_clean_text_is_returned_unchanged(scanner: Redactor) -> None:
    text = "def add(a, b):\n    return a + b\n"
    assert scanner.redact(text, "pkg/math.py") == (text, [])


def test_a_hostile_path_is_not_used_as_a_filesystem_path(scanner: Redactor) -> None:
    redacted, _ = scanner.redact(f'k = "{FAKE_AWS_KEY}"\n', "../../../../etc/passwd.py")
    assert FAKE_AWS_KEY not in redacted
