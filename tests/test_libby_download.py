import base64
import hashlib
import json
import re
from copy import deepcopy
from io import BytesIO
from threading import Barrier, Event
from zipfile import ZipFile

import httpx
import pytest
from PIL import Image
from typer.testing import CliRunner

from tests.test_libby_read import BOOK, WEB, encoded_page
from ucd.auth.libby import (
    Connection,
    LibbyAuthenticationError,
    LibbyClient,
    Library,
    Session,
)
from ucd.cli import app
from ucd.exceptions import ServiceResponseError, UnavailableError
from ucd.input.libby_overdrive import LibbyOverDriveReadAdapter, bibliographic
from ucd.input.libby_text import component_html, css_images
from ucd.metadata import prepare_comic_metadata
from ucd.models import PartialDate
from ucd.output.cbz import write_cbz
from ucd.text import document_text, response_text


def jpeg(color, size=(100, 150)):
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return buffer.getvalue()


class Store:
    def select_loan(self, client, title_id, name):
        return (
            Connection("test", Library("test", "Test", "34"), "reference"),
            Session("private-token", "private-card"),
            {},
        )


class Server:
    def __init__(self):
        self.book = deepcopy(BOOK)
        self.book["spine"].append(
            {"path": "html/page010.xhtml", "linear": True, "rendition-layout": "pre-paginated"}
        )
        self.book["-odread-cmpt-params"] = ["secret=a", "secret=b", "secret=c"]
        self.catalog = {
            "id": "123",
            "title": "Test Book",
            "description": "<b>Description</b>",
            "publisher": {"name": "Publisher"},
            "imprint": {"name": "Imprint"},
            "publishDate": "2025-04",
            "series": "Series",
            "detailedSeries": {"seriesId": 12, "readingOrder": "9"},
            "languages": [{"id": "en"}],
            "creators": [{"name": "Artist", "role": "Illustrator"}],
        }
        self.images = {"cover.jpg": jpeg("red"), "z.jpg": jpeg("blue"), "a.jpg": jpeg("green")}
        self.calls = []
        self.fail = None
        self.css = (
            '#page010 {background-image: url("../images/a.jpg")}\n'
            "#cover {background-image: url(../images/cover.jpg)}\n"
            '#page002 {background-image: url("../images/z.jpg")}'
        )

    def handle(self, request):
        self.calls.append(request)
        assert "Authorization" not in request.headers
        path = request.url.path
        if path == "/":
            return httpx.Response(
                200,
                text=encoded_page(self.book),
                headers={
                    "Content-Type": "text/html",
                    "Set-Cookie": "read=private-cookie; Path=/; Secure",
                },
            )
        assert "read=private-cookie" in request.headers.get("Cookie", "")
        if path.startswith("/html/"):
            key = path.rsplit("/", 1)[1].split(".")[0]
            return httpx.Response(
                200,
                text=(f'<link rel="stylesheet" href="../styles/pages.css"><div id="{key}"></div>'),
            )
        if path == "/styles/pages.css":
            return httpx.Response(200, text=self.css, headers={"Content-Type": "text/css"})
        name = path.rsplit("/", 1)[1]
        if name == self.fail:
            return httpx.Response(500)
        assert name in self.images
        return httpx.Response(
            200, content=self.images[name], headers={"Content-Type": "image/jpeg"}
        )

    def adapter(self, tmp_path, monkeypatch, *, cover_index=None):
        monkeypatch.setattr(
            LibbyClient,
            "open_loan",
            lambda *a, **kw: {"urls": {"web": WEB}, "message": "message=private-fulfillment"},
        )
        monkeypatch.setattr(LibbyClient, "catalog_media", lambda *a: self.catalog)
        return LibbyOverDriveReadAdapter(
            store=Store(),
            api_client=httpx.Client(transport=httpx.MockTransport(self.handle)),
            read_client=httpx.Client(transport=httpx.MockTransport(self.handle)),
            cache_dir=tmp_path,
            cover_index=cover_index,
        )


def test_exact_order(tmp_path, monkeypatch):
    server = Server()
    updates = []
    adapter = server.adapter(tmp_path, monkeypatch)
    publication = adapter.get_publication("123", progress=lambda *args: updates.append(args))
    assert publication.cover.path.read_bytes() == server.images["cover.jpg"]
    assert [p.path.read_bytes() for p in publication.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ]
    assert [p.numbers for p in publication.narrative] == [(1,), (2,)]
    assert publication.reading_direction == "rtl"
    assert publication.first_page_side is None
    assert publication.publication_date == PartialDate(2025, 4)
    assert publication.issue_number is None
    assert publication.volume is None
    assert publication.creators[0].role == "artist"
    assert updates == [("Test Book", n, 3) for n in range(4)]
    output = tmp_path / "book.cbz"
    write_cbz(prepare_comic_metadata(publication), output)
    with ZipFile(output) as archive:
        assert archive.read("00000.jpg") == server.images["cover.jpg"]
        assert archive.read("00001.jpg") == server.images["z.jpg"]
        assert archive.read("00002.jpg") == server.images["a.jpg"]
    manifest = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert manifest["complete"]
    for record in manifest["assets"]:
        data = (tmp_path / "libby-overdrive/123" / record["object"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == record["sha256"]
        assert len(data) == record["byte_count"]
        receipt_path = tmp_path / "libby-overdrive/123" / record["acquisition"]
        assert json.loads(receipt_path.read_text())["sha256"] == record["sha256"]
    saved = "".join(p.read_text() for p in tmp_path.rglob("*.json"))
    for secret in (
        "private-token",
        "private-card",
        "private-cookie",
        "private-fulfillment",
        "synthetic-secret",
        "dewey-",
        "secret=a",
    ):
        assert secret not in saved


def test_cdn_originals(tmp_path, monkeypatch):
    server = Server()
    original_handler = server.handle

    def handler(request):
        if request.url.host == "odrresources.cachefly.net":
            server.calls.append(request)
            assert "Authorization" not in request.headers
            assert "Cookie" not in request.headers
            name = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(
                200, content=server.images[name], headers={"Content-Type": "image/jpeg"}
            )
        if request.url.path.startswith("/images/"):
            server.calls.append(request)
            return httpx.Response(
                302,
                headers={"Location": "https://odrresources.cachefly.net" + request.url.path},
            )
        return original_handler(request)

    server.handle = handler
    result = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert result.cover.path.read_bytes() == server.images["cover.jpg"]
    assert [p.path.read_bytes() for p in result.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ]
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert capture["complete"]
    for asset in capture["assets"]:
        content = (tmp_path / "libby-overdrive/123" / asset["object"]).read_bytes()
        assert hashlib.sha256(content).hexdigest() == asset["sha256"]


def test_mapping_counts(tmp_path, monkeypatch):
    server = Server()
    adapter = server.adapter(tmp_path, monkeypatch)
    events = []

    def mapped(title, completed, total):
        assert not any(r.url.path.endswith(".jpg") for r in server.calls)
        events.append((title, completed, total))

    adapter.mapping_progress = mapped
    adapter.get_publication("123")
    assert events == [("Test Book", count, 3) for count in range(4)]


def test_parallel_book(tmp_path, monkeypatch):
    server = Server()
    original_handler = server.handle
    documents = Barrier(3)
    images = Barrier(3)
    last_image = Event()

    def handler(request):
        if request.url.path.startswith("/html/"):
            documents.wait(timeout=5)
        if request.url.path.startswith("/images/"):
            images.wait(timeout=5)
            if request.url.path.endswith("cover.jpg"):
                assert last_image.wait(timeout=5)
            elif request.url.path.endswith("a.jpg"):
                last_image.set()
        return original_handler(request)

    server.handle = handler
    adapter = server.adapter(tmp_path, monkeypatch)
    adapter.workers = 3
    updates = []
    result = adapter.get_publication("123", progress=lambda *args: updates.append(args))
    assert result.cover.path.read_bytes() == server.images["cover.jpg"]
    assert [p.path.read_bytes() for p in result.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ]
    assert updates == [("Test Book", count, 3) for count in range(4)]
    assert sum(r.url.path == "/styles/pages.css" for r in server.calls) == 1
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert capture["complete"]
    assert [asset["spine_index"] for asset in capture["assets"]] == [0, 1, 2]


def test_parallel_failure(tmp_path, monkeypatch):
    server = Server()
    server.fail = "z.jpg"
    adapter = server.adapter(tmp_path, monkeypatch)
    adapter.workers = 3
    with pytest.raises(ServiceResponseError, match="HTTP 500"):
        adapter.get_publication("123")
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert not capture["complete"]
    assert [asset["role"] for asset in capture["assets"]] == ["cover"]
    stored = tmp_path / "libby-overdrive/123" / capture["assets"][0]["object"]
    assert stored.read_bytes() == server.images["cover.jpg"]


def test_cli_workers(tmp_path, monkeypatch):
    server = Server()
    adapter = server.adapter(tmp_path / "cache", monkeypatch)

    def factory(**kwargs):
        adapter.workers = kwargs["workers"]
        adapter.mapping_progress = kwargs["mapping_progress"]
        adapter.status = kwargs["status"]
        adapter.title_ready = kwargs["title_ready"]
        return adapter

    monkeypatch.setattr("ucd.cli.LibbyOverDriveReadAdapter", factory)
    result = CliRunner().invoke(
        app,
        [
            "download",
            "123",
            "--service",
            "libby-overdrive",
            "--workers",
            "3",
            "--output-dir",
            str(tmp_path / "output"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert adapter.workers == 3
    assert "Mapping: 3/3 (100%)" in result.output
    assert "Images: 3/3 (100%)" in result.output
    assert result.output.startswith("Acquiring Test Book\nGathering metadata....\n")
    archive = next((tmp_path / "output").glob("*.cbz"))
    with ZipFile(archive) as cbz:
        assert cbz.read("00001.jpg") == server.images["z.jpg"]


def test_cli_same_title_ids(tmp_path, monkeypatch):
    server = Server()
    output = tmp_path / "output"
    output.mkdir()
    legacy = output / "Avengers, Volume 1.cbz"
    legacy.write_bytes(b"existing archive")
    covers = {"123": jpeg("red"), "456": jpeg("yellow")}

    def factory(**kwargs):
        adapter = server.adapter(tmp_path / "cache", monkeypatch)

        def catalog_media(client, library, session, title_id):
            server.images["cover.jpg"] = covers[title_id]
            return {**server.catalog, "title": "Avengers, Volume 1", "id": title_id}

        monkeypatch.setattr(LibbyClient, "catalog_media", catalog_media)
        return adapter

    monkeypatch.setattr("ucd.cli.LibbyOverDriveReadAdapter", factory)
    runner = CliRunner()
    options = ["--service", "libby-overdrive", "--issue-delay", "0", "--output-dir", str(output)]
    result = runner.invoke(app, ["download", "123", "456", *options])
    assert result.exit_code == 0, result.output
    assert legacy.read_bytes() == b"existing archive"
    for title_id, cover in covers.items():
        with ZipFile(output / f"Avengers, Volume 1 [Libby {title_id}].cbz") as archive:
            assert archive.read("00000.jpg") == cover

    server.calls.clear()
    result = runner.invoke(app, ["download", "https://share.libbyapp.com/title/123", *options])
    assert result.exit_code == 0, result.output
    assert "Skipped existing output" in result.output
    assert not any(request.url.path.endswith(".jpg") for request in server.calls)
    assert len(list(output.glob("*.cbz"))) == 3


def test_partial_receipts(tmp_path, monkeypatch):
    server = Server()
    server.fail = "a.jpg"
    with pytest.raises(ServiceResponseError):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    records = list(tmp_path.glob("libby-overdrive/123/shards/acquisitions/*/*/*.json"))
    assert len(records) == 2
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert not capture["complete"]
    assert len(capture["assets"]) == 2
    server.fail = None
    server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert len(list(tmp_path.glob("libby-overdrive/123/shards/objects/*/*/*"))) == 3
    assert len(list(tmp_path.glob("libby-overdrive/123/shards/acquisitions/*/*/*.json"))) == 5


# Check that the stylesheet parser maps valid rules and rejects incomplete ones.
def test_css_leading_bom():
    assert css_images(document_text(b"\xef\xbb\xbf/* no page styles */\n", kind="css"), {"p"}) == {}
    assert css_images(
        document_text(b"\xef\xbb\xbf#p {background-image: url(a)}", kind="css"), {"p"}
    ) == {"p": "a"}
    with pytest.raises(ServiceResponseError, match="malformed"):
        css_images(document_text(b"\xef\xbb\xbf#unfinished", kind="css"), {"p"})


def test_map_before_images(tmp_path, monkeypatch):
    server = Server()
    server.css = server.css.replace("#page010", "#missing")
    with pytest.raises(ServiceResponseError, match="unambiguous"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert not any(r.url.path.startswith("/images/") for r in server.calls)


@pytest.mark.parametrize(
    "css",
    [
        "#p {background-image: url(a), url(b)}",
        "#p {background-image: url(a)} #p {background-image: url(b)}",
        "@media screen {#p {background-image: url(a)}}",
        "#p div {background-image: url(a)}",
    ],
    ids=["layers", "conflict", "media", "selector"],
)
def test_css_ambiguity(css):
    with pytest.raises(ServiceResponseError):
        css_images(css, {"p"})


def test_skip_before_images(tmp_path, monkeypatch):
    server = Server()
    adapter = server.adapter(tmp_path, monkeypatch)

    def skip(*args):
        raise FileExistsError("already.cbz")

    with pytest.raises(FileExistsError):
        adapter.get_publication("123", metadata_ready=skip)
    assert not any(r.url.path.startswith("/images/") for r in server.calls)


def test_rendition_roles(tmp_path, monkeypatch):
    server = Server()
    # Cover need not be first; narrative order follows spine, not filenames.
    server.book.pop("-odread-cmpt-params")
    server.book["spine"] = [
        server.book["spine"][2],
        server.book["spine"][0],
        server.book["spine"][1],
    ]
    result = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert [p.path.read_bytes() for p in result.narrative] == [
        server.images["a.jpg"],
        server.images["z.jpg"],
    ]


def test_mime_and_bytes(tmp_path, monkeypatch):
    server = Server()
    server.images["z.jpg"] = b"not an image"
    with pytest.raises(ServiceResponseError, match="invalid image"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert len(list(tmp_path.glob("libby-overdrive/123/shards/acquisitions/*/*/*.json"))) == 1


def test_foreign_image(tmp_path, monkeypatch):
    server = Server()
    server.css = server.css.replace("../images/z.jpg", "https://example.com/private")
    with pytest.raises(ServiceResponseError):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert all(r.url.host != "example.com" for r in server.calls)


def test_title_url(tmp_path, monkeypatch):
    adapter = Server().adapter(tmp_path, monkeypatch)
    assert adapter.matches_url("https://share.libbyapp.com/title/123")
    assert not adapter.matches_url("https://share.libbyapp.com/title/123?secret=x")
    assert adapter.get_publication("https://share.libbyapp.com/title/123").service_id == "123"


def test_date_precision():
    record = bibliographic("123", {"title": "A", "publishDate": "2025"}, {})
    assert record["publication_date"] == PartialDate(2025)


@pytest.mark.parametrize(
    "error", [LibbyAuthenticationError, UnavailableError], ids=["auth", "title"]
)
def test_cli_stop(tmp_path, monkeypatch, error):
    calls = []

    class Adapter:
        def __init__(self, **kw):
            pass

        def get_publication(self, source, **kw):
            calls.append(source)
            raise error("Test failure")

        def cleanup(self):
            pass

    monkeypatch.setattr("ucd.cli.LibbyOverDriveReadAdapter", Adapter)
    result = CliRunner().invoke(
        app,
        [
            "download",
            "1",
            "2",
            "--service",
            "libby-overdrive",
            "--continue-on-error",
            "--output-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 1
    assert calls == (["1"] if error is LibbyAuthenticationError else ["1", "2"])
    assert not list(tmp_path.glob("*.cbz"))


def test_cli_atomic(tmp_path, monkeypatch):
    server = Server()
    adapter = server.adapter(tmp_path, monkeypatch)
    monkeypatch.setattr("ucd.cli.LibbyOverDriveReadAdapter", lambda **kw: adapter)

    def fail(publication, destination, **kw):
        destination.write_bytes(b"partial")
        raise OSError("Disk full")

    monkeypatch.setattr("ucd.cli.write_cbz", fail)
    result = CliRunner().invoke(
        app,
        [
            "download",
            "123",
            "--service",
            "libby-overdrive",
            "--output-dir",
            str(tmp_path / "output"),
        ],
    )
    assert result.exit_code == 1
    assert not list((tmp_path / "output").iterdir())


def test_cache_where(tmp_path):
    result = CliRunner().invoke(app, ["cache", "where", "--cache-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert result.output.strip() == str(tmp_path)


def test_component_body():
    import base64
    import re

    body = '<div id="page002">Synthetic 漫画</div>'
    plain = base64.b64encode(body.encode()).decode()
    cipher = re.sub(r"(.)(.)(.)(.)", r"\4\2\3\1", plain)
    parsed = component_html(
        '<base target="_parent"><link rel="stylesheet" href="styles.css">'
        + "<script>parent.__bif_cfc1(self, '"
        + cipher
        + "')</script>"
    )
    assert parsed.ids == {"page002"}
    assert parsed.stylesheets == ["styles.css"]
    assert parsed.base is None


def test_document_base(tmp_path, monkeypatch):
    server = Server()
    handler = server.handle

    def based(request):
        response = handler(request)
        if request.url.path.startswith("/html/"):
            return httpx.Response(
                200,
                text='<base href="/">'
                + response.text.replace("../styles/pages.css", "styles/pages.css"),
            )
        return response

    server.handle = based
    assert len(server.adapter(tmp_path, monkeypatch).get_publication("123").narrative) == 2


def test_foreign_base(tmp_path, monkeypatch):
    server = Server()
    handler = server.handle

    def based(request):
        response = handler(request)
        if request.url.path.startswith("/html/"):
            return httpx.Response(200, text='<base href="https://example.com/">' + response.text)
        return response

    server.handle = based
    with pytest.raises(ServiceResponseError):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert all(r.url.host != "example.com" for r in server.calls)


class InlineServer(Server):
    """Synthetic publisher-named XHTML components, each with a direct image."""

    def __init__(self):
        super().__init__()
        self.component_images = {}
        for number, (part, image) in enumerate(
            zip(self.book["spine"], ("cover.jpg", "z.jpg", "a.jpg"), strict=True), start=1
        ):
            path = f"OEBPS/publisher_001_{number:03}_r1.xhtml"
            part["path"] = path
            self.component_images["/" + path] = image
        self.book["nav"]["landmarks"][0]["path"] = self.book["spine"][0]["path"]
        self.extra_markup = ""
        self.foreign = False
        self.base = None

    def handle(self, request):
        if request.url.path in self.component_images:
            self.calls.append(request)
            assert "Authorization" not in request.headers
            assert "read=private-cookie" in request.headers["Cookie"]
            assert request.url.params["secret"] in {"a", "b", "c"}
            name = self.component_images[request.url.path]
            source = f"images/{name}"
            if self.foreign:
                source = "https://example.com/private-image.jpg"
            base = f'<base href="{self.base}">' if self.base else ""
            return httpx.Response(
                200,
                text=(
                    base
                    + '<link rel="stylesheet" href="../styles/pages.css">'
                    + f'<img src="{source}"/>'
                    + self.extra_markup
                ),
            )
        if request.url.path == "/styles/pages.css":
            self.calls.append(request)
            return httpx.Response(
                200, text="img {width: 100%}", headers={"Content-Type": "text/css"}
            )
        return super().handle(request)


class SpreadServer(InlineServer):
    """A viewport background with hidden OCR and same-image zoom panels."""

    def __init__(self):
        super().__init__()
        for part in self.book["spine"]:
            part["rendition-viewport"] = {"width": 100, "height": 150}
        self.extra_markup = ""
        self.hidden_css = ".mag {display: none; border: 2px solid black}"
        self.overlay_url = None
        self.extra_css = ""
        self.root_width = 100
        self.wrapper = False

    def handle(self, request):
        if request.url.path in self.component_images:
            response = super().handle(request)
            page = list(self.component_images).index(request.url.path) + 1
            markup = (
                f'<div class="spread spread{page:03}" data-loc="8">'
                f'<div class="spread{page:03}_item1"><div class="mag-trigger">'
                '<a class="app-amzn-magnify"><p class="hidden-trigger">Synthetic OCR<br/>'
                "text</p></a></div></div>"
                f'<div class="mag spread{page:03}_mag1" id="mag1">'
                f'<div class="spread{page:03}_mag1_image"/></div>' + self.extra_markup + "</div>"
            )
            if self.wrapper:
                markup = f'<div data-loc="7">{markup}</div>'
            blob = base64.b64encode(('<body data-loc="6">' + markup + "</body>").encode()).decode()
            head = response.text.split("<img", 1)[0]
            return httpx.Response(
                200, text=head + f'<script>parent.__bif_cfc0(self, "{blob}")</script>'
            )
        if request.url.path == "/styles/pages.css":
            self.calls.append(request)
            css = (
                "body {width: 100px; height: 150px; margin: 0; border: none}"
                "body > div {position: relative; overflow: hidden; width: 100px; height: 150px}"
                f"div.spread {{position: absolute; width: {self.root_width}px; height: 150px; "
                "top: 0px; left: 0px; background-size: 100px 150px; "
                "background-repeat: no-repeat; overflow: hidden; background-color: white}"
                ".hidden-trigger {color: transparent; margin-top: 0em}"
                ".mag-trigger {width: 100%; height: 100%}"
                "a {text-decoration: none}"
                "a.app-amzn-magnify {display: block}" + self.hidden_css + self.extra_css
            )
            for page, name in enumerate(self.component_images.values(), 1):
                css += (
                    f"div.spread{page:03} {{background-image: url(../images/{name})}}"
                    f"div.spread{page:03}_item1 {{position: absolute; left: 12px}}"
                    f"div.spread{page:03}_mag1 {{position: absolute}}"
                    f"div.spread{page:03}_mag1_image {{background-image: url(../images/"
                    f"{self.overlay_url or name}); left: -12px}}"
                )
            return httpx.Response(200, text=css, headers={"Content-Type": "text/css"})
        return super().handle(request)


@pytest.mark.parametrize("wrapper", [False, True], ids=["direct", "wrapped"])
def test_css_spread_originals(tmp_path, monkeypatch, wrapper):
    server = SpreadServer()
    server.wrapper = wrapper
    result = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert result.cover.path.read_bytes() == server.images["cover.jpg"]
    assert [p.path.read_bytes() for p in result.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ]
    assert [r.url.path for r in server.calls if r.url.path.endswith(".jpg")] == [
        "/images/cover.jpg",
        "/images/z.jpg",
        "/images/a.jpg",
    ]
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert [asset["css_viewport"] for asset in capture["assets"]] == [[100, 150]] * 3


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("extra_markup", "<p>Visible text</p>"),
        ("hidden_css", ".mag {display: block}"),
        ("overlay_url", "other.jpg"),
        ("root_width", 99),
        ("extra_css", "div.spread {transform: rotate(10deg)}"),
        ("extra_css", ":not(.absent) {opacity: 0}"),
        ("extra_css", "body > div {transform: rotate(10deg)}"),
    ],
    ids=["text", "visible", "other", "width", "transform", "negation", "container"],
)
def test_css_spread_rejects(tmp_path, monkeypatch, attribute, value):
    server = SpreadServer()
    setattr(server, attribute, value)
    with pytest.raises(ServiceResponseError, match="CSS spread"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert not any(r.url.path.endswith(".jpg") for r in server.calls)


def test_css_spread_aspect(tmp_path, monkeypatch):
    server = SpreadServer()
    server.images["cover.jpg"] = jpeg("red", (120, 100))
    with pytest.raises(ServiceResponseError, match="viewport-aligned"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert not list(tmp_path.rglob("*.jpg"))


class SVGServer(InlineServer):
    """A standalone raster filling an SVG viewport, as observed in manga."""

    def __init__(self):
        super().__init__()
        self.svg_open = (
            '<svg version="1.1" width="100%" height="100%" viewBox="0 0 100 150" data-loc="9">'
        )
        self.image_attrs = 'width="100" height="150" data-loc="10"'
        self.svg_extra = ""
        self.wrapper_extra = ""
        self.svg_css = (
            '@charset "UTF-8"; html, body, div {margin: 0; padding: 0; font-size: 0} '
            "svg {margin: 0; padding: 0}"
        )

    def handle(self, request):
        if request.url.path in self.component_images:
            response = super().handle(request)
            name = self.component_images[request.url.path]
            encoded = (
                '<body data-epub-type="cover" data-loc="7"><div class="main" data-loc="8">'
                + self.svg_open
                + f'<image {self.image_attrs} xlink:href="images/{name}"/>'
                + self.svg_extra
                + "</svg>"
                + self.wrapper_extra
                + "</div></body>"
            )
            blob = base64.b64encode(encoded.encode()).decode()
            head = response.text.split("<img", 1)[0]
            return httpx.Response(
                200, text=head + f'<script>parent.__bif_cfc0(self, "{blob}")</script>'
            )
        if request.url.path == "/styles/pages.css":
            self.calls.append(request)
            return httpx.Response(200, text=self.svg_css, headers={"Content-Type": "text/css"})
        return super().handle(request)


def test_svg_originals(tmp_path, monkeypatch):
    server = SVGServer()
    result = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert result.cover.path.read_bytes() == server.images["cover.jpg"]
    assert [page.path.read_bytes() for page in result.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ]
    assert [page.numbers for page in result.narrative] == [(1,), (2,)]
    assert [r.url.path for r in server.calls if r.url.path.endswith(".jpg")] == [
        "/OEBPS/images/cover.jpg",
        "/OEBPS/images/z.jpg",
        "/OEBPS/images/a.jpg",
    ]
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert [asset["svg_viewbox"] for asset in capture["assets"]] == [[100, 150]] * 3


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("svg_extra", '<path d="M0 0L1 1"/>'),
        ("svg_extra", '<image width="100" height="150" href="another.jpg"/>'),
        ("svg_extra", "<text>Overlay</text>"),
        ("image_attrs", 'width="100" height="130"'),
        ("image_attrs", 'width="100" height="150" x="1"'),
        ("image_attrs", 'width="100" height="150" transform="scale(2)"'),
        ("wrapper_extra", "<p>Additional visible content</p>"),
        ("svg_css", "svg {transform: rotate(5deg)}"),
        ("svg_css", ".main {background-image: url(other.jpg)}"),
    ],
    ids=["path", "multi", "text", "crop", "offset", "transform", "overlay", "css", "bg"],
)
def test_svg_ambiguous(tmp_path, monkeypatch, attribute, value):
    server = SVGServer()
    setattr(server, attribute, value)
    with pytest.raises(ServiceResponseError, match="SVG"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert not any(r.url.path.endswith(".jpg") for r in server.calls)


def test_svg_raster_aspect(tmp_path, monkeypatch):
    server = SVGServer()
    server.images["cover.jpg"] = jpeg("red", (120, 100))
    with pytest.raises(ServiceResponseError, match="aspect ratio"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert not list(tmp_path.rglob("*.jpg"))


def test_inline_originals(tmp_path, monkeypatch):
    server = InlineServer()
    result = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert result.cover.path.read_bytes() == server.images["cover.jpg"]
    assert [page.path.read_bytes() for page in result.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ]
    image_requests = [r.url.path for r in server.calls if r.url.path.endswith(".jpg")]
    assert image_requests == [
        "/OEBPS/images/cover.jpg",
        "/OEBPS/images/z.jpg",
        "/OEBPS/images/a.jpg",
    ]
    assert result.reading_direction == "rtl"
    assert [page.numbers for page in result.narrative] == [(1,), (2,)]
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert capture["complete"]
    assert capture["assets"][0]["component"] == "OEBPS/publisher_001_001_r1.xhtml"
    assert capture["assets"][0]["source_path"] == "/OEBPS/images/cover.jpg"


@pytest.mark.parametrize(
    "template",
    ["publisher_001_{number:03}.html", "pages/{number}.html"],
    ids=["flat", "nested"],
)
def test_html_components(tmp_path, monkeypatch, template):
    server = InlineServer()
    # Both observed path layouts are safe relative HTML document identities.
    paths = []
    for number, part in enumerate(server.book["spine"], start=1):
        image = server.component_images.pop("/" + part["path"])
        path = template.format(number=number)
        part["path"] = path
        part["-odread-original-path"] = path
        server.component_images["/" + path] = image
        paths.append(path)
    server.book["nav"]["landmarks"][0]["path"] = paths[0]

    result = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert result.cover.path.read_bytes() == server.images["cover.jpg"]
    assert [page.path.read_bytes() for page in result.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ]
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert capture["complete"]
    assert [asset["component"] for asset in capture["assets"]] == paths


@pytest.mark.parametrize("workers", [1, 4])
def test_toc_collection(tmp_path, monkeypatch, workers):
    server = InlineServer()
    # Match the observed pages/N.xhtml structure without retaining any live
    # response. All navigation and image bytes in this fixture are synthetic.
    for number, part in enumerate(server.book["spine"], start=1):
        image = server.component_images.pop("/" + part["path"])
        part["path"] = f"pages/{number}.xhtml"
        part.pop("linear")
        part["rendition-position"] = "left" if number % 2 else "right"
        server.component_images["/" + part["path"]] = image
    server.book["nav"] = {"toc": [{"title": "Cover", "path": "pages/1.xhtml"}]}
    server.book.pop("i18n-page-progression-direction")
    source = deepcopy(server.book)
    adapter = server.adapter(tmp_path, monkeypatch)
    adapter.workers = workers
    publication = adapter.get_publication("123")
    assert publication.cover.path.read_bytes() == server.images["cover.jpg"], (
        "TOC-selected cover must retain its original image bytes"
    )
    assert [page.path.read_bytes() for page in publication.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ], "Narrative image bytes and spine order must survive acquisition"
    assert publication.first_page_side == "right", "Use the first narrative component's side"
    assert publication.reading_direction is None, "Page sides must not infer reading direction"
    assert server.book == source, "Role interpretation must leave source metadata unchanged"
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    retained = capture["sources"]["reader"]
    assert all("linear" not in part for part in retained["spine"]), (
        "Retained source metadata must not manufacture linearity fields"
    )
    assert "landmarks" not in retained["nav"], "Retained metadata must not invent landmarks"
    assert [asset["role"] for asset in capture["assets"]] == ["cover", "narrative", "narrative"], (
        "Acquisition receipts must record resolved roles in spine order"
    )
    output = tmp_path / "collection.cbz"
    write_cbz(prepare_comic_metadata(publication), output)
    with ZipFile(output) as archive:
        assert archive.read("00000.jpg") == server.images["cover.jpg"], (
            "CBZ must retain the original cover as its first image"
        )
        assert archive.read("00001.jpg") == server.images["z.jpg"], (
            "CBZ must retain the first narrative image after the cover"
        )
        assert archive.read("00002.jpg") == server.images["a.jpg"], (
            "CBZ must preserve spine order rather than sorting source filenames"
        )


@pytest.mark.parametrize("cover_index", [0, 1])
def test_cli_cover_override(tmp_path, monkeypatch, cover_index):
    server = InlineServer()
    for part in server.book["spine"]:
        part.pop("linear")
        part["rendition-position"] = "right"
    # No metadata identifies the cover, as in the observed Volume 3 TOC.
    server.book["nav"] = {
        "toc": [{"title": "Chapter One", "path": server.book["spine"][2]["path"]}]
    }
    source = deepcopy(server.book)

    def factory(**kwargs):
        return server.adapter(tmp_path / "cache", monkeypatch, cover_index=kwargs["cover_index"])

    monkeypatch.setattr("ucd.cli.LibbyOverDriveReadAdapter", factory)
    output = tmp_path / "output"
    result = CliRunner().invoke(
        app,
        [
            "download",
            "123" if cover_index == 0 else "https://share.libbyapp.com/title/123",
            "--service",
            "libby-overdrive",
            "--cover-index",
            str(cover_index),
            "--output-dir",
            str(output),
        ],
    )
    assert result.exit_code == 0, f"Explicit cover selection must permit export: {result.output}"
    originals = [server.images[name] for name in ("cover.jpg", "z.jpg", "a.jpg")]
    expected = [originals[cover_index]] + [
        image for index, image in enumerate(originals) if index != cover_index
    ]
    with ZipFile(next(output.glob("*.cbz"))) as archive:
        assert [archive.read(f"{index:05}.jpg") for index in range(3)] == expected, (
            "Export must separate the chosen cover and preserve remaining image order and bytes"
        )
    capture = json.loads(
        next(tmp_path.glob("cache/libby-overdrive/123/captures/*.json")).read_text()
    )
    assert capture["interpretation"] == {"cover_index": cover_index}, (
        "Capture must retain the user selection as interpretation"
    )
    retained = capture["sources"]["reader"]
    assert retained["nav"] == source["nav"], "Capture must retain the original chapter-only TOC"
    assert all("linear" not in part for part in retained["spine"]), (
        "An explicit choice must not insert inferred linearity into source metadata"
    )
    assert server.book == source, "Cover selection must leave the source map unchanged"


def test_override_out_of_range(tmp_path, monkeypatch):
    server = Server()
    adapter = server.adapter(tmp_path, monkeypatch, cover_index=3)
    # Reject a nonexistent component before mapping or downloading images.
    with pytest.raises(ServiceResponseError, match="Cover index"):
        adapter.get_publication("123")
    assert all(request.url.path == "/" for request in server.calls), (
        "Invalid cover indices must stop at metadata validation"
    )


@pytest.mark.parametrize(
    "arguments",
    [
        ["123", "--cover-index", "0"],
        ["123", "--service", "marvel-unlimited", "--cover-index", "0"],
        ["123", "456", "--service", "libby-overdrive", "--cover-index", "0"],
        ["123", "--service", "libby-overdrive", "--cover-index", "-1"],
    ],
    ids=["bare-id", "wrong-service", "batch", "negative"],
)
def test_cli_cover_rejection(tmp_path, monkeypatch, arguments):
    def forbidden(**kwargs):
        pytest.fail("Invalid cover-option usage must not construct an adapter")

    monkeypatch.setattr("ucd.cli.LibbyOverDriveReadAdapter", forbidden)
    monkeypatch.setattr("ucd.cli.MarvelUnlimitedAdapter", forbidden)
    # Rich can insert color codes inside option names on CI. Exercise that
    # output too, but assert against its visible text rather than its styling.
    result = CliRunner().invoke(
        app,
        ["download", *arguments, "--output-dir", str(tmp_path)],
        env={"FORCE_COLOR": "1"},
        color=True,
    )
    assert result.exit_code == 2, "Invalid cover-option usage must be a CLI parameter error"
    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "cover-index" in plain_output, (
        "Parameter errors must identify the cover option regardless of terminal styling"
    )


def test_landmark_download(tmp_path, monkeypatch):
    server = Server()
    server.book["nav"]["toc"] = [{"title": "Cover", "path": "html/page002.xhtml"}]
    publication = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert publication.cover.path.read_bytes() == server.images["cover.jpg"], (
        "Landmark must select the cover despite a contradictory TOC label"
    )
    assert [page.path.read_bytes() for page in publication.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ], "Contradictory TOC labels must not alter narrative membership or image order"


@pytest.mark.parametrize(
    "markup",
    [
        '<img src="images/z.jpg"/>',
        '<img src="images/cover.jpg"/>',
        '<svg><image href="images/z.jpg"/></svg>',
    ],
    ids=["second", "repeated", "svg"],
)
def test_inline_ambiguity(tmp_path, monkeypatch, markup):
    server = InlineServer()
    server.extra_markup = markup
    with pytest.raises(ServiceResponseError, match="unambiguous"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert not any(r.url.path.endswith(".jpg") for r in server.calls)


def test_inline_foreign(tmp_path, monkeypatch):
    server = InlineServer()
    server.foreign = True
    with pytest.raises(ServiceResponseError):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert all(r.url.host != "example.com" for r in server.calls)


def test_inline_base(tmp_path, monkeypatch):
    server = InlineServer()
    server.base = "/publisher/"
    server.adapter(tmp_path, monkeypatch).get_publication("123")
    image_requests = [r.url.path for r in server.calls if r.url.path.endswith(".jpg")]
    assert image_requests == [
        "/publisher/images/cover.jpg",
        "/publisher/images/z.jpg",
        "/publisher/images/a.jpg",
    ]


@pytest.mark.parametrize(
    "path",
    [
        "../outside.xhtml",
        "OEBPS/../outside.xhtml",
        "https://example.com/page.xhtml",
        "OEBPS/page.xhtml?token=secret",
        "../outside.html",
        "OEBPS/../outside.html",
        "https://example.com/page.html",
        "OEBPS/page.html?token=secret",
        "OEBPS/page.html#anchor",
        "OEBPS/page.htm",
    ],
    ids=[
        "parent",
        "traversal",
        "absolute",
        "query",
        "html-parent",
        "html-traversal",
        "html-absolute",
        "html-query",
        "html-fragment",
        "other-extension",
    ],
)
def test_source_paths(tmp_path, monkeypatch, path):
    server = InlineServer()
    server.book["spine"][1]["-odread-original-path"] = path
    with pytest.raises(ServiceResponseError, match="component path"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert not any(r.url.path.endswith((".xhtml", ".html")) for r in server.calls)


def test_inline_encoded(tmp_path, monkeypatch):
    import base64
    import re

    server = InlineServer()
    handler = server.handle

    def encoded(request):
        response = handler(request)
        if request.url.path in server.component_images:
            head, body = response.text.split("<img", 1)
            plain = base64.b64encode(("<img" + body).encode()).decode()
            cipher = re.sub(r"(.)(.)(.)(.)", r"\4\2\3\1", plain)
            return httpx.Response(
                200, text=(head + "<script>parent.__bif_cfc1(self, '" + cipher + "')</script>")
            )
        return response

    server.handle = encoded
    result = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert result.cover.path.read_bytes() == server.images["cover.jpg"]
    assert [page.path.read_bytes() for page in result.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ]


def test_mixed_mapping(tmp_path, monkeypatch):
    server = Server()
    handler = server.handle

    def mixed(request):
        response = handler(request)
        if request.url.path.startswith("/html/"):
            return httpx.Response(200, text=response.text + '<img src="../images/cover.jpg"/>')
        return response

    server.handle = mixed
    with pytest.raises(ServiceResponseError, match="mixes"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert not any(r.url.path.endswith(".jpg") for r in server.calls)


# Fixed synthetic cfc3 sample: printable-ASCII shift, key 50721, UTF-8 body.
CFC3_BODY = "KGAqU>k{F=CpQZ3\\Z,zUJG)UA6AU/K&+.nIMdy@D7G;=z{a`?W.U:C@:Ze0Tmj25v'9!}lG="


def test_component_cfc3():
    parsed = component_html(
        "<script>parent.__bif_cfc3(self, " + json.dumps(CFC3_BODY) + ")</script>",
        ["50721"],
    )
    assert parsed.ids == {"page002"}


@pytest.mark.parametrize("key", [None, [], [""], [123], ["secret"]])
def test_component_cfc3_key(key):
    with pytest.raises(ServiceResponseError, match="valid reader key"):
        component_html('<script>parent.__bif_cfc3(self, "AAAA")</script>', key)


@pytest.mark.parametrize(
    "call",
    [
        '__bif_cfc7(self, "AAAA")',
        "__bif_cfc3(self, compute())",
        '__bif_cfc1(self, "bad\\q")',
        '__bif_cfc1(self, "!!!!")',
        '__bif_cfc3(self, "AAAA", extra)',
    ],
)
def test_component_encoding_rejected(call):
    with pytest.raises(ServiceResponseError, match="encoding|decode"):
        component_html("<script>parent." + call + "</script>", ["50721"])


@pytest.mark.parametrize("workers", [1, 16])
@pytest.mark.parametrize("server_type", [Server, InlineServer], ids=["background", "inline"])
def test_cfc3_mapping(tmp_path, monkeypatch, workers, server_type):
    import base64

    server = server_type()
    server.book["-odread-kdigits"] = ["50721"]
    handler = server.handle

    def encoded(request):
        response = handler(request)
        if request.url.path.endswith(".xhtml"):
            plain = base64.b64encode(response.text.encode()).decode()
            cipher = []
            for index, char in enumerate(plain):
                digit = int("50721"[index % 5])
                code = ord(char)
                if digit:
                    code = 33 + (code - 33 - (index + digit) % 94) % 94
                cipher.append(chr(code))
            return httpx.Response(
                200,
                text="<script>parent.__bif_cfc3(self, "
                + json.dumps("".join(cipher))
                + ")</script>",
            )
        return response

    server.handle = encoded
    adapter = server.adapter(tmp_path, monkeypatch)
    adapter.workers = workers
    result = adapter.get_publication("123")
    assert result.cover.path.read_bytes() == server.images["cover.jpg"]
    assert [page.path.read_bytes() for page in result.narrative] == [
        server.images["z.jpg"],
        server.images["a.jpg"],
    ]


def test_component_cfc0():
    parsed = component_html(
        '<script>parent.__bif_cfc0(self, "PGRpdiBpZD0icGFnZTAwMiI+PC9kaXY+")</script>'
    )
    assert parsed.ids == {"page002"}


def test_component_multiple_bodies():
    with pytest.raises(ServiceResponseError, match="multiple encoded bodies"):
        component_html('parent.__bif_cfc0(self, "AAAA");parent.__bif_cfc1(self, "AAAA")')


@pytest.fixture
def marvel_collection():
    server = InlineServer()
    server.catalog["publisher"] = {"name": "Marvel"}
    server.book["nav"] = {"toc": [{"title": "Issue One", "path": "pages/6.xhtml"}]}
    server.book["spine"] = [
        {"path": f"pages/{i}.xhtml", "rendition-layout": "pre-paginated"} for i in range(1, 7)
    ]
    server.book["-odread-cmpt-params"] *= 2
    for i in range(1, 7):
        name = "cover.jpg" if i == 1 else f"{i}.jpg"
        server.component_images[f"/pages/{i}.xhtml"] = name
        if i > 1:
            server.images[name] = jpeg((i * 30, 0, 0))
    return server


@pytest.mark.parametrize("first_page", [5, 6])
def test_marvel_collection_cover(tmp_path, monkeypatch, marvel_collection, first_page):
    server = marvel_collection
    server.book["nav"]["toc"][0]["path"] = f"pages/{first_page}.xhtml"
    publication = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert publication.cover.path.read_bytes() == server.images["cover.jpg"]
    assert len(publication.narrative) == 5
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert capture["interpretation"] == {"cover_index": 0, "cover_source": "inferred"}
    assert capture["sources"]["reader"]["nav"] == server.book["nav"]


@pytest.mark.parametrize("case", ["publisher", "linear", "gap", "toc", "ambiguous"])
def test_marvel_collection_rejects_uncertain_cover(tmp_path, monkeypatch, marvel_collection, case):
    server = marvel_collection
    if case == "publisher":
        server.catalog["publisher"] = "Other"
    elif case == "linear":
        server.book["spine"][2]["linear"] = True
    elif case == "gap":
        server.book["spine"][2]["path"] = "pages/9.xhtml"
    elif case == "toc":
        server.book["nav"]["toc"][0]["path"] = "pages/4.xhtml"
    else:
        server.book["nav"]["toc"] += [{"title": "Cover", "path": "pages/2.xhtml"}] * 2
    with pytest.raises(ServiceResponseError, match="unambiguous"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")


def test_marvel_collection_explicit_cover(tmp_path, monkeypatch, marvel_collection):
    server = marvel_collection
    server.book["nav"]["toc"].append({"title": "Cover", "path": "pages/2.xhtml"})
    publication = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert publication.cover.path.read_bytes() == server.images["2.jpg"]
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert "interpretation" not in capture


def test_marvel_collection_override(tmp_path, monkeypatch, marvel_collection):
    server = marvel_collection
    publication = server.adapter(tmp_path, monkeypatch, cover_index=2).get_publication("123")
    assert publication.cover.path.read_bytes() == server.images["3.jpg"]
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert capture["interpretation"] == {"cover_index": 2}


def test_marvel_collection_partial_capture(tmp_path, monkeypatch, marvel_collection):
    server = marvel_collection
    server.fail = "5.jpg"
    with pytest.raises(ServiceResponseError, match="HTTP 500"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    capture = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert not capture["complete"]
    assert capture["interpretation"] == {"cover_index": 0, "cover_source": "inferred"}


# Check stylesheet parsing when the HTTP charset is incorrect.
@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_response_bom_wins(encoding):
    response = httpx.Response(
        200,
        content='#p{background:url("雪.jpg")}'.encode(encoding),
        headers={"Content-Type": "text/css; charset=windows-1252"},
    )
    assert css_images(response_text(response, kind="css"), {"p"}) == {"p": "雪.jpg"}


# Verify that markup and stylesheet parsing preserve image references.
def test_reader_image_references():
    assert component_html('<img src="a\ufeffb">').images == ["a\ufeffb"]
    assert css_images('#p{background:url("a\ufeffb")}', {"p"}) == {"p": "a\ufeffb"}


# Verify that the component parser honors the server's declared encoding.
def test_component_charset():
    response = httpx.Response(
        200, content=b'<img src="\x80.jpg">', headers={"Content-Type": "text/html; charset=cp1252"}
    )
    assert component_html(response_text(response, kind="html")).images == ["€.jpg"]


# Check that an unknown embedded charset produces a controlled reader error.
def test_unknown_embedded_charset():
    blob = base64.b64encode(b'<meta charset="unknown-encoding">').decode("ascii")
    with pytest.raises(ServiceResponseError, match="component markup"):
        component_html(f'parent.__bif_cfc0(self, "{blob}")')


def test_source_capture_spread(tmp_path, monkeypatch):
    server = SpreadServer()
    adapter = server.adapter(tmp_path, monkeypatch)
    adapter.workers = 3
    adapter.get_publication("123")
    root = tmp_path / "libby-overdrive/123"
    manifest = json.loads(next((root / "captures").glob("*.json")).read_text())
    source = root / manifest["source_documents"]
    documents = [
        json.loads(path.read_text()) for path in sorted((source / "components").glob("*.json"))
    ]
    assert [doc["spine_index"] for doc in documents] == [0, 1, 2]
    assert [doc["component"] for doc in documents] == [
        part["path"] for part in server.book["spine"]
    ]
    assert len({tuple(doc["stylesheets"]) for doc in documents}) == 1
    assert len(list((source / "stylesheets").glob("*.json"))) == 1
    style = json.loads((root / documents[0]["stylesheets"][0]).read_text())["document"]
    css = (root / style["object"]).read_bytes()
    assert b"color: transparent" in css and b"left: -12px" in css
    assert style["representation"] == "original"
    for doc in documents:
        body = doc["decoded_body"]
        text = (root / body["object"]).read_bytes()
        assert b"Synthetic OCR<br/>text" in text and b'class="mag spread' in text
        assert body["representation"] == "original"
        assert doc["document"]["representation"] == "sanitized-utf8"
        assert b"parent.__bif" not in (root / doc["document"]["object"]).read_bytes()
        for obj in (body, doc["document"], style):
            data = (root / obj["object"]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == obj["sha256"]
            assert len(data) == obj["byte_count"]


def test_source_capture_mapping_failure(tmp_path, monkeypatch):
    server = SpreadServer()
    server.extra_markup = "<p>Visible text prevents mapping</p>"
    adapter = server.adapter(tmp_path, monkeypatch)
    adapter.workers = 3
    with pytest.raises(ServiceResponseError, match="CSS spread"):
        adapter.get_publication("123")
    root = tmp_path / "libby-overdrive/123"
    manifest = json.loads(next((root / "captures").glob("*.json")).read_text())
    assert not manifest["complete"] and manifest["assets"] == []
    source = root / manifest["source_documents"]
    record = json.loads((source / "components/000000.json").read_text())
    assert (
        b"Visible text prevents mapping" in (root / record["decoded_body"]["object"]).read_bytes()
    )
    assert (root / record["stylesheets"][0]).is_file()
    # All responses fetched by the workers are preserved, including those
    # that the ordered mapping consumer never reaches.
    for call in server.calls:
        if call.url.path in server.component_images:
            index = list(server.component_images).index(call.url.path)
            assert (source / "components" / f"{index:06}.json").is_file()
    assert not list(root.rglob("*.jpg"))


@pytest.mark.parametrize("refresh", [False, True])
def test_source_capture_legacy_cache(tmp_path, monkeypatch, refresh):
    from shutil import rmtree

    server = Server()
    adapter = server.adapter(tmp_path, monkeypatch)
    adapter.get_publication("123")
    root = tmp_path / "libby-overdrive/123"
    old = next((root / "captures").glob("*.json"))
    record = json.loads(old.read_text())
    # Recreate the exact pre-preservation cache layout.
    rmtree(root / record.pop("source_documents"))
    rmtree(root / "source-captures")
    rmtree(root / "shards/source-objects")
    old.write_text(json.dumps(record, indent=2))
    old_files = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    adapter.refresh = refresh
    server.catalog["description"] = "New catalog description"
    adapter.get_publication("123")
    for path, data in old_files.items():
        assert path.read_bytes() == data
    new = next(path for path in (root / "captures").glob("*.json") if path != old)
    manifest = json.loads(new.read_text())
    assert manifest["complete"]
    assert manifest["sources"]["catalog"]["description"] == "New catalog description"
    assert json.loads(old.read_text())["sources"]["catalog"]["description"] == "Description"
    assert len(list((root / manifest["source_documents"] / "components").glob("*.json"))) == 3
    assert len(list((root / "shards/objects").rglob("*.jpg"))) == 3
    source_objects = set((root / "shards/source-objects").rglob("*.html"))
    assert len(source_objects) == 3
    adapter.get_publication("123")
    assert len(list((root / "captures").glob("*.json"))) == 3
    assert set((root / "shards/source-objects").rglob("*.html")) == source_objects
    assert len(list((root / "shards/source-objects").rglob("*.css"))) == 1


def test_source_capture_ambiguous_cover(tmp_path, monkeypatch):
    server = Server()
    server.book["nav"]["landmarks"].append(deepcopy(server.book["nav"]["landmarks"][0]))
    with pytest.raises(ServiceResponseError, match="unambiguous"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    root = tmp_path / "libby-overdrive/123"
    record = json.loads(next((root / "captures").glob("*.json")).read_text())
    assert not record["complete"] and record["assets"] == []
    assert len(record["sources"]["reader"]["nav"]["landmarks"]) == 2
    assert list((root / record["source_documents"]).iterdir()) == []
    assert all(request.url.path == "/" for request in server.calls)


class BlankServer(InlineServer):
    def __init__(self):
        super().__init__()
        for part in self.book["spine"]:
            part["rendition-viewport"] = {"width": 100, "height": 150}
        self.blank_content = ""
        self.blank_style = ""
        self.extra_css = ""

    def handle(self, request):
        if request.url.path in self.component_images:
            response = super().handle(request)
            key = request.url.path.rsplit("/", 1)[1].split(".")[0]
            if request.url.path == list(self.component_images)[1]:
                body = (
                    f'<body data-loc="7"><div class="{key}" id="{key}" data-loc="8"'
                    + self.blank_style
                    + ">"
                    + self.blank_content
                    + "</div></body>"
                )
                blob = base64.b64encode(body.encode()).decode()
                head = response.text.split("<img", 1)[0]
                return httpx.Response(
                    200,
                    text=head
                    + '<body><script>parent.__bif_cfc0(self, "'
                    + blob
                    + '")</script></body>',
                )
            return response
        if request.url.path == "/styles/pages.css":
            self.calls.append(request)
            return httpx.Response(
                200,
                text=(
                    '@font-face {font-family: "Book"; src: url(font.woff)}'
                    "img {width: 100%; height: 100%}"
                    "body {width: 100px; height: 150px; margin: 0;"
                    "text-rendering: optimizeSpeed}"
                    "body > div {width: 100px; height: 150px; overflow: hidden;"
                    "position: relative}" + self.extra_css
                ),
                headers={"Content-Type": "text/css"},
            )
        return super().handle(request)


def test_blank_page_originals_and_derivation(tmp_path, monkeypatch):
    server = BlankServer()
    adapter = server.adapter(tmp_path, monkeypatch)
    publication = adapter.get_publication("123")
    assert publication.cover.path.read_bytes() == server.images["cover.jpg"]
    blank, last = publication.narrative
    assert last.path.read_bytes() == server.images["a.jpg"]
    assert blank.numbers == (1,) and last.numbers == (2,)
    with Image.open(blank.path) as image:
        assert image.size == (100, 150)
        assert image.format == "PNG"
        assert image.getextrema() == ((255, 255),) * 3
    assert not any(r.url.path.endswith("z.jpg") for r in server.calls)
    root = tmp_path / "libby-overdrive/123"
    capture = json.loads(next((root / "captures").glob("*.json")).read_text())
    record = capture["assets"][1]
    assert record["derivation"] == {
        "kind": "blank-page",
        "viewport": [100, 150],
        "canvas_color": "#ffffff",
    }
    assert "source_path" not in record
    assert "derivation" not in capture["assets"][0]
    doc = json.loads((root / capture["source_documents"] / "components/000001.json").read_text())
    assert (root / doc["decoded_body"]["object"]).is_file()
    output = tmp_path / "blank.cbz"
    write_cbz(prepare_comic_metadata(publication), output)
    with ZipFile(output) as z:
        assert z.read("00001.png") == blank.path.read_bytes()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("blank_content", "Visible text"),
        ("blank_content", "<span/>"),
        ("blank_style", ' style="background-color: black"'),
        ("extra_css", "body {background-color: black}"),
        ("extra_css", "div::before {content: 'visible'}"),
        ("extra_css", "@media screen {body {background-color: red}}"),
        ("extra_css", "body > div {border: 1px solid black}"),
    ],
)
def test_blank_page_rejects_ambiguous_rendering(tmp_path, monkeypatch, field, value):
    server = BlankServer()
    setattr(server, field, value)
    with pytest.raises(ServiceResponseError):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert not any(r.url.path.endswith(".jpg") for r in server.calls)


def test_marvel_credits_cover(tmp_path, monkeypatch, marvel_collection):
    server = marvel_collection
    server.book["nav"]["toc"] = [
        {"title": "Credits", "path": "pages/2.xhtml"},
        {"title": "Synthetic issue #1", "path": "pages/3.xhtml"},
    ]
    publication = server.adapter(tmp_path, monkeypatch).get_publication("123")
    assert publication.cover.path.read_bytes() == server.images["cover.jpg"]
    manifest = json.loads(next(tmp_path.glob("libby-overdrive/123/captures/*.json")).read_text())
    assert manifest["interpretation"] == {"cover_index": 0, "cover_source": "inferred"}


@pytest.mark.parametrize(
    ("title", "path"),
    [
        ("Introduction", "pages/2.xhtml"),
        ("Credits", "pages/3.xhtml"),
    ],
)
def test_marvel_credits_cover_rejects_other_patterns(
    tmp_path, monkeypatch, marvel_collection, title, path
):
    server = marvel_collection
    server.book["nav"]["toc"] = [
        {"title": title, "path": path},
        {"title": "Synthetic issue #1", "path": "pages/3.xhtml"},
    ]
    with pytest.raises(ServiceResponseError, match="unambiguous"):
        server.adapter(tmp_path, monkeypatch).get_publication("123")
