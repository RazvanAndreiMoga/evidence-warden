"""A small in-memory repository for agent tests: a package, plug-ins, tests and CI."""

from evidence_warden.agents.context import RepoView

CORE = '''"""Core loading."""

import os
from demo.parse import (
    parse_line,
    split,
)


class Loader:
    """Loads things."""

    def __init__(self, path):
        self.path = path

    def run(self):
        return parse_line(self.path)


def load(path):
    """Load a file."""
    return Loader(path).run()
'''

TEXTS = {
    "README.md": "# Demo\n\nDemo loads settings.\n",
    "pyproject.toml": (
        '[project]\nname = "demo"\n\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n\n'
        "[tool.ruff]\nline-length = 100\n"
    ),
    "src/demo/__init__.py": (
        '"""Demo package."""\n\nfrom demo.core import load\n\n__all__ = ["load"]\n'
    ),
    "src/demo/core.py": CORE,
    "src/demo/parse.py": (
        "def parse_line(line):\n    return split(line)\n\n\n"
        'def split(line):\n    return line.split("=")\n'
    ),
    "src/demo/plugins.py": (
        'class Base:\n    """Plug-in base."""\n\n'
        "    def apply(self):\n        raise NotImplementedError\n\n\n"
        "class A(Base):\n    pass\n\n\nclass B(Base):\n    pass\n"
    ),
    "tests/conftest.py": "import pytest\n\n\n@pytest.fixture\ndef env():\n    return {}\n",
    "tests/test_core.py": "from demo.core import load\n\n\ndef test_load():\n    assert load\n",
    ".github/workflows/test.yml": "on: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n",
}

COMMIT = "c" * 40


def demo_view() -> RepoView:
    return RepoView.from_texts("acme/demo", "https://github.com/acme/demo", COMMIT, TEXTS)
