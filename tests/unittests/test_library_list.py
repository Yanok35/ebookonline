""" Library (browser_lazy): the books read by the user, the longest read first """

import datetime
import json
import re
from pathlib import Path

from srcs.users.journal import reading_minutes
from tests.conftest import make_pdf


def journal(app, events):
    """ events: (minutes from the start, book, user) """
    with open(app.config["READER_EVENTS_FILE"], "w") as f:
        for minutes, sha1, user in events:
            t = datetime.datetime(2026, 11, 1, 20, 0, tzinfo=datetime.UTC) + datetime.timedelta(minutes=minutes)
            f.write(json.dumps({"t": t.isoformat(), "doc": sha1, "page": 1, "user": user}) + "\n")


def library(app, names=("a", "b", "c", "d")):
    root = Path(app.config["BOOK_DIR"])
    for name in names:
        make_pdf(root / f"{name}.pdf")
    app.bookdir.rescan()
    return {Path(b.filename).stem: b.sha1 for b in app.bookdir.get_all_books()}


def shown(html):
    """ the sha1 of the books shown, in order """
    return re.findall(r'href="/reader/([0-9a-f]{40})"', html)


def test_reading_minutes(app):
    journal(app, [(0, "a", "test"), (5, "a", "test"), (60, "a", "test"), (2, "b", "other")])
    # a: a session of 5 minutes and one of none, plus 1 minute each
    assert reading_minutes(app.config["READER_EVENTS_FILE"], "test") == {"a": 7.0}
    assert reading_minutes(app.config["READER_EVENTS_FILE"]) == {"a": 7.0, "b": 1.0}


def test_most_read_books_only(app, client):
    books = library(app)
    a, b, c, d = (books[n] for n in "abcd")
    journal(app, [(0, b, "test"),                              # 1 minute
                  (0, c, "test"), (8, c, "test"),              # 9 minutes
                  (30, a, "test"), (34, a, "test"),            # 5 minutes
                  (0, d, "other"), (9, d, "other")])           # another user
    assert shown(client.get("/browser_subset?subset-id=0&read=true").text) == [c, a, b]
    assert shown(client.get("/browser_subset?subset-id=1&read=true").text) == []
    # (both selectors: the books read)
    assert shown(client.get("/browser_subset?subset-id=0&read=true&sorted=true").text) == [c, a, b]
    # unchecked: the whole library
    assert len(shown(client.get("/browser_subset?subset-id=0").text)) == 4


def test_most_read_book_no_longer_in_the_library(app, client):
    books = library(app, ("a", "b"))
    journal(app, [(0, books["a"], "test"), (0, books["b"], "test")])
    (Path(app.config["BOOK_DIR"]) / "a.pdf").unlink()
    app.bookdir.rescan()
    assert shown(client.get("/browser_subset?subset-id=0&read=true").text) == [books["b"]]


def test_search_among_the_most_read(app, client):
    books = library(app, ("chat noir", "chat blanc", "chien"))
    journal(app, [(0, books["chat blanc"], "test"), (0, books["chien"], "test")])
    found = json.loads(client.get("/browser_search?pat=chat&read=true").text)
    assert shown(found["body"]) == [books["chat blanc"]]
    assert "1 livre" in found["info-text"]


def test_no_journal(app, client):
    library(app)
    app.config["READER_EVENTS_FILE"] = ""
    assert shown(client.get("/browser_subset?subset-id=0&read=true").text) == []


def test_library_has_the_selector(client):
    html = client.get("/browser_lazy").text
    assert 'id="display-read"' in html and "les plus lus" in html
