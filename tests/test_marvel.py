from dataclasses import replace
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from typer.testing import CliRunner

from tests.helpers import make_test_publication
from ucd.cli import app
from ucd.exceptions import (
    IneligibleError,
    InvalidComicInputError,
    ServiceResponseError,
)
from ucd.input.marvel_unlimited import (
    MarvelUnlimitedAdapter,
    _MarvelIssueData,
    _MarvelPageSource,
    _MarvelPageSources,
    _parse_issue_data,
)
from ucd.models import Creator, Page, Pages
from ucd.text import response_text


def test_matches_url() -> None:
    """Test that my matches_url code is working"""
    service = MarvelUnlimitedAdapter()

    assert service.matches_url("https://www.marvel.com/comics/issue/72984/house_of_x_2019_1")
    assert service.matches_url("https://marvel.com/comics/issue/49123")
    assert service.matches_url("https://www.marvel.com/comics/issue/49123/")

    # Not implemented yet
    assert not service.matches_url("72519")

    assert not service.matches_url("https://www.dc.com/comics/foo")


@pytest.mark.parametrize(
    ("comic_input", "expected"),
    [
        ("https://www.marvel.com/comics/issue/72984/house_of_x_2019_1", "72984"),
        ("https://marvel.com/comics/issue/72984/house_of_x_2019_1", "72984"),
        ("https://www.marvel.com/comics/issue/72984/", "72984"),
        ("https://www.marvel.com/comics/issue/72984", "72984"),
        ("72984", "72984"),
        ("LOLWUT", InvalidComicInputError),
    ],
    ids=[
        "full-url",
        "no-www",
        "slash",
        "no-slash",
        "bare-id",
        "invalid",
    ],
)
def test_catalog_id(comic_input: str, expected: str) -> None:
    """Test that get_catalog_id returns correct values"""
    service = MarvelUnlimitedAdapter()

    if expected is InvalidComicInputError:
        with pytest.raises(InvalidComicInputError):
            service.get_catalog_id(comic_input)
    else:
        assert service.get_catalog_id(comic_input) == expected


ComicIssuebody = """
<html>
<script>
window['__marvel-fitt__']={
    "page": {
        "content": {
            "issueDetails": {
                "id": "72984",
                "digitalComicID": "51975",
                "issue": 1,
                "seriesId": 26338
            }
        }
    }
};
</script>
</html>
"""


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (ComicIssuebody, "51975"),
        ("no digital id here", ServiceResponseError),
    ],
    ids=[
        "found",
        "missing",
    ],
)
def test_issue_data(body: str, expected: str) -> None:
    """Test the web code that looks up the digital id"""
    catalog_id = "72984"
    url = f"https://www.marvel.com/comics/issue/{catalog_id}"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == url
        return httpx.Response(200, text=body)

    transport = httpx.MockTransport(handler)
    client = httpx.Client(transport=transport)

    service = MarvelUnlimitedAdapter(client=client)

    if expected is ServiceResponseError:
        with pytest.raises(ServiceResponseError):
            service.get_issue_data(catalog_id)
    else:
        issue_data = service.get_issue_data(catalog_id)

        assert issue_data.catalog_id == "72984"
        assert issue_data.digital_id == "51975"
        assert issue_data.issue_number == "1"
        assert issue_data.series_id == "26338"


meta_body = {
    "code": 200,
    "status": "OK",
    "data": {
        "results": [
            {
                "id": 51975,
                "issue_meta": {
                    "id": 51975,
                    "catalog_id": 72984,
                    "title": "House Of X (2019) #1",
                    "series_title": "House Of X (2019)",
                    "release_date": "2019-07-24",
                },
            }
        ]
    },
}


@pytest.mark.parametrize(
    ("digital_id", "expected"),
    [
        ("51975", meta_body),
        ("no metadata here", InvalidComicInputError),
    ],
    ids=[
        "found",
        "invalid",
    ],
)
def test_metadata(digital_id: str, expected: dict[str, Any] | type[ValueError]) -> None:
    """Test getting metadata"""

    url = f"https://bifrost.marvel.com/v1/catalog/digital-comics/metadata/{digital_id}"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == url
        return httpx.Response(200, json=meta_body)

    transport = httpx.MockTransport(handler)
    client = httpx.Client(transport=transport)

    service = MarvelUnlimitedAdapter(client=client)

    if expected is InvalidComicInputError:
        with pytest.raises(InvalidComicInputError):
            meta = service.get_metadata(digital_id)
    else:
        meta = service.get_metadata(digital_id)

        assert meta["id"] == 51975, "Digital ID"
        assert meta["catalog_id"] == 72984, "Catalog ID"
        assert meta["title"] == "House Of X (2019) #1", "Title"
        assert meta["series_title"] == "House Of X (2019)", "Series Title"
        assert meta["release_date"] == "2019-07-24", "Release Date"


page_sources_body = {
    "data": {
        "results": [
            {
                "auth_state": {
                    "subscriber": True,
                },
                "pages": [
                    {
                        "assets": {
                            "source": "https://example.com/page1.jpg",
                        }
                    },
                    {
                        "assets": {
                            "source": "https://example.com/page2.jpg",
                        }
                    },
                    {
                        "assets": {
                            "source": "https://example.com/page3.jpg",
                        }
                    },
                ],
            }
        ]
    }
}


def test_page_sources() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).endswith("/51975")
        return httpx.Response(200, json=page_sources_body)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = MarvelUnlimitedAdapter(client=client)

    sources = adapter.get_page_sources("51975")

    assert sources.cover == _MarvelPageSource(
        numbers=(),
        url="https://example.com/page1.jpg",
    )

    assert sources.pages == [
        _MarvelPageSource(
            numbers=None,
            url="https://example.com/page2.jpg",
        ),
        _MarvelPageSource(
            numbers=None,
            url="https://example.com/page3.jpg",
        ),
    ]


@pytest.mark.parametrize(
    "digital_id",
    [
        "no digital id here",
        "Some other text",
    ],
)
def test_invalid_digital_id(digital_id: str) -> None:
    adapter = MarvelUnlimitedAdapter()

    with pytest.raises(InvalidComicInputError):
        adapter.get_page_sources(digital_id)


def test_asset_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = MarvelUnlimitedAdapter(client=client)

    with pytest.raises(httpx.HTTPStatusError):
        adapter.get_page_sources("51975")


def test_subscription():
    body = {
        "data": {
            "results": [
                {
                    "auth_state": {
                        "subscriber": False,
                    },
                    "pages": [],
                }
            ]
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = MarvelUnlimitedAdapter(client=client)

    with pytest.raises(IneligibleError):
        adapter.get_page_sources("51975")


def test_download_image(tmp_path, httpx_mock):
    image = Image.new("RGB", (100, 200))
    buffer = BytesIO()

    image.save(buffer, format="JPEG")
    image_bytes = buffer.getvalue()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://example.com/page"

        return httpx.Response(
            200,
            content=image_bytes,
            headers={"Content-Type": "image/jpeg"},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = MarvelUnlimitedAdapter(client=client)

    result = adapter._download_image("https://example.com/page", tmp_path / "page")

    assert result.filename == tmp_path / "page.jpg"
    assert result.filename.exists()
    assert result.filename.read_bytes() == image_bytes
    assert result.width == 100
    assert result.height == 200
    assert result.content_type == "image/jpeg"
    assert result.mode == "RGB"


def test_download_pages(tmp_path, monkeypatch):
    images = {}

    for number, size in ((1, (100, 200)), (2, (300, 400)), (3, (500, 600))):
        image = Image.new("RGB", size)
        buffer = BytesIO()
        image.save(buffer, format="JPEG")
        images[f"https://example.com/page{number}"] = buffer.getvalue()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=images[str(request.url)],
            headers={"Content-Type": "image/jpeg"},
        )

    monkeypatch.setattr(
        "ucd.input.marvel_unlimited.WORK_PATH",
        tmp_path,
    )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = MarvelUnlimitedAdapter(client=client)

    sources = _MarvelPageSources(
        cover=_MarvelPageSource(
            numbers=(),
            url="https://example.com/page1",
        ),
        pages=[
            _MarvelPageSource(
                numbers=(1,),
                url="https://example.com/page2",
            ),
            _MarvelPageSource(
                numbers=(2,),
                url="https://example.com/page3",
            ),
        ],
    )

    pages = adapter.get_pages("51975", sources)

    assert pages.cover.numbers == ()
    assert pages.cover.width == 100
    assert pages.cover.height == 200
    assert pages.cover.content_type == "image/jpeg"
    assert pages.cover.mode == "RGB"
    assert pages.cover.path.exists()

    assert len(pages.pages) == 2

    assert pages.pages[0].numbers == (1,)
    assert pages.pages[0].width == 300
    assert pages.pages[0].height == 400
    assert pages.pages[0].content_type == "image/jpeg"
    assert pages.pages[0].mode == "RGB"
    assert pages.pages[0].path.exists()

    assert pages.pages[1].numbers == (2,)
    assert pages.pages[1].width == 500
    assert pages.pages[1].height == 600
    assert pages.pages[1].content_type == "image/jpeg"
    assert pages.pages[1].mode == "RGB"
    assert pages.pages[1].path.exists()


@pytest.mark.parametrize("has_creators", [True, False], ids=["credits", "no-credits"])
@pytest.mark.parametrize("digital_format", ["print", "vertical", None])
@pytest.mark.parametrize(
    "rating_metadata",
    [{"rating": "Rated T+"}, {"rating": None}, {}],
    ids=["rating-present", "rating-null", "rating-missing"],
)
def test_publication(monkeypatch, digital_format, rating_metadata, has_creators):
    adapter = MarvelUnlimitedAdapter(client=httpx.Client())

    issue_data = _MarvelIssueData(
        catalog_id="72984",
        digital_id="51975",
        series_id="26338",
        issue_number="1",
    )

    metadata = {
        "title": "House of X (2019) #1",
        "series_title": "House of X (2019)",
        "release_date": "2019-07-24",
        "description": "Test description",
        "imprint": None,
        "thumbnail": {
            "path": "https://example.com/thumbnail",
            "extension": "jpg",
        },
        "creators": {
            "extended_list": [
                {
                    "full_name": "Jonathan Hickman",
                    "role": "writer",
                },
                {
                    "full_name": "Pepe Larraz",
                    "role": "penciler",
                },
            ]
        },
    }

    if not has_creators:
        metadata["creators"] = {}

    metadata.update(rating_metadata)

    if digital_format is not None:
        metadata["digital_format"] = digital_format

    page_sources = _MarvelPageSources(
        cover=_MarvelPageSource(
            numbers=(),
            url="https://example.com/cover.jpg",
        ),
        pages=[
            _MarvelPageSource(
                numbers=(1,),
                url="https://example.com/page1.jpg",
            ),
        ],
    )

    pages = Pages(
        cover=Page(
            numbers=(),
            path=Path("/tmp/cover.jpg"),
            width=1000,
            height=1500,
            content_type="image/jpeg",
            mode="RGB",
        ),
        pages=(
            Page(
                numbers=(1,),
                path=Path("/tmp/page1.jpg"),
                width=1000,
                height=1500,
                content_type="image/jpeg",
                mode="RGB",
            ),
        ),
    )

    monkeypatch.setattr(
        adapter,
        "get_catalog_id",
        lambda source: "72984",
    )
    monkeypatch.setattr(
        adapter,
        "get_issue_data",
        lambda catalog_id: issue_data,
    )
    monkeypatch.setattr(
        adapter,
        "get_metadata",
        lambda digital_id: metadata,
    )
    monkeypatch.setattr(
        adapter,
        "get_page_sources",
        lambda digital_id: page_sources,
    )

    def get_pages(digital_id, sources, progress=None, *, infer_pagination=True):
        assert infer_pagination is (digital_format != "vertical")
        return pages

    monkeypatch.setattr(adapter, "get_pages", get_pages)

    publication = adapter.get_publication("https://www.marvel.com/comics/issue/72984")

    assert publication.service == "marvelUnlimited"
    assert publication.service_id == "51975"
    assert publication.title == "House of X (2019) #1"
    assert publication.source_url == "https://www.marvel.com/comics/issue/72984"
    assert publication.series == "House of X (2019)"
    assert publication.issue_number == "1"
    assert publication.service_series_id == "26338"
    assert publication.publication_date == date(2019, 7, 24)
    assert publication.publisher == "Marvel"
    assert publication.description == "Test description"
    assert publication.age_rating == rating_metadata.get("rating")
    assert publication.imprint is None
    assert publication.thumbnail_url == "https://example.com/thumbnail.jpg"

    expected_creators = (
        (
            Creator(name="Jonathan Hickman", role="writer"),
            Creator(name="Pepe Larraz", role="penciler"),
        )
        if has_creators
        else ()
    )
    assert publication.creators == expected_creators, (
        "Missing creator lists must allow export without inventing credits"
    )

    assert publication.cover is pages.cover
    assert publication.narrative is pages.pages
    assert publication.cover.numbers == ()
    assert len(publication.narrative) == 1
    assert publication.narrative[0].numbers == (1,)


def test_explicit_mappings(tmp_path, monkeypatch):
    # Includes a landscape single, portrait spread, unknown mapping, and gatefold.
    mappings = [(17,), (18, 19), (), None, (20, 21, 22, 23)]
    image_data = {}
    for index, size in enumerate(
        [(100, 150), (400, 100), (100, 150), (100, 150), (400, 100), (100, 150)]
    ):
        buffer = BytesIO()
        Image.new("RGB", size).save(buffer, format="JPEG")
        image_data[f"https://example.com/{index}"] = buffer.getvalue()

    def handler(request):
        return httpx.Response(
            200, content=image_data[str(request.url)], headers={"Content-Type": "image/jpeg"}
        )

    monkeypatch.setattr("ucd.input.marvel_unlimited.WORK_PATH", tmp_path)
    adapter = MarvelUnlimitedAdapter(client=httpx.Client(transport=httpx.MockTransport(handler)))
    sources = _MarvelPageSources(
        cover=_MarvelPageSource(numbers=(), url="https://example.com/0"),
        pages=[
            _MarvelPageSource(numbers=numbers, url=f"https://example.com/{i}")
            for i, numbers in enumerate(mappings, start=1)
        ],
    )
    progress = []
    pages = adapter.get_pages(
        "39895",
        sources,
        progress=lambda done, total: progress.append((done, total)),
        infer_pagination=False,
    )
    assert [page.numbers for page in pages.pages] == mappings
    assert pages.cover.numbers == ()
    assert pages.logical_page_count is None
    assert progress == [(i, 6) for i in range(7)]
    for i, page in enumerate(pages.pages, start=1):
        assert len(page.path.stem) == 64  # Content hash, independent of source order.
        assert page.path.read_bytes() == image_data[f"https://example.com/{i}"]


def test_download_disambiguates_marvel_issue_zero(tmp_path, monkeypatch):
    publication = replace(
        make_test_publication(tmp_path), title="Example", series="Example", issue_number="0"
    )
    acquired = []

    def get_publication(self, source, progress, metadata_ready):
        metadata_ready(publication.title, publication.series, publication.issue_number)
        acquired.append(self.get_catalog_id(source))
        return publication

    monkeypatch.setattr(MarvelUnlimitedAdapter, "__init__", lambda self, **kwargs: None)
    monkeypatch.setattr(MarvelUnlimitedAdapter, "get_publication", get_publication)
    output = tmp_path / "output"
    output.mkdir()
    legacy = output / "Example #0.cbz"
    legacy.write_bytes(b"existing")
    args = [
        "download",
        "62580",
        "https://www.marvel.com/comics/issue/62610/example",
        "--issue-delay",
        "0",
        "--output-dir",
        str(output),
    ]
    runner = CliRunner()

    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert acquired == ["62580", "62610"]
    assert sorted(path.name for path in output.iterdir()) == [
        "Example #0 [Marvel 62580].cbz",
        "Example #0 [Marvel 62610].cbz",
        "Example #0.cbz",
    ]
    assert legacy.read_bytes() == b"existing"

    acquired.clear()
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert result.output.count("Skipped existing output:") == 2
    assert acquired == []


@pytest.mark.parametrize("include_catalog_id", [False, True], ids=["default", "include-id"])
def test_download_can_include_catalog_id_for_nonzero_issues(
    tmp_path, monkeypatch, include_catalog_id
):
    publication = replace(
        make_test_publication(tmp_path), title="Example", series="Example", issue_number="1"
    )
    acquired = []

    def get_publication(self, source, progress, metadata_ready):
        metadata_ready(publication.title, publication.series, publication.issue_number)
        acquired.append(self.get_catalog_id(source))
        return publication

    monkeypatch.setattr(MarvelUnlimitedAdapter, "__init__", lambda self, **kwargs: None)
    monkeypatch.setattr(MarvelUnlimitedAdapter, "get_publication", get_publication)
    output = tmp_path / "output"
    output.mkdir()
    args = [
        "download",
        "92532",
        "https://www.marvel.com/comics/issue/92531/example",
        "--issue-delay",
        "0",
        "--output-dir",
        str(output),
    ]
    if include_catalog_id:
        args.append("--include-catalog-id")

    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output

    if include_catalog_id:
        assert acquired == ["92532", "92531"]
        assert sorted(path.name for path in output.iterdir()) == [
            "Example #1 [Marvel 92531].cbz",
            "Example #1 [Marvel 92532].cbz",
        ]
    else:
        assert acquired == ["92532"]
        assert sorted(path.name for path in output.iterdir()) == ["Example #1.cbz"]
        assert result.output.count("Skipped existing output:") == 1


# Check that the issue parser reads Unicode JSON and ignores trailing HTML.
def test_embedded_issue_data():
    html = """window['__marvel-fitt__']={"title":"雪"};</script>"""
    assert _parse_issue_data(html) == {"title": "雪"}
    assert _parse_issue_data(
        response_text(httpx.Response(200, content=html.encode()), kind="html")
    ) == {"title": "雪"}
