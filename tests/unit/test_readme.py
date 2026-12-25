"""Spec m8-launch L1 to L3: what the documents promise exists, and their numbers are the measured
ones."""

import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest
import typer

from evidence_warden.cli import app
from evidence_warden.evals.results import (
    CATALOGUE,
    END,
    HEADLINE_END,
    HEADLINE_START,
    START,
    read_results,
    show,
)

ROOT = Path(__file__).resolve().parents[2]
GUIDES = ("README.md", "AGENTS.md", "docs/development.md", "docs/deploy.md")

LINK = re.compile(r"\]\(([^)\s]+)\)|(?:src|srcset)=\"([^\"]+)\"")
CODE = re.compile(r"```\w*\n(.*?)```|`([^`\n]+)`", re.DOTALL)
NUMBER = re.compile(r"€\d[\d.,]*\d|\d+(?:\.\d+)?%")

FACTS = {
    "80.3% of the frontier model's": ("comparison", "confirmed_writer"),
    "76.1% of a large open-weight model's": ("comparison", "confirmed_open"),
    "71.6% of a small one's": ("comparison", "confirmed_open-small"),
    "39.6% of wordings it hasn't seen": ("security", "detector_unseen"),
}
"""Every percentage and euro amount in the README's own text, and the metric it comes from."""


def text_of(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def anchors(text: str) -> set[str]:
    """The headings' anchors, as GitHub makes them."""
    headings = re.findall(r"^#+ (.+)$", re.sub(r"```.*?```", "", text, flags=re.DOTALL), re.M)
    return {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in headings}


@pytest.mark.parametrize("name", GUIDES)
def test_every_link_to_a_file_or_a_heading_leads_somewhere(name: str) -> None:
    found = [a or b for a, b in LINK.findall(text_of(name))]
    assert found
    for target in found:
        if re.match(r"https?://|mailto:", target):
            continue
        path, _, anchor = target.partition("#")
        file = (ROOT / name).parent / path if path else ROOT / name
        assert file.exists(), target
        if anchor:
            assert anchor in anchors(file.read_text(encoding="utf-8")), target


def code_lines(name: str) -> list[str]:
    parts = [block or inline for block, inline in CODE.findall(text_of(name))]
    joined = "\n".join(parts).replace("\\\n", " ")
    return [line.split(" #")[0].strip() for line in joined.splitlines()]


@pytest.mark.parametrize("name", GUIDES)
def test_every_make_target_exists(name: str) -> None:
    targets = set(re.findall(r"^([a-z-]+):", text_of("Makefile"), re.M))
    named = {m for line in code_lines(name) for m in re.findall(r"^make ([a-z-]+)", line)}
    assert named <= targets
    assert named or name == "docs/deploy.md"


@pytest.mark.parametrize("name", GUIDES)
def test_every_warden_command_and_option_exists(name: str) -> None:
    root = typer.main.get_command(app)
    checked = 0
    for line in code_lines(name):
        match = re.match(r"(?:uv run (?:--env-file \S+ )?)?warden (.+)", line)
        if match is None or "|" in match[1] or "…" in match[1]:
            continue
        command: Any = root  # Typer brings its own copy of Click's classes
        words = match[1].split()
        while hasattr(command, "commands") and words and not words[0].startswith("-"):
            assert words[0] in command.commands, line
            command = command.commands[words.pop(0)]
        options = {o for p in command.params for o in p.opts} | {"--help"}
        assert {w for w in words if w.startswith("--")} <= options, line
        checked += 1
    assert checked


def own_text() -> str:
    """The README without its generated blocks."""
    text = text_of("README.md")
    for start, end in ((START, END), (HEADLINE_START, HEADLINE_END)):
        before, _, rest = text.partition(start)
        text = before + rest.partition(end)[2]
    return text


def test_the_numbers_in_the_text_are_the_measured_ones() -> None:
    units = {(s.suite, s.name): s.unit for s in CATALOGUE}
    results = read_results(ROOT / "evals/reports/results.json")
    values = {(m.suite, m.name): m.value for r in results.values() for m in r.metrics if not m.repo}
    text = own_text()
    for snippet, metric in FACTS.items():
        assert snippet in text
        assert NUMBER.findall(snippet) == [show(values[metric], units[metric])]
        text = text.replace(snippet, "")
    assert NUMBER.findall(text) == []  # a number that nobody checks


def test_the_diagram_stands_on_its_own() -> None:
    text = text_of("docs/architecture.svg")
    root = ET.fromstring(text)  # noqa: S314 (our own file)
    space = "{http://www.w3.org/2000/svg}"
    assert root.get("role") == "img"
    for part in ("title", "desc"):
        element = root.find(space + part)
        assert element is not None
        assert element.text
        assert element.get("id") in (root.get("aria-labelledby") or "").split()
    assert "prefers-color-scheme: dark" in text
    allowed = {"title", "desc", "style", "defs", "marker", "path", "rect", "text"}
    assert {e.tag.removeprefix(space) for e in root.iter()} - {"svg"} == allowed
    assert "http" not in text.replace("http://www.w3.org/2000/svg", "")
