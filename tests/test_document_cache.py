import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from worker import document_cache as cache
from worker.source_guard import SourceBlocked

URL = "https://goszakupki.by/request/view/123"
DOC = "a" * 64
FILE = b"%PDF-1.7\nTender specification"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCUMENT_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(cache.shutil, "disk_usage", lambda _: SimpleNamespace(free=2 * 1024**3))
    return tmp_path


def test_disabled_and_missing_directory_do_not_start_download(tmp_path, monkeypatch):
    def unused():
        pytest.fail("disabled cache must not trigger a request")
        yield b""

    for path in ("", "relative/path", str(tmp_path / "missing")):
        monkeypatch.setenv("DOCUMENT_CACHE_DIR", path)
        assert not cache.cache_ready()
        assert not cache.has_document(URL, DOC)
        assert cache.cached_chunks(URL, DOC) is None
        assert not cache.store_document(URL, DOC, unused())


def test_pair_is_hashed_and_presence_check_does_not_open_file(root, monkeypatch):
    assert cache.cache_ready()
    key = "../other/doc?token=private"
    assert cache.store_document(URL, key, [FILE[:2], FILE[2:]])
    assert cache.cached_chunks(URL + "4", key) is None
    assert cache.cached_chunks(URL, DOC) is None
    assert b"".join(cache.cached_chunks(URL, key)) == FILE
    entry, = root.iterdir()
    assert cache._ENTRY.fullmatch(entry.name)
    with monkeypatch.context() as local:
        local.setattr(cache.os, "open", Mock(side_effect=AssertionError))
        assert cache.has_document(URL, key)
    entry.unlink()
    entry.symlink_to(root / "other")
    (root / "other").write_bytes(FILE)
    assert not cache.has_document(URL, key)
    assert cache.cached_chunks(URL, key) is None


def test_reader_pins_inode_until_stream_finishes_and_writes_are_atomic(root):
    assert cache.store_document(URL, DOC, [FILE])
    reader = cache.cached_chunks(URL, DOC)

    def download():
        yield b"new "
        assert b"".join(cache.cached_chunks(URL, DOC)) == FILE
        assert not cache.store_document(URL, "other", [FILE])
        yield b"version"

    assert cache.store_document(URL, DOC, download())
    assert b"".join(reader) == FILE
    assert b"".join(cache.cached_chunks(URL, DOC)) == b"new version"
    assert len(list(root.iterdir())) == 1


@pytest.mark.parametrize("chunks", [
    [], [b"", b""], [b"<!DOC", b"TYPE HTML>"], [b"\xef\xbb\xbf\n<HTML>login</HTML>"],
    [b"<!-- comment --><Fo", b"rm>"], ["<html>login</html>".encode("utf-16")],
    [b"Forbidden\r\nTransaction ID: sample"], [b"Hoster", b"Guard"], [b"403 Forbidden"],
    ["Доступ к странице был заблокирован".encode()],
])
def test_bad_replacement_preserves_prior_copy(root, chunks):
    assert cache.store_document(URL, DOC, [FILE])
    assert not cache.store_document(URL, DOC, chunks)
    assert b"".join(cache.cached_chunks(URL, DOC)) == FILE
    assert len(list(root.iterdir())) == 1


@pytest.mark.parametrize("error", [SourceBlocked(), OSError("connection reset"), ValueError("invalid")])
def test_upstream_exception_is_preserved_and_no_partial_file_is_visible(root, error):
    def broken():
        yield FILE
        raise error

    with pytest.raises(type(error)) as caught:
        cache.store_document(URL, DOC, broken())
    assert caught.value is error
    assert cache.cached_chunks(URL, DOC) is None
    assert not list(root.iterdir())


def test_size_boundary_and_chunked_read(root):
    block = bytes(1024**2)
    assert cache.store_document(URL, DOC, [block] * 25)
    sizes = [len(piece) for piece in cache.cached_chunks(URL, DOC)]
    assert sum(sizes) == 25 * 1024**2
    assert max(sizes) <= 64 * 1024
    assert not cache.store_document(URL, "too-big", [block] * 25 + [b"x"])
    assert not cache.has_document(URL, "too-big")
    assert len(list(root.iterdir())) == 1


def test_expiry_oldest_first_eviction_and_abandoned_file_cleanup(root, monkeypatch):
    monkeypatch.setattr(cache, "_MAX_CACHE_BYTES", len(FILE) * 2)
    (root / ".document-crashed.part").write_bytes(b"partial")
    (root / "unrelated").write_bytes(b"preserve")
    assert cache.store_document(URL, "first", [FILE])
    first = root / cache._name(URL, "first")
    earlier = cache.time.time() - 60
    os.utime(first, (earlier, earlier))
    assert cache.store_document(URL, "second", [FILE])
    assert cache.store_document(URL, "third", [FILE])
    assert not cache.has_document(URL, "first")
    assert cache.has_document(URL, "second") and cache.has_document(URL, "third")
    second = root / cache._name(URL, "second")
    expired = earlier - 31 * 86400
    os.utime(second, (expired, expired))
    assert not cache.has_document(URL, "second")
    assert cache.cached_chunks(URL, "second") is None
    assert second.exists()  # Read-only API cannot prune.
    assert cache.store_document(URL, "fourth", [FILE])
    assert not second.exists() and not list(root.glob("*.part"))
    assert (root / "unrelated").read_bytes() == b"preserve"


def test_pressure_fails_closed_before_request_or_commit(root, monkeypatch):
    assert cache.store_document(URL, DOC, [FILE])
    attempts = Mock()
    def download():
        attempts()
        yield b"not published"

    usage = Mock(side_effect=[
        SimpleNamespace(free=cache._MIN_FREE_BYTES),
        SimpleNamespace(free=cache._MIN_FREE_BYTES + cache._MAX_DOCUMENT_BYTES),
        SimpleNamespace(free=cache._MIN_FREE_BYTES - 1),
    ])
    monkeypatch.setattr(cache.shutil, "disk_usage", usage)
    assert not cache.store_document(URL, DOC, download())
    attempts.assert_not_called()
    assert not cache.store_document(URL, DOC, download())
    attempts.assert_called_once()
    assert b"".join(cache.cached_chunks(URL, DOC)) == FILE
    assert len(list(root.iterdir())) == 1


def test_tiny_files_cannot_exhaust_directory_and_failed_write_keeps_previous(root, monkeypatch):
    monkeypatch.setattr(cache, "_MAX_ENTRIES", 2)
    for i in range(3):
        assert cache.store_document(URL, str(i), [b"x"])
    assert len(list(root.iterdir())) == 2
    monkeypatch.setattr(cache.os, "write", Mock(side_effect=OSError("disk full")))
    assert not cache.store_document(URL, "2", [FILE])
    assert b"".join(cache.cached_chunks(URL, "2")) == b"x"
    assert len(list(root.iterdir())) == 2
