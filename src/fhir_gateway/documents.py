"""Turn a report attachment (text, HTML, RTF, or PDF) into plain text for an agent."""

from __future__ import annotations

import io
import logging
import re
from html.parser import HTMLParser

logger = logging.getLogger(__name__)

MAX_BYTES = 5 * 1024 * 1024
MAX_CHARS = 20_000


class Unsupported(Exception):
    """The attachment cannot be read as text. The message is safe to show the agent."""


def to_text(content_type: str, data: bytes) -> str:
    """Plain text of an attachment. Raises Unsupported for other formats or empty results."""
    if len(data) > MAX_BYTES:
        raise Unsupported(f"the attachment is larger than {MAX_BYTES // (1024 * 1024)} MB")
    kind, _, params = content_type.partition(";")
    kind = kind.strip().lower()
    charset = _charset(params)
    if kind in {"text/plain", "text/markdown"}:
        text = data.decode(charset, errors="replace")
    elif kind in {"text/html", "application/xhtml+xml"}:
        text = _html_text(data.decode(charset, errors="replace"))
    elif kind in {"text/rtf", "application/rtf"}:
        text = _rtf_text(data.decode("latin-1"))
    elif kind == "application/pdf":
        text = _pdf_text(data)
    else:
        raise Unsupported(f"{kind or 'unknown'} attachments can't be read as text")
    text = _tidy(text)
    if not text:
        raise Unsupported("the attachment has no text (a scanned image, for example)")
    return text


def _charset(params: str) -> str:
    match = re.search(r"charset\s*=\s*\"?([\w.-]+)", params, re.IGNORECASE)
    if match is None:
        return "utf-8"
    try:
        "".encode(match.group(1))
    except LookupError:
        return "utf-8"
    return match.group(1)


def _tidy(text: str) -> str:
    """Collapse runs of spaces and blank lines."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    joined = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


_BLOCK = frozenset(
    {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section"}
)


class _Html(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "head"}:
            self._skip += 1
        elif tag in _BLOCK:
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head"}:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _html_text(markup: str) -> str:
    parser = _Html()
    parser.feed(markup)
    parser.close()
    return "".join(parser.parts)


# RTF groups that hold formatting tables, not document text.
_RTF_SKIP = frozenset(
    {"fonttbl", "colortbl", "stylesheet", "info", "pict", "header", "footer", "listtable"}
)
_RTF_TOKEN = re.compile(r"\\([a-z]+)(-?\d+)? ?|\\'([0-9a-f]{2})|\\(.)|([{}])|([^\\{}]+)", re.I)


def _rtf_text(source: str) -> str:
    """Text of an RTF document: control words dropped, paragraphs and escapes kept."""
    out: list[str] = []
    stack: list[bool] = []
    skipping = False
    fallback = 0  # characters after \uN that stand in for it in older readers
    for word, arg, hex_byte, symbol, brace, text in _RTF_TOKEN.findall(source):
        if fallback and (hex_byte or text):
            if hex_byte:
                fallback -= 1
                continue
            text, fallback = text[fallback:], max(0, fallback - len(text))
        if brace == "{":
            stack.append(skipping)
        elif brace == "}":
            skipping = stack.pop() if stack else False
        elif skipping:
            continue
        elif word:
            if word in _RTF_SKIP:
                skipping = True
            elif word in {"par", "line", "row"}:
                out.append("\n")
            elif word == "tab" or word == "cell":
                out.append(" ")
            elif word == "u" and arg:
                out.append(chr(int(arg) % 65536))
                fallback = 1
        elif hex_byte:
            out.append(bytes([int(hex_byte, 16)]).decode("cp1252", errors="replace"))
        elif symbol == "*":
            skipping = True
        elif symbol in {"\\", "{", "}"}:
            out.append(symbol)
        elif text:
            out.append(text.replace("\r", "").replace("\n", ""))
    return "".join(out)


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise Unsupported("the PDF is encrypted")
        return "\n\n".join(page.extract_text() or "" for page in reader.pages)
    except PdfReadError as exc:
        logger.info("report PDF could not be read: %s", type(exc).__name__)
        raise Unsupported("the PDF could not be read") from exc
