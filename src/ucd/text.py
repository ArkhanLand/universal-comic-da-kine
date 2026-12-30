"""Centralize document decoding and XML input safeguards."""

import codecs
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Literal

import httpx

from ucd.exceptions import ServiceResponseError

type DocumentKind = Literal["text", "html", "css", "xml", "json"]


class _HTMLCharset(HTMLParser):
    """Inspect early meta elements without treating comments or scripts as declarations."""

    charset: str | None = None

    # Read the first charset declaration from a meta tag and store it on the parser.
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta" or self.charset:
            return
        fields = dict(attrs)
        self.charset = fields.get("charset")
        if not self.charset and (fields.get("http-equiv") or "").lower() == "content-type":
            match = re.search(
                r"""\bcharset\s*=\s*["']?([\w.-]+)""", fields.get("content") or "", re.I
            )
            if match:
                self.charset = match[1]


# Given document bytes and their format, return the declared encoding if present.
def _declared_charset(data: bytes, kind: DocumentKind) -> str | None:
    if kind in ("xml", "html"):
        xml = re.match(rb"""<\?xml\s+[^?]*?\bencoding\s*=\s*["']([\w.-]+)["']""", data)
        if xml:
            return xml[1].decode("ascii")
    if kind == "html":
        probe = _HTMLCharset()
        # Latin-1 maps each byte to one character for scanning ASCII markup.
        probe.feed(data[:1024].decode("latin-1"))
        return probe.charset
    if kind == "css":
        css = re.match(rb'@charset "([\w.-]+)";', data[:1024])
        if css:
            return css[1].decode("ascii")
    return None


# Given document bytes and optional encoding hints, choose a strict decoder
# and return Unicode text. Use utf-8-sig when no encoding is specified.
def document_text(data: bytes, *, kind: DocumentKind = "text", charset: str | None = None) -> str:
    """Decode one complete byte string before passing it to a parser."""
    if not isinstance(data, bytes):
        raise TypeError("document_text requires bytes")
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return data.decode("utf-32")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig")
    encoding = charset or _declared_charset(data, kind)
    if not encoding or codecs.lookup(encoding).name == "utf-8":
        return data.decode("utf-8-sig")
    return data.decode(encoding)


# Decode a response body with its HTTP charset and return Unicode text.
# Keep potentially sensitive response data out of error messages.
def response_text(response: httpx.Response, *, kind: DocumentKind = "text") -> str:
    """Pass the response bytes and transport charset to the shared decoder."""
    try:
        return document_text(response.content, kind=kind, charset=response.charset_encoding)
    except (LookupError, ValueError):
        raise ServiceResponseError("Unsupported charset or invalid text in response.") from None


# Reject DTDs in decoded XML before entity expansion and return the root element.
def parse_xml(data: str) -> ET.Element:
    if "<!DOCTYPE" in data.upper():
        raise ValueError("DTDs are unsupported")
    return ET.fromstring(data)
