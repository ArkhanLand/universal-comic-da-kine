import hashlib

from ucd.input.libby_sources import SourceCapture


def test_source_safe_markup(tmp_path):
    capture = SourceCapture(tmp_path, "test")
    html = (
        '<base href="https://dewey-session.read.libbyapp.com/OEBPS/?secret=base">'
        '<script>window.session = "private-token";</script>'
        '<svg viewBox="0 0 100 150" xmlns="http://www.w3.org/2000/svg">'
        '<image xlink:href="image.jpg?secret=image&amp;sig=signature" '
        'onload="private-handler" /></svg>'
        '<a data-app-amzn-magnify=\'{"targetId":"mag1","ordinal":1}\'>OCR 漫画</a>'
    )
    doc = capture.component(
        0, "page.xhtml", "https://example.com/page.xhtml?auth=private", html.encode(), html
    )["document"]
    archived = (tmp_path / doc["object"]).read_text()
    assert '<base href="/OEBPS/">' in archived
    assert 'viewBox="0 0 100 150"' in archived
    assert 'xlink:href="image.jpg"' in archived
    assert 'xmlns="http://www.w3.org/2000/svg"' in archived
    assert 'data-app-amzn-magnify=\'{"targetId":"mag1","ordinal":1}\'' in archived
    assert "OCR 漫画" in archived
    for forbidden in ("private-token", "private-handler", "dewey-session", "secret=", "signature"):
        assert forbidden not in archived
    assert doc["source_sha256"] == hashlib.sha256(html.encode()).hexdigest()
    assert doc["representation"] == "sanitized-utf8"


def test_source_exact_bytes(tmp_path):
    capture = SourceCapture(tmp_path, "test")
    html = '<div class="mag">Café</div>'
    original = html.encode("utf-16")
    doc = capture.component(0, "page.xhtml", "/page.xhtml", original, html)["document"]
    assert doc["representation"] == "original"
    assert (tmp_path / doc["object"]).read_bytes() == original


def test_source_safe_css(tmp_path):
    import json

    capture = SourceCapture(tmp_path, "test")
    css = (
        '@import "fonts.css?private";'
        'div {background: url("page.jpg?private"); left: 12px; '
        "border: 2px solid black}"
        ".mag {background: url(https://dewey-session.read.libbyapp.com/page.jpg?sig=private);"
        "display: none}"
    )
    receipt = capture.stylesheet("/style.css?private", css.encode(), css)
    doc = json.loads((tmp_path / receipt).read_text())["document"]
    stored = (tmp_path / doc["object"]).read_text()
    assert '@import "fonts.css";' in stored
    assert 'url("page.jpg")' in stored
    assert 'url("/page.jpg")' in stored
    assert "left: 12px" in stored and "display: none" in stored
    assert "private" not in stored and "dewey-session" not in stored
