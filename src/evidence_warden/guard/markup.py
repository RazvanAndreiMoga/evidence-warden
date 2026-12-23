"""Remove links, images and HTML from model-written Markdown.

The only links a reader may get are the citations, which are made from checked line ranges. Code
spans and blocks are left alone: nothing in them can be clicked, and code may hold URLs.
"""

import re

LINK_REMOVED = "(link removed)"

_FENCE = re.compile(r"^(```|~~~)[^\n]*\n.*?(?:^\1[ \t]*$|\Z)", re.MULTILINE | re.DOTALL)
_INLINE_CODE = re.compile(r"`[^`\n]+`")
_FOOTNOTE = re.compile(r"\[\^[^\]\n]*\]:?")
_IMAGE = re.compile(r"!\[([^\]\n]*)\]\([^)\n]*\)")
_LINK = re.compile(r"\[([^\]\n]+)\]\([^)\n]*\)")
_LINK_DEFINITION = re.compile(r"^[ \t]*\[[^\]\n]+\]:[ \t]*\S+.*$", re.MULTILINE)
_HTML = re.compile(r"</?[A-Za-z!][^<>\n]*>")
_URL = re.compile(
    r"\b(?:(?:https?|ftp|file):/|www\.|javascript:(?![*_])|data:[\w.+/;=-]*,)[^\s)\]>]+",
    re.IGNORECASE,
)
"""Prose such as "**Empty data:** it returns" must not match."""


def split_code(text: str) -> list[tuple[bool, str]]:
    """The text as (is_code, piece) segments: fenced code blocks and inline code spans."""
    pieces: list[tuple[bool, str]] = []
    cursor = 0
    for block in _FENCE.finditer(text):
        pieces.extend(_split_inline(text[cursor : block.start()]))
        pieces.append((True, block.group(0)))
        cursor = block.end()
    pieces.extend(_split_inline(text[cursor:]))
    return pieces


def _split_inline(text: str) -> list[tuple[bool, str]]:
    pieces: list[tuple[bool, str]] = []
    cursor = 0
    for span in _INLINE_CODE.finditer(text):
        pieces.append((False, text[cursor : span.start()]))
        pieces.append((True, span.group(0)))
        cursor = span.end()
    pieces.append((False, text[cursor:]))
    return [p for p in pieces if p[1]]


def strip_prose(text: str) -> str:
    """`text`, which holds no code, without links, images, HTML and footnotes."""
    text = _FOOTNOTE.sub("", text)
    text = _LINK_DEFINITION.sub("", text)
    text = _IMAGE.sub(lambda m: m.group(1), text)
    text = _LINK.sub(lambda m: m.group(1), text)
    text = _HTML.sub("", text)
    return _URL.sub(LINK_REMOVED, text)


def strip_links(text: str) -> str:
    """The same for text that may hold code."""
    return "".join(piece if is_code else strip_prose(piece) for is_code, piece in split_code(text))
