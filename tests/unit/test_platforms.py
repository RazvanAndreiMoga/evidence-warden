"""Spec m8-launch L8 and L9: Windows, macOS and Linux work the same way."""

import re
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from packaging.markers import Marker, default_environment
from packaging.tags import Tag, compatible_tags, cpython_tags, mac_platforms
from packaging.utils import parse_wheel_filename

ROOT = Path(__file__).resolve().parents[2]
PYTHON = (3, 12)


def glibc(machine: str) -> list[str]:
    """glibc 2.28 (2018) and what runs on it."""
    old = ["manylinux2014", "manylinux2010", "manylinux1"]
    return [f"{tag}_{machine}" for tag in [f"manylinux_2_{n}" for n in range(28, 4, -1)] + old]


SYSTEMS: dict[str, tuple[str, str, list[str]]] = {
    "Windows x64": ("win32", "AMD64", ["win_amd64"]),
    "macOS on Apple silicon": ("darwin", "arm64", list(mac_platforms((14, 0), "arm64"))),
    "macOS on Intel": ("darwin", "x86_64", list(mac_platforms((14, 0), "x86_64"))),
    "Linux x64": ("linux", "x86_64", glibc("x86_64")),
    "Linux arm64": ("linux", "aarch64", glibc("aarch64")),
}
"""Name -> `sys_platform`, `platform_machine` and the builds that run there."""


def needed(packages: list[dict[str, Any]], environment: dict[str, str]) -> Iterator[dict[str, Any]]:
    """The locked packages that `uv sync` installs in that environment."""
    [project] = [p for p in packages if p["name"] == "evidence-warden"]
    waiting = [*project["dependencies"], *project["dev-dependencies"]["dev"]]
    seen: set[tuple[str, str, str]] = set()
    while waiting:
        wanted = waiting.pop()
        if "marker" in wanted and not Marker(wanted["marker"]).evaluate(environment):
            continue
        [package] = [
            p
            for p in packages
            if p["name"] == wanted["name"] and wanted.get("version", p["version"]) == p["version"]
        ]
        for extra in ["", *wanted.get("extra", [])]:
            key = (package["name"], package["version"], extra)
            if key in seen:
                continue
            seen.add(key)
            if extra:
                waiting += package.get("optional-dependencies", {}).get(extra, [])
            else:
                waiting += package.get("dependencies", [])
                yield package


@pytest.mark.parametrize("name", SYSTEMS)
def test_every_package_has_a_build_for_every_system(name: str) -> None:
    system, machine, platforms = SYSTEMS[name]
    environment = {
        **{k: str(v) for k, v in default_environment().items()},
        "sys_platform": system,
        "platform_machine": machine,
        "os_name": "nt" if system == "win32" else "posix",
        "platform_system": {"win32": "Windows", "darwin": "Darwin"}.get(system, "Linux"),
    }
    runs: set[Tag] = {
        *cpython_tags(PYTHON, platforms=platforms),
        *compatible_tags(PYTHON, "cp312", platforms),
    }
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    packages = list(needed(lock["package"], environment))
    assert len(packages) > 100
    missing = [
        f"{p['name']} {p['version']}"
        for p in packages
        if not any(
            parse_wheel_filename(wheel["url"].rsplit("/", 1)[1])[3] & runs
            for wheel in p.get("wheels", [])
        )
    ]
    assert missing == []


QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")


def shell_lines(name: str) -> list[str]:
    text = (ROOT / name).read_text(encoding="utf-8")
    blocks = re.findall(r"^( *)```(?:sh|bash|shell)\n(.*?)^\1```", text, re.M | re.S)
    return [line.strip() for _, block in blocks for line in block.splitlines()]


@pytest.mark.parametrize("name", ["README.md", "docs/development.md", "docs/deploy.md"])
def test_commands_can_be_pasted_into_zsh(name: str) -> None:
    """The default shell on macOS passes `# a comment` on to the command."""
    assert [line for line in shell_lines(name) if re.search(r"(^|\s)#", line)] == []


@pytest.mark.parametrize("name", ["README.md", "docs/development.md"])
def test_commands_can_be_pasted_into_powershell(name: str) -> None:
    posix_only = re.compile(r"\\$|&&|\|\||^export |^\w+=|\$\(")
    assert [line for line in shell_lines(name) if posix_only.search(line)] == []


def test_the_readme_has_commands_to_check() -> None:
    assert len(shell_lines("README.md")) >= 9


def test_the_makefile_needs_no_posix_shell() -> None:
    """Without one on the PATH, make on Windows starts each line's program itself."""
    text = (ROOT / "Makefile").read_text(encoding="utf-8").replace("\\\n", " ")
    recipes = [line.strip().removeprefix("@") for line in text.splitlines() if line[:1] == "\t"]
    assert len(recipes) > 20
    for line in recipes:
        assert line.split()[0] in {"uv", "npm", "$(COMPOSE)"}, line
        assert not re.search(r"[;|&<>`\\]|\$\$", QUOTED.sub("", line)), line


def test_local_addresses_skip_localhost() -> None:
    """Windows tries IPv6 first there and loses two seconds per connection."""
    files = [*(ROOT / "src").rglob("*.py"), ROOT / ".env.example", ROOT / "ui/vite.config.ts"]
    assert [f.name for f in files if re.search(r"[/@]localhost", f.read_text("utf-8"))] == []
