# -*- coding:utf-8 -*-
# vim: tabstop=4 expandtab shiftwidth=4 softtabstop=4

# eBookOnline - A web portal to access your ebooks collection
# Copyright (C) 2021 Yannick Gicquel
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

import calendar
import os
import json
from functools import wraps
from flask import Blueprint, abort, current_app, jsonify, make_response, redirect, render_template, request, send_from_directory, session, url_for
from flask_wtf.csrf import generate_csrf, validate_csrf
from werkzeug.exceptions import RequestEntityTooLarge
from wtforms import ValidationError

from app import is_read_only
from app.auth import current_user_key, login_required
from srcs.library.fileops import INCOMING_DIR, BookFileError, BookFileExists
from srcs.library.operations import add_book, incoming_exists
from srcs.users.journal import reading_minutes

from werkzeug.security import check_password_hash, generate_password_hash


main = Blueprint('main', __name__)

_DUMMY_PWHASH = generate_password_hash("not-a-real-password")

@main.route('/')
def index():
    if request.path == '/' and 'username' in session:
        return redirect(url_for(".browser_lazy"))
    else:
        return redirect(url_for(".login"))

@main.route('/login', methods=['GET', 'POST'])
def login():
    if 'username' in session:
        return redirect(url_for(".index"))

    if request.method == "GET":
        return render_template("login.html")
    else:
        u = request.form['username']
        p = request.form['password']

        creds = current_app.config['CREDENTIALS']
        # Unknown users are checked against a dummy hash too, so that the
        # response time does not reveal which usernames exist.
        pwhash = creds.get(u, _DUMMY_PWHASH)
        if check_password_hash(pwhash, p) and u in creds:
            session['username'] = u
            current_app.logger.info("Login from %s: user %r", request.remote_addr, u)
            return redirect(url_for(".index"))

        # For fail2ban: the address first, the user name (chosen by the
        # client) can not be mistaken for it
        current_app.logger.warning("Login failed from %s: user %r", request.remote_addr, u)

        abort(401)
        return ("<h3>Error</h3>")

@main.route('/logout')
def logout():
    # remove the username from the session if it's there
    session.pop('username', None)
    return redirect(url_for('.index'))

@main.route('/browser', methods=['GET', 'POST'])
@login_required
def browser():
    d = current_app.bookdir
    categories = d.get_list_of_category()

    selected_category = request.values.get('selected-category')

    if selected_category and selected_category != "all":
        booklist = d.get_subset_by_category(selected_category)
    else:
        booklist = d.get_booklist()

    return render_template("browser.html",
                           titre = "eBook browser",
                           books = booklist,
                           categories = sorted(categories),
                           selected_category = selected_category,
                           )

SUBSET_NBBOOKS = 20

@main.route('/favicon.ico', methods=['GET'])
def favicon():
    return send_from_directory('static', 'favicon.ico', mimetype='image/vnd.microsoft.icon')

@main.route('/browser_lazy', methods=['GET'])
@login_required
def browser_lazy():
    d = current_app.bookdir
    booklist = d.get_booklist()
    return render_template("browser_lazy.html",
                           titre = "eBook browser",
                           nbBooklist = len(booklist),
                           # books per subset: the page asks the next one until
                           # a subset is not full (the last one)
                           subset_size = SUBSET_NBBOOKS,
                           # drag and drop of books (see upload())
                           upload_token = generate_csrf(),
                           upload_max_size = current_app.config['UPLOAD_MAX_SIZE'],
                           incoming_dir = INCOMING_DIR,
                           )

@main.route('/upload', methods=['POST'])
@login_required
def upload():
    """
    JSON: a book dropped on the library page (field 'book', CSRF token in
    the X-CSRFToken header), added to BOOK_DIR/Incoming: a PDF file (a book
    of the library), or an EPUB file (only stored). Answers {filename,
    sha1, books} (sha1 null when the file is not a new book: an EPUB file,
    a copy of a known book; books: the number of books of the library), or
    {error} with 400 (invalid), 403 (read-only), 409 (a file of this name
    already in Incoming) or 413 (too large).
    """
    refused = _upload_refused()
    if refused:
        return refused
    user = session.get("username")

    # (larger than the other requests: a whole book)
    request.max_content_length = current_app.config['UPLOAD_MAX_SIZE']
    try:
        book = request.files.get('book')
    except RequestEntityTooLarge:
        return jsonify(error="Fichier trop volumineux : "
                             f"{current_app.config['UPLOAD_MAX_SIZE'] // (1024 * 1024)} Mo au plus."), 413
    if book is None or not book.filename:
        return jsonify(error="Aucun fichier reçu."), 400

    try:
        relpath = add_book(current_app.bookdir, book.stream, book.filename)
    except BookFileExists:
        current_app.logger.warning("%s: upload of %r refused: already in %s", user, book.filename, INCOMING_DIR)
        return jsonify(error=f"déjà présent dans « {INCOMING_DIR} », non envoyé."), 409
    except BookFileError as e:
        current_app.logger.warning("%s: upload of %r refused: %s", user, book.filename, e)
        return jsonify(error=f"Fichier refusé : {e}"), 400
    current_app.logger.warning("%s: upload of %r -> '%s'", user, book.filename, relpath)

    added = current_app.bookdir.find_book_by_filename(relpath)
    return jsonify(filename=relpath, sha1=added.sha1 if added else None,
                   books=len(current_app.bookdir.get_booklist()))

def _upload_refused():
    """ The answer refusing an upload (read-only, CSRF token), or None """
    if is_read_only():
        current_app.logger.warning("%s: upload refused: read-only mode", session.get("username"))
        return jsonify(error="Le site est en lecture seule."), 403
    try:
        validate_csrf(request.headers.get("X-CSRFToken"))
    except ValidationError:
        return jsonify(error="Jeton de sécurité invalide : recharger la page."), 400
    return None


@main.route('/upload/check', methods=['POST'])
@login_required
def upload_check():
    """
    JSON {"names": [file names]}, before an upload: answers {"existing":
    [the names already in BOOK_DIR/Incoming]}, which are not sent
    """
    refused = _upload_refused()
    if refused:
        return refused
    names = (request.get_json(silent=True) or {}).get("names")
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return jsonify(error="Liste de noms attendue."), 400
    return jsonify(existing=[n for n in names if incoming_exists(current_app.bookdir, n)])


def most_read(books):
    """
    The books read by the logged in user (journal of the reader events),
    the longest read first, then by file name
    """
    events_file = current_app.config.get("READER_EVENTS_FILE")
    minutes = reading_minutes(events_file, current_user_key()) if events_file else {}
    read = [b for b in books if b.sha1 in minutes]
    read.sort(key=lambda b: (-minutes[b.sha1], b.filename))
    return read


@main.route('/browser_subset', methods=['GET', 'POST'])
@login_required
def browser_subset():
    d = current_app.bookdir

    s = d.get_booklist()
    sorted = request.values.get('sorted')
    if request.values.get('read'):
        s = most_read(s)
        current_app.logger.debug("Books read by the user: %d", len(s))
    elif sorted:
        s = d.sort_by_date()
        current_app.logger.debug("Books sorted by date: %d", len(s))

    booklist = s

    subset_id = int(request.values.get('subset-id'))

    booklist = booklist[subset_id * SUBSET_NBBOOKS : subset_id * SUBSET_NBBOOKS + SUBSET_NBBOOKS]

    return render_template("bookbox.html", books = booklist,
                           pins = current_app.userdata.pins(current_user_key()))


@main.route('/browser_search', methods=['GET', 'POST'])
@login_required
def browser_search():
    d = current_app.bookdir

    pins = current_app.userdata.pins(current_user_key())
    pinned = request.values.get('pinned')
    if pinned:
        # the books pinned by the user
        s = [b for b in d.get_booklist() if b.sha1 in pins]
        current_app.logger.debug("Pinned books: %d", len(s))
    else:
        s = d.get_booklist()
    if request.values.get('read'):
        # the books read by the user, the longest read first
        s = most_read(s)

    pattern = request.values.get('pat')
    if pattern:
        # typo tolerant, most relevant first
        s = d.search(pattern, s)
        current_app.logger.debug("Search %r: %d books", pattern, len(s))

    html = ""
    if len(s) < 200:

        html += render_template("bookbox.html", books = s, pins = pins)

    elif len(s) < 1000:

        html += '   <div>\n'

        for b in s:
                html += '    <p><a href="' + url_for('.book_pdf', sha1 = b.sha1) + '">'
                html += b.get_name_and_size_as_str()
                html += "</a></p>\n"
        html += '   </div>\n'

    pluriel = 's' if len(s) > 1 else ''
    info_text = ' | La recherche a identifiée ' + str(len(s)) + ' livre' + pluriel

    # return a json
    j = {
        "body": html,
        "info-text": info_text,
    }

    return json.dumps(j)


# Shown until the thumbnail of a book is generated
MISSING_THUMBNAIL = "missing-thumbnail.png"

@main.route('/images/<sha1>')
@login_required
def image(sha1):
    #print(sha1)

    mon_image = current_app.cache.get_thumbnail(sha1)

    if mon_image:
        response = make_response(mon_image)
        response.mimetype = "image/jpeg"
    else:
        # Same URL: the browser revalidates it (ETag), and gets the
        # thumbnail once generated.
        response = send_from_directory(current_app.static_folder,
                                       MISSING_THUMBNAIL, mimetype="image/png")

    return response

def _present_book_or_404(sha1):
    """ The book of this sha1, if its PDF file is in the book directory """
    book = current_app.bookdir.find_book_by_sha1(sha1)
    if book is None or not book.present:
        abort(404)
    return book

@main.route('/pdf/<string:sha1>')
@login_required
def book_pdf(sha1):
    """ The PDF file of a book, from its sha1 (no file name in the URL) """
    book = _present_book_or_404(sha1)
    response = send_from_directory(
        current_app.bookdir.dirpath, book.filename,
        mimetype="application/pdf",
        # its name, when saved by the browser
        download_name=os.path.basename(book.filename),
        conditional=True,
    )
    # Allow Range HTTP request to get file by chunk (pdfjs uses chunks of 64KB)
    response.headers["Accept-Ranges"] = "bytes"
    return response

@main.route('/reader/<string:sha1>')
@login_required
def book_reader(sha1):
    """ The PDF reader (pdf.js) on a book, from its sha1 """
    book = _present_book_or_404(sha1)
    docName = os.path.basename(book.filename)
    return render_template("pdfjsviewer.html",
                            pdfurl = url_for('.book_pdf', sha1 = sha1),
                            documentId = sha1,
                            documentName = docName,
                            # the notes in the margin, saved by PUT /api/notes/<sha1>
                            notes_token = generate_csrf(),
                            # "à relire" badge: metadata not reviewed yet
                            reviewUrl = None if book.meta_reviewed
                                else url_for('admin.bookadmin', sha1 = sha1),
                            titre = docName)


# Deprecated routes, with the file name in the URL: kept for the links and
# bookmarks made before the routes above. Do not use them in new code.

# Date of the deprecation (RFC 9745 Deprecation header: '@' + epoch seconds)
_DEPRECATED_SINCE = "@" + str(calendar.timegm((2026, 11, 14, 0, 0, 0)))

def deprecated_route(replacement):
    """
    Mark a deprecated view: each use is logged, and its responses get the
    'Deprecation' header (RFC 9745). replacement: the endpoint to use instead.
    """
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            current_app.logger.info("Deprecated route %s, use the %s endpoint",
                                    request.path, replacement)
            response = make_response(view(*args, **kwargs))
            response.headers["Deprecation"] = _DEPRECATED_SINCE
            return response
        wrapped.deprecated_by = replacement
        return wrapped
    return decorator

@main.route('/readpdf/<path:pdffile>')
@login_required
@deprecated_route("main.book_pdf")
def pdf_read(pdffile):
    """ DEPRECATED: use book_pdf (/pdf/<sha1>) """
    # send_from_directory: a path out of the book directory is refused (404)
    response = send_from_directory(
        current_app.bookdir.dirpath, pdffile,
        conditional=True
    )
    # Allow Range HTTP request to get file by chunk (pdfjs uses chunks of 64KB)
    response.headers["Accept-Ranges"] = "bytes"
    return response

@main.route('/pdfjsviewer/<string:sha1>/<path:pdffile>')
@login_required
@deprecated_route("main.book_reader")
def pdfjs_read(sha1, pdffile):
    """ DEPRECATED: use book_reader (/reader/<sha1>) """
    docId = sha1
    docName = os.path.basename(pdffile)
    return render_template("pdfjsviewer.html",
                            pdfurl = url_for('.pdf_read', pdffile = pdffile).replace("'", "%27"),
                            documentId = docId,
                            documentName = docName,
                            notes_token = generate_csrf(),
                            titre = docName)

@main.route("/pinbook", methods=['POST'])
@login_required
def pinbook(sha1 = None):
    # mandatory field
    if not request.form['id']:
        abort(400) # malformed

    d = current_app.bookdir

    sha1 = request.form['id']
    bsel = d.find_book_by_sha1(sha1)
    if bsel is None:
        abort(404)

    # pinned for the logged in user (userdata.db; in memory only in
    # read-only mode)
    try:
        pinned = current_app.userdata.toggle_pin(current_user_key(), sha1)
    except OSError as e:
        current_app.logger.warning("Pin of '%s' not saved: %s", bsel.filename, e)
        abort(500)
    current_app.logger.info("%s: %s '%s'", current_user_key(),
                            "pin" if pinned else "unpin", bsel.filename)

    return jsonify({"pinned": pinned}), 200

#@main.errorhandler(401)
#@main.errorhandler(404)
#@main.errorhandler(500)
#def ma_page_erreur(error):
#    return "Ma jolie page {}".format(error.code), error.code
