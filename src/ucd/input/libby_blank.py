"""Prove an empty fixed-layout page before deriving a white canvas.

This policy is intentionally not a renderer. It accepts a structurally
empty page whose applicable stylesheet rules cannot draw anything. The
white canvas is a documented static-output choice, never a source image.
"""

import re
from typing import Any

import tinycss2  # type: ignore[import-untyped]

from ucd.exceptions import ServiceResponseError
from ucd.input.libby_spreads import BodyNode

_SIMPLE = re.compile(r"(?P<tag>[A-Za-z][\w-]*|\*)?(?P<names>(?:[.#][\w-]+)*)")
_ZERO = r"0(?:px)?"
_ERROR = "Empty component uses unsupported blank-page styling."


def _matches(selector: str, node: BodyNode) -> bool:
    if re.fullmatch(r"body\s*>\s*div", selector):
        return node.tag == "div"
    match = _SIMPLE.fullmatch(selector)
    if match is None or not selector:
        raise ServiceResponseError(_ERROR)
    classes = set(re.findall(r"\.([\w-]+)", match["names"]))
    ids = set(re.findall(r"#([\w-]+)", match["names"]))
    return (
        match["tag"] in (None, "*", node.tag)
        and classes <= node.classes
        and ids <= {node.identifier}
    )


def _neutral(name: str, value: str, viewport: tuple[int, int]) -> bool:
    width, height = viewport
    if name in {"width", "height"}:
        return value == f"{width if name == 'width' else height}px"
    if name in {"margin", "padding", "border-width"}:
        return re.fullmatch(rf"{_ZERO}(?:\s+{_ZERO}){{0,3}}", value) is not None
    if name in {
        "margin-top",
        "margin-bottom",
        "margin-left",
        "margin-right",
        "padding-top",
        "padding-bottom",
        "padding-left",
        "padding-right",
    }:
        return re.fullmatch(_ZERO, value) is not None
    if name == "background-color":
        return value in {"transparent", "white", "#fff", "#ffffff", "rgb(255, 255, 255)"}
    if name in {"background", "background-image", "border"}:
        return value == "none"
    if name == "overflow":
        return value in {"hidden", "visible"}
    if name == "position":
        return value in {"static", "relative"}
    if name == "display":
        return value == "block"
    if name == "text-rendering":
        return value in {"auto", "optimizeSpeed", "optimizeLegibility", "geometricPrecision"}
    return False


def blank_viewport(nodes: list[BodyNode], sheets: list[str], viewport: Any) -> tuple[int, int]:
    """Require a bounded explicit viewport and no potentially painted CSS."""
    if not isinstance(viewport, dict):
        raise ServiceResponseError("Empty component lacks an explicit reader viewport.")
    w, h = viewport.get("width"), viewport.get("height")
    if type(w) is not int or type(h) is not int or w <= 0 or h <= 0 or w * h > 40_000_000:
        raise ServiceResponseError("Empty component has an invalid reader viewport.")
    size = (w, h)
    # HTML may be implicit in the delivery wrapper, but its styles still
    # affect the canvas. The actual body and div attributes were validated.
    candidates = [BodyNode("html", {}, None), *nodes]
    for sheet in sheets:
        for rule in tinycss2.parse_stylesheet(sheet, skip_comments=True, skip_whitespace=True):
            if rule.type == "at-rule" and rule.lower_at_keyword == "font-face":
                # No body text exists to render with a downloaded font.
                continue
            if (
                rule.type == "at-rule"
                and rule.lower_at_keyword == "charset"
                and rule.content is None
            ):
                continue
            if rule.type != "qualified-rule":
                raise ServiceResponseError(_ERROR)
            selectors = tinycss2.serialize(rule.prelude).strip().split(",")
            # Evaluate all selectors, including unsupported pseudo-elements.
            # Never let a matching simple selector hide a complex selector.
            matches = [
                _matches(selector.strip(), node) for selector in selectors for node in candidates
            ]
            if not any(matches):
                continue
            for decl in tinycss2.parse_declaration_list(
                rule.content, skip_comments=True, skip_whitespace=True
            ):
                if decl.type != "declaration" or not _neutral(
                    decl.lower_name, tinycss2.serialize(decl.value).strip(), size
                ):
                    raise ServiceResponseError(_ERROR)
    return size
