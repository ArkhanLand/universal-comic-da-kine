"""Resolve fixed-layout reader components to exact original image bytes.

The openbook spine establishes order and roles, but not image locations.
map_assets() fetches each component, decodes its HTML body, and connects the
expected page element to its stylesheet's background image. It validates the
complete mapping before download_image() is allowed to acquire an original.

The parser supports a single inline XHTML image, a standalone full-page
SVG raster wrapper, the observed page-element background convention with
plain CSS ID selectors, or a viewport-sized background with hidden
magnification aids. It does not render pages or implement a browser cascade;
ambiguous mappings fail rather than producing a guessed publication. Reader
URLs and component authorization remain ephemeral. Image redirects may use
the explicitly allowed asset CDN; documents stay on the reader origin.
"""

import re
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from PIL import Image, UnidentifiedImageError

from ucd.download.parallel import fetch_ordered
from ucd.exceptions import ServiceResponseError
from ucd.input.libby_blank import blank_viewport
from ucd.input.libby_overdrive_read import OverDriveReadClient, ReadRendition
from ucd.input.libby_sources import SourceCapture
from ucd.input.libby_spreads import SpreadStyles, spread_image
from ucd.input.libby_text import ComponentHTML, component_html, css_images, validate_svg_css
from ucd.models import DownloadedImageFile
from ucd.text import response_text


@dataclass(frozen=True)
class Asset:
    """One spine association; url is transient, path is safe provenance."""

    component: str
    index: int
    role: str
    path: str
    url: str = field(repr=False)
    svg_viewbox: tuple[int, int] | None = None
    css_viewport: tuple[int, int] | None = None
    blank_viewport: tuple[int, int] | None = None


def _component_keys(spine: list[dict[str, Any]]) -> set[str]:
    """Validate source document identities before fetching components.

    Publishers choose their own HTML or XHTML filenames. A filename is
    provenance, not proof that the document contains an element with the same
    name.
    Filename stems are only used by the supported CSS-background convention.
    """
    keys: set[str] = set()
    paths: set[str] = set()

    for part in spine:
        original = part.get("-odread-original-path", part.get("path"))
        if (
            not isinstance(original, str)
            or not re.fullmatch(r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.x?html", original)
            or any(segment in {".", ".."} for segment in original.split("/"))
        ):
            raise ServiceResponseError("Unsupported fixed-layout component path.")

        if original in paths:
            raise ServiceResponseError("Duplicate fixed-layout component identity.")

        paths.add(original)
        keys.add(Path(original).stem)

    return keys


def _load_component(
    reader: OverDriveReadClient,
    rendition: ReadRendition,
    origin: str,
    part: dict[str, Any],
    index: int,
    capture: SourceCapture | None,
) -> tuple[ComponentHTML, str, dict[str, Any] | None]:
    """Fetch and decode one authorized page document before mapping its image."""
    params = rendition.openbook.get("-odread-cmpt-params", [])
    url = urljoin(rendition.web_url, part["path"])

    # Authorization parameters follow source spine positions. They are used
    # only in this request and never copied into acquisition records.
    position = part.get("-odread-spine-position", index)
    if type(position) is not int or position < 0:
        raise ServiceResponseError("Invalid component source position.")

    if not isinstance(params, list):
        raise ServiceResponseError("Unsupported component authorization structure.")

    if position < len(params) and params[position]:
        if not isinstance(params[position], str) or urlsplit(url).query:
            raise ServiceResponseError("Malformed component authorization.")
        url += "?" + params[position]

    response = reader.resource(url, origin)
    html = response_text(response, kind="html")
    record = None
    if capture is not None:
        original = part.get("-odread-original-path", part["path"])
        record = capture.component(index, original, url, response.content, html)

    def retain_body(data: bytes, text: str) -> None:
        if capture is not None and record is not None:
            capture.decoded_body(record, data, text)

    document = component_html(
        html, rendition.openbook.get("-odread-kdigits"), decoded_body=retain_body
    )
    return document, url, record


def map_assets(
    reader: OverDriveReadClient,
    rendition: ReadRendition,
    progress: Callable[[int, int], None] | None = None,
    workers: int = 1,
    capture: SourceCapture | None = None,
) -> list[Asset]:
    """Map the entire ordered spine; fetch no image bytes during this phase."""
    roles = rendition.component_roles()

    book = rendition.openbook
    spine = book["spine"]
    if "narrative" not in roles:
        raise ServiceResponseError("Fixed-layout rendition has no narrative components.")

    # Establish roles and source identities before requesting documents.
    # Roles also support TOC covers and omitted linearity; do not reinterpret
    # raw landmark/linear fields independently during image mapping.
    origin = f"https://{urlsplit(rendition.web_url).hostname}"
    styles: dict[str, dict[str, str]] = {}
    stylesheet_text: dict[str, str] = {}
    stylesheet_receipts: dict[str, str] = {}
    svg_validated: set[str] = set()
    spread_styles: dict[str, SpreadStyles] = {}
    keys = _component_keys(spine)

    assets = []
    if progress:
        progress(0, len(spine))

    # Only independent component requests run in workers. Shared stylesheets
    # are resolved once by the consumer, avoiding races in the CSS cache.
    def fetch_component(
        index: int, part: dict[str, Any]
    ) -> tuple[ComponentHTML, str, dict[str, Any] | None]:
        return _load_component(reader, rendition, origin, part, index, capture)

    with closing(fetch_ordered(spine, fetch_component, workers)) as components:
        for index, (document, url, record) in components:
            part = spine[index]
            original = part.get("-odread-original-path", part["path"])
            key = Path(original).stem

            # Resolve markup relative to its validated document base.
            base = urljoin(url, document.base) if document.base else url
            reader.validate_resource(base, origin)

            # Retain linked CSS before attempting a supported page mapping.
            # The mapping parser must not decide what acquired source survives.
            if record is not None:
                record["stylesheets"] = []
            for href in document.stylesheets:
                stylesheet = urljoin(base, href)
                if stylesheet not in stylesheet_text:
                    response = reader.resource(stylesheet, origin)
                    if "text/css" not in response.headers.get("Content-Type", ""):
                        raise ServiceResponseError("Expected a reader stylesheet.")
                    css = response_text(response, kind="css")
                    stylesheet_text[stylesheet] = css
                    if capture is not None:
                        stylesheet_receipts[stylesheet] = capture.stylesheet(
                            stylesheet, response.content, css
                        )
                if capture is not None and record is not None:
                    record["stylesheets"].append(stylesheet_receipts[stylesheet])
                    capture.update_component(index, record)

            # A single img is a direct document-to-image association. Do not
            # assume it has an ID, or a name matching the component filename.
            # A standalone SVG wrapper may be reduced only when its image
            # exactly fills the viewBox. Compositions remain unsupported.
            svg_viewbox = None
            if document.svg_nodes or document.svg_images:
                source, svg_viewbox = document.svg_page()
                inline = {urljoin(base, source)}
            else:
                if len(document.images) > 1:
                    raise ServiceResponseError(
                        "Component is not one unambiguous inline page image."
                    )
                inline = {urljoin(base, source) for source in document.images}

            # The original CSS convention binds a filename to an element ID.
            # A separate, restricted spread policy handles class-based pages.
            spread = document.body_shape.has_spread and not inline and key not in document.ids
            if not inline and key not in document.ids and not spread:
                raise ServiceResponseError("Component markup lacks its expected page element.")

            mapped: set[str] = set()
            page_styles: list[SpreadStyles] = []
            for href in document.stylesheets:
                stylesheet = urljoin(base, href)
                if stylesheet not in styles:
                    css = stylesheet_text[stylesheet]
                    styles[stylesheet] = {
                        name: urljoin(stylesheet, ref)
                        for name, ref in css_images(css, keys).items()
                    }
                if svg_viewbox is not None and stylesheet not in svg_validated:
                    validate_svg_css(stylesheet_text[stylesheet])
                    svg_validated.add(stylesheet)
                if spread:
                    if stylesheet not in spread_styles:
                        spread_styles[stylesheet] = SpreadStyles(
                            stylesheet_text[stylesheet], stylesheet
                        )
                    page_styles.append(spread_styles[stylesheet])
                if key in document.ids and key in styles[stylesheet]:
                    mapped.add(styles[stylesheet][key])

            if inline and mapped:
                raise ServiceResponseError("Component mixes inline and background page images.")

            mapped.update(inline)
            css_viewport = None
            if spread:
                source, css_viewport = spread_image(
                    document.body_shape, page_styles, part.get("rendition-viewport")
                )
                mapped.add(source)
            if not mapped and document.is_blank_page(key):
                dimensions = blank_viewport(
                    document.body_shape.nodes,
                    [stylesheet_text[urljoin(base, href)] for href in document.stylesheets],
                    part.get("rendition-viewport"),
                )
                if roles[index] == "cover":
                    raise ServiceResponseError("A blank component cannot supply the cover.")
                assets.append(
                    Asset(original, index, roles[index], original, "", blank_viewport=dimensions)
                )
                if progress:
                    progress(index + 1, len(spine))
                continue
            if len(mapped) != 1:
                raise ServiceResponseError("Component lacks one unambiguous page image.")

            # A single validated association is retained in source spine order.
            image_url = mapped.pop()
            reader.validate_resource(image_url, origin)
            path = urlsplit(image_url).path
            if not re.fullmatch(r"/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+", path):
                raise ServiceResponseError("Image has an unsupported source path.")

            assets.append(
                Asset(original, index, roles[index], path, image_url, svg_viewbox, css_viewport)
            )
            # Report only a fully resolved component, including its stylesheet
            # and image association. This phase fetches documents, not images.
            if progress:
                progress(index + 1, len(spine))

    return assets


def download_image(
    reader: OverDriveReadClient, asset: Asset, origin: str, filename: Path
) -> DownloadedImageFile:
    """Acquire exact raster bytes or derive an explicitly proven blank page."""
    if asset.blank_viewport is not None:
        width, height = asset.blank_viewport
        filename = filename.with_suffix(".png")
        with Image.new("RGB", (width, height), "white") as canvas:
            canvas.save(filename, format="PNG")
        return DownloadedImageFile(filename, width, height, "image/png", "RGB")

    # The reader may redirect an image to its public CacheFly asset host.
    # Documents and stylesheets continue to require the reader origin.
    response = reader.resource(asset.url, origin, image_cdn=True)
    content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()

    expected = {"image/jpeg": ("JPEG", ".jpg"), "image/png": ("PNG", ".png")}
    if content_type not in expected:
        raise ServiceResponseError("Expected a supported original JPEG or PNG image.")

    # Decoding supplies properties; the response remains the saved source.
    try:
        with Image.open(BytesIO(response.content)) as image:
            image.load()
            if image.format != expected[content_type][0]:
                raise ServiceResponseError("Image bytes disagree with their content type.")
            width, height = image.size
            mode = image.mode
    except (OSError, ValueError, UnidentifiedImageError):
        raise ServiceResponseError("Reader returned an invalid image.") from None

    if asset.svg_viewbox is not None:
        vw, vh = asset.svg_viewbox
        # Aspect-ratio differences beyond a single source pixel would
        # make the viewport crop, distort, or letterbox the original.
        if abs(width * vh - height * vw) > max(vw, vh):
            raise ServiceResponseError("SVG page image disagrees with its viewBox aspect ratio.")

    if asset.css_viewport is not None:
        vw, vh = asset.css_viewport
        # The observed CSS pages use opaque JPEGs. The background color
        # cannot affect an opaque, viewport-filling image.
        if content_type != "image/jpeg" or abs(width * vh - height * vw) > max(
            vw, vh, width, height
        ):
            raise ServiceResponseError("CSS spread raster is not an opaque, viewport-aligned JPEG.")

    filename = filename.with_suffix(expected[content_type][1])
    filename.write_bytes(response.content)

    return DownloadedImageFile(filename, width, height, content_type, mode)
