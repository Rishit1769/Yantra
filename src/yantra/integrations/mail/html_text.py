"""Conservative stdlib HTML-to-text extractor shared by mail connectors.

Untrusted message HTML is reduced to bounded plain text. No remote images,
iframes or links are fetched or followed and scripts/styles/head content are
dropped before yielding text.
"""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Final

MAX_EXTRACTED_TEXT_LENGTH: Final = 200_000


class _TextExtractor(HTMLParser):
    """Conservative stdlib HTML-to-text extractor; never follows links or loads media."""

    _SKIP_TAGS = frozenset({"script", "style", "head", "title", "noscript"})
    _BLOCK_TAGS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        lowered = tag.lower()
        if lowered in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and lowered in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth == 0 and lowered in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def html_to_text(html: str) -> str:
    """Reduce untrusted HTML to bounded plain text without fetching anything."""

    extractor = _TextExtractor()
    try:
        extractor.feed(html)
        extractor.close()
    except Exception:
        # A malformed document still yields whatever bounded text was collected.
        pass
    raw = extractor.text()
    lines = [" ".join(line.split()) for line in raw.splitlines()]
    joined = "\n".join(line for line in lines if line)
    return joined[:MAX_EXTRACTED_TEXT_LENGTH]


__all__ = ["MAX_EXTRACTED_TEXT_LENGTH", "html_to_text"]
