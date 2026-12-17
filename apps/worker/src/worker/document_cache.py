"""Small shared cache for already-authorized public procurement originals.

Only the worker writes the volume. Readers pin an open inode so expiry or
replacement during a download cannot switch the bytes underneath them.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from hashlib import sha256
import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import BinaryIO

from worker.source_guard import _verification_page

_MAX_DOCUMENT_BYTES = 25 * 1024**2
_MAX_CACHE_BYTES = 512 * 1024**2
_MIN_FREE_BYTES = 1024**3
_MAX_ENTRIES = 8192
_TTL_SECONDS = 31 * 86400
_CHUNK_BYTES = 64 * 1024
_PREFIX_BYTES = 8192
_ENTRY = re.compile(r"[0-9a-f]{64}-[0-9a-f]{64}\.bin")
_HTML = re.compile(rb"<(?:!doctype\s+html|html|head|body|title|script|form)\b", re.I)


def _directory() -> Path | None:
    root = Path(os.environ.get("DOCUMENT_CACHE_DIR", ""))
    if root.is_absolute() and not root.is_symlink() and root.is_dir() and os.access(root, os.R_OK | os.X_OK):
        return root
    return None


def cache_ready() -> bool:
    return _directory() is not None


def _name(canonical_url: str, document_id: str) -> str:
    return f"{sha256(canonical_url.encode()).hexdigest()}-{sha256(document_id.encode()).hexdigest()}.bin"


def _usable(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and 0 < info.st_size <= _MAX_DOCUMENT_BYTES
            and info.st_mtime > time.time() - _TTL_SECONDS)


def has_document(canonical_url: str, document_id: str) -> bool:
    """Advisory worker-side check. Readers still validate their own open descriptor."""
    root = _directory()
    if not root or not canonical_url or not document_id:
        return False
    try:
        return _usable((root / _name(canonical_url, document_id)).lstat())
    except OSError:
        return False


def _chunks(stream: BinaryIO) -> Iterator[bytes]:
    with stream:
        while chunk := stream.read(_CHUNK_BYTES):
            yield chunk


def cached_chunks(canonical_url: str, document_id: str) -> Iterator[bytes] | None:
    root = _directory()
    if not root or not canonical_url or not document_id:
        return None
    try:
        fd = os.open(root / _name(canonical_url, document_id), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not _usable(os.fstat(fd)):
                return None
            stream = os.fdopen(fd, "rb")
            fd = None
            return _chunks(stream)
        finally:
            if fd is not None:
                os.close(fd)
    except OSError:
        return None


def _prune(root: Path, destination: Path, incoming: int) -> None:
    """Called under the writer lock. Do not evict a good copy before replacement."""
    cutoff = time.time() - _TTL_SECONDS
    entries = []
    total = incoming
    for path in root.iterdir():
        if path == destination or not _ENTRY.fullmatch(path.name):
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_mtime <= cutoff:
            path.unlink()
            continue
        total += info.st_size
        entries.append((info.st_mtime, path, info.st_size))
    count = len(entries) + 1
    for _, path, size in sorted(entries):
        if total <= _MAX_CACHE_BYTES and count <= _MAX_ENTRIES:
            break
        path.unlink()
        count -= 1
        total -= size


def store_document(canonical_url: str, document_id: str, chunks: Iterable[bytes]) -> bool:
    """Atomically publish a complete file. Propagate upstream errors, including OSError."""
    root = _directory()
    if not root or not canonical_url or not document_id:
        return False
    destination = root / _name(canonical_url, document_id)
    with ExitStack() as stack:
        try:
            lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, lock)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # A killed writer can only leave an unpublished temporary file.
            for old in root.glob(".document-*.part"):
                old.unlink()
            if shutil.disk_usage(root).free < _MIN_FREE_BYTES + _MAX_DOCUMENT_BYTES:
                return False
            fd, name = tempfile.mkstemp(dir=root, prefix=".document-", suffix=".part")
            temp = Path(name)
            stack.callback(temp.unlink, missing_ok=True)
            stack.callback(os.close, fd)
        except OSError:
            return False

        prefix = bytearray()
        size = 0
        for chunk in chunks:
            size += len(chunk)
            if size > min(_MAX_DOCUMENT_BYTES, _MAX_CACHE_BYTES):
                return False
            prefix.extend(chunk[:_PREFIX_BYTES - len(prefix)])
            pending = memoryview(chunk)
            try:
                while pending:
                    written = os.write(fd, pending)
                    if not written:
                        return False
                    pending = pending[written:]
            except OSError:
                return False

        sample = bytes(prefix).replace(b"\x00", b"")
        if (not size or _HTML.search(sample) or _verification_page(sample)
                or re.match(rb"\s*(?:403\s+)?(?:forbidden|access denied|verification required)\b", sample, re.I)):
            return False
        try:
            os.fsync(fd)
            if shutil.disk_usage(root).free < _MIN_FREE_BYTES:
                return False
            _prune(root, destination, size)
            os.replace(temp, destination)
            return True
        except OSError:
            return False
