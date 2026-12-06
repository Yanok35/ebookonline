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

"""
The transformations of a book file in place (srcs/pdf/transformations.py):
the transformed file replaces it, the original goes to the trash, and can
be restored. Functions of a BookDir.
"""

import logging
import multiprocessing
import os
import posixpath
import re
import tempfile
from collections import namedtuple

import pymupdf

from srcs.common.files import remove_stale, sha1_file
from srcs.library import fileops as bookfileops
from srcs.library.caches import move_caches
from srcs.library.fileops import BookFileError
from srcs.library.operations import trash

log = logging.getLogger(__name__)

# A book whose file was replaced in place (transform(), restore_original()):
# its path, former and new sha1, the path in the trash of the file replaced,
# and the move of the pages (page n of the former file is page n +
# page_offset of the new one)
Transformed = namedtuple("Transformed", "filename old_sha1 new_sha1 trashed page_offset")

# Suffixes of the names in the trash of an original file replaced by its
# transformation, and of a transformed file replaced by its original
ORIGINAL_SUFFIX = " (original)"
TRANSFORMED_SUFFIX = " (transformed)"

# The transformed file is written next to the original (same file system),
# under a name ignored by the scan and the watcher (hidden, not a PDF)
TMP_PREFIX = ".ebookonline-transform-"
TMP_SUFFIX = ".tmp"

# The longest time of a transformation (its apply() and check(), in a
# process of their own), in seconds
TRANSFORM_TIMEOUT = 300

# A temporary file of a transformation left behind (its process killed:
# the server stopped, ...) is removed by the scan, once older than any
# transformation in progress (seconds since its last change)
ORPHAN_AGE = 3600


def is_tmp_file(name):
    """ Whether the file name is the one of a transformed file being written """
    return name.startswith(TMP_PREFIX) and name.endswith(TMP_SUFFIX)


def remove_tmpfile(path, read_only=False):
    """
    Remove the temporary file path of a transformation if it is left
    behind: unchanged for ORPHAN_AGE; nothing in read-only mode. Returns
    whether it was removed.
    """
    if read_only:
        return False
    try:
        removed = remove_stale(path, ORPHAN_AGE)
    except OSError as e:
        log.warning("Temporary file of a transformation %s: can not remove it: %s", path, e)
        return False
    if removed:
        log.warning("Temporary file of a transformation left behind, removed: %s", path)
    return removed


def _apply_and_check(conn, transformation, src, dst):
    """ In the process of the transformation: its result sent by conn """
    try:
        transformation.apply(src, dst)
        transformation.check(src, dst)
        # (the transformation itself: its results, e.g. ResourcesPerPage.gain)
        conn.send(("done", transformation))
    except BookFileError as e:
        conn.send(("refused", e))
    except BaseException as e:
        conn.send(("refused", BookFileError(f"{transformation.name}: {type(e).__name__}: {e}")))
    finally:
        conn.close()


def _apply_and_check_isolated(transformation, src, dst, timeout=None):
    """
    transformation.apply() and check() in a process of their own: PyMuPDF
    keeps the GIL for the whole of a call, tens of seconds for the save of
    a large book; in a thread of the server, the other threads would wait
    (the requests of the other users, and the main thread, which tells
    gunicorn the worker is alive: killed after --timeout). The results of
    the transformation are copied into it. Raises BookFileError: refused,
    or the process too long (killed after timeout, TRANSFORM_TIMEOUT by
    default) or ended without result (e.g. killed out of memory).
    """
    timeout = TRANSFORM_TIMEOUT if timeout is None else timeout
    # (not fork: the process of the server has threads)
    context = multiprocessing.get_context("forkserver")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_apply_and_check, args=(sender, transformation, src, dst),
                              name=f"ebookonline transform ({transformation.name})", daemon=True)
    process.start()
    sender.close()
    try:
        if not receiver.poll(timeout):
            raise BookFileError(f"{transformation.name}: not ended after {timeout} s")
        try:
            status, result = receiver.recv()
        except EOFError:
            process.join(5)
            raise BookFileError(f"{transformation.name}: the process ended without result "
                                f"(exit code {process.exitcode})") from None
    finally:
        receiver.close()
        if process.is_alive():
            process.kill()
        process.join()
    if status != "done":
        raise result
    transformation.__dict__.update(result.__dict__)


def transform(bookdir, sha1, transformation):
    """
    Transform the PDF file of a book in place (srcs/pdf/transformations.py):
    the transformed file replaces it, with its modification time, and the
    original goes to the trash, 'Trash/<path> (original).pdf'. The book
    keeps its entry and user values, under the new sha1; its thumbnail
    and metadata analysis follow it when the transformation keeps the
    first page and the text, are made again otherwise. Returns a
    Transformed, or raises BookFileError (refused: missing book, copies
    of it in the library, failed check).
    """
    with bookdir._scan_lock:
        book = bookdir._present_book(sha1)
        if any(d.sha1 == sha1 for d in bookdir.duplicates):
            raise BookFileError(f"the book has copies in the library (duplicates): {book.filename}")
        src = os.path.join(bookdir.dirpath, book.filename)
        pages = _page_count(src)
        # (logged before: a long operation, or one which does not end)
        log.info("Book transformation (%s) started: '%s' %s, %d pages, %.1f MB",
                 transformation.name, book.filename, sha1, pages, os.path.getsize(src) / 1e6)

        fd, tmpname = tempfile.mkstemp(prefix=TMP_PREFIX, suffix=TMP_SUFFIX,
                                       dir=os.path.dirname(src))
        os.close(fd)
        try:
            _apply_and_check_isolated(transformation, src, tmpname)
            new_sha1 = sha1_file(tmpname)
            if bookdir.find_book_by_sha1(new_sha1) is not None:
                raise BookFileError(f"the transformed file is a known book: {new_sha1}")
            # the modification time of the original (a book of the
            # library since then, not a new one)
            st = os.stat(src)
            os.utime(tmpname, ns=(st.st_atime_ns, st.st_mtime_ns))
            original = trash(bookdir, book.filename, ORIGINAL_SUFFIX)
            os.replace(tmpname, src)
        finally:
            if os.path.exists(tmpname):
                os.unlink(tmpname)

        result = _swap(bookdir, book, new_sha1, transformation.keeps_first_page,
                             transformation.keeps_text, original,
                             _page_count(src) - pages)
        log.info("Book transformed (%s): '%s' %s -> %s, original: '%s'",
                 transformation.name, book.filename, sha1, new_sha1, original)
    return result


def original_in_trash(bookdir, sha1):
    """
    The path in the trash of the original of the last transformation of
    a book ('Trash/<path> (original).pdf', or '... (original) (N).pdf'
    for the latest of several), or None
    """
    book = bookdir.find_book_by_sha1(sha1)
    if book is None or not book.present:
        return None
    stem = posixpath.splitext(book.filename)[0]
    prefix = posixpath.join(bookfileops.TRASH_DIR, stem + ORIGINAL_SUFFIX)
    found = []
    for trashed in bookfileops.list_trash(bookdir.dirpath):
        relpath = trashed.filename
        if relpath == prefix + ".pdf":
            found.append((1, relpath))
        else:
            m = re.fullmatch(re.escape(prefix) + r" \((\d+)\)\.pdf", relpath)
            if m:
                found.append((int(m.group(1)), relpath))
    return max(found)[1] if found else None


def restore_original(bookdir, sha1):
    """
    Undo the last transformation of a book: its original (see
    original_in_trash()) takes the place of the file again, which goes to
    the trash, 'Trash/<path> (transformed).pdf'. The book keeps its entry
    and user values, under the sha1 of the original. Returns a
    Transformed, or raises BookFileError.
    """
    with bookdir._scan_lock:
        book = bookdir._present_book(sha1)
        original = original_in_trash(bookdir, sha1)
        if original is None:
            raise BookFileError(f"no original in the trash: {book.filename}")
        if any(d.sha1 == sha1 for d in bookdir.duplicates):
            raise BookFileError(f"the book has copies in the library (duplicates): {book.filename}")
        path = os.path.join(bookdir.dirpath, book.filename)
        src = bookfileops.check_inside(bookdir.dirpath, original)
        log.info("Restore of the original started: '%s' %s, from '%s'", book.filename, sha1, original)
        old_sha1 = sha1_file(src)
        if bookdir.find_book_by_sha1(old_sha1) is not None:
            raise BookFileError(f"the original is a known book: {old_sha1}")
        pages = _page_count(path)
        transformed = trash(bookdir, book.filename, TRANSFORMED_SUFFIX)
        bookfileops.move_no_replace(src, path)
        result = _swap(bookdir, book, old_sha1, False, False, transformed,
                             _page_count(path) - pages)
        log.info("Book restored: '%s' %s -> %s, transformed: '%s'",
                 book.filename, sha1, old_sha1, transformed)
    return result


def _page_count(path):
    try:
        with pymupdf.open(path) as doc:
            return doc.page_count
    except Exception as e:
        raise BookFileError(f"can not read the PDF file: {e}") from None


def _swap(bookdir, book, new_sha1, keeps_first_page, keeps_text, trashed, page_offset):
    """
    The entry of a book whose file was replaced: its new sha1 and size
    (same path, same modification time), its caches; book.db saved (the
    watcher then finds nothing to do). Returns a Transformed.
    """
    path = os.path.join(bookdir.dirpath, book.filename)
    old_sha1 = book.sha1
    with bookdir.lock:
        book.sha1 = new_sha1
        book.filesize = os.stat(path).st_size
        book.mtime = os.stat(path).st_mtime
    move_caches(bookdir, old_sha1, new_sha1, path, keeps_first_page, keeps_text)
    bookdir.save_db()
    return Transformed(book.filename, old_sha1, new_sha1, trashed, page_offset)
