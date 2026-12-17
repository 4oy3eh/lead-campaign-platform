"""The visible text of an HTML page, with each character's offsets in the page.

The privacy filter's HTML policy (:attr:`shared.llm.pii.Policy.FULL_HTML`)
looks for names only in what a reader sees: the text nodes, plus the text
attributes ``alt``, ``title``, ``placeholder``, ``aria-label`` and
``content``. Tags, scripts, styles and comments stay out, so the language
model never reads markup, and links and form fields stay as they are.
Character references (``J&uuml;rgen``) are decoded, so a name written with
them is found too. :meth:`Visible.pieces` maps a span of the visible text
back to the page: one piece per text node it touches. :func:`decoded_page`
is the whole page with its references decoded, for finding a name in the
markup too.
"""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass

#: Content that is never visible: scripts, styles, SVG, templates, comments.
_HIDDEN = r"<(?P<hidden>script|style|svg|noscript|template)\b[^>]*>.*?</(?P=hidden)\s*>|<!--.*?-->"
#: A tag; ``[^<>]`` keeps the search linear on a page full of stray ``<``.
_TAG = r"<(?P<tag>[A-Za-z!/?][^<>]*)>"
_MARKUP = re.compile(f"{_HIDDEN}|{_TAG}", re.IGNORECASE | re.DOTALL)
_TEXT_ATTRIBUTE = re.compile(
    r"\b(?:alt|title|placeholder|aria-label|content)\s*=\s*(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)')",
    re.IGNORECASE)
_TAG_NAME = re.compile(r"/?\s*([A-Za-z][A-Za-z0-9]*)")
#: Tags that end a line of text: a name never runs across them.
_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "body", "br", "dd", "div", "dl", "dt", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "hr", "html", "li", "main", "nav",
    "ol", "option", "p", "section", "table", "td", "th", "title", "tr", "ul"})
_ENTITY = re.compile(r"&(?:#\d{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")
#: Offset of a character that stands for a tag: it maps to no text of the page.
_MARKUP_CHARACTER = -1


@dataclass(frozen=True)
class Visible:
    """The visible text of a page and where each of its characters came from.

    Attributes:
        text: The visible text; a tag between two text nodes is a space or,
            for a block tag, a line break.
        starts: Per character of *text*, the offset in the page where its
            source starts; ``-1`` for a character that stands for a tag.
        ends: Per character, the offset after its source (a decoded
            reference spans several characters of the page).
    """

    text: str
    starts: list[int]
    ends: list[int]

    def pieces(self, start: int, end: int) -> list[tuple[int, int]]:
        """The page ranges of the visible span ``[start, end)``.

        One range per run of characters that lie next to each other in the
        page; a tag inside the span splits it, so the tag stays. A range of
        white space only is left out.
        """
        pieces: list[tuple[int, int]] = []
        first = None
        for index in range(start, end + 1):
            joined = (index < end and first is not None and self.starts[index] != _MARKUP_CHARACTER
                      and self.starts[index] == self.ends[index - 1])
            if joined:
                continue
            if first is not None and self.text[first:index].strip():
                pieces.append((self.starts[first], self.ends[index - 1]))
            first = index if index < end and self.starts[index] != _MARKUP_CHARACTER else None
        return pieces


class _Builder:
    """Collects the visible text and its offsets, node by node."""

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.starts: list[int] = []
        self.ends: list[int] = []

    def markup(self, separator: str) -> None:
        """A tag between two text nodes, as *separator*."""
        self.chunks.append(separator)
        self.starts.append(_MARKUP_CHARACTER)
        self.ends.append(_MARKUP_CHARACTER)

    def text(self, page: str, start: int, end: int) -> None:
        """The text node ``page[start:end]``, its references decoded."""
        position = start
        for match in _ENTITY.finditer(page, start, end):
            self._plain(page, position, match.start())
            decoded = html_lib.unescape(match.group())
            if decoded == match.group():
                self._plain(page, match.start(), match.end())
            else:
                self.chunks.append(decoded)
                self.starts.extend([match.start()] * len(decoded))
                self.ends.extend([match.end()] * len(decoded))
            position = match.end()
        self._plain(page, position, end)

    def _plain(self, page: str, start: int, end: int) -> None:
        """Text without references: each character is itself."""
        if start < end:
            self.chunks.append(page[start:end])
            self.starts.extend(range(start, end))
            self.ends.extend(range(start + 1, end + 1))

    def result(self) -> Visible:
        """The collected text."""
        return Visible("".join(self.chunks), self.starts, self.ends)


def visible_text(page: str) -> Visible:
    """The visible text of *page* (HTML, or text with some markup in it).

    Args:
        page: The page as fetched, or a distilled part of it.

    Returns:
        The text nodes and text attributes, in page order, with offsets.
    """
    builder = _Builder()
    position = 0
    for match in _MARKUP.finditer(page):
        builder.text(page, position, match.start())
        builder.markup(_separator(match.group("tag")))
        if match.group("tag"):
            _attributes(builder, page, match)
        position = match.end()
    builder.text(page, position, len(page))
    return builder.result()


def decoded_page(page: str) -> Visible:
    """The whole of *page*, markup and scripts included, its character references decoded.

    For the search of a name found in the visible text in the rest of the
    page; every character keeps its offsets, so :meth:`Visible.pieces` maps
    a match back.
    """
    builder = _Builder()
    builder.text(page, 0, len(page))
    return builder.result()


def _attributes(builder: _Builder, page: str, tag: re.Match[str]) -> None:
    """The text attributes of *tag*, each on a line of its own."""
    for attribute in _TEXT_ATTRIBUTE.finditer(page, tag.start(), tag.end()):
        group = "double" if attribute.group("double") is not None else "single"
        builder.text(page, attribute.start(group), attribute.end(group))
        builder.markup("\n")


def _separator(tag: str | None) -> str:
    """A line break for a block tag or hidden content, a space for any other tag."""
    if tag is None:
        return "\n"
    name = _TAG_NAME.match(tag)
    return "\n" if name is None or name.group(1).lower() in _BLOCK_TAGS else " "
