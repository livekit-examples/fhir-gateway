"""Report attachments as plain text."""

from __future__ import annotations

import io

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from fhir_gateway.documents import MAX_BYTES, Unsupported, to_text

_BS = "\\"


def test_html_keeps_text_and_line_breaks_and_drops_scripts_and_styles() -> None:
    markup = (
        b"<html><head><title>x</title><style>p{color:red}</style></head><body>"
        b"<h1>CT Chest</h1><p>IMPRESSION:&nbsp;No acute findings.</p>"
        b"<table><tr><td>A</td><td>B</td></tr></table><script>bad()</script></body></html>"
    )
    assert to_text("text/html; charset=utf-8", markup) == (
        "CT Chest\n\nIMPRESSION: No acute findings.\n\nA B"
    )


def test_rtf_drops_tables_and_control_words_and_decodes_escapes() -> None:
    source = (
        "{" + _BS + "rtf1" + _BS + "ansi{" + _BS + "fonttbl{" + _BS + "f0 Arial;}}"
        "{" + _BS + "colortbl;" + _BS + "red0;}" + _BS + "f0 FINDINGS:" + _BS + "par "
        "Normal caf" + _BS + "'e9 " + _BS + "u8211? done" + _BS + "par}"
    )
    assert to_text("text/rtf", source.encode("latin-1")) == "FINDINGS:\nNormal café – done"


def test_plain_text_collapses_blank_runs_and_honors_the_charset() -> None:
    assert to_text("text/plain", b"one\n\n\n\ntwo   three") == "one\n\ntwo three"
    assert to_text("text/plain; charset=latin-1", "café".encode("latin-1")) == "café"


def test_pdf_text_is_extracted() -> None:
    assert "No acute findings" in to_text("application/pdf", _pdf("IMPRESSION: No acute findings"))


@pytest.mark.parametrize(
    ("content_type", "data", "message"),
    [
        ("image/jpeg", b"\xff\xd8", "can't be read as text"),
        ("application/pdf", b"not a pdf", "could not be read"),
        ("text/plain", b"   \n ", "has no text"),
        ("text/plain", b"x" * (MAX_BYTES + 1), "larger than 5 MB"),
    ],
)
def test_unreadable_attachments_say_why(content_type: str, data: bytes, message: str) -> None:
    with pytest.raises(Unsupported, match=message):
        to_text(content_type, data)


def _pdf(line: str) -> bytes:
    """A one-page PDF with `line` in Helvetica."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=100)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 10 50 Td ({line}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
