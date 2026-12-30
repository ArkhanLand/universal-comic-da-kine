import json

import httpx
import pytest

from ucd.exceptions import ServiceResponseError
from ucd.text import document_text, parse_xml, response_text


# Reject accidental double decoding at the byte boundary.
def test_reject_decoded_string():
    with pytest.raises(TypeError, match="bytes"):
        document_text("already decoded")


# Check that the decoder consumes only the initial signature.
def test_only_one_leading_mark_is_removed():
    text = document_text("\ufeff\ufeffa\ufeffb".encode())
    assert text == "\ufeffa\ufeffb"


# With no fixtures, pass invalid UTF-8 to the decoder and check that it raises. Return None on
# success.
def test_strict_utf8():
    with pytest.raises(UnicodeDecodeError):
        document_text(b"\xff")


# Given an encoding, encode JSON and XML samples and check their parsed values. Return None on
# success.
@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_byte_documents(encoding):
    assert json.loads(document_text('{"title":"a\ufeffb"}'.encode(encoding), kind="json")) == {
        "title": "a\ufeffb"
    }
    assert (
        parse_xml(document_text("<Title>a\ufeffb</Title>".encode(encoding), kind="xml")).text
        == "a\ufeffb"
    )


# Check that JSON parsing preserves the first character of a field.
def test_decoded_documents_preserve_field_contents():
    assert json.loads(document_text('{"title":"\ufeffa"}'.encode(), kind="json")) == {
        "title": "\ufeffa"
    }


# Check Unicode and empty documents in each supported encoding.
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_document_signatures(encoding):
    text = "\ufeff雪📖"
    assert document_text(("\ufeff" + text).encode(encoding)) == text
    assert document_text("\ufeff".encode(encoding)) == ""


# Check that decoding preserves meaningful leading characters.
@pytest.mark.parametrize("prefix", ["\u200b", "\u200f", "\u2060", "\u00a0", "\n"])
def test_preserve_leading_content(prefix):
    text = prefix + "Title"
    assert document_text(text.encode("utf-8-sig")) == text


# Given a malformed response or unknown charset, check that decoding fails
# without silently inserting replacement characters. Return None on success.
@pytest.mark.parametrize("charset", ["utf-8", "unknown-encoding"])
def test_invalid_response_encoding(charset):
    response = httpx.Response(
        200, content=b"\xff", headers={"Content-Type": f"text/html; charset={charset}"}
    )
    with pytest.raises(ServiceResponseError, match="charset"):
        response_text(response)


# Given a declared legacy encoding, verify non-ASCII text survives ingestion.
@pytest.mark.parametrize(
    ("kind", "prefix"),
    [
        ("html", '<!-- <meta charset="ascii"> --><meta charset="windows-1252">'),
        ("html", '<meta http-equiv="Content-Type" content="text/html; charset=windows-1252">'),
        ("css", '@charset "windows-1252";'),
        ("xml", '<?xml version="1.0" encoding="windows-1252"?>'),
    ],
)
def test_declared_encoding(kind, prefix):
    raw = (prefix + "<Title>€</Title>").encode("cp1252")
    text = document_text(raw, kind=kind)
    assert text == prefix + "<Title>€</Title>"
    if kind == "xml":
        assert parse_xml(text).text == "€"


# Check that HTTP metadata takes precedence over an in-document declaration.
def test_transport_charset_precedence():
    response = httpx.Response(
        200,
        content=b'<meta charset="utf-8">\x80',
        headers={"Content-Type": "text/html; charset=windows-1252"},
    )
    text = response_text(response, kind="html")
    assert text.endswith("€")


# Check that all document kinds decode UTF-8 with or without a signature.
@pytest.mark.parametrize("kind", ["text", "html", "css", "json", "xml"])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_default_encoding(kind, encoding):
    assert document_text("雪📖".encode(encoding), kind=kind) == "雪📖"


# Verify that only an explicit charset changes how these bytes are decoded.
@pytest.mark.parametrize("kind, source", [("json", "{}"), ("xml", "<a/>")])
@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_no_encoding_guess(kind, source, encoding):
    raw = source.encode(encoding)
    assert document_text(raw, kind=kind) == raw.decode("utf-8-sig")
    assert document_text(raw, kind=kind, charset=encoding) == source


# Check the selected codec directly because both codecs produce identical
# strings for unsigned UTF-8 input.
@pytest.mark.parametrize("charset", [None, "UTF-8", "utf8", "utf_8", "utf-8-sig"])
def test_utf8_input_codec(charset):
    from unittest.mock import Mock

    raw = Mock(spec=bytes)
    raw.startswith.return_value = False
    raw.decode.return_value = "雪"
    assert document_text(raw, charset=charset) == "雪"
    raw.decode.assert_called_once_with("utf-8-sig")
