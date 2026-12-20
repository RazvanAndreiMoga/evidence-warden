"""Prompt files (AGENTS.md rule 5).

Each role has one Markdown file in `prompts/`, split into sections by lines of the form
`<!-- section: name -->`. Text before the first marker is a note for people and never reaches a
model. Placeholders use `string.Template` syntax (`$title`), so JSON braces need no escaping.

A prompt's version is the first 12 hex characters of the sha256 of its file, with line endings
normalised, so it is the same on every platform. It is recorded on every run and page.
"""

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from string import Template

PROMPT_DIR = Path(__file__).with_name("prompts")

_SECTION = re.compile(r"^<!-- section: ([a-z_]+) -->[ \t]*$", re.MULTILINE)


def version_of(text: str) -> str:
    normalised = text.replace("\r\n", "\n").encode("utf-8")
    return hashlib.sha256(normalised).hexdigest()[:12]


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    sections: dict[str, str]

    def section(self, name: str) -> str:
        try:
            return self.sections[name]
        except KeyError:
            raise KeyError(f"prompt {self.name!r} has no section {name!r}") from None

    def render(self, section: str, **values: object) -> str:
        """The section with `$placeholders` filled in; a missing value is an error."""
        return Template(self.section(section)).substitute({k: str(v) for k, v in values.items()})


def parse_prompt(name: str, text: str) -> Prompt:
    text = text.replace("\r\n", "\n")
    parts = _SECTION.split(text)
    # parts: [preamble, name1, body1, name2, body2, ...]
    sections: dict[str, str] = {}
    for section, body in zip(parts[1::2], parts[2::2], strict=True):
        if section in sections:
            raise ValueError(f"prompt {name!r} repeats section {section!r}")
        sections[section] = body.strip()
    if not sections:
        raise ValueError(f"prompt {name!r} has no `<!-- section: name -->` markers")
    return Prompt(name, version_of(text), sections)


@lru_cache
def load_prompt(name: str) -> Prompt:
    path = PROMPT_DIR / f"{name}.md"
    return parse_prompt(name, path.read_text(encoding="utf-8"))
