"""Spec B6: chunking covers every line; summaries sit on top of that coverage."""

from evidence_warden.index.chunk import (
    FUNCTION_MAX_LINES,
    FUNCTION_OVERLAP,
    FUNCTION_WINDOW,
    TEXT_WINDOW,
    ChunkDraft,
    chunk_python,
    chunk_text,
    embed_input,
    search_text,
    split_identifiers,
)
from evidence_warden.index.files import split_lines
from evidence_warden.index.parse import parse_python


def long_function(name: str, body_lines: int) -> str:
    return f"def {name}():\n" + "".join(f"    x{i} = {i}\n" for i in range(body_lines))


SOURCE = (
    '"""Utilities for clients."""\n'
    "import os\n"
    "\n"
    "DEFAULT = 1\n"
    "\n"
    "class Client:\n"
    '    """A client."""\n'
    "\n"
    "    timeout = 5\n"
    "\n"
    "    def __init__(\n"
    + "".join(f"        arg{i}: int = {i},\n" for i in range(10))
    + "    ) -> None:\n"
    '        """Build it."""\n'
    "        self.arg0 = arg0\n"
    "\n"
    "    class Inner:\n"
    "        def method(self):\n"
    "            return 1\n"
    "\n"
    "    def short(self): return 2\n"
    "\n"
    "    retries = 3\n"
    "\n" + long_function("big", FUNCTION_MAX_LINES + 50) + "\n"
    "def outer():\n"
    "    class Local:\n"
    "        def m(self):\n"
    "            return 1\n"
    "    return Local\n"
    "\n"
    "if __name__ == '__main__':\n"
    "    outer()\n"
)


def assert_every_line_covered(text: str, chunks: list[ChunkDraft]) -> None:
    for number, line in enumerate(split_lines(text), 1):
        if line.strip():
            assert any(
                c.start_line <= number <= c.end_line and line in c.text.split("\n") for c in chunks
            ), f"line {number} not covered: {line!r}"


def test_every_non_blank_line_is_covered_verbatim() -> None:
    chunks = chunk_python("pkg/client.py", SOURCE, parse_python("pkg/client.py", SOURCE))
    assert_every_line_covered(SOURCE, chunks)


def test_chunk_kinds() -> None:
    parsed = parse_python("pkg/client.py", SOURCE)
    chunks = chunk_python("pkg/client.py", SOURCE, parsed)
    names = {
        (c.kind, parsed.symbols[c.symbol].name if c.symbol is not None else None) for c in chunks
    }
    assert ("header", "client") in names
    assert ("class", "Client") in names
    assert ("class", "Inner") in names
    assert ("function", "__init__") in names
    assert ("function", "method") in names
    assert ("function", "outer") in names
    # A class defined inside a function lives in that function's chunk only.
    assert not any(n in {"Local", "m"} for _, n in names)


def test_long_functions_are_split_with_overlap() -> None:
    parsed = parse_python("pkg/client.py", SOURCE)
    parts = [
        c
        for c in chunk_python("pkg/client.py", SOURCE, parsed)
        if c.symbol is not None and parsed.symbols[c.symbol].name == "big"
    ]
    assert len(parts) == 3
    assert [c.part for c in parts] == ["1/3", "2/3", "3/3"]
    assert all(c.end_line - c.start_line + 1 <= FUNCTION_WINDOW for c in parts)
    assert parts[1].start_line == parts[0].start_line + FUNCTION_WINDOW - FUNCTION_OVERLAP
    assert parts[-1].end_line == parsed.symbols[parts[0].symbol or 0].end_line


def test_class_skeleton_elides_bodies_and_long_signatures() -> None:
    parsed = parse_python("pkg/client.py", SOURCE)
    skeleton = next(
        c.text
        for c in chunk_python("pkg/client.py", SOURCE, parsed)
        if c.kind == "class" and c.symbol is not None and parsed.symbols[c.symbol].name == "Client"
    )
    lines = skeleton.split("\n")
    assert lines[0] == "class Client:"
    assert "    timeout = 5" in lines
    assert "    retries = 3" in lines
    assert "        self.arg0 = arg0" not in lines  # method body elided
    assert '        """Build it."""' in lines  # first docstring line kept
    assert "        arg9: int = 9," not in lines  # a 12-line signature is shortened
    assert "    def short(self): return 2" in lines
    assert "    class Inner:" in lines
    assert "            return 1" not in lines


def test_header_outlines_the_file() -> None:
    parsed = parse_python("pkg/client.py", SOURCE)
    header = chunk_python("pkg/client.py", SOURCE, parsed)[0]
    assert header.kind == "header"
    assert (header.start_line, header.end_line) == (1, len(split_lines(SOURCE)))
    text = header.text.split("\n")
    assert text[0] == "File pkg/client.py (module pkg.client)"
    assert "Utilities for clients." in text
    assert "class Client" in text
    assert "    def short(self)" in text
    assert "def outer()" in text
    assert not any("Local" in line for line in text)


def test_module_level_code_is_chunked() -> None:
    parsed = parse_python("pkg/client.py", SOURCE)
    module = [c for c in chunk_python("pkg/client.py", SOURCE, parsed) if c.kind == "module"]
    assert module[0].text.startswith('"""Utilities for clients."""\nimport os')
    assert any("__main__" in c.text for c in module)


def test_empty_and_blank_files_have_no_chunks() -> None:
    assert chunk_python("pkg/__init__.py", "", parse_python("pkg/__init__.py", "")) == []
    assert chunk_python("a.py", "\n\n", parse_python("a.py", "\n\n")) == []
    assert chunk_text("") == []


def test_text_windows_cut_at_headings() -> None:
    sections = [
        f"# Section {s}\n" + "".join(f"line {s}.{i}\n" for i in range(25)) for s in range(4)
    ]
    text = "\n".join(sections)
    chunks = chunk_text(text)
    assert_every_line_covered(text, chunks)
    assert all(c.end_line - c.start_line + 1 <= TEXT_WINDOW for c in chunks)
    lines = split_lines(text)
    # Every window after the first starts at a heading or right after a blank line.
    for c in chunks[1:]:
        assert (
            lines[c.start_line - 1].startswith("# Section") or not lines[c.start_line - 2].strip()
        )
    assert all(lines[c.end_line - 1].strip() for c in chunks)  # no trailing blank lines


def test_identifiers_are_split_for_full_text() -> None:
    assert split_identifiers("AsyncClient.send(HTTPTransport)") == (
        "AsyncClient Async Client send HTTPTransport HTTP Transport"
    )
    assert "load_dotenv" in search_text("src/dotenv/main.py", "dotenv.main.load_dotenv", "")


def test_embed_input_carries_a_context_header() -> None:
    chunk = ChunkDraft("function", 10, 20, "def f():\n    " + "x" * 5000, symbol=1, part="2/3")
    text = embed_input("pkg/mod.py", chunk, "pkg.mod.f")
    first, body = text.split("\n", 1)
    assert first == "pkg/mod.py:10-20 pkg.mod.f (function) part 2/3"
    assert max(len(line) for line in body.split("\n")) <= 1000
