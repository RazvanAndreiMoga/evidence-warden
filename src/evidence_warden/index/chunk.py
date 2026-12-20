"""Split indexed files into chunks for search (spec, B6).

Every non-blank line appears verbatim in at least one chunk whose line range contains it. Class
skeletons and file headers are summaries on top of that coverage, not instead of it.
"""

import re
from dataclasses import dataclass

from evidence_warden.index.files import split_lines
from evidence_warden.index.parse import ParsedFile, ParsedSymbol

FUNCTION_MAX_LINES = 150
FUNCTION_WINDOW = 100
FUNCTION_OVERLAP = 10
GAP_WINDOW = 60
TEXT_WINDOW = 60
TEXT_CUT_SEARCH = 20
SKELETON_MAX_LINES = 150
HEADER_DOC_LINES = 30
HEADER_OUTLINE_LINES = 80
OUTLINE_SIGNATURE = 120
EMBED_MAX_CHARS = 24_000
EMBED_MAX_LINE = 1_000

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


@dataclass(frozen=True)
class ChunkDraft:
    kind: str  # header, function, class, module, text
    start_line: int
    end_line: int
    text: str
    symbol: int | None = None  # index in ParsedFile.symbols
    part: str | None = None  # "2/3" when a long function is split


def _windows(start: int, end: int, size: int, overlap: int = 0) -> list[tuple[int, int]]:
    """Inclusive line windows covering start..end."""
    out, step, cursor = [], size - overlap, start
    while True:
        out.append((cursor, min(cursor + size - 1, end)))
        if cursor + size - 1 >= end:
            return out
        cursor += step


def _verbatim(lines: list[str], start: int, end: int) -> str:
    return "\n".join(lines[start - 1 : end])


def _trimmed_runs(lines: list[str], covered: list[bool]) -> list[tuple[int, int]]:
    """Runs of uncovered lines, without blank lines at either end."""
    runs, start = [], None
    for number in range(1, len(lines) + 2):
        free = number <= len(lines) and not covered[number - 1]
        if free and start is None:
            start = number
        elif not free and start is not None:
            first, last = start, number - 1
            while first <= last and not lines[first - 1].strip():
                first += 1
            while last >= first and not lines[last - 1].strip():
                last -= 1
            if first <= last:
                runs.append((first, last))
            start = None
    return runs


def _skeleton(lines: list[str], parsed: ParsedFile, index: int) -> list[str]:
    """The class with each member's body replaced by `...` and long headers shortened."""
    cls = parsed.symbols[index]
    members = sorted(
        (s for s in parsed.symbols if s.parent == index and s.kind in {"method", "class"}),
        key=lambda s: s.start_line,
    )
    out: list[str] = []
    line = cls.start_line
    for member in members:
        out.extend(lines[line - 1 : member.start_line - 1])
        out.extend(_member_header(lines, member))
        line = member.end_line + 1
    out.extend(lines[line - 1 : cls.end_line])
    return out


def _member_header(lines: list[str], member: ParsedSymbol) -> list[str]:
    header = lines[member.start_line - 1 : member.header_end_line]
    if len(header) > 6:  # FastAPI-style signatures can run to hundreds of lines
        header = [*header[:3], _indent(header[-1]) + "    ...", header[-1]]
    body_indent = _indent(lines[member.header_end_line - 1]) + "    "
    out = list(header)
    if member.docstring:
        out.append(f'{body_indent}"""{member.docstring.split(chr(10))[0]}"""')
    if member.end_line > member.header_end_line:
        out.append(f"{body_indent}...")
    return out


def _indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _header(path: str, lines: list[str], parsed: ParsedFile) -> ChunkDraft:
    module = parsed.symbols[0]
    out = [f"File {path} (module {parsed.module})"]
    if module.docstring:
        out.extend(module.docstring.split("\n")[:HEADER_DOC_LINES])
    outline: list[str] = []
    for index, s in enumerate(parsed.symbols[1:], 1):
        if s.parent is None or _inside_function(parsed, index):
            continue
        depth = 0 if parsed.symbols[s.parent].kind == "module" else 1
        signature = (s.signature or s.name)[:OUTLINE_SIGNATURE]
        outline.append("    " * depth + signature)
    if outline:
        out.append("Defines:")
        out.extend(outline[:HEADER_OUTLINE_LINES])
        if len(outline) > HEADER_OUTLINE_LINES:
            out.append(f"... and {len(outline) - HEADER_OUTLINE_LINES} more")
    return ChunkDraft("header", 1, max(1, len(lines)), "\n".join(out), symbol=0)


def _inside_function(parsed: ParsedFile, index: int) -> bool:
    parent = parsed.symbols[index].parent
    while parent is not None:
        if parsed.symbols[parent].kind in {"function", "method"}:
            return True
        parent = parsed.symbols[parent].parent
    return False


def chunk_python(path: str, text: str, parsed: ParsedFile) -> list[ChunkDraft]:
    lines = split_lines(text)
    if not any(line.strip() for line in lines):
        return []
    chunks = [_header(path, lines, parsed)]
    covered = [False] * len(lines)

    def cover(start: int, end: int) -> None:
        for i in range(start - 1, min(end, len(lines))):
            covered[i] = True

    for index, symbol in enumerate(parsed.symbols):
        if symbol.parent is None or _inside_function(parsed, index):
            continue  # nested definitions live inside their function's chunk
        if symbol.kind in {"function", "method"}:
            span = symbol.end_line - symbol.start_line + 1
            windows = (
                [(symbol.start_line, symbol.end_line)]
                if span <= FUNCTION_MAX_LINES
                else _windows(symbol.start_line, symbol.end_line, FUNCTION_WINDOW, FUNCTION_OVERLAP)
            )
            for n, (start, end) in enumerate(windows, 1):
                part = f"{n}/{len(windows)}" if len(windows) > 1 else None
                chunks.append(
                    ChunkDraft("function", start, end, _verbatim(lines, start, end), index, part)
                )
            cover(symbol.start_line, symbol.end_line)
        elif symbol.kind == "class":
            skeleton = _skeleton(lines, parsed, index)
            for n, (first, last) in enumerate(_windows(1, len(skeleton), SKELETON_MAX_LINES), 1):
                part = f"{n}" if len(skeleton) > SKELETON_MAX_LINES else None
                chunks.append(
                    ChunkDraft(
                        "class",
                        symbol.start_line,
                        symbol.end_line,
                        "\n".join(skeleton[first - 1 : last]),
                        index,
                        part,
                    )
                )
            # Class-level lines (attributes, the class line) are in the skeleton verbatim.
            cover(symbol.start_line, symbol.end_line)

    for start, end in _trimmed_runs(lines, covered):
        for first, last in _windows(start, end, GAP_WINDOW):
            chunks.append(ChunkDraft("module", first, last, _verbatim(lines, first, last), 0))
    return chunks


def _is_cut(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith(("#", "[", "==", "--"))


def chunk_text(text: str) -> list[ChunkDraft]:
    lines = split_lines(text)
    chunks: list[ChunkDraft] = []
    start = 1
    while start <= len(lines):
        while start <= len(lines) and not lines[start - 1].strip():
            start += 1
        if start > len(lines):
            break
        end = min(start + TEXT_WINDOW - 1, len(lines))
        if end < len(lines):
            # Prefer to end just before a blank line or a heading in the window's last lines.
            for cut in range(end, max(start, end - TEXT_CUT_SEARCH), -1):
                if _is_cut(lines[cut]):  # lines[cut] is line number cut + 1
                    end = cut
                    break
        last = end
        while last > start and not lines[last - 1].strip():
            last -= 1
        chunks.append(ChunkDraft("text", start, last, _verbatim(lines, start, last)))
        start = end + 1
    return chunks


def split_identifiers(text: str) -> str:
    """Words for full-text search: identifiers, plus CamelCase parts (`AsyncClient Async Client`).

    Postgres already splits `snake_case` at underscores; it doesn't split CamelCase or dotted names.
    """
    out = []
    for word in _IDENT.findall(text):
        out.append(word)
        parts = _CAMEL.findall(word)
        if len(parts) > 1:
            out.extend(parts)
    return " ".join(out)


def search_text(path: str, qualname: str | None, text: str) -> str:
    return split_identifiers(f"{path} {qualname or ''} {text}")


def embed_input(path: str, chunk: ChunkDraft, qualname: str | None) -> str:
    """What the embedding model sees: a one-line context header, then the chunk text."""
    label = " ".join(
        x for x in (f"{path}:{chunk.start_line}-{chunk.end_line}", qualname, f"({chunk.kind})") if x
    )
    if chunk.part:
        label += f" part {chunk.part}"
    body = "\n".join(line[:EMBED_MAX_LINE] for line in chunk.text.split("\n"))
    return f"{label}\n{body}"[:EMBED_MAX_CHARS]
