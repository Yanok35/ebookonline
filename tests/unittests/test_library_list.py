""" Library (browser_lazy): the list of books, sorted first, then filtered """

import datetime
import json
import os
import re
from pathlib import Path

import pytest

import app.main as main_module
from srcs.users.journal import reading_minutes
from tests.conftest import make_pdf


def journal(app, events):
    """ events: (minutes from the start, book, user) """
    with open(app.config["READER_EVENTS_FILE"], "w") as f:
        for minutes, sha1, user in events:
            t = datetime.datetime(2026, 11, 1, 20, 0, tzinfo=datetime.UTC) + datetime.timedelta(minutes=minutes)
            f.write(json.dumps({"t": t.isoformat(), "doc": sha1, "page": 1, "user": user}) + "\n")


def library(app, names):
    """ the books, added in this order: {name: sha1} """
    root = Path(app.config["BOOK_DIR"])
    for i, name in enumerate(names):
        path = make_pdf(root / f"{name}.pdf")
        os.utime(path, (1_700_000_000 + i * 1000,) * 2)
    app.bookdir.rescan()
    return {Path(b.filename).stem: b.sha1 for b in app.bookdir.get_all_books()}


def shown(client, query, subset=0):
    """ (the names of the books shown, in order; X-Book-Count) """
    response = client.get(f"/browser_subset?subset-id={subset}&{query}")
    sha1s = re.findall(r'href="/reader/([0-9a-f]{40})"', response.text)
    names = {b.sha1: Path(b.filename).stem for b in client.application.bookdir.get_all_books()}
    return [names[s] for s in sha1s], int(response.headers["X-Book-Count"])


@pytest.fixture
def books(app, client):
    """
    Added the latest first: chaton, oiseau, chien, chat blanc, chat noir.
    Read: chien (9 min), chat noir (1 min). Pinned: chat noir, chaton,
    oiseau.
    """
    sha1 = library(app, ["chat noir", "chat blanc", "chien", "oiseau", "chaton"])
    journal(app, [(0, sha1["chien"], "test"), (8, sha1["chien"], "test"),
                  (30, sha1["chat noir"], "test"),
                  (0, sha1["oiseau"], "other")])          # another user
    for name in ("chat noir", "chaton", "oiseau"):
        client.post("/pinbook", data={"id": sha1[name]})
    return sha1


def test_reading_minutes(app):
    journal(app, [(0, "a", "test"), (5, "a", "test"), (60, "a", "test"), (2, "b", "other")])
    # a: a session of 5 minutes and one of none, plus 1 minute each
    assert reading_minutes(app.config["READER_EVENTS_FILE"], "test") == {"a": 7.0}
    assert reading_minutes(app.config["READER_EVENTS_FILE"]) == {"a": 7.0, "b": 1.0}


# expected: the names, or a function of lib(names) which gives names in the
# order of the library (unsorted)
@pytest.mark.parametrize("query, expected", [
    # no sort: the library order
    ("", lambda lib: lib({"chat noir", "chat blanc", "chien", "oiseau", "chaton"})),
    ("pinned=true", lambda lib: lib({"chat noir", "chaton", "oiseau"})),
    # (the most relevant first: the exact word, then the beginning of a word)
    ("pat=chat", lambda lib: lib({"chat noir", "chat blanc"}) + ["chaton"]),
    ("pat=chat&pinned=true", ["chat noir", "chaton"]),
    # the recent additions first
    ("sorted=true", ["chaton", "oiseau", "chien", "chat blanc", "chat noir"]),
    ("sorted=true&pinned=true", ["chaton", "oiseau", "chat noir"]),
    ("sorted=true&pat=chat", ["chaton", "chat blanc", "chat noir"]),
    ("sorted=true&pat=chat&pinned=true", ["chaton", "chat noir"]),
    # the books read first, the longest read first, then the others in the
    # library order
    ("read=true", lambda lib: ["chien", "chat noir"] + lib({"chat blanc", "oiseau", "chaton"})),
    ("read=true&pinned=true", lambda lib: ["chat noir"] + lib({"chaton", "oiseau"})),
    ("read=true&pat=chat", lambda lib: ["chat noir"] + lib({"chat blanc", "chaton"})),
    ("read=true&pat=chat&pinned=true", ["chat noir", "chaton"]),
    # (both sorts: the books read first)
    ("read=true&sorted=true", lambda lib: ["chien", "chat noir"] + lib({"chat blanc", "oiseau", "chaton"})),
])
def test_sorted_then_filtered(app, client, books, query, expected):
    order = [Path(b.filename).stem for b in app.bookdir.get_booklist()]
    if callable(expected):
        expected = expected(lambda names: [n for n in order if n in names])
    assert shown(client, query) == (expected, len(expected))


def test_sort_before_relevance(client, books):
    """ a sort orders the books matching the pattern, not their relevance """
    # "chaton" is less relevant than "chat noir", but added later
    relevant, _ = shown(client, "pat=chat")
    by_date, _ = shown(client, "pat=chat&sorted=true")
    assert relevant.index("chat noir") < relevant.index("chaton")
    assert by_date.index("chaton") < by_date.index("chat noir")


def test_filtered_list_by_subsets(client, books, monkeypatch):
    """ a filtered list comes by subsets too, with its whole count """
    monkeypatch.setattr(main_module, "SUBSET_NBBOOKS", 2)
    pages = [shown(client, "sorted=true&pinned=true", i) for i in range(3)]
    assert pages == [(["chaton", "oiseau"], 3), (["chat noir"], 3), ([], 3)]


def test_book_no_longer_in_the_library(app, client):
    sha1 = library(app, ["a", "b"])
    journal(app, [(0, sha1["a"], "test"), (0, sha1["b"], "test")])
    (Path(app.config["BOOK_DIR"]) / "a.pdf").unlink()
    app.bookdir.rescan()
    assert shown(client, "read=true") == (["b"], 1)


def test_no_journal(app, client):
    library(app, ["a", "b"])
    app.config["READER_EVENTS_FILE"] = ""
    # (no book read: the library order)
    assert shown(client, "read=true") == shown(client, "")


def test_many_results_as_covers(app, client, monkeypatch):
    """ no other display for many books: covers, by subsets """
    monkeypatch.setattr(main_module, "SUBSET_NBBOOKS", 300)
    library(app, [f"livre {i:03}" for i in range(250)])
    response = client.get("/browser_subset?subset-id=0&pat=livre")
    assert response.text.count('class="book-box"') == 250
    assert response.headers["X-Book-Count"] == "250"


def test_search_route_is_gone(client):
    assert client.get("/browser_search?pat=a").status_code == 404


def test_widgets_of_the_list(client):
    html = client.get("/browser_lazy").text
    # each one with its tooltip, and its text in its label
    for widget in ("display-sorted", "display-read", "search-pinned-book"):
        assert re.search(r'<label title="[^"]+"><input\s+type="checkbox" id="' + widget + '">', html)
    assert re.search(r'<input id="input-search-pattern" type="text"\s+title="[^"]+"', html)
    # one way to show the list, for every widget
    assert "/browser_search" not in html
    for widget in ("#search-pinned-book", "#display-sorted", "#display-read"):
        handler = html[html.index(f"$('{widget}').on(\"change\""):]
        assert "showList" in handler[:handler.index("});") + 3] or handler.startswith(
            f"$('{widget}').on(\"change\", showList)")
    assert "keyTimer = setTimeout(showList, 150);" in html
    # the count of the list, from the first subset
    assert "getResponseHeader('X-Book-Count')" in html
