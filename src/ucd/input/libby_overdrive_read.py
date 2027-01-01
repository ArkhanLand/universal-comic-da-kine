"""OverDrive Read fulfillment and metadata inspection (download routing pending).

The eData decoding algorithm follows libby-archiver 0.4.0 (MIT).
See THIRD_PARTY_NOTICES.md. No JavaScript from the service is executed.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx

from ucd.auth.libby import USER_AGENT, LibbyAuthenticationError
from ucd.exceptions import ServiceResponseError, UnavailableError
from ucd.input.libby_text import decode_openbook
from ucd.text import response_text


def _read_url(url: str, *, origin: str | None = None, image_cdn: bool = False) -> str:
    try:
        parts = urlsplit(url)
        valid = (
            parts.scheme == "https"
            and parts.username is None
            and parts.password is None
            and (
                re.fullmatch(r"dewey-[a-z0-9-]+\.read\.libbyapp\.com", parts.hostname or "")
                or (image_cdn and parts.hostname == "odrresources.cachefly.net")
            )
            and parts.port in (None, 443)
            and not parts.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise ServiceResponseError("Fulfillment did not provide a recognized HTTPS read host.")
    current_origin = f"https://{parts.hostname}"
    if (
        origin is not None
        and current_origin != origin
        and not (image_cdn and current_origin == "https://odrresources.cachefly.net")
    ):
        raise ServiceResponseError("Reader handshake redirected outside its read host.")
    return current_origin


def _cover_index(nav: Any, spine: list[dict[str, Any]]) -> int:
    """Resolve cover evidence without treating the first component as a cover."""
    if not isinstance(nav, dict):
        raise ServiceResponseError("Openbook has no cover navigation.")

    # Semantic landmarks take precedence. Preserve the existing landmark
    # interpretation without letting weaker TOC labels invalidate it.
    if "landmarks" in nav:
        landmarks = nav["landmarks"]
        if not isinstance(landmarks, list):
            raise ServiceResponseError("Openbook has malformed cover landmarks.")
        covers = [
            item for item in landmarks if isinstance(item, dict) and item.get("type") == "cover"
        ]
        # Do not conceal malformed or incomplete explicit landmark metadata
        # by falling back to the weaker TOC label.
        if len(covers) != 1:
            raise ServiceResponseError("Openbook does not identify one unambiguous cover.")
        reference = covers[0]
    else:
        # Some collections expose only a flat TOC with an entry titled
        # 'Cover'. This English label is an observed fallback, not an EPUB
        # semantic type. Inspect it only when landmarks are absent.
        toc = nav.get("toc", [])
        if not isinstance(toc, list):
            raise ServiceResponseError("Openbook has malformed cover navigation.")
        toc_covers = [
            item
            for item in toc
            if isinstance(item, dict)
            and isinstance(item.get("title"), str)
            and item["title"].strip().casefold() == "cover"
        ]
        if len(toc_covers) != 1:
            raise ServiceResponseError("Openbook does not identify one unambiguous TOC cover.")
        reference = toc_covers[0]

    # Both routes must identify exactly one component in the source spine.
    path = reference.get("path")
    target = path.split("#", 1)[0] if isinstance(path, str) else ""
    matched = [
        index
        for index, entry in enumerate(spine)
        if target
        and target in (entry.get("path"), entry.get("-odread-original-path"), entry.get("id"))
    ]
    if len(matched) != 1:
        raise ServiceResponseError("Cover navigation does not match one spine component.")
    return matched[0]


@dataclass(frozen=True)
class ReadRendition:
    """Ephemeral authorized rendition; never serialize this object wholesale."""

    web_url: str = field(repr=False)
    openbook: dict[str, Any] = field(repr=False)
    # A user selection is interpretation, not a change to the source map.
    cover_index: int | None = None

    publisher: str | None = None

    @property
    def inferred_cover(self) -> bool:
        """Recognize the observed Marvel collections after fixed-layout validation."""
        if self.cover_index is not None or (self.publisher or "").strip().casefold() != "marvel":
            return False
        nav = self.openbook.get("nav")
        if not isinstance(nav, dict) or "landmarks" in nav:
            return False
        toc = nav.get("toc")
        spine = self.openbook.get("spine", [])
        if not isinstance(toc, list) or not toc or len(spine) < 6:
            return False
        for number, entry in enumerate(spine, 1):
            if "linear" in entry or entry.get("path") != f"pages/{number}.xhtml":
                return False
        for item in toc:
            if not isinstance(item, dict) or not isinstance(item.get("title"), str):
                return False
            if item["title"].strip().casefold() == "cover" or item.get("type") == "cover":
                return False
            path = item.get("path")
            if not isinstance(path, str) or not path.strip():
                return False
        first_path: str = toc[0]["path"]
        if first_path in ("pages/5.xhtml", "pages/6.xhtml"):
            return True
        # A second observed collection has its credits on page 2 and begins
        # the narrative on page 3. The user confirmed the preceding cover.
        return (
            len(toc) >= 2
            and first_path == "pages/2.xhtml"
            and toc[0]["title"].strip().casefold() == "credits"
            and toc[1]["path"] == "pages/3.xhtml"
            and re.search(r"#\d+$", toc[1]["title"].strip()) is not None
        )

    def component_roles(self) -> tuple[Literal["cover", "narrative", "nonlinear"], ...]:
        """Resolve roles for inspection, mapping, and page-side selection.

        Keep the raw openbook intact: inferred defaults must not appear as
        explicit source metadata in retained provenance.
        """
        spine = self.openbook.get("spine")
        if not isinstance(spine, list) or not spine:
            raise ServiceResponseError("Openbook has no spine components.")
        if any(not isinstance(entry, dict) for entry in spine):
            raise ServiceResponseError("Openbook has a malformed spine.")
        if any(entry.get("rendition-layout") != "pre-paginated" for entry in spine):
            raise UnavailableError("This rendition is not supported fixed-layout OverDrive Read.")
        if any("linear" in entry and not isinstance(entry["linear"], bool) for entry in spine):
            raise ServiceResponseError("Openbook has invalid spine linearity.")

        if self.cover_index is None:
            cover = 0 if self.inferred_cover else _cover_index(self.openbook.get("nav"), spine)
            if spine[cover].get("linear") is True:
                raise ServiceResponseError("Cover navigation and spine semantics disagree.")
        else:
            # Only an explicit user choice may bypass automatic cover evidence.
            # It must still address a real fixed-layout spine component; all
            # source linearity values above must still be valid Booleans.
            if type(self.cover_index) is not int or not 0 <= self.cover_index < len(spine):
                raise ServiceResponseError(
                    f"Cover index must be between 0 and {len(spine) - 1} for this rendition."
                )
            cover = self.cover_index

        # EPUB itemrefs default to linear when the attribute is omitted.
        # Apply that same default to this reader projection, except for the
        # separately identified cover. Explicit false still means auxiliary.
        return tuple(
            "cover" if index == cover else "narrative" if entry.get("linear", True) else "nonlinear"
            for index, entry in enumerate(spine)
        )

    def summary(self) -> dict[str, str | int]:
        roles = self.component_roles()
        direction = self.openbook.get("i18n-page-progression-direction")
        return {
            "spine_components": len(roles),
            "cover_components": 1,
            "narrative_components": roles.count("narrative"),
            "nonlinear_components": len(roles) - roles.count("narrative"),
            "reading_direction": direction if direction in ("ltr", "rtl") else "unknown",
        }


class OverDriveReadClient:
    """Own transient read-host cookies; never forward the API bearer token."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def _get(self, url: str, origin: str, *, image_cdn: bool = False) -> httpx.Response:
        destination = _read_url(url, origin=origin, image_cdn=image_cdn)
        request = self.client.build_request(
            "GET",
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Origin": "https://libbyapp.com",
                "Accept": "*/*",
            },
        )
        request.headers.pop("Authorization", None)
        # Some reader image endpoints redirect to this public asset CDN.
        # It receives no session cookies, including cookies from client defaults.
        if destination == "https://odrresources.cachefly.net":
            request.headers.pop("Cookie", None)
        try:
            response = self.client.send(request, follow_redirects=False)
        except httpx.HTTPError:
            raise ServiceResponseError(
                "Unable to establish a secure read-host connection."
            ) from None
        if response.status_code in (401, 403):
            raise LibbyAuthenticationError(
                "Read-host authorization failed; rerun ucd init --service libby-overdrive."
            )
        if response.is_error:
            raise ServiceResponseError(f"Read-host request failed (HTTP {response.status_code}).")
        return response

    @staticmethod
    def validate_resource(url: str, origin: str) -> None:
        _read_url(url, origin=origin)

    def resource(self, url: str, origin: str, *, image_cdn: bool = False) -> httpx.Response:
        """Fetch a reader resource; only images may redirect to the asset CDN."""
        # Every initial association must still originate on the authorized
        # reader host. The CDN exception applies only after an image redirect.
        _read_url(url, origin=origin)
        for _ in range(8):
            response = self._get(url, origin, image_cdn=image_cdn)
            if response.is_redirect:
                location = response.headers.get("Location")
                if not location:
                    raise ServiceResponseError("Reader redirect has no target.")
                url = urljoin(url, location)
            elif response.status_code == 200:
                return response
            else:
                raise ServiceResponseError("Reader resource was not available.")
        raise ServiceResponseError("Too many redirects during reader acquisition.")

    def fetch_openbook(
        self,
        passport: dict[str, Any],
        *,
        cover_index: int | None = None,
        publisher: str | None = None,
        validate: bool = True,
    ) -> ReadRendition:
        urls = passport.get("urls")
        web = urls.get("web") if isinstance(urls, dict) else None
        message = passport.get("message")
        if not isinstance(web, str) or not isinstance(message, str) or not message:
            raise ServiceResponseError("Loan passport lacks read-host fulfillment information.")
        origin = _read_url(web)
        parsed = urlsplit(web)
        if parsed.query:
            raise ServiceResponseError("Loan passport has an unexpected reader URL.")
        url = web + "?" + message
        for _ in range(8):
            response = self._get(url, origin)
            if response.is_redirect:
                location = response.headers.get("Location")
                if not location:
                    raise ServiceResponseError("Reader handshake redirect has no target.")
                url = urljoin(url, location)
            else:
                break
        else:
            raise ServiceResponseError("Too many redirects during reader handshake.")
        response = self._get(web, origin)
        if response.status_code != 200:
            raise ServiceResponseError("Reader page was not available after fulfillment.")
        html = response_text(response, kind="html")
        buid = (parsed.hostname or "").split(".")[0].removeprefix("dewey-")
        rendition = ReadRendition(web, decode_openbook(html, buid), cover_index, publisher)
        # Inspection validates immediately. Ingestion can first preserve its
        # safe metadata projection even if page-role interpretation fails.
        if validate:
            rendition.summary()
        return rendition
