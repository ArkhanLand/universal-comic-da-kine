"""Retain acquired publication documents independently of page mapping.

The reader delivery envelope is not a publication asset. Keep its markup
without runtime scripts or authorization-bearing URL components, and keep
the decoded publisher body separately. These are inert archival data, not
documents to execute in a browser.
"""

import hashlib
import json
import re
from datetime import UTC, datetime
from html import escape, unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import tinycss2  # type: ignore[import-untyped]
from tinycss2.serializer import serialize_string_value  # type: ignore[import-untyped]

from ucd.download.cache import sharded_path
from ucd.download.images import _atomic_write


# Keep publisher paths, fragments and ordinary public hyperlinks. Never retain
# the reader's session-specific host, a URL query, or userinfo.
def _reference(value: str) -> str:
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme.lower() in {"javascript", "vbscript"}:
        return ""
    if parts.scheme.lower() == "data":
        return value
    if not parts.query and not parts.netloc and "?" not in value:
        return value
    host = parts.hostname or ""
    if (
        host.endswith(".read.libbyapp.com")
        or parts.username is not None
        or parts.password is not None
    ):
        return parts.path + ("#" + parts.fragment if parts.fragment else "")
    return parts._replace(query="").geturl()


def _css_source(css: str) -> str:
    """Remove URL authorization without discarding layout or OCR rules."""
    tokens = tinycss2.parse_component_value_list(css)
    changed = False

    def visit(items: list[Any], *, url_context: bool = False) -> None:
        nonlocal changed
        imported = False
        for token in items:
            if token.type == "at-keyword":
                imported = token.lower_value == "import"
            elif token.type == "literal" and token.value == ";":
                imported = False
            if token.type in {"url", "string"}:
                old = token.value
                # Strings may be @import targets, quoted url() arguments or
                # ordinary text. Only URL-like strings need redaction.
                if (
                    token.type == "url"
                    or url_context
                    or imported
                    or re.search(r"https?://|^//|\?[^\s]*=", old)
                ):
                    new = _reference(old)
                    if old != new:
                        changed = True
                        token.value = new
                        quoted = '"' + serialize_string_value(new) + '"'
                        token.representation = (
                            "url(" + quoted + ")" if token.type == "url" else quoted
                        )
            elif token.type == "function":
                visit(token.arguments, url_context=token.lower_name == "url")
            elif token.type in {"{} block", "[] block", "() block"}:
                visit(token.content)
            elif token.type == "error":
                # A malformed URL token cannot safely preserve its argument.
                changed = True

    visit(tokens)
    return tinycss2.serialize(tokens) if changed else css


_ATTR = re.compile(r"""(?P<name>[^\s=/<>"']+)(?:\s*=\s*(?P<value>"[^"]*"|'[^']*'|[^\s>]+))?""")
_URL_ATTRIBUTES = {
    "href",
    "src",
    "xlink:href",
    "poster",
    "action",
    "formaction",
    "data",
    "cite",
    "longdesc",
    "background",
    "manifest",
    "xml:base",
}


class _MarkupSource(HTMLParser):
    """Edit only unsafe spans, retaining original markup spelling and text."""

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=False)
        self.source = source
        self.lines = [0] + [m.end() for m in re.finditer("\n", source)]
        self.edits: list[tuple[int, int, str]] = []
        self.script: int | None = None
        self.in_style = False

    def _position(self) -> int:
        line, col = self.getpos()
        return self.lines[line - 1] + col

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        start = self._position()
        raw = self.get_starttag_text()
        assert raw is not None
        if tag == "script":
            self.script = start
            return
        if tag == "style":
            self.in_style = True
        if tag == "meta" and (dict(attrs).get("http-equiv") or "").lower() == "refresh":
            self.edits.append((start, start + len(raw), ""))
            return

        name_end = re.match(r"<[^\s/>]+", raw)
        assert name_end is not None
        for match in _ATTR.finditer(raw, name_end.end()):
            name = match["name"].lower()
            literal = match["value"]
            if name.startswith("on"):
                self.edits.append((start + match.start(), start + match.end(), ""))
                continue
            if literal is None:
                continue
            old = unescape(literal[1:-1] if literal[0] in "\"'" else literal)
            if name in _URL_ATTRIBUTES:
                new = _reference(old)
            elif name == "style":
                new = _css_source(old)
            elif name == "srcset":
                # Reader URL queries must not survive in alternative image
                # references. Keep the candidate names and descriptors.
                new = re.sub(r"[^\s,]+", lambda m: _reference(m[0]), old)
            else:
                # Custom attributes can contain embedded absolute links (for
                # example JSON annotation data). Preserve the rest verbatim.
                new = re.sub(r"""https?://[^\s<>"']+""", lambda m: _reference(m[0]), old)
            if old != new:
                self.edits.append(
                    (
                        start + match.start("value"),
                        start + match.end("value"),
                        '"' + escape(new, quote=True) + '"',
                    )
                )

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag == "script":
            raw = self.get_starttag_text()
            assert raw is not None and self.script is not None
            self.edits.append((self.script, self.script + len(raw), ""))
            self.script = None
        if tag == "style":
            self.in_style = False

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self.script is not None:
            end = self.source.find(">", self._position()) + 1
            self.edits.append((self.script, end, ""))
            self.script = None
        if tag == "style":
            self.in_style = False

    def handle_data(self, data: str) -> None:
        if self.in_style:
            cleaned = _css_source(data)
            if cleaned != data:
                start = self._position()
                self.edits.append((start, start + len(data), cleaned))

    def cleaned(self) -> str:
        self.feed(self.source)
        self.close()
        if self.script is not None:
            self.edits.append((self.script, len(self.source), ""))
        result = self.source
        for start, end, replacement in sorted(self.edits, reverse=True):
            result = result[:start] + replacement + result[end:]
        return result


def _source_path(url: str) -> str:
    return urlsplit(url).path


class SourceCapture:
    """Content-addressed source objects with independent per-fetch receipts.

    Component receipts are independent files so worker threads can retain
    successfully fetched documents before the ordered mapping consumer runs.
    """

    def __init__(self, root: Path, capture: str) -> None:
        self.root = root
        self.directory = root / "source-captures" / capture

    def _object(self, data: bytes, text: str, *, kind: str) -> dict[str, Any]:
        cleaned = _css_source(text) if kind == "css" else _MarkupSource(text).cleaned()
        # Preserve original encoding and bytes when no sanitization is needed.
        # Sanitized projections are explicitly UTF-8, not raw source bytes.
        saved = data if cleaned == text else cleaned.encode("utf-8")
        digest = hashlib.sha256(saved).hexdigest()
        path = sharded_path(self.root, "source-objects", digest, "." + kind)
        if not path.exists() or path.read_bytes() != saved:
            _atomic_write(path, saved)
        return {
            "object": path.relative_to(self.root).as_posix(),
            "sha256": digest,
            "byte_count": len(saved),
            "source_sha256": hashlib.sha256(data).hexdigest(),
            "source_byte_count": len(data),
            "representation": "original" if saved == data else "sanitized-utf8",
        }

    def _receipt(self, path: Path, record: dict[str, Any]) -> None:
        _atomic_write(path, json.dumps(record, indent=2).encode("utf-8"))

    def component(
        self, index: int, original: str, url: str, data: bytes, text: str
    ) -> dict[str, Any]:
        record = {
            "schema_version": 1,
            "spine_index": index,
            "component": original,
            "source_path": _source_path(url),
            "fetched_at": datetime.now(UTC).isoformat(),
            "document": self._object(data, text, kind="html"),
        }
        self.update_component(index, record)
        return record

    def update_component(self, index: int, record: dict[str, Any]) -> None:
        self._receipt(self.directory / "components" / f"{index:06}.json", record)

    def decoded_body(self, record: dict[str, Any], data: bytes, text: str) -> None:
        record["decoded_body"] = self._object(data, text, kind="html")
        self.update_component(record["spine_index"], record)

    def stylesheet(self, url: str, data: bytes, text: str) -> str:
        path = self.directory / "stylesheets" / f"{uuid4().hex}.json"
        self._receipt(
            path,
            {
                "schema_version": 1,
                "source_path": _source_path(url),
                "fetched_at": datetime.now(UTC).isoformat(),
                "document": self._object(data, text, kind="css"),
            },
        )
        return path.relative_to(self.root).as_posix()
