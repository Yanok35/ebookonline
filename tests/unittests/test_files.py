""" srcs/common/files.py """

import time

import srcs.common.files as files


def test_remove_stale(tmp_path, monkeypatch):
    path = tmp_path / "x.tmp"
    path.write_bytes(b"x")
    # changed just now: kept
    assert not files.remove_stale(path, 3600) and path.exists()
    # unchanged for an hour (the clock moved on: a ctime can not be set back)
    now = time.time()
    monkeypatch.setattr(files.time, "time", lambda: now + 3600)
    assert files.remove_stale(path, 3600) and not path.exists()
    # already gone
    assert not files.remove_stale(path, 3600)
