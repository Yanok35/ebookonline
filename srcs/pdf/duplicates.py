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
The images of a PDF file which are copies of one another: the same stream
and the same dictionary, in distinct objects (e.g. a book of 434 pages
declaring 4 copies of an image of 5 MB on one page: pdf.js loads the 4 of
them). Found by copies() (stats.py: a warning, the optimization offered),
and replaced by their first copy with redirect() (the optimization,
transformations.py).

A hash of the streams, as they are in the file, is enough: a few seconds
less than the merge of the duplicate objects of PyMuPDF (garbage=4), which
compares every stream, 45 s for this book.
"""

import hashlib
import re

# A reference to an object: "12 0 R" (not the end of a number, e.g. "1.12 0 R")
REFERENCE = re.compile(rb"(?<![\w.])(\d+) 0 R\b")


def _image_xrefs(doc):
    """ The xrefs of the images of doc (streams /Subtype /Image) """
    images = []
    for xref in range(1, doc.xref_length()):
        try:
            if doc.xref_is_stream(xref) and doc.xref_get_key(xref, "Subtype") == ("name", "/Image"):
                images.append(xref)
        except Exception:
            continue
    return images


def _redirected(text, copies):
    """ The object source text (bytes), its references to copies replaced by their first copy """
    return REFERENCE.sub(lambda m: b"%d 0 R" % copies.get(int(m[1]), int(m[1])), text)


def copies(doc):
    """
    {xref: xref of its first copy}: the images of doc identical to another
    one, of a lower xref: the same stream, and the same dictionary once its
    references to copies replaced (e.g. the copies of an image, each one
    with its own copy of a soft mask)
    """
    digests = {}
    for xref in _image_xrefs(doc):
        try:
            digests[xref] = hashlib.sha1(doc.xref_stream_raw(xref) or b"").digest()
        except Exception:
            continue
    found = {}
    while True:
        first = {}
        more = False
        for xref, digest in digests.items():
            if xref in found:
                continue
            try:
                source = doc.xref_object(xref, compressed=True).encode()
            except Exception:
                continue
            key = (digest, _redirected(source, found))
            original = first.setdefault(key, xref)
            if original != xref:
                found[xref] = original
                more = True
        # (an image whose soft mask was a copy may be a copy now)
        if not more:
            return found


def redirect(doc, found):
    """
    Every reference of doc to a copy (found: copies()) replaced by its first
    copy: the copies are then unused, removed by doc.save(garbage=1 or more).
    Returns the number of objects changed.
    """
    if not found:
        return 0
    changed = 0
    for xref in range(1, doc.xref_length()):
        if xref in found:
            continue
        try:
            source = doc.xref_object(xref, compressed=True)
        except Exception:
            continue
        if " 0 R" not in source:
            continue
        redirected = _redirected(source.encode(), found).decode()
        if redirected != source:
            # (a stream object: its dictionary only, the stream is kept)
            doc.update_object(xref, redirected)
            changed += 1
    return changed
