"""Recognize the observed static CSS spread with hidden magnification aids.

This is a deliberately narrow source mapping policy, not a CSS renderer.
A viewport-sized raster must be the only artwork in the normal reading
view. Optional zoom panels may reference that same raster, but visible text,
additional images, or uncertain CSS/layout fail rather than being flattened.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import tinycss2  # type: ignore[import-untyped]

from ucd.exceptions import ServiceResponseError

_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_ANNOTATIONS = {"data-loc", "data-epub-type", "mag:ordinal", "mag:target", "data-app-amzn-magnify"}
_IDENT = r"[A-Za-z0-9_-]+"
_SELECTOR = re.compile(rf"(?P<tag>[A-Za-z][A-Za-z0-9_-]*|\*)?(?P<names>(?:[.#]{_IDENT})*)")
_ZERO = re.compile(r"0(?:px|em|%)?")


@dataclass
class BodyNode:
    tag: str
    attrs: dict[str, str | None]
    parent: int | None
    text: bool = False
    children: list[int] = field(default_factory=list)

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())

    @property
    def identifier(self) -> str:
        return self.attrs.get("id") or ""


class BodyShape:
    """Track only body element ancestry and the presence, not content, of text."""

    def __init__(self) -> None:
        self.nodes: list[BodyNode] = []
        self.stack: list[int] = []
        self.invalid = False
        self.script_bodies: set[int] = set()

    def start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body":
            if self.stack:
                self.invalid = True
                self.stack.clear()
        elif not self.stack:
            return
        elif tag == "script":
            self.script_bodies.add(self.stack[0])
            return
        if len(dict(attrs)) != len(attrs):
            self.invalid = True
        parent = self.stack[-1] if self.stack else None
        index = len(self.nodes)
        self.nodes.append(BodyNode(tag, dict(attrs), parent))
        if parent is not None:
            self.nodes[parent].children.append(index)
        if tag not in _VOID:
            self.stack.append(index)

    def end(self, tag: str) -> None:
        if tag in _VOID or tag == "script" or not self.stack:
            return
        if self.nodes[self.stack[-1]].tag != tag:
            self.invalid = True
        else:
            self.stack.pop()

    def text(self) -> None:
        if self.stack:
            self.nodes[self.stack[-1]].text = True

    @property
    def has_spread(self) -> bool:
        return any(node.tag == "div" and "spread" in node.classes for node in self.nodes)


@dataclass(frozen=True)
class _Rule:
    tag: str
    classes: frozenset[str]
    ids: frozenset[str]
    declarations: dict[str, str]

    def matches(self, node: BodyNode) -> bool:
        return (
            self.tag in {"*", node.tag}
            and self.classes <= node.classes
            and self.ids <= {node.identifier}
        )


class SpreadStyles:
    """Index simple selectors once; reject uncertain rules rather than cascade."""

    def __init__(self, css: str, url: str) -> None:
        self.url = url
        self.rules: dict[str, list[_Rule]] = defaultdict(list)
        self.unsupported: list[frozenset[str]] = []
        self.body_child: dict[str, str] = {}
        for rule in tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True):
            if (
                rule.type == "at-rule"
                and rule.lower_at_keyword == "charset"
                and rule.content is None
            ):
                continue
            if rule.type != "qualified-rule":
                raise ServiceResponseError("CSS spread uses unsupported stylesheet rules.")
            declarations = _declarations(rule.content, url)
            for selector in tinycss2.serialize(rule.prelude).strip().split(","):
                selector = selector.strip()
                if re.fullmatch(r"body\s*>\s*div", selector):
                    _merge(self.body_child, declarations)
                    continue
                match = _SELECTOR.fullmatch(selector)
                if not match or not selector:
                    # An unsupported rule may be ignored only if its leading
                    # positive class/ID scope cannot occur in this document.
                    scope = re.match(rf"(?:[A-Za-z][A-Za-z0-9_-]*|\*)?(?:[.#]{_IDENT})+", selector)
                    unsupported_names = frozenset(
                        re.findall(rf"[.#]({_IDENT})", scope.group()) if scope else []
                    )
                    self.unsupported.append(unsupported_names)
                    continue
                names = match["names"]
                classes = frozenset(re.findall(rf"\.({_IDENT})", names))
                ids = frozenset(re.findall(rf"#({_IDENT})", names))
                tag = match["tag"] or "*"
                entry = _Rule(tag, classes, ids, declarations)
                if ids:
                    key = "#" + min(ids)
                elif classes:
                    key = "." + min(classes)
                else:
                    key = tag
                self.rules[key].append(entry)

    def properties(self, node: BodyNode) -> dict[str, str]:
        result: dict[str, str] = {}
        keys = {"*", node.tag, "#" + node.identifier, *("." + c for c in node.classes)}
        for key in keys:
            for rule in self.rules.get(key, []):
                if rule.matches(node):
                    _merge(result, rule.declarations)
        return result

    def validate_selectors(self, nodes: list[BodyNode]) -> None:
        names = {name for node in nodes for name in (node.classes | {node.identifier})}
        if any(not selector or selector <= names for selector in self.unsupported):
            raise ServiceResponseError(
                "CSS spread has unsupported selectors for its page elements."
            )


def _merge(result: dict[str, str], declarations: dict[str, str]) -> None:
    for name, value in declarations.items():
        if name in result and result[name] != value:
            raise ServiceResponseError("CSS spread has conflicting applicable declarations.")
        result[name] = value


def _declarations(content: list[Any], url: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for declaration in tinycss2.parse_declaration_list(
        content, skip_comments=True, skip_whitespace=True
    ):
        if declaration.type != "declaration":
            raise ServiceResponseError("CSS spread contains malformed declarations.")
        name = declaration.lower_name
        value = tinycss2.serialize(declaration.value).strip()
        if name == "background-image":
            tokens = [t for t in declaration.value if t.type not in {"whitespace", "comment"}]
            if len(tokens) != 1:
                raise ServiceResponseError("CSS spread background is not one image URL.")
            token = tokens[0]
            if token.type == "url":
                source = token.value
            elif token.type == "function" and token.lower_name == "url":
                args = [a for a in token.arguments if a.type != "whitespace"]
                if len(args) != 1 or args[0].type != "string":
                    raise ServiceResponseError("CSS spread background URL is not literal.")
                source = args[0].value
            else:
                raise ServiceResponseError("CSS spread background is not one image URL.")
            if not source:
                raise ServiceResponseError("CSS spread background URL is empty.")
            value = urljoin(url, source)
        _merge(result, {name: value})
    return result


def _viewport(value: Any) -> tuple[int, int]:
    if not isinstance(value, dict):
        raise ServiceResponseError("CSS spread lacks an explicit reader viewport.")
    width, height = value.get("width"), value.get("height")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ServiceResponseError("CSS spread has an invalid reader viewport.")
    return width, height


def _properties(node: BodyNode, styles: list[SpreadStyles]) -> dict[str, str]:
    result: dict[str, str] = {}
    for sheet in styles:
        _merge(result, sheet.properties(node))
    return result


def _visible_descendant(properties: dict[str, str]) -> None:
    # Only positioning and transparent OCR text are allowed in the visible
    # overlay tree. Additional artwork or styling must be interpreted by a
    # separate rendering policy.
    layout = {"position", "width", "height", "top", "left", "right", "bottom"}
    for name, value in properties.items():
        if name in layout:
            continue
        if name == "display" and value == "block":
            continue
        if name == "color" and value == "transparent":
            continue
        if name == "text-decoration" and value == "none":
            continue
        if name in {"margin", "margin-top", "padding"} and _ZERO.fullmatch(value):
            continue
        raise ServiceResponseError("CSS spread has a potentially visible overlay declaration.")


def spread_image(
    shape: BodyShape, styles: list[SpreadStyles], viewport: Any
) -> tuple[str, tuple[int, int]]:
    """Select a normal-view raster from a viewport-aligned spread component."""
    error = "Component is not one unambiguous CSS spread image."
    if shape.invalid or shape.stack or not styles:
        raise ServiceResponseError(error)
    nodes = shape.nodes
    roots = [i for i, node in enumerate(nodes) if node.tag == "body" and node.children]
    if len(roots) != 1:
        raise ServiceResponseError(error)
    body_index = roots[0]
    body = nodes[body_index]
    if body_index in shape.script_bodies or body.text or set(body.attrs) - _ANNOTATIONS:
        raise ServiceResponseError(error)
    if len(body.children) != 1:
        raise ServiceResponseError(error)
    root_index = body.children[0]
    wrapper: BodyNode | None = None
    if not nodes[root_index].classes:
        wrapper = nodes[root_index]
        if (
            wrapper.tag != "div"
            or wrapper.text
            or set(wrapper.attrs) - _ANNOTATIONS
            or len(wrapper.children) != 1
        ):
            raise ServiceResponseError(error)
        root_index = wrapper.children[0]
    root = nodes[root_index]
    names = root.classes
    if (
        root.tag != "div"
        or root.text
        or set(root.attrs) - {"class"} - _ANNOTATIONS
        or len(names) != 2
        or "spread" not in names
        or not any(re.fullmatch(r"spread[0-9]+", name) for name in names)
    ):
        raise ServiceResponseError(error)

    dimensions = _viewport(viewport)
    width, height = (f"{n}px" for n in dimensions)
    for sheet in styles:
        sheet.validate_selectors(nodes)
    body_css = _properties(body, styles)
    if (
        body_css.get("width") != width
        or body_css.get("height") != height
        or body_css.get("margin") not in {"0", "0px"}
        or body_css.get("border") not in {"none", "0"}
        or set(body_css) != {"width", "height", "margin", "border"}
        or (wrapper is not None and _properties(wrapper, styles))
    ):
        raise ServiceResponseError("CSS spread body is not aligned with its reader viewport.")
    # The observed direct-body-child rule establishes a relative container.
    # A direct .spread div wins on specificity for position (absolute);
    # an intervening plain wrapper instead retains this relative geometry.
    child_css: dict[str, str] = {}
    for sheet in styles:
        _merge(child_css, sheet.body_child)
    if child_css and child_css != {
        "position": "relative",
        "overflow": "hidden",
        "width": width,
        "height": height,
    }:
        raise ServiceResponseError("CSS spread direct body-child rule has unsupported geometry.")
    root_css = _properties(root, styles)
    expected = {
        "position": "absolute",
        "width": width,
        "height": height,
        "top": "0px",
        "left": "0px",
        "background-size": f"{width} {height}",
        "background-repeat": "no-repeat",
        "overflow": "hidden",
    }
    if any(root_css.get(name) != value for name, value in expected.items()) or set(root_css) - (
        expected.keys() | {"background-image", "background-color"}
    ):
        raise ServiceResponseError("CSS spread does not fill its reader viewport.")
    source = root_css.get("background-image")
    if not source:
        raise ServiceResponseError(error)

    def verify(index: int, hidden: bool, transparent: bool) -> None:
        node = nodes[index]
        if node.tag not in {"div", "a", "p", "br"} or set(node.attrs) - (
            {"class", "id", "href"} | _ANNOTATIONS
        ):
            raise ServiceResponseError(error)
        props = _properties(node, styles)
        hidden = hidden or props.get("display") == "none" or props.get("opacity") == "0"
        transparent = props.get("color", "transparent" if transparent else "") == "transparent"
        if "background-image" in props and (not hidden or props["background-image"] != source):
            raise ServiceResponseError("CSS spread has additional or visible background images.")
        if "background" in props:
            raise ServiceResponseError("CSS spread has an ambiguous background shorthand.")
        if not hidden:
            _visible_descendant(props)
            if (node.text and not transparent) or node.attrs.get("href"):
                raise ServiceResponseError("CSS spread has visible text or navigation content.")
        for child in node.children:
            verify(child, hidden, transparent)

    for child in root.children:
        verify(child, False, False)
    return source, dimensions
