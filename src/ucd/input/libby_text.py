"""Libby reader document parsers. Never execute reader JavaScript.

The eData decoding algorithm follows libby-archiver 0.4.0 (MIT).
See THIRD_PARTY_NOTICES.md.
"""

import base64
import json
import re
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any

import tinycss2  # type: ignore[import-untyped]

from ucd.exceptions import ServiceResponseError
from ucd.input.libby_spreads import BodyShape
from ucd.text import document_text

# Restricted string-array reader: accepts quoted JS strings, never expressions.
_STRING = re.compile(r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*' """, re.X | re.S)
_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
# Observed reader wrapper: the function parameter is bound directly to eData.
# Recognize this fixed structure and read its literal argument without eval.
_WRAPPED_EDATA = re.compile(
    r"""
    \(\s*function\s*\(\s*(?P<argument>[A-Za-z_$][\w$]*)\s*\)\s*\{
    \s*try\s*\{\s*Object\.defineProperty\s*\(\s*window\s*,
    \s*(?P<quote>['"])eData(?P=quote)\s*,\s*\{
    \s*value\s*:\s*(?P=argument)\s*,
    \s*writable\s*:\s*true\s*,
    \s*enumerable\s*:\s*true\s*,
    \s*configurable\s*:\s*true\s*\}\s*\)\s*;?\s*\}
    \s*catch\s*\(\s*[A-Za-z_$][\w$]*\s*\)\s*\{
    \s*window\.eData\s*=\s*(?P=argument)\s*;?\s*\}
    \s*\}\s*\)\s*\(\s*(?P<array>\[)
    """,
    re.X,
)


# Given a quoted JavaScript string literal, remove its delimiters and interpret supported
# escapes. Return the decoded string.
def _js_string(literal: str) -> str:
    body = literal[1:-1]
    output: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        index += 1
        if char != "\\":
            if char in "\r\n":
                raise ValueError
            output.append(char)
            continue
        if index >= len(body):
            raise ValueError
        escaped = body[index]
        index += 1
        if escaped in "xu":
            count = 2 if escaped == "x" else 4
            digits = body[index : index + count]
            if len(digits) != count or not re.fullmatch(r"[0-9a-fA-F]+", digits):
                raise ValueError
            output.append(chr(int(digits, 16)))
            index += count
        elif escaped in "\\/'\"":
            output.append(escaped)
        elif escaped in _ESCAPES:
            output.append(_ESCAPES[escaped])
        else:
            raise ValueError
    return "".join(output)


# Given a bracketed array literal, parse its comma-separated string literals and return the
# decoded strings in a Python list[str].
#
# For example, if passed the literal string:
#   '[ "happy", "apple", "cart" ]'
# (as you might find in javascript or Python source code), this returns the Python list:
#   [ "happy", "apple", "cart" ].
def _string_array(literal: str) -> list[str]:
    body = literal[1:-1].strip()
    if not body:
        return []
    values: list[str] = []
    while body:
        match = _STRING.match(body)
        if match is None:
            raise ValueError
        values.append(_js_string(match.group()))
        body = body[match.end() :].lstrip()
        if not body:
            break
        if not body.startswith(","):
            raise ValueError
        body = body[1:].lstrip()
    return values


# Given HTML and the offset of the opening bracket, scan past quoted strings to the closing
# bracket. Return the original slice including both brackets.
def _embedded_array(html: str, start: int) -> str:
    """Read the literal array, ignoring brackets inside quoted strings."""
    index = start + 1
    while index < len(html):
        while index < len(html) and html[index].isspace():
            index += 1
        # This if statement is where the return value is found: the index of the
        # closing bracket.
        if index < len(html) and html[index] == "]":
            return html[start : index + 1]
        match = _STRING.match(html, index)
        if match is None:
            raise ValueError
        index = match.end()
        while index < len(html) and html[index].isspace():
            index += 1
        if index < len(html) and html[index] == "]":
            return html[start : index + 1]
        if index >= len(html) or html[index] != ",":
            raise ValueError
        index += 1
    raise ValueError


# Given reader HTML and the book identifier, locate the opening bracket captured as "array",
# decode the embedded data and return the openbook dictionary from the JSON envelope.
def decode_openbook(html: str, buid: str) -> dict[str, Any]:
    """Decode the embedded eData envelope without eval or reader execution."""

    # This finds a section of the html that looks like this:
    #
    #   window.eData = [ "s1", "s2", "s3\x08s4" ]
    #
    # After this re.search, match.start("array") will point to the location in the html
    # that contains the starting bracket.
    # I will be using the above example throughout the code as illustration.
    match = re.search(r"window\.eData\s*=\s*(?P<array>\[)", html)
    if match is None:
        match = _WRAPPED_EDATA.search(html)
    if match is None:
        raise ServiceResponseError("Reader page has no recognized openbook envelope.")

    try:
        # buid must match /^[A-Za-z0-9-]+$/. The use of fullmatch means the entire string
        # must match the regex.
        if not re.fullmatch(r"[A-Za-z0-9-]+", buid):
            raise ValueError

        # This simply reverses the string in 'buid'. For example, it would turn
        # 'Hello-99' into '99-elloH'.
        key = buid[::-1]

        # This next call will take the raw HTML, find the definition of
        # window.eData there,] and then concat all of the values of that
        # definition into a str, separated by a double-quote, like this,
        # presented here as a Python string. This will also interpret any \x or
        # \o codes and turn them into the actual byte, not the four-character
        # string representing it.: The example string would look like this
        #
        # Index | Value
        #     0 | s
        #     1 | 1
        #     2 | "
        #     3 | s
        #     4 | 2
        #     5 | "
        #     6 | s
        #     7 | 3
        #     8 | \x08
        #     9 | s
        #    10 | 4
        #
        data = '"'.join(_string_array(_embedded_array(html, match.start("array"))))
        if not data:
            raise ValueError

        # Initializing the output list. It will be built in the next loop.
        output: list[str] = []

        # Enumerate, here, creats a list of indexes and charascters just like
        # the one seen above.
        #
        for index, char in enumerate(data):
            # Use index as an offset into the key string, and pick out a single char.
            # Use mod so as to not overflow the index into the key
            digit_index = index % len(key)
            digit = key[digit_index]

            # digit is now just a single character chosen from the key. As the
            # loop proceeds, the vars will take on these values, assuming the
            # key is '54321':
            #
            # index | char | digit
            # --------------------
            #     0 |    s |     5
            #     1 |    1 |     4
            #     2 |    " |     3
            #     3 |    s |     2
            #     4 |    2 |     1
            #     5 |    " |     5
            #     6 |    s |     4
            #     7 |    3 |     3
            #     8 | \x08 |     2
            #     9 |    s |     1
            #    10 |    4 |     5
            #
            code = ord(char)
            if digit in "123456789":
                code += (index + int(digit)) % 94
                if code > 126:
                    code = code % 126 + 32
            output.append(chr(code))

            # If the value of digit is not a number from 1-9, the original character
            # is passed through unchanged. If it is, a little bit of adding and mod
            # math results in a changed character.
            #
            # The above is just a simple caesar-style cipher. I'll walk through
            # examples below. All strings will be in single quotes, and ints
            # are unquoted.
            #
            # index | char | digit | code | (index+int(digit))%94 | code' | code'' | char(code'')
            #     0 |  's' |   '5' |  115 |      0          5  =5 |   120 |    120 | 'x'
            #     1 |  '1' |   '4' |   49 |      1          4  =5 |    54 |     54 | '6'
            #     2 |  '"' |   '3' |   34 |      2          3  =5 |    39 |     39 | "'"
            #     3 |  's' |   '2' |  115 |      3          2  =5 |   120 |    120 | "x"
            #     4 |  '2' |   '1' |   50 |      4          1  =5 |    55 |     55 | '7'
            #     5 |  '"' |   '5' |   34 |      5          5 =10 |    44 |     44 | ','
            #     6 |  's' |   '4' |  115 |      6          4 =10 |   125 |    125 | '}'
            #     7 |  '3' |   '3' |   51 |      7          3 =10 |    61 |     61 | '='
            #     8 | '\x08' | '2' |    8 |      8          2 =10 |    18 |     18 | '\x18'
            #     9 |  's' |   '1' |  115 |      9          1 =10 |   125 |    125 | '~'
            #    10 |  '4' |   '5' |   52 |     10          5 =15 |    67 |     67 | 'C'
            #
            # So in this case, output becomes:
            #
            #  [ 'x', '6', '\'', 'x', '7', ',', '}', '=', "\x18", '~', 'C' ]
            #
            # Extending this further for more examples, here's what happens when
            # code is increased by (index+int(digit)) and the result is more than
            # 126:
            #
            #    11 |  '~' |   '4' |  126 |     11          4 =15 |   141 |     47 | '/'
            #                                                                 (141
            #                                                                % 126
            #                                                                    =
            #                                                                   15
            #                                                                 + 32
            #                                                                    =
            #                                                                   47
            #
            # And here's what eventually happens once the index gets up to around 94:
            #
            #    89 | ...      '1' | ...        89          1 =90 | ...
            #    90 | ...      '5' | ...        90          5 = 1 | ...
            #

        text = document_text(base64.b64decode("".join(output), validate=True), kind="json")
        envelope = json.loads(text)
        openbook = envelope.get("b") if isinstance(envelope, dict) else None
        if not isinstance(openbook, dict):
            raise ValueError
        return openbook
    except (ValueError, UnicodeError, OverflowError):
        raise ServiceResponseError("Cannot decode the reader's openbook envelope.") from None


_READER_ANNOTATIONS = {"data-loc", "data-epub-type"}


class ComponentHTML(HTMLParser):
    """Keep image references, element IDs, and stylesheet/base locations."""

    # With no caller arguments, initialize the HTML parser and empty reference collections on
    # this instance. Return None.
    def __init__(self) -> None:
        super().__init__()
        self.stylesheets: list[str] = []
        self.ids: set[str] = set()
        self.base: str | None = None
        # Some publishers put the page image directly in XHTML instead of CSS.
        # Keep these references transient, like stylesheet and base URLs.
        self.images: list[str] = []
        self.svg_images: list[str] = []
        self.body_shape = BodyShape()
        self.svg_nodes: list[tuple[str, dict[str, str | None]]] = []
        self._svg_stack: list[str] = []
        self._svg_invalid = False
        self._non_page_text = False
        self._text_context: str | None = None
        self._wrapper_count = 0
        self._svg_wrapper_invalid = False
        self._blank_invalid = False
        self._script_count = 0
        self._decoded_body = False

    # Given a tag name and attribute pairs, record IDs, image references, stylesheets and the
    # document base on this parser. Return None.
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.body_shape.start(tag, attrs)
        fields = dict(attrs)
        if tag == "script":
            self._script_count += 1
        if (
            tag not in {"html", "head", "title", "meta", "base", "link", "script", "body", "div"}
            or (tag == "html" and set(fields) & {"class", "id", "style", "hidden"})
            or any(name.startswith("on") for name in fields)
            or (tag == "meta" and (fields.get("http-equiv") or "").lower() == "refresh")
        ):
            self._blank_invalid = True
        if tag in {"title", "script", "style"}:
            self._text_context = tag
        if tag == "svg" or self._svg_stack:
            if len(fields) != len(attrs):
                self._svg_invalid = True
            self.svg_nodes.append((tag, fields))
            self._svg_stack.append(tag)
        elif tag == "div":
            self._wrapper_count += 1
            if set(fields) - {"class"} - _READER_ANNOTATIONS or self._wrapper_count > 1:
                self._svg_wrapper_invalid = True
        elif tag == "body":
            if set(fields) - _READER_ANNOTATIONS:
                self._svg_wrapper_invalid = True
        elif tag == "html":
            if set(fields) & {"style", "hidden"}:
                self._svg_wrapper_invalid = True
        elif tag not in {"head", "title", "meta", "base", "link", "script"}:
            self._svg_wrapper_invalid = True
        identifier = fields.get("id")
        if identifier:
            self.ids.add(identifier)

        source = fields.get("src")
        if tag == "img" and source:
            self.images.append(source)

        svg_source = fields.get("href") or fields.get("xlink:href")
        if tag == "image" and svg_source:
            self.svg_images.append(svg_source)

        href = fields.get("href")
        if tag == "link" and "stylesheet" in (fields.get("rel") or "").split() and href:
            self.stylesheets.append(href)

        if tag == "base" and href:
            if self.base is not None and self.base != href:
                raise ServiceResponseError("Component has conflicting document bases.")
            self.base = href

    def handle_endtag(self, tag: str) -> None:
        self.body_shape.end(tag)
        if self._text_context == tag:
            self._text_context = None
        if self._svg_stack:
            if tag != self._svg_stack[-1]:
                self._svg_invalid = True
            else:
                self._svg_stack.pop()

    def handle_data(self, data: str) -> None:
        if data.strip() and self._text_context is None:
            self.body_shape.text()
        if data.strip() and (self._svg_stack or self._text_context is None):
            self._non_page_text = True

    def is_blank_page(self, key: str) -> bool:
        """Recognize exactly one empty body div with the component identity."""
        shape = self.body_shape
        if (
            self._blank_invalid
            or self._non_page_text
            or shape.invalid
            or shape.stack
            or self._script_count != int(self._decoded_body)
        ):
            return False
        nodes = shape.nodes
        # The known encoded delivery wrapper may contain an empty outer body.
        # Only its decoded body is the actual page.
        if len(nodes) == 3 and self._decoded_body:
            outer = nodes[0]
            if outer.tag != "body" or outer.children or outer.text or outer.attrs:
                return False
            nodes = nodes[1:]
        if len(nodes) != 2:
            return False
        body, page = nodes
        return (
            body.tag == "body"
            and body.parent is None
            and len(body.children) == 1
            and not body.text
            and not (set(body.attrs) - _READER_ANNOTATIONS)
            and page.tag == "div"
            and not page.children
            and not page.text
            and page.identifier == key
            and page.classes == {key}
            and not (set(page.attrs) - {"id", "class"} - _READER_ANNOTATIONS)
        )

    def svg_page(self) -> tuple[str, tuple[int, int]]:
        """Accept only a standalone raster filling a simple SVG viewBox."""
        error = "Component is not one unambiguous full-page SVG image."
        if (
            self._svg_invalid
            or self._svg_stack
            or self._svg_wrapper_invalid
            or self._non_page_text
            or self._text_context is not None
            or self.images
            or len(self.svg_images) != 1
            or [tag for tag, _ in self.svg_nodes] != ["svg", "image"]
        ):
            raise ServiceResponseError(error)
        svg, image = (attributes for _, attributes in self.svg_nodes)
        if (
            set(svg)
            - {
                "xmlns",
                "xmlns:xlink",
                "version",
                "width",
                "height",
                "viewbox",
                "preserveaspectratio",
            }
            - _READER_ANNOTATIONS
            or set(image)
            - {
                "xmlns",
                "xmlns:xlink",
                "href",
                "xlink:href",
                "width",
                "height",
                "x",
                "y",
                "preserveaspectratio",
            }
            - _READER_ANNOTATIONS
        ):
            raise ServiceResponseError("SVG page has unsupported rendering attributes.")
        viewbox = (svg.get("viewbox") or "").split()
        if (
            len(viewbox) != 4
            or viewbox[:2] != ["0", "0"]
            or not all(re.fullmatch(r"[1-9][0-9]{0,7}", value) for value in viewbox[2:])
        ):
            raise ServiceResponseError(error)
        width, height = (int(value) for value in viewbox[2:])
        if (
            svg.get("width") not in {"100%", str(width)}
            or svg.get("height") not in {"100%", str(height)}
            or image.get("width") != str(width)
            or image.get("height") != str(height)
            or image.get("x", "0") != "0"
            or image.get("y", "0") != "0"
            or svg.get("preserveaspectratio", "xMidYMid meet") not in {"xMidYMid", "xMidYMid meet"}
            or image.get("preserveaspectratio", "xMidYMid meet")
            not in {"xMidYMid", "xMidYMid meet"}
            or (
                image.get("href")
                and image.get("xlink:href")
                and image["href"] != image["xlink:href"]
            )
        ):
            raise ServiceResponseError(error)
        return self.svg_images[0], (width, height)


def validate_svg_css(css: str) -> None:
    """Refuse CSS that could change the rendering of a standalone SVG page.

    Allow only simple layout resets, not an arbitrary browser cascade.
    """
    for rule in tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True):
        if rule.type == "at-rule" and rule.lower_at_keyword == "charset" and rule.content is None:
            continue
        if rule.type != "qualified-rule":
            raise ServiceResponseError("SVG page uses unsupported stylesheet rules.")
        for declaration in tinycss2.parse_declaration_list(
            rule.content, skip_comments=True, skip_whitespace=True
        ):
            if declaration.type != "declaration":
                raise ServiceResponseError("SVG page uses malformed stylesheet declarations.")
            name = declaration.lower_name
            value = tinycss2.serialize(declaration.value).strip()
            if name in {
                "margin",
                "padding",
                "margin-top",
                "margin-right",
                "margin-bottom",
                "margin-left",
                "padding-top",
                "padding-right",
                "padding-bottom",
                "padding-left",
            } and re.fullmatch(r"0(?:px|em|%)?(?:\s+0(?:px|em|%)?){0,3}", value):
                continue
            # Standalone wrappers contain no text; a zero font size is an
            # observed publisher reset, not an image transformation.
            if name == "font-size" and re.fullmatch(r"0(?:px|em|%)?", value):
                continue
            if name in {"width", "height"} and value in {"100%", "auto"}:
                continue
            if name == "display" and value == "block":
                continue
            raise ServiceResponseError("SVG page uses unsupported stylesheet declarations.")


# Given component HTML and optional reader key digits, parse the markup and any encoded body.
# Return the populated ComponentHTML parser.
def component_html(
    html: str,
    kdigits: Any = None,
    *,
    decoded_body: Callable[[bytes, str], None] | None = None,
) -> ComponentHTML:
    """Decode known component envelopes as data, never executing reader JS.

    cfc0 is base64, cfc1 swaps four-character groups, and cfc3 applies
    the reader's printable-ASCII shift using the openbook's kdigits key.
    """
    parsed = ComponentHTML()
    parsed.feed(html)
    calls = list(re.finditer(r"parent\.__bif_cfc(\d+)\s*\(", html))
    if not calls:
        return parsed
    if len(calls) != 1:
        raise ServiceResponseError("Component has multiple encoded bodies.")
    call = calls[0]
    version = call[1]
    if version not in {"0", "1", "3"}:
        raise ServiceResponseError("Unsupported fixed-layout component encoding.")
    try:
        tail = html[call.end() :]
        argument = re.match(r"\s*self\s*,\s*", tail)
        if argument is None:
            raise ValueError
        literal = _STRING.match(tail, argument.end())
        if literal is None or not re.match(r"\s*\)", tail[literal.end() :]):
            raise ValueError
        blob = _js_string(literal.group())
        if version == "1":
            blob = re.sub(r"(.)(.)(.)(.)", r"\4\2\3\1", blob)
        elif version == "3":
            if (
                not isinstance(kdigits, list)
                or not kdigits
                or not isinstance(kdigits[0], str)
                or not re.fullmatch(r"[0-9]+", kdigits[0])
            ):
                raise ServiceResponseError("Component encoding requires a valid reader key.")
            key = kdigits[0]
            output = []
            for index, char in enumerate(blob):
                code = ord(char)
                digit = int(key[index % len(key)])
                if digit:
                    code += (index + digit) % 94
                    if code > 126:
                        code = code % 126 + 32
                output.append(chr(code))
            blob = "".join(output)
        data = base64.b64decode(blob, validate=True)
        decoded = document_text(data, kind="html")
        if decoded_body is not None:
            decoded_body(data, decoded)
        parsed._decoded_body = True
        parsed.feed(decoded)
    except (ValueError, LookupError):
        raise ServiceResponseError("Cannot decode fixed-layout component markup.") from None
    return parsed


# Given CSS declaration tokens, ignore whitespace and comments and require a single URL. Return
# its text before resolving relative paths.
def _background_url(value: list[Any]) -> str:
    """Read one URL token, refusing layers or other background expressions."""
    tokens = [token for token in value if token.type not in {"whitespace", "comment"}]
    urls: list[str] = []

    for token in tokens:
        if token.type == "url":
            urls.append(token.value)
        elif token.type == "function" and token.lower_name == "url":
            arguments = [item for item in token.arguments if item.type != "whitespace"]
            if len(arguments) == 1 and arguments[0].type == "string":
                urls.append(arguments[0].value)

    if len(tokens) != 1 or len(urls) != 1 or not urls[0]:
        raise ServiceResponseError("Page background is not one unambiguous image URL.")

    return urls[0]


# Given stylesheet text and requested element IDs, check matching background rules for
# ambiguity. Return a mapping from matched IDs to image references.
def css_images(css: str, wanted: set[str]) -> dict[str, str]:
    """Accept plain ID selectors and one background URL; refuse ambiguity.

    This is a source mapping reader, not a browser cascade implementation.
    Unsupported rules targeting required pages fail instead of guessing.
    """
    result: dict[str, str] = {}

    for rule in tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True):
        if rule.type == "error":
            raise ServiceResponseError("Reader stylesheet is malformed.")

        # Conditional rules cannot supply an unconditional page mapping.
        if rule.type != "qualified-rule":
            if rule.type == "at-rule" and rule.content:
                nested = tinycss2.serialize(rule.content)
                if "background" in nested and any(
                    re.search(r"#" + re.escape(key) + r"\b", nested) for key in wanted
                ):
                    raise ServiceResponseError("Page images use unsupported conditional CSS.")
            continue

        # Ignore rules that do not describe background images.
        declarations = [
            d
            for d in tinycss2.parse_declaration_list(
                rule.content, skip_comments=True, skip_whitespace=True
            )
            if d.type == "declaration" and d.lower_name in {"background-image", "background"}
        ]
        if not declarations:
            continue

        # Only plain ID selectors bind a page to an image.
        selectors = tinycss2.serialize(rule.prelude).strip().split(",")
        targets = [s.strip()[1:] for s in selectors if re.fullmatch(r"#[\w-]+", s.strip())]
        relevant = wanted.intersection(targets)
        selector_text = tinycss2.serialize(rule.prelude)
        mentioned = {
            key for key in wanted if re.search(r"#" + re.escape(key) + r"\b", selector_text)
        }
        if mentioned != relevant:
            raise ServiceResponseError("Page images use unsupported CSS selectors.")
        if not relevant:
            continue

        for declaration in declarations:
            image_url = _background_url(declaration.value)

            for target in relevant:
                if target in result and result[target] != image_url:
                    raise ServiceResponseError("Conflicting page image mappings.")
                result[target] = image_url

    return result
