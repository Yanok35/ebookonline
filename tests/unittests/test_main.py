import re

import pytest
from pathlib import Path

from tests.conftest import make_pdf


def test_image_requires_login(app):
    assert app.test_client().get("/images/" + "0" * 40).status_code == 302


def test_missing_thumbnail(app, client):
    response = client.get("/images/" + "0" * 40)
    assert response.status_code == 200
    assert response.mimetype == "image/png"
    assert response.data[:8] == b"\x89PNG\r\n\x1a\n"
    assert response.data == (Path(app.static_folder) / "missing-thumbnail.png").read_bytes()
    # revalidated by the browser, until the thumbnail is generated
    assert "no-cache" in response.headers["Cache-Control"] and response.headers["ETag"]


def test_thumbnail(app, client):
    make_pdf(Path(app.config["BOOK_DIR"]) / "a.pdf")
    app.bookdir.rescan()
    sha1 = app.bookdir.find_book_by_filename("a.pdf").sha1
    Path(app.cache.get_thumbname(sha1)).write_bytes(b"\xff\xd8 jpeg")

    response = client.get(f"/images/{sha1}")
    assert response.mimetype == "image/jpeg" and response.data == b"\xff\xd8 jpeg"


@pytest.fixture
def book(app):
    make_pdf(Path(app.config["BOOK_DIR"]) / "Science" / "Élève O'Reilly.pdf")
    app.bookdir.rescan()
    return app.bookdir.find_book_by_filename("Science/Élève O'Reilly.pdf")


def test_book_pdf(app, client, book):
    response = client.get(f"/pdf/{book.sha1}")
    assert response.status_code == 200 and response.mimetype == "application/pdf"
    assert response.data == (Path(app.config["BOOK_DIR"]) / book.filename).read_bytes()
    assert response.headers["Accept-Ranges"] == "bytes"
    # shown by the browser, saved under its name
    disposition = response.headers["Content-Disposition"]
    assert disposition.startswith("inline;") and "filename*=UTF-8''%C3%89l%C3%A8ve" in disposition
    assert "Deprecation" not in response.headers

    # by chunks (pdf.js)
    response = client.get(f"/pdf/{book.sha1}", headers={"Range": "bytes=0-9"})
    assert response.status_code == 206 and response.data == b"%PDF-1.3\n%"[:10]


def test_book_reader(client, book):
    response = client.get(f"/reader/{book.sha1}")
    assert response.status_code == 200
    html = response.text
    assert f'const PDF_URL = "/pdf/{book.sha1}?v="' in html
    assert f'"{book.sha1}"' in html
    # the name in the page, not in its URLs
    assert "<title>Élève O&#39;Reilly.pdf</title>" in html
    assert "/readpdf/" not in html and "/pdfjsviewer/" not in html


def test_unknown_or_missing_book(app, client, book):
    for url in [f"/pdf/{'0' * 40}", f"/reader/{'0' * 40}", "/pdf/not-a-sha1"]:
        assert client.get(url).status_code == 404
    (Path(app.config["BOOK_DIR"]) / book.filename).unlink()
    app.bookdir.rescan()
    assert client.get(f"/pdf/{book.sha1}").status_code == 404
    assert client.get(f"/reader/{book.sha1}").status_code == 404


def test_pdf_routes_require_login(app, book):
    client = app.test_client()
    for url in [f"/pdf/{book.sha1}", f"/reader/{book.sha1}",
                "/readpdf/Science/a.pdf", f"/pdfjsviewer/{book.sha1}/Science/a.pdf"]:
        response = client.get(url)
        assert response.status_code == 302 and "/login" in response.location


def test_library_links_to_the_reader(client, book):
    html = client.get("/browser_subset?subset-id=0").text
    assert f'href="/reader/{book.sha1}"' in html
    assert "/pdfjsviewer/" not in html and "/readpdf/" not in html


def test_deprecated_routes(app, client, book, caplog):
    import logging

    caplog.set_level(logging.INFO)
    reader = client.get(f"/pdfjsviewer/{book.sha1}/Science/%C3%89l%C3%A8ve%20O'Reilly.pdf")
    pdf = client.get("/readpdf/Science/%C3%89l%C3%A8ve%20O'Reilly.pdf")
    assert reader.status_code == 200 and pdf.status_code == 200
    assert pdf.data == (Path(app.config["BOOK_DIR"]) / book.filename).read_bytes()
    # identified as deprecated (RFC 9745: date of the deprecation)
    for response in [reader, pdf]:
        assert re.fullmatch(r"@\d+", response.headers["Deprecation"])
    assert "Deprecated route /readpdf/Science/Élève O'Reilly.pdf, use the main.book_pdf endpoint" \
        in caplog.text
    from app.main import pdf_read, pdfjs_read
    assert (pdf_read.deprecated_by, pdfjs_read.deprecated_by) == ("main.book_pdf", "main.book_reader")


def test_deprecated_readpdf_stays_in_the_book_directory(app, client, book):
    # book.db is next to the book directory
    assert (Path(app.config["BOOK_DIR"]).parent / "book.db").exists()
    assert client.get("/readpdf/..%2Fbook.db").status_code == 404
    # (the double slash is redirected to a path in the book directory)
    assert client.get("/readpdf/%2Fetc%2Fpasswd", follow_redirects=True).status_code == 404


def test_book_reader_shows_the_name_above_the_tools(client, book):
    """ two lines: the name of the document, then the tools with the status """
    html = client.get(f"/reader/{book.sha1}").text
    # the home link left of both lines
    assert re.search(r'<div id="toolbar">\s*(<!--.*?-->\s*)?<a\s+id="homeLink".*?</a>\s*'
                     r'<div id="toolbar-main">', html, re.S)
    assert re.search(r'<div id="toolbar-main">\s*(<!--.*?-->\s*)?<div id="toolbar-title">\s*'
                     r'<span id="docName" title="Élève O&#39;Reilly.pdf">Élève O&#39;Reilly.pdf</span>\s*'
                     r'</div>\s*(<!--.*?-->\s*)?<div id="toolbar-row">', html)
    assert re.search(r'<div id="docText">\s*<span id="status">', html)


def test_book_reader_review_badge(client, book):
    # metadata not reviewed: link to the book page, in a new tab
    html = client.get(f"/reader/{book.sha1}").text
    assert re.search(rf'<a\s+id="reviewBadge"\s+href="/bookadmin/{book.sha1}"\s+target="_blank"', html)
    assert "À relire</span></a>" in html

    book.meta_reviewed = True
    assert 'id="reviewBadge"' not in client.get(f"/reader/{book.sha1}").text


def test_deprecated_reader_has_no_review_badge(client, book):
    html = client.get(f"/pdfjsviewer/{book.sha1}/{book.filename}").text
    assert 'id="reviewBadge"' not in html


def test_book_reader_theme(app, client, book):
    """ READER_THEME: dark by default, light with the class of the page """
    html = client.get(f"/reader/{book.sha1}").text
    assert '<html lang="fr">' in html
    app.config["READER_THEME"] = "light"
    html = client.get(f"/reader/{book.sha1}").text
    assert '<html lang="fr" class="light">' in html and "html.light {" in html
    app.config["READER_THEME"] = "pink"
    assert '<html lang="fr">' in client.get(f"/reader/{book.sha1}").text


def test_pages_are_laid_out_at_the_width_of_the_device(app, client, book):
    """ meta viewport: not a page of 980px shrunk on a phone """
    viewport = '<meta name="viewport" content="width=device-width, initial-scale=1'
    assert viewport in app.test_client().get("/login").text
    for url in ["/browser_lazy", "/timeline", f"/reader/{book.sha1}", "/bookadmin/",
                f"/bookadmin/{book.sha1}"]:
        response = client.get(url, follow_redirects=True)
        assert response.status_code == 200 and viewport in response.text, url


def test_reader_index_over_the_document_on_a_narrow_screen(client, book):
    html = client.get(f"/reader/{book.sha1}").text
    assert 'window.matchMedia("(max-width: 900px)")' in html
    assert "body.sidebar-overlay.sidebar-open #sidebar" in html


def test_reader_index_follows_the_document(client, book):
    """ the entry of the section of the current page, brought into view in the index """
    html = client.get(f"/reader/{book.sha1}").text
    assert "entry.pageNumber <= pageNumber" in html
    assert "if (selected === activeOutlineEntry) return;" in html
    assert "outlineContainer.scrollTo({" in html
    # the index shown again: the entry in view
    assert "new ResizeObserver(revealActiveOutline)" in html


def test_subsets_of_the_library_up_to_the_last_one(app, client, monkeypatch):
    """ the last subset, not full, is given too (5 books, subsets of 2) """
    import app.main as main_module

    monkeypatch.setattr(main_module, "SUBSET_NBBOOKS", 2)
    root = Path(app.config["BOOK_DIR"])
    for i in range(5):
        make_pdf(root / f"book{i}.pdf")
    app.bookdir.rescan()
    counts = [client.get(f"/browser_subset?subset-id={i}").text.count('class="book-box"')
              for i in range(4)]
    assert counts == [2, 2, 1, 0]
    # the page asks the next subset until one is not full
    assert "var SUBSET_SIZE = 2;" in client.get("/browser_lazy").text


def test_library_asks_the_next_subset_near_the_end(client):
    html = client.get("/browser_lazy").text
    assert '<div id="book-view-end"></div>' in html
    assert "new IntersectionObserver(" in html and "$(window).scroll(" not in html
    # a change of the sort or of the filters: the list from its first subset
    show = html[html.index("function showList("):]
    show = show[:show.index("\n        }\n")]
    assert "nextSubset = 0;" in show and "params = listParams();" in show


def test_library_list_replaced_without_blank(client, book):
    """ the list shown stays until the new one comes, the books it shows keep their box """
    assert f'<div class="book-box" data-sha1="{book.sha1}">' in client.get(
        "/browser_subset?subset-id=0").text
    html = client.get("/browser_lazy").text
    show = html[html.index("function showList("):]
    show = show[:show.index("\n        }\n")]
    assert "innerHTML" not in show and "reusable.set(box.dataset.sha1, box);" in show
    assert "reusable.get(box.dataset.sha1)" in html
    assert "replaceList(boxes);" in html


def test_library_ctrl_a_selects_the_search_pattern(client):
    """ out of a text field, Ctrl+A (Cmd+A) selects the search pattern, not the page """
    html = client.get("/browser_lazy").text
    keydown = html[html.index('$(document).on("keydown"'):]
    keydown = keydown[:keydown.index("\n            });\n")]
    shortcut = keydown[keydown.index('event.key.toLowerCase() === "a"'):]
    assert shortcut.index("event.preventDefault();") < shortcut.index("search.focus();") \
        < shortcut.index("search.select();")
    # (already in a text field: left to the browser)
    assert keydown.index("event.target === search") < keydown.index('=== "a"')

def test_book_reader_touch_screen(client, book):
    html = client.get(f"/reader/{book.sha1}").text
    # full screen: a button, shown on a touch screen only
    assert '<button id="toggleFullscreen" type="button" hidden' in html
    assert 'window.matchMedia("(pointer: coarse)").matches' in html
    # pinch: the document zoomed, not the page
    assert "touch-action: pan-x pan-y;" in html
    assert '<div id="pdf-pages"></div>' in html and "setupPinchZoom();" in html


def test_book_reader_notes_mockup(client, book):
    """ MOCKUP: the margin of the notes, and its button next to the download one """
    html = client.get(f"/reader/{book.sha1}").text
    assert re.search(r'id="downloadPdf".*?</a>\s*<button\s+id="toggleNotes"', html, re.S)
    # in the scrolled container: its scrollbar on the right of the margin
    assert re.search(r'<div id="pdf-container"[^>]*>\s*(<!--.*?-->\s*)?<aside id="notes"', html)
    # to the previous / next note
    assert 'id="previousNote"' in html and 'id="nextNote"' in html
    # the notes of this document
    assert f'const DOCUMENT_ID = "{book.sha1}";' in html


def test_reader_no_eval_in_pdfjs(client, book):
    """ pdf.js generates no code from the fonts of a PDF file (CVE-2024-4367) """
    html = client.get(f"/reader/{book.sha1}").text
    assert "isEvalSupported: false" in html


def test_reader_pdfjs_files(app, client, book):
    """ pdf.js (a module) and the files it reads: all served """
    html = client.get(f"/reader/{book.sha1}").text
    assert '<script type="module" src="/static/libs/pdfjs-6.5.438/pdf.min.mjs">' in html
    assert "new pdfjsLib.TextLayer({" in html and "renderTextLayer" not in html
    urls = re.findall(r'"(/static/libs/pdfjs-[^"]+)"', html)
    assert {u.rsplit("/", 2)[-2] if u.endswith("/") else u.rsplit("/", 1)[-1] for u in urls} == {
        "pdf.min.mjs", "pdf_viewer.css", "pdf.worker.min.mjs", "cmaps", "standard_fonts", "wasm", "iccs"}
    for url in urls:
        if not url.endswith("/"):
            response = client.get(url)
            assert response.status_code == 200, url
            if url.endswith(".mjs"):
                # (a module: refused by the browser without a JavaScript type)
                assert response.mimetype == "text/javascript", url
    for url in ["cmaps/UniGB-UTF16-H.bcmap", "standard_fonts/FoxitSerif.pfb", "wasm/openjpeg.wasm",
                "wasm/openjpeg_nowasm_fallback.js", "wasm/jbig2.wasm", "wasm/qcms_bg.wasm",
                "iccs/CGATS001Compat-v2-micro.icc"]:
        assert client.get("/static/libs/pdfjs-6.5.438/" + url).status_code == 200, url


def test_reader_notes_hidden_until_their_page_is_drawn(client, book):
    """ not on top of the margin while the document loads """
    html = client.get(f"/reader/{book.sha1}").text
    assert ".note.unseen,\n        .note-anchor.unseen,\n        .note-link.unseen {\n            display: none;" in html
    assert 'page.querySelector("canvas")' in html and "childList: true" in html
